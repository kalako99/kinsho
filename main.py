# Feature map: see CLAUDE.md
from fastapi import FastAPI, Request, Query, Depends, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, RedirectResponse, FileResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
import uvicorn
import json
import os
import re
import time
import random
import shutil
import zipfile
import tempfile
import base64
import io
import uuid
import secrets
import hmac
from PIL import Image
from typing import List, Optional
from datetime import datetime, timedelta, timezone
import hashlib
import math
import asyncio
import queue
import threading
from fastapi.responses import Response
from urllib.parse import quote, urlparse
import auth
import httpx
import metadata_fetch
import library_watch
import opds
import comicinfo
import integrity
import epub_reader
import auto_extract
import volume_rename
import debug_log
import area_remove
from fastapi.middleware.cors import CORSMiddleware

# Before anything else prints -- see debug_log.py.
debug_log.install()

try:
    import rarfile
    RAR_SUPPORT = True
except ImportError:
    RAR_SUPPORT = False

try:
    import pymupdf
    PDF_SUPPORT = True
except ImportError:
    PDF_SUPPORT = False

try:
    import ebooklib
    from ebooklib import epub as ebooklib_epub
    EPUB_SUPPORT = True
except ImportError:
    EPUB_SUPPORT = False

try:
    import pillow_avif  # noqa: F401 -- registers the AVIF codec with Pillow
except ImportError:
    # No AVIF_SUPPORT flag needed unlike RAR/PDF/EPUB above -- this is just a
    # Pillow codec plugin, not a separate format with its own branching logic
    # elsewhere. Missing, every existing try/except-wrapped Image.open() call
    # (dims extraction, thumbnails, cover processing) already degrades the
    # same way it does for any other undecodable file.
    pass

from contextlib import asynccontextmanager
import socket

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

@asynccontextmanager
async def lifespan(app):
    auth._ensure_admin_exists()
    _startup_migrate_retired_visual_themes()
    _startup_migrate_unit_cover_mtimes()
    _startup_cleanup_oneshot_covers()
    _startup_convert_covers_to_jpeg()
    _startup_fix_stale_user_cover_selections()
    _startup_purge_duplicate_page_issues()
    _startup_heal_corrupted_dims()
    bg_folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backgrounds")
    if os.path.exists(bg_folder):
        app.mount("/backgrounds", StaticFiles(directory=bg_folder), name="backgrounds")
    ip = get_local_ip()
    print(f"\n  Kinsho running at: http://{ip}:8000\n")
    threading.Thread(target=_scan_worker, daemon=True).start()
    _library_watcher.start()
    debug_log.start_sampler()
    task = asyncio.create_task(periodic_library_rescan())
    integrity_task = asyncio.create_task(run_integrity_check_loop())
    cleanup_task = asyncio.create_task(idle_memory_cleanup_loop())
    yield
    task.cancel()
    integrity_task.cancel()
    cleanup_task.cancel()

app = FastAPI(lifespan=lifespan)

# The native app (Capacitor, Android) is a WebView that stays on its own
# local origin and makes cross-origin fetches to whatever server IP the user
# enters (see static/api.js / templates/login.html) — it never runs on the
# server's own origin, so it needs an explicit CORS allowance. Capacitor's
# default Android WebView origin is https://localhost; http://localhost and
# capacitor://localhost are included for older/alternate scheme configs.
# Browser-served mode doesn't need CORS at all (same-origin relative fetches).
NATIVE_APP_ORIGINS = [
    "https://localhost",
    "http://localhost",
    "capacitor://localhost",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=NATIVE_APP_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-Auth-Token"],
)

# ── AUTH GATE ───────────────────────────────────────────────────────────────
# Every /api/* endpoint requires a valid session, EXCEPT the auth endpoints
# under /api/auth/ (login/me/logout/change-password each enforce their own
# rules — there is no public register; accounts are admin-only, created via
# POST /api/admin/users). Anonymous API requests get a 401 here rather than
# being silently served as admin. Page routes handle their own /login
# redirect; static assets (/static) are just JS/CSS and are not gated. Cover
# images (/covers) are their own authenticated route (see get_cover_image)
# rather than a plain mount.
#
# /api/admin/idle-status is also excluded: it authenticates via its own
# dedicated shared-secret header (X-Backup-Token) rather than a normal user
# session, for an external backup script running on the same host -- letting
# it through here doesn't weaken anything, since get_idle_status enforces its
# own equally-strict check before returning anything.
PUBLIC_API_PREFIXES = ("/api/auth/", "/api/admin/idle-status")

last_activity_ts: float = time.time()

@app.middleware("http")
async def require_auth_for_api(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.startswith(PUBLIC_API_PREFIXES) and request.method != "OPTIONS":
        # Session/token traffic (the web/native app) counts as "someone is
        # using this" for the integrity-check idle gate; Basic Auth (OPDS
        # clients polling in the background) doesn't — an automated reader
        # checking for new chapters shouldn't block the idle-only scan from
        # ever running.
        session_user = auth.get_current_user(request)
        if session_user is not None:
            global last_activity_ts
            last_activity_ts = time.time()
        elif auth.get_user_from_basic_auth(request) is None:
            return JSONResponse({"error": "Not authenticated"}, status_code=401)
    return await call_next(request)

@app.middleware("http")
async def default_no_store(request: Request, call_next):
    """
    Mark every response that doesn't declare its own caching policy as
    no-store. Page routes and redirects reflect LOGIN STATE — a cache layer
    replaying them stale is catastrophic: the Android app's WebView once
    cached the logged-out "/" redirect + login page and served them forever,
    making login impossible no matter what the server did. Routes that WANT
    caching (page images, dims, thumbnails) already send explicit
    Cache-Control headers, which this leaves untouched.
    """
    response = await call_next(request)
    if "cache-control" in response.headers:
        return response
    if request.url.path.startswith("/static"):
        # StaticFiles already sets ETag/Last-Modified and handles conditional
        # requests -- but with no Cache-Control at all, a client is free to
        # trust its OWN heuristic freshness window instead of ever asking the
        # server, which (per RFC 7234) commonly grows as a fraction of the
        # file's age: the longer a deploy goes untouched, the longer a client
        # can silently keep serving a stale copy of app.js/category_list.js
        # without a single revalidation request, no matter how many deploys
        # happen in between. This was a real bug, not just theoretical --
        # traced live via a byte-identical deployed-vs-committed diff that
        # ruled out a bad deploy, leaving stale client-side JS as the only
        # explanation for a shipped feature silently not running.
        # "no-cache" (not "no-store") forces a conditional request on every
        # single load -- a match is still a cheap bodyless 304 off the
        # existing ETag, so this costs nothing when the file is unchanged.
        response.headers["Cache-Control"] = "no-cache"
        return response
    response.headers["Cache-Control"] = "no-store"
    return response

# Added last so it's the outermost layer: its timings cover everything above.
app.add_middleware(debug_log.RequestLogMiddleware)

def is_idle(threshold_seconds: int = 1200) -> bool:
    """No session/token-authenticated request in the last `threshold_seconds` (default 20 min)."""
    return (time.time() - last_activity_ts) >= threshold_seconds


# ── IDLE MEMORY CLEANUP (2026-12-02) ──
# The containers run with swap OFF (--memory-swap = --memory, see CLAUDE.md Deploy): everything Kinsho holds stays in
# RAM, so nothing ever has to come back from swap (8.5 s freeze in the reader that day). In return it gives back what
# is only useful while someone reads: the page/thumbnail byte caches. They refill on their own on the next request
# (the manga page already asks for the first pages of the chapter you're on). Runs once per idle period.
IDLE_CLEANUP_AFTER_SECONDS = 10 * 60
_idle_cleanup_done_for: float = 0.0


def _idle_memory_cleanup() -> str:
    freed = 0
    for cache in (_archive_page_cache, _pdf_page_cache, _epub_page_cache, _thumb_cache):
        freed += sum(len(v) for v in list(cache.values()) if isinstance(v, (bytes, bytearray)))
        cache.clear()
    import gc
    gc.collect()
    trimmed = ""
    try:   # hand freed heap back to the OS (glibc only; python:slim is glibc)
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
        trimmed = ", heap trimmed"
    except Exception:
        pass
    return f"{freed / 1e6:.1f} MB of cached pages dropped{trimmed}"


async def idle_memory_cleanup_loop():
    global _idle_cleanup_done_for
    while True:
        await asyncio.sleep(60)
        try:
            if not is_idle(IDLE_CLEANUP_AFTER_SECONDS) or _idle_cleanup_done_for == last_activity_ts:
                continue
            _idle_cleanup_done_for = last_activity_ts
            print(f"[Memory] Idle {IDLE_CLEANUP_AFTER_SECONDS // 60} min: {await asyncio.to_thread(_idle_memory_cleanup)}.")
        except Exception as e:
            print(f"[Memory] Idle cleanup failed: {e}")

app.mount("/static", StaticFiles(directory="static"), name="static")

def get_covers_dir():
    data_path = get_data_path()
    if not data_path:
        return None
    covers = os.path.join(data_path, "covers")
    os.makedirs(covers, exist_ok=True)
    return covers

# ── LOCAL ASSETS (offline Vue.js + font, no CDN dependency) ──────────────────
# Kinsho's Vue-based pages load Vue.js from cdnjs.cloudflare.com and the
# default theme's font from fonts.googleapis.com by default -- fine for a
# normal internet-connected browser, but both are render-blocking, and with
# no internet a DNS lookup for either can hang for minutes rather than
# failing fast, stalling every full page load (see the "no internet" incident
# this was built in response to). An admin can download both once (Settings
# -> General -> Local Assets) into data_path, which survives every future
# `docker build`/container recreate the same way covers/thumbnails do --
# unlike anything saved under the app's own source tree, which is baked into
# the image and gets overwritten on every rebuild.
VUE_CDN_URL = "https://cdnjs.cloudflare.com/ajax/libs/vue/3.4.21/vue.global.prod.js"
GOOGLE_SANS_CSS_URL = (
    "https://fonts.googleapis.com/css2?"
    "family=Google+Sans:ital,opsz,wght@0,17..18,400..700;1,17..18,400..700&display=swap"
)

def local_assets_dir() -> Optional[str]:
    data_path = get_data_path()
    if not data_path:
        return None
    return os.path.join(data_path, "local_assets")

def local_assets_available() -> bool:
    # NOTE: this only checks that the files exist, not that they match
    # VUE_CDN_URL's currently-pinned version -- if that version ever gets
    # bumped in a future update, an already-downloaded vue.global.prod.js from an
    # older version will keep being served silently until an admin presses
    # "Switch back to CDN" + re-downloads. Add a version check here (e.g.
    # store the downloaded version alongside the file and compare) if/when
    # VUE_CDN_URL's version actually changes -- not needed before then.
    d = local_assets_dir()
    if not d:
        return False
    return (os.path.isfile(os.path.join(d, "vue.global.prod.js"))
            and os.path.isfile(os.path.join(d, "google-sans.css")))

def get_asset_urls() -> dict:
    if local_assets_available():
        return {"vue_src": "/local-assets/vue.global.prod.js"}
    return {"vue_src": VUE_CDN_URL}

@app.get("/local-assets/{filename:path}")
def serve_local_asset(filename: str):
    d = local_assets_dir()
    if not d:
        raise HTTPException(status_code=404)
    root = os.path.realpath(d)
    target = os.path.realpath(os.path.join(root, filename))
    if os.path.commonpath([root, target]) != root or not os.path.isfile(target):
        raise HTTPException(status_code=404)
    return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable"})

@app.post("/api/admin/local-assets/download")
async def download_local_assets_endpoint(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    d = local_assets_dir()
    if not d:
        return JSONResponse({"ok": False, "error": "Set the data folder path first."}, status_code=400)
    fonts_dir = os.path.join(d, "fonts")
    os.makedirs(fonts_dir, exist_ok=True)
    # Google only serves woff2 (rather than older, larger formats) to a
    # request carrying a modern-browser User-Agent.
    browser_ua = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            vue_resp = await client.get(VUE_CDN_URL)
            vue_resp.raise_for_status()
            with open(os.path.join(d, "vue.global.prod.js"), "wb") as f:
                f.write(vue_resp.content)
            # Leftover from before the switch to Vue's production build.
            old_dev_vue = os.path.join(d, "vue.global.js")
            if os.path.isfile(old_dev_vue):
                os.remove(old_dev_vue)

            css_resp = await client.get(GOOGLE_SANS_CSS_URL, headers=browser_ua)
            css_resp.raise_for_status()
            css_text = css_resp.text
            for font_url in set(re.findall(r'url\((https://fonts\.gstatic\.com/[^)]+)\)', css_text)):
                fname = os.path.basename(urlparse(font_url).path)
                font_resp = await client.get(font_url)
                font_resp.raise_for_status()
                with open(os.path.join(fonts_dir, fname), "wb") as f:
                    f.write(font_resp.content)
                css_text = css_text.replace(font_url, f"/local-assets/fonts/{fname}")
            with open(os.path.join(d, "google-sans.css"), "w", encoding="utf-8") as f:
                f.write(css_text)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return JSONResponse({"ok": True, "available": local_assets_available()})

@app.post("/api/admin/local-assets/reset")
def reset_local_assets_endpoint(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    d = local_assets_dir()
    if d and os.path.isdir(d):
        shutil.rmtree(d)
    return JSONResponse({"ok": True, "available": local_assets_available()})

def _cover_file_version(file_path: str) -> str:
    """Cache-busting tag for a cover file, derived from its own mtime -- lets
    cover URLs be served as long-lived immutable resources (like thumbnails
    already are, see the /covers route) while still picking up a genuine
    change (rescan, re-fetched metadata, admin re-pick) on the very next
    load, since a changed file gets a different URL rather than the same one.
    Integer, not the raw float mtime -- a decimal point here would collide
    with deriveCoverLarge()'s dot-based extension parsing in app.js."""
    try:
        return str(int(os.path.getmtime(file_path)))
    except OSError:
        return "0"

def _cover_urls_for(library_id: int, manga_name: str, cover_filename: str) -> tuple:
    """Return (cover_url, cover_url_large) for a manga's cover filename, each
    carrying a ?v= version tag from that specific file's own mtime."""
    name, ext = os.path.splitext(cover_filename)
    large_filename = name + "+" + ext
    base = f"/covers/{library_id}/{quote(manga_name)}"
    covers_dir = get_covers_dir()
    manga_dir = os.path.join(covers_dir, str(library_id), manga_name) if covers_dir else None
    small_v = _cover_file_version(os.path.join(manga_dir, cover_filename)) if manga_dir else "0"
    large_v = _cover_file_version(os.path.join(manga_dir, large_filename)) if manga_dir else "0"
    return (
        f"{base}/{quote(cover_filename)}?v={small_v}",
        f"{base}/{quote(large_filename)}?v={large_v}",
    )

def get_thumbs_dir(library_id: int, manga_name: str, source_id: str) -> Optional[str]:
    """Return the thumbs directory for a specific volume or chapter."""
    covers_dir = get_covers_dir()
    if not covers_dir:
        return None
    thumbs = os.path.join(covers_dir, str(library_id), manga_name, "thumbs", source_id)
    os.makedirs(thumbs, exist_ok=True)
    return thumbs

def _cleanup_stale_archive_thumbs(library_id: int, manga_name: str, source_id: str):
    """Called whenever a chapter/volume that used to be archive/pdf-sourced
    is about to be rewritten as loose-sourced (same id, see make_id -- ids
    are derived from the extension-stripped name, so an archive replaced by
    a same-named loose folder keeps the exact same id and just gets its
    dims entry overwritten in place). If the old source was a PDF,
    prerender_pdf_pages_for_library will have left full-page p{n}.jpg
    renders in this directory (see _prerender_pdf_volume) -- a loose volume
    never reads from here at all, so once a unit flips to loose those files
    become permanently orphaned, wasting disk space forever otherwise.
    General cleanup, not specific to the auto-extract feature: the same
    stale-files situation would arise from a user manually replacing an
    archive/PDF with a same-named loose folder outside this app entirely."""
    covers_dir = get_covers_dir()
    if not covers_dir:
        return
    thumbs = os.path.join(covers_dir, str(library_id), manga_name, "thumbs", source_id)
    if os.path.exists(thumbs):
        shutil.rmtree(thumbs, ignore_errors=True)

_scan_running: set = set()  # library_ids whose run_scan() is actively executing right now
_scan_progress: dict = {}  # library_id -> {"processed": int, "total": int}, present only while running
_extraction_running: set = set()  # library_ids currently running background auto-extraction
_extraction_progress: dict = {}  # library_id -> {"processed", "total"} files, while extracting

# ── SCAN QUEUE ──
#
# These are spinning drives (WD Red + Toshiba USB HDDs, not SSDs) -- letting
# two libraries' scans read from different parts of the disk at the same
# time means the head thrashes between them instead of either one reading
# efficiently, unlike an SSD where concurrency is close to free. A single
# background worker is the only thing that ever calls run_scan(): every
# trigger (a manual Reload-scan click, Save Libraries looping over every
# configured library, the periodic 12h auto-rescan, a corrupted-dims.json
# repair, auto_extract's own follow-up rescan) funnels through
# enqueue_library_scan() instead of starting its own thread, so at most one
# library's scan is ever touching disk at once, strictly in request order.
#
# _scan_queued_ids is the superset of _scan_running: it covers a library
# from the moment it's enqueued (still waiting its turn) through the whole
# time run_scan() is actually executing, and is what /api/scan/*status now
# checks -- a library merely waiting in line still needs to read as "not
# done yet", not silently look like nothing is happening until its turn
# actually arrives.
_scan_queue: "queue.Queue[tuple[int, bool]]" = queue.Queue()
_scan_queue_lock = threading.Lock()
_scan_queued_ids: set = set()  # library_ids waiting in line OR actively running
# library_id -> time it started waiting for a file transfer to finish (see
# _library_recently_written); shown as phase "wait" at 0% in Settings.
_scan_waiting: dict = {}
# library_id -> set of folders to rescan, or None = the whole library (folder
# watching asks for folders; every other trigger for the whole library).
# Read and cleared by the worker when the scan starts.
_scan_pending_roots: dict = {}
# Held while run_scan() runs; "Save metadata to ComicInfo.xml" takes it too, so
# it never writes into manga folders (and updates their saved folder dates)
# in the middle of a scan.
_scan_exec_lock = threading.Lock()


def enqueue_library_scan(library_id: int, wait_for_quiet: bool = True, roots=None) -> bool:
    """Adds library_id to the shared scan queue unless it's already queued
    or running. Returns False for a no-op duplicate (several triggers for
    the same library collapse into a single run instead of queuing a
    redundant rescan right behind the one already pending).

    wait_for_quiet: hold the scan while files are still being copied into
    the library (manual Reload, automatic rescan, Save Libraries). False only
    for Kinsho's own follow-up scan after auto-extraction, whose fresh files
    Kinsho wrote itself.

    roots: only these folders (folder watching); None = the whole library. A
    library already waiting in line gets the folders added to its pending scan
    (a whole-library request wins), and True is returned; while it is
    scanning, False."""
    with _scan_queue_lock:
        if library_id in _scan_queued_ids:
            if library_id in _scan_running or library_id not in _scan_pending_roots:
                return False
            pending = _scan_pending_roots[library_id]
            if pending is not None:
                _scan_pending_roots[library_id] = None if roots is None else pending | set(roots)
            return True
        _scan_queued_ids.add(library_id)
        _scan_pending_roots[library_id] = None if roots is None else set(roots)
    _scan_queue.put((library_id, wait_for_quiet))
    return True


def _scan_should_wait(library_id: int, roots=None) -> str:
    """"go" when the library is quiet, "wait" while it's being written to,
    "skip" after AUTOSCAN_MAX_WAIT_SECONDS of waiting (never scan mid-copy).
    Records the wait in _scan_waiting."""
    lib = next((l for l in load_app_data_cached().get("libraries", []) if l.get("id") == library_id), None)
    busy = _library_recently_written(lib, roots) if lib else None
    if not busy:
        if _scan_waiting.pop(library_id, None) is not None:
            print(f"[ScanQueue] Library {library_id}: file transfer finished, scanning.")
        return "go"
    started = _scan_waiting.get(library_id)
    if started is None:
        _scan_waiting[library_id] = time.time()
        print(f"[ScanQueue] Library {library_id} is being written to ({busy}) -- "
              f"waiting for the transfer to finish before scanning it.")
        return "wait"
    if time.time() - started > AUTOSCAN_MAX_WAIT_SECONDS:
        _scan_waiting.pop(library_id, None)
        print(f"[ScanQueue] Library {library_id} still being written to after "
              f"{AUTOSCAN_MAX_WAIT_SECONDS // 3600} h -- not scanning it this time.")
        return "skip"
    return "wait"


def _scan_worker():
    """The single background worker -- the only thing that ever calls
    run_scan(). Blocks on the queue when idle; runs one library's scan to
    completion (run_scan() itself also kicks off that library's thumbnail
    extraction and, if needed, auto-extraction as their own follow-up
    threads -- unchanged, out of scope for this queue) before looking at
    the next queued library."""
    while True:
        library_id, wait_for_quiet = _scan_queue.get()
        try:
            decision = (_scan_should_wait(library_id, _scan_pending_roots.get(library_id))
                        if wait_for_quiet else "go")
            if decision == "wait":
                # Back of the line: other libraries scan meanwhile; when it's
                # the only one waiting, recheck once a minute.
                if _scan_queue.empty():
                    time.sleep(AUTOSCAN_RECHECK_SECONDS)
                _scan_queue.put((library_id, wait_for_quiet))
                continue
            if decision == "go":
                with _scan_queue_lock:
                    # Marked running here, under the lock: a folder change
                    # reported from now on is asked again after this scan.
                    roots = _scan_pending_roots.pop(library_id, None)
                    _scan_running.add(library_id)
                with _scan_exec_lock:
                    run_scan(library_id, roots=roots)
        except Exception as e:
            print(f"[ScanQueue] library {library_id} raised: {e!r}")
            _scan_waiting.pop(library_id, None)
            _scan_running.discard(library_id)
        finally:
            _scan_queue.task_done()
        with _scan_queue_lock:
            _scan_queued_ids.discard(library_id)
            _scan_pending_roots.pop(library_id, None)

# ── FOLDER WATCHING ──
# library_watch.py reports the folders that changed in a library (a new manga,
# a new chapter/volume in a manga, 2026-11-10); only those folders are
# rescanned (run_scan roots), through the same scan queue as a Reload, so the
# "wait until the copy has finished" rule applies (to those folders only).
def _watch_folders_enabled() -> bool:
    return load_app_data_cached().get("watch_folders_enabled", True)


def _watch_libraries() -> list:
    return load_app_data_cached().get("libraries", [])


def _watch_manga_dirs(library_id) -> list:
    """The library's recorded manga folders (nested manga included)."""
    mangas = load_app_data_cached().get("manga_data", {}).get(str(library_id), {}).get("mangas", [])
    # A manga that is one archive file has a file path; the watcher skips
    # anything that isn't a folder.
    return [m["path"] for m in mangas if m.get("path")]


def _watched_library_changed(library_id, roots, path: str) -> bool:
    """roots: folders to rescan, None = the whole library. False = try again
    later (this library is scanning now, so a change made after the scan walked
    past it would be missed)."""
    if library_id in _scan_running:
        return False
    if library_id in _extraction_running:
        return True  # auto-extraction queues its own follow-up scan
    if not enqueue_library_scan(library_id, roots=roots):
        return False
    what = "whole library" if roots is None else f"{len(roots)} folder(s)"
    print(f"[Watch] Library {library_id} changed ({path}): scan queued ({what}).")
    return True


_library_watcher = library_watch.LibraryWatcher(
    _watch_libraries, _watched_library_changed, _watch_folders_enabled, _watch_manga_dirs)

templates = Jinja2Templates(directory="templates")

# ── COVER IMAGES ──
# Served through an authenticated route rather than a plain StaticFiles mount:
# cover art for a denied library / blocked manga is the same content leak as
# the JSON endpoints, just as image bytes instead of text.
@app.get("/covers/{library_id}/{manga_name}/{filename}")
def get_cover_image(request: Request, library_id: int, manga_name: str, filename: str):
    username = auth.get_opds_user(request)
    if username is None:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Not found"}, status_code=404)

    lib_manga_data = load_app_data_cached().get("manga_data", {}).get(str(library_id))
    manga = next((m for m in (lib_manga_data or {}).get("mangas", []) if m.get("name") == manga_name), None)
    if manga and auth.is_manga_blocked(username, load_manga_dims_cached(library_id, manga_name).get("tags", [])):
        return JSONResponse({"error": "Not found"}, status_code=404)

    covers_dir = get_covers_dir()
    if not covers_dir:
        return JSONResponse({"error": "Not found"}, status_code=404)

    covers_root = os.path.realpath(covers_dir)
    manga_dir   = os.path.realpath(os.path.join(covers_root, str(library_id), manga_name))
    if os.path.commonpath([covers_root, manga_dir]) != covers_root:
        return JSONResponse({"error": "Not found"}, status_code=404)
    file_path = os.path.realpath(os.path.join(manga_dir, filename))
    if os.path.commonpath([manga_dir, file_path]) != manga_dir:
        return JSONResponse({"error": "Not found"}, status_code=404)
    if not os.path.isfile(file_path):
        return JSONResponse({"error": "Not found"}, status_code=404)

    # Every cover_url/cover_url_large this app hands out (see
    # _cover_urls_for) carries a ?v= tag derived from this exact file's own
    # mtime -- so a request whose v matches what's on disk right now is
    # asking for content that, by construction, can never change without
    # also changing its own URL. That's safe to cache as hard as the
    # thumbnails already are (immutable, no revalidation round-trip ever
    # needed again) instead of the old always-revalidate model, which forced
    # a fresh network round-trip for this image on literally every page that
    # showed it, no matter how recently it had already been loaded.
    #
    # A request with no v, or a stale one (an old cached HTML page from
    # before a rescan/re-fetch changed this cover), falls back to the
    # previous validator-based behavior -- ETag from the file's own mtime,
    # so a genuinely regenerated cover (rescan, re-fetched metadata, admin
    # picking a different cover) is still picked up on the very next load,
    # never served stale.
    current_version = _cover_file_version(file_path)
    if request.query_params.get("v") == current_version:
        headers = {"Cache-Control": "private, max-age=31536000, immutable"}
        return FileResponse(file_path, headers=headers)

    etag = f'"{os.path.getmtime(file_path)}"'
    headers = {"Cache-Control": "private, no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(file_path, headers=headers)

# ── DATA MODELS ──
class Library(BaseModel):
    id: int
    name: str
    path: Optional[str] = None
    paths: Optional[List[str]] = None

class AppData(BaseModel):
    data_path: str
    libraries: List[Library] = []

# ── DATA.JSON HELPERS ──
# data_path is stored separately in a bootstrap file so we know where to find data.json
BOOTSTRAP_FILE = "bootstrap.json"

_DATA_PATH_CACHE = {}   # bootstrap.json is read once, not on every call (2026-11-19: ~20 disk reads per page load hit the swap stall)

def get_data_path() -> Optional[str]:
    if "v" in _DATA_PATH_CACHE:
        return _DATA_PATH_CACHE["v"]
    if not os.path.exists(BOOTSTRAP_FILE):
        return None
    with open(BOOTSTRAP_FILE, "r") as f:
        v = json.load(f).get("data_path")
    _DATA_PATH_CACHE["v"] = v
    return v

def get_data_file() -> Optional[str]:
    data_path = get_data_path()
    if not data_path:
        return None
    return os.path.join(data_path, "data.json")

def load_app_data() -> dict:
    data_file = get_data_file()
    if not data_file or not os.path.exists(data_file):
        return {"data_path": get_data_path() or "", "libraries": []}
    with open(data_file, "r") as f:
        return json.load(f)

# Keyed by data_file's own mtime -> parsed dict, same pattern as
# _dims_read_cache below (see its own comment for the full reasoning) --
# only ever used by read-only call sites, never anything that later calls
# save_app_data() on the same object, for the identical reason that cache
# is scoped the same way. 2026-09-22: found the same class of bug the
# 2026-09-19 dims work fixed, just for data.json instead -- get_cover_image()
# re-parsed the WHOLE app data.json (libraries + every library's full manga
# index) from scratch on every single cover request, plus a linear O(n) scan
# to find the one manga, with zero caching -- and the search screen can fire
# 50-150+ of these in a burst (one per visible cover tile), which is what
# was actually behind "covers take 5-10 seconds to load".
_app_data_cache = None  # (mtime, data) or None if never read yet


def load_app_data_cached() -> dict:
    """Read-only accessor -- callers must treat the returned dict as
    read-only (see _dims_read_cache's identical convention for
    load_manga_dims_cached). Falls back to an uncached load_app_data() call
    if the file's mtime can't be read (matches load_app_data's own
    missing-file behavior) rather than caching a guess."""
    global _app_data_cache
    data_file = get_data_file()
    if not data_file:
        return load_app_data()
    try:
        mtime = os.path.getmtime(data_file)
    except OSError:
        return load_app_data()
    if _app_data_cache is not None and _app_data_cache[0] == mtime:
        return _app_data_cache[1]
    data = load_app_data()
    _app_data_cache = (mtime, data)
    return data

def save_app_data(data: dict):
    data_file = get_data_file()
    if not data_file:
        return
    os.makedirs(os.path.dirname(data_file), exist_ok=True)
    with open(data_file, "w") as f:
        json.dump(data, f, indent=2)

# ── MANGA DIMS FILE HELPERS ──
def get_manga_dims_file(library_id: int, manga_name: str) -> Optional[str]:
    covers_dir = get_covers_dir()
    if not covers_dir:
        return None
    return os.path.join(covers_dir, str(library_id), manga_name, "dims.json")

def load_manga_dims(library_id: int, manga_name: str) -> dict:
    path = get_manga_dims_file(library_id, manga_name)
    if not path or not os.path.exists(path):
        return {"chapters": {}, "tags": [], "genres": [], "description": ""}
    with open(path, "r") as f:
        return json.load(f)

def _safe_load_manga_dims(library_id: int, manga_name: str) -> dict:
    """Scanning-only wrapper around load_manga_dims -- a dims.json can be left
    truncated if the process is killed mid-write (save_manga_dims is now
    atomic going forward, but a file corrupted before that fix, or by some
    other means, still needs to not take the whole scan down). Every
    "is this manga/chapter/volume unchanged" comparison in scan_library
    already treats an absent per-item mtime as "must reprocess" -- returning
    the same empty shape load_manga_dims already returns for a genuinely
    missing file makes those checks naturally force a full rebuild of this
    one manga's chapters/pages/cover from the real source files, self-healing
    the corrupted file as a side effect of the normal rescan-if-changed path.
    This does NOT recover tags/genres/description -- those aren't derivable
    from the source images, so if the corrupted write had ever saved
    different values than what's recoverable from a backup, they're gone.
    Used by scan_library/relocate_dims_paths/prerender_pdf_pages_for_library, where
    "treat as empty and let the existing rescan-if-changed logic rebuild it"
    is exactly the right behavior. Permission checks keep calling
    load_manga_dims directly and keep failing loudly on real corruption,
    since silently treating a corrupted file's tags as empty there could
    surface a manga a blocked-tag was supposed to hide. Listing/serving
    routes use _load_dims_or_flag_for_repair (below) instead -- same
    detection, but skips the manga from the response rather than showing it
    with fabricated-empty data."""
    try:
        return load_manga_dims(library_id, manga_name)
    except json.JSONDecodeError as e:
        print(f"[ScanLib] CORRUPTED dims.json for '{manga_name}' (library {library_id}): {e} "
              f"-- treating as empty and rebuilding from source this scan. "
              f"Manually-added tags/genres/description for this manga are lost unless a backup exists.")
        return {"chapters": {}, "tags": [], "genres": [], "description": ""}

# Keyed by dims.json's own path -> (mtime at last read, parsed dict). Shared
# by every READ-ONLY dims accessor below (_load_dims_or_flag_for_repair and
# load_manga_dims_cached) -- both are thin wrappers around _read_dims_cached,
# differing only in how they handle a corrupted file. Never used by
# load_manga_dims' other, mutate-then-save call sites elsewhere (tag/genre
# edits, metadata apply, scan_library, cover processing, renames...) --
# sharing a cached object across a mutate-then-save request would let one
# request's in-progress edit leak into another's read before it's ever
# saved, which is exactly the kind of race the whole point of this cache is
# NOT to introduce. mtime-keyed so a real rescan-driven rewrite
# (save_manga_dims always does an atomic replace, which always bumps mtime)
# is picked up on the very next read with no separate invalidation hook
# needed anywhere.
#
# Confirmed live (2026-09-19) as the actual cause behind "switching library
# tabs / searching / going back is slow": a library with many large-webtoon
# dims.json files (one real example: 152 manga, 60MB combined) meant every
# hit to one of the read-only listing/detail endpoints below did up to N
# separate full JSON parses -- not disk I/O (the files are OS-page-cache-hot)
# but the CPU-bound parsing itself, made much more noticeable once both
# containers were capped to 0.75 CPU cores. A single manga's own dims.json
# can be large enough on its own to matter too (one real example: a 308-
# chapter webtoon's dims.json is 4MB, ~30-80ms to parse alone under the CPU
# cap) -- confirmed via the manga detail page reading it up to four separate
# times in one navigation (the page route twice, plus two of its own
# fetches), which is why "going back" specifically stayed slow after the
# listing endpoints were fixed. Naturally bounded by manga count (one entry
# per manga ever seen), unlike the page/thumbnail caches elsewhere in this
# file -- no eviction needed. Warmed proactively at startup by
# _warm_dims_read_cache() so even the very first request after a restart
# benefits, not just the second one for a given manga.
_dims_read_cache: dict = {}

# TEMPORARY diagnostic kill-switch (2026-09-20) -- flip to True to bypass
# _dims_read_cache entirely (every call re-reads+re-parses from disk, same
# as before the 2026-09-19 caching work) so a live reader-performance issue
# can be tested with the cache ruled out as a variable. Revert to False
# (or remove this flag) once that test is done -- not meant to stay on.
_DIMS_CACHE_DISABLED = False


def _read_dims_cached(path: str) -> dict:
    """The actual cache-check-then-parse logic, keyed on the file's own
    mtime. Raises json.JSONDecodeError on a corrupted file, exactly like a
    plain open()+json.load() would -- callers decide how to handle that,
    see _load_dims_or_flag_for_repair vs. load_manga_dims_cached below."""
    if _DIMS_CACHE_DISABLED:
        with open(path, "r") as f:
            return json.load(f)

    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if mtime is not None:
        cached = _dims_read_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]

    with open(path, "r") as f:
        dims = json.load(f)

    if mtime is not None:
        _dims_read_cache[path] = (mtime, dims)
    return dims


def load_manga_dims_cached(library_id: int, manga_name: str) -> dict:
    """Read-only cached variant of load_manga_dims -- for GET endpoints that
    only ever read from the result (get_manga, get_chapters, get_volumes,
    get_manga_dims, manga_detail()'s own page route). Do NOT use this for
    any call site that mutates the returned dict before calling
    save_manga_dims() -- see _dims_read_cache's own comment for why. A
    corrupted file raises json.JSONDecodeError same as load_manga_dims
    always has -- unlike _load_dims_or_flag_for_repair below, this doesn't
    hide/repair it, since a single-manga page 500ing on its own corrupted
    file is the existing, unchanged behavior this is a drop-in replacement
    for."""
    path = get_manga_dims_file(library_id, manga_name)
    if not path or not os.path.exists(path):
        return {"chapters": {}, "tags": [], "genres": [], "description": ""}
    return _read_dims_cached(path)


def _load_dims_or_flag_for_repair(library_id: int, manga_name: str) -> Optional[dict]:
    """Listing/serving-path-safe dims loader. A corrupted dims.json here
    would otherwise 500 the entire request -- e.g. one bad manga taking down
    a whole library tab's listing for every user, which is the actual bug
    report this exists for. Returns None on corruption; the caller must skip
    this manga from whatever it's building (never substitute an empty dict --
    that would read as "no tags", which could surface a manga a blocked tag
    was supposed to hide). Also enqueues a repair rescan of the whole
    library (see enqueue_library_scan), same as the startup self-heal check,
    so the very next request sees it repaired instead of it staying
    invisible until someone happens to trigger a manual Reload.

    Cached (see _dims_read_cache above) -- callers must treat the returned
    dict as read-only."""
    path = get_manga_dims_file(library_id, manga_name)
    if not path or not os.path.exists(path):
        return {"chapters": {}, "tags": [], "genres": [], "description": ""}

    try:
        return _read_dims_cached(path)
    except json.JSONDecodeError as e:
        # enqueue_library_scan() already atomically dedupes -- a flood of
        # concurrent requests hitting this same corrupted manga only ever
        # gets ONE of them to actually enqueue (returns True), so only that
        # one logs/triggers the repair.
        if enqueue_library_scan(library_id):
            print(f"[Serving] CORRUPTED dims.json for '{manga_name}' (library {library_id}): {e} "
                  f"-- hiding it from this response and triggering a repair rescan.")
        return None

    if mtime is not None:
        _dims_read_cache[path] = (mtime, dims)
    return dims

def _is_manga_id_blocked(username: str, library_id: int, manga_id: str) -> bool:
    """
    Whether the manga behind this id carries one of the user's blocked tags.
    False (not blocked) if the manga can't be resolved — endpoints that only
    key off manga_id (bookmarks, reading history) already treat an unknown id
    as "nothing there" rather than an error.
    """
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id))
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None) if manga_data else None
    if not manga:
        return False
    dims = load_manga_dims_cached(library_id, manga["name"])
    return auth.is_manga_blocked(username, dims.get("tags", []))

def save_manga_dims(library_id: int, manga_name: str, data: dict):
    path = get_manga_dims_file(library_id, manga_name)
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Atomic write: if the process gets killed mid-write (container stop/OOM/
    # crash), the ONLY thing that can be left behind is a half-written .tmp
    # file -- the real path stays whichever complete version it was before,
    # never a truncated hybrid. os.replace is an atomic rename on both POSIX
    # and Windows. This is what a dims.json corruption from an interrupted
    # write actually looked like before this fix (main.py's own scan_library
    # history has a real example) -- prevention, not just detection.
    # Page counts before this write, to carry user page positions along when a
    # chapter/volume was replaced with a different number of pages (see
    # _rescale_page_positions). A 0 on either side (empty folder mid-copy,
    # unreadable file) is skipped: there's no proportion to keep.
    old_counts = {}
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                old_counts = _dims_page_counts(json.load(f))
        except Exception:
            old_counts = {}
    # Two-page reading layouts (blank pages, pairing shifts) point at page
    # numbers: one whose chapter/volume now has a different page count (or is
    # gone) is dropped, to be set again by hand (user's rule).
    layouts = data.get("book_layouts")
    if layouts:
        current = _dims_page_counts(data)
        for unit_id in [u for u, l in layouts.items() if current.get(u) != l.get("pages")]:
            del layouts[unit_id]
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)
    new_counts = _dims_page_counts(data)
    counts = {k: (old_counts[k], n) for k, n in new_counts.items()
              if old_counts.get(k) and n and old_counts[k] != n}
    if counts:
        try:
            _rescale_page_positions(library_id, make_id(manga_name), counts)
        except Exception as e:
            print(f"[ScanLib] Rescaling page positions failed for {manga_name}: {e}")

# ── SCANNING ──

def natural_sort_key(s):
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', s)]

def make_id(name: str) -> str:
    import hashlib
    return hashlib.sha1(name.encode('utf-8')).hexdigest()[:10]

def is_chapter_folder(name: str) -> bool:
    return bool(re.search(r'chapter', name, re.IGNORECASE))

# ── CHAPTER OR VOLUME MANGA (2026-10-30) ──
# A manga folder is a chapter manga when at least one item directly inside
# it (image subfolder, archive, PDF, EPUB; the name without extension)
# STARTS with a chapter word followed by a number. Then everything in it is
# a chapter ("Spin-off 1", "Extra" too); otherwise everything is a volume.
# Word boundary after the word, so "Chaos 3" / "Epilogue 2" don't count.
CHAPTER_WORD_RE = re.compile(r'^\s*(?:chapter|chap|ch|episode|ep)(?![a-z])[\s._#-]*(\d+(?:\.\d+)?)', re.I)
VOLUME_WORD_RE  = re.compile(r'^(?:volume|vol|v)(?![a-z])[\s._#-]*\d|^\d', re.I)

def is_chapter_name(name: str) -> bool:
    return bool(CHAPTER_WORD_RE.match(name))

def is_numbered_unit(name: str, manga_name: str, volumes: bool) -> bool:
    """Chapter-named (chapter manga) or volume-named (volume manga): the
    items END and COMPLETE look at, never a spin-off or extra. A volume is
    volume-named when, without the manga's own name in front, it starts
    with a volume word + number or with a number ("Title v01", "Title - 01")."""
    if not volumes:
        return is_chapter_name(name)
    s = name.strip()
    if manga_name and s.lower().startswith(manga_name.strip().lower()):
        s = s[len(manga_name.strip()):]
    return bool(VOLUME_WORD_RE.match(s.lstrip(" -_.~:")))

def chapter_sort_key(name: str) -> tuple:
    """Chapters order: chapter-named items first, by their number; then the
    rest (spin-offs, extras) by name."""
    m = CHAPTER_WORD_RE.match(name)
    if m:
        return (0, float(m.group(1)), natural_sort_key(name))
    return (1, 0.0, natural_sort_key(name))

def unit_sort_key(name: str, volumes: bool) -> tuple:
    """Order of a manga's volumes (by name) or chapters (chapter_sort_key)."""
    return (1, 0.0, natural_sort_key(name)) if volumes else chapter_sort_key(name)

ARCHIVE_EXTENSIONS = {'.cbz', '.cbr', '.zip', '.rar'}
IMAGE_EXTENSIONS   = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}

def is_archive(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in ARCHIVE_EXTENSIONS

def is_pdf(name: str) -> bool:
    return os.path.splitext(name)[1].lower() == '.pdf'

def is_epub(name: str) -> bool:
    return os.path.splitext(name)[1].lower() == '.epub'

def open_archive(path: str):
    """Return an open zipfile.ZipFile or rarfile.RarFile, or None on failure."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in {'.cbz', '.zip'}:
            return zipfile.ZipFile(path, 'r')
        elif ext in {'.cbr', '.rar'}:
            if not RAR_SUPPORT:
                print(f"[Archive] rarfile not installed, cannot open {path}")
                return None
            return rarfile.RarFile(path, 'r')
    except Exception as e:
        print(f"[Archive] Failed to open {path}: {e}")
    return None

def list_archive_images(arc) -> list:
    """Return natural-sorted list of image entry names inside an open archive."""
    try:
        names = arc.namelist()
    except Exception:
        return []
    images = [n for n in names if os.path.splitext(n)[1].lower() in IMAGE_EXTENSIONS]
    images.sort(key=lambda n: natural_sort_key(n))
    return images

def read_archive_entry_bytes(arc, entry_name: str) -> bytes | None:
    """Read raw bytes of one entry from an open archive."""
    try:
        return arc.read(entry_name)
    except Exception as e:
        print(f"[Archive] Failed to read entry {entry_name}: {e}")
        return None

def checkable_items_for_manga(dims: dict) -> list:
    """
    Build the ordered list of {"item_type", "item_id", "item_name",
    "source_path", "source_type"} for a manga's chapters/volumes — volumes
    take priority over chapters (a manga has one or the other, never both),
    sorted the same way the rest of the app orders them. Skips pdf/epub
    (both ComicInfo.xml reading and the integrity checker are a CBZ/CBR +
    loose-folder convention only — used by both find_comicinfo_for_manga()
    and the integrity-check background loop).
    """
    volumes = dims.get("volumes", {})
    chapters = dims.get("chapters", {})
    items = []
    if volumes:
        for vid, v in sorted(volumes.items(), key=lambda kv: natural_sort_key(kv[1].get("name", ""))):
            vol_type = v.get("source", "archive")
            if vol_type in ("archive", "loose") and v.get("path"):
                items.append({
                    "item_type": "volume", "item_id": vid, "item_name": v.get("name", vid),
                    "source_path": v["path"], "source_type": vol_type,
                })
    elif chapters:
        for cid, c in sorted(chapters.items(), key=lambda kv: chapter_sort_key(kv[1].get("name", ""))):
            # PDF/EPUB chapters are left out, same as PDF/EPUB volumes above.
            if c.get("path") and c.get("source") not in ("pdf", "epub"):
                source_type = "archive" if c.get("source") == "archive" else "loose"
                items.append({
                    "item_type": "chapter", "item_id": cid, "item_name": c.get("name", cid),
                    "source_path": c["path"], "source_type": source_type,
                    # case1: this chapter's subfolder inside the shared
                    # archive — scopes the integrity check to the chapter,
                    # same as thumbnails/page-serving use it. Empty for
                    # case3 (one archive per chapter) and loose.
                    "prefix": c.get("prefix", ""),
                })
    return items

def manga_content_counts(dims: dict) -> tuple[int, int, int]:
    """(pages, chapters, volumes) for one manga's dims.json. A manga has
    chapters or volumes, never both (same assumption as
    checkable_items_for_manga), so exactly one of the latter two is nonzero.
    PDF/EPUB volumes still carry a "pages" list in dims.json same as
    archive/loose ones, so this needs no format check."""
    volumes  = dims.get("volumes") or {}
    chapters = dims.get("chapters") or {}
    buckets  = volumes or chapters
    pages    = sum(len(v.get("pages", [])) for v in buckets.values())
    return pages, len(chapters), len(volumes)

def manga_pages_read(dims: dict, history_entry: dict, is_volume_manga: bool) -> int:
    """Pages read so far for one manga, given its dims.json and the user's
    reading_history entry for it (furthest_chapter/furthest_volume) -- sums
    the page counts of every chapter/volume up to and including the
    furthest one read, in the same natural-sort order used everywhere else
    (chapter list, get_category_list's progress %, etc.). Deliberately a
    real page sum, not a chapter-count ratio -- chapters vary a lot in
    length, so "read 3 of 10 chapters" and "read 3 of 10 chapters' worth of
    pages" can differ substantially."""
    buckets = dims.get("volumes" if is_volume_manga else "chapters") or {}
    if not buckets:
        return 0
    ordered_ids = sorted(buckets.keys(), key=lambda k: unit_sort_key(buckets[k].get("name", k), is_volume_manga))
    furthest_id = history_entry.get("furthest_volume" if is_volume_manga else "furthest_chapter")
    if not furthest_id or furthest_id not in ordered_ids:
        return 0
    furthest_idx = ordered_ids.index(furthest_id) + 1
    return sum(len(buckets[k].get("pages", [])) for k in ordered_ids[:furthest_idx])

def _prune_stale_reading_history(library_id: int, manga_id: str, dims: dict, stale_ids: set) -> None:
    """
    A chapter/volume pruned from dims.json (see the loose-manga prune logic
    in _register_loose_manga) can still be sitting in some user's reading
    history, marked completed from before it was removed -- completed_chapter_count
    keeps counting it while total_chapters (a live len(dims.get("chapters"))
    read) shrinks by one, so "X of Y read" can end up over 100% forever with
    no rescan ever able to fix it, since the stale id is gone from dims and
    would never again match anything found on disk. Strips exactly the
    pruned ids from every user's own chapters map for this manga and
    recomputes furthest_chapter/furthest_chapter_name from what's left,
    same "highest position still marked completed, walked in current dims
    order" convention save_reading_progress itself uses.
    """
    if not stale_ids:
        return
    lib_key = str(library_id)
    source_dict = dims.get("chapters") or dims.get("volumes", {})
    ordered_ids = sorted(
        source_dict.keys(),
        key=lambda cid: chapter_sort_key(source_dict[cid].get("name", cid))
    )
    for user in auth._load_users().get("users", []):
        username = user.get("username")
        if not username:
            continue
        user_data = auth.load_user_data(username)
        entry = user_data.get("reading_history", {}).get(lib_key, {}).get(manga_id)
        if not entry or not entry.get("chapters"):
            continue
        removed = [cid for cid in stale_ids if cid in entry["chapters"]]
        if not removed:
            continue
        for cid in removed:
            del entry["chapters"][cid]
            (entry.get("avg_times") or {}).pop(cid, None)
            (entry.get("reads") or {}).pop(cid, None)
        furthest, furthest_name = None, None
        for cid in ordered_ids:
            if entry["chapters"].get(cid, {}).get("completed"):
                furthest, furthest_name = cid, source_dict[cid].get("name")
        entry["furthest_chapter"]      = furthest
        entry["furthest_chapter_name"] = furthest_name
        print(f"[ScanLib] Pruned {len(removed)} stale completed-chapter record(s) from {username}'s reading history for {manga_id}")
        auth.save_user_data(username, user_data)

def _remap_renamed_volume_ids(library_id: int, manga_id: str, id_map: dict[str, str],
                               new_names: dict[str, str]) -> None:
    """
    A volume folder renamed by the "Rename volumes" library setting (see
    _apply_volume_renames) changes that volume's id, since ids are a hash
    of the folder name (make_id). Unlike _prune_stale_reading_history
    above (which drops a truly-gone id), this MOVES every reference to the
    old id onto the new one, so reading progress survives a pure rename --
    it's the same content under a shorter/reshuffled name, not new or
    removed content.

    Touches every place a volume id is referenced per-user: the completion
    map (entry["chapters"], despite the name -- volume-type manga reuses
    this same key, see save_reading_progress), last_volume_id/_name,
    furthest_volume/_name, and bookmarks (each bookmark's start/end carries
    a chapterId that's really a volume id for volume-type manga).

    new_names maps new_id -> new display name, so the cached *_name fields
    (last_volume_name/furthest_volume_name) get refreshed alongside their
    id, not just the id itself -- a rename-only pass never touches
    save_reading_progress, so nothing else would ever correct a stale
    cached name until the user's next real read on that exact volume.
    """
    if not id_map:
        return
    lib_key = str(library_id)
    bm_key = f"{library_id}:{manga_id}"
    for user in auth._load_users().get("users", []):
        username = user.get("username")
        if not username:
            continue
        user_data = auth.load_user_data(username)
        changed = False

        entry = user_data.get("reading_history", {}).get(lib_key, {}).get(manga_id)
        if entry:
            chapters = entry.get("chapters") or {}
            for old_id, new_id in id_map.items():
                if old_id in chapters:
                    ch_entry = chapters.pop(old_id)
                    if ch_entry.get("name") is not None and new_id in new_names:
                        ch_entry["name"] = new_names[new_id]
                    chapters[new_id] = ch_entry
                    changed = True
            for field in ("avg_times", "reads"):
                stored = entry.get(field) or {}
                for old_id, new_id in id_map.items():
                    if old_id in stored:
                        stored[new_id] = stored.pop(old_id)
                        changed = True
            if entry.get("last_volume_id") in id_map:
                new_id = id_map[entry["last_volume_id"]]
                entry["last_volume_id"] = new_id
                if new_id in new_names:
                    entry["last_volume_name"] = new_names[new_id]
                changed = True
            if entry.get("furthest_volume") in id_map:
                new_id = id_map[entry["furthest_volume"]]
                entry["furthest_volume"] = new_id
                if new_id in new_names:
                    entry["furthest_volume_name"] = new_names[new_id]
                changed = True
            # Chapters too (the END rename, see SERIES STATUS).
            for id_key, name_key in (("last_chapter_id", "last_chapter_name"),
                                     ("furthest_chapter", "furthest_chapter_name")):
                if entry.get(id_key) in id_map:
                    new_id = id_map[entry[id_key]]
                    entry[id_key] = new_id
                    if new_id in new_names:
                        entry[name_key] = new_names[new_id]
                    changed = True

        bookmarks = user_data.get("bookmarks", {}).get(bm_key)
        if bookmarks:
            for bm in bookmarks:
                for side in ("start", "end"):
                    pos = bm.get(side)
                    if pos and pos.get("chapterId") in id_map:
                        pos["chapterId"] = id_map[pos["chapterId"]]
                        changed = True

        if changed:
            print(f"[ScanLib] Remapped {len(id_map)} renamed-volume id(s) in {username}'s data for {manga_id}")
            auth.save_user_data(username, user_data)

def _dims_page_counts(dims: dict) -> dict[str, int]:
    """{chapter_or_volume_id: page count} across both buckets."""
    return {k: len(v.get("pages") or []) for bucket in ("chapters", "volumes")
            for k, v in (dims.get(bucket) or {}).items()}

def _rescale_page(page: int, old_count: int, new_count: int) -> int:
    """Same relative position in a chapter/volume whose page count changed:
    page 10 of 100 (index 9) in a chapter now 10 pages long -> index 0."""
    return min(new_count - 1, max(0, int(page * new_count / old_count)))

def _rescale_page_positions(library_id: int, manga_id: str, counts: dict[str, tuple[int, int]]) -> None:
    """
    A chapter/volume replaced with one of a different page count (same
    folder/file name, so same id) keeps every per-user page position in the
    same PROPORTION through it: bookmark start/end pageIdx, the resume page
    (last_page, when last_chapter_id/last_volume_id is that item) and the
    per-item last_page. counts maps id -> (old_count, new_count). Called
    from save_manga_dims, so every scan path (loose/archive/PDF/EPUB) gets
    it. Pages-read / total-pages stats need nothing here: they're computed
    live from dims.json (manga_pages_read / manga_content_counts).
    """
    lib_key = str(library_id)
    bm_key = f"{library_id}:{manga_id}"
    for user in auth._load_users().get("users", []):
        username = user.get("username")
        if not username:
            continue
        user_data = auth.load_user_data(username)
        changed = False

        entry = user_data.get("reading_history", {}).get(lib_key, {}).get(manga_id)
        if entry:
            last_id = entry.get("last_chapter_id") or entry.get("last_volume_id")
            if last_id in counts and entry.get("last_page"):
                entry["last_page"] = _rescale_page(entry["last_page"], *counts[last_id])
                changed = True
            for item_id, ch_entry in (entry.get("chapters") or {}).items():
                if item_id in counts and ch_entry.get("last_page"):
                    ch_entry["last_page"] = _rescale_page(ch_entry["last_page"], *counts[item_id])
                    changed = True
            # A read in progress holds page times by page number: they don't
            # fit the new pages, so that read is dropped.
            for item_id in [k for k in (entry.get("reads") or {}) if k in counts]:
                del entry["reads"][item_id]
                changed = True

        for bm in user_data.get("bookmarks", {}).get(bm_key) or []:
            for side in ("start", "end"):
                pos = bm.get(side)
                if pos and pos.get("chapterId") in counts and pos.get("pageIdx"):
                    pos["pageIdx"] = _rescale_page(pos["pageIdx"], *counts[pos["chapterId"]])
                    changed = True

        if changed:
            print(f"[ScanLib] Rescaled page positions in {username}'s data for {manga_id} "
                  f"({len(counts)} chapter(s)/volume(s) changed page count)")
            auth.save_user_data(username, user_data)

def _carry_over_replaced(dims: dict, bucket: str, manga_name: str, removed: dict[str, dict],
                         added_ids: set[str]) -> tuple[dict, dict, dict, set]:
    """
    A chapter/volume replaced by a copy with another name (nyaa-server's
    upgrades delete "Volume 05" and the user moves in "Black Summoner 05
    (danke-Empire)", 2026-10-13) gets a new id, so its reading progress would
    be pruned with the old one. Each removed item with a number is noted in
    dims[f"replaced_{bucket}"] (number -> old id, name, page count), kept
    across scans since the new copy can arrive scans later; a new item with
    that number takes its place: (id_map, new_names, page counts) for
    _remap_renamed_volume_ids and _rescale_page_positions. Returns those plus
    the removed ids now noted, whose history must not be pruned.
    """
    is_vol = bucket == "volumes"
    noted = dims.setdefault(f"replaced_{bucket}", {})
    kept = set()
    for old_id, entry in removed.items():
        number = _unit_number(entry.get("name", ""), manga_name, is_vol)
        if number is not None:
            noted[f"{number:g}"] = {"id": old_id, "name": entry.get("name"),
                                    "pages": len(entry.get("pages") or [])}
            kept.add(old_id)
    id_map, new_names, counts = {}, {}, {}
    for new_id in added_ids:
        entry = dims[bucket][new_id]
        number = _unit_number(entry.get("name", ""), manga_name, is_vol)
        old = noted.pop(f"{number:g}", None) if number is not None else None
        if old is None:
            continue
        print(f"[ScanLib] '{entry.get('name')}' replaces '{old['name']}': carrying reading progress over")
        id_map[old["id"]] = new_id
        new_names[new_id] = entry.get("name")
        new_count = len(entry.get("pages") or [])
        if old["pages"] and new_count and old["pages"] != new_count:
            counts[new_id] = (old["pages"], new_count)
    if not noted:
        dims.pop(f"replaced_{bucket}")
    return id_map, new_names, counts, kept


def _apply_volume_renames(library_id: int, manga_path: str, manga_name: str, manga_id: str,
                           classification: dict) -> None:
    """
    Opt-in per-library setting (library["rename_volumes"]) -- case2 (volume)
    loose manga only, per explicit request. Runs BEFORE the normal
    unchanged/changed detection in _register_loose_manga so that renamed-
    but-otherwise-untouched volumes are recognized as unchanged afterward
    (the id remap below moves each volume's stored mtime onto its new id
    first). See volume_rename.py for the actual parse/decode/recompact
    logic -- this function only does the filesystem rename + dims.json key
    move + reading-history/bookmark remap, using that module's decisions.

    Mutates classification["content_subfolders"] in place so every caller
    downstream (including this same scan pass) sees the final, already-
    renamed folder names.
    """
    dirnames = classification.get("content_subfolders", [])
    if not dirnames:
        return

    def _rename_order_key(dirname: str):
        # Sort by the PARSED volume number, not natural_sort_key on the raw
        # text -- a library mid-transition (some folders already renamed to
        # "Volume NN", a freshly-dropped-in one still "Manga Name NN") has
        # inconsistent prefixes, so comparing raw text ("manga name " vs
        # "volume ") sorts on the prefix before ever reaching the number,
        # putting a new volume 25 before volume 01. Unparseable names are
        # excluded from the provider chain entirely regardless of where they
        # land here, so their own ordering only needs to be stable, not exact.
        parsed = volume_rename.parse_volume_name(dirname, manga_name)
        if parsed is not None:
            return (0, parsed[0])
        return (1, natural_sort_key(dirname))

    ordered = sorted(dirnames, key=_rename_order_key)
    # Each volume's provider as last resolved (volume number -> provider), so a
    # volume replaced with another provider's copy doesn't move the volumes
    # before it to that provider (see volume_rename.resolve_volume_providers).
    dims = _safe_load_manga_dims(library_id, manga_name)
    stored_providers = dims.get("volume_providers") or {}
    known = {int(k): v for k, v in stored_providers.items()}
    renamed = volume_rename.compute_renamed_volumes([(d, d) for d in ordered], manga_name, known)

    dims_changed = False
    id_map: dict[str, str] = {}
    new_names: dict[str, str] = {}
    for old_dirname in ordered:
        new_name = renamed.get(old_dirname)
        if new_name is None or new_name == old_dirname:
            continue
        old_path = os.path.join(manga_path, old_dirname)
        new_path = os.path.join(manga_path, new_name)
        if os.path.exists(new_path):
            print(f"[ScanLib] Rename-volumes: skipping '{old_dirname}' -> '{new_name}' "
                  f"(destination already exists)")
            continue
        try:
            os.rename(old_path, new_path)
        except OSError as e:
            print(f"[ScanLib] Rename-volumes: failed to rename '{old_dirname}' -> '{new_name}': {e}")
            continue

        print(f"[ScanLib] Renamed volume: '{old_dirname}' -> '{new_name}'")
        old_vol_id = make_id(manga_name + ":vol:" + old_dirname)
        new_vol_id = make_id(manga_name + ":vol:" + new_name)
        volumes = dims.setdefault("volumes", {})
        if old_vol_id in volumes:
            vol_entry = volumes.pop(old_vol_id)
            vol_entry["name"] = new_name
            vol_entry["path"] = new_path
            volumes[new_vol_id] = vol_entry
        dims_changed = True
        id_map[old_vol_id] = new_vol_id
        new_names[new_vol_id] = new_name

        idx = classification["content_subfolders"].index(old_dirname)
        classification["content_subfolders"][idx] = new_name

    final = sorted(classification["content_subfolders"], key=_rename_order_key)
    providers = {str(n): p for n, p in
                 volume_rename.resolve_volume_providers([(d, d) for d in final], manga_name, known).items()}
    if providers != stored_providers:
        dims["volume_providers"] = providers
        dims_changed = True
    if dims_changed:
        save_manga_dims(library_id, manga_name, dims)
    if id_map:
        _remap_renamed_volume_ids(library_id, manga_id, id_map, new_names)

# ── SERIES STATUS (2026-10-08) ──
# A manual Fetch Metadata apply with an AniList/MangaDex match links the
# manga to that entry (dims["series_link"] = {"anilist": id, "mangadex": id}).
# Its publication status is read then, and again whenever a scan finds the
# number of chapters/volumes changed (dims["series_status"], see
# metadata_fetch.fetch_series_status). The detail page shows it as a tag,
# for linked manga only. When the series is finished and the library has
# up to its final volume (chapter), the last one's name gets " END" (the
# COMPLETE flag), moved off an older one when a later one arrives; never
# for a cancelled series. Needs the manga's own folder and write access,
# like Rename volumes.

def _series_units(dims: dict) -> tuple[bool, dict]:
    """(volume manga?, its volumes or chapters by id)."""
    if dims.get("volumes"):
        return True, dims["volumes"]
    return False, dims.get("chapters") or {}


def _ends_with_end(name: str) -> bool:
    return name.split()[-1:] == ["END"]


def _unit_number(name: str, manga_name: str, volumes: bool) -> float | None:
    """The volume/chapter number in a folder or file name, or None."""
    bare = name.rsplit("END", 1)[0].strip() if _ends_with_end(name) else name
    if volumes:
        parsed = volume_rename.parse_volume_name(bare, manga_name)
        if parsed:
            return float(parsed[0])
    s = bare[len(manga_name):] if bare.lower().startswith(manga_name.lower()) else bare
    s = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', s)
    m = (re.search(r'(?:chapter|ch\.?|volume|vol\.?|v)\s*(\d+(?:\.\d+)?)', s, re.I)
         or re.search(r'(\d+(?:\.\d+)?)', s))
    return float(m.group(1)) if m else None


def _rename_unit(library_id: int, manga: dict, dims: dict, volumes: bool, unit_id: str, new_stem: str) -> bool:
    """Renames one chapter/volume (folder, or file keeping its extension)
    and carries everything keyed by its id over to the new id: its dims
    entry, a two-page layout, and every user's reading history and
    bookmarks (_remap_renamed_volume_ids). Caller saves dims."""
    bucket = dims["volumes" if volumes else "chapters"]
    entry = bucket.get(unit_id) or {}
    old_path = entry.get("path") or ""
    if not os.path.exists(old_path):
        return False
    parent = os.path.dirname(old_path)
    new_path = os.path.join(parent, new_stem if os.path.isdir(old_path) else new_stem + os.path.splitext(old_path)[1])
    if os.path.exists(new_path):
        print(f"[SeriesStatus] Not renaming '{old_path}': '{new_path}' already exists")
        return False
    try:
        os.rename(old_path, new_path)
    except OSError as e:
        print(f"[SeriesStatus] Could not rename '{old_path}': {e}")
        return False
    print(f"[SeriesStatus] Renamed '{os.path.basename(old_path)}' -> '{os.path.basename(new_path)}'")
    new_id = make_id(manga["name"] + (":vol:" if volumes else ":") + new_stem)
    entry = bucket.pop(unit_id)
    entry["name"] = new_stem
    entry["path"] = new_path
    bucket[new_id] = entry
    layouts = dims.get("book_layouts") or {}
    if unit_id in layouts:
        layouts[new_id] = layouts.pop(unit_id)
    _remap_renamed_volume_ids(library_id, manga["id"], {unit_id: new_id}, {new_id: new_stem})
    return True


def _store_series_status(dims: dict, info: dict) -> None:
    _, units = _series_units(dims)
    dims["series_status"] = {**info, "checked": datetime.now().isoformat(), "units": len(units)}


def _apply_series_end(library_id: int, manga: dict, dims: dict) -> bool:
    """Puts END on the last chapter/volume of a finished series the library
    has completely (see SERIES STATUS). True when something was renamed;
    dims is saved then. Call with _scan_exec_lock held."""
    st = dims.get("series_status") or {}
    folder = manga.get("path") or ""
    if st.get("status") != "completed" or manga.get("manga_type") == "oneshot" or not os.path.isdir(folder):
        return False
    volumes, units = _series_units(dims)
    final = st.get("volumes" if volumes else "chapters")
    if not units or not final:
        return False
    # Only chapter-named (volume-named) items count: a spin-off or extra
    # never sets the highest number and never gets END.
    units = _numbered_units(units, manga["name"], volumes)
    numbers = [n for n in (_unit_number(u.get("name", ""), manga["name"], volumes) for u in units.values()) if n is not None]
    if not numbers or int(max(numbers)) < int(final):
        return False
    if int(max(numbers)) > int(final):
        # More than the series' final count: the link points at another
        # series (a spin-off), so its status says nothing about this one.
        print(f"[SeriesStatus] Not marking '{manga['name']}' END: library goes up to {max(numbers):g}, "
              f"linked series ends at {final:g} (wrong link?)")
        return False
    ordered = sorted(units.items(), key=lambda kv: unit_sort_key(_strip_end(kv[1].get("name", "")), volumes))
    last_id = ordered[-1][0]
    folder_mtime_before = os.path.getmtime(folder)
    renamed = False
    for uid, u in ordered[:-1]:
        name = u.get("name", "")
        if _ends_with_end(name):
            renamed |= _rename_unit(library_id, manga, dims, volumes, uid, re.sub(r'[\s-]*END$', '', name))
    last_name = units[last_id].get("name", "") if last_id in units else ""
    if last_name and not _ends_with_end(last_name):
        renamed |= _rename_unit(library_id, manga, dims, volumes, last_id, last_name + " END")
    if renamed:
        save_manga_dims(library_id, manga["name"], dims)
        _keep_folder_unchanged(manga, folder, folder_mtime_before)
        manga["is_complete"] = _is_complete(dims, manga["name"])
    return renamed


def _strip_end(name: str) -> str:
    return name.rsplit("END", 1)[0].strip() if _ends_with_end(name) else name


def _numbered_units(units: dict, manga_name: str, volumes: bool) -> dict:
    """The chapter-named (volume-named) items, or all of them when none is
    (e.g. chapters inside one archive named "Vol.1 Chapter 3")."""
    named = {k: u for k, u in units.items()
             if is_numbered_unit(_strip_end(u.get("name", "")), manga_name, volumes)}
    return named or units


def _is_complete(dims: dict, manga_name: str = "") -> bool:
    """COMPLETE: the last chapter-named chapter (volume-named volume) ends
    with the word END; spin-offs/extras sorted after it don't matter."""
    volumes, units = _series_units(dims)
    if not units:
        return False
    units = _numbered_units(units, manga_name, volumes)
    last = sorted(units.values(), key=lambda u: unit_sort_key(_strip_end(u.get("name", "")), volumes))[-1]
    return _ends_with_end(last.get("name", ""))


def completed_chapter_count(history_entry: dict) -> int:
    """How many chapters/volumes this user has actually marked completed
    for one manga -- a plain count, independent of order or gaps. This is
    the "X of Y chapters read" progress number; deliberately NOT derived
    from furthest_chapter/furthest_volume, which tracks the highest
    POSITION reached (used for manga_pages_read above) and can be a very
    different number if reading started mid-series (e.g. one chapter read
    at position 50/100 is 1 completed chapter, not "50% progress")."""
    return sum(1 for ch in history_entry.get("chapters", {}).values() if ch.get("completed"))

def is_volume_manga_type(manga: dict, dims: dict) -> bool:
    """case2, or a loose manga whose subfolders are volumes (manga_type is
    "loose" for those, so the type alone isn't enough)."""
    return manga.get("manga_type") == "case2" or bool(dims.get("volumes"))

def series_position(dims: dict, entry: dict, is_volume_manga: bool) -> dict | None:
    """Where the last read page sits in the whole series: {"percent" (one
    decimal), "name" (that chapter/volume)}, or None without a last read
    chapter/volume. The detail pages' "last read" bar and the manga tiles
    both show this percent."""
    buckets = dims.get("volumes" if is_volume_manga else "chapters") or {}
    last_id = entry.get("last_volume_id" if is_volume_manga else "last_chapter_id")
    ordered = sorted(buckets.keys(), key=lambda k: unit_sort_key(buckets[k].get("name", k), is_volume_manga))
    total = sum(len(buckets[k].get("pages") or []) for k in ordered)
    if last_id not in buckets or not total:
        return None
    before = 0
    for k in ordered:
        if k == last_id:
            break
        before += len(buckets[k].get("pages") or [])
    count = len(buckets[last_id].get("pages") or [])
    pos = before + min(entry.get("last_page", 0), max(count - 1, 0)) + 1
    return {"percent": round(pos * 100 / total, 1), "name": buckets[last_id].get("name")}

def tile_progress(manga: dict, dims: dict, history_entry: dict) -> float:
    """The % on a manga tile = how much of the WHOLE series the user has read (user's request, 2026-12-05), not
    the Continue position the detail pages show (series_position): every completed chapter/volume counts all its
    pages, an unfinished one up to its resume page, out of every unit's pages. A finished series stays at 100 until
    new chapters arrive. Units without page counts count as one page each. 100 only when every unit is completed."""
    buckets = dims.get("volumes" if is_volume_manga_type(manga, dims) else "chapters") or {}
    if not buckets:
        return 0
    hist = history_entry.get("chapters", {}) or {}
    total = read = 0
    all_done = True
    for uid, unit in buckets.items():
        pages = max(len(unit.get("pages") or []), 1)
        total += pages
        h = hist.get(uid) or {}
        if h.get("completed"):
            read += pages
        else:
            all_done = False
            if h.get("last_page", 0) > 0:
                read += min(h["last_page"] + 1, pages)
    if all_done:
        return 100
    return min(99.9, round(read * 100 / total, 1))

def find_comicinfo_for_manga(manga_path: str, dims: dict) -> dict | None:
    """
    A ComicInfo.xml sitting directly in the manga's own folder (next to the
    cover, sibling to the chapter/volume subfolders) is treated as
    authoritative for the whole series and takes priority — it's a
    deliberate one-file-for-the-series choice, so there's no need to
    intersect it against individual chapters. Falls back to aggregating one
    from each chapter/volume when there's no manga-level file.

    manga_path may be a single archive file rather than a folder (a whole
    manga stored as one CBZ with chapter subdirectories inside it) — skip
    the root-level check in that case, since there's no sibling folder to
    look in; the per-chapter aggregation already reads that same archive.
    """
    if os.path.isdir(manga_path):
        root_level = comicinfo.locate_and_read(manga_path, "loose", open_archive, read_archive_entry_bytes)
        if root_level:
            return root_level
    ordered_items = checkable_items_for_manga(dims)
    if not ordered_items:
        return None
    return comicinfo.aggregate_for_manga(ordered_items, open_archive, read_archive_entry_bytes)

# ── INTEGRITY CHECK (corrupt archives) ───────────────────────────────────────
# A background-only, idle-gated pass — see is_idle() near the top of this
# file and run_integrity_check_loop() further down. integrity_issues.json is
# global (admin-facing), not per-user, same storage pattern as collections.json.

INTEGRITY_RECHECK_SECONDS = 90 * 24 * 60 * 60  # ~3 months

# How often the background pass is even allowed to START a batch, independent
# of INTEGRITY_RECHECK_SECONDS above (which is how often any ONE chapter/
# volume gets re-examined). Corruption doesn't develop minute to minute, so
# there's no benefit to grabbing every idle window all day — previously the
# loop woke every 10 min and processed up to MAX_PER_WAKE items on EVERY
# idle window, which on a NAS with mechanical drives could mean many
# multi-hundred-item batches competing for disk I/O across a single day.
# Set to once/day here; change to `30 * 24 * 60 * 60` for once/month instead
# — at MAX_PER_WAKE=500/day, a day still comfortably outpaces any realistic
# personal library's item count well inside the ~3-month recheck window, so
# daily doesn't risk falling behind the way monthly plausibly could for a
# very large library.
INTEGRITY_LOOP_MIN_INTERVAL_SECONDS = 24 * 60 * 60  # once a day

# Guards every access to integrity_issues.json — the admin Recheck All action
# can now fire several rechecks concurrently (each running in its own thread
# via asyncio.to_thread). Re-entrant so a caller doing an atomic load-mutate-save
# (e.g. record_integrity_result) can hold it across all three steps while those
# steps' own load_integrity_issues()/save_integrity_issues() calls re-acquire it
# from the same thread without deadlocking. Reads take it too, not just writes —
# save_integrity_issues() truncates the file before writing, so an unguarded
# read overlapping a write could see a half-written, unparseable file.
_integrity_issues_lock = threading.RLock()

def _integrity_issues_file() -> Optional[str]:
    data_path = get_data_path()
    if not data_path:
        return None
    return os.path.join(data_path, "integrity_issues.json")

def load_integrity_issues() -> dict:
    path = _integrity_issues_file()
    if not path or not os.path.exists(path):
        return {"issues": []}
    with _integrity_issues_lock:
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception:
            return {"issues": []}

def save_integrity_issues(data: dict):
    path = _integrity_issues_file()
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _integrity_issues_lock:
        with open(path, "w") as f:
            # No indent: after a whole-library drive dropout this file can hold
            # thousands of entries, and it's read/written on every single recheck —
            # pretty-printing that repeatedly is pure wasted CPU (this file is
            # never meant to be hand-edited, unlike the smaller config-ish JSON
            # files elsewhere that keep indent=2 for readability).
            json.dump(data, f)

def _clear_issues_for_item(issues_data: dict, library_id: int, manga_id: str, item_type: str, item_id: str):
    issues_data["issues"] = [
        i for i in issues_data["issues"]
        if not (i["library_id"] == library_id and i["manga_id"] == manga_id
                and i["item_type"] == item_type and i["item_id"] == item_id)
    ]

def _clear_and_save_issue(library_id: int, manga_id: str, item_type: str, item_id: str):
    """Atomic clear+save (holds _integrity_issues_lock) for use outside record_integrity_result —
    e.g. when a Recheck finds the manga/chapter/volume itself no longer exists at all."""
    with _integrity_issues_lock:
        issues_data = load_integrity_issues()
        _clear_issues_for_item(issues_data, library_id, manga_id, item_type, item_id)
        save_integrity_issues(issues_data)

def record_integrity_result(
    library_id: int, manga_id: str, manga_name: str, item: dict, result: dict
) -> None:
    """
    Replaces any existing finding for this exact chapter/volume with whatever
    this check just found (empty result = the item is now clean, which is
    exactly how a Recheck clears a fixed issue).
    """
    with _integrity_issues_lock:
        issues_data = load_integrity_issues()
        _clear_issues_for_item(issues_data, library_id, manga_id, item["item_type"], item["item_id"])

        if result["corrupt"]:
            issues_data["issues"].append({
                "id": uuid.uuid4().hex,
                "library_id": library_id, "manga_id": manga_id, "manga_name": manga_name,
                "item_type": item["item_type"], "item_id": item["item_id"], "item_name": item["item_name"],
                "type": "corrupt", "detail": result["corrupt"], "filenames": [],
                "detected_at": datetime.now().isoformat(),
            })
        save_integrity_issues(issues_data)

def run_integrity_check_for_item(library_id: int, manga_id: str, manga_name: str, dims: dict, item: dict) -> None:
    """Runs the check, records the result, and stamps this item's dims.json entry — used by
    both the background loop (routine sweeps) and the admin Recheck action (on-demand, targeted)."""
    result = integrity.check_item(item, open_archive, read_archive_entry_bytes)
    record_integrity_result(library_id, manga_id, manga_name, item, result)
    bucket = dims.get("volumes") if item["item_type"] == "volume" else dims.get("chapters")
    if bucket is not None and item["item_id"] in bucket:
        bucket[item["item_id"]]["integrity_checked_at"] = datetime.now().isoformat()
        save_manga_dims(library_id, manga_name, dims)

# ── MISSING CHAPTERS / VOLUMES (2026-12-13) ──
# After every scan, each manga's whole-numbered chapters (or volumes) are checked for holes between the lowest and the highest
# number it has: 80, 81, 82, 83, 85 -> chapter 84 is missing. Half chapters (84.5) are ignored (not counted, never reported).
# Kept in gap_issues.json = {library_id: {manga_id: {"mt": dims.json mtime, "name", "chapters": [...], "volumes": [...]}}};
# a manga is only looked at again when its dims.json changed, every scan rebuilds the library's entries, so adding the file
# and rescanning clears the entry by itself.
_gap_lock = threading.RLock()
_VOLUME_NUM_RE = re.compile(r'^\s*(?:(?:volume|vol|v)(?![a-z])[\s._#-]*)?(\d+)(?:\.\d+)?', re.I)
_CHAPTER_BARE_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*$')

def _whole_numbers(names, volumes: bool) -> list:
    out = set()
    for n in names:
        if volumes:
            m = _VOLUME_NUM_RE.match(n or "")
            if not m or re.match(r'^\s*\d+\.\d+', n or "") and not re.search(r'(?:volume|vol|v)', n or "", re.I):
                continue
            tail = (n or "")[m.end(1):m.end(1) + 1] == "." and re.match(r'\.\d', (n or "")[m.end(1):])
            if tail:
                continue                                  # Vol. 3.5 = a half volume: ignored
            out.add(int(m.group(1)))
        else:
            m = CHAPTER_WORD_RE.match(n or "") or _CHAPTER_BARE_RE.match(n or "")
            if m and float(m.group(1)).is_integer() and "." not in m.group(1):
                out.add(int(float(m.group(1))))
    return sorted(out)

def missing_numbers(names, volumes: bool) -> list:
    nums = _whole_numbers(names, volumes)
    if len(nums) < 2:
        return []
    have = set(nums)
    return [n for n in range(nums[0], nums[-1] + 1) if n not in have][:500]

def _gap_file() -> Optional[str]:
    p = get_data_path()
    return os.path.join(p, "gap_issues.json") if p else None

def load_gap_issues() -> dict:
    f = _gap_file()
    try:
        with open(f, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}

def update_gap_issues(library_id: int, mangas: list) -> None:
    """Rebuilds this library's missing chapter / volume entries after a scan (see the block comment above)."""
    f = _gap_file()
    if not f:
        return
    with _gap_lock:
        data = load_gap_issues(); old = data.get(str(library_id), {}); new = {}
        for m in mangas:
            try:
                path = get_manga_dims_file(library_id, m["name"])
                mt = os.path.getmtime(path) if path and os.path.exists(path) else 0
                prev = old.get(m["id"])
                if prev and prev.get("mt") == mt and prev.get("name") == m["name"]:
                    ent = prev
                else:
                    dims = load_manga_dims(library_id, m["name"])
                    ent = {"mt": mt, "name": m["name"],
                           "chapters": missing_numbers([c.get("name", "") for c in (dims.get("chapters") or {}).values()], False),
                           "volumes": missing_numbers([v.get("name", "") for v in (dims.get("volumes") or {}).values()], True)}
                if ent["chapters"] or ent["volumes"]:
                    new[m["id"]] = ent
            except Exception as e:
                print(f"[Gaps] {m.get('name')}: {e}")
        data[str(library_id)] = new
        tmp = f + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, f)

def _ranges_text(nums: list) -> str:
    out = []; i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}\u2013{nums[j]}")
        i = j + 1
    return ", ".join(out)

def prune_stale_integrity_issues(library_id: int, mangas: list) -> None:
    """Drops integrity issues for this library whose manga/chapter/volume no
    longer exists after a rescan — the exact same "item is gone" check Recheck
    already does per-issue, just applied to the whole library in one pass.

    Recheck can NEVER clear an issue on content that's genuinely gone (a
    missing folder always reports "corrupt" again — see record_integrity_result
    — so clicking Recheck on a permanently-deleted chapter just replaces the
    issue with a fresh copy of itself, forever). Only a rescan actually removes
    a dead chapter from dims.json, so this is the only place that can tell
    "content that's really gone" apart from "content that's still there but
    broken" — a scan already has to read every manga's fresh dims anyway, so
    doing this here is one bulk pass instead of admins clicking Recheck one
    slow-and-futile row at a time on content that was deleted, not corrupted.
    """
    with _integrity_issues_lock:
        issues_data = load_integrity_issues()
        lib_issues = [i for i in issues_data["issues"] if i["library_id"] == library_id]
        if not lib_issues:
            return
        mangas_by_id = {m["id"]: m for m in mangas}
        dims_cache: dict = {}

        def item_still_exists(issue: dict) -> bool:
            manga = mangas_by_id.get(issue["manga_id"])
            if not manga:
                return False
            if manga["name"] not in dims_cache:
                dims_cache[manga["name"]] = load_manga_dims(library_id, manga["name"])
            dims = dims_cache[manga["name"]]
            return any(
                it["item_type"] == issue["item_type"] and it["item_id"] == issue["item_id"]
                for it in checkable_items_for_manga(dims)
            )

        issues_data["issues"] = [
            i for i in issues_data["issues"]
            if i["library_id"] != library_id or item_still_exists(i)
        ]
        save_integrity_issues(issues_data)

# ── LRU PAGE CACHE ──
# Keyed by (archive_path, entry_name) or (pdf_path, page_index)
# Returns raw image bytes. Cache up to 64 pages in memory.
_archive_page_cache: dict = {}
_pdf_page_cache: dict = {}
_archive_image_list_cache: dict = {}

# Persistent open archive handles — reuse across requests instead of re-opening
_open_archive_handles: dict = {}

def _get_open_archive(archive_path: str):
    """Return a cached open archive handle, opening it if necessary."""
    if archive_path in _open_archive_handles:
        return _open_archive_handles[archive_path]
    arc = open_archive(archive_path)
    if arc is not None:
        _open_archive_handles[archive_path] = arc
    return arc

def _cached_archive_page(archive_path: str, entry_name: str) -> bytes | None:
    key = (archive_path, entry_name)
    hit = _archive_page_cache.get(key)   # .get, not `in` + [key]: _idle_memory_cleanup may empty the dict in between
    if hit is not None:
        return hit
    arc = _get_open_archive(archive_path)
    if arc is None:
        return None
    data = read_archive_entry_bytes(arc, entry_name)
    if data is not None:
        if len(_archive_page_cache) >= 128:
            _archive_page_cache.pop(next(iter(_archive_page_cache)))
        _archive_page_cache[key] = data
    return data

def _cached_archive_image_list(archive_path: str) -> list:
    if archive_path in _archive_image_list_cache:
        return _archive_image_list_cache[archive_path]
    arc = _get_open_archive(archive_path)
    if arc is None:
        return []
    images = list_archive_images(arc)
    _archive_image_list_cache[archive_path] = images
    return images

def _get_pdf_page_cache_path(library_id: int, manga_name: str, source_id: str, page_index: int) -> Optional[str]:
    thumbs_dir = get_thumbs_dir(library_id, manga_name, source_id)
    if not thumbs_dir:
        return None
    return os.path.join(thumbs_dir, f"p{page_index}.jpg")

_open_pdf_handles: dict = {}

def _get_open_pdf(pdf_path: str):
    """Return a cached open pymupdf.Document handle, opening it if necessary."""
    if pdf_path in _open_pdf_handles:
        return _open_pdf_handles[pdf_path]
    if not PDF_SUPPORT:
        return None
    try:
        doc = pymupdf.open(pdf_path)
        _open_pdf_handles[pdf_path] = doc
        return doc
    except Exception as e:
        print(f"[PDF] Failed to open {pdf_path}: {e}")
        return None

# PDF pages are drawn at the width the reading screen can show (the reader asks with ?w=<pixels>, there is no quality
# setting): the request is rounded UP to one of a few sizes so the same render serves many screens and the cache stays small.
_PDF_WIDTHS = (1000, 1400, 1800, 2200, 2800)

def _pdf_bucket(w: int) -> int:
    for b in _PDF_WIDTHS:
        if w <= b:
            return b
    return _PDF_WIDTHS[-1]

def _cached_pdf_page(pdf_path: str, page_index: int, scale: float = 1.5, width: int = 0) -> bytes | None:
    key = (pdf_path, page_index, scale if not width else ("w", width))
    hit = _pdf_page_cache.get(key)
    if hit is not None:
        return hit
    if not PDF_SUPPORT:
        return None
    try:
        doc  = _get_open_pdf(pdf_path)
        if doc is None:
            return None
        page = doc.load_page(page_index)
        if width:
            scale = width / max(1.0, page.rect.width)
        mat  = pymupdf.Matrix(scale, scale)
        pix  = page.get_pixmap(matrix=mat, alpha=False)
        data = pix.tobytes("jpeg", jpg_quality=88)
        if len(_pdf_page_cache) >= 128:
            _pdf_page_cache.pop(next(iter(_pdf_page_cache)))
        _pdf_page_cache[key] = data
        return data
    except Exception as e:
        print(f"[PDF] Failed to render page {page_index} of {pdf_path}: {e}")
        return None
    
def get_archive_image_dims(archive_path: str, entry_name: str) -> tuple[int, int]:
    """Return (w, h) for an image inside an archive, with fallback."""
    data = _cached_archive_page(archive_path, entry_name)
    if data:
        try:
            img = Image.open(io.BytesIO(data))
            return img.size
        except Exception:
            pass
    return (800, 1100)

def get_pdf_page_dims(pdf_path: str, page_index: int) -> tuple[int, int]:
    """Return (w, h) for a PDF page without rendering it."""
    if not PDF_SUPPORT:
        return (800, 1100)
    try:
        doc  = pymupdf.open(pdf_path)
        page = doc.load_page(page_index)
        rect = page.rect
        doc.close()
        return (int(rect.width * 1.5), int(rect.height * 1.5))  # match scale=1.5
    except Exception:
        return (800, 1100)

def list_archive_subdirs(arc) -> list:
    """Return list of unique top-level directory names inside the archive."""
    dirs = set()
    try:
        for name in arc.namelist():
            parts = name.split('/')
            if len(parts) > 1 and parts[0]:
                dirs.add(parts[0])
    except Exception:
        pass
    return list(dirs)

def classify_archive(path: str) -> str:
    """
    Peek inside an archive and return its case classification:
      'case1' — contains chapter-named subfolders (directly or one level deep)
      'case3' — the archive filename (without ext) contains 'chapter'
      'case2' — volumes (no chapter structure, not named chapter)
    """
    basename = os.path.splitext(os.path.basename(path))[0]
    arc = open_archive(path)
    if arc is None:
        # Can't open: fall back on filename
        if re.search(r'chapter', basename, re.IGNORECASE):
            return 'case3'
        return 'case2'
    with arc:
        subdirs = list_archive_subdirs(arc)
        # Check direct subdirs for chapter names
        for d in subdirs:
            if re.search(r'chapter', d, re.IGNORECASE):
                return 'case1'
        # Check one level deeper (manga_name/Chapter X/ structure)
        try:
            names = arc.namelist()
        except Exception:
            names = []
        for name in names:
            parts = name.split('/')
            if len(parts) > 2 and re.search(r'chapter', parts[1], re.IGNORECASE):
                return 'case1'
    # Not case1 — check filename
    if re.search(r'chapter', basename, re.IGNORECASE):
        return 'case3'
    return 'case2'

def get_epub_image_list(epub_path: str) -> list:
    """
    Return list of (href, bytes) tuples for images in epub reading order.
    Falls back to alphabetical order if ebooklib is unavailable.
    """
    if not EPUB_SUPPORT:
        # Fallback: treat epub as zip, return image entries sorted
        arc = zipfile.ZipFile(epub_path, 'r')
        with arc:
            return sorted(
                [n for n in arc.namelist() if os.path.splitext(n)[1].lower() in IMAGE_EXTENSIONS],
                key=natural_sort_key
            )
    try:
        book = ebooklib_epub.read_epub(epub_path)
        # A declared cover image is its own item type, not ITEM_IMAGE; put it
        # first so it becomes the volume cover (else it's e.g. a publisher logo).
        images = [item.get_name() for item in book.get_items_of_type(ebooklib.ITEM_COVER)]
        images += [item.get_name() for item in book.get_items_of_type(ebooklib.ITEM_IMAGE)]
        # ebooklib names are relative to the .opf file's folder, but every
        # caller reads them from the zip, which needs the full path.
        with zipfile.ZipFile(epub_path, 'r') as arc:
            container = arc.read("META-INF/container.xml").decode("utf-8", "replace")
        m = re.search(r'full-path="([^"]+)"', container)
        opf_dir = os.path.dirname(m.group(1)) if m else ""
        if opf_dir:
            images = [f"{opf_dir}/{name}" for name in images]
        return images
    except Exception as e:
        print(f"[EPUB] Failed to parse {epub_path}: {e}")
        return []

_epub_page_cache: dict = {}

def _cached_epub_page(epub_path: str, entry_name: str) -> bytes | None:
    key = (epub_path, entry_name)
    hit = _epub_page_cache.get(key)
    if hit is not None:
        return hit
    try:
        arc = zipfile.ZipFile(epub_path, 'r')
        with arc:
            data = arc.read(entry_name)
        if data is not None:
            if len(_epub_page_cache) >= 64:
                _epub_page_cache.pop(next(iter(_epub_page_cache)))
            _epub_page_cache[key] = data
        return data
    except Exception as e:
        print(f"[EPUB] Failed to read {entry_name} from {epub_path}: {e}")
        return None

def _invalidate_stale_source_caches(path: str):
    """
    Drop any cached open handle / image list / page bytes for this exact
    source path (archive, PDF, or EPUB). Needed whenever scan_library detects
    the underlying file's content actually changed (a page deleted/replaced
    on disk) — without this, a long-lived open handle and the per-path
    in-memory caches above keep serving whatever was read before the edit
    indefinitely (they're process-scoped, only cleared by a server restart),
    even after dims.json is correctly rebuilt with the new page count. This
    is what caused deleted pages to keep showing as broken/black even after
    a full Reload scan picked up the change on disk.
    """
    handle = _open_archive_handles.pop(path, None)
    if handle is not None:
        try:
            handle.close()
        except Exception:
            pass
    _archive_image_list_cache.pop(path, None)
    for key in [k for k in _archive_page_cache if k[0] == path]:
        _archive_page_cache.pop(key, None)

    pdf_handle = _open_pdf_handles.pop(path, None)
    if pdf_handle is not None:
        try:
            pdf_handle.close()
        except Exception:
            pass
    for key in [k for k in _pdf_page_cache if k[0] == path]:
        _pdf_page_cache.pop(key, None)

    for key in [k for k in _epub_page_cache if k[0] == path]:
        _epub_page_cache.pop(key, None)

    epub_reader.invalidate(path)

THUMB_WIDTH = 100

def _make_thumb_bytes(img_bytes: bytes) -> Optional[bytes]:
    """Resize image bytes to THUMB_WIDTH wide, return JPEG bytes or None on failure."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        w, h = img.size
        new_h = int(h * THUMB_WIDTH / w)
        img = img.resize((THUMB_WIDTH, new_h), Image.LANCZOS)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=70, optimize=True)
        return out.getvalue()
    except Exception as e:
        print(f"[Thumbs] Failed to make thumb: {e}")
        return None

def _prerender_pdf_volume(
    library_id: int,
    manga_name: str,
    volume_id: str,
    pdf_path: str,
    page_count: int,
    scale: float = 1.5,
):
    """
    Pre-render all pages of a PDF volume to JPEG files on disk (p{index}.jpg
    inside the thumbs directory), so actually reading a PDF page is fast --
    rendering one live via pymupdf on every page view would be slow.
    Skips pages whose file already exists. Runs in a background thread.

    Deliberately does NOT also generate a small thumb_{i}.jpg alongside each
    page any more (2026-09-19) -- that was this function's own contribution
    to the small-thumbnail-on-disk system removed the same day (see
    get_thumb_on_demand's docstring); the scrub-bar thumbnail for a PDF page
    is generated on demand instead, same as every other source type.
    """
    if not PDF_SUPPORT:
        return
    thumbs_dir = get_thumbs_dir(library_id, manga_name, volume_id)
    if not thumbs_dir:
        return

    print(f"[PDF] Pre-rendering {page_count} pages for {manga_name}/{volume_id}...")
    try:
        doc = pymupdf.open(pdf_path)
    except Exception as e:
        print(f"[PDF] Cannot open {pdf_path}: {e}")
        return

    mat      = pymupdf.Matrix(scale, scale)
    rendered = 0
    for i in range(page_count):
        out_path = os.path.join(thumbs_dir, f"p{i}.jpg")
        if os.path.exists(out_path):
            continue
        try:
            page = doc.load_page(i)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            img.save(out_path, format="JPEG", quality=88, optimize=True)
            rendered += 1
        except Exception as e:
            print(f"[PDF] Error rendering page {i}: {e}")
    doc.close()
    print(f"[PDF] Pre-render done: {rendered} new pages for {manga_name}/{volume_id}.")

def prerender_pdf_pages_for_library(library_id: int):
    """
    Post-scan background task: pre-renders full-size pages for every PDF
    volume in a library (see _prerender_pdf_volume) so PDF reading is fast.
    Uses mtime comparison to skip unchanged volumes.

    Renamed from extract_thumbs_for_library (2026-09-19) when small on-disk
    scrub-bar thumbnails were removed entirely for every source type --
    this function no longer does any thumbnail work at all, only PDF page
    pre-rendering, which is the one piece of "generate ahead of time and
    cache on disk" that's still worth doing (a PDF page has to be rendered
    from vector data via pymupdf, which is genuinely slow to do live on
    every page view; a manga/archive/loose page is already a raster image,
    so there's nothing to pre-render for those -- reading the file IS the
    whole cost, and that's now handled purely on demand, see
    get_thumb_on_demand).
    """
    print(f"[PDF] Starting library-wide pre-render for library {library_id}...")
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    mangas = manga_data.get("mangas", [])

    for manga in mangas:
        manga_name = manga.get("name", "")
        manga_id   = manga.get("id", "")
        if not manga_name or not manga_id:
            continue

        dims = _safe_load_manga_dims(library_id, manga_name)

        for volume_id, volume in dims.get("volumes", {}).items():
            if volume.get("source", "archive") != "pdf":
                continue

            source_path  = volume.get("path", "")
            stored_mtime = volume.get("mtime")

            try:
                current_mtime = os.path.getmtime(source_path)
            except Exception:
                continue

            thumbs_dir  = get_thumbs_dir(library_id, manga_name, volume_id)
            total_pages = len(volume.get("pages", []))

            if thumbs_dir and total_pages > 0:
                existing = len([f for f in os.listdir(thumbs_dir) if f.startswith("p") and f.endswith(".jpg")])
                if existing >= total_pages and stored_mtime == current_mtime:
                    continue
            if thumbs_dir and stored_mtime != current_mtime:
                for f in os.listdir(thumbs_dir):
                    if f.endswith(".jpg"):
                        try:
                            os.remove(os.path.join(thumbs_dir, f))
                        except Exception:
                            pass
            print(f"[PDF] Scheduling pre-render: {manga_name}/{volume.get('name', volume_id)}")
            _prerender_pdf_volume(library_id, manga_name, volume_id, source_path, total_pages)

    print(f"[PDF] Library-wide pre-render complete for library {library_id}.")

def _get_source_info(library_id: int, manga_id: str, source_id: str, is_volume: bool):
    """
    Returns (manga, source_dict, source_type, source_path, prefix) or None on any error.
    source_type is 'archive'|'pdf'|'epub'|'loose'.
    prefix is only relevant for case1 archive chapters.
    """
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return None
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return None
    dims = load_manga_dims(library_id, manga["name"])
    if is_volume:
        source = dims.get("volumes", {}).get(source_id)
        if not source:
            return None
        source_type = source.get("source", "archive")
        return (manga, source, source_type, source.get("path", ""), "")
    else:
        source = dims.get("chapters", {}).get(source_id)
        if not source:
            return None
        source_type = source.get("source")
        if not source_type:
            return None
        return (manga, source, source_type, source.get("path", ""), source.get("prefix", ""))

def find_cover_image(folder: str):
    extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
    try:
        all_files = os.listdir(folder)
    except Exception as e:
        print(f"[Cover] Cannot list folder {folder}: {e}")
        return None
    images = [
        f for f in all_files
        if os.path.isfile(os.path.join(folder, f))
        and os.path.splitext(f)[1].lower() in extensions
    ]
    print(f"[Cover] Looking in: {folder} — found {len(all_files)} entries, {len(images)} images")
    if not images:
        return None
    images.sort(key=natural_sort_key)
    print(f"[Cover] Picked: {images[0]}")
    return os.path.join(folder, images[0])

def _classify_loose_folder(folder_path: str) -> dict:
    """
    Recursively inspect a folder and classify it for loose manga scanning.

    Returns a dict:
      {
        "is_manga": bool,          # True if this folder qualifies as a manga
        "manga_type": "case1"|"case2"|None,
        "content_subfolders": [...],  # subfolder names that are direct content (images-only)
        "nested_manga_paths": [...],  # absolute paths of subfolders that are themselves mangas
      }

    Rules:
    - A subfolder is "skipped" if it contains no images anywhere in its tree.
    - A subfolder is a "content subfolder" if it contains only images (and
      optionally skippable subfolders).
    - A subfolder is a "nested manga" if it contains its own image-only sub-subfolders.
    - "files": the archives (not case1: those are a manga of their own),
      PDFs and EPUBs directly inside, as (filename, full_path, kind).
    - If at least one content subfolder or file name STARTS with a chapter
      word (is_chapter_name) -> manga_type = "case1", every item is a chapter
    - Otherwise -> manga_type = "case2", every item is a volume
    - A folder is a manga if it has at least one content subfolder after removing
      nested mangas (a folder of files only is registered by PASS 2).
    """
    def _has_images_anywhere(path: str) -> bool:
        for root, dirs, files in os.walk(path):
            for f in files:
                if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS:
                    return True
        return False

    def _contains_only_images(path: str) -> bool:
        """
        True if `path` contains at least one image and no sub-subfolders that
        themselves have images (i.e. it is a flat image-only folder, ignoring
        empty/skippable subfolders).
        """
        try:
            entries = os.listdir(path)
        except Exception:
            return False
        has_image = False
        for entry in entries:
            full = os.path.join(path, entry)
            if os.path.isfile(full):
                if os.path.splitext(entry)[1].lower() in IMAGE_EXTENSIONS:
                    has_image = True
            elif os.path.isdir(full):
                if _has_images_anywhere(full):
                    return False   # has a non-empty sub-subfolder => not flat
        return has_image

    def _has_content_subfolders(path: str) -> bool:
        """True if `path` contains at least one image-only subfolder."""
        try:
            entries = os.listdir(path)
        except Exception:
            return False
        for entry in entries:
            full = os.path.join(path, entry)
            if os.path.isdir(full) and _contains_only_images(full):
                return True
        return False

    try:
        subdirs = sorted(
            [e for e in os.listdir(folder_path)
             if os.path.isdir(os.path.join(folder_path, e))],
            key=natural_sort_key
        )
    except Exception:
        return {"is_manga": False, "manga_type": None,
                "content_subfolders": [], "nested_manga_paths": []}

    content_subfolders = []
    nested_manga_paths = []

    for dirname in subdirs:
        full_sub = os.path.join(folder_path, dirname)

        if not _has_images_anywhere(full_sub):
            continue   # skip — no images anywhere

        if _has_content_subfolders(full_sub):
            # This subfolder is itself a manga
            nested_manga_paths.append(full_sub)
        elif _contains_only_images(full_sub):
            content_subfolders.append(dirname)
        # else: has images somewhere deeper but not directly a content folder
        # and not a nested manga — treated as nested manga candidate via recursion
        # handled because nested_manga_paths are registered independently

    if not content_subfolders:
        return {"is_manga": False, "manga_type": None,
                "content_subfolders": [], "nested_manga_paths": nested_manga_paths}

    files = _unit_files_in_folder(folder_path)
    names = content_subfolders + [os.path.splitext(f)[0] for f, _, _ in files]
    manga_type = "case1" if any(is_chapter_name(n) for n in names) else "case2"

    return {
        "is_manga": True,
        "manga_type": manga_type,
        "content_subfolders": content_subfolders,
        "nested_manga_paths": nested_manga_paths,
        "files": files,
    }

def _unit_files_in_folder(folder_path: str) -> list:
    """The archive (not case1), PDF and EPUB files directly inside a manga
    folder, as (filename, full_path, "archive"|"pdf"|"epub"), name order."""
    try:
        names = sorted((f for f in os.listdir(folder_path)
                        if os.path.isfile(os.path.join(folder_path, f))), key=natural_sort_key)
    except Exception:
        return []
    files = []
    for f in names:
        fpath = os.path.join(folder_path, f)
        if is_archive(f):
            if classify_archive(fpath) != 'case1':
                files.append((f, fpath, "archive"))
        elif is_pdf(f):
            files.append((f, fpath, "pdf"))
        elif is_epub(f):
            files.append((f, fpath, "epub"))
    return files

def _scan_file_volume(library_id: int, manga_name: str, vol_name: str, vol_path: str, vol_type: str,
                      vol_mtime: float, new_unit_cover_mtimes: dict) -> tuple[dict, Optional[str]]:
    """A volume file (archive/PDF/EPUB) scanned into its dims entry: page
    sizes, and its first page saved as its cover (recorded in
    new_unit_cover_mtimes, the manga's unit_cover_mtimes). Returns (entry,
    cover filename or None)."""
    _invalidate_stale_source_caches(vol_path)

    # Initialise so we always have valid values reaching the dims write
    pages       = []
    cover_entry = None
    cover_fname = None

    if vol_type == 'archive':
        arc = open_archive(vol_path)
        if arc is None:
            print(f"[ScanLib] Cannot open archive: {vol_path}")
        else:
            with arc:
                images = list_archive_images(arc)
            pages = [{"w": w, "h": h} for w, h in
                    (get_archive_image_dims(vol_path, n) for n in images)]
            if images:
                cover_entry = images[0]
                cover_fname = vol_name + os.path.splitext(cover_entry)[1]
                cover_bytes = _cached_archive_page(vol_path, cover_entry)
                if cover_bytes:
                    # unit_cover_mtimes, NOT cover_mtimes -- see the
                    # comment on stored_unit_cover_mtimes above.
                    # The dict itself is intentionally not captured
                    # here (matches the direct-mutation pattern
                    # below) -- reassigning this name to
                    # process_cover_from_bytes' returned dict would
                    # silently detach it from the same object
                    # already stored in mangas[manga_path], which is
                    # exactly what the old 'pdf' branch below did.
                    # The returned FILENAME is still needed though --
                    # the saved thumbnail is always .jpg now regardless
                    # of cover_entry's own extension (see
                    # process_cover_from_bytes), so cover_fname must be
                    # corrected to match what's actually on disk before
                    # it's used as dims' cover_image below.
                    result_fname, _ = process_cover_from_bytes(
                        cover_bytes, cover_fname,
                        library_id, manga_name,
                        new_unit_cover_mtimes, vol_mtime
                    )
                    if result_fname:
                        cover_fname = result_fname
                    new_unit_cover_mtimes[cover_fname] = vol_mtime

    elif vol_type == 'pdf':
        if not PDF_SUPPORT:
            print(f"[ScanLib] pymupdf not installed, skipping {vol_path}")
        else:
            try:
                doc = pymupdf.open(vol_path)
                page_count = len(doc)
                doc.close()
                pages = [get_pdf_page_dims(vol_path, i) for i in range(page_count)]
                pages = [{"w": w, "h": h} for w, h in pages]
                cover_entry = 0
                cover_fname = vol_name + ".jpg"
                cover_bytes = _cached_pdf_page(vol_path, 0)
                if cover_bytes:
                    result_fname, _ = process_cover_from_bytes(
                        cover_bytes, cover_fname,
                        library_id, manga_name,
                        new_unit_cover_mtimes, vol_mtime
                    )
                    if result_fname:
                        cover_fname = result_fname
                        new_unit_cover_mtimes[cover_fname] = vol_mtime
            except Exception as e:
                print(f"[ScanLib] Failed to process PDF {vol_path}: {e}")

    elif vol_type == 'epub':
        image_list = get_epub_image_list(vol_path)
        for href in image_list:
            epub_bytes = _cached_epub_page(vol_path, href)
            if epub_bytes:
                try:
                    img = Image.open(io.BytesIO(epub_bytes))
                    pages.append({"w": img.width, "h": img.height})
                except Exception:
                    pages.append({"w": 800, "h": 1100})
            else:
                pages.append({"w": 800, "h": 1100})
        if image_list:
            cover_entry = image_list[0]
            cover_fname = vol_name + ".jpg"
            cover_bytes = _cached_epub_page(vol_path, cover_entry)
            if cover_bytes:
                process_cover_from_bytes(
                    cover_bytes, cover_fname,
                    library_id, manga_name,
                    new_unit_cover_mtimes, vol_mtime
                )
                new_unit_cover_mtimes[cover_fname] = vol_mtime

    # Always return the volume record, even if cover extraction failed
    entry = {
        "name":        vol_name,
        "path":        vol_path,
        "type":        vol_type,
        "mtime":       vol_mtime,
        "pages":       pages,
        "cover_image": cover_fname,
        "source":      vol_type,
        "page_count":  len(pages),
    }
    return entry, cover_fname


def _scan_file_chapter(chapter_name: str, path: str, kind: str, mtime: float) -> dict | None:
    """A chapter file (archive/PDF/EPUB) scanned into its dims entry, or None
    for an archive that can't be opened. PDF and EPUB chapters are read like
    PDF/EPUB volumes (an EPUB opens in the EPUB text reader); chapters have
    no cover of their own."""
    _invalidate_stale_source_caches(path)
    pages = []
    if kind == "archive":
        arc = open_archive(path)
        if arc is not None:
            with arc:
                images = list_archive_images(arc)
            pages = [{"w": w, "h": h} for w, h in (get_archive_image_dims(path, n) for n in images)]
        else:
            print(f"[ScanLib] Cannot open archive: {path}")
            return None
    elif kind == "pdf":
        if not PDF_SUPPORT:
            print(f"[ScanLib] pymupdf not installed, skipping {path}")
        else:
            try:
                doc = pymupdf.open(path)
                page_count = len(doc)
                doc.close()
                pages = [{"w": w, "h": h} for w, h in (get_pdf_page_dims(path, i) for i in range(page_count))]
            except Exception as e:
                print(f"[ScanLib] Failed to process PDF {path}: {e}")
    elif kind == "epub":
        for href in get_epub_image_list(path):
            epub_bytes = _cached_epub_page(path, href)
            try:
                img = Image.open(io.BytesIO(epub_bytes)) if epub_bytes else None
                pages.append({"w": img.width, "h": img.height} if img else {"w": 800, "h": 1100})
            except Exception:
                pages.append({"w": 800, "h": 1100})
    return {
        "name":       chapter_name,
        "path":       path,
        "mtime":      mtime,
        "pages":      pages,
        "source":     kind,
        "page_count": len(pages),
    }

def _existing_cover_in(manga_covers_dir: str) -> str | None:
    """The first cover (small file name) already in a manga's covers directory
    that has its large '+' twin, in the cover picker's order; None if none."""
    extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
    try:
        files = set(os.listdir(manga_covers_dir))
    except OSError:
        return None
    larges = sorted((f for f in files
                     if os.path.splitext(f)[0].endswith('+') and os.path.splitext(f)[1].lower() in extensions),
                    key=natural_sort_key)
    for large in larges:
        name, ext = os.path.splitext(large)
        if name[:-1] + ext in files:
            return name[:-1] + ext
    return None


def process_manga_covers(manga_path: str, library_id: int, manga_name: str, stored_mtimes: dict,
                          only_files: list[str] | None = None) -> tuple[str | None, dict]:
    extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
    covers_dir = get_covers_dir()
    if not covers_dir:
        return None, stored_mtimes

    try:
        all_files = os.listdir(manga_path)
    except Exception as e:
        print(f"[Covers] Cannot list folder {manga_path}: {e}")
        return None, stored_mtimes

    images = sorted(
        [f for f in all_files
         if os.path.isfile(os.path.join(manga_path, f))
         and os.path.splitext(f)[1].lower() in extensions],
        key=natural_sort_key
    )
    # Restricts which source images are ever considered candidate covers --
    # used by oneshot scanning (_register_oneshot_manga) so only the first
    # page is ever processed, not every page in the folder (a oneshot has no
    # chapter/volume subfolders, so every page sits directly in manga_path --
    # without this, every page got treated as its own loose cover candidate).
    if only_files is not None:
        only_set = set(only_files)
        images = [f for f in images if f in only_set]

    manga_covers_dir = os.path.join(covers_dir, str(library_id), manga_name)
    os.makedirs(manga_covers_dir, exist_ok=True)

    # Delete covers for images no longer a valid candidate -- removed from
    # disk, or (only_files) no longer in the narrowed candidate set. Cleans
    # up both the current .jpg output and any pre-JPEG-conversion leftover
    # under the source's own original extension.
    current_filenames = set(images)
    for stored_filename in list(stored_mtimes.keys()):
        if stored_filename not in current_filenames:
            name, ext = os.path.splitext(stored_filename)
            for f in (os.path.join(manga_covers_dir, stored_filename),
                      os.path.join(manga_covers_dir, name + '+' + ext),
                      os.path.join(manga_covers_dir, name + '.jpg'),
                      os.path.join(manga_covers_dir, name + '+.jpg')):
                if os.path.exists(f):
                    try:
                        os.remove(f)
                        print(f"[Covers] Deleted orphaned cover: {f}")
                    except Exception as e:
                        print(f"[Covers] Failed to delete {f}: {e}")
            del stored_mtimes[stored_filename]

    if not images:
        # No image in the folder, but covers made earlier may still be in the
        # covers directory (e.g. fetched metadata covers from before fetched
        # covers were also saved into the manga folder, which then showed in
        # the cover picker but never became the default): use the first one.
        return _existing_cover_in(manga_covers_dir), stored_mtimes

    new_mtimes = dict(stored_mtimes)
    default_cover = None

    for image_filename in images:
        src_path = os.path.join(manga_path, image_filename)
        name, ext = os.path.splitext(image_filename)
        # Thumbnails are always re-encoded as JPEG regardless of the source
        # format -- see process_cover_from_bytes for why (a source PNG/webp
        # saved via PIL's own encoder ignores quality= entirely, a JPEG-only
        # parameter, and stays several times larger for no visual benefit at
        # thumbnail size).
        out_name   = name + '.jpg'
        small_dest = os.path.join(manga_covers_dir, out_name)
        large_dest = os.path.join(manga_covers_dir, name + '+.jpg')

        current_mtime = os.path.getmtime(src_path)
        stored_mtime  = stored_mtimes.get(image_filename)

        both_exist = os.path.exists(small_dest) and os.path.exists(large_dest)
        if both_exist and stored_mtime is not None and current_mtime == stored_mtime:
            print(f"[Covers] Skipping unchanged: {image_filename}")
            if default_cover is None:
                default_cover = out_name
            continue

        try:
            img = Image.open(src_path)
            if img.mode != 'RGB':
                img = img.convert('RGB')
            small = img.copy()
            small.thumbnail((300, 450))
            small.save(small_dest, format='JPEG', optimize=True, quality=85)

            large = img.copy()
            large.thumbnail((600, 900))
            large.save(large_dest, format='JPEG', optimize=True, quality=85)

            new_mtimes[image_filename] = current_mtime
            # A previous run's pre-conversion output (same source, old
            # extension) is now dead weight -- the picker lists every file it
            # finds, so a leftover old-extension pair would show up as a
            # duplicate candidate alongside the new JPEG one.
            if ext.lower() not in ('.jpg', '.jpeg'):
                for stale in (os.path.join(manga_covers_dir, image_filename),
                              os.path.join(manga_covers_dir, name + '+' + ext)):
                    if os.path.exists(stale):
                        try:
                            os.remove(stale)
                        except Exception:
                            pass
            print(f"[Covers] Processed {image_filename} -> small + large")
        except Exception as e:
            print(f"[Covers] Failed processing {image_filename}: {e}")
            try:
                shutil.copy2(src_path, small_dest)
                shutil.copy2(src_path, large_dest)
                new_mtimes[image_filename] = current_mtime
            except Exception as e2:
                print(f"[Covers] Raw copy also failed: {e2}")

        if default_cover is None:
            default_cover = out_name

    return default_cover, new_mtimes

def process_cover_from_bytes(
    img_bytes: bytes,
    filename: str,
    library_id: int,
    manga_name: str,
    stored_mtimes: dict,
    source_mtime: float,
    large_size: tuple = (600, 900),
) -> tuple[str | None, dict]:
    """
    Given raw image bytes (extracted from an archive/PDF, or downloaded from
    a metadata provider), save small+large cover thumbnails to the covers
    directory. Returns (cover_filename, new_mtimes). filename is used as the
    tracking key (a source's own identity, stable across re-encodes); the
    actual destination filename is always re-encoded to .jpg -- see below.
    """
    covers_dir = get_covers_dir()
    if not covers_dir:
        return None, stored_mtimes

    manga_covers_dir = os.path.join(covers_dir, str(library_id), manga_name)
    os.makedirs(manga_covers_dir, exist_ok=True)

    name, ext = os.path.splitext(filename)
    # Thumbnails are always re-encoded as JPEG regardless of the source
    # format -- a fetched cover is commonly a PNG (AniList/MangaDex both
    # serve PNG), and PIL's PNG encoder ignores quality= entirely (a
    # JPEG-only parameter), so optimize=True, quality=85 did nothing for
    # those: confirmed live 2026-09-20, a fetched PNG thumbnail came out
    # 6-13x the size of an equivalent JPEG at the same pixel dimensions --
    # the actual cause of the cover picker feeling slow to open even for a
    # manga with only two candidate covers.
    out_name   = name + '.jpg'
    small_dest = os.path.join(manga_covers_dir, out_name)
    large_dest = os.path.join(manga_covers_dir, name + '+.jpg')

    stored_mtime = stored_mtimes.get(filename)
    both_exist = os.path.exists(small_dest) and os.path.exists(large_dest)
    if both_exist and stored_mtime is not None and source_mtime == stored_mtime:
        print(f"[Covers] Skipping unchanged: {filename}")
        return out_name, stored_mtimes

    new_mtimes = dict(stored_mtimes)
    try:
        img = Image.open(io.BytesIO(img_bytes))
        if img.mode != 'RGB':
            img = img.convert('RGB')
        small = img.copy()
        small.thumbnail((300, 450))
        small.save(small_dest, format='JPEG', optimize=True, quality=85)
        large = img.copy()
        large.thumbnail(large_size)
        large.save(large_dest, format='JPEG', optimize=True, quality=85)
        new_mtimes[filename] = source_mtime
        # A pre-conversion leftover pair under the old extension is now dead
        # weight -- the picker lists every file it finds, so it would show
        # up as a duplicate candidate alongside the new JPEG one.
        if ext.lower() not in ('.jpg', '.jpeg'):
            for stale in (os.path.join(manga_covers_dir, filename),
                          os.path.join(manga_covers_dir, name + '+' + ext)):
                if os.path.exists(stale):
                    try:
                        os.remove(stale)
                    except Exception:
                        pass
        print(f"[Covers] Processed {filename} -> small + large")
    except Exception as e:
        print(f"[Covers] Failed processing {filename}: {e}")
        return None, stored_mtimes

    return out_name, new_mtimes

# Target width (px) for a fetched cover. AniList's largest cover tops out
# around 500px, too soft for the full-width detail backdrop — when the
# AniList source is below this, we try MangaDex for a higher-res original.
FETCHED_COVER_TARGET_WIDTH = 900
# Large-variant cap for fetched covers, raised above the default 600x900 so
# a high-res MangaDex original isn't thrown away when rescaled.
FETCHED_COVER_LARGE_SIZE = (1000, 1500)

def _image_width(img_bytes: bytes) -> int:
    """Return the pixel width of an image, or 0 if it can't be read."""
    try:
        return Image.open(io.BytesIO(img_bytes)).width
    except Exception:
        return 0

async def resolve_best_cover(
    anilist_candidate: dict | None,
    mangadex_candidate: dict | None,
) -> tuple[str | None, bytes | None]:
    """
    Decide which cover image actually wins between an AniList candidate and
    its MangaDex counterpart, and download it.

    Source selection: AniList's cover is used by default, but if it's narrower
    than FETCHED_COVER_TARGET_WIDTH the MangaDex candidate's original-resolution
    cover is used instead when it's actually larger. Either candidate may be
    None (e.g. MangaDex-only match, or no MangaDex fallback found).

    This is the single source of truth for that decision — both
    fetch_and_set_cover (actually writing the cover) and search_metadata_endpoint
    (previewing what WOULD be written, before the user applies anything) call
    this same function, so the popup's preview can never disagree with what
    Apply actually does.

    Returns (chosen_url, chosen_bytes), or (None, None) if neither source
    yielded a usable image.
    """
    anilist_url = None
    if anilist_candidate:
        anilist_url = (
            anilist_candidate.get("cover_url_extra_large")
            or anilist_candidate.get("cover_url_large")
            or anilist_candidate.get("cover_url_medium")
        )

    chosen_bytes = None
    chosen_url = None
    width = 0
    if anilist_url:
        try:
            chosen_bytes = await metadata_fetch.download_cover_image(anilist_url)
            chosen_url = anilist_url
            width = _image_width(chosen_bytes)
        except Exception:
            chosen_bytes = None

    if width < FETCHED_COVER_TARGET_WIDTH and mangadex_candidate:
        md_url = mangadex_candidate.get("cover_url")
        if md_url:
            try:
                md_bytes = await metadata_fetch.download_cover_image(md_url)
                if _image_width(md_bytes) > width:
                    chosen_bytes = md_bytes
                    chosen_url = md_url
            except Exception:
                pass

    return chosen_url, chosen_bytes


def _cover_source_folder(manga: dict) -> str | None:
    """The folder whose own image files scans turn into covers: the manga's
    folder, except a oneshot's (its images are its pages) and a manga that is
    a single archive (no folder of its own)."""
    folder = manga.get("path") or ""
    if manga.get("manga_type") == "oneshot" or not os.path.isdir(folder):
        return None
    return folder


def _keep_folder_unchanged(manga: dict, folder: str, folder_mtime_before: float):
    """After Kinsho itself wrote or deleted a file in the manga's folder: moves
    the saved folder date along, so the next scan doesn't rescan the manga and
    move it to the top of Last Updated. Only when the folder was unchanged
    before, so a real change since the last scan is still picked up."""
    if manga.get("folder_mtime") == folder_mtime_before:
        manga["folder_mtime"] = os.path.getmtime(folder)


def _cover_sources_in_folder(manga: dict, cover_filename: str) -> list:
    """The image files in the manga's folder that cover_filename (a cover in
    the covers directory, always .jpg) was made from: the scan's tracked
    cover images with the same name."""
    folder = _cover_source_folder(manga)
    if not folder:
        return []
    stem = os.path.splitext(cover_filename)[0]
    return [src for src in (manga.get("cover_mtimes") or {})
            if os.path.splitext(src)[0] == stem and os.path.isfile(os.path.join(folder, src))]


async def fetch_and_set_cover(
    library_id: int,
    manga: dict,
    anilist_candidate: dict | None,
    mangadex_candidate: dict | None,
) -> bool:
    """
    Fetch a cover image for the matched manga and process it into the manga's
    covers directory (small + large), adding it as a new selectable option.

    Only fills manga["cover"] (the shared default) when the manga doesn't
    already have one — an existing cover (scan-derived, previously fetched, or
    picked) is never silently replaced by a later metadata fetch. The fetched
    file is still written to disk either way, so it always becomes available
    as an option in the cover picker even when it doesn't become the default.
    User-selected covers still take priority regardless, since the per-user
    override is checked before manga["cover"] when serving.

    The filename is derived from the candidate(s) themselves (see below), not
    a fixed name — a previous version always wrote to the same
    "anilist_cover.*" file, so fetching a cover a second time (a different
    provider, a different matched series, or just re-running the search)
    silently overwrote whatever was fetched before. A metadata-fetched cover
    is meant to only ever be removable by hand from the cover popup, same as
    any other cover file — never as a side effect of fetching again.

    Mutates manga["cover"] in place when applicable; the caller is responsible
    for persisting the change via save_app_data. Returns True if a cover file
    was successfully fetched and saved, regardless of whether it became the
    default.
    """
    chosen_url, chosen_bytes = await resolve_best_cover(anilist_candidate, mangadex_candidate)
    if not chosen_bytes:
        return False

    url_ext = os.path.splitext(urlparse(chosen_url).path)[1].lower()
    if url_ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        url_ext = '.jpg'
    # Stable per-candidate stem: re-fetching the exact same match again
    # reuses (refreshes) the same file, same as before, but a different
    # match -- a different provider, a different matched series -- gets its
    # own file instead of clobbering the previous one.
    stem_parts = []
    if anilist_candidate and anilist_candidate.get("anilist_id") is not None:
        stem_parts.append(f"anilist_{anilist_candidate['anilist_id']}")
    if mangadex_candidate and mangadex_candidate.get("mangadex_id"):
        stem_parts.append(f"mangadex_{mangadex_candidate['mangadex_id']}")
    provider = (mangadex_candidate or {}).get("provider")
    if provider in ("mangaupdates", "googlebooks", "openlibrary"):
        source_id = re.sub(r'[^A-Za-z0-9_-]', '', str(mangadex_candidate.get(f"{provider}_id") or "").replace("/works/", ""))
        if source_id:
            stem_parts.append(f"{provider}_{source_id}")
    stem = "_".join(stem_parts) if stem_parts else f"metadata_cover_{int(time.time())}"
    filename = f"{stem}{url_ext}"
    # The full-size image is saved in the manga's own folder too (user's
    # request 2026-10-08, like Save metadata to ComicInfo.xml): scans treat
    # it like any other cover image there. Recorded in cover_mtimes with its
    # date so the next scan skips it as unchanged.
    source_mtime = 0.0
    folder = _cover_source_folder(manga)
    if folder:
        tmp = os.path.join(folder, f".{filename}.kinsho-tmp")
        try:
            folder_mtime_before = os.path.getmtime(folder)
            target = os.path.join(folder, filename)
            with open(tmp, "wb") as f:
                f.write(chosen_bytes)
            os.replace(tmp, target)
            source_mtime = os.path.getmtime(target)
            manga.setdefault("cover_mtimes", {})[filename] = source_mtime
            _keep_folder_unchanged(manga, folder, folder_mtime_before)
        except OSError as e:
            print(f"[Covers] Could not save the fetched cover in {folder}: {e}")
            try:
                os.remove(tmp)
            except OSError:
                pass
    # Pass empty stored_mtimes so a re-fetch always re-processes the image
    # rather than skipping it as unchanged.
    result_fname, _ = process_cover_from_bytes(
        img_bytes=chosen_bytes,
        filename=filename,
        library_id=library_id,
        manga_name=manga["name"],
        stored_mtimes={},
        source_mtime=source_mtime,
        large_size=FETCHED_COVER_LARGE_SIZE,
    )
    if not result_fname:
        return False
    if not manga.get("cover"):
        manga["cover"] = result_fname
    return True

def auto_organize_library_root(library: dict):
    """
    For each library root path, move any loose case2 archive/pdf/epub files
    sitting directly in that folder into their own named subfolder.
    Only operates at the top level — does not walk into subfolders.
    Skips case1 archives (those that contain chapter subfolders inside).
    Skips if the destination subfolder already exists.
    """
    raw_paths = library.get("paths") or ([library["path"]] if library.get("path") else [])

    for lib_path in raw_paths:
        if not os.path.exists(lib_path):
            continue
        try:
            entries = os.listdir(lib_path)
        except Exception as e:
            print(f"[Organize] Cannot list {lib_path}: {e}")
            continue

        for fname in entries:
            fpath = os.path.join(lib_path, fname)
            if not os.path.isfile(fpath):
                continue

            is_organizable = is_pdf(fname) or is_epub(fname) or is_archive(fname)
            if not is_organizable:
                continue

            # Skip case1 archives (they contain chapter subfolders)
            if is_archive(fname):
                if classify_archive(fpath) == 'case1':
                    continue

            name_no_ext = os.path.splitext(fname)[0]
            dest_folder = os.path.join(lib_path, name_no_ext)
            dest_file   = os.path.join(dest_folder, fname)

            if os.path.exists(dest_folder):
                print(f"[Organize] Skipping (folder exists): {dest_folder}")
                continue

            try:
                os.makedirs(dest_folder)
                shutil.move(fpath, dest_file)
                print(f"[Organize] Moved {fname} -> {name_no_ext}/{fname}")
            except Exception as e:
                print(f"[Organize] Failed to move {fname}: {e}")

def relocate_dims_paths(library_id: int, manga_name: str, old_manga_path: str, new_manga_path: str):
    """
    When a manga folder has moved (same name, different parent), update all
    absolute paths stored in dims.json by replacing the old path prefix with
    the new one. Does not touch reading progress in admin.json.
    """
    dims = _safe_load_manga_dims(library_id, manga_name)
    changed = False

    for section in ("chapters", "volumes"):
        for source_id, source in dims.get(section, {}).items():
            old_path = source.get("path", "")
            if not old_path:
                continue
            if old_path.startswith(old_manga_path):
                new_path = new_manga_path + old_path[len(old_manga_path):]
                if new_path != old_path:
                    print(f"[Relocate] {manga_name}/{source.get('name')}: {old_path} -> {new_path}")
                    source["path"] = new_path
                    changed = True

    if changed:
        # If no cover was set from newly-scanned volumes, fall back to
        # the cover_image already stored in dims for any existing volume.
        if mangas[manga_path].get("cover") is None:
            sorted_vids = sorted(
                dims.get("volumes", {}).keys(),
                key=lambda vid: natural_sort_key(dims["volumes"][vid].get("name", vid))
            )
            for vid in sorted_vids:
                fallback = dims["volumes"][vid].get("cover_image")
                if fallback:
                    mangas[manga_path]["cover"] = fallback
                    break

        save_manga_dims(library_id, manga_name, dims)

def scan_library(library: dict, progress_cb=None, roots=None) -> tuple:
    """Returns (mangas, comicinfo_changed, pending_extractions) —

    roots (2026-11-10, folder watching): rescan only these folders (manga
    folders, or a new/removed folder in a library path) instead of the whole
    library: the walks start there, only manga under them are rescanned or
    removed, and every other manga is returned unchanged from data.json. A root
    that no longer exists removes the manga that were under it.
    comicinfo_changed is True if any manga's genres/tags were filled in from
    ComicInfo.xml during this scan, telling the caller to rebuild
    all_tags/all_genres once manga_data is saved. pending_extractions is a
    list of archive/PDF file paths found but deliberately NOT registered as
    any manga this pass, because library["auto_extract"] is on -- see the
    "AUTO-EXTRACT" guard inside PASS 2 below. Always [] for a library with
    the setting off.

    progress_cb(processed, total), if given, is called once per manga/folder
    candidate examined (skip or full rescan both count -- this is "how far
    through the library" progress, not "how many actually changed"). total is
    an estimate (last scan's manga count, or 1 for a never-scanned library) --
    a library that grew/shrank since won't show an exactly-100%-at-the-end
    bar, but it's close enough to tell whether a scan is actively working
    through a library versus stuck/idle, which is all this is for."""
    raw_paths = library.get("paths") or ([library["path"]] if library.get("path") else [])
    lib_paths = [p for p in raw_paths if p and os.path.exists(p)]
    library_id = library["id"]
    mangas = {}
    pending_extractions = []

    if not lib_paths:
        print(f"[ScanLib] No valid paths found for library {library_id}")
        return [], False, []

    existing_data = load_app_data()
    existing_mangas = existing_data.get("manga_data", {}).get(str(library_id), {}).get("mangas", [])
    _scan_total = max(len(existing_mangas), 1)
    _scan_processed = 0
    def _tick():
        nonlocal _scan_processed, _scan_total
        _scan_processed += 1
        _scan_total = max(_scan_total, _scan_processed)  # library grew since the last scan
        if progress_cb:
            progress_cb(_scan_processed, _scan_total)
    existing_by_id = {m["id"]: m for m in existing_mangas if "id" in m}

    # Where the walks start: the library paths, or only the given roots.
    if roots is not None:
        roots = [os.path.normpath(r) for r in roots]
        walk_roots = [r for r in roots if os.path.isdir(r)]
        _scan_total = max(len(roots), 1)
    else:
        walk_roots = lib_paths

    def _under_roots(path: str) -> bool:
        if roots is None:
            return True
        path = os.path.normpath(path or "")
        return any(path == r or path.startswith(r + os.sep) for r in roots)

    # ── PASS 1: loose folders (recursive classification) ──
    # We do a single os.walk and for every folder that _classify_loose_folder
    # identifies as a manga we register it. Nested mangas are collected and
    # processed as independent entries; the walk naturally descends into them
    # so they will be picked up when os.walk reaches their path.
    # We track which paths have already been registered to avoid double-registration.
    _loose_registered: set = set()

    def _case2_cover_from_existing_volumes(dims: dict):
        """Any case2 manga's cover_image, from the volume that sorts first
        by name, or None if no volume has one recorded. Reads only from
        `dims` -- safe to call from the unchanged-skip fast path (mirrors
        _flat_scan_cover_fallback's own reasoning right below) as well as
        after a real rescan's per-volume loop, so a manga stuck with
        cover: None (e.g. from before this fallback existed) can self-heal
        on the very next scan, changed or not, rather than only when some
        volume happens to actually need reprocessing."""
        sorted_vids = sorted(
            dims.get("volumes", {}).keys(),
            key=lambda vid: natural_sort_key(dims["volumes"][vid].get("name", vid))
        )
        for vid in sorted_vids:
            fallback = dims["volumes"][vid].get("cover_image")
            if fallback:
                return fallback
        return None

    def _flat_scan_cover_fallback(manga_path: str, manga_name: str, manga_type: str,
                                   classification: dict, dims: dict):
        """Flat-scan libraries have no dedicated per-manga cover convention
        (a case1/case2 folder here is just chapter/volume subfolders, no
        loose cover file sitting alongside them) -- process_manga_covers
        leaves "cover" at None for these. Falls back to the first page of
        the first chapter/volume, same "first image" convention oneshots
        and case2 volume covers already use. Reads only from `dims`
        (never rescans anything itself), so it's safe to call from the
        unchanged-skip fast path below as well as a real rescan -- a manga
        scanned before this fallback existed (or before flat_scan was
        toggled on) would otherwise carry a stale cover: None forever,
        since nothing on disk changes just because the app gained new
        fallback logic.
        """
        if not classification["content_subfolders"]:
            return
        first_dirname = classification["content_subfolders"][0]
        if manga_type == "case1":
            first_item = dims.get("chapters", {}).get(make_id(manga_name + ":" + first_dirname))
            first_fname = (first_item or {}).get("filenames") or [None]
            first_fname = first_fname[0]
            if not (first_item and first_fname):
                return
            try:
                with open(os.path.join(first_item["path"], first_fname), "rb") as cf:
                    cover_bytes = cf.read()
                # unit_cover_mtimes, NOT cover_mtimes -- a composed
                # "{chapter}_{filename}" key can never match a real
                # top-level file, so process_manga_covers' orphan-cleanup
                # would delete it the next time this manga is rescanned
                # while this particular chapter happens to be unchanged.
                result_fname, new_unit_cover_mtimes = process_cover_from_bytes(
                    cover_bytes, first_dirname + "_" + first_fname,
                    library_id, manga_name,
                    mangas[manga_path].get("unit_cover_mtimes", {}), first_item["mtime"]
                )
                if result_fname:
                    mangas[manga_path]["cover"] = result_fname
                    mangas[manga_path].setdefault("unit_cover_mtimes", {}).update(new_unit_cover_mtimes)
            except Exception as e:
                print(f"[ScanLib] Flat-scan chapter cover fallback failed: {e}")
        else:
            first_item = dims.get("volumes", {}).get(make_id(manga_name + ":vol:" + first_dirname))
            first_cover = (first_item or {}).get("cover_image")
            if first_cover:
                mangas[manga_path]["cover"] = first_cover

    def _register_loose_manga(manga_path: str, classification: dict):
        if manga_path in mangas or manga_path in _loose_registered:
            return
        _loose_registered.add(manga_path)
        _tick()

        manga_name   = os.path.basename(manga_path)
        manga_id     = make_id(manga_name)
        existing     = existing_by_id.get(manga_id, {})
        stored_mtime = existing.get("folder_mtime")
        stored_cover_mtimes = existing.get("cover_mtimes", {})
        # Deliberately separate from cover_mtimes above: that dict is
        # process_manga_covers' own bookkeeping of top-level loose cover
        # FILES sitting directly in manga_path, and its orphan-cleanup
        # deletes any key it doesn't recognize as one of those. A per-volume
        # cover uses a composed name ("{volume_name}_{page_filename}") that
        # can never match a real top-level file, so merging it into the same
        # dict meant process_manga_covers would delete it the next time this
        # manga is rescanned while that specific volume happens to be
        # unchanged (skipped, so never regenerated) -- confirmed live as the
        # cause of a converted manga's volume 1 cover vanishing after a
        # later auto-extract batch left it unreprocessed while sibling
        # volumes were. See the case2 branch below and its archive-based
        # counterpart in PASS 2 for the actual fix.
        stored_unit_cover_mtimes = existing.get("unit_cover_mtimes", {})
        current_mtime = os.path.getmtime(manga_path)
        manga_type    = classification["manga_type"]  # "case1" or "case2"
        # Archive/PDF/EPUB files next to the subfolders are chapters/volumes
        # of this manga too (the same type). An auto-extract library leaves
        # archives and PDFs out: they become folders after extraction.
        unit_files = [
            (f, fp, kind) for f, fp, kind in classification.get("files", [])
            if not (library.get("auto_extract") and kind in ("archive", "pdf"))
            and os.path.splitext(f)[0] not in classification["content_subfolders"]
        ]

        if manga_type == "case2" and library.get("rename_volumes"):
            # Must run before folder_unchanged/any_subfolder_changed below --
            # a rename bumps manga_path's own mtime (recomputed right after),
            # and content_subfolders/dims are mutated in place so every check
            # further down sees the final, already-renamed state.
            _apply_volume_renames(library_id, manga_path, manga_name, manga_id, classification)
            current_mtime = os.path.getmtime(manga_path)

        def _dims_paths_valid(manga_name: str) -> bool:
            dims = _safe_load_manga_dims(library_id, manga_name)
            sources = {**dims.get("chapters", {}), **dims.get("volumes", {})}
            if not sources:
                return True  # nothing stored yet, not a stale-path problem
            return all(os.path.exists(s.get("path", "")) for s in sources.values())

        folder_unchanged = stored_mtime is not None and current_mtime == stored_mtime
        # The manga's own top folder only changes mtime when a DIRECT entry
        # is added/removed/renamed (a whole chapter/volume subfolder
        # appearing or disappearing) - deleting a page from INSIDE an
        # existing chapter/volume subfolder only bumps THAT subfolder's own
        # mtime, never the parent manga folder's. The per-subfolder check
        # further down is already correct, but relying on this folder-level
        # check alone meant it never got reached for that kind of edit.
        any_subfolder_changed = False
        if folder_unchanged:
            existing_dims_peek = _safe_load_manga_dims(library_id, manga_name)
            bucket = existing_dims_peek.get("chapters" if manga_type == "case1" else "volumes", {})
            id_infix = ":" if manga_type == "case1" else ":vol:"
            for dirname in classification["content_subfolders"]:
                sub_id = make_id(manga_name + id_infix + dirname)
                stored_sub_mtime = bucket.get(sub_id, {}).get("mtime")
                try:
                    current_sub_mtime = os.path.getmtime(os.path.join(manga_path, dirname))
                except OSError:
                    any_subfolder_changed = True
                    break
                if stored_sub_mtime != current_sub_mtime:
                    any_subfolder_changed = True
                    break
            for f, fp, _ in unit_files:
                if any_subfolder_changed:
                    break
                stored_file_mtime = bucket.get(make_id(manga_name + id_infix + os.path.splitext(f)[0]), {}).get("mtime")
                try:
                    any_subfolder_changed = stored_file_mtime != os.path.getmtime(fp)
                except OSError:
                    any_subfolder_changed = True

        dims_paths_valid = _dims_paths_valid(manga_name)
        if folder_unchanged and not any_subfolder_changed and dims_paths_valid:
            print(f"[ScanLib] Skipping unchanged loose: {manga_name}")
            if existing.get("path") and existing["path"] != manga_path:
                relocate_dims_paths(library_id, manga_name, existing["path"], manga_path)
            mangas[manga_path] = {**existing, "path": manga_path}
            # A manga sitting on a stale cover: None (scanned before this
            # fallback existed, or before flat_scan was toggled on) would
            # otherwise never get revisited -- this whole branch exists
            # specifically because nothing on disk changed.
            if library.get("flat_scan") and mangas[manga_path].get("cover") is None:
                _flat_scan_cover_fallback(
                    manga_path, manga_name, manga_type, classification,
                    _safe_load_manga_dims(library_id, manga_name)
                )
            elif manga_type == "case2" and mangas[manga_path].get("cover") is None:
                fallback = _case2_cover_from_existing_volumes(_safe_load_manga_dims(library_id, manga_name))
                if fallback:
                    mangas[manga_path]["cover"] = fallback
        else:
            print(f"[ScanLib] Rescanning loose ({manga_type}): {manga_name}")
            default_cover, new_cover_mtimes = process_manga_covers(
                manga_path, library_id, manga_name, stored_cover_mtimes
            )
            mangas[manga_path] = {
                "id":           manga_id,
                "name":         manga_name,
                "path":         manga_path,
                "cover":        default_cover,
                "folder_mtime": current_mtime,
                "cover_mtimes": new_cover_mtimes,
                "unit_cover_mtimes": dict(stored_unit_cover_mtimes),
                "last_updated": datetime.now().isoformat(),
                "manga_type":   "loose",
            }

        # Only rescan content subfolders if something actually changed --
        # but "changed" must include dims_paths_valid being False, not just
        # the two mtime checks: a stale chapter/volume id whose path no
        # longer exists doesn't move the manga's own folder mtime or any
        # CURRENT subfolder's mtime (there's nothing left to bump -- the
        # rename/removal that orphaned it may have happened scans ago), so
        # without this the branch above correctly detects and reports
        # "Rescanning" for exactly this reason, then this guard immediately
        # returned anyway before ever reaching the valid_chapter_ids/
        # valid_volume_ids pruning loop below -- the actual fix for a stale
        # id, per the entries far above this in CLAUDE.md, silently never
        # ran. Confirmed live: a manga stuck with both a renamed chapter's
        # old id and its new one side by side in dims.json, unpruned across
        # repeated rescans, until this same three-way condition was applied
        # here too.
        if folder_unchanged and not any_subfolder_changed and dims_paths_valid:
            return

        dims = _safe_load_manga_dims(library_id, manga_name)
        ids_before = set(dims.get("chapters", {})) | set(dims.get("volumes", {}))
        removed: dict[str, dict] = {}

        if manga_type == "case1":
            # Content subfolders are chapters
            valid_chapter_ids = set()
            for dirname in classification["content_subfolders"]:
                chapter_full_path = os.path.join(manga_path, dirname)
                chapter_id        = make_id(manga_name + ":" + dirname)
                valid_chapter_ids.add(chapter_id)
                chapter_mtime     = os.path.getmtime(chapter_full_path)
                existing_chapter  = dims["chapters"].get(chapter_id, {})

                if existing_chapter.get("mtime") == chapter_mtime:
                    print(f"[ScanLib] Chapter unchanged: {dirname}")
                    continue

                print(f"[ScanLib] Scanning chapter: {dirname}")
                if existing_chapter.get("source") == "archive":
                    _cleanup_stale_archive_thumbs(library_id, manga_name, chapter_id)
                files = sorted(
                    [f for f in os.listdir(chapter_full_path)
                     if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                    key=natural_sort_key
                )
                pages = []
                for fname in files:
                    try:
                        img = Image.open(os.path.join(chapter_full_path, fname))
                        w, h = img.size
                        pages.append({"w": w, "h": h})
                    except Exception:
                        pages.append({"w": 800, "h": 1100})

                dims["chapters"][chapter_id] = {
                    "name":      dirname,
                    "path":      chapter_full_path,
                    "mtime":     chapter_mtime,
                    "pages":     pages,
                    "source":    "loose",
                    "filenames": files,
                }

            for f, fp, kind in unit_files:
                chapter_name = os.path.splitext(f)[0]
                chapter_id   = make_id(manga_name + ":" + chapter_name)
                valid_chapter_ids.add(chapter_id)
                file_mtime   = os.path.getmtime(fp)
                if dims["chapters"].get(chapter_id, {}).get("mtime") == file_mtime:
                    print(f"[ScanLib] Chapter unchanged: {f}")
                    continue
                print(f"[ScanLib] Scanning {kind} chapter: {f}")
                entry = _scan_file_chapter(chapter_name, fp, kind, file_mtime)
                if entry:
                    dims["chapters"][chapter_id] = entry

            # Prune chapters whose backing subfolder is no longer present
            # under this name -- renamed or deleted. The loop above always
            # visits every CURRENTLY existing subfolder (unchanged ones
            # included, via `continue`), so anything left in dims["chapters"]
            # outside valid_chapter_ids at this point is genuinely gone, not
            # just not-yet-rescanned. Only reached when something in this
            # manga actually changed (see the early `return` above) -- a
            # pass where truly nothing changed can't have lost a chapter
            # either, since renaming/removing a direct subfolder always
            # bumps this manga's own top folder mtime, which is what that
            # early return is keyed on.
            stale_ids = set(dims["chapters"]) - valid_chapter_ids
            for stale_id in stale_ids:
                stale_name = dims["chapters"][stale_id].get("name", stale_id)
                print(f"[ScanLib] Removing chapter no longer on disk: {stale_name}")
                removed[stale_id] = dims["chapters"].pop(stale_id)
            bucket, added_ids = "chapters", valid_chapter_ids - ids_before

            if library.get("flat_scan") and mangas[manga_path].get("cover") is None:
                _flat_scan_cover_fallback(manga_path, manga_name, manga_type, classification, dims)

        else:
            # manga_type == "case2": content subfolders are volumes
            if "volumes" not in dims:
                dims["volumes"] = {}

            valid_vol_ids = set()
            for dirname in classification["content_subfolders"]:
                vol_full_path = os.path.join(manga_path, dirname)
                vol_id        = make_id(manga_name + ":vol:" + dirname)
                valid_vol_ids.add(vol_id)
                vol_mtime     = os.path.getmtime(vol_full_path)
                existing_vol  = dims["volumes"].get(vol_id, {})

                if existing_vol.get("mtime") == vol_mtime:
                    print(f"[ScanLib] Loose volume unchanged: {dirname}")
                    continue

                print(f"[ScanLib] Scanning loose volume: {dirname}")
                if existing_vol.get("source") == "archive":
                    _cleanup_stale_archive_thumbs(library_id, manga_name, vol_id)
                files = sorted(
                    [f for f in os.listdir(vol_full_path)
                     if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                    key=natural_sort_key
                )
                pages = []
                cover_fname = None
                for i, fname in enumerate(files):
                    try:
                        img = Image.open(os.path.join(vol_full_path, fname))
                        w, h = img.size
                        pages.append({"w": w, "h": h})
                    except Exception:
                        pages.append({"w": 800, "h": 1100})
                    if i == 0:
                        # Use first image as cover
                        cover_fname = dirname + "_" + fname
                        try:
                            with open(os.path.join(vol_full_path, fname), "rb") as cf:
                                cover_bytes = cf.read()
                            # unit_cover_mtimes, NOT cover_mtimes -- see the
                            # comment where stored_unit_cover_mtimes is read,
                            # near the top of this function.
                            result_fname, new_unit_cover_mtimes = process_cover_from_bytes(
                                cover_bytes, cover_fname,
                                library_id, manga_name,
                                mangas[manga_path].get("unit_cover_mtimes", {}), vol_mtime
                            )
                            if result_fname:
                                cover_fname = result_fname
                                mangas[manga_path].setdefault("unit_cover_mtimes", {}).update(new_unit_cover_mtimes)
                        except Exception as e:
                            print(f"[ScanLib] Loose volume cover failed: {e}")
                            cover_fname = None

                dims["volumes"][vol_id] = {
                    "name":        dirname,
                    "path":        vol_full_path,
                    "mtime":       vol_mtime,
                    "pages":       pages,
                    "cover_image": cover_fname,
                    "source":      "loose",
                    "filenames":   files,
                }
                # Set the manga's own cover from the first freshly-scanned
                # volume that has one, same as the archive-based case2 path
                # already does. Unconditional here (not gated on anything
                # about this specific pass) -- deliberately NOT nested
                # inside the stale-volume pruning loop below, which is where
                # this used to live: that meant it only ever ran when a
                # volume was actually being REMOVED this pass, so a from-
                # scratch conversion of an entire archive-based manga (every
                # volume rewritten in the same pass, nothing stale to prune)
                # never set a manga-level cover at all -- confirmed live as
                # the cause of a converted manga showing "No Cover" despite
                # every individual volume having its own correct cover.
                if mangas[manga_path].get("cover") is None and cover_fname is not None:
                    mangas[manga_path]["cover"] = cover_fname

            unit_cover_mtimes = mangas[manga_path].setdefault("unit_cover_mtimes", {})
            for f, fp, kind in unit_files:
                vol_name  = os.path.splitext(f)[0]
                vol_id    = make_id(manga_name + ":vol:" + vol_name)
                valid_vol_ids.add(vol_id)
                vol_mtime = os.path.getmtime(fp)
                if dims["volumes"].get(vol_id, {}).get("mtime") == vol_mtime:
                    print(f"[ScanLib] Volume unchanged: {f}")
                    continue
                print(f"[ScanLib] Scanning {kind} volume: {f}")
                dims["volumes"][vol_id], cover_fname = _scan_file_volume(
                    library_id, manga_name, vol_name, fp, kind, vol_mtime, unit_cover_mtimes)
                if mangas[manga_path].get("cover") is None and cover_fname is not None:
                    mangas[manga_path]["cover"] = cover_fname

            if library.get("flat_scan") and mangas[manga_path].get("cover") is None:
                _flat_scan_cover_fallback(manga_path, manga_name, manga_type, classification, dims)

            # Prune volumes whose backing subfolder is no longer present
            # under this name -- same reasoning as the case1 chapter prune
            # above.
            stale_ids = set(dims["volumes"]) - valid_vol_ids
            for stale_id in stale_ids:
                stale_name = dims["volumes"][stale_id].get("name", stale_id)
                print(f"[ScanLib] Removing volume no longer on disk: {stale_name}")
                removed[stale_id] = dims["volumes"].pop(stale_id)
            bucket, added_ids = "volumes", valid_vol_ids - ids_before

            # If nothing above set a cover (e.g. every volume was unchanged
            # and skipped this pass, so the loop above never ran its
            # cover-setting branch at all), fall back to whatever cover_image
            # is already stored for any existing volume -- same two-tier
            # fallback the archive-based case2 path uses.
            if manga_type == "case2" and mangas[manga_path].get("cover") is None:
                fallback = _case2_cover_from_existing_volumes(dims)
                if fallback:
                    mangas[manga_path]["cover"] = fallback

        id_map, new_names, counts, noted = _carry_over_replaced(dims, bucket, manga_name, removed, added_ids)
        save_manga_dims(library_id, manga_name, dims)
        if id_map:
            _remap_renamed_volume_ids(library_id, manga_id, id_map, new_names)
        if counts:
            _rescale_page_positions(library_id, manga_id, counts)
        _prune_stale_reading_history(library_id, manga_id, dims, stale_ids - noted)

    def _register_oneshot_manga(manga_path: str):
        """
        Flat-scan only (see below): a top-level folder with no chapter/volume
        subfolders that directly contains images -- e.g. a oneshot. Modeled as
        a manga with exactly one chapter (the folder's own images), so it goes
        through the same dims shape and reading-history/integrity/comicinfo
        machinery every other chapter-based manga already does -- manga_type
        == "oneshot" is the only thing that behaves differently, used by the
        /manga/{library_id}/{manga_id} route to skip straight to the reader
        instead of rendering a detail page.
        """
        if manga_path in mangas:
            return
        _tick()
        try:
            files = sorted(
                [f for f in os.listdir(manga_path)
                 if os.path.isfile(os.path.join(manga_path, f))
                 and os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                key=natural_sort_key
            )
        except Exception as e:
            print(f"[ScanLib] Cannot list {manga_path}: {e}")
            return
        if not files:
            return  # empty folder -- not a manga

        manga_name    = os.path.basename(manga_path)
        manga_id      = make_id(manga_name)
        existing      = existing_by_id.get(manga_id, {})
        stored_mtime  = existing.get("folder_mtime")
        current_mtime = os.path.getmtime(manga_path)
        stored_cover_mtimes = existing.get("cover_mtimes", {})

        if stored_mtime is not None and current_mtime == stored_mtime:
            print(f"[ScanLib] Skipping unchanged oneshot: {manga_name}")
            if existing.get("path") and existing["path"] != manga_path:
                relocate_dims_paths(library_id, manga_name, existing["path"], manga_path)
            mangas[manga_path] = {**existing, "path": manga_path}
            return

        print(f"[ScanLib] Scanning oneshot: {manga_name}")
        # only_files=[files[0]] -- a oneshot has no chapter/volume subfolders,
        # every page sits directly in manga_path, so without this restriction
        # process_manga_covers treats every single page as its own candidate
        # cover (confirmed live 2026-09-20: a 459-page oneshot had accumulated
        # 459 cover files). Only the first page should ever be a candidate.
        default_cover, new_cover_mtimes = process_manga_covers(
            manga_path, library_id, manga_name, stored_cover_mtimes, only_files=[files[0]]
        )
        mangas[manga_path] = {
            "id":           manga_id,
            "name":         manga_name,
            "path":         manga_path,
            "cover":        default_cover,
            "folder_mtime": current_mtime,
            "cover_mtimes": new_cover_mtimes,
            "last_updated": datetime.now().isoformat(),
            "manga_type":   "oneshot",
        }

        pages = []
        for fname in files:
            try:
                img = Image.open(os.path.join(manga_path, fname))
                w, h = img.size
                pages.append({"w": w, "h": h})
            except Exception:
                pages.append({"w": 800, "h": 1100})

        chapter_id = make_id(manga_name + ":oneshot")
        dims = _safe_load_manga_dims(library_id, manga_name)
        dims["chapters"][chapter_id] = {
            "name":      manga_name,
            "path":      manga_path,
            "mtime":     current_mtime,
            "pages":     pages,
            "source":    "loose",
            "filenames": files,
        }
        save_manga_dims(library_id, manga_name, dims)

    # ── FLAT SCAN: one folder = one manga, no nested-manga detection at all ──
    # Opt-in per library (library["flat_scan"], set at library creation --
    # see settings.html). Every direct child of the library path becomes
    # exactly one manga: if it has its own chapter/volume subfolders it's
    # scanned the normal loose way (_classify_loose_folder/_register_loose_manga,
    # unchanged), otherwise -- if it directly contains images with no
    # subfolders at all -- it's a oneshot (_register_oneshot_manga, above).
    # This exists because the standard recursive walk below (PASS 1) looks
    # for manga-shaped structure at every depth: pointed at a folder full of
    # oneshots, each individual oneshot folder "contains only images" by
    # _classify_loose_folder's own rule, which makes the folder ABOVE them
    # (the library path itself, or some intermediate folder) look like one
    # single case2-loose manga whose "volumes" are actually a pile of
    # unrelated oneshot titles. PASS 1/2 below are skipped entirely for a
    # flat-scan library (see the `if library.get("flat_scan")` guards in
    # each), since this replaces them rather than supplementing them.
    if library.get("flat_scan"):
        for lib_path in lib_paths:
            try:
                children = sorted(
                    (e for e in os.scandir(lib_path) if e.is_dir()),
                    key=lambda e: natural_sort_key(e.name)
                )
            except Exception as e:
                print(f"[ScanLib] Cannot list {lib_path}: {e}")
                continue
            for entry in children:
                manga_path = entry.path
                if roots is not None and not any(
                        os.path.normpath(manga_path) == r or r.startswith(os.path.normpath(manga_path) + os.sep)
                        for r in roots):
                    continue
                classification = _classify_loose_folder(manga_path)
                if classification["is_manga"]:
                    _register_loose_manga(manga_path, classification)
                else:
                    _register_oneshot_manga(manga_path)

    for lib_path in walk_roots:
        for dirpath, dirnames, filenames in os.walk(lib_path):
            dirnames.sort(key=natural_sort_key)
            if library.get("flat_scan"):
                dirnames[:] = []
                continue  # flat-scan libraries are populated by the one-level walk above, not PASS 1
            if dirpath in _loose_registered:
                continue  # already processed as a nested manga
            classification = _classify_loose_folder(dirpath)
            if classification["is_manga"]:
                _register_loose_manga(dirpath, classification)
            # Nested mangas found inside this folder will be reached by os.walk naturally;
            # _loose_registered prevents double-processing.

    # ── PASS 2: scan folders for archive/pdf/epub files ──
    for lib_path in walk_roots:
        for dirpath, dirnames, filenames in os.walk(lib_path):
            dirnames.sort(key=natural_sort_key)
            if library.get("flat_scan"):
                dirnames[:] = []
                continue  # flat-scan libraries are populated by the one-level walk above, not PASS 2
            filenames_sorted = sorted(filenames, key=natural_sort_key)

            # Collect archive/pdf/epub files directly in this folder
            archive_files = [f for f in filenames_sorted if is_archive(f)]
            pdf_files     = [f for f in filenames_sorted if is_pdf(f)]
            epub_files    = [f for f in filenames_sorted if is_epub(f)]
            # Progress counts manga, not folders: ticking every folder os.walk
            # visits (each loose chapter is one) pushed the bar to e.g.
            # "5144 / 131" (2026-10-26). Only a folder holding archive/pdf/epub
            # files can register anything in this pass.
            if archive_files or pdf_files or epub_files:
                _tick()

            # ── AUTO-EXTRACT: divert archive/pdf files instead of registering them ──
            # Opt-in per library (library["auto_extract"], toggleable any
            # time in Settings -- unlike flat_scan this isn't locked to
            # creation time, since converting an existing archive-based
            # library into a loose one is exactly the point). epub_files is
            # deliberately untouched -- auto_extract.py has no EPUB support
            # (de-comp doesn't either) and Kinsho already has its own
            # dedicated EPUB text reader, which this feature has no reason
            # to interfere with.
            #
            # Diverting here (before CASE 1/2/3 below ever see these files)
            # means none of them get a dims.json entry or a thumbnail this
            # pass -- run_auto_extraction() converts each file to a loose
            # folder in the background after this scan completes and saves,
            # then triggers a fresh rescan, at which point the now-loose
            # folder is picked up by the normal PASS 1 loose classification
            # above with zero special-casing needed here. This is also what
            # makes a manga with SOME loose volumes and some freshly-dropped
            # archive files (e.g. a new nyaa-server download landing next to
            # already-converted volumes) work with no extra logic: PASS 1
            # already registered it as loose from its existing subfolders,
            # and clearing archive_files here just means CASE 2/3 below find
            # nothing left to add this pass for the new file specifically.
            if library.get("auto_extract"):
                for f in archive_files:
                    pending_extractions.append(os.path.join(dirpath, f))
                for f in pdf_files:
                    pending_extractions.append(os.path.join(dirpath, f))
                archive_files = []
                pdf_files = []

            # ── CASE 1: standalone cbz that is itself a manga ──
            for arc_file in archive_files:
                arc_path = os.path.join(dirpath, arc_file)
                case = classify_archive(arc_path)
                if case != 'case1':
                    continue

                manga_name = os.path.splitext(arc_file)[0]
                manga_id   = make_id(manga_name)
                # Use the cbz file path as the unique key
                if arc_path in mangas:
                    continue

                existing        = existing_by_id.get(manga_id, {})
                stored_mtime    = existing.get("file_mtime")
                current_mtime   = os.path.getmtime(arc_path)

                def _arc_dims_valid(manga_name: str, arc_path: str) -> bool:
                    # Only ever called once stored_mtime is already known to be set
                    # (see the short-circuited `and` at the call site below) -- so
                    # "nothing stored" here always means a previously-scanned manga
                    # whose dims.json just came back empty (corrupted and caught by
                    # _safe_load_manga_dims, never a legitimate first-time scan,
                    # which would have short-circuited before ever reaching this
                    # call). Must be treated as invalid so the manga actually gets
                    # rebuilt instead of being left permanently chapter-less.
                    dims = _safe_load_manga_dims(library_id, manga_name)
                    sources = {**dims.get("chapters", {}), **dims.get("volumes", {})}
                    if not sources:
                        return False
                    return all(os.path.exists(s.get("path", "")) for s in sources.values())

                if stored_mtime is not None and current_mtime == stored_mtime and _arc_dims_valid(manga_name, arc_path):
                    print(f"[ScanLib] Skipping unchanged case1: {manga_name}")
                    mangas[arc_path] = existing
                    continue

                print(f"[ScanLib] Scanning case1: {manga_name}")
                _invalidate_stale_source_caches(arc_path)
                stored_cover_mtimes = existing.get("cover_mtimes", {})
                new_cover_mtimes    = dict(stored_cover_mtimes)
                default_cover       = None

                arc = open_archive(arc_path)
                if arc is None:
                    continue
                with arc:
                    # Find chapter subdirs and loose images at chapter level
                    all_names = arc.namelist()
                    # Detect if there's a top-level manga wrapper folder
                    top_dirs = set()
                    for n in all_names:
                        parts = n.split('/')
                        if len(parts) > 1 and parts[0]:
                            top_dirs.add(parts[0])

                    has_wrapper = (
                        len(top_dirs) == 1
                        and not re.search(r'chapter', list(top_dirs)[0], re.IGNORECASE)
                    )
                    prefix = (list(top_dirs)[0] + '/') if has_wrapper else ''

                    # Collect chapter subdirs
                    chapter_dirs = sorted(set(
                        n[len(prefix):].split('/')[0]
                        for n in all_names
                        if n.startswith(prefix)
                        and len(n[len(prefix):].split('/')) > 1
                        and re.search(r'chapter', n[len(prefix):].split('/')[0], re.IGNORECASE)
                    ), key=natural_sort_key)

                    # Loose images at the chapter level (same depth as chapter dirs)
                    loose_images = sorted([
                        n for n in all_names
                        if n.startswith(prefix)
                        and '/' not in n[len(prefix):]
                        and os.path.splitext(n)[1].lower() in IMAGE_EXTENSIONS
                    ], key=lambda x: natural_sort_key(x))

                    covers_dir = get_covers_dir()
                    manga_covers_dir = os.path.join(covers_dir, str(library_id), manga_name)
                    os.makedirs(manga_covers_dir, exist_ok=True)

                    # Process loose cover images
                    for entry_name in loose_images:
                        fname = os.path.basename(entry_name)
                        img_bytes = read_archive_entry_bytes(arc, entry_name)
                        if img_bytes:
                            cover_filename, new_cover_mtimes = process_cover_from_bytes(
                                img_bytes, fname, library_id, manga_name,
                                new_cover_mtimes, current_mtime
                            )
                            # cover_filename (the actual saved file, always
                            # .jpg now -- see process_cover_from_bytes), NOT
                            # fname (the source entry's own name/extension).
                            if default_cover is None and cover_filename:
                                default_cover = cover_filename

                    # If no loose covers, use first image of first chapter
                    if default_cover is None and chapter_dirs:
                        first_ch = chapter_dirs[0]
                        ch_images = sorted([
                            n for n in all_names
                            if n.startswith(prefix + first_ch + '/')
                            and os.path.splitext(n)[1].lower() in IMAGE_EXTENSIONS
                        ], key=natural_sort_key)
                        if ch_images:
                            fname = os.path.basename(ch_images[0])
                            img_bytes = read_archive_entry_bytes(arc, ch_images[0])
                            if img_bytes:
                                cover_filename, new_cover_mtimes = process_cover_from_bytes(
                                    img_bytes, fname, library_id, manga_name,
                                    new_cover_mtimes, current_mtime
                                )
                                # cover_filename (the actual saved file,
                                # always .jpg now), NOT fname (the source
                                # entry's own name/extension).
                                if cover_filename:
                                    default_cover = cover_filename

                    # Scan chapters and page dims
                    dims = _safe_load_manga_dims(library_id, manga_name)
                    for ch_dir in chapter_dirs:
                        chapter_id = make_id(manga_name + ":" + ch_dir)
                        existing_ch = dims["chapters"].get(chapter_id, {})
                        # Use archive mtime as chapter mtime (no per-chapter mtime inside zip)
                        if existing_ch.get("mtime") == current_mtime:
                            print(f"[ScanLib] Chapter unchanged (case1): {ch_dir}")
                            continue
                        ch_images = sorted([
                            n for n in all_names
                            if n.startswith(prefix + ch_dir + '/')
                            and os.path.splitext(n)[1].lower() in IMAGE_EXTENSIONS
                        ], key=natural_sort_key)
                        pages = [{"w": w, "h": h} for w, h in
                                (get_archive_image_dims(arc_path, n) for n in ch_images)]
                        dims["chapters"][chapter_id] = {
                            "name":       ch_dir,
                            "path":       arc_path,
                            "prefix":     prefix + ch_dir + '/',
                            "mtime":      current_mtime,
                            "pages":      pages,
                            "source":     "archive",
                            "page_count": len(pages),
                        }
                    save_manga_dims(library_id, manga_name, dims)

                mangas[arc_path] = {
                    "id":           manga_id,
                    "name":         manga_name,
                    "path":         arc_path,
                    "cover":        default_cover,
                    "file_mtime":   current_mtime,
                    "cover_mtimes": new_cover_mtimes,
                    "last_updated": datetime.now().isoformat(),
                    "manga_type":   "case1",
                }

            # ── CASE 2 & 3: archives inside a manga folder ──
            # Only process if this folder itself contains archive/pdf/epub files
            # that are NOT case1 (i.e., don't have internal chapter structure)
            # One rule for the whole folder (see CHAPTER_WORD_RE): when any
            # file's name starts with a chapter word, every file is a chapter
            # (case3, PDF/EPUB included); otherwise every file is a volume.
            unit_files = []  # (filename, full_path, type)

            for arc_file in archive_files:
                arc_path = os.path.join(dirpath, arc_file)
                if classify_archive(arc_path) == 'case1':
                    continue  # handled above
                unit_files.append((arc_file, arc_path, 'archive'))

            for pdf_file in pdf_files:
                unit_files.append((pdf_file, os.path.join(dirpath, pdf_file), 'pdf'))

            for epub_file in epub_files:
                unit_files.append((epub_file, os.path.join(dirpath, epub_file), 'epub'))

            if any(is_chapter_name(os.path.splitext(f)[0]) for f, _, _ in unit_files):
                case2_files, case3_files = [], unit_files
            else:
                case2_files, case3_files = unit_files, []

            # ── CASE 3 ──
            if case3_files:
                manga_path = dirpath
                manga_name = os.path.basename(manga_path)
                if manga_path in mangas:
                    # Already registered as loose, files included — skip
                    pass
                else:
                    manga_id          = make_id(manga_name)
                    existing          = existing_by_id.get(manga_id, {})
                    stored_folder_mtime = existing.get("folder_mtime")
                    current_folder_mtime = os.path.getmtime(manga_path)
                    stored_cover_mtimes = existing.get("cover_mtimes", {})

                    folder_unchanged = stored_folder_mtime is not None and current_folder_mtime == stored_folder_mtime
                    # A folder's own mtime only moves when entries are added,
                    # removed, or renamed — editing an existing archive's
                    # contents in place (e.g. deleting one page from inside a
                    # .cbz) leaves the containing folder's mtime untouched,
                    # only the archive file's own mtime changes. Relying on
                    # the folder check alone meant that kind of edit was
                    # never picked up by ANY later scan. Also check each
                    # archive's own mtime against what's stored per-chapter.
                    any_archive_changed = False
                    if folder_unchanged:
                        existing_dims_peek = _safe_load_manga_dims(library_id, manga_name)
                        any_archive_changed = any(
                            existing_dims_peek.get("chapters", {}).get(
                                make_id(manga_name + ":" + os.path.splitext(af)[0]), {}
                            ).get("mtime") != os.path.getmtime(ap)
                            for af, ap, _ in case3_files
                        )

                    if folder_unchanged and not any_archive_changed:
                        print(f"[ScanLib] Skipping unchanged case3: {manga_name}")
                        if existing.get("path") and existing["path"] != manga_path:
                            relocate_dims_paths(library_id, manga_name, existing["path"], manga_path)
                        mangas[manga_path] = {**existing, "path": manga_path}
                    else:
                        print(f"[ScanLib] Scanning case3: {manga_name}")
                        # Process loose cover images in the folder
                        default_cover, new_cover_mtimes = process_manga_covers(
                            manga_path, library_id, manga_name, stored_cover_mtimes
                        )
                        mangas[manga_path] = {
                            "id":           manga_id,
                            "name":         manga_name,
                            "path":         manga_path,
                            "cover":        default_cover,
                            "folder_mtime": current_folder_mtime,
                            "cover_mtimes": new_cover_mtimes,
                            "last_updated": datetime.now().isoformat(),
                            "manga_type":   "case3",
                        }

                        dims = _safe_load_manga_dims(library_id, manga_name)
                        for arc_file, arc_path, kind in case3_files:
                            chapter_name = os.path.splitext(arc_file)[0]
                            chapter_id   = make_id(manga_name + ":" + chapter_name)
                            arc_mtime    = os.path.getmtime(arc_path)
                            existing_ch  = dims["chapters"].get(chapter_id, {})

                            if existing_ch.get("mtime") == arc_mtime:
                                print(f"[ScanLib] Chapter unchanged (case3): {chapter_name}")
                                continue

                            print(f"[ScanLib] Scanning case3 chapter: {arc_file}")
                            entry = _scan_file_chapter(chapter_name, arc_path, kind, arc_mtime)
                            if entry:
                                dims["chapters"][chapter_id] = entry
                        save_manga_dims(library_id, manga_name, dims)

            # ── CASE 2 ──
            if case2_files:
                manga_path = dirpath
                manga_name = os.path.basename(manga_path)
                if manga_path in mangas:
                    pass  # Already registered
                else:
                    manga_id             = make_id(manga_name)
                    existing             = existing_by_id.get(manga_id, {})
                    stored_folder_mtime  = existing.get("folder_mtime")
                    current_folder_mtime = os.path.getmtime(manga_path)
                    stored_cover_mtimes  = existing.get("cover_mtimes", {})
                    # Separate from cover_mtimes -- see the comment on
                    # stored_unit_cover_mtimes in _register_loose_manga
                    # above for why per-volume composed cover names can
                    # never share that dict with process_manga_covers'
                    # top-level-file orphan-cleanup.
                    stored_unit_cover_mtimes = existing.get("unit_cover_mtimes", {})

                    folder_unchanged = stored_folder_mtime is not None and current_folder_mtime == stored_folder_mtime
                    # See the matching comment in the case3 branch above: a
                    # folder's own mtime doesn't move when an existing
                    # volume's contents are edited in place, only that
                    # file's own mtime does — so also check each volume file
                    # against what's stored, or that edit would never be
                    # noticed.
                    any_volume_changed = False
                    if folder_unchanged:
                        existing_dims_peek = _safe_load_manga_dims(library_id, manga_name)
                        any_volume_changed = any(
                            existing_dims_peek.get("volumes", {}).get(
                                make_id(manga_name + ":vol:" + os.path.splitext(vf)[0]), {}
                            ).get("mtime") != os.path.getmtime(vp)
                            for vf, vp, _ in case2_files
                        )

                    if folder_unchanged and not any_volume_changed:
                        print(f"[ScanLib] Skipping unchanged case2: {manga_name}")
                        if existing.get("path") and existing["path"] != manga_path:
                            relocate_dims_paths(library_id, manga_name, existing["path"], manga_path)
                        mangas[manga_path] = {**existing, "path": manga_path}
                    else:
                        print(f"[ScanLib] Scanning case2: {manga_name}")
                        # Process loose cover images in the manga folder
                        default_cover, new_cover_mtimes = process_manga_covers(
                            manga_path, library_id, manga_name, stored_cover_mtimes
                        )
                        new_unit_cover_mtimes = dict(stored_unit_cover_mtimes)
                        mangas[manga_path] = {
                            "id":           manga_id,
                            "name":         manga_name,
                            "path":         manga_path,
                            "cover":        default_cover,
                            "folder_mtime": current_folder_mtime,
                            "cover_mtimes": new_cover_mtimes,
                            "unit_cover_mtimes": new_unit_cover_mtimes,
                            "last_updated": datetime.now().isoformat(),
                            "manga_type":   "case2",
                        }

                        dims = _safe_load_manga_dims(library_id, manga_name)
                        if "volumes" not in dims:
                            dims["volumes"] = {}

                        for vol_file, vol_path, vol_type in case2_files:
                            vol_name  = os.path.splitext(vol_file)[0]
                            vol_id    = make_id(manga_name + ":vol:" + vol_name)
                            vol_mtime = os.path.getmtime(vol_path)
                            existing_vol = dims["volumes"].get(vol_id, {})

                            if existing_vol.get("mtime") == vol_mtime:
                                print(f"[ScanLib] Volume unchanged (case2): {vol_name}")
                                continue

                            print(f"[ScanLib] Scanning case2 volume: {vol_name}")
                            dims["volumes"][vol_id], cover_fname = _scan_file_volume(
                                library_id, manga_name, vol_name, vol_path, vol_type,
                                vol_mtime, new_unit_cover_mtimes)
                            if default_cover is None and cover_fname is not None:
                                default_cover = cover_fname
                                mangas[manga_path]["cover"] = default_cover

                        # If no cover was set from newly-scanned volumes, fall back to
                        # the cover_image already stored in dims for any existing volume.
                        if default_cover is None:
                            sorted_vids = sorted(
                                dims.get("volumes", {}).keys(),
                                key=lambda vid: natural_sort_key(dims["volumes"][vid].get("name", vid))
                            )
                            for vid in sorted_vids:
                                fallback = dims["volumes"][vid].get("cover_image")
                                if fallback:
                                    default_cover = fallback
                                    mangas[manga_path]["cover"] = default_cover
                                    break

                        # Update cover_mtimes on the manga record
                        mangas[manga_path]["cover_mtimes"] = new_cover_mtimes
                        save_manga_dims(library_id, manga_name, dims)

                    
    # ── Deleted manga cleanup ──
    found_ids = {m["id"] for m in mangas.values()}
    covers_dir = get_covers_dir()
    for manga_id, existing_manga in existing_by_id.items():
        if manga_id not in found_ids and _under_roots(existing_manga.get("path", "")):
            print(f"[ScanLib] Manga deleted: {existing_manga['name']}")
            if covers_dir:
                manga_covers_dir = os.path.join(covers_dir, str(library_id), existing_manga["name"])
                if os.path.exists(manga_covers_dir):
                    try:
                        shutil.rmtree(manga_covers_dir)
                        print(f"[ScanLib] Deleted covers folder: {manga_covers_dir}")
                    except Exception as e:
                        print(f"[ScanLib] Failed to delete covers folder: {e}")

    # ── SERIES STATUS: linked manga whose chapter/volume count changed get
    # their status read again; a finished one gets END on its last item ──
    for manga in mangas.values():
        dims = _safe_load_manga_dims(library_id, manga.get("name", ""))
        if not dims.get("series_link"):
            continue
        try:
            _, units = _series_units(dims)
            if (dims.get("series_status") or {}).get("units") != len(units):
                info = asyncio.run(metadata_fetch.fetch_series_status(dims["series_link"]))
                if info:
                    _store_series_status(dims, info)
                    save_manga_dims(library_id, manga["name"], dims)
            _apply_series_end(library_id, manga, dims)
        except Exception as e:
            print(f"[SeriesStatus] {manga.get('name')}: {e}")

    # ── COMPLETE flag: check if last chapter/volume name ends with word "END" ──
    comicinfo_changed = False
    for manga in mangas.values():
        manga_name = manga.get("name", "")
        dims = _safe_load_manga_dims(library_id, manga_name)
        manga["is_complete"] = _is_complete(dims, manga_name)

        # ── ComicInfo.xml: fill in description/genres/tags left empty by
        # everything else (manual edit, a prior fetch, or a prior run of
        # this same pass) — never overwrites a value that's already set.
        # A ComicInfo.xml in the manga's own folder whose date matches
        # comicinfo_mtime (read before, or written by "Save metadata to
        # ComicInfo.xml") isn't read again.
        root_ci = comicinfo.find_in_folder(manga.get("path", "")) if os.path.isdir(manga.get("path", "")) else None
        root_ci_mtime = None
        if root_ci:
            try:
                root_ci_mtime = os.path.getmtime(root_ci)
            except OSError:
                root_ci = None
        if root_ci and dims.get("comicinfo_mtime") == root_ci_mtime:
            pass
        elif not dims.get("description") or not dims.get("genres") or not dims.get("tags"):
            found = find_comicinfo_for_manga(manga.get("path", ""), dims)
            dims_changed = False
            if root_ci:
                dims["comicinfo_mtime"] = root_ci_mtime
                dims_changed = True
            if found:
                if not dims.get("description") and found["description"]:
                    dims["description"] = found["description"]
                    dims_changed = True
                if not dims.get("genres") and found["genres"]:
                    dims["genres"] = found["genres"]
                    dims_changed = True
                    comicinfo_changed = True
                if not dims.get("tags") and found["tags"]:
                    dims["tags"] = found["tags"]
                    dims_changed = True
                    comicinfo_changed = True
            if dims_changed:
                save_manga_dims(library_id, manga_name, dims)

    result = list(mangas.values())
    if roots is not None:
        # Every manga outside the rescanned folders stays exactly as it was.
        result += [m for m in existing_mangas
                   if m.get("id") not in found_ids and not _under_roots(m.get("path", ""))]
    result.sort(key=lambda m: natural_sort_key(m["name"]))
    print(f"[ScanLib] Total mangas found: {len(result)}")
    if pending_extractions:
        print(f"[ScanLib] {len(pending_extractions)} file(s) queued for auto-extraction.")
    return result, comicinfo_changed, pending_extractions

# ── AUTO-RESCAN WAITS FOR COPYING TO FINISH (2026-10-06) ──
# An automatic scan that ran while files were still being copied in once
# corrupted a file (a half-copied chapter looks deleted, or gets extracted /
# renamed mid-copy). Before each library's automatic scan, look for signs of
# an ongoing copy and wait until the library has been quiet for a while.
# A copy keeps the source's modification time on the finished file (Windows
# does), so the signs are: a folder whose entries changed recently (adding a
# file always updates its folder), and, inside folders changed in the last
# hour, a file whose content or metadata changed recently (st_ctime on Linux
# is set when the file is created, even when its mtime is copied over).
# Applies to every scan in the queue (manual Reload included, user's request)
# except Kinsho's own follow-up scan after auto-extraction; see _scan_worker.
AUTOSCAN_QUIET_SECONDS  = 3 * 60
AUTOSCAN_RECHECK_SECONDS = 60
AUTOSCAN_MAX_WAIT_SECONDS = 6 * 60 * 60

def _library_recently_written(lib: dict, roots=None) -> str | None:
    """The first path found changed in the last AUTOSCAN_QUIET_SECONDS, or None.
    roots: look only inside these folders (a folder scan), not the whole library."""
    now = time.time()
    for root_path in (roots if roots is not None else lib.get("paths", [])):
        if not root_path or not os.path.isdir(root_path):
            continue
        for dirpath, _dirnames, filenames in os.walk(root_path):
            try:
                st = os.stat(dirpath)
            except OSError:
                continue
            dir_changed = max(st.st_mtime, st.st_ctime)
            if now - dir_changed < AUTOSCAN_QUIET_SECONDS:
                return dirpath
            if now - dir_changed < 60 * 60:
                for f in filenames:
                    try:
                        fst = os.stat(os.path.join(dirpath, f))
                    except OSError:
                        continue
                    if now - max(fst.st_mtime, fst.st_ctime) < AUTOSCAN_QUIET_SECONDS:
                        return os.path.join(dirpath, f)
    return None

def _auto_rescan_on(data) -> bool:
    """The 12-hour automatic rescan. A saved choice always wins; with no saved choice it is OFF while folder watching works
    (watching already catches every change, 2026-12-13) and ON where watching is not available (e.g. Windows) or switched off,
    so a library never depends on clicking Reload."""
    if "auto_rescan_enabled" in data:
        return bool(data["auto_rescan_enabled"])
    return not _library_watcher.status.startswith("watching")


async def periodic_library_rescan():
    INTERVAL_SECONDS = 12 * 60 * 60
    while True:
        now = time.time()
        next_boundary = (int(now) // INTERVAL_SECONDS + 1) * INTERVAL_SECONDS
        await asyncio.sleep(next_boundary - now)
        try:
            data = load_app_data()
            if not _auto_rescan_on(data):
                print("[AutoScan] Auto-rescan is off -- skipping this cycle.")
                continue
            libraries = data.get("libraries", [])
            for lib in libraries:
                # Re-read the flag before every library, not just once per
                # cycle -- so disabling it while a batch is partway through
                # still lets whichever library is CURRENTLY scanning finish
                # (run_scan is never interrupted once started), it just
                # stops the remaining not-yet-started libraries in this
                # same batch from beginning.
                if not _auto_rescan_on(load_app_data()):
                    print("[AutoScan] Auto-rescan disabled mid-cycle -- letting any already-running scan finish, starting no more this cycle.")
                    break
                lib_id = lib.get("id")
                # Also skip a library with a background auto-extraction pass
                # still running from an earlier scan -- that pass triggers
                # its own follow-up rescan once it finishes, so starting
                # another one here on top of it would just race the same
                # files being converted/deleted mid-walk.
                if lib_id is not None and lib_id not in _extraction_running:
                    print(f"[AutoScan] Re-scanning library {lib_id}...")
                    # Enqueues onto the SAME shared scan queue a manual Reload
                    # click or Save Libraries uses (see enqueue_library_scan)
                    # -- routing through it here too, not a direct call, is
                    # what guarantees this periodic pass can never overlap
                    # with a manually-triggered scan for some other library
                    # happening at the same moment. Waiting for it to clear
                    # from _scan_queued_ids keeps this loop's own existing
                    # one-library-at-a-time-with-the-flag-rechecked-between-
                    # each behavior, whether this pass's own enqueue actually
                    # started it or it was already queued/running from
                    # somewhere else.
                    enqueue_library_scan(lib_id)
                    while lib_id in _scan_queued_ids:
                        await asyncio.sleep(0.5)
        except Exception as e:
            print(f"[AutoScan] Error during periodic rescan: {e}")

def _integrity_due_items() -> list:
    """
    Every chapter/volume across every library that's due for a check (never
    checked, or checked longer than INTEGRITY_RECHECK_SECONDS ago), oldest
    first. Each entry: (library_id, manga_id, manga_name, item).
    """
    data = load_app_data()
    due = []
    for lib in data.get("libraries", []):
        library_id = lib.get("id")
        if library_id is None:
            continue
        manga_data = data.get("manga_data", {}).get(str(library_id), {})
        for manga in manga_data.get("mangas", []):
            manga_name = manga.get("name", "")
            dims = load_manga_dims(library_id, manga_name)
            for item in checkable_items_for_manga(dims):
                bucket = dims.get("volumes") if item["item_type"] == "volume" else dims.get("chapters")
                checked_at_str = (bucket or {}).get(item["item_id"], {}).get("integrity_checked_at")
                sort_key = ""  # never checked — sorts first (empty string < any ISO timestamp)
                if checked_at_str:
                    try:
                        age = (datetime.now() - datetime.fromisoformat(checked_at_str)).total_seconds()
                        if age < INTEGRITY_RECHECK_SECONDS:
                            continue
                    except Exception:
                        pass
                    sort_key = checked_at_str
                due.append((sort_key, library_id, manga.get("id"), manga_name, item))
    due.sort(key=lambda t: t[0])
    return [(lib_id, manga_id, manga_name, item) for (_, lib_id, manga_id, manga_name, item) in due]

async def run_integrity_check_loop():
    """
    Idle-gated background pass — only ever runs when is_idle() (no session/
    token-authenticated request recently) AND it's been at least
    INTEGRITY_LOOP_MIN_INTERVAL_SECONDS since the last time a pass actually
    started (persisted as last_check_run_at in integrity_issues.json, so a
    container restart doesn't reset the clock and immediately re-trigger).
    Still wakes every WAKE_INTERVAL_SECONDS just to check the gate — cheap,
    just a timestamp comparison — not to run a check every time.

    Once triggered, behaves exactly as before: bails out of the current batch
    the moment activity resumes, resuming at the same point (oldest-checked-
    first) on the NEXT scheduled pass rather than needing any separate pause/
    resume bookkeeping.
    """
    WAKE_INTERVAL_SECONDS = 10 * 60
    MAX_PER_WAKE = 500
    while True:
        await asyncio.sleep(WAKE_INTERVAL_SECONDS)
        try:
            if not is_idle():
                continue

            issues_data = await asyncio.to_thread(load_integrity_issues)
            last_run_str = issues_data.get("last_check_run_at")
            if last_run_str:
                try:
                    elapsed = (datetime.now() - datetime.fromisoformat(last_run_str)).total_seconds()
                    if elapsed < INTEGRITY_LOOP_MIN_INTERVAL_SECONDS:
                        continue
                except Exception:
                    pass  # unparseable timestamp -- treat as never run, proceed

            # Record the attempt now, before doing any work — this is a rate
            # limit on how often a pass STARTS, not on whether it found
            # anything to do, so it can't be defeated by a burst of newly-
            # due items (e.g. right after a fresh library scan) re-triggering
            # on every subsequent idle wake for the rest of the day.
            def _stamp_last_run():
                with _integrity_issues_lock:
                    fresh = load_integrity_issues()
                    fresh["last_check_run_at"] = datetime.now().isoformat()
                    save_integrity_issues(fresh)
            await asyncio.to_thread(_stamp_last_run)

            due = await asyncio.to_thread(_integrity_due_items)
            if not due:
                continue
            print(f"[Integrity] {len(due)} item(s) due for a check, starting today's pass...")
            checked = 0
            for library_id, manga_id, manga_name, item in due:
                if not is_idle():
                    print("[Integrity] Activity resumed, pausing until the next scheduled pass.")
                    break
                dims = await asyncio.to_thread(load_manga_dims, library_id, manga_name)
                await asyncio.to_thread(run_integrity_check_for_item, library_id, manga_id, manga_name, dims, item)
                checked += 1
                if checked >= MAX_PER_WAKE:
                    break
            print(f"[Integrity] Checked {checked} item(s) this pass.")
        except Exception as e:
            print(f"[Integrity] Error during integrity check loop: {e}")

@app.get("/api/admin/integrity/issues")
def get_integrity_issues_endpoint(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    issues = load_integrity_issues()["issues"]
    return JSONResponse({"issues": issues, "count": len(issues)})

@app.get("/api/admin/integrity/missing")
def get_missing_issues_endpoint(request: Request):
    """Missing whole chapters / volumes found by the last scan of each manga (see update_gap_issues)."""
    err = auth.require_admin(request)
    if err:
        return err
    out = []
    for lib_id, mangas in load_gap_issues().items():
        for manga_id, e in mangas.items():
            for kind, key in (("chapter", "chapters"), ("volume", "volumes")):
                if e.get(key):
                    out.append({"id": f"{lib_id}:{manga_id}:{kind}", "library_id": int(lib_id), "manga_id": manga_id, "manga_name": e["name"],
                                "kind": kind, "count": len(e[key]), "missing": _ranges_text(e[key])})
    return JSONResponse({"issues": out, "count": len(out)})

@app.post("/api/admin/integrity/recheck")
async def recheck_integrity_issues_endpoint(request: Request):
    """Re-runs the check for whichever chapters/volumes the given issue_ids point
    at (or every currently-open issue if omitted), against their CURRENT path —
    not the old filename — so a replaced chapter/volume is checked fresh."""
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    issue_ids = set(body.get("issue_ids") or [])
    issues_data = load_integrity_issues()
    targets = issues_data["issues"] if not issue_ids else [i for i in issues_data["issues"] if i["id"] in issue_ids]

    data = load_app_data()
    seen = set()
    checked = 0
    for issue in targets:
        key = (issue["library_id"], issue["manga_id"], issue["item_type"], issue["item_id"])
        if key in seen:
            continue
        seen.add(key)
        try:
            manga_data = data.get("manga_data", {}).get(str(issue["library_id"]), {})
            manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == issue["manga_id"]), None)
            if not manga:
                _clear_and_save_issue(issue["library_id"], issue["manga_id"], issue["item_type"], issue["item_id"])
                continue
            dims = load_manga_dims(issue["library_id"], manga["name"])
            current_item = next(
                (it for it in checkable_items_for_manga(dims)
                 if it["item_type"] == issue["item_type"] and it["item_id"] == issue["item_id"]),
                None,
            )
            if not current_item:
                # Chapter/volume no longer exists — nothing left to check, clear the finding.
                _clear_and_save_issue(issue["library_id"], issue["manga_id"], issue["item_type"], issue["item_id"])
                continue
            await asyncio.to_thread(
                run_integrity_check_for_item, issue["library_id"], issue["manga_id"], manga["name"], dims, current_item
            )
            checked += 1
        except Exception as e:
            # One item failing (e.g. a flaky network drive mid-batch) must not abort
            # the whole batch — every other item still gets checked, same as if each
            # had been rechecked individually one at a time.
            print(f"[Integrity] Recheck failed for {issue.get('manga_name')} / {issue.get('item_name')}: {e}")
            continue

    updated = load_integrity_issues()["issues"]
    return JSONResponse({"ok": True, "checked": checked, "issues": updated, "count": len(updated)})

@app.post("/api/admin/integrity/dismiss")
async def dismiss_integrity_issue_endpoint(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    issue_id = body.get("issue_id")
    with _integrity_issues_lock:
        issues_data = load_integrity_issues()
        issues_data["issues"] = [i for i in issues_data["issues"] if i["id"] != issue_id]
        save_integrity_issues(issues_data)
    return JSONResponse({"ok": True, "count": len(issues_data["issues"])})

@app.post("/api/admin/integrity/dismiss-all")
async def dismiss_all_integrity_issues_endpoint(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    with _integrity_issues_lock:
        issues_data = load_integrity_issues()
        issues_data["issues"] = []
        save_integrity_issues(issues_data)
    return JSONResponse({"ok": True, "count": 0})

def _startup_migrate_retired_visual_themes():
    """Called once at app startup (see lifespan). The 'default' (original
    CSS) and 'sharp' visual themes were retired 2026-09-xx, and 'abyss' was
    renamed to take over the 'default' slot as the app's one remaining
    built-in look (see get_theme_css). Any user whose active_visual_theme
    still says 'sharp' or 'abyss' needs it rewritten to 'default' -- left
    alone, their next page load would set data-theme to a value neither
    theme-default.css nor anything else defines any rule for, silently
    rendering completely unstyled (no error, nothing to notice it by)
    instead of the intended look. Idempotent -- a user already on 'default'
    or 'custom' is untouched, so this is safe to run on every startup."""
    try:
        users = auth._load_users().get("users", [])
    except Exception as e:
        print(f"[StartupCheck] could not list users for visual-theme migration: {e}")
        return
    migrated = 0
    for user in users:
        username = user.get("username")
        if not username:
            continue
        try:
            user_data = auth.load_user_data(username)
            if user_data.get("active_visual_theme") in ("sharp", "abyss"):
                user_data["active_visual_theme"] = "default"
                auth.save_user_data(username, user_data)
                migrated += 1
        except Exception as e:
            print(f"[StartupCheck] visual-theme migration failed for '{username}': {e}")
    if migrated:
        print(f"[StartupCheck] migrated {migrated} user(s) off the retired sharp/abyss visual themes.")


def _startup_migrate_unit_cover_mtimes():
    """Called once at app startup (see lifespan). cover_mtimes used to be
    shared between two unrelated things: process_manga_covers' own
    bookkeeping of top-level loose cover FILES sitting directly in a
    manga's folder (its orphan-cleanup deletes any key it doesn't
    recognize as one of those), and per-volume/chapter composed cover
    names ("{volume_name}_{page_filename}") merged in by the per-unit
    cover-processing loops -- a composed name can never match a real
    top-level file, so it would get deleted as "orphaned" the next time
    that specific volume/chapter was skipped as unchanged while siblings
    were reprocessed (see CLAUDE.md, 2026-09-05, and the code fix
    separating these into cover_mtimes vs. the new unit_cover_mtimes).

    That code fix only stops the pollution from happening going forward --
    a manga already scanned under the old code has cover_mtimes entries
    that are ALREADY misclassified and will keep getting wrongly deleted
    on every future rescan otherwise. This migrates them: any cover_mtimes
    key that matches a current chapter/volume's own cover_image in that
    manga's dims.json is unambiguously a unit cover (cross-referencing the
    real dims data, not guessing from the key's shape), so it's moved into
    unit_cover_mtimes instead, where process_manga_covers will never look
    at it again. Idempotent -- a manga with nothing left to move is
    untouched, so this is safe to run on every startup."""
    try:
        data = load_app_data()
    except Exception as e:
        print(f"[StartupCheck] could not load app data for unit-cover-mtimes migration: {e}")
        return
    migrated = 0
    for lib_id_str, manga_bucket in data.get("manga_data", {}).items():
        for manga in manga_bucket.get("mangas", []):
            cover_mtimes = manga.get("cover_mtimes")
            if not cover_mtimes:
                continue
            try:
                dims = load_manga_dims(int(lib_id_str), manga["name"])
            except Exception:
                continue
            unit_cover_images = {
                item.get("cover_image")
                for item in {**dims.get("chapters", {}), **dims.get("volumes", {})}.values()
                if item.get("cover_image")
            }
            to_move = {k: v for k, v in cover_mtimes.items() if k in unit_cover_images}
            if not to_move:
                continue
            for k in to_move:
                del cover_mtimes[k]
            manga.setdefault("unit_cover_mtimes", {}).update(to_move)
            migrated += 1
            print(f"[StartupCheck] moved {len(to_move)} unit cover(s) out of cover_mtimes for '{manga['name']}' (library {lib_id_str})")
    if migrated:
        save_app_data(data)
        print(f"[StartupCheck] unit-cover-mtimes migration touched {migrated} manga total.")


def _startup_cleanup_oneshot_covers():
    """Called once at app startup (see lifespan). Fixes existing oneshot
    manga whose covers folder accumulated one cover per PAGE instead of just
    the first page. Root cause (fixed going forward 2026-09-20):
    _register_oneshot_manga called process_manga_covers on the oneshot's own
    content folder, where every page sits directly with no chapter/volume
    subfolder to separate them from a real loose cover file -- confirmed
    live, a 459-page oneshot had accumulated 459 cover files, which is what
    made its cover picker (and, worse, any oneshot like it) take forever to
    open. A plain rescan alone won't reprocess an already-scanned oneshot
    under the fixed code, since the oneshot's own folder_mtime hasn't
    changed -- nothing on disk changed, only how many of its pages get
    treated as cover candidates -- so this migration forces it once,
    regardless of mtime. Idempotent -- a oneshot with only one cover
    candidate already is left untouched, safe to run on every startup."""
    try:
        data = load_app_data()
    except Exception as e:
        print(f"[StartupCheck] could not load app data for oneshot-cover cleanup: {e}")
        return
    cleaned = 0
    for lib_id_str, manga_bucket in data.get("manga_data", {}).items():
        try:
            library_id = int(lib_id_str)
        except ValueError:
            continue
        for manga in manga_bucket.get("mangas", []):
            if manga.get("manga_type") != "oneshot":
                continue
            cover_mtimes = manga.get("cover_mtimes") or {}
            if len(cover_mtimes) <= 1:
                continue
            manga_path = manga.get("path")
            if not manga_path or not os.path.isdir(manga_path):
                continue
            try:
                files = sorted(
                    [f for f in os.listdir(manga_path)
                     if os.path.isfile(os.path.join(manga_path, f))
                     and os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                    key=natural_sort_key
                )
            except Exception as e:
                print(f"[StartupCheck] cannot list {manga_path}: {e}")
                continue
            if not files:
                continue
            before = len(cover_mtimes)
            default_cover, new_cover_mtimes = process_manga_covers(
                manga_path, library_id, manga["name"], cover_mtimes, only_files=[files[0]]
            )
            manga["cover_mtimes"] = new_cover_mtimes
            if default_cover:
                manga["cover"] = default_cover
            cleaned += 1
            print(f"[StartupCheck] trimmed oneshot '{manga['name']}' (library {lib_id_str}) "
                  f"from {before} cover candidate(s) down to 1")
    if cleaned:
        save_app_data(data)
        print(f"[StartupCheck] oneshot-cover cleanup touched {cleaned} manga total.")


def _startup_convert_covers_to_jpeg():
    """Called once at app startup (see lifespan). Re-encodes every cover
    thumbnail -- top-level candidates AND per-chapter/volume unit covers --
    still sitting on disk in its original, non-JPEG format. Covers generated
    before 2026-09-20 preserved the source's own format (a fetched PNG
    stayed PNG), and PIL's PNG encoder ignores quality= entirely (a
    JPEG-only parameter), so those thumbnails came out 6-13x larger than an
    equivalent JPEG at the same pixel size for no visual benefit -- confirmed
    live as the direct cause of the cover picker feeling slow to open even
    for a manga with only two candidate covers. Going forward this is
    handled at generation time (process_manga_covers/process_cover_from_bytes
    always emit .jpg now); this migration is only for what was already
    written under the old scheme, since nothing else would ever naturally
    re-touch an already-generated, already-unchanged cover (a plain rescan
    only reprocesses a loose cover if its SOURCE file's own mtime changed; a
    metadata re-fetch is a manual per-manga action, not something a rescan
    triggers).

    Walks the covers directories directly (ground truth) rather than
    cover_mtimes: a metadata-fetched cover is deliberately never recorded
    there at all (its apply-metadata caller passes stored_mtimes={} and
    discards process_cover_from_bytes' returned dict on purpose, forcing
    every future re-fetch to always fully reprocess rather than being
    skipped as "unchanged" against a meaningless constant source_mtime=0.0
    -- there's no real mtime for an HTTP download) -- so a cover_mtimes-only
    scan would silently miss every already-fetched PNG, confirmed live on
    the first version of this migration.

    A unit cover's filename is ALSO referenced by that exact chapter/volume's
    own cover_image field in dims.json (used to render chapter-list
    thumbnails elsewhere) -- converting the file without updating every
    reference to it would swap one bug (a bloated PNG) for another (a broken
    thumbnail), so for any manga where at least one unit cover gets
    converted, this loads that manga's dims.json once, updates every
    chapter/volume cover_image that pointed at an old filename, and saves
    once (batched per manga, not per file). Updates manga["cover"] and any
    matching cover_mtimes/unit_cover_mtimes key the same way. Idempotent --
    nothing left to convert is a no-op."""
    covers_root = get_covers_dir()
    if not covers_root or not os.path.isdir(covers_root):
        return
    try:
        data = load_app_data()
    except Exception as e:
        print(f"[StartupCheck] could not load app data for cover JPEG conversion: {e}")
        return

    manga_index = {}
    for lib_id_str, manga_bucket in data.get("manga_data", {}).items():
        for manga in manga_bucket.get("mangas", []):
            manga_index[(lib_id_str, manga.get("name"))] = manga

    converted_files = 0
    touched_manga = set()
    dims_touched_manga = 0
    data_dirty = False

    try:
        lib_dirs = os.listdir(covers_root)
    except Exception as e:
        print(f"[StartupCheck] cannot list covers root: {e}")
        return

    for lib_id_str in lib_dirs:
        lib_dir = os.path.join(covers_root, lib_id_str)
        if not os.path.isdir(lib_dir):
            continue
        try:
            manga_dirs = os.listdir(lib_dir)
        except Exception:
            continue
        for manga_name in manga_dirs:
            manga_dir = os.path.join(lib_dir, manga_name)
            if not os.path.isdir(manga_dir):
                continue
            manga = manga_index.get((lib_id_str, manga_name))
            unit_covers = (manga or {}).get("unit_cover_mtimes") or {}
            try:
                entries = os.listdir(manga_dir)
            except Exception:
                continue

            renames = {}  # old_name -> new_name, this manga only
            for entry in entries:
                stem, ext = os.path.splitext(entry)
                if not stem.endswith('+') or ext.lower() in ('.jpg', '.jpeg'):
                    continue
                base_stem = stem[:-1]
                old_name = base_stem + ext
                old_small = os.path.join(manga_dir, old_name)
                old_large = os.path.join(manga_dir, entry)
                new_small = os.path.join(manga_dir, base_stem + '.jpg')
                new_large = os.path.join(manga_dir, base_stem + '+.jpg')
                ok = True
                for src, dst in ((old_small, new_small), (old_large, new_large)):
                    if not os.path.isfile(src):
                        ok = False
                        continue
                    try:
                        img = Image.open(src)
                        if img.mode != 'RGB':
                            img = img.convert('RGB')
                        img.save(dst, format='JPEG', optimize=True, quality=85)
                        os.remove(src)
                    except Exception as e:
                        print(f"[StartupCheck] failed converting {src}: {e}")
                        ok = False
                if not ok:
                    continue
                converted_files += 1
                touched_manga.add((lib_id_str, manga_name))
                renames[old_name] = base_stem + '.jpg'

            if not renames:
                continue

            if manga is not None:
                for old_name, new_name in renames.items():
                    if manga.get("cover") == old_name:
                        manga["cover"] = new_name
                        data_dirty = True
                    cover_mtimes = manga.get("cover_mtimes")
                    if cover_mtimes and old_name in cover_mtimes:
                        cover_mtimes[new_name] = cover_mtimes.pop(old_name)
                        data_dirty = True
                    if old_name in unit_covers:
                        unit_covers[new_name] = unit_covers.pop(old_name)
                        data_dirty = True

            # unit_covers was already mutated above (old_name popped, new_name
            # set in its place for anything that was a unit cover), so
            # membership is checked against the NEW name here.
            unit_renames = {old: new for old, new in renames.items() if new in unit_covers}
            if unit_renames:
                try:
                    library_id = int(lib_id_str)
                    dims = load_manga_dims(library_id, manga_name)
                    dims_dirty = False
                    for bucket_name in ("chapters", "volumes"):
                        for item in dims.get(bucket_name, {}).values():
                            old_cover = item.get("cover_image")
                            if old_cover in unit_renames:
                                item["cover_image"] = unit_renames[old_cover]
                                dims_dirty = True
                    if dims_dirty:
                        save_manga_dims(library_id, manga_name, dims)
                        dims_touched_manga += 1
                except Exception as e:
                    print(f"[StartupCheck] failed updating dims.json cover_image for "
                          f"'{manga_name}' (library {lib_id_str}): {e}")

    if data_dirty:
        save_app_data(data)
    converted_manga = len(touched_manga)
    if converted_files:
        print(f"[StartupCheck] converted {converted_files} legacy cover file(s) to JPEG "
              f"across {converted_manga} manga ({dims_touched_manga} dims.json updated).")


def _startup_fix_stale_user_cover_selections():
    """Called once at app startup (see lifespan), after the two cover
    migrations above. A per-user selected-cover override
    (user_data["covers"][lib_id][manga_id], set via the cover picker) is
    stored as a bare filename with no link back to cover_mtimes, so the
    oneshot-cleanup and JPEG-conversion migrations above -- which rename or
    delete cover files on disk -- have no way to know which users had one of
    those exact files selected as their preference. Confirmed live: an
    account that had picked a since-converted fetched cover pointed at a
    filename that no longer existed, 404ing that manga's poster for them
    specifically until they happened to reopen the picker and reselect.

    Rather than try to precisely track every rename (fragile, and wouldn't
    cover every future cause of the same class of staleness -- a manually
    deleted cover file has the identical failure mode), this just drops any
    per-user selection whose file no longer exists. Every cover lookup
    already falls back to the manga's own current default cover
    (manga["cover"]) when no override is set (see get_manga_covers's
    `selected or manga.get("cover")`), which is the correct behavior for a
    picked cover that's gone missing for any reason. Idempotent -- nothing
    stale is a no-op."""
    try:
        users_data = auth._load_users()
    except Exception as e:
        print(f"[StartupCheck] could not load users for stale-cover-selection cleanup: {e}")
        return
    try:
        app_data = load_app_data()
    except Exception as e:
        print(f"[StartupCheck] could not load app data for stale-cover-selection cleanup: {e}")
        return
    covers_root = get_covers_dir()
    if not covers_root:
        return

    manga_name_by_id = {}
    for lib_id_str, bucket in app_data.get("manga_data", {}).items():
        for manga in bucket.get("mangas", []):
            manga_name_by_id[(lib_id_str, manga.get("id"))] = manga.get("name")

    fixed_users = 0
    fixed_entries = 0
    for user in users_data.get("users", []):
        username = user.get("username")
        if not username:
            continue
        try:
            user_data = auth.load_user_data(username)
        except Exception as e:
            print(f"[StartupCheck] could not load user data for '{username}': {e}")
            continue
        covers_pref = user_data.get("covers")
        if not covers_pref:
            continue
        dirty = False
        for lib_id_str in list(covers_pref.keys()):
            lib_covers = covers_pref[lib_id_str]
            if not isinstance(lib_covers, dict):
                continue
            for manga_id in list(lib_covers.keys()):
                filename = lib_covers[manga_id]
                manga_name = manga_name_by_id.get((lib_id_str, manga_id))
                if not manga_name:
                    continue
                file_path = os.path.join(covers_root, lib_id_str, manga_name, filename)
                if not os.path.isfile(file_path):
                    del lib_covers[manga_id]
                    dirty = True
                    fixed_entries += 1
        if dirty:
            auth.save_user_data(username, user_data)
            fixed_users += 1
    if fixed_entries:
        print(f"[StartupCheck] cleared {fixed_entries} stale per-user cover selection(s) "
              f"across {fixed_users} user(s).")


def _startup_purge_duplicate_page_issues():
    """Called once at app startup (see lifespan). Duplicate/near-duplicate
    page detection (perceptual hash + SSIM) was removed from integrity.py on
    2026-09-18 -- false positives were common enough to make the feature more
    trouble than it was worth, and it was the most CPU-expensive part of every
    check by a wide margin. Corruption detection (the "type": "corrupt"
    issues) is unaffected and stays.

    New "duplicate_pages" issues can never be created going forward, but
    stale ones from before this change would otherwise sit in the admin
    Issues list indefinitely -- a Recheck naturally clears one (the new
    check only ever reports corruption), but that's not guaranteed to happen
    again for months on the normal ~3-month recheck cycle. Purging them here
    means the list reflects the current feature set immediately, not
    whenever each stale entry's item next happens to get rechecked."""
    try:
        issues_data = load_integrity_issues()
    except Exception as e:
        print(f"[StartupCheck] could not load integrity issues for duplicate-page purge: {e}")
        return
    before = len(issues_data["issues"])
    issues_data["issues"] = [i for i in issues_data["issues"] if i.get("type") != "duplicate_pages"]
    removed = before - len(issues_data["issues"])
    if removed:
        save_integrity_issues(issues_data)
        print(f"[StartupCheck] purged {removed} stale duplicate-page issue(s) (feature removed).")


def _startup_heal_corrupted_dims():
    """Called once at app startup (see lifespan). Detects any manga's
    dims.json that fails to parse -- the truncated-mid-write corruption
    save_manga_dims's atomic rewrite now prevents going forward, but a file
    already left broken (from before that fix, or any other cause) would
    otherwise sit crashing every request that touches it (e.g. a whole
    library tab 500ing for every user) until whatever finds it: the next
    12-hour auto-rescan, or an admin manually clicking Reload. Detecting it
    here and immediately kicking off a rescan of just the affected
    library/libraries closes that window to "the next time the container
    starts" instead. The actual repair happens via scan_library's own
    resilience (_safe_load_manga_dims + the mtime-comparison logic already
    in every manga_type's branch) rebuilding chapters/pages/cover from the
    real source files -- this function only detects and triggers, it doesn't
    repair anything itself. Does NOT recover tags/genres/description; those
    aren't derivable from the source images, so if a backup doesn't have a
    good copy, they're genuinely gone for whatever manga this catches.

    Reads every manga's dims.json through _read_dims_cached (2026-09-19),
    not a bare open()+json.load() -- this pass was already parsing every
    manga in every library once at startup just to check for corruption, so
    routing it through the same cache the read-only listing/detail endpoints
    use populates that cache as a free side effect. That's what makes the
    very first request after a restart fast too, not just the second one --
    no separate warm-up pass needed."""
    data = load_app_data()
    affected_libraries = set()
    for lib in data.get("libraries", []):
        library_id = lib.get("id")
        if library_id is None:
            continue
        manga_data = data.get("manga_data", {}).get(str(library_id), {})
        for manga in manga_data.get("mangas", []):
            manga_name = manga.get("name", "")
            if not manga_name:
                continue
            path = get_manga_dims_file(library_id, manga_name)
            if not path or not os.path.exists(path):
                continue
            try:
                _read_dims_cached(path)
            except json.JSONDecodeError as e:
                print(f"[StartupCheck] CORRUPTED dims.json for '{manga_name}' (library {library_id}): {e} "
                      f"-- queuing library {library_id} for an immediate rescan to rebuild it.")
                affected_libraries.add(library_id)

    for library_id in affected_libraries:
        enqueue_library_scan(library_id)

def run_auto_extraction(library_id: int, pending_paths: list):
    """Background follow-up to a scan that found library["auto_extract"] on
    and archive/PDF files sitting in this library (see scan_library's
    AUTO-EXTRACT guard in PASS 2). Converts each one to a loose folder via
    auto_extract.py (a faithful port of C:\\de_comp's own extraction logic),
    deletes the original file once its extraction is verified non-empty,
    then -- if anything actually converted -- triggers a fresh run_scan so
    the newly-loose content is picked up by the normal PASS 1 classification
    with no special-casing needed there. One bad file (already-existing
    destination, corrupt archive, unsupported RAR without rarfile installed,
    etc.) never blocks the rest of the batch -- logged and skipped, source
    file left untouched so it's simply retried on the next scan that finds
    it again."""
    # _extraction_running is set by run_scan before this thread starts (see
    # there), so the library never looks idle between its scan and this.
    print(f"[AutoExtract] Starting: {len(pending_paths)} file(s) queued for library {library_id}.")
    converted = 0
    try:
        for i, path in enumerate(pending_paths):
            _extraction_progress[library_id] = {"processed": i, "total": len(pending_paths)}
            if not os.path.isfile(path):
                print(f"[AutoExtract] Skipping (no longer exists): {path}")
                continue
            # A prior scan/thumbnail pass may have opened and cached a
            # handle to this exact archive (_open_archive_handles etc.) --
            # on Windows in particular, an open handle blocks the os.remove()
            # below entirely (WinError 32), leaving a fully-extracted file
            # undeleted and the source re-queued for extraction again on the
            # very next scan. Same invalidation scan_library already calls
            # whenever it detects an archive's content changed underneath it.
            _invalidate_stale_source_caches(path)
            try:
                output_dir = auto_extract.extract_file(path)
            except auto_extract.DestinationExistsError as e:
                print(f"[AutoExtract] Skipping {path}: {e}")
                continue
            except Exception as e:
                print(f"[AutoExtract] FAILED to extract {path}: {e}")
                continue

            # extract_file already cleans up its own output dir on a raised
            # exception -- reaching here with an empty folder would mean it
            # "succeeded" at producing nothing (shouldn't happen, but never
            # delete the source based on that).
            try:
                has_content = any(os.scandir(output_dir))
            except OSError:
                has_content = False
            if not has_content:
                print(f"[AutoExtract] Extraction of {path} produced no files -- leaving source in place.")
                shutil.rmtree(output_dir, ignore_errors=True)
                continue

            try:
                os.remove(path)
            except OSError as e:
                print(f"[AutoExtract] Extracted {path} but could not delete the original: {e}")
            print(f"[AutoExtract] Converted: {path} -> {output_dir}")
            converted += 1
    finally:
        print(f"[AutoExtract] Done for library {library_id}: {converted}/{len(pending_paths)} converted.")
        # The rescan that picks the new folders up is queued BEFORE the flag
        # drops: Settings shows the recheck as running until that rescan is
        # done too, with no idle moment in between (2026-09-29).
        if converted:
            enqueue_library_scan(library_id, wait_for_quiet=False)
        _extraction_progress.pop(library_id, None)
        _extraction_running.discard(library_id)


def run_scan(library_id: int, roots=None):
    """roots: rescan only these folders (folder watching, see scan_library);
    None = the whole library."""
    _scan_running.add(library_id)
    _scan_progress[library_id] = {"processed": 0, "total": 1}
    if roots is not None:
        print(f"[Scan] Starting scan of {len(roots)} folder(s) in library {library_id}: {sorted(roots)[:5]}")
    else:
        print(f"[Scan] Starting scan for library {library_id}...")
    data = load_app_data()
    libraries = data.get("libraries", [])
    lib = next((l for l in libraries if l["id"] == library_id), None)
    if not lib:
        print(f"[Scan] Library {library_id} not found in data.")
        _scan_running.discard(library_id)
        _scan_progress.pop(library_id, None)
        return

    raw_paths = lib.get("paths") or ([lib["path"]] if lib.get("path") else [])
    print(f"[Scan] Library paths: {raw_paths}")
    for p in raw_paths:
        print(f"[Scan] Path exists ({p}): {os.path.exists(p)}")
    print(f"[Scan] data_path: {get_data_path()}")
    print(f"[Scan] covers_dir: {get_covers_dir()}")

    def _progress_cb(processed, total):
        _scan_progress[library_id] = {"processed": processed, "total": total}

    try:
        if roots is not None and not all(os.path.isdir(p) for p in raw_paths if p):
            # A missing library path (drive not mounted) would look like
            # "everything under these folders was deleted".
            print(f"[Scan] Library {library_id}: a library path is unreachable -- folder scan skipped.")
            _scan_running.discard(library_id)
            _scan_progress.pop(library_id, None)
            return
        if roots is None:
            auto_organize_library_root(lib)
        mangas, comicinfo_changed, pending_extractions = scan_library(lib, progress_cb=_progress_cb, roots=roots)
    except Exception as e:
        # A single manga/folder that scan_library's own per-manga resilience
        # doesn't already catch (see _safe_load_manga_dims) shouldn't leave
        # this library's scan permanently marked "running" with nothing ever
        # saved -- log clearly and let the next scheduled/manual scan retry,
        # same as a caught-and-skipped per-manga error would.
        print(f"[Scan] ERROR scanning library {library_id}: {e} -- aborting this scan, nothing saved this run.")
        _scan_running.discard(library_id)
        _scan_progress.pop(library_id, None)
        return
    print(f"[Scan] Found {len(mangas)} mangas.")

    data = load_app_data()
    if "manga_data" not in data:
        data["manga_data"] = {}
    data["manga_data"][str(library_id)] = {
        "mangas": mangas,
        "last_scanned": datetime.now().isoformat(),
    }
    if comicinfo_changed:
        data["all_tags"] = rebuild_all_tags(data)
        data["all_genres"] = rebuild_all_genres(data)
    save_app_data(data)
    # Only prune if the library's root path(s) were actually reachable this
    # scan — never on a drive that's currently disconnected, which would
    # otherwise look identical to "everything in this library got deleted"
    # and wipe out every real issue instead of just the genuinely-gone ones.
    if any(os.path.exists(p) for p in raw_paths if p):
        prune_stale_integrity_issues(library_id, mangas)
        update_gap_issues(library_id, mangas)
    _scan_running.discard(library_id)
    _scan_progress.pop(library_id, None)
    print(f"[Scan] Done. Saved to data.json.")
    t = threading.Thread(target=prerender_pdf_pages_for_library, args=(library_id,), daemon=True)
    t.start()

    if pending_extractions:
        if library_id in _extraction_running:
            print(f"[AutoExtract] Library {library_id} already has an extraction pass running -- skipping.")
        else:
            # Set here, not in the thread: the queue worker drops this library
            # from _scan_queued_ids as soon as run_scan returns, and the
            # recheck must look busy without a gap until extraction and its
            # rescan are done.
            _extraction_running.add(library_id)
            _extraction_progress[library_id] = {"processed": 0, "total": len(pending_extractions)}
            et = threading.Thread(
                target=run_auto_extraction, args=(library_id, pending_extractions), daemon=True
            )
            et.start()


# ── API ROUTES ──

def default_theme():
    return {
        "name": "Default",
        "primary":    "#e94560",
        "secondary":  "#1d1113",
        "background": "#120b0d",
        "text":       "#f0f0f0",
        "bg_image":   None,
    }

def get_theme_css(username: str = None) -> str:
    BUILTIN_THEMES = [
        {"name": "Midnight Red",  "primary": "#e94560", "secondary": "#1d1113", "background": "#120b0d", "text": "#f0f0f0"},
        {"name": "Ocean Deep",    "primary": "#38bdf8", "secondary": "#0d1e2e", "background": "#060f1c", "text": "#e2f0fb"},
        {"name": "Forest Ink",    "primary": "#4ade80", "secondary": "#141d16", "background": "#0b130d", "text": "#e6f4ea"},
        {"name": "Amber Noir",    "primary": "#f59e0b", "secondary": "#1c1608", "background": "#0f0c07", "text": "#fdf3dc"},
        {"name": "Royal Dusk",    "primary": "#a78bfa", "secondary": "#1a1228", "background": "#0e0a1a", "text": "#ede9fe"},
    ]
    custom_css = ""
    try:
        user_data = auth.load_user_data(username) if username else {}
        active_name = user_data.get("active_theme", "Midnight Red")
        theme = next((t for t in BUILTIN_THEMES if t["name"] == active_name), BUILTIN_THEMES[0])
        visual_theme = user_data.get("active_visual_theme", "default")
        if visual_theme == "custom":
            cname = user_data.get("active_custom_theme_name", "")
            custom_css = user_data.get("custom_themes", {}).get(cname, "")
    except Exception:
        theme = BUILTIN_THEMES[0]
        visual_theme = "default"
    # "sharp" and the old "default" (original CSS) were retired 2026-09-xx --
    # "abyss" was renamed to take over the "default" slot as the app's one
    # remaining built-in look (see _startup_migrate_retired_visual_themes,
    # which rewrites any user still storing the old values). A value that
    # somehow still says "sharp"/"abyss" (e.g. a restored old backup) falls
    # back to "default" here too, so it can never reference CSS that no
    # longer exists.
    dt_val = visual_theme if visual_theme in ("default", "custom") else "default"
    dt_script = f'<script>document.documentElement.setAttribute("data-theme","{dt_val}");</script>'
    custom_block = f'<style id="custom-theme-style">{custom_css}</style>' if custom_css else ""
    font_href = "/local-assets/google-sans.css" if local_assets_available() else GOOGLE_SANS_CSS_URL
    return (
        f'<link rel="stylesheet" href="{font_href}">'
        f'<link rel="stylesheet" href="/static/theme-default.css">'
        f"<style>"
        f":root{{"
        f"--color-primary:{theme['primary']};"
        f"--color-secondary:{theme['secondary']};"
        f"--color-background:{theme['background']};"
        f"--color-text:{theme['text']};"
        f"--theme-primary:{theme['primary']};"
        f"}}"
        f"body{{background:{theme['background']};}}"
        f"</style>"
        f"{dt_script}"
        f"{custom_block}"
    )

BOOK_LIBRARY_NAME_RE = re.compile(r"\b(books?|ebooks?|libri|libro|libr[ae]ry)\b", re.I)

def _is_book_library(lib: dict) -> bool:
    """Book libraries get Google Books + Open Library in Fetch Metadata instead
    of the manga sources. The Settings box "Book library" decides when it was
    ever ticked or unticked; a library where it was never set counts as a book
    library when its name says so ("Books", "Ebooks", "Libri"...). 2026-11-24:
    the library "Books" had no flag, so the popup showed AniList / MangaDex /
    MangaUpdates."""
    flag = lib.get("book_library")
    if flag is not None:
        return bool(flag)
    return bool(BOOK_LIBRARY_NAME_RE.search(lib.get("name") or ""))

@app.get("/api/settings")
def get_settings(request: Request):
    username = auth.get_current_user(request)
    data = load_app_data()
    user_data = auth.load_user_data(username)
    return JSONResponse({
        "data_path":           get_data_path() or "",
        "libraries":           [dict(l, book_library=_is_book_library(l)) for l in data.get("libraries", [])],
        "themes":              data.get("themes", [default_theme()]),
        "active_theme":        user_data.get("active_theme", "Midnight Red"),
        "active_visual_theme":      user_data.get("active_visual_theme", "default"),
        "active_custom_theme_name": user_data.get("active_custom_theme_name", ""),
        "custom_themes":            user_data.get("custom_themes", {}),
        "favourites":               user_data.get("favourites", []),
        "backdrop_list":            user_data.get("backdrop_list",   True),
        "backdrop_detail":          user_data.get("backdrop_detail", True),
        "reading_stats_open":       user_data.get("reading_stats_open", True),
        "lock_backdrop":            user_data.get("lock_backdrop",   False),
        "locked_backdrop_url":      user_data.get("locked_backdrop_url", ""),
        "hide_ble_scroller":        user_data.get("hide_ble_scroller", True),
        "hidden_libraries":         user_data.get("hidden_libraries", []),
        "show_collections_row":     user_data.get("show_collections_row", True),
        "hidden_library_rows":      user_data.get("hidden_library_rows", []),
        "show_similar_row":         user_data.get("show_similar_row", True),
        "hide_admin_collections":   user_data.get("hide_admin_collections", False),
        "metadata_fetch_priority":  data.get("metadata_fetch_priority", "anilist"),
        "metadata_fetch_sources":   _metadata_sources(data),
        "auto_rescan_enabled":      _auto_rescan_on(data),
        "watch_folders_enabled":    data.get("watch_folders_enabled", True),
        "watch_folders_status":     _library_watcher.status,
        "google_books_key_set":     bool(data.get("google_books_api_key")),
        "local_assets_available":   local_assets_available(),
    })

@app.post("/api/admin/settings/google-books-key")
async def set_google_books_key(request: Request):
    """Optional Google Books API key for book libraries' Fetch Metadata
    (the keyless shared quota often runs out). An empty key removes it.
    Never sent back to the browser, only whether one is set."""
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    data = load_app_data()
    key = (body.get("key") or "").strip()
    if key:
        data["google_books_api_key"] = key
    else:
        data.pop("google_books_api_key", None)
    save_app_data(data)
    return JSONResponse({"ok": True})

@app.post("/api/admin/settings/auto-rescan")
async def set_auto_rescan(request: Request):
    """Admin-only switch for the 12-hour periodic auto-rescan (periodic_library_rescan).
    Manual scans (the per-library Reload button, and the startup corruption
    self-heal) are unaffected either way -- this only gates the unattended
    background one, e.g. so an admin can be sure nothing will start scanning
    on its own while they're about to update/restart the container.
    Disabling mid-scan does not interrupt whichever library is currently
    scanning -- periodic_library_rescan re-checks this flag before starting
    each library in its batch, not just once, so an in-progress scan always
    finishes; only libraries that haven't started yet this cycle get
    skipped."""
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    data = load_app_data()
    data["auto_rescan_enabled"] = bool(body.get("enabled", True))
    save_app_data(data)
    return JSONResponse({"ok": True})

@app.post("/api/admin/settings/watch-folders")
async def set_watch_folders(request: Request):
    """Admin-only switch for folder watching (library_watch.py): a change in a
    library or manga folder queues that library's scan. Off removes every watch
    within a few seconds."""
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    data = load_app_data()
    data["watch_folders_enabled"] = bool(body.get("enabled", True))
    save_app_data(data)
    return JSONResponse({"ok": True})

@app.get("/api/admin/idle-status")
def get_idle_status(request: Request):
    """
    Internal-only endpoint for an external daily backup script to check
    whether this instance is currently in active use before deciding
    whether it's safe to briefly stop the container for a consistent
    backup of its appdata. Deliberately NOT gated by a normal user
    login (get_current_user/require_admin) -- this is a single-purpose
    ops credential for a cron script running on the same host, not
    something that should need a real admin password handed to it.
    Authenticated instead by a dedicated shared secret
    (data["backup_check_token"]), provisioned directly into data.json
    at deploy time, never via the API.

    is_idle()'s own 1200s default (tuned for the background integrity-check
    feature, which only needs "properly idle for a while") is too lenient
    here -- reusing it would report "idle" for many minutes after someone
    actually stopped reading, which is exactly the gap that risks
    interrupting them. 300s (5 minutes) is a much tighter "is anyone
    plausibly still around right now" bar: a genuinely active reader's own
    page loads/progress-saves land well inside that window.
    """
    data = load_app_data()
    expected_token = data.get("backup_check_token")
    provided_token = request.headers.get("X-Backup-Token", "")
    if not expected_token or not hmac.compare_digest(provided_token, expected_token):
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    return JSONResponse({"idle": is_idle(threshold_seconds=300)})

@app.get("/api/settings/page-counts")
def get_library_page_counts(request: Request):
    """Total pages/chapters/volumes per library (summed from every visible
    manga's dims.json) plus grand totals, scoped to what this user can
    actually see — same can_access_library/blocked_tags filtering as
    everywhere else, not a raw admin-only stat."""
    username = auth.get_current_user(request)
    data = load_app_data()
    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    user_data = auth.load_user_data(username)

    libraries = []
    grand_pages = grand_chapters = grand_volumes = grand_pages_read = 0
    for lib in data.get("libraries", []):
        lib_id = lib["id"]
        if not auth.can_access_library(username, lib_id):
            continue
        manga_data = data.get("manga_data", {}).get(str(lib_id), {})
        lib_history = user_data.get("reading_history", {}).get(str(lib_id), {})
        pages = chapters = volumes = pages_read = 0
        for manga in manga_data.get("mangas", []):
            dims = load_manga_dims(lib_id, manga["name"])
            if blocked_tags and any(t in blocked_tags for t in dims.get("tags", [])):
                continue
            p, c, v = manga_content_counts(dims)
            pages += p
            chapters += c
            volumes += v
            history_entry = lib_history.get(manga["id"])
            if history_entry:
                is_volume_manga = is_volume_manga_type(manga, dims)
                pages_read += manga_pages_read(dims, history_entry, is_volume_manga)
        libraries.append({
            "library_id":      lib_id,
            "library_name":    lib.get("name", ""),
            "total_pages":     pages,
            "total_chapters":  chapters,
            "total_volumes":   volumes,
            "pages_read":      pages_read,
        })
        grand_pages += pages
        grand_chapters += chapters
        grand_volumes += volumes
        grand_pages_read += pages_read

    return JSONResponse({
        "libraries":             libraries,
        "grand_total_pages":     grand_pages,
        "grand_total_chapters":  grand_chapters,
        "grand_total_volumes":   grand_volumes,
        "grand_pages_read":      grand_pages_read,
    })

@app.post("/api/settings/data-path")
async def set_data_path(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    new_path = body.get("data_path", "").strip()
    # Save to bootstrap file
    with open(BOOTSTRAP_FILE, "w") as f:
        json.dump({"data_path": new_path}, f, indent=2)
    _DATA_PATH_CACHE.clear()
    auth._DATA_PATH_CACHE.clear()
    # Migrate existing data.json if there is one
    existing = load_app_data()
    existing["data_path"] = new_path
    save_app_data(existing)
    return JSONResponse({"ok": True})

# ── Automatic fetch sources (2026-11-05, user's design) ──────────────────
# Settings -> Libraries: a table of the 3 providers x the 4 fields; each field
# is ticked on at most one provider (none = never fetched automatically). The
# library's Fetch metadata button fetches the ticked fields. Replaces the
# "AniList first / MangaDex first" priority.
METADATA_PROVIDERS = ("anilist", "mangadex", "mangaupdates")
DEFAULT_METADATA_SOURCES = {"description": "anilist", "cover": "mangadex", "genres": "mangaupdates", "tags": "mangaupdates"}


def _metadata_sources(data: dict) -> dict:
    """field -> provider for the ticked fields (absent = not fetched)."""
    s = data.get("metadata_fetch_sources")
    if not isinstance(s, dict):
        return dict(DEFAULT_METADATA_SOURCES)
    return {f: p for f, p in s.items() if f in metadata_fetch.METADATA_FIELDS and p in METADATA_PROVIDERS}


@app.post("/api/settings/metadata-sources")
async def set_metadata_sources(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    sources = body.get("sources")
    if not isinstance(sources, dict):
        return JSONResponse({"error": "sources must be an object"}, status_code=400)
    clean = {}
    for field, provider in sources.items():
        if provider in (None, ""):
            continue
        if field not in metadata_fetch.METADATA_FIELDS or provider not in METADATA_PROVIDERS:
            return JSONResponse({"error": f"unknown field or provider: {field} / {provider}"}, status_code=400)
        clean[field] = provider
    data = load_app_data()
    data["metadata_fetch_sources"] = clean
    save_app_data(data)
    return JSONResponse({"ok": True, "sources": clean})


@app.post("/api/settings/metadata-priority")
async def set_metadata_priority(request: Request):
    """
    Which provider the bulk/automatic metadata scan (scan_library_metadata)
    tries first for each manga, admin-controlled and global (same tier as
    data["libraries"]) -- deliberately does NOT affect the manual single-manga
    Fetch Metadata popup (search_metadata_endpoint/apply_metadata_endpoint),
    which always searches AniList directly regardless of this setting.
    """
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    priority = body.get("priority", "").strip().lower()
    if priority not in ("anilist", "mangadex"):
        return JSONResponse({"error": "priority must be 'anilist' or 'mangadex'"}, status_code=400)
    data = load_app_data()
    data["metadata_fetch_priority"] = priority
    save_app_data(data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/libraries")
async def save_libraries(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    data = load_app_data()
    old_ids = {lib["id"] for lib in data.get("libraries", []) if "id" in lib}
    new_libs = body.get("libraries", [])
    new_ids = {lib["id"] for lib in new_libs if "id" in lib}
    removed_ids = old_ids - new_ids
    if removed_ids:
        covers_dir = get_covers_dir()
        if covers_dir:
            for lib_id in removed_ids:
                lib_covers = os.path.join(covers_dir, str(lib_id))
                if os.path.exists(lib_covers):
                    # Close any open archive handles that may be locking files inside this folder
                    to_close = [p for p in list(_open_archive_handles.keys())
                                if p.startswith(lib_covers)]
                    for p in to_close:
                        try:
                            _open_archive_handles[p].close()
                        except Exception:
                            pass
                        del _open_archive_handles[p]

                    def _remove_readonly(func, path, _):
                        """On Windows, clear read-only flag and retry."""
                        import stat
                        os.chmod(path, stat.S_IWRITE)
                        func(path)

                    try:
                        shutil.rmtree(lib_covers, onerror=_remove_readonly)
                        print(f"[Settings] Deleted covers/dims for library {lib_id}")
                    except Exception as e:
                        print(f"[Settings] Failed to delete covers/dims for library {lib_id}: {e}")
        data["manga_data"] = {k: v for k, v in data.get("manga_data", {}).items() if k not in {str(i) for i in removed_ids}}
    data["libraries"] = new_libs
    save_app_data(data)
    return JSONResponse({"ok": True})

@app.post("/api/libraries/remove-path-covers")
async def remove_path_covers(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    body = await request.json()
    library_id = body.get("library_id")
    removed_path = body.get("removed_path", "").strip()

    if not library_id or not removed_path:
        return JSONResponse({"ok": False, "error": "Missing params"})

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    mangas = manga_data.get("mangas", [])
    covers_dir = get_covers_dir()

    removed_manga_ids = []
    for manga in mangas:
        manga_path = manga.get("path", "")
        # A manga belongs to this path if its path starts with the removed path
        if not manga_path.startswith(removed_path):
            continue
        removed_manga_ids.append(manga.get("id"))
        manga_name = manga.get("name", "")
        if covers_dir and manga_name:
            manga_covers_dir = os.path.join(covers_dir, str(library_id), manga_name)
            if os.path.exists(manga_covers_dir):
                def _remove_readonly(func, path, _):
                    import stat
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                try:
                    shutil.rmtree(manga_covers_dir, onerror=_remove_readonly)
                    print(f"[Settings] Deleted covers for {manga_name}")
                except Exception as e:
                    print(f"[Settings] Failed to delete covers for {manga_name}: {e}")

    # Remove these mangas from manga_data
    data["manga_data"][str(library_id)]["mangas"] = [
        m for m in mangas if m.get("id") not in removed_manga_ids
    ]
    save_app_data(data)
    return JSONResponse({"ok": True, "removed": len(removed_manga_ids)})

@app.post("/api/settings/themes")
async def save_themes(request: Request):
    username = auth.get_current_user(request)
    body = await request.json()
    data = load_app_data()
    data["themes"] = body.get("themes", [])
    save_app_data(data)
    user_data = auth.load_user_data(username)
    user_data["active_theme"] = body.get("active_theme", "Default")
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/visual-theme")
async def save_visual_theme(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    vt = body.get("active_visual_theme", "default")
    if vt not in ("default", "custom"):
        vt = "default"
    user_data["active_visual_theme"] = vt
    if vt == "custom" and "active_custom_theme_name" in body:
        user_data["active_custom_theme_name"] = body["active_custom_theme_name"]
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/custom-themes")
async def save_custom_theme(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    name      = body.get("name", "").strip()
    css       = body.get("css", "")
    if not name:
        return JSONResponse({"ok": False, "error": "Name required"}, status_code=400)
    user_data = auth.load_user_data(username)
    if "custom_themes" not in user_data:
        user_data["custom_themes"] = {}
    user_data["custom_themes"][name] = css
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.delete("/api/settings/custom-themes/{name}")
async def delete_custom_theme(name: str, request: Request):
    username  = auth.get_current_user(request)
    user_data = auth.load_user_data(username)
    themes    = user_data.get("custom_themes", {})
    themes.pop(name, None)
    user_data["custom_themes"] = themes
    if user_data.get("active_custom_theme_name") == name:
        user_data["active_custom_theme_name"] = ""
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

# The detail pages' "Reading statistics" row, expanded or collapsed: one
# choice per user for every manga in every library (2026-09-29).
@app.post("/api/settings/reading-stats")
async def save_reading_stats_open(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    user_data = auth.load_user_data(username)
    user_data["reading_stats_open"] = bool(body.get("open", True))
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/dark-pages")
async def save_dark_pages(request: Request):
    """Dark pages (PDF and EPUB volumes): one per-user switch shared by the
    image reader and the EPUB text reader."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    user_data = auth.load_user_data(username)
    user_data["dark_pages"] = bool(body.get("on"))
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/backdrop")
async def save_backdrop(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    if "backdrop_list" in body:
        user_data["backdrop_list"]   = bool(body["backdrop_list"])
    if "backdrop_detail" in body:
        user_data["backdrop_detail"] = bool(body["backdrop_detail"])
    if "lock_backdrop" in body:
        user_data["lock_backdrop"] = bool(body["lock_backdrop"])
        if not user_data["lock_backdrop"]:
            user_data["locked_backdrop_url"] = ""
    if "locked_backdrop_url" in body:
        user_data["locked_backdrop_url"] = body["locked_backdrop_url"] or ""
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/ble-scroller")
async def save_ble_scroller_pref(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    if "hide_ble_scroller" in body:
        user_data["hide_ble_scroller"] = bool(body["hide_ble_scroller"])
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/library-visibility")
async def save_library_visibility(request: Request):
    """Per-user, self-service tab-visibility preference — separate from the
    admin-only access permission in permissions.json. Hiding a library here
    only removes its tab from this user's own home page; it doesn't revoke
    access (they can still reach it via search/collections/a direct link)."""
    username   = auth.get_current_user(request)
    body       = await request.json()
    library_id = str(body.get("library_id", ""))
    hidden     = bool(body.get("hidden"))
    if not library_id:
        return JSONResponse({"ok": False, "error": "Missing library_id"}, status_code=400)
    user_data = auth.load_user_data(username)
    hidden_libraries = set(str(x) for x in user_data.get("hidden_libraries", []))
    if hidden:
        hidden_libraries.add(library_id)
    else:
        hidden_libraries.discard(library_id)
    user_data["hidden_libraries"] = sorted(hidden_libraries)
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/collections-prefs")
async def save_collections_prefs(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    if "show_collections_row" in body:
        user_data["show_collections_row"]   = bool(body["show_collections_row"])
    if "hide_admin_collections" in body:
        user_data["hide_admin_collections"] = bool(body["hide_admin_collections"])
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

# Library page rows a user has hidden (Settings -> Appearance): any of
# LIBRARY_ROWS; the Collections row keeps its own older switch
# (show_collections_row). show_similar_row: the detail pages' Similar manga.
LIBRARY_ROWS = ("lastRead", "random", "suggested", "favourites")

@app.post("/api/settings/rows")
async def save_rows_prefs(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    user_data = auth.load_user_data(username)
    if "hidden_library_rows" in body:
        user_data["hidden_library_rows"] = [r for r in LIBRARY_ROWS if r in (body["hidden_library_rows"] or [])]
    if "show_similar_row" in body:
        user_data["show_similar_row"] = bool(body["show_similar_row"])
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.get("/api/backgrounds")
def list_backgrounds():
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backgrounds")
    if not os.path.exists(folder):
        os.makedirs(folder, exist_ok=True)
        return JSONResponse({"backgrounds": []})
    extensions = {".svg", ".jpg", ".jpeg", ".png", ".webp"}
    files = [
        f for f in os.listdir(folder)
        if os.path.splitext(f)[1].lower() in extensions
    ]
    files.sort()
    return JSONResponse({"backgrounds": files})

@app.post("/api/scan/{library_id}")
async def trigger_scan(library_id: int):
    enqueue_library_scan(library_id)
    return JSONResponse({"ok": True, "message": "Scan started"})

def _library_busy(library_id: int):
    """None when idle, else (phase, progress): a recheck stays busy through
    auto-extraction and the rescan after it (phase "scan" or "extract")."""
    if library_id in _extraction_running and library_id not in _scan_running:
        return "extract", _extraction_progress.get(library_id, {"processed": 0, "total": 1})
    if library_id in _scan_waiting and library_id not in _scan_running:
        return "wait", {"processed": 0, "total": 1}
    if library_id in _scan_queued_ids or library_id in _extraction_running:
        return "scan", _scan_progress.get(library_id, {"processed": 0, "total": 1})
    return None

@app.get("/api/scan/{library_id}/status")
def scan_status(library_id: int):
    busy = _library_busy(library_id)
    if busy:
        phase, progress = busy
        return JSONResponse({"scanned": False, "running": True, "phase": phase, **progress})
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"scanned": False, "running": False})
    return JSONResponse({
        "scanned": True,
        "running": False,
        "manga_count": len(manga_data.get("mangas", [])),
        "last_scanned": manga_data.get("last_scanned"),
    })

@app.get("/api/scan/activity")
def scan_activity(request: Request):
    """Whether any library the CALLER can access is currently being
    scanned, with progress. For an admin this is the "is it safe to
    update/restart the container right now" question, checked
    proactively by Settings on load rather than only after the current
    session's own Reload click (an auto-rescan or another admin's manual
    scan wouldn't otherwise show up until this page happened to poll a
    specific library it already knew was running). Regular users get the
    same progress bar too -- just filtered to libraries they can actually
    access, same as every other endpoint (a denied library shouldn't leak
    its name/existence through here either)."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    busy_ids = set(_scan_queued_ids) | set(_extraction_running)
    if not busy_ids:
        return JSONResponse({"scanning": False, "libraries": []})
    data = load_app_data()
    lib_names = {lib["id"]: lib.get("name", f"Library {lib['id']}") for lib in data.get("libraries", [])}
    active = []
    for library_id in sorted(busy_ids):
        if not auth.can_access_library(username, library_id):
            continue
        busy = _library_busy(library_id)
        if not busy:
            continue
        phase, progress = busy
        active.append({
            "library_id":   library_id,
            "library_name": lib_names.get(library_id, f"Library {library_id}"),
            "phase":        phase,
            **progress,
        })
    return JSONResponse({"scanning": bool(active), "libraries": active})

def _round_up_to_multiple(n: int, multiple: Optional[int]) -> int:
    """Rounds n UP to the next multiple of `multiple` (never down -- for
    finishing a dangling grid row with a few more items, not cutting
    content that would otherwise have been shown)."""
    if not multiple or multiple <= 1:
        return n
    remainder = n % multiple
    return n if remainder == 0 else n + (multiple - remainder)

@app.get("/api/mangas/{library_id}")
def get_mangas(
    request: Request,
    library_id: int,
    sort: Optional[str] = Query(default="last_updated"),
    page: int = Query(default=1, ge=1),
    # How many columns the requesting client's .manga-grid is currently
    # rendering (CSS repeat(auto-fill, ...), so it depends on viewport
    # width/orientation and can't be known server-side) -- when given,
    # last_updated's per-page counts are rounded up to the next full row
    # of this width instead of the flat 50/100 split, so a page never ends
    # on a dangling partial row. Omitted (or invalid) falls back to the
    # unrounded 50/100 split exactly as before.
    columns: Optional[int] = Query(default=None, ge=1),
):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"mangas": [], "total": 0, "page": page, "per_page": 50})
    data = load_app_data_cached()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"mangas": [], "total": 0, "page": page, "per_page": 50})
    mangas = manga_data.get("mangas", [])
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})

    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    # Filtering needs every manga's dims (total/offsets count only visible
    # ones); covers and the tile fields are built below for the returned
    # page only.
    result = []
    for manga in mangas:
        dims = _load_dims_or_flag_for_repair(library_id, manga["name"])
        if dims is None:
            continue  # corrupted -- hidden until the triggered repair rescan fixes it
        if blocked_tags:
            if any(t in blocked_tags for t in dims.get("tags", [])):
                continue
        result.append((manga, dims))

    if sort == "last_updated":
        result.sort(key=lambda md: md[0].get("last_updated") or "", reverse=True)

    total = len(result)
    if sort == "last_updated":
        per_page_1 = _round_up_to_multiple(50, columns)
        per_page_n = _round_up_to_multiple(100, columns)
        if page == 1:
            per_page = per_page_1
            offset = 0
        else:
            per_page = per_page_n
            offset = per_page_1 + (page - 2) * per_page_n
        page_items = result[offset: offset + per_page]
    else:
        per_page = total
        page_items = result

    return JSONResponse({"mangas": [_manga_tile(library_id, manga, dims, user_covers)
                                    for manga, dims in page_items],
                         "total": total, "page": page, "per_page": per_page})


def _manga_tile(library_id: int, manga: dict, dims: dict, user_covers: dict) -> dict:
    """The fields the library page's tiles use (static/tab_state.js) -- the
    whole data.json record (cover mtimes, paths) is several times bigger."""
    m = {
        "id":         manga["id"],
        "name":       manga["name"],
        "manga_type": manga.get("manga_type"),
    }
    cover = user_covers.get(m["id"]) or manga.get("cover")
    if cover:
        cover_filename = os.path.basename(cover)
        m["cover_url"], m["cover_url_large"] = _cover_urls_for(library_id, m["name"], cover_filename)
    else:
        m["cover_url"] = None
        m["cover_url_large"] = None
    if "is_complete" in manga:
        m["is_complete"] = manga["is_complete"]
    else:
        m["is_complete"] = _is_complete(dims, manga["name"])
    return m

# ── SUGGESTIONS (2026-10-14) ──
# Two rows built from genres and tags, always within one library:
#  - "Similar manga" under the chapters/volumes of Manga/Volume Details (like
#    that manga) and Collection Details (like the whole collection);
#  - "Suggested for you" on the library page, under Random: like what the
#    user read in the last 30 days, each manga counted by its minutes.
# A label on half the library ("Action") says little, so labels are weighted
# by rarity (idf), genres a bit less than tags (broader), and each manga's
# weight is divided by the square root of its labels' length: a manga with
# 40 tags doesn't win by having many, yet one sharing more labels still
# ranks above one sharing fewer (full normalisation put "Isekai" alone above
# "Isekai, Magic, Cooking" for an "Isekai, Magic" manga).
# Left out: the manga itself and its collection mates, anything read in the
# last 30 days, manga hidden from the user, and manga with no labels.
SUGGEST_ROW_SIZE = 20
SUGGEST_DAYS = 30
SUGGEST_GENRE_WEIGHT = 0.6
SUGGEST_MIN_SCORE = 0.05     # below this a match is only labels nearly every manga has


def _suggest_labels(dims: dict) -> dict:
    labels = {}
    for g in dims.get("genres") or []:
        labels["g:" + str(g).strip().lower()] = SUGGEST_GENRE_WEIGHT
    for t in dims.get("tags") or []:
        labels["t:" + str(t).strip().lower()] = 1.0
    return labels


def _suggest_vectors(username: str, library_id: int) -> dict:
    """manga_id -> (manga record, normalised idf-weighted label vector) for
    every manga in the library the user may see that has any labels."""
    mangas = load_app_data_cached().get("manga_data", {}).get(str(library_id), {}).get("mangas", [])
    raw = {}
    for m in mangas:
        dims = load_manga_dims_cached(library_id, m["name"])
        if auth.is_manga_blocked(username, dims.get("tags", [])):
            continue
        labels = _suggest_labels(dims)
        if labels:
            raw[m["id"]] = (m, labels)
    df = {}
    for _, labels in raw.values():
        for k in labels:
            df[k] = df.get(k, 0) + 1
    n = len(raw)
    vectors = {}
    for mid, (m, labels) in raw.items():
        vec = {k: w * math.log((n + 1) / (df[k] + 0.5)) for k, w in labels.items()}
        norm = math.sqrt(math.sqrt(sum(v * v for v in vec.values()))) or 1.0
        vectors[mid] = (m, {k: v / norm for k, v in vec.items()})
    return vectors


def _suggest_recent(username: str, library_id: int) -> dict:
    """Manga name -> minutes read in the last SUGGEST_DAYS days in this
    library (sessions are saved in UTC; older ones without a zone are UTC too)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=SUGGEST_DAYS)
    minutes = {}
    for s in auth.load_user_data(username).get("reading_sessions", []):
        if str(s.get("library_id")) != str(library_id):
            continue
        try:
            start = datetime.fromisoformat(s.get("start", ""))
        except (TypeError, ValueError):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if start >= cutoff:
            name = s.get("manga_name", "")
            minutes[name] = minutes.get(name, 0) + max(1, int(s.get("minutes") or 0))
    return minutes


def _suggest_collection_mates(username: str, library_id: int, manga_ids: set) -> set:
    """Ids of manga sharing a collection with any of manga_ids (this library)."""
    mates = set()
    user_data = auth.load_user_data(username)
    records = list(user_data.get("collections", {}).values()) + list(load_shared_collections().values())
    for rec in records:
        members = [m for m in rec.get("members", []) if str(m.get("library_id")) == str(library_id)]
        ids = {m.get("manga_id") for m in members}
        if ids & manga_ids:
            mates |= ids
    return mates


def _suggest_rank(username: str, library_id: int, profile: dict, vectors: dict, exclude: set) -> list:
    """Manga ids most like the profile, best first. Ties are broken by a
    per-day hash, so the row stays the same all day."""
    norm = math.sqrt(sum(v * v for v in profile.values())) or 1.0
    today = datetime.now(timezone.utc).date().isoformat()
    recent_names = set(_suggest_recent(username, library_id))
    scored = []
    for mid, (m, vec) in vectors.items():
        if mid in exclude or m["name"] in recent_names:
            continue
        score = sum(w * profile.get(k, 0.0) for k, w in vec.items()) / norm
        if score >= SUGGEST_MIN_SCORE:
            tie = hashlib.md5(f"{today}:{mid}".encode()).hexdigest()
            scored.append((-score, tie, mid))
    scored.sort()
    return [mid for _, _, mid in scored[:SUGGEST_ROW_SIZE]]


def _suggest_tiles(username: str, library_id: int, ids: list) -> list:
    """Library-page style tiles (cover, title, COMPLETE, progress) for ids."""
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})
    history = user_data.get("reading_history", {}).get(str(library_id), {})
    out = []
    for mid in ids:
        manga = _lookup_manga(library_id, mid)
        if not manga:
            continue
        dims = load_manga_dims_cached(library_id, manga["name"])
        tile = _manga_tile(library_id, manga, dims, user_covers)
        tile["library_id"] = library_id
        tile["progress"] = tile_progress(manga, dims, history.get(mid, {}))
        out.append(tile)
    return out


def _similar_response(username: str, library_id: int, manga_ids: list) -> JSONResponse:
    """The "Similar manga" row for one manga, or several (a collection)."""
    if not auth.load_user_data(username).get("show_similar_row", True):
        return JSONResponse({"mangas": [], "hidden": True})
    vectors = _suggest_vectors(username, library_id)
    profile = {}
    for mid in manga_ids:
        if mid in vectors:
            for k, v in vectors[mid][1].items():
                profile[k] = profile.get(k, 0.0) + v
    if not profile:
        return JSONResponse({"mangas": []})
    exclude = set(manga_ids) | _suggest_collection_mates(username, library_id, set(manga_ids))
    ids = _suggest_rank(username, library_id, profile, vectors, exclude)
    return JSONResponse({"mangas": _suggest_tiles(username, library_id, ids)})


@app.get("/api/manga/{library_id}/{manga_id}/similar")
def get_similar_manga(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"mangas": []}, status_code=404)
    manga = _lookup_manga(library_id, manga_id)
    if not manga:
        return JSONResponse({"mangas": []}, status_code=404)
    if auth.is_manga_blocked(username, load_manga_dims_cached(library_id, manga["name"]).get("tags", [])):
        return JSONResponse({"mangas": []}, status_code=404)
    return _similar_response(username, library_id, [manga_id])


@app.get("/api/collections/{collection_id}/similar")
def get_collection_similar(request: Request, collection_id: str):
    """Similar manga for a collection: like all its visible members, in the
    library most of them are in (suggestions stay within one library)."""
    username = auth.get_current_user(request)
    record, _ = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"mangas": []}, status_code=404)
    visible = _visible_members(username, record.get("members", []))
    if not visible:
        return JSONResponse({"mangas": []})
    counts = {}
    for m in visible:
        counts[m["library_id"]] = counts.get(m["library_id"], 0) + 1
    library_id = max(counts, key=counts.get)
    ids = [m["manga_id"] for m in visible if m["library_id"] == library_id]
    return _similar_response(username, int(library_id), ids)


@app.get("/api/suggestions/{library_id}")
def get_suggestions(request: Request, library_id: int):
    """The library page's "Suggested for you" row: manga ids, best first
    (the page has the tiles already). Empty without reading in the last
    SUGGEST_DAYS days."""
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ids": []})
    recent = _suggest_recent(username, library_id)
    if not recent:
        return JSONResponse({"ids": []})
    vectors = _suggest_vectors(username, library_id)
    by_name = {m["name"]: mid for mid, (m, _) in vectors.items()}
    profile = {}
    for name, minutes in recent.items():
        mid = by_name.get(name)
        if mid:
            for k, v in vectors[mid][1].items():
                profile[k] = profile.get(k, 0.0) + v * minutes
    if not profile:
        return JSONResponse({"ids": []})
    read_ids = {by_name[n] for n in recent if n in by_name}
    exclude = read_ids | _suggest_collection_mates(username, library_id, read_ids)
    return JSONResponse({"ids": _suggest_rank(username, library_id, profile, vectors, exclude)})


@app.get("/api/mangas/{library_id}/search")
def get_mangas_for_search(request: Request, library_id: int):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"mangas": []})
    data = load_app_data_cached()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"mangas": []})
    mangas = manga_data.get("mangas", [])
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})

    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    result = []
    for manga in mangas:
        m = dict(manga)
        cover = user_covers.get(m["id"]) or m.get("cover")
        if cover:
            cover_filename = os.path.basename(cover)
            m["cover_url"], _ = _cover_urls_for(library_id, m["name"], cover_filename)
        else:
            m["cover_url"] = None
        dims = _load_dims_or_flag_for_repair(library_id, m["name"])
        if dims is None:
            continue
        m["tags"]   = dims.get("tags", [])
        m["genres"] = dims.get("genres", [])
        if blocked_tags and any(t in blocked_tags for t in m["tags"]):
            continue
        result.append(m)
 
    lib_name = next((l.get("name") for l in data.get("libraries", []) if l.get("id") == library_id), "") or ""
    return JSONResponse({"mangas": result, "library_name": lib_name})


@app.get("/api/manga/{library_id}/{manga_id}")
def get_manga(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    manga = dict(manga)
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})
    cover = user_covers.get(manga_id) or manga.get("cover")
    if cover:
        cover_filename = os.path.basename(cover)
        manga["cover_url"], manga["cover_url_large"] = _cover_urls_for(library_id, manga["name"], cover_filename)
    else:
        manga["cover_url"]       = None
        manga["cover_url_large"] = None
    favourites = user_data.get("favourites", []) 
    manga["is_favourite"] = any(
        f["library_id"] == library_id and f["manga_id"] == manga_id
        for f in favourites
    )
    dims = load_manga_dims_cached(library_id, manga["name"])
    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    if blocked_tags and any(t in blocked_tags for t in dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    manga["tags"]        = dims.get("tags", [])
    manga["genres"]      = dims.get("genres", [])
    manga["description"] = dims.get("description", "")
    manga["description_manual"] = bool(dims.get("description_manual"))
    # Which Fetch Metadata sources the popup offers (Settings -> Libraries).
    library = next((l for l in load_app_data_cached().get("libraries", []) if l.get("id") == library_id), {})
    manga["book_library"] = _is_book_library(library)
    # The series' publication status, for linked manga only (SERIES STATUS).
    manga["series_status"] = (dims.get("series_status") or {}).get("status") if dims.get("series_link") else None
    return JSONResponse(manga)

@app.post("/api/manga/{library_id}/{manga_id}/favourite")
async def toggle_favourite(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    favourites = user_data.get("favourites", [])
    existing = next(
        (i for i, f in enumerate(favourites)
         if f["library_id"] == library_id and f["manga_id"] == manga_id),
        None
    )
    if existing is not None:
        favourites.pop(existing)
        is_favourite = False
    else:
        favourites.append({"library_id": library_id, "manga_id": manga_id})
        is_favourite = True
    user_data["favourites"] = favourites
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True, "is_favourite": is_favourite})

# ── COLLECTIONS ──────────────────────────────────────────────────────────────
# A collection groups whole manga entries (possibly across libraries) under one
# name, with its own description/tags/genres and a member order. Collections
# created by an admin are *shared* (visible to everyone, filtered per-viewer by
# the same can_access_library/is_manga_blocked rules as everything else);
# collections created by anyone else are *private* to that user, same scope as
# the old `lists` feature this replaces.

def _collections_file() -> Optional[str]:
    data_path = get_data_path()
    if not data_path:
        return None
    return os.path.join(data_path, "collections.json")

def load_shared_collections() -> dict:
    path = _collections_file()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def save_shared_collections(data: dict):
    path = _collections_file()
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

def _new_collection_id() -> str:
    return uuid.uuid4().hex[:12]

def _find_collection(username: str, collection_id: str):
    """Return (record, is_shared) or (None, None)."""
    shared = load_shared_collections()
    if collection_id in shared:
        return shared[collection_id], True
    user_data = auth.load_user_data(username)
    private = user_data.get("collections", {})
    if collection_id in private:
        return private[collection_id], False
    return None, None

def _save_collection(username: str, collection_id: str, record: dict, is_shared: bool):
    if is_shared:
        shared = load_shared_collections()
        shared[collection_id] = record
        save_shared_collections(shared)
    else:
        user_data = auth.load_user_data(username)
        private = user_data.get("collections", {})
        private[collection_id] = record
        user_data["collections"] = private
        auth.save_user_data(username, user_data)

def _delete_collection_record(username: str, collection_id: str, is_shared: bool):
    if is_shared:
        shared = load_shared_collections()
        shared.pop(collection_id, None)
        save_shared_collections(shared)
    else:
        user_data = auth.load_user_data(username)
        private = user_data.get("collections", {})
        private.pop(collection_id, None)
        user_data["collections"] = private
        auth.save_user_data(username, user_data)

def _can_edit_collection(username: str, is_shared: bool) -> bool:
    if not is_shared:
        return True
    return bool(auth.resolve_permissions(username).get("is_admin"))

def _lookup_manga(library_id: int, manga_id: str) -> Optional[dict]:
    """Read-only result (from the data.json cache) -- never mutate it."""
    manga_data = load_app_data_cached().get("manga_data", {}).get(str(library_id), {})
    return next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)

def _visible_members(username: str, members: list) -> list:
    """Members filtered by library access + blocked tags — same total-lockout rule as everywhere else."""
    visible = []
    for m in members:
        if not auth.can_access_library(username, m["library_id"]):
            continue
        manga = _lookup_manga(m["library_id"], m["manga_id"])
        if not manga:
            continue
        dims = load_manga_dims_cached(m["library_id"], manga["name"])
        if auth.is_manga_blocked(username, dims.get("tags", [])):
            continue
        visible.append(m)
    return visible

def _resolve_member_cover_urls(username: str, library_id: int, manga_id: str) -> tuple:
    """Return (cover_url, cover_url_large) or (None, None)."""
    manga = _lookup_manga(library_id, manga_id)
    if not manga:
        return None, None
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})
    cover = user_covers.get(manga_id) or manga.get("cover")
    if not cover:
        return None, None
    filename = os.path.basename(cover)
    return _cover_urls_for(library_id, manga["name"], filename)

def _resolve_member_cover_url(username: str, library_id: int, manga_id: str) -> Optional[str]:
    return _resolve_member_cover_urls(username, library_id, manga_id)[0]

def _resolve_collection_cover_urls(username: str, collection_id: str, visible_members: list) -> tuple:
    """Return (cover_url, cover_url_large) or (None, None)."""
    user_data = auth.load_user_data(username)
    override = user_data.get("collection_covers", {}).get(collection_id)
    if override:
        return _cover_urls_for(override["library_id"], override["manga_name"], override["filename"])
    if not visible_members:
        return None, None
    first = visible_members[0]
    return _resolve_member_cover_urls(username, first["library_id"], first["manga_id"])

def _resolve_collection_cover(username: str, collection_id: str, visible_members: list) -> Optional[str]:
    return _resolve_collection_cover_urls(username, collection_id, visible_members)[0]

def _sync_collection_derived_fields(record: dict):
    """Recompute description (from the first member) / tags / genres (union of
    all members) whenever membership or order changes — but only for fields the
    owner/admin hasn't manually customized. Uses the full member list, not any
    one viewer's filtered view, since these are shared/owner-level fields."""
    members = record.get("members", [])
    if not record.get("description_customized"):
        description = ""
        if members:
            first = members[0]
            manga = _lookup_manga(first["library_id"], first["manga_id"])
            if manga:
                description = load_manga_dims(first["library_id"], manga["name"]).get("description", "")
        record["description"] = description
    if not record.get("tags_customized") or not record.get("genres_customized"):
        tagset, genreset = set(), set()
        for m in members:
            manga = _lookup_manga(m["library_id"], m["manga_id"])
            if not manga:
                continue
            dims = load_manga_dims(m["library_id"], manga["name"])
            tagset.update(dims.get("tags", []))
            genreset.update(dims.get("genres", []))
        if not record.get("tags_customized"):
            record["tags"] = sorted(tagset)
        if not record.get("genres_customized"):
            record["genres"] = sorted(genreset)

def _collection_summary(username: str, cid: str, record: dict, is_shared: bool, visible_members: list) -> dict:
    cover_url, cover_url_large = _resolve_collection_cover_urls(username, cid, visible_members)
    return {
        "id":             cid,
        "name":           record.get("name", ""),
        "shared":         is_shared,
        "can_edit":       _can_edit_collection(username, is_shared),
        "member_count":   len(visible_members),
        "cover_url":      cover_url,
        "cover_url_large": cover_url_large,
    }

def _with_has_manga(summary, visible, library_id, manga_id):
    """When the caller passes library_id + manga_id (the 'add to collection' menus), mark whether that manga
    is already a member, so the page needs ONE request instead of one GET per collection (2026-11-19)."""
    if library_id is not None and manga_id is not None:
        summary["has_manga"] = any(m["library_id"] == library_id and m["manga_id"] == manga_id for m in visible)
    return summary

@app.get("/api/collections")
def get_collections(request: Request, lib: Optional[int] = Query(default=None),
                    library_id: Optional[int] = Query(default=None),
                    manga_id: Optional[str] = Query(default=None)):
    """`lib`, when given, scopes the result to collections that have at
    least one VISIBLE member in that specific library -- a collection
    that only contains manga from other libraries is omitted entirely,
    not just shown with a lower member count. Deliberately checked against
    the already-permission-filtered member list (a member the viewer can't
    see doesn't count either way), and applied uniformly with no
    admin/empty-collection exception the unscoped path below has: that
    exception exists so a brand-new collection doesn't vanish outright for
    the admin managing it, but relevance to one specific library's tab is
    a different question a lib-scoped request is explicitly asking."""
    username = auth.get_current_user(request)
    user_data = auth.load_user_data(username)
    result = []
    for cid, rec in user_data.get("collections", {}).items():
        visible = _visible_members(username, rec.get("members", []))
        if lib is not None and not any(m["library_id"] == lib for m in visible):
            continue
        result.append(_with_has_manga(_collection_summary(username, cid, rec, False, visible), visible, library_id, manga_id))
    if not user_data.get("hide_admin_collections", False):
        for cid, rec in load_shared_collections().items():
            visible = _visible_members(username, rec.get("members", []))
            # Total lockout only applies to viewers who can't manage the
            # collection themselves — an editor (any admin) must always see
            # their own shared collections, empty or not, or a brand-new
            # collection would 404 out of existence the instant it's created.
            if not visible and not _can_edit_collection(username, True):
                continue
            if lib is not None and not any(m["library_id"] == lib for m in visible):
                continue
            result.append(_with_has_manga(_collection_summary(username, cid, rec, True, visible), visible, library_id, manga_id))
    return JSONResponse({"collections": result})

@app.post("/api/collections")
async def create_collection(request: Request):
    username = auth.get_current_user(request)
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "Empty name"}, status_code=400)
    is_shared = bool(auth.resolve_permissions(username).get("is_admin"))
    cid = _new_collection_id()
    record = {
        "id": cid, "name": name, "shared": is_shared,
        "members": [],
        "description": "", "description_customized": False,
        "tags": [], "tags_customized": False,
        "genres": [], "genres_customized": False,
        "created_at": datetime.now().isoformat(),
    }
    _save_collection(username, cid, record, is_shared)
    return JSONResponse({"ok": True, "id": cid, "shared": is_shared})

@app.get("/api/collections/membership")
def get_collections_membership(request: Request):
    """manga_id (per library) -> collection_id, for the app-wide click-interception:
    clicking a manga tile that belongs to a collection visible to this user opens
    the collection instead of the manga's own page."""
    username = auth.get_current_user(request)
    user_data = auth.load_user_data(username)
    membership = {}
    for cid, rec in user_data.get("collections", {}).items():
        for m in _visible_members(username, rec.get("members", [])):
            membership.setdefault(f"{m['library_id']}:{m['manga_id']}", cid)
    if not user_data.get("hide_admin_collections", False):
        for cid, rec in load_shared_collections().items():
            visible = _visible_members(username, rec.get("members", []))
            if not visible:
                continue
            for m in visible:
                membership.setdefault(f"{m['library_id']}:{m['manga_id']}", cid)
    return JSONResponse({"membership": membership})

@app.get("/api/collections/{collection_id}")
def get_collection(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    visible = _visible_members(username, record.get("members", []))
    if is_shared and not visible and not _can_edit_collection(username, is_shared):
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    members_out = []
    user_data = auth.load_user_data(username)
    reading_history = user_data.get("reading_history", {})
    for m in visible:
        manga = _lookup_manga(m["library_id"], m["manga_id"])
        cover_url, cover_url_large = _resolve_member_cover_urls(username, m["library_id"], m["manga_id"])
        # Same progress the manga list tiles show (tile_progress, see
        # /api/category-list and get_reading_history) -- computed per member
        # here so the collection detail page's tiles can show it too.
        progress = 0
        entry = reading_history.get(str(m["library_id"]), {}).get(m["manga_id"])
        if entry and manga and manga.get("name"):
            progress = tile_progress(manga, load_manga_dims(m["library_id"], manga["name"]), entry)
        members_out.append({
            "library_id":      m["library_id"],
            "manga_id":        m["manga_id"],
            "manga_name":      m["manga_name"],
            "cover_url":       cover_url,
            "cover_url_large": cover_url_large,
            "manga_type":      manga.get("manga_type") if manga else None,
            "is_complete":     manga.get("is_complete", False) if manga else False,
            "progress":        progress,
        })
    cover_url, cover_url_large = _resolve_collection_cover_urls(username, collection_id, visible)
    return JSONResponse({
        "id":              collection_id,
        "name":            record.get("name", ""),
        "shared":          is_shared,
        "can_edit":        _can_edit_collection(username, is_shared),
        "description":     record.get("description", ""),
        "tags":            record.get("tags", []),
        "genres":          record.get("genres", []),
        "members":         members_out,
        "cover_url":       cover_url,
        "cover_url_large": cover_url_large,
    })

@app.get("/api/collections/{collection_id}/reading-stats")
def get_collection_reading_stats(request: Request, collection_id: str):
    """Reading statistics of a collection for this user (2026-10-06): sums
    over the members they can see. Pages read / all pages counts a completed
    chapter/volume whole and an unfinished one up to its resume page, for
    chapter and volume manga alike. The time estimates add up the members'
    own (only members with timed chapters have one); last_read names the
    member read most recently."""
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    visible = _visible_members(username, record.get("members", []))
    if is_shared and not visible and not _can_edit_collection(username, is_shared):
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    reading_history = user_data.get("reading_history", {})
    minutes_by_name: dict = {}
    for sess in user_data.get("reading_sessions", []):
        name = sess.get("manga_name")
        minutes_by_name[name] = minutes_by_name.get(name, 0) + sess.get("minutes", 0)

    minutes = pages_total = pages_read = 0
    to_here = series = 0
    timed = 0
    last_read_at, last_read_name = "", None
    for m in visible:
        manga = _lookup_manga(m["library_id"], m["manga_id"])
        if not manga:
            continue
        dims = load_manga_dims_cached(m["library_id"], manga["name"])
        is_volume = is_volume_manga_type(manga, dims)
        buckets = dims.get("volumes" if is_volume else "chapters") or {}
        pages_total += sum(len(b.get("pages", [])) for b in buckets.values())
        minutes += minutes_by_name.get(manga["name"], 0)
        entry = reading_history.get(str(m["library_id"]), {}).get(m["manga_id"])
        if not entry:
            continue
        completed_ids = []
        partial = {}
        for uid, h in entry.get("chapters", {}).items():
            count = len(buckets.get(uid, {}).get("pages", []))
            if h.get("completed"):
                completed_ids.append(uid)
                pages_read += count
            elif h.get("last_page", 0) > 0:
                partial[uid] = min(h["last_page"] + 1, count)
        # Chapter manga keep no per-chapter page, only the resume position.
        resume_id = entry.get("last_volume_id" if is_volume else "last_chapter_id")
        if resume_id in buckets and resume_id not in completed_ids and entry.get("last_page", 0) > 0:
            count = len(buckets[resume_id].get("pages", []))
            partial[resume_id] = max(partial.get(resume_id, 0), min(entry["last_page"] + 1, count))
        pages_read += sum(partial.values())
        timing = _reading_timing_summary(dims, entry, is_volume, completed_ids)
        if timing["avg_unit_seconds"]:
            timed += 1
            to_here += timing["avg_to_here_seconds"]
            series += timing["avg_series_seconds"]
        if (entry.get("last_read") or "") > last_read_at:
            last_read_at, last_read_name = entry["last_read"], manga["name"]

    return JSONResponse({
        "reading_minutes":     minutes,
        "pages_read":          pages_read,
        "pages_total":         pages_total,
        "percent":             round(min(pages_read, pages_total) * 100 / pages_total, 1) if pages_total else 0,
        "last_read_name":      last_read_name,
        "avg_to_here_seconds": to_here if timed else None,
        "avg_series_seconds":  series if timed else None,
        "timed_count":         timed,
        "member_count":        len(visible),
    })

@app.delete("/api/collections/{collection_id}")
def delete_collection(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    _delete_collection_record(username, collection_id, is_shared)
    return JSONResponse({"ok": True})

@app.post("/api/collections/{collection_id}/rename")
async def rename_collection(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "Empty name"}, status_code=400)
    record["name"] = name
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True})

@app.post("/api/collections/{collection_id}/description")
async def set_collection_description(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    record["description"] = body.get("description", "").strip()
    record["description_customized"] = True
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True})

@app.post("/api/collections/{collection_id}/tags/add")
async def add_collection_tag(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    tag = body.get("tag", "").strip()
    if not tag:
        return JSONResponse({"ok": False, "error": "Empty tag"}, status_code=400)
    tags = record.get("tags", [])
    if tag not in tags:
        tags.append(tag)
    record["tags"] = tags
    record["tags_customized"] = True
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True, "tags": tags})

@app.post("/api/collections/{collection_id}/tags/remove")
async def remove_collection_tags(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    tags_to_remove = body.get("tags", [])
    record["tags"] = [t for t in record.get("tags", []) if t not in tags_to_remove]
    record["tags_customized"] = True
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True, "tags": record["tags"]})

@app.post("/api/collections/{collection_id}/genres/add")
async def add_collection_genre(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    genre = body.get("genre", "").strip()
    if not genre:
        return JSONResponse({"ok": False, "error": "Empty genre"}, status_code=400)
    genres = record.get("genres", [])
    if genre not in genres:
        genres.append(genre)
    record["genres"] = genres
    record["genres_customized"] = True
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True, "genres": genres})

@app.post("/api/collections/{collection_id}/genres/remove")
async def remove_collection_genres(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    genres_to_remove = body.get("genres", [])
    record["genres"] = [g for g in record.get("genres", []) if g not in genres_to_remove]
    record["genres_customized"] = True
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True, "genres": record["genres"]})

@app.put("/api/collections/{collection_id}/members/add")
async def add_collection_member(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    library_id = body.get("library_id")
    manga_id   = body.get("manga_id", "").strip()
    manga_name = body.get("manga_name", "").strip()
    if library_id is None or not manga_id or not manga_name:
        return JSONResponse({"ok": False, "error": "Missing library_id, manga_id or manga_name"}, status_code=400)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    members = record.get("members", [])
    if not any(m["library_id"] == library_id and m["manga_id"] == manga_id for m in members):
        members.append({"library_id": library_id, "manga_id": manga_id, "manga_name": manga_name})
    record["members"] = members
    _sync_collection_derived_fields(record)
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True})

@app.put("/api/collections/{collection_id}/members/remove")
async def remove_collection_member(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    library_id = body.get("library_id")
    manga_id   = body.get("manga_id", "").strip()
    members = record.get("members", [])
    record["members"] = [m for m in members if not (m["library_id"] == library_id and m["manga_id"] == manga_id)]
    _sync_collection_derived_fields(record)
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True})

@app.put("/api/collections/{collection_id}/reorder")
async def reorder_collection_members(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    if not _can_edit_collection(username, is_shared):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    order = body.get("order", [])  # [{library_id, manga_id}, ...] in the desired sequence
    members = record.get("members", [])
    key_order = [(o.get("library_id"), o.get("manga_id")) for o in order]
    by_key = {(m["library_id"], m["manga_id"]): m for m in members}
    reordered = [by_key[k] for k in key_order if k in by_key]
    # append anything the caller didn't include (shouldn't normally happen)
    reordered += [m for m in members if (m["library_id"], m["manga_id"]) not in key_order]
    record["members"] = reordered
    _sync_collection_derived_fields(record)
    _save_collection(username, collection_id, record, is_shared)
    return JSONResponse({"ok": True})

@app.get("/api/collections/{collection_id}/cover-options")
def get_collection_cover_options(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    visible = _visible_members(username, record.get("members", []))
    if is_shared and not visible and not _can_edit_collection(username, is_shared):
        return JSONResponse({"error": "Collection not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    override = user_data.get("collection_covers", {}).get(collection_id)
    covers_dir = get_covers_dir()
    extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
    options = []
    for m in visible:
        manga = _lookup_manga(m["library_id"], m["manga_id"])
        if not manga:
            continue
        manga_covers_dir = os.path.join(covers_dir, str(m["library_id"]), manga["name"]) if covers_dir else None
        if not manga_covers_dir or not os.path.exists(manga_covers_dir):
            continue
        large_files = sorted(
            [f for f in os.listdir(manga_covers_dir)
             if os.path.splitext(f)[0].endswith('+') and os.path.splitext(f)[1].lower() in extensions],
            key=natural_sort_key
        )
        for filename in large_files:
            name, ext = os.path.splitext(filename)
            small_name = name[:-1] + ext
            is_selected = bool(override and override.get("library_id") == m["library_id"]
                                and override.get("manga_id") == m["manga_id"] and override.get("filename") == small_name)
            options.append({
                "library_id":  m["library_id"],
                "manga_id":    m["manga_id"],
                "manga_name":  m["manga_name"],
                "filename":    small_name,
                "url_large":   f"/covers/{m['library_id']}/{quote(manga['name'])}/{quote(filename)}",
                "url_small":   f"/covers/{m['library_id']}/{quote(manga['name'])}/{quote(small_name)}",
                "is_selected": is_selected,
            })
    return JSONResponse({"covers": options, "has_override": bool(override)})

@app.post("/api/collections/{collection_id}/cover")
async def set_collection_cover(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    record, is_shared = _find_collection(username, collection_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "Collection not found"}, status_code=404)
    body = await request.json()
    library_id = body.get("library_id")
    manga_id   = body.get("manga_id", "").strip()
    manga_name = body.get("manga_name", "").strip()
    filename   = body.get("filename", "").strip()
    if library_id is None or not manga_id or not manga_name or not filename:
        return JSONResponse({"ok": False, "error": "Missing fields"}, status_code=400)
    user_data = auth.load_user_data(username)
    overrides = user_data.get("collection_covers", {})
    overrides[collection_id] = {"library_id": library_id, "manga_id": manga_id, "manga_name": manga_name, "filename": filename}
    user_data["collection_covers"] = overrides
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.delete("/api/collections/{collection_id}/cover")
def clear_collection_cover(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    user_data = auth.load_user_data(username)
    overrides = user_data.get("collection_covers", {})
    overrides.pop(collection_id, None)
    user_data["collection_covers"] = overrides
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.get("/api/tags")
def get_all_tags(request: Request):
    username = auth.get_current_user(request)
    perms = auth.resolve_permissions(username)
    blocked = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    data = load_app_data()
    all_tags = [t for t in data.get("all_tags", []) if t not in blocked]
    return JSONResponse({"tags": all_tags})


def load_admin(username: str = "admin") -> dict:
    return auth.load_user_data(username)
 
def save_admin(data: dict, username: str = "admin"):
    auth.save_user_data(username, data)
    

@app.get("/api/admin/status")
def get_admin_status(request: Request):
    username = auth.get_current_user(request)
    return JSONResponse(auth.load_user_data(username))

@app.post("/api/admin/debug-log")
async def save_debug_log(request: Request):
    """The reader's debug-log button: saves the device's last 5 minutes (sent
    in the body, see static/debug_log.js) and the server's (debug_log.py) as
    two txt files under {data_path}/debug_logs/. Any logged-in user, while
    debugging (2026-09-28: a non-admin account lost saves with no log)."""
    if not auth.get_current_user(request):
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    received = time.time()
    body = await request.json()
    sent = body.get("sent_at", 0) / 1000
    header = "\n".join([
        f"Exported by: {auth.get_current_user(request)}",
        f"Page: {body.get('page', '')}",
        f"Device user agent: {request.headers.get('user-agent', '')}",
        f"Server received: {debug_log.ts(received)}",
        f"Device sent:     {debug_log.ts(sent)}" if sent else "Device sent: unknown",
        # Includes the upload time, so it's an upper bound on the clock difference.
        f"Server clock minus device clock: {(received - sent) * 1000:+.0f}ms" if sent else "",
        "All times are UTC.",
        "",
    ])
    folder = os.path.join(get_data_path() or ".", "debug_logs")
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    device_name, server_name = f"{stamp}_device.txt", f"{stamp}_server.txt"
    with open(os.path.join(folder, device_name), "w", encoding="utf-8") as f:
        f.write(header + "\n" + body.get("log", ""))
    with open(os.path.join(folder, server_name), "w", encoding="utf-8") as f:
        f.write(header + "\n" + debug_log.dump() + "\n")
    return JSONResponse({"files": [device_name, server_name], "folder": folder})

@app.get("/api/manga/{library_id}/{manga_id}/covers")
def get_manga_covers(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    covers_dir = get_covers_dir()
    manga_covers_dir = os.path.join(covers_dir, str(library_id), manga["name"])
    if not os.path.exists(manga_covers_dir):
        return JSONResponse({"covers": []})
 
    extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
    all_files = os.listdir(manga_covers_dir)
    large_files = sorted(
        [f for f in all_files
         if os.path.splitext(f)[0].endswith('+')
         and os.path.splitext(f)[1].lower() in extensions],
        key=natural_sort_key
    )
 
    user_data = auth.load_user_data(username)
    selected  = user_data.get("covers", {}).get(str(library_id), {}).get(manga_id)
 
    covers = []
    for filename in large_files:
        name, ext = os.path.splitext(filename)
        small_name = name[:-1] + ext
        covers.append({
            "filename":    small_name,
            "url_large":   f"/covers/{library_id}/{quote(manga['name'])}/{quote(filename)}",
            "url_small":   f"/covers/{library_id}/{quote(manga['name'])}/{quote(small_name)}",
            "is_selected": small_name == selected or (selected is None and small_name == manga.get("cover")),
            # The image in the manga folder that deleting it also deletes.
            "folder_files": _cover_sources_in_folder(manga, small_name),
        })
    return JSONResponse({"covers": covers, "selected": selected or manga.get("cover")})


@app.post("/api/manga/{library_id}/{manga_id}/cover")
async def set_manga_cover(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    body = await request.json()
    filename = body.get("filename", "").strip()
    if not filename:
        return JSONResponse({"ok": False, "error": "No filename provided"}, status_code=400)
    user_data = auth.load_user_data(username)
    if "covers" not in user_data:
        user_data["covers"] = {}
    if str(library_id) not in user_data["covers"]:
        user_data["covers"][str(library_id)] = {}
    user_data["covers"][str(library_id)][manga_id] = filename
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})


@app.post("/api/manga/{library_id}/{manga_id}/covers/delete")
async def delete_manga_cover(request: Request, library_id: int, manga_id: str):
    """
    Delete one cover file (small + large '+' variant) from a manga's covers
    directory — for pruning wrong covers pulled in by the metadata fetch.
    Admin or metadata-fetch-permitted users only: the files are shared by
    every user. Cleans up every reference: the manga's default cover falls
    back to another remaining cover, and any per-user override pointing at
    the deleted file is removed so those users fall back to the default.
    """
    username = auth.get_current_user(request)
    perms = auth.resolve_permissions(username)
    if not (perms.get("is_admin") or perms.get("metadata_fetch")):
        return JSONResponse({"error": "Not permitted"}, status_code=403)
    body = await request.json()
    filename = os.path.basename(body.get("filename", "").strip())
    if not filename:
        return JSONResponse({"ok": False, "error": "No filename provided"}, status_code=400)

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    manga_covers_dir = os.path.join(get_covers_dir(), str(library_id), manga["name"])
    name, ext = os.path.splitext(filename)
    small_path = os.path.join(manga_covers_dir, filename)
    large_path = os.path.join(manga_covers_dir, f"{name}+{ext}")
    if not os.path.exists(small_path) and not os.path.exists(large_path):
        return JSONResponse({"ok": False, "error": "Cover not found"}, status_code=404)

    # The image in the manga's folder it was made from (a fetched cover or
    # any cover image there) goes too, or the next scan would bring it back.
    # Admins only: it deletes a file from the library itself.
    data_changed = False
    sources = _cover_sources_in_folder(manga, filename)
    if sources:
        if not perms.get("is_admin"):
            return JSONResponse({"ok": False, "error": "Only an admin can delete a cover saved in the manga folder."}, status_code=403)
        folder = _cover_source_folder(manga)
        folder_mtime_before = os.path.getmtime(folder)
        for src in sources:
            try:
                os.remove(os.path.join(folder, src))
            except OSError as e:
                save_app_data(data)  # any source already deleted stays recorded as gone
                return JSONResponse({"ok": False, "error": f"Couldn't delete {src} from the manga folder: {e.strerror or e}"}, status_code=500)
            manga.get("cover_mtimes", {}).pop(src, None)
        _keep_folder_unchanged(manga, folder, folder_mtime_before)
        data_changed = True

    for p in (small_path, large_path):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass

    # Default cover pointed here → fall back to the first remaining cover.
    if manga.get("cover") == filename:
        data_changed = True
        extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif'}
        remaining_large = sorted(
            (f for f in os.listdir(manga_covers_dir)
             if os.path.splitext(f)[0].endswith('+')
             and os.path.splitext(f)[1].lower() in extensions),
            key=natural_sort_key,
        )
        if remaining_large:
            rname, rext = os.path.splitext(remaining_large[0])
            manga["cover"] = rname[:-1] + rext
        else:
            manga["cover"] = None
    if data_changed:
        save_app_data(data)

    # Per-user overrides pointing at the deleted file → remove, falling back
    # to the manga default.
    for u in auth._load_users().get("users", []):
        ud = auth.load_user_data(u["username"])
        sel = ud.get("covers", {}).get(str(library_id), {})
        if sel.get(manga_id) == filename:
            del sel[manga_id]
            auth.save_user_data(u["username"], ud)

    return JSONResponse({"ok": True, "new_default": manga.get("cover")})

def rebuild_all_tags(data: dict) -> list:
    tags = set()
    covers_dir = get_covers_dir()
    if not covers_dir:
        return []
    for lib_id, lib_data in data.get("manga_data", {}).items():
        for manga in lib_data.get("mangas", []):
            dims = load_manga_dims(int(lib_id), manga["name"])
            for tag in dims.get("tags", []):
                tags.add(tag)
    return sorted(tags)

@app.post("/api/manga/{library_id}/{manga_id}/tags/add")
async def add_tag(library_id: int, manga_id: str, request: Request):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if not auth.resolve_permissions(username).get("tags"):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    tag = body.get("tag", "").strip()
    if not tag:
        return JSONResponse({"ok": False, "error": "Empty tag"}, status_code=400)
    perms = auth.resolve_permissions(username)
    if not perms.get("is_admin") and tag in perms.get("blocked_tags", []):
        return JSONResponse({"ok": False, "error": "Empty tag"}, status_code=400)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    # One-time migration for a manga that predates manual/fetched tracking:
    # seed manual_tags from whatever's already there, the first time either
    # a manual add or a metadata fetch touches this manga's tags -- without
    # this, a manga's pre-existing tags would look "fetched" (unprotected)
    # to the very next metadata fetch and could be wiped out by it.
    if "manual_tags" not in dims:
        dims["manual_tags"] = list(dims.get("tags", []))
    if tag not in dims["tags"]:
        dims["tags"].append(tag)
    if tag not in dims["manual_tags"]:
        dims["manual_tags"].append(tag)
    save_manga_dims(library_id, manga["name"], dims)
    data["all_tags"] = rebuild_all_tags(data)
    save_app_data(data)
    return JSONResponse({"ok": True, "tags": dims["tags"], "all_tags": data["all_tags"]})

@app.post("/api/manga/{library_id}/{manga_id}/tags/remove")
async def remove_tags(library_id: int, manga_id: str, request: Request):
    username = auth.get_current_user(request)
    if not auth.resolve_permissions(username).get("tags"):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    tags_to_remove = body.get("tags", [])
    remove_globally = body.get("global", False)
    if not remove_globally and not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    data = load_app_data()

    if remove_globally:
        for lib_id, lib_data in data.get("manga_data", {}).items():
            for m in lib_data.get("mangas", []):
                dims = load_manga_dims(int(lib_id), m["name"])
                dims["tags"] = [t for t in dims.get("tags", []) if t not in tags_to_remove]
                dims["manual_tags"] = [t for t in dims.get("manual_tags", []) if t not in tags_to_remove]
                save_manga_dims(int(lib_id), m["name"], dims)
        data["all_tags"] = rebuild_all_tags(data)
    else:
        manga_data = data.get("manga_data", {}).get(str(library_id))
        if not manga_data:
            return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
        manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
        if not manga:
            return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
        dims = load_manga_dims(library_id, manga["name"])
        if auth.is_manga_blocked(username, dims.get("tags", [])):
            return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
        dims["tags"] = [t for t in dims.get("tags", []) if t not in tags_to_remove]
        dims["manual_tags"] = [t for t in dims.get("manual_tags", []) if t not in tags_to_remove]
        save_manga_dims(library_id, manga["name"], dims)

    save_app_data(data)
    return JSONResponse({"ok": True, "tags": dims.get("tags", []) if not remove_globally else [], "all_tags": data.get("all_tags", [])})

@app.get("/api/genres")
def get_all_genres():
    data = load_app_data()
    return JSONResponse({"genres": data.get("all_genres", [])})

def rebuild_all_genres(data: dict) -> list:
    genres = set()
    covers_dir = get_covers_dir()
    if not covers_dir:
        return []
    for lib_id, lib_data in data.get("manga_data", {}).items():
        for manga in lib_data.get("mangas", []):
            dims = load_manga_dims(int(lib_id), manga["name"])
            for genre in dims.get("genres", []):
                genres.add(genre)
    return sorted(genres)

@app.post("/api/manga/{library_id}/{manga_id}/genres/add")
async def add_genre(library_id: int, manga_id: str, request: Request):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if not auth.resolve_permissions(username).get("genres"):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    genre = body.get("genre", "").strip()
    if not genre:
        return JSONResponse({"ok": False, "error": "Empty genre"}, status_code=400)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    # See the matching comment in add_tag -- same one-time migration, same reason.
    if "manual_genres" not in dims:
        dims["manual_genres"] = list(dims.get("genres", []))
    if genre not in dims["genres"]:
        dims["genres"].append(genre)
    if genre not in dims["manual_genres"]:
        dims["manual_genres"].append(genre)
    save_manga_dims(library_id, manga["name"], dims)
    data["all_genres"] = rebuild_all_genres(data)
    save_app_data(data)
    return JSONResponse({"ok": True, "genres": dims["genres"], "all_genres": data["all_genres"]})

@app.post("/api/manga/{library_id}/{manga_id}/genres/remove")
async def remove_genres(library_id: int, manga_id: str, request: Request):
    username = auth.get_current_user(request)
    if not auth.resolve_permissions(username).get("genres"):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    genres_to_remove = body.get("genres", [])
    remove_globally = body.get("global", False)
    if not remove_globally and not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    data = load_app_data()
    if remove_globally:
        for lib_id, lib_data in data.get("manga_data", {}).items():
            for m in lib_data.get("mangas", []):
                dims = load_manga_dims(int(lib_id), m["name"])
                dims["genres"] = [g for g in dims.get("genres", []) if g not in genres_to_remove]
                dims["manual_genres"] = [g for g in dims.get("manual_genres", []) if g not in genres_to_remove]
                save_manga_dims(int(lib_id), m["name"], dims)
        data["all_genres"] = rebuild_all_genres(data)
        save_app_data(data)
        return JSONResponse({"ok": True, "genres": [], "all_genres": data["all_genres"]})
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims["genres"] = [g for g in dims.get("genres", []) if g not in genres_to_remove]
    dims["manual_genres"] = [g for g in dims.get("manual_genres", []) if g not in genres_to_remove]
    save_manga_dims(library_id, manga["name"], dims)
    save_app_data(data)
    return JSONResponse({"ok": True, "genres": dims["genres"], "all_genres": data.get("all_genres", [])})

@app.post("/api/manga/{library_id}/{manga_id}/description")
async def save_description(library_id: int, manga_id: str, request: Request):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if not auth.resolve_permissions(username).get("description"):
        return JSONResponse({"ok": False, "error": "Permission denied"}, status_code=403)
    body = await request.json()
    description = body.get("description", "").strip()
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims["description"] = description
    # Written by hand: a metadata fetch only replaces it after the user
    # confirms in the Fetch Metadata popup, and the bulk fetch never does.
    dims["description_manual"] = bool(description)
    save_manga_dims(library_id, manga["name"], dims)
    return JSONResponse({"ok": True})

_INVALID_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

def _rename_manga_source(old_path: str, new_name: str) -> str:
    """
    Rename the manga's actual file/folder on disk to new_name. A case1 manga
    (single archive IS the manga, see classify_archive) is a FILE -- its own
    extension is preserved, only the stem changes. Every other case (case2/
    case3/loose/oneshot) is a FOLDER. Returns the new path.
    """
    parent = os.path.dirname(old_path)
    if os.path.isfile(old_path):
        ext = os.path.splitext(old_path)[1]
        new_path = os.path.join(parent, new_name + ext)
    else:
        new_path = os.path.join(parent, new_name)
    if os.path.exists(new_path):
        raise ValueError(f'A file or folder named "{new_name}" already exists there')
    os.rename(old_path, new_path)
    return new_path

def _remap_manga_identity_across_users(library_id: int, old_manga_id: str, new_manga_id: str,
                                        old_name: str, new_name: str, id_map: dict) -> None:
    """
    manga_id AND every chapter/volume id are derived from the manga's own
    name (see make_id()) and get recomputed fresh on every scan -- so
    renaming a manga (which a rescan is required to do correctly, see
    rename_manga_endpoint) hands back a completely different id for the
    manga itself and for every one of its chapters/volumes. Without this
    remap, a rename would silently orphan every user's reading history/
    favourites/bookmarks/reading-time for this exact manga -- indistin-
    guishable from having read nothing, the same class of bug the reading-
    time-on-delete question this feature shipped alongside was about.
    id_map is {old_chapter_or_volume_id: new_chapter_or_volume_id}.
    """
    lib_key = str(library_id)

    def _remap_chapter_map(chapters: dict) -> dict:
        return {id_map.get(cid, cid): v for cid, v in chapters.items()}

    for user in auth._load_users().get("users", []):
        username = user["username"]
        udata = auth.load_user_data(username)
        changed = False

        for fav in udata.get("favourites", []):
            if fav.get("library_id") == library_id and fav.get("manga_id") == old_manga_id:
                fav["manga_id"] = new_manga_id
                changed = True

        lib_history = udata.get("reading_history", {}).get(lib_key, {})
        if old_manga_id in lib_history:
            entry = lib_history.pop(old_manga_id)
            for field in ("last_chapter_id", "last_volume_id", "furthest_chapter", "furthest_volume"):
                if entry.get(field) in id_map:
                    entry[field] = id_map[entry[field]]
            entry["chapters"] = _remap_chapter_map(entry.get("chapters", {}))
            entry["manga_name"] = new_name
            lib_history[new_manga_id] = entry
            changed = True

        lib_covers = udata.get("covers", {}).get(lib_key, {})
        if old_manga_id in lib_covers:
            lib_covers[new_manga_id] = lib_covers.pop(old_manga_id)
            changed = True

        bm_key_old = f"{library_id}:{old_manga_id}"
        bookmarks = udata.get("bookmarks", {})
        if bm_key_old in bookmarks:
            bm_list = bookmarks.pop(bm_key_old)
            for bm in bm_list:
                for side in ("start", "end"):
                    pos = bm.get(side)
                    if pos and pos.get("chapterId") in id_map:
                        pos["chapterId"] = id_map[pos["chapterId"]]
            bookmarks[f"{library_id}:{new_manga_id}"] = bm_list
            changed = True

        for s in udata.get("reading_sessions", []):
            if s.get("library_id") == library_id and s.get("manga_name") == old_name:
                s["manga_name"] = new_name
                changed = True

        for coll in udata.get("collections", {}).values():
            coll_changed = False
            for m in coll.get("members", []):
                if m.get("library_id") == library_id and m.get("manga_id") == old_manga_id:
                    m["manga_id"] = new_manga_id
                    m["manga_name"] = new_name
                    coll_changed = True
            if coll_changed:
                _sync_collection_derived_fields(coll)
                changed = True

        if changed:
            auth.save_user_data(username, udata)

    shared = load_shared_collections()
    shared_changed = False
    for coll in shared.values():
        coll_changed = False
        for m in coll.get("members", []):
            if m.get("library_id") == library_id and m.get("manga_id") == old_manga_id:
                m["manga_id"] = new_manga_id
                m["manga_name"] = new_name
                coll_changed = True
        if coll_changed:
            _sync_collection_derived_fields(coll)
            shared_changed = True
    if shared_changed:
        save_shared_collections(shared)

@app.post("/api/manga/{library_id}/{manga_id}/rename")
async def rename_manga_endpoint(request: Request, library_id: int, manga_id: str):
    """
    Rename a manga AND its backing file/folder on disk (the name is taken
    from that folder's own basename at scan time, see _register_loose_manga/
    the case1/case2/case3 PASS 2 loop -- editing just the display name
    without touching the folder would just get silently overwritten by the
    next scan). Admin-only: unlike tags/genres/description this touches the
    real filesystem and, via the rescan below, every user's reading history
    for this manga -- not something to delegate to a permission flag.
    """
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if not auth.resolve_permissions(username).get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin access required"}, status_code=403)

    body = await request.json()
    new_name = (body.get("new_name") or "").strip()
    if not new_name:
        return JSONResponse({"ok": False, "error": "New name cannot be empty"}, status_code=400)
    if _INVALID_NAME_CHARS.search(new_name) or new_name in (".", ".."):
        return JSONResponse({"ok": False, "error": 'Name contains characters not allowed in a file/folder name (\\ / : * ? " < > |)'}, status_code=400)

    data = load_app_data()
    libraries = data.get("libraries", [])
    lib = next((l for l in libraries if l["id"] == library_id), None)
    if not lib:
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims_before = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims_before.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)

    old_name = manga["name"]
    old_path = manga.get("path", "")
    if new_name == old_name:
        return JSONResponse({"ok": False, "error": "That's already the current name"}, status_code=400)
    if not old_path or not os.path.exists(old_path):
        return JSONResponse({"ok": False, "error": "Source file/folder not found on disk"}, status_code=404)

    old_manga_id = manga["id"]

    # 1. Rename the actual source file/folder.
    try:
        _rename_manga_source(old_path, new_name)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    # 2. Rename the covers/dims folder to match -- carries dims.json (tags/
    #    genres/description/page-dims data) to the new location for free,
    #    since load_manga_dims/save_manga_dims key off manga NAME as a path
    #    segment, not off the (about to change) manga id.
    covers_dir = get_covers_dir()
    old_covers_path = os.path.join(covers_dir, str(library_id), old_name) if covers_dir else None
    new_covers_path = os.path.join(covers_dir, str(library_id), new_name) if covers_dir else None
    if old_covers_path and os.path.exists(old_covers_path):
        if new_covers_path and os.path.exists(new_covers_path):
            return JSONResponse({"ok": False, "error": "A covers folder for that name already exists -- rename aborted after the source rename; please check the library manually"}, status_code=409)
        os.rename(old_covers_path, new_covers_path)

    # Snapshot the OLD chapter/volume identity (ordered, with display names)
    # before rescanning, so the fresh ids the rescan produces can be matched
    # back to what they used to be.
    old_items = checkable_items_for_manga(dims_before)
    for it in old_items:
        _invalidate_stale_source_caches(it["source_path"])

    # 3. Rescan the whole library synchronously -- the only authoritative way
    #    to (re)compute manga_id/chapter_ids/volume_ids for the new name,
    #    exactly as scan_library's own per-case-type logic would (hand-
    #    deriving the same hash inputs here would be guessing at four
    #    different case-type conventions and risks silently drifting from
    #    what the next periodic rescan computes anyway).
    try:
        auto_organize_library_root(lib)
        # pending_extractions (archive/pdf files skipped this pass because
        # auto_extract is on) is discarded here on purpose -- this is a
        # narrow, synchronous rename-repair path, not a general library
        # scan; anything left pending just gets picked up by the next
        # regular scan/rescan like normal, no urgency to background-extract
        # from inside a rename request.
        mangas, comicinfo_changed, _pending = scan_library(lib)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Renamed on disk, but the rescan that regenerates its catalog entry failed: {e}. Run a manual Reload scan to finish."}, status_code=500)

    data = load_app_data()
    data["manga_data"][str(library_id)] = {"mangas": mangas, "last_scanned": datetime.now().isoformat()}
    if comicinfo_changed:
        data["all_tags"] = rebuild_all_tags(data)
        data["all_genres"] = rebuild_all_genres(data)

    new_manga = next((m for m in mangas if m["name"] == new_name), None)
    if not new_manga:
        save_app_data(data)
        return JSONResponse({"ok": False, "error": "Renamed on disk, but the manga could not be re-found after the rescan -- check the library manually."}, status_code=500)
    new_manga_id = new_manga["id"]

    dims_after = load_manga_dims(library_id, new_name)
    new_items = checkable_items_for_manga(dims_after)
    # Match old->new by display name (a pure rename doesn't reorder or
    # rename individual chapters/volumes, so this is reliable) -- ordinal
    # position first as a fast path, falling back to a name search for any
    # manga whose scan order isn't guaranteed identical.
    id_map = {}
    for i, old_it in enumerate(old_items):
        new_it = new_items[i] if i < len(new_items) and new_items[i]["item_name"] == old_it["item_name"] else None
        if new_it is None:
            new_it = next((n for n in new_items if n["item_name"] == old_it["item_name"]), None)
        if new_it:
            id_map[old_it["item_id"]] = new_it["item_id"]

    save_app_data(data)
    _remap_manga_identity_across_users(library_id, old_manga_id, new_manga_id, old_name, new_name, id_map)
    if any(os.path.exists(p) for p in (lib.get("paths") or [lib.get("path")]) if p):
        prune_stale_integrity_issues(library_id, mangas)

    return JSONResponse({"ok": True, "new_manga_id": new_manga_id, "new_name": new_name})

def _metadata_field_done(dims: dict, field: str) -> bool:
    """
    Whether a metadata field has already been fetched for this manga.

    Reads the per-field timestamps under dims["metadata_mtimes"]. For manga
    imported before per-field mtimes existed, the legacy single
    dims["metadata_mtime"] is treated as covering the three text fields it
    used to stamp (description/genres/tags) but NOT cover, which was always
    a separate, later addition.
    """
    if field in (dims.get("metadata_mtimes") or {}):
        return True
    if field == "description" and dims.get("description_manual"):
        return True  # written by hand: the bulk fetch leaves it alone
    if field in ("description", "genres", "tags") and dims.get("metadata_mtime"):
        return True
    return False


@app.get("/api/manga/{library_id}/{manga_id}/local-metadata")
def get_local_metadata(request: Request, library_id: int, manga_id: str):
    """
    Aggregated ComicInfo.xml data for this manga, shaped as a selectable
    candidate for the Fetch Metadata popup — same candidate shape
    resolve_field_value() already knows how to read (plain-string genres/tags),
    so it plugs into the existing apply-metadata endpoint with no changes there.
    """
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    perms = auth.resolve_permissions(username)
    if not (perms.get("is_admin") or perms.get("metadata_fetch")):
        return JSONResponse({"error": "Permission denied"}, status_code=403)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    found = find_comicinfo_for_manga(manga.get("path", ""), dims)
    if not found:
        return JSONResponse({"candidate": None})

    return JSONResponse({"candidate": {
        "source": "local",
        "title_romaji": "Local file (ComicInfo.xml)",
        "description": found["description"],
        "genres": found["genres"],
        "tags": found["tags"],
        "cover_url_medium": None,
    }})

def _preview_cover_url(url):
    """What the popup's <img> loads: a MangaDex cover through this server (a
    browser only gets MangaDex's verification page), any other as it is."""
    if metadata_fetch.is_mangadex_cover(url):
        return f"/api/metadata-cover?url={quote(url, safe='')}"
    return url

@app.get("/api/metadata-cover")
async def metadata_cover_preview(request: Request, url: str = ""):
    username = auth.get_current_user(request)
    perms = auth.resolve_permissions(username)
    if not (perms.get("is_admin") or perms.get("metadata_fetch")):
        return JSONResponse({"error": "Permission denied"}, status_code=403)
    if not metadata_fetch.is_mangadex_cover(url):
        return JSONResponse({"error": "Not a MangaDex cover"}, status_code=400)
    try:
        content, content_type = await metadata_fetch.download_mangadex_preview(url)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    return Response(content=content, media_type=content_type,
                    headers={"Cache-Control": "private, max-age=86400"})

@app.get("/api/manga/{library_id}/{manga_id}/search-metadata")
async def search_metadata_endpoint(request: Request, library_id: int, manga_id: str, q: str = "", provider: str = "anilist"):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    perms = auth.resolve_permissions(username)
    if not (perms.get("is_admin") or perms.get("metadata_fetch")):
        return JSONResponse({"error": "Permission denied"}, status_code=403)
    query = q.strip() or manga_id
    # Users without the 18+ permission never see 18+ titles in the results.
    allow_adult = bool(perms.get("is_admin") or perms.get("metadata_adult"))

    if provider in ("mangaupdates", "googlebooks", "openlibrary"):
        # The other sources (2026-10-08): MangaUpdates in manga libraries,
        # Google Books and Open Library in book libraries.
        try:
            if provider == "mangaupdates":
                results = await metadata_fetch.search_mangaupdates(query, per_page=8)
            elif provider == "googlebooks":
                results = await metadata_fetch.search_google_books(query, load_app_data_cached().get("google_books_api_key"))
            else:
                results = await metadata_fetch.search_openlibrary(query)
            if not allow_adult:
                results = [c for c in results if not metadata_fetch.is_adult_candidate(c)]
            scored = metadata_fetch.score_all_candidates(metadata_fetch.split_book_query(query)[0] if provider in ("googlebooks", "openlibrary") else query, results)
            if provider in ("googlebooks", "openlibrary"):
                scored = metadata_fetch.rank_book_candidates(scored)
            for c in scored:
                c["preview_cover_url"] = c.get("cover_url")
            return JSONResponse({"candidates": scored})
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    if provider == "mangadex":
        # A real, independent MangaDex candidate list for the popup's own
        # MangaDex section -- distinct from the AniList branch below, where
        # MangaDex is only ever consulted per-candidate for a cover preview,
        # never surfaced as its own set of results.
        try:
            results = await metadata_fetch.search_mangadex_manga(query, per_page=8, allow_adult=allow_adult)
            scored  = metadata_fetch.score_all_candidates(query, results)
            for c in scored:
                # MangaDex candidates already carry one resolution tier for
                # their cover -- no AniList cross-check needed here, unlike
                # the AniList branch's resolve_candidate_preview_cover below.
                c["preview_cover_url"] = _preview_cover_url(c.get("cover_url"))
            return JSONResponse({"candidates": scored})
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    try:
        results = await metadata_fetch.search_anilist_manga(query, per_page=8, allow_adult=allow_adult)
        scored  = metadata_fetch.score_all_candidates(query, results)

        # Resolve each candidate's actual preview cover the same way Apply will
        # pick one later (see resolve_best_cover) -- without this, the popup
        # always showed AniList's own thumbnail even when Apply would silently
        # swap in a wider MangaDex cover instead (AniList's covers are usually
        # under FETCHED_COVER_TARGET_WIDTH, so this isn't a rare edge case).
        # Run concurrently so 8 candidates' MangaDex lookups + image downloads
        # don't serialize into a slow search; one candidate's failure just
        # falls back to its plain AniList thumbnail rather than breaking the
        # rest (see the try/except below).
        async def resolve_candidate_preview_cover(candidate: dict) -> None:
            candidate["preview_cover_url"] = (
                candidate.get("cover_url_medium")
                or candidate.get("cover_url_large")
                or candidate.get("cover_url_extra_large")
            )
            try:
                mangadex_best = await metadata_fetch.find_mangadex_for_anilist(candidate)
                chosen_url, _ = await resolve_best_cover(candidate, mangadex_best)
                if chosen_url:
                    candidate["preview_cover_url"] = _preview_cover_url(chosen_url)
            except Exception:
                pass

        await asyncio.gather(*(resolve_candidate_preview_cover(c) for c in scored))

        return JSONResponse({"candidates": scored})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

async def _find_description_fallback(source: str, candidate: dict, title_fallback: str) -> dict | None:
    """
    Live-searches the *other* AniList/MangaDex provider for a counterpart to
    `candidate`, to use as a description-only fallback -- see the note in
    apply_metadata_endpoint on why this is scoped to just this one field.
    Local File candidates get no fallback search: "the other provider" only
    ever means AniList/MangaDex, matching how the user refers to providers.

    Asymmetric on purpose, mirroring the app's pre-existing anilist<->mangadex
    relationship: AniList candidates carry MangaDex's own links.al reference,
    so an AniList->MangaDex counterpart can be found by exact ID join
    (find_mangadex_for_anilist). There's no equivalent MangaDex->AniList link
    to join on, so that direction falls back to the same fuzzy best-title-match
    search this app already uses for any non-AniList-ID'd candidate elsewhere.
    """
    try:
        if source == "anilist":
            return await metadata_fetch.find_mangadex_for_anilist(candidate)
        if source == "mangadex":
            title = (
                candidate.get("title_english")
                or candidate.get("title_romaji")
                or candidate.get("title_native")
                or title_fallback
            )
            al_results = await metadata_fetch.search_anilist_manga(title)
            return metadata_fetch.best_match(title, al_results)
    except Exception:
        pass
    return None

@app.post("/api/manga/{library_id}/{manga_id}/apply-metadata")
async def apply_metadata_endpoint(request: Request, library_id: int, manga_id: str):
    """
    Applies metadata from up to three independently-selected candidates at
    once -- one per source (local ComicInfo.xml, AniList, MangaDex) -- each
    carrying its own explicit field list, e.g. cover from AniList's pick and
    description/genres/tags from MangaDex's pick in one request. Each entry
    is resolved using ONLY its own candidate for genres/tags/cover (no
    automatic cross-provider filling there -- an invisible auto-fallback
    would just fight with what the user explicitly picked).

    description is the one exception, reinstated by request: if the selected
    candidate doesn't have a description, this endpoint automatically
    searches the *other* AniList/MangaDex provider for a counterpart and
    uses its description instead of leaving the field empty -- restoring
    the original single-select behavior's cross-provider fallback, but
    scoped to just this field now that every other field is explicit-only.
    See _find_description_fallback.
    """
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    perms = auth.resolve_permissions(username)
    if not (perms.get("is_admin") or perms.get("metadata_fetch")):
        return JSONResponse({"error": "Permission denied"}, status_code=403)
    body = await request.json()
    entries = body.get("entries", [])
    overwrite_manual_description = bool(body.get("overwrite_manual_description"))
    if not entries:
        return JSONResponse({"error": "Nothing selected"}, status_code=400)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    if auth.is_manga_blocked(username, load_manga_dims(library_id, manga["name"]).get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    try:
        for entry in entries:
            source    = entry.get("source")
            candidate = entry.get("candidate") or {}
            fields    = set(entry.get("fields") or [])
            if not candidate or not fields:
                continue

            # A hand-written description is replaced only after the user
            # confirmed it in the popup (see applyMetadata in the detail pages).
            hand_written = load_manga_dims(library_id, manga["name"]).get("description_manual")
            if "description" in fields and hand_written and not overwrite_manual_description:
                fields.discard("description")
            if "description" in fields:
                desc_fallback = None
                if not metadata_fetch.resolve_field_value(candidate, "description"):
                    desc_fallback = await _find_description_fallback(source, candidate, manga["name"])
                metadata_fetch.apply_resolved_metadata(
                    library_id, manga["name"], candidate, desc_fallback, ["description"],
                    load_manga_dims, save_manga_dims,
                )

            other_text_fields = [f for f in fields if f in ("genres", "tags")]
            if other_text_fields:
                metadata_fetch.apply_resolved_metadata(
                    library_id, manga["name"], candidate, None, other_text_fields,
                    load_manga_dims, save_manga_dims,
                )
            if "cover" in fields:
                # resolve_best_cover reads AniList-shaped and MangaDex-shaped
                # candidates from different keys (cover_url_extra_large/large/
                # medium vs. cover_url) -- routing this entry's candidate into
                # the matching slot (and leaving the other None) reuses that
                # existing resolution logic for a single explicit source
                # instead of its usual "compare two sources, pick the bigger
                # image" role, since mutual exclusion already guarantees at
                # most one source ever has "cover" checked.
                # Every source but AniList carries a plain cover_url, read
                # from the MangaDex slot.
                anilist_candidate  = candidate if source == "anilist"  else None
                mangadex_candidate = candidate if source != "anilist" else None
                if await fetch_and_set_cover(library_id, manga, anilist_candidate, mangadex_candidate):
                    save_app_data(data)

        # Link the manga to the AniList/MangaDex entry it was matched with
        # and read the series' status now (see SERIES STATUS).
        link = {}
        for entry in entries:
            cand = entry.get("candidate") or {}
            if entry.get("source") == "anilist" and cand.get("anilist_id"):
                link["anilist"] = cand["anilist_id"]
            elif entry.get("source") == "mangadex" and cand.get("mangadex_id"):
                link["mangadex"] = cand["mangadex_id"]
                if cand.get("anilist_id_link"):
                    link.setdefault("anilist", cand["anilist_id_link"])
            elif entry.get("source") == "mangaupdates" and cand.get("mangaupdates_id"):
                link["mangaupdates"] = cand["mangaupdates_id"]
        if link:
            info = await metadata_fetch.fetch_series_status(link)
            dims = load_manga_dims(library_id, manga["name"])
            dims["series_link"] = link
            if info:
                _store_series_status(dims, info)
            else:
                dims.pop("series_status", None)
            save_manga_dims(library_id, manga["name"], dims)
            # The END rename touches the library: never while a scan runs
            # (the scan does it itself at its end then).
            if info and library_id not in _extraction_running and _scan_exec_lock.acquire(blocking=False):
                try:
                    if await asyncio.to_thread(_apply_series_end, library_id, manga, dims):
                        save_app_data(data)
                finally:
                    _scan_exec_lock.release()
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

async def _try_anilist_primary(name: str, manga_formats: set, novel_library: bool = False) -> tuple[dict | None, bool]:
    """
    Try to find a single, confident, manga-type-formatted AniList candidate
    for `name`. Returns (candidate_or_None, hit_rate_limit) -- the caller
    uses hit_rate_limit to flip its own anilist_enabled circuit breaker for
    the rest of a batch scan.

    A series often exists as both a manga and a light novel under the same
    name. Among the results whose name matches exactly, the library decides
    (2026-10-06, user's request): a library with "novel" in its name takes
    the novel, any other library the non-novel one, provided exactly one is
    left. A lone result goes through the same check (2026-10-13): it used to
    be taken as is, so a manga library could get the light novel, or another
    series with a similar name, whenever AniList returned only that one.
    """
    try:
        a_results = await metadata_fetch.search_anilist_manga(name, per_page=8)
        a_typed = [r for r in a_results if (r.get("format") or "").upper() in manga_formats]
        exact = [c for c in metadata_fetch.score_all_candidates(name, a_typed) if c["match_score"] >= 1.0]
        preferred = [c for c in exact if ((c.get("format") or "").upper() == "NOVEL") == novel_library]
        return (preferred[0] if len(preferred) == 1 else None), False
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code == 429:
            return None, True
        raise


async def _try_mangadex_primary(name: str) -> dict | None:
    """The single MangaDex candidate whose name matches `name` exactly, else
    None. Exact like AniList since 2026-10-14 (it took a near match, >= 0.85,
    which can be a spin-off with a similar name)."""
    md_results = await metadata_fetch.search_mangadex_manga(name)
    scored_md = metadata_fetch.score_all_candidates(name, md_results)
    exact = [c for c in scored_md if c["match_score"] >= 1.0]
    return exact[0] if len(exact) == 1 else None


async def _bulk_lookup(provider: str, name: str, manga_formats: set, novel_library: bool, state: dict) -> tuple:
    """The automatic fetch's search on one provider: ("found", candidate) when
    exactly one result's name matches `name` 100%, ("ambiguous", None) when two
    or more do, ("none", None) when none does. A novel library prefers novels,
    any other library the non-novel entries (AniList format / MangaUpdates
    type); MangaDex has comics only, so it's not used for novel libraries.
    AniList's rate limit switches AniList off for the rest of the run."""
    def one(lst):
        return ("found", lst[0]) if len(lst) == 1 else ("ambiguous", None) if lst else ("none", None)
    if provider == "anilist":
        if not state.get("anilist_enabled", True):
            return ("none", None)
        try:
            results = await metadata_fetch.search_anilist_manga(name, per_page=8)
        except httpx.HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 429:
                state["anilist_enabled"] = False
                return ("none", None)
            raise
        finally:
            await asyncio.sleep(0.7)
        typed = [r for r in results if (r.get("format") or "").upper() in manga_formats]
        exact = [c for c in typed if metadata_fetch.is_exact_name(name, c)]
        return one([c for c in exact if ((c.get("format") or "").upper() == "NOVEL") == novel_library])
    if provider == "mangadex":
        if novel_library:
            return ("none", None)
        results = await metadata_fetch.search_mangadex_manga(name)
        return one([c for c in results if metadata_fetch.is_exact_name(name, c)])
    if provider == "mangaupdates":
        results = await metadata_fetch.search_mangaupdates(name, per_page=8)
        await asyncio.sleep(0.5)
        exact = [c for c in results if metadata_fetch.is_exact_name(name, c, include_synonyms=True)]
        return one([c for c in exact if ((c.get("format") or "").lower() == "novel") == novel_library])
    return ("none", None)


@app.post("/api/libraries/{library_id}/scan-metadata")
async def scan_library_metadata(request: Request, library_id: int):
    username = auth.get_current_user(request)
    if not auth.resolve_permissions(username).get("is_admin"):
        return JSONResponse({"error": "Admin only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    data = load_app_data()
    # Which provider each field comes from (Settings -> Automatic fetch sources).
    # A manga is only fetched when every provider it uses has exactly ONE
    # result whose name matches 100%; two or more such results anywhere -> the
    # manga is skipped (counted as "ambiguous", left for the manual popup).
    # A provider without the manga (or without that field) hands the field to:
    #   only 2 providers ticked -> the other ticked one;
    #   all 3 ticked           -> the other one with more ticks, or on a tie the
    #                             one with more data (longer description, larger
    #                             cover, more genres/tags);
    #   only 1 ticked          -> whichever of the other two has more data.
    # (then, as a last resort, the provider not ticked at all.)
    this_lib = next((l for l in data.get("libraries", []) if l.get("id") == library_id), {})
    if _is_book_library(this_lib):
        return JSONResponse({"error": "This is a book library: the automatic fetch only knows the manga sources. Use Fetch metadata on each book (Google Books / Open Library)."}, status_code=400)
    sources = _metadata_sources(data)
    if not sources:
        return JSONResponse({"error": "Tick at least one box in Automatic fetch sources first."}, status_code=400)
    ticks = {p: sum(1 for v in sources.values() if v == p) for p in METADATA_PROVIDERS}
    data_mangas = data.get("manga_data", {}).get(str(library_id))
    if not data_mangas:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    mangas = data_mangas.get("mangas", [])
    manga_formats = set(metadata_fetch.ANILIST_MANGA_FORMATS)
    library = next((l for l in data.get("libraries", []) if l.get("id") == library_id), {})
    novel_library = "novel" in (library.get("name") or "").lower()
    state = {"anilist_enabled": True}
    auto_matched = skipped = no_match = ambiguous = errors = 0
    covers_changed = False

    def field_value(cand, field):
        if not cand:
            return None
        if field == "cover":
            return (cand.get("cover_url_extra_large") or cand.get("cover_url_large")
                    or cand.get("cover_url_medium") or cand.get("cover_url"))
        return metadata_fetch.resolve_field_value(cand, field)

    async def best_by_data(field, found):
        """The (provider, candidate) with the most data for this field."""
        if field == "cover":
            best, best_w = found[0], -1
            for p, c in found:
                try:
                    w = _image_width(await metadata_fetch.download_cover_image(field_value(c, field)))
                except Exception:
                    w = 0
                if w > best_w:
                    best, best_w = (p, c), w
            return best
        return max(found, key=lambda pc: len(field_value(pc[1], field) or ""))

    for manga in mangas:
        dims = load_manga_dims(library_id, manga["name"])
        pending = [f for f in metadata_fetch.METADATA_FIELDS if f in sources and not _metadata_field_done(dims, f)]
        if not pending:
            skipped += 1
            continue
        name = manga["name"]
        looked = {}

        async def get(p):
            if p not in looked:
                try:
                    looked[p] = await _bulk_lookup(p, name, manga_formats, novel_library, state)
                except Exception:
                    looked[p] = ("error", None)
            return looked[p]

        try:
            chosen, is_ambiguous = {}, False
            for f in pending:
                p = sources[f]
                st, c = await get(p)
                if st == "ambiguous":
                    is_ambiguous = True
                    break
                if st == "found" and field_value(c, f):
                    chosen[f] = (p, c)
                    continue
                others = [q for q in METADATA_PROVIDERS if q != p]
                ticked = [q for q in others if ticks[q]]
                unticked = [q for q in others if not ticks[q]]
                if len(ticked) == 2 and ticks[ticked[0]] != ticks[ticked[1]]:
                    tiers = [sorted(ticked, key=lambda q: -ticks[q])[:1], sorted(ticked, key=lambda q: -ticks[q])[1:]]
                elif ticked:
                    tiers = [ticked, unticked]
                else:
                    tiers = [others]
                for tier in tiers:
                    found = []
                    for q in tier:
                        st2, c2 = await get(q)
                        if st2 == "ambiguous":
                            is_ambiguous = True
                            break
                        if st2 == "found" and field_value(c2, f):
                            found.append((q, c2))
                    if is_ambiguous:
                        break
                    if found:
                        chosen[f] = found[0] if len(found) == 1 else await best_by_data(f, found)
                        break
                if is_ambiguous:
                    break
            if is_ambiguous:
                ambiguous += 1
                await asyncio.sleep(0.3)
                continue
            if not chosen:
                if any(v[0] == "error" for v in looked.values()):
                    errors += 1
                else:
                    no_match += 1
                await asyncio.sleep(0.3)
                continue

            values = {f: field_value(c, f) for f, (p, c) in chosen.items() if f != "cover"}
            stamp = list(values)
            if "cover" in chosen:
                p, c = chosen["cover"]
                if await fetch_and_set_cover(library_id, manga, c if p == "anilist" else None, c if p != "anilist" else None):
                    stamp.append("cover")
                    covers_changed = True
            if stamp:
                metadata_fetch.apply_field_values(library_id, name, values, stamp, load_manga_dims, save_manga_dims)
                auto_matched += 1
            else:
                no_match += 1
            await asyncio.sleep(0.3)
        except Exception:
            errors += 1
    if covers_changed:
        save_app_data(data)
    return JSONResponse({
        "auto_matched": auto_matched,
        "skipped": skipped,
        "no_match": no_match,
        "ambiguous": ambiguous,
        "errors": errors,
        "total": len(mangas),
    })

def _comicinfo_export_folders(library_id: int) -> list | None:
    """The library's manga that have a folder of their own (a whole manga
    stored as one archive has none), or None for an unknown library."""
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id))
    if manga_data is None:
        return None
    return [m for m in manga_data.get("mangas", []) if os.path.isdir(m.get("path", ""))]


def export_comicinfo_for_library(library_id: int, overwrite: bool) -> dict:
    """Writes each manga's title/description/genres/tags as ComicInfo.xml in
    its own folder (a backup: scans only fill empty fields from it). Records
    the file's date in dims.json (comicinfo_mtime) so scans don't re-read it,
    and the folder's new date in data.json so the folder doesn't look changed
    (which would rescan it and move it to the top of Last Updated). Call with
    _scan_exec_lock held."""
    data = load_app_data()
    mangas = data.get("manga_data", {}).get(str(library_id), {}).get("mangas", [])
    counts = {"saved": 0, "existing": 0, "no_folder": 0, "empty": 0, "failed": 0}
    first_error = ""
    data_changed = False
    for manga in mangas:
        folder = manga.get("path", "")
        if not os.path.isdir(folder):
            counts["no_folder"] += 1
            continue
        existing = comicinfo.find_in_folder(folder)
        if existing and not overwrite:
            counts["existing"] += 1
            continue
        dims = load_manga_dims(library_id, manga["name"])
        description = dims.get("description") or ""
        genres = dims.get("genres") or []
        tags = dims.get("tags") or []
        if not (description or genres or tags):
            counts["empty"] += 1
            continue
        target = existing or os.path.join(folder, "ComicInfo.xml")
        tmp = os.path.join(folder, ".ComicInfo.xml.kinsho-tmp")
        try:
            folder_mtime_before = os.path.getmtime(folder)
            with open(tmp, "wb") as f:
                f.write(comicinfo.build_comicinfo_xml(manga["name"], description, genres, tags))
            os.replace(tmp, target)
            dims["comicinfo_mtime"] = os.path.getmtime(target)
            save_manga_dims(library_id, manga["name"], dims)
            # Only when the folder was unchanged before writing: a real change
            # since the last scan must still be picked up by the next one.
            if manga.get("folder_mtime") == folder_mtime_before:
                manga["folder_mtime"] = os.path.getmtime(folder)
                data_changed = True
            counts["saved"] += 1
        except OSError as e:
            counts["failed"] += 1
            first_error = first_error or (e.strerror or str(e))
            try:
                os.remove(tmp)
            except OSError:
                pass
    if data_changed:
        save_app_data(data)
    print(f"[ComicInfo] Library {library_id} export: {counts}" + (f" first error: {first_error}" if first_error else ""))
    return {**counts, "error": first_error}


@app.get("/api/libraries/{library_id}/comicinfo-status")
def comicinfo_export_status(request: Request, library_id: int):
    username = auth.get_current_user(request)
    if not auth.resolve_permissions(username).get("is_admin"):
        return JSONResponse({"error": "Admin only"}, status_code=403)
    folders = _comicinfo_export_folders(library_id)
    if folders is None:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    existing = sum(1 for m in folders if comicinfo.find_in_folder(m["path"]))
    return JSONResponse({"folders": len(folders), "existing": existing})


@app.post("/api/libraries/{library_id}/export-comicinfo")
async def export_comicinfo(request: Request, library_id: int):
    username = auth.get_current_user(request)
    if not auth.resolve_permissions(username).get("is_admin"):
        return JSONResponse({"error": "Admin only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if _comicinfo_export_folders(library_id) is None:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if library_id in _extraction_running:
        return JSONResponse({"error": "Volumes are being extracted in this library -- try again when that's finished."}, status_code=409)
    if not _scan_exec_lock.acquire(blocking=False):
        return JSONResponse({"error": "A library scan is running -- try again when it's finished."}, status_code=409)
    try:
        result = await asyncio.to_thread(export_comicinfo_for_library, library_id, bool(body.get("overwrite")))
    finally:
        _scan_exec_lock.release()
    return JSONResponse(result)


@app.post("/api/settings/last-tab")
async def save_last_tab(request: Request):
    username = auth.get_current_user(request)
    body = await request.json()
    user_data = auth.load_user_data(username)
    user_data["last_tab"] = body.get("last_tab")
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.get("/api/manga/{library_id}/{manga_id}/bookmarks")
async def get_bookmarks(request: Request, library_id: int, manga_id: str):
    username  = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    key       = f"{library_id}:{manga_id}"
    bookmarks = user_data.get("bookmarks", {}).get(key, [])
    # updated: when this list was last saved (UTC ISO, null for lists saved before 2026-11-12). The Android app keeps its own copy of a
    # downloaded manga and keeps whichever side is newer.
    return JSONResponse({"bookmarks": bookmarks, "updated": (user_data.get("bookmarks_updated") or {}).get(key)})

@app.post("/api/manga/{library_id}/{manga_id}/bookmarks")
async def save_bookmarks(request: Request, library_id: int, manga_id: str):
    username  = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    key       = f"{library_id}:{manga_id}"
    if "bookmarks" not in user_data:
        user_data["bookmarks"] = {}
    user_data["bookmarks"][key] = body.get("bookmarks", [])
    user_data.setdefault("bookmarks_updated", {})[key] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/manga/{library_id}/{manga_id}/book-layout")
async def save_book_layout(request: Request, library_id: int, manga_id: str):
    """Two-page reading layout of one chapter/volume, shared by every user:
    {unit_id, blanks: [page index...] (a white page before that page; the page
    count = after the last), flips: {page index: "+"|"-"} (pairing shifted
    from that page)}. Empty lists remove it. Needs the page_pairing permission."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    if not auth.resolve_permissions(username).get("page_pairing"):
        return JSONResponse({"error": "No permission to save page pairing"}, status_code=403)
    manga = _lookup_manga(library_id, manga_id)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    body = await request.json()
    unit_id = str(body.get("unit_id", ""))
    dims = load_manga_dims(library_id, manga["name"])
    pages = _dims_page_counts(dims).get(unit_id)
    if not pages:
        return JSONResponse({"error": "Chapter/volume not found"}, status_code=404)
    try:
        blanks = sorted(int(b) for b in body.get("blanks") or [])
        flips = {str(int(k)): v for k, v in (body.get("flips") or {}).items()}
    except (TypeError, ValueError):
        return JSONResponse({"error": "Bad layout"}, status_code=400)
    if (len(blanks) > 500 or any(b < 0 or b > pages for b in blanks)
            or any(not 0 <= int(k) < pages or v not in ("+", "-") for k, v in flips.items())):
        return JSONResponse({"error": "Bad layout"}, status_code=400)
    layouts = dims.setdefault("book_layouts", {})
    if blanks or flips:
        layouts[unit_id] = {"blanks": blanks, "flips": flips, "pages": pages}
    else:
        layouts.pop(unit_id, None)
    save_manga_dims(library_id, manga["name"], dims)
    return JSONResponse({"ok": True})

@app.post("/api/settings/tab-order")
async def save_tab_order(request: Request):
    username  = auth.get_current_user(request)
    body      = await request.json()
    user_data = auth.load_user_data(username)
    user_data["tab_order"] = body.get("tab_order", [])
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/settings/reader")
async def save_reader_settings(request: Request):
    username   = auth.get_current_user(request)
    body       = await request.json()
    library_id = str(body.get("library_id", ""))
    if not library_id:
        return JSONResponse({"ok": False, "error": "Missing library_id"}, status_code=400)
    user_data    = auth.load_user_data(username)
    allowed_keys = {"mode", "padding", "direction", "stripWidth", "preloadRadius",
                     "canvasBufferEnabled", "canvasBufferMB", "twoPage", "pageCurl",
                     "keyScroll", "keyAuto", "ksSpeed", "ksFast", "ksAcc", "ksAccFast"}
    by_tab       = user_data.get("reader_settings_by_tab", {})
    current      = by_tab.get(library_id, {})
    for key in allowed_keys:
        if key in body:
            current[key] = body[key]
    by_tab[library_id] = current
    user_data["reader_settings_by_tab"] = by_tab
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

@app.post("/api/reading/progress")
async def save_reading_progress(request: Request):
    username = auth.get_current_user(request)
    if not username:
        # Used to answer 200 and save nothing, so the reader couldn't know.
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    body = await request.json()
    library_id  = str(body.get("library_id", ""))
    manga_id    = str(body.get("manga_id", ""))
    chapter_id  = body.get("chapter_id")
    page        = body.get("page", 0)
    completed_chapter_id = body.get("completed_chapter_id")
    # The spot at the top of the screen (2026-12-24): where Continue reading reopens. Absent (older app / reader) = cleared, so a
    # stale spot never outlives a newer page-only save.
    last_top = None
    try:
        if body.get("top_chapter_id") is not None and body.get("top_page") is not None:
            last_top = {"chapter_id": str(body["top_chapter_id"]), "page": max(0, int(body["top_page"])),
                        "frac": round(max(0.0, min(0.999, float(body.get("top_frac") or 0))), 4)}
    except (TypeError, ValueError):
        last_top = None

    if not library_id or not manga_id:
        return JSONResponse({"ok": False, "error": "Missing library_id or manga_id"}, status_code=400)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(library_id, {})
    manga = next((m for m in manga_data.get("mangas", []) if m["id"] == manga_id), None)
    manga_name = manga["name"] if manga else None
    dims = load_manga_dims_cached(int(library_id), manga["name"]) if manga else {}
    if manga and auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    is_volume_manga = (manga.get("manga_type") == "case2" or bool(dims.get("volumes"))) if manga else False
    source_name = None
    if manga and chapter_id:
        src = (dims.get("chapters", {}).get(chapter_id)
               or dims.get("volumes", {}).get(chapter_id))
        if src:
            source_name = src.get("name")

    user_data = auth.load_user_data(username)
    history = user_data.setdefault("reading_history", {})
    lib_history = history.setdefault(library_id, {})

    # saved_at: set only when the reader resends a save that failed earlier
    # (see the pending-saves queue in chapter_reader.html). Its completion
    # still counts, but its position is applied only if nothing newer was
    # saved since, so a late resend never moves Continue reading back.
    apply_position = True
    saved_at = body.get("saved_at")
    previous_read = (lib_history.get(manga_id) or {}).get("last_read")
    if saved_at and previous_read:
        try:
            sent = datetime.fromisoformat(str(saved_at).replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
            apply_position = sent > datetime.fromisoformat(previous_read)
        except ValueError:
            pass

    if is_volume_manga:
        entry = lib_history.setdefault(manga_id, {
            "manga_name":          None,
            "last_read":           None,
            "last_volume_id":      None,
            "last_volume_name":    None,
            "last_page":           0,
            "furthest_volume":     None,
            "furthest_volume_name": None,
            "chapters":            {},
        })
        if apply_position:
            entry["last_read"]        = datetime.now().isoformat()
            entry["last_volume_id"]   = chapter_id
            entry["last_page"]        = page
            if last_top: entry["last_top"] = last_top
            else: entry.pop("last_top", None)
            if source_name:
                entry["last_volume_name"] = source_name
            if chapter_id:
                ch_entry = entry["chapters"].setdefault(chapter_id, {})
                ch_entry["last_page"] = page
        if manga_name:
            entry["manga_name"] = manga_name

        if completed_chapter_id:
            completed_name = None
            src = dims.get("volumes", {}).get(completed_chapter_id)
            if src:
                completed_name = src.get("name")
            ch_entry = entry["chapters"].setdefault(completed_chapter_id, {})
            ch_entry["completed"] = True
            if completed_name:
                ch_entry["name"] = completed_name

            # Highest-position completed volume, NOT the length of an
            # unbroken run from the first volume -- this used to stop
            # (`break`) at the first not-completed volume it found walking
            # from the start, so starting mid-series (reading volume 8 of
            # 10 without ever touching 1-7) left this permanently None even
            # though volume 8 genuinely was completed. Walking the whole
            # list and keeping the last (== highest, since ordered
            # ascending) completed match handles gaps correctly.
            ordered_volumes = sorted(
                dims.get("volumes", {}).keys(),
                key=lambda vid: natural_sort_key(dims["volumes"][vid].get("name", vid))
            )
            furthest = None
            furthest_name = None
            for vid in ordered_volumes:
                if entry["chapters"].get(vid, {}).get("completed"):
                    furthest = vid
                    furthest_name = dims["volumes"][vid].get("name")
            entry["furthest_volume"]      = furthest
            entry["furthest_volume_name"] = furthest_name

    else:
        entry = lib_history.setdefault(manga_id, {
            "manga_name":            None,
            "last_read":             None,
            "last_chapter_id":       None,
            "last_chapter_name":     None,
            "last_page":             0,
            "furthest_chapter":      None,
            "furthest_chapter_name": None,
            "chapters":              {},
        })
        if apply_position:
            entry["last_read"]       = datetime.now().isoformat()
            entry["last_chapter_id"] = chapter_id
            entry["last_page"]       = page
            if last_top: entry["last_top"] = last_top
            else: entry.pop("last_top", None)
            if source_name:
                entry["last_chapter_name"] = source_name
        if manga_name:
            entry["manga_name"] = manga_name

        if completed_chapter_id:
            completed_name = None
            src = (dims.get("chapters", {}).get(completed_chapter_id)
                   or dims.get("volumes", {}).get(completed_chapter_id))
            if src:
                completed_name = src.get("name")
            ch_entry = entry["chapters"].setdefault(completed_chapter_id, {})
            ch_entry["completed"] = True
            if completed_name:
                ch_entry["name"] = completed_name

            # Highest-position completed chapter, NOT the length of an
            # unbroken run from the first chapter -- see the volumes branch
            # above for the full reasoning (same bug, same fix, mirrored).
            source_dict = dims.get("chapters") or dims.get("volumes", {})
            ordered_ids = sorted(
                source_dict.keys(),
                key=lambda cid: chapter_sort_key(source_dict[cid].get("name", cid))
            )
            furthest = None
            furthest_name = None
            for cid in ordered_ids:
                if entry["chapters"].get(cid, {}).get("completed"):
                    furthest = cid
                    furthest_name = source_dict[cid].get("name")
            entry["furthest_chapter"]      = furthest
            entry["furthest_chapter_name"] = furthest_name

    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True, "position_applied": apply_position})

@app.post("/api/manga/{library_id}/{manga_id}/mark-read")
async def bulk_mark_read(request: Request, library_id: int, manga_id: str):
    """
    Mark a batch of chapters/volumes as read/completed in one call -- the
    selection-mode "Check as Read" action on manga_detail.html/
    volume_detail.html. Deliberately does NOT touch last_read/last_chapter_id/
    last_page (the resume position / Last Read row ordering) the way a real
    reading session does -- this is a retroactive "sync my read status" action,
    not "I'm reading this right now", so it shouldn't move the user's actual
    resume point or reorder their Last Read list.
    """
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)

    body = await request.json()
    item_ids = body.get("item_ids") or []
    if not isinstance(item_ids, list) or not item_ids:
        return JSONResponse({"ok": False, "error": "No items given"}, status_code=400)
    item_ids = set(item_ids)

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    manga = next((m for m in manga_data.get("mangas", []) if m["id"] == manga_id), None)
    if not manga:
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    is_volume_manga = manga.get("manga_type") == "case2" or bool(dims.get("volumes"))
    source_dict = dims.get("volumes") if is_volume_manga else dims.get("chapters")
    source_dict = source_dict or {}

    user_data = auth.load_user_data(username)
    history = user_data.setdefault("reading_history", {})
    lib_history = history.setdefault(str(library_id), {})
    default_entry = (
        {
            "manga_name": manga["name"], "last_read": None,
            "last_volume_id": None, "last_volume_name": None, "last_page": 0,
            "furthest_volume": None, "furthest_volume_name": None, "chapters": {},
        } if is_volume_manga else
        {
            "manga_name": manga["name"], "last_read": None,
            "last_chapter_id": None, "last_chapter_name": None, "last_page": 0,
            "furthest_chapter": None, "furthest_chapter_name": None, "chapters": {},
        }
    )
    entry = lib_history.setdefault(manga_id, default_entry)
    if not entry.get("manga_name"):
        entry["manga_name"] = manga["name"]

    marked = []
    for item_id in item_ids:
        src = source_dict.get(item_id)
        if not src:
            continue  # not a real chapter/volume of this manga -- ignore silently
        ch_entry = entry["chapters"].setdefault(item_id, {})
        ch_entry["completed"] = True
        ch_entry["name"] = src.get("name", item_id)
        marked.append(item_id)

    # Recompute furthest_chapter/furthest_volume once, same "highest position
    # completed" convention save_reading_progress already uses (walks the
    # whole ordered list rather than stopping at the first gap, so marking a
    # later batch read while an earlier one is still unread doesn't get lost).
    ordered_ids = sorted(source_dict.keys(), key=lambda i: chapter_sort_key(source_dict[i].get("name", i)))
    furthest = None
    furthest_name = None
    for iid in ordered_ids:
        if entry["chapters"].get(iid, {}).get("completed"):
            furthest = iid
            furthest_name = source_dict[iid].get("name")
    if is_volume_manga:
        entry["furthest_volume"] = furthest
        entry["furthest_volume_name"] = furthest_name
    else:
        entry["furthest_chapter"] = furthest
        entry["furthest_chapter_name"] = furthest_name

    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True, "marked": marked})

@app.get("/api/reading/history/{library_id}")
def get_reading_history(request: Request, library_id: int):
    username  = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"history": []})
    user_data = auth.load_user_data(username)
    lib_history = user_data.get("reading_history", {}).get(str(library_id), {})

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    mangas_by_id = {m["id"]: m for m in manga_data.get("mangas", [])}

    result = []
    for manga_id, entry in lib_history.items():
        if not entry.get("last_read"):
            continue
        manga = mangas_by_id.get(manga_id)
        if not manga:
            continue

        dims = load_manga_dims_cached(library_id, manga["name"])
        if auth.is_manga_blocked(username, dims.get("tags", [])):
            continue
        is_volume_manga = is_volume_manga_type(manga, dims)

        if is_volume_manga:
            ordered = sorted(
                dims.get("volumes", {}).keys(),
                key=lambda vid: natural_sort_key(dims["volumes"][vid].get("name", vid))
            )
            furthest_vid = entry.get("furthest_volume")
            furthest_idx = ordered.index(furthest_vid) + 1 if furthest_vid and furthest_vid in ordered else 0
            total_chapters = len(ordered)
            furthest_cid = furthest_vid
        else:
            furthest_cid = entry.get("furthest_chapter")
            furthest_idx = 0
            if furthest_cid:
                ordered = sorted(
                    dims.get("chapters", {}).keys(),
                    key=lambda cid: chapter_sort_key(dims["chapters"][cid].get("name", cid))
                )
                if furthest_cid in ordered:
                    furthest_idx = ordered.index(furthest_cid) + 1
                total_chapters = len(ordered)
            else:
                total_chapters = len(dims.get("chapters", {}))

        result.append({
            "manga_id":             manga_id,
            "last_read":            entry.get("last_read"),
            "last_chapter_id":      entry.get("last_chapter_id"),
            "last_page":            entry.get("last_page", 0),
            "furthest_chapter":     furthest_cid,
            "furthest_chapter_idx": furthest_idx,
            "total_chapters":       total_chapters,
            # "X of Y chapters read" progress -- a plain count of chapters
            # actually marked completed, independent of furthest_chapter's
            # own "highest position reached" semantics (see
            # completed_chapter_count's own docstring for why they differ).
            "completed_count":      completed_chapter_count(entry),
            "progress":             tile_progress(manga, dims, entry),
        })

    result.sort(key=lambda x: x["last_read"] or "", reverse=True)
    return JSONResponse({"history": result})

@app.get("/api/category-list/{library_id}/{category}")
def get_category_list(
    request: Request,
    library_id: int,
    category: str,
    page: int = Query(default=1, ge=1),
    seed: Optional[int] = Query(default=None),
    # Comma-separated manga ids, in order -- the home page's row this
    # request was opened from (see app.js's goMore()), so the top of page
    # 1 matches exactly what was just visible there instead of a second,
    # independently-shuffled selection. Only ever sent on the initial
    # load from "View more"; manual pagination/reshuffle omit it.
    pinned: Optional[str] = Query(default=None),
    # How many columns the requesting client's .manga-grid is currently
    # rendering -- same purpose as get_mangas()'s own `columns` param
    # above: round the per-page count up to a full row so a page never
    # ends on a dangling partial row. Omitted (or invalid) falls back to
    # the unrounded flat 50, exactly as before.
    columns: Optional[int] = Query(default=None, ge=1),
):
    if category not in ("favourites", "last-read", "random"):
        return JSONResponse({"error": "Invalid category"}, status_code=400)

    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    raw_mangas = manga_data.get("mangas", [])
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})

    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []

    mangas_by_id = {}
    for manga in raw_mangas:
        dims = _load_dims_or_flag_for_repair(library_id, manga["name"])
        if dims is None:
            continue  # corrupted -- hidden until the triggered repair rescan fixes it
        if blocked_tags and any(t in blocked_tags for t in dims.get("tags", [])):
            continue
        m = dict(manga)
        cover = user_covers.get(m["id"]) or m.get("cover")
        if cover:
            cover_filename = os.path.basename(cover)
            m["cover_url"], _ = _cover_urls_for(library_id, m["name"], cover_filename)
        else:
            m["cover_url"] = None
        mangas_by_id[m["id"]] = m

    lib_history = user_data.get("reading_history", {}).get(str(library_id), {})

    if category == "favourites":
        favourite_ids = [
            f["manga_id"] for f in user_data.get("favourites", [])
            if f.get("library_id") == library_id and f["manga_id"] in mangas_by_id
        ]
        rng = random.Random(seed) if seed is not None else random
        rng.shuffle(favourite_ids)
        ordered_ids = favourite_ids

    elif category == "last-read":
        history_entries = [
            (manga_id, entry) for manga_id, entry in lib_history.items()
            if entry.get("last_read") and manga_id in mangas_by_id
        ]
        history_entries.sort(key=lambda x: x[1]["last_read"], reverse=True)
        ordered_ids = [manga_id for manga_id, _ in history_entries]

    else:  # random
        all_ids = list(mangas_by_id.keys())
        rng = random.Random(seed) if seed is not None else random
        rng.shuffle(all_ids)
        ordered_ids = all_ids

    if pinned:
        ordered_id_set = set(ordered_ids)
        # Only ids that are still actually in this category (a favourite
        # removed, a manga deleted by a rescan, since the row was drawn)
        # get pinned -- anything else is silently dropped rather than
        # surfacing a manga that shouldn't be in this list at all.
        pinned_ids = [pid for pid in pinned.split(",") if pid in ordered_id_set]
        if pinned_ids:
            pinned_set = set(pinned_ids)
            rest_ids = [oid for oid in ordered_ids if oid not in pinned_set]
            ordered_ids = pinned_ids + rest_ids

    total = len(ordered_ids)
    per_page = _round_up_to_multiple(50, columns)
    offset = (page - 1) * per_page
    page_ids = ordered_ids[offset: offset + per_page]

    result = []
    for manga_id in page_ids:
        m = mangas_by_id[manga_id]
        entry = lib_history.get(manga_id)
        progress = 0
        if entry:
            progress = tile_progress(m, load_manga_dims_cached(library_id, m["name"]), entry)
        result.append({
            "id":          m["id"],
            "title":       m["name"],
            "path":        m["path"],
            "cover":       m["cover_url"],
            "chapters":    m.get("chapters"),
            "is_complete": m.get("is_complete", False),
            "manga_type":  m.get("manga_type", "loose"),
            "progress":    progress,
        })

    return JSONResponse({"mangas": result, "total": total, "page": page, "per_page": per_page})

@app.get("/api/reading/history/{library_id}/{manga_id}")
def get_manga_reading_history(request: Request, library_id: int, manga_id: str):
    username  = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    entry     = user_data.get("reading_history", {}).get(str(library_id), {}).get(manga_id, {})

    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    dims_for_check = load_manga_dims_cached(library_id, manga["name"]) if manga else {}
    is_volume_manga = (manga.get("manga_type") == "case2" or bool(dims_for_check.get("volumes"))) if manga else False

    completed_ids = [
        cid for cid, ch in entry.get("chapters", {}).items()
        if ch.get("completed")
    ]
    timing = _reading_timing_summary(dims_for_check, entry, is_volume_manga, completed_ids)
    # last_read_at: the last position save as UTC ISO (last_read is the server's local time), null if never read. The Android app compares
    # it with its own copy of a downloaded manga (newest wins).
    last_read_at = None
    if entry.get("last_read"):
        try:
            last_read_at = datetime.fromisoformat(entry["last_read"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass

    if is_volume_manga:
        # Pages read per volume for the detail page's bars: a finished volume
        # whole, an unfinished one up to its saved page (last_page counts from
        # 0, so the last page of 199 is 198: it used to show "198/199", and a
        # volume finished but saved at page 0 showed no bar at all).
        vol_dims = dims_for_check.get("volumes") or {}
        volume_pages = {}
        for cid, ch in entry.get("chapters", {}).items():
            total = len((vol_dims.get(cid) or {}).get("pages") or [])
            if ch.get("completed") and total:
                volume_pages[cid] = total
            elif ch.get("last_page", 0) > 0:
                volume_pages[cid] = min(ch["last_page"] + 1, total) if total else ch["last_page"] + 1
        return JSONResponse({
            "completed_volume_ids": completed_ids,
            "last_volume_id":       entry.get("last_volume_id"),
            "last_page":            entry.get("last_page", 0),
            "last_top":             entry.get("last_top"),
            "last_read_at":         last_read_at,
            "volume_pages":         volume_pages,
            **timing,
        })
    else:
        return JSONResponse({
            "completed_chapter_ids": completed_ids,
            "last_chapter_id":       entry.get("last_chapter_id"),
            "last_page":             entry.get("last_page", 0),
            "last_top":              entry.get("last_top"),
            "last_read_at":          last_read_at,
            **timing,
        })

# ── AVERAGE READING TIME PER CHAPTER/VOLUME (2026-09-25) ──
# The reader times each page while it's at the reading position and posts a
# chapter's page times once the user moves on from its last page. Per user,
# per manga (reading_history entry):
#   avg_times: {chapter_or_volume_id: seconds}, updated (previous + latest) / 2
#   page_time: {"total": seconds, "pages": n}, the manga's running page average
# Rules (the user's spec): a read counts only if ~all pages were timed; a
# read where more than half the judged pages took under 5s (a spread: 10s)
# was flipped through and is discarded (2026-10-21: it used to be "30% under
# half the page average", which locked a manga's average to its slow first
# volumes and rejected every faster one after them); a fast page in a counted
# read still counts with its own time; a page the idle pause (or screen lock /
# backgrounding) hit counts as exactly the page average in the chapter total
# and never feeds the page average. The reader only posts reads that started
# on the first page and went through in order, not through a bookmark (see
# the read in progress below).
READ_TIME_MIN_COVERAGE   = 0.9
READ_TIME_SKIM_SECS      = 5
READ_TIME_MAX_SKIM_SHARE = 0.5
# A two-page spread joined into one image counts as two pages (user's rule,
# 2026-10-07): same test as the reader's two-page mode, at least this many
# times as wide for its height as the chapter/volume's most common page
# shape (shapes, not pixel widths: a high-resolution cover is one page).
SPREAD_WIDTH_FACTOR      = 1.75

def _page_weights(pages: list) -> list:
    """1 per page, 2 for a joined spread."""
    def shape(p):
        w, h = p.get("w") or 0, p.get("h") or 0
        return w / h if w and h else 0
    counts = {}
    for p in pages:
        r = round(shape(p) * 50) / 50
        if r:
            counts[r] = counts.get(r, 0) + 1
    common = max(counts, key=counts.get) if counts else 0
    return [2 if common and shape(p) >= common * SPREAD_WIDTH_FACTOR else 1 for p in pages]

def _reading_timing_summary(dims: dict, entry: dict, is_volume_manga: bool, completed_ids: list) -> dict:
    """Extra fields for the detail pages: the average reading time of a
    chapter/volume (mean of every timed one's own average), that times the
    read ones and times all of them, and where the last read page sits in
    the whole series (percent + that chapter/volume's name). Multiplying
    instead of summing the timed ones (2026-09-28) keeps "to where you are"
    right for series partly read before timing existed."""
    buckets = dims.get("volumes" if is_volume_manga else "chapters") or {}
    avg_times = {k: round(v) for k, v in (entry.get("avg_times") or {}).items() if k in buckets}
    completed = set(completed_ids)
    last_read = series_position(dims, entry, is_volume_manga)
    avg_unit = sum(avg_times.values()) / len(avg_times) if avg_times else None
    read_count = sum(1 for k in buckets if k in completed)
    return {
        "avg_times":          avg_times,
        "avg_unit_seconds":   round(avg_unit) if avg_unit else None,
        "avg_to_here_seconds": round(avg_unit * read_count) if avg_unit else None,
        "avg_series_seconds": round(avg_unit * len(buckets)) if avg_unit else None,
        "read_count":         read_count,
        "last_read":          last_read,
    }

# A read that started in one place and went on in another (2026-11-12): read on the web, then continued offline on the app, whose
# copy of the chapter has none of the web's page times (no sync yet) -- the user skims from the first page to where they were, so the
# app's times for those pages are tiny. Rules (the user's spec):
#  - the pages' times of the other device are merged in (the per-page maximum): from the read in progress the server holds
#    (reads) and from the half an overwrite of it kept aside (side_reads, see post_reads);
#  - a read that still opens with a run of skimmed pages (>= READ_TIME_PLACE_MIN pages and >= READ_TIME_PLACE_SHARE of the chapter)
#    was skimming to find the place: it never counts toward the average (the average comes from the first full read);
#  - a read that needed the other device's times (half and half) counts only when its total is within READ_TIME_HALF_TOLERANCE of
#    this manga's average per chapter/volume (the mean of the OTHER units' averages); no average yet, or too far off: not counted.
READ_TIME_PLACE_MIN       = 3
READ_TIME_PLACE_SHARE     = 0.15
READ_TIME_HALF_TOLERANCE  = 0.25
SIDE_READS_KEEP_DAYS      = 30

def _numeric_times(src) -> dict:
    """{page index: seconds} from a read state's t map (keys are strings)."""
    out = {}
    for k, v in (src or {}).items():
        try:
            i = int(k)
        except (TypeError, ValueError):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[i] = float(v)
    return out

def _stash_other_half(entry: dict, cid: str, old: dict, new: dict):
    """post_reads is about to replace `old` by `new`: pages that `old` really read (>= the skim time) and `new` only skimmed or never
    timed are the other device's half: kept aside for the chapter-time report."""
    old_t, new_t = _numeric_times(old.get("t")), _numeric_times(new.get("t"))
    extra = {i: v for i, v in old_t.items() if v >= READ_TIME_SKIM_SECS and new_t.get(i, 0.0) < READ_TIME_SKIM_SECS}
    if not extra:
        return
    side = entry.setdefault("side_reads", {})
    cur = side.setdefault(cid, {"t": {}})
    for i, v in extra.items():
        cur["t"][str(i)] = max(float(cur["t"].get(str(i), 0)), v)
    cur["u"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    limit = (datetime.now(timezone.utc) - timedelta(days=SIDE_READS_KEEP_DAYS)).isoformat(timespec="seconds")
    for k in [k for k, v in side.items() if (v.get("u") or "") < limit]:
        side.pop(k, None)

def _mark_unit_completed(entry: dict, dims: dict, unit_id: str) -> None:
    """A full read of a chapter / volume (an accepted chapter-time report: read in order to its last page) also marks it
    read (user 2026-12-05: Capitalist Harem ch 3 was read to the end and timed, but never marked: the reader only marks a
    chapter once you are 2 pages into the next one, and it was reopened at the next chapter's first page). Same fields as
    save_reading_progress's completed_chapter_id."""
    is_vol = unit_id in (dims.get("volumes") or {}) and unit_id not in (dims.get("chapters") or {})
    bucket = (dims.get("volumes") if is_vol else dims.get("chapters")) or {}
    if unit_id not in bucket:
        return
    ch = entry.setdefault("chapters", {}).setdefault(unit_id, {})
    if ch.get("completed"):
        return
    ch["completed"] = True
    ch["name"] = bucket[unit_id].get("name") or ch.get("name")
    key = (lambda u: natural_sort_key(bucket[u].get("name", u))) if is_vol else (lambda u: chapter_sort_key(bucket[u].get("name", u)))
    furthest = None
    for u in sorted(bucket, key=key):
        if entry["chapters"].get(u, {}).get("completed"):
            furthest = u
    f_key = "furthest_volume" if is_vol else "furthest_chapter"
    entry[f_key] = furthest
    entry[f_key + "_name"] = bucket[furthest].get("name") if furthest else None


@app.post("/api/reading/chapter-time")
async def post_chapter_time(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    try:
        library_id = int(body.get("library_id"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Bad library_id"}, status_code=400)
    manga_id = body.get("manga_id")
    unit_id = body.get("chapter_id")
    times = body.get("times")
    paused = {int(i) for i in (body.get("paused") or []) if isinstance(i, (int, float))}
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    manga = next((m for m in load_app_data_cached().get("manga_data", {}).get(str(library_id), {}).get("mangas", [])
                  if m.get("id") == manga_id), None)
    if not manga or not isinstance(times, list):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    unit = (dims.get("chapters") or {}).get(unit_id) or (dims.get("volumes") or {}).get(unit_id)
    if not unit or len(unit.get("pages") or []) != len(times):
        return JSONResponse({"ok": False, "reason": "page count mismatch"})

    n = len(times)
    user_data = auth.load_user_data(username)
    entry = user_data.get("reading_history", {}).get(str(library_id), {}).get(manga_id)
    if entry is None:
        return JSONResponse({"ok": False, "reason": "no reading history"})
    # The other device's page times (see "A read that started in one place" above): where this report skimmed or never timed a page
    # that the held read in progress / the half kept aside really read, take their time.
    times = list(times)
    held = (entry.get("reads") or {}).get(unit_id) or {}
    side = (entry.get("side_reads") or {}).get(unit_id) or {}
    other = {}
    for src in (held.get("t"), side.get("t")):
        for i, v in _numeric_times(src).items():
            if i < n:
                other[i] = max(other.get(i, 0.0), v)
    composite = False
    for i, v in other.items():
        mine = times[i] if isinstance(times[i], (int, float)) and not isinstance(times[i], bool) else None
        if v >= READ_TIME_SKIM_SECS and (mine is None or mine < READ_TIME_SKIM_SECS):
            times[i] = v
            paused.discard(i)
            composite = True
    for src in (held.get("p"), side.get("p")):
        for k in (src or {}):
            try:
                j = int(k)
            except (TypeError, ValueError):
                continue
            if 0 <= j < n and not isinstance(times[j], (int, float)):
                paused.add(j)
    side_used = bool((entry.get("side_reads") or {}).pop(unit_id, None))

    def _reject(reason, **more):
        if side_used:
            auth.save_user_data(username, user_data)       # the half kept aside is used up
        return JSONResponse({"ok": False, "reason": reason, **more})

    timed = [i for i in range(n) if i in paused or isinstance(times[i], (int, float))]
    if len(timed) < READ_TIME_MIN_COVERAGE * n:
        return _reject("incomplete", timed=len(timed), pages=n)
    # report_id: the reader resends a report whose answer it never got, so
    # one that already counted must not count twice.
    report_id = body.get("report_id")
    if report_id and report_id in entry.get("time_reports", []):
        return JSONResponse({"ok": True, "duplicate": True})
    page_time = entry.setdefault("page_time", {"total": 0.0, "pages": 0})
    page_avg = page_time["total"] / page_time["pages"] if page_time["pages"] else None
    judged = [i for i in timed if i not in paused]
    judged_times = [max(0.0, float(times[i])) for i in judged]
    weights = _page_weights(unit.get("pages") or [])  # a joined spread = 2 pages
    judged_weight = sum(weights[i] for i in judged)
    lead = 0                                                 # leading run of skimmed pages: the user was looking for their place
    for i in range(n):
        if i in judged and float(times[i]) < READ_TIME_SKIM_SECS * weights[i]:
            lead += weights[i]
        else:
            break
    if lead >= max(READ_TIME_PLACE_MIN, READ_TIME_PLACE_SHARE * sum(weights)):
        return _reject("place-finding", lead=lead, pages=n)
    if judged:
        fast = sum(weights[i] for i, t in zip(judged, judged_times) if t < READ_TIME_SKIM_SECS * weights[i])
        if fast > READ_TIME_MAX_SKIM_SHARE * judged_weight:
            return JSONResponse({"ok": False, "reason": "skimmed", "fast": fast, "judged": judged_weight})
    # Paused and untimed pages count as the page average (this chapter's own
    # mean during the warm-up, when there isn't one yet).
    fill = page_avg if page_avg else (sum(judged_times) / judged_weight if judged_weight else 0.0)
    chapter_secs = sum(judged_times) + sum(weights[i] for i in range(n) if i not in judged) * fill
    avg_times = entry.setdefault("avg_times", {})
    if composite:
        others = [v for k, v in avg_times.items() if k != unit_id and isinstance(v, (int, float)) and v > 0]
        if not others:
            return _reject("half-and-half: no average yet")
        mean = sum(others) / len(others)
        if abs(chapter_secs - mean) > READ_TIME_HALF_TOLERANCE * mean:
            return _reject("half-and-half: far from the average", seconds=round(chapter_secs), average=round(mean))
    prev = avg_times.get(unit_id)
    avg_times[unit_id] = chapter_secs if prev is None else (prev + chapter_secs) / 2
    _mark_unit_completed(entry, dims, unit_id)
    page_time["total"] += sum(judged_times)
    page_time["pages"] += judged_weight
    if report_id:
        entry["time_reports"] = (entry.get("time_reports", []) + [report_id])[-50:]
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True, "seconds": round(chapter_secs), "average": round(avg_times[unit_id])})

# ── READ IN PROGRESS (2026-10-21) ──
# The page times of each chapter/volume being read, kept on the server so a
# read continues on another device (they used to live only in the device's
# localStorage, for 7 days). Per user, per manga (reading_history entry):
#   reads: {chapter_or_volume_id: state}
# state is the reader's own (page times, paused pages, how far it was read in
# order, whether it started on the first page or through a bookmark...): the
# server only stores it. The reader sends the states it changed every few
# seconds (null = that read is over) and, on open, takes whichever copy, its
# own or the server's, was changed last.
READS_MAX_BYTES = 200_000

@app.get("/api/reading/reads/{library_id}/{manga_id}")
def get_reads(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"error": "Not logged in"}, status_code=401)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    entry = auth.load_user_data(username).get("reading_history", {}).get(str(library_id), {}).get(manga_id)
    return JSONResponse({"reads": (entry or {}).get("reads") or {}})

@app.post("/api/reading/reads")
async def post_reads(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    try:
        library_id = int(body.get("library_id"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Bad library_id"}, status_code=400)
    manga_id = body.get("manga_id")
    reads = body.get("reads")
    if not isinstance(reads, dict) or not all(v is None or isinstance(v, dict) for v in reads.values()):
        return JSONResponse({"ok": False, "error": "Bad reads"}, status_code=400)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    user_data = auth.load_user_data(username)
    entry = user_data.get("reading_history", {}).get(str(library_id), {}).get(manga_id)
    if entry is None:
        return JSONResponse({"ok": False, "reason": "no reading history"})
    stored = entry.setdefault("reads", {})
    for cid, state in reads.items():
        if state is None:
            stored.pop(cid, None)
        else:
            if isinstance(stored.get(cid), dict):
                _stash_other_half(entry, cid, stored[cid], state)       # what the overwritten copy really read goes aside
            stored[cid] = state
    if len(json.dumps(stored)) > READS_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "Too large"}, status_code=400)
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True})

# ── READING PACE (2026-09-29) ──
# The readers stop counting reading time (and mark the page paused) after a
# stretch without input: at least 90s, longer for slow reads (a book), from
# the user's own pace. Image readers use the page average (page_time above);
# the EPUB reader uses words per minute, kept per book like page_time:
#   wpm_time: {"words": n, "seconds": s}
# Each is pooled over every manga of the user's in that library for the
# library average, used before a manga/book has its own.
EPUB_PACE_MAX_WPM = 2000  # a report faster than this is flipping, not reading

def _pooled(entries, key: str, num: str, den: str, per: float = 1.0):
    n = sum((e.get(key) or {}).get(num, 0) for e in entries)
    d = sum((e.get(key) or {}).get(den, 0) for e in entries)
    return round(n / d * per, 2) if d else None

@app.get("/api/reading/pace/{library_id}/{manga_id}")
def get_reading_pace(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"error": "Not logged in"}, status_code=401)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    history = auth.load_user_data(username).get("reading_history", {}).get(str(library_id), {})
    entries = [e for e in history.values() if isinstance(e, dict)]
    entry = history.get(manga_id) if isinstance(history.get(manga_id), dict) else {}
    return JSONResponse({
        "page_avg":         _pooled([entry], "page_time", "total", "pages"),
        "library_page_avg": _pooled(entries, "page_time", "total", "pages"),
        "wpm":              _pooled([entry], "wpm_time", "words", "seconds", 60),
        "library_wpm":      _pooled(entries, "wpm_time", "words", "seconds", 60),
    })

@app.post("/api/reading/epub-pace")
async def post_epub_pace(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not logged in"}, status_code=401)
    body = await request.json()
    try:
        library_id = int(body.get("library_id"))
        words = float(body.get("words"))
        seconds = float(body.get("seconds"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Bad request"}, status_code=400)
    manga_id = body.get("manga_id")
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"ok": False, "error": "Library not found"}, status_code=404)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return JSONResponse({"ok": False, "error": "Manga not found"}, status_code=404)
    if words <= 0 or seconds <= 0 or words / seconds * 60 > EPUB_PACE_MAX_WPM:
        return JSONResponse({"ok": False, "reason": "implausible"})
    user_data = auth.load_user_data(username)
    entry = user_data.get("reading_history", {}).get(str(library_id), {}).get(manga_id)
    if entry is None:
        return JSONResponse({"ok": False, "reason": "no reading history"})
    report_id = body.get("report_id")
    if report_id and report_id in entry.get("time_reports", []):
        return JSONResponse({"ok": True, "duplicate": True})
    wpm_time = entry.setdefault("wpm_time", {"words": 0.0, "seconds": 0.0})
    wpm_time["words"] += words
    wpm_time["seconds"] += seconds
    if report_id:
        entry["time_reports"] = (entry.get("time_reports", []) + [report_id])[-50:]
    auth.save_user_data(username, user_data)
    return JSONResponse({"ok": True, "wpm": round(wpm_time["words"] / wpm_time["seconds"] * 60)})

@app.get("/settings")
def settings_page(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    return templates.TemplateResponse(request, "settings.html", {
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/search")
def search_page(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    return templates.TemplateResponse(request, "search_page.html", {
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/collections")
def collections_list_page(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    return templates.TemplateResponse(request, "collections_list.html", {
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/collection/{collection_id}")
def collection_detail_page(request: Request, collection_id: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    record, is_shared = _find_collection(username, collection_id)
    if record is not None:
        visible = _visible_members(username, record.get("members", []))
        if is_shared and not visible and not _can_edit_collection(username, is_shared):
            record = None
    if record is None:
        return RedirectResponse("/collections", status_code=302)
    return templates.TemplateResponse(request, "collection_detail.html", {
        "collection_id": collection_id,
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/")
def manga_list(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    data = load_app_data()
    admin = load_admin()
    libraries = data.get("libraries", [])
    tab_order = admin.get("tab_order", [])
    if tab_order:
        order_index = {lib_id: i for i, lib_id in enumerate(tab_order)}
        libraries = sorted(libraries, key=lambda l: order_index.get(l["id"], len(tab_order)))
    perms = auth.resolve_permissions(username)
    if not perms.get("is_admin"):
        lib_perms = perms.get("libraries", {})
        libraries = [l for l in libraries if lib_perms.get(str(l["id"]), True) is not False]
    user_data = auth.load_user_data(username)
    hidden_libraries = set(str(x) for x in user_data.get("hidden_libraries", []))
    if hidden_libraries:
        libraries = [l for l in libraries if str(l["id"]) not in hidden_libraries]
    return templates.TemplateResponse(request, "manga_list.html", {
        "libraries": libraries,
        "last_tab":  user_data.get("last_tab", None),
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/manga/{library_id}/{manga_id}")
def manga_detail(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    if not auth.can_access_library(username, library_id):
        return RedirectResponse("/", status_code=302)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    # One read reused for both checks below (this used to read dims.json
    # twice -- see load_manga_dims_cached's own comment for the rest of the
    # redundant reads this same navigation used to do).
    dims = load_manga_dims_cached(library_id, manga["name"]) if manga else {}
    if manga and auth.is_manga_blocked(username, dims.get("tags", [])):
        return RedirectResponse("/", status_code=302)
    manga_type = manga.get("manga_type", "loose") if manga else "loose"
    if manga_type == "oneshot":
        # Flat-scan oneshots have no detail page of their own -- they're
        # modeled as a manga with exactly one chapter (see
        # _register_oneshot_manga in scan_library), so clicking one from the
        # manga list goes straight into the reader on that chapter.
        chapter_id = make_id(manga["name"] + ":oneshot")
        return RedirectResponse(f"/manga/{library_id}/{manga_id}/chapter/{chapter_id}", status_code=302)
    if manga_type == "case2":
        template = "volume_detail.html"
    elif manga_type == "loose":
        template = "volume_detail.html" if dims.get("volumes") else "manga_detail.html"
    else:
        template = "manga_detail.html"
    return templates.TemplateResponse(request, template, {
        "library_id": library_id,
        "manga_id": manga_id,
        "theme_css": get_theme_css(username),
        "vue_src":   get_asset_urls()["vue_src"],
    })

@app.get("/manga/{library_id}/category/{category}")
def category_list_page(request: Request, library_id: int, category: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    if not auth.can_access_library(username, library_id):
        return RedirectResponse("/", status_code=302)
    if category not in ("favourites", "last-read", "random"):
        return RedirectResponse("/", status_code=302)
    titles = {
        "favourites": "Favourites",
        "last-read":  "Last Read",
        "random":     "Random",
    }
    return templates.TemplateResponse(request, "category_list.html", {
        "library_id":    library_id,
        "category":      category,
        "category_title": titles[category],
        "theme_css":     get_theme_css(username),
        "vue_src":       get_asset_urls()["vue_src"],
    })

@app.get("/manga/{library_id}/{manga_id}/chapter/{chapter_id}")
def chapter_reader(request: Request, library_id: int, manga_id: str, chapter_id: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    if not auth.can_access_library(username, library_id):
        return RedirectResponse("/", status_code=302)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return RedirectResponse("/", status_code=302)
    # Oneshots have no manga_detail page of their own to go back to (see the
    # redirect in manga_detail()) -- the reader's back button needs to know
    # that so it can go straight to the manga list instead of back to
    # /manga/{library_id}/{manga_id}, which would just redirect right back
    # into this exact same chapter.
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id))
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None) if manga_data else None
    is_oneshot = bool(manga and manga.get("manga_type") == "oneshot")

    # An EPUB chapter that parses opens in the EPUB text reader, like an
    # EPUB volume (see volume_reader).
    if manga:
        chapter = load_manga_dims_cached(library_id, manga["name"]).get("chapters", {}).get(chapter_id)
        if chapter and chapter.get("source") == "epub" and epub_reader.is_parseable(chapter["path"]):
            return templates.TemplateResponse(request, "epub_reader.html", {
                "library_id": library_id,
                "manga_id":   manga_id,
                "volume_id":  chapter_id,
                "theme_css":  get_theme_css(username),
                "dark_pages": bool(auth.load_user_data(username).get("dark_pages")),
            })

    return templates.TemplateResponse(request, "chapter_reader.html", {
        "library_id": library_id,
        "manga_id": manga_id,
        "chapter_id": chapter_id,
        "theme_css": get_theme_css(username),
        "is_oneshot": is_oneshot,
        "dark_pages": bool(auth.load_user_data(username).get("dark_pages")),
    })

@app.get("/api/manga/{library_id}/{manga_id}/chapters")
def get_chapters(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    chapters = [
        {"id": cid, "name": ch["name"], "path": ch["path"]}
        for cid, ch in dims.get("chapters", {}).items()
    ]
    chapters.sort(key=lambda c: chapter_sort_key(c["name"]))
    return JSONResponse({"chapters": chapters})


@app.get("/api/manga/{library_id}/{manga_id}/dims")
def get_manga_dims(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    # A flat max-age meant every reader could be looking at a rescanned
    # manga's stale page list/count for up to that whole window (or longer,
    # in practice, since browsers can hold onto a cached response well past
    # max-age without the tab ever having been reloaded) - the exact
    # "deleted a page, rescanned, still shows broken until a hard refresh"
    # symptom. Switched to a validator instead of a fixed window: an ETag
    # derived from the manga's own last-rescan timestamp (only ever changes
    # when scan_library actually rebuilt this manga's data - a plain
    # integrity Recheck alone never touches it, since Recheck was never
    # meant to change the page list either). "no-cache" (not "no-store")
    # still lets the browser cache the body, but forces it to send a
    # conditional request every time; a match is a bodyless 304, so a
    # reader gets exactly-fresh data on its very next normal load - no
    # arbitrary staleness window, and no manual hard-refresh needed.
    # Plus dims.json's own date: it also changes between scans (a two-page
    # layout saved from the reader, tags/description edits), and a stale 304
    # would keep the old one.
    dims_path = get_manga_dims_file(library_id, manga["name"])
    try:
        dims_mtime = os.path.getmtime(dims_path) if dims_path else 0
    except OSError:
        dims_mtime = 0
    etag = f'"{manga.get("last_updated", "")}-{dims_mtime}"'
    headers = {"Cache-Control": "private, no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(dims, headers=headers)

# ── VOLUME ROUTES (Case 2) ──

@app.get("/api/manga/{library_id}/{manga_id}/volumes")
def get_volumes(request: Request, library_id: int, manga_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    volumes = [
        {"id": vid, "name": v["name"], "path": v["path"], "cover_image": v.get("cover_image"), "total_pages": len(v.get("pages", []))}
        for vid, v in dims.get("volumes", {}).items()
    ]
    volumes.sort(key=lambda v: natural_sort_key(v["name"]))
    return JSONResponse({"volumes": volumes})

@app.get("/manga/{library_id}/{manga_id}/volume/{volume_id}")
def volume_reader(request: Request, library_id: int, manga_id: str, volume_id: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    if not auth.can_access_library(username, library_id):
        return RedirectResponse("/", status_code=302)
    if _is_manga_id_blocked(username, library_id, manga_id):
        return RedirectResponse("/", status_code=302)

    template_name = "chapter_reader.html"
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id))
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None) if manga_data else None
    if manga:
        dims = load_manga_dims_cached(library_id, manga["name"])
        volume = dims.get("volumes", {}).get(volume_id)
        # Real text rendering only for EPUBs that actually parse -- anything
        # else (ebooklib not installed, a corrupt file) falls straight
        # through to the existing image-based reader unchanged, since this
        # feature is purely additive, never a hard requirement.
        if volume and volume.get("source") == "epub" and epub_reader.is_parseable(volume["path"]):
            template_name = "epub_reader.html"

    return templates.TemplateResponse(request, template_name, {
        "library_id": library_id,
        "manga_id":   manga_id,
        "volume_id":  volume_id,
        "theme_css":  get_theme_css(username),
        "dark_pages": bool(auth.load_user_data(username).get("dark_pages")),
    })

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/pages")
def get_volume_pages(request: Request, library_id: int, manga_id: str, volume_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    volume = dims.get("volumes", {}).get(volume_id)
    if not volume:
        return JSONResponse({"error": "Volume not found"}, status_code=404)

    vol_type = volume.get("source", "archive")
    base_url = f"/api/manga/{library_id}/{manga_id}/volume/{volume_id}/page"

    if vol_type == "archive":
        arc = open_archive(volume["path"])
        if arc is None:
            return JSONResponse({"error": "Cannot open archive"}, status_code=500)
        with arc:
            images = list_archive_images(arc)
        pages = [f"{base_url}/{i}" for i in range(len(images))]
    elif vol_type == "pdf":
        if not PDF_SUPPORT:
            return JSONResponse({"error": "PDF support not installed"}, status_code=500)
        try:
            doc = pymupdf.open(volume["path"])
            page_count = len(doc)
            doc.close()
        except Exception as e:
            print(f"[PDF] Failed to open {volume['path']}: {e}")
            return JSONResponse({"error": "Cannot open PDF"}, status_code=500)
        pages = [f"{base_url}/{i}" for i in range(page_count)]
    elif vol_type == "epub":
        image_list = get_epub_image_list(volume["path"])
        pages = [f"{base_url}/{i}" for i in range(len(image_list))]
    elif vol_type == "loose":
        try:
            files = sorted(
                [f for f in os.listdir(volume["path"])
                 if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                key=natural_sort_key
            )
        except Exception:
            files = []
        pages = [f"{base_url}/{i}" for i in range(len(files))]
    else:
        pages = []

    return JSONResponse({"pages": pages, "count": len(pages)})

async def abort_if_disconnected(request: Request):
    """
    Cheap early-exit for a page request whose client has already given up by
    the time this dependency resolves. Runs on the event loop, before the
    sync page-serving handlers below get dispatched into Starlette's
    threadpool -- so a request that's already abandoned (e.g. part of
    manga_detail.html/volume_detail.html's background reader-page preload,
    for a manga the user has since navigated away from) doesn't waste a
    threadpool slot reading/decoding a page image nobody's waiting for
    anymore. This is the server-side half of that preload's own cleanup --
    see cancelBackgroundPreloads() in those templates for the client side.

    Deliberately doesn't attempt to interrupt work already in progress once
    a handler has started reading a file/archive entry -- letting a
    single page read finish is simpler and safer than adding cancellation
    checks mid-read, and each read is small enough that it isn't worth it.
    """
    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail="Client disconnected")

def _serve_doc_page(library_id: int, manga: dict, unit_id: str, unit: dict, source: str,
                    page_index: int, scale: float, w: int = 0):
    """One page of a PDF/EPUB volume or chapter, as an image. w = the pixel width the screen wants (PDF only)."""
    if source == "pdf" and w > 0:
        width = _pdf_bucket(max(w, 1))
        img_bytes = _cached_pdf_page(unit["path"], page_index, width=width)
        if img_bytes is None:
            return JSONResponse({"error": "Failed to render PDF page"}, status_code=500)
        return Response(content=img_bytes, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=480"})
    if source == "pdf":
        # Clamp scale to valid presets
        scale = min(max(scale, 1.0), 2.0)
        # Check in-memory cache first (covers repeated requests and back-navigation)
        cache_key = (unit["path"], page_index, scale)
        if cache_key in _pdf_page_cache:
            return Response(
                content=_pdf_page_cache[cache_key],
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=480"},
            )
        thumbs_dir = get_thumbs_dir(library_id, manga["name"], unit_id)
        # Serve pre-rendered disk file at default scale, and warm the in-memory cache
        if thumbs_dir and abs(scale - 1.5) < 0.1:
            disk_path = os.path.join(thumbs_dir, f"p{page_index}.jpg")
            if os.path.exists(disk_path):
                with open(disk_path, "rb") as f:
                    img_bytes = f.read()
                if len(_pdf_page_cache) >= 128:
                    _pdf_page_cache.pop(next(iter(_pdf_page_cache)))
                _pdf_page_cache[cache_key] = img_bytes
                return Response(
                    content=img_bytes,
                    media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=480"},
                )
        # Render on demand at requested scale
        img_bytes = _cached_pdf_page(unit["path"], page_index, scale=scale)
        if img_bytes is None:
            return JSONResponse({"error": "Failed to render PDF page"}, status_code=500)
        return Response(
            content=img_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=480"},
        )

    elif source == "epub":
        image_list = get_epub_image_list(unit["path"])
        if page_index >= len(image_list):
            return JSONResponse({"error": "Page not found"}, status_code=404)
        img_bytes = _cached_epub_page(unit["path"], image_list[page_index])
        if img_bytes is None:
            return JSONResponse({"error": "Failed to read epub page"}, status_code=500)
        ext = os.path.splitext(image_list[page_index])[1].lower().lstrip('.')
        media_type = f"image/{ext}" if ext != 'jpg' else "image/jpeg"
        return Response(
            content=img_bytes, media_type=media_type,
            headers={"Cache-Control": "public, max-age=480"},
        )

    return JSONResponse({"error": "Unknown source type"}, status_code=500)

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/page/{filename_or_index}", dependencies=[Depends(abort_if_disconnected)])
def get_volume_page(request: Request, library_id: int, manga_id: str, volume_id: str, filename_or_index: str, scale: float = 1.5, w: int = 0):
    username = auth.get_opds_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    volume = dims.get("volumes", {}).get(volume_id)
    if not volume:
        return JSONResponse({"error": "Volume not found"}, status_code=404)

    vol_type = volume.get("source", "archive")

    if vol_type == "loose":
        try:
            files = sorted(
                [f for f in os.listdir(volume["path"])
                 if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                key=natural_sort_key
            )
        except Exception:
            return JSONResponse({"error": "Cannot list volume folder"}, status_code=500)
        if filename_or_index.isdigit():
            page_index = int(filename_or_index)
            if page_index >= len(files):
                return JSONResponse({"error": "Page not found"}, status_code=404)
            fname = files[page_index]
        else:
            fname = filename_or_index
            if fname not in files:
                return JSONResponse({"error": "Page not found"}, status_code=404)
        file_path = os.path.join(volume["path"], fname)
        ext = os.path.splitext(fname)[1].lower().lstrip('.')
        media_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}.get(ext, "image/jpeg")
        if not os.path.isfile(file_path):
            return JSONResponse({"error": "Failed to read page"}, status_code=500)
        # Never StreamingResponse(io.BytesIO(...)): iterating a BytesIO yields
        # it line by line (split on every \n byte), so a 3.7MB JPEG went out
        # as ~15,000 chunks, one thread-pool hop each: 4s per page, ~29s when
        # the reader loads 8 at once (measured 2026-09-29).
        return FileResponse(file_path, media_type=media_type,
                            headers={"Cache-Control": "public, max-age=480"})

    try:
        page_index = int(filename_or_index)
    except ValueError:
        return JSONResponse({"error": "Invalid page index"}, status_code=400)

    if vol_type == "archive":
        images = _cached_archive_image_list(volume["path"])
        if page_index >= len(images):
            return JSONResponse({"error": "Page not found"}, status_code=404)
        img_bytes = _cached_archive_page(volume["path"], images[page_index])
        if img_bytes is None:
            return JSONResponse({"error": "Failed to read page"}, status_code=500)
        ext = os.path.splitext(images[page_index])[1].lower().lstrip('.')
        media_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}.get(ext, "image/jpeg")
        return Response(
            content=img_bytes, media_type=media_type,
            headers={"Cache-Control": "public, max-age=480"},
        )

    elif vol_type in ("pdf", "epub"):
        return _serve_doc_page(library_id, manga, volume_id, volume, vol_type, page_index, scale, w)

    return JSONResponse({"error": "Unknown volume type"}, status_code=500)

# ── EPUB TEXT READER ROUTES ──
# Real chapter-text rendering for epub_reader.html, as opposed to the
# image-only page routes above (still used by the old image-strip reader,
# OPDS, and thumbnails). See epub_reader.py for the parsing/sanitization.

def _load_epub_volume(username: str, library_id: int, manga_id: str, volume_id: str):
    """Shared lookup for the three epub/* routes below. Returns (manga, volume)
    or a JSONResponse error to return directly."""
    if not auth.can_access_library(username, library_id):
        return None, None, JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return None, None, JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return None, None, JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return None, None, JSONResponse({"error": "Manga not found"}, status_code=404)
    volume = dims.get("volumes", {}).get(volume_id) or dims.get("chapters", {}).get(volume_id)
    if not volume or volume.get("source") != "epub":
        return None, None, JSONResponse({"error": "Volume not found"}, status_code=404)
    return manga, volume, None

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/epub/toc")
@app.get("/api/manga/{library_id}/{manga_id}/chapter/{volume_id}/epub/toc")
def get_epub_toc(request: Request, library_id: int, manga_id: str, volume_id: str):
    username = auth.get_opds_user(request)
    manga, volume, err = _load_epub_volume(username, library_id, manga_id, volume_id)
    if err:
        return err
    book = epub_reader.get_book(volume["path"])
    if book is None:
        return JSONResponse({"error": "Cannot open epub"}, status_code=500)
    spine_docs = epub_reader.build_reading_spine(book)
    toc = epub_reader.build_toc(book, spine_docs)
    return JSONResponse({"spine_count": len(spine_docs), "toc": toc})

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/epub/chapter/{spine_index:int}")
@app.get("/api/manga/{library_id}/{manga_id}/chapter/{volume_id}/epub/chapter/{spine_index:int}")
def get_epub_chapter(request: Request, library_id: int, manga_id: str, volume_id: str, spine_index: int):
    username = auth.get_opds_user(request)
    manga, volume, err = _load_epub_volume(username, library_id, manga_id, volume_id)
    if err:
        return err
    book = epub_reader.get_book(volume["path"])
    if book is None:
        return JSONResponse({"error": "Cannot open epub"}, status_code=500)
    spine_docs = epub_reader.build_reading_spine(book)
    kind = "chapter" if "/chapter/" + volume_id + "/" in request.url.path else "volume"
    asset_base_url = f"/api/manga/{library_id}/{manga_id}/{kind}/{volume_id}/epub/asset"
    chapter = epub_reader.render_chapter(book, spine_docs, spine_index, asset_base_url)
    if chapter is None:
        return JSONResponse({"error": "Page not found"}, status_code=404)
    return JSONResponse({
        "html": chapter["html"], "css": chapter["css"], "title": chapter["title"],
        "spine_index": spine_index, "spine_count": len(spine_docs),
    })

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/epub/asset/{path:path}")
@app.get("/api/manga/{library_id}/{manga_id}/chapter/{volume_id}/epub/asset/{path:path}")
def get_epub_asset(request: Request, library_id: int, manga_id: str, volume_id: str, path: str):
    username = auth.get_opds_user(request)
    manga, volume, err = _load_epub_volume(username, library_id, manga_id, volume_id)
    if err:
        return err
    book = epub_reader.get_book(volume["path"])
    if book is None:
        return JSONResponse({"error": "Cannot open epub"}, status_code=500)
    result = epub_reader.resolve_asset(book, path)
    if result is None:
        return JSONResponse({"error": "Asset not found"}, status_code=404)
    content, media_type = result
    return Response(
        content=content, media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400, immutable"},
    )

# ── ARCHIVE CHAPTER PAGE ROUTE (Case 1 & Case 3) ──

@app.get("/api/manga/{library_id}/{manga_id}/chapter/{chapter_id}/pages")
def get_chapter_pages(request: Request, library_id: int, manga_id: str, chapter_id: str):
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    chapter = dims.get("chapters", {}).get(chapter_id)
    if not chapter:
        return JSONResponse({"error": "Chapter not found"}, status_code=404)

    source = chapter.get("source")
    base_url = f"/api/manga/{library_id}/{manga_id}/chapter/{chapter_id}/page"

    if source in ("pdf", "epub"):
        count, _ = _opds_chapter_info(library_id, manga_id, chapter)
        pages = [f"{base_url}/{i}" for i in range(count)]
        return JSONResponse({"pages": pages, "count": len(pages)})
    if source == "archive":
        all_images = _cached_archive_image_list(chapter["path"])
        prefix = chapter.get("prefix", "")
        if prefix:
            images = [n for n in all_images if n.startswith(prefix)]
        else:
            images = all_images
        pages = [f"{base_url}/{i}" for i in range(len(images))]
        return JSONResponse({"pages": pages, "count": len(pages)})
    else:
        files = sorted(
            [f for f in os.listdir(chapter["path"])
             if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
            key=natural_sort_key
        )
        pages = [f"{base_url}/{fname}" for fname in files]
        return JSONResponse({"pages": pages, "count": len(pages)})

# OFFLINE DOWNLOAD: a chapter or volume as ONE stored ZIP (pages 0001.ext, 0002.ext...), for the Android app's
# tablet library. The pages come from the same page routes the readers use, so archives, loose folders, PDF and EPUB
# all work; the app keeps the result as a CBZ. Feature map: CLAUDE.md.
def _unit_zip_response(request: Request, library_id: int, manga_id: str, unit_id: str, volume: bool):
    kind_pages = get_volume_pages if volume else get_chapter_pages
    page_fn = get_volume_page if volume else get_chapter_page
    listing = kind_pages(request, library_id, manga_id, unit_id)
    if getattr(listing, "status_code", 200) != 200:
        return listing
    # ?raw=1 (the app since 2026-11-23): a PDF / EPUB / RAR / 7z unit goes as the ORIGINAL file, byte for byte. The app
    # reads those itself (PdfRenderer, its EPUB page, libarchive), so drawing every page again here only made it ~17x
    # bigger (a 10.7 MB scanned PDF became 180 MB of JPEGs). The listing call above already did the access checks.
    if request.query_params.get("raw") == "1":
        try:
            mdata = load_app_data().get("manga_data", {}).get(str(library_id)) or {}
            man = next((m for m in mdata.get("mangas", []) if m.get("id") == manga_id), None)
            unit = ((load_manga_dims_cached(library_id, man["name"]).get("volumes" if volume else "chapters") or {}).get(unit_id)) if man else None
            fpath = (unit or {}).get("path") or ""
            fext = os.path.splitext(fpath)[1].lower()
            if unit and unit.get("source", "archive") in ("pdf", "epub", "archive") and os.path.isfile(fpath)                     and fext in (".pdf", ".epub", ".cbr", ".rar", ".7z", ".cb7"):
                return FileResponse(fpath, media_type="application/octet-stream", headers={"X-Kinsho-Ext": fext})
        except Exception as e:
            print(f"[Download] raw file lookup failed, sending pages instead: {e}")
    count = json.loads(listing.body).get("count", 0)
    if not count:
        return JSONResponse({"error": "No pages"}, status_code=404)
    ext_of = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif"}

    class _Sink:
        # write-only, no seek/tell: zipfile then streams (data descriptors) and we can send each page as soon as
        # it is rendered. A 328-page PDF takes ~20 min to render; building the whole zip first made the app's
        # read timeout (5 min) fire before the first byte (2026-11-23).
        def __init__(self): self.parts = []
        def write(self, b):
            self.parts.append(bytes(b))
            return len(b)
        def flush(self): pass
        def take(self):
            out = b"".join(self.parts)
            self.parts = []
            return out

    def gen():
        sink = _Sink()
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            for i in range(count):
                r = page_fn(request, library_id, manga_id, unit_id, str(i), w=2200)       # a PDF page for the app's folder: sharp enough to zoom
                if getattr(r, "status_code", 200) != 200:
                    raise RuntimeError("Page %d failed" % i)                              # cuts the stream: the app sees a failed download
                if hasattr(r, "path"):
                    with open(r.path, "rb") as f:
                        data = f.read()
                else:
                    data = r.body
                z.writestr("%04d.%s" % (i + 1, ext_of.get(r.media_type, "jpg")), data)
                chunk = sink.take()
                if chunk:
                    yield chunk
        tail = sink.take()
        if tail:
            yield tail
    from fastapi.responses import StreamingResponse
    return StreamingResponse(gen(), media_type="application/zip", headers={"X-Page-Count": str(count)})

@app.get("/api/manga/{library_id}/{manga_id}/chapter/{chapter_id}/download")
def download_chapter(request: Request, library_id: int, manga_id: str, chapter_id: str):
    return _unit_zip_response(request, library_id, manga_id, chapter_id, False)

@app.get("/api/manga/{library_id}/{manga_id}/volume/{volume_id}/download")
def download_volume(request: Request, library_id: int, manga_id: str, volume_id: str):
    return _unit_zip_response(request, library_id, manga_id, volume_id, True)

# ── ERASE AN AREA IN LATER CHAPTERS (admin; reader cog -> "Erase area", 2026-12-05) ─────────────────────────────
# The reader sends the drawn rectangles in page pixels; each one (several pieces when it crosses page seams in long
# strip) becomes a reference image, and area_remove.process_units fills every match in the unit the selection
# starts in and in every later unit. Loose folders only (both live instances are 100% loose; PDF / EPUB / archives
# are counted as skipped). One job at a time, in a thread; changed pages are backed up under
# {data_path}/area_remove_backup/. Afterwards each changed unit's stored mtime follows its folder, so the reader's
# ?v= page URLs change (no stale browser cache) and the next scan sees nothing new. Feature map: CLAUDE.md.
_area_job_lock = threading.Lock()
_area_job: dict = {"running": False}


def _area_unit_pages(unit: dict) -> list:
    names = unit.get("filenames")
    if isinstance(names, list) and names:
        return names
    return area_remove.page_files(unit["path"])


def _area_job_run(library_id: int, manga: dict, is_volume: bool, unit_ids: list, refs: list, backup_root: str,
                  edge_pages=None):
    import area_remove as _ar
    changed_units = []
    try:
        dims = load_manga_dims(library_id, manga["name"])
        bucket = dims.get("volumes" if is_volume else "chapters") or {}
        root = os.path.normpath(manga.get("path") or "")
        # Consecutive folder units are searched as ONE strip (area_remove.process_units): the reader shows chapters
        # back to back and a logo often starts on a chapter's last page and ends on the next one's first page.
        # A unit that is not a folder of images breaks the strip (its pages aren't between the others on disk).
        runs, run = [], []
        for uid in unit_ids:
            unit = bucket.get(uid) or {}
            path = unit.get("path") or ""
            if unit.get("source") != "loose" or not os.path.isdir(path):
                with _area_job_lock:
                    _area_job["skipped_units"] += 1
                if run:
                    runs.append(run)
                    run = []
                continue
            run.append((uid, path, os.path.join(backup_root, os.path.basename(path) or "pages")))
        if run:
            runs.append(run)

        def on_page(uid, _ui):
            with _area_job_lock:
                _area_job["unit"] = (bucket.get(uid) or {}).get("name", uid)
                _area_job["pages_done"] += 1

        for run in runs:
            root_mtimes = {uid: os.path.getmtime(path) for uid, path, _b in run if os.path.normpath(path) == root}
            changed, _seen = _ar.process_units(run, refs, should_stop=lambda: _area_job.get("stop"), on_page=on_page,
                                               edge_pages=edge_pages)
            for uid, n in changed.items():
                if uid in root_mtimes:
                    path = next(p for u, p, _b in run if u == uid)
                    os.utime(path, (time.time(), root_mtimes[uid]))     # the manga folder itself: keep Last Updated
                changed_units.append(uid)
                with _area_job_lock:
                    _area_job["pages_changed"] += n
                    _area_job["units_changed"] += 1
            if _area_job.get("stop"):
                break
    except Exception as e:
        print(f"[AreaRemove] {manga.get('name')}: {e}")
        with _area_job_lock:
            _area_job["error"] = str(e)
    finally:
        try:
            if changed_units:
                fresh = load_manga_dims(library_id, manga["name"])
                fb = fresh.get("volumes" if is_volume else "chapters") or {}
                for uid in changed_units:
                    p = (fb.get(uid) or {}).get("path") or ""
                    if uid in fb and os.path.isdir(p):
                        fb[uid]["mtime"] = os.path.getmtime(p)
                save_manga_dims(library_id, manga["name"], fresh)
        except Exception as e:
            print(f"[AreaRemove] dims update failed: {e}")
        with _area_job_lock:
            _area_job["running"] = False
            _area_job["finished_at"] = time.time()
        print(f"[AreaRemove] {manga.get('name')}: {_area_job.get('pages_changed')} page(s) changed in "
              f"{_area_job.get('units_changed')} unit(s), backup {backup_root}")


@app.post("/api/admin/area-remove/{library_id}/{manga_id}")
async def area_remove_start(request: Request, library_id: int, manga_id: str):
    denied = auth.require_admin(request)
    if denied:
        return denied
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    body = await request.json()
    selections = body.get("selections") or []
    if not selections or not all(isinstance(s, list) and s for s in selections):
        return JSONResponse({"error": "Draw at least one area first."}, status_code=400)
    edge_pages = 2 if body.get("edges_only") else None     # the bar's "Only first & last 2 pages" switch
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id)) or {}
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    is_volume = is_volume_manga_type(manga, dims)
    bucket = dims.get("volumes" if is_volume else "chapters") or {}
    order = sorted(bucket.keys(), key=lambda k: unit_sort_key(bucket[k].get("name", k), is_volume))

    def build():
        refs, first = [], None
        for sel in selections:
            pieces = []
            for part in sel:
                uid = str(part.get("unit_id"))
                unit = bucket.get(uid)
                if not unit or unit.get("source") != "loose" or not os.path.isdir(unit.get("path") or ""):
                    raise ValueError("This chapter is not a folder of images: only those can be edited.")
                pages = _area_unit_pages(unit)
                idx = int(part.get("page_idx", -1))
                if not 0 <= idx < len(pages):
                    raise ValueError("Page not found.")
                with Image.open(os.path.join(unit["path"], pages[idx])) as im:
                    im.load()
                    pieces.append((im.copy(), (float(part["x"]), float(part["y"]), float(part["w"]), float(part["h"]))))
                pos = order.index(uid)
                first = pos if first is None else min(first, pos)
            refs.append(area_remove.build_reference(pieces))
        return refs, first

    try:
        refs, first = await run_in_threadpool(build)
    except (ValueError, KeyError, TypeError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    unit_ids = order[first:]
    total = 0
    for uid in unit_ids:
        u = bucket[uid]
        if u.get("source") == "loose" and os.path.isdir(u.get("path") or ""):
            npages = len(u.get("filenames") or u.get("pages") or [])
            total += min(npages, 2 * edge_pages) if edge_pages else npages
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", manga["name"])[:80]
    backup_root = os.path.join(get_data_path() or ".", "area_remove_backup", f"{stamp} {safe_name}")
    with _area_job_lock:
        if _area_job.get("running"):
            return JSONResponse({"error": "An erase is already running: wait for it to finish."}, status_code=409)
        _area_job.clear()
        _area_job.update({"running": True, "stop": False, "library_id": library_id, "manga_id": manga_id,
                          "manga": manga["name"], "unit": "", "units_total": len(unit_ids), "pages_total": total,
                          "pages_done": 0, "pages_changed": 0, "units_changed": 0, "skipped_units": 0,
                          "error": None, "started_at": time.time(), "backup": backup_root,
                          "edges_only": bool(edge_pages)})
    threading.Thread(target=_area_job_run, args=(library_id, manga, is_volume, unit_ids, refs, backup_root, edge_pages),
                     daemon=True, name="area-remove").start()
    return JSONResponse({"ok": True, "units": len(unit_ids), "pages": total})


# Preview + Save of the exact drawn areas (user 2026-12-05: "show it deleted right away; Save changes only that;
# Delete in all chapters is the other button"). Same fill as the search above (area_remove.fill_selection).
def _area_ctx(request: Request, library_id: int, manga_id: str):
    denied = auth.require_admin(request)
    if denied:
        return None, denied
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return None, JSONResponse({"error": "Library not found"}, status_code=404)
    manga_data = load_app_data().get("manga_data", {}).get(str(library_id)) or {}
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return None, JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return None, JSONResponse({"error": "Manga not found"}, status_code=404)
    is_volume = is_volume_manga_type(manga, dims)
    return (manga, dims.get("volumes" if is_volume else "chapters") or {}, is_volume), None


def _area_page_path(bucket: dict, part: dict) -> tuple:
    uid = str(part.get("unit_id"))
    unit = bucket.get(uid)
    if not unit or unit.get("source") != "loose" or not os.path.isdir(unit.get("path") or ""):
        raise ValueError("This chapter is not a folder of images: only those can be edited.")
    pages = _area_unit_pages(unit)
    idx = int(part.get("page_idx", -1))
    if not 0 <= idx < len(pages):
        raise ValueError("Page not found.")
    return uid, os.path.join(unit["path"], pages[idx])


def _area_rect(part: dict) -> tuple:
    return float(part["x"]), float(part["y"]), float(part["w"]), float(part["h"])


@app.post("/api/admin/area-fill/preview/{library_id}/{manga_id}")
async def area_fill_preview(request: Request, library_id: int, manga_id: str):
    """One selection's parts -> the filled picture of each part (data URLs), nothing is saved."""
    ctx, err = _area_ctx(request, library_id, manga_id)
    if err:
        return err
    _manga, bucket, _ = ctx
    parts = (await request.json()).get("parts") or []
    if not parts or len(parts) > 6:
        return JSONResponse({"error": "Nothing to preview."}, status_code=400)

    def work():
        imgs = []
        for part in parts:
            _uid, path = _area_page_path(bucket, part)
            imgs.append(area_remove._open_rgb(path)[0])
        crops = area_remove.fill_selection(imgs, [_area_rect(p) for p in parts])
        out = []
        for c in crops:
            if c is None:
                out.append(None)
                continue
            buf = io.BytesIO()
            c.convert("RGB").save(buf, "JPEG", quality=90)
            out.append("data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode())
        return out

    try:
        return JSONResponse({"parts": await run_in_threadpool(work)})
    except (ValueError, KeyError, TypeError, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/admin/area-fill/{library_id}/{manga_id}")
async def area_fill_save(request: Request, library_id: int, manga_id: str):
    """Fill the drawn selections on their own pages only (backup first), then the units' stored mtime follows."""
    ctx, err = _area_ctx(request, library_id, manga_id)
    if err:
        return err
    manga, bucket, is_volume = ctx
    selections = (await request.json()).get("selections") or []
    if not selections or not all(isinstance(s, list) and s for s in selections):
        return JSONResponse({"error": "Draw at least one area first."}, status_code=400)
    with _area_job_lock:
        if _area_job.get("running"):
            return JSONResponse({"error": "An erase is running: wait for it to finish."}, status_code=409)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", manga["name"])[:80]
    backup_root = os.path.join(get_data_path() or ".", "area_remove_backup", f"{stamp} {safe_name} (save)")

    def work():
        loaded = {}                                     # path -> [img, mode, uid]
        for sel in selections:
            keys = []
            for part in sel:
                uid, path = _area_page_path(bucket, part)
                if path not in loaded:
                    img, mode = area_remove._open_rgb(path)
                    loaded[path] = [img, mode, uid]
                keys.append(path)
            imgs = [loaded[k][0] for k in keys]
            area_remove.fill_selection(imgs, [_area_rect(p) for p in sel])
            for k, im in zip(keys, imgs):               # a seam fill may have converted the second page
                loaded[k][0] = im
        root = os.path.normpath(manga.get("path") or "")
        changed_units = set()
        for path, (img, mode, uid) in loaded.items():
            folder = os.path.dirname(path)
            keep = os.path.getmtime(folder) if os.path.normpath(folder) == root else None
            area_remove.save_page(img, mode, path, os.path.join(backup_root, os.path.basename(folder) or "pages"))
            if keep is not None:
                os.utime(folder, (time.time(), keep))
            changed_units.add(uid)
        fresh = load_manga_dims(library_id, manga["name"])
        fb = fresh.get("volumes" if is_volume else "chapters") or {}
        for uid in changed_units:
            p = (fb.get(uid) or {}).get("path") or ""
            if uid in fb and os.path.isdir(p):
                fb[uid]["mtime"] = os.path.getmtime(p)
        save_manga_dims(library_id, manga["name"], fresh)
        return len(loaded)

    try:
        n = await run_in_threadpool(work)
    except (ValueError, KeyError, TypeError, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    print(f"[AreaFill] {manga['name']}: {n} page(s) saved, backup {backup_root}")
    return JSONResponse({"ok": True, "pages_changed": n})


@app.get("/api/admin/area-remove/status")
def area_remove_status(request: Request):
    denied = auth.require_admin(request)
    if denied:
        return denied
    with _area_job_lock:
        return JSONResponse({k: v for k, v in _area_job.items() if k != "stop"})

@app.get("/api/manga/{library_id}/{manga_id}/chapter/{chapter_id}/page/{filename_or_index}", dependencies=[Depends(abort_if_disconnected)])
def get_chapter_page(request: Request, library_id: int, manga_id: str, chapter_id: str, filename_or_index: str, scale: float = 1.5, w: int = 0):
    from fastapi.responses import FileResponse
    username = auth.get_opds_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)
    chapter = dims.get("chapters", {}).get(chapter_id)
    if not chapter:
        return JSONResponse({"error": "Chapter not found"}, status_code=404)

    source = chapter.get("source")

    if source in ("pdf", "epub"):
        if not filename_or_index.isdigit():
            return JSONResponse({"error": "Invalid page index"}, status_code=400)
        return _serve_doc_page(library_id, manga, chapter_id, chapter, source, int(filename_or_index), scale, w)
    if source == "archive":
        try:
            page_index = int(filename_or_index)
        except ValueError:
            return JSONResponse({"error": "Invalid page index"}, status_code=400)
        all_images = _cached_archive_image_list(chapter["path"])
        prefix = chapter.get("prefix", "")
        if prefix:
            images = [n for n in all_images if n.startswith(prefix)]
        else:
            images = all_images
        if page_index >= len(images):
            return JSONResponse({"error": "Page not found"}, status_code=404)
        img_bytes = _cached_archive_page(chapter["path"], images[page_index])
        if img_bytes is None:
            return JSONResponse({"error": "Failed to read page"}, status_code=500)
        ext = os.path.splitext(images[page_index])[1].lower().lstrip('.')
        media_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}.get(ext, "image/jpeg")
        return Response(
            content=img_bytes, media_type=media_type,
            headers={"Cache-Control": "public, max-age=480"},
        )
    elif filename_or_index.isdigit():
        # Numeric index into the sorted file list — same convention as
        # get_volume_page's loose branch. Real filenames always carry an
        # image extension (see IMAGE_EXTENSIONS below), so a bare digit
        # string can never collide with one; this only exists so callers
        # that want a plain incrementing page number (OPDS-PSE) don't have
        # to know the actual filenames on disk.
        try:
            files = sorted(
                [f for f in os.listdir(chapter["path"])
                 if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                key=natural_sort_key
            )
        except Exception:
            return JSONResponse({"error": "Cannot list chapter folder"}, status_code=500)
        page_index = int(filename_or_index)
        if page_index >= len(files):
            return JSONResponse({"error": "Page not found"}, status_code=404)
        picked_name = files[page_index]
        ext = os.path.splitext(picked_name)[1].lower().lstrip('.')
        # Starlette's FileResponse falls back to guessing via the stdlib
        # mimetypes module when media_type isn't given -- confirmed that
        # returns (None, None) for both .avif and (pre-existing, unnoticed)
        # .webp in this environment, defaulting the response to text/plain
        # and breaking the image entirely. Explicit lookup, same mapping
        # already used for the archive/loose-volume page routes above.
        media_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}.get(ext, "image/jpeg")
        return FileResponse(
            os.path.join(chapter["path"], picked_name),
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=480"},
        )
    else:
        file_path = os.path.join(chapter["path"], filename_or_index)
        if not os.path.exists(file_path):
            return JSONResponse({"error": "File not found"}, status_code=404)
        ext = os.path.splitext(filename_or_index)[1].lower().lstrip('.')
        media_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                      "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}.get(ext, "image/jpeg")
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=480"},
        )

# ── THUMBNAILS (on-demand generation, in-memory cache only, never written
# to disk) ──
#
# The only remaining consumer of this is the long-strip reader's tier3
# far-out placeholder (loadEntryTier3 in chapter_reader.html -- see the
# GROUND RULE in CLAUDE.md): a thumbnail for a manifest slot far outside the
# current prefetch radius, fetched a handful at a time as reading position
# moves. The scrub-bar preview strip that used to be this cache's main
# consumer, plus its proactive per-chapter/volume warm_thumb_cache()
# background warm-up, were removed entirely (2026-09-19) -- decoding every
# page of a chapter live, even off the request path, was too slow/CPU-heavy
# to be usable (worse under this app's CPU-capped containers), and there's
# no on-disk thumbnail to fall back to since that was removed the same day.
# _thumb_cache (FIFO eviction, same shape as _archive_page_cache above) just
# avoids redoing the same tier3 decode if the same far-out page is requested
# again in one session -- zero persistent disk cost, cleared on restart.
_thumb_cache: dict = {}
_THUMB_CACHE_MAX = 2000


def _generate_thumb_bytes(source_type: str, source_path: str, page_index: int, prefix: str = "") -> Optional[bytes]:
    """Reads page `page_index` of a source and resizes it down to a
    THUMB_WIDTH-wide JPEG. Returns None if the index is out of range or the
    read/resize fails for any reason -- callers treat both the same way,
    there's no separate "not found" vs. "failed" distinction worth keeping
    once this is shared between a live request and a background warm-up
    that doesn't have anyone waiting on a specific status code."""
    raw = None
    try:
        if source_type == "archive":
            all_images = _cached_archive_image_list(source_path)
            images = [n for n in all_images if n.startswith(prefix)] if prefix else all_images
            if page_index >= len(images):
                return None
            raw = _cached_archive_page(source_path, images[page_index])
        elif source_type == "pdf":
            try:
                doc = pymupdf.open(source_path)
                if page_index >= len(doc):
                    doc.close()
                    return None
                page = doc.load_page(page_index)
                pix  = page.get_pixmap(matrix=pymupdf.Matrix(0.2, 0.2), alpha=False)
                img  = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                tw   = THUMB_WIDTH
                th   = int(pix.height * tw / pix.width) if pix.width else tw
                img  = img.resize((tw, th), Image.LANCZOS)
                buf  = io.BytesIO()
                img.save(buf, format="JPEG", quality=70)
                raw  = buf.getvalue()
                doc.close()
            except Exception as e:
                print(f"[Thumbs] PDF thumb failed page {page_index}: {e}")
        elif source_type == "epub":
            image_list = get_epub_image_list(source_path)
            if page_index >= len(image_list):
                return None
            raw = _cached_epub_page(source_path, image_list[page_index])
        else:
            # Loose chapter/volume: read directly from disk
            try:
                files = sorted(
                    [f for f in os.listdir(source_path)
                     if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS],
                    key=natural_sort_key
                )
                if page_index >= len(files):
                    return None
                with open(os.path.join(source_path, files[page_index]), "rb") as f:
                    raw = f.read()
            except Exception as e:
                print(f"[Thumbs] Error reading loose page {page_index}: {e}")
    except Exception as e:
        print(f"[Thumbs] Error extracting page {page_index}: {e}")

    if not raw:
        return None
    return _make_thumb_bytes(raw)


def _get_cached_thumb(library_id: int, manga_id: str, source_id: str, page_index: int,
                       source_type: str, source_path: str, prefix: str = "") -> Optional[bytes]:
    """The one place get_thumb_on_demand touches _thumb_cache -- a cache hit
    if this exact page was already generated this session, generated fresh
    otherwise."""
    key = (library_id, manga_id, source_id, page_index)
    hit = _thumb_cache.get(key)
    if hit is not None:
        return hit
    thumb_bytes = _generate_thumb_bytes(source_type, source_path, page_index, prefix)
    if thumb_bytes:
        if len(_thumb_cache) >= _THUMB_CACHE_MAX:
            _thumb_cache.pop(next(iter(_thumb_cache)))
        _thumb_cache[key] = thumb_bytes
    return thumb_bytes


@app.get("/api/manga/{library_id}/{manga_id}/thumb/{source_id}/{page_index:int}")
def get_thumb_on_demand(request: Request, library_id: int, manga_id: str, source_id: str, page_index: int):
    """
    Return a single thumbnail -- a cache hit if something else (the reader's
    own tier3 far-out placeholder) already requested this exact page this
    session, generated on the spot otherwise. Never written to disk either way.
    """
    username = auth.get_current_user(request)
    if not auth.can_access_library(username, library_id):
        return JSONResponse({"error": "Library not found"}, status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return JSONResponse({"error": "Library not found"}, status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    dims = load_manga_dims_cached(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return JSONResponse({"error": "Manga not found"}, status_code=404)

    # Resolve source: try chapters first, then volumes
    source = dims.get("chapters", {}).get(source_id)
    is_volume = source is None
    if is_volume:
        source = dims.get("volumes", {}).get(source_id)
    if not source:
        return JSONResponse({"error": "Source not found"}, status_code=404)

    source_type = source.get("source") if not is_volume else source.get("source", "archive")
    source_path = source.get("path", "")
    prefix = source.get("prefix", "") if not is_volume else ""

    thumb_bytes = _get_cached_thumb(library_id, manga_id, source_id, page_index, source_type, source_path, prefix)
    if not thumb_bytes:
        return JSONResponse({"error": "Page not found"}, status_code=404)

    return Response(
        content=thumb_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )

@app.get("/login")
def login_page(request: Request):
    # If already logged in, skip the login screen
    if auth.get_current_user(request):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html")
 
@app.post("/api/auth/login")
async def api_login(request: Request):
    return await auth.route_login(request)

@app.get("/auth/claim")
async def auth_claim(request: Request):
    return await auth.route_claim_session(request)

@app.post("/api/auth/logout")
async def api_logout(request: Request):
    return await auth.route_logout(request)

@app.post("/api/auth/logout-everywhere")
async def api_logout_everywhere(request: Request):
    return await auth.route_logout_everywhere(request)

@app.get("/api/auth/me")
def api_me(request: Request):
    return auth.route_me(request)

@app.post("/api/auth/change-password")
async def api_change_password(request: Request):
    return await auth.route_change_password(request)

@app.post("/api/auth/change-username")
async def api_change_username(request: Request):
    return await auth.route_change_username(request)

@app.get("/api/admin/permissions")
def api_get_permissions(request: Request):
    return auth.route_get_permissions(request)

@app.post("/api/admin/permissions/{username}")
async def api_set_user_permissions(request: Request, username: str):
    return await auth.route_set_user_permissions(request, username)

@app.post("/api/admin/users")
async def api_create_user(request: Request):
    return await auth.route_admin_create_user(request)

@app.delete("/api/admin/users/{username}")
async def api_delete_user(request: Request, username: str):
    return await auth.route_admin_delete_user(request, username)

@app.post("/api/admin/users/{username}/role")
async def api_set_user_role(request: Request, username: str):
    return await auth.route_admin_set_role(request, username)

# ── READING SESSION ROUTES ────────────────────────────────────────────────────

@app.post("/api/reading/session/start")
async def reading_session_start(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    body       = await request.json()
    manga_name = body.get("manga_name", "Unknown")
    library_id = str(body.get("library_id", ""))
    auth.append_reading_session(username, manga_name, library_id)
    return JSONResponse({"ok": True})


@app.post("/api/reading/session/tick")
async def reading_session_tick(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    auth.tick_reading_session(username)
    return JSONResponse({"ok": True})


@app.post("/api/reading/time-log")
async def reading_time_log(request: Request):
    """The apps' reading time: running totals per session id (see auth.record_reading_time). Safe to resend."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    body = await request.json()
    entries = body.get("entries", [])
    if not isinstance(entries, list):
        return JSONResponse({"ok": False, "error": "entries must be a list"}, status_code=400)
    # Load + rewrite of the whole user file runs in a worker thread, NOT on the event loop: on 2026-12-02 this handler sat in
    # the loop for 8.5 s (user data read back from swap) and every other request, page images included, waited behind it.
    taken = await run_in_threadpool(auth.record_reading_time, username, entries)
    return JSONResponse({"ok": True, "taken": taken})


@app.get("/api/reading/stats")
def reading_stats_route(request: Request, manga_name: str = None, user: str = None):
    requester = auth.get_current_user(request)
    if not requester:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    target = requester
    if user and user != requester:
        if not auth.resolve_permissions(requester).get("is_admin"):
            return JSONResponse({"ok": False, "error": "Admin access required"}, status_code=403)
        target = user
    data     = auth.load_user_data(target)
    sessions = data.get("reading_sessions", [])
    if manga_name:
        total = sum(s.get("minutes", 0) for s in sessions if s.get("manga_name") == manga_name)
        return JSONResponse({"ok": True, "total_minutes": total})
    manga_totals: dict = {}
    for s in sessions:
        name = s.get("manga_name", "Unknown")
        manga_totals[name] = manga_totals.get(name, 0) + s.get("minutes", 0)
    return JSONResponse({
        "ok":            True,
        "sessions":      sessions,
        "manga_totals":  manga_totals,
        "total_minutes": sum(s.get("minutes", 0) for s in sessions),
    })


@app.get("/api/reading/stats/all-users")
def reading_stats_all_users(request: Request):
    err = auth.require_admin(request)
    if err:
        return err
    users_data = auth._load_users()
    app_data   = load_app_data()
    libraries  = {str(lib["id"]): lib["name"] for lib in app_data.get("libraries", [])}
    result     = []
    for user in users_data["users"]:
        uname    = user["username"]
        udata    = auth.load_user_data(uname)
        sessions = udata.get("reading_sessions", [])
        by_library: dict = {}
        for s in sessions:
            lib_key  = str(s.get("library_id", ""))
            lib_name = libraries.get(lib_key, f"Library {lib_key}")
            manga    = s.get("manga_name", "Unknown")
            mins     = s.get("minutes", 0)
            by_library.setdefault(lib_name, {})
            by_library[lib_name][manga] = by_library[lib_name].get(manga, 0) + mins
        result.append({
            "username":      uname,
            "total_minutes": sum(s.get("minutes", 0) for s in sessions),
            "by_library":    by_library,
        })
    return JSONResponse({"ok": True, "users": result})

# ── COMMUNITY ─────────────────────────────────────────────────────────────
# Cross-user reading stats + favourites, visible to every logged-in user (not
# admin-gated). The one rule that matters everywhere below: every result is
# filtered through the VIEWER's own permissions (can_access_library /
# is_manga_blocked), never the target user's -- a manga the viewer can't see
# must never surface here, even if the target genuinely read/favourited it.

def _is_bootstrap_admin(username: str) -> bool:
    """The one literal bootstrapped 'admin' account -- not all admin-role
    accounts. Excluded from every 'other users' listing this feature has;
    any OTHER admin-role account is browsable like anyone else."""
    return username.strip().lower() == "admin"

def _top5_plus_other(counts: dict) -> list:
    """Sort by count desc (label as tiebreak for determinism), keep the top
    5, fold the rest into one 'Other' bucket -- real genre/tag vocabularies
    can exceed the ~6-segment readability ceiling for a donut chart."""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = [{"label": label, "count": count} for label, count in ordered[:5]]
    rest = sum(count for _, count in ordered[5:])
    if rest > 0:
        top.append({"label": "Other", "count": rest})
    return top

def _community_stats_for_user(viewer: str, target_username: str, libraries: dict,
                               mangas_by_lib: dict, dims_cache: dict) -> dict:
    """One target user's per-library stats + genre/tag tallies + favourites,
    all filtered through the VIEWER's own permissions. dims_cache is a plain
    {(library_id, manga_name): dims} dict -- callers fetching just one target
    (the common case, since each user's row is loaded on demand) can pass a
    fresh {}; a caller that ever needs several targets in one request can
    still thread the same dict through to avoid re-reading a dims.json a
    second time for a title that appears in more than one target's history.
    Request-scoped only (built fresh per request, discarded after), so it
    can never go stale."""
    target_data = auth.load_user_data(target_username)

    def _dims_for(lib_id: int, manga_name: str) -> dict:
        key = (lib_id, manga_name)
        if key not in dims_cache:
            dims_cache[key] = load_manga_dims(lib_id, manga_name)
        return dims_cache[key]

    by_library: dict = {}
    genre_counts: dict = {}
    tag_counts: dict = {}

    # ── chapters/volumes read + genre/tag tally, one combined pass ──
    for lib_id_str, lib_history in target_data.get("reading_history", {}).items():
        lib_id = int(lib_id_str)
        if not auth.can_access_library(viewer, lib_id):
            continue
        mangas_by_id = mangas_by_lib.get(lib_id, {})
        for manga_id, entry in lib_history.items():
            count = completed_chapter_count(entry)
            if count == 0:
                continue
            manga = mangas_by_id.get(manga_id)
            if not manga:
                continue
            dims = _dims_for(lib_id, manga["name"])
            if auth.is_manga_blocked(viewer, dims.get("tags", [])):
                continue
            is_volume_manga = manga.get("manga_type") == "case2" or bool(dims.get("volumes"))
            bucket = by_library.setdefault(lib_id, {"total_minutes": 0, "chapters_read": 0, "volumes_read": 0})
            if is_volume_manga:
                bucket["volumes_read"] += count
            else:
                bucket["chapters_read"] += count
            for g in dims.get("genres", []):
                genre_counts[g] = genre_counts.get(g, 0) + 1
            for t in dims.get("tags", []):
                tag_counts[t] = tag_counts.get(t, 0) + 1

    # ── read time, separate pass -- reading_sessions carry manga_name, not
    # ── manga_id, so this needs a per-library name lookup instead of an id one
    name_lookup_cache: dict = {}
    for s in target_data.get("reading_sessions", []):
        lib_id_raw = s.get("library_id")
        if not lib_id_raw or not auth.can_access_library(viewer, lib_id_raw):
            continue
        try:
            lib_id = int(lib_id_raw)
        except (TypeError, ValueError):
            continue
        if lib_id not in name_lookup_cache:
            name_lookup_cache[lib_id] = {m["name"]: m for m in mangas_by_lib.get(lib_id, {}).values()}
        manga = name_lookup_cache[lib_id].get(s.get("manga_name", ""))
        if not manga:
            continue
        dims = _dims_for(lib_id, manga["name"])
        if auth.is_manga_blocked(viewer, dims.get("tags", [])):
            continue
        bucket = by_library.setdefault(lib_id, {"total_minutes": 0, "chapters_read": 0, "volumes_read": 0})
        bucket["total_minutes"] += s.get("minutes", 0)

    # ── share of each library this user has read: pages read / pages in the library,
    # ── counted over the libraries and manga BOTH the viewer and the target may see
    page_totals: dict = {}
    for lib_id_str in libraries:
        lib_id = int(lib_id_str)
        if not auth.can_access_library(viewer, lib_id) or not auth.can_access_library(target_username, lib_id):
            continue
        lib_hist = target_data.get("reading_history", {}).get(str(lib_id), {})
        total = read = 0
        for manga_id, manga in mangas_by_lib.get(lib_id, {}).items():
            dims = _dims_for(lib_id, manga["name"])
            tags = dims.get("tags", [])
            if auth.is_manga_blocked(viewer, tags) or auth.is_manga_blocked(target_username, tags):
                continue
            total += manga_content_counts(dims)[0]
            entry = lib_hist.get(manga_id)
            if entry:
                read += manga_pages_read(dims, entry, is_volume_manga_type(manga, dims))
        page_totals[lib_id] = (total, read)
        by_library.setdefault(lib_id, {"total_minutes": 0, "chapters_read": 0, "volumes_read": 0})
    for lib_id, (total, read) in page_totals.items():
        by_library[lib_id]["total_pages"] = total
        by_library[lib_id]["pages_read"]  = read
        by_library[lib_id]["read_pct"]    = round(read / total * 100) if total else 0

    libraries_out = [
        {"library_id": lib_id, "library_name": libraries.get(str(lib_id), f"Library {lib_id}"), **stats}
        for lib_id, stats in sorted(by_library.items())
    ]

    # ── favourites, cross-library, viewer-filtered ──
    visible_favs = list(reversed(_visible_members(viewer, target_data.get("favourites", []))))
    fav_items = []
    for f in visible_favs[:20]:
        lib_id = f["library_id"]
        manga = mangas_by_lib.get(lib_id, {}).get(f["manga_id"])
        if not manga:
            continue
        cover_url, cover_url_large = _resolve_member_cover_urls(viewer, lib_id, f["manga_id"])
        fav_items.append({
            "library_id": lib_id, "manga_id": f["manga_id"], "title": manga["name"],
            "cover_url": cover_url, "cover_url_large": cover_url_large,
        })

    return {
        "username":         target_username,
        "libraries":        libraries_out,
        "genre_categories": _top5_plus_other(genre_counts),
        "tag_categories":   _top5_plus_other(tag_counts),
        "favourites":       {"items": fav_items, "total": len(visible_favs)},
    }

def _mangas_by_lib(app_data: dict) -> dict:
    """library_id (int) -> {manga_id: manga} -- built once per request and
    reused across every target user, instead of each helper re-reading
    load_app_data() (and re-walking its manga list) per call."""
    return {
        int(lib_id): {m["id"]: m for m in lib_data.get("mangas", [])}
        for lib_id, lib_data in app_data.get("manga_data", {}).items()
    }

@app.get("/api/community/users")
def community_users(request: Request):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    users = [
        u["username"] for u in auth._load_users()["users"]
        if u["username"] != username and not _is_bootstrap_admin(u["username"])
    ]
    return JSONResponse({"ok": True, "users": users})

@app.get("/api/community/self")
def community_self(request: Request):
    """Same shape _community_stats_for_user always produces, just with the
    viewer looking at their own data -- lets the Community section show a
    "you" card using the exact same rendering as every other user's row."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    app_data      = load_app_data()
    libraries     = {str(lib["id"]): lib["name"] for lib in app_data.get("libraries", [])}
    mangas_by_lib = _mangas_by_lib(app_data)
    stats = _community_stats_for_user(username, username, libraries, mangas_by_lib, {})
    return JSONResponse({"ok": True, "stats": stats})

@app.get("/api/community/{target_username}/stats")
def community_user_stats(request: Request, target_username: str):
    """One target user's stats, fetched on demand (when their row is expanded
    in Settings) rather than batched for every user up front -- keeps the
    numbers (reading time especially) current as of the moment you actually
    look, instead of whatever they were the first time the Community section
    was opened this page visit."""
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    target = target_username.strip().lower()
    if _is_bootstrap_admin(target) or not any(u["username"] == target for u in auth._load_users()["users"]):
        return JSONResponse({"ok": False, "error": "User not found"}, status_code=404)
    app_data      = load_app_data()
    libraries     = {str(lib["id"]): lib["name"] for lib in app_data.get("libraries", [])}
    mangas_by_lib = _mangas_by_lib(app_data)
    stats = _community_stats_for_user(username, target, libraries, mangas_by_lib, {})
    return JSONResponse({"ok": True, "stats": stats})

@app.get("/api/community/{target_username}/favourites")
def community_user_favourites(request: Request, target_username: str, page: int = Query(default=1, ge=1)):
    username = auth.get_current_user(request)
    if not username:
        return JSONResponse({"ok": False, "error": "Not authenticated"}, status_code=401)
    target = target_username.strip().lower()
    if _is_bootstrap_admin(target) or not any(u["username"] == target for u in auth._load_users()["users"]):
        return JSONResponse({"error": "User not found"}, status_code=404)

    mangas_by_lib = _mangas_by_lib(load_app_data())
    target_data   = auth.load_user_data(target)
    visible_favs  = list(reversed(_visible_members(username, target_data.get("favourites", []))))

    total    = len(visible_favs)
    per_page = 50
    offset   = (page - 1) * per_page
    page_favs = visible_favs[offset: offset + per_page]

    result = []
    for f in page_favs:
        lib_id = f["library_id"]
        manga  = mangas_by_lib.get(lib_id, {}).get(f["manga_id"])
        if not manga:
            continue
        cover_url, _ = _resolve_member_cover_urls(username, lib_id, f["manga_id"])
        result.append({
            "library_id": lib_id, "manga_id": f["manga_id"], "title": manga["name"],
            "cover": cover_url, "is_complete": manga.get("is_complete", False),
        })

    return JSONResponse({"mangas": result, "total": total, "page": page, "per_page": per_page})

@app.get("/community/{target_username}/favourites")
def community_favourites_page(request: Request, target_username: str):
    username = auth.get_current_user(request)
    if not username:
        return RedirectResponse("/login", status_code=302)
    if auth.must_change_password(username):
        return RedirectResponse("/settings", status_code=302)
    target = target_username.strip().lower()
    if _is_bootstrap_admin(target) or not any(u["username"] == target for u in auth._load_users()["users"]):
        return RedirectResponse("/settings", status_code=302)
    return templates.TemplateResponse(request, "community_favourites.html", {
        "target_username": target,
        "theme_css":        get_theme_css(username),
        "vue_src":          get_asset_urls()["vue_src"],
    })

# ── OPDS + OPDS-PSE CATALOG ──────────────────────────────────────────────────
# A standard OPDS 1.2 catalog, with the Page Streaming Extension for comic
# clients (Chunky, and Mihon's generic OPDS source) that can page through a
# chapter/volume live instead of downloading a whole archive first. Not
# behind the /api/* auth middleware (same reasoning as /covers) since every
# real OPDS client only speaks HTTP Basic Auth, not the session cookie /
# X-Auth-Token the rest of the app uses — auth.get_opds_user() accepts either.

def _require_opds_user(request: Request):
    """Returns (username, None) or (None, 401 response with a WWW-Authenticate
    header so clients/browsers know to prompt for Basic Auth credentials)."""
    username = auth.get_opds_user(request)
    if username is None:
        return None, Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="KINSHO"'})
    return username, None

def _opds_cover_url(library_id: int, manga: dict, user_covers: dict) -> Optional[str]:
    cover = user_covers.get(manga["id"]) or manga.get("cover")
    if not cover:
        return None
    return f"/covers/{library_id}/{quote(manga['name'])}/{quote(os.path.basename(cover))}"

def _opds_chapter_info(library_id: int, manga_id: str, chapter: dict) -> tuple:
    """Return (page_count, first_page_url) for a case1/case3 chapter."""
    base_url = f"/api/manga/{library_id}/{manga_id}/chapter/{chapter.get('id', '')}/page"
    if chapter.get("source") == "archive":
        all_images = _cached_archive_image_list(chapter["path"])
        prefix = chapter.get("prefix", "")
        images = [n for n in all_images if n.startswith(prefix)] if prefix else all_images
        count = len(images)
    elif chapter.get("source") in ("pdf", "epub"):
        count, _ = _opds_volume_info(library_id, manga_id, "", chapter)
    else:
        try:
            count = len([f for f in os.listdir(chapter["path"]) if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS])
        except Exception:
            count = 0
    return count, f"{base_url}/0"

def _opds_volume_info(library_id: int, manga_id: str, volume_id: str, volume: dict) -> tuple:
    """Return (page_count, first_page_url) for a case2/loose volume."""
    base_url = f"/api/manga/{library_id}/{manga_id}/volume/{volume_id}/page"
    vol_type = volume.get("source", "archive")
    if vol_type == "archive":
        count = len(_cached_archive_image_list(volume["path"]))
    elif vol_type == "pdf":
        count = 0
        if PDF_SUPPORT:
            try:
                doc = pymupdf.open(volume["path"])
                count = len(doc)
                doc.close()
            except Exception:
                count = 0
    elif vol_type == "epub":
        count = len(get_epub_image_list(volume["path"]))
    elif vol_type == "loose":
        try:
            count = len([f for f in os.listdir(volume["path"]) if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS])
        except Exception:
            count = 0
    else:
        count = 0
    return count, f"{base_url}/0"

@app.get("/opds/")
def opds_root(request: Request):
    username, err = _require_opds_user(request)
    if err:
        return err
    data = load_app_data()
    libraries = data.get("libraries", [])
    perms = auth.resolve_permissions(username)
    if not perms.get("is_admin"):
        lib_perms = perms.get("libraries", {})
        libraries = [l for l in libraries if lib_perms.get(str(l["id"]), True) is not False]
    return opds.build_root_feed(libraries)

@app.get("/opds/search-description.xml")
def opds_search_description(request: Request):
    username, err = _require_opds_user(request)
    if err:
        return err
    return opds.build_search_description()

@app.get("/opds/library/{library_id}")
def opds_library(request: Request, library_id: int, page: int = Query(default=1, ge=1)):
    username, err = _require_opds_user(request)
    if err:
        return err
    if not auth.can_access_library(username, library_id):
        return Response(status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id), {})
    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})

    visible = []
    for m in manga_data.get("mangas", []):
        dims = load_manga_dims(library_id, m["name"])
        if blocked_tags and any(t in blocked_tags for t in dims.get("tags", [])):
            continue
        visible.append({"id": m["id"], "name": m["name"], "cover_url": _opds_cover_url(library_id, m, user_covers)})
    visible.sort(key=lambda m: natural_sort_key(m["name"]))

    per_page = 50
    total_pages = max(1, (len(visible) + per_page - 1) // per_page)
    page = min(page, total_pages)
    page_items = visible[(page - 1) * per_page: page * per_page]
    library_name = next((l["name"] for l in data.get("libraries", []) if l["id"] == library_id), str(library_id))
    return opds.build_library_feed(library_id, library_name, page_items, page, total_pages)

@app.get("/opds/search")
def opds_search(request: Request, q: str = Query(default="")):
    username, err = _require_opds_user(request)
    if err:
        return err
    query = q.strip()
    data = load_app_data()
    perms = auth.resolve_permissions(username)
    blocked_tags = perms.get("blocked_tags", []) if not perms.get("is_admin") else []
    results = []
    for lib in data.get("libraries", []):
        library_id = lib["id"]
        if not auth.can_access_library(username, library_id):
            continue
        manga_data = data.get("manga_data", {}).get(str(library_id), {})
        user_data = auth.load_user_data(username)
        user_covers = user_data.get("covers", {}).get(str(library_id), {})
        for m in manga_data.get("mangas", []):
            if query and query.lower() not in m["name"].lower():
                continue
            dims = load_manga_dims(library_id, m["name"])
            if blocked_tags and any(t in blocked_tags for t in dims.get("tags", [])):
                continue
            results.append({
                "library_id": library_id, "id": m["id"], "name": m["name"],
                "cover_url": _opds_cover_url(library_id, m, user_covers),
            })
    return opds.build_search_feed(query, results)

@app.get("/opds/manga/{library_id}/{manga_id}")
def opds_manga(request: Request, library_id: int, manga_id: str):
    username, err = _require_opds_user(request)
    if err:
        return err
    if not auth.can_access_library(username, library_id):
        return Response(status_code=404)
    data = load_app_data()
    manga_data = data.get("manga_data", {}).get(str(library_id))
    if not manga_data:
        return Response(status_code=404)
    manga = next((m for m in manga_data.get("mangas", []) if m.get("id") == manga_id), None)
    if not manga:
        return Response(status_code=404)
    dims = load_manga_dims(library_id, manga["name"])
    if auth.is_manga_blocked(username, dims.get("tags", [])):
        return Response(status_code=404)

    user_data = auth.load_user_data(username)
    user_covers = user_data.get("covers", {}).get(str(library_id), {})
    cover_url = _opds_cover_url(library_id, manga, user_covers)
    item_history = user_data.get("reading_history", {}).get(str(library_id), {}).get(manga_id, {}).get("chapters", {})

    items = []
    if dims.get("volumes"):
        for vid, v in dims["volumes"].items():
            count, first_url = _opds_volume_info(library_id, manga_id, vid, v)
            items.append({
                "id": vid, "name": v["name"], "cover_url": cover_url,
                "page_count": count, "first_page_url": first_url,
                "last_read_page": item_history.get(vid, {}).get("last_page", 0),
            })
    else:
        for cid, c in dims.get("chapters", {}).items():
            count, first_url = _opds_chapter_info(library_id, manga_id, {**c, "id": cid})
            items.append({
                "id": cid, "name": c["name"], "cover_url": cover_url,
                "page_count": count, "first_page_url": first_url,
                "last_read_page": item_history.get(cid, {}).get("last_page", 0),
            })
    items.sort(key=lambda i: natural_sort_key(i["name"]))

    return opds.build_manga_feed(library_id, manga_id, manga["name"], dims.get("description", ""), items)

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
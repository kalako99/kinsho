const { createApp } = Vue;

// Reading-session start times are saved in UTC; ones saved before 2026-10-03
// have no zone marker, so a bare time is read as UTC too. Shown in the
// browser's own time zone.
function sessionDate(start) {
  return new Date(/(Z|[+-]\d\d:\d\d)$/.test(start) ? start : start + 'Z');
}

// 'YYYY-MM-DD' of a Date in the browser's time zone (toISOString gives UTC).
function localDayStr(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

// ── COMMUNITY: donut chart (genre/tag preference) ──
// Hand-built inline SVG -- this codebase has no charting library dependency
// anywhere, and this is the one small chart in the whole app. Palette is the
// dataviz skill's own validated categorical set (Kinsho's accent-color
// system only ever defines a single primary hue per theme, not a
// categorical set to draw 5 distinguishable slice colors from), picked at
// render time between a dark-surface and light-surface variant based on the
// actual resolved --color-secondary this chart is sitting on -- covers the
// Custom Theme editor's ability to set a light background, while defaulting
// correctly for every dark-surface built-in theme.
function _communityRelativeLuminance(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec((hex || '').trim());
  if (!m) return 0; // unparseable -- assume dark, the overwhelming default here
  const int = parseInt(m[1], 16);
  const r = ((int >> 16) & 255) / 255;
  const g = ((int >> 8) & 255) / 255;
  const b = (int & 255) / 255;
  const lin = c => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function _donutSlicePath(cx, cy, rOuter, rInner, startAngle, endAngle) {
  const TWO_PI = Math.PI * 2;
  // A full-circle slice (only one category present) degenerates to a
  // zero-length path with a literal 360° arc command -- nudge it just
  // short of a full turn so it still renders as (essentially) whole.
  if (endAngle - startAngle >= TWO_PI - 1e-6) endAngle = startAngle + TWO_PI - 1e-4;
  const largeArc = (endAngle - startAngle) > Math.PI ? 1 : 0;
  const x1o = cx + rOuter * Math.cos(startAngle), y1o = cy + rOuter * Math.sin(startAngle);
  const x2o = cx + rOuter * Math.cos(endAngle),   y2o = cy + rOuter * Math.sin(endAngle);
  const x1i = cx + rInner * Math.cos(endAngle),   y1i = cy + rInner * Math.sin(endAngle);
  const x2i = cx + rInner * Math.cos(startAngle), y2i = cy + rInner * Math.sin(startAngle);
  return [
    `M ${x1o} ${y1o}`,
    `A ${rOuter} ${rOuter} 0 ${largeArc} 1 ${x2o} ${y2o}`,
    `L ${x1i} ${y1i}`,
    `A ${rInner} ${rInner} 0 ${largeArc} 0 ${x2i} ${y2i}`,
    'Z',
  ].join(' ');
}

const DonutChart = {
  props: { title: String, categories: { type: Array, default: () => [] } },
  data() {
    return { hoverIndex: null, tooltipX: 0, tooltipY: 0 };
  },
  computed: {
    total() {
      return this.categories.reduce((sum, c) => sum + c.count, 0);
    },
    palette() {
      const surface = getComputedStyle(document.documentElement)
        .getPropertyValue('--color-secondary').trim() || '#1a1a1a';
      const isLight = _communityRelativeLuminance(surface) > 0.5;
      // Both sets validated (scripts/validate_palette.js, dataviz skill) on
      // the adjacent-pair CVD check -- the correct topology for a donut's
      // ring-neighbor slices. Light set's contrast check is a WARN, which
      // the always-visible legend text (never slice-colored) satisfies.
      return isLight
        ? ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4']
        : ['#3987e5', '#d95926', '#199e70', '#c98500', '#d55181'];
    },
    slices() {
      if (this.total === 0) return [];
      let cumulative = 0;
      const R_OUTER = 90, R_INNER = 54, CX = 100, CY = 100;
      return this.categories.map((c, i) => {
        const isOther = c.label === 'Other';
        // 'Other' is a residual bucket, never a categorical identity, so it
        // never takes one of the 5 assigned hues -- same muted-ink gray used
        // throughout this page's own chrome.
        const color = isOther ? '#888' : this.palette[i % this.palette.length];
        const fraction = c.count / this.total;
        const startAngle = cumulative * 2 * Math.PI - Math.PI / 2;
        cumulative += fraction;
        const endAngle = cumulative * 2 * Math.PI - Math.PI / 2;
        return {
          ...c, color,
          path: _donutSlicePath(CX, CY, R_OUTER, R_INNER, startAngle, endAngle),
          pct: Math.round(fraction * 100),
        };
      });
    },
  },
  methods: {
    onSliceEnter(i, evt) {
      this.hoverIndex = i;
      this.onSliceMove(evt);
    },
    onSliceMove(evt) {
      const wrap = evt.currentTarget.closest('.donut-chart-wrap');
      if (!wrap) return;
      const rect = wrap.getBoundingClientRect();
      this.tooltipX = evt.clientX - rect.left;
      this.tooltipY = evt.clientY - rect.top;
    },
    onSliceLeave() { this.hoverIndex = null; },
  },
  template: `
    <div class="donut-chart-wrap" style="position:relative; min-width:0;">
      <div style="font-size:0.68rem; text-transform:uppercase; letter-spacing:1.5px; color:var(--color-muted,#888); margin-bottom:6px;" v-text="title"></div>
      <div v-if="categories.length === 0" style="font-size:0.78rem; color:var(--color-muted,#888);">No data visible to you.</div>
      <template v-else>
        <svg viewBox="0 0 200 200" width="130" height="130">
          <path v-for="(s, i) in slices" :key="s.label" :d="s.path" :fill="s.color"
                stroke="var(--color-secondary,#1a1a1a)" stroke-width="2" stroke-linejoin="round"
                :style="{ filter: hoverIndex === i ? 'brightness(1.12)' : 'none', cursor: 'pointer' }"
                tabindex="0" role="img" :aria-label="s.label + ': ' + s.count + ' (' + s.pct + '%)'"
                @mouseenter="onSliceEnter(i, $event)" @mousemove="onSliceMove"
                @mouseleave="onSliceLeave" @focus="onSliceEnter(i, $event)" @blur="onSliceLeave"></path>
        </svg>
        <div v-if="hoverIndex !== null"
             :style="{ position: 'absolute', left: tooltipX + 'px', top: tooltipY + 'px', transform: 'translate(-50%,-120%)', background: 'var(--color-background,#0f0f0f)', border: '1px solid var(--color-border,#333)', borderRadius: '6px', padding: '4px 8px', fontSize: '0.72rem', whiteSpace: 'nowrap', pointerEvents: 'none', zIndex: 10 }">
          <strong v-text="slices[hoverIndex].count"></strong> — <span v-text="slices[hoverIndex].label"></span>
        </div>
        <div style="margin-top:8px; display:flex; flex-direction:column; gap:3px;">
          <div v-for="s in slices" :key="s.label" style="display:flex; align-items:center; gap:6px; font-size:0.72rem;">
            <span :style="{ width: '8px', height: '8px', borderRadius: '2px', background: s.color, flexShrink: 0 }"></span>
            <span style="color:var(--color-text,#f0f0f0); flex:1;" v-text="s.label"></span>
            <span style="color:var(--color-muted,#888);" v-text="s.count"></span>
          </div>
        </div>
      </template>
    </div>
  `,
};

// ── COMMUNITY: one user's stats block (per-library time/counts, genre/tag
// donuts, favourites row) -- shared between the "You" card and every other
// user's expanded row so both render identically off the same stats shape
// the backend returns for either target.
const CommunityUserPanel = {
  components: { DonutChart },
  props: { stats: { type: Object, required: true } },
  emits: ['open-manga', 'view-more'],
  methods: {
    formatMinutes(mins) {
      if (!mins) return '0 m';
      if (mins < 60) return mins + ' m';
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      return m > 0 ? `${h} h ${m} m` : `${h} h`;
    },
  },
  template: `
    <div>
      <div v-if="stats.libraries.length === 0" style="font-size:0.78rem; color:var(--color-muted,#888); padding-top:10px;">No reading data yet.</div>
      <div v-for="lib in stats.libraries" :key="lib.library_id" style="margin-top:12px;">
        <div style="font-size:0.68rem; text-transform:uppercase; letter-spacing:1.5px; color:var(--color-primary,#e94560); margin-bottom:6px;" v-text="lib.library_name"></div>
        <div style="display:flex; gap:16px; flex-wrap:wrap; font-size:0.8rem; color:var(--color-text,#f0f0f0);">
          <span>Time: <strong v-text="formatMinutes(lib.total_minutes)"></strong></span>
          <span v-if="lib.total_pages">Read: <strong v-text="lib.read_pct + '%'"></strong> <span style="color:var(--color-muted,#888);" v-text="'(' + lib.pages_read.toLocaleString() + ' of ' + lib.total_pages.toLocaleString() + ' pages)'"></span></span>
          <span v-if="lib.chapters_read > 0">Chapters read: <strong v-text="lib.chapters_read"></strong></span>
          <span v-if="lib.volumes_read > 0">Volumes read: <strong v-text="lib.volumes_read"></strong></span>
        </div>
      </div>

      <div class="community-donuts">
        <donut-chart title="Genres" :categories="stats.genre_categories"></donut-chart>
        <donut-chart title="Tags" :categories="stats.tag_categories"></donut-chart>
      </div>

      <div style="margin-top:16px;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
          <div style="font-size:0.68rem; text-transform:uppercase; letter-spacing:1.5px; color:var(--color-muted,#888);">Favourites</div>
          <div class="row-more-btn visible" v-if="stats.favourites.total > 0">
            <a href="#" @click.prevent="$emit('view-more')">View more →</a>
          </div>
        </div>
        <div v-if="stats.favourites.items.length === 0" style="font-size:0.78rem; color:var(--color-muted,#888);">No favourites visible to you.</div>
        <div v-else class="manga-row" v-drag-scroll>
          <div v-for="fav in stats.favourites.items" :key="fav.library_id + ':' + fav.manga_id"
               class="manga-thumb" @click="$emit('open-manga', fav.library_id, fav.manga_id)">
            <div class="cover">
              <img v-if="fav.cover_url" :src="fav.cover_url" loading="lazy" :alt="fav.title" />
              <span v-else>No Cover</span>
            </div>
            <div class="card-body">
              <div class="thumb-title" v-text="fav.title"></div>
            </div>
          </div>
        </div>
      </div>
    </div>
  `,
};

// ── DRAG TO SCROLL DIRECTIVE (same behavior as the manga-list rows) ──
const vDragScroll = {
  mounted(el) {
    let isDown = false;
    let startX, scrollLeft;
    el.addEventListener('dragstart', (e) => { e.preventDefault(); });
    el.addEventListener('mousedown', (e) => {
      e.preventDefault();
      isDown = true;
      el.classList.add('dragging');
      startX = e.pageX - el.offsetLeft;
      scrollLeft = el.scrollLeft;
    });
    document.addEventListener('mouseup', () => { isDown = false; el.classList.remove('dragging'); });
    el.addEventListener('mousemove', (e) => {
      if (!isDown) return;
      e.preventDefault();
      el.scrollLeft = scrollLeft - (e.pageX - el.offsetLeft - startX) * 1.5;
    });
  },
};

createApp({
  components: { DonutChart, CommunityUserPanel },
  data() {
    return {
      // ── SECTION NAV ──
      activeSection: 'general',

      // ── DATA PATH ──
      dataPath: '',
      dataPathSaved: false,
      dataPathStatus: { msg: '', type: '' },

      // ── SERVER CONNECTION ──
      serverUrl:       localStorage.getItem('kinsho_server_url') || '',
      serverUrlStatus: { msg: '', type: '' },
      isNativeApp:     !!(window.__TAURI__ || (window.Capacitor && window.Capacitor.isNative)),
      // Android app bridge (window.KinshoLocal): the tablet's own download folder.
      tabletBridge:    !!window.KinshoLocal && !!window.KinshoLocal.pickFolder,
      tabletFolder:    '',
      isLoggedIn:      false,
      loginUsername:   '',
      loginPassword:   '',
      loginStatus:     { msg: '', type: '' },

      // ── LIBRARIES ──
      libraries: [],
      libStatus: { msg: '', type: '' },
      nextId: 1,
      existingLibraryIds: new Set(),
      scanStatus: {},
      metaScanStatus: {},
      comicInfoStatus: {},
      comicInfoPrompt: null,  // { lib, folders, existing } while the overwrite question is open
      // Automatic fetch sources: which provider each detail comes from (one per detail)
      META_FIELDS: [{ id: 'description', label: 'Description' }, { id: 'genres', label: 'Genres' },
                    { id: 'tags', label: 'Tags' }, { id: 'cover', label: 'Cover' }],
      META_PROVIDERS: [{ id: 'anilist', label: 'AniList' }, { id: 'mangadex', label: 'MangaDex' },
                       { id: 'mangaupdates', label: 'MangaUpdates' }],
      metadataSources: { description: 'anilist', cover: 'mangadex', genres: 'mangaupdates', tags: 'mangaupdates' },
      metadataSourcesStatus: { msg: '', type: '' },
      hiddenLibraries: [],
      libraryVisibilityStatus: { msg: '', type: '' },
      pageCounts: {},        // library_id (string) -> {total_pages, total_chapters, total_volumes}
      pageCountsGrand: null, // null while unloaded, so the UI can tell "loading" from "zero"

      // ── AUTO-RESCAN + SCAN ACTIVITY (admin) ──
      autoRescanEnabled: true,
      autoRescanStatus:  { msg: '', type: '' },
      watchFoldersEnabled: true,
      watchFoldersStatus:  '',
      watchFoldersSave:    { msg: '', type: '' },
      googleBooksKey:    '',
      googleBooksKeySet: false,
      googleBooksStatus: { msg: '', type: '' },
      scanActivity:      { scanning: false, libraries: [] },

      // ── LOCAL ASSETS (admin) ──
      localAssetsAvailable:   false,
      localAssetsDownloading: false,
      localAssetsStatus:      { msg: '', type: '' },

      // ── USERNAME ──
      username:           '',
      currentPassword:    '',
      newPassword:        '',
      passwordStatus:     { msg: '', type: '' },
      mustChangePassword: false,
      // Self-service username change -- separate fields from newUsername
      // (that one's the admin "create user" form's field, a different
      // feature entirely).
      renameUsernameInput:    '',
      renameUsernamePassword: '',
      usernameStatus:         { msg: '', type: '' },

      // ── BACKDROP ──
      backdropList:   true,
      backdropDetail: true,
      lockBackdrop:   false,
      backdropStatus: { msg: '', type: '' },

      // ── BLE SCROLLER ──
      hideBleScroller:   true,
      bleScrollerStatus: { msg: '', type: '' },

      // ── ROWS: library page rows hidden, and the detail pages' Similar manga ──
      hiddenLibraryRows:      [],
      showSimilarRow:         true,
      rowsStatus:             { msg: '', type: '' },
      LIBRARY_ROW_CHOICES: [
        { id: 'lastRead',   label: 'Last Read' },
        { id: 'random',     label: 'Random' },
        { id: 'suggested',  label: 'Suggested for you' },
        { id: 'favourites', label: 'Favourites' },
      ],

      // ── COLLECTIONS PREFERENCES ──
      showCollectionsRow:     true,
      hideAdminCollections:   false,
      collectionsPrefsStatus: { msg: '', type: '' },

      // ── ACCENT COLORS ──
      BUILTIN_THEMES: [
        { name: 'Midnight Red',  primary: '#e94560', secondary: '#1d1113', background: '#120b0d', text: '#f0f0f0', bg_image: null },
        { name: 'Ocean Deep',    primary: '#38bdf8', secondary: '#0d1e2e', background: '#060f1c', text: '#e2f0fb', bg_image: null },
        { name: 'Forest Ink',    primary: '#4ade80', secondary: '#141d16', background: '#0b130d', text: '#e6f4ea', bg_image: null },
        { name: 'Amber Noir',    primary: '#f59e0b', secondary: '#1c1608', background: '#0f0c07', text: '#fdf3dc', bg_image: null },
        { name: 'Royal Dusk',    primary: '#a78bfa', secondary: '#1a1228', background: '#0e0a1a', text: '#ede9fe', bg_image: null },
      ],
      activeTheme: 'Midnight Red',
      themeStatus: { msg: '', type: '' },

      // ── VISUAL THEME ──
      activeVisualTheme: 'default',
      visualThemeStatus: { msg: '', type: '' },

      // ── CUSTOM CSS EDITOR ──
      showCssEditor:         false,
      cssEditorName:         '',
      cssEditorContent:      '',
      customThemes:          {},
      activeCustomThemeName: '',
      CSS_EDITOR_DEFAULT_TEMPLATE: [
        '/* ---- Page: Home ---- */',
        '',
        '',
        '/* ---- Page: Manga Detail & Volume Detail ---- */',
        '',
        '',
        '/* ---- Page: Chapter Reader ---- */',
        '',
        '',
        '/* ---- Global ---- */',
        '',
      ].join('\n'),

      // ── ANALYTICS ──
      analyticsLoading:       false,
      analyticsSessions:      [],
      analyticsTotalMinutes:  0,
      analyticsPrecision:     'month',
      analyticsSelectedYear:  new Date().getFullYear(),
      analyticsSelectedMonth: new Date().getMonth() + 1,
      analyticsSelectedDay:   localDayStr(new Date()),
      _graphDragStartX:       null,
      _graphDragDelta:        0,
      // admin reading stats
      adminStatsUsers:        [],
      adminStatsExpanded:     null,
      adminStatsLoading:      false,

      // ── ROLE / MY PERMISSIONS ──
      isAdmin:       false,
      myPermissions: {},

      // ── ADMIN: INTEGRITY ISSUES ──
      integrityIssues:      [],
      integrityIssueCount:  0,
      issuesTab:            'corrupt',
      missingIssues:        [],
      integrityRechecking:  false,   // Recheck All (bulk) in progress
      recheckingIssueId:    null,    // single-row Recheck currently in progress, if any
      integrityStatus:      { msg: '', type: '' },

      // ── COMMUNITY (everyone, not admin-gated) ──
      communityUsersList:     [],   // usernames only -- cheap, loaded once
      communityLoading:       false,
      expandedCommunityUsers: [],   // multiple rows can stay open at once, to compare
      communityUserStats:     {},   // username -> stats, fetched fresh on every expand
      communityUserLoading:   {},   // username -> bool, per-row loading state
      communitySelf:          null, // the current account's own stats

      // ── ADMIN: USER PERMISSIONS ──
      allUsers:           [],
      userPermissions:    {},
      expandedUser:       null,
      userSearch:         '',
      permStatus:         { msg: '', type: '' },
      // blocked-tag search per expanded user
      blockedTagInput:       '',
      blockedTagSuggestions: [],
      allTagsList:           [],

      // ── ADMIN: CREATE USER ──
      newUsername:      '',
      newUserPassword:  '',
      newRole:          'user',
      createUserStatus: { msg: '', type: '' },
    };
  },

  computed: {
    visibleLibraries() {
      if (this.isAdmin) return this.libraries;
      const libPerms = (this.myPermissions && this.myPermissions.libraries) || {};
      return this.libraries.filter(lib => libPerms[String(lib.id)] !== false);
    },
    filteredUsers() {
      const q = this.userSearch.trim().toLowerCase();
      if (!q) return this.allUsers;
      return this.allUsers.filter(u => u.username.toLowerCase().includes(q));
    },
    analyticsAvailableYears() {
      const years = new Set(this.analyticsSessions.map(s => sessionDate(s.start).getFullYear()));
      years.add(new Date().getFullYear());
      return [...years].sort((a, b) => b - a);
    },
    analyticsPeriodTotal() {
      const s = this.analyticsSessions;
      if (this.analyticsPrecision === 'year') {
        return s.filter(e => sessionDate(e.start).getFullYear() === this.analyticsSelectedYear)
                .reduce((n, e) => n + (e.minutes || 0), 0);
      }
      if (this.analyticsPrecision === 'month') {
        return s.filter(e => {
          const d = sessionDate(e.start);
          return d.getFullYear() === this.analyticsSelectedYear && d.getMonth() + 1 === this.analyticsSelectedMonth;
        }).reduce((n, e) => n + (e.minutes || 0), 0);
      }
      return s.filter(e => localDayStr(sessionDate(e.start)) === this.analyticsSelectedDay)
               .reduce((n, e) => n + (e.minutes || 0), 0);
    },
  },

  async mounted() {
    if (this.tabletBridge) {
      const readFolder = () => { try { this.tabletFolder = window.KinshoLocal.folder() || ''; } catch (e) {} };
      readFolder();
      document.addEventListener('visibilitychange', readFolder);   // back from the folder picker
      window.addEventListener('focus', readFolder);
    }
    await this.$nextTick();
    this.loadSettings();
    this.loadPageCounts();
    await this.loadAccount();
  },

  methods: {
    pickTabletFolder() { try { window.KinshoLocal.pickFolder(); } catch (e) {} },

    goBack() {
      window.kinshoGoBack('/');
    },

    saveServerUrl() {
      let url = this.serverUrl.trim();
      if (!url) return;
      if (!url.startsWith('http://') && !url.startsWith('https://')) url = 'http://' + url;
      url = url.replace(/\/$/, '');
      this.serverUrl = url;
      localStorage.setItem('kinsho_server_url', url);
      window.API_BASE = url;
      this.serverUrlStatus = { msg: '✓ Saved.', type: 'ok' };
      setTimeout(() => { this.serverUrlStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── LOGIN FROM SETTINGS (local mode) ──
    async loginFromSettings() {
      const username = this.loginUsername.trim();
      const password = this.loginPassword;
      if (!username || !password) {
        this.loginStatus = { msg: 'Please fill in both fields.', type: 'err' };
        return;
      }
      try {
        const res  = await fetch(apiUrl('/api/auth/login'), {
          method:      'POST',
          headers:     { 'Content-Type': 'application/json' },
          credentials: 'include',
          body:        JSON.stringify({ username, password }),
        });
        const data = await res.json();
        if (data.ok) {
          localStorage.removeItem('kinsho_local_mode');
          window.KINSHO_LOCAL  = false;
          this.loginStatus     = { msg: '✓ Logged in.', type: 'ok' };
          this.loginUsername   = '';
          this.loginPassword   = '';
          // Reload account state
          await this.loadAccount();
        } else {
          this.loginStatus = { msg: data.error || 'Login failed.', type: 'err' };
        }
      } catch {
        this.loginStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.loginStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── LOAD ACCOUNT SETTINGS ──
    async loadAccount() {
      // If in local mode with no server configured, skip auth entirely
      if (window.KINSHO_LOCAL && !window.API_BASE) {
        this.isLoggedIn = false;
        await this.loadAnalytics();
        return;
      }
      try {
        const res  = await fetch(apiUrl('/api/auth/me'));
        const data = await res.json();
        if (data.ok) {
          this.isLoggedIn         = true;
          this.username           = data.username;
          this.isAdmin            = data.role === 'admin';
          this.myPermissions      = data.permissions || {};
          this.mustChangePassword = !!data.must_change_password;
        } else {
          this.isLoggedIn = false;
          this.username   = '';
        }
      } catch (e) {
        this.isLoggedIn = false;
        this.username   = '';
        console.error('Failed to load account info:', e);
      }
      if (this.isLoggedIn && this.isAdmin) {
        await this.loadUserPermissions();
        await this.loadAdminStats();
        await this.loadIntegrityIssues();
        await this.loadMissingIssues();
      }
      if (this.isLoggedIn) {
        // Not admin-gated -- regular users get the same progress bar, just
        // filtered server-side to libraries they can access (see
        // /api/scan/activity). Kept live for the whole page visit (not
        // just while the Libraries section is open) so anyone who checks
        // Settings for any reason still sees an in-progress scan -- for an
        // admin this answers "is it safe to update/restart the container
        // right now"; for a regular user it's just visibility into why
        // content might be temporarily incomplete.
        await this.loadScanActivity();
        setInterval(() => this.loadScanActivity(), 4000);
      }
      await this.loadAnalytics();
    },
 
    async changePassword() {
      const current = this.currentPassword.trim();
      const next    = this.newPassword.trim();
      if (!current || !next) return;
 
      try {
        const res  = await fetch(apiUrl('/api/auth/change-password'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ current_password: current, new_password: next }),
        });
        const data = await res.json();
        if (data.ok) {
          // The password change just invalidated this session server-side
          // (every session, including this one) — send the user to a real
          // login with the new password instead of continuing on a session
          // that's already dead, same as logout()/logoutEverywhere().
          window.location.href = '/login';
          return;
        } else {
          this.passwordStatus = { msg: data.error || 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.passwordStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.passwordStatus = { msg: '', type: '' }; }, 3000);
    },
 
    async changeUsername() {
      const newUsername = this.renameUsernameInput.trim().toLowerCase();
      const password     = this.renameUsernamePassword.trim();
      if (!newUsername || !password) return;

      try {
        const res  = await fetch(apiUrl('/api/auth/change-username'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ current_password: password, new_username: newUsername }),
        });
        const data = await res.json();
        if (data.ok) {
          // Unlike changePassword(), this never invalidates the session --
          // the server updates it in place to the new username, so there's
          // nothing to re-login for. Just reflect the new name locally.
          this.username                = data.username;
          this.renameUsernameInput     = '';
          this.renameUsernamePassword  = '';
          this.usernameStatus = { msg: '✓ Username updated.', type: 'ok' };
        } else {
          this.usernameStatus = { msg: data.error || 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.usernameStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.usernameStatus = { msg: '', type: '' }; }, 3000);
    },

    async logout() {
      await fetch(apiUrl('/api/auth/logout'), { method: 'POST' });
      window.location.href = '/login';
    },

    async logoutEverywhere() {
      if (!await kinshoConfirm('End every other logged-in session for this account?')) return;
      await fetch(apiUrl('/api/auth/logout-everywhere'), { method: 'POST' });
      window.location.href = '/login';
    },

    // ── LOAD SETTINGS FROM API ──
    async loadSettings() {
      try {
        const res = await fetch(apiUrl('/api/settings'));
        const data = await res.json();

        if (data.data_path) {
          this.dataPath = data.data_path;
          this.dataPathSaved = true;
        }

        if (data.libraries && data.libraries.length > 0) {
          this.libraries = data.libraries.map(lib => ({
            ...lib,
            paths: lib.paths ?? (lib.path ? [lib.path] : ['']),
          }));
          this.nextId = data.libraries.length > 0 ? Math.max(...data.libraries.map(l => l.id)) + 1 : 1;
          // Snapshot of which library ids already existed server-side at
          // load time -- addLibrary() pushes new ones with ids >= nextId,
          // which are never in this set, so the flat-scan checkbox can tell
          // "brand new, still editable" apart from "already saved, locked"
          // without needing a separate flag on the library object itself.
          this.existingLibraryIds = new Set(this.libraries.map(l => l.id));
        }
        this.activeTheme = data.active_theme || 'Midnight Red';
        if (!this.BUILTIN_THEMES.find(t => t.name === this.activeTheme)) {
          this.activeTheme = 'Midnight Red';
        }
        this.backdropList           = data.backdrop_list            !== false;
        this.backdropDetail         = data.backdrop_detail          !== false;
        this.lockBackdrop           = data.lock_backdrop            === true;
        this.hideBleScroller        = data.hide_ble_scroller         !== false;
        this.hiddenLibraries        = (data.hidden_libraries || []).map(String);
        this.showCollectionsRow     = data.show_collections_row     !== false;
        this.hiddenLibraryRows      = data.hidden_library_rows      || [];
        this.showSimilarRow         = data.show_similar_row         !== false;
        this.hideAdminCollections   = data.hide_admin_collections   === true;
        if (data.metadata_fetch_sources) this.metadataSources = { ...data.metadata_fetch_sources };
        this.autoRescanEnabled      = data.auto_rescan_enabled      !== false;
        this.watchFoldersEnabled    = data.watch_folders_enabled    !== false;
        this.watchFoldersStatus     = data.watch_folders_status ? 'Now: ' + data.watch_folders_status : '';
        this.googleBooksKeySet      = !!data.google_books_key_set;
        this.localAssetsAvailable   = !!data.local_assets_available;
        this.activeVisualTheme      = data.active_visual_theme      || 'default';
        this.activeCustomThemeName  = data.active_custom_theme_name || '';
        this.customThemes           = data.custom_themes            || {};
        if (this.activeVisualTheme === 'custom' && this.activeCustomThemeName && this.customThemes[this.activeCustomThemeName]) {
          this.applyCustomThemeLocally(this.customThemes[this.activeCustomThemeName]);
        }
      } catch (e) {
        console.error('Failed to load settings:', e);
      }
    },

    // ── PAGE/CHAPTER/VOLUME COUNTS (Libraries section) ──
    async loadPageCounts() {
      try {
        const res  = await fetch(apiUrl('/api/settings/page-counts'));
        const data = await res.json();
        const byLib = {};
        for (const lib of (data.libraries || [])) {
          const pagesRead = lib.pages_read ?? 0;
          byLib[String(lib.library_id)] = {
            pages:     lib.total_pages,
            chapters:  lib.total_chapters,
            volumes:   lib.total_volumes,
            pagesRead,
            // Diminishes as more chapters are added than the user has read
            // yet -- expected, not a bug (see settings.html's Libraries tab).
            readPct:   lib.total_pages ? Math.round(pagesRead / lib.total_pages * 100) : 0,
          };
        }
        this.pageCounts = byLib;
        const grandPagesRead = data.grand_pages_read ?? 0;
        this.pageCountsGrand = {
          pages:     data.grand_total_pages    ?? 0,
          chapters:  data.grand_total_chapters ?? 0,
          volumes:   data.grand_total_volumes  ?? 0,
          pagesRead: grandPagesRead,
          readPct:   data.grand_total_pages ? Math.round(grandPagesRead / data.grand_total_pages * 100) : 0,
        };
      } catch (e) {
        console.error('Failed to load page counts:', e);
      }
    },

    // ── SAVE DATA PATH ──
    async saveDataPath() {
      const path = this.dataPath.trim();
      if (!path) return;

      try {
        const res = await fetch(apiUrl('/api/settings/data-path'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ data_path: path }),
        });
        const data = await res.json();

        if (data.ok) {
          this.dataPathSaved = true;
          this.dataPathStatus = { msg: '✓ Saved successfully.', type: 'ok' };
        } else {
          this.dataPathStatus = { msg: 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.dataPathStatus = { msg: 'Could not reach server.', type: 'err' };
      }

      // Clear status after 3 seconds
      setTimeout(() => { this.dataPathStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── ADD LIBRARY ──
    addLibrary() {
      this.libraries.push({ id: this.nextId++, name: '', paths: [''], flat_scan: false, auto_extract: false, rename_volumes: false });
    },

    addPath(lib) {
      lib.paths.push('');
    },

    async removePath(lib, pathIndex) {
        if (lib.paths.length <= 1) return;
        const removedPath = lib.paths[pathIndex];
        lib.paths.splice(pathIndex, 1);
        try {
            await fetch(apiUrl('/api/settings/libraries'), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ libraries: this.libraries }),
            });
            await fetch(apiUrl('/api/libraries/remove-path-covers'), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ library_id: lib.id, removed_path: removedPath }),
            });
        } catch (e) {
            console.error('Failed to remove path:', e);
        }
    },

    // ── REMOVE LIBRARY ──
    async removeLibrary(index) {
      this.libraries.splice(index, 1);
      try {
        await fetch(apiUrl('/api/settings/libraries'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ libraries: this.libraries }),
        });
      } catch (e) {
        console.error('Failed to persist library removal:', e);
      }
    },

    // ── AUTO-RESCAN TOGGLE ──
    // Only gates the unattended 12-hour background rescan -- the per-library
    // Reload button below and the startup corruption self-heal both still
    // work regardless of this setting.
    async saveAutoRescan() {
      try {
        await fetch(apiUrl('/api/admin/settings/auto-rescan'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ enabled: this.autoRescanEnabled }),
        });
        this.autoRescanStatus = { msg: '✓ Saved.', type: 'ok' };
      } catch (e) {
        this.autoRescanStatus = { msg: 'Failed to save.', type: 'err' };
      }
      setTimeout(() => { this.autoRescanStatus = { msg: '', type: '' }; }, 3000);
    },

    // Folder watching (library_watch.py): a change in a library or manga
    // folder queues that library's scan.
    async saveWatchFolders() {
      try {
        const r = await fetch(apiUrl('/api/admin/settings/watch-folders'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ enabled: this.watchFoldersEnabled }),
        });
        if (!r.ok) throw new Error(r.status);
        this.watchFoldersSave = { msg: '✓ Saved.', type: 'ok' };
        this.watchFoldersStatus = '';
      } catch (e) {
        this.watchFoldersSave = { msg: 'Failed to save.', type: 'err' };
      }
      setTimeout(() => { this.watchFoldersSave = { msg: '', type: '' }; }, 3000);
    },

    // ── SCAN ACTIVITY (any library currently scanning, with progress) ──
    async loadScanActivity() {
      try {
        const res  = await fetch(apiUrl('/api/scan/activity'));
        const data = await res.json();
        this.scanActivity = data;
      } catch (e) {
        // leave the last known state on a transient fetch failure
      }
    },

    scanProgressPct(lib) {
      return Math.max(0, Math.min(100, Math.round((lib.processed / Math.max(lib.total, 1)) * 100)));
    },

    // ── PERSIST THE CURRENT LIBRARIES ARRAY (no scan, no status message) ──
    async _persistLibraries() {
        const res = await fetch(apiUrl('/api/settings/libraries'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ libraries: this.libraries }),
        });
        return await res.json();
    },

    // ── TRIGGER SCAN FOR ONE LIBRARY (assumes already saved) ──
    async _triggerScan(lib) {
        this.scanStatus = { ...this.scanStatus, [lib.id]: { msg: 'Scanning...', type: 'scanning' } };
        try {
            await fetch(apiUrl(`/api/scan/${lib.id}`), { method: 'POST' });
            this.pollScanStatus(lib.id);
        } catch (e) {
            this.scanStatus = { ...this.scanStatus, [lib.id]: { msg: 'Scan failed.', type: 'err' } };
        }
    },

    // ── "↺ Reload scan" BUTTON ON ONE LIBRARY CARD ──
    async scanLibrary(lib) {
        // Saves the current libraries array first -- this button sits right
        // next to per-library checkboxes (auto_extract in particular, which,
        // unlike flat_scan, is meant to be toggled on an existing library at
        // any time), and the scan reads whatever's actually persisted
        // server-side. Without this, toggling a checkbox and clicking
        // Reload scan silently scanned with the OLD saved value, and
        // navigating away afterward showed the checkbox reverted (it was
        // never actually saved) -- confirmed live, reported as "nothing
        // happened" and "checkbox got deselected".
        //
        // Only admins can edit library settings at all (POST
        // /api/settings/libraries is admin-gated server-side) -- a non-admin
        // has this same button on their own read-only library card, with no
        // editable fields to save, so skip straight to the scan for them
        // rather than firing a save request that would just come back 403.
        if (this.isAdmin) {
            await this._persistLibraries();
        }
        await this._triggerScan(lib);
    },

    // ── BULK METADATA SCAN FOR ONE LIBRARY ──
    async scanLibraryMetadata(lib) {
        // What's fetched, and from where, is the Automatic fetch sources table
        if (!Object.keys(this.metadataSources).length) {
            this.metaScanStatus = { ...this.metaScanStatus, [lib.id]: { msg: 'Tick at least one box in Automatic fetch sources first.', type: 'err' } };
            return;
        }
        this.metaScanStatus = { ...this.metaScanStatus, [lib.id]: { msg: 'Scanning…', type: 'scanning' } };
        try {
            const res  = await fetch(apiUrl(`/api/libraries/${lib.id}/scan-metadata`), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            });
            const data = await res.json();
            if (data.error) {
                this.metaScanStatus = { ...this.metaScanStatus, [lib.id]: { msg: data.error, type: 'err' } };
            } else {
                const parts = [`✓ ${data.auto_matched} matched`];
                if (data.ambiguous > 0) parts.push(`${data.ambiguous} with several exact matches (fetch those by hand)`);
                if (data.no_match  > 0) parts.push(`${data.no_match} unresolved`);
                if (data.skipped   > 0) parts.push(`${data.skipped} skipped`);
                if (data.errors    > 0) parts.push(`${data.errors} errors`);
                this.metaScanStatus = { ...this.metaScanStatus, [lib.id]: { msg: parts.join(' · '), type: 'ok' } };
            }
        } catch (e) {
            this.metaScanStatus = { ...this.metaScanStatus, [lib.id]: { msg: 'Scan failed.', type: 'err' } };
        }
    },

    // ── SAVE METADATA TO COMICINFO.XML ──
    // Asks first when some manga folders already have one: rewrite all, or
    // only write the missing ones.
    async startComicInfoExport(lib) {
        const setStatus = (msg, type) => { this.comicInfoStatus = { ...this.comicInfoStatus, [lib.id]: { msg, type } }; };
        setStatus('Checking…', 'scanning');
        try {
            const res  = await fetch(apiUrl(`/api/libraries/${lib.id}/comicinfo-status`));
            const data = await res.json();
            if (data.error) { setStatus(data.error, 'err'); return; }
            if (data.folders === 0) { setStatus('No manga folders in this library.', 'err'); return; }
            if (data.existing > 0) {
                setStatus('', '');
                this.comicInfoPrompt = { lib, folders: data.folders, existing: data.existing };
                return;
            }
        } catch (e) {
            setStatus('Could not reach server.', 'err');
            return;
        }
        await this.runComicInfoExport(lib, false);
    },

    async runComicInfoExport(lib, overwrite) {
        this.comicInfoPrompt = null;
        const setStatus = (msg, type) => { this.comicInfoStatus = { ...this.comicInfoStatus, [lib.id]: { msg, type } }; };
        setStatus('Saving…', 'scanning');
        try {
            const res  = await fetch(apiUrl(`/api/libraries/${lib.id}/export-comicinfo`), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ overwrite }),
            });
            const data = await res.json();
            if (!res.ok) { setStatus(data.error || 'Failed.', 'err'); return; }
            const parts = [`✓ ${data.saved} saved`];
            if (data.existing  > 0) parts.push(`${data.existing} already had one`);
            if (data.empty     > 0) parts.push(`${data.empty} without metadata`);
            if (data.no_folder > 0) parts.push(`${data.no_folder} skipped (single archive, no folder)`);
            if (data.failed    > 0) parts.push(`${data.failed} failed: ${data.error}`);
            setStatus(parts.join(' · '), data.failed > 0 ? 'err' : 'ok');
        } catch (e) {
            setStatus('Could not reach server.', 'err');
        }
    },

    // ── POLL SCAN STATUS ──
    pollScanStatus(libraryId) {
        const interval = setInterval(async () => {
            try {
                const res = await fetch(apiUrl(`/api/scan/${libraryId}/status`));
                const data = await res.json();
                // A recheck stays running through auto-extraction and the
                // rescan after it (2026-09-29): say which part is going on.
                if (data.running) {
                    const msg = data.phase === 'extract'
                        ? `Extracting volumes ${data.processed} / ${data.total}…`
                        : data.phase === 'wait'
                            ? 'Waiting for the file transfer to finish…'
                            : 'Scanning...';
                    if (this.scanStatus[libraryId]?.msg !== msg) {
                        this.scanStatus = { ...this.scanStatus, [libraryId]: { msg, type: 'scanning' } };
                    }
                }
                if (!data.running && data.scanned) {
                    const d = new Date(data.last_scanned);
                    const timeStr = d.toLocaleTimeString();
                    const lib = this.libraries.find(l => l.id === libraryId);
                    const libName = lib ? lib.name : 'manga';
                    const libNamePlural = libName.endsWith('s') ? libName : `${libName}'s`;
                    this.scanStatus = {
                        ...this.scanStatus,
                        [libraryId]: { msg: `✓ ${data.manga_count} ${libNamePlural} found — scanned at ${timeStr}`, type: 'ok' }
                    };
                    this.loadPageCounts();
                    clearInterval(interval);
                }
            } catch (e) {
                clearInterval(interval);
            }
        }, 1500);
    },

    // ── SAVE LIBRARIES (+ rescan every one) ──
    async saveLibraries() {
      try {
        const data = await this._persistLibraries();

        if (data.ok) {
          this.libStatus = { msg: '✓ Libraries saved.', type: 'ok' };
          for (const lib of this.libraries) {
            // _triggerScan, not scanLibrary -- already saved once above,
            // no need for each library to re-save the same array again.
            await this._triggerScan(lib);
          }
        } else {
          this.libStatus = { msg: 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.libStatus = { msg: 'Could not reach server.', type: 'err' };
      }

      setTimeout(() => { this.libStatus = { msg: '', type: '' }; }, 3000);
    },

    async saveThemes() {
      const BUILTIN_THEMES = [
        { name: 'Midnight Red',  primary: '#e94560', secondary: '#1d1113', background: '#120b0d', text: '#f0f0f0' },
        { name: 'Ocean Deep',    primary: '#38bdf8', secondary: '#0d1e2e', background: '#060f1c', text: '#e2f0fb' },
        { name: 'Forest Ink',    primary: '#4ade80', secondary: '#141d16', background: '#0b130d', text: '#e6f4ea' },
        { name: 'Amber Noir',    primary: '#f59e0b', secondary: '#1c1608', background: '#0f0c07', text: '#fdf3dc' },
        { name: 'Royal Dusk',    primary: '#a78bfa', secondary: '#1a1228', background: '#0e0a1a', text: '#ede9fe' },
      ];
      const theme = BUILTIN_THEMES.find(t => t.name === this.activeTheme) || BUILTIN_THEMES[0];
      const r = document.documentElement;
      r.style.setProperty('--color-primary',    theme.primary);
      r.style.setProperty('--color-secondary',  theme.secondary);
      r.style.setProperty('--color-background', theme.background);
      r.style.setProperty('--color-text',       theme.text);
      r.style.setProperty('--color-border',     theme.secondary + 'aa');
      r.style.setProperty('--color-muted',      theme.text + '66');
      document.body.style.background = theme.background;
      try {
        const res = await fetch(apiUrl('/api/settings/themes'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ themes: this.BUILTIN_THEMES, active_theme: this.activeTheme }),
        });
        const data = await res.json();
        if (data.ok) {
          this.themeStatus = { msg: '✓ Theme saved.', type: 'ok' };
        } else {
          this.themeStatus = { msg: 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.themeStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.themeStatus = { msg: '', type: '' }; }, 3000);
    },

    async saveBackdrop(key) {
      try {
        const body = key === 'list'   ? { backdrop_list:   this.backdropList }
          : key === 'detail'          ? { backdrop_detail: this.backdropDetail }
          : { lock_backdrop: this.lockBackdrop };
        const res  = await fetch(apiUrl('/api/settings/backdrop'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify(body),
        });
        const data = await res.json();
        this.backdropStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.backdropStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.backdropStatus = { msg: '', type: '' }; }, 2000);
    },

    async downloadLocalAssets() {
      this.localAssetsDownloading = true;
      this.localAssetsStatus = { msg: 'Downloading Vue.js and fonts…', type: '' };
      try {
        const res  = await fetch(apiUrl('/api/admin/local-assets/download'), { method: 'POST' });
        const data = await res.json();
        this.localAssetsAvailable = !!data.available;
        this.localAssetsStatus = data.ok
          ? { msg: '✓ Downloaded — pages now load these locally.', type: 'ok' }
          : { msg: data.error || 'Download failed.', type: 'err' };
      } catch (e) {
        this.localAssetsStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      this.localAssetsDownloading = false;
    },

    async resetLocalAssets() {
      if (!await kinshoConfirm('Switch Vue.js and the theme font back to loading from the internet? The downloaded local copies will be deleted.')) {
        return;
      }
      this.localAssetsDownloading = true;
      this.localAssetsStatus = { msg: '', type: '' };
      try {
        const res  = await fetch(apiUrl('/api/admin/local-assets/reset'), { method: 'POST' });
        const data = await res.json();
        this.localAssetsAvailable = !!data.available;
        this.localAssetsStatus = { msg: 'Switched back to loading from the internet.', type: 'ok' };
      } catch (e) {
        this.localAssetsStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      this.localAssetsDownloading = false;
    },

    async saveBleScrollerPref() {
      try {
        const res  = await fetch(apiUrl('/api/settings/ble-scroller'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ hide_ble_scroller: this.hideBleScroller }),
        });
        const data = await res.json();
        this.bleScrollerStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.bleScrollerStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.bleScrollerStatus = { msg: '', type: '' }; }, 2000);
    },

    isLibraryHidden(lib) {
      return this.hiddenLibraries.includes(String(lib.id));
    },

    async toggleLibraryVisibility(lib) {
      const key    = String(lib.id);
      const hidden = !this.hiddenLibraries.includes(key);
      if (hidden) this.hiddenLibraries.push(key);
      else this.hiddenLibraries = this.hiddenLibraries.filter(id => id !== key);
      try {
        const res  = await fetch(apiUrl('/api/settings/library-visibility'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ library_id: lib.id, hidden }),
        });
        const data = await res.json();
        this.libraryVisibilityStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.libraryVisibilityStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.libraryVisibilityStatus = { msg: '', type: '' }; }, 2000);
    },

    // A library page row on (shown) or off (hidden).
    toggleLibraryRow(id, shown) {
      const hidden = new Set(this.hiddenLibraryRows);
      if (shown) hidden.delete(id); else hidden.add(id);
      this.hiddenLibraryRows = this.LIBRARY_ROW_CHOICES.map(r => r.id).filter(r => hidden.has(r));
      try { localStorage.setItem('kinsho_hidden_rows', JSON.stringify(this.hiddenLibraryRows)); } catch (e) {}
      this.saveRowsPrefs();
    },

    async saveRowsPrefs() {
      try {
        const res  = await fetch(apiUrl('/api/settings/rows'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({
            hidden_library_rows: this.hiddenLibraryRows,
            show_similar_row:    this.showSimilarRow,
          }),
        });
        const data = await res.json();
        this.rowsStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.rowsStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.rowsStatus = { msg: '', type: '' }; }, 2000);
    },

    async saveCollectionsPrefs() {
      try {
        const res  = await fetch(apiUrl('/api/settings/collections-prefs'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({
            show_collections_row:   this.showCollectionsRow,
            hide_admin_collections: this.hideAdminCollections,
          }),
        });
        const data = await res.json();
        this.collectionsPrefsStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.collectionsPrefsStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.collectionsPrefsStatus = { msg: '', type: '' }; }, 2000);
    },

    async saveVisualTheme() {
      document.documentElement.setAttribute('data-theme', this.activeVisualTheme);
      // Remove any custom style when switching away from custom
      if (this.activeVisualTheme !== 'custom') {
        document.getElementById('custom-theme-style')?.remove();
      }
      try {
        const res  = await fetch(apiUrl('/api/settings/visual-theme'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ active_visual_theme: this.activeVisualTheme }),
        });
        const data = await res.json();
        this.visualThemeStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.visualThemeStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.visualThemeStatus = { msg: '', type: '' }; }, 2000);
    },

    // ── METADATA FETCH PRIORITY (admin, affects only the bulk/automatic scan) ──
    async saveGoogleBooksKey() {
      try {
        const res  = await fetch(apiUrl('/api/admin/settings/google-books-key'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ key: this.googleBooksKey.trim() }),
        });
        const data = await res.json();
        if (data.ok) {
          this.googleBooksKeySet = !!this.googleBooksKey.trim();
          this.googleBooksKey = '';
          this.googleBooksStatus = { msg: this.googleBooksKeySet ? '✓ Saved.' : '✓ Removed.', type: 'ok' };
        } else {
          this.googleBooksStatus = { msg: data.error || 'Something went wrong.', type: 'err' };
        }
      } catch (e) {
        this.googleBooksStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.googleBooksStatus = { msg: '', type: '' }; }, 3000);
    },

    /** Ticks or unticks one box of the Automatic fetch sources table. One provider per
        detail: ticking a box unticks the same detail on the other providers. */
    async setMetadataSource(field, provider, checked) {
      const next = { ...this.metadataSources };
      if (checked) next[field] = provider;
      else if (next[field] === provider) delete next[field];
      const before = this.metadataSources;
      this.metadataSources = next;
      try {
        const res  = await fetch(apiUrl('/api/settings/metadata-sources'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ sources: next }),
        });
        const data = await res.json();
        if (data.ok) this.metadataSourcesStatus = { msg: '✓ Saved.', type: 'ok' };
        else { this.metadataSources = before; this.metadataSourcesStatus = { msg: data.error || 'Something went wrong.', type: 'err' }; }
      } catch (e) {
        this.metadataSources = before;
        this.metadataSourcesStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.metadataSourcesStatus = { msg: '', type: '' }; }, 3000);
    },

    onCustomThemeClick() {
      // Always open the editor when Custom radio is clicked
      this.activeVisualTheme = 'custom';
      this.openCssEditor();
    },

    openCssEditor() {
      // Pre-load active custom theme if one exists, otherwise start blank
      if (this.activeCustomThemeName && this.customThemes[this.activeCustomThemeName]) {
        this.cssEditorName    = this.activeCustomThemeName;
        this.cssEditorContent = this.customThemes[this.activeCustomThemeName];
      } else {
        this.cssEditorName    = '';
        this.cssEditorContent = this.CSS_EDITOR_DEFAULT_TEMPLATE;
      }
      this.showCssEditor = true;
    },

    loadCustomTheme(name) {
      this.cssEditorName    = name;
      this.cssEditorContent = this.customThemes[name] || '';
    },

    async saveCssTheme() {
      const name = this.cssEditorName.trim();
      if (!name) return;
      const css = this.cssEditorContent;
      try {
        await fetch(apiUrl('/api/settings/custom-themes'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ name, css }),
        });
        this.customThemes = { ...this.customThemes, [name]: css };
        this.activeCustomThemeName = name;
        this.activeVisualTheme     = 'custom';
        this.applyCustomThemeLocally(css);
        await fetch(apiUrl('/api/settings/visual-theme'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ active_visual_theme: 'custom', active_custom_theme_name: name }),
        });
        this.showCssEditor = false;
      } catch (e) {
        console.error('Failed to save custom theme:', e);
      }
    },

    async deleteCssTheme(name) {
      await fetch(apiUrl(`/api/settings/custom-themes/${encodeURIComponent(name)}`), { method: 'DELETE' });
      const updated = { ...this.customThemes };
      delete updated[name];
      this.customThemes = updated;
      if (this.activeCustomThemeName === name) {
        this.activeCustomThemeName = '';
        this.activeVisualTheme     = 'default';
        document.documentElement.setAttribute('data-theme', 'default');
        document.getElementById('custom-theme-style')?.remove();
        await fetch(apiUrl('/api/settings/visual-theme'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ active_visual_theme: 'default' }),
        });
      }
      // Reset editor to empty
      this.cssEditorName    = '';
      this.cssEditorContent = this.CSS_EDITOR_DEFAULT_TEMPLATE;
    },

    applyCustomThemeLocally(css) {
      let el = document.getElementById('custom-theme-style');
      if (!el) {
        el = document.createElement('style');
        el.id = 'custom-theme-style';
        document.head.appendChild(el);
      }
      el.textContent = css;
      document.documentElement.setAttribute('data-theme', 'custom');
    },

    async resetEditorToBlank() {
      this.cssEditorContent = this.CSS_EDITOR_DEFAULT_TEMPLATE;
    },

    async resetEditorToDefault() {
      try {
        const res = await fetch(apiUrl('/static/theme-default.css'));
        this.cssEditorContent = await res.text();
      } catch (e) {
        console.error('Failed to fetch the Default theme\'s CSS:', e);
      }
    },

    // ── ANALYTICS ──
    async loadAnalytics() {
      this.analyticsLoading = true;
      try {
        const res  = await fetch(apiUrl('/api/reading/stats'));
        const data = await res.json();
        if (data.ok) {
          this.analyticsSessions    = data.sessions     || [];
          this.analyticsTotalMinutes = data.total_minutes || 0;
        }
      } catch (e) {
        console.error('Failed to load analytics:', e);
      }
      this.analyticsLoading = false;
      await this.$nextTick();
      this.renderGraph();
    },

    formatMinutes(mins) {
      if (!mins) return '0 m';
      if (mins < 60) return mins + ' m';
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      return m > 0 ? `${h} h ${m} m` : `${h} h`;
    },

    monthName(m) {
      return ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][m - 1];
    },

    onPrecisionChange() {
      this.$nextTick(() => this.renderGraph());
    },

    analyticsPrev() {
      if (this.analyticsPrecision === 'day') {
        const d = new Date(this.analyticsSelectedDay + 'T00:00');
        d.setDate(d.getDate() - 1);
        this.analyticsSelectedDay = localDayStr(d);
      } else if (this.analyticsPrecision === 'month') {
        if (this.analyticsSelectedMonth === 1) { this.analyticsSelectedMonth = 12; this.analyticsSelectedYear--; }
        else this.analyticsSelectedMonth--;
      } else {
        this.analyticsSelectedYear--;
      }
      this.$nextTick(() => this.renderGraph());
    },

    analyticsNext() {
      if (this.analyticsPrecision === 'day') {
        const d = new Date(this.analyticsSelectedDay + 'T00:00');
        d.setDate(d.getDate() + 1);
        this.analyticsSelectedDay = localDayStr(d);
      } else if (this.analyticsPrecision === 'month') {
        if (this.analyticsSelectedMonth === 12) { this.analyticsSelectedMonth = 1; this.analyticsSelectedYear++; }
        else this.analyticsSelectedMonth++;
      } else {
        this.analyticsSelectedYear++;
      }
      this.$nextTick(() => this.renderGraph());
    },

    onGraphDragStart(e) { this._graphDragStartX = e.clientX; },
    onGraphDragMove()   { /* tracking handled on end */ },
    onGraphDragEnd(e) {
      if (this._graphDragStartX === null) return;
      const delta = e.clientX - this._graphDragStartX;
      this._graphDragStartX = null;
      if (Math.abs(delta) > 40) { if (delta > 0) this.analyticsPrev(); else this.analyticsNext(); }
    },
    onGraphTouchStart(e) { this._graphDragStartX = e.touches[0].clientX; },
    onGraphTouchMove()   { /* tracking handled on end */ },
    onGraphTouchEnd(e) {
      if (this._graphDragStartX === null) return;
      const delta = e.changedTouches[0].clientX - this._graphDragStartX;
      this._graphDragStartX = null;
      if (Math.abs(delta) > 40) { if (delta > 0) this.analyticsPrev(); else this.analyticsNext(); }
    },

    renderGraph() {
      const canvas = this.$refs.analyticsCanvas;
      if (!canvas) return;
      const parent = canvas.parentElement;
      const cssW   = parent.getBoundingClientRect().width || parent.offsetWidth || 400;
      const cssH   = 220;
      const dpr    = window.devicePixelRatio || 1;
      canvas.width        = Math.round(cssW * dpr);
      canvas.height       = Math.round(cssH * dpr);
      canvas.style.width  = cssW + 'px';
      canvas.style.height = cssH + 'px';
      const ctx = canvas.getContext('2d');
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, cssW, cssH);
      const st      = getComputedStyle(document.documentElement);
      const primary = st.getPropertyValue('--color-primary').trim()  || '#e94560';
      const textCol = st.getPropertyValue('--color-text').trim()     || '#f0f0f0';
      const muted   = st.getPropertyValue('--color-muted').trim()    || '#888888';
      const border  = st.getPropertyValue('--color-border').trim()   || '#2a2a2a';
      const pL = 44, pR = 16, pT = 20, pB = 28;
      const W  = cssW - pL - pR;
      const H  = cssH - pT - pB;
      if (W <= 0 || H <= 0) return;
      if      (this.analyticsPrecision === 'month') this._renderMonthGraph(ctx, primary, textCol, muted, border, pL, pT, W, H);
      else if (this.analyticsPrecision === 'year')  this._renderYearGraph (ctx, primary, textCol, muted, border, pL, pT, W, H);
      else                                           this._renderDayGraph  (ctx, primary, textCol, muted, border, pL, pT, W, H);
    },

    _drawGrid(ctx, muted, border, pL, pT, W, H, maxVal, steps = 4) {
      ctx.strokeStyle = border;
      ctx.lineWidth   = 0.5;
      ctx.fillStyle   = muted;
      ctx.font        = '9px Segoe UI, sans-serif';
      ctx.textAlign   = 'right';
      for (let i = 0; i <= steps; i++) {
        const y = pT + H - (i / steps) * H;
        ctx.beginPath(); ctx.moveTo(pL, y); ctx.lineTo(pL + W, y); ctx.stroke();
        ctx.fillText(Math.round((i / steps) * maxVal) + 'm', pL - 4, y + 3);
      }
    },

    _drawLine(ctx, primary, textCol, points) {
      if (points.length < 2) return;
      ctx.strokeStyle = primary;
      ctx.lineWidth   = 2;
      ctx.lineJoin    = 'round';
      ctx.beginPath();
      points.forEach((p, i) => { i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y); });
      ctx.stroke();
      for (const p of points) {
        if (p.v === 0) continue;
        ctx.fillStyle = primary;
        ctx.beginPath(); ctx.arc(p.x, p.y, 3, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = textCol;
        ctx.font      = 'bold 9px Segoe UI, sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(p.v + 'm', p.x, p.y - 7);
      }
    },

    _renderYearGraph(ctx, primary, textCol, muted, border, pL, pT, W, H) {
      const year    = this.analyticsSelectedYear;
      const byMonth = Array(12).fill(0);
      for (const s of this.analyticsSessions) {
        const d = sessionDate(s.start);
        if (d.getFullYear() === year) byMonth[d.getMonth()] += s.minutes || 0;
      }
      const maxVal = Math.max(...byMonth, 1);
      // Grid lines
      const steps = 4;
      ctx.font      = '9px Segoe UI, sans-serif';
      ctx.textAlign = 'right';
      for (let i = 0; i <= steps; i++) {
        const y = pT + H - (i / steps) * H;
        ctx.strokeStyle = border; ctx.lineWidth = 0.5;
        ctx.beginPath(); ctx.moveTo(pL, y); ctx.lineTo(pL + W, y); ctx.stroke();
        ctx.fillStyle = muted;
        ctx.fillText(Math.round((i / steps) * maxVal) + 'm', pL - 4, y + 3);
      }
      // Bars
      const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
      const gap    = Math.max(2, W / 12 * 0.2);
      const barW   = Math.max(4, W / 12 - gap);
      for (let i = 0; i < 12; i++) {
        const v  = byMonth[i];
        const cx = pL + (i + 0.5) / 12 * W;
        const x  = cx - barW / 2;
        const bH = Math.max(v > 0 ? 2 : 0, (v / maxVal) * H);
        const y  = pT + H - bH;
        ctx.fillStyle = primary + 'cc';
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, barW, bH, [3, 3, 0, 0]);
        else ctx.rect(x, y, barW, bH);
        ctx.fill();
        if (v > 0) {
          ctx.fillStyle = textCol;
          ctx.font      = 'bold 8px Segoe UI, sans-serif';
          ctx.textAlign = 'center';
          ctx.fillText(v + 'm', cx, y - 4);
        }
        ctx.fillStyle = muted;
        ctx.font      = '9px Segoe UI, sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(MONTHS[i], cx, pT + H + 14);
      }
      if (byMonth.every(v => v === 0)) {
        ctx.fillStyle = muted; ctx.font = '13px Segoe UI, sans-serif'; ctx.textAlign = 'center';
        ctx.fillText('No reading this year', pL + W / 2, pT + H / 2);
      }
    },

    _renderMonthGraph(ctx, primary, textCol, muted, border, pL, pT, W, H) {
      const year  = this.analyticsSelectedYear;
      const month = this.analyticsSelectedMonth;
      const days  = new Date(year, month, 0).getDate();
      const byDay = Array(days).fill(0);
      for (const s of this.analyticsSessions) {
        const d = sessionDate(s.start);
        if (d.getFullYear() === year && d.getMonth() + 1 === month)
          byDay[d.getDate() - 1] += s.minutes || 0;
      }
      const maxVal = Math.max(...byDay, 1);
      // Grid lines
      const steps = 4;
      ctx.font      = '9px Segoe UI, sans-serif';
      ctx.textAlign = 'right';
      for (let i = 0; i <= steps; i++) {
        const y = pT + H - (i / steps) * H;
        ctx.strokeStyle = border; ctx.lineWidth = 0.5;
        ctx.beginPath(); ctx.moveTo(pL, y); ctx.lineTo(pL + W, y); ctx.stroke();
        ctx.fillStyle = muted;
        ctx.fillText(Math.round((i / steps) * maxVal) + 'm', pL - 4, y + 3);
      }
      // Bars
      const gap  = Math.max(1, W / days * 0.15);
      const barW = Math.max(2, W / days - gap);
      const step = days > 20 ? 5 : days > 10 ? 2 : 1;
      for (let i = 0; i < days; i++) {
        const v  = byDay[i];
        const cx = pL + (i + 0.5) / days * W;
        const x  = cx - barW / 2;
        const bH = Math.max(v > 0 ? 2 : 0, (v / maxVal) * H);
        const y  = pT + H - bH;
        ctx.fillStyle = primary + 'cc';
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, barW, bH, [3, 3, 0, 0]);
        else ctx.rect(x, y, barW, bH);
        ctx.fill();
        if (v > 0 && barW >= 8) {
          ctx.fillStyle = textCol;
          ctx.font      = 'bold 8px Segoe UI, sans-serif';
          ctx.textAlign = 'center';
          ctx.fillText(v + 'm', cx, y - 4);
        }
        if (i % step === 0 || i === days - 1) {
          ctx.fillStyle = muted;
          ctx.font      = '9px Segoe UI, sans-serif';
          ctx.textAlign = 'center';
          ctx.fillText(i + 1, cx, pT + H + 14);
        }
      }
      if (byDay.every(v => v === 0)) {
        ctx.fillStyle = muted; ctx.font = '13px Segoe UI, sans-serif'; ctx.textAlign = 'center';
        ctx.fillText('No reading this month', pL + W / 2, pT + H / 2);
      }
    },

    _renderDayGraph(ctx, primary, textCol, muted, border, pL, pT, W, H) {
      const dayStr   = this.analyticsSelectedDay;
      const sessions = this.analyticsSessions.filter(s => localDayStr(sessionDate(s.start)) === dayStr);
      // Vertical grid lines per hour
      ctx.lineWidth = 0.5;
      for (let h = 0; h <= 24; h++) {
        const x = pL + (h / 24) * W;
        ctx.strokeStyle = (h % 6 === 0) ? border : border + '55';
        ctx.beginPath(); ctx.moveTo(x, pT); ctx.lineTo(x, pT + H); ctx.stroke();
        if (h % 3 === 0) {
          ctx.fillStyle = muted; ctx.font = '9px Segoe UI, sans-serif'; ctx.textAlign = 'center';
          ctx.fillText(h + ':00', x, pT + H + 14);
        }
      }
      // Baseline
      ctx.strokeStyle = border; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(pL, pT + H); ctx.lineTo(pL + W, pT + H); ctx.stroke();
      // Bars
      const barH = Math.max(24, Math.min(40, H * 0.55));
      const barY  = pT + (H - barH) / 2;
      for (const s of sessions) {
        const sd    = sessionDate(s.start);
        const sMins = sd.getHours() * 60 + sd.getMinutes();
        const eMins = Math.min(sMins + (s.minutes || 0), 24 * 60);
        const x1    = pL + (sMins / 1440) * W;
        const x2    = pL + (eMins / 1440) * W;
        const bW    = Math.max(x2 - x1, 2);
        ctx.fillStyle = primary + 'cc';
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x1, barY, bW, barH, 4);
        else ctx.rect(x1, barY, bW, barH);
        ctx.fill();
        if (bW > 16) {
          ctx.save();
          ctx.beginPath(); ctx.rect(x1, barY, bW, barH); ctx.clip();
          const maxChars = Math.max(1, Math.floor(bW / 6.5));
          const label    = s.manga_name.length > maxChars
            ? s.manga_name.slice(0, maxChars - 1) + '…'
            : s.manga_name;
          ctx.fillStyle = textCol; ctx.font = 'bold 9px Segoe UI, sans-serif'; ctx.textAlign = 'left';
          ctx.fillText(label, x1 + 4, barY + barH / 2 + 3.5);
          ctx.restore();
        }
      }
      if (sessions.length === 0) {
        ctx.fillStyle = muted; ctx.font = '13px Segoe UI, sans-serif'; ctx.textAlign = 'center';
        ctx.fillText('No reading sessions this day', pL + W / 2, pT + H / 2);
      }
    },

    // ── ADMIN READING STATS ──
    async loadAdminStats() {
      this.adminStatsLoading = true;
      try {
        const res  = await fetch(apiUrl('/api/reading/stats/all-users'));
        const data = await res.json();
        if (data.ok) this.adminStatsUsers = data.users;
      } catch (e) {
        console.error('Failed to load admin stats:', e);
      }
      this.adminStatsLoading = false;
    },

    toggleAdminStatsUser(username) {
      this.adminStatsExpanded = this.adminStatsExpanded === username ? null : username;
    },

    // ── COMMUNITY (everyone, not admin-gated) ──
    // The username list is cheap and only fetched once per visit (same as
    // before), but each user's actual stats -- including your own -- are
    // fetched fresh every time they're actually looked at (here, and again
    // in toggleCommunityUser below) rather than cached for the rest of the
    // page visit, so reading time/progress is never stale from an earlier
    // look this same session.
    async loadCommunity() {
      if (this.communityUsersList.length === 0) {
        this.communityLoading = true;
        try {
          const res  = await fetch(apiUrl('/api/community/users'));
          const data = await res.json();
          if (data.ok) this.communityUsersList = data.users;
        } catch (e) {
          console.error('Failed to load community user list:', e);
        }
        this.communityLoading = false;
      }
      try {
        const res  = await fetch(apiUrl('/api/community/self'));
        const data = await res.json();
        if (data.ok) this.communitySelf = data.stats;
      } catch (e) {
        console.error('Failed to load your own community stats:', e);
      }
    },

    // Rows stay independently expanded (no accordion collapse of one row
    // when another is opened) so multiple users' data can sit open side by
    // side for comparison. Every expand re-fetches that user's stats fresh,
    // even if this row was already opened earlier this visit.
    async toggleCommunityUser(username) {
      const idx = this.expandedCommunityUsers.indexOf(username);
      if (idx !== -1) {
        this.expandedCommunityUsers.splice(idx, 1);
        return;
      }
      this.expandedCommunityUsers.push(username);
      this.communityUserLoading[username] = true;
      try {
        const res  = await fetch(apiUrl('/api/community/' + encodeURIComponent(username) + '/stats'));
        const data = await res.json();
        if (data.ok) this.communityUserStats[username] = data.stats;
      } catch (e) {
        console.error('Failed to load community stats for', username, e);
      }
      this.communityUserLoading[username] = false;
    },

    goToCommunityFavourites(username) {
      window.location.href = '/community/' + encodeURIComponent(username) + '/favourites';
    },

    openCommunityManga(libraryId, mangaId) {
      window.location.href = '/manga/' + libraryId + '/' + mangaId;
    },

    // ── ADMIN: INTEGRITY ISSUES ──
    libraryName(libraryId) {
      const lib = this.libraries.find(l => l.id === libraryId);
      return lib ? lib.name : `Library ${libraryId}`;
    },

    async loadMissingIssues() {
      try {
        const res  = await fetch(apiUrl('/api/admin/integrity/missing'));
        const data = await res.json();
        this.missingIssues = data.issues || [];
      } catch (e) {
        console.error('Failed to load missing chapters:', e);
      }
    },

    async loadIntegrityIssues() {
      try {
        const res  = await fetch(apiUrl('/api/admin/integrity/issues'));
        const data = await res.json();
        this.integrityIssues     = data.issues || [];
        this.integrityIssueCount = data.count || 0;
      } catch (e) {
        console.error('Failed to load integrity issues:', e);
      }
    },

    async recheckIssue(issueId) {
      // Own flag, separate from integrityRechecking (the Recheck All / bulk
      // flag) — otherwise a single-row click made the "Recheck All" button
      // itself flip to "Rechecking…", making it look like the whole batch
      // had been kicked off by one row's click.
      this.recheckingIssueId = issueId;
      this.integrityStatus   = { msg: '', type: '' };
      try {
        const res  = await fetch(apiUrl('/api/admin/integrity/recheck'), {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ issue_ids: [issueId] }),
        });
        const data = await res.json();
        this.integrityIssues     = data.issues || [];
        this.integrityIssueCount = data.count || 0;
        this.integrityStatus     = { msg: '✓ Rechecked.', type: 'ok' };
      } catch (e) {
        this.integrityStatus = { msg: 'Recheck failed.', type: 'err' };
      }
      this.recheckingIssueId = null;
      setTimeout(() => { this.integrityStatus = { msg: '', type: '' }; }, 3000);
    },

    async recheckAllIssues() {
      // Walks the list issue-by-issue (same request shape as a single Recheck
      // click) rather than one giant backend call — gives visible progress and
      // means one bad/slow item can't stall the whole thing silently.
      //
      // Strictly one request in flight at a time, on purpose: this drive is
      // a spinning HDD, not an SSD, and having several of these read
      // different chapters/volumes at once just makes the head thrash
      // between them instead of either one reading efficiently. A previous
      // version ran 4 of these concurrently specifically to overlap I/O
      // wait time — that reasoning holds for a slow/flaky NETWORK mount,
      // but not for local spinning-disk seek cost, which is what this drive
      // actually is.
      this.integrityRechecking = true;
      const ids = this.integrityIssues.map(i => i.id);
      const total = ids.length;
      let done = 0;

      for (const id of ids) {
        // A chapter/volume can carry more than one issue row; rechecking one
        // already re-checks and clears every row for that same item, so a
        // later id in this snapshot may already be gone — skip it if so.
        if (this.integrityIssues.some(iss => iss.id === id)) {
          try {
            const res  = await fetch(apiUrl('/api/admin/integrity/recheck'), {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ issue_ids: [id] }),
            });
            const data = await res.json();
            this.integrityIssues     = data.issues || [];
            this.integrityIssueCount = data.count || 0;
          } catch (e) {
            console.error('Recheck failed for issue', id, e);
          }
        }
        done++;
        this.integrityStatus = { msg: `Rechecking ${done} of ${total}…`, type: 'scanning' };
      }

      this.integrityStatus = { msg: '✓ Recheck complete.', type: 'ok' };
      this.integrityRechecking = false;
      setTimeout(() => { this.integrityStatus = { msg: '', type: '' }; }, 4000);
    },

    async dismissIssue(issueId) {
      try {
        const res  = await fetch(apiUrl('/api/admin/integrity/dismiss'), {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ issue_id: issueId }),
        });
        const data = await res.json();
        this.integrityIssues     = this.integrityIssues.filter(i => i.id !== issueId);
        this.integrityIssueCount = data.count || 0;
      } catch (e) {
        console.error('Failed to dismiss issue:', e);
      }
    },

    async dismissAllIssues() {
      if (!await kinshoConfirm(`Dismiss all ${this.integrityIssues.length} issue(s)? This just clears the list — it doesn't fix anything.`)) return;
      try {
        const res  = await fetch(apiUrl('/api/admin/integrity/dismiss-all'), { method: 'POST' });
        const data = await res.json();
        this.integrityIssues     = [];
        this.integrityIssueCount = data.count || 0;
      } catch (e) {
        console.error('Failed to dismiss all issues:', e);
      }
    },

    // ── CREATE USER (admin only) ──
    async createUser() {
      const username = this.newUsername.trim().toLowerCase();
      const password = this.newUserPassword;
      if (!username || !password) {
        this.createUserStatus = { msg: 'Username and password required.', type: 'err' };
        return;
      }
      try {
        const res  = await fetch(apiUrl('/api/admin/users'), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ username, password, role: this.newRole }),
        });
        const data = await res.json();
        if (data.ok) {
          this.createUserStatus = { msg: `✓ Created ${data.username}.`, type: 'ok' };
          this.newUsername = '';
          this.newUserPassword = '';
          this.newRole = 'user';
          await this.loadUserPermissions();
        } else {
          this.createUserStatus = { msg: data.error || 'Could not create user.', type: 'err' };
        }
      } catch (e) {
        this.createUserStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.createUserStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── LOAD USER PERMISSIONS (admin only) ──
    async loadUserPermissions() {
      try {
        const res  = await fetch(apiUrl('/api/admin/permissions'));
        const data = await res.json();
        if (!data.ok) return;
        this.allUsers = data.users;
        const pm = { '_default': { ...data.default } };
        if (!Array.isArray(pm['_default'].blocked_tags)) pm['_default'].blocked_tags = [];
        for (const u of data.users) {
          pm[u.username] = { ...u.permissions, libraries: { ...u.permissions.libraries } };
          if (!Array.isArray(pm[u.username].blocked_tags)) pm[u.username].blocked_tags = [];
        }
        // Saved before this permission existed: allowed (the server's default too).
        for (const p of Object.values(pm)) if (p.page_pairing === undefined) p.page_pairing = true;
        this.userPermissions = pm;
      } catch (e) {
        console.error('Failed to load user permissions:', e);
      }
      try {
        const res  = await fetch(apiUrl('/api/tags'));
        const data = await res.json();
        this.allTagsList = data.tags || [];
      } catch (e) {
        this.allTagsList = [];
      }
    },

    // ── CHANGE A USER'S ROLE (promote/demote admin) ──
    async changeUserRole(username, role) {
      if (!await kinshoConfirm(`Change ${username}'s role to ${role}?`)) {
        await this.loadUserPermissions();   // resets the <select>'s displayed value
        return;
      }
      try {
        const res  = await fetch(apiUrl(`/api/admin/users/${encodeURIComponent(username)}/role`), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ role }),
        });
        const data = await res.json();
        this.permStatus = data.ok
          ? { msg: `✓ ${username} is now ${role}.`, type: 'ok' }
          : { msg: data.error || 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.permStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      await this.loadUserPermissions();
      setTimeout(() => { this.permStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── DELETE A USER ──
    async deleteUser(username) {
      if (!await kinshoConfirm(`Permanently delete ${username}? This removes their account, reading history, favourites, and permissions. This can't be undone.`)) return;
      try {
        const res  = await fetch(apiUrl(`/api/admin/users/${encodeURIComponent(username)}`), { method: 'DELETE' });
        const data = await res.json();
        this.permStatus = data.ok
          ? { msg: `✓ Deleted ${username}.`, type: 'ok' }
          : { msg: data.error || 'Something went wrong.', type: 'err' };
        if (data.ok && this.expandedUser === username) this.expandedUser = null;
      } catch (e) {
        this.permStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      await this.loadUserPermissions();
      setTimeout(() => { this.permStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── EXPAND / COLLAPSE USER ROW ──
    toggleUserExpand(username) {
      if (this.expandedUser === username) {
        this.expandedUser = null;
        return;
      }
      this.expandedUser = username;
      // Ensure all current library IDs are initialised in this user's permissions
      const perms = this.userPermissions[username];
      if (perms) {
        if (!perms.libraries) perms.libraries = {};
        for (const lib of this.libraries) {
          const key = String(lib.id);
          if (!(key in perms.libraries)) {
            perms.libraries[key] = true;
          }
        }
      }
    },

    // ── SAVE PERMISSIONS FOR ONE USER (or _default) ──
    async saveUserPermissions(username) {
      const perms = this.userPermissions[username];
      if (!perms) return;
      try {
        const res  = await fetch(apiUrl(`/api/admin/permissions/${encodeURIComponent(username)}`), {
          method:  'POST',
          headers: { 'Content-Type': 'application/json' },
          body:    JSON.stringify({ permissions: perms }),
        });
        const data = await res.json();
        this.permStatus = data.ok
          ? { msg: '✓ Saved.', type: 'ok' }
          : { msg: data.error || 'Something went wrong.', type: 'err' };
      } catch (e) {
        this.permStatus = { msg: 'Could not reach server.', type: 'err' };
      }
      setTimeout(() => { this.permStatus = { msg: '', type: '' }; }, 3000);
    },

    // ── BLOCKED TAG SEARCH ──
    onBlockedTagInput(username) {
      const raw = this.blockedTagInput;
      const q = raw.trim().toLowerCase();
      if (!q) { this.blockedTagSuggestions = []; return; }
      const already = this.userPermissions[username]?.blocked_tags || [];
      // A trailing space right after the typed word is an explicit "exact
      // tag" request -- without it, a one-letter tag like "A" is buried
      // under every tag that merely CONTAINS an "a" (nearly all of them).
      const exactOnly = /\s$/.test(raw);
      this.blockedTagSuggestions = this.allTagsList
        .filter(t => exactOnly ? t.toLowerCase() === q : t.toLowerCase().includes(q))
        .filter(t => !already.includes(t))
        .slice(0, 8);
    },

    async addBlockedTag(username, tag) {
      const perms = this.userPermissions[username];
      if (!perms || perms.blocked_tags.includes(tag)) return;
      perms.blocked_tags.push(tag);
      this.blockedTagInput       = '';
      this.blockedTagSuggestions = [];
      await this.saveUserPermissions(username);
    },

    async removeBlockedTag(username, tag) {
      const perms = this.userPermissions[username];
      if (!perms) return;
      perms.blocked_tags = perms.blocked_tags.filter(t => t !== tag);
      await this.saveUserPermissions(username);
    },

  }
}).directive('drag-scroll', vDragScroll).mount('#app');
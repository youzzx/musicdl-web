(() => {
  'use strict';

  const SOURCE_ZH = {
    QQMusicClient: 'QQ音乐',
    KugouMusicClient: '酷狗音乐',
    KuwoMusicClient: '酷我音乐',
    NeteaseMusicClient: '网易云音乐',
    MiguMusicClient: '咪咕音乐',
    BodianMusicClient: '波点音乐',
    ITunesMusicClient: 'iTunes',
    DeezerMusicClient: 'Deezer',
    AudiusMusicClient: 'Audius',
    TIDALMusicClient: 'TIDAL',
    QobuzMusicClient: 'Qobuz',
    SpotifyMusicClient: 'Spotify',
    AppleMusicClient: 'Apple Music',
    FiveSongMusicClient: '5Song无损',
    HeishanMusicClient: '黑山音乐',
    KKWSMusicClient: '开开无损',
    XiagebaMusicClient: '下歌吧',
  };
  const zh = (name) => SOURCE_ZH[name] || String(name || '').replace(/MusicClient$/, '');

  const $ = (id) => document.getElementById(id);
  const SETTINGS_KEY = 'musicdl.webui.settings';
  const HISTORY_KEY = 'musicdl.webui.history';
  const DEFAULT_SOURCES = [
    'QQMusicClient',
    'KugouMusicClient',
    'NeteaseMusicClient',
  ];
  const LOSSLESS_EXTS = new Set(['FLAC', 'WAV', 'ALAC', 'APE', 'WV', 'TTA', 'DSF', 'DFF']);
  const MAX_HISTORY = 10;

  const MUSIC_SVG =
    '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>';
  const ART_OVERLAY_HTML =
    '<span class="art-overlay" aria-hidden="true">'
    + '<svg class="ico-play" width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.2v13.6L19 12z"/></svg>'
    + '<svg class="ico-pause" width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><rect x="7" y="5.4" width="3.4" height="13.2" rx="1"/><rect x="13.6" y="5.4" width="3.4" height="13.2" rx="1"/></svg>'
    + '</span>';

  const escapeHtml = (s) =>
    String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

  const clockStr = () => {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  };

  const sizeToBytes = (s) => {
    const m = String(s || '').match(/([\d.]+)\s*(TB|GB|MB|KB|B)?/i);
    if (!m) return -1;
    const n = parseFloat(m[1]);
    if (!Number.isFinite(n)) return -1;
    const mul = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4 };
    return n * (mul[(m[2] || 'B').toUpperCase()] || 1);
  };

  const LOSSY_EXTS = new Set(['M4A', 'AAC', 'OGG', 'OPUS', 'WMA']);
  // Only extension is available in search results; rank FLAC before other lossless, then lossy, then size.
  const qualityRank = (r) => {
    const ext = String(r.ext || '').replace(/^\./, '').toUpperCase();
    if (ext === 'FLAC') return 0;
    if (LOSSLESS_EXTS.has(ext)) return 1;
    if (LOSSY_EXTS.has(ext)) return 2;
    if (ext === 'MP3') return 3;
    return 4;
  };

  const fmtSize = (s) => {
    const text = String(s ?? '').trim();
    if (!text) return '';
    if (/[a-z]/i.test(text)) return text.replace(/\s+/g, ' ');
    const bytes = typeof s === 'number' ? s : Number(text);
    if (!Number.isFinite(bytes) || bytes < 0) return '';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = bytes;
    let i = 0;
    while (value >= 1024 && i < units.length - 1) {
      value /= 1024;
      i += 1;
    }
    const formatted = i === 0 ? Math.round(value) : value < 10 ? value.toFixed(2) : value < 100 ? value.toFixed(1) : Math.round(value);
    return `${formatted} ${units[i]}`;
  };

  /* ---------- Toast & Status ---------- */
  const toastEl = $('toast');
  let toastTimer = 0;
  let toastHideTimer = 0;
  function showToast(text, kind = '') {
    clearTimeout(toastTimer);
    clearTimeout(toastHideTimer);
    toastEl.textContent = text;
    toastEl.className = 'toast' + (kind ? ' ' + kind : '');
    toastEl.hidden = false;
    void toastEl.offsetWidth;
    toastEl.classList.add('open');
    toastTimer = setTimeout(() => {
      toastEl.classList.remove('open');
      toastHideTimer = setTimeout(() => { toastEl.hidden = true; }, 220);
    }, 2600);
  }

  const statusBar = $('statusBar');
  const statusDot = $('statusDot');
  const statusText = $('statusText');
  function setStatus(text, kind = 'ok') {
    statusText.textContent = text;
    statusDot.className = 'status-dot' + (kind === 'warn' ? ' warn' : kind === 'err' ? ' err' : '');
  }

  /* ---------- Sliding Indicators (Nav & Segmented Controls) ---------- */
  const navEl = document.querySelector('.nav');
  let navIndicator = null;
  if (navEl) {
    navIndicator = document.createElement('span');
    navIndicator.className = 'nav-indicator';
    navIndicator.setAttribute('aria-hidden', 'true');
    navEl.appendChild(navIndicator);
    navEl.classList.add('has-indicator');
  }

  function moveIndicator(ind, container, active, immediate = false) {
    if (!ind) return;
    if (!active || !container || !container.offsetParent) {
      ind.classList.remove('visible');
      return;
    }
    const cRect = container.getBoundingClientRect();
    const bRect = active.getBoundingClientRect();
    const w = bRect.width;
    if (w <= 0) return;
    const x = bRect.left - cRect.left;
    const tf = `translate3d(${x}px, 0, 0) scaleX(${w})`;
    if (immediate) {
      const prev = ind.style.transition;
      ind.style.transition = 'none';
      ind.style.transform = tf;
      ind.classList.add('visible');
      void ind.offsetWidth;
      ind.style.transition = prev;
      return;
    }
    ind.style.transform = tf;
    ind.classList.add('visible');
  }

  function updateNavIndicator(immediate = false) {
    if (!navEl || !navIndicator) return;
    moveIndicator(navIndicator, navEl, navEl.querySelector('.nav-btn.active'), immediate);
  }

  function updateSegmentedIndicator(seg, immediate = false) {
    if (!seg) return;
    const ind = seg.querySelector(':scope > .seg-indicator');
    const active = seg.querySelector(':scope > .seg-btn.active');
    if (!ind) return;
    if (!active || !seg.offsetParent) {
      ind.classList.remove('visible');
      return;
    }
    const sRect = seg.getBoundingClientRect();
    const bRect = active.getBoundingClientRect();
    if (bRect.width <= 0 || sRect.width <= 0) return;
    const left = Math.max(0, bRect.left - sRect.left);
    const right = Math.max(0, sRect.right - bRect.right);
    const cp = `inset(0 ${right}px 0 ${left}px round 3px)`;
    if (immediate) {
      const prev = ind.style.transition;
      ind.style.transition = 'none';
      ind.style.clipPath = cp;
      ind.classList.add('visible');
      void ind.offsetWidth;
      ind.style.transition = prev;
      return;
    }
    ind.style.clipPath = cp;
    ind.classList.add('visible');
  }

  function updateAllSegmentedIndicators(immediate = false) {
    document.querySelectorAll('.segmented').forEach((seg) => updateSegmentedIndicator(seg, immediate));
  }

  document.querySelectorAll('.segmented').forEach((seg) => {
    const ind = document.createElement('span');
    ind.className = 'seg-indicator';
    ind.setAttribute('aria-hidden', 'true');
    seg.prepend(ind);
    seg.classList.add('has-indicator');
  });

  window.addEventListener('resize', () => {
    updateNavIndicator(true);
    updateAllSegmentedIndicators(true);
  });

  if (typeof ResizeObserver !== 'undefined' && navEl) {
    const navRo = new ResizeObserver(() => updateNavIndicator(false));
    navEl.querySelectorAll('.nav-btn').forEach((b) => navRo.observe(b));
  }

  /* ---------- View Routing (Search / Playlist / Downloads / Settings) ---------- */
  const VIEWS = {
    search: $('viewSearch'),
    playlist: $('viewPlaylist'),
    downloads: $('viewDownloads'),
    settings: $('viewSettings'),
  };
  const VIEW_ORDER = { search: 0, playlist: 1, downloads: 2, settings: 3 };
  let activeView = 'search';

  function triggerEnterClass(el, cls) {
    el.classList.remove('enter-next', 'enter-prev', 'enter-fade', 'tab-enter');
    void el.offsetWidth;
    el.classList.add(cls);
  }

  function switchView(name, opts = {}) {
    if (!VIEWS[name]) name = 'search';
    const prev = activeView;
    const changed = prev !== name;
    activeView = name;
    Object.entries(VIEWS).forEach(([k, el]) => {
      el.hidden = k !== name;
    });
    document.querySelectorAll('.nav-btn').forEach((btn) => {
      const on = btn.dataset.view === name;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', String(on));
    });
    $('openSettingsBtn').classList.toggle('active', name === 'settings');
    if (changed && !opts.silent) {
      const cls = prev === 'settings' || name === 'settings'
        ? 'enter-fade'
        : (VIEW_ORDER[name] > VIEW_ORDER[prev] ? 'enter-next' : 'enter-prev');
      triggerEnterClass(VIEWS[name], cls);
    }
    requestAnimationFrame(() => {
      updateNavIndicator(Boolean(opts.immediate));
      updateAllSegmentedIndicators(true);
    });
    if (name === 'settings') {
      if (activeSettingsTab === 'cookie') loadCookies();
      if (activeSettingsTab === 'ai') loadAiConfig();
    }
    if (name === 'downloads') renderDownloads();
  }

  document.querySelectorAll('[data-view]').forEach((el) => {
    el.addEventListener('click', () => switchView(el.dataset.view));
  });
  document.querySelectorAll('[data-view-link]').forEach((el) => {
    el.addEventListener('click', (e) => {
      e.preventDefault();
      switchView(el.dataset.viewLink);
    });
  });

  /* ---------- Settings State ---------- */
  const bgLayer = $('bgLayer');
  const bgUrl = $('bgUrl');
  const bgClear = $('bgClear');
  const bgApply = $('bgApply');
  const bgReset = $('bgReset');
  const bgHint = $('bgHint');
  const blurRange = $('blurRange');
  const blurVal = $('blurVal');
  const brightRange = $('brightRange');
  const brightVal = $('brightVal');
  const glassRange = $('glassRange');
  const glassVal = $('glassVal');

  const THEME_LABELS = {
    paper: '唱片手札',
    dark: '松烟夜韵',
  };
  const VALID_THEMES = new Set(['paper', 'dark']);

  const settings = Object.assign(
    { theme: 'paper', themeVersion: 6, url: '', blur: 0, brightness: 40, opacity: 0.96, volume: 0.7, muted: false, sources: null },
    (() => { try { return JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}'); } catch { return {}; } })(),
  );
  if (settings.themeVersion !== 6 || !VALID_THEMES.has(settings.theme)) {
    settings.theme = settings.theme === 'dark' ? 'dark' : 'paper';
    settings.themeVersion = 6;
    settings.brightness = 40;
    try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch {}
  }
  settings.brightness = Math.max(20, Math.min(100, Number(settings.brightness) || 40));
  settings.opacity = Math.max(0.4, Math.min(1, Number(settings.opacity) || 0.96));

  function applyTheme() {
    document.documentElement.dataset.theme = settings.theme;
    document.querySelectorAll('#themeSwitch .seg-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.themeValue === settings.theme);
    });
    updateSegmentedIndicator($('themeSwitch'));
  }

  document.querySelectorAll('#themeSwitch .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.themeValue;
      settings.theme = VALID_THEMES.has(next) ? next : 'paper';
      settings.themeVersion = 6;
      applyTheme();
      saveSettings();
      showToast(`已切换为「${THEME_LABELS[settings.theme]}」风格`);
    });
  });

  function saveSettings() {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
  }

  function isValidHttpUrl(raw) {
    if (!raw || /\s/.test(raw)) return false;
    try {
      const u = new URL(raw);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
      const h = u.hostname || '';
      return Boolean(h && (h === 'localhost' || h.includes('.') || h.includes(':')));
    } catch {
      return false;
    }
  }

  function setFieldInvalid(el, invalid) {
    if (!el) return;
    el.classList.toggle('is-invalid', Boolean(invalid));
  }

  function bindClearInvalidOnInput(el, hintEl) {
    if (!el || el.dataset.invalidBound) return;
    el.dataset.invalidBound = '1';
    el.addEventListener('input', () => {
      el.classList.remove('is-invalid');
      if (hintEl && hintEl.classList.contains('err')) {
        hintEl.textContent = '';
        hintEl.className = 'hint';
      }
    });
  }

  function probeImageLoad(url, timeoutMs = 12000) {
    return new Promise((resolve) => {
      let settled = false;
      const probe = new Image();
      probe.referrerPolicy = 'no-referrer';
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        probe.src = '';
        resolve({ ok: false, reason: '加载超时' });
      }, timeoutMs);
      probe.onload = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (probe.naturalWidth > 0 && probe.naturalHeight > 0) {
          resolve({ ok: true, width: probe.naturalWidth, height: probe.naturalHeight });
        } else {
          resolve({ ok: false, reason: '无效图片尺寸' });
        }
      };
      probe.onerror = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve({ ok: false, reason: '无法加载该图片' });
      };
      probe.src = url;
    });
  }

  function applyBackground(validate = false) {
    const url = (settings.url || '').trim();
    bgUrl.value = url;
    bgClear.hidden = !url;
    setFieldInvalid(bgUrl, false);
    if (!url) {
      bgLayer.style.backgroundImage = 'none';
      bgHint.textContent = '';
      bgHint.className = 'hint';
      return;
    }
    bgLayer.style.backgroundImage = `url("${url}")`;
    if (!validate) return;
    probeImageLoad(url).then((res) => {
      if (!res.ok) {
        settings.url = '';
        saveSettings();
        bgLayer.style.backgroundImage = 'none';
        bgHint.textContent = '已保存的背景图片失效，已回退默认背景';
        bgHint.className = 'hint err';
      }
    });
  }

  function applyFilters() {
    document.documentElement.style.setProperty('--bg-blur', `${settings.blur}px`);
    document.documentElement.style.setProperty('--bg-brightness', `${settings.brightness}%`);
    blurRange.value = settings.blur;
    brightRange.value = settings.brightness;
    blurVal.textContent = `${settings.blur}px`;
    brightVal.textContent = `${settings.brightness}%`;
  }

  function applyOpacity() {
    document.documentElement.style.setProperty('--surface-alpha', String(settings.opacity));
    const pct = Math.round(settings.opacity * 100);
    glassRange.value = pct;
    glassVal.textContent = `${pct}%`;
  }

  bindClearInvalidOnInput(bgUrl, bgHint);
  bgUrl.addEventListener('input', () => { bgClear.hidden = !bgUrl.value.trim(); });
  bgClear.addEventListener('click', () => {
    bgUrl.value = '';
    setFieldInvalid(bgUrl, false);
    settings.url = '';
    saveSettings();
    applyBackground(false);
    showToast('已清除背景图片');
  });
  bgApply.addEventListener('click', async () => {
    const v = bgUrl.value.trim();
    setFieldInvalid(bgUrl, false);
    if (!v) {
      if (!settings.url) {
        setFieldInvalid(bgUrl, true);
        bgUrl.focus();
        bgHint.textContent = '请填写有效的图片链接（http:// 或 https://），未配置不能保存';
        bgHint.className = 'hint err';
        showToast('请先填写背景图片链接', 'warn');
        return;
      }
      settings.url = '';
      saveSettings();
      applyBackground(false);
      showToast('已恢复默认背景', 'ok');
      return;
    }
    if (!isValidHttpUrl(v)) {
      setFieldInvalid(bgUrl, true);
      bgUrl.focus();
      bgHint.textContent = '链接格式不正确（需为完整的 http:// 或 https:// 地址），未保存';
      bgHint.className = 'hint err';
      showToast('背景链接格式错误，未保存', 'err');
      return;
    }
    bgApply.disabled = true;
    const oldText = bgApply.textContent;
    bgApply.textContent = '校验中…';
    bgHint.textContent = '正在校验图片链接是否可用…';
    bgHint.className = 'hint';
    const res = await probeImageLoad(v, 12000);
    bgApply.disabled = false;
    bgApply.textContent = oldText;
    if (!res.ok) {
      setFieldInvalid(bgUrl, true);
      bgUrl.focus();
      bgHint.textContent = `图片校验未通过（${res.reason}），配置未保存`;
      bgHint.className = 'hint err';
      showToast('图片无法加载，未保存', 'err');
      return;
    }
    settings.url = v;
    saveSettings();
    bgLayer.style.backgroundImage = `url("${v}")`;
    bgClear.hidden = false;
    bgHint.textContent = `校验通过并已保存（${res.width} × ${res.height}）`;
    bgHint.className = 'hint ok';
    showToast('背景已校验并保存', 'ok');
  });
  bgUrl.addEventListener('keydown', (e) => { if (e.key === 'Enter') bgApply.click(); });
  blurRange.addEventListener('input', () => {
    const n = Number(blurRange.value);
    if (!Number.isFinite(n) || n < 0 || n > 40) { showToast('模糊度数值无效，未保存', 'err'); applyFilters(); return; }
    settings.blur = n; applyFilters(); saveSettings();
  });
  brightRange.addEventListener('input', () => {
    const n = Number(brightRange.value);
    if (!Number.isFinite(n) || n < 20 || n > 100) { showToast('亮度数值无效，未保存', 'err'); applyFilters(); return; }
    settings.brightness = n; applyFilters(); saveSettings();
  });
  glassRange.addEventListener('input', () => {
    const n = Number(glassRange.value);
    if (!Number.isFinite(n) || n < 40 || n > 100) { showToast('不透明度数值无效，未保存', 'err'); applyOpacity(); return; }
    settings.opacity = n / 100; applyOpacity(); saveSettings();
  });
  bgReset.addEventListener('click', () => {
    settings.theme = 'paper';
    settings.themeVersion = 6;
    settings.url = '';
    settings.blur = 0;
    settings.brightness = 40;
    settings.opacity = 0.96;
    saveSettings();
    applyTheme();
    applyBackground(false);
    applyFilters();
    applyOpacity();
    showToast('已恢复默认外观', 'ok');
  });

  /* ---------- Settings Sub-tabs ---------- */
  const SETTINGS_TABS = [
    { key: 'bg', btn: $('tabBg'), page: $('pageBg') },
    { key: 'cookie', btn: $('tabCookie'), page: $('pageCookie') },
    { key: 'ai', btn: $('tabAi'), page: $('pageAi') },
  ];
  let activeSettingsTab = 'bg';

  function showSettingsTab(key) {
    const changed = activeSettingsTab !== key;
    activeSettingsTab = key;
    SETTINGS_TABS.forEach((t) => {
      const on = t.key === key;
      t.btn.classList.toggle('active', on);
      t.btn.setAttribute('aria-selected', String(on));
      t.page.hidden = !on;
      if (on && changed) triggerEnterClass(t.page, 'tab-enter');
    });
    updateSegmentedIndicator($('tabBg')?.closest('.segmented'));
    if (key === 'cookie') loadCookies();
    if (key === 'ai') loadAiConfig();
  }
  SETTINGS_TABS.forEach((t) => t.btn.addEventListener('click', () => showSettingsTab(t.key)));

  /* ---------- Cookies ---------- */
  const quarkCookie = $('quarkCookie');
  const quarkHint = $('quarkHint');
  const quarkTags = $('quarkTags');
  const cookieSlots = $('cookieSlots');
  const otherSlotsGroup = $('otherSlotsGroup');
  const otherSlotsDivider = $('otherSlotsDivider');
  const cookieHint = $('cookieHint');
  const cookieSave = $('cookieSave');
  const cookieClear = $('cookieClear');
  const cookieConfirmBar = $('cookieConfirmBar');
  const cookieClearCancel = $('cookieClearCancel');
  const cookieClearConfirm = $('cookieClearConfirm');
  const OFFICIAL_FIELDS = [
    { key: 'qq_official', label: 'QQ 音乐', enabled: 'qqOfficialEnabled', cookie: 'qqOfficialCookie', hint: 'qqOfficialHint', placeholder: '粘贴 QQ 音乐会员 Cookie（y.qq.com 登录后复制）' },
    { key: 'netease_official', label: '网易云音乐', enabled: 'neteaseOfficialEnabled', cookie: 'neteaseOfficialCookie', hint: 'neteaseOfficialHint', placeholder: '粘贴网易云音乐 Cookie（music.163.com 登录后复制）' },
    { key: 'kugou_official', label: '酷狗音乐', enabled: 'kugouOfficialEnabled', cookie: 'kugouOfficialCookie', hint: 'kugouOfficialHint', placeholder: '粘贴酷狗音乐 Cookie（kugou.com 登录后复制）' },
  ].map((f) => ({ ...f, enabledEl: $(f.enabled), cookieEl: $(f.cookie), hintEl: $(f.hint) }));
  let cookiesLoaded = false;
  let lastCookiesState = null;

  OFFICIAL_FIELDS.forEach(({ cookieEl, hintEl, enabledEl }) => {
    bindClearInvalidOnInput(cookieEl, hintEl);
    enabledEl.addEventListener('change', () => {
      setFieldInvalid(cookieEl, false);
      if (hintEl.classList.contains('err')) { hintEl.textContent = ''; hintEl.className = 'hint'; }
    });
  });
  bindClearInvalidOnInput(quarkCookie, quarkHint);

  const COOKIE_KEY_RE = /^[A-Za-z0-9_.\-@!$%&'*+^`|~]+$/;
  function extractKugouFieldsClient(pairs) {
    const merged = {};
    for (const [k, v] of Object.entries(pairs || {})) {
      merged[k] = v;
      merged[k.toLowerCase()] = v;
    }
    const rawKg = pairs?.KuGoo || pairs?.kugoo || pairs?.KUGOO || '';
    if (rawKg) {
      let unq = rawKg;
      if (unq.includes('%')) {
        try { unq = decodeURIComponent(unq); } catch {}
      }
      for (const seg of unq.split('&')) {
        const eq = seg.indexOf('=');
        if (eq <= 0) continue;
        const sk = seg.slice(0, eq).trim();
        const sv = seg.slice(eq + 1).trim();
        if (sk && sv) {
          if (!merged[sk]) merged[sk] = sv;
          if (!merged[sk.toLowerCase()]) merged[sk.toLowerCase()] = sv;
        }
      }
    }
    const token = String(merged.token || merged.t || merged.access_token || merged.kg_token || '').trim();
    const rawUid = String(merged.userid || merged.KugooID || merged.kugooid || merged.kugou_id || merged.uid || '').trim();
    let uid = rawUid.replace(/\D/g, '');
    if (uid === '0') uid = '';
    return { token, userid: uid };
  }

  function parseCookiePairsClient(raw, label) {
    let s = String(raw || '').trim();
    if (!s) return { ok: false, error: `${label} 不能为空` };
    if (s.length >= 2 && s[0] === s[s.length - 1] && (s[0] === '"' || s[0] === "'")) {
      s = s.slice(1, -1).trim();
    }
    if (/^https?:\/\//i.test(s)) {
      if (!s.includes('?')) return { ok: false, error: `${label} 格式错误：不能填写网址` };
      const qs = s.split('?')[1].split('#')[0];
      if (!/(?:^|&)(?:token|userid|KugooID|MUSIC_U|qm_keyst|qqmusic_key)=[^&]+/i.test(qs)) {
        return { ok: false, error: `${label} 格式错误：不能填写网址` };
      }
      s = qs;
    }
    if ((s.startsWith('{') && s.endsWith('}')) || (s.startsWith('[') && s.endsWith(']'))) {
      try {
        const obj = JSON.parse(s);
        const pairs = {};
        if (Array.isArray(obj)) {
          for (const item of obj) {
            if (!item || typeof item !== 'object') continue;
            const ks = String(item.name || item.key || '').trim();
            const vs = item.value == null ? '' : String(item.value).trim();
            if (ks && COOKIE_KEY_RE.test(ks)) pairs[ks] = vs;
          }
          if (!Object.keys(pairs).length) return { ok: false, error: `${label} JSON 数组中未识别到有效 Cookie 条目` };
        } else if (obj && typeof obj === 'object') {
          for (const [k, v] of Object.entries(obj)) {
            const ks = String(k || '').trim();
            if (!ks || !COOKIE_KEY_RE.test(ks)) return { ok: false, error: `${label} 含非法字段名「${ks.slice(0, 20)}」` };
            pairs[ks] = v == null ? '' : String(v).trim();
          }
        } else {
          return { ok: false, error: `${label} JSON 格式不正确` };
        }
        if (!Object.values(pairs).some(Boolean)) return { ok: false, error: `${label} 字段值均为空` };
        return { ok: true, pairs };
      } catch {
        return { ok: false, error: `${label} JSON 解析失败` };
      }
    }
    if (/[\r\n]/.test(s)) {
      const lines = s.split(/[\r\n]+/).map((l) => l.trim()).filter(Boolean);
      let hdr = null;
      for (const ln of lines) {
        const m = ln.match(/^(?:-H\s+['"]?)?cookie\s*:\s*(.+?)(?:['"]?\s*\\?)?$/i);
        if (m) { hdr = m[1].trim().replace(/^['"]|['"]$/g, ''); break; }
        const mb = ln.match(/(?:^|\s)(?:-b|--cookie)\s+['"]([^'"]+)['"]/);
        if (mb) { hdr = mb[1].trim(); break; }
      }
      if (hdr) {
        s = hdr;
      } else {
        const tsv = {};
        for (const ln of lines) {
          if (!ln.includes('\t')) continue;
          const cols = ln.split('\t');
          const k = (cols[0] || '').trim();
          const v = (cols[1] || '').trim();
          if ((k.toLowerCase() === 'name' || k === '名称') && (v.toLowerCase() === 'value' || v === '值')) continue;
          if (k && COOKIE_KEY_RE.test(k)) tsv[k] = v;
        }
        if (Object.values(tsv).some(Boolean)) return { ok: true, pairs: tsv };
        return { ok: false, error: `${label} 格式错误：请粘贴单行 Cookie、DevTools Cookies 表格或含 Cookie: 的请求头` };
      }
    }
    if (/^cookie\s*:/i.test(s)) s = s.replace(/^cookie\s*:\s*/i, '').trim();
    if (!s) return { ok: false, error: `${label} 不能为空` };
    if (s.includes('\t')) {
      const cols = s.split('\t');
      const k0 = (cols[0] || '').trim();
      const v0 = (cols[1] || '').trim();
      if (k0 && v0 && COOKIE_KEY_RE.test(k0)) return { ok: true, pairs: { [k0]: v0 } };
    }
    if (!s.includes('=') && /%3d/i.test(s)) {
      try { const u = decodeURIComponent(s); if (u.includes('=')) s = u; } catch {}
    }
    if (!s.includes('=')) return { ok: false, error: `${label} 格式错误：缺少 key=value 键值对` };
    if (!s.includes(';') && s.includes('&') && !/^KuGoo\s*=/i.test(s)) {
      const parts = s.split('&').map((p) => p.trim()).filter(Boolean);
      if (parts.length >= 2 && parts.every((p) => p.includes('=') && COOKIE_KEY_RE.test(p.slice(0, p.indexOf('=')).trim()))) {
        const pairs = {};
        for (const p of parts) {
          const eq = p.indexOf('=');
          pairs[p.slice(0, eq).trim()] = p.slice(eq + 1).trim();
        }
        if (Object.values(pairs).some(Boolean)) return { ok: true, pairs };
      }
    }
    const pairs = {};
    for (const part of s.split(';')) {
      const seg = part.trim();
      if (!seg) continue;
      const eq = seg.indexOf('=');
      if (eq <= 0) return { ok: false, error: `${label} 片段「${seg.slice(0, 20)}」缺少 = 号` };
      const k = seg.slice(0, eq).trim();
      const v = seg.slice(eq + 1).trim();
      if (!COOKIE_KEY_RE.test(k)) return { ok: false, error: `${label} 含非法键名「${k.slice(0, 20)}」` };
      pairs[k] = v;
    }
    if (!Object.values(pairs).some(Boolean)) return { ok: false, error: `${label} 未包含有效键值` };
    return { ok: true, pairs };
  }

  function clearCookieFieldErrors() {
    OFFICIAL_FIELDS.forEach(({ cookieEl, hintEl }) => {
      setFieldInvalid(cookieEl, false);
      hintEl.textContent = '';
      hintEl.className = 'hint';
    });
    setFieldInvalid(quarkCookie, false);
    quarkHint.textContent = '';
    quarkHint.className = 'hint';
    cookieSlots.querySelectorAll('.cookie-slot').forEach((slot) => {
      setFieldInvalid(slot.querySelector('input'), false);
      const h = slot.querySelector('.slot-err');
      if (h) { h.textContent = ''; h.hidden = true; }
    });
    cookieHint.textContent = '';
    cookieHint.className = 'hint';
  }

  function applyCookieFieldErrors(fieldErrors) {
    let firstEl = null;
    const focusFirst = (el) => { if (!firstEl && el) firstEl = el; };
    for (const [field, msg] of Object.entries(fieldErrors || {})) {
      const off = OFFICIAL_FIELDS.find((f) => f.key === field);
      if (off) {
        setFieldInvalid(off.cookieEl, true);
        off.hintEl.textContent = msg;
        off.hintEl.className = 'hint err';
        focusFirst(off.cookieEl);
        continue;
      }
      if (field === 'quark') {
        setFieldInvalid(quarkCookie, true);
        quarkHint.textContent = msg;
        quarkHint.className = 'hint err';
        focusFirst(quarkCookie);
        continue;
      }
      const slotInput = cookieSlots.querySelector(`input[data-src="${CSS.escape(field)}"]`);
      if (slotInput) {
        setFieldInvalid(slotInput, true);
        const h = slotInput.closest('.cookie-slot')?.querySelector('.slot-err');
        if (h) { h.textContent = msg; h.hidden = false; }
        focusFirst(slotInput);
      }
    }
    if (firstEl) firstEl.focus();
  }

  function renderCookies(d) {
    lastCookiesState = d || {};
    clearCookieFieldErrors();
    quarkCookie.value = '';
    quarkCookie.placeholder = d.quark_set ? `已保存：${d.quark || '已设置'}（留空保持不变）` : '粘贴夸克网盘 Cookie（pan.quark.cn 登录后从 Network 复制）';
    OFFICIAL_FIELDS.forEach(({ key, enabledEl, cookieEl, placeholder }) => {
      const oq = d[key] || {};
      enabledEl.checked = Boolean(oq.enabled);
      cookieEl.value = '';
      cookieEl.placeholder = oq.cookie_set
        ? `已保存：${oq.cookie || '已设置'}（留空保持不变）`
        : placeholder;
    });
    const qNames = (d.quark_slots || []).map((s) => zh(s.name));
    quarkTags.textContent = qNames.length ? `受影响来源：${qNames.join(' · ')}` : '';

    const slots = d.slots || [];
    cookieSlots.innerHTML = '';
    otherSlotsGroup.hidden = !slots.length;
    otherSlotsDivider.hidden = !slots.length;
    slots.forEach((s) => {
      const wrap = document.createElement('div');
      wrap.className = 'cookie-slot';
      const label = document.createElement('label');
      label.className = 'field-label';
      label.htmlFor = `ck_${s.name}`;
      label.textContent = zh(s.name);
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'input';
      input.id = `ck_${s.name}`;
      input.dataset.src = s.name;
      input.value = '';
      input.spellcheck = false;
      input.placeholder = s.value_set
        ? `已保存：${s.value || '已设置'}（留空保持不变）`
        : '粘贴 Cookie';
      const errP = document.createElement('p');
      errP.className = 'hint err slot-err';
      errP.hidden = true;
      input.addEventListener('input', () => {
        setFieldInvalid(input, false);
        errP.textContent = '';
        errP.hidden = true;
      });
      wrap.append(label, input, errP);
      cookieSlots.appendChild(wrap);
    });
  }

  async function loadCookies(force = false) {
    if (cookiesLoaded && !force) return;
    try {
      const resp = await fetch('/api/cookies');
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      renderCookies(await resp.json());
      cookiesLoaded = true;
    } catch (err) {
      cookieHint.textContent = `读取失败：${err.message}`;
      cookieHint.className = 'hint err';
    }
  }

  async function saveCookies(payload, msg) {
    cookieSave.disabled = true;
    const oldText = cookieSave.textContent;
    cookieSave.textContent = '校验并保存中…';
    try {
      const resp = await fetch('/api/cookies', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const d = await resp.json();
      if (!resp.ok) {
        if (d && d.field_errors) applyCookieFieldErrors(d.field_errors);
        throw new Error((d && d.error) || `HTTP ${resp.status}`);
      }
      renderCookies(d);
      cookiesLoaded = true;
      cookieHint.textContent = `${msg}：可用来源 ${d.available} 个，仍需凭证 ${d.unavailable} 个`;
      cookieHint.className = 'hint ok';
      showToast(msg, 'ok');
      await loadSources(true);
    } catch (err) {
      cookieHint.textContent = `未保存：${err.message}`;
      cookieHint.className = 'hint err';
      showToast(`未保存：${err.message}`, 'err');
    } finally {
      cookieSave.disabled = false;
      cookieSave.textContent = oldText;
    }
  }

  cookieSave.addEventListener('click', () => {
    clearCookieFieldErrors();
    const prev = lastCookiesState || {};
    const fieldErrors = {};
    let hasAnyChangeOrValue = false;

    const checkOfficial = (key, label, enabled, typed, savedSet) => {
      if (enabled !== Boolean(prev[key]?.enabled)) hasAnyChangeOrValue = true;
      if (!typed) {
        if (enabled && !savedSet) {
          fieldErrors[key] = `开启${label}官方解析前，请先填写有效的会员 Cookie`;
        }
        return;
      }
      hasAnyChangeOrValue = true;
      const parsed = parseCookiePairsClient(typed, `${label} Cookie`);
      if (!parsed.ok) { fieldErrors[key] = parsed.error; return; }
      const p = parsed.pairs;
      if (key === 'qq_official') {
        const hasUid = ['musicid', 'uin', 'p_uin', 'wxuin', 'str_musicid'].some((k) => (p[k] || '').replace(/\D/g, '').length >= 5);
        const hasKey = ['qm_keyst', 'qqmusic_key', 'musickey', 'psrf_qqaccess_token', 'wxrefresh_token'].some((k) => (p[k] || '').length >= 8);
        if (!hasUid || !hasKey) fieldErrors[key] = 'QQ 音乐 Cookie 缺少登录字段（需含 uin/musicid 与 qm_keyst/qqmusic_key）';
      } else if (key === 'netease_official') {
        if ((p.MUSIC_U || '').length < 16) fieldErrors[key] = '网易云音乐 Cookie 缺少登录字段 MUSIC_U';
      } else if (key === 'kugou_official') {
        const kg = extractKugouFieldsClient(p);
        if (kg.token.length < 8 || !kg.userid) {
          if (kg.userid && kg.token.length < 8) {
            fieldErrors[key] = '已识别到酷狗账号 ID，但缺少登录令牌 t / token（请重新登录 kugou.com 后复制）';
          } else if (p.kg_mid || p.kg_dfid || p.kg_dfid_collect) {
            fieldErrors[key] = '该 Cookie 仅含设备追踪字段（kg_mid/kg_dfid），不含登录态（KuGoo / t / token / userid）';
          } else {
            fieldErrors[key] = '酷狗音乐 Cookie 缺少登录态（需含网页版 KuGoo=... 或 token/t 与 userid/KugooID）';
          }
        }
      }
    };

    const payload = {};
    OFFICIAL_FIELDS.forEach(({ key, label, enabledEl, cookieEl }) => {
      const ck = cookieEl.value.trim();
      checkOfficial(key, label, enabledEl.checked, ck, Boolean(prev[key]?.cookie_set));
      payload[key] = { enabled: enabledEl.checked };
      if (ck) payload[key].cookie = ck;
    });

    const quark = quarkCookie.value.trim();
    if (quark) {
      hasAnyChangeOrValue = true;
      const parsed = parseCookiePairsClient(quark, '夸克网盘 Cookie');
      if (!parsed.ok) {
        fieldErrors.quark = parsed.error;
      } else if ((parsed.pairs.__puus || '').length < 8 && (parsed.pairs.__pus || '').length < 8) {
        fieldErrors.quark = '夸克网盘 Cookie 缺少核心登录字段 __puus / __pus';
      } else {
        payload.quark = quark;
      }
    }

    const sources = {};
    cookieSlots.querySelectorAll('input[data-src]').forEach((i) => {
      const v = i.value.trim();
      if (!v) return;
      hasAnyChangeOrValue = true;
      const src = i.dataset.src;
      const parsed = parseCookiePairsClient(v, `${zh(src)} Cookie`);
      if (!parsed.ok) {
        fieldErrors[src] = parsed.error;
      } else if (src === 'TIDALMusicClient') {
        const reqTidal = ['access_token', 'refresh_token', 'user_id', 'country_code', 'client_id', 'client_secret'];
        const miss = reqTidal.filter((k) => !parsed.pairs[k]);
        if (miss.length) fieldErrors[src] = `TIDAL 凭证缺少必填字段：${miss.join(', ')}`;
        else sources[src] = v;
      } else {
        sources[src] = v;
      }
    });
    if (Object.keys(sources).length) payload.sources = sources;

    if (Object.keys(fieldErrors).length) {
      applyCookieFieldErrors(fieldErrors);
      const firstErr = Object.values(fieldErrors)[0];
      cookieHint.textContent = `未保存：${firstErr}`;
      cookieHint.className = 'hint err';
      showToast(`配置不正确，未保存`, 'err');
      return;
    }

    if (!hasAnyChangeOrValue) {
      cookieHint.textContent = '未填写或修改任何凭证配置，无需保存';
      cookieHint.className = 'hint err';
      showToast('请先填写凭证后再保存', 'warn');
      return;
    }

    saveCookies(payload, '凭证校验通过并已保存');
  });

  cookieClear.addEventListener('click', () => { cookieConfirmBar.hidden = false; });
  cookieClearCancel.addEventListener('click', () => { cookieConfirmBar.hidden = true; });
  cookieClearConfirm.addEventListener('click', () => {
    cookieConfirmBar.hidden = true;
    saveCookies({ clear: true }, '凭证已清空');
  });

  /* ---------- AI Config ---------- */
  const aiEnabled = $('aiEnabled');
  const aiBaseUrl = $('aiBaseUrl');
  const aiKey = $('aiKey');
  const aiModel = $('aiModel');
  const aiTarget = $('aiTarget');
  const aiBilingual = $('aiBilingual');
  const aiHint = $('aiHint');
  const aiStatus = $('aiStatus');
  const aiSave = $('aiSave');
  const aiTest = $('aiTest');
  const aiClearKey = $('aiClearKey');
  let aiLoaded = false;
  let lastAiConfig = null;

  [aiBaseUrl, aiModel, aiKey].forEach((el) => bindClearInvalidOnInput(el, aiHint));

  function clearAiFieldErrors() {
    [aiBaseUrl, aiModel, aiKey, aiTarget].forEach((el) => setFieldInvalid(el, false));
    aiHint.textContent = '';
    aiHint.className = 'hint';
  }

  function applyAiFieldErrors(fieldErrors) {
    const map = { base_url: aiBaseUrl, model: aiModel, api_key: aiKey, target_lang: aiTarget };
    let first = null;
    for (const key of Object.keys(fieldErrors || {})) {
      const el = map[key];
      if (el) {
        setFieldInvalid(el, true);
        if (!first) first = el;
      }
    }
    if (first) first.focus();
  }

  function renderAiConfig(d) {
    const c = d.config || {};
    lastAiConfig = c;
    clearAiFieldErrors();
    aiEnabled.checked = Boolean(c.enabled);
    aiBaseUrl.value = c.base_url || '';
    aiModel.value = c.model || '';
    aiKey.value = '';
    aiKey.placeholder = c.api_key_set ? `已保存：${c.api_key}（留空保持不变）` : 'sk-…';
    if (aiClearKey) aiClearKey.hidden = !c.api_key_set;
    aiBilingual.checked = c.embed_bilingual !== false;
    const langs = d.target_langs || [];
    if (!aiTarget.options.length) {
      langs.forEach((l) => {
        const opt = document.createElement('option');
        opt.value = l;
        opt.textContent = l;
        aiTarget.appendChild(opt);
      });
    }
    aiTarget.value = c.target_lang || langs[0] || '中文';
    aiHint.textContent = '';
    aiStatus.textContent = '';
    aiLoaded = true;
  }

  async function loadAiConfig() {
    if (aiLoaded) return;
    try {
      const resp = await fetch('/api/ai');
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      renderAiConfig(await resp.json());
    } catch (err) {
      aiHint.textContent = `读取失败：${err.message}`;
      aiHint.className = 'hint err';
    }
  }

  function collectAiConfig() {
    const body = {
      enabled: aiEnabled.checked,
      base_url: aiBaseUrl.value.trim(),
      model: aiModel.value.trim(),
      target_lang: aiTarget.value,
      translate_lyrics: true,
      embed_bilingual: aiBilingual.checked,
    };
    const k = aiKey.value.trim();
    if (k) body.api_key = k;
    return body;
  }

  function validateAiFormClient(forTestOnly = false) {
    clearAiFieldErrors();
    const prev = lastAiConfig || {};
    const baseUrl = aiBaseUrl.value.trim();
    const model = aiModel.value.trim();
    const rawKey = aiKey.value.trim();
    const enabled = aiEnabled.checked;

    const isDisableOnly = !forTestOnly
      && Boolean(prev.enabled)
      && !enabled
      && !rawKey
      && baseUrl === String(prev.base_url || '').trim()
      && model === String(prev.model || '').trim();
    if (isDisableOnly) return { ok: true, isDisableOnly: true };

    const errs = {};
    if (!isValidHttpUrl(baseUrl)) {
      errs.base_url = 'API 地址未正确配置（需为完整的 http:// 或 https:// 地址）';
    }
    if (!model || /\s/.test(model)) {
      errs.model = '请填写有效的模型名称（不含空格）';
    }
    if (rawKey) {
      if (rawKey.includes('…') || rawKey === '已设置') {
        errs.api_key = '请填写完整的真实 API Key，不能填入掩码';
      } else if (rawKey.length < 4 || /\s/.test(rawKey)) {
        errs.api_key = 'API Key 格式不正确';
      }
    } else if (!prev.api_key_set) {
      errs.api_key = '请填写 API Key';
    }
    if (!aiTarget.value) {
      errs.target_lang = '请选择目标语言';
    }

    if (Object.keys(errs).length) {
      applyAiFieldErrors(errs);
      const firstMsg = Object.values(errs)[0];
      aiHint.textContent = `未保存：${firstMsg}`;
      aiHint.className = 'hint err';
      return { ok: false, error: firstMsg };
    }
    return { ok: true, isDisableOnly: false };
  }

  aiSave.addEventListener('click', async () => {
    const check = validateAiFormClient(false);
    if (!check.ok) {
      showToast(check.error, 'err');
      return;
    }
    aiSave.disabled = true;
    aiTest.disabled = true;
    const oldText = aiSave.textContent;
    aiSave.textContent = check.isDisableOnly ? '保存中…' : '测试并保存中…';
    aiStatus.textContent = check.isDisableOnly
      ? '正在保存…'
      : '正在测试 AI 接口连通性，测试通过后自动保存…';
    aiStatus.className = 'hint';
    try {
      const resp = await fetch('/api/ai', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(collectAiConfig()),
      });
      const d = await resp.json();
      if (!resp.ok) {
        if (d && d.field_errors) applyAiFieldErrors(d.field_errors);
        throw new Error((d && (d.error || d.message)) || `HTTP ${resp.status}`);
      }
      aiLoaded = false;
      renderAiConfig(d);
      if (d.tested) {
        aiStatus.textContent = `测试通过并已保存（模型返回：${d.test_message || '可用'}）`;
      } else {
        aiStatus.textContent = aiEnabled.checked ? `已启用，目标语言：${aiTarget.value}` : '已关闭 AI 翻译并保存';
      }
      aiStatus.className = 'hint ok';
      showToast(d.tested ? '测试通过，AI 配置已保存' : 'AI 配置已保存', 'ok');
    } catch (err) {
      aiStatus.textContent = err.message;
      aiStatus.className = 'hint err';
      showToast('AI 测试未通过，未保存', 'err');
    } finally {
      aiSave.disabled = false;
      aiTest.disabled = false;
      aiSave.textContent = oldText;
    }
  });

  aiTest.addEventListener('click', async () => {
    const check = validateAiFormClient(true);
    if (!check.ok) {
      showToast(check.error, 'err');
      return;
    }
    aiTest.disabled = true;
    aiSave.disabled = true;
    const oldText = aiTest.textContent;
    aiTest.textContent = '测试中…';
    aiStatus.textContent = '正在请求接口…';
    aiStatus.className = 'hint';
    try {
      const resp = await fetch('/api/ai/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(collectAiConfig()),
      });
      const d = await resp.json();
      if (d.ok) {
        aiStatus.textContent = `连接测试通过（模型返回：${d.message}），点击「测试并保存」即可落盘`;
        aiStatus.className = 'hint ok';
        showToast('AI 连接测试通过', 'ok');
      } else {
        if (d && d.field_errors) applyAiFieldErrors(d.field_errors);
        aiStatus.textContent = `连接失败：${d.message}`;
        aiStatus.className = 'hint err';
        showToast('AI 连接测试失败', 'err');
      }
    } catch (err) {
      aiStatus.textContent = `测试失败：${err.message}`;
      aiStatus.className = 'hint err';
    } finally {
      aiTest.disabled = false;
      aiSave.disabled = false;
      aiTest.textContent = oldText;
    }
  });

  if (aiClearKey) {
    aiClearKey.addEventListener('click', async () => {
      aiClearKey.disabled = true;
      try {
        const resp = await fetch('/api/ai', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ clear_api_key: true }),
        });
        const d = await resp.json();
        if (!resp.ok) throw new Error(d.error || `HTTP ${resp.status}`);
        aiLoaded = false;
        renderAiConfig(d);
        aiStatus.textContent = '已清空 API Key 并关闭 AI 翻译';
        aiStatus.className = 'hint ok';
        showToast('已清空 AI 密钥', 'ok');
      } catch (err) {
        aiHint.textContent = `清空失败：${err.message}`;
        aiHint.className = 'hint err';
      } finally {
        aiClearKey.disabled = false;
      }
    });
  }

  /* ---------- Sources Picker ---------- */
  const sourcePicker = $('sourcePicker');
  const sourceTrigger = $('sourceTrigger');
  const sourcePopover = $('sourcePopover');
  const sourceBadge = $('sourceBadge');
  const sourceList = $('sourceList');
  const sourcesFilter = $('sourcesFilter');
  const sourcesAll = $('sourcesAll');
  const sourcesNone = $('sourcesNone');
  const sourcesCount = $('sourcesCount');
  const selectedSourcesHint = $('selectedSourcesHint');

  const ALL_SOURCES = [];
  const UNAVAILABLE = {};
  const selectedSources = new Set();
  let filterText = '';
  let sourceOpen = false;

  const allNames = () => [...ALL_SOURCES, ...Object.keys(UNAVAILABLE)];
  const filteredSources = () => {
    const q = filterText.toLowerCase();
    return q ? allNames().filter((n) => n.toLowerCase().includes(q) || zh(n).toLowerCase().includes(q)) : allNames();
  };

  function updateSourceSummary() {
    sourceBadge.textContent = String(selectedSources.size);
    sourcesCount.textContent = `${selectedSources.size} / ${allNames().length}`;
    const names = [...selectedSources].map(zh);
    selectedSourcesHint.textContent = names.length ? `已选来源：${names.join(' · ')}` : '未选择来源';
  }

  // 记住用户选过的来源；空数组也保存，这样清空后下次不会又跳回默认三项。
  function persistSourceSelection() {
    settings.sources = allNames().filter((n) => selectedSources.has(n));
    saveSettings();
  }

  function toggleSource(open) {
    sourceOpen = open;
    sourcePopover.classList.toggle('open', open);
    sourceTrigger.classList.toggle('open', open);
    sourceTrigger.setAttribute('aria-expanded', String(open));
    if (open) {
      toggleHistory(false);
      sourcesFilter.focus();
    }
  }
  sourceTrigger.addEventListener('click', () => toggleSource(!sourceOpen));
  document.addEventListener('click', (e) => {
    if (sourceOpen && !sourcePicker.contains(e.target)) toggleSource(false);
  });

  function renderSources() {
    const items = filteredSources();
    sourceList.innerHTML = '';
    if (!allNames().length) {
      sourceList.innerHTML = '<div class="source-empty">无可用来源</div>';
      return;
    }
    if (!items.length) {
      sourceList.innerHTML = '<div class="source-empty">没有匹配的来源</div>';
      return;
    }
    items.forEach((name) => {
      const disabled = name in UNAVAILABLE;
      const row = document.createElement('label');
      row.className = 'source-item' + (disabled ? ' disabled' : '');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = selectedSources.has(name);
      cb.disabled = disabled;
      const span = document.createElement('span');
      span.className = 'source-name';
      span.textContent = zh(name);
      row.append(cb, span);
      if (disabled) {
        const hint = document.createElement('span');
        hint.className = 'source-hint';
        hint.textContent = '需凭证';
        row.appendChild(hint);
        row.title = UNAVAILABLE[name];
      }
      cb.addEventListener('change', () => {
        if (cb.checked) selectedSources.add(name);
        else selectedSources.delete(name);
        updateSourceSummary();
        persistSourceSelection();
      });
      sourceList.appendChild(row);
    });
  }

  sourcesFilter.addEventListener('input', () => { filterText = sourcesFilter.value.trim(); renderSources(); });
  sourcesAll.addEventListener('click', () => {
    filteredSources().forEach((n) => { if (!(n in UNAVAILABLE)) selectedSources.add(n); });
    renderSources();
    updateSourceSummary();
    persistSourceSelection();
  });
  sourcesNone.addEventListener('click', () => {
    filteredSources().forEach((n) => selectedSources.delete(n));
    renderSources();
    updateSourceSummary();
    persistSourceSelection();
  });

  async function loadSources(keepSelection = false) {
    try {
      const resp = await fetch('/api/sources');
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      ALL_SOURCES.length = 0;
      ALL_SOURCES.push(...(data.sources || []));
      Object.keys(UNAVAILABLE).forEach((k) => delete UNAVAILABLE[k]);
      Object.assign(UNAVAILABLE, data.unavailable || {});
      if (!keepSelection) {
        selectedSources.clear();
        const saved = Array.isArray(settings.sources) ? settings.sources : null;
        (saved || DEFAULT_SOURCES)
          .filter((s) => ALL_SOURCES.includes(s))
          .forEach((s) => selectedSources.add(s));
      } else {
        for (const s of [...selectedSources]) {
          if (!ALL_SOURCES.includes(s)) selectedSources.delete(s);
        }
      }
      renderSources();
      updateSourceSummary();
    } catch {
      sourceList.innerHTML = '<div class="source-empty">来源加载失败</div>';
      setStatus('后端未连接', 'err');
    }
  }

  /* ---------- Search History ---------- */
  const keyword = $('keyword');
  const keywordClear = $('keywordClear');
  const historyPop = $('historyPop');
  const historyList = $('historyList');
  const historyClear = $('historyClear');
  let historyOpen = false;

  const loadHistory = () => { try { return JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]'); } catch { return []; } };
  const saveHistory = (h) => localStorage.setItem(HISTORY_KEY, JSON.stringify(h));
  const addHistory = (kw) => {
    kw = kw.trim();
    if (!kw) return;
    saveHistory([kw, ...loadHistory().filter((x) => x !== kw)].slice(0, MAX_HISTORY));
  };

  function toggleHistory(open) {
    historyOpen = open;
    historyPop.classList.toggle('open', open);
    if (open && sourceOpen) toggleSource(false);
  }

  function renderHistory() {
    const hist = loadHistory();
    historyList.innerHTML = '';
    if (!hist.length) {
      historyList.innerHTML = '<div class="history-empty">暂无搜索记录</div>';
      return;
    }
    hist.forEach((kw) => {
      const li = document.createElement('li');
      li.className = 'history-item';
      const span = document.createElement('span');
      span.className = 'kw';
      span.textContent = kw;
      const del = document.createElement('span');
      del.className = 'del';
      del.textContent = '×';
      li.append(span, del);
      li.addEventListener('mousedown', (e) => {
        e.preventDefault();
        keyword.value = kw;
        keywordClear.hidden = false;
        toggleHistory(false);
        doSearch();
      });
      del.addEventListener('mousedown', (e) => {
        e.stopPropagation();
        e.preventDefault();
        saveHistory(loadHistory().filter((x) => x !== kw));
        renderHistory();
      });
      historyList.appendChild(li);
    });
  }

  keyword.addEventListener('focus', () => { renderHistory(); toggleHistory(true); });
  keyword.addEventListener('blur', () => setTimeout(() => toggleHistory(false), 140));
  keyword.addEventListener('input', () => { keywordClear.hidden = !keyword.value; });
  keywordClear.addEventListener('click', () => {
    keyword.value = '';
    keywordClear.hidden = true;
    keyword.focus();
  });
  historyClear.addEventListener('mousedown', (e) => {
    e.preventDefault();
    saveHistory([]);
    renderHistory();
  });

  const QUICK_POOL = [
    '周杰伦', '陈奕迅', '王菲', '方大同', '陶喆', '孙燕姿',
    '林俊杰', '蔡健雅', '张国荣', '邓丽君', '李宗盛', '五月天',
    '万能青年旅店', '草东没有派对', '告五人', '新裤子', '伍佰', '许巍',
    '坂本龙一', '久石让', '肖邦', '德彪西', '巴赫', 'Max Richter',
    'Hans Zimmer', '宇多田光', '米津玄师', 'RADWIMPS', 'Daft Punk', 'Nujabes',
    'Norah Jones', 'Miles Davis', 'Bill Evans', 'Radiohead', 'Coldplay', 'Tame Impala',
  ];
  const quickLinksEl = $('quickLinks');
  function pickRandomQuick(count = 3) {
    const arr = [...QUICK_POOL];
    for (let i = arr.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [arr[i], arr[j]] = [arr[j], arr[i]];
    }
    return arr.slice(0, count);
  }
  const REROLL_SVG =
    '<svg class="reroll-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M21 12a9 9 0 1 1-2.64-6.36" /><polyline points="21 3 21 9 15 9" /></svg>';
  let quickRerollBtn = null;
  let rerollTimer = 0;

  function ensureQuickReroll() {
    if (quickRerollBtn) return quickRerollBtn;
    quickRerollBtn = document.createElement('button');
    quickRerollBtn.type = 'button';
    quickRerollBtn.className = 'btn-link quick-reroll';
    quickRerollBtn.innerHTML = `${REROLL_SVG}<span>换一组</span>`;
    quickRerollBtn.addEventListener('click', () => {
      clearTimeout(rerollTimer);
      quickRerollBtn.classList.remove('spinning');
      void quickRerollBtn.offsetWidth;
      quickRerollBtn.classList.add('spinning');
      rerollTimer = setTimeout(() => quickRerollBtn.classList.remove('spinning'), 380);
      renderQuickLinks(true);
    });
    return quickRerollBtn;
  }

  function renderQuickLinks(animate = false) {
    if (!quickLinksEl) return;
    const reroll = ensureQuickReroll();
    quickLinksEl.querySelectorAll('.quick-artist').forEach((el) => el.remove());
    const frag = document.createDocumentFragment();
    pickRandomQuick(3).forEach((name, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-outline btn-sm quick-artist' + (animate ? ' quick-enter' : '');
      if (animate) btn.style.setProperty('--q-delay', `${idx * 45}ms`);
      btn.textContent = name;
      btn.addEventListener('click', () => {
        keyword.value = name;
        keywordClear.hidden = false;
        doSearch();
      });
      frag.appendChild(btn);
    });
    quickLinksEl.insertBefore(frag, reroll.parentNode === quickLinksEl ? reroll : null);
    if (reroll.parentNode !== quickLinksEl) quickLinksEl.appendChild(reroll);
  }
  renderQuickLinks(false);

  /* ---------- Search & Streaming Console ---------- */
  const searchBtn = $('searchBtn');
  const consoleCard = $('consoleCard');
  const consoleStatus = $('consoleStatus');
  const consoleBar = $('consoleBar');
  const consoleBody = $('consoleBody');
  const consoleCollapse = $('consoleCollapse');
  const consoleToggle = $('consoleToggle');
  const resultsEl = $('results');
  const batchBar = $('batchBar');
  const batchAll = $('batchAll');
  const batchInvert = $('batchInvert');
  const batchClear = $('batchClear');
  const filterPreviewBtn = $('filterPreviewBtn');
  const batchCount = $('batchCount');
  const batchDownload = $('batchDownload');

  let searching = false;
  let progTotal = 0;
  let progDone = 0;
  let currentResults = [];
  let allRawResults = [];
  let lastKeyword = '';
  let previewOnly = false;
  const selectedIds = new Set();

  function setCollapseOpen(collapseEl, toggleBtn, open, openLabel, closedLabel) {
    collapseEl.classList.toggle('open', open);
    collapseEl.setAttribute('aria-hidden', String(!open));
    toggleBtn.setAttribute('aria-expanded', String(open));
    const lbl = toggleBtn.querySelector('.toggle-label');
    if (lbl) lbl.textContent = open ? openLabel : closedLabel;
    else toggleBtn.textContent = open ? openLabel : closedLabel;
  }

  consoleToggle.addEventListener('click', () => {
    const open = !consoleCollapse.classList.contains('open');
    setCollapseOpen(consoleCollapse, consoleToggle, open, '收起日志', '展开日志');
  });

  function logLine(target, text, cls = '') {
    const row = document.createElement('div');
    row.className = 'log-line' + (cls ? ' ' + cls : '');
    const t = document.createElement('span');
    t.className = 't';
    t.textContent = clockStr();
    const msg = document.createElement('span');
    msg.className = 'msg';
    msg.textContent = text;
    row.append(t, msg);
    target.appendChild(row);
    target.scrollTop = target.scrollHeight;
  }

  function setSearchProgress(done, total) {
    progDone = done;
    progTotal = total;
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    consoleBar.style.width = `${pct}%`;
    if (total > 0) consoleStatus.textContent = `${done} / ${total} 个来源`;
  }

  function updateBatchBar() {
    const total = currentResults.length;
    const n = selectedIds.size;
    batchBar.hidden = total === 0;
    batchCount.textContent = n ? `已选 ${n} / ${total} 项` : `共 ${total} 项`;
    batchDownload.disabled = n === 0;
    batchAll.checked = total > 0 && n === total;
    batchAll.indeterminate = n > 0 && n < total;
    batchClear.disabled = n === 0;
    batchInvert.disabled = total === 0;
    resultsEl.querySelectorAll('.result-row').forEach((row) => {
      const box = row.querySelector('.pick');
      if (!box) return;
      const on = selectedIds.has(box.dataset.id);
      box.checked = on;
      row.classList.toggle('picked', on);
    });
  }

  function updateFilterButton(all) {
    const pvCount = all.filter((r) => r.previewable).length;
    filterPreviewBtn.hidden = all.length === 0;
    filterPreviewBtn.classList.toggle('active', previewOnly);
    filterPreviewBtn.setAttribute('aria-pressed', String(previewOnly));
    filterPreviewBtn.textContent = pvCount ? `仅看可试听 (${pvCount})` : '仅看可试听 (0)';
    filterPreviewBtn.disabled = pvCount === 0 && !previewOnly;
  }

  function renderResults(results, kw) {
    allRawResults = Array.isArray(results) ? results : [];
    lastKeyword = kw || lastKeyword;
    updateFilterButton(allRawResults);

    if (!allRawResults.length) {
      currentResults = [];
      selectedIds.clear();
      updateBatchBar();
      resultsEl.innerHTML = `<div class="empty-state"><p class="empty-title">未找到 "${escapeHtml(kw)}" 相关结果</p><p class="empty-sub">尝试更换关键词或勾选更多音乐来源</p></div>`;
      return;
    }

    const filtered = previewOnly ? allRawResults.filter((r) => r.previewable) : allRawResults;
    const ordered = [...filtered].sort((a, b) =>
      qualityRank(a) - qualityRank(b) || sizeToBytes(b.file_size) - sizeToBytes(a.file_size));
    currentResults = ordered;
    const validIds = new Set(ordered.map((r) => r.id));
    for (const id of [...selectedIds]) {
      if (!validIds.has(id)) selectedIds.delete(id);
    }

    if (!ordered.length) {
      updateBatchBar();
      batchBar.hidden = false;
      batchCount.textContent = '共 0 项';
      resultsEl.innerHTML = '<div class="empty-state"><p class="empty-title">当前结果暂无可试听音频</p><p class="empty-sub">点击上方“仅看可试听”切回全部结果查看封面与下载项</p></div>';
      return;
    }

    resultsEl.innerHTML = '';
    const frag = document.createDocumentFragment();
    ordered.forEach((r, idx) => {
      const row = document.createElement('div');
      const isCur = Boolean(currentSong && currentSong.id === r.id);
      row.className = 'result-row'
        + (idx < 14 ? ' row-enter' : '')
        + (selectedIds.has(r.id) ? ' picked' : '')
        + (isCur ? ' is-current' + (!audioEl.paused ? ' is-playing' : '') : '');
      if (idx < 14) row.style.setProperty('--row-delay', `${idx * 24}ms`);
      row.dataset.id = r.id;

      const artist = String(r.singers || '').trim();
      const album = String(r.album || '').trim();
      const duration = String(r.duration || '').trim();
      const ext = String(r.ext || '').replace(/^\./, '').toUpperCase();
      const size = fmtSize(r.file_size);
      const sizeBytes = sizeToBytes(r.file_size);
      const sizeTitle = sizeBytes >= 0 ? `${Math.round(sizeBytes)} bytes` : '';
      const lossless = LOSSLESS_EXTS.has(ext);

      const metaParts = [
        `<span>${escapeHtml(zh(r.source))}</span>`,
        album ? `<span>${escapeHtml(album)}</span>` : '',
        duration ? `<span class="mono-num">${escapeHtml(duration)}</span>` : '',
        ext ? `<span class="mono-num${lossless ? ' lossless' : ''}">${escapeHtml(ext)}</span>` : '',
        size ? `<span class="mono-num" title="${escapeHtml(sizeTitle)}">${escapeHtml(size)}</span>` : '',
      ].filter(Boolean).join('<span aria-hidden="true">·</span>');

      const artTag = r.previewable ? 'button' : 'div';
      const artAttrs = r.previewable
        ? `type="button" class="result-art can-play" aria-label="试听 ${escapeHtml(r.song_name || '')}" title="点击试听"`
        : 'class="result-art"';
      const pvBtnHtml = r.previewable
        ? `<button class="btn btn-outline btn-sm pv${isCur ? ' active' : ''}" type="button">${isCur && !audioEl.paused ? '暂停' : '试听'}</button>`
        : '<button class="btn btn-outline btn-sm is-unavailable" type="button" disabled title="该来源未提供免费直链试听">无试听</button>';

      row.innerHTML = `
        <input type="checkbox" class="pick" data-id="${escapeHtml(r.id)}" aria-label="选择 ${escapeHtml(r.song_name || '')}"${selectedIds.has(r.id) ? ' checked' : ''} />
        <${artTag} ${artAttrs}></${artTag}>
        <div class="result-main">
          <div class="result-title-line">
            <span class="result-name">${escapeHtml(r.song_name || '(未知)')}</span>
            ${artist ? `<span class="result-artist">${escapeHtml(artist)}</span>` : ''}
          </div>
          <div class="result-meta">${metaParts}</div>
        </div>
        <div class="result-actions">
          ${pvBtnHtml}
          <button class="btn btn-outline btn-sm dl" type="button">下载</button>
        </div>`;

      const art = row.querySelector('.result-art');
      if (r.cover_url) {
        const img = document.createElement('img');
        img.src = `/api/cover?id=${encodeURIComponent(r.id)}`;
        img.alt = `${r.song_name || '专辑'}封面`;
        img.loading = idx < 16 ? 'eager' : 'lazy';
        img.decoding = 'async';
        img.referrerPolicy = 'no-referrer';
        img.addEventListener('error', () => {
          img.remove();
          if (!art.querySelector('svg:not(.ico-play):not(.ico-pause)')) {
            art.insertAdjacentHTML('afterbegin', MUSIC_SVG);
          }
        });
        art.appendChild(img);
      } else {
        art.innerHTML = MUSIC_SVG;
      }
      if (r.previewable) {
        art.insertAdjacentHTML('beforeend', ART_OVERLAY_HTML);
      }

      const pick = row.querySelector('.pick');
      pick.addEventListener('click', (e) => e.stopPropagation());
      pick.addEventListener('change', () => {
        if (pick.checked) selectedIds.add(r.id);
        else selectedIds.delete(r.id);
        updateBatchBar();
      });
      row.addEventListener('click', (e) => {
        if (e.target.closest('button, input')) return;
        pick.checked = !pick.checked;
        if (pick.checked) selectedIds.add(r.id);
        else selectedIds.delete(r.id);
        updateBatchBar();
      });

      const pv = row.querySelector('.pv');
      if (pv) {
        if (isCur) currentBtn = pv;
        pv.addEventListener('click', () => preview(r, pv));
        art.addEventListener('click', (e) => {
          e.stopPropagation();
          preview(r, pv);
        });
      }
      const dl = row.querySelector('.dl');
      dl.addEventListener('click', () => downloadWithDuplicateCheck([r], dl));
      frag.appendChild(row);
    });
    resultsEl.appendChild(frag);
    updateBatchBar();
  }

  filterPreviewBtn.addEventListener('click', () => {
    previewOnly = !previewOnly;
    renderResults(allRawResults, lastKeyword);
  });

  batchAll.addEventListener('change', () => {
    if (batchAll.checked) currentResults.forEach((r) => selectedIds.add(r.id));
    else selectedIds.clear();
    updateBatchBar();
  });
  batchInvert.addEventListener('click', () => {
    currentResults.forEach((r) => {
      if (selectedIds.has(r.id)) selectedIds.delete(r.id);
      else selectedIds.add(r.id);
    });
    updateBatchBar();
  });
  batchClear.addEventListener('click', () => {
    selectedIds.clear();
    updateBatchBar();
  });
  batchDownload.addEventListener('click', () => {
    const picked = currentResults.filter((r) => selectedIds.has(r.id));
    if (picked.length) downloadWithDuplicateCheck(picked);
  });

  async function readNdjsonStream(resp, onEvent) {
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    const handle = (raw) => {
      if (!raw) return;
      let evt = null;
      try { evt = JSON.parse(raw); } catch { return; }
      if (evt) onEvent(evt);
    };
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n')) >= 0) {
          const raw = buf.slice(0, idx).trim();
          buf = buf.slice(idx + 1);
          handle(raw);
        }
      }
      buf += decoder.decode();
      handle(buf.trim());
    } catch (err) {
      await reader.cancel().catch(() => {});
      throw err;
    }
  }

  async function doSearch() {
    if (searching) return;
    const kw = keyword.value.trim();
    if (!kw) { showToast('请输入搜索关键词', 'warn'); return; }
    if (!selectedSources.size) { showToast('请至少选择一个音乐来源', 'warn'); return; }

    addHistory(kw);
    toggleHistory(false);
    toggleSource(false);
    searching = true;
    searchBtn.disabled = true;
    searchBtn.textContent = '搜索中…';
    consoleCard.hidden = false;
    consoleBody.innerHTML = '';
    setCollapseOpen(consoleCollapse, consoleToggle, false, '收起日志', '展开日志');
    consoleBar.style.width = '0%';
    consoleStatus.textContent = '准备中…';
    progTotal = 0;
    progDone = 0;
    currentResults = [];
    allRawResults = [];
    lastKeyword = kw;
    selectedIds.clear();
    updateFilterButton([]);
    updateBatchBar();
    resultsEl.innerHTML = '<div class="empty-state"><p class="empty-title">正在检索…</p><p class="empty-sub">各来源结果会实时显示</p></div>';
    setStatus(`正在搜索「${kw}」…`);

    const partial = [];
    let final = null;
    try {
      const resp = await fetch('/api/search/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ keyword: kw, sources: [...selectedSources] }),
      });
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
      await readNdjsonStream(resp, (e) => {
        switch (e.type) {
          case 'phase':
            logLine(consoleBody, e.text, 'head');
            break;
          case 'start':
            logLine(consoleBody, `${zh(e.source)} 开始搜索`);
            setSearchProgress(progDone, progTotal + 1);
            break;
          case 'done_source':
            logLine(consoleBody, `${zh(e.source)} 返回 ${e.count} 条 (${e.elapsed}s)`, 'ok');
            setSearchProgress(progDone + 1, progTotal);
            if (Array.isArray(e.results) && e.results.length) {
              partial.push(...e.results);
              renderResults(partial, kw);
            }
            break;
          case 'error_source':
            logLine(consoleBody, `${zh(e.source)} 失败：${e.error}`, 'err');
            setSearchProgress(progDone + 1, progTotal);
            break;
          case 'fatal':
            throw new Error(e.error);
          case 'finished':
            final = e;
            setSearchProgress(progTotal, progTotal);
            logLine(consoleBody, `全部完成：${e.total} 条 · 用时 ${e.elapsed}s`, 'head');
            break;
        }
      });

      if (final) {
        renderResults(final.results || [], kw);
        const failCount = Object.keys(final.failed_sources || {}).length;
        consoleStatus.textContent = `完成 · ${final.total} 条` + (failCount ? ` · ${failCount} 源失败` : '');
        setStatus(`搜索完成：${final.total} 条结果`);
      } else {
        consoleStatus.textContent = '已结束';
        renderResults(partial, kw);
      }
    } catch (err) {
      logLine(consoleBody, `搜索异常：${err.message}`, 'err');
      consoleStatus.textContent = '出错';
      resultsEl.innerHTML = `<div class="empty-state"><p class="empty-title">搜索失败</p><p class="empty-sub">${escapeHtml(err.message)}</p></div>`;
      setStatus(`搜索失败：${err.message}`, 'err');
    } finally {
      searching = false;
      searchBtn.disabled = false;
      searchBtn.textContent = '搜索';
    }
  }

  searchBtn.addEventListener('click', doSearch);
  keyword.addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });

  /* ---------- Downloads View & Queue ---------- */
  const dlConsoleStatus = $('dlConsoleStatus');
  const dlConsoleSub = $('dlConsoleSub');
  const dlStatTotal = $('dlStatTotal');
  const dlStatDone = $('dlStatDone');
  const dlStatFail = $('dlStatFail');
  const dlStatSkip = $('dlStatSkip');
  const dlTaskCard = $('dlTaskCard');
  const dlQueue = $('dlQueue');
  const dlEmpty = $('dlEmpty');
  const dlClearDone = $('dlClearDone');
  const dlRawLog = $('dlRawLog');
  const dlLogCollapse = $('dlLogCollapse');
  const dlLogToggle = $('dlLogToggle');
  const dlLogCount = $('dlLogCount');
  const navDlCount = $('navDlCount');

  const DL_STATUS_TEXT = {
    queued: '排队中',
    running: '下载中',
    done: '已完成',
    fail: '失败',
    skipped: '已跳过',
  };

  let dlTasks = [];
  let dlCurrentId = null;
  let dlLogs = 0;

  function dlLog(text, cls = '') {
    logLine(dlRawLog, text, cls);
    dlLogs += 1;
    dlLogCount.textContent = `${dlLogs} 行`;
  }

  function resetDownloads() {
    dlTasks = [];
    dlCurrentId = null;
    dlLogs = 0;
    dlRawLog.innerHTML = '';
    dlLogCount.textContent = '0 行';
    renderDownloads();
  }

  dlLogToggle.addEventListener('click', () => {
    const open = !dlLogCollapse.classList.contains('open');
    setCollapseOpen(dlLogCollapse, dlLogToggle, open, '隐藏日志', '显示日志');
  });

  dlClearDone.addEventListener('click', resetDownloads);

  function renderDownloads() {
    const total = dlTasks.length;
    const done = dlTasks.filter((t) => t.status === 'done').length;
    const fail = dlTasks.filter((t) => t.status === 'fail').length;
    const skip = dlTasks.filter((t) => t.status === 'skipped').length;
    const running = dlTasks.find((t) => t.status === 'running');

    dlStatTotal.textContent = String(total);
    dlStatDone.textContent = String(done);
    dlStatFail.textContent = String(fail);
    dlStatSkip.textContent = String(skip);
    dlClearDone.hidden = total === 0 || Boolean(running);
    dlEmpty.hidden = total > 0;

    if (!total) {
      dlConsoleStatus.textContent = '就绪';
      dlConsoleSub.textContent = '等待下载任务';
      navDlCount.hidden = true;
    } else if (running) {
      const idx = dlTasks.indexOf(running) + 1;
      dlConsoleStatus.textContent = `正在下载 ${idx} / ${total}`;
      dlConsoleSub.textContent = `${running.title} · ${running.stage || '处理中'}`;
      navDlCount.textContent = `${done + fail + skip}/${total}`;
      navDlCount.hidden = false;
    } else {
      dlConsoleStatus.textContent = `已结束 ${done + fail + skip} / ${total}`;
      dlConsoleSub.textContent = `完成 ${done} · 失败 ${fail} · 跳过 ${skip}`;
      navDlCount.textContent = `${total}`;
      navDlCount.hidden = false;
    }

    const active = dlTasks.find((t) => t.id === dlCurrentId) || running;
    if (active) {
      dlTaskCard.hidden = false;
      dlTaskCard.innerHTML = `
        <div class="active-task-head">
          <span class="active-task-title">${escapeHtml(active.title)}</span>
          <span class="mono-num muted">${Math.round(active.pct || 0)}%</span>
        </div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.max(0, Math.min(100, active.pct || 0))}%"></div></div>
        <div class="muted">${escapeHtml(active.error || active.stage || '')}</div>`;
    } else {
      dlTaskCard.hidden = true;
      dlTaskCard.innerHTML = '';
    }

    dlQueue.innerHTML = '';
    dlTasks.forEach((t, i) => {
      const row = document.createElement('div');
      row.className = 'queue-row' + (t.id === dlCurrentId ? ' active' : '');
      row.dataset.status = t.status;
      row.innerHTML = `
        <span class="track-idx">${i + 1}</span>
        <div class="queue-main">
          <div class="queue-top">
            <span class="queue-title">${escapeHtml(t.title)}</span>
            <span class="queue-meta">${escapeHtml([t.artist, zh(t.source)].filter(Boolean).join(' · '))}</span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${Math.max(0, Math.min(100, t.pct || 0))}%"></div></div>
        </div>
        <span class="queue-state">${escapeHtml(DL_STATUS_TEXT[t.status] || t.status)}</span>`;
      if (t.error) row.title = t.error;
      dlQueue.appendChild(row);
    });
  }

  /* ---------- Duplicate Check Modal ---------- */
  const dupMask = $('dupMask');
  const dupList = $('dupList');
  const dupHint = $('dupHint');
  const dupClose = $('dupClose');
  const dupCancel = $('dupCancel');
  const dupConfirm = $('dupConfirm');
  const dupAllKeep = $('dupAllKeep');
  const dupAllSkip = $('dupAllSkip');
  const dupState = { rows: [], resolve: null };

  function openDupModal(rows) {
    dupState.rows = rows;
    const upgN = rows.filter((r) => r.kind === 'upgrade').length;
    const skipN = rows.length - upgN;
    dupHint.textContent = upgN
      ? (skipN ? `${skipN} 首同版默认跳过，${upgN} 首可升级音质默认继续。` : `${upgN} 首检测到更高音质，默认继续下载。`)
      : `共 ${rows.length} 首同版已存在，默认跳过；如需重新下载请勾选对应条目。`;
    const fmtMb = (b) => (b > 0 ? ` (${(b / 1048576).toFixed(1)} MB)` : '');
    dupList.innerHTML = rows.map((r, i) => {
      const isUpg = r.kind === 'upgrade';
      const tagText = isUpg ? '音质升级' : (r.kind === 'similar' ? '疑似同版' : '同版重复');
      const hit0 = r.hits[0] || {};
      return `
      <div class="dup-row${isUpg ? ' is-upgrade' : ''}" data-i="${i}">
        <div class="dup-row-main">
          <div class="dup-row-title">${escapeHtml(r.song.song_name || '')}<span class="dup-row-artist">${escapeHtml(r.song.singers || '')}</span><span class="dup-kind-tag ${escapeHtml(r.kind || 'exact')}">${tagText}</span></div>
          <div class="dup-row-meta">已有：${escapeHtml((hit0.filename || '') + fmtMb(hit0.size))} · ${escapeHtml((hit0.conflicts || []).join(' / '))}</div>
        </div>
        <label class="dup-switch"><input type="checkbox" class="dup-keep"${isUpg ? ' checked' : ''} /><span>继续</span></label>
      </div>`;
    }).join('');
    dupList.querySelectorAll('.dup-row').forEach((row) => {
      const box = row.querySelector('.dup-keep');
      row.addEventListener('click', (e) => {
        if (e.target === box || e.target.closest('.dup-switch')) return;
        box.checked = !box.checked;
      });
    });
    dupMask.hidden = false;
    void dupMask.offsetWidth;
    dupMask.classList.add('open');
  }

  let dupCloseTimer = 0;
  function closeDupModal(mode) {
    clearTimeout(dupCloseTimer);
    dupMask.classList.remove('open');
    const out = dupState.rows.map((r, i) => {
      const row = dupList.querySelector(`.dup-row[data-i="${i}"]`);
      return { song: r.song, keep: Boolean(row && row.querySelector('.dup-keep').checked) };
    });
    const cb = dupState.resolve;
    dupState.resolve = null;
    dupState.rows = [];
    dupCloseTimer = setTimeout(() => { dupMask.hidden = true; }, 220);
    if (cb) cb(mode === 'cancel' ? null : out);
  }

  dupClose.addEventListener('click', () => closeDupModal('cancel'));
  dupCancel.addEventListener('click', () => closeDupModal('cancel'));
  dupConfirm.addEventListener('click', () => closeDupModal('ok'));
  dupAllKeep.addEventListener('click', () => dupList.querySelectorAll('.dup-keep').forEach((b) => { b.checked = true; }));
  dupAllSkip.addEventListener('click', () => dupList.querySelectorAll('.dup-keep').forEach((b) => { b.checked = false; }));
  dupMask.addEventListener('click', (e) => { if (e.target === dupMask) closeDupModal('cancel'); });

  async function resolveDuplicates(songs) {
    const ids = songs.map((s) => s.id).filter(Boolean);
    if (!ids.length) return { proceed: songs, skipped: 0 };
    try {
      const resp = await fetch('/api/check-duplicates', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids }),
      });
      if (!resp.ok) return { proceed: songs, skipped: 0 };
      const data = await resp.json();
      const map = new Map((data.items || []).map((x) => [x.id, x]));
      const dups = songs
        .filter((s) => map.get(s.id)?.duplicate)
        .map((s) => {
          const item = map.get(s.id);
          return { song: s, kind: item.kind || (item.hits && item.hits[0] && item.hits[0].kind) || 'exact', hits: item.hits };
        });
      if (!dups.length) return { proceed: songs, skipped: 0 };
      if (dupState.resolve) closeDupModal('cancel');
      const choice = await new Promise((resolve) => {
        openDupModal(dups);
        dupState.resolve = resolve;
      });
      if (!choice) return { proceed: null, skipped: 0 };
      const keep = new Set(choice.filter((c) => c.keep).map((c) => c.song.id));
      const dupIds = new Set(dups.map((d) => d.song.id));
      const proceed = songs.filter((s) => !dupIds.has(s.id) || keep.has(s.id));
      return { proceed, skipped: songs.length - proceed.length };
    } catch {
      return { proceed: songs, skipped: 0 };
    }
  }

  let batchDownloading = false;

  async function downloadOne(song, btn) {
    const task = dlTasks.find((t) => t.id === song.id) || {
      id: song.id,
      title: song.song_name || '(未知)',
      artist: song.singers || '',
      source: song.source || '',
      status: 'running',
      pct: 0,
      stage: '准备中',
      error: '',
    };
    if (!dlTasks.includes(task)) dlTasks.push(task);
    dlCurrentId = task.id;
    task.status = 'running';
    task.pct = 0;
    task.error = '';
    task.stage = '准备中';
    renderDownloads();

    if (btn) {
      btn.disabled = true;
      btn.textContent = '下载中…';
    }
    dlLog(`开始：${task.title}`, 'head');
    try {
      const resp = await fetch('/api/download/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: song.id, song }),
      });
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
      let done = null;
      await readNdjsonStream(resp, (e) => {
        if (e.type === 'progress') {
          task.pct = Number(e.pct) || 0;
          task.stage = e.text || '';
          if (btn) btn.textContent = `${Math.round(task.pct)}%`;
          renderDownloads();
        } else if (e.type === 'log') {
          dlLog(e.text);
        } else if (e.type === 'fatal') {
          throw new Error(e.error || '下载失败');
        } else if (e.type === 'finished') {
          done = e;
        }
      });
      if (!done) throw new Error('下载流意外结束');
      const saved = done.saved?.[0];
      const fname = saved?.save_path ? String(saved.save_path).split(/[\\/]/).pop() : '';
      task.status = 'done';
      task.pct = 100;
      task.stage = fname ? `已保存：${fname}` : '完成';
      dlLog(fname ? `完成：${fname}` : '完成', 'ok');
      showToast(fname ? `已下载：${fname}` : '下载完成', 'ok');
      if (btn) btn.textContent = '已完成';
      return true;
    } catch (err) {
      task.status = 'fail';
      task.error = err.message || String(err);
      dlLog(`失败：${task.title} — ${task.error}`, 'err');
      showToast(`下载失败：${task.error}`, 'err');
      if (btn) btn.textContent = '重试';
      return false;
    } finally {
      if (btn) btn.disabled = false;
      renderDownloads();
    }
  }

  async function downloadWithDuplicateCheck(songs, btn) {
    if (batchDownloading || playlistRunning) { showToast('已有下载任务进行中，请等待完成', 'warn'); return; }
    batchDownloading = true;
    try {
      const { proceed, skipped } = await resolveDuplicates(songs);
      if (!proceed) return;
      if (!proceed.length) {
        showToast('已跳过全部重复歌曲', 'warn');
        return;
      }
      resetDownloads();
      proceed.forEach((s) => {
        dlTasks.push({
          id: s.id,
          title: s.song_name || '(未知)',
          artist: s.singers || '',
          source: s.source || '',
          status: 'queued',
          pct: 0,
          stage: '排队中',
          error: '',
        });
      });
      if (skipped) dlLog(`已跳过重复项 ${skipped} 首`, 'warn');
      renderDownloads();
      showToast(`已加入 ${proceed.length} 首到下载队列`);
      if (proceed.length > 1) switchView('downloads');
      for (const s of proceed) {
        const card = [...resultsEl.querySelectorAll('.result-row')].find((el) => el.dataset.id === s.id);
        await downloadOne(s, btn || card?.querySelector('.dl') || null);
      }
    } finally {
      batchDownloading = false;
    }
  }

  /* ---------- Playlist View ---------- */
  const playlistSource = $('playlistSource');
  const playlistUrl = $('playlistUrl');
  const playlistText = $('playlistText');
  const playlistFile = $('playlistFile');
  const playlistParse = $('playlistParse');
  const playlistHint = $('playlistHint');
  const playlistHead = $('playlistHead');
  const playlistName = $('playlistName');
  const playlistCount = $('playlistCount');
  const playlistDownload = $('playlistDownload');
  const playlistTracks = $('playlistTracks');
  const playlistEmpty = $('playlistEmpty');
  const playlistSelectAll = $('playlistSelectAll');
  const playlistInvert = $('playlistInvert');
  let playlistParsed = null;
  let playlistRunning = false;
  const playlistSelected = new Set();

  function updatePlaylistSelection() {
    const total = playlistParsed ? (playlistParsed.tracks || []).length : 0;
    const picked = playlistSelected.size;
    if (playlistSelectAll) {
      playlistSelectAll.checked = total > 0 && picked === total;
      playlistSelectAll.indeterminate = picked > 0 && picked < total;
      playlistSelectAll.disabled = playlistRunning || total === 0;
    }
    if (playlistInvert) playlistInvert.disabled = playlistRunning || total === 0;
    playlistCount.textContent = total ? `已选 ${picked} / ${total} 首` : '0 首';
    if (!playlistRunning) {
      playlistDownload.disabled = picked === 0;
      playlistDownload.textContent = picked === total && total > 0
        ? `下载全部 (${total})`
        : `下载所选 (${picked})`;
    }
    playlistTracks.querySelectorAll('.track-item').forEach((li) => {
      const idx = Number(li.dataset.index);
      const on = playlistSelected.has(idx);
      const cb = li.querySelector('.track-check');
      if (cb) {
        cb.checked = on;
        cb.disabled = playlistRunning;
      }
      li.classList.toggle('unselected', !on);
    });
  }

  if (playlistSelectAll) {
    playlistSelectAll.addEventListener('change', () => {
      if (playlistRunning || !playlistParsed) return;
      const total = (playlistParsed.tracks || []).length;
      playlistSelected.clear();
      if (playlistSelectAll.checked) {
        for (let i = 0; i < total; i += 1) playlistSelected.add(i);
      }
      updatePlaylistSelection();
    });
  }
  if (playlistInvert) {
    playlistInvert.addEventListener('click', () => {
      if (playlistRunning || !playlistParsed) return;
      const total = (playlistParsed.tracks || []).length;
      for (let i = 0; i < total; i += 1) {
        if (playlistSelected.has(i)) playlistSelected.delete(i);
        else playlistSelected.add(i);
      }
      updatePlaylistSelection();
    });
  }

  const VER_ZH = {
    live: 'Live', instrumental: '伴奏', remix: 'Remix', cover: '翻唱',
    acoustic: '不插电', speed: '变速', demo: 'Demo', remaster: '重制',
  };

  function syncPlaylistMode() {
    const isTxt = playlistSource.value === 'txt';
    playlistText.hidden = !isTxt;
    playlistUrl.hidden = isTxt;
    updateSegmentedIndicator($('playlistSourceTabs'));
  }

  document.querySelectorAll('#playlistSourceTabs .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#playlistSourceTabs .seg-btn').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      playlistSource.value = btn.dataset.source;
      syncPlaylistMode();
      playlistParsed = null;
      playlistHead.hidden = true;
      playlistTracks.innerHTML = '';
      playlistEmpty.hidden = false;
      playlistHint.textContent = '';
    });
  });

  playlistFile.addEventListener('change', async () => {
    const file = playlistFile.files?.[0];
    if (!file) return;
    playlistSource.value = 'txt';
    document.querySelectorAll('#playlistSourceTabs .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.source === 'txt');
    });
    syncPlaylistMode();
    playlistText.value = await file.text();
    playlistHint.textContent = `已导入：${file.name}`;
    playlistHint.className = 'hint ok';
  });

  playlistParse.addEventListener('click', async () => {
    const source = playlistSource.value;
    const value = source === 'txt' ? playlistText.value.trim() : playlistUrl.value.trim();
    if (!value) {
      playlistHint.textContent = source === 'txt' ? '请粘贴或导入 TXT 歌单' : '请输入歌单链接或 ID';
      playlistHint.className = 'hint err';
      return;
    }
    playlistParse.disabled = true;
    playlistParse.textContent = '解析中…';
    playlistHint.textContent = '正在解析歌单…';
    playlistHint.className = 'hint';
    try {
      const resp = await fetch('/api/playlist/parse', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source, value }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      playlistParsed = data;
      const tracks = data.tracks || [];
      playlistSelected.clear();
      for (let i = 0; i < tracks.length; i += 1) playlistSelected.add(i);
      playlistHead.hidden = !tracks.length;
      playlistEmpty.hidden = Boolean(tracks.length);
      playlistName.textContent = data.name || '歌单';
      playlistTracks.innerHTML = tracks.map((t, i) => `
        <li class="track-item" data-index="${i}" data-state="pending">
          <label class="track-check-wrap" title="勾选下载此曲">
            <input type="checkbox" class="track-check" data-index="${i}" checked />
          </label>
          <span class="track-idx">${i + 1}</span>
          <div class="track-main">
            <div class="track-title">${escapeHtml(t.title || '(未知)')}${t.version ? ` (${escapeHtml(VER_ZH[t.version] || t.version)})` : ''}</div>
            <div class="track-artist">${escapeHtml((t.artists || []).join(' / ') || '未知歌手')}</div>
          </div>
          <span class="track-state">${escapeHtml((window.PlaylistState?.STATE_LABELS || {}).pending || '等待')}</span>
        </li>`).join('');
      playlistTracks.querySelectorAll('.track-item').forEach((li) => {
        const idx = Number(li.dataset.index);
        const cb = li.querySelector('.track-check');
        if (cb) {
          cb.addEventListener('change', () => {
            if (playlistRunning) return;
            if (cb.checked) playlistSelected.add(idx); else playlistSelected.delete(idx);
            updatePlaylistSelection();
          });
          cb.addEventListener('click', (e) => e.stopPropagation());
        }
        li.addEventListener('click', (e) => {
          if (playlistRunning || e.target.closest('.track-check-wrap')) return;
          if (playlistSelected.has(idx)) playlistSelected.delete(idx); else playlistSelected.add(idx);
          updatePlaylistSelection();
        });
      });
      updatePlaylistSelection();
      playlistHint.textContent = `解析成功：共 ${tracks.length} 首`;
      playlistHint.className = 'hint ok';
    } catch (err) {
      playlistParsed = null;
      playlistSelected.clear();
      playlistHead.hidden = true;
      playlistTracks.innerHTML = '';
      playlistEmpty.hidden = false;
      playlistHint.textContent = `解析失败：${err.message}`;
      playlistHint.className = 'hint err';
    } finally {
      playlistParse.disabled = false;
      playlistParse.textContent = '解析歌单';
    }
  });

  function setTrackState(idx, state, text) {
    const li = playlistTracks.querySelector(`li[data-index="${idx}"]`);
    if (!li) return;
    li.dataset.state = state;
    li.querySelector('.track-state').textContent = text;
  }

  playlistDownload.addEventListener('click', async () => {
    if (playlistRunning || !playlistParsed) return;
    if (batchDownloading) { showToast('已有下载任务进行中，请等待完成', 'warn'); return; }
    const source = playlistSource.value;
    const value = source === 'txt' ? playlistText.value.trim() : playlistUrl.value.trim();
    if (!value) return;

    const selectedIndices = [...playlistSelected].sort((a, b) => a - b);
    if (!selectedIndices.length) { showToast('请至少勾选一首歌曲', 'warn'); return; }

    playlistRunning = true;
    playlistDownload.disabled = true;
    playlistDownload.textContent = '下载中…';
    updatePlaylistSelection();
    const totalAll = (playlistParsed.tracks || []).length;
    for (let i = 0; i < totalAll; i += 1) {
      if (playlistSelected.has(i)) {
        setTrackState(i, 'pending', (window.PlaylistState?.STATE_LABELS || {}).pending || '等待');
      } else {
        setTrackState(i, 'skipped', '未选');
      }
    }

    resetDownloads();
    const task = {
      id: '__playlist__',
      title: playlistParsed.name || '歌单',
      artist: `${selectedIndices.length} 首`,
      source,
      status: 'running',
      pct: 0,
      stage: '准备中',
      error: '',
      concurrency: { searching: 0, queued: 0, downloading: 0 },
    };
    const tracker = window.PlaylistState?.createPlaylistTracker(selectedIndices.length);
    const fallbackLabels = { searching: '搜索中', matched: '已匹配', queued: '等待下载', downloading: '下载中', processing: '后处理中', retry: '换源中', done: '已完成', failed: '失败', skipped: '已跳过' };
    dlTasks.push(task);
    dlCurrentId = task.id;
    renderDownloads();

    try {
      const resp = await fetch('/api/playlist/download/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source, value, indices: selectedIndices }),
      });
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
      let finished = null;
      await readNdjsonStream(resp, (e) => {
        if (!e || e.type === 'ping') return;
        const applied = tracker ? tracker.apply(e) : { changed: false };
        const origIdx = Number.isInteger(e.index) ? selectedIndices[e.index] : undefined;
        if (applied.changed && origIdx !== undefined) {
          const detail = e.type === 'track_selected'
            ? `${e.ext || ''} ${e.file_size || ''}`.trim()
            : '';
          setTrackState(origIdx, applied.state, applied.label + (detail ? ` · ${detail}` : ''));
        }
        if (e.type === 'log') {
          dlLog(e.text);
          return;
        }
        if (!tracker && ['track_start', 'track_selected', 'track_queued', 'track_downloading',
          'track_processing', 'track_retry'].includes(e.type) && origIdx !== undefined) {
          const st = { track_start: 'searching', track_selected: 'matched', track_queued: 'queued',
            track_downloading: 'downloading', track_processing: 'processing', track_retry: 'retry' }[e.type];
          setTrackState(origIdx, st, fallbackLabels[st] || st);
        }
        switch (e.type) {
          case 'track_start':
          case 'track_selected':
          case 'track_queued':
          case 'track_downloading':
          case 'track_processing':
          case 'track_retry':
            break;
          case 'track_done':
            if (!tracker && origIdx !== undefined) setTrackState(origIdx, 'done', '已完成');
            dlLog(e.text, 'ok');
            break;
          case 'track_skipped':
            if (!tracker && origIdx !== undefined) setTrackState(origIdx, 'skipped', `跳过：${e.error || ''}`);
            dlLog(e.text || `跳过：${e.error || ''}`, 'warn');
            break;
          case 'track_error':
            if (!tracker && origIdx !== undefined) setTrackState(origIdx, 'fail', '失败');
            dlLog(e.text, 'err');
            break;
          case 'fatal':
            throw new Error(e.error);
          case 'finished':
            finished = e;
            break;
        }
        if (tracker) {
          const st = applied.stats || tracker.stats();
          task.pct = st.progress;
          task.concurrency = { searching: st.searching, queued: st.queued, downloading: st.downloading };
          task.stage = `完成 ${st.completed}/${st.total} · 搜索中 ${st.searching} · 等待 ${st.queued} · 下载中 ${st.downloading}`;
          renderDownloads();
        }
      });
      if (finished) {
        const consistent = tracker ? tracker.isConsistentFinished(finished) : true;
        task.status = 'done';
        task.pct = 100;
        task.stage = `完成 ${finished.ok} · 失败 ${finished.failed} · 跳过 ${finished.skipped}`;
        playlistHint.textContent = consistent ? task.stage : `统计不一致：${task.stage}（总 ${finished.total}）`;
        playlistHint.className = 'hint' + ((finished.failed || !consistent) ? ' warn' : ' ok');
        showToast(`歌单处理完成：成功 ${finished.ok} 首`, finished.failed ? 'warn' : 'ok');
      }
    } catch (err) {
      task.status = 'fail';
      task.error = err.message;
      playlistHint.textContent = `批量下载失败：${err.message}`;
      playlistHint.className = 'hint err';
      showToast(err.message, 'err');
    } finally {
      playlistRunning = false;
      updatePlaylistSelection();
      renderDownloads();
    }
  });

  /* ---------- Docked Audio Player ---------- */
  const player = $('player');
  const playerArt = $('playerArt');
  const playerPlay = $('playerPlay');
  const playerTitle = $('playerTitle');
  const playerArtist = $('playerArtist');
  const playerTrack = $('playerTrack');
  const playerFill = $('playerFill');
  const playerTime = $('playerTime');
  const playerVolBtn = $('playerVolBtn');
  const playerVol = $('playerVol');
  const playerClose = $('playerClose');
  const audioEl = $('audioEl');

  let currentSong = null;
  let currentBtn = null;
  let lastNonZeroVolume = 0.7;

  const fmtTime = (s) => {
    if (!Number.isFinite(s) || s < 0) s = 0;
    return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
  };

  function syncPlayingRow() {
    resultsEl.querySelectorAll('.result-row').forEach((row) => {
      const active = Boolean(currentSong && row.dataset.id === currentSong.id);
      row.classList.toggle('is-current', active);
      row.classList.toggle('is-playing', active && !audioEl.paused && !audioEl.ended);
    });
  }

  function setPlayerArt(song) {
    playerArt.innerHTML = '';
    if (song && song.cover_url) {
      const img = document.createElement('img');
      img.src = `/api/cover?id=${encodeURIComponent(song.id)}`;
      img.alt = '';
      img.referrerPolicy = 'no-referrer';
      img.addEventListener('error', () => { playerArt.innerHTML = MUSIC_SVG; });
      playerArt.appendChild(img);
    } else {
      playerArt.innerHTML = MUSIC_SVG;
    }
  }

  function resetPreviewBtn() {
    if (currentBtn) {
      currentBtn.textContent = '试听';
      currentBtn.classList.remove('active');
      currentBtn = null;
    }
    syncPlayingRow();
  }

  function applyVolume() {
    const v = Math.max(0, Math.min(1, Number(settings.volume) || 0));
    settings.volume = v;
    if (v > 0) lastNonZeroVolume = v;
    const silent = settings.muted || v === 0;
    audioEl.volume = v;
    audioEl.muted = Boolean(settings.muted);
    playerVol.value = String(silent ? 0 : Math.round(v * 100));
    playerVolBtn.classList.toggle('muted', silent);
    playerVolBtn.classList.toggle('low', !silent && v <= 0.45);
    playerVolBtn.setAttribute('aria-pressed', String(silent));
  }

  async function preview(song, btn) {
    if (currentSong && currentSong.id === song.id) {
      if (audioEl.paused) await audioEl.play().catch(() => {});
      else audioEl.pause();
      return;
    }
    resetPreviewBtn();
    currentSong = song;
    currentBtn = btn;
    if (btn) { btn.classList.add('active'); btn.textContent = '加载中'; }
    playerTitle.textContent = song.song_name || '(未知)';
    playerArtist.textContent = [song.singers, zh(song.source)].filter(Boolean).join(' · ');
    setPlayerArt(song);
    playerFill.style.width = '0%';
    playerTime.textContent = '0:00 / 0:00';
    clearTimeout(playerHideTimer);
    if (player.hidden) {
      player.hidden = false;
      void player.offsetWidth;
    }
    player.classList.add('open');
    document.body.classList.add('has-player');
    syncPlayingRow();
    audioEl.src = `/api/stream?id=${encodeURIComponent(song.id)}`;
    try {
      await audioEl.play();
    } catch (err) {
      // Ignore AbortError caused by quickly switching to another track
      if (err && err.name === 'AbortError') return;
      if (currentSong && currentSong.id === song.id && btn) {
        btn.textContent = '试听';
        btn.classList.remove('active');
      }
      showToast('该结果暂时无法在线试听', 'warn');
    }
  }

  let playerHideTimer = 0;
  playerPlay.addEventListener('click', () => {
    if (!audioEl.getAttribute('src')) return;
    if (audioEl.paused) audioEl.play().catch(() => {});
    else audioEl.pause();
  });
  playerClose.addEventListener('click', () => {
    audioEl.pause();
    audioEl.removeAttribute('src');
    player.classList.remove('playing', 'open');
    document.body.classList.remove('has-player', 'is-playing');
    clearTimeout(playerHideTimer);
    playerHideTimer = setTimeout(() => {
      if (!player.classList.contains('open')) player.hidden = true;
    }, 340);
    setPlayerArt(null);
    currentSong = null;
    resetPreviewBtn();
  });
  playerVolBtn.addEventListener('click', () => {
    if (settings.muted || settings.volume === 0) {
      settings.muted = false;
      settings.volume = lastNonZeroVolume || 0.7;
    } else {
      settings.muted = true;
    }
    applyVolume();
    saveSettings();
  });
  playerVol.addEventListener('input', () => {
    settings.volume = Number(playerVol.value) / 100;
    if (settings.volume > 0) settings.muted = false;
    applyVolume();
    saveSettings();
  });
  let seeking = false;
  function seekAt(clientX) {
    if (!Number.isFinite(audioEl.duration) || audioEl.duration <= 0) return;
    const rect = playerTrack.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    audioEl.currentTime = ratio * audioEl.duration;
    playerFill.style.width = `${ratio * 100}%`;
    playerTime.textContent = `${fmtTime(audioEl.currentTime)} / ${fmtTime(audioEl.duration)}`;
  }
  playerTrack.addEventListener('pointerdown', (e) => {
    if (!Number.isFinite(audioEl.duration) || audioEl.duration <= 0) return;
    seeking = true;
    seekAt(e.clientX);
    try { playerTrack.setPointerCapture(e.pointerId); } catch {}
  });
  playerTrack.addEventListener('pointermove', (e) => {
    if (seeking) seekAt(e.clientX);
  });
  playerTrack.addEventListener('pointerup', (e) => {
    if (!seeking) return;
    seeking = false;
    try { playerTrack.releasePointerCapture(e.pointerId); } catch {}
  });
  playerTrack.addEventListener('pointercancel', () => { seeking = false; });

  const setPlayingState = (on) => {
    player.classList.toggle('playing', on);
    document.body.classList.toggle('is-playing', on);
  };

  audioEl.addEventListener('error', () => {
    if (!audioEl.getAttribute('src')) return;
    setPlayingState(false);
    if (currentBtn) {
      currentBtn.textContent = '试听';
      currentBtn.classList.remove('active');
    }
    syncPlayingRow();
    showToast('音频加载失败，可能受版权或节点限制（iTunes 试听最快）', 'warn');
  });
  audioEl.addEventListener('waiting', () => {
    if (currentBtn && !audioEl.paused) currentBtn.textContent = '缓冲中';
  });
  audioEl.addEventListener('playing', () => {
    setPlayingState(true);
    if (currentBtn) { currentBtn.textContent = '暂停'; currentBtn.classList.add('active'); }
    syncPlayingRow();
  });
  audioEl.addEventListener('play', () => {
    setPlayingState(true);
    if (currentBtn) { currentBtn.textContent = '暂停'; currentBtn.classList.add('active'); }
    syncPlayingRow();
  });
  audioEl.addEventListener('pause', () => {
    setPlayingState(false);
    if (currentBtn) currentBtn.textContent = '试听';
    syncPlayingRow();
  });
  audioEl.addEventListener('ended', () => {
    setPlayingState(false);
    playerFill.style.width = '0%';
    if (currentBtn) currentBtn.textContent = '试听';
    syncPlayingRow();
  });
  audioEl.addEventListener('timeupdate', () => {
    if (seeking) return;
    const d = audioEl.duration;
    const t = audioEl.currentTime;
    const pct = Number.isFinite(d) && d > 0 ? Math.min(100, (t / d) * 100) : 0;
    playerFill.style.width = `${pct}%`;
    playerTime.textContent = `${fmtTime(t)} / ${fmtTime(d)}`;
  });

  /* ---------- Playlist Realtime Monitor ---------- */
  const navWatchCount = $('navWatchCount');
  const watchLiveTag = $('watchLiveTag');
  const watchCheckAll = $('watchCheckAll');
  const watchUrl = $('watchUrl');
  const watchSyncExisting = $('watchSyncExisting');
  const watchAddBtn = $('watchAddBtn');
  const watchInterval = $('watchInterval');
  const watchUpgrade = $('watchUpgrade');
  const watchHint = $('watchHint');
  const watchList = $('watchList');
  const watchEventsWrap = $('watchEventsWrap');
  const watchEvents = $('watchEvents');
  const watchClearEvents = $('watchClearEvents');

  function fmtWatchAgo(ts) {
    if (!ts) return '未检查';
    const sec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (sec < 10) return '刚刚';
    if (sec < 60) return `${sec}s 前`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m 前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)}h 前`;
    return `${Math.floor(sec / 86400)}d 前`;
  }
  function fmtWatchClock(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function syncNavWatchBadge(activeCount) {
    if (!navWatchCount) return;
    const n = Number(activeCount) || 0;
    navWatchCount.hidden = n <= 0;
    navWatchCount.textContent = String(n);
  }
  function renderWatchState(d) {
    if (!d || !watchList) return;
    const cfg = d.config || {};
    if (cfg.interval_sec && document.activeElement !== watchInterval) {
      const val = String(cfg.interval_sec);
      if ([...watchInterval.options].some((o) => o.value === val)) watchInterval.value = val;
    }
    if (document.activeElement !== watchUpgrade) {
      watchUpgrade.checked = !!cfg.upgrade_quality;
    }
    syncNavWatchBadge(d.active_count);
    const job = d.current_job;
    if (job) {
      watchLiveTag.classList.add('busy');
      watchLiveTag.textContent = job.phase === 'downloading'
        ? `下载中 · ${job.title || job.playlist_name || ''}`
        : `检查中 · ${job.playlist_name || ''}`;
    } else {
      watchLiveTag.classList.remove('busy');
      watchLiveTag.textContent = d.active_count ? `监控中 (${d.active_count})` : '空闲';
    }
    const pls = d.playlists || [];
    if (!pls.length) {
      watchList.innerHTML = '<div class="watch-empty">暂无监控歌单，粘贴链接后点击「添加监控」</div>';
    } else {
      watchList.innerHTML = pls.map((p) => {
        const meta = [`${p.track_count || 0} 首`];
        if (p.downloaded_count) meta.push(`已追新 ${p.downloaded_count}`);
        meta.push(p.last_error || fmtWatchAgo(p.last_checked_at));
        return `
        <div class="watch-item${p.enabled ? '' : ' paused'}" data-id="${escapeHtml(p.id)}">
          <span class="watch-plat">${escapeHtml(p.platform_label || p.platform || '')}</span>
          <div class="watch-main">
            <div class="watch-name" title="${escapeHtml(p.url || '')}">${escapeHtml(p.name || p.playlist_id)}</div>
            <div class="watch-meta${p.last_error ? ' err' : ''}" title="${escapeHtml(p.last_error || '')}">${escapeHtml(meta.join(' · '))}</div>
          </div>
          <div class="watch-acts">
            <button class="btn btn-outline btn-sm w-check" type="button">检查</button>
            <input type="checkbox" class="switch w-toggle"${p.enabled ? ' checked' : ''} aria-label="启用监控" />
            <button class="icon-btn w-del" type="button" aria-label="移除">✕</button>
          </div>
        </div>`;
      }).join('');
      watchList.querySelectorAll('.watch-item').forEach((row) => {
        const id = row.dataset.id;
        row.querySelector('.w-check').addEventListener('click', () => postWatch('/api/playlists/check', { id }, '已触发检查'));
        row.querySelector('.w-toggle').addEventListener('change', (e) => postWatch('/api/playlists/toggle', { id, enabled: e.target.checked }));
        row.querySelector('.w-del').addEventListener('click', () => postWatch('/api/playlists/remove', { id }, '已移除'));
      });
    }
    const evts = d.events || [];
    watchEventsWrap.hidden = !evts.length;
    if (evts.length) {
      const labelMap = { done: '已下载', skipped: '已跳过', fail: '失败' };
      watchEvents.innerHTML = evts.map((e) => {
        const songTxt = [e.title, e.artist].filter(Boolean).join(' - ');
        return `
        <div class="watch-evt">
          <span class="watch-evt-time">${escapeHtml(fmtWatchClock(e.ts))}</span>
          <span class="watch-evt-song" title="${escapeHtml(e.playlist_name + ' · ' + songTxt)}">${escapeHtml(songTxt)}</span>
          ${e.detail ? `<span class="watch-evt-detail" title="${escapeHtml(e.detail)}">${escapeHtml(e.detail)}</span>` : ''}
          <span class="watch-evt-badge ${escapeHtml(e.status)}">${labelMap[e.status] || escapeHtml(e.status)}</span>
        </div>`;
      }).join('');
    }
  }
  async function loadWatchState() {
    try {
      const r = await fetch('/api/playlists');
      if (r.ok) renderWatchState(await r.json());
    } catch {}
  }
  async function postWatch(url, body, okMsg = '') {
    try {
      const r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
      renderWatchState(d);
      if (okMsg) { watchHint.textContent = okMsg; watchHint.className = 'hint watch-hint ok'; }
      return d;
    } catch (err) {
      watchHint.textContent = err.message;
      watchHint.className = 'hint watch-hint err';
      return null;
    }
  }
  if (watchAddBtn) {
    watchAddBtn.addEventListener('click', async () => {
      const url = watchUrl.value.trim();
      if (!url) { watchHint.textContent = '请输入歌单链接'; watchHint.className = 'hint watch-hint err'; return; }
      watchAddBtn.disabled = true;
      watchAddBtn.textContent = '添加中…';
      const d = await postWatch('/api/playlists', {
        url,
        sync_existing: watchSyncExisting.checked,
      }, watchSyncExisting.checked ? '已添加并开始同步存量' : '已添加（仅追新）');
      watchAddBtn.disabled = false;
      watchAddBtn.textContent = '添加监控';
      if (d) { watchUrl.value = ''; watchSyncExisting.checked = false; }
    });
    watchUrl.addEventListener('keydown', (e) => { if (e.key === 'Enter') watchAddBtn.click(); });
    watchCheckAll.addEventListener('click', () => postWatch('/api/playlists/check', {}, '已触发立即检查'));
    watchClearEvents.addEventListener('click', () => postWatch('/api/playlists/clear-events', {}));
    watchInterval.addEventListener('change', () => postWatch('/api/playlists/config', { interval_sec: +watchInterval.value }, '轮询间隔已更新'));
    watchUpgrade.addEventListener('change', () => postWatch('/api/playlists/config', { upgrade_quality: watchUpgrade.checked }, '设置已保存'));
  }

  /* ---------- Health Check ---------- */
  async function checkHealth() {
    if (searching) return;
    try {
      const r = await fetch('/api/health');
      if (!r.ok) throw new Error();
      const d = await r.json();
      if (d.monitor) syncNavWatchBadge(d.monitor.active_count);
      if (d.monitor && d.monitor.current_job && d.monitor.current_job.phase === 'downloading') {
        setStatus(`监控下载：${d.monitor.current_job.title || ''}`, 'ok');
      } else {
        setStatus(
          d.ready ? `服务就绪 · ${ALL_SOURCES.length || d.sources || 0} 个可用来源` : '依赖未就绪',
          d.ready ? 'ok' : 'warn',
        );
      }
    } catch {
      setStatus('后端未连接', 'err');
    }
  }
  statusBar.addEventListener('click', checkHealth);

  /* ---------- Escape Shortcut ---------- */
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!dupMask.hidden) closeDupModal('cancel');
    toggleSource(false);
    toggleHistory(false);
  });

  /* ---------- Init ---------- */
  applyTheme();
  applyBackground(false);
  applyFilters();
  applyOpacity();
  applyVolume();
  syncPlaylistMode();
  loadWatchState();
  setInterval(() => {
    if (VIEWS.playlist && !VIEWS.playlist.hidden) loadWatchState();
  }, 4000);
  loadSources().then(checkHealth);
  setInterval(checkHealth, 30000);

  const hash = location.hash;
  if (hash === '#playlist') switchView('playlist', { silent: true, immediate: true });
  else if (hash === '#downloads') switchView('downloads', { silent: true, immediate: true });
  else if (hash === '#bg' || hash === '#cookie' || hash === '#ai') {
    switchView('settings', { silent: true, immediate: true });
    showSettingsTab(hash.slice(1));
  } else {
    triggerEnterClass(VIEWS.search, 'enter-fade');
  }
  requestAnimationFrame(() => {
    updateNavIndicator(true);
    updateAllSegmentedIndicators(true);
  });
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => {
      updateNavIndicator(true);
      updateAllSegmentedIndicators(true);
    });
  }
})();

import fs from 'node:fs';
import path from 'node:path';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';
import express from 'express';

import * as playlist from './lib/playlist.js';
import * as translator from './lib/translator.js';
import {
  CREDENTIAL_SOURCES,
  QUARK_SOURCES,
  REGISTERED_SOURCES,
  searchBySource,
} from './lib/sources.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const STATIC_DIR = path.join(__dirname, 'public', 'static');
const OUTPUT_DIR = path.resolve(process.env.MUSICDL_OUTPUT || path.join(__dirname, 'downloads'));
const CACHE_DIR = path.resolve(process.env.MUSICDL_CACHE || path.join(__dirname, '.cache'));
const HOST = process.env.MUSICDL_HOST || '0.0.0.0';
const PORT = Number(process.env.PORT || process.env.MUSICDL_PORT || 3000);
const SEARCH_TIMEOUT_MS = Number(process.env.MUSICDL_SEARCH_TIMEOUT || 120) * 1000;
const PLAYLIST_TRACK_TIMEOUT_MS = Number(process.env.MUSICDL_PLAYLIST_TRACK_TIMEOUT || 180) * 1000;

const CREDENTIALS_FILE = path.join(CACHE_DIR, 'credentials.json');
const QUALITY_INDEX_FILE = path.join(CACHE_DIR, 'quality-index.json');
const SEARCH_CACHE_MAX = 600;
const AUDIO_EXTS = new Set([
  '.mp3', '.flac', '.m4a', '.mp4', '.m4b', '.aac', '.wav',
  '.aiff', '.aif', '.ogg', '.opus', '.ape', '.wv', '.dsf',
]);
const EXT_MIME = {
  mp3: 'audio/mpeg',
  flac: 'audio/flac',
  m4a: 'audio/mp4',
  mp4: 'audio/mp4',
  ogg: 'audio/ogg',
  oga: 'audio/ogg',
  opus: 'audio/ogg',
  wav: 'audio/wav',
  aac: 'audio/aac',
  wma: 'audio/x-ms-wma',
  ape: 'audio/x-ape',
};

fs.mkdirSync(OUTPUT_DIR, { recursive: true });
fs.mkdirSync(CACHE_DIR, { recursive: true });

// ---------------------------------------------------------------------------
// In-memory runtime state & caches
// ---------------------------------------------------------------------------
const SEARCH_CACHE = new Map();
let searchSeq = 1;

function cacheSong(source, song) {
  const rid = `${source}::${song.identifier || searchSeq}::${searchSeq++}`;
  SEARCH_CACHE.set(rid, song);
  while (SEARCH_CACHE.size > SEARCH_CACHE_MAX) {
    const oldest = SEARCH_CACHE.keys().next().value;
    if (oldest === undefined) break;
    SEARCH_CACHE.delete(oldest);
  }
  return rid;
}

function isPreviewable(song) {
  const url = song?.download_url;
  const proto = String(song?.protocol || 'HTTP').toUpperCase();
  return Boolean(typeof url === 'string' && /^https?:\/\//i.test(url) && proto !== 'HLS');
}

function serializeSong(song, rid) {
  return {
    id: rid,
    source: song.source,
    song_name: song.song_name,
    singers: song.singers,
    album: song.album,
    ext: song.ext,
    file_size: song.file_size,
    duration: song.duration,
    cover_url: song.cover_url,
    previewable: isPreviewable(song),
    isrc: song.isrc || '',
  };
}

// ---------------------------------------------------------------------------
// Credentials store (file-backed in ephemeral CACHE_DIR)
// ---------------------------------------------------------------------------
function loadCredentials() {
  try {
    const obj = JSON.parse(fs.readFileSync(CREDENTIALS_FILE, 'utf8'));
    if (obj && typeof obj === 'object') {
      const sources = {};
      for (const [k, v] of Object.entries(obj.sources || {})) {
        const s = String(v || '').trim();
        if (s) sources[k] = s;
      }
      const oq = obj.qq_official && typeof obj.qq_official === 'object' ? obj.qq_official : {};
      return {
        quark: String(obj.quark || '').trim(),
        sources,
        qq_official: {
          enabled: Boolean(oq.enabled),
          cookie: String(oq.cookie || '').trim(),
        },
      };
    }
  } catch {
    // ignore missing cache
  }
  return { quark: '', sources: {}, qq_official: { enabled: false, cookie: '' } };
}

function saveCredentials(obj) {
  const sources = {};
  for (const [k, v] of Object.entries(obj?.sources || {})) {
    const s = String(v || '').trim();
    if (s) sources[k] = s;
  }
  const oq = obj?.qq_official && typeof obj.qq_official === 'object' ? obj.qq_official : {};
  const data = {
    quark: String(obj?.quark || '').trim(),
    sources,
    qq_official: {
      enabled: Boolean(oq.enabled),
      cookie: String(oq.cookie || '').trim(),
    },
  };
  fs.mkdirSync(CACHE_DIR, { recursive: true });
  fs.writeFileSync(CREDENTIALS_FILE, JSON.stringify(data, null, 2), 'utf8');
  return data;
}

function discoverUnavailable(creds = loadCredentials()) {
  const unavail = {};
  if (!creds.quark) {
    for (const s of QUARK_SOURCES) {
      unavail[s] = 'quark_parser_config is not configured';
    }
  }
  for (const [s, reason] of Object.entries(CREDENTIAL_SOURCES)) {
    if (!creds.sources[s]) {
      unavail[s] = reason;
    }
  }
  return unavail;
}

function availableSources(creds = loadCredentials()) {
  const unavail = discoverUnavailable(creds);
  return REGISTERED_SOURCES.filter((s) => !(s in unavail));
}

function credentialHint(reason) {
  const r = String(reason || '');
  if (r.includes('quark_parser_config')) return '需要夸克网盘 Cookie';
  if (r.includes('session')) return '会话字段格式不对';
  if (r.includes('cookies are not configured')) return '需要该平台登录 Cookie';
  return '需要额外凭证';
}

function credentialsPayload() {
  const creds = loadCredentials();
  const unavail = discoverUnavailable(creds);
  const quarkSlots = [];
  const slots = [];
  for (const name of REGISTERED_SOURCES) {
    if (!(name in unavail)) continue;
    const item = {
      name,
      reason: unavail[name],
      hint: credentialHint(unavail[name]),
      value: creds.sources[name] || '',
    };
    if (unavail[name].includes('quark_parser_config')) quarkSlots.push(item);
    else slots.push(item);
  }
  return {
    quark: creds.quark,
    quark_slots: quarkSlots,
    slots,
    unavailable_total: Object.keys(unavail).length,
    quark_scope: QUARK_SOURCES.length,
    qq_official: creds.qq_official,
  };
}

// ---------------------------------------------------------------------------
// AI config helper (masked api_key)
// ---------------------------------------------------------------------------
function aiPayload() {
  const cfg = translator.loadConfig(CACHE_DIR);
  const safe = { ...cfg };
  const key = String(safe.api_key || '');
  safe.api_key_set = Boolean(key);
  safe.api_key = key.length > 10 ? `${key.slice(0, 4)}…${key.slice(-4)}` : key ? '已设置' : '';
  return { config: safe, target_langs: translator.TARGET_LANGS };
}

// ---------------------------------------------------------------------------
// Library indexing & duplicate checking
// ---------------------------------------------------------------------------
function normText(s) {
  return String(s || '')
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[(（\[【].*?[)）\]】]/g, ' ')
    .replace(/[\s\u3000]+/g, ' ')
    .replace(/[!-/:-@[-`{-~·・、，。！？；：“”‘’《》〈〉「」]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function normIsrc(v) {
  const s = String(v || '').replace(/[^A-Za-z0-9]/g, '').toUpperCase();
  return /^[A-Z]{2}[A-Z0-9]{3}\d{7}$/.test(s) ? s : '';
}

function safeFilename(s) {
  const cleaned = String(s || '')
    .replace(/[\\/:*?"<>|\r\n\t]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/^\.+|\.+$/g, '');
  return cleaned || 'unknown';
}

function buildLibraryIndex() {
  const items = [];
  if (!fs.existsSync(OUTPUT_DIR)) return items;
  for (const name of fs.readdirSync(OUTPUT_DIR)) {
    const ext = path.extname(name).toLowerCase();
    if (!AUDIO_EXTS.has(ext)) continue;
    const fullPath = path.join(OUTPUT_DIR, name);
    let st;
    try {
      st = fs.statSync(fullPath);
      if (!st.isFile()) continue;
    } catch {
      continue;
    }
    const stem = path.basename(name, ext);
    let title = stem;
    let artist = '';
    const idx = stem.indexOf('_');
    if (idx > 0) {
      title = stem.slice(0, idx).trim();
      artist = stem.slice(idx + 1).trim();
    }
    items.push({
      path: fullPath,
      filename: name,
      stem,
      ext,
      size: st.size,
      mtime: Math.floor(st.mtimeMs / 1000),
      title: title || stem,
      artist,
      album: '',
      isrc: '',
      verdict: null,
    });
  }
  return items;
}

function conflictsFor(song, item) {
  const wantTitle = normText(song.song_name || song.name);
  const wantArtist = normText(song.singers || song.artist);
  const wantAlbum = normText(song.album);
  const conf = [];

  const wantIsrc = normIsrc(song.isrc);
  const itemIsrc = normIsrc(item.isrc);
  if (wantIsrc && itemIsrc && wantIsrc === itemIsrc) {
    conf.push('ISRC');
    const ia = normText(item.artist);
    if (wantArtist && ia && (wantArtist === ia || wantArtist.includes(ia) || ia.includes(wantArtist))) {
      conf.push('艺术家');
    }
    if (wantAlbum && normText(item.album) === wantAlbum) conf.push('专辑');
    return conf;
  }

  const stemN = normText(item.stem);
  const titlePart = stemN.includes('_') ? stemN.split('_')[0].trim() : stemN;
  if (wantTitle && wantTitle.length >= 2) {
    if (titlePart === wantTitle) {
      conf.push('文件名');
    } else if (wantTitle.length >= 4 && titlePart) {
      const [longer, shorter] =
        titlePart.length >= wantTitle.length ? [titlePart, wantTitle] : [wantTitle, titlePart];
      if (longer.includes(shorter) && shorter.length / longer.length >= 0.55) {
        conf.push('文件名');
      }
    }
  }
  if (wantTitle && normText(item.title) === wantTitle && !conf.includes('标签标题')) {
    conf.push('标签标题');
  }
  if (!conf.length) return [];
  const ia = normText(item.artist);
  if (wantArtist && ia && (wantArtist === ia || wantArtist.includes(ia) || ia.includes(wantArtist))) {
    conf.push('艺术家');
  }
  if (wantAlbum && normText(item.album) === wantAlbum) conf.push('专辑');
  return conf;
}

function qualitySummary() {
  const lib = buildLibraryIndex();
  const counts = { true_lossless: 0, lossy_transcoded: 0, lossy: 0, unknown: 0 };
  for (const item of lib) {
    if (['.flac', '.wav', '.ape', '.aiff', '.aif', '.dsf'].includes(item.ext)) {
      counts.unknown += 1;
    } else {
      counts.lossy += 1;
    }
  }
  return { total: lib.length, counts, index: QUALITY_INDEX_FILE };
}

// ---------------------------------------------------------------------------
// NDJSON helper
// ---------------------------------------------------------------------------
function initNdjson(res) {
  res.status(200);
  res.setHeader('Content-Type', 'application/x-ndjson; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Accel-Buffering', 'no');
  res.flushHeaders?.();
  return (obj) => {
    if (res.writableEnded || res.destroyed) return false;
    try {
      res.write(`${JSON.stringify(obj)}\n`);
      return true;
    } catch {
      return false;
    }
  };
}

// ---------------------------------------------------------------------------
// Audio download helper (safe filename, bounded path, streaming progress)
// ---------------------------------------------------------------------------
async function downloadSongToDisk(song, onProgress) {
  if (!isPreviewable(song)) {
    throw new Error('该来源暂不支持在 Node.js 环境直接下载（缺少直链音频地址）');
  }
  const title = safeFilename(song.song_name || 'unknown');
  const artist = safeFilename(song.singers || '');
  const ext = `.${String(song.ext || 'mp3').replace(/^\./, '').toLowerCase()}`;
  const base = artist ? `${title}_${artist}` : title;
  let dest = path.join(OUTPUT_DIR, `${base}${ext}`);
  let n = 1;
  while (fs.existsSync(dest)) {
    dest = path.join(OUTPUT_DIR, `${base} (${n})${ext}`);
    n += 1;
  }
  const resolvedDest = path.resolve(dest);
  if (!resolvedDest.startsWith(OUTPUT_DIR + path.sep)) {
    throw new Error('非法输出路径');
  }

  const headers = { 'User-Agent': 'Mozilla/5.0', ...(song.default_download_headers || {}) };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 120000);
  try {
    const resp = await fetch(song.download_url, { headers, signal: controller.signal });
    if (!resp.ok || !resp.body) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const total = Number(resp.headers.get('content-length') || 0) || playlist.parseSizeBytes(song.file_size);
    const out = fs.createWriteStream(resolvedDest);
    let received = 0;
    const reader = resp.body.getReader();
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      received += value.byteLength;
      out.write(Buffer.from(value));
      if (onProgress) {
        const pct = total > 0 ? 18 + Math.floor(Math.min(received / total, 1) * 60) : 45;
        const text =
          total > 0
            ? `下载中 ${(received / 1048576).toFixed(1)} / ${(total / 1048576).toFixed(1)} MB`
            : `下载中 ${(received / 1048576).toFixed(1)} MB`;
        onProgress(pct, text);
      }
    }
    await new Promise((resolve, reject) => {
      out.end();
      out.on('finish', resolve);
      out.on('error', reject);
    });
    return {
      song_name: song.song_name,
      save_path: resolvedDest,
      quality: {
        verdict: ['.flac', '.wav', '.ape', '.aiff', '.aif', '.dsf'].includes(ext) ? 'unknown' : 'lossy',
        reason: 'Node.js 运行时未启用 FFT 频谱检测',
      },
      lyrics_embedded: false,
      cover_embedded: false,
      tags_written: [],
      source: song.source,
      translated: false,
    };
  } catch (err) {
    try {
      if (fs.existsSync(resolvedDest)) fs.unlinkSync(resolvedDest);
    } catch {
      // ignore cleanup errors
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

// ---------------------------------------------------------------------------
// Express App
// ---------------------------------------------------------------------------
const app = express();
app.use(express.json({ limit: '2mb' }));

// Static assets & SPA entry
app.get('/favicon.ico', (_req, res) => {
  res.sendFile(path.join(STATIC_DIR, 'favicon.ico'));
});

app.use(
  '/static',
  express.static(STATIC_DIR, {
    etag: true,
    setHeaders(res, filePath) {
      if (/\.(html|js|css)$/i.test(filePath)) {
        res.setHeader('Cache-Control', 'no-cache');
      } else {
        res.setHeader('Cache-Control', 'public, max-age=3600');
      }
    },
  }),
);

app.get(['/', '/index.html'], (_req, res) => {
  res.setHeader('Cache-Control', 'no-cache');
  res.sendFile(path.join(STATIC_DIR, 'index.html'));
});

// Health & metadata
app.get('/api/health', (_req, res) => {
  res.json({
    ready: true,
    sources: REGISTERED_SOURCES.length,
    output_dir: OUTPUT_DIR,
    error: null,
    quality: qualitySummary(),
    soulseek: {
      available: false,
      reason: 'Soulseek P2P source is disabled in Node.js web runtime',
    },
  });
});

app.get('/api/quality/status', (_req, res) => {
  res.json(qualitySummary());
});

app.post('/api/quality/scan', (_req, res) => {
  const lib = buildLibraryIndex();
  const summary = { true_lossless: 0, lossy_transcoded: 0, lossy: 0, unknown: 0 };
  const results = lib.map((item) => {
    const verdict = ['.flac', '.wav', '.ape', '.aiff', '.aif', '.dsf'].includes(item.ext)
      ? 'unknown'
      : 'lossy';
    summary[verdict] += 1;
    return {
      path: item.path,
      filename: item.filename,
      verdict,
      reason: 'Node.js 运行时未启用 FFT 频谱检测',
    };
  });
  res.json({ results, summary, index: QUALITY_INDEX_FILE, output_dir: OUTPUT_DIR });
});

app.get('/api/sources', (_req, res) => {
  const creds = loadCredentials();
  const unavail = discoverUnavailable(creds);
  res.json({
    sources: REGISTERED_SOURCES.filter((s) => !(s in unavail)),
    unavailable: unavail,
    soulseek: {
      available: false,
      reason: 'Soulseek P2P source is disabled in Node.js web runtime',
    },
  });
});

// Credentials
app.get('/api/cookies', (_req, res) => {
  res.json(credentialsPayload());
});

app.post('/api/cookies', (req, res) => {
  const body = req.body || {};
  const creds = saveCredentials({
    quark: body.quark || '',
    sources: body.sources || {},
    qq_official: body.qq_official || {},
  });
  const unavail = discoverUnavailable(creds);
  const payload = credentialsPayload();
  payload.available = REGISTERED_SOURCES.filter((s) => !(s in unavail)).length;
  payload.unavailable = Object.keys(unavail).length;
  res.json(payload);
});

// AI translation config & test
app.get('/api/ai', (_req, res) => {
  res.json(aiPayload());
});

app.post('/api/ai', (req, res) => {
  const old = translator.loadConfig(CACHE_DIR);
  const incoming = { ...(req.body || {}) };
  const key = String(incoming.api_key || '').trim();
  if (!key || key.includes('…') || key === '已设置') {
    incoming.api_key = old.api_key || '';
  }
  if (incoming.clear_api_key) {
    incoming.api_key = '';
  }
  translator.saveConfig(CACHE_DIR, incoming);
  res.json(aiPayload());
});

app.post('/api/ai/test', async (req, res) => {
  const old = translator.loadConfig(CACHE_DIR);
  const cfg = { ...old };
  const incoming = req.body || {};
  const key = String(incoming.api_key || '').trim();
  if (key && !key.includes('…') && key !== '已设置') {
    cfg.api_key = key;
  }
  for (const k of ['base_url', 'model', 'target_lang']) {
    if (incoming[k]) cfg[k] = incoming[k];
  }
  const [ok, message] = await translator.testConfig(cfg);
  res.status(ok ? 200 : 400).json({ ok, message });
});

// Safe proxies (strictly restricted to URLs cached from search results)
app.get('/api/stream', async (req, res) => {
  const rid = String(req.query.id || '');
  const song = SEARCH_CACHE.get(rid);
  if (!song) {
    return res.status(404).json({ error: '结果已过期，请重新搜索' });
  }
  if (!isPreviewable(song)) {
    return res.status(400).json({ error: '该结果不支持在线试听（非直接音频地址或为 HLS 流）' });
  }
  const headers = {
    'User-Agent': 'Mozilla/5.0',
    Accept: '*/*',
    ...(song.default_download_headers || {}),
  };
  if (req.headers.range) headers.Range = String(req.headers.range);

  // Reuse resolved 302 target URL briefly to skip repeated discovery redirects on Range probes/seeks
  const now = Date.now();
  const cachedUrl =
    song._resolvedStreamUrl && song._resolvedStreamExp > now
      ? song._resolvedStreamUrl
      : null;
  const targetUrl = cachedUrl || song.download_url;

  const controller = new AbortController();
  const connectTimer = setTimeout(() => controller.abort(), 8000);
  try {
    let upstream = await fetch(targetUrl, {
      headers,
      redirect: 'follow',
      signal: controller.signal,
    });
    // If cached signed redirect URL expired/failed, retry once against the original source URL
    if (cachedUrl && !upstream.ok && upstream.status !== 206 && targetUrl !== song.download_url) {
      song._resolvedStreamUrl = null;
      song._resolvedStreamExp = 0;
      if (upstream.body) await upstream.body.cancel().catch(() => {});
      upstream = await fetch(song.download_url, {
        headers,
        redirect: 'follow',
        signal: controller.signal,
      });
    }
    clearTimeout(connectTimer);
    if (!upstream.ok && upstream.status !== 206) {
      if (upstream.body) await upstream.body.cancel().catch(() => {});
      const status = upstream.status === 403 || upstream.status === 404 ? upstream.status : 502;
      const msg =
        upstream.status === 403
          ? '该音轨受版权或节点限制，暂不允许试听'
          : `音频流请求失败：HTTP ${upstream.status}`;
      return res.status(status).json({ error: msg });
    }
    const rawType = (upstream.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
    // Reject HTML error/redirect pages (e.g. Netease redirecting VIP/geo-blocked songs to /404)
    if (rawType.startsWith('text/html') || /\/404(?:[?#]|$)/.test(upstream.url || '')) {
      if (upstream.body) await upstream.body.cancel().catch(() => {});
      return res.status(404).json({ error: '该歌曲受版权或地区限制，暂无可播放试听流' });
    }
    // Cache successful redirect destination (e.g. Audius creator node) for 60s
    if (upstream.url && upstream.url !== song.download_url && /^https?:\/\//i.test(upstream.url)) {
      song._resolvedStreamUrl = upstream.url;
      song._resolvedStreamExp = now + 60000;
    }
    const ext = String(song.ext || '').replace(/^\./, '').toLowerCase();
    let ctype = rawType;
    if (!ctype || ctype === 'application/octet-stream' || ctype === 'binary/octet-stream') {
      ctype = EXT_MIME[ext] || 'audio/mpeg';
    } else if (ctype === 'audio/x-m4p' || ctype === 'audio/m4a' || ctype === 'audio/x-m4a') {
      // Apple preview CDN sends audio/x-m4p for unencrypted AAC previews, which browsers reject
      ctype = 'audio/mp4';
    }
    res.status(upstream.status);
    res.setHeader('Content-Type', ctype);
    res.setHeader('Accept-Ranges', 'bytes');
    res.setHeader('Cache-Control', 'private, max-age=300');
    for (const h of ['content-length', 'content-range']) {
      const val = upstream.headers.get(h);
      if (val) res.setHeader(h, val);
    }
    if (!upstream.body) return res.end();
    const stream = Readable.fromWeb(upstream.body);
    res.on('close', () => {
      if (!res.writableEnded) stream.destroy();
    });
    stream.on('error', () => {
      if (!res.writableEnded) res.end();
    });
    stream.pipe(res);
  } catch (err) {
    clearTimeout(connectTimer);
    if (!res.headersSent) {
      const msg = err.name === 'AbortError' ? '音频节点响应超时，请试听其他结果' : `音频流代理失败：${err.message || err}`;
      res.status(502).json({ error: msg });
    }
  }
});

app.get('/api/cover', async (req, res) => {
  const rid = String(req.query.id || '');
  const song = SEARCH_CACHE.get(rid);
  if (!song) {
    return res.status(404).json({ error: '结果已过期，请重新搜索' });
  }
  const url = song.cover_url;
  if (typeof url !== 'string' || !/^https?:\/\//i.test(url)) {
    return res.status(404).json({ error: '该结果没有封面' });
  }
  const headers = { 'User-Agent': 'Mozilla/5.0' };
  const ref = song.default_download_headers?.Referer;
  if (ref) headers.Referer = ref;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const upstream = await fetch(url, { headers, signal: controller.signal });
    if (!upstream.ok) {
      return res.status(502).json({ error: `封面获取失败：HTTP ${upstream.status}` });
    }
    const buf = Buffer.from(await upstream.arrayBuffer());
    if (!buf.length || buf.length > 4 * 1024 * 1024) {
      return res.status(502).json({ error: '封面内容无效' });
    }
    let ctype = (upstream.headers.get('content-type') || 'image/jpeg').split(';')[0].trim().toLowerCase();
    if (ctype === 'image/jpg') ctype = 'image/jpeg';
    if (!ctype.startsWith('image/')) {
      return res.status(502).json({ error: '封面内容非图片' });
    }
    res.setHeader('Content-Type', ctype);
    res.setHeader('Content-Length', String(buf.length));
    res.setHeader('Cache-Control', 'public, max-age=86400');
    res.send(buf);
  } catch (err) {
    res.status(502).json({ error: `封面获取失败：${err.name || err}` });
  } finally {
    clearTimeout(timer);
  }
});

// Search (JSON)
app.post('/api/search', async (req, res) => {
  const keyword = String(req.body?.keyword || '').trim();
  const sources = Array.isArray(req.body?.sources) ? req.body.sources : [];
  if (!keyword || !sources.length) {
    return res.status(400).json({ error: 'keyword 与 sources 均为必填' });
  }
  const creds = loadCredentials();
  const avail = availableSources(creds);
  const valid = sources.filter((s) => avail.includes(s));
  if (!valid.length) {
    return res.status(400).json({ error: '无有效来源', detail: `valid sources are ${avail.join(', ')}` });
  }

  const results = [];
  const errors = {};
  await Promise.all(
    valid.map(async (src) => {
      try {
        const songs = await searchBySource(src, keyword, creds);
        for (const song of songs) {
          results.push(serializeSong(song, cacheSong(src, song)));
        }
      } catch (err) {
        errors[src] = `${err.name || 'Error'}: ${err.message || err}`;
      }
    }),
  );

  if (!results.length && Object.keys(errors).length) {
    return res.status(500).json({ error: '搜索异常', detail: errors });
  }
  res.json({ results, errors: Object.keys(errors).length ? errors : null });
});

// Search (NDJSON stream)
app.post('/api/search/stream', async (req, res) => {
  const emit = initNdjson(res);
  const keyword = String(req.body?.keyword || '').trim();
  const sources = Array.isArray(req.body?.sources) ? req.body.sources : [];
  const creds = loadCredentials();
  const avail = availableSources(creds);
  const valid = sources.filter((s) => avail.includes(s));
  if (!keyword || !valid.length) {
    emit({ type: 'fatal', error: 'keyword 与 sources 均为必填（且需至少一个可用来源）' });
    return res.end();
  }

  emit({ type: 'phase', text: `关键字「${keyword}」· ${valid.length} 个来源 · 输出 ${OUTPUT_DIR}` });
  const t0 = Date.now();
  const allResults = [];
  const failed = {};
  let okSources = 0;

  for (const s of valid) {
    emit({ type: 'start', source: s, text: `→ ${s}` });
  }

  await Promise.all(
    valid.map(async (src) => {
      const st = Date.now();
      let timeoutHandle;
      try {
        const timeoutPromise = new Promise((_, reject) => {
          timeoutHandle = setTimeout(
            () => reject(new Error(`超时（${Math.round(SEARCH_TIMEOUT_MS / 1000)} 秒未返回）`)),
            SEARCH_TIMEOUT_MS,
          );
        });
        const songs = await Promise.race([
          searchBySource(src, keyword, creds, { qqOfficial: creds.qq_official.enabled }),
          timeoutPromise,
        ]);
        clearTimeout(timeoutHandle);
        const partial = songs.map((song) => serializeSong(song, cacheSong(src, song)));
        allResults.push(...partial);
        okSources += 1;
        emit({
          type: 'done_source',
          source: src,
          count: partial.length,
          elapsed: Math.round((Date.now() - st) / 10) / 100,
          results: partial,
        });
      } catch (err) {
        clearTimeout(timeoutHandle);
        const msg = err.message || String(err);
        failed[src] = msg;
        emit({
          type: 'error_source',
          source: src,
          error: msg,
          elapsed: Math.round((Date.now() - st) / 10) / 100,
        });
      }
    }),
  );

  emit({
    type: 'finished',
    total: allResults.length,
    ok_sources: okSources,
    failed_sources: failed,
    elapsed: Math.round((Date.now() - t0) / 10) / 100,
    results: allResults,
  });
  res.end();
});

// Duplicate checking
app.post('/api/check-duplicates', (req, res) => {
  let ids = req.body?.ids;
  if (!ids && req.body?.id) ids = [req.body.id];
  ids = Array.isArray(ids) ? ids.map((i) => String(i)) : [];
  if (!ids.length) return res.status(400).json({ error: 'ids 必填' });

  const lib = buildLibraryIndex();
  const items = [];
  const missing = [];
  for (const rid of ids) {
    const song = SEARCH_CACHE.get(rid);
    if (!song) {
      missing.push(rid);
      continue;
    }
    const hits = [];
    for (const entry of lib) {
      const conf = conflictsFor(song, entry);
      if (conf.length) {
        hits.push({
          filename: entry.filename,
          path: entry.path,
          size: entry.size,
          title: entry.title,
          artist: entry.artist,
          album: entry.album,
          isrc: entry.isrc,
          verdict: entry.verdict,
          conflicts: conf,
        });
      }
    }
    items.push({
      id: rid,
      duplicate: hits.length > 0,
      hits: hits.slice(0, 5),
      hit_count: hits.length,
    });
  }
  const payload = {
    items,
    library_count: lib.length,
    output_dir: OUTPUT_DIR,
    missing,
  };
  if (missing.length) payload.warning = '部分结果已过期，请重新搜索后再下载';
  res.json(payload);
});

// Download (JSON)
app.post('/api/download', async (req, res) => {
  const songId = req.body?.id || req.body?.song?.id;
  const song = SEARCH_CACHE.get(songId);
  if (!song) return res.status(404).json({ error: '结果已过期，请重新搜索后再下载' });
  try {
    const savedItem = await downloadSongToDisk(song);
    res.json({ saved: [savedItem], count: 1 });
  } catch (err) {
    res.status(500).json({ error: `下载异常：${err.message || err}` });
  }
});

// Download (NDJSON stream)
app.post('/api/download/stream', async (req, res) => {
  const emit = initNdjson(res);
  const songId = req.body?.id || req.body?.song?.id;
  const song = SEARCH_CACHE.get(songId);
  if (!song) {
    emit({ type: 'fatal', error: '结果已过期，请重新搜索后再下载' });
    return res.end();
  }
  const title = song.song_name || 'unknown';
  const artist = song.singers || '';
  emit({ type: 'phase', text: [title, artist].filter(Boolean).join(' — ') });
  emit({ type: 'progress', pct: 5, text: '准备' });

  try {
    emit({ type: 'progress', pct: 18, text: `开始下载（${song.file_size || '大小未知'}）` });
    const savedItem = await downloadSongToDisk(song, (pct, text) => {
      emit({ type: 'progress', pct, text });
    });
    emit({ type: 'progress', pct: 92, text: '收尾处理…' });
    emit({ type: 'log', text: `→ ${savedItem.save_path}` });
    emit({ type: 'progress', pct: 100, text: '完成' });
    emit({ type: 'finished', saved: [savedItem], count: 1 });
  } catch (err) {
    emit({ type: 'fatal', error: `下载失败：${err.message || err}` });
  } finally {
    res.end();
  }
});

// Playlist parse
app.post('/api/playlist/parse', async (req, res) => {
  const source = String(req.body?.source || '').trim().toLowerCase();
  const value = String(
    req.body?.value ?? (source === 'txt' ? req.body?.text : req.body?.url) ?? '',
  ).trim();
  if (!source || !value) {
    return res.status(400).json({ error: 'source 与 value 均为必填' });
  }
  try {
    const parsed = await playlist.parsePlaylist(source, value);
    res.json(parsed);
  } catch (err) {
    res.status(400).json({ error: `歌单解析失败：${err.name || 'Error'}: ${err.message || err}` });
  }
});

// Playlist batch download (NDJSON stream)
app.post('/api/playlist/download/stream', async (req, res) => {
  const emit = initNdjson(res);
  const source = String(req.body?.source || '').trim().toLowerCase();
  const value = String(
    req.body?.value ?? (source === 'txt' ? req.body?.text : req.body?.url) ?? '',
  ).trim();
  if (!source || !value) {
    emit({ type: 'fatal', error: 'source 与 value 均为必填' });
    return res.end();
  }

  let parsed;
  try {
    parsed = await playlist.parsePlaylist(source, value);
  } catch (err) {
    emit({ type: 'fatal', error: `歌单解析失败：${err.message || err}` });
    return res.end();
  }

  const tracks = parsed.tracks || [];
  if (!tracks.length) {
    emit({ type: 'fatal', error: '歌单里没有歌曲' });
    return res.end();
  }
  emit({ type: 'playlist', name: parsed.name, source, total: tracks.length, tracks });

  const creds = loadCredentials();
  const avail = availableSources(creds);
  const pref = {
    qq: ['QQMusicClient'],
    netease: ['NeteaseMusicClient'],
    kugou: ['KugouMusicClient'],
  };
  const fallback = ['NeteaseMusicClient', 'ITunesMusicClient', 'DeezerMusicClient', 'AudiusMusicClient'];
  const sources = [...new Set([...(pref[source] || []), ...fallback])].filter((s) => avail.includes(s));
  if (!sources.length) {
    emit({ type: 'fatal', error: '没有可用的音乐来源' });
    return res.end();
  }

  const official = Boolean((source === 'qq' || req.body?.qq_official) && creds.qq_official.enabled && creds.qq_official.cookie);
  emit({
    type: 'log',
    text: `歌单「${parsed.name}」共 ${tracks.length} 首；来源 ${sources.join(', ')}；QQ 官方解析：${official ? '开' : '关'}`,
  });

  let ok = 0;
  let failed = 0;
  let skipped = 0;
  const t0 = Date.now();

  for (let idx = 0; idx < tracks.length; idx += 1) {
    const t = tracks[idx];
    const label = t.raw_title || t.title || `第 ${idx + 1} 首`;
    emit({ type: 'track_start', index: idx, total: tracks.length, track: t, text: label });
    if (!String(t.title || '').trim()) {
      emit({ type: 'track_skipped', index: idx, total: tracks.length, error: '歌名为空，跳过' });
      skipped += 1;
      continue;
    }

    const keyword = `${t.title || ''} ${(t.artists || [])[0] || ''}`.trim();
    const candidates = [];
    const errors = [];
    const deadline = Date.now() + PLAYLIST_TRACK_TIMEOUT_MS;

    await Promise.all(
      sources.map(async (src) => {
        if (Date.now() > deadline) return;
        try {
          const songs = await searchBySource(src, keyword, creds, { qqOfficial: official, limit: 15 });
          for (const song of songs) {
            if (!isPreviewable(song)) continue;
            candidates.push({
              song,
              song_name: song.song_name,
              singers: song.singers,
              album: song.album,
              ext: song.ext,
              file_size: song.file_size,
              source: song.source,
            });
          }
        } catch (err) {
          errors.push(`${src}: ${err.message || err}`);
        }
      }),
    );

    const [best, ranked] = playlist.pickBest(candidates, t);
    if (!best) {
      emit({
        type: 'track_skipped',
        index: idx,
        total: tracks.length,
        error: errors.join('；') || '未匹配到可用直链资源',
      });
      skipped += 1;
      continue;
    }

    const chosenSong = best.song;
    emit({
      type: 'track_selected',
      index: idx,
      total: tracks.length,
      source: chosenSong.source,
      song_name: chosenSong.song_name,
      singers: chosenSong.singers,
      ext: chosenSong.ext,
      file_size: chosenSong.file_size,
      text: `命中：${chosenSong.song_name} — ${chosenSong.singers} [${chosenSong.source} ${chosenSong.ext} ${chosenSong.file_size}]`,
    });

    let saved = null;
    let lastErr = '';
    for (const cand of ranked.slice(0, 3)) {
      try {
        saved = [await downloadSongToDisk(cand.song)];
        break;
      } catch (err) {
        lastErr = err.message || String(err);
      }
    }

    if (saved) {
      ok += 1;
      emit({ type: 'track_done', index: idx, total: tracks.length, saved, text: `完成：${label}` });
    } else {
      failed += 1;
      emit({
        type: 'track_error',
        index: idx,
        total: tracks.length,
        error: lastErr || '下载失败',
        text: `失败：${label} — ${lastErr || '下载失败'}，已跳过`,
      });
    }
  }

  emit({
    type: 'finished',
    ok,
    failed,
    skipped,
    total: tracks.length,
    elapsed: Math.round((Date.now() - t0) / 10) / 100,
    qq_official: official,
  });
  res.end();
});

app.use((err, _req, res, _next) => {
  console.error('[MusicDL Web] unhandled error:', err);
  if (!res.headersSent) {
    res.status(500).json({ error: '服务器内部错误' });
  }
});

app.listen(PORT, HOST, () => {
  console.log(`[MusicDL Web] listening on http://${HOST}:${PORT}`);
  console.log(`[MusicDL Web] sources: ${REGISTERED_SOURCES.length}  output: ${OUTPUT_DIR}`);
});

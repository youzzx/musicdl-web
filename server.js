import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { Readable, Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import express from 'express';

import * as playlist from './lib/playlist.js';
import * as translator from './lib/translator.js';
import { REGISTERED_SOURCES, searchBySource } from './lib/sources.js';
import { getRemoteBase, isRemoteEnabled, proxyBinary, proxyNdjson, remoteRequest, setRemoteBase } from './lib/remote.js';
import { startLocalBackend } from './lib/backend.js';
import { runPlaylistPipeline, readPlaylistConcurrency } from './lib/playlist-pipeline.js';
import { chooseUniqueDest } from './lib/output-path.js';

const SAFE_REDIRECTS = 5;
const ACTIVE_DOWNLOADS = new Set();
let REMOTE_SOURCES = [];

function isRemoteSong(song) {
  return Boolean(song && song._remote);
}

function cacheRemoteResults(results) {
  if (!Array.isArray(results)) return [];
  const out = [];
  for (const item of results) {
    if (!item || !item.id) continue;
    SEARCH_CACHE.set(item.id, {
      source: item.source,
      song_name: item.song_name,
      singers: item.singers,
      album: item.album,
      ext: item.ext,
      file_size: item.file_size,
      duration: item.duration,
      cover_url: item.cover_url,
      isrc: item.isrc,
      _remote: true,
      _remoteId: item.id,
      protocol: 'HTTP',
      download_url: `${getRemoteBase()}/api/stream?id=${encodeURIComponent(item.id)}`,
    });
    out.push(item);
  }
  return out;
}

async function loadRemoteSources() {
  if (!isRemoteEnabled()) return REGISTERED_SOURCES;
  if (REMOTE_SOURCES.length) return REMOTE_SOURCES;
  try {
    const r = await remoteRequest('/api/sources');
    if (r.ok && Array.isArray(r.data?.sources)) {
      REMOTE_SOURCES = r.data.sources.filter((s) => typeof s === 'string');
    }
  } catch {
    REMOTE_SOURCES = [];
  }
  return REMOTE_SOURCES.length ? REMOTE_SOURCES : REGISTERED_SOURCES;
}

function writeFileAtomic(filePath, data, options = {}) {
  const tmp = `${filePath}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`;
  try {
    fs.writeFileSync(tmp, data, { encoding: 'utf8', ...options });
    fs.renameSync(tmp, filePath);
  } catch (err) {
    try { fs.unlinkSync(tmp); } catch {}
    throw err;
  }
}

// Fetch an upstream URL after validating every hop against loopback/private networks.
export async function fetchUpstreamSafe(rawUrl, options = {}) {
  let url = String(rawUrl || '');
  let target;
  try {
    target = await translator.validateEndpointUrl(url);
  } catch (err) {
    throw new Error(`上游地址不安全：${err.message || err}`);
  }
  for (let hop = 0; hop <= SAFE_REDIRECTS; hop += 1) {
    const resp = await fetch(target, { ...options, redirect: 'manual' });
    if (resp.status < 300 || resp.status >= 400 || !resp.headers.get('location')) return resp;
    if (hop === SAFE_REDIRECTS) {
      if (resp.body) await resp.body.cancel().catch(() => {});
      throw new Error('上游重定向次数过多');
    }
    const next = new URL(resp.headers.get('location'), target).toString();
    if (resp.body) await resp.body.cancel().catch(() => {});
    url = next;
    target = await translator.validateEndpointUrl(url);
  }
  throw new Error('上游重定向次数过多');
}

function downloadKey(song) {
  return `${String(song.song_name || '').toLowerCase()}\u0000${String(song.singers || '').toLowerCase()}\u0000${String(song.ext || '').toLowerCase()}`;
}

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const STATIC_DIR = path.join(__dirname, 'public', 'static');
const OUTPUT_DIR = path.resolve(process.env.MUSICDL_OUTPUT || path.join(__dirname, 'downloads'));
const CACHE_DIR = path.resolve(process.env.MUSICDL_CACHE || path.join(__dirname, '.cache'));
const HOST = process.env.MUSICDL_HOST || '127.0.0.1';
const PORT = Number(process.env.PORT || process.env.MUSICDL_PORT || 3000);
const SEARCH_TIMEOUT_MS = Number(process.env.MUSICDL_SEARCH_TIMEOUT || 180) * 1000;
const PLAYLIST_TRACK_TIMEOUT_MS = Number(process.env.MUSICDL_PLAYLIST_TRACK_TIMEOUT || 180) * 1000;
const PLAYLIST_DOWNLOAD_TIMEOUT_MS = Math.max(PLAYLIST_TRACK_TIMEOUT_MS, 600000);
const MAX_COVER_BYTES = 4 * 1024 * 1024;

const CREDENTIALS_FILE = path.join(CACHE_DIR, 'credentials.json');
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
const OFFICIAL_KEYS = ['qq_official', 'netease_official', 'kugou_official'];
const blankOfficial = () => Object.fromEntries(
  OFFICIAL_KEYS.map((k) => [k, { enabled: false, cookie: '' }]),
);

function loadCredentials() {
  try {
    const obj = JSON.parse(fs.readFileSync(CREDENTIALS_FILE, 'utf8'));
    if (obj && typeof obj === 'object') {
      const sources = {};
      for (const [k, v] of Object.entries(obj.sources || {})) {
        const s = String(v || '').trim();
        if (s) sources[k] = s;
      }
      const out = { quark: String(obj.quark || '').trim(), sources };
      for (const key of OFFICIAL_KEYS) {
        const oq = obj[key] && typeof obj[key] === 'object' ? obj[key] : {};
        out[key] = { enabled: Boolean(oq.enabled), cookie: String(oq.cookie || '').trim() };
      }
      return out;
    }
  } catch {
    // ignore missing cache
  }
  return { quark: '', sources: {}, ...blankOfficial() };
}

function maskSecret(value) {
  const s = String(value || '');
  if (!s) return '';
  return s.length > 8 ? `${s.slice(0, 4)}…${s.slice(-4)}` : '已设置';
}

function saveCredentials(obj, old = loadCredentials()) {
  if (obj?.clear) {
    const empty = { quark: '', sources: {}, ...blankOfficial() };
    fs.mkdirSync(CACHE_DIR, { recursive: true });
    writeFileAtomic(CREDENTIALS_FILE, JSON.stringify(empty, null, 2), { mode: 0o600 });
    return empty;
  }
  const sources = { ...old.sources };
  for (const [k, v] of Object.entries(obj?.sources || {})) {
    const s = String(v || '').trim();
    if (s) sources[k] = s;
    else delete sources[k];
  }
  const has = (key) => Object.prototype.hasOwnProperty.call(obj || {}, key);
  const data = {
    quark: has('quark') ? String(obj.quark || '').trim() : old.quark,
    sources,
  };
  for (const key of OFFICIAL_KEYS) {
    const inc = obj?.[key] && typeof obj[key] === 'object' ? obj[key] : {};
    data[key] = {
      enabled: 'enabled' in inc ? Boolean(inc.enabled) : old[key].enabled,
      cookie: 'cookie' in inc ? String(inc.cookie || '').trim() : old[key].cookie,
    };
  }
  fs.mkdirSync(CACHE_DIR, { recursive: true });
  writeFileAtomic(CREDENTIALS_FILE, JSON.stringify(data, null, 2), { mode: 0o600 });
  return data;
}

function availableSources() {
  return REGISTERED_SOURCES;
}

function credentialsPayload() {
  const creds = loadCredentials();
  const payload = {
    quark: maskSecret(creds.quark),
    quark_set: Boolean(creds.quark),
    quark_slots: [],
    slots: [],
    unavailable_total: 0,
    quark_scope: 0,
  };
  for (const key of OFFICIAL_KEYS) {
    payload[key] = {
      enabled: creds[key].enabled,
      cookie: maskSecret(creds[key].cookie),
      cookie_set: Boolean(creds[key].cookie),
    };
  }
  return payload;
}

// ---------------------------------------------------------------------------
// AI config helper (masked api_key)
// ---------------------------------------------------------------------------
function aiPayload() {
  const cfg = translator.loadConfig(CACHE_DIR);
  const safe = { ...cfg };
  const key = String(safe.api_key || '');
  safe.api_key_set = Boolean(key);
  safe.api_key = maskSecret(key);
  return { config: safe, target_langs: translator.TARGET_LANGS };
}

// ---------------------------------------------------------------------------
// Library indexing & duplicate checking
// ---------------------------------------------------------------------------
export function normText(s) {
  return String(s || '')
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[(（\[【].*?[)）\]】]/g, ' ')
    .replace(/[\s\u3000]+/g, ' ')
    .replace(/[!-,.-@[-^`{-~-·・、，。！？；：“”‘’《》〈〉「」]/g, ' ')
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

export function conflictsFor(song, item) {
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

async function readBodyLimited(body, limit) {
  const reader = body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel();
      throw new Error('响应内容过大');
    }
    chunks.push(Buffer.from(value));
  }
  return Buffer.concat(chunks);
}

// ---------------------------------------------------------------------------
// Audio download helper (safe filename, bounded path, streaming progress)
// ---------------------------------------------------------------------------
async function downloadSongToDisk(song, onProgress, externalSignal, options = {}) {
  if (!isPreviewable(song)) {
    throw new Error('该来源暂不支持在 Node.js 环境直接下载（缺少直链音频地址）');
  }
  const key = options.allowSameSong ? null : downloadKey(song);
  if (key && ACTIVE_DOWNLOADS.has(key)) {
    const err = new Error('同一首歌正在下载中，请稍候');
    err.status = 409;
    throw err;
  }
  if (key) ACTIVE_DOWNLOADS.add(key);
  const title = safeFilename(song.song_name || 'unknown');
  const artist = safeFilename(song.singers || '');
  const rawExt = String(song.ext || 'mp3').replace(/^\./, '').toLowerCase().replace(/[^a-z0-9]/g, '');
  const ext = `.${rawExt || 'mp3'}`;
  const base = artist ? `${title}_${artist}` : title;
  const tempDir = options.tempDir ? path.resolve(options.tempDir) : OUTPUT_DIR;
  if (!tempDir.startsWith(OUTPUT_DIR + path.sep) && tempDir !== OUTPUT_DIR) {
    if (key) ACTIVE_DOWNLOADS.delete(key);
    throw new Error('非法任务临时目录');
  }
  fs.mkdirSync(tempDir, { recursive: true });
  const tmpDest = path.join(tempDir, `${base}.${process.pid}.${crypto.randomBytes(6).toString('hex')}.part`);

  const headers = { 'User-Agent': 'Mozilla/5.0', ...(song.default_download_headers || {}) };
  const controller = new AbortController();
  const timeoutTimer = setTimeout(() => controller.abort(), 120000);
  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else externalSignal.addEventListener('abort', onExternalAbort, { once: true });
  }
  try {
    const resp = isRemoteSong(song)
      ? await fetch(song.download_url, { headers, signal: controller.signal })
      : await fetchUpstreamSafe(song.download_url, { headers, signal: controller.signal });
    if (!resp.ok || !resp.body) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const ctype = (resp.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
    if (/^(text\/|application\/(?:json|xml|xhtml\+xml))/i.test(ctype)) {
      await resp.body.cancel().catch(() => {});
      throw new Error('上游返回非音频内容');
    }
    const total = Number(resp.headers.get('content-length') || 0) || playlist.parseSizeBytes(song.file_size);
    let received = 0;
    const progress = new Transform({
      transform(chunk, _enc, done) {
        received += chunk.length;
        if (onProgress) {
          const pct = total > 0 ? 18 + Math.floor(Math.min(received / total, 1) * 60) : 45;
          const text =
            total > 0
              ? `下载中 ${(received / 1048576).toFixed(1)} / ${(total / 1048576).toFixed(1)} MB`
              : `下载中 ${(received / 1048576).toFixed(1)} MB`;
          onProgress(pct, text);
        }
        done(null, chunk);
      },
    });
    await pipeline(Readable.fromWeb(resp.body), progress, fs.createWriteStream(tmpDest));
    // 选名与 rename 在同一个同步块完成，避免并发任务选中同一个最终文件名。
    const resolvedDest = chooseUniqueDest(OUTPUT_DIR, base, ext);
    fs.renameSync(tmpDest, resolvedDest);
    return {
      song_name: song.song_name,
      save_path: resolvedDest,
      source: song.source,
    };
  } catch (err) {
    try {
      if (fs.existsSync(tmpDest)) fs.unlinkSync(tmpDest);
    } catch {
      // ignore cleanup errors
    }
    throw err;
  } finally {
    clearTimeout(timeoutTimer);
    if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort);
    if (key) ACTIVE_DOWNLOADS.delete(key);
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
app.get('/api/health', async (_req, res) => {
  if (!isRemoteEnabled()) {
    return res.json({
      version: '2.5',
      ready: true,
      sources: REGISTERED_SOURCES.length,
      output_dir: OUTPUT_DIR,
      error: null,
      search_engine: 'local',
      soulseek: {
        available: false,
        reason: 'Soulseek P2P source is disabled in Node.js web runtime',
      },
    });
  }
  let remoteHealth = null;
  try {
    const r = await remoteRequest('/api/health');
    if (r.ok) remoteHealth = r.data;
  } catch {}
  res.json({
    version: '2.5',
    ready: Boolean(remoteHealth?.ready),
    sources: REMOTE_SOURCES.length || remoteHealth?.sources || 0,
    output_dir: OUTPUT_DIR,
    error: remoteHealth ? null : `本地搜索后端不可用：${getRemoteBase()}`,
    search_engine: 'remote',
    remote: remoteHealth,
    monitor: remoteHealth?.monitor || null,
    soulseek: {
      available: false,
      reason: 'Soulseek P2P source is disabled in Node.js web runtime',
    },
  });
});

app.get('/api/sources', async (_req, res) => {
  if (!isRemoteEnabled()) {
    return res.json({
      sources: REGISTERED_SOURCES,
      unavailable: {},
      soulseek: {
        available: false,
        reason: 'Soulseek P2P source is disabled in Node.js web runtime',
      },
    });
  }
  const sources = await loadRemoteSources();
  res.json({
    sources,
    unavailable: {},
    remote: getRemoteBase(),
    soulseek: {
      available: false,
      reason: 'Soulseek P2P source is disabled in Node.js web runtime',
    },
  });
});

// Credentials
app.get('/api/cookies', async (_req, res) => {
  if (isRemoteEnabled()) {
    try {
      const r = await remoteRequest('/api/cookies');
      if (r.ok) return res.json(r.data);
    } catch {}
  }
  res.json(credentialsPayload());
});

app.post('/api/cookies', async (req, res) => {
  if (isRemoteEnabled()) {
    try {
      const r = await remoteRequest('/api/cookies', { method: 'POST', body: req.body || {} });
      if (!r.ok) {
        return res.status(r.status || 400).json(r.data || { error: '凭证校验未通过' });
      }
      REMOTE_SOURCES = [];
      saveCredentials(req.body || {});
      return res.json(r.data);
    } catch (err) {
      return res.status(502).json({ error: `后端凭证校验失败：${err.message || err}` });
    }
  }
  const body = req.body || {};
  if (!body.clear && !Object.keys(body).length) {
    return res.status(400).json({ error: '未检测到任何有效凭证修改，无法保存', field_errors: { _form: '请先填写或修改需要保存的凭证' } });
  }
  saveCredentials(body);
  const payload = credentialsPayload();
  payload.available = REGISTERED_SOURCES.length;
  payload.unavailable = 0;
  res.json(payload);
});

// AI translation config & test
app.get('/api/ai', async (_req, res) => {
  if (isRemoteEnabled()) {
    try {
      const r = await remoteRequest('/api/ai');
      if (r.ok) return res.json(r.data);
    } catch {}
  }
  res.json(aiPayload());
});

app.post('/api/ai', async (req, res) => {
  if (isRemoteEnabled()) {
    try {
      const r = await remoteRequest('/api/ai', { method: 'POST', body: req.body || {} });
      if (!r.ok) {
        return res.status(r.status || 400).json(r.data || { error: 'AI 配置校验未通过' });
      }
      return res.json(r.data);
    } catch (err) {
      return res.status(502).json({ error: `后端 AI 配置校验失败：${err.message || err}` });
    }
  }
  const old = translator.loadConfig(CACHE_DIR);
  const incoming = { ...(req.body || {}) };
  const key = String(incoming.api_key || '').trim();
  if (!key || key.includes('…') || key === '已设置') {
    incoming.api_key = old.api_key || '';
  }
  if (incoming.clear_api_key) {
    incoming.api_key = '';
  }
  const candidate = {
    ...old,
    ...incoming,
    enabled: 'enabled' in incoming ? Boolean(incoming.enabled) : Boolean(old.enabled),
    base_url: String(incoming.base_url ?? old.base_url ?? '').trim(),
    model: String(incoming.model ?? old.model ?? '').trim(),
    target_lang: String(incoming.target_lang ?? old.target_lang ?? '中文').trim(),
  };
  const isDisableOnly = Boolean(old.enabled) && !candidate.enabled && !incoming.clear_api_key;
  if (!isDisableOnly && !incoming.clear_api_key) {
    const fieldErrors = {};
    if (!candidate.base_url) fieldErrors.base_url = '请填写 API 地址';
    if (!candidate.model) fieldErrors.model = '请填写模型名称';
    if (!candidate.api_key) fieldErrors.api_key = '请填写有效的 API Key';
    if (Object.keys(fieldErrors).length) {
      return res.status(400).json({ error: Object.values(fieldErrors)[0], field_errors: fieldErrors });
    }
    const [ok, message] = await translator.testConfig(candidate);
    if (!ok) {
      return res.status(400).json({ error: `AI 连接测试未通过，未保存：${message}`, test_failed: true });
    }
  }
  translator.saveConfig(CACHE_DIR, candidate);
  res.json({ ...aiPayload(), tested: !isDisableOnly && !incoming.clear_api_key });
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
  if (isRemoteSong(song)) {
    const headers = {};
    if (req.headers.range) headers.Range = String(req.headers.range);
    return proxyBinary(req, res, `/api/stream?id=${encodeURIComponent(rid)}`, { headers });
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
  const onClose = () => {
    if (res.writableFinished) return;
    clearTimeout(connectTimer);
    controller.abort();
  };
  res.on('close', onClose);
  try {
    let upstream = await fetchUpstreamSafe(targetUrl, {
      headers,
      signal: controller.signal,
    });
    // If cached signed redirect URL expired/failed, retry once against the original source URL
    if (cachedUrl && !upstream.ok && upstream.status !== 206 && targetUrl !== song.download_url) {
      song._resolvedStreamUrl = null;
      song._resolvedStreamExp = 0;
      if (upstream.body) await upstream.body.cancel().catch(() => {});
      upstream = await fetchUpstreamSafe(song.download_url, {
        headers,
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
    if (!res.headersSent) {
      const msg = err.name === 'AbortError' ? '音频节点响应超时，请试听其他结果' : `音频流代理失败：${err.message || err}`;
      res.status(502).json({ error: msg });
    }
  } finally {
    res.off('close', onClose);
    clearTimeout(connectTimer);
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
  if (isRemoteSong(song)) {
    return proxyBinary(req, res, `/api/cover?id=${encodeURIComponent(rid)}`, { timeoutMs: 15000 });
  }
  const headers = { 'User-Agent': 'Mozilla/5.0' };
  const ref = song.default_download_headers?.Referer;
  if (ref) headers.Referer = ref;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const upstream = await fetchUpstreamSafe(url, { headers, signal: controller.signal });
    if (!upstream.ok || !upstream.body) {
      return res.status(502).json({ error: `封面获取失败：HTTP ${upstream.status}` });
    }
    let ctype = (upstream.headers.get('content-type') || 'image/jpeg').split(';')[0].trim().toLowerCase();
    if (ctype === 'image/jpg') ctype = 'image/jpeg';
    if (!ctype.startsWith('image/')) {
      await upstream.body.cancel().catch(() => {});
      return res.status(502).json({ error: '封面内容非图片' });
    }
    const buf = await readBodyLimited(upstream.body, MAX_COVER_BYTES);
    if (!buf.length) {
      return res.status(502).json({ error: '封面内容无效' });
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
  if (isRemoteEnabled()) {
    try {
      const r = await remoteRequest('/api/search', { method: 'POST', body: { keyword, sources } });
      if (!r.ok) return res.status(r.status || 502).json(r.data || { error: `远端搜索失败：HTTP ${r.status}` });
      const results = cacheRemoteResults(r.data?.results || []);
      return res.json({ ...r.data, results });
    } catch (err) {
      return res.status(502).json({ error: `远端搜索失败：${err.message || err}` });
    }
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
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), SEARCH_TIMEOUT_MS);
      try {
        const songs = await searchBySource(src, keyword, creds, {
          official: true,
          signal: controller.signal,
        });
        for (const song of songs) {
          results.push(serializeSong(song, cacheSong(src, song)));
        }
      } catch (err) {
        const message = controller.signal.aborted
          ? `超时（${Math.round(SEARCH_TIMEOUT_MS / 1000)} 秒未返回）`
          : `${err.name || 'Error'}: ${err.message || err}`;
        errors[src] = message;
      } finally {
        clearTimeout(timer);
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
  const keyword = String(req.body?.keyword || '').trim();
  const sources = Array.isArray(req.body?.sources) ? req.body.sources : [];
  if (isRemoteEnabled()) {
    if (!keyword || !sources.length) {
      res.status(400).json({ error: 'keyword 与 sources 均为必填' });
      return;
    }
    return proxyNdjson('/api/search/stream', { keyword, sources }, req, res, (evt) => {
      if (evt.type === 'done_source' && Array.isArray(evt.results)) {
        evt.results = cacheRemoteResults(evt.results);
      } else if (evt.type === 'finished' && Array.isArray(evt.results)) {
        evt.results = cacheRemoteResults(evt.results);
      }
    });
  }
  const emit = initNdjson(res);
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

  const controllers = [];
  const onSearchClose = () => {
    if (res.writableFinished) return;
    controllers.forEach((c) => c.abort());
  };
  res.on('close', onSearchClose);
  try {
    await Promise.all(
      valid.map(async (src) => {
        const st = Date.now();
        const controller = new AbortController();
        controllers.push(controller);
        const timeoutHandle = setTimeout(() => controller.abort(), SEARCH_TIMEOUT_MS);
        try {
          const songs = await searchBySource(src, keyword, creds, {
            official: true,
            signal: controller.signal,
          });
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
          const msg = controller.signal.aborted
            ? `超时（${Math.round(SEARCH_TIMEOUT_MS / 1000)} 秒未返回）`
            : err.message || String(err);
          failed[src] = msg;
          emit({
            type: 'error_source',
            source: src,
            error: msg,
            elapsed: Math.round((Date.now() - st) / 10) / 100,
          });
        } finally {
          clearTimeout(timeoutHandle);
        }
      }),
    );
  } finally {
    res.off('close', onSearchClose);
  }

  if (res.writableEnded || res.destroyed) return;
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
app.post('/api/check-duplicates', async (req, res) => {
  let ids = req.body?.ids;
  if (!ids && req.body?.id) ids = [req.body.id];
  ids = Array.isArray(ids) ? ids.map((i) => String(i)) : [];
  if (!ids.length) return res.status(400).json({ error: 'ids 必填' });

  if (isRemoteEnabled() && ids.every((rid) => isRemoteSong(SEARCH_CACHE.get(rid)))) {
    try {
      const r = await remoteRequest('/api/check-duplicates', { method: 'POST', body: { ids } });
      if (r.ok && r.data) return res.json(r.data);
    } catch {}
  }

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
    const status = err.status || 500;
    res.status(status).json({ error: status === 409 ? err.message : `下载异常：${err.message || err}` });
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

  const controller = new AbortController();
  const onClose = () => {
    if (!res.writableFinished) controller.abort();
  };
  res.on('close', onClose);
  try {
    emit({ type: 'progress', pct: 18, text: `开始下载（${song.file_size || '大小未知'}）` });
    const savedItem = await downloadSongToDisk(song, (pct, text) => {
      emit({ type: 'progress', pct, text });
    }, controller.signal);
    emit({ type: 'progress', pct: 92, text: '收尾处理…' });
    emit({ type: 'log', text: `→ ${savedItem.save_path}` });
    emit({ type: 'progress', pct: 100, text: '完成' });
    emit({ type: 'finished', saved: [savedItem], count: 1 });
  } catch (err) {
    emit({ type: 'fatal', error: `下载失败：${err.message || err}` });
  } finally {
    res.off('close', onClose);
    res.end();
  }
});

// Playlist real-time monitor proxy (backed by Python backend/playlist_watcher.py)
app.get('/api/playlists', async (_req, res) => {
  if (!isRemoteEnabled()) {
    return res.json({ config: { interval_sec: 300, sources: ['QQMusicClient', 'KugouMusicClient', 'NeteaseMusicClient'], upgrade_quality: false }, playlists: [], events: [], current_job: null, active_count: 0 });
  }
  try {
    const r = await remoteRequest('/api/playlists');
    res.status(r.status || 200).json(r.data);
  } catch (err) {
    res.status(502).json({ error: `歌单监控后端不可用：${err.message || err}` });
  }
});

for (const sub of ['', '/config', '/check', '/toggle', '/remove', '/clear-events']) {
  app.post(`/api/playlists${sub}`, async (req, res) => {
    if (!isRemoteEnabled()) {
      return res.status(503).json({ error: '歌单实时监控需启用 Python 后端（backend/server.py）' });
    }
    try {
      const r = await remoteRequest(`/api/playlists${sub}`, { method: 'POST', body: req.body || {} });
      res.status(r.status || 200).json(r.data);
    } catch (err) {
      res.status(502).json({ error: `歌单监控请求失败：${err.message || err}` });
    }
  });
}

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

  let tracks = parsed.tracks || [];
  if (!tracks.length) {
    emit({ type: 'fatal', error: '歌单里没有歌曲' });
    return res.end();
  }
  if (Array.isArray(req.body?.indices)) {
    const seen = new Set();
    const picked = [];
    for (const raw of req.body.indices) {
      const ii = Number(raw);
      if (Number.isInteger(ii) && ii >= 0 && ii < tracks.length && !seen.has(ii)) {
        seen.add(ii);
        picked.push(tracks[ii]);
      }
    }
    tracks = picked;
    if (!tracks.length) {
      emit({ type: 'fatal', error: '请至少选择一首歌曲' });
      return res.end();
    }
  }
  const total = tracks.length;
  emit({ type: 'playlist', name: parsed.name, source, total, tracks });

  const creds = loadCredentials();
  const avail = isRemoteEnabled() ? await loadRemoteSources() : availableSources(creds);
  const pref = {
    qq: ['QQMusicClient'],
    netease: ['NeteaseMusicClient'],
    kugou: ['KugouMusicClient'],
  };
  const fallback = isRemoteEnabled()
    ? ['QQMusicClient', 'KugouMusicClient', 'NeteaseMusicClient']
    : ['NeteaseMusicClient', 'ITunesMusicClient', 'DeezerMusicClient', 'AudiusMusicClient'];
  const sources = [...new Set([...(pref[source] || []), ...fallback])].filter((s) => avail.includes(s));
  if (!sources.length) {
    emit({ type: 'fatal', error: '没有可用的音乐来源' });
    return res.end();
  }

  const officialOn = (key) => Boolean(creds[key]?.enabled && creds[key]?.cookie);
  emit({
    type: 'log',
    text: `歌单「${parsed.name}」共 ${tracks.length} 首；来源 ${sources.join(', ')}；官方解析 QQ/网易云/酷狗：${officialOn('qq_official') ? '开' : '关'}/${officialOn('netease_official') ? '开' : '关'}/${officialOn('kugou_official') ? '开' : '关'}`,
  });

  const batchController = new AbortController();
  const onBatchClose = () => {
    if (!res.writableFinished) batchController.abort();
  };
  res.on('close', onBatchClose);
  const runRoot = path.join(OUTPUT_DIR, '.temp', 'playlist', crypto.randomBytes(8).toString('hex'));

  async function searchWorker(idx, t, signal) {
    const keyword = `${t.title || ''} ${(t.artists || [])[0] || ''}`.trim();
    const candidates = [];
    const errors = [];
    const local = new AbortController();
    const onOuterAbort = () => local.abort();
    if (signal.aborted) local.abort();
    else signal.addEventListener('abort', onOuterAbort, { once: true });
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      local.abort();
    }, PLAYLIST_TRACK_TIMEOUT_MS);
    const untilAbort = () => new Promise((resolve) => {
      if (local.signal.aborted) return resolve();
      local.signal.addEventListener('abort', resolve, { once: true });
    });
    try {
      // 单个来源卡住时，到点使用已返回候选继续匹配，而不是丢弃整首歌。
      await Promise.all(sources.map(async (src) => {
        if (local.signal.aborted) return;
        const work = (async () => {
          try {
            let songs;
            if (isRemoteEnabled()) {
              const r = await remoteRequest('/api/search', {
                method: 'POST',
                body: { keyword, sources: [src] },
                signal: local.signal,
              });
              if (!r.ok) throw new Error(r.data?.error || `远端搜索失败：HTTP ${r.status}`);
              songs = (r.data?.results || []).map((item) => ({
                source: item.source,
                song_name: item.song_name,
                singers: item.singers,
                album: item.album,
                ext: item.ext,
                file_size: item.file_size,
                duration: item.duration,
                cover_url: item.cover_url,
                isrc: item.isrc,
                protocol: 'HTTP',
                download_url: `${getRemoteBase()}/api/stream?id=${encodeURIComponent(item.id)}`,
                _remote: true,
                _remoteId: item.id,
              }));
            } else {
              songs = await searchBySource(src, keyword, creds, {
                official: true,
                limit: 15,
                signal: local.signal,
              });
            }
            if (local.signal.aborted) return;
            for (const song of songs || []) {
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
            const [bestNow] = playlist.pickBest(candidates, t);
            if (bestNow && String(bestNow.ext || '').replace(/^\./, '').toLowerCase() === 'flac') {
              setTimeout(() => local.abort(), 2000).unref?.();
            }
          } catch (err) {
            if (!local.signal.aborted) errors.push(`${src}: ${err.message || err}`);
            else if (!signal.aborted) errors.push(`${src}: 超时`);
          }
        })();
        await Promise.race([work, untilAbort()]);
      }));
    } finally {
      clearTimeout(timer);
      signal.removeEventListener('abort', onOuterAbort);
    }
    if (signal.aborted) return { chosen: null, candidates: [], error: '已取消' };
    const [best, ranked] = playlist.pickBest(candidates, t);
    if (!best) {
      return {
        chosen: null,
        candidates: [],
        error: errors.join('；') || (timedOut ? '搜索超时' : '未匹配到可用直链资源'),
      };
    }
    return { track: t, chosen: best, candidates: ranked.slice(0, 3), error: '' };
  }

  async function downloadWorker(idx, info, signal, innerEmit) {
    const t = tracks[idx];
    const label = t.raw_title || t.title || `第 ${idx + 1} 首`;
    const dir = path.join(runRoot, `task_${String(idx + 1).padStart(4, '0')}`);
    fs.mkdirSync(dir, { recursive: true });
    let lastErr = '';
    let attempt = 0;
    try {
      for (const cand of (info.candidates || [info.chosen]).slice(0, 3)) {
        if (signal.aborted) return { ok: false, error: '已取消' };
        if (attempt > 0) {
          innerEmit({ type: 'track_retry', index: idx, total, text: `[${String(idx + 1).padStart(2, '0')}/${total}] 换源重试：${label}` });
        }
        attempt += 1;
        try {
          const item = await downloadSongToDisk(cand.song, null, signal, {
            allowSameSong: true,
            tempDir: dir,
          });
          if (signal.aborted) return { ok: false, error: '已取消' };
          innerEmit({ type: 'track_processing', index: idx, total, text: `[${String(idx + 1).padStart(2, '0')}/${total}] 正在后处理：${label}` });
          return { ok: true, saved: [item], error: '' };
        } catch (err) {
          lastErr = err.message || String(err);
        }
      }
      return { ok: false, saved: null, error: lastErr || '下载失败' };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
      try { if (fs.existsSync(runRoot)) fs.rmdirSync(runRoot); } catch {}
    }
  }

  try {
    const concurrency = readPlaylistConcurrency();
    await runPlaylistPipeline({
      tracks,
      emit: (evt) => emit(evt),
      search: searchWorker,
      download: downloadWorker,
      searchWorkers: concurrency.searchWorkers,
      downloadWorkers: concurrency.downloadWorkers,
      downloadQueue: concurrency.downloadQueue,
      // searchWorker 自己会在单曲超时时带着已返回的候选收尾，管道多留 25 秒余量防止抢跑腰斩
      searchTimeoutMs: PLAYLIST_TRACK_TIMEOUT_MS + 25000,
      downloadTimeoutMs: PLAYLIST_DOWNLOAD_TIMEOUT_MS,
      signal: batchController.signal,
    });
  } finally {
    res.off('close', onBatchClose);
    if (!res.writableEnded) res.end();
  }
});

app.use((err, _req, res, _next) => {
  const status = Number(err?.status || err?.statusCode) || 500;
  if (status >= 400 && status < 500) {
    if (!res.headersSent) res.status(status).json({ error: '请求格式不正确' });
    return;
  }
  console.error('[MusicDL Web] unhandled error:', err);
  if (!res.headersSent) {
    res.status(500).json({ error: '服务器内部错误' });
  }
});

const isMain = process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  const external = String(process.env.MUSICDL_REMOTE || '').trim();
  let backendChild = null;
  if (external) {
    setRemoteBase(external);
    console.log(`[MusicDL Web] search backend: ${external}`);
  } else {
    try {
      const started = await startLocalBackend({
        repoRoot: __dirname,
        outputDir: OUTPUT_DIR,
        cacheDir: CACHE_DIR,
        log: (msg) => console.log(msg),
      });
      backendChild = started.child;
      setRemoteBase(started.base);
    } catch (err) {
      setRemoteBase('');
      console.error(`[MusicDL Web] 本地搜索后端启动失败，回退到内置 6 来源：${err.message || err}`);
    }
  }
  if (backendChild) {
    const shutdown = () => {
      try { backendChild.kill(); } catch {}
      process.exit(0);
    };
    process.once('exit', () => { try { backendChild.kill(); } catch {} });
    process.once('SIGINT', shutdown);
    process.once('SIGTERM', shutdown);
  }
  app.listen(PORT, HOST, () => {
    console.log(`[MusicDL Web] listening on http://${HOST}:${PORT}`);
    console.log(`[MusicDL Web] sources: ${isRemoteEnabled() ? 'local backend' : REGISTERED_SOURCES.length}  output: ${OUTPUT_DIR}`);
  });
}

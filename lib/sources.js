const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36';

export const REGISTERED_SOURCES = [
  'ITunesMusicClient',
  'DeezerMusicClient',
  'AudiusMusicClient',
  'NeteaseMusicClient',
  'QQMusicClient',
  'KugouMusicClient',
].sort();

function fmtDurationSec(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  if (!s) return '';
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function fmtSize(bytes) {
  const b = Number(bytes) || 0;
  if (b <= 0) return '';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = b;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  const formatted = i === 0 ? Math.round(value) : value < 10 ? value.toFixed(2) : value < 100 ? value.toFixed(1) : Math.round(value);
  return `${formatted} ${units[i]}`;
}

async function fetchJsonWithTimeout(url, options = {}, timeoutMs = 15000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const external = options.signal;
  const onExternalAbort = () => controller.abort();
  if (external) {
    if (external.aborted) controller.abort();
    else external.addEventListener('abort', onExternalAbort, { once: true });
  }
  try {
    const resp = await fetch(url, {
      ...options,
      headers: { 'User-Agent': UA, ...(options.headers || {}) },
      signal: controller.signal,
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return await resp.json();
  } finally {
    clearTimeout(timer);
    if (external) external.removeEventListener('abort', onExternalAbort);
  }
}

async function searchITunes(keyword, limit = 15, signal) {
  const url = `https://itunes.apple.com/search?term=${encodeURIComponent(keyword)}&media=music&entity=song&limit=${limit}`;
  const obj = await fetchJsonWithTimeout(url, { signal });
  return (obj.results || []).map((item) => {
    const sec = Math.round((Number(item.trackTimeMillis) || 0) / 1000);
    const previewUrl = item.previewUrl || '';
    const cover = String(item.artworkUrl100 || '').replace('100x100bb', '600x600bb');
    return {
      identifier: String(item.trackId),
      source: 'ITunesMusicClient',
      song_name: item.trackName || '',
      singers: item.artistName || '',
      album: item.collectionName || '',
      ext: 'm4a',
      file_size: previewUrl ? '0.95 MB' : '',
      duration: fmtDurationSec(sec),
      cover_url: cover,
      download_url: previewUrl,
      protocol: 'HTTP',
      isrc: '',
      with_valid_download_url: Boolean(previewUrl),
    };
  });
}

async function searchDeezer(keyword, limit = 15, signal) {
  const url = `https://api.deezer.com/search?q=${encodeURIComponent(keyword)}&limit=${limit}`;
  const obj = await fetchJsonWithTimeout(url, { signal });
  return (obj.data || []).map((item) => {
    const previewUrl = item.preview || '';
    return {
      identifier: String(item.id),
      source: 'DeezerMusicClient',
      song_name: item.title || '',
      singers: item.artist?.name || '',
      album: item.album?.title || '',
      ext: 'mp3',
      file_size: previewUrl ? '0.48 MB' : '',
      duration: fmtDurationSec(item.duration),
      cover_url: item.album?.cover_big || item.album?.cover_medium || '',
      download_url: previewUrl,
      protocol: 'HTTP',
      isrc: item.isrc || '',
      with_valid_download_url: Boolean(previewUrl),
    };
  });
}

async function searchAudius(keyword, limit = 15, signal) {
  const host = 'https://api.audius.co';
  const url = `${host}/v1/tracks/search?query=${encodeURIComponent(keyword)}&app_name=musicdl_web&limit=${limit}`;
  const obj = await fetchJsonWithTimeout(url, { signal });
  return (obj.data || []).slice(0, limit).map((item) => {
    const canStream = item.is_streamable !== false && item.access?.stream !== false;
    const streamUrl =
      item.id && canStream
        ? `${host}/v1/tracks/${encodeURIComponent(item.id)}/stream?app_name=musicdl_web`
        : '';
    const estBytes = (Number(item.duration) || 0) * 32000;
    return {
      identifier: String(item.id),
      source: 'AudiusMusicClient',
      song_name: item.title || '',
      singers: item.user?.name || item.user?.handle || '',
      album: '',
      ext: 'mp3',
      file_size: estBytes ? fmtSize(estBytes) : '',
      duration: fmtDurationSec(item.duration),
      cover_url: item.artwork?.['480x480'] || item.artwork?.['150x150'] || '',
      download_url: streamUrl,
      protocol: 'HTTP',
      isrc: '',
      with_valid_download_url: Boolean(streamUrl),
    };
  });
}

async function mapWithConcurrency(items, concurrency, fn) {
  const results = new Array(items.length);
  let cursor = 0;
  const workers = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (cursor < items.length) {
      const i = cursor++;
      results[i] = await fn(items[i], i);
    }
  });
  await Promise.all(workers);
  return results;
}

function normalizeNeteaseCover(url) {
  const raw = String(url || '').trim();
  if (!raw) return '';
  const https = raw.replace(/^http:\/\//i, 'https://');
  return https.includes('?') ? https : `${https}?param=400y400`;
}

function normalizeKugouCover(url) {
  const raw = String(url || '').trim();
  if (!raw) return '';
  return raw.replace('{size}', '400');
}

async function searchNetease(keyword, limit = 15, cookie = '', signal) {
  const url = `https://music.163.com/api/cloudsearch/pc?s=${encodeURIComponent(keyword)}&type=1&offset=0&limit=${limit}`;
  const headers = { Referer: 'https://music.163.com/' };
  if (cookie) headers.Cookie = cookie;
  const obj = await fetchJsonWithTimeout(url, { headers, signal });
  const songs = obj?.result?.songs || [];
  return songs.map((s) => {
    const id = String(s.id);
    const fee = Number(s.fee || 0);
    // fee === 1 is VIP-only; outer URL always redirects to /404 without a valid VIP cookie
    const outerUrl = fee === 1 && !cookie ? '' : `https://music.163.com/song/media/outer/url?id=${id}.mp3`;
    const durationSec = Math.round((Number(s.dt || s.duration) || 0) / 1000);
    const artists = (s.ar || s.artists || []).map((a) => a.name).filter(Boolean).join(', ');
    const albumName = s.al?.name || s.album?.name || '';
    const cover = normalizeNeteaseCover(s.al?.picUrl || s.album?.picUrl || '');
    const estBytes = durationSec ? durationSec * 16000 : 0;
    return {
      identifier: id,
      source: 'NeteaseMusicClient',
      song_name: s.name || '',
      singers: artists,
      album: albumName,
      ext: 'mp3',
      file_size: estBytes ? fmtSize(estBytes) : '',
      duration: fmtDurationSec(durationSec),
      cover_url: cover,
      download_url: outerUrl,
      default_download_headers: { Referer: 'https://music.163.com/' },
      protocol: 'HTTP',
      isrc: '',
      with_valid_download_url: Boolean(outerUrl),
    };
  });
}

async function searchQQ(keyword, limit = 15, cookie = '', signal) {
  const headers = { Referer: 'https://y.qq.com/' };
  if (cookie) headers.Cookie = cookie;
  const sbUrl = `https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg?key=${encodeURIComponent(keyword)}&format=json`;
  const sb = await fetchJsonWithTimeout(sbUrl, { headers, signal });
  const rawList = (sb?.data?.song?.itemlist || []).slice(0, limit);
  if (!rawList.length) return [];

  // Batch fetch track details in one request to obtain album cover mid, duration, and file sizes
  const batchBody = {};
  rawList.forEach((s, idx) => {
    const mid = s.mid || String(s.id || '');
    if (!mid) return;
    batchBody[`s${idx}`] = {
      method: 'get_song_detail_yqq',
      param: { song_mid: mid },
      module: 'music.pf_song_detail_svr',
    };
  });

  let details = {};
  try {
    details = await fetchJsonWithTimeout(
      'https://u.y.qq.com/cgi-bin/musicu.fcg',
      {
        method: 'POST',
        headers: { ...headers, 'Content-Type': 'application/json' },
        body: JSON.stringify(batchBody),
        signal,
      },
      10000,
    );
  } catch {
    details = {};
  }

  return rawList.map((s, idx) => {
    const ti = details?.[`s${idx}`]?.data?.track_info;
    const mid = ti?.mid || s.mid || String(s.id || '');
    const albumMid = ti?.album?.mid || '';
    const cover = albumMid ? `https://y.gtimg.cn/music/photo_new/T002R300x300M000${albumMid}.jpg` : '';
    const sizeFlac = Number(ti?.file?.size_flac || 0);
    const sizeMp3 = Number(ti?.file?.size_320mp3 || ti?.file?.size_128mp3 || 0);
    const ext = sizeFlac > 0 ? 'flac' : 'mp3';
    const bytes = sizeFlac > 0 ? sizeFlac : sizeMp3;
    const singers = ti?.singer?.length
      ? ti.singer.map((x) => x.name).filter(Boolean).join(', ')
      : String(s.singer || '');
    return {
      identifier: String(mid),
      source: 'QQMusicClient',
      song_name: ti?.title || ti?.name || s.name || '',
      singers,
      album: ti?.album?.name || '',
      ext,
      file_size: bytes ? fmtSize(bytes) : '',
      duration: fmtDurationSec(ti?.interval),
      cover_url: cover,
      download_url: '',
      default_download_headers: { Referer: 'https://y.qq.com/' },
      protocol: 'HTTP',
      isrc: '',
      with_valid_download_url: false,
    };
  });
}

async function fetchKugouPlayInfo(hash, signal) {
  if (!hash) return null;
  try {
    const url = `http://m.kugou.com/app/i/getSongInfo.php?cmd=playInfo&hash=${encodeURIComponent(hash)}`;
    return await fetchJsonWithTimeout(url, { headers: { Referer: 'https://www.kugou.com/' }, signal }, 4500);
  } catch {
    return null;
  }
}

async function searchKugou(keyword, limit = 15, signal, cookie = '') {
  const url = `http://mobilecdn.kugou.com/api/v3/search/song?format=json&keyword=${encodeURIComponent(keyword)}&page=1&pagesize=${limit}&showtype=1`;
  const headers = { Referer: 'https://www.kugou.com/' };
  if (cookie) headers.Cookie = cookie;
  const obj = await fetchJsonWithTimeout(url, { headers, signal });
  const list = (obj?.data?.info || []).slice(0, limit);
  const infos = await mapWithConcurrency(list, 6, (s) => fetchKugouPlayInfo(s.hash, signal));
  return list.map((s, idx) => {
    const info = infos[idx];
    const size = Number(s.sqfilesize || s.filesize_high || s.filesize || 0);
    const ext = s.sqhash ? 'flac' : 'mp3';
    const cover = normalizeKugouCover(info?.album_img || info?.imgUrl || '');
    const playUrl =
      (typeof info?.url === 'string' && info.url.trim()) ||
      (Array.isArray(info?.backup_url) ? info.backup_url.find((u) => typeof u === 'string' && /^https?:\/\//i.test(u)) : '') ||
      '';
    return {
      identifier: String(s.hash || s.audio_id || s.album_audio_id),
      source: 'KugouMusicClient',
      song_name: s.songname || s.songname_original || '',
      singers: s.singername || '',
      album: s.album_name || '',
      ext,
      file_size: size ? fmtSize(size) : '',
      duration: fmtDurationSec(s.duration),
      cover_url: cover,
      download_url: playUrl,
      default_download_headers: { Referer: 'https://www.kugou.com/' },
      protocol: 'HTTP',
      isrc: '',
      with_valid_download_url: Boolean(playUrl),
    };
  });
}

const OFFICIAL_KEYS = {
  QQMusicClient: 'qq_official',
  NeteaseMusicClient: 'netease_official',
  KugouMusicClient: 'kugou_official',
};

export async function searchBySource(source, keyword, creds = {}, options = {}) {
  const limit = options.limit || 15;
  const signal = options.signal;
  const sourceCookie = creds?.sources?.[source] || '';
  const officialEnabled = options.official ?? (source === 'QQMusicClient' ? options.qqOfficial : false);
  const officialKey = OFFICIAL_KEYS[source];
  const official = officialKey ? creds?.[officialKey] : null;
  const cookie = officialEnabled && official?.enabled && official?.cookie
    ? official.cookie
    : sourceCookie;

  switch (source) {
    case 'ITunesMusicClient':
      return searchITunes(keyword, limit, signal);
    case 'DeezerMusicClient':
      return searchDeezer(keyword, limit, signal);
    case 'AudiusMusicClient':
      return searchAudius(keyword, limit, signal);
    case 'NeteaseMusicClient':
      return searchNetease(keyword, limit, cookie, signal);
    case 'QQMusicClient':
      return searchQQ(keyword, limit, cookie, signal);
    case 'KugouMusicClient':
      return searchKugou(keyword, limit, signal, cookie);
    case 'KuwoMusicClient':
    case 'MiguMusicClient':
    case 'BodianMusicClient':
      throw new Error(`${source} 依赖 Python musicdl 运行时解析，当前 Node.js 环境暂未接入`);
    default:
      throw new Error(`${source} 当前 Node.js 环境暂不支持直接搜索`);
  }
}

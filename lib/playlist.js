import crypto from 'node:crypto';

const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36';

async function fetchJson(url, headers = {}, timeoutMs = 20000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      headers: { 'User-Agent': UA, ...headers },
      signal: controller.signal,
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return await resp.json();
  } finally {
    clearTimeout(timer);
  }
}

const VERSION_PATTERNS = [
  ['live', /live|现场|演唱会|音乐会|unplugged/i],
  ['instrumental', /伴奏|纯音乐|instrumental|inst\.|karaoke|卡拉ok|off\s*vocal/i],
  ['remix', /remix|dj版|dj\s*mix|舞曲版|混音|串烧/i],
  ['cover', /翻唱|cover|女声版|男声版/i],
  ['acoustic', /acoustic|吉他版|钢琴版|piano/i],
  ['speed', /加速|降速|sped\s*up|speed\s*up|slowed|0\.\d+x|\d\.\d+x|倍速/i],
  ['demo', /demo|小样/i],
  ['remaster', /remaster|重制|新版|版/i],
];

export function extractVersion(title) {
  const t = String(title || '');
  const supplements = [...t.matchAll(/[(（\[【{]([^)）\]】}]*)[)）\]】}]/g)].map((m) => m[1]);
  const joined = supplements.join(' ').toLowerCase();
  const scope = joined || t.toLowerCase();
  for (const [name, pat] of VERSION_PATTERNS) {
    if (pat.test(scope)) return name;
  }
  return '';
}

export function cleanTitle(title) {
  return String(title || '')
    .replace(/[(（\[【{][^()（）\[\]【】{}]*[)）\]】}]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

export async function parseQQ(value) {
  const raw = String(value || '').trim();
  let playlistId = '';
  let m = raw.match(/[?&]id=(\d+)/);
  if (m) {
    playlistId = m[1];
  } else {
    m = raw.replace(/\/+$/, '').match(/\/(\d+)(?:\.html?)?$/);
    if (m) playlistId = m[1];
  }
  if (!playlistId && /^\d+$/.test(raw)) playlistId = raw;
  if (!playlistId) throw new Error('无法从链接识别 QQ音乐歌单 ID');

  const url = `https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg?disstid=${playlistId}&type=1&json=1&utf8=1&onlysong=0&format=json`;
  const obj = await fetchJson(url, { Referer: `https://y.qq.com/n/ryqq/playlist/${playlistId}` });
  const cds = obj.cdlist || [];
  if (!cds.length) {
    throw new Error(`QQ音乐歌单不存在或不可访问（接口 code=${obj.code}）`);
  }
  const cd = cds[0];
  const tracks = (cd.songlist || []).map((s) => {
    const name = s.songname || s.title || s.name || '';
    return {
      title: cleanTitle(name) || String(name),
      version: extractVersion(name),
      artists: (s.singer || []).filter((x) => x && x.name).map((x) => x.name),
      raw_title: name,
      mid: s.songmid || s.mid,
    };
  });
  return {
    name: cd.dissname || `QQ歌单 ${playlistId}`,
    source: 'qq',
    playlist_id: playlistId,
    tracks,
  };
}

async function fetchNeteaseSongs(ids, headers) {
  if (!ids.length) return [];
  const c = encodeURIComponent(JSON.stringify(ids.map((id) => ({ id: Number(id) }))));
  const obj = await fetchJson(`https://music.163.com/api/v3/song/detail?c=${c}`, headers);
  return obj.songs || [];
}

export async function parseNetease(value) {
  const raw = String(value || '').trim();
  let playlistId = '';
  let m = raw.match(/[?&#]id=(\d+)/);
  if (m) {
    playlistId = m[1];
  } else {
    m = raw.replace(/\/+$/, '').match(/\/(\d+)(?:\.html?)?$/);
    if (m) playlistId = m[1];
  }
  if (!playlistId && /^\d+$/.test(raw)) playlistId = raw;
  if (!playlistId) throw new Error('无法从链接识别网易云歌单 ID');

  const headers = { Referer: 'https://music.163.com/' };
  const obj = await fetchJson(`https://music.163.com/api/v6/playlist/detail?id=${playlistId}`, headers);
  const pl = obj.playlist || null;
  if (!pl) {
    throw new Error(`网易云歌单不存在或不可访问（接口 code=${obj.code}）`);
  }

  const full = new Map();
  for (const s of pl.tracks || []) {
    if (s && s.id != null) full.set(Number(s.id), s);
  }
  const ids = (pl.trackIds || [])
    .map((t) => Number(t && t.id))
    .filter((id) => Number.isFinite(id));
  const missing = ids.filter((id) => !full.has(id));
  for (let i = 0; i < missing.length; i += 100) {
    const batch = await fetchNeteaseSongs(missing.slice(i, i + 100), headers);
    for (const s of batch) {
      if (s && s.id != null) full.set(Number(s.id), s);
    }
  }

  const tracks = [];
  for (const id of ids) {
    const s = full.get(id);
    if (!s) continue;
    const name = s.name || '';
    const extra = [...(s.alia || []), ...(s.tns || [])].join(' ');
    tracks.push({
      title: cleanTitle(name) || String(name),
      version: extractVersion(name) || extractVersion(extra),
      artists: (s.ar || []).filter((a) => a && a.name).map((a) => a.name),
      raw_title: name,
      id: s.id,
    });
  }
  return {
    name: pl.name || `网易云歌单 ${playlistId}`,
    source: 'netease',
    playlist_id: playlistId,
    tracks,
  };
}

function kugouSignature(apiUrl) {
  const query = apiUrl.split('?', 2)[1] || '';
  const sorted = query.split('&').sort().join('');
  const raw = `OIlwieks28dk2k092lksi2UIkp${sorted}OIlwieks28dk2k092lksi2UIkp`;
  return crypto.createHash('md5').update(raw, 'utf8').digest('hex');
}

export async function parseKugou(value) {
  const raw = String(value || '').trim();
  let playlistId = '';
  let m = raw.match(/special\/single\/(\d+)/);
  if (m) {
    playlistId = m[1];
  } else {
    m = raw.match(/[?&]id=(\d+)/);
    if (m) playlistId = m[1];
  }
  if (!playlistId && /^\d+$/.test(raw)) playlistId = raw;
  if (!playlistId) throw new Error('无法从链接识别酷狗歌单 ID（形如 .../yy/special/single/<id>.html）');

  const headers = {
    'User-Agent': 'Android9-AndroidPhone-11239-18-0-playlist-wifi',
    'x-router': 'pubsongscdn.kugou.com',
    mid: '239526275778893399526700786998289824956',
    dfid: '-',
    clienttime: String(Math.floor(Date.now() / 1000)),
  };
  const info = [];
  for (let page = 1; page < 30; page += 1) {
    const api = `http://gatewayretry.kugou.com/v2/get_other_list_file?specialid=${playlistId}&need_sort=1&module=CloudMusic&clientver=11239&pagesize=300&specalidpgc=${playlistId}&userid=0&page=${page}&type=0&area_code=1&appid=1005`;
    const obj = await fetchJson(`${api}&signature=${kugouSignature(api)}`, headers);
    const data = obj.data || {};
    const batch = data.info || [];
    if (!batch.length) break;
    info.push(...batch);
    if (Number(data.count || 0) <= info.length) break;
  }
  if (!info.length) throw new Error('酷狗歌单不存在或不可访问');

  const tracks = info.map((s) => {
    const name = s.name || s.filename || '';
    let artists = (s.singerinfo || []).filter((a) => a && a.name).map((a) => a.name);
    if (!artists.length && s.singername) artists = [s.singername];
    let title = cleanTitle(name) || String(name);
    if (name.includes(' - ')) {
      const idx = name.indexOf(' - ');
      const left = name.slice(0, idx).trim();
      const right = name.slice(idx + 3).trim();
      if (left && right) {
        if (!artists.length) {
          artists = left.split(/[、,&/]|\s+feat\.?\s+|\s+ft\.?\s+/i).map((x) => x.trim()).filter(Boolean);
        }
        title = cleanTitle(right) || title;
      }
    }
    return {
      title,
      version: extractVersion(name),
      artists,
      raw_title: name,
      hash: s.hash,
    };
  });
  return {
    name: `酷狗歌单 ${playlistId}`,
    source: 'kugou',
    playlist_id: playlistId,
    tracks,
  };
}

export function parseTxt(text) {
  const tracks = [];
  for (const rawLine of String(text || '').split(/\r?\n/)) {
    const line = rawLine.trim().replace(/^\ufeff/, '');
    if (!line || line.startsWith('#')) continue;
    let title = line;
    let artists = [];
    const parts = line.split(/\s+[-—–]\s+|[_|｜]\s*|\s+\/\s+/);
    if (parts.length >= 2 && parts[0].trim() && parts[1].trim()) {
      title = parts[0].trim();
      const artistPart = parts.slice(1).join(' ').trim();
      artists = artistPart
        .split(/[,，、&/]|\s+feat\.?\s+|\s+ft\.?\s+/i)
        .map((a) => a.trim())
        .filter(Boolean);
    }
    tracks.push({
      title: cleanTitle(title) || title,
      version: extractVersion(line),
      artists,
      raw_title: line,
    });
  }
  if (!tracks.length) throw new Error('TXT 歌单里没有可解析的歌曲行');
  return { name: 'TXT 歌单', source: 'txt', tracks };
}

export async function parsePlaylist(source, value) {
  const s = String(source || '').trim().toLowerCase();
  if (s === 'qq') return parseQQ(value);
  if (s === 'netease') return parseNetease(value);
  if (s === 'kugou') return parseKugou(value);
  if (s === 'txt') return parseTxt(value);
  throw new Error(`不支持歌单来源：${s}（支持 qq / netease / kugou / txt）`);
}

function norm(s) {
  return String(s || '').normalize('NFKC').toLowerCase().replace(/\s+/g, ' ').trim();
}

function normTitle(s) {
  return norm(cleanTitle(s));
}

function artistSet(artists) {
  const out = new Set();
  for (const a of artists || []) {
    const n = norm(a);
    if (n) out.add(n);
  }
  return out;
}

export function matchScore(wanted, result, minTitle = 0.62) {
  const wt = normTitle(wanted.title);
  const rt = normTitle(result.song_name || result.title);
  if (!wt || !rt) return 0;

  const bigrams = (s) => {
    if (s.length <= 1) return new Set([s]);
    const set = new Set();
    for (let i = 0; i < s.length - 1; i += 1) set.add(s.slice(i, i + 2));
    return set;
  };
  const a = bigrams(wt);
  const b = bigrams(rt);
  let inter = 0;
  for (const x of a) if (b.has(x)) inter += 1;
  let sim = a.size + b.size > 0 ? (2 * inter) / (a.size + b.size) : 0;
  if (wt === rt) sim = 1;
  else if (wt.includes(rt) || rt.includes(wt)) {
    sim = Math.max(sim, Math.min(wt.length, rt.length) / Math.max(wt.length, rt.length));
  }
  if (sim < minTitle) return 0;

  const wv = wanted.version || '';
  const rv = result.version || extractVersion(result.song_name || result.title);
  let score = sim;
  if (wv || rv) {
    if (wv === rv) score += 0.35;
    else return 0;
  }

  const wa = artistSet(wanted.artists);
  const rawRa = result.singers ?? result.artist ?? result.artists;
  let ra;
  if (typeof rawRa === 'string') {
    ra = artistSet(rawRa.split(/[,，、&/;；]|\s+feat\.?\s+|\s+ft\.?\s+/i).filter((x) => x.trim()));
  } else {
    ra = artistSet(rawRa || []);
  }
  if (wa.size && ra.size) {
    let overlap = false;
    let partial = false;
    for (const x of wa) {
      if (ra.has(x)) { overlap = true; break; }
      for (const y of ra) {
        if (x.includes(y) || y.includes(x)) { partial = true; break; }
      }
    }
    if (overlap) score += 0.25;
    else if (partial) score += 0.15;
    else return 0;
  }
  return Math.round(score * 10000) / 10000;
}

const LOSSLESS_EXTS = new Set(['flac', 'wav', 'alac', 'ape', 'wv', 'tta', 'dsf', 'dff', 'aiff', 'aif']);
const QUALITY_HINT = /flac|lossless|无损|hires|hi-res|母带|ape|wav/i;

export function parseSizeBytes(s) {
  const m = String(s || '').match(/([\d.]+)\s*(TB|GB|MB|KB|B)?/i);
  if (!m) return 0;
  const n = Number(m[1]);
  if (!Number.isFinite(n)) return 0;
  const mul = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4 };
  return Math.floor(n * (mul[(m[2] || 'B').toUpperCase()] || 1));
}

export function pickBest(candidates, wanted) {
  const scored = [];
  for (const c of candidates || []) {
    const s = matchScore(wanted, c);
    if (s > 0) scored.push([s, c]);
  }
  if (!scored.length) return [null, []];
  scored.sort((a, b) => b[0] - a[0]);

  const qualityKey = (c) => {
    const ext = String(c.ext || '').toLowerCase().replace(/^\./, '');
    return [
      LOSSLESS_EXTS.has(ext) ? 1 : 0,
      ext === 'flac' ? 1 : 0,
      QUALITY_HINT.test(String(c.quality || '')) ? 1 : 0,
      parseSizeBytes(c.file_size),
    ];
  };

  const topScore = scored[0][0];
  const short = scored.filter(([s]) => s >= topScore - 0.25).map(([, c]) => c);
  short.sort((a, b) => {
    const ka = qualityKey(a);
    const kb = qualityKey(b);
    return kb[0] - ka[0] || kb[1] - ka[1] || kb[2] - ka[2] || kb[3] - ka[3];
  });
  const best = short[0] || scored[0][1];
  const ordered = [best, ...scored.map(([, c]) => c).filter((c) => c !== best)];
  return [best, ordered];
}

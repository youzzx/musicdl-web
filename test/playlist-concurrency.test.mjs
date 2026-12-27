import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import vm from 'node:vm';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { envInt, readPlaylistConcurrency, runPlaylistPipeline } from '../lib/playlist-pipeline.js';
import { chooseUniqueDest } from '../lib/output-path.js';
import { pickBest } from '../lib/playlist.js';

const root = new URL('../', import.meta.url);

function sha256(rel) {
  return crypto.createHash('sha256').update(fs.readFileSync(new URL(rel, root))).digest('hex');
}

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));

function loadTrackerModule() {
  const file = fileURLToPath(new URL('public/static/playlist-state.js', root));
  const sandbox = { module: { exports: {} }, window: {}, globalThis: null };
  sandbox.globalThis = sandbox.window;
  vm.runInNewContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: file });
  return sandbox.module.exports;
}

test('concurrency env parsing defaults, clamps and falls back', () => {
  assert.deepEqual(readPlaylistConcurrency({}), {
    searchWorkers: 4, downloadWorkers: 3, downloadQueue: 6,
  });
  assert.deepEqual(readPlaylistConcurrency({
    MUSICDL_PLAYLIST_SEARCH_WORKERS: '0',
    MUSICDL_PLAYLIST_DOWNLOAD_WORKERS: '99',
    MUSICDL_PLAYLIST_DOWNLOAD_QUEUE: 'abc',
  }), { searchWorkers: 1, downloadWorkers: 16, downloadQueue: 6 });
  assert.equal(envInt('X', 4, 1, 16, { X: '2' }), 2);
  assert.equal(envInt('X', 4, 1, 16, { X: '100' }), 16);
  assert.equal(envInt('X', 4, 1, 16, { X: 'nope' }), 4);
  assert.equal(envInt('X', 4, 1, 16, { X: '4abc' }), 4);
  assert.equal(envInt('X', 4, 1, 16, { X: '2.5' }), 4);
});

test('playlist pipeline enforces concurrency, overlaps search/download and bounds backlog', async () => {
  const tracks = Array.from({ length: 12 }, (_, i) => ({ title: `song ${i}`, artists: ['a'] }));
  let activeSearch = 0;
  let activeDownload = 0;
  let maxSearch = 0;
  let maxDownload = 0;
  let overlaps = 0;
  let inDownload = 0;
  const events = [];
  let finishedCount = 0;
  let waiting = 0;
  let maxWaiting = 0;
  const pipeline = runPlaylistPipeline({
    tracks,
    searchWorkers: 4,
    downloadWorkers: 3,
    downloadQueue: 6,
    searchTimeoutMs: 5000,
    downloadTimeoutMs: 5000,
    emit: (e) => {
      events.push(e);
      if (e.type === 'track_queued') {
        waiting += 1;
        maxWaiting = Math.max(maxWaiting, waiting);
      } else if (e.type === 'track_downloading') {
        waiting = Math.max(0, waiting - 1);
      } else if (e.type === 'finished') {
        finishedCount += 1;
      }
      return true;
    },
    search: async (idx) => {
      activeSearch += 1;
      maxSearch = Math.max(maxSearch, activeSearch);
      await tick(8);
      if (activeDownload > 0) overlaps += 1;
      activeSearch -= 1;
      return {
        chosen: { song: { source: 'QQMusicClient', song_name: `song ${idx}`, singers: 'a', ext: 'mp3', file_size: '1 MB' } },
        candidates: [],
      };
    },
    download: async () => {
      activeDownload += 1;
      inDownload += 1;
      maxDownload = Math.max(maxDownload, activeDownload);
      await tick(25);
      activeDownload -= 1;
      return { ok: true, saved: [{ song_name: 'x', save_path: '/x.mp3' }] };
    },
  });
  await pipeline;
  const finished = events.filter((e) => e.type === 'finished');
  assert.equal(finishedCount, 1);
  assert.equal(finished.length, 1);
  assert.equal(finished[0].total, tracks.length);
  assert.equal(finished[0].ok + finished[0].failed + finished[0].skipped, tracks.length);
  assert.ok(maxSearch <= 4, `search concurrency ${maxSearch}`);
  assert.ok(maxDownload <= 3, `download concurrency ${maxDownload}`);
  assert.ok(maxSearch >= 2 && maxDownload >= 2, 'pipeline should actually run concurrently');
  assert.ok(overlaps > 0, 'search should overlap download');
  assert.ok(maxWaiting <= 6, `waiting queue ${maxWaiting}`);
  assert.equal(inDownload, tracks.length);
  assert.equal(finished[0].ok, tracks.length);
});

test('download queue is bounded and search completion triggers download immediately', async () => {
  const tracks = Array.from({ length: 20 }, (_, i) => ({ title: `q${i}`, artists: ['a'] }));
  const events = [];
  let activeDownloads = 0;
  let maxDownloads = 0;
  let waiting = 0;
  let maxWaiting = 0;
  let firstSearchDoneAt = null;
  let firstDownloadStartAt = null;
  const releases = [];
  await runPlaylistPipeline({
    tracks,
    emit: (e) => {
      events.push(e);
      if (e.type === 'track_queued') {
        waiting += 1;
        maxWaiting = Math.max(maxWaiting, waiting);
      }
      if (e.type === 'track_downloading') {
        waiting = Math.max(0, waiting - 1);
        if (firstDownloadStartAt === null) firstDownloadStartAt = Date.now();
      }
      return true;
    },
    search: async (idx) => {
      if (idx === 0) firstSearchDoneAt = Date.now();
      await tick(4);
      return {
        chosen: { song: { song_name: `q${idx}`, singers: 'a', ext: 'mp3' } },
        candidates: [],
      };
    },
    download: async () => {
      activeDownloads += 1;
      maxDownloads = Math.max(maxDownloads, activeDownloads);
      await new Promise((resolve) => {
        releases.push(resolve);
        setTimeout(resolve, 60);
      });
      activeDownloads -= 1;
      return { ok: true, saved: [{ save_path: '/q.mp3' }] };
    },
  });
  assert.ok(maxDownloads <= 3, `max downloads ${maxDownloads}`);
  assert.ok(maxWaiting <= 6, `max waiting ${maxWaiting}`);
  assert.ok(firstDownloadStartAt !== null && firstSearchDoneAt !== null);
  assert.ok(firstDownloadStartAt - firstSearchDoneAt < 100, 'download should start without waiting for all searches');
  const queued = events.filter((e) => e.type === 'track_queued').length;
  const downloading = events.filter((e) => e.type === 'track_downloading').length;
  assert.equal(queued, tracks.length);
  assert.equal(downloading, tracks.length);
  // 严格控制下载侧：运行 + 等待 不应超过 下载并发 3 + 队列 6 = 9。
  let pending = 0;
  let running = 0;
  let peak = 0;
  for (const ev of events) {
    if (ev.type === 'track_queued') pending += 1;
    else if (ev.type === 'track_downloading') { pending = Math.max(0, pending - 1); running += 1; }
    else if (ev.type === 'track_done' || ev.type === 'track_error') running = Math.max(0, running - 1);
    peak = Math.max(peak, pending + running);
  }
  assert.ok(peak <= 9, `download backlog peak ${peak}`);
});

test('search timeout keeps concurrency bounded and still finishes the playlist', async () => {
  const events = [];
  const tracks = Array.from({ length: 5 }, (_, i) => ({ title: `t${i}` }));
  let activeSearch = 0;
  let maxSearch = 0;
  const counts = await runPlaylistPipeline({
    tracks,
    searchWorkers: 2,
    downloadWorkers: 1,
    downloadQueue: 2,
    searchTimeoutMs: 60,
    downloadTimeoutMs: 5000,
    emit: (e) => { events.push(e); return true; },
    search: async (idx, _track, signal) => {
      activeSearch += 1;
      maxSearch = Math.max(maxSearch, activeSearch);
      try {
        if (idx === 0) {
          await new Promise((resolve) => {
            signal.addEventListener('abort', resolve, { once: true });
            setTimeout(resolve, 300);
          });
        } else {
          await tick(10);
        }
        return {
          chosen: { song: { song_name: `t${idx}`, singers: 'a', ext: 'mp3' } },
          candidates: [],
        };
      } finally {
        activeSearch -= 1;
      }
    },
    download: async () => ({ ok: true, saved: [{ save_path: '/x.mp3' }] }),
  });
  assert.ok(maxSearch <= 2, `search concurrency ${maxSearch}`);
  assert.equal(counts.failed, 1);
  assert.equal(counts.ok, 4);
  const fin = events.filter((e) => e.type === 'finished');
  assert.equal(fin.length, 1);
  assert.equal(fin[0].ok + fin[0].failed + fin[0].skipped, 5);
  const zeroTerm = events.filter((e) => e.index === 0 && ['track_done', 'track_error', 'track_skipped'].includes(e.type));
  assert.equal(zeroTerm.length, 1);
  assert.equal(zeroTerm[0].type, 'track_error');
});

test('download timeout keeps worker slot until abort settles and isolates failure', async () => {
  const events = [];
  const tracks = Array.from({ length: 3 }, (_, i) => ({ title: `d${i}` }));
  let activeDownload = 0;
  let maxDownload = 0;
  const counts = await runPlaylistPipeline({
    tracks,
    searchWorkers: 3,
    downloadWorkers: 1,
    downloadQueue: 3,
    searchTimeoutMs: 5000,
    downloadTimeoutMs: 30,
    emit: (e) => { events.push(e); return true; },
    search: async (idx) => ({
      chosen: { song: { song_name: `d${idx}`, singers: 'a', ext: 'mp3' } },
      candidates: [],
    }),
    download: async (idx, _info, signal) => {
      activeDownload += 1;
      maxDownload = Math.max(maxDownload, activeDownload);
      try {
        if (idx === 0) {
          await new Promise((resolve) => {
            signal.addEventListener('abort', resolve, { once: true });
            setTimeout(resolve, 300);
          });
          return { ok: false, error: 'aborted' };
        }
        return { ok: true, saved: [{ save_path: '/d.mp3' }] };
      } finally {
        activeDownload -= 1;
      }
    },
  });
  assert.ok(maxDownload <= 1, `download concurrency ${maxDownload}`);
  assert.equal(counts.failed, 1);
  assert.equal(counts.ok, 2);
  const fin = events.filter((e) => e.type === 'finished');
  assert.equal(fin.length, 1);
  assert.equal(fin[0].failed, 1);
  assert.equal(fin[0].ok + fin[0].failed + fin[0].skipped, 3);
});

test('download exception is isolated while other tracks complete', async () => {
  const events = [];
  const counts = await runPlaylistPipeline({
    tracks: [{ title: 'a' }, { title: 'b' }, { title: 'c' }],
    emit: (e) => { events.push(e); return true; },
    search: async (idx) => ({
      chosen: { song: { song_name: `s${idx}`, singers: 'x', ext: 'mp3' } },
      candidates: [],
    }),
    download: async (idx) => {
      if (idx === 1) throw new Error('postprocess boom');
      return { ok: true, saved: [{ save_path: '/ok.mp3' }] };
    },
  });
  assert.equal(counts.ok, 2);
  assert.equal(counts.failed, 1);
  const fin = events.at(-1);
  assert.equal(fin.type, 'finished');
  assert.equal(fin.ok + fin.failed + fin.skipped, 3);
});

test('single track changing source only yields one terminal event', async () => {
  const events = [];
  const counts = await runPlaylistPipeline({
    tracks: [{ title: 'song', artists: ['a'] }],
    emit: (e) => { events.push(e); return true; },
    search: async () => ({
      chosen: { song: { song_name: 'song', singers: 'a' } },
      candidates: [{ song: { song_name: 'song2', singers: 'a' } }],
    }),
    download: async () => ({ ok: false, error: 'all failed' }),
  });
  assert.equal(counts.failed, 1);
  assert.equal(events.filter((e) => e.type === 'track_error').length, 1);
  assert.equal(events.filter((e) => e.type === 'track_done').length, 0);
});

test('finished count is conserved with skipped, failed and out-of-order completion', async () => {
  const events = [];
  const tracks = [
    { title: 'slow' }, { title: 'empty-title' }, { title: 'fail' }, { title: 'ok' },
  ];
  tracks[1].title = '';
  await runPlaylistPipeline({
    tracks,
    emit: (e) => { events.push(e); return true; },
    search: async (idx) => {
      if (idx === 2) return { chosen: null, error: 'no match' };
      if (idx === 0) await tick(15);
      if (idx === 3) await tick(5);
      return { chosen: { song: { song_name: `s${idx}`, singers: 'a' } }, candidates: [] };
    },
    download: async (idx) => (idx === 0 ? { ok: true, saved: [{ save_path: '/a' }] } : { ok: false, error: 'x' }),
  });
  const fin = events.at(-1);
  assert.equal(fin.type, 'finished');
  assert.equal(fin.total, 4);
  assert.equal(fin.ok + fin.failed + fin.skipped, 4);
  for (const idx of [0, 1, 2, 3]) {
    const terminals = events.filter((e) => e.index === idx && ['track_done', 'track_error', 'track_skipped'].includes(e.type));
    assert.equal(terminals.length, 1, `index ${idx} terminal count`);
  }
});

test('abort stops dispatching new tasks and does not emit finished', async () => {
  const events = [];
  const controller = new AbortController();
  const tracks = Array.from({ length: 10 }, (_, i) => ({ title: `s${i}` }));
  const started = [];
  const p = runPlaylistPipeline({
    tracks,
    emit: (e) => { events.push(e); return true; },
    signal: controller.signal,
    search: async (idx, _t, signal) => {
      started.push(idx);
      await new Promise((resolve) => {
        signal.addEventListener('abort', resolve, { once: true });
        setTimeout(resolve, 500);
      });
      return { chosen: null, error: 'aborted' };
    },
    download: async () => ({ ok: true, saved: [] }),
  });
  await tick(20);
  controller.abort();
  await p;
  assert.equal(events.some((e) => e.type === 'finished'), false);
  assert.ok(started.length <= 4);
});

test('frontend state module handles out-of-order events, single terminal and finished conservation', () => {
  const { createPlaylistTracker } = loadTrackerModule();
  const tracker = createPlaylistTracker(4);
  assert.equal(tracker.apply({ type: 'track_done', index: 2, total: 4 }).state, 'done');
  assert.equal(tracker.apply({ type: 'track_queued', index: 2, total: 4 }).changed, false);
  assert.equal(tracker.apply({ type: 'track_start', index: 0, total: 4 }).state, 'searching');
  assert.equal(tracker.apply({ type: 'track_selected', index: 0, total: 4 }).state, 'matched');
  assert.equal(tracker.apply({ type: 'track_downloading', index: 0, total: 4 }).state, 'downloading');
  assert.equal(tracker.apply({ type: 'track_processing', index: 0, total: 4 }).state, 'processing');
  assert.equal(tracker.apply({ type: 'track_done', index: 0, total: 4 }).state, 'done');
  assert.equal(tracker.apply({ type: 'track_error', index: 3, total: 4 }).state, 'failed');
  assert.equal(tracker.apply({ type: 'track_skipped', index: 1, total: 4 }).state, 'skipped');
  assert.equal(tracker.apply({ type: 'track_done', index: 3, total: 4 }).changed, false);
  assert.equal(tracker.apply({ type: 'track_done', index: 99, total: 4 }).changed, false);
  const s = tracker.stats();
  assert.equal(s.done, 2);
  assert.equal(s.failed, 1);
  assert.equal(s.skipped, 1);
  assert.equal(s.progress, 100);
  assert.equal(tracker.isConsistentFinished({ type: 'finished', total: 4, ok: 2, failed: 1, skipped: 1 }), true);
  assert.equal(tracker.isConsistentFinished({ type: 'finished', total: 4, ok: 3, failed: 1, skipped: 1 }), false);
  const snap = tracker.snapshot();
  assert.deepEqual(Array.from(snap.states), ['done', 'skipped', 'done', 'failed']);
});

test('both frontend copies remain byte-identical', () => {
  for (const name of ['app.js', 'playlist-state.js', 'style.css', 'index.html']) {
    assert.equal(sha256(`public/static/${name}`), sha256(`backend/static/${name}`), name);
  }
});

test('default sources are QQ/Kugou/Netease and user selection is persisted', () => {
  const src = fs.readFileSync(new URL('public/static/app.js', root), 'utf8');
  const def = src.match(/const DEFAULT_SOURCES = \[([\s\S]*?)\];/);
  assert.ok(def, 'DEFAULT_SOURCES block');
  const names = def[1].match(/[A-Za-z]+MusicClient/g);
  assert.deepEqual(names, ['QQMusicClient', 'KugouMusicClient', 'NeteaseMusicClient']);
  assert.equal((src.match(/persistSourceSelection\(\);/g) || []).length, 3);
  assert.match(src, /function persistSourceSelection\(\) \{\s*settings\.sources = /);
  assert.match(src, /Array\.isArray\(settings\.sources\) \? settings\.sources : null/);
});

test('pickBest prefers FLAC over other lossless and lossy for the same match', () => {
  const wanted = { title: '晴天', artists: ['周杰伦'] };
  const base = { song_name: '晴天', singers: '周杰伦' };
  const [best] = pickBest([
    { ...base, ext: 'wav', file_size: '120 MB' },
    { ...base, ext: 'flac', file_size: '30 MB' },
    { ...base, ext: 'mp3', file_size: '10 MB' },
    { ...base, ext: 'ogg', file_size: '12 MB' },
  ], wanted);
  assert.equal(best.ext, 'flac');
});

test('same-name output files do not overwrite each other', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'musicdl-out-'));
  try {
    const first = chooseUniqueDest(tmp, '同名歌曲_歌手', '.flac');
    fs.writeFileSync(first, 'first');
    const second = chooseUniqueDest(tmp, '同名歌曲_歌手', '.flac');
    fs.writeFileSync(second, 'second');
    assert.notEqual(first, second);
    assert.equal(fs.readFileSync(first, 'utf8'), 'first');
    assert.equal(fs.readFileSync(second, 'utf8'), 'second');
    assert.equal(fs.readdirSync(tmp).length, 2);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

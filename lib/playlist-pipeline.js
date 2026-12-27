/* 歌单两阶段并发调度器（可注入 search/download worker，便于测试）。 */

export function envInt(name, fallback, low, high, env = process.env) {
  const raw = env?.[name];
  if (raw === undefined || raw === null || String(raw).trim() === '') return fallback;
  const text = String(raw).trim();
  if (!/^[+-]?\d+$/.test(text)) return fallback;
  const value = Number(text);
  if (!Number.isInteger(value)) return fallback;
  return Math.max(low, Math.min(high, value));
}

export function readPlaylistConcurrency(env = process.env) {
  return {
    searchWorkers: envInt('MUSICDL_PLAYLIST_SEARCH_WORKERS', 4, 1, 16, env),
    downloadWorkers: envInt('MUSICDL_PLAYLIST_DOWNLOAD_WORKERS', 3, 1, 16, env),
    downloadQueue: envInt('MUSICDL_PLAYLIST_DOWNLOAD_QUEUE', 6, 0, 64, env),
  };
}

/**
 * 运行歌单流水线。
 * search(idx, track, signal) -> {chosen, candidates, error}
 * download(idx, info, signal, emit) -> {ok, saved, error}
 * 所有 emit 都在主流程中按序调用；signal 被取消后停止派发新任务。
 */
export async function runPlaylistPipeline({
  tracks,
  emit,
  search,
  download,
  searchWorkers = 4,
  downloadWorkers = 3,
  downloadQueue = 6,
  searchTimeoutMs = 180000,
  downloadTimeoutMs = 600000,
  signal,
}) {
  const total = tracks.length;
  const maxDownloadBacklog = downloadWorkers + downloadQueue;
  const terminal = new Map();
  const counts = { ok: 0, failed: 0, skipped: 0 };
  const pendingSearch = Array.from({ length: total }, (_, idx) => idx);
  const pendingDownload = [];
  const runningSearch = new Map();
  const runningDownload = new Map();
  const controllers = new Map();
  let aborted = false;
  let finished = false;
  const start = Date.now();

  const labelFor = (idx) => {
    const t = tracks[idx] || {};
    return t.raw_title || t.title || `第${idx + 1}首`;
  };
  function safeEmit(obj) {
    if (aborted) return false;
    if (obj?.index !== undefined && terminal.has(obj.index) && !['track_done', 'track_error', 'track_skipped'].includes(obj.type)) {
      return false;
    }
    return emit(obj) !== false;
  }
  function markTerminal(idx, kind, payload) {
    if (terminal.has(idx)) return;
    terminal.set(idx, kind);
    counts[kind] += 1;
    safeEmit({ ...payload, index: idx, total });
  }
  function makeController() {
    const controller = new AbortController();
    const onAbort = () => controller.abort();
    if (signal?.aborted) controller.abort();
    else signal?.addEventListener('abort', onAbort, { once: true });
    return { controller, detach: () => signal?.removeEventListener('abort', onAbort) };
  }
  function cleanupControllers() {
    for (const c of controllers.values()) c.controller.abort();
    controllers.clear();
  }
  let resolveDone;
  const donePromise = new Promise((resolve) => { resolveDone = resolve; });
  function onOuterAbort() {
    aborted = true;
    cleanupControllers();
    for (const idx of pendingSearch) {
      if (!terminal.has(idx)) terminal.set(idx, 'failed');
    }
    const active = [...runningSearch.values(), ...runningDownload.values()];
    // 等正在运行的任务收尾（abort 已发出），再结束请求，确保临时目录有机会清理。
    Promise.allSettled(active).then(resolveDone, resolveDone);
  }
  if (signal) {
    if (signal.aborted) onOuterAbort();
    else signal.addEventListener('abort', onOuterAbort, { once: true });
  }

  async function runSearch(idx) {
    const c = makeController();
    controllers.set(idx, c);
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      c.controller.abort();
      if (terminal.has(idx) || aborted) return;
      // 先记终态、发 abort；槽位等 worker 真正退出后由 finally 释放，避免实际并发超限。
      markTerminal(idx, 'failed', {
        type: 'track_error',
        error: `搜索超时（${Math.round(searchTimeoutMs / 1000)} 秒）`,
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 搜索超时：${labelFor(idx)}`,
      });
    }, searchTimeoutMs);
    try {
      const info = await search(idx, tracks[idx], c.controller.signal);
      if (terminal.has(idx) || aborted) return;
      if (timedOut) return;
      if (!info || !info.chosen) {
        markTerminal(idx, 'skipped', {
          type: 'track_skipped',
          error: info?.error || '未匹配到可用资源',
          text: `跳过：${labelFor(idx)} — ${info?.error || '未匹配到可用资源'}`,
        });
        return;
      }
      safeEmit({
        type: 'track_selected', index: idx, total, status: 'matched',
        source: info.chosen.song?.source || info.chosen.source || '',
        song_name: info.chosen.song?.song_name || info.chosen.song_name || '',
        singers: info.chosen.song?.singers || info.chosen.singers || '',
        ext: info.chosen.song?.ext || info.chosen.ext || '',
        file_size: info.chosen.song?.file_size || info.chosen.file_size || '',
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 已匹配：${info.chosen.song?.song_name || info.chosen.song_name || ''}`,
      });
      pendingDownload.push({ idx, info });
      safeEmit({
        type: 'track_queued', index: idx, total, status: 'queued',
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 等待下载：${labelFor(idx)}`,
      });
    } catch (err) {
      if (terminal.has(idx) || aborted) return;
      if (timedOut) {
        markTerminal(idx, 'failed', {
          type: 'track_error',
          error: `搜索超时（${Math.round(searchTimeoutMs / 1000)} 秒）`,
          text: `[${String(idx + 1).padStart(2, '0')}/${total}] 搜索超时：${labelFor(idx)}`,
        });
        return;
      }
      markTerminal(idx, 'skipped', {
        type: 'track_skipped',
        error: `搜索异常：${err.message || err}`,
        text: `跳过：${labelFor(idx)} — 搜索异常`,
      });
    } finally {
      clearTimeout(timer);
      controllers.delete(idx);
    }
  }

  async function runDownload(idx, info) {
    const c = makeController();
    controllers.set(idx, c);
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      c.controller.abort();
      if (terminal.has(idx) || aborted) return;
      markTerminal(idx, 'failed', {
        type: 'track_error',
        error: `下载超时（${Math.round(downloadTimeoutMs / 1000)} 秒）`,
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 下载超时：${labelFor(idx)}`,
      });
    }, downloadTimeoutMs);
    try {
      safeEmit({
        type: 'track_downloading', index: idx, total,
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 正在下载：${labelFor(idx)}`,
      });
      const result = await download(idx, info, c.controller.signal, (ev) => {
        if (!terminal.has(idx) && !aborted) emit({ ...ev, index: idx, total });
      });
      if (terminal.has(idx) || aborted) return;
      if (timedOut || result?.error === 'timeout') {
        markTerminal(idx, 'failed', {
          type: 'track_error',
          error: `下载超时（${Math.round(downloadTimeoutMs / 1000)} 秒）`,
          text: `[${String(idx + 1).padStart(2, '0')}/${total}] 下载超时：${labelFor(idx)}`,
        });
        return;
      }
      if (result?.ok && result.saved) {
        markTerminal(idx, 'ok', {
          type: 'track_done', saved: result.saved,
          text: `[${String(idx + 1).padStart(2, '0')}/${total}] 完成：${labelFor(idx)}`,
        });
      } else {
        markTerminal(idx, 'failed', {
          type: 'track_error', error: result?.error || '下载失败',
          text: `[${String(idx + 1).padStart(2, '0')}/${total}] 失败：${labelFor(idx)} — ${result?.error || '下载失败'}`,
        });
      }
    } catch (err) {
      if (terminal.has(idx) || aborted) return;
      markTerminal(idx, 'failed', {
        type: 'track_error', error: err.message || String(err),
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 失败：${labelFor(idx)} — ${err.message || err}`,
      });
    } finally {
      clearTimeout(timer);
      controllers.delete(idx);
    }
  }

  function pump() {
    if (aborted) return;
    while (pendingDownload.length && runningDownload.size < downloadWorkers) {
      const { idx, info } = pendingDownload.shift();
      if (terminal.has(idx)) continue;
      runningDownload.set(idx, runDownload(idx, info).catch(() => {}).finally(() => {
        runningDownload.delete(idx);
        pump();
        finishIfDone();
      }));
    }
    while (runningSearch.size < searchWorkers &&
           runningSearch.size + runningDownload.size + pendingDownload.length < maxDownloadBacklog &&
           pendingSearch.length) {
      const idx = pendingSearch.shift();
      if (terminal.has(idx)) continue;
      const t = tracks[idx] || {};
      if (!String(t.title || '').trim()) {
        markTerminal(idx, 'skipped', {
          type: 'track_skipped', error: '歌名为空，跳过',
          text: `跳过：${labelFor(idx)} — 歌名为空`,
        });
        continue;
      }
      safeEmit({
        type: 'track_start', index: idx, total, track: t, status: 'searching',
        text: `[${String(idx + 1).padStart(2, '0')}/${total}] 正在搜索：${labelFor(idx)}`,
      });
      runningSearch.set(idx, runSearch(idx).catch(() => {}).finally(() => {
        runningSearch.delete(idx);
        pump();
        finishIfDone();
      }));
    }
    finishIfDone();
  }

  function finishIfDone() {
    if (finished || aborted) return;
    if (runningSearch.size || runningDownload.size || pendingSearch.length || pendingDownload.length) return;
    finished = true;
    emit({
      type: 'finished', ok: counts.ok, failed: counts.failed, skipped: counts.skipped,
      total, elapsed: Math.round((Date.now() - start) / 10) / 100,
    });
    signal?.removeEventListener('abort', onOuterAbort);
    resolveDone();
  }

  pump();
  await donePromise;
  signal?.removeEventListener('abort', onOuterAbort);
  return counts;
}

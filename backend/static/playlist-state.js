/* 歌单下载状态机：浏览器与 Node 测试共用，只处理事件，不操作 DOM。 */
(function (root) {
  'use strict';

  const STATE_LABELS = {
    pending: '等待',
    searching: '搜索中',
    matched: '已匹配',
    queued: '等待下载',
    downloading: '下载中',
    processing: '后处理中',
    retry: '换源中',
    done: '已完成',
    failed: '失败',
    skipped: '已跳过',
  };
  const TERMINAL = new Set(['done', 'failed', 'skipped']);
  const EVENT_STATE = {
    track_start: 'searching',
    track_selected: 'matched',
    track_queued: 'queued',
    track_downloading: 'downloading',
    track_processing: 'processing',
    track_retry: 'retry',
    track_done: 'done',
    track_error: 'failed',
    track_skipped: 'skipped',
  };

  function createPlaylistTracker(total) {
    const count = Number(total) > 0 ? Number(total) : 0;
    const states = new Array(count).fill('pending');
    const terminal = new Map();
    const counts = { done: 0, failed: 0, skipped: 0 };
    let finished = null;

    function stats() {
      const done = counts.done;
      const failed = counts.failed;
      const skipped = counts.skipped;
      const completed = done + failed + skipped;
      return {
        total: count,
        done,
        failed,
        skipped,
        completed,
        progress: count > 0 ? Math.round((completed / count) * 100) : 0,
        searching: states.filter((s) => s === 'searching').length,
        queued: states.filter((s) => s === 'queued' || s === 'matched').length,
        downloading: states.filter((s) => s === 'downloading' || s === 'processing' || s === 'retry').length,
      };
    }

    function apply(evt) {
      if (!evt || typeof evt !== 'object') return { changed: false, stats: stats() };
      if (evt.type === 'finished') {
        finished = evt;
        return { changed: false, stats: stats(), finished: evt };
      }
      if (!Number.isInteger(evt.index) || evt.index < 0 || evt.index >= count) {
        return { changed: false, stats: stats() };
      }
      const next = EVENT_STATE[evt.type];
      if (!next) return { changed: false, stats: stats() };
      const idx = evt.index;
      if (terminal.has(idx)) return { changed: false, stats: stats() };
      if (states[idx] === next && !TERMINAL.has(next)) {
        return { changed: false, index: idx, state: next, label: STATE_LABELS[next], stats: stats() };
      }
      states[idx] = next;
      if (TERMINAL.has(next)) {
        terminal.set(idx, next);
        if (next === 'done') counts.done += 1;
        else if (next === 'failed') counts.failed += 1;
        else counts.skipped += 1;
      }
      return {
        changed: true,
        index: idx,
        state: next,
        label: STATE_LABELS[next] || next,
        terminal: TERMINAL.has(next),
        stats: stats(),
      };
    }

    function snapshot() {
      return { states: states.slice(), terminal: Object.fromEntries(terminal), finished, stats: stats() };
    }

    function isConsistentFinished(evt) {
      if (!evt || evt.type !== 'finished') return false;
      return Number(evt.total) === count &&
        Number(evt.ok) === counts.done &&
        Number(evt.failed) === counts.failed &&
        Number(evt.skipped) === counts.skipped &&
        Number(evt.ok) + Number(evt.failed) + Number(evt.skipped) === count;
    }

    return { apply, snapshot, stats, isConsistentFinished, STATE_LABELS };
  }

  const api = { createPlaylistTracker, STATE_LABELS, EVENT_STATE, TERMINAL };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (root) root.PlaylistState = api;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));

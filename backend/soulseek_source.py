#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Soulseek P2P 源（借鉴 FLACidal 的兜底源思路，基于 aioslsk）。

server.py 是 ThreadingHTTPServer 的同步模型，aioslsk 是 asyncio 的，
所以这里用一个常驻事件循环线程 + 同步桥接：
  search(keyword)  -> asyncio.run_coroutine_threadsafe(searches.search)
  download(song)   -> transfers.download + 轮询状态 / 进度

环境变量：
  SOULSEEK_ENABLED=1|0     总开关（默认 0）
  SLSK_USER / SLSK_PASS    Soulseek 账号（必填；未配置则源不出现）
  SLSK_LISTEN_PORT         监听端口，默认 60000（对端会回连这个端口）
  SOULSEEK_SEARCH_WAIT     搜索收集窗口秒，默认 8
  SOULSEEK_MAX_RESULTS     最多返回条数，默认 30
  SOULSEEK_TIMEOUT         单个下载超时秒，默认 1800
  SLSK_UPNP=1|0            是否尝试 UPnP 端口映射，默认 0
"""
from __future__ import annotations

import asyncio
import os
import threading
import time

try:
    from aioslsk.client import SoulSeekClient
    from aioslsk.settings import Settings, CredentialsSettings
    from aioslsk.transfer.state import TransferState
    AIOSLSK_AVAILABLE = True
    AIOSLSK_IMPORT_ERROR = ""
except Exception as _exc:                                # noqa: BLE001
    SoulSeekClient = None                               # type: ignore
    Settings = None                                     # type: ignore
    CredentialsSettings = None                          # type: ignore
    TransferState = None                                # type: ignore
    AIOSLSK_AVAILABLE = False
    AIOSLSK_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

# 只收无损容器；按优先顺序排序
_RANK = {".flac": 0, ".wav": 1, ".ape": 2, ".aiff": 3, ".aif": 3, ".alac": 4, ".dsf": 5}


def _env_flag(name, default="0"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


class SoulseekSong:
    """字段与 musicdl 的 SongInfo 对齐，供 serialize_song / _download 直接复用。"""

    def __init__(self, username, remote_path, title, artist, ext, size,
                 speed=0, free_slots=True):
        self.source = "Soulseek"
        self.identifier = f"{username}::{remote_path}"
        self.song_name = title
        self.singers = artist
        self.album = ""
        self.ext = ext
        self.file_size = f"{size / 1048576:.2f} MB" if size else ""
        self.duration_s = None
        self.duration = None
        self.cover_url = None
        self.lyric = None
        self.download_url = None
        self.protocol = "SLSK"
        self.raw_data = None
        self.default_download_headers = {}
        self.default_download_cookies = {}
        self.save_path = None
        # 内部字段
        self._username = username
        self._remote_path = remote_path
        self._size = int(size or 0)
        self._speed = int(speed or 0)
        self._free_slots = bool(free_slots)


class SoulseekService:
    def __init__(self, cache_dir, username=None, password=None, enabled=None,
                 listen_port=None, search_wait=None, max_results=None, timeout=None,
                 use_upnp=None):
        self.username = (username if username is not None
                         else os.environ.get("SLSK_USER", "")).strip()
        self.password = (password if password is not None
                         else os.environ.get("SLSK_PASS", "")).strip()
        self.cache_dir = cache_dir
        self.listen_port = int(listen_port if listen_port is not None
                               else os.environ.get("SLSK_LISTEN_PORT", "60000"))
        self.search_wait = float(search_wait if search_wait is not None
                                 else os.environ.get("SOULSEEK_SEARCH_WAIT", "8"))
        self.max_results = int(max_results if max_results is not None
                               else os.environ.get("SOULSEEK_MAX_RESULTS", "30"))
        self.timeout = float(timeout if timeout is not None
                             else os.environ.get("SOULSEEK_TIMEOUT", "1800"))
        self.use_upnp = _env_flag("SLSK_UPNP", "0") if use_upnp is None else bool(use_upnp)
        if enabled is None:
            enabled = _env_flag("SOULSEEK_ENABLED", "0")
        self.permanently_enabled = bool(enabled)
        self.download_dir = os.path.join(cache_dir, "soulseek-downloads")

        self._lock = threading.Lock()
        self._loop = None
        self._client = None
        self._thread = None
        self._ready = threading.Event()
        self._start_error = ""
        self._last_error = ""

    # -- 状态 -------------------------------------------------------------
    def configured(self):
        return bool(self.username and self.password)

    def available(self):
        return bool(self.permanently_enabled and self.configured() and AIOSLSK_AVAILABLE)

    def unavailable_reason(self):
        if not AIOSLSK_AVAILABLE:
            return f"aioslsk 未安装（{AIOSLSK_IMPORT_ERROR}）"
        if not self.permanently_enabled:
            return "未启用（SOULSEEK_ENABLED=0）"
        if not self.configured():
            return "未配置账号（SLSK_USER / SLSK_PASS）"
        return self._start_error or ""

    # -- 公共同步接口 -----------------------------------------------------
    def search(self, keyword, limit=None):
        self._ensure_started()
        limit = int(limit or self.max_results)
        try:
            fut = asyncio.run_coroutine_threadsafe(self._async_search(keyword), self._loop)
            raw = fut.result(timeout=self.search_wait + 30)
        except Exception as exc:                        # noqa: BLE001
            raise RuntimeError(f"Soulseek 搜索失败：{type(exc).__name__}: {exc}")
        songs, seen = [], set()
        for res in raw or []:
            for fd in (getattr(res, "shared_items", None) or []):
                ext = ("." + str(fd.extension).lower()) if getattr(fd, "extension", "") \
                    else os.path.splitext(str(fd.filename))[1].lower()
                if ext not in _RANK:
                    continue
                title, artist = _parse_name(str(fd.filename))
                if not title:
                    continue
                size = int(getattr(fd, "filesize", 0) or 0)
                if size < 100 * 1024:                   # 太小的大概率不是整曲
                    continue
                key = (title.casefold(), artist.casefold(), ext, size)
                if key in seen:
                    continue
                seen.add(key)
                songs.append(SoulseekSong(
                    getattr(res, "username", ""), str(fd.filename),
                    title, artist, ext, size,
                    speed=getattr(res, "avg_speed", 0) or 0,
                    free_slots=bool(getattr(res, "has_free_slots", False)),
                ))
        songs.sort(key=lambda s: (_RANK.get(s.ext, 9), 0 if s._free_slots else 1, -s._speed))
        return songs[:limit]

    def download(self, song, progress=None):
        """按 identifier 下载到缓存目录，返回本地路径。progress(done, total, state)。"""
        self._ensure_started()
        username = getattr(song, "_username", "") or str(song.identifier).split("::", 1)[0]
        remote = getattr(song, "_remote_path", "") or str(song.identifier).split("::", 1)[-1]
        state = {"bytes": 0, "size": int(getattr(song, "_size", 0) or 0), "state": "QUEUED"}
        fut = asyncio.run_coroutine_threadsafe(
            self._async_download(username, remote, state), self._loop)
        last_report = 0.0
        while not fut.done():
            if progress and time.time() - last_report >= 0.5:
                last_report = time.time()
                try:
                    progress(state["bytes"], state["size"], state["state"])
                except Exception:                       # noqa: BLE001
                    pass
            time.sleep(0.3)
        local_path = fut.result()
        if not local_path or not os.path.isfile(local_path):
            raise RuntimeError("Soulseek 下载完成但找不到本地文件")
        return local_path

    # -- 内部：事件循环线程 -----------------------------------------------
    def _ensure_started(self):
        if not self.available():
            raise RuntimeError(self.unavailable_reason() or "Soulseek 不可用")
        if self._loop is not None and self._loop.is_running() and self._start_error == "":
            return
        with self._lock:
            if self._loop is not None and self._loop.is_running() and self._start_error == "":
                return
            self._ready.clear()
            self._start_error = ""
            self._thread = threading.Thread(target=self._run_loop, daemon=True,
                                            name="soulseek-loop")
            self._thread.start()
        if not self._ready.wait(45):
            raise RuntimeError("Soulseek 初始化超时")
        if self._start_error:
            raise RuntimeError(self._start_error)

    def _run_loop(self):
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_connect())
        except Exception as exc:                        # noqa: BLE001
            self._start_error = f"Soulseek 登录失败：{type(exc).__name__}: {exc}"
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(self._async_close())
            except Exception:                           # noqa: BLE001
                pass
            loop.close()

    async def _async_connect(self):
        os.makedirs(self.download_dir, exist_ok=True)
        settings = Settings(
            credentials=CredentialsSettings(username=self.username, password=self.password),
        )
        try:
            settings.shares.scan_on_start = False
            settings.shares.download = self.download_dir
            settings.network.listening.port = self.listen_port
            settings.network.upnp.enabled = bool(self.use_upnp)
        except Exception:                               # noqa: BLE001
            pass
        self._client = SoulSeekClient(settings)
        await self._client.start()
        await self._client.login()

    async def _async_close(self):
        if self._client is not None:
            try:
                await self._client.stop()
            except Exception:                           # noqa: BLE001
                pass
            self._client = None

    async def _async_search(self, keyword):
        req = await self._client.searches.search(keyword)
        try:
            await asyncio.sleep(self.search_wait)
            return list(req.results)
        finally:
            try:
                self._client.searches.remove_request(req)
            except Exception:                           # noqa: BLE001
                pass

    async def _async_download(self, username, remote, state):
        transfer = await self._client.transfers.download(username, remote)
        started = time.time()
        while True:
            st = transfer.state.VALUE
            state["bytes"] = int(getattr(transfer, "bytes_transfered", 0) or 0)
            state["size"] = int(getattr(transfer, "filesize", 0) or state["size"])
            state["state"] = st.name
            if st == TransferState.COMPLETE:
                return transfer.local_path
            if st in (TransferState.FAILED, TransferState.ABORTED):
                reason = getattr(transfer, "fail_reason", None) or \
                    getattr(transfer, "abort_reason", None) or st.name
                raise RuntimeError(f"传输失败：{reason}")
            if time.time() - started > self.timeout:
                try:
                    await self._client.transfers.abort(transfer)
                except Exception:                       # noqa: BLE001
                    pass
                raise RuntimeError(f"下载超时（{int(self.timeout)} 秒）")
            await asyncio.sleep(0.4)


def _parse_name(filename):
    """从 'Artist - Title.flac' 里拆出 (title, artist)。"""
    import re
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = os.path.splitext(base)[0].strip()
    # 去掉常见曲目序号前缀： "10 - xxx" / "01. xxx" / "02_xxx"
    stem = re.sub(r"^\s*\d{1,3}\s*[-._)]\s*", "", stem).strip()
    for sep in (" - ", " – ", " — "):
        if sep in stem:
            a, t = stem.split(sep, 1)
            a, t = a.strip(), t.strip()
            if a and not a.isdigit():
                return (t or stem), a
    return stem, ""

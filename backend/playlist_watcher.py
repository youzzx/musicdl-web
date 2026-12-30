#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""歌单实时监控与新歌自动下载引擎。

支持平台歌单链接 / ID：
  - QQ 音乐：y.qq.com / i2.y.qq.com / c6.y.qq.com 短链 / qq:<id>
  - 网易云音乐：music.163.com / y.music.163.com / 163cn.tv 短链 / netease:<id>
  - 酷狗音乐：www.kugou.com/yy/special/single/<id>.html / m.kugou.com / t1.kugou.com / kugou:<id>

工作方式：
  - 后台守护线程按配置周期（默认 180 秒，最低 60 秒）轻量轮询歌单曲目表（仅几 KB JSON，<0.5s）；
  - 添加歌单默认「仅追新」（将当前存量记为基线，后续歌单新增曲目立刻自动搜索并择最高音质下载）；
    也可勾选「同步存量」将当前未入库曲目一并补齐；
  - 下载前先过版本感知曲库查重（dedup），库内已有同版本无损直接毫秒级跳过，绝不浪费搜索耗时。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SOURCES = ["QQMusicClient", "KugouMusicClient", "NeteaseMusicClient"]
PLATFORM_LABELS = {"qq": "QQ音乐", "netease": "网易云", "kugou": "酷狗"}
MAX_EVENTS = 80
MAX_RETRIES = 3

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# HTTP 辅助
# ---------------------------------------------------------------------------
def _http_request(url, method="GET", data=None, headers=None, timeout=15):
    hdrs = {"User-Agent": _UA}
    if headers:
        hdrs.update({k: v for k, v in headers.items() if v})
    if isinstance(data, dict):
        body = urllib.parse.urlencode(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif isinstance(data, str):
        body = data.encode("utf-8")
    else:
        body = data
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read().decode("utf-8", "replace")


def _resolve_redirect(url, timeout=12):
    try:
        final_url, html = _http_request(url, timeout=timeout)
        return final_url, html
    except Exception:                                    # noqa: BLE001
        return url, ""


# ---------------------------------------------------------------------------
# 链接识别与各平台歌单抓取
# ---------------------------------------------------------------------------
def parse_playlist_target(raw_url):
    """解析输入链接或简写，返回 (platform, playlist_id, resolved_url)。无法识别抛 ValueError。"""
    s = str(raw_url or "").strip()
    if not s:
        raise ValueError("请输入歌单链接")

    # 1) 简写前缀：qq:9828853746 / netease:123456 / 163:123456 / kugou:123456
    m_pre = re.match(r"^(qq|netease|163|kugou)\s*[:：]\s*(\d+)$", s, re.IGNORECASE)
    if m_pre:
        plat = m_pre.group(1).lower()
        plat = "netease" if plat == "163" else plat
        return plat, m_pre.group(2), s

    # 从文本里提取 URL（兼容用户直接粘贴手机分享文案：「分享 xxx 的歌单 https://...」）
    m_url = re.search(r"https?://[^\s\"'<>）)】]+", s)
    url = m_url.group(0) if m_url else s
    if not url.startswith(("http://", "https://")):
        raise ValueError("未识别到有效的 http(s) 歌单链接")

    html = ""
    low = url.lower()
    # 短链先跟随重定向拿真实落地 URL
    if any(h in low for h in ("c6.y.qq.com", "url.cn", "163cn.tv", "163.cn", "t1.kugou.com", "t.kugou.com")):
        url, html = _resolve_redirect(url)
        low = url.lower()

    # QQ 音乐
    if "qq.com" in low:
        m = (re.search(r"[?&#](?:id|disstid|tid)=(\d+)", url, re.IGNORECASE)
             or re.search(r"/playlist/(\d+)", url, re.IGNORECASE)
             or re.search(r"disstid[\"'\s:=]+(\d+)", html, re.IGNORECASE))
        if not m:
            raise ValueError("未能从 QQ 音乐链接中提取歌单 ID")
        return "qq", m.group(1), url

    # 网易云音乐
    if "163.com" in low:
        m = (re.search(r"[?&#]id=(\d+)", url, re.IGNORECASE)
             or re.search(r"/playlist/(\d+)", url, re.IGNORECASE))
        if not m:
            raise ValueError("未能从网易云音乐链接中提取歌单 ID")
        return "netease", m.group(1), url

    # 酷狗音乐
    if "kugou.com" in low:
        m = (re.search(r"/special/single/(\d+)", url, re.IGNORECASE)
             or re.search(r"/plist/list/(\d+)", url, re.IGNORECASE)
             or re.search(r"[?&#]specialid=(\d+)", url, re.IGNORECASE))
        if not m and not html:
            url, html = _resolve_redirect(url)
            m = (re.search(r"/special/single/(\d+)", url, re.IGNORECASE)
                 or re.search(r"/plist/list/(\d+)", url, re.IGNORECASE)
                 or re.search(r"\"specialid\"\s*:\s*\"?(\d+)\"?", html, re.IGNORECASE))
        if not m:
            raise ValueError("未能从酷狗链接中提取歌单 specialid（请使用公开歌单详情链接）")
        return "kugou", m.group(1), url

    raise ValueError("暂仅支持 QQ音乐、网易云音乐、酷狗音乐 歌单链接")


def _fetch_qq_playlist(pid, cookie=""):
    url = (
        "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg"
        f"?type=1&json=1&utf8=1&onlysong=0&disstid={pid}&format=json&inCharset=utf8&outCharset=utf-8"
    )
    headers = {"Referer": "https://y.qq.com/"}
    if cookie:
        headers["Cookie"] = cookie
    _, text = _http_request(url, headers=headers, timeout=15)
    # 兼容偶发的 jsonCallback(...) 包裹
    s = text.strip()
    if s.startswith("jsonCallback(") and s.endswith(")"):
        s = s[len("jsonCallback("):-1]
    data = json.loads(s)
    cdlist = data.get("cdlist") or []
    if not cdlist:
        # 备用：尝试 musicu.fcg uniform_get_Dissinfo
        payload = json.dumps({
            "req_0": {
                "module": "music.srfDissInfo.aiDissInfo",
                "method": "uniform_get_Dissinfo",
                "param": {"disstid": int(pid), "enc_host_uin": "", "tag": 1, "userinfo": 1, "song_begin": 0, "song_num": 1000},
            }
        })
        _, t2 = _http_request(
            "https://u.y.qq.com/cgi-bin/musicu.fcg",
            method="POST", data=payload,
            headers={**headers, "Content-Type": "application/json"}, timeout=15,
        )
        d2 = ((json.loads(t2).get("req_0") or {}).get("data") or {})
        dirinfo = d2.get("dirinfo") or {}
        songlist = d2.get("songlist") or []
        if not dirinfo and not songlist:
            raise RuntimeError(f"QQ 音乐未返回歌单内容（ID={pid}，可能为私密或已删除）")
        tracks = []
        for item in songlist:
            mid = item.get("mid") or item.get("id")
            title = (item.get("title") or item.get("name") or "").strip()
            if not mid or not title:
                continue
            singers = "/".join(x.get("name", "").strip() for x in (item.get("singer") or []) if x.get("name"))
            album = ((item.get("album") or {}).get("name") or "").strip()
            tracks.append({
                "key": f"qq:{mid}",
                "title": title,
                "artist": singers,
                "album": album,
                "duration_s": float(item.get("interval") or 0),
            })
        return {
            "platform": "qq",
            "playlist_id": str(pid),
            "name": (dirinfo.get("title") or f"QQ歌单 {pid}").strip(),
            "cover_url": dirinfo.get("picurl") or "",
            "tracks": tracks,
        }

    cd = cdlist[0]
    tracks = []
    for item in cd.get("songlist") or []:
        mid = item.get("songmid") or item.get("mid") or item.get("songid")
        title = (item.get("songname") or item.get("title") or "").strip()
        if not mid or not title:
            continue
        singers = "/".join(x.get("name", "").strip() for x in (item.get("singer") or []) if x.get("name"))
        album = (item.get("albumname") or "").strip()
        tracks.append({
            "key": f"qq:{mid}",
            "title": title,
            "artist": singers,
            "album": album,
            "duration_s": float(item.get("interval") or 0),
        })
    return {
        "platform": "qq",
        "playlist_id": str(pid),
        "name": (cd.get("dissname") or f"QQ歌单 {pid}").strip(),
        "cover_url": cd.get("logo") or "",
        "tracks": tracks,
    }


def _parse_netease_song(item):
    sid = item.get("id")
    title = (item.get("name") or "").strip()
    if not sid or not title:
        return None
    ar_list = item.get("ar") or item.get("artists") or []
    singers = "/".join(x.get("name", "").strip() for x in ar_list if x.get("name"))
    al = item.get("al") or item.get("album") or {}
    album = (al.get("name") or "").strip()
    dt = item.get("dt") or item.get("duration") or 0
    return {
        "key": f"netease:{sid}",
        "title": title,
        "artist": singers,
        "album": album,
        "duration_s": round(float(dt) / 1000.0, 1) if dt else 0.0,
    }


def _fetch_netease_playlist(pid, cookie=""):
    headers = {"Referer": "https://music.163.com/"}
    if cookie:
        headers["Cookie"] = cookie
    _, text = _http_request(
        "https://music.163.com/api/v6/playlist/detail",
        method="POST",
        data={"id": str(pid), "n": "100000", "s": "0"},
        headers=headers,
        timeout=15,
    )
    obj = json.loads(text)
    pl = obj.get("playlist")
    if not pl:
        msg = obj.get("message") or obj.get("msg") or f"code={obj.get('code')}"
        raise RuntimeError(f"网易云歌单获取失败：{msg}")

    by_id = {}
    for item in pl.get("tracks") or []:
        parsed = _parse_netease_song(item)
        if parsed:
            by_id[int(item["id"])] = parsed

    track_ids = [int(x["id"]) for x in (pl.get("trackIds") or []) if x.get("id")]
    missing = [tid for tid in track_ids if tid not in by_id]
    # 超过首屏截断时分批拉取完整曲目信息
    for off in range(0, len(missing), 400):
        batch = missing[off:off + 400]
        c_param = json.dumps([{"id": tid} for tid in batch])
        try:
            _, detail_txt = _http_request(
                "https://music.163.com/api/v3/song/detail",
                method="POST",
                data={"c": c_param},
                headers=headers,
                timeout=15,
            )
            for item in (json.loads(detail_txt).get("songs") or []):
                parsed = _parse_netease_song(item)
                if parsed:
                    by_id[int(item["id"])] = parsed
        except Exception:                                # noqa: BLE001
            break

    ordered_ids = track_ids if track_ids else list(by_id.keys())
    tracks = [by_id[tid] for tid in ordered_ids if tid in by_id]
    return {
        "platform": "netease",
        "playlist_id": str(pid),
        "name": (pl.get("name") or f"网易云歌单 {pid}").strip(),
        "cover_url": pl.get("coverImgUrl") or "",
        "tracks": tracks,
    }


def _fetch_kugou_playlist(pid, cookie=""):
    headers = {"Referer": "https://m.kugou.com/"}
    if cookie:
        headers["Cookie"] = cookie
    tracks = []
    seen = set()
    name = f"酷狗歌单 {pid}"
    cover = ""
    page = 1
    while page <= 15:
        url = f"http://m.kugou.com/plist/list/{pid}?json=true&page={page}"
        _, text = _http_request(url, headers=headers, timeout=15)
        obj = json.loads(text)
        info_meta = ((obj.get("info") or {}).get("list") or {})
        if page == 1:
            if not info_meta and not ((obj.get("list") or {}).get("list") or {}).get("info"):
                raise RuntimeError(f"酷狗未返回歌单内容（ID={pid}）")
            name = (info_meta.get("specialname") or name).strip()
            cover = (info_meta.get("imgurl") or "").replace("{size}", "400")
        rows = (((obj.get("list") or {}).get("list") or {}).get("info") or [])
        if not rows:
            break
        added_this_page = 0
        for r in rows:
            h = (r.get("hash") or "").strip().upper()
            fn = (r.get("filename") or "").strip()
            if not h or not fn or h in seen:
                continue
            seen.add(h)
            added_this_page += 1
            if " - " in fn:
                artist, title = fn.split(" - ", 1)
            else:
                artist, title = "", fn
            tracks.append({
                "key": f"kugou:{h}",
                "title": title.strip(),
                "artist": artist.strip(),
                "album": (r.get("remark") or "").strip(),
                "duration_s": float(r.get("duration") or 0),
            })
        pagesize = int(((obj.get("list") or {}).get("pagesize") or 30) or 30)
        if added_this_page == 0 or len(rows) < pagesize:
            break
        page += 1
    return {
        "platform": "kugou",
        "playlist_id": str(pid),
        "name": name,
        "cover_url": cover,
        "tracks": tracks,
    }


def fetch_playlist(raw_url, creds=None):
    """统一入口：解析链接并抓取最新歌单元数据与完整曲目表。"""
    platform, pid, resolved = parse_playlist_target(raw_url)
    sources_ck = ((creds or {}).get("sources") or {})
    if platform == "qq":
        res = _fetch_qq_playlist(pid, cookie=sources_ck.get("QQMusicClient", ""))
    elif platform == "netease":
        res = _fetch_netease_playlist(pid, cookie=sources_ck.get("NeteaseMusicClient", ""))
    elif platform == "kugou":
        res = _fetch_kugou_playlist(pid, cookie=sources_ck.get("KugouMusicClient", ""))
    else:
        raise ValueError(f"不支持的平台 {platform}")
    res["url"] = resolved
    return res


# ---------------------------------------------------------------------------
# 后台实时监控服务
# ---------------------------------------------------------------------------
class PlaylistMonitor:
    """持久化歌单订阅 + 定时/手动检查 + 新歌自动下载。"""

    def __init__(self, cache_dir, get_creds_fn, check_library_fn, download_track_fn):
        self.cache_dir = cache_dir
        self.state_file = os.path.join(cache_dir, "playlist-monitor.json")
        self._get_creds = get_creds_fn
        self._check_library = check_library_fn
        self._download_track = download_track_fn

        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = False
        self._force_ids = set()        # 用户点了「立即检查」的订阅 id（空串 "*" 表示全部）
        self._current_job = None
        self._thread = None
        self._state = self._load_state()

    # -- 持久化 -----------------------------------------------------------
    def _default_state(self):
        return {
            "config": {
                "interval_sec": 180,
                "sources": list(DEFAULT_SOURCES),
                "upgrade_quality": False,
            },
            "playlists": [],
            "events": [],
        }

    def _load_state(self):
        st = self._default_state()
        try:
            with open(self.state_file, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            if isinstance(obj, dict):
                cfg = obj.get("config") or {}
                st["config"]["interval_sec"] = max(30, min(7200, int(cfg.get("interval_sec") or 180)))
                srcs = [str(s) for s in (cfg.get("sources") or DEFAULT_SOURCES) if str(s).strip()]
                st["config"]["sources"] = srcs or list(DEFAULT_SOURCES)
                st["config"]["upgrade_quality"] = bool(cfg.get("upgrade_quality", False))
                if isinstance(obj.get("playlists"), list):
                    st["playlists"] = obj["playlists"]
                if isinstance(obj.get("events"), list):
                    st["events"] = obj["events"][:MAX_EVENTS]
        except Exception:                                # noqa: BLE001
            pass
        return st

    def _save_state_locked(self):
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception:                                # noqa: BLE001
            pass

    def _push_event(self, playlist_name, title, artist, status, detail=""):
        evt = {
            "ts": int(time.time()),
            "playlist_name": playlist_name,
            "title": title,
            "artist": artist,
            "status": status,       # new | done | skipped | fail
            "detail": detail,
        }
        with self._lock:
            self._state["events"].insert(0, evt)
            del self._state["events"][MAX_EVENTS:]
            self._save_state_locked()

    # -- 生命周期 ---------------------------------------------------------
    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="playlist-monitor"
            )
            self._thread.start()

    def stop(self):
        self._stop = True
        self._wake.set()

    # -- 外部查询 / 管理接口 ----------------------------------------------
    def status_payload(self):
        with self._lock:
            cfg = dict(self._state["config"])
            pls = []
            for p in self._state["playlists"]:
                item = {k: v for k, v in p.items() if k not in ("known_keys", "retry_counts")}
                item["known_count"] = len(p.get("known_keys") or [])
                item["platform_label"] = PLATFORM_LABELS.get(p.get("platform"), p.get("platform"))
                pls.append(item)
            return {
                "config": cfg,
                "playlists": pls,
                "events": list(self._state["events"][:40]),
                "current_job": dict(self._current_job) if self._current_job else None,
                "active_count": sum(1 for p in pls if p.get("enabled")),
            }

    def update_config(self, patch):
        patch = patch or {}
        with self._lock:
            cfg = self._state["config"]
            if "interval_sec" in patch:
                try:
                    cfg["interval_sec"] = max(30, min(7200, int(patch["interval_sec"])))
                except (TypeError, ValueError):
                    pass
            if "sources" in patch and isinstance(patch["sources"], list):
                srcs = [str(s).strip() for s in patch["sources"] if str(s).strip()]
                if srcs:
                    cfg["sources"] = srcs
            if "upgrade_quality" in patch:
                cfg["upgrade_quality"] = bool(patch["upgrade_quality"])
            self._save_state_locked()
        self._wake.set()
        return self.status_payload()

    def add_playlist(self, raw_url, sync_existing=False):
        """添加（或覆盖刷新）一个歌单订阅。立即拉取一次做有效性校验。"""
        info = fetch_playlist(raw_url, creds=self._get_creds())
        sub_id = "pl_" + hashlib.sha1(
            f"{info['platform']}:{info['playlist_id']}".encode("utf-8")
        ).hexdigest()[:10]
        all_keys = [t["key"] for t in info["tracks"]]
        now = int(time.time())

        with self._lock:
            existing = next((p for p in self._state["playlists"] if p["id"] == sub_id), None)
            if existing is not None:
                existing["url"] = info["url"]
                existing["name"] = info["name"]
                existing["cover_url"] = info["cover_url"]
                existing["track_count"] = len(all_keys)
                existing["enabled"] = True
                existing["last_error"] = ""
                if sync_existing:
                    existing["known_keys"] = []
                    existing["retry_counts"] = {}
            else:
                entry = {
                    "id": sub_id,
                    "platform": info["platform"],
                    "playlist_id": info["playlist_id"],
                    "url": info["url"],
                    "name": info["name"],
                    "cover_url": info["cover_url"],
                    "enabled": True,
                    "added_at": now,
                    "last_checked_at": now if not sync_existing else 0,
                    "last_new_at": 0,
                    "last_error": "",
                    "track_count": len(all_keys),
                    "downloaded_count": 0,
                    # 默认「仅追新」：当前歌单里的既有曲目全部纳入基线，只自动下载此后新加进歌单的歌
                    "known_keys": [] if sync_existing else all_keys,
                    "retry_counts": {},
                }
                self._state["playlists"].insert(0, entry)
            self._save_state_locked()

        if sync_existing and all_keys:
            self.trigger_check(sub_id)
        return self.status_payload()

    def set_enabled(self, sub_id, enabled):
        with self._lock:
            p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
            if p is None:
                raise KeyError("未找到该歌单订阅")
            p["enabled"] = bool(enabled)
            self._save_state_locked()
        if enabled:
            self._wake.set()
        return self.status_payload()

    def remove_playlist(self, sub_id):
        with self._lock:
            before = len(self._state["playlists"])
            self._state["playlists"] = [x for x in self._state["playlists"] if x["id"] != sub_id]
            if len(self._state["playlists"]) != before:
                self._save_state_locked()
        return self.status_payload()

    def clear_events(self):
        with self._lock:
            self._state["events"] = []
            self._save_state_locked()
        return self.status_payload()

    def trigger_check(self, sub_id=None):
        with self._lock:
            self._force_ids.add(sub_id or "*")
        self.start()
        self._wake.set()
        return self.status_payload()

    # -- 内部轮询与自动下载 -----------------------------------------------
    def _is_sub_active(self, sub_id):
        with self._lock:
            p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
            return bool(p and p.get("enabled")) and not self._stop

    def _mark_track_known(self, sub_id, track_key, inc_downloaded=False):
        with self._lock:
            p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
            if p is None:
                return
            known = p.setdefault("known_keys", [])
            if track_key not in known:
                known.append(track_key)
            (p.get("retry_counts") or {}).pop(track_key, None)
            if inc_downloaded:
                p["downloaded_count"] = int(p.get("downloaded_count") or 0) + 1
                p["last_new_at"] = int(time.time())
            self._save_state_locked()

    def _record_track_failure(self, sub_id, track_key):
        """记录单曲下载失败次数；累计达上限则标为已处理，防止死循环反复刷源。"""
        with self._lock:
            p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
            if p is None:
                return 0
            rc = p.setdefault("retry_counts", {})
            n = int(rc.get(track_key) or 0) + 1
            if n >= MAX_RETRIES:
                rc.pop(track_key, None)
                known = p.setdefault("known_keys", [])
                if track_key not in known:
                    known.append(track_key)
            else:
                rc[track_key] = n
            self._save_state_locked()
            return n

    def _check_one_playlist(self, sub_snapshot, cfg):
        sub_id = sub_snapshot["id"]
        if not self._is_sub_active(sub_id):
            return
        self._current_job = {
            "phase": "checking",
            "playlist_id": sub_id,
            "playlist_name": sub_snapshot.get("name") or "",
            "title": "",
            "artist": "",
            "started_at": int(time.time()),
        }
        try:
            info = fetch_playlist(sub_snapshot["url"], creds=self._get_creds())
        except Exception as exc:                         # noqa: BLE001
            with self._lock:
                p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
                if p is not None:
                    p["last_checked_at"] = int(time.time())
                    p["last_error"] = str(exc)[:140]
                    self._save_state_locked()
            return

        with self._lock:
            p = next((x for x in self._state["playlists"] if x["id"] == sub_id), None)
            if p is None:
                return
            p["name"] = info["name"] or p["name"]
            p["cover_url"] = info["cover_url"] or p.get("cover_url", "")
            p["track_count"] = len(info["tracks"])
            p["last_checked_at"] = int(time.time())
            p["last_error"] = ""
            known_set = set(p.get("known_keys") or [])
            self._save_state_locked()

        new_tracks = [t for t in info["tracks"] if t["key"] not in known_set]
        if not new_tracks:
            return

        pl_name = info["name"]
        sources = list(cfg.get("sources") or DEFAULT_SOURCES)
        upgrade_q = bool(cfg.get("upgrade_quality", False))

        for t in new_tracks:
            if not self._is_sub_active(sub_id):
                break
            t_key = t["key"]
            title = t["title"]
            artist = t.get("artist") or ""

            # 1) 搜索前快速查重：曲库已有同版本（且不需要无损升级）直接毫秒级跳过
            try:
                skip_pre, skip_reason = self._check_library(t, upgrade_q)
            except Exception:                            # noqa: BLE001
                skip_pre, skip_reason = False, ""
            if skip_pre:
                self._mark_track_known(sub_id, t_key, inc_downloaded=False)
                self._push_event(pl_name, title, artist, "skipped", skip_reason or "已在曲库")
                continue

            # 2) 执行最高音质搜索与自动下载
            self._current_job = {
                "phase": "downloading",
                "playlist_id": sub_id,
                "playlist_name": pl_name,
                "title": title,
                "artist": artist,
                "started_at": int(time.time()),
            }
            try:
                outcome = self._download_track(t, sources, upgrade_q)
            except Exception as exc:                     # noqa: BLE001
                outcome = {"status": "fail", "detail": f"{type(exc).__name__}: {exc}"}

            st = outcome.get("status")
            detail = outcome.get("detail") or ""
            if st == "done":
                self._mark_track_known(sub_id, t_key, inc_downloaded=True)
                self._push_event(pl_name, title, artist, "done", detail)
            elif st == "skipped":
                self._mark_track_known(sub_id, t_key, inc_downloaded=False)
                self._push_event(pl_name, title, artist, "skipped", detail or "已在曲库")
            else:
                tries = self._record_track_failure(sub_id, t_key)
                suffix = f"（第 {tries}/{MAX_RETRIES} 次）" if tries < MAX_RETRIES else "（已停试）"
                self._push_event(pl_name, title, artist, "fail", (detail or "下载失败") + suffix)

    def _loop(self):
        while not self._stop:
            with self._lock:
                cfg = dict(self._state["config"])
                forced = set(self._force_ids)
                self._force_ids.clear()
                subs = [dict(p) for p in self._state["playlists"]]

            now = time.time()
            interval = max(30, int(cfg.get("interval_sec") or 180))
            due = []
            for p in subs:
                if "*" in forced or p["id"] in forced:
                    if p.get("enabled") or p["id"] in forced:
                        due.append(p)
                elif p.get("enabled"):
                    last = float(p.get("last_checked_at") or 0)
                    if (now - last) >= interval:
                        due.append(p)

            for p in due:
                if self._stop:
                    break
                try:
                    self._check_one_playlist(p, cfg)
                finally:
                    self._current_job = None

            # 计算下次唤醒等待秒数
            with self._lock:
                if self._force_ids:
                    wait_s = 0.05
                else:
                    interval2 = max(30, int(self._state["config"].get("interval_sec") or 180))
                    enabled_subs = [p for p in self._state["playlists"] if p.get("enabled")]
                    if not enabled_subs:
                        wait_s = 15.0
                    else:
                        next_due = min(
                            float(p.get("last_checked_at") or 0) + interval2
                            for p in enabled_subs
                        )
                        wait_s = max(1.0, min(15.0, next_due - time.time()))

            self._wake.wait(timeout=wait_s)
            self._wake.clear()

#!/usr/bin/env python3
"""
MusicDL Web 后端 — 标准库实现（无第三方 Web 框架依赖）。

功能：
  GET  /                  -> 前端页面 (static/index.html)
  GET  /static/*          -> 静态资源
  GET  /api/health        -> 后端与 musicdl 依赖状态
  GET  /api/sources       -> 可用音乐来源列表（动态探测需凭证的来源）
  GET  /api/stream?id=    -> 音频代理（供在线试听，转发 Range）
  GET  /api/cover?id=     -> 封面代理（搜索结果封面，防防盗链）
  GET  /api/cookies       -> 凭证配置 + 当前缺凭证的来源
  POST /api/cookies       -> 保存凭证并重新探测可用性
  POST /api/search        -> 搜索（聚合多平台，一次性返回）
  POST /api/search/stream -> 搜索（NDJSON 流式返回运行过程 + 结果）
  POST /api/download      -> 下载指定结果
  POST /api/download/stream -> 下载（NDJSON 流式返回字节进度 + 日志）

设计：musicdl 依赖缺失时优雅降级——页面/来源列表仍可用，搜索与下载返回
明确错误，便于本地与镜像内快速判断问题。
"""
import gzip
import hashlib
import itertools
import json
import mimetypes
import os
import queue
import re
import shutil
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait, FIRST_COMPLETED
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(ROOT, "static")
REPO_ROOT = os.path.dirname(ROOT)                      # musicdl-docker-build
MUSICDL_DIR = os.path.join(REPO_ROOT, "musicdl")       # 源码树
OUTPUT_DIR = os.environ.get("MUSICDL_OUTPUT", os.path.join(REPO_ROOT, "downloads"))
CACHE_DIR = os.environ.get("MUSICDL_CACHE",
                           os.path.join(os.path.expanduser("~"), ".cache", "musicdl-web"))
# musicdl 搜索/下载临时目录放在缓存里，避免搜索阶段就在下载目录里建平台子文件夹或写 .pkl
WORK_DIR = os.path.join(CACHE_DIR, "work")
HOST = os.environ.get("MUSICDL_HOST", "0.0.0.0")
PORT = int(os.environ.get("MUSICDL_PORT", "8000"))
# 搜索总时限（秒）：个别来源会卡住不返回，没有上限的话整个搜索永远结束不了。
# 到点后把还没回来的来源标记为超时，照样把已拿到的结果返回。
SEARCH_TIMEOUT = float(os.environ.get("MUSICDL_SEARCH_TIMEOUT", "180"))
# 网易云要逐个试很多第三方解析接口，常常 80s+ 才回结果；单独给它更长的等待时间。
NETEASE_SEARCH_TIMEOUT = float(os.environ.get("MUSICDL_NETEASE_SEARCH_TIMEOUT", "300"))


def _search_timeout_for(source, base):
    """单源搜索等待上限：网易云用 NETEASE_SEARCH_TIMEOUT，其它源沿用 base。"""
    if source == "NeteaseMusicClient":
        return max(base, NETEASE_SEARCH_TIMEOUT)
    return base

# ---------------------------------------------------------------------------
# 重定向 musicdl 的日志目录（必须在导入 musicdl 之前）
# ---------------------------------------------------------------------------
# musicdl 的 LoggerHandle 在 import 阶段就会往「用户日志目录」写文件
# （Windows 走 Known Folder API，落到 %LOCALAPPDATA%\zcjin\musicdl\Logs）。
# 这带来两个问题：一是不受 MUSICDL_CACHE 控制、在系统目录留文件；
# 二是部分受限环境该路径不可写，会让 musicdl 直接导入失败。
# musicdl 用的是 `from platformdirs import user_log_dir`，所以在它 import 之前
# 替换 platformdirs.user_log_dir 即可生效（改环境变量在 Windows 上无效，
# 因为 platformdirs 走的是 Known Folder API）。
try:
    import platformdirs

    _MUSICDL_LOG_DIR = os.path.join(CACHE_DIR, "musicdl-logs")
    os.makedirs(_MUSICDL_LOG_DIR, exist_ok=True)
    platformdirs.user_log_dir = lambda *a, **k: _MUSICDL_LOG_DIR
except Exception:  # noqa: BLE001
    pass

# ---------------------------------------------------------------------------
# musicdl 可选加载
# ---------------------------------------------------------------------------
MUSICDL_AVAILABLE = False
MUSICDL_IMPORT_ERROR = ""
_musicdl = None
try:
    sys.path.insert(0, MUSICDL_DIR)
    from musicdl import musicdl as _musicdl
    MUSICDL_AVAILABLE = True
except Exception as exc:  # noqa: BLE001
    MUSICDL_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# musicdl 运行期加速与熔断补丁（不改动 site-packages 源码）
# ---------------------------------------------------------------------------
_PARSER_STATS_LOCK = threading.Lock()
_PARSER_STATS = {}  # (source, fn_name) -> {"ok": int, "consec_fail": int, "cooldown_until": float, "avg_s": float}
_PARSER_COOLDOWN_SEC = 600.0


def _install_musicdl_accelerators():
    """修复上游 QQ 未签名搜索返回 code=2001 空结果，并为三大源第三方解析器加自适应胜者优先 + 死链熔断。

    背景：musicdl 的 QQ/网易云/酷狗每个搜索候选会按固定顺序串行请求 11~30 个第三方解析接口；
    一旦排在前面的几个接口失效（401/403/502 或海外节点连接超时 10~20s），每首歌都会重复白等百秒以上，
    在歌单批量下载时直接引发大面积超时。通过进程内健康度表：
      1) 成功返回有效音频直链的接口自动置顶，后续曲目秒级命中；
      2) 连续 2 次报错/超时的死链熔断冷却 10 分钟（若全部冷却则每次探活 1 个最早冷却接口自动恢复）。
    """
    if not MUSICDL_AVAILABLE:
        return
    try:
        import copy as _copy
        from musicdl.modules.sources.qq import QQMusicClient
        from musicdl.modules.sources.netease import NeteaseMusicClient
        from musicdl.modules.sources.kugou import KugouMusicClient
        from musicdl.modules.utils.qqutils import QQMusicClientUtils, Credential, SongFileType
        from musicdl.modules.utils.neteaseutils import DEFAULT_COOKIES as _NE_DEFAULT_COOKIES, MUSIC_QUALITIES as _NE_QUALITIES
        from musicdl.modules.utils import SongInfo, AudioLinkTester
    except Exception:  # noqa: BLE001
        return

    if getattr(QQMusicClient, "_musicdl_web_patched", False):
        return
    QQMusicClient._musicdl_web_patched = True

    # 1) QQ 音乐搜索接口必须走签名端点 musics.fcg?sign=...（未签名 musicu.fcg 现返回 code=2001 无结果）
    def _qq_signed_constructsearchurls(self, keyword, rule=None, request_overrides=None):
        rule, request_overrides = rule or {}, request_overrides or {}
        default_rule = {
            "searchid": QQMusicClientUtils.randomsearchid(),
            "query": keyword,
            "search_type": 0,
            "num_per_page": self.search_size_per_page,
            "page_num": 1,
            "highlight": 1,
            "grp": 1,
        }
        default_rule.update(rule)
        search_urls, page_size, count = [], self.search_size_per_page, 0
        cred = Credential().fromcookiesdict(self.default_cookies or request_overrides.get("cookies", {}))
        while self.search_size_per_source > count:
            page_rule = _copy.deepcopy(default_rule)
            page_rule["num_per_page"] = page_size
            page_rule["page_num"] = int(count // page_size) + 1
            payload = QQMusicClientUtils.buildrequestdata(
                params=page_rule,
                module="music.search.SearchCgiService",
                method="DoSearchForQQMusicMobile",
                credential=cred,
            )
            search_urls.append({
                "url": QQMusicClientUtils.enc_endpoint,
                "data": json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                "params": {"sign": QQMusicClientUtils.sign(payload)},
                "page_no": int(count // page_size) + 1,
            })
            count += page_size
        return search_urls

    QQMusicClient._constructsearchurls = _qq_signed_constructsearchurls

    # 2) 未配置 QQ VIP Cookie 时，_parsewithofficialapiv1 无需轮询全部 10 档会员音质（省去 40s 空跑）
    _orig_qq_official = QQMusicClient._parsewithofficialapiv1

    def _qq_fast_official(self, search_result, song_info_flac=None, lossless_quality_is_sufficient=True,
                          lossless_quality_definitions=("flac", "ogg"), request_overrides=None):
        req_ov = request_overrides or {}
        has_ck = bool(self.default_cookies or req_ov.get("cookies"))
        if has_ck:
            return _orig_qq_official(
                self, search_result=search_result, song_info_flac=song_info_flac,
                lossless_quality_is_sufficient=lossless_quality_is_sufficient,
                lossless_quality_definitions=lossless_quality_definitions,
                request_overrides=req_ov,
            )
        if song_info_flac is not None and getattr(song_info_flac, "with_valid_download_url", False):
            return song_info_flac
        # 无 Cookie 时仅快速尝试最低两档公开试听/标准音质，避免 10 档全试耗时 40s+
        orig_qualities = SongFileType.SORTED_QUALITIES.value
        try:
            return _orig_qq_official(
                self, search_result=search_result, song_info_flac=song_info_flac,
                lossless_quality_is_sufficient=True,
                lossless_quality_definitions=lossless_quality_definitions,
                request_overrides=req_ov,
            ) if len(orig_qualities) <= 2 else SongInfo(source=self.source)
        except Exception:  # noqa: BLE001
            return song_info_flac or SongInfo(source=self.source)

    QQMusicClient._parsewithofficialapiv1 = _qq_fast_official

    # 3) 三大源第三方解析接口自适应排序 + 死链冷却熔断
    parser_chains = {
        (QQMusicClient, "QQMusicClient"): (
            lambda self, ro: bool(self.default_cookies or ro.get("cookies")),
            lambda self, sr: SongInfo(source=self.source, raw_data={"search": sr, "download": {}, "lyric": {}}),
            [
                "_parsewithcyapi", "_parsewithvkeysapi", "_parsewithxcvtsapi",
                "_parsewithyutangxiaowuapi", "_parsewithqqovoapi", "_parsewithnkiapi",
                "_parsewithhk0ccapi", "_parsewithmikusapi", "_parsewithxunhuisiapi",
                "_parsewithlzmhhhapi", "_parsewithxianyuwapi", "_parsewithlpzapi",
                "_parsewithchkszapi", "_parsewithtangapi", "_parsewithlxmusicapi",
            ],
        ),
        (NeteaseMusicClient, "NeteaseMusicClient"): (
            lambda self, ro: bool((ck := (self.default_cookies or ro.get("cookies"))) and ck != _NE_DEFAULT_COOKIES),
            lambda self, sr: SongInfo(source=self.source, raw_data={"search": sr, "download": {}, "lyric": {}, "quality": _NE_QUALITIES[-1]}),
            [
                "_parsewithbileizhenapi", "_parsewithhaitangwapi", "_parsewithgdstudioapi",
                "_parsewithtmetuapi", "_parsewithxuanluogeapi", "_parsewithkangqiovoapi",
                "_parsewithznnuapi", "_parsewithxiaoqinapi", "_parsewithvincentzyu233api",
                "_parsewithjfjtapi", "_parsewithxunjinluapi", "_parsewithbugpkapi",
                "_parsewithxingmianapi", "_parsewithrrvennapi", "_parsewithguyueiapi",
                "_parsewithcunyuapi", "_parsewithnanorockyapi", "_parsewithyutangxiaowuapi",
                "_parsewithcocodownloaderapi", "_parsewithffapi", "_parsewithqjqqapi",
                "_parsewithbyfunsapi", "_parsewithxiaotapi", "_parsewithxcvtsapi",
                "_parsewithxianyuwapi", "_parsewithlzmhhhapi", "_parsewithchkszapi",
                "_parsewithrxtoolapi", "_parsewithceseetapi", "_parsewithmanshuoapi",
            ],
        ),
        (KugouMusicClient, "KugouMusicClient"): (
            lambda self, ro: bool(self.default_cookies or ro.get("cookies")),
            lambda self, sr: SongInfo(source=self.source, raw_data={"search": sr, "download": {}, "lyric": {}}),
            [
                "_parsewithhaitangwapi", "_parsewithbakaapi", "_parsewithcocodownloaderapi",
                "_parsewith90svipapi", "_parsewithtomapi", "_parsewithjbsouapi",
                "_parsewithqqovoapi", "_parsewithlzmhhhapi", "_parsewithxianyuwapi",
                "_parsewith317akapi", "_parsewithchkszapi",
            ],
        ),
    }

    def _make_smart_thirdparty(src_name, has_cookie_fn, empty_fn, method_names):
        def _smart_parse(self, search_result, request_overrides=None):
            ro = request_overrides or {}
            if has_cookie_fn(self, ro):
                return empty_fn(self, search_result)
            now = time.monotonic()
            active_list = []
            cooled_list = []
            with _PARSER_STATS_LOCK:
                for order_idx, mname in enumerate(method_names):
                    if not hasattr(self, mname):
                        continue
                    st = _PARSER_STATS.get((src_name, mname))
                    if st and st["cooldown_until"] > now:
                        cooled_list.append((st["cooldown_until"], order_idx, mname))
                    else:
                        ok_cnt = st["ok"] if st else 0
                        cf = st["consec_fail"] if st else 0
                        avg_s = st["avg_s"] if st else 5.0
                        # 已验证成功过的接口按（成功优先、低耗时优先）排到最前；未试过的保持原优先级
                        tier = 0 if ok_cnt > 0 else 1
                        active_list.append(((tier, cf, round(avg_s, 1), order_idx), mname))
            active_list.sort(key=lambda x: x[0])
            run_names = [m for _, m in active_list]
            # 若所有接口都在冷却期，每次放行 1 个最早进入冷却的接口做自愈探活
            if not run_names and cooled_list:
                cooled_list.sort(key=lambda x: x[0])
                run_names = [cooled_list[0][2]]
            elif cooled_list and not any((_PARSER_STATS.get((src_name, m)) or {}).get("ok") for m in run_names):
                # 尚无任何成功接口且部分在冷却时，末尾追加 1 个最早冷却接口兜底
                cooled_list.sort(key=lambda x: x[0])
                run_names.append(cooled_list[0][2])

            last_song = empty_fn(self, search_result)
            for mname in run_names:
                fn = getattr(self, mname, None)
                if fn is None:
                    continue
                t0 = time.monotonic()
                ok_hit = False
                si = empty_fn(self, search_result)
                try:
                    si = fn(search_result, ro)
                    ok_hit = bool(
                        si is not None
                        and getattr(si, "with_valid_download_url", False)
                        and getattr(si, "ext", None) in AudioLinkTester.VALID_AUDIO_EXTS
                    )
                except Exception:  # noqa: BLE001
                    ok_hit = False
                dt = time.monotonic() - t0
                with _PARSER_STATS_LOCK:
                    st = _PARSER_STATS.setdefault(
                        (src_name, mname),
                        {"ok": 0, "consec_fail": 0, "cooldown_until": 0.0, "avg_s": dt},
                    )
                    st["avg_s"] = st["avg_s"] * 0.6 + dt * 0.4
                    if ok_hit:
                        st["ok"] += 1
                        st["consec_fail"] = 0
                        st["cooldown_until"] = 0.0
                    else:
                        st["consec_fail"] += 1
                        if st["consec_fail"] >= 2:
                            st["cooldown_until"] = time.monotonic() + _PARSER_COOLDOWN_SEC
                if ok_hit:
                    return si
                last_song = si if si is not None else last_song
            return last_song

        return _smart_parse

    for (cls, sname), (ck_fn, emp_fn, mnames) in parser_chains.items():
        cls._parsewiththirdpartapis = _make_smart_thirdparty(sname, ck_fn, emp_fn, mnames)


_install_musicdl_accelerators()

# 标签写入、同源刮削、AI 翻译、版本感知查重与歌单实时监控（与本文件同目录）
import dedup  # noqa: E402
import playlist  # noqa: E402
import playlist_watcher  # noqa: E402
import scraper  # noqa: E402
import tagger  # noqa: E402
import translator  # noqa: E402
import quality  # noqa: E402
import soulseek_source  # noqa: E402

# 歌单监控自动下载与手动下载的落盘互斥锁
_DOWNLOAD_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 凭证（Cookie）配置
# ---------------------------------------------------------------------------
# musicdl 的凭证通过「每个来源的 init cfg」注入，可用的键：
#   default_search_cookies / default_download_cookies / default_parse_cookies
#       —— 普通平台（TIDAL、Deezer、Qobuz、SoundCloud、网易云…）
#   quark_parser_config = {"cookies": "..."}
#       —— 夸克网盘系来源（FiveSong / Heishan / KKWS / Xiageba 硬性依赖，
#          另有十来个来源没它只能下 mp3）
# 三者都接受标准 Cookie 字符串（"k=v; k2=v2"），musicdl 内部用 cookies2dict 解析。
CREDENTIALS_FILE = os.path.join(CACHE_DIR, "credentials.json")
_CRED_LOCK = threading.Lock()


def _mask_secret(value):
    s = str(value or "")
    if not s:
        return ""
    return (s[:4] + "…" + s[-4:]) if len(s) > 8 else "已设置"


OFFICIAL_SOURCES = {
    "QQMusicClient": "qq_official",
    "NeteaseMusicClient": "netease_official",
    "KugouMusicClient": "kugou_official",
}


def _official_blank():
    return {k: {"enabled": False, "cookie": ""} for k in OFFICIAL_SOURCES.values()}


def _official_read(creds, key):
    oq = creds.get(key) if isinstance(creds.get(key), dict) else {}
    return {"enabled": bool(oq.get("enabled")), "cookie": str(oq.get("cookie") or "").strip()}


def load_credentials():
    """读取用户凭证。返回 {"quark", "sources", qq_official, netease_official, kugou_official}。"""
    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        if isinstance(obj, dict):
            data = {
                "quark": str(obj.get("quark") or "").strip(),
                "sources": {k: str(v).strip()
                            for k, v in (obj.get("sources") or {}).items() if str(v).strip()},
            }
            data.update({k: _official_read(obj, k) for k in OFFICIAL_SOURCES.values()})
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"quark": "", "sources": {}, **_official_blank()}


def official_active(source, creds=None):
    """官方解析真正可用：该来源开关打开且填了 Cookie。"""
    key = OFFICIAL_SOURCES.get(source)
    if not key:
        return False
    creds = creds if creds is not None else load_credentials()
    oq = creds.get(key) or {}
    return bool(oq.get("enabled") and oq.get("cookie"))


def qq_official_active(creds=None):
    """兼容旧调用：QQ 官方解析真正可用。"""
    return official_active("QQMusicClient", creds)


_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-@!$%&'*+^`|~]+$")


def _normalize_qq_cookie(raw_cookie):
    """兼容浏览器复制的 QQ 音乐 Cookie（uin=o12345 补纯数字 musicid，qm_keyst 补 qqmusic_key）。"""
    ck = str(raw_cookie or "").strip()
    if not ck:
        return ck
    pairs = {}
    for seg in ck.split(";"):
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            pairs[k] = v
    extras = []
    if not pairs.get("musicid"):
        raw_uin = pairs.get("uin") or pairs.get("p_uin") or pairs.get("wxuin") or ""
        digits = re.sub(r"^[^0-9]+", "", raw_uin)
        if digits.isdigit():
            extras.append(f"musicid={digits}")
    if not pairs.get("musickey") and not pairs.get("qqmusic_key"):
        keyst = pairs.get("qm_keyst") or ""
        if keyst:
            extras.append(f"qqmusic_key={keyst}")
    return (ck.rstrip("; ") + "; " + "; ".join(extras)) if extras else ck


def _extract_kugou_fields(pairs):
    """从原始酷狗网页版 Cookie（含嵌套 KuGoo=KugooID=...&t=...、kg_dfid、kg_mid 等）提取标准字段。"""
    merged = {}
    for k, v in (pairs or {}).items():
        merged[k] = v
        merged[k.lower()] = v
    # 解包酷狗网页版复合 Cookie：KuGoo=KugooID=123456&KugooPwd=...&t=xxxx（可能经过 URL 编码）
    raw_kg = pairs.get("KuGoo") or pairs.get("kugoo") or pairs.get("KUGOO") or ""
    if raw_kg:
        from urllib.parse import unquote as _unquote
        unq = _unquote(raw_kg) if ("%" in raw_kg) else raw_kg
        for seg in unq.split("&"):
            if "=" not in seg:
                continue
            sk, sv = seg.split("=", 1)
            sk, sv = sk.strip(), sv.strip()
            if sk and sv:
                merged.setdefault(sk, sv)
                merged.setdefault(sk.lower(), sv)
    token = (
        merged.get("token")
        or merged.get("t")
        or merged.get("access_token")
        or merged.get("kg_token")
        or ""
    ).strip()
    raw_uid = (
        merged.get("userid")
        or merged.get("KugooID")
        or merged.get("kugooid")
        or merged.get("kugou_id")
        or merged.get("uid")
        or ""
    ).strip()
    uid_digits = re.sub(r"\D", "", raw_uid)
    if uid_digits == "0":
        uid_digits = ""
    dfid = (merged.get("dfid") or merged.get("kg_dfid") or "").strip()
    mid = (merged.get("KUGOU_API_MID") or merged.get("kugou_api_mid") or merged.get("kg_mid") or merged.get("mid") or "").strip()
    return {"token": token, "userid": uid_digits, "dfid": dfid, "mid": mid}


def _normalize_kugou_cookie(raw_cookie):
    """兼容酷狗网页版原始 Cookie：自动拆解 KuGoo=KugooID=...&t=... 并补齐 token/userid/dfid/KUGOU_API_MID。"""
    ck = str(raw_cookie or "").strip()
    if not ck:
        return ck
    pairs = {}
    for seg in ck.split(";"):
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            pairs[k] = v
    info = _extract_kugou_fields(pairs)
    extras = []
    if info["token"] and not pairs.get("token"):
        extras.append(f"token={info['token']}")
    if info["userid"] and not re.sub(r"\D", "", pairs.get("userid", "")):
        extras.append(f"userid={info['userid']}")
    if info["dfid"] and not pairs.get("dfid"):
        extras.append(f"dfid={info['dfid']}")
    if info["mid"] and not pairs.get("KUGOU_API_MID"):
        extras.append(f"KUGOU_API_MID={info['mid']}")
    return (ck.rstrip("; ") + "; " + "; ".join(extras)) if extras else ck


def _parse_and_clean_cookie(raw_value, label="Cookie"):
    """校验并自动识别清洗原始浏览器 Cookie（单行 Cookie、Cookie-Editor JSON 数组/对象、
    DevTools Cookies 表格、多行请求头中的 Cookie 行、以及 & 连接的查询参数）。不合法抛 ValueError。
    """
    s = str(raw_value or "").strip()
    if not s:
        raise ValueError(f"{label} 不能为空")

    # 1) 剥离外层成对引号（部分工具复制会带引号）
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()

    # 2) 拦截纯网址（不包含有效认证查询参数的 URL）
    if re.match(r"^https?://", s, re.IGNORECASE):
        if "?" not in s:
            raise ValueError(f"{label} 格式不正确：不能填写网址，请粘贴 Cookie 键值对")
        qs_part = s.split("?", 1)[1].split("#", 1)[0]
        if not any(re.search(rf"(?:^|&){k}=[^&]+", qs_part, re.IGNORECASE)
                   for k in ("token", "userid", "KugooID", "MUSIC_U", "qm_keyst", "qqmusic_key")):
            raise ValueError(f"{label} 格式不正确：不能填写网址，请粘贴 Cookie 键值对")
        s = qs_part

    # 3) 支持 JSON（对象 dict 或 Cookie-Editor 导出的 [{name, value}, ...] 数组）
    if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
        try:
            obj = json.loads(s)
        except Exception as exc:
            raise ValueError(f"{label} JSON 解析失败：{exc}") from exc
        pairs = {}
        if isinstance(obj, dict):
            if not obj:
                raise ValueError(f"{label} JSON 必须是非空键值对象")
            for k, v in obj.items():
                ks = str(k or "").strip()
                vs = "" if v is None else str(v).strip()
                if not ks or not _COOKIE_NAME_RE.match(ks):
                    raise ValueError(f"{label} 包含非法字段名「{ks[:24]}」")
                pairs[ks] = vs
        elif isinstance(obj, list):
            for item in obj:
                if not isinstance(item, dict):
                    continue
                ks = str(item.get("name") or item.get("key") or "").strip()
                vs = "" if item.get("value") is None else str(item.get("value")).strip()
                if ks and _COOKIE_NAME_RE.match(ks):
                    pairs[ks] = vs
            if not pairs:
                raise ValueError(f"{label} JSON 数组中未识别到有效的 name/value Cookie 条目")
        else:
            raise ValueError(f"{label} JSON 格式不正确")
        if not any(bool(v) for v in pairs.values()):
            raise ValueError(f"{label} 字段值均为空")
        cleaned = "; ".join(f"{k}={v}" for k, v in pairs.items())
        return cleaned, pairs

    # 4) 多行内容自动识别：
    #    (a) 浏览器 DevTools -> Application -> Cookies 表格复制（Tab 分隔：name\tvalue\tdomain...）
    #    (b) 多行请求头中的 Cookie: ... 行（或 curl -H 'cookie: ...'）
    if "\n" in s or "\r" in s:
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", s) if ln.strip()]
        # 4a) 优先检查请求头里是否有显式 Cookie: 行或 curl -b/--cookie 参数
        cookie_hdr = None
        for ln in lines:
            m_hdr = re.match(r"^(?:-H\s+['\"]?)?cookie\s*:\s*(.+?)(?:['\"]?\s*\\?)?$", ln, re.IGNORECASE)
            if m_hdr:
                cookie_hdr = m_hdr.group(1).strip().strip("'\"")
                break
            m_cb = re.search(r"(?:^|\s)(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]", ln)
            if m_cb:
                cookie_hdr = m_cb.group(1).strip()
                break
        if cookie_hdr:
            s = cookie_hdr
        else:
            # 4b) 尝试按 DevTools Cookies 表格（Tab 分隔）解析
            tsv_pairs = {}
            for ln in lines:
                if "\t" not in ln:
                    continue
                cols = ln.split("\t")
                k = cols[0].strip()
                v = cols[1].strip() if len(cols) >= 2 else ""
                if k.lower() in ("name", "名称") and v.lower() in ("value", "值"):
                    continue
                if k and _COOKIE_NAME_RE.match(k):
                    tsv_pairs[k] = v
            if tsv_pairs and any(bool(v) for v in tsv_pairs.values()):
                cleaned = "; ".join(f"{k}={v}" for k, v in tsv_pairs.items())
                return cleaned, tsv_pairs
            raise ValueError(f"{label} 格式不正确：请粘贴单行 Cookie、DevTools Cookies 表格或含 Cookie: 的请求头")

    # 5) 剥离单行 Cookie: 前缀（含 curl -b / -H 'cookie: ...'）
    if re.match(r"^cookie\s*:\s*", s, re.IGNORECASE):
        s = re.sub(r"^cookie\s*:\s*", "", s, count=1, flags=re.IGNORECASE).strip()
    if not s:
        raise ValueError(f"{label} 不能为空")

    # 6) 单行 Tab 分隔（在 DevTools Application -> Cookies 只复制了一行，例如 KuGoo\tKugooID=...）
    if "\t" in s:
        cols = s.split("\t")
        k0 = cols[0].strip()
        v0 = cols[1].strip() if len(cols) >= 2 else ""
        if k0 and v0 and _COOKIE_NAME_RE.match(k0):
            return f"{k0}={v0}", {k0: v0}

    if "=" not in s and "%3d" in s.lower():
        from urllib.parse import unquote as _unquote
        unq = _unquote(s)
        if "=" in unq:
            s = unq

    if "=" not in s:
        raise ValueError(f"{label} 格式不正确：缺少 key=value 键值对")

    # 7) 兼容纯 & 连接的查询参数串（如从酷狗 gateway 请求复制的 token=xxx&userid=yyy&dfid=zzz）
    if ";" not in s and "&" in s and not re.match(r"^KuGoo\s*=", s, re.IGNORECASE):
        cand_parts = [p.strip() for p in s.split("&") if p.strip()]
        if len(cand_parts) >= 2 and all("=" in p and _COOKIE_NAME_RE.match(p.split("=", 1)[0].strip()) for p in cand_parts):
            pairs = {}
            for p in cand_parts:
                k, v = p.split("=", 1)
                pairs[k.strip()] = v.strip()
            if any(bool(v) for v in pairs.values()):
                cleaned = "; ".join(f"{k}={v}" for k, v in pairs.items())
                return cleaned, pairs

    pairs = {}
    for seg in s.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        if "=" not in seg:
            raise ValueError(f"{label} 格式不正确：片段「{seg[:24]}」缺少 = 号")
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or not _COOKIE_NAME_RE.match(k):
            raise ValueError(f"{label} 包含非法键名「{k[:24]}」")
        pairs[k] = v

    if not pairs or not any(bool(v) for v in pairs.values()):
        raise ValueError(f"{label} 未包含任何有效键值")
    cleaned = "; ".join(f"{k}={v}" for k, v in pairs.items())
    return cleaned, pairs


def _has_any_credentials(data):
    if not isinstance(data, dict):
        return False
    if str(data.get("quark") or "").strip():
        return True
    if any(str(v or "").strip() for v in (data.get("sources") or {}).values()):
        return True
    for key in OFFICIAL_SOURCES.values():
        oq = data.get(key) or {}
        if oq.get("enabled") or str(oq.get("cookie") or "").strip():
            return True
    return False


def validate_and_build_credentials(obj):
    """严格校验凭证配置。任何一项配置不正确均拒绝保存，返回 (candidate_data, field_errors_dict)。"""
    obj = obj if isinstance(obj, dict) else {}
    old = load_credentials()
    if obj.get("clear"):
        return {"quark": "", "sources": {}, **_official_blank()}, {}

    field_errors = {}
    sources = dict(old.get("sources") or {})
    incoming_sources = obj.get("sources") if isinstance(obj.get("sources"), dict) else {}
    for src, raw_val in incoming_sources.items():
        s = str(raw_val or "").strip()
        if not s:
            continue
        if src not in SOURCES:
            field_errors[src] = f"未知来源：{src}"
            continue
        try:
            cleaned, pairs = _parse_and_clean_cookie(s, label=f"{src} Cookie")
        except ValueError as exc:
            field_errors[src] = str(exc)
            continue
        if src == "TIDALMusicClient":
            req_tidal = ("access_token", "refresh_token", "user_id", "country_code", "client_id", "client_secret")
            missing_tidal = [k for k in req_tidal if not pairs.get(k)]
            if missing_tidal:
                field_errors[src] = f"TIDAL 凭证缺少必填字段：{', '.join(missing_tidal)}"
                continue
        # 试构造客户端，确认凭证满足该来源的初始化断言（如 TIDAL SessionStorage）
        if MUSICDL_AVAILABLE:
            try:
                test_cfg = {
                    "work_dir": WORK_DIR,
                    "default_search_cookies": cleaned,
                    "default_download_cookies": cleaned,
                    "default_parse_cookies": cleaned,
                }
                _musicdl.MusicClient(music_sources=[src], init_music_clients_cfg={src: test_cfg})
            except Exception as exc:  # noqa: BLE001
                field_errors[src] = f"{src} 凭证无效：{_short_reason(exc)}"
                continue
        sources[src] = cleaned

    quark_val = old.get("quark", "")
    if "quark" in obj and str(obj.get("quark") or "").strip():
        try:
            cleaned_q, q_pairs = _parse_and_clean_cookie(obj.get("quark"), label="夸克网盘 Cookie")
            if not any(len(q_pairs.get(k, "")) >= 8 for k in ("__puus", "__pus")):
                field_errors["quark"] = "夸克网盘 Cookie 缺少核心登录字段 __puus / __pus"
            else:
                quark_val = cleaned_q
        except ValueError as exc:
            field_errors["quark"] = str(exc)

    data = {"quark": quark_val, "sources": sources}

    def _check_kugou(p):
        info = _extract_kugou_fields(p)
        return len(info["token"]) >= 8 and bool(info["userid"])

    def _kugou_missing_hint(p):
        info = _extract_kugou_fields(p)
        if info["userid"] and len(info["token"]) < 8:
            return "已识别到酷狗账号 ID，但缺少登录令牌 t / token（请重新登录 kugou.com 或从含 KuGoo / gateway.kugou.com 的请求复制）"
        if info["token"] and not info["userid"]:
            return "已识别到令牌，但缺少酷狗账号 userid / KugooID"
        if any(k in p for k in ("kg_mid", "kg_dfid", "kg_dfid_collect")):
            return "该 Cookie 仅含设备追踪字段（kg_mid/kg_dfid），不含登录态（KuGoo / t / token / userid）；请确认已登录并复制包含 KuGoo 字段的整段 Cookie"
        return "需包含登录态（网页版 KuGoo=... 或 token/t 与 userid/KugooID）"

    official_rules = {
        "qq_official": ("QQ 音乐", lambda p: (
            any(re.sub(r"\D", "", p.get(k, "")).isdigit() and len(re.sub(r"\D", "", p.get(k, ""))) >= 5
                for k in ("musicid", "uin", "p_uin", "wxuin", "str_musicid"))
            and any(len(p.get(k, "")) >= 8
                    for k in ("qm_keyst", "qqmusic_key", "musickey", "psrf_qqaccess_token", "wxrefresh_token"))
        ), lambda _p: "需包含登录账号 uin/musicid 与密钥 qm_keyst/qqmusic_key"),
        "netease_official": ("网易云音乐", lambda p: len(p.get("MUSIC_U", "")) >= 16,
                             lambda _p: "缺少登录字段 MUSIC_U（请确认已登录网页版）"),
        "kugou_official": ("酷狗音乐", _check_kugou, _kugou_missing_hint),
    }

    for key in OFFICIAL_SOURCES.values():
        inc = obj.get(key) if isinstance(obj.get(key), dict) else {}
        prev = old.get(key) or {}
        enabled = bool(inc["enabled"]) if "enabled" in inc else bool(prev.get("enabled"))
        typed_ck = str(inc.get("cookie") or "").strip() if "cookie" in inc else ""
        eff_ck = typed_ck if typed_ck else str(prev.get("cookie") or "").strip()
        label, checker, hint_fn = official_rules[key]

        if typed_ck:
            try:
                cleaned_ck, pairs = _parse_and_clean_cookie(typed_ck, label=f"{label} Cookie")
                if not checker(pairs):
                    field_errors[key] = f"{label} Cookie 未正确配置：{hint_fn(pairs)}"
                else:
                    if key == "qq_official":
                        eff_ck = _normalize_qq_cookie(cleaned_ck)
                    elif key == "kugou_official":
                        eff_ck = _normalize_kugou_cookie(cleaned_ck)
                    else:
                        eff_ck = cleaned_ck
            except ValueError as exc:
                field_errors[key] = str(exc)
        elif enabled:
            if not eff_ck:
                field_errors[key] = f"开启{label}官方解析前，请先填写有效的会员 Cookie"
            else:
                try:
                    _, pairs = _parse_and_clean_cookie(eff_ck, label=f"{label} Cookie")
                    if not checker(pairs):
                        field_errors[key] = f"已保存的 {label} Cookie 不完整：{hint_fn(pairs)}"
                except ValueError as exc:
                    field_errors[key] = str(exc)

        data[key] = {"enabled": enabled, "cookie": eff_ck}

    if not field_errors and not _has_any_credentials(data) and not _has_any_credentials(old):
        field_errors["_form"] = "未填写任何有效凭证配置，无法保存"

    return data, field_errors


def save_credentials(obj, prevalidated_data=None):
    """保存已通过校验的凭证，并让探测与客户端缓存失效。"""
    global _UNAVAILABLE_CACHE
    if prevalidated_data is not None:
        data = prevalidated_data
    else:
        data, errs = validate_and_build_credentials(obj)
        if errs:
            first_msg = next(iter(errs.values()))
            raise ValueError(first_msg)
    with _CRED_LOCK:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CREDENTIALS_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    _UNAVAILABLE_CACHE = None          # 可用性可能变了
    with CLIENT_CACHE_LOCK:
        CLIENT_CACHE.clear()           # 旧客户端带着旧凭证，必须重建
    try:                               # 磁盘探测缓存也要作废
        os.remove(_probe_cache_path())
    except OSError:
        pass
    return data


def _source_cfg(source, creds=None, work_dir=None, qq_official=False, search_size=None):
    """构造单个来源的 init cfg：work_dir + 用户填写的凭证。

    qq_official=True 且该来源官方开关+Cookie 都具备时，客户端改用官方 Cookie：
    musicdl 检测到 Cookie 就走官方接口，不再回退第三方解析。
    """
    creds = creds if creds is not None else load_credentials()
    target_work = work_dir or WORK_DIR
    try:
        os.makedirs(target_work, exist_ok=True)
    except OSError:
        pass
    cfg = {"work_dir": target_work}
    if search_size is not None and int(search_size) > 0:
        cfg["search_size_per_source"] = int(search_size)
        cfg["search_size_per_page"] = int(search_size)
    ck = (creds.get("sources") or {}).get(source)
    if qq_official and official_active(source, creds):
        ck = (creds.get(OFFICIAL_SOURCES[source]) or {}).get("cookie")
    if ck:
        if source == "QQMusicClient":
            ck = _normalize_qq_cookie(ck)
        elif source == "KugouMusicClient":
            ck = _normalize_kugou_cookie(ck)
        cfg["default_search_cookies"] = ck
        cfg["default_download_cookies"] = ck
        cfg["default_parse_cookies"] = ck
    q = creds.get("quark")
    if q:
        # 传给所有来源：不用夸克的会忽略它（base 客户端统一有这个属性）
        cfg["quark_parser_config"] = {"cookies": q}
    return cfg


def _credential_hint(reason):
    """把 musicdl 的原始英文异常压成一行短提示（完整异常仍放在 title 里）。"""
    r = reason or ""
    for key, text in (
        ("quark_parser_config", "需要夸克网盘 Cookie"),
        ("SessionStorage", "会话字段格式不对"),
        ("cookies are not configured", "需要该平台登录 Cookie"),
        ("should be configured", "需要该平台登录 Cookie"),
        ("is not configured", "需要额外凭证"),
    ):
        if key in r:
            return text
    return "需要额外凭证"


_QUARK_SOURCE_CACHE = {}
_QUARK_SCOPE = None


def _source_uses_quark(source):
    """该来源是否靠 quark_parser_config 取下载地址（歌曲存放在夸克网盘）。

    结果与 musicdl 版本绑定、运行期不会变，所以必须缓存：
    inspect.getsource() 要逐个读文件并分词，57 个来源累计约 230ms；
    而凭证页每次打开都会用到，不缓存会让界面切过去先空一下再弹内容。
    """
    cached = _QUARK_SOURCE_CACHE.get(source)
    if cached is not None:
        return cached
    try:
        mod = _musicdl.MusicClientBuilder.REGISTERED_MODULES.get(source)
        if mod is None:
            result = False
        else:
            import inspect
            result = "quark_parser_config" in inspect.getsource(mod)
    except Exception:  # noqa: BLE001
        result = False
    _QUARK_SOURCE_CACHE[source] = result
    return result


def _quark_scope():
    """受夸克 Cookie 影响的来源总数（算一次就够）。"""
    global _QUARK_SCOPE
    if _QUARK_SCOPE is None:
        _QUARK_SCOPE = len([s for s in SOURCES if _source_uses_quark(s)])
    return _QUARK_SCOPE


def credentials_payload():
    """给前端的凭证页数据。

    按「需要什么凭证」分成两组：
      quark_slots —— 靠夸克网盘 Cookie 的来源（共用一个输入框，所以只列名字）
      slots       —— 各平台独立凭证（各自一个输入框）
    """
    creds = load_credentials()
    unavail = discover_unavailable()
    quark_slots, slots = [], []
    for n in SOURCES:
        if n not in unavail:
            continue
        val = (creds.get("sources") or {}).get(n, "")
        item = {"name": n,
                "reason": unavail[n],
                "hint": _credential_hint(unavail[n]),
                "value": _mask_secret(val),
                "value_set": bool(val)}
        (quark_slots if "quark_parser_config" in unavail[n] else slots).append(item)
    payload = {
        "quark": _mask_secret(creds.get("quark", "")),
        "quark_set": bool(creds.get("quark")),
        "quark_slots": quark_slots,
        "slots": slots,
        "unavailable_total": len(unavail),
        # 夸克凭证影响的来源数（这类来源的歌曲都存在夸克网盘）
        "quark_scope": _quark_scope(),
    }
    for key in OFFICIAL_SOURCES.values():
        oq = creds.get(key) or {}
        payload[key] = {
            "enabled": bool(oq.get("enabled")),
            "cookie": _mask_secret(oq.get("cookie", "")),
            "cookie_set": bool(oq.get("cookie")),
        }
    return payload


def _parse_registered_sources():
    """获取可用的音乐来源列表。

    优先从已安装的 musicdl 读取注册表（容器 / 正常 pip 安装场景）；
    若 musicdl 不可用，再静态解析源码树作为降级路径。
    """
    # 1) 已安装的 musicdl —— 最可靠
    try:
        from musicdl.modules import MusicClientBuilder
        names = sorted(MusicClientBuilder.REGISTERED_MODULES.keys())
        if names:
            return names
    except Exception:  # noqa: BLE001
        pass
    # 2) 静态解析源码树（未安装依赖时的兜底）
    path = os.path.join(MUSICDL_DIR, "musicdl", "modules", "sources", "__init__.py")
    try:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
    except OSError:
        return []
    marker = "REGISTERED_MODULES = {"
    start = src.index(marker)
    end = src.index("}", start)
    block = src[start:end]
    return sorted(set(re.findall(r"'(\w+MusicClient)'\s*:", block)))


SOURCES = _parse_registered_sources()

# 外挂来源：不走 musicdl 的 MusicClient 构建链，搜索/下载由 server 自己分派
SOULSEEK = soulseek_source.SoulseekService(CACHE_DIR)
EXTRA_SOURCES = ["Soulseek"] if SOULSEEK.available() else []

# ---------------------------------------------------------------------------
# 运行时探测：找出所有"未配置凭证/依赖就无法初始化"的来源。
# 这些来源的 __init__ 会直接 assert（如需要夸克网盘 Cookie 的、需要 TIDAL Cookie 的），
# 若被选中会导致 MusicClient 整体构造失败，进而让整个搜索报错。
# 逐个来源 try 构造并缓存结果；前端据此灰显，后端据此兜底过滤。
# ---------------------------------------------------------------------------
_UNAVAILABLE_CACHE = None
_UNAVAILABLE_LOCK = threading.Lock()
_PROBE_TTL = 6 * 3600          # 探测结果缓存 6 小时


def _probe_cache_path():
    """来源探测结果落盘，重启后无需重跑（原每次约 3.7 秒）。"""
    return os.path.join(CACHE_DIR, "unavailable-sources.json")


def _short_reason(exc):
    msg = str(exc)
    msg = re.sub(r"https?://\S+", "", msg)
    msg = msg.strip().strip('"').strip("'").strip()
    return msg[:100] or type(exc).__name__


def discover_unavailable():
    global _UNAVAILABLE_CACHE
    if _UNAVAILABLE_CACHE is not None:
        return _UNAVAILABLE_CACHE
    with _UNAVAILABLE_LOCK:
        if _UNAVAILABLE_CACHE is not None:
            return _UNAVAILABLE_CACHE
        if not MUSICDL_AVAILABLE:
            _UNAVAILABLE_CACHE = {}
            return _UNAVAILABLE_CACHE

        sig = hashlib.sha1("\n".join(SOURCES).encode("utf-8")).hexdigest()[:12]
        try:                                     # 命中磁盘缓存则直接返回
            with open(_probe_cache_path(), "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            if obj.get("sig") == sig and (time.time() - float(obj.get("ts", 0))) < _PROBE_TTL:
                _UNAVAILABLE_CACHE = obj.get("unavailable") or {}
                return _UNAVAILABLE_CACHE
        except Exception:  # noqa: BLE001
            pass

        result = {}
        creds = load_credentials()
        for s in SOURCES:
            try:
                _musicdl.MusicClient(
                    music_sources=[s],
                    init_music_clients_cfg={s: _source_cfg(s, creds)},
                )
            except Exception as exc:  # noqa: BLE001
                result[s] = _short_reason(exc)
        _UNAVAILABLE_CACHE = result

        try:                                     # 写回缓存
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(_probe_cache_path(), "w", encoding="utf-8") as fh:
                json.dump({"sig": sig, "ts": time.time(), "unavailable": result},
                          fh, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        return result


def available_sources():
    unavail = discover_unavailable()
    return [s for s in SOURCES if s not in unavail] + list(EXTRA_SOURCES)


# ---------------------------------------------------------------------------
# 运行过程流：搜索时的真实日志 + 进度
# ---------------------------------------------------------------------------
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _musicdl_log_path():
    """musicdl 日志文件路径（disable_print=True 时 LoggerHandle 写这里）。"""
    try:
        from platformdirs import user_log_dir
        return os.path.join(user_log_dir(appname="musicdl", appauthor="zcjin"), "musicdl.log")
    except Exception:  # noqa: BLE001
        return None


def _open_log_tail():
    """打开 musicdl 日志并定位末尾，只读后续新增行。"""
    path = _musicdl_log_path()
    if not path or not os.path.exists(path):
        return None
    try:
        fp = open(path, "r", encoding="utf-8", errors="replace")
        fp.seek(0, os.SEEK_END)
        return fp
    except Exception:  # noqa: BLE001
        return None


def _drain_log(fp):
    """读取日志新增行（剥掉 ANSI 颜色码）。"""
    if fp is None:
        return []
    out = []
    try:
        for raw in fp:
            line = ANSI_RE.sub("", raw).rstrip()
            if line.strip():
                out.append(line)
    except Exception:  # noqa: BLE001
        pass
    return out


def _search_one_source(client, source, keyword):
    """对单个来源执行搜索（与 MusicClient.search 内部调用方式一致）。"""
    return client.music_clients[source].search(
        keyword=keyword,
        num_threadings=client.clients_threadings.get(source, 5),
        request_overrides=client.requests_overrides.get(source, {}),
        rule=client.search_rules.get(source, {}),
    )


_OUTPUT_MOVE_LOCK = threading.Lock()


def _flatten_output(save_path, task_root=None):
    """把下载产物移到 OUTPUT_DIR 根目录。

    歌单并发任务会把下载写到各自任务目录；task_root 给出时只处理该任务目录
    内的产物，绝不扫描其他任务目录。最终重名选择与移动在同一把锁内完成。
    """
    if not save_path:
        return save_path
    try:
        root = os.path.abspath(OUTPUT_DIR)
        work_root = os.path.abspath(WORK_DIR)
        src = os.path.abspath(save_path)
        src_dir = os.path.dirname(src)
        task_abs = os.path.abspath(task_root) if task_root else None
        root_nc = os.path.normcase(root)
        work_nc = os.path.normcase(work_root)
        src_dir_nc = os.path.normcase(src_dir)
        task_nc = os.path.normcase(task_abs) if task_abs else None
        allowed = task_nc is None or (
            (task_nc.startswith(root_nc + os.sep) or task_nc.startswith(work_nc + os.sep)) and
            (src_dir_nc == task_nc or src_dir_nc.startswith(task_nc + os.sep))
        )
        if not allowed or src_dir_nc == root_nc or not os.path.isfile(src):
            return save_path
        os.makedirs(root, exist_ok=True)

        new_main = save_path
        src_nc = os.path.normcase(src)
        for name in sorted(os.listdir(src_dir)):
            cur = os.path.join(src_dir, name)
            if not os.path.isfile(cur):
                continue
            if name.endswith(".pkl"):                 # musicdl 的元数据缓存，直接丢掉
                try:
                    os.remove(cur)
                except OSError:
                    pass
                continue
            with _OUTPUT_MOVE_LOCK:
                dest = os.path.join(root, name)
                base, ext = os.path.splitext(name)
                n = 1
                while os.path.exists(dest):                 # 重名则加序号，不覆盖
                    dest = os.path.join(root, f"{base} ({n}){ext}")
                    n += 1
                try:
                    shutil.move(cur, dest)
                except Exception:  # noqa: BLE001
                    continue
            if os.path.normcase(os.path.abspath(cur)) == src_nc:
                new_main = dest

        cur_dir = src_dir                                 # 逐级删空目录
        stop_nc = task_nc or (work_nc if src_dir_nc.startswith(work_nc + os.sep) else root_nc)
        while os.path.normcase(cur_dir) != stop_nc and (
            os.path.normcase(cur_dir).startswith(root_nc + os.sep)
            or os.path.normcase(cur_dir).startswith(work_nc + os.sep)
        ):
            try:
                os.rmdir(cur_dir)
            except OSError:
                break
            cur_dir = os.path.dirname(cur_dir)
        return new_main
    except Exception:  # noqa: BLE001
        return save_path


def _tidy_output(task_root=None):
    """清掉元数据缓存（*.pkl）与空目录；歌单任务只清理自己的目录。"""
    try:
        if task_root:
            root = os.path.abspath(task_root)
            root_nc = os.path.normcase(root)
            out_nc = os.path.normcase(os.path.abspath(OUTPUT_DIR)) + os.sep
            work_nc = os.path.normcase(os.path.abspath(WORK_DIR)) + os.sep
            if not (root_nc.startswith(out_nc) or root_nc.startswith(work_nc)) or not os.path.isdir(root):
                return
        else:
            root = os.path.abspath(OUTPUT_DIR)
        if not os.path.isdir(root):
            return
        for cur_dir, _dirs, files in os.walk(root, topdown=False):
            for name in files:
                if name.endswith(".pkl"):
                    try:
                        os.remove(os.path.join(cur_dir, name))
                    except OSError:
                        pass
            if os.path.abspath(cur_dir) != root:
                try:
                    os.rmdir(cur_dir)          # 仅当目录为空才会成功
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        pass


def _parse_size_bytes(s):
    """把 "6.16 MB" 这类字符串换算成字节数（用于估算下载进度）。"""
    m = re.search(r"([\d.]+)\s*(TB|GB|MB|KB|B)?", str(s or ""), re.I)
    if not m:
        return 0
    try:
        n = float(m.group(1))
    except ValueError:
        return 0
    mul = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}
    return int(n * mul.get((m.group(2) or "B").upper(), 1))


# ---------------------------------------------------------------------------
# 重复检测：下载前比对 OUTPUT_DIR 里已有的音频文件与标签
# ---------------------------------------------------------------------------
# 判定口径（用户定）：**文件名或标题命中为主**；艺术家、专辑只作为「同一首歌」的补充冲突点
# 一并列出，单独命中不算重复（避免「同歌手不同歌」被整片误判）。
AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".mp4", ".m4b", ".aac", ".wav",
              ".aiff", ".aif", ".ogg", ".opus", ".ape", ".wv", ".dsf")
_LIB_CACHE = {"at": 0.0, "sig": None, "items": []}
_LIB_LOCK = threading.Lock()
_LIB_TTL = 5.0          # 秒：下载落盘后很快要复查，缓存太短会反复扫全目录


def _norm_text(s):
    """比对用的规范化：全半角统一、大小写折叠、去掉括号补充与多余标点空白。"""
    t = str(s or "")
    t = unicodedata.normalize("NFKC", t).casefold()
    t = re.sub(r"[\(（\[【].*?[\)）\]】]", " ", t)      # (Live) （伴奏）[Remix] 这类后缀
    t = re.sub(r"[\s\u3000]+", " ", t)
    t = re.sub(r"[!-/:-@\[-`{-~·・、，。！？；：“”‘’《》〈〉「」]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------------------
# ISRC：12 位「2 字母国家码 + 3 位注册者 + 2 位年份 + 5 位序号」，去重时最高优先级
# ---------------------------------------------------------------------------
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")


def _norm_isrc(v):
    """归一成 12 位大写；不合法返回空串。"""
    s = re.sub(r"[^A-Za-z0-9]", "", str(v or "")).upper()
    return s if _ISRC_RE.match(s) else ""


def _find_isrc(obj, depth=0):
    """在 SongInfo.raw_data 里递归挖 ISRC（各来源字段名不同）。"""
    if obj is None or depth > 5:
        return ""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if "isrc" in str(k).lower().replace("_", ""):
                got = _norm_isrc(v)
                if got:
                    return got
        for v in obj.values():
            got = _find_isrc(v, depth + 1)
            if got:
                return got
    elif isinstance(obj, (list, tuple)):
        for v in obj[:40]:
            got = _find_isrc(v, depth + 1)
            if got:
                return got
    return ""


def _song_isrc(song):
    """取一首歌的 ISRC：优先属性，其次 raw_data。"""
    if song is None:
        return ""
    got = _norm_isrc(getattr(song, "isrc", "") or "")
    if got:
        return got
    return _find_isrc(getattr(song, "raw_data", None))


def _lib_signature():
    """目录指纹：文件名 + 大小 + mtime。变了才重建索引，否则每首歌都读标签太慢。"""
    root = os.path.abspath(OUTPUT_DIR)
    parts = []
    try:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.lower().endswith(AUDIO_EXTS):
                    continue
                p = os.path.join(dirpath, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                parts.append((p, st.st_size, int(st.st_mtime)))
    except Exception:  # noqa: BLE001
        return None
    parts.sort()
    return tuple(parts)


def _build_library():
    """扫 OUTPUT_DIR 建曲库索引：每条含路径、文件名、标签、音频规格及查重画像。"""
    sig = _lib_signature()
    if sig is None:
        return []
    items = []
    for path, size, mtime in sig:
        stem, ext = os.path.splitext(os.path.basename(path))
        info = {}
        try:
            info = tagger.read_tags(path) or {}
        except Exception:  # noqa: BLE001
            info = {}
        tags = info.get("tags") or {}
        title = str(tags.get("title") or "").strip()
        artist = str(tags.get("artist") or "").strip()
        album = str(tags.get("album") or "").strip()
        # 没标签的旧文件按「标题_歌手」的落盘命名反推
        if not title and "_" in stem:
            guess_t, _, guess_a = stem.partition("_")
            title, artist = guess_t.strip(), guess_a.strip()
        eff_title = title or stem
        isrc = _norm_isrc(tags.get("isrc") or "")
        q_idx = quality.index_for(path) or {}
        verdict = q_idx.get("verdict")
        duration = info.get("duration") or q_idx.get("duration") or 0
        samplerate = info.get("samplerate") or q_idx.get("sample_rate") or 0
        bits = info.get("bits") or q_idx.get("bits") or 0
        bitrate = info.get("bitrate") or q_idx.get("bitrate") or 0
        profile = dedup.build_song_profile(
            eff_title, artist, album,
            duration=duration, ext=ext, size_bytes=size, isrc=isrc,
            samplerate=samplerate, bits=bits, bitrate=bitrate, verdict=verdict,
        )
        items.append({
            "path": path,
            "filename": os.path.basename(path),
            "stem": stem,
            "ext": ext,
            "size": size,
            "mtime": mtime,
            "title": eff_title,
            "artist": artist,
            "album": album,
            "isrc": isrc,
            "duration": round(float(duration or 0), 1),
            "samplerate": int(samplerate or 0),
            "bits": int(bits or 0),
            "bitrate": int(bitrate or 0),
            "verdict": verdict,
            "profile": profile,
        })
    return items


def library_index():
    """带 TTL 与目录指纹缓存的曲库索引。"""
    sig = _lib_signature()
    now = time.time()
    with _LIB_LOCK:
        cached = _LIB_CACHE
        if cached["items"] and cached["sig"] == sig and (now - cached["at"]) < _LIB_TTL:
            return list(cached["items"])
        items = _build_library()
        _LIB_CACHE.update({"at": now, "sig": _lib_signature(), "items": items})
        return list(items)


def _conflicts_for(song, item):
    """一首待下载的歌 vs 一条曲库记录：返回命中的冲突点列表（空列表 = 不算重复）。

    收敛口径：文件名或标签标题命中才算重复；艺术家/专辑只在已经判为重复时补列，
    用来解释「为什么像同一首」。
    """
    want_title = _norm_text(getattr(song, "song_name", "") or getattr(song, "name", ""))
    want_artist = _norm_text(getattr(song, "singers", "") or getattr(song, "artist", ""))
    want_album = _norm_text(getattr(song, "album", ""))
    conf = []

    # 0) ISRC 命中（最高优先级）：两边都带合法 ISRC 且相等，直接判同一首
    want_isrc = _song_isrc(song)
    item_isrc = _norm_isrc(item.get("isrc"))
    if want_isrc and item_isrc and want_isrc == item_isrc:
        conf.append("ISRC")
        item_artist0 = _norm_text(item["artist"])
        item_album0 = _norm_text(item["album"])
        if want_artist and item_artist0 and (want_artist == item_artist0
                                             or want_artist in item_artist0
                                             or item_artist0 in want_artist):
            conf.append("艺术家")
        if want_album and item_album0 and want_album == item_album0:
            conf.append("专辑")
        return conf

    # 1) 文件名命中：现有文件是「标题_歌手.ext」，按标题段比对，并加长度比例约束，
    #    免得「Where」这种短词把「Where Did You Go」整片吃掉
    stem_n = _norm_text(item["stem"])
    title_part = stem_n.split("_")[0].strip() if "_" in stem_n else stem_n
    if want_title and len(want_title) >= 2:
        if title_part == want_title:
            conf.append("文件名")
        elif len(want_title) >= 4 and title_part:
            longer, shorter = (title_part, want_title) if len(title_part) >= len(want_title) else (want_title, title_part)
            if shorter in longer and len(shorter) / len(longer) >= 0.55:
                conf.append("文件名")
    # 2) 标签标题命中：完全相等才算（避免「夜曲」命中「夜曲2」这种拖累）
    item_title = _norm_text(item["title"])
    if want_title and item_title and want_title == item_title:
        if "标签标题" not in conf:
            conf.append("标签标题")
    if not conf:
        return []

    # 已判重复：把艺术家/专辑的一致情况也列出来，方便人工判断是不是同一版本
    item_artist = _norm_text(item["artist"])
    item_album = _norm_text(item["album"])
    if want_artist and item_artist and (want_artist == item_artist
                                        or want_artist in item_artist
                                        or item_artist in want_artist):
        conf.append("艺术家")
    if want_album and item_album and want_album == item_album:
        conf.append("专辑")
    return conf


def _song_profile(song):
    return dedup.build_song_profile(
        getattr(song, "song_name", "") or getattr(song, "name", "") or "",
        getattr(song, "singers", "") or getattr(song, "artist", "") or "",
        getattr(song, "album", "") or "",
        duration=getattr(song, "duration_s", None) or getattr(song, "duration", None) or 0,
        ext=getattr(song, "ext", "") or "",
        size_bytes=getattr(song, "file_size", "") or 0,
        isrc=_song_isrc(song),
    )


_KIND_PRIORITY = {"exact": 0, "similar": 1, "upgrade": 2}


def check_duplicates(pairs):
    """批量版本感知查重：不同版本/翻唱放行，音质升级标 kind='upgrade'，同版同级标 'exact'。"""
    items = library_index()
    out = []
    for rid, song in pairs:
        want = _song_profile(song)
        hits = []
        for item in items:
            match = dedup.compare_profiles(want, item["profile"])
            if not match:
                continue
            hits.append({
                "filename": item["filename"],
                "path": item["path"],
                "size": item["size"],
                "title": item["title"],
                "artist": item["artist"],
                "album": item["album"],
                "isrc": item.get("isrc") or "",
                "duration": item.get("duration") or 0,
                "verdict": item.get("verdict"),
                "kind": match["kind"],
                "conflicts": match["conflicts"],
                "upgrade_note": match["upgrade_note"],
                "version_label": match["version_label"],
            })
        hits.sort(key=lambda h: (_KIND_PRIORITY.get(h["kind"], 9), -int(h.get("size") or 0)))
        top_kind = hits[0]["kind"] if hits else None
        out.append({
            "id": rid,
            "duplicate": bool(hits),
            "kind": top_kind,
            "hits": hits[:5],
            "hit_count": len(hits),
        })
    return out


def _watch_size(root, since):
    """返回 root 下「since 之后被修改过的文件」中的最大体积，用于估算下载字节数。"""
    best = 0
    try:
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if f.endswith(".pkl"):
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, f))
                except OSError:
                    continue
                if st.st_mtime >= since and st.st_size > best:
                    best = st.st_size
    except Exception:  # noqa: BLE001
        pass
    return best


def _safe_filename(s):
    """清掉文件名里的非法字符。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s or "unknown"



def _postprocess_downloaded(audio_path, song, client=None, progress=None):
    """下载后处理：同源刮削 → AI 翻译歌词 → 写标签 → 重命名。

    刮削一律以「下载所用的来源」为准（见 scraper.build_meta），
    不会出现 QQ 下的歌挂上网易云封面这种串味。
    歌词只在确实写进音频本体后才删 .lrc，否则保留。
    progress: 可选回调 fn(text)，把每一步实时输出到下载日志。
    """
    def say(msg):
        if progress:
            try:
                progress(msg)
            except Exception:  # noqa: BLE001
                pass

    result = {"lyrics_embedded": False, "cover_embedded": False,
              "tags_written": [], "scraped": None, "path": audio_path,
              "translated": False}
    if not audio_path or not os.path.isfile(audio_path):
        return result

    title = getattr(song, "song_name", None) or ""
    artist = getattr(song, "singers", None) or ""

    # 1) 同源刮削（失败不影响后续，退化为只用 SongInfo 自带字段）
    meta, cover, lyrics = {}, None, None
    try:
        meta = scraper.build_meta(song, client, progress=say) if song is not None else {}
        cover = meta.pop("cover", None)
        lyrics = meta.pop("lyrics", None)
        result["scraped"] = meta.pop("scraped", None)
    except Exception as exc:  # noqa: BLE001
        result["scrape_error"] = f"{type(exc).__name__}: {exc}"
        say(f"刮削异常：{type(exc).__name__}: {exc}")
        meta = {"title": title, "artist": artist}

    title = meta.get("title") or title
    artist = meta.get("artist") or artist

    # 2) 刮削没给歌词就退回同名 .lrc
    d = os.path.dirname(audio_path)
    lrc = os.path.join(d, os.path.splitext(os.path.basename(audio_path))[0] + ".lrc")
    if not os.path.isfile(lrc):
        try:
            cands = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".lrc")]
            lrc = cands[0] if len(cands) == 1 else None
        except OSError:
            lrc = None
    from_lrc = False
    if not lyrics and lrc and os.path.isfile(lrc):
        try:
            with open(lrc, "r", encoding="utf-8", errors="replace") as fh:
                lyrics = fh.read().strip() or None
            from_lrc = bool(lyrics)
            say("歌词：取自同名 .lrc 文件")
        except OSError:
            lyrics = None
    elif lyrics:
        say("歌词：来自刮削结果")

    # 2.5) AI 翻译（可选）
    ai_cfg = translator.load_config(CACHE_DIR)
    if lyrics and translator.is_ready(ai_cfg) and ai_cfg.get("translate_lyrics"):
        target = ai_cfg.get("target_lang") or "中文"
        if not translator.has_translatable_lines(lyrics, ai_cfg):
            # 整首都是中文、或者只有中英夹杂的句子：保留原文
            say(f"AI 翻译：没有需要译为{target}的句子，保留原文")
        else:
            say(f"AI 翻译：正在译为{target}…")
            t0 = time.time()
            translated, err = translator.translate_lyrics(lyrics, ai_cfg, progress=say)
            if translated:
                result["translated"] = True
                result["translated_lang"] = target
                result["translated_lyrics"] = translated
                if ai_cfg.get("embed_bilingual", True):
                    lyrics = translator.make_bilingual(lyrics, translated)
                    say(f"AI 翻译：完成（{time.time()-t0:.1f}s），译文以「」排在原文下方")
                else:
                    lyrics = translated
                    say(f"AI 翻译：完成（{time.time()-t0:.1f}s），只写入译文")
            else:
                say(f"AI 翻译失败，保留原文：{err}")
                result["translate_error"] = err
    elif lyrics:
        say("AI 翻译：未启用，跳过")

    # 2.9) ISRC：有就写进标签，下载前/下载后都能用它去重
    if song is not None:
        isrc = _song_isrc(song)
        if isrc:
            meta["isrc"] = isrc
            say(f"ISRC：{isrc}")

    # 3) 写标签
    size_before = os.path.getsize(audio_path) if os.path.isfile(audio_path) else -1
    w = tagger.write_tags(audio_path, meta, cover=cover, lyrics=lyrics)
    result["tags_written"] = w["written"]
    result["debug"] = {
        "audio_path_in": audio_path,
        "size_before": size_before,
        "size_after": os.path.getsize(audio_path) if os.path.isfile(audio_path) else -1,
        "write_error": w["error"],
        "cover_bytes": len(cover) if cover else 0,
        "lyrics_chars": len(lyrics or ""),
        "lyrics_lines": len((lyrics or "").splitlines()),
    }
    if w["error"]:
        result["tag_error"] = w["error"]

    # 标志位以「文件真实状态」为准：musicdl 下载时自己也会写基础标签和封面，
    # 只看我们这次调用的返回值会把「本来就有封面」误报成没有。
    back = tagger.read_tags(audio_path)
    result["cover_embedded"] = bool(back.get("cover"))
    result["lyrics_embedded"] = bool(back.get("lyrics"))
    result["final_tags"] = back.get("tags") or {}
    result["cover_by_us"] = bool(w["cover"])
    result["lyrics_by_us"] = bool(w["lyrics"])

    # 只要歌词确实写进了音频本体，就删掉散落的 .lrc —— 无论歌词来自刮削还是 .lrc 本身。
    # 否则刮削路径会把 .lrc 留成孤儿文件（音频已被重命名，.lrc 却没动）。
    if result["lyrics_embedded"] and lrc and os.path.isfile(lrc):
        try:
            os.remove(lrc)
        except OSError:
            pass

    # 4) 重命名成 标题_歌手.ext
    ext = os.path.splitext(audio_path)[1]
    base = f"{_safe_filename(title)}_{_safe_filename(artist)}".strip("_")
    if base:
        dest = os.path.join(d, base + ext)
        n = 1
        while os.path.exists(dest) and os.path.abspath(dest) != os.path.abspath(audio_path):
            dest = os.path.join(d, f"{base} ({n}){ext}")
            n += 1
        if os.path.abspath(dest) != os.path.abspath(audio_path):
            try:
                shutil.move(audio_path, dest)
                result["path"] = dest
            except Exception:  # noqa: BLE001
                pass
    return result


def _soulseek_download(song, progress=None):
    """Soulseek 下载：落到缓存目录后把 save_path 塞回曲目对象，返回 [song]。"""
    def cb(done, total, state):
        if progress:
            total = total or 0
            pct = f"{done * 100 // total}%" if total else "?"
            progress(f"Soulseek {state} {done / 1048576:.1f}/"
                     f"{total / 1048576:.1f} MB ({pct})")

    path = SOULSEEK.download(song, progress=cb)
    song.save_path = path
    return [song]


def _finalize_download(song, downloaded, client=None, progress=None, task_root=None):
    """下载后处理（同源刮削 + AI 翻译 + 写标签）+ 拍平 + 清理。

    task_root 非空时只允许移动该任务目录内的产物，并只清理该任务目录。
    """
    saved = []
    for d in (downloaded or []):
        # 以「实际下载下来的那条 SongInfo」为主体去刮削，来源天然一致
        info = _postprocess_downloaded(getattr(d, "save_path", None),
                                       d if d is not None else song, client,
                                       progress=progress)
        flat_path = _flatten_output(info["path"], task_root=task_root)
        qres = None
        try:
            qres = quality.analyze(flat_path, force=True) if flat_path else None
        except Exception:  # noqa: BLE001
            qres = None
        saved.append({
            "song_name": getattr(d, "song_name", None) or getattr(song, "song_name", None),
            "save_path": flat_path,
            "quality": qres,
            "lyrics_embedded": info["lyrics_embedded"],
            "cover_embedded": info["cover_embedded"],
            "tags_written": info["tags_written"],
            "scraped": info.get("scraped"),
            "source": getattr(d, "source", None) or getattr(song, "source", None),
            "translated": info.get("translated", False),
            "translated_lang": info.get("translated_lang"),
            "translate_error": info.get("translate_error"),
            # 调试用：写完后立刻读回的真实标签，确认有没有被后续步骤覆盖
            "final_tags": info.get("final_tags"),
            "tag_error": info.get("tag_error"),
            "scrape_error": info.get("scrape_error"),
            "debug": info.get("debug"),
        })
    _tidy_output(task_root=task_root)
    with _LIB_LOCK:
        _LIB_CACHE["sig"] = None
    return saved

# ---------------------------------------------------------------------------
# 运行时缓存
# ---------------------------------------------------------------------------
SEARCH_CACHE = {}          # id -> SongInfo
SEARCH_CACHE_LOCK = threading.Lock()
SEARCH_CACHE_MAX = 600     # 上限：容器长期运行也不会被搜索结果把内存吃穿
_SEARCH_SEQ = itertools.count(1)   # 单调序号，保证 id 唯一（不能用 len()，淘汰后会重号）
CLIENT_CACHE = {}          # (sources tuple) -> MusicClient
CLIENT_CACHE_LOCK = threading.Lock()


def _cache_song(source, song):
    """把一条搜索结果放进缓存并返回给前端的 id（调用方需持有 SEARCH_CACHE_LOCK）。

    超出上限时按写入顺序淘汰最老的条目 —— 前端拿到的是旧结果时只会收到
    「结果已过期，请重新搜索」，比进程越跑内存越大要好。
    """
    rid = "%s::%s::%d" % (source, song.identifier, next(_SEARCH_SEQ))
    SEARCH_CACHE[rid] = song
    overflow = len(SEARCH_CACHE) - SEARCH_CACHE_MAX
    if overflow > 0:
        for old_key in list(SEARCH_CACHE)[:overflow]:
            SEARCH_CACHE.pop(old_key, None)
    return rid


def get_client(sources, work_dir=None, qq_official=None, search_size=None):
    """每次创建独立客户端。

    musicdl 的来源客户端会在请求时重建 session/audio_link_tester，且
    search/download 自带线程池；共享缓存实例在并发下会互相覆盖状态，
    因此不再复用缓存，歌单任务再额外传入独立 work_dir。
    qq_official=None 表示跟随用户设置：该来源开启官方解析且填了 Cookie 时优先官方。
    """
    creds = load_credentials()
    if qq_official is None:
        qq_official = True
    cfg = {
        s: _source_cfg(s, creds, work_dir=work_dir, qq_official=qq_official, search_size=search_size)
        for s in sources
    }
    # 不要往 requests_overrides 塞 timeout：musicdl 的来源解析器自己已经显式传
    # timeout=10 再展开 request_overrides，重复关键字会抛 TypeError 并被
    # suppress(Exception) 吞掉，导致所有候选解析失败只剩低码率链接。
    return _musicdl.MusicClient(music_sources=list(sources), init_music_clients_cfg=cfg)


def _search_source_with_fallback(client, source, keyword, work_dir=None):
    """官方解析报错或无结果时，改用默认解析再搜一次。"""
    official = official_active(source)
    try:
        songs = _search_one_source(client, source, keyword) or []
    except Exception:
        if not official:
            raise
        songs = []
    if songs or not official:
        return songs
    fallback = get_client([source], work_dir=work_dir, qq_official=False)
    return _search_one_source(fallback, source, keyword) or []


def _download_song(song, client=None, work_dir=None):
    """下载一首歌；官方解析失败时回退默认解析，返回 (下载结果, 实际客户端)。"""
    source = getattr(song, "source", "") or "QQMusicClient"
    target_work = os.path.abspath(work_dir or WORK_DIR)
    # 确保 SongInfo 的落盘临时目录绑定在目标 work_dir 下（直接按曲目 ID 解析出的对象默认 work_dir='./'）
    try:
        cur_wd = getattr(song, "work_dir", None)
        if not cur_wd or cur_wd in ("./", ".", "") or (
            work_dir and not os.path.normcase(os.path.abspath(cur_wd)).startswith(os.path.normcase(target_work) + os.sep)
        ):
            sub_wd = os.path.join(target_work, source)
            os.makedirs(sub_wd, exist_ok=True)
            song.work_dir = sub_wd
            if hasattr(song, "_save_path"):
                song._save_path = None
    except Exception:  # noqa: BLE001
        pass
    if client is None:
        client = get_client([source], work_dir=work_dir)
    official = official_active(source)
    try:
        downloaded = client.download(song_infos=[song]) or []
    except Exception:
        if not official:
            raise
        downloaded = []
    if downloaded or not official:
        return downloaded, client
    fallback = get_client([source], work_dir=work_dir, qq_official=False)
    return (fallback.download(song_infos=[song]) or []), fallback


def _is_previewable(song):
    """能否在线试听：直接的 http(s) 音频地址，且不是 HLS 流。"""
    url = getattr(song, "download_url", None)
    proto = str(getattr(song, "protocol", "HTTP") or "HTTP").upper()
    return bool(isinstance(url, str) and url.startswith("http") and proto != "HLS")


def serialize_song(song, rid):
    return {
        "id": rid,
        "source": song.source,
        "song_name": song.song_name,
        "singers": song.singers,
        "album": song.album,
        "ext": song.ext,
        "file_size": song.file_size,
        "duration": song.duration,
        "cover_url": song.cover_url,
        "previewable": _is_previewable(song),
        "isrc": _song_isrc(song),
    }


# ---------------------------------------------------------------------------
# 静态资源 gzip 缓存
# ---------------------------------------------------------------------------
_GZIP_CACHE = {}          # abs path -> (mtime, gz_bytes)
_GZIP_LOCK = threading.Lock()


def _gzip_cached(path, body, mtime):
    """按 mtime 缓存 gzip 结果，避免每次请求都重新压缩。"""
    with _GZIP_LOCK:
        hit = _GZIP_CACHE.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        data = gzip.compress(body, 6)
    except Exception:  # noqa: BLE001
        return None
    if len(data) >= len(body):        # 压不小就别压
        return None
    with _GZIP_LOCK:
        _GZIP_CACHE[path] = (mtime, data)
    return data


# ---------------------------------------------------------------------------
# HTTP 处理器
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 歌单：解析 -> 逐首搜索匹配 -> 音质优先下载 -> 既有后处理（来自 WebUI 新版）
# ---------------------------------------------------------------------------
PLAYLIST_PREFERRED = {
    "qq": ["QQMusicClient"],
    "netease": ["NeteaseMusicClient"],
    "kugou": ["KugouMusicClient"],
}
PLAYLIST_FALLBACK = ["QQMusicClient", "NeteaseMusicClient", "KugouMusicClient"]
PLAYLIST_TRACK_TIMEOUT = float(os.environ.get("MUSICDL_PLAYLIST_TRACK_TIMEOUT", "180"))


def _env_int(name, default, low, high):
    """读取有界整数配置；非法值回退默认值，越界值钳制到范围内。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


PLAYLIST_SEARCH_WORKERS = _env_int("MUSICDL_PLAYLIST_SEARCH_WORKERS", 2, 1, 16)
PLAYLIST_DOWNLOAD_WORKERS = _env_int("MUSICDL_PLAYLIST_DOWNLOAD_WORKERS", 3, 1, 16)
PLAYLIST_DOWNLOAD_QUEUE = _env_int("MUSICDL_PLAYLIST_DOWNLOAD_QUEUE", 6, 0, 64)
PLAYLIST_DOWNLOAD_TIMEOUT = max(PLAYLIST_TRACK_TIMEOUT, 600.0)
# 歌单单曲已命中有效候选后，最多再额外等待其他慢源尝试升级 FLAC 的宽限秒数
PLAYLIST_UPGRADE_GRACE_SEC = 35.0
PLAYLIST_FLAC_GRACE_SEC = 2.0


def _playlist_sources_for(parsed_source, available):
    want = list(PLAYLIST_PREFERRED.get(parsed_source, [])) + list(PLAYLIST_FALLBACK)
    out = []
    for s in want:
        if s in available and s not in out:
            out.append(s)
    return out


def _resolve_track_by_native_id(track, avail_srcs, task_dir=None, cancel_event=None):
    """利用歌单已解析出的精确曲目 ID（QQ mid / 网易云 id / 酷狗 hash）直接单曲解析。

    相比关键词搜索（每平台解析 5 条搜索结果 × 15~30 个接口），单曲精确 ID 解析只请求
    目标这一首歌，耗时从百秒级降至 2~6 秒，且完全避免同名翻唱/Live 误匹配。
    """
    if cancel_event is not None and cancel_event.is_set():
        return None
    artists = track.get("artists") or []
    raw_title = track.get("raw_title") or track.get("title") or ""
    album = track.get("album") or ""
    dur_s = int(float(track.get("duration_s") or 0))

    target_src = None
    search_result = None
    if track.get("mid") and "QQMusicClient" in avail_srcs:
        target_src = "QQMusicClient"
        mid = str(track["mid"]).strip()
        search_result = {
            "mid": mid,
            "songmid": mid,
            "title": raw_title,
            "songname": raw_title,
            "singer": [{"name": a} for a in artists if a],
            "album": {"title": album, "mid": str(track.get("albummid") or "")},
            "albumname": album,
            "albummid": str(track.get("albummid") or ""),
            "interval": dur_s,
        }
    elif track.get("id") and "NeteaseMusicClient" in avail_srcs:
        target_src = "NeteaseMusicClient"
        sid = int(track["id"])
        search_result = {
            "id": sid,
            "name": raw_title,
            "ar": [{"name": a} for a in artists if a],
            "al": {"name": album, "picUrl": str(track.get("cover_url") or "")},
            "dt": dur_s * 1000,
        }
    elif track.get("hash") and "KugouMusicClient" in avail_srcs:
        target_src = "KugouMusicClient"
        fhash = str(track["hash"]).strip()
        search_result = {
            "hash": fhash,
            "FileHash": fhash,
            "songname": raw_title,
            "SongName": raw_title,
            "singername": ", ".join(a for a in artists if a),
            "album_name": album,
            "duration": dur_s,
        }
    if not target_src or not search_result:
        return None

    def _try_parse(use_official):
        client = get_client([target_src], work_dir=task_dir, qq_official=use_official, search_size=1)
        sc = (getattr(client, "music_clients", None) or {}).get(target_src)
        if sc is None:
            return None
        song_flac = None
        if hasattr(sc, "_parsewiththirdpartapis"):
            try:
                song_flac = sc._parsewiththirdpartapis(search_result=dict(search_result), request_overrides={})
            except Exception:  # noqa: BLE001
                song_flac = None
        song_off = None
        if hasattr(sc, "_parsewithofficialapiv1"):
            try:
                has_ck = bool(use_official and official_active(target_src))
                song_off = sc._parsewithofficialapiv1(
                    search_result=dict(search_result),
                    song_info_flac=song_flac,
                    lossless_quality_is_sufficient=not has_ck,
                    request_overrides={},
                )
            except Exception:  # noqa: BLE001
                song_off = None
        picked = song_off if (song_off is not None and getattr(song_off, "with_valid_download_url", False)) else song_flac
        if picked is not None and getattr(picked, "with_valid_download_url", False):
            # 绑定独立任务目录，避免 SongInfo 默认 work_dir='./' 落到进程当前目录
            sub_wd = os.path.join(os.path.abspath(task_dir or WORK_DIR), target_src)
            os.makedirs(sub_wd, exist_ok=True)
            picked.work_dir = sub_wd
            if hasattr(picked, "_save_path"):
                picked._save_path = None
            # 确保元信息完整，便于后续 pick_best 与标签刮削
            if not getattr(picked, "song_name", None) or getattr(picked, "song_name", "") == "NULL":
                picked.song_name = raw_title
            if (not getattr(picked, "singers", None) or getattr(picked, "singers", "") == "NULL") and artists:
                picked.singers = ", ".join(a for a in artists if a)
            if (not getattr(picked, "album", None) or getattr(picked, "album", "") == "NULL") and album:
                picked.album = album
            return picked
        return None

    try:
        song = _try_parse(True)
        if song is None and official_active(target_src):
            song = _try_parse(False)
        return song
    except Exception:  # noqa: BLE001
        return None


def _song_to_candidate(song, query_source):
    return {
        "song": song,
        "song_name": getattr(song, "song_name", ""),
        "singers": getattr(song, "singers", ""),
        "album": getattr(song, "album", ""),
        "ext": getattr(song, "ext", ""),
        "file_size": getattr(song, "file_size", ""),
        "source": getattr(song, "source", "") or query_source,
        "query_source": query_source,
    }


def _playlist_search_tracks(tracks, sources, emit=None, task_dir=None, cancel_event=None):
    avail = available_sources()
    srcs = [s for s in sources if s in avail]
    if not srcs:
        return [{"track": t, "chosen": None, "candidates": [], "error": "没有可用的音乐来源"} for t in tracks]
    out = []
    for idx, t in enumerate(tracks):
        if cancel_event is not None and cancel_event.is_set():
            out.append({"track": t, "chosen": None, "candidates": [], "error": "已取消"})
            continue
        candidates = []
        errors = []
        track_start_mono = time.monotonic()
        # 严格以内层 PLAYLIST_TRACK_TIMEOUT 为整首搜索硬上限（绝不放大到 300s，防止被外层调度先一步腰斩）
        track_hard_deadline = track_start_mono + PLAYLIST_TRACK_TIMEOUT

        # 阶段 0：若歌单本身带有精确曲目 ID（mid / id / hash），先在对应源做单曲直解（通常 2~6 秒出 FLAC）
        direct_pool = ThreadPoolExecutor(max_workers=1)
        direct_source_done = None
        try:
            dfut = direct_pool.submit(_resolve_track_by_native_id, t, srcs, task_dir, cancel_event)
            direct_wait = min(35.0, max(5.0, PLAYLIST_TRACK_TIMEOUT * 0.45))
            done_d, _ = _futures_wait([dfut], timeout=direct_wait)
            if dfut in done_d:
                dsong = dfut.result()
                if dsong is not None and getattr(dsong, "with_valid_download_url", False):
                    direct_source_done = getattr(dsong, "source", "") or None
                    cand = _song_to_candidate(dsong, direct_source_done or srcs[0])
                    candidates.append(cand)
                    if str(getattr(dsong, "ext", "") or "").lstrip(".").lower() == "flac":
                        # 已拿到精确原曲的无损 FLAC，无需再跨平台海搜！
                        out.append({"track": t, "chosen": cand, "candidates": [cand], "error": ""})
                        continue
        except Exception:  # noqa: BLE001
            pass
        finally:
            direct_pool.shutdown(wait=False, cancel_futures=True)

        if cancel_event is not None and cancel_event.is_set():
            out.append({"track": t, "chosen": None, "candidates": [], "error": "已取消"})
            continue

        # 阶段 1：跨平台关键词补搜（search_size=2 避免单曲解析 5×30 个接口引发限流与超时）
        search_srcs = [s for s in srcs if s != direct_source_done] if candidates else list(srcs)
        keyword = " ".join([t.get("title") or "", (t.get("artists") or [""])[0] or ""]).strip()
        if search_srcs and keyword and time.monotonic() < track_hard_deadline:
            pool = ThreadPoolExecutor(max_workers=max(1, len(search_srcs)))

            def run_src(src):
                t_src0 = time.monotonic()
                try:
                    client = get_client([src], work_dir=task_dir, search_size=2)
                    last_err = None
                    for attempt in range(2):
                        if cancel_event is not None and cancel_event.is_set():
                            return src, [], "已取消"
                        try:
                            songs = _search_one_source(client, src, keyword) or []
                        except Exception as exc:
                            songs = []
                            last_err = f"{src}: {type(exc).__name__}: {exc}"
                        if songs:
                            return src, songs, None
                        # 仅当首次快速报错（<5 秒，如瞬时连接抖动）才重试一次；已耗时很久说明源站本身无资源或超时
                        if attempt < 1 and (time.monotonic() - t_src0) < 5.0:
                            if cancel_event is not None:
                                if cancel_event.wait(0.8):
                                    return src, [], "已取消"
                            else:
                                time.sleep(0.8)
                        else:
                            break
                    if official_active(src):
                        try:
                            client = get_client([src], work_dir=task_dir, qq_official=False, search_size=2)
                            songs = _search_one_source(client, src, keyword) or []
                            if songs:
                                return src, songs, None
                        except Exception as exc:
                            last_err = last_err or f"{src}: {type(exc).__name__}: {exc}"
                    return src, [], last_err
                except Exception as exc:
                    return src, [], f"{src}: {type(exc).__name__}: {exc}"

            futs = {pool.submit(run_src, src): src for src in search_srcs}
            remaining = set(futs)
            # 若阶段 0 已有可用有损保底候选，只给其他源有限升级窗口尝试拿 FLAC
            effective_cap = (
                min(track_hard_deadline, time.monotonic() + PLAYLIST_UPGRADE_GRACE_SEC)
                if candidates else track_hard_deadline
            )
            deadlines = {f: effective_cap for f in futs}

            def collect_source(f):
                nonlocal effective_cap
                try:
                    src, songs, err = f.result()
                except Exception as exc:
                    errors.append(f"{futs.get(f, '来源')}: {type(exc).__name__}: {exc}")
                    return
                if err:
                    errors.append(err)
                added = False
                for song in songs or []:
                    if not getattr(song, "with_valid_download_url", False):
                        continue
                    candidates.append(_song_to_candidate(song, src))
                    added = True
                if added and remaining:
                    best_now, _ = playlist.pick_best(candidates, t)
                    if best_now:
                        ext_now = str(best_now.get("ext") or "").lstrip(".").lower()
                        grace = PLAYLIST_FLAC_GRACE_SEC if ext_now == "flac" else PLAYLIST_UPGRADE_GRACE_SEC
                        new_cap = min(effective_cap, time.monotonic() + grace)
                        if new_cap < effective_cap:
                            effective_cap = new_cap
                            for rf in remaining:
                                deadlines[rf] = min(deadlines[rf], effective_cap)

            try:
                while remaining:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    now = time.monotonic()
                    for f in [f for f in remaining if deadlines[f] <= now]:
                        remaining.discard(f)
                        if not candidates:
                            errors.append(f"{futs[f]}: 超时（{int(PLAYLIST_TRACK_TIMEOUT)} 秒）")
                        f.cancel()
                    if not remaining:
                        break
                    left = min(deadlines[f] for f in remaining) - now
                    done, _ = _futures_wait(list(remaining), timeout=min(0.2, max(0.0, left)),
                                            return_when=FIRST_COMPLETED)
                    for f in done:
                        remaining.discard(f)
                        collect_source(f)
                cancelled = cancel_event is not None and cancel_event.is_set()
                for f in remaining:
                    if not cancelled and not candidates:
                        errors.append(f"{futs[f]}: 超时（{int(PLAYLIST_TRACK_TIMEOUT)} 秒）")
                    f.cancel()
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        if cancel_event is not None and cancel_event.is_set():
            out.append({"track": t, "chosen": None, "candidates": [], "error": "已取消"})
            continue
        best, ranked = playlist.pick_best(candidates, t)
        # 兜底救援与无损升级：若默认三大源未命中，或仅拿到有损格式（如周杰伦曲目无 VIP Cookie 时仅出 MP3），
        # 在剩余时限内自动尝试一次酷我音乐补救/升级 FLAC。
        best_is_flac = bool(best and str(best.get("ext") or "").lstrip(".").lower() == "flac")
        if not best_is_flac and keyword and "KuwoMusicClient" in avail and "KuwoMusicClient" not in srcs:
            if (cancel_event is None or not cancel_event.is_set()) and time.monotonic() < track_hard_deadline - 3.0:
                kw_pool = ThreadPoolExecutor(max_workers=1)
                try:
                    def _rescue_kuwo():
                        kc = get_client(["KuwoMusicClient"], work_dir=task_dir, search_size=2)
                        return _search_one_source(kc, "KuwoMusicClient", keyword) or []
                    kfut = kw_pool.submit(_rescue_kuwo)
                    kdone, _ = _futures_wait([kfut], timeout=max(3.0, min(30.0, track_hard_deadline - time.monotonic())))
                    if kfut in kdone:
                        for song in kfut.result() or []:
                            if getattr(song, "with_valid_download_url", False):
                                candidates.append(_song_to_candidate(song, "KuwoMusicClient"))
                        if candidates:
                            best, ranked = playlist.pick_best(candidates, t)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    kw_pool.shutdown(wait=False, cancel_futures=True)

        if not candidates:
            out.append({"track": t, "chosen": None, "candidates": [], "error": "；".join(errors) or "所有来源均未搜到可用资源"})
            continue
        if not best:
            out.append({"track": t, "chosen": None, "candidates": candidates[:8], "error": "有搜索结果，但没有命中目标歌曲"})
            continue
        out.append({"track": t, "chosen": best, "candidates": ranked[:8], "error": ""})
    return out


def _playlist_run_pipeline(tracks, sources, emit, search_fn, download_fn,
                           search_workers, download_workers, queue_limit,
                           search_timeout=None, download_timeout=None):
    """歌单两阶段流水线（可注入 worker，便于测试）。

    - 搜索池与下载池独立；下载预留位 = 搜索中 + 下载中 + 等待下载 <= 下载池+队列
    - 搜索完成立即入下载队列，不等待整张歌单搜索结束
    - 只有主线程调用 emit；每个 index 只进入一次终态
    """
    total = len(tracks)
    search_timeout = PLAYLIST_TRACK_TIMEOUT if search_timeout is None else search_timeout
    download_timeout = PLAYLIST_DOWNLOAD_TIMEOUT if download_timeout is None else download_timeout
    max_download_backlog = download_workers + queue_limit
    event_queue = queue.Queue()
    terminal = {}
    counts = {"ok": 0, "failed": 0, "skipped": 0}
    pending_search = deque(range(total))
    pending_download = deque()
    search_futs = {}
    download_futs = {}
    deadlines = {}
    task_cancel = {i: threading.Event() for i in range(total)}
    task_dirs = {}
    dir_lock = threading.Lock()
    connected = True
    t0 = time.time()
    last_emit_at = [t0]

    def send(obj):
        """主线程唯一出口；写失败即视为客户端断开并停止后续发送。"""
        nonlocal connected
        if not connected:
            return False
        if not emit(obj):
            connected = False
            return False
        last_emit_at[0] = time.time()
        return True
    run_root = os.path.join(os.path.abspath(WORK_DIR), "playlist", uuid.uuid4().hex)

    def label_for(idx):
        t = tracks[idx]
        return t.get("raw_title") or t.get("title") or f"第 {idx + 1} 首"

    def cleanup_dir(idx):
        with dir_lock:
            d = task_dirs.pop(idx, None)
            if d:
                shutil.rmtree(d, ignore_errors=True)
            try:
                os.rmdir(run_root)
            except OSError:
                pass

    def mark_terminal(idx, kind, payload):
        if idx in terminal:
            return
        terminal[idx] = kind
        counts[kind] += 1
        send(payload)

    def search_job(idx):
        task_dir = task_dirs.get(idx)
        if task_cancel[idx].is_set():
            cleanup_dir(idx)
            return idx, None, "已取消"
        try:
            info = search_fn(idx, tracks[idx], task_dir, task_cancel[idx])
        except Exception as exc:
            cleanup_dir(idx)
            return idx, None, f"搜索异常：{type(exc).__name__}: {exc}"
        if not info or not info.get("chosen") or task_cancel[idx].is_set():
            cleanup_dir(idx)
        return idx, info, None

    def download_job(idx, info):
        task_dir = task_dirs.get(idx)
        try:
            if task_cancel[idx].is_set():
                return idx, {"ok": False, "saved": None, "error": "已取消"}
            result = download_fn(idx, info, task_dir, task_cancel[idx], event_queue)
            return idx, result
        except Exception as exc:
            return idx, {"ok": False, "saved": None,
                         "error": f"任务异常：{type(exc).__name__}: {exc}"}
        finally:
            cleanup_dir(idx)

    def dispatch_downloads():
        if not connected:
            return
        while pending_download and len(download_futs) < download_workers:
            idx, info = pending_download.popleft()
            if idx in terminal:
                cleanup_dir(idx)
                continue
            if task_cancel[idx].is_set():
                cleanup_dir(idx)
                mark_terminal(idx, "failed", {
                    "type": "track_error", "index": idx, "total": total,
                    "error": "已取消", "text": f"失败：{label_for(idx)} — 已取消"})
                if not connected:
                    return
                continue
            deadlines[idx] = time.time() + download_timeout
            send({"type": "track_downloading", "index": idx, "total": total,
                  "text": f"[{idx + 1:02d}/{total}] 正在下载：{label_for(idx)}"})
            if not connected:
                cleanup_dir(idx)
                return
            fut = download_pool.submit(download_job, idx, info)
            download_futs[fut] = idx

    def dispatch_search():
        if not connected:
            return
        while (pending_search and len(search_futs) < search_workers and
               len(search_futs) + len(download_futs) + len(pending_download) < max_download_backlog):
            idx = pending_search.popleft()
            t = tracks[idx]
            if idx in terminal:
                continue
            label = label_for(idx)
            if not (t.get("title") or "").strip():
                mark_terminal(idx, "skipped", {
                    "type": "track_skipped", "index": idx, "total": total,
                    "error": "歌名为空，跳过", "text": f"跳过：{label} — 歌名为空"})
                if not connected:
                    return
                continue
            with dir_lock:
                task_dirs[idx] = os.path.join(run_root, f"task_{idx + 1:04d}")
                os.makedirs(task_dirs[idx], exist_ok=True)
            deadlines[idx] = time.time() + search_timeout
            send({"type": "track_start", "index": idx, "total": total, "track": t,
                  "status": "searching", "text": f"[{idx + 1:02d}/{total}] 正在搜索：{label}"})
            if not connected:
                cleanup_dir(idx)
                return
            fut = search_pool.submit(search_job, idx)
            search_futs[fut] = idx

    def handle_search_done(fut):
        idx = search_futs.pop(fut)
        try:
            idx, info, err = fut.result()
        except Exception as exc:
            info, err = None, f"任务异常：{type(exc).__name__}: {exc}"
        if idx in terminal:
            cleanup_dir(idx)
            return
        if err or not info or not info.get("chosen"):
            msg = err or (info or {}).get("error") or "未匹配到目标歌曲"
            mark_terminal(idx, "skipped", {
                "type": "track_skipped", "index": idx, "total": total, "error": msg,
                "text": f"跳过：{label_for(idx)} — {msg}"})
            return
        song = info["chosen"]["song"]
        send({"type": "track_selected", "index": idx, "total": total,
              "status": "matched", "source": getattr(song, "source", ""),
              "song_name": getattr(song, "song_name", ""),
              "singers": getattr(song, "singers", ""),
              "ext": getattr(song, "ext", ""), "file_size": getattr(song, "file_size", ""),
              "text": f"[{idx + 1:02d}/{total}] 已匹配：{getattr(song, 'song_name', '')} — {getattr(song, 'singers', '')}"})
        if not connected:
            cleanup_dir(idx)
            return
        if task_cancel[idx].is_set():
            mark_terminal(idx, "failed", {
                "type": "track_error", "index": idx, "total": total, "error": "已取消",
                "text": f"失败：{label_for(idx)} — 已取消"})
            cleanup_dir(idx)
            return
        pending_download.append((idx, info))
        send({"type": "track_queued", "index": idx, "total": total, "status": "queued",
              "text": f"[{idx + 1:02d}/{total}] 等待下载：{label_for(idx)}"})

    def handle_download_done(fut):
        idx = download_futs.pop(fut)
        try:
            idx, result = fut.result()
        except Exception as exc:
            result = {"ok": False, "error": f"任务异常：{type(exc).__name__}: {exc}"}
        if idx in terminal:
            cleanup_dir(idx)
            return
        if result.get("ok") and result.get("saved"):
            mark_terminal(idx, "ok", {
                "type": "track_done", "index": idx, "total": total,
                "saved": result["saved"], "text": f"[{idx + 1:02d}/{total}] 完成：{label_for(idx)}"})
        else:
            msg = result.get("error") or "下载失败"
            mark_terminal(idx, "failed", {
                "type": "track_error", "index": idx, "total": total, "error": msg,
                "text": f"[{idx + 1:02d}/{total}] 失败：{label_for(idx)} — {msg}"})

    def expire_deadlines():
        now = time.time()
        for fut, idx in list(search_futs.items()):
            if idx in terminal:
                deadlines.pop(idx, None)
                continue
            if deadlines.get(idx, 0) and now >= deadlines[idx]:
                deadlines.pop(idx, None)
                task_cancel[idx].set()
                fut.cancel()
                mark_terminal(idx, "failed", {
                    "type": "track_error", "index": idx, "total": total,
                    "error": f"搜索超时（{int(search_timeout)} 秒）",
                    "text": f"[{idx + 1:02d}/{total}] 搜索超时：{label_for(idx)}"})
                if not connected:
                    return
        for fut, idx in list(download_futs.items()):
            if idx in terminal:
                deadlines.pop(idx, None)
                continue
            if deadlines.get(idx, 0) and now >= deadlines[idx]:
                deadlines.pop(idx, None)
                task_cancel[idx].set()
                fut.cancel()
                mark_terminal(idx, "failed", {
                    "type": "track_error", "index": idx, "total": total,
                    "error": f"下载超时（{int(download_timeout)} 秒）",
                    "text": f"[{idx + 1:02d}/{total}] 下载超时：{label_for(idx)}"})
                if not connected:
                    return

    search_pool = ThreadPoolExecutor(max_workers=search_workers, thread_name_prefix="playlist-search")
    download_pool = ThreadPoolExecutor(max_workers=download_workers, thread_name_prefix="playlist-download")
    try:
        while True:
            dispatch_downloads()
            dispatch_search()
            while True:
                try:
                    ev = event_queue.get_nowait()
                except queue.Empty:
                    break
                if ev.get("index") is not None and ev.get("index") in terminal:
                    continue
                send(ev)
                if not connected:
                    break
            if not connected:
                break
            active = list(search_futs) + list(download_futs)
            if active:
                # 事件很多时也不能跳过完成处理；事件为空才短暂等待新完成。
                done, _ = _futures_wait(active, timeout=0.05 if event_queue.empty() else 0,
                                        return_when=FIRST_COMPLETED)
                for fut in done:
                    if fut in search_futs:
                        handle_search_done(fut)
                    elif fut in download_futs:
                        handle_download_done(fut)
            # 先处理已完成结果，再判定超时，避免已完成但尚未取回的任务被误判。
            expire_deadlines()
            if not connected:
                break
            # 定期发送轻量心跳，防止群晖反向代理 / Nginx 默认 60s proxy_read_timeout 掐断长流连接
            if connected and (time.time() - last_emit_at[0]) >= 15.0:
                send({"type": "ping", "ts": int(time.time())})
                if not connected:
                    break
            if not search_futs and not download_futs and not pending_download and not pending_search:
                break
            if not active:
                continue
        finished = connected and not search_futs and not download_futs and not pending_download and not pending_search
        if finished and connected:
            send({"type": "finished", "ok": counts["ok"], "failed": counts["failed"],
                  "skipped": counts["skipped"], "total": total,
                  "elapsed": round(time.time() - t0, 2), "qq_official": False})
    finally:
        if not connected:
            for ev in task_cancel.values():
                ev.set()
            active = list(search_futs) + list(download_futs)
            for fut in active:
                fut.cancel()
            for idx in list(pending_search) + [i for i, _ in pending_download]:
                cleanup_dir(idx)
            # 给协作取消一个有限的收尾窗口；仍在执行的请求由请求超时兜底。
            if active:
                done, _ = _futures_wait(active, timeout=5.0)
                for fut in done:
                    idx = search_futs.pop(fut, None)
                    if idx is None:
                        idx = download_futs.pop(fut, None)
                    if idx is not None:
                        cleanup_dir(idx)
            search_futs.clear()
            download_futs.clear()
        search_pool.shutdown(wait=False, cancel_futures=True)
        download_pool.shutdown(wait=False, cancel_futures=True)
        with dir_lock:
            try:
                os.rmdir(run_root)
            except OSError:
                pass


def _playlist_download_one(track_info, progress=None, task_root=None, cancel_event=None,
                           stage_callback=None):
    chosen = track_info.get('chosen')
    if not chosen:
        return {"ok": False, "saved": None, "error": track_info.get("error") or "未命中目标歌曲"}
    last_err = ''
    for rank, cand in enumerate(track_info.get('candidates') or [chosen]):
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "saved": None, "error": "已取消"}
        if rank > 0 and stage_callback:
            try:
                stage_callback("retry")
            except Exception:  # noqa: BLE001
                pass
        song = cand.get('song') if isinstance(cand, dict) else cand
        if song is None:
            continue
        try:
            downloaded, client = _download_song(song, work_dir=task_root)
        except Exception as exc:
            last_err = f"下载异常：{type(exc).__name__}: {exc}"
            continue
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "saved": None, "error": "已取消"}
        if not downloaded:
            last_err = "下载结果为空"
            continue
        try:
            if stage_callback:
                stage_callback("processing")
            saved = _finalize_download(song, downloaded, client, progress=progress,
                                       task_root=task_root)
        except Exception as exc:
            last_err = f"后处理异常：{type(exc).__name__}: {exc}"
            continue
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "saved": None, "error": "已取消"}
        if saved:
            return {"ok": True, "saved": saved, "error": ""}
        last_err = "后处理没有产出文件"
    return {"ok": False, "saved": None, "error": last_err or "下载失败"}

class Handler(BaseHTTPRequestHandler):
    server_version = "MusicDLWeb/2.5"

    # -- 工具 --
    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _serve_static(self, rel_path):
        rel_path = rel_path.lstrip("/")
        if rel_path.startswith("static/"):
            rel_path = rel_path[len("static/"):]
        if rel_path in ("", "/"):
            rel_path = "index.html"
        # 防目录穿越（阻断 /static/../static.orig 等同前缀目录绕过）
        static_root = os.path.realpath(STATIC_DIR)
        full = os.path.realpath(os.path.join(static_root, rel_path))
        try:
            inside = os.path.commonpath([full, static_root]) == static_root
        except ValueError:
            inside = False
        if not inside:
            self._send_json(403, {"error": "forbidden"})
            return
        if not os.path.isfile(full):
            self._send_json(404, {"error": "not found"})
            return

        st = os.stat(full)
        # 带 ETag 协商缓存：浏览器每次会带 If-None-Match 询问，
        # 文件没变就回 304（无响应体）——既省流量，又能立刻感知改动。
        etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
        # 自有的前端资源一律走「可缓存但必须校验」：配合 ETag，未变时只回 304（几十字节），
        # 变了立刻生效。这里不能对 .css 用 max-age —— 否则 HTML/JS 已更新而 CSS 还是旧的，
        # 结构与样式错配会直接把界面弄乱（这种「新 JS + 旧 CSS」正是布局出错的常见来源）。
        cache_ctl = "no-cache" if full.endswith((".html", ".js", ".css")) else "public, max-age=3600"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_ctl)
            self.end_headers()
            return

        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.endswith((".html", ".css", ".js")):
            ctype += "; charset=utf-8"
        with open(full, "rb") as fh:
            body = fh.read()

        # 文本资源 gzip 压缩（结果按 mtime 缓存，不重复压缩）
        gz = None
        if (len(body) >= 1024
                and full.endswith((".html", ".css", ".js", ".json", ".svg"))
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()):
            gz = _gzip_cached(full, body, st.st_mtime)

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(int(st.st_mtime)))
        self.send_header("Cache-Control", cache_ctl)
        if gz is not None:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(gz)))
            self.end_headers()
            self.wfile.write(gz)
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- 音频代理：供前端 <audio> 在线试听（转发 Range，支持拖动进度） --
    def _stream_audio(self, qs):
        EXT_MIME = {
            "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "mp4": "audio/mp4",
            "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav",
            "aac": "audio/aac", "wma": "audio/x-ms-wma", "ape": "audio/x-ape",
        }
        song_id = (qs.get("id") or [""])[0]
        with SEARCH_CACHE_LOCK:
            song = SEARCH_CACHE.get(song_id)
        if song is None:
            self._send_json(404, {"error": "结果已过期，请重新搜索"})
            return

        # 已在内存中的内容（少数来源）
        contents = getattr(song, "downloaded_contents", None)
        if contents:
            try:
                data = bytes(contents)
            except Exception:  # noqa: BLE001
                data = b""
            if data:
                ext = str(getattr(song, "ext", "") or "").lstrip(".").lower()
                self.send_response(200)
                self.send_header("Content-Type", EXT_MIME.get(ext, "audio/mpeg"))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:  # noqa: BLE001
                    pass
                return

        if not _is_previewable(song):
            self._send_json(400, {"error": "该结果不支持在线试听（非直接音频地址或为 HLS 流）"})
            return

        url = song.download_url
        base_headers = {"User-Agent": "Mozilla/5.0"}
        for k, v in (getattr(song, "default_download_headers", None) or {}).items():
            try:
                base_headers[str(k)] = str(v)
            except Exception:  # noqa: BLE001
                pass
        cookies = getattr(song, "default_download_cookies", None)
        if isinstance(cookies, dict) and cookies and "Cookie" not in base_headers:
            try:
                base_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            except Exception:  # noqa: BLE001
                pass

        ctype_holder = {"v": None}

        def fetch(lo, hi):
            """取一段「有界」Range。上游对无界/超大请求的响应延迟与字节数成正比，必须切块。"""
            h = dict(base_headers)
            h["Range"] = f"bytes={lo}-{hi}"
            up = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60)
            if ctype_holder["v"] is None:
                raw = (up.headers.get("Content-Type") or "").split(";")[0].strip()
                if not raw or raw in ("application/octet-stream", "binary/octet-stream"):
                    ext = str(getattr(song, "ext", "") or "").lstrip(".").lower()
                    raw = EXT_MIME.get(ext, "application/octet-stream")
                ctype_holder["v"] = raw
            return up

        # 解析客户端请求的区间
        rng = self.headers.get("Range")
        start, end_req = 0, None
        if rng and rng.strip().lower().startswith("bytes="):
            spec = rng.strip()[6:].split(",")[0].strip()
            if "-" in spec:
                a, b = spec.split("-", 1)
                try:
                    start = int(a) if a.strip() else 0
                    end_req = int(b) if b.strip() else None
                except ValueError:
                    start, end_req = 0, None

        # 探测总长度（1 字节，极快），用于把开放式请求转成有界块
        total = None
        try:
            probe = fetch(0, 0)
            cr = probe.headers.get("Content-Range") or ""
            probe.close()
            if "/" in cr:
                total = int(cr.rsplit("/", 1)[1])
        except Exception:  # noqa: BLE001
            total = None

        if total is None:
            # 探测失败：退化为一次性直连转发
            try:
                h = dict(base_headers)
                if rng:
                    h["Range"] = rng
                up = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60)
                ctype = ctype_holder["v"]
                if not ctype:
                    raw_ct = (up.headers.get("Content-Type") or "").split(";")[0].strip()
                    if not raw_ct or raw_ct in ("application/octet-stream", "binary/octet-stream"):
                        ext = str(getattr(song, "ext", "") or "").lstrip(".").lower()
                        raw_ct = EXT_MIME.get(ext, "application/octet-stream")
                    ctype = raw_ct
                self.send_response(getattr(up, "status", 200))
                self.send_header("Content-Type", ctype or "application/octet-stream")
                for name in ("Content-Length", "Content-Range"):
                    if up.headers.get(name):
                        self.send_header(name, up.headers[name])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    b = up.read(64 * 1024)
                    if not b:
                        break
                    self.wfile.write(b)
                up.close()
            except Exception:  # noqa: BLE001
                pass
            return

        if end_req is None or end_req >= total:
            end_req = total - 1
        if start > end_req:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.end_headers()
            return

        want = end_req - start + 1
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype_holder["v"] or "application/octet-stream")
        self.send_header("Content-Length", str(want))
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end_req}/{total}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        CHUNK, pos, sent = 1024 * 1024, start, 0
        while sent < want:
            stop = min(pos + CHUNK - 1, end_req)
            try:
                up = fetch(pos, stop)
            except Exception:  # noqa: BLE001
                break
            try:
                while True:
                    b = up.read(64 * 1024)
                    if not b:
                        break
                    self.wfile.write(b)
                    sent += len(b)
            except Exception:  # noqa: BLE001
                return          # 客户端断开（如拖动进度条）
            finally:
                try:
                    up.close()
                except Exception:  # noqa: BLE001
                    pass
            pos = stop + 1

    # -- 封面代理：只允许取本次搜索结果里的 cover_url（避免成为开放代理） --
    def _cover_image(self, qs):
        rid = (qs.get("id") or [""])[0]
        with SEARCH_CACHE_LOCK:
            song = SEARCH_CACHE.get(rid)
        if song is None:
            self._send_json(404, {"error": "结果已过期，请重新搜索"})
            return
        url = getattr(song, "cover_url", None)
        if not (isinstance(url, str) and url.startswith("http")):
            self._send_json(404, {"error": "该结果没有封面"})
            return

        headers = {"User-Agent": "Mozilla/5.0"}
        try:
            upstream = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15)
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": f"封面获取失败：{type(exc).__name__}"})
            return
        try:
            data = upstream.read(4 * 1024 * 1024)     # 封面不必太大，4MB 上限
            ctype = (upstream.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
        except Exception:  # noqa: BLE001
            data, ctype = b"", "image/jpeg"
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass
        if not data:
            self._send_json(502, {"error": "封面内容为空"})
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:  # noqa: BLE001
            pass

    # -- 路由 --
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/favicon.ico":
            # 浏览器对标签页图标的兜底请求；HTML 里已声明 SVG/PNG 图标，这里再兜一手避免 404
            self._serve_static("/static/favicon.ico")
        elif path in ("/", "/index.html") or path.startswith("/static/"):
            self._serve_static(path)
        elif path == "/api/health":
            mon = MONITOR.status_payload()
            self._send_json(200, {
                "version": "2.5",
                "ready": MUSICDL_AVAILABLE,
                "sources": len(SOURCES) + len(EXTRA_SOURCES),
                "output_dir": OUTPUT_DIR,
                "error": MUSICDL_IMPORT_ERROR or None,
                "quality": quality.index_summary(),
                "soulseek": {"available": SOULSEEK.available(),
                             "reason": SOULSEEK.unavailable_reason()},
                "monitor": {
                    "active_count": mon["active_count"],
                    "total_count": len(mon["playlists"]),
                    "current_job": mon["current_job"],
                },
            })
        elif path == "/api/playlists":
            self._send_json(200, MONITOR.status_payload())
        elif path == "/api/quality/status":
            self._send_json(200, quality.index_summary())
        elif path == "/api/sources":
            unavail = discover_unavailable()
            self._send_json(200, {
                "sources": [s for s in SOURCES if s not in unavail] + list(EXTRA_SOURCES),
                "unavailable": unavail,
                "soulseek": {"available": SOULSEEK.available(),
                             "reason": SOULSEEK.unavailable_reason()},
            })
        elif path == "/api/cookies":
            self._send_json(200, credentials_payload())
        elif path == "/api/ai":
            cfg = translator.load_config(CACHE_DIR)
            # 不回传完整 api_key，只给一个掩码，避免明文四处传播
            safe = dict(cfg)
            key = safe.get("api_key") or ""
            safe["api_key_set"] = bool(key)
            safe["api_key"] = (key[:4] + "…" + key[-4:]) if len(key) > 10 else ("已设置" if key else "")
            self._send_json(200, {"config": safe, "target_langs": translator.TARGET_LANGS})
        elif path == "/api/stream":
            self._stream_audio(parse_qs(urlparse(self.path).query))
        elif path == "/api/cover":
            self._cover_image(parse_qs(urlparse(self.path).query))
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_json()
        if path == "/api/search":
            self._search(body)
        elif path == "/api/search/stream":
            self._search_stream(body)
        elif path == "/api/download":
            self._download(body)
        elif path == "/api/download/stream":
            self._download_stream(body)
        elif path == "/api/check-duplicates":
            self._check_duplicates(body)
        elif path == "/api/quality/scan":
            self._quality_scan(body)
        elif path == "/api/cookies":
            self._save_cookies(body)
        elif path == "/api/ai":
            self._save_ai(body)
        elif path == "/api/ai/test":
            self._test_ai(body)
        elif path == "/api/playlist/parse":
            self._playlist_parse(body)
        elif path == "/api/playlist/download/stream":
            self._playlist_download_stream(body)
        elif path == "/api/playlists":
            self._add_monitored_playlist(body)
        elif path == "/api/playlists/config":
            self._send_json(200, MONITOR.update_config(body))
        elif path == "/api/playlists/check":
            self._send_json(200, MONITOR.trigger_check((body or {}).get("id") or None))
        elif path == "/api/playlists/toggle":
            self._toggle_monitored_playlist(body)
        elif path == "/api/playlists/remove":
            self._send_json(200, MONITOR.remove_playlist((body or {}).get("id") or ""))
        elif path == "/api/playlists/clear-events":
            self._send_json(200, MONITOR.clear_events())
        else:
            self._send_json(404, {"error": "not found"})

    def _add_monitored_playlist(self, body):
        url = str((body or {}).get("url") or "").strip()
        sync_existing = bool((body or {}).get("sync_existing", False))
        try:
            self._send_json(200, MONITOR.add_playlist(url, sync_existing=sync_existing))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": f"歌单拉取失败：{exc}"})

    def _toggle_monitored_playlist(self, body):
        sub_id = str((body or {}).get("id") or "").strip()
        enabled = bool((body or {}).get("enabled", True))
        try:
            self._send_json(200, MONITOR.set_enabled(sub_id, enabled))
        except KeyError as exc:
            self._send_json(404, {"error": str(exc)})

    def _search(self, body):
        if not MUSICDL_AVAILABLE:
            self._send_json(503, {"error": "musicdl 依赖未安装，无法搜索：", "detail": MUSICDL_IMPORT_ERROR})
            return
        keyword = (body.get("keyword") or "").strip()
        sources = body.get("sources") or []
        if not keyword or not sources:
            self._send_json(400, {"error": "keyword 与 sources 均为必填"})
            return
        valid = [s for s in sources if s in available_sources()]
        if not valid:
            self._send_json(400, {"error": "无有效来源", "detail": f"valid sources are {available_sources()}"})
            return
        dl_valid = [s for s in valid if s not in EXTRA_SOURCES]
        ext_valid = [s for s in valid if s in EXTRA_SOURCES]
        results, errors = [], {}
        raw = {}
        try:
            if dl_valid:
                client = get_client(dl_valid)
                raw = client.search(keyword=keyword) or {}   # dict[source -> list[SongInfo]]
                for src in dl_valid:
                    if not official_active(src) or raw.get(src):
                        continue
                    try:
                        fallback = get_client([src], qq_official=False)
                        raw[src] = _search_one_source(fallback, src, keyword) or []
                    except Exception:  # noqa: BLE001
                        raw[src] = []
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"搜索异常：{type(exc).__name__}: {exc}"})
            return
        with SEARCH_CACHE_LOCK:
            for src, songs in (raw or {}).items():
                for song in songs or []:
                    results.append(serialize_song(song, _cache_song(src, song)))
        # 外挂源（Soulseek）：独立分派，单个失败不影响其它来源
        for s in ext_valid:
            try:
                songs = SOULSEEK.search(keyword)
            except Exception as exc:  # noqa: BLE001
                errors[s] = f"{type(exc).__name__}: {exc}"
                continue
            with SEARCH_CACHE_LOCK:
                for song in songs or []:
                    results.append(serialize_song(song, _cache_song(s, song)))
        if not results and errors:
            self._send_json(500, {"error": "搜索异常", "detail": errors})
            return
        self._send_json(200, {"results": results, "errors": errors or None})

    def _search_stream(self, body):
        """NDJSON 流式搜索：先实时吐运行过程（musicdl 日志 + 每来源进度），最后吐结果。"""
        def emit(obj):
            try:
                self.wfile.write((json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except Exception:  # noqa: BLE001
                return False

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        if not MUSICDL_AVAILABLE:
            emit({"type": "fatal", "error": "musicdl 依赖未安装", "detail": MUSICDL_IMPORT_ERROR})
            return

        keyword = (body.get("keyword") or "").strip()
        sources = body.get("sources") or []
        valid = [s for s in sources if s in available_sources()]
        if not keyword or not valid:
            emit({"type": "fatal", "error": "keyword 与 sources 均为必填（且需至少一个可用来源）"})
            return

        emit({"type": "phase", "text": f"关键字「{keyword}」· {len(valid)} 个来源 · 输出 {OUTPUT_DIR}"})
        dl_valid = [s for s in valid if s not in EXTRA_SOURCES]
        client = None
        if dl_valid:
            try:
                client = get_client(dl_valid)
            except Exception as exc:  # noqa: BLE001
                emit({"type": "fatal", "error": f"客户端初始化失败：{type(exc).__name__}: {exc}"})
                return

        log_fp = _open_log_tail()
        t0 = time.time()
        gathered, serialized_by_src, failed = {}, {}, {}

        def run_source(src):
            st = time.time()
            try:
                if src in EXTRA_SOURCES:
                    return src, (SOULSEEK.search(keyword) or []), time.time() - st, None
                return src, (_search_source_with_fallback(client, src, keyword) or []), time.time() - st, None
            except Exception as exc:  # noqa: BLE001
                return src, None, time.time() - st, f"{type(exc).__name__}: {exc}"

        try:
            for s in valid:
                emit({"type": "start", "source": s, "text": f"→ {s}"})
            pool = ThreadPoolExecutor(max_workers=min(len(valid), 10))
            try:
                fut_src = {pool.submit(run_source, s): s for s in valid}
                pending = set(fut_src)
                deadlines = {f: t0 + _search_timeout_for(fut_src[f], SEARCH_TIMEOUT) for f in fut_src}
                while pending:
                    finished = [f for f in pending if f.done()]
                    if not finished:
                        # 到点就不再等：卡住的来源记为超时，已经拿到的结果照常返回
                        now = time.time()
                        expired = [f for f in pending if deadlines[f] <= now]
                        for fut in expired:
                            src = fut_src[fut]
                            limit = _search_timeout_for(src, SEARCH_TIMEOUT)
                            err = f"超时（{int(limit)} 秒未返回）"
                            failed[src] = err
                            emit({"type": "error_source", "source": src, "error": err,
                                  "elapsed": round(limit, 2)})
                            pending.discard(fut)
                        if not pending:
                            break
                        for line in _drain_log(log_fp):
                            emit({"type": "log", "text": line})
                        time.sleep(0.1)
                        continue
                    for fut in finished:
                        pending.discard(fut)
                        src, songs, dur, err = fut.result()
                        dur = round(dur, 2)
                        if err is None:
                            gathered[src] = songs
                            # 每源出结果就立刻下发，前端可以边收边渲染：
                            # 慢源（网易云 40s+、酷狗 60s+）不必等所有人到齐才见结果
                            partial = []
                            with SEARCH_CACHE_LOCK:
                                for song in songs:
                                    partial.append(serialize_song(song, _cache_song(src, song)))
                            serialized_by_src[src] = partial
                            emit({"type": "done_source", "source": src, "count": len(songs),
                                  "elapsed": dur, "results": partial})
                        else:
                            failed[src] = err
                            emit({"type": "error_source", "source": src, "error": err, "elapsed": dur})
                    for line in _drain_log(log_fp):
                        emit({"type": "log", "text": line})
            finally:
                # 不等待卡住的线程，请求立即返回；线程随进程结束
                pool.shutdown(wait=False, cancel_futures=True)
        finally:
            for line in _drain_log(log_fp):
                emit({"type": "log", "text": line})
            if log_fp:
                try:
                    log_fp.close()
                except Exception:  # noqa: BLE001
                    pass

        results = [item for items in serialized_by_src.values() for item in items]

        emit({
            "type": "finished",
            "total": len(results),
            "ok_sources": len(gathered),
            "failed_sources": failed,
            "elapsed": round(time.time() - t0, 2),
            "results": results,
        })

    def _save_cookies(self, body):
        """严格校验并保存凭证；任何字段未正确配置均直接拦截，不落盘。"""
        if not MUSICDL_AVAILABLE:
            self._send_json(503, {"error": "musicdl 依赖未安装"})
            return
        data, field_errors = validate_and_build_credentials(body or {})
        if field_errors:
            first_msg = next(iter(field_errors.values()))
            self._send_json(400, {"error": first_msg, "field_errors": field_errors})
            return
        save_credentials(body or {}, prevalidated_data=data)
        unavail = discover_unavailable()          # 重新跑一遍探测
        payload = credentials_payload()
        payload["available"] = len([s for s in SOURCES if s not in unavail])
        payload["unavailable"] = len(unavail)
        self._send_json(200, payload)

    def _ai_payload(self):
        cfg = translator.load_config(CACHE_DIR)
        safe = dict(cfg)
        key = safe.get("api_key") or ""
        safe["api_key_set"] = bool(key)
        safe["api_key"] = (key[:4] + "…" + key[-4:]) if len(key) > 10 else ("已设置" if key else "")
        return {"config": safe, "target_langs": translator.TARGET_LANGS}

    def _prepare_and_validate_ai(self, body):
        """解析并校验 AI 配置字段，返回 (candidate_cfg, field_errors, is_disable_only)。"""
        old = translator.load_config(CACHE_DIR)
        incoming = dict(body or {})
        enabled = bool(incoming.get("enabled", old.get("enabled", False)))
        base_url = str(incoming.get("base_url") if "base_url" in incoming else (old.get("base_url") or "")).strip()
        model = str(incoming.get("model") if "model" in incoming else (old.get("model") or "")).strip()
        target_lang = str(incoming.get("target_lang") if "target_lang" in incoming else (old.get("target_lang") or "中文")).strip()
        embed_bilingual = bool(incoming.get("embed_bilingual", old.get("embed_bilingual", True)))
        translate_lyrics = bool(incoming.get("translate_lyrics", old.get("translate_lyrics", True)))

        raw_key = str(incoming.get("api_key") or "").strip()
        old_key = str(old.get("api_key") or "").strip()
        field_errors = {}

        if not raw_key:
            api_key = old_key
        elif "…" in raw_key or raw_key == "已设置":
            if old_key:
                api_key = old_key
            else:
                api_key = ""
                field_errors["api_key"] = "请填写完整的真实 API Key，不能填入掩码"
        else:
            api_key = raw_key

        # 允许用户单纯「关闭已启用的 AI 翻译开关」（避免密钥过期后无法关闭开关）
        is_disable_only = (
            bool(old.get("enabled"))
            and not enabled
            and not raw_key
            and (not base_url or base_url == str(old.get("base_url") or "").strip())
            and (not model or model == str(old.get("model") or "").strip())
        )
        if is_disable_only:
            cfg = dict(old)
            cfg["enabled"] = False
            cfg["embed_bilingual"] = embed_bilingual
            if target_lang in translator.TARGET_LANGS:
                cfg["target_lang"] = target_lang
            return cfg, {}, True

        parsed_u = urlparse(base_url) if base_url else None
        host = (parsed_u.hostname or "") if parsed_u else ""
        if (not base_url
                or any(c.isspace() for c in base_url)
                or parsed_u.scheme not in ("http", "https")
                or not host
                or (host != "localhost" and "." not in host and ":" not in host)):
            field_errors["base_url"] = "API 地址未正确配置（需为完整的 http:// 或 https:// 地址）"

        if not model or any(c.isspace() for c in model):
            field_errors["model"] = "模型名称未正确配置（不能为空或包含空格）"

        if "api_key" not in field_errors:
            if not api_key or len(api_key) < 4 or any(c.isspace() for c in api_key):
                field_errors["api_key"] = "请填写有效的 API Key"

        if target_lang not in translator.TARGET_LANGS:
            field_errors["target_lang"] = "目标语言无效，请从列表中选择"

        cfg = dict(old)
        cfg.update({
            "enabled": enabled,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "target_lang": target_lang,
            "translate_lyrics": translate_lyrics,
            "embed_bilingual": embed_bilingual,
        })
        return cfg, field_errors, False

    def _save_ai(self, body):
        """保存 AI 翻译配置：字段未正确配置或接口连通性测试不通过时一律不保存。"""
        incoming = dict(body or {})
        if incoming.get("clear_api_key"):
            old = translator.load_config(CACHE_DIR)
            cleared = dict(old)
            cleared["enabled"] = False
            cleared["api_key"] = ""
            translator.save_config(CACHE_DIR, cleared)
            self._send_json(200, self._ai_payload())
            return

        cfg, field_errors, is_disable_only = self._prepare_and_validate_ai(incoming)
        if field_errors:
            first_msg = next(iter(field_errors.values()))
            self._send_json(400, {"ok": False, "error": first_msg, "field_errors": field_errors})
            return

        if is_disable_only:
            translator.save_config(CACHE_DIR, cfg)
            self._send_json(200, {**self._ai_payload(), "ok": True, "tested": False})
            return

        ok, msg = translator.test_config(cfg)
        if not ok:
            self._send_json(400, {
                "ok": False,
                "error": f"连接测试未通过，配置未保存：{msg}",
                "test_message": msg,
            })
            return

        translator.save_config(CACHE_DIR, cfg)
        self._send_json(200, {**self._ai_payload(), "ok": True, "tested": True, "test_message": msg})

    def _test_ai(self, body):
        """连通性测试：先做字段校验，再实测模型响应。"""
        cfg, field_errors, _ = self._prepare_and_validate_ai({**dict(body or {}), "enabled": True})
        if field_errors:
            first_msg = next(iter(field_errors.values()))
            self._send_json(400, {"ok": False, "message": first_msg, "field_errors": field_errors})
            return
        ok, msg = translator.test_config(cfg)
        self._send_json(200 if ok else 400, {"ok": ok, "message": msg})

    def _quality_scan(self, body):
        """批量校验 OUTPUT_DIR 下的音频是否真无损。"""
        try:
            limit = int(body.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(limit, 5000))
        force = bool(body.get("force"))
        results = []
        summary = {"true_lossless": 0, "lossy_transcoded": 0, "lossy": 0, "unknown": 0}
        try:
            for res in quality.scan(OUTPUT_DIR, limit=limit, force=force):
                results.append(res)
                v = res.get("verdict") or "unknown"
                summary[v] = summary.get(v, 0) + 1
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"扫描异常：{type(exc).__name__}: {exc}"})
            return
        self._send_json(200, {
            "results": results,
            "summary": summary,
            "index": quality.INDEX_FILE,
            "output_dir": OUTPUT_DIR,
        })

    def _check_duplicates(self, body):
        """下载前查重：前端把待下载条目的 id 列表发来，服务端比对曲库。

        返回 {items: [{id, duplicate, hits, hit_count}], library_count}。
        曲库就是 MUSICDL_OUTPUT 下的音频文件（文件名 / 标签标题命中为主）。
        """
        ids = body.get("ids")
        if ids is None and body.get("id"):
            ids = [body.get("id")]
        ids = [str(i) for i in (ids or [])]
        if not ids:
            self._send_json(400, {"error": "ids 必填"})
            return
        pairs = []
        missing = []
        with SEARCH_CACHE_LOCK:
            for rid in ids:
                song = SEARCH_CACHE.get(rid)
                if song is None:
                    missing.append(rid)
                else:
                    pairs.append((rid, song))
        try:
            items = check_duplicates(pairs)
            lib_count = len(library_index())
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"查重异常：{type(exc).__name__}: {exc}"})
            return
        payload = {
            "items": items,
            "library_count": lib_count,
            "output_dir": OUTPUT_DIR,
            "missing": missing,
        }
        if missing:
            payload["warning"] = "部分结果已过期，请重新搜索后再下载"
        self._send_json(200, payload)

    def _playlist_parse(self, body):
        source = str(body.get("source") or "").strip().lower()
        value = body.get("value")
        if value is None:
            value = body.get("text") if source == "txt" else body.get("url")
        value = str(value or "").strip()
        if not source or not value:
            self._send_json(400, {"error": "source 与 value 均为必填"})
            return
        try:
            parsed = playlist.parse_playlist(source, value)
        except Exception as exc:
            self._send_json(400, {"error": f"歌单解析失败：{type(exc).__name__}: {exc}"})
            return
        self._send_json(200, parsed)

    def _playlist_download_stream(self, body):
        def emit(obj):
            try:
                self.wfile.write((json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except Exception:
                return False

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        if not MUSICDL_AVAILABLE:
            emit({"type": "fatal", "error": "musicdl 依赖未安装"})
            return
        source = str(body.get("source") or "").strip().lower()
        value = body.get("value")
        if value is None:
            value = body.get("text") if source == "txt" else body.get("url")
        value = str(value or "").strip()
        if not source or not value:
            emit({"type": "fatal", "error": "source 与 value 均为必填"})
            return
        try:
            parsed = playlist.parse_playlist(source, value)
        except Exception as exc:
            emit({"type": "fatal", "error": f"歌单解析失败：{type(exc).__name__}: {exc}"})
            return
        tracks = parsed.get("tracks") or []
        if not tracks:
            emit({"type": "fatal", "error": "歌单里没有歌曲"})
            return
        raw_indices = body.get("indices")
        if isinstance(raw_indices, list):
            seen_idx = set()
            picked = []
            for i in raw_indices:
                try:
                    ii = int(i)
                except (TypeError, ValueError):
                    continue
                if 0 <= ii < len(tracks) and ii not in seen_idx:
                    seen_idx.add(ii)
                    picked.append(tracks[ii])
            tracks = picked
            if not tracks:
                emit({"type": "fatal", "error": "请至少选择一首歌曲"})
                return
        total = len(tracks)
        emit({"type": "playlist", "name": parsed.get("name"), "source": source, "total": total, "tracks": tracks})
        sources = _playlist_sources_for(source, available_sources())
        if not sources:
            emit({"type": "fatal", "error": "没有可用的音乐来源"})
            return
        emit({"type": "log", "text": f"歌单「{parsed.get('name')}」共 {total} 首；来源 {', '.join(sources)}"})

        def label_for(idx):
            t = tracks[idx]
            return t.get("raw_title") or t.get("title") or f"第 {idx + 1} 首"

        def search_fn(idx, track, task_dir, cancel_event):
            return _playlist_search_tracks([track], sources, task_dir=task_dir,
                                           cancel_event=cancel_event)[0]

        def download_fn(idx, info, task_dir, cancel_event, events):
            def on_log(msg):
                events.put({"type": "log", "index": idx, "total": total,
                            "text": f"[{idx + 1:02d}/{total}] {label_for(idx)}：{msg}"})
            def on_stage(stage):
                if cancel_event.is_set():
                    return
                if stage == "processing":
                    events.put({"type": "track_processing", "index": idx, "total": total,
                                "text": f"[{idx + 1:02d}/{total}] 正在后处理：{label_for(idx)}"})
                elif stage == "retry":
                    events.put({"type": "track_retry", "index": idx, "total": total,
                                "text": f"[{idx + 1:02d}/{total}] 换源重试：{label_for(idx)}"})
            return _playlist_download_one(info, progress=on_log, task_root=task_dir,
                                          cancel_event=cancel_event, stage_callback=on_stage)

        # 单曲搜索内部严格在 PLAYLIST_TRACK_TIMEOUT 收尾并返回部分候选；外层守护多留 25 秒余量绝不抢跑腰斩
        _playlist_run_pipeline(tracks, sources, emit, search_fn, download_fn,
                               PLAYLIST_SEARCH_WORKERS, PLAYLIST_DOWNLOAD_WORKERS,
                               PLAYLIST_DOWNLOAD_QUEUE,
                               search_timeout=PLAYLIST_TRACK_TIMEOUT + 25.0,
                               download_timeout=PLAYLIST_DOWNLOAD_TIMEOUT)

    def _download(self, body):
        if not MUSICDL_AVAILABLE:
            self._send_json(503, {"error": "musicdl 依赖未安装，无法下载：", "detail": MUSICDL_IMPORT_ERROR})
            return
        song_id = body.get("id") or (body.get("song") or {}).get("id")
        with SEARCH_CACHE_LOCK:
            song = SEARCH_CACHE.get(song_id)
        if song is None:
            self._send_json(404, {"error": "结果已过期，请重新搜索后再下载"})
            return
        client = None
        try:
            if getattr(song, "source", "") == "Soulseek":
                downloaded = _soulseek_download(song)
            else:
                downloaded, client = _download_song(song)
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"下载异常：{type(exc).__name__}: {exc}"})
            return
        saved = _finalize_download(song, downloaded, client)
        self._send_json(200, {"saved": saved, "count": len(saved)})

    def _download_stream(self, body):
        """NDJSON 流式下载：真实字节进度 + musicdl 日志，前端把进度画成圆环。"""
        def emit(obj):
            try:
                self.wfile.write((json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except Exception:  # noqa: BLE001
                return False

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        if not MUSICDL_AVAILABLE:
            emit({"type": "fatal", "error": "musicdl 依赖未安装"})
            return

        song_id = body.get("id") or (body.get("song") or {}).get("id")
        with SEARCH_CACHE_LOCK:
            song = SEARCH_CACHE.get(song_id)
        if song is None:
            emit({"type": "fatal", "error": "结果已过期，请重新搜索后再下载"})
            return

        title = getattr(song, "song_name", None) or "unknown"
        artist = getattr(song, "singers", None) or ""
        emit({"type": "phase", "text": f"{title} — {artist}".strip(" —")})
        emit({"type": "progress", "pct": 5, "text": "准备"})

        log_fp = _open_log_tail()
        is_soulseek = getattr(song, "source", "") == "Soulseek"
        try:
            emit({"type": "progress", "pct": 12, "text": "初始化客户端"})
            client = None
            if not is_soulseek:
                try:
                    client = get_client([song.source])
                except Exception as exc:  # noqa: BLE001
                    emit({"type": "fatal", "error": f"客户端初始化失败：{type(exc).__name__}: {exc}"})
                    return

            expected = _parse_size_bytes(getattr(song, "file_size", ""))
            size_txt = f"{expected / 1048576:.1f} MB" if expected else "大小未知"
            emit({"type": "progress", "pct": 18, "text": f"开始下载（{size_txt}）"})

            box = {}

            def worker():
                try:
                    if is_soulseek:
                        def cb(done, total, state):
                            total = total or 0
                            box["pct"] = (18 + int(min(done / total, 1.0) * 56)
                                          if total else 45)
                            box["text"] = (f"下载中 {done / 1048576:.1f} / "
                                           f"{total / 1048576:.1f} MB" if total
                                           else f"下载中 {done / 1048576:.1f} MB")
                            box["state"] = state
                        box["result"] = SOULSEEK.download(song, progress=cb)
                    else:
                        box["result"], box["client"] = _download_song(song, client=client)
                except Exception as exc:  # noqa: BLE001
                    box["error"] = f"{type(exc).__name__}: {exc}"

            started = time.time()
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            while th.is_alive():
                for line in _drain_log(log_fp):
                    emit({"type": "log", "text": line})
                if is_soulseek:
                    emit({"type": "progress", "pct": box.get("pct", 45),
                          "text": box.get("text", "Soulseek 下载中")})
                else:
                    got = _watch_size(WORK_DIR, started - 1)
                    if expected > 0:
                        pct = 18 + int(min(got / expected, 1.0) * 56)          # 18% → 74%
                        text = f"下载中 {got / 1048576:.1f} / {expected / 1048576:.1f} MB"
                    else:
                        pct, text = 45, f"下载中 {got / 1048576:.1f} MB"
                    emit({"type": "progress", "pct": pct, "text": text})
                time.sleep(0.4)
            th.join()
            for line in _drain_log(log_fp):
                emit({"type": "log", "text": line})

            if "error" in box:
                emit({"type": "fatal", "error": f"下载失败：{box['error']}"})
                return
            client = box.get("client", client)

            if is_soulseek:
                song.save_path = box.get("result")
                downloaded = [song]
            else:
                downloaded = box.get("result")

            emit({"type": "progress", "pct": 78, "text": "音频下载完成"})
            emit({"type": "progress", "pct": 82, "text": "刮削元数据…"})

            # 把刮削/翻译过程实时写进下载日志（前端那块的输出窗口）
            def on_step(msg):
                emit({"type": "log", "text": msg})

            saved = _finalize_download(song, downloaded, client, progress=on_step)

            emit({"type": "progress", "pct": 94, "text": "写入标签…"})
            for line in _drain_log(log_fp):
                emit({"type": "log", "text": line})
            for s in saved:
                if s.get("tags_written"):
                    emit({"type": "log",
                          "text": f"已写入标签 {len(s['tags_written'])} 项："
                                  + "、".join(s["tags_written"])})
                if s.get("cover_embedded"):
                    emit({"type": "log", "text": "封面：已嵌入音频文件"})
                if s.get("quality"):
                    q = s["quality"]
                    labels = {"true_lossless": "真无损", "lossy_transcoded": "疑似有损转码",
                              "lossy": "有损格式", "unknown": "无法判定"}
                    parts = [labels.get(q.get("verdict"), "无法判定")]
                    if q.get("sample_rate"):
                        parts.append(f"{q.get('sample_rate')}Hz")
                    if q.get("bits"):
                        parts.append(f"{q.get('bits')}bit")
                    emit({"type": "log",
                          "text": "真伪检测：" + " / ".join(parts)
                                  + (f"（{q.get('reason')}）" if q.get("reason") else "")})
                if s.get("translated"):
                    emit({"type": "log",
                          "text": f"AI 翻译：已写入{ s.get('translated_lang') or ''}歌词"})
                elif s.get("translate_error"):
                    emit({"type": "log", "text": f"AI 翻译跳过：{s['translate_error']}"})
                emit({"type": "log", "text": "歌词已写入音频标签，并删除同名 .lrc"
                      if s.get("lyrics_embedded") else "未找到歌词，跳过嵌入"})
                emit({"type": "log", "text": f"→ {s.get('save_path')}"})

            emit({"type": "progress", "pct": 100, "text": "完成"})
            emit({"type": "finished", "saved": saved, "count": len(saved)})
        finally:
            if log_fp:
                try:
                    log_fp.close()
                except Exception:  # noqa: BLE001
                    pass

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] %s - %s\n" % (self.address_string(), fmt % args))


def _monitor_check_library(track, upgrade_quality=False):
    """歌单监控搜索前的毫秒级曲库查重：已在库内（且无需无损升级）直接跳过。"""
    want = dedup.build_song_profile(
        track.get("title") or "",
        track.get("artist") or "",
        track.get("album") or "",
        duration=track.get("duration_s") or 0,
        ext="flac" if upgrade_quality else "",
    )
    for item in library_index():
        match = dedup.compare_profiles(want, item["profile"])
        if not match:
            continue
        if match["kind"] == "exact":
            return True, f"已在曲库：{item['filename']}"
        if not upgrade_quality and match["kind"] in ("upgrade", "similar"):
            return True, f"已在曲库：{item['filename']}"
    return False, ""


def _monitor_download_track(track, sources, upgrade_quality=False):
    """歌单监控发现新歌后的自动搜索 + 版本校验 + 最高音质下载（兼容 2.4 官方通道）。"""
    if not MUSICDL_AVAILABLE:
        return {"status": "fail", "detail": "musicdl 未安装"}

    avail = available_sources()
    valid = [s for s in (sources or []) if s in avail]
    if not valid:
        valid = [s for s in playlist_watcher.DEFAULT_SOURCES if s in avail] or avail[:3]
    if not valid:
        return {"status": "fail", "detail": "无可用音源"}

    kw = dedup.build_search_keyword(track.get("title") or "", track.get("artist") or "")
    if not kw:
        return {"status": "fail", "detail": "曲目名为空"}

    dl_valid = [s for s in valid if s not in EXTRA_SOURCES]
    client = get_client(dl_valid, search_size=2) if dl_valid else None

    def run_one(src):
        try:
            if src in EXTRA_SOURCES:
                return SOULSEEK.search(kw) or []
            res = _search_one_source(client, src, kw) or []
            if not res and official_active(src):
                fb = get_client([src], qq_official=False, search_size=2)
                res = _search_one_source(fb, src, kw) or []
            return res
        except Exception:  # noqa: BLE001
            return []

    candidates = []
    max_wait = max(_search_timeout_for(s, SEARCH_TIMEOUT) for s in valid)
    deadline = time.time() + max_wait
    pool = ThreadPoolExecutor(max_workers=min(len(valid), 6))
    try:
        futs = [pool.submit(run_one, s) for s in valid]
        pending = set(futs)
        while pending:
            done = [f for f in pending if f.done()]
            if not done:
                if time.time() > deadline:
                    break
                time.sleep(0.2)
                continue
            for f in done:
                pending.discard(f)
                candidates.extend(f.result() or [])
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    best = dedup.pick_best_candidate(
        candidates,
        track.get("title") or "",
        track.get("artist") or "",
        track.get("album") or "",
        target_duration_s=track.get("duration_s") or 0,
    )
    if best is None:
        return {"status": "fail", "detail": "未搜到同版本音源"}

    want_real = _song_profile(best)
    for item in library_index():
        match = dedup.compare_profiles(want_real, item["profile"])
        if not match:
            continue
        if match["kind"] == "exact" or (not upgrade_quality and match["kind"] in ("upgrade", "similar")):
            return {"status": "skipped", "detail": f"已在曲库：{item['filename']}"}

    with _DOWNLOAD_LOCK:
        dl_client = None
        if getattr(best, "source", "") == "Soulseek":
            downloaded = _soulseek_download(best)
        else:
            dl_client = get_client([best.source])
            downloaded = dl_client.download(song_infos=[best])
        saved = _finalize_download(best, downloaded, dl_client)

    if not saved or not saved[0].get("save_path") or not os.path.isfile(saved[0]["save_path"]):
        return {"status": "fail", "detail": "文件落盘失败"}

    sp = saved[0]["save_path"]
    mb = os.path.getsize(sp) / 1048576
    ext = os.path.splitext(sp)[1].lstrip(".").upper() or "AUDIO"
    src_zh = scraper.source_label(getattr(best, "source", ""))
    return {"status": "done", "detail": f"{ext} · {mb:.1f} MB · {src_zh}", "path": sp}


MONITOR = playlist_watcher.PlaylistMonitor(
    CACHE_DIR,
    get_creds_fn=load_credentials,
    check_library_fn=_monitor_check_library,
    download_track_fn=_monitor_download_track,
)


def _warmup():
    """后台预热：来源探测、夸克来源统计与首个客户端构造，避免首个请求干等。"""
    try:
        discover_unavailable()
    except Exception:  # noqa: BLE001
        pass
    try:
        _quark_scope()          # 约 230ms 的一次性扫描，提前算掉
    except Exception:  # noqa: BLE001
        pass
    try:
        srcs = available_sources()[:3]
        if srcs:
            get_client(srcs)
    except Exception:  # noqa: BLE001
        pass


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[MusicDL Web] listening on http://{HOST}:{PORT}")
    print(f"[MusicDL Web] musicdl available: {MUSICDL_AVAILABLE}" +
          ("" if MUSICDL_AVAILABLE else f"  ({MUSICDL_IMPORT_ERROR})"))
    print(f"[MusicDL Web] sources: {len(SOURCES)}  output: {OUTPUT_DIR}")
    threading.Thread(target=_warmup, daemon=True).start()
    MONITOR.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

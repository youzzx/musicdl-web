#!/usr/bin/env python3
"""歌单解析与歌曲匹配（QQ音乐 / 酷狗音乐 / 网易云音乐 / TXT）。

只做「解析 + 匹配打分」两件事，不负责下载：
  - parse_playlist(source, value) -> {"name", "source", "tracks": [{title, version, artists, ...}]}
  - match_score(wanted, result)   -> 分数（0 表示不是目标歌曲）
  - pick_best(candidates, wanted) -> 音质最好的命中项

整份文件不依赖 musicdl，方便离线单测。
"""
import json
import re
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _http(url, headers=None, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=dict({"User-Agent": UA}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            import gzip
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def _json(url, headers=None, data=None, timeout=20):
    return json.loads(_http(url, headers, data, timeout))


# ---------------------------------------------------------------------------
# 版本识别：Live / 伴奏 / Remix / 纯音乐 / 加速 / 降速 …
# ---------------------------------------------------------------------------
VERSION_PATTERNS = [
    ("live", r"live|现场|演唱会|音乐会|unplugged"),
    ("instrumental", r"伴奏|纯音乐|instrumental|inst\.|karaoke|卡拉ok|off\s*vocal"),
    ("remix", r"remix|dj版|dj\s*mix|舞曲版|混音|串烧"),
    ("cover", r"翻唱|cover|女声版|男声版"),
    ("acoustic", r"acoustic|吉他版|钢琴版|piano"),
    ("speed", r"加速|降速|sped\s*up|speed\s*up|slowed|0\.\d+x|\d\.\d+x|倍速"),
    ("demo", r"demo|小样"),
    ("remaster", r"remaster|重制|新版|版"),
]


def extract_version(title):
    """从歌名里的括号补充提取版本标签（live / instrumental / remix…），无则空串。"""
    t = str(title or "")
    supplements = re.findall(r"[\(（\[【\{]([^\)）\]】\}]*)[\)）\]】\}]", t)
    joined = " ".join(supplements).casefold()
    # 没有括号补充时，也看歌名里直接带的词
    scope = joined or t.casefold()
    for name, pat in VERSION_PATTERNS:
        if re.search(pat, scope):
            return name
    return ""


def clean_title(title):
    """去掉括号补充，留下用于搜索/比对的主标题。"""
    t = str(title or "")
    t = re.sub(r"[\(（\[【\{][^\)）\]】\}]*[\)）\]】\}]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------------------
# QQ音乐歌单
# ---------------------------------------------------------------------------
def parse_qq(value):
    playlist_id = ""
    m = re.search(r"[?&]id=(\d+)", str(value))
    if m:
        playlist_id = m.group(1)
    else:
        m = re.search(r"/(\d+)(?:\.html?)?/?$", str(value).rstrip("/"))
        if m:
            playlist_id = m.group(1)
    if not playlist_id and str(value).strip().isdigit():
        playlist_id = str(value).strip()
    if not playlist_id:
        raise ValueError("无法从链接识别 QQ音乐歌单 ID")

    url = ("https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg"
           "?disstid=%s&type=1&json=1&utf8=1&onlysong=0&format=json" % playlist_id)
    obj = _json(url, {"Referer": "https://y.qq.com/n/ryqq/playlist/%s" % playlist_id})
    cds = obj.get("cdlist") or []
    if not cds:
        raise ValueError("QQ音乐歌单不存在或不可访问（接口 code=%s）" % obj.get("code"))
    cd = cds[0]
    tracks = []
    for s in cd.get("songlist") or []:
        name = s.get("songname") or s.get("title") or s.get("name") or ""
        album_obj = s.get("album") if isinstance(s.get("album"), dict) else {}
        tracks.append({
            "title": clean_title(name) or str(name),
            "version": extract_version(name),
            "artists": [x.get("name") for x in (s.get("singer") or [])
                        if isinstance(x, dict) and x.get("name")],
            "raw_title": name,
            "mid": s.get("songmid") or s.get("mid"),
            "album": album_obj.get("title") or album_obj.get("name") or s.get("albumname") or "",
            "albummid": album_obj.get("mid") or s.get("albummid") or "",
            "duration_s": int(float(s.get("interval") or 0)),
        })
    return {"name": cd.get("dissname") or ("QQ歌单 %s" % playlist_id),
            "source": "qq", "playlist_id": playlist_id, "tracks": tracks}


# ---------------------------------------------------------------------------
# 网易云音乐歌单
# ---------------------------------------------------------------------------
def _netease_songs(ids, headers):
    """按 id 批量取歌曲详情（歌单接口只返回前 10 首完整信息）。"""
    if not ids:
        return []
    c = urllib.parse.quote(json.dumps([{"id": int(i)} for i in ids]))
    obj = _json("https://music.163.com/api/v3/song/detail?c=" + c, headers)
    return obj.get("songs") or []


def parse_netease(value):
    playlist_id = ""
    m = re.search(r"[?&#]id=(\d+)", str(value))
    if m:
        playlist_id = m.group(1)
    else:
        m = re.search(r"/(\d+)(?:\.html?)?/?$", str(value).rstrip("/"))
        if m:
            playlist_id = m.group(1)
    if not playlist_id and str(value).strip().isdigit():
        playlist_id = str(value).strip()
    if not playlist_id:
        raise ValueError("无法从链接识别网易云歌单 ID")

    headers = {"Referer": "https://music.163.com/"}
    obj = _json("https://music.163.com/api/v6/playlist/detail?id=%s" % playlist_id, headers)
    pl = obj.get("playlist") or {}
    if not pl:
        raise ValueError("网易云歌单不存在或不可访问（接口 code=%s）" % obj.get("code"))

    full = {int(s["id"]): s for s in (pl.get("tracks") or []) if s.get("id") is not None}
    ids = []
    for t in pl.get("trackIds") or []:
        try:
            ids.append(int(t.get("id")))
        except (TypeError, ValueError):
            continue
    missing = [i for i in ids if i not in full]
    for i in range(0, len(missing), 100):
        for s in _netease_songs(missing[i:i + 100], headers):
            if s.get("id") is not None:
                full[int(s["id"])] = s

    tracks = []
    for i in ids:
        s = full.get(i)
        if not s:
            continue
        name = s.get("name") or ""
        extra = " ".join((s.get("alia") or []) + (s.get("tns") or []))
        al_obj = s.get("al") if isinstance(s.get("al"), dict) else {}
        tracks.append({
            "title": clean_title(name) or str(name),
            "version": extract_version(name) or extract_version(extra),
            "artists": [a.get("name") for a in (s.get("ar") or [])
                        if isinstance(a, dict) and a.get("name")],
            "raw_title": name,
            "id": s.get("id"),
            "album": al_obj.get("name") or "",
            "cover_url": al_obj.get("picUrl") or "",
            "duration_s": int(float(s.get("dt") or 0) / 1000.0),
        })
    return {"name": pl.get("name") or ("网易云歌单 %s" % playlist_id),
            "source": "netease", "playlist_id": playlist_id, "tracks": tracks}


# ---------------------------------------------------------------------------
# 酷狗音乐歌单
# ---------------------------------------------------------------------------
def _kugou_signature(api_url):
    import hashlib
    query = api_url.split("?", 1)[1]
    raw = "OIlwieks28dk2k092lksi2UIkp" + "".join(sorted(query.split("&"))) + "OIlwieks28dk2k092lksi2UIkp"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def parse_kugou(value):
    playlist_id = ""
    m = re.search(r"special/single/(\d+)", str(value))
    if m:
        playlist_id = m.group(1)
    else:
        m = re.search(r"[?&]id=(\d+)", str(value))
        if m:
            playlist_id = m.group(1)
    if not playlist_id and str(value).strip().isdigit():
        playlist_id = str(value).strip()
    if not playlist_id:
        raise ValueError("无法从链接识别酷狗歌单 ID（形如 .../yy/special/single/<id>.html）")

    headers = {
        "User-Agent": "Android9-AndroidPhone-11239-18-0-playlist-wifi",
        "x-router": "pubsongscdn.kugou.com",
        "mid": "239526275778893399526700786998289824956",
        "dfid": "-",
        "clienttime": str(int(__import__("time").time())),
    }
    info = []
    for page in range(1, 30):
        api = ("http://gatewayretry.kugou.com/v2/get_other_list_file"
               "?specialid=%s&need_sort=1&module=CloudMusic&clientver=11239&pagesize=300"
               "&specalidpgc=%s&userid=0&page=%d&type=0&area_code=1&appid=1005"
               % (playlist_id, playlist_id, page))
        obj = _json(api + "&signature=" + _kugou_signature(api), headers)
        data = obj.get("data") or {}
        batch = data.get("info") or []
        if not batch:
            break
        info.extend(batch)
        if float(data.get("count") or 0) <= len(info):
            break
    if not info:
        raise ValueError("酷狗歌单不存在或不可访问")

    tracks = []
    for s in info:
        name = s.get("name") or s.get("filename") or ""
        artists = [a.get("name") for a in (s.get("singerinfo") or [])
                   if isinstance(a, dict) and a.get("name")]
        if not artists and s.get("singername"):
            artists = [s["singername"]]
        # 酷狗 name 形如「歌手 - 歌名 (版本)」：先按第一个 " - " 拆出歌名与缺失歌手
        title = clean_title(name) or str(name)
        if " - " in name:
            left, right = name.split(" - ", 1)
            if left.strip() and right.strip():
                if not artists:
                    artists = [a.strip() for a in re.split(r"[、,&/]| feat\.? | ft\.? ", left)
                               if a.strip()]
                title = clean_title(right) or title
        tracks.append({
            "title": title,
            "version": extract_version(name),
            "artists": artists,
            "raw_title": name,
            "hash": s.get("hash"),
            "album": s.get("album_name") or "",
            "duration_s": int(float(s.get("duration") or 0) or (float(s.get("timelen") or 0) / 1000.0)),
        })
    return {"name": "酷狗歌单 %s" % playlist_id,
            "source": "kugou", "playlist_id": playlist_id, "tracks": tracks}


# ---------------------------------------------------------------------------
# TXT 歌单：每行一首，支持「歌名 - 歌手」「歌名_歌手」「歌名 歌手」与纯歌名
# ---------------------------------------------------------------------------
def parse_txt(text):
    tracks = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        title, artists = line, []
        # 优先按分隔符切： - / — / _ / /
        parts = re.split(r"\s+[-—–]\s+|[_|｜]\s*|\s*/\s*", line, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            title, artist_part = parts[0].strip(), parts[1].strip()
            artists = [a.strip() for a in re.split(r"[,，、&/]| feat\.? | ft\.? ", artist_part)
                       if a.strip()]
        tracks.append({
            "title": clean_title(title) or title,
            "version": extract_version(line),
            "artists": artists,
            "raw_title": line,
        })
    if not tracks:
        raise ValueError("TXT 歌单里没有可解析的歌曲行")
    return {"name": "TXT 歌单", "source": "txt", "tracks": tracks}


def parse_playlist(source, value):
    """统一入口：source ∈ qq|netease|kugou|txt。"""
    source = str(source or "").strip().lower()
    if source == "qq":
        return parse_qq(value)
    if source == "netease":
        return parse_netease(value)
    if source == "kugou":
        return parse_kugou(value)
    if source == "txt":
        return parse_txt(value)
    raise ValueError("不支持歌单来源：%s（支持 qq / netease / kugou / txt）" % source)


# ---------------------------------------------------------------------------
# 匹配打分：歌名 + 版本 + 歌手
# ---------------------------------------------------------------------------
def _norm(s):
    import unicodedata
    t = unicodedata.normalize("NFKC", str(s or "")).casefold()
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _norm_title(s):
    return _norm(clean_title(s))


def _artist_set(artists):
    out = set()
    for a in artists or []:
        a = _norm(a)
        if a:
            out.add(a)
    return out


def match_score(wanted, result, min_title=0.62):
    """给一条搜索结果打分，0 表示不是目标歌曲。

    wanted / result 都是 dict：title、version、artists（artists 可为字符串或列表）。
    分数构成：歌名相似度（0..1）+ 版本一致（+0.35）/冲突（-0.5）+ 歌手命中（+0.25）。
    """
    wt = _norm_title(wanted.get("title"))
    rt = _norm_title(result.get("song_name") or result.get("title"))
    if not wt or not rt:
        return 0.0

    # 歌名相似度：用字符二元组 Dice 系数，避免依赖第三方库
    def bigrams(s):
        return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}
    a, b = bigrams(wt), bigrams(rt)
    sim = 2 * len(a & b) / (len(a) + len(b)) if (a or b) else 0.0
    if wt == rt:
        sim = 1.0
    elif wt in rt or rt in wt:
        sim = max(sim, min(len(wt), len(rt)) / max(len(wt), len(rt)))
    if sim < min_title:
        return 0.0

    wv = wanted.get("version") or ""
    rv = result.get("version") or extract_version(result.get("song_name") or result.get("title"))
    score = sim
    if wv or rv:
        if wv == rv:
            score += 0.35
        else:
            # 版本不一致（要 Live 给普通版、要普通版给 Live/伴奏）直接判不命中：
            # 用户要的是「这首歌的这个版本」，宁可跳过也不能下错版。
            return 0.0

    wa = _artist_set(wanted.get("artists"))
    raw_ra = result.get("singers") if result.get("singers") is not None else result.get("artist")
    if raw_ra is None:
        raw_ra = result.get("artists")
    if isinstance(raw_ra, str):
        ra = _artist_set([x for x in re.split(r"[,，、&/;；]| feat\.? | ft\.? ", raw_ra) if x.strip()])
    else:
        ra = _artist_set(raw_ra or [])
    if wa and ra:
        if wa & ra:
            score += 0.25
        elif any(x in y or y in x for x in wa for y in ra):
            score += 0.15
        else:
            # 目标歌手与候选歌手完全对不上：直接判不命中，避免「晴天 - 周杰伦」
            # 被下载成同名翻唱（实测网易云会先返回同名的 Lucky小爱 版本）。
            return 0.0
    return round(score, 4)


LOSSLESS_EXTS = {"flac", "wav", "alac", "ape", "wv", "tta", "dsf", "dff", "aiff", "aif"}
QUALITY_HINT = re.compile(r"flac|lossless|无损|hires|hi-res|母带|ape|wav", re.I)


def _size_bytes(s):
    m = re.search(r"([\d.]+)\s*(TB|GB|MB|KB|B)?", str(s or ""), re.I)
    if not m:
        return 0
    try:
        n = float(m.group(1))
    except ValueError:
        return 0
    return n * {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}.get((m.group(2) or "B").upper(), 1)


def pick_best(candidates, wanted, limit=3):
    """在搜索结果里挑出命中目标且音质最好的资源。返回 (best, 命中列表)。"""
    scored = []
    for c in candidates or []:
        s = match_score(wanted, c)
        if s > 0:
            scored.append((s, c))
    if not scored:
        return None, []
    scored.sort(key=lambda x: x[0], reverse=True)

    def quality(c):
        ext = str(c.get("ext") or "").lower().lstrip(".")
        return (1 if ext in LOSSLESS_EXTS else 0,
                1 if ext == "flac" else 0,
                1 if QUALITY_HINT.search(str(c.get("quality") or "")) else 0,
                _size_bytes(c.get("file_size")))

    # 先按匹配度分档：只有分数落在最高分 ±0.25 的候选才算「命中目标」，
    # 在这些命中项里再按音质（无损优先、FLAC 优先、文件大小大的优先）排序。
    # 这样不会为了挑更大文件而把普通版换成 Live 版、或换成歌手不对的版本。
    top_score = scored[0][0]
    short = [c for s, c in scored if s >= top_score - 0.25]
    short.sort(key=quality, reverse=True)
    best = short[0] if short else scored[0][1]
    ordered = [best] + [c for _, c in scored if c is not best]
    return best, ordered

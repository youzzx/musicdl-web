#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多维版本感知曲库查重与候选匹配引擎。

解决单纯按「标题相同 = 重复」带来的两类核心问题：
  1) 误杀不同版本：Live / Remix / 伴奏 / Acoustic / 重录版(Taylor's Version) /
     不同歌手翻唱 / 粤语·国语版 / 加速·慢放版 / 不同演唱会录音，均视为独立版本放行；
  2) 忽略音质升级：曲库仅有 MP3 / 假无损时，下载真无损 FLAC（或从普通无损升至
     Hi-Res 母带）识别为「音质升级 (upgrade)」，弹窗默认勾选继续下载。

匹配维度：
  ISRC → 基础标题 → 版本标签集（标题后缀 + 专辑特征） → 歌手集合（含别名/feat）
       → 时长一致性 → 音质等级对比
"""
from __future__ import annotations

import os
import re
import unicodedata

LOSSLESS_EXTS = frozenset({
    "flac", "wav", "wave", "ape", "alac", "aiff", "aif", "wv", "tta", "dsf", "dff",
})
LOSSY_EXTS = frozenset({
    "mp3", "m4a", "mp4", "m4b", "aac", "ogg", "oga", "opus", "wma",
})

# ---------------------------------------------------------------------------
# 基础文本与时长解析
# ---------------------------------------------------------------------------
_BRACKET_RE = re.compile(r"[\(（\[【]([^\)）\]】]{1,80})[\)）\]】]")
_TAIL_DASH_RE = re.compile(r"\s+[-–—]\s+([^-–—]{2,48})$")
_FEAT_RE = re.compile(
    r"^(?:feat\.?|ft\.?|featuring|with|prod\.?\s*by)\s+(.+)$", re.IGNORECASE
)

# 中性修饰词：不改变歌曲本身的录音版本（例如 Explicit / 原版 / Remaster / 影视剧出处说明）
_NEUTRAL_PATTERNS = re.compile(
    r"^(?:"
    r"explicit|clean\s*version|album\s*version|original(?:\s*(?:version|mix))?|"
    r"official(?:\s*(?:audio|video|music\s*video|mv))?|mv\s*版?|"
    r"(?:19|20)\d{2}\s*remaster(?:ed)?|remaster(?:ed)?(?:\s*(?:19|20)\d{2})?(?:\s*version)?|"
    r"deluxe(?:\s*edition)?|bonus\s*track|single\s*version|digital\s*remaster|"
    r"hi[\s-]*res|lossless|flac|sq|hq|uhq|master|母带|臻品|全景声|dolby(?:\s*atmos)?|"
    r"原版|原唱|原曲|正式版|官方版|完整版|无损版?|高音质|高清"
    r")$",
    re.IGNORECASE,
)

# 影视 / 游戏 / 企划出处说明（如「电影《xxx》主题曲」「From "Fifty Shades of Grey"」）
_SOUNDTRACK_RE = re.compile(
    r"(?:电影|电视剧|网剧|动画|动漫|番剧|游戏|纪录片|综艺|音乐剧|舞台剧|广播剧|广告|宣传曲|推广曲|"
    r"主题曲|片头曲|片尾曲|插曲|概念曲|印象曲|同名曲|ost\b|soundtrack\b|^from\s+[\"“'《])",
    re.IGNORECASE,
)

# 明确改变音乐版本的标签规则：(类别名, 正则)
_VERSION_RULES = (
    ("instrumental", re.compile(
        r"(?:\binstrumental\b|\boff\s*vocal\b|\bbacking\s*track\b|\bkaraoke\b|\binst\.?\b|"
        r"伴奏|纯音乐|卡拉\s*ok|消音|无人声|和声伴奏)", re.IGNORECASE)),
    ("live", re.compile(
        r"(?:\blive\b|现场|演唱会|音乐会|音乐节|巡演|\bunplugged\b|不插电|\bconcert\b|\bsession\b)",
        re.IGNORECASE)),
    ("remix", re.compile(
        r"(?:\bremix(?:ed)?\b|\bclub\s*mix\b|\bextended(?:\s*mix)?\b|\bradio\s*edit\b|"
        r"\bvip\s*mix\b|\bbootleg\b|\bmashup\b|\brework\b|\bflip\b|\bdub\s*mix\b|"
        r"\bdj\s*版?|\b混音|串烧)", re.IGNORECASE)),
    ("acoustic", re.compile(
        r"(?:\bacoustic\b|\bpiano\s*(?:ver|version)?\b|\bguitar\s*(?:ver|version)?\b|"
        r"\bstrings?\s*ver|\bstripped\b|钢琴版?|吉他版?|弦乐版?|清唱版?|抒情版?)", re.IGNORECASE)),
    ("rerecord", re.compile(
        r"(?:taylor'?s\s*version|\bre-?recorded\b|重录版?|重制版|新版)", re.IGNORECASE)),
    ("tempo", re.compile(
        r"(?:\bsped\s*up\b|\bslowed\b|\breverb\b|\bnightcore\b|\bdaycore\b|"
        r"\b0\.[789]x\b|\b1\.[1235]x\b|加速版?|慢放|慢速|降调|升调)", re.IGNORECASE)),
    ("demo", re.compile(r"(?:\bdemo\b|小样|试听版|片段)", re.IGNORECASE)),
    ("cover:female", re.compile(r"(?:女声版?|女版)", re.IGNORECASE)),
    ("cover:male", re.compile(r"(?:男声版?|男版)", re.IGNORECASE)),
    ("cover:choir", re.compile(r"(?:合唱版?|童声版?)", re.IGNORECASE)),
    ("cover", re.compile(r"(?:\bcover\b|翻唱)", re.IGNORECASE)),
    ("lang:cantonese", re.compile(r"(?:\bcantonese\b|粤语版?)", re.IGNORECASE)),
    ("lang:mandarin", re.compile(r"(?:\bmandarin\b|国语版?|普通话版?)", re.IGNORECASE)),
    ("lang:english", re.compile(r"(?:\benglish\s*ver(?:sion|\.)?\b|英文版|英语版)", re.IGNORECASE)),
    ("lang:japanese", re.compile(r"(?:\bjapanese\s*ver(?:sion|\.)?\b|日文版|日语版)", re.IGNORECASE)),
    ("lang:korean", re.compile(r"(?:\bkorean\s*ver(?:sion|\.)?\b|韩文版|韩语版)", re.IGNORECASE)),
    ("clean", re.compile(r"(?:\bclean\s*edit\b|洁净版)", re.IGNORECASE)),
)

# 专辑名里的强版本信号（歌曲标题没写 Live，但专辑是「2004无与伦比演唱会」）
_ALBUM_LIVE_RE = re.compile(
    r"(?:演唱会|音乐会|音乐节现场|巡回演出|不插电|\bunplugged\b|"
    r"\blive\s+(?:in|at|from|album|session|tour|concert|\d{4})\b|"
    r"[\(（\[]\s*live\s*[\)）\]])",
    re.IGNORECASE,
)
_ALBUM_INST_RE = re.compile(r"(?:伴奏专辑|纯音乐集|\binstrumental\s*album\b)", re.IGNORECASE)


def norm_token(s):
    """紧凑规范化：NFKC + 小写 + 仅保留字母数字与中日韩文字。"""
    t = unicodedata.normalize("NFKC", str(s or "")).casefold()
    return re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+", "", t).replace("_", "")


def parse_duration(val):
    """把秒数或 '03:58' / '00:03:58' 统一转成秒（float）；未知返回 0.0。"""
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        v = float(val)
        return v if 0 < v < 86400 else 0.0
    s = str(val).strip()
    if not s:
        return 0.0
    if ":" in s:
        parts = s.split(":")
        if len(parts) in (2, 3):
            try:
                nums = [float(p) for p in parts]
                sec = nums[-1] + nums[-2] * 60 + (nums[0] * 3600 if len(nums) == 3 else 0)
                return sec if 0 < sec < 86400 else 0.0
            except ValueError:
                return 0.0
    try:
        v = float(s)
        return v if 0 < v < 86400 else 0.0
    except ValueError:
        return 0.0


def parse_size_bytes(val):
    """支持字节整数或 '45.11 MB' 字符串。"""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(0, int(val))
    m = re.search(r"([\d.]+)\s*(TB|GB|MB|KB|B)?", str(val or ""), re.IGNORECASE)
    if not m:
        return 0
    try:
        n = float(m.group(1))
    except ValueError:
        return 0
    mul = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}
    return int(n * mul.get((m.group(2) or "B").upper(), 1))


# ---------------------------------------------------------------------------
# 标题 / 版本 / 歌手拆解
# ---------------------------------------------------------------------------
def _classify_modifier(mod_text, versions, qualifiers, feat_raw):
    """分类一段括号或连字符后缀。返回 True 表示已识别为修饰段（可从基础标题剥离）。"""
    txt = mod_text.strip()
    if not txt:
        return True

    # 1) feat. / ft. 合作歌手 -> 并入歌手列表
    m_feat = _FEAT_RE.match(txt)
    if m_feat:
        feat_raw.append(m_feat.group(1).strip())
        return True

    # 2) 中性标记（Explicit / Remastered / 原版 / 影视剧主题曲出处）
    if _NEUTRAL_PATTERNS.match(txt) or _SOUNDTRACK_RE.search(txt):
        return True

    # 3) 明确的版本标签（可命中多个，如 "Acoustic Live" 或 "Slowed + Reverb"）
    matched_any = False
    for tag, pat in _VERSION_RULES:
        if pat.search(txt):
            versions.add(tag)
            matched_any = True
            # 提取细分限定词（例如 "Young Thug Remix" vs "ODESZA Remix"，或 "2004无与伦比演唱会"）
            if tag in ("remix", "live"):
                cleaned = pat.sub(" ", txt)
                q = norm_token(cleaned)
                if len(q) >= 2 and q not in ("ver", "version", "mix", "edition", "版"):
                    qualifiers.setdefault(tag, set()).add(q)
    if matched_any:
        return True

    # 4) 其他括号后缀（例如 "Part 2"、"Outro"、"Radio Version"）：作为自定义版本标签保留
    custom = norm_token(txt)
    if custom:
        versions.add(f"custom:{custom}")
    return True


def parse_title_and_versions(raw_title, raw_album=""):
    """把标题拆成 (base_norm, base_display, versions: set, qualifiers: dict, feat_raw: list)。"""
    s = unicodedata.normalize("NFKC", str(raw_title or "")).strip()
    versions = set()
    qualifiers = {}
    feat_raw = []

    # 先提取括号修饰段（若剥空了标题本体，说明整首歌名就在括号里，此时保留原名不剥）
    stripped_candidate = _BRACKET_RE.sub(" ", s).strip()
    if norm_token(stripped_candidate):
        for m in _BRACKET_RE.finditer(s):
            _classify_modifier(m.group(1), versions, qualifiers, feat_raw)
        s = stripped_candidate

    # 再检查末尾 " - Live" / " - Remix" / " - 2011 Remaster" 形态（仅当后缀命中已知中性/版本词才剥）
    m_tail = _TAIL_DASH_RE.search(s)
    if m_tail:
        tail = m_tail.group(1).strip()
        if (_NEUTRAL_PATTERNS.match(tail)
                or _FEAT_RE.match(tail)
                or any(pat.search(tail) for _, pat in _VERSION_RULES)):
            prefix = s[:m_tail.start()].strip()
            if norm_token(prefix):
                _classify_modifier(tail, versions, qualifiers, feat_raw)
                s = prefix

    # 补充专辑里的强版本信号（如歌名只写「晴天」，专辑是「2004无与伦比演唱会」）
    alb = str(raw_album or "").strip()
    if alb:
        if _ALBUM_LIVE_RE.search(alb):
            versions.add("live")
            q = norm_token(_ALBUM_LIVE_RE.sub(" ", alb))
            if len(q) >= 2:
                qualifiers.setdefault("live", set()).add(q)
        if _ALBUM_INST_RE.search(alb):
            versions.add("instrumental")

    # 归一 cover 子类：有 cover:female 也算带版本差异
    base_display = re.sub(r"\s+", " ", s).strip()
    base_norm = norm_token(base_display)
    return base_norm, base_display, versions, qualifiers, feat_raw


_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:[,，/&＆、;|+]|(?:\b(?:feat|ft|featuring|vs)\.?\b))\s*",
    re.IGNORECASE,
)


def parse_artist_slots(raw_artist, extra_feats=None):
    """把歌手字符串拆成歌手槽位列表，每个槽位是别名集合 set[str]。

    例如 'FLY COAST/二宮愛 (にのみや あい)' -> [{'flycoast'}, {'二宮愛', 'にのみやあい'}]
         '周杰伦 (Jay Chou)' -> [{'周杰伦', 'jaychou'}]
    """
    combined = [str(raw_artist or "")]
    if extra_feats:
        combined.extend(str(x) for x in extra_feats if x)
    slots = []
    for chunk in combined:
        if not chunk.strip():
            continue
        for part in _ARTIST_SPLIT_RE.split(chunk):
            part = part.strip()
            if not part:
                continue
            aliases = set()
            # 提取括号里的译名/罗马音/英文名作为同槽位别名
            for m in _BRACKET_RE.finditer(part):
                al = norm_token(m.group(1))
                if al:
                    aliases.add(al)
            main = norm_token(_BRACKET_RE.sub(" ", part))
            if main:
                aliases.add(main)
            if not aliases:
                raw_n = norm_token(part)
                if raw_n:
                    aliases.add(raw_n)
            if aliases and not any(aliases == existing for existing in slots):
                slots.append(aliases)
    return slots


def compare_artists(slots_a, slots_b):
    """比较两组歌手槽位。返回 (relation, overlap_ratio)。

    relation:
      'unknown'   —— 至少一方无歌手信息
      'different' —— 双方都有歌手且无任何交集（翻唱 / 同名不同歌）
      'exact'     —— 歌手集合完全一致
      'primary'   —— 主歌手一致，其中一方多带了合作歌手
      'partial'   —— 非主歌手有交集（如多歌手顺序不同或子集）
    """
    if not slots_a or not slots_b:
        return "unknown", 0.0

    def slot_hit(sa, sb):
        return bool(sa & sb)

    matched_a = sum(1 for sa in slots_a if any(slot_hit(sa, sb) for sb in slots_b))
    matched_b = sum(1 for sb in slots_b if any(slot_hit(sa, sb) for sa in slots_a))
    if matched_a == 0 or matched_b == 0:
        return "different", 0.0

    if matched_a == len(slots_a) and matched_b == len(slots_b):
        return "exact", 1.0

    ratio = (matched_a + matched_b) / (len(slots_a) + len(slots_b))
    if slot_hit(slots_a[0], slots_b[0]):
        return "primary", ratio
    return "partial", ratio


def versions_compatible(ver_a, qual_a, ver_b, qual_b, dur_a=0.0, dur_b=0.0):
    """判断两首歌的版本标签是否代表同一个音乐版本。"""
    if ver_a != ver_b:
        return False
    # 若同为 remix 或同为 live，但双方都标了明确不同的限定词（如两场不同演唱会 / 两个不同混音师）
    for tag in ("remix", "live"):
        if tag in ver_a:
            qa = qual_a.get(tag) or set()
            qb = qual_b.get(tag) or set()
            if qa and qb and not (qa & qb):
                # 两场演唱会若时长也差 > 5s，或均为 remix 不同混音名 -> 不同版本
                if tag == "remix" or not (dur_a and dur_b) or abs(dur_a - dur_b) > 5.0:
                    return False
    return True


def format_version_badge(versions):
    """把版本集合转成人类可读短标签。"""
    if not versions:
        return "原版"
    labels = {
        "live": "Live", "remix": "Remix", "instrumental": "伴奏",
        "acoustic": "Acoustic", "rerecord": "重录版", "tempo": "变速版",
        "demo": "Demo", "cover": "翻唱", "cover:female": "女声版",
        "cover:male": "男声版", "cover:choir": "合唱版",
        "lang:cantonese": "粤语版", "lang:mandarin": "国语版",
        "lang:english": "英文版", "lang:japanese": "日文版",
        "lang:korean": "韩文版", "clean": "Clean",
    }
    out = []
    for v in sorted(versions):
        if v.startswith("custom:"):
            out.append(v.split(":", 1)[1])
        else:
            out.append(labels.get(v, v))
    return "/".join(out)


# ---------------------------------------------------------------------------
# 音质等级与升级判定
# ---------------------------------------------------------------------------
def assess_quality(ext="", size_bytes=0, samplerate=0, bits=0, bitrate=0, verdict=None):
    """返回 (tier: int, label: str)。

    tier:
      4 = Hi-Res / 母带无损
      3 = 标准无损
      2 = 高品质有损 / 疑似假无损
      1 = 普通有损 / 未知
    """
    e = str(ext or "").lstrip(".").lower()
    sz = int(size_bytes or 0)
    sr = int(samplerate or 0)
    bt = int(bits or 0)
    br = int(bitrate or 0)

    if verdict == "lossy_transcoded":
        return 2, f"疑似转码 {e.upper() or 'FLAC'}"
    if e in LOSSLESS_EXTS:
        if sr > 48000 or bt > 16 or sz >= 68 * 1024 * 1024:
            return 4, f"Hi-Res {e.upper()}"
        return 3, e.upper()
    if e in LOSSY_EXTS:
        if br >= 240000 or sz >= 7 * 1024 * 1024:
            return 2, e.upper()
        return 1, e.upper()
    return 1, (e.upper() or "未知")


def check_quality_upgrade(want_q, exist_q, want_size=0, exist_size=0):
    """判断待下载项相对库内已有项是否属于明显的音质升级。返回升级说明字符串（非升级返回 ''）。"""
    w_tier, w_label = want_q
    e_tier, e_label = exist_q
    # 有损 / 假无损 -> 真无损
    if w_tier >= 3 and e_tier <= 2:
        return f"{e_label} → {w_label}"
    # 标准 16bit 无损 -> Hi-Res 母带无损（体积显著更大才算，防止估算误差）
    if w_tier == 4 and e_tier == 3 and want_size > 0 and exist_size > 0:
        if want_size >= exist_size * 1.75 and (want_size - exist_size) >= 25 * 1024 * 1024:
            return f"{e_label} ({exist_size / 1048576:.0f}MB) → {w_label} ({want_size / 1048576:.0f}MB)"
    return ""


# ---------------------------------------------------------------------------
# 核心 1：待下载曲目 vs 曲库单条记录查重
# ---------------------------------------------------------------------------
def build_song_profile(title, artist="", album="", duration=0, ext="",
                       size_bytes=0, isrc="", samplerate=0, bits=0,
                       bitrate=0, verdict=None):
    base_norm, base_disp, versions, qualifiers, feats = parse_title_and_versions(title, album)
    slots = parse_artist_slots(artist, feats)
    dur = parse_duration(duration)
    sz = parse_size_bytes(size_bytes)
    q = assess_quality(ext, sz, samplerate, bits, bitrate, verdict)
    return {
        "raw_title": str(title or "").strip(),
        "raw_artist": str(artist or "").strip(),
        "raw_album": str(album or "").strip(),
        "base_norm": base_norm,
        "base_display": base_disp,
        "versions": versions,
        "qualifiers": qualifiers,
        "artist_slots": slots,
        "duration_s": dur,
        "ext": str(ext or "").lstrip(".").lower(),
        "size_bytes": sz,
        "isrc": str(isrc or "").strip().upper(),
        "quality": q,
    }


def compare_profiles(want, item_prof):
    """对比待下载曲目 profile 与曲库已有文件 profile。

    返回 None（不算重复：不同歌或不同版本），或：
      {
        "kind": "exact" | "upgrade" | "similar",
        "conflicts": [标签...],
        "upgrade_note": str,
        "version_label": str,
      }
    """
    w_isrc = want["isrc"]
    i_isrc = item_prof["isrc"]

    # 1) ISRC 精确命中（最高优先级录音指纹）
    if w_isrc and i_isrc and w_isrc == i_isrc:
        upg = check_quality_upgrade(
            want["quality"], item_prof["quality"],
            want["size_bytes"], item_prof["size_bytes"],
        )
        if upg:
            return {
                "kind": "upgrade",
                "conflicts": ["ISRC一致", f"音质升级 ({upg})"],
                "upgrade_note": upg,
                "version_label": format_version_badge(want["versions"]),
            }
        return {
            "kind": "exact",
            "conflicts": ["ISRC一致", "同版录音"],
            "upgrade_note": "",
            "version_label": format_version_badge(want["versions"]),
        }

    # 2) 基础标题必须一致（不再做宽泛子串包含，避免短歌名误伤长歌名）
    if not want["base_norm"] or not item_prof["base_norm"]:
        return None
    if want["base_norm"] != item_prof["base_norm"]:
        return None

    # 3) 版本标签必须兼容（原版 vs Live / Remix / 伴奏 / 重录 / 语言版 直接放行）
    if not versions_compatible(
        want["versions"], want["qualifiers"],
        item_prof["versions"], item_prof["qualifiers"],
        want["duration_s"], item_prof["duration_s"],
    ):
        return None

    # 4) 歌手关系检查（不同歌手 = 翻唱或同名不同歌，直接放行！）
    art_rel, _ = compare_artists(want["artist_slots"], item_prof["artist_slots"])
    if art_rel == "different":
        return None

    # 5) 时长检查（两边都有时长且差距 > max(10s, 7%) -> 不同剪辑/Radio Edit/试听片段，放行！）
    wd, idur = want["duration_s"], item_prof["duration_s"]
    dur_close = False
    if wd > 0 and idur > 0:
        diff = abs(wd - idur)
        tol = max(10.0, 0.07 * min(wd, idur))
        if diff > tol:
            return None
        dur_close = diff <= 4.0

    # 6) 合作歌手差异（例如独唱原版 vs feat. 嘉宾版）：
    #    仅当专辑一致或时长在 ±3s 内才提示为「疑似同版」，否则视为不同合作版本放行
    w_alb = norm_token(want["raw_album"])
    i_alb = norm_token(item_prof["raw_album"])
    same_album = bool(w_alb and i_alb and w_alb == i_alb)

    if art_rel in ("primary", "partial"):
        if not (same_album or (wd > 0 and idur > 0 and abs(wd - idur) <= 3.0)):
            return None

    # 7) 至此：基础标题 + 版本 + 歌手 + 时长均吻合 —— 检查是否属于「音质升级」
    upg = check_quality_upgrade(
        want["quality"], item_prof["quality"],
        want["size_bytes"], item_prof["size_bytes"],
    )
    v_badge = format_version_badge(want["versions"])
    reasons = [f"同曲 ({v_badge})"]
    if art_rel == "exact":
        reasons.append("同歌手")
    elif art_rel in ("primary", "partial"):
        reasons.append("歌手重叠")
    if same_album:
        reasons.append("同专辑")
    if dur_close:
        reasons.append("时长一致")

    if upg:
        return {
            "kind": "upgrade",
            "conflicts": [f"音质升级 ({upg})"] + reasons[:2],
            "upgrade_note": upg,
            "version_label": v_badge,
        }

    # 若双方都有合法但不同的 ISRC，或库内旧文件缺歌手信息，降级为 similar 供用户确认
    if (w_isrc and i_isrc and w_isrc != i_isrc) or art_rel in ("unknown", "partial"):
        tag = "不同ISRC" if (w_isrc and i_isrc and w_isrc != i_isrc) else (
            "库内缺歌手标签" if art_rel == "unknown" else "合作歌手微调"
        )
        return {
            "kind": "similar",
            "conflicts": reasons + [tag],
            "upgrade_note": "",
            "version_label": v_badge,
        }

    return {
        "kind": "exact",
        "conflicts": reasons,
        "upgrade_note": "",
        "version_label": v_badge,
    }


# ---------------------------------------------------------------------------
# 核心 2：歌单监控自动选源 —— 版本准确 + 原唱歌手准确 + 最高音质优先
# ---------------------------------------------------------------------------
def build_search_keyword(title, artist=""):
    """为歌单曲目生成高命中率搜索词：去掉 Explicit/出处等噪音，但保留 Live/Remix 等真版本词！"""
    _, base_disp, versions, _, _ = parse_title_and_versions(title)
    clean_title = base_disp or str(title or "").strip()
    ver_hint = ""
    for tag, word in (("live", "Live"), ("remix", "Remix"), ("instrumental", "伴奏"),
                      ("acoustic", "Acoustic"), ("rerecord", "Taylor's Version")):
        if tag in versions and word.lower() not in clean_title.lower():
            ver_hint = word
            break
    primary_artist = re.split(r"[/,&＆、]", str(artist or ""))[0].strip()
    primary_artist = _BRACKET_RE.sub("", primary_artist).strip()
    parts = [p for p in (clean_title, ver_hint, primary_artist) if p]
    return " ".join(parts)


def pick_best_candidate(songs, target_title, target_artist="", target_album="",
                        target_duration_s=0.0):
    """从 musicdl 搜索出的 SongInfo 列表里挑最匹配且音质最高的一条。

    严格过滤掉：
      - 基础标题不符的歌
      - 版本不符的歌（原版歌单绝不误下 Remix / Live / 伴奏 / 女声翻唱）
      - 歌手无交集的翻唱（周杰伦的歌绝不误下其他翻唱歌手）
      - 30~45 秒 VIP 试听残片
    """
    target = build_song_profile(
        target_title, target_artist, target_album, duration=target_duration_s
    )
    if not target["base_norm"]:
        return None

    scored = []
    for s in songs or []:
        cand = build_song_profile(
            getattr(s, "song_name", "") or "",
            getattr(s, "singers", "") or "",
            getattr(s, "album", "") or "",
            duration=getattr(s, "duration_s", None) or getattr(s, "duration", None),
            ext=getattr(s, "ext", "") or "",
            size_bytes=getattr(s, "file_size", "") or 0,
        )
        if not cand["base_norm"]:
            continue
        # 1) 基础标题必须相等
        if cand["base_norm"] != target["base_norm"]:
            continue
        # 2) 版本必须兼容（防止原版下成 Remix / Live / 伴奏）
        if not versions_compatible(
            target["versions"], target["qualifiers"],
            cand["versions"], cand["qualifiers"],
            target["duration_s"], cand["duration_s"],
        ):
            continue
        # 3) 歌手校验：若目标有明确歌手，拒绝完全不同的翻唱歌手
        art_rel, art_ratio = compare_artists(target["artist_slots"], cand["artist_slots"])
        if target["artist_slots"] and art_rel == "different":
            continue
        # 4) 拒绝试听短片段（目标 > 90s 而候选 < 60s，或时长相差超过 25s）
        td, cd = target["duration_s"], cand["duration_s"]
        if td > 90 and 0 < cd < 60:
            continue
        if td > 0 and cd > 0 and abs(td - cd) > max(18.0, 0.12 * td):
            continue

        # 评分：(歌手匹配等级, 音质等级, 时长接近度, 专辑吻合, 字节大小)
        art_rank = {"exact": 3, "primary": 2, "partial": 1, "unknown": 0}.get(art_rel, 0)
        q_tier = cand["quality"][0]
        dur_bonus = 1 if (td > 0 and cd > 0 and abs(td - cd) <= 4.0) else 0
        alb_bonus = 1 if (
            target["raw_album"] and cand["raw_album"]
            and norm_token(target["raw_album"]) == norm_token(cand["raw_album"])
        ) else 0
        key = (art_rank, q_tier, dur_bonus, alb_bonus, cand["size_bytes"], round(art_ratio, 3))
        scored.append((key, s))

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]

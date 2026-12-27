#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真无损校验（借鉴 FLACidal 的 Quality Analyzer 思路）。

思路：
  1) ffprobe 读编码参数：codec / 采样率 / 位深 / 码率 / 时长；
  2) 对无损容器（flac/wav/alac/ape…）做频谱截止分析：
     把音频解码成 44.1kHz 单声道 PCM，取若干窗口做 FFT，
     统计 16kHz 以上的能量占比。有损转无损（mp3/ogg → flac）会在
     转码前的截止频率处出现明显能量断崖，16k 以上几乎没有能量；
  3) 按阈值给出 verdict：
       true_lossless     真无损
       lossy_transcoded  有损转码的"假无损"
       lossy             本身就是有损格式
       unknown           信息不足/无法判定（如低采样率、静音前奏）
"""
import array
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time

CACHE_DIR = os.environ.get("MUSICDL_CACHE",
                            os.path.join(os.path.expanduser("~"), ".cache", "musicdl-web"))
INDEX_FILE = os.path.join(CACHE_DIR, "quality-index.json")
_INDEX_LOCK = threading.Lock()

LOSSY_CODECS = {"mp3", "aac", "opus", "vorbis", "wmav2", "ac3", "eac3", "mp2", "mp1",
                "aac_latm", "wma", "amr_nb", "amr_wb", "dts", "truehd"}
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "tak", "tta", "mlp"}
PCM_PREFIX = "pcm_"

RATIO_MIN_SR = 32000       # 采样率低于此值（如 22k 电话音质）不判


def _tool(name):
    exe = shutil.which(name)
    if exe:
        return exe
    for cand in (f"/usr/bin/{name}", f"/usr/local/bin/{name}",
                 f"/opt/venv/bin/{name}"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _run(cmd, timeout=90):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
    except Exception:                                    # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------
def probe(path):
    """返回编码参数 dict；ffprobe 不可用或解析失败时 error 字段非空。"""
    out = {"codec": "", "sample_rate": 0, "bits": 0, "bitrate": 0,
           "duration": 0.0, "channels": 0, "error": None}
    exe = _tool("ffprobe")
    if not exe:
        out["error"] = "ffprobe 不可用"
        return out
    r = _run([exe, "-v", "error", "-print_format", "json",
              "-show_format", "-show_streams", path], 60)
    if r is None or r.returncode != 0:
        out["error"] = "ffprobe 失败"
        return out
    try:
        info = json.loads(r.stdout.decode("utf-8", "replace"))
    except Exception:                                    # noqa: BLE001
        out["error"] = "ffprobe 输出无法解析"
        return out
    stream = {}
    for s in info.get("streams") or []:
        if s.get("codec_type") == "audio":
            stream = s
            break
    if not stream:
        out["error"] = "没有音频流"
        return out
    fmt = info.get("format") or {}
    out["codec"] = str(stream.get("codec_name") or "").lower()
    try:
        out["sample_rate"] = int(stream.get("sample_rate") or 0)
    except ValueError:
        out["sample_rate"] = 0
    try:
        out["bits"] = int(stream.get("bits_per_raw_sample")
                          or stream.get("bits_per_sample") or 0)
    except ValueError:
        out["bits"] = 0
    try:
        out["bitrate"] = int(stream.get("bit_rate") or fmt.get("bit_rate") or 0)
    except ValueError:
        out["bitrate"] = 0
    try:
        out["duration"] = float(stream.get("duration") or fmt.get("duration") or 0)
    except ValueError:
        out["duration"] = 0.0
    out["channels"] = int(stream.get("channels") or 0)
    return out


# ---------------------------------------------------------------------------
# FFT（纯 Python，4096 点足够分辨 16k 边界；不引入 numpy）
# ---------------------------------------------------------------------------
def _fft(a):
    n = len(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        half = length >> 1
        for i in range(0, n, length):
            w = 1 + 0j
            end = i + half
            for k in range(i, end):
                u = a[k]
                v = a[k + half] * w
                a[k] = u + v
                a[k + half] = u - v
                w *= wlen
        length <<= 1
    return a


def _decode_pcm(path, start, dur, rate=44100):
    exe = _tool("ffmpeg")
    if not exe:
        return None
    r = _run([exe, "-v", "error", "-ss", f"{start:.2f}", "-t", str(dur),
              "-i", path, "-vn", "-ac", "1", "-ar", str(rate),
              "-f", "s16le", "-"], 120)
    if r is None or r.returncode != 0 or not r.stdout:
        return None
    return r.stdout


def band_profile(pcm, rate=44100, n=8192, windows=12,
                 lo=14000, hi=22000, step=500):
    """把 PCM 切成若干 8192 点窗做 FFT，返回 [(频带起点Hz, 能量占比), ...]。

    以 500Hz 为一档：有损转码在截止频率上方会出现能量断崖（相邻档能量差
    几百到几万倍），而真无损是自然滚降（相邻档一般只差几倍）。
    """
    if not pcm:
        return []
    count = len(pcm) // 2
    if count < n:
        return []
    arr = array.array("h")
    arr.frombytes(pcm[:count * 2])
    if sys.byteorder != "little":
        arr.byteswap()
    acc = [0.0] * (n // 2)
    for w in range(windows):
        off = (count - n) * w // max(1, windows - 1)
        seg = arr[off:off + n]
        if len(seg) < n:
            break
        mean = sum(seg) / n
        a = [complex((x - mean) * (0.5 - 0.5 * math.cos(2 * math.pi * k / (n - 1))), 0.0)
             for k, x in enumerate(seg)]
        _fft(a)
        for k in range(1, n // 2):
            acc[k] += a[k].real * a[k].real + a[k].imag * a[k].imag
    total = sum(acc)
    if total <= 1e-12:
        return []
    bands = []
    f = lo
    while f + step <= hi:
        klo = int(f * n / rate)
        khi = int((f + step) * n / rate)
        bands.append((f, sum(acc[klo:khi]) / total))
        f += step
    return bands


# 判定参数（用真无损 flac 与 320k/128k/96k 转码样本校准过）
CLIFF_MIN_LOW = 2e-7      # 断崖下方频带至少要有这么多能量（排除暗录音的自然滚降）
CLIFF_MAX_HIGH = 5e-8     # 断崖上方频带能量低于此值才算"被切掉"
CLIFF_RATIO = 200.0       # 相邻频带能量落差倍数
EVIDENCE_BAND_MIN = 16500  # 只从 16.5kHz 以上的频带找断崖


def judge_lossless(bands):
    """根据频带能量分布判断是否真无损。

    返回 (verdict, confidence, cutoff_hz, reason)。
    """
    if not bands:
        return "unknown", 0.0, 0, "解码失败或音频过短"
    # 高频整体能量太低（可能是静音/暗录音）→ 证据不足
    top_energy = max((e for f, e in bands if f >= 15000), default=0.0)
    if top_energy < 1e-9:
        return "unknown", 0.0, 0, "高频能量过低，无法判定"

    best_drop, best_cut = 0.0, 0
    for i in range(len(bands) - 1):
        f, e = bands[i]
        f2, e2 = bands[i + 1]
        if f < EVIDENCE_BAND_MIN:
            continue
        if e >= CLIFF_MIN_LOW and e2 < CLIFF_MAX_HIGH:
            drop = e / max(e2, 1e-15)
            if drop > best_drop:
                best_drop, best_cut = drop, f2
    if best_drop >= CLIFF_RATIO:
        conf = round(min(0.99, 0.78 + math.log10(best_drop) / 60.0), 2)
        return ("lossy_transcoded", conf, best_cut,
                f"在 {best_cut}Hz 处检测到能量断崖（落差 {best_drop:.0f} 倍），疑似有损转码")
    # 没有断崖 → 认为高频自然滚降，符合真无损
    conf = 0.85 if any(e > 1e-9 for f, e in bands if f >= 21000) else 0.72
    return "true_lossless", conf, 0, "高频自然滚降，未见转码断崖"


# ---------------------------------------------------------------------------
# 单文件分析
# ---------------------------------------------------------------------------
def analyze(path, force=False):
    """分析单个音频文件，返回可 JSON 化的结论。"""
    try:
        st = os.stat(path)
    except OSError:
        return {"path": path, "error": "文件不存在", "verdict": "unknown"}
    key = f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}"
    if not force:
        cached = _index_get(key)
        if cached:
            return cached

    info = probe(path)
    res = {
        "path": path,
        "codec": info.get("codec"),
        "sample_rate": info.get("sample_rate"),
        "bits": info.get("bits"),
        "bitrate": info.get("bitrate"),
        "duration": round(info.get("duration") or 0, 2),
        "channels": info.get("channels"),
        "cutoff_hz": 0,
        "verdict": "unknown",
        "confidence": 0.0,
        "reason": "",
        "analyzed_at": int(time.time()),
    }
    if info.get("error"):
        res["error"] = info["error"]
        return res

    codec = res["codec"] or ""
    sr = res["sample_rate"] or 0
    is_lossy = codec in LOSSY_CODECS
    is_lossless = codec in LOSSLESS_CODECS or codec.startswith(PCM_PREFIX)

    if is_lossy:
        res["verdict"] = "lossy"
        res["confidence"] = 1.0
        res["reason"] = f"编码为有损格式 {codec}"
    elif not is_lossless:
        res["verdict"] = "unknown"
        res["reason"] = f"未识别的编码 {codec or '?'}"
    elif sr and sr < RATIO_MIN_SR:
        res["verdict"] = "unknown"
        res["reason"] = f"采样率 {sr}Hz 过低，无法判定"
    else:
        dur = res["duration"] or 0
        # 多段采样：单段可能正好是静音/低频段漏掉截止特征
        fractions = (0.2, 0.5, 0.8)
        verdicts = []
        for frac in fractions:
            start = max(0.0, dur * frac - 5.0) if dur else 0.0
            pcm = _decode_pcm(path, start, 10)
            bands = band_profile(pcm, rate=44100, windows=6)
            verdicts.append(judge_lossless(bands))
        fake = [v for v in verdicts if v[0] == "lossy_transcoded"]
        if fake:
            verdict = max(fake, key=lambda v: v[1])
        else:
            trues = [v for v in verdicts if v[0] == "true_lossless"]
            verdict = max(trues, key=lambda v: v[1]) if trues else verdicts[-1]
        res["verdict"] = verdict[0]
        res["confidence"] = verdict[1]
        res["cutoff_hz"] = verdict[2]
        res["reason"] = verdict[3]

    _index_put(key, res)
    return res


# ---------------------------------------------------------------------------
# 索引（quality-index.json）
# ---------------------------------------------------------------------------
_INDEX_CACHE = {"mtime": None, "data": {}, "path": None}


def _load_index():
    """带 mtime 校验的索引缓存：曲库扫描会对每个文件查一次，不能反复读盘。"""
    try:
        m = os.path.getmtime(INDEX_FILE)
    except OSError:
        return {}
    if _INDEX_CACHE["path"] == INDEX_FILE and _INDEX_CACHE["mtime"] == m:
        return _INDEX_CACHE["data"]
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data = data if isinstance(data, dict) else {}
    except Exception:                                    # noqa: BLE001
        data = {}
    _INDEX_CACHE.update({"mtime": m, "data": data, "path": INDEX_FILE})
    return data


def index_summary():
    """汇总当前索引：已分析数量 + 各结论计数。"""
    data = _load_index()
    out = {"analyzed": len(data), "true_lossless": 0, "lossy_transcoded": 0,
           "lossy": 0, "unknown": 0, "index_file": INDEX_FILE}
    for v in data.values():
        key = (v or {}).get("verdict") or "unknown"
        out[key] = out.get(key, 0) + 1
    return out


def _save_index(data):
    try:
        os.makedirs(os.path.dirname(INDEX_FILE), exist_ok=True)
        # 并发写入时使用唯一临时文件，避免多个任务争用同一个 .tmp
        tmp = f"{INDEX_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, INDEX_FILE)
    except Exception:                                    # noqa: BLE001
        pass


def _index_get(key):
    with _INDEX_LOCK:
        return _load_index().get(key)


def _index_put(key, val):
    with _INDEX_LOCK:
        data = _load_index()
        data = dict(data)              # 不污染缓存里的共享字典
        data[key] = val
        # 控制体积：超过 4000 条就丢掉最旧的
        if len(data) > 4000:
            items = sorted(data.items(), key=lambda kv: kv[1].get("analyzed_at", 0))
            for k, _ in items[:len(data) - 3500]:
                data.pop(k, None)
        _save_index(data)
        _INDEX_CACHE["mtime"] = None     # 让下次读取重新载入


def index_for(path):
    """按文件状态查缓存结论，不触发分析。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return _index_get(f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}")


# ---------------------------------------------------------------------------
# 批量扫描
# ---------------------------------------------------------------------------
def iter_audio(root, exts=(".flac", ".wav", ".ape", ".aiff", ".aif", ".alac",
                          ".mp3", ".m4a", ".ogg", ".opus", ".aac")):
    for dirpath, dirs, files in os.walk(root):
        # 正在下载的歌单任务目录不是正式曲库，避免质量扫描读到半成品
        dirs[:] = [d for d in dirs if d != ".temp"]
        for name in files:
            if name.lower().endswith(exts):
                yield os.path.join(dirpath, name)


def scan(root, limit=5000, force=False, progress=None):
    """扫描目录，逐条 yield 分析结果。progress(done, total, path) 可选。"""
    files = sorted(iter_audio(root))
    if limit and len(files) > limit:
        files = files[:limit]
    total = len(files)
    for i, path in enumerate(files, 1):
        res = analyze(path, force=force)
        if progress:
            try:
                progress(i, total, path)
            except Exception:                            # noqa: BLE001
                pass
        yield res

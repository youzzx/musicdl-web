#!/usr/bin/env python3
"""歌单解析 / 匹配 / 音质选择 离线自检（不联网、不下载）。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "web"))
import playlist  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


# TXT 四种写法
txt = """# 注释
晴天 - 周杰伦
七里香_周杰伦
稻香 / 周杰伦
夜曲
泡沫 (Live) - G.E.M. 邓紫棋
安静 (伴奏) - 周杰伦
"""
parsed = playlist.parse_txt(txt)
check("txt count", len(parsed["tracks"]) == 6, str(len(parsed["tracks"])))
t0 = parsed["tracks"][0]
check("txt title", t0["title"] == "晴天", t0)
check("txt artists", t0["artists"] == ["周杰伦"], t0)
check("txt underscore", parsed["tracks"][1]["title"] == "七里香", parsed["tracks"][1])
check("txt slash", parsed["tracks"][2]["title"] == "稻香", parsed["tracks"][2])
check("txt plain", parsed["tracks"][3]["title"] == "夜曲" and parsed["tracks"][3]["artists"] == [], parsed["tracks"][3])
check("txt live version", parsed["tracks"][4]["version"] == "live", parsed["tracks"][4])
check("txt live title", parsed["tracks"][4]["title"] == "泡沫", parsed["tracks"][4])
check("txt instrumental version", parsed["tracks"][5]["version"] == "instrumental", parsed["tracks"][5])

# 版本识别
check("version live", playlist.extract_version("晴天 (Live)") == "live")
check("version inst", playlist.extract_version("晴天（伴奏）") == "instrumental")
check("version remix", playlist.extract_version("晴天 [Remix]") == "remix")
check("version none", playlist.extract_version("晴天") == "")
check("clean title", playlist.clean_title("晴天 (Live)") == "晴天")

# 匹配：歌名 + 版本 + 歌手
want = {"title": "晴天", "version": "live", "artists": ["周杰伦"]}
live = {"song_name": "晴天 (Live)", "singers": "周杰伦", "ext": "flac", "file_size": "30 MB"}
normal = {"song_name": "晴天", "singers": "周杰伦", "ext": "flac", "file_size": "60 MB"}
other = {"song_name": "晴天", "singers": "翻唱歌手", "ext": "flac", "file_size": "40 MB"}
s_live = playlist.match_score(want, live)
s_normal = playlist.match_score(want, normal)
s_other = playlist.match_score(want, other)
check("live beats normal when Live wanted", s_live > 0 and s_normal == 0, (s_live, s_normal))
check("wrong artist rejected", playlist.match_score(want, {**live, "singers": "翻唱歌手"}) == 0)
check("unrelated zero", playlist.match_score(want, {"song_name": "完全不同的歌", "singers": "周杰伦"}) == 0)

best, hits = playlist.pick_best([normal, live, other], want)
check("pick live", best and best["song_name"] == "晴天 (Live)", best)
want2 = {"title": "晴天", "version": "", "artists": ["周杰伦"]}
best2, _ = playlist.pick_best([normal, live], want2)
check("plain version beats Live when version unspecified", best2 and best2["file_size"] == "60 MB", best2)
check("plain version never picks Live", playlist.match_score(want2, live) == 0)
inst = {"song_name": "晴天 (伴奏)", "singers": "周杰伦", "ext": "flac", "file_size": "50 MB"}
want3 = {"title": "晴天", "version": "instrumental", "artists": ["周杰伦"]}
best3, _ = playlist.pick_best([normal, inst], want3)
check("pick instrumental", best3 and best3["song_name"] == "晴天 (伴奏)", best3)

print(f"PASS={PASS} FAIL={FAIL}")
sys.exit(0 if FAIL == 0 else 1)

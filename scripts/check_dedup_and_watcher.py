#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多维版本感知查重 + 歌单实时监控 回归测试套件。"""
import json
import os
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(REPO_ROOT, "backend")
sys.path.insert(0, WEB_DIR)

import dedup  # noqa: E402
import playlist_watcher  # noqa: E402

passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    passed += 1


class DummySong:
    def __init__(self, song_name, singers, album="", ext="flac", file_size="32.0 MB",
                 duration="04:00", duration_s=240, source="NeteaseMusicClient", isrc=""):
        self.song_name = song_name
        self.singers = singers
        self.album = album
        self.ext = ext
        self.file_size = file_size
        self.duration = duration
        self.duration_s = duration_s
        self.source = source
        self.isrc = isrc
        self.raw_data = {}
        self.identifier = f"{song_name}_{singers}_{ext}"


def test_dedup_versions_and_artists():
    # 1) 完全相同的录音 -> exact
    p_orig = dedup.build_song_profile("晴天", "周杰伦", "叶惠美", duration=269, ext="flac", size_bytes=32 * 1048576)
    p_same = dedup.build_song_profile("晴天 (原版)", "周杰伦 (Jay Chou)", "叶惠美", duration=269.4, ext="flac", size_bytes=31 * 1048576)
    m = dedup.compare_profiles(p_same, p_orig)
    check(m is not None and m["kind"] == "exact", "原版 + 歌手括号英文别名应判为 exact 重复")

    # 2) Explicit / 电影主题曲出处 -> 仍视为同版录音 exact
    p_exp = dedup.build_song_profile("Reminder (Explicit)", "The Weeknd", "Starboy (Explicit)", duration=218, ext="flac", size_bytes=35 * 1048576)
    p_clean_title = dedup.build_song_profile("Reminder", "The Weeknd", "Starboy", duration=219, ext="flac", size_bytes=35 * 1048576)
    m2 = dedup.compare_profiles(p_exp, p_clean_title)
    check(m2 is not None and m2["kind"] == "exact", "(Explicit) 与无后缀同版应判为 exact")

    p_ost1 = dedup.build_song_profile('Love Me Like You Do (From "Fifty Shades of Grey")', "Ellie Goulding", duration=252, ext="flac", size_bytes=30 * 1048576)
    p_ost2 = dedup.build_song_profile("Love Me Like You Do", "Ellie Goulding", duration=252, ext="flac", size_bytes=30 * 1048576)
    check(dedup.compare_profiles(p_ost1, p_ost2)["kind"] == "exact", "影视出处说明不应拆成不同版本")

    # 3) 原版 vs Live（含标题标 Live 与专辑标演唱会两种形态） -> 放行 (None)
    p_live_title = dedup.build_song_profile("晴天 (Live)", "周杰伦", "无与伦比演唱会", duration=292, ext="flac", size_bytes=36 * 1048576)
    check(dedup.compare_profiles(p_live_title, p_orig) is None, "原版 vs (Live) 必须放行")

    p_live_album = dedup.build_song_profile("晴天", "周杰伦", "周杰伦 2004 无与伦比演唱会", duration=269, ext="flac", size_bytes=34 * 1048576)
    check(dedup.compare_profiles(p_live_album, p_orig) is None, "原版 vs 演唱会专辑同名曲必须放行")

    # 4) 两场不同演唱会的 Live -> 放行 (None)
    p_live_2013 = dedup.build_song_profile("晴天 (2013魔天伦演唱会 Live)", "周杰伦", "魔天伦世界巡回演唱会", duration=305, ext="flac", size_bytes=38 * 1048576)
    check(dedup.compare_profiles(p_live_2013, p_live_title) is None, "两场不同演唱会 Live 必须放行")

    # 5) 原版 vs Remix & 两个不同 Remix -> 放行 (None)
    p_remix1 = dedup.build_song_profile("Reminder (Remix)", "The Weeknd, A$AP Rocky, Young Thug", duration=222, ext="flac", size_bytes=44 * 1048576)
    check(dedup.compare_profiles(p_remix1, p_exp) is None, "原版 vs Remix 必须放行")
    p_remix_a = dedup.build_song_profile("Reminder (Young Thug Remix)", "The Weeknd", duration=222, ext="flac")
    p_remix_b = dedup.build_song_profile("Reminder (ODESZA Remix)", "The Weeknd", duration=240, ext="flac")
    check(dedup.compare_profiles(p_remix_a, p_remix_b) is None, "不同混音师的 Remix 必须放行")

    # 6) 原版 vs 伴奏 / Acoustic / Taylor's Version / 粤语版 / 变速版 -> 全部放行
    for variant_title in (
        "晴天 (伴奏)", "晴天 (Instrumental)", "晴天 (钢琴版)", "晴天 (Acoustic)",
        "晴天 (粤语版)", "晴天 (Slowed + Reverb)", "晴天 (0.8x)", "晴天 (Demo)",
    ):
        pv = dedup.build_song_profile(variant_title, "周杰伦", duration=269, ext="flac")
        check(dedup.compare_profiles(pv, p_orig) is None, f"原版 vs {variant_title} 必须放行")

    p_bs_orig = dedup.build_song_profile("Blank Space", "Taylor Swift", "1989", duration=231, ext="flac")
    p_bs_tv = dedup.build_song_profile("Blank Space (Taylor's Version)", "Taylor Swift", "1989 (Taylor's Version)", duration=231, ext="flac")
    check(dedup.compare_profiles(p_bs_tv, p_bs_orig) is None, "原版 vs Taylor's Version 重录版必须放行")

    # 7) 不同歌手（翻唱 / 同名不同歌） -> 必须放行
    p_cover = dedup.build_song_profile("手写的从前", "大碗小面", duration=257, ext="flac")
    p_jay = dedup.build_song_profile("手写的从前", "周杰伦", duration=297, ext="flac")
    check(dedup.compare_profiles(p_cover, p_jay) is None, "不同歌手翻唱必须放行")

    p_female = dedup.build_song_profile("明明就 (女声版)", "余不不", duration=238, ext="flac")
    p_jay2 = dedup.build_song_profile("明明就", "周杰伦", duration=258, ext="flac")
    check(dedup.compare_profiles(p_female, p_jay2) is None, "女声翻唱版必须放行")

    # 8) 同名同歌手但时长差距显著（如 Radio Edit 180s vs Extended 320s） -> 放行
    p_radio = dedup.build_song_profile("Strobe", "deadmau5", duration=214, ext="flac")
    p_club = dedup.build_song_profile("Strobe", "deadmau5", duration=637, ext="flac")
    check(dedup.compare_profiles(p_radio, p_club) is None, "Radio Edit vs 10分钟完整版时长悬殊必须放行")

    # 9) 音质升级识别：MP3 -> FLAC & 假无损 -> 真无损 & 16bit FLAC -> Hi-Res 母带
    p_mp3 = dedup.build_song_profile("晴天", "周杰伦", duration=269, ext="mp3", size_bytes=8 * 1048576, bitrate=320000)
    m_upg1 = dedup.compare_profiles(p_orig, p_mp3)
    check(m_upg1 is not None and m_upg1["kind"] == "upgrade", "库内 MP3 下载 FLAC 应识别为 upgrade")

    p_fake = dedup.build_song_profile("晴天", "周杰伦", duration=269, ext="flac", size_bytes=22 * 1048576, verdict="lossy_transcoded")
    m_upg2 = dedup.compare_profiles(p_orig, p_fake)
    check(m_upg2 is not None and m_upg2["kind"] == "upgrade", "库内假无损下载真无损应识别为 upgrade")

    p_std_flac = dedup.build_song_profile("赛勒斯的爱", "张敬轩", duration=249, ext="flac", size_bytes=32 * 1048576, samplerate=44100, bits=16)
    p_hires = dedup.build_song_profile("赛勒斯的爱", "张敬轩", duration=249, ext="flac", size_bytes=144 * 1048576, samplerate=192000, bits=24)
    m_upg3 = dedup.compare_profiles(p_hires, p_std_flac)
    check(m_upg3 is not None and m_upg3["kind"] == "upgrade", "44.1k/16b 升 192k/24b 母带应识别为 upgrade")

    # 10) 自动选源 pick_best_candidate：拒绝 Remix / 拒绝翻唱 / 拒绝 30s 试听 / 优选最高无损
    cands = [
        DummySong("Reminder (Remix)", "The Weeknd, A$AP Rocky, Young Thug", ext="flac", file_size="143.5 MB", duration_s=222),
        DummySong("Reminder", "Other Singer", ext="flac", file_size="90.0 MB", duration_s=218),
        DummySong("Reminder", "The Weeknd", ext="flac", file_size="5.0 MB", duration_s=30),   # 30s 试听片段
        DummySong("Reminder", "The Weeknd", ext="mp3", file_size="9.0 MB", duration_s=218),
        DummySong("Reminder (Explicit)", "The Weeknd", ext="flac", file_size="42.0 MB", duration_s=218),
    ]
    best = dedup.pick_best_candidate(cands, "Reminder (Explicit)", "The Weeknd", "Starboy", target_duration_s=218)
    check(best is cands[4], f"pick_best_candidate 应排除 Remix/翻唱/试听并选中原版无损，实际选了 {getattr(best, 'song_name', None)}")


def test_playlist_url_parsing_and_watcher():
    # URL 解析
    p1, id1, _ = playlist_watcher.parse_playlist_target(
        "https://i2.y.qq.com/n3/other/pages/details/playlist.html?id=9828853746"
    )
    check((p1, id1) == ("qq", "9828853746"), "QQ 手机歌单链接解析")

    p2, id2, _ = playlist_watcher.parse_playlist_target(
        "分享歌单 https://y.qq.com/n/ryqq/playlist/9828853746 快来看看"
    )
    check((p2, id2) == ("qq", "9828853746"), "带分享文案的 QQ 网页歌单解析")

    p3, id3, _ = playlist_watcher.parse_playlist_target(
        "https://music.163.com/#/playlist?id=19723756"
    )
    check((p3, id3) == ("netease", "19723756"), "网易云歌单链接解析")

    p4, id4, _ = playlist_watcher.parse_playlist_target(
        "https://www.kugou.com/yy/special/single/4110516.html"
    )
    check((p4, id4) == ("kugou", "4110516"), "酷狗歌单链接解析")

    # 监控生命周期模拟：基线不误下存量 -> 歌单新增 2 首（1 首已在库内跳过，1 首新歌自动下载）
    tmp = tempfile.mkdtemp(prefix="watcher_ut_")
    try:
        remote_tracks = [
            {"key": "qq:m1", "title": "旧歌A", "artist": "歌手1", "album": "", "duration_s": 200},
            {"key": "qq:m2", "title": "旧歌B", "artist": "歌手2", "album": "", "duration_s": 210},
        ]
        downloaded_calls = []

        def fake_fetch(url, creds=None):
            return {
                "platform": "qq",
                "playlist_id": "9828853746",
                "url": url,
                "name": "测试监控歌单",
                "cover_url": "",
                "tracks": list(remote_tracks),
            }

        def fake_check_lib(track, upgrade_q):
            if track["title"] == "库内已有歌":
                return True, "已在曲库：库内已有歌_歌手3.flac"
            return False, ""

        def fake_download(track, sources, upgrade_q):
            downloaded_calls.append(track["key"])
            return {"status": "done", "detail": "FLAC · 35.0 MB · 网易云音乐"}

        with patch.object(playlist_watcher, "fetch_playlist", side_effect=fake_fetch):
            mon = playlist_watcher.PlaylistMonitor(
                tmp,
                get_creds_fn=lambda: {},
                check_library_fn=fake_check_lib,
                download_track_fn=fake_download,
            )
            st = mon.add_playlist("https://y.qq.com/n/ryqq/playlist/9828853746", sync_existing=False)
            check(len(st["playlists"]) == 1, "成功添加 1 个监控歌单")
            check(st["playlists"][0]["track_count"] == 2, "初始识别 2 首存量")
            check(st["playlists"][0]["known_count"] == 2, "默认仅追新：2 首存量记入基线")
            check(len(downloaded_calls) == 0, "仅追新模式下添加时不下载既有存量")

            # 模拟远程歌单新增了 2 首歌（1 首已在曲库，1 首全新）
            remote_tracks.append({"key": "qq:m3", "title": "库内已有歌", "artist": "歌手3", "album": "", "duration_s": 220})
            remote_tracks.append({"key": "qq:m4", "title": "全新单曲", "artist": "歌手4", "album": "", "duration_s": 230})

            mon.trigger_check()
            deadline = time.time() + 5.0
            while time.time() < deadline:
                cur = mon.status_payload()
                if cur["playlists"][0]["known_count"] == 4 and not cur["current_job"]:
                    break
                time.sleep(0.05)
            mon.stop()

            final = mon.status_payload()
            pl0 = final["playlists"][0]
            check(downloaded_calls == ["qq:m4"], f"应仅自动下载全新单曲 qq:m4，实际: {downloaded_calls}")
            check(pl0["downloaded_count"] == 1, "累计自动下载数应为 1")
            check(pl0["track_count"] == 4 and pl0["known_count"] == 4, "新曲目处理后更新基线到 4")
            statuses = [e["status"] for e in final["events"]]
            check("done" in statuses and "skipped" in statuses, f"动态应同时记录 done 与 skipped: {statuses}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_dedup_versions_and_artists()
    test_playlist_url_parsing_and_watcher()
    print(f"OK: {passed} 个断言全部通过")

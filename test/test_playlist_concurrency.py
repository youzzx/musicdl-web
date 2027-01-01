import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "..", ".pylibs"))

import server  # noqa: E402


class PlaylistPipelineTests(unittest.TestCase):
    def test_config_env_bounds(self):
        self.assertEqual(server._env_int("NO_SUCH_VAR_X", 4, 1, 16), 4)
        os.environ["TEST_BOUND_VAR"] = "0"
        try:
            self.assertEqual(server._env_int("TEST_BOUND_VAR", 4, 1, 16), 1)
            os.environ["TEST_BOUND_VAR"] = "100"
            self.assertEqual(server._env_int("TEST_BOUND_VAR", 4, 1, 16), 16)
            os.environ["TEST_BOUND_VAR"] = "bad"
            self.assertEqual(server._env_int("TEST_BOUND_VAR", 4, 1, 16), 4)
        finally:
            os.environ.pop("TEST_BOUND_VAR", None)

    def test_pipeline_bounds_and_terminal_conservation(self):
        tracks = [{"title": f"s{i}", "artists": ["a"]} for i in range(12)]
        events = []
        lock = threading.Lock()
        active_s = [0]
        active_d = [0]
        max_s = [0]
        max_d = [0]
        overlap = [False]
        got = [0]

        def emit(ev):
            with lock:
                events.append(ev)
            return True

        def search_fn(idx, track, task_dir, cancel_event):
            with lock:
                active_s[0] += 1
                max_s[0] = max(max_s[0], active_s[0])
                if active_d[0] > 0:
                    overlap[0] = True
            time.sleep(0.02)
            with lock:
                active_s[0] -= 1
            return {"track": track, "chosen": {"song": type("S", (), {
                "source": "QQMusicClient", "song_name": track["title"], "singers": "a",
                "ext": "mp3", "file_size": "1 MB"})()}, "candidates": [], "error": ""}

        def download_fn(idx, info, task_dir, cancel_event, events_q):
            with lock:
                active_d[0] += 1
                max_d[0] = max(max_d[0], active_d[0])
                if active_s[0] > 0:
                    overlap[0] = True
            time.sleep(0.01)
            with lock:
                active_d[0] -= 1
            return {"ok": True, "saved": [{"save_path": f"/tmp/{idx}.mp3"}], "error": ""}

        server._playlist_run_pipeline(tracks, ["QQMusicClient"], emit, search_fn, download_fn,
                                      4, 3, 6, search_timeout=5, download_timeout=5)
        finals = [e for e in events if e["type"] == "finished"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["total"], 12)
        self.assertEqual(finals[0]["ok"] + finals[0]["failed"] + finals[0]["skipped"], 12)
        self.assertEqual(finals[0]["ok"], 12)
        self.assertLessEqual(max_s[0], 4)
        self.assertLessEqual(max_d[0], 3)
        self.assertTrue(overlap[0], "search and download should overlap")
        for idx in range(12):
            finals_for = [e for e in events if e.get("index") == idx and
                          e["type"] in ("track_done", "track_error", "track_skipped")]
            self.assertEqual(len(finals_for), 1)

    def test_pipeline_skips_and_times_out_without_blocking_others(self):
        tracks = [{"title": "ok"}, {"title": ""}, {"title": "slow"}, {"title": "nomatch"}]
        events = []

        def search_fn(idx, track, task_dir, cancel_event):
            if idx == 2:
                time.sleep(0.2)
            if idx == 3:
                return {"chosen": None, "error": "no match"}
            return {"track": track, "chosen": {"song": type("S", (), {
                "source": "QQMusicClient", "song_name": "ok", "singers": "a",
                "ext": "mp3", "file_size": "1 MB"})()}, "candidates": [], "error": ""}

        def download_fn(idx, info, task_dir, cancel_event, events_q):
            return {"ok": True, "saved": [{"save_path": "/tmp/x.mp3"}], "error": ""}

        server._playlist_run_pipeline(tracks, ["QQMusicClient"], lambda e: events.append(e) or True,
                                      search_fn, download_fn, 4, 3, 6, search_timeout=0.05,
                                      download_timeout=1)
        fin = [e for e in events if e["type"] == "finished"][0]
        self.assertEqual(fin["total"], 4)
        self.assertEqual(fin["ok"] + fin["failed"] + fin["skipped"], 4)
        self.assertEqual(fin["skipped"], 2)  # empty title + no match
        self.assertEqual(fin["failed"], 1)  # timeout
        self.assertEqual(fin["ok"], 1)
        slow = [e for e in events if e.get("index") == 2 and e["type"] == "track_error"]
        self.assertEqual(len(slow), 1)

    def test_disconnect_waits_for_started_worker_cleanup(self):
        old_output = server.OUTPUT_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                events = []
                started = threading.Event()
                count = [0]

                def emit(ev):
                    events.append(ev)
                    count[0] += 1
                    # 允许首个 track_start，后续事件写失败 → 任务已启动后断连
                    return count[0] < 2

                def search_fn(idx, track, task_dir, cancel_event):
                    started.set()
                    cancel_event.wait(1.0)
                    return {"chosen": None, "error": "cancelled"}

                server._playlist_run_pipeline(
                    [{"title": "a"}, {"title": "b"}], ["QQMusicClient"], emit, search_fn,
                    lambda *a: {"ok": True, "saved": [], "error": ""},
                    2, 1, 2, search_timeout=5, download_timeout=5)
                self.assertTrue(started.is_set())
                self.assertFalse(any(e["type"] == "finished" for e in events))
                temp_root = os.path.join(tmp, ".temp", "playlist")
                self.assertFalse(os.path.exists(temp_root) and os.listdir(temp_root))
        finally:
            server.OUTPUT_DIR = old_output

    def test_download_timeout_and_retry_on_postprocess_failure(self):
        old_output = server.OUTPUT_DIR
        old_timeout = server.PLAYLIST_DOWNLOAD_TIMEOUT
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                # 下载阶段超时：任务应记一次 timeout 失败，另一首仍能完成
                events = []
                tracks = [{"title": "slow"}, {"title": "ok"}]

                def search_fn(idx, track, task_dir, cancel_event):
                    song = types.SimpleNamespace(source="QQMusicClient", song_name=track["title"],
                                                 singers="a", ext="mp3", file_size="1 MB")
                    return {"track": track, "chosen": {"song": song}, "candidates": [], "error": ""}

                def download_fn(idx, info, task_dir, cancel_event, events_q):
                    if idx == 0:
                        cancel_event.wait(0.25)
                        return {"ok": True, "saved": [{"save_path": "/tmp/late.mp3"}], "error": ""}
                    return {"ok": True, "saved": [{"save_path": "/tmp/ok.mp3"}], "error": ""}

                server._playlist_run_pipeline(tracks, ["QQMusicClient"],
                                              lambda e: events.append(e) or True,
                                              search_fn, download_fn, 2, 1, 2,
                                              search_timeout=1, download_timeout=0.03)
                fin = [e for e in events if e["type"] == "finished"][0]
                self.assertEqual(fin["total"], 2)
                self.assertEqual(fin["ok"] + fin["failed"] + fin["skipped"], 2)
                self.assertEqual(fin["failed"], 1)
                self.assertEqual(fin["ok"], 1)
                slow = [e for e in events if e.get("index") == 0 and
                        e["type"] in ("track_done", "track_error", "track_skipped")]
                self.assertEqual(len(slow), 1)
                self.assertEqual(slow[0]["type"], "track_error")

                # 首选下载失败、次选后处理异常、第三候选成功：只返回一次成功并记录换源
                events.clear()
                songs = [types.SimpleNamespace(source="QQMusicClient", song_name=f"s{i}",
                                               singers="a", ext="mp3", file_size="1 MB")
                         for i in range(3)]
                candidates = [{"song": s} for s in songs]
                info = {"track": {"title": "s"}, "chosen": {"song": songs[0]},
                        "candidates": candidates, "error": ""}
                calls = []
                stages = []

                class FakeClient:
                    def __init__(self, source):
                        self.source = source

                    def download(self, song_infos=None):
                        song = song_infos[0]
                        calls.append(song.song_name)
                        if song.song_name == "s0":
                            return []
                        return [types.SimpleNamespace(song_name=song.song_name,
                                                      source="QQMusicClient",
                                                      save_path=f"/tmp/{song.song_name}.mp3")]

                def fake_finalize(song, downloaded, client=None, progress=None, task_root=None):
                    if downloaded[0].song_name == "s1":
                        raise RuntimeError("postprocess boom")
                    return [{"save_path": f"/tmp/{downloaded[0].song_name}.mp3"}]

                with mock.patch.object(server, "get_client", return_value=FakeClient("QQMusicClient")), \
                        mock.patch.object(server, "_finalize_download", side_effect=fake_finalize):
                    result = server._playlist_download_one(
                        info, task_root=tmp, cancel_event=threading.Event(),
                        stage_callback=stages.append)
                self.assertTrue(result["ok"])
                self.assertEqual(result["saved"], [{"save_path": "/tmp/s2.mp3"}])
                self.assertEqual(calls, ["s0", "s1", "s2"])
                self.assertEqual(stages.count("retry"), 2)
                self.assertIn("processing", stages)
        finally:
            server.OUTPUT_DIR = old_output
            server.PLAYLIST_DOWNLOAD_TIMEOUT = old_timeout

    def test_disconnect_cleans_unstarted_task_directories(self):
        old_output = server.OUTPUT_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                events = []

                def emit(ev):
                    events.append(ev)
                    return False  # 首个事件写失败：模拟客户端已断开

                started = []

                def search_fn(idx, track, task_dir, cancel_event):
                    started.append(idx)
                    return {"chosen": None, "error": "cancelled"}

                server._playlist_run_pipeline(
                    [{"title": "a"}, {"title": "b"}, {"title": "c"}],
                    ["QQMusicClient"], emit, search_fn,
                    lambda *a: {"ok": True, "saved": [], "error": ""},
                    2, 1, 2, search_timeout=1, download_timeout=1)
                self.assertFalse(any(e["type"] == "finished" for e in events))
                self.assertEqual(started, [])
                temp_root = os.path.join(tmp, ".temp", "playlist")
                self.assertFalse(os.path.exists(temp_root) and os.listdir(temp_root))
        finally:
            server.OUTPUT_DIR = old_output

    def test_report_source_only_one_terminal(self):
        events = []
        calls = [0]

        def search_fn(idx, track, task_dir, cancel_event):
            return {"track": track, "chosen": {"song": type("S", (), {
                "source": "QQMusicClient", "song_name": "a", "singers": "b",
                "ext": "mp3", "file_size": "1 MB"})()}, "candidates": [], "error": ""}

        def download_fn(idx, info, task_dir, cancel_event, events_q):
            calls[0] += 1
            if calls[0] == 1:
                return {"ok": False, "error": "first source failed"}
            return {"ok": True, "saved": [{"save_path": "/tmp/a.mp3"}], "error": ""}

        # 单候选回退本身由 _playlist_download_one 负责；这里验证流水线只记一次终态
        server._playlist_run_pipeline([{"title": "a"}], ["QQMusicClient"],
                                      lambda e: events.append(e) or True,
                                      search_fn, download_fn, 2, 1, 2,
                                      search_timeout=1, download_timeout=1)
        finals = [e for e in events if e["type"] in ("track_done", "track_error", "track_skipped")]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["type"], "track_error")

    def test_cancel_stops_dispatch_without_finished(self):
        events = []
        started = []

        def search_fn(idx, track, task_dir, cancel_event):
            started.append(idx)
            cancel_event.wait(0.2)
            return {"chosen": None, "error": "已取消"}

        tracks = [{"title": f"t{i}"} for i in range(10)]
        # 通过 emit 失败模拟客户端断开，流水线应停止新任务且不发 finished
        count = [0]

        def emit(ev):
            events.append(ev)
            count[0] += 1
            return count[0] < 3

        server._playlist_run_pipeline(tracks, ["QQMusicClient"], emit, search_fn,
                                      lambda *a: {"ok": True, "saved": [], "error": ""},
                                      2, 1, 2, search_timeout=1, download_timeout=1)
        self.assertFalse(any(e["type"] == "finished" for e in events))
        self.assertLessEqual(len(started), 4)

    def test_flatten_does_not_overwrite_same_name_output(self):
        old = server.OUTPUT_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                existing = os.path.join(tmp, "song.mp3")
                with open(existing, "w") as fh:
                    fh.write("old")
                task_dir = os.path.join(tmp, ".temp", "task_9", "sub")
                os.makedirs(task_dir)
                cur = os.path.join(task_dir, "song.mp3")
                with open(cur, "w") as fh:
                    fh.write("new")
                new_path = server._flatten_output(cur, task_root=os.path.join(tmp, ".temp", "task_9"))
                self.assertNotEqual(new_path, existing)
                with open(existing) as fh:
                    self.assertEqual(fh.read(), "old")
                with open(new_path) as fh:
                    self.assertEqual(fh.read(), "new")
        finally:
            server.OUTPUT_DIR = old

    def test_tidy_output_only_touches_task_directory(self):
        old = server.OUTPUT_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                task = os.path.join(tmp, ".temp", "task_1")
                other = os.path.join(tmp, ".temp", "task_2")
                os.makedirs(task)
                os.makedirs(other)
                open(os.path.join(task, "x.pkl"), "w").close()
                other_file = os.path.join(other, "y.pkl")
                open(other_file, "w").close()
                server._tidy_output(task_root=task)
                self.assertFalse(os.path.exists(os.path.join(task, "x.pkl")))
                self.assertTrue(os.path.exists(other_file))
                server._tidy_output(task_root=os.path.join(tmp, ".."))
                self.assertTrue(os.path.exists(other_file))
        finally:
            server.OUTPUT_DIR = old

    def test_flatten_rejects_paths_outside_task_root(self):
        old = server.OUTPUT_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                server.OUTPUT_DIR = tmp
                other = os.path.join(tmp, "other")
                os.makedirs(other)
                src = os.path.join(other, "a.mp3")
                with open(src, "w") as fh:
                    fh.write("x")
                task = os.path.join(tmp, ".temp", "task_1")
                os.makedirs(task)
                self.assertEqual(server._flatten_output(src, task_root=task), src)
                self.assertTrue(os.path.exists(src))
        finally:
            server.OUTPUT_DIR = old


class PlaylistQualityTests(unittest.TestCase):
    def test_pick_best_prefers_flac(self):
        wanted = {"title": "晴天", "artists": ["周杰伦"]}
        base = {"song_name": "晴天", "singers": "周杰伦"}
        candidates = [
            dict(base, ext="wav", file_size="120 MB"),
            dict(base, ext="flac", file_size="30 MB"),
            dict(base, ext="mp3", file_size="10 MB"),
        ]
        best, _ = server.playlist.pick_best(candidates, wanted)
        self.assertEqual(best["ext"], "flac")

    def test_fast_flac_exits_early_without_waiting_for_hung_netease(self):
        old_timeout = server.PLAYLIST_TRACK_TIMEOUT
        old_flac_grace = server.PLAYLIST_FLAC_GRACE_SEC
        try:
            server.PLAYLIST_TRACK_TIMEOUT = 1.5
            server.PLAYLIST_FLAC_GRACE_SEC = 0.08

            def fake_search_one(client, src, kw):
                if src == "QQMusicClient":
                    return [types.SimpleNamespace(
                        source="QQMusicClient", song_name="晴天", singers="周杰伦",
                        album="叶惠美", ext="flac", file_size="31.0 MB",
                        with_valid_download_url=True,
                    )]
                time.sleep(3.0)  # 模拟网易云/酷狗第三方解析卡死超时
                return []

            t0 = time.monotonic()
            with mock.patch.object(server, "available_sources",
                                   return_value=["QQMusicClient", "NeteaseMusicClient", "KugouMusicClient"]), \
                    mock.patch.object(server, "get_client", return_value=object()), \
                    mock.patch.object(server, "_search_one_source", side_effect=fake_search_one):
                res = server._playlist_search_tracks(
                    [{"title": "晴天", "artists": ["周杰伦"]}],
                    ["QQMusicClient", "NeteaseMusicClient", "KugouMusicClient"],
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.7, "已命中 FLAC 时应提前退出，不等慢源卡满超时")
            self.assertIsNotNone(res[0]["chosen"])
            self.assertEqual(res[0]["chosen"]["ext"], "flac")
            self.assertEqual(res[0]["chosen"]["source"], "QQMusicClient")
        finally:
            server.PLAYLIST_TRACK_TIMEOUT = old_timeout
            server.PLAYLIST_FLAC_GRACE_SEC = old_flac_grace

    def test_hung_netease_never_discards_partial_candidate_before_outer_timeout(self):
        old_timeout = server.PLAYLIST_TRACK_TIMEOUT
        old_upgrade_grace = server.PLAYLIST_UPGRADE_GRACE_SEC
        try:
            server.PLAYLIST_TRACK_TIMEOUT = 0.35
            server.PLAYLIST_UPGRADE_GRACE_SEC = 0.15

            def fake_search_one(client, src, kw):
                if src == "QQMusicClient":
                    return [types.SimpleNamespace(
                        source="QQMusicClient", song_name="晴天", singers="周杰伦",
                        album="叶惠美", ext="mp3", file_size="9.5 MB",
                        with_valid_download_url=True,
                    )]
                time.sleep(2.5)  # 模拟 Netease 超出 PLAYLIST_TRACK_TIMEOUT（原 300s 倒挂场景）
                return []

            events = []
            with mock.patch.object(server, "available_sources",
                                   return_value=["QQMusicClient", "NeteaseMusicClient"]), \
                    mock.patch.object(server, "get_client", return_value=object()), \
                    mock.patch.object(server, "_search_one_source", side_effect=fake_search_one):
                def search_fn(idx, track, task_dir, cancel_event):
                    return server._playlist_search_tracks(
                        [track], ["QQMusicClient", "NeteaseMusicClient"],
                        task_dir=task_dir, cancel_event=cancel_event,
                    )[0]

                server._playlist_run_pipeline(
                    [{"title": "晴天", "artists": ["周杰伦"]}],
                    ["QQMusicClient", "NeteaseMusicClient"],
                    lambda e: events.append(e) or True,
                    search_fn,
                    lambda *a: {"ok": True, "saved": [{"save_path": "/tmp/晴天.mp3"}], "error": ""},
                    2, 2, 4,
                    search_timeout=server.PLAYLIST_TRACK_TIMEOUT + 1.0,
                    download_timeout=2.0,
                )
            fin = [e for e in events if e["type"] == "finished"][0]
            self.assertEqual(fin["ok"], 1, f"即使慢源卡死也不应触发外层超时丢弃已有候选: {events}")
            self.assertEqual(fin["failed"], 0)
        finally:
            server.PLAYLIST_TRACK_TIMEOUT = old_timeout
            server.PLAYLIST_UPGRADE_GRACE_SEC = old_upgrade_grace


class QqOfficialTests(unittest.TestCase):
    def test_official_cookie_only_when_enabled_and_present(self):
        creds = {"sources": {"QQMusicClient": "plain"}, "quark": "",
                 "qq_official": {"enabled": True, "cookie": "vip"}}
        cfg = server._source_cfg("QQMusicClient", creds, qq_official=True)
        self.assertEqual(cfg["default_search_cookies"], "vip")
        off = dict(creds, qq_official={"enabled": False, "cookie": "vip"})
        self.assertEqual(
            server._source_cfg("QQMusicClient", off, qq_official=True)["default_search_cookies"],
            "plain")
        nocookie = dict(creds, qq_official={"enabled": True, "cookie": ""})
        self.assertEqual(
            server._source_cfg("QQMusicClient", nocookie, qq_official=True)["default_search_cookies"],
            "plain")
        other = server._source_cfg("KugouMusicClient", creds, qq_official=True)
        self.assertNotIn("default_search_cookies", other)

    def test_netease_and_kugou_official_cookies(self):
        creds = {"sources": {"NeteaseMusicClient": "plain-wy", "KugouMusicClient": "plain-kg"},
                 "quark": "",
                 "qq_official": {"enabled": False, "cookie": ""},
                 "netease_official": {"enabled": True, "cookie": "MUSIC_U=member"},
                 "kugou_official": {"enabled": True, "cookie": "token=member"}}
        self.assertEqual(
            server._source_cfg("NeteaseMusicClient", creds, qq_official=True)["default_search_cookies"],
            "MUSIC_U=member")
        self.assertEqual(
            server._source_cfg("KugouMusicClient", creds, qq_official=True)["default_search_cookies"],
            "token=member")
        self.assertTrue(server.official_active("NeteaseMusicClient", creds))
        self.assertTrue(server.official_active("KugouMusicClient", creds))
        self.assertFalse(server.official_active("QQMusicClient", creds))
        off = dict(creds, netease_official={"enabled": False, "cookie": "MUSIC_U=member"})
        self.assertEqual(
            server._source_cfg("NeteaseMusicClient", off, qq_official=True)["default_search_cookies"],
            "plain-wy")

    def test_netease_search_timeout_is_longer(self):
        self.assertEqual(server._search_timeout_for("NeteaseMusicClient", 120),
                         max(120, server.NETEASE_SEARCH_TIMEOUT))
        self.assertEqual(server._search_timeout_for("QQMusicClient", 120), 120)
        self.assertEqual(server._search_timeout_for("NeteaseMusicClient", 600), 600)

    def test_client_does_not_inject_request_timeout(self):
        captured = {}

        class FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        creds = {"sources": {}, "quark": "", "qq_official": {"enabled": False, "cookie": ""}}
        with mock.patch.object(server, "_musicdl", types.SimpleNamespace(MusicClient=FakeClient)), \
                mock.patch.object(server, "load_credentials", return_value=creds):
            server.get_client(["NeteaseMusicClient"], work_dir="C:/tmp")
        self.assertNotIn("requests_overrides", captured)

    def test_search_falls_back_when_official_returns_empty(self):
        class Client:
            def __init__(self, official):
                self.official = official

        calls = []

        def fake_get_client(sources, work_dir=None, qq_official=None):
            calls.append((sources, qq_official))
            return Client(qq_official)

        def fake_search(client, source, keyword):
            return [] if client.official else [object()]

        with mock.patch.object(server, "official_active", return_value=True), \
                mock.patch.object(server, "get_client", side_effect=fake_get_client), \
                mock.patch.object(server, "_search_one_source", side_effect=fake_search):
            songs = server._search_source_with_fallback(
                Client(True), "QQMusicClient", "kw")
        self.assertEqual(len(songs), 1)
        self.assertEqual(calls, [(["QQMusicClient"], False)])

    def test_download_falls_back_when_official_fails(self):
        class Client:
            def __init__(self, official):
                self.official = official

            def download(self, song_infos=None):
                return [] if self.official else song_infos

        song = types.SimpleNamespace(source="QQMusicClient")
        with mock.patch.object(server, "official_active", return_value=True), \
                mock.patch.object(server, "get_client", return_value=Client(False)) as get_client:
            downloaded, used = server._download_song(song, client=Client(True))
        self.assertEqual(downloaded, [song])
        self.assertFalse(used.official)
        self.assertEqual(get_client.call_args.kwargs.get("qq_official"), False)


class RawCookieRecognitionTests(unittest.TestCase):
    def _validate(self, payload):
        with mock.patch.object(server, "load_credentials", return_value={"quark": "", "sources": {}, **server._official_blank()}):
            return server.validate_and_build_credentials(payload)

    def test_kugou_nested_raw_web_cookie(self):
        raw = "kg_mid=mid998877; kg_dfid=dfid112233; KuGoo=KugooID=123456789&KugooPwd=pwdhash&RegState=1&t=abcdef1234567890abcdef"
        data, errs = self._validate({"kugou_official": {"enabled": True, "cookie": raw}})
        self.assertEqual(errs, {})
        ck = data["kugou_official"]["cookie"]
        self.assertIn("token=abcdef1234567890abcdef", ck)
        self.assertIn("userid=123456789", ck)
        self.assertIn("dfid=dfid112233", ck)
        self.assertIn("KUGOU_API_MID=mid998877", ck)

    def test_kugou_urlencoded_and_standalone_value(self):
        raw1 = "KuGoo=KugooID%3D987654321%26t%3Dfedcba0987654321"
        data1, errs1 = self._validate({"kugou_official": {"enabled": True, "cookie": raw1}})
        self.assertEqual(errs1, {})
        self.assertIn("token=fedcba0987654321", data1["kugou_official"]["cookie"])
        self.assertIn("userid=987654321", data1["kugou_official"]["cookie"])

        raw2 = "KugooID%3D555666777%26t%3D1122334455667788"
        data2, errs2 = self._validate({"kugou_official": {"enabled": True, "cookie": raw2}})
        self.assertEqual(errs2, {})
        self.assertIn("userid=555666777", data2["kugou_official"]["cookie"])
        self.assertIn("token=1122334455667788", data2["kugou_official"]["cookie"])

    def test_kugou_devtools_tsv_json_array_curl_and_gateway_url(self):
        tsv = "Name\tValue\tDomain\nKuGoo\tKugooID=111222333&t=tokentokentoken123\t.kugou.com\nkg_dfid\tdfid999\t.kugou.com"
        d_tsv, e_tsv = self._validate({"kugou_official": {"enabled": True, "cookie": tsv}})
        self.assertEqual(e_tsv, {})
        self.assertIn("userid=111222333", d_tsv["kugou_official"]["cookie"])
        self.assertIn("dfid=dfid999", d_tsv["kugou_official"]["cookie"])

        json_arr = '[{"name":"KuGoo","value":"KugooID=222333444&t=jsontoken12345678"},{"name":"kg_mid","value":"mid555"}]'
        d_arr, e_arr = self._validate({"kugou_official": {"enabled": True, "cookie": json_arr}})
        self.assertEqual(e_arr, {})
        self.assertIn("token=jsontoken12345678", d_arr["kugou_official"]["cookie"])
        self.assertIn("KUGOU_API_MID=mid555", d_arr["kugou_official"]["cookie"])

        curl_txt = "curl 'https://www.kugou.com/' \\\n  -H 'user-agent: Mozilla/5.0' \\\n  -b 'kg_dfid=d1; KuGoo=KugooID=333444555&t=curltoken12345678'"
        d_curl, e_curl = self._validate({"kugou_official": {"enabled": True, "cookie": curl_txt}})
        self.assertEqual(e_curl, {})
        self.assertIn("token=curltoken12345678", d_curl["kugou_official"]["cookie"])

        gw_url = "https://gateway.kugou.com/v5/url?token=gwtoken1234567890&userid=444555666&dfid=gwdfid"
        d_gw, e_gw = self._validate({"kugou_official": {"enabled": True, "cookie": gw_url}})
        self.assertEqual(e_gw, {})
        self.assertIn("token=gwtoken1234567890", d_gw["kugou_official"]["cookie"])
        self.assertIn("userid=444555666", d_gw["kugou_official"]["cookie"])

    def test_kugou_visitor_only_and_bare_url_still_rejected(self):
        _, e_vis = self._validate({"kugou_official": {"enabled": True, "cookie": "kg_mid=abc123; kg_dfid=def456"}})
        self.assertIn("kugou_official", e_vis)
        self.assertIn("设备追踪字段", e_vis["kugou_official"])

        _, e_url = self._validate({"kugou_official": {"enabled": True, "cookie": "https://www.kugou.com/"}})
        self.assertIn("kugou_official", e_url)


if __name__ == "__main__":
    unittest.main()

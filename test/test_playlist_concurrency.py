import os
import sys
import tempfile
import threading
import time
import unittest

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


if __name__ == "__main__":
    unittest.main()

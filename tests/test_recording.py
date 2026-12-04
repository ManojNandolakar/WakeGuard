"""Tests for the WakeGuard recording manager (unit level, real OpenCV encoder)."""

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from unittest import mock

import cv2
import numpy as np

import recording


def make_frame(width=320, height=240, value=0):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:] = value
    return frame


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 19, 17, 30, 45)


class RecordingTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.recordings_dir = os.path.join(self.tmp.name, "recordings")
        conn = sqlite3.connect(self.db_path)
        conn.execute(recording.RECORDINGS_SCHEMA_SQL)
        conn.commit()
        conn.close()
        self.manager = recording.RecordingManager(
            db_path=self.db_path, recordings_dir=self.recordings_dir
        )

    def rows(self, where="", params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM recordings %s ORDER BY id" % where, params)]
        conn.close()
        return rows


class StartRecordingTests(RecordingTestCase):
    def test_start_creates_recording_row_and_is_idempotent(self):
        first = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.assertIsInstance(first, int)

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "recording")
        self.assertEqual(row["session_id"], "sid-1")
        self.assertEqual(row["username"], "tester")
        self.assertTrue(row["filename"].endswith(".mp4"))
        self.assertFalse(os.path.isabs(row["filename"]))
        self.assertEqual(row["frame_count"], 0)
        self.assertIsNone(row["end_time"])
        self.assertIsNone(row["log_id"])

        second = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.assertIsNone(second)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.manager.active_recording_id("sid-1"), first)
        self.assertIsNone(self.manager.active_recording_id("sid-other"))

    def test_start_returns_none_without_identity_or_dims(self):
        self.assertIsNone(self.manager.start("", "tester", 320, 240, 20.0))
        self.assertIsNone(self.manager.start("sid-1", "", 320, 240, 20.0))
        self.assertIsNone(self.manager.start("sid-1", "tester", 0, 240, 20.0))
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.manager.active_recording_id("sid-1"))

    def test_failed_writer_records_failed_row(self):
        class DeadWriter:
            def isOpened(self):
                return False

            def release(self):
                pass

        with mock.patch.object(recording.cv2, "VideoWriter", lambda *a, **k: DeadWriter()):
            result = self.manager.start("sid-1", "tester", 320, 240, 20.0)

        self.assertIsNone(result)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIsNotNone(rows[0]["error"])
        self.assertIsNone(self.manager.active_recording_id("sid-1"))


class FilenameTests(RecordingTestCase):
    def test_filename_uses_sanitized_username_and_start_timestamp(self):
        with mock.patch.object(recording, "datetime", FixedDatetime):
            rec_id = self.manager.start(
                "sid-1", "../Jane Doe!?", 320, 240, 20.0)
        self.addCleanup(self.manager.stop, rec_id)

        row = self.rows()[0]
        self.assertEqual(row["filename"], "Jane_Doe_2026-10-19_17-30-45.mp4")
        self.assertEqual(row["start_time"], "2026-10-19 17:30:45")

        self.manager.write_frame(rec_id, make_frame())
        self.assertEqual(self.manager.stop(rec_id), "completed")
        self.assertTrue(os.path.isfile(
            os.path.join(self.recordings_dir, row["filename"])))

    def test_filename_adds_suffix_only_on_same_second_collision(self):
        with mock.patch.object(recording, "datetime", FixedDatetime):
            first = self.manager.start("sid-1", "manoj", 320, 240, 20.0)
            second = self.manager.start("sid-2", "manoj", 320, 240, 20.0)
        self.addCleanup(self.manager.stop, first)
        self.addCleanup(self.manager.stop, second)

        filenames = [row["filename"] for row in self.rows()]
        self.assertEqual(filenames, [
            "manoj_2026-10-19_17-30-45.mp4",
            "manoj_2026-10-19_17-30-45_1.mp4",
        ])


class WriteStopTests(RecordingTestCase):
    def test_write_frames_stop_finalizes_playable_video(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.assertIsNotNone(rec_id)
        for i in range(30):
            self.assertTrue(self.manager.write_frame(rec_id, make_frame(value=i * 5)))

        status = self.manager.stop(rec_id)
        self.assertEqual(status, "completed")

        row = self.rows()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["frame_count"], 30)
        self.assertIsNotNone(row["end_time"])
        self.assertGreaterEqual(row["duration_seconds"], 0.0)
        self.assertIsNone(row["error"])
        self.assertIsNone(self.manager.active_recording_id("sid-1"))

        path = os.path.join(self.recordings_dir, row["filename"])
        self.assertTrue(os.path.isfile(path))
        cap = cv2.VideoCapture(path)
        frames_read = 0
        while True:
            ok, _ = cap.read()
            if not ok:
                break
            frames_read += 1
        cap.release()
        self.assertGreaterEqual(frames_read, 10)

    def test_stop_is_idempotent_and_write_after_stop_is_rejected(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.manager.write_frame(rec_id, make_frame())

        first = self.manager.stop(rec_id)
        second = self.manager.stop(rec_id)

        self.assertEqual(first, "completed")
        self.assertEqual(second, "completed")
        frame_count_before = self.rows()[0]["frame_count"]
        self.assertFalse(self.manager.write_frame(rec_id, make_frame()))
        self.assertEqual(self.rows()[0]["frame_count"], frame_count_before)
        self.assertIsNone(self.manager.stop(99999))

    def test_size_mismatch_frames_are_skipped(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.assertTrue(self.manager.write_frame(rec_id, make_frame(320, 240)))
        self.assertFalse(self.manager.write_frame(rec_id, make_frame(64, 48)))

        self.assertEqual(self.manager.stop(rec_id), "completed")
        self.assertEqual(self.rows()[0]["frame_count"], 1)

    def test_stop_without_frames_finalizes_failed(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.assertEqual(self.manager.stop(rec_id), "failed")

        row = self.rows()[0]
        self.assertEqual(row["status"], "failed")
        self.assertIsNotNone(row["error"])


class SessionQueryTests(RecordingTestCase):
    def test_two_sessions_record_independently(self):
        rec_a = self.manager.start("sid-a", "alice", 320, 240, 20.0)
        rec_b = self.manager.start("sid-b", "bob", 320, 240, 20.0)
        self.assertIsNotNone(rec_a)
        self.assertIsNotNone(rec_b)
        self.assertNotEqual(rec_a, rec_b)

        for _ in range(5):
            self.manager.write_frame(rec_a, make_frame())
        for _ in range(9):
            self.manager.write_frame(rec_b, make_frame())

        rows_a = self.manager.list_for_session("sid-a")
        rows_b = self.manager.list_for_session("sid-b")
        self.assertEqual(len(rows_a), 1)
        self.assertEqual(len(rows_b), 1)
        self.assertEqual(rows_a[0]["username"], "alice")
        self.assertEqual(rows_b[0]["username"], "bob")

        self.assertEqual(self.manager.stop(rec_a), "completed")
        self.assertIsNone(self.manager.active_recording_id("sid-a"))
        self.assertEqual(self.manager.active_recording_id("sid-b"), rec_b)

        self.assertEqual(self.manager.stop(rec_b), "completed")
        self.assertEqual(self.manager.list_for_session("sid-b")[0]["frame_count"], 9)
        self.assertEqual(self.manager.get(rec_a)["status"], "completed")
        self.assertIsNone(self.manager.get(123456))

    def test_stop_active_for_session_returns_statuses(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.manager.write_frame(rec_id, make_frame())

        statuses = self.manager.stop_active_for_session("sid-1", reason="logout")
        self.assertEqual(statuses, ["completed"])
        self.assertEqual(self.manager.stop_active_for_session("sid-1"), [])
        self.assertEqual(self.manager.list_for_session("sid-1")[0]["status"], "completed")


class HeartbeatWatchdogTests(RecordingTestCase):
    def test_watchdog_finalizes_stale_recording_as_recovered(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        for _ in range(5):
            self.manager.write_frame(rec_id, make_frame())
        with self.manager._lock:  # both frames AND heartbeat silent for 30s
            rec = self.manager._active["sid-1"]
            rec.last_frame_time -= 30
            rec.last_heartbeat -= 30

        finalized = self.manager.watchdog_tick()
        self.assertEqual(finalized, [rec_id])

        row = self.rows()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["recovered"], 1)
        self.assertIsNone(self.manager.active_recording_id("sid-1"))

        path = os.path.join(self.recordings_dir, row["filename"])
        cap = cv2.VideoCapture(path)
        ok, _ = cap.read()
        cap.release()
        self.assertTrue(ok)

    def test_fresh_heartbeat_prevents_watchdog_finalization(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.addCleanup(self.manager.stop, rec_id)
        with self.manager._lock:  # no frames for 30s, but the heartbeat is fresh
            self.manager._active["sid-1"].last_frame_time -= 30
        self.assertTrue(self.manager.touch_heartbeat("sid-1"))

        self.assertEqual(self.manager.watchdog_tick(), [])
        self.assertEqual(self.manager.active_recording_id("sid-1"), rec_id)

    def test_touch_heartbeat_false_when_no_active_recording(self):
        self.assertFalse(self.manager.touch_heartbeat("nope"))

    def test_recover_orphans_marks_playable_and_broken(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        for _ in range(5):
            self.manager.write_frame(rec_id, make_frame())
        self.manager.stop(rec_id)

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE recordings SET status='recording', end_time=NULL WHERE id=?",
            (rec_id,))
        conn.execute(
            "INSERT INTO recordings (session_id, username, filename, start_time, frame_count, status)"
            " VALUES (?,?,?,?,?,?)",
            ("sid-2", "tester", "garbage.mp4", "2026-01-01 00:00:00", 3, "processing"))
        conn.execute(
            "INSERT INTO recordings (session_id, username, filename, start_time, frame_count, status)"
            " VALUES (?,?,?,?,?,?)",
            ("sid-3", "tester", "missing.mp4", "2026-01-01 00:00:00", 3, "recording"))
        conn.commit()
        conn.close()
        with open(os.path.join(self.recordings_dir, "garbage.mp4"), "wb") as fh:
            fh.write(b"not a video")

        results = dict(self.manager.recover_orphans())
        rows = {r["id"]: r for r in self.rows()}

        self.assertEqual(results[rec_id], "completed")
        self.assertEqual(rows[rec_id]["recovered"], 1)
        self.assertIsNotNone(rows[rec_id]["end_time"])
        self.assertGreaterEqual(rows[rec_id]["duration_seconds"], 0.0)

        bad_id = [r["id"] for r in self.rows() if r["filename"] == "garbage.mp4"][0]
        missing_id = [r["id"] for r in self.rows() if r["filename"] == "missing.mp4"][0]
        self.assertEqual(results[bad_id], "failed")
        self.assertIsNotNone(rows[bad_id]["error"])
        self.assertEqual(results[missing_id], "failed")
        self.assertIsNotNone(rows[missing_id]["error"])

    def test_watchdog_leaves_actively_written_recording_alone(self):
        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.addCleanup(self.manager.stop, rec_id)
        self.manager.write_frame(rec_id, make_frame())
        with self.manager._lock:  # heartbeat silent, but a frame just arrived
            self.manager._active["sid-1"].last_heartbeat -= 30

        self.assertEqual(self.manager.watchdog_tick(), [])
        self.assertEqual(self.manager.active_recording_id("sid-1"), rec_id)


class PathAndCellTests(RecordingTestCase):
    def test_recording_path_rejects_traversal_and_missing(self):
        self.assertIsNone(self.manager.recording_path({"filename": "../app.py"}))
        self.assertIsNone(self.manager.recording_path({"filename": "/etc/hosts"}))
        self.assertIsNone(self.manager.recording_path({"filename": ""}))
        self.assertIsNone(self.manager.recording_path({"filename": "absent.mp4"}))

        rec_id = self.manager.start("sid-1", "tester", 320, 240, 20.0)
        self.manager.write_frame(rec_id, make_frame())
        self.manager.stop(rec_id)
        row = self.rows()[0]

        path = self.manager.recording_path(row)
        self.assertIsNotNone(path)
        self.assertTrue(path.startswith(os.path.realpath(self.recordings_dir) + os.sep))

    def test_download_name_sanitized(self):
        name = self.manager.download_name_for({
            "username": "john doe! ",
            "filename": "rec_1.mp4",
            "start_time": "2026-10-16 17:30:00",
        })
        self.assertTrue(name.startswith("WakeGuard_john_doe_"))
        self.assertTrue(name.endswith(".mp4"))
        for bad in ("/", "\\", ":", " "):
            self.assertNotIn(bad, name)

        fallback = self.manager.download_name_for(
            {"username": "!!!", "filename": "rec_2.mp4", "start_time": ""})
        self.assertTrue(fallback.startswith("WakeGuard_user_"))
        self.assertTrue(fallback.endswith(".mp4"))

    def test_recording_log_cell_states(self):
        empty = recording.recording_log_cell([])
        self.assertEqual(empty["completed"], [])
        self.assertFalse(empty["processing"])
        self.assertFalse(empty["failed"])

        one = recording.recording_log_cell([{"id": 7, "status": "completed"}])
        self.assertEqual(one["completed"],
                         [{"id": 7, "download_label": "Download Recording"}])
        self.assertFalse(one["processing"])
        self.assertFalse(one["failed"])

        two = recording.recording_log_cell([
            {"id": 7, "status": "completed"},
            {"id": 9, "status": "completed"},
        ])
        labels = [entry["download_label"] for entry in two["completed"]]
        self.assertEqual(labels, ["Download Recording 1", "Download Recording 2"])

        processing = recording.recording_log_cell([{"id": 7, "status": "recording"}])
        self.assertEqual(processing["completed"], [])
        self.assertTrue(processing["processing"])
        self.assertFalse(processing["failed"])

        failed = recording.recording_log_cell([{"id": 7, "status": "failed"}])
        self.assertEqual(failed["completed"], [])
        self.assertFalse(failed["processing"])
        self.assertTrue(failed["failed"])

        mixed = recording.recording_log_cell([
            {"id": 7, "status": "completed"},
            {"id": 9, "status": "recording"},
        ])
        self.assertEqual(len(mixed["completed"]), 1)
        self.assertTrue(mixed["processing"])
        self.assertFalse(mixed["failed"])


if __name__ == "__main__":
    unittest.main()

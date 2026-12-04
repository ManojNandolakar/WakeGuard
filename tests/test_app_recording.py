"""Integration tests for the WakeGuard recording feature in app.py.

Runs against the Flask test client with a temporary database, temporary
recordings directory, a mocked camera and mocked MediaPipe landmarkers.
The real OpenCV encoder and the real finalize probe are always used.
"""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import cv2
import numpy as np

import app as app_module
import recording

OLD_LOGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT,
    login_date TEXT,
    login_time TEXT,
    logout_date TEXT,
    logout_time TEXT,
    drive_time TEXT,
    blink_count INTEGER,
    eye_closed_count INTEGER,
    yawn_count INTEGER,
    no_face_count INTEGER
)
"""


class FakeCamera:
    """Scripted camera: yields the given frames, then read() fails."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.released = False

    def isOpened(self):
        return True

    def read(self):
        if self.frames:
            return True, self.frames.pop(0)
        return False, None

    def get(self, prop):
        return 20.0

    def release(self):
        self.released = True


class FakeLandmarkerResult:
    def __init__(self):
        self.face_landmarks = []
        self.hand_landmarks = []


class FakeLandmarker:
    def detect_for_video(self, image, timestamp):
        return FakeLandmarkerResult()


def make_frames(count, width=320, height=240):
    return [np.full((height, width, 3), (i * 3) % 255, dtype=np.uint8)
            for i in range(count)]


class AppRecordingTestCase(unittest.TestCase):
    """Base: temp DB + temp recordings dir + mocked camera/landmarkers."""

    def _prepare(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.recordings_dir = os.path.join(self.tmp.name, "recordings")

        self._old_database = app_module.DATABASE
        self._old_recorder = app_module.recorder
        self._old_capture = cv2.VideoCapture
        self._old_landmarker = app_module.landmarker
        self._old_hand_landmarker = app_module.hand_landmarker
        self._old_start_alarm = app_module.start_alarm
        self._old_stop_alarm = app_module.stop_alarm

        app_module.DATABASE = self.db_path
        app_module.recorder = recording.RecordingManager(
            db_path=self.db_path, recordings_dir=self.recordings_dir)

        real_capture = self._old_capture

        self.next_frame_count = 50
        self.custom_frames = None
        self.created_cameras = []

        def dispatch_capture(source):
            # camera source 0 -> fake; anything else (finalize probe) -> real
            if source == 0:
                frames = (self.custom_frames if self.custom_frames is not None
                          else make_frames(self.next_frame_count))
                camera = FakeCamera(frames)
                self.created_cameras.append(camera)
                return camera
            return real_capture(source)

        cv2.VideoCapture = dispatch_capture
        app_module.landmarker = FakeLandmarker()
        app_module.hand_landmarker = FakeLandmarker()
        app_module.start_alarm = lambda: None
        app_module.stop_alarm = lambda: None

        # deterministic detection state (module globals otherwise leak
        # between tests in the same process)
        app_module.attention_score = 100
        app_module.no_face_start = None
        app_module.closed_start = None
        app_module.yawn_start = None
        app_module.phone_start = None
        app_module.blink_count_status = False
        app_module.eye_closed_event = False
        app_module.face_missing_event = False

        def restore():
            app_module.DATABASE = self._old_database
            app_module.recorder = self._old_recorder
            cv2.VideoCapture = self._old_capture
            app_module.landmarker = self._old_landmarker
            app_module.hand_landmarker = self._old_hand_landmarker
            app_module.start_alarm = self._old_start_alarm
            app_module.stop_alarm = self._old_stop_alarm

        self.addCleanup(restore)
        self.client = app_module.app.test_client()

    def setUp(self):
        self._prepare()
        app_module.init_db()

    # ------------------------------------------------------------- helpers
    def login(self, name="tester", password="pw"):
        app_module.users[name] = password
        response = self.client.post(
            "/login", data={"name": name, "password": password})
        self.assertEqual(response.status_code, 302)
        return name

    def session_monitor_id(self):
        with self.client.session_transaction() as sess:
            return sess.get("monitor_session_id")

    def db_rows(self, table="logs", where="", params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM %s %s ORDER BY id" % (table, where), params)]
        conn.close()
        return rows

    def stream(self, chunks=3):
        """Open /video_feed and pull `chunks` multipart frames."""
        response = self.client.get("/video_feed", buffered=False)
        iterator = iter(response.response)
        pulled = []
        for _ in range(chunks):
            pulled.append(next(iterator))
        return response, pulled

    # ------------------------------------------- recording build helpers
    def make_completed_recording(self, session_id="sid-dl", username="tester", frames=5):
        rec_id = app_module.recorder.start(session_id, username, 320, 240, 20.0)
        for _ in range(frames):
            app_module.recorder.write_frame(rec_id, make_frames(1)[0])
        self.assertEqual(app_module.recorder.stop(rec_id), "completed")
        return app_module.recorder.get(rec_id)

    def make_active_recording(self, session_id="sid-live", username="tester", frames=1):
        rec_id = app_module.recorder.start(session_id, username, 320, 240, 20.0)
        for _ in range(frames):
            app_module.recorder.write_frame(rec_id, make_frames(1)[0])
        return rec_id

    def make_failed_recording(self, session_id, username="tester"):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            "INSERT INTO recordings (session_id, username, filename, start_time,"
            " frame_count, status, error) VALUES (?,?,?,?,?,?,?)",
            (session_id, username, "rec_failed_%s.mp4" % session_id,
             "2026-10-16 10:00:00", 0, "failed", "no frames were written"))
        conn.commit()
        conn.close()
        return cursor.lastrowid

    def seed_log(self, username="tester", session_id=None, logout_time="11:00:00"):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            "INSERT INTO logs (username, login_date, login_time, logout_date,"
            " logout_time, drive_time, blink_count, eye_closed_count, yawn_count,"
            " no_face_count, session_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (username, "2026-10-16", "10:00:00", "2026-10-16", logout_time,
             "3600", 5, 1, 2, 0, session_id))
        conn.commit()
        conn.close()
        return cursor.lastrowid


class MigrationTests(AppRecordingTestCase):
    def setUp(self):
        self._prepare()
        conn = sqlite3.connect(self.db_path)
        conn.execute(OLD_LOGS_SCHEMA)
        conn.execute(
            "INSERT INTO logs (username, login_date, login_time, logout_date,"
            " logout_time, drive_time, blink_count, eye_closed_count, yawn_count,"
            " no_face_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("legacy", "2026-01-01", "10:00:00", "2026-01-01", "11:00:00",
             "3600", 10, 2, 3, 4))
        conn.commit()
        conn.close()

        app_module.init_db()

    def test_init_db_migrates_legacy_logs_preserving_rows(self):
        conn = sqlite3.connect(self.db_path)
        cols = [row[1] for row in conn.execute("PRAGMA table_info(logs)")]
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        conn.close()

        self.assertIn("session_id", cols)
        self.assertIn("recordings", tables)

        rows = self.db_rows("logs")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["username"], "legacy")
        self.assertEqual(row["drive_time"], "3600")
        self.assertEqual(row["blink_count"], 10)
        self.assertIsNone(row["session_id"])
        self.assertEqual(self.db_rows("recordings"), [])

    def test_init_db_is_repeatable_on_migrated_db(self):
        app_module.init_db()  # second run must not fail or duplicate columns
        conn = sqlite3.connect(self.db_path)
        cols = [row[1] for row in conn.execute("PRAGMA table_info(logs)")]
        conn.close()
        self.assertEqual(cols.count("session_id"), 1)
        self.assertEqual(len(self.db_rows("logs")), 1)


class LoginSessionTests(AppRecordingTestCase):
    def test_login_mints_monitor_session_id(self):
        self.login()
        sid = self.session_monitor_id()
        self.assertIsInstance(sid, str)
        self.assertEqual(len(sid), 32)
        int(sid, 16)  # valid hex

        self.client.get("/logout")
        self.login()
        self.assertNotEqual(self.session_monitor_id(), sid)


class StreamRecordingTests(AppRecordingTestCase):
    def test_stream_starts_recording_and_finalizes_on_close(self):
        self.login()
        sid = self.session_monitor_id()

        response, pulled = self.stream(chunks=3)

        self.assertIn(b"Content-Type: image/jpeg", pulled[0])
        rec_id = app_module.recorder.active_recording_id(sid)
        self.assertIsNotNone(rec_id)
        rows = self.db_rows("recordings")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "recording")
        self.assertEqual(rows[0]["session_id"], sid)
        self.assertEqual(rows[0]["username"], "tester")
        self.assertRegex(
            rows[0]["filename"],
            r"^tester_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.mp4$")

        response.close()

        row = self.db_rows("recordings")[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["frame_count"], 3)
        self.assertIsNone(app_module.recorder.active_recording_id(sid))
        self.assertTrue(self.created_cameras[-1].released)

        path = os.path.join(self.recordings_dir, row["filename"])
        self.assertTrue(os.path.isfile(path))
        cap = cv2.VideoCapture(path)
        ok, _ = cap.read()
        cap.release()
        self.assertTrue(ok)

    def test_camera_failure_mid_stream_finalizes_partial_recording(self):
        self.login()
        self.next_frame_count = 2

        response = self.client.get("/video_feed", buffered=False)
        iterator = iter(response.response)
        pulled = []
        for _ in range(2):
            pulled.append(next(iterator))
        self.assertIn(b"Content-Type: image/jpeg", pulled[0])

        # camera exhausted -> read() fails -> loop breaks -> finally finalizes
        with self.assertRaises(StopIteration):
            next(iterator)
        response.close()

        rows = self.db_rows("recordings")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["frame_count"], 2)

        path = os.path.join(self.recordings_dir, rows[0]["filename"])
        cap = cv2.VideoCapture(path)
        ok, _ = cap.read()
        cap.release()
        self.assertTrue(ok)
        self.assertTrue(self.created_cameras[-1].released)

    def test_second_stream_does_not_start_duplicate_recording(self):
        self.login()
        sid = self.session_monitor_id()

        first, _ = self.stream(chunks=2)
        second, _ = self.stream(chunks=2)

        rows = self.db_rows("recordings")
        self.assertEqual(len(rows), 1)
        self.assertEqual(app_module.recorder.active_recording_id(sid), rows[0]["id"])
        # frame_count is persisted on finalize; while recording the active
        # row still reads 0 but only the owning loop is writing
        self.assertEqual(rows[0]["status"], "recording")

        second.close()
        self.assertEqual(self.db_rows("recordings")[0]["status"], "recording")

        first.close()
        row = self.db_rows("recordings")[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["frame_count"], 2)

    def test_unauthenticated_stream_never_records(self):
        response, pulled = self.stream(chunks=2)

        self.assertTrue(pulled[0].startswith(b"--frame\r\n"))
        response.close()
        self.assertEqual(self.db_rows("recordings"), [])
        self.assertEqual(app_module.recorder._active, {})

    def test_recording_contains_annotated_frame_not_raw(self):
        self.login()
        self.custom_frames = [np.full((240, 320, 3), 128, dtype=np.uint8)]
        self.next_frame_count = 1

        response = self.client.get("/video_feed", buffered=False)
        iterator = iter(response.response)
        next(iterator)
        with self.assertRaises(StopIteration):
            next(iterator)
        response.close()

        row = self.db_rows("recordings")[0]
        self.assertEqual(row["status"], "completed")

        cap = cv2.VideoCapture(os.path.join(self.recordings_dir, row["filename"]))
        ok, decoded = cap.read()
        cap.release()
        self.assertTrue(ok)
        self.assertEqual(decoded.shape, (240, 320, 3))

        # the always-drawn attention bar strip (x 30..330, y 110..140) must be
        # overlay pixels (dark gray 40 or green), never the raw camera gray
        bar = decoded[110:141, 30:331]
        self.assertLess(float(bar.mean()), 100)

        # an untouched area stays close to the raw camera color
        corner = decoded[200:230, 0:25]
        self.assertGreater(float(corner.mean()), 100)
        self.assertLess(float(corner.mean()), 160)

    def test_stream_survives_recorder_start_failure(self):
        self.login()

        with mock.patch.object(app_module.recorder, "start",
                               side_effect=RuntimeError("disk full")):
            response, pulled = self.stream(chunks=2)

        self.assertEqual(len(pulled), 2)  # stream kept running
        response.close()
        self.assertEqual(self.db_rows("recordings"), [])
        self.assertTrue(self.created_cameras[-1].released)

    def test_camera_released_when_finalize_raises(self):
        self.login()
        response, _ = self.stream(chunks=1)
        camera = self.created_cameras[-1]

        with mock.patch.object(app_module.recorder, "stop",
                               side_effect=RuntimeError("db locked")):
            response.close()  # must not raise and must still release the camera

        self.assertTrue(camera.released)


class LogoutLinkTests(AppRecordingTestCase):
    def test_logout_finalizes_and_links_recording_to_log_row(self):
        self.login()
        sid = self.session_monitor_id()
        response, _ = self.stream(chunks=3)

        self.client.get("/logout")

        logs = self.db_rows("logs")
        self.assertEqual(len(logs), 1)
        log = logs[0]
        self.assertEqual(log["username"], "tester")
        self.assertEqual(log["session_id"], sid)
        self.assertIsNotNone(log["login_time"])
        self.assertIsNotNone(log["logout_time"])

        recordings = self.db_rows("recordings")
        self.assertEqual(len(recordings), 1)
        self.assertEqual(recordings[0]["status"], "completed")
        self.assertEqual(recordings[0]["log_id"], log["id"])

        with self.client.session_transaction() as sess:
            self.assertNotIn("monitor_session_id", sess)
            self.assertEqual(sess.get("user"), "tester")  # existing quirk kept

        response.close()  # generator teardown after logout is a harmless no-op
        self.assertEqual(self.db_rows("recordings")[0]["status"], "completed")


class RecordingEndpointTests(AppRecordingTestCase):
    def test_recording_endpoints_reject_non_dict_json(self):
        self.login()
        response = self.client.post("/recording/heartbeat", json=[1, 2])
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/recording/stop", json=[1, 2])
        self.assertEqual(response.status_code, 403)

    def test_heartbeat_endpoint_auth_and_state(self):
        response = self.client.post("/recording/heartbeat", json={"session_id": "x"})
        self.assertEqual(response.status_code, 401)

        self.login()
        sid = self.session_monitor_id()
        stream_response, _ = self.stream(chunks=2)

        response = self.client.post("/recording/heartbeat", json={"session_id": "wrong"})
        self.assertEqual(response.status_code, 403)

        response = self.client.post("/recording/heartbeat", json={"session_id": sid})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": True})

        stream_response.close()

        response = self.client.post("/recording/heartbeat", json={"session_id": sid})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": False})

    def test_heartbeat_extends_watchdog_deadline(self):
        self.login()
        sid = self.session_monitor_id()
        stream_response, _ = self.stream(chunks=1)

        with app_module.recorder._lock:
            rec = app_module.recorder._active[sid]
            rec.last_frame_time -= 60  # frame updates silent for 60s

        response = self.client.post("/recording/heartbeat", json={"session_id": sid})
        self.assertEqual(response.get_json(), {"ok": True})
        self.assertEqual(app_module.recorder.watchdog_tick(), [])

        # without the fresh heartbeat the same recording is stale
        with app_module.recorder._lock:
            rec.last_heartbeat -= 120
        self.assertEqual(app_module.recorder.watchdog_tick(), [rec.id])
        stream_response.close()
        self.assertEqual(self.db_rows("recordings")[0]["status"], "completed")

    def test_beacon_stop_finalizes_recording(self):
        self.login()
        sid = self.session_monitor_id()
        stream_response, _ = self.stream(chunks=2)

        payload = json.dumps({"session_id": sid})
        response = self.client.post(
            "/recording/stop", data=payload, content_type="text/plain")
        self.assertEqual(response.status_code, 204)

        row = self.db_rows("recordings")[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["frame_count"], 2)

        stream_response.close()  # finalize is idempotent
        self.assertEqual(self.db_rows("recordings")[0]["status"], "completed")

    def test_beacon_stop_unauthorized(self):
        response = self.client.post(
            "/recording/stop", data=json.dumps({}), content_type="text/plain")
        self.assertEqual(response.status_code, 401)

        self.login()
        response = self.client.post(
            "/recording/stop",
            data=json.dumps({"session_id": "nope"}),
            content_type="text/plain")
        self.assertEqual(response.status_code, 403)


class DownloadTests(AppRecordingTestCase):
    def test_download_serves_owner_file(self):
        row = self.make_completed_recording()
        self.login()

        response = self.client.get("/download_recording/%d" % row["id"])

        self.assertEqual(response.status_code, 200)
        disposition = response.headers.get("Content-Disposition", "")
        self.assertIn("attachment", disposition)
        self.assertIn("WakeGuard_tester_", disposition)
        self.assertEqual(response.mimetype, "video/mp4")

        with open(os.path.join(self.recordings_dir, row["filename"]), "rb") as fh:
            content = fh.read()
        data = response.get_data()
        self.assertEqual(len(data), len(content))
        self.assertEqual(data[:64], content[:64])

    def test_download_rejects_unauthorized_and_unavailable(self):
        row = self.make_completed_recording()

        response = self.client.get("/download_recording/%d" % row["id"])
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

        self.login(name="intruder", password="pw2")
        self.assertEqual(
            self.client.get("/download_recording/%d" % row["id"]).status_code, 403)

        self.login(name="tester", password="pw")
        self.assertEqual(
            self.client.get("/download_recording/%d" % row["id"]).status_code, 200)

        rec_id = app_module.recorder.start("sid-live", "tester", 320, 240, 20.0)
        self.assertEqual(
            self.client.get("/download_recording/%d" % rec_id).status_code, 404)
        app_module.recorder.stop(rec_id)

        os.remove(os.path.join(self.recordings_dir, row["filename"]))
        self.assertEqual(
            self.client.get("/download_recording/%d" % row["id"]).status_code, 404)

        self.assertEqual(
            self.client.get("/download_recording/999999").status_code, 404)

    def test_download_rejects_traversal_filename(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO recordings (session_id, username, filename, start_time,"
            " frame_count, status) VALUES (?,?,?,?,?,?)",
            ("sid-evil", "tester", "../app.py", "2026-01-01 00:00:00", 1, "completed"))
        conn.commit()
        conn.close()
        evil_id = self.db_rows(
            "recordings", "WHERE filename=?", ("../app.py",))[0]["id"]

        self.login()
        response = self.client.get("/download_recording/%d" % evil_id)

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"import recording", response.get_data())


class LogsPageTests(AppRecordingTestCase):
    def test_logs_page_recording_column_states(self):
        self.seed_log(session_id=None)
        self.seed_log(session_id="sid-done")
        self.seed_log(session_id="sid-live")
        self.seed_log(session_id="sid-fail")

        completed = self.make_completed_recording(session_id="sid-done")
        self.make_active_recording(session_id="sid-live")
        self.make_failed_recording("sid-fail")

        self.login()
        response = self.client.get("/logs")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        for header in ("<th>Username</th>", "<th>Login Date</th>", "<th>Login Time</th>",
                       "<th>Logout Date</th>", "<th>Logout Time</th>",
                       "<th>Driving Time(s)</th>", "<th>Blink</th>",
                       "<th>Eye Closed</th>", "<th>Yawn</th>", "<th>No Face</th>",
                       "<th>Recording</th>"):
            self.assertIn(header, html)

        self.assertIn("Download Recording", html)
        self.assertIn('href="/download_recording/%d"' % completed["id"], html)
        self.assertIn("Processing", html)
        self.assertIn("Failed", html)
        self.assertIn("Not Available", html)
        self.assertNotIn("download_recording/%d" % completed["id"], html.replace(
            'href="/download_recording/%d"' % completed["id"], ""))

    def test_logs_page_links_correct_recording_to_correct_row(self):
        self.seed_log(session_id="sid-a", logout_time="11:00:00")
        self.seed_log(session_id="sid-b", logout_time="10:00:00")
        rec_a = self.make_completed_recording(session_id="sid-a", frames=3)
        rec_b = self.make_completed_recording(session_id="sid-b", frames=3)

        self.login()
        html = self.client.get("/logs").get_data(as_text=True)
        self.assertIn('href="/download_recording/%d"' % rec_a["id"], html)
        self.assertIn('href="/download_recording/%d"' % rec_b["id"], html)

        # a second finalized recording for sid-a is listed as a numbered link
        self.make_completed_recording(session_id="sid-a", frames=2)
        html = self.client.get("/logs").get_data(as_text=True)
        self.assertIn("Download Recording 1", html)
        self.assertIn("Download Recording 2", html)

    def test_logs_page_only_lists_own_rows(self):
        self.seed_log(username="other", session_id="sid-other")
        self.make_completed_recording(session_id="sid-other", username="other")

        self.login()
        html = self.client.get("/logs").get_data(as_text=True)
        # other users' rows (and their recordings) are never shown
        self.assertNotIn("download_recording", html)
        self.assertNotIn("<td>other</td>", html)


    def test_logs_page_hides_link_for_missing_file(self):
        self.seed_log(session_id="sid-gone")
        self.make_completed_recording(session_id="sid-gone")
        row = self.db_rows("recordings")[0]
        os.remove(os.path.join(self.recordings_dir, row["filename"]))

        self.login()
        html = self.client.get("/logs").get_data(as_text=True)

        self.assertNotIn("download_recording", html)
        self.assertIn("Not Available", html)


class WatchdogAndTemplateTests(AppRecordingTestCase):
    def test_start_watchdog_finalizes_stale_recording(self):
        self.login()
        sid = self.session_monitor_id()
        response, _ = self.stream(chunks=1)
        app_module.recorder.heartbeat_timeout = 0.05

        thread = app_module.start_watchdog(interval=0.01)
        self.addCleanup(app_module.stop_watchdog)
        self.assertTrue(thread.daemon)
        time.sleep(0.2)

        row = self.db_rows("recordings")[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["recovered"], 1)
        self.assertIsNone(app_module.recorder.active_recording_id(sid))
        response.close()

    def test_live_feed_page_has_heartbeat_and_beacon_js_when_logged_in(self):
        self.login()
        sid = self.session_monitor_id()

        html = self.client.get("/live_feed").get_data(as_text=True)

        self.assertIn(sid, html)
        self.assertIn("/recording/heartbeat", html)
        self.assertIn("/recording/stop", html)
        self.assertIn("pagehide", html)
        self.assertIn("sendBeacon", html)
        self.assertIn("/video_feed", html)

    def test_live_feed_page_without_login_has_no_recording_js(self):
        html = self.client.get("/live_feed").get_data(as_text=True)
        self.assertNotIn("/recording/heartbeat", html)
        self.assertNotIn("sendBeacon", html)


if __name__ == "__main__":
    unittest.main()

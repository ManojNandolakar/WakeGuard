"""WakeGuard recording manager.

Owns the lifecycle of monitoring videos: creation, frame writing,
finalization, heartbeat tracking, watchdog recovery and download helpers.

Designed to be imported by app.py; contains no Flask dependencies so it can
be unit-tested standalone. All database access uses short-lived sqlite
connections so it is safe to call from Flask request threads and from the
watchdog thread.
"""

import os
import re
import sqlite3
import threading
import time
from datetime import datetime

import cv2

DATABASE_DEFAULT = "driver_monitoring.db"
RECORDINGS_DIR_DEFAULT = "recordings"
FPS_FALLBACK = 20.0
HEARTBEAT_TIMEOUT = 20.0

RECORDINGS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    log_id INTEGER,
    username TEXT NOT NULL,
    filename TEXT NOT NULL UNIQUE,
    start_time TEXT NOT NULL,
    end_time TEXT,
    duration_seconds REAL,
    frame_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'recording',
    recovered INTEGER NOT NULL DEFAULT 0,
    error TEXT
)
"""


class Recording:
    """In-memory state for one active recording."""

    def __init__(self, recording_id, session_id, username, filename,
                 writer, width, height, fps):
        self.id = recording_id
        self.session_id = session_id
        self.username = username
        self.filename = filename
        self.writer = writer
        self.width = width
        self.height = height
        self.fps = fps
        self.frame_count = 0
        self.status = "recording"
        self.recovered = 0
        self.error = None
        self.start_dt = datetime.now()
        self.end_dt = None
        self.last_frame_time = time.time()
        self.last_heartbeat = time.time()
        self.lock = threading.RLock()


class RecordingManager:
    def __init__(self, db_path=DATABASE_DEFAULT,
                 recordings_dir=RECORDINGS_DIR_DEFAULT,
                 fps_fallback=FPS_FALLBACK,
                 heartbeat_timeout=HEARTBEAT_TIMEOUT):
        self.db_path = db_path
        self.recordings_dir = recordings_dir
        self.fps_fallback = fps_fallback
        self.heartbeat_timeout = heartbeat_timeout
        self._lock = threading.RLock()
        self._active = {}  # session_id -> Recording

    # ------------------------------------------------------------------ db
    def _connect(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _insert_row(self, fields):
        keys = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        conn = self._connect()
        try:
            cursor = conn.execute(
                "INSERT INTO recordings (%s) VALUES (%s)" % (keys, marks),
                list(fields.values()))
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    def _update_row(self, recording_id, **fields):
        if not fields:
            return
        sets = ", ".join("%s=?" % key for key in fields)
        conn = self._connect()
        try:
            conn.execute("UPDATE recordings SET %s WHERE id=?" % sets,
                         list(fields.values()) + [recording_id])
            conn.commit()
        finally:
            conn.close()

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _now_iso():
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _sanitize_fps(self, fps):
        try:
            fps = float(fps)
        except (TypeError, ValueError):
            return self.fps_fallback
        if 5.0 <= fps <= 60.0:
            return fps
        return self.fps_fallback

    @staticmethod
    def _sanitize_username(username):
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", username or "").strip("_")
        return safe or "user"

    def _new_filename(self, username, start_dt=None):
        safe = self._sanitize_username(username)
        stamp = (start_dt or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
        base = "%s_%s" % (safe, stamp)
        name = base + ".mp4"
        suffix = 1
        while os.path.exists(os.path.join(self.recordings_dir, name)):
            name = "%s_%d.mp4" % (base, suffix)
            suffix += 1
        return name

    def _open_writer(self, path, fps, width, height):
        for fourcc in ("avc1", "mp4v"):
            writer = cv2.VideoWriter(
                path, cv2.VideoWriter_fourcc(*fourcc), fps, (width, height))
            if writer.isOpened():
                return writer
            writer.release()
        return None

    # ------------------------------------------------------------ lifecycle
    def start(self, session_id, username, width, height, fps=None):
        """Begin a recording. Returns the recording id, or None when the
        recording cannot or should not start."""
        if not session_id or not username:
            return None
        if not width or not height or width <= 0 or height <= 0:
            return None

        with self._lock:
            if session_id in self._active:
                return None

            os.makedirs(self.recordings_dir, exist_ok=True)
            start_dt = datetime.now()
            start_time = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            filename = self._new_filename(username, start_dt)
            path = os.path.join(self.recordings_dir, filename)
            fps = self._sanitize_fps(fps)

            writer = self._open_writer(path, fps, width, height)
            if writer is None:
                self._insert_row({
                    "session_id": session_id,
                    "username": username,
                    "filename": filename,
                    "start_time": start_time,
                    "frame_count": 0,
                    "status": "failed",
                    "recovered": 0,
                    "error": "VideoWriter could not be opened (no usable codec)",
                })
                return None

            try:
                recording_id = self._insert_row({
                    "session_id": session_id,
                    "username": username,
                    "filename": filename,
                    "start_time": start_time,
                    "frame_count": 0,
                    "status": "recording",
                    "recovered": 0,
                })
            except Exception as exc:  # DB unavailable: drop this attempt
                writer.release()
                try:
                    os.remove(path)
                except OSError:
                    pass
                print("Recording start failed (DB):", repr(exc))
                return None

            self._active[session_id] = Recording(
                recording_id, session_id, username, filename,
                writer, width, height, fps)
            return recording_id

    def active_recording_id(self, session_id):
        with self._lock:
            rec = self._active.get(session_id)
            return rec.id if rec else None

    def _find_active(self, recording_id):
        with self._lock:
            for rec in self._active.values():
                if rec.id == recording_id:
                    return rec
            return None

    def _get_row(self, recording_id):
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _probe_playable(path):
        """True only when the finalized file exists and yields one frame."""
        if not os.path.isfile(path):
            return False
        cap = cv2.VideoCapture(path)
        try:
            if not cap.isOpened():
                return False
            ok, _ = cap.read()
            return bool(ok)
        finally:
            cap.release()

    def stop_active_for_session(self, session_id, reason="stopped", recovered=False):
        """Finalize every active recording of a session (normally 0 or 1)."""
        statuses = []
        while True:
            with self._lock:
                rec = self._active.get(session_id)
                rec_id = rec.id if rec else None
            if rec_id is None:
                break
            status = self.stop(rec_id, reason=reason, recovered=recovered)
            if status is None:
                break
            statuses.append(status)
        return statuses

    def list_for_session(self, session_id):
        """All recordings of a session, oldest first, as dicts."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM recordings WHERE session_id=? ORDER BY id",
                (session_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get(self, recording_id):
        return self._get_row(recording_id)

    def recording_path(self, rec):
        """Absolute path of a recording's file, or None when the filename is
        not a plain basename / the file is missing / it escapes the
        recordings directory."""
        filename = (rec or {}).get("filename") or ""
        if not filename or os.path.basename(filename) != filename:
            return None
        base = os.path.realpath(self.recordings_dir)
        real = os.path.realpath(os.path.join(self.recordings_dir, filename))
        if real != base and not real.startswith(base + os.sep):
            return None
        if not os.path.isfile(real):
            return None
        return real

    def download_name_for(self, rec):
        """Safe attachment filename; never contains path separators."""
        username = (rec or {}).get("username") or "user"
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", username).strip("_") or "user"
        ext = os.path.splitext((rec or {}).get("filename") or "")[1] or ".mp4"
        stamp = ((rec or {}).get("start_time") or "").replace(":", "-").replace(" ", "_")
        return "WakeGuard_%s_%s%s" % (safe, stamp, ext)

    def touch_heartbeat(self, session_id):
        """Mark the session's active recording as alive. False if none."""
        with self._lock:
            rec = self._active.get(session_id)
            if rec is None:
                return False
            rec.last_heartbeat = time.time()
            return True

    def watchdog_tick(self):
        """Finalize recordings idle beyond heartbeat_timeout (frames AND
        heartbeats silent). Returns the ids finalized in this tick."""
        now = time.time()
        with self._lock:
            candidates = []
            for rec in self._active.values():
                if now - max(rec.last_frame_time, rec.last_heartbeat) > self.heartbeat_timeout:
                    candidates.append(rec.id)

        finalized = []
        for rec_id in candidates:
            rec = self._find_active(rec_id)
            if rec is None:
                continue
            with rec.lock:
                idle = time.time() - max(rec.last_frame_time, rec.last_heartbeat)
                if idle <= self.heartbeat_timeout:
                    continue
            status = self.stop(rec_id, reason="watchdog-timeout", recovered=True)
            if status is not None:
                finalized.append(rec_id)
        return finalized

    def recover_orphans(self):
        """Resolve rows left mid-flight by a previous process run. Returns
        (recording_id, final_status) pairs."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM recordings WHERE status IN ('recording','processing')")]
        finally:
            conn.close()

        results = []
        for row in rows:
            path = os.path.join(self.recordings_dir, row["filename"])
            if self._probe_playable(path):
                duration = None
                try:
                    start_dt = datetime.strptime(row["start_time"], "%Y-%m-%d %H:%M:%S")
                    duration = (datetime.now() - start_dt).total_seconds()
                except (TypeError, ValueError):
                    pass
                self._update_row(row["id"], status="completed", recovered=1,
                                 end_time=self._now_iso(),
                                 duration_seconds=duration)
                print("Recording %s recovered: completed" % row["id"])
                results.append((row["id"], "completed"))
            else:
                self._update_row(
                    row["id"], status="failed", recovered=1,
                    error="orphaned recording from previous run (file unreadable)")
                print("Recording %s recovered: failed" % row["id"])
                results.append((row["id"], "failed"))
        return results

    def write_frame(self, recording_id, frame):
        """Append one annotated frame. Returns False (never raises) when the
        recording is no longer active or the frame does not fit."""
        rec = self._find_active(recording_id)
        if rec is None:
            return False

        failed = False
        with rec.lock:
            if rec.status != "recording" or rec.writer is None:
                return False
            if (frame is None or frame.shape[0] != rec.height
                    or frame.shape[1] != rec.width):
                return False
            try:
                rec.writer.write(frame)
            except Exception as exc:
                rec.error = "write failed: %r" % (exc,)
                failed = True
            else:
                rec.frame_count += 1
                rec.last_frame_time = time.time()
                return True

        if failed:
            print("Recording write failed:", rec.error)
            self.stop(recording_id, reason="write-error")
        return False

    def stop(self, recording_id, reason="stopped", recovered=False):
        """Finalize a recording. Idempotent; returns the final status, or
        None for an unknown recording id."""
        with self._lock:
            rec = None
            for candidate in self._active.values():
                if candidate.id == recording_id:
                    rec = candidate
                    break
            if rec is None:
                row = self._get_row(recording_id)
                return row["status"] if row else None

            with rec.lock:
                if rec.status not in ("recording", "processing"):
                    self._active.pop(rec.session_id, None)
                    return rec.status

                rec.status = "processing"
                if recovered:
                    rec.recovered = 1
                rec.end_dt = datetime.now()
                if rec.writer is not None:
                    try:
                        rec.writer.release()
                    except Exception as exc:
                        rec.error = "release failed: %r" % (exc,)
                    rec.writer = None

                if (rec.error is None and rec.frame_count > 0
                        and self._probe_playable(
                            os.path.join(self.recordings_dir, rec.filename))):
                    final_status = "completed"
                else:
                    final_status = "failed"
                    if rec.error is None:
                        rec.error = ("no frames were written" if rec.frame_count == 0
                                     else "video file not readable after finalize")
                rec.status = final_status

                try:
                    self._update_row(
                        rec.id,
                        end_time=self._now_iso(),
                        duration_seconds=(rec.end_dt - rec.start_dt).total_seconds(),
                        frame_count=rec.frame_count,
                        status=final_status,
                        recovered=rec.recovered,
                        error=rec.error,
                    )
                except Exception as exc:
                    print("Recording metadata update failed:", repr(exc))

                self._active.pop(rec.session_id, None)
                print("Recording %s finalized: %s (%s, %d frames)"
                      % (rec.id, final_status, reason, rec.frame_count))
                return final_status


def recording_log_cell(recordings):
    """Display state for one Logs-page row, given its recordings (newest last)."""
    completed_rows = [r for r in recordings if r.get("status") == "completed"]
    processing = any(r.get("status") in ("recording", "processing") for r in recordings)

    completed = []
    multiple = len(completed_rows) > 1
    for index, row in enumerate(completed_rows, start=1):
        label = "Download Recording %d" % index if multiple else "Download Recording"
        completed.append({"id": row["id"], "download_label": label})

    failed = (not completed and not processing
              and any(r.get("status") == "failed" for r in recordings))
    return {"completed": completed, "processing": processing, "failed": failed}

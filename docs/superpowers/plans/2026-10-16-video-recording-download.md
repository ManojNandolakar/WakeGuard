# WakeGuard Video Recording & Download Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record each WakeGuard monitoring run from the existing camera pipeline, store playable videos outside `static/`, link them to the correct `logs` row via a stable session id, and offer authenticated per-row downloads on the Logs page.

**Architecture:** A new `recording.py` module owns a lock-protected `RecordingManager` (one active recording per login session, `cv2.VideoWriter` writing H.264 `.mp4` with `mp4v` fallback). `app.py`'s existing `generate_frames()` loop feeds annotated frames to the manager — no second camera is ever opened. Metadata lives in a new `recordings` SQLite table plus a nullable `logs.session_id` column (added by migration). New endpoints: heartbeat, beacon-stop, and authenticated download. A daemon watchdog finalizes recordings abandoned by dead browsers; a startup pass recovers orphans from previous process runs.

**Tech Stack:** Flask (existing), OpenCV 4.13 (`avc1`→`mp4v` verified working in this environment), SQLite (existing `driver_monitoring.db`), stdlib `unittest` (pytest is unavailable — venv `pip` is broken, no new dependencies to be installed).

**Spec:** The user's feature request for this session (Steps 1–7), summarized in Global Constraints below. Decisions confirmed by the user: app.py only; recorded video = annotated frame exactly as the live feed shows the driver (not a screen capture); multiple recordings per log row listed as separate links; `/live_feed` + `/video_feed` streaming access unchanged (recording itself requires a login).

## Global Constraints

- Modify only `app.py`, `templates/live_feed.html`, `templates/logs.html`; create `recording.py`, `tests/`, `recordings/` (runtime), `backups/`, `docs/`. Leave `main.py`, `model.py`, `driver_copy.py` untouched.
- Not a git repo: no commits. Before the first edit, snapshot `app.py`, both templates, and `driver_monitoring.db` into `backups/<YYYYmmdd-HHMMSS>/`.
- No new dependencies; tests run with `./venv/bin/python -m unittest discover -s tests -t .`.
- Never delete existing recordings, DB rows, or files. Never overwrite an existing recording filename.
- Do not open a second `cv2.VideoCapture(0)`; frames are written from the existing `generate_frames()` loop only.
- Codec: try `avc1` + `.mp4`; if `VideoWriter.isOpened()` is false, fall back to `mp4v` + `.mp4`; if both fail, record a `failed` metadata row and continue streaming normally.
- Store recordings in `recordings/` (server-side, outside `static/`); store only the file's basename in the DB — never absolute paths, never expose paths to users.
- Downloads: require login; only the recording's owner (`username` match) may download; only `status='completed'` rows with a validated, existing file are served, as an attachment.
- Recording starts on the first frame of an authenticated stream; stops on stream end (generator teardown), `pagehide` beacon, logout, or watchdog timeout (20 s without frames *and* heartbeat; JS heartbeat every 5 s; watchdog ticks every 5 s).
- Preserve all existing behavior: detection counters, alarm, Arduino, drive_time, login/logout, existing `logs` INSERT columns and ordering, navigation and styling of all templates.
- `logs.session_id` is nullable so all 8 existing rows keep working; the Logs page shows `Not Available` for them.

## Review Focus

Most-implied-but-untested failure modes, each pinned to a task below:

1. Browser/tab killed without logout → watchdog finalizes with `recovered=1`; partial file stays playable (Task 4).
2. Rapid reload / second tab → must not create a duplicate recording or resurrect a beacon-stopped one (Tasks 3, 7, 9).
3. Camera dies mid-recording → partial file finalized as `completed` if readable, `failed` if not; stream never crashes (Tasks 1, 2, 7).
4. Malicious/lost filename in DB (traversal, missing file) → download refused, no path leakage (Tasks 5, 10).
5. Concurrent DB access (watchdog thread + requests) → per-call short-lived connections with a busy timeout; `write_frame` never raises into the stream loop (Tasks 1–4).

---

### Task 0: Safety snapshot and scaffolding

**Files:**
- Create: `backups/<timestamp>/` (copies), `tests/`, `docs/superpowers/plans/` (this file)

- [ ] **Step 1: Snapshot existing work**

```bash
mkdir -p "backups/$(date +%Y%m%d-%H%M%S)"
# copy app.py, templates/live_feed.html, templates/logs.html, driver_monitoring.db into it
```
Expected: `ls backups/*` shows all four files.

- [ ] **Step 2: Confirm baseline import works** (13 s, MediaPipe model load)

Run: `./venv/bin/python -c "import app; print('ok')"`
Expected: prints `ok` (Arduino-not-connected message is normal).

---

### Task 1: `recording.py` — schema + `start()`

**Files:**
- Create: `recording.py`
- Create: `tests/test_recording.py`

**Interfaces (produces):**
- `RECORDINGS_SCHEMA_SQL: str` — `CREATE TABLE IF NOT EXISTS recordings (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, log_id INTEGER, username TEXT NOT NULL, filename TEXT NOT NULL UNIQUE, start_time TEXT NOT NULL, end_time TEXT, duration_seconds REAL, frame_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'recording', recovered INTEGER NOT NULL DEFAULT 0, error TEXT)`
- `class RecordingManager(db_path="driver_monitoring.db", recordings_dir="recordings", fps_fallback=20.0, heartbeat_timeout=20.0)`
- `RecordingManager.start(session_id: str, username: str, width: int, height: int, fps: float | None) -> int | None` — returns new recording id; `None` if `session_id`/`username` falsy, if a recording is already active for `session_id`, if dims are not positive, or if no writer could be opened (a `failed` row is inserted with `error`).
- `RecordingManager.active_recording_id(session_id: str) -> int | None`

**Internal shape:** `Recording` holds `id, session_id, username, filename, writer, width, height, frame_count, last_frame_time, last_heartbeat, status, recovered, lock (threading.RLock), error`. Manager keeps `self._active: dict[session_id, Recording]` under `self._lock` (RLock). DB helpers open a fresh `sqlite3.connect(self.db_path, timeout=10)` per call. Filename: `rec_<YYYYmmdd_HHMMSS>_<uuid4().hex[:8]>.mp4`; sanitize username for any future path use but keep files flat in `recordings/`. FPS sanitized to `fps_fallback` unless `5 <= fps <= 60`.

- [ ] **Step 1: Write failing tests** in `tests/test_recording.py` (module-level helper `make_manager(tmpdir)` creating the recordings dir + DB with `RECORDINGS_SCHEMA_SQL`; helper `make_frame(w=320, h=240)` returning a numpy BGR frame):

```python
def test_start_creates_recording_row_and_is_idempotent(self):
    """start() -> int id; row status='recording'; same session again -> None; exactly 1 row; active_recording_id matches."""
def test_failed_writer_records_failed_row(self):
    """With cv2.VideoWriter monkeypatched to an unopened fake, start() -> None and exactly one row status='failed' with non-null error and no active recording."""
```

- [ ] **Step 2: Run to verify they fail**

Run: `./venv/bin/python -m unittest tests.test_recording -v`
Expected: FAIL/ERROR (`ModuleNotFoundError: recording` or missing attributes).

- [ ] **Step 3: Implement `recording.py`** with the interfaces above (schema constant, sanitize fps, `os.makedirs(recordings_dir, exist_ok=True)`, writer open `avc1`→`mp4v`, insert row, register `self._active`).

- [ ] **Step 4: Run tests**

Run: `./venv/bin/python -m unittest tests.test_recording -v`
Expected: both tests PASS.

---

### Task 2: `write_frame()` + `stop()` finalization

**Files:**
- Modify: `recording.py`
- Modify: `tests/test_recording.py`

**Interfaces (produces):**
- `RecordingManager.write_frame(recording_id: int, frame) -> bool` — `False` when the recording is not active (stopped/unknown) or the frame's shape differs from the recording's `(height, width)`; never raises; updates `frame_count` and `last_frame_time`.
- `RecordingManager.stop(recording_id: int, reason: str = "stopped", recovered: bool = False) -> str | None` — idempotent; under the recording's lock: status `'processing'` → `writer.release()` → probe file with `cv2.VideoCapture` (opens and reads frame one) → `'completed'` iff `frame_count > 0` and readable, else `'failed'` with `error`; writes `end_time` (ISO), `duration_seconds` (wall clock since start), `frame_count`, final status, `recovered` to DB; removes from `_active`; returns final status (existing status if already finalized, `None` for unknown id).

- [ ] **Step 1: Write failing tests**

```python
def test_write_frames_stop_finalizes_playable_video(self):
    """start, write 30 frames, stop -> 'completed'; file exists; cv2.VideoCapture opens it, reads >=1 frame; row has end_time, frame_count==30, duration_seconds >= 0."""
def test_stop_is_idempotent_and_write_after_stop_is_rejected(self):
    """second stop() returns same status without error; write_frame after stop -> False and frame_count unchanged."""
def test_size_mismatch_frames_are_skipped(self):
    """write_frame with a 64x48 frame against a 320x240 recording -> False; frame_count unchanged; stop -> 'completed'."""
```

- [ ] **Step 2: Run to verify they fail** — `./venv/bin/python -m unittest tests.test_recording -v` → FAIL.

- [ ] **Step 3: Implement** `write_frame` and `stop` (private `_probe_playable(path) -> bool`, private `_update_row(id, **fields)`).

- [ ] **Step 4: Run tests** — expected: PASS (real OpenCV encoder involved; this is the playability proof).

---

### Task 3: Session queries + `stop_active_for_session()`

**Files:**
- Modify: `recording.py`
- Modify: `tests/test_recording.py`

**Interfaces (produces):**
- `RecordingManager.stop_active_for_session(session_id: str, reason: str = "stopped", recovered: bool = False) -> list[str]` — finalizes every active recording for the session (normally ≤1), returns final statuses.
- `RecordingManager.list_for_session(session_id: str) -> list[dict]` — all rows for the session ordered by `id ASC` (dicts).
- `RecordingManager.get(recording_id: int) -> dict | None`.

- [ ] **Step 1: Write failing tests**

```python
def test_two_sessions_record_independently(self):
    """start for s1 and s2 -> two ids/files; write 5 frames to each; lists show own frame counts; stopping s1 leaves s2 active."""
def test_stop_active_for_session_returns_statuses(self):
    """start + write + stop_active_for_session -> ['completed']; calling again -> []; list_for_session shows completed."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** the three methods.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 4: Heartbeat, watchdog, orphan recovery

**Files:**
- Modify: `recording.py`
- Modify: `tests/test_recording.py`

**Interfaces (produces):**
- `RecordingManager.touch_heartbeat(session_id: str) -> bool` — updates `last_heartbeat` for the active recording of the session; `False` if none.
- `RecordingManager.watchdog_tick() -> list[int]` — finalizes recordings idle longer than `heartbeat_timeout` (idle = `now - max(last_frame_time, last_heartbeat)`), calling `stop(id, reason="watchdog-timeout", recovered=True)`; returns finalized ids.
- `RecordingManager.recover_orphans() -> list[tuple[int, str]]` — for DB rows left in `'recording'`/`'processing'` (previous process): `'completed'` + `recovered=1` if the file exists, opens, and yields a frame (fill `end_time`=now, `duration_seconds` from start), else `'failed'` with `error='orphaned recording from previous run'`; returns `(id, status)` pairs.

- [ ] **Step 1: Write failing tests** (use a manager constructed with `heartbeat_timeout=0.05`)

```python
def test_watchdog_finalizes_stale_recording_as_recovered(self):
    """start + 5 frames; sleep 0.1; watchdog_tick -> [id]; row 'completed', recovered=1; file still playable."""
def test_fresh_heartbeat_prevents_watchdog_finalization(self):
    """start; touch_heartbeat; sleep 0.03; watchdog_tick -> []; recording still active."""
def test_touch_heartbeat_false_when_no_active_recording(self):
    """random session -> False."""
def test_recover_orphans_marks_playable_and_broken(self):
    """good file + row(recording) -> completed/recovered=1; garbage file + row -> failed with error; missing file + row -> failed."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** (watchdog reuses `stop` with `recovered=True`; `recover_orphans` reuses the probe).

- [ ] **Step 4: Run tests** → PASS.

---

### Task 5: Path safety, download naming, logs-cell formatter

**Files:**
- Modify: `recording.py`
- Modify: `tests/test_recording.py`

**Interfaces (produces):**
- `RecordingManager.recording_path(rec: dict) -> str | None` — `None` unless `filename` is a plain basename, file exists, and `os.path.realpath` resolves inside `realpath(recordings_dir)` (traversal rejected).
- `RecordingManager.download_name_for(rec: dict) -> str` — `WakeGuard_<sanitized username>_<start_time with :/space → -/>` + original extension; username chars outside `[A-Za-z0-9_-]` become `_`.
- Module function `recording_log_cell(recordings: list[dict]) -> dict` — pure; returns `{"completed": [{"id": int, "download_label": "Download Recording" | "Download Recording N"}], "processing": bool, "failed": bool}`.
  - `processing` = any status in `('recording', 'processing')`; `failed` = any `'failed'` and no completed and no processing; numbering applies only when multiple completed.

- [ ] **Step 1: Write failing tests**

```python
def test_recording_path_rejects_traversal_and_missing(self):
    """filename '../app.py' -> None; 'absent.mp4' -> None; real file -> absolute path under recordings dir."""
def test_download_name_sanitized(self):
    """username 'john doe! ' -> 'WakeGuard_john_doe_.mp4'-style; no '/', '\\', ':'."
def test_recording_log_cell_states(self):
    """[] -> nothing; [completed] -> 1 link 'Download Recording'; [completed, completed] -> labels 1 and 2; [recording] -> processing; [failed] -> failed; [completed, recording] -> links + processing=True."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** the three functions.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 6: app.py — migration, wiring, login session id

**Files:**
- Modify: `app.py` (imports; `recorder = recording.RecordingManager()`; `init_db()`; `login()`)
- Create: `tests/test_app_recording.py`

**Interfaces (consumes):** `RecordingManager` from Tasks 1–5.
**Interfaces (produces):** module globals `app.recorder` (module-level, tests may rebind), `app.DATABASE` (already exists), `session["monitor_session_id"]` (uuid4 hex, minted at successful login), `init_db()` now also runs the PRAGMA migration + `recorder.recover_orphans()`.

`init_db()` additions (after the existing `logs` CREATE, without touching it):

```python
cols = [r[1] for r in cursor.execute("PRAGMA table_info(logs)").fetchall()]
if "session_id" not in cols:
    cursor.execute("ALTER TABLE logs ADD COLUMN session_id TEXT")
cursor.execute(recording.RECORDINGS_SCHEMA_SQL)
```
Then `conn.commit(); conn.close()`, then `recorder.recover_orphans()`.

`login()` after `session["user"] = name`: `session["monitor_session_id"] = uuid.uuid4().hex`.

**Test setup pattern (shared by every integration test):** temporary dir; `app_module.DATABASE = <tmp>/test.db`; `app_module.recorder = recording.RecordingManager(db_path=..., recordings_dir=<tmp>/recordings)`; `app_module.init_db()`; `client = app_module.app.test_client()`; fake camera + fake landmarkers + no-op alarm helpers (helpers defined once at module top of the test file):
- `FakeCamera(frames)` — `isOpened()` True while frames remain; `read()` pops frames then `(False, None)`; `get(cv2.CAP_PROP_FPS)` → 20.0; `release()` recorded.
- `FakeLandmarker` — `detect_for_video(img, ts)` returns an object with empty `face_landmarks`/`hand_landmarks`.
- Monkeypatch `app_module.cv2.VideoCapture`, rebind `app_module.landmarker` / `app_module.hand_landmarker`, set `app_module.arduino = None`, replace `app_module.start_alarm` / `app_module.stop_alarm` with no-ops.
- Login via `app_module.users["tester"] = "pw"` + `client.post("/login", data={"name": "tester", "password": "pw"})`; fetch sid via `client.session_transaction()`.
- Stream consumption helper: `resp = client.get("/video_feed", buffered=False)`; pull N chunks from `resp.response`; later `resp.close()`.

- [ ] **Step 1: Write failing tests**

```python
def test_init_db_migrates_legacy_logs_preserving_rows(self):
    """Create DB with OLD logs schema + one row, monkeypatched DATABASE; init_db(); legacy row intact, session_id column present (NULL), recordings table exists."""
def test_login_mints_monitor_session_id(self):
    """After login, session_transaction contains a 32-hex monitor_session_id."""
```

- [ ] **Step 2: Run to verify they fail** — `./venv/bin/python -m unittest tests.test_app_recording -v` → FAIL.

- [ ] **Step 3: Implement** the app.py additions.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 7: app.py — recording inside `generate_frames()` + `/video_feed` passing identity

**Files:**
- Modify: `app.py` (`generate_frames` signature + body; `video_feed` route)
- Modify: `tests/test_app_recording.py`

**Interfaces:**
- `video_feed()` → `Response(generate_frames(session.get("user"), session.get("monitor_session_id")), mimetype=...)` (session is unavailable inside the generator — identity must be passed in).
- `generate_frames(user=None, monitor_session_id=None)`:
  - One `start` attempt, on the first frame only (`if not start_attempted and user and monitor_session_id:` via `recorder.start(monitor_session_id, user, w, h, cap.get(cv2.CAP_PROP_FPS))`); `None` result → stream continues without recording (duplicate/failed cases).
  - If recording id exists: `recorder.write_frame(recording_id, frame)` right before `cv2.imencode` (the annotated frame — exactly what the live feed shows).
  - Wrap the loop in `try: ... finally:` → `recorder.stop(recording_id, reason="stream-ended")` when an id exists, and `cap.release()`. All existing detection/overlay/alarm/Arduino code stays byte-identical.

- [ ] **Step 1: Write failing tests**

```python
def test_stream_starts_recording_and_finalizes_on_close(self):
    """login; stream 3 chunks; recorder.active_recording_id(sid) is not None and row status 'recording'; resp.close(); row 'completed'; file opens with cv2.VideoCapture (>=1 frame)."""
def test_camera_failure_mid_stream_finalizes_partial_recording(self):
    """FakeCamera with 2 frames; consume until stream ends; row 'completed', frame_count==2, file playable."""
def test_second_stream_does_not_start_duplicate_recording(self):
    """Two concurrent /video_feed streams, same session; consume from both; exactly 1 recordings row and 1 file; first stream's recording still active."""
def test_unauthenticated_stream_never_records(self):
    """No login: stream 2 chunks fine (existing behavior); recordings table stays empty."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL (recording never starts).

- [ ] **Step 3: Implement** the generator/route changes.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 8: app.py — logout finalizes and links the recording

**Files:**
- Modify: `app.py` (`logout()`)
- Modify: `tests/test_app_recording.py`

**Interfaces:** `logout()` — before the existing INSERT: `recorder.stop_active_for_session(monitor_session_id, reason="logout")` when `session.get("monitor_session_id")`. The INSERT gains the `session_id` column/value (`log_id = cursor.lastrowid` still works; when there is no monitor session id, insert `None`). After INSERT: `UPDATE recordings SET log_id=? WHERE session_id=? AND log_id IS NULL`. Finally `session.pop("monitor_session_id", None)` (do **not** touch `session["user"]` — existing quirk preserved). Counter resets unchanged.

- [ ] **Step 1: Write failing test**

```python
def test_logout_finalizes_and_links_recording_to_log_row(self):
    """login; stream 3 chunks (recording active); GET /logout; requirements:
       - exactly 1 logs row, session_id == sid, existing columns still populated;
       - its recordings row has log_id == that log id, status 'completed';
       - session no longer has monitor_session_id;
       - resp.close() afterwards raises nothing (generator finally is a no-op)."""
```

- [ ] **Step 2: Run to verify it fails** → FAIL.

- [ ] **Step 3: Implement** the logout changes.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 9: app.py — heartbeat & beacon-stop endpoints

**Files:**
- Modify: `app.py` (two new routes; import `json`)
- Modify: `tests/test_app_recording.py`

**Interfaces:**
- `POST /recording/heartbeat` (`recording_heartbeat`) — JSON `{"session_id": sid}`; `401` if not logged in; `403` if `sid` missing/mismatched with `session["monitor_session_id"]`; else `recorder.touch_heartbeat(sid)` → `{"ok": bool}`, 200.
- `POST /recording/stop` (`recording_stop`) — beacon payload; parse via `request.get_json(silent=True)` falling back to `json.loads(request.get_data(as_text=True) or "{}")` (sendBeacon may send `text/plain`); same auth rules (`401`/`403`); else `recorder.stop_active_for_session(sid, reason="pagehide")`, return empty body `204`.

- [ ] **Step 1: Write failing tests**

```python
def test_heartbeat_endpoint_auth_and_state(self):
    """no login -> 401; wrong sid -> 403; correct sid while recording -> 200 {'ok': True}; after stop -> {'ok': False}."""
def test_beacon_stop_finalizes_recording(self):
    """content_type 'text/plain' JSON body; 204; row 'completed' while stream still open; downstream resp.close() is a harmless no-op."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL (404 routes).

- [ ] **Step 3: Implement** the two routes.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 10: app.py — authenticated download endpoint

**Files:**
- Modify: `app.py` (route; import `send_file`, `abort`, `os` already there)
- Modify: `tests/test_app_recording.py`

**Interfaces:** `GET /download_recording/<int:recording_id>` (`download_recording`):
1. not logged in → `redirect(url_for("login"))` (matches existing page behavior);
2. `rec = recorder.get(recording_id)`; `None` → `abort(404)`;
3. `rec["username"] != session["user"]` → `abort(403)` (ownership, checked before any file access);
4. `rec["status"] != "completed"` → `abort(404)`;
5. `path = recorder.recording_path(rec)`; `None` (missing/traversal) → `abort(404)`;
6. `send_file(path, as_attachment=True, download_name=recorder.download_name_for(rec))`.

- [ ] **Step 1: Write failing tests**

```python
def test_download_serves_owner_file(self):
    """completed recording for 'tester' (real file via manager); logged in as tester -> 200; attachment Content-Disposition contains 'WakeGuard_tester_'; body length == file size."""
def test_download_rejects_unauthorized_and_unavailable(self):
    """not logged in -> 302 login; other user -> 403 (recording owned by 'tester'); status 'recording' -> 404; file deleted -> 404; unknown id -> 404; traversal filename row -> 404 (no path leakage in any response)."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** the route.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 11: Logs page — `Recording` column

**Files:**
- Modify: `app.py` (`logs()` route)
- Modify: `templates/logs.html`
- Modify: `tests/test_app_recording.py`

**Interfaces:** `logs()` — after fetching `data` (SELECT unchanged): build `recordings_by_session = {row["session_id"]: recorder.list_for_session(row["session_id"])}` for non-null ids and `recording_cells = {row["id"]: recording_log_cell(recordings_by_session.get(row["session_id"], []))}`; render with `data=data, recording_cells=recording_cells`.
**Template (`templates/logs.html`):** unchanged nav/head/columns plus one `<th>Recording</th>` and one `<td>` per row:

```html
{% set cell = recording_cells.get(row["id"]) %}
{% if cell and cell["completed"] %}
  {% for rec in cell["completed"] %}<a href="{{ url_for('download_recording', recording_id=rec['id']) }}">{{ rec["download_label"] }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}
  {% if cell["processing"] %}<br><small>Processing…</small>{% endif %}
{% elif cell and cell["processing"] %}Processing
{% elif cell and cell["failed"] %}Failed
{% else %}Not Available{% endif %}
```

- [ ] **Step 1: Write failing tests**

```python
def test_logs_page_recording_column_states(self):
    """Seed 4 log rows for 'tester': no session_id (legacy); sid with completed recording; sid with 'recording' status; sid with 'failed'.
       GET /logs as tester -> 200; contains '<th>Recording</th>'; 'Download Recording' + '/download_recording/<id>'; 'Processing'; 'Failed'; 'Not Available'; all original column headers still present."""
def test_logs_page_links_correct_recording_to_correct_row(self):
    """Two rows with distinct sids/recordings; the href for row A contains only recording A's id."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** the route + template changes.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 12: Live feed heartbeat/beacon JS + watchdog thread

**Files:**
- Modify: `templates/live_feed.html` (script block before `</body>`)
- Modify: `app.py` (`start_watchdog()` + call from `__main__`)
- Modify: `tests/test_app_recording.py`

**Interfaces:**
- Template script (skips entirely when no session id):

```html
<script>
(function () {
  var sessionId = {{ (session.get('monitor_session_id') or '') | tojson }};
  if (!sessionId) return;
  setInterval(function () {
    fetch("{{ url_for('recording_heartbeat') }}", {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({session_id: sessionId}), keepalive: true}).catch(function () {});
  }, 5000);
  window.addEventListener("pagehide", function () {
    navigator.sendBeacon("{{ url_for('recording_stop') }}",
      new Blob([JSON.stringify({session_id: sessionId})], {type: "application/json"}));
  });
})();
</script>
```

- `app.py`: `start_watchdog(interval=5.0)` — guarded by `_watchdog_started` flag; daemon thread loop: `time.sleep(interval)` then `recorder.watchdog_tick()` inside try/except-print. Called in `if __name__ == "__main__":` after `init_db()`.

- [ ] **Step 1: Write failing tests**

```python
def test_live_feed_renders_heartbeat_and_beacon_js(self):
    """Logged in: GET /live_feed body contains '/recording/heartbeat', 'sendBeacon', '/recording/stop', 'pagehide', the sid, and still contains '<img src="/video_feed"'."""
def test_start_watchdog_is_idempotent(self):
    """start_watchdog() twice -> _watchdog_started True and exactly one thread was started (flag/thread count assertion)."""
```

- [ ] **Step 2: Run to verify they fail** → FAIL.

- [ ] **Step 3: Implement** the template script and watchdog.

- [ ] **Step 4: Run tests** → PASS.

---

### Task 13: Full verification + manual test recipe

**Files:**
- Modify: nothing (verification only)

- [ ] **Step 1: Run the complete suite**

Run: `./venv/bin/python -m unittest discover -s tests -t . -v`
Expected: all tests PASS, zero errors. Inspect the actual output; do not claim success without it.

- [ ] **Step 2: Regression check with real app boot** (no camera consumption needed)

Run: `./venv/bin/python -c "import app; app.init_db(); print('boot ok')"`
Expected: `boot ok`, existing DB intact (count rows before/after via sqlite3).

- [ ] **Step 3: Manual real-camera verification (user runs, macOS)**

1. `./venv/bin/python app.py`; log in; open Live Feed → recording starts (a `rec_*.mp4` appears in `recordings/`).
2. Leave to Logs and return — first recording finalizes, a second starts; both linked after logout.
3. Logout → Logs page shows `Download Recording` link(s); click → file downloads and plays in QuickTime/VLC (H.264).
4. Kill the tab (Cmd+W) mid-recording → within ~25 s the file is finalized (status `completed`, `recovered=1`).
5. Close the app (Ctrl+C) mid-recording → restart → orphan row resolved to `failed` or `completed` (recovery pass).
6. Confirm alarm, Arduino behavior, counters, drive_time unchanged.

- [ ] **Step 4: Final report** — files created/modified; how start/stop works; storage locations; linking mechanism; download protection; tests passed/failed; manual tests still required; limitations (browser-close detection is best-effort; half-open sockets rely on the watchdog; multiple tabs recording only records one stream).

---

## Self-Review Notes

- Spec coverage: Steps 2.1–2.9 → Tasks 6–9, 12, 4; Step 3 → Tasks 1–5, 10; Step 4 → Tasks 10, 11; Step 5 → Task 7 (byte-identical detection code), Tasks 6, 8, 11 (schema/appends only); Step 6 → every task's test cycle + Task 13; Step 7 → Task 13 report.
- Type consistency confirmed: `monitor_session_id` (Flask session key) vs `session_id` (DB column) used consistently; all manager method names/signatures identical across tasks.
- No new dependencies; no destructive operations; backups replace git commits (no repo exists).

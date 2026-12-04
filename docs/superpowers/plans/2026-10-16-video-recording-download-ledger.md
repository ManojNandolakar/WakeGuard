# SDD ledger — plan: docs/superpowers/plans/2026-10-16-video-recording-download.md

Adaptation (no git repo exists): commits replaced by backups snapshot `backups/20261016-173011/`; final review will use a fresh subagent reviewer against a diff of backups vs current files.

Pre-flight interface scan (shared interfaces between tasks):
- T1→T7: `start(session_id, username, width, height, fps)` consistent in both.
- T2→T7: `write_frame(id, frame)`, `stop(id, reason)` consistent in both.
- T3→T8/T10/T11: `stop_active_for_session`, `get`, `list_for_session` consistent.
- T4→T6/T9/T12: `recover_orphans`, `touch_heartbeat`, `watchdog_tick` consistent.
- T5→T10/T11: `recording_path`, `download_name_for`, `recording_log_cell` consistent.
- T6→T7/T8/T11: `logs.session_id` + `session["monitor_session_id"]` naming consistent.
- T9→T12: route endpoint names `recording_heartbeat` / `recording_stop` match template `url_for` usage.
- Test-level conflict found: patching `app_module.cv2.VideoCapture` in T7 patches the shared cv2 module, which would also break `RecordingManager`'s finalize probe (`recording._probe_playable` uses `cv2.VideoCapture(path)`).
  - Task 7: Ruling: test helper dispatches fake camera when source == 0 and the real `cv2.VideoCapture` for any string path — recording probe stays real — cost if wrong: probe untested through patched path, covered directly in T2/T4 tests.

Task 1: complete (backup 20261016-173011; tests: `./venv/bin/python -m unittest tests.test_recording` → 3/3 OK; RED first: ModuleNotFoundError seen).
Task 1: Ruling: on DB-insert failure after writer open, release writer and remove the just-created zero-byte file (never touches pre-existing files) — prevents orphan junk — cost if wrong: none observable (file was empty, ours).
Task 2: Ruling: `write_frame` never calls `stop` while holding the per-recording lock (finalize happens after release) — avoids a manager↔recording lock-order inversion — cost if wrong: a rare deadlock would be possible under write-failure storms.
Task 2: complete (tests: `./venv/bin/python -m unittest tests.test_recording` → 7/7 OK; RED first: AttributeError write_frame seen; real avc1 file read back by cv2).
Task 3: complete (tests: `./venv/bin/python -m unittest tests.test_recording` → 9/9 OK; RED first: AttributeError list_for_session/stop_active_for_session seen).
Task 4: Ruling: watchdog re-checks staleness per recording immediately before finalizing (not just when collecting candidates) — closes the tiny race where a frame arrives during the tick — cost if wrong: a recording that just revived could still be finalized, watchdog-only edge.
Task 4: complete (tests: `./venv/bin/python -m unittest tests.test_recording` → 14/14 OK; RED first: AttributeError touch_heartbeat/watchdog_tick/recover_orphans seen).
Task 5: Ruling: initial edit accidentally placed `recording_log_cell` mid-class, nesting every later method inside it (valid syntax, imports fine); detected by a method-presence check + test run before proceeding; moved the function to module level at end of file — cost if wrong: none, caught pre-commit.
Task 5: complete (tests: `./venv/bin/python -m unittest tests.test_recording` → 17/17 OK; RED first: AttributeError recording_path/download_name_for/recording_log_cell seen).
Task 6: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 3/3 OK; RED first: AttributeError app.recorder seen; legacy row preserved, migration repeatable, login mints 32-hex sid).
Task 7: Ruling: implemented the try/finally guarantee via a thin `generate_frames` wrapper delegating to `_process_frames(cap, user, sid, state)` instead of reindenting the 190-line loop — identical behavior, smaller diff — cost if wrong: none (no inner line changed; all stream tests green).
Task 7: Ruling: two integration tests initially asserted DB `frame_count` before finalization and never drove the camera-exhaustion path; fixed the tests (count persists at stop time; extra `next()` triggers read-failure break) — production code correct as designed — cost if wrong: none.
Task 7: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 7/7 OK; RED first: 3 failures/no rows seen; finalize-on-close, camera-failure partial, duplicate-stream, unauthenticated cases green).
Task 8: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 8/8 OK; RED first: log session_id None seen; logout now finalizes first, links log_id, pops monitor id, user key quirk preserved).
Task 9: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 12/12 OK; RED first: 404 routes seen; heartbeat 401/403/ok, watchdog extension, beacon text/plain 204 + finalize all green).
Task 10: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 15/15 OK; RED first: 404/None seen; owner download 200 + attachment name, 302 unauth, 403 cross-user, 404s for active/missing/unknown, traversal refused without leak).
Task 11: Ruling: `test_logs_page_only_lists_own_rows` initially expected "Not Available" visible for another user's row — wrong assumption; the Logs page has always filtered by the logged-in username, so foreign rows are absent entirely; test now asserts non-leak — production unchanged — cost if wrong: none.
Task 11: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 18/18 OK; RED first: missing `<th>Recording</th>`/links seen; states Download/Processing/Failed/Not Available, per-row linking, numbering for multiple recordings all green).
Task 12: Ruling: `start_watchdog(interval=5.0)` takes an optional interval and `stop_watchdog()` exists for tests; page JS is wrapped in `{% if session.get('monitor_session_id') %}` so anonymous viewers get no recording JS — beacon payload is text/plain JSON (sendBeacon default), parsed by the fallback branch — cost if wrong: fresh interval defaults 5s in production.
Task 12: complete (tests: `./venv/bin/python -m unittest tests.test_app_recording` → 21/21 OK; RED first: AttributeError start_watchdog + missing JS seen; watchdog finalizes stale as recovered, template carries sid/heartbeat/pagehide/sendBeacon only when logged in).

Task 13 — full suite: `./venv/bin/python -m unittest discover -s tests -t .` → 38/38 OK (needed tests/__init__.py for discovery). Boot smoke test: real `./venv/bin/python app.py` on port 5000 → /login 200, / 302; real DB migrated in place (session_id column + recordings table added, all 10 existing log rows preserved, 0 recordings); recordings/ created lazily at first recording.

Final review round (fresh subagent, independent context) — verdict APPROVE WITH FIXES; findings closed:
- F1 (major, test gap): annotated-frame content now locked by `test_recording_contains_annotated_frame_not_raw`; mutation check performed (write moved before overlays → test fails `125.0 not less than 100`) then reverted — the test truly catches a raw-frame regression.
- F2: heartbeat/stop routes coerce non-dict JSON to {} → 403 (test added, was 500).
- F3: `recorder.start` call wrapped in try/except; stream survives start failure (test added).
- F4: teardown wraps `stop` in try/except; `cap.release()` always runs (test added).
- F5: `logs()` drops completed links whose file is missing → shows "Not Available" (test added).
- F7: de-flaked unit tests by backdating in-memory timestamps instead of sleep races (3 manager tests + heartbeat-extends integration test rewritten).
- F8: FakeCamera instances tracked; camera release asserted in stream tests plus two dedicated failure-path tests.
- F9: workflow doc status line updated.
- F6 (minor) accepted as-is: one-shot start per stream is the approved plan contract (anti-duplicate); consequence — a second concurrent tab that never records stays unrecorded for the rest of the session — documented as a known limitation in the final report.
After fixes: full suite → 43/43 OK; boot smoke re-verified.

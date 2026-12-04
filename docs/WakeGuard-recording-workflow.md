# WakeGuard Recording — Simple Workflow

> Status: **implemented and tested.** This describes how the feature behaves, matching the built code.

## In one picture

```
  LOGIN  ──►  LIVE FEED  ──►  ● RECORDING  ──►  ■ SAVED  ──►  LOGS PAGE  ──►  ⬇ DOWNLOAD
              (first frame)   (every frame      (unique .mp4     ("Recording"     (owner only,
             opens the page    is written to     file in          column)          logged in)
                              the video file)   recordings/)
```

## Step by step

| Step | What happens | Who does it |
|------|--------------|-------------|
| 1. Login | Normal login as today. One `monitor session` id is created. | You |
| 2. Open Live Feed | Camera starts, first frame arrives → **recording starts automatically**. | You |
| 3. While on Live Feed | Every frame you see (with the overlay text/counts) is also written into the video file. The browser also sends a small "still alive" heartbeat every 5 seconds. | Automatic |
| 4. Leave / stop | Recording stops and the file is finalized + saved (see table below). | Automatic |
| 5. Logout | The log row is created as today, **and the video(s) of this session are linked to it**. | You |
| 6. Logs page | New `Recording` column shows the download link / status for each row. | You |
| 7. Download | Click `Download Recording` → your `.mp4` downloads. Only the owner, only while logged in. | You |

## When recording STARTS

- When a **logged-in user opens the Live Feed page** (exactly: the moment the first camera frame arrives).
- Nothing happens from logging in, the Dashboard, or other pages — only Live Feed starts recording.
- If you leave Live Feed and come back before logging out, a **new** recording starts (both will be listed on the Logs page).

## When recording STOPS

| Event | Result |
|-------|--------|
| You leave Live Feed (click Home / Logs / Team...) | Stops immediately, video saved |
| You click **Logout** | Stops and saves first, then the log row is written and linked to the video |
| You close the browser tab / window | `pagehide` beacon tells the server instantly; a watchdog saves it within ~20–25 s even if that message never arrives |
| Camera disconnects / fails | Stops, saves whatever was recorded |
| Server stopped (Ctrl+C) mid-recording | File can't always be repaired → next startup marks it `Failed` (or recovers it if still playable) |

## What the Logs page shows

| Situation | Recording column shows |
|-----------|------------------------|
| Finalized video exists | **Download Recording** link (a numbered link for each one) |
| Video is still being written/finalized | **Processing** |
| Finalization failed | **Failed** |
| No video for that row (e.g., your 8 old rows) | **Not Available** |

## Where everything lives

```
WakeGuard copy/
├── app.py                  ← the file you run
├── recording.py            ← new helper module (imported automatically)
├── recordings/             ← all videos are saved here (rec_<date>_<time>_<id>.mp4)
├── driver_monitoring.db    ← new recordings info added; existing logs untouched
└── templates/logs.html     ← gets the new "Recording" column
```

## Build order (what I will do)

1. Create `recording.py` + tests (start / write / stop / save / recover).
2. Hook it into `app.py` (login session id, live feed loop, logout, watchdog).
3. Add download + heartbeat endpoints, update Logs page.
4. Run the full test suite, then you verify with the real camera.

## Your manual test (after it's built)

1. `./venv/bin/python app.py` → login → open Live Feed → check a new file appears in `recordings/`.
2. Go to Logs → back to Live Feed → two files now recorded.
3. Logout → Logs page → click `Download Recording` → the video plays.
4. Open Live Feed again, then just close the tab → within ~25 s the file is finalized in `recordings/`.
5. Confirm alarms, counters and driving time still work exactly as before.

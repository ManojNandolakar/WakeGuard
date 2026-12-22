from flask import Flask, render_template, request, redirect, url_for, Response, session, send_file, abort, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
import cv2
try:
    import mediapipe as mp
except Exception:
    mp = None
import numpy as np
import time
import math
import subprocess
import platform
import os
import uuid
import json
from datetime import datetime
import sqlite3
try:
    import pywhatkit
except Exception:
    pywhatkit = None
import threading

import recording

try:
    import serial
except Exception:
    serial = None

IS_CLOUD = bool(os.environ.get("RENDER") or os.environ.get("FLASK_ENV") == "production")

arduino = None
if serial is not None and not IS_CLOUD:
    try:
        arduino = serial.Serial('/dev/cu.usbmodem11201', 9600)
        time.sleep(2)
        print("✅ Arduino connected")
    except Exception:
        arduino = None
        print("❌ Arduino not connected")

DATABASE = "driver_monitoring.db"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "secretkey")

# ================= RECORDING =================
recorder = recording.RecordingManager()

WATCHDOG_TICK_SECONDS = 5.0
_watchdog_thread = None
_watchdog_stop = threading.Event()


def start_watchdog(interval=WATCHDOG_TICK_SECONDS):
    """Background safety net: finalizes recordings whose live-feed page went
    silent (tab closed without beacon, network dropped, machine suspended)."""
    global _watchdog_thread
    if _watchdog_thread is not None and _watchdog_thread.is_alive():
        return _watchdog_thread
    _watchdog_stop.clear()

    def loop():
        while not _watchdog_stop.wait(interval):
            try:
                recorder.watchdog_tick()
            except Exception as exc:
                print("Watchdog tick failed:", repr(exc))

    _watchdog_thread = threading.Thread(
        target=loop, name="recording-watchdog", daemon=True)
    _watchdog_thread.start()
    return _watchdog_thread


def stop_watchdog():
    _watchdog_stop.set()


def init_db():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        username TEXT PRIMARY KEY,
        password_hash TEXT NOT NULL,
        created_at TEXT
    )
    """)

    cursor.execute("""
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
    """)

    # --- recording migration (existing rows are preserved untouched) ---
    log_columns = [row[1] for row in cursor.execute("PRAGMA table_info(logs)").fetchall()]
    if "session_id" not in log_columns:
        cursor.execute("ALTER TABLE logs ADD COLUMN session_id TEXT")

    cursor.execute(recording.RECORDINGS_SCHEMA_SQL)

    conn.commit()
    conn.close()

    # resolve recordings left unfinished by a previous server run
    recorder.recover_orphans()

# ================= USER STORAGE =================
users = {}
login_time = None
login_date = None
alarm_process = None
running = False
_session_stats = {}
_session_stats_lock = threading.Lock()


def _verify_user(name, password):
    if name in users and users[name] == password:
        return True
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT password_hash FROM users WHERE username = ?", (name,)
        ).fetchone()
        conn.close()
        if row and check_password_hash(row["password_hash"], password):
            return True
    except sqlite3.Error:
        pass
    return False


def _user_exists(name):
    if name in users:
        return True
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT 1 FROM users WHERE username = ?", (name,)
        ).fetchone()
        conn.close()
        return row is not None
    except sqlite3.Error:
        return False

# ================= MODEL CONFIG =================
EAR_THRESHOLD = 0.23
MAR_THRESHOLD = 0.55
EYE_CLOSED_TIME = 2
YAWN_TIME = 2
HEAD_TILT_THRESHOLD = 10
NO_FACE_TIME = 2
PHONE_TIME = 2
MIN_HAND_BOX = 25


# ================= GLOBAL VARIABLES =================
blink_count = 0
closed_start = None
no_face_start = None
yawn_start = None
phone_start = None
attention_score = 100
alarm_active = False
eye_closed_count = 0
drive_time = 0
stakeholder_number = "+918660675730"  # change this
last_sent_time = 0 
motor_triggered = False
motor_start_time = None


# ================= EVENT COUNTERS =================
blink_count = 0
yawn_count = 0
no_face_count = 0
hand_distraction_count = 0
eye_closed_event = False
yawn_state = False



#=======Status=====
hand_distraction_event = False
blink_count_status = False
face_missing_event = False
hand_state = False
alert_sent = False

#============sms===========
def send_alert_message():

    global last_sent_time

    if pywhatkit is None or IS_CLOUD:
        return

    if time.time() - last_sent_time < 30:
        return

    try:
        message = "⚠ ALERT: Driver is drowsy. Eye closed events exceeded safe limit."

        # IMPORTANT FIXES
        pywhatkit.sendwhatmsg_instantly(
            stakeholder_number,
            message,
            wait_time=20,   # increase time
            tab_close=True,
            close_time=3    # allow sending time
        )

        print("✅ Message sent")

        last_sent_time = time.time()

    except Exception as e:
        print("❌ Message failed:", e)


# ✅ NEW FUNCTION
def send_async():
    threading.Thread(target=send_alert_message).start()


#==========motor ========
# SAFETY NOTE: this relay output is for the WakeGuard bench/demo prototype.
# A two-second eye-closure signal is NOT sufficient evidence to engage a real
# vehicle brake. Never connect this output to a real braking system without
# independent safety engineering and hardware validation.
_arduino_lock = threading.Lock()


def send_arduino_command(command, action):
    """Send one command over the existing Arduino connection.

    Returns True only after the byte was written successfully. If the Arduino
    is missing or disconnects mid-session, the connection is dropped so the
    video loop keeps running without repeated write failures.
    """
    global arduino

    if arduino is None:
        return False

    try:
        with _arduino_lock:
            arduino.write(command)
        return True
    except Exception as exc:
        print("❌ Arduino write failed (%s):" % action, repr(exc))
        try:
            arduino.close()
        except Exception:
            pass
        arduino = None
        return False


def turn_motor_on():
    global motor_triggered, motor_start_time

    if motor_triggered:
        return False

    if not send_arduino_command(b'M', "motor on"):
        print("MOTOR ON NOT SENT (Arduino unavailable)")
        return False

    print("MOTOR ON SENT")
    motor_triggered = True
    motor_start_time = time.time()
    return True


def turn_motor_off():
    global motor_triggered, motor_start_time

    if not motor_triggered:
        return False

    sent = send_arduino_command(b'S', "motor off")
    if sent:
        print("MOTOR OFF SENT")
    else:
        print("MOTOR OFF NOT SENT (Arduino unavailable)")

    # The relay can no longer be considered engaged if the release could not
    # be delivered. Clear the software latch either way so we never report a
    # physical activation we cannot verify.
    motor_triggered = False
    motor_start_time = None
    return sent

# ================= SOUND CONTROL =================
def start_alarm():
    global alarm_process, alarm_active
    if not alarm_active:
        alarm_active = True
        if platform.system() == "Darwin" and not IS_CLOUD:
            try:
                alarm_process = subprocess.Popen(["afplay", "alarm.wav"])
            except Exception:
                alarm_process = None

def stop_alarm():
    global alarm_process, alarm_active
    if alarm_active:
        if alarm_process:
            try:
                alarm_process.terminate()
            except Exception:
                pass
            alarm_process = None
        alarm_active = False


# ================= MEDIAPIPE SETUP (lazy for low-RAM cloud deploys) =================
landmarker = None
hand_landmarker = None


def _ensure_landmarkers():
    global landmarker, hand_landmarker
    if mp is None:
        return False
    if landmarker is not None and hand_landmarker is not None:
        return True

    BaseOptions = mp.tasks.BaseOptions
    VisionRunningMode = mp.tasks.vision.RunningMode

    if landmarker is None:
        face_options = mp.tasks.vision.FaceLandmarkerOptions(
            base_options=BaseOptions(
                model_asset_path=os.path.join(BASE_DIR, "face_landmarker.task")
            ),
            running_mode=VisionRunningMode.VIDEO,
            num_faces=1
        )
        landmarker = mp.tasks.vision.FaceLandmarker.create_from_options(face_options)

    if hand_landmarker is None:
        hand_options = mp.tasks.vision.HandLandmarkerOptions(
            base_options=BaseOptions(
                model_asset_path=os.path.join(BASE_DIR, "hand_landmarker.task")
            ),
            running_mode=VisionRunningMode.VIDEO,
            num_hands=2
        )
        hand_landmarker = mp.tasks.vision.HandLandmarker.create_from_options(hand_options)

    return True

LEFT_EYE = [33,160,158,133,153,144]
RIGHT_EYE = [362,385,387,263,373,380]

# ================= MATH FUNCTIONS =================
def euclidean(p1,p2):
    return np.linalg.norm(np.array(p1)-np.array(p2))

def compute_EAR(landmarks,eye,w,h):
    pts=[(int(landmarks[i].x*w),int(landmarks[i].y*h)) for i in eye]
    A=euclidean(pts[1],pts[5])
    B=euclidean(pts[2],pts[4])
    C=euclidean(pts[0],pts[3])
    return (A+B)/(2*C)

def compute_MAR(landmarks,w,h):
    top=(int(landmarks[13].x*w),int(landmarks[13].y*h))
    bottom=(int(landmarks[14].x*w),int(landmarks[14].y*h))
    left=(int(landmarks[78].x*w),int(landmarks[78].y*h))
    right=(int(landmarks[308].x*w),int(landmarks[308].y*h))
    return euclidean(top,bottom)/euclidean(left,right)

def compute_head_tilt(landmarks,w,h):
    left_eye=(int(landmarks[33].x*w),int(landmarks[33].y*h))
    right_eye=(int(landmarks[263].x*w),int(landmarks[263].y*h))
    dx=right_eye[0]-left_eye[0]
    dy=right_eye[1]-left_eye[1]
    return math.degrees(math.atan2(dy,dx))



# ================= VIDEO STREAM =================
def generate_frames(user=None, monitor_session_id=None):
    """Stream generator used by /video_feed.

    Delegates to the processing loop below and guarantees that the
    recording is finalized and the camera released when the stream ends
    or the client disconnects (GeneratorExit).
    """
    if landmarker is None or hand_landmarker is None:
        if not _ensure_landmarkers():
            return

    cap = cv2.VideoCapture(0)
    state = {"recording_id": None, "start_attempted": False}
    try:
        for chunk in _process_frames(cap, user, monitor_session_id, state):
            yield chunk
    finally:
        try:
            if state["recording_id"] is not None:
                recorder.stop(state["recording_id"], reason="stream-ended")
        except Exception as exc:
            print("Recording finalize on stream end failed:", repr(exc))
        cap.release()


def _process_frames(cap, user, monitor_session_id, state):

    global closed_start, no_face_start, yawn_start, phone_start, attention_score
    global blink_count, eye_closed_count, yawn_count, no_face_count, hand_distraction_count
    global blink_count_status, eye_closed_event, face_missing_event, hand_state
    global eye_closed_state, yawn_state, hand_state, face_missing_state
    global drive_time
    global motor_triggered, motor_start_time

    start_time = time.time()

    while cap.isOpened():

        ret, frame = cap.read()
        if not ret:
            break

        frame = cv2.flip(frame,1)
        h,w,_ = frame.shape

        if not state["start_attempted"] and user and monitor_session_id:
            state["start_attempted"] = True
            try:
                state["recording_id"] = recorder.start(
                    monitor_session_id, user, w, h,
                    cap.get(cv2.CAP_PROP_FPS))
            except Exception as exc:
                print("Recording start failed:", repr(exc))

        rgb = cv2.cvtColor(frame,cv2.COLOR_BGR2RGB)
        timestamp = int(time.time()*1000)

        mp_image = mp.Image(image_format=mp.ImageFormat.SRGB,data=rgb)

        face_result = landmarker.detect_for_video(mp_image,timestamp)
        hand_result = hand_landmarker.detect_for_video(mp_image,timestamp)

        current_time = time.time()
        drive_time = int(current_time - start_time)

        critical=False
        status="ALERT"
        color=(0,255,0)
        phone_detected=False

        if face_result.face_landmarks:

            no_face_start=None
            face_missing_event = False
            landmarks=face_result.face_landmarks[0]
            

            ear=(compute_EAR(landmarks,LEFT_EYE,w,h)+
                 compute_EAR(landmarks,RIGHT_EYE,w,h))/2

            mar=compute_MAR(landmarks,w,h)
            tilt=compute_head_tilt(landmarks,w,h)

#======Left side metrics========
            cv2.putText(frame,f"EAR:{ear:.2f}",(30,170),cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"MAR:{mar:.2f}",(30,200),cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"Tilt:{tilt:.2f}",(30,230),cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"Driving Time:{drive_time}s",(30,260),
            cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
#======Right side metrics=======
            cv2.putText(frame,f"Blink Count:{blink_count}",(w-300,170),
            cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"Eye Closed Count:{eye_closed_count}",(w-300,200),
            cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"Yawn Count:{yawn_count}",(w-300,230),
            cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)
            cv2.putText(frame,f"Hand Distraction Count:{hand_distraction_count}",(w-300,260),
            cv2.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)


            if hand_result.hand_landmarks:

                if phone_start is None:
                    phone_start = current_time

                elif current_time - phone_start > PHONE_TIME:

                    if not hand_state:
                        hand_distraction_count += 1
                        hand_state = True

                    status = "HAND DISTRACTION"
                    color = (255,0,255)
                    attention_score -= 3

            else:
                phone_start = None
                hand_state = False

            # Yawn
            # Yawn detection
            if mar > MAR_THRESHOLD:
                if not yawn_state:
                    yawn_count += 1
                    yawn_state = True

                if yawn_start is None:
                    yawn_start = current_time
                elif current_time - yawn_start > YAWN_TIME:
                    status = "YAWNING"
                    color = (0,165,255)
                    attention_score -= 2
            else:
                yawn_state = False
                yawn_start = None

            # Head tilt
            if abs(tilt)>HEAD_TILT_THRESHOLD:
                status="HEAD TILT"
                color=(255,0,0)
                attention_score-=1

            # Eye closed
            # Eye closed detection
            if ear < EAR_THRESHOLD:

                if not blink_count_status:
                    blink_count += 1
                    blink_count_status = True

                if closed_start is None:
                    closed_start = current_time

                elif current_time - closed_start > EYE_CLOSED_TIME:

                    if not eye_closed_event:
                        eye_closed_count += 1
                        eye_closed_event = True

                        if eye_closed_count > 5:
                            send_alert_message()
                        
                        if eye_closed_count >= 7:
                            turn_motor_on()

                    status = "EYE CLOSED"
                    color = (0,0,255)
                    attention_score -= 4
                    critical = True

            else:
                closed_start = None
                blink_count_status = False
                eye_closed_event = False

        else:
            if no_face_start is None:
                no_face_start = current_time

            elif current_time - no_face_start > NO_FACE_TIME:

                if not face_missing_event:
                    no_face_count += 1
                    face_missing_event = True

                status = "NO DRIVER DETECTED"
                color = (0,0,255)
                attention_score -= 6
                critical = True

        attention_score=max(0,min(100,attention_score))

        if not critical and attention_score < 100:
            attention_score += 0.5

        if critical:
            red_overlay = np.zeros_like(frame)
            red_overlay[:] = (0,0,255)
            frame = cv2.addWeighted(red_overlay,0.7,frame,0.3,0)
            start_alarm()

            # 🔴 LED ON
            send_arduino_command(b'1', "LED on")

        else:
            stop_alarm()

            # ⚫ LED OFF
            send_arduino_command(b'0', "LED off")

        cv2.putText(frame,status,(30,60),cv2.FONT_HERSHEY_SIMPLEX,1,color,3)

        bar_width=int((attention_score/100)*300)

        cv2.rectangle(frame,(30,110),(330,140),(40,40,40),-1)
        cv2.rectangle(frame,(30,110),(30+bar_width,140),(0,255,0),-1)

        cv2.putText(frame,f"Attention:{int(attention_score)}%",
                    (30,100),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (255,255,255),
                    2)

        
        # AUTO TURN OFF MOTOR AFTER 2 SECONDS
        if motor_triggered and motor_start_time:
            if time.time() - motor_start_time > 2:
                turn_motor_off()

        if state["recording_id"] is not None:
            recorder.write_frame(state["recording_id"], frame)

        ret,buffer=cv2.imencode('.jpg',frame)
        frame=buffer.tobytes()

        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n'+frame+b'\r\n')

# ================= ROUTES =================

@app.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/alarm.wav")
def alarm_audio():
    path = os.path.join(BASE_DIR, "alarm.wav")
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype="audio/wav")


@app.route("/models/<filename>")
def model_asset(filename):
    allowed = {"face_landmarker.task", "hand_landmarker.task"}
    if filename not in allowed:
        abort(404)
    path = os.path.join(BASE_DIR, filename)
    if not os.path.isfile(path):
        abort(404)
    response = send_file(path, mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/api/session_stats", methods=["POST"])
def api_session_stats():
    """Persist browser-computed live monitoring metrics for the active session."""
    if "user" not in session:
        return jsonify({"ok": False}), 401
    data = request.get_json(silent=True)
    if data is None:
        try:
            data = json.loads(request.get_data(as_text=True) or "{}")
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False}), 400

    monitor_session_id = session.get("monitor_session_id")
    if not monitor_session_id:
        monitor_session_id = uuid.uuid4().hex
        session["monitor_session_id"] = monitor_session_id

    def _safe_int(val):
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return 0

    stats = {
        "blink_count": _safe_int(data.get("blink_count")),
        "eye_closed_count": _safe_int(data.get("eye_closed_count")),
        "yawn_count": _safe_int(data.get("yawn_count")),
        "no_face_count": _safe_int(data.get("no_face_count")),
        "hand_distraction_count": _safe_int(data.get("hand_distraction_count")),
        "drive_time": _safe_int(data.get("drive_time")),
    }
    with _session_stats_lock:
        _session_stats[monitor_session_id] = stats
    return jsonify({"ok": True}), 200


@app.route("/")
def home():
    return redirect(url_for("login"))

@app.route("/signup", methods=["GET","POST"])
def signup():

    message = ""

    if request.method == "POST":

        name = request.form["name"].strip()
        password = request.form["password"]
        repassword = request.form["repassword"]

        if not name or not password:
            message = "Username and password are required!"

        elif _user_exists(name):
            message = "Username already exists!"

        elif password != repassword:
            message = "Passwords do not match!"

        else:
            conn = get_db()
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (name, generate_password_hash(password), datetime.now().isoformat(timespec="seconds"))
            )
            conn.commit()
            conn.close()
            return redirect(url_for("login"))

    return render_template("signup.html", message=message)

@app.route("/login", methods=["GET","POST"])
def login():

    global login_time, login_date

    message = ""

    if request.method == "POST":

        name = request.form["name"].strip()
        password = request.form["password"]

        if _verify_user(name, password):

            session["user"] = name
            session["monitor_session_id"] = uuid.uuid4().hex

            now = datetime.now()
            login_time = now.strftime("%H:%M:%S")
            login_date = now.strftime("%Y-%m-%d")
            session["login_time"] = login_time
            session["login_date"] = login_date

            return redirect(url_for("dashboard"))

        else:
            message = "Invalid username or password"

    return render_template("login.html", message=message)


@app.route("/dashboard")
def dashboard():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("dashboard.html")

@app.route('/model_code')
def model_code():
    # Read your model code from a file
    with open('model.py', 'r') as f:
        code = f.read()
    return render_template('model_code.html', model_code=code)

@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/home')
def home_back():
    return render_template('dashboard.html')

@app.route('/team')
def team():
    return render_template('team.html')

@app.route("/video")
def video():
    return render_template("video_page.html")

@app.route("/live_feed")
def live_feed():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("live_feed.html", is_cloud=IS_CLOUD)

@app.route("/video_feed")
def video_feed():
    return Response(generate_frames(session.get("user"), session.get("monitor_session_id")),
                    mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route("/recording/heartbeat", methods=["POST"])
def recording_heartbeat():
    """Keeps an active recording alive while the live-feed page is open."""
    if "user" not in session:
        return {"ok": False}, 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    received_session_id = data.get("session_id")
    if not received_session_id or received_session_id != session.get("monitor_session_id"):
        return {"ok": False}, 403
    return {"ok": bool(recorder.touch_heartbeat(received_session_id))}, 200


@app.route("/recording/stop", methods=["POST"])
def recording_stop():
    """Called via navigator.sendBeacon when the page is being closed."""
    if "user" not in session:
        return ("", 401)
    data = request.get_json(silent=True)
    if data is None:  # sendBeacon may deliver the body as text/plain
        try:
            data = json.loads(request.get_data(as_text=True) or "{}")
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    received_session_id = (data or {}).get("session_id")
    if not received_session_id or received_session_id != session.get("monitor_session_id"):
        return ("", 403)
    recorder.stop_active_for_session(received_session_id, reason="pagehide")
    return ("", 204)


@app.route("/download_recording/<int:recording_id>")
def download_recording(recording_id):
    """Serve a finalized recording to its owner only."""
    if "user" not in session:
        return redirect(url_for("login"))

    rec = recorder.get(recording_id)
    if rec is None:
        abort(404)
    if rec["username"] != session["user"]:
        abort(403)
    if rec["status"] != "completed":
        abort(404)

    path = recorder.recording_path(rec)
    if path is None:
        abort(404)

    return send_file(path, as_attachment=True,
                     download_name=recorder.download_name_for(rec))



@app.route("/stop")
def stop():
    global running
    running = False
    return redirect(url_for("dashboard"))

@app.route("/logout")
def logout():

    global blink_count, yawn_count, no_face_count, hand_distraction_count,eye_closed_count,drive_time
    global login_time, login_date

    if "user" in session:

        username = session["user"]
        monitor_session_id = session.get("monitor_session_id")

        # finalize any recording that is still running before logging
        if monitor_session_id:
            recorder.stop_active_for_session(monitor_session_id, reason="logout")

        now = datetime.now()
        logout_time = now.strftime("%H:%M:%S")
        logout_date = now.strftime("%Y-%m-%d")
        effective_login_time = session.get("login_time") or login_time or logout_time
        effective_login_date = session.get("login_date") or login_date or logout_date

        browser_stats = None
        if monitor_session_id:
            with _session_stats_lock:
                browser_stats = _session_stats.pop(monitor_session_id, None)

        final_blink = browser_stats["blink_count"] if browser_stats else blink_count
        final_eye_closed = browser_stats["eye_closed_count"] if browser_stats else eye_closed_count
        final_yawn = browser_stats["yawn_count"] if browser_stats else yawn_count
        final_no_face = browser_stats["no_face_count"] if browser_stats else no_face_count
        final_drive_time = browser_stats["drive_time"] if browser_stats else drive_time

        conn = get_db()
        cursor = conn.cursor()

        cursor.execute("""
        INSERT INTO logs (
            username,
            login_date,
            login_time,
            logout_date,
            logout_time,
            drive_time,
            blink_count,
            eye_closed_count,
            yawn_count,
            no_face_count,
            session_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            username,
            effective_login_date,
            effective_login_time,
            logout_date,
            logout_time,
            final_drive_time,
            final_blink,
            final_eye_closed,
            final_yawn,
            final_no_face,
            monitor_session_id,
        ))

        log_id = cursor.lastrowid

        # link every recording of this monitoring session to its log row
        if monitor_session_id:
            cursor.execute("""
            UPDATE recordings
            SET log_id = ?
            WHERE session_id = ? AND log_id IS NULL
            """, (log_id, monitor_session_id))

        conn.commit()
        conn.close()

        session.pop("monitor_session_id", None)
        session.pop("login_time", None)
        session.pop("login_date", None)
    # reset counters
    blink_count = 0
    eye_closed_count=0
    yawn_count = 0
    no_face_count = 0
    drive_time=0


    return redirect("/")

@app.route("/logs")
def logs():

    if "user" not in session:
        return redirect(url_for("login"))

    username = session["user"]

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT *
        FROM logs
        WHERE username = ?
        ORDER BY logout_date DESC, logout_time DESC
    """, (username,))

    data = cursor.fetchall()

    conn.close()

    recordings_by_session = {}
    recording_cells = {}
    for row in data:
        session_id = row["session_id"]
        if session_id and session_id not in recordings_by_session:
            recordings_by_session[session_id] = recorder.list_for_session(session_id)
        recordings = recordings_by_session.get(session_id) or []
        cell = recording.recording_log_cell(recordings)
        if cell["completed"]:
            rows_by_id = {rec["id"]: rec for rec in recordings}
            cell["completed"] = [
                entry for entry in cell["completed"]
                if recorder.recording_path(rows_by_id[entry["id"]]) is not None
            ]
        recording_cells[row["id"]] = cell

    return render_template("logs.html", data=data, recording_cells=recording_cells)

if __name__ == "__main__":
    init_db()
    start_watchdog()
    app.run(debug=True, use_reloader=False)
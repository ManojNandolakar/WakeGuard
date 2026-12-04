"""Software-only tests for the automatic brake trigger in app.py.

These tests never touch real hardware. They drive the existing frame
processing loop with a fake camera, fake landmarkers, a fake clock, and a
fake Arduino serial object, then assert the M/S command sequence.
"""

import contextlib
import unittest
from unittest import mock

import numpy as np
import serial

import app as app_module


class Clock:
    def __init__(self):
        self.now = 1000.0


class FakeTime:
    def __init__(self, clock):
        self.clock = clock

    def time(self):
        return self.clock.now


class FakeArduino:
    def __init__(self):
        self.writes = []
        self.close_calls = 0
        self.fail_on = set()

    def write(self, data):
        if data in self.fail_on:
            raise serial.SerialException("simulated serial disconnect")
        self.writes.append(data)

    def close(self):
        self.close_calls += 1


class FakeLandmarkerResult:
    def __init__(self):
        self.face_landmarks = [object()]
        self.hand_landmarks = []


class FakeLandmarker:
    def detect_for_video(self, image, timestamp):
        return FakeLandmarkerResult()


class ScriptedCamera:
    """One frame per scripted EAR value; frames then run out."""

    def __init__(self, ears):
        self.ears = list(ears)
        self.frames = [
            np.zeros((240, 320, 3), dtype=np.uint8) for _ in self.ears
        ]
        self.ear = 1.0

    def isOpened(self):
        return True

    def read(self):
        if not self.ears:
            return False, None
        self.ear = self.ears.pop(0)
        return True, self.frames.pop(0)

    def get(self, prop):
        return 20.0

    def release(self):
        pass


class BrakeTriggerTests(unittest.TestCase):
    GLOBALS = (
        "closed_start",
        "eye_closed_event",
        "blink_count_status",
        "eye_closed_count",
        "motor_triggered",
        "motor_start_time",
        "attention_score",
    )

    def setUp(self):
        self.clock = Clock()
        self.fake_arduino = FakeArduino()
        self.camera = None

        self._saved = {name: getattr(app_module, name) for name in self.GLOBALS}
        self.addCleanup(self._restore_globals)
        for name in self.GLOBALS:
            setattr(app_module, name, None if name in (
                "closed_start", "motor_start_time") else
                False if name in (
                    "eye_closed_event", "blink_count_status", "motor_triggered") else
                0 if name == "eye_closed_count" else
                100)

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(app_module, "time", FakeTime(self.clock)))
        stack.enter_context(mock.patch.object(app_module, "arduino", self.fake_arduino))
        stack.enter_context(mock.patch.object(app_module, "landmarker", FakeLandmarker()))
        stack.enter_context(mock.patch.object(app_module, "hand_landmarker", FakeLandmarker()))
        stack.enter_context(mock.patch.object(app_module, "start_alarm", lambda: None))
        stack.enter_context(mock.patch.object(app_module, "stop_alarm", lambda: None))
        stack.enter_context(mock.patch.object(
            app_module, "compute_EAR", lambda *args: self.camera.ear))
        stack.enter_context(mock.patch.object(
            app_module, "compute_MAR", lambda *args: 0.1))
        stack.enter_context(mock.patch.object(
            app_module, "compute_head_tilt", lambda *args: 0.0))

    def _restore_globals(self):
        for name, value in self._saved.items():
            setattr(app_module, name, value)

    def run_script(self, script):
        """Run one frame per (timestamp, eyes_closed) pair."""
        self.camera = ScriptedCamera([
            0.10 if closed else 0.30 for _, closed in script
        ])
        state = {"recording_id": None, "start_attempted": False}
        generator = app_module._process_frames(self.camera, None, None, state)
        for now, _ in script:
            self.clock.now = now
            next(generator)
        with self.assertRaises(StopIteration):
            next(generator)

    def led_writes(self):
        return [value for value in self.fake_arduino.writes
                if value in (b"1", b"0")]

    def test_m_sent_once_after_two_seconds_of_continuous_closure(self):
        self.run_script([
            (1000.00, True),
            (1001.90, True),
            (1002.01, True),   # > EYE_CLOSED_TIME: same frame as LED ON
            (1002.50, True),
            (1003.00, True),
        ])

        self.assertEqual(self.fake_arduino.writes.count(b"M"), 1)
        self.assertEqual(self.led_writes(), [b"0", b"0", b"1", b"1", b"1"])
        self.assertTrue(app_module.motor_triggered)

    def test_eyes_reopening_before_two_seconds_cancels_trigger(self):
        self.run_script([
            (1000.00, True),
            (1001.90, False),  # reopened before the threshold
            (1002.00, True),   # new closure starts a fresh timer
            (1003.90, True),
        ])

        self.assertNotIn(b"M", self.fake_arduino.writes)
        self.assertEqual(self.led_writes(), [b"0", b"0", b"0", b"0"])
        self.assertFalse(app_module.motor_triggered)

    def test_reopening_after_trigger_does_not_add_immediate_release(self):
        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1002.02, False),
        ])

        self.assertEqual(self.fake_arduino.writes.count(b"M"), 1)
        self.assertNotIn(b"S", self.fake_arduino.writes)
        # The pre-existing timed release is still armed; no new release
        # assumption is introduced on eye reopening.
        self.assertTrue(app_module.motor_triggered)
        self.assertEqual(app_module.motor_start_time, 1002.01)

    def test_s_sent_by_existing_two_second_auto_release(self):
        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1004.20, True),  # motor has been on > 2 seconds
        ])

        self.assertEqual(self.fake_arduino.writes.count(b"M"), 1)
        self.assertEqual(self.fake_arduino.writes.count(b"S"), 1)
        self.assertFalse(app_module.motor_triggered)

    def test_m_sent_once_per_closure_event_not_once_per_frame(self):
        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1002.02, False),
            (1010.00, True),
            (1012.01, True),
            (1012.02, False),
            (1014.10, False),  # pre-existing timed release for the second M
        ])

        self.assertEqual(self.fake_arduino.writes.count(b"M"), 2)
        self.assertEqual(self.fake_arduino.writes.count(b"S"), 2)

    def test_missing_arduino_does_not_crash_or_latch_trigger(self):
        app_module.arduino = None

        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1003.00, True),
        ])

        self.assertEqual(self.fake_arduino.writes, [])
        self.assertFalse(app_module.motor_triggered)
        self.assertIsNone(app_module.motor_start_time)

    def test_serial_failure_on_m_does_not_crash_or_latch_trigger(self):
        self.fake_arduino.fail_on.add(b"M")
        app_module.arduino = self.fake_arduino

        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1003.00, True),
            (1004.00, True),
        ])

        self.assertNotIn(b"M", self.fake_arduino.writes)
        self.assertFalse(app_module.motor_triggered)
        self.assertIsNone(app_module.arduino)
        self.assertEqual(self.fake_arduino.close_calls, 1)

    def test_serial_failure_on_s_clears_trigger_without_crashing(self):
        self.fake_arduino.fail_on.add(b"S")
        app_module.arduino = self.fake_arduino

        self.run_script([
            (1000.00, True),
            (1002.01, True),
            (1004.20, True),  # pre-existing timed release attempts S
        ])

        self.assertEqual(self.fake_arduino.writes.count(b"M"), 1)
        self.assertNotIn(b"S", self.fake_arduino.writes)
        self.assertFalse(app_module.motor_triggered)
        self.assertIsNone(app_module.arduino)


if __name__ == "__main__":
    unittest.main()

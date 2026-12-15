"""Run from the repo root with python -m unittest tests.test_latch_event."""

import io
import threading
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from queue import Queue
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from pi.door_io import DoorIO
from pi.knock_capture import act_on_identity, make_decision_handler
from pi.owner_face import FaceMatch
from pi.smart_door_cloud import SmartDoorCloud
from tools.test_pi_cloud import one_knock


class LatchEventTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch("pi.door_io.time.sleep"))
        self.door = DoorIO(relock_seconds=0)
        self.addCleanup(self.door.close)
        self.motor = Mock(STEPS_PER_REV=4096)
        self.door._motor = self.motor
        self.cloud = SmartDoorCloud.__new__(SmartDoorCloud)
        self.cloud.bucket = "fake-bucket"
        self.cloud.upload_retries = 0
        self.cloud.s3 = Mock()
        self.cloud.decision_timeout = 300
        self.cloud.push_cooldown = 0
        self.cloud.on_decision = make_decision_handler(self.cloud, self.door)
        self.cloud._lock = Lock()
        self.cloud._pending = {}
        self.cloud._waiters = {}
        self.cloud._last_push = 0
        self.cloud._decisions = Queue()
        self.cloud._publish = Mock(return_value=True)
        self.photo = Path("dry-run.jpg")
        self.event_id = "test-event"

    def submit_visitor(self, event_id):
        identity = FaceMatch("visitor", 0.65, score=0.32)
        act_on_identity(event_id, self.photo, identity, self.cloud, self.door)

    def receive_decision(self, event_id, decision):
        message = SimpleNamespace(
            topic="lock/cmd", payload=json.dumps({"event_id": event_id, "action": decision}).encode()
        )
        self.cloud._on_message(None, None, message)

    def run_event(self, decision=None):
        if decision is None:
            identity = FaceMatch("owner", 0.65, score=0.71)
            act_on_identity(self.event_id, self.photo, identity, self.cloud, self.door)
        else:
            self.cloud.s3.upload_file.side_effect = OSError("upload failed") if decision == "upload_failed" else None
            self.cloud._publish.return_value = decision != "publish_failed"
            self.submit_visitor(self.event_id)

            if decision in ("allow", "deny", "timeout"):
                self.cloud.s3.put_object.assert_not_called()
                self.assertEqual(self.cloud.pending_count, 1)
                if decision == "timeout":
                    self.cloud._pending[self.event_id]["deadline"] = 0
                    self.cloud._stop = Mock()
                    self.cloud._stop.wait.side_effect = [False, True]
                    self.cloud._watch_timeouts()
                else:
                    self.receive_decision(self.event_id, decision)
                self.cloud.on_decision(*self.cloud._decisions.get_nowait())
            self.assertEqual(self.cloud.pending_count, 0)

        self.cloud.s3.put_object.assert_called_once()
        write = self.cloud.s3.put_object.call_args.kwargs
        self.assertEqual(write["Key"], f"events/{self.event_id}.json")
        record = json.loads(write["Body"])
        self.assertEqual(record["event_id"], self.event_id)
        self.assertEqual(record["threshold"], 0.65)
        photo_key = f"events/{self.event_id}.jpg"
        self.cloud.s3.upload_file.assert_called_once_with(
            str(self.photo), self.cloud.bucket, photo_key, ExtraArgs={"ContentType": "image/jpeg"}
        )
        self.assertEqual(record["photo"], None if decision == "upload_failed" else photo_key)
        return record

    def assert_motion(self, record, opened, relocked, stage=None):
        self.assertIs(record["latch_opened"], opened)
        self.assertIs(record["latch_relocked"], relocked)
        self.assertEqual(record.get("latch_error_stage"), stage)
        self.assertEqual("latch_error" in record, stage is not None)

    def test_owner_logs_both_completed_commands(self):
        record = self.run_event()
        self.assertEqual(record["result"], "owner")
        self.assert_motion(record, True, True)
        self.assertEqual(self.motor.method_calls, [call.step(-2048), call.step(2048), call.release()])

    def test_visitor_allow_logs_both_completed_commands(self):
        record = self.run_event("allow")
        self.assertEqual(record["result"], "allowed")
        self.assert_motion(record, True, True)
        self.assertEqual(self.motor.method_calls, [call.step(-2048), call.step(2048), call.release()])

    def finish_background_logging(self):
        """supersede_waiting() publishes and logs on daemon threads; wait for them."""
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon:
                thread.join(timeout=2)

    def logged(self):
        return {
            json.loads(c.kwargs["Body"])["event_id"]: json.loads(c.kwargs["Body"])
            for c in self.cloud.s3.put_object.call_args_list
        }

    def superseded_notices(self):
        return sorted(
            c.args[0]["event_id"] for c in self.cloud._publish.call_args_list
            if c.args and c.args[0].get("type") == "superseded"
        )

    def pending_visitors_then(self, open_door):
        self.submit_visitor("first")
        self.submit_visitor("second")
        self.assertEqual(self.cloud.pending_count, 2)
        self.cloud.s3.reset_mock()
        self.cloud._publish.reset_mock()
        record = open_door()
        self.finish_background_logging()
        return record

    def test_owner_opening_cancels_waiting_visitors(self):
        record = self.pending_visitors_then(self.run_owner_event)
        self.assert_motion(record, True, True)
        self.assertEqual(self.cloud.pending_count, 0)
        self.assertEqual(self.superseded_notices(), ["first", "second"])
        logged = self.logged()
        self.assertEqual(logged["first"]["result"], "superseded")
        self.assertEqual(logged["second"]["result"], "superseded")

        # Old LINE buttons for a cancelled visit no longer reach the latch.
        self.motor.reset_mock()
        self.receive_decision("second", "allow")
        self.assertTrue(self.cloud._decisions.empty())
        self.assertEqual(self.motor.method_calls, [])

    def test_failed_open_keeps_visitors_waiting(self):
        self.motor.step.side_effect = OSError("open failed")
        record = self.pending_visitors_then(self.run_owner_event)
        self.assert_motion(record, False, False, "open")
        self.assertEqual(self.cloud.pending_count, 2)
        self.assertEqual(self.superseded_notices(), [])
        self.assertNotIn("first", self.logged())
        self.assertNotIn("second", self.logged())

    def test_failed_relock_still_cancels_because_the_door_opened(self):
        self.motor.step.side_effect = [None, OSError("relock failed")]
        record = self.pending_visitors_then(self.run_owner_event)
        self.assert_motion(record, True, False, "relock")
        self.assertEqual(self.cloud.pending_count, 0)
        self.assertEqual(self.superseded_notices(), ["first", "second"])

    def test_allowed_visitor_cancels_the_other_waiting_visitor(self):
        self.submit_visitor("first")
        self.submit_visitor("second")
        self.cloud.s3.reset_mock()
        self.cloud._publish.reset_mock()
        self.receive_decision("first", "allow")
        self.assertEqual(self.cloud.pending_count, 1)  # "second" waits until the bolt is out
        self.cloud.on_decision(*self.cloud._decisions.get_nowait())
        self.finish_background_logging()
        self.assertEqual(self.cloud.pending_count, 0)
        self.assertEqual(self.superseded_notices(), ["second"])
        logged = self.logged()
        self.assertEqual(logged["first"]["result"], "allowed")
        self.assert_motion(logged["first"], True, True)
        self.assertEqual(logged["second"]["result"], "superseded")

    def run_owner_event(self):
        self.finish_background_logging()
        identity = FaceMatch("owner", 0.65, score=0.71)
        act_on_identity(self.event_id, self.photo, identity, self.cloud, self.door)
        self.finish_background_logging()
        return self.logged()[self.event_id]

    def test_cooldown_logs_without_upload_or_motor_action(self):
        self.cloud.push_cooldown = 30
        self.submit_visitor("first")
        self.submit_visitor("second")
        self.assertEqual(self.cloud.pending_count, 1)
        self.cloud.s3.upload_file.assert_called_once()
        self.cloud.s3.put_object.assert_called_once()
        self.assertEqual(self.motor.method_calls, [])
        record = json.loads(self.cloud.s3.put_object.call_args.kwargs["Body"])
        self.assertEqual(record["event_id"], "second")
        self.assertEqual(record["result"], "cooldown")
        self.assertIsNone(record["photo"])
        self.assert_motion(record, False, False)

    def test_visitor_without_allow_does_not_run_motor(self):
        for decision, result in (("deny", "denied"), ("timeout", "timeout"),
                                 ("publish_failed", "publish_failed"), ("upload_failed", "upload_failed")):
            with self.subTest(decision=decision):
                self.cloud.s3.reset_mock()
                record = self.run_event(decision)
                self.assertEqual(record["result"], result)
                self.assert_motion(record, False, False)
        self.assertEqual(self.motor.method_calls, [])

    def test_open_failure_records_neither_command_as_complete(self):
        self.motor.step.side_effect = OSError("open failed")
        self.assert_motion(self.run_event(), False, False, "open")
        self.assertEqual(self.motor.method_calls, [call.step(-2048), call.release()])

    def test_relock_failure_keeps_open_result_and_blocks_next_cycle(self):
        self.motor.step.side_effect = [None, OSError("relock failed")]
        self.assert_motion(self.run_event("allow"), True, False, "relock")
        self.assertEqual(self.motor.method_calls, [call.step(-2048), call.step(2048), call.release()])
        self.motor.reset_mock()
        self.cloud.s3.reset_mock()
        self.event_id = "next-event"
        self.assert_motion(self.run_event("allow"), False, False, "interlock")
        self.assertEqual(self.motor.method_calls, [])

    def test_release_failure_keeps_both_completed_commands(self):
        self.motor.release.side_effect = OSError("release failed")
        self.assert_motion(self.run_event(), True, True, "release")

    def test_release_failure_does_not_hide_relock_failure(self):
        self.motor.step.side_effect = [None, OSError("relock failed")]
        self.motor.release.side_effect = OSError("release failed")
        record = self.run_event()
        self.assert_motion(record, True, False, "relock")
        self.assertIn("release failed", record["latch_error"])

    def test_simulated_owner_does_not_report_motor_completion(self):
        self.door._motor = None
        self.assert_motion(self.run_event(), False, False)

    def test_laptop_approval_does_not_report_motor_completion(self):
        self.cloud.handle_stranger = Mock(return_value="allow")
        one_knock(self.cloud, self.photo)
        record = json.loads(self.cloud.s3.put_object.call_args.kwargs["Body"])
        self.assertEqual(record["source"], "laptop-test")
        self.assertEqual(record["result"], "allowed")
        self.assert_motion(record, False, False)

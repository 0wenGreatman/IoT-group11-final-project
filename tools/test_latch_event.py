"""Run from the repo root with python -m unittest tools.test_latch_event."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

from pi.door_io import DoorIO
from pi.knock_capture import act_on_identity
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
        self.photo = Path("dry-run.jpg")
        self.event_id = "test-event"

    def run_event(self, decision=None):
        if decision is None:
            identity = FaceMatch("owner", 0.65, score=0.71)
        else:
            identity = FaceMatch("visitor", 0.65, score=0.32)

            def handle_stranger(event_id, photo, ts):
                if decision != "upload_failed":
                    self.cloud.upload_photo(event_id, photo)
                return decision

            self.cloud.handle_stranger = Mock(side_effect=handle_stranger)

        act_on_identity(self.event_id, self.photo, identity, self.cloud, self.door)
        self.cloud.s3.put_object.assert_called_once()
        write = self.cloud.s3.put_object.call_args.kwargs
        self.assertEqual(write["Key"], f"events/{self.event_id}.json")
        record = json.loads(write["Body"])
        self.assertEqual(record["event_id"], self.event_id)
        self.assertEqual(record["threshold"], 0.65)
        if decision == "upload_failed":
            self.cloud.s3.upload_file.assert_not_called()
            self.assertIsNone(record["photo"])
        else:
            photo_key = f"events/{self.event_id}.jpg"
            self.cloud.s3.upload_file.assert_called_once_with(
                str(self.photo), self.cloud.bucket, photo_key, ExtraArgs={"ContentType": "image/jpeg"}
            )
            self.assertEqual(record["photo"], photo_key)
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

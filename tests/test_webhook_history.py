"""Knock history in the LINE webhook, with fake S3 / LINE / IoT (no AWS needed).

Run from the repo root: python -m unittest tests.test_webhook_history
"""

import base64
import hashlib
import hmac
import importlib.util
import io
import json
import os
import sys
import unittest
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
OWNER, OTHER_OWNER, STRANGER = "Uowner", "Uother", "Ustranger"
NOW = 1797190000  # a fixed "now" for the tests
DAY = 86400


@patch.dict(os.environ, {
    "LINE_CHANNEL_SECRET": "secret", "LINE_CHANNEL_ACCESS_TOKEN": "token",
    "LINE_OWNER_USER_IDS": f"{OWNER},{OTHER_OWNER}", "IOT_ENDPOINT": "example.iot.invalid",
    "S3_BUCKET": "bucket", "AWS_REGION": "ap-southeast-2",
}, clear=True)
def load_webhook():
    path = ROOT / "cloud" / "lambda" / "smart-door-webhook" / "lambda_function.py"
    spec = importlib.util.spec_from_file_location("webhook_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"):
        spec.loader.exec_module(module)
    return module


class FakeS3:
    def __init__(self):
        self.objects = {}  # key -> (body bytes, last modified unix time)
        self.fail_list = False

    def add_event(self, eid, ts, result, **extra):
        record = {"event_id": eid, "ts": ts, "result": result, "photo": f"events/{eid}.jpg", **extra}
        self.objects[f"events/{eid}.json"] = (json.dumps(record).encode(), ts)
        self.objects[f"events/{eid}.jpg"] = (b"jpg", ts)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        fake = self

        class Paginator:
            def paginate(self, Bucket, Prefix):
                if fake.fail_list:
                    raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")
                keys = sorted(k for k in fake.objects if k.startswith(Prefix))
                for i in range(0, len(keys), 1000):  # S3 pages hold 1000 keys
                    yield {"Contents": [
                        {"Key": k, "LastModified": datetime.fromtimestamp(fake.objects[k][1], timezone.utc)}
                        for k in keys[i:i + 1000]
                    ]}
        return Paginator()

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfNoneMatch=None):
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = (Body, NOW)

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


class WebhookHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wh = load_webhook()

    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.s3 = FakeS3()
        self.wh.s3 = self.s3
        self.wh.s3_links = Mock()
        self.wh.s3_links.generate_presigned_url.side_effect = (
            lambda op, Params, ExpiresIn: f"https://bucket.s3.ap-southeast-2.amazonaws.com/{Params['Key']}?X-Amz-Signature={'a' * 64}"
        )
        self.wh.iot = Mock()
        self.calls = []
        self.wh.line_call = self.fake_line_call
        clock = self.enterContext(patch.object(self.wh, "time", wraps=self.wh.time))
        clock.time.return_value = NOW

    def fake_line_call(self, path, payload=None):
        self.calls.append((path, payload))
        if path.startswith("profile/"):
            return 200, json.dumps({"displayName": {OWNER: "主人甲", OTHER_OWNER: "主人乙"}[path.split("/")[1]]})
        return 200, "{}"

    # ---------- helpers ----------

    def send(self, *events):
        body = json.dumps({"events": list(events)})
        signature = base64.b64encode(hmac.new(b"secret", body.encode(), hashlib.sha256).digest()).decode()
        result = self.wh.lambda_handler({"headers": {"X-Line-Signature": signature}, "body": body}, None)
        self.assertEqual(result["statusCode"], 200)
        return result

    def text(self, text, user=OWNER):
        return {"type": "message", "replyToken": "rt", "source": {"type": "user", "userId": user},
                "message": {"type": "text", "text": text}}

    def postback(self, data, user=OWNER):
        return {"type": "postback", "replyToken": "rt", "source": {"type": "user", "userId": user},
                "postback": {"data": data}}

    def replies(self):
        return [p["messages"] for path, p in self.calls if path == "message/reply"]

    def last_message(self):
        replies = self.replies()
        self.assertTrue(replies, "no reply sent")
        self.assertEqual(len(replies[-1]), 1, "a query must answer with exactly one message")
        return replies[-1][0]

    def shown_ids(self, message):
        return [c["hero"]["url"].split("events/")[1].split(".jpg")[0] for c in message["contents"]["contents"]]

    def quick(self, message):
        return {i["action"]["label"]: i["action"]["data"] for i in message["quickReply"]["items"]}

    def assert_valid_for_line(self, message):
        """The LINE limits this feature could hit."""
        self.assertLessEqual(len(json.dumps(message["contents"], ensure_ascii=False).encode()), 50_000)
        self.assertLessEqual(len(message["contents"]["contents"]), 12)
        self.assertLessEqual(len(message["altText"]), 400)
        self.assertLessEqual(len(message["quickReply"]["items"]), 13)
        for label, data in self.quick(message).items():
            self.assertLessEqual(len(label), 20)
            self.assertLessEqual(len(data), 300)
        for card in message["contents"]["contents"]:
            self.assertLessEqual(len(card["hero"]["url"]), 2000)

    def setUpRealistic(self):
        # 20 knocks, one every 10 minutes, newest = e19; mixed results
        results = ["owner", "allowed", "denied", "timeout", "superseded"]
        for i in range(20):
            self.s3.add_event(f"e{i:02d}", NOW - (20 - i) * 600, results[i % 5], score=0.4)
        self.s3.add_event("old", NOW - 3 * DAY, "denied")

    # ---------- tests ----------

    def test_text_command_returns_one_carousel_newest_first(self):
        self.setUpRealistic()
        self.send(self.text("紀錄"))
        message = self.last_message()
        self.assertEqual(message["type"], "flex")
        self.assertEqual(self.shown_ids(message), [f"e{i:02d}" for i in range(19, 11, -1)])
        self.assertIn("更早的紀錄", self.quick(message))
        self.assert_valid_for_line(message)

    def test_paging_walks_every_record_once(self):
        self.setUpRealistic()
        seen, data = [], "action=history&filter=all"
        for _ in range(10):
            self.send(self.postback(data))
            message = self.last_message()
            seen += self.shown_ids(message)
            data = self.quick(message).get("更早的紀錄")
            if data is None:
                break
        self.assertEqual(seen, [f"e{i:02d}" for i in range(19, -1, -1)] + ["old"])

    def test_filters(self):
        self.setUpRealistic()
        self.send(self.postback("action=history&filter=visitor"))
        records = self.shown_ids(self.last_message())
        self.assertNotIn("e15", records)  # e15 = owner
        self.send(self.postback("action=history&filter=denied"))
        self.assertEqual(self.shown_ids(self.last_message()), ["e18", "e17", "e13", "e12", "e08", "e07", "e03", "e02"])

    def test_today_leaves_out_earlier_days(self):
        self.s3.add_event("yesterday", self.wh.taipei_day_start(NOW) - 60, "owner")
        self.s3.add_event("this-morning", self.wh.taipei_day_start(NOW) + 60, "owner")
        self.send(self.postback("action=history&filter=today"))
        self.assertEqual(self.shown_ids(self.last_message()), ["this-morning"])

    def test_today_uses_knock_time_when_timeout_crosses_midnight(self):
        midnight = self.wh.taipei_day_start(NOW)
        self.s3.add_event("late", midnight - 60, "timeout")
        key = "events/late.json"
        self.s3.objects[key] = (self.s3.objects[key][0], midnight + 240)
        self.s3.add_event("new", midnight, "owner")
        self.send(self.postback("action=history&filter=today"))
        self.assertEqual(self.shown_ids(self.last_message()), ["new"])

    def test_card_says_who_decided_and_time_in_taiwan(self):
        ts = 1797182400  # 2026-12-14 01:20 in Taiwan (17:20 UTC the day before)
        self.s3.add_event("v1", ts, "allowed")
        self.s3.put_object("bucket", "decisions/v1.json", json.dumps({"user_id": OTHER_OWNER, "action": "allow"}).encode())
        self.send(self.text("查詢"))
        body = json.dumps(self.last_message()["contents"], ensure_ascii=False)
        self.assertIn("由 主人乙 決定", body)
        self.assertIn("12/14（一）01:20", body)
        self.assertIn("已允許開門", body)

    def test_no_records(self):
        self.send(self.text("紀錄"))
        message = self.last_message()
        self.assertEqual(message["type"], "text")
        self.assertIn("沒有紀錄", message["text"])

    def test_non_owner_gets_nothing(self):
        self.setUpRealistic()
        self.send(self.text("紀錄", user=STRANGER), self.postback("action=history&filter=all", user=STRANGER))
        self.assertEqual(self.calls, [])

    def test_history_requires_private_chat_even_for_owners(self):
        with patch.object(self.wh, "history_message") as query:
            for source in ("group", "room", None):
                for event in (self.text("紀錄"), self.postback("action=history&filter=today")):
                    if source:
                        event["source"]["type"] = source
                    else:
                        del event["source"]["type"]
                    self.send(event)
            query.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_unrelated_objects_never_get_photo_links(self):
        for key in ("decisions/v1.json", "events/other.jpg", "private.jpg"):
            self.assertIsNone(self.wh.photo_link({"event_id": "v1", "photo": key}))
        self.wh.s3_links.generate_presigned_url.assert_not_called()

    def test_other_text_is_ignored(self):
        self.send(self.text("你好"))
        self.assertEqual(self.calls, [])

    def test_s3_error_gives_a_short_apology(self):
        self.s3.fail_list = True
        self.send(self.text("紀錄"))
        self.assertIn("發生錯誤", self.last_message()["text"])

    def test_allow_button_still_works(self):
        self.send(self.postback(f"action=allow&event_id=k1&exp={NOW + 100}"))
        self.wh.iot.publish.assert_called_once()
        self.assertEqual(json.loads(self.wh.iot.publish.call_args.kwargs["payload"]),
                         {"event_id": "k1", "action": "allow"})
        self.assertEqual(self.last_message()["text"], self.wh.REPLY_TEXT["allow"])
        self.send(self.postback(f"action=deny&event_id=k1&exp={NOW + 100}", user=OTHER_OWNER))
        self.assertEqual(self.wh.iot.publish.call_count, 1)  # first answer still wins
        self.assertIn("主人甲", self.last_message()["text"])

    def test_bad_signature_is_still_rejected(self):
        body = json.dumps({"events": [self.text("紀錄")]})
        result = self.wh.lambda_handler({"headers": {"X-Line-Signature": "bad"}, "body": body}, None)
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.calls, [])

    def test_broken_file_is_skipped(self):
        self.setUpRealistic()
        self.s3.objects["events/e19.json"] = (b"not json", self.s3.objects["events/e19.json"][1])
        self.send(self.text("紀錄"))
        self.assertEqual(self.shown_ids(self.last_message())[0], "e18")

    def test_photo_links_last_five_minutes(self):
        self.setUpRealistic()
        self.send(self.text("紀錄"))
        expiries = {c.kwargs["ExpiresIn"] for c in self.wh.s3_links.generate_presigned_url.call_args_list}
        self.assertEqual(expiries, {300})

    def test_bad_cursor_starts_from_newest(self):
        self.setUpRealistic()
        self.send(self.postback("action=history&filter=all&before=garbage"))
        self.assertEqual(self.shown_ids(self.last_message())[0], "e19")


if __name__ == "__main__":
    unittest.main()

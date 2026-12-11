"""smart-door-push

Triggered by the IoT Rule on topic `lock/event` (the MQTT payload published by the Pi).

  {"event_id": "<id>", "type": "stranger", "s3_key": "events/<id>.jpg", "ts": 1764567890,
   "deadline": 1764568190}
    -> every owner gets two LINE messages in one send:
       1. the visitor photo (presigned S3 URL)
       2. a confirm template with Allow / Deny postback buttons

  {"event_id": "<id>", "type": "timeout", "ts": 1764567890}
    -> every owner gets a text: nobody answered within TIMEOUT_SEC, the door stays locked

  {"event_id": "<id>", "type": "superseded", "ts": 1764567890}
    -> the door already opened for someone else: record decisions/<id>.json as
       "superseded" (only if nobody answered yet), so its LINE buttons stop
       working. No LINE message.

Other types are ignored.

`deadline` is the Pi's own cut-off. The buttons expire DEADLINE_MARGIN seconds
before it, so an answer that LINE accepts always reaches the Pi in time and the
phone never says "open" for a knock the Pi has already timed out.

Environment variables:
  LINE_CHANNEL_ACCESS_TOKEN
  LINE_OWNER_USER_IDS   comma-separated LINE user IDs (LINE_OWNER_USER_ID also accepted)
  S3_BUCKET
  URL_EXPIRES   (optional, seconds, default 600)
  TIMEOUT_SEC   (optional, fallback when an event has no deadline, default 300)
  DEADLINE_MARGIN (optional, seconds the buttons close before the Pi's deadline, default 5)
"""

import json
import os
import time
import urllib.error
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
BUCKET = os.environ["S3_BUCKET"]
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNERS = [
    uid.strip()
    for uid in (os.environ.get("LINE_OWNER_USER_IDS") or os.environ["LINE_OWNER_USER_ID"]).split(",")
    if uid.strip()
]
URL_EXPIRES = int(os.environ.get("URL_EXPIRES", "600"))
TIMEOUT_SEC = int(os.environ.get("TIMEOUT_SEC", "300"))
DEADLINE_MARGIN = int(os.environ.get("DEADLINE_MARGIN", "5"))

# Regional endpoint + SigV4 so the URL points straight at the Sydney bucket
# (no redirect from the global endpoint, which LINE's fetcher may not follow).
s3 = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://s3.{REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)


def taipei_time(ts: int) -> str:
    # Lambda runs in UTC; show Taiwan time (UTC+8) to the owners.
    return time.strftime("%m/%d %H:%M", time.gmtime(ts + 8 * 3600))


def presign(key: str) -> str:
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": BUCKET, "Key": key},
        ExpiresIn=URL_EXPIRES,
    )


def visitor_messages(image_url: str, event_id: str, ts: int, deadline: int) -> list:
    exp = deadline - DEADLINE_MARGIN
    return [
        {
            "type": "image",
            "originalContentUrl": image_url,
            "previewImageUrl": image_url,
        },
        {
            "type": "template",
            "altText": "叩叩！有人在敲門",
            "template": {
                "type": "confirm",
                "text": f"叩叩！有人在敲門\n{taipei_time(ts)}，要開門嗎？",
                "actions": [
                    {
                        "type": "postback",
                        "label": "允許",
                        "data": f"action=allow&event_id={event_id}&exp={exp}",
                        "displayText": "允許",
                    },
                    {
                        "type": "postback",
                        "label": "拒絕",
                        "data": f"action=deny&event_id={event_id}&exp={exp}",
                        "displayText": "拒絕",
                    },
                ],
            },
        },
    ]


def timeout_messages(ts: int, deadline: int | None) -> list:
    seconds = (deadline - ts) if deadline else TIMEOUT_SEC
    minutes = max(1, round(seconds / 60))
    return [{
        "type": "text",
        "text": f"{taipei_time(ts)} 的敲門已超過 {minutes} 分鐘沒有人回應，門維持上鎖。",
    }]


def close_buttons(event_id: str) -> bool:
    """Mark the request as superseded unless someone already answered it."""
    record = {"event_id": event_id, "action": "superseded", "user_id": "", "ts": int(time.time())}
    try:
        s3.put_object(
            Bucket=BUCKET, Key=f"decisions/{event_id}.json", IfNoneMatch="*",
            Body=json.dumps(record).encode("utf-8"), ContentType="application/json",
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("PreconditionFailed", "ConditionalRequestConflict"):
            return False  # someone answered first; keep their decision
        raise


def line_send(messages: list) -> tuple:
    """push to one owner, multicast to several (each recipient counts toward the quota)."""
    if len(OWNERS) == 1:
        url, body = "https://api.line.me/v2/bot/message/push", {"to": OWNERS[0], "messages": messages}
    else:
        url, body = "https://api.line.me/v2/bot/message/multicast", {"to": OWNERS, "messages": messages}
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TOKEN}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def lambda_handler(event, context):
    print("event:", json.dumps(event, ensure_ascii=False))
    event_id = event.get("event_id")
    kind = event.get("type")
    ts = int(event.get("ts") or time.time())
    deadline = int(event["deadline"]) if event.get("deadline") else None
    if not event_id:
        print("missing event_id, skip")
        return {"ok": False, "reason": "missing event_id"}

    if kind == "stranger":
        s3_key = event.get("s3_key")
        if not s3_key:
            print("missing s3_key, skip")
            return {"ok": False, "reason": "missing s3_key"}
        url = presign(s3_key)
        print(f"presigned URL length: {len(url)}")
        messages = visitor_messages(url, event_id, ts, deadline or int(time.time()) + TIMEOUT_SEC)
    elif kind == "timeout":
        messages = timeout_messages(ts, deadline)
    elif kind == "superseded":
        closed = close_buttons(event_id)
        print(f"superseded {event_id}: buttons {'closed' if closed else 'already answered'}")
        return {"ok": True, "event_id": event_id, "closed": closed}
    else:
        print(f"type {kind!r} not handled, skip")
        return {"ok": True, "skipped": True}

    status, text = line_send(messages)
    print(f"LINE send to {len(OWNERS)} owner(s):", status, text)
    return {"ok": status == 200, "status": status, "event_id": event_id}

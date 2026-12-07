"""smart-door-push

Triggered by the IoT Rule on topic `lock/event`.
Expected event (the MQTT payload published by the Pi):
  {"event_id": "<uuid>", "type": "stranger", "s3_key": "events/<id>.jpg", "ts": 1764567890}

Sends the owner two LINE messages in one push:
  1. the visitor photo (presigned S3 URL)
  2. a confirm template with Allow / Deny postback buttons

Environment variables:
  LINE_CHANNEL_ACCESS_TOKEN
  LINE_OWNER_USER_ID
  S3_BUCKET
  URL_EXPIRES   (optional, seconds, default 600)
  TIMEOUT_SEC   (optional, seconds the owner has to answer, default 300)
"""

import json
import os
import time
import urllib.error
import urllib.request

import boto3
from botocore.config import Config

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
BUCKET = os.environ["S3_BUCKET"]
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNER = os.environ["LINE_OWNER_USER_ID"]
URL_EXPIRES = int(os.environ.get("URL_EXPIRES", "600"))
TIMEOUT_SEC = int(os.environ.get("TIMEOUT_SEC", "300"))

# Regional endpoint + SigV4 so the URL points straight at the Sydney bucket
# (no redirect from the global endpoint, which LINE's fetcher may not follow).
s3 = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://s3.{REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)


def presign(key: str) -> str:
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": BUCKET, "Key": key},
        ExpiresIn=URL_EXPIRES,
    )


def build_messages(image_url: str, event_id: str, ts: int) -> list:
    exp = int(time.time()) + TIMEOUT_SEC
    # Lambda runs in UTC; show Taiwan time (UTC+8) to the owner.
    when = time.strftime("%m/%d %H:%M", time.gmtime(ts + 8 * 3600))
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
                "text": f"叩叩！有人在敲門\n{when}，非主人，要開門嗎？",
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


def line_push(messages: list) -> tuple:
    body = json.dumps({"to": OWNER, "messages": messages}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push",
        data=body,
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
    s3_key = event.get("s3_key")
    if not event_id or not s3_key:
        print("missing event_id or s3_key, skip")
        return {"ok": False, "reason": "missing event_id or s3_key"}

    if event.get("type") != "stranger":
        print("not a stranger event, skip")
        return {"ok": True, "skipped": True}

    url = presign(s3_key)
    print(f"presigned URL length: {len(url)}")
    print("presigned URL:", url)

    ts = int(event.get("ts") or time.time())
    status, text = line_push(build_messages(url, event_id, ts))
    print("LINE push:", status, text)
    return {"ok": status == 200, "status": status, "event_id": event_id}

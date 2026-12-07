"""smart-door-webhook

LINE webhook endpoint, behind API Gateway (HTTP API, route POST /webhook).

Flow:
  1. Verify the X-Line-Signature header with the channel secret.
  2. For each postback event from the owner:
       data = "action=allow|deny&event_id=<uuid>&exp=<unix time>"
     - expired      -> reply "此請求已過期", publish nothing
     - allow / deny -> publish {"event_id", "action"} to MQTT topic lock/cmd,
                       then reply to the owner
  3. Always return 200 for a valid signature (LINE's "Verify" button sends
     an empty events list and expects 200).

The Pi is the final judge: it only acts on an event_id that is still
pending and not yet used.

Environment variables:
  LINE_CHANNEL_SECRET
  LINE_CHANNEL_ACCESS_TOKEN
  LINE_OWNER_USER_ID
  IOT_ENDPOINT   e.g. a3npkb3yuszry2-ats.iot.ap-southeast-2.amazonaws.com
  CMD_TOPIC      (optional, default lock/cmd)
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

SECRET = os.environ["LINE_CHANNEL_SECRET"].encode("utf-8")
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNER = os.environ["LINE_OWNER_USER_ID"]
CMD_TOPIC = os.environ.get("CMD_TOPIC", "lock/cmd")

iot = boto3.client(
    "iot-data",
    endpoint_url=f"https://{os.environ['IOT_ENDPOINT']}",
)

REPLY_TEXT = {
    "allow": "已通知門鎖開門 🔓",
    "deny": "已讀不開 ✓",
    "expired": "此請求已過期（超過 5 分鐘），門維持上鎖。",
}


def response(status: int, body: str = "OK") -> dict:
    return {"statusCode": status, "body": body}


def raw_body(event: dict) -> bytes:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def signature_ok(body: bytes, signature: str) -> bool:
    digest = hmac.new(SECRET, body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature or "")


def reply(reply_token: str, text: str) -> None:
    payload = json.dumps(
        {"replyToken": reply_token, "messages": [{"type": "text", "text": text}]}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/reply",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TOKEN}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            print("LINE reply:", resp.status)
    except urllib.error.HTTPError as e:
        print("LINE reply failed:", e.code, e.read().decode())


def publish_cmd(event_id: str, action: str) -> None:
    payload = json.dumps({"event_id": event_id, "action": action})
    iot.publish(topic=CMD_TOPIC, qos=1, payload=payload)
    print(f"published {CMD_TOPIC}: {payload}")


def handle_postback(ev: dict) -> None:
    user_id = ev.get("source", {}).get("userId")
    if user_id != OWNER:
        print("postback from non-owner, ignored:", user_id)
        return

    data = urllib.parse.parse_qs(ev.get("postback", {}).get("data", ""))
    action = data.get("action", [""])[0]
    event_id = data.get("event_id", [""])[0]
    exp = int(data.get("exp", ["0"])[0] or 0)
    reply_token = ev.get("replyToken")
    print(f"postback: action={action} event_id={event_id} exp={exp}")

    if action not in ("allow", "deny") or not event_id:
        print("unknown postback data, ignored")
        return

    if time.time() > exp:
        reply(reply_token, REPLY_TEXT["expired"])
        return

    publish_cmd(event_id, action)
    reply(reply_token, REPLY_TEXT[action])


def lambda_handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = raw_body(event)

    if not signature_ok(body, headers.get("x-line-signature")):
        print("invalid signature")
        return response(403, "invalid signature")

    payload = json.loads(body or b"{}")
    events = payload.get("events", [])
    print(f"received {len(events)} event(s)")

    for ev in events:
        if ev.get("type") == "postback":
            handle_postback(ev)
        else:
            print("ignored event type:", ev.get("type"))

    return response(200)

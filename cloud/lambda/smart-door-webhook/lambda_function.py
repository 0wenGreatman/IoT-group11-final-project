"""smart-door-webhook

LINE webhook endpoint, behind API Gateway (HTTP API, route POST /webhook).

Flow:
  1. Verify the X-Line-Signature header with the channel secret.
  2. For each postback event from one of the owners:
       data = "action=allow|deny&event_id=<id>&exp=<unix time>"
     - already decided  -> reply who decided it, nothing else (also after expiry)
     - expired          -> reply "此請求已過期", nothing else
     - first answer     -> claim the event in S3 (decisions/<id>.json, written only
                           if it does not exist yet), publish {"event_id", "action"}
                           to MQTT topic lock/cmd, reply to the presser and tell
                           the other owners who decided
     The claim is the first thing done after the checks (no LINE call before
     it), so the answer that reaches the server first is the one that counts.
     If publishing to lock/cmd fails, the claim is removed again and the presser
     is asked to tap once more, so a failed send never blocks the others.
  3. Always return 200 for a valid signature (LINE's "Verify" button sends
     an empty events list and expects 200).

The S3 claim makes the first answer win even when two owners tap at the same
moment. The Pi is still the final judge: it only acts on an event_id that is
still pending and not yet used.

Environment variables:
  LINE_CHANNEL_SECRET
  LINE_CHANNEL_ACCESS_TOKEN
  LINE_OWNER_USER_IDS   comma-separated LINE user IDs (LINE_OWNER_USER_ID also accepted)
  IOT_ENDPOINT          e.g. a3npkb3yuszry2-ats.iot.ap-southeast-2.amazonaws.com
  S3_BUCKET             e.g. iot-smart-door
  CMD_TOPIC             (optional, default lock/cmd)
  NOTIFY_OTHERS         (optional, "0" to stop telling the other owners, default "1")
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
from botocore.exceptions import ClientError

SECRET = os.environ["LINE_CHANNEL_SECRET"].encode("utf-8")
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNERS = {
    uid.strip()
    for uid in (os.environ.get("LINE_OWNER_USER_IDS") or os.environ["LINE_OWNER_USER_ID"]).split(",")
    if uid.strip()
}
BUCKET = os.environ["S3_BUCKET"]
CMD_TOPIC = os.environ.get("CMD_TOPIC", "lock/cmd")
NOTIFY_OTHERS = os.environ.get("NOTIFY_OTHERS", "1") != "0"

iot = boto3.client(
    "iot-data",
    endpoint_url=f"https://{os.environ['IOT_ENDPOINT']}",
)
s3 = boto3.client("s3")

REPLY_TEXT = {
    "allow": "開門 ",
    "deny": "拒絕開門 ",
    "expired": "此請求已過期（超過 5 分鐘）。",
    "send_failed": "指令沒有送到門鎖，請再按一次。",
    "superseded": "這次敲門已結束：門已經為其他人打開過了。",
}
ACTION_WORD = {"allow": "允許開門", "deny": "拒絕開門"}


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


def line_call(path: str, payload: dict | None = None) -> tuple:
    req = urllib.request.Request(
        f"https://api.line.me/v2/bot/{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def reply(reply_token: str, text: str) -> None:
    status, body = line_call(
        "message/reply", {"replyToken": reply_token, "messages": [{"type": "text", "text": text}]}
    )
    print("LINE reply:", status, "" if status == 200 else body)


def display_name(user_id: str) -> str:
    status, body = line_call(f"profile/{user_id}")
    if status == 200:
        return json.loads(body).get("displayName") or "其他成員"
    return "其他成員"


def notify_others(presser: str, text: str) -> None:
    others = sorted(OWNERS - {presser})
    if not NOTIFY_OTHERS or not others:
        return
    status, body = line_call(
        "message/multicast", {"to": others, "messages": [{"type": "text", "text": text}]}
    )
    print(f"LINE notify {len(others)} other owner(s):", status, "" if status == 200 else body)


def decision_key(event_id: str) -> str:
    return f"decisions/{event_id}.json"


def get_decision(event_id: str) -> dict | None:
    """The recorded decision for this event, or None if nobody has answered."""
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=decision_key(event_id))["Body"].read())
    except ClientError as exc:
        # Without s3:ListBucket, S3 answers a missing file with AccessDenied, not NoSuchKey.
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "AccessDenied", "403"):
            return None
        raise


def release(event_id: str) -> None:
    """Remove our claim after a failed send, so the next tap can try again."""
    try:
        s3.delete_object(Bucket=BUCKET, Key=decision_key(event_id))
        print(f"claim for {event_id} released")
    except ClientError as exc:
        print(f"could not release claim for {event_id}: {exc}")


def claim(event_id: str, action: str, user_id: str) -> dict | None:
    """Write decisions/<id>.json only if nobody has. None = we won; else the earlier decision."""
    key = decision_key(event_id)
    record = {"event_id": event_id, "action": action, "user_id": user_id, "ts": int(time.time())}
    try:
        s3.put_object(
            Bucket=BUCKET, Key=key, IfNoneMatch="*",
            Body=json.dumps(record, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
        )
        return None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code not in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise
    try:
        return get_decision(event_id) or {"user_id": "", "action": ""}
    except ClientError:  # a write still in progress: treat as already decided
        return {"user_id": "", "action": ""}


def publish_cmd(event_id: str, action: str) -> None:
    payload = json.dumps({"event_id": event_id, "action": action})
    iot.publish(topic=CMD_TOPIC, qos=1, payload=payload)
    print(f"published {CMD_TOPIC}: {payload}")


def reply_already_decided(reply_token: str, earlier: dict) -> None:
    if earlier.get("action") == "superseded":  # the Pi opened the door for someone else
        reply(reply_token, REPLY_TEXT["superseded"])
        return
    word = ACTION_WORD.get(earlier.get("action"), "處理")
    who = display_name(earlier["user_id"]) if earlier.get("user_id") else "其他成員"
    print(f"already decided by {earlier.get('user_id')}: {earlier.get('action')}")
    reply(reply_token, f"這次敲門已由 {who} {word}。")


def handle_postback(ev: dict) -> None:
    user_id = ev.get("source", {}).get("userId")
    if user_id not in OWNERS:
        print("postback from non-owner, ignored:", user_id)
        return

    data = urllib.parse.parse_qs(ev.get("postback", {}).get("data", ""))
    action = data.get("action", [""])[0]
    event_id = data.get("event_id", [""])[0]
    exp = int(data.get("exp", ["0"])[0] or 0)
    reply_token = ev.get("replyToken")
    print(f"postback: action={action} event_id={event_id} exp={exp} user={user_id}")

    if action not in ("allow", "deny") or not event_id:
        print("unknown postback data, ignored")
        return

    if time.time() > exp:
        earlier = get_decision(event_id)
        if earlier is not None:  # someone answered in time: say who, not just "expired"
            reply_already_decided(reply_token, earlier)
        else:
            reply(reply_token, REPLY_TEXT["expired"])
        return

    earlier = claim(event_id, action, user_id)  # first, before any LINE call
    if earlier is not None:
        reply_already_decided(reply_token, earlier)
        return

    try:
        publish_cmd(event_id, action)
    except Exception as exc:  # the claim must not block the others
        print(f"publish to {CMD_TOPIC} failed: {exc}")
        release(event_id)
        reply(reply_token, REPLY_TEXT["send_failed"])
        return
    reply(reply_token, REPLY_TEXT[action])
    notify_others(user_id, f"{display_name(user_id)} 已{ACTION_WORD[action]}。")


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

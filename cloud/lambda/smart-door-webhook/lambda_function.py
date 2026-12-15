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
  3. Knock history, for owners in private chats only: the rich menu and quick reply
     buttons send a postback "action=history&filter=<all|today|visitor|denied>
     [&before=<cursor>]"; typing 紀錄 / 查詢 does the same as "all". The answer is
     ONE Flex carousel (newest first, PAGE_SIZE cards: photo, time, result, who
     decided) with quick reply buttons for the filters and "更早的紀錄", so a query
     never floods the chat. Photos are presigned for URL_EXPIRES seconds.
  4. Always return 200 for a valid signature (LINE's "Verify" button sends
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
  AWS_REGION            (set by Lambda; used for the photo links in the history cards)
  URL_EXPIRES           (optional, seconds a history photo link stays valid, default 300)

Permissions: s3:GetObject on the bucket, s3:PutObject/DeleteObject on decisions/*,
s3:ListBucket on the bucket (history), iot:Publish on lock/cmd.
Set the function timeout to 10 s: a history query reads several small files.
"""

import base64
import concurrent.futures
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.config import Config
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
REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
URL_EXPIRES = int(os.environ.get("URL_EXPIRES", "300"))  # short: a forwarded link dies fast
# Same as smart-door-push: regional endpoint + SigV4, so LINE can fetch the photo.
s3_links = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://s3.{REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)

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
    print(f"already decided: {earlier.get('action')}")
    reply(reply_token, f"這次敲門已由 {who} {word}。")


def handle_postback(ev: dict) -> None:
    user_id = ev.get("source", {}).get("userId")
    if user_id not in OWNERS:
        print("postback from non-owner, ignored")
        return

    data = urllib.parse.parse_qs(ev.get("postback", {}).get("data", ""))
    action = data.get("action", [""])[0]
    if action == "history":  # rich menu / quick reply buttons
        handle_history(ev, data.get("filter", ["all"])[0], data.get("before", [""])[0])
        return
    event_id = data.get("event_id", [""])[0]
    exp = int(data.get("exp", ["0"])[0] or 0)
    reply_token = ev.get("replyToken")
    print(f"postback: action={action} event_id={event_id} exp={exp}")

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

# ---------- knock history ----------

HISTORY_WORDS = {"紀錄", "記錄", "查詢", "敲門紀錄", "歷史紀錄", "history"}
PAGE_SIZE = 8      # cards per answer (a carousel holds at most 12)
MAX_SCAN = 60      # records read per query at most, so a strict filter stays fast
EVENTS_PREFIX = "events/"
TAIPEI_OFFSET = 8 * 3600

FILTERS = {  # name -> (quick reply label, heading, test on a record)
    "all": ("最近紀錄", "最近的敲門", lambda r: True),
    "today": ("今天", "今天的敲門", lambda r: True),  # the time window does the work
    "visitor": ("只看訪客", "訪客的敲門", lambda r: r.get("result") != "owner"),
    "denied": ("拒絕／沒回應", "被拒絕或沒回應", lambda r: r.get("result") in ("denied", "timeout")),
}

GREEN, RED, GREY, ORANGE = "#1E8E3E", "#D93025", "#80868B", "#E37400"
RESULT_LABEL = {  # result in events/<id>.json -> (text on the card, colour)
    "owner": ("主人刷臉進門", GREEN),
    "allowed": ("已允許開門", GREEN),
    "denied": ("已拒絕開門", RED),
    "timeout": ("沒有人回應，維持上鎖", GREY),
    "superseded": ("門已為其他人打開，取消", GREY),
    "cooldown": ("短時間內重複敲門", GREY),
    "upload_failed": ("照片上傳失敗，沒有通知", ORANGE),
    "publish_failed": ("通知送不出去", ORANGE),
}
WEEKDAY = "一二三四五六日"


def taipei_day_start(now: float) -> int:
    """Unix time of 00:00 today in Taiwan."""
    local = int(now) + TAIPEI_OFFSET
    return local - local % 86400 - TAIPEI_OFFSET


def card_time(ts: int) -> str:
    t = time.gmtime(int(ts) + TAIPEI_OFFSET)
    return f"{t.tm_mon}/{t.tm_mday}（{WEEKDAY[t.tm_wday]}）{t.tm_hour:02d}:{t.tm_min:02d}"


def parse_cursor(text: str) -> tuple | None:
    """'<unix time>_<key>' -> (unix time, key); the next page starts strictly before it."""
    stamp, sep, key = (text or "").partition("_")
    if not sep or not stamp.isdigit():
        return None
    return int(stamp), key


def list_event_files(since: int | None = None) -> list:
    """[(last modified unix time, key)] of every events/*.json, newest first."""
    found = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=EVENTS_PREFIX):
        for obj in page.get("Contents", []):
            stamp = int(obj["LastModified"].timestamp())
            if obj["Key"].endswith(".json") and (since is None or stamp >= since):
                found.append((stamp, obj["Key"]))
    found.sort(reverse=True)
    return found


def read_json(key: str) -> dict | None:
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    except Exception as exc:  # one unreadable file must not break the whole answer
        print(f"skip {key}: {exc}")
        return None


def read_many(keys: list) -> list:
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(read_json, keys))


def find_records(name: str, before: tuple | None, now: float) -> tuple:
    """Up to PAGE_SIZE matching records, newest first, and the cursor for the next page (or None)."""
    keep = FILTERS[name][2]
    since = taipei_day_start(now) if name == "today" else None
    files = list_event_files(since)
    if before is not None:
        files = [f for f in files if f < before]
    picked, scanned = [], 0
    for start in range(0, min(len(files), MAX_SCAN), 16):
        chunk = files[start:min(start + 16, MAX_SCAN)]
        for (stamp, key), record in zip(chunk, read_many([k for _, k in chunk])):
            scanned += 1
            if not isinstance(record, dict) or not isinstance(record.get("ts"), (int, float)):
                continue
            # A knock before midnight can be logged after midnight when approval times out.
            if since is not None and not since <= record["ts"] < since + 86400:
                continue
            if keep(record):
                picked.append(((stamp, key), record))
                if len(picked) == PAGE_SIZE:
                    break
        if len(picked) == PAGE_SIZE:
            break
    if not picked:
        more = scanned < len(files)  # a strict filter ran out of reads, not out of records
        return [], (files[scanned - 1] if more and scanned else None)
    last = picked[-1][0]
    has_more = any(f < last for f in files)
    return [r for _, r in picked], (last if has_more else None)


def decided_by(records: list) -> dict:
    """event_id -> LINE display name of whoever pressed allow / deny."""
    ids = [r["event_id"] for r in records if r.get("result") in ("allowed", "denied") and r.get("event_id")]
    decisions = read_many([decision_key(eid) for eid in ids])
    users = {d["user_id"] for d in decisions if d and d.get("user_id")}
    names = {uid: display_name(uid) for uid in users}
    return {eid: names.get((d or {}).get("user_id")) for eid, d in zip(ids, decisions) if d}


def photo_link(record: dict) -> str | None:
    key = record.get("photo")
    event_id = record.get("event_id")
    if not isinstance(event_id, str) or not event_id or "/" in event_id or key != f"{EVENTS_PREFIX}{event_id}.jpg":
        return None
    return s3_links.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=URL_EXPIRES
    )


def history_card(record: dict, who: str | None) -> dict:
    label, colour = RESULT_LABEL.get(record.get("result"), (record.get("result") or "未知", GREY))
    notes = []
    if who:
        notes.append(f"由 {who} 決定")
    score = record.get("score")
    if isinstance(score, (int, float)):
        notes.append(f"相似度 {score:.2f}")
    if record.get("latch_error"):
        notes.append("門閂異常，請檢查")
    body = [
        {"type": "text", "text": card_time(record.get("ts", 0)), "weight": "bold", "size": "md"},
        {"type": "text", "text": label, "color": colour, "weight": "bold", "size": "sm", "margin": "sm", "wrap": True},
    ]
    if notes:
        body.append({"type": "text", "text": "・".join(notes), "size": "xs", "color": GREY, "margin": "sm", "wrap": True})
    card = {"type": "bubble", "size": "kilo",
            "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body}}
    link = photo_link(record)
    if link:
        card["hero"] = {"type": "image", "url": link, "size": "full", "aspectRatio": "4:3",
                        "aspectMode": "cover", "action": {"type": "uri", "uri": link}}
    return card


def history_quick_reply(name: str, cursor: tuple | None) -> dict:
    items = []
    if cursor is not None:
        data = f"action=history&filter={name}&before={cursor[0]}_{cursor[1]}"
        items.append({"type": "action", "action": {"type": "postback", "label": "更早的紀錄", "data": data}})
    for other, (label, _, _) in FILTERS.items():
        if other != name or cursor is None:
            items.append({"type": "action", "action": {
                "type": "postback", "label": label, "data": f"action=history&filter={other}"}})
    return {"items": items[:13]}


def history_message(name: str, before: tuple | None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    records, cursor = find_records(name, before, now)
    heading = FILTERS[name][1]
    if not records:
        text = f"{heading}：沒有紀錄。" if before is None else f"{heading}：沒有更早的紀錄了。"
        if cursor is not None:
            text = f"{heading}：最近 {MAX_SCAN} 筆裡沒有符合的，可以按「更早的紀錄」繼續找。"
        return {"type": "text", "text": text, "quickReply": history_quick_reply(name, cursor)}
    who = decided_by(records)
    cards = [history_card(r, who.get(r.get("event_id"))) for r in records]
    return {
        "type": "flex",
        "altText": f"{heading}（{len(cards)} 筆）",
        "contents": {"type": "carousel", "contents": cards},
        "quickReply": history_quick_reply(name, cursor),
    }


def handle_history(ev: dict, name: str = "all", before_text: str = "") -> None:
    source = ev.get("source") or {}
    # LINE replies go to the originating chat, including everyone in a group.
    if source.get("type") != "user" or source.get("userId") not in OWNERS:
        print("ignored history request outside an owner private chat")
        return
    if name not in FILTERS:
        name = "all"
    print(f"history: filter={name} paged={bool(before_text)}")
    try:
        message = history_message(name, parse_cursor(before_text))
    except Exception as exc:  # never let a query break the webhook
        print(f"history query failed: {type(exc).__name__}")
        reply(ev.get("replyToken"), "查詢紀錄時發生錯誤，請稍後再試。")
        return
    status, _ = line_call("message/reply", {"replyToken": ev.get("replyToken"), "messages": [message]})
    print("LINE history reply:", status)


def handle_message(ev: dict) -> None:
    msg = ev.get("message", {})
    if msg.get("type") == "text" and msg.get("text", "").strip() in HISTORY_WORDS:
        handle_history(ev)
    else:
        print("ignored message")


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
        elif ev.get("type") == "message":
            handle_message(ev)
        else:
            print("ignored event type:", ev.get("type"))

    return response(200)

"""Push a visitor notification to the room owner via LINE.

Sends two messages in one push:
  1. an image message (full photo, tap to enlarge)
  2. a confirm template with Allow / Deny postback buttons

Usage:
  python tools/line_visitor_push.py --url https://example.com/photo.jpg
  python tools/line_visitor_push.py --s3-key events/test.jpg [--expires 600]

.env (repo root):
  LINE_CHANNEL_ACCESS_TOKEN=...
  LINE_OWNER_USER_ID=U...
  S3_BUCKET=your-bucket-name        # only needed for --s3-key
  AWS_REGION=ap-northeast-1         # only needed for --s3-key

pip install -r requirements.txt
"""

import argparse
import os
import time
import uuid

import json
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNER = os.environ["LINE_OWNER_USER_ID"]
TIMEOUT_SEC = 300  # owner must answer within 5 minutes


def presign(key: str, expires: int = 600) -> str:
    """Return a short-lived HTTPS URL for a private S3 object."""
    import boto3
    from botocore.config import Config

    region = os.environ.get("AWS_REGION", "ap-northeast-1")
    s3 = boto3.client(
        "s3", region_name=region, config=Config(signature_version="s3v4")
    )
    url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": os.environ["S3_BUCKET"], "Key": key},
        ExpiresIn=expires,
    )
    print(f"presigned URL length: {len(url)} (expires in {expires}s)")
    return url


def build_messages(image_url: str, event_id: str) -> list[dict]:
    exp = int(time.time()) + TIMEOUT_SEC
    when = time.strftime("%m/%d %H:%M")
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


def push(image_url: str, event_id: str | None = None) -> str:
    event_id = event_id or str(uuid.uuid4())
    req = urllib.request.Request(
        LINE_PUSH_URL,
        data=json.dumps({"to": OWNER, "messages": build_messages(image_url, event_id)}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(resp.status, resp.read().decode())
    except urllib.error.HTTPError as e:
        print(e.code, e.read().decode())
        raise
    print("event_id =", event_id)
    return event_id


def main() -> None:
    p = argparse.ArgumentParser(description="Push visitor photo + Allow/Deny to LINE")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", help="public HTTPS image URL (stage 1 test)")
    src.add_argument("--s3-key", help="object key in the private S3 bucket")
    p.add_argument("--expires", type=int, default=600,
                   help="presigned URL lifetime in seconds (default 600)")
    args = p.parse_args()

    image_url = args.url or presign(args.s3_key, args.expires)
    push(image_url)


if __name__ == "__main__":
    main()

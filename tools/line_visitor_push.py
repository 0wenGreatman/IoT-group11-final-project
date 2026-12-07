import argparse
import os
import time
import uuid

import requests
from dotenv import load_dotenv

load_dotenv()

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
    r = requests.post(
        LINE_PUSH_URL,
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"to": OWNER, "messages": build_messages(image_url, event_id)},
        timeout=10,
    )
    print(r.status_code, r.text)
    print("event_id =", event_id)
    r.raise_for_status()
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
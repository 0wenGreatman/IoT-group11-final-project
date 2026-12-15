"""Try the LINE knock-history cards with the real S3 records, before deploying.

Builds the same message the webhook Lambda would answer with (it imports the
webhook code), asks LINE to validate it, and with --send pushes it to the owner
so you can see it on the phone. The deployed Lambdas are not touched.

Usage (repo root, laptop):
  python tools/line_history_preview.py                     # validate only
  python tools/line_history_preview.py --filter visitor    # all / today / visitor / denied
  python tools/line_history_preview.py --send              # single owner or LINE_OWNER_USER_ID
  python tools/line_history_preview.py --send --to USER_ID # must be a configured owner
  python tools/line_history_preview.py --json              # inspect locally without signed links

.env (repo root): AWS_PROFILE, AWS_REGION, S3_BUCKET, LINE_CHANNEL_ACCESS_TOKEN,
LINE_OWNER_USER_ID (or LINE_OWNER_USER_IDS).
Needs s3:ListBucket and s3:GetObject for the laptop's IAM user.
"""

import argparse
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
# Only the parts the history needs are real; the webhook module also wants these at import.
os.environ.setdefault("LINE_CHANNEL_SECRET", "unused-by-this-tool")
os.environ.setdefault("IOT_ENDPOINT", "unused.invalid")
# boto3 reads AWS_DEFAULT_REGION; the .env only has AWS_REGION.
os.environ.setdefault("AWS_DEFAULT_REGION", os.environ.get("AWS_REGION", "ap-southeast-2"))


def load_webhook():
    path = ROOT / "cloud" / "lambda" / "smart-door-webhook" / "lambda_function.py"
    spec = importlib.util.spec_from_file_location("smart_door_webhook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--filter", default="all", choices=["all", "today", "visitor", "denied"])
    parser.add_argument("--send", action="store_true", help="push the cards to the owner's LINE")
    parser.add_argument("--to", help="owner's LINE user ID for --send")
    parser.add_argument("--json", action="store_true", help="print message JSON without signed photo links")
    args = parser.parse_args()

    webhook = load_webhook()
    if args.send:
        to = args.to or os.environ.get("LINE_OWNER_USER_ID", "").strip()
        if not to and len(webhook.OWNERS) == 1:
            to = next(iter(webhook.OWNERS))
        if to not in webhook.OWNERS:
            parser.error("Select a configured owner with --to or LINE_OWNER_USER_ID.")
    message = webhook.history_message(args.filter, None)
    if args.json:
        preview = copy.deepcopy(message)
        for card in preview.get("contents", {}).get("contents", []):
            if "hero" in card:
                card["hero"]["url"] = card["hero"]["action"]["uri"] = "[private photo]"
        print(json.dumps(preview, ensure_ascii=False, indent=2))
    cards = len(message.get("contents", {}).get("contents", [])) if message["type"] == "flex" else 0
    print(f"filter={args.filter}: {cards} card(s), {len(json.dumps(message, ensure_ascii=False).encode())} bytes")

    status, body = webhook.line_call("message/validate/push", {"messages": [message]})
    print("LINE validate:", status, body if status != 200 else "OK")
    if status != 200:
        sys.exit(1)

    if args.send:
        status, body = webhook.line_call("message/push", {"to": to, "messages": [message]})
        print("LINE push:", status, body if status != 200 else "OK")
        sys.exit(0 if status == 200 else 1)


if __name__ == "__main__":
    main()

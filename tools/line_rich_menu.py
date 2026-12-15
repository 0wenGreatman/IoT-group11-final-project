"""Create or remove the LINE rich menu with the two history buttons.

The menu is linked to the owners only (LINE_OWNER_USER_IDS), so other friends
of the official account never see it. The buttons send postbacks
"action=history&filter=all" and "...filter=today", which only a webhook with
the history feature answers: run "create" after deploying that webhook.

Usage (repo root, laptop):
  python tools/line_rich_menu.py create        # upload, link to every owner
  python tools/line_rich_menu.py status        # menus on the account, who has which
  python tools/line_rich_menu.py remove        # unlink from the owners and delete ours

.env (repo root): LINE_CHANNEL_ACCESS_TOKEN, LINE_OWNER_USER_ID (or LINE_OWNER_USER_IDS).
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
OWNERS = sorted(
    uid.strip()
    for uid in (os.environ.get("LINE_OWNER_USER_IDS") or os.environ["LINE_OWNER_USER_ID"]).split(",")
    if uid.strip()
)
IMAGE = ROOT / "cloud" / "line" / "rich_menu.png"
MENU_NAME = "smart-door-history"

MENU = {
    "size": {"width": 2500, "height": 843},
    "selected": True,  # open when the chat opens
    "name": MENU_NAME,
    "chatBarText": "敲門紀錄",
    "areas": [
        {"bounds": {"x": 0, "y": 0, "width": 1250, "height": 843},
         "action": {"type": "postback", "data": "action=history&filter=all"}},
        {"bounds": {"x": 1250, "y": 0, "width": 1250, "height": 843},
         "action": {"type": "postback", "data": "action=history&filter=today"}},
    ],
}


def call(method: str, url: str, data: bytes | None = None, content_type: str = "application/json"):
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": content_type,
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode()
            return resp.status, json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def api(method: str, path: str, payload: dict | None = None):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    return call(method, f"https://api.line.me/v2/bot/{path}", data)


def must(result, what: str):
    status, body = result
    if status != 200:
        sys.exit(f"{what} failed: {status} {body}")
    return body


def our_menus() -> list:
    menus = must(api("GET", "richmenu/list"), "list rich menus").get("richmenus", [])
    return [m for m in menus if m.get("name") == MENU_NAME]


def create() -> None:
    must(api("POST", "richmenu/validate", MENU), "validate rich menu")
    for old in our_menus():  # keep exactly one copy
        must(api("DELETE", f"richmenu/{old['richMenuId']}"), "delete old rich menu")
        print("deleted old menu", old["richMenuId"])
    menu_id = must(api("POST", "richmenu", MENU), "create rich menu")["richMenuId"]
    must(call("POST", f"https://api-data.line.me/v2/bot/richmenu/{menu_id}/content",
              IMAGE.read_bytes(), "image/png"), "upload rich menu image")
    for index, uid in enumerate(OWNERS, 1):
        must(call("POST", f"https://api.line.me/v2/bot/user/{uid}/richmenu/{menu_id}", b""),
             f"link menu to owner #{index}")
    print(f"rich menu {menu_id} linked to {len(OWNERS)} owner(s). Reopen the chat to see it.")


def status() -> None:
    for m in our_menus():
        print("menu:", m["richMenuId"], m.get("chatBarText"))
    for index, uid in enumerate(OWNERS, 1):
        code, body = api("GET", f"user/{uid}/richmenu")
        print(f"owner #{index}", "->", body.get("richMenuId") if code == 200 else "no menu")


def remove() -> None:
    for index, uid in enumerate(OWNERS, 1):
        code, body = api("DELETE", f"user/{uid}/richmenu")
        print(f"unlink owner #{index}", code)
    for m in our_menus():
        must(api("DELETE", f"richmenu/{m['richMenuId']}"), "delete rich menu")
        print("deleted", m["richMenuId"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["create", "status", "remove"])
    {"create": create, "status": status, "remove": remove}[parser.parse_args().command]()

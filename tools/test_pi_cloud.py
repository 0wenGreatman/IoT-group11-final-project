"""Run the Pi's visitor flow on the laptop, without camera or hardware.

One knock, then exit:
  python tools/test_pi_cloud.py path/to/photo.jpg [--timeout 300]

Keep running like the Pi does (one MQTT connection, many knocks):
  python tools/test_pi_cloud.py path/to/photo.jpg --loop
  -> press Enter to simulate a knock, type q + Enter to quit

Uses:
  - <repo>/certs/ and <repo>/.env, same as the Pi; client ID smart-door-laptop

Expected: the phone gets the photo + Allow / Deny buttons; after a tap this
prints allow or deny (or timeout), and events/<id>.json appears in S3.
"""

import argparse
import sys
import time
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from smart_door_cloud import SmartDoorCloud  # noqa: E402

RESULTS = {"allow": "allowed", "deny": "denied"}


def one_knock(cloud: SmartDoorCloud, photo: Path) -> None:
    event_id = uuid4().hex
    ts = int(time.time())
    print(f"\n=== knock event_id={event_id}")
    decision = cloud.handle_stranger(event_id, photo, ts)
    print(f"decision={decision}")
    cloud.log_event(
        event_id, RESULTS.get(decision, decision), ts,
        photo_key=None if decision == "upload_failed" else f"events/{event_id}.jpg",
        latch_opened=decision == "allow", identity="visitor", source="laptop-test",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("photo", type=Path)
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait for the owner")
    parser.add_argument("--loop", action="store_true", help="keep running; Enter = one knock")
    args = parser.parse_args()
    if not args.photo.is_file():
        parser.error(f"photo not found: {args.photo}")

    cloud = SmartDoorCloud(client_id="smart-door-laptop", decision_timeout=args.timeout,
                           push_cooldown=0)
    try:
        if not args.loop:
            one_knock(cloud, args.photo)
            return
        while True:
            if input("\nEnter = knock, q = quit > ").strip().lower() == "q":
                break
            one_knock(cloud, args.photo)
    except KeyboardInterrupt:
        pass
    finally:
        cloud.close()


if __name__ == "__main__":
    main()

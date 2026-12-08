"""Wake the camera on a knock, save a face photo, and optionally identify it.

With --identify --cloud the full door flow runs:
  owner    -> LCD ACCESS GRANTED, open latch, upload photo + log to S3
  visitor  -> LCD VISITOR WAITING, LINE asks the owner (smart_door_cloud),
              allow -> open latch; deny / timeout / failure -> NICE TRY
Anything that is not the owner (including multiple faces) counts as a visitor.
"""

import argparse
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4

SETTLE_SECONDS = 0.5
CAMERA_WARMUP_SECONDS = 0.5
FACE_SEARCH_SECONDS = 8.0
FACE_CASCADE = "/usr/share/opencv4/haarcascades/haarcascade_frontalface_default.xml"


def probe_levels(sensor) -> None:
    sensor.when_activated = lambda: print("DO=HIGH", flush=True)
    sensor.when_deactivated = lambda: print("DO=LOW", flush=True)
    print(f"Initial DO={'HIGH' if sensor.value else 'LOW'}", flush=True)
    Event().wait()


def capture_face(camera, detector, output: Path) -> bool:
    import cv2

    camera.start(show_preview=False)
    try:
        deadline = time.monotonic() + FACE_SEARCH_SECONDS
        time.sleep(CAMERA_WARMUP_SECONDS)
        while time.monotonic() < deadline:
            try:
                request = camera.capture_request(wait=2.0)
            except TimeoutError as exc:
                camera.cancel_all_and_flush()
                raise RuntimeError("No frame received from the camera") from exc

            try:
                frame = request.make_array("main")
                small = cv2.resize(frame, (480, 360), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                faces = detector.detectMultiScale(
                    cv2.equalizeHist(gray), scaleFactor=1.1, minNeighbors=5, minSize=(45, 45)
                )
                if len(faces) and time.monotonic() < deadline:
                    request.save("main", str(output))
                    return True
            finally:
                request.release()
        return False
    finally:
        camera.stop()


def parse_identity(text: str) -> dict:
    """Turn 'result=visitor score=0.412 threshold=0.650' into a dict."""
    fields = dict(part.split("=", 1) for part in text.split() if "=" in part)
    for name in ("score", "threshold"):
        if name in fields:
            fields[name] = float(fields[name])
    return fields


VISITOR_RESULTS = {  # smart_door_cloud.handle_stranger() -> log result
    "allow": "allowed",
    "deny": "denied",
    "timeout": "timeout",
    "upload_failed": "upload_failed",
    "publish_failed": "publish_failed",
}


def act_on_identity(event_id: str, photo: Path, identity: dict, cloud, door) -> None:
    ts = int(time.time())
    details = {k: v for k, v in identity.items() if k in ("score", "threshold", "reason")}

    if identity.get("result") == "owner":
        door.show("ACCESS GRANTED", "PLEASE ENTER")
        uploader = None
        if cloud is not None:  # upload while the latch is open, not before
            def log_owner() -> None:
                key = cloud.upload_photo(event_id, photo)
                cloud.log_event(event_id, "owner", ts, photo_key=key, latch_opened=True, **details)

            uploader = threading.Thread(target=log_owner, daemon=True)
            uploader.start()
        door.unlock_then_relock()
        if uploader is not None:
            uploader.join(timeout=15)

    elif cloud is None:
        door.show("NICE TRY", "ACCESS DENIED")
        time.sleep(3)

    else:  # visitor, multiple faces, or unreadable face -> ask the owner
        door.show("VISITOR WAITING", "PLEASE WAIT")
        decision = cloud.handle_stranger(event_id, photo, ts)
        print(f"event_id={event_id} decision={decision}", flush=True)
        opened = decision == "allow"
        if opened:
            door.show("ACCESS GRANTED", "PLEASE ENTER")
            door.unlock_then_relock()
        else:
            door.show("NICE TRY", "ACCESS DENIED")
        photo_key = None if decision == "upload_failed" else f"events/{event_id}.jpg"
        cloud.log_event(
            event_id, VISITOR_RESULTS.get(decision, decision), ts,
            photo_key=photo_key, latch_opened=opened,
            identity=identity.get("result"), **details,
        )
        if not opened:
            time.sleep(3)

    door.show("READY", "KNOCK TO START")


def capture_knock(
    photo_dir: Path, camera, detector, identify_photo: Callable[[Path], str] | None = None,
    cloud=None, door=None,
) -> None:
    event_id = uuid4().hex
    output = photo_dir / f"{event_id}.jpg"
    pending = photo_dir / f".{event_id}.jpg"
    print(f"event_id={event_id} camera=searching_for_face", flush=True)
    try:
        if not capture_face(camera, detector, pending):
            print(f"event_id={event_id} result=no_face", flush=True)
            return
        pending.replace(output)
    finally:
        pending.unlink(missing_ok=True)
    print(f"event_id={event_id} photo={output.resolve()}", flush=True)
    if identify_photo is not None:
        text = identify_photo(output)
        print(f"event_id={event_id} {text}", flush=True)
        if door is not None:
            act_on_identity(event_id, output, parse_identity(text), cloud, door)


def watch_knocks(
    sensor, photo_dir: Path, camera, detector, identify_photo: Callable[[Path], str] | None = None,
    cloud=None, door=None,
) -> None:
    import cv2

    photo_dir.mkdir(parents=True, exist_ok=True)
    triggered = Event()
    sensor.when_activated = triggered.set
    if door is not None:
        door.show("READY", "KNOCK TO START")

    while True:
        # Knocks during processing (incl. the up-to-300 s wait for the owner)
        # only set the event again; it is cleared below, so they are ignored.
        print("Ready for a knock", flush=True)
        triggered.wait()
        try:
            capture_knock(photo_dir, camera, detector, identify_photo, cloud, door)
        except (OSError, RuntimeError, cv2.error) as exc:
            print(f"Knock processing failed: {exc}", file=sys.stderr, flush=True)
        # Keep the event set until the camera and door vibration have settled.
        time.sleep(SETTLE_SECONDS)
        triggered.clear()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", type=int, default=17, help="BCM GPIO number (default: 17)")
    parser.add_argument(
        "--photo-dir",
        type=Path,
        default=Path("/tmp/group11-knocks"),
        help="Directory for captured JPEGs",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--probe", action="store_true", help="Print the sensor's raw levels")
    mode.add_argument("--active", choices=("high", "low"), help="Level caused by a knock")
    parser.add_argument("--identify", action="store_true", help="Compare each photo with the owner profile")
    parser.add_argument("--cloud", action="store_true",
                        help="Ask the owner on LINE for visitors and log every knock to S3")
    parser.add_argument("--lcd-address", type=lambda value: int(value, 0),
                        help="LCD I2C address, for example 0x27 (omit to print only)")
    parser.add_argument("--certs-dir", type=Path, default=Path(__file__).resolve().parents[1] / "certs",
                        help="Folder with the AWS IoT certificate files")
    args = parser.parse_args()
    if args.probe and args.identify:
        parser.error("--identify requires --active")
    if args.cloud and not args.identify:
        parser.error("--cloud requires --identify")

    try:
        from gpiozero import DigitalInputDevice
    except ModuleNotFoundError as exc:
        if exc.name != "gpiozero":
            raise
        parser.exit(1, "GPIO Zero is missing. Install python3-gpiozero on Raspberry Pi OS.\n")

    try:
        with DigitalInputDevice(args.pin, pull_up=None, active_state=args.active != "low") as sensor:
            if args.probe:
                probe_levels(sensor)
                return

            import cv2
            from picamera2 import Picamera2

            detector = cv2.CascadeClassifier(FACE_CASCADE)
            if detector.empty():
                parser.exit(1, "Face model is missing. Install the opencv-data package.\n")

            identify_photo = None
            if args.identify:
                from owner_face import DEFAULT_THRESHOLD, MODELS_DIR, OWNER_PROFILE, FaceModels, load_profile

                try:
                    references = load_profile(OWNER_PROFILE)
                    models = FaceModels(MODELS_DIR)
                except (OSError, RuntimeError, ValueError, cv2.error) as exc:
                    parser.exit(1, f"Cannot start face identification: {exc}\n")
                identify_photo = partial(models.identify, references=references, threshold=DEFAULT_THRESHOLD)

            door = cloud = None
            if args.identify:
                from door_io import DoorIO

                door = DoorIO(args.lcd_address)
            if args.cloud:
                from smart_door_cloud import SmartDoorCloud

                cloud = SmartDoorCloud(certs_dir=args.certs_dir)

            camera = Picamera2()
            try:
                camera.configure(camera.create_preview_configuration(
                    main={"size": (1280, 960), "format": "RGB888"},
                    queue=False,
                ))
                watch_knocks(sensor, args.photo_dir, camera, detector, identify_photo, cloud, door)
            finally:
                camera.close()
                if cloud is not None:
                    cloud.close()
                if door is not None:
                    door.close()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

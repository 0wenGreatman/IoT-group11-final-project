"""Wake the camera on a knock, save a face photo, and optionally identify it."""

import argparse
import sys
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


def capture_knock(
    photo_dir: Path, camera, detector, identify_photo: Callable[[Path], str] | None = None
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
        print(f"event_id={event_id} {identify_photo(output)}", flush=True)


def watch_knocks(
    sensor, photo_dir: Path, camera, detector, identify_photo: Callable[[Path], str] | None = None
) -> None:
    import cv2

    photo_dir.mkdir(parents=True, exist_ok=True)
    triggered = Event()
    sensor.when_activated = triggered.set

    while True:
        print("Ready for a knock", flush=True)
        triggered.wait()
        try:
            capture_knock(photo_dir, camera, detector, identify_photo)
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
    args = parser.parse_args()
    if args.probe and args.identify:
        parser.error("--identify requires --active")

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

            camera = Picamera2()
            try:
                camera.configure(camera.create_preview_configuration(
                    main={"size": (1280, 960), "format": "RGB888"},
                    queue=False,
                ))
                watch_knocks(sensor, args.photo_dir, camera, detector, identify_photo)
            finally:
                camera.close()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

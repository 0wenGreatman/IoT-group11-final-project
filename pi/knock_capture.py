"""Wake the camera on a knock, save a face photo, and optionally identify it.

With --identify --cloud --stepper the full door flow runs:
  owner    -> LCD ACCESS GRANTED, open latch, upload photo + log to S3
  visitor  -> LCD VISITOR WAITING, LINE asks the owners (smart_door_cloud) and the
              knock loop goes on; the answer arrives later:
              allow -> open latch; deny / timeout -> NICE TRY (owners get a timeout notice)
A visitor or several faces count as a visitor. A photo in which the face model
finds no face (or cannot read it) is a false trigger: not sent, not logged.
While a visitor waits, the owner can still knock and come in, and another
visitor can be sent to LINE (after the push cooldown).
"""

import argparse
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4

if __package__:
    from .camera_preview import serve_preview
    from .door_io import DoorIO, LatchMotionError
    from .owner_face import DEFAULT_THRESHOLD, MODELS_DIR, OWNER_PROFILE, FaceMatch, FaceModels, load_profile
else:
    from camera_preview import serve_preview
    from door_io import DoorIO, LatchMotionError
    from owner_face import DEFAULT_THRESHOLD, MODELS_DIR, OWNER_PROFILE, FaceMatch, FaceModels, load_profile

SETTLE_SECONDS = 0.5
CAMERA_WARMUP_SECONDS = 0.5
FACE_SEARCH_SECONDS = 8.0
STATUS_SECONDS = 3.0
FACE_CASCADE = "/usr/share/opencv4/haarcascades/haarcascade_frontalface_default.xml"


def probe_levels(sensor) -> None:
    sensor.when_activated = lambda: print("DO=HIGH", flush=True)
    sensor.when_deactivated = lambda: print("DO=LOW", flush=True)
    print(f"Initial DO={'HIGH' if sensor.value else 'LOW'}", flush=True)
    Event().wait()


def capture_face(camera, detector, output: Path, *, camera_running: bool = False) -> bool:
    import cv2

    if not camera_running:
        camera.start(show_preview=False)
    try:
        deadline = time.monotonic() + FACE_SEARCH_SECONDS
        if not camera_running:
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
        if not camera_running:
            camera.stop()


# Face-model results that mean "nobody usable in the photo": never sent to LINE.
NOT_A_FACE = {"no_face", "unreadable_photo"}

def supersede_waiting(cloud) -> None:
    """The bolt is out: drop the other waiting visitors and log them in the background.

    Passed to the latch as on_open, so a failed open leaves the visitors waiting.
    """
    if cloud is None:
        return
    cancelled = cloud.cancel_pending()
    if not cancelled:
        return

    def log_all() -> None:
        for eid, info in cancelled:
            cloud.log_event(eid, "superseded", info["ts"], photo_key=info["photo_key"], **info.get("extra", {}))

    threading.Thread(target=log_all, daemon=True).start()


VISITOR_RESULTS = {  # owner decision or request failure -> log result
    "allow": "allowed",
    "deny": "denied",
    "timeout": "timeout",
    "upload_failed": "upload_failed",
    "publish_failed": "publish_failed",
}


def run_latch(event_id: str, door: DoorIO, cloud=None) -> dict:
    """Open and relock; once the bolt is out, cancel the other waiting visitors."""
    on_open = partial(supersede_waiting, cloud) if cloud is not None else None
    try:
        completed = door.unlock_then_relock(on_open=on_open)
    except LatchMotionError as exc:
        print(f"event_id={event_id} latch_error_stage={exc.stage} latch_error={exc}", file=sys.stderr, flush=True)
        door.show_status("latch_error")
        time.sleep(STATUS_SECONDS)
        return {
            "latch_opened": exc.opened,
            "latch_relocked": exc.relocked,
            "latch_error_stage": exc.stage,
            "latch_error": str(exc),
        }

    if completed:
        print(f"event_id={event_id} latch_opened=true latch_relocked=true", flush=True)
    return {"latch_opened": completed, "latch_relocked": completed}


def idle_screen(cloud, door: DoorIO) -> None:
    """READY, unless a visitor is still waiting for the owners."""
    if cloud is not None and cloud.pending_count:
        door.show_status("visitor")
    else:
        door.show_status("ready")


def make_decision_handler(cloud, door: DoorIO):
    """Called by SmartDoorCloud on its worker thread when the owners answer or time runs out."""
    def on_decision(event_id: str, decision: str, info: dict) -> None:
        print(f"event_id={event_id} decision={decision}", flush=True)
        latch_details = {}
        if decision == "allow":
            door.show_status("owner")
            latch_details = run_latch(event_id, door, cloud)
        else:
            door.show_status("denied")
        cloud.log_event(
            event_id, VISITOR_RESULTS.get(decision, decision), info["ts"],
            photo_key=info["photo_key"], **latch_details, **info.get("extra", {}),
        )
        if decision != "allow":
            time.sleep(STATUS_SECONDS)
        idle_screen(cloud, door)

    return on_decision


def act_on_identity(event_id: str, photo: Path, identity: FaceMatch, cloud, door: DoorIO) -> None:
    ts = int(time.time())
    if identity.score is None:
        details = {"reason": identity.reason}
    else:
        details = {"score": identity.score, "threshold": identity.threshold}

    if identity.status == "owner":
        door.show_status("owner")
        latch_details = {}
        latch_done = Event()
        uploader = None
        if cloud is not None:  # upload while the latch is open, not before
            def log_owner() -> None:
                key = cloud.upload_photo(event_id, photo)
                latch_done.wait()
                cloud.log_event(event_id, "owner", ts, photo_key=key, **latch_details, **details)

            uploader = threading.Thread(target=log_owner, daemon=True)
            uploader.start()
        try:
            latch_details = run_latch(event_id, door, cloud)
        finally:
            latch_done.set()
        if uploader is not None:
            uploader.join(timeout=15)

    elif identity.status == "unknown" and identity.reason in NOT_A_FACE:
        # The quick camera check thought it saw a face, but the face model found
        # none (or could not read the photo): a false trigger, so don't bother
        # the owners on LINE and don't log it, same as a knock with no face at all.
        print(f"event_id={event_id} not sent: {identity.reason}", flush=True)
        door.show_status("no_face" if identity.reason == "no_face" else "error")
        time.sleep(STATUS_SECONDS)

    elif cloud is None:
        status = "denied"
        if identity.status == "unknown":
            status = {"multiple_faces": "unknown", "no_face": "no_face"}.get(identity.reason, "error")
        door.show_status(status)
        time.sleep(STATUS_SECONDS)

    else:  # visitor or multiple faces -> ask the owners, don't wait here
        status = cloud.request_owner(event_id, photo, ts, identity=identity.status, **details)
        print(f"event_id={event_id} request={status}", flush=True)
        if status in ("sent", "cooldown"):
            door.show_status("visitor")
            if status == "cooldown":  # a request went out moments ago; just record this knock
                cloud.log_event(event_id, "cooldown", ts, identity=identity.status, **details)
            return  # the answer arrives later in make_decision_handler()
        door.show_status("denied")
        cloud.log_event(
            event_id, VISITOR_RESULTS.get(status, status), ts,
            photo_key=None if status == "upload_failed" else f"events/{event_id}.jpg",
            identity=identity.status, **details,
        )
        time.sleep(STATUS_SECONDS)


def capture_knock(
    photo_dir: Path, camera, detector, identify_photo: Callable[[Path], FaceMatch] | None = None,
    cloud=None, door: DoorIO | None = None, *, camera_running: bool = False,
) -> None:
    event_id = uuid4().hex
    output = photo_dir / f"{event_id}.jpg"
    pending = photo_dir / f".{event_id}.jpg"
    print(f"event_id={event_id} camera=searching_for_face", flush=True)
    try:
        if not capture_face(camera, detector, pending, camera_running=camera_running):
            print(f"event_id={event_id} result=no_face", flush=True)
            if door is not None:
                door.show_status("no_face")
                time.sleep(STATUS_SECONDS)
            return
        pending.replace(output)
    finally:
        pending.unlink(missing_ok=True)
    print(f"event_id={event_id} photo={output.resolve()}", flush=True)
    if identify_photo is not None:
        identity = identify_photo(output)
        print(f"event_id={event_id} {identity}", flush=True)
        if door is not None:
            act_on_identity(event_id, output, identity, cloud, door)


def watch_knocks(
    sensor, photo_dir: Path, camera, detector, identify_photo: Callable[[Path], FaceMatch] | None = None,
    cloud=None, door: DoorIO | None = None, *, camera_running: bool = False, overlay=None,
) -> None:
    import cv2

    photo_dir.mkdir(parents=True, exist_ok=True)
    triggered = Event()
    sensor.when_activated = triggered.set
    if door is not None:
        idle_screen(cloud, door)

    while True:
        # Knocks during processing (camera search, an open latch) only set the
        # event again; it is cleared below, so they are ignored. Waiting for the
        # owners does not block this loop.
        print("Ready for a knock", flush=True)
        triggered.wait()
        if door is not None:
            door.show_status("searching")
        if overlay is not None:
            overlay.pause()  # leave the CPU to the knock's own face search
        try:
            capture_knock(
                photo_dir, camera, detector, identify_photo, cloud, door, camera_running=camera_running
            )
        except (OSError, RuntimeError, cv2.error) as exc:
            print(f"Knock processing failed: {exc}", file=sys.stderr, flush=True)
            if door is not None:
                door.show_status("error")
                time.sleep(STATUS_SECONDS)
        finally:
            if overlay is not None:
                overlay.resume()
        # Keep the event set until the camera and door vibration have settled.
        time.sleep(SETTLE_SECONDS)
        triggered.clear()
        if door is not None:
            idle_screen(cloud, door)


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
                        help="Ask the owner on LINE for visitors and log face captures to S3")
    parser.add_argument("--stepper", action="store_true",
                        help="Drive the 28BYJ-48 latch from its closed starting position")
    parser.add_argument("--lcd-address", type=lambda value: int(value, 0),
                        help="LCD I2C address, for example 0x27 (omit to print only)")
    parser.add_argument("--certs-dir", type=Path, default=Path(__file__).resolve().parents[1] / "certs",
                        help="Folder with the AWS IoT certificate files")
    parser.add_argument("--preview", action="store_true", help="Show a live camera feed in a browser")
    parser.add_argument("--preview-host", default="127.0.0.1",
                        help="Preview listen address (default: 127.0.0.1)")
    parser.add_argument("--preview-port", type=int, default=8000, help="Preview port (default: 8000)")
    parser.add_argument("--preview-overlay", action="store_true",
                        help="Draw face boxes and owner similarity on the preview")
    args = parser.parse_args()
    if args.probe and args.identify:
        parser.error("--identify requires --active")
    if args.preview and args.probe:
        parser.error("--preview requires --active")
    if args.preview and not 1 <= args.preview_port <= 65535:
        parser.error("--preview-port must be between 1 and 65535")
    if args.preview_overlay and not (args.preview and args.identify):
        parser.error("--preview-overlay requires --preview and --identify")
    if args.cloud and not args.identify:
        parser.error("--cloud requires --identify")
    if args.stepper and not args.identify:
        parser.error("--stepper requires --identify")
    if args.lcd_address is not None:
        if not args.identify:
            parser.error("--lcd-address requires --identify")
        if not 0x08 <= args.lcd_address <= 0x77:
            parser.error("Choose a device address from the I2C scan")

    try:
        from gpiozero import DigitalInputDevice
    except ModuleNotFoundError as exc:
        if exc.name != "gpiozero":
            raise
        parser.exit(1, "GPIO Zero is missing. Install python3-gpiozero on Raspberry Pi OS.\n")

    try:
        with ExitStack() as devices:
            sensor = devices.enter_context(DigitalInputDevice(
                args.pin, pull_up=None, active_state=args.active != "low"
            ))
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
                try:
                    references = load_profile(OWNER_PROFILE)
                    models = FaceModels(MODELS_DIR)
                except (OSError, RuntimeError, ValueError, cv2.error) as exc:
                    parser.exit(1, f"Cannot start face identification: {exc}\n")
                identify_photo = partial(models.identify, references=references, threshold=DEFAULT_THRESHOLD)

            door = cloud = None
            if args.identify:
                try:
                    door = DoorIO(args.lcd_address, stepper=args.stepper)
                except ModuleNotFoundError as exc:
                    if exc.name != "smbus2":
                        raise
                    parser.exit(1, "Install python3-smbus2 on Raspberry Pi OS.\n")
                except OSError as exc:
                    parser.exit(1, f"Cannot initialize door hardware: {exc}\n")
                devices.callback(door.close)
            if args.cloud:
                if __package__:
                    from .smart_door_cloud import SmartDoorCloud
                else:
                    from smart_door_cloud import SmartDoorCloud

                cloud = SmartDoorCloud(certs_dir=args.certs_dir)
                cloud.on_decision = make_decision_handler(cloud, door)
                devices.callback(cloud.close)

            camera = Picamera2()
            devices.callback(camera.close)
            camera.configure(camera.create_preview_configuration(
                main={"size": (1280, 960), "format": "RGB888"},
                queue=False,
            ))
            overlay = None
            if args.preview_overlay:
                if __package__:
                    from .face_overlay import FaceOverlay
                else:
                    from face_overlay import FaceOverlay
                try:  # its own models: OpenCV DNN objects are not shared between threads
                    overlay = FaceOverlay(FaceModels(MODELS_DIR), references, DEFAULT_THRESHOLD)
                except (OSError, RuntimeError, cv2.error) as exc:
                    parser.exit(1, f"Cannot start preview overlay: {exc}\n")
                devices.callback(overlay.close)
            if args.preview:
                try:
                    host, port = devices.enter_context(
                        serve_preview(camera, args.preview_host, args.preview_port, overlay=overlay)
                    )
                except OSError as exc:
                    parser.exit(1, f"Cannot start camera preview: {exc}\n")
                print(f"[PREVIEW] Listening on {host}:{port}", flush=True)
            watch_knocks(
                sensor, args.photo_dir, camera, detector, identify_photo, cloud, door,
                camera_running=args.preview, overlay=overlay,
            )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

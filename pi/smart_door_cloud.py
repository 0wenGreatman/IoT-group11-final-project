"""Cloud side of the smart door, as seen from the Raspberry Pi.

One SmartDoorCloud object is created when the program starts. It keeps a single
MQTT connection to AWS IoT Core open and subscribes to `lock/cmd`.

Visitor flow, handle_stranger(event_id, photo):
  1. upload the photo to s3://<bucket>/events/<event_id>.jpg   (retried)
  2. publish {"event_id", "type": "stranger", "s3_key", "ts"} to `lock/event`
     -> IoT Rule -> Lambda smart-door-push -> LINE photo + Allow/Deny buttons
  3. wait for `lock/cmd` with the same event_id
     -> "allow" / "deny", or "timeout" after DECISION_TIMEOUT seconds
  Returns "allow", "deny", "timeout", "upload_failed" or "publish_failed".

Only a command whose event_id matches the visitor currently waiting is used,
and only once. Anything else on `lock/cmd` is ignored.

log_event(...) writes one JSON record per knock to events/<event_id>.json.

Credentials (both live outside git, see README.md):
  - MQTT: the three certificate files in <repo>/certs/ (AmazonRootCA1.pem,
    *-certificate.pem.crt, *-private.pem.key).
  - S3: boto3 uses the AWS profile named in <repo>/.env (AWS_PROFILE=smart-door).
    On the laptop that profile holds the smart-door-manager key,
    on the Pi it holds the smart-door-rpi key.
"""

import json
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from glob import glob
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CERTS_DIR = REPO_ROOT / "certs"   # same place on the laptop and on the Pi

try:  # .env in the repo root (AWS_PROFILE=smart-door, LINE settings, ...)
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
except ModuleNotFoundError:
    pass

IOT_ENDPOINT = "a3npkb3yuszry2-ats.iot.ap-southeast-2.amazonaws.com"
REGION = "ap-southeast-2"
BUCKET = "iot-smart-door"
EVENT_TOPIC = "lock/event"
CMD_TOPIC = "lock/cmd"
DECISION_TIMEOUT = 300  # seconds the owner has to answer on LINE
UPLOAD_RETRIES = 2      # extra attempts after the first upload failure
TAIPEI = timezone(timedelta(hours=8))


class SmartDoorCloud:
    def __init__(
        self,
        certs_dir: Path = CERTS_DIR,
        client_id: str = "smart-door-rpi",
        endpoint: str = IOT_ENDPOINT,
        bucket: str = BUCKET,
        region: str = REGION,
        decision_timeout: int = DECISION_TIMEOUT,
        upload_retries: int = UPLOAD_RETRIES,
    ) -> None:
        import boto3
        import paho.mqtt.client as mqtt

        self.bucket = bucket
        self.decision_timeout = decision_timeout
        self.upload_retries = upload_retries
        self.s3 = boto3.client("s3", region_name=region)

        certs_dir = Path(certs_dir)
        ca = certs_dir / "AmazonRootCA1.pem"
        cert = self._one(certs_dir, "*-certificate.pem.crt")
        key = self._one(certs_dir, "*-private.pem.key")

        self._lock = threading.Lock()
        self._pending_id = None      # event_id currently waiting for the owner
        self._decision = None        # "allow" / "deny" once received
        self._decided = threading.Event()
        self._connected = threading.Event()

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self.client.tls_set(
            ca_certs=str(ca), certfile=cert, keyfile=key, tls_version=ssl.PROTOCOL_TLSv1_2
        )
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(endpoint, 8883)
        self.client.loop_start()
        if not self._connected.wait(timeout=15):
            print("[cloud] warning: not connected to IoT Core yet, will keep retrying", flush=True)

    # ---------- MQTT callbacks ----------

    @staticmethod
    def _one(certs_dir: Path, pattern: str) -> str:
        matches = glob(str(certs_dir / pattern))
        if not matches:
            raise FileNotFoundError(f"No {pattern} in {certs_dir}")
        return matches[0]

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        print(f"[cloud] connected to IoT Core: {reason_code}", flush=True)
        if not reason_code.is_failure:
            client.subscribe(CMD_TOPIC, qos=1)  # re-subscribed on every reconnect
            self._connected.set()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self._connected.clear()
        print(f"[cloud] disconnected: {reason_code}", flush=True)

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
            event_id, action = data["event_id"], data["action"]
        except (ValueError, KeyError, TypeError):
            print(f"[cloud] ignored malformed {msg.topic}: {msg.payload!r}", flush=True)
            return

        with self._lock:
            if event_id != self._pending_id:
                print(f"[cloud] ignored cmd for {event_id} (not waiting for it)", flush=True)
                return
            if self._decision is not None:
                print(f"[cloud] ignored duplicate cmd for {event_id}", flush=True)
                return
            if action not in ("allow", "deny"):
                print(f"[cloud] ignored unknown action {action!r}", flush=True)
                return
            self._decision = action
        print(f"[cloud] owner decision for {event_id}: {action}", flush=True)
        self._decided.set()

    # ---------- S3 ----------

    def upload_photo(self, event_id: str, photo: Path) -> str | None:
        """Upload the photo; return its S3 key, or None if every attempt failed."""
        key = f"events/{event_id}.jpg"
        for attempt in range(1 + self.upload_retries):
            try:
                self.s3.upload_file(
                    str(photo), self.bucket, key, ExtraArgs={"ContentType": "image/jpeg"}
                )
                print(f"[cloud] uploaded s3://{self.bucket}/{key}", flush=True)
                return key
            except Exception as exc:  # network / credential errors
                print(f"[cloud] upload attempt {attempt + 1} failed: {exc}", flush=True)
                time.sleep(1)
        return None

    def log_event(
        self,
        event_id: str,
        result: str,
        ts: int | None = None,
        photo_key: str | None = None,
        latch_opened: bool = False,
        *,
        latch_relocked: bool = False,
        **extra,
    ) -> None:
        """Write events/<event_id>.json. Failures are printed, never raised."""
        ts = int(ts or time.time())
        record = {
            "event_id": event_id,
            "ts": ts,
            "time": datetime.fromtimestamp(ts, TAIPEI).isoformat(timespec="seconds"),
            "result": result,
            "photo": photo_key,
            "latch_opened": latch_opened,
            "latch_relocked": latch_relocked,
            **extra,
        }
        try:
            self.s3.put_object(
                Bucket=self.bucket,
                Key=f"events/{event_id}.json",
                Body=json.dumps(record, ensure_ascii=False).encode("utf-8"),
                ContentType="application/json",
            )
            print(f"[cloud] logged {event_id}: {result}", flush=True)
        except Exception as exc:
            print(f"[cloud] log failed for {event_id}: {exc}", flush=True)

    # ---------- visitor flow ----------

    def handle_stranger(self, event_id: str, photo: Path, ts: int | None = None) -> str:
        """Upload, notify the owner, and block until allow / deny / timeout."""
        ts = int(ts or time.time())
        key = self.upload_photo(event_id, Path(photo))
        if key is None:
            return "upload_failed"

        # Mark as waiting BEFORE publishing so a fast reply cannot be missed.
        with self._lock:
            self._pending_id = event_id
            self._decision = None
            self._decided.clear()
        try:
            payload = json.dumps(
                {"event_id": event_id, "type": "stranger", "s3_key": key, "ts": ts}
            )
            info = self.client.publish(EVENT_TOPIC, payload, qos=1)
            try:
                info.wait_for_publish(timeout=10)
            except (RuntimeError, ValueError) as exc:
                print(f"[cloud] publish failed: {exc}", flush=True)
                return "publish_failed"
            if not info.is_published():
                print("[cloud] publish not acknowledged", flush=True)
                return "publish_failed"
            print(f"[cloud] published {EVENT_TOPIC} for {event_id}, waiting for owner", flush=True)

            if not self._decided.wait(timeout=self.decision_timeout):
                print(f"[cloud] no answer within {self.decision_timeout}s: timeout", flush=True)
                return "timeout"
            with self._lock:
                return self._decision
        finally:
            with self._lock:  # any later command for this event is ignored
                self._pending_id = None

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()

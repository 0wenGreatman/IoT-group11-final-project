"""Cloud side of the smart door, as seen from the Raspberry Pi.

One SmartDoorCloud object is created when the program starts. It keeps a single
MQTT connection to AWS IoT Core open and subscribes to `lock/cmd`.

Visitor flow, request_owner(event_id, photo) -- does NOT block:
  1. upload the photo to s3://<bucket>/events/<event_id>.jpg   (retried)
  2. remember the event as pending (deadline = now + DECISION_TIMEOUT)
  3. publish {"event_id", "type": "stranger", "s3_key", "ts", "deadline"} to `lock/event`
     -> IoT Rule -> Lambda smart-door-push -> LINE photo + Allow / Deny buttons.
     The buttons stop working a few seconds BEFORE this deadline, so any answer
     LINE accepts still reaches the Pi in time.
  Returns "sent", "cooldown", "upload_failed" or "publish_failed".

Several visitors can be pending at once, so the knock loop keeps running
(the owner can still come in while a visitor waits).

Decisions arrive later and are handed to on_decision(event_id, decision, info)
on a worker thread, one at a time:
  - `lock/cmd` with a pending event_id -> "allow" / "deny" (used once, then forgotten)
  - no answer before the deadline       -> "timeout"; the Pi also publishes
    {"event_id", "type": "timeout", "ts"} to `lock/event` so the owners get a LINE notice
Commands for unknown, finished or expired event_ids are ignored.

cancel_pending(): once the door has opened (owner face or an "allow"), the other
waiting visitors are dropped: no timeout notice, and the Pi publishes
{"event_id", "type": "superseded", "ts"} so the cloud closes those LINE buttons.

PUSH_COOLDOWN: after a LINE request is sent, another visitor knock within this
many seconds does not send a second request (saves the LINE message quota).

handle_stranger(event_id, photo) is the old blocking call, kept for tools/test_pi_cloud.py.

log_event(...) writes one JSON record per knock to events/<event_id>.json.

Credentials (both live outside git, see README.md):
  - MQTT: the three certificate files in <repo>/certs/ (AmazonRootCA1.pem,
    *-certificate.pem.crt, *-private.pem.key).
  - S3: boto3 uses the AWS profile named in <repo>/.env (AWS_PROFILE=smart-door).
    On the laptop that profile holds the smart-door-manager key,
    on the Pi it holds the smart-door-rpi key.
"""

import json
import queue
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
DECISION_TIMEOUT = 300  # seconds the owners have to answer on LINE
UPLOAD_RETRIES = 2      # extra attempts after the first upload failure
PUSH_COOLDOWN = 30      # seconds before another visitor knock sends a new LINE request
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
        push_cooldown: int = PUSH_COOLDOWN,
        on_decision=None,
    ) -> None:
        import boto3
        import paho.mqtt.client as mqtt

        self.bucket = bucket
        self.decision_timeout = decision_timeout
        self.upload_retries = upload_retries
        self.push_cooldown = push_cooldown
        self.on_decision = on_decision  # callable(event_id, decision, info)
        self.s3 = boto3.client("s3", region_name=region)

        certs_dir = Path(certs_dir)
        ca = certs_dir / "AmazonRootCA1.pem"
        cert = self._one(certs_dir, "*-certificate.pem.crt")
        key = self._one(certs_dir, "*-private.pem.key")

        self._lock = threading.Lock()
        self._pending = {}       # event_id -> {"deadline", "ts", "photo_key", "extra"}
        self._waiters = {}       # event_id -> [threading.Event, result]  (handle_stranger)
        self._last_push = 0.0
        self._decisions = queue.Queue()
        self._stop = threading.Event()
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

        threading.Thread(target=self._watch_timeouts, daemon=True).start()
        threading.Thread(target=self._run_decisions, daemon=True).start()

        if not self._connected.wait(timeout=15):
            print("[cloud] warning: not connected to IoT Core yet, will keep retrying", flush=True)

    # ---------- helpers ----------

    @staticmethod
    def _one(certs_dir: Path, pattern: str) -> str:
        matches = glob(str(certs_dir / pattern))
        if not matches:
            raise FileNotFoundError(f"No {pattern} in {certs_dir}")
        return matches[0]

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _publish(self, payload: dict) -> bool:
        info = self.client.publish(EVENT_TOPIC, json.dumps(payload), qos=1)
        try:
            info.wait_for_publish(timeout=10)
        except (RuntimeError, ValueError) as exc:
            print(f"[cloud] publish failed: {exc}", flush=True)
            return False
        if not info.is_published():
            print("[cloud] publish not acknowledged", flush=True)
            return False
        return True

    def _finish(self, event_id: str, decision: str, info: dict) -> None:
        """Hand a decision to handle_stranger() waiters and to on_decision()."""
        with self._lock:
            waiter = self._waiters.get(event_id)
        if waiter is not None:
            waiter[1] = decision
            waiter[0].set()
        if self.on_decision is not None:
            self._decisions.put((event_id, decision, info))

    # ---------- MQTT callbacks ----------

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
        if action not in ("allow", "deny"):
            print(f"[cloud] ignored unknown action {action!r}", flush=True)
            return

        with self._lock:
            info = self._pending.pop(event_id, None)  # used once
        if info is None:
            print(f"[cloud] ignored cmd for {event_id} (not pending)", flush=True)
            return
        print(f"[cloud] owner decision for {event_id}: {action}", flush=True)
        self._finish(event_id, action, info)

    # ---------- background threads ----------

    def _watch_timeouts(self) -> None:
        while not self._stop.wait(1):
            now = time.time()
            with self._lock:
                expired = [(eid, info) for eid, info in self._pending.items() if now >= info["deadline"]]
                for eid, _ in expired:
                    del self._pending[eid]
            for eid, info in expired:
                print(f"[cloud] no answer for {eid} within {self.decision_timeout}s: timeout", flush=True)
                if not self._publish({"event_id": eid, "type": "timeout", "ts": info["ts"]}):
                    print(f"[cloud] timeout notice for {eid} not sent", flush=True)
                self._finish(eid, "timeout", info)

    def _run_decisions(self) -> None:
        while not self._stop.is_set():
            try:
                event_id, decision, info = self._decisions.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.on_decision(event_id, decision, info)
            except Exception as exc:  # keep the worker alive
                print(f"[cloud] on_decision failed for {event_id}: {exc}", flush=True)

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

    def request_owner(self, event_id: str, photo: Path, ts: int | None = None, **extra) -> str:
        """Upload, notify the owners, remember as pending. Does not wait for the answer."""
        ts = int(ts or time.time())
        with self._lock:
            if time.time() - self._last_push < self.push_cooldown:
                print(f"[cloud] {event_id}: within {self.push_cooldown}s of the last request, not sent", flush=True)
                return "cooldown"

        key = self.upload_photo(event_id, Path(photo))
        if key is None:
            return "upload_failed"

        # Pending BEFORE publishing so a fast reply cannot be missed. The same
        # deadline goes to LINE, so the phone and the door agree on when it ends.
        deadline = int(time.time() + self.decision_timeout)
        with self._lock:
            self._pending[event_id] = {
                "deadline": deadline,
                "ts": ts,
                "photo_key": key,
                "extra": extra,
            }
        payload = {"event_id": event_id, "type": "stranger", "s3_key": key, "ts": ts, "deadline": deadline}
        if not self._publish(payload):
            with self._lock:
                self._pending.pop(event_id, None)
            return "publish_failed"
        with self._lock:
            self._last_push = time.time()
        print(f"[cloud] published {EVENT_TOPIC} for {event_id}, waiting for owners", flush=True)
        return "sent"

    def cancel_pending(self) -> list:
        """Drop every waiting visitor (the door just opened). Returns [(event_id, info), ...]."""
        with self._lock:
            cancelled = list(self._pending.items())
            self._pending.clear()
            waiters = [self._waiters.get(eid) for eid, _ in cancelled]
        for waiter in waiters:
            if waiter is not None:
                waiter[1] = "superseded"
                waiter[0].set()
        if cancelled:
            print(f"[cloud] door opened, cancelled {len(cancelled)} waiting request(s)", flush=True)

            def tell_cloud() -> None:
                for eid, info in cancelled:
                    if not self._publish({"event_id": eid, "type": "superseded", "ts": info["ts"]}):
                        print(f"[cloud] superseded notice for {eid} not sent", flush=True)

            threading.Thread(target=tell_cloud, daemon=True).start()
        return cancelled

    def handle_stranger(self, event_id: str, photo: Path, ts: int | None = None) -> str:
        """Blocking version: returns allow / deny / timeout or a request_owner() failure."""
        done = threading.Event()
        with self._lock:
            self._waiters[event_id] = [done, None]
        try:
            status = self.request_owner(event_id, photo, ts)
            if status != "sent":
                return status
            done.wait(timeout=self.decision_timeout + 10)
            with self._lock:
                return self._waiters[event_id][1] or "timeout"
        finally:
            with self._lock:
                self._waiters.pop(event_id, None)

    def close(self) -> None:
        self._stop.set()
        self.client.loop_stop()
        self.client.disconnect()

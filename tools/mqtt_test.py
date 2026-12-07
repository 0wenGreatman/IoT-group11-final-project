"""Laptop acts as a fake Raspberry Pi to test AWS IoT Core.

- connects with the smart-door-rpi device certificate (client ID smart-door-laptop)
- subscribes to lock/cmd and prints every command it receives
- publishes one test lock/event (a "stranger" at the door)

  python tools/mqtt_test.py

Needs the three certificate files in <repo>/certs/ (not committed to git):
  certs/AmazonRootCA1.pem
  certs/<id>-certificate.pem.crt
  certs/<id>-private.pem.key

pip install paho-mqtt
"""

import json
import ssl
import time
from glob import glob
from pathlib import Path

import paho.mqtt.client as mqtt

ENDPOINT = "a3npkb3yuszry2-ats.iot.ap-southeast-2.amazonaws.com"
CERTS = Path(__file__).resolve().parents[1] / "certs"
CA = str(CERTS / "AmazonRootCA1.pem")
CERT = glob(str(CERTS / "*-certificate.pem.crt"))[0]
KEY = glob(str(CERTS / "*-private.pem.key"))[0]


def on_connect(client, userdata, flags, reason_code, properties):
    print("connected:", reason_code)
    client.subscribe("lock/cmd")


def on_message(client, userdata, msg):
    print(f"收到 {msg.topic}: {msg.payload.decode()}")


c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smart-door-laptop")
c.tls_set(ca_certs=CA, certfile=CERT, keyfile=KEY, tls_version=ssl.PROTOCOL_TLSv1_2)
c.on_connect = on_connect
c.on_message = on_message
c.connect(ENDPOINT, 8883)
c.loop_start()

time.sleep(2)
c.publish("lock/event", json.dumps({
    "event_id": "test-1",
    "type": "stranger",
    "s3_key": "events/test.jpg",
    "ts": int(time.time()),
}))
print("已發佈 lock/event，按 Enter 結束")
input()
c.loop_stop()

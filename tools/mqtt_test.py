import json, ssl, time
import paho.mqtt.client as mqtt

ENDPOINT = "a3npkb3yuszry2-ats.iot.ap-southeast-2.amazonaws.com"
CA   = "certs/AmazonRootCA1.pem"
CERT = "certs/1b8da546a0ecd24098440d2ab94ccb9438a0bb3d739a3ac12b4cb7e12d056db6-certificate.pem.crt"   # 換成你的檔名
KEY  = "certs/1b8da546a0ecd24098440d2ab94ccb9438a0bb3d739a3ac12b4cb7e12d056db6-private.pem.key"       # 換成你的檔名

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
    "event_id": "test-1", "type": "stranger",
    "s3_key": "events/test.jpg", "ts": int(time.time())
}))
print("已發佈 lock/event，按 Enter 結束")
input()
c.loop_stop()
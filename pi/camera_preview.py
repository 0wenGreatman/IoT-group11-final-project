"""Serve the current Picamera2 image as an in-memory MJPEG preview."""

import logging
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Condition, Thread


PAGE = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>敲門門禁｜相機預覽</title>
<style>
  html { color-scheme: dark; }
  body { margin: 0; background: #111820; color: #ecf3f1; font: 1rem system-ui, sans-serif; }
  main { width: min(100% - 2rem, 64rem); margin: 1rem auto; }
  h1 { font-size: clamp(1.125rem, 3vw, 1.5rem); margin: 0 0 .75rem; }
  img { display: block; width: 100%; max-height: calc(100dvh - 5rem); aspect-ratio: 4 / 3;
        object-fit: contain; background: #0b1016; border-radius: .5rem; }
</style>
</head>
<body>
<main>
  <h1>敲門門禁相機預覽</h1>
  <img src="/video" alt="展示門前的即時相機畫面">
</main>
</body>
</html>
""".encode("utf-8")

LOGGER = logging.getLogger(__name__)
FRAME_INTERVAL = 0.125


class LatestFrame:
    def __init__(self) -> None:
        self.changed = Condition()
        self.frame = b""
        self.version = 0
        self.closed = False

    def publish(self, frame: bytes) -> None:
        with self.changed:
            self.frame = frame
            self.version += 1
            self.changed.notify_all()

    def frames(self):
        version = 0
        while True:
            with self.changed:
                ready = self.changed.wait_for(lambda: self.closed or self.version != version, timeout=10)
                if not ready or self.closed:
                    return
                frame, version = self.frame, self.version
            yield frame

    def close(self) -> None:
        with self.changed:
            self.closed = True
            self.changed.notify_all()


@contextmanager
def serve_preview(camera, host: str, port: int, overlay=None):
    """overlay: optional FaceOverlay; it gets each frame and draws its latest result on it."""
    import cv2

    latest = LatestFrame()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            path = self.path.partition("?")[0]
            if path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGE)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(PAGE)
            elif path == "/video":
                self.stream_video()
            else:
                self.send_error(404)

        def stream_video(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                for jpeg in latest.frames():
                    header = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
                    self.wfile.write(header.encode("ascii") + jpeg + b"\r\n")
            except (ConnectionError, TimeoutError):
                pass

    next_frame_at = 0.0

    def publish_frame(request) -> None:
        nonlocal next_frame_at
        now = time.monotonic()
        if now < next_frame_at:
            return
        next_frame_at = now + FRAME_INTERVAL
        try:
            frame = cv2.resize(request.make_array("main"), (640, 480), interpolation=cv2.INTER_AREA)
            if overlay is not None:  # detection runs on its own thread; this only draws
                overlay.submit(frame)
                overlay.draw(frame)
            encoded, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if encoded:
                latest.publish(jpeg.tobytes())
        except (OSError, RuntimeError, cv2.error) as exc:
            LOGGER.warning("Camera preview frame failed: %s", exc)
            next_frame_at = now + 1

    with ThreadingHTTPServer((host, port), Handler) as server:
        previous_callback = camera.post_callback
        camera.post_callback = publish_frame
        try:
            camera.start(show_preview=False)
            try:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
                thread.start()
                try:
                    yield server.server_address
                finally:
                    latest.close()
                    server.shutdown()
                    thread.join()
            finally:
                camera.stop()
        finally:
            camera.post_callback = previous_callback

"""Face boxes and owner similarity on the live camera preview.

camera_preview.publish_frame() runs on the camera's own thread, so it must stay
fast: it only calls submit(frame) and draw(frame). The face models run here on
a background thread, at a limited rate, on their own FaceModels instance:

  - YuNet face detection at most DETECT_HZ times a second, on a ~320 px copy
  - SFace owner comparison at most COMPARE_HZ times a second; in between, a box
    keeps the similarity of the nearest box from the last comparison

knock_capture pauses the overlay while a knock is being processed, so the
door flow never waits for it. Labels use OpenCV's built-in font (ASCII only).
"""

import threading
import time

if __package__:
    from .owner_face import FaceBox
else:
    from owner_face import FaceBox

DETECT_HZ = 5.0
COMPARE_HZ = 2.0
DETECT_WIDTH = 320
MAX_FACES = 3          # compare at most this many faces per round
STALE_SECONDS = 1.5    # hide boxes older than this (e.g. while paused)
MATCH_DISTANCE = 60    # px: a box keeps the last similarity of a box this close

GREEN = (80, 200, 80)      # owner        (BGR)
ORANGE = (40, 140, 242)    # visitor
GREY = (170, 170, 170)     # face, not compared yet


def label_for(box: FaceBox, threshold: float) -> tuple[str, tuple]:
    if box.similarity is None:
        return f"Face  det {box.det_score:.2f}", GREY
    if box.similarity >= threshold:
        return f"Owner {box.similarity:.2f} >= {threshold:.2f}", GREEN
    return f"Visitor {box.similarity:.2f} < {threshold:.2f}", ORANGE


def draw_overlay(frame, boxes, threshold: float, info: str | None = None):
    """Draw boxes, labels and an info line on frame (in place). Returns frame."""
    import cv2

    height, width = frame.shape[:2]
    font = cv2.FONT_HERSHEY_SIMPLEX
    for box in boxes:
        text, color = label_for(box, threshold)
        x1, y1 = max(0, box.x), max(0, box.y)
        x2, y2 = min(width - 1, box.x + box.w), min(height - 1, box.y + box.h)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2, cv2.LINE_AA)
        (tw, th), base = cv2.getTextSize(text, font, 0.55, 1)
        ty = y1 - 8 if y1 - th - 12 > 0 else min(height - 4, y2 + th + 8)
        cv2.rectangle(frame, (x1, ty - th - 6), (min(width - 1, x1 + tw + 8), ty + base - 2), color, -1)
        cv2.putText(frame, text, (x1 + 4, ty - 2), font, 0.55, (20, 20, 20), 1, cv2.LINE_AA)
    if info:
        cv2.putText(frame, info, (10, height - 12), font, 0.5, (235, 235, 235), 1, cv2.LINE_AA)
    return frame


class FaceOverlay:
    def __init__(self, models, references, threshold: float,
                 detect_hz: float = DETECT_HZ, compare_hz: float = COMPARE_HZ) -> None:
        self.models = models
        self.references = references
        self.threshold = threshold
        self.detect_every = 1.0 / detect_hz
        self.compare_every = 1.0 / compare_hz

        self._lock = threading.Lock()
        self._new_frame = threading.Event()
        self._running = threading.Event()   # cleared = paused
        self._running.set()
        self._stop = threading.Event()
        self._frame = None
        self._boxes: list[FaceBox] = []
        self._boxes_at = 0.0
        self._rate = 0.0
        self._last_round = 0.0
        threading.Thread(target=self._run, daemon=True).start()

    # ---------- called from the camera thread: must be quick ----------

    def submit(self, frame) -> None:
        if not self._running.is_set():
            return
        with self._lock:
            self._frame = frame.copy()  # draw() writes on the caller's frame afterwards
        self._new_frame.set()

    def draw(self, frame):
        with self._lock:
            fresh = time.monotonic() - self._boxes_at < STALE_SECONDS
            boxes = list(self._boxes) if fresh else []
            rate = self._rate
        state = "paused" if not self._running.is_set() else f"overlay {rate:.1f}/s"
        return draw_overlay(frame, boxes, self.threshold, state)

    # ---------- knock_capture ----------

    def pause(self) -> None:
        self._running.clear()

    def resume(self) -> None:
        self._last_round = 0.0
        self._running.set()

    def close(self) -> None:
        self._stop.set()
        self._running.set()
        self._new_frame.set()

    # ---------- background thread ----------

    def _run(self) -> None:
        last_detect = last_compare = 0.0
        while not self._stop.is_set():
            self._running.wait()
            if not self._new_frame.wait(timeout=1) or self._stop.is_set():
                continue
            wait = self.detect_every - (time.monotonic() - last_detect)
            if wait > 0:
                time.sleep(wait)
            if not self._running.is_set():
                continue
            with self._lock:
                frame, self._frame = self._frame, None
                self._new_frame.clear()
            if frame is None:
                continue

            started = time.monotonic()
            try:
                rows = self.models.detect_rows(frame, DETECT_WIDTH)[:MAX_FACES]
                compare = started - last_compare >= self.compare_every
                boxes = []
                for row in rows:
                    x, y, w, h = (int(round(v)) for v in row[:4])
                    sim = self.models.similarity(frame, row, self.references) if compare else None
                    boxes.append(FaceBox(x, y, w, h, float(row[14]), sim))
                if compare:
                    last_compare = started
                else:
                    boxes = [self._carry_similarity(b) for b in boxes]
            except Exception as exc:  # never let the overlay take the preview down
                print(f"[OVERLAY] detection failed: {exc}", flush=True)
                boxes = []
            last_detect = started
            now = time.monotonic()
            with self._lock:
                self._boxes = boxes
                self._boxes_at = now
                if self._last_round:  # detection rounds per second, smoothed
                    self._rate = 0.8 * self._rate + 0.2 / max(1e-3, now - self._last_round)
                self._last_round = now

    def _carry_similarity(self, box: FaceBox) -> FaceBox:
        """Reuse the similarity of the nearest box from the previous round, if close enough."""
        cx, cy = box.x + box.w / 2, box.y + box.h / 2
        best, best_d = None, MATCH_DISTANCE
        for old in self._boxes:
            if old.similarity is None:
                continue
            d = ((old.x + old.w / 2 - cx) ** 2 + (old.y + old.h / 2 - cy) ** 2) ** 0.5
            if d < best_d:
                best, best_d = old, d
        if best is None:
            return box
        return FaceBox(box.x, box.y, box.w, box.h, box.det_score, best.similarity)

"""Door hardware used by knock_capture.py: the I2C LCD1602 and the latch servo.

show() prints every message, and also writes it to the LCD when an I2C
address is given.

unlock_then_relock() is a placeholder until the SG90 latch is wired:
fill in _open_latch() / _close_latch() with the servo code and keep the
rest unchanged.
"""

import time

if __package__:
    from .lcd_driver import LCD
else:
    from lcd_driver import LCD

RELOCK_SECONDS = 8  # how long the latch stays open

LCD_MESSAGES = {
    "ready": ("READY", "KNOCK TO START"),
    "searching": ("LOOK AT CAMERA", "CAPTURING"),
    "owner": ("ACCESS GRANTED", "PLEASE ENTER"),
    "visitor": ("VISITOR WAITING", "PLEASE WAIT"),
    "denied": ("NICE TRY", "ACCESS DENIED"),
    "no_face": ("PLEASE RETRY", "FACE THE CAMERA"),
    "unknown": ("PLEASE RETRY", "ONE FACE ONLY"),
    "error": ("PLEASE RETRY", "CAPTURE FAILED"),
}


class DoorIO:
    def __init__(self, lcd_address: int | None = None, relock_seconds: int = RELOCK_SECONDS) -> None:
        self.relock_seconds = relock_seconds
        self.lcd = None
        if lcd_address is not None:
            self.lcd = LCD(pi_rev=2, i2c_addr=lcd_address, backlight=True)

    # ---------- LCD ----------

    def show(self, line1: str, line2: str = "") -> None:
        print(f"[LCD] {line1} / {line2}", flush=True)
        if self.lcd is not None:
            try:
                self.lcd.message(line1, 1)
                self.lcd.message(line2, 2)
            except OSError as exc:
                print(f"[LCD] write failed: {exc}", flush=True)

    def show_status(self, status: str) -> None:
        self.show(*LCD_MESSAGES[status])

    # ---------- latch ----------

    def _open_latch(self) -> None:
        # TODO(A): turn the SG90 to the open angle
        print("[LATCH] open", flush=True)

    def _close_latch(self) -> None:
        # TODO(A): turn the SG90 back to the locked angle
        print("[LATCH] locked", flush=True)

    def unlock_then_relock(self) -> None:
        self._open_latch()
        try:
            time.sleep(self.relock_seconds)
        finally:
            self._close_latch()

    def close(self) -> None:
        if self.lcd is not None:
            self.lcd.bus.close()

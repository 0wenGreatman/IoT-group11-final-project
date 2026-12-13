"""I2C LCD1602 and optional 28BYJ-48 latch for the door model."""

import threading
import time
from contextlib import ExitStack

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
    "latch_error": ("LATCH ERROR", "CHECK BOLT"),
}


class LatchMotionError(RuntimeError):
    def __init__(
        self, message: str, *, stage: str, opened: bool = False, relocked: bool = False
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.opened = opened
        self.relocked = relocked


class DoorIO:
    def __init__(
        self, lcd_address: int | None = None, relock_seconds: int = RELOCK_SECONDS, *, stepper: bool = False
    ) -> None:
        self.relock_seconds = relock_seconds
        self.lcd = None
        self._motor = None
        self._latch = threading.Lock()  # the knock loop and the decision worker share the latch
        self._motor_faulted = False
        with ExitStack() as devices:
            if lcd_address is not None:
                self.lcd = LCD(pi_rev=2, i2c_addr=lcd_address, backlight=True)
                devices.callback(self.lcd.bus.close)
            if stepper:
                if __package__:
                    from . import stepper_test
                else:
                    import stepper_test

                self._motor = stepper_test
                for coil in self._motor.coils:
                    devices.callback(coil.close)
            self._devices = devices.pop_all()

    # ---------- LCD ----------

    def show(self, line1: str, line2: str = "") -> None:
        print(f"[LCD] {line1} / {line2}", flush=True)
        if self.lcd is not None:
            try:
                self.lcd.message(line1, 1)
                self.lcd.message(line2, 2)
            except OSError as exc:
                print(f"[LCD] write failed: {exc}", flush=True)

    # Statuses that may replace ACCESS GRANTED while the latch is open.
    LATCH_STATUSES = {"owner", "latch_error"}

    def show_status(self, status: str) -> None:
        if self._latch.locked() and status not in self.LATCH_STATUSES:
            print(f"[LCD] kept ACCESS GRANTED while the latch is open (skipped {status})", flush=True)
            return
        self.show(*LCD_MESSAGES[status])

    # ---------- latch ----------

    def unlock_then_relock(self, on_open=None) -> bool:
        """One latch cycle at a time (the knock loop and the decision worker share it).

        on_open() runs once, right after the bolt has moved out (or the simulated
        open), and never when the open step fails.
        """
        with self._latch:
            return self._unlock_then_relock(on_open)

    @staticmethod
    def _notify_open(on_open) -> None:
        if on_open is None:
            return
        try:
            on_open()
        except Exception as exc:  # a callback problem is not a motor problem
            print(f"[LATCH] on_open callback failed: {exc}", flush=True)

    def _unlock_then_relock(self, on_open=None) -> bool:
        """Return True when both step commands finish, or False in simulation."""
        if self._motor is None:
            print("[LATCH] simulated open", flush=True)
            self._notify_open(on_open)
            try:
                time.sleep(self.relock_seconds)
            finally:
                print("[LATCH] simulated close", flush=True)
            return False

        if self._motor_faulted:
            raise LatchMotionError("Check the bolt position before restarting", stage="interlock")

        motor = self._motor
        travel = motor.STEPS_PER_REV // 2
        self._motor_faulted = True
        opened = False
        relocked = False
        stage = "open"
        motion_error = None
        release_error = None
        try:
            motor.step(-travel)
            opened = True
            stage = "hold"
            try:
                print("[LATCH] open travel complete", flush=True)
                self._notify_open(on_open)
                time.sleep(self.relock_seconds)
            finally:
                motor.step(travel)
                relocked = True
                print("[LATCH] close travel complete", flush=True)
        except Exception as exc:
            if opened and not relocked:
                stage = "relock"
            motion_error = exc
        finally:
            try:
                motor.release()
            except Exception as exc:
                release_error = exc

        if motion_error is not None:
            message = f"Stepper {stage} failed: {motion_error}"
            if release_error is not None:
                message += f"; coil release also failed: {release_error}"
            raise LatchMotionError(message, stage=stage, opened=opened, relocked=relocked) from motion_error
        if release_error is not None:
            raise LatchMotionError(
                f"Stepper coil release failed: {release_error}", stage="release", opened=opened, relocked=relocked
            ) from release_error

        self._motor_faulted = False
        return True

    def close(self) -> None:
        self._devices.close()

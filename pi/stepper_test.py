"""28BYJ-48 + ULN2003 test script for Raspberry Pi.

Wiring (ULN2003 board -> Raspberry Pi):
  IN1 -> GPIO17 (pin 11)
  IN2 -> GPIO18 (pin 12)
  IN3 -> GPIO27 (pin 13)
  IN4 -> GPIO22 (pin 15)
  +   -> 5V     (pin 2)
  -   -> GND    (pin 6)

Run:  python3 stepper_test.py
"""
from time import sleep
from gpiozero import OutputDevice

PINS = [17, 18, 27, 22]          # IN1, IN2, IN3, IN4
STEPS_PER_REV = 4096             # half-step mode, about one full turn
DELAY = 0.002                    # seconds between steps; raise it if the motor only buzzes

# Half-step sequence (8 states)
SEQ = [
    [1, 0, 0, 0],
    [1, 1, 0, 0],
    [0, 1, 0, 0],
    [0, 1, 1, 0],
    [0, 0, 1, 0],
    [0, 0, 1, 1],
    [0, 0, 0, 1],
    [1, 0, 0, 1],
]

coils = [OutputDevice(p) for p in PINS]


def step(n, delay=DELAY):
    """Turn n steps. Positive n = one direction, negative = the other."""
    order = SEQ if n > 0 else SEQ[::-1]
    for i in range(abs(n)):
        for coil, val in zip(coils, order[i % 8]):
            coil.value = val
        sleep(delay)


def release():
    """Switch all coils off so the motor and driver don't heat up."""
    for coil in coils:
        coil.off()


if __name__ == "__main__":
    try:
        print("Forward half a turn")
        step(STEPS_PER_REV // 2)
        sleep(0.5)
        print("Back half a turn")
        step(-STEPS_PER_REV // 2)
        print("Done")
    finally:
        release()
"""28BYJ-48 + ULN2003 test script for Raspberry Pi.

ULN2003 wiring
  IN1 -> Pi GPIO22 (physical pin 15)
  IN2 -> Pi GPIO23 (physical pin 16)
  IN3 -> Pi GPIO24 (physical pin 18)
  IN4 -> Pi GPIO25 (physical pin 22)
  GND/- -> External supply negative and Pi GND (physical pin 14)
  VCC/+ -> External 5 V supply positive

Run:  python3 stepper_test.py
"""
from time import sleep
from gpiozero import OutputDevice

PINS = [22, 23, 24, 25]          # BCM GPIO numbers in IN1, IN2, IN3, IN4 order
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

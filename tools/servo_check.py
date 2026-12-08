"""
(Deprecated)
Check a powered SG90 on the bench with a small movement and return.
"""

import argparse
import time


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", type=int, default=18, help="BCM signal pin (default: 18)")
    parser.add_argument("--step", action="store_true", help="Wait for Enter after each movement")
    parser.add_argument("--turn", type=float, default=0.35,
                        help="Target position from -1 to 1 (default: 0.35)")
    args = parser.parse_args()
    if not -1.0 <= args.turn <= 1.0:
        parser.error("--turn must be between -1 and 1")

    from gpiozero import Servo

    try:
        with Servo(args.pin, initial_value=None) as servo:
            for position, label, prompt in (
                (0.0, "Center", "Mark the starting position, then press Enter to turn: "),
                (args.turn, "Target", "Check the target position, then press Enter to return: "),
                (0.0, "Return to center", "Compare with your starting mark, then press Enter to finish: "),
            ):
                servo.value = position
                print(f"{label}: PWM position {position:.2f}", flush=True)
                time.sleep(1.0)
                if args.step:
                    input(prompt)
            servo.detach()
    except (EOFError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    main()

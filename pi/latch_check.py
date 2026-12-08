"""Check the demonstration latch with one open-and-close cycle."""

import argparse
from time import sleep


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from-open", action="store_true",
        help="Advance the retracted bolt to the closed starting position first",
    )
    args = parser.parse_args()

    if __package__:
        from . import stepper_test as motor
    else:
        import stepper_test as motor

    travel = motor.STEPS_PER_REV // 2
    try:
        if args.from_open:
            input("With the bolt fully retracted and the door aligned, press Enter to seat the bolt: ")
            print("Setting the closed starting position", flush=True)
            motor.step(travel)

        input("With the bolt seated in the keeper, press Enter to start the test: ")
        print("Opening: retracting the bolt", flush=True)
        motor.step(-travel)
        try:
            print("Check that the bolt has cleared the keeper (3 seconds)", flush=True)
            sleep(3)
        finally:
            print("Closing: extending the bolt", flush=True)
            motor.step(travel)
        print("Cycle finished. Check that the bolt is seated in the keeper.", flush=True)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        try:
            motor.release()
        finally:
            for coil in motor.coils:
                coil.close()


if __name__ == "__main__":
    main()

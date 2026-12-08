"""Capture one JPEG on a Raspberry Pi through Picamera2."""

import argparse
from pathlib import Path


def capture_photo(output: Path) -> None:
    from picamera2 import Picamera2

    camera = Picamera2()
    try:
        camera.start_and_capture_file(str(output), delay=2, show_preview=False)
    finally:
        camera.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path to a .jpg or .jpeg file")
    output = parser.parse_args().output
    if output.suffix.lower() not in {".jpg", ".jpeg"}:
        parser.error("output must end in .jpg or .jpeg")

    try:
        capture_photo(output)
    except ModuleNotFoundError as exc:
        if exc.name != "picamera2":
            raise
        parser.exit(1, "Picamera2 is missing. Install python3-picamera2 on Raspberry Pi OS.\n")
    print(f"Saved {output.resolve()}")


if __name__ == "__main__":
    main()

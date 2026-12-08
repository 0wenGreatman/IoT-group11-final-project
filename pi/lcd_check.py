"""Show the door model's status messages on the I2C LCD1602."""

import argparse
import time
from contextlib import contextmanager

if __package__:
    from .door_io import LCD_MESSAGES
    from .lcd_driver import LCD
else:
    from door_io import LCD_MESSAGES
    from lcd_driver import LCD


@contextmanager
def open_lcd(address: int):
    lcd = LCD(pi_rev=2, i2c_addr=address, backlight=True)
    try:
        yield lcd
    finally:
        lcd.bus.close()


def show_status(lcd, status: str) -> tuple[str, str]:
    line1, line2 = LCD_MESSAGES[status]
    lcd.message(line1, 1)
    lcd.message(line2, 2)
    return line1, line2


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True, type=lambda value: int(value, 0),
                        help="LCD I2C address from i2cdetect, for example 0x27")
    args = parser.parse_args()
    if not 0x08 <= args.address <= 0x77:
        parser.error("Choose a device address from the I2C scan")

    try:
        with open_lcd(args.address) as lcd:
            for status in ("searching", "owner", "visitor", "denied", "no_face", "unknown", "error", "ready"):
                line1, line2 = show_status(lcd, status)
                print(f"{line1} / {line2}", flush=True)
                time.sleep(3)
    except ModuleNotFoundError as exc:
        if exc.name != "smbus2":
            raise
        parser.exit(1, "Install python3-smbus2 on Raspberry Pi OS.\n")
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        parser.exit(1, f"I2C LCD error at 0x{args.address:02x}: {exc}\n")


if __name__ == "__main__":
    main()

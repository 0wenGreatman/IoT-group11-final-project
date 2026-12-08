"""Show the door model's status messages on the I2C LCD1602."""

import argparse
import time


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True, type=lambda value: int(value, 0),
                        help="LCD I2C address from i2cdetect, for example 0x27")
    args = parser.parse_args()
    if not 0x08 <= args.address <= 0x77:
        parser.error("Choose a device address from the I2C scan")

    try:
        from lcd_driver import LCD
    except ModuleNotFoundError as exc:
        if exc.name == "lcd_driver":
            parser.exit(1, "Copy the Unit 4 lcd_driver.py into this directory.\n")
        if exc.name == "smbus2":
            parser.exit(1, "Install python3-smbus2 on Raspberry Pi OS.\n")
        raise

    try:
        lcd = LCD(pi_rev=2, i2c_addr=args.address, backlight=True)
        try:
            for line1, line2 in (
                ("ACCESS GRANTED", "PLEASE ENTER"),
                ("VISITOR WAITING", "PLEASE WAIT"),
                ("NICE TRY", "ACCESS DENIED"),
                ("READY", "KNOCK TO START"),
            ):
                lcd.message(line1, 1)
                lcd.message(line2, 2)
                print(f"{line1} / {line2}", flush=True)
                time.sleep(3)
        finally:
            lcd.bus.close()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        parser.exit(1, f"I2C LCD error at 0x{args.address:02x}: {exc}\n")


if __name__ == "__main__":
    main()

# The wearable's pins for the ADS1292R, the OLED and a second button, and a live ECG screen

- **Date:** 2026-12-04
- **Type:** hardware
- **Module:** M2 firmware
- **Commits:** pending

## What changed
- The wearable was rewired on an ESP32-S3-N16R8 with the ADS1292R ECG module in place of the AD8232. The menuconfig defaults in `firmware/wearable/main/Kconfig.projbuild` follow the new wiring:

  | Signal | Old GPIO | New GPIO |
  |---|---|---|
  | OLED SDA | 9 | 5 |
  | OLED SCL | 3 | 4 |
  | SW1, alert button (to GND) | 21 | 2 |
  | SW2, change-screen button (to GND) | — | 1 |
  | ADS1292R PWDN/RESET | — | 13 |
  | ADS1292R START | — | 12 |
  | ADS1292R DRDY | — | 11 |
  | ADS1292R CS | — | 10 |
  | ADS1292R MOSI / MISO / SCK | — | 9 / 8 / 18 |
  | ADS1292R GPIO1 / GPIO2 | — | 17 / 16 |
  | ADS1292R CLK | — | 15 |
  | AD8232 OUTPUT, LO+, LO−, SDN | 2, 15, 38, 5 | removed |

- The AD8232 options (`WEARABLE_ECG_*_GPIO`) are replaced by an **ADS1292R ECG front end (SPI)** submenu: `WEARABLE_ADS_*_GPIO`, `WEARABLE_ADS_ECG_CHANNEL` (default 2) and `WEARABLE_ADS_SPI_HZ` (1–4 MHz, default 2 MHz).
- **ADS1292R driver** (`main/ecg.c`): 512 kHz clock on GPIO 15, ID check, 500 SPS at gain 6, RDATAC reads on each DRDY falling edge. The other channel is powered down. Samples feed the ECG screen only; nothing is published yet (Iteration 5).
- New option `WEARABLE_SCREEN_BUTTON_GPIO`. **SW2 switches between the status screen and a live ECG screen** (`main/screens.c`) in any connection state. `display.c` keeps the last status screen, so the network code updates it in the background. The ECG screen shows about 3 s of trace, baseline removed and 50 Hz averaged out, with `LEADS OFF` or `SENSOR NOT FOUND`. An SW1 press and the BLE passkey switch back to the status screen.
- Each button logs a warning if it reads pressed at start-up.
- New choice **OLED controller** (`WEARABLE_OLED_SH1106`, the default, or `WEARABLE_OLED_SSD1306`). The pin sheet calls the module an SSD1306, but it carries an SH1106: with ESP-IDF's SSD1306 driver the I²C writes succeeded and the screen showed only noise, because the SH1106 has no horizontal addressing mode. The SSD1306 path uses ESP-IDF's built-in `esp_lcd_new_panel_ssd1306()`.
- Button debounce is 30 ms (was 50 ms).
- The wearable README's Hardware section lists the new pins.

## Why
The ADS1292 is the front end the product needs (`scope.md`); the AD8232 was for testing only. GPIO 3 (old OLED SCL) is a strapping pin, so the OLED moved off it.

The pin sheet lists the ADS1292R CLK as an input (internal oscillator), but the module ties CLKSEL low: without an external clock the chip neither converted nor answered on SPI. GPIO 15 is therefore an output.

## Evidence
- `idf.py build` with ESP-IDF 6.1 succeeds; `sdkconfig` picks up the new defaults.
- On the bench (serial logs read in the session, not saved): a temporary I²C scanner (not committed) found the OLED at `0x3C` on SDA 5 / SCL 4, and nothing with the pins swapped. The first boot after flashing failed one I²C write in `display_init()` and restarted; later boots did not. With the SSD1306 driver the screen showed noise; with the SH1106 driver the wearable booted and drew its QR code on the screen.

- ADS1292R, with a temporary diagnostic (not committed): on its own clock, no DRDY edges in 200 ms and the ID read `00` in all SPI modes. With the ESP driving 512 kHz on GPIO 15, 95 DRDY edges in 200 ms and the ID read `0x73` in mode 1.
- With the firmware: `Found ADS1292R (ID 0x73)`, then 4952 samples in 10 s with 0 bad frames.
- Both buttons read low (pressed) with nobody touching them, in the diagnostic and in the firmware's start-up check. This is a wiring fault, still to be fixed.

Not checked on hardware: either button press (blocked by the wiring fault), the ECG screen itself, and a trace or leads-off with electrodes attached. With no electrodes the lead-off comparators flip from sample to sample; the flag is held for 250 ms.

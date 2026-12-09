# Real ECG in alerts on the rewired ADS1292R board

- **Date:** 2026-12-09
- **Type:** firmware
- **Module:** M2 firmware
- **Commits:** pending

## What changed
- `feat/wearable-ads1292r-pins` (2026-12-04) had been started from `main` before PR #26, so the rewired board still sent the synthetic alert trace. This branch merges `main` into it. PR #26's design is kept: the front-end interface, the always-on sampler, the 10 s real-ECG alert, the on-device 1D-CNN and the OLED pages. The 2026-12-04 hardware is kept on top of it:
  - **Pins** (`Kconfig.projbuild`): OLED SDA 5 / SCL 4, SW1 alert on GPIO 2, SW2 on GPIO 1 as the menu button (next OLED page), ADS1292 SCLK 18, DIN 9, DOUT 8, CS 10, DRDY 11, START 12, PWDN 13.
  - **Clock:** new `WEARABLE_ECG_CLK_GPIO` (default 15, -1 for none). The module ties CLKSEL low, so `ecg_ads1292.c` drives 512 kHz from LEDC on the APB clock. Checked again: with no clock the ID reads 0x00.
  - **Channel:** new `WEARABLE_ECG_CHANNEL` (default 2). The driver sets CH1SET/CH2SET, RLD_SENS and LOFF_SENS for that channel and reads its code and lead-off bits; `ecg_convert.c` gains `ads1292_ch2_leads_off()`.
  - **Leads-off hold:** the flag changes only after 250 ms (125 samples) in the new state, because with no electrodes the comparators flip from sample to sample.
  - **OLED controller** choice (SH1106 default, SSD1306) and the 30 ms button debounce.
  - `ecg.c` and `screens.c` (the 2026-12-04 driver and ECG screen) are removed; the sampler and page 1 of the OLED replace them.
- **Reader task** in `ecg_ads1292.c`: each DRDY frame is read, converted and queued by a task pinned to core 1 at priority 22, and `read()` takes samples from a 1 s queue. Before, the sampler (priority 6) read the chip itself and lost about 800 frames a minute: a stall of up to 935 ms while Wi-Fi, SNTP and TLS connected, about 230 ms every 10 s while Wi-Fi retried, and 8 ms each time it printed its rate log. The old lost counter saw only 41 of those 800, because the DRDY semaphore stops counting at 8; the ISR now counts every edge, and lost = edges − queued samples.
- **PSRAM** (`sdkconfig.defaults`): the 8 MB octal PSRAM is on, with allocations over 4 KB placed there. Without it every 10 s alert failed with `Cannot build the alert payload` (about 50 KB needed, 20 KB free).
- TC-W07 gains the channel-2 lead-off bits.
- **ECG page in mV:** under the trace, page 1 of the OLED shows the newest sample in mV at the electrodes (`+0.85 MV`, `-- MV` with leads off) and, on the right, the height the trace is scaled to (`2.1 MV`). The trace is 8 rows shorter to make room, so the readout never covers an R peak.
- **Sample rates, for the record:** the sampler, the alerts and the coming stream stay at 500 SPS (D-1). The on-device model needs 128 Hz in mV, its own R-peak detector, and the next beat before it can classify the current one (the model owners' README, kept in `firmware/wearable/model/README.md`). `ecg_beats.c` does all three from the 500 SPS samples, so nothing at 128 Hz leaves the device.

## Evidence
- Bench, ESP32-S3-N16R8 with the ADS1292R (ID 0x73) on the fixed gateway: `ADS1292: 30000 samples in 60.000 s = 500.00 SPS; 0 with leads off; 0 lost`, including the minute in which Wi-Fi, SNTP and MQTT connected. Model alerts published as `5000 samples at 500 Hz, 13671 B`.
- Host tests: `pytest firmware/wearable/tools`: 41 passed, 2 skipped (MIT-BIH data not present).

## Open
- On the bench the model reports 20 % S beats and a mean heart rate of 200–250 bpm, so it raises an S alert every minute. The rate is now exact, so this points at the signal (electrode placement, or no subject), not at timing. Check with electrodes on a person before relying on model alerts.
- Not yet confirmed on the dashboard that the 13.7 KB alerts arrive through the gateway and EMQX.
- ECG on request (Iteration 5 slices 1 and 3–6) is not built.

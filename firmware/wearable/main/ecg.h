#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#define ECG_FS_HZ 500
#define ECG_SAMPLES_PER_COLUMN 12 /* one OLED column = 24 ms, so 128 columns = about 3 s */
#define ECG_COUNTS_PER_MV 20800   /* gain 6, VREF 2.42 V: 1 LSB = 48 nV */

typedef enum {
    ECG_STATE_STARTING,
    ECG_STATE_RUNNING,
    ECG_STATE_NOT_FOUND, /* the ADS1292R did not return a known device ID */
} ecg_state_t;

/* Powers up the ADS1292R, checks its ID, configures 500 SPS and starts continuous reads on DRDY.
 * The GPIO ISR service must already be installed. Returns an error if the chip is not found;
 * ecg_state() then reports ECG_STATE_NOT_FOUND. */
esp_err_t ecg_start(void);

ecg_state_t ecg_state(void);
uint8_t ecg_device_id(void);

/* Copies the most recent display columns, oldest first: the min and max of the filtered signal
 * (baseline removed, 50 Hz boxcar) over ECG_SAMPLES_PER_COLUMN samples each. Returns how many
 * columns were copied. */
size_t ecg_snapshot(int32_t *lo, int32_t *hi, size_t max_columns, bool *leads_off);

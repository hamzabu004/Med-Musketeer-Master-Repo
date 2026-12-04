/* SW2 cycles the OLED between the status screen and the live ECG screen. It works in every
 * connection state, because the status screen is kept by display.c and the ECG comes straight
 * from the ADS1292R. */
#include <stdbool.h>

#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "display.h"
#include "ecg.h"
#include "screens.h"

static const char *TAG = "screens";

#define POLL_MS 10
#define DEBOUNCE_MS 30
#define ECG_REDRAW_MS 100

static int32_t ecg_lo[128];
static int32_t ecg_hi[128];

static void draw_ecg(void)
{
    switch (ecg_state()) {
    case ECG_STATE_NOT_FOUND:
        display_show_ecg(NULL, NULL, 0, 0, "LIVE ECG", "SENSOR NOT FOUND", "CHECK ADS1292R");
        return;
    case ECG_STATE_STARTING:
        display_show_ecg(NULL, NULL, 0, 0, "LIVE ECG", "STARTING...", "");
        return;
    case ECG_STATE_RUNNING:
        break;
    }
    bool leads_off = false;
    size_t n = ecg_snapshot(ecg_lo, ecg_hi, 128, &leads_off);
    if (n == 0) {
        display_show_ecg(NULL, NULL, 0, 0, "LIVE ECG", "WAITING FOR DATA", "");
        return;
    }
    display_show_ecg(ecg_lo, ecg_hi, n, ECG_COUNTS_PER_MV, "LIVE ECG", leads_off ? "LEADS OFF" : "", "");
}

static void screens_task(void *arg)
{
    (void)arg;
    int low_ms = 0;
    bool handled = true; /* act only after SW2 has been seen released once */
    TickType_t last_redraw = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(POLL_MS));
        if (gpio_get_level(CONFIG_WEARABLE_SCREEN_BUTTON_GPIO) == 0) {
            low_ms += POLL_MS;
            if (low_ms >= DEBOUNCE_MS && !handled) { /* one switch per press */
                handled = true;
                const display_screen_t next = display_get_screen() == DISPLAY_SCREEN_STATUS
                                                  ? DISPLAY_SCREEN_ECG
                                                  : DISPLAY_SCREEN_STATUS;
                ESP_LOGI(TAG, "SW2: %s screen", next == DISPLAY_SCREEN_ECG ? "ECG" : "status");
                display_set_screen(next);
                if (next == DISPLAY_SCREEN_ECG) {
                    draw_ecg();
                    last_redraw = xTaskGetTickCount();
                }
            }
        } else {
            low_ms = 0;
            handled = false;
        }

        if (display_get_screen() == DISPLAY_SCREEN_ECG &&
            xTaskGetTickCount() - last_redraw >= pdMS_TO_TICKS(ECG_REDRAW_MS)) {
            draw_ecg();
            last_redraw = xTaskGetTickCount();
        }
    }
}

void screens_start(void)
{
    const gpio_config_t button = {
        .pin_bit_mask = 1ULL << CONFIG_WEARABLE_SCREEN_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&button));
    vTaskDelay(pdMS_TO_TICKS(5));
    if (gpio_get_level(CONFIG_WEARABLE_SCREEN_BUTTON_GPIO) == 0) {
        ESP_LOGW(TAG, "SW2 (GPIO %d) reads pressed at start-up; check its wiring",
                 CONFIG_WEARABLE_SCREEN_BUTTON_GPIO);
    }
    xTaskCreate(screens_task, "screens", 3072, NULL, 4, NULL);
}

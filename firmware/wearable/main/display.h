#pragma once

#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "qrcode.h"

esp_err_t display_init(void);
void display_show_text(const char *line1, const char *line2, const char *line3,
                       const char *line4, const char *line5, const char *line6);
void display_show_qr(esp_qrcode_handle_t qr);

typedef enum {
    DISPLAY_SCREEN_STATUS, /* connection status, QR code, alert results */
    DISPLAY_SCREEN_ECG,    /* live ECG trace */
} display_screen_t;

/* display_show_text and display_show_qr always update the status screen, but they reach the panel
 * only while it is the current screen. Switching back to it redraws the last one. */
void display_set_screen(display_screen_t screen);
display_screen_t display_get_screen(void);

/* Draws the ECG screen if it is current: a title line, then n columns of min/max values (newest on
 * the right) auto-scaled to at least min_span. With n == 0, note1 and note2 are shown in the middle
 * instead; otherwise note1 is shown at the right of the title line. */
void display_show_ecg(const int32_t *lo, const int32_t *hi, size_t n, int32_t min_span,
                      const char *title, const char *note1, const char *note2);

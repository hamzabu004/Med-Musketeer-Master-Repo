/* ADS1292R driver: register setup, then RDATAC reads on every DRDY falling edge.
 * ECG is on the channel set by CONFIG_WEARABLE_ADS_ECG_CHANNEL; the other channel is powered down.
 * The samples feed the live ECG screen only; nothing is published yet (Iteration 5). */
#include <inttypes.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/spi_master.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "ecg.h"

static const char *TAG = "ecg";

#define ADS_HOST SPI2_HOST
#define ADS_CONFIG_SPI_HZ 500000 /* register access: each byte must take >= 4 tCLK (7.8 us) */
#define ADS_FRAME_BYTES 9        /* 24-bit status + two 24-bit channels */
#define ADS_CLOCK_HZ 512000      /* the module ties CLKSEL low, so the ESP supplies fCLK */

#define CMD_SDATAC 0x11
#define CMD_RDATAC 0x10
#define CMD_RREG 0x20
#define CMD_WREG 0x40

#define REG_ID 0x00
#define REG_CONFIG1 0x01

#define ID_ADS1292R 0x73
#define ID_ADS1292 0x53

#define ECG_COLUMNS 128
#define BOXCAR 10 /* 10 samples at 500 SPS: nulls at 50 Hz and its harmonics */
#define LEADS_HOLD_SAMPLES 125 /* the leads-off flag changes only after 250 ms in the new state */

#if CONFIG_WEARABLE_ADS_ECG_CHANNEL == 1
#define CH1SET_VALUE 0x00   /* gain 6, normal input */
#define CH2SET_VALUE 0x81   /* powered down, input shorted */
#define RLD_SENS_VALUE 0x23 /* RLD on, from channel 1 */
#define LOFF_SENS_VALUE 0x03
#define LOFF_MASK 0x03      /* IN1N_OFF | IN1P_OFF */
#else
#define CH1SET_VALUE 0x81
#define CH2SET_VALUE 0x00
#define RLD_SENS_VALUE 0x2C /* RLD on, from channel 2 */
#define LOFF_SENS_VALUE 0x0C
#define LOFF_MASK 0x0C      /* IN2N_OFF | IN2P_OFF */
#endif

/* CONFIG1 .. RESP2, written in one WREG. */
static const uint8_t config_regs[] = {
    0x02,            /* CONFIG1: continuous, 500 SPS */
    0xE0,            /* CONFIG2: lead-off comparators on, reference buffer on, VREF 2.42 V */
    0x10,            /* LOFF: 95 % threshold, 6 nA, DC lead-off */
    CH1SET_VALUE,
    CH2SET_VALUE,
    RLD_SENS_VALUE,
    LOFF_SENS_VALUE,
    0x00,            /* LOFF_STAT: CLK_DIV = 0 for a 512 kHz clock */
    0x02,            /* RESP1: respiration off */
    0x03,            /* RESP2: RLDREF internal */
};

static spi_device_handle_t spi;
static TaskHandle_t sample_task_handle;
static volatile ecg_state_t state = ECG_STATE_STARTING;
static uint8_t device_id;

static portMUX_TYPE columns_lock = portMUX_INITIALIZER_UNLOCKED;
static int32_t column_lo[ECG_COLUMNS];
static int32_t column_hi[ECG_COLUMNS];
static size_t column_head; /* next slot to write */
static size_t column_count;
static volatile bool leads_off;

/* 512 kHz square wave on the CLK pin: the data rates in CONFIG1 assume it. */
static esp_err_t start_clock(void)
{
    const ledc_timer_config_t timer = {
        .speed_mode = LEDC_LOW_SPEED_MODE,
        .duty_resolution = LEDC_TIMER_1_BIT,
        .timer_num = LEDC_TIMER_0,
        .freq_hz = ADS_CLOCK_HZ,
        .clk_cfg = LEDC_AUTO_CLK,
    };
    ESP_RETURN_ON_ERROR(ledc_timer_config(&timer), TAG, "clock timer");
    const ledc_channel_config_t channel = {
        .gpio_num = CONFIG_WEARABLE_ADS_CLK_GPIO,
        .speed_mode = LEDC_LOW_SPEED_MODE,
        .channel = LEDC_CHANNEL_0,
        .timer_sel = LEDC_TIMER_0,
        .duty = 1, /* 50 % at 1-bit resolution */
    };
    return ledc_channel_config(&channel);
}

static esp_err_t add_device(int clock_hz)
{
    const spi_device_interface_config_t dev = {
        .mode = 1,
        .clock_speed_hz = clock_hz,
        .spics_io_num = CONFIG_WEARABLE_ADS_CS_GPIO,
        .cs_ena_posttrans = 5, /* hold CS >= 4 tCLK after the last SCLK edge */
        .queue_size = 1,
    };
    return spi_bus_add_device(ADS_HOST, &dev, &spi);
}

static esp_err_t transfer(const uint8_t *tx, uint8_t *rx, size_t len)
{
    spi_transaction_t t = {
        .length = len * 8,
        .tx_buffer = tx,
        .rx_buffer = rx,
    };
    return spi_device_polling_transmit(spi, &t);
}

static esp_err_t command(uint8_t cmd)
{
    esp_err_t err = transfer(&cmd, NULL, 1);
    esp_rom_delay_us(10);
    return err;
}

static void IRAM_ATTR drdy_isr(void *arg)
{
    (void)arg;
    BaseType_t woken = pdFALSE;
    if (sample_task_handle) vTaskNotifyGiveFromISR(sample_task_handle, &woken);
    portYIELD_FROM_ISR(woken);
}

static int32_t sign_extend24(const uint8_t *b)
{
    int32_t v = ((int32_t)b[0] << 16) | ((int32_t)b[1] << 8) | b[2];
    if (v & 0x800000) v -= 0x1000000;
    return v;
}

static void push_column(int32_t lo, int32_t hi)
{
    taskENTER_CRITICAL(&columns_lock);
    column_lo[column_head] = lo;
    column_hi[column_head] = hi;
    column_head = (column_head + 1) % ECG_COLUMNS;
    if (column_count < ECG_COLUMNS) ++column_count;
    taskEXIT_CRITICAL(&columns_lock);
}

static void sample_task(void *arg)
{
    (void)arg;
    const uint8_t zeros[ADS_FRAME_BYTES] = {0};
    uint8_t frame[ADS_FRAME_BYTES];
    float baseline = 0;
    bool baseline_set = false;
    float boxcar[BOXCAR] = {0};
    float boxcar_sum = 0;
    size_t boxcar_pos = 0;
    int32_t lo = INT32_MAX, hi = INT32_MIN;
    int in_column = 0;
    uint32_t samples = 0, bad_frames = 0;
    TickType_t window_start = xTaskGetTickCount();
    bool reported_rate = false, warned_no_drdy = false;
    bool off = false;
    int disagree = 0;

    for (;;) {
        if (ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100)) == 0) {
            if (!warned_no_drdy) {
                ESP_LOGW(TAG, "No DRDY from the ADS1292R for 100 ms");
                warned_no_drdy = true;
            }
            continue;
        }
        warned_no_drdy = false;
        if (transfer(zeros, frame, sizeof(frame)) != ESP_OK) continue;
        if ((frame[0] & 0xF0) != 0xC0) { /* status word always starts with 1100 */
            ++bad_frames;
            continue;
        }
        ++samples;

        const uint8_t loff_stat = (uint8_t)(((frame[0] & 0x0F) << 1) | (frame[1] >> 7));
        /* With no electrodes the comparators flip from sample to sample, so hold the flag. */
        if (((loff_stat & LOFF_MASK) != 0) != off) {
            if (++disagree >= LEADS_HOLD_SAMPLES) {
                off = !off;
                disagree = 0;
                leads_off = off;
                ESP_LOGI(TAG, "Leads %s", off ? "off" : "on");
            }
        } else {
            disagree = 0;
        }

        const int32_t raw = sign_extend24(CONFIG_WEARABLE_ADS_ECG_CHANNEL == 1 ? &frame[3] : &frame[6]);
        if (!baseline_set) {
            baseline = (float)raw;
            baseline_set = true;
        }
        baseline += ((float)raw - baseline) / 256.0f; /* about 0.3 Hz high-pass */
        const float x = (float)raw - baseline;
        boxcar_sum += x - boxcar[boxcar_pos];
        boxcar[boxcar_pos] = x;
        boxcar_pos = (boxcar_pos + 1) % BOXCAR;
        const int32_t y = (int32_t)(boxcar_sum / BOXCAR);

        if (y < lo) lo = y;
        if (y > hi) hi = y;
        if (++in_column == ECG_SAMPLES_PER_COLUMN) {
            push_column(lo, hi);
            lo = INT32_MAX;
            hi = INT32_MIN;
            in_column = 0;
        }

        if (!reported_rate && xTaskGetTickCount() - window_start >= pdMS_TO_TICKS(10000)) {
            ESP_LOGI(TAG, "%" PRIu32 " samples in 10 s (%" PRIu32 " bad frames), leads %s",
                     samples, bad_frames, off ? "off" : "on");
            reported_rate = true;
        }
    }
}

esp_err_t ecg_start(void)
{
    const gpio_config_t outputs = {
        .pin_bit_mask = (1ULL << CONFIG_WEARABLE_ADS_PWDN_GPIO) | (1ULL << CONFIG_WEARABLE_ADS_START_GPIO),
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&outputs), TAG, "control pins");
    const gpio_config_t inputs = {
        .pin_bit_mask = (1ULL << CONFIG_WEARABLE_ADS_DRDY_GPIO) | (1ULL << CONFIG_WEARABLE_ADS_GPIO1_GPIO) |
                        (1ULL << CONFIG_WEARABLE_ADS_GPIO2_GPIO),
        .mode = GPIO_MODE_INPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&inputs), TAG, "input pins");

    ESP_RETURN_ON_ERROR(start_clock(), TAG, "clock");

    /* Power up, let the clock and reference settle, then pulse reset. */
    gpio_set_level(CONFIG_WEARABLE_ADS_START_GPIO, 0);
    gpio_set_level(CONFIG_WEARABLE_ADS_PWDN_GPIO, 1);
    vTaskDelay(pdMS_TO_TICKS(150));
    gpio_set_level(CONFIG_WEARABLE_ADS_PWDN_GPIO, 0);
    esp_rom_delay_us(20);
    gpio_set_level(CONFIG_WEARABLE_ADS_PWDN_GPIO, 1);
    vTaskDelay(pdMS_TO_TICKS(5));

    const spi_bus_config_t bus = {
        .mosi_io_num = CONFIG_WEARABLE_ADS_MOSI_GPIO,
        .miso_io_num = CONFIG_WEARABLE_ADS_MISO_GPIO,
        .sclk_io_num = CONFIG_WEARABLE_ADS_SCK_GPIO,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 32,
    };
    ESP_RETURN_ON_ERROR(spi_bus_initialize(ADS_HOST, &bus, SPI_DMA_DISABLED), TAG, "SPI bus");
    ESP_RETURN_ON_ERROR(add_device(ADS_CONFIG_SPI_HZ), TAG, "SPI device");

    ESP_RETURN_ON_ERROR(command(CMD_SDATAC), TAG, "SDATAC"); /* it wakes up in RDATAC mode */

    const uint8_t rreg[3] = {CMD_RREG | REG_ID, 0x00, 0x00};
    uint8_t rx[3] = {0};
    ESP_RETURN_ON_ERROR(transfer(rreg, rx, sizeof(rreg)), TAG, "read ID");
    device_id = rx[2];
    if (device_id != ID_ADS1292R && device_id != ID_ADS1292) {
        ESP_LOGE(TAG, "ADS1292R not found: ID register read 0x%02X", device_id);
        state = ECG_STATE_NOT_FOUND;
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "Found %s (ID 0x%02X)", device_id == ID_ADS1292R ? "ADS1292R" : "ADS1292", device_id);

    uint8_t wreg[2 + sizeof(config_regs)] = {CMD_WREG | REG_CONFIG1, sizeof(config_regs) - 1};
    memcpy(&wreg[2], config_regs, sizeof(config_regs));
    ESP_RETURN_ON_ERROR(transfer(wreg, NULL, sizeof(wreg)), TAG, "write registers");

    uint8_t readback_cmd[2 + sizeof(config_regs)] = {CMD_RREG | REG_CONFIG1, sizeof(config_regs) - 1};
    uint8_t readback[sizeof(readback_cmd)] = {0};
    ESP_RETURN_ON_ERROR(transfer(readback_cmd, readback, sizeof(readback_cmd)), TAG, "read back");
    if (readback[2] != config_regs[0] || readback[3] != config_regs[1] || readback[5] != config_regs[3] ||
        readback[6] != config_regs[4]) {
        ESP_LOGW(TAG, "Register read-back differs: CONFIG1 0x%02X CONFIG2 0x%02X CH1SET 0x%02X CH2SET 0x%02X",
                 readback[2], readback[3], readback[5], readback[6]);
    }

    ESP_RETURN_ON_ERROR(command(CMD_RDATAC), TAG, "RDATAC");

    /* Data reads have no command to decode, so they can run at the faster clock. */
    ESP_RETURN_ON_ERROR(spi_bus_remove_device(spi), TAG, "SPI device swap");
    ESP_RETURN_ON_ERROR(add_device(CONFIG_WEARABLE_ADS_SPI_HZ), TAG, "SPI device");

    if (xTaskCreate(sample_task, "ecg", 4096, NULL, 6, &sample_task_handle) != pdPASS) return ESP_ERR_NO_MEM;
    const gpio_config_t drdy = {
        .pin_bit_mask = 1ULL << CONFIG_WEARABLE_ADS_DRDY_GPIO,
        .mode = GPIO_MODE_INPUT,
        .intr_type = GPIO_INTR_NEGEDGE,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&drdy), TAG, "DRDY");
    ESP_RETURN_ON_ERROR(gpio_isr_handler_add(CONFIG_WEARABLE_ADS_DRDY_GPIO, drdy_isr, NULL), TAG, "DRDY ISR");

    state = ECG_STATE_RUNNING;
    gpio_set_level(CONFIG_WEARABLE_ADS_START_GPIO, 1);
    return ESP_OK;
}

ecg_state_t ecg_state(void)
{
    return state;
}

uint8_t ecg_device_id(void)
{
    return device_id;
}

size_t ecg_snapshot(int32_t *lo, int32_t *hi, size_t max_columns, bool *off)
{
    taskENTER_CRITICAL(&columns_lock);
    size_t n = column_count < max_columns ? column_count : max_columns;
    size_t start = (column_head + ECG_COLUMNS - n) % ECG_COLUMNS;
    for (size_t i = 0; i < n; ++i) {
        lo[i] = column_lo[(start + i) % ECG_COLUMNS];
        hi[i] = column_hi[(start + i) % ECG_COLUMNS];
    }
    taskEXIT_CRITICAL(&columns_lock);
    if (off) *off = leads_off;
    return n;
}

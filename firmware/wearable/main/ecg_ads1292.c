/* ADS1292 front end over SPI2: the ECG channel (Kconfig WEARABLE_ECG_CHANNEL) at 500 SPS in
 * continuous read mode (RDATAC), internal 2.42 V reference, PGA gain 6, right-leg drive from that
 * channel, DC lead-off detection on both of its inputs. The other channel is powered down. Pins
 * are under "ADS1292 pins" in menuconfig. When WEARABLE_ECG_CLK_GPIO is set, the ESP drives the
 * chip's 512 kHz clock on it (the module ties CLKSEL low).
 *
 * DRDY falls every 2 ms; its interrupt gives a counting semaphore. The ADS1292 has no FIFO, so a
 * frame not read before the next DRDY is lost. A reader task of its own, pinned to core 1 above
 * the network and event-loop tasks, reads each frame, converts it and queues the sample; read()
 * takes samples from that queue. The sampler can then be held up for up to a second (a held ring
 * lock, the Wi-Fi and TLS handshakes) without losing any. The ISR counts every DRDY edge, and the
 * edges not matched by a queued sample are the lost frames that the sampler's rate log shows. */
#include <inttypes.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/ledc.h"
#include "driver/spi_master.h"
#include "ecg_convert.h"
#include "ecg_frontend.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#define FS_HZ 500
#define COUNTS_PER_MV 200 /* the dashboard's and MIT-BIH's scale: 5 uV per count */
#define SPI_HZ 1000000    /* well under the 20 MHz limit; a frame takes 72 us */
#define DRDY_PENDING_MAX 8
#define CLOCK_HZ 512000         /* fCLK that the 500 SPS setting in CONFIG1 assumes */
/* With no electrodes the lead-off comparators flip from sample to sample, so the flag changes only
 * after this many samples (250 ms) in the new state. */
#define LEADS_HOLD_SAMPLES 125
#define SAMPLE_QUEUE_LEN FS_HZ  /* 1 s of samples between the reader and read() */
#define READER_PRIORITY (configMAX_PRIORITIES - 3) /* above sys_evt (20) and tcpip (18) */
#define READER_CORE 1           /* Wi-Fi and BLE run on core 0 */

#if CONFIG_WEARABLE_ECG_CHANNEL == 1
#define CH1SET_VALUE 0x00    /* powered up, gain 6, normal electrode input */
#define CH2SET_VALUE 0x81    /* powered down, input shorted */
#define RLD_SENS_VALUE 0x23  /* RLD buffer on, derived from IN1P and IN1N */
#define LOFF_SENS_VALUE 0x03 /* lead-off detection on IN1P and IN1N */
#define CHANNEL_CODE(f) ((f).ch1)
#define CHANNEL_OFF(status) ads1292_ch1_leads_off(status)
#else
#define CH1SET_VALUE 0x81
#define CH2SET_VALUE 0x00
#define RLD_SENS_VALUE 0x2C  /* RLD buffer on, derived from IN2P and IN2N */
#define LOFF_SENS_VALUE 0x0C /* lead-off detection on IN2P and IN2N */
#define CHANNEL_CODE(f) ((f).ch2)
#define CHANNEL_OFF(status) ads1292_ch2_leads_off(status)
#endif

/* Opcodes and registers (ADS1292 datasheet, 9.5 and 9.6). */
#define CMD_RESET 0x06
#define CMD_START 0x08
#define CMD_STOP 0x0A
#define CMD_RDATAC 0x10
#define CMD_SDATAC 0x11
#define CMD_RREG 0x20
#define CMD_WREG 0x40

#define REG_ID 0x00
#define REG_CONFIG1 0x01

/* CONFIG1 .. RESP2, written in one WREG and read back to check the wiring. */
static const uint8_t config_regs[] = {
    0x02, /* CONFIG1: continuous conversion, 500 SPS */
    0xE0, /* CONFIG2: lead-off comparators on, reference buffer on, VREF 2.42 V, no clock out */
    0x10, /* LOFF: comparator threshold 95 %, 6 nA DC lead-off current */
    CH1SET_VALUE,
    CH2SET_VALUE,
    RLD_SENS_VALUE,
    LOFF_SENS_VALUE,
    0x00, /* LOFF_STAT: CLK_DIV = 0 for fCLK = 512 kHz */
    0x02, /* RESP1: no respiration; bit 1 must be 1 */
    0x03, /* RESP2: RLD reference generated internally; bit 0 must be 1 */
};

static const char *TAG = "ecg_ads1292";

static spi_device_handle_t spi;
static SemaphoreHandle_t drdy;
static ecg_dc_block_t dc_block;
static bool was_off;
static int disagree; /* samples in a row whose lead-off flag differs from was_off */
static QueueHandle_t samples;
static volatile uint32_t drdy_edges;     /* counted in the ISR, so none escape the count */
static volatile uint32_t samples_queued; /* by the reader task */
static uint32_t edges_at_last_take, queued_at_last_take;

typedef struct {
    int16_t counts;
    uint8_t leads_off;
} sample_t;

static void reader_task(void *arg);
static uint32_t bad_frames;

static void IRAM_ATTR drdy_isr(void *arg)
{
    (void)arg;
    BaseType_t woken = pdFALSE;
    ++drdy_edges;
    xSemaphoreGiveFromISR(drdy, &woken);
    portYIELD_FROM_ISR(woken);
}

/* A 512 kHz square wave for the chip's CLK input, when it has no clock of its own. */
static esp_err_t start_clock(void)
{
#if CONFIG_WEARABLE_ECG_CLK_GPIO >= 0
    const ledc_timer_config_t timer = {
        .speed_mode = LEDC_LOW_SPEED_MODE,
        .duty_resolution = LEDC_TIMER_1_BIT,
        .timer_num = LEDC_TIMER_0,
        .freq_hz = CLOCK_HZ,
        .clk_cfg = LEDC_USE_APB_CLK, /* 80 MHz from the crystal; AUTO may pick the RC oscillator */
    };
    ESP_RETURN_ON_ERROR(ledc_timer_config(&timer), TAG, "clock timer");
    const ledc_channel_config_t channel = {
        .gpio_num = CONFIG_WEARABLE_ECG_CLK_GPIO,
        .speed_mode = LEDC_LOW_SPEED_MODE,
        .channel = LEDC_CHANNEL_0,
        .timer_sel = LEDC_TIMER_0,
        .duty = 1, /* 50 % at 1-bit resolution */
    };
    ESP_RETURN_ON_ERROR(ledc_channel_config(&channel), TAG, "clock channel");
    ESP_LOGI(TAG, "%d Hz clock on GPIO %d", (int)ledc_get_freq(LEDC_LOW_SPEED_MODE, LEDC_TIMER_0),
             CONFIG_WEARABLE_ECG_CLK_GPIO);
#endif
    return ESP_OK;
}

static void cs(bool active)
{
    gpio_set_level(CONFIG_WEARABLE_ECG_SPI_CS_GPIO, active ? 0 : 1);
}

static esp_err_t xfer(const uint8_t *tx, uint8_t *rx, size_t len)
{
    spi_transaction_t t = {.length = len * 8, .tx_buffer = tx, .rx_buffer = rx};
    return spi_device_polling_transmit(spi, &t);
}

/* Sends bytes one at a time inside one CS-low period, at least 4 tCLK (7.8 us at 512 kHz) apart,
 * as multi-byte commands need (tSDECODE). rx may be NULL. */
static esp_err_t command(const uint8_t *tx, uint8_t *rx, size_t len)
{
    esp_err_t err = ESP_OK;
    cs(true);
    esp_rom_delay_us(2);
    for (size_t i = 0; i < len && err == ESP_OK; ++i) {
        uint8_t in = 0;
        err = xfer(&tx[i], &in, 1);
        if (rx) rx[i] = in;
        esp_rom_delay_us(10);
    }
    cs(false);
    esp_rom_delay_us(10);
    return err;
}

static esp_err_t opcode(uint8_t op)
{
    return command(&op, NULL, 1);
}

static esp_err_t read_regs(uint8_t first, uint8_t *out, size_t n)
{
    uint8_t tx[2 + sizeof(config_regs) + 1] = {(uint8_t)(CMD_RREG | first), (uint8_t)(n - 1)};
    uint8_t rx[sizeof(tx)];
    if (n > sizeof(tx) - 2) return ESP_ERR_INVALID_SIZE;
    esp_err_t err = command(tx, rx, 2 + n);
    if (err == ESP_OK) memcpy(out, rx + 2, n);
    return err;
}

static esp_err_t write_regs(uint8_t first, const uint8_t *values, size_t n)
{
    uint8_t tx[2 + sizeof(config_regs)] = {(uint8_t)(CMD_WREG | first), (uint8_t)(n - 1)};
    if (n > sizeof(tx) - 2) return ESP_ERR_INVALID_SIZE;
    memcpy(tx + 2, values, n);
    return command(tx, NULL, 2 + n);
}

static esp_err_t ads_init(void)
{
    const gpio_config_t outputs = {
        .pin_bit_mask = (1ULL << CONFIG_WEARABLE_ECG_SPI_CS_GPIO) |
                        (1ULL << CONFIG_WEARABLE_ECG_START_GPIO) |
                        (1ULL << CONFIG_WEARABLE_ECG_PWDN_GPIO),
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&outputs), TAG, "output pins");
    cs(false);
    gpio_set_level(CONFIG_WEARABLE_ECG_START_GPIO, 0);
    gpio_set_level(CONFIG_WEARABLE_ECG_PWDN_GPIO, 1);
    ESP_RETURN_ON_ERROR(start_clock(), TAG, "clock");

    const spi_bus_config_t bus = {
        .sclk_io_num = CONFIG_WEARABLE_ECG_SPI_SCLK_GPIO,
        .mosi_io_num = CONFIG_WEARABLE_ECG_SPI_MOSI_GPIO,
        .miso_io_num = CONFIG_WEARABLE_ECG_SPI_MISO_GPIO,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 32,
    };
    ESP_RETURN_ON_ERROR(spi_bus_initialize(SPI2_HOST, &bus, SPI_DMA_DISABLED), TAG, "SPI bus");
    const spi_device_interface_config_t dev = {
        .mode = 1, /* CPOL 0, CPHA 1 */
        .clock_speed_hz = SPI_HZ,
        .spics_io_num = -1, /* CS is held by hand across multi-byte commands */
        .queue_size = 1,
    };
    ESP_RETURN_ON_ERROR(spi_bus_add_device(SPI2_HOST, &dev, &spi), TAG, "SPI device");

    /* Power-on: wait out tPOR (2^18 tCLK, about 0.5 s), then a reset pulse on PWDN/RESET. */
    vTaskDelay(pdMS_TO_TICKS(600));
    gpio_set_level(CONFIG_WEARABLE_ECG_PWDN_GPIO, 0);
    esp_rom_delay_us(50);
    gpio_set_level(CONFIG_WEARABLE_ECG_PWDN_GPIO, 1);
    vTaskDelay(pdMS_TO_TICKS(10));
    /* The device wakes up in RDATAC, which ignores register commands. */
    ESP_RETURN_ON_ERROR(opcode(CMD_SDATAC), TAG, "SDATAC");

    uint8_t id = 0;
    ESP_RETURN_ON_ERROR(read_regs(REG_ID, &id, 1), TAG, "read ID");
    if (id != 0x53 && id != 0x73) { /* ADS1292, ADS1292R */
        ESP_LOGE(TAG, "Unexpected ID 0x%02x (want 0x53 for the ADS1292); check the SPI wiring", id);
        return ESP_ERR_NOT_FOUND;
    }
    ESP_RETURN_ON_ERROR(write_regs(REG_CONFIG1, config_regs, sizeof(config_regs)), TAG, "WREG");
    uint8_t back[sizeof(config_regs)];
    ESP_RETURN_ON_ERROR(read_regs(REG_CONFIG1, back, sizeof(back)), TAG, "RREG");
    for (size_t i = 0; i < sizeof(back); ++i) {
        /* LOFF_STAT's low bits are live lead-off flags, not configuration. */
        const uint8_t mask = (REG_CONFIG1 + i == 0x08) ? 0x40 : 0xFF;
        if ((back[i] & mask) != (config_regs[i] & mask)) {
            ESP_LOGE(TAG, "Register 0x%02x reads 0x%02x, wrote 0x%02x", (unsigned)(REG_CONFIG1 + i),
                     back[i], config_regs[i]);
            return ESP_ERR_INVALID_RESPONSE;
        }
    }
    vTaskDelay(pdMS_TO_TICKS(150)); /* reference buffer settling */

    drdy = xSemaphoreCreateCounting(DRDY_PENDING_MAX, 0);
    samples = xQueueCreate(SAMPLE_QUEUE_LEN, sizeof(sample_t));
    if (!drdy || !samples) return ESP_ERR_NO_MEM;
    const gpio_config_t in = {
        .pin_bit_mask = 1ULL << CONFIG_WEARABLE_ECG_DRDY_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .intr_type = GPIO_INTR_NEGEDGE,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&in), TAG, "DRDY pin");
    const esp_err_t isr = gpio_install_isr_service(0);
    if (isr != ESP_OK && isr != ESP_ERR_INVALID_STATE) return isr; /* already installed is fine */
    ESP_RETURN_ON_ERROR(gpio_isr_handler_add(CONFIG_WEARABLE_ECG_DRDY_GPIO, drdy_isr, NULL), TAG, "DRDY ISR");

    ecg_dc_block_init(&dc_block, ECG_HP_HZ, FS_HZ);
    if (xTaskCreatePinnedToCore(reader_task, "ecg_ads1292", 3072, NULL, READER_PRIORITY, NULL,
                                READER_CORE) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(TAG, "%s (ID 0x%02x) configured: %d SPS, gain %d, ECG and lead-off on CH%d",
             id == 0x73 ? "ADS1292R" : "ADS1292", id, FS_HZ, ADS1292_GAIN, CONFIG_WEARABLE_ECG_CHANNEL);
    return ESP_OK;
}

static esp_err_t ads_start(void)
{
    ESP_RETURN_ON_ERROR(opcode(CMD_RDATAC), TAG, "RDATAC");
    /* START is low until now, so the reader task is idle and nothing is queued. */
    xQueueReset(drdy);
    xQueueReset(samples);
    ecg_dc_block_reset(&dc_block);
    gpio_set_level(CONFIG_WEARABLE_ECG_START_GPIO, 1);
    return ESP_OK;
}

static esp_err_t ads_stop(void)
{
    gpio_set_level(CONFIG_WEARABLE_ECG_START_GPIO, 0);
    return opcode(CMD_SDATAC);
}

/* Reads one frame per DRDY, converts it and queues the sample. */
static void reader_task(void *arg)
{
    (void)arg;
    static const uint8_t zeros[ADS1292_FRAME_BYTES];
    static uint8_t raw[ADS1292_FRAME_BYTES];
    for (;;) {
        if (xSemaphoreTake(drdy, portMAX_DELAY) != pdTRUE) continue;
        const UBaseType_t behind = uxSemaphoreGetCount(drdy);
        /* Only the newest frame is readable; the others were overwritten. */
        for (UBaseType_t i = 0; i < behind; ++i) xSemaphoreTake(drdy, 0);
        cs(true);
        const esp_err_t err = xfer(zeros, raw, sizeof(raw));
        cs(false);
        ads1292_frame_t f;
        if (err != ESP_OK || !ads1292_parse_frame(raw, &f)) {
            if (++bad_frames % 500 == 1) ESP_LOGW(TAG, "Bad frame (%" PRIu32 " so far)", bad_frames);
            continue;
        }
        bool off = was_off;
        if ((CHANNEL_OFF(f.status) != 0) != was_off) {
            if (++disagree >= LEADS_HOLD_SAMPLES) {
                off = !was_off;
                disagree = 0;
            }
        } else {
            disagree = 0;
        }
        if (was_off && !off) ecg_dc_block_reset(&dc_block); /* electrodes back on: a new offset */
        was_off = off;
        const float uv = ads1292_code_to_uv(CHANNEL_CODE(f), ADS1292_VREF_UV, ADS1292_GAIN);
        const sample_t sample = {
            .counts = off ? 0 : ecg_uv_to_counts(ecg_dc_block(&dc_block, uv), COUNTS_PER_MV),
            .leads_off = off,
        };
        if (xQueueSend(samples, &sample, 0) == pdTRUE) ++samples_queued; /* full: counted as lost */
    }
}

static size_t ads_read(int16_t *out, uint8_t *leads_off, size_t max, TickType_t timeout)
{
    size_t n = 0;
    sample_t sample;
    /* Waits up to timeout for the first sample, then takes only those already queued. */
    while (n < max && xQueueReceive(samples, &sample, n ? 0 : timeout) == pdTRUE) {
        out[n] = sample.counts;
        leads_off[n] = sample.leads_off;
        ++n;
    }
    return n;
}

static uint32_t ads_lost(void)
{
    /* Every DRDY edge without a queued sample is a lost frame: overwritten before it was read, a
     * bad frame, or dropped on a full queue. */
    const uint32_t queued = samples_queued;
    const uint32_t edges = drdy_edges;
    const uint32_t lost = (edges - edges_at_last_take) - (queued - queued_at_last_take);
    edges_at_last_take = edges;
    queued_at_last_take = queued;
    return lost;
}

const ecg_frontend_t ecg_frontend_ads1292 = {
    .sensor = "ADS1292",
    .lead = CONFIG_WEARABLE_ECG_LEAD,
    .fs_hz = FS_HZ,
    .counts_per_mv = COUNTS_PER_MV,
    .init = ads_init,
    .start = ads_start,
    .stop = ads_stop,
    .read = ads_read,
    .take_lost = ads_lost,
};

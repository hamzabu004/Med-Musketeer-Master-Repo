#include "ecg_stream.h"

#include <ctype.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <sys/time.h>

#include "cJSON.h"
#include "ecg_command.h"
#include "ecg_sampler.h"
#include "elog.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "ui.h"

#define TOPIC_LEN 96
#define QUEUE_LEN 4
#define TASK_PRIORITY 4      /* with the alert task, under the network (5) and the sampler (6) */
#define TASK_STACK 6144
#define POLL_MS 100          /* commands are answered and chunks sent within this */
#define CHUNK_S 1
#define MAX_FS 1000          /* the largest chunk buffer: 1 s at up to 1000 SPS */
#define OUTBOX_LIMIT 8192    /* a chunk is skipped (a seq gap) while the outbox holds more (D-6) */
#define FINAL_WAIT_MS 200    /* a final chunk waits this long for at least one new sample */
#define CLOCK_VALID_AFTER 1704067200 /* 2024-01-01: before this the clock was never set */
#define MESSAGE_MS 3000

static const char *TAG = "ecg_stream";

typedef struct {
    uint16_t len;
    char data[ECG_CMD_MAX_BYTES + 1];
} raw_command_t;

static char command_topic[TOPIC_LEN];
static char ack_topic[TOPIC_LEN];
static char telemetry_topic[TOPIC_LEN];
static ecg_stream_publish_fn publish;
static ecg_stream_outbox_fn outbox;
static QueueHandle_t commands;
static volatile bool connected;

static ecg_session_t session;

/* The current recording; written by the task only, read by ecg_stream_status. */
static portMUX_TYPE status_lock = portMUX_INITIALIZER_UNLOCKED;
static struct {
    bool active;
    char id[ECG_UUID_LEN + 1];
    uint64_t first;      /* sampler index of the recording's first sample */
    uint64_t next;       /* sampler index of the next sample to send */
    uint32_t total;      /* samples in the whole recording */
    uint32_t sent;       /* samples sent or skipped so far */
    uint32_t seq;
    int64_t start_us;    /* wall-clock time of the first sample */
    uint32_t duration_s;
} rec;

static int64_t now_us(void)
{
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return (int64_t)tv.tv_sec * 1000000 + tv.tv_usec;
}

static bool clock_valid(void)
{
    return now_us() / 1000000 >= CLOCK_VALID_AFTER;
}

static bool ecg_ready(void)
{
    const ecg_state_t state = ecg_sampler_state();
    int64_t t;
    return (state == ECG_STATE_READY || state == ECG_STATE_LEADS_OFF) && ecg_sampler_head() > 0 &&
           ecg_sampler_time_us(ecg_sampler_head() - 1, &t);
}

static void send_ack(const ecg_ack_t *ack)
{
    char *json = ecg_ack_json(ack, now_us());
    if (!json || !publish(ack_topic, json)) ESP_LOGW(TAG, "Cannot send the ack for %s", ack->id);
    cJSON_free(json);
}

static void begin(const ecg_cmd_t *cmd)
{
    const ecg_frontend_t *fe = ecg_sampler_frontend();
    const uint64_t first = ecg_sampler_head();
    int64_t start_us = 0;
    ecg_sampler_time_us(first, &start_us); /* ecg_ready() checked that the clock is anchored */
    taskENTER_CRITICAL(&status_lock);
    rec.active = true;
    memcpy(rec.id, cmd->id, sizeof(rec.id));
    rec.first = rec.next = first;
    rec.total = (uint32_t)cmd->duration_s * fe->fs_hz;
    rec.sent = 0;
    rec.seq = 0;
    rec.start_us = start_us;
    rec.duration_s = (uint32_t)cmd->duration_s;
    taskEXIT_CRITICAL(&status_lock);
    ESP_LOGI(TAG, "Recording %s: %d s at %u SPS", cmd->id, cmd->duration_s, (unsigned)fe->fs_hz);
    elog_add("ECG START %dS", cmd->duration_s);
    char line[24];
    snprintf(line, sizeof(line), "FOR %d S", cmd->duration_s);
    ui_message("ECG REQUESTED", "STREAMING", line, "", "", "", MESSAGE_MS);
}

static void end(const char *reason)
{
    taskENTER_CRITICAL(&status_lock);
    rec.active = false;
    taskEXIT_CRITICAL(&status_lock);
    ecg_session_end(&session);
    ESP_LOGI(TAG, "Recording %s ended (%s) after %" PRIu32 " chunks", rec.id, reason, rec.seq);
    char shown[24]; /* the OLED font is upper case only */
    size_t i = 0;
    for (; reason[i] && i < sizeof(shown) - 1; ++i) shown[i] = reason[i] == '_' ? ' ' : (char)toupper((unsigned char)reason[i]);
    shown[i] = '\0';
    elog_add("ECG END %s", shown);
    ui_message("ECG STOPPED", shown, "", "", "", "", MESSAGE_MS);
}

/* Sends samples [rec.next, rec.next + n) as chunk rec.seq; skips it on a full outbox. */
static bool send_chunk(size_t n, const char *end_reason)
{
    static int16_t samples[MAX_FS * CHUNK_S];
    static uint8_t leads_off[MAX_FS * CHUNK_S];
    const ecg_frontend_t *fe = ecg_sampler_frontend();
    if (ecg_sampler_copy(rec.next, n, samples, leads_off) != n) return false; /* overwritten: too far behind */
    const bool skip = !end_reason && outbox() > OUTBOX_LIMIT;
    if (skip) {
        ESP_LOGW(TAG, "Outbox over %d B: chunk %" PRIu32 " skipped", OUTBOX_LIMIT, rec.seq);
    } else {
        const ecg_chunk_t chunk = {
            .recording_id = rec.id,
            .seq = rec.seq,
            .recording_start_us = rec.start_us,
            .first_sample = rec.sent,
            .fs_hz = fe->fs_hz,
            .lead = fe->lead,
            .sensor = fe->sensor,
            .counts_per_mv = fe->counts_per_mv,
            .samples = samples,
            .n_samples = n,
            .leads_off = leads_off,
            .final = end_reason != NULL,
            .end_reason = end_reason,
            .sent_us = now_us(),
        };
        char *json = ecg_chunk_json(&chunk);
        if (!json || !publish(telemetry_topic, json)) ESP_LOGW(TAG, "Chunk %" PRIu32 " not queued", rec.seq);
        cJSON_free(json);
    }
    taskENTER_CRITICAL(&status_lock);
    rec.next += n;
    rec.sent += (uint32_t)n;
    ++rec.seq;
    taskEXIT_CRITICAL(&status_lock);
    return true;
}

/* The final chunk: whatever has been sampled since the last one (at least one sample). */
static void finish(const char *reason)
{
    const size_t max = ecg_sampler_frontend()->fs_hz * CHUNK_S;
    for (int waited = 0; ecg_sampler_head() <= rec.next && waited < FINAL_WAIT_MS; waited += 10) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    uint64_t avail = ecg_sampler_head() - rec.next;
    const uint32_t left = rec.total - rec.sent;
    size_t n = avail < max ? (size_t)avail : max;
    if (n > left && left > 0) n = left;
    if (n == 0 || !send_chunk(n, reason)) {
        ESP_LOGW(TAG, "No samples for the final chunk of %s", rec.id); /* the cloud ends it as lost */
    }
    end(reason);
}

static void handle_command(const raw_command_t *raw)
{
    ecg_cmd_t cmd;
    const ecg_parse_t parsed = ecg_cmd_parse(raw->data, raw->len, &cmd);
    const ecg_conditions_t cond = {.now_us = now_us(), .clock_valid = clock_valid(), .ecg_ready = ecg_ready()};
    ecg_ack_t ack;
    const ecg_action_t action = ecg_session_decide(&session, parsed, &cmd, &cond, &ack);
    if (!ack.id[0]) {
        ESP_LOGW(TAG, "Command without a usable command_id dropped");
        return;
    }
    send_ack(&ack);
    if (!ack.accepted) {
        ESP_LOGW(TAG, "Command %s rejected: %s", ack.id, ecg_reason_name(ack.reason));
        return;
    }
    if (action == ECG_ACTION_START) begin(&cmd);
    else if (action == ECG_ACTION_STOP) finish("stop_command");
}

static void stream(void)
{
    if (!connected) { /* nothing can be sent; the cloud closes the recording */
        end("disconnected");
        return;
    }
    if (ecg_sampler_state() == ECG_STATE_ERROR) {
        finish("sensor_error");
        return;
    }
    const size_t chunk = ecg_sampler_frontend()->fs_hz * CHUNK_S;
    while (rec.active && ecg_sampler_head() - rec.next >= chunk) {
        const uint32_t left = rec.total - rec.sent;
        const size_t n = left < chunk ? left : chunk;
        if (!send_chunk(n, n == left ? "duration" : NULL)) {
            end("sensor_error"); /* the ring moved past us: nothing left to send */
            return;
        }
        if (n == left) end("duration");
    }
}

static void stream_task(void *arg)
{
    (void)arg;
    raw_command_t raw;
    for (;;) {
        if (xQueueReceive(commands, &raw, pdMS_TO_TICKS(POLL_MS)) == pdTRUE) handle_command(&raw);
        if (rec.active) stream();
    }
}

esp_err_t ecg_stream_start(const char *device_id, ecg_stream_publish_fn publish_fn, ecg_stream_outbox_fn outbox_fn)
{
    const int a = snprintf(command_topic, sizeof(command_topic), "mm/fixed/%s/command", device_id);
    const int b = snprintf(ack_topic, sizeof(ack_topic), "mm/fixed/%s/command_ack", device_id);
    const int c = snprintf(telemetry_topic, sizeof(telemetry_topic), "mm/fixed/%s/telemetry", device_id);
    if (a < 0 || b < 0 || c < 0 || (size_t)b >= sizeof(ack_topic) || (size_t)c >= sizeof(telemetry_topic)) {
        command_topic[0] = '\0';
        return ESP_ERR_INVALID_SIZE;
    }
    const ecg_frontend_t *fe = ecg_sampler_frontend();
    if (fe && fe->fs_hz > MAX_FS) return ESP_ERR_NOT_SUPPORTED;
    publish = publish_fn;
    outbox = outbox_fn;
    commands = xQueueCreate(QUEUE_LEN, sizeof(raw_command_t));
    if (!commands) return ESP_ERR_NO_MEM;
    if (xTaskCreate(stream_task, "ecg_stream", TASK_STACK, NULL, TASK_PRIORITY, NULL) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(TAG, "Commands on %s", command_topic);
    return ESP_OK;
}

const char *ecg_stream_command_topic(void)
{
    return command_topic;
}

void ecg_stream_command(const char *data, size_t len)
{
    if (!commands || len > ECG_CMD_MAX_BYTES) return;
    static raw_command_t raw; /* the MQTT task is the only caller */
    raw.len = (uint16_t)len;
    memcpy(raw.data, data, len);
    raw.data[len] = '\0';
    if (xQueueSend(commands, &raw, 0) != pdTRUE) ESP_LOGW(TAG, "Command queue full; command dropped");
}

void ecg_stream_connection(bool up)
{
    connected = up;
}

bool ecg_stream_status(ecg_stream_status_t *out)
{
    if (!commands) return false;
    const ecg_frontend_t *fe = ecg_sampler_frontend();
    taskENTER_CRITICAL(&status_lock);
    out->recording = rec.active;
    out->duration_s = rec.duration_s;
    out->seq = rec.seq;
    out->elapsed_s = fe && fe->fs_hz ? rec.sent / fe->fs_hz : 0;
    taskEXIT_CRITICAL(&status_lock);
    return true;
}

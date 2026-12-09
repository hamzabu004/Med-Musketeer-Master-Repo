#pragma once

/* On-demand ECG (Iteration 5): parsing command-v1, deciding each command's ack, and building
 * command-ack-v1 and telemetry-v1 payloads (shared/contracts/). No ESP-IDF dependency beyond
 * cJSON and mbedtls' Base64, so the host tests (TC-W05, TC-W06) build it as they build alert.c.
 * ecg_stream.c drives it on the wearable. */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define ECG_CMD_MAX_BYTES 512 /* larger commands are refused unread */
#define ECG_CMD_MIN_S 10
#define ECG_CMD_MAX_S 300
#define ECG_CMD_SEEN 8        /* command_ids remembered, so a redelivery starts nothing */
#define ECG_UUID_LEN 36

typedef enum {
    ECG_CMD_START,
    ECG_CMD_STOP,
} ecg_cmd_type_t;

typedef enum {
    ECG_PARSE_OK,
    ECG_PARSE_NO_ID,       /* no usable command_id: nothing to ack, so the command is dropped */
    ECG_PARSE_INVALID,     /* has a command_id, but a field is missing, malformed or unknown */
    ECG_PARSE_UNSUPPORTED, /* has a command_id and a type this firmware does not know */
} ecg_parse_t;

typedef struct {
    char id[ECG_UUID_LEN + 1];           /* lower case */
    ecg_cmd_type_t type;
    int duration_s;                      /* start only */
    char recording_id[ECG_UUID_LEN + 1]; /* stop only */
    int64_t expires_us;                  /* microseconds since the epoch */
} ecg_cmd_t;

typedef enum {
    ECG_REASON_NONE,
    ECG_REASON_BUSY,
    ECG_REASON_EXPIRED,
    ECG_REASON_INVALID,
    ECG_REASON_UNSUPPORTED,
    ECG_REASON_NOT_READY,
    ECG_REASON_UNKNOWN_RECORDING,
} ecg_reason_t;

typedef enum {
    ECG_ACTION_NONE,  /* only acknowledge */
    ECG_ACTION_START, /* accepted start: begin a recording with the command's id and duration */
    ECG_ACTION_STOP,  /* accepted stop: end the current recording */
} ecg_action_t;

typedef struct {
    char id[ECG_UUID_LEN + 1];
    bool accepted;
    ecg_reason_t reason;
} ecg_ack_t;

typedef struct {
    ecg_ack_t seen[ECG_CMD_SEEN];
    size_t seen_next;
    bool recording;
    char recording_id[ECG_UUID_LEN + 1];
} ecg_session_t;

/* What the decision needs to know about the wearable. */
typedef struct {
    int64_t now_us;
    bool clock_valid; /* set by SNTP: expiry can be judged */
    bool ecg_ready;   /* the sampler is running (leads may be off: that shows in the chunks) */
} ecg_conditions_t;

/* Parses one command. With ECG_PARSE_INVALID or ECG_PARSE_UNSUPPORTED, out->id is set. */
ecg_parse_t ecg_cmd_parse(const char *json, size_t len, ecg_cmd_t *out);

/* Decides the ack and the action for a parsed command, in this order: a repeated command_id gets
 * the ack it got before and no action; then invalid or unsupported; not_ready without a valid clock;
 * expired; a duration outside 10..300 s is invalid; a start needs the ECG running and no recording
 * (busy); a stop must name the current recording (unknown_recording). The ack is remembered, and an
 * accepted start or stop updates s->recording. Returns ECG_ACTION_NONE for parse NO_ID, with
 * ack->id empty: nothing is sent. */
ecg_action_t ecg_session_decide(ecg_session_t *s, ecg_parse_t parsed, const ecg_cmd_t *cmd,
                                const ecg_conditions_t *c, ecg_ack_t *ack);

/* The recording ended on its own (duration, sensor error, disconnect). */
void ecg_session_end(ecg_session_t *s);

const char *ecg_reason_name(ecg_reason_t reason);

/* command-ack-v1. sent_us 0 leaves sent_at out. Release with cJSON_free; NULL on no memory. */
char *ecg_ack_json(const ecg_ack_t *ack, int64_t sent_us);

typedef struct {
    const char *recording_id;
    uint32_t seq;
    int64_t recording_start_us;
    uint32_t first_sample;
    uint16_t fs_hz;
    const char *lead;
    const char *sensor;
    uint16_t counts_per_mv;
    const int16_t *samples;
    size_t n_samples;           /* 1..2000 */
    const uint8_t *leads_off;   /* one flag per sample, or NULL */
    bool final;
    const char *end_reason;     /* final only: "stop_command", "duration" or "sensor_error" */
    int64_t sent_us;            /* 0 leaves sent_at out */
} ecg_chunk_t;

/* telemetry-v1. Release with cJSON_free; NULL on no memory or a bad chunk. */
char *ecg_chunk_json(const ecg_chunk_t *chunk);

/* RFC 3339 with a zone ("2026-12-09T10:15:03.120Z", "...+05:00"): microseconds since the epoch. */
bool ecg_parse_rfc3339(const char *text, int64_t *out_us);
/* UTC, milliseconds, "Z": out must hold 25 bytes. */
void ecg_format_rfc3339(int64_t us, char out[32]);

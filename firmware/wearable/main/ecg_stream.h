#pragma once

/* On-demand ECG on the wearable (Iteration 5): commands from mm/fixed/{id}/command, acks on
 * .../command_ack, and 1 s telemetry-v1 chunks on .../telemetry read from the always-on sampler's
 * ring. ecg_command.c makes the decisions; this file is the task, the timing and the MQTT side. */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* Publishes payload on topic at QoS 1, not retained; false if it could not be queued. */
typedef bool (*ecg_stream_publish_fn)(const char *topic, const char *payload);
/* Bytes waiting in the MQTT outbox. */
typedef size_t (*ecg_stream_outbox_fn)(void);

/* Builds the three topics from device_id and starts the task. */
esp_err_t ecg_stream_start(const char *device_id, ecg_stream_publish_fn publish, ecg_stream_outbox_fn outbox);

/* mm/fixed/{id}/command, or "" before ecg_stream_start. */
const char *ecg_stream_command_topic(void);

/* One MQTT message on the command topic, called on the MQTT task: copied and queued, no other work.
 * Fragmented or oversized messages must not be passed (the caller drops them). */
void ecg_stream_command(const char *data, size_t len);

/* The broker connection came up or went down. Going down ends a recording quietly: the cloud
 * closes it on the wearable's offline status or when chunks stop. */
void ecg_stream_connection(bool connected);

typedef struct {
    bool recording;
    uint32_t elapsed_s;
    uint32_t duration_s;
    uint32_t seq; /* chunks published or skipped so far */
} ecg_stream_status_t;

/* For the OLED; false before ecg_stream_start. */
bool ecg_stream_status(ecg_stream_status_t *out);

#include "ecg_command.h"

#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "mbedtls/base64.h"

#define CHUNK_MAX_SAMPLES 2000

static const char *const reason_names[] = {
    [ECG_REASON_NONE] = NULL,
    [ECG_REASON_BUSY] = "busy",
    [ECG_REASON_EXPIRED] = "expired",
    [ECG_REASON_INVALID] = "invalid",
    [ECG_REASON_UNSUPPORTED] = "unsupported",
    [ECG_REASON_NOT_READY] = "not_ready",
    [ECG_REASON_UNKNOWN_RECORDING] = "unknown_recording",
};

const char *ecg_reason_name(ecg_reason_t reason)
{
    return reason < sizeof(reason_names) / sizeof(reason_names[0]) ? reason_names[reason] : NULL;
}

/* --- times ------------------------------------------------------------------------------------- */

/* Days from 1970-01-01 to y-m-d in the proleptic Gregorian calendar (Howard Hinnant's algorithm). */
static int64_t days_from_civil(int64_t y, unsigned m, unsigned d)
{
    y -= m <= 2;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const unsigned yoe = (unsigned)(y - era * 400);
    const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + (int64_t)doe - 719468;
}

static void civil_from_days(int64_t z, int *y, unsigned *m, unsigned *d)
{
    z += 719468;
    const int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    const unsigned doe = (unsigned)(z - era * 146097);
    const unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    const unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    const unsigned mp = (5 * doy + 2) / 153;
    *d = doy - (153 * mp + 2) / 5 + 1;
    *m = mp < 10 ? mp + 3 : mp - 9;
    *y = (int)(yoe + era * 400 + (*m <= 2));
}

static bool digits(const char *p, int n, int *out)
{
    int v = 0;
    for (int i = 0; i < n; ++i) {
        if (!isdigit((unsigned char)p[i])) return false;
        v = v * 10 + (p[i] - '0');
    }
    *out = v;
    return true;
}

bool ecg_parse_rfc3339(const char *t, int64_t *out_us)
{
    int y, mo, d, h, mi, s;
    if (!t || strlen(t) < 20) return false;
    if (!digits(t, 4, &y) || t[4] != '-' || !digits(t + 5, 2, &mo) || t[7] != '-' || !digits(t + 8, 2, &d) ||
        (t[10] != 'T' && t[10] != 't') || !digits(t + 11, 2, &h) || t[13] != ':' || !digits(t + 14, 2, &mi) ||
        t[16] != ':' || !digits(t + 17, 2, &s)) {
        return false;
    }
    if (mo < 1 || mo > 12 || d < 1 || d > 31 || h > 23 || mi > 59 || s > 60) return false;
    const char *p = t + 19;
    int64_t frac_us = 0;
    if (*p == '.') {
        ++p;
        int n = 0;
        int64_t scale = 100000;
        while (isdigit((unsigned char)*p)) {
            if (n < 6) frac_us += (*p - '0') * scale;
            scale /= 10;
            ++p;
            ++n;
        }
        if (n == 0) return false;
    }
    int offset_min = 0;
    if (*p == 'Z' || *p == 'z') {
        ++p;
    } else if (*p == '+' || *p == '-') {
        int oh, om;
        if (!digits(p + 1, 2, &oh) || p[3] != ':' || !digits(p + 4, 2, &om) || oh > 23 || om > 59) return false;
        offset_min = (oh * 60 + om) * (*p == '-' ? -1 : 1);
        p += 6;
    } else {
        return false;
    }
    if (*p) return false;
    const int64_t secs = days_from_civil(y, (unsigned)mo, (unsigned)d) * 86400 + h * 3600 + mi * 60 + s -
                         (int64_t)offset_min * 60;
    *out_us = secs * 1000000 + frac_us;
    return true;
}

void ecg_format_rfc3339(int64_t us, char out[32])
{
    int64_t secs = us >= 0 ? us / 1000000 : -((-us + 999999) / 1000000);
    const int ms = (int)((us - secs * 1000000) / 1000);
    int64_t days = secs >= 0 ? secs / 86400 : -((-secs + 86399) / 86400);
    int64_t rem = secs - days * 86400;
    int y;
    unsigned m, d;
    civil_from_days(days, &y, &m, &d);
    snprintf(out, 32, "%04d-%02u-%02uT%02d:%02d:%02d.%03dZ", y, m, d, (int)(rem / 3600), (int)(rem / 60 % 60),
             (int)(rem % 60), ms);
}

/* --- parsing ----------------------------------------------------------------------------------- */

static bool copy_uuid(const cJSON *item, char out[ECG_UUID_LEN + 1])
{
    if (!cJSON_IsString(item) || strlen(item->valuestring) != ECG_UUID_LEN) return false;
    for (int i = 0; i < ECG_UUID_LEN; ++i) {
        const char c = item->valuestring[i];
        const bool dash = i == 8 || i == 13 || i == 18 || i == 23;
        if (dash ? c != '-' : !isxdigit((unsigned char)c)) return false;
        out[i] = (char)tolower((unsigned char)c);
    }
    out[ECG_UUID_LEN] = '\0';
    return true;
}

static bool is_integer(const cJSON *item)
{
    return cJSON_IsNumber(item) && item->valuedouble == floor(item->valuedouble) && fabs(item->valuedouble) < 1e9;
}

ecg_parse_t ecg_cmd_parse(const char *json, size_t len, ecg_cmd_t *out)
{
    memset(out, 0, sizeof(*out));
    if (!json || len == 0 || len > ECG_CMD_MAX_BYTES) return ECG_PARSE_NO_ID;
    cJSON *root = cJSON_ParseWithLength(json, len);
    if (!cJSON_IsObject(root)) {
        cJSON_Delete(root);
        return ECG_PARSE_NO_ID;
    }
    ecg_parse_t result = ECG_PARSE_OK;
    if (!copy_uuid(cJSON_GetObjectItemCaseSensitive(root, "command_id"), out->id)) {
        result = ECG_PARSE_NO_ID;
        goto done;
    }
    const cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    if (!cJSON_IsString(type)) {
        result = ECG_PARSE_INVALID;
        goto done;
    }
    if (!strcmp(type->valuestring, "ecg_start")) {
        out->type = ECG_CMD_START;
    } else if (!strcmp(type->valuestring, "ecg_stop")) {
        out->type = ECG_CMD_STOP;
    } else {
        result = ECG_PARSE_UNSUPPORTED;
        goto done;
    }
    const cJSON *v = cJSON_GetObjectItemCaseSensitive(root, "v");
    const cJSON *issued = cJSON_GetObjectItemCaseSensitive(root, "issued_at");
    const cJSON *expires = cJSON_GetObjectItemCaseSensitive(root, "expires_at");
    int64_t issued_us;
    if (!is_integer(v) || v->valuedouble != 1 || !cJSON_IsString(issued) ||
        !ecg_parse_rfc3339(issued->valuestring, &issued_us) || !cJSON_IsString(expires) ||
        !ecg_parse_rfc3339(expires->valuestring, &out->expires_us)) {
        result = ECG_PARSE_INVALID;
        goto done;
    }
    /* Exactly the fields of the contract: unknown ones are refused, as the cloud refuses them. */
    size_t fields = 0;
    for (const cJSON *f = root->child; f; f = f->next) ++fields;
    if (out->type == ECG_CMD_START) {
        const cJSON *duration = cJSON_GetObjectItemCaseSensitive(root, "duration_s");
        if (!is_integer(duration) || fields != 6) {
            result = ECG_PARSE_INVALID;
            goto done;
        }
        out->duration_s = (int)duration->valuedouble; /* the range is judged with the other checks */
    } else if (!copy_uuid(cJSON_GetObjectItemCaseSensitive(root, "recording_id"), out->recording_id) ||
               fields != 6) {
        result = ECG_PARSE_INVALID;
    }
done:
    cJSON_Delete(root);
    return result;
}

/* --- the decision ------------------------------------------------------------------------------ */

static void remember(ecg_session_t *s, const ecg_ack_t *ack)
{
    s->seen[s->seen_next] = *ack;
    s->seen_next = (s->seen_next + 1) % ECG_CMD_SEEN;
}

ecg_action_t ecg_session_decide(ecg_session_t *s, ecg_parse_t parsed, const ecg_cmd_t *cmd,
                                const ecg_conditions_t *c, ecg_ack_t *ack)
{
    memset(ack, 0, sizeof(*ack));
    if (parsed == ECG_PARSE_NO_ID) return ECG_ACTION_NONE;
    memcpy(ack->id, cmd->id, sizeof(ack->id));
    for (size_t i = 0; i < ECG_CMD_SEEN; ++i) {
        if (s->seen[i].id[0] && !strcmp(s->seen[i].id, cmd->id)) {
            *ack = s->seen[i];
            return ECG_ACTION_NONE;
        }
    }

    ecg_reason_t reason = ECG_REASON_NONE;
    if (parsed == ECG_PARSE_INVALID) reason = ECG_REASON_INVALID;
    else if (parsed == ECG_PARSE_UNSUPPORTED) reason = ECG_REASON_UNSUPPORTED;
    else if (!c->clock_valid) reason = ECG_REASON_NOT_READY;
    else if (cmd->expires_us <= c->now_us) reason = ECG_REASON_EXPIRED;
    else if (cmd->type == ECG_CMD_START) {
        if (cmd->duration_s < ECG_CMD_MIN_S || cmd->duration_s > ECG_CMD_MAX_S) reason = ECG_REASON_INVALID;
        else if (!c->ecg_ready) reason = ECG_REASON_NOT_READY;
        else if (s->recording) reason = ECG_REASON_BUSY;
    } else if (!s->recording || strcmp(s->recording_id, cmd->recording_id)) {
        reason = ECG_REASON_UNKNOWN_RECORDING;
    }

    ack->accepted = reason == ECG_REASON_NONE;
    ack->reason = reason;
    remember(s, ack);
    if (!ack->accepted) return ECG_ACTION_NONE;
    if (cmd->type == ECG_CMD_START) {
        s->recording = true;
        memcpy(s->recording_id, cmd->id, sizeof(s->recording_id));
        return ECG_ACTION_START;
    }
    ecg_session_end(s);
    return ECG_ACTION_STOP;
}

void ecg_session_end(ecg_session_t *s)
{
    s->recording = false;
    s->recording_id[0] = '\0';
}

/* --- payloads ---------------------------------------------------------------------------------- */

static bool add_time(cJSON *obj, const char *name, int64_t us)
{
    char text[32];
    ecg_format_rfc3339(us, text);
    return cJSON_AddStringToObject(obj, name, text) != NULL;
}

char *ecg_ack_json(const ecg_ack_t *ack, int64_t sent_us)
{
    cJSON *obj = cJSON_CreateObject();
    bool ok = obj && cJSON_AddNumberToObject(obj, "v", 1) && cJSON_AddStringToObject(obj, "command_id", ack->id) &&
              cJSON_AddStringToObject(obj, "status", ack->accepted ? "accepted" : "rejected");
    if (ok && !ack->accepted) ok = cJSON_AddStringToObject(obj, "reason", ecg_reason_name(ack->reason)) != NULL;
    if (ok && sent_us) ok = add_time(obj, "sent_at", sent_us);
    char *out = ok ? cJSON_PrintUnformatted(obj) : NULL;
    cJSON_Delete(obj);
    return out;
}

char *ecg_chunk_json(const ecg_chunk_t *c)
{
    if (!c->samples || c->n_samples == 0 || c->n_samples > CHUNK_MAX_SAMPLES || c->final != (c->end_reason != NULL)) {
        return NULL;
    }
    const size_t raw_len = 2 * c->n_samples;
    uint8_t *raw = malloc(raw_len);
    const size_t b64_cap = (raw_len + 2) / 3 * 4 + 1;
    char *b64 = malloc(b64_cap);
    cJSON *obj = cJSON_CreateObject();
    char *out = NULL;
    size_t written = 0;
    if (!raw || !b64 || !obj) goto done;
    uint32_t off = 0;
    for (size_t i = 0; i < c->n_samples; ++i) {
        raw[2 * i] = (uint8_t)(c->samples[i] & 0xff); /* little-endian */
        raw[2 * i + 1] = (uint8_t)((uint16_t)c->samples[i] >> 8);
        if (c->leads_off && c->leads_off[i]) ++off;
    }
    if (mbedtls_base64_encode((unsigned char *)b64, b64_cap, &written, raw, raw_len) != 0) goto done;
    bool ok = cJSON_AddNumberToObject(obj, "v", 1) && cJSON_AddStringToObject(obj, "recording_id", c->recording_id) &&
              cJSON_AddNumberToObject(obj, "seq", c->seq) && add_time(obj, "recording_start", c->recording_start_us) &&
              cJSON_AddNumberToObject(obj, "first_sample", c->first_sample) &&
              cJSON_AddNumberToObject(obj, "fs_hz", c->fs_hz) && cJSON_AddStringToObject(obj, "lead", c->lead) &&
              cJSON_AddStringToObject(obj, "sensor", c->sensor) &&
              cJSON_AddNumberToObject(obj, "counts_per_mv", c->counts_per_mv) &&
              cJSON_AddNumberToObject(obj, "n_samples", (double)c->n_samples) &&
              cJSON_AddStringToObject(obj, "encoding", "int16le-base64") &&
              cJSON_AddStringToObject(obj, "samples", b64) && cJSON_AddNumberToObject(obj, "leads_off", off) &&
              cJSON_AddBoolToObject(obj, "final", c->final);
    if (ok && c->final) ok = cJSON_AddStringToObject(obj, "end_reason", c->end_reason) != NULL;
    if (ok && c->sent_us) ok = add_time(obj, "sent_at", c->sent_us);
    if (ok) out = cJSON_PrintUnformatted(obj);
done:
    cJSON_Delete(obj);
    free(b64);
    free(raw);
    return out;
}

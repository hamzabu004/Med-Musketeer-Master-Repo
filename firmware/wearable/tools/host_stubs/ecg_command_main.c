/* Host build of main/ecg_command.c for test_ecg_command.py (TC-W05, TC-W06). Reads one request per
 * line on stdin and prints one answer line:
 *   cond <now_us> <clock_valid 0|1> <ecg_ready 0|1>   -> "ok"
 *   cmd <json>                                        -> "<action> <ack json, or NONE>"
 *   end                                               -> "ok" (the recording ended on its own)
 *   chunk <seq> <n> <final 0|1> <end_reason|->        -> telemetry-v1 json, or NULL
 *   time <rfc3339>                                    -> microseconds since the epoch, or BAD
 *   fmt <us>                                          -> rfc3339 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "ecg_command.h"

int main(void)
{
    static char line[4096];
    static int16_t samples[2001];
    static uint8_t off[2001];
    for (int i = 0; i < 2001; ++i) {
        samples[i] = (int16_t)(i * 37 - 20000);
        off[i] = i % 10 == 0;
    }
    ecg_session_t session = {0};
    ecg_conditions_t cond = {.now_us = 0, .clock_valid = true, .ecg_ready = true};
    while (fgets(line, sizeof(line), stdin)) {
        line[strcspn(line, "\n")] = '\0';
        char *rest = strchr(line, ' ');
        if (rest) *rest++ = '\0';
        if (!strcmp(line, "cond")) {
            int clock, ready;
            long long now;
            sscanf(rest, "%lld %d %d", &now, &clock, &ready);
            cond = (ecg_conditions_t){.now_us = now, .clock_valid = clock, .ecg_ready = ready};
            puts("ok");
        } else if (!strcmp(line, "cmd")) {
            ecg_cmd_t cmd;
            const ecg_parse_t parsed = ecg_cmd_parse(rest, strlen(rest), &cmd);
            ecg_ack_t ack;
            const ecg_action_t action = ecg_session_decide(&session, parsed, &cmd, &cond, &ack);
            const char *names[] = {"none", "start", "stop"};
            if (!ack.id[0]) {
                printf("%s NONE\n", names[action]);
                fflush(stdout);
                continue;
            }
            char *json = ecg_ack_json(&ack, cond.now_us);
            printf("%s %s\n", names[action], json ? json : "NULL");
            cJSON_free(json);
        } else if (!strcmp(line, "end")) {
            ecg_session_end(&session);
            puts("ok");
        } else if (!strcmp(line, "chunk")) {
            unsigned seq, n;
            int final;
            char reason[32];
            sscanf(rest, "%u %u %d %31s", &seq, &n, &final, reason);
            const ecg_chunk_t chunk = {
                .recording_id = "0b9e1a52-6b1f-4f62-9a57-1d4c2a7e9f10", .seq = seq,
                .recording_start_us = 1765275303120000LL, .first_sample = seq * 500, .fs_hz = 500, .lead = "II",
                .sensor = "ADS1292", .counts_per_mv = 200, .samples = samples, .n_samples = n, .leads_off = off,
                .final = final, .end_reason = strcmp(reason, "-") ? reason : NULL, .sent_us = 1765275309000000LL,
            };
            char *json = ecg_chunk_json(&chunk);
            puts(json ? json : "NULL");
            cJSON_free(json);
        } else if (!strcmp(line, "time")) {
            int64_t us;
            if (ecg_parse_rfc3339(rest, &us)) printf("%lld\n", (long long)us);
            else puts("BAD");
        } else if (!strcmp(line, "fmt")) {
            char out[32];
            ecg_format_rfc3339(atoll(rest), out);
            puts(out);
        }
        fflush(stdout);
    }
    return 0;
}

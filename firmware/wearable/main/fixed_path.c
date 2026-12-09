#include <ctype.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "alert.h"
#include "cJSON.h"
#include "ecg_classifier.h"
#include "ecg_sampler.h"
#include "edge_model.h"
#include "ecg_command.h"
#include "ecg_stream.h"
#include "elog.h"
#include "ui.h"
#include "driver/gpio.h"
#include "esp_check.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif_sntp.h"
#include "mqtt_client.h"
#include "mbedtls/oid.h"
#include "mbedtls/x509_crt.h"
#include "esp_netif.h"
#include "esp_random.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host/ble_gap.h"
#include "host/ble_gatt.h"
#include "host/ble_hs.h"
#include "host/ble_uuid.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "os/os_mbuf.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "host/ble_store.h"
#include "store/config/ble_store_config.h"

extern void ble_store_config_init(void);

static const char *TAG = "fixed_path";

#define SSID_MAX_LEN 32
#define PASSWORD_MAX_LEN 63
#define BROKER_HOST_MAX_LEN 96
#define CONFIG_JSON_MAX_LEN 512
/* Named before the firmware was called a wearable; renaming it would drop saved provisioning. */
#define NVS_NAMESPACE "gateway"
#define NVS_KEY_SSID "ssid"
#define NVS_KEY_PASSWORD "password"
#define NVS_KEY_HOST "broker_host"
#define NVS_KEY_PORT "broker_port"
#define CREDS_PARTITION "creds"
#define CREDS_NAMESPACE "creds"
#define CREDS_KEY_PRIVATE "device_key"
#define CREDS_KEY_CERT "device_cert"
#define CREDS_KEY_CA "ca_cert"
#define TLS_PEM_MAX_LEN 4096
#define DEVICE_ID_MAX_LEN 64
#define TOPIC_MAX_LEN 96
#define MQTT_BUFFER_SIZE 4096      /* incoming messages; the default is 1 KB */
#define MQTT_OUT_BUFFER_SIZE 16384 /* an alert with 10 s at 500 SPS is about 13.8 KB */
#define ALERT_BUTTON (1u << 0)     /* alert task notification bits */
#define ALERT_MODEL (1u << 1)
#define BUTTON_DEBOUNCE_MS 30
#define BUTTON_COOLDOWN_MS 2000
#define ALERT_SCREEN_MS 3000 /* how long an alert result stays on the OLED */
#define MESSAGE_MS 3000 /* how long a connection or settings message stays over the page */
#define STATUS_ONLINE "{\"v\":1,\"state\":\"online\"}"
#define STATUS_OFFLINE "{\"v\":1,\"state\":\"offline\"}"
#define CLOCK_VALID_AFTER 1704067200
#define CLOCK_SYNC_WAIT_MS 10000
#define SNTP_SERVER_COUNT 3

/* UUID: 7a2e0001-2b3c-4d5e-8f90-123456789abc */
static const ble_uuid128_t provisioning_service_uuid = BLE_UUID128_INIT(
    0xbc, 0x9a, 0x78, 0x56, 0x34, 0x12, 0x90, 0x8f,
    0x5e, 0x4d, 0x3c, 0x2b, 0x01, 0x00, 0x2e, 0x7a);
/* UUID: 7a2e0002-2b3c-4d5e-8f90-123456789abc */
static const ble_uuid128_t provisioning_config_uuid = BLE_UUID128_INIT(
    0xbc, 0x9a, 0x78, 0x56, 0x34, 0x12, 0x90, 0x8f,
    0x5e, 0x4d, 0x3c, 0x2b, 0x02, 0x00, 0x2e, 0x7a);

typedef struct {
    char ssid[SSID_MAX_LEN + 1];
    char password[PASSWORD_MAX_LEN + 1];
    char broker_host[BROKER_HOST_MAX_LEN + 1];
    uint16_t broker_port;
} provisioning_config_t;

typedef enum {
    NETWORK_REQUEST_APPLY_CONFIG,
    NETWORK_REQUEST_CLEAR_WIFI,
} network_request_type_t;

typedef struct {
    network_request_type_t type;
    provisioning_config_t config;
} network_request_t;

static QueueHandle_t config_queue;
static esp_mqtt_client_handle_t mqtt_client;
static SemaphoreHandle_t mqtt_client_mutex;
static char device_name[24];
static char mqtt_uri[160];
static char device_id[DEVICE_ID_MAX_LEN + 1];
static char alert_topic[TOPIC_MAX_LEN];
static char status_topic[TOPIC_MAX_LEN];
static TaskHandle_t alert_task_handle;
static uint8_t own_addr_type;
static bool wifi_started;
static volatile bool wifi_has_ip;
static volatile bool wifi_configured;
static volatile bool mqtt_connected;
static char tls_device_key[TLS_PEM_MAX_LEN];
static char tls_device_cert[TLS_PEM_MAX_LEN];
static char tls_ca_cert[TLS_PEM_MAX_LEN];
static bool tls_credentials_ready;
static bool sntp_started;
static TaskHandle_t clock_task_handle;

static void network_task(void *arg);
static void start_mqtt_check(const provisioning_config_t *config);
static void start_advertising(void);

static bool copy_json_string(const cJSON *root, const char *key, char *out,
                             size_t out_size, bool may_be_empty)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (!cJSON_IsString(item) || !item->valuestring) return false;
    size_t length = strlen(item->valuestring);
    if ((!may_be_empty && length == 0) || length >= out_size) return false;
    for (size_t i = 0; i < length; ++i) {
        unsigned char c = (unsigned char)item->valuestring[i];
        if (c < 0x20 || c == 0x7f) return false;
    }
    memcpy(out, item->valuestring, length + 1);
    return true;
}

static bool valid_broker_host(const char *host)
{
    size_t length = strlen(host);
    if (length == 0 || length > BROKER_HOST_MAX_LEN) return false;
    for (size_t i = 0; i < length; ++i) {
        unsigned char c = (unsigned char)host[i];
        if (!(isalnum(c) || c == '.' || c == '-')) return false;
    }
    return true;
}

static bool parse_provisioning_json(const uint8_t *data, size_t length,
                                    network_request_t *request)
{
    if (!length || length >= CONFIG_JSON_MAX_LEN) return false;
    char json[CONFIG_JSON_MAX_LEN];
    memcpy(json, data, length);
    json[length] = '\0';

    cJSON *root = cJSON_ParseWithLength(json, length);
    if (!root || !cJSON_IsObject(root)) {
        cJSON_Delete(root);
        return false;
    }

    const cJSON *action = cJSON_GetObjectItemCaseSensitive(root, "action");
    if (cJSON_IsString(action) && action->valuestring &&
        strcmp(action->valuestring, "clear_wifi") == 0) {
        request->type = NETWORK_REQUEST_CLEAR_WIFI;
        cJSON_Delete(root);
        return true;
    }

    const cJSON *port = cJSON_GetObjectItemCaseSensitive(root, "broker_port");
    provisioning_config_t *config = &request->config;
    bool valid = !action &&
                 copy_json_string(root, "ssid", config->ssid, sizeof(config->ssid), false) &&
                 copy_json_string(root, "password", config->password,
                                  sizeof(config->password), true) &&
                 copy_json_string(root, "broker_host", config->broker_host,
                                  sizeof(config->broker_host), false) &&
                 (strlen(config->password) == 0 || strlen(config->password) >= 8) &&
                 valid_broker_host(config->broker_host) &&
                 cJSON_IsNumber(port) && port->valuedouble >= 1 &&
                 port->valuedouble <= 65535 && port->valuedouble == (double)(uint16_t)port->valuedouble;
    if (valid) {
        config->broker_port = (uint16_t)port->valuedouble;
        request->type = NETWORK_REQUEST_APPLY_CONFIG;
    }
    cJSON_Delete(root);

    return valid;
}

static bool connection_is_authenticated(uint16_t conn_handle)
{
    struct ble_gap_conn_desc desc;
    return ble_gap_conn_find(conn_handle, &desc) == 0 &&
           desc.sec_state.encrypted && desc.sec_state.authenticated;
}

static int config_characteristic_access(uint16_t conn_handle, uint16_t attr_handle,
                                        struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    (void)attr_handle;
    (void)arg;
    if (ctxt->op != BLE_GATT_ACCESS_OP_WRITE_CHR) return BLE_ATT_ERR_UNLIKELY;
    if (!connection_is_authenticated(conn_handle)) return BLE_ATT_ERR_INSUFFICIENT_AUTHEN;

    uint16_t length = OS_MBUF_PKTLEN(ctxt->om);
    if (length == 0 || length >= CONFIG_JSON_MAX_LEN) {
        ui_message("INVALID SETTINGS", "PAYLOAD SIZE", "", "", "", "", MESSAGE_MS);
        return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }
    uint8_t payload[CONFIG_JSON_MAX_LEN];
    if (os_mbuf_copydata(ctxt->om, 0, length, payload) != 0) return BLE_ATT_ERR_UNLIKELY;

    network_request_t request = {0};
    if (!parse_provisioning_json(payload, length, &request)) {
        ESP_LOGW(TAG, "Rejected invalid BLE provisioning payload");
        ui_message("INVALID SETTINGS", "CHECK APP VALUES", "", "", "", "", MESSAGE_MS);
        return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }

    if (xQueueOverwrite(config_queue, &request) != pdPASS) return BLE_ATT_ERR_UNLIKELY;
    if (request.type == NETWORK_REQUEST_CLEAR_WIFI) {
        ui_message("WIFI CLEAR REQUEST", "PROCESSING...", "", "", "", "", MESSAGE_MS);
    } else {
        ui_message("SETTINGS RECEIVED", "CONNECTING WIFI", request.config.ssid, "", "", "", MESSAGE_MS);
    }
    return 0;
}

static const struct ble_gatt_svc_def gatt_services[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &provisioning_service_uuid.u,
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = &provisioning_config_uuid.u,
                .access_cb = config_characteristic_access,
                .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC |
                         BLE_GATT_CHR_F_WRITE_AUTHEN,
            },
            {0},
        },
    },
    {0},
};

static int gap_event_handler(struct ble_gap_event *event, void *arg)
{
    (void)arg;
    switch (event->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (event->connect.status == 0) {
            ui_message("PHONE CONNECTED", "PAIRING...", "", "", "", "", 0);
            (void)ble_gap_security_initiate(event->connect.conn_handle);
        } else {
            start_advertising();
        }
        return 0;
    case BLE_GAP_EVENT_DISCONNECT:
        if (wifi_configured) {
            ui_home(); /* back to the pages; pairing again is only needed to change settings */
        } else if (strlen(device_name) > 0) {
            char payload[64];
            snprintf(payload, sizeof(payload), "%s|7A2E00012B3C4D5E8F90123456789ABC",
                     device_name);
            esp_qrcode_config_t cfg = ESP_QRCODE_CONFIG_DEFAULT();
            cfg.max_qrcode_version = 4;
            cfg.display_func = ui_qr;
            ESP_ERROR_CHECK(esp_qrcode_generate(&cfg, payload));
        }
        start_advertising();
        return 0;
    case BLE_GAP_EVENT_PASSKEY_ACTION: {
        struct ble_sm_io io = {0};
        if (event->passkey.params.action == BLE_SM_IOACT_DISP) {
            io.action = BLE_SM_IOACT_DISP;
            io.passkey = esp_random() % 1000000;
            char passkey[7];
            snprintf(passkey, sizeof(passkey), "%06" PRIu32, io.passkey);
            ui_message("ENTER PASSKEY", "ON YOUR PHONE", "", passkey, "", "", 0);
            ESP_LOGI(TAG, "BLE passkey displayed on OLED");
            return ble_sm_inject_io(event->passkey.conn_handle, &io);
        }
        return BLE_HS_EAPP;
    }
    case BLE_GAP_EVENT_ENC_CHANGE:
        if (event->enc_change.status == 0) {
            ui_message("PHONE PAIRED", "SEND WIFI DATA", "", "", "", "", 0);
        }
        return 0;
    case BLE_GAP_EVENT_REPEAT_PAIRING: {
        struct ble_gap_conn_desc desc;
        if (ble_gap_conn_find(event->repeat_pairing.conn_handle, &desc) == 0) {
            ble_store_util_delete_peer(&desc.peer_id_addr);
        }
        return BLE_GAP_REPEAT_PAIRING_RETRY;
    }
    default:
        return 0;
    }
}

static void advertise_sync(void)
{
    int rc = ble_hs_id_infer_auto(0, &own_addr_type);
    if (rc != 0) {
        ESP_LOGE(TAG, "Unable to infer BLE address type: %d", rc);
        return;
    }
    start_advertising();
}

static void start_advertising(void)
{
    struct ble_hs_adv_fields fields = {0};
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    fields.uuids128 = (ble_uuid128_t *)&provisioning_service_uuid;
    fields.num_uuids128 = 1;
    fields.uuids128_is_complete = 1;

    int rc = ble_gap_adv_set_fields(&fields);
    if (rc != 0) {
        ESP_LOGE(TAG, "Unable to set BLE advertising data: %d", rc);
        return;
    }
    struct ble_hs_adv_fields scan_response = {0};
    scan_response.name = (const uint8_t *)device_name;
    scan_response.name_len = strlen(device_name);
    scan_response.name_is_complete = 1;
    rc = ble_gap_adv_rsp_set_fields(&scan_response);
    if (rc != 0) {
        ESP_LOGE(TAG, "Unable to set BLE scan response data: %d", rc);
        return;
    }
    struct ble_gap_adv_params params = {0};
    params.conn_mode = BLE_GAP_CONN_MODE_UND;
    params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    rc = ble_gap_adv_start(own_addr_type, NULL, BLE_HS_FOREVER, &params,
                           gap_event_handler, NULL);
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        ESP_LOGE(TAG, "Unable to start BLE advertising: %d", rc);
    }
}

static void nimble_host_task(void *arg)
{
    (void)arg;
    nimble_port_run();
    nimble_port_freertos_deinit();
}

static void start_ble_provisioning(void)
{
    uint8_t mac[6];
    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
    snprintf(device_name, sizeof(device_name), "MM-WR-%02X%02X%02X",
             mac[3], mac[4], mac[5]);

    char qr_payload[64];
    snprintf(qr_payload, sizeof(qr_payload), "%s|7A2E00012B3C4D5E8F90123456789ABC",
             device_name);
    esp_qrcode_config_t qr_config = ESP_QRCODE_CONFIG_DEFAULT();
    qr_config.max_qrcode_version = 4;
    qr_config.qrcode_ecc_level = ESP_QRCODE_ECC_LOW;
    qr_config.display_func = ui_qr;
    ESP_ERROR_CHECK(esp_qrcode_generate(&qr_config, qr_payload));

    ESP_ERROR_CHECK(nimble_port_init());
    ble_hs_cfg.reset_cb = NULL;
    ble_hs_cfg.sync_cb = advertise_sync;
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 1;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    ble_svc_gap_init();
    ESP_ERROR_CHECK(ble_svc_gap_device_name_set(device_name));
    ble_svc_gatt_init();
    ESP_ERROR_CHECK(ble_gatts_count_cfg(gatt_services));
    ESP_ERROR_CHECK(ble_gatts_add_svcs(gatt_services));
    ble_store_config_init();
    nimble_port_freertos_init(nimble_host_task);
    ESP_LOGI(TAG, "BLE provisioning active: %s", device_name);
}

static bool load_saved_config(provisioning_config_t *config)
{
    nvs_handle_t nvs;
    if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &nvs) != ESP_OK) return false;

    size_t ssid_len = sizeof(config->ssid);
    size_t password_len = sizeof(config->password);
    size_t host_len = sizeof(config->broker_host);
    uint16_t port = 0;
    esp_err_t err = nvs_get_str(nvs, NVS_KEY_SSID, config->ssid, &ssid_len);
    if (err == ESP_OK) err = nvs_get_str(nvs, NVS_KEY_PASSWORD, config->password, &password_len);
    if (err == ESP_OK) err = nvs_get_str(nvs, NVS_KEY_HOST, config->broker_host, &host_len);
    if (err == ESP_OK) err = nvs_get_u16(nvs, NVS_KEY_PORT, &port);
    nvs_close(nvs);
    if (err != ESP_OK || port == 0 || !valid_broker_host(config->broker_host)) return false;
    config->broker_port = port;
    return config->ssid[0] != '\0';
}

static bool load_device_id_from_certificate(void)
{
    mbedtls_x509_crt cert;
    mbedtls_x509_crt_init(&cert);
    int ret = mbedtls_x509_crt_parse(&cert, (const unsigned char *)tls_device_cert,
                                     strlen(tls_device_cert) + 1);
    if (ret != 0) {
        ESP_LOGE(TAG, "Cannot parse device certificate for MQTT topic identity: -0x%04X",
                 (unsigned)-ret);
        mbedtls_x509_crt_free(&cert);
        return false;
    }

    bool found = false;
    for (const mbedtls_x509_name *name = &cert.subject; name; name = name->next) {
        if (name->oid.len != MBEDTLS_OID_SIZE(MBEDTLS_OID_AT_CN) ||
            memcmp(name->oid.p, MBEDTLS_OID_AT_CN, name->oid.len) != 0 ||
            name->val.len == 0 || name->val.len > DEVICE_ID_MAX_LEN) {
            continue;
        }

        bool safe_topic_id = true;
        for (size_t i = 0; i < name->val.len; ++i) {
            unsigned char c = name->val.p[i];
            if (!(isalnum(c) || c == '-' || c == '_' || c == '.')) {
                safe_topic_id = false;
                break;
            }
        }
        if (!safe_topic_id) continue;

        memcpy(device_id, name->val.p, name->val.len);
        device_id[name->val.len] = '\0';
        found = true;
        break;
    }
    mbedtls_x509_crt_free(&cert);

    if (!found) {
        ESP_LOGE(TAG, "Device certificate has no usable common name for the alert topic");
        return false;
    }

    int alert_len = snprintf(alert_topic, sizeof(alert_topic), "mm/fixed/%s/alert", device_id);
    int status_len = snprintf(status_topic, sizeof(status_topic), "mm/fixed/%s/status", device_id);
    if (alert_len < 0 || (size_t)alert_len >= sizeof(alert_topic) ||
        status_len < 0 || (size_t)status_len >= sizeof(status_topic)) {
        device_id[0] = '\0';
        alert_topic[0] = '\0';
        status_topic[0] = '\0';
        ESP_LOGE(TAG, "Device certificate common name is too long for the MQTT topics");
        return false;
    }
    ESP_LOGI(TAG, "Alert topic: %s; status topic: %s", alert_topic, status_topic);
    return true;
}

static bool load_tls_credentials(void)
{
    esp_err_t err = nvs_flash_init_partition(CREDS_PARTITION);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot initialize creds partition: %s; reflash credentials",
                 esp_err_to_name(err));
        return false;
    }

    nvs_handle_t nvs;
    err = nvs_open_from_partition(CREDS_PARTITION, CREDS_NAMESPACE, NVS_READONLY, &nvs);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "No credentials namespace in creds partition: %s", esp_err_to_name(err));
        return false;
    }
    size_t key_len = sizeof(tls_device_key);
    size_t cert_len = sizeof(tls_device_cert);
    size_t ca_len = sizeof(tls_ca_cert);
    err = nvs_get_str(nvs, CREDS_KEY_PRIVATE, tls_device_key, &key_len);
    if (err == ESP_OK) err = nvs_get_str(nvs, CREDS_KEY_CERT, tls_device_cert, &cert_len);
    if (err == ESP_OK) err = nvs_get_str(nvs, CREDS_KEY_CA, tls_ca_cert, &ca_len);
    nvs_close(nvs);
    if (err != ESP_OK || key_len <= 1 || cert_len <= 1 || ca_len <= 1) {
        ESP_LOGE(TAG, "Credentials are incomplete or exceed the firmware buffer limit");
        return false;
    }
    if (!load_device_id_from_certificate()) {
        ESP_LOGW(TAG, "MQTT can connect, but periodic alerts are disabled without a usable certificate CN");
    }
    tls_credentials_ready = true;
    ESP_LOGI(TAG, "Loaded TLS credentials from the read-only creds partition");
    return true;
}

static esp_err_t save_config(const provisioning_config_t *config)
{
    nvs_handle_t nvs;
    ESP_RETURN_ON_ERROR(nvs_open(NVS_NAMESPACE, NVS_READWRITE, &nvs), TAG,
                        "cannot open NVS configuration");
    esp_err_t err = nvs_set_str(nvs, NVS_KEY_SSID, config->ssid);
    if (err == ESP_OK) err = nvs_set_str(nvs, NVS_KEY_PASSWORD, config->password);
    if (err == ESP_OK) err = nvs_set_str(nvs, NVS_KEY_HOST, config->broker_host);
    if (err == ESP_OK) err = nvs_set_u16(nvs, NVS_KEY_PORT, config->broker_port);
    if (err == ESP_OK) err = nvs_commit(nvs);
    nvs_close(nvs);
    return err;
}

static esp_err_t clear_saved_wifi_credentials(void)
{
    nvs_handle_t nvs;
    esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READWRITE, &nvs);
    if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
    ESP_RETURN_ON_ERROR(err, TAG, "cannot open NVS configuration");
    err = nvs_erase_key(nvs, NVS_KEY_SSID);
    if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
    if (err == ESP_OK) {
        err = nvs_erase_key(nvs, NVS_KEY_PASSWORD);
        if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
    }
    if (err == ESP_OK) err = nvs_commit(nvs);
    nvs_close(nvs);
    return err;
}

/* What the OLED's gateway page shows (ui.c). */
static portMUX_TYPE link_lock = portMUX_INITIALIZER_UNLOCKED;
static char link_ssid[33];
static char link_gateway[64];
static char link_status[24];

static void set_link(const char *ssid, const char *gateway, const char *status)
{
    taskENTER_CRITICAL(&link_lock);
    if (ssid) strlcpy(link_ssid, ssid, sizeof(link_ssid));
    if (gateway) strlcpy(link_gateway, gateway, sizeof(link_gateway));
    if (status) strlcpy(link_status, status, sizeof(link_status));
    taskEXIT_CRITICAL(&link_lock);
}

static void link_info(ui_link_t *out)
{
    out->wifi = wifi_has_ip;
    out->mqtt = wifi_has_ip && mqtt_connected;
    taskENTER_CRITICAL(&link_lock);
    strlcpy(out->ssid, link_ssid, sizeof(out->ssid));
    strlcpy(out->gateway, link_gateway, sizeof(out->gateway));
    strlcpy(out->status, link_status, sizeof(out->status));
    taskEXIT_CRITICAL(&link_lock);
    if (!out->wifi) return;
    wifi_ap_record_t ap;
    if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) out->rssi = ap.rssi;
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    esp_netif_ip_info_t ip;
    if (netif && esp_netif_get_ip_info(netif, &ip) == ESP_OK) {
        snprintf(out->ip, sizeof(out->ip), IPSTR, IP2STR(&ip.ip));
    }
}

/* A connection message: over the current page for a few seconds, and kept as the gateway
 * page's status line. */
static void show_network(const char *status, const char *l1, const char *l2, const char *l3)
{
    set_link(NULL, NULL, status);
    ui_message(l1, l2, l3, "", "", "", MESSAGE_MS);
}

static void show_connected(void)
{
    set_link(NULL, NULL, "MQTT REACHABLE");
    ui_home();
}

static void mqtt_event_handler(void *handler_args, esp_event_base_t base,
                               int32_t event_id, void *event_data)
{
    (void)handler_args;
    (void)base;
    esp_mqtt_event_handle_t event = event_data;
    switch ((esp_mqtt_event_id_t)event_id) {
    case MQTT_EVENT_CONNECTED:
        if (!mqtt_connected) elog_add("MQTT CONNECTED");
        mqtt_connected = true;
        ESP_LOGI(TAG, "MQTT broker accepted CONNECT (CONNACK received)");
        /* Retained, so the gateway learns presence on subscribe; the LWT replaces it on loss.
         * Enqueued, not published: this runs on the MQTT task. */
        if (esp_mqtt_client_enqueue(event->client, status_topic, STATUS_ONLINE, 0, 1, 1, true) < 0) {
            ESP_LOGW(TAG, "Cannot queue the online status");
        }
        /* The session is clean, so the subscription is made again on every connect. */
        if (ecg_stream_command_topic()[0] &&
            esp_mqtt_client_subscribe(event->client, ecg_stream_command_topic(), 1) < 0) {
            ESP_LOGW(TAG, "Cannot subscribe to %s", ecg_stream_command_topic());
        }
        ecg_stream_connection(true);
        if (wifi_has_ip) show_connected();
        break;
    case MQTT_EVENT_DATA:
        /* Only the command topic is subscribed. A command arrives in one piece; a fragment or an
         * oversized one is dropped here, unread. */
        if (event->topic_len == (int)strlen(ecg_stream_command_topic()) &&
            !strncmp(event->topic, ecg_stream_command_topic(), event->topic_len)) {
            if (event->current_data_offset != 0 || event->data_len != event->total_data_len ||
                event->data_len > ECG_CMD_MAX_BYTES) {
                ESP_LOGW(TAG, "Command of %d B dropped (fragmented or over %d B)", event->total_data_len,
                         ECG_CMD_MAX_BYTES);
            } else {
                ecg_stream_command(event->data, (size_t)event->data_len);
            }
        }
        break;
    case MQTT_EVENT_ERROR:
        ecg_stream_connection(false);
        if (mqtt_connected) elog_add("MQTT LOST");
        mqtt_connected = false;
        if (!wifi_has_ip) break;
        ESP_LOGW(TAG, "MQTT broker connection failed");
        show_network("MQTT CHECK FAILED", "WIFI CONNECTED", "MQTT CHECK FAILED", "RETRYING...");
        break;
    case MQTT_EVENT_DISCONNECTED:
        ecg_stream_connection(false);
        if (mqtt_connected) elog_add("MQTT LOST");
        mqtt_connected = false;
        if (wifi_has_ip) show_network("MQTT DISCONNECTED", "WIFI CONNECTED", "MQTT DISCONNECTED", "RETRYING...");
        break;
    default:
        break;
    }
}

static void IRAM_ATTR alert_button_isr(void *arg)
{
    (void)arg;
    BaseType_t woken = pdFALSE;
    if (alert_task_handle) xTaskNotifyFromISR(alert_task_handle, ALERT_BUTTON, eSetBits, &woken);
    portYIELD_FROM_ISR(woken);
}

/* The model's latest alert, handed from the model task to the alert task. */
static portMUX_TYPE model_alert_lock = portMUX_INITIALIZER_UNLOCKED;
static edge_alert_t model_alert;

static void on_model_alert(const edge_alert_t *alert)
{
    taskENTER_CRITICAL(&model_alert_lock);
    model_alert = *alert;
    taskEXIT_CRITICAL(&model_alert_lock);
    if (alert_task_handle) xTaskNotify(alert_task_handle, ALERT_MODEL, eSetBits);
}

/* The last ALERT_SEGMENT_S of ECG from the sampler, or false while fewer have been sampled or the
 * sampler's clock is not anchored yet. */
static bool ecg_segment(alert_segment_t *seg, const char *label, double confidence, const char *model)
{
    static int16_t samples[ALERT_SEGMENT_S * 500];
    const ecg_frontend_t *fe = ecg_sampler_frontend();
    if (!fe || ecg_sampler_state() == ECG_STATE_ERROR) return false;
    const size_t n = (size_t)fe->fs_hz * ALERT_SEGMENT_S;
    if (n > sizeof(samples) / sizeof(samples[0])) return false;
    const uint64_t head = ecg_sampler_head();
    if (head < n) return false;
    const uint64_t first = head - n;
    int64_t start_us;
    if (ecg_sampler_copy(first, n, samples, NULL) != n || !ecg_sampler_time_us(first, &start_us)) {
        return false;
    }
    *seg = (alert_segment_t){
        .samples = samples,
        .n_samples = n,
        .fs_hz = fe->fs_hz,
        .lead = fe->lead,
        .start_us = start_us,
        .label = label,
        .confidence = confidence,
        .model = model,
    };
    return true;
}

/* Publishes one alert; returns the MQTT message id, or -1. */
static int publish_alert(uint64_t seq, const alert_segment_t *seg)
{
    char *payload = alert_build(seq, seg);
    if (!payload) {
        ESP_LOGE(TAG, "Cannot build the alert payload");
        return -1;
    }
    int message_id = -1;
    if (xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY) == pdTRUE) {
        if (mqtt_connected && wifi_has_ip && mqtt_client) {
            message_id = esp_mqtt_client_publish(mqtt_client, alert_topic, payload, 0, 1, 0);
        }
        xSemaphoreGive(mqtt_client_mutex);
    }
    if (message_id >= 0) {
        ESP_LOGI(TAG, "Published alert seq %" PRIu64 " (%s, %u samples at %u Hz, %u B) to %s (message id %d)",
                 seq, seg ? seg->label : "button stub", (unsigned)(seg ? seg->n_samples : ALERT_N_SAMPLES),
                 (unsigned)(seg ? seg->fs_hz : ALERT_FS_HZ), (unsigned)strlen(payload), alert_topic, message_id);
    }
    cJSON_free(payload);
    return message_id;
}

/* One alert per button press, and one per model alert (edge_model.c). An alert while MQTT is down
 * is dropped: buffering waits for the wearable buffer design (gaps.md). seq restarts at 0 on
 * every boot. Both carry the last 10 s of ECG; a press before 10 s have been sampled carries the
 * synthetic trace instead.
 * The alert result stays on the OLED for ALERT_SCREEN_MS over the current page (ui.c). */
static void alert_publish_task(void *arg)
{
    (void)arg;
    uint64_t seq = 0;
    for (;;) {
        uint32_t events = 0;
        if (xTaskNotifyWait(0, ALERT_BUTTON | ALERT_MODEL, &events, portMAX_DELAY) != pdTRUE) continue;
        bool button = false;
        if (events & ALERT_BUTTON) {
            vTaskDelay(pdMS_TO_TICKS(BUTTON_DEBOUNCE_MS));
            button = gpio_get_level(CONFIG_WEARABLE_ALERT_BUTTON_GPIO) == 0; /* else a bounce */
        }
        const bool model = (events & ALERT_MODEL) != 0;
        if (!button && !model) continue;
        edge_alert_t a = {0};
        if (model) {
            taskENTER_CRITICAL(&model_alert_lock);
            a = model_alert;
            taskEXIT_CRITICAL(&model_alert_lock);
        }

        if (!mqtt_connected || !wifi_has_ip || !device_id[0] || !alert_topic[0]) {
            ESP_LOGW(TAG, "%s alert while not connected; dropped", model ? "Model" : "Button");
            if (model) elog_add("ABNORMAL %s DROP", a.label);
            if (button) elog_add("BTN ALERT DROP");
            ui_message("ALERT DROPPED", "NOT CONNECTED", "", "", "", "", ALERT_SCREEN_MS);
        } else {
            char line2[24] = "", line3[24] = "";
            bool sent = false;
            if (model) {
                alert_segment_t seg;
                bool ok = false;
                if (!ecg_segment(&seg, a.label, a.confidence, ECG_MODEL_NAME)) {
                    ESP_LOGW(TAG, "Model alert (%s) dropped: no 10 s ECG segment", a.label);
                } else if (publish_alert(seq, &seg) >= 0) {
                    snprintf(line2, sizeof(line2), "%s BEATS %d%%", a.label, (int)(a.confidence * 100 + 0.5));
                    snprintf(line3, sizeof(line3), "SEQ %" PRIu64, seq++);
                    sent = ok = true;
                }
                elog_add("ABNORMAL %s %s", a.label, ok ? "SENT" : "DROP");
            }
            if (button) {
                alert_segment_t seg;
                const bool real = ecg_segment(&seg, "abnormal", 1.0, "button-0");
                const bool ok = publish_alert(seq, real ? &seg : NULL) >= 0;
                if (ok) {
                    if (!sent) snprintf(line2, sizeof(line2), "BUTTON");
                    snprintf(line3, sizeof(line3), "SEQ %" PRIu64, seq++);
                    sent = true;
                }
                elog_add("BTN ALERT %s", ok ? "SENT" : "DROP");
            }
            if (sent) {
                ui_message(model ? "ECG ALERT SENT" : "ALERT SENT", line2, line3, "", "", "", ALERT_SCREEN_MS);
            } else {
                ESP_LOGW(TAG, "Failed to queue the alert publish to %s", alert_topic);
                ui_message("ALERT DROPPED", "PUBLISH FAILED", "", "", "", "", ALERT_SCREEN_MS);
            }
        }
        if (button) {
            vTaskDelay(pdMS_TO_TICKS(BUTTON_COOLDOWN_MS));
            uint32_t ignored = 0; /* presses during the cooldown are ignored; a model alert is kept */
            if (xTaskNotifyWait(0, ALERT_BUTTON, &ignored, 0) == pdTRUE && (ignored & ALERT_MODEL)) {
                xTaskNotify(alert_task_handle, ALERT_MODEL, eSetBits);
            }
        }
    }
}

static void start_alert_button(void)
{
    const gpio_config_t button = {
        .pin_bit_mask = 1ULL << CONFIG_WEARABLE_ALERT_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .intr_type = GPIO_INTR_NEGEDGE,
    };
    ESP_ERROR_CHECK(gpio_config(&button));
    vTaskDelay(pdMS_TO_TICKS(5));
    if (gpio_get_level(CONFIG_WEARABLE_ALERT_BUTTON_GPIO) == 0) {
        ESP_LOGW(TAG, "SW1 (GPIO %d) reads pressed at start-up; check its wiring",
                 CONFIG_WEARABLE_ALERT_BUTTON_GPIO);
    }
    const esp_err_t isr = gpio_install_isr_service(0); /* the ADS1292 driver may have done it */
    if (isr != ESP_ERR_INVALID_STATE) ESP_ERROR_CHECK(isr);
    ESP_ERROR_CHECK(gpio_isr_handler_add(CONFIG_WEARABLE_ALERT_BUTTON_GPIO, alert_button_isr, NULL));
}

/* For ecg_stream.c: QoS 1, not retained, under the client mutex as the alerts are. */
static bool publish_stream(const char *topic, const char *payload)
{
    int message_id = -1;
    if (xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY) == pdTRUE) {
        if (mqtt_client && mqtt_connected) message_id = esp_mqtt_client_publish(mqtt_client, topic, payload, 0, 1, 0);
        xSemaphoreGive(mqtt_client_mutex);
    }
    return message_id >= 0;
}

static size_t stream_outbox(void)
{
    size_t size = 0;
    if (xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY) == pdTRUE) {
        if (mqtt_client) size = (size_t)esp_mqtt_client_get_outbox_size(mqtt_client);
        xSemaphoreGive(mqtt_client_mutex);
    }
    return size;
}

/* Waits outside the event loop until SNTP sets the clock, then starts MQTT. SNTP keeps
 * retrying and moves to the next server on timeout, so one dead server no longer blocks TLS. */
static void clock_sync_task(void *arg)
{
    (void)arg;
    while (time(NULL) < CLOCK_VALID_AFTER) {
        if (esp_netif_sntp_sync_wait(pdMS_TO_TICKS(CLOCK_SYNC_WAIT_MS)) != ESP_OK &&
            time(NULL) < CLOCK_VALID_AFTER) {
            ESP_LOGW(TAG, "System clock not synchronized yet; SNTP is retrying");
        }
    }
    ESP_LOGI(TAG, "System clock synchronized");
    elog_add("CLOCK SYNCED");
    clock_task_handle = NULL;
    provisioning_config_t config;
    if (wifi_has_ip && wifi_configured && load_saved_config(&config)) start_mqtt_check(&config);
    vTaskDelete(NULL);
}

static void start_mqtt_check(const provisioning_config_t *config)
{
    if (!tls_credentials_ready) {
        show_network("TLS CREDS MISSING", "WIFI CONNECTED", "TLS CREDS MISSING", "FLASH DEVICE IDENTITY");
        return;
    }
    if (time(NULL) < CLOCK_VALID_AFTER) {
        if (!sntp_started) {
            const esp_sntp_config_t sntp_config = ESP_NETIF_SNTP_DEFAULT_CONFIG_MULTIPLE(
                SNTP_SERVER_COUNT,
                ESP_SNTP_SERVER_LIST("time.google.com", "pool.ntp.org", "time.cloudflare.com"));
            esp_err_t err = esp_netif_sntp_init(&sntp_config);
            if (err != ESP_OK) {
                ESP_LOGE(TAG, "Cannot start SNTP before TLS validation: %s", esp_err_to_name(err));
                show_network("CLOCK SYNC FAILED", "WIFI CONNECTED", "CLOCK SYNC FAILED", "TLS NOT STARTED");
                return;
            }
            sntp_started = true;
        }
        show_network("SYNCING CLOCK...", "WIFI CONNECTED", "SYNCING CLOCK...", "TLS WAITS FOR TIME");
        if (!clock_task_handle &&
            xTaskCreate(clock_sync_task, "wearable_clock", 4096, NULL, 4, &clock_task_handle) != pdPASS) {
            clock_task_handle = NULL;
            ESP_LOGE(TAG, "Cannot start the clock sync task; refusing TLS connection");
            show_network("CLOCK SYNC FAILED", "WIFI CONNECTED", "CLOCK SYNC FAILED", "TLS NOT STARTED");
        }
        return;
    }
    bool start_client = false;
    xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY);
    if (!mqtt_client) {
        snprintf(mqtt_uri, sizeof(mqtt_uri), "mqtts://%s:%u", config->broker_host,
                 (unsigned)config->broker_port);
        const esp_mqtt_client_config_t mqtt_config = {
            .broker.address.uri = mqtt_uri,
            .broker.verification.certificate = tls_ca_cert,
            .broker.verification.certificate_len = strlen(tls_ca_cert) + 1,
            .broker.verification.common_name = "gateway.medmusketeer.local",
            .broker.verification.skip_cert_common_name_check = false,
            .credentials.authentication.certificate = tls_device_cert,
            .credentials.authentication.certificate_len = strlen(tls_device_cert) + 1,
            .credentials.authentication.key = tls_device_key,
            .credentials.authentication.key_len = strlen(tls_device_key) + 1,
            .session.keepalive = 20,
            .session.last_will = {
                .topic = status_topic,
                .msg = STATUS_OFFLINE,
                .qos = 1,
                .retain = 1,
            },
            .network.timeout_ms = 5000,
            .buffer.size = MQTT_BUFFER_SIZE,
            .buffer.out_size = MQTT_OUT_BUFFER_SIZE,
        };
        mqtt_client = esp_mqtt_client_init(&mqtt_config);
        if (!mqtt_client) {
            xSemaphoreGive(mqtt_client_mutex);
            show_network("MQTT INIT FAILED", "WIFI CONNECTED", "MQTT INIT FAILED", "");
            return;
        }
        ESP_ERROR_CHECK(esp_mqtt_client_register_event(mqtt_client, ESP_EVENT_ANY_ID,
                                                        mqtt_event_handler, NULL));
        start_client = true;
    }
    show_network("CHECKING MQTT...", "WIFI CONNECTED", "CHECKING MQTT...", "");
    if (start_client) ESP_ERROR_CHECK(esp_mqtt_client_start(mqtt_client));
    xSemaphoreGive(mqtt_client_mutex);
}

static void wifi_event_handler(void *arg, esp_event_base_t base,
                               int32_t event_id, void *event_data)
{
    (void)arg;
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        if (wifi_configured) ESP_ERROR_CHECK(esp_wifi_connect());
    } else if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        if (wifi_has_ip) elog_add("WIFI LOST");
        if (mqtt_connected) elog_add("MQTT LOST");
        wifi_has_ip = false;
        mqtt_connected = false;
        if (wifi_configured) {
            show_network("WIFI DISCONNECTED", "WIFI DISCONNECTED", "RETRYING...", "");
            (void)esp_wifi_connect();
        }
    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        if (!wifi_has_ip) elog_add("WIFI CONNECTED");
        wifi_has_ip = true;
        if (wifi_configured) {
            provisioning_config_t config;
            if (load_saved_config(&config)) start_mqtt_check(&config);
        }
    }
}

static void apply_config(const provisioning_config_t *config, bool persist)
{
    if (persist) {
        esp_err_t err = save_config(config);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Unable to save provisioning settings: %s", esp_err_to_name(err));
            ui_message("NVS SAVE FAILED", "CHECK FLASH", "", "", "", "", MESSAGE_MS);
            return;
        }
    }
    xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY);
    mqtt_connected = false;
    if (mqtt_client) {
        esp_mqtt_client_stop(mqtt_client);
        esp_mqtt_client_destroy(mqtt_client);
        mqtt_client = NULL;
    }
    xSemaphoreGive(mqtt_client_mutex);
    if (wifi_started) (void)esp_wifi_disconnect();
    wifi_configured = true;
    if (persist) elog_add("NEW SETTINGS");
    char gateway[sizeof(link_gateway)];
    snprintf(gateway, sizeof(gateway), "%.56s:%u", config->broker_host, (unsigned)config->broker_port);
    set_link(config->ssid, gateway, "CONNECTING WIFI");
    ui_pages_enable(true);

    wifi_config_t wifi_config = {0};
    strlcpy((char *)wifi_config.sta.ssid, config->ssid, sizeof(wifi_config.sta.ssid));
    strlcpy((char *)wifi_config.sta.password, config->password,
            sizeof(wifi_config.sta.password));
    wifi_config.sta.threshold.authmode = WIFI_AUTH_OPEN;
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
    if (!wifi_started) {
        ESP_ERROR_CHECK(esp_wifi_start());
        wifi_started = true;
    } else {
        (void)esp_wifi_connect();
    }
}

static void clear_wifi_credentials(void)
{
    wifi_configured = false;
    ui_pages_enable(false);
    set_link("", NULL, "WIFI NOT SET UP");
    wifi_has_ip = false;
    xSemaphoreTake(mqtt_client_mutex, portMAX_DELAY);
    mqtt_connected = false;
    if (mqtt_client) {
        (void)esp_mqtt_client_stop(mqtt_client);
        esp_mqtt_client_destroy(mqtt_client);
        mqtt_client = NULL;
    }
    xSemaphoreGive(mqtt_client_mutex);
    if (wifi_started) {
        (void)esp_wifi_disconnect();
        (void)esp_wifi_stop();
        wifi_started = false;
    }

    esp_err_t err = clear_saved_wifi_credentials();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Unable to clear saved Wi-Fi credentials: %s", esp_err_to_name(err));
        ui_message("WIFI CLEAR FAILED", "NVS ERROR", "", "", "", "", 0);
        return;
    }

    /* Older firmware may also have persisted the station config in Wi-Fi NVS. */
    err = esp_wifi_set_storage(WIFI_STORAGE_FLASH);
    if (err == ESP_OK) err = esp_wifi_restore();
    if (err == ESP_OK) err = esp_wifi_set_storage(WIFI_STORAGE_RAM);
    if (err == ESP_OK) err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Unable to clear Wi-Fi driver settings: %s", esp_err_to_name(err));
        ui_message("WIFI CLEAR FAILED", "WIFI RESET ERROR", "APP KEYS CLEARED", "", "", "", 0);
        return;
    }

    ui_message("WIFI CREDENTIALS", "CLEARED", "BROKER AND TLS KEPT", "", "", "", 0);
    ESP_LOGI(TAG, "Cleared Wi-Fi SSID/password; broker settings and TLS credentials were kept");
    elog_add("WIFI CLEARED");
}

static void network_task(void *arg)
{
    (void)arg;
    network_request_t request;
    for (;;) {
        if (xQueueReceive(config_queue, &request, portMAX_DELAY) == pdTRUE) {
            if (request.type == NETWORK_REQUEST_CLEAR_WIFI) clear_wifi_credentials();
            else apply_config(&request.config, true);
        }
    }
}

void fixed_path_start(void)
{
    tls_credentials_ready = load_tls_credentials();
    mqtt_client_mutex = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(mqtt_client_mutex ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(xTaskCreate(alert_publish_task, "wearable_alerts", 6144,
                                NULL, 4, &alert_task_handle) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
    edge_model_set_alert_handler(on_model_alert);
    if (device_id[0]) {
        const esp_err_t err = ecg_stream_start(device_id, publish_stream, stream_outbox);
        if (err != ESP_OK) ESP_LOGE(TAG, "On-demand ECG not started: %s", esp_err_to_name(err));
    }
    ui_set_link_source(link_info);
    start_alert_button();
    config_queue = xQueueCreate(1, sizeof(network_request_t));
    ESP_ERROR_CHECK(config_queue ? ESP_OK : ESP_ERR_NO_MEM);
    xTaskCreate(network_task, "wearable_network", 6144, NULL, 5, NULL);

    esp_netif_create_default_wifi_sta();
    wifi_init_config_t wifi_init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&wifi_init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));

    start_ble_provisioning();

    provisioning_config_t saved_config = {0};
    if (load_saved_config(&saved_config)) {
        ESP_LOGI(TAG, "Using saved Wi-Fi provisioning");
        apply_config(&saved_config, false);
    } else {
        ESP_LOGI(TAG, "Waiting for BLE Wi-Fi provisioning");
    }
}

#include "driver/gpio.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "nvs_flash.h"

#include "display.h"
#include "ecg.h"
#include "screens.h"

#if CONFIG_WEARABLE_MODE_FIXED
#include "fixed_path.h"
#endif

static const char *TAG = "wearable_app";

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    ESP_ERROR_CHECK(display_init());
    ESP_ERROR_CHECK(gpio_install_isr_service(0)); /* shared by the ADS1292R DRDY and SW1 */
    if (ecg_start() != ESP_OK) ESP_LOGE(TAG, "ECG front end not started; the ECG screen says so");
    screens_start();

#if CONFIG_WEARABLE_MODE_FIXED
    ESP_LOGI(TAG, "Fixed path build");
    fixed_path_start();
#else
    ESP_LOGI(TAG, "Mobile mode firmware is not implemented yet");
    display_show_text("MOBILE MODE", "NOT IMPLEMENTED", "", "", "", "");
#endif
}

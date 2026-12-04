#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "esp_ota_ops.h"
#include "esp_app_desc.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "esp_system.h"

#include "wifi_app.h"
#include "ota_server.h"
#include "ads1299.h"
#include "stream_server.h"

static const char *TAG = "app";

/*
 * 新固件通过 OTA 刷入后处于 PENDING_VERIFY 状态。
 * 只有确认新固件正常运行（WiFi 连接成功、服务起来）后才取消回滚，
 * 否则下次重启会回滚到上一个固件。
 */
static void mark_app_valid(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    if (esp_ota_get_state_partition(running, &state) == ESP_OK) {
        if (state == ESP_OTA_IMG_PENDING_VERIFY) {
            ESP_LOGW(TAG, "new image verified OK, cancel rollback");
            esp_ota_mark_app_valid_cancel_rollback();
        }
    }
}

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    const esp_partition_t *running = esp_ota_get_running_partition();
    const esp_app_desc_t *desc = esp_app_get_description();
    ESP_LOGI(TAG, "booted from partition: %s", running->label);
    ESP_LOGI(TAG, "app version: %s, build: %s %s", desc->version, desc->date, desc->time);

    /* lwIP 网络栈必须先初始化，HTTP 服务器（socket）和 WiFi 都依赖它 */
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    /* 先起 HTTP 服务器，WiFi 连上后立即可以访问 */
    ESP_ERROR_CHECK(ota_server_start());

    /* 连接 WiFi（内部最多阻塞 30 秒，之后后台继续重连） */
    wifi_connect();

    /* 安全网：连上路由器(STA) 或自带热点(SoftAP) 已起来（电脑可直连板子），
     * 都说明设备可远程访问 -> 取消回滚；两者都没有才重启回滚，避免失联变砖。
     * 注意：SoftAP 可用时不能触发回滚，否则无路由器场景会陷入重启循环。 */
    if (wifi_is_connected() || wifi_ap_started()) {
        mark_app_valid();
    } else {
        ESP_LOGE(TAG, "no STA and no SoftAP -> restart to roll back");
        esp_restart();
    }

    /* ADS1299 初始化：失败只告警，不影响 OTA 功能 */
    esp_err_t ads_err = ads1299_init();
    if (ads_err != ESP_OK) {
        ESP_LOGW(TAG, "ADS1299 init failed: %s", esp_err_to_name(ads_err));
    }

    ESP_LOGI(TAG, "OTA firmware ready, open http://<ip>/ in browser");

    /* TCP 数据流服务（上位机波形用，端口 8080） */
    stream_server_init();
}

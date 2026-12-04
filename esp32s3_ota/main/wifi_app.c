#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "esp_log.h"
#include "esp_event.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_mac.h"

#include "wifi_app.h"

static const char *TAG = "wifi";

#define WIFI_CONNECTED_BIT BIT0
#define WIFI_RETRY_DELAY_MS 5000

static EventGroupHandle_t s_wifi_event_group;
static int s_retry_count = 0;
static bool s_ap_started = false;

static void event_handler(void *arg, esp_event_base_t event_base,
                          int32_t event_id, void *event_data)
{
    (void)arg;
    (void)event_data;

    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        /* 无限重试，直到网络可用。reason 码能帮助诊断：
         *  15  = 4-way handshake 超时 -> 密码错误或加密方式不匹配
         *  201 = 找不到 AP -> SSID 错误 / 信号太弱 / 路由器是 5GHz
         *  202 = 认证失败 -> WPA3 等加密方式不兼容
         *  203 = 关联失败 / 205 = 无匹配 SSID 与加密方式
         */
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)event_data;
        s_retry_count++;
        ESP_LOGW(TAG, "disconnected, reason=%d, retry #%d", d->reason, s_retry_count);
        vTaskDelay(pdMS_TO_TICKS(WIFI_RETRY_DELAY_MS));
        esp_wifi_connect();
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "got ip: " IPSTR, IP2STR(&event->ip_info.ip));
        s_retry_count = 0;
        xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_AP_STACONNECTED) {
        wifi_event_ap_staconnected_t *e = (wifi_event_ap_staconnected_t *)event_data;
        ESP_LOGI(TAG, "SoftAP: station joined " MACSTR, MAC2STR(e->mac));
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_AP_STADISCONNECTED) {
        wifi_event_ap_stadisconnected_t *e = (wifi_event_ap_stadisconnected_t *)event_data;
        ESP_LOGI(TAG, "SoftAP: station left " MACSTR, MAC2STR(e->mac));
    }
}

void wifi_connect(void)
{
    s_wifi_event_group = xEventGroupCreate();

    /* 注意：esp_netif_init() 和 esp_event_loop_create_default()
     * 已在 app_main 中提前调用，这里不再重复初始化。 */
    esp_netif_create_default_wifi_sta();
    /* AP netif：自带热点，无路由器时电脑直连（默认 IP 192.168.4.1，自带 DHCP 服务） */
    esp_netif_create_default_wifi_ap();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_STA_GOT_IP, &event_handler, NULL, NULL));

    wifi_config_t sta_config = {
        .sta = {
            .ssid = CONFIG_ESP_WIFI_SSID,
            .password = CONFIG_ESP_WIFI_PASSWORD,
            /* 门槛设为 OPEN：允许连接任意加密方式（WPA2/WPA3/混合），
             * 实际加密方式由 AP 决定。避免 WPA3-only 网络被过滤掉。 */
            .threshold.authmode = WIFI_AUTH_OPEN,
        },
    };

    wifi_config_t ap_config = {
        .ap = {
            .ssid = CONFIG_ESP_WIFI_AP_SSID,
            .password = CONFIG_ESP_WIFI_AP_PASSWORD,
            .ssid_len = 0,
            .channel = 6,
            .max_connection = 4,
            .authmode = WIFI_AUTH_WPA2_PSK,
        },
    };

    ESP_LOGI(TAG, "connecting to SSID \"%s\"", CONFIG_ESP_WIFI_SSID);
    /* APSTA：既连路由器(STA)，又广播自带热点(AP)。
     * APSTA 下 AP 信道会自动跟随 STA 所连信道。 */
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_APSTA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &sta_config));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &ap_config));
    ESP_ERROR_CHECK(esp_wifi_start());
    s_ap_started = true;
    ESP_LOGI(TAG, "SoftAP up: SSID \"%s\" -> http://192.168.4.1/",
             CONFIG_ESP_WIFI_AP_SSID);

    EventBits_t bits = xEventGroupWaitBits(
        s_wifi_event_group,
        WIFI_CONNECTED_BIT,
        pdFALSE, pdFALSE,
        pdMS_TO_TICKS(30000));

    if (bits & WIFI_CONNECTED_BIT) {
        ESP_LOGI(TAG, "connected to %s", CONFIG_ESP_WIFI_SSID);
    } else {
        ESP_LOGW(TAG, "STA not connected within 30s, keep retrying in background "
                      "(SoftAP 仍可用)");
    }
}

bool wifi_is_connected(void)
{
    if (s_wifi_event_group == NULL) {
        return false;
    }
    return (xEventGroupGetBits(s_wifi_event_group) & WIFI_CONNECTED_BIT) != 0;
}

bool wifi_ap_started(void)
{
    return s_ap_started;
}

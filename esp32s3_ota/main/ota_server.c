#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_http_server.h"
#include "esp_ota_ops.h"
#include "esp_app_desc.h"

#include "ota_server.h"
#include "ads1299.h"
#include "stream_server.h"
#include "wifi_app.h"

static const char *TAG = "ota_server";

#define OTA_BUF_SIZE 4096
#define OTA_SERVER_STACK_SIZE 16384
static char s_ota_buf[OTA_BUF_SIZE];

static const char INDEX_HTML[] =
    "<!DOCTYPE html>"
    "<html lang=\"zh\">"
    "<head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>ESP32-S3 OTA</title>"
    "<style>"
    "body{font-family:'Microsoft YaHei',sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#222}"
    "h1{font-size:22px}fieldset{border:1px solid #ccc;border-radius:8px;padding:20px}"
    "legend{font-weight:bold}#info{background:#f5f5f5;padding:10px;border-radius:6px;margin:12px 0;font-size:13px}"
    "progress{width:100%;height:18px;margin:12px 0}"
    "button{background:#1a73e8;color:#fff;border:none;padding:10px 24px;border-radius:6px;font-size:15px}"
    "button:disabled{background:#999}#status{margin-top:12px;font-size:14px;white-space:pre-wrap}"
    "</style></head><body>"
    "<h1>ESP32-S3 OTA 升级</h1>"
    "<fieldset><legend>固件升级</legend>"
    "<div id=\"info\">加载中...</div>"
    "<p>选择固件文件（build/esp32s3_ota.bin），点击升级。升级完成后设备会自动重启。</p>"
    "<input type=\"file\" id=\"fw\" accept=\".bin\">"
    "<button id=\"btn\" onclick=\"upload()\">开始升级</button>"
    "<progress id=\"bar\" max=\"100\" value=\"0\"></progress>"
    "<div id=\"status\"></div>"
    "</fieldset>"
    "<script>"
    "function upload(){"
    "var f=document.getElementById('fw').files[0];"
    "if(!f){alert('请先选择 .bin 固件文件');return;}"
    "var xhr=new XMLHttpRequest();"
    "xhr.open('POST','/ota',true);"
    "xhr.setRequestHeader('Content-Type','application/octet-stream');"
    "xhr.upload.onprogress=function(e){if(e.lengthComputable){document.getElementById('bar').value=(e.loaded/e.total*100);}};"
    "xhr.onload=function(){document.getElementById('status').textContent='HTTP '+xhr.status+': '+xhr.responseText;document.getElementById('btn').disabled=false;};"
    "xhr.onerror=function(){document.getElementById('status').textContent='上传失败，请检查连接';document.getElementById('btn').disabled=false;};"
    "document.getElementById('btn').disabled=true;"
    "document.getElementById('status').textContent='上传中...';"
    "xhr.send(f);"
    "}"
    "async function loadInfo(){"
    "try{var r=await fetch('/api/info');var j=await r.json();"
    "document.getElementById('info').textContent='固件版本: '+j.version+' | 当前分区: '+j.slot+' | 构建时间: '+j.date+' '+j.time+' | 地址: '+location.host;"
    "}catch(e){document.getElementById('info').textContent='无法获取设备信息';}"
    "}"
    "loadInfo();setInterval(loadInfo,5000);"
    "</script>"
    "</body></html>";

static esp_err_t index_get_handler(httpd_req_t *req)
{
    httpd_resp_set_type(req, "text/html");
    httpd_resp_sendstr(req, INDEX_HTML);
    return ESP_OK;
}

static esp_err_t info_get_handler(httpd_req_t *req)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    const esp_app_desc_t *desc = esp_app_get_description();

    char buf[320];
    snprintf(buf, sizeof(buf),
             "{\"version\":\"%s\",\"slot\":\"%s\",\"date\":\"%s\",\"time\":\"%s\","
             "\"ap_ssid\":\"%s\",\"ap_up\":%d,\"sta_up\":%d}",
             desc->version, running->label, desc->date, desc->time,
             CONFIG_ESP_WIFI_AP_SSID, wifi_ap_started() ? 1 : 0,
             wifi_is_connected() ? 1 : 0);

    httpd_resp_set_type(req, "application/json");
    httpd_resp_sendstr(req, buf);
    return ESP_OK;
}

static esp_err_t drdy_scan_get_handler(httpd_req_t *req)
{
    int low = -1, trans = -1;
    ads1299_drdy_scan(&low, &trans);

    char buf[128];
    snprintf(buf, sizeof(buf),
             "{\"drdy_low_samples\":%d,\"drdy_transitions\":%d,\"drdy_low_pct\":%d}",
             low, trans, low * 100 / 10000);

    httpd_resp_set_type(req, "application/json");
    httpd_resp_sendstr(req, buf);
    return ESP_OK;
}

static esp_err_t ads_info_get_handler(httpd_req_t *req)
{
    int32_t ch[8];
    uint8_t st[3];
    int fresh_read = 0;
    uint8_t regs[4] = {0, 0, 0, 0};
    uint8_t raw[27];
    uint8_t rreg_val = 0;

    /* 支持 /api/ads?reset=1：远程重新复位并探测 ADS1299 */
    char query[64] = {0};
    char val[8] = {0};
    if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK) {
        if (httpd_query_key_value(query, "mode", val, sizeof(val)) == ESP_OK) {
            int mode = atoi(val);
            if (mode == 0 || mode == 1) {
                ESP_LOGI(TAG, "remote SPI mode switch to %d", mode);
                ads1299_reinit_with_mode(mode);
            }
        } else if (httpd_query_key_value(query, "reset", val, sizeof(val)) == ESP_OK &&
                   strcmp(val, "1") == 0) {
            ESP_LOGI(TAG, "remote ADS1299 re-init requested");
            ads1299_reinit();
        }
        if (httpd_query_key_value(query, "read", val, sizeof(val)) == ESP_OK &&
            strcmp(val, "1") == 0) {
            fresh_read = 1;
        }
        if (httpd_query_key_value(query, "regs", val, sizeof(val)) == ESP_OK &&
            strcmp(val, "1") == 0) {
            ads1299_readback_regs(regs);
        }
        char regstr[8] = {0}, valstr[8] = {0};
        if (httpd_query_key_value(query, "rreg", regstr, sizeof(regstr)) == ESP_OK) {
            unsigned addr = 0;
            if (sscanf(regstr, "0x%X", &addr) == 1) {
                rreg_val = ads1299_read_single_reg((uint8_t)addr);
            }
        }
        /* 调试：?reg=0x0D&val=0x65 热写入寄存器 */
        if (httpd_query_key_value(query, "reg", regstr, sizeof(regstr)) == ESP_OK &&
            httpd_query_key_value(query, "val", valstr, sizeof(valstr)) == ESP_OK) {
            unsigned addr = 0, v = 0;
            if (sscanf(regstr, "0x%X", &addr) == 1 && sscanf(valstr, "0x%X", &v) == 1) {
                ESP_LOGI(TAG, "debug write reg 0x%02X = 0x%02X", (unsigned)addr, (unsigned)v);
                ads1299_debug_write_reg((uint8_t)addr, (uint8_t)v);
            }
        }
    }

    if (fresh_read) {
        ads1299_read_frame_now(ch, st);
    } else {
        ads1299_get_last_sample(ch, st);
    }
    ads1299_get_raw_frame(raw);

    char buf[768];
    snprintf(buf, sizeof(buf),
             "{\"comms_ok\":%s,\"spi_ok\":%s,\"spi_mode\":%d,\"id\":\"0x%02X\","
             "\"config1\":\"0x%02X\",\"config2\":\"0x%02X\",\"config3\":\"0x%02X\",\"ch1set\":\"0x%02X\","
             "\"reg_readback\":[\"0x%02X\",\"0x%02X\",\"0x%02X\",\"0x%02X\"],"
             "\"rreg\":\"0x%02X\","
             "\"stream\":{\"accepts\":%u,\"frames\":%u,\"errors\":%u},"
             "\"raw\":\"%02X%02X%02X %02X%02X%02X %02X%02X%02X %02X%02X%02X %02X%02X%02X %02X%02X%02X %02X%02X%02X %02X%02X%02X | %02X%02X%02X\","
             "\"reset_pin\":%d,\"start_pin\":%d,"
             "\"samples\":%u,\"ch\":[%ld,%ld,%ld,%ld,%ld,%ld,%ld,%ld],\"status\":[%u,%u,%u]}",
             ads1299_comms_ok() ? "true" : "false",
             ads1299_spi_ok() ? "true" : "false",
             ads1299_spi_mode(),
             ads1299_reg_id(),
             ads1299_reg_config1(), ads1299_reg_config2(), ads1299_reg_config3(), ads1299_reg_ch1set(),
             regs[0], regs[1], regs[2], regs[3],
             rreg_val,
             (unsigned)stream_accept_count(), (unsigned)stream_frame_count(), (unsigned)stream_error_count(),
             raw[0], raw[1], raw[2], raw[3], raw[4], raw[5],
             raw[6], raw[7], raw[8], raw[9], raw[10], raw[11],
             raw[12], raw[13], raw[14], raw[15], raw[16], raw[17],
             raw[18], raw[19], raw[20], raw[21], raw[22], raw[23],
             raw[24], raw[25], raw[26],
             ads1299_pin_reset(), ads1299_pin_start(),
             (unsigned)ads1299_sample_count(),
             (long)ch[0], (long)ch[1], (long)ch[2], (long)ch[3],
             (long)ch[4], (long)ch[5], (long)ch[6], (long)ch[7],
             st[0], st[1], st[2]);

    httpd_resp_set_type(req, "application/json");
    httpd_resp_sendstr(req, buf);
    return ESP_OK;
}

static esp_err_t wave_get_handler(httpd_req_t *req)
{
    int32_t w[ADS1299_WAVE_LEN];
    int channel = 0;
    char query[64] = {0};
    char val[8] = {0};
    if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
        httpd_query_key_value(query, "ch", val, sizeof(val)) == ESP_OK) {
        channel = atoi(val) - 1;
    }
    ads1299_get_wave(channel, w);

    char *buf = malloc(1024);
    if (!buf) {
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "oom");
        return ESP_FAIL;
    }
    int pos = snprintf(buf, 1024, "{\"ch1\":[");
    for (int i = 0; i < ADS1299_WAVE_LEN; i++) {
        pos += snprintf(buf + pos, 1024 - pos, "%s%ld", i ? "," : "", (long)w[i]);
    }
    snprintf(buf + pos, 1024 - pos, "]}");

    httpd_resp_set_type(req, "application/json");
    httpd_resp_sendstr(req, buf);
    free(buf);
    return ESP_OK;
}

static esp_err_t pin_test_get_handler(httpd_req_t *req)
{
    int r_hi = -1, r_lo = -1, s_hi = -1, s_lo = -1;
    ads1299_pin_test(&r_hi, &r_lo, &s_hi, &s_lo);

    char buf[128];
    snprintf(buf, sizeof(buf),
             "{\"gpio5_hi\":%d,\"gpio5_lo\":%d,\"gpio4_hi\":%d,\"gpio4_lo\":%d,\"drdy_pin\":%d}",
             r_hi, r_lo, s_hi, s_lo, ads1299_pin_drdy());

    httpd_resp_set_type(req, "application/json");
    httpd_resp_sendstr(req, buf);
    return ESP_OK;
}

/*
 * OTA 上传接口：POST /ota，请求体为原始固件二进制（application/octet-stream）。
 * 浏览器页面和 upload_ota.py 均按此协议上传。
 */
static esp_err_t ota_post_handler(httpd_req_t *req)
{
    ESP_LOGI(TAG, "OTA upload: %d bytes", req->content_len);

    if (req->content_len <= 0) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "empty body");
        return ESP_FAIL;
    }

    const esp_partition_t *update = esp_ota_get_next_update_partition(NULL);
    if (update == NULL) {
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "no OTA partition found");
        return ESP_FAIL;
    }
    if ((size_t)req->content_len > update->size) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "firmware too large for OTA partition");
        return ESP_FAIL;
    }

    esp_ota_handle_t ota_handle = 0;
    esp_err_t err = esp_ota_begin(update, OTA_SIZE_UNKNOWN, &ota_handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_begin failed: %s", esp_err_to_name(err));
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "OTA begin failed");
        return ESP_FAIL;
    }

    int remaining = req->content_len;
    int timeout_count = 0;
    while (remaining > 0) {
        int to_read = (remaining < OTA_BUF_SIZE) ? remaining : OTA_BUF_SIZE;
        int n = httpd_req_recv(req, s_ota_buf, to_read);
        if (n == HTTPD_SOCK_ERR_TIMEOUT) {
            if (++timeout_count > 5) {
                ESP_LOGE(TAG, "upload stalled, aborting");
                esp_ota_abort(ota_handle);
                httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "upload timed out");
                return ESP_FAIL;
            }
            continue; /* 慢速网络，继续等待数据 */
        }
        timeout_count = 0;
        if (n <= 0) {
            ESP_LOGE(TAG, "recv error: %d", n);
            esp_ota_abort(ota_handle);
            httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "connection lost");
            return ESP_FAIL;
        }
        err = esp_ota_write(ota_handle, s_ota_buf, n);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "esp_ota_write failed: %s", esp_err_to_name(err));
            esp_ota_abort(ota_handle);
            httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "OTA write failed");
            return ESP_FAIL;
        }
        remaining -= n;
    }

    err = esp_ota_end(ota_handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_end failed (invalid image?): %s", esp_err_to_name(err));
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "invalid firmware image");
        return ESP_FAIL;
    }

    err = esp_ota_set_boot_partition(update);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_set_boot_partition failed: %s", esp_err_to_name(err));
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "set boot partition failed");
        return ESP_FAIL;
    }

    httpd_resp_sendstr(req, "OTA success, rebooting...");
    ESP_LOGW(TAG, "OTA success, rebooting...");
    vTaskDelay(pdMS_TO_TICKS(1000));
    esp_restart();
    return ESP_OK; /* unreachable */
}

esp_err_t ota_server_start(void)
{
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.server_port = 80;
    cfg.stack_size = OTA_SERVER_STACK_SIZE;
    cfg.recv_wait_timeout = 30; /* 上传大文件时放宽接收超时 */

    httpd_handle_t server = NULL;
    if (httpd_start(&server, &cfg) != ESP_OK) {
        ESP_LOGE(TAG, "httpd start failed");
        return ESP_FAIL;
    }

    static const httpd_uri_t uris[] = {
        { .uri = "/",         .method = HTTP_GET,  .handler = index_get_handler, .user_ctx = NULL },
        { .uri = "/api/info", .method = HTTP_GET,  .handler = info_get_handler,  .user_ctx = NULL },
        { .uri = "/api/ads",  .method = HTTP_GET,  .handler = ads_info_get_handler, .user_ctx = NULL },
        { .uri = "/api/pintest", .method = HTTP_GET, .handler = pin_test_get_handler, .user_ctx = NULL },
        { .uri = "/api/drdyscan", .method = HTTP_GET, .handler = drdy_scan_get_handler, .user_ctx = NULL },
        { .uri = "/api/wave",   .method = HTTP_GET,  .handler = wave_get_handler,   .user_ctx = NULL },
        { .uri = "/ota",      .method = HTTP_POST, .handler = ota_post_handler,  .user_ctx = NULL },
    };

    for (size_t i = 0; i < sizeof(uris) / sizeof(uris[0]); i++) {
        if (httpd_register_uri_handler(server, &uris[i]) != ESP_OK) {
            ESP_LOGE(TAG, "register uri %s failed", uris[i].uri);
            httpd_stop(server);
            return ESP_FAIL;
        }
    }

    ESP_LOGI(TAG, "OTA server ready: http://<device-ip>/");
    return ESP_OK;
}

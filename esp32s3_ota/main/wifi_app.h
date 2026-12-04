#pragma once

#include <stdbool.h>

void wifi_connect(void);

/* 是否已连上 AP 并拿到 IP（安全网用：判断 OTA 新固件是否该标记为有效） */
bool wifi_is_connected(void);

/* 板子自带热点(SoftAP)是否已启动（无路由器时电脑直连它使用，IP 192.168.4.1） */
bool wifi_ap_started(void);

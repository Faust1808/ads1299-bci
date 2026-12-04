#pragma once

#include <stdint.h>

/* 启动 TCP 流服务（端口 8080，文本 CSV 协议） */
void stream_server_init(void);

/* 向流服务推送一帧数据（采样序号 + 8 通道值），由 ADS1299 任务调用 */
void stream_send_frame(uint32_t sample_count, const int32_t ch[8]);

/* 诊断计数（供 /api/ads 展示） */
uint32_t stream_accept_count(void);
uint32_t stream_frame_count(void);
uint32_t stream_error_count(void);

#include <stdio.h>
#include <string.h>
#include <errno.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/stream_buffer.h"
#include "esp_log.h"
#include "lwip/sockets.h"

#include "stream_server.h"

static const char *TAG = "stream";

#define STREAM_PORT      8080
#define FRAME_BYTES      36   /* 4B 序号 + 8 x 4B 通道值 */
#define STREAM_BUFFER_SZ (36 * 64)

static StreamBufferHandle_t s_stream;
static volatile uint32_t s_accepts = 0;
static volatile uint32_t s_frames_sent = 0;
static volatile uint32_t s_send_errors = 0;

uint32_t stream_accept_count(void) { return s_accepts; }
uint32_t stream_frame_count(void)  { return s_frames_sent; }
uint32_t stream_error_count(void)  { return s_send_errors; }

void stream_send_frame(uint32_t sample_count, const int32_t ch[8])
{
    if (!s_stream) {
        return;
    }
    uint8_t buf[FRAME_BYTES];
    memcpy(buf, &sample_count, 4);
    for (int i = 0; i < 8; i++) {
        memcpy(buf + 4 + i * 4, &ch[i], 4);
    }
    /* 缓冲区满则丢弃新帧（实时流，允许少量丢帧） */
    xStreamBufferSend(s_stream, buf, FRAME_BYTES, 0);
}

static void stream_task(void *arg)
{
    (void)arg;

    int listen_sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (listen_sock < 0) {
        ESP_LOGE(TAG, "socket create failed");
        vTaskDelete(NULL);
        return;
    }

    int opt = 1;
    setsockopt(listen_sock, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(STREAM_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(listen_sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        ESP_LOGE(TAG, "bind %d failed", STREAM_PORT);
        close(listen_sock);
        vTaskDelete(NULL);
        return;
    }
    if (listen(listen_sock, 4) < 0) {
        ESP_LOGE(TAG, "listen failed");
        close(listen_sock);
        vTaskDelete(NULL);
        return;
    }
    ESP_LOGI(TAG, "stream server on port %d", STREAM_PORT);

    while (1) {
        struct sockaddr_in client = {0};
        socklen_t len = sizeof(client);
        int sock = accept(listen_sock, (struct sockaddr *)&client, &len);
        if (sock < 0) {
            continue;
        }
        s_accepts++;
        ESP_LOGI(TAG, "client connected");

        /* 发送超时保护：客户端卡住时不让任务永久阻塞 */
        struct timeval tv = { .tv_sec = 0, .tv_usec = 300000 };
        setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        static const char hello[] = "ADS1299STREAM1\n";
        int off = 0;
        while (off < (int)sizeof(hello) - 1) {
            int r = send(sock, hello + off, sizeof(hello) - 1 - off, 0);
            if (r < 0) {
                s_send_errors++;
                goto client_done;
            }
            off += r;
        }

        uint8_t buf[FRAME_BYTES];
        char line[128];
        while (1) {
            size_t n = xStreamBufferReceive(s_stream, buf, FRAME_BYTES, portMAX_DELAY);
            if (n != FRAME_BYTES) {
                continue;
            }

            uint32_t count;
            int32_t ch[8];
            memcpy(&count, buf, 4);
            for (int i = 0; i < 8; i++) {
                memcpy(&ch[i], buf + 4 + i * 4, 4);
            }

            int p = snprintf(line, sizeof(line), "%u,%ld,%ld,%ld,%ld,%ld,%ld,%ld,%ld\n",
                             (unsigned)count,
                             (long)ch[0], (long)ch[1], (long)ch[2], (long)ch[3],
                             (long)ch[4], (long)ch[5], (long)ch[6], (long)ch[7]);
            off = 0;
            while (off < p) {
                int r = send(sock, line + off, p - off, MSG_DONTWAIT);
                if (r < 0) {
                    if (errno == EAGAIN || errno == EWOULDBLOCK) {
                        break;   /* 客户端慢：丢弃当前帧 */
                    }
                    s_send_errors++;
                    ESP_LOGW(TAG, "client gone (send=%d), closing", r);
                    goto client_done;
                }
                off += r;
            }
            if (off >= p) {
                s_frames_sent++;
            }
        }
client_done:
        close(sock);
        ESP_LOGI(TAG, "client disconnected");
    }
}

void stream_server_init(void)
{
    s_stream = xStreamBufferCreate(STREAM_BUFFER_SZ, FRAME_BYTES);
    xTaskCreate(stream_task, "stream", 4096, NULL, 5, NULL);
}

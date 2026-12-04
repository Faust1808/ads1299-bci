#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/spi_master.h"
#include "driver/gpio.h"
#include "esp_rom_sys.h"
#include "esp_log.h"

#include "ads1299.h"
#include "stream_server.h"

static const char *TAG = "ads1299";

/* ---------------- 引脚定义（按用户板子接线） ---------------- */
#define PIN_SCLK   GPIO_NUM_12
#define PIN_MISO   GPIO_NUM_13
#define PIN_MOSI   GPIO_NUM_11
#define PIN_CS     GPIO_NUM_10
#define PIN_DRDY   GPIO_NUM_8
#define PIN_START  GPIO_NUM_4
#define PIN_RESET  GPIO_NUM_5

/* ---------------- SPI 参数 ---------------- */
#define SPI_HOST       SPI2_HOST
#define SPI_CLOCK_HZ   2000000   /* 2MHz，寄存器访问/250SPS 采样绰绰有余 */
#define SPI_MODE       1         /* ADS1299: CPOL=0, CPHA=1 */

/* ---------------- ADS1299 命令 ---------------- */
#define ADS_CMD_WAKEUP  0x02
#define ADS_CMD_STANDBY 0x04
#define ADS_CMD_RESET   0x06
#define ADS_CMD_START   0x08
#define ADS_CMD_STOP    0x0A
#define ADS_CMD_RDATAC  0x10
#define ADS_CMD_SDATAC  0x11
#define ADS_CMD_RDATA   0x12
#define ADS_CMD_RREG    0x20
#define ADS_CMD_WREG    0x40

/* ---------------- 寄存器 ---------------- */
#define ADS_REG_ID       0x00
#define ADS_REG_CONFIG1  0x01
#define ADS_REG_CONFIG2  0x02
#define ADS_REG_CONFIG3  0x03
#define ADS_REG_BIAS_SENSP 0x0D
#define ADS_REG_MISC1      0x15
/* 注意：手册文本写 CHnSET=05h~0Ch，但本板实测寄存器映射整体偏移 1：
 * 0x04+n 控制第 n+1 个输出槽位。以实测为准（0x05 -> 槽2 ... 0x0B -> 槽8）。 */
#define ADS_REG_CH1SET   0x04
#define ADS_REG_CH8SET   0x0B

#define ADS_ID_EXPECT    0x3E   /* ADS1299 器件 ID */

/* ---------------- 初始配置 ---------------- */
/* CONFIG1: 保留位=1, DAISY=0, CLK_EN=0, 保留=2h, DR=110(250SPS) */
#define ADS_CONFIG1_INIT 0x96
/* CONFIG2: 保留=6h, INT_CAL=1(内部测试信号), CAL_AMP=0(1x), CAL_FREQ=00(~1Hz) */
#define ADS_CONFIG2_INIT 0xD0
/* CONFIG3: PD_REFBUF=1(内部参考缓冲), 保留=3h,
 * BIASREF_INT=1(内部基准), PD_BIAS=1(使能 BIAS 放大器=右腿驱动) */
#define ADS_CONFIG3_INIT 0xEC
/* BIAS_SENSP: 仅在用通道 CH7/CH8 正输入参与共模感应（DRL 用）。
 * 2026-08-26: 由 0xFF 改为 0xC0——CH1~CH6 均为满码/浮空通道（未接电极或输入通路异常），
 * 参与共模感应会拖累 DRL 回路。烧录后可用 ?rreg=0x0D 回读确认实际值。 */
#define ADS_BIAS_SENSP_INIT 0xC0
/* MISC1: bit5 SRB1=1，把 SRB1 引脚接到全部通道负极（共参考导联） */
#define ADS_MISC1_INIT 0x20
/* CH1SET: 增益 24(110) + MUX=101(测试信号) */
#define ADS_CH1SET_INIT  0x65
/* 其它通道: 增益 12(101) + MUX=000(普通输入) */
#define ADS_CHnSET_INIT  0x50

#define ADS_FRAME_LEN    27      /* 8ch x 3B + 3B status */

static spi_device_handle_t s_spi;
static bool s_comms_ok = false;
static bool s_spi_ok = false;
static volatile bool s_task_paused = false;
static int s_spi_mode = SPI_MODE;
static SemaphoreHandle_t s_drdy_sem;
static uint8_t s_reg_id = 0;
static uint8_t s_reg_config1 = 0;
static uint8_t s_reg_config2 = 0;
static uint8_t s_reg_config3 = 0;
static uint8_t s_reg_ch1set = 0;

static volatile uint32_t s_sample_count = 0;
static volatile int32_t s_last_ch[8];
static volatile uint8_t s_last_status[3];
static volatile int32_t s_wave[8][ADS1299_WAVE_LEN];
static volatile uint8_t s_wave_idx = 0;
static uint8_t s_last_raw[ADS_FRAME_LEN] = {0};

/* ---------------- 底层 SPI 收发 ---------------- */

static esp_err_t spi_cmd(uint8_t cmd)
{
    spi_transaction_t t = {0};
    uint8_t tx = cmd;
    t.length = 8;
    t.tx_buffer = &tx;
    return spi_device_transmit(s_spi, &t);
}

uint8_t ads1299_read_reg(uint8_t addr, uint8_t *val)
{
    uint8_t tx[3] = { (uint8_t)(ADS_CMD_RREG | (addr & 0x1F)), 0x00, 0x00 };
    uint8_t rx[3] = { 0, 0, 0 };
    spi_transaction_t t = {0};
    t.length = 24;
    t.rxlength = 24;
    t.tx_buffer = tx;
    t.rx_buffer = rx;
    esp_err_t err = spi_device_transmit(s_spi, &t);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "RREG 0x%02X failed: %s", addr, esp_err_to_name(err));
        return 0;
    }
    if (val) *val = rx[2];
    return rx[2];
}

esp_err_t ads1299_write_reg(uint8_t addr, uint8_t val)
{
    uint8_t tx[3] = { (uint8_t)(ADS_CMD_WREG | (addr & 0x1F)), 0x00, val };
    spi_transaction_t t = {0};
    t.length = 24;
    t.tx_buffer = tx;
    esp_err_t err = spi_device_transmit(s_spi, &t);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "WREG 0x%02X failed: %s", addr, esp_err_to_name(err));
    }
    return err;
}

/* ---------------- 连续采样任务 ---------------- */

static void IRAM_ATTR drdy_isr(void *arg)
{
    BaseType_t woken = pdFALSE;
    xSemaphoreGiveFromISR(s_drdy_sem, &woken);
    if (woken) {
        portYIELD_FROM_ISR();
    }
}

static void ads1299_task(void *arg)
{
    uint8_t tx[ADS_FRAME_LEN] = {0};
    uint8_t rx[ADS_FRAME_LEN];
    int32_t ch[8];

    while (1) {
        /* 等待 DRDY 下降沿中断（250SPS 时 4ms 一次） */
        if (xSemaphoreTake(s_drdy_sem, pdMS_TO_TICKS(1000)) != pdTRUE) {
            continue;   /* 1s 无脉冲：转换可能已停止 */
        }

        spi_transaction_t t = {0};
        t.length = ADS_FRAME_LEN * 8;
        t.rxlength = ADS_FRAME_LEN * 8;
        t.tx_buffer = tx;
        t.rx_buffer = rx;
        if (s_task_paused) {
            continue;
        }
        if (spi_device_transmit(s_spi, &t) != ESP_OK) {
            continue;
        }

        /* 24bit 有符号，MSB 在前 */
        for (int i = 0; i < 8; i++) {
            int32_t v = ((int32_t)rx[i * 3] << 16) |
                        ((int32_t)rx[i * 3 + 1] << 8) |
                        rx[i * 3 + 2];
            if (v & 0x800000) v -= 0x1000000;
            ch[i] = v;
        }

        for (int i = 0; i < 8; i++) {
            s_last_ch[i] = ch[i];
        }
        s_last_status[0] = rx[24];
        s_last_status[1] = rx[25];
        s_last_status[2] = rx[26];
        memcpy((void *)s_last_raw, rx, ADS_FRAME_LEN);
        for (int c = 0; c < 8; c++) {
            s_wave[c][s_wave_idx] = ch[c];
        }
        s_wave_idx = (uint8_t)((s_wave_idx + 1) % ADS1299_WAVE_LEN);
        s_sample_count++;
        stream_send_frame(s_sample_count, ch);
    }
}

/* ---------------- 对外接口 ---------------- */

bool ads1299_comms_ok(void)
{
    return s_comms_ok;
}

bool ads1299_spi_ok(void)
{
    return s_spi_ok;
}

uint8_t ads1299_reg_id(void)      { return s_reg_id; }
uint8_t ads1299_reg_config1(void) { return s_reg_config1; }
uint8_t ads1299_reg_config2(void) { return s_reg_config2; }
uint8_t ads1299_reg_config3(void) { return s_reg_config3; }
uint8_t ads1299_reg_ch1set(void)  { return s_reg_ch1set; }

int ads1299_pin_reset(void) { return gpio_get_level(PIN_RESET); }
int ads1299_pin_start(void) { return gpio_get_level(PIN_START); }
int ads1299_pin_drdy(void)  { return gpio_get_level(PIN_DRDY); }

void ads1299_pin_test(int *reset_hi, int *reset_lo, int *start_hi, int *start_lo)
{
    gpio_set_level(PIN_RESET, 1);
    vTaskDelay(pdMS_TO_TICKS(5));
    *reset_hi = gpio_get_level(PIN_RESET);

    gpio_set_level(PIN_RESET, 0);
    vTaskDelay(pdMS_TO_TICKS(5));
    *reset_lo = gpio_get_level(PIN_RESET);

    gpio_set_level(PIN_RESET, 1);   /* 恢复高电平 */
    vTaskDelay(pdMS_TO_TICKS(5));

    gpio_set_level(PIN_START, 1);
    vTaskDelay(pdMS_TO_TICKS(5));
    *start_hi = gpio_get_level(PIN_START);

    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(5));
    *start_lo = gpio_get_level(PIN_START);
}

void ads1299_drdy_scan(int *low_samples, int *transitions)
{
    int low = 0, trans = 0;
    int last = gpio_get_level(PIN_DRDY);
    const int N = 10000;   /* ~1 秒 @100us 采样 */
    for (int i = 0; i < N; i++) {
        int lvl = gpio_get_level(PIN_DRDY);
        if (lvl == 0) low++;
        if (lvl != last) trans++;
        last = lvl;
        esp_rom_delay_us(100);
    }
    *low_samples = low;
    *transitions = trans;
}

uint32_t ads1299_sample_count(void)
{
    return s_sample_count;
}

void ads1299_get_last_sample(int32_t ch[8], uint8_t status[3])
{
    for (int i = 0; i < 8; i++) {
        ch[i] = s_last_ch[i];
    }
    for (int i = 0; i < 3; i++) {
        status[i] = s_last_status[i];
    }
}

/* 不等待 DRDY，立即读一帧（诊断转换是否在运行） */
void ads1299_read_frame_now(int32_t ch[8], uint8_t status[3])
{
    uint8_t tx[ADS_FRAME_LEN] = {0};
    uint8_t rx[ADS_FRAME_LEN] = {0};
    spi_transaction_t t = {0};
    t.length = ADS_FRAME_LEN * 8;
    t.rxlength = ADS_FRAME_LEN * 8;
    t.tx_buffer = tx;
    t.rx_buffer = rx;

    if (spi_device_transmit(s_spi, &t) == ESP_OK) {
        for (int i = 0; i < 8; i++) {
            int32_t v = ((int32_t)rx[i * 3] << 16) |
                        ((int32_t)rx[i * 3 + 1] << 8) |
                        rx[i * 3 + 2];
            if (v & 0x800000) v -= 0x1000000;
            ch[i] = v;
        }
        status[0] = rx[24];
        status[1] = rx[25];
        status[2] = rx[26];
    } else {
        for (int i = 0; i < 8; i++) {
            ch[i] = 0;
        }
    }
}

void ads1299_get_raw_frame(uint8_t out[ADS_FRAME_LEN])
{
    memcpy(out, (void *)s_last_raw, ADS_FRAME_LEN);
}

void ads1299_get_wave(int channel, int32_t out[ADS1299_WAVE_LEN])
{
    if (channel < 0 || channel > 7) channel = 0;
    uint8_t idx = s_wave_idx;
    for (int i = 0; i < ADS1299_WAVE_LEN; i++) {
        out[i] = s_wave[channel][(idx + i) % ADS1299_WAVE_LEN];
    }
}

void ads1299_readback_regs(uint8_t regs[4])
{
    s_task_paused = true;
    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(20));

    spi_cmd(ADS_CMD_SDATAC);
    ads1299_read_reg(ADS_REG_CONFIG1, &regs[0]);
    ads1299_read_reg(ADS_REG_CONFIG2, &regs[1]);
    ads1299_read_reg(ADS_REG_CONFIG3, &regs[2]);
    ads1299_read_reg(ADS_REG_CH1SET, &regs[3]);

    spi_cmd(ADS_CMD_START);
    vTaskDelay(pdMS_TO_TICKS(10));
    spi_cmd(ADS_CMD_RDATAC);
    s_task_paused = false;
}

/* 热写入单个寄存器（调试用）：SDATAC -> WREG -> START -> RDATAC */
void ads1299_debug_write_reg(uint8_t addr, uint8_t val)
{
    s_task_paused = true;
    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(20));

    spi_cmd(ADS_CMD_SDATAC);
    ads1299_write_reg(addr, val);

    spi_cmd(ADS_CMD_START);
    vTaskDelay(pdMS_TO_TICKS(10));
    spi_cmd(ADS_CMD_RDATAC);
    s_task_paused = false;
}

uint8_t ads1299_read_single_reg(uint8_t addr)
{
    uint8_t v = 0;
    s_task_paused = true;
    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(20));

    spi_cmd(ADS_CMD_SDATAC);
    ads1299_read_reg(addr, &v);

    spi_cmd(ADS_CMD_START);
    vTaskDelay(pdMS_TO_TICKS(10));
    spi_cmd(ADS_CMD_RDATAC);
    s_task_paused = false;
    return v;
}

/* 复位 + 唤醒 + SDATAC + 读 ID/CONFIG3，更新通讯状态 */
static void ads1299_probe(void)
{
    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(10));

    /* 硬件复位 */
    gpio_set_level(PIN_RESET, 0);
    vTaskDelay(pdMS_TO_TICKS(1));
    gpio_set_level(PIN_RESET, 1);
    vTaskDelay(pdMS_TO_TICKS(50));

    spi_cmd(ADS_CMD_WAKEUP);
    vTaskDelay(pdMS_TO_TICKS(1));
    spi_cmd(ADS_CMD_SDATAC);

    uint8_t id = 0, cfg3 = 0;
    ads1299_read_reg(ADS_REG_ID, &id);
    ads1299_read_reg(ADS_REG_CONFIG3, &cfg3);
    s_reg_id = id;
    s_reg_config3 = cfg3;
    s_comms_ok = (id == ADS_ID_EXPECT);
    ESP_LOGI(TAG, "probe: ID=0x%02X CONFIG3=0x%02X (%s)",
             id, cfg3, s_comms_ok ? "OK" : "NO RESPONSE");
}

/* 通讯正常时写初始配置并启动连续采样 */
static void ads1299_configure_and_start(void)
{
    ads1299_write_reg(ADS_REG_CONFIG1, ADS_CONFIG1_INIT);
    ads1299_write_reg(ADS_REG_CONFIG2, ADS_CONFIG2_INIT);
    ads1299_write_reg(ADS_REG_CONFIG3, ADS_CONFIG3_INIT);
    ads1299_write_reg(ADS_REG_BIAS_SENSP, ADS_BIAS_SENSP_INIT);
    ads1299_write_reg(ADS_REG_MISC1, ADS_MISC1_INIT);
    for (uint8_t reg = ADS_REG_CH1SET; reg <= ADS_REG_CH8SET; reg++) {
        ads1299_write_reg(reg, (reg == ADS_REG_CH1SET) ? ADS_CH1SET_INIT : ADS_CHnSET_INIT);
    }
    s_reg_config1 = ADS_CONFIG1_INIT;
    s_reg_config2 = ADS_CONFIG2_INIT;
    s_reg_config3 = ADS_CONFIG3_INIT;
    s_reg_ch1set = ADS_CH1SET_INIT;

    /* 先发 START 启动连续转换（当前在 SDATAC 模式，命令保证被解码），
     * 再进入 RDATAC 连续读取模式。START 引脚保持低电平（命令控制方式）。 */
    spi_cmd(ADS_CMD_START);
    vTaskDelay(pdMS_TO_TICKS(10));
    spi_cmd(ADS_CMD_RDATAC);
    ESP_LOGI(TAG, "ADS1299 sampling started (test signal on CH1)");
}

void ads1299_reinit(void)
{
    ads1299_probe();
    if (s_comms_ok) {
        ads1299_configure_and_start();
    }
}

int ads1299_spi_mode(void)
{
    return s_spi_mode;
}

static esp_err_t ads1299_spi_setup(void)
{
    /* SPI 总线 */
    spi_bus_config_t buscfg = {
        .mosi_io_num = PIN_MOSI,
        .miso_io_num = PIN_MISO,
        .sclk_io_num = PIN_SCLK,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 64,
    };
    esp_err_t err = spi_bus_initialize(SPI_HOST, &buscfg, SPI_DMA_CH_AUTO);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "spi_bus_initialize: %s", esp_err_to_name(err));
        return err;
    }

    spi_device_interface_config_t devcfg = {
        .clock_speed_hz = SPI_CLOCK_HZ,
        .mode = s_spi_mode,
        .spics_io_num = PIN_CS,
        .queue_size = 4,
        /* tSCCS: 最后一个 SCLK 下降沿到 CS 拉高 >= 4 tCLK（约 2us） */
        .cs_ena_posttrans = 4,
        .flags = 0,
    };
    err = spi_bus_add_device(SPI_HOST, &devcfg, &s_spi);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "spi_bus_add_device: %s", esp_err_to_name(err));
        return err;
    }
    s_spi_ok = true;
    return ESP_OK;
}

void ads1299_reinit_with_mode(int mode)
{
    if (mode != 0 && mode != 1) {
        mode = SPI_MODE;
    }
    s_spi_mode = mode;

    /* 暂停采样任务，避免重配总线时发生并发事务 */
    s_task_paused = true;
    gpio_set_level(PIN_START, 0);
    vTaskDelay(pdMS_TO_TICKS(20));

    if (s_spi) {
        spi_bus_remove_device(s_spi);
        s_spi = NULL;
    }
    spi_bus_free(SPI_HOST);
    vTaskDelay(pdMS_TO_TICKS(20));

    ESP_LOGI(TAG, "re-init SPI in mode %d", mode);
    if (ads1299_spi_setup() != ESP_OK) {
        s_task_paused = false;
        return;
    }

    ads1299_probe();
    if (s_comms_ok) {
        ads1299_configure_and_start();
    }
    s_task_paused = false;
}

esp_err_t ads1299_init(void)
{
    esp_err_t err;

    /* GPIO：RESET/START 输出，DRDY 输入（上拉） */
    gpio_config_t io = {
        .pin_bit_mask = (1ULL << PIN_RESET) | (1ULL << PIN_START),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&io));
    ESP_ERROR_CHECK(gpio_set_level(PIN_RESET, 1));
    ESP_ERROR_CHECK(gpio_set_level(PIN_START, 0));

    io.pin_bit_mask = (1ULL << PIN_DRDY);
    io.mode = GPIO_MODE_INPUT;
    io.pull_up_en = GPIO_PULLUP_ENABLE;
    ESP_ERROR_CHECK(gpio_config(&io));

    /* DRDY 下降沿中断 -> 信号量，实现满速采样 */
    s_drdy_sem = xSemaphoreCreateBinary();
    esp_err_t isr_err = gpio_install_isr_service(0);
    if (isr_err != ESP_OK && isr_err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "gpio_install_isr_service: %s", esp_err_to_name(isr_err));
        return isr_err;
    }
    ESP_ERROR_CHECK(gpio_set_intr_type(PIN_DRDY, GPIO_INTR_NEGEDGE));
    ESP_ERROR_CHECK(gpio_isr_handler_add(PIN_DRDY, drdy_isr, NULL));

    /* SPI 总线（模式与 CS 保持时序见 ads1299_spi_setup） */
    err = ads1299_spi_setup();
    if (err != ESP_OK) {
        return err;
    }

    ads1299_probe();
    if (s_comms_ok) {
        ads1299_configure_and_start();
    } else {
        ESP_LOGW(TAG, "ADS1299 not responding - check power/SPI wiring");
    }

    xTaskCreate(ads1299_task, "ads1299", 4096, NULL, 6, NULL);
    return ESP_OK;
}

#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"

#define ADS1299_WAVE_LEN 64

/* 初始化 ADS1299（SPI + 复位 + 寄存器配置 + 启动连续采样任务） */
esp_err_t ads1299_init(void);

/* 通讯是否正常（ID 寄存器匹配） */
bool ads1299_comms_ok(void);

/* 初始化时读到的关键寄存器值（API 展示用） */
uint8_t ads1299_reg_id(void);
uint8_t ads1299_reg_config1(void);
uint8_t ads1299_reg_config2(void);
uint8_t ads1299_reg_config3(void);
uint8_t ads1299_reg_ch1set(void);

/* SPI 总线是否初始化成功 */
bool ads1299_spi_ok(void);

/* 远程诊断：重新脉冲 RESET、重读 ID，必要时重新配置 */
void ads1299_reinit(void);
void ads1299_reinit_with_mode(int mode);

/* 当前 SPI 模式 */
int ads1299_spi_mode(void);

/* 引脚当前电平（诊断用） */
int ads1299_pin_reset(void);
int ads1299_pin_start(void);
int ads1299_pin_drdy(void);

/* 远程引脚自检：将 RESET(GPIO5) 拉高/拉低并回读实际电平 */
void ads1299_pin_test(int *reset_hi, int *reset_lo, int *start_hi, int *start_lo);

/* DRDY 活动扫描：约 1 秒内统计低电平采样数与跳变次数（诊断转换是否运行） */
void ads1299_drdy_scan(int *low_samples, int *transitions);

/* 已采到的样本数 */
uint32_t ads1299_sample_count(void);

/* 读取最近一帧 8 通道原始值（24bit 有符号）与 3 字节状态 */
void ads1299_get_last_sample(int32_t ch[8], uint8_t status[3]);

/* 不等待 DRDY 立即读一帧（诊断转换是否运行） */
void ads1299_read_frame_now(int32_t ch[8], uint8_t status[3]);

/* 最近一帧的原始 27 字节（诊断用） */
void ads1299_get_raw_frame(uint8_t out[27]);

/* 最近 N 个 CH1 样本（诊断波形用） */
void ads1299_get_wave(int channel, int32_t out[ADS1299_WAVE_LEN]);

/* 回读芯片实际寄存器（SDATAC -> RREG -> 恢复） */
void ads1299_readback_regs(uint8_t regs[4]);

/* 热写入单个寄存器（调试用） */
void ads1299_debug_write_reg(uint8_t addr, uint8_t val);

/* 热读取单个寄存器（调试用） */
uint8_t ads1299_read_single_reg(uint8_t addr);

/* 单寄存器读写（仅供初始化等非 RDATAC 阶段使用） */
uint8_t ads1299_read_reg(uint8_t addr, uint8_t *val);
esp_err_t ads1299_write_reg(uint8_t addr, uint8_t val);

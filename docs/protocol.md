# 数据协议

## 1. TCP 数据流（端口 8080）

连接后设备先发送一行握手，随后每帧一行 CSV 文本（250 SPS）：

```
ADS1299STREAM1
<序号>,<CH1>,<CH2>,<CH3>,<CH4>,<CH5>,<CH6>,<CH7>,<CH8>
```

- `<序号>`：设备端递增的采样序号（uint32）。
- `CHn`：ADS1299 的 **24 bit 有符号原始码**，符号扩展为 int32，范围 `[-8388608, 8388607]`。
  满码（`±8388608`）表示该通道饱和/浮空，不是有效脑电。
- **换算为 µV**（需知道该通道的 PGA 增益 `G`）：

  ```
  µV = code × VREF / (G × 2^23) × 1e6        # VREF = 4.5 V（内部参考）
  # G=12 时约 0.0894 µV/LSB；G=24 时约 0.0447 µV/LSB
  ```

- 服务端为**单客户端**：同一时刻只允许一个连接（上位机会独占该流）。

## 2. HTTP 接口（端口 80）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | OTA 页面（显示固件版本、运行分区、IP） |
| GET | `/api/info` | `{"version","slot","date","time","ap_ssid","ap_up","sta_up"}` |
| GET | `/api/ads` | ADS1299 状态与最近一帧（含 `comms_ok`、`samples`、`raw`、`ch[]`） |
| GET | `/api/wave?ch=N` | 该通道最近 64 个采样（250 SPS ≈ 0.256 s） |
| GET | `/api/pintest` | RESET / START 引脚电平翻转自检 |
| GET | `/api/drdyscan` | DRDY 引脚脉冲统计（判断转换是否在跑） |
| GET | `/?rreg=0x..` | 读单个寄存器 |
| GET | `/?reg=0x..&val=0x..` | 热写单个寄存器（调试；写入后自动 SDATAC→START→RDATAC） |
| GET | `/?reset=1` | 软件复位 ADS1299 并重配 |
| GET | `/?mode=0\|1` | 切换 SPI 模式（诊断用） |
| POST | `/ota` | 上传应用镜像（`Content-Type: application/octet-stream`，body = `build/esp32s3_ota.bin`） |

## 3. 识别结果广播（TCP + UDP，端口 9090）

上位机勾选"广播结果"后，每 0.5 s 推送一条 JSON（同时经 TCP 与 UDP，便于多台设备订阅）：

```json
{
  "t": 1700000000.0,
  "connected": true,
  "decision": 15.0,
  "decision_str": "注视 15.0 Hz",
  "channels": [7, 8],
  "freqs": [12.0, 15.0],
  "scores": {"12.00": 0.28, "15.00": 0.41},
  "integrate_n": 20,
  "integrated": {"12.00": 0.29, "15.00": 0.40},

  "eyes_closed": true,
  "alpha_ratio": 0.42,
  "alpha_threshold": 0.35,
  "alpha_band": [9.72, 13.72],
  "alpha_iaf": 11.72
}
```

| 字段 | 含义 |
| --- | --- |
| `decision` / `decision_str` | 当前 SSVEP 判定频率（`null` = 未检测） |
| `scores` | 各候选频率最近一次 CCA 相关系数 ρ |
| `integrate_n` / `integrated` | 仅"积分rho"模式：累加窗口数与各频率 ρ 均值 |
| `eyes_closed` | 闭眼检测结果（`true` 闭眼 / `false` 睁眼 / `null` 未知）；未启用时不出现该字段 |
| `alpha_ratio` | α 功率占比（α 带 / 3–40 Hz 全带） |
| `alpha_band` | 当前 α 带（未校准时为 `[8.0, 13.0]`，校准后为 IAF±2 Hz） |
| `alpha_iaf` | 校准得到的个体 α 峰频（未校准为 `null`） |

示例订阅（Python）：

```python
import socket
s = socket.create_connection(("<上位机IP>", 9090))
print(s.recv(4096).decode())      # 之后循环读取即可
```

## 4. 端口汇总

| 端口 | 协议 | 用途 |
| --- | --- | --- |
| 8080 | TCP | 原始数据流（文本 CSV） |
| 80 | HTTP | OTA 页面与调试 API |
| 9090 | TCP + UDP | 识别结果广播（JSON） |

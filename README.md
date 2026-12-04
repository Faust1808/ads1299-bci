# ADS1299-BCI · ESP32-S3 8 通道脑电 + SSVEP 在线识别

一个自制的低成本脑机接口（BCI）原型：**ESP32-S3 + ADS1299** 采集 8 通道脑电，以 **250 SPS**
实时经 WiFi 传到电脑；上位机提供波形/频谱显示、**SSVEP（CCA）在线识别**、**闭眼（α 波）检测**、
双目标注视测试、原始数据录制与结果广播。

> ⚠️ 这是个人研究 / 学习用的原型，**不是医疗器械**，不能用于诊断、治疗或任何医疗用途。

```
      ┌─────────────── ESP32-S3 ───────────────┐            ┌──────── 上位机（Python/Tkinter）────────┐
      │ ADS1299(8ch, 250SPS) ──SPI──> 采集任务 │  TCP 8080  │ 波形 / 频谱 / SSVEP(CCA) / α 检测      │
      │   │                      │             │ ─────────> │ 注视测试 / 录制 / 结果广播(:9090)      │
      │   └─ SoftAP(BCI-ESP32) ──┴─ Web/OTA     │  文本流    │                                        │
      └───────────────────────────────────────┘            └────────────────────────────────────────┘
```

## 功能一览

**固件（`esp32s3_ota/`）**

- ADS1299 八通道 @ 250 SPS，24 bit 原始码经 TCP 文本流推送（实测约 **256 帧/秒**）
- 内置 Web 服务器：**OTA 固件升级页** + HTTP 调试 API（寄存器读写、波形缓冲、引脚自检）
- **APSTA 双模**：既连路由器，又始终广播自带热点 → **没有路由器也能用**（地址 `192.168.4.1`）
- **OTA 回滚保护**：新固件若起不来（STA 与热点都没起来）会自动回滚到上一版

**上位机（`bci_viewer/`）**

- 8 通道实时波形 / 0–100 Hz 频谱、50 Hz 陷波、µV 换算、Vpp、自动量程、通道显示过滤
- **SSVEP 检测**：CCA 滑动窗 + 2 次谐波（默认窗长 2 s、带通 8–30 Hz、阈值 0.30、边距 0.04）
- **双目标注视测试**：pygame（vsync 帧同步）稳定频闪 + 计时积分自动判定注视目标
- **闭眼检测（α 波）**：α 功率占比判定，支持**个体 α 峰频（IAF）自适应校准**（频带与阈值一起校准）
- **原始数据录制**（CSV + `#MARK` 打标）、**识别结果广播**（TCP/UDP `:9090` JSON）
- 可打包为单个 exe（PyInstaller）

## 仓库结构

```
ads1299-bci/
├── README.md
├── LICENSE                     # GPL-3.0
├── requirements.txt            # 上位机依赖
├── docs/
│   ├── hardware.md             # 硬件设计：导联、DRL、输入滤波、已知通道问题
│   └── protocol.md             # 数据流 / HTTP API / 广播 JSON 协议
├── bci_viewer/                 # 上位机（Python 3.10+）
│   ├── bci_viewer.py           #   主程序（Tkinter）
│   ├── ssvep_cca.py            #   CCA 算法（NumPy/SciPy 向量化）
│   ├── ssvep_stim.py           #   频闪刺激工具（pygame vsync）
│   ├── result_broadcast.py     #   结果广播（TCP+UDP :9090）
│   ├── find_device.py          #   扫网段找板子（输出 IP + 固件版本 + 分区）
│   ├── analyze_rec.py          #   录制数据离线分析
│   ├── sweep_analysis.py       #   参数扫描（带通/窗长/谐波/空间滤波）
│   ├── tune_analysis.py        #   通道/导联/判别器调优
│   ├── BCI_Viewer.spec         #   PyInstaller 配置
│   └── SSVEP_Stim.spec
└── esp32s3_ota/                # 固件（ESP-IDF v5.x）
    ├── main/                   #   app_main / wifi_app / ota_server / ads1299 / stream_server
    ├── partitions_16mb.csv     #   16MB 分区表（factory + ota_0 + ota_1）
    ├── sdkconfig.defaults      #   板级默认配置（WiFi 凭据为占位符）
    ├── build.ps1 / flash.ps1   #   编译 / 有线烧录
    └── upload_ota.py           #   命令行 OTA
```

## 快速开始

### 1) 编译并烧录固件

前置：安装 **[ESP-IDF v5.x](https://docs.espressif.com/projects/esp-idf/)**（`export.ps1` / `export.sh`
激活后 `idf.py` 在 PATH 中）。默认按 **ESP32-S3-WROOM-1-N16R8**（16 MB Flash + 8 MB PSRAM）配置；
4/8 MB 模组请看 `esp32s3_ota/README.md` 的说明。

```powershell
# ① WiFi 凭据已预置「演示值」：BCI-Demo / bcidemo123（把手机热点改成同样的
#    名字和密码即可开箱使用）；要连自己的网络，改 esp32s3_ota/sdkconfig.defaults
#    或 main/Kconfig.projbuild，或用 idf.py menuconfig
cd esp32s3_ota
.\build.ps1                                  # = idf.py set-target esp32s3 && idf.py build
.\flash.ps1 -Port COM4 -Monitor              # 首次有线烧录（COM 口按实际改）
```

之后升级固件只需 OTA（无需再接线）：

```powershell
python upload_ota.py <设备IP> build\esp32s3_ota.bin
```

### 2) 运行上位机

```powershell
pip install -r requirements.txt
cd bci_viewer
python bci_viewer.py            # 或自行打包：python -m PyInstaller --clean --noconfirm BCI_Viewer.spec
```

- 默认设备 IP 为 **`192.168.4.1`**（板子自带热点地址）：把电脑 WiFi 连到 `BCI-ESP32`（密码 `bci12345678`）即可；
- 若板子接入了路由器，把 IP 改成板子的 DHCP 地址（或用 `python find_device.py <网段>` 扫出来）。
- 预编译的 `BCI_Viewer.exe` / `SSVEP_Stim.exe` 见
  [Releases](https://github.com/Faust1808/ads1299-bci/releases)（仓库本身不存放二进制，两个 exe 需同目录）。

## 硬件

完整设计（导联方式、DRL、输入滤波、ADS1299 寄存器配置、已知通道问题）见
**[docs/hardware.md](docs/hardware.md)**。要点：

| 项 | 说明 |
| --- | --- |
| 主控 / ADC | ESP32-S3-WROOM-1-N16R8 + ADS1299（8 通道 24 bit） |
| 采样率 / 增益 | 250 SPS；CH2–CH8 增益 12，CH1 增益 24（测试信号配置） |
| 导联 | SRB1 电压跟随器 → 左耳参考；8 通道负极共 SRB1 |
| DRL | BIASOUT/BIASIN →（1 nF ∥ 1 MΩ）→ BIASINV → 360 kΩ → 右耳 |
| 输入滤波 | 每通道 51 kΩ + 47 nF（约 30–66 Hz），无硬件工频陷波 |
| 电极 | 干电极（梳齿 / pogo 针），枕区 O1/Oz/O2 → CH6/CH7/CH8 |

## 数据协议

TCP 文本流、HTTP 调试 API、广播 JSON 字段见 **[docs/protocol.md](docs/protocol.md)**。

## 项目状态与已知限制

- **通道硬件**：CH1 输出恒定（疑似测试信号/浮空配置所致，未确认损坏）；CH2–CH5 未接电极（浮空满码属正常）；
  CH6 曾长期满码，在把 DRL 共模感应改为仅 CH7/CH8 后恢复活动，但直流偏置贴近正满码、可能削顶。
  **因此当前 SSVEP 与 α 检测只用 CH7/CH8（Oz/O2）**。
- **SSVEP 频率选择**：静息 α 峰约 11.7 Hz，与 12 Hz 目标重叠，识别效果差；建议用 **12/15 或 15/20 Hz**。
- **µV 换算**使用单一增益（默认 12），CH1（增益 24）若启用需改用逐通道增益。
- **频闪显示**：Tkinter 无 vsync，稳定 SSVEP 频闪必须由 pygame（`ssvep_stim.py`）承担。
- 数据集：`bci_viewer/recordings/` 下的录制文件与示例视频不随仓库分发。

## 免责声明

- 本项目**不是医疗器械**，不提供任何医疗建议，不可用于诊断或治疗。
- 涉及与人体接触的电极与电气连接，请自行确保**电气安全**（供电隔离、避免带电插拔、皮肤过敏测试）。
- 脑电数据属于**敏感生理信息**，请自行妥善保管，不要随意公开。

## 许可证

[GPL-3.0](LICENSE)。使用、修改、再分发请遵循该许可证；基于本项目衍生发布的作品也需开源。

## 致谢

- ADS1299 由 TI 提供；本文档与代码参考了 TI 数据手册与 ESP-IDF 官方示例。
- CCA 算法实现使用 NumPy/SciPy 向量化版本；上位机界面基于 Python Tkinter；频闪基于 pygame。

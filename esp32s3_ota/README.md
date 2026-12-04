# ESP32-S3 固件（esp32s3_ota）

基于 **ESP-IDF v5.x** 的 ESP32-S3 无线升级固件。上电自动连接 WiFi、启动内置 Web 服务器
（含 OTA 上传页与调试 API），同时广播板子自带热点，因此**没有路由器也能使用**。
目标模组：**ESP32-S3-WROOM-1-N16R8**（16 MB Flash + 8 MB Octal PSRAM）。

## 目录结构

```
esp32s3_ota/
├── CMakeLists.txt              # 工程定义（PROJECT_VER）
├── sdkconfig.defaults          # 默认配置：16MB Flash、PSRAM、OTA 回滚、WiFi 凭据占位
├── partitions_16mb.csv         # 16MB 分区表（factory + ota_0 + ota_1，各 4MB）
├── partitions_8mb.csv          # 8MB 模组备用分区表
├── partitions_4mb.csv          # 4MB 模组备用分区表
├── main/
│   ├── app_main.c              # 入口：NVS → HTTP 服务 → WiFi → 回滚确认
│   ├── wifi_app.c/.h           # WiFi STA 连接 + SoftAP 广播 + 自动重连
│   ├── ota_server.c/.h         # Web 页面 / /api/info / /api/ads / /api/wave / POST /ota
│   ├── ads1299.c/.h            # ADS1299 SPI 驱动与 250 SPS 采集
│   ├── stream_server.c/.h      # TCP :8080 数据流
│   └── Kconfig.projbuild       # WiFi / 热点凭据的 menuconfig 选项
├── build.ps1                   # 一键编译（需先在当前终端激活 ESP-IDF）
├── flash.ps1                   # 首次有线烧录
├── flash_manual.ps1            # 手动进下载模式后烧录（板子无自动复位电路时用）
├── flash_wait.ps1 / .py        # 轮询等待手动下载模式再烧录
└── upload_ota.py               # 命令行无线升级脚本
```

## WiFi 凭据（仓库预置演示值）

仓库**不含任何真实密码**，预置的是一组**虚构的演示凭据**，方便任何人开箱验证：

| 用途 | SSID | 密码 |
| --- | --- | --- |
| 连接路由器 / 手机热点 | `BCI-Demo` | `bcidemo123` |
| 板子自带热点（无路由器时） | `BCI-ESP32` | `bci12345678` |

- **最小验证路径**：把手机热点改名为 `BCI-Demo`、密码改成 `bcidemo123`，板子会自动连上；
- **完全不用路由器**：电脑直接连板子热点 `BCI-ESP32`（密码 `bci12345678`），地址 `192.168.4.1`；
- **接入自己的固定网络**：改 `main/Kconfig.projbuild` 的 `default`、或 `sdkconfig.defaults`：

  ```ini
  CONFIG_ESP_WIFI_SSID="你的WiFi名称"
  CONFIG_ESP_WIFI_PASSWORD="你的WiFi密码"
  CONFIG_ESP_WIFI_AP_SSID="BCI-ESP32"
  CONFIG_ESP_WIFI_AP_PASSWORD="你的热点密码"   # 至少 8 位，WPA2
  ```

  也可以 `idf.py menuconfig` → `OTA Firmware Configuration`。

> 真实凭据会被写进 `sdkconfig`（本仓库已把它加入 `.gitignore`，**请勿提交**）。
> 接入 WPA3-only 路由器时 STA 侧已用 `WIFI_AUTH_OPEN` 阈值可自动适配；
> 若仍失败请看 `wifi_app.c` 里 `reason` 码注释（15=密码/加密不匹配、201=找不到 AP、202=认证失败）。

## 编译

先按 ESP-IDF 官方方式激活环境（`export.ps1` / `export.sh`，使 `idf.py` 进入 PATH），然后：

```powershell
cd esp32s3_ota
.\build.ps1
```

`build.ps1` 等价于：

```powershell
idf.py set-target esp32s3
idf.py build
```

产物：`build\esp32s3_ota.bin`（OTA 上传用这个文件）。

## 首次有线烧录（只做一次）

确认串口号（设备管理器里的 COM 口，如 COM4）：

```powershell
.\flash.ps1 -Port COM4 -Monitor      # -Monitor 同时打开串口监视器
```

看到 `got ip: 192.168.x.x` 说明已连上 WiFi，记下这个 IP。

若板子之前烧过别的固件或分区表不一致，先擦除：

```powershell
idf.py -p COM4 erase-flash
.\flash.ps1 -Port COM4
```

> 有些开发板没有自动复位电路，需要**手动进下载模式**（按住 GPIO0 拉低 → 上电 → 松开），
> 此时用 `flash_manual.ps1 -Port COMx`，或 `flash_wait.ps1 -Port COMx` 轮询等待。

## 无线升级（OTA）

### 方式一：浏览器

1. 让手机/电脑与设备在**同一网络**（路由器，或板子自带热点）；
2. 浏览器打开 `http://<设备IP>/`；
3. 页面显示当前固件版本、运行分区和 IP；
4. 选择 `build\esp32s3_ota.bin`，点"开始升级"；
5. 设备自动重启，页面显示的新版本号即升级成功。

### 方式二：命令行

```powershell
python upload_ota.py <设备IP> build\esp32s3_ota.bin
```

## 无网使用：板子自带热点（SoftAP）

固件工作在 **APSTA 双模**：既连路由器（`CONFIG_ESP_WIFI_SSID`），又始终广播自己的热点。

- 热点 SSID：`CONFIG_ESP_WIFI_AP_SSID`（默认 `BCI-ESP32`），密码 `CONFIG_ESP_WIFI_AP_PASSWORD`（WPA2，≥8 位）；
- 连上该热点后设备地址固定为 **`http://192.168.4.1/`**（板子自带 DHCP）；
- OTA 页面、`/api/*` 调试接口、TCP 8080 数据流在热点下**全部照常可用**；
- 串口日志里可看到客户端接入/断开（`SoftAP: station joined/left ...`）；
- APSTA 模式下 AP 信道会自动跟随 STA 所连路由器的信道。

## 回滚保护

- 固件开启 `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`；
- 新固件启动后，**连上路由器（STA 拿到 IP）或自带热点（SoftAP）已启动**任一成立，即标记为有效
  （两者都意味着设备可远程访问）；
- 只有两者都没起来时才 `esp_restart()`，让 bootloader 回滚到上一个固件，避免设备网络失联变砖；
- 首次有线烧录的是 factory 分区，不受回滚机制影响。

## 修改版本号

改 `CMakeLists.txt` 的 `set(PROJECT_VER "0.1.20")`。版本号会显示在 OTA 页面与 `/api/info`，
建议每次发布递增。

## 换用其他 Flash 大小的模组

当前按 16MB（N16R8）配置。4MB/8MB 模组改 `sdkconfig.defaults` 两行即可：

```ini
CONFIG_ESPTOOLPY_FLASHSIZE_8MB=y          ; 或 4MB
CONFIG_PARTITION_TABLE_CUSTOM_FILENAME="partitions_8mb.csv"
```

改完后删掉 `sdkconfig` 重新编译（或 `idf.py set-target esp32s3` 重新生成）。

## HTTP 调试 API

| 接口 | 说明 |
| --- | --- |
| `GET /` | OTA 页（固件版本、分区、IP） |
| `GET /api/info` | 版本 / 分区 / 构建时间 / `ap_ssid` / `ap_up` / `sta_up` |
| `GET /api/ads` | ADS1299 状态与最近一帧（原始码） |
| `GET /api/wave?ch=N` | 该通道最近 64 个采样（250 SPS） |
| `GET /api/pintest` | RESET/START 引脚翻转测试 |
| `GET /api/drdyscan` | DRDY 引脚脉冲扫描（诊断 SPI 是否在跑） |
| `GET /?rreg=0x..` | 读寄存器 |
| `GET /?reg=0x..&val=0x..` | 热写寄存器（调试用） |
| `GET /?reset=1` / `?mode=0\|1` | 复位 / 切换 SPI 模式 |
| `POST /ota` | 上传固件（body 为应用镜像） |

## 常见问题

- **串口监视器没看到 IP**：确认 WiFi 名/密码正确（留意 `reason` 码）；2.4GHz-only 的 ESP32 无法连 5GHz。
- **浏览器打不开页面**：确认设备与浏览器在同一网络，先 `ping <IP>`。
- **上传失败 / HTTP 400**：确认上传的是 `build\esp32s3_ota.bin`（应用镜像），不是 bootloader 或合并固件。
- **升级后回到旧版本**：STA 与 SoftAP 都没能起来才会回滚；检查 WiFi 配置与供电。
- **想彻底清空**：`idf.py -p COMx erase-flash` 后重新有线烧录。

# hdmi-sysmon

轻量级 Linux HDMI 状态看板（800×480 Framebuffer 直绘 `/dev/fb0`），专为小尺寸 HDMI 显示屏与无桌面 Linux 主机打造。

![Live Preview](docs/preview.png)

## 功能特性

- **零桌面依赖**：基于 Python 3 + Pillow 直接渲染到 `/dev/fb0`，无需 Xorg/Wayland；无 framebuffer 时自动回退到 `sysmon-tty.py` 终端看板。
- **4 核 CPU 监控**：总占用率 + 历史趋势折线图 + `C0`–`C3` 独立渐变进度条与实时百分比（高负载自动切换警示色）。
- **内存 / 温度 / 双磁盘**：支持 `/` 与 `/data` 双盘独立进度条与容量显示；温度采用绿→黄→红热力刻度条及状态提示。
- **实时网络吞吐**：下载 / 上传实时速率与抗锯齿历史波形图。
- **顶栏状态指示**：主机名、运行呼吸灯、局域网 IP、运行时间、WiFi 与蓝牙矢量图标（已连接亮色、未连接灰色）、蓝牙音频实时音量百分比与时钟。

### 高负载预览（`--demo`）

![Demo Preview](docs/preview-demo.png)

## 依赖

```bash
apt-get install -y python3-pil fonts-dejavu-core fonts-noto-cjk
```

## 快速安装

```bash
sudo bash scripts/install.sh
```

## 命令行模式

- `python3 /usr/local/bin/sysmon.py`：持续渲染到 `/dev/fb0`（systemd 默认模式）
- `python3 /usr/local/bin/sysmon.py --shot out.png`：导出一帧当前真实状态截图
- `python3 /usr/local/bin/sysmon.py --shot demo.png --demo`：导出一帧高负载演示截图
- `python3 /usr/local/bin/sysmon.py --restore`：恢复 `tty1` 文本模式

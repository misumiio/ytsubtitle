# ytsubtitle — 直播延迟翻译字幕

观看外语直播（YouTube / Bilibili）时，主动延迟播放几秒，用本地语音识别 + 大模型翻译生成**整句定稿、不跳动**的中日双语字幕。原文准时上屏，译文异步后补，视频永不等翻译。

> 稳定版本 tag：CLI `v0.1-cli-stable`；GUI 稳定版 `v0.2-gui-stable`（并发 HLS 预拉抗抖动 + OSD 字幕叠加 + 启停/异常自恢复）。

## 工作原理

```
yt-dlp 解析直播地址（优先选 height 以内单流 HLS；匿名失败自动回退浏览器 cookies + web client）
        │
HLS 并发预拉器（多连接下载分片 + 超时换连接重下 + 按序拼接 TS）
        │
   ffmpeg（单读取者，读取本地预拉 TS 流）
        ├─ matroska(视频copy+音频AAC) ──TCP──▶ mpv 播放（延迟 N 秒）
        └─ 16kHz PCM（aresample 填充间隙）──TCP──▶ Silero VAD 断句 ─▶ Qwen3-ASR（本地）
                                                          └─▶ LLM 整句批量翻译 ─▶ mpv OSD 叠加字幕（osd-overlay）
```

- **单读取者**：音视频只下载一份，两条输出共享时间轴原点，字幕偏移恒为 0，无需校准。
- **延迟换完整**：延迟 N 秒（默认 5）覆盖"分段 + 识别 + 翻译"的处理时间，整句翻译一次定稿。
- **传输纯内存**：localhost TCP 桥接，零磁盘写入，Linux / macOS / Windows 行为一致。

## 环境要求

- Python **3.12+**（推荐 3.12；3.14 亦可但需对应 sherpa-onnx wheel）
- [uv](https://docs.astral.sh/uv/)（Python 包管理）
- 系统安装 **ffmpeg** 与 **mpv**（PATH 中可用）
- 本地 ASR 模型（见下）；翻译用 OpenAI 兼容 API

## 安装

```bash
git clone https://github.com/misumiio/ytsubtitle.git
cd ytsubtitle
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
mkdir -p assets
curl -sL -o assets/silero_vad.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx
```

## ASR 模型

使用 **Qwen3-ASR 0.6B INT8**（sherpa-onnx 格式，约 870MB，含日语/中文/英语等多语种）。

**默认路径**（配置 `asr_model_dir` 留空时自动探测，复用 fcitx5-vinput 已下载的模型）：

```
~/.local/share/vinput/models/sherpa-onnx/qwen3-asr-0.6b-int8/
├── conv_frontend.onnx
├── encoder.int8.onnx
├── decoder.int8.onnx
└── tokenizer/          # vocab.json / merges.txt / tokenizer_config.json
```

验证当前实际使用的模型目录：

```bash
.venv/bin/python -c "from test_asr import MODEL_DIR; print(MODEL_DIR)"
```

**更换模型**：GUI 设置对话框「ASR 模型目录」浏览选择，或直接编辑配置文件 `asr_model_dir` 字段指向任意 sherpa-onnx 格式 Qwen3-ASR 模型目录（含上述四个组件）。

**未安装 vinput 时获取模型**（任选其一，内容等价）：

1. **sherpa-onnx 官方 GitHub Releases**（已验证可下载）：
   ```bash
   wget https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2
   tar xjf sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2
   ```
   解压目录即含 conv_frontend.onnx / encoder.int8.onnx / decoder.int8.onnx / tokenizer。
2. **ModelScope 镜像**（国内快，本机这份文件的直接来源）：
   https://modelscope.cn/models/zengshuishui/Qwen3-ASR-onnx/files
3. **自行导出**（脚本仓库，不含权重）：https://github.com/Wasser1462/Qwen3-ASR-onnx
   （`bash run.sh` 从官方 https://github.com/QwenLM/Qwen3-ASR 导出 ONNX）

下载解压后把 `asr_model_dir` 指向该目录即可。打包分发时模型可随懒人包携带（见文末打包哲学）。

## 配置系统（人类与 AI 共用同一份文件）

配置文件路径（`--show-config` 可随时打印）：

| 平台 | 路径 |
|---|---|
| Linux | `$XDG_CONFIG_HOME/ytsubtitle/config.json`（默认 `~/.config/ytsubtitle/config.json`） |
| macOS | `~/Library/Application Support/ytsubtitle/config.json` |
| Windows | `%APPDATA%/ytsubtitle/config.json` |

**GUI 版提供设置对话框编辑此文件；CLI / agent 直接编辑该 JSON 即可**，字段如下：

| 字段 | 默认 | 说明 |
|---|---|---|
| `api_base_url` | `""` | OpenAI 兼容 API 根地址（不含 `/chat/completions`） |
| `api_key` | `""` | API token。**仅存于此文件**（POSIX 权限 0600），绝不进日志或分发包 |
| `model` | `deepseek-flash` | 翻译模型名 |
| `asr_model_dir` | `""` | sherpa-onnx ASR 模型目录；空=自动探测 vinput 默认路径 |
| `delay` | `8.0` | 人为延迟秒数（缓冲 ASR+翻译；需覆盖"句长+处理"，否则长句补显） |
| `height` | `720` | 视频分辨率上限（弱网建议 360/240；B站直播仅原画，此值不生效） |
| `max_speech` | `6.0` | VAD 强制分段上限（秒） |
| `batch_wait` | `0.8` | 翻译攒批等待（秒）；注意 API 的 RPM 限制 |
| `batch_size` | `3` | 单次翻译请求最多合并句数 |
| `sub_mode` | `bilingual` | 字幕模式：`bilingual` 双语 / `original` 仅原文 / `translation` 仅翻译 |
| `cookies_from_browser` | `""` | YouTube 解析触发风控时使用哪个浏览器的 cookies（`firefox`/`chrome`/`chromium`）；留空时先匿名解析、失败后自动尝试本机已装浏览器 |

CLI 参数（`--delay` 等）临时覆盖配置，不写回文件。首次运行若本机存在 pi 配置（`~/.pi/agent/models.json` 的 ustc provider），会**一次性自动迁移** API 设置到本配置文件，此后完全自有、不再依赖 pi。

最小配置示例：

```json
{
  "api_base_url": "https://your-api.example.com/v1",
  "api_key": "sk-xxxx",
  "model": "your-fast-model"
}
```

## 运行

### GUI（推荐）

```bash
./ytsub_gui.py
```

粘贴直播 URL → 开始。视频嵌入界面内（libmpv 渲染）。
全屏：`F` 或全屏按钮进入（隐藏所有控件、纯黑铺满）；`F` / `ESC` / 鼠标双击退出。
设置对话框：API/模型/延迟/清晰度/字幕模式（原文/双语/仅翻译）。
状态栏（播放位置/句数/迟到/ASR/翻译耗时）、日志面板。
URL 栏填本地文件路径即播放本地视频。

### CLI

```bash
./ytsub.py 'https://www.youtube.com/watch?v=XXXX'     # YouTube 直播
./ytsub.py 'https://live.bilibili.com/XXXXX'          # B站直播
./ytsub.py 'URL' --height 360                         # 弱网降清晰度
./ytsub.py --local video.mp4                          # 本地视频/音频
./ytsub.py --show-config                              # 查看配置
./ytsub.py --help                                     # 全部参数
```

`./ytsub.py` 通过 shebang 自动使用项目 `.venv`；也可显式 `.venv/bin/python ytsub.py ...`。

字幕为中日双语（中文在上、日文灰色小字在下），通过 mpv `osd-overlay`（ASS 事件叠加层）实时上屏：不拆挂字幕轨、不触发 seek，翻译回填后自动更新，且不受竖屏视频画幅裁剪限制；同时照常写出 `assets/live.srt` 文件供外部查看。`--raw` 只显原文（调试同步），`--headless` 无窗口（自动化测试），`--duration N` 限时停止。

## 故障排查

- **ffmpeg/mpv 启动失败**：看 `assets/ffmpeg.log`、`assets/mpv.log`。
- **字幕迟到/缺失**：终端统计行给出迟到数与平均 ASR/翻译耗时；API 慢尖峰会导致个别句译文放弃（设计如此，视频不受影响）。
- **播放卡顿**：直播 ffmpeg 不使用 `-re`，以便预拉 HLS 分片建立缓冲；优先选单流 HLS 格式并严格限制在 `--height` 以内（不会静默跳到 1080p）；若状态栏出现 `paused-for-cache` 类饥饿说明网络带宽或链路抖动不足，可先降清晰度（360/480）。
- **解析报错 `直播已结束`**：说明该直播间已下播，需换正在直播的 URL；`YouTube 触发机器人风控`：工具会自动尝试本机浏览器 cookies（`web` client），也可在设置里指定 `cookies_from_browser`；60 秒内重复开播复用解析结果，避免频繁请求触发风控。
- **识别漏句**：唱歌/BGM 内容 Silero VAD 不触发（设计特性），本工具面向讲话类直播。
- **翻译 API 限流**：控制 `batch_wait`/`batch_size` 使请求频率低于服务商 RPM 限制。

## 路线图

- [x] CLI 稳定版（单读取者 TCP 桥接架构，YouTube/B站直播）
- [x] P0 配置系统多平台化 + core 包重构
- [x] P1 PySide6 GUI：libmpv 渲染 API 嵌入播放（全屏）、URL 栏、设置对话框、状态栏、日志面板
- [ ] P2 首次运行向导、错误提示、完善文档
- [ ] P3 弹幕侧栏（B站弹幕 / YouTube live chat，只显示不翻译）

打包哲学：ASR 模型可随懒人包分发；**API URL 与 token 绝不打入包内**。
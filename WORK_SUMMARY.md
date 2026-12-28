# ytsubtitle 项目工作总结

> 整理日期：2026-12-27  
> 项目定位：面向外语直播（以 YouTube 为主、兼顾 B 站）的**延迟翻译字幕 + 同步弹幕侧栏**工具。本地 Qwen3-ASR 识别 + USTC `deepseek-flash` 翻译，播放采用 PySide6 嵌入 `libmpv`（OpenGL 渲染）并提供 CLI 模式。

---

## 1. 当前版本与 Git 状态

- **稳定基线 tag**：`v0.2-gui-stable`（对应 commit `82d1eef`）——已完成验收的稳定版，作为随时可回滚的干净基线。
- 历史标签：`v0.1-cli-stable`（早期 CLI 稳定版）。
- **当前未提交内容**：自 `v0.2-gui-stable` 之后的全部新功能与修复都还在工作区（未提交 git，也未推送远端）。包含：
  - YouTube Live Chat 弹幕侧栏；
  - `fast_start` 快速预热；
  - 直播中免重启热切换清晰度；
  - 非帧重绘抢帧导致的微顿挫修复（`_need_render` 门控 + `_render_lock`）；
  - HLS 游标过期永久死锁修复与恢复优化（含 `buffer_guard`）；
  - `pi` 无头审查后的选择性修复；
  - YouTube 解析默认直带 Firefox cookies；
  - 本机代理配置（`http://127.0.0.1:10808`）与设置界面入口。
- 想回到纯净稳定版：可 `git diff` 备份后执行 `git checkout v0.2-gui-stable -- .` 并清理新增未跟踪文件；想关闭单项新特性可改配置文件开关（见第 5 节）。

---

## 2. 当前核心架构

```
yt-dlp（Firefox cookies + web client，代理可选）
   └─ 严格选 height 上限内单流 HLS（不再静默兜底 1080p）
        │
HlsFeeder（core/hls_reader.py：6 连接并发预拉 + 超时换连接重下 + 按序拼 MPEG-TS）
   └─ localhost TCP 输出连续 TS 流给 ffmpeg（单读取者，时间轴同源）
        │
   ffmpeg（直播不用 -re，自由预拉）
        ├─ matroska（视频 copy + 音频 AAC）→ TCP/fd → mpv（libmpv OpenGL 嵌入，VA-API 硬解 vaapi-copy，延迟缓冲播放）
        └─ 16kHz PCM → Silero VAD 断句 → Qwen3-ASR（本地）→ USTC deepseek-flash 批量翻译（直连，不经代理）
                                                                                  │
   字幕：内存事件 + 80ms 匹配 mpv time-pos → osd-overlay（ASS 叠加层，原地更新）──┤
   SRT：assets/live.srt 仅写盘供外部查看（不驱动播放器字幕轨）                      │
   弹幕：YouTube get_live_chat 轮询 → 按 timestampUsec 与画面节目时刻对齐 → 右侧栏上屏（只显示、不翻译）
```

**时间轴设计核心**：音频 PCM 采样时间、ASR 字幕时间戳、mpv `time-pos` 同源（`offset=0`）；弹幕利用 HLS `#EXT-X-PROGRAM-DATE-TIME` 的首段节目时刻 `pdt_origin`，当前画面真实节目时刻 = `pdt_origin + time-pos`，因此字幕、弹幕在视频暂停/缓冲时都与画面同步停住。

---

## 3. 各阶段工作详情（问题 → 根因 → 方案 → 验证）

### 3.1 严重卡顿：`-re` 导致延迟缓冲形同虚设（已提交进 `v0.2-gui-stable`）
- **现象**：用指定 YouTube 直播测试卡顿严重；用户怀疑“延迟播放机制没生效”。
- **根因**：
  - 暂停-开播计时动作确实执行了，但缓冲没攒起来；`ffmpeg` 输入加了 `-re`（限制 1x、追赶上限 1.05x）且 `-live_start_index -1` 从最后一个 2s 分片起播。
  - 实测本机刷新一次 `manifest.googlevideo.com` m3u8 要 1.5~2.2 秒，`-re` 迫使 ffmpeg“先睡等墙钟→再串行花 2 秒拉分片”，实际供给仅约 **0.6 倍速**，滞后一路涨到 12~35s 并跳过过期分片；9 秒等待只攒了约 2.5s 缓存。
- **方案**：直播 ffmpeg 分支去掉 `-re`（`--local` 本地模拟保留）；`-live_start_index -1` 仅加给 HLS URL（非 HLS 加此参数会报 `Option live_start_index not found` 直接退出）。
- **验证**：去掉 `-re` 后无 ASR 纯流 `vel=1.00`、`paused-for-cache` 归零；完整管线 115 秒监测 `pfc=0`、`late=0`、平均 ASR 0.61s。

### 3.2 长播顿挫、停止再开始异常、启动报错锁死（已提交进 `v0.2-gui-stable`）
- **字幕轨重挂引发非网络顿挫**：
  - 消因实验证明每次 `sub_reload` 或 `sub-remove + sub-add` 会触发 mpv `deselect track` → **cascade seek** → 重配所有轨道，`avsync` 跳到 0.3~1.3s，`time-pos` 卡一下再加速追赶。同条件下禁用 `sub_reload` 后这类顿挫归零，禁用 `paintGL` 无效——证明不是 Wayland 呈现问题。
  - **改为 `osd-overlay`（`format=ass-events`）**：内存事件按 80ms 匹配 `time-pos`，只在文本变化时更新固定 `id=7` 的 overlay；首次初始化后单次更新约 0.01~0.06ms，零轨道切换、零 seek。
  - **竖屏画幅顾虑**：过去从 ASS 改 SRT 是因为 `sub` 字幕轨会按视频画幅裁剪。实测 `osd-overlay` 走独立 OSD 层，竖屏窄画幅下字幕延伸到两侧黑边也不被裁；并加 Python 按显示宽度的自动换行防超窗宽。
- **停止慢与按钮锁死**：
  - 启动异常（如 `yt-dlp` 失败）时 `self.finished` 只有 `mt_worker` 才置位，导致「开始」按钮永久禁用；停止后线程队列阻塞导致按钮需 3~8s 才恢复。
  - 修复：`Pipeline.run` 的 `finally` 统一 `stop_event.set()`、唤醒队列、杀并 `wait` ffmpeg、关 `feeder`/bridge/日志句柄并 `finished.set()`；GUI 改为按 `thread.is_alive()` 恢复按钮；`mt_worker` 停止时跳过未完成 HTTP 翻译直接退出。停止时间降至 **0.5~1.0s**，线程 0 残留。
- **硬解假生效**：`hwdec=vaapi` 在 libmpv OpenGL 路径实测 `hwdec-current=no`（静默回退软解）；改为 `hwdec=auto` 后日志确认 `Using hardware decoding (vaapi-copy)`。
- **分辨率偷跑 1080p**：原 `bv*[height<=H]+ba/b` 中兜底 `/b` 无高度限制，设 `height=720` 实际抓到 `301`（1080p60，5.5Mbps）。改为严格优先选 `height` 内**单流音视频 HLS**（720→300、480→94、360→93），杜绝合并双 HLS 输入与超清偷跑。
- **并发安全**：`write_srt` 加模块级锁与独立 `.tmp` 命名、异常吞掉只记日志（绝不让写 SRT 失败杀掉 ASR/MT 线程）；`events` 只保留当前播放点之后及前 30s 内的窗口并设 500 条上限，杜绝长时间运行后无限膨胀。

### 3.3 网络饥饿的根因：`ffmpeg` HLS 单连接串行拉片与 `HlsFeeder`
- **实测证据**：同一批 4 个 720p 分片，串行下载耗时 **37.34s**（其中单分片卡 23.88s、聚合 0.53Mbps），并发 4 连接只花 **4.74s**（4.15Mbps，该慢连接换连接后 3.42s 就下完）。说明大波动常是单条 TCP 连接抽风，而 `ffmpeg` 傻等一根管子不预拉后续段，多少缓冲都会被饿穿；浏览器靠并发预拉 + ABR 降档所以更耐抖。
- **方案**：新增 `core/hls_reader.py` 的 `HlsFeeder`（httpx 默认 HTTP/1.1 连接池复用，**不是 HTTP/2**），6 连接并发预拉、超时砍掉换连接重下、按 sequence 拼接 TS 经本地 TCP 喂 ffmpeg（保留单读取者架构）。
- **结果**：mpv 缓存从长期 0.1~2s 变为稳定 **15~20s**，抗抖动能力显著提升（用户目视确认稳定抗波动，饿空后恢复快）。

### 3.4 YouTube Live Chat 弹幕侧栏（未提交，工作区中）
- **外观**（仿油管深色网页 Live Chat）：圆形头像、会员徽章、会员绿名/房管蓝名、原生彩色 emoji 与频道自定义表情图片、SuperChat 彩色卡片（取 YouTube 原生背景色与金额）、会员加入绿色高亮、细滚动条、只读底部框、「↓ 新消息」按钮与用户上翻暂停吸底。
- **控制**：顶栏「弹幕」开关按钮；进入全屏自动隐藏弹幕栏和顶栏，退出恢复；宽度可通过分隔条拖动。
- **同步（核心）**：后台 `YouTubeChat` 线程匿名轮询 `get_live_chat`（从 watch 页解析 `INNERTUBE_API_KEY`、clientVersion、`liveChatRenderer` 初始 continuation；用 `invalidation/timedContinuationData` 续传但按 0.5~1s 节奏轮询，不盲睡 10s GCM `timeoutMs`；相邻批次重叠约 70% 按内层 renderer 的 `id` 去重）。到点按节目时间释放（`heapq` 按 `(ts, counter)` 排序，`ts <= pdt_origin + time-pos` 才出队），只显示原文不翻译，保留「草」等日语梗。
- **Qt 实现细节与踩坑**：
  - 用 `QStyledItemDelegate` + `QTextDocument`（`loadResource` 返回 `QImage`）绘制，`sizeHint` 与 `paint` 共用 `_metrics` 计算高度；不用 `setItemWidget`（其 `sizeHint` 会被覆盖导致行高截断）。
  - `ImageCache` 6 线程下载头像/徽章/emoji（`yt4.ggpht.com` 单张常需 1~3s，2 线程会堵队列），用 `Signal(str, bytes)` 传回 GUI 线程生成 `QImage/QPixmap`（曾把信号写成 `Signal(str)` 传 2 参并在 `try` 内吞掉异常导致图全丢，已修复）。
  - 聊天拉取失败仅侧栏提示，绝不影响视频播放；停止时聊天线程及时退出。
- **实测验证**：真实活跃直播间全链路释放 194 条弹幕，`early_violations=0`（无一条早于画面出现）；中途暂停视频 6 秒弹幕新增 **0 条**（121→121），恢复后跟着恢复；头像、徽章、自定义表情图片截图确认正常。

### 3.5 快速预热 `fast_start`（未提交，工作区中）
- **思路**：把“固定干睡 `delay` 秒墙钟”改为“从 HLS DVR 窗口提前并发拉取过去 `delay+4` 秒的历史分片（已经躺在 CDN 上）+ mpv 实际媒体缓存达标即开播”。
- **实现**：`HlsFeeder` 增加 `start_backlog_secs` 按 PDT 选起始段（超出窗口自动钳到窗口最早段，无 PDT 回退原倒数第 3 段）；`Pipeline` 等 `demuxer-cache-duration >= max(8, delay)`（最低 1.5s）即开播，兜底上限 `max(1.5*delay, delay+4)`。
- **验证（360p，同一真流对照）**：点「开始」到开播从 **19.46s 缩到 8.23s**；首帧 PCM 后预热从 8.93s 缩到 **1.53s**；字幕 `late=0`。配置 `fast_start: false` 可随时切回旧固定等待逻辑。

### 3.6 清晰度免重启热切换（未提交，工作区中）
- **依据**：实测同一时刻 360p 与 720p 分片的 `sequence`、PDT、TS 内音视频 PTS 完全一致（`seq` 相同、首视频 PTS 同为 `4087.966667`），可直接在同一游标处换源而不影响时间轴。
- **实现**：
  - `HlsFeeder.switch_variant` 只替换未发出分片源；预下载 `done` 只保留 `cursor` 与 `cursor+1` 两段，其余立即按新源重拉，用 `_epoch` 丢弃在途旧结果并防 `< cursor` 段回写。
  - `resolve_hls_variant` 查 10 分钟内的格式缓存（`_RESOLVE_CACHE` 5 元组存 `formats`）选目标高度单流格式，**切清晰度 0 次额外 `yt-dlp` 调用**（缓存失效才重新解析一次）；`_CACHE_LOCK` 保护缓存读写。
  - GUI：顶栏新增清晰度下拉框（240/360/480/720/1080p），设置对话框改清晰度同步触发热切换；后台线程执行并加锁防快速连点乱序；结果通过信号回到 GUI 恢复下拉框可用状态。
- **验证**：真流 360→480→720→360 连续热切换，`ffmpeg` 0 解码错误、`time-pos` 连续。点击到画面变清晰约十几秒，这段时间是 mpv 已缓存内容在原清晰度下**不中断播完**（“已抓到的内容不变”的自然体现），随后自动变为新清晰度。

### 3.7 微顿挫修复与断流死锁修复（未提交，工作区中）
- **微顿挫（一帧卡一下、零点零几秒、频率高）**：
  - 排除干扰：之前 `paintGL` 0 次或掉帧数百的测试数据是被最小化窗口（`vo=libmpv` 在 `QWindow.isExposed=False` 时 Qt 不派发绘制、mpv 丢帧）以及 `xvfb-run` 未指定 `QT_QPA_PLATFORM=xcb`（环境带 `WAYLAND_DISPLAY` 导致 Qt 误连真实桌面 Wayland）污染的；`perf_counter` 与 `time.time` 混用也造成过测量过滤失真。
  - 真正代码 bug：旧 `paintGL` 每次无条件调 `mpv.render()`，而 Qt 非帧重绘（侧栏/状态栏/鼠标/窗口事件）也会调 `paintGL`，`mpv.render` 内部会抽走队列里的下一帧 → 提前抽帧后产生 **~20ms / ~47ms 交替间隔**。
  - 修复：`VideoWidget` 加 `_need_render` 门控（只有 mpv 帧回调才置 True 并在 `paintGL` 中 render，其余重绘直接复用 FBO 上一帧）；渲染改用独立 `_render_lock` 而非大锁 `_lock`，避免阻塞 `osd-overlay` 和查询；修正 `ADVANCED_CONTROL` 常量值为官方 10（未启用它，避免死锁要求）。
  - 曾尝试自写 QTimer 按 `target_time` 调度非阻塞绘制，实测反而加剧丢帧，**已撤回**。
  - **干净验证**（隔离 `xcb` Xvfb、两边 `exposed=True`、渲染帧数均 753、零丢帧）：`<25ms` 抢拍间隔 **194→0 次**，`>50ms` 滞后间隔 **22→0 次**，间隔 `p99` **200.2ms→35.0ms**，`p10/p50/p95` 从 `19.8/32.7/34.9ms` 变为 `32.5/33.2/34.5ms`。
- **网络恢复慢/永久卡死**：
  - 找到致命游标死锁：上游断流超过 HLS 窗口时 `cursor` 指向的分片从播放列表过期；原跳过判断用 `min(self.segs.keys())`，但 `self.segs` 残留大量 `< cursor` 旧键，永远掩盖窗口前滑 → `cursor` 永久停在已过期分片上，worker 只下新段、`writer` 死等旧游标 → **100% 永久卡死只能手动重开**。在 3 段短窗口流上 10 秒断网 100% 复现。
  - 修复：跳过判断改用本次最新列表的最小 `min(m.keys())`，同步清理 `segs/durs/done` 中 `< cursor` 的陈旧键，worker 也不向 `done` 写 `< cursor` 段。
  - 恢复参数优化：单分片超时 `7s→5s`；每任务单次认领重试 2 次即释放 `inflight` 给其他段让位；播放列表按目标周期扣除请求耗时刷新（不叠固定空等）。
  - 新增 `buffer_guard`（默认 `true`）：大波动恢复后若 mpv 正常播放（`pfc=0`）但缓存持续 `<2.2s`，在 20s 冷却保护下做一次最多 6s 的受控短重缓冲（攒回 ≥6s 即恢复），替代反复微卡。模拟 20s 低带宽波动中，恢复满速后连续 6s 平滑时间由 **10.0s 降至 7.8s**，缓存峰值由 4.1s 恢复到 **13.6s**。
  - `cache-pause-wait` 保持 mpv 默认 1s（实验表明调高会拉长重缓冲等待，不划算）。

### 3.8 `pi` 无头代码审查与选择性修复
- 运行方式：`pi --provider ustc --model deepseek-flash --thinking off -p --no-session --tools read,grep,find,ls`（只读白名单、无 session、关扩展/MCP）。
- 注意：USTC 的 `deepseek-flash` 用 `--thinking medium` 会报 `Request was aborted`，加 `--thinking off` 后正常。
- **采纳并修复**（均通过离线断言）：
  1. 停止后字幕残留：`EmbeddedPlayer.clear_overlay` 去掉 `_stopped` 拦截，`stop()` 在置 `_stopped=True` 前先清 overlay。
  2. `switch_resolution` 网络解析后再查 `stop_event` 取消本次切换（**不采纳** `finally` 抢 `_height_switch_lock`——会把停止卡住最多几十秒）。
  3. worker 不向 `done` 写 `< cursor` 段；`switch_variant` 同步清理 `durs` 旧键（**不采纳**弱化过期跳过的建议，保留防死锁跳过）。
  4. 弹幕 `_visuals` 缓存键由 `id(msg)` 改为 `msg.id`（原强引用下 `id` 也不会冲突，改字符串可读性更好）。
  5. `resolve_hls_variant` 对旧 4 元组缓存先清再只调一次 `resolve_live_detail`（不重复两次 `yt-dlp`）；`_RESOLVE_CACHE` 加 `_CACHE_LOCK` 保护读写。
- **驳回的误报**：`pop_due` 12s 窗口在暂停后会吞积压弹幕——实际 `program_time` 取自冻结的 `time-pos`，暂停期间不推进也不会弹出未来消息，恢复后不会误删。

### 3.9 解析直带 Firefox cookies 与本机代理配置
- **解析跳过匿名超时**：YouTube 解析默认第一下直接带 Firefox cookies（`--cookies-from-browser firefox --extractor-args youtube:player_client=web -J`），不再先跑匿名等超时；只有 cookies 失败才回退匿名。`_check_is_live` 放在重试 `try` 外，已下播链接直接报“直播已结束”，也避免 yt-dlp 在 `web` client 下把已下播直播解析成回放录像后误当直播播。
- **代理探测与配置**：
  - 本机 `127.0.0.1:10808` 是 `xray` 监听，HTTP CONNECT 与 SOCKS5 **两种协议实测都通**（Google `generate_204` 均返回 204）。
  - 选 **`http://127.0.0.1:10808`**：`.venv` 的 `httpx 0.29.0` 支持 `proxy=`，但未装 SOCKS 依赖 `socksio`，用 HTTP 代理零新增依赖。
  - 已写入 `~/.config/ytsubtitle/config.json` 的 `proxy` 字段，并加了设置界面「网络代理」输入框。
  - **走代理范围**：`yt-dlp`（`--proxy`）、HLS 预拉、YouTube 弹幕、聊天头像/emoji 图片；**直连范围**：USTC 翻译 API、本地 Python↔ffmpeg↔mpv TCP 桥接（设 `no_proxy`）。所有代理 `httpx` 客户端设 `trust_env=False` 防止系统环境变量二次干扰。

---

## 4. 当前用户配置（`~/.config/ytsubtitle/config.json`）

配置文件权限为 `0600`，`api_key` 仅保存在该文件（本总结不记录密钥内容）。当前非密钥配置值：

| 字段 | 当前值 | 说明 |
|---|---|---|
| `api_base_url` / `model` | `https://api.llm.ustc.edu.cn/v1` / `deepseek-flash` | USTC 翻译接口，**直连不走代理**；RPM 限制约 20 次/分钟 |
| `delay` | `9.0` | 人为延迟缓冲秒数（字幕/弹幕同步目标） |
| `height` | `720` | 清晰度上限（直播中可用顶栏下拉框热切换） |
| `max_speech` | `6.0` | VAD 强制分段上限（秒） |
| `batch_wait` / `batch_size` | `1.5` / `4` | 翻译攒批等待与单批句数（控制 RPM） |
| `sub_mode` | `bilingual` | 双语（中文 + 灰色小字原文） |
| `cookies_from_browser` | `""`（代码视同 `firefox`） | YouTube 解析使用哪个浏览器的 cookies |
| `proxy` | `http://127.0.0.1:10808` | 海外流量 HTTP 代理 |
| `fast_start` | `true` | 快速预热开关（`false` 恢复固定等 `delay` 秒） |
| `buffer_guard` | `true` | 薄缓存护底开关（`false` 关闭受控护底重缓冲） |

> 说明：若以后想把代理改成 `socks5://...`，需要先装 `httpx[socks]`（`socksio` 包）；当前 `http://` 不需要装任何东西。修改代理后，解析/HLS/弹幕在下次点「开始」生效，弹幕图片下载器代理在重启软件后生效。

---

## 5. 日常使用要点与已知边界

### 使用入口
- GUI：`./ytsub_gui.py`（重开加载最新代码）。粘贴直播 URL → 开始。
- 顶栏功能：URL、开始、停止、全屏、清晰度下拉框（直播中热切换）、设置、弹幕开关、日志开关。
- 全屏：`F` / 全屏按钮进入，`F` / `ESC` / 双击退出；进入全屏隐藏顶栏、状态栏、日志和弹幕栏。
- 字幕模式：双语 / 仅原文 / 仅翻译（内存字幕与磁盘 `assets/live.srt` 同步支持）。

### 已知边界与注意事项
1. **窗口最小化/完全遮挡**：`QOpenGLWidget` + `vo=libmpv` 在窗口最小化或 `isExposed=False` 时 Qt 停止调用 `paintGL`，mpv 会按音频时钟丢弃未渲染的视频帧——属于正常背压丢帧，不要把它误判成播放器卡死。
2. **DVR 窗口大小决定可预拉深度**：YouTube 不同直播间窗口在 3 段（约 6s）到 15 段（约 30s）间变化；窗口只有 3 段时预拉和追直播边缘后的缓存上限受物理限制，断流超窗恢复需要跳过已过期段（已支持自动跳过）。
3. **主播停推但平台未关流**：若主播推流卡住/停推而 YouTube 返回静态 m3u8（无 `#EXT-X-ENDLIST`，sequence 长时间不前进），内容本身不再更新；脚本侧目前不会把这种状态当成普通网络断流硬恢复。
4. **大带宽硬不足**：若本地可用带宽长期低于所选码率，仍会缓冲（网页端同样卡，只是浏览器会自动 ABR 降档）。现在可通过顶栏清晰度下拉框一键手动降档（无需重开）。
5. **弹幕范围**：目前支持 YouTube Live Chat（只读不翻译）；B 站弹幕未实现。B 站直播源若走非单流 HLS 或无高度匹配，清晰度热切换会提示下次开播生效，不影响当前播放。
6. **翻译 API 预热小请求**：每次开播 `Pipeline` 都会发一次 `Translator.warmup`（输入 `"回复：好"`、`max_tokens=8`，后台看约 7 输入 / 7~8 输出 token），属于刻意的小预热而非翻译异常；如需减少可后续改为每进程只预热一次或删除。
7. **回滚方式**：
   - 整体回到稳定版：`v0.2-gui-stable`（注意会先备份当前未提交改动）。
   - 仅关单项实验特性：配置文件改 `fast_start: false`、`buffer_guard: false`，或清空 `proxy`、修改 `cookies_from_browser`、用顶栏清晰度下拉框。

---

## 6. 工作区文件改动清单（相对 `v0.2-gui-stable`）

| 文件 | 状态 | 主要内容 |
|---|---|---|
| `core/youtube_chat.py` | 新增（未跟踪） | YouTube Live Chat 轮询、去重、按节目时刻到点释放队列、代理客户端 |
| `gui/chat_widget.py` | 新增（未跟踪） | 油管风弹幕侧栏、`QStyledItemDelegate` 绘制、异步图片缓存（走代理）、会员/SC 卡片 |
| `core/hls_reader.py` | 修改 | `HlsFeeder` 并发预拉；PDT 解析；`fast_start` 起点 `start_backlog_secs`；`switch_variant` 热切换与 `_epoch`；游标过期跳过死锁修复；代理支持 |
| `core/pipeline.py` | 修改 | `switch_resolution` 热切换与停止取消；`fast_start` 缓存达标开播；`buffer_guard`；`osd-overlay` 字幕上屏；启停 `finally` 完整清理；代理环境变量（保底 ffmpeg） |
| `core/sources.py` | 修改 | 严格 `height` 内单流 HLS 选择；默认直带 Firefox cookies + `web` client；`is_live` 拦截回放；可读报错；`resolve_hls_variant` 格式缓存；`_CACHE_LOCK`；yt-dlp `--proxy` |
| `core/player.py` | 修改 | `hwdec=auto`（VA-API 生效）；`cache_duration` / `paused_for_cache`；`osd-overlay` 接口；停止前清 overlay |
| `core/libmpv.py` | 修改 | `_b()` 兼容 int 防 ctypes 段错误；`hwdec=auto`；独立 `_render_lock`；修正 `ADVANCED_CONTROL` 常量值 |
| `gui/video_widget.py` | 修改 | `_need_render` 门控消除非帧 Qt 重绘抢帧顿挫 |
| `gui/main_window.py` | 修改 | 顶栏清晰度下拉框与热切换后台信号、弹幕侧栏集成与开关、全屏隐藏恢复、状态栏显示真实缓存、关键日志同步状态栏、启停按钮自恢复 |
| `core/config.py` | 修改 | 新增 `proxy`、`cookies_from_browser`（默认 firefox）、`fast_start`、`buffer_guard` 及 `get_proxy()` |
| `gui/settings_dialog.py` | 修改 | 新增 Cookies 浏览器与网络代理设置项 |
| `README.md` | 修改 | 架构图、配置表、热切换、弹幕栏、代理与故障排查文档同步 |

验证方式说明：所有离线语法编译、单元测试、mock 断言均通过；真流验证均在独立 Xvfb（显式 `QT_QPA_PLATFORM=xcb`）或单独测试进程完成，测试文件路径重定向到 `/tmp` 且不调用用户翻译 API（使用假 Translator），不触碰用户运行中的 GUI 进程。

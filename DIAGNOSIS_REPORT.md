# 直播卡顿与延迟缓冲失效排查报告

- 测试源：`https://www.youtube.com/watch?v=mj2nMTwKr-c`（HLS，`itag 94` 480p 音视频合流，分片 2s，播放列表 15 个分片 / 30s DVR 窗口）
- 用户配置：`delay=9.0s`、`height=480`
- 日期：2026-12-22

## 1. 结论

**“延迟播放”只生效了一半：到点取消暂停的动作执行了，但暂停期间缓冲池根本没攒起来。**

直接元凶是 commit `2d670eb` 在直播 ffmpeg 输入前加的 `-re`（限制按 1 倍速读流、追赶上限 1.05 倍），叠加 `-live_start_index -1`（从最后一个 2s 分片起播）：

1. 本机到 `manifest.googlevideo.com` 单次刷新 m3u8 的实测耗时为 **1.53~2.22s**（TTFB 1.13~1.93s），每个分片却只有 2s。
2. `-re` 禁止 ffmpeg 提前预拉后续分片，只能串行地“按墙钟 sleep → 再花约 2s 拉播放列表和分片”，网络往返延迟全部进入关键路径，ffmpeg 实际输出只有 **0.6 倍速**。
3. 因此 9s 延迟等待结束时，mpv 只攒到约 **2.5s** 缓存（而非 9s），开播后缓存长期只有 **0.13~2s**，反复触发 `paused-for-cache`（画面停住等数据），`time-pos` 速度多次跌到 0.17~0.53x，表现为“卡顿严重，没法看”。
4. ffmpeg 日志同步出现 `Resumed reading ... after a lag of Xs`（从 4s 一路涨到 12~35s）和 `skipping N segments ahead, expired from playlists`（分片过期跳段）。

次生影响：`-re` 下 PCM 音频几乎不超前于播放进度，ASR + 翻译（合计数秒）完成时 mpv 往往已播过该句，`fill_translation` 因 `ev[1] < now` 放弃回填译文，字幕翻译也会跟着缺失。

## 2. 排除的其他因素

- **机器性能 / ASR / 翻译慢**：16 核 CPU 充足；纯流（不接 ASR/翻译）对照即可完整复现卡顿。修复后实测平均 ASR 约 0.60s/句、翻译约 0.4~0.9s/次。
- **字幕重挂（`sub_reload`）**：单次约 14ms，修复后保留原有 `sub_reload` 逻辑，实测 mpv 丢帧数为 0，不是本次卡顿主因。
- **`audio_fed` 大于 `time-pos` 不是音字错位**：两者同为媒体时间轴，`audio_fed - time-pos ≈ 10s` 就是 mpv 的预读缓存量，字幕按媒体时间写入 SRT，因此仍能对准发声时刻上屏。

## 3. 改动的文件

源码仅改动 **2 个文件**（未改配置、依赖或凭据）：

1. `core/pipeline.py`
   - 直播分支 `ffmpeg_cmd` 删除 `"-re"`，让 ffmpeg 自由预拉 HLS 分片建立缓存；`--local` 本地文件分支保留 `-re`（模拟实时流）。
2. `core/sources.py`
   - YouTube 分支仅在 URL 为 HLS（含 `hls` 或 `.m3u8`）时添加 `-live_start_index -1`。原代码无条件添加，非 HLS 输入会让 ffmpeg 直接报 `Option live_start_index not found` 退出（exit 8）。

非源码产物说明：
- `assets/` 下的 `capture.wav`、`ffmpeg.log`、`live.srt` 为测试运行期生成/覆盖，已被 `.gitignore` 忽略。
- 临时测试脚本与日志放在 `/tmp/ytsub_diag/`，不在仓库内。

## 4. 修复后验证结果（同一测试直播、delay=9s、height=480）

| 测试项 | 修复前（含 `-re`） | 修复后（去 `-re`） |
|---|---|---|
| 纯流对照（40~50s） | 9s 只攒 ~2.5s 缓存；`paused-for-cache` 累计 3s，多次速度跌到 0.2~0.5x | 开播缓存约 15s，稳态 12~15s；`paused-for-cache=0`，`vel=1.00`，ffmpeg 0 报错/跳段 |
| 完整 Pipeline（ASR+翻译，115s 播放监测） | — | `paused-for-cache=0`；跳过前 3s 后最低 `vel=0.97`，最低缓存 6.87s（稳态 10~12s）；30 句 **迟到 0 句**，平均 ASR 0.61s、平均翻译 0.92s；SRT 30 块中 29 块含译文 |
| 真实 GUI（PySide6 + libmpv OpenGL，Xvfb 离屏 95s） | — | `paused-for-cache=0`，**mpv 丢帧 0**，渲染回调中位数 30.0 fps（与片源一致）；17 句 **迟到 0 句**，17/17 块均有中文译文 |

用户实机目视确认：修复后测试画面观看已不再卡顿。

---

## 第二轮排查补充：长播顿挫、停止再开始后卡死、`yt-dlp` 报错

针对“去掉 `-re` 后改善明显，但看一段时间后又卡；点停止再直接开始，放一小段又卡”，用高分辨率采样（50ms 采 `time-pos`/`avsync`/缓存）和消因对照重新排查，得到 4 个独立成因（均与 Wayland 无关）：

1. **ffmpeg 自带 HLS demuxer 单连接串行拉片，单个分片抽风就能饿穿 9s 缓冲**
   - 实测同一批 4 个 720p 分片：串行下载耗时 **37.34s**（其中一个分片单独卡 **23.88s**，聚合仅 0.53Mbps）；同一批分片改 4 连接并发下载只需 **4.74s**（4.15Mbps），所有分片都在 2.4~4.7s 内完成。说明很多“断粮”并非整网断流，而是单条 TCP 连接卡死，ffmpeg 傻等它且不预拉后续分片。
   - 9s 延迟只是暂停墙钟，串行进货一旦单次卡 >9s 照样饿穿。
   - **修复**：新增 `core/hls_reader.py`（`HlsFeeder`），6 连接并发预拉后续分片、单分片超过 7s 即中止换新连接重下、404 未就绪自动重试、严格按 sequence 拼接 MPEG-TS 经本地 TCP 喂给 ffmpeg（保留单读取者时间轴架构，`offset=0`）。状态栏实时显示真实媒体缓存（`demuxer-cache-duration`）。

2. **分辨率选择器静默回退 1080p60 + `yt-dlp` 风控 / 回放误判 / 报错吞 stderr**
   - 原 `-f "bv*[height<=H]+ba/b"` 的兜底 `/b` 无高度限制：实测设 `height=720` 实际选中 `301`（1080p60，5.55Mbps），9s 缓冲只攒到 1.6s，`pfc` 累计 28s。修复后严格选 `height` 以内单流音视频 HLS（720→`300`、480→`94`），非 HLS URL 不加 `-live_start_index`，解析结果缓存 60s 避免频繁请求。
   - 当前出口 IP 触发 YouTube 匿名风控（`Sign in to confirm you're not a bot`）。已加自动回退：`--cookies-from-browser firefox --extractor-args youtube:player_client=web`（匿名超时收紧到 18s），新增配置项 `cookies_from_browser` 和 GUI 设置项。
   - 已下播链接在 `web` client 下可能返回回放录像格式而“解析成功”，已加 `is_live` 检查拦截；`yt-dlp` 失败改为抛出真实原因（如“直播已结束”），不再显示 `Command '[...]'`。
   - 原代码任何启动异常都会让 `self.finished` 永不置位，导致“开始”按钮永久变灰。已在 `Pipeline.run` 的 `finally` 中统一清理并置位 `finished`，GUI 只按线程是否存活恢复按钮；停止耗时从 3~8s 降到 **0.5~1.0s**，worker 线程 0 泄漏。

3. **字幕轨重挂（`sub_reload` / `sub-reload`）是非网络顿挫的元凶，与 Wayland 无关**
   - 消因对照（同一 720p60 流，~30 个 1s 窗口）：原版 `sub-remove`+`sub-add` 出现 5 次缓存充足但 `vel<0.8` 的卡顿及 5 次追赶尖峰；仅禁掉 `sub_reload` 后降为 **0 次 / 0 次**；仅禁掉 `paintGL` 仍有 5 次卡顿。且 mpv 日志显示 `sub-reload` 会执行 `deselect track` → cascade `seek` → 重配所有轨道，把 `avsync` 冲到 0.3~1.3s。
   - 之前设置 `hwdec=vaapi` 在 libmpv OpenGL 路径实际回退软解（`hwdec-current=no`），改为 `hwdec=auto` 后实测生效 `vaapi-copy`。
   - **修复**：不再让 `Pipeline` 调用 `sub_add`/`sub_reload`。改为内存时间轴定时匹配（80ms）+ mpv `osd-overlay`（`ass-events`）原地更新同一条 overlay：只在文字变化时发一次命令（后续单次约 0.01~0.06ms），零轨道切换、零 seek。SRT 文件照常写盘供查看，仅去掉重挂播放器。
   - 竖屏画幅裁剪问题：`osd-overlay` 走 mpv OSD 层而非 `sub` 字幕轨，不按竖屏视频窄画幅裁剪；并已加 Python 端显示宽度自动换行，防止超长句超出窗口左右边缘。

4. **第二轮真流验证（YouTube `VGn5bb2VgFM` 720p60，delay=9s）**
   - 两轮播放（含停止后立即重开）：`pfc_secs=0`、最低缓存 15.9s / 19.7s、`median_vel=1.00`、无加速追赶尖峰、字幕 `late=0`；停止耗时 0.49s / 0.99s、无线程残留；硬解日志 `Using hardware decoding (vaapi-copy)`。
   - 实测确认 `osd-overlay` 在竖屏视频下字幕延伸到黑边不被裁剪、在 720p60 横屏下双语样式正常；启动失败自动恢复“开始”按钮并显示“直播已结束”等人话错误。

（注：`hwdec` 在 commit `85c2e64` 中曾写为 `vaapi`，本次已改为 `auto` 才真正生效硬解。）

备注：GUI 测试在全部播放与统计结束、`win.close()` 销毁阶段，于 Xvfb/Mesa（`Xe KMD experimental` 警告环境）下出现一次 libmpv 退出段错误，发生在测试完成之后，与播放卡顿无关，建议后续在正常桌面关闭流程中单独留意。

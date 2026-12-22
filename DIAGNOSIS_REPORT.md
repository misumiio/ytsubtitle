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

备注：GUI 测试在全部播放与统计结束、`win.close()` 销毁阶段，于 Xvfb/Mesa（`Xe KMD experimental` 警告环境）下出现一次 libmpv 退出段错误，发生在测试完成之后，与播放卡顿无关，建议后续在正常桌面关闭流程中单独留意。

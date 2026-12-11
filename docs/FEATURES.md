# 功能总览（按功能 / 关键词检索）

> 基线版本 **1.1.0-0076**。本文是「按功能找东西」的总入口：每一节先给**搜索关键词**（中英文同义词，GitHub 搜索、`Ctrl+F` 都能命中），再给入口、接口、设置键、契约文档与源码位置。
> 只看安装与使用：[README](../README.md)；看历史版本：[CHANGELOG](CHANGELOG.md)；看接口细节：各 `*_CONTRACT.md`。

## 0. 关键词速查表

| 想找的功能 | 搜索这些词 | 去哪看 |
|---|---|---|
| 重复文件扫描 | 重复文件 / 去重 / dedupe / duplicate / 精准哈希 / SHA-256 / MD5 | [§1](#1-扫描与判重) · [CONTRACT](CONTRACT.md) |
| 内容相似（图片/文档） | 内容相似 / similarity / MinHash / LSH / dHash / 感知哈希 / 特征 | [§1.2](#12-内容相似模式) · [SIMILARITY_CONTRACT](SIMILARITY_CONTRACT.md) |
| 视频相似 | 视频相似 / video similarity / pHash / DTW / 抽帧 / 硬解 | [§1.3](#13-视频视觉相似) · [VIDEO_CONTRACT](VIDEO_CONTRACT.md) |
| 增量扫描 / 哈希缓存 | 增量 / incremental / hash cache / 跳过重新读盘 | [§1.4](#14-增量扫描与哈希缓存) · [INCREMENTAL_SCAN_CONTRACT](INCREMENTAL_SCAN_CONTRACT.md) |
| 保留规则 | 保留策略 / keep rules / 最晚创建 / 创建时间 / 平局人工 | [§1.5](#15-保留策略与保留规则链) · [CONTRACT §5](CONTRACT.md) |
| 排除规则 / `.ignore` | 排除 / exclude / ignore 文件 / 影视附属文件 / nfo / 海报 | [§1.6](#16-排除规则) · [CONTRACT §6](CONTRACT.md) |
| 预览 / 删除 / 回收站 | 预览 / 播放 / 缩略图 / 删除 / 回收站 / recycle / 永久删除 / 恢复 | [§2](#2-结果预览与删除) · [PREVIEW_PROTECTION_CONTRACT](PREVIEW_PROTECTION_CONTRACT.md) |
| 删除白名单 | 白名单 / protect / 保护后缀 / 附属文件 | [§2.2](#22-删除白名单) |
| 硬链接合并 | 硬链接 / hardlink / 合并 / Btrfs / FICLONE / 释放空间 | [MERGE_TRASH_CONTRACT](MERGE_TRASH_CONTRACT.md) |
| 计划扫描 | 计划 / 定时 / schedule / cron / 负载 | [NOTIFICATION_SCHEDULE_CONTRACT](NOTIFICATION_SCHEDULE_CONTRACT.md) |
| 通知 | 通知 / Webhook / Telegram / 告警 | [NOTIFICATION_SCHEDULE_CONTRACT](NOTIFICATION_SCHEDULE_CONTRACT.md) |
| 字幕 / ASR | 字幕 / subtitle / ASR / 语音识别 / Whisper / OpenAI 兼容 / srt / vtt | [§4](#4-字幕asr--翻译--批量) · [SUBTITLE_CONTRACT](SUBTITLE_CONTRACT.md) |
| 翻译 | 翻译 / translate / LLM / 双语 / 译文 | [SUBTITLE_CONTRACT](SUBTITLE_CONTRACT.md) |
| 批量字幕 / 目录监控 | 批量 / batch / 目录监控 / watcher / 失败重试 | [SUBTITLE_BATCH_CONTRACT](SUBTITLE_BATCH_CONTRACT.md) · [SUBTITLE_ASR_V2_CONTRACT](SUBTITLE_ASR_V2_CONTRACT.md) |
| 下载（直链 / m3u8 / DASH） | 下载 / download / HLS / m3u8 / DASH / mpd / AES-128 / 合并 MP4 | [§5](#5-下载中心) · [DOWNLOAD_CONTRACT](DOWNLOAD_CONTRACT.md) |
| 网页解析 / cURL | 解析 / parse / 播放网页 / cURL / 防盗链 / referer / cookie | [§5.4](#54-播放网页解析与登录态) |
| 订阅下载 | 订阅 / RSS / Atom / 自动下载 / seen | [§5.5](#55-订阅下载) |
| 列表页批量导入 / 组级串行 | 列表页 / 导入 / 分类页 / 苹果CMS / serial / 一次一个 | [§5.7](#57-列表页批量导入与组级串行) · [DOWNLOAD_CONTRACT §19](DOWNLOAD_CONTRACT.md) |
| 整站后台采集 / 全部分页 | 整站 / 全站 / 后台采集 / 采集任务 / crawl / 分类枚举 / 入口页 / 全部分页 / 不限页数 / 同域 / 进度 / 取消 / 重启续跑 | [§5.8](#58-整站后台采集) · [DOWNLOAD_CONTRACT §20](DOWNLOAD_CONTRACT.md) |
| 下载去重 / 自动重试 | 去重跳过 / skip existing / 自动重试 / 退避 / backoff / Retry-After | [§5.6](#56-下载去重与失败重试) |
| 格式转换 | 转换 / convert / 换容器 / remux / 重编码 / transcode / VAAPI / 硬件编码 | [§6](#6-格式转换) · [CONVERT_CONTRACT](CONVERT_CONTRACT.md) |
| 音视频合成 | 合成 / merge / 拼接 / concat / 混流 / mux | [§7](#7-音视频合成) · [AV_MERGE_CONTRACT](AV_MERGE_CONTRACT.md) |
| 任务中心 / 日志 / 体检 | 任务 / 日志 / log / 审计 / audit / 权限体检 / 深链 | [§8](#8-任务与运维) · [CONTRACT §8](CONTRACT.md) |
| 安装 / 部署 / 排错 | 安装 / SPK / DSM / 打包 / 权限 / TLS / 升级 / 日志 | [SPK_PACKAGING](SPK_PACKAGING.md) |
| 存储 / 数据库 | SQLite / schema / WAL / 迁移 / 备份 / checkpoint | [STORAGE_CONTRACT](STORAGE_CONTRACT.md) |
| 安全 / 鉴权 | 登录 / CSRF / Origin / SSRF / 路径校验 / 密钥 | [CONTRACT §2](CONTRACT.md) · [README 安全摘要](../README.md#安全设计摘要) |

---

## 1. 扫描与判重

**关键词**：重复文件、去重、dedupe、duplicate files、精准哈希、SHA-256、MD5、三级漏斗、采样指纹、排除目录、批量扫描。

| 功能 | 入口 / 接口 | 说明 | 文档 |
|---|---|---|---|
| 精准模式（默认） | `POST /api/scans` · 扫描页「精准哈希」 | 大小 → 头/尾/中段快速采样 → 全量 SHA-256/MD5；按 `(size, hash)` 成组，文件名不参与判重 | [CONTRACT §4](CONTRACT.md) |
| 扫描范围 | `POST /api/scans` 的 `roots` / `excludes` | 共享文件夹子树多选、排除目录；枚举上限默认 500,000 文件 | [CONTRACT §4](CONTRACT.md) |
| 并发与限速 | 扫描页选项 / 设置 | 并发 1–4、全局限速 `hash_rate_mbps`（0=不限）、快速采样大小、跳过空文件/隐藏/系统文件 | [CONTRACT §5](CONTRACT.md) |
| 暂停 / 继续 / 停止 | `POST /api/scans/{id}/pause|resume|stop` | 断点持久化；继续时逐条校验 `size/mtime_ns/inode/dev` | [RESUME_CONTRACT](RESUME_CONTRACT.md) |
| 结果分组查询 | `GET /api/scans/{id}/groups` | 分页、搜索、排序、`match_type`、`new_only` | [CONTRACT §7](CONTRACT.md) |
| 导出 | `GET /api/scans/{id}/csv|xlsx` | CSV（BOM）/ Excel | [CONTRACT §7](CONTRACT.md) |

### 1.2 内容相似模式

**关键词**：内容相似、similarity、MinHash、LSH、dHash、感知哈希、特征向量、PDF/DOCX、人工复核。

- 入口：扫描页「内容相似」；`scan_mode=similar`。先跑精准，再对允许类型抽特征（文本 5-gram MinHash、PNG dHash、PDF/DOCX/ODT 文本、可选二进制分片），LSH 取候选，按阈值分组。
- 设置：`similarity_threshold`（默认 85）、`similarity_extensions`、`similarity_exclude_extensions`、`similarity_concurrency`、`similarity_max_file_mb`、`similarity_allow_binary`、`similarity_cache`。
- 门禁：相似组默认不勾选、禁止组级全选，删除需 `confirm_similar=true` + 已复核组 ID。
- 文档：[SIMILARITY_CONTRACT.md](SIMILARITY_CONTRACT.md)。

### 1.3 视频视觉相似

**关键词**：视频相似、video similarity、pHash、DTW、抽帧、硬解、VAAPI、QSV、NVDEC、置信度。

- 入口：设置 / 扫描页视频相似开关（默认关）；`video_similarity_enabled=true`。
- 算法：按总时长抽 5–100 帧 → 32×32 灰度 pHash → DTW 比较；v2 增加中心裁剪、±3 帧时间轴对齐、可选音频签名/ASR 文本签名；置信度分档 `same_source / likely_same / possible`。
- 设置：`video_extensions`、`video_similarity_threshold`、`video_concurrency`、`video_hwaccel`（auto/off/vaapi/qsv/nvdec/videotoolbox）、`video_max_file_mb`、`video_timeout_sec`、`video_cache`、`video_center_crop_enabled`、`video_offset_align_enabled`、`video_audio_signature_enabled`、`video_asr_*`、`ffmpeg_path`。
- 文档：[VIDEO_CONTRACT.md](VIDEO_CONTRACT.md)、[VIDEO_MATCHING_V2_CONTRACT.md](VIDEO_MATCHING_V2_CONTRACT.md)。

### 1.4 增量扫描与哈希缓存

**关键词**：增量扫描、incremental、hash cache、指纹缓存、new_only、changed_since_last_scan。

- 缓存键 `(dev, inode)`，校验 `size + mtime_ns + 算法 + 采样配置`；命中直接复用 quick/full 哈希。
- 结果标记 `new_since_last_scan` / `changed_since_last_scan` / `hash_cached`；`groups?new_only=1` 只看增量。
- 设置：`incremental_scan`（默认 true）；缓存上限 `HASH_CACHE_MAX_ENTRIES=300000`。
- 文档：[INCREMENTAL_SCAN_CONTRACT.md](INCREMENTAL_SCAN_CONTRACT.md)。

### 1.5 保留策略与保留规则链

**关键词**：保留策略、keep_mode、最晚创建、最早创建、指定路径、保留规则链、平局人工。

- `keep_mode`：`latest`（默认）/ `earliest` / `pinned`；`keep_rules` 有序规则链（12 种规则：创建/修改/访问时间、体积、路径优先级、文件名通配符或正则、内嵌字幕/音轨）。
- 创建时间优先 `statx` btime；不支持时整组按 mtime 并标警示。
- 文档：[CONTRACT §5](CONTRACT.md)。

### 1.6 排除规则

**关键词**：排除、exclude、`.ignore`、gitignore、影视附属文件、nfo、海报、sidecar。

- basename 正则 / 通配符 → 目录内 `.ignore`（gitignore 常用子集）→ `excludes` 整棵子树；影视附属文件默认只跳过「与同目录视频同名」的字幕/海报/nfo。
- 设置：`exclude_name_regex`、`exclude_name_glob`、`ignore_file_enabled`、`media_sidecar_mode=skip|include`。
- 文档：[INCREMENTAL_SCAN_CONTRACT.md](INCREMENTAL_SCAN_CONTRACT.md)、[CONTRACT §6](CONTRACT.md)。

---

## 2. 结果预览与删除

**关键词**：预览、preview、缩略图、播放、对比、删除、二次确认、回收站、recycle、恢复、永久删除、硬链接合并。

| 功能 | 入口 / 接口 | 说明 |
|---|---|---|
| 分组报告 | 扫描结果页 | 路径、大小、哈希、时间、匹配类型、相似度；保留项高亮 |
| 预览增强 | `GET /api/preview` | 视频缩略图条、媒体信息、并排对比；Range 流式播放 |
| 删除计划 | `POST /api/scans/{id}/delete-plan` | 生成计划（保留/删除清单），不执行 |
| 执行删除 | `POST /api/scans/{id}/delete` | 服务端逐文件重校验；默认移入回收站；两次确认 |
| 套件回收站 | `GET /api/trash`、`restore`、`purge` | 独立回收站 `#duplicate-cleaner-trash`；整组恢复；永久删除需输入口令 |
| 硬链接合并 | `POST /api/scans/{id}/merge` | 精准组、同文件系统；可「恢复为独立副本」（Btrfs FICLONE） |

### 2.2 删除白名单

**关键词**：白名单、protect、保护后缀、保护目录、文件名正则、附属文件。

- 设置：`protect_enabled`、`protect_extensions`、`protect_dirs`、`protect_name_regex`、`protect_sidecar_files`；命中项不可勾选，删除计划与执行前各再校验一次。

---

## 3. 自动化

**关键词**：计划扫描、定时、schedule、Webhook、Telegram、通知、告警。

- 计划扫描：`scheduled_scan_enabled`、`scheduled_scan_rules`（`daily 03:30`、`weekly mon,wed 04:00`、`interval 360`）、`scheduled_scan_roots`、`scheduled_scan_max_load`。
- 通知：`notify_enabled`、`notify_channels`（webhook/telegram）、`notify_events`、凭据键；失败/完成/释放空间阈值触发；DSM 系统通知自 v0060 移除。
- 文档：[NOTIFICATION_SCHEDULE_CONTRACT.md](NOTIFICATION_SCHEDULE_CONTRACT.md)。

---

## 4. 字幕（ASR / 翻译 / 批量）

**关键词**：字幕、subtitle、ASR、语音识别、Whisper、WhisperLiveKit、OpenAI 兼容、LLM、翻译、双语、srt、vtt、批量、目录监控、失败重试、音轨选择、删除任务、清空已完成、delete、clear。

| 功能 | 入口 / 接口 | 说明 | 文档 |
|---|---|---|---|
| 单文件字幕 | `POST /api/subtitles` | 选音轨 → 抽音频分块 → ASR → SRT（可写 VTT） | [SUBTITLE_CONTRACT](SUBTITLE_CONTRACT.md) |
| 翻译 | `POST /api/subtitles/{id}/translate` | 默认译文；LLM 翻译；双语输出 | 同上 |
| 批量 / 目录 | `POST /api/subtitles/batch` | 目录递归、批次组、补翻译、进度、取消剩余、强制删除 | [SUBTITLE_BATCH_CONTRACT](SUBTITLE_BATCH_CONTRACT.md) |
| 队列与并发 | `GET /api/subtitles/queue`、任务页设置 | 并发 1–4（默认 1）、已完成保留上限 20–1000（默认 200） | 同上 §23 |
| 删除任务 | 任务页「删除」/「删除所选」/「清空已完成」/「清空失败·取消」/「失败任务」面板删除；`POST /api/subtitles/batch-actions`（`action=delete`）、`POST /api/subtitles/clear-finished` | 仅已完成/失败/已取消可删；只删任务记录与任务目录，**保留视频旁字幕** | [SUBTITLE_BATCH_CONTRACT §25](SUBTITLE_BATCH_CONTRACT.md) |
| 失败分类与重试 | 任务明细 | 分类 `timeout/network/provider/internal` 等；自动重试次数 0–3 | [SUBTITLE_ASR_V2_CONTRACT](SUBTITLE_ASR_V2_CONTRACT.md) |
| 音轨 / 负载 / 监控 | `subtitle_audio_*`、`subtitle_max_load`、`subtitle_watch_*` | 指定音轨、目录监控（轮询）、负载阈值 | 同上 |
| 连接测试 | `POST /api/subtitles/test` | ASR/LLM 连通性与模型列表 | [SUBTITLE_CONTRACT](SUBTITLE_CONTRACT.md) |

- 关键设置：`subtitle_enabled`、`subtitle_asr_base_url/model/api_key/timeout_sec/chunk_sec`、`subtitle_llm_*`、`subtitle_concurrency`、`subtitle_job_limit`、`subtitle_translate_enabled`、`subtitle_skip_existing`、`subtitle_output_mode`、`subtitle_write_vtt`。

---

## 5. 下载中心

**关键词**：下载、download、HLS、m3u8、DASH、mpd、AES-128、合并 MP4、分片、断点续传、解析、cURL、RSS、订阅、限速、命名模板、自动重试、退避、清空已完成。

| 功能 | 入口 / 接口 | 说明 | 文档 |
|---|---|---|---|
| 直链下载 | `POST /api/downloads` | HTTP Range 断点续传 | [DOWNLOAD_CONTRACT](DOWNLOAD_CONTRACT.md) |
| HLS / DASH | 同上 | TS/fMP4 多码率、AES-128 本地解密、音视频轨合并为 MP4 | 同上 |
| 队列与控制 | `GET /api/downloads/queue`、`{id}/pause|resume|cancel|retry` | 并发 1–4（默认 2）、优先级、批量操作、CSV 导出 | 同上 |
| 清空已完成 / 失败 | `POST /api/downloads/bulk`（`action=clear_finished`） | 删除已完成或失败/已取消任务记录，**保留已下载文件** | 同上 §18 |
| 本地化目录 | 任务设置 | 输出目录必须在共享文件夹内；子目录模板；`.dcpart` 原子改名 | 同上 |
| 命名模板 | `download_name_template` | `{title}{site}{date}{height}{season}{episode}…`；产物名按**字节**裁到 238 字节主体（v0076，见 §15.4） | 同上 §15.4 |
| 分时限速 | `download_offpeak_*` | 低谷窗口换档，支持跨零点 | 同上 §15.3 |

### 5.4 播放网页解析与登录态

**关键词**：网页解析、page parse、m3u8 提取、防盗链、referer、cookie、cURL、bookmarklet。

- `POST /api/downloads/parse`：静态提取 `<video>/<source>/data-*`、JSON-LD、播放器脚本中的 m3u8/直链；可选粘贴页面源码或浏览器 Copy as cURL（`parse_session` 15 分钟，仅用于随后提交）。
- 文档：[DOWNLOAD_CONTRACT §14](DOWNLOAD_CONTRACT.md)。

### 5.5 订阅下载

**关键词**：订阅、RSS、Atom、自动下载、定时检查、seen 去重。

- `GET/POST /api/downloads/subscriptions`、`{sub_id}/check`；同一订阅最近 200 条地址不重复入队；总开关 `download_subscribe_enabled`。
- 文档：[DOWNLOAD_CONTRACT §16](DOWNLOAD_CONTRACT.md)。

### 5.6 下载去重与失败重试

**关键词**：下载前去重、skip existing、自动重试、指数退避、backoff、Retry-After、等待重试、清空已完成、clear finished。

- 去重：目标文件已存在且体积一致 → 任务直接完成（`skipped=true`），不消耗流量；`download_skip_existing` 默认开。
- 退避重试：`min(cap, base×factor^(n-1))` + 0–20% 正向抖动；默认 60s → 180s → 540s → 1620s → 1800s（封顶），最多 5 次；只重试 5xx/408/425/429/断网/分片/内部错误，4xx 立即失败；支持 `Retry-After`。
- 清空已完成：下载页「下载任务」工具栏点「清空已完成」→ 二次确认后删除已完成任务记录（不删除已下载文件）；「清空失败/取消」同理清失败与已取消任务；接口 `POST /api/downloads/bulk` + `{"action":"clear_finished","scope":"done"}`，范围另支持 `failed/cancelled/failed_cancelled/finished`。
- 设置：`download_auto_retry`、`download_auto_retry_max`、`download_auto_retry_base_sec`、`download_auto_retry_factor`、`download_auto_retry_cap_sec`。
- 文档：[DOWNLOAD_CONTRACT §15.1–15.2](DOWNLOAD_CONTRACT.md)、[§18](DOWNLOAD_CONTRACT.md)。

### 5.7 列表页批量导入与组级串行

**关键词**：列表页、导入、分类页、苹果CMS、MacCMS、批量导入、组级串行、serial、一次一个、串行下载。

- `POST /api/downloads/catalog`（`{url, max_pages≤50, max_items≤200, resolve}`）：解析苹果CMS / MacCMS 形态列表页的条目（标题 / 封面 / 详情 / 播放页），`resolve=true` 时逐条打开播放页取出 m3u8 或直链。停止原因：`empty_page` / `duplicate_page` / `no_next_page` / `max_items` / `max_pages` / `fetch_failed`；**翻页只认「本页 0 条目」「本页全是重复」**，不信分页导航页码。
- 界面：下载页 →「导入列表页」→ 填地址、页数、条数（**默认 1 页 20 条**）→ 表格勾选（未取到地址的行置灰）→「加入下载」，组名默认用列表页分类名。
- **组级串行**：创建组时 `serial=true`（界面默认勾上）→ 本组**一次只下载一个**；全局并发数 `download_concurrency` 不变，其它组照常并发。队列任务行显示「串行」徽标（`group.serial`）；已存在的组用 `POST /api/downloads/groups/{id}/serial` 切换（界面暂未接），下一个调度周期（≤0.3s）生效，不打断正在跑的任务。
- 边界：只支持 `.html` + `-N` 翻页；服务端直出 HTML 才行，JS 渲染 / 人机验证站点改用 §5.4「解析网页」粘贴源码或 cURL。
- 文档：[DOWNLOAD_CONTRACT §19](DOWNLOAD_CONTRACT.md)。

### 5.8 整站后台采集

**关键词**：整站采集、后台采集、采集任务、crawl、分类枚举、入口页、跳转壳、全部分页、不限页数、同域、外链跳过、进度、取消、重启续跑、按分类导入、节流、限速、页间隔、逐条间隔、尝试次数、defaults 预填、分类数量、分类清单、按分类下载。

- 与 §5.7 的区别：那是**同步**导入（浏览器等结果，最多 50 页 / 200 条）；这里是**后台任务**——提交一个地址就能走完整条链：站点入口页 → 全部分类（实测一个入口页能枚举 42 个）→ 每个分类**全部分页**（默认**不限页数、不限条数**）→ 每页**全部条目** → 可选逐条取真实播放地址。窗口可以关掉，进度可查、可取消、重启自动续。
- 入口页实测形态：根地址只回一个 ~1.5 KB 的「跳转壳」，真入口只写在**内联 JavaScript** 的字符串数组里（路径是中文，请求前必须 percent-encode）。程序会识别这种壳并逐个试候选，落地后再从导航取分类；**判定顺序与域名基准**见 [DOWNLOAD_CONTRACT §20.2](DOWNLOAD_CONTRACT.md)。
- **只跟同域名链接**：页面上的广告 / 停放域名外链一律跳过，累计进 `skipped_external` 显示出来；`www.` 与子域都算外部。
- 停止条件与 §5.7 相同（只认「本页 0 条目 / 全是重复条目 / 推不出下一页」，**不信分页导航页码**）；防死循环靠安全阈值 `CRAWL_SAFETY_MAX_PAGES`（每分类 300 页）/ `CRAWL_SAFETY_MAX_ITEMS`（每任务 30000 条）/ `CRAWL_SAFETY_MAX_CATEGORIES`（200 类），触发回 `stopped_by=safety_cap`。**两个上限口径不一样，别记混**：`max_pages` 是**每个分类**（填 1 = 每个分类只翻第一页，整站还是全部类别），`max_items` 是**整个任务的总条数**（撞了就结束任务）。完整口径表见 [DOWNLOAD_CONTRACT §20.4](DOWNLOAD_CONTRACT.md)。
- 界面：下载页 →「批量采集」→ 填地址（**不预示例地址**）、选范围（整站全部分类 / 只这一个分类）、勾「逐条获取真实播放地址」（默认勾）、页数（**每个分类**）/ 条数上限留空即不限 → 「后台采集」（提交即返回，提示可关窗口）；「采集任务」区每 2 秒刷新 `已采 x/y 个分类 · n 页 · m 条 · 已取地址 k 条`、当前分类与页、停止原因（后端给的中文标签优先）、可取消、可分页查看条目；任务行还显示**库里真实采到的量** `已采 N 条 · M 个分类 · 可下载 K 条`（v0074，跑的时候跟着刷）。**同名分类**（实测 42 类里有 2 个同名不同号）在导入弹窗里会带上 `category_key` 尾段区分，选择与导入一律按 `category_key`。
- **节流与重试在下载页逐任务设**（v0072）：「批量采集」弹窗里的折叠块「节流与重试」有六个框——页与页之间秒数、逐条取址秒数（各一对 min~max）、页面 / 播放页**尝试次数**（含第一次，填 1 = 失败即止）。预填数字与可填范围都来自 `GET /api/downloads/crawls` 信封里的 `defaults`（**前端不写死数值**）；留空 = 跟随全局（`crawl_page_delay_min|max`、`crawl_item_delay_min|max`、`crawl_retry`、`crawl_play_retry` 设置键 → `config.CRAWL_*` 常量，其中重试没设时从 `download_retry` 推出 4 / 2）；越界只夹不报错、min>max 自动对调；值随任务快照落库，**重启续跑照用**，改这些框对已提交的任务不生效（界面也这么提示）。真站实测：整站采样把页间隔从默认 1.5 – 3 秒压到 0.2 – 0.3 秒，42 类 / 42 页从 **171.6 秒**降到 **100.0 秒**。详见 [DOWNLOAD_CONTRACT §20.1.2](DOWNLOAD_CONTRACT.md)。
- **采集任务可以暂停 / 继续 / 删除**（v0075）：任务行有「暂停」「继续」「删除」。
  暂停保留进度（在跑的任务下一个检查点退出），**重启后仍是暂停**，要点「继续」才
  接着跑；继续靠断点续采从上次那一页翻起。删除连已采条目一起删，在跑 / 排队的也
  能删（先取消），且不会被收尾线程写回去「复活」。跟停机续跑的分工：
  **升级 / 停机 = 中断回队列、重启自动接着采**；**手动暂停 = 停在暂停等你点**。
  详见 [DOWNLOAD_CONTRACT §20.6.2](DOWNLOAD_CONTRACT.md)。
- **整站采完能按分类收尾**（v0075）：「采集 → 按分类导入」建的下载组带来源标记，
  界面上标「采集分类：<分类名>」，可以「取消未完成的」或「删除本组内容」；
  采集条目弹窗的分类行也有「管理这个分类的下载」，列出这个分类导入过的所有组。
  **删除文件是直接删、不进回收站**（采集导入动辄几百 GB），确认框会写明不可恢复；
  只想清任务记录不删文件可以走 `?delete_files=0`。
  详见 [DOWNLOAD_CONTRACT §19.8](DOWNLOAD_CONTRACT.md)。
- **停机会续、取消才是终态**（v0074）：点「取消」= 任务结束、条目留着；停套件 / 升级 / 重启 = **中断**，进度落库、任务回「排队中」并显示「服务停止，已保留进度，重启后自动继续」，重启后自动接着跑（被硬杀或断电同理）。续跑**接着断点那一页**翻，不是回到分类开头：断在某一类中间不会再漏掉这一类剩下的页（实测 3×3 页的站点，砍在第 1 类第 2 页，修前只拿到 14/18 条，修后 18/18）。详见 [DOWNLOAD_CONTRACT §20.6.1](DOWNLOAD_CONTRACT.md)。
- **采集不会自动下载**（整站上万条、按实测单条 ~1.1 GiB 是 TB 级磁盘）：任务完成后点「按分类导入」，每个分类成一组，组内串行（§5.7）一次只下一个，全局并发数不受影响。
- 代码纪律：产品代码里**不出现具体网址与站点专有词**（入口域名一直在变），由静态体检 `BE-NO-SITE-LITERAL` / `FE-NO-SITE-LITERAL` 把关；站点形态（分类页目录、条目目录、播放页形态）都从页面自己的链接里推断。
- **每个分类采到多少条，界面上看得见，也能直接照着分类下载**（v0074）：新增 `GET /api/downloads/crawls/{job_id}/categories`，数量由后端一条 `GROUP BY` 从库里数出来——**不再靠前端翻条目自己聚合**（那样最多只能数到前 500 条，42 个分类根本数不全）。任务行有总量；「采集条目」弹窗顶部是分类条（一个「全部」+ 每类一个圆片，名字 + 条数），点一下只看这一类，下面给出「可下载 X · 共 Y ·（失败 Z）」与**「下载这个分类」**按钮；「按分类导入」弹窗吃同一份清单，顶部一行总账，带「只看有可下载地址的分类」开关与「全选有货 / 清空 / 只下这个」。任务**还在跑**时，计划里已发现但还没采到的分类也列出来（0 条、置灰），于是能看见「42 类里采到 17 类」。导入语义没变：一个分类一个下载组、组内串行、**采集完不自动下发**。详见 [DOWNLOAD_CONTRACT §20.7.1](DOWNLOAD_CONTRACT.md)。
- 文档：[DOWNLOAD_CONTRACT §20](DOWNLOAD_CONTRACT.md)（分类清单见 §20.7.1）。

---

## 6. 格式转换

**关键词**：格式转换、convert、转码、transcode、换容器、remux、重编码、预设、VAAPI、QSV、NVDEC、硬件编码、核显、硬件加速不可用、glibc 基线、重新探测硬件、批量分批、覆盖进回收站、删除源文件。

- 入口：转换页；`POST /api/convert`（单条）、`/api/convert/bulk`、`GET /api/convert/queue`；`GET /api/convert/capabilities`。
- 16 个预设：视频互转（MP4 H.264/H.265、MKV、WEBM VP9、MOV、TS、AVI）、音频互转（MP3/AAC/FLAC/WAV/OGG/OPUS）、仅换封装（copy，秒级无损）。
- 队列：并发 1–2（默认 1）、实时进度/速度/fps/ETA、取消/重试/删除、重启回队列；单请求 ≤200 个自动分批，活动任务上限 2000。
- 覆盖/删源：默认 `convert_overwrite=trash`（同名旧产物移入套件回收站，可恢复）、`convert_delete_source=true`（成功后删源）；源后缀可多选（`convert_source_extensions`）。
- 硬件：`convert_hwaccel=auto|off`（只有这两档，**没有「强制开」**）。**用不用得上核显首先取决于你选的是哪个预设**：硬件编码是三个独立预设「MP4 · H.264 + AAC（硬件，快）」「MP4 · H.265 + AAC（硬件，快）」「MKV · H.264 + AAC（硬件，快）」，而**默认预设是 CPU 的「MP4 · H.264 + AAC」**，硬件项还排在视频下拉的**最后三个**——不主动选、不滚到底，就永远是 `libx264` 软编。
- 硬件的三层保护与诊断（v0073 起界面上看得见）：① **探测**：`hwaccel.detect()` 找设备（`/dev/dri/renderD128` / `card0`）→ 找驱动（iHD 优先、i965 兜底）→ `probe_vaapi()` 实跑一次最小 `init_hw_device`；结果**在进程内缓存**，v0073 起可以 `GET /api/convert/capabilities?refresh=1`（转换页「重新探测硬件」按钮）强制重探，补了库或改了权限**不用重启套件**；② **界面**：转换页顶部硬件状态行直接写「核显硬编：`<driver>` · `<device>`」或「核显硬编不可用：<原因原文>」（原因可能很长，完整原文在 `title` 属性里悬停可看；`convert_hwaccel=off` 时直接用后端那句「已在设置里关闭硬件加速」），不可用的硬件预设置在dropdown里标「（不可用）」；③ **运行**：选了硬件预设但探测不可用会**直接失败**（`HWACCEL_UNAVAILABLE`，不会静默退回 CPU）；真跑中途硬件编码非零退出（驱动/格式不支持等）才自动改用同容器 CPU 预设重跑，任务标 `hw_fallback=true`、提示「硬件编码失败，已回退 CPU 编码」并记审计 `convert_hw_fallback`；源编码不在驱动支持表里（iHD：h264/hevc/vp9，i965：h264/vp8/vp9，未知编码一律按不支持）时**只有编码走 GPU、解码走 CPU**（`format=nv12,hwupload`），提速有限。
- **随包 VAAPI 库必须低基线**（v0073 修的就是这个）：DSM 7 的 glibc 落在 `[2.28, 2.34)`，而 Debian bookworm 的 libva/gmmlib/iHD 要 `GLIBC_2.34` → 在 NAS 上 `dlopen` 直接失败 → VAAPI 永远不可用。v0071 是包里没库、v0072 是库太新，两版都表现为「转换不用 GPU 加速」。现在随包的是 v0065–v0069 那套（libva 2.22 / iHD 25.2.4，门槛 2.14–2.17），并且 `build_spk.py` 与体检 `SPK-VAAPI-GLIBC` 双向把门：必需件超过 glibc 2.31 就拒绝打包。详见 [SPK_PACKAGING §6.1](SPK_PACKAGING.md)。
- 文档：[CONVERT_CONTRACT.md](CONVERT_CONTRACT.md)、[ARCHITECTURE §22](ARCHITECTURE.md)。

---

## 7. 音视频合成

**关键词**：合成、merge、拼接、concat、混流、mux、有序列表、时长对齐。

- 入口：合成页；`POST /api/merge`、`GET /api/merge/queue`。
- 按选择顺序拼接视频与音频；`copy`（同参数，秒级）或 `encode`（统一 scale/fps/48k AAC）；以视频时长为准，音频不足静音补齐/超出截断；`mp4/mkv` 可选。
- 设置：`avmerge_overwrite`（默认 rename）、`avmerge_keep_source`、默认容器等。
- 文档：[AV_MERGE_CONTRACT.md](AV_MERGE_CONTRACT.md)。

---

## 8. 任务与运维

**关键词**：任务中心（已退役）、内嵌标签、深链、日志、审计、检索、导出、权限体检、批量操作。

- 导航：扫描 / 字幕 / 下载 / 转换 / 合成；设置右上角。深链 `#/scan?tab=history`、`#/subtitles?tab=jobs`、`#/settings?tab=logs`。
- 日志与审计：`GET /api/logs`、`/api/logs/search`、`/api/logs/export`；支持按任务 ID/关键字检索、保留天数、勾选删除。
- 权限体检：`GET /api/permissions`（只读检测 + DSM 操作指引，不自动提权）。
- 通知与计划扫描见 [§3](#3-自动化)。
- 文档：[CONTRACT §8–§9](CONTRACT.md)、[ARCHITECTURE](ARCHITECTURE.md)。

---

## 9. 平台、部署与数据

**关键词**：SPK、DSM 7、套件、安装、升级、TLS、SQLite、schema、备份、WAL、迁移、开发模式。

- 安装/构建/排错：[SPK_PACKAGING.md](SPK_PACKAGING.md)；版本历史：[CHANGELOG.md](CHANGELOG.md)。
- 数据：SQLite schema **v12**（`<var>/dupcleaner.sqlite3`），自动迁移不支持降级；设置/审计/日志是文件；备份整个 `var/`。
- 文档：[STORAGE_CONTRACT.md](STORAGE_CONTRACT.md)、[ARCHITECTURE.md](ARCHITECTURE.md)。
- 安全：DSM 管理员登录、HttpOnly Cookie + CSRF、Origin 校验、路径白名单、SSRF 防护、密钥只写不读。见 [CONTRACT §2](CONTRACT.md) 与 [README 安全设计摘要](../README.md#安全设计摘要)。

---

## 10. 明确不做（避免误期待）

- 不判断业务语义：只保证哈希一致/特征相似，删除永远需要人工确认。
- 不绕过 DRM（Widevine/FairPlay/PlayReady/SAMPLE-AES）；不支持直播/滚动播放列表。
- 不内置浏览器、不执行 JS：需 JS 渲染/云flare 挑战的页面只能靠粘贴源码或 cURL。
- 不做跨文件系统硬链接；不做云同步、不上传文件（字幕/翻译除外，且发往你配置的服务）。
- 视频相似不承诺识别"不同剪辑版本"、剧情语义、剪辑乱序。
- 不支持 DSM 系统通知（`sysnotify` 仅 Synology 自家套件可用）。

> 更细的边界见 [README「已知限制」](../README.md#已知限制)。

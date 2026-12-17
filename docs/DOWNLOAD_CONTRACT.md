# 下载中心契约（v0051 / v0052）

> 适用范围：`src/backend/dupcleaner/downloads.py`、`hls.py`、`pageparse.py`、`httpapi.py` 的 `/api/downloads*`、`src/web/js/download-page.js` 与设置页「下载」分组。
> 本文是下载功能的**唯一事实来源**：接口、字段、错误码、默认值、落盘与清理规则以此为准；README 只做概览。

## 1. 范围

把网络上的**点播**视频/文件保存到 NAS 的共享目录：

- 直链（mp4/mkv/zip/……任意 http(s) 文件），支持 HTTP Range 断点续传；
- HLS（`.m3u8`）：解析主播放列表 → 选清晰度 → 并发下载分片 → 本地化播放列表 → FFmpeg 无损封装为 MP4；
- 批量：一次提交多条地址，自动成组，可整组暂停/继续/取消/重试；
- **播放网页解析（v0052）**：给一个网页地址（或粘贴网页源码 / 浏览器 cURL），静态提取出里面的 m3u8 / 直链候选；
- 完成后可选联动：自动入队扫描该目录 / 自动提交字幕任务。

## 2. 支持矩阵

| 输入 | 处理方式 | 结果 |
|---|---|---|
| `http(s)` 直链 | 单流下载 + `Range` 续传 | 保留原始后缀（`.mp4/.mkv/...`） |
| `.m3u8` 媒体列表，无加密（TS） | Python 并发拉分片 → `ffmpeg -f concat -c copy` | `.mp4` |
| `.m3u8`，`#EXT-X-KEY:METHOD=AES-128` | 分片 + `key.bin` 落地 → 本地化 m3u8 → `ffmpeg -allowed_extensions ALL -c copy`（FFmpeg 原生 AES 解密） | `.mp4` |
| `.m3u8`，fMP4（`#EXT-X-MAP`） | init 段一并本地化 | `.mp4` |
| 主播放列表（多码率） | 按 `download_max_height` 选变体（0=最高） | `.mp4` |
| 主播放列表含独立音轨（`#EXT-X-MEDIA TYPE=AUDIO`） | 视频/音频两条播放列表分别本地化，`-map 0:v:0 -map 1:a:0?` 合并 | `.mp4` |
| `#EXT-X-BYTERANGE` 分片 | 同一 URI 多次按字节范围拉取 | `.mp4` |
| `SAMPLE-AES` / `CENC` / Widevine / FairPlay | **不做任何绕过** | `DRM_UNSUPPORTED` |
| 直播 / 滚动列表（无 `#EXT-X-ENDLIST`） | 拒绝 | `LIVE_UNSUPPORTED` |
| `file://`、`ftp://`、`data:` | 拒绝 | `URL_UNSUPPORTED_SCHEME` |
| 内网/回环地址 | 默认拒绝（SSRF） | `URL_PRIVATE_ADDRESS` |
| 播放网页 URL / 源码 / cURL | 静态提取（不执行 JS） | 候选列表（见 §14） |

## 3. API

全部接口**仅管理员**；写操作需要 `X-CSRF-Token`。v0058 起下载是独立功能，**不再有启用开关**，`download_enabled` 键仅为兼容保留、不再生效（旧配置里的 `false` 也不会再 403）。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/downloads` | 创建任务（202）。body：`{urls: [], group_title?, options?, titles?}` |
| POST | `/api/downloads/parse` | 解析播放网页（v0052）。body：`{url}` / `{html}` / `{curl}`，返回候选列表（不建任务） |
| POST | `/api/downloads/catalog` | 列表页批量导入（v0070）。body：`{url, max_pages?, max_items?, resolve?}`，返回条目 + 播放地址（不建任务，见 §19） |
| GET | `/api/downloads` | 列表：`?status=queued,running&group_id=&offset=&limit=&q=` |
| GET | `/api/downloads/queue` | 队列快照：`active/queued/paused/recent` + `counts` + `concurrency` |
| GET | `/api/downloads/{job_id}` | 任务详情（含 `timeline.steps` 与 `options`，Cookie 只给 `cookie_set`） |
| POST | `/api/downloads/{job_id}/{pause\|resume\|cancel\|retry}` | 单任务控制 |
| DELETE | `/api/downloads/{job_id}?delete_files=true` | 删除终态任务（可选删除产物） |
| GET | `/api/downloads/{job_id}/file` | 下载产物（`Content-Disposition: attachment`） |
| GET | `/api/downloads/groups` | 批量组列表 |
| GET | `/api/downloads/groups/{group_id}` | 组详情（含 `counts/progress/is_done`，v0070 起含 `serial`） |
| POST | `/api/downloads/groups/{group_id}/serial` | 组级串行开关（v0070）。body：`{"enabled": true\|false}`，见 §19.6 |
| POST | `/api/downloads/groups/{group_id}/{pause\|resume\|cancel\|retry}` | 组级控制（跳过不可执行项） |
| GET | `/api/downloads/groups` | 可选 `?crawl_job_id=&category_key=`（v0075，按导入来源过滤；只有「采集 → 按分类导入」建的组带来源） |
| POST | `/api/downloads/groups/{group_id}/purge` | v0075 整组清空：先取消未完成的，再删记录与已下载文件；可选 `?delete_files=0` 只删记录。见 §19.8 |

### 3.1 创建请求

```json
{
  "urls": ["https://example.com/v/index.m3u8", "https://example.com/a.mp4"],
  "group_title": "可选组名",
  "serial": false,
  "titles": {
    "https://example.com/v/index.m3u8": "解析得到的页面标题"
  },
  "options": {
    "title": "", "output_dir": "/volume2/video/downloads",
    "subdir_mode": "none|site|date|site_date|custom",
    "subdir_template": "{site}/{date}",
    "segment_concurrency": 4, "retry": 3, "timeout_sec": 30,
    "rate_limit_kbps": 0, "max_height": 0, "min_free_gb": 20,
    "verify_tolerance_sec": 5, "user_agent": "", "referer": "",
    "cookie": "", "proxy": "", "overwrite": false, "keep_temp": false
  }
}
```

- `urls` 去重、上限 `DOWNLOAD_BATCH_MAX_ITEMS=200`；
- `titles`（v0064，可选）：`{地址: 页面标题}`，只认本次 `urls` 里的地址；标题先走 `pageparse.clean_title` 清洗（去「正在播放」前缀与站名后缀）、再过文件名非法字符过滤，写入任务 `title`，供 `{title}` 模板与文件名使用。缺失/对不上/清洗后为空都回退原行为（URL 名）；
- `serial`（v0070，可选）：**组级串行**开关，写进下载组记录。`true` = 这一组同一时刻只跑一个任务（见 §19.6）；默认 `false` = 老行为。`options.group_serial` 是同义写法，两处都给时以顶层 `serial` 为准，都不给就是 `false`（老客户端行为不变）；
- 未提供的字段取**提交时**的设置快照（之后改设置不影响已排队任务）；
- `output_dir` 必须是共享文件夹内的目录；留空用 `download_output_dir`，两者都空 → `OUTPUT_DIR_INVALID`。

### 3.2 任务对象（节选）

`job_id / group_id / url / title / kind(hls|direct) / status / stage / stage_label / message / progress / variant / encryption / segments_total / segments_done / bytes_total / bytes_done / speed_bps / eta_seconds / duration_sec / output_dir / output_name / output_path / output_size / error_code / error_message / attempts / verify{duration,expected,tolerance,ok,detail} / temp_kept / created_at / started_at / finished_at`。

详情额外返回 `timeline.steps[]`（`resolve/download/merge/verify`，字段与字幕任务同构）与 `options`。

## 4. HLS 解析规则

支持标签：`EXT-X-VERSION`、`EXT-X-TARGETDURATION`、`EXT-X-MEDIA-SEQUENCE`、`EXT-X-PLAYLIST-TYPE`、`EXT-X-ENDLIST`、`EXTINF`、`EXT-X-KEY`、`EXT-X-MAP`、`EXT-X-BYTERANGE`、`EXT-X-DISCONTINUITY`、`EXT-X-STREAM-INF`、`EXT-X-MEDIA`、`EXT-X-SESSION-KEY`（仅做 DRM 校验）。其余标签忽略。

- URI 一律 `urljoin` 成绝对地址，相对路径按所在播放列表解析；
- `EXT-X-BYTERANGE` 省略 offset 时接上一段结束位置；
- `EXT-X-KEY:METHOD=NONE` 清除当前密钥；密钥轮换按分片记录；
- 本地化文件名固定：`seg_%06d<ext>`、`init_%04d<ext>`、`key_%04d.bin`，重写后的 `local.m3u8` 只引用本地文件名（含 `IV=`），交给 FFmpeg 解密与封装；
- 媒体后缀白名单：`.ts/.m4s/.mp4/.m4v/.m4a/.aac/.cmfv/.cmfa/.mp3/.ac3/.ec3`，其余按 `.ts`。

## 5. 数据模型（引入时 schema v9；当前全局 schema v12）

```sql
download_jobs(job_id PK, group_id, status, payload_json, created_epoch, updated_epoch)
download_groups(group_id PK, payload_json, created_epoch, updated_epoch)
-- 索引：created_epoch / (status, created_epoch) / (group_id, created_epoch)
```

- 只存汇总与状态；分片进度以磁盘文件是否存在为准（重启后天然续传），不写 `download_segments` 行；
- 状态机：`queued → running → (done|failed|cancelled)`，`running ⇄ paused`；
- 阶段：`resolve → download → merge → verify → done`（直链无 `merge`/`verify`）；
- 重启恢复：`running` 任务回到 `queued` 重新排队；`paused` 保持；临时目录仍在即可续传；
- 进度落库节流：`DOWNLOAD_PROGRESS_FLUSH_SEC=2s`，状态切换强制落库。

## 6. 设置键（默认值 / 校验）

| 键 | 默认 | 范围 |
|---|---|---|
| `download_enabled` | `true` | 兼容键，v0058 起不再生效（功能恒可用） |
| `download_output_dir` | `""` | 空或绝对路径（提交时校验共享目录归属） |
| `download_subdir_mode` | `none` | `none/site/date/site_date/custom` |
| `download_subdir_template` | `{site}/{date}` | ≤200 字符、相对、占位符 `{site}{date}{yyyy}{mm}{dd}{hour}{min}{title}` |
| `download_concurrency` | `2` | 1–4（任务级并发，超出排队） |
| `download_segment_concurrency` | `4` | 1–16 |
| `download_retry` | `3` | 0–10（4xx 除 408/429 不重试） |
| `download_timeout_sec` | `30` | 5–300 |
| `download_rate_limit_kbps` | `0` | 0–1048576（按运行中任务均分） |
| `download_max_height` | `0` | 0–4320 |
| `download_user_agent` | 内置 Chrome UA | ≤512 字符 |
| `download_referer` | `""` | 空或 http(s) URL（不带凭据） |
| `download_cookie` | `""` | **密钥键**，只写不读 |
| `download_proxy` | `""` | `http/https/socks5`，不带账号密码 |
| `download_allow_private` | `false` | bool（SSRF 放行开关） |
| `download_keep_temp` | `false` | bool |
| `download_min_free_gb` | `20` | 0–102400 |
| `download_verify_tolerance_sec` | `5` | 0–600（0=不校验） |
| `download_job_limit` | `500` | 10–5000（活动任务上限 + 终态 LRU） |
| `download_auto_scan` | `false` | bool（同目录 10 分钟去抖） |
| `download_auto_subtitle` | `false` | bool（需 `subtitle_enabled`） |

## 7. 错误码

`DOWNLOAD_DISABLED(403)`、`URL_INVALID(400)`、`URL_UNSUPPORTED_SCHEME(400)`、`URL_PRIVATE_ADDRESS(403)`、`URL_TOO_LONG(400)`、`HTTP_STATUS(502)`、`PLAYLIST_INVALID(400)`、`DRM_UNSUPPORTED(415)`、`LIVE_UNSUPPORTED(400)`、`SEGMENT_FAILED(502)`、`MERGE_FAILED(500)`、`OUTPUT_DIR_INVALID(400)`、`OUTPUT_EXISTS(409)`、`INSUFFICIENT_SPACE(409)`、`JOB_LIMIT_REACHED(409)`、`DOWNLOAD_BUSY(409)`、`DOWNLOAD_NOT_DONE(409)`、`FFMPEG_UNAVAILABLE(400)`、`INTERNAL_ERROR(500)`。

错误文本经过清洗：URL 查询串替换为 `?***`、Cookie 明文抹为 `***`，不写入任务详情与日志。

## 8. 落盘与清理

- 临时目录：`<输出目录>/.dc-download-<job_id>/`（**与最终文件同卷**，避免跨卷搬运）；
- 分片先写 `*.dcpart` 再 `os.replace`；合并产物同样先 `.dcpart` 后改名；
- 完成：删除临时目录（`download_keep_temp=true` 时保留并置 `temp_kept=true`）；
- 失败/取消：保留临时目录便于重试续传；`cancel` 排队中任务会立即清理；
- 终态任务超过 `download_job_limit` 按完成时间 LRU 清理 DB 行与临时目录（**绝不删除产物文件**）；
- `.dcpart` 与临时目录都在共享目录内，DSM 文件列表可见（点开头，默认隐藏）。

## 9. 前端

- 主导航新增「下载」（`扫描 / 字幕 / 下载 / 任务中心`），`#/download` 可直达；
- 页面：地址输入（每行一个）+ 目录选择（复用共享文件夹选择器，单选）+ 本次任务高级选项（清晰度上限 / 子目录 / 覆盖 / 保留临时）+ 任务列表；
- 任务行：状态徽标、阶段、`分片 x/y`、速度、ETA、错误原因、产物路径、操作按钮（暂停/继续/取消/重试/下载文件/删除）；
- 轮询 2s，离开页面停止；不使用 SSE；
- 进度条宽度用 `node.style.width`（禁止 `el(..., {style})`），全程无 `innerHTML`。

## 10. 安全

- SSRF：解析宿主名后拒绝 private/loopback/link-local/reserved/multicast/unspecified 地址；`download_allow_private` 显式放开；
- URL 内不允许 `user:pass@`（凭据走 Cookie 设置）；
- 输出目录必须通过 `check_path_safety` + `ShareService.share_root`，禁止系统/隐藏目录与卷根；
- Cookie 走 `SECRET_SETTING_KEYS`：GET 不回传、日志/审计不写入、任务详情只给 `cookie_set`；
- 合并命令不经过 shell（参数数组），FFmpeg 输出只取尾部 400 字符并清洗查询串。

## 11. 非目标

DRM 解密、直播录制、内置浏览器/JS 渲染、BT/磁力、站点专用提取器（YouTube 等）、转码（只做 `-c copy`；失败时仅尝试音频转 AAC 一次）。

## 12. 与扫描/字幕联动

- `download_auto_scan`：任务完成后对产物目录 `start_scan`，同一目录 600 秒内最多一次，用户名为 `downloader`；
- `download_auto_subtitle`：任务完成后以 `create_batch({paths:[产物]})` 提交字幕，`translate` 跟随是否配置了 LLM API Key（v0060 起不再看已废弃的 `subtitle_translate_enabled`）；未启用字幕只记日志；
- 两个联动都只做「尽力而为」：失败只写日志，不影响下载任务状态。

## 13. 测试与验收

- 单测 `tests/test_v0051_downloads.py`：播放列表全 tag 组合（master/media/AES/fMP4/BYTERANGE/直播/DRM）、URL 与命名清洗、直链与 HLS 全链路（本地假 CDN，含 Range 续传）、失败保留临时目录 + 重试、任务上限、组总览；
- 单测 `tests/test_v0052_pageparse.py`：网页解析与 cURL 解析（详见 §14.8）；
- 静态检查新增 `BE-DOWNLOAD-*`、`FE-DOWNLOAD-*`、端点与设置键覆盖；
- e2e 见 `qa/e2e_test.py` 的 DL-00…DL-07（本地假 CDN，直链/直播拒绝/SSRF/网页解析）。

## 14. 播放网页解析（v0052）

### 14.1 输入

`POST /api/downloads/parse`，三种形态（可同时给，按以下优先级）：

1. `{"html": "…"}` —— 直接解析粘贴的网页源码（不联网）；
2. `{"curl": "curl 'https://…' -H 'referer: …' -H 'cookie: …'"}` —— 从浏览器「Copy as cURL」提取地址与 Referer/Cookie/UA；
3. `{"url": "https://…"}` —— 服务器抓取页面（带设置里的 UA/Referer/Cookie/代理，遵守 SSRF 规则，最多读 4 MB）。

缺省时 `url` 与 `curl` 都为空 → `INVALID_ARGUMENT`；抓取失败 → `HTTP_STATUS` / `URL_*`。

**响应压缩（v0064）**：文本类请求（网页 / 播放列表 / RSS）统一发 `config.DOWNLOAD_TEXT_ACCEPT_ENCODING = "gzip, deflate"`，读到正文后按 `Content-Encoding` 解压（gzip / x-gzip / deflate，deflate 兼容裸流）；**没有 `Content-Encoding` 但正文以 gzip 魔数 `1f 8b` 开头时也按 gzip 解**——实测有站点对 `identity` 请求回压缩体却不带头，此前会解成乱码、表现为“解析不到地址”。解压后仍受 4 MB 上限约束；页面按 `Content-Type`/`meta charset` 解码（utf-8 → gb18030 回退）。媒体分片下载仍用 `identity` + 连接复用，不受影响。

### 14.2 提取规则

`pageparse.extract_candidates(html, page_url)` 纯函数，按顺序合并、去重（同一绝对地址只留一次）：

| 来源 | 内容 |
|---|---|
| `video-tag` | `<video>/<audio>/<source>` 的 `src`、`data-src`、`data-video`、`data-url`、`data-file`、`data-stream`、`data-source`、`data-mp4`、`data-hls`、`data-live`、`data-playurl` |
| `link-preload` | `<link rel="preload" as="video|audio|fetch">` 的 href |
| `meta` | `og:video`、`og:video:url`、`og:video:secure_url`、`twitter:player:stream` |
| `json-ld` | `application/ld+json` 里的 `contentUrl`、`embedUrl`、`videoUrl`（递归，深度 ≤8） |
| `script` | 引号内以 `.m3u8/.mpd/.mp4/.webm/.mkv/.mov/.flv/.ts/.m4s` 结尾的地址（含 `\\u002F`、`\\/`、HTML 实体解码与相对路径补全），并记录上下文键名（file/source/url/src/loadSource…） |

- 丢弃 `data:` / `blob:` / `javascript:` / `about:` / `mailto:` 与非 http(s) 协议；
- 评分排序：HLS 100 > DASH 80 > 直链 60，页面标签/JSON-LD/meta 加权，路径含 `master/index/playlist` 再 +5，同分按出现顺序；
- `embedUrl` 等嵌入式播放页标记为 `kind=embed`（不是媒体文件，仅供打开），默认不勾选；
- 结果上限 `DOWNLOAD_PARSE_CANDIDATE_LIMIT=50`。

若抓到的正文本身就是播放列表（直接把 m3u8 地址填进解析框），返回单个 `direct` 候选，并在 `playlist` 里给出摘要：master → `variants[]`（清晰度/码率/url），media → `segments`/`duration`/`encryption`。

### 14.3 候选校验

对前 `DOWNLOAD_PARSE_VALIDATE_MAX=5` 个 `hls`/`dash` 候选发一次 `Range: bytes=0-65535` 请求：

- HLS：正文以 `#EXTM3U` 开头 → `valid=true`，否则 `valid=false` + `note`；
- DASH：正文含 `<MPD` → `valid=true`；
- 网络失败 → `valid=false` + `note`（错误文本经查询串/Cookie 清洗）；
- 直链与 `embed` 不做校验（`valid` 缺省）。

### 14.4 登录态暂存

解析出的 Referer/Cookie/UA **不返回给浏览器**，而是暂存在服务端：

- 响应返回 `parse_session`（`ps-` + 20 位 hex，单次解析一个）；
- 提交任务时把该 token 放进 `options.parse_session`，服务端合并进任务选项快照（`options.referer/cookie/user_agent`），Cookie 仍按密钥处理（详情只给 `cookie_set`）；
- TTL `DOWNLOAD_PARSE_SESSION_TTL_SEC=900` 秒，最多 `DOWNLOAD_PARSE_SESSION_MAX=32` 条，超限按创建时间淘汰；不写设置、不落盘、不进日志。

### 14.5 响应

```json
{
  "ok": true, "page_url": "…", "title": "清洗后的页面标题",
  "summary": "HLS 2 · 直链 4",
  "candidates": [{"url": "…", "kind": "hls|dash|file|embed", "ext": ".m3u8",
                  "source": "video-tag|link-preload|meta|json-ld|script|direct",
                  "label": "file", "score": 105, "valid": true, "note": "播放列表"}],
  "playlist": {"kind": "master", "variants": []},
  "parse_session": "ps-…",
  "hint": "没找到媒体地址时的中文提示"
}
```

`title` 已由 `pageparse.extract_title` 清洗（v0064）：优先 `og:title` / `twitter:title`，其次 `<title>`、`<h1>`；按 `_ | ｜ -` 切片后丢掉「正在播放」「视频网站」这类站名片段、取最长一段，再去掉首部「正在播放」与尾部「在线观看/完整版/全集/下载」等后缀。清洗后为空则返回空串。前端把它随地址放进创建请求的 `titles`，任务名与文件名都用它。

未找到任何候选时返回 200 + 空数组 + `hint`（不报错，前端提示改用源码/cURL）。

### 14.6 前端

下载页顶部「解析播放网页」卡片：网页地址 + 「解析网页」；折叠「手动粘贴」放网页源码与 cURL（解析粘贴内容）；候选列表每行 = 勾选框 + 类型徽标 + 地址 + 校验徽标 + 来源说明；「全选 / 清空 / 加入下载列表」把勾选地址追加到下方地址框（自动去重），随后的提交会带上 `parse_session`。

v0064 起：结果标题显示在候选列表标题上；「加入下载列表」把标题按地址记进 `titleMap` 并提示“文件名将使用标题「…」”，提交时只带本批地址的标题（`payload.titles`），提交成功即清空。文件名模板默认 `{title}`，因此产物名就是清洗后的片名。

### 14.7 非目标

不执行 JavaScript、不内置浏览器、不解决 Cloudflare 五秒盾、不做站点专用提取器；JS 渲染页请用「粘贴源码」或「Copy as cURL」兜底。正文只回 brotli（不理会 gzip 协商）的站点仍解不出来——Python 标准库没有 brotli，用 cURL 形态解析即可。

### 14.8 测试

`tests/test_v0052_pageparse.py`（19 例）：五类来源提取、相对/协议相对/转义/实体地址、embed 标记、去重与排序、忽略协议、标题/空页、编码回退（gb18030）、cURL 三种写法；服务级：真实页面抓取 + m3u8 校验、直接 m3u8 摘要、粘贴源码、cURL 登录态随任务下发、未启用/内网/缺参错误。

`tests/test_v0064_download_titles.py`（14 例，v0064）：标题清洗/优先级、gzip（带头/无头）/deflate/无压缩、压缩页面走完整解析链路、`titles` 命名与模板 token、未知/非法标题回退。
## 15. 下载增强（v0053）

### 15.1 下载前去重（`download_skip_existing`，默认开）

- 解析出最终文件名后（直链用 URL 后缀、HLS 用 `.mp4`），若目标路径已存在：
  - 直链且已知总大小：**体积一致**才跳过，体积不同视为不同文件，按重名规则输出 `名称 (2).ext`；
  - HLS 或大小未知：直接跳过；
- 命中后任务直接置 `done` 且 `skipped=true`、`message` 说明「已存在同名文件，跳过下载」，不写临时目录、不消耗流量（探测请求除外）；
- `overwrite=true` 或关闭该设置时不跳过；任务选项是提交时快照。

### 15.2 任务级自动重试（`download_auto_retry` / `download_auto_retry_max`，v0067 指数退避）

- 只对**可能是临时故障**的错误重试：
  - `HTTP_STATUS` 且无 `status`（断网/超时）、5xx、408、425、429 → 重试；
  - 4xx 里除 408/425/429（400/401/403/404/405/410 …）→ **不重试**，直接失败；
  - `SEGMENT_FAILED`、`INTERNAL_ERROR` → 重试；
  - `LIVE_/DRM_/PLAYLIST_INVALID/URL_*/OUTPUT_*/INSUFFICIENT_SPACE/FFMPEG_UNAVAILABLE/MERGE_FAILED` → 不重试。
- 退避（v0067，一次比一次长）：
  `delay(n) = min(cap, base × factor^(n-1))`，再叠加 **0–20% 正向抖动**（只增不减，避免一批任务同时重试）。
  - 默认 `base=60s`、`factor=3`、`cap=1800s`、`max=5` → **1 分钟 → 3 分钟 → 9 分钟 → 27 分钟 → 30 分钟（封顶）**，共 6 次执行机会；
  - 429/503 带 `Retry-After` 时取 `max(指数退避, Retry-After)`，仍受 `cap` 与次数限制；
  - 退避三项（`download_auto_retry_base_sec` / `_factor` / `_cap_sec`）在**每次重试时实时读设置**，改完对等待中的任务立即生效；开关与次数是提交时快照（任务选项）。
- 任务回队列并带 `retry_at`（重启后仍保留），调度器跳过未到期任务；`attempts` 超过 `auto_retry_max`（0–10，默认 5）后标 `failed`。
- 快照新增 `retry_in_sec` / `retry_max` / `auto_retry`；任务行显示「等待重试（第 N/M 次，约 X 后）」，失败行显示「已自动重试 N 次」。
- 手动「重试」会**复位 `attempts=0`**（重新给满自动重试额度）。
- 队列顺序仍按「优先级 → 创建时间」，重试任务不抢占。

### 15.3 分时限速（`download_offpeak_*`）

- `download_offpeak_enabled` 打开后，`[start, end)` 窗口内使用 `download_offpeak_rate_limit_kbps`，窗口外使用 `download_rate_limit_kbps`；
- 窗口支持跨零点（如 `23:00–07:00`）；非法/空窗口视为不生效；
- 生效判定在**任务开始时**（长任务不会中途切换档位）。

### 15.4 文件名模板（`download_name_template`，默认 `{title}`）

- 占位符：`{title} {site} {date} {yyyy} {mm} {dd} {height} {season} {episode} {ext}`；
- `{title}` 来源优先级（v0064）：创建请求 `titles[url]`（解析得到的页面标题）> `options.title` > `Content-Disposition` 文件名 > URL 文件名；都没有则 `download-<时间戳>`；
- `{height}` 来自所选清晰度（主列表变体高度）；`{season}/{episode}` 从标题识别 `S01E02` 或 `第2季 第3集`，识别不到为空；
- 不允许路径分隔符（目录用 `download_subdir_template`）；渲染结果做文件名清洗并保证带上扩展名；同名文件按 `名称 (2)` 递增。
- **长度按字节算（v0076）**：ext4 / btrfs 单个路径组件上限 255 **字节**，一个汉字在 UTF-8 里占 3 字节。产物名主体按
  `255 − 中间态后缀(7，即 .dcpart) − 判重后缀(6，即「 (199)」) − 扩展名` 裁剪，扩展名永远完整保留，裁剪落在完整字符边界上（不会把汉字砍成半个字节）。`.mp4` 时主体上限 238 字节 ≈ 79 个汉字。
- 旧版本按 120 个**字符**截断，纯中文标题到 82 个字就会在合并那一步报 `File name too long`（分片名与标题无关，所以下载阶段全程正常、只在合并暴露）；v0076 起改为按字节裁，不再出现该故障。
- 子目录模板的每个片段同样按 255 字节裁（`_safe_part`）。

### 15.5 优先级 / 批量 / 导出

- `POST /api/downloads/{job_id}/priority`：`{priority: 0–100}` 或 `{top: true}`（当前最大值 +1）；
- `POST /api/downloads/bulk`：`{action: pause|resume|cancel|retry, scope: all|queued|running|paused|failed}`，单次最多 `DOWNLOAD_BULK_MAX=500`，返回 `matched/affected`；
- `GET /api/downloads/export?status=&group_id=`：CSV（UTF-8 BOM，Excel 直接打开），列见 `DownloadService.EXPORT_HEADERS`。

### 15.6 空间看板

`GET /api/downloads/queue` 新增 `storage`：输出目录所在卷的 `path/free_bytes/used_bytes/total_bytes/used_pct/min_free_gb`；前端在任务列表标题旁显示「剩余 X（已用 Y%）」，低于 `download_min_free_gb` 标红提示。

### 15.7 通知联动

- 新增事件 `download_done` / `download_failed`（`config.NOTIFY_EVENTS` + 标签），复用 `NotificationService`（DSM/Webhook/Telegram 与 `notify_events` 订阅）；
- 详情只带 `job_id/name/size/url`（URL 查询串清洗）；发送失败只记 debug 日志，不影响任务状态。

### 15.8 解析增强

- 同一 `url` 解析结果缓存 `DOWNLOAD_PARSE_CACHE_TTL_SEC=600` 秒（最多 32 条），命中返回 `cached=true` 并重新发放 `parse_session`；`html`/`curl` 不缓存；
- 跟随一层 `<iframe>/<frame>`（最多 `DOWNLOAD_PARSE_IFRAME_MAX=3` 个）：iframe 内是 m3u8 时直接作为候选，否则继续静态提取并标记 `source=iframe`；
- 前端新增书签脚本：`javascript:` 打开 `<NAS>/#/download?parse=<当前页>`，下载页读取 `state.hashQuery.parse` 自动填入并解析。

### 15.9 测试

`tests/test_v0053_download_extras.py`（19 例）：去重跳过（同体积/不同体积/关闭）、文件名模板与季集识别、分时限速判定（含跨零点）、自动重试成功/放弃/不可重试、优先级排序、批量暂停恢复、CSV 导出、空间看板、解析缓存与 iframe、完成/失败通知。
## 16. DASH 清单（v0054）

- `dash.py` 纯解析：MPD → 「初始化段 + 分片」计划；下载仍走 `_fetch_all`，然后逐轨 `init + 分片` 字节拼接成 `*_track.mp4`，最后 FFmpeg `-c copy` 封装（失败回退音频 AAC）。
- 支持：单 Period、`SegmentTemplate`（`$Number$`/`$Number%05d$`/`$Time$`/`$RepresentationID$`/`$Bandwidth$`）、`SegmentTimeline`（`S@t/d/r`）、`SegmentList`（`Initialization` + `SegmentURL`）、`SegmentBase`（整文件）、四级 `BaseURL` 拼接、视频/音频各取一档（视频按高度→码率，受 `download_max_height` 约束）。
- 拒绝：含 `ContentProtection` → `DRM_UNSUPPORTED`；非 MPD → `PLAYLIST_INVALID`。
- 识别：`.mpd` 后缀、`Content-Type: */dash+xml`、或正文 `<?xml` 且前 8KB 含 `<MPD`；解析器也接受直接把 `.mpd` 地址填进「解析播放网页」。
- 非目标：多 Period 拼接、字幕轨、DRM/加密 DASH。

## 17. 订阅下载（v0054）

### 17.1 模型与持久化

`<var>/download_subscriptions.json`（不建表，schema 仍 v9）：

```json
{"subs": {"ds-xxxxxxxx": {
  "sub_id": "ds-…", "url": "…", "kind": "rss|page", "mode": "best|all",
  "interval_sec": 3600, "enabled": true, "user": "admin",
  "options": {"output_dir": "…", "subdir_mode": "site_date"},
  "seen": ["…"], "last_check": 0, "last_result": {}, "created_epoch": 0}}}
```

- 单次检查最多入队 `MAX_ENQUEUE=5`，每项最多记 `MAX_SEEN=200` 条已处理地址（超出丢最旧），订阅上限 `MAX_ITEMS=50`；
- 间隔 300–86400 秒；总开关 `download_subscribe_enabled`（默认关）只影响自动轮询，手动「立即检查」不受限。

### 17.2 条目来源

- `rss`：标准库解析 RSS 2.0（`item/link`、`enclosure@url`、http(s) `guid`）与 Atom（`entry/link@href`、`id`），去重保序，最多 50 条；
- `page`：复用 `DownloadService.parse_target`（静态解析 + cURL 无关），只取 `hls/dash/file` 候选；`mode=best` 只取最高分一条，`all` 取全部；解析得到的 `parse_session` 会随入队地址一起提交（Referer/Cookie 生效）。

### 17.3 轮询

- 服务内线程每 30 秒 tick 一次；只有 `enabled` 且距上次检查 ≥ `interval_sec` 的订阅才检查；
- 抓取/解析失败不影响其他订阅，错误写入 `last_result.error`；
- 套件重启后从状态文件恢复；`Services.shutdown()` 会先停订阅线程再停下载服务。

### 17.4 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/downloads/subscriptions` | 列表 + 总开关状态 + 上限 |
| POST | `/api/downloads/subscriptions` | 新增（201）：`{url, kind?, interval_sec?, mode?, options?}` |
| POST | `/api/downloads/subscriptions/{sub_id}/check` | 立即检查（同步执行，返回 checked/new/enqueued/job_ids） |
| PATCH | `/api/downloads/subscriptions/{sub_id}` | `{enabled?, interval_sec?, mode?}` |
| DELETE | `/api/downloads/subscriptions/{sub_id}` | 删除 |

Cookie 等敏感选项在返回时只给 `cookie_set`。

### 17.5 测试

`tests/test_v0054_dash_subs.py`（16 例）：DASH 模板/时间轴/列表/DRM/非法清单与真实下载链路；RSS/Atom 解析；订阅新增/更新/删除、RSS 只入队一次、网页 best 模式、总开关与间隔门控、Cookie 掩码。

## 18. 清空已完成（v0068）

- 入口：下载页「下载任务」工具栏的「清空已完成」（`#downloadClearDoneBtn`，scope `done`）与「清空失败/取消」（`#downloadClearFailedBtn`，scope `failed_cancelled`）；对应状态数量为 0 时按钮禁用，点击后二次确认。
- API：`POST /api/downloads/bulk`，请求体 `{"action": "clear_finished", "scope": "done"}`。`scope` 取值：

| scope | 清除范围 | 界面入口 |
|---|---|---|
| `done` | 已完成 | 清空已完成 |
| `failed` | 失败 | — |
| `cancelled` | 已取消 | — |
| `failed_cancelled` | 失败 + 已取消 | 清空失败/取消 |
| `finished` / 省略 | 全部已结束（已完成 + 失败 + 已取消） | — |

- 行为：只删除任务记录（内存任务表 + `download_jobs` 行）与残留临时文件；**不删除已下载的产物文件**。逐条复用单任务删除语义，下载组的 `job_ids` 同步裁剪。活动任务（排队/运行/暂停）不受影响；单次最多 `DOWNLOAD_BULK_MAX`（500）条。
- 响应：`{"ok": true, "action": "clear_finished", "scope": "...", "matched": n, "affected": n, "counts": {...}}`；未知 scope → 400 `INVALID_ARGUMENT`。
- 前端：成功后刷新队列；对应状态为 0 时按钮禁用并提示。失败/已取消任务在被清空前仍可用「重试失败」或逐条「删除」处理。
- 测试：`src/backend/tests/test_v0068_download_clear.py`（8 例）；e2e `DL-CLEAR-01..04`。

## 19. 列表页批量导入与组级串行（v0070）

给一个**列表页**地址（分类页 / 搜索结果页 / 订阅列表页），一次把整页条目捞成可勾选的候选，并顺手把每条的播放地址解析出来；导入后可要求**这一组串行下载**（同一时刻只跑一条，不打爆小站与家庭带宽）。

解析逻辑全在 `src/backend/dupcleaner/catalog.py`：纯函数、只用标准库、**任何输入都不抛异常**（坏 HTML、缺字段、编码怪都只回空结果），抓取与节流在 `downloads.DownloadService.parse_catalog` 里。

### 19.1 输入

`POST /api/downloads/catalog`（仅管理员，写操作要 `X-CSRF-Token`，**只解析不建任务**）：

| 字段 | 默认 | 约束 |
|---|---|---|
| `url` | — | 必填，列表页地址（`http(s)`，遵守 SSRF 规则：默认禁止内网，`download_allow_private` 打开才允许） |
| `max_pages` | `1` | 1 – 50（超范围 → 400 `INVALID_ARGUMENT`） |
| `max_items` | `20` | 1 – `DOWNLOAD_BATCH_MAX_ITEMS`（200） |
| `resolve` | `true` | 是否逐条打开播放页解析媒体地址；`false` 只回条目（快） |

抓取用**设置快照**里的 `download_user_agent / referer / cookie / proxy / timeout_sec`，正文上限 `DOWNLOAD_PAGE_MAX_BYTES`（4 MB），并按 §14.1 的 `gzip, deflate` 协商解压；页间随机等待 1.5 – 3 秒、逐条播放页之间 1 – 2 秒，别把站点打疼。

### 19.2 条目提取

`catalog.extract_items(page_html, page_url)`：

1. 优先取 class 里带 `video-unit` 的 `<a>`（实测的苹果CMS 模板）；没有就退到所有指向 `<详情目录>/<编号>.html` 的 `<a>`；
2. `item_id` 取地址里的数字段，重复 `item_id` **只留第一次出现**（翻页重叠、页面重复推荐都靠它兜住）；
3. 标题按 `div.video-unit__caption` → `img[alt]` → `a[title]` → 锚点文本 的顺序取，再走 `pageparse.clean_title`（十进制数字字符实体、`&nbsp;` 之类都在这里还原）；
4. 封面取 `img[data-src]`，没有再取 `src`，一律 `urljoin` 成绝对地址；
5. 顺带给出 `detail_url`（详情页）与 `play_url`（`/<播放目录>/<编号>-1-1.html`，实测的播放页形态），前端要单条重试就用它。

**顺序就是页面上的顺序**，不做二次排序；没有可用条目就回空数组。

### 19.3 翻页与停止条件

`catalog.next_page_url(url)` 只按**文件名**推下一页：`.../<编号>-2.html` → `.../<编号}-3.html`，没有页号就补 `-2`（`.../71.html` → `.../71-2.html`），查询串保留、锚点丢掉；不是 `http(s)`、路径不以 `.html` 结尾就回空。

不看页面上的「下一页」链接——实测分页导航只标到第 5 页，而分类实际有 11 页以上，信它反而少拿。

抓取失败重试：每页最多 3 次（退避 1.5 s、3 s），播放页每条目最多 2 次。停止条件按优先级写入 `stopped_by`：

| `stopped_by` | 含义 | `has_more` |
|---|---|---|
| `empty_page` | 翻到的下一页 0 条目（实测不存在的页也回 HTTP 200 而不是 404，只能按条目判到底） | `false` |
| `duplicate_page` | 下一页一条新 `item_id` 都没有（站点把末页地址指向自己） | `false` |
| `no_next_page` | 地址推不出下一页（如 `list.php?m=videolist&t=71`） | `false` |
| `max_items` | 到达 `max_items` 上限，本页多余条目被截断 | `true` |
| `max_pages` | 到达 `max_pages` 上限 | `true` |
| `fetch_failed` | 第 2 页起抓不下来（重试都用完）；**已拿到的条目照样返回** | `false` |

第 1 页就抓失败则直接报错（500 类 → `HTTP_STATUS`，超时 → `TIMEOUT`，SSRF/协议 → `URL_*`），不做静默空结果。

### 19.4 逐条解析播放地址

`resolve` 为真时逐条打开 `play_url`，正文交给 `catalog.resolve_media`（内部复用 `pageparse.extract_candidates`，含 `var player_aaaa={...,"url":"https:\/\/...\/index.m3u8"}` 这种转义 JSON）：

- `media_url` = 得分最高的候选地址（`hls` 优先于 `dash`/直链），`kind` 取 `hls|dash|file`（`pageparse` 把直链叫 `file`）；
- 单条失败**不整体失败**：该条目 `media_url` 留空、`kind` 留空、`error` 给中文原因，并计入 `unresolved`；
- 条目自身标题为空时才用播放页标题补上。

### 19.5 响应

```json
{
  "ok": true,
  "page_url": "http://…/<分类目录>/<编号>.html",   "category": "示例分类",
  "pages_scanned": 1, "has_more": true, "stopped_by": "max_pages",
  "resolved": 3, "unresolved": 1,
  "items": [{
    "item_id": "1001", "title": "示例条目标题",
    "detail_url": "http://…/<详情目录>/1001.html",
    "play_url": "http://…/<播放目录>/1001-1-1.html",
    "cover_url": "http://…/<封面目录>/1001.png",
    "media_url": "http://…/<媒体目录>/1001/index.m3u8",
    "kind": "hls", "error": ""
  }]
}
```

`category` 由 `catalog.extract_category` 取：`<h1>` → `<title>` → 面包屑最后一级，按 `_ | ｜ -` 切掉站名片段后走 `pageparse.clean_title`；取不到就是空串。`has_more` 是给前端的「还有下一页，继续导入」提示。

前端把勾选的条目拼成 §3.1 的创建请求（`urls` = 各条 `media_url`，`titles` = 各条 `title`，必要时 `serial: true`），一次成组入库。

### 19.6 组级串行

下载组记录多一个布尔字段 **`serial`**（缺省 `false`），`GET /api/downloads/groups` 与 `GET /api/downloads/groups/{group_id}` 里原样回显。

开关接口：`POST /api/downloads/groups/{group_id}/serial`，body `{"enabled": true|false}`，返回最新组详情；组不存在 → 404 `NOT_FOUND`。也可以在创建时用顶层 `serial` 或 `options.group_serial` 直接带上。

调度语义（`_next_queue_index_locked`）：

- 先看**本轮已经开跑**的任务属于哪些组；候选任务若属于「正在跑且 `serial` 为真」的组就跳过，**继续往后扫整条队列**——别的组照常填满并发；
- 因此**全局并发数 `download_concurrency` 完全不变**，串行只约束这一组：同组同一时刻最多一条，取谁仍按「优先级 → 创建时间」；
- 开关即时生效：调度循环 0.3 秒一轮，改完不用重启也不用手动踢一下；组记录的 `serial` 有内存缓存（`_group_flags`），进程重启后第一次扫到该组会回读组记录，队列里的老组照样串行；
- 组的暂停 / 继续 / 取消 / 重试语义不变，串行不影响重试退避与优先级。

### 19.7 非目标

不执行 JavaScript：JS 渲染的列表页要嘛用「粘贴源码」式接口（`/api/downloads/parse` 收 `html`），要嘛让用户手动翻页分段导入；不做站点专用解析器、不认 Cookie 墙后的登录态之外的反爬（只带设置里的 UA/Referer/Cookie/代理）；不自动续翻到全部页（`max_pages` 上限 50，剩下的靠 `has_more` 让用户点「继续」）。

### 19.8 导入来源标记与整组清空（v0075）

「采集 → 按分类导入」建出来的下载组带一个来源标记，界面靠它显示
「采集分类：<分类名>」并给出整组清理入口：

```jsonc
// 组记录（payload_json）里新增的键；手工提交的下载没有这个键
"source": {"crawl_job_id": "crawl-…", "category_key": "…/71.html",
           "category_name": "分类名"}
```

- 只写进 `payload_json`，**不动库结构**（schema 仍是 v12）；老组没有这个键，
  界面按「无来源」处理，不报错。
- `GET /api/downloads/groups` 支持 `?crawl_job_id=` / `?category_key=` 过滤
  （内存里按 `source` 筛，组量小、不值得加列）。
- `POST /api/downloads/groups/{group_id}/purge`：先取消组内未结束的任务
  （`cancel()` 对在跑的任务只是打标记，**要等它变成终态再删**，否则
  `delete()` 会挡 `DOWNLOAD_BUSY`；等不到就记进 `skipped`，不硬删），
  再逐个 `delete(job_id, delete_files=…)`，回
  `{"cancelled","deleted","files_removed","freed_bytes","skipped"}`。
- **文件口径（用户拍板）：直接删、不进套件回收站**——采集导入动辄几百 GB，
  进回收站等于空间没释放。所以界面确认框必须写明「删了就找不回来」；
  `?delete_files=0` 可以只删任务记录、保留已下载文件。

### 19.9 测试

`src/backend/tests/test_v0070_catalog_import.py`（18 例，全程离线：`http.server` 假站点 + 假 FFmpeg）：条目提取（数字字符实体标题、`data-src` 封面、锚点属性顺序不固定、保持页面顺序、重复 `item_id` 去重、垃圾输入不抛）、`next_page_url`（`71→71-2→71-3`、查询串保留、判不出回空）、`extract_category`、`resolve_media`（转义 JSON 的 m3u8、无媒体页）；服务级 `parse_catalog`：三页假站在第 3 页 0 条目 → `pages_scanned=3` / `stopped_by=empty_page` / `has_more=false`、`max_items` 截断、`max_pages` 停止、重复页停止、推不出下一页停止、第 1 页 500 报错并重试 3 次、第 2 页 500 保留已有条目、参数越界 400、逐条解析（一条无媒体 → `media_url=""` + 中文 `error`，整体仍 `ok`）；串行：串行组两条任务在全局并发 2 下**观测到的同时运行峰值 = 1**、非串行组峰值 = 2、`set_group_serial` 开关往返与组不存在 404、重启后冷缓存照样串行。

> 环境说明：这批下载用例原先在 Linux 上大面积红（`OUTPUT_DIR_INVALID 禁止访问系统目录: /tmp/dc-dl-*`、字幕/扫描/共享套件的 `/tmp/dc-test-*`）——临时目录正好落在 `config.POSIX_BLOCKED_PREFIXES` 黑名单里，开发机是 Windows 时命中不到，所以从来没人发现。现在 `tests/helpers.py` 的 `relax_posix_blocked_prefixes()` 只在用例存活期间放宽「临时目录所在的那一个顶层前缀」，`cleanup()` 立刻还原：产品侧黑名单规则与共享文件夹归属检查照旧生效（用例日志里仍能看到 `下载目录必须位于共享文件夹内` 正常报错），Linux 上 952 例全绿。

## 20. 整站后台采集（v0071）

§19 的列表页导入是**同步**的：浏览器要等后端把所有页跑完才返回，而且一次最多 50 页 / 200 条。本节把它升级成**后台采集任务**——用户给一个地址（可以是站点根地址），程序在后台把「这一站的所有分类 → 每个分类的全部分页 → 每页的全部条目」采回来并顺手逐条取真实播放地址，窗口可以关掉，进度可查、可取消、重启自动续。采集**不会自动开始下载**，采完在界面上按分类点「导入为下载组」（组内串行沿用 §19.6）。

编排与落库在 `src/backend/dupcleaner/crawls.py`（`CatalogCrawlService`，照 §13 那套任务结构：入队 → 派发线程 → 工作线程 → `snapshot()`），解析仍全是 `catalog.py` 里的**纯函数**（不联网、任何输入不抛异常）。

### 20.1 输入

`POST /api/downloads/crawls`（仅管理员，写操作要 `X-CSRF-Token`，**只建采集任务、不建下载任务**）：

| 字段 | 默认 | 约束 |
|---|---|---|
| `url` | — | 必填。可以是站点根地址、分类页、详情/播放页——由 `classify_page` 判形态（见 §20.2）；SSRF 规则同 §19.1 |
| `scope` | `site` | `site` = 整站全部分类；`category` = 只采这一个分类 |
| `categories` | `null` | 只采指定分类（`page_key` 列表，来自分类枚举结果）；`null` = 全都要 |
| `resolve` | `true` | 逐条打开播放页取真实媒体地址（慢，全站约两万次请求）；`false` 只到条目层 |
| `max_pages` | `null` | `null` = **不限**。口径是**每个分类**（界面文案「页数上限（每个分类）」与此一致）：撞上限只收住当前这一类，整站继续跑剩下的分类；只受 §20.4 的每分类安全阈值约束 |
| `max_items` | `null` | `null` = **不限**。口径是**整个任务的总条数**（不是每分类）：撞上限就结束整个任务 |
| `page_delay_min` / `page_delay_max` | `null` | 页与页（含分类之间那一跳、入口壳跳转）之间的随机等待秒数，见 §20.1.2 |
| `item_delay_min` / `item_delay_max` | `null` | 逐条取址的随机间隔秒数，**只在 `resolve=true` 时生效**，见 §20.1.2 |
| `retry` / `play_retry` | `null` | 单个页面 / 单个播放页**最多尝试抓取的次数（含第一次，填 1 就是失败即止）**，见 §20.1.2 |

抓取参数取**设置快照**里的 `download_user_agent / referer / cookie / proxy / timeout_sec`；页与页之间默认随机等 1.5 – 3 秒（`CRAWL_PAGE_DELAY_MIN_SEC` / `CRAWL_PAGE_DELAY_MAX_SEC`），失败按指数退避重试（第 n 次失败后睡 `CRAWL_RETRY_BASE_SEC × n` 秒）。上面六项都能被载荷逐任务改写，见 §20.1.2。

**逐条 0.4 – 1 秒的节流只在 `resolve=true` 时生效**——那是「每条都要发请求取地址」才需要的礼貌间距；`resolve=false` 一页只发一个请求，逐条空等纯属浪费（真站实测：整站 42 类 840 条列表模式，改前 12.4 分钟、其中约 9 分钟在没发任何请求的情况下空等，改后约 3.5 分钟）。

### 20.1.2 节流与重试（v0072：下载页上逐任务设，不进全局设置）

- **六个字段都可省**。省了、空串、非数字、负数（延迟档）一律当**没填**，该任务沿用全局取值链路：`crawl_*` 设置键 → `config.CRAWL_*` 常量；`crawl_retry` / `crawl_play_retry` 没设时再从下载的 `download_retry` 推（页 = `download_retry + 1`、播放页 = `min(2, download_retry)`，出厂回 **4 / 2**）。想改全局就写这几个设置键，**没有新增设置页字段**（下载页这六个框是本版本唯一的入口）。
- **越界只夹不报 400**：延迟夹 `CRAWL_DELAY_MIN_SEC_FLOOR`(0) – `CRAWL_DELAY_MAX_SEC_CEIL`(60) 秒；次数夹 `CRAWL_ATTEMPTS_MIN`(1) – `CRAWL_ATTEMPTS_MAX`(5)。上限填 999 → 60.0；`retry=0` → 1、`99` → 5。界面填错不该让任务起不来——这跟 `max_pages` / `max_items` 的老口径（越界报 `INVALID_ARGUMENT`）**不同**，别照着抄。
- **min > max 自动对调**：规范化在 `create()` 里做完，存进 payload 的就是对调后的值（界面提交时也先对调一次，两处口径一致）。
- **`retry` / `play_retry` 是「含第一次的总尝试次数」**，不是「失败后额外重试的次数」——填 1 就是第一次失败即止。界面文案一律写「尝试次数」，别写「重试次数」。
- **随任务走**：整理后的六个值进 payload 的 `pacing` 字典，靠 `to_record()` / `from_record()` 往返落库，**重启续跑仍用任务自己那组**；提交后再改全局设置或再改界面上的框都不影响已提交任务（界面提示里也这么写）。老记录没有这个键 → 六个值全 `None` → 行为与 v0071 一字不差。
- 生效的四类睡眠点：入口壳跳转候选之间、**分类之间那一跳**、翻页、逐条取址（`resolve=false` 时逐条这档不参与，值照存）。失败退避睡（`CRAWL_RETRY_BASE_SEC × n`）不吃这套参数。
- 界面入口：下载页「批量采集」弹窗里的折叠块「节流与重试」。预填数字**只认后端 `defaults`**（§20.1.1），前端不写死 1.5/3/0.4/1/4/2；可填范围也由后端那四个 `*_limit` 决定，框的 `min`/`max` 与提示文案同源。
- 真站验收（同一站点、`scope=site, max_pages=1, resolve=false`）：默认 1.5 – 3 秒页间隔跑完 42 类 / 42 页 / 840 条要 **171.6 秒**；把页间隔压到 0.2 – 0.3 秒实测 **100.0 秒**，平均每类 4.09 → 2.38 秒（`detail` 回显 `page_delay_min=0.2 / page_delay_max=0.3`，没填的四项回的是当下生效全局值 0.4 / 1.0 / 4 / 2）。想快点就压，站点开始回错误页或限流就调回去。

### 20.1.1 接口清单（前端照此接，字段名不得漂）

全部仅管理员，写操作要 `X-CSRF-Token`；路由注册在通配的 `/api/downloads/{action}` **之前**（同 §19 的 `/api/downloads/catalog` 手法）。

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| `POST` | `/api/downloads/crawls` | §20.1 的 payload；**留空的上限与节流字段不进 body**（缺省即不限 / 即跟随全局） | `{"job": 任务快照}`（界面读 `res.job` 直接把新任务插进列表；快照里那六个节流键回的是**用户填的原样**，`null` = 跟随全局） |
| `GET` | `/api/downloads/crawls` | `?status=active\|all`（可选） | `{"jobs": [任务快照], "defaults": {…}}`，`jobs` 按创建时间倒序；`defaults` 见下面一段（**界面预填就靠它，别在前端写死数字**）；v0074 起每条快照多一个 `stats` 键（§20.7.1） |
| `GET` | `/api/downloads/crawls/{job_id}` | — | `{"job": {"job_id","status","payload","progress","created_epoch","updated_epoch"}}`（界面只用列表端点，这条留着排障）。同一个 `job` 里还摊平了与载荷同名的六个节流键，回的是**这个任务真正会用的值**（覆盖优先，永远是数字、不会是 `null`）——列表端点看「用户填了什么」，详情端点看「实际会怎么跑」 |
| `GET` | `/api/downloads/crawls/{job_id}/items` | `?page=1&page_size=20`（`page_size` 上限 100）、可选 `&category_key=` （只看一个分类，`total` 是过滤后的数） | `{"items": [条目], "total": N, "page": N, "page_size": N}` ——**界面靠 `total` 翻页；分类与数量走 `/categories`，不再从已加载条目聚合（v0074）** |
| `GET` | `/api/downloads/crawls/{job_id}/categories` | — | `{"job_id", "categories": [分类行], "totals": {…}}` （§20.7.1；**必须注册在通配 `{job_id}` 之前**，否则被当成任务 ID） |
| `POST` | `/api/downloads/crawls/{job_id}/cancel` | — | `{"job": 任务快照}`（`status` 转 `cancelling` / `cancelled`），已采条目保留 |
| `POST` | `/api/downloads/crawls/{job_id}/pause` | — | `{"job": 任务快照}`；在跑的先回 `progress.status=pausing`，落地后 `status=paused`（§20.6.2） |
| `POST` | `/api/downloads/crawls/{job_id}/resume` | — | `{"job": 任务快照}`（`status` 回 `queued` 重新排队）；只有 `paused` 能调，否则 `CRAWL_NOT_PAUSED` |
| `DELETE` | `/api/downloads/crawls/{job_id}` | — | `{"ok":true,"deleted","cancelled"}`；**连已采条目一起删**，在跑/暂停的先取消（§20.6.2） |
| `POST` | `/api/downloads/crawls/{job_id}/import` | `{"category_keys": ["…"] \| null, "group_prefix": "", "serial": true}` | `{"groups": [{"group_id","group_title","url_count"}], "skipped": [{"category_name","reason"}]}`（界面按这两键统计「导入 N 组 / 共 X 条 / 跳过 M 类」） |

`defaults` 的确切形状（v0072 起；**搭在 `jobs` 同一个信封里回，没新开路由**——`/api/downloads/crawls/{job_id}` 是通配路由，加端点会被它吃掉）：

```jsonc
{"jobs": [ … ],
 "defaults": {"page_delay_min": 1.5, "page_delay_max": 3.0,     // 秒，float
              "item_delay_min": 0.4, "item_delay_max": 1.0,     // 秒，float
              "retry": 4, "play_retry": 2,                      // 次，int（含第一次）
              "delay_min_limit": 0, "delay_max_limit": 60,      // 可填范围，int
              "retry_min": 1, "retry_max": 5}}                  // 同上，int
```

前六个是**当下生效值**（链路同上：`crawl_*` 键 → config 常量，改了设置它就跟着变），后四个是硬边界。老前端只看 `jobs`，多这个键不受影响；前端拿不到 `defaults` 时把六个框留空（placeholder「用后端默认」）而不是自己编数字。

条目行字段：`{"seq","category_key","category_name","page_no","item_id","title","detail_url","play_url","media_url","media_kind","error","discovered_epoch"}`。界面按 `media_url` 是否有值决定该行能不能导入下载，`error` 只做 `title` 提示。任务快照里的 `progress` 键见 §20.6，**缺字段前端按 null 兜底**，所以后端新增原因码时不会把界面打挂（未识别的 `stopped_by` 显示成「已停止采集」）。

**没有删除采集任务的端点**（界面也就没有删除按钮）；`done` / `failed` / `cancelled` 任务连同已采条目留在库里当历史。

### 20.2 入口页与域名基准（实测）

用户手上的地址往往只是站入口，实测形态如下（这就是为什么必须先判形态再解析）：

- 根地址回的是一个 ~1.5 KB 的**入口壳**：整页没有任何分类链接，真入口只写在**内联 JavaScript** 的字符串数组里，随机挑一条 `window.location.href` 跳转；页面上另有同名按钮。
- 入口路径是**中文**，请求前必须 percent-encode（不编码 urllib 直接 `UnicodeEncodeError`）——`crawls.py` 里统一走一个 encode 帮助函数。
- 三个入口都在**同一 host** 落地（不发生跨域跳转），落地页才是带导航的正常页面。
- 同一个页面布满**广告外链**，域名各不相同（停放域名）。**凡与当前页不同 host 的链接一律跳过**，累计进 `skipped_external` 供界面显示；host 比对忽略大小写与默认端口，`www.` 前缀与子域都算外部。

`catalog.classify_page(page_html, page_url)` 的判定顺序：有条目 → `list`；无条目但有分类链接 → `list`（空列表页）；无条目但有入口跳转候选 → `entrance`（逐个试候选，直到出现条目或导航）；能解析出播放器配置 → `play`；什么都解析不出 → `empty`。域名基准在**首次落地**时锁定，此后所有候选地址都按它过滤。

### 20.3 分类枚举

`catalog.extract_categories(page_html, page_url)` 从导航里取全部分类，返回 `[{"url", "name", "page_key"}]`：

1. 只取同域链接；**锚文本是纯数字的跳过**（那是分页条），href 带分页后缀的也跳过；
2. 分类页目录与条目页目录都**从当前页自己的链接结构里学**——产品代码里不写死任何站点路径词；
3. 名称取锚文本并清洗（剥掉「第N页」「最新/经典/推荐」这类 SEO 噪声，沿用 §19 的 `_category_from_seo`）；
4. 按 `page_key` 去重、保持出现顺序（实测一个入口页能枚举出 42 个分类）。`page_key` = `host` + 去掉 `-N` 页码后缀的路径（**保留 `.html`**，`.../71-2.html` 与 `.../71.html` 归到同一个键）+ 查询串；采集层自己造键（`scope=category`、整站只有一页可用时）必须与解析层**同一口径**，否则同一分类会被拆成两个键、去重与续跑都失效。
5. `name` 可能是空字符串（锚文本没名字时）——**不许因为没名字就丢掉这个分类**，界面拿 `page_key` 兜底显示。

产品代码里**不得出现具体网址与站点专有词**（入口域名一直在变，写死就换站即坏）。这条由静态体检兜住：`BE-NO-SITE-LITERAL` 扫后端包、`FE-NO-SITE-LITERAL` 扫前端资源，白名单只放真正要调的第三方端点（OpenAI 兼容接口、Telegram Bot API）、标准命名空间与 `example.com` / 内网示例这类中性占位；真站网址只允许出现在 `tests/` 与文档的实测记录里。

### 20.4 全分页与全部条目

默认**不限页数、不限条数**：一直翻到 §19.3 的停止条件为止（只认「本页 0 条目 / 本页一条新 `item_id` 都没有（`no_new_items`）/ 推不出下一页地址」，**不信导航里的页码**——实测一个分类实际有 **21 页 409 条**（第 21 页只有 9 条），而页面上的分页导航只标到第 5 页，信它反而少拿四分之三）。分页形态除 `.../71-2.html` 这类文件名页号外，还支持 `?page=N`。

**末页之后不是干净的空白页**（实测）：第 22 / 23 / 24 页照样回 HTTP 200，页面上稳定挂着同一批三五条链接（友链 / 公告那类，非条目目录），锚文本全是空的。所以解析层要求「无容器启发式认条目时，该目录至少要有一条链接在页面自带真标题」（见 §19.2），这类残页才回到 0 条目、`empty_page` 干净收尾；即使某个站点形态让残页留下了条目，第二道 `no_new_items`（整页 `item_id` 全部重复）也会立刻收掉这一类，不会一路空翻。`items_found` **只在真插入时 +1**，重复条目不推高计数，所以也不会白白耗尽 `max_items`。

防死循环靠安全阈值，两个上限**口径不同**（真站联调时这里踩过一次，必须写死）：

| 上限 | 口径 | 撞上限之后 |
|---|---|---|
| `CRAWL_SAFETY_MAX_PAGES`（300 页） | **每个分类** | 只收住这一类，任务继续跑下一类；`stopped_by=safety_cap` |
| 用户 `max_pages` | **每个分类**（同上，用户给的优先） | 只收住这一类，任务继续跑下一类；整站跑完后 `stopped_by=max_pages` |
| `CRAWL_SAFETY_MAX_ITEMS`（30000 条）、`CRAWL_SAFETY_MAX_CATEGORIES`（200 类） | **整个任务** | 结束整个任务，`stopped_by=safety_cap` |
| 用户 `max_items` | **整个任务**的总条数（优先于上面的 30000） | 结束整个任务，`stopped_by=max_items` |

页数按分类收、条数按任务收，是因为界面上的字段就叫「页数上限（每个分类）」：真站实测填 `max_pages=1` 时若按任务收，整站 42 个分类只采到第 1 个（20 条）就报「页数用完」，与用户意图相反。用例 `test_max_pages_is_per_category` 钉住这一点。

### 20.5 逐条取真实播放地址

`resolve=true` 时对每条：详情页 → `catalog.play_url_candidates(detail_html, detail_url)` 取**播放页候选**（按可信度排序，同 id 带「集-话」后缀的排前，跨域的剔除；候选形态同样从页面链接里学，不写死路径模板）→ 逐个抓、喂给 `catalog.resolve_media`，第一个解析出 `hls|dash|file` 的胜出。`resolve_media` 的返回**只有三个键**：`{"kind", "media_url", "title"}`（没有 `url` 键、也没有 `error` 键——解不出就是 `media_url` 为空）。取不到的条目只记 `error`（中文）并计入 `items_failed`，**不算任务失败**。

**媒体地址通常不在站点域**（实测：站点在入口域名，m3u8 在 `jpxm3u8.com` 这类 CDN 上）。所以 §20.2 的同域过滤**只管要跟随的页面链接**（入口候选、分类、分页、详情、播放候选），**绝不过滤解析出来的 `media_url`**——否则整站一条都剩不下。导入下载时这个跨域地址原样交给 `DownloadService`，防盗链靠设置里的 `download_referer` / `download_cookie`。

### 20.6 任务状态与进度

`crawl_jobs(job_id, status, payload_json, progress_json, created_epoch, updated_epoch)`、`crawl_items(job_id, seq, category_key, category_name, page_no, item_id, title, detail_url, play_url, media_url, media_kind, error, discovered_epoch)`（schema **v12**，主键 `(job_id, seq)`，按 `job_id+category_key` 建索引）。条目**逐条写库**，内存只留 `category_key + item_id` 去重集合；界面分页读库，42 类上万条也不占内存。

| 状态 | 含义 |
|---|---|
| `queued` | 已入队（**同一时刻只跑一个采集任务**，一次只发一个 HTTP 请求，与 §19.6 的组内串行同一个思路） |
| `running` | 采集中，`progress` 每完成一页/每采完一类就更新 |
| `done` | 全部分类采完（或触发安全阈值） |
| `cancelled` | 用户取消，在下一个检查点停下，**已采条目保留** |
| `failed` | 首个页面就抓不下来、一点数据都没拿到 |

`progress` 字段（界面直接用，不再二次加工）：`current_category`、`current_page`、`categories_total`、`categories_done`、`pages_done`、`items_found`、`items_resolved`、`items_failed`、`skipped_external`、`entrance_url`（实际落地的入口地址）、`stopped_by`、`started_epoch`、`finished_epoch`、`steps`。后端另给 `stopped_label`（`stopped_by` 的中文说法），**界面优先显示它**，这样后端新增停止原因码时前端不用跟着改；前端只在未来遇到没有标签的新原因时才退回「已停止采集」。

计数字段的确切口径（别自己发挥）：`items_found` **只在真插入新条目时 +1**，重复条目不推高计数（所以不会因为残页重复而白白耗尽 `max_items`）；`items_resolved` / `items_failed` 只在 `resolve=true` 时有意义；`skipped_external` 只统计**被「要跟去的页面链接」判据实际剔除掉**的链接（入口候选、导航里的分类链接、列表页条目链接、播放页候选），页面上从没进过判据的广告 / SEO 链接不计入——真站实测这条路是 0（导航与条目链接本来就全在同域），这是真话不是漏计。

### 20.6.1 停止与续跑（v0074 起语义收紧）

**两种「停」不是一回事，界面上也分得开**：

| 触发 | 状态 | 语义 |
|---|---|---|
| 用户点「取消」 | `cancelled`（终态） | 已采条目保留，任务不再跑；`stopped_by=cancelled` |
| 服务停机（DSM 停套件 / 升级 / 重启，SIGTERM） | 回到 `queued` | **中断而非取消**：`stopped_by=interrupted`、`stopped_label=服务停止，等待重启继续`，消息「服务停止，已保留进度，重启后自动继续」；重启后 `_load_jobs` 重新排队接着跑 |
| 进程被硬杀 / 断电 | 库里还是 `running` | 重启后同样重新排队（`_load_jobs` 把 running 一律改回 queued） |

- 中断**不**走 `_finish`，所以任务不算「已结束」，`_prune_locked` 的历史清理不会把它连条目一起删。
- 排队中还没起跑的任务停机时原样不动。
- 中断只发生在检查点上（每页开头、逐条限速睡眠每 0.2 秒），所以停机后最多再跑一小会儿才落库。

**续跑的粒度是「断在哪一页」，不是「断在哪个分类」**（v0074 修的就是这个）：

- `progress.cursor` 在每页抓完后写 `{category_index, page_no, url}`，`url` 是**这一类当前这一页**；
- 重启后 `_crawl` 只在 `cursor.category_index` 与要跑的分类序号一致时，把 `cursor.url` 当断点交给
  `_crawl_category`，从那一页接着翻；
- 断点那一页会**重翻一遍**：条目是逐条入库的，断在这里可能只存了一半，重翻时已入库的靠
  `INSERT OR IGNORE` + `(category_key, item_id)` 忽略，没入库的补上；
- 因此**第一页不因「没有新条目」就收工**（否则这一类会当场结束、断点之后的页永远没人采）；
  `empty_page` 不在此列——断点页本来就是空页说明这一类采完了，再翻下一页只是白跑；
- 断点页抓不下来（站点改版 / 页面被撤）→ 记一条 warning，退回这一类的第一页从头翻，不整站失败；
- 页数闸门按「这一类一共翻过几页」算，续跑时从断点页号接着数，**不会因重启重新放开额度**；
- `cursor` 的分类序号跟计划对不上（脏数据 / 计划变过）时不当断点用，照第一页翻。

实测口径：3 分类 × 3 页 × 2 条的假站，在第 1 类第 2 页中途砍掉进程，v0074 前续跑只拿到
**14/18** 条（第 1 类只剩第 1 页），v0074 后 **18/18**、页号 `[1,2,3]` 不串位、无重复条目。

### 20.6.2 暂停 / 继续 / 删除（v0075）

| 动作 | 状态变化 | 语义 |
|---|---|---|
| `pause` | `running → paused`（中间态 `progress.status=pausing`）；`queued → paused` | 在下一个检查点退出，进度与已采条目留着；**重启后保持暂停**，不会被自动拉起来 |
| `resume` | `paused → queued` | 重新排队，靠 §20.6.1 的断点续采从上次那一页接着翻；只有 `paused` 能调（否则 `CRAWL_NOT_PAUSED`） |
| `cancel` | → `cancelled`（终态） | 原有语义不变 |
| `DELETE` | 记录删除 | **连 `crawl_items` 一起删**；在跑 / 排队的也能删（先取消） |

- `paused` **不是终态**：不算「已结束」，历史清理（只清终态任务）不会动它；
  调度器也不会自己把它拉起来。
- 与 §20.6.1 的分工：**停机 / 升级 = 中断 → 回 `queued` → 重启自动接着采**；
  **用户暂停 = `paused` → 重启仍停 → 要点「继续」**。两条路互不干扰。
- 删除的竞态：采集线程要到下一个检查点才退出，它收尾时的 `_persist` /
  `_finish` 可能把记录写回去。所以删除先打 `job.deleted` 标记（这两个方法
  看到标记就不落库），再从内存与库里一起清掉——**删完不会复活**。
- 删除采集任务**不影响已下载的文件**：那是下载组的事（§19.8 的 purge）。

### 20.7 按分类导入下载

`POST /api/downloads/crawls/{job_id}/import`，body `{"category_keys": [...] | null, "group_prefix": "", "serial": true}`：每个分类调一次既有的 `DownloadService.create`，组名 = `group_prefix` + 分类名，`serial` 默认 `true`（组内一次只下一个，全局并发数不受影响，见 §19.6）。**没有任何可用媒体地址的分类被跳过**并在 `skipped` 里说明；返回 `{"groups": [{"group_id","group_title","url_count"}], "skipped": [...]}`。

采集任务 `done` 也不会自动下发——规模是硬约束：实测**单个**分类就有 409 条，按 §18 实测单条约 1.1 GiB 算就是 **~450 GiB**；一个入口页能枚举出 42 个分类，整站外推上万条、**TB 级**，而取址阶段的请求量也在万级（逐条约 2 次请求）。所以必须由人工挑分类导入。

### 20.7.1 分类清单与按分类下载（v0074）

界面要回答两个问题：**每个分类采到多少条**、**能不能直接照分类下手**。数量必须
数全，所以走后端而不是前端聚合：

```jsonc
GET /api/downloads/crawls/{job_id}/categories
{"job_id": "crawl-…",
 "categories": [
   {"category_key": "…/71.html",     // 与条目的 category_key、采集计划的 page_key 同值
    "category_name": "分类名",        // 库里的原值
    "label": "分类名（71.html）",     // 显示用；重名时才带 key 尾段
    "total": 409, "with_media": 405,  // 共多少条 / 其中多少条有媒体地址
    "failed": 4, "first_seq": 1,      // 解析失败的条数 / 这一类最早的入库序号
    "harvested": true}],              // 库里有没有条目（false = 计划里但还没采到）
 "totals": {"categories": 42, "harvested": 17,
            "items": 3412, "with_media": 3390, "failed": 22}}
```

- **数量来自库**：一条 `GROUP BY category_key`（`store.crawl_item_groups`），
  不是前端翻页数出来的。此前界面只能读前 10 页 × 50 条自行聚合，超出就截断并
  在弹窗里写「仅统计已加载分类」——真站 42 类几千条根本数不全，这条已废除。
- **排序**照采集顺序（`first_seq`），即任务里的分类计划顺序。
- **跑一半也列全**：任务进行中时，把「计划里已发现但还没采到条目」的分类一并
  列出（`harvested=false`、`total=0`），界面置灰显示 0，于是能看见
  「42 类里采到 17 类」的进度；计划外的分类（站点改版等）接在后面，不吞掉。
- **重名分类**（实测 42 类里有 2 个同名）：`label` 带上 `category_key` 末尾那段
  以便区分；**提交仍用 `category_key`**，`label` 只作显示。
- 任务还在 `queued`（尚未发现分类）时回空清单 + 全 0 `totals`，不是错误。

任务列表那端不新开路由：`GET /api/downloads/crawls` 的每条快照多一个
`stats` 键 —— `{"items": N, "with_media": N, "categories": N}`。**v0077 起不再对所有
任务的条目做一次大 `GROUP BY`**（条目多时很慢，现场表现为「采集任务加载超时」）：
终态任务的统计在 `_finish` 时用 `store.crawl_job_stats(job_id)`（只聚合这一个任务）
算好、随记录持久化进 `progress.stats`，列表直接读存量；排队 / 进行中的任务按
**单个任务**现算并回填。查不到或查询异常时回全 0，**不许连累整个列表**。任务行
据此显示「已采 N 条 · M 个分类 · 可下载 K 条」。

界面口径：

- 任务行多一行统计（`stats.items` 为 0 就不占行）。
- 「采集条目」弹窗顶部是分类条：一个「全部」+ 每个分类一个圆片
  （名字 + 条数，`total=0` 的置灰但保留）。点圆片 = 用
  `/items?category_key=` 只看这一类；下方一行给这一类的
  「可下载 X · 共 Y ·（失败 Z）」与**「下载这个分类」**按钮
  （没有可下载地址时禁用）。跨页勾选按 `seq` 保留，换分类不清空。
- 「按分类导入」弹窗的分类清单改吃这个接口：顶部一行总账
  （分类数 / 已采到几个 / 共多少条 / 可下载多少条），加「只看有可下载地址的
  分类」开关与「全选有货 / 清空」，每行还可「只下这个」。默认仍勾所有有货的
  分类；从条目弹窗带 `presetKeys` 进来时只勾那些。
- 导入本身仍走 §20.7 的 `/import`，**语义一个字没改**：一个分类一个下载组、
  无地址的分类跳过、采集完不自动下发。

### 20.8 非目标

不做 JavaScript 渲染（入口壳靠读内联脚本里的跳转候选解决，真需要渲染仍走 §14 的「粘贴源码」接口）；不同时跑多个采集任务、不做多站并发；不自动下载、不自动重试整站；不改全局 `download_concurrency`；不做跨任务共享的站点缓存。

### 20.9 测试

`src/backend/tests/test_v0071_catalog_parse.py`（离线，纯 HTML 片段）：入口壳三种 JS 写法 + 中文相对路径解析、`<meta refresh>`、跨域入口剔除；`same_host`（大小写、`www.` 算外部、显式端口、punycode、相对地址）；`filter_same_host`（广告外链跳过且 `skipped` 计数、去重）；`extract_categories`（42 类规模、数字锚与分页链接不当分类、条目目录排除）；`play_url_candidates`（同 id 带 `-1-1` 排第一、跨域剔除、无候选回空）；去掉站点专有词后仍能认出无容器的条目。

`src/backend/tests/test_v0075_crawl_control.py`（离线）：暂停保留进度且不是终态、
排队中暂停不起跑、继续从断点接着采且条目一条不缺不重复、**手动暂停的任务重启后
保持暂停**、继续要求 `paused`、暂停已结束任务被拒、删除连条目一起删、删除在跑的
任务不复活、删除暂停中的任务、未知任务 404、组来源标记写入与按来源过滤、
purge 删记录与文件 / `delete_files=0` 留文件 / 先取消排队任务 / 未知组 404。

`src/backend/tests/test_v0074_crawl_resume.py`（离线）：断在分类中间后续跑**一条不缺**且页号不串位、断点页 404 时退回第一页、cursor 序号与计划对不上时不当断点用、页数闸门续跑不重新放开、**停机中断回队列且不被清理**、显式取消仍是终态、排队中的任务停机原样不动。

`src/backend/tests/test_v0074_crawl_categories.py`（离线，复用 v0071 的假站与假 catalog）：分类计数与库里条目逐条对得上、无可下载地址的分类照样列出（`with_media=0`）、重名分类 `label` 可区分、排队中的任务回空清单、未知任务 404、**跑到一半时计划里的分类以 `harvested=false` 出现**、`list()` 每行 `stats`、`store.crawl_category_totals` 跳过非法 ID、以及**路由顺序死线**（`/categories` 必须排在通配 `{job_id}` 之前）。

`src/backend/tests/test_v0077_task_cleanup.py`（离线）：`store.crawl_job_stats` 只统计单个任务（条数 / 可下载 / 分类数对得上、空任务回全 0、非法 ID 报错），以及字幕清空与失败删除的回归（见字幕契约）。

`src/backend/tests/test_v0071_crawl_jobs.py`（离线：`http.server` 假站 + 中文路径路由）：任务生命周期与 `progress` 计数、入口壳 → 落地 → 42 类 → 每类多页全入库、`max_pages=null` 不受 50 页限制、同域过滤计数、永远有下一页的假站触发 `safety_cap`、取消保留数据、换 service 实例（同库）重启续跑不重复入库、按分类成组导入（组名=分类名、`serial=true`、无地址分类跳过、**采集完不自动下发**）、中文入口路径必须 percent-encode 才命中。

> 真站验收（P5，验收脚本在仓库根 `_probe/`——未入库、本地留存，地址可用环境变量 `DC_PROBE_ROOT` 覆盖）：
>
> - **① 取址 + 导入成组**：单分类 `resolve=true, max_items=8` → 1 页 8 条，**8/8 解出真实 HLS 地址**（地址在另一个 CDN 域，41 秒跑完，全程没调用下载服务）；导入成 **1 个下载组**（`serial=true`、`url_count=8`），建出来的 8 个任务随即取消，没白下 8 个 1 GiB 的片。该分类全量另测得 **21 页 / 409 条**，第 22 页起是「HTTP 200 + 只有 3 条空锚文本」的残页，按 §20.4 判空收尾。
> - **② 整站枚举**：`scope=site, max_pages=1, resolve=false` → **42 个分类一个不落全部走完**（42 页 / 840 条，**171 秒**），`stopped_by=max_pages`、`stopped_label=页数用完`；`skipped_external=0` 是真话（见 §20.6 计数口径）。实测**有 2 个分类同名不同号**：分类必须按 `category_key` 聚合与导入，界面同名时带上 key 尾段区分。
> - **③ 磁盘现实**：单条约 1.08 GiB，单分类 409 条 ≈ 450 GB，全站上万条 ≈ 18 TB，而 NAS 根分区只剩 1.1 TB —— 这就是「采集」与「下载」必须解耦、采完再按分类挑着导入的原因（§20.7）。

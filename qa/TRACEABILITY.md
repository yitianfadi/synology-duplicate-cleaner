# DuplicateCleaner 需求追溯清单（QA）

来源：用户原始需求 + docs/CONTRACT.md（binding）+ docs/ARCHITECTURE.md + docs/SPK_PACKAGING.md + README.md。

状态说明：`PASS` 有可复现证据；`FAIL` 有具体复现；`UNVERIFIED` 未验证/环境不支持；`N/A` 不适用。
最终逐项结论与证据写入 `qa/REPORT.md`。

| ID | 用户显式需求 | 验收口径（可测断言） | 预期实现位置 | 验证手段 | 状态 |
|---|---|---|---|---|---|
| REQ-01 | 仅按文件内容哈希判重，不按文件名/大小/时间 | 内容相同→同组；大小相同内容不同→不同组；改名不影响 | backend scanner/hashing | e2e: 同内容不同名 → 1 组；同大小不同内容 → 0 组 |  |
| REQ-02 | 默认只保留创建时间最晚的一份 | safe 组 `keep_reason=latest_created`，keep 的 created_ts 最大 | scanner finalize + settings keep_mode | e2e: 3 副本按创建顺序，keep=最后创建 |  |
| REQ-03 | 创建时间不能用 mtime 冒充 | 反转 mtime 后 keep 仍按 btime；created_source ∈ statx/birthtime | timeutil + scanner | e2e: 设置相反 mtime；检查 created_source/keep；静态 grep 无 `st_ctime` 静默使用 |  |
| REQ-04 | 大文件分片读取 + 限速（可配置并发） | 1MiB 分片、token bucket、rate 生效、concurrency 1..8 | hashing.py / scanner.py | 静态审阅 + e2e 限速扫描耗时/设置校验 |  |
| REQ-05 | 文件夹多选 + 排除目录 | /api/shares + /api/browse；roots 多选、excludes 生效 | browse.py / scanner | e2e: 2 个 root 同时扫描；exclude 目录内文件不出现 |  |
| REQ-06 | 结果分组展示/保留高亮/预览/全选/CSV | groups 分页、is_keep、default_selected；/api/preview Range；CSV BOM+列 | scanner/store/preview/api + app.js | e2e API + node 静态检查 app.js DOM 行为 |  |
| REQ-07 | 绝不静默/自动删除；扫描只出报告 | 扫描后文件零变化；删除必须 plan+confirm=DELETE | scanner/deletion/api | e2e: 扫描完成后对比文件快照；静态 grep 无自动 delete |  |
| REQ-08 | 报告统计（组数/副本数/可释放空间/跳过计数） | stats 字段齐全且数值自洽，wasted=size*(count-1) | scanner | e2e 断言 stats |  |
| REQ-09 | 删除必须两次确认 | 前端第一屏清单 + 第二屏最终确认；永久删除输入“永久删除” | app.js | 静态审查 + DOM/字符串证据 |  |
| REQ-10 | 默认移入回收站，可选永久删除 | recycle=true → #recycle/@duplicate-cleaner/...；recycle=false 需短语 | deletion.py | e2e: 两种删除都验证 + 目标路径 |  |
| REQ-11 | 操作日志持久化可追溯 | audit.jsonl + SQLite（扫描/删除结果）+ logs；重启后可见 | store/deletion | e2e: 检查 audit/DB 与 /api/logs、重启后列表 |  |
| REQ-12 | DSM 7 / Btrfs / EXT4 兼容 | INFO os_min_ver=7.0；statx x86_64=332/aarch64=291；Python 3.8 语法 | spk/INFO, timeutil, 全部 py | 静态检查 + py_compile + SPK 结构 |  |
| REQ-13 | 跳过系统目录/符号链接/空文件/隐藏文件/后缀过滤 | 分别有 skipped 计数；系统目录（@eaDir/#recycle 等）永不进入 | scanner/fsutil | e2e: 构造各类 fixture；断言 groups/skipped |  |
| REQ-14 | 扫描可暂停/继续/停止 | 状态机 paused/stopped 合法；非法转换报错 | scanner/api | e2e: 限速大文件扫描中 pause/resume/stop |  |
| REQ-15 | 可保留最早 / 指定路径（pinned） | keep_mode=earliest/pinned 生效；pinned 未命中→人工 | scanner | e2e: earliest 与 pinned 两种扫描 |  |
| REQ-16 | 大小区间过滤 | min/max_size_bytes 生效 | scanner | e2e: 边界大小 fixture |  |
| REQ-17 | 后缀比较可忽略大小写 | ignore_case_ext=true 时 .JPG 命中 .jpg 过滤 | scanner | e2e: 大小写后缀过滤 |  |
| REQ-18 | 顶部常驻风险提示（精确文案） | 文案逐字包含契约 §10 文本且不可关闭 | src/web/index.html/app.js | grep 精确文本 + 静态审查 |  |
| REQ-19 | 仅管理员 DSM 登录；不保存密码 | SYNO.API.Auth 5001/5000、管理员组校验；dev 模式仅显式开启 | auth.py | e2e dev 登录/错误密码；静态审阅；SPK 脚本 unset dev 变量 |  |
| REQ-20 | 删除前服务端逐文件重校验（存在/未变/非保留/哈希一致/路径安全） | 校验失败进 skipped，绝不静默删除；plan 5 分钟一次性绑定会话 | deletion.py | e2e: 删除保留项被拒；改文件后 plan 跳过；plan 重放失败 |  |
| REQ-21 | 路径白名单/黑名单（防遍历、防系统路径） | /etc /usr /var /root /volumeX 根、@*/#recycle 等拒绝 | fsutil/shares/browse/preview | e2e: 遍历/系统路径/preview 越权请求 |  |
| REQ-22 | 硬链接按 (dev,ino) 去重 | 同 inode 多路径只算一份，避免虚假可释放空间 | scanner | e2e: os.link fixture（若平台支持） |  |
| REQ-23 | SPK 打包正确（INFO/checksum/scripts/conf/ui/图标；无 dev/测试/pycache） | tar 结构、MD5 checksum、脚本可执行、无 DUP_CLEANER_DEV、无 tests/pycache | spk/** + build/** + dist/** | SPK 解包审查 |  |
| REQ-24 | 扫描/删除低影响（nice/ionice、单任务、max_files、分页） | 单扫描 busy；start-stop-status nice/ionice；分页参数 | SCANNER/api/spk 脚本 | 静态 + e2e SCAN_BUSY |  |
| REQ-25 | 设置持久化与白名单校验 | GET/PUT /api/settings；未知键 INVALID_ARGUMENT；范围校验；重启保留 | settings/store/api | e2e: 保存→重启→读取；非法值 400 |  |
| REQ-26 | 前端无 CDN/无构建、ES2019、全中文、安全 DOM | node --check；无 http(s):// 外链资源；textContent；路由/端点覆盖 | src/web/** | node --check + grep 审查 |  |
| REQ-27 | 预览仅共享内普通文件，支持 Range，文本截断 | 206 Range；不支持类型 415；越权拒绝 | preview.py | e2e: 图片/文本/Range/文本截断/目录/越权 |  |
| REQ-28 | 日志下载白名单，禁路径穿越 | name 正则；../ 拒绝 | api.py | e2e: 下载正常/穿越拒绝 |  |
| REQ-29 | 删除任务后台执行、逐文件结果、终态 partial/failed | 202 + job 轮询；results 状态；重启后历史可见 | deletion/store | e2e: 轮询 job；检查 JSONL/audit |  |
| REQ-30 | 卸载保留 var 日志；升级保留数据 | postinst/preuninst/postuninst/postupgrade 不删 var | spk/scripts | 静态审查 |  |
| REQ-31 | 回收站不可用时默认不降级为永久删除 | RECYCLE_UNAVAILABLE / recycle_unavailable 字段 | deletion | e2e: 无 #recycle 时 plan 标记不可用 |  |
| REQ-32 | 扫描完成只展示、不触发删除 | scanner 无删除调用 | scanner.py | 静态 grep + e2e 快照 |  |
| REQ-33 | 列表页地址能一键导入并成组下载 | `POST /api/downloads/catalog` 解析条目并逐条取媒体地址；翻页停止条件只认「0 条目 / 全是重复条目」；未取到地址的条目不致命 | `dupcleaner/catalog.py`、`downloads.parse_catalog` | 单测：`test_v0070_catalog_import`（离线假站点 3 页、6 种停止条件）；真站：一个分类列表页解析 20 条、取到 2 条 m3u8 |  |
| REQ-34 | 一组任务可以一次只下载一个（组级串行） | `serial=true` 的组同时运行峰值=1；全局并发数与其它组不受影响；队列任务行 `group.serial` 与组详情 `serial` 可见可改 | `downloads._next_queue_index_locked`、`set_group_serial` | 单测：串行峰值=1 / 非串行峰值=2 / 开关往返 / 重启后冷缓存；真站：全局并发 2 下串行跑完 2 条（10956.5s、7199.8s，时长校验偏差 0.0s） |  |
| REQ-35 | 给站点根地址就能采出全部分类、并取全部分页与每页全部条目 | 入口壳（真入口只在内联 JS 的跳转数组里、路径是中文必须 percent-encode）能落地到正常页；导航里的分类全部枚举出来（实测 42 个）且分类名干净；默认不限页数/条数，停止只认「0 条目 / 全是重复条目 / 推不出下一页」，导航页码不可信；超限回 `stopped_by=safety_cap` | `dupcleaner/catalog.py`（`classify_page`、`extract_categories`、`extract_entrances`、`play_url_candidates`）、`crawls.py` | 单测：`test_v0071_catalog_parse`（入口壳三种写法、42 类枚举、中文路径）、`test_v0071_crawl_jobs`（假站 42 类 × 多页全入库、`max_pages=null` 不受 50 页限制、`safety_cap`）；真站：验收记录见 CHANGELOG 0071 |  |
| REQ-36 | 采集在后台进行：可关页面、进度可查、可取消、重启自动续 | 任务表 `crawl_jobs` + 逐条入库 `crawl_items`（schema v12）；同一时刻只跑一个采集任务、一次只发一个请求；`progress` 含分类/页/条目/取址/失败/外链跳过计数；取消保留已采数据；进程重启未完成任务继续且不重复入库；`done` 不自动下载，按分类导入成组（组内串行） | `crawls.CatalogCrawlService`、`store` v12、`/api/downloads/crawls*` 六个端点 | 单测：生命周期与计数、取消保留数据、换实例重启续跑不重复、导入成组（组名=分类名、`serial=true`、无地址分类跳过、不自动下发）；真站：验收记录见 CHANGELOG 0071 |  |
| REQ-37 | 只跟同域名链接，产品代码里不出现具体网址与站点专有词 | 与当前页不同 host 的链接（广告/停放域名）一律跳过并累计 `skipped_external`；`www.`/子域算外部，大小写与默认端口不影响判定；后端包与前端资源无 `https?://` 具体地址（白名单仅第三方端点、标准命名空间、`example.com`/内网示例）、无站点专有目录名（见 `SITE_BANNED_TOKENS`） | `catalog.same_host`、`catalog.filter_same_host`、`qa/static_checks.py`（`BE-NO-SITE-LITERAL`、`FE-NO-SITE-LITERAL`） | 单测：`same_host` 五种情形、`filter_same_host` 计数、假站混入广告外链后 `skipped_external>0` 且不成条目；静态：`qa/static_checks.py` 两条新闸门 |  |
| REQ-38 | 采集的节流与重试能在下载页设，并且真的只对那个任务生效 | 载荷六个字段：`page_delay_min/max`、`item_delay_min/max`（秒）、`retry` / `play_retry`（**含第一次的总尝试次数**）。留空 / 空串 / 非数字 / 负数一律当没填，该任务沿用 `crawl_*` 设置键 → `config.CRAWL_*`（重试没设时从 `download_retry` 推出 4 / 2）；延迟夹 0–60 秒、次数夹 1–5，min>max 自动对调，**不因这六项报 `INVALID_ARGUMENT`**（与 `max_pages`/`max_items` 越界报 400 的口径不同）；整理后的值进 payload 的 `pacing` 随快照往返，重启续跑照用，改框不影响已提交任务（界面写明）；`GET /api/downloads/crawls` 信封多带 `defaults`（六个生效值 + 四个硬边界）供界面预填，前端不写死数字 | `crawls.CatalogCrawlService`（`_pacing`、`_attempts`、`_job_pacing_view`、`defaults`、`to_record`/`from_record`）、`config.CRAWL_DELAY_MIN_SEC_FLOOR` / `CRAWL_DELAY_MAX_SEC_CEIL` / `CRAWL_ATTEMPTS_MIN` / `CRAWL_ATTEMPTS_MAX`、`src/web/js/download-page.js`（折叠块「节流与重试」） | 单测：`test_v0072_crawl_pacing` 9 例（载荷节流真的被用上并与默认值对跑、`resolve=false` 逐条一次不睡、min>max 对调、越界只夹、垃圾值回退全局、`retry` 决定实际抓取次数、崩在第 1 类后换实例续跑仍用任务自己那组、`list` 信封正好 `jobs` + `defaults` 且十键一字不差、`defaults` 跟随设置与任务覆盖）；真站：整站 42 类 / 42 页采样页间隔 1.5–3 → 0.2–0.3 秒，**171.6 → 100.0 秒**，`detail` 回显 0.2/0.3 与继承的 0.4/1.0/4/2（见 CHANGELOG 0072） |  |
| REQ-39 | x86_64 硬件转码开箱可用：VAAPI 运行库随包，缺件也不致转换失败 | `package.tgz` 内含 `lib/vaapi/libva.so.2`、`libva-drm.so.2`、`libigdgmm.so.12`、`dri/iHD_drv_video.so`、`dri/i965_drv_video.so`（另带 `libdrm.so.2` / `libdrm_intel.so.1` / `libpciaccess.so.0` / `libigfxcmrt.so.7` 兜底，DSM 上不一定自带）；`hwaccel` 从 `lib/vaapi` 拼 `LIBVA_DRIVER_NAME` / `LIBVA_DRIVERS_PATH` / `LD_LIBRARY_PATH`；库加载不起来时 `probe_vaapi()` 报 `available=false` → 按 CPU 跑；跑中途硬件编码失败自动换同容器 CPU 预设重跑并标 `hw_fallback`；包内 `README-VAAPI.txt` 的来源与实际版本一致（libva 2.17.0 / gmmlib 22.3.3 / iHD 23.1.1 / i965 2.4.1 / libdrm 2.4.114），并写明 glibc ≥ 2.34 | `build/build_spk.py:stage_vaapi`、`dupcleaner/hwaccel.py`、`video_similarity.FFmpegTool.probe_vaapi`、`convert.HW_FALLBACK`、`docs/SPK_PACKAGING.md` §6.1 | 静态：`SPK-VAAPI-BUNDLE`（五件必备）+ `SPK-SYNC`；实测：0072 产物 88760 KB 含全部（0071 缺件时 83350 KB），逐库 `objdump -T` 实测最低 glibc 2.34（i965 只需 2.29）、`NEEDED` 闭包已核 |  |
| REQ-40 | 随包 VAAPI 运行库必须是 DSM 加载得动的低基线构建，构建期就拦住「库太新」 | `build/build_spk.py` 的 `check_vaapi_glibc()` 逐个量 `lib/vaapi/*` 的最高 `GLIBC_x.y` 符号版本：**必需件**（libva.so.2 / libva-drm.so.2 / libigdgmm.so.12 / dri/iHD_drv_video.so）超过 `VAAPI_GLIBC_CEILING`（2.31）就 `SystemExit` 拒绝打包并指名是哪个库；**兜底件**（i965、libdrm 一族）超标只警告（v0065 那套的 i965 本身就是 2.34，但有 iHD 时不会被加载）。`qa/static_checks.py` 的 `SPK-VAAPI-GLIBC` 对产物复核同一口径，上限从 build_spk.py 正则读取（单一来源，防漂移），没有 readelf 时记 UNVERIFIED。实测依据：DSM 7 的 glibc ∈ [2.28, 2.34)（内置 ffmpeg 8.1 只要 2.28 且能跑），Debian bookworm 的 libva/gmmlib/iHD 要 2.34 → dlopen 失败 → VAAPI 不可用（v0071 缺库、v0072 库太新，两版都表现为「转换不用 GPU」）；v0065–v0069 那套门槛 2.14–2.17，DS920+ 实测 iHD 硬编 3.49×、全 GPU 9.07× | `build/build_spk.py`（`VAAPI_GLIBC_CEILING`、`elf_glibc_floor`、`check_vaapi_glibc`、`stage_vaapi`）、`qa/static_checks.py`（`SPK-VAAPI-GLIBC`）、`vendor/vaapi/`（gitignore，取自 v0065 发布包） | 双向实测：现用那套通过（i965 只警告）；把 bookworm 那套摆进去被拒（必需件 4 个都点名 2.34）；静态：`SPK-VAAPI-GLIBC` + `SPK-VAAPI-BUNDLE` + `SPK-PKG-WHITELIST`；文档 `SPK_PACKAGING.md` §6.1 重写 |  |
| REQ-41 | 转换页说得清「为什么没用上 GPU」，并且能不重启套件重新探测 | `GET /api/convert/capabilities` 的 `hardware` 块（`available/device/driver/reason/mode/encoders/codecs`）照旧；新增查询参数 `?refresh=1|true|yes|on`（大小写不敏感，其它值当假）→ 先 `hwaccel.reset_cache()` + 清 `FFmpegTool` 的 VAAPI 探测缓存再真跑一次最小 `init_hw_device`，响应结构与权限不变；转换页顶部显示硬件状态行（可用：`核显硬编：<driver> · <device>`；不可用：`核显硬编不可用：<reason 原文>`，完整原文进 `title` 属性；`mode=off` 直接用后端 reason），旁边「重新探测硬件」按钮调 refresh 并给轻提示；驱动名/设备路径/原因一律取后端，前端不写死；此前探测结果进程内缓存终身、补库或改权限不重启看不出来 | `convert.py`（`capabilities(refresh=)`）、`httpapi.py`（`?refresh=`）、`video_similarity.py`（清缓存方法）、`hwaccel.py`、`src/web/js/convert-page.js`、`src/web/index.html`、`src/web/styles.css` | 单测：`test_v0073_hw_probe_refresh`（默认走缓存不重探 / refresh 真重探 / 设备不可用也能重跑 / 路由 refresh 取值口径 / hardware 字段集合不变）；前端离线冒烟三种 hardware 响应 + 换 driver 与 reason 验证不写死 |  |
| REQ-42 | 采集的分类数量数得全，并且能直接照分类下载 | 新增 `GET /api/downloads/crawls/{job_id}/categories`（注册在通配 `{job_id}` 之前）：后端一条 `GROUP BY category_key` 回每类 `{category_key,category_name,label,total,with_media,failed,first_seq,harvested}` 与 `totals{categories,harvested,items,with_media,failed}`；跑一半的任务把计划里「已发现未采到」的分类也列出（0 条置灰）；重名分类 `label` 带 key 尾段、提交仍用 key。`GET /api/downloads/crawls` 每条快照多 `stats{items,with_media,categories}`（一条 `GROUP BY job_id` 算完，异常回全 0 不连累列表）。界面：任务行显示真实采到量；「采集条目」弹窗加分类条（点圆片走 `/items?category_key=`，下方「下载这个分类」）；「按分类导入」改吃清单接口并加总账 / 只看有货 / 全选 / 清空 / 只下这个；**删掉前端翻 500 条自行聚合的临时办法**。导入语义未变 | `store.crawl_item_groups` / `store.crawl_category_totals`、`crawls.categories` / `crawls.list`、`httpapi._crawl_categories`、`src/web/js/download-page.js`、`src/web/styles.css`、`docs/DOWNLOAD_CONTRACT.md` §20.7.1 | 单测 `test_v0074_crawl_categories`（12 例：计数对齐、无地址分类、重名 label、排队空清单、404、跑到一半的计划分类、`list()` stats、非法 ID 跳过、路由顺序死线）；全量 1053 例通过；静态体检 270 PASS / 0 FAIL（仅 `SPK-SYNC` 因未重新打包而预期失败）；`node --check` 与 `check_web_modules.mjs` 37/37 |  |

## 环境限制与降级
- Windows 主机无 bash：SPK shell 脚本做静态审查（人工 + 可选 Git Bash/WSL），无法真机安装 DSM。
- 符号链接创建需权限：若 `os.symlink` 失败，该项标记 UNVERIFIED 并说明。
- 5 分钟 plan 过期：不等待 5 分钟；用一次性重放/错误 plan 验证，过期逻辑仅静态审阅。

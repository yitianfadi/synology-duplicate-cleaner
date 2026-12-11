# -*- coding: utf-8 -*-
"""运行期配置、安全常量与路径黑名单。"""

from __future__ import absolute_import

import os
import re

APP_NAME = "DuplicateCleaner"
APP_VERSION = "1.1.0-0076"
DISPLAY_NAME = "重复文件清理与字幕"
SPK_VERSION = "1.1.0-0076"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

# 敏感文件（settings.json / TLS 证书与私钥）权限：仅属主可读写。
SECURE_FILE_MODE = 0o600
SECURE_DIR_MODE = 0o700

SESSION_COOKIE = "dc_session"
SESSION_TTL_SECONDS = 28800
PLAN_TTL_SECONDS = 300
REQUIRED_PERMANENT_PHRASE = u"永久删除"

HASH_CHUNK_SIZE = 1024 * 1024
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_ROOTS = 20
MAX_EXCLUDES = 200
MAX_FILES_LIMIT = 1000000
MAX_FILES_DEFAULT = 500000

# 单次计划响应里 files 明细上限（过大响应会拖垮前端；计划本身按文件流式落盘）。
PLAN_FILES_RESPONSE_LIMIT = 5000
# 删除任务在内存里保留的结果条数上限，超出部分只在 JSONL 日志里。
JOB_RESULTS_MEMORY_LIMIT = 5000

# 计划阶段做“候选+保留文件全量哈希复核”的总字节预算；超出则把哈希复核
# 推迟到后台删除任务中逐文件执行（删除任务始终会复核全量哈希）。
PLAN_HASH_VERIFY_BUDGET_BYTES = 512 * 1024 * 1024

# ---------------------------------------------------------------------------
# 增量扫描 / 跨扫描哈希缓存（v0043，docs/INCREMENTAL_SCAN_CONTRACT.md）
# ---------------------------------------------------------------------------
# 缓存键 = (st_dev, st_ino)；用 size + mtime_ns + 算法 + 采样配置校验有效性。
# 文件内容未变（size/mtime_ns 未变）时直接复用 quick_hash/full_hash，不再读盘。
INCREMENTAL_SCAN_ENABLED_DEFAULT = True
HASH_CACHE_MAX_ENTRIES = 300000
# 快速指纹算法版本：采样方式变化必须递增；旧版本缓存只复用全量哈希，
# quick_hash 重算（避免新旧指纹混用）。
QUICK_SAMPLE_VERSION = 2
# 大文件（>= 阈值）快速指纹改为“头 + 中 + 尾”三段采样，降低“中段被替换”漏检。
LARGE_FILE_SAMPLE_THRESHOLD_BYTES = 256 * 1024 * 1024
# 媒体探测缓存（保留策略“优先带字幕/内嵌音轨”用）；按 (dev,inode)+身份校验。
MEDIA_PROBE_CACHE_MAX_ENTRIES = 50000
# 影视库附属文件（外挂字幕/海报/nfo 等）：media_sidecar_mode=skip（默认）时
# 只跳过“与同目录视频同名”的附属文件，不按后缀无差别跳过（避免照片误伤）。
SIDECAR_EXTENSIONS = frozenset([
    ".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup", ".nfo", ".sfv",
    ".jpg", ".jpeg", ".png", ".webp", ".bif", ".tbn",
])
SIDECAR_MODES = ("skip", "include")
KNOWN_SIDECAR_NAMES = frozenset([
    "poster.jpg", "poster.png", "folder.jpg", "folder.png", "fanart.jpg",
    "fanart.png", "backdrop.jpg", "backdrop.png", "banner.jpg", "banner.png",
    "logo.png", "clearlogo.png", "clearart.png", "landscape.jpg",
    "thumb.jpg", "thumb.png", "movie.nfo", "tvshow.nfo", "season.nfo",
    "albumart.jpg", "albumartsmall.jpg",
])

# ---------------------------------------------------------------------------
# 保留策略规则链（v0043）
# ---------------------------------------------------------------------------
# keep_rules 为空时沿用 keep_mode/pinned_path 的历史语义；非空时按顺序逐条比较，
# 前一条分出胜负就停止（平局继续下一条）。规则格式："rule" 或 "rule:参数"。
KEEP_RULE_NAMES = (
    "created_latest", "created_earliest",
    "mtime_latest", "mtime_earliest",
    "atime_latest", "atime_earliest",
    "size_largest", "size_smallest",
    "path_priority",      # 参数 = 目录/路径前缀；命中者优先保留
    "filename_priority",  # 参数 = 通配符，或 /正则/ 形式；命中者优先保留
    "has_subtitle_stream",  # 需要媒体探测（仅视频/音频文件有意义）
    "has_audio_streams",
)
KEEP_RULES_MAX = 40
KEEP_RULE_MAX_LEN = 300
KEEP_RULE_LABELS = {
    "created_latest": u"创建时间最晚",
    "created_earliest": u"创建时间最早",
    "mtime_latest": u"修改时间最晚",
    "mtime_earliest": u"修改时间最早",
    "atime_latest": u"访问时间最晚（不可靠）",
    "atime_earliest": u"访问时间最早（不可靠）",
    "size_largest": u"体积最大",
    "size_smallest": u"体积最小",
    "path_priority": u"路径优先级",
    "filename_priority": u"文件名优先级",
    "has_subtitle_stream": u"带内嵌字幕优先",
    "has_audio_streams": u"带内嵌音轨优先",
}
# 排除规则（v0043）：文件名正则/通配符、.ignore 文件
EXCLUDE_PATTERN_MAX_COUNT = 50
EXCLUDE_PATTERN_MAX_LEN = 200
IGNORE_FILE_NAME = ".ignore"
IGNORE_FILE_MAX_LINES = 1000

# ---------------------------------------------------------------------------
# 预览缩略图 / 媒体信息（v0044，docs/PREVIEW_PROTECTION_CONTRACT.md）
# ---------------------------------------------------------------------------
# 缩略图缓存放 <var>/cache/thumbs/<sha1(path|size|mtime|t|w)>.jpg，按 LRU 裁剪。
THUMB_CACHE_SUBDIR = "cache/thumbs"
THUMB_DEFAULT_WIDTH = 320
THUMB_MAX_WIDTH = 1280
THUMB_COUNT_DEFAULT = 6
THUMB_COUNT_MAX = 12
THUMB_TIMEOUT_SEC = 60
THUMB_MAX_ENTRIES = 3000
THUMB_MAX_BYTES = 300 * 1024 * 1024
THUMB_JPEG_QUALITY = 4
# 预览/媒体探测的内存缓存条数（按 path+size+mtime_ns 区分）
MEDIA_INFO_CACHE_MAX = 200
# 「片段播放」：对比弹窗同步播放的判定容差（秒）
PREVIEW_SYNC_TOLERANCE_SEC = 0.5

# ---------------------------------------------------------------------------
# 删除白名单 / 附属文件保护（v0044）
# ---------------------------------------------------------------------------
# 保护是**删除侧**的终局防线：扫描期标记（UI 不可选）+ 计划/执行期按当前设置重算。
PROTECT_ENABLED_DEFAULT = True
# 默认保护“外挂字幕 / 元数据”后缀（不含图片：照片库仍需判重；海报由
# “同目录同源视频的附属文件”规则保护，见 PROTECT_SIDECAR_DEFAULT）。
PROTECT_DEFAULT_EXTENSIONS = (
    ".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup", ".smi",
    ".nfo", ".sfv", ".md5", ".sha256",
)
PROTECT_SIDECAR_DEFAULT = True
PROTECT_REASON_LABELS = {
    "extension": u"后缀受保护",
    "directory": u"目录受保护",
    "name": u"文件名命中保护规则",
    "sidecar": u"视频附属文件（同目录同源视频）",
}

# ---------------------------------------------------------------------------
# 硬链接合并 / 套件独立回收站（v0045，docs/MERGE_TRASH_CONTRACT.md）
# ---------------------------------------------------------------------------
# 硬链接合并：默认关闭（不可逆操作），开启后仍需逐组勾选 + 二次确认。
MERGE_ENABLED_DEFAULT = False
MERGE_PLAN_TTL_SECONDS = 300
MERGE_ALREADY_LINKED = "ALREADY_LINKED"
MERGE_RESTORE_COPY = "copy"
# Btrfs 上的 FICLONE ioctl（fs/ioctl.h: _IOW(0x94, 9, int)）；不可用时回退普通复制。
FICLONE_IOCTL = 0x40049409
# 套件独立回收站：放在共享文件夹根下的 # 前缀目录（扫描器会跳过 # 前缀目录）。
TRASH_DIR_NAME = "#duplicate-cleaner-trash"
TRASH_MANIFEST_SUBDIR = "trash"
MERGE_MANIFEST_SUBDIR = "merges"
RECYCLE_MODES = ("share", "package")
RECYCLE_MODE_DEFAULT = "share"
RECYCLE_MODE_LABELS = {
    "share": u"共享文件夹回收站（#recycle）",
    "package": u"套件独立回收站（可整组恢复）",
}

# ---------------------------------------------------------------------------
# 通知系统 / 计划扫描（v0046，docs/NOTIFICATION_SCHEDULE_CONTRACT.md）
# ---------------------------------------------------------------------------
NOTIFY_CHANNELS = ("webhook", "telegram")
# v0060：dsm 渠道已移除；旧配置/旧客户端仍可提交，校验放行但不投递。
NOTIFY_LEGACY_CHANNELS = ("dsm",)
NOTIFY_EVENTS = ("scan_complete", "scan_failed", "subtitle_batch_done",
                 "failure_burst", "freed_threshold",
                 "download_done", "download_failed",
                 "convert_done", "convert_failed")
NOTIFY_EVENT_LABELS = {
    "scan_complete": u"扫描完成",
    "scan_failed": u"扫描失败",
    "subtitle_batch_done": u"字幕批次结束",
    "failure_burst": u"批量失败超阈值",
    "freed_threshold": u"释放空间达阈值",
    "download_done": u"下载完成",
    "download_failed": u"下载失败",
    "convert_done": u"转换完成",
    "convert_failed": u"转换失败",
}
# v0060：DSM 系统通知（synodsmnotify + sysnotify i18n 资源）仅对 Synology 自家套件开放，
# 第三方 SPK 声明该资源会在安装时报 4539「该套件使用 Synology 套件专属的资源」。
# 因此本套件只提供 Webhook / Telegram 两个渠道（见 docs/NOTIFICATION_SCHEDULE_CONTRACT.md）。
NOTIFY_TIMEOUT_DEFAULT = 5
NOTIFY_FAIL_THRESHOLD_DEFAULT = 20
NOTIFY_FREED_THRESHOLD_DEFAULT = 10 * 1024 * 1024 * 1024  # 10 GiB
NOTIFY_QUEUE_MAX = 200

SCHEDULE_RULES_MAX = 10
SCHEDULE_RULE_MAX_LEN = 120
SCHEDULE_MIN_INTERVAL_SEC = 300
SCHEDULE_TICK_SEC = 20
SCHEDULE_STATE_FILE = "scheduler_state.json"
SCHEDULE_WEEKDAY_ALIASES = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
    "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6,
}
SCHEDULE_NOTIFY_STATE_FILE = "notify_state.json"
NOTIFY_WATCH_SEC = 60

# ---------------------------------------------------------------------------
# 相似视频识别增强（v0047，docs/VIDEO_MATCHING_V2_CONTRACT.md）
# ---------------------------------------------------------------------------
# 帧指纹版本：v1=仅全帧 pHash；v2=全帧 + 中心裁剪 pHash + 时间轴偏移对齐。
VIDEO_FINGERPRINT_VERSION = 2
VIDEO_CENTER_CROP_RATIO = 0.8
VIDEO_CONTENT_BLACK_THRESHOLD = 18
VIDEO_CONTENT_MIN_RATIO = 0.5
VIDEO_OFFSET_MAX_SHIFT = 3
VIDEO_OFFSET_MIN_OVERLAP = 0.8
# 置信度分档（按“非保留项与保留项”的最终分数；从高到低匹配）
VIDEO_CONFIDENCE_BANDS = (
    ("same_source", 95),
    ("likely_same", 85),
    ("possible", 0),
)
VIDEO_CONFIDENCE_LABELS = {
    "same_source": u"极可能同源（仅编码/封装不同）",
    "likely_same": u"很可能同源",
    "possible": u"可能相似（建议人工复核）",
}
# 音频指纹（可选）：RMS 包络签名，识别“换配音/无音轨”比视觉更敏感
VIDEO_AUDIO_SIGNATURE_ENABLED_DEFAULT = False
VIDEO_AUDIO_WEIGHT_DEFAULT = 0.2
VIDEO_AUDIO_RATE = 8000
VIDEO_AUDIO_SECONDS = 180
VIDEO_AUDIO_BUCKETS = 120
VIDEO_AUDIO_TIMEOUT_SEC = 120
VIDEO_AUDIO_SIGNATURE_VERSION = 1

# ---------------------------------------------------------------------------
# 字幕 ASR 模块优化（v0048，docs/SUBTITLE_ASR_V2_CONTRACT.md）
# ---------------------------------------------------------------------------
SUBTITLE_FAILURE_CATEGORIES = (
    "audio_extract", "no_speech", "timeout", "unsupported_stream",
    "permission", "network", "provider", "internal", "unknown",
)
SUBTITLE_FAILURE_CATEGORY_LABELS = {
    "audio_extract": u"音频提取失败",
    "no_speech": u"无语音/无字幕内容",
    "timeout": u"超时",
    "unsupported_stream": u"码流/音轨不支持",
    "permission": u"权限异常",
    "network": u"网络异常",
    "provider": u"云端服务错误",
    "internal": u"内部错误",
    "unknown": u"未知错误",
}
# 可自动重试的分类（no_speech/permission/unsupported 不重试，避免无效排队）
SUBTITLE_RETRYABLE_CATEGORIES = ("timeout", "network", "provider", "internal")
SUBTITLE_FAILURE_CODE_CATEGORY = {
    "NO_AUDIO": "audio_extract",
    "AUDIO_TOO_LARGE": "audio_extract",
    "AUDIO_TRACK_NOT_FOUND": "unsupported_stream",
    "NO_SPEECH": "no_speech",
    "NO_DURATION": "unsupported_stream",
    "INVALID_VIDEO": "unsupported_stream",
    "SOURCE_SRT_MISSING": "unsupported_stream",
    "TIMEOUT": "timeout",
    "PROVIDER_TIMEOUT": "timeout",
    "NETWORK_ERROR": "network",
    "PROVIDER_NETWORK_ERROR": "network",
    "HTTP_ERROR": "provider",
    "PROVIDER_HTTP_ERROR": "provider",
    "FFMPEG_UNAVAILABLE": "internal",
    "INTERNAL_ERROR": "internal",
    "PERMISSION_DENIED": "permission",
    "SUBTITLE_DISABLED": "internal",
    "CLOUD_CONFIRM_REQUIRED": "internal",
}
SUBTITLE_AUTO_RETRY_MAX_DEFAULT = 1
SUBTITLE_AUTO_RETRY_MAX_LIMIT = 3
SUBTITLE_FAILURE_LIST_LIMIT = 500
SUBTITLE_AUDIO_TRACK_MAX_INDEX = 31
SUBTITLE_AUDIO_TRACK_HEADER = 0
SUBTITLE_WATCH_INTERVAL_DEFAULT = 300
SUBTITLE_WATCH_MIN_INTERVAL = 60
SUBTITLE_WATCH_STATE_FILE = "subtitle_watch_state.json"
SUBTITLE_WATCH_STATE_MAX = 5000
SUBTITLE_PRIORITY_MANUAL_TOP = 1000
SUBTITLE_ETA_SAMPLE_LIMIT = 20
# v0050：批量取消/强制删除（异步持久化，避免请求超时与 worker 抢跑）
SUBTITLE_CANCEL_WAIT_SEC = 2.0
SUBTITLE_DELETE_WAIT_SEC = 3600
SUBTITLE_CANCEL_PERSIST_BATCH = 100
SUBTITLE_CANCEL_PENDING_FILE = "pending_cancel.json"

# ---------------------------------------------------------------------------
# 内容相似度模式常量（docs/SIMILARITY_CONTRACT.md）
# ---------------------------------------------------------------------------
DEFAULT_SIMILARITY_EXTENSIONS = (
    ".txt", ".md", ".markdown", ".csv", ".json", ".xml", ".html", ".htm", ".log",
    ".pdf", ".docx", ".odt",
    ".png", ".jpg", ".jpeg", ".webp",
)

# 无论 allow_binary 如何，这些压缩包/镜像/可执行/媒体类别永远只做精准哈希。
SIMILARITY_BINARY_EXTENSIONS = frozenset([
    ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".zst", ".tgz",
    ".iso", ".img", ".dmg", ".msi", ".pkg", ".spk", ".deb", ".rpm", ".cab",
    ".exe", ".dll", ".so", ".dylib", ".com", ".scr", ".apk", ".jar", ".war",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".mpg",
    ".mpeg", ".3gp", ".ts", ".rmvb",
    ".mp3", ".flac", ".aac", ".m4a", ".wav", ".ogg", ".wma", ".ape", ".opus",
    ".ttf", ".otf", ".woff", ".woff2", ".psd", ".ai",
])

SIMILARITY_CACHE_FILENAME = "feature_cache.json"
SIMILARITY_CACHE_MAX_ENTRIES = 50000
SIMILARITY_SIGNATURE_SIZE = 64
SIMILARITY_MINHASH_BANDS = 16
SIMILARITY_MINHASH_ROWS = 4
SIMILARITY_MAX_SHINGLES = 50000
SIMILARITY_CHUNK_BYTES = 1024
SIMILARITY_TEXT_EXTENSIONS = frozenset([
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".html", ".htm",
    ".log", ".yaml", ".yml", ".ini", ".conf", ".cfg", ".py", ".js", ".css",
    ".sql", ".sh", ".bat", ".ps1", ".c", ".h", ".cpp", ".java", ".go", ".rs",
    ".rb", ".php", ".lua", ".toml", ".properties", ".srt", ".nfo", ".env",
])
SIMILARITY_DOCUMENT_EXTENSIONS = frozenset([".pdf", ".docx", ".odt"])
SIMILARITY_IMAGE_EXTENSIONS = frozenset([".png", ".jpg", ".jpeg", ".webp"])

# ---------------------------------------------------------------------------
# 视频视觉相似度常量（docs/VIDEO_CONTRACT.md）
# ---------------------------------------------------------------------------
DEFAULT_VIDEO_EXTENSIONS = (
    ".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv", ".webm", ".m4v",
    ".ts", ".mpg", ".mpeg",
)
VIDEO_ALGO_VERSION = "video-v2"
VIDEO_CACHE_FILENAME = "video_cache.sqlite3"
VIDEO_CACHE_MAX_ENTRIES = 20000
VIDEO_FRAME_SIZE = 32
VIDEO_FRAME_BYTES = 1024
# 删除安全：视频内容快速校验哈希（size + head/tail 64KB，SHA256）
VIDEO_CONTENT_QUICK_HASH_ALGO = "sha256"
VIDEO_CONTENT_QUICK_HASH_SAMPLE_KB = 64
# 抽帧批处理：每个 ffmpeg 进程最多顺序抽取 2-4 帧（失败回退逐帧）
VIDEO_BATCH_FRAMES = 4
VIDEO_MIN_SAMPLE_FRAMES = 5
VIDEO_MAX_SAMPLE_FRAMES = 100
VIDEO_DEFAULT_SAMPLE_FRAMES = 20
VIDEO_DEFAULT_MAX_INTERVAL = 300
VIDEO_DEFAULT_THRESHOLD = 90
# 硬解模式：auto=按检测能力自动；off=纯软件；其余为显式 -hwaccel 名称。
# 显式模式若不在 ffmpeg -hwaccels 列表，运行时回退 none（软件解码）。
VIDEO_HWACCEL_MODES = ("auto", "off", "vaapi", "qsv", "nvdec", "videotoolbox")
VIDEO_HWACCEL_EXPLICIT = ("vaapi", "qsv", "nvdec", "videotoolbox")
VIDEO_MIN_COVERAGE = 0.6
VIDEO_DURATION_RATIO_MIN = 0.7
VIDEO_DURATION_RATIO_MAX = 1.4
VIDEO_DEFAULT_MAX_FILE_MB = 8192
VIDEO_DEFAULT_TIMEOUT_SEC = 180

# 可选 ASR 语音辅助（外部命令，默认关闭；不内置模型、不联网）
ASR_ALGO_VERSION = "asr-v1"
ASR_AUDIO_RATE = 16000
ASR_DEFAULT_WEIGHT = 0.15
ASR_DEFAULT_TIMEOUT_SEC = 300
ASR_DEFAULT_MAX_SEC = 600
ASR_MIN_TEXT_CHARS = 8

# 短视频：双方时长都 <= 180s 时放宽时长比例 0.5..2.0
SHORT_VIDEO_MAX_SEC = 180.0
SHORT_VIDEO_RATIO_MIN = 0.5
SHORT_VIDEO_RATIO_MAX = 2.0

# ---------------------------------------------------------------------------
# 云端字幕目录批量（docs/SUBTITLE_BATCH_CONTRACT.md）
# ---------------------------------------------------------------------------
# 已完成任务保留上限（设置 subtitle_job_limit 的缺省值）；LRU 只删任务目录，
# 绝不删除写回视频旁的字幕文件。
SUBTITLE_JOB_LIMIT_DEFAULT = 200
# v0066：字幕页「任务」标签可直接调整保留上限；范围与设置校验共用同一组常量。
SUBTITLE_JOB_LIMIT_MIN = 20
SUBTITLE_JOB_LIMIT_MAX = 1000
# v0069：字幕任务「一键清空已完成/失败」单次上限（只删记录与任务目录，
# 绝不删除写回视频旁的字幕文件）。
SUBTITLE_CLEAR_MAX = 500
# v0034/v0037：字幕任务并发上限/缺省值。默认 1 = 保持历史串行行为；设置
# subtitle_concurrency 可在 1..4 调整，保存设置后立即生效（动态调整 worker，无需重启）。
SUBTITLE_CONCURRENCY_MAX = 4
SUBTITLE_DEFAULT_CONCURRENCY = 1
# 单次批量提交路径上限；超出拒绝并提示分批（组内每批仍按此上限拆分）。
SUBTITLE_BATCH_MAX_ITEMS = 500
# 单次“批次组”提交路径上限（v0032：一次提交自动拆成多个 <=500 的批次）。
SUBTITLE_BATCH_GROUP_MAX_ITEMS = 20000
# 单次目录枚举返回上限；超出截断并置 truncated=true。
SUBTITLE_ENUMERATE_MAX_ITEMS = 20000
# 已完成批次组保留数量（v0032：组内任务不参与单任务 LRU，按组整体清理）。
SUBTITLE_BATCH_GROUP_LIMIT = 20
# 允许写回视频同目录的字幕后缀（只写 srt，vtt 仅留在任务目录供下载）。
SUBTITLE_ALONGSIDE_EXT = ".srt"
SUBTITLE_OUTPUT_MODES = ("alongside_video", "download_only")
SUBTITLE_DEFAULT_OUTPUT_MODE = "alongside_video"
# v0036：译文输出组合（both=译文+双语，默认；target_only=只写译文；
# bilingual_only=只写双语）。任务目录始终保留 original.srt（补翻译源文本），
# 视频同目录已有文件从不覆盖；修改设置不删除已写出的旧文件。
SUBTITLE_TRANSLATE_OUTPUTS = ("both", "target_only", "bilingual_only")
SUBTITLE_DEFAULT_TRANSLATE_OUTPUTS = "both"
# 音频来源（v0032）：nas=本机解码抽 16k 单声道 mp3（默认，只上传音频）；
# server=NAS 只做流复制抽音轨（不解码，速度快），由 ASR 服务器解码转音频，
# 仍然只上传音频（不上传视频），体积取决于原音轨码率。
SUBTITLE_AUDIO_SOURCES = ("nas", "server")
SUBTITLE_DEFAULT_AUDIO_SOURCE = "nas"
# server 模式单段上传上限（ASR 服务 800MB 限制留余量）；超限继续对半切。
SUBTITLE_SERVER_UPLOAD_MAX_MB = 780

# ---------------------------------------------------------------------------
# 下载中心（v0051，docs/DOWNLOAD_CONTRACT.md）
# ---------------------------------------------------------------------------
# 任务级并发（同时下载几个视频）：默认 2、上限 4。NAS 磁盘 IO 已被字幕/索引
# 占用，再高只会互相拖慢（真机实测 dm-cache 已接近饱和）。
DOWNLOAD_CONCURRENCY_MAX = 4
DOWNLOAD_DEFAULT_CONCURRENCY = 2
# 单任务内并发拉取分片数（HLS）：默认 4、上限 16。
DOWNLOAD_SEGMENT_CONCURRENCY_MAX = 16
DOWNLOAD_DEFAULT_SEGMENT_CONCURRENCY = 4
# 分片/直链请求失败重试次数与指数退避（基础 1s，上限 30s）。
DOWNLOAD_RETRY_MAX = 10
DOWNLOAD_DEFAULT_RETRY = 3
DOWNLOAD_RETRY_BACKOFF_SEC = 1.0
DOWNLOAD_RETRY_BACKOFF_MAX_SEC = 30.0
# 单次 HTTP 请求超时（连接 + 读取），秒。
DOWNLOAD_TIMEOUT_MIN_SEC = 5
DOWNLOAD_TIMEOUT_MAX_SEC = 300
DOWNLOAD_DEFAULT_TIMEOUT_SEC = 30
# 全局限速（KB/s，0 = 不限）；按运行中的任务均分，避免单个任务吃满带宽。
DOWNLOAD_RATE_LIMIT_MAX_KBPS = 1048576
# 任务数量上限（排队 + 执行 + 暂停；已完成任务单独按 job_limit 清理）。
DOWNLOAD_JOB_LIMIT_MIN = 10
DOWNLOAD_JOB_LIMIT_MAX = 5000
DOWNLOAD_JOB_LIMIT_DEFAULT = 500
# 落盘前要求的最小剩余空间（GB）；不足直接拒绝，避免写满卷。
DOWNLOAD_MIN_FREE_GB_MAX = 102400
DOWNLOAD_MIN_FREE_GB_DEFAULT = 20
# 单次提交 URL 条数上限（批量）。
DOWNLOAD_BATCH_MAX_ITEMS = 200
# 产物最小体积：小于此值视为失败（0 字节/错误页不落盘成"视频"）。
DOWNLOAD_MIN_FILE_BYTES = 1024
# 临时后缀：直链分片/合并产物先写 *.dcpart，完成后 os.replace 改名（跨卷不搬移）。
DOWNLOAD_PART_EXT = ".dcpart"
DOWNLOAD_OUTPUT_EXT = ".mp4"
# 合并后用 ffprobe（这里的 ffmpeg -i 探测）校验时长；偏差超过容差只告警。
DOWNLOAD_VERIFY_TOLERANCE_DEFAULT = 5
# 输出子目录策略：none=平铺；site/date/site_date 固定组合；custom=用户模板。
DOWNLOAD_SUBDIR_MODES = ("none", "site", "date", "site_date", "custom")
DOWNLOAD_SUBDIR_DEFAULT = "none"
DOWNLOAD_SUBDIR_TEMPLATE_MAX = 200
DOWNLOAD_SUBDIR_TEMPLATE_DEFAULT = "{site}/{date}"
# 空 UA 常被直接 403；给一个浏览器 UA 兜底（可被设置覆盖）。
DOWNLOAD_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
# 只允许 http/https（file:// / ftp:// / data: 一律拒绝）。
DOWNLOAD_SCHEMES = ("http", "https")
# 进度落库的最小间隔（秒）：不按分片写 SQLite，避免写放大。
DOWNLOAD_PROGRESS_FLUSH_SEC = 2.0
# 分片下载完成后，合并前的临时目录名前缀（位于输出目录内，保证同卷 rename）。
DOWNLOAD_TEMP_PREFIX = ".dc-download-"
# 任务详情里保留的分片明细条数上限（大播放列表只留尾部，避免 JSON 膨胀）。
DOWNLOAD_SEGMENT_DETAIL_LIMIT = 500
# v0052：播放网页解析（docs/DOWNLOAD_CONTRACT.md §14）
# 解析页面时抓取的最大字节数（超过按前 4MB 提取，足够覆盖内联配置）。
DOWNLOAD_PAGE_MAX_BYTES = 4 * 1024 * 1024
# v0064：文本类请求（网页 / 播放列表 / RSS）主动声明 gzip。
# 实测有站点对 `Accept-Encoding: identity` 的请求也返回压缩正文却不带
# `Content-Encoding`，导致解析到的是乱码；按 gzip 协商 + 解压才稳定。
DOWNLOAD_TEXT_ACCEPT_ENCODING = "gzip, deflate"
# 从 curl 命令解析出的 Cookie/Referer 只在服务端暂存，供随后的下载任务使用。
# 单次解析的有效期与最多保留条数（避免长期留存登录态）。
DOWNLOAD_PARSE_SESSION_TTL_SEC = 900
DOWNLOAD_PARSE_SESSION_MAX = 32
# 解析结果里最多校验前 N 个 m3u8 候选是否真的是播放列表（每条约 5s 超时）。
DOWNLOAD_PARSE_VALIDATE_MAX = 5
# 单次解析返回的候选上限（页面里常有重复/无关地址）。
DOWNLOAD_PARSE_CANDIDATE_LIMIT = 50
# ---------------------------------------------------------------------------
# v0053 下载增强（docs/DOWNLOAD_CONTRACT.md §15）
# ---------------------------------------------------------------------------
# 下载前去重：目标文件已存在（且体积一致/未知）时直接跳过，不再重复下载。
DOWNLOAD_SKIP_EXISTING_DEFAULT = True
# 任务级自动重试：只对网络类错误生效（HTTP 5xx/429/超时、分片失败、内部竞态）。
# v0067：退避改为指数递增（一次比一次长）：
#   delay(n) = min(cap, base * factor^(n-1)) * (1 + 0..jitter)
# 默认 60s → 180s → 540s → 1620s → 1800s（cap），最多 5 次。
DOWNLOAD_AUTO_RETRY_DEFAULT = True
DOWNLOAD_AUTO_RETRY_MAX_DEFAULT = 5
DOWNLOAD_AUTO_RETRY_MAX_LIMIT = 10
DOWNLOAD_AUTO_RETRY_BASE_SEC = 60
DOWNLOAD_AUTO_RETRY_FACTOR = 3
DOWNLOAD_AUTO_RETRY_CAP_SEC = 1800
DOWNLOAD_AUTO_RETRY_JITTER = 0.2
DOWNLOAD_AUTO_RETRY_BASE_MIN_SEC = 10
DOWNLOAD_AUTO_RETRY_BASE_MAX_SEC = 600
DOWNLOAD_AUTO_RETRY_FACTOR_MIN = 2
DOWNLOAD_AUTO_RETRY_FACTOR_MAX = 5
DOWNLOAD_AUTO_RETRY_CAP_MIN_SEC = 60
DOWNLOAD_AUTO_RETRY_CAP_MAX_SEC = 7200
# v0067：任务级可重试的 HTTP 状态（4xx 里只有这些值得重试）。
DOWNLOAD_RETRYABLE_HTTP_STATUS = frozenset([
    408, 425, 429, 500, 502, 503, 504, 507, 509,
    520, 521, 522, 523, 524, 525, 526, 527, 598, 599,
])
# 分时限速：低谷时段用另一档限速（0=不限），窗口可跨零点。
DOWNLOAD_OFFPEAK_ENABLED_DEFAULT = False
DOWNLOAD_OFFPEAK_START_DEFAULT = "01:00"
DOWNLOAD_OFFPEAK_END_DEFAULT = "08:00"
DOWNLOAD_OFFPEAK_RATE_LIMIT_DEFAULT = 0
# 输出文件名模板（子目录模板见 DOWNLOAD_SUBDIR_TEMPLATE_*）。
DOWNLOAD_NAME_TEMPLATE_DEFAULT = "{title}"
DOWNLOAD_NAME_TEMPLATE_MAX = 200
DOWNLOAD_NAME_TEMPLATE_TOKENS = ("title", "site", "date", "yyyy", "mm", "dd",
                                 "height", "season", "episode", "ext")
# 批量操作范围上限与任务优先级上限。
DOWNLOAD_BULK_MAX = 500
DOWNLOAD_PRIORITY_MAX = 100
# 页面解析缓存（同一 URL 短时间重复解析不重复抓取）。
DOWNLOAD_PARSE_CACHE_TTL_SEC = 600
DOWNLOAD_PARSE_CACHE_MAX = 32
# 解析时最多跟随的 iframe 数（只抓一层，避免递归爆炸）。
DOWNLOAD_PARSE_IFRAME_MAX = 3

# ---------------------------------------------------------------------------
# 格式转换（v0056，docs/CONVERT_CONTRACT.md）
# ---------------------------------------------------------------------------
# 任务级并发（同时转几个）：默认 1。NAS 无独显、磁盘 IO 又常被字幕占用，
# 转码并发 >1 只会互相拖慢（真机 IO 已接近饱和）。
CONVERT_CONCURRENCY_MAX = 2
CONVERT_DEFAULT_CONCURRENCY = 1
# 任务数量上限（排队 + 执行；已完成按 job_limit 清理）。
CONVERT_JOB_LIMIT_MIN = 10
CONVERT_JOB_LIMIT_MAX = 5000
# v0062：默认提到 2000（= 目录枚举上限），配合前端自动分批，整目录可一次提完。
CONVERT_JOB_LIMIT_DEFAULT = 2000
# 落盘前要求的最小剩余空间（GB）。
CONVERT_MIN_FREE_GB_MAX = 102400
CONVERT_MIN_FREE_GB_DEFAULT = 20
# 单次提交文件数上限（批量）。
CONVERT_BATCH_MAX_ITEMS = 200
# 目录枚举上限（防止误选 20 万文件的根目录）。
CONVERT_ENUMERATE_MAX_ITEMS = 2000
# 产物最小体积：小于此值视为失败（0 字节不落盘成"视频"）。
CONVERT_MIN_OUTPUT_BYTES = 1024
# 临时后缀：先写 <目标>.dcpart，校验通过后 os.replace 原子改名。
CONVERT_PART_EXT = ".dcpart"
# 输出位置：alongside=源文件同目录（默认）；fixed=设置里的固定目录；
# subdir=固定目录下的子目录（名称取 convert_output_subdir）。
CONVERT_OUTPUT_MODES = ("alongside", "fixed", "subdir")
CONVERT_OUTPUT_MODE_DEFAULT = "alongside"
CONVERT_SUBDIR_DEFAULT = "converted"
CONVERT_SUBDIR_MAX = 60
# 同名产物策略：
#   trash=覆盖，旧的同名产物先移入套件回收站（v0061 默认，省空间且可恢复）；
#   rename=自动加序号（v0056–0060 的默认）；
#   skip=跳过不转换；
#   overwrite=直接覆盖（旧产物不再可恢复，必须用户显式选择）。
# 源文件与产物同路径（同目录同格式）时一律强制加序号，任何策略都不覆盖源文件。
CONVERT_OVERWRITE_MODES = ("trash", "rename", "skip", "overwrite")
CONVERT_OVERWRITE_DEFAULT = "trash"
# v0061：转换成功后默认删除源文件（避免同一份内容存两份）。
# convert_keep_source 降级为兼容键——接受提交但不生效。
CONVERT_DELETE_SOURCE_DEFAULT = True
# 目录枚举默认后缀 = video_extensions ∪ 本表音频后缀；可在转换页按需勾选子集。
CONVERT_SOURCE_EXTENSIONS_MAX = 40
# 质量三档 → 各编码器 CRF/量化参数（见 convert.py 的 _QUALITY_ARGS）。
CONVERT_QUALITIES = ("high", "standard", "small")
CONVERT_QUALITY_DEFAULT = "standard"
CONVERT_AUDIO_QUALITY_KBPS = {"high": 256, "standard": 192, "small": 128}
# x264/x265 速度档（VP9/MPEG-4 忽略）。
CONVERT_SPEEDS = ("ultrafast", "superfast", "veryfast", "faster", "medium")
CONVERT_SPEED_DEFAULT = "veryfast"
# 分辨率上限：0=保持原样；只缩小不放大。
CONVERT_MAX_RESOLUTIONS = (0, 2160, 1080, 720, 480)
CONVERT_MAX_RESOLUTION_DEFAULT = 0
# 音频码率（提取/转码；无损预设忽略）。
CONVERT_AUDIO_BITRATE_MIN_KBPS = 32
CONVERT_AUDIO_BITRATE_MAX_KBPS = 512
CONVERT_AUDIO_BITRATE_DEFAULT = 192
# 输出文件名模板：{name} {preset} {date}（扩展名由预设决定，模板里不写）。
CONVERT_NAME_TEMPLATE_DEFAULT = "{name}"
# ---------------------------------------------------------------------------
# v0065 硬件编解码（docs/CONVERT_CONTRACT.md §14）
# ---------------------------------------------------------------------------
# 设备节点（DS920+ 等：/dev/dri/renderD128）；card0 只作为最后兜底。
VAAPI_DEVICE_CANDIDATES = ("/dev/dri/renderD128", "/dev/dri/card0")
# 随包 libva/驱动在 target/lib/vaapi，由 DUP_FFMPEG_PATH 推导；这里是系统里
# 已有的兜底驱动目录（只放驱动，不放库目录——库目录里有旧 libc 会顶掉 glibc）。
VAAPI_FALLBACK_DRIVER_DIRS = (
    "/volume1/@appstore/CodecPack/pack/lib/libva/dri",
    "/volume1/@appstore/EmbyServer/lib/dri",
    "/var/packages/CodecPack/target/lib/libva/dri",
)
# VAAPI 用 CQP 量化参数（不是 CRF）：数值越小画质越好、体积越大。
VAAPI_QP = {
    "h264": {"high": 20, "standard": 24, "small": 28},
    "hevc": {"high": 22, "standard": 26, "small": 30},
}
# 硬件加速开关（auto=有可用 VAAPI 就用；off=只用 CPU）。
CONVERT_HWACCEL_MODES = ("auto", "off")
CONVERT_HWACCEL_DEFAULT = "auto"
CONVERT_NAME_TEMPLATE_MAX = 200
CONVERT_NAME_TEMPLATE_TOKENS = ("name", "preset", "date")
# 进度落库最小间隔（秒）：不逐帧写 SQLite。
CONVERT_PROGRESS_FLUSH_SEC = 2.0
# 只做封装/探测的超时（秒）；转码另按源时长 × 系数计算。
CONVERT_PROBE_TIMEOUT_SEC = 30
CONVERT_TIMEOUT_MIN_SEC = 600
CONVERT_TIMEOUT_FACTOR_COPY = 1.0
CONVERT_TIMEOUT_FACTOR_TRANSCODE = 8.0
# 产物时长校验容差（秒）；超出只告警，不判失败（部分容器时间戳有偏移）。
CONVERT_VERIFY_TOLERANCE_SEC = 5
# 仅空闲时段执行（跨零点窗口）；窗口外排队等待，不自动开跑。
CONVERT_OFFPEAK_ENABLED_DEFAULT = False
CONVERT_OFFPEAK_START_DEFAULT = "01:00"
CONVERT_OFFPEAK_END_DEFAULT = "07:00"
# 音频源扩展名（目录枚举用；视频源沿用 video_extensions 设置）。
CONVERT_AUDIO_EXTENSIONS = (
    ".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".oga", ".opus",
    ".wma", ".ape", ".mka", ".ac3", ".dts", ".aiff", ".amr",
)
# 默认预设（mp4/h264 兼容性最好）；预设表见 convert.PRESETS。
CONVERT_PRESET_DEFAULT = "mp4_h264"
# 体积预估：按「源码率 × 目标相对系数」粗估，仅用于提示，不作为闸门。
CONVERT_ESTIMATE_MIN_RATIO = 0.25
CONVERT_ESTIMATE_MAX_RATIO = 3.0

# --- v0059 音视频合成（拼接 + 混流；docs/AV_MERGE_CONTRACT.md）-------------
AVMERGE_CONCURRENCY_DEFAULT = 1
AVMERGE_CONCURRENCY_MAX = 2
AVMERGE_JOB_LIMIT_DEFAULT = 200
AVMERGE_MIN_FREE_GB_DEFAULT = 1
AVMERGE_OUTPUT_MODES = ("alongside", "fixed", "subdir")
AVMERGE_OUTPUT_MODE_DEFAULT = "alongside"
AVMERGE_CONTAINERS = ("mp4", "mkv")
AVMERGE_CONTAINER_DEFAULT = "mp4"
AVMERGE_MODES = ("auto", "copy", "encode")
AVMERGE_MODE_DEFAULT = "auto"
AVMERGE_OVERWRITE_MODES = ("rename", "skip", "overwrite")
AVMERGE_OVERWRITE_DEFAULT = "rename"
AVMERGE_MAX_RESOLUTIONS = (0, 2160, 1080, 720, 480)
AVMERGE_MAX_RESOLUTION_DEFAULT = 0
AVMERGE_QUALITIES = ("high", "standard", "small")
AVMERGE_QUALITY_DEFAULT = "standard"
AVMERGE_CRF = {"high": 18, "standard": 20, "small": 24}
AVMERGE_AUDIO_KBPS = {"high": 256, "standard": 192, "small": 128}
AVMERGE_NAME_TEMPLATE_DEFAULT = "{name}_merged"
AVMERGE_NAME_TEMPLATE_MAX = 200
AVMERGE_NAME_TEMPLATE_TOKENS = ("name", "date")
AVMERGE_SUBDIR_DEFAULT = "merged"
AVMERGE_SUBDIR_MAX = 60
AVMERGE_PROGRESS_FLUSH_SEC = 2.0
AVMERGE_PROBE_TIMEOUT_SEC = 30
AVMERGE_TIMEOUT_MIN_SEC = 600
AVMERGE_TIMEOUT_FACTOR_COPY = 1.0
AVMERGE_TIMEOUT_FACTOR_TRANSCODE = 8.0
AVMERGE_VERIFY_TOLERANCE_SEC = 5
AVMERGE_MIN_OUTPUT_BYTES = 1024
AVMERGE_ENUMERATE_MAX_ITEMS = 2000
AVMERGE_VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".mov", ".m4v", ".avi", ".ts", ".webm", ".flv", ".wmv",
    ".mpg", ".mpeg")
AVMERGE_AUDIO_EXTENSIONS = (
    ".m4a", ".aac", ".mp3", ".flac", ".wav", ".ogg", ".opus", ".ac3",
    ".eac3", ".dts", ".mka", ".wma", ".alac")
AVMERGE_MP4_VIDEO_CODECS = ("h264", "hevc", "av1", "mpeg4")
AVMERGE_MP4_AUDIO_CODECS = ("aac", "mp3", "ac3", "eac3", "alac")
AVMERGE_VIDEO_ENCODERS = {"h264": "libx264", "hevc": "libx265"}
AVMERGE_DEFAULT_VIDEO_ENCODER = "libx264"

# --- v0071 整站后台采集（crawls.CatalogCrawlService）-----------------------
# 默认不限页数、不限条数，只留防死循环的安全阈值：触发即停止并在进度里记
# stopped_by="safety_cap"。实测每分类 11 页以上、全站约 9000 条，阈值必须远高于
# v0070 同步解析的 50 页 / 200 条上限。
CRAWL_SAFETY_MAX_PAGES = 300              # 单个分类最多翻多少页
CRAWL_SAFETY_MAX_ITEMS = 30000            # 单个任务最多采多少条
CRAWL_SAFETY_MAX_CATEGORIES = 200         # 单个任务最多跟多少个分类
# 页与页之间的随机抖动间隔（秒）：整站串行、一次只发一个请求。
CRAWL_PAGE_DELAY_MIN_SEC = 1.5
CRAWL_PAGE_DELAY_MAX_SEC = 3.0
# 逐条取真实媒体地址（详情页 -> 播放页）的间隔，比翻页更密。
CRAWL_ITEM_DELAY_MIN_SEC = 0.4
CRAWL_ITEM_DELAY_MAX_SEC = 1.0
# 页面抓取尝试次数与退避基数（第 n 次失败后 sleep CRAWL_RETRY_BASE_SEC * n）。
CRAWL_PAGE_ATTEMPTS = 3
CRAWL_PLAY_ATTEMPTS = 2
CRAWL_RETRY_BASE_SEC = 1.5
# 入口壳 -> 真入口最多跳几层（根地址是个 1.5KB 的壳，真入口在内联 JS 数组里）。
CRAWL_ENTRANCE_MAX_HOPS = 3
CRAWL_RESOLVE_DEFAULT = True              # 默认逐条取真实媒体地址
CRAWL_SCOPE_DEFAULT = "site"
CRAWL_SCOPES = ("site", "category")
CRAWL_JOB_LIMIT_DEFAULT = 50
CRAWL_PROGRESS_FLUSH_SEC = 1.0
CRAWL_ITEMS_PAGE_SIZE_DEFAULT = 50
CRAWL_ITEMS_PAGE_SIZE_MAX = 100
CRAWL_MAX_URL_LEN = 2048
# 中/非 ASCII 路径必须 percent-encode 后才能交给 urllib 请求（不编码会抛
# UnicodeEncodeError）：见 crawls._encode_url 的 quote(path, safe=CRAWL_URL_QUOTE_SAFE)。
CRAWL_URL_QUOTE_SAFE = "/-_~.@"
CRAWL_GROUP_PREFIX_MAX = 60
CRAWL_IMPORT_MAX_CATEGORIES = 200
# v0072：节流与重试能在下载页上按任务填（create 载荷里的 page_delay_min/max、
# item_delay_min/max、retry、play_retry）。本文件只定**硬边界**：界面上填超范围
# 一律 clamp 到这里，非数字 / 负数当没填——参数填错绝不该让任务起不来。
# 留空 / null 就沿用上面那套生效值（settings 的 crawl_* 键 → 本文件默认）。
CRAWL_DELAY_MIN_SEC_FLOOR = 0.0           # 页间隔 / 逐条间隔可填的秒数下限
CRAWL_DELAY_MAX_SEC_CEIL = 60.0           # 页间隔 / 逐条间隔可填的秒数上限
CRAWL_ATTEMPTS_MIN = 1                    # 页面 / 播放页抓取尝试次数下限
CRAWL_ATTEMPTS_MAX = 5                    # 同上，上限

# 系统 / 隐藏目录名：任何一层路径出现都必须拒绝（回收站目标除外）。
SYSTEM_DIR_NAMES = frozenset([
    "@eaDir", "@tmp", "@appstore", "@docker", "@synologydrive", "@database",
    "@surveillance", "@guest", "@log", "@download", "@ups", "@mailplus", "@S2S",
    "@autoupdate", "@iSCSI", "@smallfiles", "@sharebin", "@appdata", "@webapi",
    "@spool", "@sync", "@cloudstation", "@server", "@pgsql", "@mariadb", "@mysql",
    "@synocore", "@user", "@sys", "@web", "@nfs", "@samba", "@recycle",
    "@thumbnails", "@photos", "@tmpfiles", "@index", "@search", "@convert",
    "#recycle", "#snapshot", "#surveillance", "#usb", "#video", "#music",
    "#photo", "#download", "#home", "#homes", "#docker", "#recyclebin",
    ".SynoFSFolder", ".synofolder", "lost+found",
    # Windows/常见系统文件（扫描时同样视为系统文件，永久跳过）
    "Thumbs.db", "thumbs.db", "ehthumbs.db", "desktop.ini", "Desktop.ini",
    "iconcache.db", "IconCache.db", "$RECYCLE.BIN", "System Volume Information",
])
SYSTEM_NAME_PREFIXES = ("@", "#")

# POSIX 系统目录（绝对前缀），任何情况下都不允许浏览/扫描/删除。
POSIX_BLOCKED_PREFIXES = (
    "/etc", "/usr", "/var", "/root", "/bin", "/sbin", "/lib", "/lib64",
    "/boot", "/proc", "/sys", "/dev", "/opt", "/tmp", "/run", "/srv",
    "/mnt", "/media", "/home", "/snap", "/lost+found",
)

# Windows 系统目录（小写、规范化后比较），仅用于开发/测试环境的额外防线。
WINDOWS_BLOCKED_PREFIXES = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "c:\\$recycle.bin", "c:\\system volume information",
    "c:\\recovery", "c:\\boot", "c:\\perflogs",
)

VOLUME_ROOT_RE = re.compile(r"^/volume(?:usb)?\d+$", re.IGNORECASE)
VOLUME_RE = re.compile(r"^/volume(?:usb)?\d+(?:/|$)", re.IGNORECASE)
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SAFE_LOG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(?:log|jsonl|csv|txt)$")
SCAN_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
PLAN_ID_RE = re.compile(r"^plan-[A-Za-z0-9._-]{6,80}$")
JOB_ID_RE = re.compile(r"^del-[A-Za-z0-9._-]{6,80}$")
SUBTITLE_BATCH_ID_RE = re.compile(r"^bat-[A-Za-z0-9._-]{6,80}$")
SUBTITLE_BATCH_GROUP_ID_RE = re.compile(r"^grp-[A-Za-z0-9._-]{6,80}$")
# v0051 下载中心任务 / 批量组 ID
DOWNLOAD_JOB_ID_RE = re.compile(r"^dl-[A-Za-z0-9._-]{6,80}$")
DOWNLOAD_GROUP_ID_RE = re.compile(r"^dg-[A-Za-z0-9._-]{6,80}$")
# v0056 格式转换任务 ID
CONVERT_JOB_ID_RE = re.compile(r"^cv-[A-Za-z0-9._-]{6,80}$")
# v0059 音视频合成任务 ID
AVMERGE_JOB_ID_RE = re.compile(r"^am-[A-Za-z0-9._-]{6,80}$")


def secure_permissions(path, mode=SECURE_FILE_MODE):
    """把敏感文件权限收紧为 600（失败不阻断；Windows 只支持只读位）。"""
    if not path:
        return False
    try:
        if os.path.exists(path):
            os.chmod(path, mode)
            return True
    except OSError:
        pass
    return False


def ensure_private_dir(path):
    """创建仅属主可访问的私有目录（备份目录等）。"""
    if not path:
        return False
    try:
        os.makedirs(path, exist_ok=True)
        os.chmod(path, SECURE_DIR_MODE)
        return True
    except OSError:
        return False


def default_web_dir():
    """默认静态资源目录：<repo>/src/web（app.py 位于 <repo>/src/backend）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, os.pardir, os.pardir, "web"))


class RuntimeConfig(object):
    """进程级运行配置。dev 模式只能由环境变量 / 显式参数开启。"""

    def __init__(self, data_dir=None, web_dir=None, dev_mode=None, dev_roots=None,
                 dev_password=None, tls_cert=None, tls_key=None, host=None,
                 port=None, environ=None, admin_users=None):
        env = os.environ if environ is None else environ
        self.data_dir = os.path.abspath(
            data_dir or env.get("DUP_DATA_DIR") or os.path.join(os.getcwd(), "data"))
        self.web_dir = os.path.abspath(web_dir or default_web_dir())

        if dev_mode is None:
            dev_mode = str(env.get("DUP_CLEANER_DEV", "")).strip().lower() in (
                "1", "true", "yes", "on")
        self.dev_mode = bool(dev_mode)

        if dev_roots is None:
            raw = env.get("DUP_DEV_ROOTS", "") or ""
            dev_roots = [p for p in raw.split(";") if p.strip()]
        roots = []
        for item in dev_roots or []:
            item = str(item).strip()
            if not item:
                continue
            roots.append(os.path.abspath(os.path.expanduser(item)))
        self.dev_roots = roots

        if dev_password is None:
            dev_password = env.get("DUP_DEV_PASSWORD") or "admin"
        self.dev_password = dev_password

        if admin_users is None:
            raw_admin = env.get("DUP_ADMIN_USERS", "") or ""
            admin_users = [item.strip() for item in raw_admin.split(",") if item.strip()]
        self.admin_users = [str(item) for item in admin_users]

        self.ffmpeg_path = env.get("DUP_FFMPEG_PATH") or None

        self.tls_cert = tls_cert or None
        self.tls_key = tls_key or None
        # TLS 证书/私钥在加载时收紧权限（私钥绝不允许组/其他用户可读）。
        secure_permissions(self.tls_cert)
        secure_permissions(self.tls_key)
        self.host = host or DEFAULT_HOST
        self.port = int(port if port is not None else DEFAULT_PORT)

    @property
    def tls_enabled(self):
        return bool(self.tls_cert and self.tls_key)

    @property
    def scheme(self):
        return "https" if self.tls_enabled else "http"

    def __repr__(self):
        return "RuntimeConfig(data_dir=%r, web_dir=%r, dev_mode=%r, dev_roots=%r)" % (
            self.data_dir, self.web_dir, self.dev_mode, self.dev_roots)


def is_dev_mode(environ=None):
    env = os.environ if environ is None else environ
    return str(env.get("DUP_CLEANER_DEV", "")).strip().lower() in (
        "1", "true", "yes", "on")

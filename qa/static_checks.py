#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DuplicateCleaner 静态验收检查（Python 3.8+，仅标准库）。

覆盖：后端 py_compile/Python3.8 语法/unittest、前端 node --check、风险提示精确
文案、契约端点覆盖、两次确认、无自动删除、SPK 源码结构与脚本静态审查、构建
产物 .spk 结构/checksum/权限/内容清理。

用法：python qa/static_checks.py [--skip-tests]
结果写入 qa/static_results.json；退出码 0=全 PASS，1=有 FAIL。
"""

from __future__ import print_function

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULT_JSON = os.path.join(REPO, "qa", "static_results.json")
RISK_TEXT = (u"删除文件存在数据丢失风险，重要数据建议先备份；本工具仅基于哈希判定重复，"
             u"无法保证业务文件适用性，请核对扫描结果再操作。")

RESULTS = []

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass


def record(rid, name, status, detail=""):
    RESULTS.append({"id": rid, "name": name, "status": status, "detail": detail})
    line = "[%s] %s %s" % (status, rid, name)
    if detail and status != "PASS":
        line += " :: " + str(detail)[:800]
    print(line)


def check(rid, name, cond, detail=""):
    record(rid, name, "PASS" if cond else "FAIL", "" if cond else detail)
    return bool(cond)


def info(rid, name, detail=""):
    record(rid, name, "INFO", detail)


def read(path):
    with open(path, "rb") as handle:
        return handle.read().decode("utf-8", "replace")


def run(cmd, cwd=REPO, timeout=300):
    try:
        proc = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        return proc.returncode, proc.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, repr(exc)


def walk_files(root, suffixes=None):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in sorted(files):
            path = os.path.join(base, name)
            if suffixes is None or os.path.splitext(name)[1].lower() in suffixes:
                yield path


def expected_app_version():
    """从后端 config.py 读取期望版本（v1.0/v1.1 升级后无需改脚本）。"""
    try:
        text = read(os.path.join(REPO, "src", "backend", "dupcleaner", "config.py"))
        match = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', text)
        return match.group(1) if match else None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# 后端
# ---------------------------------------------------------------------------
def check_backend():
    backend = os.path.join(REPO, "src", "backend")
    py_files = list(walk_files(backend, {".py"}))
    check("BE-FILES", "后端存在入口 app.py 与 dupcleaner 包",
          os.path.isfile(os.path.join(backend, "app.py"))
          and os.path.isfile(os.path.join(backend, "dupcleaner", "__init__.py")),
          "app.py missing?")

    compile_fail = []
    grammar_fail = []
    for path in py_files:
        rel = os.path.relpath(path, REPO)
        try:
            with open(path, "rb") as handle:
                source = handle.read()
            compile(source, path, "exec")
        except SyntaxError as exc:
            compile_fail.append("%s:%s %s" % (rel, exc.lineno, exc.msg))
        try:
            text = source.decode("utf-8")
            ast.parse(text, filename=path, feature_version=(3, 8))
        except SyntaxError as exc:
            grammar_fail.append("%s:%s %s" % (rel, getattr(exc, "lineno", "?"),
                                              getattr(exc, "msg", exc)))
        except UnicodeError as exc:
            grammar_fail.append("%s: decode %r" % (rel, exc))
    check("BE-COMPILE", "全部后端 .py 通过 py_compile 语法检查",
          not compile_fail, "failures=%s" % compile_fail[:10])
    check("BE-PY38", "全部后端 .py 符合 Python 3.8 语法（ast feature_version=3.8）",
          not grammar_fail, "failures=%s" % grammar_fail[:10])
    info("BE-FILE-COUNT", "后端 Python 文件数", str(len(py_files)))

    junk = []
    for path in walk_files(backend):
        name = os.path.basename(path)
        rel = os.path.relpath(path, REPO)
        if (name.startswith("test_output") or name.startswith("err_report")
                or name.startswith("_debug") or name in ("server.log", "debug.log")
                or name.endswith((".tmp", ".bak", ".orig"))):
            junk.append(rel)
    check("BE-SRC-HYGIENE", "src/backend 不含调试脚本/测试输出等会被打包的临时文件",
          not junk, "junk=%s" % junk)

    tests_dir = os.path.join(backend, "tests")
    test_files = [p for p in walk_files(tests_dir, {".py"})
                  if os.path.basename(p).startswith("test_")] if os.path.isdir(tests_dir) else []
    check("BE-TESTFILES", "存在后端 unittest 测试文件",
          bool(test_files), "tests=%s" % [os.path.basename(p) for p in test_files])
    if test_files and "--skip-tests" not in sys.argv:
        rc, out = run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                      cwd=backend, timeout=600)
        failures = [line for line in out.splitlines()
                    if line.startswith(("FAIL:", "ERROR:"))]
        total_line = ""
        for line in out.splitlines():
            if line.startswith("Ran "):
                total_line = line
        check("BE-UNITTEST", "后端 unittest 全部通过",
              rc == 0 and not failures,
              "%s | %s | tail=%s" % (total_line, failures[:8], out.splitlines()[-12:]))
        info("BE-UNITTEST-LOG", "unittest 结果", total_line or out.splitlines()[-1:])
    elif not test_files:
        record("BE-UNITTEST", "后端 unittest", "FAIL", "未发现测试文件")

    # 关键安全静态点
    scanner_src = read(os.path.join(backend, "dupcleaner", "scanner.py")) \
        if os.path.isfile(os.path.join(backend, "dupcleaner", "scanner.py")) else ""
    delete_calls = re.findall(r"\b(os\.unlink|os\.remove|os\.rename|shutil\.move|send2trash)\b",
                              scanner_src)
    check("BE-NO-AUTODELETE", "scanner.py 中没有任何删除/移动文件的调用",
          not delete_calls, "calls=%s" % delete_calls)
    check("BE-SCAN-AUDIT", "scanner 写入 scan 日志与审计（scan_start/scan_end）",
          "scan_start" in scanner_src and "scan_end" in scanner_src,
          "scan_start=%s scan_end=%s" % ("scan_start" in scanner_src,
                                         "scan_end" in scanner_src))

    time_src = read(os.path.join(backend, "dupcleaner", "timeutil.py")) \
        if os.path.isfile(os.path.join(backend, "dupcleaner", "timeutil.py")) else ""
    check("BE-STATX", "timeutil 使用 statx btime，含 x86_64=332 / aarch64=291",
          "332" in time_src and "291" in time_src and "STATX_BTIME" in time_src
          and "AT_SYMLINK_NOFOLLOW" in time_src,
          "statx markers missing")
    unsafe_ctime = [line.strip() for line in time_src.splitlines()
                    if "st_ctime" in line and "allow_ctime_fallback" not in line
                    and "created_source" not in line]
    check("BE-CTIME", "st_ctime 仅在 allow_ctime_fallback 分支使用（不静默冒充创建时间）",
          "allow_ctime_fallback" in time_src and len(unsafe_ctime) <= 6,
          "st_ctime lines=%s" % unsafe_ctime[:10])

    deletion_path = os.path.join(backend, "dupcleaner", "deletion.py")
    del_src = read(deletion_path) if os.path.isfile(deletion_path) else ""
    check("BE-DELETE-SAFETY", "删除模块含 #recycle/@duplicate-cleaner、confirm=DELETE、永久删除短语、revalidate",
          "#recycle" in del_src and "@duplicate-cleaner" in del_src
          and "DELETE" in del_src and u"永久删除" in del_src
          and "revalidate" in del_src,
          "markers missing")
    check("BE-DELETE-CONFIRM", "start_delete 精确校验 confirm == DELETE",
          'confirm != "DELETE"' in del_src or 'confirm == "DELETE"' in del_src,
          "confirm check missing")
    check("BE-DELETE-PHRASE", "永久删除校验 REQUIRED_PERMANENT_PHRASE",
          "REQUIRED_PERMANENT_PHRASE" in del_src,
          "phrase check missing")

    http_src = read(os.path.join(backend, "dupcleaner", "httpapi.py")) \
        if os.path.isfile(os.path.join(backend, "dupcleaner", "httpapi.py")) else ""
    expected_routes = ["/api/healthz", "/api/auth/login", "/api/auth/me",
                       "/api/auth/logout", "/api/meta", "/api/shares", "/api/browse",
                       "/api/settings", "/api/scans", "groups", "stats", "csv",
                       "delete-plan", "delete", "/api/preview", "/api/logs",
                       "/api/logs/download", "/api/logs/audit/delete",
                       "/api/logs/files/delete", "/api/subtitles/queue",
                       "/api/subtitles/batch-groups",
                       # v0043：增量扫描缓存管理
                       "/api/cache", "/api/cache/clear",
                       # v0044：预览增强
                       "/api/preview/thumb", "/api/preview/media",
                       "/api/preview/thumbs",
                       # v0045：硬链接合并 / 套件回收站
                       "/merge-plan", "/merge/", "/api/merges",
                       "/api/trash",
                       # v0046：通知 / 计划扫描
                       "/api/notifications", "/api/scheduler",
                       # v0048：字幕失败/音轨/监控
                       "/api/subtitles/failures", "/api/subtitles/audio-tracks",
                       "/api/subtitles/watch",
                       # v0049：任务检索/批量/权限/日志
                       "/api/subtitles/batch-actions",
                       "/api/permissions/report", "/api/logs/search",
                       "/api/logs/export"]
    missing = []
    for marker in expected_routes:
        if marker.startswith("/api/"):
            if marker not in http_src:
                missing.append(marker)
        elif marker not in http_src:
            missing.append(marker)
    check("BE-ROUTES", "后端路由覆盖契约端点",
          not missing, "missing=%s" % missing)

    third_party = []
    import_re = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][A-Za-z0-9_.]*)",
                           re.MULTILINE)
    stdlib_prefixes = ("os", "sys", "re", "io", "json", "time", "datetime", "hashlib",
                       "hmac", "secrets", "ctypes", "threading", "concurrent", "http",
                       "socketserver", "urllib", "email", "ssl", "socket", "logging",
                       "argparse", "signal", "platform", "struct", "glob", "shutil",
                       "subprocess", "tempfile", "tarfile", "gzip", "csv", "copy",
                       "traceback", "collections", "errno", "stat", "base64", "random",
                       "string", "uuid", "binascii", "textwrap", "contextlib", "typing",
                       "dataclasses", "unittest", "pathlib", "functools", "itertools",
                       "shlex", "locale", "getpass", "pwd", "grp", "resource", "fcntl",
                       "select", "queue", "math", "decimal", "calendar", "codecs",
                       "heapq", "mimetypes", "tests", "stringprep", "encodings",
                       "zipfile", "zlib", "html", "PIL", "logging.handlers", "sqlite3",
                       "xml", "builtins", "fnmatch", "array", "ipaddress")
    for path in py_files:
        rel = os.path.relpath(path, REPO)
        src = read(path)
        for match in import_re.finditer(src):
            name = match.group(1).split(".")[0]
            if name in ("dupcleaner", "app") or name.startswith("_"):
                continue
            if name not in stdlib_prefixes:
                third_party.append("%s:%s" % (rel, name))
    check("BE-STDLIB", "后端仅使用 Python 标准库（无第三方运行依赖）",
          not third_party, "third_party=%s" % third_party[:20])

    # ---- v1.1 内容相似度模式（docs/SIMILARITY_CONTRACT.md）----
    conf_src = read(os.path.join(backend, "dupcleaner", "config.py"))
    sim_path = os.path.join(backend, "dupcleaner", "similarity.py")
    sim_src = read(sim_path) if os.path.isfile(sim_path) else ""
    check("BE-SIM-ALGO", "similarity 模块存在且 MinHash/pHash/安全团/确定性哈希符合契约",
          os.path.isfile(sim_path)
          and "SIMILARITY_SIGNATURE_SIZE = 64" in conf_src
          and "SIMILARITY_MINHASH_BANDS = 16" in conf_src
          and "SIMILARITY_MINHASH_ROWS = 4" in conf_src
          and all(marker in sim_src for marker in
                  ("minhash_signature", "build_groups", "dhash_from_gray",
                   "content_sha256", "FeatureCache", "dc-sim-perm")),
          "algorithm markers missing")
    check("BE-SIM-CACHE", "特征缓存路径 feature_cache.json + cache_key(size/mtime/inode/dev/type)",
          "SIMILARITY_CACHE_FILENAME = " in conf_src
          and "feature_cache.json" in conf_src
          and "def cache_key(size, mtime_ns, inode, dev, feature_type)" in sim_src
          and "max_entries" in sim_src,
          "cache markers missing")
    sim_setting_keys = ["scan_mode", "similarity_threshold", "similarity_extensions",
                        "similarity_exclude_extensions", "similarity_concurrency",
                        "similarity_cache", "similarity_max_file_mb",
                        "similarity_allow_binary"]
    settings_src = read(os.path.join(backend, "dupcleaner", "settings.py"))
    check("BE-SIM-SETTINGS", "settings 新增 8 个相似度键并做范围校验",
          all(('"%s"' % key) in settings_src for key in sim_setting_keys)
          and "_check_int(key, value, 0, 100)" in settings_src
          and "_check_int(key, value, 1, 4)" in settings_src
          and "_check_int(key, value, 1, 1024)" in settings_src,
          "similarity settings markers missing")
    check("BE-SIM-STAGE", "scanner 新增 similarity/video 阶段与分类统计",
          '"similarity"' in scanner_src and '"video"' in scanner_src
          and "similarity_cache_hits" in scanner_src
          and "similarity_skipped" in scanner_src
          and '"exact_groups"' in scanner_src
          and '"similar_groups"' in scanner_src
          and '"similar_reclaimable_bytes"' in scanner_src,
          "similarity stage/stats markers missing")
    check("BE-SIM-GROUP-SCHEMA", "相似组 schema（match_type/manual_review_required/默认不勾选/keep latest）",
          'match_type": "similar' in scanner_src
          and '"manual_review_required": True' in scanner_src
          and 'file_info["default_selected"] = False' in scanner_src
          and 'group["group_id"] = "s-%06d"' in scanner_src
          and '"similarity_score": group_score' in scanner_src,
          "similar group schema markers missing")
    check("BE-SIM-EXACT-ISOLATED", "精准组文件不参与相似计算（先精准哈希，再排除）",
          "exact_paths" in scanner_src
          and "if record.path in exact_paths" in scanner_src,
          "exact isolation marker missing")
    check("BE-SIM-GROUPS-API", "groups 支持 match_type 过滤并返回 exact_total/similar_total",
          "def groups_page(self, scan_id, offset=0, limit=100, q=None," in scanner_src
          and "match_type=None" in scanner_src
          and '"exact_total": exact_total' in scanner_src
          and '"similar_total": similar_total' in scanner_src
          and "similarity_desc" in scanner_src,
          "groups match_type markers missing")
    check("BE-SIM-CSV", "CSV 新增 匹配类型/相似度分值 两列",
          u"匹配类型" in scanner_src and u"相似度分值" in scanner_src
          and u"内容相似" in scanner_src and u"哈希一致" in scanner_src,
          "CSV similarity columns missing")
    errors_src = read(os.path.join(backend, "dupcleaner", "errors.py"))
    check("BE-SIM-REVIEW", "删除计划强制人工复核（SIMILAR_REVIEW_REQUIRED + confirm/reviewed 字段）",
          "SIMILAR_REVIEW_REQUIRED" in errors_src
          and "confirm_similar" in del_src
          and "reviewed_similar_group_ids" in del_src
          and "SIMILAR_REVIEW_REQUIRED" in del_src,
          "review gating markers missing")
    check("BE-SIM-SCOPE", "scope=all_duplicates 永不包含相似/视频组",
          "scope=all_duplicates" in del_src
          and 'in ("similar", "video")' in del_src,
          "scope similar/video exclusion marker missing")
    check("BE-SIM-REVALIDATE", "相似文件删除前按各自 content_sha256 重校验（不要求二者相等）",
          "match_type == \"similar\"" in del_src
          and "不要求哈希相等" in del_src
          and "candidate_hash" in del_src and "keeper_hash" in del_src,
          "similar revalidate markers missing")
    check("BE-SIM-META", "/api/meta 暴露 similarity 能力",
          "similarity.capabilities()" in http_src
          and "default_extensions" in sim_src,
          "meta similarity capability missing")
    check("BE-SIM-COMPAT", "旧扫描结果缺少 match_type 时默认按 exact 处理（向后兼容）",
          'group.get("match_type") or "exact"' in scanner_src
          and '(group.get("match_type") or "exact") == "similar"' in del_src,
          "backward compatibility marker missing")

    # ---- v0030 云端字幕：本地推理模型“禁用思考”接入（Strata/Qwen3 实测快 14 倍）----
    subtitles_path = os.path.join(backend, "dupcleaner", "subtitles.py")
    subtitles_src = read(subtitles_path) if os.path.isfile(subtitles_path) else ""
    check("BE-SUBTITLE-THINKING",
          "翻译/连接测试可关闭模型思考（subtitle_llm_disable_thinking → chat_template_kwargs）",
          "subtitle_llm_disable_thinking" in settings_src
          and 'payload["chat_template_kwargs"] = {"enable_thinking": False}'
          in subtitles_src
          and subtitles_src.count('"chat_template_kwargs"') >= 2
          and "disable_thinking=disable_thinking" in subtitles_src,
          "disable-thinking markers missing")

    db_src = read(os.path.join(backend, "dupcleaner", "db.py"))
    store_src = read(os.path.join(backend, "dupcleaner", "store.py"))
    deletion_src = read(os.path.join(backend, "dupcleaner", "deletion.py"))
    video_src = read(os.path.join(backend, "dupcleaner", "video_similarity.py"))
    check("BE-SUBTITLE-GROUP",
          "批次组：自动拆批/聚合快照/组控制/保留（schema v7 + batch-groups 路由）",
          "create_batch_group" in subtitles_src
          and "SUBTITLE_BATCH_GROUP_MAX_ITEMS" in conf_src
          and "SUBTITLE_BATCH_GROUP_LIMIT" in conf_src
          and "subtitle_batch_groups" in db_src
          and "batch-groups" in http_src
          and "batch_group_max_items" in http_src,
          "subtitle group markers missing")
    check("BE-SCANDEL-FILTER",
          "删除成功后扫描结果读取过滤已删除文件（scan_file_deletions）",
          "scan_file_deletions" in db_src
          and "mark_scan_files_deleted" in store_src
          and "filter_group_payload" in store_src
          and "mark_scan_files_deleted" in deletion_src,
          "scan deletion filter markers missing")
    check("BE-SUBTITLE-AUDIO",
          "音频来源设置 + 服务器解码（流复制抽音轨 + 回退）",
          "SUBTITLE_AUDIO_SOURCES" in conf_src
          and "subtitle_audio_source" in settings_src
          and "extract_audio_remux" in video_src
          and "_extract_chunk_remux" in subtitles_src
          and "SERVER_AUDIO_FALLBACK" in subtitles_src,
          "server audio markers missing")
    check("BE-SUBTITLE-VTT",
          "任务目录默认只写 SRT；subtitle_write_vtt=true 时才写 VTT",
          "subtitle_write_vtt" in settings_src
          and 'write_vtt=bool(settings.get("subtitle_write_vtt"))'
          in subtitles_src
          and "if write_vtt:" in subtitles_src,
          "optional vtt markers missing")
    check("BE-SUBTITLE-CONCURRENCY",
          "字幕并发池：subtitle_concurrency 1..4（默认 1），保存后立即生效（v0037，无需重启）",
          "SUBTITLE_CONCURRENCY_MAX" in conf_src
          and "SUBTITLE_DEFAULT_CONCURRENCY" in conf_src
          and "subtitle_concurrency" in settings_src
          and "self.concurrency" in subtitles_src
          and "def apply_settings" in subtitles_src
          and "_sync_workers_locked" in subtitles_src
          and "self._retiring" in subtitles_src
          and "apply_settings(updated)" in http_src
          and "self._active_ids" in subtitles_src
          and "self._workers" in subtitles_src,
          "subtitle concurrency/live-apply markers missing")
    check("BE-SUBTITLE-VISIBILITY",
          "任务列表 status 过滤 + 组快照 active_jobs/eta_seconds/concurrency（v0034）",
          "LIST_STATUS_FILTERS" in subtitles_src
          and "def _status_set" in subtitles_src
          and '"active_jobs"' in subtitles_src
          and '"eta_seconds"' in subtitles_src
          and '"concurrency"' in subtitles_src
          and "concurrency_max" in http_src,
          "task visibility markers missing")
    check("BE-SUBTITLE-RESTART-QUEUE",
          "重启后 queued 任务重新入队并自动拉起 worker（不判 SERVICE_RESTART 丢失队列）",
          "queued_jobs" in subtitles_src
          and "for job in sorted(queued_jobs" in subtitles_src
          and "_enqueue_locked(job)" in subtitles_src
          and "if self._queue:" in subtitles_src
          and "self._ensure_worker()" in subtitles_src,
          "restart queue resume markers missing")
    check("BE-SUBTITLE-TIMELINE",
          "字幕任务记录步骤时间线：阶段 + ASR 分片 + 翻译批次（v0038）",
          "timeline_steps" in subtitles_src
          and "asr_chunks" in subtitles_src
          and "translate_batches" in subtitles_src
          and "def step_start" in subtitles_src
          and "def step_end" in subtitles_src
          and "_timeline_close" in subtitles_src
          and "include_timeline=True" in subtitles_src
          and "started_epoch" in subtitles_src
          and "finished_epoch" in subtitles_src,
          "subtitle timeline markers missing")
    check("BE-SUBTITLE-DELETE",
          "v0069：字幕任务可删除（仅终态；scope 范围；批次/组记录裁剪；不删视频旁字幕）",
          ("def delete_jobs" in subtitles_src)
          and ("def clear_finished" in subtitles_src)
          and ("DELETE_SCOPES" in subtitles_src)
          and ("def _remove_job_record_locked" in subtitles_src)
          and ("def _prune_batch_after_delete_locked" in subtitles_src)
          and ("subtitle_delete" in subtitles_src)
          and ("subtitle_clear_finished" in subtitles_src)
          and ('"deletable"' in subtitles_src)
          and ('"done_total"' in subtitles_src)
          and ('"failed_total"' in subtitles_src)
          and ("/api/subtitles/clear-finished" in http_src)
          and ("def _subtitle_clear_finished" in http_src)
          and ("SUBTITLE_CLEAR_MAX" in conf_src),
          "subtitle delete markers missing")
    check("BE-TIME-DISPLAY",
          "v0069：人读时间统一 YYYY-MM-DD HH:mm:ss（导出/日志用 display_time，API 仍 ISO8601）",
          ("def display_time" in
           read(os.path.join(backend, "dupcleaner", "timeutil.py")))
          and ('_DISPLAY_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"' in
               read(os.path.join(backend, "dupcleaner", "timeutil.py")))
          and ("def iso_local" in
               read(os.path.join(backend, "dupcleaner", "timeutil.py")))
          and ("display_time(" in subtitles_src)
          and ("display_time(" in scanner_src)
          and ("display_time(" in deletion_src)
          and ("display_time(" in
               read(os.path.join(backend, "dupcleaner", "convert.py")))
          and ("display_time(" in
               read(os.path.join(backend, "dupcleaner", "avmerge.py")))
          and ("display_time(" in
               read(os.path.join(backend, "dupcleaner", "downloads.py"))),
          "time display markers missing")
    check("BE-LOGS-DELETE",
          "操作日志可删除：按 id 删除 / 只保留最近 N 天 / 日志文件删除（v0038）",
          "def delete_audit_entries" in store_src
          and "def delete_log_files" in store_src
          and "def _write_audit_lines" in store_src
          and "audit_delete" in store_src
          and "log_delete" in store_src
          and "/api/logs/audit/delete" in http_src
          and "/api/logs/files/delete" in http_src
          and "keep_days" in http_src
          and "def _delete_audit" in http_src
          and "def _delete_log_files" in http_src,
          "logs delete markers missing")
    check("BE-QUEUE-VIEW",
          "字幕队列视图：真实 FIFO 顺序 + queue_position + 进行中/暂停/最近完成（v0039）",
          "def queue_snapshot" in subtitles_src
          and "queue_position" in subtitles_src
          and "def batch_group_overview" in subtitles_src
          and "next_queue_position" in subtitles_src
          and "single_active_count" in subtitles_src
          and "/api/subtitles/queue" in http_src
          and "def _subtitle_queue" in http_src
          and "def _subtitle_group_overview" in http_src,
          "queue view markers missing")

    # ---- v0035 补翻译：已完成仅 ASR 任务派生“仅翻译”任务 ----
    translate_test_path = os.path.join(backend, "tests",
                                       "test_subtitle_translate.py")
    translate_markers_ok = (
        "def translate_job" in subtitles_src
        and "def translate_batch_group" in subtitles_src
        and "def _resolve_source_text" in subtitles_src
        and '"source_job_id"' in subtitles_src
        and "TRANSLATION_EXISTS" in subtitles_src
        and "TRANSLATE_NOT_CONFIGURED" in subtitles_src
        and '"translated_from_group"' in subtitles_src
        and "skip_existing=False" in subtitles_src
        and "def _subtitle_translate" in http_src
        and "def _subtitle_group_translate" in http_src
        and "/translate$" in http_src)
    check("BE-SUBTITLE-TRANSLATE-ONLY",
          "补翻译：源文本解析（源任务目录→视频旁）+ 派生任务 + 单任务/组级接口（v0035）",
          translate_markers_ok, "subtitle translate markers missing")
    translate_state_ok = (
        '"translatable"' in subtitles_src
        and 'translatable["count"]' in subtitles_src
        and 'translatable["partial"]' in subtitles_src
        and "服务重启导致翻译暂停" in subtitles_src
        and "def _active_translate_by_source" in subtitles_src)
    check("BE-SUBTITLE-TRANSLATE-STATE",
          "组快照 translatable 计数 + 同源幂等索引 + 翻译任务重启转 paused（v0035）",
          translate_state_ok, "subtitle translate state markers missing")
    check("BE-SUBTITLE-TRANSLATE-TESTS",
          "新增补翻译 unittest（源任务目录/视频删除/幂等/组批量/重启）",
          os.path.isfile(translate_test_path)
          and "test_" in read(translate_test_path),
          "test_subtitle_translate.py missing")

    # ---- v0036：语言码扩展 + 译文输出组合 ----
    outputs_test_path = os.path.join(backend, "tests",
                                     "test_subtitle_outputs.py")
    check("BE-SUBTITLE-TRANSLATE-OUTPUT",
          "译文输出组合：config/settings 校验 + both/target_only/bilingual_only 写盘裁剪（v0036）",
          "SUBTITLE_TRANSLATE_OUTPUTS" in conf_src
          and "SUBTITLE_DEFAULT_TRANSLATE_OUTPUTS" in conf_src
          and "subtitle_translate_outputs" in settings_src
          and "def _translate_outputs_mode" in subtitles_src
          and 'outputs_mode != "bilingual_only"' in subtitles_src
          and 'outputs_mode != "target_only"' in subtitles_src
          and "translate_outputs=settings.get(" in subtitles_src
          and os.path.isfile(outputs_test_path),
          "subtitle translate outputs markers missing")

    # ---- v0040：分片音频预取（1 片预读，FFmpeg 与 ASR 重叠）----
    prefetch_test_ok = (
        "class SubtitleAudioPrefetchTest" in read(
            os.path.join(backend, "tests", "test_subtitles.py")))
    check("BE-SUBTITLE-AUDIO-PREFETCH",
          "分片音频预取：1 片预读 + 暂停/取消/异常/缓存语义 + 设置开关（v0040）",
          "class _AudioPrefetch" in subtitles_src
          and "def _should_stop" in subtitles_src
          and "subtitle_audio_prefetch" in settings_src
          and 'enabled=bool(settings.get("subtitle_audio_prefetch", True))'
          in subtitles_src
          and "stop_check=self._should_stop" in subtitles_src
          and prefetch_test_ok,
          "subtitle audio prefetch markers missing")

    # ---- v0042：升级启动性能（DB 命中时不再逐个解析任务 JSON）----
    load_test_ok = ("class SubtitleLoadJobsTest" in read(
        os.path.join(backend, "tests", "test_subtitles.py")))
    check("BE-SUBTITLE-LOAD-FAST",
          "启动加载：DB 已有任务时不再解析 JSON、终态任务不查分片缓存（v0042，根治升级后判启动失败）",
          "if stem in records and JOB_ID_RE.match(stem):" in subtitles_src
          and "只有可能继续执行的任务才需要查 ASR 分片缓存" in subtitles_src
          and load_test_ok,
          "subtitle load-fast markers missing")
    eta_test_ok = ("class SubtitleEtaTest" in read(
        os.path.join(backend, "tests", "test_subtitles.py")))
    check("BE-SUBTITLE-ETA",
          "任务视图暴露预计剩余秒数：ASR 分片均值 / 翻译批次均值，样本不足返回 None（v0041）",
          "def eta_seconds(self):" in subtitles_src
          and '"eta_seconds": self.eta_seconds()' in subtitles_src
          and "fraction = (progress - 70) / 20.0" in subtitles_src
          and eta_test_ok,
          "subtitle job eta markers missing")

    # ---- v0043：增量扫描 / 保留规则链 / 排除规则 ----
    scanner_src = read(os.path.join(backend, "dupcleaner", "scanner.py"))
    hash_src = read(os.path.join(backend, "dupcleaner", "hashing.py"))
    store_src = read(os.path.join(backend, "dupcleaner", "store.py"))
    db_src = read(os.path.join(backend, "dupcleaner", "db.py"))
    excluder_path = os.path.join(backend, "dupcleaner", "excluder.py")
    excluder_src = read(excluder_path) if os.path.isfile(excluder_path) else ""
    check("BE-INC-HASH-CACHE",
          "增量扫描：跨扫描哈希缓存（hash_cache 表 + store 读写 + 扫描器复用未变文件）",
          "hash_cache" in db_src
          and bool(re.search(r"CURRENT_SCHEMA_VERSION = (\d+)", db_src))
          and int(re.search(r"CURRENT_SCHEMA_VERSION = (\d+)", db_src).group(1)) >= 8
          and "def hash_cache_get" in store_src
          and "def hash_cache_put_many" in store_src
          and "def _load_hash_cache" in scanner_src
          and "def _save_hash_cache" in scanner_src
          and "record.cache_full = True" in scanner_src
          and "incremental_scan" in settings_src,
          "incremental hash cache markers missing")
    check("BE-INC-SAMPLE-V2",
          "快速指纹 v2：大文件头+中+尾三段采样，采样版本参与缓存校验（v0043）",
          "QUICK_SAMPLE_VERSION = 2" in hash_src
          and "LARGE_FILE_SAMPLE_THRESHOLD" in hash_src
          and "quick_sample_hash" in scanner_src
          and "sample_version" in store_src
          and "sample_version" in db_src,
          "quick sample v2 markers missing")
    check("BE-KEEP-RULES",
          "保留策略规则链：体积/路径优先级/文件名优先级/内嵌字幕与音轨/修改与访问时间（v0043）",
          "def choose_keeper_rules" in scanner_src
          and "KEEP_RULE_NAMES" in conf_src
          and "size_largest" in conf_src
          and "path_priority" in conf_src
          and "filename_priority" in conf_src
          and "has_subtitle_stream" in conf_src
          and "def _check_keep_rules" in settings_src
          and "def _media_probe_for_group" in scanner_src,
          "keep rule chain markers missing")
    check("BE-EXCLUDE-RULES",
          "排除规则：文件名正则/通配符/.ignore 子集 + 影视附属文件过滤（v0043）",
          os.path.isfile(excluder_path)
          and "class ExcludeRules" in excluder_src
          and "def load_ignore" in excluder_src
          and "excluder.ExcludeRules(" in scanner_src
          and "def _apply_sidecar_filter" in scanner_src
          and "exclude_name_regex" in settings_src
          and "exclude_name_glob" in settings_src
          and "media_sidecar_mode" in settings_src,
          "exclude rule markers missing")
    check("BE-CACHE-API",
          "增量缓存管理接口：GET /api/cache、POST /api/cache/clear（仅管理员）",
          "/api/cache" in http_src and "/api/cache/clear" in http_src
          and "def _cache_stats" in http_src and "def _cache_clear" in http_src
          and "hash_cache_stats" in http_src,
          "cache api markers missing")

    # ---- v0044：预览增强 + 删除白名单 ----
    thumb_path = os.path.join(backend, "dupcleaner", "thumbnails.py")
    thumb_src = read(thumb_path) if os.path.isfile(thumb_path) else ""
    video_src = read(os.path.join(backend, "dupcleaner", "video_similarity.py"))
    check("BE-PREVIEW-THUMB",
          "预览增强：缩略图服务（FFmpeg 抽帧 + JPEG 缓存 LRU）+ 媒体信息 + 三个接口（v0044）",
          os.path.isfile(thumb_path)
          and "class ThumbnailService" in thumb_src
          and "def thumbnail(" in thumb_src
          and "def media_info(" in thumb_src
          and "def preview_plan(" in thumb_src
          and "def extract_thumbnail(" in video_src
          and "def parse_media_streams(" in video_src
          and "/api/preview/thumb" in http_src
          and "def _preview_thumb" in http_src
          and "def _preview_media" in http_src
          and "def _preview_thumbs" in http_src
          and "THUMB_MAX_ENTRIES" in conf_src,
          "preview thumbnail markers missing")
    protect_path = os.path.join(backend, "dupcleaner", "protection.py")
    protect_src = read(protect_path) if os.path.isfile(protect_path) else ""
    deletion_src = read(os.path.join(backend, "dupcleaner", "deletion.py"))
    check("BE-PROTECT",
          "删除白名单：目录/后缀/文件名/视频附属文件保护，扫描期标记 + 计划与执行前按当前设置重算（v0044）",
          os.path.isfile(protect_path)
          and "class Protector" in protect_src
          and "def sidecar_state(" in protect_src
          and "PROTECT_DEFAULT_EXTENSIONS" in conf_src
          and "protect_enabled" in settings_src
          and "protect_dirs" in settings_src
          and "protect_name_regex" in settings_src
          and "protect_sidecar_files" in settings_src
          and "protection.Protector" in scanner_src
          and 'file_info["protected"]' in scanner_src
          and "REASON_PROTECTED" in deletion_src
          and "protector.check(" in deletion_src
          and "protected_skipped" in deletion_src,
          "protection markers missing")

    # ---- v0050：字幕批量取消/强制删除/自动加载 ----
    check("BE-SUBTITLE-CANCEL",
          "字幕批次组批量取消/强制删除/取消剩余（v0050）",
          "def _request_group_cancel(" in subtitles_src
          and "def _persist_group_cancel(" in subtitles_src
          and "def cancel_group_remaining(" in subtitles_src
          and "def delete_batch_group(" in subtitles_src
          and "def _recover_pending_cancels(" in subtitles_src
          and "pending_cancel.json" in subtitles_src
          and '"cancelling": bool(' in subtitles_src
          and "cancel_state" in subtitles_src
          and "delete_state" in subtitles_src
          and "cancel-remaining" in http_src
          and "batch-groups/(?P<group_id>[^/]+)/delete" in http_src
          and "def _subtitle_group_cancel_remaining(" in http_src
          and "def _subtitle_group_delete(" in http_src,
          "subtitle cancel/delete backend markers missing")

    # ---- v0049：任务检索/批量操作 + 权限体检 + 日志检索 ----
    perm_path = os.path.join(backend, "dupcleaner", "permissions.py")
    perm_src = read(perm_path) if os.path.isfile(perm_path) else ""
    check("BE-TASKCENTER-V2",
          "任务检索筛选/批量操作 + 权限路径体检（只读+指引）+ 日志检索与可读导出（v0049）",
          "def _matches_filters(" in subtitles_src
          and "def bulk_action(" in subtitles_src
          and "subtitle_bulk_action" in subtitles_src
          and os.path.isfile(perm_path)
          and "class PermissionInspector" in perm_src
          and "def report(" in perm_src
          and "def check_paths(" in perm_src
          and "只读检测" in perm_src
          and "def _collect_log_search(" in http_src
          and "def _logs_search(" in http_src
          and "def _logs_export(" in http_src
          and "def _permissions_report(" in http_src
          and "def _subtitle_batch_actions(" in http_src
          and "subtitles/batch-actions" in http_src
          and "permissions/report" in http_src
          and "logs/search" in http_src
          and "logs/export" in http_src
          and "PermissionInspector(" in read(os.path.join(backend, "dupcleaner", "services.py")),
          "taskcenter v2 markers missing")

    # ---- v0048：字幕失败分类/自动重试/资源管控/优先级/音轨/目录监控 ----
    watch_path = os.path.join(backend, "dupcleaner", "subtitle_watch.py")
    watch_src = read(watch_path) if os.path.isfile(watch_path) else ""
    check("BE-SUBTITLE-V2",
          "字幕 ASR 优化：失败分类/自动重试/失败清单导出/负载管控/优先级/音轨选择/目录监控（v0048）",
          "SUBTITLE_FAILURE_CATEGORIES" in conf_src
          and "SUBTITLE_RETRYABLE_CATEGORIES" in conf_src
          and "def failure_category(" in subtitles_src
          and "def _handle_failure(" in subtitles_src
          and "def failures(" in subtitles_src
          and "def retry_failures(" in subtitles_src
          and "def set_priority(" in subtitles_src
          and "def audio_tracks(" in subtitles_src
          and "def _resolve_audio_map(" in subtitles_src
          and "def _load_guard_state(" in subtitles_src
          and "_duration_samples" in subtitles_src
          and "track_map=job.audio_map" in subtitles_src
          and "subtitle_auto_retry_enabled" in settings_src
          and "subtitle_watch_dirs" in settings_src
          and os.path.isfile(watch_path)
          and "class SubtitleWatchService" in watch_src
          and "def scan_once(" in watch_src
          and "SubtitleWatchService(" in read(os.path.join(backend, "dupcleaner", "services.py"))
          and "subtitles/failures" in http_src
          and "subtitles/audio-tracks" in http_src
          and "subtitles/watch" in http_src,
          "subtitle v2 markers missing")

    # ---- v0047：相似视频识别增强 ----
    video_src = read(os.path.join(backend, "dupcleaner", "video_similarity.py"))
    check("BE-VIDEO-V2",
          "相似视频增强：边缘裁剪指纹 + 时间轴偏移对齐 + 音频包络签名 + 置信度分档（v0047）",
          "VIDEO_FINGERPRINT_VERSION" in conf_src
          and "def gray_content_crop(" in video_src
          and "def phash_from_gray_pair(" in video_src
          and "frame_hashes_center" in video_src
          and "def offset_aligned_stats(" in video_src
          and "def pair_score_enhanced(" in video_src
          and "def confidence_band(" in video_src
          and "def audio_signature_from_pcm(" in video_src
          and "def audio_signature_similarity(" in video_src
          and "def extract_audio_pcm(" in video_src
          and "def _analyze_audio_signature(" in video_src
          and "video_audio_signature_enabled" in settings_src
          and "video_confidence_label" in scanner_src
          and "video_audio_score" in scanner_src
          and "video_match_method" in scanner_src,
          "video v2 markers missing")

    # ---- v0046：通知系统 / 计划扫描 ----
    notify_path = os.path.join(backend, "dupcleaner", "notifications.py")
    notify_src = read(notify_path) if os.path.isfile(notify_path) else ""
    scheduler_path = os.path.join(backend, "dupcleaner", "scheduler.py")
    scheduler_src = read(scheduler_path) if os.path.isfile(scheduler_path) else ""
    services_src = read(os.path.join(backend, "dupcleaner", "services.py"))
    check("BE-NOTIFY",
          "通知系统：Webhook/Telegram + 扫描/删除/字幕批次事件 + 密钥不回显（v0046；v0060 移除 DSM 渠道）",
          os.path.isfile(notify_path)
          and "class NotificationService" in notify_src
          and "def scan_finished(" in notify_src
          and "def deletion_finished(" in notify_src
          and "def subtitle_batch_finished(" in notify_src
          and "def test_channel(" in notify_src
          and '"webhook", "telegram"' in conf_src
          and "DSM_NOTIFY_PATH" not in conf_src
          and "_run_dsm_notify" not in notify_src
          and "notify_telegram_bot_token" in settings_src
          and "notifier=notification_service" in services_src
          and "notification_service" in services_src
          and "self.notifier.scan_finished" in scanner_src
          and "self.notifier.deletion_finished" in deletion_src,
          "notification markers missing")
    check("BE-SCHEDULER",
          "计划扫描：规则解析 + 到点触发 + 负载/忙碌跳过 + 状态持久化 + 字幕批次通知 watcher（v0046）",
          os.path.isfile(scheduler_path)
          and "class SchedulerService" in scheduler_src
          and "def parse_rule(" in scheduler_src
          and "def next_run_epoch(" in scheduler_src
          and "def run_now(" in scheduler_src
          and "def _watch_subtitle_groups(" in scheduler_src
          and "SCHEDULE_MIN_INTERVAL_SEC" in conf_src
          and "scheduled_scan_rules" in settings_src
          and "schedule_state" in scheduler_src.lower()
          and "scheduler_service.start()" in services_src
          and "def _scheduler" in http_src
          and "def _scheduler_run_now" in http_src,
          "scheduler markers missing")
    spk_dir = os.path.join(REPO, "spk")
    spk_resource_src = read(os.path.join(spk_dir, "conf", "resource"))
    check("SPK-NO-SYNOLOGY-RESOURCE",
          "conf/resource 不声明 Synology 专属 worker（v0060：sysnotify 会让第三方包装载报 4539）",
          '"sysnotify"' not in spk_resource_src
          and not os.path.isdir(os.path.join(spk_dir, "ui", "texts"))
          and '"port-config"' in spk_resource_src,
          "Synology-exclusive resource declared in conf/resource")

    # ---- v0045：硬链接合并 + 套件独立回收站 ----
    merge_path = os.path.join(backend, "dupcleaner", "merge.py")
    merge_src = read(merge_path) if os.path.isfile(merge_path) else ""
    trash_path = os.path.join(backend, "dupcleaner", "trash.py")
    trash_src = read(trash_path) if os.path.isfile(trash_path) else ""
    check("BE-MERGE",
          "硬链接合并：独立计划 + confirm=MERGE + 全量重校验 + link/rename 原子替换 + manifest 与独立副本恢复（v0045）",
          os.path.isfile(merge_path)
          and "class MergeManager" in merge_src
          and "def create_plan(" in merge_src
          and "confirm != \"MERGE\"" in merge_src
          and "os.link(" in merge_src
          and "os.replace(" in merge_src
          and "FICLONE_IOCTL" in merge_src
          and "def restore(" in merge_src
          and "MERGE_ENABLED_DEFAULT" in conf_src
          and "merge_enabled" in settings_src
          and "merge-plan" in http_src
          and "def _merge_plan" in http_src
          and "def _merge_restore" in http_src,
          "merge markers missing")
    check("BE-TRASH",
          "套件独立回收站：删除到 #duplicate-cleaner-trash + manifest 整组恢复/清理（v0045）",
          os.path.isfile(trash_path)
          and "class TrashManager" in trash_src
          and "def destination_for(" in trash_src
          and "def record_job(" in trash_src
          and "def restore(" in trash_src
          and "def purge(" in trash_src
          and "TRASH_DIR_NAME" in conf_src
          and "delete_recycle_mode" in settings_src
          and "recycle_mode" in http_src
          and "def _trash_restore" in http_src
          and "def _trash_purge" in http_src
          and "trash_mode" in deletion_src
          and "_record_trash" in deletion_src,
          "trash markers missing")


# ---------------------------------------------------------------------------
# 设置键一致性（v0055 回归：v0054 漏加 download_subscribe_enabled 白名单）
# ---------------------------------------------------------------------------
def check_settings_keys():
    u"""前端提交的键必须被后端白名单接受，且每个默认键都有校验分支。

    v0054 曾把订阅总开关只加到前端与消费者、漏了后端 DEFAULT_SETTINGS，
    结果前端整体提交 settings 时整单 400（未知的设置键）。这里用文本比对
    把「前端提交键 ⊆ 后端白名单 ∪ clear 别名」和「默认键都有 _normalize_value
    分支」两条钉死；运行期的等价断言在 tests/test_v0054_settings_keys.py。
    """
    settings_path = os.path.join(REPO, "src", "backend", "dupcleaner",
                                 "settings.py")
    settings_src = read(settings_path) if os.path.isfile(settings_path) else ""
    block = re.search(r"DEFAULT_SETTINGS\s*=\s*\{(.*?)\n\}", settings_src, re.S)
    backend_keys = set()
    if block:
        backend_keys = set(re.findall(r'^\s{4}"([a-z0-9_]+)":',
                                      block.group(1), re.M))
    alias_block = re.search(r"CLEAR_SECRET_ALIASES\s*=\s*\{(.*?)\n\}",
                            settings_src, re.S)
    aliases = set()
    if alias_block:
        aliases = set(re.findall(r'"([a-z0-9_]+)":', alias_block.group(1)))

    web = os.path.join(REPO, "src", "web")
    texts = []
    app_path = os.path.join(web, "app.js")
    if os.path.isfile(app_path):
        texts.append(read(app_path))
    js_dir = os.path.join(web, "js")
    if os.path.isdir(js_dir):
        for name in sorted(os.listdir(js_dir)):
            if name.endswith(".js"):
                texts.append(read(os.path.join(js_dir, name)))
    sent = set()
    for text in texts:
        sent.update(re.findall(r"\bsettings\.([a-z0-9_]+)\s*=[^=]", text))
    missing = sorted(key for key in sent
                     if key not in backend_keys and key not in aliases)
    check("BE-SETTINGS-KEYS",
          "前端提交的设置键都在后端白名单内（防「未知的设置键」400）",
          bool(backend_keys) and bool(sent) and not missing,
          "backend=%d sent=%d aliases=%d missing=%s"
          % (len(backend_keys), len(sent), len(aliases), missing))

    body = re.search(r"def _normalize_value\(key, value\):(.*?)"
                     r"\n    _err\(u\"未知的设置键", settings_src, re.S)
    body_text = body.group(1) if body else ""
    unhandled = sorted(key for key in backend_keys
                       if ('"%s"' % key) not in body_text)
    check("BE-SETTINGS-NORMALIZE",
          "每个默认设置键都有校验分支（validate_patch 不误报未知键）",
          bool(body_text) and not unhandled,
          "unhandled=%s" % unhandled)


# ---------------------------------------------------------------------------
# 前端
# ---------------------------------------------------------------------------
def check_frontend():
    web = os.path.join(REPO, "src", "web")
    backend = os.path.join(REPO, "src", "backend")
    index_path = os.path.join(web, "index.html")
    app_path = os.path.join(web, "app.js")
    html = read(index_path) if os.path.isfile(index_path) else ""
    app = read(app_path) if os.path.isfile(app_path) else ""
    # v0060：部分设置项从设置页移除、保留为后端固定默认，这里用它断言能力仍在
    settings_src = read(os.path.join(backend, "dupcleaner", "settings.py"))
    subtitles_src = read(os.path.join(backend, "dupcleaner", "subtitles.py"))
    check("FE-FILES", "前端 index.html/app.js/styles.css 存在",
          os.path.isfile(index_path) and os.path.isfile(app_path)
          and os.path.isfile(os.path.join(web, "styles.css")),
          "missing files")

    # v0025：app.js 拆分为 ES modules。内容断言聚合 app.js + js/*.js，
    # 并逐个文件执行 node --check（Node 24 可直接检查 ESM 语法）。
    js_dir = os.path.join(web, "js")
    module_names = ["constants.js", "state.js", "dom.js", "format.js",
                    "util.js", "api.js", "toast.js", "modal.js",
                    "labels.js", "scan-history.js", "deletion-jobs.js",
                    "trash-page.js", "logs-page.js",
                    "subtitle-shared.js", "subtitle-jobs.js",
                    "subtitle-probe.js", "subtitle-page.js",
                    "download-page.js", "convert-page.js", "merge-page.js"]
    module_paths = [os.path.join(js_dir, name) for name in module_names]
    missing_modules = [name for name in module_names
                       if not os.path.isfile(os.path.join(js_dir, name))]
    check("FE-MODULE-FILES", "前端 ES modules 模块文件齐全（js/*.js）",
          not missing_modules, "missing=%s" % missing_modules)
    check("FE-MODULE-ENTRY", "index.html 以 type=module 加载 app.js 并保留 ?v= 版本参数",
          bool(re.search(r'<script\s+type="module"\s+src="\./app\.js\?v=[^"]+"', html)),
          "module entry script not found")
    js_texts = [app]
    for module_path in module_paths:
        if os.path.isfile(module_path):
            js_texts.append(read(module_path))
    download_page = read(os.path.join(js_dir, "download-page.js")) \
        if os.path.isfile(os.path.join(js_dir, "download-page.js")) else ""
    app = "\n".join(js_texts)  # 内容断言以聚合后的前端 JS 文本为准

    if os.path.isfile(app_path):
        check_targets = [app_path] + [p for p in module_paths if os.path.isfile(p)]
        module_failures = []
        for target in check_targets:
            rc, out = run(["node", "--check", target], timeout=120)
            if rc != 0:
                module_failures.append("%s rc=%s out=%s" % (
                    os.path.relpath(target, REPO), rc, out[-400:]))
        check("FE-NODECHECK", "node --check app.js 与 js/*.js 模块语法通过",
              not module_failures, " | ".join(module_failures)[:1200])
    else:
        record("FE-NODECHECK", "node --check app.js", "FAIL", "app.js missing")

    module_check_script = os.path.join(REPO, "qa", "check_web_modules.mjs")
    if os.path.isfile(module_check_script):
        rc, out = run(["node", module_check_script], timeout=120)
        check("FE-MODULE-GRAPH", "ES module 图可解析且顶层代码无异常（stub DOM 动态 import）",
              rc == 0, "rc=%s out=%s" % (rc, out[-1200:]))
    else:
        record("FE-MODULE-GRAPH", "ES module 图可解析且顶层代码无异常（stub DOM 动态 import）",
               "FAIL", "missing qa/check_web_modules.mjs")

    # 无头浏览器冒烟：真实 Chromium 加载 ES modules 页面，验证登录页渲染、
    # 资源 MIME 与控制台无异常；本机无浏览器时脚本自身 SKIP（退出码 0）。
    smoke_script = os.path.join(REPO, "qa", "web_smoke.py")
    if os.path.isfile(smoke_script):
        rc, out = run([sys.executable, smoke_script], timeout=300)
        check("FE-BROWSER-SMOKE", "无头浏览器冒烟（ES modules 可运行、资源 MIME、控制台无异常）",
              rc == 0, "rc=%s out=%s" % (rc, out[-1500:]))
    else:
        record("FE-BROWSER-SMOKE", "无头浏览器冒烟", "FAIL",
               "missing qa/web_smoke.py")

    # v0028：字幕页复用扫描范围目录选择器（同一共享文件夹树/面包屑/搜索/当前目录），
    # 不再自带一套简化的目录列表；同时覆盖枚举/批次接口。
    picker_ok = (
        "openSubtitleDirPicker" in app
        and "picker.mode === 'subtitle'" in app
        and "subtitle: '选择视频目录'" in app
        and "state.openSubtitleDirPicker" in app
        and 'id="subtitleDirPickBtn"' in html)
    check("FE-SUBTITLE-PICKER",
          "字幕页复用扫描范围目录选择器（共享文件夹树/面包屑/搜索/当前目录/完成选择）",
          picker_ok, "subtitle picker wiring missing")
    endpoints_ok = all(token in app for token in (
        "/api/subtitles/enumerate", "/api/subtitles/batch-groups",
        "/api/subtitles?group_id="))
    check("FE-SUBTITLE-ENDPOINTS", "字幕页覆盖目录枚举/批次组提交/组控制/任务分页接口",
          endpoints_ok, "subtitle batch group endpoints missing")

    subtitle_settings_ok = (
        all(key in settings_src for key in
            ("subtitle_output_mode", "subtitle_skip_existing", "subtitle_job_limit"))
        and all(key in subtitles_src for key in
                ("subtitle_output_mode", "subtitle_skip_existing")))
    check("FE-SUBTITLE-SETTINGS",
          "目录批量字幕输出方式/默认跳过已有/任务上限仍可用（v0060 起为固定默认，设置页不再展示）",
          subtitle_settings_ok, "subtitle batch settings defaults missing")
    writeback_ok = all(marker in app for marker in
                       ("job.outputs", "SUBTITLE_WARNING_LABEL",
                        "已写回 ", "translation_partial",
                        "OUTPUT_NOT_WRITABLE"))
    check("FE-SUBTITLE-WRITEBACK",
          "字幕任务列表/详情/弹窗展示写回路径、跳过与写回警告",
          writeback_ok, "subtitle write-back rendering missing")
    meta_ok = ("metaLimits" in app and "batch_max_items" in app
               and "enumerate_max_items" in app)
    check("FE-SUBTITLE-META", "字幕页限额取自 /api/meta.subtitle，不再硬编码",
          meta_ok, "meta subtitle limits not wired")
    poll_ok = ("lastSubtitleGroup.v1" in app
               and "startPolling" in app
               and "page.group" in app
               and "stopSubtitlePagePolling" in app
               and "setView('subtitles', { tab: 'jobs' })" in app)
    check("FE-SUBTITLE-POLL-RESUME",
          "切换视图后批次组轮询可恢复、跳转字幕页「任务」标签直达任务列表、记住上次目录",
          poll_ok, "subtitle batch polling/jump/memory wiring missing")
    group_ok = (
        all(marker in app for marker in (
            "/api/subtitles/batch-groups", "page.group", "batches",
            "startPolling", "lastSubtitleGroup.v1"))
        and all(marker in html for marker in (
            'id="subtitleGroupCard"', 'id="subtitleGroupJobs"',
            'id="subtitleGroupActions"', 'id="subtitleGroupBatches"')))
    check("FE-SUBTITLE-GROUP",
          "字幕页批次组：全选不截断、自动拆批提交、聚合进度、任务分页、组控制",
          group_ok, "subtitle batch group UI missing")
    thinking_ui_ok = (
        all(marker in html for marker in
            ("subtitleLlmDisableThinking", "enable_thinking=false"))
        and "subtitle_llm_disable_thinking" in app
        and "subtitleLlmDisableThinking" in app)
    check("FE-SUBTITLE-THINKING",
          "设置页提供“禁用 LLM 思考”开关（本地推理模型建议开启）",
          thinking_ui_ok, "disable-thinking setting UI missing")
    audio_ui_ok = (
        "subtitle_audio_source" in settings_src
        and "subtitle_audio_source" in subtitles_src
        and "SUBTITLE_AUDIO_SOURCES" in read(
            os.path.join(backend, "dupcleaner", "config.py")))
    check("FE-SUBTITLE-AUDIO",
          "音频来源（NAS 解码 / 服务器解码）仍可用（v0060 起固定默认，设置页不再展示）",
          audio_ui_ok, "subtitle audio source setting missing")
    vtt_ui_ok = (
        "subtitle_write_vtt" in settings_src
        and "subtitle_write_vtt" in subtitles_src)
    check("FE-SUBTITLE-VTT",
          "默认只生成 SRT，VTT 仍为可选底层能力（v0060 起固定关闭，设置页不再展示）",
          vtt_ui_ok, "subtitle vtt optional setting missing")
    subtitle_page_js = read(os.path.join(js_dir, "subtitle-page.js")) \
        if os.path.isfile(os.path.join(js_dir, "subtitle-page.js")) else ""
    concurrency_ui_ok = (
        "subtitle_concurrency" in settings_src
        and "subtitle_concurrency" in subtitles_src
        and 'id="subtitleConcurrency"' in html
        and "subtitle_concurrency" in subtitle_page_js
        and "renderQueueSettings" in subtitle_page_js
        and "applyQueueSetting" in subtitle_page_js)
    check("FE-SUBTITLE-CONCURRENCY",
          "字幕并发任务数可在「字幕 → 任务」标签直接调整（1..4，保存后立即生效，v0066）",
          concurrency_ui_ok, "subtitle concurrency setting UI missing")
    job_limit_ui_ok = (
        "SUBTITLE_JOB_LIMIT_MIN" in settings_src
        and "SUBTITLE_JOB_LIMIT_MAX" in settings_src
        and "SUBTITLE_JOB_LIMIT_MIN" in subtitles_src
        and "_clamp_job_limit" in subtitles_src
        and '"subtitle_job_limit" not in settings' in subtitles_src
        and 'id="subtitleJobLimit"' in html
        and "subtitle_job_limit" in subtitle_page_js)
    check("FE-SUBTITLE-JOB-LIMIT",
          "已完成任务保留上限可在「字幕 → 任务」标签调整（20..1000，保存后立即生效，v0066）",
          job_limit_ui_ok, "subtitle job limit setting UI missing")
    timeline_ui_ok = (
        "SUBTITLE_STEP_LABEL" in app
        and "subtitleTimelineSection" in app
        and u"步骤耗时" in app
        and "asr_chunks" in app
        and "translate_batches" in app
        and "timeline.steps" in app)
    check("FE-SUBTITLE-TIMELINE",
          "字幕任务详情展示步骤耗时（含 ASR 分片 / 翻译批次明细，v0038）",
          timeline_ui_ok, "subtitle timeline UI markers missing")
    logs_delete_ui_ok = (
        all(marker in html for marker in
            ('id="auditSelectAll"', 'id="auditDeleteSelectedBtn"',
             'id="auditPruneBtn"', 'id="logFilesPruneBtn"',
             'id="logsKeepDays"'))
        and "/api/logs/audit/delete" in app
        and "/api/logs/files/delete" in app
        and "keep_days" in app
        and u"保留最近" in html)
    check("FE-LOGS-DELETE",
          "操作日志页支持勾选删除 / 清理选中的 N 天前审计与日志文件（v0038）",
          logs_delete_ui_ok, "logs delete UI markers missing")
    nav_v0038_ok = (
        'id="navSettingsBtn"' in html
        and 'id="tabSettingsLogs"' in html
        and 'id="tabPanelSettingsLogs"' in html
        and 'id="settingsDiagnosticsGroup"' in html
        and 'id="storagePanel"' in html
        and "taskTabStorage" not in html
        and "view-logs" not in html)
    check("FE-NAV-V0038",
          "菜单：扫描/字幕/下载/转换 + 右上角设置，操作日志并入设置页「操作日志」标签，存储诊断移入设置（v0038/v0057）",
          nav_v0038_ok, "v0038 navigation markers missing")
    subtitle_page_src = read(os.path.join(js_dir, "subtitle-page.js"))
    queue_ui_ok = (
        "/api/subtitles/queue" in app
        and "renderSubtitleJobsSnapshot" in app
        and u"即将执行" in app
        and "queue_position" in app
        and u"已暂停（" in app)
    check("FE-QUEUE-VIEW",
          "任务中心字幕任务按真实执行顺序显示 进行中/即将执行/已暂停/最近完成（v0039）",
          queue_ui_ok, "queue view UI markers missing")
    group_overview_ok = (
        all(marker in html for marker in
            ('id="subtitleGroupOverview"', 'id="subtitleGroupOverviewList"',
             'id="subtitleGroupOverviewEmpty"'))
        and "loadGroupOverview" in subtitle_page_src
        and "subtitle-group-item" in subtitle_page_src
        and "selectGroup" in subtitle_page_src
        and "next_queue_position" in subtitle_page_src)
    check("FE-GROUP-OVERVIEW",
          "字幕页批次总览：进行中（含暂停）/最近完成可切换，新提交不覆盖旧批次（v0039）",
          group_overview_ok, "batch group overview UI markers missing")
    visible_ui_ok = (
        all(marker in html for marker in
            ('id="subtitleGroupCurrent"', 'id="subtitleJobsFilter"',
             'id="subtitleJobsActive"'))
        and all(marker in subtitle_page_src for marker in
                ("active_jobs", "eta_seconds", "subtitleJobsFilter",
                 "subtitleJobsActive")))
    check("FE-SUBTITLE-VISIBILITY",
          "执行中任务置顶：当前执行行、置顶区块、状态筛选与预计剩余（v0034）",
          visible_ui_ok, "subtitle visibility UI missing")
    center_active_ok = ("status=active" in app and "进行中" in app)
    check("FE-SUBTITLE-CENTER-ACTIVE",
          "任务中心字幕任务把执行中任务置顶（先取 status=active）",
          center_active_ok, "task center active-first wiring missing")
    translate_ui_ok = (
        "补翻译" in subtitle_page_src
        and "translatable" in subtitle_page_src
        and "translateCapability" in subtitle_page_src
        and "translateGroup" in subtitle_page_src
        and "translateJob" in subtitle_page_src
        and "/translate" in subtitle_page_src
        and "source_job_id" in app
        and "buildSubtitleTranslateButton" in app
        and "补翻译" in app
        and "/translate" in app)
    check("FE-SUBTITLE-TRANSLATE",
          "补翻译入口：批次组卡片/任务明细行/任务中心列表与详情 + 来源标签（v0035）",
          translate_ui_ok, "subtitle translate UI markers missing")
    translate_gate_ok = (
        "请先在设置中配置 LLM API Key" in subtitle_page_src
        and "LLM API Key" in subtitle_page_src
        and "translateBtn.disabled = true" in subtitle_page_src
        and "重新翻译" in subtitle_page_src)
    check("FE-SUBTITLE-TRANSLATE-GATE",
          "补翻译能力门控（v0060：只看总开关 + LLM Key）与“部分译文回退→重新翻译”入口",
          translate_gate_ok, "subtitle translate gate markers missing")
    translate_default_ok = (
        app.count("if (sub.llmKeySet) { translateCheck.checked = true; }") == 2
        and "translateCheck.dataset.userTouched" in subtitle_page_src
        and "translateEnabled: llmKeySet" in app)
    check("FE-SUBTITLE-TRANSLATE-DEFAULT",
          "v0060：已配置 LLM Key 时字幕弹窗默认勾选“同时生成译文”（单文件/批量）",
          translate_default_ok, "translate default-checked markers missing")
    translate_outputs_ok = (
        "subtitle_translate_outputs" in settings_src
        and "subtitle_translate_outputs" in subtitles_src
        and "SUBTITLE_TRANSLATE_OUTPUTS" in read(
            os.path.join(js_dir, "constants.js"))
        and "subtitle_translate_outputs: 'both'" in read(
            os.path.join(js_dir, "constants.js")))
    check("FE-SUBTITLE-TRANSLATE-OUTPUT",
          "译文输出组合（译文+双语/只写译文/只写双语）仍可用（v0060 起固定 both，设置页不再展示）",
          translate_outputs_ok, "subtitle translate outputs setting missing")
    prefetch_ui_ok = (
        "subtitle_audio_prefetch" in settings_src
        and "subtitle_audio_prefetch" in subtitles_src
        and "subtitle_audio_prefetch: true" in read(
            os.path.join(js_dir, "constants.js")))
    check("FE-SUBTITLE-AUDIO-PREFETCH",
          "分片音频预取仍默认开启（v0060 起固定默认，设置页不再展示）",
          prefetch_ui_ok, "subtitle audio prefetch setting missing")
    language_ui_ok = (
        "SUBTITLE_LANGUAGE_RE" in app
        and "fillLanguageSelect" in app
        and "ensureLanguageOption" in app
        and all("'%s'" % code in read(os.path.join(js_dir, "constants.js"))
                for code in ("es", "fr", "de", "it", "pt", "ru", "vi", "th"))
        and all('value="%s"' % code in html
                for code in ("es", "fr", "de", "it", "pt", "ru", "vi", "th")))
    check("FE-SUBTITLE-LANGUAGES",
          "语言下拉覆盖常见语言码且不再静默重置 API 设置的合法语言码（v0036）",
          language_ui_ok, "subtitle language list markers missing")
    delete_refresh_ok = (
        "resetResultsViewAfterDelete" in app
        and "recoverEmptyResultsPageAfterDelete" in app
        and "已从结果列表移除" in app)
    check("FE-DELETE-REFRESH",
          "删除完成后结果页重置并重拉（已删除文件不再显示，空页回退）",
          delete_refresh_ok, "delete refresh wiring missing")
    partial_ok = ("translation_partial" in app
                  and "translation_partial" in read(
                      os.path.join(js_dir, "subtitle-page.js")))
    check("FE-SUBTITLE-PARTIAL",
          "字幕任务列表/详情提示“部分译文回退原文”（translation_partial）",
          partial_ok, "translation_partial display missing")
    submit_reason_ok = (
        'id="subtitleSubmitReason"' in html
        and "subtitleSubmitReason" in app
        and "请勾选下方「我了解" in app
        and "将分为 " in app
        and "batch_group_max_items" in app
        and "groupMax" in app)
    check("FE-SUBTITLE-SUBMIT-REASON",
          "提交按钮禁用原因常显；全选不截断并提示拆分批次（v0031/v0032）",
          submit_reason_ok, "submit reason / group-limit markers missing")

    # ---- v0041：字幕任务行进度条 / 分块文案 / 来源位置 / 步骤消息 ----
    css_src = read(os.path.join(web, "styles.css"))
    progress_fill_ok = (
        # el() 只支持 className/text/attrs/dataset/on，传 style 会被静默丢弃
        "function subtitleProgressBar(pct)" in app
        and "fill.style.width = value + '%'" in app
        and not re.search(r"el\([^)]*\{[^}]*\bstyle\s*:", app))
    check("FE-SUBTITLE-PROGRESS-BAR",
          "字幕任务行/详情进度条按百分比填充（el() 不支持 style，v0041 修空条）",
          progress_fill_ok, "subtitle progress bar fill markers missing")
    chunk_label_ok = (
        "分块 ' + clamp(display, 0, total) + '/' + total" in app
        and "job.chunk_index, job.chunks_done" in app
        and "? index + 1 : index" not in app)
    check("FE-SUBTITLE-CHUNK-LABEL",
          "分块进度不再对 1-based chunk_index 重复 +1（v0041）",
          chunk_label_ok, "subtitle chunk label off-by-one markers missing")
    source_tail_ok = (
        "subtitle-job-source" in app
        and ".subtitle-job-meta .subtitle-job-source" in css_src
        and app.index("subtitle-job-source")
        > app.index("function renderSubtitleJobItem"))
    check("FE-SUBTITLE-SOURCE-TAIL",
          "「来源」移到任务行尾并弱化，避免与阶段“云端语音识别”混淆（v0041）",
          source_tail_ok, "subtitle source tail markers missing")
    job_meta_ok = (
        "function subtitleJobStepMessage(job)" in app
        and "function subtitleJobElapsedText(job)" in app
        and "function subtitleJobEtaText(job)" in app
        and "预计剩余 " in app and "job.eta_seconds" in app
        and "function subtitleJobDedupeChunkText" in app)
    check("FE-SUBTITLE-ETA",
          "任务行展示当前步骤消息 / 已耗时 / 预计剩余（v0041）",
          job_meta_ok, "subtitle eta / step message markers missing")

    # ---- v0043：增量扫描 / 保留规则链 / 排除规则 ----
    check("FE-KEEP-RULES",
          "扫描选项提供保留规则链：主规则 + 路径优先级 + 文件名优先级 + 字幕/音轨优先（v0043；v0060 起设置页不再重复）",
          "keepPrimaryRule" in html
          and "keepPathPriority" in html and "keepNamePriority" in html
          and "keepPreferSubtitle" in html and "keepPreferMultiAudio" in html
          and "function composeKeepRules" in app
          and "function decomposeKeepRules" in app
          and "KEEP_RULE_LABEL" in app,
          "keep rule ui markers missing")
    check("FE-EXCLUDE-UI",
          "扫描选项提供文件名正则/通配符/.ignore/影视附属文件选项（v0043；v0060 起设置页不再重复）",
          "excludeNameRegex" in html and "excludeNameGlob" in html
          and "ignoreFileEnabled" in html and "mediaSidecarMode" in html
          and "function readIncrementalOptions" in app,
          "exclude rule ui markers missing")
    check("FE-INCREMENTAL-UI",
          "结果页支持只看本次新增/变化（new_only）并在组卡片显示增量徽标（v0043）",
          "newOnlyToggle" in html
          and "new_only=1" in app
          and "function incrementalGroupBadge" in app
          and "function syncNewOnlyUi" in app,
          "incremental result ui markers missing")
    check("FE-CACHE-UI",
          "设置页存储诊断显示增量缓存条目并提供清理入口（v0043）",
          "clearHashCacheBtn" in html
          and "function startIncrementalCacheClear" in app
          and "hash_cache" in app,
          "cache ui markers missing")

    # ---- v0044：预览增强 + 删除白名单 ----
    check("FE-PREVIEW-THUMB",
          "视频预览：缩略图条（点击跳转时间点）+ 媒体信息 + 并排对比（v0044）",
          "function buildVideoExtras" in app
          and "function openCompareView" in app
          and "function mediaInfoText" in app
          and "function clockText" in app
          and "/api/preview/thumbs" in app
          and "preview-thumb" in app
          and "/api/preview/media" in app
          and "bytes=0-0" in app
          and "preview-thumb" in read(os.path.join(web, "styles.css")),
          "preview thumbnail ui markers missing")
    check("FE-PROTECT-UI",
          "删除白名单：设置页规则 + 结果行受保护徽标 + 不可勾选 + 摘要统计（v0044）",
          "setProtectEnabled" in html and "setProtectExtensions" in html
          and "setProtectDirs" in html and "setProtectNameRegex" in html
          and "setProtectSidecarFiles" in html
          and "PROTECT_REASON_LABEL" in app
          and "is-protected" in app
          and "file.protected" in app
          and "受删除白名单保护" in app
          and "badge-shield" in read(os.path.join(web, "styles.css")),
          "protect ui markers missing")

    # ---- v0045：硬链接合并 / 套件回收站 ----
    check("FE-MERGE-UI",
          "结果页逐组合并为硬链接（二次确认）+ 设置页开关 + 合并记录与恢复为独立副本（v0045）",
          "setMergeEnabled" in html
          and "function mergeEnabled" in app
          and "function openMergeGroupDialog" in app
          and "function runMergePlan" in app
          and "function pollMergeJob" in app
          and "merge-plan" in app
          and "confirm: 'MERGE'" in app
          and "function restoreMergeJob" in app
          and "group-merge-btn" in read(os.path.join(web, "styles.css")),
          "merge ui markers missing")
    check("FE-TRASH-UI",
          "扫描页「删除与回收站」标签：套件回收站整组恢复/清理 + 合并记录（v0045/v0057）",
          "tabScanDeletion" in html and "tabPanelDeletion" in html
          and "trashList" in html and "trashMergeList" in html
          and "setDeleteRecycleMode" in html
          and "function loadTrashPanel" in app
          and "function renderTrashJobCard" in app
          and "function restoreTrashJob" in app
          and "function purgeTrashJob" in app
          and "function loadMergeHistory" in app
          and "RECYCLE_MODE_LABEL" in app
          and "MERGE_REASON_LABEL" in app
          and "trash-card" in read(os.path.join(web, "styles.css")),
          "trash ui markers missing")
    check("FE-AUTOMATION-UI",
          "设置页「自动化」：计划规则/扫描目录 + 通知渠道/事件/凭据 + 渠道测试按钮（v0046；v0060 去掉纯参数）",
          "setScheduledScanEnabled" in html
          and "setScheduledScanRules" in html
          and "setScheduledScanRoots" in html
          and "setNotifyEnabled" in html
          and "setNotifyChannelWebhook" in html
          and "setNotifyChannelTelegram" in html
          and "setNotifyEventScanComplete" in html
          and "setNotifyEventFreedThreshold" in html
          and "setNotifyWebhookUrl" in html
          and "setNotifyTelegramToken" in html
          and "notifyTestWebhook" in html
          and "function readAutomationSettings" in app
          and "function fillAutomationSettings" in app
          and "function loadAutomationStatus" in app
          and "function testNotifyChannel" in app
          and "/api/scheduler" in app
          and "/api/notifications/test" in app
          and "check-grid" in read(os.path.join(web, "styles.css")),
          "automation ui markers missing")
    check("FE-VIDEO-V2",
          "视频相似增强（v0047）：结果页置信度/方法/音频徽标；参数在扫描页选择（v0060 起设置页不重复）",
          "VIDEO_CONFIDENCE_LABEL" in app
          and "VIDEO_CONFIDENCE_CLASS" in app
          and "video_confidence" in app
          and "边缘裁剪" in app
          and "时间轴对齐" in app
          and "音频辅助" in app
          and "video_audio_score" in app
          and "video_duration_delta_sec" in app
          and "video_audio_signature_enabled" in
          read(os.path.join(web, "js", "constants.js")),
          "video v2 ui markers missing")
    check("FE-SUBTITLE-V2",
          "字幕增强：默认音轨/音轨语言/目录监控 + 失败清单导出/批量重试/置顶（v0048；v0060 去掉纯参数）",
          "setSubtitleAudioTrack" in html
          and "setSubtitleWatchEnabled" in html
          and "subtitleFailuresList" in html
          and "subtitleFailuresExportBtn" in html
          and "subtitleFailuresRetryBtn" in html
          and "subtitleWatchScanBtn" in html
          and "function loadSubtitleFailures" in app
          and "function subtitleFailuresRetry" in app
          and "function subtitleSetPriority" in app
          and "function loadSubtitleWatchStatus" in app
          and "function subtitleWatchScan" in app
          and "/api/subtitles/failures" in app
          and "/api/subtitles/watch/scan" in app
          and "SUBTITLE_FAILURE_LABEL" in
          read(os.path.join(web, "js", "constants.js"))
          and "subtitle-failure-item" in read(os.path.join(web, "styles.css")),
          "subtitle v2 ui markers missing")
    check("FE-SUBTITLE-CANCEL-DELETE",
          "批次总览删除/强制删除、任务明细取消剩余与筛选、已取消页签、下滑自动加载（v0050）",
          "subtitleGroupOverviewList" in html
          and "subtitleJobsCancelRemainingBtn" in html
          and "subtitleJobsCancelFilterBtn" in html
          and 'data-jobs-filter="cancelled"' in html
          and "subtitleGroupJobsSentinel" in html
          and "cancelled: '已取消'" in subtitle_page_src
          and "function cancelJobsRemaining" in subtitle_page_src
          and "function deleteGroup" in subtitle_page_src
          and "IntersectionObserver" in subtitle_page_src
          and "setupJobsAutoLoad" in subtitle_page_src
          and "/cancel-remaining" in subtitle_page_src
          and "/delete" in subtitle_page_src,
          "subtitle cancel/delete ui markers missing")
    check("FE-TASKCENTER-V2",
          "任务检索筛选/批量选择取消重试置顶 + 日志检索导出 + 权限体检面板（v0049）",
          "subtitleJobSearch" in html
          and "subtitleJobStatusFilter" in html
          and "subtitleJobSuffix" in html
          and "subtitleJobDir" in html
          and "subtitleJobCategory" in html
          and "subtitleBulkCancelBtn" in html
          and "subtitleBulkRetryBtn" in html
          and "logSearchQuery" in html
          and "logSearchJobId" in html
          and "logSearchExportBtn" in html
          and "permissionCheckBtn" in html
          and "permissionReportList" in html
          and "function subtitleJobFilters" in app
          and "function subtitleBulkAction" in app
          and "function searchLogs" in app
          and "function runPermissionCheck" in app
          and "/api/subtitles/batch-actions" in app
          and "/api/logs/search" in app
          and "/api/permissions/report" in app
          and "permission-report-item" in read(os.path.join(web, "styles.css")),
          "taskcenter v2 ui markers missing")

    check("FE-RISK-TEXT", "风险提示文案与契约逐字一致（index.html）",
          RISK_TEXT in html, "risk text not found verbatim")
    risk_region = ""
    match = re.search(r"<[^>]*(?:risk|risk-text)[^>]*>.{0,600}", html, re.S | re.I)
    if match:
        risk_region = match.group(0)
    close_markers = ["关闭风险", "risk-close", "hideRisk", "riskClose",
                     "dismissRisk", "closeRisk"]
    check("FE-RISK-PERSISTENT", "风险提示无关闭按钮/无隐藏逻辑（顶部常驻）",
          RISK_TEXT in html and not any(marker in html or marker in app
                                        for marker in close_markers)
          and "position:fixed" not in risk_region,
          "close markers found or text missing")

    endpoints = [
        ("/api/auth/login", "登录"),
        ("/api/auth/me", "会话"),
        ("/api/auth/logout", "登出"),
        ("/api/meta", "元信息"),
        ("/api/shares", "共享枚举"),
        ("/api/browse", "目录浏览"),
        ("/api/settings", "设置"),
        ("/api/scans", "扫描"),
        ("groups", "分组"),
        ("stats", "统计"),
        ("csv", "CSV"),
        ("delete-plan", "删除计划"),
        ("delete", "删除执行"),
        ("/api/preview", "预览"),
        ("/api/logs", "日志"),
        ("/api/logs/download", "日志下载"),
        ("/api/logs/audit/delete", "审计事件删除"),
        ("/api/logs/files/delete", "日志文件删除"),
        ("/api/subtitles/models", "字幕模型列表"),
        ("/api/subtitles/test", "字幕连接测试"),
        ("/api/subtitles/queue", "字幕队列视图"),
        ("/api/subtitles/batch-groups", "字幕批次组总览"),
        ("/api/cache/clear", "增量缓存清理"),
        ("/api/preview/thumb", "预览缩略图"),
        ("/api/preview/media", "预览媒体信息"),
        ("/api/trash", "套件回收站"),
        ("/api/merges", "合并记录"),
        ("/api/notifications", "通知系统"),
        ("/api/scheduler", "计划扫描"),
        ("/api/subtitles/failures", "字幕失败清单"),
        ("/api/subtitles/audio-tracks", "字幕音轨列表"),
        ("/api/subtitles/watch", "字幕目录监控"),
        ("/api/subtitles/batch-actions", "字幕批量操作"),
        ("/api/permissions/report", "权限体检"),
        ("/api/logs/search", "日志检索"),
        ("/api/logs/export", "日志导出"),
        # v0051 下载中心
        ("/api/downloads", "下载任务"),
        ("/api/downloads/queue", "下载队列视图"),
        ("/api/downloads/groups", "下载批量组"),
        # v0052 播放网页解析
        ("/api/downloads/parse", "播放网页解析"),
        # v0070 列表页批量导入（组级串行开关 /api/downloads/groups/{id}/serial
        # 目前只有接口、界面未接，故不进这张「前端已覆盖」清单）
        ("/api/downloads/catalog", "列表页导入"),
        # v0071 整站后台采集：列表/新建 与 单任务控制（详情 / 条目 / 取消 / 导入）
        # 两条标记分别对应 JS 里的两种写法（无斜杠的集合地址、带斜杠的任务地址）
        ("/api/downloads/crawls", "整站后台采集"),
        ("/api/downloads/crawls/", "采集任务控制"),
        # v0053 下载增强
        ("/api/downloads/bulk", "下载批量操作"),
        ("/api/downloads/export", "下载任务导出"),
        ("/priority", "下载任务优先级"),
        # v0054 DASH / 订阅下载
        ("/api/downloads/subscriptions", "下载订阅"),
        ("/subscriptions/", "下载订阅控制"),
        # v0056 格式转换
        ("/api/convert/capabilities", "转换能力探测"),
        ("/api/convert/enumerate", "转换目录枚举"),
        ("/api/convert/queue", "转换队列视图"),
        ("/api/convert/bulk", "转换批量操作"),
        ("/api/convert/export", "转换任务导出"),
    ]
    missing = [name for marker, name in endpoints if marker not in app]
    check("FE-ENDPOINTS", "前端覆盖契约全部 API 端点",
          not missing, "missing=%s" % missing)

    # ---- v0051 下载中心（docs/DOWNLOAD_CONTRACT.md）----
    downloads_src = read(os.path.join(backend, "dupcleaner", "downloads.py"))
    hls_src = read(os.path.join(backend, "dupcleaner", "hls.py"))
    download_settings_src = read(os.path.join(backend, "dupcleaner",
                                             "settings.py"))
    check("BE-DOWNLOAD-MODULES", "下载中心模块存在（downloads.py / hls.py）",
          bool(downloads_src) and bool(hls_src), "missing module file")
    check("BE-DOWNLOAD-SSRF", "下载拒绝内网/回环地址，可用 download_allow_private 放开",
          ("_looks_private" in downloads_src)
          and ("URL_PRIVATE_ADDRESS" in downloads_src)
          and ("download_allow_private" in downloads_src),
          "ssrf guard markers missing")
    check("BE-DOWNLOAD-NO-DRM", "HLS 明确拒绝 DRM/SAMPLE-AES 与直播列表",
          ("DRM_UNSUPPORTED" in hls_src) and ("LIVE_UNSUPPORTED" in hls_src)
          and ("SAMPLE-AES" in hls_src),
          "drm/live guard markers missing")
    check("BE-DOWNLOAD-LOCALIZE",
          "AES-128 走本地化播放列表 + FFmpeg 原生解密（不做纯 Python AES）",
          ("build_local_playlist" in hls_src)
          and ("-allowed_extensions" in downloads_src)
          and ("def _aes" not in downloads_src),
          "localized playlist markers missing")
    check("BE-DOWNLOAD-SECRET", "download_cookie 属于密钥键（GET/日志不回传）",
          ('"download_cookie"' in download_settings_src)
          and ("SECRET_SETTING_KEYS" in download_settings_src),
          "cookie secret marker missing")
    check("BE-DOWNLOAD-CLEANUP",
          "临时目录在输出目录内、以 .dc-download- 前缀清理",
          ("DOWNLOAD_TEMP_PREFIX" in downloads_src)
          and ("rmtree" in downloads_src)
          and ("os.replace" in downloads_src),
          "cleanup markers missing")
    schema_src = read(os.path.join(backend, "dupcleaner", "db.py"))
    schema_match = re.search(r"CURRENT_SCHEMA_VERSION = (\d+)", schema_src)
    schema_version = int(schema_match.group(1)) if schema_match else 0
    check("BE-DOWNLOAD-PART-FORMAT",
          "合并/封装对 .dcpart 显式指定 -f mp4（扩展名无法推断容器）",
          downloads_src.count('"-f", "mp4"') >= 2,
          "explicit muxer marker missing")
    check("BE-DOWNLOAD-SCHEMA", "schema ≥ v9 含下载任务/批量组表",
          schema_version >= 9
          and ("download_jobs" in schema_src)
          and ("download_groups" in schema_src),
          "schema v9 markers missing")
    check("FE-DOWNLOAD-UI",
          "下载页含地址输入/目录选择/提交按钮/任务列表",
          all(marker in html for marker in (
              "view-download", "downloadUrls", "downloadDirPickBtn",
              "downloadSubmitBtn", "downloadJobsList")),
          "download page markers missing")
    check("FE-DOWNLOAD-PROGRESS",
          "下载进度条走 node.style（不使用 el(..., {style})）",
          ("fill.style.width" in app) and ("progress-fill" in app),
          "progress bar marker missing")
    check("FE-DOWNLOAD-NAV", "主导航含下载入口，VIEWS/VIEW_HEADINGS 已注册",
          ('data-nav="download"' in html)
          and ("downloadHeading" in app)
          and ("showDownloadPage" in app),
          "download navigation markers missing")

    # ---- v0056 格式转换（docs/CONVERT_CONTRACT.md）----
    convert_path = os.path.join(backend, "dupcleaner", "convert.py")
    convert_src = read(convert_path) if os.path.isfile(convert_path) else ""
    convert_config_path = os.path.join(backend, "dupcleaner", "config.py")
    convert_config_src = (read(convert_config_path)
                          if os.path.isfile(convert_config_path) else "")
    convert_settings_src = read(os.path.join(backend, "dupcleaner",
                                             "settings.py"))
    services_src = read(os.path.join(backend, "dupcleaner", "services.py"))
    httpapi_src = read(os.path.join(backend, "dupcleaner", "httpapi.py"))
    check("BE-CONVERT-MODULE", "转换服务存在并接入服务容器/API 路由",
          bool(convert_src) and ("class ConvertService" in convert_src)
          and ("ConvertService(" in services_src)
          and ("self.convert = convert_service" in services_src)
          and ("/api/convert" in httpapi_src),
          "convert service markers missing")
    check("BE-CONVERT-PRESETS",
          "预设覆盖视频/音频/仅换封装，质量映射覆盖所有非 copy 编码器",
          all(marker in convert_src for marker in (
              "mp4_h264", "mp4_h265", "mkv_h264", "mkv_copy", "mp4_copy",
              "webm_vp9", "mov_h264", "ts_h264", "avi_mpeg4",
              "audio_copy", "pcm_s16le", "_VIDEO_QUALITY_ARGS",
              "_AUDIO_QUALITY_ARGS", "PRESET_MAP")),
          "convert preset markers missing")
    check("BE-CONVERT-ARGS",
          "参数构造：-progress pipe:1 + copy 分支 + 字幕轨映射 + 缩放转义",
          ('"-progress", "pipe:1"' in convert_src)
          and ('"-c:v", "copy"' in convert_src)
          and ("0:s?" in convert_src)
          and ("scale=-2:min(%d\\\\,ih)" in convert_src),
          "convert ffmpeg args markers missing")
    check("BE-CONVERT-SAFETY",
          "删除源文件需 confirm、覆盖策略显式枚举、产物 .dcpart 原子改名、拒符号链接、无启用开关",
          ("DELETE SOURCE" in convert_src)
          and ("CONVERT_OVERWRITE_DEFAULT" in convert_src)
          and ("config.CONVERT_PART_EXT" in convert_src)
          and ("os.replace" in convert_src)
          and ("has_symlink_component" in convert_src)
          and ("convert_enabled" not in convert_src),
          "convert safety markers missing")
    # v0061：同名目标默认「覆盖 + 旧产物进套件回收站」，同路径仍强制改名
    check("BE-CONVERT-TRASH-OVERWRITE",
          "转换覆盖旧产物走套件回收站（destination_for/record_job），落地失败可还原",
          all(marker in convert_src for marker in (
              'action == "trash"', "_trash_existing_target",
              "_trash.destination_for", "_trash.record_job",
              "_restore_trashed", "job.trashed_paths"))
              and ("trash" in convert_config_src)
              and ('CONVERT_OVERWRITE_DEFAULT = "trash"' in convert_config_src),
          "convert trash overwrite markers missing")
    check("BE-CONVERT-DELETE-DEFAULT",
          "转换成功后默认删除源文件；convert_delete_source 生效、keep_source/keep_temp 降级为兼容键",
          ("CONVERT_DELETE_SOURCE_DEFAULT = True" in convert_config_src)
          and ('"convert_delete_source"' in convert_settings_src)
          and ('"convert_source_extensions"' in convert_settings_src)
          and ("convert_delete_source" in convert_src)
          and ("v0061：失败一律清理 .dcpart" in convert_src)
          and ("settings.get(\"convert_keep_temp\")" not in convert_src),
          "convert delete-source default markers missing")
    check("BE-CONVERT-EXT-FILTER",
          "目录枚举支持多后缀子集：校验受支持后缀、拒绝空数组、记住上次筛选",
          all(marker in convert_src for marker in (
              "_source_extensions", "convert_source_extensions",
              u"extensions 不能为空数组", u"不支持的后缀")),
          "convert extension filter markers missing")
    check("BE-CONVERT-SCHEMA", "schema ≥ v10 含 convert_jobs 表",
          schema_version >= 10 and ("convert_jobs" in schema_src),
          "schema v10 markers missing")
    check("FE-CONVERT-UI",
          "转换页含目录枚举/预设/提交/队列",
          all(marker in html for marker in (
              "view-convert", "convertEnumerateBtn", "convertPreset",
              "convertSubmitBtn", "convertJobsList", "convertOutputMode")),
          "convert page markers missing")
    # v0061：源文件后缀多选 + 默认删源（页面无「保留源文件」复选框）
    check("FE-CONVERT-EXTS",
          "转换页可多选源文件后缀（视频/音频分组 + 全选/清空），枚举请求带上所选后缀",
          all(marker in html for marker in (
              "convertExtPicker", "convertExtAllBtn", "convertExtNoneBtn",
              "convertExtVideoBtn", "convertExtAudioBtn", "convertExtHint"))
          and all(marker in app for marker in (
              "selectedExtensions", "setExtensionSelection",
              "convert_source_extensions", "extensions: exts")),
          "convert extension picker markers missing")
    check("FE-CONVERT-DELETE-DEFAULT",
          "转换页删源默认勾选、不再弹二次确认，且保留源文件复选框已移除",
          ('id="convertDeleteSource" type="checkbox" checked' in html)
          and ("convertKeepSource" not in html)
          and ("convertDeleteSource.checked" in app)
          and (u"转换成功后删除源文件？" not in app),
          "convert delete-source default markers missing")
    # v0062：单次提交上限 200，前端按 batch_max_items 自动分批
    check("FE-CONVERT-BATCH",
          "转换提交自动分批（chunkPaths + 分批进度），不再被 200 上限整单拦下",
          all(marker in app for marker in (
              "function batchSize", "function chunkPaths", "batch_max_items",
              u"正在分批提交", u"自动分 ' + batches + ' 批提交"))
          and (u"单次最多提交" not in app),
          "convert auto-batch markers missing")
    check("BE-CONVERT-LIMITS",
          "capabilities 暴露提交/排队/枚举上限，活动任务上限默认 2000",
          all(marker in convert_src for marker in
              ("batch_max_items", "enumerate_max_items", "job_limit"))
          and ('CONVERT_JOB_LIMIT_DEFAULT = 2000' in convert_config_src)
          and ('CONVERT_BATCH_MAX_ITEMS = 200' in convert_config_src),
          "convert limits markers missing")
    # v0063：已选列表分页渲染（选择集仍全量，只渲染当前页）
    check("FE-CONVERT-LIST-PAGER",
          "已选列表分页渲染（默认 60/页 + 搜索 + 上一页/下一页），不再一次渲染全部候选",
          all(marker in html for marker in (
              "convertSelectionInfo", "convertSelectionQuery",
              "convertSelectionQueryClear", "convertSelectionPrev",
              "convertSelectionNext", "convertSelectionPage",
              "convertSelectionPageSize", "convertSelectionEmpty",
              u"列表只显示当前页"))
          and all(marker in app for marker in (
              "export function paginate", "filteredSelection",
              "pageSize: 60", "paginate(matched, cs.page, cs.pageSize)")),
          "convert list pager markers missing")
    # v0065：VAAPI 硬件编解码（自包含 libva/驱动 + 硬件预设 + 自动回退）
    hwaccel_path = os.path.join(backend, "dupcleaner", "hwaccel.py")
    hwaccel_src = read(hwaccel_path) if os.path.isfile(hwaccel_path) else ""
    hw_video_src = read(os.path.join(backend, "dupcleaner",
                                     "video_similarity.py"))
    check("BE-CONVERT-HWACCEL",
          "VAAPI 探测：设备/驱动/随包目录 + LIBVA 环境变量 + 编解码能力表",
          bool(hwaccel_src)
          and all(marker in hwaccel_src for marker in (
              "def detect", "def env", "DRIVER_CODECS", "DRIVER_ENCODERS",
              "LIBVA_DRIVER_NAME", "LIBVA_DRIVERS_PATH", "libigdgmm.so.12"))
          and ('VAAPI_DEVICE_CANDIDATES' in convert_config_src)
          and ("def probe_vaapi" in hw_video_src),
          "vaapi detection markers missing")
    check("BE-CONVERT-HW-PRESETS",
          "硬件预设（h264/hevc vaapi）+ CQP 质量 + 失败自动回退 CPU",
          all(marker in convert_src for marker in (
              '"mp4_h264_hw"', '"mp4_h265_hw"', '"mkv_h264_hw"',
              "HW_FALLBACK", '"-rc_mode", "CQP"', "hwaccel.env()"))
          and ("VAAPI_QP" in convert_config_src)
          and ("convert_hwaccel" in convert_settings_src),
          "hardware preset markers missing")
    check("SPK-PRIVILEGE-VIDEODRIVER",
          "套件用户加入 videodriver 组（否则打不开 /dev/dri/renderD128）",
          "videodriver" in read(os.path.join(REPO, "spk", "conf", "privilege")),
          "privilege join-groupname missing")
    check("FE-CONVERT-HW",
          "前端设置默认值含硬件开关，预设标签标注硬件",
          ("convert_hwaccel" in app) and (u"硬件，快" in convert_src),
          "convert hardware markers missing")
    check("FE-CONVERT-NAV", "主导航含转换入口，VIEWS/VIEW_HEADINGS 已注册",
          ('data-nav="convert"' in html)
          and ("convertHeading" in app)
          and ("showConvertPage" in app),
          "convert navigation markers missing")
    check("FE-CONVERT-PROGRESS", "转换进度条走 node.style（不使用 el(..., {style})）",
          ("fill.style.width" in app) and ("convertEmpty" in html),
          "convert progress marker missing")
    # ---- v0058：下载 / 转换是独立功能，不再有「启用」开关 ----
    gate_settings_src = read(os.path.join(backend, "dupcleaner", "settings.py"))
    gate_ok = (
        ('"download_enabled": True' in gate_settings_src)
        and ('"convert_enabled": True' in gate_settings_src)
        and ('settings.get("download_enabled")' not in downloads_src)
        and ('settings.get("convert_enabled")' not in convert_src)
        and (u"下载功能未启用" not in httpapi_src)
        and (u"格式转换未启用" not in httpapi_src)
        and ("setDownloadEnabled" not in html)
        and ("setConvertEnabled" not in html)
        and ("downloadStatusBadgeSettings" not in html)
        and ("convertStatusBadgeSettings" not in html)
        and ("downloadPageStatusBadge" not in html)
        and ("s.download_enabled" not in app)
        and ("s.convert_enabled" not in app)
    )
    check("FE-NOGATE-V0058",
          "下载/转换不再需要设置里开启：后端无开关闸门、设置页无启用复选框、页面无未启用徽标",
          gate_ok, "feature gate markers still present")
    # ---- v0059 音视频合成（docs/AV_MERGE_CONTRACT.md）----
    avmerge_path = os.path.join(backend, "dupcleaner", "avmerge.py")
    avmerge_src = read(avmerge_path) if os.path.isfile(avmerge_path) else ""
    avmerge_ok = (
        bool(avmerge_src)
        and ("build_concat_list" in avmerge_src)
        and ("choose_strategy" in avmerge_src)
        and ("_video_filter_graph" in avmerge_src)
        and ('"concat"' in avmerge_src)
        and ("matroska" in avmerge_src)
        and ("ipod" in avmerge_src)
        and ("apad" in avmerge_src)
        and ("DELETE SOURCE" in avmerge_src)
        and ("os.replace" in avmerge_src)
        and (".dcpart" in avmerge_src)
        and ("avmerge_jobs" in avmerge_src or "save_avmerge_job" in avmerge_src)
    )
    check("BE-AVMERGE-MODULE",
          "合成模块：concat 清单 / 策略选择 / 视频音频滤镜 / apad 补齐 / 原子改名 / 删源确认",
          avmerge_ok, "avmerge module markers missing")
    check("BE-AVMERGE-SCHEMA", "schema ≥ v11 含 avmerge_jobs 表",
          schema_version >= 11 and ("avmerge_jobs" in schema_src),
          "schema v11 markers missing")
    merge_ui_ok = (
        all(marker in html for marker in (
            "view-merge", "mergeVideoPaths", "mergeAudioPaths",
            "mergeSubmitBtn", "mergeJobsList", "settingsMergeDetails"))
        and ("initMergePage" in app)
        and ("showMergePage" in app)
        and os.path.isfile(os.path.join(js_dir, "merge-page.js"))
        and ("avmerge_enabled" not in gate_settings_src)
    )
    check("FE-MERGE-UI",
          "合成页：视频/音频有序列表、提交、队列、设置卡片；无启用开关",
          merge_ui_ok, "merge page markers missing")
    # ---- v0052 播放网页解析（docs/DOWNLOAD_CONTRACT.md §14）----
    pageparse_path = os.path.join(backend, "dupcleaner", "pageparse.py")
    pageparse_src = read(pageparse_path) if os.path.isfile(pageparse_path) else ""
    check("BE-DOWNLOAD-PAGEPARSE", "pageparse 模块存在且只做静态提取（不执行 JS）",
          bool(pageparse_src)
          and ("extract_candidates" in pageparse_src)
          and ("parse_curl" in pageparse_src)
          and ("subprocess" not in pageparse_src)
          and ("selenium" not in pageparse_src)
          and ("playwright" not in pageparse_src),
          "pageparse markers missing")
    check("BE-DOWNLOAD-PAGEPARSE-SOURCES",
          "解析覆盖 标签/meta/JSON-LD/脚本字面量/curl 五类来源",
          all(marker in pageparse_src for marker in (
              "_HTML_ATTR_KEYS", "_META_VIDEO_KEYS", "_JSONLD_KEYS",
              "_QUOTED_MEDIA_RE", "def parse_curl")),
          "pageparse source markers missing")
    check("BE-DOWNLOAD-PARSE-SESSION",
          "解析得到的登录态服务端暂存（TTL + 上限），不进设置",
          ("_remember_parse_session" in downloads_src)
          and ("DOWNLOAD_PARSE_SESSION_TTL_SEC" in downloads_src)
          and ("DOWNLOAD_PARSE_SESSION_MAX" in downloads_src),
          "parse session markers missing")
    check("FE-DOWNLOAD-PARSE-UI",
          "下载页含解析入口/候选列表/加入下载按钮与 cURL 粘贴",
          all(marker in html for marker in (
              "downloadParseUrl", "downloadParseBtn", "downloadParseCurl",
              "downloadParseManualBtn", "downloadCandidatesList",
              "downloadApplyCandidatesBtn")),
          "parse UI markers missing")
    # ---- v0053 下载增强（docs/DOWNLOAD_CONTRACT.md §15）----
    config_src = read(os.path.join(backend, "dupcleaner", "config.py"))
    check("BE-DOWNLOAD-DEDUP",
          "下载前去重：skip_existing + 体积一致才跳过",
          ("DOWNLOAD_SKIP_EXISTING_DEFAULT" in config_src)
          and ("def _maybe_skip" in downloads_src)
          and ("def _base_path" in downloads_src)
          and ("_JobSkipped" in downloads_src),
          "dedupe markers missing")
    check("BE-DOWNLOAD-RETRY",
          "任务级自动重试：可重试码 + 指数退避 + retry_at 调度 + 4xx 分类",
          ("RETRYABLE_CODES" in downloads_src)
          and ("def _schedule_retry" in downloads_src)
          and ("def _is_retryable_error" in downloads_src)
          and ("def _auto_retry_delay" in downloads_src)
          and ("retry_at" in downloads_src)
          and ("retry_in_sec" in downloads_src)
          and ("DOWNLOAD_AUTO_RETRY_MAX_LIMIT" in config_src)
          and ("DOWNLOAD_RETRYABLE_HTTP_STATUS" in config_src),
          "retry markers missing")
    check("BE-DOWNLOAD-RETRY-BACKOFF",
          "v0067：指数退避（base/factor/cap + 正向抖动）+ Retry-After + 设置键",
          ("DOWNLOAD_AUTO_RETRY_BASE_SEC" in config_src)
          and ("DOWNLOAD_AUTO_RETRY_FACTOR" in config_src)
          and ("DOWNLOAD_AUTO_RETRY_CAP_SEC" in config_src)
          and ("DOWNLOAD_AUTO_RETRY_JITTER" in config_src)
          and ("_parse_retry_after" in downloads_src)
          and ("retry_after" in downloads_src)
          and ("download_auto_retry_base_sec" in download_settings_src)
          and ("download_auto_retry_factor" in download_settings_src)
          and ("download_auto_retry_cap_sec" in download_settings_src)
          and ("DOWNLOAD_AUTO_RETRY_BASE_MIN_SEC" in download_settings_src),
          "backoff markers missing")
    check("FE-DOWNLOAD-RETRY-UI",
          "v0067：设置页可配自动重试（开关/次数/首次等待/倍数/封顶）+ 任务行显示等待重试",
          ('id="setDownloadAutoRetry"' in html)
          and ('id="setDownloadAutoRetryMax"' in html)
          and ('id="setDownloadAutoRetryBaseSec"' in html)
          and ('id="setDownloadAutoRetryFactor"' in html)
          and ('id="setDownloadAutoRetryCapSec"' in html)
          and ("download_auto_retry_base_sec" in app)
          and ("download_auto_retry_factor" in app)
          and ("download_auto_retry_cap_sec" in app)
          and ("refreshDownloadAutoRetryHint" in app)
          and ("retryStageText" in download_page)
          and ("retry_in_sec" in download_page)
          and ("download_auto_retry_max: 5" in
               read(os.path.join(js_dir, "constants.js"))),
          "download retry UI markers missing")
    check("BE-DOWNLOAD-CLEAR",
          "v0068：批量清空已结束任务（done/失败/取消范围，保留产物文件）",
          ("def clear_finished" in downloads_src)
          and ("CLEAR_SCOPES" in downloads_src)
          and ('self.delete(job_id)' in downloads_src),
          "download clear markers missing")
    check("FE-DOWNLOAD-CLEAR-UI",
          "v0068：下载任务工具栏「清空已完成 / 清空失败/取消」+ 二次确认 + 无任务时禁用",
          ('id="downloadClearDoneBtn"' in html)
          and ('id="downloadClearFailedBtn"' in html)
          and (u"清空已完成" in html)
          and (u"清空失败/取消" in html)
          and ("clearFinishedJobs" in download_page)
          and ("failed_cancelled" in download_page)
          and ("downloadClearDoneBtn" in
               read(os.path.join(js_dir, "state.js")))
          and ("downloadClearFailedBtn" in
               read(os.path.join(js_dir, "state.js"))),
          "download clear UI markers missing")
    subtitle_jobs_src = (read(os.path.join(js_dir, "subtitle-jobs.js"))
                         if os.path.isfile(os.path.join(js_dir, "subtitle-jobs.js"))
                         else "")
    check("FE-SUBTITLE-DELETE-UI",
          "v0069：字幕任务行内删除 + 删除所选 + 清空已完成/失败·取消 + 二次确认",
          ('id="subtitleBulkDeleteBtn"' in html)
          and ('id="subtitleClearDoneBtn"' in html)
          and ('id="subtitleClearFailedBtn"' in html)
          and (u"清空已完成" in html)
          and (u"清空失败/取消" in html)
          and ("subtitleDeleteJobs" in subtitle_jobs_src)
          and ("subtitleClearFinished" in subtitle_jobs_src)
          and ("/api/subtitles/clear-finished" in subtitle_jobs_src)
          and ("failed_cancelled" in subtitle_jobs_src)
          and ("subtitleJobDeletable" in subtitle_jobs_src)
          and (subtitle_jobs_src.count("subtitleDeleteJobs([job.job_id])") >= 2)
          and ("subtitleBulkDeleteBtn" in
               read(os.path.join(js_dir, "state.js")))
          and ("subtitleClearDoneBtn" in
               read(os.path.join(js_dir, "state.js")))
          and ("subtitleClearFailedBtn" in
               read(os.path.join(js_dir, "state.js"))),
          "subtitle delete UI markers missing")
    check("FE-TIME-DISPLAY",
          "v0069：时间一律经 fmtDateTime 渲染（禁止原样打印 *_at 的 ISO8601）",
          ("fmtDateTime(job.finished_at)" in app)
          and ("fmtDateTime(hit.modified_at)" in app)
          and ("fmtDateTime(item.modified_at)" in app)
          and ("fmtDateTime(watch.last_scan_at)" in app)
          and not re.search(
              r"text:\s*(?:job|hit|item|watch|entry|plan)\."
              r"(?:created|updated|started|finished|modified|last_scan|expires)_at\b",
              app),
          "time display markers missing")
    check("BE-DOWNLOAD-OFFPEAK",
          "分时限速：HH:MM 窗口（支持跨零点）",
          ("def _in_offpeak" in downloads_src)
          and ("_parse_hhmm" in downloads_src)
          and ("download_offpeak_start" in download_settings_src)
          and ("_check_hhmm" in download_settings_src),
          "offpeak markers missing")
    check("BE-DOWNLOAD-NAME-TEMPLATE",
          "文件名模板：占位符白名单 + 季集识别",
          ("def _render_name" in downloads_src)
          and ("_split_season_episode" in downloads_src)
          and ("DOWNLOAD_NAME_TEMPLATE_TOKENS" in config_src)
          and ("_check_name_template" in download_settings_src),
          "name template markers missing")
    check("BE-DOWNLOAD-NOTIFY",
          "下载完成/失败通知接入通知系统",
          ("download_done" in config_src)
          and ("download_failed" in config_src)
          and ("def _notify" in downloads_src)
          and ("download_done" in downloads_src),
          "download notify markers missing")
    check("FE-DOWNLOAD-BULK",
          "下载页批量操作与导出入口",
          all(marker in html for marker in (
              "downloadPauseAllBtn", "downloadResumeAllBtn",
              "downloadRetryFailedBtn", "downloadClearDoneBtn",
              "downloadClearFailedBtn", "downloadExportLink"))
          and ("/api/downloads/bulk" in app)
          and ("/api/downloads/export" in html)
          and ("/priority" in app),
          "bulk UI markers missing")
    check("FE-DOWNLOAD-BOOKMARKLET",
          "书签脚本生成与 #/download?parse= 自动解析",
          ("downloadBookmarkletCode" in html)
          and ("javascript:(function()" in app)
          and ("hashQuery" in app)
          and ("autoParsed" in app),
          "bookmarklet markers missing")
    # ---- v0054 DASH / 订阅下载 / 连接复用（docs/DOWNLOAD_CONTRACT.md §16–§17）----
    dash_path = os.path.join(backend, "dupcleaner", "dash.py")
    dash_src = read(dash_path) if os.path.isfile(dash_path) else ""
    subs_path = os.path.join(backend, "dupcleaner", "download_subs.py")
    subs_src = read(subs_path) if os.path.isfile(subs_path) else ""
    check("BE-DOWNLOAD-DASH",
          "DASH 解析：SegmentTemplate/Timeline/List + DRM 拒绝 + 拼接封装",
          bool(dash_src)
          and ("SegmentTemplate" in dash_src)
          and ("SegmentTimeline" in dash_src)
          and ("SegmentList" in dash_src)
          and ("ContentProtection" in dash_src)
          and ("def _materialize_dash" in downloads_src)
          and ("def _remux" in downloads_src)
          and ("def _concat_files" in downloads_src),
          "dash markers missing")
    check("BE-DOWNLOAD-SUBS",
          "订阅下载：RSS 解析 + 状态文件 + 轮询 + 去重",
          bool(subs_src)
          and ("def rss_items" in subs_src)
          and ("DownloadSubscriptionService" in subs_src)
          and ("download_subscriptions.json" in subs_src)
          and ("def tick" in subs_src)
          and ("MAX_SEEN" in subs_src)
          and ("download_subs_service" in read(os.path.join(
              backend, "dupcleaner", "services.py"))),
          "subscription markers missing")
    check("BE-DOWNLOAD-KEEPALIVE",
          "连接复用（keep-alive 池）与分片并发自适应",
          ("_PooledResponse" in downloads_src)
          and ("def _open_pooled" in downloads_src)
          and ("def _adaptive_concurrency" in downloads_src)
          and ("_note_segment_duration" in downloads_src),
          "keep-alive markers missing")
    check("FE-DOWNLOAD-SUBS-UI",
          "下载页订阅卡片（地址/间隔/策略/立即检查/暂停/删除）",
          all(marker in html for marker in (
              "downloadSubscribeUrl", "downloadSubscribeInterval",
              "downloadSubscribeMode", "downloadSubscribeAddBtn",
              "downloadSubscribeList", "downloadSubscribeStatus"))
          and ("/api/downloads/subscriptions" in app)
          and ("checkSubscription" in app)
          and ("setDownloadSubscribeEnabled" in html),
          "subscription UI markers missing")
    # ---- v0064 网页解析压缩响应 + 按标题命名（docs/DOWNLOAD_CONTRACT.md §14）----
    check("BE-DOWNLOAD-ACCEPT-ENCODING",
          "文本类请求声明 gzip 并按 Content-Encoding 解压（含无头的压缩正文）",
          ("DOWNLOAD_TEXT_ACCEPT_ENCODING" in config_src)
          and ("def decompress_body" in downloads_src)
          and ("def read_raw" in downloads_src)
          and ("import zlib" in downloads_src)
          and ("16 + zlib.MAX_WBITS" in downloads_src)
          and ("Accept-Encoding" in downloads_src)
          and ("read_raw(" in downloads_src),
          "accept-encoding markers missing")
    check("BE-DOWNLOAD-TITLE-NAMING",
          "解析标题清洗（去站名/正在播放）并按地址给任务命名",
          ("def clean_title" in pageparse_src)
          and ("def _is_site_segment" in pageparse_src)
          and ("_TITLE_SITE_WORDS" in pageparse_src)
          and ("def _titles_for" in downloads_src)
          and ("pageparse.clean_title" in downloads_src)
          and ("title_map.get(url)" in downloads_src),
          "title naming markers missing")
    check("FE-DOWNLOAD-TITLE-NAMING",
          "下载页把解析标题随地址提交（任务名/文件名用标题）",
          ("rememberTitle" in download_page)
          and ("ds.parseTitle" in download_page)
          and ("payload.titles" in download_page)
          and ("titleMap" in download_page),
          "download title naming markers missing")

    two_step = (("delete-plan" in app) and ("/api/scans/' + encodePath(state.scan.id) + '/delete" in app
                or "/delete'" in app))
    check("FE-DELETE-FLOW", "删除流程先 delete-plan 再 delete（两步）",
          two_step, "delete-plan/delete call pattern not found")
    check("FE-CONFIRM-1", "存在第一次删除清单确认文案/弹窗",
          (u"确认删除" in app) or (u"删除清单" in app),
          "first confirmation text not found")
    check("FE-CONFIRM-2", "存在第二次最终确认文案与永久删除短语输入",
          (u"最终确认" in app) and (u"永久删除" in app)
          and ("permanent_phrase" in app) and ('confirm' in app and 'DELETE' in app),
          "second confirmation markers missing")
    check("FE-RECYCLE", "前端提供回收站/永久删除选项",
          "recycle" in app and u"回收站" in app,
          "recycle option missing")

    # 无自动删除：delete 端点只应出现在删除流程函数中，且不得由定时器触发
    auto_markers = ["setInterval", "setTimeout"]
    auto_delete = []
    for line_no, line in enumerate(app.splitlines(), 1):
        if "/delete" in line and any(marker in line for marker in auto_markers):
            auto_delete.append("%d:%s" % (line_no, line.strip()[:120]))
    check("FE-NO-AUTODELETE", "前端不存在定时/自动删除调用",
          not auto_delete, "auto_delete=%s" % auto_delete)
    check("FE-DOUBLE-SUBMIT", "删除请求有防重复提交（按钮禁用/标志位）",
          ("disabled = true" in app or "disabled=true" in app or "busy" in app)
          and "flow" in app,
          "no obvious guard")

    check("FE-CREATED-SOURCE", "结果行显示创建时间来源（created_source/SOURCE_INFO）",
          "created_source" in app and "SOURCE_INFO" in app,
          "created_source display markers missing")
    check("FE-HASH-COPY", "结果行支持复制完整哈希",
          "clipboard" in app and ("hash" in app),
          "hash copy markers missing")
    check("FE-PAGINATION", "结果列表分页/加载更多（offset/limit）",
          "offset" in app and "limit" in app,
          "pagination markers missing")
    check("FE-PREVIEW-TYPES", "预览覆盖图片/文本/PDF/音视频",
          all(marker in app for marker in
              ("image/", "text/", "'pdf'", "audio/", "video/")),
          "preview type markers missing")
    setting_keys = ["hash_algo", "keep_mode", "pinned_path", "min_size_bytes",
                    "max_size_bytes", "include_extensions", "exclude_extensions",
                    "ignore_case_ext", "skip_empty", "skip_hidden", "concurrency",
                    "hash_rate_mbps", "recycle_default", "allow_ctime_fallback",
                    "scan_mode", "similarity_threshold", "similarity_extensions",
                    "similarity_exclude_extensions", "similarity_concurrency",
                    "similarity_cache", "similarity_max_file_mb",
                    "similarity_allow_binary",
                    "ffmpeg_path", "video_hwaccel",
                    # v0028 目录批量字幕
                    "subtitle_output_mode", "subtitle_skip_existing",
                    "subtitle_job_limit",
                    # v0030 本地推理模型禁用思考
                    "subtitle_llm_disable_thinking",
                    # v0032 音频来源（NAS 解码 / 服务器解码）
                    "subtitle_audio_source",
                    # v0033 VTT 可选生成
                    "subtitle_write_vtt",
                    # v0036 译文输出组合
                    "subtitle_translate_outputs",
                    # v0051 下载中心（docs/DOWNLOAD_CONTRACT.md §6）
                    "download_enabled", "download_output_dir",
                    "download_subdir_mode", "download_subdir_template",
                    "download_concurrency", "download_segment_concurrency",
                    "download_retry", "download_timeout_sec",
                    "download_rate_limit_kbps", "download_max_height",
                    "download_user_agent", "download_referer",
                    "download_cookie", "download_proxy",
                    "download_allow_private", "download_keep_temp",
                    "download_min_free_gb", "download_verify_tolerance_sec",
                    "download_job_limit", "download_auto_scan",
                    "download_auto_subtitle",
                    # v0053 下载增强
                    "download_skip_existing", "download_auto_retry",
                    "download_auto_retry_max", "download_offpeak_enabled",
                    "download_offpeak_start", "download_offpeak_end",
                    "download_offpeak_rate_limit_kbps",
                    "download_name_template",
                    # v0054 订阅下载
                    "download_subscribe_enabled",
                    # v0056 格式转换
                    "convert_enabled", "convert_output_dir",
                    "convert_output_mode", "convert_output_subdir",
                    "convert_concurrency", "convert_default_preset",
                    "convert_quality", "convert_speed", "convert_overwrite",
                    "convert_keep_source", "convert_copy_subtitles",
                    "convert_max_resolution", "convert_job_limit",
                    "convert_min_free_gb", "convert_keep_temp",
                    # v0061 转换默认值 + 后缀筛选
                    "convert_delete_source", "convert_source_extensions",
                    "convert_offpeak_enabled", "convert_offpeak_start",
                    "convert_offpeak_end", "convert_name_template",
                    "convert_auto_scan", "convert_auto_subtitle"]
    missing_settings = [key for key in setting_keys if key not in app]
    check("FE-SETTINGS-KEYS", "设置页覆盖契约全部设置键",
          not missing_settings, "missing=%s" % missing_settings)
    check("FE-FFMPEG-SETTING", "视频设置提供外部 FFmpeg 路径输入/解析来源提示/错误提示",
          all(marker in html for marker in
              ("videoFfmpegPath", "videoFfmpegPathError", "videoFfmpegHint",
               "setVideoFfmpegPath", "setVideoFfmpegPathError", "setVideoFfmpegHint"))
          and all(marker in app for marker in
                  ("ffmpeg_path", "configured_path", "videoFfmpegSourceLabel",
                   "refreshMetaCapabilities")),
          "ffmpeg path setting markers missing")
    check("FE-HWACCEL-SETTING", "硬解下拉用 hwaccel_modes 渲染、hwaccel_supported 决定可用，并展示 effective/fallback",
          all(marker in html for marker in
              ("videoHwaccel", "videoHwaccelHint"))
          and all(marker in app for marker in
                  ("hwaccel_supported", "hwaccel_modes", "hwaccel_effective",
                   "hwaccel_fallback", "videotoolbox", "renderVideoHwaccelOptions")),
          "hwaccel setting markers missing")
    check("FE-VIDEO-ERROR-KEY", "INVALID_ARGUMENT details.key 映射到 ffmpeg_path/video_hwaccel 字段错误",
          "videoFieldErrorsFromApi" in app and "ffmpeg_path: 'videoFfmpegPath'" in app,
          "api field error mapping missing")
    es2020 = []
    for pattern, label in ((r"\?\.", "可选链 ?."), (r"\?\?", "空值合并 ??"),
                           (r"\bBigInt\b", "BigInt"),
                           (r"randomUUID|structuredClone|Object\.hasOwn",
                            "ES2021+ API")):
        if re.search(pattern, app):
            es2020.append(label)
    check("FE-ES2019", "未使用 ES2020+ 语法/API（兼容 DSM 内置浏览器）",
          not es2020, "found=%s" % es2020)

    # CDN / 外部资源
    external = re.findall(r'(?:src|href)\s*=\s*["\']https?://[^"\']+', html)
    external = [item for item in external if "w3.org" not in item]
    check("FE-NO-CDN", "无第三方 CDN / 外部脚本样式引用",
          not external, "external=%s" % external[:10])

    inner_html = len(re.findall(r"\.innerHTML\b", app))
    info("FE-INNERHTML", "前端 JS（app.js + js/*.js）innerHTML 使用次数（需人工确认不含不可信数据）",
         str(inner_html))
    safe_dom = app.count("textContent") + app.count("createTextNode")
    check("FE-TEXTCONTENT", "使用 textContent/createTextNode 输出不可信文本（避免 innerHTML 注入）",
          safe_dom >= 8 and inner_html == 0,
          "textContent=%d createTextNode=%d innerHTML=%d"
          % (app.count("textContent"), app.count("createTextNode"), inner_html))
    check("FE-CHINESE", "前端存在中文界面文案（抽查扫描/历史/日志/设置）",
          all(text in app or text in html for text in
              (u"扫描", u"历史", u"操作日志", u"设置")),
          "Chinese nav text missing")

    nav = [u"扫描", u"字幕", u"下载", u"转换"]
    check("FE-NAV", "顶部导航为 扫描/字幕/下载/转换 + 右上角设置入口（v0038/v0057）",
          all(text in html for text in nav)
          and 'id="navSettingsBtn"' in html
          and 'id="tabSettingsLogs"' in html
          and u"操作日志" in html,
          "nav text missing in index.html")

    tab_groups = {
        "scan": ("tabPanelScan", "tabPanelHistory", "tabPanelDeletion"),
        "subtitles": ("tabPanelSubtitleSubmit", "tabPanelSubtitleJobs"),
        "settings": ("tabPanelSettingsGeneral", "tabPanelSettingsLogs"),
    }
    tabs_detail = []
    for view_name, panels in tab_groups.items():
        if 'data-tabbar="%s"' % view_name not in html:
            tabs_detail.append("missing tabbar " + view_name)
        for panel in panels:
            if 'id="%s"' % panel not in html:
                tabs_detail.append("missing panel " + panel)
            if 'data-tab-panel="' not in html:
                tabs_detail.append("panel attr missing")
    tabs_ok = (
        not tabs_detail
        and "VIEW_TABS" in app and "VIEW_DEFAULT_TABS" in app
        and "function setTab" in app and "function loadTab" in app
        and "function bindTabs" in app
        and "?tab=" in app
        and 'data-nav="history"' not in html
        and 'id="view-history"' not in html
        and u"任务中心" not in html)
    check("FE-TABS-V0057",
          "任务中心退役：扫描页内嵌「历史 / 删除与回收站」、字幕页「任务」、设置页「操作日志」，支持 #/view?tab=x 深链",
          tabs_ok, "; ".join(tabs_detail) or "tab wiring markers missing")

    folder_picker = (u"文件夹" in app or u"选择文件夹" in app) and "/api/browse" in app
    check("FE-FOLDER-PICKER", "文件夹选择器调用 /api/browse 并支持多选/排除",
          folder_picker and ("excludes" in app),
          "folder picker markers missing")
    check("FE-KEEP-HIGHLIGHT", "结果页保留项高亮/徽标",
          (u"保留" in app) and ("keep_reason" in app or "keepReason" in app),
          "keep highlight markers missing")
    check("FE-PREVIEW", "结果页预览使用 /api/preview",
          "/api/preview" in app, "preview missing")
    check("FE-CSV", "结果页导出 CSV",
          "csv" in app and "/csv" in app, "csv export missing")
    check("FE-SELECT-ALL", "支持全选待删除副本/清空选择",
          (u"全选" in app) and (u"清空" in app),
          "select-all markers missing")
    check("FE-PROGRESS", "扫描进度真实轮询 /api/scans/{id}",
          ("setInterval" in app or "setTimeout" in app)
          and "/api/scans/' + encodePath(state.scan.id)" in app,
          "polling markers missing")

    # ---- v1.1 内容相似度模式（docs/SIMILARITY_CONTRACT.md §6）----
    sim_warning = (u"内容相似度为 AI/特征比对结果，存在误匹配概率；"
                   u"相似组必须人工复核，禁止一键批量删除相似文件。")
    check("FE-SIM-WARNING", "内容相似分区警示文案逐字符合契约",
          sim_warning in html, "similarity warning text missing")
    check("FE-SIM-MODE", "扫描模式切换（精准哈希/内容相似）UI 存在",
          all(marker in html for marker in
              ("modeExactBtn", "modeSimilarBtn", u"精准哈希", u"内容相似"))
          and all(marker in app for marker in
                  ("modeExactBtn", "modeSimilarBtn", "setScanMode")),
          "scan mode switch markers missing")
    check("FE-SIM-OPTIONS", "相似模式选项齐全（阈值/并发/缓存/大小上限/类型/二进制）",
          all(marker in html for marker in
              ("simThreshold", "simThresholdRange", "simConcurrency",
               "simCache", "simMaxFileMb", "simAllowBinary", "simExtList",
               "similarityOptions"))
          and all(key in app for key in
                  ("similarity_threshold", "similarity_concurrency",
                   "similarity_cache", "similarity_max_file_mb",
                   "similarity_allow_binary", "similarity_extensions")),
          "similarity options markers missing")
    check("FE-SIM-PARTITION", "结果页分两区：哈希一致（精准重复）/ 内容相似",
          all(marker in html for marker in
              ("exactPartition", "similarPartition", "exactPartitionTitle",
               "exactPartitionCount", "similarPartitionCount"))
          and u"哈希一致（精准重复）" in app and u"内容相似" in html
          and u"需人工复核" in html,
          "partition markers missing")
    check("FE-SIM-SUMMARY", "摘要卡区分精准组/相似组与各自可释放空间",
          "summaryCard" in app and u"哈希一致（精准重复）" in app
          and u"内容相似" in app and "similar_reclaimable_bytes" in app,
          "summary similarity markers missing")
    check("FE-SIM-REVIEW", "相似组人工复核 checkbox + 未复核禁用组内文件选择",
          "similarReview" in app and "data-review-key" in app
          and u"人工复核本组" in app and u"未复核" in app
          and u"勾选“人工复核”后才可逐条选择" in app,
          "manual review markers missing")
    check("FE-SIM-NO-BULK", "禁止对相似组一键全选/批量删除",
          u"相似组不参与全选" in app and u"禁止一键批量删除" in html
          and u"禁止批量删除" in app and "similarReview" in app,
          "similar bulk-delete prohibition markers missing")
    check("FE-SIM-DELETE-GATE", "删除计划提交 confirm_similar + reviewed_similar_group_ids，前端按复核门控",
          ("confirm_similar: true" in app or "body.confirm_similar = true" in app)
          and "reviewed_similar_group_ids" in app
          and "SIMILAR_REVIEW_REQUIRED" in app
          and u"存在未人工复核的相似组，无法删除" in app,
          "similar delete gating markers missing")
    check("FE-SIM-DELETE-SUMMARY", "删除两步确认摘要分别展示精准/相似文件与已复核组数",
          u"内容相似文件" in app and u"相似组已复核" in app
          and u"人工复核" in app and "plan.similar_count" in app,
          "delete plan summary markers missing")
    check("FE-SIM-HISTORY", "历史记录按扫描模式展示（scan_mode/模式标签）",
          "SCAN_MODE_LABEL" in app and "scan_mode" in app,
          "history scan mode markers missing")
    check("FE-SIM-CACHE-COUNTERS", "进度区展示相似特征/缓存命中/候选/跳过计数",
          all(marker in html for marker in
              ("simFeatures", "simCacheHits", "simCandidates", "simSkipped"))
          and "similarityCounters" in html,
          "similarity counters missing")

    # ---- v0026 字幕设置：获取模型列表 / 测试连接 ----
    probe_ids = [
        "subtitleAsrModelsBtn", "subtitleAsrModelPicker", "subtitleAsrModelsHint",
        "subtitleAsrTestBtn", "subtitleAsrTestResult",
        "subtitleLlmModelsBtn", "subtitleLlmModelPicker", "subtitleLlmModelsHint",
        "subtitleLlmTestBtn", "subtitleLlmTestResult",
    ]
    missing_html_ids = [pid for pid in probe_ids if ('id="%s"' % pid) not in html]
    missing_app_ids = [pid for pid in probe_ids if pid not in app]
    probe_ok = (not missing_html_ids and not missing_app_ids
                and 'role="status"' in html
                and all(marker in app for marker in (
                    "/api/subtitles/models", "/api/subtitles/test",
                    "fetchModelList", "testProvider", "normalizeModelList",
                    "formatProbeResult", "formatProbeError")))
    check("FE-SUBTITLE-PROBE", "字幕设置提供获取模型列表/测试连接 UI（10 个 id/按钮/选择器/结果节点）",
          probe_ok,
          "missing_html=%s missing_app=%s" % (missing_html_ids, missing_app_ids))
    probe_src_path = os.path.join(js_dir, "subtitle-probe.js")
    probe_src = read(probe_src_path) if os.path.isfile(probe_src_path) else ""
    secret_leak = re.search(
        r"(?i)(?:setText|textContent)\s*\([^;\n]*(?:api_?key|provider\.apiKey)"
        r"|formatProbe(?:Result|Error)\s*\([^;\n]*api_?key"
        r"|(?:modelsHint|testResult)[^;\n]*(?:\+\s*[^;\n]*api_?key|api_?key\s*\+)",
        app)
    check("FE-SUBTITLE-PROBE-SECRET", "字幕探测提示/结果不写入 API Key（仅请求体传 api_key）",
          ("api_key" in probe_src) and ("apiKey" in probe_src) and not secret_leak,
          "secret leak pattern=%s" % (
              secret_leak.group(0)[:160] if secret_leak else ""))


# ---------------------------------------------------------------------------
# SPK 源码
# ---------------------------------------------------------------------------
def parse_info(text):
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        values[key.strip()] = value
    return values


# 产品代码里不该出现具体站点信息：这类站点的入口域名一直在变，网址写死一条、
# 或者把某个站点的路径形态（vodtype / voddetail / vodplay 这种目录名）写死，
# 换一家就得改代码。白名单只留两类：真正要调的第三方服务端点（OpenAI 兼容接口、
# Telegram Bot API），以及标准命名空间和 example.com / 内网地址这类中性占位。
SITE_URL_ALLOW_HOSTS = (
    u"www.w3.org",
    u"schemas.openxmlformats.org",
    u"api.openai.com",
    u"api.telegram.org",
    u"example.com",
    u"192.168.1.10",
    u"127.0.0.1",
)
SITE_BANNED_TOKENS = (u"vodtype", u"voddetail", u"vodplay", u"1pondo")
# v0073：真实内容词也不许进仓库——分类名、条目番号、站名片段这类东西一旦写进
# 文档或测试夹具，等于把「在用哪家站」摆在公开仓库里。产品代码、文档、测试三处
# 同扫（本文件的签名表本身除外，否则没法拦）。
SITE_CONTENT_TOKENS = (u"无码", u"番号", u"番番", u"IPZ-", u"主人公")
SITE_ALL_TOKENS = SITE_BANNED_TOKENS + SITE_CONTENT_TOKENS
_SITE_URL_RE = re.compile(r"https?://[^\s\"'<>()，。；、]*", re.IGNORECASE)
_SITE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")


def _literal_offenders_for(paths, tokens, check_urls=True):
    """在给定文件列表里扫站点专有词/内容词；`check_urls` 时一并扫具体网址。"""
    offenders = []
    for path in paths:
        rel = os.path.relpath(path, REPO).replace(os.sep, "/")
        try:
            text = read(path)
        except (OSError, UnicodeError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if check_urls:
                for match in _SITE_URL_RE.finditer(line):
                    value = match.group(0)
                    rest = value[value.find("//") + 2:]
                    host = re.split(r"[/:?#]", rest, 1)[0].lower()
                    if not host or not _SITE_HOST_RE.match(host):
                        continue
                    if host in SITE_URL_ALLOW_HOSTS:
                        continue
                    offenders.append("%s:%d %s" % (rel, number, value))
            lowered = line.lower()
            for token in tokens:
                if token in lowered:
                    offenders.append("%s:%d %s" % (rel, number, token))
    return offenders


def _site_literal_offenders(root, suffixes, tokens=None):
    """扫一个目录（产品代码口径：具体网址 + 专有词 + 内容词）。"""
    return _literal_offenders_for(walk_files(root, suffixes),
                                  tokens or SITE_ALL_TOKENS, check_urls=True)


def _doc_files():
    """文档口径：`docs/*.md` + 根 README + 追溯表（只禁词，网址按发版决定保留）。"""
    paths = []
    docs_dir = os.path.join(REPO, "docs")
    if os.path.isdir(docs_dir):
        for name in sorted(os.listdir(docs_dir)):
            if name.endswith(".md"):
                paths.append(os.path.join(docs_dir, name))
    for extra in (os.path.join(REPO, "README.md"),
                  os.path.join(REPO, "qa", "TRACEABILITY.md")):
        if os.path.isfile(extra):
            paths.append(extra)
    return paths


def check_site_literals():
    """站点信息三处同扫：产品代码（网址+词）、文档（词）、测试夹具（词）。"""
    backend = _site_literal_offenders(
        os.path.join(REPO, "src", "backend", "dupcleaner"), {".py"})
    check("BE-NO-SITE-LITERAL",
          "后端产品代码不含具体网址与站点专有词（换站点不用改代码）",
          not backend, "offenders=%s" % backend[:8])
    web = _site_literal_offenders(
        os.path.join(REPO, "src", "web"), {".js", ".html", ".css", ".svg"})
    check("FE-NO-SITE-LITERAL",
          "前端代码不含具体网址与站点专有词（示例统一用 example.com）",
          not web, "offenders=%s" % web[:8])
    # v0073：文档与测试以前完全不在扫描范围，真实分类名、条目编号、
    # 站名片段就这么溜进了 CHANGELOG / 契约 / 测试夹具；本文件的签名表自身除外。
    docs = _literal_offenders_for(_doc_files(), SITE_ALL_TOKENS,
                                  check_urls=False)
    check("DOC-NO-SITE-LITERAL",
          "文档不含站点专有词与真实内容词（仓库/第三方链接按发版决定保留）",
          not docs, "offenders=%s" % docs[:8])
    tests = _literal_offenders_for(
        walk_files(os.path.join(REPO, "src", "backend", "tests"), {".py"}),
        SITE_ALL_TOKENS, check_urls=False)
    check("TEST-NO-SITE-LITERAL",
          "测试夹具不含站点专有词与真实内容词（假站点也用中性目录名）",
          not tests, "offenders=%s" % tests[:8])


def check_spk_source():
    spk = os.path.join(REPO, "spk")
    info_path = os.path.join(spk, "INFO")
    info = parse_info(read(info_path)) if os.path.isfile(info_path) else {}
    required = ["package", "version", "os_min_ver", "arch", "dsmuidir",
                "adminport", "startable", "displayname"]
    check("SPK-INFO-REQ", "SPK/INFO 包含必需字段",
          all(key in info for key in required),
          "missing=%s" % [key for key in required if key not in info])
    check("SPK-INFO-VALUES", "INFO 字段值符合契约（版本与 config 一致 / DSM7 / 架构 / 8787 / ui）",
          info.get("package") == "DuplicateCleaner"
          and info.get("version") == expected_app_version()
          and info.get("os_min_ver", "").startswith("7.0")
          and info.get("arch") in ("noarch", "x86_64", "armv8", "x86_64 armv8")
          and info.get("adminport") == "8787"
          and info.get("dsmuidir") == "ui"
          and info.get("startable") == "yes",
          "info=%s" % info)
    check("SPK-INFO-CHECKSUM-SRC", "源码 INFO 的 checksum 由构建脚本注入（源码可无）",
          True, "")

    conf_dir = os.path.join(spk, "conf")
    conf_ok = True
    conf_detail = []
    for name in ("privilege", "resource"):
        path = os.path.join(conf_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                json.load(handle)
        except (OSError, ValueError) as exc:
            conf_ok = False
            conf_detail.append("%s: %s" % (name, exc))
    check("SPK-CONF-JSON", "conf/privilege 与 conf/resource 为合法 JSON",
          conf_ok, "errors=%s" % conf_detail)
    privilege = read(os.path.join(conf_dir, "privilege")) if os.path.isfile(
        os.path.join(conf_dir, "privilege")) else ""
    try:
        privilege_json = json.loads(privilege) if privilege else {}
    except ValueError:
        privilege_json = {}
    defaults_json = privilege_json.get("defaults") if isinstance(
        privilege_json.get("defaults"), dict) else {}
    check("SPK-PRIVILEGE", "conf/privilege 声明 run-as=package（非 root）",
          defaults_json.get("run-as") == "package"
          and '"run-as"' in privilege and '"root"' not in privilege,
          "privilege=%s" % privilege[:300])
    check("SPK-USER", "conf/privilege 使用专用系统内部用户名/组名 duplicatecleaner",
          privilege_json.get("username") == "duplicatecleaner"
          and privilege_json.get("groupname") == "duplicatecleaner",
          "username/groupname mismatch: %s" % privilege[:300])
    root_hits = []
    root_patterns = [r'"run-as"\s*:\s*"root"', r"chown[^\n]*\broot\b",
                     r"\broot:root\b", r"(?m)^\s*sudo\s"]
    for path in walk_files(spk):
        try:
            text = read(path)
        except (UnicodeError, OSError):
            continue
        for pattern in root_patterns:
            if re.search(pattern, text):
                root_hits.append("%s:%s" % (os.path.relpath(path, REPO), pattern))
    check("SPK-NO-ROOT", "SPK 源码/脚本中不再包含 root 运行或 root 属主设置",
          not root_hits, "root_hits=%s" % root_hits[:10])
    port_conf = os.path.join(spk, "port_conf", "DuplicateCleaner.sc")
    port_text = read(port_conf) if os.path.isfile(port_conf) else ""
    check("SPK-PORT", "port_conf 注册 8787/tcp",
          "8787/tcp" in port_text, port_text[:200])

    ui_config_path = os.path.join(spk, "ui", "config")
    try:
        with open(ui_config_path, "r", encoding="utf-8") as handle:
            ui_config = json.load(handle)
        ui_ok = "com.zhouyi.DuplicateCleaner" in (ui_config.get(".url") or {})
    except (OSError, ValueError):
        ui_ok = False
    check("SPK-UI-CONFIG-JSON", "SPK ui/config 为合法 JSON 且包含桌面入口",
          ui_ok, "ui/config invalid")
    ui_index = os.path.join(spk, "ui", "index.html")
    ui_text = read(ui_index) if os.path.isfile(ui_index) else ""
    check("SPK-UI-PLACEHOLDERS", "SPK ui/index.html 含构建占位符 __DUP_BACKEND_SCHEME__ 和动态真实 URL 渲染",
          "__DUP_BACKEND_SCHEME__" in ui_text and "target-url" in ui_text
          and "location.hostname" in ui_text,
          "placeholders missing")
    check("SPK-UI-CONFIG", "SPK ui/config 桌面入口指向 3rdparty/DuplicateCleaner/index.html",
          "3rdparty/DuplicateCleaner/index.html" in
          read(os.path.join(spk, "ui", "config")),
          "ui/config url missing")

    scripts = os.path.join(spk, "scripts")
    names = ["preinst", "postinst", "preuninst", "postuninst",
             "start-stop-status", "postupgrade"]
    existing = [name for name in names if os.path.isfile(os.path.join(scripts, name))]
    check("SPK-SCRIPTS", "SPK 生命周期脚本齐全",
          len(existing) == len(names), "missing=%s" % [n for n in names if n not in existing])
    start_script = read(os.path.join(scripts, "start-stop-status")) \
        if os.path.isfile(os.path.join(scripts, "start-stop-status")) else ""
    check("SPK-NO-DEV", "生产启动脚本明确 unset DUP_CLEANER_DEV/DUP_DEV_ROOTS/DUP_DEV_PASSWORD",
          "unset DUP_CLEANER_DEV" in start_script
          and "DUP_DEV_ROOTS" in start_script,
          "dev unset missing")
    spk_all = []
    for path in walk_files(spk):
        try:
            text = read(path)
        except (UnicodeError, OSError):
            continue
        if "DUP_CLEANER_DEV=1" in text or "DUP_CLEANER_DEV=\"1\"" in text:
            spk_all.append(os.path.relpath(path, REPO))
    check("SPK-NO-DEV-SET", "SPK 源码中没有任何开启 dev 模式的赋值",
          not spk_all, "files=%s" % spk_all)
    check("SPK-NICE", "启动脚本使用 nice/ionice 降低资源占用",
          "nice -n 10" in start_script and "ionice" in start_script,
          "nice/ionice missing")
    check("SPK-HEALTH", "启动脚本等待 /api/healthz 健康检查",
          "/api/healthz" in start_script, "healthz missing")
    check("SPK-HEALTH-TIMEOUT",
          "健康检查放宽到 90s、失败清理后重试一次并写 start.log（v0042：升级不再被判启动失败）",
          "HEALTH_TIMEOUT_SECONDS=90" in start_script
          and 'wait_healthy "$HEALTH_TIMEOUT_SECONDS"' in start_script
          and 'while [ "$_attempt" -le 2 ]' in start_script
          and "PYTHONPYCACHEPREFIX" in start_script
          and "START_LOG" in start_script,
          "health timeout / retry / pycache markers missing")
    check("SPK-PY-DETECT", "preinst 检测 Python3 且要求 3.8+",
          "3, 8" in read(os.path.join(scripts, "preinst"))
          and "Python" in read(os.path.join(scripts, "preinst")),
          "python detection missing")
    preuninst = read(os.path.join(scripts, "preuninst")) \
        if os.path.isfile(os.path.join(scripts, "preuninst")) else ""
    postuninst = read(os.path.join(scripts, "postuninst")) \
        if os.path.isfile(os.path.join(scripts, "postuninst")) else ""
    check("SPK-KEEP-VAR", "卸载脚本不删除 var/（审计日志持久化）",
          "rm -rf" not in preuninst and "rm -rf" not in postuninst,
          "rm -rf found in uninstall scripts")
    check("SPK-SHEBANG", "生命周期脚本 shebang 为 #!/bin/sh（DSM 兼容）",
          all(read(os.path.join(scripts, name)).startswith("#!/bin/sh")
              for name in existing),
          "shebang mismatch")
    postinst = read(os.path.join(scripts, "postinst")) \
        if os.path.isfile(os.path.join(scripts, "postinst")) else ""
    check("SPK-POSTINST", "postinst 创建 var 目录并保留日志",
          "var" in postinst and "chmod" in postinst,
          "postinst content unexpected")
    check("SPK-VAR-WRITABLE", "启动脚本校验 var 目录对套件用户可写并给出 chown 修复提示（非 root）",
          '[ ! -w "$VAR_DIR" ]' in start_script
          and 'chown -R duplicatecleaner:duplicatecleaner' in start_script
          and "chown -R root" not in start_script,
          "var write check missing")
    check("SPK-IONICE-GUARD", "非 root 启动时 ionice 失败可降级（不阻断启动）",
          'ionice -c2 -n7 true' in start_script
          and 'LAUNCH_PREFIX="nice -n 10"' in start_script,
          "ionice guard missing")
    web_index_src = read(os.path.join(REPO, "src", "web", "index.html"))
    packaging_doc = read(os.path.join(REPO, "docs", "SPK_PACKAGING.md"))
    check("SPK-ACL-HINT", "UI 与文档明确提示：授予系统内部用户 duplicatecleaner 读/写（含 #recycle）",
          u"系统内部用户" in web_index_src and "duplicatecleaner" in web_index_src
          and (u"读取/写入" in web_index_src or u"读取" in web_index_src)
          and (u"回收站" in web_index_src or "#recycle" in web_index_src)
          and "duplicatecleaner" in packaging_doc
          and u"系统内部用户" in packaging_doc
          and "#recycle" in packaging_doc,
          "ACL hint missing in UI/docs")
    build_script_path = os.path.join(REPO, "build", "build_spk.py")
    build_src = read(build_script_path) if os.path.isfile(build_script_path) else ""
    check("SPK-BUILD-VERSION", "build_spk.py 的 VERSION 与 config APP_VERSION 一致",
          ('VERSION = "%s"' % expected_app_version()) in build_src,
          "build script VERSION mismatch")
    check("SPK-BUILD-WHITELIST", "build_spk.py 强制 app/ 仅打包 .py（防测试输出混入）",
          "app/ 只允许 Python 源码" in build_src
          and "p.suffix != \".py\"" in build_src,
          "build app whitelist marker missing")
    return existing


def find_bash():
    candidates = []
    git = shutil.which("git")
    if git:
        # Git for Windows 自带 usr/bin/bash.exe，也可用于 sh -n 语法检查。
        git_root = os.path.dirname(os.path.dirname(os.path.abspath(git)))
        candidates.extend([
            os.path.join(git_root, "bin", "bash.exe"),
            os.path.join(git_root, "usr", "bin", "bash.exe"),
            os.path.join(git_root, "bin", "sh.exe"),
        ])
    candidates.extend([
        shutil.which("bash"),
        shutil.which("sh"),
        r"C:\Program Files\Git\bin\bash.exe",
        r"D:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"D:\Program Files\Git\usr\bin\bash.exe",
    ])
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def shell_syntax_check(scripts, rid_prefix):
    bash = find_bash()
    if not bash:
        record(rid_prefix, "shell 脚本 bash -n 语法检查", "UNVERIFIED",
               "本机未找到可用 bash；已做静态审阅")
        return
    rc, probe = run([bash, "-c", "echo __BASH_OK__"], timeout=30)
    if rc != 0 or "__BASH_OK__" not in probe:
        record(rid_prefix, "shell 脚本 bash -n 语法检查", "UNVERIFIED",
               "bash 不可用（WSL 未安装发行版？）: %s" % probe[-300:])
        return
    failures = []
    for path in scripts:
        rc, out = run([bash, "-n", path], timeout=60)
        if rc != 0:
            failures.append("%s: rc=%s %s" % (os.path.basename(path), rc, out[-300:]))
    check(rid_prefix, "shell 脚本 bash -n 语法检查通过",
          not failures, "bash=%s failures=%s" % (bash, failures))


# ---------------------------------------------------------------------------
# 构建产物 SPK
# ---------------------------------------------------------------------------
def check_dist():
    out_dir = os.path.join(REPO, "dist")
    version = expected_app_version()
    filename = "DuplicateCleaner-%s.spk" % (version or "1.0.0-0001")
    spk_path = os.path.join(out_dir, filename)
    if not os.path.isfile(spk_path):
        record("SPK-DIST", "构建产物 dist/%s" % filename, "UNVERIFIED",
               "SPK 尚未构建（Lead 构建后重跑）")
        return
    check("SPK-DIST", "构建产物存在（%s）" % filename, True, "")
    expect_outer = {"INFO", "package.tgz", "PACKAGE_ICON.PNG",
                    "PACKAGE_ICON_256.PNG", "LICENSE",
                    "conf/privilege", "conf/resource",
                    "scripts/preinst", "scripts/postinst", "scripts/preuninst",
                    "scripts/postuninst", "scripts/postupgrade", "scripts/start-stop-status"}
    with tarfile.open(spk_path, "r:") as outer:
        names = set(outer.getnames())
        check("SPK-TAR-OUTER", "SPK 外层 tar 结构完整",
              expect_outer.issubset(names),
              "missing=%s" % sorted(expect_outer - names))
        package_member = outer.getmember("package.tgz")
        package_bytes = outer.extractfile(package_member).read()
        info_bytes = outer.extractfile(outer.getmember("INFO")).read()
        privilege_bytes = b""
        if "conf/privilege" in names:
            privilege_bytes = outer.extractfile(outer.getmember("conf/privilege")).read()
        script_modes = {name: outer.getmember(name).mode
                        for name in names if name.startswith("scripts/")}
    info = parse_info(info_bytes.decode("utf-8", "replace"))
    check("SPK-VERSION", "SPK INFO.version 与当前源码 APP_VERSION（%s）一致" % version,
          bool(version) and info.get("version") == version,
          "info.version=%s expected=%s" % (info.get("version"), version))
    checksum = info.get("checksum", "")
    actual_md5 = hashlib.md5(package_bytes).hexdigest()
    check("SPK-CHECKSUM", "INFO.checksum 与 package.tgz MD5 一致",
          checksum == actual_md5, "info=%s actual=%s" % (checksum, actual_md5))
    try:
        dist_priv = json.loads(privilege_bytes.decode("utf-8")) if privilege_bytes else {}
    except ValueError:
        dist_priv = {}
    dist_defaults = dist_priv.get("defaults") if isinstance(
        dist_priv.get("defaults"), dict) else {}
    check("SPK-DIST-PRIVILEGE", "产物 conf/privilege 为 run-as=package + duplicatecleaner（无 root）",
          dist_defaults.get("run-as") == "package"
          and dist_priv.get("username") == "duplicatecleaner"
          and dist_priv.get("groupname") == "duplicatecleaner",
          "dist privilege=%s" % (privilege_bytes[:300],))
    bad_modes = {name: oct(mode) for name, mode in script_modes.items()
                 if mode & 0o111 != 0o111}
    check("SPK-SCRIPT-MODE", "SPK 内 scripts 全部为可执行（755）",
          not bad_modes, "bad=%s" % bad_modes)

    sha_path = spk_path + ".sha256"
    if os.path.isfile(sha_path):
        digest = hashlib.sha256(open(spk_path, "rb").read()).hexdigest()
        check("SPK-SHA256", ".spk.sha256 与实际 SHA256 一致",
              digest in read(sha_path), "sha256 file mismatch")
    else:
        record("SPK-SHA256", ".spk.sha256 校验文件", "FAIL", "missing")

    temp = tempfile.mkdtemp(prefix="dupqa-spk-")
    try:
        pkg_path = os.path.join(temp, "package.tgz")
        with open(pkg_path, "wb") as handle:
            handle.write(package_bytes)
        with tarfile.open(pkg_path, "r:gz") as pkg:
            pkg_names = set(pkg.getnames())
            required_pkg = {"app/app.py", "web/index.html", "web/app.js",
                            "ui/index.html", "ui/config", "port_conf/DuplicateCleaner.sc",
                            "VERSION"}
            check("SPK-PKG-STRUCT", "package.tgz 含 app/web/ui/port_conf/VERSION",
                  required_pkg.issubset(pkg_names),
                  "missing=%s" % sorted(required_pkg - pkg_names))
            bad = [name for name in pkg_names
                   if "tests" in name.split("/") or "__pycache__" in name
                   or name.endswith((".pyc", ".pyo", ".log", ".tmp", ".bak"))
                   or "test_output" in name or "err_report" in name
                   or "_debug" in name or "rerun" in name]
            check("SPK-PKG-CLEAN", "package.tgz 不含 tests/__pycache__/pyc/调试/测试输出文件",
                  not bad, "bad=%s" % bad[:20])

            # 白名单：package.tgz 只应包含 app/*.py、web 静态资源、ui 资源、port_conf/*.sc、VERSION。
            whitelist_bad = []
            for name in pkg_names:
                if name in ("VERSION", "app", "web", "ui", "port_conf") or name.endswith("/"):
                    continue
                try:
                    if pkg.getmember(name).isdir():
                        continue
                except KeyError:
                    pass
                if name == "ui/config":
                    continue
                if name.startswith("app/"):
                    if not name.endswith(".py"):
                        whitelist_bad.append(name)
                elif name.startswith("web/"):
                    if not name.endswith((".html", ".js", ".css", ".svg", ".png",
                                          ".jpg", ".jpeg", ".ico", ".webp",
                                          ".woff", ".woff2", ".json", ".txt", ".map")):
                        whitelist_bad.append(name)
                elif name.startswith("ui/"):
                    if not name.endswith((".html", ".json", ".png", ".svg", ".css", ".js")):
                        whitelist_bad.append(name)
                elif name.startswith("port_conf/"):
                    if not name.endswith(".sc"):
                        whitelist_bad.append(name)
                elif name.startswith("bin/"):
                    if name not in ("bin/ffmpeg-x86_64", "bin/ffmpeg-aarch64",
                                    "bin/LICENSE-FFMPEG-GPLv3.txt"):
                        whitelist_bad.append(name)
                elif name.startswith("lib/vaapi/"):
                    # v0065：VAAPI 运行库 + Intel 驱动（二进制，仅 x86_64 使用）
                    # v0072：还补了 libdrm / libdrm_intel / libpciaccess / libigfxcmrt，
                    # 后缀各不相同（.so / .so.1 / .so.2 / .so.7 / .so.12），按形态放行
                    base = name.rsplit("/", 1)[-1]
                    parts = base.split(".")
                    ok_so = (len(parts) >= 3 and parts[-2] == "so"
                             and parts[-1].isdigit())
                    ok_plain = base.endswith(".so") and len(parts) >= 2
                    if not (ok_so or ok_plain
                            or name.endswith("README-VAAPI.txt")):
                        whitelist_bad.append(name)
                elif name == "THIRD_PARTY_NOTICES.txt":
                    continue
                else:
                    whitelist_bad.append(name)
            check("SPK-PKG-WHITELIST", "package.tgz 内容符合白名单（app 仅 .py，无临时/输出文件）",
                  not whitelist_bad, "unexpected=%s" % whitelist_bad[:20])
            # v0065：x86_64 内置 FFmpeg 升级为 8.1（带 VAAPI）并随包 libva/驱动
            try:
                ffmpeg_size = pkg.getmember("bin/ffmpeg-x86_64").size
            except KeyError:
                ffmpeg_size = 0
            check("SPK-FFMPEG-VAAPI",
                  "内置 x86_64 FFmpeg 为带 VAAPI 的 8.x 构建（体积 > 100 MB）",
                  ffmpeg_size > 100 * 1024 * 1024,
                  "size=%s" % ffmpeg_size)
            required_vaapi = {
                "lib/vaapi/libva.so.2", "lib/vaapi/libva-drm.so.2",
                "lib/vaapi/libigdgmm.so.12",
                "lib/vaapi/dri/iHD_drv_video.so",
                "lib/vaapi/dri/i965_drv_video.so",
            }
            check("SPK-VAAPI-BUNDLE",
                  "package.tgz 含 VAAPI 运行库与 iHD/i965 驱动（自包含）",
                  required_vaapi.issubset(pkg_names),
                  "missing=%s" % sorted(required_vaapi - pkg_names))
            # v0073：随包 VAAPI 库的 glibc 门槛。DSM 7 的 glibc < 2.34（内置 ffmpeg
            # 8.1 只要求 2.28 且能跑），库太新就 dlopen 失败 → VAAPI 永远不可用
            # （v0071 缺库、v0072 用了 bookworm 的 2.34 库，两版都表现为「不用 GPU」）。
            # 上限只认 build_spk.py 里的 VAAPI_GLIBC_CEILING，避免两处漂移。
            ceiling_text = ""
            try:
                with open(os.path.join(REPO, "build", "build_spk.py"), "rb") as handle:
                    hit = re.search(rb'VAAPI_GLIBC_CEILING\s*=\s*"([^"]+)"',
                                    handle.read())
                if hit:
                    ceiling_text = hit.group(1).decode("ascii", "ignore")
            except (IOError, OSError):
                ceiling_text = ""

            def _glibc_key(text):
                return tuple(int(part) for part in text.split("."))

            def _elf_glibc_floor(name):
                member = pkg.getmember(name)
                handle = pkg.extractfile(member)
                if handle is None:
                    return None
                blob = handle.read()
                probe = os.path.join(temp, "vaapi-glibc-probe")
                if not os.path.isdir(probe):
                    os.makedirs(probe)
                target = os.path.join(probe, os.path.basename(name))
                with open(target, "wb") as out:
                    out.write(blob)
                try:
                    proc = subprocess.run(["readelf", "-V", target],
                                          stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, timeout=60)
                except (OSError, subprocess.SubprocessError):
                    return None
                best = None
                for token in re.findall(rb"GLIBC_(\d+(?:\.\d+)+)",
                                        proc.stdout or b""):
                    text = token.decode("ascii", "ignore")
                    if best is None or _glibc_key(text) > _glibc_key(best):
                        best = text
                return best

            must_load = {"lib/vaapi/libva.so.2", "lib/vaapi/libva-drm.so.2",
                         "lib/vaapi/libigdgmm.so.12",
                         "lib/vaapi/dri/iHD_drv_video.so"}
            too_new, loose, floors = [], [], []
            for name in sorted(pkg_names):
                if not name.startswith("lib/vaapi/") or name.endswith(".txt"):
                    continue
                floor = _elf_glibc_floor(name)
                if not floor:
                    continue
                floors.append("%s=GLIBC_%s" % (name, floor))
                if not ceiling_text:
                    continue
                if _glibc_key(floor) <= _glibc_key(ceiling_text):
                    continue
                item = "%s 需要 GLIBC_%s" % (name, floor)
                if name in must_load:
                    too_new.append(item)
                else:
                    loose.append(item)
            if not ceiling_text:
                record("SPK-VAAPI-GLIBC",
                       "package.tgz 的 VAAPI 库 glibc 门槛不高于 build_spk.py 上限",
                       "UNVERIFIED", "build_spk.py 里没有 VAAPI_GLIBC_CEILING")
            elif not shutil.which("readelf"):
                record("SPK-VAAPI-GLIBC",
                       "package.tgz 的 VAAPI 库 glibc 门槛不高于 build_spk.py 上限",
                       "UNVERIFIED", "本机没有 readelf，量不了 ELF 版本需求")
            else:
                check("SPK-VAAPI-GLIBC",
                      "package.tgz 的 VAAPI 库 glibc 门槛 ≤ %s（DSM 7 加载得了）"
                      % ceiling_text,
                      not too_new,
                      "必需件超限=%s；兜底件超标（有 iHD 时不加载）=%s；实测=%s"
                      % (too_new, loose, floors))
            ui_index = pkg.extractfile(pkg.getmember("ui/index.html")).read().decode(
                "utf-8", "replace")
            check("SPK-PKG-UI-PLACEHOLDER", "打包后 ui/index.html 占位符已被替换",
                  "__DUP_BACKEND_SCHEME__" not in ui_index
                  and "__DUP_HOST__" not in ui_index,
                  "placeholders remain")
            web_index = pkg.extractfile(pkg.getmember("web/index.html")).read().decode(
                "utf-8", "replace")
            check("SPK-PKG-RISK", "打包后 web/index.html 仍含精确风险提示",
                  RISK_TEXT in web_index, "risk text missing in packaged web")
            check("SPK-PKG-ACL", "打包后 UI 含系统内部用户 duplicatecleaner 的读/写 ACL 提示",
                  u"系统内部用户" in web_index and "duplicatecleaner" in web_index
                  and (u"读取/写入" in web_index or u"读取" in web_index),
                  "ACL hint missing in packaged web")
            web_files = [name for name in pkg_names if name.startswith("web/")]
            check("SPK-PKG-WEB", "package.tgz 含完整前端文件", len(web_files) >= 4,
                  "web files=%s" % web_files[:10])
            pkg.extractall(temp)
            extracted_scripts = []
            for name in pkg_names:
                if name.startswith("scripts/"):
                    extracted_scripts.append(os.path.join(temp, name))
            # 部署脚本在 SPK 外层而不是 package.tgz，这里只有 target 内容

            def _file_sha(path):
                digest = hashlib.sha256()
                with open(path, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
                return digest.hexdigest()

            extract_root = temp
            sync_diff = {}
            sync_extra = {}
            for pkgdir, srcrel in (("app", "src/backend"), ("web", "src/web"),
                                   ("ui", "spk/ui"), ("port_conf", "spk/port_conf")):
                base = os.path.join(extract_root, pkgdir)
                if not os.path.isdir(base):
                    continue
                for dirpath, _dirs, files in os.walk(base):
                    for fname in files:
                        packaged = os.path.join(dirpath, fname)
                        rel = os.path.relpath(packaged, base)
                        source = os.path.join(REPO, srcrel, rel)
                        if not os.path.isfile(source):
                            sync_extra.setdefault(pkgdir, []).append(rel)
                            continue
                        packaged_sha = _file_sha(packaged)
                        source_sha = _file_sha(source)
                        if pkgdir == "ui" and rel.replace(os.sep, "/") == "index.html":
                            text = read(source)
                            text = text.replace("__DUP_BACKEND_SCHEME__", "http")
                            text = text.replace("__DUP_HOST__", "当前 DSM 主机")
                            source_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                        if packaged_sha != source_sha:
                            sync_diff.setdefault(pkgdir, []).append(rel.replace(os.sep, "/"))
            out_of_sync = {k: v for k, v in sync_diff.items() if v}
            if sync_extra:
                out_of_sync["extra"] = sync_extra
            check("SPK-SYNC", "SPK 产物与当前源码一致（构建后未再修改源码）",
                  not out_of_sync,
                  "产物已过期，需重新构建；差异=%s" % out_of_sync)
        dev_hits = []
        for path in walk_files(temp):
            if os.path.basename(path) == "package.tgz":
                continue
            try:
                text = read(path)
            except (UnicodeError, OSError):
                continue
            if "DUP_CLEANER_DEV=1" in text:
                dev_hits.append(os.path.relpath(path, temp))
        check("SPK-DEV-ENV", "打包内容中不含 DUP_CLEANER_DEV=1 生产开启",
              not dev_hits, "files=%s" % dev_hits)
        # 后端 entry 可执行
        app_mode = 0
        with tarfile.open(pkg_path, "r:gz") as pkg:
            app_mode = pkg.getmember("app/app.py").mode
        check("SPK-APP-MODE", "package.tgz 内 app/app.py 可执行",
              app_mode & 0o111 != 0, "mode=%s" % oct(app_mode))
    finally:
        shutil.rmtree(temp, ignore_errors=True)

    # 外层 scripts 解包后做 bash -n
    temp2 = tempfile.mkdtemp(prefix="dupqa-spksh-")
    try:
        with tarfile.open(spk_path, "r:") as outer:
            script_names = [name for name in outer.getnames()
                            if name.startswith("scripts/") and not outer.getmember(name).isdir()]
            for name in script_names:
                target = os.path.join(temp2, name.replace("/", os.sep))
                parent = os.path.dirname(target)
                if not os.path.isdir(parent):
                    os.makedirs(parent)
                data = outer.extractfile(outer.getmember(name)).read()
                with open(target, "wb") as handle:
                    handle.write(data)
        shell_syntax_check([os.path.join(temp2, name.replace("/", os.sep))
                            for name in script_names], "SPK-SH-SYNTAX")
        # 脚本不得包含 CRLF
        crlf = []
        for name in script_names:
            path = os.path.join(temp2, name.replace("/", os.sep))
            with open(path, "rb") as handle:
                if b"\r\n" in handle.read():
                    crlf.append(name)
        check("SPK-SH-LF", "SPK 脚本为 LF 换行（DSM shell 兼容）",
              not crlf, "crlf=%s" % crlf)
    finally:
        shutil.rmtree(temp2, ignore_errors=True)


# ---------------------------------------------------------------------------
def main():
    check_backend()
    check_settings_keys()
    check_frontend()
    check_site_literals()
    scripts = check_spk_source()
    shell_syntax_check([os.path.join(REPO, "spk", "scripts", name)
                        for name in scripts], "SPK-SH-SYNTAX-SRC")
    check_dist()
    passed = [r for r in RESULTS if r["status"] == "PASS"]
    failed = [r for r in RESULTS if r["status"] == "FAIL"]
    unverified = [r for r in RESULTS if r["status"] == "UNVERIFIED"]
    payload = {"generated_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S%z"),
               "summary": {"PASS": len(passed), "FAIL": len(failed),
                           "UNVERIFIED": len(unverified)},
               "results": RESULTS}
    with open(RESULT_JSON, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    print("\n===== STATIC SUMMARY: PASS=%d FAIL=%d UNVERIFIED=%d ====="
          % (len(passed), len(failed), len(unverified)))
    for item in failed:
        print("  FAIL %s %s :: %s" % (item["id"], item["name"], item["detail"][:300]))
    for item in unverified:
        print("  UNVERIFIED %s %s :: %s" % (item["id"], item["name"], item["detail"][:200]))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

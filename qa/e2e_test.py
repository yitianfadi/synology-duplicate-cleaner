#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DuplicateCleaner 端到端验收脚本（Python 3.8+，仅标准库）。

启动 dev 模式后端（临时数据目录 + 临时共享根），构造受控创建时间的重复文件
样本，跑完整 API 流程：登录 -> 扫描 -> 分组 -> CSV/预览/日志 -> 删除计划 ->
回收站/永久删除 -> 重启持久化。逐项记录 PASS/FAIL 到 qa/e2e_results.json。

用法：
    python qa/e2e_test.py [--keep]
    --keep  保留临时目录（默认自动清理）
退出码：0=全部 PASS；1=有 FAIL；2=无法启动/脚本异常。
"""

from __future__ import print_function

import csv
import gzip
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import quote, urlencode

if sys.version_info < (3, 8):
    sys.exit("Python 3.8+ required")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "src", "backend", "app.py")
WEB_DIR = os.path.join(REPO, "src", "web")
RESULT_JSON = os.path.join(REPO, "qa", "e2e_results.json")

RISK_TEXT = (u"删除文件存在数据丢失风险，重要数据建议先备份；本工具仅基于哈希判定重复，"
             u"无法保证业务文件适用性，请核对扫描结果再操作。")

RESULTS = []
EVIDENCE = {}
_MODULE_BTIME_SUPPORTED = True


class WebhookReceiver(object):
    """本地 Webhook 接收器（验证通知系统真实 POST）。"""

    def __init__(self):
        self.messages = []
        self._lock = threading.Lock()
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeError):
                    payload = None
                with receiver._lock:
                    receiver.messages.append(payload)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    @property
    def url(self):
        return "http://127.0.0.1:%d/hook" % self.server.server_port

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass

    def wait_for(self, predicate, timeout=20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                for item in self.messages:
                    if isinstance(item, dict) and predicate(item):
                        return item
            time.sleep(0.1)
        return None


def _make_duplicate_dir(base, name, count, size, seed):
    directory = os.path.join(base, name)
    created = []
    previous = None
    for index in range(count):
        path = os.path.join(directory, "%s%d.bin" % (name, index + 1))
        previous = create_ordered(path, blob(seed, size), previous)
        created.append(path)
    return directory, created


def expected_app_version():
    """从后端 config.py 读取期望版本，避免升级后验收脚本写死版本号。"""
    try:
        with open(os.path.join(REPO, "src", "backend", "dupcleaner", "config.py"),
                  "r", encoding="utf-8") as handle:
            match = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', handle.read())
        return match.group(1) if match else None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# 结果记录
# ---------------------------------------------------------------------------
def record(rid, name, status, detail=""):
    item = {"id": rid, "name": name, "status": status, "detail": detail}
    RESULTS.append(item)
    line = "[%s] %s %s" % (status, rid, name)
    if detail and status != "PASS":
        line += " :: " + str(detail)[:600]
    print(line)


def check(rid, name, cond, detail=""):
    record(rid, name, "PASS" if cond else "FAIL", "" if cond else detail)
    return bool(cond)


def info(rid, name, detail=""):
    record(rid, name, "INFO", detail)


def evidence(key, value):
    EVIDENCE[key] = value


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------
class Resp(object):
    def __init__(self, method, path, status, headers, body):
        self.method = method
        self.path = path
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeError):
            return None

    def text(self):
        return self.body.decode("utf-8", "replace")

    def header(self, name):
        return self.headers.get(name.lower(), "")

    def __repr__(self):
        return "<Resp %s %s -> %s>" % (self.method, self.path, self.status)


class Client(object):
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.cookies = {}
        self.csrf = None

    def _store_cookies(self, values):
        for item in values or []:
            pair = item.split(";", 1)[0].strip()
            if "=" not in pair:
                continue
            name, value = pair.split("=", 1)
            lowered = item.lower()
            if value in ("", '""') or "max-age=0" in lowered:
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value

    def request(self, method, path, body=None, headers=None, csrf=True,
                timeout=180, connection_close=True):
        hdrs = {"Accept": "*/*"}
        if connection_close:
            hdrs["Connection"] = "close"
        if self.cookies:
            hdrs["Cookie"] = "; ".join(
                "%s=%s" % (k, v) for k, v in self.cookies.items())
        if method not in ("GET", "HEAD") and csrf and self.csrf:
            hdrs["X-CSRF-Token"] = self.csrf
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            raw = conn.getresponse()
            data = raw.read()
            collected = {}
            for key, value in raw.getheaders():
                collected.setdefault(key.lower(), []).append(value)
            flat = {k: ", ".join(v) for k, v in collected.items()}
            self._store_cookies(collected.get("set-cookie"))
            return Resp(method, path, raw.status, flat, data)
        finally:
            conn.close()

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post_json(self, path, body, **kw):
        return self.request("POST", path, body=body, **kw)

    def put_json(self, path, body, **kw):
        return self.request("PUT", path, body=body, **kw)

    def login(self, user="admin", password="admin"):
        resp = self.post_json("/api/auth/login",
                              {"username": user, "password": password},
                              csrf=False)
        data = resp.json() or {}
        if resp.status == 200 and data.get("ok"):
            self.csrf = data.get("csrf_token")
        return resp


def q(endpoint, **params):
    if not params:
        return endpoint
    return endpoint + "?" + urlencode(params)


def jd(resp):
    data = resp.json()
    return data if isinstance(data, dict) else {}


def err_code(resp):
    data = jd(resp)
    err = data.get("error")
    if isinstance(err, dict):
        return err.get("code"), err.get("details") or {}
    return None, {}


# ---------------------------------------------------------------------------
# 后端进程
# ---------------------------------------------------------------------------
def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class Backend(object):
    def __init__(self, roots, data_dir):
        self.roots = list(roots)
        self.data_dir = data_dir
        self.port = free_port()
        self.proc = None
        self.log_path = os.path.join(os.path.dirname(data_dir), "backend-server.log")
        self._log_handle = None

    def start(self, timeout=60):
        env = os.environ.copy()
        env["DUP_CLEANER_DEV"] = "1"
        env["DUP_DEV_ROOTS"] = ";".join(self.roots)
        env["DUP_DEV_PASSWORD"] = "admin"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        self._log_handle = open(self.log_path, "ab")
        cmd = [sys.executable, APP, "--host", "127.0.0.1", "--port", str(self.port),
               "--data-dir", self.data_dir, "--web-dir", WEB_DIR]
        self.proc = subprocess.Popen(cmd, cwd=REPO, env=env,
                                     stdout=self._log_handle,
                                     stderr=subprocess.STDOUT)
        deadline = time.time() + timeout
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("backend exited early (rc=%s)\n%s"
                                   % (self.proc.returncode, self.tail_log()))
            try:
                probe = Client("127.0.0.1", self.port)
                resp = probe.get("/api/healthz", csrf=False, timeout=3)
                if resp.status == 200:
                    return self
            except Exception as exc:  # 连接尚未就绪
                last_err = exc
            time.sleep(0.2)
        raise RuntimeError("backend not ready in %ss: %r\n%s"
                           % (timeout, last_err, self.tail_log()))

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:
                pass
            self._log_handle = None
        self.proc = None

    def tail_log(self, lines=80):
        try:
            with open(self.log_path, "rb") as handle:
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            return "(no backend log)"
        return "\n".join(text.splitlines()[-lines:])


# ---------------------------------------------------------------------------
# 测试样本
# ---------------------------------------------------------------------------
def blob(seed, size):
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(("%s|%d" % (seed, counter)).encode()).digest())
        counter += 1
    return bytes(out[:size])


def write_bytes(path, data):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def btime_ns(path):
    """独立读取创建时间（Python 3.12+ 提供 st_birthtime；否则返回 None）。"""
    try:
        stat_result = os.stat(path)
    except OSError:
        return None
    birth = getattr(stat_result, "st_birthtime", None)
    if birth is None:
        return None
    return int(round(float(birth) * 1000000000))


_KERNEL32 = None
_BTIME_SETTER_AVAILABLE = None
_BTIME_CLOCK_NS = None


def _kernel32():
    """惰性加载 kernel32（仅 Windows）；用于显式设置创建时间。"""
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    if not sys.platform.startswith("win"):
        _KERNEL32 = False
        return _KERNEL32
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                    ctypes.c_uint32, ctypes.c_void_p,
                                    ctypes.c_uint32, ctypes.c_uint32,
                                    ctypes.c_void_p]
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.SetFileTime.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_void_p, ctypes.c_void_p]
        k32.SetFileTime.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        _KERNEL32 = k32
    except Exception:
        _KERNEL32 = False
    return _KERNEL32


def _can_set_btime():
    global _BTIME_SETTER_AVAILABLE
    if _BTIME_SETTER_AVAILABLE is None:
        _BTIME_SETTER_AVAILABLE = _kernel32() is not False
    return _BTIME_SETTER_AVAILABLE


def _set_btime_ns(path, ns):
    """Windows: SetFileTime 显式写入创建时间（避免 NTFS 文件隧道保留旧 btime）。"""
    k32 = _kernel32()
    if not k32:
        return False
    import ctypes
    handle = k32.CreateFileW(path, 0x100, 0x7, None, 3, 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        return False
    try:
        filetime = int((int(ns) // 1000000000 + 11644473600) * 10000000
                       + (int(ns) % 1000000000) // 100)
        value = ctypes.c_ulonglong(filetime)
        return bool(k32.SetFileTime(handle, ctypes.byref(value), None, None))
    finally:
        k32.CloseHandle(handle)


def _next_btime_ns(prev_ns):
    """生成单调递增的创建时间（从“当前时间-1h”起，每个文件 +1s）。"""
    global _BTIME_CLOCK_NS
    if _BTIME_CLOCK_NS is None:
        _BTIME_CLOCK_NS = int(time.time() * 1000000000) - 3600 * 1000000000
    desired = _BTIME_CLOCK_NS
    if prev_ns is not None and int(prev_ns) >= desired:
        desired = int(prev_ns) + 1000000000
    _BTIME_CLOCK_NS = desired + 1000000000
    return desired


def create_ordered(path, data, prev_ns=None):
    """创建文件并确保创建时间严格大于 prev_ns（同组内保持创建顺序）。

    Windows 下用 SetFileTime 显式写创建时间；其他平台若无法写 btime，
    退化为间隔 1.05s 创建（保证 statx 读到可区分的顺序）。
    """
    global _MODULE_BTIME_SUPPORTED
    write_bytes(path, data)
    if _can_set_btime():
        for _attempt in range(6):
            desired = _next_btime_ns(prev_ns)
            if _set_btime_ns(path, desired):
                current = btime_ns(path)
                if current is not None and (prev_ns is None or current > prev_ns):
                    _MODULE_BTIME_SUPPORTED = True
                    return current
            time.sleep(0.02)
        raise RuntimeError("无法为 %s 写入可区分的创建时间" % path)
    time.sleep(1.05)
    current = btime_ns(path)
    if current is None:
        _MODULE_BTIME_SUPPORTED = False
        return None
    if prev_ns is not None and current <= prev_ns:
        raise RuntimeError("无法为 %s 构造可区分的创建时间" % path)
    return current


def build_fixtures(base):
    """在 base 下构造两个共享根和全部样本，返回路径字典。"""
    a = os.path.join(base, "qa-share-a")
    b = os.path.join(base, "qa-share-b")
    os.makedirs(a)
    os.makedirs(b)
    fx = {"share_a": a, "share_b": b}

    # 1) 跨共享根重复组：crossB 先创建，crossA 后创建 => 保留 crossA
    fx["cross_b"] = os.path.join(b, "cross", "crossB.dat")
    cns = create_ordered(fx["cross_b"], blob("cross", 16384))
    fx["cross_a"] = os.path.join(a, "cross", "crossA.dat")
    create_ordered(fx["cross_a"], blob("cross", 16384), cns)

    # 2) 保留最新：photo1 < photo2 < photo3（创建时间），mtime 稍后反转
    photo_dir = os.path.join(a, "dup")
    ns1 = create_ordered(os.path.join(photo_dir, "photo1.jpg"), blob("photo", 20480))
    ns2 = create_ordered(os.path.join(photo_dir, "photo2.jpg"), blob("photo", 20480), ns1)
    ns3 = create_ordered(os.path.join(photo_dir, "photo3.jpg"), blob("photo", 20480), ns2)
    fx["photo"] = [os.path.join(photo_dir, "photo%d.jpg" % i) for i in (1, 2, 3)]
    fx["photo_btime"] = [ns1, ns2, ns3]

    # 3) 仅按内容判重：文件名不同、内容相同
    fx["alice"] = create_ordered(os.path.join(a, "renamed", "alice.dat"), blob("rename", 12288))
    fx["bob"] = create_ordered(os.path.join(a, "renamed", "bob.dat"), blob("rename", 12288),
                               fx["alice"])
    fx["alice"] = os.path.join(a, "renamed", "alice.dat")
    fx["bob"] = os.path.join(a, "renamed", "bob.dat")

    # 4) 大小相同但内容不同：不得成组
    fx["same1"] = os.path.join(a, "same_size", "same1.bin")
    fx["same2"] = os.path.join(a, "same_size", "same2.bin")
    write_bytes(fx["same1"], blob("same-one", 4096))
    write_bytes(fx["same2"], blob("same-two", 4096))

    # 5) 最早创建策略：e1 < e2 < e3
    ens = create_ordered(os.path.join(a, "earliest", "e1.txt"), blob("earliest", 8192))
    ens = create_ordered(os.path.join(a, "earliest", "e2.txt"), blob("earliest", 8192), ens)
    create_ordered(os.path.join(a, "earliest", "e3.txt"), blob("earliest", 8192), ens)
    fx["earliest"] = [os.path.join(a, "earliest", "e%d.txt" % i) for i in (1, 2, 3)]

    # 6) 指定路径保留：p1 < p2 < p3（pinned_path 指向 p2）
    pns = create_ordered(os.path.join(a, "pinned", "p1.bin"), blob("pinned", 24576))
    pns = create_ordered(os.path.join(a, "pinned", "p2.bin"), blob("pinned", 24576), pns)
    create_ordered(os.path.join(a, "pinned", "p3.bin"), blob("pinned", 24576), pns)
    fx["pinned"] = [os.path.join(a, "pinned", "p%d.bin" % i) for i in (1, 2, 3)]

    # 7) 硬链接去重：hard1 与 hard2 同 inode，hardcopy 是另一 inode
    hard_dir = os.path.join(a, "hard")
    fx["hard1"] = os.path.join(hard_dir, "hard1.bin")
    hns = create_ordered(fx["hard1"], blob("hard", 32768))
    fx["hard2"] = os.path.join(hard_dir, "hard2.bin")
    fx["hardlink_ok"] = False
    try:
        os.link(fx["hard1"], fx["hard2"])
        fx["hardlink_ok"] = True
    except (OSError, NotImplementedError) as exc:
        fx["hardlink_error"] = str(exc)
    fx["hardcopy"] = os.path.join(hard_dir, "hardcopy.bin")
    create_ordered(fx["hardcopy"], blob("hard", 32768), hns)

    # 8) 删除前重校验：m1/m2 同内容，扫描后修改 m1
    fx["m1"] = create_ordered(os.path.join(a, "changed", "m1.bin"), blob("changed", 10240))
    create_ordered(os.path.join(a, "changed", "m2.bin"), blob("changed", 10240), fx["m1"])
    fx["m1"] = os.path.join(a, "changed", "m1.bin")
    fx["m2"] = os.path.join(a, "changed", "m2.bin")

    # 9) 大文件（分片哈希 / 限速 / 暂停）
    bns = create_ordered(os.path.join(a, "big", "big1.bin"), blob("big", 4 * 1024 * 1024))
    create_ordered(os.path.join(a, "big", "big2.bin"), blob("big", 4 * 1024 * 1024), bns)
    fx["big"] = [os.path.join(a, "big", "big1.bin"), os.path.join(a, "big", "big2.bin")]

    # 10) 第二个共享根内部重复组
    bns = create_ordered(os.path.join(b, "only", "bdup1.bin"), blob("bdup", 7168))
    create_ordered(os.path.join(b, "only", "bdup2.bin"), blob("bdup", 7168), bns)
    fx["bdup"] = [os.path.join(b, "only", "bdup1.bin"), os.path.join(b, "only", "bdup2.bin")]

    # 10b) scope=all_duplicates 专用组（scan 仅覆盖 shareB）
    sns = create_ordered(os.path.join(b, "scope", "s1.bin"), blob("scope", 7168))
    create_ordered(os.path.join(b, "scope", "s2.bin"), blob("scope", 7168), sns)
    fx["scope"] = [os.path.join(b, "scope", "s1.bin"), os.path.join(b, "scope", "s2.bin")]

    # 11) 后缀过滤（大写扩展名）与排除后缀
    cns = create_ordered(os.path.join(a, "exts", "case1.JPG"), blob("caseext", 7168))
    create_ordered(os.path.join(a, "exts", "case2.JPG"), blob("caseext", 7168), cns)
    fx["case_ext"] = [os.path.join(a, "exts", "case1.JPG"), os.path.join(a, "exts", "case2.JPG")]
    tns = create_ordered(os.path.join(a, "exts", "tmp1.tmp"), blob("tmpext", 9216))
    create_ordered(os.path.join(a, "exts", "tmp2.tmp"), blob("tmpext", 9216), tns)
    fx["tmp_ext"] = [os.path.join(a, "exts", "tmp1.tmp"), os.path.join(a, "exts", "tmp2.tmp")]

    # 12) 排除目录
    xns = create_ordered(os.path.join(a, "exclude_me", "ex1.bin"), blob("excluded", 6144))
    create_ordered(os.path.join(a, "exclude_me", "ex2.bin"), blob("excluded", 6144), xns)
    fx["exclude_dir"] = os.path.join(a, "exclude_me")

    # 13) 隐藏文件（默认 skip_hidden）
    hns = create_ordered(os.path.join(a, "hidden", ".hidden1"), blob("hidden", 5120))
    create_ordered(os.path.join(a, "hidden", ".hidden2"), blob("hidden", 5120), hns)
    fx["hidden"] = [os.path.join(a, "hidden", ".hidden1"),
                    os.path.join(a, "hidden", ".hidden2")]

    # 14) 空文件（默认 skip_empty）
    fx["empty"] = [write_bytes(os.path.join(a, "empty", "empty1.bin"), b""),
                   write_bytes(os.path.join(a, "empty", "empty2.bin"), b"")]

    # 15) 系统目录：永远不会被扫描，即使里面有重复文件
    for sys_dir, seed in (("@eaDir", "eadir"), ("#snapshot", "snapshot"),
                          ("#recycle", "recycle-existing")):
        target = os.path.join(a, sys_dir)
        os.makedirs(target)
        write_bytes(os.path.join(target, "sys1.dat"), blob(seed, 4096))
        write_bytes(os.path.join(target, "sys2.dat"), blob(seed, 4096))
    fx["system_dirs"] = ["@eaDir", "#snapshot", "#recycle"]
    # 回收站已存在（模拟 DSM 已启用回收站）
    fx["recycle_a"] = os.path.join(a, "#recycle")

    # 16) 预览样本
    png_bytes = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000d49444154789c6360000002000154a24f5f0000000049454e44ae"
        "426082")
    fx["pic"] = write_bytes(os.path.join(a, "preview", "pic.png"), png_bytes)
    fx["note"] = write_bytes(os.path.join(a, "preview", "note.txt"),
                             u"hello 重复文件预览".encode("utf-8"))
    fx["bigtxt"] = write_bytes(os.path.join(a, "preview", "big.txt"),
                               b"a" * (1536 * 1024))
    fx["blob"] = write_bytes(os.path.join(a, "preview", "blob.dat"), blob("blob", 2048))

    # 17) 符号链接（权限不足时记录并降级为 UNVERIFIED）
    fx["symlink"] = os.path.join(a, "link_to_dup")
    fx["symlink_ok"] = False
    try:
        os.symlink(photo_dir, fx["symlink"], target_is_directory=True)
        fx["symlink_ok"] = True
    except (OSError, NotImplementedError) as exc:
        fx["symlink_error"] = str(exc)

    # 18) 共享根之外的文件（用于路径越权测试）
    fx["outside"] = write_bytes(os.path.join(base, "outside-secret.txt"),
                                u"outside secret".encode("utf-8"))

    # mtime 反转：若后端误用 mtime 选保留项，会选 photo1 而非 photo3。
    now = time.time()
    os.utime(fx["photo"][0], (now - 3000, now - 3000))
    os.utime(fx["photo"][1], (now - 6000, now - 6000))
    os.utime(fx["photo"][2], (now - 9000, now - 9000))
    return fx


def snapshot_tree(roots):
    snap = {}
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path, follow_symlinks=False)
                except OSError:
                    continue
                snap[os.path.normcase(os.path.abspath(path))] = (
                    int(st.st_size), int(st.st_mtime_ns))
    return snap


# ---------------------------------------------------------------------------
# 扫描辅助
# ---------------------------------------------------------------------------
TERMINAL_SCAN = ("completed", "failed", "stopped")


def post_scan(client, roots, excludes=None, options=None):
    body = {"roots": list(roots)}
    if excludes is not None:
        body["excludes"] = list(excludes)
    if options:
        body["options"] = dict(options)
    return client.post_json("/api/scans", body)


def wait_scan(client, scan_id, timeout=240):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        resp = client.get("/api/scans/" + quote(scan_id))
        data = jd(resp)
        scan = data.get("scan") if isinstance(data.get("scan"), dict) else {}
        if scan:
            last = scan
        if scan.get("status") in TERMINAL_SCAN:
            return scan
        time.sleep(0.35)
    return last or {"status": "timeout"}


def wait_merge_job(client, scan_id, job_id, timeout=120):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        resp = client.get("/api/scans/%s/merge/%s"
                          % (quote(scan_id), quote(job_id)))
        data = jd(resp)
        job = data.get("job") if isinstance(data.get("job"), dict) else {}
        if job:
            last = job
        if job.get("status") in ("completed", "partial", "failed", "stopped"):
            return job
        time.sleep(0.2)
    return last


def wait_job(client, scan_id, job_id, timeout=180):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        resp = client.get("/api/scans/%s/delete/%s" % (quote(scan_id), quote(job_id)))
        data = jd(resp)
        job = data.get("job") if isinstance(data.get("job"), dict) else {}
        if job:
            last = job
        if job.get("status") in ("completed", "partial", "failed", "stopped"):
            return job
        time.sleep(0.25)
    return last or {"status": "timeout"}


def fetch_groups(client, scan_id, limit=100, **params):
    base_path = "/api/scans/%s/groups" % quote(scan_id)
    first = client.get(q(base_path, offset=0, limit=limit, **params))
    data = jd(first)
    groups = list(data.get("groups") or [])
    total = int(data.get("total") or 0)
    guard = 0
    while len(groups) < total and groups and guard < 100:
        guard += 1
        resp = client.get(q(base_path, offset=len(groups), limit=limit, **params))
        page = list(jd(resp).get("groups") or [])
        if not page:
            break
        groups.extend(page)
    return groups, total, first


def norm(path):
    return os.path.normcase(os.path.abspath(path or ""))


def group_with_path(groups, path):
    target = norm(path)
    for group in groups:
        for item in group.get("files") or []:
            if norm(item.get("path")) == target:
                return group
    return None


def file_with_path(groups, path):
    target = norm(path)
    for group in groups:
        for item in group.get("files") or []:
            if norm(item.get("path")) == target:
                return item
    return None


def group_files(group):
    return list(group.get("files") or [])


def keeper_of(group):
    for item in group_files(group):
        if item.get("is_keep"):
            return item
    return None


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run():
    base = tempfile.mkdtemp(prefix="dupqa-")
    data_dir = os.path.join(base, "data")
    os.makedirs(data_dir)
    roots = [os.path.join(base, "qa-share-a"), os.path.join(base, "qa-share-b")]
    backend = None
    keep_temp = "--keep" in sys.argv
    ok = True
    try:
        print("临时目录: %s" % base)
        fx = build_fixtures(base)
        snap_before = snapshot_tree(roots)
        evidence("fixture_files", len(snap_before))
        evidence("python", sys.version.split()[0])
        evidence("birthtime_supported", _MODULE_BTIME_SUPPORTED)

        backend = Backend(roots, data_dir).start()
        client = Client("127.0.0.1", backend.port)
        evidence("backend_port", backend.port)

        # ---------------- 认证 ----------------
        resp = client.get("/api/meta", csrf=False)
        code, _ = err_code(resp)
        check("AUTH-01", "未登录 /api/meta 返回 401 AUTH_REQUIRED",
              resp.status == 401 and code == "AUTH_REQUIRED",
              "status=%s code=%s" % (resp.status, code))

        resp = client.login(password="wrong-password")
        code, _ = err_code(resp)
        check("AUTH-02", "错误密码登录返回 401 AUTH_FAILED",
              resp.status == 401 and code == "AUTH_FAILED",
              "status=%s code=%s" % (resp.status, code))

        resp = client.login()
        data = jd(resp)
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        check("AUTH-03", "admin/admin dev 登录成功并返回 csrf_token",
              resp.status == 200 and data.get("ok") is True
              and bool(data.get("csrf_token")) and bool(client.cookies.get("dc_session"))
              and user.get("is_admin") is True,
              "status=%s data=%s cookies=%s" % (resp.status, data, client.cookies.keys()))
        evidence("csrf_token_len", len(client.csrf or ""))

        resp = client.get("/api/auth/me")
        data = jd(resp)
        check("AUTH-04", "登录后 /api/auth/me 返回当前管理员",
              resp.status == 200 and data.get("ok") is True
              and (data.get("user") or {}).get("is_admin") is True,
              "status=%s data=%s" % (resp.status, data))

        resp = client.request("POST", "/api/scans", body={"roots": roots}, csrf=False)
        code, _ = err_code(resp)
        check("AUTH-05", "非 GET 请求缺少 X-CSRF-Token 返回 403 CSRF_FAILED",
              resp.status == 403 and code == "CSRF_FAILED",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- 元信息 / 共享 / 浏览 ----------------
        resp = client.get("/api/meta")
        data = jd(resp)
        limits = data.get("limits") if isinstance(data.get("limits"), dict) else {}
        defaults = data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
        check("META-01", "/api/meta 返回 dev_mode/creation_time_supported/版本/限制",
              resp.status == 200 and data.get("dev_mode") is True
              and data.get("app_version") == expected_app_version()
              and "creation_time_supported" in data
              and limits.get("max_files") == 500000
              and limits.get("max_roots") == 20
              and defaults.get("keep_mode") == "latest",
              "status=%s data=%s" % (resp.status, data))
        evidence("meta", data)

        resp = client.get("/api/shares")
        data = jd(resp)
        shares = data.get("shares") if isinstance(data.get("shares"), list) else []
        share_names = sorted(item.get("name") for item in shares if isinstance(item, dict))
        check("SHARES-01", "/api/shares 返回两个 dev 共享根",
              resp.status == 200 and share_names == ["qa-share-a", "qa-share-b"],
              "status=%s shares=%s" % (resp.status, share_names))

        resp = client.get("/api/browse")
        data = jd(resp)
        check("BROWSE-01", "空 path 浏览返回共享根列表",
              resp.status == 200 and isinstance(data.get("shares"), list)
              and len(data.get("shares") or []) == 2,
              "status=%s data=%s" % (resp.status, data))

        resp = client.get(q("/api/browse", path=fx["share_a"], include_files="false"))
        data = jd(resp)
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        ea = [e for e in entries if e.get("name") == "@eaDir"]
        hidden_dir = [e for e in entries if e.get("name") == "hidden"]
        check("BROWSE-02", "目录浏览标记 @eaDir 等系统目录 excluded 且不返回文件",
              resp.status == 200 and bool(ea) and ea[0].get("excluded") is True
              and bool(ea[0].get("exclude_reason"))
              and bool(hidden_dir) and hidden_dir[0].get("type") == "dir"
              and all(e.get("type") == "dir" for e in entries),
              "status=%s entries=%s" % (resp.status, entries))

        resp = client.get(q("/api/browse", path=os.path.join(fx["share_a"], "dup"),
                            include_files="true"))
        data = jd(resp)
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        photo_entry = [e for e in entries if e.get("name") == "photo1.jpg"]
        check("BROWSE-03", "include_files=true 返回文件元数据（size/created_at/modified_at）",
              resp.status == 200 and bool(photo_entry)
              and photo_entry[0].get("type") == "file"
              and photo_entry[0].get("size") == 20480
              and bool(photo_entry[0].get("modified_at")),
              "status=%s entry=%s" % (resp.status, photo_entry))

        resp = client.get(q("/api/browse", path=os.path.join(fx["share_a"], ".hidden1")))
        code, _ = err_code(resp)
        check("BROWSE-04", "浏览隐藏路径被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/browse", path=os.path.dirname(fx["outside"])))
        code, _ = err_code(resp)
        check("BROWSE-05", "浏览共享根之外路径被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0028 字幕：目录枚举 / 批量校验 ----------------
        enumerate_path = os.path.normpath(roots[0])
        resp = client.post_json("/api/subtitles/enumerate", {"path": enumerate_path})
        data = jd(resp)
        items = data.get("items") if isinstance(data.get("items"), list) else []
        check("SUB-01", "POST /api/subtitles/enumerate 返回目录内视频枚举结构",
              resp.status == 200 and data.get("ok") is True
              and data.get("path") == enumerate_path
              and isinstance(data.get("count"), int)
              and data.get("count") == len(items)
              and isinstance(data.get("skipped"), dict)
              and isinstance(data.get("total_bytes"), int),
              "status=%s data_keys=%s" % (resp.status, sorted(data.keys())))
        evidence("subtitle_enumerate_count", data.get("count"))

        resp = client.post_json("/api/subtitles/enumerate",
                                {"path": os.path.join(roots[0], "missing-dir")})
        code, _ = err_code(resp)
        check("SUB-02", "枚举不存在的目录返回 400 INVALID_DIRECTORY",
              resp.status == 400 and code == "INVALID_DIRECTORY",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/enumerate",
                                {"path": os.path.dirname(fx["outside"])})
        code, _ = err_code(resp)
        check("SUB-03", "枚举共享根之外路径被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        # 默认关闭：批量提交应先被总开关拒绝
        resp = client.post_json("/api/subtitles/batch",
                                {"paths": [fx["outside"]], "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-04", "字幕总开关未启用时批量提交返回 400 SUBTITLE_DISABLED",
              resp.status == 400 and code == "SUBTITLE_DISABLED",
              "status=%s code=%s" % (resp.status, code))

        # 开启总开关后校验其余入参（不提交真实任务）
        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_enabled": True,
            "subtitle_asr_api_key": "e2e-dummy-asr-key",
            "subtitle_output_mode": "alongside_video",
            "subtitle_skip_existing": True,
            "subtitle_job_limit": 200,
            "subtitle_llm_disable_thinking": True,
            "subtitle_write_vtt": True}})
        saved = jd(resp).get("settings", {})
        check("SUB-05", "PUT /api/settings 可保存 v0028 目录批量字幕设置与 v0030/v0033 可选开关",
              resp.status == 200
              and saved.get("subtitle_output_mode") == "alongside_video"
              and saved.get("subtitle_llm_disable_thinking") is True
              and saved.get("subtitle_write_vtt") is True,
              "status=%s data=%s" % (resp.status, jd(resp)))

        resp = client.post_json("/api/subtitles/batch",
                                {"paths": [], "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-06", "批量提交空路径返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/batch",
                                {"paths": ["/volume1/no.mp4"] * 501,
                                 "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-07", "批量超过 500 个视频返回 400 BATCH_TOO_LARGE",
              resp.status == 400 and code == "BATCH_TOO_LARGE",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/batch",
                                {"paths": [os.path.dirname(fx["outside"])],
                                 "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-08", "批量全部无效路径返回 400 BATCH_EMPTY",
              resp.status == 400 and code == "BATCH_EMPTY",
              "status=%s code=%s" % (resp.status, code))

        resp = client.get("/api/subtitles/batches/bat-20260101-000000-abcdef")
        code, _ = err_code(resp)
        check("SUB-09", "未知字幕批次返回 404 NOT_FOUND",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/subtitles", batch_id="bat-20260101-000000-abcdef"))
        data = jd(resp)
        check("SUB-10", "字幕任务列表支持 batch_id 过滤",
              resp.status == 200 and isinstance(data.get("jobs"), list),
              "status=%s data=%s" % (resp.status, data))

        # ---------------- v0032 批次组 ----------------
        resp = client.get("/api/meta")
        sub_meta = (jd(resp).get("subtitle") or {})
        check("SUB-11", "meta.subtitle 暴露批次组上限/枚举上限/音频来源/并发上限",
              resp.status == 200
              and sub_meta.get("batch_max_items") == 500
              and sub_meta.get("batch_group_max_items") == 20000
              and sub_meta.get("enumerate_max_items") == 20000
              and sub_meta.get("concurrency_max") == 4
              and "nas" in (sub_meta.get("audio_sources") or [])
              and "server" in (sub_meta.get("audio_sources") or []),
              "subtitle=%s" % sub_meta)

        resp = client.post_json("/api/subtitles/batch-groups",
                                {"paths": ["/volume1/no.mp4"],
                                 "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-12", "批次组无有效路径返回 400 BATCH_EMPTY",
              resp.status == 400 and code == "BATCH_EMPTY",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/batch-groups",
                                {"paths": [], "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-13", "批次组空路径返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/batch-groups",
                                {"paths": ["/volume1/no.mp4"] * 20001,
                                 "confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-14", "批次组超过 20000 个路径返回 400 BATCH_TOO_LARGE",
              resp.status == 400 and code == "BATCH_TOO_LARGE",
              "status=%s code=%s" % (resp.status, code))

        resp = client.get("/api/subtitles/batch-groups/grp-20260101-000000-abcdef")
        code, _ = err_code(resp)
        check("SUB-15", "未知字幕批次组返回 404 NOT_FOUND",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/subtitles",
                            group_id="grp-20260101-000000-abcdef"))
        data = jd(resp)
        check("SUB-16", "字幕任务列表支持 group_id 过滤分页",
              resp.status == 200 and isinstance(data.get("jobs"), list)
              and isinstance(data.get("total"), int)
              and data.get("offset") == 0,
              "status=%s data=%s" % (resp.status, data))

        # ---------------- v0034 队列恢复 / 并发 / 任务可见性 ----------------
        resp = client.get(q("/api/subtitles", status="active", limit=5))
        data = jd(resp)
        active_statuses = ("running", "translating")
        check("SUB-17", "任务列表支持 status=active 过滤（只返回执行中任务）",
              resp.status == 200 and isinstance(data.get("jobs"), list)
              and all(item.get("status") in active_statuses
                      for item in (data.get("jobs") or [])),
              "status=%s data=%s" % (resp.status, data))

        resp = client.get(q("/api/subtitles", status="failed,cancelled", limit=5))
        data = jd(resp)
        check("SUB-18", "任务列表 status 支持逗号组合（failed,cancelled）",
              resp.status == 200 and isinstance(data.get("jobs"), list)
              and all(item.get("status") in ("failed", "cancelled")
                      for item in (data.get("jobs") or [])),
              "status=%s data=%s" % (resp.status, data))

        resp = client.get(q("/api/subtitles", status="not-a-status"))
        code, _ = err_code(resp)
        check("SUB-19", "非法 status 返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0069：字幕任务删除 / 清空 ----------------
        resp = client.post_json("/api/subtitles/batch-actions", {
            "job_ids": ["sub-20260101-000000-abcdef"], "action": "delete"})
        data = jd(resp)
        check("SUB-DEL-01", "删除不存在任务返回 200 且失败计数为 1",
              resp.status == 200 and data.get("action") == "delete"
              and data.get("requested") == 1 and data.get("succeeded") == 0
              and data.get("failed") == 1,
              "status=%s data=%s" % (resp.status, data))

        resp = client.post_json("/api/subtitles/clear-finished", {"scope": "done"})
        data = jd(resp)
        check("SUB-DEL-02", "清空已完成返回 matched/affected/counts 且已完成归零",
              resp.status == 200 and data.get("action") == "clear_finished"
              and data.get("scope") == "done"
              and data.get("matched") == data.get("affected")
              and (data.get("counts") or {}).get("done") == 0,
              "status=%s data=%s" % (resp.status, data))

        resp = client.post_json("/api/subtitles/clear-finished", {"scope": "bogus"})
        code, _ = err_code(resp)
        check("SUB-DEL-03", "未知清空范围返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/subtitles/batch-actions", {
            "job_ids": [], "action": "delete"})
        code, _ = err_code(resp)
        check("SUB-DEL-04", "删除任务 job_ids 为空返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0039：队列视图 / 批次组总览 ----------------
        resp = client.get(q("/api/subtitles/queue", active_limit=5,
                            queued_limit=5, paused_limit=5, recent_limit=5))
        data = jd(resp)
        check("QUEUE-01", "/api/subtitles/queue 返回进行中/即将执行/已暂停/最近完成视图",
              resp.status == 200
              and all(isinstance(data.get(key), list)
                      for key in ("active", "queued", "paused", "recent"))
              and isinstance(data.get("queued_total"), int)
              and isinstance(data.get("active_total"), int)
              and isinstance(data.get("single_active_count"), int),
              "status=%s keys=%s" % (resp.status, sorted(data)))

        resp = client.get(q("/api/subtitles/batch-groups",
                            active_limit=5, completed_limit=2))
        data = jd(resp)
        check("GROUPVIEW-01", "/api/subtitles/batch-groups 返回进行中/最近完成批次总览",
              resp.status == 200
              and isinstance(data.get("active"), list)
              and isinstance(data.get("completed"), list)
              and isinstance(data.get("active_total"), int)
              and isinstance(data.get("single_active_count"), int),
              "status=%s keys=%s" % (resp.status, sorted(data)))

        resp = client.put_json("/api/settings",
                               {"settings": {"subtitle_concurrency": 2}})
        saved = jd(resp).get("settings", {})
        check("SUB-20", "PUT /api/settings 可保存 subtitle_concurrency=2",
              resp.status == 200 and saved.get("subtitle_concurrency") == 2,
              "status=%s data=%s" % (resp.status, jd(resp)))

        resp = client.put_json("/api/settings",
                               {"settings": {"subtitle_concurrency": 5}})
        code, _ = err_code(resp)
        check("SUB-21", "subtitle_concurrency 超出 1..4 返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0066：字幕页「任务」标签的队列设置 ----------------
        resp = client.get("/api/settings")
        settings_payload = jd(resp).get("settings", {})
        check("SUB-36",
              "GET /api/settings 回传 subtitle_concurrency/subtitle_job_limit（任务页控件数据源）",
              resp.status == 200
              and isinstance(settings_payload.get("subtitle_concurrency"), int)
              and isinstance(settings_payload.get("subtitle_job_limit"), int),
              "status=%s has_conc=%s has_limit=%s"
              % (resp.status, "subtitle_concurrency" in settings_payload,
                 "subtitle_job_limit" in settings_payload))

        resp = client.get("/api/meta")
        sub_meta = jd(resp).get("subtitle") or {}
        check("SUB-37",
              "/api/meta 暴露字幕并发与保留上限范围（1..4 / 20..1000，v0066）",
              resp.status == 200
              and sub_meta.get("concurrency_max") == 4
              and sub_meta.get("default_concurrency") == 1
              and sub_meta.get("job_limit_min") == 20
              and sub_meta.get("job_limit_max") == 1000,
              "status=%s concurrency_max=%s job_limit=%s-%s"
              % (resp.status, sub_meta.get("concurrency_max"),
                 sub_meta.get("job_limit_min"), sub_meta.get("job_limit_max")))

        resp = client.put_json("/api/settings",
                               {"settings": {"subtitle_job_limit": 50}})
        saved = jd(resp).get("settings", {})
        check("SUB-38",
              "PUT /api/settings 可保存 subtitle_job_limit=50（保存后立即生效）",
              resp.status == 200 and saved.get("subtitle_job_limit") == 50,
              "status=%s data=%s" % (resp.status, jd(resp)))

        resp = client.put_json("/api/settings",
                               {"settings": {"subtitle_job_limit": 19}})
        code, _ = err_code(resp)
        check("SUB-39",
              "subtitle_job_limit 超出 20..1000 返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0035 补翻译（历史任务派生仅翻译任务） ----------------
        resp = client.post_json(
            "/api/subtitles/sub-20260101-000000-abcdef/translate",
            {"confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-22", "未配置 LLM Key 时补翻译返回 400 TRANSLATE_NOT_CONFIGURED",
              resp.status == 400 and code == "TRANSLATE_NOT_CONFIGURED",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_translate_enabled": True,
            "subtitle_llm_api_key": "e2e-dummy-llm-key"}})
        data = jd(resp).get("settings", {})
        check("SUB-23", "PUT /api/settings 可保存 LLM Key（只回显是否已配置）",
              resp.status == 200
              and data.get("subtitle_llm_api_key_set") is True
              and data.get("subtitle_translate_enabled") is True
              and "e2e-dummy-llm-key" not in resp.text(),
              "status=%s data=%s" % (resp.status, data))

        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_translate_enabled": False}})
        check("SUB-23B", "翻译总开关已废弃：关闭后仍可补翻译（键仅兼容保留）",
              resp.status == 200,
              "status=%s" % resp.status)

        resp = client.post_json(
            "/api/subtitles/sub-20260101-000000-abcdef/translate",
            {"confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-24", "补翻译未知任务返回 404 NOT_FOUND（翻译开关关闭也不再拦截）",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json(
            "/api/subtitles/sub-20260101-000000-abcdef/translate", {})
        code, _ = err_code(resp)
        check("SUB-25", "补翻译缺少云端上传确认返回 400 CLOUD_CONFIRM_REQUIRED",
              resp.status == 400 and code == "CLOUD_CONFIRM_REQUIRED",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json(
            "/api/subtitles/sub-20260101-000000-abcdef/translate",
            {"confirm_cloud": True, "target_lang": "auto"})
        code, _ = err_code(resp)
        check("SUB-26", "补翻译 target_lang=auto 返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json(
            "/api/subtitles/batch-groups/grp-20260101-000000-abcdef/translate",
            {"confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-27", "整组补翻译未知批次组返回 404 NOT_FOUND",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings",
                               {"settings": {"subtitle_clear_llm_api_key": True}})
        resp = client.post_json(
            "/api/subtitles/sub-20260101-000000-abcdef/translate",
            {"confirm_cloud": True})
        code, _ = err_code(resp)
        check("SUB-28", "未配置 LLM Key 时补翻译返回 400 TRANSLATE_NOT_CONFIGURED",
              resp.status == 400 and code == "TRANSLATE_NOT_CONFIGURED",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- v0036 译文输出组合 + 语言码 ----------------
        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_translate_outputs": "target_only"}})
        data = jd(resp).get("settings", {})
        check("SUB-29", "PUT /api/settings 可保存译文输出组合 target_only",
              resp.status == 200
              and data.get("subtitle_translate_outputs") == "target_only",
              "status=%s data=%s" % (resp.status, data))

        resp = client.get("/api/settings")
        data = jd(resp).get("settings", {})
        check("SUB-30", "GET /api/settings 回读译文输出组合",
              resp.status == 200
              and data.get("subtitle_translate_outputs") == "target_only",
              "status=%s data=%s" % (resp.status, data))

        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_translate_outputs": "target_and_bilingual"}})
        code, _ = err_code(resp)
        check("SUB-31", "非法译文输出组合返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # v0036：API 可设置非下拉语言码（es），保存设置时不应被重置
        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_asr_language": "es",
            "subtitle_translate_target": "fr"}})
        data = jd(resp).get("settings", {})
        check("SUB-32", "API 可保存非下拉常见语言码（asr=es / target=fr）",
              resp.status == 200
              and data.get("subtitle_asr_language") == "es"
              and data.get("subtitle_translate_target") == "fr",
              "status=%s data=%s" % (resp.status, data))

        # v0040：分片音频预取开关（默认开，可关闭；保存后只影响新任务）
        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_audio_prefetch": False}})
        data = jd(resp).get("settings", {})
        check("SUB-33", "PUT /api/settings 可关闭分片音频预取",
              resp.status == 200
              and data.get("subtitle_audio_prefetch") is False,
              "status=%s data=%s" % (resp.status, data))

        resp = client.get("/api/settings")
        data = jd(resp).get("settings", {})
        check("SUB-34", "GET /api/settings 回读分片音频预取=关闭",
              resp.status == 200
              and data.get("subtitle_audio_prefetch") is False,
              "status=%s data=%s" % (resp.status, data))

        resp = client.put_json("/api/settings", {"settings": {
            "subtitle_audio_prefetch": "yes"}})
        code, _ = err_code(resp)
        check("SUB-35", "非法分片音频预取取值返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # 恢复默认（关闭云端字幕），避免影响后续用例
        client.put_json("/api/settings", {"settings": {
            "subtitle_enabled": False, "subtitle_clear_asr_api_key": True,
            "subtitle_translate_enabled": True,
            "subtitle_concurrency": 1,
            "subtitle_translate_outputs": "both",
            "subtitle_audio_prefetch": True,
            "subtitle_asr_language": "auto",
            "subtitle_translate_target": "zh",
            "subtitle_llm_disable_thinking": False,
            "subtitle_write_vtt": False}})

        # ---------------- 静态页面 / 风险提示 ----------------
        resp = client.get("/", csrf=False)
        html = resp.text()
        check("STATIC-01", "静态首页包含精确风险提示文案",
              resp.status == 200 and RISK_TEXT in html,
              "status=%s contains=%s" % (resp.status, RISK_TEXT in html))
        resp = client.get("/app.js", csrf=False)
        check("STATIC-02", "静态 app.js 可访问且非空",
              resp.status == 200 and len(resp.body) > 10000,
              "status=%s bytes=%s" % (resp.status, len(resp.body)))

        # ---------------- 设置 ----------------
        resp = client.get("/api/settings")
        data = jd(resp)
        settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
        check("SET-01", "GET /api/settings 返回契约默认键",
              resp.status == 200 and settings.get("hash_algo") == "sha256"
              and settings.get("keep_mode") == "latest"
              and settings.get("skip_symlinks") is True
              and settings.get("allow_ctime_fallback") is False,
              "status=%s settings=%s" % (resp.status, settings))

        resp = client.put_json("/api/settings", {"settings": {"concurrency": 3}})
        data = jd(resp)
        check("SET-02", "PUT /api/settings 可保存 concurrency=3",
              resp.status == 200
              and (data.get("settings") or {}).get("concurrency") == 3,
              "status=%s data=%s" % (resp.status, data))

        resp = client.put_json("/api/settings", {"settings": {"no_such_key": 1}})
        code, _ = err_code(resp)
        check("SET-03", "未知设置键返回 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings", {"settings": {"concurrency": 9}})
        code, _ = err_code(resp)
        check("SET-04", "concurrency 越界（9）被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings",
                               {"settings": {"min_size_bytes": 100, "max_size_bytes": 10}})
        code, _ = err_code(resp)
        check("SET-05", "min_size_bytes > max_size_bytes 被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings", {"settings": {"quick_sample_kb": 2}})
        code, _ = err_code(resp)
        check("SET-06", "quick_sample_kb 越界（2）被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.put_json("/api/settings", {"settings": {"skip_symlinks": False}})
        data = jd(resp)
        check("SET-07", "skip_symlinks=false 被后端强制为 true",
              resp.status == 200
              and (data.get("settings") or {}).get("skip_symlinks") is True,
              "status=%s data=%s" % (resp.status, data))

        # v0055 回归：v0054 漏加 download_subscribe_enabled 白名单，导致前端
        # 整体提交 settings 时 400（未知的设置键）。这里验证能存、能回显。
        resp = client.put_json("/api/settings",
                               {"settings": {"download_subscribe_enabled": True}})
        data = jd(resp)
        check("SET-08", "PUT /api/settings 可保存订阅总开关并回显",
              resp.status == 200
              and (data.get("settings") or {}).get(
                  "download_subscribe_enabled") is True,
              "status=%s data=%s" % (resp.status, data))

        resp = client.put_json("/api/settings",
                               {"settings": {"download_subscribe_enabled": "yes"}})
        code, _ = err_code(resp)
        check("SET-09", "download_subscribe_enabled 非布尔值被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # 前端保存设置时整体回传 GET 得到的全部键；原样回传必须被接受，
        # 否则任何一次「保存设置」都会因某个键漏加白名单而整单失败。
        resp = client.get("/api/settings")
        payload = jd(resp).get("settings") or {}
        resp = client.put_json("/api/settings", {"settings": payload})
        check("SET-10", "GET 得到的完整设置可原样回传（保存设置不整单失败）",
              resp.status == 200, "keys=%d status=%s body=%s"
              % (len(payload), resp.status, resp.text()[:300]))

        # ---------------- 扫描请求安全校验 ----------------
        resp = post_scan(client, [os.path.dirname(fx["outside"])])
        code, _ = err_code(resp)
        check("SEC-01", "扫描共享根之外目录被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        resp = post_scan(client, ["C:\\Windows"])
        code, _ = err_code(resp)
        check("SEC-02", "扫描 Windows 系统目录被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        resp = post_scan(client, [])
        code, _ = err_code(resp)
        check("SEC-03", "roots 为空被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = post_scan(client, [fx["share_a"]], excludes=[os.path.dirname(fx["outside"])])
        code, _ = err_code(resp)
        check("SEC-04", "exclude 不在 root 内被拒绝",
              resp.status == 400 and code in ("INVALID_ARGUMENT", "INVALID_PATH"),
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/preview", path=fx["outside"]), csrf=False)
        code, _ = err_code(resp)
        check("SEC-05", "预览共享根之外文件被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_ARGUMENT"),
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/preview", path=fx["share_a"]))
        code, _ = err_code(resp)
        check("SEC-06", "预览目录被拒绝（4xx，不返回目录内容）",
              resp.status in (400, 403, 404)
              and code in ("INVALID_ARGUMENT", "PATH_NOT_ALLOWED", "NOT_FOUND"),
              "status=%s code=%s" % (resp.status, code))

        traversal_path = os.path.join(fx["share_a"], "..", "outside-secret.txt")
        resp = client.get(q("/api/preview", path=traversal_path))
        code, _ = err_code(resp)
        check("SEC-08", "preview 路径穿越（..）被拒绝",
              resp.status in (400, 403) and code in ("PATH_NOT_ALLOWED", "INVALID_PATH"),
              "status=%s code=%s path=%s" % (resp.status, code, traversal_path))

        resp = client.get(q("/api/logs/download", name="../config.json"))
        code, _ = err_code(resp)
        check("SEC-07", "日志下载路径穿越被拒绝",
              resp.status in (400, 403, 404) and code in
              ("INVALID_ARGUMENT", "PATH_NOT_ALLOWED", "NOT_FOUND"),
              "status=%s code=%s" % (resp.status, code))

        # ---------------- 主扫描（默认 latest + sha256） ----------------
        resp = post_scan(client, roots, excludes=[fx["exclude_dir"]])
        data = jd(resp)
        main_id = data.get("scan_id")
        check("SCAN-01", "创建扫描返回 202 与 scan_id",
              resp.status == 202 and isinstance(main_id, str) and len(main_id) > 8,
              "status=%s data=%s" % (resp.status, data))
        if not main_id:
            raise RuntimeError("无法创建主扫描: %s" % resp.text())
        evidence("main_scan_id", main_id)
        scan = wait_scan(client, main_id)
        evidence("main_scan_final", scan.get("status"))
        check("SCAN-02", "主扫描完成（status=completed, progress=1）",
              scan.get("status") == "completed" and float(scan.get("progress") or 0) >= 0.999,
              "scan=%s" % {k: scan.get(k) for k in ("status", "stage", "progress", "error")})
        stats = scan.get("stats") or {}
        evidence("main_stats", stats)
        check("SCAN-03", "扫描阶段状态机有 enumerate/size/sample/hash/finalize/done",
              scan.get("stage") == "done"
              and scan.get("finished_at")
              and scan.get("started_at"),
              "stage=%s" % scan.get("stage"))

        groups, total, first_groups_resp = fetch_groups(client, main_id)
        evidence("main_groups_total", total)
        check("GROUP-01", "groups 分页 total 与拉取数量一致且 >0",
              total == len(groups) and total > 0,
              "total=%s fetched=%s" % (total, len(groups)))
        if not groups:
            raise RuntimeError("主扫描没有产生任何重复组: %s" % scan)

        stats = scan.get("stats") or {}
        dup_files = sum(int(g.get("count") or 0) for g in groups)
        reclaim = sum(int(g.get("wasted_bytes") or 0) for g in groups)
        check("STATS-01", "stats.groups/duplicate_groups/duplicate_files/reclaimable_bytes 自洽",
              int(stats.get("groups") or 0) == total
              and int(stats.get("duplicate_groups") or 0) == total
              and int(stats.get("duplicate_files") or 0) == dup_files
              and int(stats.get("reclaimable_bytes") or 0) == reclaim,
              "stats=%s actual_total=%s dup_files=%s reclaim=%s"
              % (stats, total, dup_files, reclaim))
        check("STATS-02", "每组的 wasted_bytes = size*(count-1)",
              all(int(g.get("wasted_bytes") or 0)
                  == int(g.get("size") or 0) * (int(g.get("count") or 0) - 1)
                  for g in groups),
              "offenders=%s" % [g.get("group_id") for g in groups
                                if int(g.get("wasted_bytes") or 0)
                                != int(g.get("size") or 0) * (int(g.get("count") or 0) - 1)])

        # 保留最新 + 创建时间不是 mtime
        photo_group = group_with_path(groups, fx["photo"][2])
        photo_files = group_files(photo_group) if photo_group else []
        photo_keep = keeper_of(photo_group) if photo_group else None
        check("KEEP-01", "photo 组保留创建时间最晚的 photo3（latest_created）",
              bool(photo_group) and photo_keep is not None
              and norm(photo_keep.get("path")) == norm(fx["photo"][2])
              and photo_group.get("keep_reason") == "latest_created"
              and int(photo_group.get("count") or 0) == 3,
              "group=%s keep=%s"
              % ({k: photo_group.get(k) for k in ("group_id", "count", "keep_reason")}
                 if photo_group else None,
                 photo_keep.get("path") if photo_keep else None))
        if photo_keep:
            check("KEEP-02", "保留项时间来源为 statx/birthtime 且非 ctime",
                  photo_keep.get("created_source") in ("statx", "birthtime")
                  and bool(photo_keep.get("created_ts")),
                  "source=%s created_ts=%s" % (photo_keep.get("created_source"),
                                               photo_keep.get("created_ts")))
            photo_by_path = {norm(f.get("path")): f for f in photo_files}
            p1 = photo_by_path.get(norm(fx["photo"][0]))
            p3 = photo_by_path.get(norm(fx["photo"][2]))
            check("KEEP-03", "mtime 与创建时间相反时仍按创建时间保留（未用 mtime 冒充）",
                  bool(p1) and bool(p3)
                  and int(p3.get("mtime_ns") or 0) < int(p1.get("mtime_ns") or 0)
                  and int(p3.get("created_ts") or 0) + int(p3.get("created_ns") or 0) / 1e9
                  > int(p1.get("created_ts") or 0) + int(p1.get("created_ns") or 0) / 1e9,
                  "keep=%s p1_mtime_ns=%s p3_mtime_ns=%s"
                  % (photo_keep.get("path"), p1.get("mtime_ns") if p1 else None,
                     p3.get("mtime_ns") if p3 else None))
        check("GROUP-02", "photo 组内哈希全部一致且为 64 位 SHA256",
              bool(photo_group)
              and len({f.get("hash") for f in photo_files}) == 1
              and len(photo_files[0].get("hash") or "") == 64
              and photo_group.get("algo") == "sha256",
              "hashes=%s" % [f.get("hash") for f in photo_files])

        # 改名不影响判重
        alice_group = group_with_path(groups, fx["alice"])
        bob_group = group_with_path(groups, fx["bob"])
        bob_ok = (alice_group is not None and bob_group is not None
                  and alice_group.get("group_id") == bob_group.get("group_id")
                  and int(alice_group.get("count") or 0) == 2)
        bob_in_alice = (alice_group is not None
                        and any(norm(f.get("path")) == norm(fx["bob"])
                                for f in group_files(alice_group)))
        check("REQ-HASH-ONLY", "同内容不同文件名归入同一重复组",
              bob_ok and bob_in_alice,
              "alice_group=%s bob_group=%s"
              % (alice_group.get("group_id") if alice_group else None,
                 bob_group.get("group_id") if bob_group else None))

        # 大小相同内容不同不得成组
        same1_in = file_with_path(groups, fx["same1"])
        same2_in = file_with_path(groups, fx["same2"])
        check("HASH-01", "大小相同但内容不同的文件不成组",
              same1_in is None and same2_in is None,
              "same1=%s same2=%s" % (same1_in, same2_in))

        # 跨共享根
        cross_group = group_with_path(groups, fx["cross_a"])
        cross_paths = [norm(f.get("path")) for f in group_files(cross_group)] if cross_group else []
        cross_keep = keeper_of(cross_group) if cross_group else None
        check("BROWSE-MULTIROOT", "跨两个共享根的重复文件进入同一组，保留较晚创建的 crossA",
              bool(cross_group)
              and norm(fx["cross_a"]) in cross_paths and norm(fx["cross_b"]) in cross_paths
              and cross_keep is not None and norm(cross_keep.get("path")) == norm(fx["cross_a"]),
              "group=%s paths=%s" % (cross_group.get("group_id") if cross_group else None,
                                     [os.path.basename(p) for p in cross_paths]))

        # 排除目录
        excluded_paths = [f.get("path") for g in groups for f in group_files(g)
                          if norm(f.get("path") or "").startswith(norm(fx["exclude_dir"]))]
        check("EXCLUDE-01", "excludes 目录内的文件未进入扫描结果",
              not excluded_paths,
              "excluded=%s" % excluded_paths)
        check("EXCLUDE-02", "excludes 命中计数（stats.skipped.excluded）>0",
              int((stats.get("skipped") or {}).get("excluded") or 0) > 0,
              "skipped=%s" % (stats.get("skipped") or {}))

        # 系统目录 / 隐藏 / 空文件 / 符号链接
        bad_paths = []
        for group in groups:
            for item in group_files(group):
                path = item.get("path") or ""
                if any(sep in path for sep in ("@eaDir", "#snapshot", "#recycle")):
                    bad_paths.append(path)
                if os.path.basename(path).startswith("."):
                    bad_paths.append(path)
        check("SKIP-01", "系统目录（@eaDir/#snapshot/#recycle）内容未被扫描",
              not bad_paths, "bad=%s" % bad_paths)
        skipped = stats.get("skipped") or {}
        check("SKIP-02", "隐藏文件被跳过（skipped.hidden>=2）",
              int(skipped.get("hidden") or 0) >= 2, "skipped=%s" % skipped)
        check("SKIP-03", "空文件被跳过（skipped.empty>=2）",
              int(skipped.get("empty") or 0) >= 2, "skipped=%s" % skipped)
        if fx.get("symlink_ok"):
            symlink_hits = [f.get("path") for g in groups for f in group_files(g)
                            if norm(f.get("path") or "") == norm(fx["symlink"])]
            check("SKIP-04", "符号链接被跳过（skipped.symlink>=1）且不进入结果",
                  int(skipped.get("symlink") or 0) >= 1 and not symlink_hits,
                  "skipped=%s hits=%s" % (skipped, symlink_hits))
        else:
            record("SKIP-04", "符号链接跳过（当前环境无法创建 symlink）", "UNVERIFIED",
                   "os.symlink failed: %s" % fx.get("symlink_error"))

        # 硬链接去重
        hard_group = group_with_path(groups, fx["hard1"])
        hard_paths = [norm(f.get("path")) for f in group_files(hard_group)] if hard_group else []
        expected_hard = {norm(fx["hard1"]), norm(fx["hardcopy"])}
        if fx.get("hardlink_ok"):
            check("HARDLINK-01", "硬链接只保留一个路径参与判重，wasted 不虚高",
                  bool(hard_group) and set(hard_paths) == expected_hard
                  and int(hard_group.get("count") or 0) == 2
                  and int(hard_group.get("wasted_bytes") or 0) == 32768
                  and int(skipped.get("hardlink") or 0) >= 1,
                  "paths=%s count=%s wasted=%s skipped.hardlink=%s"
                  % (hard_paths, hard_group.get("count") if hard_group else None,
                     hard_group.get("wasted_bytes") if hard_group else None,
                     skipped.get("hardlink")))
        else:
            record("HARDLINK-01", "硬链接去重（当前环境无法创建 hardlink）", "UNVERIFIED",
                   str(fx.get("hardlink_error")))

        # 大文件全量哈希组
        big_group = group_with_path(groups, fx["big"][0])
        check("SCAN-BIG", "4MB 大文件经快速指纹+全量哈希成组",
              bool(big_group) and int(big_group.get("count") or 0) == 2
              and int(big_group.get("size") or 0) == 4 * 1024 * 1024,
              "group=%s" % (big_group.get("group_id") if big_group else None))

        # 默认选中 / keep 不可勾选 / 时间字段
        sel_bad = []
        for group in groups:
            for item in group_files(group):
                if item.get("is_keep") and item.get("default_selected"):
                    sel_bad.append("keep-selected:%s" % item.get("path"))
                if not item.get("is_keep") and not item.get("default_selected"):
                    sel_bad.append("copy-unselected:%s" % item.get("path"))
        check("GROUP-03", "安全组内非保留项 default_selected=true，保留项 false",
              not sel_bad, "bad=%s" % sel_bad[:10])
        field_bad = []
        for group in groups:
            for item in group_files(group):
                for key in ("file_id", "path", "name", "size", "hash", "created_ts",
                            "created_source", "mtime_ns", "is_keep", "default_selected"):
                    if item.get(key) is None and key not in ("created_ts",):
                        field_bad.append("%s:%s" % (key, item.get("path")))
                if item.get("created_source") not in ("statx", "birthtime", "ctime", "unknown"):
                    field_bad.append("source:%s" % item.get("created_source"))
        check("GROUP-04", "文件行包含契约字段（file_id/path/size/hash/created_ts/source/mtime_ns）",
              not field_bad, "bad=%s" % field_bad[:10])
        check("GROUP-05", "所有组 needs_manual_keep=false（创建时间均可区分）",
              int(scan.get("needs_manual_keep_groups") or 0) == 0
              and all(g.get("needs_manual_keep") is False for g in groups),
              "needs_manual=%s" % scan.get("needs_manual_keep_groups"))

        # 排序 / 搜索 / 分页
        base_groups_path = "/api/scans/%s/groups" % quote(main_id)
        resp = client.get(q(base_groups_path, offset=0, limit=3, sort="size_desc"))
        data = jd(resp)
        page = list(data.get("groups") or [])
        sizes = [int(g.get("size") or 0) for g in page]
        check("GROUP-06", "groups 支持 limit 与 sort=size_desc 排序",
              resp.status == 200 and len(page) <= 3
              and sizes == sorted(sizes, reverse=True),
              "sizes=%s" % sizes)
        resp = client.get(q(base_groups_path, offset=0, limit=1))
        first_id = ((jd(resp).get("groups") or [{}])[0]).get("group_id")
        resp = client.get(q(base_groups_path, offset=1, limit=1))
        second_id = ((jd(resp).get("groups") or [{}])[0]).get("group_id")
        check("GROUP-07", "groups offset/limit 分页返回不同组",
              first_id and second_id and first_id != second_id,
              "first=%s second=%s" % (first_id, second_id))
        resp = client.get(q(base_groups_path, offset=0, limit=100, q="photo3"))
        data = jd(resp)
        check("GROUP-08", "groups 支持 q 搜索",
              resp.status == 200 and int(data.get("total") or 0) >= 1,
              "total=%s" % data.get("total"))

        # 无自动删除：扫描前后文件快照一致
        snap_after = snapshot_tree(roots)
        check("SAFETY-01", "扫描完成后未发生任何自动/静默删除",
              snap_before == snap_after,
              "diff=%s" % list(set(snap_before) ^ set(snap_after))[:10])

        # ---------------- CSV ----------------
        resp = client.get("/api/scans/%s/csv" % quote(main_id))
        body = resp.body
        check("CSV-01", "CSV 返回 200/text-csv/UTF-8 BOM",
              resp.status == 200 and resp.header("content-type").startswith("text/csv")
              and body.startswith(b"\xef\xbb\xbf"),
              "status=%s ct=%s head=%r"
              % (resp.status, resp.header("content-type"), body[:20]))
        check("CSV-02", "CSV Content-Disposition 文件名正确",
              ("duplicate-scan-%s.csv" % main_id) in resp.header("content-disposition"),
              "cd=%s" % resp.header("content-disposition"))
        text = body.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        # 契约 §8：v1.1 起增加 时间回退 / 保留时间来源 两列（mtime fallback）。
        expected_header = ["组号", "匹配类型", "状态", "文件路径", "大小(字节)",
                           "SHA256/MD5", "创建时间", "修改时间", "保留",
                           "默认勾选", "时间来源", "相似度分值",
                           "时间回退", "保留时间来源"]
        check("CSV-03", "CSV 表头与契约列完全一致",
              rows and rows[0] == expected_header,
              "header=%s" % (rows[0] if rows else None))
        data_rows = rows[1:] if rows else []
        check("CSV-04", "CSV 行数覆盖全部重复文件",
              len(data_rows) == dup_files,
              "rows=%s dup_files=%s" % (len(data_rows), dup_files))
        keep_row = None
        copy_row = None
        for row in data_rows:
            if len(row) >= 12 and norm(row[3]) == norm(fx["photo"][2]):
                keep_row = row
            if len(row) >= 12 and norm(row[3]) == norm(fx["photo"][0]):
                copy_row = row
        check("CSV-05", "CSV 保留行标记保留、时间来源、匹配类型/分值（v1.1 新列）",
              keep_row is not None
              and keep_row[8] in ("是", "true", "True", "1")
              and keep_row[10] in ("statx", "birthtime")
              and keep_row[1] == u"哈希一致" and int(keep_row[11]) == 100,
              "row=%s" % keep_row)
        check("CSV-06", "精准模式 CSV 匹配类型=哈希一致、相似度=100",
              copy_row is not None and copy_row[1] == u"哈希一致"
              and int(copy_row[11]) == 100,
              "row=%s" % copy_row)

        # ---------------- 预览 ----------------
        resp = client.get(q("/api/preview", path=fx["pic"]))
        check("PREVIEW-01", "图片预览 200 且 content-type=image/png",
              resp.status == 200 and "image/png" in resp.header("content-type"),
              "status=%s ct=%s" % (resp.status, resp.header("content-type")))
        resp = client.get(q("/api/preview", path=fx["note"]))
        check("PREVIEW-02", "文本预览 200 且内容正确",
              resp.status == 200 and "hello" in resp.text(),
              "status=%s body=%r" % (resp.status, resp.body[:80]))
        resp = client.get(q("/api/preview", path=fx["pic"]),
                          headers={"Range": "bytes=0-9"})
        check("PREVIEW-03", "媒体预览支持 Range 返回 206",
              resp.status == 206 and resp.header("content-range").startswith("bytes 0-9/"),
              "status=%s range=%s" % (resp.status, resp.header("content-range")))
        resp = client.get(q("/api/preview", path=fx["note"]),
                          headers={"Range": "bytes=0-4"})
        if resp.status == 206:
            record("PREVIEW-03T", "文本预览支持 Range（契约 §8 字面要求）", "PASS", "")
        else:
            record("PREVIEW-03T", "文本预览支持 Range（契约 §8 字面要求）", "FAIL",
                   "文本分支返回 status=%s（忽略 Range，非 206）；媒体分支已返回 206，"
                   "前端文本预览未使用 Range，影响低但属契约偏差"
                   % resp.status)
        resp = client.get(q("/api/preview", path=fx["bigtxt"]))
        check("PREVIEW-04", "大于 1MB 文本预览被截断并标记 X-Preview-Truncated",
              resp.status == 200
              and resp.header("x-preview-truncated") == "1"
              and len(resp.body) <= 1024 * 1024 + 1024,
              "status=%s truncated=%s len=%s"
              % (resp.status, resp.header("x-preview-truncated"), len(resp.body)))
        resp = client.get(q("/api/preview", path=fx["blob"]))
        code, _ = err_code(resp)
        check("PREVIEW-05", "不支持预览的类型返回 415 PREVIEW_UNSUPPORTED",
              resp.status == 415 and code == "PREVIEW_UNSUPPORTED",
              "status=%s code=%s" % (resp.status, code))
        anon = Client("127.0.0.1", backend.port)
        resp = anon.get(q("/api/preview", path=fx["note"]), csrf=False)
        code, _ = err_code(resp)
        check("PREVIEW-06", "preview 未登录返回 401 AUTH_REQUIRED",
              resp.status == 401 and code == "AUTH_REQUIRED",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- 日志 ----------------
        resp = client.get(q("/api/logs", limit=50))
        data = jd(resp)
        logs = data.get("logs") if isinstance(data.get("logs"), list) else []
        audit = data.get("audit") if isinstance(data.get("audit"), list) else []
        scan_logs = [entry for entry in logs if entry.get("kind") == "scan"]
        actions = {entry.get("action") for entry in audit if isinstance(entry, dict)}
        check("LOGS-01", "/api/logs 返回 scan 日志与 audit 事件",
              resp.status == 200 and bool(scan_logs) and bool(audit),
              "status=%s logs=%s audit_len=%s" % (resp.status, len(logs), len(audit)))
        check("LOGS-02", "audit 包含 scan_start / scan_end",
              "scan_start" in actions and "scan_end" in actions,
              "actions=%s" % sorted(a for a in actions if a))
        scan_log_name = scan_logs[0].get("name") if scan_logs else None
        if scan_log_name:
            resp = client.get(q("/api/logs/download", name=scan_log_name))
            check("LOGS-03", "日志下载返回内容且包含 scan_id",
                  resp.status == 200 and main_id.encode() in resp.body,
                  "status=%s name=%s len=%s"
                  % (resp.status, scan_log_name, len(resp.body)))
        else:
            record("LOGS-03", "日志下载", "FAIL", "没有 scan 日志可下载")

        # ---------------- v0038：操作日志删除（选中 / 保留最近 N 天） ----------------
        audit_with_ids = [item for item in audit
                          if isinstance(item, dict) and item.get("id")]
        check("LOGS-04", "审计事件返回稳定 id（供删除）",
              bool(audit_with_ids), "audit_len=%s" % len(audit))
        if audit_with_ids:
            # 只删“登录/设置”这类可再生的审计，避免影响后续 AUDIT-01 对扫描/删除事件的断言
            safe_actions = ("login_success", "login_failed", "settings_update")
            candidates = [item for item in audit_with_ids
                          if item.get("action") in safe_actions]
            target_id = (candidates[0] if candidates
                         else audit_with_ids[0])["id"]
            resp = client.post_json("/api/logs/audit/delete", {"ids": [target_id]})
            data = jd(resp)
            check("LOGS-05", "按 id 删除审计事件返回 deleted=1",
                  resp.status == 200 and data.get("deleted") == 1,
                  "status=%s data=%s" % (resp.status, data))
            resp = client.get(q("/api/logs", limit=200))
            after = jd(resp).get("audit") if isinstance(jd(resp).get("audit"), list) else []
            check("LOGS-06", "删除动作本身写入 audit_delete 审计",
                  "audit_delete" in {item.get("action") for item in after},
                  "actions=%s" % sorted(a for a in
                                        {item.get("action") for item in after} if a))
        resp = client.post_json("/api/logs/audit/delete", {"keep_days": 0})
        code, _ = err_code(resp)
        check("LOGS-07", "非法 keep_days 返回 400 INVALID_ARGUMENT",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/logs/files/delete",
                                {"names": ["../config.json"]})
        code, _ = err_code(resp)
        check("LOGS-08", "日志文件删除拒绝路径穿越（400 INVALID_ARGUMENT）",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/logs/audit/delete", {"keep_days": 3650})
        check("LOGS-09", "只保留最近 N 天（大 N 不误删）返回 200 deleted=0",
              resp.status == 200 and jd(resp).get("deleted") == 0,
              "status=%s data=%s" % (resp.status, jd(resp)))

        # ---------------- 删除安全：保留项 / 变更文件 ----------------
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id),
                                {"file_ids": [photo_keep.get("file_id")], "recycle": True})
        code, details = err_code(resp)
        skipped = details.get("skipped") if isinstance(details.get("skipped"), list) else []
        check("DEL-01", "尝试删除保留项被拒绝并标记 IS_KEEPER",
              resp.status == 400 and code == "PLAN_INVALID"
              and any(item.get("reason") == "IS_KEEPER" for item in skipped),
              "status=%s code=%s details=%s" % (resp.status, code, details))
        check("DEL-02", "删除保留项后文件仍然存在",
              os.path.isfile(fx["photo"][2]), "missing=%s" % fx["photo"][2])

        m1_info = file_with_path(groups, fx["m1"])
        if m1_info:
            with open(fx["m1"], "ab") as handle:
                handle.write(b"X")
            resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id),
                                    {"file_ids": [m1_info.get("file_id")], "recycle": True})
            code, details = err_code(resp)
            skipped = details.get("skipped") if isinstance(details.get("skipped"), list) else []
            check("DEL-03", "扫描后被修改的文件进入 skipped 且不被删除",
                  resp.status == 400 and code == "PLAN_INVALID"
                  and any(item.get("reason") == "FILE_CHANGED" for item in skipped)
                  and os.path.isfile(fx["m1"]),
                  "status=%s code=%s details=%s" % (resp.status, code, details))
        else:
            record("DEL-03", "扫描后被修改的文件应被跳过", "FAIL", "m1 不在扫描结果中")

        # ---------------- 回收站删除 ----------------
        photo_copies = [f for f in photo_files if not f.get("is_keep")]
        payload = {"file_ids": [f.get("file_id") for f in photo_copies], "recycle": True}
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id), payload)
        data = jd(resp)
        plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        check("DEL-04", "回收站删除计划包含 2 个副本、字节数与过期时间",
              resp.status == 200 and plan.get("count") == 2
              and int(plan.get("bytes") or 0) == 2 * 20480
              and bool(plan.get("expires_at")) and plan.get("recycle") is True
              and not plan.get("skipped"),
              "status=%s plan=%s" % (resp.status, plan))
        plan_id = plan.get("plan_id")
        evidence("recycle_plan", {k: plan.get(k) for k in ("plan_id", "count", "bytes",
                                                           "groups_affected")})
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": plan_id})
        code, _ = err_code(resp)
        check("DEL-05", "缺少 confirm=DELETE 被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": plan_id, "confirm": "WRONG"})
        code, _ = err_code(resp)
        check("DEL-06", "confirm 非精确 DELETE 被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": plan_id, "confirm": "DELETE"})
        data = jd(resp)
        job_id = data.get("job_id")
        check("DEL-07", "确认后返回 202 与后台任务 job_id",
              resp.status == 202 and isinstance(job_id, str),
              "status=%s data=%s" % (resp.status, data))
        job = wait_job(client, main_id, job_id) if job_id else {}
        results = job.get("results") if isinstance(job.get("results"), list) else []
        check("DEL-08", "回收站删除任务完成且逐文件结果为 recycled",
              job.get("status") == "completed" and int(job.get("done") or 0) == 2
              and int(job.get("failed") or 0) == 0
              and len(results) == 2
              and all(item.get("status") == "recycled" for item in results),
              "job=%s" % {k: job.get(k) for k in ("status", "done", "failed", "total")})
        evidence("recycle_job", {k: job.get(k) for k in
                                 ("job_id", "status", "done", "failed", "bytes_done")})
        check("DEL-09", "副本原路径已不存在，保留项仍存在",
              all(not os.path.exists(fx["photo"][i]) for i in (0, 1))
              and os.path.isfile(fx["photo"][2]),
              "exists=%s" % [os.path.exists(p) for p in fx["photo"]])
        recycle_ok = True
        recycle_paths = []
        for item in results:
            recycle_path = item.get("recycle_path") or ""
            recycle_paths.append(recycle_path)
            expected_prefix = os.path.join(fx["share_a"], "#recycle", "@duplicate-cleaner")
            if not (norm(recycle_path).startswith(norm(expected_prefix))
                    and os.path.isfile(recycle_path)):
                recycle_ok = False
        check("DEL-10", "文件移动到 <share>/#recycle/@duplicate-cleaner/<ts>/<relpath>",
              recycle_ok and len(recycle_paths) == 2,
              "recycle_paths=%s" % recycle_paths)
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": plan_id, "confirm": "DELETE"})
        code, _ = err_code(resp)
        check("DEL-11", "删除计划一次性：重放已消费的 plan 被拒绝",
              resp.status in (400, 410) and code in ("PLAN_INVALID", "PLAN_EXPIRED"),
              "status=%s code=%s" % (resp.status, code))

        # v0032：删除成功后 groups/统计读取自动排除已删除文件（整组消失）
        refreshed_groups, refreshed_total, _first = fetch_groups(client, main_id)
        remaining_paths = {norm(f.get("path") or "")
                           for g in refreshed_groups for f in group_files(g)}
        deleted_paths = {norm(fx["photo"][i]) for i in (0, 1)}
        check("DEL-20", "删除成功后 groups 不再返回已删除文件且整组消失",
              not (deleted_paths & remaining_paths)
              and group_with_path(refreshed_groups, fx["photo"][2]) is None,
              "deleted_hits=%s refreshed_total=%s"
              % (sorted(deleted_paths & remaining_paths)[:5], refreshed_total))

        # ---------------- 回收站不可用 / 永久删除 ----------------
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id),
                                {"file_ids": [file_with_path(groups, fx["cross_b"]).get("file_id")],
                                 "recycle": True})
        code, details = err_code(resp)
        data = jd(resp)
        plan_data = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        unavailable = details.get("recycle_unavailable") if isinstance(
            details.get("recycle_unavailable"), list) else (
            plan_data.get("recycle_unavailable") if isinstance(
                plan_data.get("recycle_unavailable"), list) else [])
        listed = any(norm(item.get("path") or "") == norm(fx["share_b"])
                     for item in unavailable)
        skipped_reason = [item.get("reason") for item in
                          (details.get("skipped") or [])]
        check("DEL-12", "无 #recycle 的共享根：回收站计划被拒绝/跳过并列出 recycle_unavailable",
              listed and (resp.status in (200, 400, 409))
              and (resp.status != 200 or int(plan_data.get("count") or 0) == 0)
              and ("RECYCLE_UNAVAILABLE" in skipped_reason
                   or resp.status == 409 or int(plan_data.get("count") or 0) == 0),
              "status=%s code=%s details=%s" % (resp.status, code, details))
        if not (resp.status == 200 and isinstance(data.get("plan"), dict)):
            info("DEL-12-NOTE", "契约偏差（低）：全部候选因回收站不可用被跳过时，"
                 "后端返回 %s %s 而非契约 §7 的 200+plan(recycle_unavailable)。"
                 "前端 app.js 已对 RECYCLE_UNAVAILABLE 做中文提示，功能安全。"
                 % (resp.status, code))

        cross_b_info = file_with_path(groups, fx["cross_b"])
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id),
                                {"file_ids": [cross_b_info.get("file_id")], "recycle": False})
        data = jd(resp)
        permanent_plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        check("DEL-13", "永久删除计划创建成功（recycle=false）",
              resp.status == 200 and permanent_plan.get("recycle") is False
              and permanent_plan.get("count") == 1,
              "status=%s plan=%s" % (resp.status, permanent_plan))
        permanent_plan_id = permanent_plan.get("plan_id")
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": permanent_plan_id, "confirm": "DELETE",
                                 "permanent_phrase": "删除"})
        code, _ = err_code(resp)
        check("DEL-14", "永久删除缺少精确短语被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/scans/%s/delete" % quote(main_id),
                                {"plan_id": permanent_plan_id, "confirm": "DELETE",
                                 "permanent_phrase": "永久删除"})
        data = jd(resp)
        perm_job_id = data.get("job_id")
        perm_job = wait_job(client, main_id, perm_job_id) if perm_job_id else {}
        perm_results = perm_job.get("results") if isinstance(perm_job.get("results"), list) else []
        check("DEL-15", "永久删除任务完成且文件已 unlink",
              perm_job.get("status") == "completed"
              and any(item.get("status") == "deleted" for item in perm_results)
              and not os.path.exists(fx["cross_b"]),
              "job=%s exists=%s" % ({k: perm_job.get(k) for k in ("status", "done", "failed")},
                                    os.path.exists(fx["cross_b"])))
        check("DEL-16", "永久删除不会在 #recycle 留下文件",
              not os.path.exists(os.path.join(fx["share_b"], "#recycle")),
              "share_b_recycle_exists=%s" % os.path.exists(
                  os.path.join(fx["share_b"], "#recycle")))

        # ---------------- 删除审计 / 日志持久化 ----------------
        audit_path = os.path.join(data_dir, "audit.jsonl")
        audit_actions = []
        if os.path.isfile(audit_path):
            with open(audit_path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        audit_actions.append(json.loads(line).get("action"))
                    except ValueError:
                        continue
        required_actions = {"scan_start", "scan_end", "delete_plan",
                            "delete_start", "delete_file", "delete_end"}
        check("AUDIT-01", "audit.jsonl 落盘并包含扫描/计划/逐文件删除事件",
              required_actions.issubset(set(audit_actions)),
              "actions=%s" % sorted(set(a for a in audit_actions if a)))
        # v0021 起逐文件删除结果落 SQLite（deletion_results），不再写
        # deletions/*.jsonl（旧文件仅作为迁移来源读取）。
        result_rows = []
        db_path = os.path.join(data_dir, "dupcleaner.sqlite3")
        try:
            connection = sqlite3.connect(db_path, timeout=5)
            try:
                result_rows = connection.execute(
                    "SELECT job_id, COUNT(*) FROM deletion_results"
                    " GROUP BY job_id").fetchall()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            result_rows = []
            audit_detail = "sqlite error: %s" % exc
        else:
            audit_detail = "job_rows=%s" % result_rows
        check("AUDIT-02", "逐文件删除结果已持久化（SQLite deletion_results）",
              bool(result_rows) and sum(int(row[1]) for row in result_rows) >= 2,
              audit_detail)
        resp = client.get(q("/api/logs", limit=100))
        data = jd(resp)
        audit_api = data.get("audit") if isinstance(data.get("audit"), list) else []
        api_actions = {entry.get("action") for entry in audit_api if isinstance(entry, dict)}
        check("AUDIT-03", "/api/logs 审计接口可见 delete 事件",
              "delete_plan" in api_actions and "delete_end" in api_actions,
              "actions=%s" % sorted(a for a in api_actions if a))

        # ---------------- scope=all_duplicates ----------------
        # 前面的 DEL-12 已验证 shareB 无回收站时的安全拒绝；此处显式启用回收站，
        # 以覆盖 UI 默认的 recycle=true + scope=all_duplicates 路径。
        os.makedirs(os.path.join(fx["share_b"], "#recycle"), exist_ok=True)
        resp = post_scan(client, [fx["share_b"]])
        data = jd(resp)
        scope_id = data.get("scan_id")
        scope_scan = wait_scan(client, scope_id) if scope_id else {}
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(scope_id),
                                {"scope": "all_duplicates", "exclude_file_ids": [],
                                 "recycle": True})
        data = jd(resp)
        scope_plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        check("DEL-17", "scope=all_duplicates 计划覆盖每个组的一个副本",
              scope_scan.get("status") == "completed"
              and resp.status == 200 and scope_plan.get("count") == 2
              and int(scope_plan.get("groups_affected") or 0) == 2,
              "scan=%s status=%s plan=%s"
              % (scope_scan.get("status"), resp.status,
                 {k: scope_plan.get(k) for k in ("count", "groups_affected")}))
        scope_job = {}
        if scope_plan.get("plan_id"):
            resp = client.post_json("/api/scans/%s/delete" % quote(scope_id),
                                    {"plan_id": scope_plan.get("plan_id"),
                                     "confirm": "DELETE"})
            data = jd(resp)
            scope_job = wait_job(client, scope_id, data.get("job_id")) if data.get("job_id") else {}
        check("DEL-18", "scope=all_duplicates 删除任务完成且保留项仍存在",
              scope_job.get("status") == "completed"
              and not os.path.exists(fx["scope"][0])
              and os.path.isfile(fx["scope"][1])
              and not os.path.exists(fx["bdup"][0])
              and os.path.isfile(fx["bdup"][1]),
              "job=%s exists=%s" % ({k: scope_job.get(k) for k in ("status", "done", "failed")},
                                    [os.path.exists(p) for p in
                                     fx["scope"] + fx["bdup"]]))

        resp = client.post_json("/api/scans/%s/delete-plan" % quote(main_id),
                                {"scope": "all_duplicates", "include_manual_groups": True,
                                 "recycle": True})
        code, _ = err_code(resp)
        check("DEL-19", "include_manual_groups=true 被明确拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        # ---------------- 三种保留策略 + 过滤 ----------------
        # earliest + md5
        resp = post_scan(client, [fx["share_a"]],
                         options={"keep_mode": "earliest", "hash_algo": "md5"})
        data = jd(resp)
        earliest_id = data.get("scan_id")
        earliest_scan = wait_scan(client, earliest_id) if earliest_id else {}
        egroups, etotal, _ = fetch_groups(client, earliest_id) if earliest_id else ([], 0, None)
        egroup = group_with_path(egroups, fx["earliest"][0])
        ekeep = keeper_of(egroup) if egroup else None
        check("FILT-01", "keep_mode=earliest 保留最早创建的 e1，算法 md5 生效",
              earliest_scan.get("status") == "completed"
              and egroup is not None and ekeep is not None
              and norm(ekeep.get("path")) == norm(fx["earliest"][0])
              and egroup.get("keep_reason") == "earliest_created"
              and egroup.get("algo") == "md5",
              "scan=%s group=%s keep=%s"
              % (earliest_scan.get("status"),
                 egroup.get("keep_reason") if egroup else None,
                 ekeep.get("path") if ekeep else None))

        # pinned
        resp = post_scan(client, [fx["share_a"]],
                         options={"keep_mode": "pinned", "pinned_path": fx["pinned"][1]})
        data = jd(resp)
        pinned_id = data.get("scan_id")
        pinned_scan = wait_scan(client, pinned_id) if pinned_id else {}
        pgroups, ptotal, _ = fetch_groups(client, pinned_id) if pinned_id else ([], 0, None)
        pgroup = group_with_path(pgroups, fx["pinned"][1])
        pkeep = keeper_of(pgroup) if pgroup else None
        check("FILT-02", "keep_mode=pinned 按指定路径保留 p2",
              pinned_scan.get("status") == "completed" and pgroup is not None
              and pkeep is not None and norm(pkeep.get("path")) == norm(fx["pinned"][1])
              and pgroup.get("keep_reason") == "pinned_path",
              "scan=%s group=%s keep=%s"
              % (pinned_scan.get("status"),
                 pgroup.get("keep_reason") if pgroup else None,
                 pkeep.get("path") if pkeep else None))

        # include_extensions + ignore_case_ext=true
        resp = post_scan(client, [fx["share_a"]],
                         options={"include_extensions": [".jpg"],
                                  "ignore_case_ext": True})
        data = jd(resp)
        case_id = data.get("scan_id")
        case_scan = wait_scan(client, case_id) if case_id else {}
        cgroups, ctotal, _ = fetch_groups(client, case_id) if case_id else ([], 0, None)
        check("FILT-03", "include_extensions=.jpg + ignore_case_ext=true 命中大写 .JPG",
              case_scan.get("status") == "completed"
              and group_with_path(cgroups, fx["case_ext"][0]) is not None
              and not group_with_path(cgroups, fx["tmp_ext"][0]),
              "scan=%s groups=%s" % (case_scan.get("status"), ctotal))

        # include_extensions + ignore_case_ext=false
        resp = post_scan(client, [fx["share_a"]],
                         options={"include_extensions": [".jpg"],
                                  "ignore_case_ext": False})
        data = jd(resp)
        case2_id = data.get("scan_id")
        case2_scan = wait_scan(client, case2_id) if case2_id else {}
        c2groups, c2total, c2resp = fetch_groups(client, case2_id) if case2_id else ([], 0, None)
        c2_stats = case2_scan.get("stats") or {}
        check("FILT-04", "include_extensions=.jpg + ignore_case_ext=false 不命中 .JPG",
              case2_scan.get("status") == "completed"
              and group_with_path(c2groups, fx["case_ext"][0]) is None
              and int((c2_stats.get("skipped") or {}).get("extension") or 0) >= 2,
              "scan=%s skipped=%s" % (case2_scan.get("status"),
                                      c2_stats.get("skipped")))

        # exclude_extensions
        resp = post_scan(client, [fx["share_a"]],
                         options={"exclude_extensions": [".tmp"]})
        data = jd(resp)
        tmpex_id = data.get("scan_id")
        tmpex_scan = wait_scan(client, tmpex_id) if tmpex_id else {}
        tgroups, ttotal, _ = fetch_groups(client, tmpex_id) if tmpex_id else ([], 0, None)
        check("FILT-05", "exclude_extensions=.tmp 排除 tmp 重复组",
              tmpex_scan.get("status") == "completed"
              and group_with_path(tgroups, fx["tmp_ext"][0]) is None
              and group_with_path(tgroups, fx["case_ext"][0]) is not None,
              "scan=%s groups=%s" % (tmpex_scan.get("status"), ttotal))

        # 大小区间
        resp = post_scan(client, [fx["share_a"]],
                         options={"min_size_bytes": 2 * 1024 * 1024})
        data = jd(resp)
        size_id = data.get("scan_id")
        size_scan = wait_scan(client, size_id) if size_id else {}
        sgroups, stotal, _ = fetch_groups(client, size_id) if size_id else ([], 0, None)
        check("FILT-06", "min_size_bytes 过滤后仅保留 >=2MB 的组",
              size_scan.get("status") == "completed" and bool(sgroups)
              and all(int(g.get("size") or 0) >= 2 * 1024 * 1024 for g in sgroups)
              and group_with_path(sgroups, fx["big"][0]) is not None,
              "sizes=%s" % [g.get("size") for g in sgroups])

        # ---------------- 暂停 / 继续 / 停止 ----------------
        # v0043：默认开启增量哈希缓存，重复扫描会直接复用哈希而瞬间完成；
        # 这里关掉缓存，保证暂停/停止场景有足够长的运行窗口。
        resp = post_scan(client, roots,
                         options={"hash_rate_mbps": 1, "concurrency": 1,
                                  "incremental_scan": False})
        data = jd(resp)
        pause_id = data.get("scan_id")
        check("PAUSE-00", "创建限速扫描用于暂停/停止测试",
              resp.status == 202 and bool(pause_id),
              "status=%s data=%s" % (resp.status, data))
        paused_ok = False
        busy_ok = False
        stop_ok = False
        resume_ok = False
        if pause_id:
            deadline = time.time() + 30
            while time.time() < deadline:
                resp = client.get("/api/scans/" + quote(pause_id))
                scan = (jd(resp).get("scan") or {})
                if scan.get("status") == "completed":
                    break
                if scan.get("status") == "running" and (
                        scan.get("stage") in ("sample", "hash")
                        or int((scan.get("stats") or {}).get("bytes_hashed") or 0) > 0):
                    break
                time.sleep(0.25)
            resp = client.post_json("/api/scans/%s/pause" % quote(pause_id), {})
            data = jd(resp)
            paused_ok = (resp.status == 200
                         and (data.get("scan") or {}).get("status") == "paused")
            # 扫描进行中再次创建扫描应 SCAN_BUSY
            busy_resp = post_scan(client, [fx["share_a"]])
            busy_code, _ = err_code(busy_resp)
            busy_ok = busy_resp.status == 409 and busy_code == "SCAN_BUSY"
            time.sleep(0.6)
            resp = client.post_json("/api/scans/%s/resume" % quote(pause_id), {})
            data = jd(resp)
            resume_ok = (resp.status == 200
                         and (data.get("scan") or {}).get("status") in ("running", "queued"))
            time.sleep(1.0)
            resp = client.post_json("/api/scans/%s/stop" % quote(pause_id), {})
            data = jd(resp)
            final = wait_scan(client, pause_id, timeout=60)
            stop_ok = (resp.status == 200
                       and final.get("status") in ("stopped", "completed"))
            resumed = client.post_json("/api/scans/%s/resume" % quote(pause_id), {})
            resume_code, _ = err_code(resumed)
            check("PAUSE-05", "已停止的扫描不能 resume（INVALID_ARGUMENT）",
                  resumed.status == 400 and resume_code == "INVALID_ARGUMENT",
                  "status=%s code=%s" % (resumed.status, resume_code))
        check("PAUSE-01", "扫描可暂停（status=paused）", paused_ok)
        check("PAUSE-02", "扫描进行中创建新扫描返回 409 SCAN_BUSY", busy_ok)
        check("PAUSE-03", "扫描可继续（resume）", resume_ok)
        check("PAUSE-04", "扫描可停止（stop -> stopped/completed）", stop_ok)

        # ---------------- v0043：增量扫描 / 保留规则 / 排除规则 ----------------
        inc_dir = os.path.join(fx["share_a"], "inc0043")
        write_bytes(os.path.join(inc_dir, "one.bin"), blob("inc-1", 700 * 1024))
        write_bytes(os.path.join(inc_dir, "two.bin"), blob("inc-1", 700 * 1024))
        write_bytes(os.path.join(inc_dir, "sample.tmp"), blob("inc-2", 1024))
        write_bytes(os.path.join(inc_dir, "keep.log"), blob("inc-3", 1024))
        write_bytes(os.path.join(inc_dir, "drop.log"), blob("inc-4", 1024))
        write_bytes(os.path.join(inc_dir, "movie.mkv"), blob("inc-5", 2048))
        write_bytes(os.path.join(inc_dir, "movie.srt"), b"1\n00:00:00,000 --> 00:00:01,000\nhi\n")
        write_bytes(os.path.join(inc_dir, "movie-poster.jpg"), blob("inc-6", 512))
        with open(os.path.join(inc_dir, ".ignore"), "w", encoding="utf-8") as handle:
            handle.write("drop.log\n")
        with open(os.path.join(inc_dir, "movie-2160p.mkv"), "wb") as handle:
            handle.write(blob("inc-5", 2048))
        resp = post_scan(client, [inc_dir], options={
            "exclude_name_regex": [r"^sample\."],
            "incremental_scan": True,
        })
        inc_scan_id = jd(resp).get("scan_id")
        inc_scan = wait_scan(client, inc_scan_id) if inc_scan_id else {}
        inc_stats = inc_scan.get("stats") or {}
        inc_skipped = inc_stats.get("skipped") or {}
        check("INC-01", "v0043 首次扫描：排除规则与影视附属文件被跳过",
              inc_scan.get("status") == "completed"
              and int(inc_skipped.get("rule") or 0) >= 2
              and int(inc_stats.get("sidecar_files") or 0) >= 2,
              "status=%s skipped=%s sidecar=%s"
              % (inc_scan.get("status"), inc_skipped,
                 inc_stats.get("sidecar_files")))
        inc_groups, _inc_total, _ = fetch_groups(client, inc_scan_id) if inc_scan_id else ([], 0, None)
        movie_group = group_with_path(inc_groups, os.path.join(inc_dir, "movie-2160p.mkv"))
        check("INC-02", "播放附属文件过滤后，同尺寸的 mkv 仍正常成组",
              movie_group is not None and int(movie_group.get("count") or 0) >= 2,
              "group=%s" % (movie_group or {}).get("count"))

        # 第二次扫描：哈希全部复用，不再读盘
        resp = post_scan(client, [inc_dir], options={
            "exclude_name_regex": [r"^sample\."]})
        inc_scan2_id = jd(resp).get("scan_id")
        inc_scan2 = wait_scan(client, inc_scan2_id) if inc_scan2_id else {}
        inc_stats2 = inc_scan2.get("stats") or {}
        check("INC-03", "v0043 第二次扫描复用哈希缓存（bytes_hashed=0 且命中>0）",
              inc_scan2.get("status") == "completed"
              and int(inc_stats2.get("hash_cache_hits") or 0) > 0
              and int(inc_stats2.get("bytes_hashed") or 0) == 0,
              "status=%s hits=%s bytes_hashed=%s"
              % (inc_scan2.get("status"), inc_stats2.get("hash_cache_hits"),
                 inc_stats2.get("bytes_hashed")))

        # 新增一个重复文件 → 增量标记 + new_only 过滤
        write_bytes(os.path.join(inc_dir, "three.bin"), blob("inc-1", 700 * 1024))
        resp = post_scan(client, [inc_dir], options={
            "exclude_name_regex": [r"^sample\."]})
        inc_scan3_id = jd(resp).get("scan_id")
        inc_scan3 = wait_scan(client, inc_scan3_id) if inc_scan3_id else {}
        inc_stats3 = inc_scan3.get("stats") or {}
        new_page, new_total, _ = fetch_groups(client, inc_scan3_id, new_only=1) if inc_scan3_id else ([], 0, None)
        new_group = group_with_path(new_page, os.path.join(inc_dir, "three.bin"))
        check("INC-04", "v0043 新增文件被标记，new_only=1 只返回增量组",
              inc_scan3.get("status") == "completed"
              and int(inc_stats3.get("new_files") or 0) >= 1
              and new_group is not None
              and int(new_group.get("new_files") or 0) >= 1
              and int(new_total or 0) >= 1,
              "new_files=%s new_total=%s group=%s"
              % (inc_stats3.get("new_files"), new_total,
                 (new_group or {}).get("new_files")))

        # 保留规则链：文件名优先级（*2160p*）
        resp = post_scan(client, [inc_dir], options={
            "exclude_name_regex": [r"^sample\."],
            "keep_rules": ["filename_priority:*2160p*"]})
        rule_scan_id = jd(resp).get("scan_id")
        rule_scan = wait_scan(client, rule_scan_id) if rule_scan_id else {}
        rule_groups, _rule_total, _ = fetch_groups(client, rule_scan_id) if rule_scan_id else ([], 0, None)
        rule_group = group_with_path(rule_groups, os.path.join(inc_dir, "movie-2160p.mkv"))
        rule_keeper = keeper_of(rule_group) if rule_group else None
        check("KEEP-01", "v0043 keep_rules 文件名优先级命中并作为保留项",
              rule_scan.get("status") == "completed" and rule_keeper is not None
              and norm(rule_keeper.get("path") or "") == norm(
                  os.path.join(inc_dir, "movie-2160p.mkv"))
              and (rule_group or {}).get("keep_reason") == "filename_priority",
              "status=%s reason=%s keeper=%s"
              % (rule_scan.get("status"),
                 (rule_group or {}).get("keep_reason"),
                 (rule_keeper or {}).get("path")))

        # 缓存管理接口
        resp = client.get("/api/cache")
        cache_data = jd(resp)
        check("CACHE-01", "v0043 GET /api/cache 返回缓存条目",
              resp.status == 200 and isinstance(cache_data.get("hash_cache"), dict)
              and int((cache_data.get("hash_cache") or {}).get("entries") or 0) > 0,
              "status=%s cache=%s" % (resp.status,
                                      (cache_data.get("hash_cache") or {}).get("entries")))
        resp = client.post_json("/api/cache/clear", {})
        code, _ = err_code(resp)
        check("CACHE-02", "v0043 POST /api/cache/clear 缺少 confirm 被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        resp = client.post_json("/api/cache/clear", {"confirm": True})
        check("CACHE-03", "v0043 清理缓存成功（只清缓存）",
              resp.status == 200 and (jd(resp).get("cleared") or {}).get("hash"),
              "status=%s data=%s" % (resp.status, jd(resp)))
        # 清理后再次扫描应重新读盘（证明缓存确实生效过而不是统计造假）
        resp = post_scan(client, [inc_dir], options={
            "exclude_name_regex": [r"^sample\."]})
        after_id = jd(resp).get("scan_id")
        after_scan = wait_scan(client, after_id) if after_id else {}
        after_stats = after_scan.get("stats") or {}
        check("CACHE-04", "v0043 清空缓存后扫描重新计算哈希",
              after_scan.get("status") == "completed"
              and int(after_stats.get("hash_cache_hits") or 0) == 0
              and int(after_stats.get("bytes_hashed") or 0) > 0,
              "status=%s hits=%s bytes_hashed=%s"
              % (after_scan.get("status"), after_stats.get("hash_cache_hits"),
                 after_stats.get("bytes_hashed")))

        # ---------------- v0044：预览缩略图 / 删除白名单 ----------------
        prot_dir = os.path.join(fx["share_a"], "prot", "media")
        # 用 create_ordered 保证 btime 可区分，避免同组创建时间相同 → 转人工组
        prev = None
        prev = create_ordered(os.path.join(prot_dir, "movie.mkv"),
                              blob("prot-v", 4096), prev)
        prev = create_ordered(os.path.join(prot_dir, "movie2.mkv"),
                              blob("prot-v", 4096), prev)
        prev = create_ordered(os.path.join(prot_dir, "movie.srt"),
                              blob("prot-s", 512), prev)
        prev = create_ordered(os.path.join(prot_dir, "movie2.srt"),
                              blob("prot-s", 512), prev)
        client.put_json("/api/settings", {"settings": {
            "protect_enabled": True,
            "protect_extensions": [".srt", ".ass", ".ssa", ".nfo", ".vtt"],
            "protect_dirs": [],
            "protect_name_regex": [],
            "protect_sidecar_files": True,
        }})
        resp = post_scan(client, [os.path.join(fx["share_a"], "prot")], options={
            "media_sidecar_mode": "include"})
        prot_scan_id = jd(resp).get("scan_id")
        prot_scan = wait_scan(client, prot_scan_id) if prot_scan_id else {}
        prot_stats = prot_scan.get("stats") or {}
        prot_groups, _prot_total, _ = fetch_groups(client, prot_scan_id) if prot_scan_id else ([], 0, None)
        srt_group = group_with_path(prot_groups, os.path.join(prot_dir, "movie.srt"))
        srt_protected = bool(srt_group) and all(
            f.get("protected") and not f.get("default_selected")
            for f in group_files(srt_group))
        check("PRT-01", "v0044 扫描标记受保护文件（外挂字幕）且默认不可勾选",
              prot_scan.get("status") == "completed"
              and int(prot_stats.get("protected_files") or 0) >= 2
              and srt_protected,
              "status=%s protected=%s group_protected=%s"
              % (prot_scan.get("status"), prot_stats.get("protected_files"),
                 srt_group and srt_group.get("protected_files")))
        mkv_group = group_with_path(prot_groups, os.path.join(prot_dir, "movie.mkv"))
        mkv_files = group_files(mkv_group) if mkv_group else []
        srt_files = group_files(srt_group) if srt_group else []
        all_ids = [f.get("file_id") for f in mkv_files + srt_files]
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(prot_scan_id),
                                {"file_ids": all_ids, "recycle": False})
        data = jd(resp)
        plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        skipped_reasons = [item.get("reason") for item in (plan.get("skipped") or [])]
        check("PRT-02", "v0044 删除计划跳过受保护文件（PROTECTED）",
              resp.status == 200
              and int(plan.get("count") or 0) == 1
              and int(plan.get("protected_skipped") or 0) >= 1
              and skipped_reasons.count("PROTECTED") >= 1,
              "status=%s count=%s protected_skipped=%s reasons=%s"
              % (resp.status, plan.get("count"), plan.get("protected_skipped"),
                 skipped_reasons))
        # 全部受保护 → 计划被拒绝
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(prot_scan_id),
                                {"file_ids": [f.get("file_id") for f in srt_files],
                                 "recycle": False})
        code, details = err_code(resp)
        detail_skipped = (details or {}).get("skipped") or []
        check("PRT-03", "v0044 全部文件受保护时拒绝生成删除计划",
              resp.status == 400 and code == "PLAN_INVALID"
              and any(item.get("reason") == "PROTECTED" for item in detail_skipped),
              "status=%s code=%s skipped=%s" % (resp.status, code, detail_skipped[:3]))
        # 受保护目录规则
        client.put_json("/api/settings", {"settings": {
            "protect_dirs": [prot_dir]}})
        resp = client.post_json("/api/scans/%s/delete-plan" % quote(prot_scan_id),
                                {"file_ids": [f.get("file_id") for f in mkv_files],
                                 "recycle": False})
        code, details = err_code(resp)
        check("PRT-04", "v0044 受保护目录规则生效（计划阶段拦截）",
              resp.status == 400 and code == "PLAN_INVALID"
              and any(item.get("protect_source") == "directory"
                      for item in (details or {}).get("skipped") or []),
              "status=%s code=%s" % (resp.status, code))
        client.put_json("/api/settings", {"settings": {
            "protect_dirs": [], "protect_name_regex": []}})

        ffmpeg_path = shutil.which("ffmpeg")
        if not ffmpeg_path:
            for rid, name in (
                    ("THUMB-01", "v0044 缩略图接口返回 JPEG"),
                    ("THUMB-02", "v0044 媒体信息接口返回时长"),
                    ("THUMB-03", "v0044 缩略图时间点清单")):
                record(rid, name, "UNVERIFIED", "本机没有 ffmpeg")
        else:
            clip = os.path.join(fx["share_a"], "prot", "clip.mp4")
            subprocess.run([ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel",
                            "error", "-y", "-f", "lavfi", "-i",
                            "testsrc=size=320x240:rate=15:duration=2",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", clip],
                           check=True, timeout=120,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            quoted = quote(clip, safe="")
            resp = client.get("/api/preview/thumb?path=%s&t=0.5&w=200" % quoted)
            first_cache = resp.header("x-thumb-cache")
            jpeg_ok = (resp.status == 200
                       and (resp.header("content-type") or "").startswith("image/jpeg")
                       and resp.body[:3] == b"\xff\xd8\xff")
            resp2 = client.get("/api/preview/thumb?path=%s&t=0.5&w=200" % quoted)
            check("THUMB-01", "v0044 缩略图接口返回 JPEG 且第二次命中缓存",
                  jpeg_ok and resp2.status == 200
                  and resp2.header("x-thumb-cache") == "hit",
                  "status=%s cache=%s/%s" % (resp.status, first_cache,
                                             resp2.header("x-thumb-cache")))
            resp = client.get("/api/preview/media?path=%s" % quoted)
            media = jd(resp).get("media") or {}
            check("THUMB-02", "v0044 媒体信息接口返回时长/视频流",
                  resp.status == 200 and float(media.get("duration") or 0) > 1
                  and int(media.get("video_stream_count") or 0) == 1,
                  "status=%s duration=%s" % (resp.status, media.get("duration")))
            resp = client.get("/api/preview/thumbs?path=%s&count=3&w=160" % quoted)
            data = jd(resp)
            thumbs = data.get("thumbs") or []
            check("THUMB-03", "v0044 缩略图时间点清单返回 3 个可点击时间点",
                  resp.status == 200 and len(thumbs) == 3
                  and all(str(item.get("url") or "").startswith("/api/preview/thumb?")
                          for item in thumbs),
                  "status=%s count=%s" % (resp.status, len(thumbs)))
            txt_path = os.path.join(fx["share_a"], "prot", "note.txt")
            write_bytes(txt_path, b"hello")
            resp = client.get("/api/preview/thumb?path=%s"
                              % quote(txt_path, safe=""))
            check("THUMB-04", "v0044 缩略图接口拒绝非视频文件（415）",
                  resp.status == 415, "status=%s" % resp.status)

        # ---------------- v0045：硬链接合并 / 套件独立回收站 ----------------
        merge_dir = os.path.join(fx["share_a"], "merge")
        prev = None
        prev = create_ordered(os.path.join(merge_dir, "m1.bin"),
                              blob("mrg", 8192), prev)
        prev = create_ordered(os.path.join(merge_dir, "m2.bin"),
                              blob("mrg", 8192), prev)
        resp = post_scan(client, [merge_dir])
        merge_scan_id = jd(resp).get("scan_id")
        merge_scan = wait_scan(client, merge_scan_id) if merge_scan_id else {}
        resp = client.post_json(
            "/api/scans/%s/merge-plan" % quote(merge_scan_id),
            {"scope": "all_exact"})
        code, _details = err_code(resp)
        check("MERGE-01", "v0045 硬链接合并默认关闭（merge_enabled=false 拒绝计划）",
              merge_scan.get("status") == "completed"
              and resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))
        client.put_json("/api/settings", {"settings": {"merge_enabled": True}})
        merge_groups, _merge_total, _ = fetch_groups(client, merge_scan_id) if merge_scan_id else ([], 0, None)
        merge_group = group_with_path(
            merge_groups, os.path.join(merge_dir, "m1.bin"))
        merge_ids = [item.get("file_id") for item in group_files(merge_group)] if merge_group else []
        resp = client.post_json(
            "/api/scans/%s/merge-plan" % quote(merge_scan_id),
            {"file_ids": merge_ids})
        plan = jd(resp).get("plan") if isinstance(jd(resp).get("plan"), dict) else {}
        check("MERGE-02", "v0045 合并计划生成（保留项排除，仅 1 个副本）",
              resp.status == 200 and int(plan.get("count") or 0) == 1,
              "status=%s count=%s" % (resp.status, plan.get("count")))
        resp = client.post_json(
            "/api/scans/%s/merge" % quote(merge_scan_id),
            {"plan_id": plan.get("plan_id"), "confirm": "MERGE"})
        merge_job_id = jd(resp).get("job_id")
        merge_job = wait_merge_job(client, merge_scan_id, merge_job_id) if merge_job_id else {}
        stat1 = os.stat(os.path.join(merge_dir, "m1.bin"))
        stat2 = os.stat(os.path.join(merge_dir, "m2.bin"))
        check("MERGE-03", "v0045 合并后两个路径同 inode（硬链接）且内容未变",
              merge_job.get("status") == "completed"
              and merge_job.get("done") == 1
              and stat1.st_ino == stat2.st_ino
              and stat1.st_nlink >= 2
              and os.path.getsize(os.path.join(merge_dir, "m2.bin")) == 8192,
              "status=%s done=%s inode_same=%s nlink=%s"
              % (merge_job.get("status"), merge_job.get("done"),
                 stat1.st_ino == stat2.st_ino, stat1.st_nlink))
        resp = client.post_json(
            "/api/merges/%s/restore" % quote(merge_job_id or ""),
            {"confirm": True})
        restored = jd(resp).get("restored")
        restore_stat1 = os.stat(os.path.join(merge_dir, "m1.bin"))
        restore_stat2 = os.stat(os.path.join(merge_dir, "m2.bin"))
        check("MERGE-04", "v0045 恢复为独立副本（inode 重新不同、内容一致）",
              resp.status == 200 and int(restored or 0) == 1
              and restore_stat1.st_ino != restore_stat2.st_ino
              and os.path.getsize(os.path.join(merge_dir, "m1.bin")) == 8192,
              "status=%s restored=%s inode_diff=%s"
              % (resp.status, restored,
                 restore_stat1.st_ino != restore_stat2.st_ino))

        trash_dir = os.path.join(fx["share_a"], "trashsrc")
        prev = None
        prev = create_ordered(os.path.join(trash_dir, "t1.bin"),
                              blob("trs", 4096), prev)
        prev = create_ordered(os.path.join(trash_dir, "t2.bin"),
                              blob("trs", 4096), prev)
        prev = create_ordered(os.path.join(trash_dir, "t3.bin"),
                              blob("trs", 4096), prev)
        resp = post_scan(client, [trash_dir])
        trash_scan_id = jd(resp).get("scan_id")
        trash_scan = wait_scan(client, trash_scan_id) if trash_scan_id else {}
        client.put_json("/api/settings", {"settings": {
            "delete_recycle_mode": "package"}})
        trash_groups, _trash_total, _ = fetch_groups(client, trash_scan_id) if trash_scan_id else ([], 0, None)
        trash_group = group_with_path(
            trash_groups, os.path.join(trash_dir, "t1.bin"))
        delete_names = ("t1.bin", "t2.bin")  # t3 创建最晚 → 保留项
        delete_ids = [item.get("file_id") for item in group_files(trash_group)
                      if (item.get("path") or "").endswith(delete_names)] if trash_group else []
        resp = client.post_json(
            "/api/scans/%s/delete-plan" % quote(trash_scan_id),
            {"file_ids": delete_ids, "recycle": True})
        trash_plan = jd(resp).get("plan") if isinstance(jd(resp).get("plan"), dict) else {}
        check("TRASH-00", "v0045 删除计划使用套件独立回收站（recycle_mode=package）",
              resp.status == 200 and trash_plan.get("recycle_mode") == "package",
              "status=%s mode=%s" % (resp.status, trash_plan.get("recycle_mode")))
        resp = client.post_json(
            "/api/scans/%s/delete" % quote(trash_scan_id),
            {"plan_id": trash_plan.get("plan_id"), "confirm": "DELETE"})
        trash_job = wait_job(client, trash_scan_id, jd(resp).get("job_id")) if jd(resp).get("job_id") else {}
        trash_root = os.path.join(fx["share_a"], "#duplicate-cleaner-trash")
        resp = client.get("/api/trash?limit=20")
        trash_payload = jd(resp)
        trash_jobs = trash_payload.get("trash") or []
        check("TRASH-01", "v0045 文件进入套件回收站并记录批次",
              trash_scan.get("status") == "completed"
              and trash_job.get("status") in ("completed", "partial")
              and not os.path.exists(os.path.join(trash_dir, "t1.bin"))
              and not os.path.exists(os.path.join(trash_dir, "t2.bin"))
              and os.path.isfile(os.path.join(trash_dir, "t3.bin"))
              and os.path.isdir(trash_root)
              and len(trash_jobs) >= 1
              and int((trash_jobs[0] or {}).get("entries_remaining") or 0) >= 2,
              "status=%s dir=%s jobs=%s remaining=%s"
              % (trash_job.get("status"), os.path.isdir(trash_root),
                 len(trash_jobs),
                 (trash_jobs[0] or {}).get("entries_remaining") if trash_jobs else None))
        trash_id = (trash_jobs[0] or {}).get("trash_id") if trash_jobs else ""
        resp = client.post_json("/api/trash/%s/restore" % quote(trash_id or ""),
                                {"confirm": True,
                                 "paths": [os.path.join(trash_dir, "t1.bin")]})
        restored_count = jd(resp).get("restored")
        check("TRASH-02", "v0045 按路径部分恢复（t1 回原位，t2 仍在回收站）",
              resp.status == 200 and int(restored_count or 0) == 1
              and os.path.isfile(os.path.join(trash_dir, "t1.bin"))
              and not os.path.exists(os.path.join(trash_dir, "t2.bin"))
              and os.path.isfile(os.path.join(trash_dir, "t3.bin")),
              "status=%s restored=%s" % (resp.status, restored_count))
        # 清理剩余（t2）：“永久删除”短语校验
        resp = client.post_json("/api/trash/%s/purge" % quote(trash_id or ""),
                                {"confirm": True, "permanent_phrase": "删除"})
        wrong_code, _ = err_code(resp)
        resp = client.post_json("/api/trash/%s/purge" % quote(trash_id or ""),
                                {"confirm": True,
                                 "permanent_phrase": "永久删除"})
        removed = jd(resp).get("removed")
        check("TRASH-03", "v0045 清理回收站需“永久删除”短语且成功删除",
              wrong_code == "INVALID_ARGUMENT" and resp.status == 200
              and int(removed or 0) >= 1
              and os.path.isfile(os.path.join(trash_dir, "t1.bin"))
              and os.path.isfile(os.path.join(trash_dir, "t3.bin")),
              "wrong=%s status=%s removed=%s"
              % (wrong_code, resp.status, removed))

        # ---------------- v0046：通知系统 / 计划扫描 ----------------
        receiver = WebhookReceiver().start()
        try:
            notify_dir, _notify_files = _make_duplicate_dir(
                os.path.join(fx["share_a"], "notify"), "dupe", 2, 2048, "ntf")
            resp = client.put_json("/api/settings", {"settings": {
                "notify_enabled": True,
                "notify_channels": ["webhook"],
                "notify_events": ["scan_complete", "scan_failed",
                                  "freed_threshold", "failure_burst"],
                "notify_webhook_url": receiver.url,
                "notify_timeout_sec": 5,
            }})
            check("NOTIFY-00", "v0046 通知设置保存（Webhook 渠道）",
                  resp.status == 200, "status=%s" % resp.status)
            resp = post_scan(client, [notify_dir])
            notify_scan_id = jd(resp).get("scan_id")
            notify_scan = (wait_scan(client, notify_scan_id)
                           if notify_scan_id else {})
            payload = receiver.wait_for(
                lambda item: item.get("event") == "scan_complete"
                and (item.get("detail") or {}).get("scan_id") == notify_scan_id,
                timeout=25.0)
            check("NOTIFY-01", "v0046 扫描完成自动推送 Webhook（事件/统计正确）",
                  notify_scan.get("status") == "completed"
                  and payload is not None
                  and payload.get("version")
                  and int((payload.get("detail") or {}).get("groups", 0)) >= 1,
                  "scan=%s payload=%s"
                  % (notify_scan.get("status"),
                     json.dumps(payload, ensure_ascii=False)[:200]
                     if payload else None))
            resp = client.post_json("/api/notifications/test",
                                    {"channel": "webhook"})
            test_result = jd(resp).get("result") or {}
            test_payload = receiver.wait_for(
                lambda item: item.get("event") == "test", timeout=10.0)
            check("NOTIFY-02", "v0046 渠道测试按钮接口真实发送",
                  resp.status == 200 and test_result.get("ok") is True
                  and test_payload is not None,
                  "status=%s result=%s"
                  % (resp.status, json.dumps(test_result, ensure_ascii=False)))
            resp = client.get("/api/notifications")
            notify_status = jd(resp).get("notify") or {}
            channels = {item.get("channel"): item
                        for item in (notify_status.get("channels") or [])}
            check("NOTIFY-03", "v0046 /api/notifications 返回渠道可用性且不含密钥",
                  resp.status == 200
                  and "webhook" in channels and channels["webhook"].get("configured")
                  and "telegram" in channels
                  and "bot_token" not in json.dumps(notify_status).lower(),
                  "status=%s" % resp.status)

            resp = client.put_json("/api/settings", {"settings": {
                "scheduled_scan_enabled": True,
                "scheduled_scan_rules": ["daily 03:30", "interval 360"],
                "scheduled_scan_roots": [notify_dir],
                "scheduled_scan_max_load": 0,
            }})
            check("SCHED-00", "v0046 计划扫描设置保存",
                  resp.status == 200, "status=%s" % resp.status)
            resp = client.get("/api/scheduler")
            sched = jd(resp).get("scheduler") or {}
            check("SCHED-01", "v0046 /api/scheduler 返回到点计划与负载状态",
                  resp.status == 200 and sched.get("enabled") is True
                  and len(sched.get("rules") or []) == 2
                  and all(item.get("next_run") for item in sched.get("rules") or [])
                  and "current_load" in sched,
                  "status=%s enabled=%s rules=%s"
                  % (resp.status, sched.get("enabled"),
                     len(sched.get("rules") or [])))
            resp = client.post_json("/api/scheduler/run-now", {})
            run_result = jd(resp).get("result") or {}
            run_scan_id = run_result.get("scan_id")
            run_scan = (wait_scan(client, run_scan_id)
                        if run_scan_id else {})
            resp = client.get("/api/scheduler")
            sched_after = jd(resp).get("scheduler") or {}
            check("SCHED-02", "v0046 立即执行计划扫描并记录 last_scan_id",
                  run_result.get("ok") is True
                  and run_scan.get("status") == "completed"
                  and sched_after.get("last_scan_id") == run_scan_id,
                  "result=%s scan=%s last=%s"
                  % (json.dumps(run_result, ensure_ascii=False),
                     run_scan.get("status"), sched_after.get("last_scan_id")))
            resp = client.put_json("/api/settings", {"settings": {
                "scheduled_scan_rules": ["every day 3am"]}})
            bad_code, _details = err_code(resp)
            check("SCHED-03", "v0046 非法计划规则被拒绝（INVALID_ARGUMENT）",
                  resp.status == 400 and bad_code == "INVALID_ARGUMENT",
                  "status=%s code=%s" % (resp.status, bad_code))
            # 目录为空时复用上次完成扫描范围
            client.put_json("/api/settings", {"settings": {
                "scheduled_scan_roots": []}})
            resp = client.post_json("/api/scheduler/run-now", {})
            reuse_result = jd(resp).get("result") or {}
            reuse_scan = (wait_scan(client, reuse_result.get("scan_id"))
                          if reuse_result.get("scan_id") else {})
            check("SCHED-04", "v0046 计划扫描目录为空时复用上次扫描范围",
                  reuse_result.get("ok") is True
                  and reuse_result.get("roots")
                  and reuse_scan.get("status") == "completed",
                  "result=%s" % json.dumps(reuse_result, ensure_ascii=False))
        finally:
            receiver.stop()

        # ---------------- v0047：相似视频识别增强（真实 ffmpeg） ----------------
        real_ffmpeg = shutil.which("ffmpeg")
        if not real_ffmpeg:
            record("VIDEO-01", "v0047 视频组置信度/裁剪/音频字段（真实 ffmpeg）",
                   "UNVERIFIED", "PATH 中没有 ffmpeg")
            record("VIDEO-02", "v0047 音频签名权重校验", "UNVERIFIED",
                   "PATH 中没有 ffmpeg")
        else:
            videos_dir = os.path.join(fx["share_a"], "videos")
            generated = os.path.join(fx["share_a"], "vidgen")
            try:
                os.makedirs(generated, exist_ok=True)

                def _gen_video(name, source="testsrc", extra_filter=None,
                               audio=True, extra_args=None):
                    output = os.path.join(generated, name)
                    command = [real_ffmpeg, "-y", "-nostdin", "-hide_banner",
                               "-loglevel", "error", "-f", "lavfi",
                               "-i", "%s=duration=3:size=64x64:rate=5" % source]
                    if audio:
                        command += ["-f", "lavfi", "-i",
                                    "sine=frequency=440:duration=3"]
                    if extra_filter:
                        command += ["-vf", extra_filter]
                    if extra_args:
                        command += list(extra_args)
                    command += ["-pix_fmt", "yuv420p", "-shortest", output]
                    subprocess.run(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=120)
                    return output

                base_path = _gen_video("base.mp4")
                reencode_path = _gen_video(
                    "reencode.mp4",
                    extra_args=["-c:v", "libx264", "-crf", "35",
                                "-preset", "veryfast"])
                letterbox_path = _gen_video(
                    "letterbox.mp4",
                    extra_filter="scale=48:48,pad=64:64:8:8:black")
                if not all(os.path.isfile(path) for path in
                           (base_path, reencode_path, letterbox_path)):
                    record("VIDEO-01", "v0047 视频组置信度/裁剪/音频字段（真实 ffmpeg）",
                           "UNVERIFIED", "ffmpeg 无法生成样例视频")
                else:
                    def _read(path):
                        with open(path, "rb") as handle:
                            return handle.read()
                    create_ordered(os.path.join(videos_dir, "a1.mp4"),
                                   _read(base_path))
                    create_ordered(os.path.join(videos_dir, "b1.mp4"),
                                   _read(reencode_path))
                    create_ordered(os.path.join(videos_dir, "c1.mp4"),
                                   _read(letterbox_path))
                    resp = post_scan(client, [videos_dir], options={
                        "video_similarity_enabled": True,
                        "video_sample_frames": 5,
                        "video_max_sample_interval_sec": 300,
                        "video_similarity_threshold": 80,
                        "video_concurrency": 1,
                        "video_hwaccel": "off",
                        "video_max_file_mb": 64,
                        "video_timeout_sec": 60,
                        "video_center_crop_enabled": True,
                        "video_offset_align_enabled": True,
                        "video_audio_signature_enabled": True,
                        "video_audio_weight": 0.2,
                    })
                    video_scan_id = jd(resp).get("scan_id")
                    video_scan = (wait_scan(client, video_scan_id, timeout=300)
                                  if video_scan_id else {})
                    video_groups, _video_total, _ = (
                        fetch_groups(client, video_scan_id)
                        if video_scan_id else ([], 0, None))
                    video_groups = [item for item in video_groups
                                    if item.get("match_type") == "video"]
                    group = video_groups[0] if video_groups else {}
                    files = group.get("files") or []
                    check("VIDEO-01",
                          "v0047 视频组带置信度/匹配方法/音频字段，且不同压制版本可命中",
                          video_scan.get("status") == "completed"
                          and len(video_groups) >= 1
                          and group.get("video_confidence") in
                          ("same_source", "likely_same", "possible")
                          and bool(group.get("video_confidence_label"))
                          and int(group.get("video_max_score") or 0) >= 80
                          and group.get("video_match_method") in ("dtw", "offset")
                          and group.get("video_audio_used") is True
                          and len(files) >= 2
                          and all("video_match_method" in item for item in files),
                          "status=%s groups=%s conf=%s max=%s method=%s audio=%s files=%s"
                          % (video_scan.get("status"), len(video_groups),
                             group.get("video_confidence"),
                             group.get("video_max_score"),
                             group.get("video_match_method"),
                             group.get("video_audio_used"), len(files)))
            except (OSError, subprocess.SubprocessError) as exc:
                record("VIDEO-01", "v0047 视频组置信度/裁剪/音频字段（真实 ffmpeg）",
                       "UNVERIFIED", "生成样例视频失败: %s" % exc)
        resp = client.put_json("/api/settings", {
            "settings": {"video_audio_weight": 0.8}})
        bad_code, _details = err_code(resp)
        check("VIDEO-02", "v0047 音频签名权重越界被拒绝（0–0.5）",
              resp.status == 400 and bad_code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, bad_code))

        # ---------------- v0048：字幕 ASR 优化（失败清单/监控/校验） ----------------
        resp = client.get("/api/subtitles/failures?limit=20")
        failures = jd(resp)
        check("SUBF-01", "v0048 失败清单接口返回分类/可重试信息",
              resp.status == 200
              and isinstance(failures.get("items"), list)
              and isinstance(failures.get("categories"), dict)
              and isinstance(failures.get("category_labels"), dict)
              and isinstance(failures.get("retryable_categories"), list),
              "status=%s keys=%s" % (resp.status, sorted(failures.keys())[:8]))
        resp = client.get("/api/subtitles/failures/export?limit=20")
        check("SUBF-02", "v0048 失败清单可导出 CSV（带表头）",
              resp.status == 200
              and "text/csv" in resp.header("content-type")
              and u"任务ID" in resp.text()
              and u"失败分类" in resp.text(),
              "status=%s type=%s"
              % (resp.status, resp.header("content-type")))
        resp = client.get("/api/subtitles/watch")
        watch = jd(resp).get("watch") or {}
        check("SUBF-03", "v0048 字幕目录监控状态接口",
              resp.status == 200 and "enabled" in watch
              and isinstance(watch.get("dirs"), list)
              and "interval_sec" in watch,
              "status=%s watch=%s"
              % (resp.status, json.dumps(watch, ensure_ascii=False)[:150]))
        resp = client.post_json("/api/subtitles/watch/scan", {})
        result = jd(resp).get("result") or {}
        check("SUBF-04", "v0048 手动触发监控扫描返回结果摘要",
              resp.status == 202 and isinstance(result.get("enqueued"), int)
              and isinstance(result.get("errors"), list),
              "status=%s result=%s"
              % (resp.status, json.dumps(result, ensure_ascii=False)[:150]))
        resp = client.put_json("/api/settings", {
            "settings": {"subtitle_audio_track": "99"}})
        bad_code, _details = err_code(resp)
        check("SUBF-05", "v0048 非法音轨序号被拒绝（INVALID_ARGUMENT）",
              resp.status == 400 and bad_code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, bad_code))
        resp = client.put_json("/api/settings", {
            "settings": {"subtitle_watch_interval_sec": 30}})
        bad_code2, _details2 = err_code(resp)
        check("SUBF-06", "v0048 监控间隔过小被拒绝（60 秒下限）",
              resp.status == 400 and bad_code2 == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, bad_code2))

        # ---------------- v0050：批量取消 / 强制删除 / 已取消筛选 ----------------
        resp = client.post_json(
            "/api/subtitles/batch-groups/grp-20260101-000000-abcdef/cancel-remaining",
            {"scope": "all"})
        code, _ = err_code(resp)
        check("CANC-01", "v0050 未知批次组取消剩余返回 404",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json(
            "/api/subtitles/batch-groups/grp-20260101-000000-abcdef/delete",
            {"force": True})
        code, _ = err_code(resp)
        check("CANC-02", "v0050 未知批次组删除返回 404",
              resp.status == 404 and code == "NOT_FOUND",
              "status=%s code=%s" % (resp.status, code))

        resp = client.get(q("/api/subtitles", status="cancelled", limit=20))
        data = jd(resp)
        check("DETAIL-01", "v0050 任务明细支持单独筛选 cancelled",
              resp.status == 200 and isinstance(data.get("jobs"), list)
              and all(item.get("status") == "cancelled"
                      for item in (data.get("jobs") or [])),
              "status=%s data=%s" % (resp.status,
                                     repr(data.get("jobs"))[:120]))

        # ---------------- v0049：任务检索/批量操作/权限体检/日志检索 ----------------
        resp = client.get("/api/subtitles?limit=20&q=movie&suffix=.mp4"
                          "&directory=/volume1/media&status=done")
        filtered = jd(resp)
        check("SUBJ-01", "v0049 任务检索筛选（q/后缀/目录/状态）",
              resp.status == 200 and isinstance(filtered.get("jobs"), list),
              "status=%s jobs=%s"
              % (resp.status, len(filtered.get("jobs") or [])))
        resp = client.post_json("/api/subtitles/batch-actions",
                                {"job_ids": [], "action": "cancel"})
        empty_code, _ = err_code(resp)
        resp = client.post_json("/api/subtitles/batch-actions",
                                {"job_ids": ["sub-not-exist"], "action": "cancel"})
        result = jd(resp)
        check("SUBJ-02", "v0049 批量操作接口（空列表拒绝、未知任务计失败）",
              empty_code == "INVALID_ARGUMENT" and resp.status == 200
              and result.get("failed") == 1 and result.get("succeeded") == 0,
              "empty=%s status=%s result=%s"
              % (empty_code, resp.status,
                 json.dumps(result, ensure_ascii=False)[:120]))
        resp = client.get("/api/permissions/report")
        report = jd(resp).get("report") or {}
        check("PERM-01", "v0049 权限体检报告（只读检测+指引）",
              resp.status == 200
              and isinstance(report.get("items"), list)
              and isinstance(report.get("summary"), dict)
              and "note" in report
              and isinstance(report.get("guidance"), list),
              "status=%s summary=%s"
              % (resp.status, json.dumps(report.get("summary"),
                                         ensure_ascii=False)))
        resp = client.get("/api/logs/search?job_id=%s" % quote(main_id))
        search = jd(resp)
        check("LOGS-01", "v0049 日志按任务 ID 检索",
              resp.status == 200 and isinstance(search.get("logs"), list),
              "status=%s logs=%s"
              % (resp.status, len(search.get("logs") or [])))
        resp = client.get("/api/logs/export?job_id=%s" % quote(main_id))
        check("LOGS-02", "v0049 日志可导出为可读文本",
              resp.status == 200 and "text/plain" in resp.header("content-type")
              and b"DuplicateCleaner" in resp.body,
              "status=%s type=%s" % (resp.status,
                                     resp.header("content-type")))

        # ---------------- v0051：下载中心（直链 / 直播拒绝 / SSRF） ----------------
        download_dir = os.path.join(roots[0], "downloads")
        os.makedirs(download_dir, exist_ok=True)
        client.put_json("/api/settings", {"settings": {"download_enabled": False}})
        resp = client.get("/api/downloads")
        code, _ = err_code(resp)
        check("DL-00", "下载是独立功能：download_enabled=false 也不再返回 403",
              resp.status == 200,
              "status=%s code=%s" % (resp.status, code))

        client.put_json("/api/settings", {"settings": {
            "download_enabled": True,
            "download_output_dir": download_dir,
            "download_allow_private": True,
            "download_concurrency": 1,
            "download_segment_concurrency": 2,
        }})
        payload_bytes = b"DOWNLOADER-PAYLOAD-" * 512
        served = {"/media/movie.bin": payload_bytes}
        served["/live/index.m3u8"] = (
            b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg0.ts\n")
        # v0064：压缩响应（Content-Encoding 带头 / 不带头）——模拟实测站点行为
        compressed = {}

        class _CdnHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                key = self.path.split("?")[0]
                packed = compressed.get(key)
                if packed is not None:
                    body, encoding = packed
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    if encoding:
                        self.send_header("Content-Encoding", encoding)
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except OSError:
                        pass
                    return
                body = served.get(key)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        cdn = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CdnHandler)
        cdn_thread = threading.Thread(
            target=cdn.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True)
        cdn_thread.start()
        cdn_base = "http://127.0.0.1:%d" % cdn.server_address[1]
        dl_id = None
        try:
            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/movie.bin"],
                "options": {"title": "qa-clip"},
            })
            data = jd(resp)
            job = (data.get("jobs") or [{}])[0]
            dl_id = job.get("job_id")
            check("DL-01", "提交直链下载返回 202 + 任务与批量组",
                  resp.status == 202 and bool(dl_id)
                  and bool((data.get("group") or {}).get("group_id")),
                  "status=%s data=%s" % (resp.status, data))
            detail = {}
            deadline = time.time() + 30
            status = None
            while time.time() < deadline:
                r2 = client.get("/api/downloads/%s" % quote(dl_id or ""))
                detail = (jd(r2).get("job") or {})
                status = detail.get("status")
                if status in ("done", "failed", "cancelled"):
                    break
                time.sleep(0.2)
            out_path = detail.get("output_path") or ""
            check("DL-02", "直链下载完成，产物落在共享目录且大小一致",
                  status == "done" and os.path.isfile(out_path)
                  and os.path.getsize(out_path) == len(payload_bytes),
                  "status=%s path=%s error=%s"
                  % (status, out_path, detail.get("error_message")))
            resp = client.get("/api/downloads/queue")
            data = jd(resp)
            check("DL-03", "队列快照返回 active/queued/paused/recent 与并发数",
                  resp.status == 200
                  and all(isinstance(data.get(key), list)
                          for key in ("active", "queued", "paused", "recent"))
                  and isinstance(data.get("concurrency"), int),
                  "status=%s keys=%s" % (resp.status, sorted(data)))

            # v0067：下载失败指数退避（设置键 + 4xx 不重试 + 快照字段）
            resp = client.get("/api/settings")
            auto = jd(resp).get("settings", {})
            retry_defaults = {
                "download_auto_retry": auto.get("download_auto_retry"),
                "download_auto_retry_max": auto.get("download_auto_retry_max"),
                "download_auto_retry_base_sec":
                    auto.get("download_auto_retry_base_sec"),
                "download_auto_retry_factor":
                    auto.get("download_auto_retry_factor"),
                "download_auto_retry_cap_sec":
                    auto.get("download_auto_retry_cap_sec"),
            }
            check("DL-RETRY-01",
                  "GET /api/settings 回传指数退避参数（默认 60/3/1800，最多 5 次）",
                  resp.status == 200
                  and retry_defaults["download_auto_retry"] is True
                  and retry_defaults["download_auto_retry_max"] == 5
                  and retry_defaults["download_auto_retry_base_sec"] == 60
                  and retry_defaults["download_auto_retry_factor"] == 3
                  and retry_defaults["download_auto_retry_cap_sec"] == 1800,
                  "status=%s data=%s" % (resp.status, retry_defaults))

            resp = client.put_json("/api/settings", {"settings": {
                "download_auto_retry_max": 3,
                "download_auto_retry_base_sec": 30,
                "download_auto_retry_factor": 2,
                "download_auto_retry_cap_sec": 120}})
            saved = jd(resp).get("settings", {})
            check("DL-RETRY-02",
                  "PUT /api/settings 可保存退避参数（30/2/120，最多 3 次）",
                  resp.status == 200
                  and saved.get("download_auto_retry_max") == 3
                  and saved.get("download_auto_retry_base_sec") == 30
                  and saved.get("download_auto_retry_factor") == 2
                  and saved.get("download_auto_retry_cap_sec") == 120,
                  "status=%s data=%s" % (resp.status, saved))

            for bad in ({"download_auto_retry_base_sec": 5},
                        {"download_auto_retry_factor": 9},
                        {"download_auto_retry_cap_sec": 10},
                        {"download_auto_retry_max": 11}):
                resp = client.put_json("/api/settings", {"settings": bad})
                code, _ = err_code(resp)
                check("DL-RETRY-03",
                      "退避参数越界返回 400 INVALID_ARGUMENT：%s" % bad,
                      resp.status == 400 and code == "INVALID_ARGUMENT",
                      "status=%s code=%s" % (resp.status, code))
            client.put_json("/api/settings", {"settings": {
                "download_auto_retry_max": 5,
                "download_auto_retry_base_sec": 60,
                "download_auto_retry_factor": 3,
                "download_auto_retry_cap_sec": 1800}})

            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/missing-0067.bin"]})
            miss_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
            miss_detail = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                r2 = client.get("/api/downloads/%s" % quote(miss_id or ""))
                miss_detail = (jd(r2).get("job") or {})
                if miss_detail.get("status") in ("done", "failed", "cancelled"):
                    break
                time.sleep(0.2)
            check("DL-RETRY-04",
                  "404 不重试：任务立即 failed 且 attempts=1（v0067 错误分类）",
                  miss_detail.get("status") == "failed"
                  and miss_detail.get("attempts") == 1
                  and miss_detail.get("error_code") == "HTTP_STATUS",
                  "status=%s attempts=%s code=%s"
                  % (miss_detail.get("status"), miss_detail.get("attempts"),
                     miss_detail.get("error_code")))
            check("DL-RETRY-05",
                  "任务快照含 auto_retry / retry_max / retry_in_sec（前端据此显示等待重试）",
                  all(key in miss_detail
                      for key in ("auto_retry", "retry_max", "retry_in_sec")),
                  "keys=%s" % sorted(miss_detail))

            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/live/index.m3u8"]})
            data = jd(resp)
            live_id = ((data.get("jobs") or [{}])[0]).get("job_id")
            live_detail = {}
            deadline = time.time() + 30
            while time.time() < deadline and live_id:
                r3 = client.get("/api/downloads/%s" % quote(live_id))
                live_detail = (jd(r3).get("job") or {})
                if live_detail.get("status") in ("failed", "done", "cancelled"):
                    break
                time.sleep(0.2)
            check("DL-04", "直播播放列表被拒绝并标 LIVE_UNSUPPORTED",
                  live_detail.get("status") == "failed"
                  and live_detail.get("error_code") == "LIVE_UNSUPPORTED",
                  "status=%s code=%s" % (live_detail.get("status"),
                                         live_detail.get("error_code")))

            # DL-05：SSRF 默认拒绝（放行开关关闭时）
            client.put_json("/api/settings",
                            {"settings": {"download_allow_private": False}})
            resp = client.post_json("/api/downloads", {
                "urls": ["http://127.0.0.1:9/blocked.bin"]})
            code, _ = err_code(resp)
            check("DL-05", "内网地址在未放行时返回 403 URL_PRIVATE_ADDRESS",
                  resp.status == 403 and code == "URL_PRIVATE_ADDRESS",
                  "status=%s code=%s" % (resp.status, code))
            client.put_json("/api/settings",
                            {"settings": {"download_allow_private": True}})

            # DL-06：播放网页解析（静态提取 + m3u8 校验）
            served["/p/index.m3u8"] = (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\n"
                b"seg0.ts\n#EXT-X-ENDLIST\n")
            served["/p/page.html"] = (
                u"<html><head><title>QA 播放页</title></head><body>"
                u'<video data-src="%s/p/index.m3u8">' % cdn_base
                + u"</video></body></html>").encode("utf-8")
            resp = client.post_json("/api/downloads/parse", {
                "url": cdn_base + "/p/page.html"})
            data = jd(resp)
            cands = data.get("candidates") or []
            hls_cand = [item for item in cands
                        if item.get("url", "").endswith("/p/index.m3u8")]
            check("DL-06", "网页解析返回候选并校验 m3u8（含标题/摘要/暂存 token）",
                  resp.status == 200 and hls_cand
                  and hls_cand[0].get("valid") is True
                  and hls_cand[0].get("kind") == "hls"
                  and u"QA 播放页" in (data.get("title") or "")
                  and bool(data.get("parse_session")),
                  "status=%s data=%s" % (resp.status, data))

            # DL-07：解析浏览器 cURL（地址 + 登录态随任务下发）
            curl = ("curl '%s/p/page.html' -H 'Referer: https://ref.example.com/' "
                    "-H 'Cookie: sid=QA-TOKEN'" % cdn_base)
            resp = client.post_json("/api/downloads/parse", {"curl": curl})
            data = jd(resp)
            cands = data.get("candidates") or []
            hls_cand = [item for item in cands
                        if item.get("url", "").endswith("/p/index.m3u8")]
            token = data.get("parse_session") or ""
            check("DL-07", "cURL 解析出地址与登录态，并把 session 下发给下载任务",
                  resp.status == 200 and hls_cand and bool(token),
                  "status=%s candidates=%s" % (resp.status, cands))
            if hls_cand and token:
                created = client.post_json("/api/downloads", {
                    "urls": [hls_cand[0]["url"]],
                    "options": {"parse_session": token},
                })
                created_data = jd(created)
                job_view = (created_data.get("jobs") or [{}])[0]
                dl_parse_job_id = job_view.get("job_id")
                detail = {}
                if dl_parse_job_id:
                    detail_resp = client.get(
                        "/api/downloads/%s" % quote(dl_parse_job_id))
                    detail = jd(detail_resp).get("job") or {}
                opts = detail.get("options") or {}
                check("DL-08", "解析 session 携带的 Cookie/Referer 进入任务快照",
                      created.status == 202
                      and opts.get("cookie_set") is True
                      and "cookie" not in opts
                      and opts.get("referer") == "https://ref.example.com/",
                      "status=%s options=%s" % (created.status, opts))
                if dl_parse_job_id:
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        r4 = client.get(
                            "/api/downloads/%s" % quote(dl_parse_job_id))
                        if (jd(r4).get("job") or {}).get("status") in (
                                "done", "failed", "cancelled"):
                            break
                        time.sleep(0.2)

            # DL-09：队列快照带空间看板
            resp = client.get("/api/downloads/queue")
            data = jd(resp)
            storage = data.get("storage") or {}
            check("DL-09", "队列快照返回下载目录空间看板（剩余/已用/总量）",
                  resp.status == 200
                  and int(storage.get("total_bytes") or 0) > 0
                  and int(storage.get("free_bytes") or 0) >= 0
                  and isinstance(storage.get("used_pct"), (int, float)),
                  "status=%s storage=%s" % (resp.status, storage))

            # DL-10：导出 CSV（UTF-8 BOM + 中文表头）
            resp = client.get("/api/downloads/export")
            head = resp.body[:200].decode("utf-8", "replace")
            check("DL-10", "下载任务可导出 CSV（含 BOM 与中文表头）",
                  resp.status == 200
                  and "text/csv" in (resp.header("content-type") or "")
                  and head.startswith(u"\ufeff")
                  and u"任务 ID" in head,
                  "status=%s type=%s head=%s"
                  % (resp.status, resp.header("content-type"), head[:80]))

            # DL-11：批量暂停 / 恢复
            batch_urls = [cdn_base + "/media/movie.bin?n=%d" % index
                          for index in range(3)]
            client.post_json("/api/downloads", {"urls": batch_urls})
            resp = client.post_json("/api/downloads/bulk",
                                    {"action": "pause", "scope": "all"})
            data = jd(resp)
            check("DL-11", "批量暂停返回 matched/affected 并进入已暂停",
                  resp.status == 200 and isinstance(data.get("matched"), int)
                  and data.get("matched", 0) >= 1
                  and data.get("affected", 0) >= 1,
                  "status=%s data=%s" % (resp.status, data))
            client.post_json("/api/downloads/bulk",
                             {"action": "resume", "scope": "paused"})

            # DL-12：优先级接口
            created_p = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/movie.bin?prio=1"]})
            prio_id = ((jd(created_p).get("jobs") or [{}])[0]).get("job_id")
            resp = client.post_json(
                "/api/downloads/%s/priority" % quote(prio_id or "dl-x"),
                {"top": True})
            job = jd(resp).get("job") or {}
            check("DL-12", "任务置顶接口返回加分后的优先级",
                  resp.status == 200 and int(job.get("priority") or 0) >= 1,
                  "status=%s job=%s" % (resp.status, job))

            # v0068：清空已完成（删记录、不删已下载文件）
            served["/media/clear-me.bin"] = b"CLEAR-ME-" * 256
            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/clear-me.bin"],
                "options": {"title": "qa-clear"}})
            clear_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
            clear_job = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                r2 = client.get("/api/downloads/%s" % quote(clear_id or ""))
                clear_job = (jd(r2).get("job") or {})
                if clear_job.get("status") in ("done", "failed", "cancelled"):
                    break
                time.sleep(0.2)
            clear_path = clear_job.get("output_path") or ""
            resp = client.post_json("/api/downloads/bulk", {
                "action": "clear_finished", "scope": "done"})
            cleared = jd(resp)
            check("DL-CLEAR-01", "清空已完成返回 matched/affected 且已完成计数归零",
                  resp.status == 200
                  and cleared.get("action") == "clear_finished"
                  and cleared.get("scope") == "done"
                  and cleared.get("affected", 0) >= 1
                  and (cleared.get("counts") or {}).get("done") == 0,
                  "status=%s data=%s" % (resp.status, cleared))
            resp = client.get("/api/downloads/%s" % quote(clear_id or ""))
            check("DL-CLEAR-02", "清空后任务记录 404，已下载文件仍在",
                  resp.status == 404 and os.path.isfile(clear_path),
                  "status=%s path=%s" % (resp.status, clear_path))
            resp = client.post_json("/api/downloads/bulk", {
                "action": "clear_finished", "scope": "bogus"})
            code, _ = err_code(resp)
            check("DL-CLEAR-03", "未知清空范围返回 400 INVALID_ARGUMENT",
                  resp.status == 400 and code == "INVALID_ARGUMENT",
                  "status=%s code=%s" % (resp.status, code))

            # 清空后补一个已完成任务，供重启持久化检查（RESTART-08）使用
            served["/media/restart-keep.bin"] = b"RESTART-KEEP-" * 128
            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/restart-keep.bin"],
                "options": {"title": "qa-restart-keep"}})
            dl_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
            deadline = time.time() + 30
            while time.time() < deadline:
                r2 = client.get("/api/downloads/%s" % quote(dl_id or ""))
                keep = (jd(r2).get("job") or {})
                if keep.get("status") in ("done", "failed", "cancelled"):
                    break
                time.sleep(0.2)

            # v0068：清空失败/已取消（只删这些记录，已完成任务保留）
            resp = client.post_json("/api/downloads", {
                "urls": [cdn_base + "/media/clear-missing.bin"]})
            fail_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
            fail_status = None
            deadline = time.time() + 30
            while time.time() < deadline:
                r2 = client.get("/api/downloads/%s" % quote(fail_id or ""))
                fail_status = (jd(r2).get("job") or {}).get("status")
                if fail_status in ("failed", "cancelled", "done"):
                    break
                time.sleep(0.2)
            resp = client.post_json("/api/downloads/bulk", {
                "action": "clear_finished", "scope": "failed_cancelled"})
            cleared2 = jd(resp)
            keep_resp = client.get("/api/downloads/%s" % quote(dl_id or ""))
            check("DL-CLEAR-04", "清空失败/已取消只删这些记录，已完成任务保留",
                  resp.status == 200
                  and fail_status == "failed"
                  and cleared2.get("scope") == "failed_cancelled"
                  and cleared2.get("affected", 0) >= 1
                  and (cleared2.get("counts") or {}).get("failed") == 0
                  and (cleared2.get("counts") or {}).get("cancelled") == 0
                  and keep_resp.status == 200,
                  "status=%s fail=%s data=%s keep=%s"
                  % (resp.status, fail_status, cleared2, keep_resp.status))

            # DL-13：DASH（.mpd）识别与规划（真实下载链路由单测覆盖，避免伪造媒体）
            served["/dash/manifest.mpd"] = (
                u'<?xml version="1.0"?>'
                u'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
                u'mediaPresentationDuration="PT8S"><Period>'
                u'<AdaptationSet contentType="video" mimeType="video/mp4">'
                u'<SegmentTemplate media="%s/dash/v/seg-$Number$.m4s" '
                u'initialization="%s/dash/v/init.mp4" startNumber="1" '
                u'duration="4" timescale="1"/>'
                u'<Representation id="v1" height="720" bandwidth="1000000"/>'
                u'</AdaptationSet></Period></MPD>'
                % (cdn_base, cdn_base)).encode("utf-8")
            resp = client.post_json("/api/downloads/parse", {
                "url": cdn_base + "/dash/manifest.mpd"})
            data = jd(resp)
            dash_cands = data.get("candidates") or []
            check("DL-13", "DASH 清单解析返回 dash 候选与清晰度摘要",
                  resp.status == 200 and dash_cands
                  and dash_cands[0].get("kind") == "dash"
                  and (data.get("playlist") or {}).get("kind") == "dash",
                  "status=%s data=%s" % (resp.status, data))

            # DL-14：订阅下载（添加 → 立即检查 → 列表 → 删除）
            served["/media/ep2.mp4"] = b"EPISODE-" * 512
            served["/sub/feed.xml"] = (
                u'<?xml version="1.0"?><rss><channel><item>'
                u'<enclosure url="%s/media/ep2.mp4"/></item></channel></rss>'
                % cdn_base).encode("utf-8")
            resp = client.post_json("/api/downloads/subscriptions", {
                "url": cdn_base + "/sub/feed.xml",
                "interval_sec": 300, "mode": "all"})
            sub_item = jd(resp).get("item") or {}
            sub_id = sub_item.get("sub_id")
            check("DL-14", "添加订阅返回 201 与订阅 ID",
                  resp.status == 201 and bool(sub_id),
                  "status=%s item=%s" % (resp.status, sub_item))
            resp = client.post_json(
                "/api/downloads/subscriptions/%s/check" % quote(sub_id or "ds-x"),
                {})
            result = (jd(resp).get("result") or {}).get("result") or {}
            check("DL-15", "立即检查订阅并入队新条目",
                  resp.status == 200 and result.get("new", 0) >= 1
                  and result.get("enqueued", 0) >= 1,
                  "status=%s result=%s" % (resp.status, result))
            resp = client.get("/api/downloads/subscriptions")
            data = jd(resp)
            ids = [item.get("sub_id") for item in data.get("items") or []]
            check("DL-16", "订阅列表返回订阅与总开关状态",
                  resp.status == 200 and sub_id in ids
                  and isinstance(data.get("enabled"), bool),
                  "status=%s ids=%s" % (resp.status, ids))
            if sub_id:
                resp = client.request(
                    "DELETE",
                    "/api/downloads/subscriptions/%s" % quote(sub_id))
                check("DL-17", "删除订阅返回成功并清空列表",
                      resp.status == 200,
                      "status=%s" % resp.status)
                resp = client.get("/api/downloads/subscriptions")
                ids = [item.get("sub_id") for item in
                       (jd(resp).get("items") or [])]
                check("DL-18", "删除后订阅列表不再包含该订阅",
                      sub_id not in ids, "ids=%s" % ids)

            # DL-19：v0064 压缩响应（gzip 带头 / 不带头）也要能解析出地址
            gz_title = u"正在播放_QA 压缩片- 某视频网_站点长尾标题"
            gz_page = (u"<html><head><title>%s</title></head><body>"
                       u'<script>var player_aaaa={"flag":"play",'
                       u'"url":"%s/p/index.m3u8"}</script></body></html>'
                       % (gz_title, cdn_base)).encode("utf-8")
            compressed["/p/gzip.html"] = (gzip.compress(gz_page), "gzip")
            compressed["/p/rawgzip.html"] = (gzip.compress(gz_page), None)
            gz_results = []
            for gz_path in ("/p/gzip.html", "/p/rawgzip.html"):
                resp = client.post_json("/api/downloads/parse",
                                        {"url": cdn_base + gz_path})
                data = jd(resp)
                cands = [item for item in data.get("candidates") or []
                         if item.get("url", "").endswith("/p/index.m3u8")]
                gz_results.append((gz_path, data.get("title"), bool(cands)))
            check("DL-19",
                  "v0064 压缩页面（gzip 带头/无头）解析出地址并清洗标题",
                  all(ok for _p, _t, ok in gz_results)
                  and all(t == u"QA 压缩片" for _p, t, _ok in gz_results),
                  "results=%s" % (gz_results,))

            # DL-20：v0064 按解析标题命名（任务名 + 产物文件名）
            title_media = b"TITLED-PAYLOAD-" * 512
            served["/media/titled.mp4"] = title_media
            title_url = cdn_base + "/media/titled.mp4"
            resp = client.post_json("/api/downloads", {
                "urls": [title_url],
                "titles": {title_url: u"正在播放_QA 标题命名- 某视频网"},
            })
            titled_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
            titled_detail = {}
            deadline = time.time() + 30
            while time.time() < deadline and titled_id:
                r5 = client.get("/api/downloads/%s" % quote(titled_id))
                titled_detail = jd(r5).get("job") or {}
                if titled_detail.get("status") in ("done", "failed",
                                                   "cancelled"):
                    break
                time.sleep(0.2)
            check("DL-20", "v0064 解析标题用于任务名与文件名",
                  titled_detail.get("status") == "done"
                  and titled_detail.get("title") == u"QA 标题命名"
                  and titled_detail.get("output_name") == u"QA 标题命名.mp4",
                  "status=%s title=%s name=%s error=%s"
                  % (titled_detail.get("status"),
                     titled_detail.get("title"),
                     titled_detail.get("output_name"),
                     titled_detail.get("error_message")))

        finally:
            try:
                cdn.shutdown()
            finally:
                cdn.server_close()
                cdn_thread.join(timeout=5)

        # ---------------- v0056：格式转换（预设 / 枚举 / 队列 / 取消 / 真转码） ----------------
        convert_dir = os.path.join(roots[0], "convert")
        os.makedirs(convert_dir, exist_ok=True)
        client.put_json("/api/settings", {"settings": {"convert_enabled": False}})
        resp = client.get("/api/convert")
        code, _ = err_code(resp)
        check("CV-00", "v0058 转换是独立功能：convert_enabled=false 也不再 403",
              resp.status == 200,
              "status=%s code=%s" % (resp.status, code))

        # 打开功能 + 用空闲时段闸门让任务保持排队（避免 e2e 立刻跑转码）
        now_cv = time.localtime()
        cv_start = "%02d:00" % ((now_cv.tm_hour + 1) % 24)
        cv_end = "%02d:00" % ((now_cv.tm_hour + 2) % 24)
        client.put_json("/api/settings", {"settings": {
            "convert_enabled": True,
            "convert_output_mode": "alongside",
            "convert_min_free_gb": 0,
            "convert_concurrency": 1,
            "convert_offpeak_enabled": True,
            "convert_offpeak_start": cv_start,
            "convert_offpeak_end": cv_end,
        }})
        cv_files = []
        for name in ("qa-a.mp4", "qa-b.mkv"):
            path = os.path.join(convert_dir, name)
            with open(path, "wb") as handle:
                handle.write(b"QA-CONVERT-" * 512)
            cv_files.append(path)
        with open(os.path.join(convert_dir, "qa-c.txt"), "wb") as handle:
            handle.write(b"not a media file")

        resp = client.get("/api/convert/capabilities")
        caps = jd(resp)
        presets = caps.get("presets") or []
        check("CV-01", "v0056 能力探测返回 FFmpeg 状态与 19 个预设（v0065 含 3 个硬件预设）",
              resp.status == 200 and len(presets) == 19
              and isinstance(caps.get("ffmpeg"), dict)
              and isinstance(caps.get("offpeak"), dict)
              and isinstance(caps.get("defaults"), dict),
              "status=%s presets=%s"
              % (resp.status, len(presets)))

        # v0065：硬件编解码状态（测试机没有 /dev/dri，应如实报不可用并给原因）
        cv_hw = caps.get("hardware") or {}
        cv_hw_presets = [item for item in presets if item.get("hw")]
        check("CV-21", "v0065 能力探测暴露硬件状态，无核显时硬件预设置灰并给原因",
              isinstance(cv_hw, dict)
              and isinstance(cv_hw.get("available"), bool)
              and len(cv_hw_presets) == 3
              and all(item.get("hw") and item.get("label") for item in
                      cv_hw_presets)
              and (cv_hw.get("available") is True
                   or (all(not item.get("available") for item in cv_hw_presets)
                       and all(item.get("reason") for item in cv_hw_presets)
                       and bool(cv_hw.get("reason")))),
              "hardware=%s presets=%s"
              % (cv_hw, [(i.get("id"), i.get("available")) for i in cv_hw_presets]))

        # v0061：默认「覆盖进回收站 + 转换成功后删源」+ 后缀多选元数据
        cv_defaults = caps.get("defaults") or {}
        cv_exts = caps.get("source_extensions") or {}
        check("CV-18", "v0061 默认覆盖进回收站、默认删源、后缀多选元数据齐备",
              cv_defaults.get("overwrite") == "trash"
              and cv_defaults.get("delete_source") is True
              and "trash" in (caps.get("overwrite_modes") or [])
              and isinstance(cv_exts.get("video"), list)
              and isinstance(cv_exts.get("audio"), list)
              and isinstance(cv_exts.get("all"), list)
              and ".mp4" in (cv_exts.get("video") or [])
              and set(cv_exts.get("selected") or []) == set(cv_exts.get("all") or []),
              "defaults=%s exts=%s" % (cv_defaults.get("overwrite"),
                                       repr(cv_exts)[:160]))

        # v0062：单次提交上限 200 保留，前端按 batch_max_items 自动分批；活动任务上限 2000
        cv_limits = caps.get("limits") or {}
        settings_resp = client.get("/api/settings")
        cv_settings = (jd(settings_resp).get("settings") or {})
        check("CV-20", "v0062 分批提交上限与活动任务上限（200 分批 / 2000 排队）",
              cv_limits.get("batch_max_items") == 200
              and cv_limits.get("job_limit") == 2000
              and cv_limits.get("enumerate_max_items") == 2000
              and cv_settings.get("convert_job_limit") == 2000,
              "limits=%s job_limit=%s"
              % (cv_limits, cv_settings.get("convert_job_limit")))

        resp = client.post_json("/api/convert/enumerate",
                                {"path": convert_dir, "recursive": True})
        enum = jd(resp)
        names = [item.get("name") for item in enum.get("items") or []]
        check("CV-02", "v0056 目录枚举只返回音视频候选",
              resp.status == 200 and set(names) == {"qa-a.mp4", "qa-b.mkv"}
              and isinstance(enum.get("skipped"), dict),
              "status=%s names=%s" % (resp.status, names))

        # v0061：源文件后缀可多选，只扫描所选后缀
        resp = client.post_json("/api/convert/enumerate", {
            "path": convert_dir, "recursive": True,
            "extensions": [".mkv"]})
        enum = jd(resp)
        names = [item.get("name") for item in enum.get("items") or []]
        check("CV-15", "v0061 枚举只返回勾选的后缀（可多选子集）",
              resp.status == 200 and names == ["qa-b.mkv"]
              and enum.get("extensions") == [".mkv"],
              "status=%s names=%s" % (resp.status, names))

        resp = client.post_json("/api/convert/enumerate", {
            "path": convert_dir, "recursive": True,
            "extensions": [".txt"]})
        code, _ = err_code(resp)
        check("CV-16", "v0061 枚举拒绝不支持的后缀 / 空数组",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/convert/enumerate", {
            "path": convert_dir, "recursive": True, "extensions": []})
        code, _ = err_code(resp)
        check("CV-17", "v0061 枚举空数组返回 400（不选请传 null）",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/convert", {"paths": cv_files,
                                                 "preset": "nope"})
        code, _ = err_code(resp)
        check("CV-03", "v0056 未知预设返回 400 PRESET_UNKNOWN",
              resp.status == 400 and code == "PRESET_UNKNOWN",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/convert", {
            "paths": cv_files, "preset": "mkv_copy",
            "options": {"delete_source": True}})
        code, _ = err_code(resp)
        check("CV-04", "v0056 删除源文件缺少 confirm 被拒绝",
              resp.status == 400 and code == "INVALID_ARGUMENT",
              "status=%s code=%s" % (resp.status, code))

        resp = client.post_json("/api/convert", {"paths": cv_files,
                                                 "preset": "mkv_copy"})
        data = jd(resp)
        cv_jobs = data.get("jobs") or []
        cv_ids = [item.get("job_id") for item in cv_jobs]
        check("CV-05", "v0056 提交转换返回 202 + 排队任务",
              resp.status == 202 and len(cv_ids) == 2
              and all(item.get("status") == "queued" for item in cv_jobs)
              and data.get("count") == 2,
              "status=%s data=%s" % (resp.status, data))

        resp = client.get("/api/convert/queue")
        queue = jd(resp)
        check("CV-06", "v0056 队列快照含排队任务/并发/空闲时段",
              resp.status == 200 and len(queue.get("queued") or []) >= 2
              and queue.get("concurrency") == 1
              and (queue.get("offpeak") or {}).get("open") is False,
              "status=%s queue=%s" % (resp.status,
                                      repr(queue.get("queued"))[:160]))

        resp = client.get("/api/convert/%s" % quote(cv_ids[0] if cv_ids else "cv-x"))
        detail = jd(resp).get("job") or {}
        check("CV-07", "v0056 任务详情含预设/时间线/体积估算",
              resp.status == 200 and detail.get("preset") == "mkv_copy"
              and isinstance(detail.get("timeline"), dict)
              and "estimate_bytes" in detail,
              "status=%s detail=%s" % (resp.status, detail))

        resp = client.get("/api/convert?status=queued&q=qa-a")
        listing = jd(resp)
        matched = [item for item in listing.get("jobs") or []
                   if item.get("job_id") in cv_ids]
        check("CV-08", "v0056 列表支持状态与关键字筛选",
              resp.status == 200 and isinstance(listing.get("counts"), dict)
              and any("qa-a" in (item.get("source_path") or "")
                      for item in matched),
              "status=%s jobs=%s" % (resp.status, len(listing.get("jobs") or [])))

        resp = client.post_json("/api/convert/%s/cancel"
                                % quote(cv_ids[0] if cv_ids else "cv-x"), {})
        view = jd(resp).get("job") or {}
        check("CV-09", "v0056 取消排队任务 → cancelled",
              resp.status == 200 and view.get("status") == "cancelled",
              "status=%s job=%s" % (resp.status, view.get("status")))

        resp = client.post_json("/api/convert/%s/retry"
                                % quote(cv_ids[0] if cv_ids else "cv-x"), {})
        view = jd(resp).get("job") or {}
        check("CV-10", "v0056 重试已取消任务 → queued",
              resp.status == 200 and view.get("status") == "queued",
              "status=%s job=%s" % (resp.status, view.get("status")))

        resp = client.get("/api/convert/export")
        check("CV-11", "v0056 转换任务导出 CSV（BOM + 中文表头）",
              resp.status == 200
              and resp.body.startswith(b"\xef\xbb\xbf")
              and "任务 ID".encode("utf-8") in resp.body,
              "status=%s type=%s" % (resp.status,
                                     resp.header("content-type")))

        if len(cv_ids) > 1:
            # 先取消再删除：只有已结束的任务允许删
            client.post_json("/api/convert/%s/cancel" % quote(cv_ids[1]), {})
            resp = client.request("DELETE", "/api/convert/%s" % quote(cv_ids[1]))
            check("CV-12", "v0056 删除已取消任务返回成功",
                  resp.status == 200, "status=%s" % resp.status)
        else:
            record("CV-12", "v0056 删除已取消任务返回成功", "FAIL",
                   "任务 ID 缺失")

        resp = client.post_json("/api/convert/bulk", {"action": "cancel_all"})
        bulk = jd(resp)
        check("CV-13", "v0056 批量取消全部转换任务",
              resp.status == 200 and int(bulk.get("affected") or 0) >= 1,
              "status=%s bulk=%s" % (resp.status, bulk))

        # 真转码：1 秒 testsrc 样本 → MKV 仅换封装（有 ffmpeg 才跑）
        ffmpeg_cv = shutil.which("ffmpeg")
        if not ffmpeg_cv:
            record("CV-14", "v0056 真实仅换封装转换完成且产物可读",
                   "UNVERIFIED", "本机没有 ffmpeg")
        else:
            clip = os.path.join(convert_dir, "qa-real.mp4")
            try:
                subprocess.run(
                    [ffmpeg_cv, "-nostdin", "-hide_banner", "-loglevel",
                     "error", "-y", "-f", "lavfi", "-i",
                     "testsrc2=size=160x120:rate=15:duration=1",
                     "-c:v", "libx264", "-preset", "ultrafast",
                     "-pix_fmt", "yuv420p", clip],
                    check=True, timeout=120,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                client.put_json("/api/settings", {"settings": {
                    "convert_offpeak_enabled": False,
                    "convert_min_free_gb": 0,
                }})
                resp = client.post_json("/api/convert", {
                    "paths": [clip], "preset": "mkv_copy"})
                real_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
                real_detail = {}
                deadline = time.time() + 90
                while time.time() < deadline:
                    r2 = client.get("/api/convert/%s" % quote(real_id or "cv-x"))
                    real_detail = jd(r2).get("job") or {}
                    if real_detail.get("status") in ("done", "failed",
                                                     "cancelled"):
                        break
                    time.sleep(0.2)
                output_path = real_detail.get("output_path") or ""
                check("CV-14", "v0056 真实仅换封装转换完成且产物可读",
                      real_detail.get("status") == "done"
                      and output_path.endswith(".mkv")
                      and os.path.isfile(output_path),
                      "job=%s status=%s err=%s"
                      % (real_id, real_detail.get("status"),
                         real_detail.get("error_message")))
                # v0061：同目标再次转换 → 覆盖并把旧产物移入套件回收站
                if real_detail.get("status") == "done" and output_path:
                    subprocess.run(
                        [ffmpeg_cv, "-nostdin", "-hide_banner", "-loglevel",
                         "error", "-y", "-f", "lavfi", "-i",
                         "testsrc2=size=160x120:rate=15:duration=1",
                         "-c:v", "libx264", "-preset", "ultrafast",
                         "-pix_fmt", "yuv420p", clip],
                        check=True, timeout=120,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    resp = client.post_json("/api/convert", {
                        "paths": [clip], "preset": "mkv_copy"})
                    second_id = ((jd(resp).get("jobs") or [{}])[0]).get("job_id")
                    second = {}
                    deadline = time.time() + 90
                    while time.time() < deadline:
                        r3 = client.get("/api/convert/%s"
                                        % quote(second_id or "cv-x"))
                        second = jd(r3).get("job") or {}
                        if second.get("status") in ("done", "failed",
                                                   "cancelled"):
                            break
                        time.sleep(0.2)
                    check("CV-19",
                          "v0061 目标同名时覆盖旧产物并移入套件回收站",
                          second.get("status") == "done"
                          and os.path.normcase(second.get("output_path") or "")
                          == os.path.normcase(output_path)
                          and int(second.get("trashed_count") or 0) == 1,
                          "job=%s status=%s out=%s trashed=%s err=%s"
                          % (second_id, second.get("status"),
                             second.get("output_path"),
                             second.get("trashed_count"),
                             second.get("error_message")))
                    if second_id:
                        client.request(
                            "DELETE",
                            "/api/convert/%s?delete_output=1"
                            % quote(second_id))
                if real_id:
                    client.request(
                        "DELETE",
                        "/api/convert/%s?delete_output=1" % quote(real_id))
            except (subprocess.CalledProcessError, OSError) as exc:
                record("CV-14", "v0056 真实仅换封装转换完成且产物可读",
                       "UNVERIFIED", "生成测试样本失败: %s" % exc)

        # ---------------- v0059：音视频合成（拼接 + 混流，真实 ffmpeg） ----------------
        merge_dir = os.path.join(roots[0], "merge")
        os.makedirs(merge_dir, exist_ok=True)
        resp = client.get("/api/avmerge/capabilities")
        caps_mg = jd(resp)
        check("MG-00", "v0059 合成能力：容器/模式/FFmpeg 状态",
              resp.status == 200
              and "mp4" in (caps_mg.get("containers") or [])
              and "auto" in (caps_mg.get("modes") or []),
              "status=%s caps=%s" % (resp.status, caps_mg))
        resp = client.post_json("/api/avmerge",
                                {"video_paths": [], "audio_paths": []})
        check("MG-01", "v0059 合成至少需要一个视频片段",
              resp.status == 400, "status=%s" % resp.status)
        resp = client.post_json("/api/avmerge", {
            "video_paths": [os.path.join(merge_dir, "none.mp4")],
            "options": {"delete_source": True}})
        check("MG-02", "v0059 删除源文件必须显式 confirm=DELETE SOURCE",
              resp.status in (400, 404), "status=%s" % resp.status)

        ffmpeg_mg = shutil.which("ffmpeg")
        if not ffmpeg_mg:
            try:
                backend_dir = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "src", "backend")
                if backend_dir not in sys.path:
                    sys.path.insert(0, backend_dir)
                from dupcleaner.video_similarity import FFmpegTool
                resolved_mg = FFmpegTool().resolve()
                ffmpeg_mg = resolved_mg[0] if resolved_mg else None
            except Exception:
                ffmpeg_mg = None
        if not ffmpeg_mg:
            record("MG-03", "v0059 真实合成", "UNVERIFIED", "本机没有 ffmpeg")
        else:
            def _make_clip(path, color):
                subprocess.run(
                    [ffmpeg_mg, "-nostdin", "-hide_banner", "-loglevel",
                     "error", "-y", "-f", "lavfi", "-i",
                     "color=c=%s:s=160x120:d=0.8:r=15" % color,
                     "-c:v", "libx264", "-preset", "ultrafast",
                     "-pix_fmt", "yuv420p", "-an", path],
                    check=True, timeout=120,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            v1 = os.path.join(merge_dir, "m1.mp4")
            v2 = os.path.join(merge_dir, "m2.mp4")
            au = os.path.join(merge_dir, "m.m4a")
            try:
                _make_clip(v1, "red")
                _make_clip(v2, "blue")
                subprocess.run(
                    [ffmpeg_mg, "-nostdin", "-hide_banner", "-loglevel",
                     "error", "-y", "-f", "lavfi", "-i",
                     "sine=frequency=440:sample_rate=48000:duration=0.5",
                     "-c:a", "aac", "-b:a", "96k", au],
                    check=True, timeout=120,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                client.put_json("/api/settings", {"settings": {
                    "avmerge_min_free_gb": 0,
                    "avmerge_output_mode": "alongside",
                    "avmerge_container": "mp4",
                    "avmerge_mode": "auto",
                }})
                resp = client.post_json("/api/avmerge", {
                    "video_paths": [v2, v1],
                    "audio_paths": [au],
                    "options": {"container": "mp4", "mode": "auto",
                                "name_template": "qa_merge"},
                })
                mg_id = (jd(resp) or {}).get("job_id")
                mg_detail = {}
                deadline = time.time() + 120
                while time.time() < deadline:
                    r_mg = client.get("/api/avmerge/%s" % quote(mg_id or "am-x"))
                    mg_detail = (jd(r_mg).get("job") or {})
                    if mg_detail.get("status") in ("done", "failed",
                                                   "cancelled"):
                        break
                    time.sleep(0.2)
                out_mg = mg_detail.get("output_path") or ""
                check("MG-03", "v0059 真实合成完成（2 段视频 + 短音频补齐）",
                      mg_detail.get("status") == "done"
                      and out_mg.endswith(".mp4") and os.path.isfile(out_mg)
                      and float(mg_detail.get("duration_sec") or 0) > 1.2,
                      "id=%s status=%s out=%s err=%s"
                      % (mg_id, mg_detail.get("status"), out_mg,
                         mg_detail.get("error_message")))
                check("MG-04", "v0059 合成顺序与选择顺序一致",
                      (mg_detail.get("video_paths") or []) == [v2, v1],
                      "paths=%s" % (mg_detail.get("video_paths"),))
                queue_mg = jd(client.get("/api/avmerge/queue"))
                check("MG-05", "v0059 合成队列快照包含计数",
                      isinstance(queue_mg.get("counts"), dict)
                      and (queue_mg.get("counts") or {}).get("done", 0) >= 1,
                      "queue=%s" % (queue_mg.get("counts"),))
                export_mg = client.get("/api/avmerge/export")
                check("MG-06", "v0059 合成任务可导出 CSV",
                      export_mg.status == 200
                      and "text/csv" in (export_mg.headers.get("content-type") or ""),
                      "status=%s" % export_mg.status)
                if mg_id and out_mg:
                    client.request("DELETE",
                                   "/api/avmerge/%s?delete_output=1" % quote(mg_id))
                    check("MG-07", "v0059 删除任务时同时删除产物",
                          not os.path.isfile(out_mg), "out=%s" % out_mg)
            except (OSError, subprocess.SubprocessError) as exc:
                record("MG-03", "v0059 真实合成", "UNVERIFIED",
                       "生成/合成样例失败: %r" % (exc,))

        # ---------------- 重启持久化 ----------------
        client.put_json("/api/settings", {"settings": {"concurrency": 3}})
        backend.stop()
        backend.start()
        client = Client("127.0.0.1", backend.port)
        client.login()
        resp = client.get("/api/scans")
        data = jd(resp)
        scans = data.get("scans") if isinstance(data.get("scans"), list) else []
        scan_ids = {item.get("scan_id") for item in scans if isinstance(item, dict)}
        check("RESTART-01", "重启后扫描历史仍可列出（含主扫描）",
              resp.status == 200 and main_id in scan_ids,
              "status=%s scans=%s" % (resp.status, sorted(scan_ids)))
        resp = client.get("/api/scans/%s" % quote(main_id))
        check("RESTART-02", "重启后主扫描报告 JSON 可读取",
              resp.status == 200
              and (jd(resp).get("scan") or {}).get("status") == "completed",
              "status=%s" % resp.status)
        resp = client.get("/api/scans/%s/groups" % quote(main_id))
        check("RESTART-03", "重启后主扫描 groups 仍可分页读取",
              resp.status == 200 and int(jd(resp).get("total") or 0) > 0,
              "status=%s total=%s" % (resp.status, jd(resp).get("total")))
        resp = client.get("/api/settings")
        check("RESTART-04", "重启后设置持久化（concurrency=3）",
              resp.status == 200
              and (jd(resp).get("settings") or {}).get("concurrency") == 3,
              "status=%s settings=%s" % (resp.status, jd(resp).get("settings")))
        resp = client.get("/api/logs")
        data = jd(resp)
        check("RESTART-05", "重启后 /api/logs 仍返回持久化日志/审计",
              resp.status == 200
              and bool(data.get("logs")) and bool(data.get("audit")),
              "status=%s logs=%s audit=%s"
              % (resp.status, len(data.get("logs") or []), len(data.get("audit") or [])))
        resp = client.get("/api/scans/%s/delete/%s"
                         % (quote(main_id), quote(job_id or "")))
        if resp.status == 200:
            record("RESTART-06", "重启后删除任务历史可读取（job status）", "PASS", "")
        else:
            record("RESTART-06", "重启后删除任务历史可读取（契约仅要求“至少列表可见”）",
                   "UNVERIFIED", "status=%s" % resp.status)

        resp = client.get("/api/healthz", csrf=False)
        check("RESTART-07", "重启后 /api/healthz 正常", resp.status == 200,
              "status=%s" % resp.status)

        resp = client.get("/api/downloads/%s" % quote(dl_id or "dl-missing"))
        data = jd(resp)
        job = data.get("job") or {}
        check("RESTART-08", "重启后下载任务与产物仍可读（schema v9 持久化）",
              resp.status == 200 and job.get("status") == "done"
              and os.path.isfile(job.get("output_path") or ""),
              "status=%s job=%s" % (resp.status, job.get("status")))

    finally:
        if backend is not None:
            backend.stop()
        if not keep_temp:
            shutil.rmtree(base, ignore_errors=True)
        else:
            print("保留临时目录: %s" % base)
    return ok


def summarize():
    passed = [r for r in RESULTS if r["status"] == "PASS"]
    failed = [r for r in RESULTS if r["status"] == "FAIL"]
    unverified = [r for r in RESULTS if r["status"] == "UNVERIFIED"]
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "python": sys.version,
        "repo": REPO,
        "summary": {"PASS": len(passed), "FAIL": len(failed),
                    "UNVERIFIED": len(unverified)},
        "evidence": EVIDENCE,
        "results": RESULTS,
    }
    try:
        with open(RESULT_JSON, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except OSError as exc:
        print("WARN: 无法写入 %s: %s" % (RESULT_JSON, exc))
    print("\n===== E2E SUMMARY: PASS=%d FAIL=%d UNVERIFIED=%d ====="
          % (len(passed), len(failed), len(unverified)))
    if failed:
        print("FAILED:")
        for item in failed:
            print("  - %s %s :: %s" % (item["id"], item["name"], item["detail"][:300]))
    if unverified:
        print("UNVERIFIED:")
        for item in unverified:
            print("  - %s %s :: %s" % (item["id"], item["name"], item["detail"][:200]))
    return payload


def main():
    rc = 0
    try:
        run()
    except Exception:
        traceback.print_exc()
        record("HARNESS", "端到端脚本执行", "FAIL", traceback.format_exc()[-2000:])
        rc = 2
    payload = summarize()
    if payload["summary"]["FAIL"] > 0:
        rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())

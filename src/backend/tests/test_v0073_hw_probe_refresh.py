# -*- coding: utf-8 -*-
"""v0073：VAAPI 硬件探测支持强制重新探测（?refresh=1）。

背景：`hwaccel.detect()` 与 `FFmpegTool.probe_vaapi()` 的结果在进程生命周期里
只算一次（**失败结果也算**），`hwaccel.reset_cache()` 此前只有测试代码调用。
用户补了 libva 库 / 改了 `/dev/dri` 权限 / 换了驱动之后，不重启套件就永远看
不到变化。v0073 给 `ConvertService.capabilities()` 加了 `refresh` 参数，路由
`GET /api/convert/capabilities?refresh=1` 透传下去。

全部离线：不碰真设备、不起真 FFmpeg、不联网。
"""

from __future__ import absolute_import

import json
import os
import shutil
import tempfile
import unittest
import urllib.parse

from tests.test_v0056_convert import _FakeShares, _FakeTool

from dupcleaner import convert, hwaccel, settings as settings_module
from dupcleaner.errors import ApiError, auth_required
from dupcleaner.httpapi import Api, Request
from dupcleaner.store import Store
from dupcleaner.video_similarity import FFmpegTool

DEVICE = "/dev/dri/renderD128"
# `hardware` 块的前端契约：v0073 一个字段都不增不减。
HARDWARE_KEYS = frozenset([
    "available", "device", "driver", "drivers_path", "libs_path",
    "reason", "mode", "encoders", "codecs",
])


def _hw_info(available=True, driver="iHD", reason=u""):
    """一份形状合法的 hwaccel.detect() 结果。"""
    if not available:
        return {"available": False, "device": DEVICE, "driver": "",
                "drivers_path": "", "libs_path": "",
                "reason": reason or u"未找到 VAAPI 驱动"}
    return {"available": True, "device": DEVICE, "driver": driver,
            "drivers_path": "/x/dri", "libs_path": "/x", "reason": u""}


class _RecordingFFmpeg(FFmpegTool):
    """真 FFmpegTool + 记录型 `_run`：数清「最小 init_hw_device 跑了几次」。"""

    def __init__(self, ok=True, message=b"vaapi init failed"):
        FFmpegTool.__init__(self, cmd=["ffmpeg"])
        self.ok = ok
        self.message = message
        self.runs = []

    def _run(self, args, timeout, stop_check=None, env_extra=None):
        self.runs.append(list(args))
        if self.ok:
            return 0, b"", b""
        return 1, b"", self.message

    @property
    def hw_runs(self):
        return [item for item in self.runs if "-init_hw_device" in item]


class _CountingTool(_FakeTool):
    """假 FFmpegTool：probe_vaapi 自带缓存（与真实现同构），并统计真实探测次数。"""

    def __init__(self):
        _FakeTool.__init__(self)
        self.encoders = lambda: ["libx264", "libx265", "aac",
                                 "h264_vaapi", "hevc_vaapi"]
        self.probe_runs = 0
        self.reset_calls = 0
        self._cache = None

    def probe_vaapi(self, device=None, env_extra=None):
        if self._cache is not None:
            return dict(self._cache)
        self.probe_runs += 1
        self._cache = {"ok": True, "message": u"VAAPI 可用（iHD）"}
        return dict(self._cache)

    def reset_vaapi_probe(self):
        self.reset_calls += 1
        self._cache = None


class _AdminSession(object):
    user = "admin"
    is_admin = True
    csrf_token = "csrf-admin"
    session_id = "admin-session"


class _ViewerSession(object):
    user = "viewer"
    is_admin = False
    csrf_token = "csrf-viewer"
    session_id = "viewer-session"


class _RuntimeConfig(object):
    dev_mode = True


class _FakeAuth(object):
    """只实现 httpapi 分发用到的两个方法。"""

    def __init__(self, session):
        self._session = session

    def require(self, session_id):
        if self._session is None:
            raise auth_required()
        return self._session

    def verify_csrf(self, session, token):
        return True


class _FakeConvertService(object):
    def __init__(self):
        self.calls = []

    def capabilities(self, refresh=False):
        self.calls.append(bool(refresh))
        return {"ok": True, "hardware": {"available": True}}


class _FakeApiServices(object):
    def __init__(self, auth, convert_service):
        self.auth = auth
        self.convert = convert_service
        self.config = _RuntimeConfig()


class ToolProbeCacheTest(unittest.TestCase):
    """FFmpegTool 层：默认缓存、reset_vaapi_probe() 强制重跑（含失败结果）。"""

    def setUp(self):
        self._old_detect = hwaccel.detect
        self._old_env = hwaccel.env
        hwaccel.env = lambda info=None: {}
        hwaccel.reset_cache()

    def tearDown(self):
        hwaccel.detect = self._old_detect
        hwaccel.env = self._old_env
        hwaccel.reset_cache()

    def _patch_detect(self, info):
        hwaccel.detect = lambda force=False: dict(info)

    def test_probe_is_cached_by_default(self):
        self._patch_detect(_hw_info())
        tool = _RecordingFFmpeg(ok=True)
        first = tool.probe_vaapi()
        second = tool.probe_vaapi()
        self.assertTrue(first["ok"])
        self.assertEqual(first, second)
        self.assertEqual(len(tool.hw_runs), 1)

    def test_reset_vaapi_probe_forces_reprobe(self):
        self._patch_detect(_hw_info())
        tool = _RecordingFFmpeg(ok=True)
        tool.probe_vaapi()
        tool.reset_vaapi_probe()
        tool.probe_vaapi()
        self.assertEqual(len(tool.hw_runs), 2)

    def test_unavailable_device_does_not_spawn_ffmpeg(self):
        """设备/驱动都没有时直接判不可用，一个子进程都不起。"""
        self._patch_detect(_hw_info(available=False))
        tool = _RecordingFFmpeg(ok=True)
        result = tool.probe_vaapi()
        self.assertFalse(result["ok"])
        self.assertIn(u"VAAPI 驱动", result["message"])
        self.assertEqual(tool.runs, [])

    def test_failure_result_is_cached_too(self):
        """初始化失败同样进缓存；同 key 下不清缓存就一直吃旧失败。"""
        self._patch_detect(_hw_info())
        tool = _RecordingFFmpeg(ok=False)
        first = tool.probe_vaapi()
        self.assertFalse(first["ok"])
        self.assertIn(u"VAAPI 初始化失败", first["message"])
        self.assertEqual(len(tool.hw_runs), 1)
        # 用户修好了库/权限（driver、device、驱动路径都没变 → key 不变）
        tool.ok = True
        self.assertFalse(tool.probe_vaapi()["ok"])
        self.assertEqual(len(tool.hw_runs), 1)
        # 清了缓存才真的重跑一次最小 init_hw_device
        tool.reset_vaapi_probe()
        again = tool.probe_vaapi()
        self.assertTrue(again["ok"])
        self.assertEqual(len(tool.hw_runs), 2)

    def test_reset_after_device_appears(self):
        """设备从无到有：清缓存后重跑，能拿到新的可用结果。"""
        self._patch_detect(_hw_info(available=False))
        tool = _RecordingFFmpeg(ok=True)
        self.assertFalse(tool.probe_vaapi()["ok"])
        self.assertEqual(tool.runs, [])
        self._patch_detect(_hw_info())
        tool.reset_vaapi_probe()
        self.assertTrue(tool.probe_vaapi()["ok"])
        self.assertEqual(len(tool.hw_runs), 1)


class ConvertServiceRefreshTest(unittest.TestCase):
    """ConvertService.capabilities(refresh=…)：清缓存 + 重探测 + 契约不变。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="dc-v0073-")
        self.share = os.path.join(self.tmpdir, "share")
        os.makedirs(self.share)
        self.store = Store(os.path.join(self.tmpdir, "data"))
        self.settings = settings_module.default_settings()
        self.settings.update({
            "convert_enabled": True,
            "convert_min_free_gb": 0,
            "convert_output_mode": "alongside",
            "convert_concurrency": 1,
            "convert_hwaccel": "auto",
        })
        self.shares = _FakeShares(self.share)
        self.tool = _CountingTool()
        self.service = convert.ConvertService(
            None, self.store, self.shares,
            lambda: dict(self.settings), ffmpeg_tool=self.tool)
        # 只替换「真正跑探测」的那一层：hwaccel.detect() 的缓存照旧生效。
        self._detect_runs = 0
        self._info = _hw_info()
        real_uncached = hwaccel._detect_uncached

        def counting_uncached():
            self._detect_runs += 1
            return dict(self._info)

        self._old_uncached = hwaccel._detect_uncached
        self._real_uncached = real_uncached
        hwaccel._detect_uncached = counting_uncached
        hwaccel.reset_cache()

    def tearDown(self):
        hwaccel._detect_uncached = self._old_uncached
        hwaccel.reset_cache()
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_does_not_reprobe(self):
        first = self.service.capabilities()
        second = self.service.capabilities()
        self.assertEqual(self.tool.probe_runs, 1)
        self.assertEqual(self.tool.reset_calls, 0)
        self.assertEqual(self._detect_runs, 1)
        self.assertTrue(first["hardware"]["available"])
        self.assertEqual(second["hardware"], first["hardware"])

    def test_refresh_reprobes(self):
        self.service.capabilities()
        refreshed = self.service.capabilities(refresh=True)
        self.assertEqual(self.tool.probe_runs, 2)
        self.assertEqual(self.tool.reset_calls, 1)
        self.assertEqual(self._detect_runs, 2)
        self.assertTrue(refreshed["hardware"]["available"])

    def test_refresh_picks_up_newly_added_driver(self):
        """补库场景：先探到「无驱动」，补好之后只有 refresh 才能看到变化。"""
        self._info = _hw_info(available=False)
        hwaccel.reset_cache()
        self.assertFalse(self.service.capabilities()["hardware"]["available"])
        # 普通调用仍然吃缓存
        self.assertFalse(
            self.service.capabilities()["hardware"]["available"])
        self.assertEqual(self._detect_runs, 1)
        # 用户补上驱动 → 强制重新探测才看得到
        self._info = _hw_info()
        hardware = self.service.capabilities(refresh=True)["hardware"]
        self.assertEqual(self._detect_runs, 2)
        self.assertEqual(self.tool.reset_calls, 1)
        self.assertTrue(hardware["available"])
        self.assertEqual(hardware["driver"], "iHD")
        self.assertIn("h264_vaapi", hardware["encoders"])

    def test_hardware_block_fields_unchanged(self):
        """前端契约：hardware 块字段一个都不增不减。"""
        plain = self.service.capabilities()
        refreshed = self.service.capabilities(refresh=True)
        for caps in (plain, refreshed):
            self.assertEqual(frozenset(caps["hardware"]), HARDWARE_KEYS)
            self.assertNotIn("refresh", caps)
            self.assertNotIn("refresh", caps["hardware"])

    def test_hwaccel_off_skips_probe(self):
        self.settings["convert_hwaccel"] = "off"
        caps = self.service.capabilities()
        self.assertFalse(caps["hardware"]["available"])
        self.assertEqual(self.tool.probe_runs, 0)
        self.service.capabilities(refresh=True)
        self.assertEqual(self.tool.probe_runs, 0)


class CapabilitiesRouteTest(unittest.TestCase):
    """路由层：?refresh=1 透传；权限与鉴权完全不变。"""

    PATH = "/api/convert/capabilities"

    def setUp(self):
        self.service = _FakeConvertService()
        self.api = Api(_FakeApiServices(_FakeAuth(_AdminSession()),
                                        self.service))

    def _get(self, query=""):
        parsed = urllib.parse.parse_qs(query)
        request = Request("GET", self.PATH, parsed, {}, b"",
                          client_ip="127.0.0.1")
        response = self.api.dispatch(request)
        return response.status, json.loads(response.body.decode("utf-8"))

    def test_refresh_truthy_values(self):
        for raw in ("1", "true", "TRUE", "True", "yes", "YES", "on", "ON",
                    " 1 "):
            self.service.calls = []
            query = "refresh=%s" % urllib.parse.quote(raw)
            status, _payload = self._get(query)
            self.assertEqual(status, 200, raw)
            self.assertEqual(self.service.calls, [True], raw)

    def test_refresh_falsy_values(self):
        for query in ("", "?", "refresh=", "refresh=0", "refresh=false",
                      "refresh=no", "refresh=off", "refresh=garbage",
                      "refresh=2", "foo=1"):
            self.service.calls = []
            status, _payload = self._get(query)
            self.assertEqual(status, 200, query)
            self.assertEqual(self.service.calls, [False], query)

    def test_last_value_wins(self):
        # 与其它布尔查询参数一致：取最后一个值。
        self.service.calls = []
        self._get("refresh=0&refresh=1")
        self.assertEqual(self.service.calls, [True])

    def test_permission_unchanged(self):
        """refresh 不能绕过鉴权：未登录 401、非管理员 403。"""
        self.api = Api(_FakeApiServices(_FakeAuth(None), self.service))
        status, payload = self._get("refresh=1")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "AUTH_REQUIRED")
        self.assertEqual(self.service.calls, [])

        self.api = Api(_FakeApiServices(
            _FakeAuth(_ViewerSession()), self.service))
        status, payload = self._get("refresh=1")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "FORBIDDEN")
        self.assertEqual(self.service.calls, [])

    def test_convert_service_missing_still_raises(self):
        api = Api(_FakeApiServices(_FakeAuth(_AdminSession()), None))
        request = Request("GET", self.PATH, {"refresh": ["1"]}, {}, b"",
                          client_ip="127.0.0.1")
        with self.assertRaises(ApiError) as ctx:
            api._dispatch(request)
        self.assertEqual(ctx.exception.code, "CONVERT_DISABLED")


if __name__ == "__main__":
    unittest.main()
# -*- coding: utf-8 -*-
"""v0076 产物名长度按**字节**算（docs/DOWNLOAD_CONTRACT.md §15.4 等）。

背景：ext4 / btrfs 单个路径组件的上限是 255 **字节**，一个汉字在 UTF-8 里
占 3 字节。旧代码按 120 个**字符**截断，纯中文标题到 82 个字就会让
open() / FFmpeg 直接 ENAMETOOLONG（"File name too long"），而且因为分片名
与标题无关，故障要等到合并那一步才暴露。

这里锁三件事：
1. `fsutil.truncate_bytes()` 按字节裁且落在完整字符边界上；
2. 三个模块（下载 / 音视频合成 / 格式转换）的产物名都留出
   「中间态后缀 + 判重后缀」的预算；
3. 短标题的行为不变（不引入回归）。
"""

from __future__ import absolute_import

import os
import unittest

from dupcleaner import avmerge, config, convert, downloads, fsutil


class JobStub(object):
    """只带命名字段的任务替身：命名相关的纯函数只读这几个字段。"""

    def __init__(self, **fields):
        defaults = {
            "options": {},
            "title": u"",
            "url": u"",
            "created_epoch": 1700000000,
            "height": 0,
            "output_dir": u"",
            "audio_paths": [],
        }
        defaults.update(fields)
        for key, value in defaults.items():
            setattr(self, key, value)


def bare(service_cls, settings=None):
    """绕过 __init__ 造服务实例，只用来调命名相关的纯函数。"""
    service = service_cls.__new__(service_cls)
    service._settings_snapshot = lambda: dict(settings or {})
    return service


def component_bytes(name):
    return len(name.encode("utf-8"))


class TruncateBytesTest(unittest.TestCase):
    def test_ascii_passthrough(self):
        self.assertEqual(fsutil.truncate_bytes(u"abc", 10), u"abc")

    def test_exact_budget_kept_whole(self):
        self.assertEqual(fsutil.truncate_bytes(u"a" * 255, 255), u"a" * 255)

    def test_over_budget_ascii_cut(self):
        self.assertEqual(component_bytes(fsutil.truncate_bytes(u"a" * 300, 255)),
                         255)

    def test_cjk_falls_back_to_char_boundary(self):
        # 239 字节会把第 80 个汉字砍掉尾字节（剩 e6b5），必须退回 237
        out = fsutil.truncate_bytes(u"测" * 80, 239)
        self.assertEqual(component_bytes(out), 237)
        out.encode("utf-8").decode("utf-8")      # 不抛就说明没切断字符

    def test_mixed_title_boundary(self):
        title = u"测" * 79 + u"a"                # 79*3 + 1 = 238 字节
        self.assertEqual(fsutil.truncate_bytes(title, 239), title)
        self.assertEqual(component_bytes(fsutil.truncate_bytes(title, 238)), 238)

    def test_four_byte_character(self):
        out = fsutil.truncate_bytes(u"\U0001f600" * 100, 255)
        self.assertEqual(len(out), 63)           # 63 * 4 = 252 字节
        self.assertLessEqual(component_bytes(out), 255)

    def test_non_positive_budget(self):
        self.assertEqual(fsutil.truncate_bytes(u"abc", 0), u"")
        self.assertEqual(fsutil.truncate_bytes(u"abc", -1), u"")

    def test_non_string_input(self):
        self.assertEqual(fsutil.truncate_bytes(None, 10), u"")
        self.assertEqual(fsutil.truncate_bytes(123, 10), u"")

    def test_never_exceeds_for_any_budget(self):
        title = u"标题混排abc123 - 某个视频网"
        for budget in range(0, 60):
            out = fsutil.truncate_bytes(title, budget)
            self.assertLessEqual(component_bytes(out), budget)
            out.encode("utf-8").decode("utf-8")


class FsutilConstantTest(unittest.TestCase):
    def test_name_max_is_bytes_not_chars(self):
        self.assertEqual(fsutil.NAME_MAX_BYTES, 255)


class DownloadNameTest(unittest.TestCase):
    def setUp(self):
        self.service = bare(downloads.DownloadService)

    def render(self, title, ext=u".mp4", template=u""):
        options = {}
        if template:
            options["name_template"] = template
        job = JobStub(title=title,
                      url=u"https://cdn.example.com/a/index.m3u8",
                      options=options)
        return self.service._render_name(job, ext)

    def assert_disk_safe(self, name):
        # 直下与合并都先写 <名>.dcpart；重名还会在扩展名前插「 (199)」
        self.assertLessEqual(component_bytes(name + config.DOWNLOAD_PART_EXT),
                             fsutil.NAME_MAX_BYTES)
        base, ext = os.path.splitext(name)
        self.assertLessEqual(
            component_bytes(base + u" (199)" + ext
                            + config.DOWNLOAD_PART_EXT),
            fsutil.NAME_MAX_BYTES)

    def test_long_cjk_title_fits(self):
        name = self.render(u"测" * 200)
        self.assertTrue(name.endswith(u".mp4"))
        self.assert_disk_safe(name)

    def test_mixed_title_fits(self):
        name = self.render(u"某个很长的中文标题" * 20 + u"abc-def")
        self.assertTrue(name.endswith(u".mp4"))
        self.assert_disk_safe(name)

    def test_budget_math(self):
        # 255 - .dcpart(7) - 判重(6) - 扩展名(4) = 238
        self.assertEqual(downloads._name_budget(u".mp4"), 238)
        self.assertEqual(downloads._name_budget(u".mkv"), 238)

    def test_short_title_unchanged(self):
        self.assertEqual(self.render(u"片名A"), u"片名A.mp4")

    def test_extension_not_duplicated(self):
        self.assertEqual(self.render(u"clip.mp4"), u"clip.mp4")

    def test_extension_never_cut(self):
        self.assertTrue(self.render(u"测" * 200, ext=u".mkv").endswith(u".mkv"))

    def test_template_still_honored(self):
        name = self.render(u"片名A", template=u"{title}_v2")
        self.assertEqual(name, u"片名A_v2.mp4")

    def test_safe_name_byte_cap(self):
        out = downloads._safe_name(u"测" * 200)
        self.assertLessEqual(component_bytes(out), fsutil.NAME_MAX_BYTES)
        out.encode("utf-8").decode("utf-8")

    def test_safe_part_byte_cap(self):
        out = downloads._safe_part(u"测" * 200)
        self.assertLessEqual(component_bytes(out), fsutil.NAME_MAX_BYTES)
        out.encode("utf-8").decode("utf-8")

    def test_safe_name_strips_separators(self):
        self.assertEqual(downloads._safe_name(u"a/b\\c"), u"a_b_c")

    def test_safe_name_fallback_when_empty(self):
        self.assertEqual(downloads._safe_name(u"   "), u"video")


class AvmergeNameTest(unittest.TestCase):
    def setUp(self):
        self.service = bare(avmerge.AVMergeService)

    def target(self, source_stem, container=u"mp4", template=u""):
        options = {}
        if template:
            options["name_template"] = template
        job = JobStub(options=options,
                      video_paths=[u"/volume1/media/%s.mp4" % source_stem])
        path, _overwrite = self.service._resolve_target(
            job, u"/volume1/media/merged", [], container)
        return path

    def test_long_source_name_fits(self):
        path = self.target(u"测" * 200)
        name = path.split(u"/")[-1]
        self.assertTrue(name.endswith(u".mp4"))
        self.assertLessEqual(component_bytes(name + avmerge._PART_SUFFIX),
                             fsutil.NAME_MAX_BYTES)

    def test_budget_math(self):
        # 255 - .dcpart(7) - 判重「 (999)」(6) - 扩展名(4) = 238
        self.assertEqual(avmerge._name_budget(u".mp4"), 238)
        self.assertEqual(avmerge._name_budget(u".mkv"), 238)

    def test_short_name_unchanged(self):
        self.assertEqual(self.target(u"片段A").split(u"/")[-1],
                         u"片段A_merged.mp4")

    def test_mkv_container_keeps_extension(self):
        path = self.target(u"测" * 200, container=u"mkv")
        self.assertTrue(path.endswith(u".mkv"))

    def test_clean_subdir_byte_cap(self):
        out = avmerge._clean_subdir(u"测" * 200)
        self.assertLessEqual(component_bytes(out), fsutil.NAME_MAX_BYTES)
        out.encode("utf-8").decode("utf-8")

    def test_clean_subdir_rejects_separators(self):
        self.assertEqual(avmerge._clean_subdir(u"a/b"),
                         config.AVMERGE_SUBDIR_DEFAULT)


class ConvertNameTest(unittest.TestCase):
    def setUp(self):
        self.service = bare(convert.ConvertService)

    def target(self, source_stem, ext=u".mp4", template=u""):
        options = {}
        if template:
            options["name_template"] = template
        job = JobStub(options=options,
                      source_path=u"/volume1/media/%s.mp4" % source_stem,
                      preset_obj={"id": u"preset", "ext": ext})
        path, _action = self.service._resolve_target(
            job, u"/volume1/media/converted")
        return path

    def test_long_source_name_fits(self):
        path = self.target(u"测" * 200)
        name = path.split(u"/")[-1]
        self.assertTrue(name.endswith(u".mp4"))
        self.assertLessEqual(component_bytes(name + config.CONVERT_PART_EXT),
                             fsutil.NAME_MAX_BYTES)

    def test_budget_math(self):
        self.assertEqual(convert._name_budget(u".mp4"), 238)

    def test_short_name_unchanged(self):
        self.assertEqual(self.target(u"片段A").split(u"/")[-1],
                         u"片段A.mp4")

    def test_extension_never_cut(self):
        self.assertTrue(self.target(u"测" * 200, ext=u".mkv").endswith(u".mkv"))


if __name__ == "__main__":
    unittest.main()

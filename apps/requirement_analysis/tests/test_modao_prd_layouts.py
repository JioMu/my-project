# -*- coding: utf-8 -*-
"""PRD 报告页版式回归集。

背景（2026-11-16）：自研 PRD 报告页**每个产品版本都换一套类名**
（requirement-module → doc-page → const P=[ → requirement-page/data-page-content），
白名单式探测每换一版就失效，报「未能识别该地址的内容格式」。
本文件把「已知版式仍能识别」和「未知版式走通用兜底而不是 0 页」固化成断言，
避免下次加版式支持时把老版式改坏、或让未知版式退化成硬失败。
"""
from django.test import SimpleTestCase

from apps.requirement_analysis.modao_extractor import ModaoExtractor

# 通用正文填充（超过 _GENERIC_MIN_TEXT=1200 字的门槛）
_FILLER = '用户点击按钮后页面跳转并展示提示文案，数据需与服务端保持一致。' * 45


class PrdLayoutDetectionTests(SimpleTestCase):
    def test_old_requirement_module_layout(self):
        html = (
            '<div class="requirement-module"><h4 class="prototype-title">01登录页</h4>'
            f'<p>{_FILLER}</p></div>'
            '<div class="prototype-item"><h4 class="prototype-title">01登录页</h4></div>'
            '<div class="prototype-item"><h4 class="prototype-title">02首页</h4></div>'
        )
        self.assertTrue(ModaoExtractor._is_prd_report_html(html))
        modules, titles = ModaoExtractor._parse_prd_report(html)
        self.assertGreaterEqual(len(modules), 1)
        self.assertGreaterEqual(len(titles), 2)

    def test_doc_page_layout(self):
        html = (
            '<section class="doc-page" data-doc-page="binding">'
            f'<h2 class="page-heading">绑定页</h2><p class="page-intro">{_FILLER}</p></section>'
            '<section class="doc-page" data-doc-page="login">'
            f'<h2 class="page-heading">登录页</h2><p class="page-intro">{_FILLER}</p></section>'
            '<section class="prototype-page"><div class="prototype-card">'
            '<h4 class="prototype-title">绑定页</h4></div></section>'
            '<section class="prototype-page"><div class="prototype-card">'
            '<h4 class="prototype-title">登录页</h4></div></section>'
        )
        self.assertTrue(ModaoExtractor._is_prd_report_html(html))
        modules, _titles = ModaoExtractor._parse_prd_report(html)
        names = [m['name'] for m in modules]
        self.assertIn('绑定页', names)
        self.assertIn('登录页', names)

    def test_requirement_page_layout_with_version_sheet(self):
        html = (
            '<section class="version-sheet" data-page-content="version">'
            f'<h1>Lovin 1.3.16</h1><p>{_FILLER}</p></section>'
            '<section class="requirement-page" data-page-content="task-center">'
            f'<div class="requirement-head"><h1>任务中心</h1></div><p>{_FILLER}</p></section>'
            '<section class="requirement-page active" data-page-content="chat-page">'
            f'<div class="requirement-head"><h1>聊天页</h1></div><p>{_FILLER}</p></section>'
        )
        self.assertTrue(ModaoExtractor._is_prd_report_html(html))
        modules, _titles = ModaoExtractor._parse_prd_report(html)
        names = [m['name'] for m in modules]
        self.assertEqual(names[0], '版本概览')
        self.assertIn('任务中心', names)
        self.assertIn('聊天页', names)

    def test_unknown_layout_falls_back_to_generic(self):
        """未知版式：探测应为 False，但通用兜底必须切出页面而不是返回 0 页。"""
        html = (
            '<div class="doc-shell">'
            f'<section class="req-block" data-slot="a"><h1>未知页A</h1><p>{_FILLER}</p></section>'
            f'<section class="req-block" data-slot="b"><h1>未知页B</h1><p>{_FILLER}</p></section>'
            '</div>'
        )
        self.assertFalse(ModaoExtractor._is_prd_report_html(html))
        modules, titles = ModaoExtractor._parse_generic_document(html)
        self.assertEqual(titles, [])
        names = [m['name'] for m in modules]
        self.assertIn('未知页A', names)
        self.assertIn('未知页B', names)

    def test_generic_does_not_hijack_singlefile_h5(self):
        """内联 pages 页面树的单文件 H5 原型不能被通用兜底接管。"""
        html = '<script>const pages = [{"name": "首页"}, {"name": "我的"}];</script>' + _FILLER
        self.assertEqual(ModaoExtractor._parse_generic_document(html), ([], []))

    def test_generic_rejects_thin_document(self):
        """正文过少（低于 1200 字）不做通用兜底，避免把空壳页当需求。"""
        self.assertEqual(ModaoExtractor._parse_generic_document('<div class="x">短文本</div>'), ([], []))

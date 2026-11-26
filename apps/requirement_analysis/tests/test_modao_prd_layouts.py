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


class PrdSchemaMarkupTests(SimpleTestCase):
    """《PRD 结构标记约定 1.0》解析（2026-11-26 产品方提供，data-prd-* 固定属性）。

    与旧版式的区别：不再靠类名猜结构，而是产品侧显式给出
    模块 → 页面/状态 → 需求条目 三层。这里把「空占位忽略 / 隐藏模块也提取 /
    公共规则单独成页 / 归属取最近祖先 / 箭头不进正文」固化成断言。
    """

    _HTML = (
        '<html data-prd-schema="1.0" data-prd-document="lovin-1.3.28"><body>'
        '<section data-prd-module="share-code">'
        '<h1 data-prd-title="module">分享角色码</h1>'
        '<p data-prd-summary>分享与停用</p>'
        '<div data-prd-scope="common"><ul data-prd-group="explain">'
        '<li data-prd-block="doc--c001" data-prd-kind="explain">'
        '<span>➢</span><span data-prd-text>分享码有效期 7 天。</span></li>'
        '</ul></div>'
        '<article data-prd-page="share-manage">'
        '<h3 data-prd-title="page">分享码管理</h3>'
        '<li data-prd-block="doc--b0001" data-prd-kind="operate">'
        '<span data-prd-text>点击复制，提示已复制。</span></li>'
        '<li data-prd-block="doc--b0002" data-prd-kind="copy">'
        '<div data-prd-copy><h4 data-prd-title="block">空态文案</h4>'
        '<span data-prd-text>暂无分享码</span></div></li>'
        '<li data-prd-block="doc--b0003" data-prd-kind="explain" data-prd-empty="true">'
        '<span data-prd-text>待补充</span></li>'
        '</article>'
        '<article data-prd-page="share-disable">'
        '<h3 data-prd-title="page">停用分享码确认</h3>'
        '<li data-prd-block="doc--b0004" data-prd-kind="records">'
        '<span data-prd-text>记录停用时间与操作人。</span></li>'
        '</article>'
        '</section>'
        '<section data-prd-module="other" style="display:none">'
        '<h1 data-prd-title="module">其他</h1>'
        '<article data-prd-page="other-weather">'
        '<h3 data-prd-title="page">聊天设置·共享天气</h3>'
        '<li data-prd-block="doc--b0100" data-prd-kind="explain">'
        '<span>➢</span><span data-prd-text>业务开关按设备独立记录，默认关闭。</span></li>'
        '</article>'
        '</section>'
        '</body></html>'
    )

    def test_detect(self):
        self.assertTrue(ModaoExtractor._is_prd_schema_html(self._HTML))
        self.assertFalse(ModaoExtractor._is_prd_schema_html('<html><body>普通页面</body></html>'))

    def test_parse_pages_and_blocks(self):
        pages, fused, meta = ModaoExtractor._parse_prd_schema_document(self._HTML)
        self.assertEqual(meta['schema'], '1.0')
        self.assertEqual(meta['document'], 'lovin-1.3.28')
        names = [p['page_name'] for p in pages]
        # 模块级公共规则单独成页，且排在模块内最前（不复制进每个页面）
        self.assertEqual(names[0], '分享角色码·公共规则')
        self.assertIn('分享码管理', names)
        self.assertIn('停用分享码确认', names)
        # 隐藏模块也要提取（不按当前可见状态筛选）
        self.assertIn('聊天设置·共享天气', names)
        # 每条 block 一条融合需求，且是原文精确证据
        self.assertTrue(all(f['evidence'] == 'A' for f in fused))
        self.assertEqual(len(fused), 5)
        # 空编辑占位被忽略
        self.assertNotIn('doc--b0003', [f['source_block'] for f in fused])

    def test_kind_label_and_copy_title(self):
        pages, _fused, _meta = ModaoExtractor._parse_prd_schema_document(self._HTML)
        manage = next(p for p in pages if p['page_name'] == '分享码管理')
        self.assertIn('【操作】点击复制，提示已复制。', manage['text'])
        self.assertIn('【展示文案·空态文案】暂无分享码', manage['text'])
        # 列表箭头不进入正文
        self.assertNotIn('➢', manage['text'])
        # 模块归属写到 parent_name，供阶段1 使用
        self.assertEqual(manage['parent_name'], '分享角色码')
        # 文档型来源标记：阶段0 视觉校验据此豁免
        self.assertTrue(manage['prd_module'])
        self.assertFalse(manage['vision_attempted'])

    def test_unparseable_returns_none(self):
        self.assertEqual(
            ModaoExtractor._parse_prd_schema_document(
                '<html data-prd-schema="1.0"><body>空</body></html>'),
            (None, None, None))

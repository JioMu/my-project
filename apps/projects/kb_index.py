"""文件知识库的模块索引（.kb-index.json）读写与生成。

为什么单独成模块：这份索引有两个消费者 ——
  1. 墨刀需求分析注入知识库时读它（apps/requirement_analysis/ai_model_service.py
     的 ``AIModelService._index_selected_files``）；
  2. 项目详情页「📂 文件知识库 → 🧩 模块索引」的查看/生成/编辑接口，
     以及 ``manage.py kb_build_index`` 命令。
三者必须用同一套构建与校验逻辑，否则「页面上看到"和"AI 实际读到"会漂移。

结构（version 1）::

    {
      "version": 1,
      "generated_at": "2026-11-24T10:00:00+08:00",
      "modules": {
        "邀请互动": {"dirs": ["07_邀请"], "files": [], "keywords": ["邀请", "邀请互动"]}
      },
      "shared_files": ["01-产品简介.md"]
    }

``dirs``   相对知识库根目录的目录（其下所有 .md 都算该模块）
``files``  相对知识库根目录的具体文件（精确指定，优先于 dirs）
``keywords`` 命中词；query（模块名 + 该模块功能点）包含任一关键词即视为命中该模块
``shared_files`` 根目录里的跨模块文档（产品简介/业务规则等），命中任意模块时一并注入
"""
import difflib
import json
import os
import re

from django.utils import timezone

from apps.requirement_analysis.ai_model_service import AIModelService

INDEX_FILENAME = AIModelService.KB_INDEX_FILENAME      # .kb-index.json


def module_name(dir_name: str) -> str:
    """目录名去数字/分隔符前缀：15_心情罐子 -> 心情罐子；07-邀请 -> 邀请。

    同时剥掉控制字符：从 Windows 拷过来的目录名可能带 \\r/\\n，
    直接当模块名会永远匹配不上。
    """
    name = re.sub(r'[\r\n\t]+', '', dir_name or '')
    name = re.sub(r'^\d{1,3}[-_]?\s*', '', name).strip()
    return name or (dir_name or '').strip()


def path_of(kb_path: str) -> str:
    """索引文件的绝对路径。"""
    return os.path.join(kb_path, INDEX_FILENAME)


def load_index(kb_path: str):
    """读取现有索引；不存在或损坏返回 None。"""
    path = path_of(kb_path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_index(kb_path: str, index: dict) -> str:
    """写入索引，返回文件路径。"""
    index = dict(index or {})
    index.setdefault('version', 1)
    index.setdefault('generated_at', timezone.now().isoformat())
    path = path_of(kb_path)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(index, ensure_ascii=False, indent=2) + '\n')
    return path


def validate_index(index) -> str:
    """校验索引结构，返回错误文案（空串=通过）。"""
    if not isinstance(index, dict):
        return '索引必须是 JSON 对象'
    modules = index.get('modules')
    if modules is None:
        return '缺少 modules 字段'
    if not isinstance(modules, dict):
        return 'modules 必须是对象（模块名 → 配置）'
    for name, meta in modules.items():
        if not str(name).strip():
            return 'module 名不能为空'
        if not isinstance(meta, dict):
            return f'模块「{name}」的配置必须是对象'
        for key in ('dirs', 'files', 'keywords'):
            val = meta.get(key)
            if val is not None and not isinstance(val, list):
                return f'模块「{name}」的 {key} 必须是数组'
    shared = index.get('shared_files')
    if shared is not None and not isinstance(shared, list):
        return 'shared_files 必须是数组'
    return ''


def build_index(kb_path: str, merge: bool = True):
    """扫描知识库目录生成索引。

    返回 ``(index, warnings)``。merge=True 时保留旧索引里手工维护的
    keywords / files / 额外 dirs（以及磁盘上暂时不存在的模块），避免覆盖人工配置。
    """
    warnings = []
    old = load_index(kb_path) if merge else None
    if merge and old is None and os.path.isfile(os.path.join(kb_path, INDEX_FILENAME)):
        warnings.append('旧索引解析失败，已按重建处理')
    old = old or {}
    old_modules = old.get('modules') if isinstance(old.get('modules'), dict) else {}

    modules, shared = {}, []
    entries = sorted(os.scandir(kb_path), key=lambda e: e.name)
    for entry in entries:
        if entry.name.startswith('.'):
            continue
        if entry.is_file() and entry.name.endswith('.md'):
            # 根目录的 md 视为跨模块文档，命中任意模块时一并注入
            shared.append(entry.name)
            continue
        if not entry.is_dir():
            continue
        name = module_name(entry.name)
        prev = old_modules.get(name) if isinstance(old_modules.get(name), dict) else {}
        dirs = [entry.name]
        for d in (prev.get('dirs') or []):
            if d and d not in dirs:
                dirs.append(d)                     # 保留手工追加的目录
        keywords = [str(k) for k in (prev.get('keywords') or []) if str(k).strip()]
        if name not in keywords:
            keywords = [name] + keywords
        modules[name] = {
            'dirs': dirs,
            'files': prev.get('files') or [],      # 手工精确指定的文件，保留
            'keywords': keywords,
        }

    # 磁盘上暂时没有、但旧索引里存在的模块也保留，避免 merge 丢配置
    if merge:
        for name, meta in old_modules.items():
            if name not in modules and isinstance(meta, dict):
                modules[name] = meta

    return {
        'version': 1,
        'generated_at': timezone.now().isoformat(),
        'generator': 'kb_index.build_index',
        'modules': modules,
        'shared_files': shared,
    }, warnings


def align_modules(index: dict, names) -> dict:
    """把目录名对齐成产品功能模块名（相似度 + 双向包含）。

    场景：知识库目录写成 ``07_邀请``，墨刀拆出来的模块叫「邀请互动」。
    给出模块名清单后自动挂接，并把模块名写进 keywords。

    两条保守规则：
      · 已有明确配置（手工维护了 dirs/files）的同名模块直接跳过，不做猜测；
      · 相似度低于 0.6 不猜（宁可不命中，也不能错命中）。
    """
    src = dict((index.get('modules') or {}))
    out = dict(src)
    for mod in names:
        mod = str(mod).strip()
        if not mod:
            continue
        existing = out.get(mod)
        if existing and (existing.get('dirs') or existing.get('files')):
            continue
        best, best_score = None, 0.0
        for name in list(src.keys()):
            if name in names and name != mod:
                continue                    # 已经是另一个真实模块名，别抢
            ratio = difflib.SequenceMatcher(None, mod, name).ratio()
            if name and (name in mod or mod in name):
                shorter = min(len(name), len(mod))
                longer = max(len(name), len(mod)) or 1
                ratio = max(ratio, 0.55 + 0.45 * shorter / longer)
            if ratio > best_score:
                best, best_score = name, ratio
        if not best or best_score < 0.6:
            continue
        meta = dict(src.get(best) or {})
        kws = [str(k) for k in (meta.get('keywords') or []) if str(k).strip()]
        for extra in (best, mod):
            if extra and extra not in kws:
                kws.append(extra)
        prev = out.get(mod)
        if prev and prev is not meta and best != mod:
            merged_dirs = list(prev.get('dirs') or [])
            for d in (meta.get('dirs') or []):
                if d not in merged_dirs:
                    merged_dirs.append(d)
            merged_files = list(prev.get('files') or [])
            for f in (meta.get('files') or []):
                if f not in merged_files:
                    merged_files.append(f)
            kws = list(dict.fromkeys((prev.get('keywords') or []) + kws))
            meta = {'dirs': merged_dirs, 'files': merged_files, 'keywords': kws}
        meta['keywords'] = kws[:8]
        out[mod] = meta
        if best != mod:
            out.pop(best, None)
    index['modules'] = out
    return index

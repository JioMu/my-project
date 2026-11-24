"""AI 模型服务类（从 models.py 解耦迁移而来）。
原位于 apps/requirement_analysis/models.py，现为独立可单测模块。
models.py 通过 `from apps.requirement_analysis.ai_model_service import AIModelService` 重新导出，
保持所有 `from apps.requirement_analysis.models import AIModelService` 调用方不变。
"""

# flake8: noqa
import asyncio
import json
import re
import logging
import hashlib
from typing import Dict, Any, List, Optional, Tuple, Union, Set, AsyncIterator
from django.db import models
from django.conf import settings
from django.db.models import Q
from apps.users.models import User
from apps.projects.models import Project, ProjectKnowledge
import httpx
import os
from django.utils import timezone
import traceback
from apps.requirement_analysis.models import (
    AIModelConfig,
    TestCaseGenerationTask,
    logger
)


def _save_defect_review_audit(task, review, relevance, payload):
    """把「本次实际注入了哪些历史测试点」写到任务上，供界面审计。

    为什么必须落库：此前只写 logger，重启即丢、用户也看不到，
    导致「生成后想复盘用了哪几条」完全无从查起（2026-10-23 用户提出）。

    审计写入失败**绝不能影响生成主流程**，因此整体 try 包裹后只告警。
    """
    try:
        import datetime as _dt
        data = {
            'injected': bool(payload.get('injected')),
            'reason': (relevance or {}).get('reason') or '',
            'mode': (relevance or {}).get('mode') or '',
            'matched_domains': (relevance or {}).get('matched_domains') or [],
            'matched_scenes': (relevance or {}).get('matched_scenes') or [],
            'irrelevant_hits': (relevance or {}).get('irrelevant_hits') or [],
            'items': payload.get('items') or [],
            'used_count': int(payload.get('used_count') or 0),
            'candidate_count': int(payload.get('candidate_count') or 0),
            'detail_level': payload.get('detail_level') or '',
            'prompt_chars': int(payload.get('prompt_chars') or 0),
            'review_id': getattr(review, 'id', None),
            'review_name': getattr(review, 'name', '') or '',
            'at': _dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        # 只更新这一列，避免把任务其他并发修改覆盖回去
        TestCaseGenerationTask.objects.filter(pk=task.pk).update(
            defect_review_used=data,
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不影响生成
        logger.warning(
            '[DEFECT-TP] 写入注入审计失败 task=%s: %s',
            getattr(task, 'task_id', '?'), exc,
        )


class AIModelService:
    """AI模型服务类"""

    @staticmethod
    def build_knowledge_context(task, query_text=None) -> str:
        """
        构造项目知识库上下文文本，注入到 AI 生成用例的提示词中。
        优先级：文件系统 Markdown 知识库 > 数据库知识库条目

        方案 C：生成用例/审计时，若配置了 embedder，会按「需求语义」检索 top-K 知识
        条目（替代全量灌入），避免同名不同义功能被错误召回。无 embedder 时降级全量。

        如果 task 上已有 _pre_fetched_knowledge_context（由上层同步代码预计算），
        则直接返回缓存值，避免在 async 上下文中触发同步 ORM 操作。
        """
        if hasattr(task, '_pre_fetched_knowledge_context'):
            return task._pre_fetched_knowledge_context

        if not task.project_id:
            return ''
        try:
            project = Project.objects.get(id=task.project_id)
        except Project.DoesNotExist:
            return ''

        # 方案 C：默认以需求文本为查询锚点做语义检索（调用方可显式覆盖 query_text）
        q = query_text if query_text else (getattr(task, 'requirement_text', '') or '')
        if q:
            rag_ctx = AIModelService._rag_retrieve_kb(
                project, q, top_k=8,
                version_id=getattr(task, 'version_id', None),
            )
            if rag_ctx:
                fs_ctx = ''
                kb_path = AIModelService._resolve_knowledge_path(project)
                if kb_path:
                    # 文件库按当前需求关键词只读相关业务模块子目录，避免全量灌入
                    fs_ctx = AIModelService._read_knowledge_files(
                        kb_path, query_text=q, max_files=3, module_dir_match=True,
                    ) or ''
                parts = []
                if fs_ctx:
                    parts.append(fs_ctx)
                parts.append(rag_ctx)
                ctx = '\n\n'.join(parts)
                return AIModelService._append_impact_analysis_guide(ctx, q)

        # 以下为降级/展示用全量逻辑（原行为）

        # 第一优先：文件系统 Markdown 知识库
        kb_path = AIModelService._resolve_knowledge_path(project)
        if kb_path:
            context = AIModelService._read_knowledge_files(kb_path)
            if context:
                return context

        # 回退：数据库知识库条目
        try:
            from django.db.models import Q

            entries = ProjectKnowledge.objects.filter(
                project_id=task.project_id,
                is_active=True
            )
            task_version_id = getattr(task, 'version_id', None)
            if task_version_id:
                # 版本化知识只对同版本生效；无版本标注的通用知识全局生效
                entries = entries.filter(
                    Q(version_id__isnull=True) | Q(version_id=task_version_id)
                )
            else:
                entries = entries.filter(version_id__isnull=True)
            entries = entries.order_by('category', 'sort_order', '-created_at')

            if not entries.exists():
                return ''

            category_map = {}
            for entry in entries:
                cat_label = entry.get_category_display()
                if cat_label not in category_map:
                    category_map[cat_label] = []
                category_map[cat_label].append(f'- **{entry.title}**：{entry.content}')

            lines = ['【项目业务知识库】', '（以下是本项目的业务背景与测试约束，请在生成测试用例时严格参考）', '']
            for cat_label, items in category_map.items():
                lines.append(f'### {cat_label}')
                lines.extend(items)
                lines.append('')

            return '\n'.join(lines)
        except Exception as e:
            logger.warning(f'获取数据库知识库失败: {e}')
            return ''

    @staticmethod
    def _trim_kb_text(text: str, max_chars: int, note: str = '') -> str:
        """把知识库文本按**行边界**截断到 max_chars，避免把一条知识切成两半。

        为什么必须有这道闸（2026-11-24）：知识库是按业务模块组织的长文档，
        命中子目录时是"整目录 + 整文件全文"读取，而墨刀线又在
        「画布 × 模块 × 批次」的多重循环里反复调 _kb_suffix()，
        没有任何字符预算 → 同一份数万字知识库被重复注入到每一个请求里。
        截断只丢尾部：文件库的头部是目录顺序（总览在前），RAG 结果的头部是相似度降序。
        """
        if not text or not max_chars or max_chars <= 0:
            return text
        if len(text) <= max_chars:
            return text
        cut = text.rfind('\n', 0, max_chars)
        if cut < max_chars * 0.6:          # 找不到合适换行就硬截，避免只留下几行
            cut = max_chars
        tail = note or f'\n\n（知识库内容过长，已按 {max_chars} 字符预算截断，其余内容未注入）'
        return text[:cut].rstrip() + tail

    @classmethod
    def _finish_kb_context(cls, parts, max_chars, query_text='') -> str:
        """统一出口：按 parts 顺序分配预算 → 追加「影响分析引导」。

        为什么要"按 parts 分配"而不是最后整体截一次：文件库已经按自己的子预算选好段，
        RAG 命中的 chunk 可能很长（一条知识就是整篇文档），整体截会把它从中间切断，
        既丢信息又浪费——按顺序扣减额度能让每部分都拿到"够用且成段"的内容。
        引导段必须在截断**之后**追加，否则长知识库会把这段指引挤掉。
        """
        parts = [p for p in (parts or []) if p]
        if not parts:
            return ''
        if max_chars and max_chars > 0:
            budget, kept = max_chars, []
            for p in parts:
                if budget <= 0:
                    break
                if len(p) <= budget:
                    kept.append(p)
                    budget -= len(p)
                else:
                    kept.append(cls._trim_kb_text(p, budget))
                    budget = 0
            body = '\n\n'.join(x for x in kept if x)
        else:
            body = '\n\n'.join(parts)
        return cls._append_impact_analysis_guide(body, query_text or '')

    @staticmethod
    def build_knowledge_context_from_project(project, query_text=None, max_chunks=None, version_id=None,
                                            max_chars=0) -> str:
        """基于项目对象构造知识库上下文（不依赖 task），用于知识库生成前的参考。

        max_chars: 返回文本的字符预算（0=不限制，保持旧行为）。
        墨刀线各阶段显式传预算（见 modao_workflow.KB_SUFFIX_MAX_CHARS）；
        需求文档生成 / 知识库沉淀这类一次性调用不传，行为完全不变。

        合并两个来源：
          ① 文件系统 Markdown 知识库（项目知识库目录下的 .md）
          ② 数据库 ProjectKnowledge 条目（墨刀流程阶段3确认后自适应沉淀）

        方案 C：若传入 query_text 且已配置 embedder，则对来源②改用「语义检索 top-K」
        替代「全量灌入」，避免同名不同义功能（如不同版本的「引导」）被错误召回。
        无 embedder / 检索失败时自动降级为全量（原行为）。
        max_chunks: 限制检索 top-K 数量，默认 8。较小值（如 3）可减少 prompt 大小。
        """
        top_k = max_chunks if max_chunks else 8
        # 文件库最多占一半预算，剩下留给 RAG 命中条目（两边都在最终出口统一再截一次）
        file_budget = max(1500, max_chars // 2) if max_chars and max_chars > 0 else 0
        # 方案 C：语义检索 DB 知识条目（文件系统 .md 按当前需求只读相关业务模块）
        if query_text:
            rag_ctx = AIModelService._rag_retrieve_kb(
                project, query_text, top_k=top_k, version_id=version_id,
            )
            if rag_ctx:
                parts = []
                kb_path = AIModelService._resolve_knowledge_path(project)
                if kb_path:
                    fs_ctx = AIModelService._read_knowledge_files(
                        kb_path, query_text=query_text, max_files=5, module_dir_match=True,
                        max_chars=file_budget,
                    )
                    if fs_ctx:
                        parts.append(fs_ctx)
                parts.append(rag_ctx)
                return AIModelService._finish_kb_context(parts, max_chars, query_text)

        parts = []

        # 来源①：文件系统 Markdown 知识库（按需求关键词优先匹配子目录整读，避免全量灌入）
        kb_path = AIModelService._resolve_knowledge_path(project)
        if kb_path:
            fs_ctx = AIModelService._read_knowledge_files(
                kb_path,
                query_text=query_text or '',
                max_files=5 if query_text else 0,
                module_dir_match=True,
                max_chars=file_budget,
            )
            if fs_ctx:
                parts.append(fs_ctx)

        # 来源②：数据库知识库条目（自适应回填的新知识落在这里）
        try:
            from django.db.models import Q

            entries = ProjectKnowledge.objects.filter(
                project_id=project.id,
                is_active=True
            )
            if version_id:
                entries = entries.filter(
                    Q(version_id__isnull=True) | Q(version_id=version_id)
                )
            else:
                entries = entries.filter(version_id__isnull=True)
            entries = entries.order_by('category', 'sort_order', '-created_at')
            if entries.exists():
                category_map = {}
                for entry in entries:
                    cat_label = entry.get_category_display()
                    if cat_label not in category_map:
                        category_map[cat_label] = []
                    category_map[cat_label].append(f'- **{entry.title}**：{entry.content}')
                lines = ['【项目知识库条目（含流程自适应沉淀的新知识）】', '']
                for cat_label, items in category_map.items():
                    lines.append(f'### {cat_label}')
                    lines.extend(items)
                    lines.append('')
                parts.append('\n'.join(lines))
        except Exception as e:
            logger.warning(f'获取数据库知识库失败: {e}')

        return AIModelService._finish_kb_context(parts, max_chars, query_text)

    @staticmethod
    def _append_impact_analysis_guide(ctx: str, query_text: str = '') -> str:
        """在知识库上下文末尾追加「本次改动影响分析」引导段。

        文件知识库按业务模块组织，反映各模块功能/前置条件。新版本需求常是对已有
        功能的优化或新增依赖。此引导让 AI 在生成用例时显式思考：
        当前需求改动会影响哪些业务模块/功能 → 用例补充对应回归点。
        仅当上下文非空且确有需求文本时才追加，避免污染纯 DB 条目注入。
        """
        if not ctx or not query_text:
            return ctx
        try:
            guide = (
                '\n\n'
                '【影响分析与用例补充指引】\n'
                '请结合上面的项目业务知识库，回答并在用例中体现：\n'
                '1. 本次需求改动涉及哪些业务模块/功能（对应上面知识库的子模块）？\n'
                '2. 这些功能有哪些既有入口、前置条件和业务规则，是否与本次改动相关？\n'
                '3. 本次改动可能对哪些既有功能产生回归影响？请在用例中补充受影响点的回归用例。\n'
                '4. 若是新功能，确认它依赖哪些原有前置条件/模块才能可用，用例需覆盖该依赖关系。'
            )
            return ctx + guide
        except Exception as e:
            logger.warning(f'追加影响分析引导失败: {e}')
            return ctx

    # ------------------------------------------------------------------
    # 知识库 RAG 检索（方案 C）：按语义相似度召回 top-K 知识条目，
    # 替代「全量灌入 prompt」，解决同名不同义功能（如不同版本的「引导」）
    # 被错误召回的问题。向量只存 Chroma，不落业务库，无需数据库迁移。
    # ------------------------------------------------------------------

    @staticmethod
    def embed_texts_sync(texts, embedder_config=None):
        """同步包装 embed_texts，供非 async 上下文（生成线程 / workflow）调用。
        返回向量列表；无 embedder / 失败 / 处于运行中事件循环则返回 None。"""
        if not texts:
            return []
        if embedder_config is None:
            embedder_config = AIModelConfig.get_active_embedder()
        if not embedder_config:
            return None
        try:
            asyncio.get_running_loop()
            logger.warning('RAG embed 处于运行中的事件循环，降级跳过')
            return None
        except RuntimeError:
            pass
        try:
            return asyncio.run(asyncio.wait_for(
                AIModelService.embed_texts(embedder_config, texts), timeout=300))
        except Exception as e:
            logger.warning(f'RAG embed 失败（降级）: {e}')
            return None

    @staticmethod
    def _ensure_kb_indexed(project, embedder_config):
        """冷启动：把项目全部 active 知识条目批量向量化进 Chroma。"""
        from apps.projects.models import ProjectKnowledge
        from .vector_store import get_project_kb_collection, upsert_kb_item
        entries = list(ProjectKnowledge.objects.filter(
            project_id=project.id, is_active=True))
        if not entries:
            return
        texts = [f'{e.title}\n{e.content}' for e in entries]
        vecs = AIModelService.embed_texts_sync(texts, embedder_config)
        if not vecs:
            return
        collection = get_project_kb_collection(project.id)
        for e, vec in zip(entries, vecs):
            upsert_kb_item(
                collection, f'pk_{e.id}', vec,
                f'【{e.get_category_display()}】{e.title}：{e.content}',
                {'source': 'db', 'entry_id': e.id, 'category': e.category},
            )

    @staticmethod
    def _chunk_query_text(query_text: str, chunk_size: int = 5000,
                          overlap: int = 200, max_chunks: int = 20) -> List[str]:
        """把长需求 query 切成多段（带少量重叠），避免单条 embedding 超限，同时覆盖全文。
        切分时优先在换行处断开；超过 max_chunks 的尾部丢弃（正常需求文本不会触发）。"""
        text = (query_text or '').strip()
        if not text:
            return []
        if len(text) <= chunk_size:
            return [text]
        chunks = []
        start = 0
        while start < len(text) and len(chunks) < max_chunks:
            end = min(start + chunk_size, len(text))
            if end < len(text):
                cut = text.rfind('\n', start + chunk_size // 2, end)
                if cut != -1:
                    end = cut + 1
            chunks.append(text[start:end])
            start = max(end - overlap, start + 1)
        return chunks

    @staticmethod
    def _rag_retrieve_kb(project, query_text, top_k=8, version_id=None):
        """RAG 检索 DB 知识条目 top-K，返回拼接文本；失败/无结果返回 ''。"""
        from .vector_store import get_project_kb_collection, query_kb
        embedder = AIModelConfig.get_active_embedder()
        if not embedder or not query_text or not query_text.strip():
            return ''
        try:
            chunks = AIModelService._chunk_query_text(query_text)
            if len(chunks) > 1:
                logger.info(f'RAG 长需求分段检索: {len(chunks)} 段')
            vecs = AIModelService.embed_texts_sync(chunks, embedder)
            if not vecs:
                return ''
            collection = get_project_kb_collection(project.id)
            if collection.count() == 0:
                AIModelService._ensure_kb_indexed(project, embedder)
            if collection.count() == 0:
                return ''
            per_chunk_top = max(2, top_k)
            merged = {}
            for vec in vecs:
                for hit in query_kb(collection, vec, per_chunk_top):
                    key = str(hit.get('id') or hit.get('text') or '')
                    if not key:
                        continue
                    # 版本化知识只对同版本生效（metadata 中的 version_id）
                    hit_version = (hit.get('meta') or {}).get('version_id')
                    if version_id and hit_version and str(hit_version) != str(version_id):
                        continue
                    if not version_id and hit_version:
                        continue
                    if key not in merged or hit.get('distance', 1.0) < merged[key].get('distance', 1.0):
                        merged[key] = hit
            hits = sorted(merged.values(), key=lambda h: h.get('distance', 1.0))[:top_k]
            if not hits:
                return ''
            lines = [f'【项目知识库参考（按当前需求语义检索 top-{len(hits)}）】', '']
            for h in hits:
                lines.append(f'- {h["text"]}')
            return '\n'.join(lines)
        except Exception as e:
            logger.warning(f'RAG 检索失败（降级全量）: {e}')
            return ''

    @staticmethod
    def sync_kb_entry_to_vector(entry, action='upsert'):
        """知识条目增删改后同步 Chroma 向量（写入点钩子调用）。

        待复核（needs_review=True）的条目不进入向量召回：自动沉淀的未确认条目
        在被人工确认前不应污染生成提示词。
        """
        from .vector_store import get_project_kb_collection, upsert_kb_item, delete_kb_item
        # 待复核条目：确保其在向量库中不存在（直接删除后返回）
        if getattr(entry, 'needs_review', False):
            try:
                collection = get_project_kb_collection(entry.project_id)
                delete_kb_item(collection, f'pk_{entry.id}')
            except Exception:
                pass
            return
        try:
            embedder = AIModelConfig.get_active_embedder()
            if not embedder:
                return
            collection = get_project_kb_collection(entry.project_id)
            if action == 'delete' or not entry.is_active:
                delete_kb_item(collection, f'pk_{entry.id}')
                return
            vec = AIModelService.embed_texts_sync([f'{entry.title}\n{entry.content}'], embedder)
            if not vec:
                return
            upsert_kb_item(
                collection, f'pk_{entry.id}', vec[0],
                f'【{entry.get_category_display()}】{entry.title}：{entry.content}',
                {
                    'source': 'db',
                    'entry_id': entry.id,
                    'category': entry.category,
                    'version_id': entry.version_id,
                },
            )
        except Exception as e:
            logger.warning(f'同步知识库向量失败（可忽略）: {e}')

    @staticmethod
    def auto_fill_knowledge_from_modao_products(proto, model_config=None, user_id=None,
                                             version_tag='', module_tag='') -> dict:
        """
        从墨刀流程产物中提炼新知识，自适应回填项目知识库（ProjectKnowledge）。

        在阶段3确认时调用：把本次流程发现的风险处置 / PCI 处置 / 质量缺口 / 澄清结论等，
        沉淀为可复用的项目知识，供后续同类需求生成时参考（与 build_knowledge_context_from_project
        的数据库来源合并，形成「生成→沉淀→再生成」的自适应闭环）。

        Returns:
            dict: {'created_count': N, 'skipped_count': M, 'entries': [...]}
        """
        project_id = getattr(proto, 'project_id', None)
        if not project_id:
            return {'created_count': 0, 'skipped_count': 0, 'entries': [], 'reason': 'no_project'}

        from apps.projects.models import ProjectKnowledge

        # 解析功能/版本范围（用于知识条目标注，增强同名功能的语义区分度）
        if not version_tag and getattr(proto, 'version', None):
            version_tag = getattr(proto.version, 'name', '') or ''
        if not module_tag and getattr(proto, 'feature_module', None):
            module_tag = getattr(proto.feature_module, 'name', '') or ''
        scope_tag = ' / '.join([t for t in [module_tag, version_tag] if t]).strip()

        # 1. 汇总候选知识文本（来自各阶段产物）
        candidates = []
        if getattr(proto, 'clarification_log', ''):
            candidates.append('【需求澄清发现的模糊/缺失/边界点】\n' + proto.clarification_log)
        if getattr(proto, 'risks_json', ''):
            candidates.append('【风险点及处置建议】\n' + proto.risks_json)
        if getattr(proto, 'pci_json', ''):
            candidates.append('【PCI（兼容性/性能/集成）场景及处置】\n' + proto.pci_json)
        if getattr(proto, 'quality_report_json', ''):
            candidates.append('【质量自检发现的测试缺口】\n' + proto.quality_report_json)
        if not candidates:
            return {'created_count': 0, 'skipped_count': 0, 'entries': []}
        candidate_text = '\n\n'.join(candidates)

        # 2. 现有知识库（去重参考）
        existing = list(ProjectKnowledge.objects.filter(
            project_id=project_id, is_active=True
        ).values_list('title', 'content'))
        existing_summary = ''
        if existing:
            lines = ['【项目现有知识库条目】']
            for title, content in existing:
                lines.append(f'- {title}: {content[:100]}')
            existing_summary = '\n'.join(lines) + '\n'

        # 3. 调用 AI 提炼新知识条目；无模型则简单规则兜底
        import json as _json
        new_items = []
        if model_config:
            try:
                import asyncio
                loop = asyncio.new_event_loop()
                try:
                    scope_instruction = ''
                    if scope_tag:
                        scope_instruction = (
                            f"\n重要：本条知识归属【{scope_tag}】。请在输出每条的 title 开头用"
                            f"【{scope_tag}】标注，并在 content 开头先点明适用的功能/版本范围，"
                            "便于后续按需求语义精确召回，避免与其他同名功能混淆。\n"
                        )
                    system_msg = (
                        "你是一个知识管理专家。请从墨刀需求分析流程的产物中，"
                        "筛选出值得沉淀到项目知识库的「新业务知识 / 测试约束 / 风险处置经验」。\n\n"
                        "判断标准：\n"
                        "- 只筛选**业务规则 / 约束 / 约定 / 风险处置经验 / 测试重点**类内容\n"
                        "- 排除纯过程性描述、与测试无关的闲聊\n"
                        "- 与已有知识高度相似的不要重复收录\n"
                        + scope_instruction +
                        "输出格式（严格JSON数组）：\n"
                        '[{"title":"简短标题(20字内，含【功能/版本】前缀)","category":"constraints|test_focus|notes|terminology|background", "content":"完整内容（开头点明适用功能/版本）"}]'
                    )
                    user_msg = (
                        f"{existing_summary}\n"
                        f"【待提炼的墨刀流程产物】\n{candidate_text}\n\n"
                        "请只输出JSON数组，不要其他文字。"
                    )
                    result = loop.run_until_complete(
                        AIModelService.call_openai_compatible_api(model_config, [
                            {"role": "system", "content": system_msg},
                            {"role": "user", "content": user_msg}
                        ], max_tokens=2048)
                    )
                    text = result['choices'][0]['message']['content'].strip()
                    if text.startswith('```'):
                        text = text.split('\n', 1)[1].rsplit('```', 1)[0]
                    new_items = _json.loads(text)
                finally:
                    loop.close()
            except Exception as e:
                logger.warning(f'[KB自适应回填] AI提炼失败，使用简单规则兜底: {e}')

        # 兜底：无 AI 或 AI 失败，从风险/PCI 的处置字段直接抽取
        if not new_items:
            try:
                prefix = f'【{scope_tag}】' if scope_tag else ''
                risks = _json.loads(proto.risks_json or '[]')
                for r in risks:
                    if not isinstance(r, dict):
                        continue
                    data = r.get('data') or {}
                    for rp in data.get('risk_points', []):
                        mit = (rp.get('mitigation') or '').strip()
                        if mit:
                            new_items.append({
                                'title': f"{prefix}{(rp.get('risk') or rp.get('title') or '风险')[:16]}",
                                'category': 'notes',
                                'content': f"{prefix}风险：{rp.get('risk', rp.get('title', ''))}\n处置：{mit}",
                            })
                pci = _json.loads(proto.pci_json or '[]')
                for p in pci:
                    if not isinstance(p, dict):
                        continue
                    data = p.get('data') or {}
                    for item in data.get('pci_list', []):
                        rc = (item.get('resolution_condition') or item.get('answer') or '').strip()
                        if rc:
                            new_items.append({
                                'title': f"{prefix}{(item.get('scenario') or item.get('pci') or 'PCI')[:16]}",
                                'category': 'constraints',
                                'content': f"{prefix}场景：{item.get('scenario', item.get('pci', ''))}\n处置条件：{rc}",
                            })
            except Exception as e:
                logger.warning(f'[KB自适应回填] 兜底抽取失败: {e}')

        # 4. 创建条目（去重：同项目 + 同标题不重复）
        created_entries = []
        skipped = 0
        for item in new_items:
            if not isinstance(item, dict):
                continue
            title = (item.get('title') or '').strip()[:200]
            category = item.get('category', 'notes')
            content = (item.get('content') or '').strip()
            if not title or not content:
                continue
            if ProjectKnowledge.objects.filter(project_id=project_id, title=title).exists():
                skipped += 1
                continue
            try:
                entry = ProjectKnowledge.objects.create(
                    project_id=project_id,
                    title=title,
                    category=category,
                    content=content,
                    is_active=True,
                    sort_order=0,
                    created_by_id=user_id,
                )
                created_entries.append({'id': entry.id, 'title': title, 'category': category})
                AIModelService.sync_kb_entry_to_vector(entry, 'upsert')
            except Exception as e:
                logger.warning(f'[KB自适应回填] 创建条目失败({title}): {e}')
                skipped += 1

        result = {
            'created_count': len(created_entries),
            'skipped_count': skipped,
            'entries': created_entries,
        }
        logger.info(
            f'[KB自适应回填] 项目{project_id}: 新增{len(created_entries)}条, '
            f'跳过已存在{skipped}条'
        )
        return result

    @staticmethod
    def _resolve_knowledge_path(project: Project) -> str:
        """解析项目知识库目录的绝对路径"""
        raw = (project.knowledge_base_path or '').strip()
        if not raw:
            return ''
        path = raw
        for match in re.finditer(r'\$\{(\w+)\}', raw):
            env_var = match.group(1)
            path = path.replace(match.group(0), os.environ.get(env_var, ''))
        path = os.path.expanduser(path)
        if not os.path.isdir(path):
            return ''
        return os.path.abspath(path)

    # 可选的模块索引文件名（放在知识库根目录）。没有它 → 一切照旧（目录名匹配 + 相关性取文件）；
    # 有它就优先按「模块 → 目录/文件」精确取，解决"目录名和功能模块名对不上"导致的误命中。
    KB_INDEX_FILENAME = '.kb-index.json'
    _KB_INDEX_CACHE = {}

    @classmethod
    def _load_kb_index(cls, kb_path: str) -> dict:
        """读取可选的模块索引，返回 {'modules': {...}, 'shared_files': [...]}；无索引返回 {}。

        modules 结构：{"模块名": {"dirs": ["15_心情罐子"], "files": [], "keywords": ["心情罐子"]}}
        shared_files：根目录下的跨模块文档（产品简介/业务规则等），命中任意模块时一并注入。

        这是留给**录入侧**的元数据入口（2026-11-24）：知识库按业务模块建目录时，
        目录名与墨刀拆出来的模块名常常不一致（如目录 07_邀请 vs 模块"邀请互动"），
        靠字符串匹配只能碰运气。录入时维护一份索引即可精准定位，且**不写索引时行为不变**。

        索引由 ``manage.py kb_build_index --project <id>`` 生成，也可手工补充
        keywords / files。读取按 mtime 缓存，改完文件即时生效。
        """
        path = os.path.join(kb_path, cls.KB_INDEX_FILENAME)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return {}
        cache_key = (path, mtime)
        if cache_key in cls._KB_INDEX_CACHE:
            return cls._KB_INDEX_CACHE[cache_key]
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
            modules = data.get('modules') if isinstance(data.get('modules'), dict) else {}
            shared = data.get('shared_files') if isinstance(data.get('shared_files'), list) else []
        except Exception as e:
            logger.warning('[KB] 解析模块索引失败（忽略，回退目录名匹配）: %s', e)
            modules, shared = {}, []
        idx = {'modules': modules, 'shared_files': shared}
        cls._KB_INDEX_CACHE[cache_key] = idx
        return idx

    @classmethod
    def _index_selected_files(cls, kb_path: str, all_files, query_text: str):
        """按索引挑出该模块的文件；索引缺失或无匹配模块时返回 []（调用方回退老策略）。"""
        idx = cls._load_kb_index(kb_path)
        modules = (idx or {}).get('modules') or {}
        if not modules:
            return []
        q = (query_text or '').lower()
        if not q:
            return []
        best_meta, best_score = None, 0
        for mod_name, meta in modules.items():
            if not isinstance(meta, dict):
                continue
            keys = [mod_name] + [str(k) for k in (meta.get('keywords') or []) if str(k).strip()]
            score = sum(1 for k in keys if k.strip() and k.strip().lower() in q)
            if score > best_score:
                best_meta, best_score = meta, score
        if not best_meta or best_score <= 0:
            return []

        def _rel(p):
            return os.path.relpath(p, kb_path).replace('\\', '/').strip('/')

        want_files = [_rel(x) if os.path.isabs(str(x)) else str(x).replace('\\', '/').strip('/')
                      for x in (best_meta.get('files') or [])]
        want_dirs = [str(x).replace('\\', '/').strip('/') for x in (best_meta.get('dirs') or [])]
        shared = [str(x).replace('\\', '/').strip('/') for x in (idx.get('shared_files') or [])]

        picked = []
        for f in all_files:
            rel = _rel(f['path'])
            rel_dir = _rel(f['dir'])
            if any(rel == x for x in want_files):
                picked.append(f)
            elif any(rel_dir == d or rel_dir.startswith(d + '/') for d in want_dirs):
                picked.append(f)
            elif rel in shared:
                # 跨模块文档（产品简介/业务规则等）一并带上，由段落预算决定最终保留多少
                picked.append(f)
        return picked

    @staticmethod
    def _split_md_sections(text: str):
        """把 markdown 按二级及以下标题切段；顶部无标题部分作为「概述」段。"""
        out, cur_title, buf = [], '概述', []
        for ln in (text or '').split('\n'):
            if re.match(r'^#{2,4}\s+', ln):
                if any(x.strip() for x in buf):
                    out.append((cur_title, '\n'.join(buf).strip()))
                cur_title = ln.lstrip('#').strip()
                buf = [ln]
            else:
                buf.append(ln)
        if any(x.strip() for x in buf):
            out.append((cur_title, '\n'.join(buf).strip()))
        return [x for x in out if x[1]]

    @classmethod
    def _render_kb_sections(cls, selected, query_text, max_chars):
        """在预算内**按相关性挑段落**，代替「按顺序读到预算就停」。

        为什么不能顺序截断（2026-11-24 实测）：生产知识库 Mini2 单个业务模块目录就有
        2.7 万字符（心情罐子.md 16763 + 心情罐子小组件.md 10691），顺序截到 6000 会把
        第二个文件整份丢掉 —— 丢的是「排在后面」，而不是「最不相关」。
        这里改为：标题切段 → 用 query 里的模块名/功能词给每段打分 → 预算内取高分段落，
        并限制单文件最多 8 段，避免一个超大文件吃掉全部预算。

        返回 (渲染文本, 选中段数, 总段数)。
        """
        qwords = {w for w in re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z_]{3,}', query_text or '')}
        scored = []
        for fi, f in enumerate(selected):
            body = (f.get('content') or '').strip()
            if body.startswith('# '):
                body = body.split('\n', 1)[1].strip() if '\n' in body else ''
            for si, (title, sec) in enumerate(cls._split_md_sections(body)):
                low, tl = sec.lower(), (title or '').lower()
                hits = sum(1 for w in qwords if w in low)
                title_hits = sum(2 for w in qwords if w in tl)
                base = 1 if si == 0 else 0     # 「概述」段常是功能清单，普适价值高
                scored.append((hits + title_hits + base, -fi, -si, sec))
        total = len(scored)
        if not total:
            return '', 0, 0
        scored.sort(key=lambda x: x[:3], reverse=True)

        picked, used, per_file = [], 0, {}

        def _pick(limit_per_file):
            """按分数取段；limit_per_file>0 时限制单文件段数（保证多文件均衡）。"""
            nonlocal used
            for score, nfi, nsi, sec in scored:
                fi, si = -nfi, -nsi
                if any(p[0] == fi and p[1] == si for p in picked):
                    continue
                cost = len(sec) + 24
                if used + cost > max_chars:
                    continue
                if limit_per_file and per_file.get(fi, 0) >= limit_per_file:
                    continue
                picked.append((fi, si, sec))
                used += cost
                per_file[fi] = per_file.get(fi, 0) + 1

        # 第一轮限制单文件 8 段（避免一个超大文件吃掉全部预算），
        # 第二轮放开上限把剩余预算填满——否则文件数少时（如 2 个）预算只用一半。
        _pick(8)
        _pick(0)

        if not picked:                     # 极端情况：单段就超预算 → 只给首段头部
            fi = -scored[0][1]
            sec = scored[0][3][:max(200, max_chars - 60)]
            return '%s\n\n%s\n（以上为最相关段落，已截断）' % (
                '## 【%s】' % selected[fi]['title'], sec), 1, total

        picked.sort(key=lambda x: (x[0], x[1]))
        parts, last_fi = [], None
        for fi, si, sec in picked:
            if fi != last_fi:
                parts.append('## 【%s】' % selected[fi]['title'])
                last_fi = fi
            parts.append(sec)
        return '\n\n'.join(parts), len(picked), total

    @staticmethod
    def _read_knowledge_files(
        kb_path: str,
        query_text: str = '',
        max_files: int = 0,
        module_dir_match: bool = True,
        max_dirs: int = 3,
        max_chars: int = 0,
    ) -> str:
        """递归读取知识库目录下 .md 文件，拼接为上下文。

        读取策略（优先级从高到低）：
        1. module_dir_match=True 且 query_text 非空：按需求关键词**优先匹配子目录名**，
           命中的子目录**整目录读取**（业务模块文档常按子目录组织，整读可保持模块上下文完整），
           最多读 max_dirs 个子目录。
        2. 未命中子目录但 query_text 非空且 max_files>0：按标题/内容相关性排序取 top max_files 个文件。
        3. 兜底：max_files=0（全量读取，旧行为）或都没有匹配时全读。

        max_chars: 拼接字符预算（0=不限制）。策略 1 是"整目录整文件全读"，
        没有预算时单个模块可能拿到数万字，再被阶段循环反复注入 → 必须设闸。
        """
        if not kb_path or not os.path.isdir(kb_path):
            return ''
        lines = [
            '【项目业务知识库】',
            '（以下内容来自项目知识库 Markdown 文档，请在生成测试用例时严格参考）',
            '',
        ]
        try:
            all_files = []
            dir_index = {}  # dir_path -> list[file]
            def collect(dir_path: str, depth: int = 0):
                items = sorted(os.scandir(dir_path), key=lambda e: e.name)
                for entry in items:
                    if entry.name.startswith('.'):
                        continue
                    if entry.is_file() and entry.name.endswith('.md'):
                        try:
                            with open(entry.path, 'r', encoding='utf-8') as f:
                                content = f.read()
                            title = re.sub(r'^\d{1,3}[-_]', '', entry.name)
                            title = re.sub(r'\.md$', '', title)
                            all_files.append({
                                'path': entry.path,
                                'dir': os.path.dirname(entry.path),
                                'title': title,
                                'content': content,
                                'depth': depth,
                            })
                        except Exception as e:
                            logger.warning(f'读取知识库文件失败 {entry.path}: {e}')
                    elif entry.is_dir() and depth < 2:
                        collect(entry.path, depth + 1)

            collect(kb_path)
            for f in all_files:
                dir_index.setdefault(f['dir'], []).append(f)

            selected = all_files
            indexed = []

            # 策略0（最高优先级）：项目已录入模块索引 → 精确按索引取该模块的文件。
            # 没有索引或索引里没有匹配模块时不产生 selected，自动回落到下面策略1/2。
            if module_dir_match and query_text:
                indexed = AIModelService._index_selected_files(kb_path, all_files, query_text)
                if indexed:
                    selected = indexed
                    logger.info('[KB] 命中模块索引：%d 个文件（query=%s）',
                                len(indexed), query_text[:40])

            # 策略1：按需求关键词优先匹配子目录（目录名与模块名对不上时的兼容路径）
            if not indexed and module_dir_match and query_text:
                query_words = set(re.findall(r'[\u4e00-\u9fff\w]+', query_text.lower()))
                if query_words:
                    def dir_score(dir_path: str) -> int:
                        dir_name = os.path.basename(dir_path) or ''
                        # 去掉数字前缀和分隔符，如 03-记录tab -> 记录tab
                        normalized = re.sub(r'^\d{1,3}[-_]?\s*', '', dir_name)
                        hit = 0
                        for w in query_words:
                            if len(w) < 2:
                                continue
                            if w in dir_name or (normalized and w in normalized):
                                hit += 1
                        return hit
                    # 子目录命中优先；命中数相同的再按文件内容补充（取相关文件数最多的目录）
                    matched_dirs = [
                        d for d in dir_index if dir_score(d) > 0
                    ]
                    if matched_dirs:
                        ranked_dirs = sorted(
                            matched_dirs,
                            key=lambda d: (-dir_score(d), -len(dir_index[d])),
                        )[:max_dirs]
                        selected = []
                        for d in ranked_dirs:
                            selected.extend(dir_index[d])
                        selected.sort(key=lambda f: (f['depth'], f['title']))

            # 策略2：未命中子目录时，按文件相关性取 top-N
            if selected is all_files and max_files > 0 and query_text and len(all_files) > max_files:
                query_words = set(re.findall(r'[\u4e00-\u9fff\w]+', query_text.lower()))
                def score(f):
                    text = (f['title'] + ' ' + f['content'][:500]).lower()
                    return sum(1 for w in query_words if w in text)
                selected = sorted(all_files, key=score, reverse=True)[:max_files]
                selected.sort(key=lambda f: (f['depth'], f['title']))  # 保持目录结构

            if max_chars and max_chars > 0:
                # 有预算 → 段落级相关性选择（不是"读到第 N 个字符就停"）
                rendered, picked_n, total_n = AIModelService._render_kb_sections(
                    selected, query_text or '', max_chars)
                if rendered:
                    lines.append(rendered)
                    lines.append('')
                if total_n > picked_n:
                    lines.append(f'（知识库共 {total_n} 段，已按相关性选取 {picked_n} 段，'
                                 f'其余 {total_n - picked_n} 段因 {max_chars} 字符预算未注入）')
                return '\n'.join(lines) if len(lines) > 3 else ''

            for f in selected:
                lines.append(f'## {f["title"]}')
                body = f['content'].strip()
                if body.startswith('# '):
                    body = body.split('\n', 1)[1].strip() if '\n' in body else ''
                lines.append(body)
                lines.append('')

            return '\n'.join(lines) if len(lines) > 3 else ''
        except Exception as e:
            logger.warning(f'遍历知识库目录失败 {kb_path}: {e}')
            return ''


    @staticmethod
    async def call_openai_compatible_api(
        config: AIModelConfig,
        messages: List[Dict[str, Any]],
        max_tokens: int = None,
        temperature: float = None,
        timeout: float = None,
    ) -> Dict[str, Any]:
        """
        调用OpenAI兼容格式的API

        Args:
            config: AI模型配置
            messages: 消息列表
            max_tokens: 可选的最大token数，如果不指定则使用config.max_tokens
            temperature: 可选的温度参数，如果不指定则使用config.temperature
            timeout: 可选读取超时（秒）。默认 900s（支持大文档），
                     但对"非关键/可降级的辅助分析调用"可传更短超时（如 120s）避免长时间挂起。

        Returns:
            API响应字典
        """
        headers = {
            'Authorization': f'Bearer {config.api_key}',
            'Content-Type': 'application/json'
        }

        # 使用传入的max_tokens或默认使用config.max_tokens
        actual_max_tokens = max_tokens if max_tokens is not None else config.max_tokens
        actual_temperature = temperature if temperature is not None else config.temperature

        data = {
            'model': config.model_name,
            'messages': messages,
            'max_tokens': actual_max_tokens,
            'temperature': actual_temperature,
            'top_p': config.top_p,
            'stream': False
        }
        # 推理模型（deepseek-v4-pro）降低思考强度：思考与回答共用 max_tokens 总预算，
        # 全量思考易把预算耗尽导致 content 为空；low 后思考骤减、耗时显著下降。
        if config.model_name == 'deepseek-v4-pro':
            data['reasoning_effort'] = 'low'
        
        # 确保base_url不以/结尾
        base_url = config.base_url.rstrip('/')
        # 如果用户没有输入完整的v1/chat/completions路径，尝试智能补全
        if not base_url.endswith('/chat/completions'):
            if base_url.endswith('/v1'):
                url = f"{base_url}/chat/completions"
            else:
                # 默认假设是根路径，尝试添加 v1/chat/completions
                # 但对于某些API（如DeepSeek），base_url可能已经是 https://api.deepseek.com
                url = f"{base_url}/v1/chat/completions"
        else:
            url = base_url

        logger.info(f"=== API调用详情 ===")
        logger.info(f"原始base_url: {config.base_url}")
        logger.info(f"最终请求URL: {url}")
        logger.info(f"模型名称: {config.model_name}")
        logger.info(f"请求参数: max_tokens={actual_max_tokens}, temperature={config.temperature}, top_p={config.top_p}")

        provider_name = config.get_model_type_display()
        # 有界重试：供应商瞬断（连接中途关闭 / 网络抖动 / 读取超时 / 5xx / 429）自动恢复，
        # 避免单次掉线就让整条生成流水线失败。硬错误（402 余额不足、401 鉴权失败等 4xx）与
        # 任务取消（CancelledError）不重试。
        max_attempts = 3
        read_timeout = timeout if timeout is not None else 900.0
        timeout_config = httpx.Timeout(
            connect=60.0,      # 连接超时：60秒
            read=read_timeout, # 读取超时：默认900秒（15分钟），可被调用方覆盖
            write=60.0,        # 写入超时：60秒
            pool=60.0          # 连接池超时：60秒
        )
        last_exc = None
        for attempt in range(1, max_attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout_config, http2=False) as client:
                    logger.info(f"发送POST请求到: {url} (attempt {attempt}/{max_attempts})")
                    response = await client.post(url, headers=headers, json=data)

                    logger.info(f"收到响应: status_code={response.status_code}")

                    if response.status_code != 200:
                        error_detail = response.text
                        logger.error(f"API调用返回错误: Status={response.status_code}, Body={error_detail}")

                    response.raise_for_status()
                    result = response.json()
                    # 兼容推理模型（如 DeepSeek deepseek-v4-pro）：正文可能在 reasoning_content，content 为空。
                    # ⚠️ 2026-11-13 修正（proto=100 事故）：只有 finish_reason='stop'（正常收尾）才允许兜底。
                    # finish_reason='length' 意味着思考与回答共用的 max_tokens 被思考吃满，content 必然被截断，
                    # 此时把 reasoning_content 当正文会让上层拿到一段「没有答案的思考草稿」，
                    # 表现为下游 YAML/JSON 解析失败（曾被误报成「YAML 引号非法」）。
                    try:
                        _choice = result['choices'][0]
                        _message = _choice.get('message') or {}
                        if not _message.get('content') and _message.get('reasoning_content'):
                            if _choice.get('finish_reason') == 'stop':
                                _message['content'] = _message['reasoning_content']
                            else:
                                logger.warning(
                                    "推理模型正文为空且 finish_reason=%s（思考已耗尽 max_tokens），"
                                    "不使用 reasoning_content 兜底，交由调用方判定为截断",
                                    _choice.get('finish_reason'),
                                )
                    except Exception:
                        pass
                    logger.info(f"API调用成功，响应内容: {str(result)[:200]}...")
                    return result
            except asyncio.CancelledError:
                # 任务被外部取消（wait_for 超时 / 用户中止）：绝不重试，原样上抛，保留取消语义。
                raise
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                # 5xx（含 503 繁忙）与 429（限流）为瞬时故障，可重试；
                # 402 余额不足 / 401 鉴权失败等 4xx 硬错误不重试，直接失败。
                if status >= 500 or status == 429:
                    last_exc = e
                    logger.warning(
                        f"{provider_name}({config.model_name}) HTTP {status} 瞬时错误，"
                        f"第 {attempt}/{max_attempts} 次将重试（{str(e.response.text)[:200]}）"
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(min(2 * attempt, 10))
                        continue
                    raise Exception(
                        f"{provider_name}({config.model_name}) API返回错误 {status}: {e.response.text}"
                    )
                raise Exception(
                    f"{provider_name}({config.model_name}) API返回错误 {status}: {e.response.text}"
                )
            except httpx.TransportError as e:
                # 覆盖连接中断（peer closed / incomplete chunked read）、网络抖动、读取超时等瞬时故障。
                # 注：httpx.TimeoutException 也是 httpx.TransportError 的子类，一并命中。
                last_exc = e
                logger.warning(
                    f"{provider_name}({config.model_name}) 传输层瞬时错误（{repr(e)}），"
                    f"第 {attempt}/{max_attempts} 次将重试"
                )
                if attempt < max_attempts:
                    await asyncio.sleep(min(2 * attempt, 10))
                    continue
                raise Exception(
                    f"{provider_name}({config.model_name}) API调用失败: {str(e) or repr(e)}"
                )
        # 兜底（重试耗尽且上面的 raise 未触发）
        if last_exc is not None:
            raise Exception(
                f"{provider_name}({config.model_name}) API调用失败: {str(last_exc) or repr(last_exc)}"
            )
    
    @staticmethod
    async def embed_texts(config: AIModelConfig, texts: List[str]) -> List[List[float]]:
        """
        调用 OpenAI 兼容的 embeddings 接口，返回每条文本的向量。
        用于墨刀技能的三路合并语义去重（方案 A：Chroma + bge-m3）。

        Args:
            config: 向量化模型配置（role='embedder'）
            texts: 待向量化的文本列表
        Returns:
            与 texts 等长的向量列表；空输入返回空列表
        """
        if not texts:
            return []
        # dashscope 兼容模式单条输入上限约 8192 tokens（实测真实文本约 1.2 万字符），
        # 超长输入会返回 400 并导致整批降级；这里统一截断到安全长度。
        EMBED_MAX_INPUT_CHARS = 8000
        texts = [str(t) if t is not None else '' for t in texts]
        for i, t in enumerate(texts):
            if len(t) > EMBED_MAX_INPUT_CHARS:
                logger.warning(
                    f'Embedding 输入超长，截断到 {EMBED_MAX_INPUT_CHARS} 字符（原 {len(t)} 字符）'
                )
                texts[i] = t[:EMBED_MAX_INPUT_CHARS]
        headers = {
            'Authorization': f'Bearer {config.api_key}',
            'Content-Type': 'application/json'
        }
        base_url = config.base_url.rstrip('/')
        if base_url.endswith('/embeddings'):
            url = base_url
        elif base_url.endswith('/v1'):
            url = f"{base_url}/embeddings"
        else:
            url = f"{base_url}/v1/embeddings"

        # 分批调用：部分服务商（如 dashscope 兼容模式）单次请求最多约 10 条输入，
        # 超出会返回 400；按 BATCH_SIZE 切片后逐批请求，再按顺序拼接结果。
        BATCH_SIZE = 10
        timeout_config = httpx.Timeout(
            connect=60.0,
            read=120.0,
            write=60.0,
            pool=60.0
        )
        all_embeddings: List[List[float]] = []
        try:
            async with httpx.AsyncClient(timeout=timeout_config, http2=False) as client:
                for start in range(0, len(texts), BATCH_SIZE):
                    batch = texts[start:start + BATCH_SIZE]
                    data = {
                        'model': config.model_name,
                        'input': batch,
                    }
                    response = await client.post(url, headers=headers, json=data)
                    response.raise_for_status()
                    result = response.json()
                    # OpenAI 兼容返回：data[i].embedding（顺序与输入一致）
                    all_embeddings.extend(item['embedding'] for item in result['data'])
            return all_embeddings
        except httpx.HTTPStatusError as e:
            provider_name = config.get_model_type_display()
            response_body = e.response.text[:500] if e.response is not None else ''
            logger.error(
                f"{provider_name}({config.model_name}) Embedding 调用失败: {e} | response={response_body}"
            )
            raise Exception(
                f"{provider_name}({config.model_name}) Embedding 调用失败: {e} | response={response_body}"
            )
        except Exception as e:
            provider_name = config.get_model_type_display()
            logger.error(
                f"{provider_name}({config.model_name}) Embedding 调用失败: {repr(e)}"
            )
            raise Exception(
                f"{provider_name}({config.model_name}) Embedding 调用失败: {str(e) or repr(e)}"
            )

    @staticmethod
    async def call_deepseek_api(config: AIModelConfig, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """调用DeepSeek API (兼容OpenAI格式)"""
        return await AIModelService.call_openai_compatible_api(config, messages)
    
    @staticmethod
    async def call_qwen_api(config: AIModelConfig, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """调用千问API (兼容OpenAI格式)"""
        return await AIModelService.call_openai_compatible_api(config, messages)

    @staticmethod
    async def call_openai_compatible_api_stream(
        config: AIModelConfig,
        messages: List[Dict[str, str]],
        callback=None,
        max_tokens: int = None,
        temperature: float = None,
    ) -> AsyncIterator[str]:
        """
        流式调用OpenAI兼容格式的API，支持自动续写
        """
        headers = {
            'Authorization': f'Bearer {config.api_key}',
            'Content-Type': 'application/json'
        }

        # 使用传入的max_tokens或默认使用config.max_tokens
        actual_max_tokens = max_tokens if max_tokens is not None else config.max_tokens
        actual_temperature = temperature if temperature is not None else config.temperature

        # 确保base_url不以/结尾
        base_url = config.base_url.rstrip('/')
        if not base_url.endswith('/chat/completions'):
            if base_url.endswith('/v1'):
                url = f"{base_url}/chat/completions"
            else:
                url = f"{base_url}/v1/chat/completions"
        else:
            url = base_url

        # 续写控制
        current_messages = list(messages)  # 浅拷贝
        continuation_count = 0
        MAX_CONTINUATIONS = 8  # 最大续写次数，防止死循环（长需求 comprehensive 易触发，放宽到 8）
        
        while continuation_count <= MAX_CONTINUATIONS:
            data = {
                'model': config.model_name,
                'messages': current_messages,
                'max_tokens': actual_max_tokens,
                'temperature': actual_temperature,
                'top_p': config.top_p,
                'stream': True
            }
            if config.model_name == 'deepseek-v4-pro':
                data['reasoning_effort'] = 'low'

            logger.info(f"发起流式请求 (第{continuation_count+1}次), messages数量: {len(current_messages)}")

            chunk_content_buffer = ""  # 本次请求生成的完整内容缓存
            finish_reason = None
            
            try:
                # 显式设置所有超时参数
                timeout_config = httpx.Timeout(
                    connect=60.0,      # 连接超时：60秒
                    read=900.0,        # 读取超时：900秒（15分钟）
                    write=60.0,        # 写入超时：60秒
                    pool=60.0          # 连接池超时：60秒
                )
                async with httpx.AsyncClient(timeout=timeout_config, http2=False) as client:
                    async with client.stream('POST', url, headers=headers, json=data) as response:
                        if response.status_code != 200:
                            error_detail = await response.aread()
                            error_msg = error_detail.decode('utf-8')
                            logger.error(f"流式API调用返回错误: Status={response.status_code}, Body={error_msg}")
                            response.raise_for_status()

                        async for line in response.aiter_lines():
                            if not line.strip():
                                continue

                            if line.startswith('data: '):
                                data_str = line[6:]
                                if data_str.strip() == '[DONE]':
                                    break

                                try:
                                    chunk_data = json.loads(data_str)
                                    if 'choices' in chunk_data and len(chunk_data['choices']) > 0:
                                        choice = chunk_data['choices'][0]
                                        delta = choice.get('delta', {})
                                        finish_reason = choice.get('finish_reason', None)
                                        content = delta.get('content', '')

                                        if content:
                                            chunk_content_buffer += content
                                            if callback:
                                                await callback(content)
                                            yield content
                                            
                                        # 如果在中途就收到了finish_reason（有些流式实现会在最后一条数据带上finish_reason）
                                        if finish_reason:
                                            pass 

                                except json.JSONDecodeError:
                                    continue
            
                # 本次请求结束
                # 检查 finish_reason
                if finish_reason == 'length':
                    logger.warning(f"检测到生成被截断 (finish_reason='length')，准备自动续写。当前已续写 {continuation_count} 次。")
                    continuation_count += 1

                    # 续写拼接防污染（治本）：
                    # 剥离本次生成内容末尾的孤立 markdown 标题行（如 "# 桌面娃娃...（续）"），
                    # 避免它被原样带入上下文、被下一轮当作表格单元格内容塞进用例行内，
                    # 从而破坏 markdown 表格结构。
                    def _strip_trailing_heading(buf):
                        lines = buf.split('\n')
                        while lines and lines[-1].strip():
                            s = lines[-1].strip()
                            # 识别孤立标题行：以 1-6 个 # 开头，且不含表格分隔符 |
                            if re.match(r'^#{1,6}\s+\S', s) and '|' not in s:
                                lines.pop()
                            else:
                                break
                        return '\n'.join(lines)

                    clean_buffer = _strip_trailing_heading(chunk_content_buffer)

                    # 将本次生成的内容（已清理）作为 assistant 回复加入历史
                    # 注意：如果之前已经有assistant消息，需要追加内容而不是新增消息
                    if current_messages[-1]['role'] == 'assistant':
                        current_messages[-1]['content'] += clean_buffer
                    else:
                        current_messages.append({"role": "assistant", "content": clean_buffer})

                    # 只有当上一条不是user的续写指令时，才添加新的user指令
                    # 防止多次续写时堆叠重复的 user 指令
                    if current_messages[-1]['role'] != 'user':
                        current_messages.append({
                            "role": "user",
                            "content": (
                                "请严格接着上文最后一行继续输出，不要输出任何标题、不要重复已输出的内容，"
                                "直接从上一个未完成的表格行继续补全或新增下一行用例（保持 markdown 表格格式，"
                                "每行以 | 开头、以 | 结尾）。"
                            )
                        })

                    # 发送换行符以分隔续写内容（可选，视模型而定，通常不需要，但为了保险）
                    # yield "\n"
                    continue
                else:
                    logger.info(f"流式生成正常结束 (finish_reason={finish_reason})")
                    break

            except Exception as e:
                logger.error(f"流式请求异常: {e}")
                # 如果是超时或其他网络错误，可能需要重试机制，这里暂时直接抛出
                raise e
    
    @staticmethod
    def _build_generation_instructions(task: TestCaseGenerationTask):
        """根据生成模式构建不同的生成指令"""
        mode = task.generation_mode or 'smart'
        
        instructions = {
            'smart': (
                "【生成指令 - 智能模式】\n"
                "分两步输出，严禁跳过第一步：\n\n"
                "**第一步：输出【功能点清单】**（置于正文最前）\n"
                "1. 通读需求文档与确认结论，列出识别到的所有功能点，用 F1、F2… 编号"
                "（禁止用纯数字编号，避免被解析为用例），每行：F编号 + 名称 + 一句话说明 + 复杂度（简单/复杂）。\n"
                "2. 自检：若功能点 < 3 或预估总用例 < 10，先重读需求查漏，确认不是识别不完整后再继续。\n\n"
                "**第二步：按功能点生成用例（每条标题末尾标注所属 F 编号，如「…（F1）」）**\n"
                "1. 每个功能点保底 1 条正常场景；有异常/边界/状态流转的补 1~2 条关键异常。\n"
                "2. 复杂功能点（多状态/多角色/多输入组合）完整展开分支，不设上限；简单功能点 1~2 条。\n"
                "3. 用例总条数 = 各功能点所需之和，自然涌现；不设、不凑任何总数目标。\n\n"
                "**范围硬约束（最高优先级）**：\n"
                "- 需求文档与确认结论均未提及的场景，不得进入用例正文；\n"
                "- 认为有高风险缺口时，写入文末「【建议补充·无需求依据】」区，用 '- [补充建议] ' 开头"
                "的列表逐条简述（不用用例编号格式），供人工取舍；无则省略该区。\n"
            ),
            'quick': (
                f"【生成指令 - 快速模式（冒烟级覆盖）】\n"
                f"1. 先输出【功能点清单】：列出全部功能点（F1、F2… 编号，禁止纯数字编号），不得遗漏主要功能。\n"
                f"2. 每个功能点只生成 1 条最高风险/最核心的用例（Happy Path 或最关键异常，取价值更高者），"
                f"标题末尾标注所属 F 编号。\n"
                f"3. 范围硬约束：需求与确认结论未提及的场景不得进入正文；高风险缺口写入文末"
                f"「【建议补充·无需求依据】」区（'- [补充建议] ' 列表格式，不用用例编号格式）。\n"
            ),
            'standard': (
                f"【生成指令 - 标准模式】\n"
                f"1. 先输出【功能点清单】：按需求文档结构逐章核对列出全部功能点（F1、F2… 编号，禁止纯数字编号），防止遗漏。\n"
                f"2. 每个功能点：1 条正常场景 + 1 条关键异常/边界场景；复杂功能点可扩展至 2 正常 + 2 异常，"
                f"标题末尾标注所属 F 编号。\n"
                f"3. 范围硬约束：需求与确认结论未提及的场景不得进入正文；高风险缺口写入文末"
                f"「【建议补充·无需求依据】」区（'- [补充建议] ' 列表格式，不用用例编号格式）。\n"
            ),
            'comprehensive': (
                f"【生成指令 - 全面模式】\n"
                f"0. 先输出【功能点清单】：按需求文档结构逐章核对列出全部功能点（F1、F2… 编号，禁止纯数字编号），"
                f"每条用例标题末尾标注所属 F 编号；需求与确认结论未提及的场景同样不得进入正文，"
                f"高风险缺口写入文末「【建议补充·无需求依据】」区（'- [补充建议] ' 列表格式）。\n"
                f"1. **数量原则（去冗余，不堆量）**：按需求实际复杂度定档生成，覆盖所有功能点、异常场景与边界条件，"
                f"但严禁为凑数量生成同质化冗余用例。多参数/多条件场景必须采用两两组合（Pairwise）策略："
                f"对 N 个因子各取关键取值做正交组合，用最少组合数达成关键路径 100% 覆盖，不得对每个字段做全排列式拆分。\n"
                f"2. **深度遍历策略**：\n"
                f"   - 按文档结构逐章节分析，不要遗漏末尾功能点。\n"
                f"   - 每个功能点：1 个正常场景 + 必要的异常/边界场景；'必要'以等价类划分判定，同类同质输入取代表性用例。\n"
                f"3. **同类归并原则（取消滥拆）**：相同等价类下的同质化输入合并为一条代表性用例"
                f"（如多个整型输入框的边界可合并为一条'输入框边界校验'）。\n"
                f"   - ⚠️ 豁免：若需求文档明确把'逐字段/逐边界独立举证'作为验收标准（如金融合规、医疗监管），则该字段仍须独立设计用例，不得合并。\n"
                f"4. **单因子异常剪枝**：异常用例每次仅暴露一个参数异常，避免多负向因子叠加被程序 Fail-fast 拦截形成无区分度的死用例。\n"
                f"   - ⚠️ 豁免：交易/库存类的并发、幂等、弱网叠加等复杂业务场景，确需多因子叠加暴露组合缺陷时允许叠加，"
                f"但须在用例 notes 中说明叠加理由与预期失败点。\n"
                f"5. **场景扩展库**：\n"
                f"   - 数据完整性（必填项、默认值、数据类型）\n"
                f"   - 业务逻辑约束（状态流转、权限控制、重复操作）\n"
                f"   - 外部接口异常（超时、断网、返回错误）\n"
                f"   - UI交互体验（提示文案、跳转逻辑、防误触）\n"
                f"6. **🚫 标题与范围硬约束（最高优先级，违反即判无效）**：\n"
                f"   - 每条用例标题必须只描述【一个验证点】，只能包含单一主语动作（如'分享按钮点击后弹出分享面板'）。\n"
                f"   - **严禁用'且''同时''后'把多个独立验证点串成一条**，例如禁止：'点击分享按钮后编辑框消失且分享图片中贴纸旋转/缩放/拖拽状态正确'。\n"
                f"   - 正确拆法：'分享按钮点击后编辑框正确收起'（一条）；'分享图片正确包含当前贴纸的旋转状态'（一条）；'分享图片正确包含贴纸缩放状态'（一条）。\n"
                f"   - 一条用例的【前置条件】与【步骤】只服务于该单一验证点，不得罗列一组并列的属性状态。\n"
                f"   - 若一个功能点存在 N 个可独立验证的状态/属性，必须拆成 N 条并列用例，不得用'且'合并成 1 条。\n"
                f"7. **Pairwise 输出示例（须照此粒度）**：\n"
                f"   - 假设因子 A={{开关开,开关关}}，因子 B={{权限有,权限无}}，则仅生成 2 条正交用例：\n"
                f"       · 用例1：开关=开 且 权限=有时，分享功能正常可用\n"
                f"       · 用例2：开关=关 且 权限=无时，分享入口置灰不可点\n"
                f"   - 不要为 A 的 2 值 × B 的 2 值 生成 4 条全排列；更不要为 A×B×C×D 做全排列。\n"
                f"   - 当某因子明显不影响被测功能时（如'背景颜色'不影响'分享按钮是否可点'），直接剔除该因子，不纳入组合。\n"
                f"8. **自检门槛（生成后逐条检查）**：任一用例标题若含'且/同时/后'连接了 ≥2 个状态，或步骤里并列罗列 ≥3 个待验证属性，"
                f"必须立即拆分成多条单点用例再输出；未完成拆分前不要交付。\n"
            ),
        }
        
        base = instructions.get(mode, instructions['smart'])
        return base + (
            "\n**视觉细节收敛（所有模式均须遵守）**：\n"
            "图片素材/图标尺寸、像素级色值比对、动画参数等纯视觉细节不是功能测试重点，页面展示正常、无白屏/破图/资源缺失即可；"
            "不要生成像素尺寸边界、取色比对类用例，视觉相关项合并为一条「页面与资源展示正常」用例"
            "（需求明确把尺寸/色值作为功能验收标准的除外）。\n"
            "性能/大数据量/多机型兼容性类用例同样须以需求明确指标或 C 端高频核心页面为依据，需求未提及时不要编造。\n"
            "并发/幂等/超卖类业务健壮性用例（重复提交、库存争抢、同时下单等）不受上述限制，交易/库存模块应照常设计。\n"
        )

    @staticmethod
    def _build_abnormal_scene_section(task: 'TestCaseGenerationTask') -> str:
        """从该版本最近的覆盖率报告读取异常场景统计，按生成模式构建注入段落。

        仅当存在成功报告且确有高频异常场景时才返回非空，否则返回空串（简单需求/首次生成不受影响）。
        受限模式（smart/quick/standard）→ 易漏点提示，不改变用例总数目标；
        comprehensive → 强制逐项覆盖。
        """
        if not task.version_id:
            return ''
        try:
            from apps.zentao.models import CoverageReport
        except Exception:
            return ''
        try:
            report = (
                CoverageReport.objects.filter(
                    version_id=task.version_id, status='success'
                )
                .order_by('-created_at')
                .first()
            )
        except Exception:
            return ''
        if not report:
            return ''
        scenes = ((report.detail or {}).get('abnormal_scenes')) or []
        if not isinstance(scenes, list):
            scenes = []
        scenes = scenes[:5]
        if not scenes:
            return ''

        lines = []
        for sc in scenes:
            if not isinstance(sc, dict):
                continue
            name = str(sc.get('type') or '').strip()
            if not name:
                continue
            cnt = sc.get('count') or 0
            examples = sc.get('examples') or []
            ex_text = '；'.join(str(e) for e in examples[:2] if e)
            line = f'   - {name}（历史未覆盖 {cnt} 次'
            if ex_text:
                line += f'，如：{ex_text}'
            line += '）'
            lines.append(line)
        if not lines:
            return ''

        mode = task.generation_mode or 'smart'
        if mode == 'comprehensive':
            header = (
                '\n\n【异常场景强制覆盖 - 来自历史缺陷统计】\n'
                '该版本历史缺陷中，以下异常场景类型高频未覆盖，'
                '请对需求涉及的每个相关功能点，逐项强制设计对应场景用例：\n'
            )
        else:
            header = (
                '\n\n【异常场景易漏点提示 - 来自历史缺陷统计】\n'
                '该版本历史缺陷中，以下异常场景类型高频未覆盖。'
                '请仅在需求涉及相关功能时，对最相关的场景各补充 1 条用例，'
                '不要因此增加用例总数目标：\n'
            )
        return header + '\n'.join(lines) + '\n'

    @staticmethod
    def _build_confirmed_answers_context(task: 'TestCaseGenerationTask') -> str:
        """
        从 task.confirmed_answers（JSON字符串）构建「需求拆解确认结论」上下文段，
        注入到用例生成提示词中，让 AI 基于已确认的业务决策生成更精准的用例。
        """
        raw = (task.confirmed_answers or '').strip()
        if not raw:
            return ''
        try:
            import json
            items = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return ''
        if not isinstance(items, list) or not items:
            return ''
        lines = [
            '【需求拆解阶段确认结论】',
            '（以下为用户在需求拆解/精炼环节对不确定项的确认回答，生成测试用例时必须严格遵循）',
            '',
        ]
        for i, item in enumerate(items, 1):
            q = item.get('question', '').strip()
            a = item.get('answer', '').strip()
            if q:
                lines.append(f'{i}. **问题**：{q}')
                lines.append(f'   **确认**：{a or "（采纳AI推测）"}')
                lines.append('')
        return '\n'.join(lines)

    @staticmethod
    def _build_defect_review_section(task: 'TestCaseGenerationTask') -> str:
        """构建「历史缺陷复盘测试点」注入段（方案 A：任务级显式开关）。

        ⚠️ 隔离设计（2026-10-22 与用户确认）：
          1. 只有 task.defect_review 非空才注入 —— 不选则返回空串，
             既有任务行为完全不变，避免"一次复盘污染以后所有生成"。
          2. 即使关联了，也按**本次需求文本**二次筛选（功能域 + 变更意图），
             防止"该模块历史 bug 多"就生成一堆与本次改动无关的用例。
          3. **严格相关性闸门**：需求与该产品历史缺陷体系毫无关联（如"仅调整后端
             日志格式"）时直接不注入，宁可不注入也不注入无关内容。判断逻辑见
             `defect_review.assess_defect_relevance(mode='strict')`。
          4. 测试点只存在于复盘报告里，不写入 ProjectKnowledge，不会被 RAG 全局召回。

        必须在同步上下文（views.py 预取段）调用，避免 async 内懒加载 ORM。
        """
        review = getattr(task, 'defect_review', None)
        if not review:
            return ''
        try:
            from apps.zentao.defect_review import (
                assess_defect_relevance,
                build_testpoint_prompt_block_with_meta,
                detect_change_intent,
                scope_by_relevance,
            )

            tps = list(review.testpoints_json or [])
            if not tps:
                _save_defect_review_audit(task, review, {
                    'reason': '复盘报告没有测试点', 'mode': 'strict',
                    'matched_domains': [], 'matched_scenes': [], 'irrelevant_hits': [],
                }, {
                    'injected': False, 'items': [], 'used_count': 0,
                    'candidate_count': 0, 'detail_level': '', 'prompt_chars': 0,
                })
                return ''
            # 优先用用户勾选的测试点；未勾选则用全部
            selected = [tp for tp in tps if tp.get('selected')]
            pool = selected or tps

            requirement_text = task.requirement_text or ''
            intent = detect_change_intent(requirement_text)

            # ⭐ 相关性闸门（严格模式，2026-10-22 与用户确认）：
            # 需求与历史缺陷体系无任何关联时不注入。必须用**全量**测试点判断，
            # 不能用已勾选收窄后的 pool，否则推荐结果会因勾选而失真。
            relevance = assess_defect_relevance(requirement_text, tps, mode='strict')
            if not relevance['relevant']:
                logger.info(
                    '[DEFECT-TP] 严格模式未注入 task=%s review=%s 原因：%s',
                    task.task_id, review.id, relevance['reason'],
                )
                _save_defect_review_audit(task, review, relevance, {
                    'injected': False,
                    'items': [],
                    'used_count': 0,
                    'candidate_count': 0,
                    'detail_level': '',
                    'prompt_chars': 0,
                })
                return ''
            domains = relevance['matched_domains']

            detail_level = (task.defect_review_detail_level or '').strip()
            if detail_level not in ('brief', 'standard', 'full'):
                # 未显式指定：小改动用精简档省预算，其余用标准档
                detail_level = 'brief' if intent.get('scale') == 'small' else 'standard'

            # ⭐ 相关性收窄必须与预览接口共用同一实现，否则会出现
            # "预览 1247 字符、真实注入 467 字符"的黑盒落差。
            scoped_pool, max_points = scope_by_relevance(pool, relevance, 20)

            # 用 _with_meta 版本取回「实际进入 prompt 的条目」，落库供审计
            block, block_meta = build_testpoint_prompt_block_with_meta(
                scoped_pool,
                domains=domains,
                max_points=max_points,
                detail_level=detail_level,
                requirement_text=requirement_text,
            )
            if not block:
                _save_defect_review_audit(task, review, relevance, {
                    'injected': False,
                    'items': [],
                    'used_count': 0,
                    'candidate_count': len(scoped_pool),
                    'detail_level': detail_level,
                    'prompt_chars': 0,
                })
                return ''
            items = block_meta.get('items') or []
            logger.info(
                '[DEFECT-TP] 注入历史测试点 task=%s review=%s tps=%d domains=%s detail=%s chars=%d 条数=%d 依据：%s',
                task.task_id, review.id, len(pool), domains, detail_level, len(block),
                len(items), relevance['reason'],
            )
            _save_defect_review_audit(task, review, relevance, {
                'injected': True,
                'items': items,
                'used_count': len(items),
                'candidate_count': len(scoped_pool),
                'detail_level': detail_level,
                'prompt_chars': len(block),
            })
            return block
        except Exception as exc:
            # 注入失败不能阻断生成主流程
            logger.warning('[DEFECT-TP] 构建历史测试点注入段失败 task=%s: %s',
                           getattr(task, 'task_id', '?'), exc)
            return ''

    @staticmethod
    def _build_human_feedback_context(task: 'TestCaseGenerationTask') -> str:
        """
        从 task.human_feedback（评审确认卡片）解析出「已真正填写」的人工确认项，
        格式化为可在 writer/改进 prompt 中注入的上下文段。

        只包含「确认回复」非空（即非"(未填写)"）的项，避免把待确认的空项误当已确认结论。
        兼容两种历史分隔格式：换行分隔（\n\n 以【确认项 开头）与单行内嵌。
        """
        import re as _re
        raw = (task.human_feedback or '').strip()
        if not raw:
            return ''

        blocks = _re.split(r'\n\n(?=【确认项)', raw)
        answered = []
        for b in blocks:
            b = b.strip()
            if not b:
                continue
            m = _re.search(r'确认回复[：:]\s*(.+)', b, _re.DOTALL)
            if not m:
                continue
            reply = m.group(1).strip()
            if not reply or reply == '(未填写)':
                continue
            q = _re.search(r'不确定需求[：:]\s*(.+?)(?:\n确认回复|\Z)', b, _re.DOTALL)
            question = q.group(1).strip() if q else ''
            answered.append((question, reply))

        if not answered:
            return ''

        lines = ['【人工已确认的事项（按确认回复优先）】']
        lines.append('以下为人工在评审确认卡片中已明确填写回复的事项，生成用例时：')
        lines.append('  - 对确认回复表明"不存在/无此功能/不显示/未实现"的项，**禁止**再设计任何相关用例或步骤；')
        lines.append('  - 对确认了具体边界值 / 交互细节 / 新行为的项，**必须**将其固化为用例并围绕其边界补充分支；')
        lines.append('  - 不得因为某项"已确认"就跳过它对应的边界用例。')
        lines.append('')
        for i, (q, a) in enumerate(answered, 1):
            lines.append(f'{i}. **不确定需求**：{q or "（未记录问题原文）"}')
            lines.append(f'   **确认回复**：{a}')
            lines.append('')
        return '\n'.join(lines)

    @staticmethod
    async def generate_test_cases(task: TestCaseGenerationTask) -> str:
        """生成测试用例"""
        # 以下上下文均在 views.py 的同步预取段构建完成并挂到 task 上；
        # async 内只读缓存属性，杜绝 SynchronousOnlyOperation（根治 BUG-01 / TASK_9E7FAF26）
        writer_prompt = getattr(task, '_pre_writer_prompt', '')

        # 注入项目知识库上下文
        knowledge_context = getattr(task, '_pre_fetched_knowledge_context', '')
        knowledge_section = f"{knowledge_context}\n" if knowledge_context else ""

        # 注入需求拆解确认结论上下文（仅读 confirmed_answers JSON 字段，无 ORM）
        confirmed_section = AIModelService._build_confirmed_answers_context(task)
        confirmed_block = f"{confirmed_section}\n" if confirmed_section else ""

        # 根据生成模式构建不同的指令（仅读 generation_mode，无 ORM）
        mode_instructions = AIModelService._build_generation_instructions(task)

        # 异常场景类型统计注入（来自该版本覆盖率报告，按生成模式条件化措辞）
        abnormal_scene_section = getattr(task, '_pre_abnormal_scene', '')

        # 历史缺陷复盘测试点注入（方案 A：仅当本次任务显式关联了复盘报告才有内容）
        # 位置：知识库之后、异常场景之前——先给"历史坑"，但不抢需求文档的主体地位
        defect_tp_section = getattr(task, '_pre_defect_testpoints', '')
        defect_tp_block = f"{defect_tp_section}\n\n" if defect_tp_section else ""

        # 构建用户提示
        user_message = (
            f"请深入分析以下需求文档，并设计测试用例。\n\n"
            f"{knowledge_section}"
            f"{confirmed_block}"
            f"{defect_tp_block}"
            f"{mode_instructions}\n"
            f"{abnormal_scene_section}"
            f"5. **⚠️ 输出顺序要求（必须严格执行）**：\n"
            f"   - **必须按用例编号从小到大的顺序输出**（如：001, 002, 003...或LOGIN_001, LOGIN_002, LOGIN_003...）\n"
            f"   - **绝对不能跳号、重复或乱序输出**\n"
            f"   - **编号必须连续，中间不能有遗漏**\n"
            f"   - **所有用例必须一次性完整输出，不能中断**\n\n"
            f"【需求文档内容】\n{task.requirement_text}"
        )

        messages = [
            {"role": "system", "content": writer_prompt},
            {"role": "user", "content": user_message}
        ]

        # 所有支持的模型都使用兼容OpenAI的接口
        # 使用配置的max_tokens，不硬编码限制
        response = await AIModelService.call_openai_compatible_api(
            getattr(task, '_pre_writer_model', task.writer_model_config),
            messages
            # 不再硬编码max_tokens，使用配置文件中的值（如32000）
        )

        return response['choices'][0]['message']['content']
    
    @staticmethod
    async def review_test_cases(task: TestCaseGenerationTask, test_cases: str) -> str:
        """评审测试用例"""
        try:
            # 评审提示词在 views.py 同步预取段已构建（_pre_reviewer_prompt），避免 async 内 ORM
            reviewer_prompt = getattr(task, '_pre_reviewer_prompt', task.reviewer_prompt_config.content if task.reviewer_prompt_config else '')

            # 增强的评审指令
            user_message = (
                f"请对以下生成的测试用例进行严格的专家级评审。\n\n"
                f"【评审重点】\n"
                f"1. **覆盖率漏洞**：请仔细比对用例集是否覆盖了常见的异常场景（如断网、超时、数据冲突）和边界条件。\n"
                f"2. **逻辑严密性**：检查预期结果是否具体、可验证（例如'提示错误'是不够的，需说明具体错误码或文案）。\n"
                f"3. **冗余检查**：指出是否有重复或无效的用例。\n"
                f"4. **不确定项识别（⚠️重要）**：评审过程中，如果遇到需求文档未明确说明、或你无法根据现有信息做出确定判断的问题，\n"
                f"   必须在报告中用以下格式标记为不确定项，交由人工确认：\n"
                f"   - ⚠️ 待确认：[无法确定的具体问题，用问句形式简洁描述]\n"
                f"   例如：⚠️ 待确认：截屏保存到相册是否需要用户授权弹窗？需求中未提及\n"
                f"   例如：⚠️ 待确认：用户评论的字数上限是500还是1000？原有用例与需求描述不一致\n"
                f"   **【禁止把标准 UI 组件行为标记为待确认】**：仅当存在两种及以上【产品意义上不同、且会直接影响测试用例设计】的理解时，才作为不确定项提出。\n"
                f"   下列【标准控件】的默认交互方式不算'需求未明确说明的不确定项'，其未写明的细节按行业惯例默认，禁止据此生成 ⚠️ 待确认：\n"
                f"   ① 关闭弹窗/点遮罩外区域/关闭按钮（位置样式、X 是否关闭按钮、空白判定范围均按行业惯例默认）；\n"
                f"   ② 滚动选择器/列表/日历：如需求'默认选中当前展示项 + 上下滚动切换 + 往前最多 N 年/不展示未来'是标准滚轮选择器——举例展示的几个选项只是当前上下文快照，\n"
                f"   不得追问'初始只展示最近几项还是完整 N 年列表'（'往前最多 N 年'是滚动上边界，非初始展示范围），'滚动切换'已完整描述选中方式，不得追问'滚动自动选中还是需点击'；\n"
                f"   ③ 开关、Tab、下拉、分页、默认排序、空状态文案等通用控件，未写明的细节按行业惯例默认。\n"
                f"   ④ 状态重置类：原文写明'每次进入/每次打开都默认展示 X'等带全称量词（每次/所有/一律）的默认行为时，重置语义已被【每次】完整定义——\n"
                f"   无论切 Tab、返回还是刷新，重新进入一律重置为默认值 X，'保持上次选择还是重置'不构成两种产品口径，不得标记为待确认。\n"
                f"   边界约束（'最多往前 N 年''不展示未来'）是可选范围上下限，不是需澄清的歧义点。\n\n"
                f"【待评审用例】\n{test_cases}\n\n"
                f"【输出格式要求】\n"
                f"1. 先输出完整的评审报告（含评分、问题列表、改进建议），\n"
                f"   报告中的不确定项已在对应位置用 ⚠️ 标记。\n"
                f"2. 在报告末尾，用以下格式汇总所有不确定项（不要遗漏！）：\n\n"
                f"## ⚠️ 待人工确认项清单\n"
                f"- ⚠️ 待确认：[问题1简述]\n"
                f"- ⚠️ 待确认：[问题2简述]\n"
                f"...\n\n"
                f"**如果没有不确定项，请输出：## ⚠️ 待人工确认项清单\n无（所有评审点均可确定）**\n"
                f"**重要**：输出格式要求紧凑，不要在段落之间添加多余的空行，每个问题点之间用单空行分隔即可，用例展示仍为markdown形式。"
            )

            messages = [
                {"role": "system", "content": reviewer_prompt},
                {"role": "user", "content": user_message}
            ]

            # 所有支持的模型都使用兼容OpenAI的接口
            response = await AIModelService.call_openai_compatible_api(getattr(task, '_pre_reviewer_model', task.reviewer_model_config), messages)

            return response['choices'][0]['message']['content']
        except Exception as e:
            logger.error(f"评审测试用例时出错: {e}")
            # 返回一个默认的评审结果
            return f"评审过程中出现错误: {str(e)}\n\n建议：测试用例结构完整，可以使用。"

    @staticmethod
    def append_review_history(task, feedback: str) -> None:
        """把一轮评审反馈追加到 task.generation_log（JSON 数组），供后续生成综合参考。"""
        import json as _json
        history = []
        try:
            history = _json.loads(task.generation_log or '[]') if task.generation_log else []
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
        history.append({
            'time': str(timezone.now()),
            'feedback': feedback,
        })
        task.generation_log = _json.dumps(history, ensure_ascii=False)

    async def generate_test_cases_stream(
        task: TestCaseGenerationTask,
        callback=None
    ) -> str:
        """
        流式生成测试用例

        Args:
            task: 生成任务对象
            callback: 可选的回调函数，每收到一个chunk就调用，用于实时保存到数据库

        Returns:
            str: 完整的测试用例内容
        """
        # 以下上下文均在 views.py 的同步预取段构建完成并挂到 task 上；
        # async 内只读缓存属性，杜绝 SynchronousOnlyOperation（根治 BUG-01 / TASK_9E7FAF26）
        writer_prompt = getattr(task, '_pre_writer_prompt', '')

        # 注入项目知识库上下文
        knowledge_context = getattr(task, '_pre_fetched_knowledge_context', '')
        knowledge_section = f"{knowledge_context}\n" if knowledge_context else ""

        # 注入需求拆解确认结论上下文（仅读 confirmed_answers JSON 字段，无 ORM）
        confirmed_section = AIModelService._build_confirmed_answers_context(task)
        confirmed_block = f"{confirmed_section}\n" if confirmed_section else ""

        # 根据生成模式构建不同的指令（仅读 generation_mode，无 ORM）
        mode_instructions = AIModelService._build_generation_instructions(task)

        # 异常场景类型统计注入（来自该版本覆盖率报告，按生成模式条件化措辞）
        abnormal_scene_section = getattr(task, '_pre_abnormal_scene', '')

        # 历史缺陷复盘测试点注入（方案 A：仅当本次任务显式关联了复盘报告才有内容）
        # 位置：知识库之后、异常场景之前——先给"历史坑"，但不抢需求文档的主体地位
        defect_tp_section = getattr(task, '_pre_defect_testpoints', '')
        defect_tp_block = f"{defect_tp_section}\n\n" if defect_tp_section else ""

        # 构建用户提示
        user_message = (
            f"请深入分析以下需求文档，并设计测试用例。\n\n"
            f"{knowledge_section}"
            f"{confirmed_block}"
            f"{defect_tp_block}"
            f"{mode_instructions}\n"
            f"{abnormal_scene_section}"
            f"5. **⚠️ 输出顺序要求（必须严格执行）**：\n"
            f"   - **必须按用例编号从小到大的顺序输出**（如：001, 002, 003...或LOGIN_001, LOGIN_002, LOGIN_003...）\n"
            f"   - **绝对不能跳号、重复或乱序输出**\n"
            f"   - **编号必须连续，中间不能有遗漏**\n"
            f"   - **所有用例必须一次性完整输出，不能中断**\n\n"
            f"【需求文档内容】\n{task.requirement_text}"
        )

        messages = [
            {"role": "system", "content": writer_prompt},
            {"role": "user", "content": user_message}
        ]

        # 流式调用API，确保正确关闭生成器
        # 使用配置的max_tokens，不硬编码限制
        # comprehensive 模式涉及 Pairwise/归并等确定性策略，强制 temperature=0 减少输出飘移，
        # 保证同需求两次生成结构一致、可对比（其他模式沿用 config.temperature 默认 0.7）
        gen_temperature = 0.0 if (task.generation_mode or 'smart') == 'comprehensive' else None
        generator = AIModelService.call_openai_compatible_api_stream(
            getattr(task, '_pre_writer_model', task.writer_model_config),
            messages,
            callback=callback,
            temperature=gen_temperature,
            # 不再硬编码max_tokens，使用配置文件中的值（如32000）
        )

        full_content = ""
        chunk_count = 0
        try:
            async for chunk in generator:
                full_content += chunk
                chunk_count += 1
        except Exception as e:
            logger.error(f"流式生成测试用例时出错: {e}")
            raise
        finally:
            # 确保生成器被正确关闭
            try:
                await generator.aclose()
            except Exception as close_error:
                logger.warning(f"关闭generator时出错: {close_error}")

        logger.info(f"流式生成完成: 总chunk数={chunk_count}, 总字符数={len(full_content)}")

        # 统计生成的用例数量
        case_count = full_content.count('TC-') + full_content.count('TEST-') + full_content.count('测试用例')
        logger.info(f"生成用例统计: 约检测到{case_count}个用例编号标记")

        # comprehensive 模式：生成后确定性去冗余（方案2 工程化兜底，收敛组合爆炸）
        if (task.generation_mode or 'smart') == 'comprehensive':
            try:
                from apps.requirement_analysis.case_dedup import dedupe_comprehensive
                deduped, raw_n, keep_n, rm_n = dedupe_comprehensive(full_content)
                full_content = deduped
                logger.info(f"comprehensive 去冗余: 原始 {raw_n} 条 -> 保留 {keep_n} 条（删除 {rm_n} 条同义反复/重复）")
            except Exception as dedup_err:
                logger.error(f"comprehensive 去冗余后处理失败，保留原始输出: {dedup_err}")

        return full_content

    @staticmethod
    async def review_test_cases_stream(
        task: TestCaseGenerationTask,
        test_cases: str,
        callback=None
    ) -> str:
        """
        流式评审测试用例

        Args:
            task: 生成任务对象
            test_cases: 待评审的测试用例
            callback: 可选的回调函数，每收到一个chunk就调用

        Returns:
            str: 完整的评审反馈
        """
        # 评审提示词在 views.py 同步预取段已构建（_pre_reviewer_prompt），避免 async 内 ORM
        reviewer_prompt = getattr(task, '_pre_reviewer_prompt', task.reviewer_prompt_config.content if task.reviewer_prompt_config else '')

        # 增强的评审指令
        user_message = (
            f"请对以下生成的测试用例进行严格的专家级评审。\n\n"
            f"【评审重点】\n"
            f"1. **覆盖率漏洞**：请仔细比对用例集是否覆盖了常见的异常场景（如断网、超时、数据冲突）和边界条件。\n"
            f"2. **逻辑严密性**：检查预期结果是否具体、可验证（例如'提示错误'是不够的，需说明具体错误码或文案）。\n"
            f"3. **冗余检查**：指出是否有重复或无效的用例。\n"
            f"4. **不确定项识别（⚠️重要）**：评审过程中，如果遇到需求文档未明确说明、或你无法根据现有信息做出确定判断的问题，\n"
            f"   必须在报告中用以下格式标记为不确定项，交由人工确认：\n"
            f"   - ⚠️ 待确认：[无法确定的具体问题，用问句形式简洁描述]\n"
            f"   例如：⚠️ 待确认：截屏保存到相册是否需要用户授权弹窗？需求中未提及\n"
            f"   例如：⚠️ 待确认：用户评论的字数上限是500还是1000？原有用例与需求描述不一致\n"
            f"   **【禁止把标准 UI 组件行为标记为待确认】**：仅当存在两种及以上【产品意义上不同、且会直接影响测试用例设计】的理解时，才作为不确定项提出。\n"
            f"   下列【标准控件】的默认交互方式不算'需求未明确说明的不确定项'，其未写明的细节按行业惯例默认，禁止据此生成 ⚠️ 待确认：\n"
            f"   ① 关闭弹窗/点遮罩外区域/关闭按钮（位置样式、X 是否关闭按钮、空白判定范围均按行业惯例默认）；\n"
            f"   ② 滚动选择器/列表/日历：如需求'默认选中当前展示项 + 上下滚动切换 + 往前最多 N 年/不展示未来'是标准滚轮选择器——举例展示的几个选项只是当前上下文快照，\n"
            f"   不得追问'初始只展示最近几项还是完整 N 年列表'（'往前最多 N 年'是滚动上边界，非初始展示范围），'滚动切换'已完整描述选中方式，不得追问'滚动自动选中还是需点击'；\n"
            f"   ③ 开关、Tab、下拉、分页、默认排序、空状态文案等通用控件，未写明的细节按行业惯例默认。\n"
            f"   ④ 状态重置类：原文写明'每次进入/每次打开都默认展示 X'等带全称量词（每次/所有/一律）的默认行为时，重置语义已被【每次】完整定义——\n"
            f"   无论切 Tab、返回还是刷新，重新进入一律重置为默认值 X，'保持上次选择还是重置'不构成两种产品口径，不得标记为待确认。\n"
            f"   边界约束（'最多往前 N 年''不展示未来'）是可选范围上下限，不是需澄清的歧义点。\n\n"
            f"【待评审用例】\n{test_cases}\n\n"
            f"【输出格式要求】\n"
            f"1. 先输出完整的评审报告（含评分、问题列表、改进建议），\n"
            f"   报告中的不确定项已在对应位置用 ⚠️ 标记。\n"
            f"2. 在报告末尾，用以下格式汇总所有不确定项（不要遗漏！）：\n\n"
            f"## ⚠️ 待人工确认项清单\n"
            f"- ⚠️ 待确认：[问题1简述]\n"
            f"- ⚠️ 待确认：[问题2简述]\n"
            f"...\n\n"
            f"**如果没有不确定项，请输出：## ⚠️ 待人工确认项清单\n无（所有评审点均可确定）**\n"
            f"**重要**：输出格式要求紧凑，不要在段落之间添加多余的空行，每个问题点之间用单空行分隔即可，用例展示仍为markdown形式。"
        )

        messages = [
            {"role": "system", "content": reviewer_prompt},
            {"role": "user", "content": user_message}
        ]

        # 流式调用API，确保正确关闭生成器
        generator = AIModelService.call_openai_compatible_api_stream(
            getattr(task, '_pre_reviewer_model', task.reviewer_model_config),
            messages,
            callback=callback
        )

        full_content = ""
        chunk_count = 0
        try:
            async for chunk in generator:
                full_content += chunk
                chunk_count += 1
        except Exception as e:
            logger.error(f"流式评审测试用例时出错: {e}")
            return f"评审过程中出现错误: {str(e)}\n\n建议：测试用例结构完整，可以使用。"
        finally:
            # 确保生成器被正确关闭
            try:
                await generator.aclose()
            except Exception as close_error:
                logger.warning(f"关闭generator时出错: {close_error}")

        logger.info(f"流式评审完成: 总chunk数={chunk_count}, 总字符数={len(full_content)}")
        return full_content

    @staticmethod
    async def revise_test_cases_based_on_review(
        task: TestCaseGenerationTask,
        original_test_cases: str,
        review_feedback: str,
        callback=None,
        human_feedback: str = None
    ) -> str:
        """
        根据评审意见改进测试用例

        Args:
            task: 生成任务对象
            original_test_cases: 原始生成的测试用例
            review_feedback: AI评审意见
            callback: 可选的回调函数，每收到一个chunk就调用
            human_feedback: 人工对评审中不确定需求的回复/确认

        Returns:
            str: 改进后的测试用例
        """
        # 提示词在 views.py 同步预取段已构建（_pre_writer_prompt），避免 async 内 ORM
        writer_prompt = getattr(task, '_pre_writer_prompt', task.writer_prompt_config.content if task.writer_prompt_config else '')

        # 构建改进指令：优先用外部传入的 human_feedback；未传入时回退读取 task 上已保存的确认项
        # （defect D 修复：首次自动流水线未传 human_feedback，导致 writer 拿不到人工确认）
        if human_feedback and human_feedback.strip():
            human_feedback_block = (
                f"【人工确认回复】\n{human_feedback.strip()}\n\n"
                f"⚠️ 以上是人工对评审中不确定需求的确认/补充说明。请务必据此调整测试用例的预期结果和场景设计，"
                f"人工确认的信息优先级最高。\n\n"
            )
        else:
            _confirmed_block = AIModelService._build_human_feedback_context(task)
            human_feedback_block = (
                f"{_confirmed_block}\n\n" if _confirmed_block else ""
            )

        user_message = (
            f"## 任务：基于评审意见和人工确认，逐条改进测试用例\n\n"
            f"你是一位高级测试工程师。请严格根据下面的【评审意见】和【人工确认回复】，"
            f"逐条对照处理，生成一份**修正后的最终版测试用例**。\n\n"
            f"## 核心原则（优先级从高到低）\n"
            f"1. **人工确认 > 评审意见 > 原始用例 > 你的猜测**\n"
            f"2. **评审明确标记为「冗余/重复」的用例 → 必须删除，不要保留两份**\n"
            f"3. **评审标记为「内容被错误重复/分割」的用例 → 必须合并为完整的一条**\n"
            f"4. **评审标记为「缺失」的场景 → 必须补充（但仅限与现有功能点直接相关的）**\n"
            f"5. **评审标记为「修正」的步骤/预期 → 必须按建议修改**\n\n"
            f"## 工作步骤（必须按顺序执行）\n"
            f"第一步：通读【评审意见】，列出所有被明确指出的问题（冗余/缺失/错误/修正）。\n"
            f"第二步：对每个问题，给出你的处理决策（删除/合并/补充/修正）。\n"
            f"第三步：基于上述决策，输出修正后的最终版用例。\n\n"
            f"## 原始测试用例\n{original_test_cases}\n\n"
            f"## 评审意见\n{review_feedback}\n\n"
            f"{human_feedback_block}"
            f"## 格式要求\n"
            f"1. 最终版用例按用例编号从小到大的顺序输出\n"
            f"2. 编号必须连续，不能跳号、重复或乱序\n"
            f"3. **新增/修改的用例用 Markdown 表格格式输出**\n"
            f"4. 新增用例编号按原有规则继续编号（如原最后一个 TC-003，新增 TC-004）\n"
            f"5. **必须输出完整的最终版用例（不要因为篇幅省略任何一条）**\n"
            f"6. **不要输出第一步/第二步的分析过程，直接输出第三步的最终用例表格**\n"
        )

        messages = [
            {"role": "system", "content": writer_prompt},
            {"role": "user", "content": user_message}
        ]

        # 流式调用API，确保正确关闭生成器
        # 使用配置的max_tokens，不硬编码限制
        # comprehensive 模式涉及 Pairwise/归并等确定性策略，强制 temperature=0 减少输出飘移，
        # 保证同需求两次生成结构一致、可对比（其他模式沿用 config.temperature 默认 0.7）
        gen_temperature = 0.0 if (task.generation_mode or 'smart') == 'comprehensive' else None
        generator = AIModelService.call_openai_compatible_api_stream(
            getattr(task, '_pre_writer_model', task.writer_model_config),
            messages,
            callback=callback,
            temperature=gen_temperature,
            # 不再硬编码max_tokens，使用配置文件中的值（如32000）
        )

        full_content = ""
        chunk_count = 0
        try:
            async for chunk in generator:
                full_content += chunk
                chunk_count += 1
        except Exception as e:
            logger.error(f"根据评审意见改进测试用例时出错: {e}")
            # 改进失败时返回原始用例
            return original_test_cases
        finally:
            # 确保生成器被正确关闭
            try:
                await generator.aclose()
            except Exception as close_error:
                logger.warning(f"关闭generator时出错: {close_error}")

        logger.info(f"流式改进完成: 总chunk数={chunk_count}, 总字符数={len(full_content)}")

        # 统计改进后的用例数量
        case_count = full_content.count('TC-') + full_content.count('**TC-') + full_content.count('测试用例')
        logger.info(f"改进用例统计: 约检测到{case_count}个用例编号标记")

        return full_content

    @staticmethod
    def sort_test_cases_by_id(test_cases_content: str) -> str:
        """
        按照测试用例编号排序测试用例内容

        Args:
            test_cases_content: 测试用例内容（字符串）

        Returns:
            str: 排序后的测试用例内容
        """
        if not test_cases_content:
            return test_cases_content

        import re

        # 按行分割内容
        lines = test_cases_content.split('\n')

        # 识别用例块：每个用例从包含编号的行开始
        # 支持多种编号格式：TC-001, TC001, TEST-001, 测试用例1, 1. 等
        case_pattern = re.compile(r'^(#{1,6}\s+)?(?:TC[-_]?\d+|TEST[-_]?\d+|测试用例\d+|\d+[\.\、]\s*[:：]?\s*\S+)', re.IGNORECASE | re.MULTILINE)

        # 找到所有用例块的起始位置
        case_starts = []
        for i, line in enumerate(lines):
            if case_pattern.match(line):
                case_starts.append(i)

        # 如果没有找到编号，返回原内容
        if len(case_starts) < 2:
            logger.info(f"未检测到足够的用例编号（只找到{len(case_starts)}个），保持原顺序")
            return test_cases_content

        # 提取每个用例块
        case_blocks = []
        for i in range(len(case_starts)):
            start = case_starts[i]
            # 下一个用例的开始位置，或者文件末尾
            end = case_starts[i + 1] if i + 1 < len(case_starts) else len(lines)
            block_lines = lines[start:end]
            block_content = '\n'.join(block_lines)
            case_blocks.append({
                'start': start,
                'content': block_content,
                'first_line': block_lines[0] if block_lines else ''
            })

        # 提取编号用于排序
        def extract_case_id(block):
            first_line = block['first_line']
            # 尝试匹配各种编号格式
            # TC-001, TC001, TEST-001, 测试用例1, 1. xxx 等
            match = re.search(r'(?:TC[-_]?|TEST[-_]?|测试用例)?(\d+)', first_line, re.IGNORECASE)
            if match:
                return int(match.group(1))
            return 0

        # 按编号排序
        try:
            case_blocks.sort(key=extract_case_id)
            logger.info(f"成功对{len(case_blocks)}个测试用例按编号排序")
        except Exception as e:
            logger.warning(f"排序失败: {e}，保持原顺序")

        # 重新组合内容
        sorted_content = '\n'.join([block['content'] for block in case_blocks])

        return sorted_content

    @staticmethod
    def fix_incomplete_last_case(test_cases_content: str) -> str:
        """
        检测并修复不完整的最后一条测试用例

        Args:
            test_cases_content: 测试用例内容

        Returns:
            str: 修复后的测试用例内容
        """
        if not test_cases_content:
            return test_cases_content

        lines = test_cases_content.split('\n')

        # 检查最后几行，找到最后一个表格行
        table_lines = []
        for i in range(len(lines) - 1, -1, -1):
            line = lines[i].strip()
            if line.startswith('|') and line.endswith('|'):
                table_lines.insert(0, (i, line))
                # 只检查最后10行
                if len(table_lines) >= 10:
                    break

        if not table_lines:
            return test_cases_content

        # 检查最后一个表格行是否完整（应该有7个|，即7列）
        last_line_index, last_line = table_lines[-1]
        column_count = last_line.count('|')

        # 正常的表格应该有7个|（开头+结尾+5个分隔符）
        if column_count < 7:
            logger.warning(f"检测到最后一条用例不完整: 只有{column_count}列，应该是7列")
            # 删除不完整的最后一条用例
            # 找到完整的上一条用例
            for i in range(len(table_lines) - 2, -1, -1):
                prev_index, prev_line = table_lines[i]
                if prev_line.count('|') >= 7:
                    # 截断到上一条完整用例的位置
                    fixed_content = '\n'.join(lines[:prev_index + 1])
                    logger.info(f"已删除不完整的最后一条用例，保留了{prev_index + 1}行")
                    return fixed_content

            # 如果找不到完整的上一条，直接删除最后5行
            fixed_content = '\n'.join(lines[:-5])
            logger.info(f"删除最后5行不完整的内容")
            return fixed_content

        return test_cases_content

    @staticmethod
    def enforce_case_count_limit(test_cases_content: str, generation_mode: str) -> tuple:
        """根据 generation_mode 硬性截断用例数量（防止 LLM 超出 prompt 数量限制）。

        限制规则：
        - quick（快速模式）: 上限 20 条
        - standard（标准模式）: 上限 40 条
        - comprehensive（全面模式）: 不限制
        - smart（智能模式）: 不限制（让 AI 自适应）

        Args:
            test_cases_content: 测试用例 Markdown 表格字符串
            generation_mode: 任务生成模式

        Returns:
            (截断后内容, 原数量, 截断后数量) 元组
        """
        if not test_cases_content or generation_mode in ('comprehensive', 'smart', None, ''):
            return test_cases_content, 0, 0
        limit_map = {'quick': 20, 'standard': 40}
        limit = limit_map.get(generation_mode)
        if not limit:
            return test_cases_content, 0, 0
        # 解析 Markdown 表格，统计用例行数
        lines = test_cases_content.split('\n')
        # 用例行以 '| ' 开头且不是表头/分隔行
        case_lines = []
        header_idx = None
        sep_idx = None
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith('|'):
                continue
            if header_idx is None:
                header_idx = i
                continue
            if sep_idx is None and set(stripped.replace('|', '').strip()) <= set('-: '):
                sep_idx = i
                continue
            case_lines.append(i)
        original_count = len(case_lines)
        if original_count <= limit:
            return test_cases_content, original_count, original_count
        # 截断：保留前 limit 条用例 + 头（header + sep）
        keep_indices = set(case_lines[:limit])
        new_lines = [l for i, l in enumerate(lines) if i <= (sep_idx or 0) or i in keep_indices]
        truncated = '\n'.join(new_lines)
        logger.info(
            f"[数量截断] generation_mode={generation_mode} 原{original_count}条→保留{limit}条"
        )
        return truncated, original_count, limit

    @staticmethod
    def dedup_duplicate_test_cases(test_cases_content: str) -> tuple:
        """去除编号完全相同的重复用例（保守去重，避免误删）。

        解决问题：基于评审意见重新生成时，AI 经常"保留原样"导致新旧用例编号重复，
        而 prompt 里的"删除冗余"指令 LLM 经常不执行。本方法在后处理阶段强制去重。

        判定逻辑：仅删除「用例编号完全相同」的重复行（如两条 ANDROID_008），保留第一条。
        不会按标题相似度删除（避免误删"功能相近但不同的用例"）。

        Args:
            test_cases_content: 测试用例 Markdown 表格字符串

        Returns:
            (去重后内容, 重复数量, 去重审计列表) 元组
        """
        if not test_cases_content:
            return test_cases_content, 0, []

        import re

        lines = test_cases_content.split('\n')
        # 找表格分隔线
        separator_idx = -1
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith('|') and '---' in stripped and set(stripped.replace('|', '').strip()) <= set('-: '):
                separator_idx = i
                break
        if separator_idx == -1:
            return test_cases_content, 0, []

        # 收集每个用例行
        case_rows = []
        for i in range(separator_idx + 1, len(lines)):
            line = lines[i]
            stripped = line.strip()
            if not stripped.startswith('|'):
                continue
            parts = [p.strip() for p in line.split('|')[1:-1]] if line.count('|') >= 2 else []
            if len(parts) < 1:
                continue
            case_id = re.sub(r'\*+', '', parts[0]).strip()
            if not case_id:
                continue
            case_rows.append({'idx': i, 'case_id': case_id, 'line': line})

        if not case_rows:
            return test_cases_content, 0, []

        # 按编号去重：保留第一次出现的行
        seen_ids = set()
        keep_indices = set()
        removed_count = 0
        audit = []

        for row in case_rows:
            cid = row['case_id']
            if cid in seen_ids:
                removed_count += 1
                audit.append({
                    "removed_case_id": cid,
                    "reason": f"编号 {cid} 重复"
                })
            else:
                seen_ids.add(cid)
                keep_indices.add(row['idx'])

        if removed_count == 0:
            return test_cases_content, 0, []

        # 重建内容
        new_lines = [l for i, l in enumerate(lines) if i <= separator_idx or i in keep_indices]
        deduped = '\n'.join(new_lines)

        logger.info(f"[去重] 删除{removed_count}条重复用例（仅按编号完全相同判断）")
        return deduped, removed_count, audit

    @staticmethod
    def renumber_test_cases(test_cases_content: str) -> str:
        """
        重新编号测试用例，使其编号连续

        Args:
            test_cases_content: 测试用例内容（字符串）

        Returns:
            str: 重新编号后的测试用例内容
        """
        if not test_cases_content:
            return test_cases_content

        import re

        lines = test_cases_content.split('\n')

        # 找到表格分隔线
        separator_line = None
        separator_index = -1
        for i, line in enumerate(lines):
            if line.strip().startswith('|') and '|' in line and '---' in line:
                separator_line = line
                separator_index = i
                break

        if not separator_line:
            logger.warning("未找到表格分隔线，无法重新编号")
            return test_cases_content

        # 计算列数
        column_count = separator_line.count('|')

        # 找到第一个数据行（包含编号的行）
        first_data_index = -1
        for i in range(separator_index + 1, len(lines)):
            line = lines[i]
            if line.strip().startswith('|') and line.count('|') == column_count:
                first_data_index = i
                break

        if first_data_index == -1:
            logger.warning("未找到任何数据行")
            return test_cases_content

        # 从第一个数据行中提取编号格式
        first_line = lines[first_data_index]
        parts = first_line.split('|')
        if len(parts) < 2:
            logger.warning("无法解析第一列")
            return test_cases_content

        # 获取第一列的编号（例如：IMMSG001）
        first_id = parts[1].strip()

        # 提取编号格式前缀（例如：IMMSG）
        id_match = re.match(r'^([A-Z]+)(\d+)$', first_id)
        if not id_match:
            logger.warning(f"无法识别编号格式: {first_id}")
            return test_cases_content

        prefix = id_match.group(1)  # 例如：IMMSG
        total_cases = 0

        # 重新编号所有数据行
        result_lines = lines[:first_data_index]
        i = first_data_index

        while i < len(lines):
            line = lines[i]

            # 检查是否是数据行
            if not line.strip().startswith('|'):
                # 不是表格行，添加并继续
                result_lines.append(line)
                i += 1
                continue

            # 检查列数是否正确
            if line.count('|') != column_count:
                # 列数不对，可能是空行或其他内容
                result_lines.append(line)
                i += 1
                continue

            # 这是一个数据行，重新编号
            total_cases += 1
            new_id = f"{prefix}{total_cases:03d}"  # 格式：IMMSG001

            # 替换第一列的编号，保持原有格式
            parts = line.split('|')
            if len(parts) >= 2:
                # 保持第一列（空）和第二列（编号）之间的空格
                # 只替换编号部分
                parts[1] = f" {new_id} "
                new_line = '|'.join(parts)
                result_lines.append(new_line)

            i += 1

        renumbered_content = '\n'.join(result_lines)
        logger.info(f"重新编号完成: 共{total_cases}条测试用例，编号范围: {prefix}001-{prefix}{total_cases:03d}")

        return renumbered_content

    @staticmethod
    def extract_uncertain_items_from_review(review_text: str) -> str:
        """
        从评审报告中提取「待人工确认项清单」中的不确定项，
        并格式化为 human_feedback 存储格式。

        Args:
            review_text: AI评审报告的完整文本

        Returns:
            str: 格式化后的 human_feedback 字符串（空字符串表示无不确定项）
        """
        import re

        if not review_text:
            return ""

        # 定位「## ⚠️ 待人工确认项清单」章节
        # 支持各种变体：## ⚠️ 待人工确认项清单 / ## 待人工确认项清单 / ### ⚠️ 待人工确认项清单
        patterns = [
            r'##\s*⚠️\s*待人工确认项清单\s*\n(.*?)(?=\n##\s|\Z)',
            r'##\s*待人工确认项清单\s*\n(.*?)(?=\n##\s|\Z)',
            r'###\s*⚠️\s*待人工确认项清单\s*\n(.*?)(?=\n##|\n###|\Z)',
        ]

        items_text = None
        from_section = False
        for pattern in patterns:
            match = re.search(pattern, review_text, re.DOTALL)
            if match:
                items_text = match.group(1).strip()
                from_section = True
                break

        if not items_text:
            # 没有独立的「待人工确认项清单」章节，回退到全文搜索 ⚠️ 待确认 行
            logger.info("评审报告中未找到「待人工确认项清单」章节，回退全文搜索 ⚠️ 待确认 行")
            items_text = review_text  # 全量文本作为搜索范围

        # 只有从独立章节提取时才检查"无"（全文回退不会误判）
        if from_section and (items_text.startswith("无") or items_text == "无（所有评审点均可确定）"):
            logger.info("评审报告标注：无不确定项")
            return ""

        # 提取所有 ⚠️ 待确认 行
        # 格式：- ⚠️ 待确认：xxx  或  ⚠️ 待确认：xxx  或 1. ⚠️ 待确认：xxx
        item_patterns = [
            r'[-*]*\s*⚠️\s*待确认[：:]\s*(.+?)(?=\n[-*\d]|\n$|\Z)',
            r'[-*\d]+[\.\)]\s*⚠️\s*待确认[：:]\s*(.+?)(?=\n[-*\d]|\n$|\Z)',
        ]

        items = []
        for pattern in item_patterns:
            matches = re.findall(pattern, items_text, re.DOTALL)
            items.extend([m.strip() for m in matches if m.strip()])

        # 去重
        seen = set()
        unique_items = []
        for item in items:
            if item not in seen:
                seen.add(item)
                unique_items.append(item)

        if not unique_items:
            logger.info("未从待确认项清单中提取到有效问题")
            return ""

        # 格式化为 human_feedback 格式
        feedback_parts = []
        for i, question in enumerate(unique_items, 1):
            feedback_parts.append(
                f"【确认项 #{i}】\n不确定需求：{question}\n确认回复：(未填写)"
            )

        result = "\n\n".join(feedback_parts)
        logger.info(f"从评审报告中提取了 {len(unique_items)} 个不确定项")
        return result


    @staticmethod
    def audit_knowledge_base(
        task: TestCaseGenerationTask,
        test_cases: str,
        review_feedback: str = ""
    ) -> str:
        """
        智能知识库审计：基于AI评审结果和生成的测试用例，发现知识库的不足和需要更新的地方。

        三层校验逻辑：
        1. 评审驱动：从 ⚠️ 待确认项反向推断知识库缺失
        2. 用例对比：将已生成用例与知识库内容对比，发现未覆盖的业务规则
        3. 综合建议：给出增/改/删的结构化建议

        Args:
            task: 生成任务对象（含项目关联、知识库路径等）
            test_cases: 生成的测试用例内容
            review_feedback: AI评审报告的完整文本（可选）

        Returns:
            str: 知识库变更建议的Markdown格式文本
        """
        try:
            # 1. 收集知识库内容
            kb_context = AIModelService.build_knowledge_context(task)
            if not kb_context:
                logger.info(f"[KB审计] 任务 {task.task_id} 无可用知识库，跳过审计")
                return ""

            # 2. 提取评审中的不确定项作为审计线索
            uncertain_items = AIModelService.extract_uncertain_items_from_review(review_feedback)
            uncertain_hint = ""
            if uncertain_items:
                uncertain_hint = (
                    "【评审中发现的不确定项（知识库缺失线索）】\n"
                    f"{uncertain_items}\n\n"
                )

            # 3. 调用AI进行知识库审计
            reviewer_config = task.reviewer_model_config
            if not reviewer_config:
                # 回退到 writer 配置
                reviewer_config = task.writer_model_config
            if not reviewer_config:
                logger.warning(f"[KB审计] 任务 {task.task_id} 无可用模型配置")
                return ""

            system_prompt = (
                "你是一个知识库管理专家。你的任务是审查项目知识库的完整性和准确性。"
                "请基于测试用例和评审反馈，发现知识库中的缺失、过时或不准确的内容。"
            )

            user_message = (
                "【知识库审计任务】\n\n"
                f"{uncertain_hint}"
                "请对比以下三部分内容，找出知识库需要补充或修正的地方：\n\n"
                "【当前知识库内容】\n"
                f"{kb_context}\n\n"
                "【已生成的测试用例】\n"
                f"{test_cases[:8000]}\n\n"
                f"【AI评审反馈】\n"
                f"{review_feedback[:4000]}\n\n"
                "【输出要求】\n"
                "请按以下格式输出知识库变更建议：\n\n"
                "## 🔍 知识库审计报告\n\n"
                "### 一、发现的知识缺口\n"
                "列出测试用例中涉及、但知识库中未覆盖的业务规则、边界条件或异常场景。每条用以下格式：\n"
                "- **缺口**：[描述缺失的内容]\n"
                "  - 📍 证据：[来自评审或测试用例的具体引用]\n"
                "  - 💡 建议：建议补充到知识库的哪个模块\n\n"
                "### 二、建议变更清单\n"
                "对每条建议，使用以下结构化格式：\n"
                "| 操作 | 目标文件/条目 | 变更内容 | 优先级 | 依据 |\n"
                "|------|-------------|---------|--------|------|\n"
                "| 新增 | 目录/文件名 | 具体补充内容 | 高/中/低 | 来自评审第X条/用例TC-XXX |\n"
                "| 修改 | 目录/文件名 | 原内容 → 建议修改为 | 高/中/低 | 依据说明 |\n\n"
                "### 三、无需变更项\n"
                "列出经分析后确认无需修改的部分（可选，避免误报）。\n\n"
                "**重要提示**：\n"
                "- 优先关注评审中 ⚠️待确认 的问题，这些问题往往源于知识库信息不全\n"
                "- 如果知识库已经完善，请明确输出「知识库当前完善，无需变更」\n"
                "- 建议要具体、可执行，不要泛泛而谈"
            )

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message}
            ]

            response = asyncio.run(AIModelService.call_openai_compatible_api(reviewer_config, messages))
            result = response['choices'][0]['message']['content']
            logger.info(f"[KB审计] 任务 {task.task_id} 审计完成，结果长度={len(result) if result else 0}")
            return result

        except Exception as e:
            logger.error(f"[KB审计] 任务 {task.task_id} 审计失败: {e}")
            traceback.print_exc()
            return ""

    @staticmethod
    def auto_fill_knowledge_from_confirmations(
        confirmed_answers: list,
        project_id: int,
        user_id: int,
        model_config=None,
        version_tag='',
        module_tag=''
    ) -> dict:
        """
        基于需求拆解精炼阶段用户确认的问答对，自动将新知识回填到项目知识库（ProjectKnowledge）。
        
        逻辑：
        1. 获取项目现有知识库条目
        2. 调用 AI 判断哪些确认回答代表「新知识」（不在现有库中）
        3. 对每条新知识，创建 ProjectKnowledge 条目（去重：同 project+title 不重复创建）
        4. 返回 {created: [...], skipped: [...]} 统计
        
        Args:
            confirmed_answers: [{question, answer}, ...] 问答对列表
            project_id: 项目 ID
            user_id: 操作用户 ID
            model_config: 可选的 AI 模型配置（用于判断是否为新知识）
            
        Returns:
            dict: {'created_count': N, 'skipped_count': M, 'entries': [...]}
        """
        if not confirmed_answers or not project_id:
            return {'created_count': 0, 'skipped_count': 0, 'entries': []}

        scope_tag = ' / '.join([t for t in [module_tag, version_tag] if t]).strip()

        # 1. 获取现有知识库
        try:
            from apps.projects.models import ProjectKnowledge
            existing = list(ProjectKnowledge.objects.filter(
                project_id=project_id, is_active=True
            ).values_list('title', 'content'))
        except Exception as e:
            logger.warning(f'[KB自动填充] 获取现有知识库失败: {e}')
            existing = []

        # 2. 构建现有知识摘要（供 AI 去重参考）
        existing_summary = ''
        if existing:
            lines = ['【项目现有知识库条目】']
            for title, content in existing:
                lines.append(f'- {title}: {content[:100]}')
            existing_summary = '\n'.join(lines) + '\n'

        # 3. 构建 AI 判断请求
        answers_text = '\n'.join([
            f'{i+1}. 问题：{a.get("question","")}  确认回答：{a.get("answer","") or "采纳AI推测"}'
            for i, a in enumerate(confirmed_answers)
            if a.get('question', '').strip()
        ])

        if not answers_text.strip():
            return {'created_count': 0, 'skipped_count': 0, 'entries': []}

        # 尝试调用 AI 判断；若无模型则用简单规则兜底
        new_items = []
        if model_config:
            try:
                import asyncio
                loop = asyncio.new_event_loop()
                try:
                    scope_instruction = ''
                    if scope_tag:
                        scope_instruction = (
                            f"\n重要：本条知识归属【{scope_tag}】。请在输出每条的 title 开头用"
                            f"【{scope_tag}】标注，并在 content 开头先点明适用的功能/版本范围，"
                            "便于后续按需求语义精确召回，避免与其他同名功能混淆。\n"
                        )
                    system_msg = (
                        "你是一个知识管理专家。你的任务是从用户在需求拆解阶段确认的问答中，"
                        "筛选出值得沉淀到项目知识库的「新业务知识」。\n\n"
                        "判断标准：\n"
                        "- 只筛选**业务决策/规则/约束/约定**类回答（如「统一推荐」「不会影响」「必须XX」）\n"
                        "- 排除临时性操作说明、个人偏好、与测试无关的闲聊\n"
                        "- 与已有知识高度相似的不要重复收录\n"
                        + scope_instruction +
                        "输出格式（严格JSON数组）：\n"
                        '[{"title":"简短标题(10字内，含【功能/版本】前缀)","category":"constraints|test_focus|notes|terminology|background", "content":"完整内容（开头点明适用功能/版本）"}]'
                    )
                    user_msg = f"{existing_summary}\n【待分析的确认问答】\n{answers_text}\n\n请只输出JSON数组，不要其他文字。"
                    result = loop.run_until_complete(
                        AIModelService.call_openai_compatible_api(model_config, [
                            {"role": "system", "content": system_msg},
                            {"role": "user", "content": user_msg}
                        ], max_tokens=2048)
                    )
                    text = result['choices'][0]['message']['content'].strip()
                    # 提取 JSON
                    import json
                    if text.startswith('```'):
                        text = text.split('\n', 1)[1].rsplit('```', 1)[0]
                    new_items = json.loads(text)
                finally:
                    loop.close()
            except Exception as e:
                logger.warning(f'[KB自动填充] AI判断失败，使用简单规则兜底: {e}')

        # 兜底：无AI或AI失败时，简单规则——所有带明确结论的回答都入库
        if not new_items:
            prefix = f'【{scope_tag}】' if scope_tag else ''
            for a in confirmed_answers:
                q = (a.get('question') or '').strip()
                ans = (a.get('answer') or '').strip()
                if q and ans and len(ans) > 1:
                    # 取问题关键词作为标题
                    title = (prefix + q[:15 - len(prefix)]).replace('？', '').replace('?', '').strip() or f'{prefix}业务确认'
                    new_items.append({
                        'title': title,
                        'category': 'constraints',
                        'content': f'{prefix}**来源问题**：{q}\n**确认结论**：{ans}'
                    })

        # 4. 创建条目（去重）
        created_entries = []
        skipped = 0
        for item in new_items:
            if not isinstance(item, dict):
                continue
            title = (item.get('title') or '').strip()[:200]
            category = item.get('category', 'notes')
            content = (item.get('content') or '').strip()
            if not title or not content:
                continue

            # 去重：同一项目下相同标题不重复创建
            exists = ProjectKnowledge.objects.filter(
                project_id=project_id, title=title
            ).exists()
            if exists:
                skipped += 1
                continue

            try:
                entry = ProjectKnowledge.objects.create(
                    project_id=project_id,
                    title=title,
                    category=category,
                    content=content,
                    is_active=True,
                    sort_order=0,
                    created_by_id=user_id,
                )
                created_entries.append({
                    'id': entry.id, 'title': title, 'category': category
                })
                AIModelService.sync_kb_entry_to_vector(entry, 'upsert')
            except Exception as e:
                logger.warning(f'[KB自动填充] 创建条目失败({title}): {e}')
                skipped += 1

        result = {
            'created_count': len(created_entries),
            'skipped_count': skipped,
            'entries': created_entries,
        }
        logger.info(
            f'[KB自动填充] 项目{project_id}: 新增{len(created_entries)}条, '
            f'跳过已存在{skipped}条, 输入{len(confirmed_answers)}条问答'
        )
        return result

    # ------------------------------------------------------------------
    # 墨刀线自愈闭环 第 4 环：人工采纳结果 → 项目知识库回流
    # ------------------------------------------------------------------

    @staticmethod
    def _sh_norm(s):
        return (s or '').strip().lower()

    @staticmethod
    def _sh_case_inner(c):
        """用例可能是 {testcase:{...}, module, _raw} 嵌套结构，统一展开取真实用例体。"""
        if not isinstance(c, dict):
            return {}
        inner = c.get('testcase', c)
        return inner if isinstance(inner, dict) else c

    @staticmethod
    def _sh_bigrams(s):
        s = AIModelService._sh_norm(s)
        if len(s) <= 1:
            return {s} if s else set()
        return {s[i:i + 2] for i in range(len(s) - 1)}

    @staticmethod
    def _sh_jaccard(a, b):
        ga, gb = AIModelService._sh_bigrams(a), AIModelService._sh_bigrams(b)
        if not ga and not gb:
            return 1.0
        if not ga or not gb:
            return 0.0
        return len(ga & gb) / len(ga | gb)

    @staticmethod
    def _sh_key(tc):
        inner = AIModelService._sh_case_inner(tc)
        return (AIModelService._sh_norm(inner.get('title', '')) + '\n'
                + AIModelService._sh_norm(inner.get('description', '')))

    @staticmethod
    def diff_ai_vs_adopted(proto):
        """对比「AI 原始生成」与「人工采纳后」的用例，返回 missing/rewritten/redundant。

        口径与 scripts/_diff_ai_vs_adopted.py 一致：以 (title+description) 的字符 2-gram
        Jaccard 相似度匹配，≥0.6 视为同一条，避免措辞变化误判为疏漏。
        """
        import json as _json

        def _load(raw):
            try:
                v = _json.loads(raw or '[]')
            except Exception:
                return []
            return v if isinstance(v, list) else []

        ai = _load(proto.ai_testcases_json)
        if not ai:
            for p in proto.pages.all():
                ai.extend(_load(p.page_ai_testcases_json))
        merged = _load(proto.merged_testcases_json)
        if not ai or not merged:
            return {'skipped': True, 'ai_n': len(ai), 'merged_n': len(merged),
                    'missing': [], 'rewritten': [], 'redundant': [], 'manual_n': 0}

        ai_keys = [AIModelService._sh_key(t) for t in ai]
        merged_keys = [AIModelService._sh_key(t) for t in merged]
        # ⚠️ 人工补充条目（_manual=True）是**明确的人工意图**，不再参与相似度推断：
        # 否则它一旦与某条 AI 用例相似度 ≥0.6，就会被判成"已采纳的 AI 用例"，
        # 结果既不算人工补充、也不算人工改写，在对比里静默消失（人工补了却沉淀不了）。
        manual_flags = [bool(isinstance(t, dict) and t.get('_manual')) for t in merged]
        missing, rewritten, redundant = [], [], []

        for i, t in enumerate(ai):
            best_j, best_s = -1, 0.0
            for j, mk in enumerate(merged_keys):
                if manual_flags[j]:
                    continue  # 人工补充不等价于"AI 用例被采纳/被改写"
                s = AIModelService._sh_jaccard(ai_keys[i], mk)
                if s > best_s:
                    best_s, best_j = s, j
            if best_s < 0.6:
                # 附「最近似的采纳项 + 相似度」：相似度高=疑似同义重复被合并，
                # 相似度极低/无相近项=疑似跑偏，供人工判断原因（系统无法自行区分）
                nearest = merged[best_j] if 0 <= best_j < len(merged) else None
                redundant.append({'ai': t, 'nearest': nearest,
                                  'similarity': round(float(best_s), 2)})
            elif best_j >= 0:
                a_exp = AIModelService._sh_norm(
                    AIModelService._sh_case_inner(t).get('expected', ''))
                m_exp = AIModelService._sh_norm(
                    AIModelService._sh_case_inner(merged[best_j]).get('expected', ''))
                if a_exp and m_exp and AIModelService._sh_jaccard(a_exp, m_exp) < 0.6:
                    rewritten.append({'ai': t, 'adopted': merged[best_j]})

        for j, t in enumerate(merged):
            if manual_flags[j]:
                missing.append(t)  # 人工补充：直接计入，无需相似度判定
                continue
            best_s = 0.0
            for ak in ai_keys:
                s = AIModelService._sh_jaccard(merged_keys[j], ak)
                if s > best_s:
                    best_s = s
            if best_s < 0.6:
                missing.append(t)

        return {'skipped': False, 'ai_n': len(ai), 'merged_n': len(merged),
                'missing': missing, 'rewritten': rewritten, 'redundant': redundant,
                'manual_n': sum(1 for f in manual_flags if f)}

    @staticmethod
    def _adoption_kb_items(proto, max_missing=10, max_rewritten=10, max_redundant=10):
        """把「AI 原始 vs 人工采纳」的偏差转换成**待沉淀**的知识条目（**只读，不写库**）。

        返回 (diff, items)。items 每项形如
        {'category', 'title', 'content',
         'ref': {'type': 'missing'|'rewritten'|'redundant', 'index': [n, ...]}}
        ref.index 是该条目在 diff['missing'] / diff['rewritten'] / diff['redundant']
        中的下标，供人工勾选后按 index 精确回流（保证"预览看到的"与"实际写入的"一致）。

        三类偏差口径：
          - missing   人工补充（AI 没生成）        → test_focus  （必须覆盖清单）
          - rewritten 人工改写预期结果            → notes       （人工断言写法）
          - redundant 未采纳＝人工判定无效        → constraints （勿再生成负面清单）
        """
        d = AIModelService.diff_ai_vs_adopted(proto)
        if d.get('skipped'):
            return d, []

        def _title_of(tc, limit=30):
            return (AIModelService._sh_case_inner(tc).get('title') or '未命名用例')[:limit]

        def _module_of(tc):
            if isinstance(tc, dict) and tc.get('module'):
                return str(tc['module'])[:12]
            return str(AIModelService._sh_case_inner(tc).get('module') or '通用')[:12]

        items = []
        # ⚠️ 默认**按模块聚合**后再交给人工：一条用例一条知识会让条目数 O(用例数) 增长，
        # 召回时互相挤占 top-3；聚合后条目数 ≈ O(模块数)，且产出的是
        # 「该模块必须覆盖的场景清单」，比抄一条具体用例更可泛化。人工仍可在弹窗里改文案。
        groups = {}
        order = []
        for i, t in enumerate(d['missing'][:max_missing]):
            mod = _module_of(t)
            if mod not in groups:
                groups[mod] = []
                order.append(mod)
            groups[mod].append((i, t, AIModelService._sh_case_inner(t)))

        for mod in order:
            rows = groups[mod]
            lines = []
            for n, (_, _, inner) in enumerate(rows, 1):
                exp = (inner.get('expected') or '').strip().replace('\n', ' ')[:80]
                desc = (inner.get('description') or '').strip().replace('\n', ' ')[:60]
                line = f"{n}. {inner.get('title', '')}"
                if desc:
                    line += f"｜场景：{desc}"
                if exp:
                    line += f"｜预期：{exp}"
                lines.append(line)
            items.append({
                'category': 'test_focus',
                'manual': any(bool(t.get('_manual')) for _, t, _ in rows),
                'title': f"【{mod}】人工补充测试重点（{len(rows)} 条场景）",
                'content': (
                    f"模块：{mod}\n"
                    f"以下场景由人工补充（AI 未生成），后续同类需求必须覆盖：\n"
                    + '\n'.join(lines) + "\n"
                    f"（来源：墨刀自愈闭环 · 原型 #{proto.pk}）"
                ),
                'ref': {'type': 'missing', 'index': [i for i, _, _ in rows]},
            })

        for i, w in enumerate(d['rewritten'][:max_rewritten]):
            a = AIModelService._sh_case_inner(w['ai'])
            m = AIModelService._sh_case_inner(w['adopted'])
            items.append({
                'category': 'notes',
                'title': f"人工修正【{_module_of(w['ai'])}】：{_title_of(w['ai'])}",
                'content': (
                    f"用例：{a.get('title', '')}\n"
                    f"AI 原预期：{(a.get('expected') or '')[:250]}\n"
                    f"人工修正为：{(m.get('expected') or '')[:250]}\n"
                    f"（来源：墨刀自愈闭环——后续生成同类用例请采用人工修正后的断言粒度与写法）"
                ),
                'ref': {'type': 'rewritten', 'index': [i]},
            })

        # 未采纳（AI 生成但采纳结果里没有）＝**人工判定无效的用例**。
        # ⚠️ 口径（人工确认）：merged 已经是"向量去重后的最终 AI 用例"，人工在偏差对比时
        # 剩下的未匹配项一律视为未采纳，即人工认为无效，**不再区分"人工删除 / 系统自动合并"**。
        # ⇒ 按负面清单沉淀（constraints），让后续生成避开同类无效用例。
        # 仍保留「最近似采纳项 + 相似度」供人工核对（相似度高的多为同义重复被合并）。
        r_groups, r_order = {}, []
        for i, entry in enumerate(d['redundant'][:max_redundant]):
            t = entry['ai'] if isinstance(entry, dict) else entry
            mod = _module_of(t)
            if mod not in r_groups:
                r_groups[mod] = []
                r_order.append(mod)
            r_groups[mod].append((i, entry))

        for mod in r_order:
            rows = r_groups[mod]
            lines = []
            for n, (_, entry) in enumerate(rows, 1):
                t = entry['ai'] if isinstance(entry, dict) else entry
                inner = AIModelService._sh_case_inner(t)
                line = f"{n}. {inner.get('title', '')}"
                sim = entry.get('similarity', 0) if isinstance(entry, dict) else 0
                nearest = entry.get('nearest') if isinstance(entry, dict) else None
                if nearest is not None and sim >= 0.45:
                    # 相似度接近 0.6 阈值：大概率是同义重复被合并，可作为"勿再生成"
                    nt = AIModelService._sh_case_inner(nearest).get('title', '')
                    line += f"｜与已采纳项「{(nt or '')[:40]}」相似度 {sim}（疑似同义重复）"
                elif nearest is not None:
                    # 相似度低：不是重复，是内容本身没被采纳（与需求无关 / 跑偏 / 粒度问题）
                    nt = AIModelService._sh_case_inner(nearest).get('title', '')
                    line += (f"｜最接近的已采纳项「{(nt or '')[:40]}」相似度仅 {sim}"
                             f"（非重复，判为与需求无关 / 跑偏 / 粒度不当）")
                else:
                    line += "｜采纳结果中无相近用例（与需求无关 / 跑偏）"
                lines.append(line)
            items.append({
                'category': 'constraints',
                'kind': 'redundant',
                'default_checked': True,
                'title': f"【{mod}】人工判定无效的用例（{len(rows)} 条，后续勿再生成）",
                'content': (
                    f"模块：{mod}\n"
                    f"以下用例 AI 已生成，但人工采纳时被判定为无效（未采纳），"
                    f"后续同类需求不要生成同类用例：\n"
                    + '\n'.join(lines) + "\n"
                    f"人工判定：无效（未采纳）。"
                    f"如需补充原因可改写本行（同义重复 / 与需求无关·跑偏 / 粒度太细碎 / 其他）\n"
                    f"（来源：墨刀自愈闭环 · 原型 #{proto.pk}）"
                ),
                'ref': {'type': 'redundant', 'index': [i for i, _ in rows]},
            })
        return d, items

    @staticmethod
    def preview_kb_from_adoption(proto, max_missing=10, max_rewritten=10,
                                 max_redundant=10):
        """自愈闭环第 4 环【人工触发·预览】：只算偏差、不写任何库表。

        前端据此展示"AI 漏了什么 / 人工改了什么 / 什么被判定无效"，
        由人工确认后再调 backfill_kb_from_adoption。
        """
        if not proto or not proto.project_id:
            return {'skipped': True, 'reason': '任务未关联项目', 'items': []}
        d, items = AIModelService._adoption_kb_items(
            proto, max_missing, max_rewritten, max_redundant)
        if d.get('skipped'):
            return {'skipped': True,
                    'reason': 'AI 原始快照或采纳结果为空',
                    'diff': {'ai_n': d['ai_n'], 'merged_n': d['merged_n']},
                    'items': []}
        return {
            'skipped': False,
            'diff': {'ai_n': d['ai_n'], 'merged_n': d['merged_n'],
                     'missing': len(d['missing']), 'rewritten': len(d['rewritten']),
                     'redundant': len(d['redundant']), 'manual_n': d.get('manual_n', 0)},
            'items': items,
            'note': ('missing=人工补充→测试重点；rewritten=人工改写→注意事项；'
                     'redundant=人工判定无效（未采纳）→约束条件（勿再生成）。'),
        }

    @staticmethod
    def backfill_kb_from_adoption(proto, user_id=None, selected=None,
                                  max_missing=10, max_rewritten=10, items=None,
                                  max_redundant=10):
        """自愈闭环第 4 环：把「人工采纳 vs AI 原始」的偏差沉淀为项目知识条目。

        ⚠️ **只由人工显式触发**（`POST /modao/<pk>/backfill-kb/`），不在采纳链路里自动写库：
        知识会被后续所有生成召回，静默沉淀等于让系统自行改写自己的输入，不可审计。

        沉淀三类偏差（均为人工在预览弹窗里确认/改写后的意图）：
          - missing（人工新增、AI 没生成）→ category=test_focus：后续必须覆盖，直接补覆盖率
          - rewritten（AI 生成但预期结果被人工改写）→ category=notes：记住人工偏好的断言写法
          - redundant（AI 有、采纳里没有＝人工判定无效）→ category=constraints：
            负面清单，后续同类需求勿再生成这类用例

        selected：人工勾选结果，形如 {'missing': [0, 2], 'rewritten': [1], 'redundant': [0]}；
        为 None 表示全选（脚本/批量场景）。

        items：人工在预览弹窗里**整理/改写后**的最终文案
        [{title, content, category, ref}, ...]。传了它就以人工文案为准写库，
        但仍用 ref 校验该条目确实来自本轮偏差，避免写入与本轮无关的伪造内容。
        """
        if not proto or not proto.project_id:
            return {'created_count': 0, 'skipped': True, 'reason': '任务未关联项目'}

        d, base_items = AIModelService._adoption_kb_items(
            proto, max_missing, max_rewritten, max_redundant)
        if d.get('skipped'):
            return {'created_count': 0, 'skipped': True,
                    'reason': 'AI 原始快照或采纳结果为空',
                    'diff': {'ai_n': d['ai_n'], 'merged_n': d['merged_n']}}

        # 合法 ref 白名单：本轮真实存在的偏差下标
        valid_refs = {}
        for x in base_items:
            valid_refs.setdefault(x['ref']['type'], set()).update(
                int(k) for k in (x['ref']['index'] or []))

        if items:
            # 人工整理后的文案：仍校验 ref 来源，只替换 title/content/category
            cleaned = []
            for x in items or []:
                ref = x.get('ref') or {}
                idxs = [int(k) for k in (ref.get('index') or [])]
                if ref.get('type') not in valid_refs:
                    continue
                if not any(k in valid_refs[ref['type']] for k in idxs):
                    continue
                if not (x.get('title') or '').strip() or not (x.get('content') or '').strip():
                    continue
                cleaned.append({
                    'title': (x.get('title') or '').strip()[:200],
                    'content': (x.get('content') or '').strip(),
                    'category': x.get('category') or 'test_focus',
                    'ref': ref,
                })
            items = cleaned
        else:
            items = base_items
            if selected:
                allow = set()
                for i in (selected.get('missing') or []):
                    allow.add(('missing', int(i)))
                for i in (selected.get('rewritten') or []):
                    allow.add(('rewritten', int(i)))
                for i in (selected.get('redundant') or []):
                    allow.add(('redundant', int(i)))
                items = [x for x in items
                         if any((x['ref']['type'], int(k)) in allow
                                for k in (x['ref']['index'] or []))]

        created, skipped = [], 0
        for item in items:
            title = (item.get('title') or '').strip()[:200]
            content = (item.get('content') or '').strip()
            if not title or not content:
                continue
            if ProjectKnowledge.objects.filter(
                    project_id=proto.project_id, title=title).exists():
                skipped += 1
                continue
            try:
                entry = ProjectKnowledge.objects.create(
                    project_id=proto.project_id,
                    title=title,
                    category=item['category'],
                    content=content,
                    is_active=True,
                    sort_order=0,
                    source='modao_adopt',
                    created_by_id=user_id,
                )
                AIModelService.sync_kb_entry_to_vector(entry, 'upsert')
                created.append({'id': entry.id, 'title': title, 'category': item['category']})
            except Exception as e:
                logger.warning(f'[自愈回流] 创建知识条目失败({title}): {e}')
                skipped += 1

        logger.info(
            f'[自愈回流] proto{proto.pk} 项目{proto.project_id}: '
            f"人工补充{len(d['missing'])} 人工改写{len(d['rewritten'])} "
            f"人工判定无效{len(d['redundant'])} → 新增知识{len(created)}条, "
            f"已存在跳过{skipped}条"
        )
        return {
            'created_count': len(created),
            'skipped_count': skipped,
            'entries': created,
            'skipped': False,
            'diff': {'ai_n': d['ai_n'], 'merged_n': d['merged_n'],
                     'missing': len(d['missing']), 'rewritten': len(d['rewritten']),
                     'redundant': len(d['redundant']), 'manual_n': d.get('manual_n', 0)},
        }

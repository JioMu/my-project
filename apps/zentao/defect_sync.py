"""禅道缺陷 → TestHub 入库同步（画布级召回注入的数据底座）。

设计要点（2026-11-17 定稿）：
- MySQL ZentaoBug 表 = 事实源（幂等 upsert），Chroma = 召回索引（可随时重建）
- 产品白名单：SQL WHERE 硬过滤（db_reader 层），无映射的项目直接跳过，宁可不拉不可串库
- 增量水位：禅道 bug 的 lastEditedDate，存 ZentaoSyncLog.detail
- 清洗：strip_version_prefix 去版本前缀 + HTML 转纯文本 + 敏感信息脱敏（文本会进 LLM prompt）
- 域分类：纯规则（extract_domain + merge_domain），零 LLM 成本
- embedding：embed_texts_sync 批量接口；embed_model 变更时自动全量重建集合
- 失败降级：任何异常不阻塞流水线，由调用方（modao_views job）记日志后照常生成
"""

import logging
import re
import threading
import time
from datetime import datetime

from django.utils import timezone

from .db_reader import (
    ZentaoReadOnlyDB,
    extract_domain,
    strip_html_keep_text,
    strip_version_prefix,
)
from .defect_review import merge_domain
from .models import ZentaoBug, ZentaoConfig, ZentaoProductMapping, ZentaoSyncLog

logger = logging.getLogger(__name__)

# Chroma 并发写锁（backend 为 runserver 单进程，进程内锁足够）
_SYNC_LOCK = threading.Lock()

# 召回集合命名
_COLLECTION_TMPL = 'zentao_bugs_{project_id}'

# 敏感信息脱敏（bug 文本会进入第三方 LLM API 的 prompt）
_SENSITIVE_PATTERNS = (
    (re.compile(r'1[3-9]\d{9}'), '[手机号]'),
    (re.compile(r'\d{17}[\dXx]'), '[证件号]'),
    (re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'), '[邮箱]'),
    (re.compile(r'\d{16,19}'), '[卡号]'),
    (re.compile(r'QQ[:：\s]*\d{5,12}', re.I), '[QQ]'),
)

_STEPS_MAX_LEN = 300


def desensitize(text: str) -> str:
    """脱敏 bug 文本中的敏感信息。"""
    t = text or ''
    for pat, repl in _SENSITIVE_PATTERNS:
        t = pat.sub(repl, t)
    return t.strip()


def get_active_zentao_config():
    """取第一条填了 db_host 的禅道配置（当前环境多条配置指向同一库）。"""
    return next(
        (c for c in ZentaoConfig.objects.all() if getattr(c, 'db_host', '')),
        None,
    )


def resolve_product_ids(project):
    """项目 → 禅道产品ID白名单。无映射返回 None（调用方跳过，不拉全量）。"""
    m = ZentaoProductMapping.objects.filter(project=project).first()
    if not m or not str(m.zentao_product_id or '').strip():
        return None
    try:
        return [int(m.zentao_product_id)]
    except (TypeError, ValueError):
        return None


def _clean_bug(raw: dict, mod_col: str) -> dict:
    """清洗一条禅道 bug：标题去版本前缀、steps 转纯文本、统一脱敏、规则域分类。"""
    title = desensitize(strip_version_prefix((raw.get('title') or '').strip()))
    steps = desensitize(strip_html_keep_text(raw.get('steps') or ''))[:_STEPS_MAX_LEN]
    return {
        'zentao_id': str(raw.get('id') or ''),
        'title': title,
        'steps': steps,
        'domain': merge_domain(extract_domain(title), title),
        'severity': str(raw.get('severity') or ''),
        'pri': str(raw.get('pri') or ''),
        'status': str(raw.get('status') or ''),
        'resolution': str(raw.get('resolution') or ''),
        'product': str(raw.get('product') or ''),
        'opened_by': str(raw.get('openedBy') or ''),
        'opened_date': _parse_dt(raw.get('openedDate')),
        'mod_value': str(raw.get(mod_col) or ''),
    }


def _parse_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(str(value)[:19], fmt)
        except ValueError:
            continue
    return None


def _read_watermark(config, project_id) -> dict:
    """从最近一次成功同步的 detail 里读各产品水位。"""
    logs = ZentaoSyncLog.objects.filter(
        config=config, status='success',
    ).order_by('-finished_at').values_list('detail', flat=True)[:20]
    for detail in logs:
        marks = (detail or {}).get('watermarks') or {}
        marks_for_project = marks.get(str(project_id))
        if marks_for_project:
            return marks_for_project
    return {}


def _get_collection(project_id):
    from apps.requirement_analysis.vector_store import get_chroma_client
    client = get_chroma_client()
    name = _COLLECTION_TMPL.format(project_id=project_id)
    try:
        return client.get_collection(name)
    except Exception:
        return None


def _build_collection(project_id, embed_model):
    from apps.requirement_analysis.vector_store import get_chroma_client
    client = get_chroma_client()
    name = _COLLECTION_TMPL.format(project_id=project_id)
    try:
        client.delete_collection(name)
    except Exception:
        pass
    return client.get_or_create_collection(
        name,
        metadata={'type': 'zentao_bugs', 'embed_model': embed_model or ''},
    )


def _active_mysql_bugs(config, product_ids):
    qs = ZentaoBug.objects.filter(config=config, is_active=True).order_by('id')
    if product_ids:
        qs = qs.filter(product__in=[str(p) for p in product_ids])
    return list(qs)


def _embed_and_upsert(collection, bugs, embed_model):
    """批量 embed 并写入 Chroma。返回写入条数。"""
    from apps.requirement_analysis.ai_model_service import AIModelService
    ids, docs, metas = [], [], []
    for b in bugs:
        ids.append(f'zentao_bug_{b["zentao_id"]}')
        docs.append(b['title'])
        metas.append({
            'bug_id': b['zentao_id'],
            'product_id': b['product'],
            'domain': b['domain'],
            'severity': b['severity'],
            'pri': b['pri'],
            'status': b['status'],
            'opened_date': b['opened_date'].strftime('%Y-%m-%d') if b['opened_date'] else '',
        })
    if not ids:
        return 0
    vectors = AIModelService.embed_texts_sync(docs)
    if not vectors:
        raise RuntimeError('embedding 失败或未配置 embedder')
    for i in range(0, len(ids), 128):
        collection.upsert(
            ids=ids[i:i + 128],
            documents=docs[i:i + 128],
            metadatas=metas[i:i + 128],
            embeddings=vectors[i:i + 128],
        )
    return len(ids)


def sync_defects_for_project(project, force_full: bool = False) -> dict:
    """同步某项目的禅道缺陷：MySQL upsert + Chroma 召回索引。

    返回健康信息 dict，失败抛异常（由 sync_defects_for_task 兜底）。
    """
    started = time.time()
    product_ids = resolve_product_ids(project)
    if not product_ids:
        return {
            'status': 'skipped',
            'message': f'项目「{project.name}」未配置禅道产品映射，跳过缺陷同步',
        }
    config = get_active_zentao_config()
    if not config:
        return {'status': 'skipped', 'message': '未配置禅道数据库连接，跳过缺陷同步'}

    log = ZentaoSyncLog.objects.create(
        config=config, status='running', started_at=timezone.now(),
    )
    try:
        db = ZentaoReadOnlyDB.from_config(config)
        watermark = {} if force_full else _read_watermark(config, project.id)
        since = None
        if not force_full and product_ids:
            marks = [watermark[str(p)] for p in product_ids if watermark.get(str(p))]
            if marks and len(marks) == len(product_ids):
                since = min(marks)  # 多产品取最早水位，保证不漏

        raw_bugs = db.fetch_bugs_modified_since(
            product_ids=product_ids, since=since, valid_only=True,
        )
        if since is not None and not raw_bugs:
            # 增量探测失败（无修改时间列）→ 降级全量
            raw_bugs = db.fetch_bugs(product_ids=product_ids, valid_only=True)

        cleaned, seen = [], set()
        for raw in raw_bugs:
            c = _clean_bug(raw, 'lastEditedDate' if 'lastEditedDate' in raw else 'lastmodified')
            if not c['zentao_id'] or not c['title'] or c['zentao_id'] in seen:
                continue
            seen.add(c['zentao_id'])
            cleaned.append(c)

        # MySQL 幂等 upsert（事实源）
        new_count = updated_count = 0
        created_bugs = []
        now = timezone.now()
        for c in cleaned:
            obj, created = ZentaoBug.objects.update_or_create(
                config=config, zentao_id=c['zentao_id'],
                defaults={
                    'title': c['title'], 'steps': c['steps'],
                    'severity': c['severity'], 'pri': c['pri'],
                    'status': c['status'], 'resolution': c['resolution'],
                    'product': c['product'], 'opened_by': c['opened_by'],
                    'opened_date': c['opened_date'], 'is_active': True,
                    'last_seen_at': now,
                    'raw_data': {'domain': c['domain'], 'mod_value': c['mod_value']},
                },
            )
            if created:
                new_count += 1
                created_bugs.append(c)
            else:
                updated_count += 1

        # Chroma 召回索引：embed_model 变更 → 全量重建；否则只嵌新增
        from apps.requirement_analysis.ai_model_service import AIModelConfig
        embedder = AIModelConfig.get_active_embedder()
        embed_model = getattr(embedder, 'model_name', '') if embedder else ''
        col = _get_collection(project.id)
        col_model = ''
        if col is not None:
            col_model = (col.metadata or {}).get('embed_model', '')
        need_rebuild = force_full or col is None or (embed_model and col_model != embed_model)

        vector_count = 0
        vector_skipped = False
        with _SYNC_LOCK:
            if need_rebuild:
                col = _build_collection(project.id, embed_model)
                all_bugs = [
                    {'zentao_id': b.zentao_id, 'title': b.title, 'product': b.product,
                     'domain': (b.raw_data or {}).get('domain', ''),
                     'severity': b.severity, 'pri': b.pri, 'status': b.status,
                     'opened_date': b.opened_date}
                    for b in _active_mysql_bugs(config, product_ids)
                ]
                vector_count = _embed_and_upsert(col, all_bugs, embed_model)
            elif created_bugs:
                vector_count = _embed_and_upsert(col, created_bugs, embed_model)
            else:
                vector_skipped = True

        # 水位：本轮拉到的最大修改时间
        mod_vals = [c['mod_value'] for c in cleaned if c['mod_value']]
        new_marks = dict(watermark)
        if mod_vals:
            max_mod = max(mod_vals)
            for p in product_ids:
                new_marks[str(p)] = max_mod
        elif force_full:
            for p in product_ids:
                new_marks.setdefault(str(p), timezone.now().strftime('%Y-%m-%d %H:%M:%S'))

        duration_ms = int((time.time() - started) * 1000)
        log.status = 'success'
        log.total_count = len(cleaned)
        log.new_count = new_count
        log.updated_count = updated_count
        log.message = (
            f'项目「{project.name}」产品{product_ids}：拉取{len(cleaned)}条，'
            f'新增{new_count}，更新{updated_count}，向量{vector_count}条'
            f'{"（全量重建）" if need_rebuild else ""}'
        )
        log.detail = {
            'kind': 'defect_vector_sync',
            'project_id': project.id,
            'product_ids': product_ids,
            'watermarks': {str(project.id): new_marks},
            'embed_model': embed_model,
            'rebuilt': need_rebuild,
            'vector_skipped': vector_skipped,
            'duration_ms': duration_ms,
        }
        log.finished_at = timezone.now()
        log.save()

        return {
            'status': 'success',
            'message': log.message,
            'fetched': len(cleaned), 'new': new_count, 'updated': updated_count,
            'vector_count': vector_count, 'rebuilt': need_rebuild,
            'duration_ms': duration_ms,
        }
    except Exception as exc:
        log.status = 'failed'
        log.message = f'缺陷同步失败：{exc}'
        log.detail = {'kind': 'defect_vector_sync', 'project_id': project.id}
        log.finished_at = timezone.now()
        log.save()
        logger.warning('defect sync failed for project %s: %s', project.id, exc)
        raise


def sync_defects_for_task(proto) -> dict:
    """流水线入口调用：永不抛异常，失败仅记日志（降级不阻塞生成）。"""
    try:
        project = getattr(proto, 'project', None)
        if not project:
            return {'status': 'skipped', 'message': '原型未关联项目'}
        return sync_defects_for_project(project)
    except Exception as exc:
        return {'status': 'failed', 'message': f'缺陷同步失败（已降级，使用上次库）: {exc}'}


def query_defects_for_page(project, query_text: str, top_k: int = 6) -> list:
    """画布召回：按产品白名单过滤的向量检索。返回 [{bug_id, title, domain, similarity}]。"""
    from apps.requirement_analysis.ai_model_service import AIModelService
    from apps.requirement_analysis.vector_store import get_chroma_client

    product_ids = resolve_product_ids(project)
    if not product_ids:
        return []
    col = _get_collection(project.id)
    if col is None or col.count() == 0:
        return []
    vectors = AIModelService.embed_texts_sync([query_text])
    if not vectors:
        return []
    res = col.query(
        query_embeddings=vectors[:1],
        n_results=min(top_k, col.count()),
        where={'product_id': {'$in': [str(p) for p in product_ids]}},
        include=['documents', 'metadatas', 'distances'],
    )
    hits = []
    docs = (res.get('documents') or [[]])[0]
    metas = (res.get('metadatas') or [[]])[0]
    dists = (res.get('distances') or [[]])[0]
    for doc, meta, dist in zip(docs, metas, dists):
        # chroma 距离 → 相似度（cosine 距离 0~2）
        sim = round(max(0.0, 1.0 - float(dist) / 2.0), 3)
        bug_id = ''
        meta = meta or {}
        hits.append({
            'bug_id': meta.get('bug_id', ''),
            'title': doc,
            'domain': meta.get('domain', ''),
            'severity': meta.get('severity', ''),
            'similarity': sim,
        })
    return hits


# 召回分层用的业务域分桶（PoC v2 实验定稿，启发式关键词桶）。
# 注意：merge_domain 的输出域粒度不齐（未分类占比高），不能用于召回质量分层，
# 实验验证按业务域关键词分桶与人工目测吻合。
_DEFECT_BUCKETS = (
    (('聊天', '会话', '对话', '消息'), '聊天域'),
    (('会员', '卡包', '花瓣', '订阅', '支付', '充值', '权益', '席位', '好感度'), '会员权益域'),
    (('任务', '活动', '签到', '入住礼'), '任务活动域'),
    (('语音', '通话'), '语音域'),
    (('健身', '训练', '运动', '动作', '卡路里', '消耗', '燃烧', '计划'), '健身运动域'),
    (('贴纸', '册'), '贴纸域'),
    (('拍照', '识别'), '识别域'),
    (('搜索', '查找', '关键词', '日期'), '查找域'),
    (('升级', '版本', '更新'), '版本域'),
)


def bucket_of(title: str) -> str:
    """bug 标题 → 业务域桶名（召回分层用）。"""
    t = title or ''
    for kws, name in _DEFECT_BUCKETS:
        if any(k in t for k in kws):
            return name
    return '未识别'


def domain_frequency(project, top_n: int = 8) -> list:
    """高发域统计兜底：直接查 MySQL 事实源，按域分组计数。"""
    config = get_active_zentao_config()
    if not config:
        return []
    product_ids = resolve_product_ids(project)
    if not product_ids:
        return []
    bugs = _active_mysql_bugs(config, product_ids)
    freq = {}
    for b in bugs:
        d = (b.raw_data or {}).get('domain') or '未分类'
        freq[d] = freq.get(d, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: -kv[1])
    return [{'domain': d, 'count': n} for d, n in ranked[:top_n]]


def defect_hit_report(project, testpoints: list, query_text: str = None,
                      top_k: int = 6) -> dict:
    """缺陷命中率报表（阶段3度量，只读不写任何库表）。

    自动化补偿「遗漏不可见」盲区：报告注入的历史缺陷场景被本次测试点覆盖了多少。

    口径：
    - 度量对象 = 注入同源缺陷样本：query_defects_for_page(query_text, top_k)，
      与 P2 prompt 注入的案例完全同源（因果链闭环，而非全库邻居并集）
    - bug_coverage：每个缺陷的嵌入向量与测试点向量的最大余弦 ≥ 0.68 判覆盖，
      0.64~0.68 标记 borderline（PoC v2 结论：绝对相似度不用于召回过滤，
      但在「短缺陷标题 ↔ 短测试点标题」同空间配对场景实测可分：相关对 ≥0.70，
      噪声对 ≤0.68，边界对人工看明细复核）
    - domain_hit_rate：测试点业务域落在缺陷语料已出现业务域中的比例（bucket_of）

    返回 {'skipped': True, 'reason': ...} 或完整报表 dict。
    """
    mapping = ZentaoProductMapping.objects.filter(project=project).first()
    if not mapping or not getattr(mapping, 'defect_vector_enabled', False):
        return {'skipped': True, 'reason': '项目未开启 defect_vector_enabled'}
    tp_titles = []
    for tp in testpoints or []:
        if isinstance(tp, dict):
            t = str(tp.get('title') or tp.get('point') or tp.get('description') or '').strip()
        else:
            t = str(tp).strip()
        if t:
            tp_titles.append(t[:120])
    if not tp_titles:
        return {'skipped': True, 'reason': '无最终测试点'}
    col = _get_collection(project.id)
    if col is None or col.count() == 0:
        return {'skipped': True, 'reason': '缺陷向量库为空，请先同步'}
    from apps.requirement_analysis.ai_model_service import AIModelService
    # 缺陷样本：与注入链路同源（同一个召回函数、同一 top_k）
    bugs = [h for h in query_defects_for_page(project, query_text or '', top_k=top_k)
            if h.get('title')]
    if not bugs:
        return {'skipped': True, 'reason': '召回为空（注入也是空，无度量对象）'}
    vectors = AIModelService.embed_texts_sync(tp_titles + [b['title'] for b in bugs])
    if not vectors or len(vectors) != len(tp_titles) + len(bugs):
        return {'skipped': True, 'reason': 'embedding 失败或未配置 embedder'}
    tp_vecs, bug_vecs = vectors[:len(tp_titles)], vectors[len(tp_titles):]

    def _cos(a, b):
        sa = sum(x * x for x in a) ** 0.5
        sb = sum(x * x for x in b) ** 0.5
        if not sa or not sb:
            return 0.0
        return sum(x * y for x, y in zip(a, b)) / (sa * sb)

    # 缺陷方向覆盖判定
    bug_rows = []
    covered = borderline = 0
    for bi, bug in enumerate(bugs):
        sims = [round(_cos(bug_vecs[bi], tv), 3) for tv in tp_vecs]
        best_i = max(range(len(sims)), key=lambda i: sims[i])
        best_sim = sims[best_i]
        row = {
            'bug_id': bug.get('bug_id', ''), 'title': bug['title'],
            'domain': bug.get('domain', ''), 'severity': bug.get('severity', ''),
            'best_tp': tp_titles[best_i], 'best_similarity': best_sim,
            'status': 'covered' if best_sim >= 0.68 else
                      ('borderline' if best_sim >= 0.64 else 'uncovered'),
        }
        if row['status'] == 'covered':
            covered += 1
        elif row['status'] == 'borderline':
            borderline += 1
        bug_rows.append(row)
    # 域命中率（测试点方向，关键词分桶）
    bug_buckets = {bucket_of(b['title']) for b in bugs}
    bug_buckets.discard('未识别')
    domain_hit = sum(1 for t in tp_titles
                     if bucket_of(t) in bug_buckets and bucket_of(t) != '未识别')
    tp_total = len(tp_titles)
    return {
        'skipped': False,
        'tp_total': tp_total,
        'domain_hit_count': domain_hit,
        'domain_hit_rate': round(domain_hit / tp_total, 3) if tp_total else 0.0,
        'bug_universe': len(bugs),
        'bug_covered': covered,
        'bug_borderline': borderline,
        'bug_coverage': round(covered / len(bugs), 3) if bugs else 0.0,
        'bug_details': bug_rows,
        'uncovered_bugs': [b for b in bug_rows if b['status'] == 'uncovered'],
    }

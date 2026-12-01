# -*- coding: utf-8 -*-
"""
离线验证：禅道 bug 语义召回能否准确匹配画布需求（PoC，只读业务库，不碰流水线）

目的：回答「bug 召回的数据能不能支撑测试点生成」——在写任何流水线代码之前，
     先用真实数据量出 @5 精确率，再决定注入策略。

用法（在 C:/TestHub 下执行）：
    python manage.py shell -c "exec(open('scripts/poc/poc_bug_recall_validation_v2.py', encoding='utf-8').read())"

可选参数（直接改下面 CONFIG 区块）：
    PROJECT_NAME   按项目名筛选（留空 = 自动选第一个有禅道映射且有画布摘要的项目）
    PROTO_ID       指定墨刀任务 id（留空 = 该项目下所有有画布摘要的任务）
    TOP_K          每画布召回条数，默认 5
    KEEP_COLLECTION True = 保留临时向量集合（便于复查），False = 跑完删除

输出：
    reports/poc_bug_recall_<时间戳>.md
    - 每个画布 top-5 召回对照表（含「人工判定」留空列，供评审打 相关/沾边/无关）
    - domain 频次统计（稳定层数据，不依赖语义匹配）
    - 判定标准：@5 精确率 >=40% 值得接入 / 20~40% 改 query 再验 / <20% 退纯频次方案
"""
import os
import re
import sys
import json
import shutil
from datetime import datetime, timedelta

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')
django.setup()

# ============================ CONFIG ============================
PROJECT_NAME = ''       # 例：'Lovin'；留空自动选
PRODUCT_ID = None       # 例：57；手动指定禅道产品ID（优先于自动发现）
PROTO_ID = None         # 例：101；留空 = 全部
TOP_K = 5
KEEP_COLLECTION = False
REPORT_DIR = 'scripts/poc/reports'
QUERY_TEXT_MAX = 300    # query 构造 v1：画布名 + page_summary 前 N 字
STEPS_MAX = 300         # bug steps 清洗后截断长度
# ================================================================

from apps.zentao.models import ZentaoProductMapping          # noqa: E402
from apps.zentao.db_reader import (                          # noqa: E402
    ZentaoReadOnlyDB, strip_html_keep_text, strip_version_prefix,
)
from apps.requirement_analysis.models import (               # noqa: E402
    ModaoPrototype, ModaoPage,
)
from apps.requirement_analysis.ai_model_service import (     # noqa: E402
    AIModelService, AIModelConfig,
)
from apps.requirement_analysis.vector_store import get_chroma_client  # noqa: E402

POC_COLLECTION = 'poc_zentao_bugs'


def get_zentao_config():
    """取第一条填了 db_host 的禅道配置（当前4条配置都指向同一个禅道库）。"""
    from apps.zentao.models import ZentaoConfig
    for c in ZentaoConfig.objects.all():
        if getattr(c, 'db_host', ''):
            return c
    return None


def pick_project():
    """选项目：优先有映射的；否则选有画布摘要、且能在禅道产品列表里匹配到产品的项目。"""
    qs = ZentaoProductMapping.objects.select_related('project').all()
    if PROJECT_NAME:
        qs = qs.filter(project__name__icontains=PROJECT_NAME)
    for m in qs:
        has_pages = ModaoPage.objects.filter(
            prototype__project_id=m.project_id,
        ).exclude(page_summary='').exists()
        if has_pages:
            return m, None
    # 无映射 → 自动发现：列出禅道全部产品，按项目名模糊匹配
    db = ZentaoReadOnlyDB.from_config(get_zentao_config())
    products = db.fetch_products(with_bug_count=True)
    proto_qs = ModaoPrototype.objects.exclude(project=None)
    if PROJECT_NAME:
        proto_qs = proto_qs.filter(project__name__icontains=PROJECT_NAME)
    for p in proto_qs:
        has_pages = ModaoPage.objects.filter(prototype_id=p.id).exclude(page_summary='').exists()
        if not has_pages:
            continue
        pname = (p.project.name or '').strip().lower()
        # 先精确匹配，再双向子串匹配（须加括号：and 优先级高于 or）
        cand = [pr for pr in products
                if pname and str(pr.get('name', '')).strip().lower() == pname]
        if not cand:
            cand = [pr for pr in products
                    if (pname and pname in str(pr.get('name', '')).strip().lower())
                    or str(pr.get('name', '')).strip().lower() in pname]
        if len(cand) == 1:
            return None, (p, cand[0])
        # 匹配不到或多个候选 → 跳过该项目，继续尝试下一个
        if cand or PROJECT_NAME:
            print(f'== 项目「{p.project.name}」在禅道产品中匹配到 {len(cand)} 个候选，跳过 ==')
            for pr in products[:30]:
                print(f"   product_id={pr.get('id')}  name={pr.get('name')}  有效缺陷数={pr.get('bug_count', '?')}")
            if PROJECT_NAME:
                return None, (p, None)
        continue
    return None, None


def resolve_product_ids(project=None, mapping=None, autodisc=None):
    """确定产品ID白名单：CONFIG 指定 > 映射表 > 自动发现结果。"""
    if PRODUCT_ID:
        return [int(PRODUCT_ID)]
    if mapping and mapping.zentao_product_id:
        return [int(mapping.zentao_product_id)]
    if autodisc and autodisc[1]:
        return [int(autodisc[1]['id'])]
    if project is not None:
        raise SystemExit(
            f'项目「{project.name}」未能唯一定位禅道产品，'
            '请在上方候选列表中确认后，把 PRODUCT_ID 写进脚本 CONFIG 再跑'
        )
    return None


def fetch_bugs(pids, project=None, mapping=None, autodisc=None):
    db = ZentaoReadOnlyDB.from_config(get_zentao_config())
    if not pids:
        pids = resolve_product_ids(project=project, mapping=mapping, autodisc=autodisc)
    if not pids:
        raise SystemExit('无法确定禅道产品ID白名单')
    bugs = db.fetch_bugs(product_ids=pids, valid_only=True)
    return pids, bugs


def clean_bugs(bugs):
    """清洗：HTML 去标签 + 截断 + 简单标题归一去重计数。"""
    cleaned, title_counter = [], {}
    for b in bugs:
        title = strip_version_prefix((b.get('title') or '').strip())
        steps = strip_html_keep_text(b.get('steps') or '').strip()
        norm = re.sub(r'[\s\[\(（].*?[\]\)）]', '', title)[:30]
        title_counter[norm] = title_counter.get(norm, 0) + 1
        cleaned.append({
            'id': b.get('id'),
            'title': title,
            'steps': steps[:STEPS_MAX],
            'severity': b.get('severity') or '',
            'status': b.get('status') or '',
            'opened': str(b.get('openedDate') or '')[:10],
            'module': b.get('module') or '',
            '_norm': norm,
        })
    for c in cleaned:
        c['freq'] = title_counter[c['_norm']]
    return cleaned


def get_pages(mapping):
    qs = ModaoPrototype.objects.filter(project=mapping.project)
    if PROTO_ID:
        qs = qs.filter(id=PROTO_ID)
    pages = []
    for p in qs:
        for pg in p.pages.exclude(page_summary='').exclude(page_summary__isnull=True):
            pages.append((p, pg))
    return pages


def get_pages(mapping, autodisc=None):
    if autodisc:
        proto = autodisc[0]
        qs = ModaoPrototype.objects.filter(id=proto.id)
    else:
        qs = ModaoPrototype.objects.filter(project=mapping.project)
    if PROTO_ID:
        qs = qs.filter(id=PROTO_ID)
    pages = []
    for p in qs:
        for pg in p.pages.exclude(page_summary='').exclude(page_summary__isnull=True):
            pages.append((p, pg))
    return pages


def main():
    mapping, autodisc = pick_project()
    if not mapping and not autodisc:
        raise SystemExit('未找到「有禅道产品映射 + 有画布摘要」的项目，请检查 PROJECT_NAME 或映射配置')

    project = mapping.project if mapping else autodisc[0].project
    pname = mapping.zentao_product_name if mapping else (autodisc[1].get('name') if autodisc[1] else '?')
    print(f'== 项目: {project.name}  ↔ 禅道产品: {pname} ==')

    pids, raw_bugs = fetch_bugs(None, project=project, mapping=mapping, autodisc=autodisc)
    bugs = clean_bugs(raw_bugs)
    print(f'禅道有效缺陷（已闭环）: {len(bugs)} 条 (product_ids={pids})')

    pages = get_pages(mapping, autodisc)
    print(f'画布摘要: {len(pages)} 个')
    if not bugs or not pages:
        raise SystemExit('数据不足，无法实验')

    embedder = AIModelConfig.get_active_embedder()
    if not embedder:
        raise SystemExit('未配置默认 embedder（AIModelConfig.get_active_embedder() 为空），无法嵌入')

    # ---------- bug 向量化 ----------
    client = get_chroma_client()
    try:
        client.delete_collection(POC_COLLECTION)
    except Exception:
        pass
    col = client.get_or_create_collection(
        name=POC_COLLECTION, metadata={'hnsw:space': 'cosine'})

    bug_docs = [b['title'] for b in bugs]  # v2：只用清洗后的标题
    print('正在嵌入 bug 文本 ...')
    vecs = AIModelService.embed_texts_sync(bug_docs, embedder)
    if not vecs:
        raise SystemExit('embed 失败（返回 None），检查 embedder 配置与服务连通性')
    col.upsert(
        ids=[str(b['id']) for b in bugs],
        embeddings=vecs,
        documents=bug_docs,
        metadatas=[{
            'bug_id': b['id'], 'title': b['title'][:200],
            'severity': b['severity'], 'status': b['status'],
            'opened': b['opened'], 'freq': b['freq'],
        } for b in bugs],
    )
    print(f'已入库 {len(bugs)} 条到临时集合 {POC_COLLECTION}')

    # ---------- 逐画布召回 ----------
    print('正在召回 ...')
    q_docs = [
        f"{pg.page_name}\n{(pg.page_summary or '')[:QUERY_TEXT_MAX]}"
        for _, pg in pages
    ]
    q_vecs = AIModelService.embed_texts_sync(q_docs, embedder)
    if not q_vecs:
        raise SystemExit('query 嵌入失败')

    def extract_module(title):
        # 关键词分桶（实验用启发式）：把字面不同的模块名归入业务域
        seg = title.split('---')[-1].split('：')[0].split(':')[0].strip()[:20] or '未识别'
        buckets = [
            (('聊天', '会话', '对话'), '聊天域'),
            (('会员', '卡包', '花瓣', '订阅', '支付', '充值', '权益'), '会员权益域'),
            (('任务', '活动', '签到'), '任务活动域'),
            (('语音', '通话'), '语音域'),
            (('健身', '训练', '运动', '动作', '卡路里', '消耗', '燃烧', '计划'), '健身运动域'),
            (('贴纸', '册'), '贴纸域'),
            (('拍照', '识别'), '识别域'),
            (('搜索', '查找', '关键词', '日期'), '查找域'),
        ]
        for kws, name in buckets:
            if any(k in seg or k in title for k in kws):
                return name
        return seg or '未识别'

    n = col.count()
    results = []
    for i, (proto, pg) in enumerate(pages):
        res = col.query(
            query_embeddings=[q_vecs[i]],
            n_results=min(TOP_K, n),
            include=['distances', 'metadatas'],
        )
        hits = []
        for j, bid in enumerate(res['ids'][0]):
            meta = res['metadatas'][0][j] or {}
            bug = next((b for b in bugs if str(b['id']) == str(bid)), {})
            hits.append({
                'similarity': round(1.0 - res['distances'][0][j], 3),
                'bug': bug,
            })
        mods = [extract_module(h['bug'].get('title', '')) for h in hits]
        sims = [h['similarity'] for h in hits]
        spread = max(sims) - min(sims) if sims else 0
        uniq = len(set(mods))
        # 分层规则：top-5 来自同1-2个模块 → 强；分散(>=4模块)且相似度平 → 弱
        tier = '强' if uniq <= 2 else ('弱' if uniq >= 4 else '中')
        results.append({'proto': proto, 'page': pg, 'hits': hits,
                        'tier': tier, 'uniq_modules': uniq, 'spread': round(spread, 3)})

    # ---------- domain 频次（稳定层） ----------
    from apps.zentao.defect_review import extract_domain, extract_activity
    domain_counter, activity_counter = {}, {}
    for b in bugs:
        d = extract_domain(b['title']) or '未归类'
        a = extract_activity(b['title']) or ''
        domain_counter[d] = domain_counter.get(d, 0) + b['freq']
        if a:
            activity_counter[a] = activity_counter.get(a, 0) + b['freq']
    top_domains = sorted(domain_counter.items(), key=lambda x: -x[1])[:10]
    top_acts = sorted(activity_counter.items(), key=lambda x: -x[1])[:10]

    # ---------- 出报告 ----------
    os.makedirs(REPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = os.path.join(REPORT_DIR, f'poc_bug_recall_{ts}.md')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(f'# 禅道 bug 召回验证报告（PoC v2：标题清洗+纯标题嵌入+自适应分层）\n\n')
        f.write(f'- 时间：{datetime.now():%Y-%m-%d %H:%M}\n')
        f.write(f'- 项目：{project.name} ↔ {pname}(product_ids={pids})\n')
        f.write(f'- 缺陷池：{len(bugs)} 条（已闭环）｜ 画布：{len(pages)} 个｜ TOP_K={TOP_K}\n')
        f.write(f'- query 策略 v1：画布名 + page_summary 前 {QUERY_TEXT_MAX} 字\n\n')
        f.write('> 评审方法：逐行在「人工判定」列填 相关 / 沾边 / 无关，'
                '统计 相关+沾边 占比（@5 精确率）。\n'
                '> 判定：≥40% 值得接入；20~40% 改进 query 后复测；<20% 退纯 domain 频次方案。\n\n')

        f.write('## 〇、自适应分层汇总\n\n')
        f.write('| 画布 | 分层 | top-5涉及模块数 | 相似度极差 | 建议 |\n|---|---|---|---|---|\n')
        for r in results:
            advice = {'强': '注入具体bug案例', '中': '注入具体bug案例', '弱': '降级为domain频次提示'}[r['tier']]
            f.write(f"| {r['page'].page_name} | {r['tier']} | {r['uniq_modules']} | {r['spread']} | {advice} |\n")
        f.write('\n## 一、逐画布召回对照\n\n')
        for r in results:
            pg = r['page']
            f.write(f"### 画布：{pg.page_name}（任务: {r['proto'].title}, id={r['proto'].id}）\n\n")
            f.write('| # | 相似度 | bugID | 标题 | 严重级 | 提出日 | 复现 | steps摘录 | 人工判定 |\n')
            f.write('|---|--------|-------|------|--------|--------|------|-----------|----------|\n')
            for k, h in enumerate(r['hits'], 1):
                b = h['bug']
                f.write(f"| {k} | {h['similarity']} | {b.get('id','')} | "
                        f"{b.get('title','')[:60]} | {b.get('severity','')} | "
                        f"{b.get('opened','')} | {b.get('freq','')} | "
                        f"{b.get('steps','')[:80]} | |\n")
            f.write('\n')

        f.write('## 二、domain 频次（稳定层兜底数据）\n\n')
        f.write('| domain | 缺陷数(含复现加权) |\n|---|---|\n')
        for d, c in top_domains:
            f.write(f'| {d} | {c} |\n')
        f.write('\n### 高发动作（activity）\n\n')
        f.write('| 动作 | 缺陷数 |\n|---|---|\n')
        for a, c in top_acts:
            f.write(f'| {a} | {c} |\n')

    print(f'\n报告已生成: {os.path.abspath(path)}')

    if not KEEP_COLLECTION:
        client.delete_collection(POC_COLLECTION)
        print(f'临时集合 {POC_COLLECTION} 已清理')


if __name__ == '__main__':
    main()

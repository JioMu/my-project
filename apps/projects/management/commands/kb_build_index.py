"""扫描项目「文件知识库」目录，生成 .kb-index.json（模块 → 目录/文件映射）。

构建逻辑在 ``apps/projects/kb_index.py``（项目详情页「📂 文件知识库 → 🧩 模块索引」
用的是同一套），本命令只是命令行壳，方便批量执行或写进自动化脚本。

用法：
  python manage.py kb_build_index --project 8
  python manage.py kb_build_index --project 8 --dry-run
  python manage.py kb_build_index --project 8 --modules "邀请互动,状态记录,心情罐子"
  python manage.py kb_build_index --all
"""
import json
import re

from django.core.management.base import BaseCommand, CommandError

from apps.projects import kb_index
from apps.projects.models import Project
from apps.requirement_analysis.ai_model_service import AIModelService


class Command(BaseCommand):
    help = '扫描项目文件知识库目录，生成 .kb-index.json（模块 → 目录映射，供墨刀注入精准定位）'

    def add_arguments(self, parser):
        parser.add_argument('--project', type=int, help='项目 ID')
        parser.add_argument('--all', action='store_true', help='处理所有已配置文件知识库目录的项目')
        parser.add_argument('--dry-run', action='store_true', help='只打印，不写文件')
        parser.add_argument('--no-merge', action='store_true',
                            help='不保留已有索引里的手工 keywords/files（默认保留）')
        parser.add_argument('--modules',
                            help='逗号分隔的产品功能模块名（如墨刀拆出来的模块），'
                                 '会按相似度把目录对齐成这些名字，省去手工改 JSON')

    def handle(self, *args, **opts):
        if not opts['project'] and not opts['all']:
            raise CommandError('请指定 --project <id> 或 --all')

        if opts['project']:
            projects = list(Project.objects.filter(id=opts['project']))
            if not projects:
                raise CommandError(f'项目 {opts["project"]} 不存在')
        else:
            projects = list(Project.objects.exclude(knowledge_base_path='').order_by('id'))

        done = 0
        for project in projects:
            kb_path = AIModelService._resolve_knowledge_path(project)
            if not kb_path:
                self.stdout.write(self.style.WARNING(
                    f'[跳过] 项目 {project.id} {project.name}：知识库目录未配置或不存在'
                    f'（knowledge_base_path={project.knowledge_base_path!r}）'))
                continue

            index, warnings = kb_index.build_index(kb_path, merge=not opts['no_merge'])
            for w in warnings:
                self.stdout.write(self.style.WARNING(f'  ⚠ {w}'))
            if opts.get('modules'):
                names = [x.strip() for x in re.split(r'[,，;；\s]+', opts['modules']) if x.strip()]
                if names:
                    index = kb_index.align_modules(index, names)

            target = kb_index.path_of(kb_path)
            self.stdout.write(
                f'[项目 {project.id}] {project.name} → {kb_path}\n'
                f'  模块 {len(index["modules"])} 个、共享文件 {len(index["shared_files"])} 个 → {target}')
            for name, meta in index['modules'].items():
                self.stdout.write(f'    - {name}: dirs={meta.get("dirs")}'
                                  f' keywords={meta.get("keywords")}'
                                  f' 手工files={len(meta.get("files") or [])}')

            if opts['dry_run']:
                self.stdout.write(self.style.NOTICE(json.dumps(index, ensure_ascii=False, indent=2)))
                continue
            try:
                kb_index.save_index(kb_path, index)
                done += 1
                self.stdout.write(self.style.SUCCESS(f'  已写入 {target}'))
            except Exception as e:            # noqa: BLE001
                self.stdout.write(self.style.ERROR(f'  写入失败：{type(e).__name__}: {e}'))

        if not opts['dry_run']:
            self.stdout.write(self.style.SUCCESS(f'完成：{done}/{len(projects)} 个项目已更新索引'))

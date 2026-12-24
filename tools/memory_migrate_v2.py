#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ciallo-bot 统一 SQLite v2 迁移与校验工具。

退出码规范：
  0  全部强制检查通过
  1  指标、约束或行为不达标
  2  配置、路径或环境不完整
  3  存储完整性或外键校验失败
"""
import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from core.config import Config
from core.context import AppContext
from core.persona_card import load as load_persona_card
from core.persona_card.state import state_path
from plugins.memory.store import SqliteStore
from plugins.memory.migrations_v2 import MigratorV2


def _resolve_paths(cfg):
    ctx = AppContext(cfg)
    try:
        card = load_persona_card(cfg)
    except Exception:
        card = None
    if card is not None:
        ctx.provide('persona_card', card)
    data_dir = cfg.get('app.data_dir') or os.path.join(BASE, 'data')
    mem_cfg = cfg.get('memory', {}) or {}

    def _pick(conf_val, default_name):
        if card is not None:
            return os.path.abspath(state_path(ctx, conf_val, default_name))
        if conf_val:
            return os.path.abspath(conf_val) if os.path.isabs(conf_val) else os.path.abspath(os.path.join(data_dir, conf_val))
        return os.path.abspath(os.path.join(data_dir, default_name))

    db_path = _pick(mem_cfg.get('db'), 'memory.db')
    jargon_file = _pick((cfg.get('jargon') or {}).get('file'), 'jargon.json')
    expr_file = _pick((cfg.get('expressions') or {}).get('file'), 'expressions.json')
    names_file = _pick((cfg.get('names') or {}).get('file'), 'names.json')
    growth_patch = _pick((cfg.get('growth') or {}).get('patch'), 'persona-patch.md')
    scoped_groups = (cfg.get('names') or {}).get('scoped_groups') or []
    return db_path, {
        'jargon': jargon_file,
        'expressions': expr_file,
        'names': names_file,
        'growth_patch': growth_patch,
    }, scoped_groups


def main(argv=None):
    parser = argparse.ArgumentParser(description='ciallo-bot 记忆与词库 v2 迁移工具')
    parser.add_argument('action', choices=('inspect', 'apply', 'verify'))
    parser.add_argument('--config', required=True, help='配置文件路径')
    parser.add_argument('--dry-run', action='store_true', help='仅盘点不写入')
    parser.add_argument('--strict', action='store_true', help='严格校验')
    parser.add_argument('--no-recall-grant', action='store_true',
                        help='不对历史安全条目自动授予 RECALL 权限')
    args = parser.parse_args(argv)

    if not os.path.isfile(args.config):
        print(json.dumps({'ok': False, 'error': 'config_not_found', 'path': args.config},
                         ensure_ascii=False))
        return 2

    cfg = Config(args.config).load()
    if not cfg.ok:
        print(json.dumps({'ok': False, 'error': 'invalid_config', 'errors': cfg.errors},
                         ensure_ascii=False))
        return 2

    db_path, paths, scoped_groups = _resolve_paths(cfg)
    readonly = args.action in ('inspect', 'verify') or bool(args.dry_run)
    if readonly and not os.path.exists(db_path):
        print(json.dumps({'ok': False, 'error': 'db_not_found', 'action': args.action, 'db': db_path},
                         ensure_ascii=False, indent=2))
        return 2
    store = SqliteStore(db_path, reader=readonly)
    try:
        migrator = MigratorV2(store, getattr(store, 'index', None))
        if args.action == 'inspect' or args.dry_run:
            rep = migrator.inspect(paths)
            print(json.dumps({'ok': True, 'action': 'inspect', 'db': db_path, 'report': rep},
                             ensure_ascii=False, indent=2))
            return 0 if rep['entries_without_origin'] == 0 else 1
        if args.action == 'apply':
            if store.read_only:
                print(json.dumps({'ok': False, 'error': 'store_read_only'}, ensure_ascii=False))
                return 3
            try:
                with store.atomic():
                    res = {
                        'entries': migrator.backfill_entries_origin(grant_safe_recall=not args.no_recall_grant),
                        'jargon': migrator.migrate_jargon(paths['jargon']),
                        'expressions': migrator.migrate_expressions(paths['expressions']),
                        'names': migrator.migrate_names(paths['names'], scoped_groups=scoped_groups),
                        'growth_patch': migrator.migrate_growth_patch(paths['growth_patch']),
                    }
            except (ValueError, TypeError, OSError, RuntimeError) as error:
                print(json.dumps({'ok': False, 'error': 'migration_failed',
                                  'type': type(error).__name__}, ensure_ascii=False))
                return 1
            ver = migrator.verify(paths)
            quarantined_total = ver['quarantined_total']
            strict_ok = (not args.strict) or (
                quarantined_total == 0 and ver['entries_without_origin'] == 0
                and ver['unbalanced_sources'] == 0 and not ver['pending_sources']
            )
            overall_ok = bool(ver['ok']) and strict_ok
            print(json.dumps({
                'ok': overall_ok, 'action': 'apply', 'strict': bool(args.strict),
                'quarantined_total': quarantined_total, 'result': res, 'verify': ver,
            }, ensure_ascii=False, indent=2))
            if not ver['ok']:
                return 3
            return 0 if strict_ok else 1
        if args.action == 'verify':
            ver = migrator.verify(paths)
            strict_ok = (not args.strict) or (
                ver['entries_without_origin'] == 0 and ver['quarantined_total'] == 0
                and ver['unbalanced_sources'] == 0 and not ver['pending_sources']
            )
            overall_ok = bool(ver['ok']) and strict_ok
            print(json.dumps({
                'ok': overall_ok, 'action': 'verify', 'strict': bool(args.strict), 'verify': ver,
            }, ensure_ascii=False, indent=2))
            if not ver['ok']:
                return 3
            return 0 if strict_ok else 1
    finally:
        store.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""离线聊天质量统计：人物归属、事实来源、主动插话合理率、风格偏好。

只读离线脚本，不联网、不读写生产数据。输入是可选的 JSON 标注文件：
[
  {"id": "...", "trigger": "at|gates|followup|batch", "attribution_ok": true,
   "fact_source_ok": true, "should_reply": true, "style": "natural|cute|awkward",
   "person": "..."}
]
未提供文件时使用仓库内置的保守样例（只用于自测脚本与回归，不代表人工确认数据）。
"""
import argparse
import json
import sys
from pathlib import Path

DEFAULT_CASES = Path(__file__).resolve().parent.parent / 'examples' / 'chat_quality_cases.example.json'


def summarize(rows):
    total = len(rows)
    def rate(key):
        values = [r.get(key) for r in rows if isinstance(r.get(key), bool)]
        return round(sum(1 for v in values if v) / len(values), 4) if values else None
    active = [r for r in rows if r.get('trigger') in ('gates', 'batch', 'followup')
              and isinstance(r.get('should_reply'), bool)]
    styles = {}
    for r in rows:
        style = str(r.get('style') or '').strip()
        if style:
            styles[style] = styles.get(style, 0) + 1
    return {
        'total': total,
        'attribution_accuracy': rate('attribution_ok'),
        'fact_source_accuracy': rate('fact_source_ok'),
        'proactive_reply_precision': (
            round(sum(1 for r in active if r['should_reply']) / len(active), 4)
            if active else None),
        'style_preferences': styles,
    }


def load(path):
    with open(path, encoding='utf-8') as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError('cases must be a list')
    return [row for row in data if isinstance(row, dict)]


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线聊天质量统计')
    parser.add_argument('--cases', default=str(DEFAULT_CASES))
    parser.add_argument('--json', action='store_true', dest='as_json')
    args = parser.parse_args(argv)
    try:
        rows = load(args.cases)
    except (OSError, ValueError) as error:
        print('读取用例失败: %s' % error, file=sys.stderr)
        return 2
    report = summarize(rows)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print('样本数: %d' % report['total'])
        print('人物归属正确率: %s' % report['attribution_accuracy'])
        print('事实来源正确率: %s' % report['fact_source_accuracy'])
        print('主动插话合理率: %s' % report['proactive_reply_precision'])
        print('风格偏好统计: %s' % json.dumps(report['style_preferences'], ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

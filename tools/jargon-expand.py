#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把黑话词库扩充到目标条数：离线批处理历史聊天记录，抽取后合并。

不直接写生产文件：
  1. 抽取结果先写 --out（jsonl，一条一行），可随时中断续跑；
  2. 跑完用 --merge 合并进 jargon.json（合并时重读最新文件，避免和 bot 的学习线程互相覆盖）。

用法：
  python3 tools/jargon-expand.py --max-calls 200 [--target 1000]
  python3 tools/jargon-expand.py --merge
"""
import argparse
import glob
import json
import os
import re
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = './data/logs'
JARGON = './data/jargon.json'
OUT = '/tmp/jargon-new.jsonl'
KEY_FILE = './data/key'
API = 'https://api.deepseek.com/chat/completions'

PROMPT = (
    '下面是一个 QQ 群的真实聊天片段。找出其中圈内人懂、外人可能不懂的黑话、新词或梗，最多 6 个。'
    '只要真正的黑话/网络梗，不要普通词、人名、网址、表情、语气词。'
    '只输出 JSON 数组，每项 {"term":"词","meaning":"一句话解释"}；没有就输出 []。'
)


def term_key(value):
    return re.sub(r'\s+', '', str(value or '')).lower()


def read_key():
    with open(KEY_FILE, encoding='utf-8') as handle:
        return handle.read().strip()


def call_llm(key, sample):
    payload = {
        'model': 'deepseek-chat',
        'messages': [
            {'role': 'system', 'content': PROMPT},
            {'role': 'user', 'content': sample},
        ],
        'temperature': 0.3,
        'max_tokens': 600,
    }
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(API, data=body, headers={
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + key,
    })
    with urllib.request.urlopen(request, timeout=90) as response:
        data = json.loads(response.read().decode('utf-8', 'replace'))
    text = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end <= start:
        return []
    try:
        items = json.loads(text[start:end + 1])
    except ValueError:
        return []
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        term = str(item.get('term') or '').strip()
        meaning = str(item.get('meaning') or '').strip()
        if not term or not meaning:
            continue
        if len(term) < 2 or len(term) > 12 or len(meaning) > 200:
            continue
        out.append({'term': term, 'meaning': meaning})
    return out


def load_existing():
    try:
        with open(JARGON, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {'items': []}
    keys = set()
    for item in data.get('items') or []:
        if not isinstance(item, dict):
            continue
        keys.add(term_key(item.get('term')))
        for alias in item.get('aliases') or []:
            keys.add(term_key(alias))
    return data, keys


def read_streams(days):
    """按群把历史消息拼成一条流，返回 {gid: [(name, text)]}。"""
    files = sorted(glob.glob(os.path.join(LOG_DIR, 'chat-*.jsonl')))
    if days:
        files = files[-int(days):]
    streams = {}
    speakers = set()
    for path in files:
        with open(path, encoding='utf-8', errors='ignore') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('role') == 'assistant':
                    continue
                gid = str(row.get('key') or row.get('group_id') or '')
                text = str(row.get('text') or '').strip()
                if not gid or len(text) < 3 or text.startswith('/'):
                    continue
                who = str(row.get('name') or '?')
                speakers.add(term_key(who))
                streams.setdefault(gid, []).append((who, text[:160]))
    try:
        with open('./data/group-chat.json', encoding='utf-8') as handle:
            allowed = {str(x) for x in (json.load(handle).get('groups') or [])}
    except (OSError, ValueError):
        allowed = set()
    if allowed:
        streams = {gid: rows for gid, rows in streams.items() if gid in allowed}
    return streams, speakers


def build_chunks(streams, size):
    """每个群切块，轮流排队，避免一次只吃一个群。"""
    queues = []
    for gid, rows in streams.items():
        for i in range(0, len(rows) - size // 2, size):
            part = rows[i:i + size]
            if len(part) < max(20, size // 3):
                continue
            queues.append((gid, part))
    # 按群的 chunk 编号交错：q[0], q[1]... 若群数量少自然交错不成问题
    out = []
    buckets = {}
    for gid, part in queues:
        buckets.setdefault(gid, []).append(part)
    for gid in sorted(buckets):
        for index, part in enumerate(buckets[gid]):
            out.append((index, gid, part))
    out.sort(key=lambda item: item[0])
    return [(gid, part) for _index, gid, part in out]


def do_extract(args):
    out_path = args.out
    key = read_key()
    stopwords = {'这个', '那个', '什么', '怎么', '为什么', '可以', '不是', '就是', '没有',
                 '现在', '今天', '明天', '昨天', '哈哈', '草', '离谱'}
    try:
        with open('./data/group-names.json', encoding='utf-8') as handle:
            group_names = {term_key(name) for name in (json.load(handle).get('names') or {}).values()}
    except (OSError, ValueError):
        group_names = set()
    data, seen = load_existing()
    start_count = len(data.get('items') or [])
    new_count = 0
    if os.path.exists(out_path):
        with open(out_path, encoding='utf-8') as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                tk = term_key(item.get('term'))
                if tk and tk not in seen:
                    seen.add(tk)
                    new_count += 1
    print('起始 %d 条，已有候选 %d 条，目标 %d' % (start_count, new_count, args.target), flush=True)
    streams, speakers = read_streams(args.days)
    total_msgs = sum(len(v) for v in streams.values())
    chunks = build_chunks(streams, args.chunk)
    print('日志 %d 条消息、%d 个群、%d 个片段' % (total_msgs, len(streams), len(chunks)), flush=True)
    calls = 0
    errors = 0
    with open(out_path, 'a', encoding='utf-8') as out:
        for gid, part in chunks:
            if calls >= args.max_calls:
                break
            if start_count + new_count >= args.target:
                break
            sample = '\n'.join('%s: %s' % (name, text) for name, text in part)
            calls += 1
            try:
                items = call_llm(key, sample)
            except Exception as error:
                errors += 1
                print('call %d gid=%s 失败: %s' % (calls, gid, error), flush=True)
                time.sleep(2)
                continue
            added = 0
            for item in items:
                tk = term_key(item['term'])
                if not tk or tk in seen:
                    continue
                if tk in speakers or tk in stopwords:
                    continue
                meaning = str(item.get('meaning') or '')
                if any(word in meaning for word in ('昵称', '外号', '群友的名字', '人名', '地名')):
                    continue
                if tk in group_names:
                    continue
                seen.add(tk)
                record = {'term': item['term'], 'meaning': item['meaning'],
                          'gid': gid, 'weight': 1, 'ts': int(time.time())}
                out.write(json.dumps(record, ensure_ascii=False) + '\n')
                out.flush()
                new_count += 1
                added += 1
            if calls % 10 == 0 or added:
                print('call %d gid=%s +%d（合计 %d/%d，错误 %d）'
                      % (calls, gid, added, start_count + new_count, args.target, errors), flush=True)
            time.sleep(args.sleep)
    print('抽取结束：calls=%d errors=%d 新增候选=%d 合计 %d'
          % (calls, errors, new_count, start_count + new_count), flush=True)


def do_merge(args):
    data, seen = load_existing()
    try:
        with open('./data/group-chat.json', encoding='utf-8') as handle:
            allowed = {str(x) for x in (json.load(handle).get('groups') or [])}
    except (OSError, ValueError):
        allowed = set()
    items = data.setdefault('items', [])
    start = len(items)
    added = 0
    if os.path.exists(args.out):
        with open(args.out, encoding='utf-8') as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                gid = str(item.get('gid') or '')
                if gid and allowed and gid not in allowed:
                    continue
                term = str(item.get('term') or '').strip()
                meaning = str(item.get('meaning') or '').strip()
                tk = term_key(term)
                if not term or not meaning or not tk or tk in seen:
                    continue
                seen.add(tk)
                items.append({'term': term, 'meaning': meaning,
                              'gid': str(item.get('gid') or ''),
                              'weight': float(item.get('weight') or 1),
                              'ts': int(item.get('ts') or time.time())})
                added += 1
                if len(items) >= args.target:
                    break
    tmp = JARGON + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, JARGON)
    print('合并完成：%d -> %d（新增 %d，上限 %d）' % (start, len(items), added, args.target), flush=True)


def main():
    parser = argparse.ArgumentParser(description='扩充黑话词库')
    parser.add_argument('--target', type=int, default=1000)
    parser.add_argument('--max-calls', type=int, default=200)
    parser.add_argument('--chunk', type=int, default=80)
    parser.add_argument('--days', type=int, default=0, help='只用最近 N 天，0=全部')
    parser.add_argument('--sleep', type=float, default=0.3)
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--merge', action='store_true', help='把候选合并进词库')
    args = parser.parse_args()
    if args.merge:
        do_merge(args)
    else:
        do_extract(args)


if __name__ == '__main__':
    main()

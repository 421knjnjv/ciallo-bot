"""OneBot v11 media helpers; forwarded contents are never live events."""
import re

_CQ = re.compile(r'\[CQ:([a-zA-Z0-9_]+)((?:,[^\]]*)?)\]')


def unescape(value):
    return value.replace('&#44;', ',').replace('&#91;', '[').replace('&#93;', ']').replace('&amp;', '&')


def segments(message):
    if isinstance(message, dict):
        message = [message]
    if isinstance(message, list):
        return [s for s in message if isinstance(s, dict) and isinstance(s.get('data'), dict)]
    if not isinstance(message, str):
        return []
    out, last = [], 0
    for match in _CQ.finditer(message):
        if match.start() > last:
            out.append({'type': 'text', 'data': {'text': unescape(message[last:match.start()])}})
        body = {}
        for part in match.group(2).lstrip(',').split(','):
            key, sep, value = part.partition('=')
            if sep:
                body[key] = unescape(value)
        out.append({'type': match.group(1), 'data': body})
        last = match.end()
    if last < len(message):
        out.append({'type': 'text', 'data': {'text': unescape(message[last:])}})
    return out


def image_meta(seg, source='direct'):
    data = seg.get('data') or {}
    # Different OneBot implementations use different image token fields.  Keep
    # a display URL and a separate file token: the latter is only passed to
    # get_image after the vision plugin has rejected it as a URL.
    url = (data.get('url') or data.get('file') or data.get('file_id')
           or data.get('file_name') or '')
    file = data.get('file') or data.get('file_id') or data.get('file_name') or ''
    summary = str(data.get('summary') or '')[:100]
    sticker = seg.get('type') == 'mface' or str(data.get('sub_type')) == '1' or any(x in summary for x in ('[动画表情]', '[表情]'))
    return {'kind': 'sticker' if sticker else 'image', 'sub_type': data.get('sub_type'),
            'summary': summary, 'url': str(url), 'file': str(file), 'source': source}


def forward_refs(message, source='direct'):
    return [dict(s['data'], source=source) for s in segments(message) if s.get('type') == 'forward']

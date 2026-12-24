"""Decode untrusted Markdown, JSON and Character Card v2 containers."""
import base64
import binascii
import json
import math
import re
import struct
import zlib

import yaml

from .validation import PNG_LIMIT, TEXT_LIMIT, PersonaError, inspect_tree

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}


def _unique(items):
    result = {}
    for key, value in items:
        if not isinstance(key, str) or key in result:
            raise ValueError()
        result[key] = value
    return result


def _finite(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError()
    return result


def json_object(raw):
    try:
        text = raw.decode('utf-8-sig')
        depth = 0
        quoted = escaped = False
        for ch in text:
            if quoted:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    quoted = False
            elif ch == '"':
                quoted = True
            elif ch in '[{':
                depth += 1
                if depth > 33:
                    raise PersonaError('TOO_LARGE')
            elif ch in ']}':
                depth -= 1
        return json.loads(text, object_pairs_hook=_unique,
                          parse_float=_finite, parse_constant=_finite)
    except PersonaError:
        raise
    except RecursionError:
        raise PersonaError('TOO_LARGE') from None
    except (UnicodeError, ValueError):
        raise PersonaError('JSON_INVALID') from None


class StrictYaml(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent) or self.peek_event().tag is not None:
            raise ValueError()
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep=deep))


def markdown(raw):
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeError:
        raise PersonaError('YAML_INVALID') from None
    if not text.strip():
        raise PersonaError('EMPTY')
    lines = text.splitlines(keepends=True)
    if lines[0].strip() != '---':
        return None, text
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == '---'), None)
    if end is None:
        raise PersonaError('YAML_INVALID')
    try:
        data = yaml.load(''.join(lines[1:end]), Loader=StrictYaml)
    except RecursionError:
        raise PersonaError('TOO_LARGE') from None
    except (yaml.YAMLError, ValueError):
        raise PersonaError('YAML_INVALID') from None
    body = ''.join(lines[end + 1:])
    if not isinstance(data, dict) or ('description' in data and body.strip()):
        raise PersonaError('SCHEMA_INVALID')
    if body.strip():
        data['description'] = body
    return data, None


def png_json(raw):
    if len(raw) > PNG_LIMIT:
        raise PersonaError('TOO_LARGE')
    if not raw.startswith(PNG_SIGNATURE):
        raise PersonaError('PNG_INVALID')
    pos = len(PNG_SIGNATURE)
    card = None
    image_data = False
    while pos + 12 <= len(raw):
        length, kind = struct.unpack_from('>I4s', raw, pos)
        end = pos + 8 + length
        if end + 4 > len(raw) or zlib.crc32(raw[pos + 4:end]) != struct.unpack_from('>I', raw, end)[0]:
            break
        body = raw[pos + 8:end]
        if pos == 8:
            if kind != b'IHDR' or length != 13:
                break
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', body)
            if (not width or not height or depth not in PNG_DEPTHS.get(color, ())
                    or compression != 0 or filtering != 0 or interlace not in (0, 1)):
                break
            if width * height > 16000000:
                raise PersonaError('TOO_LARGE')
        elif kind == b'IHDR':
            break
        if kind == b'IDAT':
            image_data = True
        if kind == b'tEXt' and body.partition(b'\0')[0] == b'chara':
            if card is not None or not body.startswith(b'chara\0'):
                break
            encoded = body[6:]
            if len(encoded) > 4 * ((TEXT_LIMIT + 2) // 3):
                raise PersonaError('TOO_LARGE')
            try:
                card = base64.b64decode(encoded, validate=True)
            except binascii.Error:
                break
            if base64.b64encode(card) != encoded:
                break
            if len(card) > TEXT_LIMIT:
                raise PersonaError('TOO_LARGE')
        pos = end + 4
        if kind == b'IEND':
            if length == 0 and pos == len(raw) and image_data and card:
                return json_object(card)
            break
    raise PersonaError('PNG_INVALID')


def convert_v2(raw, import_id):
    if not isinstance(raw, dict) or raw.get('spec') != 'chara_card_v2':
        raise PersonaError('FORMAT_UNSUPPORTED')
    if raw.get('spec_version') != '2.0':
        raise PersonaError('VERSION_UNSUPPORTED')
    source = raw.get('data')
    if not isinstance(source, dict):
        raise PersonaError('SCHEMA_INVALID')
    extensions = source.get('extensions', {})
    if not isinstance(extensions, dict):
        raise PersonaError('SCHEMA_INVALID')
    local = extensions.get('ciallo_bot', {})
    if not isinstance(local, dict):
        raise PersonaError('SCHEMA_INVALID')
    data = {key: source[key] for key in (
        'name', 'description', 'personality', 'scenario', 'system_prompt',
        'post_history_instructions', 'alternate_greetings', 'character_book') if key in source}
    data.update({key: local[key] for key in (
        'aliases', 'self_reference', 'owner_title', 'owner_aliases', 'style', 'behavior', 'avatar')
                 if key in local})
    data.update(schema_version='1.0', id=local.get('id', import_id), extensions=extensions,
                greeting=source.get('first_mes', ''))
    data['metadata'] = {target: source[key] for key, target in (
        ('creator', 'creator'), ('character_version', 'version'), ('creator_notes', 'notes'),
        ('tags', 'tags')) if key in source}
    example_text = source.get('mes_example', '')
    if not isinstance(example_text, str):
        raise PersonaError('SCHEMA_INVALID')
    inspect_tree({**raw, 'data': {**source, 'mes_example': re.sub(r'(?im)^\s*<START>\s*$', '', example_text)}})
    fallback = ''
    if example_text.strip():
        groups = []
        for group in re.split(r'(?im)^\s*<START>\s*$', example_text):
            if not group.strip():
                continue
            parts = re.split(r'(?im)^\s*\{\{(user|char)\}\}:\s*', group)
            if len(parts) < 3 or parts[0].strip():
                fallback = re.sub(r'(?im)^\s*<START>\s*$', '', example_text)[:8000]
                break
            groups.append({'messages': [
                {'role': 'user' if parts[i].lower() == 'user' else 'assistant',
                 'content': parts[i + 1].strip()} for i in range(1, len(parts), 2)]})
        if not fallback:
            data['examples'] = groups
    return data, fallback

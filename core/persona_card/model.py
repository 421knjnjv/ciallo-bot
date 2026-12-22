"""Immutable, validated persona data."""
from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Mapping
import re

VARIABLE = re.compile(r'\{\{\s*(char|user|original)\s*\}\}')


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(map(freeze, value))
    return value


@dataclass(frozen=True)
class PersonaCard:
    id: str
    name: str
    format: str
    schema_version: str
    fields: Mapping
    warnings: tuple = ()

    @property
    def names(self):
        return tuple(dict.fromkeys((self.name, *self.fields.get('aliases', ()))))

    @property
    def owner_title(self):
        return self.fields.get('owner_title') or '主人'

    def render(self, text, user='用户', original=None):
        values = {'char': self.name, 'user': user}
        if original is not None:
            values['original'] = original
        return VARIABLE.sub(lambda match: values.get(match[1], match[0]), text)

    def prompt(self, user='用户', material='', limit=10000):
        identity = ['角色：' + self.name]
        if self.fields.get('self_reference'):
            identity.append('自称：' + self.fields['self_reference'])
        identity.append('对配置指定的主人的称呼：' + self.owner_title)
        style = self.fields.get('style', {})
        parts = [self.fields.get(key, '') for key in
                 ('description', 'personality', 'scenario', 'system_prompt')]
        parts.append(style.get('instructions', ''))
        for key, label in [('preferred_phrases', '常用表达'), ('avoid_phrases', '避免表达')]:
            if style.get(key):
                parts.append(label + '：' + '、'.join(style[key]))
        for key, label in [('length', '长度'), ('emoji', '表情'), ('rewrite', '改写')]:
            if style.get(key) not in (None, 'inherit'):
                parts.append(label + '：' + style[key])
        for example in self.fields.get('examples', ()):
            parts.append('\n'.join(msg['role'] + ': ' + msg['content']
                                   for msg in example['messages']))
        parts.append(self.fields.get('example_text', ''))
        parts.extend(self.lore(material))
        rendered = self.render('\n\n'.join(filter(None, parts)), user, original='')
        return '\n'.join(identity) + '\n\n' + rendered[:max(0, limit)]

    def lore(self, material):
        book = self.fields.get('character_book', {})
        entries = book.get('entries', ())
        if not isinstance(entries, tuple):
            return ()
        found = []
        material = str(material).casefold()
        for entry in entries:
            if not isinstance(entry, Mapping) or not entry.get('enabled', True):
                continue
            keys = entry.get('keys', ())
            match = isinstance(keys, tuple) and any(
                isinstance(key, str) and key and key.casefold() in material for key in keys)
            content = entry.get('content')
            if isinstance(content, str) and (entry.get('constant') is True or match):
                order = entry.get('priority', entry.get('insertion_order', 0))
                found.append((order if type(order) is int else 0, content))
        result = []
        remaining = 2000
        for _, content in sorted(found, key=lambda item: item[0])[:8]:
            result.append(content[:remaining])
            remaining -= len(result[-1])
        return result

    def status(self):
        return {'status': 'loaded', 'id': self.id, 'name': self.name, 'format': self.format,
                'version': self.schema_version, 'warnings': list(self.warnings)}

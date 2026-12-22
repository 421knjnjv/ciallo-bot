"""Shared limits and strict schema validation."""
from functools import lru_cache
import json
import math
from pathlib import Path
import re

TEXT_LIMIT = 1024 * 1024
PNG_LIMIT = 10 * TEXT_LIMIT
ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}\Z')
PLACEHOLDER = re.compile(
    r'<(?:[A-Z][A-Z0-9_ -]*|(?:请|在此|示例|填写)[^<>]*)>|'
    r'\b(?:CHANGE_ME|REPLACE_ME|YOUR_[A-Z0-9_]+|TODO)\b')


class PersonaError(ValueError):
    def __init__(self, code):
        self.code = 'PERSONA_' + code
        super().__init__(self.code)


def inspect_tree(value, depth=0):
    if depth > 32:
        raise PersonaError('TOO_LARGE')
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise PersonaError('SCHEMA_INVALID')
            inspect_tree(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            inspect_tree(child, depth + 1)
    elif isinstance(value, str):
        if PLACEHOLDER.search(value):
            raise PersonaError('TEMPLATE_UNFILLED')
        if any(ord(char) < 32 and char not in '\n\r\t' or 0xd800 <= ord(char) <= 0xdfff
               for char in value):
            raise PersonaError('SCHEMA_INVALID')
    elif isinstance(value, float) and not math.isfinite(value):
        raise PersonaError('SCHEMA_INVALID')
    elif value is not None and type(value) not in (int, float, bool):
        raise PersonaError('SCHEMA_INVALID')


@lru_cache(maxsize=1)
def validator():
    from jsonschema import Draft202012Validator
    path = Path(__file__).resolve().parents[2] / 'schemas' / 'persona-card-v1.schema.json'
    return Draft202012Validator(json.loads(path.read_text(encoding='utf-8')))


def validate(data):
    inspect_tree(data)
    if not isinstance(data, dict):
        raise PersonaError('SCHEMA_INVALID')
    if 'schema_version' in data and data['schema_version'] != '1.0':
        raise PersonaError('VERSION_UNSUPPORTED')
    for error in validator().iter_errors(data):
        raise PersonaError('EMPTY' if error.validator == 'anyOf' else 'SCHEMA_INVALID')

"""Persona preflight, source selection and same-ID reload."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import stat
import threading

from .formats import convert_v2, json_object, markdown, png_json
from .model import PersonaCard, freeze
from .validation import ID, PNG_LIMIT, TEXT_LIMIT, PersonaError, validate

SUFFIXES = ('.md', '.json', '.png')


def _resolve(path):
    try:
        return path.resolve()
    except (ValueError, OSError, RuntimeError):
        raise PersonaError('PATH_INVALID') from None


def _read(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise PersonaError('PATH_INVALID')
            raw = handle.read(limit + 1)
    except FileNotFoundError:
        raise PersonaError('NOT_FOUND') from None
    except (ValueError, OSError) as error:
        if isinstance(error, PersonaError):
            raise
        raise PersonaError('PATH_INVALID') from None
    if len(raw) > limit:
        raise PersonaError('TOO_LARGE')
    if not raw.strip():
        raise PersonaError('EMPTY')
    return raw


def read_card(path, *, active=None, legacy_names=None):
    suffix = path.suffix.lower()
    if suffix not in SUFFIXES:
        raise PersonaError('FORMAT_UNSUPPORTED')
    raw = _read(path, PNG_LIMIT if suffix == '.png' else TEXT_LIMIT)
    kind = suffix[1:]
    warnings = []
    example_text = ''
    version = '1.0'
    import_id = active or path.stem
    if not ID.fullmatch(import_id):
        import_id = 'import-' + hashlib.sha256(path.stem.encode('utf-8')).hexdigest()[:20]
    if suffix == '.md':
        data, plain = markdown(raw)
        if plain is not None:
            if legacy_names is None:
                raise PersonaError('YAML_INVALID')
            if not isinstance(legacy_names, list) or not legacy_names:
                raise PersonaError('SCHEMA_INVALID')
            kind = 'legacy-markdown'
            data = {'schema_version': version, 'id': import_id, 'name': legacy_names[0],
                    'aliases': legacy_names[1:], 'description': plain}
    else:
        data = png_json(raw) if suffix == '.png' else json_object(raw)
        if suffix == '.png' or isinstance(data, dict) and 'spec' in data:
            data, example_text = convert_v2(data, import_id)
            kind = 'ccv2-' + kind
            version = '2.0'
            if example_text:
                warnings.append('CCV2_EXAMPLES_AS_TEXT')
            if 'character_book' in data:
                warnings.append('CCV2_BASIC_CHARACTER_BOOK')
    validate(data)
    if active is not None and data['id'] != active:
        raise PersonaError('SCHEMA_INVALID')
    if suffix == '.png':
        data['avatar'] = {'path': str(path), 'container': 'png'}
    elif 'avatar' in data:
        ref = data['avatar']['path']
        relative = Path(ref)
        if not ref or relative.is_absolute() or ':' in ref or not _resolve(
                path.parent / relative).is_relative_to(path.parent):
            raise PersonaError('PATH_INVALID')
    if example_text:
        data['example_text'] = example_text
    data['name'] = data['name'].strip()
    for key in ('aliases', 'owner_aliases'):
        if key in data:
            data[key] = list(dict.fromkeys(item.strip() for item in data[key]))
    for key in ('owner_title', 'self_reference'):
        if key in data:
            data[key] = data[key].strip()
    return PersonaCard(data['id'], data['name'], kind, version, freeze(data), tuple(warnings))


class PersonaService:
    def __init__(self, path, *, active=None, legacy_names=None):
        self._path = path
        self._active = active
        self._legacy_names = legacy_names
        self._lock = threading.Lock()
        self._snapshot = ContextVar('persona_snapshot', default=None)
        self._card = read_card(path, active=active, legacy_names=legacy_names)

    @property
    def card(self):
        return self._snapshot.get() or self._card

    @contextmanager
    def snapshot(self):
        card = self.card
        token = self._snapshot.set(card)
        try:
            yield card
        finally:
            self._snapshot.reset(token)

    def candidate(self, *, reload=False):
        with self._lock:
            if _resolve(self._path) != self._path:
                raise PersonaError('PATH_INVALID')
            card = read_card(self._path, active=self._active, legacy_names=self._legacy_names)
            if card.id != self._card.id:
                raise PersonaError('ID_CHANGED')
            if reload:
                self._card = card
            return card


def load(config):
    values = config.get('persona', {})
    if not isinstance(values, dict):
        raise PersonaError('SCHEMA_INVALID')
    for key in ('card', 'cards_dir', 'active', 'file'):
        if key in values and not isinstance(values[key], str):
            raise PersonaError('SCHEMA_INVALID')
    direct, directory, active, legacy = (values.get(key, '').strip()
                                         for key in ('card', 'cards_dir', 'active', 'file'))
    base = Path(config.path).absolute().parent
    if direct:
        return PersonaService(_resolve(base / direct))
    if directory or active:
        if not directory or not active:
            raise PersonaError('REQUIRED')
        if not ID.fullmatch(active):
            raise PersonaError('PATH_INVALID')
        root = _resolve(base / directory)
        try:
            options = [p for p in root.iterdir()
                       if p.stem == active and p.suffix.lower() in SUFFIXES]
        except FileNotFoundError:
            raise PersonaError('NOT_FOUND') from None
        except OSError:
            raise PersonaError('PATH_INVALID') from None
        if len(options) != 1:
            raise PersonaError('AMBIGUOUS' if options else 'NOT_FOUND')
        path = _resolve(options[0])
        if not path.is_relative_to(root):
            raise PersonaError('PATH_INVALID')
        return PersonaService(path, active=active)
    if legacy:
        data_dir = config.get('app.data_dir') or 'data'
        names = values.get('names') or []
        root = _resolve(Path(data_dir))
        relative = Path(legacy)
        if relative.is_absolute() or '..' in relative.parts:
            raise PersonaError('PATH_INVALID')
        path = _resolve(root / relative)
        if not path.is_relative_to(root):
            raise PersonaError('PATH_INVALID')
        return PersonaService(path, legacy_names=names)
    raise PersonaError('REQUIRED')


def snapshot_method(method):
    """Pin identity for the duration of a turn, including nested calls."""
    from functools import wraps

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        ctx = getattr(self, 'ctx', None)
        service = ctx.get('persona_card') if ctx is not None else None
        if service is None:
            return method(self, *args, **kwargs)
        with service.snapshot():
            return method(self, *args, **kwargs)
    return wrapped

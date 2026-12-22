"""Persona-scoped persistent paths for plugins that learn from conversations."""
import os

from .validation import PersonaError


def state_path(ctx, configured, default, *, legacy=None):
    service = ctx.get('persona_card')
    base = ctx.config.get('app.data_dir') or 'data'
    if service is None:
        return legacy if legacy is not None else os.path.join(base, configured or default)
    root = os.path.abspath(os.path.join(base, 'state', service.card.id))
    name = os.path.basename(os.path.normpath(configured or default))
    path = os.path.join(root, name)
    expected = os.path.join(os.path.realpath(base), 'state', service.card.id, name)
    if name in ('', '.', '..') or os.path.realpath(path) != expected:
        raise PersonaError('PATH_INVALID')
    return path

"""Reuse structural indexes and pure proofs in one read-only target analysis.

The scope is thread/task local and released on exit. It never keeps an editor
document or a prior game's analysis alive across requests. Native byte/flow
proofs run once per unchanged input/options; mutable results are copied at
their public boundary. Callers must not edit parsed instructions in this scope.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps


_ACTIVE = ContextVar('fvp_native_read_session', default=None)


@contextmanager
def native_read_session():
    if _ACTIVE.get() is not None:
        yield
        return
    token = _ACTIVE.set({})
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def shared_document_read(build):
    """Memoize a one-document structural read for the current scope only."""
    @wraps(build)
    def read(document):
        active = _ACTIVE.get()
        if active is None:
            return build(document)
        key = (build, id(document))
        if document.modified:
            active.pop(key, None)
            return build(document)
        cached = active.get(key)
        if (cached is not None and cached[0] is document
                and cached[1] is document.instructions
                and cached[2] == len(document.instructions)
                and cached[3] is document.original_bytes
                and cached[4] is document.header):
            return cached[5]
        value = build(document)
        active[key] = (document, document.instructions, len(document.instructions),
                       document.original_bytes, document.header, value)
        return value
    return read


def native_read_is_active(document):
    return _ACTIVE.get() is not None and not (
        document.modified or document.insertions or document.fixed_patches
        or document.overlay_text_relocations)


@shared_document_read
def _analysis_results(document):
    return {}


def memoized_native_read(document, key, build):
    """Share a pure analysis in this read only; callers copy mutable results.

    Keys include all analysis options. A bounded table avoids accumulating
    every specialized branch of a large script, and scope exit releases it.
    """
    if not native_read_is_active(document):
        return build()
    cache = _analysis_results(document)
    if key not in cache:
        value = build()
        if len(cache) >= 256:
            cache.pop(next(iter(cache)))
        cache[key] = value
    return cache[key]


@shared_document_read
def function_ranges(document):
    """Return instruction-index boundaries shared by all native adapters."""
    instructions = document.instructions
    starts = [index for index, item in enumerate(instructions)
              if item.mnemonic == 'init_stack']
    return tuple((start, starts[position+1] if position+1 < len(starts) else len(instructions))
                 for position, start in enumerate(starts))


@shared_document_read
def call_sites(document):
    sites = {}
    for index, item in enumerate(document.instructions):
        if item.mnemonic == 'call':
            sites.setdefault(int(item.operands.get('target', -1)), []).append(index)
    return {target:tuple(indexes) for target,indexes in sites.items()}


@shared_document_read
def instruction_offsets(document):
    return frozenset(item.offset for item in document.instructions)

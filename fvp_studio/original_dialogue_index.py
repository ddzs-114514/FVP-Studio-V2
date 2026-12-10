"""Shared full-HCB dialogue scanner for FVP story scripts.

Supports both FVP dialogue calling conventions without duplicating instruction
stack tracking or continuous-line grouping across games:

- Direct PRINT convention (e.g. Sakura, Moyu): ``push_string`` is passed
  directly to ``print_target``.
- Register-then-PRINT convention (e.g. Hoshimemo HD): ``push_string`` is
  passed to ``register_target``, and a subsequent ``print_target`` call emits
  the line.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .original_scene_import import _owned_source_call
from .original_performance import shake_targets

FULL_NUMBER_START = 1001

_LITERAL_PUSHES = frozenset(("push_i8", "push_i16", "push_i32", "push_f32"))
_UNARY_UNKNOWN_PUSHES = frozenset(("push_global", "push_stack", "push_return"))
_BINARY_UNKNOWN_OPS = frozenset(
    ("set_e", "set_ne", "set_g", "set_ge", "set_l", "set_le", "and", "or")
)

# One lookup per instruction instead of a chain of mnemonic comparisons.
# Any mnemonic not listed here clears the literal stack (kind 0).
(_K_OTHER, _K_LITERAL, _K_CALL, _K_STRING, _K_NIL, _K_UNARY, _K_BINARY,
 _K_TRUE, _K_FALSE, _K_NEG, _K_ADD, _K_SUB, _K_POP_GLOBAL) = range(13)
_OP_KINDS = {
    **dict.fromkeys(_LITERAL_PUSHES, _K_LITERAL),
    **dict.fromkeys(_UNARY_UNKNOWN_PUSHES, _K_UNARY),
    **dict.fromkeys(_BINARY_UNKNOWN_OPS, _K_BINARY),
    "call": _K_CALL,
    "push_string": _K_STRING,
    "push_nil": _K_NIL,
    "push_true": _K_TRUE,
    "push_false": _K_FALSE,
    "neg": _K_NEG,
    "add": _K_ADD,
    "sub": _K_SUB,
    "pop_global": _K_POP_GLOBAL,
}


@dataclass(frozen=True)
class DialogueConvention:
    """Calling-convention descriptor for scanning one FVP game's story scripts."""

    print_target: int
    register_target: int | None = None
    text_arg_index: int = 0
    number_start: int = FULL_NUMBER_START
    watched_globals: frozenset[int] = frozenset()
    string_args_as_slot_only: bool = False
    verify_active_calls: bool = False


@dataclass(frozen=True)
class ScannedLine:
    """One dialogue/narration line grouped with its preceding source calls."""

    number: int
    section: str
    function_offset: int
    text: str
    text_slot_offset: int
    resolved_text_offset: int
    registration_offset: int | None
    print_call_offset: int
    start_offset: int
    end_offset: int
    calls: list[dict[str, Any]]


def section_label(index: int, function_offset: int) -> str:
    """Build a unique, deterministic section label for one story function."""
    return f"S{index:02d}(0x{function_offset:X})"


def discover_story_functions(
    functions: Sequence[Any],
    convention: DialogueConvention,
) -> list[Any]:
    """Return story functions in HCB order that follow the given convention."""
    print_target = convention.print_target
    register_target = convention.register_target
    if register_target is not None:
        return [
            f
            for f in functions
            if print_target in f.calls and register_target in f.calls
        ]
    return [f for f in functions if print_target in f.calls]


def _default_row(line: ScannedLine) -> dict[str, Any]:
    source: dict[str, Any] = {
        "function_offset": line.function_offset,
        "text_slot_offset": line.text_slot_offset,
        "resolved_text_offset": line.resolved_text_offset,
        "print_call_offset": line.print_call_offset,
        "start_offset": line.start_offset,
        "end_offset": line.end_offset,
    }
    if line.registration_offset is not None:
        source["registration_offset"] = line.registration_offset
    return {
        "number": line.number,
        "section": line.section,
        "text": line.text,
        "speaker": "",
        "source": source,
        "functions": {"source_ref": {"calls": line.calls}},
    }


def scan_dialogue_lines(
    story_functions: Sequence[Any],
    by_start: Mapping[int, Any],
    convention: DialogueConvention,
    *,
    read_string: Callable[[Any], tuple[str, int]] | None = None,
    active_bytes: bytes | None = None,
    on_call: Callable[[dict[str, Any], list[list[Any]]], None] | None = None,
    build_row: Callable[[ScannedLine], dict[str, Any]] | None = None,
    error_type: type[Exception] = ValueError,
) -> list[dict[str, Any]]:
    """Scan all story functions with a shared literal stack and line grouper."""
    rows: list[dict[str, Any]] = []
    number = convention.number_start
    shakes = shake_targets(by_start)
    print_target = convention.print_target
    register_target = convention.register_target
    text_arg_idx = convention.text_arg_index
    watched_globals = convention.watched_globals
    slot_only = convention.string_args_as_slot_only
    verify_calls = convention.verify_active_calls and active_bytes is not None
    active_len = len(active_bytes) if active_bytes is not None else 0
    text_target = register_target if register_target is not None else print_target
    kinds_get = _OP_KINDS.get

    unknown = object()
    for sec_idx, func in enumerate(story_functions, 1):
        label = section_label(sec_idx, func.start)
        calls: list[dict[str, Any]] = []
        stack: list[Any] = []
        writes: list[list[Any]] = []
        source_start = func.start
        pending_text: tuple[str, int, int, int] | None = None

        for ins in func.instructions:
            kind = kinds_get(ins.mnemonic, _K_OTHER)
            if kind == _K_LITERAL:
                stack.append(ins.operands["value"])
            elif kind == _K_CALL:
                offset = ins.offset
                raw = ins.raw
                end = offset + ins.size
                if verify_calls and (
                    not 0 <= offset < active_len
                    or not active_bytes.startswith(raw, offset)
                ):
                    raise error_type(
                        f"原作调用点 0x{offset:X} 与 clean 控制流不一致"
                    )
                target = ins.operands["target"]
                tf = by_start.get(target)
                nargs = tf.args if tf is not None else len(stack)
                if nargs <= len(stack):
                    raw_args = stack[-nargs:] if nargs else []
                else:
                    raw_args = [unknown] * (nargs - len(stack)) + stack

                is_text_call = target == text_target
                slot: int | None = None
                resolved_off: int | None = None
                line_text = ""
                # Every element is an immutable atom or a dict built here for
                # this call alone, so the call can own the list without a copy.
                clean_args: list[Any] = []
                dynamic: list[int] | None = None
                for idx_a, a in enumerate(raw_args):
                    if a is unknown:
                        clean_args.append(None)
                        if dynamic is None:
                            dynamic = [idx_a]
                        else:
                            dynamic.append(idx_a)
                    elif type(a) is tuple:
                        # push_string entry: (text, slot offset, resolved offset)
                        if is_text_call and idx_a == text_arg_idx:
                            line_text, slot, resolved_off = a
                            clean_args.append({"text_slot_offset": slot})
                        elif slot_only:
                            clean_args.append({"text_slot_offset": a[1]})
                        else:
                            clean_args.append(a[0])
                    else:
                        clean_args.append(a)

                call = _owned_source_call(ins, clean_args)
                if dynamic is not None:
                    call['dynamicArguments'] = dynamic
                elif target in shakes:
                    call['presentation'] = 'shake'
                if on_call is not None:
                    on_call(call, writes)
                elif writes:
                    writes.clear()
                calls.append(call)
                stack.clear()

                if register_target is not None:
                    if target == register_target:
                        if slot is not None and resolved_off is not None:
                            pending_text = (line_text, slot, resolved_off, ins.offset)
                    elif target == print_target:
                        if pending_text is not None:
                            p_text, p_slot, p_resolved, p_reg = pending_text
                            line = ScannedLine(
                                number=number,
                                section=label,
                                function_offset=func.start,
                                text=p_text,
                                text_slot_offset=p_slot,
                                resolved_text_offset=p_resolved,
                                registration_offset=p_reg,
                                print_call_offset=ins.offset,
                                start_offset=source_start,
                                end_offset=end,
                                calls=calls,
                            )
                            rows.append(
                                build_row(line)
                                if build_row is not None
                                else _default_row(line)
                            )
                            number += 1
                        calls = []
                        writes = []
                        pending_text = None
                        source_start = end
                else:
                    if target == print_target:
                        if slot is not None and resolved_off is not None:
                            line = ScannedLine(
                                number=number,
                                section=label,
                                function_offset=func.start,
                                text=line_text,
                                text_slot_offset=slot,
                                resolved_text_offset=resolved_off,
                                registration_offset=None,
                                print_call_offset=ins.offset,
                                start_offset=source_start,
                                end_offset=end,
                                calls=calls,
                            )
                            rows.append(
                                build_row(line)
                                if build_row is not None
                                else _default_row(line)
                            )
                            number += 1
                        calls = []
                        writes = []
                        source_start = end
            elif kind == _K_STRING:
                if read_string is not None:
                    text, resolved = read_string(ins)
                else:
                    text, resolved = ins.text, ins.offset
                stack.append((text, ins.offset, resolved))
            elif kind == _K_NIL:
                stack.append(None)
            elif kind == _K_UNARY:
                stack.append(unknown)
            elif kind == _K_OTHER:
                stack.clear()
            elif kind == _K_BINARY:
                if len(stack) >= 2:
                    stack[-2:] = [unknown]
            elif kind == _K_TRUE:
                stack.append(True)
            elif kind == _K_FALSE:
                stack.append(False)
            elif kind == _K_NEG:
                if stack and type(stack[-1]) in (int, float):
                    stack[-1] = -stack[-1]
            elif kind == _K_ADD:
                if len(stack) >= 2 and type(stack[-1]) is int and type(stack[-2]) is int:
                    stack[-2:] = [stack[-2] + stack[-1]]
                elif len(stack) >= 2:
                    stack[-2:] = [unknown]
            elif kind == _K_SUB:
                if len(stack) >= 2 and type(stack[-1]) is int and type(stack[-2]) is int:
                    stack[-2:] = [stack[-2] - stack[-1]]
                elif len(stack) >= 2:
                    stack[-2:] = [unknown]
            else:  # _K_POP_GLOBAL
                gid = ins.operands["value"]
                val = stack.pop() if stack else None
                if gid in watched_globals and type(val) is int:
                    writes.append([gid, val])
                stack.clear()

    return rows

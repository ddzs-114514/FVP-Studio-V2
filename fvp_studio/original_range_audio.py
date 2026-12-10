"""Incremental audio editing for Hoshimemo HD original lines 158--210.

This module operates strictly on immutable HCB bytes in memory.  It reuses
:func:`fvp_studio.original_scene_import._extract_scene` for fingerprint-gated
source extraction and the audited Hoshimemo HD audio ABI from
:mod:`fvp_studio.hoshimemo_scene_hook` (and verified argument conventions from
:mod:`fvp_studio.native_audio`).

Design invariants:
- Never overwrite ``REGISTER_TEXT`` (``0x4F429``), ``PRINT_TEXT``
  (``0x50345``), ``push_string`` text slots, portrait call sites, or the
  ``SPEAK`` ``CALL`` instruction itself (which prior visual hooks in
  :mod:`fvp_studio.original_basic_compile` may already redirect).
- Prefer in-place edits of exclusive audio arguments or exclusive audio
  ``CALL`` sites.
- On dialogue lines (which carry an exclusive 5-byte ``push_i32`` voice ID
  argument before ``SPEAK``), voice replacement is a pure 5-byte in-place
  edit; voice removal (``""``) and/or BGM/SE injection when no exclusive
  BGM/SE call exists on that line uses a 5-byte ``JMP`` trampoline at that
  exclusive voice argument slot (after proving an empty operand stack).
- On narration lines without an exclusive audio call, voice addition and
  BGM/SE edits fail closed with a Chinese :class:`ValueError` rather than
  occupying text or portrait calls.
- All prior edits already present in ``payload`` are preserved byte-for-byte.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import struct
from typing import Any

from .hcb import HcbDocument, Instruction, parse_bytes
from .hoshimemo_scene_hook import (
    HOSHIMEMO_SCENE_HOOK_ABI,
    _arguments,
    _call,
    _jump,
)
from .original_import import CLEAN_SHA256, MAX_HCB_BYTES, SUPPORTED
from .original_scene_import import (
    APPLY_PORTRAIT_TARGET,
    BUBBLE_TARGET,
    CLEAR_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    PORTRAIT_TARGET,
    PRINT_TEXT,
    REGISTER_TEXT,
    SCENE_END_LINE,
    SCENE_START_LINE,
    SPEAKER_WRAPPERS,
    _extract_scene,
)


SCHEMA = "fvp-studio-v2.original-range-audio.v1"
MAX_PAYLOAD_BYTES = MAX_HCB_BYTES * 2

BGM_PLAY_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.bgm_play_target
BGM_STOP_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.bgm_stop_target
SE_PLAY_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.se_play_target
SE_STOP_ALL_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.se_stop_all_target

_AUDIO_TARGETS = {
    BGM_PLAY_TARGET: ("bgm_play", 5),
    BGM_STOP_TARGET: ("bgm_stop", 1),
    SE_PLAY_TARGET: ("se_play", 4),
    SE_STOP_ALL_TARGET: ("se_stop", 1),
}
_ALLOWED_FIELDS = frozenset({"voice", "bgm", "se"})
_LITERAL_PUSHES = frozenset({"push_i8", "push_i16", "push_i32", "push_f32"})
_BINARY_OPS = frozenset({
    "add", "sub", "mul", "div", "mod", "bit_test",
    "and", "or", "set_e", "set_ne", "set_g", "set_ge", "set_l", "set_le",
})
_PORTRAIT_EVENT_KINDS = frozenset({
    "portrait_show", "portrait_hide", "portrait_apply", "portrait_bubble",
})
_PORTRAIT_TARGETS = frozenset({
    PORTRAIT_TARGET,
    CLEAR_PORTRAIT_TARGET,
    APPLY_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    BUBBLE_TARGET,
})
_MAX_U32 = 0xFFFFFFFF


class OriginalRangeAudioError(ValueError):
    """Raised when an original-range audio request cannot be safely compiled."""


@dataclass(frozen=True)
class _FunctionInfo:
    start: int
    end: int
    args: int
    locals: int
    instructions: tuple[Instruction, ...]


@dataclass(frozen=True)
class _PureAudioWrapper:
    target: int
    kind: str  # "bgm_play" | "bgm_stop" | "se_play" | "se_stop"
    arity: int
    callee: int
    fixed_id: int | None = None
    id_arg_index: int | None = None


@dataclass(frozen=True)
class _ArgSpan:
    value: Any
    start: int
    end: int
    instructions: tuple[Instruction, ...]

    @property
    def raw(self) -> bytes:
        return b"".join(item.raw for item in self.instructions)


@dataclass(frozen=True)
class _AudioCallSite:
    offset: int
    target: int
    kind: str  # "bgm_play" | "bgm_stop" | "se_play" | "se_stop"
    arity: int
    is_direct: bool
    arg_spans: tuple[_ArgSpan, ...]
    literal_id: int | None
    stack_depth_before_call: int | None


@dataclass(frozen=True)
class _SpeakerCallSite:
    offset: int
    target: int
    arg0: _ArgSpan
    voice_id: int
    stack_depth_before_arg0: int | None
    arg0_at_statement_boundary: bool


@dataclass(frozen=True)
class _LineAnalysis:
    line: int
    start_offset: int
    end_offset: int
    speaker_call: _SpeakerCallSite | None
    bgm_calls: tuple[_AudioCallSite, ...]
    se_calls: tuple[_AudioCallSite, ...]
    protected_ranges: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class _PatchWindow:
    offset: int
    expected: bytes
    replacement: bytes
    reason: str


@dataclass(frozen=True)
class _CleanIndex:
    document: HcbDocument
    functions: dict[int, _FunctionInfo]
    wrappers: dict[int, _PureAudioWrapper]
    control_targets: frozenset[int]
    bgm_ids: tuple[int, ...]
    se_ids: tuple[int, ...]
    all_voice_ids: frozenset[int]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_bytes(value: Any, label: str) -> bytes:
    if type(value) is not bytes:
        raise OriginalRangeAudioError(f"{label} 必须是不可变的 bytes")
    if not 8 <= len(value) <= MAX_PAYLOAD_BYTES:
        raise OriginalRangeAudioError(f"{label} 大小不在有效范围内")
    return value


def _validate_pair(active: bytes, clean: bytes) -> tuple[str, tuple[dict[str, Any], ...]]:
    _require_bytes(active, "active")
    _require_bytes(clean, "clean")
    if len(active) > MAX_HCB_BYTES or len(clean) > MAX_HCB_BYTES:
        raise OriginalRangeAudioError("源 HCB 大小超过读取上限")
    active_sha = _sha256(active)
    if active_sha not in SUPPORTED or _sha256(clean) != CLEAN_SHA256:
        raise OriginalRangeAudioError("源 HCB 未通过 Hoshimemo HD 指纹校验")
    rows = _extract_scene(active, clean)
    return active_sha, rows


def _split_functions(document: HcbDocument) -> dict[int, _FunctionInfo]:
    instructions = document.instructions
    starts = [
        idx for idx, ins in enumerate(instructions)
        if ins.mnemonic == "init_stack"
    ]
    functions: dict[int, _FunctionInfo] = {}
    for pos, start_idx in enumerate(starts):
        end_idx = starts[pos + 1] if pos + 1 < len(starts) else len(instructions)
        body = tuple(instructions[start_idx:end_idx])
        head = body[0]
        end_offset = body[-1].offset + body[-1].size
        functions[head.offset] = _FunctionInfo(
            start=head.offset,
            end=end_offset,
            args=int(head.operands["args"]),
            locals=int(head.operands["locals"]),
            instructions=body,
        )
    return functions


def _collect_control_targets(document: HcbDocument) -> frozenset[int]:
    targets: set[int] = {int(document.header.entry_point)}
    for ins in document.instructions:
        if ins.opcode in (0x02, 0x06, 0x07):
            targets.add(int(ins.operands["target"]))
        elif ins.address_role == "thread_start_function_pointer":
            targets.add(int(ins.operands["value"]))
    return frozenset(targets)


def _is_se_play_mode(value: Any) -> bool:
    if value is None or value is True:
        return True
    return type(value) is int and value == 1


def _discover_pure_audio_wrappers(
    functions: dict[int, _FunctionInfo],
) -> dict[int, _PureAudioWrapper]:
    wrappers: dict[int, _PureAudioWrapper] = {}
    for start, info in functions.items():
        if start in _AUDIO_TARGETS:
            continue
        body = info.instructions
        if len(body) < 3 or body[-1].mnemonic != "ret":
            continue
        call_ins = body[-2]
        if call_ins.mnemonic != "call":
            continue
        callee = int(call_ins.operands["target"])
        if callee not in _AUDIO_TARGETS:
            continue
        callee_kind, callee_arity = _AUDIO_TARGETS[callee]
        pushed: list[tuple[str, Any]] = []
        valid = True
        for ins in body[1:-2]:
            op = ins.mnemonic
            if op in _LITERAL_PUSHES:
                pushed.append(("lit", ins.operands["value"]))
            elif op == "push_nil":
                pushed.append(("lit", None))
            elif op == "push_true":
                pushed.append(("lit", True))
            elif op == "neg" and pushed and pushed[-1][0] == "lit" and isinstance(pushed[-1][1], (int, float)) and not isinstance(pushed[-1][1], bool):
                pushed[-1] = ("lit", -pushed[-1][1])
            elif op == "push_stack":
                slot = int(ins.operands["value"])
                if not -(info.args + 1) <= slot <= -2:
                    valid = False
                    break
                pushed.append(("arg", slot + info.args + 1))
            elif op == "nop":
                continue
            else:
                valid = False
                break
        if not valid or len(pushed) != callee_arity:
            continue
        if callee_kind == "bgm_play":
            arg0_kind, arg0_val = pushed[0]
            fixed_id = arg0_val if arg0_kind == "lit" and type(arg0_val) is int and arg0_val > 0 else None
            id_arg_index = arg0_val if arg0_kind == "arg" else None
            wrappers[start] = _PureAudioWrapper(
                target=start,
                kind="bgm_play",
                arity=info.args,
                callee=callee,
                fixed_id=fixed_id,
                id_arg_index=id_arg_index,
            )
        elif callee_kind == "bgm_stop":
            wrappers[start] = _PureAudioWrapper(
                target=start,
                kind="bgm_stop",
                arity=info.args,
                callee=callee,
            )
        elif callee_kind == "se_play":
            mode_kind, mode_val = pushed[2]
            if mode_kind != "lit":
                continue
            if mode_val == -1:
                wrappers[start] = _PureAudioWrapper(
                    target=start,
                    kind="se_stop",
                    arity=info.args,
                    callee=callee,
                )
            elif _is_se_play_mode(mode_val):
                arg0_kind, arg0_val = pushed[0]
                fixed_id = arg0_val if arg0_kind == "lit" and type(arg0_val) is int and arg0_val > 0 else None
                id_arg_index = arg0_val if arg0_kind == "arg" else None
                wrappers[start] = _PureAudioWrapper(
                    target=start,
                    kind="se_play",
                    arity=info.args,
                    callee=callee,
                    fixed_id=fixed_id,
                    id_arg_index=id_arg_index,
                )
        elif callee_kind == "se_stop":
            wrappers[start] = _PureAudioWrapper(
                target=start,
                kind="se_stop",
                arity=info.args,
                callee=callee,
            )
    return wrappers


def _discover_speaker_prefix_targets(
    functions: dict[int, _FunctionInfo],
) -> frozenset[int]:
    """Collect verified 3-arg speaker wrappers in the contiguous entry prefix."""
    targets: set[int] = set(SPEAKER_WRAPPERS)
    for start in sorted(functions):
        info = functions[start]
        if (
            info.args not in (3, 5)
            or info.locals != 0
            or any(ins.mnemonic == "syscall" for ins in info.instructions)
        ):
            break
        if info.args == 3:
            targets.add(start)
    return frozenset(targets)


def _extract_bgm_switch_ids(info: _FunctionInfo) -> set[int]:
    """Read exact positive arg0 == literal comparisons in 0x56C8C."""
    ids: set[int] = set()
    body = info.instructions
    for idx in range(len(body) - 3):
        a, b, c, d = body[idx : idx + 4]
        if (
            a.mnemonic == "push_stack"
            and a.operands.get("value") == -6
            and b.mnemonic in ("push_i8", "push_i16", "push_i32")
            and c.mnemonic == "set_e"
            and d.mnemonic == "jz"
        ):
            val = b.operands.get("value")
            if type(val) is int and val > 0:
                ids.add(val)
    return ids


@lru_cache(maxsize=2)
def _build_clean_index(clean: bytes) -> _CleanIndex:
    document = parse_bytes(clean, encoding="sjis")
    functions = _split_functions(document)
    for target, (_kind, expected_args) in _AUDIO_TARGETS.items():
        if target is None or target not in functions:
            raise OriginalRangeAudioError("原作音频目标函数入口缺失，无法编译声音")
        if functions[target].args != expected_args:
            raise OriginalRangeAudioError(
                f"原作音频函数 0x{target:X} 参数数量与已验证 ABI 不符"
            )
    for target in SPEAKER_WRAPPERS:
        info = functions.get(target)
        if info is None or info.args != 3 or info.locals != 0:
            raise OriginalRangeAudioError(
                f"原作说话人包装函数 0x{target:X} 与已验证 ABI 不符"
            )

    wrappers = _discover_pure_audio_wrappers(functions)
    # These two original calls also mark their tracks as heard. They are not
    # pure forwarding wrappers, but each takes exactly one volume argument.
    for addr, track in ((0x36773, 13), (0x367DC, 18)):
        wrappers[addr] = _PureAudioWrapper(addr, "bgm_play", 1, BGM_PLAY_TARGET, track)
    speaker_targets = _discover_speaker_prefix_targets(functions)
    control_targets = _collect_control_targets(document)

    bgm_ids: set[int] = _extract_bgm_switch_ids(functions[BGM_PLAY_TARGET])
    se_ids: set[int] = set()
    all_voice_ids: set[int] = set()

    for info in functions.values():
        local_targets = {
            int(ins.operands["target"])
            for ins in info.instructions
            if ins.mnemonic in ("jmp", "jz")
        }
        pushes: list[Any] = []
        for ins in info.instructions:
            if ins.offset in local_targets:
                pushes.clear()
            op = ins.mnemonic
            if op == "init_stack":
                pushes.clear()
            elif op in _LITERAL_PUSHES:
                pushes.append(ins.operands["value"])
            elif op == "push_nil":
                pushes.append(None)
            elif op == "push_true":
                pushes.append(True)
            elif op == "push_string":
                pushes.append(ins.text)
            elif op == "neg" and pushes and isinstance(pushes[-1], (int, float)) and not isinstance(pushes[-1], bool):
                pushes[-1] = -pushes[-1]
            elif op == "call":
                target = int(ins.operands["target"])
                if target == BGM_PLAY_TARGET and len(pushes) == 5:
                    if type(pushes[0]) is int and pushes[0] > 0:
                        bgm_ids.add(pushes[0])
                elif target == SE_PLAY_TARGET and len(pushes) == 4:
                    if (
                        type(pushes[0]) is int
                        and pushes[0] > 0
                        and _is_se_play_mode(pushes[2])
                    ):
                        se_ids.add(pushes[0])
                elif target in wrappers:
                    wrapper = wrappers[target]
                    if wrapper.kind == "bgm_play":
                        if wrapper.fixed_id is not None:
                            bgm_ids.add(wrapper.fixed_id)
                        elif wrapper.id_arg_index is not None and len(pushes) == wrapper.arity:
                            val = pushes[wrapper.id_arg_index]
                            if type(val) is int and val > 0:
                                bgm_ids.add(val)
                    elif wrapper.kind == "se_play":
                        if wrapper.fixed_id is not None:
                            se_ids.add(wrapper.fixed_id)
                        elif wrapper.id_arg_index is not None and len(pushes) == wrapper.arity:
                            val = pushes[wrapper.id_arg_index]
                            if type(val) is int and val > 0:
                                se_ids.add(val)
                elif target in speaker_targets and len(pushes) == 3:
                    if type(pushes[0]) is int and pushes[0] > 0:
                        all_voice_ids.add(pushes[0])
                pushes.clear()
            elif op == "nop":
                continue
            else:
                pushes.clear()

    return _CleanIndex(
        document=document,
        functions=functions,
        wrappers=wrappers,
        control_targets=control_targets,
        bgm_ids=tuple(sorted(bgm_ids)),
        se_ids=tuple(sorted(se_ids)),
        all_voice_ids=frozenset(all_voice_ids),
    )


def _verify_runtime_functions_untouched(
    index: _CleanIndex,
    active: bytes,
    clean: bytes,
    payload: bytes | None = None,
) -> None:
    for target in _AUDIO_TARGETS:
        info = index.functions[target]
        clean_slice = clean[info.start : info.end]
        if active[info.start : info.end] != clean_slice:
            raise OriginalRangeAudioError(
                f"active 中音频函数 0x{target:X} 与 clean 不一致"
            )
        if payload is not None and payload[info.start : info.end] != clean_slice:
            raise OriginalRangeAudioError(
                f"payload 中音频函数 0x{target:X} 已被修改，拒绝增量编译"
            )
    for target in SPEAKER_WRAPPERS:
        info = index.functions[target]
        active_slice = active[info.start : info.end]
        if payload is not None and payload[info.start : info.end] != active_slice:
            raise OriginalRangeAudioError(
                f"payload 中说话人函数 0x{target:X} 已被修改，拒绝增量编译"
            )


def _scene_voice_ids(rows: tuple[dict[str, Any], ...]) -> list[str]:
    selected = rows[SCENE_START_LINE - 1 : SCENE_END_LINE]
    ids: set[int] = set()
    for row in selected:
        raw = row.get("voice_id")
        if isinstance(raw, str) and raw.isascii() and raw.isdigit():
            val = int(raw)
            if val > 0:
                ids.add(val)
    return [str(val) for val in sorted(ids)]


def audio_options(active: bytes, clean: bytes) -> dict[str, list[str]]:
    """Return real original selectable audio asset IDs for lines 158--210.

    Returns a dict with keys ``'voice'``, ``'bgm'``, and ``'se'``.  Original
    and mute/silent entries are intentionally omitted so the UI layer can add
    them directly.
    """
    _active_sha, rows = _validate_pair(active, clean)
    index = _build_clean_index(clean)
    _verify_runtime_functions_untouched(index, active, clean)
    return {
        "voice": _scene_voice_ids(rows),
        "bgm": [str(item) for item in index.bgm_ids],
        "se": [str(item) for item in index.se_ids],
    }


@lru_cache(maxsize=2)
def _active_header_end(active: bytes, encoding: str) -> int:
    active_doc = parse_bytes(active, encoding=encoding)
    return len(active) - len(active_doc.header.trailing)


def _analyze_line(
    index: _CleanIndex,
    row: dict[str, Any],
) -> _LineAnalysis:
    line_num = int(row["number"])
    source = row["source"]
    start_offset = int(source["start_offset"])
    end_offset = int(source["end_offset"])
    instructions = index.document.instructions

    start_idx = bisect_left(instructions, start_offset, key=lambda item: item.offset)
    if start_idx >= len(instructions) or instructions[start_idx].offset != start_offset:
        raise OriginalRangeAudioError(f"第 {line_num} 句源码起始位移未对齐指令边界")

    line_ins: list[Instruction] = []
    idx = start_idx
    while idx < len(instructions) and instructions[idx].offset < end_offset:
        line_ins.append(instructions[idx])
        idx += 1
    if not line_ins or line_ins[-1].offset + line_ins[-1].size != end_offset:
        raise OriginalRangeAudioError(f"第 {line_num} 句源码结束位移未对齐指令边界")

    # Determine whether operand stack starts provably empty at start_offset.
    stack_depth: int | None = None
    if start_idx > 0:
        prev = instructions[start_idx - 1]
        if prev.mnemonic == "call" and prev.operands.get("target") == PRINT_TEXT:
            stack_depth = 0

    internal_targets: set[int] = {
        int(ins.operands["target"])
        for ins in line_ins
        if ins.mnemonic in ("jmp", "jz")
    }
    target_depths: dict[int, int | None] = {}

    def record_target_depth(target: int, depth: int | None) -> None:
        if target not in target_depths:
            target_depths[target] = depth
        elif target_depths[target] != depth:
            target_depths[target] = None

    # Build protected ranges from source metadata and call classification.
    protected: list[tuple[int, int]] = []
    reg_off = int(source["registration_offset"])
    print_off = int(source["print_call_offset"])
    text_slot = int(source["text_slot_offset"])
    protected.append((reg_off, reg_off + 5))
    protected.append((print_off, print_off + 5))
    protected.append((text_slot, text_slot + 5))
    speaker_call_off = source.get("speaker_call_offset")
    if speaker_call_off is not None:
        protected.append((int(speaker_call_off), int(speaker_call_off) + 5))

    row_calls_by_offset = {
        int(call["offset"]): call
        for call in row["functions"]["source_ref"]["calls"]
    }

    arg_stack: list[_ArgSpan] = []
    depth_before: dict[int, int | None] = {}
    speaker_site: _SpeakerCallSite | None = None
    bgm_calls: list[_AudioCallSite] = []
    se_calls: list[_AudioCallSite] = []

    for ins in line_ins:
        if ins.offset in internal_targets:
            if ins.offset in target_depths and target_depths[ins.offset] == stack_depth:
                stack_depth = target_depths[ins.offset]
            else:
                stack_depth = None
            arg_stack.clear()
        elif ins.offset in index.control_targets:
            # External branch/call landing inside the line invalidates linear depth.
            stack_depth = None
            arg_stack.clear()

        depth_before[ins.offset] = stack_depth
        op = ins.mnemonic

        if op == "push_string":
            protected.append((ins.offset, ins.offset + ins.size))
            arg_stack.append(_ArgSpan({"text_slot_offset": ins.offset}, ins.offset, ins.offset + ins.size, (ins,)))
            if stack_depth is not None:
                stack_depth += 1
        elif op in _LITERAL_PUSHES:
            arg_stack.append(_ArgSpan(ins.operands["value"], ins.offset, ins.offset + ins.size, (ins,)))
            if stack_depth is not None:
                stack_depth += 1
        elif op == "push_nil":
            arg_stack.append(_ArgSpan(None, ins.offset, ins.offset + ins.size, (ins,)))
            if stack_depth is not None:
                stack_depth += 1
        elif op == "push_true":
            arg_stack.append(_ArgSpan(True, ins.offset, ins.offset + ins.size, (ins,)))
            if stack_depth is not None:
                stack_depth += 1
        elif op == "neg" and arg_stack and isinstance(arg_stack[-1].value, (int, float)) and not isinstance(arg_stack[-1].value, bool):
            top = arg_stack[-1]
            arg_stack[-1] = _ArgSpan(
                -top.value,
                top.start,
                ins.offset + ins.size,
                top.instructions + (ins,),
            )
            if stack_depth is not None and stack_depth < 1:
                stack_depth = None
        elif op in ("push_global", "push_stack", "push_global_table", "push_local_table", "push_top", "push_return"):
            arg_stack.clear()
            if stack_depth is not None:
                stack_depth += 1
        elif op in ("pop_global", "pop_stack"):
            arg_stack.clear()
            if stack_depth is not None:
                stack_depth = stack_depth - 1 if stack_depth >= 1 else None
        elif op in _BINARY_OPS:
            arg_stack.clear()
            if stack_depth is not None:
                stack_depth = stack_depth - 1 if stack_depth >= 2 else None
        elif op == "call":
            target = int(ins.operands["target"])
            spans = tuple(arg_stack)
            arg_stack.clear()

            row_call = row_calls_by_offset.get(ins.offset)
            if (
                target in _PORTRAIT_TARGETS
                or target in (REGISTER_TEXT, PRINT_TEXT)
                or (row_call is not None and row_call.get("event_kind") in _PORTRAIT_EVENT_KINDS)
            ):
                protected.append((ins.offset, ins.offset + ins.size))

            if speaker_call_off is not None and ins.offset == int(speaker_call_off):
                if (
                    target not in SPEAKER_WRAPPERS
                    or len(spans) != 3
                    or type(spans[0].value) is not int
                    or [spans[1].value, spans[2].value] != [-1, None]
                ):
                    raise OriginalRangeAudioError(
                        f"第 {line_num} 句说话人调用参数与已验证结构不一致"
                    )
                arg0 = spans[0]
                arg0_idx = bisect_left(instructions, arg0.start, key=lambda item: item.offset)
                prev_mnemonic = instructions[arg0_idx - 1].mnemonic if arg0_idx > 0 else None
                at_stmt_boundary = prev_mnemonic in {
                    "call", "pop_global", "pop_stack", "jmp", "jz", "init_stack",
                }
                speaker_site = _SpeakerCallSite(
                    offset=ins.offset,
                    target=target,
                    arg0=arg0,
                    voice_id=arg0.value,
                    stack_depth_before_arg0=depth_before.get(arg0.start),
                    arg0_at_statement_boundary=at_stmt_boundary,
                )
            elif target == BGM_PLAY_TARGET:
                lit_id = spans[0].value if len(spans) == 5 and type(spans[0].value) is int and spans[0].value > 0 else None
                bgm_calls.append(_AudioCallSite(
                    offset=ins.offset,
                    target=target,
                    kind="bgm_play",
                    arity=5,
                    is_direct=True,
                    arg_spans=spans,
                    literal_id=lit_id,
                    stack_depth_before_call=stack_depth,
                ))
            elif target == BGM_STOP_TARGET:
                bgm_calls.append(_AudioCallSite(
                    offset=ins.offset,
                    target=target,
                    kind="bgm_stop",
                    arity=1,
                    is_direct=True,
                    arg_spans=spans,
                    literal_id=None,
                    stack_depth_before_call=stack_depth,
                ))
            elif target == SE_PLAY_TARGET:
                if len(spans) == 4 and spans[2].value in (-1, 0):
                    se_calls.append(_AudioCallSite(
                        offset=ins.offset,
                        target=target,
                        kind="se_stop",
                        arity=4,
                        is_direct=True,
                        arg_spans=spans,
                        literal_id=None,
                        stack_depth_before_call=stack_depth,
                    ))
                elif len(spans) == 4 and _is_se_play_mode(spans[2].value):
                    lit_id = spans[0].value if type(spans[0].value) is int and spans[0].value > 0 else None
                    se_calls.append(_AudioCallSite(
                        offset=ins.offset,
                        target=target,
                        kind="se_play",
                        arity=4,
                        is_direct=True,
                        arg_spans=spans,
                        literal_id=lit_id,
                        stack_depth_before_call=stack_depth,
                    ))
            elif target == SE_STOP_ALL_TARGET:
                se_calls.append(_AudioCallSite(
                    offset=ins.offset,
                    target=target,
                    kind="se_stop",
                    arity=1,
                    is_direct=True,
                    arg_spans=spans,
                    literal_id=None,
                    stack_depth_before_call=stack_depth,
                ))
            elif target in index.wrappers:
                wrapper = index.wrappers[target]
                lit_id = wrapper.fixed_id
                if lit_id is None and wrapper.id_arg_index is not None and len(spans) == wrapper.arity:
                    cand = spans[wrapper.id_arg_index].value
                    if type(cand) is int and cand > 0:
                        lit_id = cand
                site = _AudioCallSite(
                    offset=ins.offset,
                    target=target,
                    kind=wrapper.kind,
                    arity=wrapper.arity,
                    is_direct=False,
                    arg_spans=spans,
                    literal_id=lit_id,
                    stack_depth_before_call=stack_depth,
                )
                if wrapper.kind.startswith("bgm_"):
                    bgm_calls.append(site)
                else:
                    se_calls.append(site)

            callee = index.functions.get(target)
            if callee is None:
                stack_depth = None
            elif stack_depth is not None:
                stack_depth = stack_depth - callee.args if stack_depth >= callee.args else None
        elif op == "syscall":
            arg_stack.clear()
            sid = int(ins.operands["id"])
            syscalls = index.document.header.syscalls
            if 0 <= sid < len(syscalls) and stack_depth is not None:
                argc = int(syscalls[sid].args)
                stack_depth = stack_depth - argc if stack_depth >= argc else None
            else:
                stack_depth = None
        elif op == "jz":
            arg_stack.clear()
            if stack_depth is not None:
                stack_depth = stack_depth - 1 if stack_depth >= 1 else None
            record_target_depth(int(ins.operands["target"]), stack_depth)
        elif op == "jmp":
            arg_stack.clear()
            record_target_depth(int(ins.operands["target"]), stack_depth)
            stack_depth = None
        elif op == "nop":
            continue
        else:
            arg_stack.clear()
            stack_depth = None

    if speaker_call_off is not None and speaker_site is None:
        raise OriginalRangeAudioError(f"第 {line_num} 句缺少已核验的说话人调用点")

    return _LineAnalysis(
        line=line_num,
        start_offset=start_offset,
        end_offset=end_offset,
        speaker_call=speaker_site,
        bgm_calls=tuple(bgm_calls),
        se_calls=tuple(se_calls),
        protected_ranges=tuple(protected),
    )


def _encode_inplace_int(span: _ArgSpan, value: int) -> bytes | None:
    if len(span.instructions) != 1:
        return None
    ins = span.instructions[0]
    if ins.opcode == 0x0C and -0x80 <= value <= 0x7F:
        return b"\x0C" + struct.pack("<b", value)
    if ins.opcode == 0x0B and -0x8000 <= value <= 0x7FFF:
        return b"\x0B" + struct.pack("<h", value)
    if ins.opcode == 0x0A and -0x80000000 <= value <= 0x7FFFFFFF:
        return b"\x0A" + struct.pack("<i", value)
    return None


def _push_stack(slot: int) -> bytes:
    if not -128 <= slot <= 127:
        raise OriginalRangeAudioError(f"栈槽位移超出 i8 范围：{slot}")
    return b"\x10" + struct.pack("<b", slot)


def _init_stack(args: int, locals_count: int = 0) -> bytes:
    if not (0 <= args <= 255 and 0 <= locals_count <= 255):
        raise OriginalRangeAudioError("辅助函数栈帧参数越界")
    return bytes((0x01, args, locals_count))


def _emit_bgm_code(bgm_value: str) -> bytes:
    if bgm_value == "":
        return _arguments([0]) + _call(BGM_STOP_TARGET)
    return _arguments([int(bgm_value), 0, 1, 100, 1]) + _call(BGM_PLAY_TARGET)


def _emit_se_code(se_value: str) -> bytes:
    if se_value == "":
        return _arguments([0]) + _call(SE_STOP_ALL_TARGET)
    return _arguments([int(se_value), None, 1, 100]) + _call(SE_PLAY_TARGET)


def _ranges_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def _validate_edits(
    edits: Any,
    index: _CleanIndex,
    scene_voice_ids: list[str],
) -> dict[int, dict[str, str]]:
    if not isinstance(edits, Mapping):
        raise OriginalRangeAudioError("edits 必须是以句号为键的字典")
    bgm_set = {str(x) for x in index.bgm_ids}
    se_set = {str(x) for x in index.se_ids}
    voice_set = {str(x) for x in index.all_voice_ids} | set(scene_voice_ids)

    normalized: dict[int, dict[str, str]] = {}
    for line_key, raw_spec in edits.items():
        if type(line_key) is not int:
            raise OriginalRangeAudioError(f"edits 句号键必须是整数，收到 {line_key!r}")
        if not SCENE_START_LINE <= line_key <= SCENE_END_LINE:
            raise OriginalRangeAudioError(
                f"句号 {line_key} 超出已验证的原作范围 {SCENE_START_LINE}～{SCENE_END_LINE}"
            )
        if not isinstance(raw_spec, Mapping):
            raise OriginalRangeAudioError(f"第 {line_key} 句的音频编辑项必须是字典")
        unknown = sorted(str(k) for k in raw_spec.keys() if k not in _ALLOWED_FIELDS)
        if unknown:
            raise OriginalRangeAudioError(
                f"第 {line_key} 句包含不支持的音频字段：{', '.join(unknown)}"
            )
        entry: dict[str, str] = {}
        for field in ("voice", "bgm", "se"):
            if field not in raw_spec or raw_spec[field] is None:
                continue
            val = raw_spec[field]
            if type(val) is not str:
                raise OriginalRangeAudioError(f"第 {line_key} 句的 {field} 必须是字符串")
            if val != "":
                if field == "voice" and val not in voice_set:
                    raise OriginalRangeAudioError(
                        f"第 {line_key} 句的配音资源 {val!r} 不是已核验的原作配音 ID"
                    )
                if field == "bgm" and val not in bgm_set:
                    raise OriginalRangeAudioError(
                        f"第 {line_key} 句的音乐资源 {val!r} 不是已核验的原作 BGM ID"
                    )
                if field == "se" and val not in se_set:
                    raise OriginalRangeAudioError(
                        f"第 {line_key} 句的音效资源 {val!r} 不是已核验的原作音效 ID"
                    )
            entry[field] = val
        if entry:
            normalized[line_key] = entry
    return normalized


class _HelperPool:
    def __init__(self, candidate: bytearray):
        self.candidate = candidate
        self.cache: dict[tuple[Any, ...], int] = {}

    def append_unique(self, key: tuple[Any, ...], body: bytes) -> int:
        if key in self.cache:
            return self.cache[key]
        addr = len(self.candidate)
        if addr + len(body) > _MAX_U32:
            raise OriginalRangeAudioError("增量音频代码超出 HCB u32 寻址上限")
        self.candidate.extend(body)
        self.cache[key] = addr
        return addr

    def append_raw(self, body: bytes) -> int:
        addr = len(self.candidate)
        if addr + len(body) > _MAX_U32:
            raise OriginalRangeAudioError("增量音频代码超出 HCB u32 寻址上限")
        self.candidate.extend(body)
        return addr


def _build_call_adapter(
    helpers: _HelperPool,
    call: _AudioCallSite,
    *,
    primary_value: str | None,
    extra_bgm: str | None = None,
    extra_se: str | None = None,
) -> int:
    """Emit a clean EOF function replacing one exclusive original audio CALL."""
    key = (
        "audio-call-adapter",
        call.kind,
        call.target,
        call.arity,
        call.is_direct,
        primary_value,
        extra_bgm,
        extra_se,
    )
    if key in helpers.cache:
        return helpers.cache[key]

    body = bytearray(_init_stack(call.arity, 0))
    if primary_value is None:
        # Replay the original audio call with all original arguments intact.
        for slot in range(-(call.arity + 1), -1):
            body.extend(_push_stack(slot))
        body.extend(_call(call.target))
    elif call.kind.startswith("bgm_"):
        if primary_value == "":
            body.extend(_emit_bgm_code(""))
        elif call.target in (0x36773, 0x367DC):
            wrapper = {13: 0x36773, 18: 0x367DC}.get(int(primary_value))
            if wrapper is None:
                raise OriginalRangeAudioError("原作同时更新曲目鉴赏记录，此处仅支持已确认的音乐 13、18。")
            body.extend(_push_stack(-2) + _call(wrapper))
        elif call.kind == "bgm_play" and call.is_direct and call.arity == 5:
            body.extend(_arguments([int(primary_value)]))
            for slot in (-5, -4, -3, -2):
                body.extend(_push_stack(slot))
            body.extend(_call(BGM_PLAY_TARGET))
        else:
            body.extend(_emit_bgm_code(primary_value))
    else:
        if primary_value == "":
            body.extend(_emit_se_code(""))
        elif call.kind == "se_play" and call.is_direct and call.arity == 4:
            body.extend(_arguments([int(primary_value)]))
            for slot in (-4, -3, -2):
                body.extend(_push_stack(slot))
            body.extend(_call(SE_PLAY_TARGET))
        else:
            body.extend(_emit_se_code(primary_value))

    if extra_bgm is not None:
        body.extend(_emit_bgm_code(extra_bgm))
    if extra_se is not None:
        body.extend(_emit_se_code(extra_se))
    body.append(0x04)  # ret
    return helpers.append_unique(key, bytes(body))


def apply_audio(
    payload: bytes,
    active: bytes,
    clean: bytes,
    edits: dict[int, dict[str, str]],
) -> bytes:
    """Incrementally apply voice/BGM/SE edits for lines 158--210 onto ``payload``.

    ``payload`` may already contain text, expression, portrait, background, CG,
    camera, or transition edits built on top of ``active``.  Existing edits are
    preserved byte-for-byte; any conflict or unsafe site raises a Chinese
    :class:`ValueError`.
    """
    _require_bytes(payload, "payload")
    active_sha, rows = _validate_pair(active, clean)
    if len(payload) < len(active):
        raise OriginalRangeAudioError("payload 短于 active，不能视为有效的增量候选 HCB")
    if payload[:4] != active[:4]:
        raise OriginalRangeAudioError("payload 的 HCB 头部偏移与 active 不一致")

    descriptor = struct.unpack_from("<I", active)[0]
    header_end = _active_header_end(active, SUPPORTED[active_sha])
    if not 4 <= descriptor <= header_end <= len(active):
        raise OriginalRangeAudioError("源 HCB 描述区边界校验失败")
    if payload[descriptor:header_end] != active[descriptor:header_end]:
        raise OriginalRangeAudioError("payload 的入口描述区与 active 不一致，拒绝修改")

    index = _build_clean_index(clean)
    _verify_runtime_functions_untouched(index, active, clean, payload)
    normalized_edits = _validate_edits(edits, index, _scene_voice_ids(rows))
    if not normalized_edits:
        return payload

    rows_by_line = {
        int(row["number"]): row
        for row in rows[SCENE_START_LINE - 1 : SCENE_END_LINE]
    }
    analyses: dict[int, _LineAnalysis] = {
        line: _analyze_line(index, rows_by_line[line])
        for line in sorted(normalized_edits)
    }

    all_protected: list[tuple[int, int]] = []
    for line in range(SCENE_START_LINE, SCENE_END_LINE + 1):
        row = rows_by_line[line]
        src = row["source"]
        all_protected.append((int(src["registration_offset"]), int(src["registration_offset"]) + 5))
        all_protected.append((int(src["print_call_offset"]), int(src["print_call_offset"]) + 5))
        all_protected.append((int(src["text_slot_offset"]), int(src["text_slot_offset"]) + 5))
        if "speaker_call_offset" in src:
            off = int(src["speaker_call_offset"])
            all_protected.append((off, off + 5))
        for call in row["functions"]["source_ref"]["calls"]:
            if (
                call.get("target") in _PORTRAIT_TARGETS
                or call.get("event_kind") in _PORTRAIT_EVENT_KINDS
            ):
                off = int(call["offset"])
                all_protected.append((off, off + 5))
    for analysis in analyses.values():
        all_protected.extend(analysis.protected_ranges)

    candidate = bytearray(payload)
    helpers = _HelperPool(candidate)
    windows: list[_PatchWindow] = []

    def queue_patch(offset: int, expected: bytes, replacement: bytes, reason: str, line_num: int) -> None:
        size = len(expected)
        if size == 0 or len(replacement) != size:
            raise OriginalRangeAudioError(f"第 {line_num} 句音频补丁长度不匹配")
        end = offset + size
        if not 4 <= offset < end <= descriptor:
            raise OriginalRangeAudioError(f"第 {line_num} 句音频补丁越出代码区")
        if any(offset < target < end for target in index.control_targets):
            raise OriginalRangeAudioError(
                f"第 {line_num} 句 0x{offset:X} 存在内部跳转目标，拒绝修改"
            )
        for p_start, p_end in all_protected:
            if _ranges_overlap(offset, end, p_start, p_end):
                raise OriginalRangeAudioError(
                    f"第 {line_num} 句 0x{offset:X} 与受保护的台词/立绘/说话人调用重叠，拒绝覆盖"
                )
        for prev in windows:
            if _ranges_overlap(offset, end, prev.offset, prev.offset + len(prev.expected)):
                raise OriginalRangeAudioError(
                    f"第 {line_num} 句 0x{offset:X} 存在重叠的音频补丁窗口"
                )
        if clean[offset:end] != expected or active[offset:end] != expected:
            raise OriginalRangeAudioError(
                f"第 {line_num} 句 0x{offset:X} 的源字节与 clean/active 证据不一致"
            )
        if payload[offset:end] != expected:
            raise OriginalRangeAudioError(
                f"第 {line_num} 句 0x{offset:X} 已被先前改动占用，拒绝覆盖已有编辑"
            )
        windows.append(_PatchWindow(offset, expected, replacement, reason))

    for line_num, spec in sorted(normalized_edits.items()):
        analysis = analyses[line_num]
        req_voice = spec.get("voice")
        req_bgm = spec.get("bgm")
        req_se = spec.get("se")

        if req_bgm is not None and len(analysis.bgm_calls) > 1:
            raise OriginalRangeAudioError(
                f"第 {line_num} 句包含多个原作 BGM 调用，无法安全唯一映射 BGM 编辑"
            )
        if req_se is not None and len(analysis.se_calls) > 1:
            raise OriginalRangeAudioError(
                f"第 {line_num} 句包含多个原作音效调用，无法安全唯一映射音效编辑"
            )

        bgm_call = analysis.bgm_calls[0] if len(analysis.bgm_calls) == 1 else None
        se_call = analysis.se_calls[0] if len(analysis.se_calls) == 1 else None

        # Narration lines without speaker call must reject adding a voice.
        if analysis.speaker_call is None and req_voice is not None and req_voice != "":
            raise OriginalRangeAudioError(
                f"第 {line_num} 句为旁白句，原作没有独立的说话人/配音调用点，无法在不占用台词/立绘调用点的前提下添加配音"
            )

        # Determine where BGM and SE edits will be applied.
        bgm_handled = False
        se_handled = False
        carry_se_on_bgm = False
        carry_bgm_on_se = False

        if analysis.speaker_call is None:
            # Narration line: can only anchor on an existing exclusive audio call.
            if req_se is not None and se_call is None:
                if bgm_call is not None:
                    carry_se_on_bgm = True
                else:
                    raise OriginalRangeAudioError(
                        f"第 {line_num} 句为旁白句且原作没有独占音频调用点，无法在不占用台词/立绘调用点的前提下修改音效"
                    )
            if req_bgm is not None and bgm_call is None:
                if se_call is not None:
                    carry_bgm_on_se = True
                else:
                    raise OriginalRangeAudioError(
                        f"第 {line_num} 句为旁白句且原作没有独占音频调用点，无法在不占用台词/立绘调用点的前提下修改 BGM"
                    )

        # 1. Existing exclusive BGM call on this line.
        if bgm_call is not None and (req_bgm is not None or carry_se_on_bgm):
            extra_se = req_se if carry_se_on_bgm else None
            if req_bgm is not None and extra_se is None:
                if bgm_call.kind == "bgm_stop" and req_bgm == "":
                    bgm_handled = True
                elif bgm_call.kind == "bgm_play" and req_bgm != "" and bgm_call.literal_id == int(req_bgm):
                    bgm_handled = True
                elif (
                    bgm_call.kind == "bgm_play"
                    and bgm_call.is_direct
                    and req_bgm != ""
                    and len(bgm_call.arg_spans) == 5
                ):
                    encoded = _encode_inplace_int(bgm_call.arg_spans[0], int(req_bgm))
                    if encoded is not None:
                        arg0 = bgm_call.arg_spans[0]
                        queue_patch(arg0.start, arg0.raw, encoded, "in-place bgm id", line_num)
                        bgm_handled = True
            if not bgm_handled:
                adapter = _build_call_adapter(
                    helpers,
                    bgm_call,
                    primary_value=req_bgm,
                    extra_se=extra_se,
                )
                queue_patch(
                    bgm_call.offset,
                    _call(bgm_call.target),
                    _call(adapter),
                    "exclusive bgm call adapter",
                    line_num,
                )
                bgm_handled = True
                if extra_se is not None:
                    se_handled = True

        # 2. Existing exclusive SE call on this line.
        if se_call is not None and (req_se is not None or carry_bgm_on_se) and not se_handled:
            extra_bgm = req_bgm if carry_bgm_on_se else None
            if req_se is not None and extra_bgm is None:
                if se_call.kind == "se_stop" and req_se == "":
                    se_handled = True
                elif se_call.kind == "se_play" and req_se != "" and se_call.literal_id == int(req_se):
                    se_handled = True
                elif (
                    se_call.kind == "se_play"
                    and se_call.is_direct
                    and req_se != ""
                    and len(se_call.arg_spans) == 4
                ):
                    encoded = _encode_inplace_int(se_call.arg_spans[0], int(req_se))
                    if encoded is not None:
                        arg0 = se_call.arg_spans[0]
                        queue_patch(arg0.start, arg0.raw, encoded, "in-place se id", line_num)
                        se_handled = True
            if not se_handled:
                adapter = _build_call_adapter(
                    helpers,
                    se_call,
                    primary_value=req_se,
                    extra_bgm=extra_bgm,
                )
                queue_patch(
                    se_call.offset,
                    _call(se_call.target),
                    _call(adapter),
                    "exclusive se call adapter",
                    line_num,
                )
                se_handled = True
                if extra_bgm is not None:
                    bgm_handled = True

        # 3. Dialogue line voice arg0 slot: handles voice edits AND any BGM/SE
        #    edits on dialogue lines that have no pre-existing BGM/SE call.
        need_bgm_inject = req_bgm is not None and not bgm_handled
        need_se_inject = req_se is not None and not se_handled
        speaker = analysis.speaker_call

        if speaker is None:
            if need_bgm_inject or need_se_inject:
                raise OriginalRangeAudioError(
                    f"第 {line_num} 句缺少可安全挂接的独占音频位点"
                )
            continue

        voice_changed = (
            req_voice is not None
            and (req_voice == "" or int(req_voice) != speaker.voice_id)
        )
        if not voice_changed and not need_bgm_inject and not need_se_inject:
            continue

        arg0 = speaker.arg0
        if (
            len(arg0.instructions) != 1
            or arg0.instructions[0].opcode != 0x0A
            or arg0.end - arg0.start != 5
        ):
            raise OriginalRangeAudioError(
                f"第 {line_num} 句配音参数不是独占的五字节 push_i32 指令，拒绝修改"
            )

        if not need_bgm_inject and not need_se_inject and req_voice is not None and req_voice != "":
            # Pure 5-byte in-place voice ID replacement.
            replacement = b"\x0A" + struct.pack("<i", int(req_voice))
            queue_patch(arg0.start, arg0.raw, replacement, "in-place voice id", line_num)
        else:
            if need_bgm_inject or need_se_inject:
                depth = speaker.stack_depth_before_arg0
                if not speaker.arg0_at_statement_boundary or (depth is not None and depth != 0):
                    raise OriginalRangeAudioError(
                        f"第 {line_num} 句配音参数前的操作数栈未闭合，拒绝注入音乐/音效调用"
                    )
            stub = bytearray()
            if need_bgm_inject:
                assert req_bgm is not None
                stub.extend(_emit_bgm_code(req_bgm))
            if need_se_inject:
                assert req_se is not None
                stub.extend(_emit_se_code(req_se))
            if req_voice == "":
                stub.append(0x08)  # push_nil: keep speaker name, mute voice
            elif req_voice is not None:
                stub.extend(b"\x0A" + struct.pack("<i", int(req_voice)))
            else:
                stub.extend(arg0.raw)
            stub.extend(_jump(arg0.end))
            stub_addr = helpers.append_raw(bytes(stub))
            queue_patch(
                arg0.start,
                arg0.raw,
                _jump(stub_addr),
                "exclusive voice arg0 audio trampoline",
                line_num,
            )

    if not windows:
        return payload

    for item in windows:
        candidate[item.offset : item.offset + len(item.expected)] = item.replacement

    # Post-condition invariant: restoring only our declared windows must recover
    # the exact incoming payload (preserving every prior text/portrait/visual edit).
    restored = bytearray(candidate[: len(payload)])
    for item in windows:
        restored[item.offset : item.offset + len(item.expected)] = item.expected
    if bytes(restored) != payload:
        raise OriginalRangeAudioError("音频补丁窗口之外的 payload 字节发生意外变化")
    if candidate[:4] != active[:4] or candidate[descriptor:header_end] != active[descriptor:header_end]:
        raise OriginalRangeAudioError("音频编译破坏了 HCB 入口描述区")
    for p_start, p_end in all_protected:
        if candidate[p_start:p_end] != payload[p_start:p_end]:
            raise OriginalRangeAudioError("音频编译触碰了受保护的台词/立绘/说话人字节")

    return bytes(candidate)


__all__ = [
    "BGM_PLAY_TARGET",
    "BGM_STOP_TARGET",
    "OriginalRangeAudioError",
    "SCHEMA",
    "SE_PLAY_TARGET",
    "SE_STOP_ALL_TARGET",
    "apply_audio",
    "audio_options",
]

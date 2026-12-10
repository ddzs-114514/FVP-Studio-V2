"""Fail-closed original-timeline range skipping for Hoshimemo HD lines 158--210.

This module is memory-only and append-only: it accepts an already overlaid HCB
``payload`` together with the fingerprinted ``active`` and ``clean`` sources,
and returns a new HCB ``bytes`` image with the selected inclusive line range
``[start_line, end_line]`` skipped in-game without shifting any original code
addresses or corrupting surrounding routes.

Design principles:
1. Reuse :func:`fvp_studio.original_scene_import._extract_scene` as the single
   source-of-truth for line boundaries and call annotations in lines 158--210.
2. Never blindly jump over state/stage/music/portrait/camera side effects.
   Instead, run full-HCB control-flow checks (incoming/outgoing/internal jumps,
   returns, call/thread/entry targets), full-function CFG parameter-stack
   analysis on ``0x9A45B``, and strict per-instruction ``payload`` overlay
   verification.
3. Suppress dialogue display, speaker voice/name setup, and dialogue click-wait
   via exact 5-byte ``CALL`` replacements to balanced EOF stubs, while keeping
   verified stage, portrait, camera, and audio state calls executing in order
   and committing staged portrait transitions via ``0x620E6(1, Nil, Nil)`` +
   ``0x67507(Nil)`` at native commit points.
4. Any unaudited call, direct syscall, control-flow branch/return, unbalanced
   stack, return-value dependency, or conflicting prior hook inside the range
   fails closed with a specific Chinese :class:`ValueError`.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import deque
from dataclasses import dataclass
import hashlib
import struct
from typing import Any

from .hcb import HcbDocument, HcbError, Instruction, parse_bytes
from .original_import import (
    CLEAN_SHA256,
    MAX_HCB_BYTES,
    SUPPORTED,
    OriginalImportError,
)
from .original_scene_import import (
    APPLY_PORTRAIT_TARGET,
    BUBBLE_TARGET,
    CAMERA_PREPARE_TARGET,
    CLEAR_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    PRINT_TEXT,
    REGISTER_TEXT,
    SCENE_END_LINE,
    SCENE_FUNCTION_START,
    SCENE_START_LINE,
    SPEAKER_WRAPPERS,
    V3D_MOTION_TARGET,
    V3D_SET_TARGET,
    _BACKGROUND_CLEAR_CALLS,
    _discover_portrait_wrappers,
    _extract_scene,
    _function_instructions,
)


SCHEMA = "fvp-studio-v2.original-range-skip.v1"

# Source-verified Hoshimemo HD targets (validated dynamically against ``clean``).
TEXT_PREPARE_TARGET = 0x4F268       # function_4338_, 4 args -> 4483 + 4486
SPEAKER_PREPARE_TARGET = 0x4F1F3    # function_4337_, 2 args -> 4483 + 4486
PORTRAIT_WAIT_TARGET = 0x67507      # function_4486_, 1 arg (motion wait)
CLEAR_ALL_PORTRAITS_TARGET = 0x61E53  # function_4482_, 1 arg (clear all)
BG_CLEAR_HELPER_TARGET = 0x1AEFA    # function_926_, 2 args -> 4482(0)
THREAD_NEXT_TARGET = 0x37446        # 0 args, cooperative yield
V3D_MOTION_TEST_SYSCALL_ID = 145    # V3DMotionTest, 0 args

BGM_PLAY_TARGET = 0x56C8C           # function_4442_, 5 args
BGM_STOP_TARGET = 0x5731E           # function_4444_, 1 arg
SE_PLAY_TARGET = 0x566D6            # function_4435_, 4 args
SE_STOP_ALL_TARGET = 0x569DA        # function_4436_, 1 arg

_VERIFIED_ARITIES = {
    REGISTER_TEXT: 4,
    PRINT_TEXT: 0,
    TEXT_PREPARE_TARGET: 4,
    SPEAKER_PREPARE_TARGET: 2,
    COMMIT_PORTRAIT_TARGET: 3,
    APPLY_PORTRAIT_TARGET: 3,
    CLEAR_PORTRAIT_TARGET: 2,
    PORTRAIT_WAIT_TARGET: 1,
    BUBBLE_TARGET: 1,
    V3D_SET_TARGET: 4,
    V3D_MOTION_TARGET: 11,
    BGM_PLAY_TARGET: 5,
    BGM_STOP_TARGET: 1,
    SE_PLAY_TARGET: 4,
    SE_STOP_ALL_TARGET: 1,
    THREAD_NEXT_TARGET: 0,
    **{target: 3 for target in SPEAKER_WRAPPERS},
}

_AUDIO_TARGETS = frozenset({
    BGM_PLAY_TARGET,
    BGM_STOP_TARGET,
    SE_PLAY_TARGET,
    SE_STOP_ALL_TARGET,
})

_WRAPPER_ALLOWED_CALLEES = frozenset({
    BGM_PLAY_TARGET,
    BGM_STOP_TARGET,
    SE_PLAY_TARGET,
    SE_STOP_ALL_TARGET,
    V3D_SET_TARGET,
    V3D_MOTION_TARGET,
    CAMERA_PREPARE_TARGET,
    APPLY_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    PORTRAIT_WAIT_TARGET,
    CLEAR_PORTRAIT_TARGET,
    CLEAR_ALL_PORTRAITS_TARGET,
    BG_CLEAR_HELPER_TARGET,
    *_BACKGROUND_CLEAR_CALLS.keys(),
})

_PUSH_OPS = frozenset({
    "push_nil", "push_true", "push_i32", "push_i16", "push_i8",
    "push_f32", "push_string", "push_global", "push_stack", "push_return",
})
_BINARY_OPS = frozenset({
    "add", "sub", "mul", "div", "mod", "bit_test", "and", "or",
    "set_e", "set_ne", "set_g", "set_ge", "set_l", "set_le",
})
_LOCAL_SLOT_OPS = frozenset({
    "push_stack", "pop_stack", "push_local_table", "pop_local_table",
})

_MAX_PAYLOAD_BYTES = MAX_HCB_BYTES * 2
_MAX_U32 = 0xFFFFFFFF
_CALL_OPCODE = 0x02
_JMP_OPCODE = 0x06
_PUSH_STRING_OPCODE = 0x0E


class OriginalRangeSkipError(ValueError):
    """Raised when a selected original-timeline range cannot be safely skipped."""


@dataclass(frozen=True)
class _CallPatch:
    line: int
    offset: int
    original_target: int
    payload_raw: bytes
    stub_kind: str  # "noop" | "commit_portrait" | "camera_wait"
    arity: int
    reason: str


@dataclass(frozen=True)
class _SkipPlan:
    start_line: int
    end_line: int
    span_start: int
    span_end: int
    code_end: int
    descriptor_end: int
    mode: str
    patches: tuple[_CallPatch, ...]
    preserved_calls: tuple[dict[str, Any], ...]
    suppressed_calls: tuple[dict[str, Any], ...]
    external_start_jumps: tuple[dict[str, Any], ...]
    has_v3d_motion: bool
    has_portrait_commit: bool
    payload_prior_diffs: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]


def _fail(message: str) -> None:
    raise OriginalRangeSkipError(message)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _call_bytes(target: int) -> bytes:
    if type(target) is not int or not 0 <= target <= _MAX_U32:
        _fail(f"CALL 目标地址超出 u32 范围：0x{target:X}")
    return bytes((_CALL_OPCODE,)) + struct.pack("<I", target)


def _validate_inputs(
    payload: bytes,
    active: bytes,
    clean: bytes,
    start_line: int,
    end_line: int,
) -> tuple[str, tuple[dict[str, Any], ...]]:
    if type(payload) is not bytes or type(active) is not bytes or type(clean) is not bytes:
        _fail("payload、active、clean 必须都是不可变的 bytes")
    if not (8 <= len(clean) <= MAX_HCB_BYTES and 8 <= len(active) <= MAX_HCB_BYTES):
        _fail("active 或 clean 的大小超出 HCB 读取上限")
    if not (len(active) <= len(payload) <= _MAX_PAYLOAD_BYTES):
        _fail("payload 大小不合法（必须不短于 active 且不超过安全上限）")
    if type(start_line) is not int or type(end_line) is not int:
        _fail("start_line 与 end_line 必须是整数，不能是布尔值、小数或字符串")
    if not (SCENE_START_LINE <= start_line <= end_line <= SCENE_END_LINE):
        _fail(
            f"删除剧情段仅支持已验证的第 {SCENE_START_LINE}～{SCENE_END_LINE} 句"
            f"且要求 start_line <= end_line（收到 {start_line}～{end_line}）"
        )
    active_sha = _sha256(active)
    if active_sha not in SUPPORTED or _sha256(clean) != CLEAN_SHA256:
        _fail("active 或 clean 未通过 Hoshimemo HD HCB 指纹门禁，不会套用其他版本地址")
    try:
        rows = _extract_scene(active, clean)
    except OriginalImportError as exc:
        raise OriginalRangeSkipError(f"原作场景提取失败：{exc}") from exc
    return active_sha, rows


def _parse_and_check_headers(
    payload: bytes,
    active: bytes,
    clean: bytes,
    active_sha: str,
) -> tuple[HcbDocument, int, int]:
    try:
        clean_doc = parse_bytes(clean, encoding="sjis")
        active_doc = parse_bytes(active, encoding=SUPPORTED[active_sha])
    except HcbError as exc:
        raise OriginalRangeSkipError(f"HCB 解析失败：{exc}") from exc
    if clean_doc.warnings:
        _fail(f"clean HCB 含 {len(clean_doc.warnings)} 条解析警告，无法证明控制流完整性")

    code_end = struct.unpack_from("<I", active, 0)[0]
    clean_code_end = struct.unpack_from("<I", clean, 0)[0]
    if code_end != clean_code_end or code_end < 4 or code_end >= len(active):
        _fail("active 与 clean 的代码区结束位移 sysdesc_offset 不一致")

    descriptor_end = len(active) - len(active_doc.header.trailing)
    if not code_end <= descriptor_end <= len(active):
        _fail("active HCB 的 sysdesc 描述区边界无法验证")
    if payload[:4] != active[:4]:
        _fail("payload 的 sysdesc_offset 头部与 active 不一致，拒绝在已重排地址空间上叠加跳过")
    if payload[code_end:descriptor_end] != active[code_end:descriptor_end]:
        _fail("payload 的 sysdesc 入口/系统调用描述区与 active 不一致，拒绝叠加跳过")
    return clean_doc, code_end, descriptor_end


def _verify_native_abi(
    document: HcbDocument,
    by_offset: dict[int, Instruction],
    *,
    require_targets: set[int],
    require_camera_wait: bool,
) -> None:
    for target in sorted(require_targets):
        expected_args = _VERIFIED_ARITIES.get(target)
        ins = by_offset.get(target)
        if ins is None or ins.mnemonic != "init_stack":
            _fail(f"clean HCB 中缺少已验证函数入口 0x{target:X}")
        if expected_args is not None and ins.operands.get("args") != expected_args:
            _fail(
                f"函数 0x{target:X} 的入参个数为 {ins.operands.get('args')}，"
                f"与预期 {expected_args} 不符"
            )

    # Confirm the commit chain assumptions: 0x4F429 -> 0x4F268 -> (0x620E6, 0x67507),
    # and 0x4F1F3 -> (0x620E6, 0x67507).
    if COMMIT_PORTRAIT_TARGET in require_targets or PORTRAIT_WAIT_TARGET in require_targets:
        for fn_addr, label in (
            (TEXT_PREPARE_TARGET, "文本准备函数 0x4F268"),
            (SPEAKER_PREPARE_TARGET, "说话人准备函数 0x4F1F3"),
        ):
            body = _function_instructions(document, fn_addr)
            callees = {
                item.operands.get("target")
                for item in body
                if item.mnemonic == "call"
            }
            if COMMIT_PORTRAIT_TARGET not in callees or PORTRAIT_WAIT_TARGET not in callees:
                _fail(f"{label} 未闭合到 0x620E6/0x67507 立绘提交与等待链，拒绝构造替代提交桩")

    if require_camera_wait:
        syscalls = document.header.syscalls
        if (
            V3D_MOTION_TEST_SYSCALL_ID >= len(syscalls)
            or syscalls[V3D_MOTION_TEST_SYSCALL_ID].name != "V3DMotionTest"
            or syscalls[V3D_MOTION_TEST_SYSCALL_ID].args != 0
        ):
            _fail("clean HCB 的 syscall[145] 不是 0 入参的 V3DMotionTest，无法生成镜头等待桩")
        yield_ins = by_offset.get(THREAD_NEXT_TARGET)
        if yield_ins is None or yield_ins.mnemonic != "init_stack" or yield_ins.operands.get("args") != 0:
            _fail(f"clean HCB 的帧让出函数 0x{THREAD_NEXT_TARGET:X} ABI 不符，无法生成镜头等待桩")


def _collect_global_references(document: HcbDocument) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for ins in document.instructions:
        if ins.opcode in (0x02, 0x06, 0x07):
            refs.append({
                "kind": ins.mnemonic,
                "offset": int(ins.offset),
                "target": int(ins.operands["target"]),
            })
        elif ins.address_role == "thread_start_function_pointer":
            refs.append({
                "kind": "thread_start_function_pointer",
                "offset": int(ins.offset),
                "target": int(ins.operands["value"]),
            })
    return refs


def _analyze_control_flow(
    document: HcbDocument,
    func_ins: tuple[Instruction, ...],
    span_ins: tuple[Instruction, ...],
    span_start: int,
    span_end: int,
    references: list[dict[str, Any]],
) -> tuple[dict[str, Any], ...]:
    entry_point = int(document.header.entry_point)
    if span_start <= entry_point < span_end:
        _fail(f"HCB 入口点 0x{entry_point:X} 落入跳过区间 [0x{span_start:X}, 0x{span_end:X})")

    external_start_jumps: list[dict[str, Any]] = []
    for ref in references:
        src = ref["offset"]
        target = ref["target"]
        kind = ref["kind"]
        in_span_src = span_start <= src < span_end
        if in_span_src:
            continue
        if kind in ("call", "thread_start_function_pointer"):
            if span_start <= target < span_end:
                _fail(
                    f"存在外部 {kind} @0x{src:X} 直接指向跳过区间 0x{target:X}，"
                    "跳过会破坏外部调用或后台线程"
                )
        elif kind in ("jmp", "jz"):
            if span_start < target < span_end:
                _fail(
                    f"存在外部内跳分支 {kind} @0x{src:X} -> 0x{target:X} 落入跳过区间内部，"
                    "不能在不破坏上游/其他路线的情况下跳过"
                )
            if target == span_start:
                if src >= span_end:
                    _fail(
                        f"存在区间后的回跳循环 {kind} @0x{src:X} -> 0x{target:X} "
                        "指向跳过起点，拒绝跳过循环体"
                    )
                external_start_jumps.append(dict(ref))

    func_start = func_ins[0].offset
    func_end = func_ins[-1].offset + func_ins[-1].size
    for ins in span_ins:
        if not ins.known or ins.warning:
            _fail(f"跳过区间在 0x{ins.offset:X} 包含未知或带警告指令，拒绝跳过")
        if ins.mnemonic == "init_stack":
            _fail(f"跳过区间在 0x{ins.offset:X} 跨越函数边界 init_stack，拒绝跳过")
        if ins.mnemonic in ("ret", "retv"):
            _fail(f"跳过区间在 0x{ins.offset:X} 包含函数返回指令 {ins.mnemonic}，不能安全跳过")
        if ins.mnemonic in ("jmp", "jz"):
            target = int(ins.operands["target"])
            if not (func_start <= target < func_end):
                _fail(
                    f"跳过区间在 0x{ins.offset:X} 含跨函数外跳 {ins.mnemonic} -> 0x{target:X}"
                )
            if target < span_start or target >= span_end:
                _fail(
                    f"跳过区间内存在外跳分支 {ins.mnemonic} @0x{ins.offset:X} -> 0x{target:X}，"
                    "可能影响路线分叉或跳过后续剧情，拒绝盲跳"
                )
            if target <= ins.offset:
                _fail(
                    f"跳过区间内存在内部回跳循环 {ins.mnemonic} @0x{ins.offset:X} -> 0x{target:X}，"
                    "无法静态保证安全跳过"
                )
            _fail(
                f"跳过区间内存在内部分支 {ins.mnemonic} @0x{ins.offset:X} -> 0x{target:X}，"
                "当前不支持折叠未展开的条件/跳转分支，拒绝伪造或盲跳"
            )

    return tuple(external_start_jumps)


def _instruction_stack_effect(
    ins: Instruction,
    func_arity_by_offset: dict[int, int],
    syscalls: list[Any],
    func_args: int,
    func_locals: int,
) -> tuple[int, int] | None:
    name = ins.mnemonic
    if name in _LOCAL_SLOT_OPS:
        slot = int(ins.operands["value"])
        if not (0 <= slot < func_locals or -(func_args + 1) <= slot <= -2):
            return None
    if name in ("nop", "init_stack", "jmp", "ret"):
        return (0, 0)
    if name in _PUSH_OPS:
        return (0, 1)
    if name == "push_top":
        return (1, 1)
    if name in ("pop_global", "pop_stack", "jz", "retv"):
        return (1, -1)
    if name in ("push_global_table", "push_local_table", "neg"):
        return (1, 0)
    if name in ("pop_global_table", "pop_local_table"):
        return (2, -2)
    if name in _BINARY_OPS:
        return (2, -1)
    if name == "call":
        target = int(ins.operands["target"])
        argc = func_arity_by_offset.get(target)
        if argc is None:
            return None
        return (argc, -argc)
    if name == "syscall":
        sid = int(ins.operands["id"])
        if not 0 <= sid < len(syscalls):
            return None
        argc = int(syscalls[sid].args)
        return (argc, -argc)
    return None


def _analyze_parameter_stack(
    document: HcbDocument,
    func_ins: tuple[Instruction, ...],
    selected_rows: tuple[dict[str, Any], ...],
    span_start: int,
    span_end: int,
) -> dict[int, int]:
    """Run full-function CFG stack-height analysis on ``0x9A45B``."""

    if not func_ins or func_ins[0].mnemonic != "init_stack":
        _fail("主故事函数 0x9A45B 缺少合法 init_stack 头")
    func_args = int(func_ins[0].operands["args"])
    func_locals = int(func_ins[0].operands["locals"])
    func_arity_by_offset = {
        ins.offset: int(ins.operands["args"])
        for ins in document.instructions
        if ins.opcode == 0x01
    }
    syscalls = document.header.syscalls
    index_by_offset = {ins.offset: idx for idx, ins in enumerate(func_ins)}
    if span_start not in index_by_offset or span_end not in index_by_offset:
        _fail(
            f"跳过边界 [0x{span_start:X}, 0x{span_end:X}) 不是主故事函数 0x9A45B 内的合法指令边界"
        )

    heights: dict[int, int] = {0: 0}
    queue: deque[int] = deque([0])
    conflicts: dict[int, tuple[int, int]] = {}
    errors: dict[int, str] = {}

    while queue:
        idx = queue.popleft()
        ins = func_ins[idx]
        height = heights[idx]
        effect = _instruction_stack_effect(
            ins, func_arity_by_offset, syscalls, func_args, func_locals
        )
        if effect is None:
            errors[ins.offset] = f"指令 {ins.mnemonic} @0x{ins.offset:X} 的参数栈变化或栈槽不可解析"
            continue
        need, delta = effect
        if height < need:
            errors[ins.offset] = (
                f"指令 {ins.mnemonic} @0x{ins.offset:X} 需要 {need} 个栈参数，"
                f"但当前参数栈深度仅 {height}"
            )
            continue
        next_height = height + delta
        if ins.mnemonic in ("ret", "retv"):
            continue
        successors: list[int] = []
        if ins.mnemonic == "jmp":
            target = int(ins.operands["target"])
            if target in index_by_offset:
                successors.append(index_by_offset[target])
            else:
                errors[ins.offset] = f"jmp @0x{ins.offset:X} 跳出主故事函数边界 0x{target:X}"
        elif ins.mnemonic == "jz":
            target = int(ins.operands["target"])
            if target in index_by_offset:
                successors.append(index_by_offset[target])
            else:
                errors[ins.offset] = f"jz @0x{ins.offset:X} 跳出主故事函数边界 0x{target:X}"
            if idx + 1 < len(func_ins):
                successors.append(idx + 1)
        else:
            if idx + 1 < len(func_ins):
                successors.append(idx + 1)

        for succ in successors:
            prev = heights.get(succ)
            if prev is None:
                heights[succ] = next_height
                queue.append(succ)
            elif prev != next_height:
                conflicts[func_ins[succ].offset] = (prev, next_height)

    start_idx = index_by_offset[span_start]
    end_idx = index_by_offset[span_end]
    if start_idx not in heights:
        _fail(f"跳过起点 0x{span_start:X} 从主故事函数入口 0x{SCENE_FUNCTION_START:X} 不可达")
    if end_idx not in heights:
        _fail(f"跳过终点 0x{span_end:X} 从跳过起点 0x{span_start:X} 不可达")

    for off, msg in errors.items():
        if span_start <= off <= span_end:
            _fail(f"参数栈分析失败：{msg}")
    for off, (h1, h2) in conflicts.items():
        if span_start <= off <= span_end:
            _fail(f"跳过区间在 0x{off:X} 存在参数栈高度汇合冲突（{h1} vs {h2}），拒绝跳过")

    if heights[start_idx] != 0:
        _fail(f"跳过起点 0x{span_start:X} 处参数栈深度为 {heights[start_idx]}（要求为 0），拒绝跳过")
    if heights[end_idx] != 0:
        _fail(f"跳过终点 0x{span_end:X} 处参数栈深度为 {heights[end_idx]}（要求为 0），拒绝跳过")

    for row in selected_rows:
        line_end = int(row["source"]["end_offset"])
        line_idx = index_by_offset.get(line_end)
        if line_idx is None or heights.get(line_idx) != 0:
            _fail(
                f"第 {row['number']} 句结束位移 0x{line_end:X} 处参数栈未归零"
                f"（深度={heights.get(line_idx)}），拒绝跳过"
            )

    return {func_ins[idx].offset: h for idx, h in heights.items() if span_start <= func_ins[idx].offset <= span_end}


def _classify_thin_wrapper(
    document: HcbDocument,
    target: int,
    portrait_wrappers: dict[int, tuple[int, int, int, int]],
    *,
    depth: int = 0,
    visiting: frozenset[int] = frozenset(),
) -> dict[str, Any] | None:
    """Verify whether an unannotated callee is a pure wrapper over audited stage/audio targets.

    Fail closed: returns ``None`` if the function contains any direct syscall,
    backward jump/loop, cross-function jump, unknown opcode, or call to any
    unaudited target.
    """

    if depth > 3 or target in visiting:
        return None
    body = _function_instructions(document, target)
    if not body or body[0].mnemonic != "init_stack":
        return None
    fn_start = body[0].offset
    fn_end = body[-1].offset + body[-1].size
    callees: list[int] = []
    categories: set[str] = set()
    clears_portraits = False
    has_v3d_motion = False

    for ins in body:
        if not ins.known or ins.warning:
            return None
        if ins.mnemonic == "syscall":
            return None
        if ins.mnemonic in ("jmp", "jz"):
            dst = int(ins.operands["target"])
            if not (fn_start <= dst < fn_end) or dst <= ins.offset:
                return None
        elif ins.mnemonic == "call":
            sub = int(ins.operands["target"])
            callees.append(sub)
            if sub in _AUDIO_TARGETS:
                categories.add("audio")
            elif sub in _BACKGROUND_CLEAR_CALLS or sub in (CLEAR_ALL_PORTRAITS_TARGET, BG_CLEAR_HELPER_TARGET):
                categories.add("stage_clear")
                clears_portraits = True
            elif sub in (APPLY_PORTRAIT_TARGET, COMMIT_PORTRAIT_TARGET, PORTRAIT_WAIT_TARGET, CLEAR_PORTRAIT_TARGET):
                categories.add("portrait")
            elif sub == V3D_MOTION_TARGET:
                categories.add("camera")
                has_v3d_motion = True
            elif sub in (V3D_SET_TARGET, CAMERA_PREPARE_TARGET):
                categories.add("camera")
            elif sub in portrait_wrappers:
                categories.add("portrait")
            elif sub in _WRAPPER_ALLOWED_CALLEES:
                categories.add("stage")
            else:
                nested = _classify_thin_wrapper(
                    document,
                    sub,
                    portrait_wrappers,
                    depth=depth + 1,
                    visiting=visiting | {target},
                )
                if nested is None:
                    return None
                categories.update(nested["categories"])
                clears_portraits = clears_portraits or nested["clears_portraits"]
                has_v3d_motion = has_v3d_motion or nested["has_v3d_motion"]

    if not callees:
        return None
    return {
        "categories": sorted(categories),
        "callees": callees,
        "clears_portraits": clears_portraits,
        "has_v3d_motion": has_v3d_motion,
    }


def _describe_unknown_callee(document: HcbDocument, target: int) -> str:
    body = _function_instructions(document, target)
    if not body:
        return f"目标 0x{target:X} 在 clean HCB 中无 init_stack 函数定义"
    argc = body[0].operands.get("args")
    syscalls: list[str] = []
    subcalls: list[str] = []
    for ins in body:
        if ins.mnemonic == "syscall":
            sid = int(ins.operands["id"])
            name = (
                document.header.syscalls[sid].name
                if 0 <= sid < len(document.header.syscalls)
                else f"syscall_{sid}"
            )
            if name not in syscalls:
                syscalls.append(name)
        elif ins.mnemonic == "call":
            sub = f"0x{int(ins.operands['target']):X}"
            if sub not in subcalls:
                subcalls.append(sub)
    sys_desc = ", ".join(syscalls[:6]) if syscalls else "无"
    sub_desc = ", ".join(subcalls[:6]) if subcalls else "无"
    return f"入参={argc}，直接系统调用=[{sys_desc}]，直接子调用=[{sub_desc}]"


def _is_valid_text_overlay_in_payload(
    payload: bytes,
    active: bytes,
    ins: Instruction,
    descriptor_end: int,
) -> bool:
    """Verify whether a modified ``push_string`` slot in ``payload`` is a valid text patch."""

    start = ins.offset
    end = start + ins.size
    slot = payload[start:end]
    # Same-length in-place PUSHSTR edit (JP clean base).
    if (
        len(slot) >= 3
        and slot[0] == _PUSH_STRING_OPCODE
        and slot[1] == len(slot) - 2
        and slot[-1] == 0
    ):
        return True
    # 5-byte EOF trampoline JMP from original_text_patch (preserving trailing bytes).
    if len(slot) >= 5 and slot[0] == _JMP_OPCODE and slot[5:] == active[start + 5 : end]:
        stub = struct.unpack_from("<I", slot, 1)[0]
        if not descriptor_end <= stub < len(payload) - 2:
            return False
        if payload[stub] != _PUSH_STRING_OPCODE:
            return False
        length = payload[stub + 1]
        after_str = stub + 2 + length
        if length < 1 or after_str + 5 > len(payload) or payload[after_str - 1] != 0:
            return False
        if payload[after_str] != _JMP_OPCODE:
            return False
        ret_offset = struct.unpack_from("<I", payload, after_str + 1)[0]
        return ret_offset == end
    return False


def _is_protected_text_clone(
    payload: bytes,
    active: bytes,
    clean: bytes,
    document: HcbDocument,
    target: int,
) -> bool:
    """Verify whether ``target`` in ``payload`` is ``original_basic_compile``'s protected_text."""

    if not len(active) <= target < len(payload):
        return False
    orig_body = _function_instructions(document, REGISTER_TEXT)
    prep_body = _function_instructions(document, TEXT_PREPARE_TARGET)
    if not orig_body or not prep_body:
        return False
    orig_start = orig_body[0].offset
    orig_end = orig_body[-1].offset + orig_body[-1].size
    size = orig_end - orig_start
    if target + size > len(payload):
        return False
    clone_bytes = payload[target : target + size]
    clean_bytes = clean[orig_start:orig_end]

    # Compare instruction-by-instruction: only the CALL to TEXT_PREPARE_TARGET may
    # be rerouted to a cloned 4-arg prepare helper at EOF; internal branches must
    # match the exact relocated offset.
    for ins in orig_body:
        rel = ins.offset - orig_start
        chunk = clone_bytes[rel : rel + ins.size]
        expected = clean_bytes[rel : rel + ins.size]
        if ins.mnemonic == "call" and ins.operands.get("target") == TEXT_PREPARE_TARGET:
            if len(chunk) != 5 or chunk[0] != _CALL_OPCODE:
                return False
            sub_target = struct.unpack_from("<I", chunk, 1)[0]
            if not len(active) <= sub_target + 3 <= len(payload):
                return False
            if payload[sub_target : sub_target + 3] != prep_body[0].raw:
                return False
        elif ins.mnemonic in ("jmp", "jz"):
            rel_dst = int(ins.operands["target"]) - orig_start
            expected_reloc = bytes((ins.opcode,)) + struct.pack("<I", target + rel_dst)
            if chunk != expected_reloc:
                return False
        elif chunk != expected:
            return False
    return True


def _plan_skip(
    payload: bytes,
    active: bytes,
    clean: bytes,
    *,
    start_line: int,
    end_line: int,
) -> _SkipPlan:
    active_sha, rows = _validate_inputs(payload, active, clean, start_line, end_line)
    document, code_end, descriptor_end = _parse_and_check_headers(payload, active, clean, active_sha)
    func_ins = _function_instructions(document, SCENE_FUNCTION_START)
    if not func_ins:
        _fail("无法在 clean HCB 中定位主故事函数 0x9A45B")
    by_offset = {ins.offset: ins for ins in document.instructions}
    portrait_wrappers = _discover_portrait_wrappers(document)

    selected_rows = tuple(rows[start_line - 1 : end_line])
    if len(selected_rows) != end_line - start_line + 1:
        _fail("选中句号区间与场景行表长度不匹配")
    for prev_row, next_row in zip(selected_rows, selected_rows[1:]):
        if prev_row["source"]["end_offset"] != next_row["source"]["start_offset"]:
            _fail(
                f"第 {prev_row['number']} 句与第 {next_row['number']} 句源码位移不连续，"
                "拒绝跨洞跳过"
            )

    span_start = int(selected_rows[0]["source"]["start_offset"])
    span_end = int(selected_rows[-1]["source"]["end_offset"])
    start_idx = bisect_left(func_ins, span_start, key=lambda item: item.offset)
    end_idx = bisect_left(func_ins, span_end, key=lambda item: item.offset)
    if (
        start_idx >= len(func_ins)
        or func_ins[start_idx].offset != span_start
        or end_idx >= len(func_ins)
        or func_ins[end_idx].offset != span_end
    ):
        _fail(f"选中区间 [0x{span_start:X}, 0x{span_end:X}) 未对齐到 0x9A45B 的指令边界")
    span_ins = func_ins[start_idx:end_idx]
    if not span_ins:
        _fail("选中跳过区间为空指令段")

    references = _collect_global_references(document)
    external_start_jumps = _analyze_control_flow(
        document, func_ins, span_ins, span_start, span_end, references
    )
    _analyze_parameter_stack(document, func_ins, selected_rows, span_start, span_end)

    # Map every instruction offset inside [span_start, span_end) to its line row in O(N).
    row_by_offset: dict[int, dict[str, Any]] = {}
    row_cursor = 0
    for ins in span_ins:
        while row_cursor < len(selected_rows) and ins.offset >= int(selected_rows[row_cursor]["source"]["end_offset"]):
            row_cursor += 1
        if (
            row_cursor >= len(selected_rows)
            or not int(selected_rows[row_cursor]["source"]["start_offset"]) <= ins.offset < int(selected_rows[row_cursor]["source"]["end_offset"])
        ):
            _fail(f"指令 0x{ins.offset:X} 未落入选中句子的连续字节跨度内")
        row_by_offset[ins.offset] = selected_rows[row_cursor]

    patches: list[_CallPatch] = []
    preserved_calls: list[dict[str, Any]] = []
    suppressed_calls: list[dict[str, Any]] = []
    payload_prior_diffs: list[dict[str, Any]] = []
    require_targets: set[int] = {REGISTER_TEXT, PRINT_TEXT}

    bubble_pending = False
    portrait_pending = False
    pending_actors: set[int] = set()
    has_v3d_motion = False
    has_portrait_commit = False
    last_call_neutralized = False
    pure_narration_only = True

    for ins in span_ins:
        row = row_by_offset[ins.offset]
        line_num = int(row["number"])
        src_start = ins.offset
        src_end = src_start + ins.size
        p_raw = payload[src_start:src_end]
        a_raw = active[src_start:src_end]

        if ins.mnemonic == "push_return" and last_call_neutralized:
            _fail(
                f"第 {line_num} 句在 0x{ins.offset:X} 通过 push_return 依赖被跳过台词/说话人/等待的返回值，"
                "不能安全跳过"
            )

        if ins.mnemonic == "syscall":
            sid = int(ins.operands["id"])
            sname = (
                document.header.syscalls[sid].name
                if 0 <= sid < len(document.header.syscalls)
                else f"unknown_{sid}"
            )
            _fail(
                f"第 {line_num} 句在 0x{ins.offset:X} 直接执行未审核系统调用 {sname} (id={sid})，"
                "不能确认其副作用与等待语义，拒绝跳过"
            )

        if ins.mnemonic in ("pop_global", "pop_stack", "pop_global_table", "pop_local_table"):
            pure_narration_only = False

        if ins.mnemonic != "push_string" and a_raw != ins.raw:
            _fail(
                f"第 {line_num} 句非文本指令 0x{src_start:X} ({ins.mnemonic}) "
                "在 active 与 clean 间不一致，拒绝跳过"
            )

        if ins.mnemonic == "push_string":
            if p_raw != a_raw:
                if not _is_valid_text_overlay_in_payload(payload, active, ins, descriptor_end):
                    _fail(
                        f"第 {line_num} 句文本槽 0x{src_start:X} 在 payload 中存在非标准修改，"
                        "无法安全叠加跳过"
                    )
                payload_prior_diffs.append({
                    "line": line_num,
                    "offset": src_start,
                    "kind": "prior_text_patch",
                })
            continue

        if ins.mnemonic != "call":
            if p_raw != a_raw:
                _fail(
                    f"第 {line_num} 句非调用指令 0x{src_start:X} ({ins.mnemonic}) "
                    "在 payload 中已被修改，拒绝重叠或破坏前置补丁"
                )
            continue

        # ins is a 5-byte CALL instruction.
        target = int(ins.operands["target"])
        effective_target = target
        if p_raw != a_raw:
            if p_raw[0] == _JMP_OPCODE:
                dst = struct.unpack_from("<I", p_raw, 1)[0]
                _fail(
                    f"第 {line_num} 句调用点 0x{src_start:X} 在 payload 中已被前置动作挂钩"
                    f"（JMP -> 0x{dst:X}），无法可靠叠加跳过，请先移除该区间内的动作改动"
                )
            if p_raw[0] != _CALL_OPCODE:
                _fail(
                    f"第 {line_num} 句调用点 0x{src_start:X} 在 payload 中已被非 CALL 字节覆盖，"
                    "拒绝叠加跳过"
                )
            new_target = struct.unpack_from("<I", p_raw, 1)[0]
            if target in portrait_wrappers:
                if (
                    new_target not in portrait_wrappers
                    or portrait_wrappers[new_target][0] != portrait_wrappers[target][0]
                ):
                    _fail(
                        f"第 {line_num} 句立绘调用 0x{src_start:X} 在 payload 中被改写为"
                        f"非同角色立绘包装 0x{new_target:X}（可能已被前置动作接管），拒绝叠加跳过"
                    )
                effective_target = new_target
                payload_prior_diffs.append({
                    "line": line_num,
                    "offset": src_start,
                    "kind": "prior_expression_edit",
                    "from_target": target,
                    "to_target": new_target,
                })
            elif target == REGISTER_TEXT and _is_protected_text_clone(
                payload, active, clean, document, new_target
            ):
                payload_prior_diffs.append({
                    "line": line_num,
                    "offset": src_start,
                    "kind": "prior_local_cg_protected_text",
                    "to_target": new_target,
                })
            else:
                _fail(
                    f"第 {line_num} 句调用点 0x{src_start:X}（原目标 0x{target:X}）"
                    f"在 payload 中已被修改为 CALL 0x{new_target:X}（可能与先前跳过或补丁重叠），"
                    "拒绝重复叠加"
                )

        # Classify the call target and decide suppress vs preserve.
        if target == PRINT_TEXT:
            if bubble_pending or portrait_pending:
                _fail(
                    f"第 {line_num} 句在等待调用 0x{src_start:X} 前仍有未闭合的立绘/吹出状态，"
                    "拒绝跳过"
                )
            is_last_line = line_num == end_line
            stub_kind = "camera_wait" if (is_last_line and has_v3d_motion) else "noop"
            reason = (
                "跳过末句对白等待并等待区间内 V3D 镜头运动收敛"
                if stub_kind == "camera_wait"
                else "跳过对白点击等待 (PRINT_TEXT 0x50345)"
            )
            patches.append(_CallPatch(
                line=line_num, offset=src_start, original_target=target,
                payload_raw=p_raw, stub_kind=stub_kind, arity=0, reason=reason,
            ))
            suppressed_calls.append({
                "line": line_num, "offset": src_start, "target": target,
                "role": "print_wait", "stub_kind": stub_kind,
            })
            last_call_neutralized = True
            continue

        if target == REGISTER_TEXT:
            if bubble_pending:
                _fail(f"第 {line_num} 句文本提交 0x{src_start:X} 前存在未消费的吹出标志 global889")
            if portrait_pending:
                stub_kind = "commit_portrait"
                require_targets.update({COMMIT_PORTRAIT_TARGET, PORTRAIT_WAIT_TARGET, TEXT_PREPARE_TARGET, SPEAKER_PREPARE_TARGET})
                has_portrait_commit = True
                reason = "跳过台词文本登记并按 1ms 提交本句待生效立绘状态"
                portrait_pending = False
                pending_actors.clear()
            else:
                stub_kind = "noop"
                reason = "跳过台词文本登记 (REGISTER_TEXT 0x4F429)"
            patches.append(_CallPatch(
                line=line_num, offset=src_start, original_target=target,
                payload_raw=p_raw, stub_kind=stub_kind, arity=4, reason=reason,
            ))
            suppressed_calls.append({
                "line": line_num, "offset": src_start, "target": target,
                "role": "register_text", "stub_kind": stub_kind,
            })
            last_call_neutralized = True
            continue

        if target in SPEAKER_WRAPPERS:
            pure_narration_only = False
            require_targets.add(target)
            if bubble_pending:
                _fail(f"第 {line_num} 句说话人调用 0x{src_start:X} 前存在未消费的吹出标志 global889")
            if portrait_pending:
                stub_kind = "commit_portrait"
                require_targets.update({COMMIT_PORTRAIT_TARGET, PORTRAIT_WAIT_TARGET, TEXT_PREPARE_TARGET, SPEAKER_PREPARE_TARGET})
                has_portrait_commit = True
                reason = "跳过说话人姓名/语音播放并按 1ms 提交本句待生效立绘状态"
                portrait_pending = False
                pending_actors.clear()
            else:
                stub_kind = "noop"
                reason = "跳过说话人姓名与语音播放"
            patches.append(_CallPatch(
                line=line_num, offset=src_start, original_target=target,
                payload_raw=p_raw, stub_kind=stub_kind, arity=3, reason=reason,
            ))
            suppressed_calls.append({
                "line": line_num, "offset": src_start, "target": target,
                "role": "speaker_voice", "stub_kind": stub_kind,
            })
            last_call_neutralized = True
            continue

        # Non-dialogue call: must be a verified stage/portrait/camera/audio call or thin wrapper.
        pure_narration_only = False
        last_call_neutralized = False

        if target == BUBBLE_TARGET:
            require_targets.add(BUBBLE_TARGET)
            if bubble_pending:
                _fail(f"第 {line_num} 句在 0x{src_start:X} 连续设置吹出标志 global889，语义未闭合")
            bubble_pending = True
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "portrait_bubble",
            })
            continue

        if target in portrait_wrappers:
            actor = portrait_wrappers[effective_target][0]
            if actor in pending_actors:
                _fail(
                    f"第 {line_num} 句在 0x{src_start:X} 对角色 {actor} 在提交前重复登记立绘，"
                    "语义未闭合，拒绝跳过"
                )
            bubble_pending = False
            portrait_pending = True
            pending_actors.add(actor)
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": effective_target,
                "role": "portrait_show", "native_actor": actor,
            })
            continue

        if target == CLEAR_PORTRAIT_TARGET:
            require_targets.add(CLEAR_PORTRAIT_TARGET)
            if bubble_pending:
                _fail(f"第 {line_num} 句在 0x{src_start:X} 隐藏立绘前存在未消费的吹出标志")
            call_meta = next(
                (c for c in row["functions"]["source_ref"]["calls"] if c["offset"] == src_start),
                None,
            )
            actor = call_meta.get("native_actor") if call_meta else None
            if actor is not None:
                if actor in pending_actors:
                    _fail(
                        f"第 {line_num} 句在 0x{src_start:X} 对角色 {actor} 在提交前重复 show/hide，"
                        "语义未闭合，拒绝跳过"
                    )
                pending_actors.add(actor)
            portrait_pending = True
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target,
                "role": "portrait_hide", "native_actor": actor,
            })
            continue

        if target in (APPLY_PORTRAIT_TARGET, COMMIT_PORTRAIT_TARGET):
            require_targets.add(target)
            if bubble_pending:
                _fail(f"第 {line_num} 句在 0x{src_start:X} 提交立绘前存在未消费的吹出标志")
            portrait_pending = False
            pending_actors.clear()
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "portrait_apply",
            })
            continue

        if target == PORTRAIT_WAIT_TARGET:
            require_targets.add(target)
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "portrait_wait",
            })
            continue

        if target in _BACKGROUND_CLEAR_CALLS:
            bubble_pending = False
            portrait_pending = False
            pending_actors.clear()
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "background",
            })
            continue

        if target == V3D_SET_TARGET:
            require_targets.add(target)
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "v3d_set",
            })
            continue

        if target == V3D_MOTION_TARGET:
            require_targets.add(target)
            has_v3d_motion = True
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "v3d_move",
            })
            continue

        if target == CAMERA_PREPARE_TARGET:
            require_targets.add(target)
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": "camera_prepare",
            })
            continue

        if target in _AUDIO_TARGETS:
            require_targets.add(target)
            role = {
                BGM_PLAY_TARGET: "bgm_play",
                BGM_STOP_TARGET: "bgm_stop",
                SE_PLAY_TARGET: "se_play",
                SE_STOP_ALL_TARGET: "se_stop_all",
            }[target]
            preserved_calls.append({
                "line": line_num, "offset": src_start, "target": target, "role": role,
            })
            continue

        wrapper_info = _classify_thin_wrapper(document, target, portrait_wrappers)
        if wrapper_info is not None:
            for sub in wrapper_info["callees"]:
                if sub in _VERIFIED_ARITIES:
                    require_targets.add(sub)
            if wrapper_info["clears_portraits"]:
                bubble_pending = False
                portrait_pending = False
                pending_actors.clear()
            if wrapper_info["has_v3d_motion"]:
                has_v3d_motion = True
            preserved_calls.append({
                "line": line_num,
                "offset": src_start,
                "target": target,
                "role": "verified_thin_wrapper:" + "+".join(wrapper_info["categories"]),
                "callees": [f"0x{c:X}" for c in wrapper_info["callees"]],
            })
            continue

        # Fail closed on any unaudited call with exact diagnostic evidence.
        evidence = _describe_unknown_callee(document, target)
        _fail(
            f"第 {line_num} 句在 0x{src_start:X} 调用了未审核函数 0x{target:X}（{evidence}），"
            "无法静态证明其不含等待、文本、分支或不可跳过的运行时副作用，拒绝盲跳或伪造状态；"
            "如需支持，请提供该函数的语义核对证据（确认其是否属于纯舞台/音频/状态函数）"
        )

    if bubble_pending or portrait_pending:
        _fail("跳过区间末尾存在未提交的立绘或吹出状态，不能安全接续后续剧情")
    if not patches:
        _fail("跳过区间内未找到可抑制的台词或等待调用")

    patched_offsets = {p.offset for p in patches}
    for row in selected_rows:
        src = row["source"]
        for key, label in (
            ("registration_offset", "台词登记"),
            ("print_call_offset", "对白等待"),
            ("speaker_call_offset", "说话人"),
        ):
            if key in src and int(src[key]) not in patched_offsets:
                _fail(f"第 {row['number']} 句的{label}调用 0x{int(src[key]):X} 未被覆盖，拒绝生成不完整跳过")

    _verify_native_abi(
        document,
        by_offset,
        require_targets=require_targets,
        require_camera_wait=has_v3d_motion,
    )

    # Reject any global control-flow target landing strictly inside a 5-byte patch window.
    all_targets = {int(document.header.entry_point)} | {ref["target"] for ref in references}
    for patch in patches:
        if any(patch.offset < t < patch.offset + 5 for t in all_targets):
            _fail(f"补丁窗口 [0x{patch.offset:X}, 0x{patch.offset + 5:X}) 内部存在控制流目标，拒绝覆盖")

    mode = "pure-narration-call-suppression" if pure_narration_only else "state-preserving-dialogue-suppression"
    warnings = [
        "仅完成静态控制流/参数栈/字节不变式校验，尚未在真实游戏中运行验收。",
        "被跳过区间的非台词舞台/立绘/镜头/音频调用按原顺序保留执行，以确保后续剧情状态连续。",
    ]
    if has_v3d_motion:
        warnings.append("跳过区间含原作 V3D 镜头运动，末句等待已替换为 V3DMotionTest 收敛等待。")

    return _SkipPlan(
        start_line=start_line,
        end_line=end_line,
        span_start=span_start,
        span_end=span_end,
        code_end=code_end,
        descriptor_end=descriptor_end,
        mode=mode,
        patches=tuple(patches),
        preserved_calls=tuple(preserved_calls),
        suppressed_calls=tuple(suppressed_calls),
        external_start_jumps=external_start_jumps,
        has_v3d_motion=has_v3d_motion,
        has_portrait_commit=has_portrait_commit,
        payload_prior_diffs=tuple(payload_prior_diffs),
        warnings=tuple(warnings),
    )


def _emit_stub(stub_kind: str, arity: int, address: int) -> bytes:
    if stub_kind == "noop":
        return bytes((0x01, arity & 0xFF, 0x00, 0x04))
    if stub_kind == "commit_portrait":
        return (
            bytes((0x01, arity & 0xFF, 0x00))
            + bytes((0x0C, 0x01, 0x08, 0x08))
            + _call_bytes(COMMIT_PORTRAIT_TARGET)
            + bytes((0x08,))
            + _call_bytes(PORTRAIT_WAIT_TARGET)
            + bytes((0x04,))
        )
    if stub_kind == "camera_wait":
        # Matches original_scene_transaction.NativeHelpers.camera_wait() byte-for-byte.
        test_addr = address + 3
        done_addr = address + 24
        return (
            bytes((0x01, 0x00, 0x00))
            + bytes((0x03,)) + struct.pack("<H", V3D_MOTION_TEST_SYSCALL_ID)
            + bytes((0x14, 0x09, 0x22))
            + bytes((0x07,)) + struct.pack("<I", done_addr)
            + _call_bytes(THREAD_NEXT_TARGET)
            + bytes((0x06,)) + struct.pack("<I", test_addr)
            + bytes((0x04,))
        )
    _fail(f"未知的跳过桩类型：{stub_kind}")
    return b""


def inspect_skip(
    payload: bytes,
    active: bytes,
    clean: bytes,
    *,
    start_line: int,
    end_line: int,
) -> dict[str, Any]:
    """Read-only analysis of skipping ``[start_line, end_line]`` on ``payload``."""

    plan = _plan_skip(payload, active, clean, start_line=start_line, end_line=end_line)
    return {
        "schema": SCHEMA,
        "status": "supported",
        "mode": plan.mode,
        "range": {"start": plan.start_line, "end": plan.end_line},
        "source_span": {
            "start_offset": plan.span_start,
            "end_offset": plan.span_end,
            "start_hex": f"0x{plan.span_start:X}",
            "end_hex": f"0x{plan.span_end:X}",
        },
        "suppressed_call_count": len(plan.suppressed_calls),
        "preserved_call_count": len(plan.preserved_calls),
        "suppressed_calls": list(plan.suppressed_calls),
        "preserved_calls": list(plan.preserved_calls),
        "external_start_jumps": list(plan.external_start_jumps),
        "has_v3d_motion": plan.has_v3d_motion,
        "has_portrait_commit": plan.has_portrait_commit,
        "payload_prior_diffs": list(plan.payload_prior_diffs),
        "warnings": list(plan.warnings),
        "runtime_verified": False,
        "writes_performed": False,
    }


def apply_skip(
    payload: bytes,
    active: bytes,
    clean: bytes,
    *,
    start_line: int,
    end_line: int,
) -> bytes:
    """Return a new HCB ``bytes`` image skipping ``[start_line, end_line]`` inclusive.

    ``payload`` is a complete HCB with any prior compatible edits already applied
    on top of ``active``.  Only exact 5-byte ``CALL`` windows inside the selected
    range are retargeted to balanced EOF stubs; all bytes outside those windows,
    as well as the header, ``sysdesc`` descriptor, and prior EOF overlays, are
    preserved byte-for-byte.
    """

    plan = _plan_skip(payload, active, clean, start_line=start_line, end_line=end_line)
    candidate = bytearray(payload)
    stub_addresses: dict[tuple[str, int], int] = {}

    for patch in plan.patches:
        key = (patch.stub_kind, patch.arity)
        address = stub_addresses.get(key)
        if address is None:
            address = len(candidate)
            stub = _emit_stub(patch.stub_kind, patch.arity, address)
            if address + len(stub) > _MAX_U32:
                _fail("追加跳过桩后 HCB 大小超过 u32 寻址上限")
            candidate.extend(stub)
            stub_addresses[key] = address
        replacement = _call_bytes(address)
        if candidate[patch.offset : patch.offset + 5] != patch.payload_raw:
            _fail(f"补丁窗口 0x{patch.offset:X} 在写入前发生意外重叠或变化")
        candidate[patch.offset : patch.offset + 5] = replacement

    # Post-build byte-level invariants: undo only our declared 5-byte CALL windows
    # and verify exact equality with the incoming payload.
    restored = bytearray(candidate[: len(payload)])
    for patch in plan.patches:
        restored[patch.offset : patch.offset + 5] = patch.payload_raw
    if bytes(restored) != payload:
        _fail("跳过补丁窗口之外的 payload 字节发生非预期变化")
    if (
        candidate[:4] != active[:4]
        or candidate[plan.code_end : plan.descriptor_end] != active[plan.code_end : plan.descriptor_end]
    ):
        _fail("生成结果破坏了 HCB 头部或 sysdesc 描述区")
    if len(candidate) < len(payload):
        _fail("生成结果短于输入 payload，违反地址空间保持不变式")
    return bytes(candidate)


__all__ = [
    "SCHEMA",
    "OriginalRangeSkipError",
    "apply_skip",
    "inspect_skip",
]

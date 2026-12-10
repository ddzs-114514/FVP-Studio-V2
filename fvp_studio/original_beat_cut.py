"""Generic native HCB beat-cut writeback with end-state bridging and transitions.

Applies arbitrary single-line, multi-line, and multi-range dialogue beat cuts
onto an already-patched HCB payload (after recast, portrait/action/motion/text
edits) without shifting any original instruction or ``patch.dat`` text offsets.

Design:
1. Validate HCB header/sysdesc integrity, selection alignment, range bounds,
   and single-function containment (fail-closed in Chinese).
2. Verify every deleted bytecode slice ``[cut_start, cut_end)`` is strictly
   linear and safe: exact instruction boundaries, >= 5 bytes, balanced stack,
   no internal branches/returns/syscalls, no incoming jumps/calls into
   ``(cut_start, cut_end)``, and no unmodeled global/local variable writes.
3. Extract effective calls directly from ``payload`` (recursively unwrapping
   recast entry/exit helpers, argument-override wrappers, action-delta hooks,
   noop stubs, and cloned round-trip motion wrappers) so cut bridging reflects
   all prior edits and preserves selection entry/exit isolation.
4. Bridge only necessary persistent end-state (background/CG/clear, portraits,
   camera, persistent audio, particles, stage/actor FX, calendar/flashback
   bookkeeping), omitting deleted dialogue, voice, one-shot SE, and transient
   motions/shakes. Reuse the next retained beat's native transition when
   present; otherwise emit one native dissolve when visuals changed.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from struct import pack, unpack_from
from typing import Any

from .hcb import HcbDocument, HcbError, _OPERAND_FORMATS, _read_operand, parse_bytes
from .native_portrait_acceptance import _function_spans
from .original_action_delta import EXPR_CROSSFADE
from .original_call_table import OriginalCallTable
from .original_dialogue_index import FULL_NUMBER_START
from .original_performance import shake_targets
from .original_portrait_actions import _arguments, _call, _push
from .original_portrait_catalog import HideTargetSpec, PortraitCatalog, discover_portraits
from .original_sakura_catalog import (
    ACTOR_FX_STOP,
    ACTOR_FX_WRAPPER,
    ENV_PLAY,
    HALO_WRAPPER,
    MOTION_WRAPPER,
    PRINT_TARGET,
    SCREEN_LIGHT,
    TRANSITION_TARGET,
    SakuraCatalog,
    eval_bg_wrapper,
    load_catalog,
)
from .original_sakura_full import (
    BGM_STOP,
    CALENDAR_RESTORE,
    CALENDAR_SAVE,
    CALENDAR_SET,
    CAM_CUT,
    CAM_MOVE,
    CAM_RESET,
    CG_MOTION,
    CHAPTER_META,
    ENV_STOP,
    ENV_UNMUTE,
    EYECATCH,
    FLASHBACK_SET,
    LOCATION_TITLE,
    PORTRAIT_BATCH_HIDE,
    PORTRAIT_EXIT,
    SE_PLAY,
    SE_SYS_PLAY,
    STAGE_CLEAR_ALT1,
    STAGE_CLEAR_ALT2,
    STAGE_CLEAR_BLACK,
    STAGE_CLEAR_WHITE,
    _cg_frame,
)
from .original_scene_import import V3D_MOTION_TARGET, V3D_SET_TARGET
from .original_stage_ops import (
    WaitSyncSpec,
    discover_wait_sync,
    resolve_camera_wait,
    resolve_timed_wait,
)
from .sakura_motion import MOTION as SAKURA_MOTION

__all__ = [
    "OriginalBeatCutError",
    "apply_cuts",
]

_MAX_U32 = 0xFFFFFFFF
_MAX_TRANSITION_MS = 10_000
_MAX_HELPER_DEPTH = 16

_JMP_OPCODE = 0x06
_CALL_OPCODE = 0x02
_INIT_STACK_OPCODE = 0x01
_RET_OPCODE = 0x04
_RETV_OPCODE = 0x05

_PUSH_LITERAL_OPS = frozenset(("push_nil", "push_true", "push_false", "push_i8", "push_i16", "push_i32", "push_f32"))
_DYNAMIC_PUSH_OPS = frozenset(("push_global", "push_stack", "push_global_table", "push_local_table", "push_return"))
_UNARY_OPS = frozenset(("neg",))
_BINARY_OPS = frozenset((
    "add", "sub", "mul", "div", "mod", "bit_test", "and", "or",
    "set_e", "set_ne", "set_g", "set_ge", "set_l", "set_le",
))
_CONTROL_OPS = frozenset(("jmp", "jz", "ret", "retv", "init_stack"))
_FORBIDDEN_WRITE_OPS = frozenset(("pop_stack", "pop_local_table", "pop_global_table"))

_SAKURA_PARTICLE_GLOBALS = frozenset((942, 943))
_HOSHI_PORTRAIT_WAIT = 0x67507
_HOSHI_BGM_PLAY = 0x56C8C
_HOSHI_BGM_STOP = 0x5731E
_HOSHI_MOTION_ENTRY = 0x75E23
_HOSHI_MOTION_CHAIN_LAST = (0x75E23, 0x75E34)


class OriginalBeatCutError(ValueError):
    """Raised when requested beat cuts cannot be safely bridged into native HCB."""


@dataclass(frozen=True)
class _RowSpan:
    number: int
    start_idx: int
    end_idx: int
    start_offset: int
    end_offset: int


@dataclass(frozen=True)
class _EffectiveCall:
    target: int
    args: tuple[Any, ...]
    dyn: frozenset[int]
    orig_offset: int
    from_helper: bool = False
    particle_setup: tuple[tuple[int, int], ...] = ()
    event_kind: str | None = None


@dataclass
class _SakuraActor:
    who: int
    wrapper: int
    pose: int
    outfit: int
    frame: int
    size_code: int
    position: int
    z: int
    dx: int
    dy: int
    extra_args: tuple[tuple[int, Any], ...] = ()
    position_unknown: bool = False
    expr_override: int | None = None

    def clone(self) -> _SakuraActor:
        return _SakuraActor(
            who=self.who,
            wrapper=self.wrapper,
            pose=self.pose,
            outfit=self.outfit,
            frame=self.frame,
            size_code=self.size_code,
            position=self.position,
            z=self.z,
            dx=self.dx,
            dy=self.dy,
            extra_args=self.extra_args,
            position_unknown=self.position_unknown,
            expr_override=self.expr_override,
        )

    def visual_key(self) -> tuple[Any, ...]:
        return (
            self.who,
            self.wrapper,
            self.pose,
            self.outfit,
            self.frame,
            self.size_code,
            self.position,
            self.z,
            self.dx,
            self.dy,
            self.extra_args,
            self.expr_override,
        )


@dataclass
class _SakuraState:
    globals_state: dict[int, Any] = field(
        default_factory=lambda: {1247: 1, 1248: 1, 1250: 0, 1253: -2, 273: None, 310: 0}
    )
    visual_mode: str | None = None  # "bg" | "cg" | "clear_black" | "clear_white" | None
    screen_hidden: str | None = None  # "black" | "white" | None
    pending_clear: str | None = None
    had_visual_since_clear: bool = False
    bg_res: str | None = None
    bg_plane: dict[str, int] = field(default_factory=dict)
    bg_call: tuple[int, tuple[Any, ...], int, int] | None = None  # (target, args, g1247, g1250)
    bg_dynamic: bool = False
    cg_res: str | None = None
    cg_call: tuple[int, tuple[Any, ...]] | None = None
    cg_view: tuple[int, int, int] = (0, 0, 2000)
    actors: dict[int, _SakuraActor] = field(default_factory=dict)
    camera: tuple[int, int, int] = (0, 0, 0)
    bgm_track: int | None = None
    bgm_call: tuple[int, tuple[Any, ...]] | None = None
    env: int | None = None
    env_call: tuple[int, tuple[Any, ...]] | None = None
    loop_se: dict[int, int] = field(default_factory=dict)
    particle: tuple[int, tuple[Any, ...], tuple[tuple[int, int], ...]] | None = None
    particle_stop_meta: tuple[int, tuple[Any, ...], tuple[tuple[int, int], ...]] | None = None
    halo: tuple[Any, ...] | None = None
    screen_light: tuple[Any, ...] | None = None
    actor_fx: tuple[int, int, bool, tuple[Any, ...]] | None = None
    chapter_meta: tuple[int, tuple[Any, ...]] | None = None

    def clone(self) -> _SakuraState:
        return _SakuraState(
            globals_state=dict(self.globals_state),
            visual_mode=self.visual_mode,
            screen_hidden=self.screen_hidden,
            pending_clear=self.pending_clear,
            had_visual_since_clear=self.had_visual_since_clear,
            bg_res=self.bg_res,
            bg_plane=dict(self.bg_plane),
            bg_call=self.bg_call,
            bg_dynamic=self.bg_dynamic,
            cg_res=self.cg_res,
            cg_call=self.cg_call,
            cg_view=self.cg_view,
            actors={k: v.clone() for k, v in self.actors.items()},
            camera=self.camera,
            bgm_track=self.bgm_track,
            bgm_call=self.bgm_call,
            env=self.env,
            env_call=self.env_call,
            loop_se=dict(self.loop_se),
            particle=self.particle,
            particle_stop_meta=self.particle_stop_meta,
            halo=self.halo,
            screen_light=self.screen_light,
            actor_fx=self.actor_fx,
            chapter_meta=self.chapter_meta,
        )


@dataclass
class _GenericActor:
    who: int
    wrapper: int
    args: tuple[Any, ...]
    expr_call: tuple[int, tuple[Any, ...]] | None = None

    def clone(self) -> _GenericActor:
        return _GenericActor(
            who=self.who,
            wrapper=self.wrapper,
            args=self.args,
            expr_call=self.expr_call,
        )


@dataclass
class _GenericState:
    actors: dict[int, _GenericActor] = field(default_factory=dict)
    camera: tuple[int, int, int] | None = None
    bgm_call: tuple[int, tuple[Any, ...]] | None = None

    def clone(self) -> _GenericState:
        return _GenericState(
            actors={k: v.clone() for k, v in self.actors.items()},
            camera=self.camera,
            bgm_call=self.bgm_call,
        )


def _fail(msg: str) -> None:
    raise OriginalBeatCutError(msg)


def _is_int(v: Any) -> bool:
    return type(v) is int


def _jmp(target: int) -> bytes:
    if not _is_int(target) or not 0 <= target <= _MAX_U32:
        _fail(f"跳转目标地址超出 HCB 32 位范围：0x{target:X}。")
    return bytes((_JMP_OPCODE,)) + pack("<I", target)


def _pop_global_bytes(gid: int, value: int) -> bytes:
    if not _is_int(gid) or not 0 <= gid <= 0xFFFF:
        _fail(f"全局变量编号非法：{gid!r}。")
    return _push(value) + bytes((0x15,)) + pack("<H", gid)


def _emit_verified_call(
    code: bytearray,
    payload: bytes,
    by_start: Mapping[int, Any],
    target: int,
    args: Sequence[Any],
    label: str,
) -> None:
    fn = by_start.get(target)
    if fn is None:
        _fail(f"桥接缺少原作函数 {label}（0x{target:X}）。")
    arity = fn.args
    if not (0 <= target <= len(payload) - 2) or payload[target : target + 2] != bytes((_INIT_STACK_OPCODE, arity)):
        _fail(f"原作函数 {label}（0x{target:X}）参数签名与预期（{arity}）不符。")
    norm = list(args)
    if len(norm) < arity:
        norm.extend([None] * (arity - len(norm)))
    elif len(norm) > arity:
        _fail(f"桥接调用 {label}（0x{target:X}）参数个数 {len(norm)} 超出签名 {arity}。")
    code.extend(_arguments(norm))
    code.extend(_call(target))


def _normalize_ranges(
    ranges: Sequence[tuple[int, int]],
    first: int,
    last: int,
) -> list[tuple[int, int]]:
    if isinstance(ranges, (str, bytes, bytearray)) or not isinstance(ranges, Sequence):
        _fail("ranges 必须是包含 (首行, 末行) 对的列表。")
    parsed: list[tuple[int, int]] = []
    for item in ranges:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            _fail(f"删除区间格式无效：{item!r}，必须为 (首行号, 末行号)。")
        a, b = item
        if not _is_int(a) or not _is_int(b):
            _fail(f"删除区间行号必须是整数：{item!r}。")
        if a > b:
            _fail(f"删除区间首行号大于末行号：{a}～{b}。")
        if not (first <= a <= b <= last):
            _fail(f"删除区间第 {a}～{b} 句超出当前选段第 {first}～{last} 句范围。")
        parsed.append((a, b))
    if not parsed:
        return []
    parsed.sort()
    merged: list[tuple[int, int]] = [parsed[0]]
    for a, b in parsed[1:]:
        prev_a, prev_b = merged[-1]
        if a <= prev_b:
            _fail(f"删除区间第 {prev_a}～{prev_b} 句与第 {a}～{b} 句存在重叠。")
        if a == prev_b + 1:
            merged[-1] = (prev_a, b)
        else:
            merged.append((a, b))
    return merged


def _verify_hcb_headers(payload: bytes, active: bytes, doc: HcbDocument) -> None:
    if doc.warnings:
        _fail(f"原作 HCB 含 {len(doc.warnings)} 条解析警告，无法证明控制流完整性。")
    if len(payload) < len(active) or len(active) < 8:
        _fail("payload 长度异常或小于原始 HCB。")
    if payload[:4] != active[:4]:
        _fail("payload 代码区边界 sysdesc_offset 与原作不一致，拒绝叠加删除。")
    code_end = unpack_from("<I", active, 0)[0]
    descriptor_end = len(active) - len(doc.header.trailing)
    if not (4 <= code_end <= descriptor_end <= len(active)):
        _fail("原作 HCB 的 sysdesc 描述区边界无法验证。")
    if payload[code_end:descriptor_end] != active[code_end:descriptor_end]:
        _fail("payload 的 sysdesc 描述区已被修改，拒绝叠加删除。")


def _locate_containing_function(
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    selected_rows: Sequence[dict[str, Any]],
) -> Any:
    func_offs: set[int] = set()
    sections: set[str] = set()
    for row in selected_rows:
        sec = row.get("section")
        if isinstance(sec, str):
            sections.add(sec)
        src = row.get("source") or {}
        fo = src.get("function_offset")
        if _is_int(fo):
            func_offs.add(fo)
    if len(sections) > 1:
        _fail("选段跨越多段剧情，不能跨段执行节拍删除。")
    if len(func_offs) > 1:
        _fail("选段跨越多个脚本函数，不能跨函数跳转。")
    if len(func_offs) == 1:
        fo = next(iter(func_offs))
        fn = by_start.get(fo)
        if fn is None:
            _fail(f"找不到选段所属原作函数 0x{fo:X}。")
        return fn
    # Fallback for indexed spans without explicit function_offset (e.g. legacy Sakura rows)
    first_calls = selected_rows[0]["functions"]["source_ref"]["calls"]
    last_calls = selected_rows[-1]["functions"]["source_ref"]["calls"]
    if not first_calls or not last_calls:
        _fail("选段首尾缺少原作调用位置，无法确定所属函数。")
    start_off = first_calls[0]["offset"]
    end_off = last_calls[-1]["offset"]
    for fn in functions:
        if fn.start <= start_off < fn.end:
            if not (fn.start <= end_off < fn.end):
                _fail("选段首尾不在同一个原作函数内，不能跨函数删除。")
            return fn
    _fail(f"无法定位调用点 0x{start_off:X} 所属的原作函数。")
    return None


def _build_row_spans(
    func: Any,
    rows: Sequence[dict[str, Any]],
    print_target: int,
) -> dict[int, _RowSpan]:
    ins_list = func.instructions
    off_to_idx = {ins.offset: idx for idx, ins in enumerate(ins_list)}
    print_indices = [
        idx
        for idx, ins in enumerate(ins_list)
        if ins.mnemonic == "call" and ins.operands.get("target") == print_target
    ]
    spans: dict[int, _RowSpan] = {}
    for row in rows:
        num = row["number"]
        calls = row["functions"]["source_ref"]["calls"]
        if not calls or calls[-1]["target"] != print_target:
            _fail(f"第 {num} 句末尾缺少预期的台词显示调用 0x{print_target:X}。")
        first_off = calls[0]["offset"]
        end_call_off = calls[-1]["offset"]
        first_idx = off_to_idx.get(first_off)
        end_call_idx = off_to_idx.get(end_call_off)
        if first_idx is None or end_call_idx is None:
            _fail(f"第 {num} 句调用偏移不在所属函数 0x{func.start:X} 的指令边界上。")
        if ins_list[end_call_idx].mnemonic != "call" or ins_list[end_call_idx].operands.get("target") != print_target:
            _fail(f"第 {num} 句末尾指令 0x{end_call_off:X} 与台词显示调用不符。")
        pos = bisect_left(print_indices, end_call_idx)
        start_idx = print_indices[pos - 1] + 1 if pos > 0 else 1
        end_idx = end_call_idx + 1
        if not (1 <= start_idx <= first_idx <= end_call_idx < end_idx < len(ins_list)):
            _fail(f"第 {num} 句字节码边界异常，无法安全定位跳转起止点。")
        spans[num] = _RowSpan(
            number=num,
            start_idx=start_idx,
            end_idx=end_idx,
            start_offset=ins_list[start_idx].offset,
            end_offset=ins_list[end_idx].offset,
        )
    return spans


def _is_cloned_motion_wrapper(
    payload: bytes,
    active: bytes,
    target: int,
    chain_last: tuple[int, int] | None,
) -> bool:
    """Check if an EOF function is a byte-structural clone of MOTION.chain[-1]."""
    if chain_last is None:
        return False
    orig_start, orig_end = chain_last
    length = orig_end - orig_start
    if length < 5 or not (0 <= target <= len(payload) - length):
        return False
    pos = orig_start
    while pos < orig_end:
        rel = pos - orig_start
        op = active[pos]
        if payload[target + rel] != op:
            return False
        endpos = pos + 1
        if op in _OPERAND_FORMATS:
            _, endpos = _read_operand(active, endpos, _OPERAND_FORMATS[op], orig_end)
        if op not in (2, 6, 7, 10):
            if payload[target + rel : target + (endpos - orig_start)] != active[pos:endpos]:
                return False
        pos = endpos
    return True


def _decode_push_slice(
    data: bytes,
    start: int,
    end: int,
    site: int,
) -> tuple[list[Any], frozenset[int]]:
    """Decode literal push instructions from ``data[start:end]`` (for in-place edits)."""
    stack: list[tuple[Any, bool]] = []
    pos = start
    while pos < end:
        op = data[pos]
        if op == 0x00:
            pos += 1
        elif op == 0x08:
            stack.append((None, False))
            pos += 1
        elif op == 0x09:
            stack.append((True, False))
            pos += 1
        elif op == 0x0C:
            if pos + 2 > end:
                _fail(f"调用点 0x{site:X} 前参数解码越界。")
            stack.append((unpack_from("<b", data, pos + 1)[0], False))
            pos += 2
        elif op == 0x0B:
            if pos + 3 > end:
                _fail(f"调用点 0x{site:X} 前参数解码越界。")
            stack.append((unpack_from("<h", data, pos + 1)[0], False))
            pos += 3
        elif op == 0x0A:
            if pos + 5 > end:
                _fail(f"调用点 0x{site:X} 前参数解码越界。")
            stack.append((unpack_from("<i", data, pos + 1)[0], False))
            pos += 5
        elif op == 0x0D:
            if pos + 5 > end:
                _fail(f"调用点 0x{site:X} 前参数解码越界。")
            stack.append((unpack_from("<f", data, pos + 1)[0], False))
            pos += 5
        elif op == 0x19:
            if not stack:
                _fail(f"调用点 0x{site:X} 前 neg 缺少操作数。")
            val, dyn = stack[-1]
            if not dyn and type(val) in (int, float):
                stack[-1] = (-val, False)
            else:
                stack[-1] = (None, True)
            pos += 1
        elif op in (0x1A, 0x1B):
            if len(stack) < 2:
                _fail(f"调用点 0x{site:X} 前算术指令缺少操作数。")
            (a, da), (b, db) = stack[-2], stack[-1]
            if not da and not db and _is_int(a) and _is_int(b):
                stack[-2:] = [(a + b if op == 0x1A else a - b, False)]
            else:
                stack[-2:] = [(None, True)]
            pos += 1
        else:
            _fail(f"调用点 0x{site:X} 前存在无法解析的改写参数指令 0x{op:02X}。")
    vals = [v for v, _ in stack]
    dyns = frozenset(i for i, (_, d) in enumerate(stack) if d)
    return vals, dyns


def _unwrap_eof_helper(
    payload: bytes,
    active: bytes,
    helper_addr: int,
    caller_args: tuple[Any, ...],
    caller_dyn: frozenset[int],
    orig_offset: int,
    orig_len: int,
    by_start: Mapping[int, Any],
    *,
    motion_entry: int | None,
    motion_chain_last: tuple[int, int] | None,
    depth: int = 0,
) -> list[_EffectiveCall]:
    """Recursively unwrap Studio V2 EOF helpers into flat native calls."""
    if depth > _MAX_HELPER_DEPTH:
        _fail(f"调用点 0x{orig_offset:X} 的附加辅助函数嵌套过深，无法解析。")
    if not (orig_len <= helper_addr <= len(payload) - 4):
        _fail(f"调用点 0x{orig_offset:X} 的附加辅助函数地址 0x{helper_addr:X} 越界。")

    # Cloned round-trip motion wrapper (from original_motion / original_action_delta)
    if motion_entry is not None and _is_cloned_motion_wrapper(payload, active, helper_addr, motion_chain_last):
        return [
            _EffectiveCall(
                target=motion_entry,
                args=caller_args,
                dyn=caller_dyn,
                orig_offset=orig_offset,
                from_helper=True,
            )
        ]

    if payload[helper_addr] != _INIT_STACK_OPCODE:
        _fail(f"调用点 0x{orig_offset:X} 的附加辅助函数 0x{helper_addr:X} 缺少 init_stack 头。")
    arity = payload[helper_addr + 1]
    locals_cnt = payload[helper_addr + 2]
    if locals_cnt != 0:
        _fail(f"调用点 0x{orig_offset:X} 的附加辅助函数 0x{helper_addr:X} 含局部变量（{locals_cnt}），无法静态解析。")
    if arity != len(caller_args):
        _fail(
            f"调用点 0x{orig_offset:X} 的附加辅助函数 0x{helper_addr:X} 参数数量（{arity}）"
            f"与调用方（{len(caller_args)}）不符。"
        )

    pos = helper_addr + 3
    limit = len(payload)
    stk: list[tuple[Any, bool]] = []
    out: list[_EffectiveCall] = []
    saved_return = False

    while pos < limit:
        op = payload[pos]
        if op == 0x00:
            pos += 1
        elif op == 0x08:
            stk.append((None, False))
            pos += 1
        elif op == 0x09:
            stk.append((True, False))
            pos += 1
        elif op == 0x0C:
            if pos + 2 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 指令截断。")
            stk.append((unpack_from("<b", payload, pos + 1)[0], False))
            pos += 2
        elif op == 0x0B:
            if pos + 3 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 指令截断。")
            stk.append((unpack_from("<h", payload, pos + 1)[0], False))
            pos += 3
        elif op == 0x0A:
            if pos + 5 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 指令截断。")
            stk.append((unpack_from("<i", payload, pos + 1)[0], False))
            pos += 5
        elif op == 0x0D:
            if pos + 5 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 指令截断。")
            stk.append((unpack_from("<f", payload, pos + 1)[0], False))
            pos += 5
        elif op == 0x0E:
            if pos + 2 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 字符串截断。")
            slen = payload[pos + 1]
            if pos + 2 + slen > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 字符串越界。")
            stk.append((payload[pos + 2 : pos + 2 + slen], False))
            pos += 2 + slen
        elif op == 0x10:  # push_stack (forwarded argument)
            if pos + 2 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} 指令截断。")
            slot = unpack_from("<b", payload, pos + 1)[0]
            arg_idx = slot + arity + 1
            if not (0 <= arg_idx < arity):
                _fail(f"附加辅助函数 0x{helper_addr:X} 读取非转发栈槽 {slot}，无法静态解析。")
            stk.append((caller_args[arg_idx], arg_idx in caller_dyn))
            pos += 2
        elif op == 0x14:  # push_return (before suffix_code + retv)
            if stk or saved_return:
                _fail(f"附加辅助函数 0x{helper_addr:X} 含无法解析的 push_return。")
            saved_return = True
            pos += 1
        elif op == 0x19:  # neg
            if not stk:
                _fail(f"附加辅助函数 0x{helper_addr:X} 栈下溢。")
            val, d = stk[-1]
            if not d and type(val) in (int, float):
                stk[-1] = (-val, False)
            else:
                stk[-1] = (None, True)
            pos += 1
        elif op == _CALL_OPCODE:
            if pos + 5 > limit:
                _fail(f"附加辅助函数 0x{helper_addr:X} CALL 截断。")
            callee = unpack_from("<I", payload, pos + 1)[0]
            pos += 5
            if callee < orig_len:
                fn = by_start.get(callee)
                if fn is None:
                    _fail(f"附加辅助函数 0x{helper_addr:X} 调用了未知原作地址 0x{callee:X}。")
                c_arity = fn.args
            else:
                if not (orig_len <= callee <= limit - 3) or payload[callee] != _INIT_STACK_OPCODE:
                    _fail(f"附加辅助函数 0x{helper_addr:X} 调用了无效扩展目标 0x{callee:X}。")
                c_arity = payload[callee + 1]
            if len(stk) != c_arity:
                _fail(
                    f"附加辅助函数 0x{helper_addr:X} 调用 0x{callee:X} 栈参数数 {len(stk)} 与签名 {c_arity} 不符。"
                )
            c_args = tuple(v for v, _ in stk)
            c_dyn = frozenset(i for i, (_, d) in enumerate(stk) if d)
            stk.clear()
            if callee >= orig_len:
                out.extend(
                    _unwrap_eof_helper(
                        payload,
                        active,
                        callee,
                        c_args,
                        c_dyn,
                        orig_offset,
                        orig_len,
                        by_start,
                        motion_entry=motion_entry,
                        motion_chain_last=motion_chain_last,
                        depth=depth + 1,
                    )
                )
            else:
                out.append(
                    _EffectiveCall(
                        target=callee,
                        args=c_args,
                        dyn=c_dyn,
                        orig_offset=orig_offset,
                        from_helper=True,
                    )
                )
        elif op == _RET_OPCODE:
            if stk or saved_return:
                _fail(f"附加辅助函数 0x{helper_addr:X} 返回前栈未平衡。")
            return out
        elif op == _RETV_OPCODE:
            if stk or not saved_return:
                _fail(f"附加辅助函数 0x{helper_addr:X} retv 状态异常。")
            return out
        else:
            _fail(f"调用点 0x{orig_offset:X} 的附加辅助函数 0x{helper_addr:X} 含未支持指令 0x{op:02X}。")

    _fail(f"附加辅助函数 0x{helper_addr:X} 未以 ret/retv 结束。")
    return []


def _extract_calls_in_slice(
    payload: bytes,
    active: bytes,
    func: Any,
    start_idx: int,
    end_idx: int,
    by_start: Mapping[int, Any],
    *,
    read_payload: bool,
    watched_globals: frozenset[int] = frozenset(),
    particle_targets: frozenset[int] = frozenset(),
    motion_entry: int | None = None,
    motion_chain_last: tuple[int, int] | None = None,
    call_meta_by_offset: Mapping[int, dict[str, Any]] | None = None,
) -> list[_EffectiveCall]:
    """Extract effective calls across ``func.instructions[start_idx:end_idx]``."""
    ins_list = func.instructions
    orig_len = len(active)
    stack: list[tuple[Any, bool, int]] = []  # (value, is_dynamic, first_push_offset)
    writes: list[tuple[int, int]] = []
    out: list[_EffectiveCall] = []

    for idx in range(start_idx, end_idx):
        ins = ins_list[idx]
        op = ins.mnemonic
        if op == "push_string":
            stack.append(({"_str": ins.text, "offset": ins.offset}, False, ins.offset))
        elif op == "push_nil":
            stack.append((None, False, ins.offset))
        elif op == "push_true":
            stack.append((True, False, ins.offset))
        elif op == "push_false":
            stack.append((False, False, ins.offset))
        elif op in ("push_i8", "push_i16", "push_i32", "push_f32"):
            stack.append((ins.operands["value"], False, ins.offset))
        elif op == "neg":
            if stack:
                val, dyn, soff = stack[-1]
                if not dyn and type(val) in (int, float):
                    stack[-1] = (-val, False, soff)
                else:
                    stack[-1] = (None, True, soff)
        elif op in ("add", "sub"):
            if len(stack) >= 2:
                (a, da, sa), (b, db, _) = stack[-2], stack[-1]
                if not da and not db and _is_int(a) and _is_int(b):
                    stack[-2:] = [(a + b if op == "add" else a - b, False, sa)]
                else:
                    stack[-2:] = [(None, True, sa)]
        elif op in _BINARY_OPS:
            if len(stack) >= 2:
                sa = stack[-2][2]
                stack[-2:] = [(None, True, sa)]
        elif op in _DYNAMIC_PUSH_OPS:
            stack.append((None, True, ins.offset))
        elif op == "pop_global":
            gid = ins.operands["value"]
            val, dyn, _ = stack.pop() if stack else (None, True, ins.offset)
            if gid in watched_globals and not dyn and _is_int(val):
                writes.append((gid, val))
            stack.clear()
        elif op == "call":
            orig_target = ins.operands["target"]
            tf = by_start.get(orig_target)
            nargs = tf.args if tf is not None else len(stack)
            if nargs <= len(stack):
                raw_items = stack[-nargs:] if nargs else []
                if nargs:
                    del stack[-nargs:]
            else:
                pad = [(None, True, ins.offset)] * (nargs - len(stack))
                raw_items = pad + stack
                stack.clear()

            has_str = any(isinstance(v, dict) and "_str" in v for v, _, _ in raw_items)
            c_args = [
                (v["_str"] if (isinstance(v, dict) and "_str" in v) else v)
                for v, _, _ in raw_items
            ]
            c_dyn = frozenset(i for i, (_, d, _) in enumerate(raw_items) if d)
            site = ins.offset
            meta = call_meta_by_offset.get(site) if call_meta_by_offset else None
            ekind = meta.get("event_kind") if meta else None

            # Check if literal argument bytes before `site` were rewritten in-place in `payload`
            if read_payload and raw_items and not has_str and not c_dyn:
                args_start = raw_items[0][2]
                if active[args_start:site] != payload[args_start:site]:
                    new_args, new_dyn = _decode_push_slice(payload, args_start, site, site)
                    if len(new_args) != nargs:
                        _fail(f"调用点 0x{site:X} 前的改写参数数量（{len(new_args)}）与预期（{nargs}）不符。")
                    c_args = new_args
                    c_dyn = new_dyn

            p_setup: tuple[tuple[int, int], ...] = ()
            if writes:
                if orig_target in particle_targets:
                    p_setup = tuple(writes)
                writes.clear()

            if not read_payload:
                out.append(
                    _EffectiveCall(
                        target=orig_target,
                        args=tuple(c_args),
                        dyn=c_dyn,
                        orig_offset=site,
                        from_helper=False,
                        particle_setup=p_setup,
                        event_kind=ekind,
                    )
                )
                stack.clear()
                continue

            # Inspect actual instruction at `site` in `payload`
            p_op = payload[site]
            if p_op == _CALL_OPCODE:
                cur_target = unpack_from("<I", payload, site + 1)[0]
                if cur_target >= orig_len:
                    unwrapped = _unwrap_eof_helper(
                        payload,
                        active,
                        cur_target,
                        tuple(c_args),
                        c_dyn,
                        site,
                        orig_len,
                        by_start,
                        motion_entry=motion_entry,
                        motion_chain_last=motion_chain_last,
                    )
                    if p_setup and unwrapped:
                        first_u = unwrapped[0]
                        unwrapped[0] = _EffectiveCall(
                            target=first_u.target,
                            args=first_u.args,
                            dyn=first_u.dyn,
                            orig_offset=first_u.orig_offset,
                            from_helper=first_u.from_helper,
                            particle_setup=p_setup,
                            event_kind=first_u.event_kind,
                        )
                    out.extend(unwrapped)
                else:
                    out.append(
                        _EffectiveCall(
                            target=cur_target,
                            args=tuple(c_args),
                            dyn=c_dyn,
                            orig_offset=site,
                            from_helper=False,
                            particle_setup=p_setup,
                            event_kind=ekind,
                        )
                    )
            elif p_op == _JMP_OPCODE:
                # Recognize recast_native's entry trampoline: `call entry_fn; jmp next`
                tramp = unpack_from("<I", payload, site + 1)[0]
                if (
                    orig_len <= tramp <= len(payload) - 10
                    and payload[tramp] == _CALL_OPCODE
                    and payload[tramp + 5] == _JMP_OPCODE
                ):
                    entry_fn = unpack_from("<I", payload, tramp + 1)[0]
                    next_tramp = unpack_from("<I", payload, tramp + 6)[0]
                    out.extend(
                        _unwrap_eof_helper(
                            payload,
                            active,
                            entry_fn,
                            (),
                            frozenset(),
                            site,
                            orig_len,
                            by_start,
                            motion_entry=motion_entry,
                            motion_chain_last=motion_chain_last,
                        )
                    )
                    _fail(
                        f"调用点 0x{site:X} 挂接了扩展跳转补丁 0x{next_tramp:X}，无法在删除区间内安全展开。"
                    )
                _fail(f"调用点 0x{site:X} 已被跳转补丁占用，无法安全解析或删除。")
            else:
                _fail(f"调用点 0x{site:X} 不是有效 CALL 指令（实际操作码 0x{p_op:02X}）。")
            stack.clear()
        else:
            stack.clear()
    return out


def _verify_cut_block_safety(
    doc: HcbDocument,
    func: Any,
    start_idx: int,
    end_idx: int,
    a: int,
    b: int,
    by_start: Mapping[int, Any],
    *,
    allowed_pop_globals: frozenset[int],
    particle_targets: frozenset[int],
) -> tuple[int, int, bool]:
    """Prove ``[cut_start, cut_end)`` is linear, boundary-safe, stack-balanced, and side-effect-safe.

    Returns ``(cut_start, cut_end, has_incoming_at_start)``.
    """
    ins_list = func.instructions
    cut_start = ins_list[start_idx].offset
    cut_end = ins_list[end_idx].offset
    if cut_end - cut_start < 5:
        _fail(f"删除区间第 {a}～{b} 句字节长度不足 5 字节（{cut_end - cut_start}），无法写入跳转指令。")

    # 1. Check all instructions inside [start_idx, end_idx)
    depth = 0
    pending_global_writes: list[tuple[int, int]] = []  # (offset, gid)
    for idx in range(start_idx, end_idx):
        ins = ins_list[idx]
        op = ins.mnemonic
        if op in _CONTROL_OPS:
            _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 含控制流指令（{op}），存在分支、循环或返回，无法安全删除。")
        if op == "syscall":
            _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 含直接系统调用，无法安全跳过。")
        if op == "push_return":
            _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 依赖函数返回值（push_return），无法安全跳过。")
        if op in _FORBIDDEN_WRITE_OPS:
            _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 存在变量写入副作用（{op}），无法安全删除。")
        if op == "nop":
            continue
        if op in _PUSH_LITERAL_OPS or op == "push_string" or op in _DYNAMIC_PUSH_OPS:
            depth += 1
        elif op == "push_top":
            if depth < 1:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 栈下溢。")
            depth += 1
        elif op in _UNARY_OPS:
            if depth < 1:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 栈下溢。")
        elif op in _BINARY_OPS:
            if depth < 2:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 栈下溢。")
            depth -= 1
        elif op == "pop_global":
            gid = ins.operands["value"]
            if depth < 1:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 栈下溢。")
            depth -= 1
            if gid not in allowed_pop_globals:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 写入全局变量 global[{gid}]，含变量副作用，无法安全删除。")
            if idx == start_idx or ins_list[idx - 1].mnemonic not in ("push_i8", "push_i16", "push_i32"):
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 对 global[{gid}] 写入了非常量值，无法安全桥接。")
            pending_global_writes.append((ins.offset, gid))
        elif op == "call":
            target = ins.operands["target"]
            fn = by_start.get(target)
            if fn is None:
                _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 调用了未知目标 0x{target:X}。")
            if depth != fn.args:
                _fail(
                    f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 调用 0x{target:X} 时栈深度 {depth} 与参数数 {fn.args} 不一致。"
                )
            depth = 0
            if pending_global_writes:
                if target not in particle_targets:
                    w_off, w_gid = pending_global_writes[0]
                    _fail(
                        f"删除区间第 {a}～{b} 句内 0x{w_off:X} 的 global[{w_gid}] 写入未绑定到受支持粒子调用，无法安全删除。"
                    )
                pending_global_writes.clear()
        else:
            _fail(f"删除区间第 {a}～{b} 句内 0x{ins.offset:X} 存在未支持指令（{op}），无法安全删除。")

    if depth != 0:
        _fail(f"删除区间第 {a}～{b} 句末尾操作数栈未清零（剩余 {depth}），无法安全跳转。")
    if pending_global_writes:
        w_off, w_gid = pending_global_writes[0]
        _fail(f"删除区间第 {a}～{b} 句内 0x{w_off:X} 存在未消耗的全局变量 global[{w_gid}] 写入。")

    # 2. Check full-HCB incoming jumps / calls / entry point
    if cut_start < doc.header.entry_point < cut_end:
        _fail(f"原作入口点 0x{doc.header.entry_point:X} 落入删除区间第 {a}～{b} 句内部。")

    has_incoming_at_start = False
    for ins in doc.instructions:
        op = ins.mnemonic
        if op in ("jmp", "jz"):
            target = ins.operands["target"]
            if cut_start < target < cut_end:
                _fail(f"存在跳入删除区间第 {a}～{b} 句内部的跳转（0x{ins.offset:X} -> 0x{target:X}），无法安全删除。")
            if target == cut_start:
                has_incoming_at_start = True
        elif op == "call":
            target = ins.operands["target"]
            if cut_start <= target < cut_end:
                _fail(f"存在调用指向删除区间第 {a}～{b} 句内部（0x{ins.offset:X} -> 0x{target:X}），无法安全删除。")

    return cut_start, cut_end, has_incoming_at_start


# ---------------------------------------------------------------------------
# Sakura, Moyu state simulation & minimal bridge compiler
# ---------------------------------------------------------------------------


def _build_sakura_wrapper_lookup(catalog: SakuraCatalog) -> dict[tuple[int, int, int, int], int]:
    """Build unique (who, pose, outfit, frame) -> 10-arg canonical wrapper lookup."""
    lookup: dict[tuple[int, int, int, int], int] = {}
    ambiguous: set[tuple[int, int, int, int]] = set()
    by_start = catalog.by_start
    for addr, ident in catalog.portrait_wrappers.items():
        fn = by_start.get(addr)
        if fn is None or fn.args != 10:
            continue
        key = tuple(ident)
        if key in lookup:
            ambiguous.add(key)
        else:
            lookup[key] = addr
    for key in ambiguous:
        lookup.pop(key, None)
    return lookup


def _transient_wait(call, wait_sync, strict, reject):
    if wait_sync is None:
        return False
    timed = wait_sync.timed_waits.get(call.target)
    camera = wait_sync.camera_waits.get(call.target)
    if not (timed or camera):
        return False
    if strict:
        if call.dyn:
            reject("等待含运行时计算参数，无法静态桥接。")
        _, err = resolve_timed_wait(timed, call.args) if timed else resolve_camera_wait(camera, call.args)
        if err:
            reject(err)
    return True


def _sakura_apply_call(
    st: _SakuraState,
    call: _EffectiveCall,
    catalog: SakuraCatalog,
    shakes: frozenset[int],
    wrapper_lookup: Mapping[tuple[int, int, int, int], int],
    *,
    strict: bool,
    line_hint: int,
) -> bool:
    """Apply one effective Sakura call to ``st``. Returns True if recognized."""
    t = call.target
    args = call.args
    dyn = call.dyn
    g = st.globals_state
    p_start = catalog.particles_start
    p_stop = catalog.particles_stop

    def reject(reason: str) -> None:
        _fail(f"删除区间第 {line_hint} 句 0x{call.orig_offset:X}：{reason}")

    # 1. Dialogue / Speaker / Transient motions / Shakes / One-shot sounds
    if t == PRINT_TARGET or t in catalog.speaker_wrappers or t == MOTION_WRAPPER or t in shakes or t == SE_SYS_PLAY:
        return True
    if t == LOCATION_TITLE:
        return True
    if _transient_wait(call, catalog.wait_sync_spec, strict, reject):
        return True

    # 2. Pure bookkeeping
    if t == CALENDAR_SET:
        if 0 in dyn or not args or not _is_int(args[0]):
            if strict:
                reject("日期/时段设置（CALENDAR_SET）含动态参数，无法静态桥接。")
            return True
        g[1247] = args[0]
        return True
    if t == CALENDAR_SAVE:
        g[1248] = g.get(1247, 1)
        return True
    if t == CALENDAR_RESTORE:
        g[1247] = g.get(1248, 1)
        return True
    if t == FLASHBACK_SET:
        if 0 in dyn or not args or not _is_int(args[0]) or not (0 <= args[0] <= 2):
            if strict:
                reject("回忆色调模式（FLASHBACK_SET）参数异常或动态，无法静态桥接。")
            return True
        g[1250] = args[0]
        return True
    if t == CHAPTER_META:
        if dyn:
            if strict:
                reject("章节信息调用（CHAPTER_META）含动态参数。")
            return True
        st.chapter_meta = (t, args)
        return True
    if t == ENV_UNMUTE:
        g[273] = None
        return True

    # The interlude ends by stopping the effect channels and calling the
    # same black reset as a scene change. Do not replay the card in a cut.
    if t == EYECATCH:
        if (dyn or len(args) != 5 or args[0] is not None or args[1] is not None
                or args[2] not in (None, 1) or args[3] is not None or args[4] not in (None, 1)):
            if strict:
                reject("幕间动画含动态或未知控制参数，无法确定结束状态。")
            return False
        st.loop_se.clear()
        st.env = None
        st.env_call = None
        t = STAGE_CLEAR_BLACK

    # 3. Stage clears
    if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE):
        color = "black" if t == STAGE_CLEAR_BLACK else "white"
        st.visual_mode = f"clear_{color}"
        st.screen_hidden = color
        st.pending_clear = color
        st.had_visual_since_clear = False
        st.bg_res = None
        st.bg_plane.clear()
        st.bg_call = None
        st.bg_dynamic = False
        st.cg_res = None
        st.cg_call = None
        st.cg_view = (0, 0, 2000)
        st.actors.clear()
        st.camera = (0, 0, 0)
        st.halo = None
        st.screen_light = None
        st.actor_fx = None
        g[310] = 1
        return True

    if t in (STAGE_CLEAR_ALT1, STAGE_CLEAR_ALT2):
        if strict:
            reject(f"包含未建模清屏方式 0x{t:X}，无法安全桥接。")
        st.actors.clear()
        st.actor_fx = None
        return False

    # 4. Native transition
    if t == TRANSITION_TARGET:
        if strict and (dyn or any(a is not None for a in args[2:])):
            reject("转场调用（0x55D3D）含动态参数或未支持附加项。")
        if st.pending_clear is not None and not st.had_visual_since_clear:
            st.screen_hidden = st.pending_clear
        elif st.had_visual_since_clear:
            st.screen_hidden = None
        st.pending_clear = None
        st.had_visual_since_clear = False
        g[310] = 0
        return True

    if t in catalog.flash_hold_wrappers:
        if strict and (dyn or args):
            reject(f"闪屏保持包装（0x{t:X}）含动态或意外参数，无法静态桥接。")
        color, _cover_ms, _wait_ms, flag_gid = catalog.flash_hold_wrappers[t]
        st.screen_hidden = color
        st.had_visual_since_clear = False
        g[310] = 0
        if flag_gid is not None:
            g[flag_gid] = True
        return True

    # 5. Background wrapper
    if t in catalog.bg_wrappers:
        if dyn:
            if strict:
                reject(f"背景调用 0x{t:X} 含运行时计算参数，无法静态桥接。")
            st.bg_dynamic = True
            return True
        plane: dict[str, int] = {}
        bg_res, env_num, new_g = eval_bg_wrapper(catalog, t, list(args), dict(g), plane=plane)
        g.update(new_g)
        if not bg_res:
            if strict:
                reject(f"背景包装 0x{t:X} 无法静态解析背景资源。")
            return True
        st.visual_mode = "bg"
        st.bg_res = bg_res
        st.bg_plane = plane
        st.bg_call = (t, args, g.get(1247, 1), g.get(1250, 0))
        st.bg_dynamic = False
        st.cg_res = None
        st.cg_call = None
        st.screen_hidden = None
        st.had_visual_since_clear = True
        if env_num is not None and not g.get(273):
            st.env = env_num
            st.env_call = None
        return True

    # 6. CG wrapper & CG motion
    if t in catalog.cg_wrappers:
        if dyn:
            if strict:
                reject(f"CG 调用 0x{t:X} 含运行时计算参数，无法静态桥接。")
            return True
        prev_view = st.cg_view if st.cg_res else (0, 0, 2000)
        frame = _cg_frame(list(args), prev_view, motion=False)
        if frame is None:
            if strict:
                reject(f"CG 调用 0x{t:X} 含未支持的构图参数，无法静态桥接。")
            frame = prev_view
        st.visual_mode = "cg"
        st.cg_res = catalog.cg_wrappers[t]
        st.cg_call = (t, args)
        st.cg_view = frame
        st.bg_res = None
        st.bg_plane.clear()
        st.bg_call = None
        st.screen_hidden = None
        st.had_visual_since_clear = True
        st.actors.clear()
        st.actor_fx = None
        if catalog.cg_reveal_flag is not None and g.get(catalog.cg_reveal_flag[0]) is True:
            g[catalog.cg_reveal_flag[0]] = None
        return True

    if t == CG_MOTION:
        if dyn or not st.cg_res:
            if strict:
                reject("CG 运动（0x5207E）缺少当前 CG 或含动态参数，无法静态桥接。")
            return True
        frame = _cg_frame(list(args), st.cg_view, motion=True)
        if frame is None:
            if strict:
                reject("CG 运动（0x5207E）含未支持的旋转或控制参数，无法静态桥接。")
            return True
        st.cg_view = frame
        return True

    # 7. Audio (BGM, ENV, SE)
    if t in catalog.bgm_wrappers:
        if dyn:
            if strict:
                reject(f"BGM 调用 0x{t:X} 含动态参数，无法静态桥接。")
            return True
        st.bgm_track = catalog.bgm_wrappers[t]
        st.bgm_call = (t, args)
        return True

    if t == BGM_STOP:
        st.bgm_track = None
        st.bgm_call = None
        return True

    if t == ENV_STOP:
        st.env = None
        st.env_call = None
        g[273] = True
        return True

    if t == ENV_PLAY:
        if dyn or not args or not _is_int(args[0]):
            if strict:
                reject("环境音调用（0x54EB1）含动态参数，无法静态桥接。")
            return True
        st.env = args[0]
        st.env_call = (t, args)
        return True

    if t == SE_PLAY:
        if strict and (0 in dyn or 1 in dyn or 2 in dyn or not args or not _is_int(args[0])):
            reject("音效调用（0x547D2）含动态编号或循环控制参数，无法判断是否为持续音效。")
        if len(args) >= 3 and _is_int(args[0]):
            se_id, arg1, arg2 = args[0], args[1], args[2]
            if arg2 == 0:
                st.loop_se.pop(se_id, None)
            elif arg2 in (None, 1):
                if arg1 == 1:
                    if strict and 3 in dyn:
                        reject(f"循环音效 {se_id} 的音量参数为运行时计算值，无法静态桥接。")
                    vol = args[3] if (len(args) > 3 and _is_int(args[3]) and 0 <= args[3] <= 100) else 100
                    st.loop_se[se_id] = vol
                # One-shot SE (arg1 != 1) intentionally omitted.
            elif strict:
                reject(f"音效调用（0x547D2）模式参数 {arg2!r} 未识别，无法判断副作用。")
        return True

    # 8. Camera
    if t == CAM_RESET:
        st.camera = (0, 0, 0)
        return True

    if t in (CAM_CUT, CAM_MOVE):
        if len(args) < 3:
            if strict:
                reject(f"镜头调用 0x{t:X} 参数不足。")
            return True
        if strict and dyn.intersection({0, 1, 2}):
            reject(f"镜头调用 0x{t:X} 含运行时计算坐标，无法静态桥接。")
        if strict and t == CAM_MOVE and any(a is not None for a in args[4:]):
            reject("镜头移动（0x526A3）含未支持的附加控制参数，无法静态桥接。")
        cx = args[0] if _is_int(args[0]) else st.camera[0]
        cy = args[1] if _is_int(args[1]) else st.camera[1]
        cz = args[2] if _is_int(args[2]) else st.camera[2]
        st.camera = (cx, cy, cz)
        g[310] = 0
        return True

    # 9. Portraits
    if t in catalog.portrait_wrappers:
        who, pose, outfit, frame = catalog.portrait_wrappers[t]
        if args and 0 not in dyn and args[0] == -10:
            return True
        prev = st.actors.get(who)
        if all(a is None for a in args) and not dyn:
            if prev is None:
                if strict:
                    reject(f"角色 {who} 不在舞台上却执行了全 Nil 表情/换装调用，无法确定站位。")
                return True
            prev.wrapper = t
            prev.pose = pose
            prev.outfit = outfit
            prev.frame = frame
            prev.expr_override = None
            return True
        pos_dyn = bool(dyn.intersection({0, 1, 3, 4, 5}))
        if strict and (pos_dyn or any(i in dyn for i in range(6, len(args)))):
            reject(f"角色 {who} 的立绘调用 0x{t:X} 含运行时计算站位/附加参数，无法静态桥接。")
        size_code = args[0] if (len(args) > 0 and _is_int(args[0]) and 0 not in dyn) else (prev.size_code if prev else 0)
        pos = args[1] if (len(args) > 1 and _is_int(args[1]) and 1 not in dyn) else (prev.position if prev else 1)
        z = args[3] if (len(args) > 3 and _is_int(args[3]) and 3 not in dyn) else (prev.z if prev else 1200)
        inherit_xy = bool(prev and len(args) > 1 and args[1] is None and 1 not in dyn)
        dx = args[4] if (len(args) > 4 and _is_int(args[4]) and 4 not in dyn) else (prev.dx if inherit_xy and prev else 0)
        dy = args[5] if (len(args) > 5 and _is_int(args[5]) and 5 not in dyn) else (prev.dy if inherit_xy and prev else 0)
        extra_map = dict(prev.extra_args) if (inherit_xy and prev) else {}
        for idx in range(6, len(args)):
            if idx not in dyn and args[idx] is not None:
                extra_map[idx] = args[idx]
        st.actors[who] = _SakuraActor(
            who=who,
            wrapper=t,
            pose=pose,
            outfit=outfit,
            frame=frame,
            size_code=size_code,
            position=pos,
            z=z,
            dx=dx,
            dy=dy,
            extra_args=tuple(sorted(extra_map.items())),
            position_unknown=pos_dyn or (bool(prev and prev.position_unknown) and inherit_xy),
            expr_override=None,
        )
        st.had_visual_since_clear = True
        return True

    if t == EXPR_CROSSFADE:
        if strict and (dyn.intersection({0, 1}) or len(args) < 2 or not _is_int(args[0]) or not _is_int(args[1])):
            reject("表情渐换调用（0x6996D）参数异常或动态，无法静态桥接。")
        if len(args) >= 2 and _is_int(args[0]) and _is_int(args[1]):
            who, frame = args[0], args[1]
            prev = st.actors.get(who)
            if prev is not None:
                prev.frame = frame
                new_w = wrapper_lookup.get((who, prev.pose, prev.outfit, frame))
                if new_w is not None:
                    prev.wrapper = new_w
                    prev.expr_override = None
                else:
                    prev.expr_override = frame
        return True

    if t == PORTRAIT_EXIT:
        if 0 in dyn or not args or not _is_int(args[0]):
            if strict:
                reject("立绘退场调用（0x60433）的角色参数非静态整数，无法静态桥接。")
            return True
        who = args[0]
        st.actors.pop(who, None)
        if st.actor_fx is not None and st.actor_fx[0] == who:
            st.actor_fx = None
        return True

    if t == PORTRAIT_BATCH_HIDE:
        # The queued portrait calls have already updated the final positions.
        # Commit/wait changes their timing only, not the set of visible actors.
        if (not dyn and len(args) == 4 and args[1] is None and args[3] is None
                and all(ms is None or (_is_int(ms) and ms >= 0) for ms in (args[0], args[2]))):
            return True
        if strict:
            reject("批量立绘提交含动态或未知控制参数，无法静态桥接。")
        return False

    # 10. Particles & stage/actor FX
    if p_start is not None and t == p_start:
        if dyn or not args or not _is_int(args[0]):
            if strict:
                reject("粒子启动调用含动态参数，无法静态桥接。")
            return True
        st.particle = (t, args, call.particle_setup)
        return True

    if p_stop is not None and t == p_stop:
        if dyn:
            if strict:
                reject("粒子停止调用含动态参数，无法静态桥接。")
            return True
        st.particle = None
        st.particle_stop_meta = (t, args, call.particle_setup)
        return True

    if t == HALO_WRAPPER:
        if dyn:
            if strict:
                reject("光晕特效调用（0x9CF45）含动态参数，无法静态桥接。")
            return True
        enable = 1 if (not args or args[0] is None) else args[0]
        st.halo = args if enable == 1 else None
        return True

    if t == SCREEN_LIGHT:
        if dyn:
            if strict:
                reject("画面光效调用（0x9D283）含动态参数，无法静态桥接。")
            return True
        if args:
            enable = args[0]
            flag = args[1] if len(args) > 1 else None
            if enable == 1 and flag != -2:
                st.screen_light = args
            elif enable != 1 and flag != -1:
                st.screen_light = None
        return True

    if t == ACTOR_FX_WRAPPER:
        if len(args) >= 3:
            if strict and dyn:
                reject("角色特效调用（0x56FB6）含动态参数，无法静态桥接。")
            who, preset, loop_flag = args[0], args[1], args[2]
            if _is_int(who) and _is_int(preset):
                if loop_flag == -1:
                    st.actor_fx = (who, preset, True, args[3:])
                else:
                    # Non-looping actor FX is transient (also replaces any prior loop FX).
                    st.actor_fx = None
        return True

    if t == ACTOR_FX_STOP:
        st.actor_fx = None
        return True

    if strict:
        reject(f"包含未建模原作函数调用 0x{t:X}，无法证明删除后可安全衔接。")
    return False


def _inspect_sakura_next_beat(
    payload: bytes,
    active: bytes,
    func: Any,
    next_span: _RowSpan | None,
    catalog: SakuraCatalog,
    shakes: frozenset[int],
    *,
    read_payload: bool,
) -> tuple[bool, bool]:
    """Return ``(has_native_transition, starts_with_stage_clear)`` for the next retained beat."""
    if next_span is None:
        return False, False
    ins_list = func.instructions
    # Only trust transition if it is unconditionally reached (no control ops before it).
    trans_idx: int | None = None
    for idx in range(next_span.start_idx, next_span.end_idx):
        ins = ins_list[idx]
        if ins.mnemonic in _CONTROL_OPS:
            return False, False
        if ins.mnemonic == "call" and ins.operands.get("target") == TRANSITION_TARGET:
            trans_idx = idx
            break
    if trans_idx is None:
        return False, False

    calls_before_trans = _extract_calls_in_slice(
        payload,
        active,
        func,
        next_span.start_idx,
        trans_idx + 1,
        catalog.by_start,
        read_payload=read_payload,
        watched_globals=_SAKURA_PARTICLE_GLOBALS,
        particle_targets=frozenset(t for t in (catalog.particles_start, catalog.particles_stop) if t is not None),
        motion_entry=MOTION_WRAPPER,
        motion_chain_last=SAKURA_MOTION.chain[-1][:2],
    )
    has_trans = any(c.target == TRANSITION_TARGET for c in calls_before_trans)
    if not has_trans:
        return False, False

    starts_with_clear = False
    for c in calls_before_trans:
        t = c.target
        if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE, EYECATCH):
            starts_with_clear = True
            break
        if (
            t in catalog.portrait_wrappers
            or t in catalog.bg_wrappers
            or t in catalog.cg_wrappers
            or t in catalog.flash_hold_wrappers
            or t in (PORTRAIT_EXIT, PORTRAIT_BATCH_HIDE, EXPR_CROSSFADE, CAM_CUT, CAM_MOVE, CAM_RESET,
                     CG_MOTION, HALO_WRAPPER, SCREEN_LIGHT, ACTOR_FX_WRAPPER, ACTOR_FX_STOP, TRANSITION_TARGET)
        ):
            break
        # Non-visual calls before STAGE_CLEAR (audio/particles/bookkeeping/shakes) are fine.
        if t in shakes:
            continue
    return True, starts_with_clear


def _sakura_actor_show_args(slot: _SakuraActor, wrapper_args: int, entrance: int | None) -> list[Any]:
    if slot.position_unknown:
        _fail(f"角色 {slot.who} 的站位依赖运行时计算参数，无法在删除衔接中静态重建。")
    if wrapper_args < 6:
        _fail(f"立绘包装 0x{slot.wrapper:X} 参数数量（{wrapper_args}）不足。")
    args: list[Any] = [None] * wrapper_args
    args[0] = slot.size_code
    args[1] = slot.position
    args[2] = entrance
    args[3] = slot.z
    args[4] = slot.dx if slot.dx != 0 else None
    args[5] = slot.dy if slot.dy != 0 else None
    for idx, val in slot.extra_args:
        if 6 <= idx < wrapper_args:
            args[idx] = val
    return args


def _sakura_visual_changed(before: _SakuraState, after: _SakuraState) -> bool:
    if (
        before.visual_mode != after.visual_mode
        or before.screen_hidden != after.screen_hidden
        or before.pending_clear != after.pending_clear
        or before.bg_res != after.bg_res
        or before.bg_plane != after.bg_plane
        or before.cg_res != after.cg_res
        or before.cg_view != after.cg_view
        or before.camera != after.camera
        or before.halo != after.halo
        or before.screen_light != after.screen_light
        or before.actor_fx != after.actor_fx
    ):
        return True
    if set(before.actors) != set(after.actors):
        return True
    return any(before.actors[w].visual_key() != after.actors[w].visual_key() for w in before.actors)


def _compile_sakura_bridge(
    payload: bytes,
    catalog: SakuraCatalog,
    before: _SakuraState,
    after: _SakuraState,
    *,
    next_has_transition: bool,
    next_starts_with_clear: bool,
    transition_ms: int,
    saw_stage_clear: bool,
    has_incoming_at_start: bool,
    cut_label: str,
) -> bytes:
    """Compile minimal native bridge bytecode transitioning ``before`` -> ``after``."""
    by_start = catalog.by_start
    code = bytearray()

    def call(target: int, args: Sequence[Any], label: str) -> None:
        _emit_verified_call(code, payload, by_start, target, args, label)

    visual_changed = _sakura_visual_changed(before, after)
    audio_changed = (
        before.bgm_track != after.bgm_track
        or before.env != after.env
        or bool(before.globals_state.get(273)) != bool(after.globals_state.get(273))
        or before.loop_se != after.loop_se
    )
    bookkeeping_changed = (
        before.globals_state.get(1247) != after.globals_state.get(1247)
        or before.globals_state.get(1248) != after.globals_state.get(1248)
        or before.globals_state.get(1250) != after.globals_state.get(1250)
        or before.chapter_meta != after.chapter_meta
    )
    particle_changed = before.particle != after.particle

    if catalog.cg_reveal_flag is not None:
        fg = catalog.cg_reveal_flag[0]
        if bool(before.globals_state.get(fg)) != bool(after.globals_state.get(fg)):
            _fail(f"{cut_label} 跨越了未消费的闪屏揭示标记，无法安全桥接。")

    if not visual_changed and not audio_changed and not bookkeeping_changed and not particle_changed:
        return b""

    if has_incoming_at_start:
        _fail(f"{cut_label} 起点存在外部汇入跳转且删除区间含状态变化，无法保证所有前置路径的状态一致。")

    # 1. Bookkeeping globals (must run before any BG wrapper reload)
    b_g1247, a_g1247 = before.globals_state.get(1247, 1), after.globals_state.get(1247, 1)
    b_g1248, a_g1248 = before.globals_state.get(1248, 1), after.globals_state.get(1248, 1)
    b_g1250, a_g1250 = before.globals_state.get(1250, 0), after.globals_state.get(1250, 0)
    if b_g1248 != a_g1248:
        call(CALENDAR_SET, [a_g1248], "CALENDAR_SET")
        call(CALENDAR_SAVE, [], "CALENDAR_SAVE")
        call(CALENDAR_SET, [a_g1247], "CALENDAR_SET")
    elif b_g1247 != a_g1247:
        call(CALENDAR_SET, [a_g1247], "CALENDAR_SET")
    if b_g1250 != a_g1250:
        call(FLASHBACK_SET, [a_g1250], "FLASHBACK_SET")
    if after.chapter_meta is not None and after.chapter_meta != before.chapter_meta:
        call(after.chapter_meta[0], after.chapter_meta[1], "CHAPTER_META")

    # 2. Continuous audio: BGM & looping SE (ENV reconciled with BG below)
    if before.bgm_track != after.bgm_track:
        if after.bgm_call is not None:
            call(after.bgm_call[0], after.bgm_call[1], "BGM")
        else:
            call(BGM_STOP, [0], "BGM_STOP")

    for se_id in sorted(set(before.loop_se) - set(after.loop_se)):
        call(SE_PLAY, [se_id, 0, 0, None, None], "SE_STOP")
    for se_id in sorted(after.loop_se):
        vol = after.loop_se[se_id]
        if before.loop_se.get(se_id) != vol:
            call(SE_PLAY, [se_id, 1, 1, vol, 0], "SE_LOOP")

    # 3. Particles (not cleared by STAGE_CLEAR)
    if particle_changed:
        if after.particle is not None:
            p_target, p_args, p_writes = after.particle
            for gid, val in p_writes:
                code.extend(_pop_global_bytes(gid, val))
            call(p_target, p_args, "PARTICLES_START")
        elif catalog.particles_stop is not None:
            if after.particle_stop_meta is not None:
                s_target, s_args, s_writes = after.particle_stop_meta
                for gid, val in s_writes:
                    code.extend(_pop_global_bytes(gid, val))
                call(s_target, s_args, "PARTICLES_STOP")
            else:
                call(catalog.particles_stop, [None], "PARTICLES_STOP")

    # Track live ENV / mute state as we emit BG or ENV calls
    cur_env = before.env
    cur_env_muted = bool(before.globals_state.get(273))
    target_env = after.env
    target_env_muted = bool(after.globals_state.get(273))

    def sync_env_before_bg() -> None:
        nonlocal cur_env, cur_env_muted
        if (target_env_muted or target_env is None) and not cur_env_muted:
            call(ENV_STOP, [0], "ENV_STOP")
            cur_env = None
            cur_env_muted = True
        elif not target_env_muted and target_env is not None and cur_env_muted:
            call(ENV_UNMUTE, [], "ENV_UNMUTE")
            cur_env_muted = False

    def finalize_env() -> None:
        nonlocal cur_env, cur_env_muted
        if target_env is None:
            if cur_env is not None or (target_env_muted and not cur_env_muted):
                call(ENV_STOP, [0], "ENV_STOP")
                cur_env = None
                cur_env_muted = True
            if not target_env_muted and cur_env_muted:
                call(ENV_UNMUTE, [], "ENV_UNMUTE")
                cur_env_muted = False
        else:
            if not target_env_muted and cur_env_muted:
                call(ENV_UNMUTE, [], "ENV_UNMUTE")
                cur_env_muted = False
            if cur_env != target_env:
                if after.env_call is not None:
                    call(after.env_call[0], after.env_call[1], "ENV_PLAY")
                else:
                    call(ENV_PLAY, [target_env], "ENV_PLAY")
                cur_env = target_env

    # 4. Visual stage bridging
    if visual_changed and not (next_has_transition and next_starts_with_clear):
        bg_or_cg_changed = (
            before.visual_mode != after.visual_mode
            or before.screen_hidden != after.screen_hidden
            or before.bg_res != after.bg_res
            or before.bg_plane != after.bg_plane
            or before.cg_res != after.cg_res
            or saw_stage_clear
        )
        can_reload_bg = (
            after.visual_mode == "bg"
            and after.bg_call is not None
            and not after.bg_dynamic
            and after.bg_call[2] == a_g1247
            and after.bg_call[3] == a_g1250
        )
        can_reload_cg = after.visual_mode == "cg" and after.cg_call is not None
        wants_dissolve = (not next_has_transition) and transition_ms > 0
        non_portrait_visual_changed = (
            before.camera != after.camera
            or before.halo != after.halo
            or before.screen_light != after.screen_light
            or before.cg_view != after.cg_view
        )
        use_full_scene_rebuild = (
            bg_or_cg_changed
            or (
                (wants_dissolve or next_has_transition)
                and (can_reload_bg or can_reload_cg)
                and (non_portrait_visual_changed or len(after.actors) > 0 or len(before.actors) > 0)
            )
        )

        if after.screen_hidden in ("black", "white"):
            clear_target = STAGE_CLEAR_WHITE if after.screen_hidden == "white" else STAGE_CLEAR_BLACK
            call(clear_target, [], "STAGE_CLEAR")
            if not next_has_transition and after.pending_clear is None:
                call(TRANSITION_TARGET, [0, transition_ms, None, None, None, None, None, None, None], "TRANSITION")
        elif use_full_scene_rebuild:
            if after.visual_mode == "bg":
                if not can_reload_bg:
                    _fail(f"{cut_label} 涉及清屏或背景切换，但无法静态确定目标背景调用。")
                assert after.bg_call is not None
                call(STAGE_CLEAR_BLACK, [], "STAGE_CLEAR_BLACK")
                sync_env_before_bg()
                bg_target, bg_args, _, _ = after.bg_call
                call(bg_target, bg_args, "BG_WRAPPER")
                _, bg_env, _ = eval_bg_wrapper(catalog, bg_target, list(bg_args), dict(after.globals_state))
                if bg_env is not None and not cur_env_muted:
                    cur_env = bg_env
            elif after.visual_mode == "cg":
                if not can_reload_cg:
                    _fail(f"{cut_label} 涉及 CG 切换，但缺少目标 CG 调用信息。")
                assert after.cg_call is not None
                call(STAGE_CLEAR_BLACK, [], "STAGE_CLEAR_BLACK")
                cg_target, _ = after.cg_call
                cx, cy, cz = after.cg_view
                call(cg_target, [0, cx, cy, cz, 0, 0], "CG_WRAPPER")
            else:
                _fail(f"{cut_label} 清屏后未建立明确的背景或 CG 画面，无法静态重建舞台。")

            # Stage all final actors behind the curtain
            for who in sorted(after.actors):
                slot = after.actors[who]
                w_fn = by_start.get(slot.wrapper)
                if w_fn is None:
                    _fail(f"找不到角色 {who} 的立绘包装 0x{slot.wrapper:X}。")
                show_args = _sakura_actor_show_args(slot, w_fn.args, 9)
                call(slot.wrapper, show_args, f"PORTRAIT_{who}")
                if slot.expr_override is not None:
                    call(EXPR_CROSSFADE, [who, slot.expr_override, 0, 1], "EXPR_CROSSFADE")

            if after.halo is not None:
                h_args = list(after.halo)
                if len(h_args) > 3:
                    h_args[3] = 1
                call(HALO_WRAPPER, h_args, "HALO_START")
            if after.screen_light is not None:
                call(SCREEN_LIGHT, after.screen_light, "SCREEN_LIGHT_START")
            if after.camera != (0, 0, 0):
                call(CAM_CUT, [after.camera[0], after.camera[1], after.camera[2], None], "CAM_CUT")

            if not next_has_transition:
                call(TRANSITION_TARGET, [0, transition_ms, None, None, None, None, None, None, None], "TRANSITION")

            if after.actor_fx is not None and after.actor_fx[2]:
                fx_who, fx_preset, _, fx_extra = after.actor_fx
                call(ACTOR_FX_WRAPPER, [fx_who, fx_preset, -1, *fx_extra], "ACTOR_FX_START")
        else:
            # Incremental update on unchanged/inherited BG/CG
            cut_mode = next_has_transition or transition_ms == 0
            if before.actor_fx is not None and before.actor_fx != after.actor_fx:
                call(ACTOR_FX_STOP, [-1], "ACTOR_FX_STOP")

            if after.visual_mode == "cg" and before.cg_view != after.cg_view:
                cx, cy, cz = after.cg_view
                call(CG_MOTION, [cx, cy, cz, 0, 1, 4, None, None, None, None, None, None], "CG_MOTION")

            exited = sorted(set(before.actors) - set(after.actors))
            entered_or_changed = [
                who
                for who in sorted(after.actors)
                if who not in before.actors or before.actors[who].visual_key() != after.actors[who].visual_key()
            ]
            if exited or entered_or_changed:
                needs_commit = False
                expr_only_ops: list[tuple[int, _SakuraActor, Any]] = []
                for who in exited:
                    call(PORTRAIT_EXIT, [who, 9 if cut_mode else None], f"PORTRAIT_EXIT_{who}")
                    needs_commit = True
                for who in entered_or_changed:
                    slot = after.actors[who]
                    w_fn = by_start.get(slot.wrapper)
                    if w_fn is None:
                        _fail(f"找不到角色 {who} 的立绘包装 0x{slot.wrapper:X}。")
                    prev = before.actors.get(who)
                    expr_only = (
                        prev is not None
                        and (prev.pose, prev.outfit, prev.size_code, prev.position, prev.z, prev.dx, prev.dy, prev.extra_args)
                        == (slot.pose, slot.outfit, slot.size_code, slot.position, slot.z, slot.dx, slot.dy, slot.extra_args)
                    )
                    if expr_only:
                        expr_only_ops.append((who, slot, w_fn))
                    else:
                        show_args = _sakura_actor_show_args(slot, w_fn.args, 9 if cut_mode else None)
                        call(slot.wrapper, show_args, f"PORTRAIT_{who}")
                        if slot.expr_override is not None:
                            call(EXPR_CROSSFADE, [who, slot.expr_override, 0, 1], "EXPR_CROSSFADE")
                        needs_commit = True
                if needs_commit:
                    call(PORTRAIT_BATCH_HIDE, [1 if cut_mode else None, None, None, None], "PORTRAIT_COMMIT")
                for who, slot, w_fn in expr_only_ops:
                    if slot.expr_override is not None or (cut_mode and EXPR_CROSSFADE in by_start):
                        frame_val = slot.expr_override if slot.expr_override is not None else slot.frame
                        call(EXPR_CROSSFADE, [who, frame_val, 0 if cut_mode else 150, 1], "EXPR_CROSSFADE")
                    else:
                        call(slot.wrapper, [None] * w_fn.args, f"PORTRAIT_EXPR_{who}")

            if before.camera != after.camera:
                if after.camera == (0, 0, 0):
                    call(CAM_RESET, [], "CAM_RESET")
                else:
                    call(CAM_CUT, [after.camera[0], after.camera[1], after.camera[2], None], "CAM_CUT")

            if before.halo != after.halo:
                if after.halo is None:
                    call(HALO_WRAPPER, [0, None, None, 1, None], "HALO_STOP")
                else:
                    h_args = list(after.halo)
                    if len(h_args) > 3:
                        h_args[3] = 1
                    call(HALO_WRAPPER, h_args, "HALO_START")

            if before.screen_light != after.screen_light:
                if after.screen_light is None:
                    call(SCREEN_LIGHT, [0, None], "SCREEN_LIGHT_STOP")
                else:
                    call(SCREEN_LIGHT, after.screen_light, "SCREEN_LIGHT_START")

            if after.actor_fx is not None and after.actor_fx[2] and before.actor_fx != after.actor_fx:
                fx_who, fx_preset, _, fx_extra = after.actor_fx
                call(ACTOR_FX_WRAPPER, [fx_who, fx_preset, -1, *fx_extra], "ACTOR_FX_START")

    finalize_env()
    return bytes(code)


def _plan_sakura_cuts(
    payload: bytes,
    index: Any,
    origin: Mapping[str, Any],
    merged_ranges: list[tuple[int, int]],
    transition_ms: int,
) -> list[tuple[int, int, bytes]]:
    active = index.active
    catalog = load_catalog(active)
    _verify_hcb_headers(payload, active, catalog.doc)

    first, last = origin["first"], origin["last"]
    rows_by_num = {r["number"]: r for r in index.rows}
    selected_rows = []
    for num in range(first, last + 1):
        row = rows_by_num.get(num)
        if row is None:
            _fail(f"原作索引缺少第 {num} 句。")
        selected_rows.append(row)

    func = _locate_containing_function(catalog.functions, catalog.by_start, selected_rows)
    sec_label = selected_rows[0].get("section")
    # Collect spans for [first, last] plus immediate next row in the same function if present
    span_rows = list(selected_rows)
    after_last = rows_by_num.get(last + 1)
    if (
        after_last is not None
        and after_last.get("section") == sec_label
        and (after_last.get("source") or {}).get("function_offset") in (None, func.start)
    ):
        span_rows.append(after_last)
    spans = _build_row_spans(func, span_rows, PRINT_TARGET)

    shakes = frozenset(shake_targets(catalog.by_start))
    wrapper_lookup = _build_sakura_wrapper_lookup(catalog)
    particle_targets = frozenset(t for t in (catalog.particles_start, catalog.particles_stop) if t is not None)
    motion_chain_last = SAKURA_MOTION.chain[-1][:2]

    # Pre-verify every cut block's linear safety before simulating
    cut_meta: dict[int, tuple[int, int, int, int, bool]] = {}  # start_line -> (a, b, cut_start, cut_end, incoming)
    cut_end_by_start: dict[int, int] = {}
    for a, b in merged_ranges:
        sa, sb = spans[a], spans[b]
        cut_start, cut_end, incoming = _verify_cut_block_safety(
            catalog.doc,
            func,
            sa.start_idx,
            sb.end_idx,
            a,
            b,
            catalog.by_start,
            allowed_pop_globals=_SAKURA_PARTICLE_GLOBALS,
            particle_targets=particle_targets,
        )
        cut_meta[a] = (a, b, cut_start, cut_end, incoming)
        cut_end_by_start[a] = b

    # Simulate prefix from function start (idx 1) to first selected line
    st = _SakuraState()
    first_span = spans[first]
    prefix_calls = _extract_calls_in_slice(
        payload,
        active,
        func,
        1,
        first_span.start_idx,
        catalog.by_start,
        read_payload=False,
        watched_globals=_SAKURA_PARTICLE_GLOBALS,
        particle_targets=particle_targets,
    )
    for c in prefix_calls:
        _sakura_apply_call(st, c, catalog, shakes, wrapper_lookup, strict=False, line_hint=first)

    # Walk [first, last] linearly using actual updated calls from `payload`
    plans: list[tuple[int, int, bytes]] = []
    num = first
    while num <= last:
        if num in cut_meta:
            a, b, cut_start, cut_end, incoming = cut_meta[num]
            before = st.clone()
            saw_clear = False
            for line_no in range(a, b + 1):
                sp = spans[line_no]
                eff_calls = _extract_calls_in_slice(
                    payload,
                    active,
                    func,
                    sp.start_idx,
                    sp.end_idx,
                    catalog.by_start,
                    read_payload=True,
                    watched_globals=_SAKURA_PARTICLE_GLOBALS,
                    particle_targets=particle_targets,
                    motion_entry=MOTION_WRAPPER,
                    motion_chain_last=motion_chain_last,
                )
                for c in eff_calls:
                    if c.target in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE, EYECATCH):
                        saw_clear = True
                    _sakura_apply_call(st, c, catalog, shakes, wrapper_lookup, strict=True, line_hint=line_no)
            after = st.clone()

            next_span = spans.get(b + 1)
            next_has_trans, next_starts_clear = _inspect_sakura_next_beat(
                payload,
                active,
                func,
                next_span,
                catalog,
                shakes,
                read_payload=(b + 1 <= last),
            )
            bridge = _compile_sakura_bridge(
                payload,
                catalog,
                before,
                after,
                next_has_transition=next_has_trans,
                next_starts_with_clear=next_starts_clear,
                transition_ms=transition_ms,
                saw_stage_clear=saw_clear,
                has_incoming_at_start=incoming,
                cut_label=f"删除区间第 {a}～{b} 句",
            )
            plans.append((cut_start, cut_end, bridge))
            num = b + 1
        else:
            sp = spans[num]
            eff_calls = _extract_calls_in_slice(
                payload,
                active,
                func,
                sp.start_idx,
                sp.end_idx,
                catalog.by_start,
                read_payload=True,
                watched_globals=_SAKURA_PARTICLE_GLOBALS,
                particle_targets=particle_targets,
                motion_entry=MOTION_WRAPPER,
                motion_chain_last=motion_chain_last,
            )
            for c in eff_calls:
                _sakura_apply_call(st, c, catalog, shakes, wrapper_lookup, strict=False, line_hint=num)
            num += 1

    return plans


# ---------------------------------------------------------------------------
# Generic indexed original engine (studio / indexed hoshi)
# ---------------------------------------------------------------------------


def _find_generic_hide_call(
    portraits: PortraitCatalog,
    who: int,
) -> tuple[int, list[Any]] | None:
    single_arg = [
        spec
        for spec in portraits.hide_targets.values()
        if spec.kind == "single" and spec.actor_arg_index is not None
    ]
    if single_arg:
        spec = min(single_arg, key=lambda s: s.target)
        args: list[Any] = [None] * spec.args
        args[spec.actor_arg_index] = who
        return spec.target, args
    fixed = [
        spec
        for spec in portraits.hide_targets.values()
        if spec.kind == "single" and spec.fixed_actor == who
    ]
    if fixed:
        spec = min(fixed, key=lambda s: s.target)
        return spec.target, [None] * spec.args
    return None


def _generic_apply_call(
    st: _GenericState,
    call: _EffectiveCall,
    *,
    portraits: PortraitCatalog,
    print_target: int,
    register_target: int | None,
    speakers: frozenset[int],
    shakes: frozenset[int],
    is_hoshi: bool,
    strict: bool,
    line_hint: int,
    wait_sync: WaitSyncSpec | None = None,
) -> bool:
    t = call.target
    args = call.args
    dyn = call.dyn

    def reject(reason: str) -> None:
        _fail(f"删除区间第 {line_hint} 句 0x{call.orig_offset:X}：{reason}")

    if t == print_target or (register_target is not None and t == register_target):
        return True
    if t in speakers or call.event_kind == "speaker" or t in shakes:
        return True
    if is_hoshi and t in (_HOSHI_PORTRAIT_WAIT, _HOSHI_MOTION_ENTRY):
        return True
    if _transient_wait(call, wait_sync, strict, reject):
        return True

    if t in portraits.wrappers:
        if args and 0 not in dyn and _is_int(args[0]) and args[0] in portraits.non_show_size_codes:
            return True
        who = portraits.wrappers[t][0]
        prev = st.actors.get(who)
        if dyn:
            if strict:
                reject(f"角色 {who} 的立绘调用 0x{t:X} 含运行时计算参数，无法静态桥接。")
            return True
        if all(a is None for a in args):
            if prev is None:
                if strict:
                    reject(f"角色 {who} 不在场时调用了全 Nil 立绘 0x{t:X}，无法确定站位。")
                return True
            prev.wrapper = t
            prev.expr_call = None
            return True
        merged_args = list(args)
        if prev is not None and len(prev.args) == len(merged_args):
            for i, v in enumerate(merged_args):
                if v is None and i != 2:
                    merged_args[i] = prev.args[i]
        st.actors[who] = _GenericActor(who=who, wrapper=t, args=tuple(merged_args), expr_call=None)
        return True

    if t in portraits.hide_targets:
        hspec: HideTargetSpec = portraits.hide_targets[t]
        if hspec.kind == "all":
            st.actors.clear()
            return True
        if hspec.fixed_actor is not None:
            st.actors.pop(hspec.fixed_actor, None)
            return True
        if hspec.actor_arg_index is not None:
            aidx = hspec.actor_arg_index
            if aidx in dyn or aidx >= len(args) or not _is_int(args[aidx]):
                if strict:
                    reject(f"退场调用 0x{t:X} 含动态角色参数，无法静态桥接。")
                return True
            st.actors.pop(args[aidx], None)
            return True

    if t in portraits.apply_targets:
        return True

    if t in portraits.expression_targets:
        espec = portraits.expression_targets[t]
        if dyn:
            if strict:
                reject(f"直接表情调用 0x{t:X} 含动态参数，无法静态桥接。")
            return True
        who = espec.fixed_actor
        if who is None and espec.actor_arg_index is not None and espec.actor_arg_index < len(args):
            who = args[espec.actor_arg_index] if _is_int(args[espec.actor_arg_index]) else None
        if who is None or who not in st.actors:
            if strict:
                reject(f"直接表情调用 0x{t:X} 缺少在场角色状态，无法静态桥接。")
            return True
        st.actors[who].expr_call = (t, args)
        return True

    if is_hoshi:
        if t in (V3D_SET_TARGET, V3D_MOTION_TARGET) and len(args) >= 3:
            if strict and dyn.intersection({0, 1, 2}):
                reject(f"镜头调用 0x{t:X} 含动态坐标，无法静态桥接。")
            prev_cam = st.camera or (0, 0, 0)
            cx = args[0] if _is_int(args[0]) else prev_cam[0]
            cy = args[1] if _is_int(args[1]) else prev_cam[1]
            cz = args[2] if _is_int(args[2]) else prev_cam[2]
            st.camera = (cx, cy, cz)
            return True
        if t == _HOSHI_BGM_PLAY:
            if strict and dyn:
                reject("BGM 调用含动态参数，无法静态桥接。")
            st.bgm_call = (t, args)
            return True
        if t == _HOSHI_BGM_STOP:
            st.bgm_call = None
            return True

    if strict:
        reject(f"包含未建模原作函数调用 0x{t:X}，无法证明删除后可安全衔接。")
    return False


def _compile_generic_bridge(
    payload: bytes,
    by_start: Mapping[int, Any],
    portraits: PortraitCatalog,
    before: _GenericState,
    after: _GenericState,
    *,
    is_hoshi: bool,
    dissolve: int | None,
    transition_ms: int,
    has_incoming_at_start: bool,
    cut_label: str,
) -> bytes:
    actors_changed = (
        set(before.actors) != set(after.actors)
        or any(
            (before.actors[w].wrapper, before.actors[w].args, before.actors[w].expr_call)
            != (after.actors[w].wrapper, after.actors[w].args, after.actors[w].expr_call)
            for w in before.actors
        )
    )
    cam_changed = before.camera != after.camera
    bgm_changed = before.bgm_call != after.bgm_call

    if not actors_changed and not cam_changed and not bgm_changed:
        return b""

    if has_incoming_at_start:
        _fail(f"{cut_label} 起点存在外部汇入跳转且删除区间含状态变化，无法保证前置状态一致。")

    code = bytearray()

    def call(target: int, args: Sequence[Any], label: str) -> None:
        _emit_verified_call(code, payload, by_start, target, args, label)

    if bgm_changed and is_hoshi:
        if after.bgm_call is not None:
            call(after.bgm_call[0], after.bgm_call[1], "BGM_PLAY")
        else:
            call(_HOSHI_BGM_STOP, [0], "BGM_STOP")

    if actors_changed:
        if len(portraits.apply_targets) != 1:
            _fail(f"{cut_label} 涉及立绘变化，但当前原作未发现唯一的立绘提交函数，无法安全桥接。")
        apply_target, apply_arity = next(iter(portraits.apply_targets.items()))
        for who in sorted(set(before.actors) - set(after.actors)):
            hide = _find_generic_hide_call(portraits, who)
            if hide is None:
                _fail(f"{cut_label} 需要令角色 {who} 退场，但找不到对应的单角色退场函数。")
            call(hide[0], hide[1], f"PORTRAIT_HIDE_{who}")
        for who in sorted(after.actors):
            slot = after.actors[who]
            prev = before.actors.get(who)
            if prev is not None and (prev.wrapper, prev.args, prev.expr_call) == (slot.wrapper, slot.args, slot.expr_call):
                continue
            call(slot.wrapper, slot.args, f"PORTRAIT_{who}")
            if slot.expr_call is not None:
                call(slot.expr_call[0], slot.expr_call[1], f"PORTRAIT_EXPR_{who}")
        call(apply_target, [1, *([None] * max(0, apply_arity - 1))], "PORTRAIT_APPLY")
        if is_hoshi and _HOSHI_PORTRAIT_WAIT in by_start:
            call(_HOSHI_PORTRAIT_WAIT, [None], "PORTRAIT_WAIT")

    if cam_changed and is_hoshi and after.camera is not None:
        cx, cy, cz = after.camera
        call(V3D_SET_TARGET, [cx, cy, cz, None], "V3D_SET")

    if (actors_changed or cam_changed) and dissolve is not None and transition_ms:
        call(dissolve, [0, transition_ms], "TRANSITION")
    return bytes(code)


def _plan_generic_cuts(
    payload: bytes,
    index: Any,
    origin: Mapping[str, Any],
    merged_ranges: list[tuple[int, int]],
    transition_ms: int,
) -> list[tuple[int, int, bytes]]:
    is_hoshi = index.game == "hoshi"
    active = index.active
    clean = index.clean if is_hoshi else active
    try:
        doc = parse_bytes(clean, encoding="sjis")
    except HcbError as exc:
        raise OriginalBeatCutError(f"原作 HCB 解析失败：{exc}") from exc
    _verify_hcb_headers(payload, active, doc)

    functions = _function_spans(doc)
    by_start = {f.start: f for f in functions}
    from .native_target_discovery import _discover_background_dissolve_family
    if is_hoshi:
        from .original_hoshi_catalog import HOSHI_CONVENTION
        table = OriginalCallTable(doc, print_target=HOSHI_CONVENTION.register_target,
                                  wait_target=HOSHI_CONVENTION.print_target)
    else:
        table = OriginalCallTable(doc)
    family = _discover_background_dissolve_family(table.regions).get("selected")
    dissolve = int(family["start"]) if family else None
    if is_hoshi and dissolve is None and 0x57F42 in by_start and by_start[0x57F42].args == 9:
        dissolve = 0x57F42
    print_target = table.print_target if table.print_includes_wait else table.wait_target
    register_target = None if table.print_includes_wait else table.print_target
    speakers = frozenset(table.speakers.keys())
    shakes = frozenset(shake_targets(by_start))
    wait_sync = discover_wait_sync(by_start, doc)
    portraits = index.portraits if isinstance(getattr(index, "portraits", None), PortraitCatalog) else discover_portraits(functions)

    first, last = origin["first"], origin["last"]
    rows_by_num = {r["number"]: r for r in index.rows}
    selected_rows = []
    for num in range(first, last + 1):
        row = rows_by_num.get(num)
        if row is None:
            _fail(f"原作索引缺少第 {num} 句。")
        selected_rows.append(row)

    func = _locate_containing_function(functions, by_start, selected_rows)
    spans = _build_row_spans(func, selected_rows, print_target)

    call_meta: dict[int, dict[str, Any]] = {}
    for row in selected_rows:
        for c in row["functions"]["source_ref"]["calls"]:
            call_meta[c["offset"]] = c

    motion_entry = _HOSHI_MOTION_ENTRY if is_hoshi else None
    motion_chain_last = _HOSHI_MOTION_CHAIN_LAST if is_hoshi else None

    cut_meta: dict[int, tuple[int, int, int, int, bool]] = {}
    for a, b in merged_ranges:
        sa, sb = spans[a], spans[b]
        cut_start, cut_end, incoming = _verify_cut_block_safety(
            doc,
            func,
            sa.start_idx,
            sb.end_idx,
            a,
            b,
            by_start,
            allowed_pop_globals=frozenset(),
            particle_targets=frozenset(),
        )
        cut_meta[a] = (a, b, cut_start, cut_end, incoming)

    st = _GenericState()
    prefix_calls = _extract_calls_in_slice(
        payload,
        active,
        func,
        1,
        spans[first].start_idx,
        by_start,
        read_payload=False,
    )
    for c in prefix_calls:
        _generic_apply_call(
            st,
            c,
            portraits=portraits,
            print_target=print_target,
            register_target=register_target,
            speakers=speakers,
            shakes=shakes,
            is_hoshi=is_hoshi,
            strict=False,
            line_hint=first,
            wait_sync=wait_sync,
        )

    plans: list[tuple[int, int, bytes]] = []
    num = first
    while num <= last:
        if num in cut_meta:
            a, b, cut_start, cut_end, incoming = cut_meta[num]
            before = st.clone()
            for line_no in range(a, b + 1):
                sp = spans[line_no]
                eff_calls = _extract_calls_in_slice(
                    payload,
                    active,
                    func,
                    sp.start_idx,
                    sp.end_idx,
                    by_start,
                    read_payload=True,
                    motion_entry=motion_entry,
                    motion_chain_last=motion_chain_last,
                    call_meta_by_offset=call_meta,
                )
                for c in eff_calls:
                    if c.target == dissolve and not c.dyn and c.args[0] in (None, 0, 4, 8, 11):
                        continue
                    _generic_apply_call(
                        st,
                        c,
                        portraits=portraits,
                        print_target=print_target,
                        register_target=register_target,
                        speakers=speakers,
                        shakes=shakes,
                        is_hoshi=is_hoshi,
                        strict=True,
                        line_hint=line_no,
                        wait_sync=wait_sync,
                    )
            after = st.clone()
            following = rows_by_num.get(b + 1)
            has_transition = (following and following.get("section") == selected_rows[0].get("section")
                              and any(c["target"] == dissolve for c in following["functions"]["source_ref"]["calls"]))
            bridge = _compile_generic_bridge(
                payload,
                by_start,
                portraits,
                before,
                after,
                is_hoshi=is_hoshi,
                dissolve=dissolve,
                transition_ms=0 if has_transition else transition_ms,
                has_incoming_at_start=incoming,
                cut_label=f"删除区间第 {a}～{b} 句",
            )
            plans.append((cut_start, cut_end, bridge))
            num = b + 1
        else:
            sp = spans[num]
            eff_calls = _extract_calls_in_slice(
                payload,
                active,
                func,
                sp.start_idx,
                sp.end_idx,
                by_start,
                read_payload=True,
                motion_entry=motion_entry,
                motion_chain_last=motion_chain_last,
                call_meta_by_offset=call_meta,
            )
            for c in eff_calls:
                _generic_apply_call(
                    st,
                    c,
                    portraits=portraits,
                    print_target=print_target,
                    register_target=register_target,
                    speakers=speakers,
                    shakes=shakes,
                    is_hoshi=is_hoshi,
                    strict=False,
                    line_hint=num,
                    wait_sync=wait_sync,
                )
            num += 1

    return plans


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def apply_cuts(
    payload: bytes,
    index: Any,
    baseline: dict[str, Any],
    ranges: list[tuple[int, int]],
    *,
    transition_ms: int = 450,
) -> bytes:
    """Apply beat cuts to a post-edit full HCB payload with end-state bridging.

    Parameters
    ----------
    payload:
        Full HCB bytes after recast, portrait, motion, audio, and text edits.
    index:
        ``Source`` returned by ``original_source.read_source``.
    baseline:
        Complete project dictionary after recast (before cuts); ``originalCalls``
        remain original and ``originalRecast`` may be present.
    ranges:
        List of inclusive ``(start_line, end_line)`` original line ranges to cut.
    transition_ms:
        Native dissolve duration in milliseconds when visuals change and the next
        retained beat has no native transition of its own (0 for instant cut).
    """
    if type(payload) is not bytes or len(payload) < 8:
        _fail("payload 必须是有效的 HCB bytes。")
    if not _is_int(transition_ms) or not (0 <= transition_ms <= _MAX_TRANSITION_MS):
        _fail(f"转场时长 transition_ms 必须是 0～{_MAX_TRANSITION_MS} 的整数（收到 {transition_ms!r}）。")
    if not isinstance(baseline, Mapping):
        _fail("baseline 必须是完整的工程字典。")
    origin = baseline.get("originalHcb")
    if not isinstance(origin, Mapping):
        _fail("baseline 缺少 originalHcb 原作元数据。")

    first = origin.get("first")
    last = origin.get("last")
    if not _is_int(first) or not _is_int(last) or first > last:
        _fail("baseline 的选段起止行号 first/last 无效。")

    game = getattr(index, "game", None)
    identity = getattr(index, "identity", None)
    active = getattr(index, "active", None)
    rows = getattr(index, "rows", None)
    if not isinstance(game, str) or type(active) is not bytes or not isinstance(rows, Sequence):
        _fail("index 不是有效的 original_source.Source 对象。")
    if origin.get("sourceId") != game or origin.get("identity") != identity:
        _fail("index 与 baseline 的原作来源或版本标识不一致，请重新导入。")

    if game == "hoshi" and first < FULL_NUMBER_START:
        _fail("旧版星空的记忆选段由专用跳过模块处理，不走通用节拍删除。")

    merged_ranges = _normalize_ranges(ranges, first, last)
    if not merged_ranges:
        return bytes(payload)

    scenes = baseline.get("scenes")
    if isinstance(scenes, Mapping) and len(scenes) == 1:
        scene = next(iter(scenes.values()))
        if isinstance(scene, Mapping) and isinstance(scene.get("beats"), Sequence):
            beat_lines = {
                b.get("originalLine")
                for b in scene["beats"]
                if isinstance(b, Mapping) and not b.get("originalPrelude") and _is_int(b.get("originalLine"))
            }
            if beat_lines:
                for a, b in merged_ranges:
                    missing = [n for n in range(a, b + 1) if n not in beat_lines]
                    if missing:
                        _fail(f"删除区间第 {a}～{b} 句中的第 {missing[0]} 句不在 baseline 选段节拍内。")

    if game == "sakura":
        plans = _plan_sakura_cuts(payload, index, origin, merged_ranges, transition_ms)
    elif game in ("studio", "hoshi"):
        plans = _plan_generic_cuts(payload, index, origin, merged_ranges, transition_ms)
    else:
        _fail(f"暂不支持原作类型 {game!r} 的通用节拍删除。")

    # Emit append-only EOF bridges and patch 5-byte JMP entries in place.
    result = bytearray(payload)
    for cut_start, cut_end, bridge_code in plans:
        if not bridge_code:
            target = cut_end
        else:
            target = len(result)
            if target + len(bridge_code) + 5 > _MAX_U32:
                _fail("附加节拍桥接代码超出 HCB 32 位地址上限。")
            result.extend(bridge_code)
            result.extend(_jmp(cut_end))
        result[cut_start : cut_start + 5] = _jmp(target)

    return bytes(result)

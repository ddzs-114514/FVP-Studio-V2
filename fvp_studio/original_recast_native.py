"""Generic native HCB actor-recast writeback with separated game rules.

Rewrites specified portrait wrapper calls to same-signature catalog wrappers,
adjusts native motion / actor-FX / portrait-exit actor arguments inside the
selected dialogue span, swaps already-present actors at the start of the span,
and restores original actors after the final line when still on stage so edits
never leak outside ``[first, last]``.

Dialogue text, speaker wrappers, voice calls, and existing payload edits are
preserved verbatim; no original instruction or translation string offset moves.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from struct import pack, unpack_from
from typing import Any

from .original_portrait_actions import _arguments, _call, _push
from .original_portrait_catalog import (
    ExpressionTargetSpec,
    HideTargetSpec,
    PortraitCatalog,
    discover_portraits,
)
from .original_sakura_catalog import (
    ACTOR_FX_STOP,
    ACTOR_FX_WRAPPER,
    MOTION_WRAPPER,
    PORTRAIT_DISPATCH,
    PRINT_TARGET,
    SakuraCatalog,
)
from .original_sakura_full import (
    PORTRAIT_BATCH_HIDE,
    PORTRAIT_EXIT,
    STAGE_CLEAR_ALT1,
    STAGE_CLEAR_ALT2,
    STAGE_CLEAR_BLACK,
    STAGE_CLEAR_WHITE,
    _simulate_prefix as _sakura_full_simulate_prefix,
)

__all__ = [
    "ActorFxState",
    "ActorSlotState",
    "PrefixStageState",
    "RecastGameRules",
    "SAKURA_RULES",
    "apply_recast",
]

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))
_MAX_HCB_OFFSET = 0xFFFFFFFF
_MAX_STACK_FORWARD_ARGS = 120


@dataclass(frozen=True)
class ActorSlotState:
    """Tracked native portrait state for one actor slot."""

    who: int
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


@dataclass(frozen=True)
class ActorFxState:
    """Tracked native actor-attached effect state."""

    who: int
    preset: int
    loop: bool
    extra_args: tuple[Any, ...] = ()
    dynamic_args: bool = False


@dataclass(frozen=True)
class PrefixStageState:
    """Normalized stage state right before line ``first``."""

    actors: dict[int, ActorSlotState]
    actor_fx: ActorFxState | None = None


@dataclass(frozen=True)
class RecastGameRules:
    """Game-specific native ABI rules separated from the generic recast engine."""

    name: str
    portrait_dispatch: int
    print_target: int
    portrait_exit: int
    portrait_apply: int
    portrait_exit_args: int = 2
    portrait_apply_args: int = 4
    portrait_apply_immediate_arg0: int = 1
    non_show_size_codes: frozenset[int] = frozenset((-10,))
    motion_wrapper: int | None = None
    motion_actor_arg: int = 0
    actor_fx_wrapper: int | None = None
    actor_fx_actor_arg: int = 0
    actor_fx_stop: int | None = None
    actor_fx_stop_immediate_arg: Any = -1
    stage_clear_targets: frozenset[int] = frozenset()
    unmodeled_clear_targets: frozenset[int] = frozenset()
    default_size_code: int = 0
    default_position: int = 1
    default_z: int = 1200
    simulate_prefix_fn: Callable[[Any, Sequence[dict[str, Any]]], PrefixStageState] | None = None
    build_show_args_fn: Callable[[ActorSlotState, int], list[Any]] | None = None
    build_exit_args_fn: Callable[[int, int], list[Any]] | None = None
    build_apply_args_fn: Callable[[int], list[Any]] | None = None


@dataclass
class _MutableSlot:
    who: int
    pose: int
    outfit: int
    frame: int
    size_code: int
    position: int
    z: int
    dx: int
    dy: int
    extra_args: dict[int, Any] = field(default_factory=dict)
    position_unknown: bool = False

    def freeze(self) -> ActorSlotState:
        return ActorSlotState(
            who=self.who,
            pose=self.pose,
            outfit=self.outfit,
            frame=self.frame,
            size_code=self.size_code,
            position=self.position,
            z=self.z,
            dx=self.dx,
            dy=self.dy,
            extra_args=tuple(sorted(self.extra_args.items())),
            position_unknown=self.position_unknown,
        )

    @classmethod
    def from_frozen(cls, state: ActorSlotState) -> _MutableSlot:
        return cls(
            who=state.who,
            pose=state.pose,
            outfit=state.outfit,
            frame=state.frame,
            size_code=state.size_code,
            position=state.position,
            z=state.z,
            dx=state.dx,
            dy=state.dy,
            extra_args=dict(state.extra_args),
            position_unknown=state.position_unknown,
        )


@dataclass(frozen=True)
class _WrapperSignature:
    args: int
    dispatcher: int
    forwarded_pattern: tuple[Any, ...]
    ret_op: str


@dataclass
class _WrapperIndex:
    sig_by_addr: dict[int, _WrapperSignature]
    addrs_by_key: dict[tuple[_WrapperSignature, tuple[int, int, int, int]], list[int]]
    canonical_sig: _WrapperSignature | None


@dataclass
class _SiteEdit:
    call: dict[str, Any]
    new_target: int | None = None
    arg_subs: dict[int, Any] = field(default_factory=dict)
    prefix_code: bytes = b""
    suffix_code: bytes = b""


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _normalize_identity(value: Any, label: str) -> tuple[int, int, int, int]:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        raise ValueError(f"{label}必须是包含 4 个整数的四元组 (who, pose, outfit, frame)。")
    if not all(_is_strict_int(item) for item in value):
        raise ValueError(f"{label}的四元组字段必须全部是整数：{value!r}。")
    return (value[0], value[1], value[2], value[3])


def _sakura_show_args(slot: ActorSlotState, wrapper_args: int) -> list[Any]:
    if wrapper_args < 6:
        raise ValueError(f"立绘包装参数数量 {wrapper_args} 不足，无法构造继承站位参数。")
    args: list[Any] = [None] * wrapper_args
    args[0] = slot.size_code
    args[1] = slot.position
    args[2] = None
    args[3] = slot.z
    args[4] = slot.dx if slot.dx != 0 else None
    args[5] = slot.dy if slot.dy != 0 else None
    for idx, val in slot.extra_args:
        if 6 <= idx < wrapper_args:
            args[idx] = val
    return args


def _default_exit_args(who: int, exit_args: int) -> list[Any]:
    if exit_args < 1:
        raise ValueError(f"退场函数参数数量异常：{exit_args}。")
    return [who, *([None] * (exit_args - 1))]


def _default_apply_args(apply_args: int, immediate_arg0: int = 1) -> list[Any]:
    if apply_args < 1:
        raise ValueError(f"提交函数参数数量异常：{apply_args}。")
    return [immediate_arg0, *([None] * (apply_args - 1))]


def _sakura_simulate_prefix(
    catalog: Any,
    prefix_rows: Sequence[dict[str, Any]],
) -> PrefixStageState:
    """Use ``original_sakura_full._simulate_prefix`` and attach extra slot metadata."""
    rows_list = list(prefix_rows)
    raw = _sakura_full_simulate_prefix(catalog, rows_list)

    # Supplement with extra non-nil args (e.g., layer index 7) and dynamic-position checks
    # without diverging from _simulate_prefix's actor presence / coordinates.
    extra_by_actor: dict[int, dict[int, Any]] = {}
    dyn_pos_by_actor: dict[int, bool] = {}
    fx_extra: tuple[Any, ...] = ()
    fx_dyn = False
    portraits = catalog.portrait_wrappers
    cg_wrappers = getattr(catalog, "cg_wrappers", {})

    for row in rows_list:
        for c in row["functions"]["source_ref"]["calls"]:
            t = c["target"]
            args = c["literal_arguments"]
            dyn = set(c.get("dynamicArguments") or ())
            if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE, PORTRAIT_BATCH_HIDE) or t in cg_wrappers:
                extra_by_actor.clear()
                dyn_pos_by_actor.clear()
                fx_extra = ()
                fx_dyn = False
            elif t == PORTRAIT_EXIT and args and _is_strict_int(args[0]):
                extra_by_actor.pop(args[0], None)
                dyn_pos_by_actor.pop(args[0], None)
            elif t == ACTOR_FX_STOP:
                fx_extra = ()
                fx_dyn = False
            elif t == ACTOR_FX_WRAPPER and len(args) >= 3:
                fx_extra = tuple(args[3:])
                fx_dyn = bool(dyn.intersection(range(1, len(args))))
            elif t in portraits:
                if args and args[0] == -10:
                    continue
                who = portraits[t][0]
                if all(a is None for a in args) and not dyn:
                    continue
                pos_dyn = bool(dyn.intersection({0, 1, 3, 4, 5}))
                dyn_pos_by_actor[who] = pos_dyn
                prev_extra = extra_by_actor.get(who, {})
                new_extra: dict[int, Any] = dict(prev_extra) if (len(args) > 1 and args[1] is None and 1 not in dyn) else {}
                for idx in range(6, len(args)):
                    if idx not in dyn and args[idx] is not None:
                        new_extra[idx] = args[idx]
                extra_by_actor[who] = new_extra

    actors: dict[int, ActorSlotState] = {}
    for who, slot in raw.actors.items():
        actors[who] = ActorSlotState(
            who=slot.who,
            pose=slot.pose,
            outfit=slot.outfit,
            frame=slot.frame,
            size_code=slot.size_code,
            position=slot.position,
            z=slot.z,
            dx=slot.dx,
            dy=slot.dy,
            extra_args=tuple(sorted(extra_by_actor.get(who, {}).items())),
            position_unknown=dyn_pos_by_actor.get(who, False),
        )

    actor_fx: ActorFxState | None = None
    if raw.actor_fx is not None:
        fx_who, fx_preset, fx_loop = raw.actor_fx
        actor_fx = ActorFxState(
            who=fx_who,
            preset=fx_preset,
            loop=bool(fx_loop),
            extra_args=fx_extra,
            dynamic_args=fx_dyn,
        )
    return PrefixStageState(actors=actors, actor_fx=actor_fx)


SAKURA_RULES = RecastGameRules(
    name="sakura",
    portrait_dispatch=PORTRAIT_DISPATCH,
    print_target=PRINT_TARGET,
    portrait_exit=PORTRAIT_EXIT,
    portrait_apply=PORTRAIT_BATCH_HIDE,
    portrait_exit_args=2,
    portrait_apply_args=4,
    portrait_apply_immediate_arg0=1,
    non_show_size_codes=frozenset((-10,)),
    motion_wrapper=MOTION_WRAPPER,
    motion_actor_arg=0,
    actor_fx_wrapper=ACTOR_FX_WRAPPER,
    actor_fx_actor_arg=0,
    actor_fx_stop=ACTOR_FX_STOP,
    actor_fx_stop_immediate_arg=-1,
    stage_clear_targets=frozenset((STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE)),
    unmodeled_clear_targets=frozenset((STAGE_CLEAR_ALT1, STAGE_CLEAR_ALT2)),
    default_size_code=0,
    default_position=1,
    default_z=1200,
    simulate_prefix_fn=_sakura_simulate_prefix,
    build_show_args_fn=_sakura_show_args,
    build_exit_args_fn=_default_exit_args,
    build_apply_args_fn=lambda n: _default_apply_args(n, 1),
)


def _resolve_rules(catalog: Any, portrait_catalog: PortraitCatalog) -> RecastGameRules:
    explicit = getattr(catalog, "recast_rules", None)
    if isinstance(explicit, RecastGameRules):
        return explicit

    by_start = getattr(catalog, "by_start", None)
    if not isinstance(by_start, Mapping):
        raise ValueError("catalog 缺少有效的函数索引 by_start，无法执行角色替换。")

    is_sakura = isinstance(catalog, SakuraCatalog) or (
        PORTRAIT_DISPATCH in by_start
        and PRINT_TARGET in by_start
        and PORTRAIT_EXIT in by_start
        and PORTRAIT_BATCH_HIDE in by_start
    )
    if is_sakura:
        rules = SAKURA_RULES
        _verify_rules_against_catalog(rules, by_start)
        return rules

    if (
        portrait_catalog.dispatcher is not None
        and portrait_catalog.apply_targets
        and portrait_catalog.hide_targets
    ):
        single_hides = [
            spec
            for spec in portrait_catalog.hide_targets.values()
            if spec.kind == "single" and spec.actor_arg_index == 0
        ]
        if len(single_hides) >= 1 and len(portrait_catalog.apply_targets) == 1:
            exit_spec = min(single_hides, key=lambda s: s.target)
            apply_addr, apply_args = next(iter(portrait_catalog.apply_targets.items()))
            print_target = getattr(catalog, "print_target", None)
            if _is_strict_int(print_target) and print_target in by_start:
                rules = RecastGameRules(
                    name="generic",
                    portrait_dispatch=portrait_catalog.dispatcher,
                    print_target=print_target,
                    portrait_exit=exit_spec.target,
                    portrait_apply=apply_addr,
                    portrait_exit_args=exit_spec.args,
                    portrait_apply_args=apply_args,
                    non_show_size_codes=portrait_catalog.non_show_size_codes,
                    build_show_args_fn=_sakura_show_args,
                    build_exit_args_fn=_default_exit_args,
                    build_apply_args_fn=lambda n: _default_apply_args(n, 1),
                )
                _verify_rules_against_catalog(rules, by_start)
                return rules

    raise ValueError("当前目录未匹配到已支持的角色替换游戏规则，无法安全写回。")


def _verify_rules_against_catalog(rules: RecastGameRules, by_start: Mapping[int, Any]) -> None:
    checks: list[tuple[str, int, int | None]] = [
        ("立绘分派器", rules.portrait_dispatch, None),
        ("台词显示函数", rules.print_target, None),
        ("立绘退场函数", rules.portrait_exit, rules.portrait_exit_args),
        ("立绘提交函数", rules.portrait_apply, rules.portrait_apply_args),
    ]
    for label, addr, expected_args in checks:
        fn = by_start.get(addr)
        if fn is None:
            raise ValueError(f"目录缺少已验证的{label}入口 0x{addr:X}。")
        if expected_args is not None and fn.args != expected_args:
            raise ValueError(
                f"{label} 0x{addr:X} 参数数量为 {fn.args}，与预期 {expected_args} 不符。"
            )
    for label, addr in (
        ("原生动作包装", rules.motion_wrapper),
        ("角色特效包装", rules.actor_fx_wrapper),
        ("角色特效停止", rules.actor_fx_stop),
    ):
        if addr is not None and addr not in by_start:
            raise ValueError(f"目录缺少已验证的{label}入口 0x{addr:X}。")


def _locate_span(
    rows: Sequence[dict[str, Any]],
    first: int,
    last: int,
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    if not _is_strict_int(first) or not _is_strict_int(last) or first > last:
        raise ValueError("选段起止行号 first/last 必须是整数且满足 first <= last。")
    if not rows:
        raise ValueError("原作台词索引 rows 为空，无法定位选段。")

    row_list = list(rows)
    start = bisect_left(row_list, first, key=lambda r: r["number"])
    stop = start + (last - first) + 1
    if (
        start >= len(row_list)
        or stop > len(row_list)
        or row_list[start]["number"] != first
        or row_list[stop - 1]["number"] != last
    ):
        raise ValueError(f"选段第 {first}～{last} 句在 rows 中不存在或不连续。")

    section = row_list[start].get("section")
    for offset, row in enumerate(row_list[start:stop]):
        expected_num = first + offset
        if row["number"] != expected_num:
            raise ValueError(f"选段第 {first}～{last} 句行号不连续（缺少第 {expected_num} 句）。")
        if row.get("section") != section:
            raise ValueError(f"选段第 {first}～{last} 句跨越了多个章节/函数，不能执行角色替换。")

    begin = start
    while begin > 0 and row_list[begin - 1].get("section") == section:
        begin -= 1
    return section, row_list[begin:start], row_list[start:stop]


def _locate_containing_function(catalog: Any, selected_rows: Sequence[dict[str, Any]]) -> Any:
    by_start = catalog.by_start
    func_offsets = {
        r.get("source", {}).get("function_offset")
        for r in selected_rows
        if r.get("source", {}).get("function_offset") is not None
    }
    if len(func_offsets) == 1:
        fn = by_start.get(next(iter(func_offsets)))
        if fn is not None:
            return fn
    if len(func_offsets) > 1:
        raise ValueError("选段跨越了多个原作函数，无法安全写回。")

    first_calls = selected_rows[0]["functions"]["source_ref"]["calls"]
    if not first_calls:
        raise ValueError(f"第 {selected_rows[0]['number']} 句缺少原作调用信息。")
    probe = first_calls[0]["offset"]
    for fn in catalog.functions:
        if fn.start <= probe < fn.end:
            return fn
    raise ValueError(f"无法定位调用 0x{probe:X} 所属的原作函数。")


def _parse_linear_wrapper(
    func: Any,
    by_start: Mapping[int, Any],
) -> tuple[int, list[Any], str] | None:
    """Parse a pure linear forwarding wrapper into ``(callee, arg_exprs, ret_op)``."""
    if func.syscalls or len(func.calls) != 1:
        return None
    ins = func.instructions
    if not ins or ins[0].mnemonic != "init_stack":
        return None
    if func.locals != 0:
        return None

    nargs = func.args
    valid_slots = range(-(nargs + 1), -1)
    stack: list[Any] = []
    called: tuple[int, list[Any]] | None = None
    ret_op: str | None = None

    for item in ins[1:]:
        op = item.mnemonic
        if op == "nop":
            continue
        if op in ("ret", "retv"):
            if called is None:
                return None
            if ret_op is None:
                ret_op = op
            continue
        if called is not None:
            # No extra instructions allowed after the single call (except duplicate ret).
            return None
        if op == "push_nil":
            stack.append(("const", None))
        elif op == "push_true":
            stack.append(("const", True))
        elif op == "push_false":
            stack.append(("const", False))
        elif op in _INT_PUSHES or op == "push_f32":
            stack.append(("const", item.operands["value"]))
        elif op == "neg":
            if not stack or stack[-1][0] != "const" or not _is_strict_int(stack[-1][1]):
                return None
            stack[-1] = ("const", -stack[-1][1])
        elif op == "push_stack":
            slot = item.operands["value"]
            if slot not in valid_slots:
                return None
            stack.append(("arg", slot + nargs + 1))
        elif op == "call":
            target = item.operands["target"]
            callee = by_start.get(target)
            if callee is None or len(stack) != callee.args:
                return None
            called = (target, list(stack))
            stack.clear()
        else:
            return None

    if called is None or ret_op is None or stack:
        return None
    return called[0], called[1], ret_op


def _build_wrapper_index(
    payload: bytes,
    catalog: Any,
    portrait_catalog: PortraitCatalog,
    rules: RecastGameRules,
) -> _WrapperIndex:
    by_start = catalog.by_start
    wrappers = catalog.portrait_wrappers
    id_indices = portrait_catalog._identity_arg_indices or (0, 1, 2, 3)
    id_index_set = set(id_indices)
    disp_addr = rules.portrait_dispatch
    disp_fn = by_start.get(disp_addr)
    disp_args = disp_fn.args if disp_fn is not None else 0

    sig_by_addr: dict[int, _WrapperSignature] = {}
    addrs_by_key: dict[tuple[_WrapperSignature, tuple[int, int, int, int]], list[int]] = {}
    parsed_cache: dict[int, tuple[int, list[Any], str]] = {}

    # Pass 1: direct wrappers calling portrait_dispatch.
    for addr, raw_id in sorted(wrappers.items()):
        fn = by_start.get(addr)
        if fn is None:
            continue
        if not (0 <= addr <= len(payload) - 2 and payload[addr:addr + 2] == bytes((1, fn.args))):
            continue
        parsed = _parse_linear_wrapper(fn, by_start)
        if parsed is None:
            continue
        callee, exprs, ret_op = parsed
        parsed_cache[addr] = parsed
        if callee != disp_addr:
            continue
        if max(id_indices) >= len(exprs):
            continue
        consts = tuple(
            exprs[i][1] if exprs[i][0] == "const" and _is_strict_int(exprs[i][1]) else None
            for i in id_indices
        )
        if consts != tuple(raw_id):
            continue
        non_id = tuple(exprs[i] for i in range(len(exprs)) if i not in id_index_set)
        sig = _WrapperSignature(
            args=fn.args,
            dispatcher=disp_addr,
            forwarded_pattern=non_id,
            ret_op=ret_op,
        )
        sig_by_addr[addr] = sig
        addrs_by_key.setdefault((sig, tuple(raw_id)), []).append(addr)

    # Pass 2: 2-hop alias wrappers forwarding into a verified direct wrapper.
    for addr, raw_id in sorted(wrappers.items()):
        if addr in sig_by_addr:
            continue
        parsed = parsed_cache.get(addr)
        if parsed is None:
            continue
        callee, exprs, ret_op = parsed
        base_sig = sig_by_addr.get(callee)
        if base_sig is None or tuple(wrappers.get(callee, ())) != tuple(raw_id):
            continue
        fn = by_start[addr]
        resolved: list[Any] = []
        for item in base_sig.forwarded_pattern:
            if item[0] == "arg":
                idx = item[1]
                if not (0 <= idx < len(exprs)):
                    resolved = []
                    break
                resolved.append(exprs[idx])
            else:
                resolved.append(item)
        if not resolved and base_sig.forwarded_pattern:
            continue
        sig = _WrapperSignature(
            args=fn.args,
            dispatcher=base_sig.dispatcher,
            forwarded_pattern=tuple(resolved),
            ret_op=ret_op,
        )
        sig_by_addr[addr] = sig
        addrs_by_key.setdefault((sig, tuple(raw_id)), []).append(addr)

    # Identify canonical direct-forwarding wrapper signature (forwards all args verbatim).
    expected_forward_count = disp_args - len(id_indices)
    canonical_pattern = tuple(("arg", i) for i in range(expected_forward_count))
    canonical_sig: _WrapperSignature | None = None
    for sig in sig_by_addr.values():
        if (
            sig.args == expected_forward_count
            and sig.dispatcher == disp_addr
            and sig.forwarded_pattern == canonical_pattern
            and sig.ret_op == "ret"
        ):
            canonical_sig = sig
            break

    return _WrapperIndex(
        sig_by_addr=sig_by_addr,
        addrs_by_key=addrs_by_key,
        canonical_sig=canonical_sig,
    )


def _lookup_wrapper(
    index: _WrapperIndex,
    sig: _WrapperSignature | None,
    identity: tuple[int, int, int, int],
    context: str,
) -> int:
    if sig is None:
        raise ValueError(f"{context}缺少可验证的立绘包装签名。")
    cands = index.addrs_by_key.get((sig, identity))
    if not cands:
        raise ValueError(
            f"{context}无法在原作目录中找到目标立绘 {identity} 对应的同签名包装函数。"
        )
    return cands[0]


def _func_uses_retv(func: Any | None) -> bool:
    if func is None:
        return False
    return any(ins.mnemonic == "retv" for ins in func.instructions)


def _build_switch_sequence(
    *,
    retire_actors: Sequence[int],
    enter_items: Sequence[tuple[ActorSlotState, int]],
    stop_fx: bool,
    restart_fx: tuple[int, ActorFxState] | None,
    rules: RecastGameRules,
    by_start: Mapping[int, Any],
    wrapper_args: int,
) -> bytes:
    """Build native bytecode that retires old actors, commits, enters new actors, commits."""
    if not retire_actors and not enter_items:
        return b""

    code = bytearray()
    if stop_fx and rules.actor_fx_stop is not None:
        stop_fn = by_start[rules.actor_fx_stop]
        if stop_fn.args == 1:
            stop_args = [rules.actor_fx_stop_immediate_arg]
        else:
            stop_args = [None] * stop_fn.args
        code.extend(_arguments(stop_args) + _call(rules.actor_fx_stop))

    exit_builder = rules.build_exit_args_fn or _default_exit_args
    apply_builder = rules.build_apply_args_fn or (
        lambda n: _default_apply_args(n, rules.portrait_apply_immediate_arg0)
    )
    show_builder = rules.build_show_args_fn or _sakura_show_args
    apply_bytes = _arguments(apply_builder(rules.portrait_apply_args)) + _call(rules.portrait_apply)

    if retire_actors:
        for who in retire_actors:
            code.extend(_arguments(exit_builder(who, rules.portrait_exit_args)) + _call(rules.portrait_exit))
        code.extend(apply_bytes)

    if enter_items:
        for slot, wrapper_addr in enter_items:
            code.extend(_arguments(show_builder(slot, wrapper_args)) + _call(wrapper_addr))
        code.extend(apply_bytes)

    if restart_fx is not None and rules.actor_fx_wrapper is not None:
        fx_who, fx_state = restart_fx
        fx_fn = by_start[rules.actor_fx_wrapper]
        fx_args: list[Any] = [fx_who, fx_state.preset, -1 if fx_state.loop else None]
        fx_args.extend(fx_state.extra_args)
        if len(fx_args) < fx_fn.args:
            fx_args.extend([None] * (fx_fn.args - len(fx_args)))
        elif len(fx_args) > fx_fn.args:
            fx_args = fx_args[: fx_fn.args]
        code.extend(_arguments(fx_args) + _call(rules.actor_fx_wrapper))

    return bytes(code)


def _validate_control_flow(
    func: Any,
    *,
    first_call_offset: int,
    last_end_offset: int,
    patched_sites: set[int],
    recast_state_offsets: set[int],
    active_recast: bool,
    exit_restore: bool,
) -> None:
    """Reject mid-span entries, early exits, branch-skipped recast state, and mid-call jumps."""
    for ins in func.instructions:
        op = ins.mnemonic
        if op in ("jmp", "jz"):
            target = ins.operands["target"]
            for site in patched_sites:
                if site < target < site + 5:
                    raise ValueError(
                        f"原作跳转 0x{ins.offset:X} -> 0x{target:X} 落入待修改调用 0x{site:X} 内部，无法安全写回。"
                    )
            if not active_recast:
                continue
            in_span = first_call_offset <= ins.offset < last_end_offset
            if not in_span and first_call_offset < target < last_end_offset:
                raise ValueError(
                    f"存在选段外跳转进入选段内部（0x{ins.offset:X} -> 0x{target:X}），可能绕过开场角色切换。"
                )
            if in_span and not (first_call_offset <= target < last_end_offset):
                if exit_restore or recast_state_offsets:
                    raise ValueError(
                        f"选段内存在跳出选段的分支（0x{ins.offset:X} -> 0x{target:X}），可能导致角色替换泄漏到选段外。"
                    )
            if in_span and first_call_offset <= target < last_end_offset:
                if target <= ins.offset:
                    if any(target <= off < ins.offset for off in recast_state_offsets):
                        raise ValueError(
                            f"选段内存在涉及替换角色演出的回跳循环（0x{ins.offset:X} -> 0x{target:X}），无法静态保证闭合。"
                        )
                elif any(ins.offset < off < target for off in recast_state_offsets):
                    raise ValueError(
                        f"选段内存在跨越替换角色演出的条件分支（0x{ins.offset:X} -> 0x{target:X}），无法静态确定恢复状态。"
                    )
        elif active_recast and op in ("ret", "retv"):
            if first_call_offset <= ins.offset < last_end_offset:
                raise ValueError(
                    f"选段内 0x{ins.offset:X} 存在提前返回（{op}），可能导致角色替换泄漏到选段外。"
                )


def _match_replace_args_wrapper_callee(payload: bytes, helper_addr: int, count: int) -> int | None:
    """Return the inner call target if ``helper_addr`` is a ``_replace_arguments`` wrapper."""
    if not (0 <= helper_addr <= len(payload) - 9):
        return None
    if payload[helper_addr : helper_addr + 3] != bytes((1, count, 0)):
        return None
    pos = helper_addr + 3
    pushed = 0
    limit = len(payload)
    while pushed < count and pos < limit:
        op = payload[pos]
        if op in (0x08, 0x09):
            pos += 1
        elif op in (0x0C, 0x10):
            pos += 2
        elif op == 0x0B:
            pos += 3
        elif op in (0x0A, 0x0D):
            pos += 5
        else:
            return None
        pushed += 1
    if pushed != count or pos + 6 > limit:
        return None
    if payload[pos] != 0x02 or payload[pos + 5] != 0x04:
        return None
    return unpack_from("<I", payload, pos + 1)[0]


def _apply_site_edits(
    payload: bytes,
    catalog: Any,
    rules: RecastGameRules,
    wrapper_index: _WrapperIndex,
    edits: Mapping[int, _SiteEdit],
) -> bytes:
    """Apply all planned call-site rewrites and EOF helpers while preserving prior edits."""
    result = bytearray(payload)
    orig_len = len(getattr(catalog.doc, "original_bytes", payload))
    by_start = catalog.by_start
    portrait_wrappers = catalog.portrait_wrappers

    for site in sorted(edits):
        edit = edits[site]
        call = edit.call
        orig_target = call["target"]
        count = len(call["literal_arguments"])
        if not (0 <= site <= len(result) - 5):
            raise ValueError(f"调用偏移 0x{site:X} 超出脚本长度范围。")
        if count > _MAX_STACK_FORWARD_ARGS:
            raise ValueError(f"0x{site:X} 参数个数 {count} 超出安全转发上限。")

        dyn = set(call.get("dynamicArguments") or ())
        if edit.arg_subs:
            if set(edit.arg_subs).intersection(dyn):
                raise ValueError(f"0x{site:X} 的待改写参数含运行时计算值，不能覆盖。")
            if not all(0 <= idx < count for idx in edit.arg_subs):
                raise ValueError(f"0x{site:X} 的待改写参数位置超出原作参数个数 {count}。")

        opcode = result[site]
        if opcode == 0x06:
            # Preserve an existing JMP trampoline (e.g., visual hook) if we only prepend entry code.
            if edit.new_target is None and not edit.arg_subs and not edit.suffix_code and edit.prefix_code:
                entry_fn = len(result)
                result.extend((1, 0, 0))
                result.extend(edit.prefix_code)
                result.extend(b"\x04")
                trampoline = len(result)
                existing_jmp = bytes(result[site : site + 5])
                result.extend(_call(entry_fn))
                result.extend(existing_jmp)
                if len(result) >= _MAX_HCB_OFFSET:
                    raise ValueError("附加辅助代码超出 HCB 32 位地址上限。")
                result[site : site + 5] = b"\x06" + pack("<I", trampoline)
                continue
            raise ValueError(f"0x{site:X} 已被跳转补丁占用，无法安全叠加角色替换。")

        if opcode != 0x02:
            raise ValueError(f"0x{site:X} 不是有效的原作 CALL 指令（实际操作码 0x{opcode:02X}）。")

        cur_target = unpack_from("<I", result, site + 1)[0]
        if not (0 <= cur_target <= len(result) - 2 and result[cur_target : cur_target + 2] == bytes((1, count))):
            raise ValueError(f"无法确认 0x{site:X} 当前目标 0x{cur_target:X} 的参数签名。")

        # Resolve the effective callee while preserving earlier payload edits.
        if edit.new_target is not None:
            if cur_target == orig_target or cur_target in portrait_wrappers:
                if cur_target in wrapper_index.sig_by_addr and orig_target in wrapper_index.sig_by_addr:
                    if wrapper_index.sig_by_addr[cur_target] != wrapper_index.sig_by_addr[orig_target]:
                        raise ValueError(
                            f"0x{site:X} 当前已改写的立绘包装 0x{cur_target:X} 与原包装签名不一致。"
                        )
                effective_target = edit.new_target
            else:
                inner = _match_replace_args_wrapper_callee(bytes(result), cur_target, count)
                if inner == orig_target or (inner is not None and inner in portrait_wrappers):
                    if inner in wrapper_index.sig_by_addr and orig_target in wrapper_index.sig_by_addr:
                        if wrapper_index.sig_by_addr[inner] != wrapper_index.sig_by_addr[orig_target]:
                            raise ValueError(
                                f"0x{site:X} 已有包装内部调用的立绘函数 0x{inner:X} 与原包装签名不一致。"
                            )
                    # Clone the outer argument-override wrapper at EOF with the new inner callee
                    # so any prior overrides stay intact without mutating existing EOF bytes.
                    inner_call_pos = cur_target + 3
                    pushed = 0
                    while pushed < count:
                        op = result[inner_call_pos]
                        inner_call_pos += 1 if op in (0x08, 0x09) else 2 if op in (0x0C, 0x10) else 3 if op == 0x0B else 5
                        pushed += 1
                    cloned_addr = len(result)
                    cloned = bytes(result[cur_target:inner_call_pos]) + _call(edit.new_target) + b"\x04"
                    if cloned_addr + len(cloned) >= _MAX_HCB_OFFSET:
                        raise ValueError("附加辅助代码超出 HCB 32 位地址上限。")
                    result.extend(cloned)
                    effective_target = cloned_addr
                else:
                    raise ValueError(
                        f"0x{site:X} 已被未知补丁重定向到 0x{cur_target:X}，无法安全改写目标立绘。"
                    )
        else:
            if (
                edit.arg_subs
                and rules.motion_wrapper is not None
                and orig_target == rules.motion_wrapper
                and cur_target != orig_target
                and cur_target >= orig_len
            ):
                inner = _match_replace_args_wrapper_callee(bytes(result), cur_target, count)
                if inner != orig_target:
                    raise ValueError(
                        f"0x{site:X} 的原生移动已按原角色编译自定义路径，不能在之后直接替换角色参数。"
                    )
            effective_target = cur_target

        # Keep literal calls editable by the timeline path compiler. A helper
        # is needed only if the original arguments are computed or change width.
        if (edit.arg_subs and not dyn and not edit.prefix_code and not edit.suffix_code
                and cur_target == orig_target):
            args = call['literal_arguments']
            if all(v is None or type(v) in (bool, int) for v in args):
                encoded = _arguments(args)
                replacement = _arguments([edit.arg_subs.get(i, v) for i, v in enumerate(args)])
                start = site - len(encoded)
                if len(encoded) == len(replacement) and result[start:site] == encoded:
                    result[start:site] = replacement
                    result[site:site+5] = _call(effective_target)
                    continue

        # Pure target rewrite: patch 5-byte CALL in-place.
        if not edit.prefix_code and not edit.suffix_code and not edit.arg_subs:
            if effective_target != cur_target:
                result[site : site + 5] = _call(effective_target)
            continue

        # Synthesize an EOF helper following original_timeline_export._replace_arguments.
        helper_addr = len(result)
        if helper_addr >= _MAX_HCB_OFFSET:
            raise ValueError("附加辅助函数超出 HCB 32 位地址上限。")

        callee_retv = _func_uses_retv(by_start.get(orig_target))
        helper = bytearray((1, count, 0))
        if edit.prefix_code:
            helper.extend(edit.prefix_code)
        for i in range(count):
            if i in edit.arg_subs:
                helper.extend(_push(edit.arg_subs[i]))
            else:
                helper.extend(pack("<Bb", 16, i - count - 1))
        helper.extend(_call(effective_target))
        if edit.suffix_code:
            if callee_retv:
                helper.append(0x14)  # push_return
                helper.extend(edit.suffix_code)
                helper.append(0x05)  # retv
            else:
                helper.extend(edit.suffix_code)
                helper.append(0x04)  # ret
        else:
            helper.append(0x04)  # ret (preserves VM return register)

        if helper_addr + len(helper) >= _MAX_HCB_OFFSET:
            raise ValueError("附加辅助代码总长度超出 HCB 32 位地址上限。")

        result[site : site + 5] = _call(helper_addr)
        result.extend(helper)

    return bytes(result)


def _find_matching_fixed_hide(
    hide_targets: Mapping[int, HideTargetSpec],
    orig_spec: HideTargetSpec,
    new_who: int,
) -> int | None:
    cands = sorted(
        addr
        for addr, spec in hide_targets.items()
        if spec.kind == "single"
        and spec.fixed_actor == new_who
        and spec.args == orig_spec.args
        and spec.mode_arg_index == orig_spec.mode_arg_index
    )
    return cands[0] if cands else None


def _simulate_generic_prefix(
    catalog: Any,
    portrait_catalog: PortraitCatalog,
    rules: RecastGameRules,
    prefix_rows: Sequence[dict[str, Any]],
) -> PrefixStageState:
    """Fallback pure-memory prefix simulation for non-Sakura catalogs."""
    actors: dict[int, _MutableSlot] = {}
    portraits = catalog.portrait_wrappers
    cg_wrappers = getattr(catalog, "cg_wrappers", {})
    for row in prefix_rows:
        for c in row["functions"]["source_ref"]["calls"]:
            t = c["target"]
            args = c["literal_arguments"]
            dyn = set(c.get("dynamicArguments") or ())
            if t in rules.stage_clear_targets or t in cg_wrappers:
                actors.clear()
                continue
            if t in portraits:
                if args and _is_strict_int(args[0]) and args[0] in rules.non_show_size_codes:
                    continue
                who, pose, outfit, frame = portraits[t]
                prev = actors.get(who)
                if all(a is None for a in args) and not dyn:
                    if prev is not None:
                        prev.pose, prev.outfit, prev.frame = pose, outfit, frame
                    continue
                pos_dyn = bool(dyn.intersection({0, 1, 3, 4, 5}))
                size_code = args[0] if (len(args) > 0 and _is_strict_int(args[0]) and 0 not in dyn) else (prev.size_code if prev else rules.default_size_code)
                pos = args[1] if (len(args) > 1 and _is_strict_int(args[1]) and 1 not in dyn) else (prev.position if prev else rules.default_position)
                z = args[3] if (len(args) > 3 and _is_strict_int(args[3]) and 3 not in dyn) else (prev.z if prev else rules.default_z)
                inherit_xy = bool(prev and len(args) > 1 and args[1] is None and 1 not in dyn)
                dx = args[4] if (len(args) > 4 and _is_strict_int(args[4]) and 4 not in dyn) else (prev.dx if inherit_xy and prev else 0)
                dy = args[5] if (len(args) > 5 and _is_strict_int(args[5]) and 5 not in dyn) else (prev.dy if inherit_xy and prev else 0)
                extra = dict(prev.extra_args) if (inherit_xy and prev) else {}
                for idx in range(6, len(args)):
                    if idx not in dyn and args[idx] is not None:
                        extra[idx] = args[idx]
                actors[who] = _MutableSlot(
                    who=who, pose=pose, outfit=outfit, frame=frame,
                    size_code=size_code, position=pos, z=z, dx=dx, dy=dy,
                    extra_args=extra, position_unknown=pos_dyn,
                )
            elif t == rules.portrait_exit and args and _is_strict_int(args[0]) and 0 not in dyn:
                actors.pop(args[0], None)
            elif t in portrait_catalog.hide_targets:
                hspec = portrait_catalog.hide_targets[t]
                if hspec.kind == "all":
                    actors.clear()
                elif hspec.fixed_actor is not None:
                    actors.pop(hspec.fixed_actor, None)
                elif (
                    hspec.actor_arg_index is not None
                    and hspec.actor_arg_index < len(args)
                    and hspec.actor_arg_index not in dyn
                    and _is_strict_int(args[hspec.actor_arg_index])
                ):
                    actors.pop(args[hspec.actor_arg_index], None)
    return PrefixStageState(actors={k: v.freeze() for k, v in actors.items()}, actor_fx=None)


def apply_recast(
    payload: bytes,
    catalog: Any,
    rows: Sequence[dict[str, Any]],
    first: int,
    last: int,
    targets: dict[int, tuple[int, int, int, int]],
    actor_map: dict[int, int],
    *,
    entry: dict[int, tuple[int, int, int, int]] | None = None,
    exit_restore: bool = True,
) -> bytes:
    """Apply actor recast edits to an HCB payload over dialogue lines ``[first, last]``.

    Parameters
    ----------
    payload:
        Current HCB bytes (may already contain prior edits).
    catalog:
        Loaded game catalog (e.g. ``original_sakura_catalog.load_catalog(index.active)``).
    rows:
        Original dialogue index rows (``index.rows``).
    first, last:
        Inclusive dialogue line numbers for the recast range.
    targets:
        Mapping ``call_offset -> (who, pose, outfit, frame)`` for portrait wrapper
        calls inside ``[first, last]``.
    actor_map:
        Mapping ``old_who -> new_who``.
    entry:
        Optional mapping ``old_who -> (new_who, pose, outfit, frame)`` used to enter
        recasted actors that are already on stage at the beginning of ``first``.
    exit_restore:
        When ``True`` (default), restore original actors immediately after ``last``
        (before ``last + 1``) for any recasted actors still on stage.
    """
    if type(payload) is not bytes or len(payload) < 8:
        raise ValueError("payload 必须是非空的 HCB bytes。")
    if not isinstance(targets, Mapping):
        raise ValueError("targets 必须是 调用偏移 -> 目标四元组 的映射。")
    if not isinstance(actor_map, Mapping):
        raise ValueError("actor_map 必须是 旧角色编号 -> 新角色编号 的映射。")
    if entry is not None and not isinstance(entry, Mapping):
        raise ValueError("entry 必须是 旧角色编号 -> 开场目标四元组 的映射或 None。")
    if type(exit_restore) is not bool:
        raise ValueError("exit_restore 必须是布尔值。")

    # Validate and normalize actor_map (must be injective to prevent actor slot collision).
    norm_actor_map: dict[int, int] = {}
    reverse_new_to_old: dict[int, int] = {}
    for raw_old, raw_new in actor_map.items():
        if not _is_strict_int(raw_old) or not _is_strict_int(raw_new):
            raise ValueError(f"actor_map 的键和值必须都是整数：{raw_old!r} -> {raw_new!r}。")
        if raw_new in reverse_new_to_old and reverse_new_to_old[raw_new] != raw_old:
            raise ValueError(
                f"角色映射冲突：原角色 {reverse_new_to_old[raw_new]} 与 {raw_old} 不能同时映射到同一目标角色 {raw_new}。"
            )
        norm_actor_map[raw_old] = raw_new
        reverse_new_to_old[raw_new] = raw_old

    active_actor_map = {old: new for old, new in norm_actor_map.items() if old != new}
    mapped_old = set(active_actor_map.keys())
    mapped_new = set(active_actor_map.values())
    unmapped_targets = mapped_new - mapped_old

    # Validate and normalize targets & entry.
    norm_targets: dict[int, tuple[int, int, int, int]] = {}
    for raw_off, raw_id in targets.items():
        if not _is_strict_int(raw_off) or raw_off < 0:
            raise ValueError(f"targets 中的调用偏移无效：{raw_off!r}。")
        norm_targets[raw_off] = _normalize_identity(raw_id, f"targets[0x{raw_off:X}]")

    norm_entry: dict[int, tuple[int, int, int, int]] = {}
    if entry is not None:
        for raw_old, raw_id in entry.items():
            if not _is_strict_int(raw_old):
                raise ValueError(f"entry 中的原角色编号必须是整数：{raw_old!r}。")
            ident = _normalize_identity(raw_id, f"entry[{raw_old}]")
            expected_who = norm_actor_map.get(raw_old, raw_old)
            if ident[0] != expected_who:
                raise ValueError(
                    f"开场目标 entry[{raw_old}] 的角色 {ident[0]} 与角色映射 {raw_old}->{expected_who} 不一致。"
                )
            norm_entry[raw_old] = ident

    if not active_actor_map and not norm_targets and not norm_entry:
        return bytes(payload)

    orig_doc = getattr(catalog, "doc", None)
    orig_bytes = getattr(orig_doc, "original_bytes", None)
    if isinstance(orig_bytes, (bytes, bytearray)) and len(payload) < len(orig_bytes):
        raise ValueError("payload 长度小于原始 HCB，可能已截断。")

    _, prefix_rows, selected_rows = _locate_span(rows, first, last)
    containing_fn = _locate_containing_function(catalog, selected_rows)
    portrait_catalog = discover_portraits(catalog.functions)
    rules = _resolve_rules(catalog, portrait_catalog)
    wrapper_index = _build_wrapper_index(payload, catalog, portrait_catalog, rules)

    # Validate last row print boundary before planning.
    first_calls = selected_rows[0]["functions"]["source_ref"]["calls"]
    last_calls = selected_rows[-1]["functions"]["source_ref"]["calls"]
    if not first_calls:
        raise ValueError(f"第 {first} 句缺少原生调用，无法确定开场挂接位置。")
    if not last_calls or last_calls[-1]["target"] != rules.print_target:
        raise ValueError(
            f"第 {last} 句末尾缺少预期的台词显示调用（0x{rules.print_target:X}），无法确定恢复边界。"
        )
    first_call = first_calls[0]
    last_print_call = last_calls[-1]

    # Simulate prefix stage state (using original_sakura_full._simulate_prefix for Sakura).
    if rules.simulate_prefix_fn is not None:
        prefix_state = rules.simulate_prefix_fn(catalog, prefix_rows)
    else:
        prefix_state = _simulate_generic_prefix(catalog, portrait_catalog, rules, prefix_rows)

    # Check prefix stage conflicts with unmapped target actor slots.
    for who in sorted(prefix_state.actors):
        if who in unmapped_targets:
            raise ValueError(
                f"角色冲突：目标角色 {who} 在第 {first} 句开场时已在舞台上，不能被其他角色替换占用。"
            )
    if prefix_state.actor_fx is not None and prefix_state.actor_fx.who in unmapped_targets:
        raise ValueError(
            f"角色冲突：目标角色 {prefix_state.actor_fx.who} 在第 {first} 句开场时带有未结束的角色特效。"
        )

    # Resolve entry switches for actors already on stage at line `first`.
    entry_retire: list[int] = []
    entry_enter: list[tuple[ActorSlotState, int]] = []
    entry_switched_old: set[int] = set()
    for old_who in sorted(prefix_state.actors):
        slot = prefix_state.actors[old_who]
        orig_id = (slot.who, slot.pose, slot.outfit, slot.frame)
        if old_who in active_actor_map:
            if old_who not in norm_entry:
                raise ValueError(
                    f"角色 {old_who} 在第 {first} 句开场时已在舞台上，缺少 entry[{old_who}] 替换目标四元组。"
                )
            if slot.position_unknown:
                raise ValueError(
                    f"角色 {old_who} 在第 {first} 句开场前使用了运行时计算的站位参数，无法静态继承站位。"
                )
            target_id = norm_entry[old_who]
            target_wrapper = _lookup_wrapper(
                wrapper_index,
                wrapper_index.canonical_sig,
                target_id,
                f"开场角色 {old_who}->{target_id[0]} ",
            )
            entry_retire.append(old_who)
            entry_enter.append((slot, target_wrapper))
            entry_switched_old.add(old_who)
        elif old_who in norm_entry and norm_entry[old_who] != orig_id:
            if slot.position_unknown:
                raise ValueError(
                    f"角色 {old_who} 在第 {first} 句开场前使用了运行时计算的站位参数，无法静态切换开场目标。"
                )
            target_id = norm_entry[old_who]
            target_wrapper = _lookup_wrapper(
                wrapper_index,
                wrapper_index.canonical_sig,
                target_id,
                f"开场角色 {old_who} ",
            )
            entry_retire.append(old_who)
            entry_enter.append((slot, target_wrapper))
            entry_switched_old.add(old_who)

    entry_stop_fx = False
    entry_restart_fx: tuple[int, ActorFxState] | None = None
    if prefix_state.actor_fx is not None and prefix_state.actor_fx.who in entry_switched_old:
        fx_old_who = prefix_state.actor_fx.who
        entry_stop_fx = True
        if prefix_state.actor_fx.loop:
            if prefix_state.actor_fx.dynamic_args:
                raise ValueError(
                    f"角色 {fx_old_who} 开场携带的循环特效包含运行时计算参数，无法静态迁移到替换角色。"
                )
            entry_restart_fx = (norm_actor_map.get(fx_old_who, fx_old_who), prefix_state.actor_fx)

    # Walk selected_rows to plan call edits, detect conflicts, and track end-of-span state.
    live_actors: dict[int, _MutableSlot] = {
        who: _MutableSlot.from_frozen(slot) for who, slot in prefix_state.actors.items()
    }
    live_actor_fx: ActorFxState | None = prefix_state.actor_fx

    edits: dict[int, _SiteEdit] = {}
    used_target_offsets: set[int] = set()
    recast_state_offsets: set[int] = set()

    def get_edit(call: dict[str, Any]) -> _SiteEdit:
        off = call["offset"]
        existing = edits.get(off)
        if existing is None:
            existing = _SiteEdit(call=call)
            edits[off] = existing
        return existing

    portrait_wrappers = catalog.portrait_wrappers
    cg_wrappers = getattr(catalog, "cg_wrappers", {})
    hide_targets = portrait_catalog.hide_targets
    expr_targets = portrait_catalog.expression_targets
    partial_wrappers = portrait_catalog.partial_wrappers
    id_indices = portrait_catalog._identity_arg_indices or (0, 1, 2, 3)

    for row in selected_rows:
        line_no = row["number"]
        for call in row["functions"]["source_ref"]["calls"]:
            off = call["offset"]
            t = call["target"]
            args = call["literal_arguments"]
            dyn = set(call.get("dynamicArguments") or ())

            if t == rules.print_target:
                continue

            # 1. Portrait wrapper calls
            if t in portrait_wrappers:
                old_who, pose, outfit, frame = portrait_wrappers[t]
                is_non_show = bool(
                    args
                    and 0 not in dyn
                    and _is_strict_int(args[0])
                    and args[0] in rules.non_show_size_codes
                )
                if is_non_show:
                    if off in norm_targets:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 是非舞台显示调用（size={args[0]}），不能作为立绘替换目标。"
                        )
                    continue

                if old_who in unmapped_targets:
                    raise ValueError(
                        f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {old_who} 的原立绘演出，不能与替换目标共用同一槽位。"
                    )

                if old_who in active_actor_map:
                    if off not in norm_targets:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 存在原角色 {old_who} 的立绘调用，但 targets 未提供替换目标。"
                        )
                    recast_state_offsets.add(off)

                if off in norm_targets:
                    target_id = norm_targets[off]
                    expected_who = norm_actor_map.get(old_who, old_who)
                    if target_id[0] != expected_who:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 的目标角色 {target_id[0]} 与角色映射 {old_who}->{expected_who} 不一致。"
                        )
                    orig_sig = wrapper_index.sig_by_addr.get(t)
                    new_wrapper = _lookup_wrapper(
                        wrapper_index,
                        orig_sig,
                        target_id,
                        f"第 {line_no} 句 0x{off:X} ",
                    )
                    get_edit(call).new_target = new_wrapper
                    used_target_offsets.add(off)

                # Advance tracked original slot state for this actor.
                prev = live_actors.get(old_who)
                if all(a is None for a in args) and not dyn:
                    if prev is None:
                        if old_who in active_actor_map:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 对不在场的替换角色 {old_who} 执行了仅换表情/换装调用，无法确定站位。"
                            )
                    else:
                        prev.pose, prev.outfit, prev.frame = pose, outfit, frame
                else:
                    pos_dyn = bool(dyn.intersection({0, 1, 3, 4, 5}))
                    size_code = (
                        args[0]
                        if (len(args) > 0 and _is_strict_int(args[0]) and 0 not in dyn)
                        else (prev.size_code if prev else rules.default_size_code)
                    )
                    pos = (
                        args[1]
                        if (len(args) > 1 and _is_strict_int(args[1]) and 1 not in dyn)
                        else (prev.position if prev else rules.default_position)
                    )
                    z = (
                        args[3]
                        if (len(args) > 3 and _is_strict_int(args[3]) and 3 not in dyn)
                        else (prev.z if prev else rules.default_z)
                    )
                    inherit_xy = bool(prev and len(args) > 1 and args[1] is None and 1 not in dyn)
                    dx = (
                        args[4]
                        if (len(args) > 4 and _is_strict_int(args[4]) and 4 not in dyn)
                        else (prev.dx if inherit_xy and prev else 0)
                    )
                    dy = (
                        args[5]
                        if (len(args) > 5 and _is_strict_int(args[5]) and 5 not in dyn)
                        else (prev.dy if inherit_xy and prev else 0)
                    )
                    extra = dict(prev.extra_args) if (inherit_xy and prev) else {}
                    for idx in range(6, len(args)):
                        if idx not in dyn and args[idx] is not None:
                            extra[idx] = args[idx]
                    live_actors[old_who] = _MutableSlot(
                        who=old_who,
                        pose=pose,
                        outfit=outfit,
                        frame=frame,
                        size_code=size_code,
                        position=pos,
                        z=z,
                        dx=dx,
                        dy=dy,
                        extra_args=extra,
                        position_unknown=pos_dyn or (bool(prev and prev.position_unknown) and inherit_xy),
                    )
                continue

            # 2. Direct portrait dispatcher or partial portrait wrapper (cannot safely blind-map)
            if t == rules.portrait_dispatch:
                actor_idx = id_indices[0]
                if actor_idx in dyn or actor_idx >= len(args) or not _is_strict_int(args[actor_idx]):
                    if active_actor_map:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 直接调用立绘分派器且角色参数非静态整数，无法安全替换。"
                        )
                else:
                    who = args[actor_idx]
                    if who in active_actor_map or who in unmapped_targets:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 直接调用立绘分派器（角色 {who}），不在同签名包装替换范围内。"
                        )
                continue

            if t in partial_wrappers:
                pspec = partial_wrappers[t]
                a_expr = pspec.identity_exprs[0]
                who_val: int | None = None
                if hasattr(a_expr, "value") and _is_strict_int(a_expr.value):
                    who_val = a_expr.value
                elif hasattr(a_expr, "index"):
                    idx = a_expr.index
                    if idx not in dyn and 0 <= idx < len(args) and _is_strict_int(args[idx]):
                        who_val = args[idx]
                if who_val is None:
                    if active_actor_map:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 调用部分常量立绘包装且角色参数非静态整数，无法安全替换。"
                        )
                elif who_val in active_actor_map or who_val in unmapped_targets:
                    raise ValueError(
                        f"第 {line_no} 句 0x{off:X} 使用部分常量立绘包装（角色 {who_val}），无法按同签名包装安全替换。"
                    )
                continue

            # 3. Portrait exit (single actor)
            if t == rules.portrait_exit:
                if 0 in dyn or not args or not _is_strict_int(args[0]):
                    if active_actor_map:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 的立绘退场调用角色参数非静态整数，无法安全替换。"
                        )
                    continue
                who = args[0]
                if who in unmapped_targets:
                    raise ValueError(
                        f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的原退场调用。"
                    )
                if who in active_actor_map:
                    get_edit(call).arg_subs[0] = active_actor_map[who]
                    recast_state_offsets.add(off)
                live_actors.pop(who, None)
                if live_actor_fx is not None and live_actor_fx.who == who:
                    live_actor_fx = None
                continue

            # 4. Portrait apply (commits staged ops; does not implicitly clear live actors)
            if t == rules.portrait_apply:
                continue

            # 5. Other discovered hide targets (batch hide or fixed-actor hide wrappers)
            if t in hide_targets:
                hspec = hide_targets[t]
                if hspec.kind == "all":
                    if hspec.actors:
                        missing_clear = [
                            active_actor_map[w]
                            for w in live_actors
                            if w in active_actor_map and active_actor_map[w] not in hspec.actors
                        ]
                        if missing_clear:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 批量退场不包含替换后的目标角色 {missing_clear}，可能残留立绘。"
                            )
                    if any(w in active_actor_map for w in live_actors):
                        recast_state_offsets.add(off)
                    live_actors.clear()
                    live_actor_fx = None
                elif hspec.actor_arg_index is not None:
                    aidx = hspec.actor_arg_index
                    if aidx in dyn or aidx >= len(args) or not _is_strict_int(args[aidx]):
                        if active_actor_map:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 的退场包装角色参数非静态整数，无法安全替换。"
                            )
                        continue
                    who = args[aidx]
                    if who in unmapped_targets:
                        raise ValueError(
                            f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的原退场调用。"
                        )
                    if who in active_actor_map:
                        get_edit(call).arg_subs[aidx] = active_actor_map[who]
                        recast_state_offsets.add(off)
                    live_actors.pop(who, None)
                    if live_actor_fx is not None and live_actor_fx.who == who:
                        live_actor_fx = None
                elif hspec.fixed_actor is not None:
                    who = hspec.fixed_actor
                    if who in unmapped_targets:
                        raise ValueError(
                            f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的固定退场调用。"
                        )
                    if who in active_actor_map:
                        new_who = active_actor_map[who]
                        matched_hide = _find_matching_fixed_hide(hide_targets, hspec, new_who)
                        if matched_hide is None:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 找不到目标角色 {new_who} 对应的同签名固定退场包装。"
                            )
                        get_edit(call).new_target = matched_hide
                        recast_state_offsets.add(off)
                    live_actors.pop(who, None)
                    if live_actor_fx is not None and live_actor_fx.who == who:
                        live_actor_fx = None
                continue

            # 6. Dedicated direct expression switch targets
            if t in expr_targets:
                espec: ExpressionTargetSpec = expr_targets[t]
                if espec.fixed_actor is not None:
                    who = espec.fixed_actor
                    if who in active_actor_map or who in unmapped_targets:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 存在固定角色 {who} 的直接表情调用，无法安全替换。"
                        )
                elif espec.actor_arg_index is not None:
                    aidx = espec.actor_arg_index
                    if aidx in dyn or aidx >= len(args) or not _is_strict_int(args[aidx]):
                        if active_actor_map:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 的直接表情调用角色参数非静态整数，无法安全替换。"
                            )
                        continue
                    who = args[aidx]
                    if who in unmapped_targets:
                        raise ValueError(
                            f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的直接表情调用。"
                        )
                    if who in active_actor_map:
                        new_who = active_actor_map[who]
                        if espec.known_actors and new_who not in espec.known_actors:
                            raise ValueError(
                                f"第 {line_no} 句 0x{off:X} 的直接表情函数不支持目标角色 {new_who}。"
                            )
                        get_edit(call).arg_subs[aidx] = new_who
                        recast_state_offsets.add(off)
                continue

            # 7. Native motion wrapper (adjust actor argument)
            if rules.motion_wrapper is not None and t == rules.motion_wrapper:
                aidx = rules.motion_actor_arg
                if aidx in dyn or aidx >= len(args) or not _is_strict_int(args[aidx]):
                    if active_actor_map:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 的原生动作调用角色参数非静态整数，无法安全替换。"
                        )
                    continue
                who = args[aidx]
                if who in unmapped_targets:
                    raise ValueError(
                        f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的原生动作调用。"
                    )
                if who in active_actor_map:
                    get_edit(call).arg_subs[aidx] = active_actor_map[who]
                    recast_state_offsets.add(off)
                continue

            # 8. Actor-attached FX wrapper / stop (adjust actor argument)
            if rules.actor_fx_wrapper is not None and t == rules.actor_fx_wrapper:
                aidx = rules.actor_fx_actor_arg
                if aidx in dyn or aidx >= len(args) or not _is_strict_int(args[aidx]):
                    if active_actor_map:
                        raise ValueError(
                            f"第 {line_no} 句 0x{off:X} 的角色特效调用角色参数非静态整数，无法安全替换。"
                        )
                    continue
                who = args[aidx]
                if who in unmapped_targets:
                    raise ValueError(
                        f"角色冲突：第 {line_no} 句 0x{off:X} 存在目标角色 {who} 的角色特效调用。"
                    )
                if who in active_actor_map:
                    get_edit(call).arg_subs[aidx] = active_actor_map[who]
                    recast_state_offsets.add(off)
                if len(args) >= 3:
                    fx_dyn = bool(dyn.intersection(range(1, len(args))))
                    if _is_strict_int(args[1]) and 1 not in dyn:
                        loop_flag = args[2] if 2 not in dyn else None
                        live_actor_fx = ActorFxState(
                            who=who,
                            preset=args[1],
                            loop=(loop_flag == -1),
                            extra_args=tuple(args[3:]),
                            dynamic_args=fx_dyn,
                        )
                    elif fx_dyn:
                        live_actor_fx = ActorFxState(
                            who=who,
                            preset=-1,
                            loop=True,
                            extra_args=(),
                            dynamic_args=True,
                        )
                continue

            if rules.actor_fx_stop is not None and t == rules.actor_fx_stop:
                live_actor_fx = None
                continue

            # 9. Stage clear / CG (clears all actors and actor FX)
            if t in rules.stage_clear_targets or t in cg_wrappers:
                if any(w in active_actor_map for w in live_actors):
                    recast_state_offsets.add(off)
                live_actors.clear()
                live_actor_fx = None
                continue

            if t in rules.unmodeled_clear_targets:
                if any(w in active_actor_map for w in live_actors):
                    raise ValueError(
                        f"第 {line_no} 句 0x{off:X} 含未建模清屏调用 0x{t:X}，无法静态确认替换角色是否已退场。"
                    )
                continue

            # All other calls (speaker, voice, BGM, SE, BG, camera, transition, particles, etc.)
            # are left completely untouched.

    # Reject any target offset that did not match a portrait_show call inside [first, last].
    unused_targets = sorted(set(norm_targets) - used_target_offsets)
    if unused_targets:
        addrs = ", ".join(f"0x{off:X}" for off in unused_targets)
        raise ValueError(
            f"targets 中包含不在选段第 {first}～{last} 句有效立绘调用内的偏移：{addrs}。"
        )

    # Plan entry prefix bytecode (before first_call of line `first`).
    canonical_wrapper_args = wrapper_index.canonical_sig.args if wrapper_index.canonical_sig else 0
    if entry_retire or entry_enter:
        entry_code = _build_switch_sequence(
            retire_actors=entry_retire,
            enter_items=entry_enter,
            stop_fx=entry_stop_fx,
            restart_fx=entry_restart_fx,
            rules=rules,
            by_start=catalog.by_start,
            wrapper_args=canonical_wrapper_args,
        )
        get_edit(first_call).prefix_code = entry_code

    # Plan exit restore bytecode (immediately after last line's PRINT_TARGET, before next line).
    if exit_restore:
        restore_retire: list[int] = []
        restore_enter: list[tuple[ActorSlotState, int]] = []
        restore_old_set: set[int] = set()
        for old_who in sorted(live_actors):
            if old_who not in norm_actor_map and old_who not in entry_switched_old:
                continue
            slot = live_actors[old_who].freeze()
            if slot.position_unknown:
                raise ValueError(
                    f"原角色 {old_who} 在选段内使用了运行时计算的站位参数，无法在末尾静态恢复原演员。"
                )
            orig_id = (slot.who, slot.pose, slot.outfit, slot.frame)
            orig_wrapper = _lookup_wrapper(
                wrapper_index,
                wrapper_index.canonical_sig,
                orig_id,
                f"选段末尾恢复原角色 {old_who} ",
            )
            restore_retire.append(norm_actor_map.get(old_who, old_who))
            restore_enter.append((slot, orig_wrapper))
            restore_old_set.add(old_who)

        if restore_retire or restore_enter:
            exit_stop_fx = False
            exit_restart_fx: tuple[int, ActorFxState] | None = None
            if live_actor_fx is not None and live_actor_fx.who in restore_old_set:
                exit_stop_fx = True
                if live_actor_fx.loop:
                    if live_actor_fx.dynamic_args:
                        raise ValueError(
                            f"原角色 {live_actor_fx.who} 末尾携带的循环特效包含运行时计算参数，无法在末尾静态恢复。"
                        )
                    exit_restart_fx = (live_actor_fx.who, live_actor_fx)
            exit_code = _build_switch_sequence(
                retire_actors=restore_retire,
                enter_items=restore_enter,
                stop_fx=exit_stop_fx,
                restart_fx=exit_restart_fx,
                rules=rules,
                by_start=catalog.by_start,
                wrapper_args=canonical_wrapper_args,
            )
            get_edit(last_print_call).suffix_code = exit_code

    if not edits:
        return bytes(payload)

    _validate_control_flow(
        containing_fn,
        first_call_offset=first_call["offset"],
        last_end_offset=last_print_call["offset"] + 5,
        patched_sites=set(edits.keys()),
        recast_state_offsets=recast_state_offsets,
        active_recast=bool(active_actor_map or entry_switched_old),
        exit_restore=exit_restore,
    )

    return _apply_site_edits(payload, catalog, rules, wrapper_index, edits)

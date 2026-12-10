"""Source-locked portrait hiding over a bounded original Hoshimemo HD line range.

This module implements append-only HCB bytecode compilation for hiding one
native portrait actor (2 or 4) across an inclusive dialogue line range within
the verified 158--210 story span of Hoshimemo HD.

Design contract:
- Never rebuild the original story function or edit untouched instructions.
- Validate HCB fingerprints, straight-line control flow, wrapper identities,
  native syscall/function ABIs, and unclassified call side effects up front;
  fail closed with ``ValueError`` on any ambiguity or out-of-scope construct.
- On ``start_line``, retire the target actor in-place before the line's first
  call (so no pending registration of another actor is prematurely committed).
- Throughout ``[start_line, end_line]``, suppress every ``portrait_show``
  (plus its paired one-shot ``BUBBLE_TARGET``) and ``portrait_hide`` for the
  selected actor so expression/costume/body updates cannot make it reappear
  and ``global[889]`` cannot leak into another actor.
- After ``end_line``, restore the selected actor strictly according to the
  original script's committed state (presence, body/expression/bubble, form,
  position, native XY, reference Z). If the original script already retired
  the actor by the end of ``end_line`` (or hides/background-clears it before
  ``end_line + 1``'s first commit), do not restore it.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import math
import struct
from typing import Any

from .original_import import MAX_HCB_BYTES
from .original_portrait_actions import (
    _arguments,
    _call,
    _cached_source_pair,
)
from .original_preservation import _verified_wrappers
from .original_scene_import import (
    BUBBLE_TARGET,
    CLEAR_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    PORTRAIT_TARGET,
    PRINT_TEXT,
    SCENE_END_LINE,
    SCENE_START_LINE,
    _BACKGROUND_CLEAR_CALLS,
    _FORM_SUFFIX,
    _POSITION_X,
    _extract_scene,
    _portrait_components,
)
from .original_scene_transaction import Fragment, NativeHelpers, global_get


SUPPORTED_ACTORS: tuple[int, int] = (2, 4)
SUPPORTED_LINE_RANGE: tuple[int, int] = (SCENE_START_LINE, SCENE_END_LINE)

CLEAR_ALL_PORTRAITS_TARGET = 0x61E53  # function_4482_
PORTRAIT_MOVE_TARGET = 0x66A44        # function_4485_
PORTRAIT_WAIT_TARGET = 0x67507        # function_4486_

_SENSITIVE_PORTRAIT_TARGETS = frozenset((
    PORTRAIT_TARGET,
    CLEAR_PORTRAIT_TARGET,
    CLEAR_ALL_PORTRAITS_TARGET,
    PORTRAIT_MOVE_TARGET,
    BUBBLE_TARGET,
))
_SAFE_UNCLASSIFIED_TARGETS = frozenset((PRINT_TEXT, PORTRAIT_WAIT_TARGET))
_CONTROL_FLOW_OPCODES = frozenset(("jmp", "jz", "ret", "retv"))


@dataclass(frozen=True)
class _ActorNativeState:
    actor: int
    wrapper_target: int
    identity: tuple[int, int, int, int]
    body_name: str
    bubble_mode: int
    form: int
    position_code: int
    native_xy: tuple[int | float, int | float]
    reference_z: int | float
    rotation: int | None
    layer: int | None
    alpha: int | None


@dataclass
class _LineTrace:
    line: int
    actor_state_before: _ActorNativeState | None
    actor_state_after: _ActorNativeState | None
    actor_present_on_line: bool
    actor_suppressions: list[tuple[dict[str, Any], int]]
    first_boundary: dict[str, Any]
    pre_boundary_shows: list[tuple[dict[str, Any], dict[str, Any] | None, _ActorNativeState, Any]]
    pre_boundary_hides: list[dict[str, Any]]


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _compact_number(value: int | float) -> int | float:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    number = float(value)
    if number.is_integer():
        return int(number)
    return number


def _validate_inputs(
    active: bytes,
    clean: bytes,
    start_line: int,
    end_line: int,
    actor: int,
) -> None:
    if type(active) is not bytes or type(clean) is not bytes:
        raise ValueError("active 和 clean 必须是不可变的 HCB bytes")
    if not (8 <= len(active) <= MAX_HCB_BYTES and 8 <= len(clean) <= MAX_HCB_BYTES):
        raise ValueError("HCB 字节长度不在支持范围内")
    if type(start_line) is not int or type(end_line) is not int:
        raise ValueError("start_line 和 end_line 必须是整数")
    if type(actor) is not int or actor not in SUPPORTED_ACTORS:
        raise ValueError("actor 仅支持已验证的原作角色编号 2 或 4")
    if not (SCENE_START_LINE <= start_line <= end_line <= SCENE_END_LINE):
        raise ValueError(
            f"仅支持已验证的第 {SCENE_START_LINE}～{SCENE_END_LINE} 句且须满足 start_line <= end_line"
        )


def _verify_function_non_string_bytes_identical(
    document: Any,
    clean: bytes,
    active: bytes,
    target: int,
    label: str,
) -> None:
    entries = [ins.offset for ins in document.instructions if ins.opcode == 1]
    pos = bisect_right(entries, target)
    if pos == 0 or entries[pos - 1] != target:
        raise ValueError(f"无法定位原作函数边界：{label} (0x{target:X})")
    end = entries[pos] if pos < len(entries) else document.header.sysdesc_offset
    for ins in document.instructions:
        if ins.offset < target:
            continue
        if ins.offset >= end:
            break
        if ins.opcode == 14:  # translated string trampolines are allowed in active HCB
            continue
        if active[ins.offset:ins.offset + ins.size] != ins.raw:
            raise ValueError(
                f"原作函数 {label} (0x{target:X}) 在 0x{ins.offset:X} 处与 clean 控制流不一致"
            )


def _verify_linear_control_flow(
    document: Any,
    *,
    track_start: int,
    track_end: int,
    protected_start: int,
    protected_end: int,
) -> set[int]:
    """Reject branches inside the tracked span or external jumps into the edited span."""
    control_targets: set[int] = set()
    jump_targets: set[int] = set()
    for ins in document.instructions:
        if ins.mnemonic in ("jmp", "jz"):
            target = ins.operands["target"]
            control_targets.add(target)
            jump_targets.add(target)
        elif ins.mnemonic == "call":
            jump_targets.add(ins.operands["target"])
            control_targets.add(ins.operands["target"])
        elif ins.address_role == "thread_start_function_pointer":
            control_targets.add(ins.operands["value"])
        if track_start <= ins.offset < track_end and ins.mnemonic in _CONTROL_FLOW_OPCODES:
            raise ValueError(
                f"原作控制流在 0x{ins.offset:X} 含分支或提前返回 ({ins.mnemonic})，拒绝跨分支隐藏立绘"
            )
    for target in control_targets:
        if protected_start < target < protected_end:
            raise ValueError(
                f"存在外部跳转直接进入隐藏/恢复选段内部 (0x{target:X})，拒绝跨分支修改"
            )
    return jump_targets


def _build_function_index(document: Any) -> tuple[list[int], dict[int, tuple[set[int], set[int]]]]:
    """Index direct callees and written globals per init_stack function."""
    entries: list[int] = []
    callees: dict[int, set[int]] = {}
    written_globals: dict[int, set[int]] = {}
    current: int | None = None
    for ins in document.instructions:
        if ins.opcode == 1:
            current = ins.offset
            entries.append(current)
            callees[current] = set()
            written_globals[current] = set()
        elif current is not None:
            if ins.mnemonic == "call":
                callees[current].add(ins.operands["target"])
            elif ins.mnemonic == "pop_global":
                written_globals[current].add(ins.operands["value"])
    return entries, {
        entry: (callees[entry], written_globals[entry]) for entry in entries
    }


def _verify_unclassified_calls(
    document: Any,
    rows: dict[int, dict[str, Any]],
    *,
    end_check_line: int,
    actor: int,
) -> None:
    """Fail closed if any unclassified call can mutate portrait state or actor globals."""
    _, fn_index = _build_function_index(document)
    protected_globals = frozenset((328 + actor, 727 + actor, 889))
    reach_cache: dict[int, tuple[bool, bool, str]] = {}

    def check_target(root_target: int) -> tuple[bool, bool, str]:
        """Return (safe, reaches_commit, reason)."""
        if root_target in reach_cache:
            return reach_cache[root_target]
        if root_target in _SENSITIVE_PORTRAIT_TARGETS:
            result = (False, False, f"直接调用未建模立绘函数 0x{root_target:X}")
            reach_cache[root_target] = result
            return result
        if root_target == COMMIT_PORTRAIT_TARGET:
            result = (True, True, "")
            reach_cache[root_target] = result
            return result
        if root_target not in fn_index:
            result = (False, False, f"未知目标函数入口 0x{root_target:X}")
            reach_cache[root_target] = result
            return result
        visited: set[int] = set()
        stack = [root_target]
        reaches_commit = False
        while stack:
            node = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            if node == COMMIT_PORTRAIT_TARGET:
                # 4483 itself only commits already-pending portrait registrations.
                reaches_commit = True
                continue
            if node in _SENSITIVE_PORTRAIT_TARGETS:
                result = (False, reaches_commit, f"间接调用立绘状态函数 0x{node:X}")
                reach_cache[root_target] = result
                return result
            entry = fn_index.get(node)
            if entry is None:
                result = (False, reaches_commit, f"调用链包含未知函数入口 0x{node:X}")
                reach_cache[root_target] = result
                return result
            direct_callees, direct_globals = entry
            bad_globals = direct_globals & protected_globals
            if bad_globals:
                result = (
                    False,
                    reaches_commit,
                    f"调用链修改受保护立绘全局变量 {sorted(bad_globals)}",
                )
                reach_cache[root_target] = result
                return result
            for nxt in direct_callees:
                if nxt not in visited:
                    stack.append(nxt)
        result = (True, reaches_commit, "")
        reach_cache[root_target] = result
        return result

    actor_live = False
    for line in range(SCENE_START_LINE, end_check_line + 1):
        pending_count = 0
        pending_actor = None
        for call in rows[line]["functions"]["source_ref"]["calls"]:
            kind = call.get("event_kind")
            if kind == "background" or kind in ("portrait_apply", "speaker"):
                if kind == "background":
                    actor_live = False
                elif pending_actor is not None:
                    actor_live = pending_actor
                pending_actor = None
                pending_count = 0
                continue
            if kind in ("portrait_show", "portrait_hide"):
                owner = call["native_identity"][0] if kind == "portrait_show" else call["native_actor"]
                if owner == actor:
                    pending_actor = kind == "portrait_show"
                pending_count += 1
                continue
            if kind is not None:
                continue
            target = call["target"]
            # These resets and transitions can clear portraits. At the opening
            # and after the background clears there is no live pose to lose.
            if not actor_live and not pending_count and target in (0xD10C, 0x57F42, 0x1167):
                continue
            if target in _SAFE_UNCLASSIFIED_TARGETS:
                continue
            if target == PORTRAIT_MOVE_TARGET:
                args = call.get("literal_arguments", [])
                if (
                    len(args) == 9
                    and type(args[0]) is int
                    and args[0] in SUPPORTED_ACTORS
                    and args[0] != actor
                ):
                    continue
                raise ValueError(
                    f"第 {line} 句 0x{call['offset']:X} 含目标角色的原生位移调用(4485)，无法静态可靠恢复"
                )
            ok, reaches_commit, reason = check_target(target)
            if not ok:
                raise ValueError(
                    f"第 {line} 句未建模调用 0x{call['offset']:X} -> 0x{target:X} 存在立绘副作用：{reason}"
                )
            if reaches_commit and pending_count > 0:
                raise ValueError(
                    f"第 {line} 句未建模调用 0x{call['offset']:X} -> 0x{target:X} 在待提交立绘期间隐式触发 4483 提交"
                )


def _advance_portrait_show(
    call: dict[str, Any],
    previous: _ActorNativeState | None,
    bubble: int,
    wrappers: dict[int, tuple[tuple[int, int, int, int], bytes, Any]],
    active: bytes,
) -> tuple[_ActorNativeState, str]:
    target = call["target"]
    wrapper_info = wrappers.get(target)
    if wrapper_info is None:
        raise ValueError(f"立绘包装 0x{target:X} 未通过严格的16指令原作签名校验")
    identity, raw, _ = wrapper_info
    if active[target:target + len(raw)] != raw:
        raise ValueError(f"立绘包装 0x{target:X} 在 active 与 clean 中字节不一致")
    if list(identity) != call.get("native_identity"):
        raise ValueError(f"立绘包装 0x{target:X} 的原生身份四元组不一致")
    actor_id = identity[0]
    if actor_id not in SUPPORTED_ACTORS:
        raise ValueError(f"不支持的原作立绘角色编号：{actor_id}")

    components = _portrait_components(identity, bubble)
    args = call.get("literal_arguments", [])
    if len(args) != 9:
        raise ValueError(f"立绘包装 0x{target:X} 参数数量不是9")
    if any(value is not None and not _is_finite_number(value) for value in args):
        raise ValueError(f"立绘调用 0x{call['offset']:X} 含非数字运行参数")
    if args[6] not in (None, 0) or args[7] not in (None, 0) or args[8] is not None:
        raise ValueError(
            f"立绘调用 0x{call['offset']:X} 含未验证的旋转/层/自定义alpha参数，拒绝猜测"
        )

    requested_form = args[0]
    if requested_form is None:
        if previous is None:
            raise ValueError(f"立绘调用 0x{call['offset']:X} 缺少可继承的尺寸(form)状态")
        form = previous.form
    elif type(requested_form) is int and requested_form in _FORM_SUFFIX:
        form = requested_form
    else:
        raise ValueError(f"立绘调用 0x{call['offset']:X} 的尺寸参数 {requested_form!r} 未验证")

    body_name = components["base_resource"] + ("" if bubble else _FORM_SUFFIX[form])

    requested_pos = args[1]
    if requested_pos is None:
        if previous is None:
            raise ValueError(f"立绘调用 0x{call['offset']:X} 缺少可继承的位置(position)状态")
        position = previous.position_code
    elif type(requested_pos) is int and requested_pos in _POSITION_X:
        position = requested_pos
    else:
        raise ValueError(f"立绘调用 0x{call['offset']:X} 的位置参数 {requested_pos!r} 未验证")

    change = (
        "show"
        if previous is None
        else ("expression-only" if previous.body_name == body_name else "replace")
    )
    if change == "expression-only":
        if any(value is not None for value in args):
            raise ValueError(
                f"立绘同资源快路径 0x{call['offset']:X} 含额外运行参数，超出已验证边界"
            )
        return (
            _ActorNativeState(
                actor=actor_id,
                wrapper_target=target,
                identity=identity,
                body_name=body_name,
                bubble_mode=previous.bubble_mode,
                form=previous.form,
                position_code=previous.position_code,
                native_xy=previous.native_xy,
                reference_z=previous.reference_z,
                rotation=previous.rotation,
                layer=previous.layer,
                alpha=previous.alpha,
            ),
            change,
        )

    if previous is not None:
        if requested_pos is not None and position != previous.position_code and args[4] is None:
            raise ValueError(
                f"立绘替换 0x{call['offset']:X} 更改位置槽且 X 偏移为 Nil，坐标继承语义有歧义"
            )
        if requested_form is not None and form != previous.form and args[5] is None:
            raise ValueError(
                f"立绘替换 0x{call['offset']:X} 更改尺寸槽且 Y 偏移为 Nil，坐标继承语义有歧义"
            )

    base_x = _POSITION_X[position]
    base_y = 260 if form == 0 else 340
    native_x = (
        previous.native_xy[0]
        if previous is not None and args[4] is None
        else _compact_number(base_x + (args[4] or 0))
    )
    native_y = (
        previous.native_xy[1]
        if previous is not None and args[5] is None
        else _compact_number(base_y + (args[5] or 0))
    )
    reference_z = (
        _compact_number(args[3])
        if args[3] is not None
        else (previous.reference_z if previous is not None else 1200)
    )
    rotation = args[6] if args[6] is not None else (previous.rotation if previous else None)
    layer = args[7] if args[7] is not None else (previous.layer if previous else None)
    return (
        _ActorNativeState(
            actor=actor_id,
            wrapper_target=target,
            identity=identity,
            body_name=body_name,
            bubble_mode=bubble,
            form=form,
            position_code=position,
            native_xy=(native_x, native_y),
            reference_z=reference_z,
            rotation=rotation,
            layer=layer,
            alpha=None,
        ),
        change,
    )


def _trace_scene_states(
    rows: dict[int, dict[str, Any]],
    wrappers: dict[int, tuple[tuple[int, int, int, int], bytes, Any]],
    active: bytes,
    *,
    end_check_line: int,
    actor: int,
) -> dict[int, _LineTrace]:
    """Reconstruct exact native portrait presence/state across lines 158..end_check_line."""
    live: dict[int, _ActorNativeState] = {}
    pending_shows: dict[int, _ActorNativeState] = {}
    pending_hides: set[int] = set()
    pending_bubble: tuple[int, dict[str, Any]] | None = None
    traces: dict[int, _LineTrace] = {}

    for line in range(SCENE_START_LINE, end_check_line + 1):
        calls = rows[line]["functions"]["source_ref"]["calls"]
        if not calls:
            raise ValueError(f"第 {line} 句缺少原生调用信息")
        first_boundary = next(
            (
                c
                for c in calls
                if c.get("event_kind") == "background"
                or COMMIT_PORTRAIT_TARGET in c.get("commit_chain", [])
            ),
            None,
        )
        if first_boundary is None:
            raise ValueError(f"第 {line} 句缺少原生提交或清场边界")

        actor_state_before = live.get(actor)
        actor_suppressions: list[tuple[dict[str, Any], int]] = []
        pre_boundary_shows: list[
            tuple[dict[str, Any], dict[str, Any] | None, _ActorNativeState, Any]
        ] = []
        pre_boundary_hides: list[dict[str, Any]] = []
        actor_had_show = False

        for call in calls:
            kind = call.get("event_kind")
            target = call["target"]
            before_boundary = call["offset"] < first_boundary["offset"]

            if kind == "background":
                if pending_bubble is not None:
                    raise ValueError(f"第 {line} 句背景清场前存在未消费的吹出设置")
                if target not in _BACKGROUND_CLEAR_CALLS:
                    raise ValueError(f"第 {line} 句背景包装 0x{target:X} 清场语义未闭合")
                live.clear()
                pending_shows.clear()
                pending_hides.clear()
            elif kind == "portrait_bubble":
                if pending_bubble is not None:
                    raise ValueError(f"第 {line} 句存在连续未消费的吹出设置")
                pending_bubble = (call["bubble_mode"], call)
            elif kind == "portrait_show":
                show_actor = call.get("native_identity", [None])[0]
                if show_actor not in SUPPORTED_ACTORS:
                    raise ValueError(f"第 {line} 句立绘展示引用未验证角色 {show_actor!r}")
                if show_actor in pending_shows or show_actor in pending_hides:
                    raise ValueError(f"第 {line} 句角色 {show_actor} 在提交前重复 show/hide")
                bubble_mode = pending_bubble[0] if pending_bubble is not None else 0
                bubble_call = pending_bubble[1] if pending_bubble is not None else None
                pending_bubble = None

                new_state, change = _advance_portrait_show(
                    call, live.get(show_actor), bubble_mode, wrappers, active
                )
                if change == "expression-only":
                    live[show_actor] = new_state
                else:
                    pending_shows[show_actor] = new_state

                if show_actor == actor:
                    actor_had_show = True
                    if bubble_call is not None:
                        actor_suppressions.append((bubble_call, 1))
                    actor_suppressions.append((call, 9))
                    if before_boundary:
                        raw_entry_mode = call["literal_arguments"][2]
                        pre_boundary_shows.append((call, bubble_call, new_state, raw_entry_mode))
            elif kind == "portrait_hide":
                if pending_bubble is not None:
                    raise ValueError(f"第 {line} 句隐藏注册前存在未消费的吹出设置")
                if call.get("semantic_status") != "verified-pending-hide-registration":
                    raise ValueError(f"第 {line} 句立绘隐藏参数未闭合")
                hide_actor = call["native_actor"]
                if hide_actor not in SUPPORTED_ACTORS:
                    raise ValueError(f"第 {line} 句立绘隐藏引用未验证角色 {hide_actor!r}")
                if hide_actor in pending_shows or hide_actor in pending_hides:
                    raise ValueError(f"第 {line} 句角色 {hide_actor} 在提交前重复 show/hide")
                pending_hides.add(hide_actor)
                if hide_actor == actor:
                    actor_suppressions.append((call, 2))
                    if before_boundary:
                        pre_boundary_hides.append(call)
            elif kind in ("portrait_apply", "speaker"):
                if pending_bubble is not None:
                    raise ValueError(f"第 {line} 句提交前存在未消费的吹出设置")
                if not call.get("commit_chain") or call["commit_chain"][-1] != COMMIT_PORTRAIT_TARGET:
                    raise ValueError(f"第 {line} 句提交链未闭合到 0x{COMMIT_PORTRAIT_TARGET:X}")
                for hide_actor in list(pending_hides):
                    live.pop(hide_actor, None)
                pending_hides.clear()
                for show_actor, state in pending_shows.items():
                    live[show_actor] = state
                pending_shows.clear()
            elif kind in ("v3d_set", "v3d_move", "camera_prepare", None):
                pass
            else:
                raise ValueError(f"第 {line} 句包含未支持的调用语义类型：{kind}")

        if pending_shows or pending_hides or pending_bubble is not None:
            raise ValueError(f"第 {line} 句结束前仍有未提交的立绘或吹出状态")

        actor_state_after = live.get(actor)
        traces[line] = _LineTrace(
            line=line,
            actor_state_before=actor_state_before,
            actor_state_after=actor_state_after,
            actor_present_on_line=(actor_state_after is not None or actor_had_show),
            actor_suppressions=actor_suppressions,
            first_boundary=first_boundary,
            pre_boundary_shows=pre_boundary_shows,
            pre_boundary_hides=pre_boundary_hides,
        )

    return traces


def _materialize_restore_arguments(
    state: _ActorNativeState,
    *,
    entry_mode: Any = 0,
) -> list[Any]:
    base_x = _POSITION_X[state.position_code]
    base_y = 260 if state.form == 0 else 340
    x_offset = _compact_number(state.native_xy[0] - base_x)
    y_offset = _compact_number(state.native_xy[1] - base_y)
    # Explicit alpha=255 overrides any zeroed global[727 + actor] left by clear_actor.
    alpha = 255 if state.alpha is None else state.alpha
    resolved_entry = 0 if entry_mode is None else _compact_number(entry_mode)
    return [
        state.form,
        state.position_code,
        resolved_entry,
        state.reference_z,
        x_offset,
        y_offset,
        state.rotation,
        state.layer,
        alpha,
    ]


def _retire_actor_now(helpers: NativeHelpers, actor: int) -> int:
    """Emit an idempotent helper that retires ``actor`` immediately if registered."""
    key = ("original-portrait-range-retire-now", actor)
    if key in helpers.cache:
        return helpers.cache[key]
    clear = helpers.clear_actor(actor)
    fragment = Fragment(len(helpers.candidate))
    # global[328 + actor] is 0/1 while registered and Nil after retirement.
    fragment.add(bytes((1, 0, 0)) + global_get(328 + actor) + b"\x08\x23")
    fragment.branch(7, "done")
    fragment.add(_call(clear))
    fragment.add(_arguments([1, None, None]) + _call(COMMIT_PORTRAIT_TARGET))
    fragment.label("done")
    fragment.add(b"\x04")
    return helpers.append(key, fragment.finish())


def build_hidden_portrait(
    active: bytes,
    clean: bytes,
    *,
    start_line: int,
    end_line: int,
    actor: int,
) -> bytes:
    """Compile an HCB that hides ``actor`` over ``[start_line, end_line]`` inclusive.

    Only the selected actor disappears during ``[start_line, end_line]``.
    Dialogue, voice/audio, background, and other actors proceed unchanged.
    Expression/body/bubble updates to ``actor`` inside the range are suppressed
    so the portrait cannot reappear; after ``end_line``, the actor is restored
    to the exact original native state (presence, expression/body/bubble,
    position, Z) at that moment, or left hidden if it had already exited.
    """
    _validate_inputs(active, clean, start_line, end_line, actor)

    # Full native ABI, signature, and scene-extraction gates.
    all_rows = _extract_scene(active, clean)
    document, active_doc, _ = _cached_source_pair(clean, active)
    rows = {
        row["number"]: row
        for row in all_rows
        if SCENE_START_LINE <= row["number"] <= SCENE_END_LINE
    }
    if len(rows) != SCENE_END_LINE - SCENE_START_LINE + 1:
        raise ValueError("原作第 158～210 句索引不完整")

    if document.warnings:
        raise ValueError("clean HCB 解析存在未知或截断指令，拒绝编译")
    for target, label in (
        (CLEAR_PORTRAIT_TARGET, "function_4479_"),
        (COMMIT_PORTRAIT_TARGET, "function_4483_"),
        (BUBBLE_TARGET, "function_4496_"),
    ):
        _verify_function_non_string_bytes_identical(document, clean, active, target, label)

    wrappers = _verified_wrappers(clean)

    # Trace up to end_line first to know whether restoration inspects end_line + 1.
    initial_traces = _trace_scene_states(
        rows, wrappers, active, end_check_line=end_line, actor=actor
    )
    if not any(initial_traces[ln].actor_present_on_line for ln in range(start_line, end_line + 1)):
        raise ValueError(
            f"第 {start_line}～{end_line} 句内角色 {actor} 全程不在场，无可隐藏立绘"
        )

    end_state = initial_traces[end_line].actor_state_after
    needs_next_line = end_state is not None
    if needs_next_line and end_line >= SCENE_END_LINE:
        raise ValueError(
            f"结束句为已验证范围末端第 {SCENE_END_LINE} 句且角色 {actor} 仍在场，"
            "无法确认下一句是否存在清场或分支，拒绝猜测恢复"
        )

    check_line = end_line + 1 if needs_next_line else end_line
    traces = (
        _trace_scene_states(rows, wrappers, active, end_check_line=check_line, actor=actor)
        if needs_next_line
        else initial_traces
    )

    track_start = rows[SCENE_START_LINE]["source"]["start_offset"]
    track_end = rows[check_line]["source"]["end_offset"]
    protected_start = rows[start_line]["source"]["start_offset"]
    protected_end = (
        traces[end_line + 1].first_boundary["offset"] + 5
        if needs_next_line
        else rows[end_line]["source"]["end_offset"]
    )
    jump_targets = _verify_linear_control_flow(
        document,
        track_start=track_start,
        track_end=track_end,
        protected_start=protected_start,
        protected_end=protected_end,
    )
    _verify_unclassified_calls(document, rows, end_check_line=check_line, actor=actor)

    candidate = bytearray(active)
    helpers = NativeHelpers(candidate, clean, active, document)
    windows: dict[int, tuple[bytes, bytes]] = {}

    def stage_patch(offset: int, replacement: bytes) -> None:
        if len(replacement) != 5:
            raise ValueError("原生挂接补丁必须是 5 字节指令")
        if not 0 <= offset <= len(active) - 5:
            raise ValueError(f"挂接位移 0x{offset:X} 越界")
        original = active[offset:offset + 5]
        if original[0] != 2 or original != clean[offset:offset + 5]:
            raise ValueError(f"挂接点 0x{offset:X} 不是未改动的原作 5 字节 CALL")
        if any(offset < target < offset + 5 for target in jump_targets):
            raise ValueError(f"挂接点 0x{offset:X} 内部存在跳转目标，拒绝覆盖")
        if offset in windows or any(abs(offset - existing) < 5 for existing in windows):
            raise ValueError(f"挂接点 0x{offset:X} 与既有补丁窗口冲突")
        windows[offset] = (original, replacement)

    def verified_arity(call: dict[str, Any], expected_arity: int) -> int:
        ins = helpers.instructions.get(call["target"])
        if ins is None or ins.mnemonic != "init_stack":
            raise ValueError(f"调用目标 0x{call['target']:X} 缺少 init_stack 入口")
        actual = ins.operands.get("args")
        if actual != expected_arity:
            raise ValueError(
                f"调用目标 0x{call['target']:X} 参数个数不符：期望 {expected_arity}，实际 {actual}"
            )
        return actual

    # Collect every suppressed actor call inside [start_line, end_line].
    suppressed: dict[int, tuple[dict[str, Any], int]] = {}
    for line in range(start_line, end_line + 1):
        for call, expected_arity in traces[line].actor_suppressions:
            arity = verified_arity(call, expected_arity)
            suppressed[call["offset"]] = (call, arity)

    # Hook start_line's very first call to retire actor cleanly before any
    # other actor registers or commits on start_line.
    start_first_call = rows[start_line]["functions"]["source_ref"]["calls"][0]
    start_offset = start_first_call["offset"]
    retire_helper = _retire_actor_now(helpers, actor)
    if start_offset in suppressed:
        _, arity = suppressed.pop(start_offset)
        noop_target = helpers.noop(arity)
        body = (
            _call(noop_target)
            + _call(retire_helper)
            + b"\x06"
            + struct.pack("<I", start_offset + 5)
        )
    else:
        body = (
            _call(retire_helper)
            + active[start_offset:start_offset + 5]
            + b"\x06"
            + struct.pack("<I", start_offset + 5)
        )
    trampoline_start = len(candidate)
    candidate.extend(body)
    stage_patch(start_offset, b"\x06" + struct.pack("<I", trampoline_start))

    # Suppress all remaining actor show/bubble/hide calls in [start_line, end_line].
    for offset in sorted(suppressed):
        _, arity = suppressed[offset]
        stage_patch(offset, _call(helpers.noop(arity)))

    # Restore actor on end_line + 1 if and only if the original script keeps
    # actor on stage at the end of end_line and end_line + 1 does not clear/hide it.
    if needs_next_line:
        assert end_state is not None
        next_trace = traces[end_line + 1]
        boundary = next_trace.first_boundary
        if boundary.get("event_kind") == "background":
            if next_trace.pre_boundary_shows or next_trace.pre_boundary_hides:
                raise ValueError(
                    f"第 {end_line + 1} 句在背景清场前存在角色 {actor} 的立绘动作，恢复边界有歧义"
                )
            # Background clear retires every actor; keeping actor retired avoids a flash.
        else:
            if next_trace.pre_boundary_shows and next_trace.pre_boundary_hides:
                raise ValueError(
                    f"第 {end_line + 1} 句首次提交前同时存在角色 {actor} 的出场与退场，拒绝猜测"
                )
            if next_trace.pre_boundary_hides:
                # Actor is already retired; suppress the redundant pending hide.
                for hide_call in next_trace.pre_boundary_hides:
                    arity = verified_arity(hide_call, 2)
                    stage_patch(hide_call["offset"], _call(helpers.noop(arity)))
            else:
                if next_trace.pre_boundary_shows:
                    restore_state = next_trace.pre_boundary_shows[-1][2]
                    restore_entry_mode = next_trace.pre_boundary_shows[-1][3]
                    for show_call, bubble_call, _, _ in next_trace.pre_boundary_shows:
                        if bubble_call is not None:
                            b_arity = verified_arity(bubble_call, 1)
                            stage_patch(bubble_call["offset"], _call(helpers.noop(b_arity)))
                        s_arity = verified_arity(show_call, 9)
                        stage_patch(show_call["offset"], _call(helpers.noop(s_arity)))
                else:
                    restore_state = end_state
                    restore_entry_mode = 0

                restore_args = _materialize_restore_arguments(
                    restore_state, entry_mode=restore_entry_mode
                )
                boundary_offset = boundary["offset"]
                restore_body = (
                    _arguments([restore_state.bubble_mode])
                    + _call(BUBBLE_TARGET)
                    + _arguments(restore_args)
                    + _call(restore_state.wrapper_target)
                    + active[boundary_offset:boundary_offset + 5]
                    + b"\x06"
                    + struct.pack("<I", boundary_offset + 5)
                )
                restore_start = len(candidate)
                candidate.extend(restore_body)
                stage_patch(boundary_offset, b"\x06" + struct.pack("<I", restore_start))

    # Apply all staged 5-byte patches and verify strict preservation invariants.
    for offset, (_, replacement) in windows.items():
        candidate[offset:offset + 5] = replacement

    restored_prefix = bytearray(candidate[:len(active)])
    for offset, (original, _) in windows.items():
        restored_prefix[offset:offset + 5] = original
    if bytes(restored_prefix) != active:
        raise ValueError("白名单挂接窗口之外的原作字节发生变化")

    descriptor = struct.unpack_from("<I", active)[0]
    header_end = len(active) - len(active_doc.header.trailing)
    if (
        candidate[:4] != active[:4]
        or candidate[descriptor:header_end] != active[descriptor:header_end]
    ):
        raise ValueError("原作入口描述区或系统头发生变化")

    result = bytes(candidate)
    if result == active:
        raise ValueError("未产生有效的立绘隐藏修改")
    return result


__all__ = [
    "SUPPORTED_ACTORS",
    "SUPPORTED_LINE_RANGE",
    "build_hidden_portrait",
]

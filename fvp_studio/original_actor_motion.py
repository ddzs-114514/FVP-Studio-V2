"""Bytecode discovery, decoding, projection, and reversible write-back for Sakura actor portrait motion.

Discovers the 9-argument actor motion routine (e.g. Sakura 0x68C85) strictly from
its bytecode structure (MotionMove / MotionMoveZ / MotionMoveR wrappers, per-actor
prim & global coordinate dispatch table, and default timing/curve fallbacks) rather
than hardcoding script addresses or line numbers.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

STUDIO_STAGE_W = 1280
STUDIO_STAGE_H = 720
STUDIO_BASE_DEPTH = 1000
STUDIO_CAM_DIST = 200
STUDIO_DEPTH_MIN = 500
STUDIO_DEPTH_MAX = 2400
ACTOR_MOTION_DUR_MIN = 1
ACTOR_MOTION_DUR_MAX = 6000
ACTOR_MOTION_DELTA_LIMIT = 4000
ACTOR_MOTION_COORD_LIMIT = 4000

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))
_DEFAULT_SIZE_Z_OFFSETS: dict[int, int] = {0: -400, -1: -500, 1: 0, 2: 400}
_DEFAULT_SIZE_RS_SCALES: dict[int, int] = {0: 600, -1: 500, 1: 1000, 2: 1400}


def _is_plain_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _changed(a: Mapping[str, Any], b: Mapping[str, Any], ignored: set[str]) -> set[str]:
    return {k for k in set(a) | set(b) if k not in ignored and a.get(k) != b.get(k)}


def _syscall_map(doc: Any) -> dict[int, str]:
    header = getattr(doc, "header", None)
    syscalls = getattr(header, "syscalls", ()) if header is not None else ()
    return {idx: sc.name for idx, sc in enumerate(syscalls)}


def _func_syscalls(func: Any, syscalls: Mapping[int, str]) -> set[str]:
    names: set[str] = set()
    for ins in func.instructions:
        if ins.mnemonic == "syscall":
            sid = ins.operands.get("id", ins.operands.get("index"))
            name = syscalls.get(sid)
            if name:
                names.add(name)
    return names


@dataclass(frozen=True)
class ActorMotionSpec:
    target: int
    args_count: int
    actor_ids: frozenset[int]
    default_dur_ms: int
    default_curve: int
    z_writeback_preserves_old: bool
    size_z_offsets: Mapping[int, int]
    size_rs_scales: Mapping[int, int]

    def prim_z_for(self, size_code: int, z_arg: int) -> int | None:
        offset = self.size_z_offsets.get(size_code)
        if offset is None:
            return None
        pz = z_arg + offset
        return pz if pz > 0 else None

    def z_arg_for_prim_z(self, size_code: int, prim_z: int) -> int | None:
        offset = self.size_z_offsets.get(size_code)
        if offset is None or prim_z <= 0:
            return None
        return prim_z - offset


@dataclass(frozen=True)
class DecodedActorMotion:
    who: int
    dx: int
    dy: int
    has_y: bool
    target_z: int | None
    target_r: int | None
    dur_ms: int
    curve: int
    wait: int
    hide_msg: int


def _discover_portrait_size_z_rules(
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
    portrait_dispatch_target: int,
) -> tuple[dict[int, int], dict[int, int]]:
    """Extract per-size_code PrimSetZ offset and PrimSetRS scale from PORTRAIT_DISPATCH."""
    z_offsets = dict(_DEFAULT_SIZE_Z_OFFSETS)
    rs_scales = dict(_DEFAULT_SIZE_RS_SCALES)
    func = by_start.get(portrait_dispatch_target)
    if func is None:
        return z_offsets, rs_scales

    ins = func.instructions
    n = len(ins)
    # Locate the final PrimSetZ / PrimSetRS dispatch block keyed by push_stack -11 (size_code).
    for idx in range(max(0, n - 1200), n - 6):
        cur = ins[idx]
        if cur.mnemonic != "push_stack" or cur.operands.get("value") != -11:
            continue
        if ins[idx + 1].mnemonic not in _INT_PUSHES:
            continue
        val = ins[idx + 1].operands.get("value")
        k = idx + 2
        if k < n and ins[k].mnemonic == "neg":
            val = -val
            k += 1
        if not (k + 1 < n and ins[k].mnemonic == "set_e" and ins[k + 1].mnemonic == "jz"):
            continue
        branch_end = ins[k + 1].operands["target"]
        has_prim_z = False
        z_delta = 0
        rs_val: int | None = None
        for m in range(k + 2, min(n, k + 45)):
            if ins[m].offset >= branch_end:
                break
            im = ins[m]
            if im.mnemonic == "syscall":
                sname = syscalls.get(im.operands.get("id", im.operands.get("index")))
                if sname == "PrimSetZ":
                    has_prim_z = True
                elif sname == "PrimSetRS" and rs_val is None:
                    # Check pattern: push_i16 1000; [push_i16 d; add/sub]; syscall PrimSetRS
                    if m >= 3 and ins[m - 1].mnemonic in ("add", "sub") and ins[m - 2].mnemonic in _INT_PUSHES and ins[m - 3].mnemonic in _INT_PUSHES:
                        base_rs = ins[m - 3].operands["value"]
                        delta_rs = ins[m - 2].operands["value"]
                        rs_val = base_rs + delta_rs if ins[m - 1].mnemonic == "add" else base_rs - delta_rs
                    elif m >= 1 and ins[m - 1].mnemonic in _INT_PUSHES:
                        rs_val = ins[m - 1].operands["value"]
            elif (
                not has_prim_z
                and im.mnemonic in ("add", "sub")
                and m >= 2
                and ins[m - 2].mnemonic == "push_stack"
                and ins[m - 2].operands.get("value") == 8
                and ins[m - 1].mnemonic in _INT_PUSHES
            ):
                d = ins[m - 1].operands["value"]
                z_delta = d if im.mnemonic == "add" else -d
        if has_prim_z:
            z_offsets[val] = z_delta
            if _is_plain_int(rs_val) and rs_val > 0:
                rs_scales[val] = rs_val
    return z_offsets, rs_scales


def discover_actor_motion(
    by_start: Mapping[int, Any],
    doc: Any,
    *,
    portrait_dispatch_target: int,
) -> ActorMotionSpec | None:
    """Discover the 9-arg portrait motion routine from HCB bytecode structure."""
    syscalls = _syscall_map(doc)
    move_xy_wrappers: set[int] = set()
    move_z_wrappers: set[int] = set()
    move_r_wrappers: set[int] = set()

    for f in by_start.values():
        sc = _func_syscalls(f, syscalls)
        if f.args == 10 and {"MotionMove", "MotionMoveTest"}.issubset(sc):
            move_xy_wrappers.add(f.start)
        elif f.args == 8 and {"MotionMoveZ", "MotionMoveZTest"}.issubset(sc):
            move_z_wrappers.add(f.start)
        elif f.args == 8 and {"MotionMoveR", "MotionMoveRTest"}.issubset(sc):
            move_r_wrappers.add(f.start)

    if not (move_xy_wrappers and move_z_wrappers and move_r_wrappers):
        return None

    candidate = None
    candidate_actors: frozenset[int] = frozenset()
    for f in by_start.values():
        if f.args != 9 or len(f.instructions) < 200:
            continue
        xy_calls = sum(1 for c in f.calls if c in move_xy_wrappers)
        z_calls = sum(1 for c in f.calls if c in move_z_wrappers)
        r_calls = sum(1 for c in f.calls if c in move_r_wrappers)
        if xy_calls < 4 or z_calls < 4 or r_calls < 4:
            continue
        # Verify actor dispatch table on arg0 (slot -10) loading prim0/prim1 (locals 0/1) + 4 globals.
        ins = f.instructions
        n = len(ins)
        actors: set[int] = set()
        for idx in range(n - 12):
            if (
                ins[idx].mnemonic == "push_stack"
                and ins[idx].operands.get("value") == -10
                and ins[idx + 1].mnemonic in _INT_PUSHES
                and ins[idx + 2].mnemonic == "set_e"
                and ins[idx + 3].mnemonic == "jz"
                and ins[idx + 4].mnemonic in _INT_PUSHES
                and ins[idx + 5].mnemonic == "pop_stack"
                and ins[idx + 5].operands.get("value") == 0
                and ins[idx + 6].mnemonic in _INT_PUSHES
                and ins[idx + 7].mnemonic == "pop_stack"
                and ins[idx + 7].operands.get("value") == 1
            ):
                who = ins[idx + 1].operands["value"]
                p0 = ins[idx + 4].operands["value"]
                p1 = ins[idx + 6].operands["value"]
                if _is_plain_int(who) and who > 0 and p1 == p0 + 1:
                    actors.add(who)
        if len(actors) >= 8 and len(actors) > len(candidate_actors):
            candidate = f
            candidate_actors = frozenset(actors)

    if candidate is None:
        return None

    ins = candidate.instructions
    n = len(ins)

    # Extract default_dur_ms (arg5 slot -5 -> local 6) and default_curve (arg6 slot -4 -> local 7).
    default_dur_ms = 500
    default_curve = 3
    for idx in range(min(n - 6, 40)):
        cur = ins[idx]
        if (
            cur.mnemonic == "push_stack"
            and cur.operands.get("value") in (-5, -4)
            and ins[idx + 1].mnemonic == "push_nil"
            and ins[idx + 2].mnemonic == "set_e"
            and ins[idx + 3].mnemonic == "jz"
            and ins[idx + 4].mnemonic in _INT_PUSHES
            and ins[idx + 5].mnemonic == "pop_stack"
        ):
            slot = cur.operands["value"]
            val = ins[idx + 4].operands["value"]
            dst = ins[idx + 5].operands.get("value")
            if slot == -5 and dst == 6 and _is_plain_int(val) and 1 <= val <= 6000:
                default_dur_ms = val
            elif slot == -4 and dst == 7 and _is_plain_int(val) and val in (2, 3):
                default_curve = val

    # Check whether the global write-back section writes local 4 (old Z) or local 10 (new Z) to g[z].
    z_write_sources: set[int] = set()
    for idx in range(1, n):
        if ins[idx].mnemonic == "pop_global" and ins[idx - 1].mnemonic == "push_stack":
            # In each 4-global writeback (x, y, z, r), the 3rd pop_global is z (preceded by local 4 or 10).
            src_slot = ins[idx - 1].operands.get("value")
            if src_slot in (4, 10):
                z_write_sources.add(src_slot)
    z_writeback_preserves_old = z_write_sources == {4}

    size_z_offsets, size_rs_scales = _discover_portrait_size_z_rules(
        by_start, syscalls, portrait_dispatch_target
    )

    return ActorMotionSpec(
        target=candidate.start,
        args_count=candidate.args,
        actor_ids=candidate_actors,
        default_dur_ms=default_dur_ms,
        default_curve=default_curve,
        z_writeback_preserves_old=z_writeback_preserves_old,
        size_z_offsets=size_z_offsets,
        size_rs_scales=size_rs_scales,
    )


def decode_actor_motion(
    spec: ActorMotionSpec,
    args: Sequence[Any],
    *,
    dynamic_args: Sequence[Any] | None = None,
) -> tuple[DecodedActorMotion | None, str | None]:
    """Validate and decode all 9 arguments of the actor portrait motion call."""
    if dynamic_args:
        return None, f"角色立绘运动（0x{spec.target:X}）含运行时动态参数，暂未转换"
    if len(args) != spec.args_count:
        return None, f"角色立绘运动（0x{spec.target:X}）参数数量异常（期望 {spec.args_count}，实际 {len(args)}）"

    who, raw_dx, raw_dy, raw_z, raw_r, raw_dur, raw_curve, raw_wait, raw_hide = args
    if not _is_plain_int(who) or who not in spec.actor_ids:
        return None, f"角色立绘运动（0x{spec.target:X}）目标角色编号 {who!r} 不在函数分发范围内"

    if raw_dx is not None and not _is_plain_int(raw_dx):
        return None, f"角色立绘运动（0x{spec.target:X}）X 位移参数 {raw_dx!r} 非整数"
    if raw_dy is not None and not _is_plain_int(raw_dy):
        return None, f"角色立绘运动（0x{spec.target:X}）Y 位移参数 {raw_dy!r} 非整数"
    dx = 0 if raw_dx is None else raw_dx
    dy = 0 if raw_dy is None else raw_dy
    if not (-ACTOR_MOTION_DELTA_LIMIT <= dx <= ACTOR_MOTION_DELTA_LIMIT and -ACTOR_MOTION_DELTA_LIMIT <= dy <= ACTOR_MOTION_DELTA_LIMIT):
        return None, f"角色立绘运动（0x{spec.target:X}）位移 ({dx}, {dy}) 超出安全范围"

    if raw_z is not None:
        if not _is_plain_int(raw_z) or raw_z <= 0:
            return None, f"角色立绘运动（0x{spec.target:X}）目标景深 Z={raw_z!r} 无效"
    target_z = raw_z

    if raw_r is not None:
        return None, f"角色立绘运动（0x{spec.target:X}）含旋转参数 R={raw_r!r}，暂未转换"

    dur_ms = spec.default_dur_ms if raw_dur is None else raw_dur
    if not _is_plain_int(dur_ms) or not (ACTOR_MOTION_DUR_MIN <= dur_ms <= ACTOR_MOTION_DUR_MAX):
        return None, f"角色立绘运动（0x{spec.target:X}）时长 {raw_dur!r}ms 超出支持范围 ({ACTOR_MOTION_DUR_MIN}~{ACTOR_MOTION_DUR_MAX}ms)"

    curve = spec.default_curve if raw_curve is None else raw_curve
    if not _is_plain_int(curve) or curve not in (2, 3):
        return None, f"角色立绘运动（0x{spec.target:X}）缓动曲线 {raw_curve!r} 超出 Studio 支持范围 (2/3)"

    wait = 0 if raw_wait is None else raw_wait
    if not _is_plain_int(wait) or wait != 0:
        return None, f"角色立绘运动（0x{spec.target:X}）含阻塞等待标志 wait={raw_wait!r}，暂未转换"

    hide_msg = 1 if raw_hide is None else raw_hide
    if not _is_plain_int(hide_msg) or hide_msg not in (0, 1):
        return None, f"角色立绘运动（0x{spec.target:X}）含未识别的对话框控制标志 {raw_hide!r}"

    return DecodedActorMotion(
        who=who,
        dx=dx,
        dy=dy,
        has_y=(raw_dy is not None and raw_dy != 0),
        target_z=target_z,
        target_r=None,
        dur_ms=dur_ms,
        curve=curve,
        wait=wait,
        hide_msg=hide_msg,
    ), None


def plan_actor_motion_actions(
    spec: ActorMotionSpec,
    decoded: DecodedActorMotion,
    *,
    anchor: tuple[float, float],
    slot_z: int,
    size_code: int,
    base_prim_z: int,
    cur_prim_z: int,
    call_offset: int,
) -> tuple[list[tuple[str, dict[str, Any], int, int, dict[str, Any]]] | None, tuple[float, float] | None, int | None, str | None]:
    """Convert a decoded 0x68C85 call into Studio normal character-track actions.

    Returns ``(specs, new_anchor, new_prim_z, err)`` where each item in ``specs`` is
    ``(action_type, params, dur_ms, curve, extra_meta)``.
    """
    if slot_z <= 400 or base_prim_z <= 0 or cur_prim_z <= 0:
        return None, None, None, f"角色 {decoded.who} 的立绘深度状态无效，无法换算画布坐标"

    scale0 = 600.0 / (slot_z - 400)
    emit_depth = decoded.target_z is not None

    z_studio: int | None = None
    eff_prim_z = decoded.target_z if decoded.target_z is not None else cur_prim_z
    if emit_depth:
        assert decoded.target_z is not None
        z_studio = round((STUDIO_BASE_DEPTH + STUDIO_CAM_DIST) * decoded.target_z / base_prim_z - STUDIO_CAM_DIST)
        if not (STUDIO_DEPTH_MIN <= z_studio <= STUDIO_DEPTH_MAX):
            return None, None, None, (
                f"角色 {decoded.who} 立绘景深目标 Z={decoded.target_z} 换算为 Studio 景深 {z_studio}，"
                f"超出支持范围 ({STUDIO_DEPTH_MIN}~{STUDIO_DEPTH_MAX})"
            )
        roundtrip_z = round(base_prim_z * (z_studio + STUDIO_CAM_DIST) / (STUDIO_BASE_DEPTH + STUDIO_CAM_DIST))
        if abs(roundtrip_z - decoded.target_z) > 1:
            return None, None, None, f"角色 {decoded.who} 立绘景深 Z={decoded.target_z} 无法精确反算"

    z_step_ratio = (cur_prim_z / eff_prim_z) if emit_depth else 1.0
    eff_scale = scale0 * (base_prim_z / eff_prim_z)
    proj_x0 = STUDIO_STAGE_W / 2 + (anchor[0] - STUDIO_STAGE_W / 2) * z_step_ratio
    proj_y0 = STUDIO_STAGE_H / 2 + (anchor[1] - STUDIO_STAGE_H / 2) * z_step_ratio
    x1 = proj_x0 + decoded.dx * eff_scale
    y1 = proj_y0 + decoded.dy * eff_scale

    if not (-ACTOR_MOTION_COORD_LIMIT <= x1 <= ACTOR_MOTION_COORD_LIMIT and -ACTOR_MOTION_COORD_LIMIT <= y1 <= ACTOR_MOTION_COORD_LIMIT):
        return None, None, None, f"角色 {decoded.who} 立绘运动目标坐标 ({x1:.1f}, {y1:.1f}) 超出安全范围"

    ref_meta: dict[str, Any] = {
        "startX": round(float(anchor[0]), 4),
        "startY": round(float(anchor[1]), 4),
        "scale": round(scale0, 8),
        "basePrimZ": int(base_prim_z),
        "curPrimZ": int(cur_prim_z),
    }
    if decoded.target_z is not None:
        ref_meta["origZ"] = int(decoded.target_z)

    extra = {
        "originalActorMotion": call_offset,
        "originalActorMotionRef": ref_meta,
    }

    planned: list[tuple[str, dict[str, Any], int, int, dict[str, Any]]] = []
    # Pure Z is already projected by Studio. Do not invent an XY target
    # which would compete with a simultaneous relative gesture.
    if decoded.dx or decoded.dy or not emit_depth:
        move_p = {"x": round(x1), "y": round(y1) if (decoded.has_y or emit_depth) else None}
        planned.append(("move", move_p, decoded.dur_ms, decoded.curve, dict(extra)))
    if emit_depth:
        assert z_studio is not None
        planned.append(("depth", {"z": z_studio}, decoded.dur_ms, decoded.curve, dict(extra)))

    new_anchor = (x1, y1)
    return planned, new_anchor, eff_prim_z, None


def invert_actor_motion_edits(
    call: dict[str, Any],
    group_pairs: Sequence[tuple[dict[str, Any], dict[str, Any]]],
) -> tuple[dict[str, Any], dict[int, Any]]:
    """Invert edits on one or more Studio actions bound to a single 0x68C85 call."""
    if call.get("dynamicArguments"):
        raise ValueError("这段角色立绘运动依赖运行时计算，不能用固定数值覆盖。")
    lit_args = call.get("literal_arguments") or ()
    if len(lit_args) != 9 or not group_pairs:
        raise ValueError("无法确认原作角色立绘运动的参数结构。")

    move_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
    depth_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
    ref_meta: dict[str, Any] | None = None
    shared_durs: set[int] = set()
    shared_curves: set[int] = set()
    orig_durs: set[int] = set()
    orig_curves: set[int] = set()

    for act, ref in group_pairs:
        typ = ref.get("type")
        if typ not in ("move", "depth"):
            raise ValueError(f"角色立绘运动不支持修改 {typ} 类型动作。")
        if _changed(act, ref, {"p", "dur", "curve"}):
            raise ValueError("请保留原作角色立绘运动的目标角色和类型。")
        dur = act.get("dur")
        if not _is_finite_num(dur) or not (ACTOR_MOTION_DUR_MIN <= round(dur) <= ACTOR_MOTION_DUR_MAX):
            raise ValueError(f"原作角色立绘运动时长须在 {ACTOR_MOTION_DUR_MIN} 到 {ACTOR_MOTION_DUR_MAX} 毫秒之间。")
        curve = act.get("curve")
        if not _is_plain_int(curve) or curve not in (2, 3):
            raise ValueError("原作角色立绘运动的缓动曲线仅支持 2（慢起步）或 3（慢收尾）。")
        shared_durs.add(round(dur))
        shared_curves.add(curve)
        orig_durs.add(round(ref["dur"]))
        orig_curves.add(ref["curve"])

        meta = ref.get("originalActorMotionRef")
        if not isinstance(meta, dict):
            raise ValueError("缺少原作角色立绘运动的反算基准元数据。")
        if ref_meta is None:
            ref_meta = meta

        q, before = act.get("p") or {}, ref.get("p") or {}
        if typ == "move":
            if move_pair is not None:
                raise ValueError("同一原作角色立绘运动存在重复的移动动作。")
            if _changed(q, before, {"x", "y"}) or "segments" in q:
                raise ValueError("角色立绘运动仅支持修改目标 X/Y、时长和缓动曲线。")
            if not _is_finite_num(q.get("x")) or (q.get("y") is not None and not _is_finite_num(q.get("y"))):
                raise ValueError("角色立绘运动的目标坐标无效。")
            move_pair = (act, ref)
        else:
            if depth_pair is not None:
                raise ValueError("同一原作角色立绘运动存在重复的景深动作。")
            if _changed(q, before, {"z"}) or not _is_finite_num(q.get("z")):
                raise ValueError("角色立绘运动景深仅支持修改目标 Z、时长和缓动曲线。")
            if not (STUDIO_DEPTH_MIN <= q["z"] <= STUDIO_DEPTH_MAX):
                raise ValueError(f"角色立绘运动目标景深 Z 须在 {STUDIO_DEPTH_MIN}～{STUDIO_DEPTH_MAX} 之间。")
            depth_pair = (act, ref)

    if len(shared_durs) != 1 or len(shared_curves) != 1:
        raise ValueError("原作同一立绘运动共用时长与缓动，请把这组动作设为相同的时长和曲线。")

    assert ref_meta is not None
    start_x = float(ref_meta["startX"])
    start_y = float(ref_meta["startY"])
    scale0 = float(ref_meta["scale"])
    base_prim_z = int(ref_meta["basePrimZ"])
    cur_prim_z = int(ref_meta["curPrimZ"])
    orig_z = ref_meta.get("origZ")
    if scale0 <= 0 or base_prim_z <= 0 or cur_prim_z <= 0:
        raise ValueError("原作角色立绘运动的反算比例无效。")

    values: dict[int, Any] = {}
    eff_target_z: int | None = int(orig_z) if orig_z is not None else None

    if depth_pair is not None:
        da, dref = depth_pair
        if da["p"]["z"] != dref["p"]["z"]:
            new_target_z = round(base_prim_z * (float(da["p"]["z"]) + STUDIO_CAM_DIST) / (STUDIO_BASE_DEPTH + STUDIO_CAM_DIST))
            if not (50 <= new_target_z <= 20000):
                raise ValueError(f"反算得到的原作景深 Z={new_target_z} 超出安全范围。")
            values[3] = new_target_z
            eff_target_z = new_target_z

    if move_pair is not None:
        ma, mref = move_pair
        q, before = ma["p"], mref["p"]
        z_step_ratio = (cur_prim_z / eff_target_z) if eff_target_z is not None else 1.0
        eff_scale = scale0 * (base_prim_z / (eff_target_z if eff_target_z is not None else cur_prim_z))
        proj_x0 = STUDIO_STAGE_W / 2 + (start_x - STUDIO_STAGE_W / 2) * z_step_ratio
        proj_y0 = STUDIO_STAGE_H / 2 + (start_y - STUDIO_STAGE_H / 2) * z_step_ratio
        if q["x"] != before["x"] or 3 in values:
            new_dx = round((float(q["x"]) - proj_x0) / eff_scale)
            if not (-ACTOR_MOTION_DELTA_LIMIT <= new_dx <= ACTOR_MOTION_DELTA_LIMIT):
                raise ValueError(f"反算得到的原作 X 位移 {new_dx} 超出安全范围。")
            values[1] = new_dx
        if q["y"] != before["y"] or 3 in values:
            if q["y"] is None:
                values[2] = None
            else:
                new_dy = round((float(q["y"]) - proj_y0) / eff_scale)
                if not (-ACTOR_MOTION_DELTA_LIMIT <= new_dy <= ACTOR_MOTION_DELTA_LIMIT):
                    raise ValueError(f"反算得到的原作 Y 位移 {new_dy} 超出安全范围。")
                values[2] = new_dy

    new_dur = next(iter(shared_durs))
    if len(orig_durs) == 1 and new_dur != next(iter(orig_durs)):
        values[5] = new_dur
    new_curve = next(iter(shared_curves))
    if len(orig_curves) == 1 and new_curve != next(iter(orig_curves)):
        values[6] = new_curve

    return call, values

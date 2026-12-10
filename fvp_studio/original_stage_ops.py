"""Cross-game bytecode discovery and conversion for FVP CG motion, eyecatch, and portrait commit."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .gui_graphics import ARCHIVES as _GRAPHIC_ARCHIVES

STUDIO_STAGE_W = 1280
STUDIO_STAGE_H = 720
CG_ARCHIVES: tuple[str, ...] = tuple(_GRAPHIC_ARCHIVES["cg"])

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))


def _is_int(value: Any) -> bool:
    return type(value) is int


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


def _extract_float_mul_pair(func: Any) -> tuple[float, float] | None:
    """Extract (x_mult, y_mult) from a float-scaling PrimSetXY/PrimSetOP/MotionMove helper."""
    floats: list[float] = []
    for i, ins in enumerate(func.instructions):
        if ins.mnemonic == "push_f32" and i + 1 < len(func.instructions) and func.instructions[i + 1].mnemonic == "mul":
            val = ins.operands.get("value")
            if isinstance(val, float):
                floats.append(round(val, 4))
    if len(floats) >= 2:
        return floats[0], floats[1]
    return None


def _extract_single_float_mul(func: Any) -> float | None:
    """Extract scalar multiplier from a 1-arg float scaling helper (e.g. Hoshi 0x4B766 * 0.75)."""
    if func.args != 1 or len(func.instructions) > 16:
        return None
    for i, ins in enumerate(func.instructions):
        if ins.mnemonic == "push_f32" and i + 1 < len(func.instructions) and func.instructions[i + 1].mnemonic == "mul":
            val = ins.operands.get("value")
            if isinstance(val, float):
                return round(val, 4)
    return None


# ---------------------------------------------------------------------------
# 1. CG Load & CG Local Motion discovery + generic framing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CgLoadSpec:
    dispatch_target: int
    wrappers: dict[int, str]
    prep_target: int | None
    commit_target: int | None
    rs_scale: int
    default_z: int
    stage_scale: float
    xy_mult: tuple[float, float]


@dataclass(frozen=True)
class CgMotionSpec:
    wrapper_target: int
    impl_target: int
    args_count: int
    default_dur_mode1: int
    default_dur_mode2: int
    default_curve: int
    rs_scale: int
    stage_scale: float
    xy_mult: tuple[float, float]
    arg0_mult: float


def discover_cg_load(
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    doc: Any,
) -> CgLoadSpec | None:
    """Discover the 10-arg CG dispatch and all 6-arg CG wrappers from bytecode."""
    syscalls = _syscall_map(doc)
    dispatch_func = None
    best_callers = 0
    caller_counts: dict[int, int] = {}
    for f in functions:
        if f.args == 6 and len(f.instructions) <= 32:
            for callee in f.calls:
                caller_counts[callee] = caller_counts.get(callee, 0) + 1

    for f in functions:
        if f.args != 10 or len(f.instructions) < 120:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"PrimSetZ", "PrimSetRS"}.issubset(sc):
            continue
        has_191 = any(
            ins.mnemonic == "push_i16" and ins.operands.get("value") == 191
            for ins in f.instructions
        )
        if not has_191:
            continue
        cnt = caller_counts.get(f.start, 0)
        if cnt > best_callers:
            best_callers = cnt
            dispatch_func = f

    if dispatch_func is None:
        return None

    # Extract RS scale (first PrimSetRS(191, r, 1000) in standard branch) and OP / XY scaling
    rs_scale: int | None = None
    op_x: int | None = None
    xy_mult = (1.0, 1.0)
    ins = dispatch_func.instructions
    for idx, cur in enumerate(ins):
        if cur.mnemonic == "syscall":
            sname = syscalls.get(cur.operands.get("id", cur.operands.get("index")))
            if sname == "PrimSetRS" and rs_scale is None and idx > 0 and ins[idx - 1].mnemonic in _INT_PUSHES:
                val = ins[idx - 1].operands.get("value")
                if _is_int(val) and 100 <= val <= 4000:
                    rs_scale = val
            elif sname == "PrimSetOP" and op_x is None and idx >= 2:
                # Look for PrimSetOP(191, op_x, op_y) in the normal (non-div) branch
                if ins[idx - 2].mnemonic in _INT_PUSHES and ins[idx - 1].mnemonic in _INT_PUSHES:
                    cand_x = ins[idx - 2].operands.get("value")
                    if _is_int(cand_x) and 640 <= cand_x <= 3840:
                        op_x = cand_x
        elif cur.mnemonic == "call":
            callee = by_start.get(cur.operands["target"])
            if callee is None:
                continue
            csc = _func_syscalls(callee, syscalls)
            if "PrimSetOP" in csc and op_x is None:
                pair = _extract_float_mul_pair(callee)
                if pair is not None and idx >= 2 and ins[idx - 2].mnemonic in _INT_PUSHES:
                    raw_x = ins[idx - 2].operands.get("value")
                    if _is_int(raw_x) and raw_x > 0:
                        op_x = round(raw_x * pair[0])
            elif "PrimSetXY" in csc:
                pair = _extract_float_mul_pair(callee)
                if pair is not None:
                    xy_mult = pair

    if rs_scale is None:
        rs_scale = 1000
    if op_x is None:
        op_x = STUDIO_STAGE_W
    stage_scale = STUDIO_STAGE_W / op_x if op_x > 0 else 1.0

    # Discover 6-arg CG wrappers calling dispatch_func
    wrappers: dict[int, str] = {}
    prep_counts: dict[int, int] = {}
    commit_counts: dict[int, int] = {}
    for f in functions:
        if f.args != 6 or dispatch_func.start not in f.calls or len(f.calls) != 3:
            continue
        strs = [i.text for i in f.instructions if i.mnemonic == "push_string" and i.text]
        if len(strs) != 1:
            continue
        if f.calls[1] != dispatch_func.start:
            continue
        wrappers[f.start] = strs[0]
        prep_counts[f.calls[0]] = prep_counts.get(f.calls[0], 0) + 1
        commit_counts[f.calls[2]] = commit_counts.get(f.calls[2], 0) + 1

    prep_target = max(prep_counts, key=prep_counts.get) if prep_counts else None
    commit_target = max(commit_counts, key=commit_counts.get) if commit_counts else None
    return CgLoadSpec(
        dispatch_target=dispatch_func.start,
        wrappers=wrappers,
        prep_target=prep_target,
        commit_target=commit_target,
        rs_scale=rs_scale,
        default_z=2000,
        stage_scale=stage_scale,
        xy_mult=xy_mult,
    )


def discover_cg_motion(
    by_start: Mapping[int, Any],
    doc: Any,
    cg_load: CgLoadSpec | None = None,
) -> CgMotionSpec | None:
    """Discover the 12-arg CG local motion wrapper and its motion-impl defaults from bytecode."""
    syscalls = _syscall_map(doc)
    move_z_wrappers: set[int] = set()
    move_r_wrappers: set[int] = set()
    move_xy_wrappers: dict[int, tuple[float, float]] = {}

    for f in by_start.values():
        sc = _func_syscalls(f, syscalls)
        if f.args == 8 and {"MotionMoveZ", "MotionMoveZTest"}.issubset(sc):
            move_z_wrappers.add(f.start)
        elif f.args == 8 and {"MotionMoveR", "MotionMoveRTest"}.issubset(sc):
            move_r_wrappers.add(f.start)
        elif f.args == 10 and "MotionMoveTest" in sc:
            if "MotionMove" in sc:
                move_xy_wrappers[f.start] = (1.0, 1.0)
            else:
                for callee_addr in f.calls:
                    cf = by_start.get(callee_addr)
                    if cf is not None and "MotionMove" in _func_syscalls(cf, syscalls):
                        pair = _extract_float_mul_pair(cf)
                        move_xy_wrappers[f.start] = pair or (1.0, 1.0)
                        break

    if not (move_z_wrappers and move_r_wrappers and move_xy_wrappers):
        return None

    # Find CG motion impl (args 12 or 13, calls Z/R/XY wrappers on plane 191)
    impl_func = None
    xy_mult = (1.0, 1.0)
    for f in by_start.values():
        if f.args not in (12, 13) or len(f.instructions) < 200:
            continue
        call_set = set(f.calls)
        if not (call_set & move_z_wrappers and call_set & move_r_wrappers and call_set & move_xy_wrappers.keys()):
            continue
        has_191 = any(
            ins.mnemonic == "push_i16" and ins.operands.get("value") == 191
            for ins in f.instructions
        )
        if has_191:
            impl_func = f
            xy_callee = next(c for c in f.calls if c in move_xy_wrappers)
            xy_mult = move_xy_wrappers[xy_callee]
            break

    if impl_func is None:
        return None

    # Extract default durations (arg4 slot = -(args - 3)) and default curve (arg5 slot = -(args - 4))
    dur_slot = -(impl_func.args + 1) + 4
    curve_slot = -(impl_func.args + 1) + 5
    default_durs: list[int] = []
    default_curve = 4
    ins = impl_func.instructions
    for idx, cur in enumerate(ins):
        if cur.mnemonic == "push_stack" and cur.operands.get("value") == dur_slot:
            if idx + 2 < len(ins) and ins[idx + 1].mnemonic == "push_nil" and ins[idx + 2].mnemonic == "set_e":
                # Collect push_i16 -> pop_stack dur_slot inside this nil-fallback block
                for k in range(idx + 3, min(len(ins), idx + 25)):
                    if ins[k].mnemonic == "pop_stack" and ins[k].operands.get("value") == dur_slot and k > 0:
                        val = ins[k - 1].operands.get("value") if ins[k - 1].mnemonic in _INT_PUSHES else None
                        if _is_int(val) and 100 <= val <= 5000:
                            default_durs.append(val)
                break
    for idx, cur in enumerate(ins):
        if cur.mnemonic == "push_stack" and cur.operands.get("value") == curve_slot:
            if idx + 4 < len(ins) and ins[idx + 1].mnemonic == "push_nil" and ins[idx + 2].mnemonic == "set_e":
                for k in range(idx + 3, min(len(ins), idx + 12)):
                    if ins[k].mnemonic == "pop_stack" and ins[k].operands.get("value") == curve_slot and k > 0:
                        val = ins[k - 1].operands.get("value") if ins[k - 1].mnemonic in _INT_PUSHES else None
                        if _is_int(val) and 1 <= val <= 5:
                            default_curve = val
                break

    # Branch order in bytecode: if mode==2 -> default_durs[0] else -> default_durs[1]
    if len(default_durs) >= 2:
        default_dur_mode2, default_dur_mode1 = default_durs[0], default_durs[1]
    elif len(default_durs) == 1:
        default_dur_mode1 = default_dur_mode2 = default_durs[0]
    else:
        default_dur_mode1, default_dur_mode2 = 900, 1100

    # Find the public 12-arg wrapper calling impl_func
    wrapper_func = None
    arg0_mult = 1.0
    for f in by_start.values():
        if f.args == 12 and impl_func.start in f.calls and len(f.instructions) <= 36:
            wrapper_func = f
            # Check if arg0 (-13) is transformed by a 1-arg float multiplier before calling impl
            fins = f.instructions
            for idx, cur in enumerate(fins):
                if cur.mnemonic == "push_stack" and cur.operands.get("value") == -13 and idx + 1 < len(fins):
                    if fins[idx + 1].mnemonic == "call":
                        helper = by_start.get(fins[idx + 1].operands["target"])
                        if helper is not None:
                            m = _extract_single_float_mul(helper)
                            if m is not None:
                                arg0_mult = m
                    break
            break

    if wrapper_func is None:
        return None

    return CgMotionSpec(
        wrapper_target=wrapper_func.start,
        impl_target=impl_func.start,
        args_count=wrapper_func.args,
        default_dur_mode1=default_dur_mode1,
        default_dur_mode2=default_dur_mode2,
        default_curve=default_curve,
        rs_scale=cg_load.rs_scale if cg_load is not None else 1000,
        stage_scale=cg_load.stage_scale if cg_load is not None else 1.0,
        xy_mult=xy_mult,
        arg0_mult=arg0_mult,
    )


def cg_frame(
    args: Sequence[Any],
    previous: tuple[int, int, int],
    *,
    motion: bool,
) -> tuple[tuple[int, int, int] | None, str | None]:
    """Validate and resolve native CG (x, y, z) frame for load (6 args) or motion (12 args).

    Returns ``(frame_or_None, error_reason_or_None)``.
    In CG motion impl (e.g. Sakura 0x519FC / Hoshi 0x53C62), both ``None`` and ``-1``
    preserve the previous coordinate on that axis; non-zero rotation or plane-190 /
    layer-filter flags are rejected explicitly rather than approximated.
    """
    if motion:
        if len(args) != 12:
            return None, f"CG 运动参数个数异常（期望 12，实际 {len(args)}）"
        rot = args[3]
        if rot not in (None, 0, -1):
            return None, f"CG 运动含旋转参数 r={rot!r}，Studio CG 构图暂不支持旋转"
        dur = args[4]
        if dur is not None and (not _is_int(dur) or dur <= 0):
            return None, f"CG 运动时长参数 {dur!r} 无效"
        curve = args[5]
        if curve not in (None, 2, 3, 4):
            return None, f"CG 运动曲线 {curve!r} 超出 Studio 支持范围 (2/3/4)"
        # args[6..10]: layer filter, msg-restore, wait, repeat, plane-190 switch
        if any(v is not None for v in args[6:11]):
            return None, f"CG 运动含未支持的控制参数 {list(args[6:11])!r}"
        # args[11]: 1 only suppresses hiding the message box, does not alter geometry
        if args[11] not in (None, 1):
            return None, f"CG 运动含未支持的附加标志 {args[11]!r}"
        xyz_raw = args[:3]
        frame = tuple(
            old if v in (None, -1) else v
            for v, old in zip(xyz_raw, previous)
        )
    else:
        if len(args) != 6:
            return None, f"CG 构图参数个数异常（期望 6，实际 {len(args)}）"
        if args[0] not in (0, None):
            return None, f"CG 加载开关参数 {args[0]!r} 暂未支持"
        if args[4] not in (None, 0):
            return None, f"CG 初始构图含旋转参数 r={args[4]!r}，Studio CG 构图暂不支持旋转"
        base = (0, 0, 2000) if args[0] == 0 else previous
        frame = tuple(old if v is None else v for v, old in zip(args[1:4], base))

    if not all(_is_int(v) for v in frame):
        return None, f"CG 构图坐标 {frame!r} 含非整数项"
    if not (200 <= frame[2] <= 20000):
        return None, f"CG 构图深度 z={frame[2]} 超出 Studio 缩放范围 (200~20000)"
    return (frame[0], frame[1], frame[2]), None


def cg_view(
    frame: tuple[int, int, int],
    *,
    rs_scale: int = 1000,
    stage_scale: float = 1.0,
    xy_mult: tuple[float, float] = (1.0, 1.0),
    arg0_mult: float = 1.0,
    motion: bool = False,
) -> dict[str, float]:
    """Project native CG (x, y, z) on plane 191 to Studio 1280x720 ``cgxf`` {x, y, s}.

    FVP places CG plane 191 at PrimSetRS(191, r, rs_scale=1000) with OP at the
    image center (2560x1440 for 1280x720 games, 3840x2160 for 1920x1080 games),
    so Z=2000 fits 100% of the stage (s = 200000 / z) and screen displacement
    scales by ``rs_scale / z`` (1000 / z) times any game-specific HD coordinate
    multiplier and Studio stage scale.
    """
    x, y, z = frame
    eff_x = int(x * arg0_mult) if (motion and arg0_mult != 1.0) else x
    px = int(eff_x * xy_mult[0]) if xy_mult[0] != 1.0 else eff_x
    py = int(y * xy_mult[1]) if xy_mult[1] != 1.0 else y
    proj = (rs_scale / z) * stage_scale
    return {
        "x": px * proj,
        "y": py * proj,
        "s": 200000 / z,
    }


def cg_motion_timing(
    spec: CgMotionSpec,
    args: Sequence[Any],
    *,
    cg_mode: int = 1,
) -> tuple[int, int]:
    """Return ``(dur_ms, curve)`` for a validated 12-arg CG motion call."""
    default_dur = spec.default_dur_mode2 if cg_mode == 2 else spec.default_dur_mode1
    dur = args[4] if _is_int(args[4]) and args[4] > 0 else default_dur
    curve = args[5] if _is_int(args[5]) else spec.default_curve
    return dur, curve


# ---------------------------------------------------------------------------
# 2. Portrait Commit (Batch Apply) discovery & resolution
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PortraitCommitSpec:
    wrapper_target: int
    impl_target: int
    wait_target: int | None
    args_count: int
    default_dur_ms: int
    default_expr_ms: int
    default_slide_px: int


def discover_portrait_commit(
    by_start: Mapping[int, Any],
    doc: Any,
) -> PortraitCommitSpec | None:
    """Discover the portrait batch-commit wrapper and its default timings from bytecode.

    Matches the shared FVP portrait commit engine (Sakura 0x60441 -> 0x60795 + 0x66CB2,
    Hoshi 0x61E37 -> 0x620E6): a large 3-arg impl that first checks >=16 pending-slot
    globals for nil (returning immediately as a no-op when none are queued), reads
    (dur, expr_dur, slide_dist), and drives MotionAlpha/MotionMoveZ/GraphLoad/PrimSetNull.
    """
    syscalls = _syscall_map(doc)
    impl_func = None
    for f in by_start.values():
        if f.args != 3 or len(f.instructions) < 2000:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"MotionAlpha", "MotionMoveZ", "GraphRGB", "PartsMotion", "PartsRGB"}.issubset(sc):
            continue
        # Verify the pending-queue nil guard: >=16 consecutive (push_global; push_nil; set_e; [and]) -> jz -> ret
        ins = f.instructions
        nil_chain = 0
        has_guard = False
        for idx in range(len(ins) - 3):
            if (
                ins[idx].mnemonic == "push_global"
                and ins[idx + 1].mnemonic == "push_nil"
                and ins[idx + 2].mnemonic == "set_e"
            ):
                nil_chain += 1
            elif ins[idx].mnemonic == "jz" and ins[idx + 1].mnemonic == "ret":
                if nil_chain >= 16:
                    has_guard = True
                    break
                nil_chain = 0
            elif ins[idx].mnemonic != "and":
                if ins[idx].mnemonic not in ("push_nil", "set_e"):
                    nil_chain = 0
        if has_guard:
            impl_func = f
            break

    if impl_func is None:
        return None

    # Extract default dur (-4), expr dur (-3), slide dist (-2) from impl_func header
    default_dur = 325
    default_expr = 200
    default_slide = 150
    ins = impl_func.instructions
    scan_limit = min(len(ins), 800)
    for idx in range(scan_limit - 5):
        if ins[idx].mnemonic != "push_stack" or ins[idx + 1].mnemonic != "push_nil" or ins[idx + 2].mnemonic != "set_e":
            continue
        slot = ins[idx].operands.get("value")
        if slot == -4 and ins[idx + 3].mnemonic == "jz":
            # Either push_i16 355; push_i8 30; sub -> 325, or single push_i16 N
            vals = [ins[k].operands.get("value") for k in range(idx + 4, min(scan_limit, idx + 8)) if ins[k].mnemonic in _INT_PUSHES]
            ops = [ins[k].mnemonic for k in range(idx + 4, min(scan_limit, idx + 8))]
            if len(vals) >= 2 and "sub" in ops and _is_int(vals[0]) and _is_int(vals[1]):
                default_dur = max(1, vals[0] - vals[1])
            elif len(vals) >= 1 and _is_int(vals[0]) and 50 <= vals[0] <= 2000:
                default_dur = vals[0]
        elif slot == -3 and ins[idx + 3].mnemonic == "jz":
            if idx + 4 < scan_limit and ins[idx + 4].mnemonic in _INT_PUSHES:
                val = ins[idx + 4].operands.get("value")
                if _is_int(val) and 1 <= val <= 2000:
                    default_expr = val
        elif slot == -2 and ins[idx + 3].mnemonic == "jz":
            if idx + 4 < scan_limit and ins[idx + 4].mnemonic in _INT_PUSHES:
                val = ins[idx + 4].operands.get("value")
                if _is_int(val) and 1 <= val <= 1000:
                    default_slide = val

    # Find short wrapper (args 3 or 4) calling impl_func (and optional wait_target)
    wrapper_func = None
    wait_target = None
    for f in by_start.values():
        if f.args not in (3, 4) or impl_func.start not in f.calls or len(f.instructions) > 16:
            continue
        if f.calls[0] != impl_func.start:
            continue
        # Must forward at least args 0..2 from stack (-N-1, -N, -N+1)
        pushed_slots = [i.operands.get("value") for i in f.instructions if i.mnemonic == "push_stack"]
        base_slot = -(f.args + 1)
        if pushed_slots[:3] != [base_slot, base_slot + 1, base_slot + 2]:
            continue
        wrapper_func = f
        if len(f.calls) >= 2:
            wf = by_start.get(f.calls[1])
            if wf is not None and "MotionAlphaTest" in _func_syscalls(wf, syscalls):
                wait_target = wf.start
        break

    if wrapper_func is None:
        return None

    return PortraitCommitSpec(
        wrapper_target=wrapper_func.start,
        impl_target=impl_func.start,
        wait_target=wait_target,
        args_count=wrapper_func.args,
        default_dur_ms=default_dur,
        default_expr_ms=default_expr,
        default_slide_px=default_slide,
    )


def resolve_portrait_commit(
    spec: PortraitCommitSpec,
    args: Sequence[Any],
    *,
    max_dur_ms: int = 6000,
) -> tuple[tuple[int, int | None, int, bool] | None, str | None]:
    """Validate and resolve a portrait commit call into ``(dur_ms, expr_ms, slide_px, is_cut)``."""
    if len(args) != spec.args_count:
        return None, f"立绘提交参数个数异常（期望 {spec.args_count}，实际 {len(args)}）"
    if spec.args_count >= 4 and args[3] is not None:
        return None, f"立绘提交包含未识别的附加参数 {args[3]!r}"

    raw_dur = args[0]
    if raw_dur is None:
        dur_ms = spec.default_dur_ms
        is_cut = False
    elif _is_int(raw_dur) and 0 <= raw_dur <= max_dur_ms:
        is_cut = raw_dur <= 1
        dur_ms = 0 if is_cut else raw_dur
    else:
        return None, f"立绘提交时长参数 {raw_dur!r} 超出支持范围 (0~{max_dur_ms}ms)"

    raw_expr = args[1]
    if raw_expr is None:
        expr_ms: int | None = None
    elif _is_int(raw_expr) and 0 <= raw_expr <= max_dur_ms:
        expr_ms = 0 if raw_expr <= 1 else raw_expr
    else:
        return None, f"立绘表情淡换时长参数 {raw_expr!r} 超出支持范围 (0~{max_dur_ms}ms)"

    raw_dist = args[2]
    if raw_dist is None:
        slide_px = spec.default_slide_px
    elif _is_int(raw_dist) and 0 <= raw_dist <= 2000:
        slide_px = raw_dist
    else:
        return None, f"立绘滑入/滑出距离参数 {raw_dist!r} 超出支持范围"

    return (dur_ms, expr_ms, slide_px, is_cut), None


def portrait_preset_for_mode(mode: Any, *, is_cut: bool = False) -> str:
    """Map FVP portrait direction code (0x68A8C / 0x66886) to Studio enter/exit preset."""
    if is_cut or mode == 9:
        return "cut"
    if mode == 1:
        return "slideR"
    if mode == 2:
        return "slideL"
    return "fade"


# ---------------------------------------------------------------------------
# 3. Eyecatch discovery & deterministic bytecode evaluator
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EyecatchSpec:
    target: int
    args_count: int
    state_globals: frozenset[int]
    state_writers: dict[int, tuple[int, dict[int, int]]]  # writer_func -> (args_count, {arg_idx: global_id})
    fade_in_ms: int
    fade_out_ms: int
    bgm_stop_target: int | None
    bgm_stop_ms: int
    se_stop_ms: int
    env_stop_ms: int
    pre_clear_arg_idx: int | None
    keep_bgm_arg_idx: int | None
    image_loader_target: int | None
    timing: dict[str, int | float]
    motion_start: int


@dataclass(frozen=True)
class EyecatchResult:
    bg_image: str
    overlay_images: tuple[str, ...]
    fade_in_ms: int
    fade_out_ms: int
    pre_clear_color: str  # "black" | "white"
    stop_bgm: bool
    bgm_stop_ms: int
    se_stop_ms: int
    env_stop_ms: int


def _discover_state_writers(
    by_start: Mapping[int, Any],
    state_globals: frozenset[int],
) -> dict[int, tuple[int, dict[int, int]]]:
    """Discover helper functions (e.g. Hoshi 0x4D67F) that copy call arguments into eyecatch state globals."""
    writers: dict[int, tuple[int, dict[int, int]]] = {}
    if not state_globals:
        return writers
    for f in by_start.values():
        if f.args == 0 or len(f.instructions) > 120:
            continue
        arg_to_global: dict[int, int] = {}
        ins = f.instructions
        base_slot = -(f.args + 1)
        for idx in range(1, len(ins)):
            if ins[idx].mnemonic == "pop_global" and ins[idx].operands.get("value") in state_globals:
                gid = ins[idx].operands["value"]
                prev = ins[idx - 1]
                if prev.mnemonic == "push_stack":
                    slot = prev.operands.get("value")
                    if _is_int(slot) and base_slot <= slot <= -2:
                        arg_to_global[slot - base_slot] = gid
        if arg_to_global:
            writers[f.start] = (f.args, arg_to_global)
    return writers


def eyecatch_timing(fn, syscalls, by_start):
    """Read layer motions, including HD scripts which wrap MotionMove to scale X and Y."""
    motion = {"rise": 0}
    stack = []
    slots = {}
    for op in fn.instructions:
        code = op.mnemonic
        if code in _INT_PUSHES:
            stack.append(op.operands["value"])
        elif code == "push_nil":
            stack.append(None)
        elif code == "push_stack":
            stack.append(slots.get(op.operands["value"]))
        elif code == "pop_stack":
            slots[op.operands["value"]] = stack.pop() if stack else None
        elif code == "neg" and stack and _is_int(stack[-1]):
            stack[-1] = -stack[-1]
        elif code == "add" and len(stack) >= 2 and all(_is_int(v) for v in stack[-2:]):
            right = stack.pop()
            stack[-1] += right
        elif code in ("syscall", "call"):
            name = syscalls.get(op.operands.get("id"))
            sx, sy = 1, 1
            if code == "call":
                helper = by_start.get(op.operands["target"])
                if helper and helper.args == 8 and "MotionMove" in helper.syscalls:
                    name = "MotionMove"
                    sx, sy = _extract_float_mul_pair(helper) or (1, 1)
            if name == "MotionAlpha" and len(stack) >= 6:
                plane, _, alpha, ms, _, _ = stack[-6:]
                if plane == 179 and alpha == 255 and _is_int(ms) and ms > 0:
                    motion["titleMs"] = ms
            elif name in ("MotionMove", "MotionMoveS2") and len(stack) >= 8:
                plane, v1, v2, v3, v4, ms, _, _ = stack[-8:]
                if name == "MotionMoveS2" and (v1, v2) == (v3, v4) and all(
                        _is_int(v) and v > 0 for v in (v1, v2, ms)):
                    if plane == 174:
                        motion.update(zoomFrom=v1 / 1000, zoomMs=ms)
                    elif plane == 173:
                        motion.update(bgFrom=v1 / 1000, bgTo=v2 / 1000, bgMs=ms)
                elif name == "MotionMove":
                    if plane == 173 and _is_int(v1) and _is_int(v3):
                        motion.update(panFrom=v1 * sx, panTo=v3 * sx)
                    if plane in (179, 181) and _is_int(v2):
                        motion["rise" if plane == 179 else "lineRise"] = v2 * sy
            stack.clear()
        else:
            stack.clear()
    return motion


def card_effect(builder, names, timing):
    from .original_scene_import import OriginalSceneImportError
    if not timing.get("titleMs") or len(names) not in (2, 3, 4):
        return None
    if not all(name.lower().startswith("eyecatch_") for name in names[1:]):
        return None
    if len(names) == 4 and not (timing.get("bgMs") and timing.get("lineRise")):
        return None
    try:
        for name in names:
            builder._image(name)
    except (OriginalSceneImportError, KeyError, ValueError, OSError):
        return None
    return dict(op='start', effect='eyecatch', images=names, **timing)


def discover_eyecatch(
    by_start: Mapping[int, Any],
    doc: Any,
) -> EyecatchSpec | None:
    """Discover the Eyecatch sequence function and its globals/timings from bytecode."""
    syscalls = _syscall_map(doc)
    eye_func = None
    for f in by_start.values():
        if not (2 <= f.args <= 8) or len(f.instructions) < 120:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"MotionAlpha", "MotionAlphaTest", "InputGetState"}.issubset(sc):
            continue
        eye_strs = [
            i.text for i in f.instructions
            if i.mnemonic == "push_string" and i.text and i.text.lower().startswith("eyecatch_")
        ]
        if len(eye_strs) < 2:
            continue
        has_173 = any(i.mnemonic == "push_i16" and i.operands.get("value") == 173 for i in f.instructions)
        has_179 = any(i.mnemonic == "push_i16" and i.operands.get("value") == 179 for i in f.instructions)
        if has_173 and has_179:
            eye_func = f
            break

    if eye_func is None:
        return None

    ins = eye_func.instructions
    base_slot = -(eye_func.args + 1)

    # Locate the first MotionAlpha (end of asset selection phase) and first image load on plane 173
    first_motion_idx = next(
        (idx for idx, i in enumerate(ins)
         if i.mnemonic == "syscall" and syscalls.get(i.operands.get("id", i.operands.get("index"))) == "MotionAlpha"),
        len(ins),
    )

    # State globals read in the asset-selection prefix (up to the last eyecatch_* string)
    last_eye_str_idx = max(
        (idx for idx, i in enumerate(ins[:first_motion_idx])
         if i.mnemonic == "push_string" and i.text and i.text.lower().startswith("eyecatch_")),
        default=first_motion_idx,
    )
    state_globals_set: set[int] = set()
    image_loader_target: int | None = None
    for idx in range(first_motion_idx):
        cur = ins[idx]
        if idx <= last_eye_str_idx and cur.mnemonic == "push_global":
            gid = cur.operands.get("value")
            if _is_int(gid) and gid >= 200:
                state_globals_set.add(gid)
        elif cur.mnemonic == "call" and idx >= 4:
            # Look for push_i16 173; ...; call <loader>
            if any(ins[k].mnemonic == "push_i16" and ins[k].operands.get("value") == 173 for k in range(max(0, idx - 6), idx)):
                if image_loader_target is None:
                    image_loader_target = cur.operands["target"]

    # Detect fade_in_ms (dissolve call right before MotionAlpha) and fade_out_ms (black fade after wait loop)
    fade_in_ms = 1200
    fade_out_ms = 1200
    bgm_stop_target: int | None = None
    bgm_stop_ms = 4500
    se_stop_ms = 1200
    env_stop_ms = 2000

    # Fade-in: look for call right before MotionAlpha that invokes Dissolve syscall
    for idx in range(max(0, first_motion_idx - 80), first_motion_idx):
        if ins[idx].mnemonic == "call":
            cf = by_start.get(ins[idx].operands["target"])
            if cf is not None and ("Dissolve" in _func_syscalls(cf, syscalls) or (
                    cf.args == 2 and ins[idx-1].mnemonic == "push_i8" and ins[idx-1].operands["value"] == 1
                    and ins[idx-2].mnemonic in _INT_PUSHES)):
                for k in range(idx - 1, max(-1, idx - 5), -1):
                    if ins[k].mnemonic in _INT_PUSHES:
                        v = ins[k].operands.get("value")
                        if _is_int(v) and 200 <= v <= 5000:
                            fade_in_ms = v
                            break

    # Fade-out & audio stops: inspect calls after the last InputGetState
    last_input_idx = max(
        (idx for idx, i in enumerate(ins)
         if i.mnemonic == "syscall" and syscalls.get(i.operands.get("id", i.operands.get("index"))) == "InputGetState"),
        default=first_motion_idx,
    )
    keep_bgm_arg_idx: int | None = None
    for idx in range(last_input_idx, len(ins)):
        if ins[idx].mnemonic != "call":
            continue
        callee = ins[idx].operands["target"]
        cf = by_start.get(callee)
        if cf is None:
            continue
        csc = _func_syscalls(cf, syscalls)
        if "DissolveWait" in csc and idx >= 7:
            # Fade-out transition call (e.g. Sakura 0x55A57(1200, ...) or Hoshi 0x57C5A(2000, ...))
            for k in range(max(last_input_idx, idx - 8), idx):
                if ins[k].mnemonic in _INT_PUSHES:
                    v = ins[k].operands.get("value")
                    if _is_int(v) and 200 <= v <= 5000:
                        fade_out_ms = v
                        break
        elif "AudioStop" in csc and cf.args == 1 and bgm_stop_target is None:
            bgm_stop_target = callee
            # Extract default BGM stop duration from callee (e.g. 4500 in Sakura, 3000 in Hoshi)
            for ci in cf.instructions:
                if ci.mnemonic in _INT_PUSHES:
                    v = ci.operands.get("value")
                    if _is_int(v) and 1000 <= v <= 6000:
                        bgm_stop_ms = v
                        break
            # Check if guarded by push_stack <slot>; push_i8 1; neg; set_ne; jz
            for k in range(max(last_input_idx, idx - 12), idx):
                if (
                    ins[k].mnemonic == "push_stack"
                    and k + 3 < idx
                    and ins[k + 1].mnemonic == "push_i8"
                    and ins[k + 1].operands.get("value") == 1
                    and ins[k + 2].mnemonic == "neg"
                    and ins[k + 3].mnemonic == "set_ne"
                ):
                    slot = ins[k].operands.get("value")
                    if _is_int(slot) and base_slot <= slot <= -2:
                        keep_bgm_arg_idx = slot - base_slot
                        break

    # Check if an early arg selects white pre-clear (push_stack <slot>; push_i8 1; set_e; jz -> call fade(-2))
    pre_clear_arg_idx: int | None = None
    for idx in range(min(40, len(ins) - 10)):
        if (
            ins[idx].mnemonic == "push_stack"
            and ins[idx + 1].mnemonic == "push_i8"
            and ins[idx + 1].operands.get("value") == 1
            and ins[idx + 2].mnemonic == "set_e"
            and ins[idx + 3].mnemonic == "jz"
        ):
            # Look for -2 inside the true branch before jz target
            end_off = ins[idx + 3].operands["target"]
            has_neg2 = any(
                ins[k].mnemonic == "push_i8"
                and ins[k].operands.get("value") == 2
                and k + 1 < len(ins)
                and ins[k + 1].mnemonic == "neg"
                for k in range(idx + 4, len(ins))
                if ins[k].offset < end_off
            )
            if has_neg2:
                slot = ins[idx].operands.get("value")
                if _is_int(slot) and base_slot <= slot <= -2:
                    pre_clear_arg_idx = slot - base_slot
                    break

    state_globals = frozenset(state_globals_set)
    state_writers = _discover_state_writers(by_start, state_globals)
    return EyecatchSpec(
        target=eye_func.start,
        args_count=eye_func.args,
        state_globals=state_globals,
        state_writers=state_writers,
        fade_in_ms=fade_in_ms,
        fade_out_ms=fade_out_ms,
        bgm_stop_target=bgm_stop_target,
        bgm_stop_ms=bgm_stop_ms,
        se_stop_ms=se_stop_ms,
        env_stop_ms=env_stop_ms,
        pre_clear_arg_idx=pre_clear_arg_idx,
        keep_bgm_arg_idx=keep_bgm_arg_idx,
        image_loader_target=image_loader_target,
        timing=eyecatch_timing(eye_func, syscalls, by_start),
        motion_start=first_motion_idx,
    )


def apply_eyecatch_state_call(
    spec: EyecatchSpec | None,
    target: int,
    args: Sequence[Any],
    globals_state: dict[int, Any],
) -> bool:
    """Update tracked eyecatch globals if ``target`` is a discovered state-writer helper."""
    if spec is None or target not in spec.state_writers:
        return False
    _, mapping = spec.state_writers[target]
    for arg_idx, gid in mapping.items():
        if arg_idx < len(args) and _is_int(args[arg_idx]):
            globals_state[gid] = args[arg_idx]
    return True


def _strip_graph_prefix(name: str) -> str:
    return name.split("/", 1)[1] if "/" in name else name


def eval_eyecatch(
    spec: EyecatchSpec,
    by_start: Mapping[int, Any],
    call_args: Sequence[Any],
    globals_state: Mapping[int, Any],
) -> tuple[EyecatchResult | None, str | None]:
    """Bounded deterministic bytecode evaluator for an FVP Eyecatch function.

    Executes the Eyecatch function's asset-selection branches with the caller's
    arguments and tracked global state to resolve the exact plane-173 background
    asset and plane-179/181 overlay assets without hardcoding route IDs or filenames.
    """
    if len(call_args) != spec.args_count:
        return None, f"过场动画参数个数异常（期望 {spec.args_count}，实际 {len(call_args)}）"
    f = by_start.get(spec.target)
    if f is None:
        return None, "缺少过场动画函数体"

    loaded_planes: dict[int, str] = {}
    for callee, cargs in stage_calls(f, by_start, call_args, dict(globals_state), spec.motion_start):
        if callee == spec.image_loader_target and len(cargs) >= 2:
            plane_id, res = cargs[0], cargs[1]
            if _is_int(plane_id) and isinstance(res, str) and res:
                loaded_planes[plane_id] = _strip_graph_prefix(res)
    return _eyecatch_result(spec, call_args, loaded_planes)


def stage_calls(f, by_start, call_args, g, limit, off_to_idx=None):
    """Follow literal branches in a known stage wrapper. Never invoke a callee or syscall."""
    ins = f.instructions
    if off_to_idx is None:
        off_to_idx = {i.offset: idx for idx, i in enumerate(ins)}
    nargs = f.args
    padded = list(call_args[:nargs]) + [None] * max(0, nargs - len(call_args))
    slots: dict[int, Any] = {-(nargs + 1) + idx: padded[idx] for idx in range(nargs)}
    stack: list[Any] = []
    pc = 0
    steps = 0
    while 0 <= pc < limit and steps < 1500:
        steps += 1
        cur = ins[pc]
        op = cur.mnemonic
        if op == "init_stack":
            pc += 1
        elif op == "push_nil":
            stack.append(None)
            pc += 1
        elif op == "push_true":
            stack.append(True)
            pc += 1
        elif op == "push_false":
            stack.append(False)
            pc += 1
        elif op in _INT_PUSHES or op == "push_f32":
            stack.append(cur.operands["value"])
            pc += 1
        elif op == "push_string":
            stack.append(cur.text)
            pc += 1
        elif op == "push_global":
            stack.append(g.get(cur.operands["value"]))
            pc += 1
        elif op == "pop_global":
            g[cur.operands["value"]] = stack.pop() if stack else None
            pc += 1
        elif op == "push_stack":
            stack.append(slots.get(cur.operands["value"]))
            pc += 1
        elif op == "pop_stack":
            slots[cur.operands["value"]] = stack.pop() if stack else None
            pc += 1
        elif op == "neg":
            if stack and isinstance(stack[-1], (int, float)) and not isinstance(stack[-1], bool):
                stack[-1] = -stack[-1]
            pc += 1
        elif op == "add":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            if isinstance(a, str) and isinstance(b, str):
                stack.append(a + b)
            elif _is_int(a) and _is_int(b):
                stack.append(a + b)
            else:
                stack.append(None)
            pc += 1
        elif op == "sub":
            b = stack.pop() if stack else 0
            a = stack.pop() if stack else 0
            stack.append((a - b) if _is_int(a) and _is_int(b) else 0)
            pc += 1
        elif op == "mul":
            b = stack.pop() if stack else 0
            a = stack.pop() if stack else 0
            stack.append((a * b) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else 0)
            pc += 1
        elif op == "div":
            b = stack.pop() if stack else 1
            a = stack.pop() if stack else 0
            stack.append((a // b) if _is_int(a) and _is_int(b) and b else 0)
            pc += 1
        elif op == "set_e":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if a == b else 0)
            pc += 1
        elif op == "set_ne":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if a != b else 0)
            pc += 1
        elif op == "set_ge":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (_is_int(a) and _is_int(b) and a >= b) else 0)
            pc += 1
        elif op == "set_le":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (_is_int(a) and _is_int(b) and a <= b) else 0)
            pc += 1
        elif op == "set_g":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (_is_int(a) and _is_int(b) and a > b) else 0)
            pc += 1
        elif op == "set_l":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (_is_int(a) and _is_int(b) and a < b) else 0)
            pc += 1
        elif op == "and":
            b = stack.pop() if stack else 0
            a = stack.pop() if stack else 0
            stack.append(1 if (a and b) else 0)
            pc += 1
        elif op == "or":
            b = stack.pop() if stack else 0
            a = stack.pop() if stack else 0
            stack.append(1 if (a or b) else 0)
            pc += 1
        elif op == "jz":
            cond = stack.pop() if stack else 0
            if not cond:
                nxt = off_to_idx.get(cur.operands["target"])
                if nxt is None:
                    break
                pc = nxt
            else:
                pc += 1
        elif op == "jmp":
            nxt = off_to_idx.get(cur.operands["target"])
            if nxt is None:
                break
            pc = nxt
        elif op == "call":
            callee = cur.operands["target"]
            cf = by_start.get(callee)
            cn = cf.args if cf is not None else 0
            cargs = stack[-cn:] if cn else []
            if cn:
                del stack[-cn:]
            yield callee, cargs
            pc += 1
        elif op == "syscall":
            # Plane setup syscalls occur between image loads.
            stack.clear()
            pc += 1
        elif op in ("ret", "ret_value", "retv"):
            break
        else:
            pc += 1


def _eyecatch_result(spec, call_args, loaded_planes):
    bg_image = loaded_planes.get(173)
    if not bg_image:
        return None, "无法从过场动画字节码解析背景图像（plane 173）"

    overlays: list[str] = []
    for pid in sorted(loaded_planes):
        if pid != 173:
            overlays.append(loaded_planes[pid])
    pre_clear_color = "black"
    if spec.pre_clear_arg_idx is not None and call_args[spec.pre_clear_arg_idx] == 1:
        pre_clear_color = "white"

    stop_bgm = True
    if spec.keep_bgm_arg_idx is not None:
        stop_bgm = call_args[spec.keep_bgm_arg_idx] not in (None, -1)

    return EyecatchResult(
        bg_image=bg_image,
        overlay_images=tuple(overlays),
        fade_in_ms=spec.fade_in_ms,
        fade_out_ms=spec.fade_out_ms,
        pre_clear_color=pre_clear_color,
        stop_bgm=stop_bgm,
        bgm_stop_ms=spec.bgm_stop_ms,
        se_stop_ms=spec.se_stop_ms,
        env_stop_ms=spec.env_stop_ms,
    ), None


# ---------------------------------------------------------------------------
# 4. Timed Wait & Camera Motion Sync discovery & resolution
# ---------------------------------------------------------------------------

MAX_WAIT_DUR_MS = 60000
_YIELD_SYSCALLS = frozenset(("ThreadNext", "ThreadSleep"))
_TIMER_WAIT_ALLOWED_SYSCALLS = frozenset(("TimerSet", "TimerGet", "InputGetState", "ThreadNext", "ThreadSleep"))
_THREAD_WAIT_ALLOWED_SYSCALLS = frozenset(("ThreadWait", "InputGetState", "ThreadNext"))
_CAM_WAIT_ALLOWED_SYSCALLS = frozenset(("V3DMotionTest", "ThreadNext", "ThreadWait"))
_WAIT_SKIP_MODES = frozenset((None, 0, -1, 1))


@dataclass(frozen=True)
class TimedWaitSpec:
    target: int
    kind: str  # "timer" | "thread_wait"
    args_count: int
    dur_arg_idx: int
    default_dur_ms: int | None
    skip_arg_idx: int | None


@dataclass(frozen=True)
class CameraWaitSpec:
    target: int
    args_count: int
    sync_only_value: int | None


@dataclass(frozen=True)
class WaitSyncSpec:
    timed_waits: dict[int, TimedWaitSpec]
    camera_waits: dict[int, CameraWaitSpec]

    @property
    def all_targets(self) -> frozenset[int]:
        return frozenset(self.timed_waits) | frozenset(self.camera_waits)


def _read_signed_int(ins: Sequence[Any], idx: int) -> tuple[int | None, int]:
    if idx >= len(ins) or ins[idx].mnemonic not in _INT_PUSHES:
        return None, idx
    val = ins[idx].operands.get("value")
    if not _is_int(val):
        return None, idx
    if idx + 1 < len(ins) and ins[idx + 1].mnemonic == "neg":
        return -val, idx + 2
    return val, idx + 1


def _extract_nil_default_int(ins: Sequence[Any], slot: int) -> int | None:
    """Extract constant integer assigned when ``stack[slot] == nil``."""
    n = len(ins)
    for i in range(n - 5):
        if (
            ins[i].mnemonic == "push_stack"
            and ins[i].operands.get("value") == slot
            and ins[i + 1].mnemonic == "push_nil"
            and ins[i + 2].mnemonic == "set_e"
            and ins[i + 3].mnemonic == "jz"
        ):
            val, nxt = _read_signed_int(ins, i + 4)
            if (
                val is not None
                and nxt < n
                and ins[nxt].mnemonic == "pop_stack"
                and ins[nxt].operands.get("value") == slot
            ):
                return val
    return None


def _is_pure_yield_helper(func: Any, syscalls: Mapping[int, str]) -> bool:
    return (
        func is not None
        and func.args == 0
        and len(func.instructions) <= 10
        and not func.calls
        and _func_syscalls(func, syscalls).issubset(_YIELD_SYSCALLS)
    )


def discover_wait_sync(
    by_start: Mapping[int, Any],
    doc: Any,
) -> WaitSyncSpec:
    """Discover pure timed waits (TimerSet/TimerGet, ThreadWait) and camera-motion sync waits."""
    syscalls = _syscall_map(doc)
    timed_waits: dict[int, TimedWaitSpec] = {}

    for f in by_start.values():
        if f.args not in (1, 2):
            continue
        sc = _func_syscalls(f, syscalls)
        ins = f.instructions
        base_slot = -(f.args + 1)

        if {"TimerSet", "TimerGet"}.issubset(sc) and 10 <= len(ins) <= 160:
            kind, syscall, allowed = "timer", "TimerSet", _TIMER_WAIT_ALLOWED_SYSCALLS
        elif "ThreadWait" in sc and 4 <= len(ins) <= 80:
            kind, syscall, allowed = "thread_wait", "ThreadWait", _THREAD_WAIT_ALLOWED_SYSCALLS
        else:
            continue
        if not sc.issubset(allowed) or any(not _is_pure_yield_helper(by_start.get(c), syscalls) for c in f.calls):
            continue
        for prev, op in zip(ins, ins[1:]):
            if op.mnemonic != "syscall" or syscalls.get(op.operands.get("id", op.operands.get("index"))) != syscall:
                continue
            slot = prev.operands.get("value")
            if prev.mnemonic != "push_stack" or not _is_int(slot) or not base_slot <= slot <= -2:
                continue
            default_ms = _extract_nil_default_int(ins, slot)
            if default_ms is not None and not 1 <= default_ms <= MAX_WAIT_DUR_MS:
                default_ms = None
            idx = slot - base_slot
            timed_waits[f.start] = TimedWaitSpec(f.start, kind, f.args, idx, default_ms, 1-idx if f.args == 2 else None)
            break

    camera_waits: dict[int, CameraWaitSpec] = {}
    for f in by_start.values():
        if f.args not in (0, 1) or not (6 <= len(f.instructions) <= 120):
            continue
        sc = _func_syscalls(f, syscalls)
        if "V3DMotionTest" not in sc or not sc.issubset(_CAM_WAIT_ALLOWED_SYSCALLS):
            continue
        if any(not (_is_pure_yield_helper(by_start.get(c), syscalls) or c in timed_waits) for c in f.calls):
            continue
        ins = f.instructions
        loop_idx = None
        for i in range(len(ins) - 5):
            if (
                ins[i].mnemonic == "syscall"
                and syscalls.get(ins[i].operands.get("id", ins[i].operands.get("index"))) == "V3DMotionTest"
                and ins[i + 1].mnemonic == "push_return"
                and ins[i + 2].mnemonic == "push_true"
                and ins[i + 3].mnemonic == "set_e"
                and ins[i + 4].mnemonic == "jz"
            ):
                end_off = ins[i + 4].operands["target"]
                for k in range(i + 5, min(len(ins), i + 12)):
                    if ins[k].offset >= end_off:
                        break
                    if ins[k].mnemonic == "jmp" and ins[k].operands["target"] == ins[i].offset:
                        loop_idx = i
                        break
                if loop_idx is not None:
                    break
        if loop_idx is None:
            continue
        if f.args == 0:
            if any(not _is_pure_yield_helper(by_start.get(c), syscalls) for c in f.calls):
                continue
            camera_waits[f.start] = CameraWaitSpec(target=f.start, args_count=0, sync_only_value=None)
        else:
            default_val = _extract_nil_default_int(ins, -2)
            if default_val is None:
                continue
            guarded = False
            for j in range(max(0, loop_idx - 8), loop_idx):
                if ins[j].mnemonic == "push_stack" and ins[j].operands.get("value") == -2:
                    val, nxt = _read_signed_int(ins, j + 1)
                    if (
                        val == default_val
                        and nxt + 1 < loop_idx
                        and ins[nxt].mnemonic == "set_e"
                        and ins[nxt + 1].mnemonic == "jz"
                        and ins[nxt + 1].operands["target"] > ins[loop_idx].offset
                    ):
                        guarded = True
                        break
            if guarded:
                camera_waits[f.start] = CameraWaitSpec(
                    target=f.start,
                    args_count=1,
                    sync_only_value=default_val,
                )

    return WaitSyncSpec(timed_waits=timed_waits, camera_waits=camera_waits)


def resolve_timed_wait(
    spec: TimedWaitSpec,
    args: Sequence[Any],
    *,
    max_dur_ms: int = MAX_WAIT_DUR_MS,
) -> tuple[int | None, str | None]:
    """Validate and resolve a timed wait call into milliseconds (fail-closed on infinite/unknown waits)."""
    if len(args) != spec.args_count:
        return None, f"等待调用（0x{spec.target:X}）参数个数异常（期望 {spec.args_count}，实际 {len(args)}）"
    if spec.skip_arg_idx is not None:
        skip_val = args[spec.skip_arg_idx]
        if skip_val not in _WAIT_SKIP_MODES:
            return None, f"等待调用（0x{spec.target:X}）含未支持的跳过控制参数 {skip_val!r}"
    raw_dur = args[spec.dur_arg_idx]
    if raw_dur is None:
        if spec.default_dur_ms is None:
            return None, f"等待调用（0x{spec.target:X}）缺少有效等待时长"
        return spec.default_dur_ms, None
    if _is_int(raw_dur) and 1 <= raw_dur <= max_dur_ms:
        return raw_dur, None
    return None, f"等待调用（0x{spec.target:X}）时长 {raw_dur!r} 超出可转换范围 (1~{max_dur_ms}ms)"


def resolve_camera_wait(
    spec: CameraWaitSpec,
    args: Sequence[Any],
) -> tuple[bool, str | None]:
    """Validate that a camera-wait call enters the pure V3DMotionTest completion loop."""
    if len(args) != spec.args_count:
        return False, f"镜头等待（0x{spec.target:X}）参数个数异常（期望 {spec.args_count}，实际 {len(args)}）"
    if spec.args_count == 0:
        return True, None
    arg0 = args[0]
    if arg0 is None or (spec.sync_only_value is not None and arg0 == spec.sync_only_value):
        return True, None
    return False, f"镜头等待（0x{spec.target:X}）含未支持的计时参数 {arg0!r}"


def discover_stage(functions, doc):
    by_start = {f.start: f for f in functions}
    load = discover_cg_load(functions, by_start, doc)
    motion = discover_cg_motion(by_start, doc, load)
    commit = discover_portrait_commit(by_start, doc)
    card = discover_eyecatch(by_start, doc)
    wait_sync = discover_wait_sync(by_start, doc)
    bodies = {}
    if card:
        fn = by_start[card.target]
        bodies = {t: by_start[t] for t in (*fn.calls, card.target) if t in by_start}
    return load, motion, commit, card, bodies, wait_sync


def register_cg(builder, resource):
    from .gui_graphics import ARCHIVES
    from .gui_runtime import GuiRuntimeError
    from .original_timeline_import import _graphic_def
    for key, value in builder.external_graphics.items():
        if value['resource'] == resource and value['category'] == 'cg':
            return key
    for archive in ARCHIVES['cg']:
        if not (builder.root / archive).is_file():
            continue
        try:
            image = builder.runtime.graphics.graphic(builder.source_id, 'cg', archive, resource)
        except (GuiRuntimeError, ValueError, OSError):
            continue
        key = f'orig-cg-{len(builder.external_graphics)+1}'
        builder.external_graphics[key] = _graphic_def(image)
        return key
    return None


class StageTrack:
    """Replay only the selected function's prefix, loading pixels for visible assets only."""
    def __init__(self, builder, specs, actors):
        self.builder = builder
        self.load, self.motion, self.commit, self.card, self.bodies, *rest = specs
        self.wait_sync = rest[0] if rest else None
        self.actors = actors
        self.globals = {}
        self.cg = None
        self.frame = (0, 0, 2000)
        self.spec = self.load
        self.cover = None
        self.overlays = {}
        self.pending = []

    def opening(self):
        setup = {'originalCover': self.cover} if self.cover else {}
        if self.overlays:
            setup['stageFx'] = self.overlays.copy()
        if self.cg:
            key = register_cg(self.builder, self.cg)
            if key:
                return dict(setup, cg=key, originalCgView=project_frame(self.frame, self.spec))
            self.cg = None
        return setup

    def apply(self, call, beat=None):
        args, target, site = call['literal_arguments'], call['target'], call['offset']
        self.globals.update(call.get('stateWrites', ()))
        if call.get('dynamicArguments'):
            return False
        if apply_eyecatch_state_call(self.card, target, args, self.globals):
            return True
        if self.wait_sync and target in self.wait_sync.timed_waits:
            spec = self.wait_sync.timed_waits[target]
            dur_ms, _ = resolve_timed_wait(spec, args)
            if dur_ms is None:
                return False
            if not beat:
                return True
            beat.update(kind='wait', originalPrelude=True, dur=dur_ms, originalWait=site)
            if spec.dur_arg_idx != 0:
                beat['originalWaitArg'] = spec.dur_arg_idx
            self.pending.clear()
            return True
        if self.wait_sync and target in self.wait_sync.camera_waits:
            ok, _ = resolve_camera_wait(self.wait_sync.camera_waits[target], args)
            if not ok:
                return False
            if not beat:
                return True
            if not any(a['type'] == 'camera' for a in beat['actions']):
                return False
            beat.update(kind='wait', originalPrelude=True, originalCameraSync=site)
            self.pending.clear()
            return True
        line = beat['originalLine'] if beat else None
        def add(dest, kind, params, dur=0, curve=3, **meta):
            beat['actions'].append(dict(id=f'act-{line}-{site}-{kind}-{len(beat["actions"])}',
                                        target=dest, type=kind, p=params, dur=dur, curve=curve, **meta))
        if 'overlay' in call:
            from .original_scene_import import OriginalSceneImportError
            clip = call['overlay']
            q = clip['params'].copy()
            if q['op'] == 'start':
                if q['effect'] == 'illustration' and self.load:
                    q['stageScale'] = self.load.stage_scale
                try:
                    for name in q['images']:
                        self.builder._image(name)
                except (OriginalSceneImportError, KeyError, ValueError, OSError):
                    return False
                self.overlays[q['effect']] = q
            else:
                self.overlays.pop(q['effect'], None)
            if beat is not None:
                binding = {'originalOverlay': site} if clip.get('editable') or clip.get('block') else {}
                add('stage', 'stageFx', q.copy(), clip['ms'], **binding)
            return not clip.get('extra')
        if 'screenFade' in call:
            color, dur, clear = call['screenFade']
            method = color + '_out' if color else 'reveal' if self.cover else 'dissolve'
            self.cover = color
            self.pending.clear()
            if clear:
                if beat is not None:
                    for key in self.overlays:
                        add('stage', 'stageFx', dict(effect=key, op='stop'))
                self.overlays.clear()
                self.actors.previous.clear()
                self.actors.on_stage.clear()
                self.cg = None
            if beat is not None:
                beat.update(kind='transition', originalPrelude=True, method=method, dur=dur,
                            originalFade=site, originalClearAfter=clear)
            return True
        if self.commit and target == self.commit.wrapper_target:
            timing, _ = resolve_portrait_commit(self.commit, args)
            if not timing:
                self.pending.clear()
                return False
            if not self.pending:
                return False
            apply_commit(self.pending, timing, site)
            self.pending.clear()
            return True
        if self.card and target == self.card.target:
            self.cg = None
            self.actors.previous.clear()
            self.pending.clear()
            if not beat:
                return True
            card, _ = eval_eyecatch(self.card, self.bodies, args, self.globals)
            if not card:
                return False
            effect = card_effect(self.builder, [card.bg_image, *card.overlay_images],
                                 dict(self.card.timing, inMs=card.fade_in_ms, outMs=card.fade_out_ms))
            if not effect:
                return False
            for key, _, _ in self.actors.on_stage.values():
                add(key, 'exit', {'preset': 'cut'})
            self.actors.on_stage.clear()
            dur = effect['inMs'] + effect['titleMs'] + effect['outMs']
            add('stage', 'stageFx', effect, dur)
            beat.update(kind='wait', originalPrelude=True, stageSetup=['clearStage'])
            return True
        moving = self.motion and target == self.motion.wrapper_target
        loading = self.load and target in self.load.wrappers
        if not loading and not moving:
            return False
        if moving and not self.cg:
            return False
        old = self.frame if self.cg else (0, 0, 2000)
        frame, _ = cg_frame(args, old, motion=moving)
        if loading:
            self.cg = self.load.wrappers[target]
        self.spec = self.motion if moving else self.load
        self.frame = frame or old
        if not beat:
            return True
        if loading:
            key = register_cg(self.builder, self.cg)
            if not key:
                self.cg = None
                return False
            add('stage', 'cg', {'cg': key}, args[5] if _is_int(args[5]) and args[5] > 0 else 0)
        if not frame:
            return False
        if moving or frame != old or any(v is not None for v in args[1:4]):
            dur, curve = cg_motion_timing(self.motion, args) if moving else (0, 3)
            add('cgview', 'cgxf', project_frame(frame, self.spec), dur, curve,
                originalCgFrame=site, originalCgScale=projection_scale(self.spec))
        return True


def projection_scale(spec):
    x, y = spec.xy_mult
    factor = spec.rs_scale * spec.stage_scale
    return [factor * x * getattr(spec, "arg0_mult", 1), factor * y]


def project_frame(frame, spec):
    return cg_view(frame, rs_scale=spec.rs_scale, stage_scale=spec.stage_scale,
                   xy_mult=spec.xy_mult, arg0_mult=getattr(spec, "arg0_mult", 1),
                   motion=isinstance(spec, CgMotionSpec))


def apply_commit(actions, timing, site):
    dur, expr_ms, _, cut = timing
    for act in actions:
        if act['type'] == 'expr':
            act['dur'] = 0 if cut else expr_ms if expr_ms is not None else act['dur']
        elif act['type'] in ('enter', 'exit', 'move', 'swap') and act['dur']:
            act['dur'] = dur
            if not cut:
                act['originalCommit'] = site
            if cut and act['type'] in ('enter', 'exit'):
                act['p']['preset'] = 'cut'

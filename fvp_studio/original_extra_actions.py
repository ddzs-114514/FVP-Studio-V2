"""Generic newly-added timeline action compiler for original FVP HCB exports.

Compiles newly-added Studio timeline actions (camera, BGM, SE/ENV, particles,
CG framing motion, screen shake, and existing on-stage portrait normal moves)
strictly from bytecode-discovered native FVP contracts, without hardcoding
dialogue line numbers or game-specific addresses.

Integration order in ``original_timeline_export.build_timeline``:
1. ``project, cut_ranges = normalize_cuts(project, baseline)``
2. ``project, extra_plan = prepare_extra_actions(project, baseline, index)``
3. ``project, action_edits = prepare_actions(project, baseline, catalog)`` (Sakura)
...
4. ``payload = write_actions(payload, action_edits)``
5. ``payload = write_extra_actions(payload, extra_plan)``
6. ``payload = apply_cuts(payload, index, baseline, cut_ranges, ...)`` (and reordering)
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from functools import lru_cache
from struct import pack, unpack_from
from typing import Any, Mapping, Sequence

from .hcb import parse_bytes
from .native_background_backend import _substitute as _subst_flow_node
from .native_call_flow import NativeFunctionFlow
from .native_particles import _discover as _discover_native_particles
from .native_portrait_acceptance import _function_spans
from .native_target_discovery import _discover_visual_loader_family, _function_regions
from .original_actor_motion import (
    ACTOR_MOTION_DELTA_LIMIT,
    ACTOR_MOTION_DUR_MAX,
    ACTOR_MOTION_DUR_MIN,
    ActorMotionSpec,
    discover_actor_motion,
)
from .original_dialogue_index import FULL_NUMBER_START
from .original_performance import dissolve_targets, shake_targets
from .original_portrait_actions import _arguments, _call
from .original_portrait_catalog import discover_portraits
from .original_stage_ops import (
    CgMotionSpec,
    discover_cg_load,
    discover_cg_motion,
    discover_portrait_commit,
    discover_wait_sync,
    projection_scale,
)

__all__ = [
    "ExtraActionsPlan",
    "ExtraCallOp",
    "ExtraHookOp",
    "prepare_extra_actions",
    "write_extra_actions",
]

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))
_SAKURA_DELTA_ACTOR_TYPES = frozenset(("enter", "exit", "expr", "swap"))
_LEGACY_HOSHI_EXTRA_TYPES = frozenset(("bg", "bgm", "se"))
_ORIG_KEY_RE = re.compile(r"^a(\d+)(?:-.*)?$")
_NATIVE_CHAR_RE = re.compile(r"^native-actor-(\d+)$")

_STUDIO_STAGE_W = 1280
_STUDIO_STAGE_H = 720
_CAM_ZOOM_MIN = 80
_CAM_ZOOM_MAX = 1000
_CAM_DUR_MAX = 6000
_AUDIO_DUR_MAX = 6000
_ORIGINAL_AUDIO_DUR_MAX = 60000
_CG_DUR_MAX = 6000
_CG_S_MIN = 10
_CG_S_MAX = 1000
_CG_Z_MIN = 200
_CG_Z_MAX = 20000


# ---------------------------------------------------------------------------
# Public plan dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtraCallOp:
    target: int
    args: tuple[Any, ...]
    expected_arity: int
    label: str = ""


@dataclass(frozen=True)
class ExtraHookOp:
    line: int
    site: int
    arity: int
    before_ops: tuple[ExtraCallOp, ...] = ()
    after_ops: tuple[ExtraCallOp, ...] = ()


@dataclass(frozen=True)
class ExtraActionsPlan:
    hooks: tuple[ExtraHookOp, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.hooks)


# ---------------------------------------------------------------------------
# Discovered native contract dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CameraContract:
    move_target: int
    move_arity: int
    move_dur_bias: int
    move_default_curve: int
    move_tail_args: tuple[Any, ...]
    cut_target: int
    cut_arity: int
    cut_arg3: Any
    reset_target: int | None
    plane_z: int
    baseline: tuple[int, int, int]
    xy_scale: tuple[float, float]
    curves: frozenset[int] = frozenset((2, 3))

    def to_native(self, cx: float, cy: float, zoom: float) -> tuple[int, int, int]:
        distance = self.plane_z - self.baseline[2]
        x = round(self.baseline[0] + (float(cx) - 640.0) * self.xy_scale[0])
        y = round(self.baseline[1] + (float(cy) - 360.0) * self.xy_scale[1])
        z = round(self.plane_z - (distance * 100.0) / float(zoom))
        return x, y, z

    def to_studio(self, x: int, y: int, z: int) -> dict[str, float] | None:
        denom = self.plane_z - z
        if denom <= 0:
            return None
        distance = self.plane_z - self.baseline[2]
        return {
            "cx": 640.0 + (x - self.baseline[0]) / self.xy_scale[0],
            "cy": 360.0 + (y - self.baseline[1]) / self.xy_scale[1],
            "zoom": (distance * 100.0) / denom,
        }


@dataclass(frozen=True)
class _BgmContract:
    dispatch_target: int
    dispatch_arity: int
    archives: frozenset[str]
    wrappers_by_track: Mapping[int, int]
    wrapper_forwards_volume: bool
    play_dur_bias: int
    stop_target: int | None
    stop_arity: int
    stop_dur_bias: int


@dataclass(frozen=True)
class _SeContract:
    play_target: int
    play_arity: int  # 4 (Hoshi-style) or 5 (Sakura-style)
    supports_loop: bool
    supports_fade_in: bool
    stop_mode_arg: int
    play_mode_arg: int
    sys_se_target: int | None
    sys_se_arity: int
    sys_se_base: int
    stop_all_target: int | None
    stop_all_arity: int
    env_play_target: int | None
    env_play_arity: int
    env_stop_target: int | None
    env_stop_arity: int
    env_unmute_target: int | None


@dataclass(frozen=True)
class _ParticleContract:
    start_target: int
    stop_target: int
    preset_ids: frozenset[int]


@dataclass(frozen=True)
class _CgMotionContract:
    spec: CgMotionSpec
    scale_x: float
    scale_y: float


@dataclass(frozen=True)
class _ShakeContract:
    target: int


@dataclass(frozen=True)
class _ActorMotionContract:
    spec: ActorMotionSpec
    wait_arg: int
    hide_msg_arg: int
    default_rs_scale: int
    default_z_offset: int


@dataclass(frozen=True)
class _ExtraContracts:
    doc: Any
    functions: tuple[Any, ...]
    by_start: Mapping[int, Any]
    camera: _CameraContract | None
    bgm: _BgmContract | None
    se: _SeContract | None
    particle: _ParticleContract | None
    cg_motion: _CgMotionContract | None
    shake: _ShakeContract | None
    actor_motion: _ActorMotionContract | None
    prelude_commit_targets: frozenset[int]


# ---------------------------------------------------------------------------
# Basic scalar helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _extract_orig_who(actor_key: Any) -> int | None:
    if not isinstance(actor_key, str):
        return None
    m = _ORIG_KEY_RE.fullmatch(actor_key)
    return int(m.group(1)) if m else None


def _extract_actual_who(char_id: Any) -> int | None:
    if not isinstance(char_id, str):
        return None
    m = _NATIVE_CHAR_RE.fullmatch(char_id)
    return int(m.group(1)) if m else None


def _is_segmented_move(action: Mapping[str, Any]) -> bool:
    return action.get("type") == "move" and isinstance((action.get("p") or {}).get("segments"), list)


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


def _read_signed_int(ins: Sequence[Any], idx: int) -> tuple[int | None, int]:
    if idx < 0 or idx >= len(ins) or ins[idx].mnemonic not in _INT_PUSHES:
        return None, idx
    val = ins[idx].operands.get("value")
    if not _is_int(val):
        return None, idx
    if idx + 1 < len(ins) and ins[idx + 1].mnemonic == "neg":
        return -val, idx + 2
    return val, idx + 1


def _arg_node(index: int) -> dict[str, Any]:
    return {"kind": "argument", "index": index}


def _lit_node(value: Any) -> dict[str, Any]:
    return {"kind": "literal", "type": type(value).__name__, "value": value}


def _node_deps(value: Any) -> set[int]:
    if not isinstance(value, dict):
        return set()
    kind = value.get("kind")
    if kind == "argument":
        return {value["index"]}
    if kind in ("global_read", "call_return"):
        return {-1}
    out: set[int] = set()
    for op in value.get("operands") or ():
        out |= _node_deps(op)
    return out


def _extract_linear_bias(expr: Any, arg_index: int) -> tuple[bool, int]:
    """Return ``(ok, bias)`` where ``expr == arg[arg_index] + bias``."""
    if not isinstance(expr, dict):
        return False, 0
    if expr == _arg_node(arg_index):
        return True, 0
    kind = expr.get("kind")
    ops = expr.get("operands") or ()
    if kind in ("add", "sub") and len(ops) == 2:
        left, right = ops
        if left == _arg_node(arg_index) and right.get("kind") == "literal" and _is_int(right.get("value")):
            delta = right["value"]
            return True, delta if kind == "add" else -delta
        if kind == "add" and right == _arg_node(arg_index) and left.get("kind") == "literal" and _is_int(left.get("value")):
            return True, left["value"]
    return False, 0


def _camera_cache_slots(trace: Mapping[str, Any]) -> tuple[int, int, int] | None:
    slots = [
        w["slot"]
        for i in range(3)
        for w in trace.get("global_writes") or ()
        if w.get("value") == _arg_node(i)
    ]
    return (slots[0], slots[1], slots[2]) if len(slots) == 3 and len(set(slots)) == 3 else None


def _coordinate_delegate(
    flow: NativeFunctionFlow,
    span: Any,
    name: str,
    count: int,
) -> tuple[tuple[float, float], dict[str, Any]] | None:
    if span.args != count or span.locals or span.calls or len(span.instructions) > 64:
        return None
    traced = flow.trace(span.start, non_nil_arguments=range(count))
    calls = traced.get("calls") or ()
    if traced.get("status") != "proven_static_argument_flow" or traced.get("global_writes"):
        return None
    if span.syscalls == (name,):
        if len(calls) == 1 and calls[0].get("arguments") == [_arg_node(i) for i in range(count)]:
            return (1.0, 1.0), calls[0]
        return None
    if span.syscalls != ("FloatToInt", "FloatToInt", name) or len(calls) != 3:
        return None
    expected: list[dict[str, Any]] = []
    factors: list[float] = []
    for idx, conv in enumerate(calls[:2]):
        vals = conv.get("arguments") or ()
        if len(vals) != 1 or vals[0].get("kind") != "mul":
            return None
        ops = vals[0].get("operands") or ()
        if (
            len(ops) != 2
            or ops[0] != _arg_node(idx)
            or ops[1].get("kind") != "literal"
            or ops[1].get("type") != "float"
            or not math.isfinite(ops[1]["value"])
            or not 0 < ops[1]["value"] <= 32
        ):
            return None
        factors.append(float(ops[1]["value"]))
        expected.append(
            {
                "kind": "call_return",
                "call_kind": "syscall",
                "target": "FloatToInt",
                "offset": conv["offset"],
                "arguments": vals,
                "semantics_reviewed": False,
            }
        )
    expected.extend(_arg_node(i) for i in range(2, count))
    if calls[-1].get("name") != name or calls[-1].get("arguments") != expected:
        return None
    return (factors[0], factors[1]), calls[-1]


# ---------------------------------------------------------------------------
# Generic bytecode contract discovery
# ---------------------------------------------------------------------------


def _discover_bg_plane_z(
    doc: Any,
    flow: NativeFunctionFlow,
    functions: Sequence[Any],
    syscalls: Mapping[int, str],
) -> int | None:
    """Discover the native background PrimSetZ default depth from the BG primary loader."""
    # Preferred generic path (mirrors native_scene_camera.background_plane):
    # trace the discovered visual loader family down to PrimSetZ.
    regions = _function_regions(doc)
    family = _discover_visual_loader_family(regions).get("selected")
    if family:
        primary = int(family[0]["start"])
        arity = int(family[0]["args"])
        depths: set[int] = set()
        budget = [128]
        ok_flow = True

        def visit(address: int, values: tuple[dict[str, Any], ...], ancestors: tuple[int, ...] = ()) -> None:
            nonlocal ok_flow
            budget[0] -= 1
            if budget[0] < 0 or address in ancestors or len(ancestors) > 8:
                ok_flow = False
                return
            lits = {
                i: v["value"]
                for i, v in enumerate(values)
                if v.get("kind") == "literal"
            }
            tr = flow.trace(address, literal_arguments=lits, max_joined_values=128)
            if tr.get("status") != "proven_static_argument_flow":
                ok_flow = False
                return
            for call in tr.get("calls") or ():
                cargs = tuple(_subst_flow_node(v, values) for v in call.get("arguments") or ())
                if call.get("kind") == "call":
                    visit(int(call["address"]), cargs, (*ancestors, address))
                elif call.get("name") == "PrimSetZ":
                    if (
                        len(cargs) == 2
                        and cargs[1].get("kind") == "literal"
                        and _is_int(cargs[1].get("value"))
                        and 500 <= cargs[1]["value"] <= 10000
                    ):
                        depths.add(cargs[1]["value"])
                    else:
                        ok_flow = False

        init_vals = (_lit_node("BG_FVP_CAMERA_REFERENCE"),) + (_lit_node(None),) * (arity - 1)
        visit(primary, init_vals)
        if ok_flow and len(depths) == 1:
            return next(iter(depths))

    # Fallback: direct scan for single-function BG loader calling GraphLoad + PrimSetZ + PrimSetRS.
    depths_fb: set[int] = set()
    for f in functions:
        if not (6 <= f.args <= 10) or len(f.instructions) < 40 or len(f.instructions) > 400:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"PrimSetZ", "PrimSetRS"}.issubset(sc) or "PartsLoad" in sc:
            continue
        # In split loaders a callee reads the image, this function places the plane.
        plane_setup = f.args == 8 and {"MotionMoveZStop", "PrimSetOP", "PrimSetXY", "PrimSetAlpha", "GraphRGB"} <= sc
        if not plane_setup and not any(
            i.mnemonic == "push_string" and i.text and i.text.lower().startswith("graph_bg/")
            for i in f.instructions
        ):
            continue
        ins = f.instructions
        base_slot = -(f.args + 1)
        z_slots: set[int] = set()
        for idx, op in enumerate(ins):
            if op.mnemonic == "syscall" and syscalls.get(op.operands.get("id")) == "PrimSetZ":
                if idx >= 1 and ins[idx - 1].mnemonic == "push_stack":
                    z_slots.add(ins[idx - 1].operands.get("value"))
                elif idx >= 1 and ins[idx - 1].mnemonic in _INT_PUSHES:
                    val = ins[idx - 1].operands.get("value")
                    if _is_int(val) and 500 <= val <= 10000:
                        depths_fb.add(val)
        for z_slot in z_slots:
            if not _is_int(z_slot) or not (base_slot <= z_slot <= -2):
                continue
            for idx in range(len(ins) - 5):
                if (
                    ins[idx].mnemonic == "push_stack"
                    and ins[idx].operands.get("value") == z_slot
                    and ins[idx + 1].mnemonic == "push_nil"
                    and ins[idx + 2].mnemonic == "set_e"
                    and ins[idx + 3].mnemonic == "jz"
                ):
                    val, nxt = _read_signed_int(ins, idx + 4)
                    if (
                        val is not None
                        and 500 <= val <= 10000
                        and nxt < len(ins)
                        and ins[nxt].mnemonic == "pop_stack"
                        and ins[nxt].operands.get("value") == z_slot
                    ):
                        depths_fb.add(val)
    return next(iter(depths_fb)) if len(depths_fb) == 1 else None


def _discover_camera(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
) -> _CameraContract | None:
    """Structurally discover V3DMotion/V3DSet camera wrappers and coordinate scale."""
    flow = NativeFunctionFlow(doc)
    motion_delegates = {
        s.start: recipe
        for s in functions
        if (recipe := _coordinate_delegate(flow, s, "V3DMotion", 6)) is not None
    }

    move_candidates: list[tuple[Any, tuple[float, float], tuple[int, int, int], int, tuple[Any, ...], int | None]] = []
    for span in functions:
        if span.args not in (11, 12) or span.locals or len(span.instructions) > 256:
            continue
        if "V3DMotionTest" not in span.syscalls:
            continue
        ok_curves = True
        factors: tuple[float, float] | None = None
        caches: tuple[int, int, int] | None = None
        dur_bias: int | None = None
        fast_path: int | None = None
        tail_args: tuple[Any, ...] = (True, 0, -1, 0, 1, None) + ((-1,) if span.args == 12 else ())

        for curve in (2, 3):
            params: dict[int, Any] = {4: curve, 6: 0, 7: -1, 8: 0, 9: 1, 10: None}
            if span.args == 12:
                params[11] = -1
            trace = flow.trace(
                span.start,
                literal_arguments=params,
                non_nil_arguments=(0, 1, 2, 3, 5),
                max_joined_values=128,
                max_instructions=2048,
            )
            if trace.get("status") != "proven_static_argument_flow":
                ok_curves = False
                break
            calls = trace.get("calls") or ()
            cur_cache = _camera_cache_slots(trace)
            if cur_cache is None:
                ok_curves = False
                break
            cur_fast: int | None = None
            if span.args == 11:
                moves = [c for c in calls if c.get("kind") == "call"]
                if (
                    len(moves) != 1
                    or moves[0].get("address") not in motion_delegates
                    or any(
                        c.get("kind") == "syscall"
                        and (c.get("name") != "ControlPulse" or c.get("arguments"))
                        for c in calls
                    )
                ):
                    ok_curves = False
                    break
                cur_factors = motion_delegates[moves[0]["address"]][0]
            else:
                moves = [c for c in calls if c.get("kind") == "syscall" and c.get("name") == "V3DMotion"]
                instant = [c for c in calls if c.get("kind") == "call"]
                if (
                    len(moves) != 1
                    or len(instant) > 1
                    or any(
                        c.get("kind") == "syscall"
                        and c.get("name") != "V3DMotion"
                        and (c.get("name") != "ControlPulse" or c.get("arguments"))
                        for c in calls
                    )
                ):
                    ok_curves = False
                    break
                if instant:
                    icall = instant[0]
                    quick = by_start.get(icall.get("address"))
                    if (
                        quick is None
                        or quick.args != 4
                        or quick.locals
                        or len(quick.instructions) > 128
                        or icall.get("arguments") != [_arg_node(0), _arg_node(1), _arg_node(2), _lit_node(0)]
                    ):
                        ok_curves = False
                        break
                    fast = flow.trace(quick.start, literal_arguments={3: 0}, non_nil_arguments=(0, 1, 2))
                    fcalls_q = fast.get("calls") or ()
                    if (
                        fast.get("status") != "proven_static_argument_flow"
                        or len(fcalls_q) != 1
                        or fcalls_q[0].get("name") != "V3DMotion"
                        or fcalls_q[0].get("arguments")
                        != [_arg_node(0), _arg_node(1), _arg_node(2), _lit_node(1), _lit_node(1), _lit_node(None)]
                        or _camera_cache_slots(fast) != cur_cache
                    ):
                        ok_curves = False
                        break
                    cur_fast = quick.start
                cur_factors = (1.0, 1.0)

            vals = moves[0].get("arguments") or ()
            if (
                len(vals) != 6
                or vals[:3] != [_arg_node(0), _arg_node(1), _arg_node(2)]
                or vals[4:] != [_lit_node(curve), _arg_node(5)]
            ):
                ok_curves = False
                break

            # Extract exact linear duration offset: V3DMotion_dur == arg3 - move_dur_bias.
            # Notice: NativeFunctionFlow may join the clamp branch (<=0 -> 1) with (arg3 - 25).
            dur_expr = vals[3]
            if dur_expr.get("kind") == "choice":
                non_const = [
                    op for op in dur_expr.get("operands") or ()
                    if not (op.get("kind") == "literal" and _is_int(op.get("value")))
                ]
                # A fast-forward branch can scale the already clamped time.
                # Read the unscaled branch only if all alternatives use the
                # same base subtraction, and no other input can affect it.
                direct = [x for x in non_const if _extract_linear_bias(x, 3)[0]]
                def scaled_from(x, base):
                    if x == base or x == _lit_node(1):
                        return True
                    seq = x.get("operands", ())
                    if x.get("kind") == "choice":
                        return bool(seq) and all(scaled_from(v, base) for v in seq)
                    return (x.get("kind") in ("mul", "div") and len(seq) == 2
                            and seq[1].get("kind") == "literal" and _is_int(seq[1].get("value"))
                            and seq[1]["value"] > 0 and scaled_from(seq[0], base))

                if len(direct) == 1 and all(scaled_from(x, direct[0]) for x in non_const):
                    dur_expr = direct[0]
            lin_ok, signed_delta = _extract_linear_bias(dur_expr, 3)
            cur_bias: int | None = -signed_delta if lin_ok else None
            if cur_bias is None:
                # Two-point concrete verification when symbolic choice retains extra branches.
                concs: list[int] = []
                for probe in (500, 1200):
                    tr_p = flow.trace(
                        span.start,
                        literal_arguments={**params, 3: probe},
                        non_nil_arguments=(0, 1, 2, 5),
                        max_joined_values=128,
                        max_instructions=2048,
                    )
                    if tr_p.get("status") != "proven_static_argument_flow":
                        break
                    pcalls = tr_p.get("calls") or ()
                    pmoves = (
                        [c for c in pcalls if c.get("kind") == "call" and c.get("address") in motion_delegates]
                        if span.args == 11
                        else [c for c in pcalls if c.get("kind") == "syscall" and c.get("name") == "V3DMotion"]
                    )
                    if len(pmoves) != 1:
                        break
                    dv = (pmoves[0].get("arguments") or ())[3]
                    if dv.get("kind") == "literal" and _is_int(dv.get("value")):
                        concs.append(dv["value"])
                if len(concs) == 2 and concs[1] - concs[0] == 700:
                    cur_bias = 500 - concs[0]
            if cur_bias is None or not (0 <= cur_bias <= 100):
                ok_curves = False
                break

            if (
                (factors is not None and factors != cur_factors)
                or (caches is not None and caches != cur_cache)
                or (dur_bias is not None and dur_bias != cur_bias)
                or (fast_path is not None and fast_path != cur_fast)
            ):
                ok_curves = False
                break
            factors = cur_factors
            caches = cur_cache
            dur_bias = cur_bias
            fast_path = cur_fast

        if ok_curves and factors is not None and caches is not None and dur_bias is not None:
            move_candidates.append((span, factors, caches, dur_bias, tail_args, fast_path))

    if len(move_candidates) != 1:
        return None
    move_span, factors, caches, dur_bias, tail_args, fast_path = move_candidates[0]

    # Discover 4-arg V3DMotionStop + V3DSet reset wrapper (proves native baseline coordinates).
    set_delegates = {
        s.start
        for s in functions
        if (recipe := _coordinate_delegate(flow, s, "V3DSet", 3)) is not None and recipe[0] == factors
    }
    reset_candidates: list[tuple[Any, tuple[int, int, int], Any]] = []
    for span in functions:
        if (
            span.args != 4
            or span.locals
            or len(span.instructions) > 128
            or span.syscalls not in (("V3DMotionStop",), ("V3DMotionStop", "V3DSet"))
        ):
            continue
        matched_arg3 = None
        matched_base: tuple[int, int, int] | None = None
        for arg3_val in (0, None):
            defaults = flow.trace(span.start, literal_arguments={0: None, 1: None, 2: None, 3: arg3_val})
            forwards = flow.trace(span.start, literal_arguments={3: arg3_val}, non_nil_arguments=(0, 1, 2))
            if (
                defaults.get("status") != "proven_static_argument_flow"
                or forwards.get("status") != "proven_static_argument_flow"
            ):
                continue

            def is_setter(call: Mapping[str, Any]) -> bool:
                return (
                    (call.get("kind") == "call" and call.get("address") in set_delegates)
                    or (factors == (1.0, 1.0) and call.get("kind") == "syscall" and call.get("name") == "V3DSet")
                )

            dcalls = [c for c in defaults.get("calls") or () if is_setter(c)]
            fcalls = [c for c in forwards.get("calls") or () if is_setter(c)]
            if (
                len(dcalls) != 1
                or len(fcalls) != 1
                or dcalls[0].get("address") != fcalls[0].get("address")
                or dcalls[0].get("kind") != fcalls[0].get("kind")
                or any(
                    not is_setter(c) and not (c.get("name") == "V3DMotionStop" and not c.get("arguments"))
                    for c in [*(defaults.get("calls") or ()), *(forwards.get("calls") or ())]
                )
                or fcalls[0].get("arguments") != [_arg_node(0), _arg_node(1), _arg_node(2)]
            ):
                continue
            dargs = dcalls[0].get("arguments") or ()
            if len(dargs) != 3 or any(v.get("kind") != "literal" or not _is_int(v.get("value")) for v in dargs):
                continue
            matched_arg3 = arg3_val
            matched_base = (dargs[0]["value"], dargs[1]["value"], dargs[2]["value"])
            break
        if matched_base is not None:
            reset_candidates.append((span, matched_base, matched_arg3))

    if len(reset_candidates) != 1:
        return None
    reset_span, raw_base, reset_arg3 = reset_candidates[0]

    # Prefer the move wrapper's proven 4-arg fast-path cut (e.g. Sakura 0x5261B) when present,
    # since it updates the same camera cache globals and clears pending fast-cut flags.
    if fast_path is not None:
        cut_target = fast_path
        cut_arity = 4
        cut_arg3: Any = 0
    else:
        cut_target = reset_span.start
        cut_arity = reset_span.args
        cut_arg3 = reset_arg3

    # Discover optional 0-arg camera reset wrapper calling cut_target directly with baseline/zeros.
    reset_target: int | None = None
    for span in functions:
        if span.args == 0 and span.locals == 0 and len(span.instructions) <= 16 and span.calls == (cut_target,):
            tr = flow.trace(span.start)
            calls = tr.get("calls") or ()
            if (
                tr.get("status") == "proven_static_argument_flow"
                and len(calls) == 1
                and calls[0].get("address") == cut_target
                and all(
                    a.get("kind") == "literal" and a.get("value") in (None, 0, raw_base[idx] if idx < 3 else 0)
                    for idx, a in enumerate(calls[0].get("arguments") or ())
                )
            ):
                reset_target = span.start
                break

    plane_z = _discover_bg_plane_z(doc, flow, functions, syscalls)
    if plane_z is None:
        return None
    distance = plane_z - raw_base[2]
    if distance <= 0:
        return None

    # Determine proven Studio (1280x720) -> native XY conversion scale.
    if factors == (1.0, 1.0) and raw_base[:2] == (0, 0) and plane_z == 2000 and move_span.args == 12:
        # Imported shot coordinates use the explicit zero point, which can
        # differ from the nil/default reset depth. Use the verified instant
        # path in the motion wrapper, with explicit coordinates.
        ordinary = flow.trace(move_span.start, literal_arguments={i: None for i in range(4, 12)},
                              non_nil_arguments=(0, 1, 2, 3), max_joined_values=128, max_instructions=2048)
        motions = [c for c in ordinary.get("calls", ()) if c.get("name") == "V3DMotion"]
        if len(motions) != 1 or motions[0]["arguments"][4:] != [_lit_node(3), _lit_node(None)]:
            return None
        if fast_path is None:
            return None
        reset_target, raw_base = None, (0, 0, 0)
        # Sakura 1280x720 direct V3D projection: x = (cx - 640) * 2, y = (cy - 360) * 2
        xy_scale = (2.0, 2.0)
    elif factors != (1.0, 1.0) and raw_base[0] == 0 and raw_base[1] == 0 and raw_base[2] < 0:
        # HD scaled-coordinate delegate (e.g. Hoshi 1920x1080 with factors (2.4, 1.8), distance 2100)
        xy_scale = (1.5 * distance / (factors[0] * 1000.0), 1.5 * distance / (factors[1] * 1000.0))
    else:
        return None

    return _CameraContract(
        move_target=move_span.start,
        move_arity=move_span.args,
        move_dur_bias=dur_bias,
        move_default_curve=3,
        move_tail_args=tail_args,
        cut_target=cut_target,
        cut_arity=cut_arity,
        cut_arg3=cut_arg3,
        reset_target=reset_target,
        plane_z=plane_z,
        baseline=raw_base,
        xy_scale=xy_scale,
    )


def _extract_slot_add_bias_before_syscall(
    ins: Sequence[Any],
    syscalls: Mapping[int, str],
    slot: int,
    syscall_name: str,
) -> int:
    """Detect ``push_stack slot; push_i* K; add`` feeding ``syscall_name``."""
    biases: set[int] = set()
    n = len(ins)
    for idx, op in enumerate(ins):
        if op.mnemonic == "syscall" and syscalls.get(op.operands.get("id")) == syscall_name:
            if (
                idx >= 3
                and ins[idx - 1].mnemonic == "add"
                and ins[idx - 2].mnemonic in _INT_PUSHES
                and ins[idx - 3].mnemonic == "push_stack"
                and ins[idx - 3].operands.get("value") == slot
            ):
                val = ins[idx - 2].operands.get("value")
                if _is_int(val) and val >= 0:
                    biases.add(val)
            elif (
                idx >= 1
                and ins[idx - 1].mnemonic == "push_stack"
                and ins[idx - 1].operands.get("value") == slot
            ):
                biases.add(0)
    return next(iter(biases)) if len(biases) == 1 else -1


def _discover_bgm(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
) -> _BgmContract | None:
    """Structurally discover 5-arg BGM dispatcher, 1-arg track wrappers, and 1-arg BGM stop."""
    flow = NativeFunctionFlow(doc)
    dispatch_candidates = []

    for f in functions:
        if f.args != 5 or len(f.instructions) < 25:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"AudioLoad", "AudioPlay", "AudioVol", "AudioStop"}.issubset(sc):
            continue
        prefixes = {
            i.text.lower()
            for i in f.instructions
            if i.mnemonic == "push_string" and i.text and i.text.lower() in ("bgm/", "bgm2/")
        }
        if "bgm/" not in prefixes:
            continue
        # Verify loop & volume argument flow using NativeFunctionFlow (mirrors native_audio._bind_bgm)
        tr_loop = flow.trace(
            f.start,
            literal_arguments={1: 800, 2: 1, 3: 63, 4: 1},
            non_nil_arguments={0},
            max_joined_values=128,
            max_instructions=2048,
        )
        tr_once = flow.trace(
            f.start,
            literal_arguments={1: 800, 2: 0, 3: 63, 4: 1},
            non_nil_arguments={0},
            max_joined_values=128,
            max_instructions=2048,
        )
        if (
            tr_loop.get("status") != "proven_static_argument_flow"
            or tr_once.get("status") != "proven_static_argument_flow"
        ):
            continue
        loop_plays = [c for c in tr_loop.get("calls") or () if c.get("name") == "AudioPlay"]
        once_plays = [c for c in tr_once.get("calls") or () if c.get("name") == "AudioPlay"]
        loop_vols = [c for c in tr_loop.get("calls") or () if c.get("name") == "AudioVol"]
        if (
            len(loop_plays) != 1
            or loop_plays[0].get("arguments")[1] != _lit_node(True)
            or len(once_plays) != 1
            or once_plays[0].get("arguments")[1] != _lit_node(None)
            or len(loop_vols) != 1
            or loop_vols[0].get("arguments")[1:] != [_lit_node(63), _lit_node(None)]
        ):
            continue

        # Determine fade-out duration bias for previous slot AudioStop (arg1 = 800 in trace)
        tr_stops = [c for c in tr_loop.get("calls") or () if c.get("name") == "AudioStop"]
        # The last AudioStop in the dispatcher stops the previous BGM slot with arg1 (+ bias).
        play_dur_bias = 0
        bias_found = False
        for st_call in reversed(tr_stops):
            dur_node = st_call.get("arguments")[1]
            if dur_node.get("kind") == "literal" and _is_int(dur_node.get("value")):
                v = dur_node["value"]
                if v >= 800 and (v - 800) in (0, 500, 1000, 1500, 2000):
                    play_dur_bias = v - 800
                    bias_found = True
                    break
        if not bias_found:
            # Verify via instruction pattern on slot -5 (arg1)
            inspected = _extract_slot_add_bias_before_syscall(f.instructions, syscalls, -5, "AudioStop")
            if inspected < 0:
                # The dispatcher can delegate the fade of the previous channel.
                # Follow just the helper receiving the selected fade duration.
                delegates = [c["address"] for c in tr_loop["calls"] if c.get("kind") == "call"
                             and c["arguments"] == [_lit_node(800)]]
                if len(delegates) == 1:
                    child = by_start[delegates[0]]
                    if child.args == 1 and child.syscalls == ("AudioStop",) and not child.calls:
                        stop = flow.trace(child.start, non_nil_arguments=(0,))
                        calls = stop.get("calls", ())
                        if len(calls) == 1 and calls[0].get("name") == "AudioStop":
                            ok, bias = _extract_linear_bias(calls[0]["arguments"][1], 0)
                            if ok:
                                inspected = bias
            if inspected < 0:
                continue
            play_dur_bias = inspected

        # The fifth argument may select a second archive, not force a restart.
        archives = set()
        for selector, prefix in ((None, "bgm/"), (2, "bgm2/")):
            if prefix not in prefixes:
                continue
            route = flow.trace(f.start, literal_arguments={1: 800, 2: 1, 3: 63, 4: selector},
                               non_nil_arguments={0}, max_joined_values=128, max_instructions=2048)
            loads = [c["arguments"][1] for c in route.get("calls", ()) if c.get("name") == "AudioLoad"]
            if route.get("status") == "proven_static_argument_flow" and len(loads) == 1 and any(
                v.get("kind") == "literal" and str(v.get("value")).lower() == prefix
                for v in loads[0].get("operands", ())
            ):
                archives.add(prefix.rstrip("/") + ".bin")
        if archives:
            dispatch_candidates.append((f, frozenset(archives), play_dur_bias))

    if len(dispatch_candidates) != 1:
        return None
    disp_fn, archives, play_dur_bias = dispatch_candidates[0]

    # Discover 1-arg BGM track wrappers calling disp_fn
    wrappers_by_track: dict[int, int] = {}
    forwards_vol_all = True
    for f in functions:
        if f.args != 1 or disp_fn.start not in f.calls or len(f.instructions) > 25:
            continue
        ins = f.instructions
        call_idx = next(
            (i for i, op in enumerate(ins) if op.mnemonic == "call" and op.operands["target"] == disp_fn.start),
            None,
        )
        if call_idx is None or call_idx < 5:
            continue
        # Expect 5 pushes feeding disp_fn: track_id, nil, nil, stack(-2) [or nil], nil
        pushes: list[tuple[str, Any]] = []
        ok = True
        for op in ins[call_idx - 5 : call_idx]:
            if op.mnemonic in _INT_PUSHES:
                pushes.append(("int", op.operands["value"]))
            elif op.mnemonic == "push_nil":
                pushes.append(("nil", None))
            elif op.mnemonic == "push_stack" and op.operands["value"] == -2:
                pushes.append(("arg0", None))
            else:
                ok = False
                break
        if not ok or len(pushes) != 5 or pushes[0][0] != "int":
            continue
        track_id = pushes[0][1]
        if not _is_int(track_id) or track_id <= 0:
            continue
        if pushes[1][0] != "nil" or pushes[2][0] != "nil" or pushes[4][0] != "nil":
            continue
        if pushes[3][0] != "arg0":
            forwards_vol_all = False
        wrappers_by_track.setdefault(track_id, f.start)

    # Discover 1-arg BGM_STOP function (calls AudioStop without AudioLoad/SoundStop)
    stop_candidates: list[tuple[Any, int]] = []
    for f in functions:
        if f.args != 1 or len(f.instructions) > 80:
            continue
        sc = _func_syscalls(f, syscalls)
        if "AudioStop" not in sc or sc.intersection({"AudioLoad", "AudioPlay", "SoundStop", "SoundLoad"}):
            continue
        # Two-point concrete abstract interpretation proves exact AudioStop dur = arg0 + bias.
        probe_vals: list[int] = []
        for probe in (500, 1200):
            tr = flow.trace(f.start, literal_arguments={0: probe}, max_joined_values=64)
            if tr.get("status") != "proven_static_argument_flow":
                break
            astops = [c for c in tr.get("calls") or () if c.get("name") == "AudioStop"]
            if not astops:
                break
            durs = {
                c["arguments"][1]["value"]
                for c in astops
                if len(c.get("arguments") or ()) == 2
                and c["arguments"][1].get("kind") == "literal"
                and _is_int(c["arguments"][1].get("value"))
            }
            if len(durs) != 1:
                break
            probe_vals.append(next(iter(durs)))
        if len(probe_vals) == 2 and probe_vals[1] - probe_vals[0] == 700 and 0 <= probe_vals[0] - 500 <= 5000:
            stop_candidates.append((f, probe_vals[0] - 500))
            continue
        # Fallback only if flow tracing hit an unmodeled branch.
        bias = _extract_slot_add_bias_before_syscall(f.instructions, syscalls, -2, "AudioStop")
        if bias >= 0:
            stop_candidates.append((f, bias))

    stop_target: int | None = None
    stop_arity = 1
    stop_dur_bias = 0
    if len(stop_candidates) == 1:
        stop_fn, stop_dur_bias = stop_candidates[0]
        stop_target = stop_fn.start
        stop_arity = stop_fn.args
    elif len(stop_candidates) > 1:
        # Prefer the candidate with the fewest instructions & no extra calls (canonical BGM stop)
        pure = [(f, b) for f, b in stop_candidates if not f.calls]
        if len(pure) == 1:
            stop_fn, stop_dur_bias = pure[0]
            stop_target = stop_fn.start
            stop_arity = stop_fn.args

    return _BgmContract(
        dispatch_target=disp_fn.start,
        dispatch_arity=disp_fn.args,
        archives=archives,
        wrappers_by_track=wrappers_by_track,
        wrapper_forwards_volume=forwards_vol_all,
        play_dur_bias=play_dur_bias,
        stop_target=stop_target,
        stop_arity=stop_arity,
        stop_dur_bias=stop_dur_bias,
    )


def _discover_se(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
) -> _SeContract | None:
    """Structurally discover 4-arg/5-arg SE play/stop, system SE, stop-all SE, and ENV functions."""
    flow = NativeFunctionFlow(doc)
    se_candidates: list[tuple[Any, bool, bool]] = []

    for f in functions:
        if f.args not in (4, 5) or len(f.instructions) < 20:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"SoundLoad", "SoundPlay", "SoundVol", "SoundStop", "IntToText"}.issubset(sc):
            continue
        if not any(i.mnemonic == "push_string" and i.text and i.text.lower() == "se/" for i in f.instructions):
            continue
        if f.args == 4:
            # Hoshi-style 4-arg: (id, dur_for_stop, mode[1=play,0/-1=stop], vol)
            tr_play = flow.trace(
                f.start,
                literal_arguments={1: None, 2: 1},
                non_nil_arguments={0, 3},
                max_joined_values=128,
            )
            if tr_play.get("status") != "proven_static_argument_flow":
                continue
            names = [c.get("name") for c in tr_play.get("calls") or ()]
            if names != ["IntToText", "SoundStop", "SoundType", "SoundLoad", "SoundVol", "SoundPlay"]:
                continue
            vol_call = tr_play["calls"][4]
            play_call = tr_play["calls"][5]
            if (
                vol_call.get("arguments")[1:] != [_arg_node(3), _lit_node(None)]
                or play_call.get("arguments")[1:] != [_lit_node(None), _lit_node(None)]
            ):
                continue
            se_candidates.append((f, False, False))
        else:
            # Sakura-style 5-arg: (id, loop_or_stop_dur, mode[1/None=play, 0=stop], vol, fade_in_ms)
            tr_oneshot = flow.trace(
                f.start,
                literal_arguments={1: None, 2: 1, 3: 63, 4: None},
                non_nil_arguments={0},
                max_joined_values=128,
                max_instructions=4096,
            )
            tr_loop = flow.trace(
                f.start,
                literal_arguments={1: 1, 2: 1, 3: 63, 4: 250},
                non_nil_arguments={0},
                max_joined_values=128,
                max_instructions=4096,
            )
            tr_stop = flow.trace(
                f.start,
                literal_arguments={1: 300, 2: 0, 3: None, 4: None},
                non_nil_arguments={0},
                max_joined_values=128,
                max_instructions=4096,
            )
            if (
                tr_oneshot.get("status") != "proven_static_argument_flow"
                or tr_loop.get("status") != "proven_static_argument_flow"
                or tr_stop.get("status") != "proven_static_argument_flow"
            ):
                continue
            os_plays = [c for c in tr_oneshot.get("calls") or () if c.get("name") == "SoundPlay"]
            lp_plays = [c for c in tr_loop.get("calls") or () if c.get("name") == "SoundPlay"]
            lp_vols = [c for c in tr_loop.get("calls") or () if c.get("name") == "SoundVol"]
            st_stops = [c for c in tr_stop.get("calls") or () if c.get("name") == "SoundStop"]
            if len(os_plays) != 1 or len(lp_plays) != 1 or not lp_vols or not st_stops:
                continue
            # SoundPlay(slot, loop_flag, fade_in_ms)
            if os_plays[0]["arguments"][1] not in (_lit_node(None), _lit_node(0)):
                continue
            if lp_plays[0]["arguments"][1] not in (_lit_node(True), _lit_node(1)):
                continue
            supports_fade = lp_plays[0]["arguments"][2] == _lit_node(250)
            if not any(v["arguments"][1] == _lit_node(63) for v in lp_vols):
                continue
            if not any(s["arguments"][1] == _lit_node(300) for s in st_stops):
                continue
            se_candidates.append((f, True, supports_fade))

    if len(se_candidates) != 1:
        return None
    se_fn, supports_loop, supports_fade_in = se_candidates[0]

    # Discover optional system SE function (loads "se/9..." with 1 arg)
    sys_se_target: int | None = None
    sys_se_arity = 0
    sys_se_base = 9000
    for f in functions:
        if f.start == se_fn.start or f.args not in (1, 2, 3) or len(f.instructions) > 80:
            continue
        sc = _func_syscalls(f, syscalls)
        if not {"SoundLoad", "SoundPlay"}.issubset(sc):
            continue
        if any(i.mnemonic == "push_string" and i.text and i.text.lower() == "se/9" for i in f.instructions):
            sys_se_target = f.start
            sys_se_arity = f.args
            break
        if any(i.mnemonic == "push_i16" and i.operands.get("value") == 9000 for i in f.instructions) and any(
            i.mnemonic == "push_string" and i.text and i.text.lower() == "se/" for i in f.instructions
        ):
            sys_se_target = f.start
            sys_se_arity = f.args
            break

    # Discover optional 1-arg SE stop-all function (calls SoundStop without SoundLoad/AudioStop)
    stop_all_candidates: list[Any] = []
    for f in functions:
        if f.args != 1 or len(f.instructions) > 120 or f.calls:
            continue
        sc = _func_syscalls(f, syscalls)
        if "SoundStop" in sc and not sc.intersection({"SoundLoad", "SoundPlay", "AudioStop", "AudioLoad"}):
            # Must call SoundStop multiple times or inside a loop (all SE channels), not a single ENV slot.
            stop_count = sum(
                1 for i in f.instructions if i.mnemonic == "syscall" and syscalls.get(i.operands.get("id")) == "SoundStop"
            )
            has_back_jmp = any(
                i.mnemonic in ("jmp", "jz") and i.operands.get("target", 0) < i.offset for i in f.instructions
            )
            if stop_count >= 2 or has_back_jmp:
                stop_all_candidates.append(f)
    stop_all_target = stop_all_candidates[0].start if len(stop_all_candidates) == 1 else None
    stop_all_arity = stop_all_candidates[0].args if len(stop_all_candidates) == 1 else 1

    # Discover optional ENV play / stop / unmute functions ("se_env/")
    env_play_target: int | None = None
    env_play_arity = 0
    env_stop_target: int | None = None
    env_stop_arity = 1
    env_unmute_target: int | None = None
    env_play_cands: list[Any] = []
    for f in functions:
        if not (1 <= f.args <= 5) or len(f.instructions) > 200:
            continue
        sc = _func_syscalls(f, syscalls)
        if not ({"SoundLoad", "SoundPlay"}.issubset(sc) or {"AudioLoad", "AudioPlay"}.issubset(sc)):
            continue
        if any(i.mnemonic == "push_string" and i.text and i.text.lower() == "se_env/" for i in f.instructions):
            env_play_cands.append(f)
    if len(env_play_cands) == 1:
        ep = env_play_cands[0]
        env_play_target = ep.start
        env_play_arity = ep.args
        # Find the ENV mute global read in env_play (guarded by push_global G; push_true; set_e; jz -> ret)
        env_mute_globals: set[int] = set()
        eins = ep.instructions
        for idx in range(min(len(eins) - 4, 24)):
            if (
                eins[idx].mnemonic == "push_global"
                and eins[idx + 1].mnemonic == "push_true"
                and eins[idx + 2].mnemonic == "set_e"
                and eins[idx + 3].mnemonic == "jz"
            ):
                env_mute_globals.add(eins[idx].operands["value"])
        if len(env_mute_globals) == 1:
            mg = next(iter(env_mute_globals))
            stop_env_cands = []
            unmute_cands = []
            for f in functions:
                if f.args == 1 and len(f.instructions) <= 80:
                    sc = _func_syscalls(f, syscalls)
                    if ("SoundStop" in sc or "AudioStop" in sc) and not sc.intersection({"SoundLoad", "AudioLoad"}):
                        if any(
                            i.mnemonic == "pop_global"
                            and i.operands.get("value") == mg
                            and idx > 0
                            and f.instructions[idx - 1].mnemonic == "push_true"
                            for idx, i in enumerate(f.instructions)
                        ):
                            stop_env_cands.append(f)
                elif f.args == 0 and len(f.instructions) <= 8 and not f.calls and not f.syscalls:
                    if any(
                        i.mnemonic == "pop_global"
                        and i.operands.get("value") == mg
                        and idx > 0
                        and f.instructions[idx - 1].mnemonic == "push_nil"
                        for idx, i in enumerate(f.instructions)
                    ):
                        unmute_cands.append(f)
            if len(stop_env_cands) == 1:
                env_stop_target = stop_env_cands[0].start
                env_stop_arity = stop_env_cands[0].args
            if len(unmute_cands) == 1:
                env_unmute_target = unmute_cands[0].start

    return _SeContract(
        play_target=se_fn.start,
        play_arity=se_fn.args,
        supports_loop=supports_loop,
        supports_fade_in=supports_fade_in,
        stop_mode_arg=0,
        play_mode_arg=1,
        sys_se_target=sys_se_target,
        sys_se_arity=sys_se_arity,
        sys_se_base=sys_se_base,
        stop_all_target=stop_all_target,
        stop_all_arity=stop_all_arity,
        env_play_target=env_play_target,
        env_play_arity=env_play_arity,
        env_stop_target=env_stop_target,
        env_stop_arity=env_stop_arity,
        env_unmute_target=env_unmute_target,
    )


def _discover_particles(doc: Any, functions: Sequence[Any]) -> _ParticleContract | None:
    try:
        info = _discover_native_particles(doc, functions=list(functions))
    except (ValueError, KeyError):
        return None
    start = info.get("start")
    stop = info.get("stop")
    presets = info.get("presets") or ()
    if not _is_int(start) or not _is_int(stop) or not presets:
        return None
    preset_ids = frozenset(p["id"] for p in presets if _is_int(p.get("id")))
    if not preset_ids:
        return None
    return _ParticleContract(start_target=start, stop_target=stop, preset_ids=preset_ids)


def _discover_cg_motion_contract(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
) -> _CgMotionContract | None:
    load_spec = discover_cg_load(functions, by_start, doc)
    motion_spec = discover_cg_motion(by_start, doc, load_spec)
    if motion_spec is None:
        return None
    sx, sy = projection_scale(motion_spec)
    if sx <= 0 or sy <= 0:
        return None
    return _CgMotionContract(spec=motion_spec, scale_x=float(sx), scale_y=float(sy))


def _discover_actor_motion_contract(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
) -> _ActorMotionContract | None:
    portraits = discover_portraits(functions)
    if portraits.dispatcher is None:
        return None
    spec = discover_actor_motion(by_start, doc, portrait_dispatch_target=portraits.dispatcher)
    if spec is None or spec.args_count != 9:
        return None
    # Verify standard Sakura-family 600 / (z - 400) portrait scale from bytecode rules.
    rs0 = spec.size_rs_scales.get(0)
    zoff0 = spec.size_z_offsets.get(0)
    if rs0 != 600 or zoff0 != -400:
        return None
    return _ActorMotionContract(
        spec=spec,
        wait_arg=0,
        hide_msg_arg=1,
        default_rs_scale=rs0,
        default_z_offset=zoff0,
    )


def _discover_prelude_commit_targets(
    doc: Any,
    functions: Sequence[Any],
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
) -> frozenset[int]:
    targets: set[int] = set()
    targets.update(dissolve_targets(functions))
    pcom = discover_portrait_commit(by_start, doc)
    if pcom is not None:
        targets.add(pcom.wrapper_target)
    ws = discover_wait_sync(by_start, doc)
    if ws is not None:
        targets.update(ws.all_targets)
    # 9-arg Dissolve/wipe transition wrappers (e.g. Sakura 0x55D3D, Hoshi 0x57F42)
    for f in functions:
        if f.args == 9 and "Dissolve" in _func_syscalls(f, syscalls):
            targets.add(f.start)
    return frozenset(targets)


@lru_cache(maxsize=2)
def _discover_contracts_cached(clean_bytes: bytes) -> _ExtraContracts:
    doc = parse_bytes(clean_bytes, encoding="sjis")
    functions = tuple(_function_spans(doc))
    by_start = {f.start: f for f in functions}
    syscalls = _syscall_map(doc)

    shakes = shake_targets(by_start)
    shake_contract = _ShakeContract(target=next(iter(shakes))) if len(shakes) == 1 else None

    return _ExtraContracts(
        doc=doc,
        functions=functions,
        by_start=by_start,
        camera=_discover_camera(doc, functions, by_start, syscalls),
        bgm=_discover_bgm(doc, functions, by_start, syscalls),
        se=_discover_se(doc, functions, by_start, syscalls),
        particle=_discover_particles(doc, functions),
        cg_motion=_discover_cg_motion_contract(doc, functions, by_start),
        shake=shake_contract,
        actor_motion=_discover_actor_motion_contract(doc, functions, by_start),
        prelude_commit_targets=_discover_prelude_commit_targets(doc, functions, by_start, syscalls),
    )


# ---------------------------------------------------------------------------
# Audio asset & state helpers
# ---------------------------------------------------------------------------


def _resolve_audio_entry(
    project: Mapping[str, Any],
    asset_key: Any,
    expected_kind: str,
    line_num: int,
) -> tuple[dict[str, Any], int]:
    origin = project.get("originalHcb") or {}
    source_id = origin.get("sourceId")
    if not isinstance(asset_key, str) or not asset_key:
        raise ValueError(f"第 {line_num} 句新增 {expected_kind} 动作缺少有效的声音素材引用。")
    entry = (project.get("audioAssets") or {}).get(asset_key)
    if not isinstance(entry, dict):
        raise ValueError(f"第 {line_num} 句引用的声音素材 {asset_key} 不在工程 audioAssets 中。")
    if entry.get("source") != source_id:
        raise ValueError(f"第 {line_num} 句只能选用当前原作已收录的声音素材（{asset_key} 来源不符）。")
    if entry.get("kind") != expected_kind:
        raise ValueError(f"第 {line_num} 句声音素材 {asset_key} 类型与轨道不符。")
    name = entry.get("resource")
    if not isinstance(name, str) or not name or not name.isascii() or not name.isdecimal():
        raise ValueError(f"第 {line_num} 句声音资源 {name!r} 不能映射为原作整数编号。")
    return entry, int(name)


def _body_index(
    project: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> dict[tuple[str, str], dict[str, Any]]:
    idx: dict[tuple[str, str], dict[str, Any]] = {}
    for src in (baseline, project):
        for char in src.get("cast") or ():
            cid = char.get("id")
            if not isinstance(cid, str):
                continue
            for body in char.get("bodies") or ():
                bid = body.get("id")
                if isinstance(bid, str):
                    idx[(cid, bid)] = body
    return idx


def _infer_sakura_size_code(body_def: Mapping[str, Any]) -> int:
    res = body_def.get("res") or (body_def.get("ext") or {}).get("body") or ""
    if not isinstance(res, str) or not res:
        return 0
    if res.endswith("L"):
        return 0
    if res.endswith("S"):
        return 2
    if res.endswith("U"):
        return -1
    return 1


@dataclass
class _ActorTrackState:
    key: str
    char_id: str
    actual_who: int | None
    orig_who: int | None
    body_id: str
    size_code: int
    slot_z: int | None
    base_prim_z: int | None
    cur_prim_z: int | None
    x: float
    y: float
    present_base: bool
    present_proj: bool
    in_recast: bool
    net_dx: int = 0
    net_dy: int = 0
    moved_by_us: bool = False


def _init_actor_states(
    b_scene: Mapping[str, Any],
    bodies: Mapping[tuple[str, str], dict[str, Any]],
    actor_motion: _ActorMotionContract | None,
    recast_keys: set[str],
) -> dict[str, _ActorTrackState]:
    states: dict[str, _ActorTrackState] = {}
    for act in b_scene.get("actors") or ():
        key = act.get("key")
        char_id = act.get("char")
        body_id = act.get("body")
        if not isinstance(key, str) or not isinstance(char_id, str) or not isinstance(body_id, str):
            continue
        bdef = bodies.get((char_id, body_id)) or {}
        src = bdef.get("src") or {}
        ov = act.get("ov") or {}
        x_val = act.get("x")
        y_val = ov.get("bottomY", src.get("bottomY"))
        x = float(x_val) if _is_finite_num(x_val) else 640.0
        y = float(y_val) if _is_finite_num(y_val) else 720.0
        actual_who = _extract_actual_who(char_id)
        orig_who = _extract_orig_who(key)
        size_code = _infer_sakura_size_code(bdef)

        slot_z: int | None = None
        orig_depth = act.get("originalDepth")
        if _is_int(orig_depth) and orig_depth > 0:
            slot_z = orig_depth + 400
        else:
            img = (bdef.get("ext") or {}).get("image") or {}
            img_h = img.get("height")
            actor_h = ov.get("height", src.get("height"))
            if _is_int(img_h) and img_h > 0 and _is_finite_num(actor_h) and float(actor_h) > 0:
                slot_z = round(400.0 + 600.0 * img_h / float(actor_h))

        base_pz: int | None = None
        if actor_motion is not None and slot_z is not None:
            base_pz = actor_motion.spec.prim_z_for(size_code, slot_z)
            if base_pz is None and slot_z > 400:
                base_pz = slot_z - 400

        at_start = bool(act.get("atStart"))
        in_recast = orig_who is not None and str(orig_who) in recast_keys
        states[key] = _ActorTrackState(
            key=key,
            char_id=char_id,
            actual_who=actual_who,
            orig_who=orig_who,
            body_id=body_id,
            size_code=size_code,
            slot_z=slot_z,
            base_prim_z=base_pz,
            cur_prim_z=base_pz,
            x=x,
            y=y,
            present_base=at_start,
            present_proj=at_start,
            in_recast=in_recast,
        )
    return states


def _check_branch_safety(
    functions: Sequence[Any],
    beats: Sequence[Mapping[str, Any]],
    patched_sites: set[int],
) -> bool:
    """Verify no branch lands inside any 5-byte patched CALL; return whether script continues."""
    if not beats:
        return False
    first_calls = beats[0].get("originalCalls") or ()
    last_calls = beats[-1].get("originalCalls") or ()
    if not first_calls or not last_calls:
        return True
    first_off = first_calls[0]["offset"]
    last_end = last_calls[-1]["offset"] + 5

    owner = None
    for fn in functions:
        if fn.start <= first_off < fn.end:
            owner = fn
            break
    if owner is None:
        return True

    for ins in owner.instructions:
        if ins.mnemonic in ("jmp", "jz"):
            target = ins.operands["target"]
            for site in patched_sites:
                if site < target < site + 5:
                    raise ValueError(f"挂接点 0x{site:X} 内部存在跳转目标 0x{target:X}，拒绝改写。")

    for ins in owner.instructions:
        if ins.offset < last_end:
            continue
        if ins.mnemonic in ("ret", "retv", "nop"):
            continue
        return True
    return False


def _resolve_beat_commit_sites(
    beat: Mapping[str, Any],
    row: Mapping[str, Any] | None,
    contracts: _ExtraContracts,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Return ``((before_site, before_arity), (after_site, after_arity))`` for one beat."""
    calls = beat.get("originalCalls") or ()
    if not calls:
        return None, None
    by_start = contracts.by_start
    by_off = {c["offset"]: c for c in calls}

    def site_info(off: int | None) -> tuple[int, int] | None:
        if not _is_int(off):
            return None
        call = by_off.get(off)
        if call is None:
            return None
        fn = by_start.get(call["target"])
        if fn is None or fn.args < 0 or fn.args > 120:
            return None
        return off, fn.args

    if beat.get("originalPrelude"):
        last = calls[-1]
        if last["target"] not in contracts.prelude_commit_targets:
            # Also allow beats explicitly tagged with originalWait / originalFade / originalCameraSync
            tagged = {
                beat.get("originalWait"),
                beat.get("originalFade"),
                beat.get("originalCameraSync"),
            }
            if last["offset"] not in tagged:
                return None, None
        info = site_info(last["offset"])
        return info, info

    src = (row or {}).get("source") or {}
    reg_off = src.get("registration_offset")
    print_off = src.get("print_call_offset")
    if _is_int(reg_off) and _is_int(print_off):
        before = site_info(reg_off)
        after = site_info(print_off)
        return before, after
    if _is_int(print_off):
        info = site_info(print_off)
        return info, info
    # Fallback for legacy prologue spans without print_call_offset in row['source']:
    # the last call in a line beat is the print call.
    last = calls[-1]
    info = site_info(last["offset"])
    return info, info


def _action_channel_key(act: Mapping[str, Any]) -> tuple[str, str]:
    target = str(act.get("target") or "")
    typ = str(act.get("type") or "")
    return target, typ


def _is_delegated_to_existing(
    act: Mapping[str, Any],
    *,
    is_sakura_full: bool,
    is_legacy_hoshi: bool,
) -> bool:
    typ = act.get("type")
    if is_sakura_full:
        if typ in _SAKURA_DELTA_ACTOR_TYPES or _is_segmented_move(act):
            return True
    if is_legacy_hoshi:
        if typ in _LEGACY_HOSHI_EXTRA_TYPES:
            return True
    return False


def _has_extra_additions(
    project: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    is_sakura_full: bool,
    is_legacy_hoshi: bool,
) -> bool:
    p_scenes = project.get("scenes") or {}
    b_scenes = baseline.get("scenes") or {}
    if p_scenes.keys() != b_scenes.keys() or len(p_scenes) != 1:
        return False
    sid = next(iter(p_scenes))
    pb = p_scenes[sid].get("beats") or ()
    bb = b_scenes[sid].get("beats") or ()
    if len(pb) != len(bb):
        return False
    for p_beat, b_beat in zip(pb, bb):
        if p_beat.get("id") != b_beat.get("id"):
            return False
        old_ids = {a["id"] for a in b_beat.get("actions") or ()}
        for act in p_beat.get("actions") or ():
            if act.get("id") not in old_ids:
                if not _is_delegated_to_existing(
                    act,
                    is_sakura_full=is_sakura_full,
                    is_legacy_hoshi=is_legacy_hoshi,
                ):
                    return True
    return False


# ---------------------------------------------------------------------------
# Public API: prepare_extra_actions
# ---------------------------------------------------------------------------


def prepare_extra_actions(
    project: dict[str, Any],
    baseline: dict[str, Any],
    index: Any,
) -> tuple[dict[str, Any], ExtraActionsPlan]:
    """Validate and compile newly-added timeline actions for original HCB export.

    Called after ``normalize_cuts`` and before ``prepare_actions``.
    Returns ``(cleaned_project, plan)`` with handled newly-added actions removed
    from ``cleaned_project`` and all existing baseline actions, in-place edits,
    deletions, and actor deltas delegated to ``original_action_delta`` untouched.
    """
    empty = ExtraActionsPlan()
    origin = project.get("originalHcb") or {}
    if not origin or origin != baseline.get("originalHcb"):
        return project, empty

    source_id = origin.get("sourceId")
    first_line = origin.get("first", 0)
    last_line = origin.get("last", 0)
    is_sakura_full = source_id == "sakura" and _is_int(first_line) and first_line >= FULL_NUMBER_START
    is_legacy_hoshi = source_id == "hoshi" and not origin.get("section")

    if not _has_extra_additions(
        project,
        baseline,
        is_sakura_full=is_sakura_full,
        is_legacy_hoshi=is_legacy_hoshi,
    ):
        return project, empty

    if index is None or getattr(index, "game", None) != source_id or getattr(index, "identity", None) != origin.get("identity"):
        raise ValueError("原作脚本索引与工程来源不一致，请重新导入选段。")

    contracts = _discover_contracts_cached(index.clean)

    sid = next(iter(project["scenes"]))
    p_scene = project["scenes"][sid]
    b_scene = baseline["scenes"][sid]
    p_beats = p_scene["beats"]
    b_beats = b_scene["beats"]

    row_by_num = {
        r["number"]: r
        for r in (getattr(index, "rows", None) or ())
        if first_line <= r.get("number", -1) <= last_line
    }

    bodies = _body_index(project, baseline)
    recast_keys = set((project.get("originalRecast") or {}).keys())
    actor_states = _init_actor_states(b_scene, bodies, contracts.actor_motion, recast_keys)
    b_actors_by_key = {a["key"]: a for a in b_scene.get("actors") or ()}

    # Initial stage/audio/camera/particle state from baseline setup
    setup = b_scene.get("setup") or {}
    in_cg = bool(setup.get("cg"))
    stage_cleared = bool(setup.get("originalWhite")) or bool(setup.get("originalCover"))

    base_cam: tuple[int, int, int] = contracts.camera.baseline if contracts.camera else (0, 0, 0)
    if contracts.camera and isinstance(setup.get("originalCamera"), dict):
        oc = setup["originalCamera"]
        if all(_is_finite_num(oc.get(k)) for k in ("cx", "cy", "zoom")) and float(oc["zoom"]) > 0:
            base_cam = contracts.camera.to_native(oc["cx"], oc["cy"], oc["zoom"])
    proj_cam = base_cam
    camera_touched = False

    base_cg_frame: tuple[int, int, int] | None = None
    if in_cg and contracts.cg_motion and isinstance(setup.get("originalCgView"), dict):
        ov_cg = setup["originalCgView"]
        if all(_is_finite_num(ov_cg.get(k)) for k in ("x", "y", "s")) and float(ov_cg["s"]) > 0:
            z0 = round(200000.0 / float(ov_cg["s"]))
            x0 = round(float(ov_cg["x"]) * z0 / contracts.cg_motion.scale_x)
            y0 = round(float(ov_cg["y"]) * z0 / contracts.cg_motion.scale_y)
            base_cg_frame = (x0, y0, z0)
    proj_cg_frame = base_cg_frame
    cgxf_touched = False

    # Audio states: track tuple (track_id, archive, volume, loop)
    base_bgm: tuple[int, str, int, bool] | None = None
    proj_bgm: tuple[int, str, int, bool] | None = None
    bgm_touched = False
    base_bgm_unknown = False

    base_env: int | None = None
    proj_env: int | None = None
    env_muted_proj = False
    env_touched = False

    base_loop_se: dict[int, int] = {}
    proj_loop_se: dict[int, int] = {}
    se_touched = False

    base_particle: int | None = None
    proj_particle: int | None = None
    particle_touched = False

    hooks_by_site: dict[int, ExtraHookOp] = {}
    cleaned_beats: list[dict[str, Any]] = []
    any_removed = False

    def _track_audio_action(act: Mapping[str, Any], *, is_base: bool) -> None:
        nonlocal base_bgm, proj_bgm, base_env, proj_env, env_muted_proj, base_bgm_unknown
        typ = act.get("type")
        q = act.get("p") or {}
        op = q.get("op")
        if typ == "bgm":
            if op == "stop":
                if is_base:
                    base_bgm = None
                else:
                    proj_bgm = None
            elif op in ("play", "restart"):
                aid = q.get("asset")
                entry = (project.get("audioAssets") or {}).get(aid) or (baseline.get("audioAssets") or {}).get(aid)
                if isinstance(entry, dict) and isinstance(entry.get("resource"), str) and entry["resource"].isdecimal():
                    val = (int(entry["resource"]), str(entry.get("archive") or "bgm.bin"), int(q.get("volume", 100)), bool(q.get("loop", True)))
                    if is_base:
                        base_bgm = val
                    else:
                        proj_bgm = val
                elif is_base:
                    base_bgm_unknown = True
        elif typ == "se":
            if op == "stop":
                arch = act.get("stopArchive")
                res = act.get("stopResource")
                if arch == "se_env.bin":
                    if is_base:
                        base_env = None
                    else:
                        proj_env = None
                        env_muted_proj = True
                elif isinstance(res, str) and res.isdecimal():
                    sid_num = int(res)
                    if is_base:
                        base_loop_se.pop(sid_num, None)
                    else:
                        proj_loop_se.pop(sid_num, None)
                else:
                    if is_base:
                        base_loop_se.clear()
                    else:
                        proj_loop_se.clear()
            elif op == "play":
                aid = q.get("asset")
                entry = (project.get("audioAssets") or {}).get(aid) or (baseline.get("audioAssets") or {}).get(aid)
                if isinstance(entry, dict) and isinstance(entry.get("resource"), str) and entry["resource"].isdecimal():
                    num = int(entry["resource"])
                    arch = entry.get("archive")
                    if arch == "se_env.bin":
                        if is_base:
                            base_env = num
                        else:
                            proj_env = num
                            env_muted_proj = False
                    elif q.get("loop"):
                        vol = int(q.get("volume", 100))
                        if is_base:
                            base_loop_se[num] = vol
                        else:
                            proj_loop_se[num] = vol

    def _track_stage_and_actor_baseline(b_beat: Mapping[str, Any], p_beat: Mapping[str, Any]) -> None:
        nonlocal in_cg, stage_cleared, base_cam, proj_cam, base_cg_frame, proj_cg_frame
        nonlocal base_particle, proj_particle
        old_actions = b_beat.get("actions") or ()
        new_actions = p_beat.get("actions") or ()
        old_by_id = {a["id"]: a for a in old_actions}
        new_by_id = {a["id"]: a for a in new_actions}

        # Check stage clear / bg / cg transitions on this beat
        if "clearStage" in (b_beat.get("stageSetup") or ()):
            in_cg = False
            for st in actor_states.values():
                st.present_base = False
                st.present_proj = False
                st.net_dx = 0
                st.net_dy = 0

        if b_beat.get("originalPrelude"):
            method = b_beat.get("method")
            if method in ("black_out", "white_out"):
                stage_cleared = True
                if b_beat.get("originalClearAfter"):
                    in_cg = False
                    for st in actor_states.values():
                        st.present_base = False
                        st.present_proj = False
                        st.net_dx = 0
                        st.net_dy = 0
            elif method in ("reveal", "dissolve", "mask"):
                stage_cleared = False

        # Walk baseline actions to advance baseline state (and kept project state)
        for ref in old_actions:
            aid = ref["id"]
            cur = new_by_id.get(aid)
            typ = ref.get("type")
            tg = ref.get("target")
            q = ref.get("p") or {}

            if typ == "bg":
                in_cg = False
                stage_cleared = False
                base_cg_frame = proj_cg_frame = None
            elif typ == "cg":
                in_cg = True
                stage_cleared = False
                base_cg_frame = proj_cg_frame = (0, 0, 2000)
                for st in actor_states.values():
                    st.present_base = False
                    st.present_proj = False
                    st.net_dx = 0
                    st.net_dy = 0
            elif typ == "cgexit":
                in_cg = False
                base_cg_frame = proj_cg_frame = None
            elif typ == "cgxf" and contracts.cg_motion:
                for act_item, is_b in ((ref, True), (cur, False)):
                    if act_item is None:
                        continue
                    aq = act_item.get("p") or {}
                    if all(_is_finite_num(aq.get(k)) for k in ("x", "y", "s")) and float(aq["s"]) > 0:
                        z_v = round(200000.0 / float(aq["s"]))
                        x_v = round(float(aq["x"]) * z_v / contracts.cg_motion.scale_x)
                        y_v = round(float(aq["y"]) * z_v / contracts.cg_motion.scale_y)
                        if is_b:
                            base_cg_frame = (x_v, y_v, z_v)
                        else:
                            proj_cg_frame = (x_v, y_v, z_v)
            elif typ == "camera" and contracts.camera:
                if all(_is_finite_num(q.get(k)) for k in ("cx", "cy", "zoom")) and float(q["zoom"]) > 0:
                    base_cam = contracts.camera.to_native(q["cx"], q["cy"], q["zoom"])
                if cur is not None:
                    cq = cur.get("p") or {}
                    if all(_is_finite_num(cq.get(k)) for k in ("cx", "cy", "zoom")) and float(cq["zoom"]) > 0:
                        proj_cam = contracts.camera.to_native(cq["cx"], cq["cy"], cq["zoom"])
            elif typ in ("bgm", "se"):
                _track_audio_action(ref, is_base=True)
                if cur is not None:
                    _track_audio_action(cur, is_base=False)
            elif typ == "particle":
                b_pr = q.get("preset") if q.get("op") == "start" else None
                base_particle = b_pr
                if cur is not None:
                    cq = cur.get("p") or {}
                    proj_particle = cq.get("preset") if cq.get("op") == "start" else None
            elif tg in actor_states:
                st = actor_states[tg]
                if typ == "enter":
                    st.present_base = True
                    if cur is not None:
                        st.present_proj = True
                elif typ == "exit":
                    st.present_base = False
                    if cur is not None:
                        st.present_proj = False
                        st.net_dx = 0
                        st.net_dy = 0
                elif typ == "swap":
                    new_bid = (cur or ref).get("p", {}).get("body")
                    if isinstance(new_bid, str):
                        st.body_id = new_bid
                        bdef = bodies.get((st.char_id, new_bid))
                        if bdef is not None:
                            st.size_code = _infer_sakura_size_code(bdef)
                            if (
                                contracts.actor_motion is not None
                                and contracts.actor_motion.spec.z_writeback_preserves_old
                                and st.slot_z is not None
                            ):
                                reset_pz = contracts.actor_motion.spec.prim_z_for(st.size_code, st.slot_z)
                                if reset_pz is not None:
                                    st.cur_prim_z = reset_pz
                elif typ == "move" and not _is_segmented_move(ref):
                    if "originalActorMotion" in ref:
                        if cur is not None and cur != ref and st.moved_by_us:
                            raise ValueError(
                                f"第 {b_beat['originalLine']} 句角色 {tg} 在新增普通移动后又修改了原作立绘运动，基准坐标冲突，无法安全写回。"
                            )
                        meta = ref.get("originalActorMotionRef") or {}
                        sx, sy = meta.get("startX"), meta.get("startY")
                        if _is_finite_num(q.get("x")) and _is_finite_num(sx):
                            st.x += float(q["x"]) - float(sx)
                        if _is_finite_num(q.get("y")) and _is_finite_num(sy):
                            st.y += float(q["y"]) - float(sy)
                    else:
                        # Absolute portrait reposition resets relative delta from baseline.
                        if _is_finite_num(q.get("x")):
                            st.x = float(q["x"])
                        if _is_finite_num(q.get("y")):
                            st.y = float(q["y"])
                        st.net_dx = 0
                        st.net_dy = 0
                elif typ == "depth":
                    meta = ref.get("originalActorMotionRef") or {}
                    if _is_int(meta.get("origZ")):
                        st.cur_prim_z = meta["origZ"]

        # Track delegated newly-added actor enter/exit/swap in project (e.g. Sakura action_delta)
        for act in new_actions:
            if act["id"] in old_by_id:
                continue
            tg = act.get("target")
            typ = act.get("type")
            if tg in actor_states:
                st = actor_states[tg]
                if typ == "enter":
                    st.present_proj = True
                    ex = (act.get("p") or {}).get("x")
                    if _is_finite_num(ex):
                        st.x = float(ex)
                    st.net_dx = 0
                    st.net_dy = 0
                elif typ == "exit":
                    st.present_proj = False
                    st.net_dx = 0
                    st.net_dy = 0
                elif typ == "swap":
                    new_bid = (act.get("p") or {}).get("body")
                    if isinstance(new_bid, str):
                        st.body_id = new_bid
                        bdef = bodies.get((st.char_id, new_bid))
                        if bdef is not None:
                            st.size_code = _infer_sakura_size_code(bdef)

    for p_beat, b_beat in zip(p_beats, b_beats):
        n = b_beat["originalLine"]
        old_actions = b_beat.get("actions") or []
        new_actions = p_beat.get("actions") or []
        old_by_id = {a["id"]: a for a in old_actions}
        new_by_id = {a["id"]: a for a in new_actions}

        kept_old_order = [a["id"] for a in old_actions if a["id"] in new_by_id]
        kept_new_order = [a["id"] for a in new_actions if a["id"] in old_by_id]
        if kept_old_order != kept_new_order:
            raise ValueError(f"第 {n} 句调整了原作动作顺序，无法安全写回。")

        # Snapshot pre-beat actor presence before advancing baseline/kept beat state.
        present_before_beat = {k for k, st in actor_states.items() if st.present_proj}

        added_actions = [a for a in new_actions if a["id"] not in old_by_id]
        kept_actions = [a for a in new_actions if a["id"] in old_by_id]

        # Advance baseline & kept/delegated beat state first so same-beat CG loads,
        # stage reveals, and entering actors are accurately visible to newly-added actions
        # (and so baseline updates never clobber proj_* values set by newly-added actions).
        _track_stage_and_actor_baseline(b_beat, p_beat)

        # Collect channels occupied by kept actions on this beat
        occupied_channels: set[tuple[str, str]] = {_action_channel_key(a) for a in kept_actions}
        same_beat_actor_types: dict[str, set[str]] = {}
        same_beat_added_actor_types: dict[str, set[str]] = {}
        same_beat_actor_move_count: dict[str, int] = {}
        for a in kept_actions:
            tg = a.get("target")
            if isinstance(tg, str):
                same_beat_actor_types.setdefault(tg, set()).add(str(a.get("type") or ""))
                if a.get("type") == "move":
                    same_beat_actor_move_count[tg] = same_beat_actor_move_count.get(tg, 0) + 1
        for a in added_actions:
            tg = a.get("target")
            if isinstance(tg, str):
                tname = str(a.get("type") or "")
                same_beat_actor_types.setdefault(tg, set()).add(tname)
                same_beat_added_actor_types.setdefault(tg, set()).add(tname)
                if tname == "move":
                    same_beat_actor_move_count[tg] = same_beat_actor_move_count.get(tg, 0) + 1

        # Collect existing SE archives on this beat to prevent conflicting SE additions
        kept_se_archives: set[str] = set()
        for a in kept_actions:
            if a.get("type") == "se":
                q = a.get("p") or {}
                if q.get("op") == "stop":
                    kept_se_archives.add(str(a.get("stopArchive") or "se.bin"))
                else:
                    ent = (project.get("audioAssets") or {}).get(q.get("asset"))
                    if isinstance(ent, dict):
                        kept_se_archives.add(str(ent.get("archive") or "se.bin"))

        beat_ops_by_order: list[tuple[int, ExtraCallOp]] = []
        handled_ids: set[str] = set()
        added_channels: set[tuple[str, str]] = set()
        added_se_archives: set[str] = set()
        effective_in_cg = in_cg

        for act in added_actions:
            aid = act["id"]
            typ = act.get("type")
            target = act.get("target")
            q = act.get("p")

            if _is_delegated_to_existing(
                act,
                is_sakura_full=is_sakura_full,
                is_legacy_hoshi=is_legacy_hoshi,
            ):
                continue

            if not isinstance(q, dict):
                raise ValueError(f"第 {n} 句新增动作 {aid} 缺少有效参数 p。")

            # 1. Camera
            if typ == "camera":
                if target != "camera":
                    raise ValueError(f"第 {n} 句新增镜头动作目标必须为 camera。")
                if ("camera", "camera") in occupied_channels or ("camera", "camera") in added_channels:
                    raise ValueError(f"第 {n} 句已有镜头动作，同一拍不能重复添加镜头。")
                if contracts.camera is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认可写回的原生镜头协议，已拒绝新增镜头。")
                if "introFrom" in q or set(q) != {"cx", "cy", "zoom"}:
                    raise ValueError(f"第 {n} 句新增镜头仅支持标准 cx/cy/zoom 参数，不支持跨页持续镜头或扩展字段。")
                cx, cy, zoom = q["cx"], q["cy"], q["zoom"]
                if not (_is_finite_num(cx) and _is_finite_num(cy) and _is_finite_num(zoom)):
                    raise ValueError(f"第 {n} 句新增镜头坐标或倍率不是有效数字。")
                if not (0 <= float(cx) <= _STUDIO_STAGE_W and 0 <= float(cy) <= _STUDIO_STAGE_H):
                    raise ValueError(f"第 {n} 句新增镜头中心 ({cx}, {cy}) 超出 1280×720 舞台范围。")
                if not (_CAM_ZOOM_MIN <= float(zoom) <= _CAM_ZOOM_MAX):
                    raise ValueError(f"第 {n} 句新增镜头倍率 {zoom}% 超出支持范围 ({_CAM_ZOOM_MIN}~{_CAM_ZOOM_MAX}%)。")
                dur = act.get("dur")
                curve = act.get("curve")
                if not _is_int(dur) or not (0 <= dur <= _CAM_DUR_MAX):
                    raise ValueError(f"第 {n} 句新增镜头时长 {dur!r} 无效，须为 0～{_CAM_DUR_MAX}ms 整数。")
                if curve not in contracts.camera.curves:
                    raise ValueError(f"第 {n} 句新增镜头缓动曲线 {curve!r} 仅支持 2 或 3。")

                nx, ny, nz = contracts.camera.to_native(cx, cy, zoom)
                if nz >= contracts.camera.plane_z - 50:
                    raise ValueError(f"第 {n} 句新增镜头景深 Z={nz} 越过背景平面（{contracts.camera.plane_z}）。")
                # Check against on-stage actors' primitive Z so camera never passes behind a portrait.
                for st in actor_states.values():
                    if st.present_proj and st.cur_prim_z is not None and nz >= st.cur_prim_z - 50:
                        raise ValueError(
                            f"第 {n} 句新增镜头倍率过高（Z={nz}），会越过在场立绘 {st.key}（Z={st.cur_prim_z}）。"
                        )
                check_st = contracts.camera.to_studio(nx, ny, nz)
                if (
                    check_st is None
                    or abs(check_st["cx"] - float(cx)) > 2.0
                    or abs(check_st["cy"] - float(cy)) > 2.0
                    or abs(check_st["zoom"] - float(zoom)) > 1.5
                ):
                    raise ValueError(f"第 {n} 句新增镜头参数无法精确反算为原作 V3D 坐标。")

                if dur == 0:
                    if (nx, ny, nz) == contracts.camera.baseline and contracts.camera.reset_target is not None:
                        op = ExtraCallOp(contracts.camera.reset_target, (), 0, "CAM_RESET")
                    else:
                        op = ExtraCallOp(
                            contracts.camera.cut_target,
                            (nx, ny, nz, contracts.camera.cut_arg3),
                            contracts.camera.cut_arity,
                            "CAM_CUT",
                        )
                else:
                    native_dur = dur + contracts.camera.move_dur_bias
                    move_args = (nx, ny, nz, native_dur, curve, *contracts.camera.move_tail_args)
                    if contracts.camera.move_arity == 12 and curve == contracts.camera.move_default_curve:
                        move_args = (nx, ny, nz, native_dur) + (None,) * 8
                    op = ExtraCallOp(
                        contracts.camera.move_target,
                        move_args,
                        contracts.camera.move_arity,
                        "CAM_MOVE",
                    )

                beat_ops_by_order.append((40, op))
                added_channels.add(("camera", "camera"))
                handled_ids.add(aid)
                proj_cam = (nx, ny, nz)
                camera_touched = True
                continue

            # 2. BGM
            if typ == "bgm":
                if target != "audio":
                    raise ValueError(f"第 {n} 句新增音乐动作目标必须为 audio。")
                if ("audio", "bgm") in occupied_channels or ("audio", "bgm") in added_channels:
                    raise ValueError(f"第 {n} 句已有音乐动作，同一拍不能重复添加音乐。")
                if contracts.bgm is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认可写回的原生音乐协议，已拒绝新增音乐。")
                allowed_p = {"op", "asset", "volume", "loop", "fadeInMs"}
                if not {"op", "asset", "volume", "loop"}.issubset(q) or set(q) - allowed_p:
                    raise ValueError(f"第 {n} 句新增音乐动作参数字段不完整或含未支持项。")
                op_name = q["op"]
                vol = q["volume"]
                loop = q["loop"]
                fade_in = q.get("fadeInMs", 0)
                dur = act.get("dur")
                curve = act.get("curve")
                if not _is_int(vol) or not (0 <= vol <= 100):
                    raise ValueError(f"第 {n} 句新增音乐音量须为 0～100 整数。")
                if type(loop) is not bool:
                    raise ValueError(f"第 {n} 句新增音乐 loop 必须为布尔值。")
                if not _is_int(fade_in) or not (0 <= fade_in <= _AUDIO_DUR_MAX):
                    raise ValueError(f"第 {n} 句新增音乐新曲淡入 fadeInMs 无效。")
                if fade_in > 0:
                    raise ValueError(f"第 {n} 句原作音乐接口不支持独立的“新曲淡入”（fadeInMs={fade_in}ms），请设为 0。")
                if curve != 3:
                    raise ValueError(f"第 {n} 句音乐动作 curve 必须为 3。")

                if op_name == "keep":
                    if dur != 0:
                        raise ValueError(f"第 {n} 句保持音乐的时长必须为 0。")
                    added_channels.add(("audio", "bgm"))
                    handled_ids.add(aid)
                    continue

                if op_name == "volume":
                    raise ValueError(f"第 {n} 句原作 HCB 缺少独立的音乐调音量函数，暂不支持新增“调音量”动作。")

                if op_name == "stop":
                    if contracts.bgm.stop_target is None:
                        raise ValueError(f"第 {n} 句当前原作 HCB 未确认音乐停止函数，无法新增音乐停止。")
                    if q["asset"] is not None or loop:
                        raise ValueError(f"第 {n} 句音乐停止动作不能指定素材或循环。")
                    bias = contracts.bgm.stop_dur_bias
                    if not _is_int(dur) or not (bias <= dur <= _ORIGINAL_AUDIO_DUR_MAX):
                        raise ValueError(
                            f"第 {n} 句原作音乐停止（0x{contracts.bgm.stop_target:X}）时长须为 {bias}～{_ORIGINAL_AUDIO_DUR_MAX}ms 整数。"
                        )
                    beat_ops_by_order.append(
                        (
                            10,
                            ExtraCallOp(
                                contracts.bgm.stop_target,
                                (dur - bias,),
                                contracts.bgm.stop_arity,
                                "BGM_STOP",
                            ),
                        )
                    )
                    added_channels.add(("audio", "bgm"))
                    handled_ids.add(aid)
                    proj_bgm = None
                    bgm_touched = True
                    continue

                if op_name in ("play", "restart"):
                    if not _is_int(dur) or not (0 <= dur <= _AUDIO_DUR_MAX):
                        raise ValueError(f"第 {n} 句新增音乐切换时长须为 0～{_AUDIO_DUR_MAX}ms 整数。")
                    entry, raw_num = _resolve_audio_entry(project, q["asset"], "bgm", n)
                    arch = entry.get("archive")
                    if arch not in contracts.bgm.archives:
                        raise ValueError(f"第 {n} 句原作音乐接口不支持归档 {arch!r}。")
                    track_id = raw_num
                    if op_name == "restart" or (proj_bgm and proj_bgm[0] == track_id and proj_bgm[1] != arch):
                        raise ValueError(f"第 {n} 句无法强制重播同编号音乐，请先停止原曲。")
                    if track_id <= 0:
                        raise ValueError(f"第 {n} 句音乐编号 {track_id} 无效。")

                    wrapper_addr = contracts.bgm.wrappers_by_track.get(track_id) if arch == "bgm.bin" else None
                    if (
                        op_name == "play"
                        and dur == 0
                        and loop is True
                        and wrapper_addr is not None
                        and (vol == 100 or contracts.bgm.wrapper_forwards_volume)
                    ):
                        w_arg = None if vol == 100 else vol
                        call_op = ExtraCallOp(wrapper_addr, (w_arg,), 1, f"BGM_WRAP_{track_id}")
                    else:
                        if dur < contracts.bgm.play_dur_bias:
                            if dur == 0:
                                native_dur = 0
                            else:
                                raise ValueError(
                                    f"第 {n} 句原作音乐切换内置 {contracts.bgm.play_dur_bias}ms 偏置，时长须为 0 或 ≥{contracts.bgm.play_dur_bias}ms。"
                                )
                        else:
                            native_dur = dur - contracts.bgm.play_dur_bias
                        arg4 = 2 if arch == "bgm2.bin" else None
                        call_op = ExtraCallOp(
                            contracts.bgm.dispatch_target,
                            (track_id, native_dur, 1 if loop else 0, vol, arg4),
                            contracts.bgm.dispatch_arity,
                            f"BGM_PLAY_{track_id}",
                        )

                    beat_ops_by_order.append((10, call_op))
                    added_channels.add(("audio", "bgm"))
                    handled_ids.add(aid)
                    proj_bgm = (track_id, str(arch), vol, loop)
                    bgm_touched = True
                    continue

                raise ValueError(f"第 {n} 句不支持的音乐操作 {op_name!r}。")

            # 3. SE / ENV
            if typ == "se":
                if target != "audio":
                    raise ValueError(f"第 {n} 句新增音效动作目标必须为 audio。")
                if contracts.se is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认可写回的原生音效协议，已拒绝新增音效。")
                if set(q) != {"op", "asset", "volume", "loop"}:
                    raise ValueError(f"第 {n} 句新增音效参数字段不完整或含未支持项。")
                op_name = q["op"]
                vol = q["volume"]
                loop = q["loop"]
                dur = act.get("dur")
                curve = act.get("curve")
                if not _is_int(vol) or not (0 <= vol <= 100):
                    raise ValueError(f"第 {n} 句新增音效音量须为 0～100 整数。")
                if type(loop) is not bool:
                    raise ValueError(f"第 {n} 句新增音效 loop 必须为布尔值。")
                if not _is_int(dur) or not (0 <= dur <= _AUDIO_DUR_MAX):
                    raise ValueError(f"第 {n} 句新增音效时长须为 0～{_AUDIO_DUR_MAX}ms 整数。")
                if curve != 3:
                    raise ValueError(f"第 {n} 句音效动作 curve 必须为 3。")

                if op_name == "play":
                    entry, se_num = _resolve_audio_entry(project, q["asset"], "se", n)
                    arch = str(entry.get("archive") or "")
                    if arch in kept_se_archives or arch in added_se_archives:
                        raise ValueError(f"第 {n} 句已有同归档（{arch}）音效动作，同一拍不能重复添加。")
                    if arch == "se_env.bin":
                        if contracts.se.env_play_target is None:
                            raise ValueError(f"第 {n} 句当前原作 HCB 未确认环境音（se_env.bin）播放接口。")
                        if not loop or dur != 0 or vol != 100:
                            raise ValueError(f"第 {n} 句原作环境音（se_env.bin）仅支持循环、音量 100、时长 0。")
                        if env_muted_proj:
                            if contracts.se.env_unmute_target is None:
                                raise ValueError(f"第 {n} 句环境音已静音且未确认解除静音函数，无法新增环境音。")
                            beat_ops_by_order.append(
                                (19, ExtraCallOp(contracts.se.env_unmute_target, (), 0, "ENV_UNMUTE"))
                            )
                            env_muted_proj = False
                        env_args = (se_num,) + (None,) * (contracts.se.env_play_arity - 1)
                        beat_ops_by_order.append(
                            (20, ExtraCallOp(contracts.se.env_play_target, env_args, contracts.se.env_play_arity, f"ENV_PLAY_{se_num}"))
                        )
                        added_se_archives.add(arch)
                        handled_ids.add(aid)
                        proj_env = se_num
                        env_touched = True
                        continue

                    if arch != "se.bin":
                        raise ValueError(f"第 {n} 句不支持的音效归档 {arch!r}。")
                    if se_num >= contracts.se.sys_se_base and contracts.se.sys_se_target is not None:
                        if loop or dur != 0 or vol != 100:
                            raise ValueError(f"第 {n} 句原作系统音效（{se_num:04d}）仅支持单次播放、音量 100、时长 0。")
                        sys_args = (se_num - contracts.se.sys_se_base,) + (None,) * (contracts.se.sys_se_arity - 1)
                        beat_ops_by_order.append(
                            (20, ExtraCallOp(contracts.se.sys_se_target, sys_args, contracts.se.sys_se_arity, f"SE_SYS_{se_num}"))
                        )
                    else:
                        if se_num <= 0 or se_num >= 1000:
                            raise ValueError(f"第 {n} 句普通音效编号 {se_num} 超出原作 se.bin 3 位编号范围（1～999）。")
                        if loop and not contracts.se.supports_loop:
                            raise ValueError(f"第 {n} 句当前原作音效接口不支持循环音效，请关闭循环。")
                        if dur > 0 and not contracts.se.supports_fade_in:
                            raise ValueError(f"第 {n} 句当前原作音效接口不支持淡入时长（dur={dur}ms），请设为 0。")
                        if contracts.se.play_arity == 5:
                            se_args: tuple[Any, ...] = (
                                se_num,
                                1 if loop else None,
                                contracts.se.play_mode_arg,
                                vol,
                                dur if dur > 0 else None,
                            )
                        else:
                            se_args = (
                                se_num,
                                None,
                                contracts.se.play_mode_arg,
                                vol,
                            )
                        beat_ops_by_order.append(
                            (20, ExtraCallOp(contracts.se.play_target, se_args, contracts.se.play_arity, f"SE_PLAY_{se_num}"))
                        )
                        if loop:
                            proj_loop_se[se_num] = vol
                            se_touched = True

                    added_se_archives.add(arch)
                    handled_ids.add(aid)
                    continue

                if op_name == "stop":
                    if q["asset"] is not None or loop:
                        raise ValueError(f"第 {n} 句音效停止动作不能指定素材或循环。")
                    stop_arch = act.get("stopArchive")
                    stop_res = act.get("stopResource")
                    if stop_arch == "se_env.bin":
                        if contracts.se.env_stop_target is None:
                            raise ValueError(f"第 {n} 句当前原作 HCB 未确认环境音停止函数。")
                        beat_ops_by_order.append(
                            (20, ExtraCallOp(contracts.se.env_stop_target, (dur,), contracts.se.env_stop_arity, "ENV_STOP"))
                        )
                        proj_env = None
                        env_muted_proj = True
                        env_touched = True
                    elif isinstance(stop_res, str) and stop_res.isdecimal():
                        sid_num = int(stop_res)
                        if contracts.se.play_arity == 5:
                            sargs: tuple[Any, ...] = (sid_num, dur, contracts.se.stop_mode_arg, None, None)
                        else:
                            sargs = (sid_num, dur, contracts.se.stop_mode_arg, None)
                        beat_ops_by_order.append(
                            (20, ExtraCallOp(contracts.se.play_target, sargs, contracts.se.play_arity, f"SE_STOP_{sid_num}"))
                        )
                        proj_loop_se.pop(sid_num, None)
                        se_touched = True
                    elif contracts.se.stop_all_target is not None:
                        beat_ops_by_order.append(
                            (
                                20,
                                ExtraCallOp(
                                    contracts.se.stop_all_target,
                                    (dur,),
                                    contracts.se.stop_all_arity,
                                    "SE_STOP_ALL",
                                ),
                            )
                        )
                        proj_loop_se.clear()
                        se_touched = True
                    elif proj_loop_se or proj_env is not None:
                        # Stop every currently tracked looping SE (and ENV if active)
                        for sid_num in sorted(proj_loop_se):
                            if contracts.se.play_arity == 5:
                                sargs = (sid_num, dur, contracts.se.stop_mode_arg, None, None)
                            else:
                                sargs = (sid_num, dur, contracts.se.stop_mode_arg, None)
                            beat_ops_by_order.append(
                                (20, ExtraCallOp(contracts.se.play_target, sargs, contracts.se.play_arity, f"SE_STOP_{sid_num}"))
                            )
                        proj_loop_se.clear()
                        se_touched = True
                        if proj_env is not None and contracts.se.env_stop_target is not None:
                            beat_ops_by_order.append(
                                (20, ExtraCallOp(contracts.se.env_stop_target, (dur,), contracts.se.env_stop_arity, "ENV_STOP"))
                            )
                            proj_env = None
                            env_muted_proj = True
                            env_touched = True
                    else:
                        raise ValueError(
                            f"第 {n} 句当前原作 HCB 无全音效停止函数且无已知在播循环音效，无法确定“音效停止”目标。"
                        )
                    added_se_archives.add(str(stop_arch or "se.bin"))
                    handled_ids.add(aid)
                    continue

                raise ValueError(f"第 {n} 句不支持的音效操作 {op_name!r}。")

            # 4. Particle
            if typ == "particle":
                if target != "stage":
                    raise ValueError(f"第 {n} 句新增粒子动作目标必须为 stage。")
                if ("stage", "particle") in occupied_channels or ("stage", "particle") in added_channels:
                    raise ValueError(f"第 {n} 句已有粒子动作，同一拍不能重复添加粒子。")
                if contracts.particle is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认原生粒子预设接口，已拒绝新增粒子。")
                if effective_in_cg:
                    raise ValueError(f"第 {n} 句处于 CG 显示状态，不能新增粒子动作。")
                if set(q) != {"op", "preset", "targetId"}:
                    raise ValueError(f"第 {n} 句新增粒子参数字段必须为 op / preset / targetId。")
                if act.get("dur") != 0 or act.get("curve") != 2:
                    raise ValueError(f"第 {n} 句新增粒子动作的 dur 须为 0 且 curve 须为 2。")
                tid = q.get("targetId")
                if not isinstance(tid, str) or not tid:
                    raise ValueError(f"第 {n} 句新增粒子缺少有效的 targetId。")
                if tid.startswith("original:"):
                    expected_names: set[str] = set()
                    orig_path = origin.get("path")
                    if isinstance(orig_path, str) and orig_path:
                        expected_names.add(f"original:{orig_path.replace(chr(92), '/').rsplit('/', 1)[-1]}".casefold())
                    if getattr(index, "path", None) is not None:
                        expected_names.add(f"original:{index.path.name}".casefold())
                    if expected_names and tid.casefold() not in expected_names:
                        raise ValueError(f"第 {n} 句粒子目标 {tid} 与当前原作脚本不匹配。")
                op_name = q["op"]
                if op_name == "start":
                    preset = q["preset"]
                    if not _is_int(preset) or preset not in contracts.particle.preset_ids:
                        raise ValueError(f"第 {n} 句粒子预设 {preset!r} 不在当前原作 HCB 已验证预设列表中。")
                    beat_ops_by_order.append(
                        (30, ExtraCallOp(contracts.particle.start_target, (preset, None), 2, f"PARTICLE_START_{preset}"))
                    )
                    proj_particle = preset
                elif op_name == "stop":
                    if q["preset"] is not None:
                        raise ValueError(f"第 {n} 句停止粒子时 preset 必须为 null。")
                    beat_ops_by_order.append(
                        (30, ExtraCallOp(contracts.particle.stop_target, (None,), 1, "PARTICLE_STOP"))
                    )
                    proj_particle = None
                else:
                    raise ValueError(f"第 {n} 句不支持的粒子操作 {op_name!r}。")
                added_channels.add(("stage", "particle"))
                handled_ids.add(aid)
                particle_touched = True
                continue

            # 5. CG Framing / Motion (cgxf)
            if typ == "cgxf":
                if target != "cgview":
                    raise ValueError(f"第 {n} 句新增 CG 构图动作目标必须为 cgview。")
                if ("cgview", "cgxf") in occupied_channels or ("cgview", "cgxf") in added_channels:
                    raise ValueError(f"第 {n} 句已有 CG 构图动作，同一拍不能重复添加。")
                if contracts.cg_motion is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认 CG 构图运动接口，已拒绝新增 CG 构图。")
                if not effective_in_cg:
                    raise ValueError(f"第 {n} 句当前没有显示 CG，不能新增 CG 构图动作。")
                if set(q) != {"x", "y", "s"}:
                    raise ValueError(f"第 {n} 句新增 CG 构图仅支持 x / y / s 参数。")
                cx, cy, cs = q["x"], q["y"], q["s"]
                if not (_is_finite_num(cx) and _is_finite_num(cy) and _is_finite_num(cs)):
                    raise ValueError(f"第 {n} 句新增 CG 构图参数不是有效数字。")
                if not (_CG_S_MIN <= float(cs) <= _CG_S_MAX):
                    raise ValueError(f"第 {n} 句新增 CG 缩放 {cs}% 超出范围（{_CG_S_MIN}~{_CG_S_MAX}%）。")
                dur = act.get("dur")
                curve = act.get("curve")
                if not _is_int(dur) or not (0 <= dur <= _CG_DUR_MAX):
                    raise ValueError(f"第 {n} 句新增 CG 构图时长须为 0～{_CG_DUR_MAX}ms 整数。")
                if curve not in (2, 3, 4):
                    raise ValueError(f"第 {n} 句新增 CG 构图曲线仅支持 2、3 或 4。")
                z_val = round(200000.0 / float(cs))
                if not (_CG_Z_MIN <= z_val <= _CG_Z_MAX):
                    raise ValueError(f"第 {n} 句反算得到的 CG 深度 Z={z_val} 超出原作范围（{_CG_Z_MIN}~{_CG_Z_MAX}）。")
                nx = round(float(cx) * z_val / contracts.cg_motion.scale_x)
                ny = round(float(cy) * z_val / contracts.cg_motion.scale_y)
                if nx == -1 or ny == -1:
                    raise ValueError(f"第 {n} 句 CG 坐标反算值与原作保留值 -1 冲突，请微调坐标。")
                native_dur = 1 if dur == 0 else dur
                cg_args = (nx, ny, z_val, 0, native_dur, curve, None, None, None, None, None, 1)
                beat_ops_by_order.append(
                    (50, ExtraCallOp(contracts.cg_motion.spec.wrapper_target, cg_args, 12, "CG_MOTION"))
                )
                added_channels.add(("cgview", "cgxf"))
                handled_ids.add(aid)
                proj_cg_frame = (nx, ny, z_val)
                cgxf_touched = True
                continue

            # 6. Screen Shake (stageFx shake)
            if typ == "stageFx" and q.get("effect") == "shake":
                if target != "stage":
                    raise ValueError(f"第 {n} 句新增震动特效目标必须为 stage。")
                if ("stage", "stageFx") in occupied_channels or ("stage", "stageFx") in added_channels:
                    raise ValueError(f"第 {n} 句已有画面特效动作，不能叠加新增震动。")
                if contracts.shake is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认震动分发函数，已拒绝新增震动。")
                req_keys = {"op", "effect", "images", "cycles", "axis", "intensity", "decay", "stepMs"}
                if set(q) != req_keys or q.get("op") != "start" or q.get("images") != []:
                    raise ValueError(f"第 {n} 句新增震动参数不完整。")
                cycles, axis, intensity, decay, step_ms = (
                    q["cycles"],
                    q["axis"],
                    q["intensity"],
                    q["decay"],
                    q["stepMs"],
                )
                if (
                    not all(_is_int(v) for v in (cycles, axis, intensity, step_ms))
                    or type(decay) is not bool
                    or not (1 <= cycles <= 100 and axis in range(4) and intensity in range(4) and 1 <= step_ms <= 500)
                ):
                    raise ValueError(f"第 {n} 句新增震动参数超出原作范围。")
                if act.get("dur") != 4 * cycles * step_ms:
                    raise ValueError(f"第 {n} 句新增震动时长与 cycles/stepMs 不一致。")
                shake_args = (cycles - 1, axis, intensity, True if decay else 0, None, None, step_ms)
                beat_ops_by_order.append((60, ExtraCallOp(contracts.shake.target, shake_args, 7, "SHAKE")))
                added_channels.add(("stage", "stageFx"))
                handled_ids.add(aid)
                continue

            # 7. Existing Standing Sprite Normal Move (non-segmented move)
            if typ == "move" and not _is_segmented_move(act):
                if not isinstance(target, str) or target not in b_actors_by_key or target not in actor_states:
                    raise ValueError(f"第 {n} 句新增普通移动仅支持原作已有立绘角色（{target!r} 无效或为新加角色）。")
                if contracts.actor_motion is None:
                    raise ValueError(f"第 {n} 句当前原作 HCB 未确认可安全反算的原生立绘移动接口，已拒绝新增普通移动。")
                if effective_in_cg or stage_cleared:
                    raise ValueError(f"第 {n} 句处于 CG 或清屏状态，不能新增立绘普通移动。")
                if target not in present_before_beat:
                    raise ValueError(
                        f"第 {n} 句角色 {target} 在本拍开始前尚未在场（新增普通移动仅支持已在场的现有立绘）。"
                    )
                if (
                    (target, "move") in occupied_channels
                    or (target, "move") in added_channels
                    or same_beat_actor_move_count.get(target, 0) > 1
                ):
                    raise ValueError(f"第 {n} 句角色 {target} 已有移动动作，同一拍不能重复添加。")
                conflict_types = (
                    (same_beat_actor_types.get(target, set()) & {"enter", "exit", "depth", "scale", "swap"})
                    | (same_beat_added_actor_types.get(target, set()) & {"expr"})
                )
                if conflict_types:
                    raise ValueError(
                        f"第 {n} 句角色 {target} 同拍已有 {'/'.join(sorted(conflict_types))} 动作，不能与普通移动同拍组合。"
                    )
                if set(q) - {"x", "y"} or "x" not in q:
                    raise ValueError(f"第 {n} 句角色 {target} 新增普通移动参数必须包含 x（及可选 y）。")
                tx = q.get("x")
                ty = q.get("y")
                if not _is_finite_num(tx) or (ty is not None and not _is_finite_num(ty)):
                    raise ValueError(f"第 {n} 句角色 {target} 新增普通移动目标坐标无效。")
                if not (-640 <= float(tx) <= 1920) or (ty is not None and not (-720 <= float(ty) <= 1440)):
                    raise ValueError(f"第 {n} 句角色 {target} 新增普通移动坐标超出舞台安全范围。")
                dur = act.get("dur")
                curve = act.get("curve")
                if not _is_int(dur) or not (ACTOR_MOTION_DUR_MIN <= dur <= ACTOR_MOTION_DUR_MAX):
                    raise ValueError(
                        f"第 {n} 句角色 {target} 新增普通移动时长须为 {ACTOR_MOTION_DUR_MIN}～{ACTOR_MOTION_DUR_MAX}ms 整数。"
                    )
                if not _is_int(curve) or curve not in (2, 3):
                    raise ValueError(f"第 {n} 句角色 {target} 新增普通移动缓动曲线仅支持 2 或 3。")

                st = actor_states[target]
                if st.actual_who is None or st.actual_who not in contracts.actor_motion.spec.actor_ids:
                    raise ValueError(f"第 {n} 句角色 {target} 不在原作立绘移动函数的有效角色范围内。")
                if st.slot_z is None or st.slot_z <= 400 or st.base_prim_z is None or st.cur_prim_z is None or st.cur_prim_z <= 0:
                    raise ValueError(f"第 {n} 句角色 {target} 缺少可验证的景深元数据，无法反算原生移动位移。")

                scale0 = float(contracts.actor_motion.default_rs_scale) / float(st.slot_z + contracts.actor_motion.default_z_offset)
                eff_scale = scale0 * (float(st.base_prim_z) / float(st.cur_prim_z))
                if eff_scale <= 0:
                    raise ValueError(f"第 {n} 句角色 {target} 投影缩放无效。")

                dx = round((float(tx) - st.x) / eff_scale)
                dy = 0 if ty is None else round((float(ty) - st.y) / eff_scale)
                if not (-ACTOR_MOTION_DELTA_LIMIT <= dx <= ACTOR_MOTION_DELTA_LIMIT and -ACTOR_MOTION_DELTA_LIMIT <= dy <= ACTOR_MOTION_DELTA_LIMIT):
                    raise ValueError(f"第 {n} 句角色 {target} 反算得到的原生位移 ({dx}, {dy}) 超出安全范围。")
                if abs(st.x + dx * eff_scale - float(tx)) > 2.0 or (ty is not None and abs(st.y + dy * eff_scale - float(ty)) > 2.0):
                    raise ValueError(f"第 {n} 句角色 {target} 目标坐标无法精确反算为原作位移。")

                if dx != 0 or (ty is not None and dy != 0):
                    mv_args = (
                        st.actual_who,
                        dx if dx != 0 else None,
                        dy if (ty is not None and dy != 0) else None,
                        None,
                        None,
                        dur,
                        curve,
                        contracts.actor_motion.wait_arg,
                        contracts.actor_motion.hide_msg_arg,
                    )
                    beat_ops_by_order.append(
                        (70, ExtraCallOp(contracts.actor_motion.spec.target, mv_args, 9, f"ACTOR_MOVE_{st.actual_who}"))
                    )
                    st.x += dx * eff_scale
                    if ty is not None:
                        st.y += dy * eff_scale
                    st.net_dx += dx
                    st.net_dy += dy
                    st.moved_by_us = True

                added_channels.add((target, "move"))
                handled_ids.add(aid)
                continue

            raise ValueError(f"第 {n} 句暂不支持新增 {typ!r} 类型的动作写回原作。")

        if beat_ops_by_order:
            before_info, _ = _resolve_beat_commit_sites(b_beat, row_by_num.get(n), contracts)
            if before_info is None:
                raise ValueError(f"第 {n} 句缺少可安全挂接的原作提交点，无法插入新增动作。")
            site, arity = before_info
            ordered_ops = tuple(op for _, op in sorted(beat_ops_by_order, key=lambda item: item[0]))
            if site in hooks_by_site:
                prev = hooks_by_site[site]
                hooks_by_site[site] = ExtraHookOp(
                    line=prev.line,
                    site=site,
                    arity=arity,
                    before_ops=prev.before_ops + ordered_ops,
                    after_ops=prev.after_ops,
                )
            else:
                hooks_by_site[site] = ExtraHookOp(
                    line=n,
                    site=site,
                    arity=arity,
                    before_ops=ordered_ops,
                    after_ops=(),
                )

        if handled_ids:
            any_removed = True
            cleaned_beats.append(dict(p_beat, actions=[a for a in new_actions if a["id"] not in handled_ids]))
        else:
            cleaned_beats.append(p_beat)

    if not any_removed:
        return project, empty

    # Segment-end boundary restoration so newly-added persistent actions never leak past [first, last]
    patched_sites = set(hooks_by_site)
    continues_after = _check_branch_safety(contracts.functions, b_beats, patched_sites)

    after_ops: list[ExtraCallOp] = []
    if continues_after:
        # 1. Camera restoration
        if camera_touched and contracts.camera is not None and proj_cam != base_cam:
            if base_cam == contracts.camera.baseline and contracts.camera.reset_target is not None:
                after_ops.append(ExtraCallOp(contracts.camera.reset_target, (), 0, "RESTORE_CAM_RESET"))
            else:
                after_ops.append(
                    ExtraCallOp(
                        contracts.camera.cut_target,
                        (*base_cam, contracts.camera.cut_arg3),
                        contracts.camera.cut_arity,
                        "RESTORE_CAM_CUT",
                    )
                )

        # 2. BGM restoration
        if bgm_touched and contracts.bgm is not None and proj_bgm != base_bgm:
            if base_bgm_unknown:
                raise ValueError("选段末尾的原作背景音乐来源不明，拒绝可能影响后续剧情的音乐改动。")
            if base_bgm is None:
                if contracts.bgm.stop_target is None:
                    raise ValueError("缺少原作音乐停止函数，无法在选段末尾恢复静音。")
                after_ops.append(ExtraCallOp(contracts.bgm.stop_target, (0,), contracts.bgm.stop_arity, "RESTORE_BGM_STOP"))
            else:
                tid, _arch, bvol, bloop = base_bgm
                if _arch not in contracts.bgm.archives:
                    raise ValueError("未能确认选段结束后原曲的素材库。")
                w_addr = contracts.bgm.wrappers_by_track.get(tid) if _arch == "bgm.bin" else None
                if w_addr is not None and bloop and (bvol == 100 or contracts.bgm.wrapper_forwards_volume):
                    after_ops.append(ExtraCallOp(w_addr, (None if bvol == 100 else bvol,), 1, f"RESTORE_BGM_{tid}"))
                else:
                    after_ops.append(
                        ExtraCallOp(
                            contracts.bgm.dispatch_target,
                            (tid, 0, 1 if bloop else 0, bvol, 2 if _arch == "bgm2.bin" else None),
                            contracts.bgm.dispatch_arity,
                            f"RESTORE_BGM_{tid}",
                        )
                    )

        # 3. Looping SE restoration
        if se_touched and contracts.se is not None and proj_loop_se != base_loop_se:
            for sid_num in sorted(set(proj_loop_se) - set(base_loop_se)):
                if contracts.se.play_arity == 5:
                    sargs: tuple[Any, ...] = (sid_num, 0, contracts.se.stop_mode_arg, None, None)
                else:
                    sargs = (sid_num, 0, contracts.se.stop_mode_arg, None)
                after_ops.append(ExtraCallOp(contracts.se.play_target, sargs, contracts.se.play_arity, f"RESTORE_SE_STOP_{sid_num}"))
            for sid_num in sorted(base_loop_se):
                bvol = base_loop_se[sid_num]
                if proj_loop_se.get(sid_num) != bvol:
                    if contracts.se.play_arity != 5 or not contracts.se.supports_loop:
                        raise ValueError(f"无法在选段末尾恢复原作循环音效 {sid_num:03d}。")
                    after_ops.append(
                        ExtraCallOp(
                            contracts.se.play_target,
                            (sid_num, 1, contracts.se.play_mode_arg, bvol, None),
                            5,
                            f"RESTORE_SE_LOOP_{sid_num}",
                        )
                    )

        # 4. ENV restoration
        if env_touched and contracts.se is not None and proj_env != base_env:
            if base_env is None:
                if contracts.se.env_stop_target is None:
                    raise ValueError("缺少原作环境音停止函数，无法在选段末尾恢复环境音。")
                after_ops.append(ExtraCallOp(contracts.se.env_stop_target, (0,), contracts.se.env_stop_arity, "RESTORE_ENV_STOP"))
            else:
                if env_muted_proj:
                    if contracts.se.env_unmute_target is None:
                        raise ValueError("缺少原作环境音解除静音函数，无法在选段末尾恢复环境音。")
                    after_ops.append(ExtraCallOp(contracts.se.env_unmute_target, (), 0, "RESTORE_ENV_UNMUTE"))
                if contracts.se.env_play_target is None:
                    raise ValueError("缺少原作环境音播放函数，无法在选段末尾恢复环境音。")
                eargs = (base_env,) + (None,) * (contracts.se.env_play_arity - 1)
                after_ops.append(
                    ExtraCallOp(contracts.se.env_play_target, eargs, contracts.se.env_play_arity, f"RESTORE_ENV_{base_env}")
                )

        # 5. Particle restoration
        if particle_touched and contracts.particle is not None and proj_particle != base_particle:
            if base_particle is None:
                after_ops.append(ExtraCallOp(contracts.particle.stop_target, (None,), 1, "RESTORE_PARTICLE_STOP"))
            else:
                after_ops.append(
                    ExtraCallOp(contracts.particle.start_target, (base_particle, None), 2, f"RESTORE_PARTICLE_{base_particle}")
                )

        # 6. CG framing restoration
        if cgxf_touched and in_cg and contracts.cg_motion is not None and proj_cg_frame != base_cg_frame:
            if base_cg_frame is None:
                raise ValueError("无法确认选段末尾的原作 CG 构图状态，拒绝可能影响段外的 CG 构图改动。")
            bx, by, bz = base_cg_frame
            if bx == -1 or by == -1:
                raise ValueError("选段末尾 CG 构图基准坐标与原作保留值 -1 冲突。")
            after_ops.append(
                ExtraCallOp(
                    contracts.cg_motion.spec.wrapper_target,
                    (bx, by, bz, 0, 1, 4, None, None, None, None, None, 1),
                    12,
                    "RESTORE_CG_MOTION",
                )
            )

        # 7. Existing standing sprite normal move restoration
        if contracts.actor_motion is not None:
            for key in sorted(actor_states):
                st = actor_states[key]
                if (
                    st.moved_by_us
                    and st.present_proj
                    and st.present_base
                    and not st.in_recast
                    and (st.net_dx != 0 or st.net_dy != 0)
                ):
                    assert st.actual_who is not None
                    after_ops.append(
                        ExtraCallOp(
                            contracts.actor_motion.spec.target,
                            (
                                st.actual_who,
                                -st.net_dx if st.net_dx != 0 else None,
                                -st.net_dy if st.net_dy != 0 else None,
                                None,
                                None,
                                1,
                                3,
                                contracts.actor_motion.wait_arg,
                                contracts.actor_motion.hide_msg_arg,
                            ),
                            9,
                            f"RESTORE_ACTOR_MOVE_{st.actual_who}",
                        )
                    )

    if after_ops:
        last_beat = b_beats[-1]
        last_n = last_beat["originalLine"]
        _, after_info = _resolve_beat_commit_sites(last_beat, row_by_num.get(last_n), contracts)
        if after_info is None:
            raise ValueError("选段末句缺少可安全挂接的原作退出提交点，无法隔离段外状态。")
        last_site, last_arity = after_info
        _check_branch_safety(contracts.functions, b_beats, {last_site})
        prev = hooks_by_site.get(last_site)
        if prev is not None:
            hooks_by_site[last_site] = ExtraHookOp(
                line=prev.line,
                site=last_site,
                arity=last_arity,
                before_ops=prev.before_ops,
                after_ops=prev.after_ops + tuple(after_ops),
            )
        else:
            hooks_by_site[last_site] = ExtraHookOp(
                line=last_n,
                site=last_site,
                arity=last_arity,
                before_ops=(),
                after_ops=tuple(after_ops),
            )

    ordered_hooks = tuple(hooks_by_site[site] for site in sorted(hooks_by_site))
    plan = ExtraActionsPlan(hooks=ordered_hooks)

    cleaned = copy.deepcopy(project)
    cleaned["scenes"][sid]["beats"] = cleaned_beats
    return cleaned, plan


# ---------------------------------------------------------------------------
# Public API: write_extra_actions
# ---------------------------------------------------------------------------


def write_extra_actions(
    payload: bytes,
    plan: ExtraActionsPlan | None,
) -> bytes:
    """Apply compiled extra-action call-site hooks onto post-write_actions HCB bytes.

    Appends pure-call wrapper functions at EOF and redirects each hook's 5-byte
    ``CALL`` instruction without shifting any original instruction or text offset.
    Transparently composes with prior ``_replace_arguments``, ``recast.write``,
    and ``write_actions`` wrappers at the same call site.
    """
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("payload 必须是 HCB 字节序列。")
    if not plan:
        return bytes(payload)
    if not isinstance(plan, ExtraActionsPlan):
        raise ValueError("plan 参数格式无效。")

    result = bytearray(payload)

    def verify_callee(target: int, arity: int) -> None:
        if not (0 <= target <= len(result) - 3) or result[target : target + 2] != bytes((1, arity)):
            raise ValueError(f"目标函数 0x{target:X} 的参数数量与预期（{arity}）不符。")

    def verify_call_site(site: int, arity: int) -> int:
        if not (0 <= site <= len(result) - 5) or result[site] != 2:
            raise ValueError(f"调用点 0x{site:X} 不是有效的 5 字节 CALL 指令。")
        callee = unpack_from("<I", result, site + 1)[0]
        verify_callee(callee, arity)
        return callee

    for hook in plan.hooks:
        if not (0 <= hook.arity <= 120):
            raise ValueError(f"挂接点 0x{hook.site:X} 的参数数量 {hook.arity} 超出支持范围。")
        current_callee = verify_call_site(hook.site, hook.arity)

        wrapper_addr = len(result)
        body = bytearray((1, hook.arity, 0))
        for op in hook.before_ops:
            verify_callee(op.target, op.expected_arity)
            if len(op.args) != op.expected_arity:
                raise ValueError(
                    f"附加动作 {op.label or hex(op.target)} 参数个数（{len(op.args)}）与签名（{op.expected_arity}）不符。"
                )
            body.extend(_arguments(op.args))
            body.extend(_call(op.target))

        for i in range(hook.arity):
            body.extend(pack("<Bb", 0x10, i - hook.arity - 1))
        body.extend(_call(current_callee))

        for op in hook.after_ops:
            verify_callee(op.target, op.expected_arity)
            if len(op.args) != op.expected_arity:
                raise ValueError(
                    f"段尾恢复动作 {op.label or hex(op.target)} 参数个数（{len(op.args)}）与签名（{op.expected_arity}）不符。"
                )
            body.extend(_arguments(op.args))
            body.extend(_call(op.target))

        body.append(0x04)  # ret
        result.extend(body)
        result[hook.site : hook.site + 5] = _call(wrapper_addr)

    return bytes(result)

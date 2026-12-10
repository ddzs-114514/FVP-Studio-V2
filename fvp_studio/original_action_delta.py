"""Timeline actor action add/delete write-back for imported Sakura HCB scripts.

Prepares normalized projects for ``original_timeline_export`` while compiling
reversible native actor action deltas (segmented moves, expressions, pose/outfit
swaps, enters, and exits) into append-only HCB call-site patches.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from struct import pack, unpack_from
from typing import Any

from .hcb import _OPERAND_FORMATS, _read_operand
from .original_motion import _copy_code, _path_code
from .original_portrait_actions import _arguments, _call, _push
from .original_sakura_catalog import (
    MOTION_WRAPPER,
    PORTRAIT_DISPATCH,
    PRINT_TARGET,
    TRANSITION_TARGET,
)
from .original_sakura_full import (
    PORTRAIT_BATCH_HIDE,
    PORTRAIT_EXIT,
    STAGE_CLEAR_BLACK,
    STAGE_CLEAR_WHITE,
)
from .sakura_motion import GESTURES, MOTION

PORTRAIT_COMMIT_WAIT = PORTRAIT_BATCH_HIDE  # 0x60441: commits 0x60795 and waits 0x66CB2
EXPR_CROSSFADE = 0x6996D  # 4-arg native expression crossfade (who, frame, dur_ms, wait)

_ORIG_KEY_RE = re.compile(r"^a(\d+)(?:-.*)?$")
_NATIVE_CHAR_RE = re.compile(r"^native-actor-(\d+)$")

_ACTOR_ACTION_TYPES = frozenset((
    "enter",
    "exit",
    "expr",
    "swap",
    "move",
    "fade",
    "scale",
    "depth",
    "tilt",
    "nod",
    "sway",
    "actorFx",
))
_SUPPORTED_ACTOR_TYPES = frozenset(("enter", "exit", "expr", "swap", "move"))
_DEFAULT_SIZE_SUFFIX = {0: "L", 1: "", 2: "S", -1: "U"}
_POSITION_X = {0: 335, 1: 0, 2: -335}


@dataclass(frozen=True)
class CallReplaceOp:
    site: int
    arity: int
    kind: str  # "noop" | "retarget" | "override_args"
    target: int | None = None
    arg_overrides: tuple[tuple[int, Any], ...] = ()


@dataclass(frozen=True)
class CallOp:
    target: int
    args: tuple[Any, ...]
    expected_arity: int


@dataclass(frozen=True)
class CustomMotionSpec:
    actor: int
    segments: tuple[dict[str, Any], ...]
    scale: tuple[float, float]


@dataclass(frozen=True)
class CustomMotionBatchOp:
    motions: tuple[CustomMotionSpec, ...]
    native_motions: tuple[tuple[int, int, int | None], ...] = ()
    preserve_ms: int | None = None


@dataclass(frozen=True)
class CommitHookOp:
    line: int
    site: int
    arity: int
    before_ops: tuple[CallOp | CustomMotionBatchOp, ...] = ()
    after_ops: tuple[CallOp | CustomMotionBatchOp, ...] = ()


@dataclass(frozen=True)
class ActionDeltaPlan:
    replacements: tuple[CallReplaceOp, ...] = ()
    hooks: tuple[CommitHookOp, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.replacements or self.hooks)


@dataclass
class _ActorState:
    key: str
    actual_who: int
    body_id: str
    res: str
    pose: int
    outfit: int
    size_code: int
    frame: int
    pos: int
    z: int
    dx: int
    dy: int
    exprs: int

    def copy(self) -> _ActorState:
        return _ActorState(
            key=self.key,
            actual_who=self.actual_who,
            body_id=self.body_id,
            res=self.res,
            pose=self.pose,
            outfit=self.outfit,
            size_code=self.size_code,
            frame=self.frame,
            pos=self.pos,
            z=self.z,
            dx=self.dx,
            dy=self.dy,
            exprs=self.exprs,
        )


@dataclass(frozen=True)
class _ActionProvenance:
    action_id: str
    kind: str  # "stage_clear_exit" | "portrait_exit" | "portrait_enter" | "portrait_expr" | "portrait_swap" | "portrait_compound" | "portrait_move" | "motion"
    call: dict[str, Any] | None
    arity: int
    shared_ids: tuple[str, ...]
    deletable: bool
    has_geometry_args: bool = False


def _changed(a: dict[str, Any], b: dict[str, Any], ignored: set[str]) -> set[str]:
    return {k for k in set(a) | set(b) if k not in ignored and a.get(k) != b.get(k)}


def _is_plain_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _extract_orig_who(actor_key: str) -> int | None:
    if not isinstance(actor_key, str):
        return None
    m = _ORIG_KEY_RE.fullmatch(actor_key)
    return int(m.group(1)) if m else None


def _extract_actual_who(char_id: Any) -> int | None:
    if not isinstance(char_id, str):
        return None
    m = _NATIVE_CHAR_RE.fullmatch(char_id)
    if not m:
        return None
    who = int(m.group(1))
    return who if 1 <= who <= MOTION.actor_count else None


def _is_segmented_move(action: dict[str, Any]) -> bool:
    return action.get("type") == "move" and isinstance((action.get("p") or {}).get("segments"), list)


def _discover_size_suffix(catalog: Any) -> dict[int, str]:
    """Read true Sakura size suffixes from PORTRAIT_DISPATCH without crossing jmp."""
    suffixes = dict(_DEFAULT_SIZE_SUFFIX)
    by_start = getattr(catalog, "by_start", None) or {}
    func = by_start.get(PORTRAIT_DISPATCH)
    if func is None:
        return suffixes
    ins = func.instructions
    n = len(ins)
    for j in range(max(0, n - 3700), max(0, n - 5)):
        if (
            ins[j].mnemonic == "push_stack"
            and ins[j].operands.get("value") == -11
            and ins[j + 1].mnemonic in ("push_i8", "push_i16")
        ):
            val = ins[j + 1].operands["value"]
            step = 2
            if j + 2 < n and ins[j + 2].mnemonic == "neg":
                val = -val
                step = 3
            if (
                j + step + 1 < n
                and ins[j + step].mnemonic == "set_e"
                and ins[j + step + 1].mnemonic == "jz"
            ):
                branch_end = ins[j + step + 1].operands["target"]
                found_str = None
                for k in range(j + step + 2, min(n, j + step + 15)):
                    if ins[k].offset >= branch_end:
                        break
                    if ins[k].mnemonic == "jmp":
                        break
                    if ins[k].mnemonic == "push_string" and ins[k].text in ("L", "S", "U"):
                        found_str = ins[k].text
                        break
                if found_str is not None:
                    suffixes[val] = found_str
                elif j + step + 2 < n and ins[j + step + 2].mnemonic == "jmp":
                    suffixes[val] = ""
    return suffixes


def _build_portrait_lookup(
    catalog: Any,
) -> tuple[dict[tuple[int, int, int, int], int], dict[tuple[int, str], tuple[int, int, int]]]:
    wrapper_by_identity: dict[tuple[int, int, int, int], int] = {}
    ambiguous_identities: set[tuple[int, int, int, int]] = set()
    for target, ident in catalog.portrait_wrappers.items():
        key = tuple(ident)
        if key in wrapper_by_identity:
            ambiguous_identities.add(key)
        else:
            wrapper_by_identity[key] = target
    for key in ambiguous_identities:
        wrapper_by_identity.pop(key, None)

    rules = catalog.portrait_rules
    size_suffix = _discover_size_suffix(catalog)
    res_candidates: dict[tuple[int, str], set[tuple[int, int, int]]] = {}
    for who, pose, outfit, _frame in wrapper_by_identity:
        base = rules.base_by_actor.get(who)
        pose_s = rules.poses_by_actor.get(who, {}).get(pose)
        outfit_s = rules.outfits_by_actor.get(who, {}).get(outfit)
        if not base or pose_s is None or outfit_s is None:
            continue
        for sz, suf in size_suffix.items():
            name = f"{base}{pose_s}{outfit_s}{suf}"
            res_candidates.setdefault((who, name), set()).add((pose, outfit, sz))

    body_res_to_spec = {
        k: next(iter(v))
        for k, v in res_candidates.items()
        if len(v) == 1
    }
    return wrapper_by_identity, body_res_to_spec


def _cast_body_index(
    project: dict[str, Any], baseline: dict[str, Any]
) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for src in (baseline, project):
        for char in src.get("cast") or ():
            cid = char.get("id")
            if not isinstance(cid, str):
                continue
            for body in char.get("bodies") or ():
                bid = body.get("id")
                if isinstance(bid, str):
                    index[(cid, bid)] = body
    return index


def _resolve_body_spec(
    body_index: dict[tuple[str, str], dict[str, Any]],
    body_res_to_spec: dict[tuple[int, str], tuple[int, int, int]],
    char_id: str,
    actual_who: int,
    body_id: str,
    actor_key: str,
    line_num: int | None = None,
) -> tuple[dict[str, Any], str, int, int, int]:
    prefix = f"第 {line_num} 句" if line_num is not None else ""
    body = body_index.get((char_id, body_id))
    if body is None:
        raise ValueError(f"{prefix}角色 {actor_key} 找不到立绘定义 {body_id}。")
    ext = body.get("ext") or {}
    if ext.get("source") != "sakura":
        raise ValueError(f"{prefix}角色 {actor_key} 的立绘 {body_id} 不是当前原作（樱花萌放）原生立绘。")
    res = body.get("res") or ext.get("body")
    if not isinstance(res, str) or not res:
        raise ValueError(f"{prefix}角色 {actor_key} 的立绘 {body_id} 缺少原作资源名。")
    spec = body_res_to_spec.get((actual_who, res))
    if spec is None:
        raise ValueError(f"{prefix}角色 {actor_key} 的立绘 {res} 无法唯一映射到原作角色 {actual_who} 的姿态和服装。")
    pose, outfit, size_code = spec
    return body, res, pose, outfit, size_code


def _resolve_wrapper(
    wrapper_by_identity: dict[tuple[int, int, int, int], int],
    actual_who: int,
    pose: int,
    outfit: int,
    frame: int,
    expr_count: int,
    actor_key: str,
    res: str,
    line_num: int | None = None,
) -> int:
    prefix = f"第 {line_num} 句" if line_num is not None else ""
    if not _is_plain_int(frame) or not (0 <= frame < expr_count):
        raise ValueError(f"{prefix}角色 {actor_key}（{res}）的表情编号 {frame!r} 超出可用范围 0~{expr_count - 1}。")
    target = wrapper_by_identity.get((actual_who, pose, outfit, frame))
    if target is None:
        raise ValueError(f"{prefix}找不到角色 {actor_key}（{res}）第 {frame} 号表情对应的原作立绘包装函数。")
    return target


def _compute_native_placement(
    catalog: Any,
    actual_who: int,
    pose: int,
    size_code: int,
    actor_def: dict[str, Any],
    body_def: dict[str, Any],
    actor_key: str,
    line_num: int | None = None,
) -> tuple[int, int, int, int]:
    """Invert Sakura's portrait projection to native (pos, z, dx, dy)."""
    prefix = f"第 {line_num} 句" if line_num is not None else ""
    ext = body_def.get("ext") or {}
    image = ext.get("image")
    src = body_def.get("src") or {}
    if not isinstance(image, dict) or not all(
        _is_plain_int(image.get(k)) for k in ("width", "height", "offset_x", "offset_y")
    ):
        raise ValueError(f"{prefix}角色 {actor_key} 缺少原作立绘像素尺寸元数据，无法反算舞台位置。")
    img_w = image["width"]
    img_h = image["height"]
    off_x = image["offset_x"]
    off_y = image["offset_y"]
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"{prefix}角色 {actor_key} 的立绘像素尺寸无效。")

    ov = actor_def.get("ov") or {}
    stage_x = actor_def.get("x")
    bottom_y = ov.get("bottomY", src.get("bottomY"))
    actor_h = ov.get("height", src.get("height"))
    if not _is_finite_num(stage_x) or not _is_finite_num(bottom_y):
        raise ValueError(f"{prefix}角色 {actor_key} 缺少有效的舞台坐标。")

    orig_depth = actor_def.get("originalDepth")
    if _is_plain_int(orig_depth) and orig_depth > 0:
        z = orig_depth + 400
    else:
        if not _is_finite_num(actor_h) or actor_h <= 0:
            raise ValueError(f"{prefix}角色 {actor_key} 缺少景深或高度，无法换算原作 Z 深度。")
        z = round(400.0 + 600.0 * img_h / float(actor_h))
    if not (450 <= z <= 4000):
        raise ValueError(f"{prefix}角色 {actor_key} 换算得到的原作深度 Z={z} 超出安全范围。")

    scale = 600.0 / (z - 400)
    pivot_x, pivot_y = catalog.portrait_rules.resolve_pivot(size_code, actual_who, pose)
    raw_x = (float(stage_x) - 640.0) / scale - (off_x + img_w / 2.0 - pivot_x)
    raw_y = (float(bottom_y) - 360.0) / scale - (off_y + img_h - pivot_y)
    nx = round(raw_x)
    ny = round(raw_y)
    if not (-4000 <= nx <= 4000 and -4000 <= ny <= 4000):
        raise ValueError(f"{prefix}角色 {actor_key} 的舞台坐标超出原作立绘安全偏移范围。")

    # Choose canonical Sakura position slot if exact, otherwise center slot (1) + dx.
    pos = 1
    dx = nx
    for cand_pos, base_x in _POSITION_X.items():
        if abs(nx - base_x) <= 1:
            pos = cand_pos
            dx = 0
            break
    dy = ny

    # Round-trip check against Sakura's exact placement formula.
    check_x = round(640.0 + (_POSITION_X[pos] + dx + off_x + img_w / 2.0 - pivot_x) * scale)
    check_y = round(360.0 + (dy + off_y + img_h - pivot_y) * scale)
    if abs(check_x - float(stage_x)) > 2 or abs(check_y - float(bottom_y)) > 2:
        raise ValueError(f"{prefix}角色 {actor_key} 的坐标无法精确反算为原作原生立绘参数。")
    return pos, z, dx, dy


def _make_initial_actor_state(
    catalog: Any,
    body_index: dict[tuple[str, str], dict[str, Any]],
    body_res_to_spec: dict[tuple[int, str], tuple[int, int, int]],
    actor_def: dict[str, Any],
    *,
    line_num: int | None = None,
) -> _ActorState:
    key = actor_def["key"]
    char_id = actor_def.get("char")
    actual_who = _extract_actual_who(char_id)
    if actual_who is None:
        prefix = f"第 {line_num} 句" if line_num is not None else ""
        raise ValueError(f"{prefix}角色 {key} 的身份 {char_id!r} 不是当前原作的原生演员（native-actor-1~24）。")
    body_id = actor_def.get("body")
    if not isinstance(body_id, str):
        raise ValueError(f"角色 {key} 缺少初始立绘身体编号。")
    body_def, res, pose, outfit, size_code = _resolve_body_spec(
        body_index, body_res_to_spec, char_id, actual_who, body_id, key, line_num
    )
    frame = actor_def.get("expr", 0)
    exprs = int(body_def.get("exprs") or 1)
    if not _is_plain_int(frame) or not (0 <= frame < exprs):
        raise ValueError(f"角色 {key} 的初始表情编号 {frame!r} 超出范围。")
    pos, z, dx, dy = _compute_native_placement(
        catalog, actual_who, pose, size_code, actor_def, body_def, key, line_num
    )
    return _ActorState(
        key=key,
        actual_who=actual_who,
        body_id=body_id,
        res=res,
        pose=pose,
        outfit=outfit,
        size_code=size_code,
        frame=frame,
        pos=pos,
        z=z,
        dx=dx,
        dy=dy,
        exprs=exprs,
    )


def _trace_baseline(
    baseline: dict[str, Any],
    scene: dict[str, Any],
    catalog: Any,
    body_index: dict[tuple[str, str], dict[str, Any]],
    body_res_to_spec: dict[tuple[int, str], tuple[int, int, int]],
) -> tuple[
    dict[str, dict[str, _ActionProvenance]],
    dict[tuple[str, str], tuple[int, int, int]],
    dict[int, _ActorState],
]:
    """Trace baseline beats against originalCalls to map action provenance and end states."""
    actors_by_key = {a["key"]: a for a in scene.get("actors") or ()}
    active_by_orig_who: dict[int, str] = {}
    state_by_key: dict[str, _ActorState] = {}

    for act in scene.get("actors") or ():
        if act.get("atStart"):
            orig_who = _extract_orig_who(act["key"])
            if orig_who is not None:
                active_by_orig_who[orig_who] = act["key"]
            try:
                state_by_key[act["key"]] = _make_initial_actor_state(
                    catalog, body_index, body_res_to_spec, act
                )
            except ValueError:
                pass

    provenance_by_beat: dict[str, dict[str, _ActionProvenance]] = {}
    body_spec_before_action: dict[tuple[str, str], tuple[int, int, int]] = {}
    baseline_present_end_whos: set[int] = set()

    for beat in scene.get("beats") or ():
        bid = beat["id"]
        prov: dict[str, _ActionProvenance] = {}
        provenance_by_beat[bid] = prov
        actions = beat.get("actions") or []
        calls = beat.get("originalCalls") or []

        # Index actor actions in baseline order for exact 1-to-1 matching.
        unmatched_indices = [
            idx for idx, a in enumerate(actions)
            if a.get("type") in _ACTOR_ACTION_TYPES and "originalActorMotion" not in a
        ]
        used: set[int] = set()

        def take_next(predicate) -> dict[str, Any] | None:
            for idx in unmatched_indices:
                if idx in used:
                    continue
                if predicate(actions[idx]):
                    used.add(idx)
                    return actions[idx]
            return None

        def peek_next_for_target(target_key: str) -> tuple[int, dict[str, Any]] | None:
            for idx in unmatched_indices:
                if idx in used:
                    continue
                if actions[idx].get("target") == target_key:
                    return idx, actions[idx]
            return None

        for c in calls:
            t = c["target"]
            args = c.get("literal_arguments") or []

            if t == PRINT_TARGET:
                break

            if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE):
                for orig_who in list(active_by_orig_who):
                    key = active_by_orig_who.pop(orig_who)
                    state_by_key.pop(key, None)
                    act = take_next(lambda a, k=key: a.get("target") == k and a.get("type") == "exit")
                    if act is not None:
                        prov[act["id"]] = _ActionProvenance(
                            action_id=act["id"],
                            kind="stage_clear_exit",
                            call=c,
                            arity=0,
                            shared_ids=(act["id"],),
                            deletable=False,
                        )
                continue

            if t in catalog.cg_wrappers:
                active_by_orig_who.clear()
                state_by_key.clear()
                continue

            if t == PORTRAIT_EXIT and args and _is_plain_int(args[0]):
                orig_who = args[0]
                key = active_by_orig_who.pop(orig_who, None)
                if key is not None:
                    state_by_key.pop(key, None)
                    act = take_next(lambda a, k=key: a.get("target") == k and a.get("type") == "exit")
                    if act is not None:
                        prov[act["id"]] = _ActionProvenance(
                            action_id=act["id"],
                            kind="portrait_exit",
                            call=c,
                            arity=2,
                            shared_ids=(act["id"],),
                            deletable=not bool(c.get("dynamicArguments")),
                        )
                continue

            if t == MOTION_WRAPPER:
                act = take_next(
                    lambda a, off=c["offset"]: a.get("type") == "move"
                    and a.get("originalMotion") == off
                )
                if act is not None:
                    prov[act["id"]] = _ActionProvenance(
                        action_id=act["id"],
                        kind="motion",
                        call=c,
                        arity=5,
                        shared_ids=(act["id"],),
                        deletable=not bool(c.get("dynamicArguments")),
                    )
                continue

            if t in catalog.portrait_wrappers:
                if args and args[0] == -10:
                    continue
                orig_who = catalog.portrait_wrappers[t][0]
                if orig_who not in active_by_orig_who:
                    if all(a is None for a in args):
                        continue
                    act = take_next(
                        lambda a, ow=orig_who: a.get("type") == "enter"
                        and _extract_orig_who(a.get("target", "")) == ow
                    )
                    if act is not None:
                        key = act["target"]
                        active_by_orig_who[orig_who] = key
                        actor_def = actors_by_key.get(key)
                        if actor_def is not None:
                            try:
                                state_by_key[key] = _make_initial_actor_state(
                                    catalog, body_index, body_res_to_spec, actor_def
                                )
                            except ValueError:
                                pass
                        prov[act["id"]] = _ActionProvenance(
                            action_id=act["id"],
                            kind="portrait_enter",
                            call=c,
                            arity=10,
                            shared_ids=(act["id"],),
                            deletable=not bool(c.get("dynamicArguments")),
                        )
                else:
                    key = active_by_orig_who[orig_who]
                    st = state_by_key.get(key)
                    peek = peek_next_for_target(key)
                    if peek is None:
                        continue
                    idx1, act1 = peek
                    a1_type = act1.get("type")
                    if a1_type not in ("expr", "swap") and not (
                        a1_type == "move" and not _is_segmented_move(act1)
                    ):
                        continue
                    if st is not None:
                        body_spec_before_action[(bid, act1["id"])] = (st.pose, st.outfit, st.size_code)
                    used.add(idx1)
                    paired_move = None
                    if a1_type in ("expr", "swap") and any(a is not None for a in args):
                        peek2 = peek_next_for_target(key)
                        if (
                            peek2 is not None
                            and peek2[1].get("type") == "move"
                            and not _is_segmented_move(peek2[1])
                        ):
                            used.add(peek2[0])
                            paired_move = peek2[1]

                    has_geom = any(a is not None for a in args)
                    if paired_move is not None:
                        shared = (act1["id"], paired_move["id"])
                        for a_item in (act1, paired_move):
                            prov[a_item["id"]] = _ActionProvenance(
                                action_id=a_item["id"],
                                kind="portrait_compound",
                                call=c,
                                arity=10,
                                shared_ids=shared,
                                deletable=False,
                                has_geometry_args=True,
                            )
                    elif a1_type == "expr":
                        prov[act1["id"]] = _ActionProvenance(
                            action_id=act1["id"],
                            kind="portrait_expr",
                            call=c,
                            arity=10,
                            shared_ids=(act1["id"],),
                            deletable=(not bool(c.get("dynamicArguments")) and not has_geom),
                            has_geometry_args=has_geom,
                        )
                    elif a1_type == "swap":
                        # A swap may legitimately carry args[0] (size_code); extra pos/z/dx/dy/layer/ru args block simple deletion.
                        extra_geom = any(a is not None for a in args[1:])
                        prov[act1["id"]] = _ActionProvenance(
                            action_id=act1["id"],
                            kind="portrait_swap",
                            call=c,
                            arity=10,
                            shared_ids=(act1["id"],),
                            deletable=(not bool(c.get("dynamicArguments")) and not extra_geom),
                            has_geometry_args=extra_geom,
                        )
                    else:
                        prov[act1["id"]] = _ActionProvenance(
                            action_id=act1["id"],
                            kind="portrait_move",
                            call=c,
                            arity=10,
                            shared_ids=(act1["id"],),
                            deletable=False,
                            has_geometry_args=True,
                        )

                    # Update baseline state for this actor.
                    if st is not None:
                        actor_def = actors_by_key.get(key)
                        if a1_type == "expr" and _is_plain_int((act1.get("p") or {}).get("expr")):
                            st.frame = act1["p"]["expr"]
                        elif a1_type == "swap" and actor_def is not None:
                            new_bid = (act1.get("p") or {}).get("body")
                            if isinstance(new_bid, str):
                                try:
                                    bdef, res, pose, outfit, sz = _resolve_body_spec(
                                        body_index,
                                        body_res_to_spec,
                                        actor_def["char"],
                                        st.actual_who,
                                        new_bid,
                                        key,
                                    )
                                    st.body_id = new_bid
                                    st.res = res
                                    st.pose = pose
                                    st.outfit = outfit
                                    st.size_code = sz
                                    st.exprs = int(bdef.get("exprs") or 1)
                                    if _is_plain_int((act1.get("p") or {}).get("expr")):
                                        st.frame = act1["p"]["expr"]
                                except ValueError:
                                    pass
                        if paired_move is not None or a1_type == "move":
                            mv = paired_move or act1
                            mp = mv.get("p") or {}
                            if _is_finite_num(mp.get("x")) and _is_finite_num(mp.get("y")):
                                fake_actor = dict(
                                    actors_by_key.get(key) or {},
                                    x=mp["x"],
                                    ov={"bottomY": mp["y"]},
                                    originalDepth=st.z - 400,
                                )
                                bdef = body_index.get((fake_actor.get("char", ""), st.body_id))
                                if bdef is not None:
                                    try:
                                        st.pos, st.z, st.dx, st.dy = _compute_native_placement(
                                            catalog,
                                            st.actual_who,
                                            st.pose,
                                            st.size_code,
                                            fake_actor,
                                            bdef,
                                            key,
                                        )
                                    except ValueError:
                                        pass

    for key in active_by_orig_who.values():
        adef = actors_by_key.get(key)
        who = _extract_actual_who(adef.get("char")) if adef else None
        if who is not None:
            baseline_present_end_whos.add(who)
    baseline_end_by_who = {st.actual_who: st.copy() for st in state_by_key.values()}
    return provenance_by_beat, body_spec_before_action, baseline_end_by_who, baseline_present_end_whos


def _validate_segments(
    action: dict[str, Any],
    actor_state: _ActorState,
    line_num: int,
) -> tuple[tuple[dict[str, Any], ...], tuple[float, float]]:
    target = action["target"]
    p = action.get("p") or {}
    if set(p) - {"x", "y", "segments"} or p.get("x") is not None or p.get("y") is not None:
        raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动包含不支持的坐标字段。")
    raw_segs = p.get("segments")
    if not isinstance(raw_segs, list) or not raw_segs:
        raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动缺少有效路径段。")

    cleaned: list[dict[str, Any]] = []
    total_dx = 0.0
    total_dy = 0.0
    total_dur = 0
    for seg in raw_segs:
        if not isinstance(seg, dict) or set(seg) != {"dx", "dy", "dur", "curve"}:
            raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动字段不完整。")
        dx, dy, dur, curve = seg["dx"], seg["dy"], seg["dur"], seg["curve"]
        if not (_is_finite_num(dx) and _is_finite_num(dy)):
            raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动位移不是有效数字。")
        if not _is_plain_int(dur) or not (0 < dur <= 60000):
            raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动时长须为 1~60000ms 整数。")
        if curve not in (2, 3):
            raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动缓动仅支持原作曲线 2 或 3。")
        total_dx += float(dx)
        total_dy += float(dy)
        total_dur += dur
        cleaned.append({"dx": float(dx), "dy": float(dy), "dur": dur, "curve": curve})

    if action.get("dur") != total_dur:
        raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动总时长与各段之和不一致。")
    if abs(total_dx) > 0.01 or abs(total_dy) > 0.01:
        raise ValueError(f"第 {line_num} 句角色 {target} 的分段移动未回到起点，原作分段移动仅支持往返动作。")

    scale = action.get("motionScale")
    if (
        isinstance(scale, (list, tuple))
        and len(scale) == 2
        and all(_is_finite_num(v) and float(v) > 0 for v in scale)
    ):
        scale_pair = (float(scale[0]), float(scale[1]))
    else:
        depth = actor_state.z - 400
        if depth <= 0:
            raise ValueError(f"第 {line_num} 句角色 {target} 的景深无效，无法换算分段移动比例。")
        s = 600.0 / depth
        scale_pair = (s, s)
    return tuple(cleaned), scale_pair


def _match_native_gesture(
    segments: tuple[dict[str, Any], ...],
    scale: tuple[float, float],
    catalog: Any,
) -> tuple[int, int | None] | None:
    """Return (preset_id, ms_override_or_None) if segments match a verified native GESTURES preset."""
    motions = getattr(catalog, "motions", None) or {}
    if not segments or any(seg["curve"] != 3 or abs(seg["dx"]) > 0.01 for seg in segments):
        return None
    durs = {seg["dur"] for seg in segments}
    if len(durs) != 1:
        return None
    ms = next(iter(durs))
    for preset_id in sorted(motions):
        if preset_id not in GESTURES:
            continue
        _, default_ms, offsets = GESTURES[preset_id]
        expected = MOTION.segments([1, preset_id, ms, None, None], scale)
        if not expected or len(expected) != len(segments):
            continue
        if all(
            abs(seg["dy"] - exp["dy"]) <= 0.5 and seg["dur"] == exp["dur"]
            for seg, exp in zip(segments, expected)
        ):
            return preset_id, (None if ms == default_ms else ms)
    return None


def _check_branch_safety(
    catalog: Any,
    beats: list[dict[str, Any]],
    patched_sites: set[int],
) -> bool:
    """Verify no branch lands inside a 5-byte patched call; return whether script continues past last beat."""
    if not beats:
        return False
    first_calls = beats[0].get("originalCalls") or []
    last_calls = beats[-1].get("originalCalls") or []
    if not first_calls or not last_calls:
        return True
    first_off = first_calls[0]["offset"]
    last_end = last_calls[-1]["offset"] + 5

    story_funcs = getattr(catalog, "story_functions", None) or ()
    owner = None
    for fn in story_funcs:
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

    # Check if any non-ret instruction follows last_end inside the story function.
    for ins in owner.instructions:
        if ins.offset < last_end:
            continue
        if ins.mnemonic in ("ret", "retv", "nop"):
            continue
        return True
    return False


def _has_potential_delta(project: dict[str, Any], baseline: dict[str, Any]) -> bool:
    p_scenes = project.get("scenes") or {}
    b_scenes = baseline.get("scenes") or {}
    if p_scenes.keys() != b_scenes.keys() or len(p_scenes) != 1:
        return False
    sid = next(iter(p_scenes))
    ps, bs = p_scenes[sid], b_scenes[sid]
    if ps.get("actors") != bs.get("actors"):
        return True
    pb = ps.get("beats") or []
    bb = bs.get("beats") or []
    if len(pb) != len(bb):
        return False
    for a, b in zip(pb, bb):
        if a.get("id") != b.get("id"):
            return False
        if a.get("actions") != b.get("actions"):
            return True
    return False


def _has_delta_requiring_module(project: dict[str, Any], baseline: dict[str, Any]) -> bool:
    """Return True if any actor/action delta goes beyond existing in-place export support."""
    sid = next(iter(project["scenes"]))
    ps, bs = project["scenes"][sid], baseline["scenes"][sid]
    if ps.get("actors") != bs.get("actors"):
        return True
    for p_beat, b_beat in zip(ps["beats"], bs["beats"]):
        pa, ba = p_beat.get("actions") or [], b_beat.get("actions") or []
        if pa == ba:
            continue
        if len(pa) != len(ba):
            return True
        for a, ref in zip(pa, ba):
            if a == ref:
                continue
            if a.get("id") != ref.get("id"):
                return True
            if ref.get("type") in _ACTOR_ACTION_TYPES:
                # Existing exporter only handles same-ID originalMotion, or expr/swap p.expr only (non-prelude).
                if ("originalMotion" in ref or "originalActorMotion" in ref
                        or ("originalCommit" in ref and not _changed(a, ref, {"dur"}))):
                    continue
                if (
                    not b_beat.get("originalPrelude")
                    and ref.get("type") in ("expr", "swap")
                    and not _changed(a, ref, {"p"})
                    and not _changed(a.get("p") or {}, ref.get("p") or {}, {"expr"})
                ):
                    continue
                return True
    return False


def prepare_actions(
    project: dict[str, Any],
    baseline: dict[str, Any],
    catalog: Any,
) -> tuple[dict[str, Any], ActionDeltaPlan]:
    """Validate and compile reversible Sakura actor action additions/deletions.

    Returns ``(normalized_project, edits)`` where ``normalized_project`` restores
    only the independently handled actor action deltas back to ``baseline``,
    preserving same-ID in-place expression/motion edits and any remaining edits
    for ``original_timeline_export`` to validate and compile.
    """
    empty = ActionDeltaPlan()
    origin = project.get("originalHcb") or {}
    if origin.get("sourceId") != "sakura" or origin != baseline.get("originalHcb"):
        return project, empty
    if not _has_potential_delta(project, baseline):
        return project, empty
    if not _has_delta_requiring_module(project, baseline):
        return project, empty
    if catalog is None:
        raise ValueError("缺少原作脚本目录，无法处理新增或删除的原作立绘动作。")

    sid = next(iter(project["scenes"]))
    p_scene = project["scenes"][sid]
    b_scene = baseline["scenes"][sid]

    wrapper_by_identity, body_res_to_spec = _build_portrait_lookup(catalog)
    body_index = _cast_body_index(project, baseline)

    # Validate scene.actors deltas (only allow adding/removing atStart=False actors).
    b_actors_by_key = {a["key"]: a for a in b_scene.get("actors") or ()}
    p_actors_by_key = {a["key"]: a for a in p_scene.get("actors") or ()}
    added_actor_keys: set[str] = set()
    removed_actor_keys: set[str] = set()
    restore_scene_actors = True

    for key, p_act in p_actors_by_key.items():
        if key not in b_actors_by_key:
            if p_act.get("atStart"):
                raise ValueError(f"暂不支持新增开场即在场的角色 {key}，请在具体台词拍添加入场动作。")
            added_actor_keys.add(key)
        elif p_act != b_actors_by_key[key]:
            # Existing baseline actor was modified; do NOT hide it from existing validation.
            restore_scene_actors = False

    for key, b_act in b_actors_by_key.items():
        if key not in p_actors_by_key:
            if b_act.get("atStart"):
                restore_scene_actors = False
            else:
                removed_actor_keys.add(key)

    all_actors_by_key = dict(b_actors_by_key)
    all_actors_by_key.update(p_actors_by_key)

    provenance_by_beat, baseline_body_at_beat, baseline_end_by_who, baseline_present_end_whos = _trace_baseline(
        baseline, b_scene, catalog, body_index, body_res_to_spec
    )

    # Track live project stage state across beats.
    present_by_key: dict[str, _ActorState] = {}
    present_by_who: dict[int, str] = {}
    for act in b_scene.get("actors") or ():
        if act.get("atStart"):
            try:
                st = _make_initial_actor_state(catalog, body_index, body_res_to_spec, act)
            except ValueError:
                continue
            present_by_key[act["key"]] = st
            present_by_who[st.actual_who] = act["key"]

    setup = b_scene.get("setup") or {}
    in_cg = bool(setup.get("cg"))
    stage_cleared = bool(setup.get("originalWhite"))

    touched_whos: set[int] = set()
    used_added_actors: set[str] = set()
    replacements: list[CallReplaceOp] = []
    hooks_by_site: dict[int, CommitHookOp] = {}
    normalized_beats: list[dict[str, Any]] = []

    p_beats = p_scene["beats"]
    b_beats = b_scene["beats"]

    for p_beat, b_beat in zip(p_beats, b_beats):
        bid = b_beat["id"]
        n = b_beat["originalLine"]
        is_prelude = bool(b_beat.get("originalPrelude"))
        calls = b_beat.get("originalCalls") or []
        prov_map = provenance_by_beat.get(bid) or {}

        old_actions = b_beat.get("actions") or []
        new_actions = p_beat.get("actions") or []
        old_by_id = {a["id"]: a for a in old_actions}
        new_by_id = {a["id"]: a for a in new_actions}

        # Check relative ordering of retained baseline actions.
        kept_old_order = [a["id"] for a in old_actions if a["id"] in new_by_id]
        kept_new_order = [a["id"] for a in new_actions if a["id"] in old_by_id]
        if kept_old_order != kept_new_order:
            raise ValueError(f"第 {n} 句调整了原作动作顺序，无法安全写回。")

        # Detect beat-level stage events from originalCalls in exact call order.
        present_before_clear = set(present_by_key)
        for c in calls:
            t = c["target"]
            if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE):
                present_by_key.clear()
                present_by_who.clear()
                in_cg = False
                stage_cleared = True
            elif t in catalog.bg_wrappers:
                in_cg = False
                stage_cleared = False
            elif t in catalog.cg_wrappers:
                present_by_key.clear()
                present_by_who.clear()
                in_cg = True
                stage_cleared = False

        # Identify commit site for this beat (PRINT_TARGET for line, TRANSITION_TARGET for prelude).
        commit_site: int | None = None
        commit_arity = 0
        if calls:
            last_call = calls[-1]
            if not is_prelude and last_call["target"] == PRINT_TARGET:
                commit_site = last_call["offset"]
                commit_arity = 5
            elif is_prelude and last_call["target"] == TRANSITION_TARGET:
                commit_site = last_call["offset"]
                commit_arity = 9

        # Collect existing untouched motion ms override & edited originalMotion status on this beat.
        has_edited_orig_motion = False
        untouched_motion_ms: int | None = None
        kept_motion_whos: set[int] = set()
        for ref in old_actions:
            if "originalMotion" in ref and ref["id"] in new_by_id:
                cur_a = new_by_id[ref["id"]]
                actor_def = all_actors_by_key.get(ref["target"])
                who = _extract_actual_who(actor_def.get("char")) if actor_def else None
                if who is not None:
                    kept_motion_whos.add(who)
                if cur_a != ref:
                    has_edited_orig_motion = True
                else:
                    orig_call = next((c for c in calls if c["offset"] == ref["originalMotion"]), None)
                    if orig_call and len(orig_call.get("literal_arguments") or ()) > 2:
                        ms_arg = orig_call["literal_arguments"][2]
                        if _is_plain_int(ms_arg):
                            untouched_motion_ms = ms_arg

        # Build normalized actions list and gather per-beat actor deltas.
        norm_actions: list[dict[str, Any]] = []
        beat_exits: list[tuple[str, int, int | None]] = []  # (key, actual_who, mode)
        beat_enters: dict[str, dict[str, Any]] = {}  # key -> action
        beat_swaps: dict[str, dict[str, Any]] = {}  # key -> action
        beat_exprs: dict[str, dict[str, Any]] = {}  # key -> action
        beat_moves: list[dict[str, Any]] = []
        beat_retargets: list[CallReplaceOp] = []
        beat_deletes: list[CallReplaceOp] = []
        beat_overrides: list[CallReplaceOp] = []

        # Helper to count portrait_show calls for an orig_who on this beat (mirrors original_timeline_export).
        def has_unique_sakura_face_call(target_key: str) -> bool:
            base = target_key.split("-", 1)[0]
            count = sum(
                1
                for c in calls
                if c.get("event_kind") == "portrait_show"
                and f"a{c['native_identity'][0]}" == base
            )
            return count == 1

        # 1. Process all baseline actions (kept unchanged, kept modified, or deleted).
        kept_actor_actions: list[tuple[dict[str, Any], dict[str, Any], _ActionProvenance | None, bool]] = []
        for ref in old_actions:
            aid = ref["id"]
            kind = ref.get("type")
            is_actor = kind in _ACTOR_ACTION_TYPES
            cur = new_by_id.get(aid)

            if cur is None:
                # Action was DELETED.
                if not is_actor:
                    # Leave non-actor deletions un-normalized so existing validation checks them.
                    continue
                if kind not in _SUPPORTED_ACTOR_TYPES:
                    raise ValueError(f"第 {n} 句不支持删除原作 {kind} 动作。")
                if kind == "move" and "originalMotion" not in ref:
                    raise ValueError(f"第 {n} 句角色 {ref['target']} 的绝对位置移动不能单独删除。")
                prov = prov_map.get(aid)
                if prov is None:
                    raise ValueError(f"第 {n} 句找不到动作 {aid}（{kind}）对应的唯一原作调用，无法安全删除。")
                if prov.kind == "stage_clear_exit":
                    if ref["target"] in present_before_clear:
                        raise ValueError(f"第 {n} 句角色 {ref['target']} 的退场来自清屏转场（黑屏/白屏清场），不能单独删除。")
                    # Actor was already off stage before stage clear; deleting the redundant exit is a no-op.
                    norm_actions.append(ref)
                    continue
                if prov.kind == "portrait_compound":
                    raise ValueError(f"第 {n} 句角色 {ref['target']} 的 {kind} 与位置变化绑定在同一原作调用上，不能单独删除。")
                if not prov.deletable or prov.call is None:
                    raise ValueError(f"第 {n} 句角色 {ref['target']} 的 {kind} 调用含额外位置/动态参数，不能直接删除。")
                actor_def = all_actors_by_key.get(ref["target"])
                who = _extract_actual_who(actor_def.get("char")) if actor_def else None
                if who is not None:
                    touched_whos.add(who)
                beat_deletes.append(CallReplaceOp(site=prov.call["offset"], arity=prov.arity, kind="noop"))
                # Restore deleted actor action back to baseline in normalized_project.
                norm_actions.append(ref)
                continue

            if cur == ref:
                norm_actions.append(ref)
                if is_actor:
                    kept_actor_actions.append((ref, cur, prov_map.get(aid), False))
                continue

            # Action was MODIFIED in place (same ID).
            if not is_actor:
                norm_actions.append(cur)
                continue

            if "originalMotion" in ref or "originalActorMotion" in ref:
                # Bound motion is written by the timeline exporter, including paired depth changes.
                norm_actions.append(cur)
                kept_actor_actions.append((ref, cur, prov_map.get(aid), False))
                continue

            if kind not in _SUPPORTED_ACTOR_TYPES:
                raise ValueError(f"第 {n} 句不支持修改原作 {kind} 动作。")
            if cur.get("type") != kind or cur.get("target") != ref.get("target"):
                raise ValueError(f"第 {n} 句改动了原作动作 {aid} 的类型或目标角色，请改为删除后新增。")

            prov = prov_map.get(aid)
            actor_key = ref["target"]
            actor_def = all_actors_by_key.get(actor_key)
            actual_who = _extract_actual_who(actor_def.get("char")) if actor_def else None
            if actual_who is None or actor_def is None:
                raise ValueError(f"第 {n} 句角色 {actor_key} 不是有效的原作原生角色。")

            if kind == "expr":
                if _changed(cur, ref, {"p", "dur"}) or _changed(cur.get("p") or {}, ref.get("p") or {}, {"expr"}):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的表情动作包含不支持的字段修改。")
                st = present_by_key.get(actor_key)
                base_spec = baseline_body_at_beat.get((bid, aid))
                body_diverged = st is not None and base_spec is not None and (st.pose, st.outfit, st.size_code) != base_spec
                if (
                    cur["dur"] == ref["dur"]
                    and not is_prelude
                    and not body_diverged
                    and has_unique_sakura_face_call(actor_key)
                ):
                    # Preserve same-ID in-place expression edit for existing sakura_faces exporter!
                    norm_actions.append(cur)
                    kept_actor_actions.append((ref, cur, prov, False))
                else:
                    if prov is None or prov.call is None or prov.kind != "portrait_expr":
                        raise ValueError(f"第 {n} 句找不到角色 {actor_key} 对应的唯一原作表情调用。")
                    if cur["dur"] != ref["dur"]:
                        raise ValueError(f"第 {n} 句角色 {actor_key} 原地修改表情暂不支持更改时长，请删除后新增。")
                    if st is None:
                        raise ValueError(f"第 {n} 句角色 {actor_key} 当前不在舞台上，无法修改表情。")
                    new_frame = (cur.get("p") or {}).get("expr")
                    target_addr = _resolve_wrapper(
                        wrapper_by_identity, actual_who, st.pose, st.outfit, new_frame, st.exprs, actor_key, st.res, n
                    )
                    touched_whos.add(actual_who)
                    beat_retargets.append(CallReplaceOp(site=prov.call["offset"], arity=10, kind="retarget", target=target_addr))
                    norm_actions.append(ref)
                    kept_actor_actions.append((ref, cur, prov, True))
                continue

            if kind == "swap":
                if _changed(cur, ref, {"p", "dur"}) or _changed(cur.get("p") or {}, ref.get("p") or {}, {"body", "expr", "policy"}):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的换装动作仅支持修改身体、表情或时长。")
                if not _is_plain_int(cur.get("dur")) or not (0 <= cur["dur"] <= 6000):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的换装时长无效。")
                old_p, new_p = ref.get("p") or {}, cur.get("p") or {}
                only_expr = not _changed(new_p, old_p, {"expr"}) and cur["dur"] == ref["dur"]
                if only_expr and not is_prelude and has_unique_sakura_face_call(actor_key):
                    # Preserve same-ID swap expression-only edit for existing sakura_faces exporter!
                    norm_actions.append(cur)
                    kept_actor_actions.append((ref, cur, prov, False))
                    continue
                if prov is None or prov.call is None or prov.kind != "portrait_swap" or not prov.deletable:
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的原作换装调用包含额外位置参数，不能原地改写。")
                new_bid = new_p.get("body")
                if not isinstance(new_bid, str):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 缺少目标换装立绘。")
                bdef, res, pose, outfit, new_sz = _resolve_body_spec(
                    body_index, body_res_to_spec, actor_def["char"], actual_who, new_bid, actor_key, n
                )
                new_frame = new_p.get("expr", 0)
                target_addr = _resolve_wrapper(
                    wrapper_by_identity, actual_who, pose, outfit, new_frame, int(bdef.get("exprs") or 1), actor_key, res, n
                )
                touched_whos.add(actual_who)
                orig_args = prov.call.get("literal_arguments") or []
                if (
                    cur["dur"] == ref["dur"]
                    and all(a is None for a in orig_args)
                    and present_by_key.get(actor_key) is not None
                    and present_by_key[actor_key].size_code == new_sz
                ):
                    beat_retargets.append(CallReplaceOp(site=prov.call["offset"], arity=10, kind="retarget", target=target_addr))
                else:
                    beat_deletes.append(CallReplaceOp(site=prov.call["offset"], arity=10, kind="noop"))
                    beat_swaps[actor_key] = cur
                norm_actions.append(ref)
                kept_actor_actions.append((ref, cur, prov, True))
                continue

            if kind in ("enter", "exit"):
                if _changed(cur, ref, {"p", "dur"}) or _changed(cur.get("p") or {}, ref.get("p") or {}, {"preset"}):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的进退场动作仅支持调整淡入淡出/直接方式。")
                preset = (cur.get("p") or {}).get("preset")
                if preset not in ("fade", "cut"):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的进退场方式 {preset!r} 暂不支持原生回写，请使用 fade 或 cut。")
                if preset == "cut" and cur.get("dur") != 0:
                    raise ValueError(f"第 {n} 句角色 {actor_key} 直接进退场时长必须为 0。")
                if preset == "fade" and (not _is_plain_int(cur.get("dur")) or not (0 <= cur["dur"] <= 6000)):
                    raise ValueError(f"第 {n} 句角色 {actor_key} 淡入淡出时长无效。")
                if prov is None or prov.call is None or not prov.deletable:
                    raise ValueError(f"第 {n} 句角色 {actor_key} 的该进退场无法单独改写。")
                mode_val = 9 if preset == "cut" else None
                arg_idx = 2 if kind == "enter" else 1
                touched_whos.add(actual_who)
                beat_overrides.append(
                    CallReplaceOp(
                        site=prov.call["offset"],
                        arity=prov.arity,
                        kind="override_args",
                        arg_overrides=((arg_idx, mode_val),),
                    )
                )
                norm_actions.append(ref)
                kept_actor_actions.append((ref, cur, prov, True))
                continue

            raise ValueError(f"第 {n} 句角色 {actor_key} 的 {kind} 改动无法安全写回。")

        # 2. Apply kept baseline actor actions to live state and check downstream consistency!
        kept_exited_keys: set[str] = set()
        kept_entered_keys: set[str] = set()
        kept_swapped_keys: set[str] = set()
        kept_expr_keys: set[str] = set()

        for ref, cur, prov, already_handled in kept_actor_actions:
            kind = ref["type"]
            actor_key = ref["target"]
            if actor_key in removed_actor_keys:
                raise ValueError(f"第 {n} 句仍引用已被移除的角色 {actor_key}，请先删除该角色的所有时间线动作。")
            actor_def = all_actors_by_key.get(actor_key)
            actual_who = _extract_actual_who(actor_def.get("char")) if actor_def else None

            if kind == "enter":
                if actual_who is None or actor_def is None:
                    continue
                if actual_who in present_by_who and present_by_who[actual_who] != actor_key:
                    raise ValueError(
                        f"第 {n} 句角色 {actor_key}（原生角色 {actual_who}）会与仍在场的 {present_by_who[actual_who]} 冲突，请先让其退场。"
                    )
                if actor_key in present_by_key:
                    raise ValueError(f"第 {n} 句角色 {actor_key} 已在舞台上，不能重复入场。")
                st = _make_initial_actor_state(catalog, body_index, body_res_to_spec, actor_def, line_num=n)
                present_by_key[actor_key] = st
                present_by_who[actual_who] = actor_key
                kept_entered_keys.add(actor_key)
            elif kind == "exit":
                if prov is not None and prov.kind == "stage_clear_exit":
                    continue
                if actor_key not in present_by_key:
                    raise ValueError(f"第 {n} 句保留的退场动作对应角色 {actor_key} 已不在舞台上，请一并删除该退场或恢复先前入场。")
                st = present_by_key.pop(actor_key)
                if present_by_who.get(st.actual_who) == actor_key:
                    present_by_who.pop(st.actual_who, None)
                kept_exited_keys.add(actor_key)
            elif kind == "expr":
                st = present_by_key.get(actor_key)
                if st is None:
                    raise ValueError(f"第 {n} 句仍有角色 {actor_key} 的表情动作，请先删除该动作或恢复其入场。")
                base_spec = baseline_body_at_beat.get((bid, ref["id"]))
                target_frame = (cur.get("p") or {}).get("expr")
                if (
                    not already_handled
                    and base_spec is not None
                    and (st.pose, st.outfit, st.size_code) != base_spec
                ):
                    if prov is None or prov.call is None or prov.kind != "portrait_expr":
                        raise ValueError(
                            f"第 {n} 句角色 {actor_key} 后续表情绑定了复合立绘调用，因前置换装已变动无法安全重映射。"
                        )
                    target_addr = _resolve_wrapper(
                        wrapper_by_identity,
                        st.actual_who,
                        st.pose,
                        st.outfit,
                        target_frame,
                        st.exprs,
                        actor_key,
                        st.res,
                        n,
                    )
                    touched_whos.add(st.actual_who)
                    beat_retargets.append(
                        CallReplaceOp(site=prov.call["offset"], arity=10, kind="retarget", target=target_addr)
                    )
                if _is_plain_int(target_frame):
                    st.frame = target_frame
                kept_expr_keys.add(actor_key)
            elif kind == "swap":
                st = present_by_key.get(actor_key)
                if st is None:
                    raise ValueError(f"第 {n} 句仍有角色 {actor_key} 的换装动作，请先删除该动作或恢复其入场。")
                if actor_def is not None and actor_key not in beat_swaps:
                    new_bid = (cur.get("p") or {}).get("body")
                    if isinstance(new_bid, str):
                        bdef, res, pose, outfit, sz = _resolve_body_spec(
                            body_index, body_res_to_spec, actor_def["char"], st.actual_who, new_bid, actor_key, n
                        )
                        st.body_id = new_bid
                        st.res = res
                        st.pose = pose
                        st.outfit = outfit
                        st.size_code = sz
                        st.exprs = int(bdef.get("exprs") or 1)
                        if _is_plain_int((cur.get("p") or {}).get("expr")):
                            st.frame = cur["p"]["expr"]
                kept_swapped_keys.add(actor_key)
            elif kind == "move":
                if actor_key not in present_by_key:
                    raise ValueError(f"第 {n} 句仍有角色 {actor_key} 的移动动作，请先删除该动作或恢复其入场。")
                if not _is_segmented_move(cur):
                    mp = cur.get("p") or {}
                    st = present_by_key[actor_key]
                    if _is_finite_num(mp.get("x")) and _is_finite_num(mp.get("y")) and actor_def is not None:
                        fake_actor = dict(
                            actor_def,
                            x=mp["x"],
                            ov={"bottomY": mp["y"]},
                            originalDepth=st.z - 400,
                        )
                        bdef = body_index.get((actor_def["char"], st.body_id))
                        if bdef is not None:
                            try:
                                st.pos, st.z, st.dx, st.dy = _compute_native_placement(
                                    catalog, st.actual_who, st.pose, st.size_code, fake_actor, bdef, actor_key
                                )
                            except ValueError:
                                pass
            elif kind == "actorFx":
                if actor_key not in present_by_key and (cur.get("p") or {}).get("op") != "stop":
                    raise ValueError(f"第 {n} 句仍有角色 {actor_key} 的角色特效，不能删除其前置入场。")

        # 3. Process ADDED actions (in new_actions, not in old_by_id).
        added_actions = [a for a in new_actions if a["id"] not in old_by_id]
        for act in added_actions:
            kind = act.get("type")
            if kind not in _ACTOR_ACTION_TYPES:
                # Leave non-actor additions in normalized_actions for existing validation.
                norm_actions.append(act)
                continue
            target_key = act.get("target")
            if kind not in _SUPPORTED_ACTOR_TYPES:
                raise ValueError(f"第 {n} 句暂不支持新增 {kind} 类型的角色动作。")
            if not isinstance(target_key, str) or target_key not in p_actors_by_key:
                raise ValueError(f"第 {n} 句新增动作引用的角色 {target_key!r} 不存在。")
            actor_def = all_actors_by_key[target_key]
            actual_who = _extract_actual_who(actor_def.get("char"))
            if actual_who is None:
                raise ValueError(f"第 {n} 句新增动作的目标角色 {target_key} 不是当前原作的原生立绘角色。")
            if in_cg:
                raise ValueError(f"第 {n} 句处于 CG 模式，不能新增普通立绘动作。")
            if stage_cleared:
                raise ValueError(f"第 {n} 句处于清屏过场中，不能新增立绘动作。")

            if target_key in added_actor_keys:
                used_added_actors.add(target_key)

            if kind == "exit":
                p = act.get("p") or {}
                if set(p) != {"preset"} or p["preset"] not in ("fade", "cut"):
                    raise ValueError(
                        f"第 {n} 句角色 {target_key} 的新增退场方式 {p.get('preset')!r} 暂不支持，请使用 fade 或 cut。"
                    )
                dur = act.get("dur")
                if p["preset"] == "cut" and dur != 0:
                    raise ValueError(f"第 {n} 句角色 {target_key} 直接退场时长必须为 0。")
                if p["preset"] == "fade" and (not _is_plain_int(dur) or not (0 <= dur <= 6000)):
                    raise ValueError(f"第 {n} 句角色 {target_key} 退场淡出时长无效。")
                if target_key in kept_exited_keys or any(k == target_key for k, _, _ in beat_exits):
                    raise ValueError(f"第 {n} 句角色 {target_key} 重复设置了退场动作。")
                if target_key in kept_entered_keys or target_key in kept_swapped_keys or target_key in kept_expr_keys:
                    raise ValueError(f"第 {n} 句角色 {target_key} 退场不能与同拍已有立绘动作混用，请分拍设置。")
                if target_key not in present_by_key:
                    raise ValueError(f"第 {n} 句角色 {target_key} 当前不在舞台上，无法新增退场。")
                mode = 9 if p["preset"] == "cut" else None
                beat_exits.append((target_key, actual_who, mode))
                touched_whos.add(actual_who)
            elif kind == "enter":
                p = act.get("p") or {}
                if set(p) != {"preset"} or p["preset"] not in ("fade", "cut"):
                    raise ValueError(
                        f"第 {n} 句角色 {target_key} 的新增入场方式 {p.get('preset')!r} 暂不支持，请使用 fade 或 cut。"
                    )
                dur = act.get("dur")
                if p["preset"] == "cut" and dur != 0:
                    raise ValueError(f"第 {n} 句角色 {target_key} 直接入场时长必须为 0。")
                if p["preset"] == "fade" and (not _is_plain_int(dur) or not (0 <= dur <= 6000)):
                    raise ValueError(f"第 {n} 句角色 {target_key} 入场淡入时长无效。")
                if target_key in beat_enters or target_key in kept_entered_keys:
                    raise ValueError(f"第 {n} 句角色 {target_key} 重复设置了入场动作。")
                beat_enters[target_key] = act
                touched_whos.add(actual_who)
            elif kind == "swap":
                p = act.get("p") or {}
                if not isinstance(p.get("body"), str) or set(p) - {"body", "policy", "expr"}:
                    raise ValueError(f"第 {n} 句角色 {target_key} 的新增换装参数不完整。")
                if p.get("policy", "keep") not in ("keep", "source"):
                    raise ValueError(f"第 {n} 句角色 {target_key} 的换装缩放策略无效。")
                dur = act.get("dur")
                if not _is_plain_int(dur) or not (0 <= dur <= 6000):
                    raise ValueError(f"第 {n} 句角色 {target_key} 的换装时长无效。")
                if target_key in beat_swaps or target_key in kept_swapped_keys:
                    raise ValueError(f"第 {n} 句角色 {target_key} 同拍有多条换装动作，请合并为一条。")
                beat_swaps[target_key] = act
                touched_whos.add(actual_who)
            elif kind == "expr":
                p = act.get("p") or {}
                if set(p) != {"expr"} or not _is_plain_int(p["expr"]):
                    raise ValueError(f"第 {n} 句角色 {target_key} 的新增表情参数无效。")
                dur = act.get("dur")
                if not _is_plain_int(dur) or not (0 <= dur <= 6000):
                    raise ValueError(f"第 {n} 句角色 {target_key} 的新增表情时长无效。")
                if target_key in beat_exprs or target_key in kept_expr_keys:
                    raise ValueError(f"第 {n} 句角色 {target_key} 同拍有多条表情动作，请合并为一条。")
                beat_exprs[target_key] = act
                touched_whos.add(actual_who)
            elif kind == "move":
                if not _is_segmented_move(act):
                    raise ValueError(f"第 {n} 句角色 {target_key} 的绝对位置移动暂不支持新增回写，请使用分段移动（segments）。")
                beat_moves.append(act)
                touched_whos.add(actual_who)

        # 4. Validate same-beat combinations and emit before_ops in exact native order:
        #    exits -> enters/swaps -> standalone exprs -> segmented moves.
        before_ops: list[CallOp | CustomMotionBatchOp] = []
        exiting_keys = {k for k, _, _ in beat_exits}
        exiting_whos = {w for _, w, _ in beat_exits}

        for key, actual_who, mode in beat_exits:
            if key in beat_enters or key in beat_swaps or key in beat_exprs or any(
                m["target"] == key for m in beat_moves
            ):
                raise ValueError(f"第 {n} 句角色 {key} 退场不能与同拍其他立绘动作混用，请分拍设置。")
            st = present_by_key.pop(key)
            if present_by_who.get(actual_who) == key:
                present_by_who.pop(actual_who, None)
            before_ops.append(CallOp(target=PORTRAIT_EXIT, args=(actual_who, mode), expected_arity=2))

        for key, enter_act in beat_enters.items():
            actor_def = all_actors_by_key[key]
            actual_who = _extract_actual_who(actor_def["char"])
            assert actual_who is not None
            if actual_who in exiting_whos:
                raise ValueError(f"第 {n} 句原生角色 {actual_who} 不能在同一拍既退场又入场，请分拍设置。")
            if key in present_by_key:
                raise ValueError(f"第 {n} 句角色 {key} 已在舞台上，不能重复入场。")
            if actual_who in present_by_who:
                raise ValueError(
                    f"第 {n} 句原生角色 {actual_who}（{key}）已被在场角色 {present_by_who[actual_who]} 占用，不能同时入场。"
                )

            swap_act = beat_swaps.pop(key, None)
            expr_act = beat_exprs.pop(key, None)
            body_id = (swap_act["p"]["body"] if swap_act else actor_def["body"])
            bdef, res, pose, outfit, size_code = _resolve_body_spec(
                body_index, body_res_to_spec, actor_def["char"], actual_who, body_id, key, n
            )
            exprs = int(bdef.get("exprs") or 1)
            frame = actor_def.get("expr", 0)
            if swap_act is not None and "expr" in (swap_act.get("p") or {}):
                frame = swap_act["p"]["expr"]
            if expr_act is not None:
                expr_frame = expr_act["p"]["expr"]
                if swap_act is not None and "expr" in (swap_act.get("p") or {}) and expr_frame != frame:
                    raise ValueError(f"第 {n} 句角色 {key} 同拍换装与表情编号不一致。")
                frame = expr_frame
            wrapper = _resolve_wrapper(
                wrapper_by_identity, actual_who, pose, outfit, frame, exprs, key, res, n
            )
            pos, z, dx, dy = _compute_native_placement(
                catalog, actual_who, pose, size_code, actor_def, bdef, key, n
            )
            entrance = 9 if enter_act["p"]["preset"] == "cut" else None
            before_ops.append(
                CallOp(
                    target=wrapper,
                    args=(size_code, pos, entrance, z, dx, dy, None, None, None, None),
                    expected_arity=10,
                )
            )
            st = _ActorState(
                key=key,
                actual_who=actual_who,
                body_id=body_id,
                res=res,
                pose=pose,
                outfit=outfit,
                size_code=size_code,
                frame=frame,
                pos=pos,
                z=z,
                dx=dx,
                dy=dy,
                exprs=exprs,
            )
            present_by_key[key] = st
            present_by_who[actual_who] = key

        for key, swap_act in beat_swaps.items():
            st = present_by_key.get(key)
            if st is None:
                raise ValueError(f"第 {n} 句角色 {key} 尚未入场或已退场，无法新增换装。")
            actor_def = all_actors_by_key[key]
            expr_act = beat_exprs.pop(key, None)
            new_bid = swap_act["p"]["body"]
            bdef, res, pose, outfit, new_sz = _resolve_body_spec(
                body_index, body_res_to_spec, actor_def["char"], st.actual_who, new_bid, key, n
            )
            exprs = int(bdef.get("exprs") or 1)
            frame = swap_act["p"].get("expr", 0)
            if expr_act is not None:
                expr_frame = expr_act["p"]["expr"]
                if "expr" in swap_act["p"] and expr_frame != frame:
                    raise ValueError(f"第 {n} 句角色 {key} 同拍换装与表情编号不一致。")
                frame = expr_frame
            wrapper = _resolve_wrapper(
                wrapper_by_identity, st.actual_who, pose, outfit, frame, exprs, key, res, n
            )
            size_arg = new_sz if new_sz != st.size_code else None
            entrance = 9 if swap_act["dur"] == 0 else None
            before_ops.append(
                CallOp(
                    target=wrapper,
                    args=(size_arg, None, entrance, None, None, None, None, None, None, None),
                    expected_arity=10,
                )
            )
            st.body_id = new_bid
            st.res = res
            st.pose = pose
            st.outfit = outfit
            st.size_code = new_sz
            st.frame = frame
            st.exprs = exprs

        for key, expr_act in beat_exprs.items():
            st = present_by_key.get(key)
            if st is None:
                raise ValueError(f"第 {n} 句角色 {key} 尚未入场或已退场，无法新增表情。")
            if key in kept_entered_keys or key in kept_swapped_keys:
                raise ValueError(f"第 {n} 句角色 {key} 已有同拍入场或换装，请直接修改其表情编号或放到下一拍。")
            frame = expr_act["p"]["expr"]
            wrapper = _resolve_wrapper(
                wrapper_by_identity, st.actual_who, st.pose, st.outfit, frame, st.exprs, key, st.res, n
            )
            dur = expr_act["dur"]
            if dur == 150:
                before_ops.append(CallOp(target=wrapper, args=(None,) * 10, expected_arity=10))
            else:
                fn = (getattr(catalog, "by_start", None) or {}).get(EXPR_CROSSFADE)
                if fn is None or fn.args != 4:
                    raise ValueError(f"第 {n} 句角色 {key} 的自定义表情时长 {dur}ms 缺少原作 0x6996D 接口，请使用 150ms。")
                before_ops.append(
                    CallOp(
                        target=EXPR_CROSSFADE,
                        args=(st.actual_who, frame, max(1, dur), None),
                        expected_arity=4,
                    )
                )
            st.frame = frame

        if beat_moves:
            added_move_whos: set[int] = set()
            custom_specs: list[CustomMotionSpec] = []
            native_specs: list[tuple[int, int, int | None]] = []
            for mv in beat_moves:
                key = mv["target"]
                st = present_by_key.get(key)
                if st is None:
                    raise ValueError(f"第 {n} 句角色 {key} 尚未入场或已退场，无法新增分段移动。")
                if st.actual_who in kept_motion_whos or st.actual_who in added_move_whos:
                    raise ValueError(f"第 {n} 句同一角色 {key} 不能在同一拍叠加多条分段移动。")
                added_move_whos.add(st.actual_who)
                segs, scale = _validate_segments(mv, st, n)
                preset = _match_native_gesture(segs, scale, catalog)
                if preset is not None and not custom_specs:
                    native_specs.append((st.actual_who, preset[0], preset[1]))
                else:
                    custom_specs.append(CustomMotionSpec(actor=st.actual_who, segments=segs, scale=scale))

            if custom_specs and has_edited_orig_motion:
                raise ValueError(f"第 {n} 句已有修改过的原作分段移动，不能同拍再新增自定义分段移动。")

            # If native motions disagree on global[1219] ms override (or conflict with an untouched motion's ms),
            # promote all added motions on this beat to custom paths so each carries its own exact duration.
            ms_values = {m for _, _, m in native_specs}
            if untouched_motion_ms is not None:
                ms_values.add(untouched_motion_ms)
            if native_specs and len(ms_values) > 1:
                promoted = []
                for mv in beat_moves:
                    st = present_by_key[mv["target"]]
                    segs, scale = _validate_segments(mv, st, n)
                    promoted.append(CustomMotionSpec(actor=st.actual_who, segments=segs, scale=scale))
                custom_specs = promoted
                native_specs = []

            if custom_specs:
                if has_edited_orig_motion:
                    raise ValueError(f"第 {n} 句已有修改过的原作分段移动，不能同拍再新增自定义分段移动。")
                before_ops.append(
                    CustomMotionBatchOp(
                        motions=tuple(custom_specs),
                        native_motions=tuple(native_specs),
                        preserve_ms=untouched_motion_ms,
                    )
                )
            else:
                if has_edited_orig_motion:
                    raise ValueError(f"第 {n} 句已有修改过的原作分段移动，不能同拍再叠加新的分段移动。")
                for who, preset_id, ms_override in native_specs:
                    before_ops.append(
                        CallOp(
                            target=MOTION_WRAPPER,
                            args=(who, preset_id, ms_override, None, None),
                            expected_arity=5,
                        )
                    )

        replacements.extend(beat_deletes)
        replacements.extend(beat_retargets)
        replacements.extend(beat_overrides)

        if before_ops:
            if commit_site is None:
                raise ValueError(f"第 {n} 句缺少可安全挂接的原作提交点，无法插入新增动作。")
            hooks_by_site[commit_site] = CommitHookOp(
                line=n,
                site=commit_site,
                arity=commit_arity,
                before_ops=tuple(before_ops),
                after_ops=(),
            )

        if is_prelude and b_beat.get("method") in ("reveal", "dissolve", "mask"):
            stage_cleared = False

        if norm_actions == p_beat.get("actions"):
            normalized_beats.append(p_beat)
        else:
            normalized_beats.append(dict(p_beat, actions=norm_actions))

    # Reject dangling newly-added scene actors that were never entered by any action.
    unused_added = added_actor_keys - used_added_actors
    if unused_added:
        names = "、".join(sorted(unused_added))
        raise ValueError(f"新增了未在时间线上入场的角色 {names}，无法写回原作。")

    # 5. Segment-end boundary restoration to prevent state leaking outside [first, last].
    last_beat = b_beats[-1]
    last_calls = last_beat.get("originalCalls") or []
    last_is_prelude = bool(last_beat.get("originalPrelude"))
    last_commit_site: int | None = None
    last_commit_arity = 0
    if last_calls:
        if not last_is_prelude and last_calls[-1]["target"] == PRINT_TARGET:
            last_commit_site = last_calls[-1]["offset"]
            last_commit_arity = 5
        elif last_is_prelude and last_calls[-1]["target"] == TRANSITION_TARGET:
            last_commit_site = last_calls[-1]["offset"]
            last_commit_arity = 9

    project_end_by_who = {st.actual_who: st for st in present_by_key.values()}
    patched_sites = {op.site for op in replacements} | set(hooks_by_site)
    continues_after = _check_branch_safety(catalog, b_beats, patched_sites)

    after_ops: list[CallOp] = []
    if continues_after and touched_whos:
        needs_commit = False
        expr_only_restores: list[CallOp] = []
        for who in sorted(touched_whos):
            p_end = project_end_by_who.get(who)
            b_end = baseline_end_by_who.get(who)
            if b_end is None and who in baseline_present_end_whos:
                raise ValueError(f"无法确认原生角色 {who} 在选段末尾的原作状态，拒绝可能影响段外的修改。")
            if p_end is None and b_end is None:
                continue
            if p_end is not None and b_end is None:
                # Added actor or deleted exit: cut-hide cleanly right after last beat returns.
                after_ops.append(CallOp(target=PORTRAIT_EXIT, args=(who, 9), expected_arity=2))
                needs_commit = True
            elif p_end is None and b_end is not None:
                # Deleted enter or added exit: cut-restore actor to baseline's exact end state.
                wrapper = _resolve_wrapper(
                    wrapper_by_identity,
                    who,
                    b_end.pose,
                    b_end.outfit,
                    b_end.frame,
                    b_end.exprs,
                    b_end.key,
                    b_end.res,
                    last_beat["originalLine"],
                )
                after_ops.append(
                    CallOp(
                        target=wrapper,
                        args=(b_end.size_code, b_end.pos, 9, b_end.z, b_end.dx, b_end.dy, None, None, None, None),
                        expected_arity=10,
                    )
                )
                needs_commit = True
            else:
                assert p_end is not None and b_end is not None
                if (p_end.pose, p_end.outfit, p_end.size_code) != (b_end.pose, b_end.outfit, b_end.size_code):
                    wrapper = _resolve_wrapper(
                        wrapper_by_identity,
                        who,
                        b_end.pose,
                        b_end.outfit,
                        b_end.frame,
                        b_end.exprs,
                        b_end.key,
                        b_end.res,
                        last_beat["originalLine"],
                    )
                    size_arg = b_end.size_code if b_end.size_code != p_end.size_code else None
                    after_ops.append(
                        CallOp(
                            target=wrapper,
                            args=(size_arg, None, 9, None, None, None, None, None, None, None),
                            expected_arity=10,
                        )
                    )
                    needs_commit = True
                elif p_end.frame != b_end.frame:
                    wrapper = _resolve_wrapper(
                        wrapper_by_identity,
                        who,
                        b_end.pose,
                        b_end.outfit,
                        b_end.frame,
                        b_end.exprs,
                        b_end.key,
                        b_end.res,
                        last_beat["originalLine"],
                    )
                    expr_only_restores.append(CallOp(target=wrapper, args=(None,) * 10, expected_arity=10))

        if needs_commit:
            fn = (getattr(catalog, "by_start", None) or {}).get(PORTRAIT_COMMIT_WAIT)
            if fn is None or fn.args != 4:
                raise ValueError("缺少原作立绘提交函数 0x60441，无法安全恢复段尾状态。")
            after_ops.append(CallOp(target=PORTRAIT_COMMIT_WAIT, args=(None, None, None, None), expected_arity=4))
        after_ops.extend(expr_only_restores)

    if after_ops:
        if last_commit_site is None:
            raise ValueError("选段末句缺少原作提交点，无法隔离段外立绘状态。")
        existing_hook = hooks_by_site.get(last_commit_site)
        if existing_hook is not None:
            hooks_by_site[last_commit_site] = CommitHookOp(
                line=existing_hook.line,
                site=existing_hook.site,
                arity=existing_hook.arity,
                before_ops=existing_hook.before_ops,
                after_ops=tuple(after_ops),
            )
        else:
            hooks_by_site[last_commit_site] = CommitHookOp(
                line=last_beat["originalLine"],
                site=last_commit_site,
                arity=last_commit_arity,
                before_ops=(),
                after_ops=tuple(after_ops),
            )
            _check_branch_safety(catalog, b_beats, {last_commit_site})

    # Verify replacement sites are unique and disjoint from commit hook sites.
    seen_rep_sites: set[int] = set()
    for op in replacements:
        if op.site in seen_rep_sites:
            raise ValueError(f"调用点 0x{op.site:X} 存在冲突的动作改写。")
        if op.site in hooks_by_site:
            raise ValueError(f"提交点 0x{op.site:X} 同时被删除和挂接，无法安全写回。")
        seen_rep_sites.add(op.site)

    ordered_replacements = tuple(sorted(replacements, key=lambda op: op.site))
    ordered_hooks = tuple(hooks_by_site[site] for site in sorted(hooks_by_site))
    plan = ActionDeltaPlan(replacements=ordered_replacements, hooks=ordered_hooks)

    if not plan:
        return project, empty

    normalized = copy.deepcopy(project)
    norm_scene = normalized["scenes"][sid]
    norm_scene["beats"] = normalized_beats
    if restore_scene_actors and (added_actor_keys or removed_actor_keys):
        norm_scene["actors"] = copy.deepcopy(b_scene["actors"])
    return normalized, plan


def _copy_code_multi(
    source: bytes,
    start: int,
    end: int,
    address: int,
    target_callee: int,
    by_index: dict[int, int],
) -> bytearray:
    """Clone a function body, rebasing local branches and routing selected call indices."""
    code = bytearray(source[start:end])
    pos = start
    index = 0
    while pos < end:
        op = source[pos]
        if op == 14:
            raise ValueError("移动函数出现了额外字符串。")
        endpos = pos + 1
        if op in _OPERAND_FORMATS:
            _, endpos = _read_operand(source, endpos, _OPERAND_FORMATS[op], end)
        if op in (2, 6, 7, 10):
            target = unpack_from("<I", source, pos + 1)[0]
            if op in (6, 7):
                if not start <= target <= end:
                    raise ValueError("移动函数跳出了原作区间。")
                code[pos - start + 1 : pos - start + 5] = pack("<I", address + target - start)
            elif target == target_callee:
                index += 1
                if index in by_index:
                    code[pos - start + 1 : pos - start + 5] = pack("<I", by_index[index])
        pos = endpos
    if by_index and index < max(by_index):
        raise ValueError("未找到原作移动函数的对应角色调用位置。")
    return code


def _compile_custom_motion_batch(
    base_payload: bytes,
    result: bytearray,
    batch: CustomMotionBatchOp,
) -> list[CallOp]:
    """Compile one or more custom segmented moves sharing one cloned thread-4 chain."""
    if base_payload[MOTION.entry : MOTION.entry + 2] != bytes((1, 5)):
        raise ValueError("原作移动入口 0x822AD 签名不符，无法编译自定义分段移动。")
    preset = 1
    base_routine = MOTION.presets[preset][0]
    disp_start, disp_end, _ = MOTION.chain[0]
    thread_start, thread_end, _ = MOTION.chain[1]

    by_actor_disp: dict[int, int] = {}
    for spec in batch.motions:
        if not (1 <= spec.actor <= MOTION.actor_count):
            raise ValueError(f"移动目标角色编号 {spec.actor} 超出原作范围。")
        path_addr = len(result)
        result.extend(_path_code(base_payload, path_addr, list(spec.segments), spec.scale, MOTION))
        disp_addr = len(result)
        result.extend(_copy_code(base_payload, disp_start, disp_end, disp_addr, {base_routine: path_addr}))
        by_actor_disp[spec.actor] = disp_addr

    thread_addr = len(result)
    result.extend(
        _copy_code_multi(base_payload, thread_start, thread_end, thread_addr, disp_start, by_actor_disp)
    )

    address, callee = thread_addr, thread_start
    for start, end, _per_actor in MOTION.chain[2:]:
        target = len(result)
        result.extend(_copy_code(base_payload, start, end, target, {callee: address}))
        address, callee = target, start

    ops: list[CallOp] = []
    # Emit custom paths first, then native preset motions (so native ms_override wins global[1219]).
    for spec in batch.motions:
        ops.append(CallOp(target=address, args=(spec.actor, preset, batch.preserve_ms, None, None), expected_arity=5))
    for who, preset_id, ms_override in batch.native_motions:
        ops.append(CallOp(target=address, args=(who, preset_id, ms_override, None, None), expected_arity=5))
    return ops


def write_actions(payload: bytes, edits: ActionDeltaPlan | None) -> bytes:
    """Apply prepared action delta edits onto post-swap HCB bytecode without shifting offsets."""
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("payload 必须是 HCB 字节序列。")
    if not edits:
        return bytes(payload)
    if not isinstance(edits, ActionDeltaPlan):
        raise ValueError("edits 参数格式无效。")

    base = bytes(payload)
    result = bytearray(base)
    noop_cache: dict[int, int] = {}

    def get_noop(arity: int) -> int:
        addr = noop_cache.get(arity)
        if addr is None:
            addr = len(result)
            result.extend((1, arity, 0, 4))
            noop_cache[arity] = addr
        return addr

    def verify_callee(target: int, arity: int) -> None:
        if not (0 <= target <= len(result) - 3) or result[target : target + 2] != bytes((1, arity)):
            raise ValueError(f"目标函数 0x{target:X} 的参数数量与预期（{arity}）不符。")

    def verify_call_site(site: int, arity: int) -> int:
        if not (0 <= site <= len(result) - 5) or result[site] != 2:
            raise ValueError(f"调用点 0x{site:X} 不是有效的 5 字节 CALL 指令。")
        callee = unpack_from("<I", result, site + 1)[0]
        verify_callee(callee, arity)
        return callee

    # 1. Apply in-place call deletions, retargets, and argument overrides in offset order.
    for op in edits.replacements:
        current_callee = verify_call_site(op.site, op.arity)
        if op.kind == "noop":
            result[op.site : op.site + 5] = _call(get_noop(op.arity))
        elif op.kind == "retarget":
            if op.target is None:
                raise ValueError(f"调用点 0x{op.site:X} 缺少重定位目标地址。")
            verify_callee(op.target, op.arity)
            result[op.site : op.site + 5] = _call(op.target)
        elif op.kind == "override_args":
            overrides = dict(op.arg_overrides)
            if not all(0 <= idx < op.arity for idx in overrides):
                raise ValueError(f"调用点 0x{op.site:X} 参数索引越界。")
            wrapper_addr = len(result)
            body = bytearray((1, op.arity, 0))
            for i in range(op.arity):
                body.extend(_push(overrides[i]) if i in overrides else pack("<Bb", 16, i - op.arity - 1))
            body.extend(_call(current_callee))
            body.append(4)
            result.extend(body)
            result[op.site : op.site + 5] = _call(wrapper_addr)
        else:
            raise ValueError(f"未知的调用改写类型：{op.kind!r}。")

    # 2. Apply commit-point hooks in original commit-point order without moving any original bytes.
    for hook in edits.hooks:
        current_callee = verify_call_site(hook.site, hook.arity)
        compiled_before: list[CallOp] = []
        for item in hook.before_ops:
            if isinstance(item, CustomMotionBatchOp):
                compiled_before.extend(_compile_custom_motion_batch(base, result, item))
            else:
                compiled_before.append(item)
        compiled_after: list[CallOp] = []
        for item in hook.after_ops:
            if isinstance(item, CustomMotionBatchOp):
                compiled_after.extend(_compile_custom_motion_batch(base, result, item))
            else:
                compiled_after.append(item)

        wrapper_addr = len(result)
        body = bytearray((1, hook.arity, 0))
        for call_op in compiled_before:
            verify_callee(call_op.target, call_op.expected_arity)
            body.extend(_arguments(call_op.args) + _call(call_op.target))
        for i in range(hook.arity):
            body.extend(pack("<Bb", 16, i - hook.arity - 1))
        body.extend(_call(current_callee))
        for call_op in compiled_after:
            verify_callee(call_op.target, call_op.expected_arity)
            body.extend(_arguments(call_op.args) + _call(call_op.target))
        body.append(4)
        result.extend(body)
        result[hook.site : hook.site + 5] = _call(wrapper_addr)

    return bytes(result)

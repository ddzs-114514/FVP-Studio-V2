"""Automatic HCB discovery and full-script scanner for Sakura, Moyu."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from .hcb import parse_bytes
from .original_actor_motion import ActorMotionSpec, discover_actor_motion
from .original_actor_color import ActorColorSpec, discover_actor_color
from .original_performance import (
    cg_reveal_flag,
    dissolve_targets,
    flash_hold_wrappers,
    portrait_table,
    solid_stage_fills,
)
from .original_portrait_catalog import discover_portraits
from .original_stage_ops import (
    CgLoadSpec,
    CgMotionSpec,
    EyecatchSpec,
    PortraitCommitSpec,
    WaitSyncSpec,
    discover_cg_load,
    discover_cg_motion,
    discover_eyecatch,
    discover_portrait_commit,
    discover_wait_sync,
)
from .native_particles import _discover
from .native_portrait_acceptance import _function_spans
from .original_dialogue_index import (
    FULL_NUMBER_START,
    DialogueConvention,
    ScannedLine,
    discover_story_functions,
    scan_dialogue_lines,
)

PRINT_TARGET = 0x4CEFD
PORTRAIT_DISPATCH = 0x58B8C
BGM_DISPATCH = 0x5511C
CG_DISPATCH = 0x51420
CG_PREP = 0x10271
CG_COMMIT = 0x10298
BG_LOAD_PRIMARY = 0x5074C
BG_LOAD_BLUR = 0x50859
BG_TIME_SYNC = 0x16F8E
ENV_PLAY = 0x54EB1
SPEAKER_PREP = 0x19E0
SPEAKER_PRINT = 0x4CCDA
HALO_WRAPPER = 0x9CF45
HALO_IMPL = 0x9CAC2
SCREEN_LIGHT = 0x9D283
ACTOR_FX_WRAPPER = 0x56FB6
ACTOR_FX_THREAD = 0x56FC8
ACTOR_FX_STOP = 0x58B10
TRANSITION_TARGET = 0x55D3D
MOTION_WRAPPER = 0x822AD
MOTION_DISPATCH = 0x7BD9E
SE_PLAY = 0x547D2
SE_SYS_PLAY = 0x54763
PORTRAIT_EXIT = 0x60433
PORTRAIT_BATCH_HIDE = 0x60441

SAKURA_CONVENTION = DialogueConvention(
    print_target=PRINT_TARGET,
    register_target=None,
    text_arg_index=0,
    number_start=FULL_NUMBER_START,
    watched_globals=frozenset((942, 943)),
    string_args_as_slot_only=False,
    verify_active_calls=False,
)
_HALO_VALID_RE = re.compile(r"EF_e08(?:_[B-KM-O])?")
_BU_EFFECT_RE = re.compile(r"^bu_effect(\d+)_([FNUL])_(\d+)$")


@dataclass(frozen=True)
class SpeakerInfo:
    target: int
    actor_id: int
    args_count: int
    jp_name: str
    zh_offset: int | None
    unknown_offset: int | None
    alt_jp: dict[int, str]
    alt_zh_offset: dict[int, int]


@dataclass(frozen=True)
class HaloVariant:
    variant: int
    image: str
    alpha: int
    default_additive: bool


@dataclass
class PortraitRules:
    base_by_actor: dict[int, str]
    poses_by_actor: dict[int, dict[int, str]]
    outfits_by_actor: dict[int, dict[int, str]]
    size_suffix: dict[int, str]
    # (size_code, actor_id, pose_or_None) -> (pivot_x, pivot_y)
    pivots: dict[tuple[int, int | None, int | None], tuple[int, int]]
    # actor_id -> first discovered (pose, outfit, frame) for default cast body
    default_identity: dict[int, tuple[int, int, int]]

    def resolve_name(self, who: int, pose: int, outfit: int, size_code: int) -> str | None:
        base = self.base_by_actor.get(who)
        pose_s = self.poses_by_actor.get(who, {}).get(pose)
        outfit_s = self.outfits_by_actor.get(who, {}).get(outfit)
        suffix = self.size_suffix.get(size_code)
        if not base or pose_s is None or outfit_s is None or suffix is None:
            return None
        return f"{base}{pose_s}{outfit_s}{suffix}"

    def resolve_pivot(self, size_code: int, who: int, pose: int) -> tuple[int, int]:
        for key in (
            (size_code, who, pose),
            (size_code, who, None),
            (size_code, None, None),
            (0, who, pose),
            (0, who, None),
            (0, None, None),
        ):
            val = self.pivots.get(key)
            if val is not None:
                return val
        return (1100, 775)


@dataclass
class SakuraCatalog:
    doc: Any
    functions: list[Any]
    by_start: dict[int, Any]
    story_functions: list[Any]
    portrait_wrappers: dict[int, tuple[int, int, int, int]]
    portrait_rules: PortraitRules
    speaker_wrappers: dict[int, SpeakerInfo]
    speaker_by_actor: dict[int, SpeakerInfo]
    bgm_wrappers: dict[int, int]
    cg_wrappers: dict[int, str]
    bg_wrappers: dict[int, Any]
    particles_start: int | None
    particles_stop: int | None
    particle_presets: dict[int, list[str]]
    particle_layers: dict[int, list[dict[str, Any]]]
    actor_fx_images: dict[tuple[int, str], list[str]]
    halo_variants: dict[int | None, HaloVariant]
    masks: dict[int, str]
    motions: dict[int, int]
    time_of_day_map: dict[int, int]
    cg_load_spec: CgLoadSpec | None = None
    cg_motion_spec: CgMotionSpec | None = None
    portrait_commit_spec: PortraitCommitSpec | None = None
    eyecatch_spec: EyecatchSpec | None = None
    wait_sync_spec: WaitSyncSpec | None = None
    actor_motion_spec: ActorMotionSpec | None = None
    actor_color_spec: ActorColorSpec | None = None
    stage_fills: dict[int, str] = field(default_factory=dict)
    cg_reveal_flag: tuple[int, int] | None = None
    flash_hold_wrappers: dict[int, tuple[str, int, int | None, int | None]] = field(default_factory=dict)


def _discover_portrait_rules(
    by_start: dict[int, Any],
    portrait_wrappers: dict[int, tuple[int, int, int, int]],
) -> PortraitRules:
    base_by_actor: dict[int, str] = {}
    poses_by_actor: dict[int, dict[int, str]] = {}
    outfits_by_actor: dict[int, dict[int, str]] = {}
    size_suffix: dict[int, str] = {0: "L", 1: "", 2: "S", -1: "U"}
    pivots: dict[tuple[int, int | None, int | None], tuple[int, int]] = {}

    f = by_start.get(PORTRAIT_DISPATCH)
    if f is not None:
        ins = f.instructions
        n = len(ins)

        base_by_actor, poses_by_actor, outfits_by_actor = portrait_table(ins, -15)

        # Parse size suffix section (L / S / U)
        for j in range(max(0, n - 3700), n - 10):
            if (
                ins[j].mnemonic == "push_stack"
                and ins[j].operands["value"] == -11
                and ins[j + 1].mnemonic in ("push_i8", "push_i16")
            ):
                val = ins[j + 1].operands["value"]
                step = 2
                if j + 2 < n and ins[j + 2].mnemonic == "neg":
                    val = -val
                    step = 3
                if j + step < n and ins[j + step].mnemonic == "set_e":
                    for k in range(j + step + 1, min(n, j + step + 15)):
                        if ins[k].mnemonic == "push_string" and ins[k].text in ("L", "S", "U"):
                            size_suffix[val] = ins[k].text
                            break

        # Parse pivot table after 0x5E930: blocks per size_code (-11 == 0, -1, 1, 2)
        # Sets local 14 (pivot_x) and local 15 (pivot_y), then overrides per -15 (who) and -14 (pose).
        piv_start = next((k for k, i in enumerate(ins) if i.offset >= 0x5E930), n)
        piv_end = next((k for k, i in enumerate(ins[piv_start:], piv_start) if i.offset >= 0x5F100), n)
        cur_size: int | None = None
        default_px, default_py = 1100, 775
        cur_who: int | None = None
        cur_who_end: int = 0
        cur_pose: int | None = None
        cur_pose_end: int = 0
        j = piv_start
        while j < piv_end:
            cur = ins[j]
            if cur_pose is not None and cur.offset >= cur_pose_end:
                cur_pose = None
            if cur_who is not None and cur.offset >= cur_who_end:
                cur_who = None
                cur_pose = None
            # Check size_code branch: push_stack -11; push_i8 v; [neg]; set_e; jz
            if cur.mnemonic == "push_stack" and cur.operands["value"] == -11 and j + 3 < piv_end:
                if ins[j + 1].mnemonic in ("push_i8", "push_i16"):
                    val = ins[j + 1].operands["value"]
                    k = j + 2
                    if ins[k].mnemonic == "neg":
                        val = -val
                        k += 1
                    if k + 1 < piv_end and ins[k].mnemonic == "set_e" and ins[k + 1].mnemonic == "jz":
                        cur_size = val
                        cur_who = None
                        cur_pose = None
                        j = k + 2
                        continue
            # Check default pivot_x (local 14) and pivot_y (local 15) right after size check
            if (
                cur_size is not None
                and cur_who is None
                and cur.mnemonic in ("push_i8", "push_i16", "push_i32")
                and j + 1 < piv_end
                and ins[j + 1].mnemonic == "pop_stack"
                and ins[j + 1].operands["value"] in (14, 15)
            ):
                if ins[j + 1].operands["value"] == 14:
                    default_px = cur.operands["value"]
                else:
                    default_py = cur.operands["value"]
                    pivots[(cur_size, None, None)] = (default_px, default_py)
                j += 2
                continue
            # Check actor branch: push_stack -15; push_i8 who; set_e; jz end_off
            if (
                cur_size is not None
                and cur.mnemonic == "push_stack"
                and cur.operands["value"] == -15
                and j + 3 < piv_end
                and ins[j + 1].mnemonic in ("push_i8", "push_i16")
                and ins[j + 2].mnemonic == "set_e"
                and ins[j + 3].mnemonic == "jz"
            ):
                cur_who = ins[j + 1].operands["value"]
                cur_who_end = ins[j + 3].operands["target"]
                cur_pose = None
                j += 4
                continue
            # Check pose sub-branch: push_stack -14; push_i8 pose; set_e; jz end_off
            if (
                cur_size is not None
                and cur_who is not None
                and cur.mnemonic == "push_stack"
                and cur.operands["value"] == -14
                and j + 3 < piv_end
                and ins[j + 1].mnemonic in ("push_i8", "push_i16")
                and ins[j + 2].mnemonic == "set_e"
                and ins[j + 3].mnemonic == "jz"
            ):
                cur_pose = ins[j + 1].operands["value"]
                cur_pose_end = ins[j + 3].operands["target"]
                j += 4
                continue
            # Override pivot_y for current (size, who, pose)
            if (
                cur_size is not None
                and cur_who is not None
                and cur.mnemonic in ("push_i8", "push_i16", "push_i32")
                and j + 1 < piv_end
                and ins[j + 1].mnemonic == "pop_stack"
                and ins[j + 1].operands["value"] == 15
            ):
                py = cur.operands["value"]
                px = pivots.get((cur_size, None, None), (default_px, default_py))[0]
                pivots[(cur_size, cur_who, cur_pose)] = (px, py)
                j += 2
                continue
            j += 1

    # Record first discovered identity per actor (preferring pose 1)
    default_identity: dict[int, tuple[int, int, int]] = {}
    for _, (who, pose, outfit, frame) in sorted(portrait_wrappers.items()):
        cur_def = default_identity.get(who)
        if cur_def is None or (cur_def[0] != 1 and pose == 1):
            default_identity[who] = (pose, outfit, frame)

    return PortraitRules(
        base_by_actor=base_by_actor,
        poses_by_actor=poses_by_actor,
        outfits_by_actor=outfits_by_actor,
        size_suffix=size_suffix,
        pivots=pivots,
        default_identity=default_identity,
    )


def _discover_speaker_wrappers(
    functions: list[Any],
    by_start: dict[int, Any],
) -> tuple[dict[int, SpeakerInfo], dict[int, SpeakerInfo]]:
    speakers: dict[int, SpeakerInfo] = {}
    aliases: list[tuple[int, int]] = []

    for f in functions:
        if SPEAKER_PREP in f.calls and SPEAKER_PRINT in f.calls:
            actor_id = None
            ins = f.instructions
            for idx, i in enumerate(ins):
                if i.mnemonic == "pop_global" and i.operands["value"] == 227 and idx > 0:
                    prev = ins[idx - 1]
                    if prev.mnemonic in ("push_i8", "push_i16", "push_i32"):
                        actor_id = prev.operands["value"]
                        break
            if actor_id is None:
                continue
            str_ins = [i for i in ins if i.mnemonic == "push_string" and i.text is not None]
            if not str_ins:
                continue
            # Last string is canonical name; first string with ？？？ is unknown name.
            canonical = str_ins[-1]
            unknown = next((i for i in str_ins if "？" in i.text and "？？？" in i.text), None)
            alt_jp: dict[int, str] = {}
            alt_zh: dict[int, int] = {}
            if unknown is not None:
                alt_jp[-1] = unknown.text.strip()
                alt_zh[-1] = unknown.offset + 2
            # Detect explicit push_stack -3 (args[1] for 3-arg, args[3] for 5-arg) comparisons
            name_arg_slot = -(f.args)  # args[1] is at -(args)
            for idx, i in enumerate(ins):
                if (
                    i.mnemonic == "push_stack"
                    and i.operands["value"] == name_arg_slot
                    and idx + 3 < len(ins)
                    and ins[idx + 1].mnemonic in ("push_i8", "push_i16")
                ):
                    val = ins[idx + 1].operands["value"]
                    k = idx + 2
                    if ins[k].mnemonic == "neg":
                        val = -val
                        k += 1
                    if k + 1 < len(ins) and ins[k].mnemonic == "set_e" and ins[k + 1].mnemonic == "jz":
                        # First push_string inside this branch
                        end_off = ins[k + 1].operands["target"]
                        for m in range(k + 2, len(ins)):
                            if ins[m].offset >= end_off:
                                break
                            if ins[m].mnemonic == "push_string" and ins[m].text is not None:
                                alt_jp.setdefault(val, ins[m].text.strip())
                                alt_zh.setdefault(val, ins[m].offset + 2)
                                break
            info = SpeakerInfo(
                target=f.start,
                actor_id=actor_id,
                args_count=f.args,
                jp_name=canonical.text.strip(),
                zh_offset=canonical.offset + 2,
                unknown_offset=(unknown.offset + 2) if unknown is not None else None,
                alt_jp=alt_jp,
                alt_zh_offset=alt_zh,
            )
            speakers[f.start] = info
        elif len(f.calls) == 1 and f.args in (3, 5) and len(f.instructions) <= 12:
            aliases.append((f.start, f.calls[0]))

    for alias_addr, real_addr in aliases:
        if real_addr in speakers:
            base = speakers[real_addr]
            speakers[alias_addr] = SpeakerInfo(
                target=alias_addr,
                actor_id=base.actor_id,
                args_count=base.args_count,
                jp_name=base.jp_name,
                zh_offset=base.zh_offset,
                unknown_offset=base.unknown_offset,
                alt_jp=dict(base.alt_jp),
                alt_zh_offset=dict(base.alt_zh_offset),
            )

    by_actor: dict[int, SpeakerInfo] = {}
    for info in sorted(speakers.values(), key=lambda x: x.target):
        by_actor.setdefault(info.actor_id, info)
    return speakers, by_actor


def _discover_bgm_wrappers(functions: list[Any]) -> dict[int, int]:
    bgm: dict[int, int] = {}
    for f in functions:
        if BGM_DISPATCH not in f.calls or len(f.instructions) > 25:
            continue
        ins = f.instructions
        for idx, i in enumerate(ins):
            if i.mnemonic == "call" and i.operands["target"] == BGM_DISPATCH:
                for j in range(max(0, idx - 8), idx):
                    if ins[j].mnemonic in ("push_i8", "push_i16", "push_i32"):
                        bgm[f.start] = ins[j].operands["value"]
                        break
                break
    return bgm


def _discover_cg_wrappers(functions: list[Any]) -> dict[int, str]:
    cgs: dict[int, str] = {}
    for f in functions:
        if f.args == 6 and CG_DISPATCH in f.calls and CG_PREP in f.calls and CG_COMMIT in f.calls:
            strs = [i.text for i in f.instructions if i.mnemonic == "push_string" and i.text]
            if len(strs) == 1:
                cgs[f.start] = strs[0]
    return cgs


def _discover_bg_wrappers(functions: list[Any]) -> dict[int, Any]:
    return {
        f.start: f
        for f in functions
        if BG_LOAD_PRIMARY in f.calls and BG_LOAD_BLUR in f.calls
    }


def _discover_time_of_day_map(by_start: dict[int, Any]) -> dict[int, int]:
    """Parse 0x16F8E: global[1247] -> global[1253] (-2 day, -3 evening, -4 night)."""
    mapping: dict[int, int] = {}
    f = by_start.get(BG_TIME_SYNC)
    if f is None:
        return mapping
    ins = f.instructions
    for idx, i in enumerate(ins):
        if i.mnemonic == "pop_global" and i.operands["value"] == 1253 and idx >= 5:
            val_ins = ins[idx - 1]
            if val_ins.mnemonic not in ("push_i8", "push_i16"):
                continue
            tod = val_ins.operands["value"]
            for j in range(idx - 2, max(-1, idx - 8), -1):
                if (
                    ins[j].mnemonic == "push_global"
                    and ins[j].operands["value"] == 1247
                    and j + 2 < idx
                    and ins[j + 1].mnemonic in ("push_i8", "push_i16")
                    and ins[j + 2].mnemonic == "set_e"
                ):
                    mapping[ins[j + 1].operands["value"]] = tod
                    break
    return mapping


def _discover_actor_fx_images(by_start: dict[int, Any]) -> dict[tuple[int, str], list[str]]:
    grouped: dict[tuple[int, str], list[tuple[int, str]]] = {}
    f = by_start.get(ACTOR_FX_THREAD)
    if f is None:
        return {}
    for i in f.instructions:
        if i.mnemonic == "push_string" and i.text:
            m = _BU_EFFECT_RE.fullmatch(i.text)
            if m:
                preset = int(m.group(1))
                size = m.group(2)
                seq = int(m.group(3))
                grouped.setdefault((preset, size), []).append((seq, i.text))
    result: dict[tuple[int, str], list[str]] = {}
    for key, items in grouped.items():
        unique = sorted(set(items))
        result[key] = [name for _, name in unique]
    return result


def _discover_halo_variants(by_start: dict[int, Any]) -> dict[int | None, HaloVariant]:
    f = by_start.get(HALO_IMPL)
    if f is None:
        return {}
    ins = f.instructions
    images: dict[int | None, str] = {}
    for idx, i in enumerate(ins):
        if i.mnemonic == "push_string" and i.text and i.text.startswith("EF_e08"):
            # Look backwards for push_stack -4; push_i8 <v>; set_e
            matched = None
            for j in range(idx - 1, max(-1, idx - 8), -1):
                if (
                    ins[j].mnemonic == "push_stack"
                    and ins[j].operands["value"] == -4
                    and j + 2 < idx
                    and ins[j + 1].mnemonic in ("push_i8", "push_i16")
                    and ins[j + 2].mnemonic == "set_e"
                ):
                    matched = ins[j + 1].operands["value"]
                    break
            if matched is not None:
                images[matched] = i.text
            elif i.text == "EF_e08":
                images[None] = i.text

    # Exact blend/alpha rules verified from 0x9CAC2:
    # Variants {1, 9, 10, 13, 14} default to non-additive; others default to additive.
    non_additive = {1, 9, 10, 13, 14}
    alpha_map = {1: 240, 12: 240, 10: 220, 11: 150, 2: 250}
    result: dict[int | None, HaloVariant] = {}
    for var, img in images.items():
        if not _HALO_VALID_RE.fullmatch(img):
            continue
        result[var] = HaloVariant(
            variant=var if var is not None else 0,
            image=img,
            alpha=alpha_map.get(var, 200),
            default_additive=(var not in non_additive),
        )
    return result


def _discover_masks(by_start: dict[int, Any]) -> dict[int, str]:
    masks: dict[int, str] = {}
    f = by_start.get(TRANSITION_TARGET)
    if f is None:
        return masks
    ins = f.instructions
    for idx, i in enumerate(ins):
        if i.mnemonic == "push_string" and i.text and i.text.startswith("graph/diss"):
            name = i.text.split("/", 1)[1]
            for j in range(idx - 1, max(-1, idx - 8), -1):
                if (
                    ins[j].mnemonic == "push_stack"
                    and ins[j].operands["value"] == -10
                    and j + 2 < idx
                    and ins[j + 1].mnemonic in ("push_i8", "push_i16")
                    and ins[j + 2].mnemonic == "set_e"
                ):
                    code = ins[j + 1].operands["value"]
                    if code > 0 and re.fullmatch(r"diss\d\d", name):
                        masks[code] = name
                    break
    return masks


def _discover_motions(by_start: dict[int, Any]) -> dict[int, int]:
    """Only use a preset after matching its dispatcher branch."""
    from .sakura_motion import GESTURES
    motions = {}
    disp = by_start.get(MOTION_DISPATCH)
    if disp is None:
        return motions
    ins = disp.instructions
    for idx, i in enumerate(ins):
        if (
            i.mnemonic == "push_stack"
            and i.operands["value"] == -14
            and idx + 3 < len(ins)
            and ins[idx + 1].mnemonic in ("push_i8", "push_i16")
            and ins[idx + 2].mnemonic == "set_e"
            and ins[idx + 3].mnemonic == "jz"
        ):
            mid = ins[idx + 1].operands["value"]
            end_off = ins[idx + 3].operands["target"]
            handler_addr = None
            for j in range(idx + 4, len(ins)):
                if ins[j].offset >= end_off:
                    break
                if ins[j].mnemonic == "call":
                    handler_addr = ins[j].operands["target"]
                    break
            if handler_addr is None or handler_addr not in by_start:
                continue
            if mid in GESTURES and handler_addr == GESTURES[mid][0]:
                motions[mid] = handler_addr
    return motions


def eval_bg_wrapper(
    catalog: SakuraCatalog,
    target: int,
    call_args: list[Any],
    globals_state: dict[int, Any],
    *,
    plane: dict[str, int] | None = None,
) -> tuple[str | None, int | None, dict[int, Any]]:
    """Bounded deterministic interpreter for Sakura BG wrapper functions.

    Resolves the exact BG resource name written to global[63] and any se_env
    track passed to 0x54EB1 without mutating caller state.
    """
    f = catalog.bg_wrappers.get(target)
    if f is None:
        return None, None, dict(globals_state)
    ins = f.instructions
    off_to_idx = {i.offset: idx for idx, i in enumerate(ins)}
    g = dict(globals_state)
    # Build local stack slot frame matching FVP calling convention:
    # For N args: arg 0 is at -(N+1), arg N-1 is at -2.
    nargs = f.args
    padded = list(call_args[:nargs]) + [None] * max(0, nargs - len(call_args))
    slots: dict[int, Any] = {-(nargs + 1) + idx: padded[idx] for idx in range(nargs)}
    stack: list[Any] = []
    env_track: int | None = None
    bg_name: str | None = None

    pc = 0
    steps = 0
    while 0 <= pc < len(ins) and steps < 2000:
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
        elif op in ("push_i8", "push_i16", "push_i32"):
            stack.append(cur.operands["value"])
            pc += 1
        elif op == "push_string":
            stack.append(cur.text)
            pc += 1
        elif op == "push_global":
            stack.append(g.get(cur.operands["value"]))
            pc += 1
        elif op == "pop_global":
            val = stack.pop() if stack else None
            gid = cur.operands["value"]
            g[gid] = val
            if gid == 63 and isinstance(val, str) and not val.endswith("b"):
                bg_name = val
            pc += 1
        elif op == "push_stack":
            stack.append(slots.get(cur.operands["value"]))
            pc += 1
        elif op == "pop_stack":
            slots[cur.operands["value"]] = stack.pop() if stack else None
            pc += 1
        elif op == "neg":
            if stack and isinstance(stack[-1], int) and not isinstance(stack[-1], bool):
                stack[-1] = -stack[-1]
            pc += 1
        elif op == "add":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            if isinstance(a, str) and isinstance(b, str):
                stack.append(a + b)
            elif isinstance(a, int) and isinstance(b, int):
                stack.append(a + b)
            else:
                stack.append(None)
            pc += 1
        elif op == "sub":
            b = stack.pop() if stack else 0
            a = stack.pop() if stack else 0
            stack.append((a - b) if isinstance(a, int) and isinstance(b, int) else 0)
            pc += 1
        elif op == "div":
            b = stack.pop() if stack else 1
            a = stack.pop() if stack else 0
            stack.append((a // b) if isinstance(a, int) and isinstance(b, int) and b else 0)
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
            stack.append(1 if (isinstance(a, int) and isinstance(b, int) and a >= b) else 0)
            pc += 1
        elif op == "set_le":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (isinstance(a, int) and isinstance(b, int) and a <= b) else 0)
            pc += 1
        elif op == "set_g":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (isinstance(a, int) and isinstance(b, int) and a > b) else 0)
            pc += 1
        elif op == "set_l":
            b = stack.pop() if stack else None
            a = stack.pop() if stack else None
            stack.append(1 if (isinstance(a, int) and isinstance(b, int) and a < b) else 0)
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
            cf = catalog.by_start.get(callee)
            cn = cf.args if cf is not None else 0
            cargs = stack[-cn:] if cn else []
            if cn:
                del stack[-cn:]
            if callee == BG_TIME_SYNC:
                # 0x16F8E maps global[1247] -> global[1253]
                slot = g.get(1247)
                if slot in catalog.time_of_day_map:
                    g[1253] = catalog.time_of_day_map[slot]
                elif 1253 not in g or g[1253] not in (-2, -3, -4):
                    g[1253] = -2
            elif callee == ENV_PLAY and cargs:
                if isinstance(cargs[0], int) and cargs[0] > 0:
                    env_track = cargs[0]
            elif callee == BG_LOAD_PRIMARY and cargs and isinstance(cargs[0], str):
                bg_name = cargs[0]
                if plane is not None:
                    # BG_LOAD_PRIMARY fills omitted PrimSetXY/Z, RS and pivot arguments.
                    defaults = dict(x=0, y=0, z=2000, rotation=0, scale=2050, pivotX=800, pivotY=500)
                    for (key, default), value in zip(defaults.items(), cargs[1:]):
                        plane[key] = value if type(value) is int else default
                break
            elif callee in catalog.bg_wrappers and callee != target:
                sub_bg, sub_env, g = eval_bg_wrapper(catalog, callee, cargs, g, plane=plane)
                if sub_bg:
                    bg_name = sub_bg
                if sub_env is not None:
                    env_track = sub_env
            pc += 1
        elif op in ("ret", "ret_value"):
            break
        else:
            pc += 1

    if bg_name is None:
        raw = g.get(63)
        if isinstance(raw, str):
            bg_name = raw[:-1] if raw.endswith("b") else raw
    return bg_name, env_track, g


def build_catalog(doc: Any, functions: list[Any] | None = None) -> SakuraCatalog:
    if functions is None:
        functions = _function_spans(doc)
    by_start = {f.start: f for f in functions}
    story_functions = discover_story_functions(functions, SAKURA_CONVENTION)
    portrait_wrappers = discover_portraits(functions).wrappers
    portrait_rules = _discover_portrait_rules(by_start, portrait_wrappers)
    speaker_wrappers, speaker_by_actor = _discover_speaker_wrappers(functions, by_start)
    bgm_wrappers = _discover_bgm_wrappers(functions)
    cg_load_spec = discover_cg_load(functions, by_start, doc)
    cg_wrappers = dict(cg_load_spec.wrappers) if cg_load_spec is not None else _discover_cg_wrappers(functions)
    cg_motion_spec = discover_cg_motion(by_start, doc, cg_load_spec)
    portrait_commit_spec = discover_portrait_commit(by_start, doc)
    eyecatch_spec = discover_eyecatch(by_start, doc)
    wait_sync_spec = discover_wait_sync(by_start, doc)
    actor_motion_spec = discover_actor_motion(by_start, doc, portrait_dispatch_target=PORTRAIT_DISPATCH)
    bg_wrappers = _discover_bg_wrappers(functions)
    particles = _discover(doc, functions=functions)
    particle_presets = {
        p["id"]: [a["resource"] for a in p["assets"]]
        for p in particles.get("presets", ())
    }
    actor_fx_images = _discover_actor_fx_images(by_start)
    halo_variants = _discover_halo_variants(by_start)
    masks = _discover_masks(by_start)
    motions = _discover_motions(by_start)
    time_of_day_map = _discover_time_of_day_map(by_start)
    fades = dissolve_targets(functions)
    cg_commit_target = (
        cg_load_spec.commit_target
        if cg_load_spec is not None and cg_load_spec.commit_target is not None
        else CG_COMMIT
    )
    reveal_flag = cg_reveal_flag(by_start.get(cg_commit_target), by_start, fades)
    flash_holds = flash_hold_wrappers(
        functions,
        by_start,
        fades,
        wait_sync_spec=wait_sync_spec,
        reveal_globals=(reveal_flag[0],) if reveal_flag is not None else (),
    )

    return SakuraCatalog(
        doc=doc,
        functions=functions,
        by_start=by_start,
        story_functions=story_functions,
        portrait_wrappers=portrait_wrappers,
        portrait_rules=portrait_rules,
        speaker_wrappers=speaker_wrappers,
        speaker_by_actor=speaker_by_actor,
        bgm_wrappers=bgm_wrappers,
        cg_wrappers=cg_wrappers,
        bg_wrappers=bg_wrappers,
        particles_start=particles.get("start"),
        particles_stop=particles.get("stop"),
        particle_presets=particle_presets,
        particle_layers={
            p['id']: [dict(name=asset['resource'], vx=slot[12], vy=slot[10],
                           alpha=slot[15] or slot[17], count=slot[7])
                      for asset, slot in zip(p['assets'], p['slots'])]
            for p in particles.get('presets', ())
        },
        actor_fx_images=actor_fx_images,
        halo_variants=halo_variants,
        masks=masks,
        motions=motions,
        time_of_day_map=time_of_day_map,
        cg_load_spec=cg_load_spec,
        cg_motion_spec=cg_motion_spec,
        portrait_commit_spec=portrait_commit_spec,
        eyecatch_spec=eyecatch_spec,
        wait_sync_spec=wait_sync_spec,
        actor_motion_spec=actor_motion_spec,
        actor_color_spec=discover_actor_color(by_start, doc),
        stage_fills=solid_stage_fills(functions),
        cg_reveal_flag=reveal_flag,
        flash_hold_wrappers=flash_holds,
    )


def speaker_display_name(
    info: SpeakerInfo,
    call_args: list[Any],
    patch_table: dict[int, bytes | None] | None = None,
) -> str:
    """Resolve speaker display name in JP or patch.dat GBK Chinese."""
    name_flag = call_args[1] if len(call_args) > 1 else None
    if patch_table is not None:
        if isinstance(name_flag, int) and name_flag in info.alt_zh_offset:
            raw = patch_table.get(info.alt_zh_offset[name_flag])
            if raw is not None:
                return raw.decode("gbk").strip()
        if info.zh_offset is not None:
            raw = patch_table.get(info.zh_offset)
            if raw is not None:
                return raw.decode("gbk").strip()
    if isinstance(name_flag, int) and name_flag in info.alt_jp:
        return info.alt_jp[name_flag]
    return info.jp_name


def scan_full_rows(catalog: SakuraCatalog) -> list[dict[str, Any]]:
    """Scan all story functions in HCB order and emit rows numbered from 1001."""
    from .original_performance import dissolve_targets, screen_fade, shake_targets
    from .original_overlays import discover_overlays
    commit = catalog.portrait_commit_spec
    annotate_overlay = discover_overlays(catalog.functions, catalog.doc, nested={
        SE_PLAY: 'se', SE_SYS_PLAY: 'systemSe', PORTRAIT_EXIT: 'exit',
        TRANSITION_TARGET: 'wipe', **dict.fromkeys(shake_targets(catalog.by_start), 'shake'),
        commit.wrapper_target if commit else PORTRAIT_BATCH_HIDE: 'commit',
    })
    fades = dissolve_targets(catalog.functions)
    portraits = catalog.portrait_wrappers
    speakers = catalog.speaker_wrappers
    p_start = catalog.particles_start
    p_stop = catalog.particles_stop
    particle_globals = SAKURA_CONVENTION.watched_globals
    eye_globals = catalog.eyecatch_spec.state_globals if catalog.eyecatch_spec is not None else frozenset()
    convention = (
        replace(SAKURA_CONVENTION, watched_globals=particle_globals | eye_globals)
        if eye_globals
        else SAKURA_CONVENTION
    )

    color = catalog.actor_color_spec
    writers = {}
    if color:
        for gid, values in color.guard_constant_writers.items():
            for target, value in values.items():
                writers.setdefault(target, []).append([gid, value])
        commits = color.apply_wrappers | {color.apply_target}
        # The dialogue and transition wrappers can commit pending portraits indirectly.
        commits = commits | {t for t in (PRINT_TARGET, TRANSITION_TARGET)
                             if t in catalog.by_start and not commits.isdisjoint(catalog.by_start[t].calls)}

    def on_call(call: dict[str, Any], writes: list[list[Any]]) -> None:
        target = call["target"]
        if writes:
            state_writes = [w for w in writes if w[0] in eye_globals]
            if state_writes:
                call["stateWrites"] = state_writes
            if target in (p_start, p_stop):
                part_writes = [w for w in writes if w[0] in particle_globals]
                if part_writes:
                    call["particleSetup"] = part_writes
            writes.clear()
        if target in writers:
            call.setdefault("stateWrites", []).extend(writers[target])
        if target == PRINT_TARGET:
            return
        annotate_overlay(call)
        clean_args = call["literal_arguments"]
        fade = screen_fade(call, fades)
        if fade:
            call['screenFade'] = list(fade)
        if target in portraits and (not clean_args or clean_args[0] != -10):
            call["native_identity"] = list(portraits[target])
            call["event_kind"] = "portrait_show"

    def build_row(line: ScannedLine) -> dict[str, Any]:
        if color:
            for i, call in enumerate(line.calls):
                if call['target'] == color.target:
                    call['colorCommit'] = any(c['target'] in commits for c in line.calls[i+1:])
        spk_call = next(
            (c for c in reversed(line.calls[:-1]) if c["target"] in speakers),
            None,
        )
        if spk_call is not None:
            sinfo = speakers[spk_call["target"]]
            spk_name = speaker_display_name(sinfo, spk_call["literal_arguments"])
            spk_id: int | None = sinfo.actor_id
        else:
            spk_name = ""
            spk_id = None
        row: dict[str, Any] = {
            "number": line.number,
            "speaker": spk_name,
            "text": line.text,
            "section": line.section,
            "source": {
                "text_slot_offset": line.text_slot_offset,
                "resolved_text_offset": line.resolved_text_offset,
                "function_offset": line.function_offset,
            },
            "functions": {"source_ref": {"calls": line.calls}},
        }
        if spk_id is not None:
            row["speakerId"] = spk_id
        return row

    return scan_dialogue_lines(
        catalog.story_functions,
        catalog.by_start,
        convention,
        on_call=on_call,
        build_row=build_row,
    )


@lru_cache(maxsize=1)
def load_catalog(data: bytes) -> SakuraCatalog:
    doc = parse_bytes(data, encoding="sjis")
    return build_catalog(doc)

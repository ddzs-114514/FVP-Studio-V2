"""Read-only import of one bounded, source-verified Hoshimemo scene.

The existing :mod:`fvp_studio.original_import` module owns the verified first
1--60 lines.  This module deliberately keeps that importer untouched and adds
a second dispatch range (158--210) and the desktop timeline extension through line 362.

This is a source evidence reader, not an HCB interpreter.  It reads literal
arguments at the selected call sites, follows only the already verified active
string trampoline helper, and records unknown effects without fabricating a
runtime result.  Portrait asset names come from the native portrait resource
table in ``function_4477_`` and are checked by the caller's read-only asset
resolver.  Background names are the literal candidates in the called native
background function; because that function branches on runtime state, the
materialised name is explicitly marked as a static source candidate.
"""
from __future__ import annotations

import copy
import hashlib
import math
import re
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path
from typing import Any

from .hcb import parse_bytes
from .original_import import (
    CHINESE_SHA256,
    CLEAN_SHA256,
    MAX_HCB_BYTES,
    SUPPORTED,
    OriginalImportError,
    attach_original_materials,
    extract_original_opening,
    original_asset_record,
    read_active_string,
)
from .hoshimemo_stage_geometry import (
    EDITOR_HEIGHT, EDITOR_WIDTH, LOGICAL_X_SCALE, LOGICAL_Y_SCALE,
    NATIVE_WIDTH, _native_pivot,
)


SCHEMA = "fvp-studio-v2.original-import.v1"

# The addresses below are limited to the two fingerprinted Hoshimemo HD HCBs.
SCENE_FUNCTION_START = 0x9A45B
SCENE_START_LINE = 158
SCENE_END_LINE = 210
SCENE_START_OFFSET = 0x9CEDC
SCENE_END_OFFSET = 0x9E1F5
SCENE_START_PRINT = 0x9CF99
SCENE_END_PRINT = 0x9E1F0
# Desktop timeline reads through the lookout flashback. Older patch tools
# still use their separately verified 158–210 transaction boundary.
TIMELINE_END_LINE = 362
TIMELINE_END_PRINT = 0xA0567
# The living-room sequence starts at a fresh clear, after a separate story interval.
REACTION_START, REACTION_END = 470, 488
REACTION_OFFSET, REACTION_PRINT = 0xA2283, 0xA28FD

REGISTER_TEXT = 0x4F429
PRINT_TEXT = 0x50345
PORTRAIT_TARGET = 0x5BA7A       # function_4477_
CLEAR_PORTRAIT_TARGET = 0x61E29  # function_4479_
APPLY_PORTRAIT_TARGET = 0x61E37  # function_4480_
COMMIT_PORTRAIT_TARGET = 0x620E6  # function_4483_
BUBBLE_TARGET = 0x68451         # function_4496_, one-shot global889
V3D_SET_TARGET = 0x5465A        # function_4411_
V3D_MOTION_TARGET = 0x546DA     # function_4412_
CAMERA_PREPARE_TARGET = 0x37CF5 # function_4216_

# These are the two speaker wrappers actually used by this bounded interval.
# Their first literal global values and the character resource table identify
# the actors; their call arguments retain the original voice ids.
SPEAKER_WRAPPERS = {
    0x494: {"native_actor": 6, "speaker_id": "native-actor-6"},
    0x2ED: {"native_actor": 4, "speaker_id": "native-actor-4"},
    0x11F: {"native_actor": 2, "speaker_id": "native-actor-2"},
}

# In both fingerprinted SPEAK wrappers, stack -3 is the second call argument:
# -1 selects the anonymous branch, -2 an alias, otherwise the named branch.
# Read the active HCB's visible string (including translation trampolines),
# never the adjacent internal name or the portrait resource identity.
_SPEAKER_NAME_SLOTS = {
    0x494: {"anonymous": 0x4D8, "named": 0x4FA},
    0x614: {"anonymous": 0x658, "alias": 0x683, "named": 0x69D},
    0x2ED: {"anonymous": 0x331, "alias": 0x360, "named": 0x37A},
    0x11F: {"anonymous": 0x163, "alias": 0x192, "named": 0x1AC},
}

_ACTOR_NAMES = {2: "明日歩", 4: "こさめ", 6: "千波", 8: "夢"}
_ACTOR_STATE_SUFFIX = {
    (2, 1): "基",
    (2, 2): "喜",
    (4, 1): "基",
    (4, 3): "悲",
    (6, 1): "基", (6, 2): "喜",
    (8, 10): "幼少",
}
_ACTOR_OUTFIT_SUFFIX = {
    (2, 1): "夏制服",
    (4, 1): "夏制服",
    (6, 3): "夏私服",
    (8, 9): "",
}
_FORM_SUFFIX = {0: "L", 1: ""}
_BUBBLE_SUFFIX = {0: "", 1: "_吹出L", 2: "_吹出R"}
# 4477: 0x60A33..0x60AA6, not inferred from Studio position labels.
_POSITION_X = {0: 250, 1: 0, 2: -250}
# Each of these four wrappers unconditionally calls 926(nil,nil), whose
# 0x1AF22 invokes 4482(0). Its normal fresh-story branch commits via 4483.
_BACKGROUND_CLEAR_CALLS = {0xD424: 0xD446, 0xEF61: 0xEF83, 0x19851: 0x1985B,
                           0x14946: 0x14968, 0x14EC1: 0x14EE3,
                           0x1433B: 0x1435D, 0x19E4C: 0x19E56}
_BACKGROUND_RE = re.compile(r"^BG\d{3}_\d{3}b?$")
_LITERAL_PUSHES = {"push_i8", "push_i16", "push_i32", "push_f32"}


class OriginalSceneImportError(OriginalImportError):
    """A bounded scene or dispatch request failed closed."""


def _number(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise OriginalSceneImportError(f"{label}必须是整数")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise OriginalSceneImportError(f"{label}必须是整数") from exc
    return result


def scene_line_range(start: Any = SCENE_START_LINE,
                     end: Any = SCENE_END_LINE, *, timeline=False) -> tuple[int, int]:
    limit = TIMELINE_END_LINE if timeline else SCENE_END_LINE

    first = _number(start, "场景起始句")
    last = _number(end, "场景结束句")
    if timeline and REACTION_START <= first <= last <= REACTION_END:
        return first, last
    if first < SCENE_START_LINE or last > limit or first > last:
        raise OriginalSceneImportError(
            f"请选择第 {SCENE_START_LINE}～{limit} 句之间的连续原文"
        )
    return first, last


def _validated_source(game_root: str | Path,
                      hcb_path: str | Path | None,
                      expected_hcb_sha256: str) -> tuple[Path, Path, bytes, bytes, str]:
    root = Path(game_root).resolve(strict=True)
    if not root.is_dir():
        raise OriginalSceneImportError("请选择游戏目录")
    source = Path(hcb_path) if hcb_path else root / ".Hoshimemo_HD.hcb"
    if not source.is_absolute():
        source = root / source
    source = source.resolve(strict=True)
    if source.parent != root or source.name not in {".Hoshimemo_HD.hcb", "Hoshimemo_HD.hcb"}:
        raise OriginalSceneImportError("此版本仅支持所选原作目录内已验证的 HCB")
    companion = (root / "Hoshimemo_HD.hcb").resolve(strict=True)
    if companion.parent != root:
        raise OriginalSceneImportError("原作控制流伴随文件不能指向其他目录")
    for path in (source, companion):
        if not path.is_file() or not 1 <= path.stat().st_size <= MAX_HCB_BYTES:
            raise OriginalSceneImportError("HCB 文件不存在或超过读取上限")
    active = source.read_bytes()
    clean = companion.read_bytes()
    active_sha = hashlib.sha256(active).hexdigest()
    if active_sha not in SUPPORTED or hashlib.sha256(clean).hexdigest() != CLEAN_SHA256:
        raise OriginalSceneImportError(
            "尚未验证此 HCB 版本的第二场景入口；不会套用其他版本地址"
        )
    if expected_hcb_sha256 and expected_hcb_sha256 != active_sha:
        raise OriginalSceneImportError("源 HCB 已变化，请重新读取并审查")
    return root, source, active, clean, active_sha


def _function_instructions(document, target: int):
    """Return one source function using init_stack boundaries only."""

    instructions = document.instructions
    start_index = bisect_left(instructions, target, key=lambda item: item.offset)
    if (start_index == len(instructions) or instructions[start_index].offset != target
            or instructions[start_index].mnemonic != "init_stack"):
        return ()
    end_index = next(
        (index for index in range(start_index + 1, len(instructions))
         if instructions[index].mnemonic == "init_stack"),
        len(instructions),
    )
    return tuple(instructions[start_index:end_index])


def _discover_portrait_wrappers(document) -> dict[int, tuple[int, int, int, int]]:
    """Discover exact 4-constant + 9-forwarding wrappers for function_4477_."""

    instructions = document.instructions
    wrappers: dict[int, tuple[int, int, int, int]] = {}
    for index, instruction in enumerate(instructions):
        if instruction.mnemonic != "init_stack" or instruction.operands.get("args") != 9:
            continue
        cursor = index + 1
        constants: list[int] = []
        for _ in range(4):
            if cursor >= len(instructions) or instructions[cursor].mnemonic not in _LITERAL_PUSHES:
                constants = []
                break
            value = instructions[cursor].operands.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                constants = []
                break
            constants.append(int(value))
            cursor += 1
        if len(constants) != 4:
            continue
        if cursor + 10 >= len(instructions):
            continue
        if any(
            instructions[cursor + offset].mnemonic != "push_stack"
            or instructions[cursor + offset].operands.get("value") != -10 + offset
            for offset in range(9)
        ):
            continue
        call = instructions[cursor + 9]
        ret = instructions[cursor + 10]
        if call.mnemonic != "call" or call.operands.get("target") != PORTRAIT_TARGET:
            continue
        if ret.mnemonic != "ret":
            continue
        wrapper_target = instruction.offset
        identity = tuple(constants)
        old = wrappers.get(wrapper_target)
        if old is not None and old != identity:
            raise OriginalSceneImportError(
                f"立绘包装目标 0x{wrapper_target:X} 出现互相矛盾的原作四元组"
            )
        wrappers[wrapper_target] = identity
    return wrappers


def _background_profile(document, target: int) -> dict[str, Any] | None:
    """Read literal BG candidates from one called source function."""

    function = _function_instructions(document, target)
    if not function:
        return None
    candidates: list[str] = []
    for instruction in function:
        if instruction.mnemonic != "push_string" or not instruction.text:
            continue
        if _BACKGROUND_RE.fullmatch(instruction.text) and instruction.text not in candidates:
            candidates.append(instruction.text)
    if not candidates:
        return None
    selected = next((name for name in candidates if name.endswith("_000")), candidates[0])
    return {
        "wrapper": target,
        "candidates": candidates,
        "static_default": selected,
        "selection": "source-function-candidate-not-runtime-selected",
        "runtime_verified": False,
    }


def _verify_portrait_table(document, identities: set[tuple[int, int, int, int]]) -> None:
    """Check actor-specific branches, not a bag of unrelated resource names."""

    function = _function_instructions(document, PORTRAIT_TARGET)
    by_offset = {instruction.offset: instruction for instruction in document.instructions}
    names = {
        0x5BEAF: "graph_bs/CHR_明日歩", 0x5BED3: "_基", 0x5BEED: "_喜",
        0x5C8A7: "graph_bs/CHR_こさめ", 0x5C8CB: "_基", 0x5C8E5: "_悲",
        0x5BFED: "_夏制服_吹出L", 0x5C9D9: "_夏制服_吹出R",
    }
    names.update({0x5D1E5: "graph_bs/CHR_千波", 0x5D207: "_基", 0x5D221: "_喜", 0x5D28C: "_夏私服"})
    names.update({0x5DBB7: "graph_bs/CHR_夢", 0x5DC0B: "_幼少"})
    for offset, expected in names.items():
        instruction = by_offset.get(offset)
        if (instruction is None or instruction.mnemonic != "push_string"
                or instruction.text != expected):
            raise OriginalSceneImportError(f"角色资源分支 0x{offset:X} 与已验证源码不符")
    checks = {
        0x5BDF4: ("push_i8", "value", 2), 0x5C7EC: ("push_i8", "value", 4),
        0x68460: ("pop_global", "value", 889), 0x68474: ("pop_global", "value", 889),
        0x6194F: ("pop_global", "value", 889),
        0x4F226: ("call", "target", COMMIT_PORTRAIT_TARGET),
        0x4F299: ("call", "target", COMMIT_PORTRAIT_TARGET),
        0x4F434: ("call", "target", 0x4F268),
        0x60A51: ("push_i16", "value", 250),
        0x60AA0: ("push_i16", "value", 250),
        0x60D61: ("push_i16", "value", 340),
        0x61189: ("call", "target", 0x4B0A3),
        0x54829: ("call", "target", 0x4B451),
        0x1AF22: ("call", "target", 0x61E53),
        0x620BF: ("call", "target", COMMIT_PORTRAIT_TARGET),
        **{offset: ("call", "target", 0x1AEFA)
           for offset in _BACKGROUND_CLEAR_CALLS.values()},
    }
    for offset, (mnemonic, field, value) in checks.items():
        instruction = by_offset.get(offset)
        if (instruction is None or instruction.mnemonic != mnemonic
                or instruction.operands.get(field) != value):
            raise OriginalSceneImportError(f"场景静态语义证据 0x{offset:X} 不匹配")
    # The fingerprinted fresh-story source never assigns the 4482 clear
    # suppression global. Do not treat a saved/runtime-injected value as known.
    if any(i.mnemonic == "pop_global" and i.operands.get("value") == 235
           for i in document.instructions):
        raise OriginalSceneImportError("背景清场保护 global235 存在未建模写入")
    for actor, state, outfit, _expression in identities:
        _portrait_components((actor, state, outfit, 0))


def _portrait_components(identity: tuple[int, int, int, int], bubble: int = 0) -> dict[str, Any]:
    actor, state, outfit, expression = identity
    character = _ACTOR_NAMES.get(actor)
    state_suffix = _ACTOR_STATE_SUFFIX.get((actor, state))
    outfit_suffix = _ACTOR_OUTFIT_SUFFIX.get((actor, outfit))
    if (character is None or state_suffix is None or outfit_suffix is None
            or isinstance(bubble, bool) or bubble not in _BUBBLE_SUFFIX):
        raise OriginalSceneImportError(
            f"未验证的原作立绘四元组 {list(identity)}；不会拼接猜测素材名"
        )
    if isinstance(expression, bool) or not isinstance(expression, int) or expression < 0:
        raise OriginalSceneImportError("原作表情索引不是已验证的非负整数")
    return {
        "native_actor": actor,
        "character": character,
        "state": state,
        "state_suffix": state_suffix,
        "outfit": outfit,
        "outfit_suffix": outfit_suffix,
        "bubble_mode": bubble,
        "effective_outfit": outfit + bubble * 10,
        "expression_frame": expression,
        "base_resource": f"CHR_{character}_{state_suffix}" + (f"_{outfit_suffix}" if outfit_suffix else "") + _BUBBLE_SUFFIX[bubble],
        "table_function": f"0x{PORTRAIT_TARGET:X}",
        "evidence": "function_4477_native-resource-string-table",
    }


_ATOMIC_ARGUMENTS = frozenset((int, str, float, bool, bytes, type(None)))


def _copy_arguments(arguments):
    # Same result as copy.deepcopy: immutable atoms are shared either way, and
    # containers still go through deepcopy with one memo so aliasing is preserved.
    # This runs for every source call (~100k on a cold read), where generic
    # deepcopy dispatch dominated.
    if type(arguments) is not list:
        return copy.deepcopy(arguments)
    memo: dict[int, Any] = {}
    atomic = _ATOMIC_ARGUMENTS
    return [a if type(a) in atomic else copy.deepcopy(a, memo) for a in arguments]


def _source_call(instruction, arguments: list[Any]) -> dict[str, Any]:
    return _owned_source_call(instruction, _copy_arguments(arguments))


def _owned_source_call(instruction, arguments: list[Any]) -> dict[str, Any]:
    """Build a source call that takes ownership of ``arguments``.

    The caller must pass a list it created for this call alone, whose elements
    are immutable atoms or containers created for this call alone; otherwise
    use ``_source_call``, which isolates the arguments first.
    """
    return {
        "offset": instruction.offset,
        "target": instruction.operands["target"],
        "literal_arguments": arguments,
        "raw_hex": instruction.raw.hex(" "),
        "evidence_grade": "A",
    }


def _annotate_call(call: dict[str, Any], portrait_wrappers: dict[int, tuple[int, int, int, int]],
                   background_profiles: dict[int, dict[str, Any] | None]) -> None:
    target = call["target"]
    args = call["literal_arguments"]
    if target == BUBBLE_TARGET:
        if len(args) != 1 or type(args[0]) is not int or args[0] not in _BUBBLE_SUFFIX:
            raise OriginalSceneImportError("未闭合的 68451 吹出分支")
        call.update(event_kind="portrait_bubble", bubble_mode=args[0],
                    semantic_status="verified-global889-resource-branch")
        return
    if target in portrait_wrappers:
        call.update({
            "event_kind": "portrait_show",
            "native_identity": list(portrait_wrappers[target]),
            "wrapper_target": target,
            "semantic_status": "verified-wrapper-literal",
        })
        return
    if target == CLEAR_PORTRAIT_TARGET:
        if len(args) != 2 or not isinstance(args[0], int) or isinstance(args[0], bool):
            call.update({"event_kind": "portrait_hide", "semantic_status": "unresolved-arguments"})
        else:
            call.update({
                "event_kind": "portrait_hide",
                "native_actor": args[0],
                "mode": args[1],
                "semantic_status": "verified-pending-hide-registration",
            })
        return
    if target == APPLY_PORTRAIT_TARGET or target == REGISTER_TEXT:
        call.update({
            "event_kind": "portrait_apply",
            "semantic_status": "verified-apply-target",
            "commit_kind": "explicit" if target == APPLY_PORTRAIT_TARGET else "dialogue-registration",
            "commit_chain": ([target, COMMIT_PORTRAIT_TARGET] if target == APPLY_PORTRAIT_TARGET
                             else [target, 0x4F268, COMMIT_PORTRAIT_TARGET]),
        })
        return
    if call.get("event_kind") == "speaker":
        call["commit_kind"] = "speaker-registration"
        call["commit_chain"] = [target, 0x4F1F3, COMMIT_PORTRAIT_TARGET]
        return
    if target == V3D_MOTION_TARGET:
        endpoint = args[:3] if len(args) >= 3 else []
        complete = len(endpoint) == 3 and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in endpoint
        )
        call.update({
            "event_kind": "v3d_move",
            "static_endpoint": endpoint if complete else None,
            "duration": args[3] if len(args) > 3 else None,
            "semantic_status": "verified-v3d-target" if complete else "unresolved-endpoint",
        })
        return
    if target == V3D_SET_TARGET:
        endpoint = args[:3] if len(args) >= 3 else []
        complete = len(endpoint) == 3 and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in endpoint
        )
        call.update({
            "event_kind": "v3d_set",
            "static_endpoint": endpoint if complete else None,
            "semantic_status": "verified-v3d-set" if complete else "unresolved-endpoint",
        })
        return
    if target == CAMERA_PREPARE_TARGET:
        call.update({"event_kind": "camera_prepare", "semantic_status": "verified-scene-preparation-target"})
        return
    if target in background_profiles and background_profiles[target] is not None:
        profile = background_profiles[target]
        if target == 0x1433B and args[7] == -1:
            profile = dict(profile, static_default="BG033_021", selection="lookout-flashback-0x1438A")
        elif target == 0x19851 and call["offset"] == 0xA0112:
            # Time 13 sets global910=-4. Weather 0 selects the night variant.
            profile = dict(profile, static_default="BG061_020", selection="night-0x19B95")
        elif target == 0x19E4C and args == [None] * 8:
            # The story sets month/day to 7/4 at 0x9A46E. 0x9A4C0 only changes time.
            profile = dict(profile, static_default="BG063_020", selection="july-4-0x19EBF")
        call.update({
            "event_kind": "background",
            "background_candidates": list(profile["candidates"]),
            "background_static_default": profile["static_default"],
            "background_selection": profile["selection"],
            "semantic_status": "verified-background-function-with-conditional-resource",
        })


def _speaker_name(active: bytes, target: int, selector: int | None, encoding: str) -> dict:
    """Resolve a visible name after the caller's exact HCB fingerprint gate."""

    if target not in _SPEAKER_NAME_SLOTS or (
        selector is not None and (isinstance(selector, bool) or not isinstance(selector, int))
    ):
        raise OriginalSceneImportError("说话人称呼选择参数超出已验证边界")
    branch = "anonymous" if selector == -1 else "alias" if selector == -2 else "named"
    slot = _SPEAKER_NAME_SLOTS[target][branch]
    name, resolved = read_active_string(active, slot, encoding)
    return {
        "speaker": name.strip(),
        "speaker_name_selector": selector,
        "speaker_name_branch": branch,
        "speaker_name_slot": slot,
        "resolved_speaker_name_offset": resolved,
    }


@lru_cache(maxsize=4)
def _extract_scene(active: bytes, clean: bytes, *, timeline=False, reaction=False) -> tuple[dict, ...]:
    limit = REACTION_END if reaction else TIMELINE_END_LINE if timeline else SCENE_END_LINE
    base = REACTION_START - 1 if reaction else 0

    active_sha = hashlib.sha256(active).hexdigest()
    if active_sha not in SUPPORTED or hashlib.sha256(clean).hexdigest() != CLEAN_SHA256:
        raise OriginalSceneImportError("原作第二场景未通过 HCB 指纹门禁")
    document = parse_bytes(clean, encoding="sjis")
    function = _function_instructions(document, SCENE_FUNCTION_START)
    if not function or function[0].offset != SCENE_FUNCTION_START:
        raise OriginalSceneImportError("第二场景原作入口不是已验证的主故事函数")
    if function[0].mnemonic != "init_stack":
        raise OriginalSceneImportError("第二场景原作入口 init_stack 校验失败")
    portrait_wrappers = _discover_portrait_wrappers(document)
    background_profiles: dict[int, dict[str, Any] | None] = {}
    rows: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    pushes: list[Any] = []
    latest_text: tuple[str, int, int] | None = None
    registration: int | None = None
    speaker: dict[str, Any] | None = None
    source_start = REACTION_OFFSET if reaction else SCENE_FUNCTION_START
    if reaction:
        function = [i for i in function if i.offset >= source_start]
    encoding = SUPPORTED[active_sha]

    for instruction in function:
        op = instruction.mnemonic
        fields = instruction.operands
        if op == "push_string":
            text, resolved = read_active_string(active, instruction.offset, encoding)
            latest_text = (text, instruction.offset, resolved)
            pushes.append({"text_slot_offset": instruction.offset})
        elif op in _LITERAL_PUSHES:
            pushes.append(fields["value"])
        elif op == "push_nil":
            pushes.append(None)
        elif op == "push_true":
            pushes.append(True)
        elif op == "neg" and pushes and isinstance(pushes[-1], (int, float)):
            pushes[-1] = -pushes[-1]
        elif op == "call":
            end = instruction.offset + instruction.size
            if not 0 <= instruction.offset < len(active) or active[instruction.offset:end] != instruction.raw:
                raise OriginalSceneImportError(
                    f"原作第二场景调用点 0x{instruction.offset:X} 与 clean 控制流不一致"
                )
            call = _source_call(instruction, pushes)
            target = fields["target"]
            dream = target == 0x614 and len(rows) >= SCENE_END_LINE
            if target in SPEAKER_WRAPPERS or dream:
                if len(pushes) != 3 or type(pushes[0]) is not int or pushes[1:] != [None if target == 0x494 else -2 if dream else -1, None]:
                    raise OriginalSceneImportError(
                        f"说话包装目标 0x{target:X} 的参数不符合已验证 ABI"
                    )
                profile = ({"native_actor": 8, "speaker_id": "native-actor-8"} if dream else SPEAKER_WRAPPERS[target])
                speaker = {
                    **profile,
                    **_speaker_name(active, target, pushes[1], encoding),
                    "voice_id": str(pushes[0]),
                    "speaker_call_offset": instruction.offset,
                    "speaker_wrapper": target,
                    "evidence": "source-speaker-wrapper-name-selector-and-native-actor-index",
                }
                call.update({
                    "event_kind": "speaker",
                    "native_actor": profile["native_actor"],
                    "speaker_id": profile["speaker_id"],
                    "semantic_status": "verified-speaker-wrapper",
                })
            if target == PORTRAIT_TARGET:
                raise OriginalSceneImportError(
                    f"第二场景把 function_4477_ 目标 0x{target:X} 当作直接脚本调用，超出已验证包装边界"
                )
            if target not in background_profiles:
                background_profiles[target] = _background_profile(document, target)
            _annotate_call(call, portrait_wrappers, background_profiles)
            calls.append(call)
            pushes.clear()
            if target == REGISTER_TEXT:
                if latest_text is None:
                    raise OriginalSceneImportError("第二场景台词调用缺少文本槽")
                registration = instruction.offset
            elif target == PRINT_TEXT:
                if latest_text is None or registration is None:
                    raise OriginalSceneImportError("第二场景显示调用缺少已注册台词")
                number = base + len(rows) + 1
                text, slot, resolved = latest_text
                row = {
                    "number": number,
                    "line_id": f"original:{active_sha[:16]}:{slot:06x}",
                    "kind": "dialogue" if speaker else "narration",
                    "text": text,
                    "speaker_id": speaker["speaker_id"] if speaker else "",
                    "speaker": speaker["speaker"] if speaker else "",
                    "voice_id": speaker["voice_id"] if speaker else "",
                    "source": {
                        "text_slot_offset": slot,
                        "resolved_text_offset": resolved,
                        "registration_offset": registration,
                        "print_call_offset": instruction.offset,
                        "start_offset": source_start,
                        "end_offset": end,
                        **({key: speaker[key] for key in
                            ("speaker_call_offset", "speaker_wrapper", "native_actor",
                             "speaker_name_selector", "speaker_name_branch", "speaker_name_slot",
                             "resolved_speaker_name_offset")}
                           if speaker else {}),
                    },
                    "functions": {
                        "placeholder": True,
                        "call_count": len(calls),
                        "source_ref": {
                            "hcb_sha256": active_sha,
                            "start_offset": source_start,
                            "end_offset": end,
                            "calls": calls,
                            "execution": "not-executed",
                            "scope": "source-span-not-runtime-trace",
                            "evidence_grade": "A-for-callsite-and-literals",
                        },
                    },
                    "warnings": [],
                }
                rows.append(row)
                calls = []
                source_start = end
                latest_text = None
                registration = None
                speaker = None
                if number == limit:
                    break
        else:
            # Do not leak an unknown stack expression into a claimed ABI list.
            pushes.clear()

    if reaction:
        if (len(rows) != limit - base or rows[0]["source"]["print_call_offset"] != 0xA230B
                or rows[-1]["source"]["print_call_offset"] != REACTION_PRINT):
            raise OriginalSceneImportError("客厅选段的原作起止位置不符")
        identities = {tuple(c["native_identity"]) for r in rows for c in r["functions"]["source_ref"]["calls"]
                      if c.get("event_kind") == "portrait_show"}
        _verify_portrait_table(document, identities)
        if {i[0] for i in identities} != {6}:
            raise OriginalSceneImportError("客厅选段的立绘身份不符")
        return tuple(rows)
    if len(rows) != limit:
        raise OriginalSceneImportError(
            f"第二场景行数边界失败：实际 {len(rows)}，需要至少 {limit}"
        )
    if timeline and rows[-1]["source"]["print_call_offset"] != TIMELINE_END_PRINT:
        raise OriginalSceneImportError("回忆段落末句与原作地址不符")
    selected = rows[SCENE_START_LINE - 1:limit]
    if (selected[0]["source"]["print_call_offset"] != SCENE_START_PRINT
            or selected[0]["source"]["start_offset"] != SCENE_START_OFFSET
            or rows[SCENE_END_LINE - 1]["source"]["print_call_offset"] != SCENE_END_PRINT
            or rows[SCENE_END_LINE - 1]["source"]["end_offset"] != SCENE_END_OFFSET):
        raise OriginalSceneImportError("锁定场景的原始行边界与已验证位移不符")

    identities: set[tuple[int, int, int, int]] = set()
    portraits = 0
    hides = 0
    moves = 0
    backgrounds = 0
    for row in selected:
        for call in row["functions"]["source_ref"]["calls"]:
            if call.get("event_kind") == "portrait_show":
                identities.add(tuple(call["native_identity"]))
                portraits += 1
            elif call.get("event_kind") == "portrait_hide":
                hides += 1
            elif call.get("event_kind") == "v3d_move":
                moves += 1
            elif call.get("event_kind") == "background":
                backgrounds += 1
    _verify_portrait_table(document, identities)
    if {identity[0] for identity in identities} != ({2, 4, 8} if timeline else {2, 4}):
        raise OriginalSceneImportError("锁定场景没有闭合到角色 2 与角色 4 的真实立绘包装")
    if portraits < 2 or hides < 1 or moves < 1 or backgrounds < 1:
        raise OriginalSceneImportError(
            "锁定场景缺少真实的多角色展示、隐藏注册、移动或背景函数证据"
        )
    return tuple(rows)


def extract_original_scene(game_root: str | Path,
                           hcb_path: str | Path | None = None,
                           *, start_line: Any = SCENE_START_LINE,
                           end_line: Any = SCENE_END_LINE,
                           expected_hcb_sha256: str = "", timeline=False) -> dict:
    """Extract the locked original scene while retaining the full prefix state."""

    first, last = scene_line_range(start_line, end_line, timeline=timeline)
    reaction = first >= REACTION_START
    begin = REACTION_START if reaction else SCENE_START_LINE
    limit = REACTION_END if reaction else TIMELINE_END_LINE if timeline else SCENE_END_LINE
    root, source, active, clean, active_sha = _validated_source(
        game_root, hcb_path, expected_hcb_sha256
    )
    rows = copy.deepcopy(_extract_scene(active, clean, timeline=timeline, reaction=reaction))
    return {
        "schema": SCHEMA,
        "mode": "original",
        "import_id": "original-scene-" + hashlib.sha256(
            f"{root}|{active_sha}|{first}|{last}|{begin}-{limit}|static-v2".encode()
        ).hexdigest()[:24],
        "source": {
            "game_root": str(root),
            "hcb_path": str(source),
            "encoding": SUPPORTED[active_sha],
            "profile": "hoshimemo_hd",
            "hcb_sha256": active_sha,
            "hcb_size": len(active),
            "clean_sha256": CLEAN_SHA256,
            "scene_function_start": SCENE_FUNCTION_START,
            "scene_range": {"start": begin, "end": limit},
            "scene_source_span": {"start_offset": REACTION_OFFSET if reaction else SCENE_START_OFFSET, "end_offset": rows[-1]["source"]["end_offset"]},
            "verified_dispatch": "start/end-noncontiguous-range",
            "scene_evidence_revision": 3,
        },
        "range": {
            "start": first,
            "end": last,
            "count": last - first + 1,
            "after_offset": rows[last - rows[0]["number"]]["source"]["end_offset"],
        },
        # As with the existing opening importer, the complete verified prefix
        # stays available until attach_original_scene_materials slices it.
        "lines": list(rows),
        "warnings": [
            "第二场景只保留源码调用与静态端点；函数占位，未执行原生转场、V3D过程、文字速度或语音播放。",
            "已撤回旧版仅209退场及35show/9hide即多角色验收的结论；说话人和台词登记均隐式调用620E6提交。",
            "可见状态按原作新故事直线源码的逐句提交端点重建，不代表任意存档/运行时注入状态。",
            "BG012_*、BG061_*、BG034_*、BG035_*、立绘资源和 V3D 端点来自 clean HCB；背景分支与实机最终选择仍未运行验证。",
        ],
        "writes_performed": False,
        "native_execution_supported": False,
    }


def _require_manifest_range(manifest: dict) -> tuple[int, int]:
    source = manifest.get("source", {})
    if source.get("hcb_sha256") not in SUPPORTED or source.get("clean_sha256") != CLEAN_SHA256:
        raise OriginalSceneImportError("原作第二场景素材映射未通过源指纹门禁")
    if source.get("scene_function_start") != SCENE_FUNCTION_START:
        raise OriginalSceneImportError("manifest 不是锁定的第二场景函数")
    scene = source.get("scene_range")
    timeline = scene in ({"start": SCENE_START_LINE, "end": TIMELINE_END_LINE},
                         {"start": REACTION_START, "end": REACTION_END})
    if not timeline and scene != {"start": SCENE_START_LINE, "end": SCENE_END_LINE}:
        raise OriginalSceneImportError("manifest 的第二场景边界不受支持")
    first, last = scene_line_range(manifest.get("range", {}).get("start"),
                                   manifest.get("range", {}).get("end"), timeline=timeline)
    line_numbers = {row.get("number") for row in manifest.get("lines", [])}
    if not (scene["start"] <= first <= last <= scene["end"] and set(range(scene["start"], last + 1)).issubset(line_numbers)):
        raise OriginalSceneImportError("第二场景材料化需要完整的原作选段前缀")
    return first, last


def _asset_getter(asset):
    if not callable(asset):
        raise OriginalSceneImportError("原作素材解析器必须是可调用对象")
    cache: dict[str, dict] = {}

    def get(name: str) -> dict:
        if name not in cache:
            value = asset(name)
            if not isinstance(value, dict):
                raise OriginalSceneImportError(f"原作素材 {name} 解析结果不是记录对象")
            cache[name] = copy.deepcopy(value)
        return copy.deepcopy(cache[name])

    return get


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _asset_ref(get_asset, resource: str, *, category: str) -> dict:
    value = get_asset(resource)
    if category == "portrait":
        if not value.get("asset_id") or not isinstance(value.get("metadata"), dict):
            raise OriginalSceneImportError(f"原作立绘 {resource} 缺少 asset_id 或 HZC metadata")
    return value


def _compose_portrait(body: dict, expression: dict, identity: tuple[int, int, int, int]) -> dict:
    expression_frame = identity[3]
    composed_id = "original-composed-" + hashlib.sha256(
        f"{body.get('asset_id')}|{expression.get('asset_id')}|{expression_frame}".encode()
    ).hexdigest()[:24]
    recipe = {
        "body_asset_id": body.get("asset_id"),
        "expression_asset_id": expression.get("asset_id"),
        "expression_frame": expression_frame,
        "actor_id": f"native-actor-{identity[0]}",
        "display_name": _ACTOR_NAMES[identity[0]],
    }
    return {
        **body,
        "asset_id": composed_id,
        "original_composition": recipe,
        "body_asset_id": body.get("asset_id"),
        "expression_asset_id": expression.get("asset_id"),
        "expression_frame": expression_frame,
    }


def scene_portrait_preview_geometry(metadata: dict, *, selector: int, form: int,
                                    reference_z: float, native_xy: list[float],
                                    camera: tuple[float, float, float]) -> dict:
    """Project retained native coordinates through the shared V3D endpoint.

    The stage ABI is the opening importer's bottom-centre/0.88-height ABI;
    native pivots and logical units are reused from the geometry module. Unlike
    the dream helper, neither X nor Y is invented from the actor's form.
    """
    if type(selector) is not int or not 1 <= selector <= 19 or form not in _FORM_SUFFIX:
        raise OriginalSceneImportError("未验证的场景角色/尺寸投影分支")
    values = [metadata.get(key) for key in ("width", "height", "offset_x", "offset_y")]
    if (len(native_xy) != 2 or len(camera) != 3
            or not all(_numeric(v) for v in values + list(native_xy) + list(camera) + [reference_z])):
        raise OriginalSceneImportError("场景立绘缺少有效原生坐标、相机或HZC metadata")
    width, height, offset_x, offset_y = values
    if width <= 0 or height <= 0:
        raise OriginalSceneImportError("原作立绘尺寸无效")
    pivot_x, pivot_y = _native_pivot(form, selector)
    native_z = reference_z - 400 if form == 0 else reference_z
    native_scale = 600 if form == 0 else 1000
    depth = native_z - camera[2]
    if depth <= 0:
        raise OriginalSceneImportError("原作立绘位于相机后方，不能生成伪预览")
    factor = native_scale / depth * EDITOR_WIDTH / NATIVE_WIDTH
    center_x = EDITOR_WIDTH / 2 + (offset_x + width / 2 - pivot_x
        + (native_xy[0] - camera[0]) * LOGICAL_X_SCALE) * factor
    top = EDITOR_HEIGHT / 2 + (offset_y - pivot_y
        + (native_xy[1] - camera[1]) * LOGICAL_Y_SCALE) * factor
    projected_width, projected_height = width * factor, height * factor
    scale = projected_height / (EDITOR_HEIGHT * 0.88)
    if not 0.01 <= scale <= 8:
        raise OriginalSceneImportError("原作立绘投影超出当前画布缩放范围")
    bounds = [center_x - projected_width / 2, top,
              center_x + projected_width / 2, top + projected_height]
    return {"x": center_x, "y": top + projected_height, "scale": scale,
        "projection": {"schema": "fvp-studio-v2.original-portrait-projection.v1",
            "form": form, "selector": selector, "reference_z": reference_z,
            "native_z": native_z, "native_scale": native_scale,
            "native_xy": list(native_xy), "native_pivot": [pivot_x, pivot_y],
            "camera": list(camera), "stage_size": [EDITOR_WIDTH, EDITOR_HEIGHT],
            "stage_base_image_height": EDITOR_HEIGHT * 0.88,
            "bounds": bounds,
            "intersects_stage": bounds[0] < EDITOR_WIDTH and bounds[2] > 0
                and bounds[1] < EDITOR_HEIGHT and bounds[3] > 0,
            "evidence": "4477-native-XY-OP-Z-RS; shared-4411/4412-V3D"}}


def _reproject_actor(actor: dict, camera: tuple[float, float, float], callsite: int) -> None:
    ref = actor["source_ref"]
    geometry = scene_portrait_preview_geometry(
        actor["body_asset_ref"]["metadata"], selector=ref["native_identity"][0],
        form=ref["form"], reference_z=ref["reference_z"],
        native_xy=ref["native_xy"], camera=camera,
    )
    actor.update({key: geometry[key] for key in ("x", "y", "scale")})
    ref.update(camera=list(camera), projection=geometry["projection"],
               projection_callsite=callsite)


def _portrait_actor(get_asset, call: dict, actors: dict[str, dict], camera: tuple[float, float, float] | None,
                    warnings: list[str], line_number: int, bubble: int = 0) -> tuple[dict, str]:
    identity = tuple(call.get("native_identity", []))
    if len(identity) != 4 or not all(isinstance(value, int) and not isinstance(value, bool) for value in identity):
        raise OriginalSceneImportError("立绘展示调用缺少已验证的原作四元组")
    components = _portrait_components(identity, bubble)
    actor_id = f"native-actor-{identity[0]}"
    args = call.get("literal_arguments", [])
    if len(args) != 9:
        raise OriginalSceneImportError(f"立绘包装 0x{call['target']:X} 不是九个原作运行参数")
    if any(value is not None and not _numeric(value) for value in args):
        raise OriginalSceneImportError("立绘运行参数含未解释的非数字值")
    if args[6] not in (None, 0) or args[7] not in (None, 0) or args[8] is not None:
        raise OriginalSceneImportError("超出本场景已闭合的旋转/层/末槽参数；不会猜测alpha")
    previous = actors.get(actor_id)
    requested_form = args[0]
    if requested_form is None:
        if previous is None:
            raise OriginalSceneImportError("表达式-only 立绘没有可继承的原作角色状态")
        form = previous["source_ref"]["form"]
    elif requested_form in _FORM_SUFFIX:
        form = int(requested_form)
    else:
        raise OriginalSceneImportError(f"立绘尺寸分支 {requested_form!r} 尚未验证")
    if form not in _FORM_SUFFIX:
        raise OriginalSceneImportError("立绘未能解析到原作 L/normal 资源分支")

    # 0x5FE90..0x5FEF5 suppresses form suffixes for the 吹出 branch.
    body_name = components["base_resource"] + ("" if bubble else _FORM_SUFFIX[form])
    expression_name = body_name + "_表情"
    body = _asset_ref(get_asset, body_name, category="portrait")
    expression = _asset_ref(get_asset, expression_name, category="portrait")
    if camera is None:
        raise OriginalSceneImportError("立绘缺少范围内已设置的相机端点")
    position = args[1] if args[1] is not None else (
        previous["source_ref"]["position_code"] if previous else None)
    if position not in _POSITION_X or type(position) is not int:
        raise OriginalSceneImportError("立绘position无闭合的原生坐标；不会硬配左右位置")
    # 0x60DBC/0x60E28 inherit already-live native XY when the individual
    # offsets are nil. 0x611BB/0x61215 likewise retain reference Z.
    native_xy = [
        previous["source_ref"]["native_xy"][0] if previous and args[4] is None
        else _POSITION_X[position] + (args[4] or 0),
        previous["source_ref"]["native_xy"][1] if previous and args[5] is None
        else (260 if form == 0 else 340) + (args[5] or 0),
    ]
    reference_z = args[3] if args[3] is not None else (
        previous["source_ref"]["reference_z"] if previous else 1200)
    change = "show" if previous is None else (
        "expression-only" if previous["resource_id"] == body_name else "replace")
    if change == "expression-only":
        # Exact 4477 same-resource path -> 4487 -> ret, before geometry code.
        if any(value is not None for value in args):
            raise OriginalSceneImportError("同资源快路径含额外运行参数，超出已验证场景用法")
        native_xy = list(previous["source_ref"]["native_xy"])
        reference_z = previous["source_ref"]["reference_z"]
    frame_count = expression["metadata"].get("frame_count")
    if frame_count is not None and (type(frame_count) is not int or not 0 <= identity[3] < frame_count):
        raise OriginalSceneImportError("原作表情帧超出真实HZC帧数")
    geometry = scene_portrait_preview_geometry(
        body["metadata"], selector=identity[0], form=form, reference_z=reference_z,
        native_xy=native_xy, camera=camera)
    composed = _compose_portrait(body, expression, identity)
    source_ref = {
        "callsite": call["offset"],
        "wrapper": call["target"],
        "native_identity": list(identity),
        "native_arguments": list(args),
        "resource_components": components,
        "form": form,
        "position_code": position,
        "native_xy": list(native_xy),
        "reference_z": reference_z,
        "camera": list(camera),
        "change": change,
        "projection": geometry["projection"],
        "runtime_verified": False,
        "evidence_grade": "A-for-wrapper-and-resource-table; B-for-static-projection",
    }
    actor = {
        "actor_id": actor_id,
        "display_name": _ACTOR_NAMES[identity[0]],
        "resource_id": body_name,
        "asset_ref": composed,
        "body_asset_ref": body,
        "expression_asset_ref": expression,
        "expression_frame": identity[3],
        "x": geometry["x"],
        "y": geometry["y"],
        "scale": geometry["scale"],
        "rotation_deg": 0,
        "opacity": 1,
        "layer_id": f"portrait:{actor_id}",
        "source_ref": source_ref,
    }
    return actor, change


def attach_original_scene_materials(manifest: dict, asset) -> None:
    """Attach source-derived static materials and event evidence to the scene."""

    first, last = _require_manifest_range(manifest)
    get_asset = _asset_getter(asset)
    # Publish only after every selected source row has a closed static result.
    rows = {row["number"]: copy.deepcopy(row) for row in manifest.get("lines", [])}
    background: dict | None = None
    actors: dict[str, dict] = {}
    pending_hides: dict[str, dict] = {}
    pending_shows: dict[str, tuple[dict, dict]] = {}
    camera: tuple[float, float, float] | None = None
    bubble = 0
    scene_warnings: list[str] = []

    for number in range(manifest["source"]["scene_range"]["start"], last + 1):
        row = rows[number]
        calls = row["functions"]["source_ref"]["calls"]
        actor_events: list[dict] = []
        visual_events: list[dict] = []
        background_changes: list[dict] = []
        changed_actor = False
        row_warnings = row.setdefault("warnings", [])
        for call in calls:
            kind = call.get("event_kind")
            target = call["target"]
            args = call.get("literal_arguments", [])
            source_ref = {
                "callsite": call["offset"],
                "target": target,
                "native_arguments": copy.deepcopy(args),
                "evidence_grade": call.get("evidence_grade", "A"),
            }
            if kind == "background":
                if target not in _BACKGROUND_CLEAR_CALLS:
                    raise OriginalSceneImportError("背景包装的立绘清场语义未闭合")
                # These exact wrappers invoke 926 -> 4482(0) -> 4483 before
                # loading the new background. Includes actor 4 at line 209.
                for actor_id in sorted(set(actors) | set(pending_shows)):
                    actor_events.append({
                        "kind": "hide", "actor_id": actor_id, "mode": 0,
                        "status": "committed", "committed": True,
                        "was_visible": actor_id in actors,
                        "cause": "background-clear", "commit_callsite": call["offset"],
                        "source_ref": {**source_ref,
                            "source_chain": [target, 0x1AEFA, 0x61E53, COMMIT_PORTRAIT_TARGET],
                            "nested_clear_callsite": _BACKGROUND_CLEAR_CALLS[target],
                            "evidence": "926-to-4482(0)-to-4483-fresh-story-clear"},
                    })
                for hide_event in pending_hides.values():
                    hide_event.update(status="committed", committed=True,
                                      commit_callsite=call["offset"], commit_kind="background-clear")
                changed_actor = changed_actor or bool(actors or pending_shows or pending_hides)
                actors.clear()
                pending_shows.clear()
                pending_hides.clear()
                # 4383 at 0x52CB5 sets -200; BG061 ends with -225 at 0x19BE6.
                camera = (0, 0, -225 if target in (0x19851, 0x19E4C) else -200)
                resource = call.get("background_static_default")
                candidates = call.get("background_candidates", [])
                if not resource or resource not in candidates:
                    raise OriginalSceneImportError("背景函数没有可核对的源码资源候选")
                ref = _asset_ref(get_asset, resource, category="background")
                background = {
                    "kind": "background",
                    "resource_id": resource,
                    "label": resource,
                    "fit": "cover",
                    "layer_id": "background-main",
                    "asset_ref": ref,
                    "source_ref": {
                        **source_ref,
                        "wrapper": target,
                        "candidates": list(candidates),
                        "selection": call.get("background_selection"),
                        "runtime_verified": False,
                        "evidence": "literal-background-resource-candidate",
                    },
                }
                background_changes.append(copy.deepcopy(background))
                visual_events.append({
                    "kind": "background_change",
                    "resource_id": resource,
                    "candidates": list(candidates),
                    "source_ref": background["source_ref"],
                    "runtime_verified": False,
                })
                row_warnings.append(
                    f"背景 {resource} 是 0x{target:X} 函数的源码静态候选；分支选择未实机验证。"
                )
            elif kind == "portrait_bubble":
                if bubble:
                    raise OriginalSceneImportError("前一次吹出选择尚未消费，不能猜测叠加状态")
                bubble = call["bubble_mode"]
                visual_events.append({"kind": "portrait_resource_branch",
                                      "bubble_mode": bubble, "source_ref": source_ref})
            elif kind == "portrait_show":
                actor_id = f"native-actor-{call['native_identity'][0]}"
                if actor_id in pending_hides or actor_id in pending_shows:
                    raise OriginalSceneImportError("同角色提交前重复show/hide语义未闭合")
                actor, change = _portrait_actor(get_asset, call, actors, camera, row_warnings, number, bubble)
                bubble = 0
                changed_actor = True
                show_event = {
                    "kind": "show",
                    "actor_id": actor_id,
                    "change": change,
                    "committed": change == "expression-only",
                    "source_ref": copy.deepcopy(actor["source_ref"]),
                    "static_endpoint": {
                        "form": args[0], "position": args[1], "entry_mode": args[2],
                        "z": args[3], "x": args[4], "y": args[5],
                        "rotation": args[6], "layer": args[7], "alpha": args[8],
                        "native_xy": list(actor["source_ref"]["native_xy"]),
                        "reference_z": actor["source_ref"]["reference_z"],
                    },
                }
                actor_events.append(show_event)
                if change == "expression-only":
                    actors[actor_id] = actor
                    show_event.update(commit_callsite=call["offset"],
                                      commit_kind="4477-same-resource-4487-fast-path")
                else:
                    pending_shows[actor_id] = (actor, show_event)
            elif kind == "portrait_hide":
                if call.get("semantic_status") != "verified-pending-hide-registration":
                    raise OriginalSceneImportError("隐藏目标参数未闭合到已验证的角色槽")
                native_actor = call["native_actor"]
                if native_actor not in _ACTOR_NAMES:
                    raise OriginalSceneImportError("隐藏注册引用本场景外未验证的角色槽")
                actor_id = f"native-actor-{native_actor}"
                if actor_id in pending_shows or actor_id in pending_hides:
                    raise OriginalSceneImportError("同角色提交前重复show/hide语义未闭合")
                hide_event = {
                    "kind": "hide",
                    "actor_id": actor_id,
                    "mode": call.get("mode"),
                    "status": "pending_at_selected_source_point",
                    "committed": False,
                    "was_visible": actor_id in actors,
                    "cause": "source-hide-registration",
                    "source_ref": {
                        **source_ref,
                        "wrapper": CLEAR_PORTRAIT_TARGET,
                        "evidence": "function_4479_pending-hide-registration",
                        "commit_target_required": COMMIT_PORTRAIT_TARGET,
                    },
                }
                pending_hides[actor_id] = hide_event
                actor_events.append(hide_event)
                changed_actor = True
            elif kind in {"portrait_apply", "speaker"}:
                if not call.get("commit_chain") or call["commit_chain"][-1] != COMMIT_PORTRAIT_TARGET:
                    raise OriginalSceneImportError("说话人/台词/显式提交链未闭合到620E6")
                apply_event = {
                    "kind": "apply",
                    "source_ref": {
                        **source_ref,
                        "wrapper": target,
                        "source_chain": call["commit_chain"],
                        "commit_kind": call["commit_kind"],
                        "evidence": "verified-source-call-to-4483",
                    },
                    "runtime_verified": False,
                }
                actor_events.append(apply_event)
                for actor_id, hide_event in list(pending_hides.items()):
                    hide_event["status"] = "committed"
                    hide_event["committed"] = True
                    hide_event["commit_callsite"] = call["offset"]
                    hide_event["commit_kind"] = call["commit_kind"]
                    hide_event["commit_chain"] = list(call["commit_chain"])
                    actors.pop(actor_id, None)
                    pending_hides.pop(actor_id, None)
                    changed_actor = True
                for actor_id, (actor, show_event) in pending_shows.items():
                    actors[actor_id] = actor
                    show_event.update(committed=True, commit_callsite=call["offset"],
                                      commit_kind=call["commit_kind"],
                                      commit_chain=list(call["commit_chain"]))
                    changed_actor = True
                pending_shows.clear()
                if kind == "speaker":
                    visual_events.append({"kind": "speaker_call", "speaker_id": call.get("speaker_id"),
                                          "native_actor": call.get("native_actor"), "source_ref": source_ref})
            elif target == 0x66A44 and args == [6, -1000, None, None, None, 400, None, None, None]:
                actor = actors["native-actor-6"]
                actor["source_ref"]["native_xy"][0] -= 1000
                _reproject_actor(actor, camera, call["offset"])
                changed_actor = True
            elif kind == "v3d_set":
                endpoint = call.get("static_endpoint")
                if endpoint is None:
                    raise OriginalSceneImportError("V3D set 调用缺少闭合端点")
                camera = tuple(float(value) for value in endpoint)
                for actor in list(actors.values()) + [item[0] for item in pending_shows.values()]:
                    _reproject_actor(actor, camera, call["offset"])
                changed_actor = changed_actor or bool(actors)
                event = {
                    "kind": "v3d_set",
                    "endpoint": list(endpoint),
                    "source_ref": source_ref,
                    "runtime_verified": False,
                }
                visual_events.append(event)
            elif kind == "v3d_move":
                endpoint = call.get("static_endpoint")
                if endpoint is None:
                    raise OriginalSceneImportError("V3D motion 调用缺少闭合静态端点")
                camera = tuple(float(value) for value in endpoint)
                for actor in list(actors.values()) + [item[0] for item in pending_shows.values()]:
                    _reproject_actor(actor, camera, call["offset"])
                changed_actor = changed_actor or bool(actors)
                event = {
                    "kind": "v3d_move",
                    "endpoint": list(endpoint),
                    "duration": call.get("duration"),
                    "source_ref": {
                        **source_ref,
                        "wrapper": V3D_MOTION_TARGET,
                        "evidence": "function_4412_v3d-motion-endpoint",
                    },
                    "runtime_verified": False,
                }
                visual_events.append(event)
            elif kind == "camera_prepare":
                visual_events.append({
                    "kind": "camera_prepare",
                    "source_ref": {
                        **source_ref,
                        "wrapper": CAMERA_PREPARE_TARGET,
                        "evidence": "function_4216_scene-preparation",
                    },
                    "runtime_verified": False,
                })
            elif kind is not None:
                raise OriginalSceneImportError(
                    f"第二场景调用 0x{target:X} 的语义标记未闭合：{kind}"
                )

        if pending_hides or pending_shows or bubble:
            raise OriginalSceneImportError(f"第{number}句打印前仍有未闭合的立绘状态")
        if background_changes:
            row_background = background
        else:
            row_background = copy.deepcopy(background)
        row.update({
            "background": copy.deepcopy(row_background),
            "background_changes": background_changes,
            "cg": None,
            "actors": copy.deepcopy(list(actors.values())),
            "actor_events": actor_events,
            "visual_events": visual_events,
            "visible_state": {
                "status": "source-static-committed-endpoint",
                "camera": list(camera) if camera is not None else None,
                "committed_actor_ids": list(actors),
                "on_stage_actor_ids": [actor_id for actor_id, actor in actors.items()
                    if actor["source_ref"]["projection"]["intersects_stage"] and actor["opacity"] > 0],
                "runtime_verified": False,
            },
            "inherited": {
                "background": not bool(background_changes),
                "cg": False,
                "actors": [] if changed_actor else list(actors),
            },
        })

    scene_rows = [rows[number] for number in range(first, last + 1)]
    manifest["lines"] = scene_rows
    background_resources = {
        row["background"]["resource_id"]
        for row in scene_rows if row.get("background")
    }
    background_resources.update(
        change["resource_id"]
        for row in scene_rows
        for change in row.get("background_changes", [])
    )
    manifest["material_summary"] = {
        "backgrounds": len(background_resources),
        "portraits": len({
            actor["actor_id"] for row in scene_rows for actor in row.get("actors", [])
        }),
        "cg": 0,
        "background_changes": sum(len(row.get("background_changes", [])) for row in scene_rows),
        "portrait_shows": sum(
            sum(event.get("kind") == "show" for event in row.get("actor_events", []))
            for row in scene_rows
        ),
        "portrait_hides": sum(
            sum(event.get("kind") == "hide" and event.get("committed") and event.get("was_visible")
                for event in row.get("actor_events", []))
            for row in scene_rows
        ),
        "portrait_appearances": sum(event.get("kind") == "show" and event.get("change") == "show"
            for row in scene_rows for event in row["actor_events"]),
        "portrait_pose_replacements": sum(event.get("kind") == "show" and event.get("change") == "replace"
            for row in scene_rows for event in row["actor_events"]),
        "portrait_expression_updates": sum(event.get("kind") == "show" and event.get("change") == "expression-only"
            for row in scene_rows for event in row["actor_events"]),
        "source_hide_registrations": sum(event.get("cause") == "source-hide-registration"
            for row in scene_rows for event in row["actor_events"]),
        "background_clear_removals": sum(event.get("cause") == "background-clear" and event.get("was_visible")
            for row in scene_rows for event in row["actor_events"]),
        "simultaneous_visible_lines": [row["number"] for row in scene_rows
            if len(row["visible_state"]["on_stage_actor_ids"]) >= 2],
        "count_semantics": "shows=source-wrapper-calls; appearances/hides=committed-presence-changes; not-runtime-QA",
        "v3d_moves": sum(
            sum(event.get("kind") == "v3d_move" for event in row.get("visual_events", []))
            for row in scene_rows
        ),
    }
    manifest["warnings"] = list(manifest.get("warnings", [])) + scene_warnings


def extract_original_range(game_root: str | Path,
                           hcb_path: str | Path | None = None,
                           *, start_line: Any = 1, end_line: Any = 60,
                           expected_hcb_sha256: str = "") -> dict:
    """Dispatch only the two verified non-contiguous source ranges."""

    first = _number(start_line, "起始句")
    last = _number(end_line, "结束句")
    if 1 <= first <= last <= 60:
        return extract_original_opening(
            game_root, hcb_path, start_line=first, end_line=last,
            expected_hcb_sha256=expected_hcb_sha256,
        )
    if SCENE_START_LINE <= first <= last <= SCENE_END_LINE:
        return extract_original_scene(
            game_root, hcb_path, start_line=first, end_line=last,
            expected_hcb_sha256=expected_hcb_sha256,
        )
    raise OriginalSceneImportError(
        "原作导入仅支持两个已验证非连续范围：[1,60] 或 [158,210]"
    )


def attach_original_range_materials(manifest: dict, asset) -> None:
    """Dispatch materialisation without changing the existing opening importer."""

    start = _number(manifest.get("range", {}).get("start"), "manifest 起始句")
    end = _number(manifest.get("range", {}).get("end"), "manifest 结束句")
    if 1 <= start <= end <= 60:
        attach_original_materials(manifest, asset)
        return
    if SCENE_START_LINE <= start <= end <= SCENE_END_LINE:
        attach_original_scene_materials(manifest, asset)
        return
    raise OriginalSceneImportError(
        "原作素材映射仅支持两个已验证非连续范围：[1,60] 或 [158,210]"
    )


# Explicit aliases make the parent node integration readable while retaining
# one unambiguous start/end dispatcher as the public entry point.
extract_original_scene_range = extract_original_scene
attach_original_scene_range_materials = attach_original_scene_materials


__all__ = [
    "SCHEMA", "SCENE_FUNCTION_START", "SCENE_START_LINE", "SCENE_END_LINE",
    "SCENE_START_OFFSET", "SCENE_END_OFFSET", "PORTRAIT_TARGET",
    "CLEAR_PORTRAIT_TARGET", "APPLY_PORTRAIT_TARGET", "V3D_MOTION_TARGET",
    "COMMIT_PORTRAIT_TARGET", "BUBBLE_TARGET", "scene_portrait_preview_geometry",
    "OriginalSceneImportError", "scene_line_range", "extract_original_scene",
    "attach_original_scene_materials", "extract_original_range",
    "attach_original_range_materials", "extract_original_scene_range",
    "attach_original_scene_range_materials", "original_asset_record",
]

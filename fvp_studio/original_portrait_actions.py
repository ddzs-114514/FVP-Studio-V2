"""Pure-byte native 2D portrait actions for the verified Hoshimemo ABI.

This module deliberately emits an *open* HCB fragment.  It contains pushes,
calls and syscalls only; the caller owns the trusted callsite/trampoline and
must add the surrounding ``init_stack``/``ret`` as appropriate.  No HCB, BIN,
game installation, or runtime process is touched here.

The geometry side is intentionally derived from
``original_scene_import.scene_portrait_preview_geometry``.  The older
``StageTransform`` helper is not used: the editor values are the projected
bottom-centre of the source body at 1280x720.  A transform therefore becomes
an absolute native XY plus an absolute primitive RS scale, which also repairs
the original 4477 same-resource quick path that returns before its geometry
tail.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from functools import lru_cache
import hashlib
import math
import struct
from typing import Any

from .hcb import parse_bytes
from .original_import import CHINESE_SHA256, CLEAN_SHA256
from .original_scene_import import (
    APPLY_PORTRAIT_TARGET,
    BUBBLE_TARGET,
    CLEAR_PORTRAIT_TARGET,
    COMMIT_PORTRAIT_TARGET,
    PORTRAIT_TARGET,
    scene_portrait_preview_geometry,
)


SCHEMA = "fvp-studio-v2.original-portrait-action.v1"
EMITTER_ID = "original-portrait-native-2d-emitter.v1"

# These addresses are source anchors in the two fingerprinted Hoshimemo HD
# HCBs.  They are checked in both source documents before production emission.
FUNCTION_SIGNATURES: dict[int, tuple[int, int]] = {
    0x4B0A3: (3, 2),       # function_4286_: PrimSetXY wrapper
    0x54343: (8, 0),       # function_4405_: MotionAlpha wrapper
    0x543F0: (10, 0),      # function_4406_: MotionMove wrapper
    0x544F8: (10, 0),      # function_4408_: MotionMoveS2 wrapper
    0x5BA7A: (13, 16),     # function_4477_: original portrait dispatcher
    0x61E29: (2, 0),       # function_4479_: register/hide
    0x61E37: (3, 0),       # function_4480_: apply/commit
    0x620E6: (3, 98),      # function_4483_: commit implementation
    0x67507: (1, 1),       # function_4486_: motion wait/test
    BUBBLE_TARGET: (1, 0), # function_4495_: one-shot bubble resource branch
}

SYSCALL_SIGNATURES: dict[str, int] = {
    "MotionAlpha": 6,
    "MotionMove": 8,
    "MotionMoveS2": 8,
    "MotionMoveStop": 1,
    "MotionMoveS2Stop": 1,
    "PrimSetAlpha": 2,
    "PrimSetRS": 3,
    "PrimSetXY": 3,
}

# 4477's actor branches allocate alternating double-buffer primitives.  Both
# IDs must be set for an absolute editor transform; setting only the currently
# visible one makes a later source commit resurrect the old geometry.
ORIGINAL_ACTOR_PRIMITIVES: dict[int, tuple[int, int]] = {
    2: (102, 103),
    4: (106, 107),
}

SOURCE_NATIVE_WIDTH = 1920.0
SOURCE_LOGICAL_X_SCALE = 2.4
SOURCE_LOGICAL_Y_SCALE = 1.8
STAGE_WIDTH = 1280.0
STAGE_HEIGHT = 720.0
STAGE_BASE_IMAGE_HEIGHT = STAGE_HEIGHT * 0.88

_SUPPORTED_ACTIVE_HASHES = frozenset((CLEAN_SHA256, CHINESE_SHA256))
_FUNCTION_4286 = 0x4B0A3
_FUNCTION_4405 = 0x54343
_FUNCTION_4406 = 0x543F0
_FUNCTION_4408 = 0x544F8
_WAIT_TARGET = 0x67507
_DEFAULT_CURVE = 3
_POSE_FIELDS = ("x", "y", "scale", "rotation_deg", "opacity", "expression_frame")


class OriginalPortraitActionError(ValueError):
    """Raised when a portrait action is outside the closed native evidence."""


# A compatibility alias for callers that named the component an emitter.
OriginalPortraitEmitterError = OriginalPortraitActionError


def _error(message: str) -> None:
    raise OriginalPortraitActionError(message)


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _error(f"{label}必须是原生整数")
    return int(value)


def _close(left: Any, right: Any, *, abs_tol: float = 1e-6) -> bool:
    try:
        return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=abs_tol)
    except (TypeError, ValueError):
        return False


def _required_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _error(f"{label}缺失或不是对象")
    return value


def _sequence(value: Any, label: str, length: int) -> list[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        _error(f"{label}必须是{length}项数组")
    result = list(value)
    if len(result) != length:
        _error(f"{label}必须是{length}项数组")
    return result


def _function_region(document: Any, target: int) -> tuple[Any, ...]:
    """Return the init_stack-delimited source function at ``target``."""

    instructions = document.instructions
    offsets = [item.offset for item in instructions]
    start = bisect_left(offsets, target)
    if (
        start >= len(instructions)
        or instructions[start].offset != target
        or instructions[start].mnemonic != "init_stack"
    ):
        return ()
    end = next(
        (index for index in range(start + 1, len(instructions))
         if instructions[index].mnemonic == "init_stack"),
        len(instructions),
    )
    return tuple(instructions[start:end])


def _validate_source_document(document: Any) -> dict[str, Any]:
    functions: dict[str, dict[str, int]] = {}
    for target, (args, locals_count) in FUNCTION_SIGNATURES.items():
        region = _function_region(document, target)
        if not region:
            _error(f"源 HCB 缺少已验证函数 0x{target:X}")
        entry = region[0]
        if (
            entry.operands.get("args") != args
            or entry.operands.get("locals") != locals_count
        ):
            _error(
                f"源 HCB 函数 0x{target:X} 签名变化："
                f"{entry.operands.get('args')}/{entry.operands.get('locals')}"
            )
        functions[f"0x{target:X}"] = {
            "target": target,
            "args": int(args),
            "locals": int(locals_count),
            "instruction_count": len(region),
        }

    found: dict[str, list[dict[str, int]]] = {}
    for index, syscall in enumerate(document.header.syscalls):
        found.setdefault(syscall.name, []).append(
            {"index": index, "args": int(syscall.args)}
        )
    syscalls: dict[str, dict[str, int]] = {}
    for name, expected_args in SYSCALL_SIGNATURES.items():
        candidates = found.get(name, [])
        if len(candidates) != 1 or candidates[0]["args"] != expected_args:
            _error(
                f"源 HCB syscall {name} 未唯一验证："
                f"{candidates!r}，期望 args={expected_args}"
            )
        syscalls[name] = {
            "index": int(candidates[0]["index"]),
            "args": int(candidates[0]["args"]),
        }
    return {"functions": functions, "syscalls": syscalls}


def _integer_push(instruction: Any) -> int | None:
    if instruction.mnemonic not in {"push_i8", "push_i16", "push_i32"}:
        return None
    value = instruction.operands.get("value")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _wrapper_info(document: Any, target: int) -> dict[str, Any]:
    region = _function_region(document, target)
    if len(region) != 16:
        _error(f"wrapper 0x{target:X} 不是已验证的16指令原作包装")
    entry = region[0]
    if entry.operands.get("args") != 9 or entry.operands.get("locals") != 0:
        _error(f"wrapper 0x{target:X} 不是九参包装")
    constants: list[int] = []
    for item in region[1:5]:
        value = _integer_push(item)
        if value is None:
            _error(f"wrapper 0x{target:X} 的身份常量不是整数literal")
        constants.append(value)
    for offset, item in enumerate(region[5:14]):
        if item.mnemonic != "push_stack" or item.operands.get("value") != -10 + offset:
            _error(f"wrapper 0x{target:X} 未逐项转发原作9参数")
    call = region[14]
    if call.mnemonic != "call" or call.operands.get("target") != PORTRAIT_TARGET:
        _error(f"wrapper 0x{target:X} 未调用已验证4477目标")
    if region[15].mnemonic != "ret":
        _error(f"wrapper 0x{target:X} 缺少原作ret")
    return {
        "target": int(target),
        "identity": constants,
        "dispatcher_target": PORTRAIT_TARGET,
        "argument_count": 9,
        "instruction_count": 16,
        "verified": True,
    }


def _parse_source_pair(clean: bytes, active: bytes) -> tuple[Any, Any, dict[str, Any]]:
    """Parse and ABI-check one source pair; the pair is cached below."""

    clean_hash = hashlib.sha256(clean).hexdigest()
    active_hash = hashlib.sha256(active).hexdigest()
    if clean_hash != CLEAN_SHA256:
        _error(f"clean HCB SHA-256 未匹配已验证原作：{clean_hash}")
    if active_hash not in _SUPPORTED_ACTIVE_HASHES:
        _error(f"active HCB SHA-256 未匹配已验证原作：{active_hash}")
    # hcb.normalize_encoding intentionally exposes sjis/gb18030 rather than
    # cp932 as a key.  The report keeps the source label cp932 for clean.
    clean_document = parse_bytes(clean, encoding="sjis")
    active_document = parse_bytes(
        active, encoding="gb18030" if active_hash == CHINESE_SHA256 else "sjis"
    )
    clean_profile = _validate_source_document(clean_document)
    active_profile = _validate_source_document(active_document)
    source_verification = {
        "mode": "original-hcb",
        "clean_sha256": clean_hash,
        "active_sha256": active_hash,
        "clean_size": len(clean),
        "active_size": len(active),
        "clean_encoding": "cp932",
        "active_encoding": "gb18030" if active_hash == CHINESE_SHA256 else "cp932",
        "runtime_verified": False,
        "writes_performed": False,
        "full_hcb_patched": False,
        "functions": active_profile["functions"],
        "syscalls": active_profile["syscalls"],
        "clean_functions": clean_profile["functions"],
        "clean_syscalls": clean_profile["syscalls"],
    }
    return clean_document, active_document, source_verification


@lru_cache(maxsize=2)
def _cached_source_pair(clean: bytes, active: bytes) -> tuple[Any, Any, dict[str, Any]]:
    """Cache the expensive two-HCB parse/ABI validation for plan fan-out."""

    return _parse_source_pair(clean, active)


def source_cache_info() -> Any:
    """Expose parse-cache counters for QA without exposing mutable cache state."""

    return _cached_source_pair.cache_info()


def _synthetic_profile(operation: Mapping[str, Any]) -> tuple[dict[str, Any], None, None]:
    trusted = _required_mapping(operation.get("trusted_wrapper"), "synthetic trusted_wrapper")
    target = _integer(trusted.get("target"), "trusted_wrapper.target")
    identity = _sequence(trusted.get("identity"), "trusted_wrapper.identity", 4)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in identity):
        _error("trusted_wrapper.identity必须是四个整数")
    if int(trusted.get("dispatcher_target", PORTRAIT_TARGET)) != PORTRAIT_TARGET:
        _error("synthetic wrapper 未绑定已验证4477 dispatcher")
    if int(trusted.get("argument_count", 9)) != 9:
        _error("synthetic wrapper 不是九参包装")
    if trusted.get("verified", True) is not True:
        _error("synthetic wrapper 必须明确verified=true")
    syscalls_input = operation.get("trusted_syscalls", {})
    syscalls: dict[str, dict[str, int]] = {}
    if isinstance(syscalls_input, Mapping):
        for name, value in syscalls_input.items():
            if isinstance(value, Mapping):
                index = value.get("index")
                args = value.get("args")
            else:
                index, args = value, None
            if isinstance(index, int) and not isinstance(index, bool):
                syscalls[str(name)] = {
                    "index": int(index),
                    "args": int(args) if isinstance(args, int) and not isinstance(args, bool)
                    else SYSCALL_SIGNATURES.get(str(name), 0),
                }
    profile = {
        "mode": "synthetic-explicit",
        "clean_sha256": None,
        "active_sha256": None,
        "clean_size": None,
        "active_size": None,
        "clean_encoding": None,
        "active_encoding": None,
        "runtime_verified": False,
        "writes_performed": False,
        "full_hcb_patched": False,
        "functions": {},
        "syscalls": syscalls,
        "wrapper": {
            "target": target,
            "identity": [int(value) for value in identity],
            "dispatcher_target": PORTRAIT_TARGET,
            "argument_count": 9,
            "verified": True,
        },
    }
    return profile, None, None


def verify_original_portrait_sources(
    clean: bytes,
    active: bytes,
    *,
    wrapper_target: int | None = None,
) -> dict[str, Any]:
    """Read-only source/hash/ABI verification for the main compiler and QA."""

    if type(clean) is not bytes or type(active) is not bytes:
        _error("clean和active必须是bytes")
    clean_document, active_document, profile = _cached_source_pair(clean, active)
    result = {
        "schema": SCHEMA,
        "emitter_id": EMITTER_ID,
        "passed": True,
        "runtime_verified": False,
        "writes_performed": False,
        "full_hcb_patched": False,
        "source_verification": dict(profile),
    }
    if wrapper_target is not None:
        target = _integer(wrapper_target, "wrapper_target")
        active_wrapper = _wrapper_info(active_document, target)
        clean_wrapper = _wrapper_info(clean_document, target)
        if active_wrapper["identity"] != clean_wrapper["identity"]:
            _error("clean/active HCB的wrapper身份不一致")
        active_wrapper["clean_verified"] = True
        result["wrapper"] = active_wrapper
    return result


def _source_metadata(body_metadata: Any) -> Mapping[str, Any]:
    metadata = _required_mapping(body_metadata, "body_metadata")
    nested = metadata.get("metadata")
    if isinstance(nested, Mapping):
        metadata = nested
    for key in ("width", "height", "offset_x", "offset_y"):
        if not _finite_number(metadata.get(key)):
            _error(f"body_metadata.{key}缺失或不是有限数字")
    return metadata


def _source_ref(operation: Mapping[str, Any]) -> dict[str, Any]:
    source = _required_mapping(operation.get("source_ref"), "source_ref")
    identity = _sequence(source.get("native_identity"), "source_ref.native_identity", 4)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in identity):
        _error("source_ref.native_identity必须是四个整数")
    actor = _integer(operation.get("actor"), "actor")
    if actor not in ORIGINAL_ACTOR_PRIMITIVES or int(identity[0]) != actor:
        _error("actor必须与已验证的原作native_identity一致且只能是2或4")
    args_value = source.get("native_arguments", source.get("args"))
    args = _sequence(args_value, "source_ref.native_arguments", 9)
    if any(value is not None and not _finite_number(value) for value in args):
        _error("source_ref.native_arguments只能含数字或Nil")
    if args[6] not in (None, 0) or args[7] not in (None, 0):
        _error("原作旋转/层参数未闭合，保持Nil/0，不猜测")
    if args[8] is not None and (not _finite_number(args[8]) or not 0 <= float(args[8]) <= 255):
        _error("原作目标alpha只能是Nil或0..255")
    form = source.get("form")
    position = source.get("position_code")
    if isinstance(form, bool) or form not in (0, 1):
        _error("source_ref.form只能是已验证的0(L)或1(normal)")
    if isinstance(position, bool) or position not in (0, 1, 2):
        _error("source_ref.position_code只能是已验证的0/1/2")
    native_xy = _sequence(source.get("native_xy"), "source_ref.native_xy", 2)
    if not all(_finite_number(value) for value in native_xy):
        _error("source_ref.native_xy必须是有限数字")
    reference_z = source.get("reference_z")
    if not _finite_number(reference_z):
        _error("source_ref.reference_z必须是有限数字")
    camera = _sequence(source.get("camera"), "source_ref.camera", 3)
    if not all(_finite_number(value) for value in camera):
        _error("source_ref.camera必须是有限数字")
    if args[0] is not None and not _close(args[0], form):
        _error("source_ref.args[0]与form不一致")
    if args[1] is not None and not _close(args[1], position):
        _error("source_ref.args[1]与position_code不一致")
    if args[3] is not None and not _close(args[3], reference_z):
        _error("source_ref.args[3]与reference_z不一致")
    if args[4] is not None and args[5] is not None:
        base_x = {0: 250, 1: 0, 2: -250}[int(position)]
        base_y = 260 if int(form) == 0 else 340
        if not _close(native_xy[0], base_x + float(args[4])) or not _close(
            native_xy[1], base_y + float(args[5])
        ):
            _error("source_ref.native_xy与已验证的9参XY不一致")
    resource_components = source.get("resource_components")
    if resource_components is not None and not isinstance(resource_components, Mapping):
        _error("source_ref.resource_components必须是对象")
    return {
        "native_identity": [int(value) for value in identity],
        "native_arguments": list(args),
        "form": int(form),
        "position_code": int(position),
        "native_xy": [float(value) for value in native_xy],
        "reference_z": reference_z if isinstance(reference_z, int) else float(reference_z),
        "camera": [float(value) for value in camera],
        "projection": source.get("projection"),
        "wrapper": source.get("wrapper"),
        "native_alpha": 255 if args[8] is None else int(args[8]),
        "resource_components": resource_components,
    }


def _runtime_camera(operation: Mapping[str, Any]) -> list[float] | None:
    """Validate the main-compiler's already-resolved runtime camera.

    This is deliberately a geometry input only.  The emitter never emits a
    V3D/camera operation and never uses this value to weaken source projection
    validation.  A missing value keeps the source camera for target inverse.
    """

    value = operation.get("runtime_camera")
    if value is None:
        return None
    values = _sequence(value, "runtime_camera", 3)
    if not all(_finite_number(item) for item in values):
        _error("runtime_camera必须是有限的3项数字数组")
    return [float(item) for item in values]


def _bubble_mode(source: Mapping[str, Any]) -> int:
    components = source.get("resource_components")
    if not isinstance(components, Mapping):
        _error("enter必须携带source_ref.resource_components.bubble_mode")
    value = components.get("bubble_mode")
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1, 2):
        _error("bubble_mode只能是已验证的0/1/2")
    return int(value)


def _resolved_registration_arguments(
    source: Mapping[str, Any], *, action: str, method: str
) -> list[Any]:
    """Materialise inherited form/position/Z/XY slots before a new 4477."""

    arguments = list(source["native_arguments"])
    if action != "enter":
        return arguments
    form = int(source["form"])
    position = int(source["position_code"])
    base_x = {0: 250, 1: 0, 2: -250}[position]
    base_y = 260 if form == 0 else 340
    native_x, native_y = [float(value) for value in source["native_xy"]]
    x_offset = _round_half_away_from_zero(native_x - base_x)
    y_offset = _round_half_away_from_zero(native_y - base_y)
    if not _close(native_x, base_x + x_offset) or not _close(native_y, base_y + y_offset):
        _error("source_ref.native_xy无法安全物化为原作9参XY偏移")
    arguments[0] = form
    arguments[1] = position
    arguments[3] = source["reference_z"]
    arguments[4] = x_offset
    arguments[5] = y_offset
    if method == "fade":
        arguments[8] = 0
    return arguments


def _projection_value_equal(expected: Any, actual: Any, path: str) -> None:
    if isinstance(expected, bool):
        if type(actual) is not bool or actual != expected:
            _error(f"source_ref.projection.{path}与source geometry不一致")
        return
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if not _finite_number(actual) or not _close(expected, actual, abs_tol=1e-3):
            _error(f"source_ref.projection.{path}与source geometry不一致")
        return
    if isinstance(expected, Sequence) and not isinstance(expected, (str, bytes, bytearray)):
        if not isinstance(actual, Sequence) or len(actual) != len(expected):
            _error(f"source_ref.projection.{path}与source geometry不一致")
        for index, item in enumerate(expected):
            _projection_value_equal(item, actual[index], f"{path}[{index}]")
        return
    if actual != expected:
        _error(f"source_ref.projection.{path}与source geometry不一致")


def _source_geometry(
    source: Mapping[str, Any],
    body_metadata: Any,
) -> tuple[dict[str, Any], dict[str, float]]:
    metadata = _source_metadata(body_metadata)
    projection = _required_mapping(source.get("projection"), "source_ref.projection")
    geometry = scene_portrait_preview_geometry(
        dict(metadata),
        selector=int(source["native_identity"][0]),
        form=int(source["form"]),
        reference_z=float(source["reference_z"]),
        native_xy=list(source["native_xy"]),
        camera=tuple(source["camera"]),
    )
    required_projection_keys = (
        "schema", "form", "selector", "reference_z", "native_z", "native_scale",
        "native_xy", "native_pivot", "camera", "stage_size",
        "stage_base_image_height", "bounds", "intersects_stage",
    )
    for key in required_projection_keys:
        if key not in projection:
            _error(f"source_ref.projection缺少source geometry字段{key}")
        _projection_value_equal(geometry["projection"][key], projection[key], key)
    source_pose = {
        "x": float(geometry["x"]),
        "y": float(geometry["y"]),
        "scale": float(geometry["scale"]),
        "rotation_deg": 0.0,
        "opacity": float(source["native_alpha"]) / 255.0,
        "expression_frame": int(source["native_identity"][3]),
    }
    return geometry, source_pose


def _pose(value: Any, label: str) -> dict[str, Any]:
    pose = _required_mapping(value, label)
    frame_value = pose.get("expression_frame", pose.get("frame"))
    required = {
        "x": pose.get("x"),
        "y": pose.get("y"),
        "scale": pose.get("scale"),
        "rotation_deg": pose.get("rotation_deg", 0.0),
        "opacity": pose.get("opacity", 1.0),
        "expression_frame": frame_value,
    }
    for key in ("x", "y", "scale", "rotation_deg", "opacity"):
        if not _finite_number(required[key]):
            _error(f"{label}.{key}缺失或不是有限数字")
    if not -4096 <= float(required["x"]) <= 4096 or not -4096 <= float(required["y"]) <= 4096:
        _error(f"{label}坐标超出安全范围")
    if not 0.01 <= float(required["scale"]) <= 8:
        _error(f"{label}.scale超出0.01..8安全范围")
    if not 0 <= float(required["opacity"]) <= 1:
        _error(f"{label}.opacity超出0..1安全范围")
    if isinstance(required["expression_frame"], bool) or not isinstance(
        required["expression_frame"], int
    ) or required["expression_frame"] < 0:
        _error(f"{label}.expression_frame必须是非负整数")
    return {
        "x": float(required["x"]),
        "y": float(required["y"]),
        "scale": float(required["scale"]),
        "rotation_deg": float(required["rotation_deg"]),
        "opacity": float(required["opacity"]),
        "expression_frame": int(required["expression_frame"]),
    }


def _pose_close(left: Mapping[str, Any], right: Mapping[str, Any], *, rounded: bool = False) -> bool:
    xy_tol = 1.0 if rounded else 1e-7
    scale_tol = 0.005 if rounded else 1e-7
    opacity_tol = (1.0 / 255.0) + 1e-3 if rounded else 1e-7
    return (
        _close(left["x"], right["x"], abs_tol=xy_tol)
        and _close(left["y"], right["y"], abs_tol=xy_tol)
        and _close(left["scale"], right["scale"], abs_tol=scale_tol)
        and _close(left["rotation_deg"], right["rotation_deg"], abs_tol=1e-7)
        and _close(left["opacity"], right["opacity"], abs_tol=opacity_tol)
        and left["expression_frame"] == right["expression_frame"]
    )


def _pose_json(pose: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "x": float(pose["x"]),
        "y": float(pose["y"]),
        "scale": float(pose["scale"]),
        "rotation_deg": float(pose["rotation_deg"]),
        "opacity": float(pose["opacity"]),
        "expression_frame": int(pose["expression_frame"]),
    }


def _round_half_away_from_zero(value: float) -> int:
    if value >= 0:
        return int(math.floor(value + 0.5))
    return int(math.ceil(value - 0.5))


def _inverse_editor_pose(
    *,
    source: Mapping[str, Any],
    source_geometry: Mapping[str, Any],
    source_pose: Mapping[str, Any],
    desired: Mapping[str, Any],
    metadata: Mapping[str, Any],
    runtime_camera: Sequence[float] | None = None,
) -> tuple[list[int], int, dict[str, Any]]:
    projection = source_geometry["projection"]
    source_native_scale = int(projection["native_scale"])
    native_z = float(projection["native_z"])
    source_camera = [float(value) for value in projection["camera"]]
    camera = [
        float(value) for value in (
            runtime_camera if runtime_camera is not None else source_camera
        )
    ]
    source_depth = native_z - source_camera[2]
    depth = native_z - camera[2]
    if source_depth <= 0 or depth <= 0:
        _error("source geometry depth无效，不能反演原生坐标")
    # The editor scale is measured from the source pose, whose projection used
    # source_depth.  When a BG/CG helper has moved the runtime camera, retain
    # the same canvas size by applying the actual-depth/source-depth ratio to
    # the target primitive RS value.
    desired_rs_float = (
        source_native_scale
        * float(desired["scale"])
        / float(source_pose["scale"])
        * depth
        / source_depth
    )
    desired_rs = _round_half_away_from_zero(desired_rs_float)
    if not 1 <= desired_rs <= 4000:
        _error("目标primitive scale超出已验证PrimSetRS安全范围")
    desired_factor = desired_rs / depth * STAGE_WIDTH / SOURCE_NATIVE_WIDTH
    if desired_factor <= 0:
        _error("目标投影factor无效")
    pivot_x, pivot_y = [float(value) for value in projection["native_pivot"]]
    width = float(metadata["width"])
    height = float(metadata["height"])
    offset_x = float(metadata["offset_x"])
    offset_y = float(metadata["offset_y"])
    projected_width = width * desired_factor
    projected_height = height * desired_factor
    desired_top = float(desired["y"]) - projected_height
    native_x_float = camera[0] + (
        ((float(desired["x"]) - STAGE_WIDTH / 2) / desired_factor)
        - (offset_x + width / 2 - pivot_x)
    ) / SOURCE_LOGICAL_X_SCALE
    native_y_float = camera[1] + (
        ((desired_top - STAGE_HEIGHT / 2) / desired_factor)
        - (offset_y - pivot_y)
    ) / SOURCE_LOGICAL_Y_SCALE
    native_xy = [
        _round_half_away_from_zero(native_x_float),
        _round_half_away_from_zero(native_y_float),
    ]
    if any(value < -2_000_000_000 or value > 2_000_000_000 for value in native_xy):
        _error("目标native XY超出HCB整数范围")
    projected = _project_with_primitive_scale(
        metadata=metadata,
        projection=projection,
        native_xy=native_xy,
        native_scale=desired_rs,
        runtime_camera=runtime_camera,
    )
    return native_xy, desired_rs, {
        "requested_primitive_scale": float(desired_rs_float),
        "primitive_scale": desired_rs,
        "factor": float(desired_factor),
        "camera": camera,
        "source_camera": source_camera,
        "runtime_camera_override": (
            list(camera) if runtime_camera is not None else None
        ),
        "source_depth": float(source_depth),
        "target_depth": float(depth),
        "projected": projected,
        "rounding": "half-away-from-zero-native-int",
    }


def _project_with_primitive_scale(
    *,
    metadata: Mapping[str, Any],
    projection: Mapping[str, Any],
    native_xy: Sequence[int | float],
    native_scale: int,
    runtime_camera: Sequence[float] | None = None,
) -> dict[str, Any]:
    native_z = float(projection["native_z"])
    camera = [
        float(value) for value in (
            runtime_camera if runtime_camera is not None else projection["camera"]
        )
    ]
    depth = native_z - camera[2]
    factor = float(native_scale) / depth * STAGE_WIDTH / SOURCE_NATIVE_WIDTH
    width = float(metadata["width"])
    height = float(metadata["height"])
    offset_x = float(metadata["offset_x"])
    offset_y = float(metadata["offset_y"])
    pivot_x, pivot_y = [float(value) for value in projection["native_pivot"]]
    center_x = STAGE_WIDTH / 2 + (
        offset_x + width / 2 - pivot_x
        + (float(native_xy[0]) - camera[0]) * SOURCE_LOGICAL_X_SCALE
    ) * factor
    top = STAGE_HEIGHT / 2 + (
        offset_y - pivot_y
        + (float(native_xy[1]) - camera[1]) * SOURCE_LOGICAL_Y_SCALE
    ) * factor
    projected_width = width * factor
    projected_height = height * factor
    bounds = [
        center_x - projected_width / 2,
        top,
        center_x + projected_width / 2,
        top + projected_height,
    ]
    return {
        "x": float(center_x),
        "y": float(top + projected_height),
        "scale": float(projected_height / STAGE_BASE_IMAGE_HEIGHT),
        "bounds": [float(value) for value in bounds],
        "native_xy": [int(native_xy[0]), int(native_xy[1])],
        "native_scale": int(native_scale),
    }


def _push(value: Any) -> bytes:
    if value is None:
        return b"\x08"
    if value is True:
        return b"\x09"
    if value is False:
        # The source compiler represents false/default as Nil in these native
        # calls; preserve that encoding rather than inventing a boolean opcode.
        return b"\x08"
    if isinstance(value, bool):
        _error("不能把bool作为原作参数")
    if isinstance(value, int):
        if -128 <= value <= 127:
            return b"\x0c" + struct.pack("<b", int(value))
        if -32768 <= value <= 32767:
            return b"\x0b" + struct.pack("<h", int(value))
        if -2147483648 <= value <= 2147483647:
            return b"\x0a" + struct.pack("<i", int(value))
        _error(f"原作整数参数超出i32：{value}")
    if isinstance(value, float) and math.isfinite(value):
        return b"\x0d" + struct.pack("<f", float(value))
    _error(f"不支持的原作参数类型：{value!r}")


def _arguments(values: Sequence[Any]) -> bytes:
    return b"".join(_push(value) for value in values)


def _call(target: int) -> bytes:
    if isinstance(target, bool) or not isinstance(target, int) or not 0 <= target <= 0xFFFFFFFF:
        _error(f"call target非法：{target!r}")
    return b"\x02" + struct.pack("<I", int(target))


def _syscall(index: int) -> bytes:
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 0xFFFF:
        _error(f"syscall index非法：{index!r}")
    return b"\x03" + struct.pack("<H", int(index))


def _trusted_wrapper(
    operation: Mapping[str, Any],
    source: Mapping[str, Any],
    clean_document: Any | None,
    active_document: Any | None,
    source_mode: str,
) -> dict[str, Any]:
    target_value = operation.get("wrapper_target", source.get("wrapper"))
    target = _integer(target_value, "wrapper_target")
    if source_mode == "synthetic-explicit":
        trusted = _required_mapping(operation.get("trusted_wrapper"), "trusted_wrapper")
        if int(trusted.get("target")) != target:
            _error("wrapper_target与trusted_wrapper.target不一致")
        return {
            "target": target,
            "identity": list(operation["trusted_wrapper"]["identity"]),
            "dispatcher_target": PORTRAIT_TARGET,
            "argument_count": 9,
            "verified": True,
        }
    if clean_document is None or active_document is None:
        _error("原作模式缺少active HCB")
    active_wrapper = _wrapper_info(active_document, target)
    clean_wrapper = _wrapper_info(clean_document, target)
    if active_wrapper["identity"] != clean_wrapper["identity"]:
        _error("clean/active HCB的wrapper身份不一致")
    active_wrapper["clean_verified"] = True
    return active_wrapper


def _syscall_profile(
    profile: Mapping[str, Any], name: str, *, required: bool = True
) -> dict[str, int] | None:
    value = profile.get("syscalls", {}).get(name)
    if not isinstance(value, Mapping):
        if required:
            _error(f"缺少已验证syscall {name}")
        return None
    index = value.get("index")
    args = value.get("args")
    if isinstance(index, bool) or not isinstance(index, int) or isinstance(args, bool) or not isinstance(args, int):
        _error(f"syscall {name} profile非法")
    if args != SYSCALL_SIGNATURES[name]:
        _error(f"syscall {name} args变化")
    return {"index": int(index), "args": int(args)}


def _record_call(
    calls: list[dict[str, Any]], *, kind: str, target: int | None,
    syscall_name: str | None, arguments: Sequence[Any], primitive: int | None = None,
) -> None:
    item: dict[str, Any] = {
        "kind": kind,
        "target": target,
        "syscall": syscall_name,
        "arguments": list(arguments),
    }
    if primitive is not None:
        item["primitive"] = int(primitive)
    calls.append(item)


def _commit_arguments(
    operation: Mapping[str, Any], action: str, *, method: str, duration: int
) -> tuple[list[Any], str]:
    supplied = operation.get("commit_arguments")
    if supplied is not None:
        values = _sequence(supplied, "commit_arguments", 3)
        if any(value is not None and not _finite_number(value) for value in values):
            _error("commit_arguments只能含数字或Nil")
        return list(values), "explicit-operation-override"
    if method == "fade" and action == "exit":
        return [duration, None, 0], "source-probe-4480-overall-alpha-xy-z-mode0"
    if action in {"enter", "expression"}:
        return [1, None, None], "source-corpus-immediate-apply-default"
    return [1, None, None], "source-corpus-immediate-apply-default"


def _validate_action_operation(
    operation: Mapping[str, Any],
    source: Mapping[str, Any],
    source_pose: Mapping[str, Any],
) -> tuple[str, str, int, bool, dict[str, Any], dict[str, Any], bool]:
    action = operation.get("action")
    if action not in {"transform", "enter", "move", "exit", "expression"}:
        _error("action只支持transform/enter/move/exit/expression")
    method = operation.get("method", "cut")
    if method not in {"cut", "linear", "fade"}:
        _error("method只支持cut/linear/fade")
    duration_value = operation.get("duration_ms", 0)
    if isinstance(duration_value, bool) or not isinstance(duration_value, int) or duration_value < 0 or duration_value > 600000:
        _error("duration_ms必须是0..600000的整数")
    duration = int(duration_value)
    if method == "fade" and duration == 0:
        # The exact MotionAlpha wrapper is only useful as a timed track.  A
        # zero-duration alpha edit uses the separate source-proven static
        # PrimSetAlpha path and is not called a fade.
        _error("fade动作必须提供正duration_ms")
    wait = operation.get("wait_for_completion", True)
    if not isinstance(wait, bool):
        _error("wait_for_completion必须是bool")
    if method == "linear" and duration <= 0:
        _error("linear动作必须提供正duration_ms")
    if method == "cut" and duration != 0:
        _error("cut动作的duration_ms必须为0")
    if action == "expression" and method != "cut":
        _error("expression只支持cut；表情沿原作5-byte CALL或allNil重登记")
    if action == "exit" and method == "linear":
        _error("exit的线性生命周期尚未闭合；使用fade或cut")
    if action == "exit" and method == "fade" and operation.get("wait_for_completion", True) is not True:
        _error("exit fade必须wait_for_completion=true，完成alpha后才可4479/4480清理")
    before_value = operation.get("before")
    if before_value is None:
        _error("operation.before是防止错误重登的必填基线")
    before = _pose(before_value, "before")
    after_value = operation.get("after")
    if after_value is None:
        if action == "exit":
            after = dict(before)
        else:
            _error("operation.after是动作目标的必填字段")
    else:
        after = _pose(after_value, "after")
    if not _pose_close(before, source_pose, rounded=True):
        _error("before不是source geometry的当前原作基线（允许的UI四舍五入范围之外）")
    if not _close(before["rotation_deg"], 0.0) or not _close(
        before["opacity"], source_pose["opacity"], abs_tol=(1.0 / 255.0) + 1e-3
    ):
        _error("before含未验证的rotation/opacity状态")
    if before["expression_frame"] != source_pose["expression_frame"]:
        _error("before.expression_frame与source native identity不一致")
    if action in {"transform", "move", "enter"}:
        if not _close(after["rotation_deg"], 0.0):
            _error("原作2D emitter只支持rotation=0")
        if after["expression_frame"] != before["expression_frame"]:
            _error("transform/enter/move不能同时修改expression_frame")
        if method == "linear" and not _close(after["opacity"], before["opacity"]):
            _error("linear同时改变XY/scale与alpha时需使用fade；两条运动证据不可混写")
        if action == "enter" and method == "fade" and after["opacity"] < 0:
            _error("enter fade目标alpha无效")
    elif action == "expression":
        if not _close(after["x"], before["x"]) or not _close(after["y"], before["y"]) or not _close(after["scale"], before["scale"]):
            _error("expression动作只能改变表情帧")
        if not _close(after["rotation_deg"], before["rotation_deg"]) or not _close(after["opacity"], before["opacity"]):
            _error("expression动作不能改变rotation/opacity")
    elif action == "exit":
        if not _close(after["x"], before["x"]) or not _close(after["y"], before["y"]) or not _close(after["scale"], before["scale"]):
            _error("exit emitter只注册/提交退出，不伪造几何")
        if not _close(after["rotation_deg"], before["rotation_deg"]) or after["expression_frame"] != before["expression_frame"]:
            _error("exit不能改变rotation或expression_frame")
        if method == "fade":
            if not _close(after["opacity"], 0.0):
                _error("exit fade的after.opacity必须为0")
        elif not (_close(after["opacity"], before["opacity"]) or _close(after["opacity"], 0.0)):
            _error("cut exit只接受原值或0作为UI退场目标")
    geometry_changed = not (
        _close(after["x"], before["x"])
        and _close(after["y"], before["y"])
        and _close(after["scale"], before["scale"])
    )
    if method == "fade" and action in {"transform", "move"} and geometry_changed:
        _error("fade仅开放alpha轨道；请把XY/scale放到独立transform动作")
    rounded_zero_edit = _pose_close(before, source_pose, rounded=True) and _pose_close(
        after, source_pose, rounded=True
    )
    opacity_changed = not _close(after["opacity"], before["opacity"])
    zero_edit = (
        (not geometry_changed and not opacity_changed and action != "expression")
        or (rounded_zero_edit and not opacity_changed)
    )
    return action, method, duration, wait, before, after, bool(zero_edit)


def _native_changes(
    *,
    source: Mapping[str, Any],
    source_geometry: Mapping[str, Any],
    source_pose: Mapping[str, Any],
    after: Mapping[str, Any],
    metadata: Mapping[str, Any],
    runtime_camera: Sequence[float] | None = None,
) -> dict[str, Any]:
    native_after, scale_after, inverse = _inverse_editor_pose(
        source=source,
        source_geometry=source_geometry,
        source_pose=source_pose,
        desired=after,
        metadata=metadata,
        runtime_camera=runtime_camera,
    )
    native_before = [int(_round_half_away_from_zero(value)) for value in source["native_xy"]]
    scale_before = int(source_geometry["projection"]["native_scale"])
    projected_after = inverse["projected"]
    return {
        "native_before": native_before,
        "native_after": native_after,
        "scale_before": scale_before,
        "scale_after": int(scale_after),
        "inverse": inverse,
        "projected_after": projected_after,
        "errors": {
            "x": float(projected_after["x"] - float(after["x"])),
            "y": float(projected_after["y"] - float(after["y"])),
            "scale": float(projected_after["scale"] - float(after["scale"])),
        },
    }


def _motion_start_from_operation(
    operation: Mapping[str, Any],
    *,
    source: Mapping[str, Any],
    source_geometry: Mapping[str, Any],
    source_pose: Mapping[str, Any],
    metadata: Mapping[str, Any],
    runtime_camera: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Resolve an optional compiled current pose for a linear motion.

    The verified 4406/4408 probes pass Nil in their source slots.  The native
    motion primitive treats that sentinel as "read the primitive's current
    value", which is the safest default when an earlier action in the same
    sentence has already changed the primitive.  ``motion_from_pose`` is an
    explicit fallback for a caller that has already compiled a trustworthy
    current state and needs deterministic numeric source slots.

    A caller may provide either native values (``native_xy`` plus
    ``primitive_scale``/``native_scale``) or an editor pose (``x``, ``y``,
    ``scale``).  In both forms this is only a motion source; the mandatory
    ``before`` baseline check remains unchanged.
    """

    supplied = operation.get("motion_from_pose")
    if supplied is None:
        return {
            "mode": "native-current-primitive-via-nil-08",
            "provided": False,
            "api_source": "None/current",
            "native_xy": [None, None],
            "primitive_scale": None,
        }
    pose_or_native = _required_mapping(supplied, "motion_from_pose")

    native_xy_value = pose_or_native.get("native_xy")
    if native_xy_value is None and (
        "native_x" in pose_or_native or "native_y" in pose_or_native
    ):
        native_xy_value = [
            pose_or_native.get("native_x"), pose_or_native.get("native_y")
        ]
    native_scale_value = pose_or_native.get(
        "primitive_scale",
        pose_or_native.get("native_scale", pose_or_native.get("native_rs")),
    )

    if native_xy_value is not None or native_scale_value is not None:
        if native_xy_value is None or native_scale_value is None:
            _error(
                "motion_from_pose的native形式必须同时提供native_xy和primitive_scale"
            )
        if "rotation_deg" in pose_or_native:
            if not _finite_number(pose_or_native["rotation_deg"]) or not _close(
                pose_or_native["rotation_deg"], 0.0
            ):
                _error("motion_from_pose含未支持的rotation_deg")
        frame_value = pose_or_native.get(
            "expression_frame", pose_or_native.get("frame")
        )
        if frame_value is not None:
            if isinstance(frame_value, bool) or not isinstance(frame_value, int):
                _error("motion_from_pose.expression_frame必须是非负整数")
            if frame_value != source_pose["expression_frame"]:
                _error("motion_from_pose.expression_frame不能切换native identity")
        native_xy_items = _sequence(native_xy_value, "motion_from_pose.native_xy", 2)
        if not all(_finite_number(value) for value in native_xy_items):
            _error("motion_from_pose.native_xy必须是有限数字")
        native_xy: list[int] = []
        for index, value in enumerate(native_xy_items):
            rounded = _round_half_away_from_zero(float(value))
            if not _close(value, rounded):
                _error(f"motion_from_pose.native_xy[{index}]必须是原生整数")
            if not -2_000_000_000 <= rounded <= 2_000_000_000:
                _error("motion_from_pose.native_xy超出HCB整数范围")
            native_xy.append(rounded)
        if not _finite_number(native_scale_value):
            _error("motion_from_pose.primitive_scale必须是有限数字")
        primitive_scale = _round_half_away_from_zero(float(native_scale_value))
        if not _close(native_scale_value, primitive_scale):
            _error("motion_from_pose.primitive_scale必须是原生整数")
        if not 1 <= primitive_scale <= 4000:
            _error("motion_from_pose.primitive_scale超出已验证PrimSetRS安全范围")
        return {
            "mode": "compiled-native-pose",
            "provided": True,
            "native_xy": native_xy,
            "primitive_scale": primitive_scale,
        }

    if not all(key in pose_or_native for key in ("x", "y", "scale")):
        _error(
            "motion_from_pose必须提供native_xy+primitive_scale，或editor x/y/scale"
        )
    merged_pose = dict(source_pose)
    for key in _POSE_FIELDS:
        if key in pose_or_native:
            merged_pose[key] = pose_or_native[key]
    if "frame" in pose_or_native and "expression_frame" not in pose_or_native:
        merged_pose["expression_frame"] = pose_or_native["frame"]
    motion_pose = _pose(merged_pose, "motion_from_pose")
    if not _close(motion_pose["rotation_deg"], 0.0):
        _error("motion_from_pose含未支持的rotation_deg")
    if motion_pose["expression_frame"] != source_pose["expression_frame"]:
        _error("motion_from_pose.expression_frame不能切换native identity")
    native_xy, primitive_scale, inverse = _inverse_editor_pose(
        source=source,
        source_geometry=source_geometry,
        source_pose=source_pose,
        desired=motion_pose,
        metadata=metadata,
        runtime_camera=runtime_camera,
    )
    return {
        "mode": "compiled-editor-pose",
        "provided": True,
        "pose": _pose_json(motion_pose),
        "native_xy": native_xy,
        "primitive_scale": primitive_scale,
        "inverse": inverse,
    }


def _call_fragment_for_geometry(
    *,
    action: str,
    method: str,
    duration: int,
    wait: bool,
    source: Mapping[str, Any],
    native: Mapping[str, Any],
    profile: Mapping[str, Any],
    calls: list[dict[str, Any]],
    motion_start: Mapping[str, Any] | None = None,
    append_wait: bool = True,
    force_absolute: bool = False,
) -> tuple[bytes, list[str]]:
    if action not in {"transform", "move", "enter"}:
        return b"", []
    primitives = ORIGINAL_ACTOR_PRIMITIVES[int(source["native_identity"][0])]
    before_xy = list(native["native_before"])
    after_xy = list(native["native_after"])
    before_rs = int(native["scale_before"])
    after_rs = int(native["scale_after"])
    xy_changed = before_xy != after_xy
    # An explicit move is an imperative target update.  The UI pose may be
    # rounded back to the imported baseline while a prior sentence already
    # moved the live primitive, so always write the requested XY target for
    # move; scale remains conditional and is never forced here.
    if action == "move":
        xy_changed = True
    scale_changed = before_rs != after_rs
    if force_absolute:
        xy_changed = True
        scale_changed = True
    if not xy_changed and not scale_changed:
        return b"", []
    output = bytearray()
    chain: list[str] = []
    # Enter/fade is intentionally two tracks: registration/commit starts the
    # new resource at alpha 0, then geometry is fixed absolutely before the
    # independent MotionAlpha track below.  Do not route XY/RS through a
    # timed motion wrapper or make its duration look like an alpha duration.
    if action == "enter" and method == "fade":
        effective_method = "cut"
    else:
        effective_method = "cut" if force_absolute and not (
            before_xy != after_xy or before_rs != after_rs
        ) else method
    if effective_method == "cut":
        for primitive in primitives:
            # A direct setter does not cancel a previously scheduled tween.
            # Take ownership only of changed channels on this actor's buffers.
            for changed, name in ((xy_changed, "MotionMoveStop"),
                                  (scale_changed, "MotionMoveS2Stop")):
                if not changed:
                    continue
                stop_profile = _syscall_profile(profile, name)
                assert stop_profile is not None
                output.extend(_arguments([int(primitive)]))
                output.extend(_syscall(stop_profile["index"]))
                _record_call(calls, kind="cancel-overridden-motion", target=None,
                    syscall_name=name, arguments=[int(primitive)], primitive=primitive)
                chain.append(name)
            if xy_changed:
                arguments = [int(primitive), int(after_xy[0]), int(after_xy[1])]
                output.extend(_arguments(arguments))
                output.extend(_call(_FUNCTION_4286))
                _record_call(
                    calls, kind="absolute-xy", target=_FUNCTION_4286,
                    syscall_name="PrimSetXY", arguments=arguments, primitive=primitive,
                )
                chain.append("function_4286_->PrimSetXY")
            if scale_changed:
                rs_profile = _syscall_profile(profile, "PrimSetRS")
                assert rs_profile is not None
                arguments = [int(primitive), 0, int(after_rs)]
                output.extend(_arguments(arguments))
                output.extend(_syscall(rs_profile["index"]))
                _record_call(
                    calls, kind="absolute-rs", target=None,
                    syscall_name="PrimSetRS", arguments=arguments, primitive=primitive,
                )
                chain.append("PrimSetRS")
        return bytes(output), chain
    # Clean 4277 initializes its locals with 08, and skips numeric conversion
    # only for 08 (0x4AE8A/0x4AE98). The old dump calls this "pushtrue"; it is
    # Nil, not VM True. Numeric motion_from_pose remains explicitly supported.
    motion_start = motion_start or {
        "mode": "native-current-primitive-via-nil-08",
        "api_source": "None/current",
        "native_xy": [None, None],
        "primitive_scale": None,
    }
    start_xy = list(motion_start.get("native_xy", [None, None]))
    if len(start_xy) != 2:
        _error("motion_start.native_xy必须是2项数组")
    start_rs = motion_start.get("primitive_scale")
    curve_value = 3
    for primitive in primitives:
        if xy_changed:
            arguments = [
                int(primitive), start_xy[0], start_xy[1],
                int(after_xy[0]), int(after_xy[1]), duration, curve_value,
                None, None, None,
            ]
            output.extend(_arguments(arguments))
            output.extend(_call(_FUNCTION_4406))
            _record_call(
                calls, kind="linear-xy", target=_FUNCTION_4406,
                syscall_name="MotionMove", arguments=arguments, primitive=primitive,
            )
            chain.append("function_4406_->function_4277_->MotionMove")
        if scale_changed:
            rs_arguments = [
                int(primitive), start_rs, int(after_rs),
                start_rs, int(after_rs), duration, curve_value,
                None, None, -1,
            ]
            output.extend(_arguments(rs_arguments))
            output.extend(_call(_FUNCTION_4408))
            _record_call(
                calls, kind="linear-rs", target=_FUNCTION_4408,
                syscall_name="MotionMoveS2", arguments=rs_arguments, primitive=primitive,
            )
            chain.append("function_4408_->MotionMoveS2")
    if wait and append_wait:
        output.extend(_arguments([None]))
        output.extend(_call(_WAIT_TARGET))
        _record_call(
            calls, kind="global-motion-wait", target=_WAIT_TARGET,
            syscall_name=None, arguments=[None],
        )
        chain.append("function_4486_(Nil)-global-motion-wait")
    return bytes(output), chain


def _alpha_byte(opacity: float) -> int:
    """Map editor opacity to the source's 0..255 target-alpha domain."""

    value = _round_half_away_from_zero(float(opacity) * 255.0)
    return max(0, min(255, value))


def _registration_arguments(
    source: Mapping[str, Any], *, action: str, method: str
) -> list[Any]:
    return _resolved_registration_arguments(source, action=action, method=method)


def _call_fragment_for_alpha(
    *,
    action: str,
    method: str,
    duration: int,
    wait: bool,
    source: Mapping[str, Any],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    profile: Mapping[str, Any],
    calls: list[dict[str, Any]],
) -> tuple[bytes, list[str]]:
    """Emit the exact eight-argument 4405/ MotionAlpha portrait pair."""

    if action == "expression" or method != "fade":
        return b"", []
    if action == "exit":
        start_alpha = _alpha_byte(before["opacity"])
        target_alpha = 0
    elif action == "enter":
        start_alpha = 0
        target_alpha = _alpha_byte(after["opacity"])
    else:
        start_alpha = _alpha_byte(before["opacity"])
        target_alpha = _alpha_byte(after["opacity"])
    if start_alpha == target_alpha and action not in {"enter", "exit"}:
        return b"", []
    motion_profile = _syscall_profile(profile, "MotionAlpha")
    assert motion_profile is not None
    primitives = ORIGINAL_ACTOR_PRIMITIVES[int(source["native_identity"][0])]
    output = bytearray()
    chain: list[str] = []
    # 4405 uses Nil for asynchronous/default controls, integer 1 for waiting.
    # The reverse control must stay Nil; VM True would request a reversal.
    wait_arguments = (None, 1 if wait else None)
    for primitive, internal_wait in zip(primitives, wait_arguments):
        arguments = [
            int(primitive), start_alpha, target_alpha, duration,
            internal_wait, None, None, None,
        ]
        output.extend(_arguments(arguments))
        output.extend(_call(_FUNCTION_4405))
        _record_call(
            calls, kind="fade-alpha", target=_FUNCTION_4405,
            syscall_name="MotionAlpha", arguments=arguments, primitive=primitive,
        )
        chain.append("function_4405_->MotionAlpha")
    return bytes(output), chain


def _call_fragment_for_static_alpha(
    *,
    action: str,
    method: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    source: Mapping[str, Any],
    profile: Mapping[str, Any],
    calls: list[dict[str, Any]],
) -> tuple[bytes, list[str]]:
    """Use only the source-proven two-argument PrimSetAlpha for cut edits."""

    if action not in {"transform", "move", "enter"} or method != "cut":
        return b"", []
    if _close(before["opacity"], after["opacity"]):
        return b"", []
    alpha_profile = _syscall_profile(profile, "PrimSetAlpha")
    assert alpha_profile is not None
    target_alpha = _alpha_byte(after["opacity"])
    output = bytearray()
    chain: list[str] = []
    for primitive in ORIGINAL_ACTOR_PRIMITIVES[int(source["native_identity"][0])]:
        arguments = [int(primitive), target_alpha]
        output.extend(_arguments(arguments))
        output.extend(_syscall(alpha_profile["index"]))
        _record_call(
            calls, kind="absolute-alpha", target=None,
            syscall_name="PrimSetAlpha", arguments=arguments, primitive=primitive,
        )
        chain.append("PrimSetAlpha")
    return bytes(output), chain


def _append_global_motion_wait(
    output: bytearray, calls: list[dict[str, Any]], chain: list[str]
) -> None:
    output.extend(_arguments([None]))
    output.extend(_call(_WAIT_TARGET))
    _record_call(
        calls, kind="global-motion-wait", target=_WAIT_TARGET,
        syscall_name=None, arguments=[None],
    )
    chain.append("function_4486_(Nil)-global-motion-wait")


def compile_portrait_action(
    clean: bytes,
    active: bytes,
    operation: Mapping[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    """Compile one safe native 2D action into an open bytes fragment.

    ``operation`` is deliberately Mapping-based so the main planner can pass
    its JSON plan object unchanged.  Production calls require the exact
    fingerprinted clean/active HCB pair.  Unit tests may opt into an explicit
    ``source_mode='synthetic'`` plus ``trusted_wrapper``; that mode never
    claims runtime verification and is not an implicit production fallback.
    """

    if not isinstance(operation, Mapping):
        _error("operation必须是Mapping")
    if type(clean) is not bytes or type(active) is not bytes:
        _error("clean和active必须是bytes")
    source_mode = operation.get("source_mode", "original-hcb")
    if source_mode == "synthetic":
        profile, active_document, _ = _synthetic_profile(operation)
        clean_document = None
        source_mode = "synthetic-explicit"
    elif source_mode == "original-hcb":
        clean_document, active_document, profile = _cached_source_pair(clean, active)
    else:
        _error("source_mode只能省略/指定original-hcb，或显式synthetic")

    source = _source_ref(operation)
    wrapper = _trusted_wrapper(
        operation, source, clean_document, active_document, source_mode
    )
    wrapper_identity = list(wrapper["identity"])
    if wrapper_identity[:3] != source["native_identity"][:3]:
        _error("wrapper_target与source_ref不是同一原作角色/模式/服装身份")
    source_geometry, source_pose = _source_geometry(source, operation.get("body_metadata"))
    metadata = _source_metadata(operation.get("body_metadata"))
    runtime_camera = _runtime_camera(operation)
    action, method, duration, wait, before, after, zero_edit = _validate_action_operation(
        operation, source, source_pose
    )
    restore_pose = operation.get("restore_pose_after_commit", False)
    if type(restore_pose) is not bool or (restore_pose and (action != "transform" or method != "cut")):
        _error("restore_pose_after_commit只允许cut transform")
    geometry_runtime_camera = (
        runtime_camera if action in {"transform", "move", "enter"} else None
    )
    after_geometry_is_source = (
        _close(after["x"], source_pose["x"], abs_tol=1.0)
        and _close(after["y"], source_pose["y"], abs_tol=1.0)
        and _close(after["scale"], source_pose["scale"], abs_tol=0.005)
    )
    native = _native_changes(
        source=source, source_geometry=source_geometry, source_pose=source_pose,
        after=source_pose if after_geometry_is_source else after,
        metadata=metadata,
        runtime_camera=geometry_runtime_camera,
    )
    native_geometry_changed = bool(
        action in {"transform", "move", "enter"}
        and (
            native["native_before"] != native["native_after"]
            or native["scale_before"] != native["scale_after"]
        )
    )
    if method == "fade" and native_geometry_changed:
        if action in {"transform", "move"}:
            _error(
                "transform/move的fade仍只支持alpha；runtime_camera或XY/scale几何修复请拆为cut/linear动作"
            )
    effective_zero_edit = bool(zero_edit and not native_geometry_changed)
    if method == "linear" and action in {"transform", "move", "enter"}:
        motion_start = _motion_start_from_operation(
            operation,
            source=source,
            source_geometry=source_geometry,
            source_pose=source_pose,
            metadata=metadata,
            runtime_camera=geometry_runtime_camera,
        )
    else:
        motion_start = {
            "mode": "not-used",
            "provided": operation.get("motion_from_pose") is not None,
            "native_xy": [None, None],
            "primitive_scale": None,
        }
    if action == "expression" and wrapper_identity[3] != after["expression_frame"]:
        _error("expression wrapper_target的identity frame必须等于after.expression_frame")
    if action != "expression" and wrapper_identity[3] != source["native_identity"][3]:
        _error("非expression动作不能切换wrapper表情frame")
    if action == "expression" and operation.get(
        "existing_expression_call", operation.get("preserve_original_expression_call", False)
    ):
        if operation.get("existing_expression_call") is not None and not isinstance(
            operation.get("existing_expression_call"), bool
        ):
            _error("existing_expression_call必须是bool")
        report = {
            "schema": SCHEMA,
            "emitter_id": EMITTER_ID,
            "passed": True,
            "runtime_verified": False,
            "writes_performed": False,
            "full_hcb_patched": False,
            "output_kind": "delegated-original-expression-call",
            "placement": "after-speaker-or-register-commit-before-print",
            "source_verification": dict(profile),
            "operation": {
                "actor": int(operation["actor"]), "action": action,
                "method": method, "duration_ms": duration,
                "wait_for_completion": wait,
                "runtime_camera": runtime_camera,
            },
            "lifecycle": {
                "kind": "preserve-existing-expression-call",
                "registration": "delegated",
                "commit": "delegated",
                "delegation": "preserve old 5-byte CALL replacement",
            },
            "geometry": {
                "source_editor_pose": _pose_json(source_pose),
                "before": _pose_json(before), "after": _pose_json(after),
                "geometry_changed": False, "zero_edit": True,
                "ui_zero_edit": bool(zero_edit),
                "native_geometry_changed": False,
                "runtime_camera_override": runtime_camera,
            },
            "calls": [],
            "call_chain": ["original expression 5-byte CALL replacement (delegated)"],
            "unsupported_boundaries": [
                "rotation_deg", "opacity/alpha/fade", "V3D", "full-HCB patch",
            ],
            "byte_count": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        }
        return b"", report

    calls: list[dict[str, Any]] = []
    output = bytearray()
    call_chain: list[str] = []
    lifecycle: dict[str, Any] = {"kind": "none", "registration": False, "commit": False}
    commit_args: list[Any] | None = None
    commit_args_source: str | None = None

    if action == "enter":
        bubble_mode = _bubble_mode(source)
        # Explicitly write even mode 0.  The replay occurs after the original
        # line's print/commit state may have consumed global889; relying on its
        # prior value would make a non-bubble re-entry inherit a bubble branch.
        bubble_arguments = [bubble_mode]
        output.extend(_arguments(bubble_arguments))
        output.extend(_call(BUBBLE_TARGET))
        _record_call(
            calls, kind="portrait-bubble-branch", target=BUBBLE_TARGET,
            syscall_name=None, arguments=bubble_arguments,
        )
        call_chain.append("function_4495_(bubble_mode)->global889")
        registration_arguments = _registration_arguments(
            source, action=action, method=method
        )
        output.extend(_arguments(registration_arguments))
        output.extend(_call(wrapper["target"]))
        _record_call(
            calls, kind="register-portrait", target=wrapper["target"],
            syscall_name=None, arguments=registration_arguments,
        )
        call_chain.append(f"wrapper_0x{int(wrapper['target']):X}->function_4477_")
        commit_args, commit_args_source = _commit_arguments(
            operation, action, method=method, duration=duration
        )
        output.extend(_arguments(commit_args))
        output.extend(_call(APPLY_PORTRAIT_TARGET))
        _record_call(
            calls, kind="apply-portrait", target=APPLY_PORTRAIT_TARGET,
            syscall_name=None, arguments=commit_args,
        )
        call_chain.append("function_4480_->function_4483_")
        lifecycle = {
            "kind": "enter",
            "registration": True,
            "registration_wrapper": int(wrapper["target"]),
            "registration_arguments": list(registration_arguments),
            "bubble_mode": bubble_mode,
            "bubble_replayed_before_wrapper": True,
            "registration_alpha_override": (
                0 if method == "fade" else None
            ),
            "commit": True,
            "commit_target": APPLY_PORTRAIT_TARGET,
            "commit_arguments": list(commit_args),
            "commit_arguments_source": commit_args_source,
            "does_not_clear_other_actors": True,
            "fade_evidence": (
                "enter sequence: register target alpha 0, 4480(1,None,None), absolute XY/RS, 4405->MotionAlpha(target,duration), 4486(Nil)"
                if method == "fade" else None
            ),
        }
    elif action == "exit":
        exit_mode = operation.get("exit_mode", 0)
        if exit_mode is not None and (isinstance(exit_mode, bool) or not isinstance(exit_mode, int)):
            _error("exit_mode必须是整数或Nil")
        clear_args = [int(source["native_identity"][0]), exit_mode]
        output.extend(_arguments(clear_args))
        output.extend(_call(CLEAR_PORTRAIT_TARGET))
        _record_call(
            calls, kind="clear-portrait", target=CLEAR_PORTRAIT_TARGET,
            syscall_name=None, arguments=clear_args,
        )
        call_chain.append("function_4479_->function_4478_")
        commit_args, commit_args_source = _commit_arguments(
            operation, action, method=method, duration=duration
        )
        output.extend(_arguments(commit_args))
        output.extend(_call(APPLY_PORTRAIT_TARGET))
        _record_call(
            calls, kind="apply-portrait", target=APPLY_PORTRAIT_TARGET,
            syscall_name=None, arguments=commit_args,
        )
        call_chain.append("function_4480_->function_4483_")
        lifecycle = {
            "kind": "exit",
            "registration": True,
            "clear_target": CLEAR_PORTRAIT_TARGET,
            "clear_arguments": clear_args,
            "commit": True,
            "commit_target": APPLY_PORTRAIT_TARGET,
            "commit_arguments": list(commit_args),
            "commit_arguments_source": commit_args_source,
            "does_not_clear_other_actors": True,
            "opacity_action": (
                "4480-overall-alpha-xy-z-mode0"
                if method == "fade" else "not-emitted-for-clear"
            ),
            "fade_evidence": (
                "source alpha probe: 4480(duration,None,0) then 4486(Nil)"
                if method == "fade" else None
            ),
        }
    elif action == "expression":
        nil_args = [None] * 9
        output.extend(_arguments(nil_args))
        output.extend(_call(wrapper["target"]))
        _record_call(
            calls, kind="expression-reregister-allNil", target=wrapper["target"],
            syscall_name=None, arguments=nil_args,
        )
        call_chain.append(f"wrapper_0x{int(wrapper['target']):X}->function_4477_(allNil)")
        commit_args, commit_args_source = _commit_arguments(
            operation, action, method=method, duration=duration
        )
        output.extend(_arguments(commit_args))
        output.extend(_call(APPLY_PORTRAIT_TARGET))
        _record_call(
            calls, kind="apply-expression", target=APPLY_PORTRAIT_TARGET,
            syscall_name=None, arguments=commit_args,
        )
        call_chain.append("function_4480_->function_4483_")
        lifecycle = {
            "kind": "expression-reregister-and-commit",
            "registration": True,
            "registration_wrapper": int(wrapper["target"]),
            "allNil_arguments": True,
            "commit": True,
            "commit_target": APPLY_PORTRAIT_TARGET,
            "commit_arguments": list(commit_args),
            "commit_arguments_source": commit_args_source,
        }

    geometry_fragment = b""
    geometry_motion_started = False
    should_emit_geometry = action in {"transform", "move", "enter"} and (
        not effective_zero_edit
        or native_geometry_changed
        or action in {"move", "enter"}
        or restore_pose
    )
    if should_emit_geometry:
        geometry_fragment, geometry_chain = _call_fragment_for_geometry(
            action=action, method=method, duration=duration,
            # A fade action may carry XY/RS tracks too.  Start both tracks
            # before the single global wait is appended below.
            wait=wait if method != "fade" else False,
            source=source, native=native, profile=profile, calls=calls,
            motion_start=motion_start,
            # Keep the wait at this compile level so XY and RS tracks share
            # exactly one 4486 barrier; the helper's optional tail is for
            # direct/private callers only.
            append_wait=False,
            force_absolute=action == "enter" or restore_pose,
        )
        output.extend(geometry_fragment)
        call_chain.extend(geometry_chain)
        geometry_motion_started = method == "linear" and bool(geometry_fragment)

    static_alpha_fragment, static_alpha_chain = _call_fragment_for_static_alpha(
        action=action, method=method, before=before, after=after,
        source=source, profile=profile, calls=calls,
    ) if not effective_zero_edit else (b"", [])
    output.extend(static_alpha_fragment)
    call_chain.extend(static_alpha_chain)

    alpha_fragment = b""
    if method == "fade" and action in {"transform", "move", "enter"}:
        alpha_fragment, alpha_chain = _call_fragment_for_alpha(
            action=action, method=method, duration=duration, wait=wait,
            source=source, before=before, after=after,
            profile=profile, calls=calls,
        )
        output.extend(alpha_fragment)
        call_chain.extend(alpha_chain)
    if geometry_motion_started and wait:
        _append_global_motion_wait(output, calls, call_chain)
    if method == "fade" and action in {"enter", "exit"} and wait:
        _append_global_motion_wait(output, calls, call_chain)
    if action == "exit" and method == "cut" and wait:
        # Even a cut uses a native short commit. In particular CG
        # replace_stage must finish retirement before changing the camera.
        _append_global_motion_wait(output, calls, call_chain)

    report = {
        "schema": SCHEMA,
        "emitter_id": EMITTER_ID,
        "passed": True,
        "runtime_verified": False,
        "writes_performed": False,
        "full_hcb_patched": False,
        "output_kind": "open-trampoline-fragment",
        "placement": "after-speaker-or-register-commit-before-print",
        "source_verification": dict(profile),
        "operation": {
            "actor": int(operation["actor"]), "action": action,
            "method": method, "duration_ms": duration,
            "wait_for_completion": wait,
            "runtime_camera": runtime_camera,
        },
        "geometry": {
            "source_editor_pose": _pose_json(source_pose),
            "before": _pose_json(before), "after": _pose_json(after),
            "geometry_changed": bool(
                (
                    not effective_zero_edit
                    or native_geometry_changed
                    or action in {"move", "enter"}
                )
                and action in {"transform", "move", "enter"}
            ),
            "zero_edit": bool(effective_zero_edit),
            "ui_zero_edit": bool(zero_edit),
            "native_geometry_changed": native_geometry_changed,
            "geometry_method": (
                "cut" if action == "enter" and method == "fade" else method
            ),
            "forced_after_commit": bool(action == "enter" or restore_pose),
            "explicit_move_xy": bool(action == "move"),
            "native_before": native["native_before"],
            "native_after": native["native_after"],
            "scale_before": native["scale_before"],
            "scale_after": native["scale_after"],
            "projection": native["projected_after"],
            "inverse": native["inverse"],
            "errors": native["errors"],
            "motion_start": motion_start,
            "runtime_camera_override": runtime_camera,
            "formula": "scene_portrait_preview_geometry bottom-center inverse; native XY + PrimSetRS",
        },
        "lifecycle": lifecycle,
        "calls": calls,
        "call_chain": call_chain,
        "unsupported_boundaries": [
            "rotation_deg remains rejected (4477 raw rotation slot not degree-verified)",
            "alpha/fade uses only source-proven PrimSetAlpha or 4405->MotionAlpha ABI",
            "enter+fade geometry is absolute cut before the independent alpha track; transform/move fade geometry mix remains rejected",
            "runtime_camera is inverse-only; no V3D/camera call is emitted",
            "V3D/depth motion remains rejected",
            "no full-HCB patch, file write, BIN write, or game launch",
            "function_4486_(Nil) wait is global and may observe other actor motion channels",
        ],
    }
    report["byte_count"] = len(output)
    report["sha256"] = hashlib.sha256(bytes(output)).hexdigest()
    return bytes(output), report


__all__ = [
    "EMITTER_ID",
    "FUNCTION_SIGNATURES",
    "ORIGINAL_ACTOR_PRIMITIVES",
    "OriginalPortraitActionError",
    "OriginalPortraitEmitterError",
    "SCHEMA",
    "SYSCALL_SIGNATURES",
    "compile_portrait_action",
    "source_cache_info",
    "verify_original_portrait_sources",
]

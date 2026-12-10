"""Emit minimal original BG/CG action bytes for the Hoshimemo HD target.

This module is intentionally a byte emitter, not an HCB compiler.  The caller
has already proved the sentence/speaker/register boundary and inserts the
returned bytes immediately before the original print call.  The original HCB
is therefore never rebuilt, shortened, or otherwise re-serialized here;
unknown functions and translated overlay bytes remain the caller's concern.

Only current-game resource *references* are accepted.  BIN payloads, paths,
and cross-game ``copy_hzc`` records are rejected rather than being read or
copied.  The target ABI and the generic native background/event-CG compilers
come from :mod:`hoshimemo_scene_hook`; this module only supplies the strict
operation contract and the in-memory clean/active compatibility gate.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
import hashlib
import re
import struct
from typing import Any

from .hcb import HcbDocument, HcbError, parse_bytes
from .hoshimemo_scene_hook import (
    HOSHIMEMO_SCENE_HOOK_ABI,
    HoshimemoSceneHookAbi,
    HoshimemoSceneHookError,
    _arguments,
    _call,
    _compile_event_visual,
    _compile_native_background,
    _require_function_entry,
)


ORIGINAL_VISUAL_ACTION_SCHEMA = "fvp-studio-v2.original-visual-action.v1"
SUPPORTED_KINDS = frozenset({"background", "cg"})
SUPPORTED_ACTIONS = frozenset({"show", "clear", "transition"})
SUPPORTED_METHODS = frozenset({"cut", "dissolve"})
SUPPORTED_FOCUS = frozenset({"sharp", "blur"})

# ``original_scene_import`` uses the same literal grammar for the Hoshimemo
# background table.  CG names are deliberately less semantic: their archive
# selector, not a friendly resource-name prefix, selects the loader branch.
_BACKGROUND_NAME = re.compile(r"^BG\d{3}_\d{3}b?$")
_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# The hook ABI predates this emitter and has no field for the scene-CG clear
# wrapper.  This target is used only after the trusted main planner explicitly
# promises a following restoreunderlying step; it is never a CG-only claim.
_CG_CLEAR_TARGET_BY_PROFILE: dict[str, int] = {
    "hoshimemo-hd-native-scene-hook-v1": 0x00D10C,
}

_RESOURCE_PLACEHOLDER = "__FVP_ORIGINAL_VISUAL_RESOURCE__"

_CLIENT_NODE_PROP_KEYS = frozenset(
    {"props", "node_props", "client_props", "client_node_props"}
)

_PATH_OR_PAYLOAD_KEYS = frozenset(
    {
        "archive_path",
        "source_path",
        "target_path",
        "resource_path",
        "payload",
        "resource_payload",
        "resource_bytes",
        "target_archive_name",
        "target_resource_name",
    }
)


class OriginalVisualActionError(HoshimemoSceneHookError):
    """Raised when an original visual action cannot be proven byte-safe."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _header_signature(document: HcbDocument) -> tuple[Any, ...]:
    """Return only fixed HCB header facts that must match clean/active."""

    header = document.header
    return (
        int(header.sysdesc_offset),
        int(header.entry_point),
        int(header.non_volatile_globals),
        int(header.volatile_globals),
        int(header.game_mode),
        int(header.game_mode_reserved),
        bytes(header.title_raw),
        tuple((int(item.args), bytes(item.raw_name)) for item in header.syscalls),
        int(header.custom_syscall_count),
    )


def _string_slot_is_compatible(
    clean: bytes,
    active: bytes,
    item: Any,
    clean_code_end: int,
) -> str:
    """Validate one translated slot without accepting a code-byte mutation.

    A translated active HCB may keep a fixed-width ``push_string`` or replace
    its first five bytes with an absolute overlay jump.  Both forms are
    observed in the existing overlay path.  Everything outside clean string
    slots is compared byte-for-byte by :func:`_validate_active_clean_prefix`.
    """

    start = int(item.offset)
    size = int(item.size)
    if start < 4 or start + size > clean_code_end or start + size > len(active):
        raise OriginalVisualActionError(
            f"clean/active 字符串槽 0x{start:X} 超出共同代码前缀"
        )
    raw = active[start : start + size]
    if len(raw) != size:
        raise OriginalVisualActionError(
            f"active 字符串槽 0x{start:X} 被截断"
        )
    if raw[0] == 0x0E:
        if size < 2 or raw[1] != int(item.raw[1]):
            raise OriginalVisualActionError(
                f"active 字符串槽 0x{start:X} 的固定宽度已改变"
            )
        return "fixed_width_string"
    if raw[0] == 0x06:
        if size < 5:
            raise OriginalVisualActionError(
                f"active 字符串槽 0x{start:X} 无法容纳五字节 overlay 跳转"
            )
        target = struct.unpack_from("<I", raw, 1)[0]
        if not clean_code_end <= target < len(active):
            raise OriginalVisualActionError(
                f"active 字符串槽 0x{start:X} 的 overlay 目标越出 active 尾部"
            )
        return "overlay_redirect"
    raise OriginalVisualActionError(
        f"active 字符串槽 0x{start:X} 不是固定宽度字符串或已验证 overlay 跳转"
    )


def _validate_active_clean_prefix_documents(
    clean: bytes,
    active: bytes,
    clean_document: HcbDocument,
    active_document: HcbDocument,
    expected_clean_sha256: str | None,
) -> dict[str, Any]:
    """Require the active HCB to be the clean HCB plus string overlays only."""

    if _header_signature(clean_document) != _header_signature(active_document):
        raise OriginalVisualActionError(
            "active/clean HCB header 或 syscall ABI 不匹配"
        )
    if clean_document.code_end != active_document.code_end:
        raise OriginalVisualActionError(
            "active/clean HCB 的共同代码尾不匹配"
        )
    code_end = int(clean_document.code_end)
    if len(active) < code_end or len(active) < len(clean):
        raise OriginalVisualActionError(
            "active HCB 没有覆盖 clean 代码/文件前缀"
        )

    allowed = bytearray(code_end)
    fixed_count = 0
    redirect_count = 0
    for item in clean_document.instructions:
        if item.opcode != 0x0E:
            continue
        start = int(item.offset)
        end = start + int(item.size)
        slot_kind = _string_slot_is_compatible(
            clean,
            active,
            item,
            code_end,
        )
        allowed[start:end] = b"\x01" * (end - start)
        if slot_kind == "fixed_width_string":
            fixed_count += 1
        else:
            redirect_count += 1

    for offset in range(4, code_end):
        if not allowed[offset] and clean[offset] != active[offset]:
            raise OriginalVisualActionError(
                f"active/clean 代码前缀在 0x{offset:X} 不匹配；"
                "只允许已验证字符串槽或 overlay 跳转差异"
            )

    clean_sha256 = _sha256(clean)
    if expected_clean_sha256 and clean_sha256.casefold() != str(expected_clean_sha256).casefold():
        raise OriginalVisualActionError(
            "clean HCB SHA-256 不是当前 HOSHIMEMO_SCENE_HOOK_ABI 的已验证源码"
        )

    return {
        "status": "matched",
        "header_match": True,
        "code_prefix_match": True,
        "clean_code_end": code_end,
        "active_code_end": int(active_document.code_end),
        "clean_file_size": len(clean),
        "active_file_size": len(active),
        "string_slots_checked": fixed_count + redirect_count,
        "fixed_width_string_slots": fixed_count,
        "overlay_redirect_slots": redirect_count,
        "clean_sha256": clean_sha256,
        "active_sha256": _sha256(active),
    }


@lru_cache(maxsize=2)
def _validate_active_clean_prefix(
    clean: bytes,
    active: bytes,
    expected_clean_sha256: str | None,
) -> tuple[HcbDocument, HcbDocument, dict[str, Any]]:
    """Parse and validate one clean/active pair, retaining at most two pairs."""

    try:
        clean_document = parse_bytes(clean, encoding="sjis")
        active_document = parse_bytes(active, encoding="gb18030")
    except (HcbError, TypeError, ValueError) as exc:
        raise OriginalVisualActionError(f"clean/active HCB 解析失败: {exc}") from exc
    prefix_report = _validate_active_clean_prefix_documents(
        clean,
        active,
        clean_document,
        active_document,
        expected_clean_sha256,
    )
    return clean_document, active_document, prefix_report


def _required_text(
    operation: Mapping[str, Any],
    key: str,
    *,
    required: bool,
) -> str:
    value = operation.get(key)
    if value is None or value == "":
        if required:
            raise OriginalVisualActionError(f"operation 缺少 {key}")
        return ""
    if not isinstance(value, str):
        raise OriginalVisualActionError(f"operation 的 {key} 必须是字符串")
    result = value.strip()
    if required and not result:
        raise OriginalVisualActionError(f"operation 缺少 {key}")
    return result


def _required_integer(
    operation: Mapping[str, Any],
    key: str,
    *,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    value = operation.get(key, default)
    if value is None or value == "":
        value = default
    if isinstance(value, bool):
        raise OriginalVisualActionError(f"operation 的 {key} 不能是布尔值")
    if isinstance(value, float) and not value.is_integer():
        raise OriginalVisualActionError(f"operation 的 {key} 必须是整数")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise OriginalVisualActionError(f"operation 的 {key} 必须是整数") from exc
    if result < minimum or (maximum is not None and result > maximum):
        bound = f"{minimum}–{maximum}" if maximum is not None else f">={minimum}"
        raise OriginalVisualActionError(
            f"operation 的 {key} 必须在 {bound} 范围内"
        )
    return result


def _validate_name(value: str, kind: str, field: str) -> str:
    if not value:
        raise OriginalVisualActionError(f"{kind} 的 {field} 不能为空")
    if value in {".", ".."} or "\\" in value or "/" in value or "\x00" in value:
        raise OriginalVisualActionError(f"{kind} 的 {field} 不能是路径")
    if kind == "background" and _BACKGROUND_NAME.fullmatch(value) is None:
        raise OriginalVisualActionError(
            f"{kind} 的 {field} 不是合法当前游戏资源名: {value!r}"
        )
    try:
        encoded = value.encode("cp932")
    except UnicodeEncodeError as exc:
        raise OriginalVisualActionError(
            f"{kind} 的 {field} 不能严格编码为 CP932: {value!r}"
        ) from exc
    if len(encoded) + 1 > 0xFF:
        raise OriginalVisualActionError(
            f"{kind} 的 {field} 超过 HCB 255 字节字符串字段"
        )
    return value


def _validate_archive_name(value: str, kind: str) -> str:
    if not value or _ARCHIVE_NAME.fullmatch(value) is None:
        raise OriginalVisualActionError(
            f"{kind} 的 archive_name 不是合法归档名: {value or '<空>'}"
        )
    return value.casefold()


def _push_cp932_string(value: str, field: str) -> bytes:
    """Encode a target resource name with the game's strict CP932 codec."""

    try:
        encoded = value.encode("cp932")
    except UnicodeEncodeError as exc:
        raise OriginalVisualActionError(
            f"{field} 不能严格编码为 CP932: {value!r}"
        ) from exc
    payload = encoded + b"\0"
    if len(payload) > 0xFF:
        raise OriginalVisualActionError(
            f"{field} 超过 HCB 255 字节字符串字段"
        )
    return bytes((0x0E, len(payload))) + payload


def _replace_compiler_resource_pushes(
    payload: bytes,
    resource_names: tuple[str, ...],
) -> bytes:
    """Keep the shared compiler's call/argument bytes, replacing its strings."""

    placeholder = _push_cp932_string(_RESOURCE_PLACEHOLDER, "内部资源占位符")
    result = bytes(payload)
    cursor = 0
    for resource_name in resource_names:
        start = result.find(placeholder, cursor)
        if start < 0:
            raise OriginalVisualActionError(
                "共享原生编译器没有返回预期的 resource push；拒绝重排字节"
            )
        replacement = _push_cp932_string(resource_name, "resource_name")
        result = result[:start] + replacement + result[start + len(placeholder) :]
        cursor = start + len(replacement)
    return result


def _validate_operation(operation: Mapping[str, Any]) -> dict[str, Any]:
    for key in _CLIENT_NODE_PROP_KEYS:
        value = operation.get(key)
        if isinstance(value, Mapping) and "restore_underlying" in value:
            raise OriginalVisualActionError(
                "restore_underlying 只能由可信 main planner 作为顶层 operation flag 提供；"
                "客户端节点 props 不得写入该控制项"
            )
    for key in _PATH_OR_PAYLOAD_KEYS:
        if key in operation and operation.get(key) not in (None, ""):
            raise OriginalVisualActionError(
                f"原作 visual emitter 不接受 {key}；只允许当前游戏 BIN 引用"
            )
    if str(operation.get("build_mode") or "").strip().casefold() in {
        "copy_hzc",
        "additive_resource",
        "external",
    }:
        raise OriginalVisualActionError(
            "原作 visual emitter 只接受当前游戏 direct_reference，不导入跨游戏 BIN"
        )
    if str(operation.get("source_kind") or "").strip().casefold() in {
        "external",
        "fvp_external",
        "other_game",
    }:
        raise OriginalVisualActionError(
            "原作 visual emitter 拒绝非当前游戏素材来源"
        )

    kind = _required_text(operation, "kind", required=True).casefold()
    if kind not in SUPPORTED_KINDS:
        raise OriginalVisualActionError(
            f"不支持的原作 visual kind: {kind or '<空>'}"
        )
    raw_action = _required_text(operation, "action", required=True).casefold()
    action = "clear" if raw_action == "hide" else raw_action
    if action not in SUPPORTED_ACTIONS:
        raise OriginalVisualActionError(
            f"不支持的原作 visual action: {raw_action or '<空>'}"
        )

    restore_underlying = operation.get("restore_underlying", False)
    if "restore_underlying" in operation and type(restore_underlying) is not bool:
        raise OriginalVisualActionError(
            "operation.restore_underlying 必须是布尔值；仅可信 main planner 可置 True"
        )
    if restore_underlying is True and not (kind == "cg" and action == "clear"):
        raise OriginalVisualActionError(
            "operation.restore_underlying=True 只允许用于 CG clear；"
            "客户端节点 props 不得写入该控制项"
        )

    method = str(operation.get("method", "cut") or "").strip().casefold()
    if method not in SUPPORTED_METHODS:
        raise OriginalVisualActionError(
            f"不支持的原作 visual transition method: {method or '<空>'}；"
            "不会静默丢弃转场"
        )
    focus = str(operation.get("focus", "sharp") or "").strip().casefold()
    if focus not in SUPPORTED_FOCUS:
        raise OriginalVisualActionError(
            f"不支持的原作 visual focus: {focus or '<空>'}"
        )
    if "wait_for_completion" not in operation or operation.get("wait_for_completion") is not True:
        raise OriginalVisualActionError(
            "原作 visual emitter 要求 wait_for_completion=True；不会静默忽略等待契约"
        )

    duration_ms = _required_integer(
        operation,
        "duration_ms",
        default=0,
        minimum=0,
        maximum=60000,
    )
    effective_duration_ms = duration_ms if method == "dissolve" else 0
    duration_ignored = method == "cut" and duration_ms != 0

    resource_name = _required_text(
        operation,
        "resource_name",
        required=action in {"show", "transition"},
    )
    archive_name = _required_text(
        operation,
        "archive_name",
        required=action in {"show", "transition"},
    )
    if resource_name:
        _validate_name(resource_name, kind, "resource_name")
    if archive_name:
        archive_name = _validate_archive_name(archive_name, kind)

    before_resource = _required_text(operation, "before_resource", required=False)
    if before_resource:
        _validate_name(before_resource, kind, "before_resource")
    if kind == "cg" and focus == "blur":
        raise OriginalVisualActionError(
            "CG 没有背景清晰/模糊层；focus=blur 不会被猜测或静默丢弃"
        )

    line_value = None
    for key in ("scene_line", "line_number", "original_line"):
        if key in operation and operation.get(key) not in (None, ""):
            line_value = _required_integer(
                operation,
                key,
                default=0,
                minimum=158,
                maximum=210,
            )
            break

    blur_candidates: list[tuple[str, str]] = []
    for key in (
        "runtime_blur_resource_name",
        "paired_blur_resource_name",
        "blur_resource_name",
        "paired_resource_name",
    ):
        if key in operation and operation.get(key) not in (None, ""):
            blur_candidates.append(
                (key, _required_text(operation, key, required=False))
            )

    paired_archive_name = ""
    paired = operation.get("paired")
    if paired not in (None, ""):
        if isinstance(paired, str):
            blur_candidates.append(("paired", paired.strip()))
            if not paired.strip():
                raise OriginalVisualActionError(
                    "paired blur resource_name 不能为空"
                )
        elif isinstance(paired, Mapping):
            for key in _PATH_OR_PAYLOAD_KEYS:
                if key in paired and paired.get(key) not in (None, ""):
                    raise OriginalVisualActionError(
                        f"原作 visual emitter 不接受 paired.{key}；只允许当前游戏 BIN 引用"
                    )
            paired_name = ""
            for key in (
                "resource_name",
                "runtime_blur_resource_name",
                "blur_resource_name",
                "paired_resource_name",
            ):
                if key in paired and paired.get(key) not in (None, ""):
                    value = _required_text(paired, key, required=False)
                    if paired_name and paired_name != value:
                        raise OriginalVisualActionError(
                            "paired 内的 blur resource_name 不一致"
                        )
                    paired_name = value
            if paired_name:
                blur_candidates.append(("paired.resource_name", paired_name))
            else:
                raise OriginalVisualActionError(
                    "paired Mapping 必须提供已验证的 blur resource_name"
                )
            paired_archive_name = _required_text(
                paired,
                "archive_name",
                required=False,
            )
        else:
            raise OriginalVisualActionError(
                "operation 的 paired 必须是 resource_name 字符串或 Mapping"
            )

    explicit_blur_resource_name = None
    explicit_blur_source = None
    for source, value in blur_candidates:
        if explicit_blur_resource_name and explicit_blur_resource_name != value:
            raise OriginalVisualActionError(
                "operation 提供了互相冲突的 paired blur resource_name"
            )
        explicit_blur_resource_name = value
        explicit_blur_source = source

    if kind != "background" and (
        explicit_blur_resource_name or paired_archive_name
    ):
        raise OriginalVisualActionError(
            "只有 background operation 可以提供 paired blur resource_name"
        )
    if explicit_blur_resource_name:
        _validate_name(
            explicit_blur_resource_name,
            "background",
            "paired blur resource_name",
        )
    if paired_archive_name:
        paired_archive_name = _validate_archive_name(
            paired_archive_name,
            "background",
        )
        if archive_name and paired_archive_name != archive_name:
            raise OriginalVisualActionError(
                "paired blur archive_name 与主 archive_name 不同；"
                "单一 generic selector 不会猜测跨归档路由"
            )

    blur_fallback_used = False
    runtime_blur_resource_name = explicit_blur_resource_name
    focus_resource_name = None
    focus_loader = None

    result = {
        "kind": kind,
        "raw_action": raw_action,
        "action": action,
        "method": method,
        "focus": focus,
        "duration_ms": duration_ms,
        "effective_duration_ms": effective_duration_ms,
        "duration_ignored": duration_ignored,
        "restore_underlying": restore_underlying is True,
        "requires_following_restore": (
            kind == "cg" and action == "clear" and restore_underlying is True
        ),
        "scene_wide_clear": (
            kind == "cg" and action == "clear" and restore_underlying is True
        ),
        "wait_for_completion": True,
        "resource_name": resource_name,
        "archive_name": archive_name,
        "before_resource": before_resource or None,
        # The wide Hoshimemo BG family uses the same pivot=500 branch as
        # BG012's original wrapper (clean 0xEF91: 1000 / 2). The default 425
        # belongs to the 2040px family and would crop a 2400px BG off-centre.
        "native_pivot_x": 500 if kind == "background" and operation.get("width") == 2400 else None,
        "runtime_blur_resource_name": None,
        "blur_resource_explicit": bool(explicit_blur_resource_name),
        "blur_resource_source": explicit_blur_source,
        "blur_fallback_used": False,
        "focus_resource_name": focus_resource_name,
        "focus_loader": focus_loader,
        "scene_line": line_value,
    }
    stage_camera = operation.get("stage_camera")
    if stage_camera is not None:
        if (kind != "background" or not isinstance(stage_camera, (list, tuple))
                or len(stage_camera) != 3
                or any(type(v) is not int or not -4096 <= v <= 4096 for v in stage_camera)):
            raise OriginalVisualActionError("stage_camera只允许背景内部恢复使用的3项原生整数镜头")
        result["stage_camera"] = list(stage_camera)
    if kind == "background" and action in {"show", "transition"}:
        if focus == "blur":
            if not explicit_blur_resource_name:
                raise OriginalVisualActionError(
                    "background focus=blur 必须提供 caller 已验证的 paired blur "
                    "resource_name；不会 fallback 到同一张图"
                )
            if explicit_blur_resource_name == resource_name:
                raise OriginalVisualActionError(
                    "background focus=blur 的 paired blur resource_name 必须与主资源不同；"
                    "不会把同一张图冒充模糊层"
                )
        if not runtime_blur_resource_name:
            runtime_blur_resource_name = resource_name
            blur_fallback_used = True
        result["runtime_blur_resource_name"] = runtime_blur_resource_name
        result["blur_fallback_used"] = blur_fallback_used
        result["focus_resource_name"] = (
            runtime_blur_resource_name if focus == "blur" else resource_name
        )
        result["focus_loader"] = (
            "generic_background_blur/function_4384_"
            if focus == "blur"
            else "generic_background_primary/function_4383_"
        )
    return result


def _call_record(
    target: int,
    argument_count: int,
    arguments: list[Any],
    *,
    label: str,
) -> dict[str, Any]:
    return {
        "label": label,
        "target": int(target),
        "target_hex": f"0x{int(target):X}",
        "argument_count": int(argument_count),
        "arguments": arguments,
    }


def _base_report(
    normalized: Mapping[str, Any],
    prefix_report: Mapping[str, Any],
    *,
    clean: bytes,
    active: bytes,
    payload: bytes,
) -> dict[str, Any]:
    return {
        "schema": ORIGINAL_VISUAL_ACTION_SCHEMA,
        "kind": normalized["kind"],
        "action": normalized["action"],
        "requested_action": normalized["raw_action"],
        "resource_name": normalized["resource_name"] or None,
        "archive_name": normalized["archive_name"] or None,
        "focus": normalized["focus"],
        "method": normalized["method"],
        "method_mapping": {
            "cut": "native transition duration=0",
            "dissolve": "native transition duration=duration_ms",
            "selected": normalized["method"],
        },
        "duration_ms": normalized["duration_ms"],
        "effective_duration_ms": normalized["effective_duration_ms"],
        "duration_ignored": normalized["duration_ignored"],
        "duration_semantics": (
            "cut maps to native duration=0; requested duration_ms has no effect"
            if normalized["duration_ignored"]
            else "native transition receives effective_duration_ms"
        ),
        "restore_underlying": normalized["restore_underlying"],
        "requires_following_restore": normalized["requires_following_restore"],
        "scene_wide_clear": normalized["scene_wide_clear"],
        "restore_control": "trusted_main_planner_top_level_only",
        "wait_for_completion": True,
        "before_resource": normalized["before_resource"],
        "runtime_blur_resource_name": normalized["runtime_blur_resource_name"],
        "blur_resource_explicit": normalized["blur_resource_explicit"],
        "blur_resource_source": normalized["blur_resource_source"],
        "blur_fallback_used": normalized["blur_fallback_used"],
        "focus_resource_name": normalized["focus_resource_name"],
        "focus_loader": normalized["focus_loader"],
        "resource_encoding": "cp932",
        "scene_line": normalized["scene_line"],
        "runtime_verified": False,
        "runtimefalse": True,
        "runtime_status": "not-executed",
        "output_kind": "emitbytes",
        "candidate_hcb": False,
        "writes_performed": False,
        "original_hcb_rebuilt": False,
        "unknown_functions_preserved": True,
        "input_clean_sha256": _sha256(clean),
        "input_active_sha256": _sha256(active),
        "active_clean_prefix": dict(prefix_report),
        "emitbytes": {
            "byte_count": len(payload),
            "sha256": _sha256(payload),
            "insertion_contract": "after verified speaker/register and before original print",
            "contains_dialogue": False,
            "contains_print_call": False,
            "contains_wait_call": False,
        },
        "original_wrapper_interaction": {
            "mode": "post_original_wrapper_preprocess_override",
            "original_preprocessing_runs": True,
            "original_transition_runs": True,
            "original_camera_runs": True,
            "original_clear_runs": True,
            "safe_internal_resource_push_replacement": False,
            "runtime_verified": False,
            "limitation": (
                "emitbytes 在原 CALL wrapper 完成后、print 前追加；原 wrapper 的"
                "primary/blur 资源准备及其 transition/camera/clear 仍会先执行，"
                "因此 basic 行为可能出现原始转场/预处理的一帧后再被新资源覆盖。"
            ),
        },
        "native_evidence": {
            "dump": "Hoshimemo_dump.txt",
            "encoding": "shift_jis",
            "source_range": [158, 210],
            "scope": "current Hoshimemo HD HCB only",
        },
    }


def _compile_background_action(
    active_document: HcbDocument,
    clean_document: HcbDocument,
    normalized: Mapping[str, Any],
    abi: HoshimemoSceneHookAbi,
) -> tuple[bytes, dict[str, Any]]:
    if normalized["action"] == "clear":
        raise OriginalVisualActionError(
            "当前 HOSHIMEMO_SCENE_HOOK_ABI 没有独立 background clear ABI；"
            "不会用 CG prepare、空资源或猜测的 wrapper 代替清场"
        )
    archive_name = str(normalized["archive_name"])
    selectors = dict(getattr(abi, "generic_background_archive_selectors", {}) or {})
    if archive_name not in selectors and archive_name != "graph.bin":
        raise OriginalVisualActionError(
            f"背景归档 {archive_name} 没有 ABI selector；不会按名字猜 mapping"
        )
    if archive_name == "graph.bin" and archive_name not in selectors:
        selectors[archive_name] = int(abi.generic_background_archive_selector)

    background: dict[str, Any] = {
        "build_mode": "generic_direct_reference",
        "resource_name": _RESOURCE_PLACEHOLDER,
        "runtime_blur_resource_name": _RESOURCE_PLACEHOLDER,
        "archive_name": archive_name,
        "entry_index": 0,
        "fit": "cover",
        "native_pivot_x": normalized["native_pivot_x"],
    }
    payload, compiler_report = _compile_native_background(
        active_document,
        background,
        int(normalized["effective_duration_ms"]),
        abi,
        analysis_document=clean_document,
    )
    payload = _replace_compiler_resource_pushes(
        payload,
        (
            str(normalized["resource_name"]),
            str(normalized["runtime_blur_resource_name"]),
        ),
    )
    generic = compiler_report.get("generic_background")
    if not isinstance(generic, Mapping):
        raise OriginalVisualActionError(
            "背景编译器未返回已验证 generic primary/blur 调用链"
        )
    tail = list(generic.get("tail_arguments") or [])
    primary_target = int(generic["primary_target"])
    blur_target = int(generic["blur_target"])
    dissolve = compiler_report.get("dissolve")
    if not isinstance(dissolve, Mapping):
        raise OriginalVisualActionError("背景编译器未返回已验证 dissolve 调用链")
    calls = [
        _call_record(
            primary_target,
            9,
            [normalized["resource_name"], *tail],
            label="generic_background_primary/function_4383_",
        ),
        _call_record(
            blur_target,
            9,
            [normalized["runtime_blur_resource_name"], *tail],
            label="generic_background_blur/function_4384_",
        ),
        _call_record(
            int(dissolve["target"]),
            int(dissolve["argument_count"]),
            list(dissolve["arguments"]),
            label="dissolve/function_4466_",
        ),
    ]
    stage_camera = normalized.get("stage_camera")
    if stage_camera is not None:
        # Source 4411 maintains globals 842..844 but schedules a 1ms motion;
        # 4410 stops that track and uses 4295 -> V3DSet without updating those
        # globals. Both are needed to restore physical AND inherited state.
        # Explicit fourth arg 0 avoids changing BG blur/alpha (4413).
        # Do this before 4466 can yield/render the new stage, not after it.
        camera_args = [*stage_camera, 0]
        camera_calls = []
        camera_bytes = b""
        for target, label in ((0x5465A, "restore-camera-state/function_4411_"),
                              (0x545F4, "settle-camera/function_4410_")):
            _require_function_entry(clean_document, target, 4, label,
                source_document=active_document)
            camera_bytes += _arguments(camera_args) + _call(target)
            camera_calls.append(_call_record(target, 4, camera_args, label=label))
        tail_bytes = _arguments(dissolve["arguments"]) + _call(int(dissolve["target"]))
        if not payload.endswith(tail_bytes):
            raise OriginalVisualActionError("背景转场尾部不匹配，拒绝猜测镜头恢复插入点")
        payload = payload[:-len(tail_bytes)] + camera_bytes + tail_bytes
        calls[-1:-1] = camera_calls
    compiler_report = dict(compiler_report)
    generic_report = dict(generic)
    generic_report["resource_name"] = normalized["resource_name"]
    generic_report["runtime_blur_resource_name"] = normalized[
        "runtime_blur_resource_name"
    ]
    generic_report["one_resource_reused_for_two_layers"] = (
        normalized["resource_name"] == normalized["runtime_blur_resource_name"]
    )
    compiler_report["generic_background"] = generic_report
    compiler_report["source_resource_name"] = normalized["resource_name"]
    compiler_report["resource_name"] = normalized["resource_name"]
    compiler_report["runtime_blur_resource_name"] = normalized[
        "runtime_blur_resource_name"
    ]
    compiler_report["operation_focus"] = normalized["focus"]
    compiler_report["focus_semantics"] = (
        "generic resolver emits both primary and blur layers; focus=sharp uses the "
        "primary push, while focus=blur uses the caller-verified resource at the "
        "generic blur/function_4384_ push"
    )
    compiler_report["blur_resource_was_explicit"] = normalized[
        "blur_resource_explicit"
    ]
    compiler_report["blur_fallback_used"] = normalized["blur_fallback_used"]
    compiler_report["focus_resource_name"] = normalized["focus_resource_name"]
    compiler_report["focus_loader"] = normalized["focus_loader"]
    compiler_report["call_chain"] = calls
    compiler_report["stage_camera"] = stage_camera
    compiler_report["camera_restore_before_transition"] = stage_camera is not None
    return payload, compiler_report


def _compile_cg_action(
    active_document: HcbDocument,
    clean_document: HcbDocument,
    normalized: Mapping[str, Any],
    operation: Mapping[str, Any],
    abi: HoshimemoSceneHookAbi,
) -> tuple[bytes, dict[str, Any]]:
    if normalized["action"] == "clear":
        if normalized["restore_underlying"] is not True:
            raise OriginalVisualActionError(
                "StageCGClear 默认拒绝：只有可信 main planner 顶层 "
                "operation.restore_underlying=True 才允许发射原生 scene-wide clear；"
                "证据链 function_861_ -> function_4399_(true) -> function_4482_(0) "
                "-> function_4389_ 会触及场景/角色/背景，function_4466_(selector=0) "
                "还是转场而非 immediate CG-only clear。"
                "function_4395_/4396_/4398_ 对 CG190/191 仅证明加载、切换/分组，"
                "没有只移除 CG primitive 与 glbflag、保留 BG/角色的闭合证据；"
                "请由 main 执行 restoreunderlying。"
            )
        clear_target = getattr(abi, "generic_event_visual_clear_target", None)
        if clear_target is None:
            clear_target = _CG_CLEAR_TARGET_BY_PROFILE.get(
                str(getattr(abi, "profile_id", ""))
            )
        dissolve_target = getattr(abi, "dissolve_target", None)
        if clear_target is None or dissolve_target is None:
            raise OriginalVisualActionError(
                "restore_underlying=True 但目标 profile 没有闭合的 CG clear ABI；"
                "需要 function_861_ + function_4466_(mode=0)"
            )
        _require_function_entry(
            clean_document,
            int(clear_target),
            0,
            "CG clear function_861_",
            source_document=active_document,
        )
        _require_function_entry(
            clean_document,
            int(dissolve_target),
            9,
            "CG clear exit function_4466_",
            source_document=active_document,
        )
        clear_arguments = (
            0,
            int(normalized["effective_duration_ms"]),
            *([None] * 7),
        )
        payload = _call(int(clear_target)) + _arguments(clear_arguments) + _call(
            int(dissolve_target)
        )
        report = {
            "build_mode": "direct_reference",
            "clear_semantics": "stage_cg_clear_with_following_restore",
            "surface_semantics": "CG-only after main restores underlying BG and roles",
            "restore_underlying": True,
            "requires_following_restore": True,
            "scene_wide_clear": True,
            "restore_owner": "trusted_main_planner",
            "clear_target": int(clear_target),
            "clear_target_hex": f"0x{int(clear_target):X}",
            "clear_side_effect_warning": (
                "function_861_ 的原作证据链会先执行 CG/场景准备与 function_4399_(true)、"
                "4482_(0)、4389_；它会触及/重置原生背景与角色状态，"
                "随后 function_4466_(selector=0) 才形成可见 CG 退出。"
                "main 必须紧接着 restoreunderlying 当前句 BG 与仍可见角色（含用户覆盖）。"
            ),
            "side_effects": {
                "native_background_or_stage": True,
                "native_roles": True,
                "native_cg": True,
                "evidence_chain": [
                    "function_861_",
                    "function_4399_(true)",
                    "function_4482_(0)",
                    "function_4389_",
                    "function_4466_(selector=0)",
                ],
            },
            "call_chain": [
                _call_record(
                    int(clear_target),
                    0,
                    [],
                    label="event_visual_clear/function_861_",
                ),
                _call_record(
                    int(dissolve_target),
                    9,
                    list(clear_arguments),
                    label="event_visual_clear_exit/function_4466_(selector=0)",
                ),
            ],
            "native_evidence": (
                "Hoshimemo_dump.txt function_861_ initstack 0；其证据链包含 "
                "function_4399_(true)、4482_(0)、4389_，并由 caller 的 "
                "function_4466_(0) 完成可见退出；该链不是 CG-only，"
                "故 requires_following_restore=True。"
            ),
        }
        return payload, report

    width = _required_integer(
        operation,
        "width",
        default=0,
        minimum=0,
        maximum=0x7FFFFFFF,
    )
    height = _required_integer(
        operation,
        "height",
        default=0,
        minimum=0,
        maximum=0x7FFFFFFF,
    )
    entry_index = _required_integer(
        operation,
        "entry_index",
        default=0,
        minimum=0,
        maximum=0x7FFFFFFF,
    )
    event_visual: dict[str, Any] = {
        "build_mode": "direct_reference",
        "resource_name": _RESOURCE_PLACEHOLDER,
        "archive_name": normalized["archive_name"],
        "entry_index": entry_index,
        "width": width,
        "height": height,
        "display_mode": str(operation.get("display_mode", "standard") or "standard"),
    }
    if "archive_selector" in operation and operation.get("archive_selector") not in (None, ""):
        event_visual["archive_selector"] = _required_integer(
            operation,
            "archive_selector",
            default=0,
            minimum=0,
            maximum=0x7FFFFFFF,
        )
    transform = operation.get("transform")
    if transform is not None:
        if not isinstance(transform, Mapping):
            raise OriginalVisualActionError("CG transform 必须是 Mapping")
        event_visual["transform"] = dict(transform)
    payload, compiler_report = _compile_event_visual(
        active_document,
        event_visual,
        int(normalized["effective_duration_ms"]),
        abi,
        analysis_document=clean_document,
    )
    payload = _replace_compiler_resource_pushes(
        payload,
        (str(normalized["resource_name"]),),
    )
    # The explicit layout (0) in 4395 sets global15=VM True (09), so 859 deliberately
    # skips its automatic transition. Commit the prepared scene explicitly:
    # 4466 performs 4482(0) and the CG190/191 stage transition. Without this,
    # a loaded CG is not a completed replace-stage operation.
    commit_target = abi.dissolve_target
    if commit_target is None:
        raise OriginalVisualActionError("CG replace-stage 缺少原生转场提交入口")
    _require_function_entry(clean_document, int(commit_target), 9,
        "CG replace-stage commit function_4466_", source_document=active_document)
    commit_arguments = [0, int(normalized["effective_duration_ms"]), *([None] * 7)]
    payload += _arguments(commit_arguments) + _call(int(commit_target))
    prepare = compiler_report.get("prepare")
    loader = compiler_report.get("loader")
    scale_override = compiler_report.get("scale_override")
    finish = compiler_report.get("finish")
    if not all(isinstance(value, Mapping) for value in (prepare, loader, scale_override, finish)):
        raise OriginalVisualActionError(
            "CG 编译器未返回完整 prepare/target/PrimSetRS/finish 调用链"
        )
    compiler_report = dict(compiler_report)
    compiler_report["source_resource_name"] = normalized["resource_name"]
    compiler_report["resource_name"] = normalized["resource_name"]
    compiler_report["call_chain"] = [
        _call_record(
            int(prepare["target"]),
            int(prepare["argument_count"]),
            [],
            label="event_visual_prepare/function_858_",
        ),
        _call_record(
            int(loader["target"]),
            int(loader["argument_count"]),
            [normalized["resource_name"], *list(loader["tail_arguments"])],
            label="event_visual_target/function_4395_",
        ),
        {
            "label": "PrimSetRS",
            "syscall_name": "PrimSetRS",
            "syscall_id": int(scale_override["syscall_id"]),
            "argument_count": int(scale_override["argument_count"]),
            "arguments": list(scale_override["arguments"]),
        },
        _call_record(
            int(finish["target"]),
            int(finish["argument_count"]),
            list(finish["arguments"]),
            label="event_visual_finish/function_859_",
        ),
    ]
    compiler_report["call_chain"].append(_call_record(
        int(commit_target), 9, commit_arguments,
        label="event_visual_explicit_commit/function_4466_"))
    compiler_report["explicit_stage_commit"] = True
    return payload, compiler_report


def compile_visual_action(
    clean: bytes,
    active: bytes,
    operation: Mapping[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    """Compile one original BG/CG action into an insertion-only byte block.

    ``clean`` and ``active`` are byte buffers, never paths.  The first return
    value is suitable for the main agent's ``emitbytes`` insertion point; it
    is not an HCB and must not be passed to an HCB reassembler as one.
    """

    if type(clean) is not bytes or type(active) is not bytes:
        raise OriginalVisualActionError("clean 和 active 必须是 bytes")
    if not isinstance(operation, Mapping):
        raise OriginalVisualActionError("operation 必须是 Mapping")
    normalized = _validate_operation(operation)

    abi = HOSHIMEMO_SCENE_HOOK_ABI
    clean_document, active_document, prefix_report = _validate_active_clean_prefix(
        clean,
        active,
        getattr(abi, "clean_source_sha256", None),
    )
    try:
        if normalized["kind"] == "background":
            payload, native_report = _compile_background_action(
                active_document,
                clean_document,
                normalized,
                abi,
            )
        else:
            payload, native_report = _compile_cg_action(
                active_document,
                clean_document,
                normalized,
                operation,
                abi,
            )
    except HoshimemoSceneHookError as exc:
        if isinstance(exc, OriginalVisualActionError):
            raise
        raise OriginalVisualActionError(str(exc)) from exc

    payload = bytes(payload)
    report = _base_report(
        normalized,
        prefix_report,
        clean=clean,
        active=active,
        payload=payload,
    )
    report["native"] = native_report
    report["call_chain"] = list(native_report.get("call_chain") or [])
    report["invocation"] = {
        "parameter_order": [
            "resource_name",
            "archive_name",
            "focus",
            "method",
            "effective_duration_ms",
            "wait_for_completion",
        ],
        "resource_name": normalized["resource_name"] or None,
        "archive_name": normalized["archive_name"] or None,
        "focus": normalized["focus"],
        "method": normalized["method"],
        "duration_ms": normalized["duration_ms"],
        "effective_duration_ms": normalized["effective_duration_ms"],
        "wait_for_completion": True,
        "restore_underlying": normalized["restore_underlying"],
        "before_resource": normalized["before_resource"],
        "call_chain": list(report["call_chain"]),
    }
    return payload, report


__all__ = [
    "ORIGINAL_VISUAL_ACTION_SCHEMA",
    "OriginalVisualActionError",
    "SUPPORTED_ACTIONS",
    "SUPPORTED_FOCUS",
    "SUPPORTED_KINDS",
    "SUPPORTED_METHODS",
    "compile_visual_action",
]

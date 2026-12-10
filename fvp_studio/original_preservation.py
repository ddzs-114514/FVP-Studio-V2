"""V1 preparation: preserve the original image; patch one audited operand.

This is NOT an exporter/installer for arbitrary ComfyUI workflows.  It accepts
immutable HCB bytes, re-derives evidence from the fingerprinted source, and
returns an explicitly non-installable memory candidate.  No path is opened.

Unknown calls, startup, branches, translated-string trampolines and V3D stay
in the original image.  We never reassemble them from preview nodes.  The
first supported edit changes a portrait wrapper's expression, with the same
actor/state/outfit and all nine forwarded arguments (including Nil) intact.
Preserving code is not proof of identical behaviour after an earlier edit.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import struct
from typing import Any, Sequence

from .hcb import parse_bytes
from .original_import import CLEAN_SHA256, MAX_HCB_BYTES, SUPPORTED
from .original_scene_import import (
    PORTRAIT_TARGET, SCENE_START_LINE, SCENE_END_LINE,
    _discover_portrait_wrappers, _extract_scene, _function_instructions,
    scene_line_range,
)


SCHEMA = "fvp-studio-v2.original-preservation.v1"


class OriginalPreservationError(ValueError):
    """An unsupported edit or mismatched original fails closed."""


@dataclass(frozen=True)
class ExpressionEdit:
    call_offset: int
    expected_target: int
    expression_frame: int


@dataclass(frozen=True)
class MemoryCandidate:
    payload: bytes
    report: dict[str, Any]


@dataclass(frozen=True)
class _Patch:
    offset: int
    expected: bytes
    replacement: bytes


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _integer(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise OriginalPreservationError(f"{label} 必须是非负整数（不接受自动转换）")
    return value


def _validate_source(active: bytes, clean: bytes, expected: str) -> None:
    if type(active) is not bytes or type(clean) is not bytes:
        raise OriginalPreservationError("只接受不可变的 HCB bytes，不接受路径或可变缓冲区")
    if not all(8 <= len(data) <= MAX_HCB_BYTES for data in (active, clean)):
        raise OriginalPreservationError("HCB 大小不在读取上限内")
    if (not isinstance(expected, str) or expected not in SUPPORTED
            or _sha(active) != expected or _sha(clean) != CLEAN_SHA256):
        raise OriginalPreservationError("源 HCB 指纹已变化或不属于已核对版本；请重新审查")


@lru_cache(maxsize=1)
def _verified_wrappers(clean: bytes):
    document = parse_bytes(clean, encoding="sjis")
    result = {}
    for target, identity in _discover_portrait_wrappers(document).items():
        body = _function_instructions(document, target)
        # Stronger than discovery: the ENTIRE function must be the literal
        # quartet, nine unchanged forwards, call and return; no hidden tail.
        if len(body) != 16 or body[0].operands != {"args": 9, "locals": 0}:
            continue
        if any(i.mnemonic not in {"push_i8", "push_i16", "push_i32"}
               or type(i.operands.get("value")) is not int for i in body[1:5]):
            continue
        if body[14].operands.get("target") != PORTRAIT_TARGET:
            continue
        end = body[-1].offset + body[-1].size
        raw = clean[target:end]
        # Ignore only the expression immediate. Everything else must match
        # when selecting an alternate wrapper, not merely its display label.
        signature = tuple((i.mnemonic, tuple(sorted(i.operands.items())))
                          for index, i in enumerate(body) if index != 4)
        result[target] = (identity, raw, signature)
    return result


def _context(active, clean, expected, first, last):
    _validate_source(active, clean, expected)
    first, last = scene_line_range(first, last)
    rows = _extract_scene(active, clean)[first - 1:last]
    wrappers = _verified_wrappers(clean)
    calls = {}
    for row in rows:
        for call in row["functions"]["source_ref"]["calls"]:
            offset = call["offset"]
            if offset in calls:
                raise OriginalPreservationError("同一原作调用被重复归属，拒绝生成")
            calls[offset] = (row["number"], call)
    return rows, wrappers, calls


def _options(active, wrappers, target):
    source = wrappers.get(target)
    if source is None:
        return {}
    identity, raw, signature = source
    if active[target:target + len(raw)] != raw:
        raise OriginalPreservationError("源立绘包装函数与 clean 证据不一致")
    options = {}
    for candidate, (other, other_raw, other_signature) in wrappers.items():
        if other[:3] != identity[:3] or other_signature != signature:
            continue
        if active[candidate:candidate + len(other_raw)] != other_raw:
            continue
        frame = other[3]
        if frame in options:
            raise OriginalPreservationError("同一表情存在多个包装入口，拒绝猜测")
        options[frame] = candidate
    return options


def inspect_original_preservation(
    active: bytes, clean: bytes, *, expected_hcb_sha256: str,
    start_line: int = SCENE_START_LINE, end_line: int = SCENE_END_LINE,
) -> dict[str, Any]:
    """Describe read-only preserved blocks and source-derived edit choices.

    Returned JSON is informational, not authority for a patch. The builder
    independently validates the source and edit allowlist again.
    """
    rows, wrappers, calls = _context(active, clean, expected_hcb_sha256, start_line, end_line)
    editable = []
    for offset, (line, call) in calls.items():
        if call.get("event_kind") != "portrait_show":
            continue
        options = _options(active, wrappers, call["target"])
        if options:
            editable.append({
                "line": line, "call_offset": offset, "expected_target": call["target"],
                "native_identity": list(wrappers[call["target"]][0]),
                "operation": "portrait.expression", "expression_frames": sorted(options),
                "forwarded_arguments": list(call["literal_arguments"]),
                "native_runtime_verified": False,
            })
    blocks = []
    for row in rows:
        start, end = row["source"]["start_offset"], row["source"]["end_offset"]
        blocks.append({
            "node_kind": "original.preserved", "line": row["number"],
            "source_sha256": expected_hcb_sha256, "start_offset": start, "end_offset": end,
            "span_sha256": _sha(active[start:end]),
            "call_offsets": [c["offset"] for c in row["functions"]["source_ref"]["calls"]],
            "policy": "retain-in-original-image", "reorder_allowed": False,
            "delete_allowed": False, "preview_executes_native_calls": False,
        })
    return {
        "schema": SCHEMA, "source_sha256": expected_hcb_sha256,
        "source_size": len(active),
        "range": {"start": rows[0]["number"], "end": rows[-1]["number"]},
        "preserved_blocks": blocks, "source_call_count": len(calls),
        "editable_calls": editable,
        "unsupported_policy": "retain-in-original-image-not-noop",
        "installable": False, "native_runtime_verified": False, "writes_performed": False,
    }


def _apply_equal_size_patches(source: bytes, patches: Sequence[_Patch]) -> bytes:
    """Internal byte invariant, never an arbitrary-patch public entry point."""
    ordered = sorted(patches, key=lambda item: item.offset)
    previous_end = 0
    for patch in ordered:
        _integer(patch.offset, "补丁位移")
        end = patch.offset + len(patch.expected)
        if (not patch.expected or len(patch.expected) != len(patch.replacement)
                or patch.offset < previous_end or end > len(source)):
            raise OriginalPreservationError("补丁越界、重叠或改变长度")
        if source[patch.offset:end] != patch.expected:
            raise OriginalPreservationError("补丁原字节不匹配")
        previous_end = end
    if not ordered:
        return source
    candidate = bytearray(source)
    for patch in ordered:
        candidate[patch.offset:patch.offset + len(patch.expected)] = patch.replacement
    restored = bytearray(candidate)
    for patch in ordered:
        restored[patch.offset:patch.offset + len(patch.expected)] = patch.expected
    if len(candidate) != len(source) or restored != source:
        raise OriginalPreservationError("白名单之外的原作字节发生变化")
    return bytes(candidate)


def build_original_candidate(
    active: bytes, clean: bytes, *, expected_hcb_sha256: str,
    edits: Sequence[ExpressionEdit] = (),
    start_line: int = SCENE_START_LINE, end_line: int = SCENE_END_LINE,
) -> MemoryCandidate:
    """Prepare a non-installable memory candidate, NOT workflow export.

    Only existing calls in the chosen source range may change expression.
    Their identity, nine operands, execution order and surrounding code stay
    untouched. Insert/delete/move, BG/CG replacement and V3D edits are absent
    intentionally; unsupported requests must not be silently ignored.
    """
    rows, wrappers, calls = _context(active, clean, expected_hcb_sha256, start_line, end_line)
    if not isinstance(edits, (list, tuple)):
        raise OriginalPreservationError("edits 必须是明确的修改列表")
    patches, details, seen = [], [], set()
    for edit in edits:
        if type(edit) is not ExpressionEdit:
            raise OriginalPreservationError("此阶段只接受表情调用修改；其他功能不能静默跳过")
        offset = _integer(edit.call_offset, "调用位移")
        target = _integer(edit.expected_target, "原包装目标")
        frame = _integer(edit.expression_frame, "表情帧")
        if offset in seen:
            raise OriginalPreservationError("一个调用只能修改一次；请先合并冲突")
        seen.add(offset)
        if offset not in calls:
            raise OriginalPreservationError("调用不在选定的原作句范围内")
        line, call = calls[offset]
        if call.get("event_kind") != "portrait_show" or call["target"] != target:
            raise OriginalPreservationError("调用不是已核对的立绘包装或目标已变化")
        options = _options(active, wrappers, target)
        if frame not in options:
            raise OriginalPreservationError("没有同角色、状态、服装且转发参数一致的原作表情入口")
        replacement_target = options[frame]
        expected = b"\x02" + struct.pack("<I", target)
        if active[offset:offset + 5] != expected:
            raise OriginalPreservationError("实际 CALL 指令与证据不一致")
        if replacement_target == target:
            continue
        patches.append(_Patch(offset, expected, b"\x02" + struct.pack("<I", replacement_target)))
        details.append({
            "operation": "portrait.expression", "line": line, "call_offset": offset,
            "old_target": target, "new_target": replacement_target,
            "old_identity": list(wrappers[target][0]),
            "new_identity": list(wrappers[replacement_target][0]),
            "forwarded_arguments": list(call["literal_arguments"]),
            "old_hex": expected.hex(), "new_hex": patches[-1].replacement.hex(),
        })
    payload = _apply_equal_size_patches(active, patches)
    changed_offsets = {p.offset for p in patches}
    untouched_calls = [c for offset, (_, c) in calls.items() if offset not in changed_offsets]
    untouched_ok = all(
        payload[c["offset"]:c["offset"] + 5] == active[c["offset"]:c["offset"] + 5]
        for c in untouched_calls
    )
    if not untouched_ok:
        raise OriginalPreservationError("未编辑的原作调用发生变化")
    descriptor = struct.unpack_from("<I", active)[0]
    header_ok = payload[:4] == active[:4] and payload[descriptor:] == active[descriptor:]
    if not header_ok:
        raise OriginalPreservationError("HCB 入口描述区发生变化")
    return MemoryCandidate(payload, {
        "schema": SCHEMA, "status": "memory-only-awaiting-runtime-review",
        "source_sha256": expected_hcb_sha256, "candidate_sha256": _sha(payload),
        "source_size": len(active), "candidate_size": len(payload),
        "range": {"start": rows[0]["number"], "end": rows[-1]["number"]},
        "requested_edits": len(edits), "effective_edits": len(patches),
        "edits": sorted(details, key=lambda item: item["call_offset"]),
        "checks": {
            "byte_identical_to_source": payload == active,
            "same_length": len(payload) == len(active),
            "outside_edit_windows_byte_identical": True,
            "untouched_source_calls_byte_identical": untouched_ok,
            "untouched_source_call_count": len(untouched_calls),
            "header_and_entry_descriptor_byte_identical": header_ok,
            "startup_rebuilt": False,
        },
        "unsupported_policy": "retain-in-original-image-not-noop",
        "installable": False, "native_runtime_verified": False, "writes_performed": False,
        "warnings": [
            "这不是工作流导出器；不能借此忽略工作流中其他未支持的编辑。",
            "原字节保留不等于修改后的运行行为已验证；游戏实测仍未完成。",
            "表情变化可能按原引擎规则延续到后续句，直到后续调用覆盖它。",
            "未支持的调用不可删除或重排；V3D、分支、等待和启动流程保持原位。",
        ],
    })

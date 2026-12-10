"""Fail-closed, memory-only text edits for an original HCB.

The ordinary :mod:`fvp_studio.hcb` builder is intentionally not used here.
Changing the length of a ``push_string`` would move every following code
address, which is unsafe for an original HCB containing opaque or
game-specific calls.  A replacement with the same encoded payload size is
written in place.  Every other replacement keeps the original address space:
the first five bytes of the source ``push_string`` become an absolute JMP to
an appended ``push_string`` + absolute JMP back to the original next
instruction.

This module accepts and returns immutable bytes only.  It never opens or
writes a path, never starts a game, and never changes the HCB header or
sysdesc.  A same-size verified translation may change only its validated
tail PUSHSTR bytes; a size-changing edit leaves the existing tail untouched
and appends a new stub after the physical EOF.  In both cases, bytes outside
the declared edit ranges are preserved exactly.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import struct
from typing import Any

from .hcb import HcbError, Instruction, normalize_encoding, parse_bytes
from .original_import import OriginalImportError, read_active_string


SCHEMA = "fvp-studio-v2.original-text-patch-report.v1"
PUSH_STRING_OPCODE = 0x0E
JMP_OPCODE = 0x06
JMP_SIZE = 5
MAX_STRING_PAYLOAD = 0xFF
MAX_U32 = 0xFFFFFFFF


class OriginalTextPatchError(HcbError):
    """Raised when an original-HCB text edit cannot be proven byte-safe."""


@dataclass(frozen=True)
class TextEdit:
    """One source-guarded replacement of an original PUSHSTR."""

    offset: int
    expected_text: str
    text: str
    source_slot_offset: int | None = None


@dataclass(frozen=True)
class _PreparedEdit:
    edit: TextEdit
    item: Instruction
    raw: bytes
    source_slot_raw: bytes
    old_payload: bytes
    new_payload: bytes
    return_offset: int
    source_slot_offset: int
    resolved_offset: int
    translated: bool


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fail(message: str) -> None:
    raise OriginalTextPatchError(message)


def _u32(value: int, label: str) -> bytes:
    if type(value) is not int or not 0 <= value <= MAX_U32:
        _fail(f"{label}超出 u32 范围: {value!r}")
    return struct.pack("<I", value)


def _jump(target: int) -> bytes:
    return bytes((JMP_OPCODE,)) + _u32(target, "JMP 地址")


def _validate_text_value(value: Any, label: str) -> str:
    if type(value) is not str:
        _fail(f"{label}必须是字符串")
    if "\x00" in value:
        _fail(f"{label}不能包含嵌入 NUL")
    return value


def _encode_text(value: str, encoding: str, label: str) -> bytes:
    try:
        encoded = value.encode(encoding)
    except UnicodeError as exc:
        raise OriginalTextPatchError(
            f"{label}不能按 {encoding} 无损编码: {value!r}"
        ) from exc
    if b"\x00" in encoded:
        _fail(f"{label}编码结果不能包含嵌入 NUL")
    payload = encoded + b"\x00"
    if len(payload) > MAX_STRING_PAYLOAD:
        _fail(
            f"{label}超过 PUSHSTR 的 1 字节长度字段: "
            f"{len(payload)}/{MAX_STRING_PAYLOAD} bytes"
        )
    return payload


def _decode_source_payload(payload: bytes, encoding: str, offset: int) -> str:
    """Decode text while allowing only trailing NUL padding."""

    if not payload or payload[-1] != 0:
        _fail(f"0x{offset:X} 的 PUSHSTR 没有合法的末尾 NUL")
    encoded = payload.rstrip(b"\x00")
    if b"\x00" in encoded:
        _fail(f"0x{offset:X} 的 PUSHSTR 含嵌入 NUL，不能视为文本")
    try:
        text = encoded.decode(encoding, errors="strict")
    except UnicodeError as exc:
        raise OriginalTextPatchError(
            f"0x{offset:X} 的 PUSHSTR 不是可按 {encoding} 无损解码的文本"
        ) from exc
    return text


def _read_pushstr_at(
    active: bytes,
    offset: int,
    encoding: str,
    *,
    limit: int | None,
    label: str,
) -> tuple[bytes, bytes, str, int]:
    """Read one strict PUSHSTR without treating arbitrary EOF bytes as text."""

    if offset < 4 or offset + 2 > len(active):
        _fail(f"{label} 0x{offset:X} 的 PUSHSTR 头部越界")
    if active[offset] != PUSH_STRING_OPCODE:
        _fail(f"{label} 0x{offset:X} 不是 PUSHSTR")
    length = active[offset + 1]
    if length < 1:
        _fail(f"{label} 0x{offset:X} 的 PUSHSTR 长度无效")
    end = offset + 2 + length
    if end > len(active) or (limit is not None and end > limit):
        _fail(f"{label} 0x{offset:X} 的 PUSHSTR 被截断或越过安全边界")
    raw = bytes(active[offset:end])
    payload = raw[2:]
    text = _decode_source_payload(payload, encoding, offset)
    return raw, payload, text, end


def _prepare_edit(
    active: bytes,
    document: Any,
    by_offset: dict[int, Instruction],
    boundaries: set[int],
    edit: Any,
    encoding: str,
) -> _PreparedEdit:
    if type(edit) is not TextEdit:
        _fail("edits 只能包含 TextEdit")
    if type(edit.offset) is not int:
        _fail("TextEdit.offset 必须是整数")
    offset = edit.offset
    if offset < 4:
        _fail(f"TextEdit.offset 不在 HCB 可寻址范围: 0x{offset:X}")
    expected_text = _validate_text_value(edit.expected_text, "expected_text")
    new_text = _validate_text_value(edit.text, "text")

    requested_source_slot = edit.source_slot_offset
    if requested_source_slot is not None and type(requested_source_slot) is not int:
        _fail("TextEdit.source_slot_offset 必须是整数或 None")
    source_slot_offset = offset if requested_source_slot is None else requested_source_slot
    if source_slot_offset < 4 or source_slot_offset >= document.code_end:
        if requested_source_slot is None and offset >= document.code_end:
            _fail(
                f"TextEdit.offset 0x{offset:X} 位于 code_end 之后；"
                "编辑尾部 translated PUSHSTR 必须提供 source_slot_offset"
            )
        _fail(f"source_slot_offset 不在 HCB 代码区: 0x{source_slot_offset:X}")

    item = by_offset.get(source_slot_offset)
    if item is None:
        _fail(f"0x{source_slot_offset:X} 不是已解析的 code 指令边界")
    if item.warning:
        _fail(f"0x{source_slot_offset:X} 的 source 指令带解析警告，拒绝编辑")

    source_slot_raw = bytes(item.raw)
    if active[source_slot_offset : source_slot_offset + len(source_slot_raw)] != source_slot_raw:
        _fail(f"0x{source_slot_offset:X} 的 source 指令字节与解析结果不一致")

    if item.opcode == PUSH_STRING_OPCODE:
        if source_slot_offset != offset:
            _fail(
                f"source_slot_offset 0x{source_slot_offset:X} 是直接 PUSHSTR；"
                f"必须与 TextEdit.offset 0x{offset:X} 相同"
            )
        raw, payload, source_text, raw_end = _read_pushstr_at(
            active,
            offset,
            encoding,
            limit=document.code_end,
            label="源",
        )
        if len(raw) < JMP_SIZE or raw != source_slot_raw:
            _fail(f"0x{offset:X} 的 PUSHSTR 指令不足五字节或长度字段不一致")
        if source_text != expected_text:
            _fail(
                f"0x{offset:X} 的原文不匹配: "
                f"expected {expected_text!r}, found {source_text!r}"
            )
        return_offset = raw_end
        if return_offset >= document.code_end or return_offset not in boundaries:
            _fail(
                f"0x{offset:X} 的原 PUSHSTR 后没有可证明的原始指令边界: "
                f"0x{return_offset:X}"
            )
        new_payload = _encode_text(new_text, encoding, f"0x{offset:X} 的新文本")
        return _PreparedEdit(
            edit=edit,
            item=item,
            raw=raw,
            source_slot_raw=source_slot_raw,
            old_payload=payload,
            new_payload=new_payload,
            return_offset=return_offset,
            source_slot_offset=source_slot_offset,
            resolved_offset=offset,
            translated=False,
        )

    if item.opcode != JMP_OPCODE or requested_source_slot is None:
        _fail(f"0x{offset:X} 不是可编辑的 PUSHSTR 文本指令")
    if len(source_slot_raw) != JMP_SIZE or source_slot_raw[0] != JMP_OPCODE:
        _fail(f"0x{source_slot_offset:X} 的 source JMP 不是完整五字节指令")
    translation_target = struct.unpack_from("<I", source_slot_raw, 1)[0]
    descriptor_end = len(active) - len(document.header.trailing)
    if not document.code_end <= descriptor_end <= len(active):
        _fail("HCB sysdesc/descriptor 边界无法验证")
    if translation_target < descriptor_end or translation_target >= len(active):
        _fail(
            f"0x{source_slot_offset:X} 的 translation JMP 未指向 descriptor 之后的尾部: "
            f"0x{translation_target:X}"
        )
    if translation_target != offset:
        _fail(
            f"source_slot_offset 0x{source_slot_offset:X} 的 translation JMP "
            f"目标为 0x{translation_target:X}，与 TextEdit.offset 0x{offset:X} 不同"
        )

    try:
        trusted_text, resolved_offset = read_active_string(
            active,
            source_slot_offset,
            encoding,
        )
    except OriginalImportError as exc:
        raise OriginalTextPatchError(
            f"0x{source_slot_offset:X} 的 active translation 不能通过 "
            "original_import.read_active_string 校验"
        ) from exc
    if resolved_offset != translation_target or trusted_text != expected_text:
        _fail(
            f"0x{source_slot_offset:X} 的可信 translation 文本或目标不匹配: "
            f"target=0x{resolved_offset:X}, text={trusted_text!r}"
        )

    raw, payload, source_text, raw_end = _read_pushstr_at(
        active,
        translation_target,
        encoding,
        limit=None,
        label="尾部",
    )
    if source_text != expected_text:
        _fail(
            f"0x{translation_target:X} 的尾部原文不匹配: "
            f"expected {expected_text!r}, found {source_text!r}"
        )
    if raw_end + JMP_SIZE > len(active) or active[raw_end] != JMP_OPCODE:
        _fail(
            f"0x{translation_target:X} 的尾部 PUSHSTR 后没有直接五字节 JMP 回原 code"
        )
    return_offset = struct.unpack_from("<I", active, raw_end + 1)[0]
    return_item = by_offset.get(return_offset)
    if (
        return_offset < source_slot_offset + JMP_SIZE
        or return_offset >= document.code_end
        or return_offset not in boundaries
        or return_item is None
        or return_item.warning
    ):
        _fail(
            f"0x{translation_target:X} 的尾部 JMP 没有指向可验证的原 code boundary: "
            f"0x{return_offset:X}"
        )
    new_payload = _encode_text(new_text, encoding, f"0x{offset:X} 的新文本")
    return _PreparedEdit(
        edit=edit,
        item=item,
        raw=raw,
        source_slot_raw=source_slot_raw,
        old_payload=payload,
        new_payload=new_payload,
        return_offset=return_offset,
        source_slot_offset=source_slot_offset,
        resolved_offset=translation_target,
        translated=True,
    )


def _control_flow_references(document: Any) -> list[dict[str, Any]]:
    """Collect absolute references whose layout is proven by ``hcb.py``."""

    references: list[dict[str, Any]] = []
    for item in document.instructions:
        if item.opcode in (0x02, 0x06, 0x07):
            references.append(
                {
                    "kind": item.mnemonic,
                    "offset": int(item.offset),
                    "target": int(item.operands.get("target", -1)),
                }
            )
        elif item.address_role == "thread_start_function_pointer":
            references.append(
                {
                    "kind": "thread_start_function_pointer",
                    "offset": int(item.offset),
                    "target": int(item.operands.get("value", -1)),
                }
            )
    return references


def _reject_interior_targets(
    document: Any,
    prepared: Sequence[_PreparedEdit],
    references: Sequence[dict[str, Any]],
) -> None:
    ranges: list[tuple[int, int, str]] = [
        (
            item.source_slot_offset,
            item.source_slot_offset + JMP_SIZE,
            "五字节覆盖窗口",
        )
        for item in prepared
    ]
    for item in prepared:
        if (
            item.edit.text != item.edit.expected_text
            and item.new_payload != item.old_payload
            and len(item.new_payload) == len(item.old_payload)
        ):
            ranges.append(
                (
                    item.resolved_offset,
                    item.resolved_offset + len(item.raw),
                    "原地文本替换范围",
                )
            )
    entry_point = int(document.header.entry_point)
    for start, end, label in ranges:
        if start < entry_point < end:
            _fail(
                f"HCB entry_point 0x{entry_point:X} 落入 0x{start:X} 的{label}"
            )
        for reference in references:
            target = int(reference["target"])
            if start < target < end:
                _fail(
                    f"{reference['kind']} @0x{int(reference['offset']):X} "
                    f"指向 0x{start:X} 的{label}内部"
                )


def _ranges_overlap(
    left_start: int,
    left_end: int,
    right_start: int,
    right_end: int,
) -> bool:
    return left_start < right_end and right_start < left_end


def _reject_overlaps(prepared: Sequence[_PreparedEdit]) -> None:
    ordered = sorted(prepared, key=lambda item: item.edit.offset)
    seen_offsets: set[int] = set()
    seen_source_slots: set[int] = set()
    for index, item in enumerate(ordered):
        offset = item.edit.offset
        if offset in seen_offsets:
            _fail(f"重复的 TextEdit.offset: 0x{offset:X}")
        seen_offsets.add(offset)
        if item.source_slot_offset in seen_source_slots:
            _fail(f"重复的 source_slot_offset: 0x{item.source_slot_offset:X}")
        seen_source_slots.add(item.source_slot_offset)
        source_start = item.source_slot_offset
        source_end = source_start + JMP_SIZE
        resolved_start = item.resolved_offset
        resolved_end = resolved_start + len(item.raw)
        for previous in ordered[:index]:
            previous_source_start = previous.source_slot_offset
            previous_source_end = previous_source_start + JMP_SIZE
            previous_resolved_start = previous.resolved_offset
            previous_resolved_end = previous_resolved_start + len(previous.raw)
            if _ranges_overlap(
                source_start,
                source_end,
                previous_source_start,
                previous_source_end,
            ):
                _fail(f"TextEdit 的五字节覆盖窗口重叠: 0x{offset:X}")
            if _ranges_overlap(
                resolved_start,
                resolved_end,
                previous_resolved_start,
                previous_resolved_end,
            ):
                _fail(f"TextEdit 的原始 PUSHSTR 范围重叠: 0x{offset:X}")
            if _ranges_overlap(
                source_start,
                source_end,
                previous_resolved_start,
                previous_resolved_end,
            ) or _ranges_overlap(
                previous_source_start,
                previous_source_end,
                resolved_start,
                resolved_end,
            ):
                _fail(f"TextEdit 的 source/文本范围重叠: 0x{offset:X}")


def _outside_ranges_equal(
    source: bytes,
    candidate: bytes,
    changed_ranges: Sequence[tuple[int, int]],
) -> bool:
    cursor = 0
    for start, end in sorted(changed_ranges):
        if source[cursor:start] != candidate[cursor:start]:
            return False
        cursor = end
    return source[cursor:] == candidate[cursor : len(source)]


def _merge_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _diff_ranges(source: bytes, candidate: bytes) -> list[tuple[int, int]]:
    if len(candidate) < len(source):
        _fail("candidate 不能短于 active")
    ranges: list[tuple[int, int]] = []
    index = 0
    common_size = len(source)
    while index < common_size:
        if source[index] == candidate[index]:
            index += 1
            continue
        start = index
        index += 1
        while index < common_size and source[index] != candidate[index]:
            index += 1
        ranges.append((start, index))
    if len(candidate) > len(source):
        ranges.append((len(source), len(candidate)))
    return ranges


def _ranges_cover(
    changed_ranges: Sequence[tuple[int, int]],
    allowed_ranges: Sequence[tuple[int, int]],
) -> bool:
    allowed = _merge_ranges(allowed_ranges)
    return all(
        any(start >= allowed_start and end <= allowed_end for allowed_start, allowed_end in allowed)
        for start, end in changed_ranges
    )


def _detail_base(prepared: _PreparedEdit) -> dict[str, Any]:
    edit = prepared.edit
    return {
        "offset": int(edit.offset),
        "offset_hex": f"0x{edit.offset:X}",
        "source_slot_offset": prepared.source_slot_offset,
        "source_slot_offset_hex": f"0x{prepared.source_slot_offset:X}",
        "resolved_text_offset": prepared.resolved_offset,
        "resolved_text_offset_hex": f"0x{prepared.resolved_offset:X}",
        "translated_source": prepared.translated,
        "expected_text": edit.expected_text,
        "text": edit.text,
        "old_payload_bytes": len(prepared.old_payload),
        "new_payload_bytes": len(prepared.new_payload),
        "old_instruction_bytes": len(prepared.raw),
        "return_offset": prepared.return_offset,
        "return_offset_hex": f"0x{prepared.return_offset:X}",
        "source_hex": prepared.raw.hex(" "),
        "source_slot_hex": prepared.source_slot_raw.hex(" "),
        "patch_window": [
            prepared.source_slot_offset,
            prepared.source_slot_offset + JMP_SIZE,
        ],
        "patch_window_hex": [
            f"0x{prepared.source_slot_offset:X}",
            f"0x{prepared.source_slot_offset + JMP_SIZE:X}",
        ],
    }


def build_text_candidate(
    active: bytes,
    edits: Sequence[TextEdit],
    *,
    encoding: str = "gb18030",
) -> tuple[bytes, dict[str, Any]]:
    """Build an in-memory original-HCB text candidate.

    ``active`` must be the exact HCB whose offsets are being edited.  A normal
    edit is checked against the decoded source PUSHSTR at ``offset``.  For a
    verified hidden translation, ``offset`` is the resolved tail PUSHSTR and
    ``source_slot_offset`` identifies the original code slot whose existing
    JMP reaches it.  An equal encoded payload size is replaced in place; a
    different size uses a five-byte source-slot JMP to a new EOF trampoline.
    The old translation tail is retained in that case.

    The function returns ``(candidate_bytes, report)`` and performs no file
    I/O.  An empty edit list, or an edit whose new text is byte-identical to
    the guarded source text, returns the original bytes unchanged.
    """

    if type(active) is not bytes:
        _fail("active 必须是不可变的 bytes")
    if isinstance(edits, (str, bytes, bytearray)) or not isinstance(edits, Sequence):
        _fail("edits 必须是 TextEdit 的 Sequence")
    if type(encoding) is not str:
        _fail("encoding 必须是字符串")
    try:
        normalized_encoding = normalize_encoding(encoding)
        document = parse_bytes(active, encoding=normalized_encoding)
    except HcbError as exc:
        if isinstance(exc, OriginalTextPatchError):
            raise
        raise OriginalTextPatchError(f"源 HCB 不能安全解析: {exc}") from exc

    requested = list(edits)
    by_offset = {int(item.offset): item for item in document.instructions}
    boundaries = {int(item.offset) for item in document.instructions}
    references = _control_flow_references(document)

    prepared: list[_PreparedEdit] = []
    seen_offsets: set[int] = set()
    for edit in requested:
        if type(edit) is TextEdit and type(edit.offset) is int:
            if edit.offset in seen_offsets:
                _fail(f"重复的 TextEdit.offset: 0x{edit.offset:X}")
            seen_offsets.add(edit.offset)
        prepared.append(
            _prepare_edit(
                active,
                document,
                by_offset,
                boundaries,
                edit,
                normalized_encoding,
            )
        )
    prepared.sort(key=lambda item: item.edit.offset)
    _reject_overlaps(prepared)
    _reject_interior_targets(document, prepared, references)

    rebuilt = bytearray(active)
    extension = bytearray()
    details: list[dict[str, Any]] = []
    source_changed_ranges: list[tuple[int, int]] = []
    in_place_count = 0
    trampoline_count = 0
    noop_count = 0

    for item in prepared:
        detail = _detail_base(item)
        if item.edit.text == item.edit.expected_text or item.new_payload == item.old_payload:
            detail.update(
                {
                    "mode": "noop",
                    "strategy": "source-already-equal",
                    "changed_range": None,
                    "changed_ranges": [],
                    "replacement_hex": item.raw.hex(" "),
                    "stub_offset": None,
                    "stub_offset_hex": None,
                    "stub_hex": None,
                }
            )
            noop_count += 1
            details.append(detail)
            continue

        if len(item.new_payload) == len(item.old_payload):
            replacement = (
                bytes((PUSH_STRING_OPCODE, len(item.new_payload)))
                + item.new_payload
            )
            if len(replacement) != len(item.raw):
                _fail(f"0x{item.edit.offset:X} 的同长度 PUSHSTR 替换大小不一致")
            replacement_offset = item.resolved_offset
            rebuilt[replacement_offset : replacement_offset + len(item.raw)] = replacement
            source_changed_ranges.append(
                (replacement_offset, replacement_offset + len(item.raw))
            )
            strategy = (
                "translated_tail_equal_encoded_payload_size"
                if item.translated
                else "equal_encoded_payload_size"
            )
            replacement_range = [replacement_offset, replacement_offset + len(item.raw)]
            detail.update(
                {
                    "mode": "in_place",
                    "strategy": strategy,
                    "changed_range": replacement_range,
                    "changed_ranges": [replacement_range],
                    "replacement_hex": replacement.hex(" "),
                    "stub_offset": None,
                    "stub_offset_hex": None,
                    "stub_hex": None,
                }
            )
            in_place_count += 1
            details.append(detail)
            continue

        stub_offset = len(active) + len(extension)
        stub = (
            bytes((PUSH_STRING_OPCODE, len(item.new_payload)))
            + item.new_payload
            + _jump(item.return_offset)
        )
        source_jump = _jump(stub_offset)
        source_offset = item.source_slot_offset
        rebuilt[source_offset : source_offset + JMP_SIZE] = source_jump
        extension.extend(stub)
        source_range = [source_offset, source_offset + JMP_SIZE]
        append_range = [stub_offset, stub_offset + len(stub)]
        source_changed_ranges.append((source_offset, source_offset + JMP_SIZE))
        strategy = (
            "five_byte_source_jump_then_new_eof_pushstr_return"
            if item.translated
            else "five_byte_eof_jump_then_pushstr_return"
        )
        detail.update(
            {
                "mode": "trampoline",
                "strategy": strategy,
                "changed_range": source_range,
                "changed_ranges": [source_range, append_range],
                "replacement_hex": source_jump.hex(" "),
                "stub_offset": stub_offset,
                "stub_offset_hex": f"0x{stub_offset:X}",
                "stub_hex": stub.hex(" "),
                "stub_size": len(stub),
                "stub_return_hex": _jump(item.return_offset).hex(" "),
                "stub_source_hex": (
                    bytes((PUSH_STRING_OPCODE, len(item.new_payload)))
                    + item.new_payload
                ).hex(" "),
                "append_offset": stub_offset,
                "append_offset_hex": f"0x{stub_offset:X}",
            }
        )
        trampoline_count += 1
        details.append(detail)

    candidate = (
        active
        if not extension and not source_changed_ranges
        else bytes(rebuilt + extension)
    )
    code_end = int(document.code_end)
    descriptor_end = len(active) - len(document.header.trailing)
    patch_ranges = _merge_ranges(
        source_changed_ranges
        + ([(len(active), len(candidate))] if extension else [])
    )
    observed_changed_ranges = _diff_ranges(active, candidate)
    if not _ranges_cover(observed_changed_ranges, patch_ranges):
        _fail("candidate 存在未被声明 patch_ranges 覆盖的字节变化")
    source_entry = struct.unpack_from("<I", active, code_end)[0]
    candidate_entry = struct.unpack_from("<I", candidate, code_end)[0]
    original_tail_unchanged = candidate[code_end : len(active)] == active[code_end:]
    descriptor_unchanged = candidate[code_end:descriptor_end] == active[code_end:descriptor_end]
    control_flow_patch_exemptions = {
        item.source_slot_offset
        for item in prepared
        if item.translated
        and item.new_payload != item.old_payload
        and len(item.new_payload) != len(item.old_payload)
    }
    target_bytes_unchanged = all(
        candidate[reference["offset"] : reference["offset"] + 5]
        == active[reference["offset"] : reference["offset"] + 5]
        for reference in references
        if reference["offset"] not in control_flow_patch_exemptions
    )
    unknown_bytes_unchanged = all(
        candidate[item.offset : item.offset + item.size]
        == active[item.offset : item.offset + item.size]
        for item in document.instructions
        if not item.known
    )
    header_prefix_unchanged = candidate[:4] == active[:4]
    source_sha256 = _sha256(active)
    candidate_sha256 = _sha256(candidate)
    checks = {
        "byte_identical_to_source": candidate == active,
        "same_file_size": len(candidate) == len(active),
        "sysdesc_offset_unchanged": (
            struct.unpack_from("<I", candidate, 0)[0]
            == struct.unpack_from("<I", active, 0)[0]
            == code_end
        ),
        "entry_point_unchanged": candidate_entry == source_entry,
        "sysdesc_and_existing_trailing_byte_identical": original_tail_unchanged,
        "sysdesc_descriptor_byte_identical": descriptor_unchanged,
        "outside_edit_windows_byte_identical": _outside_ranges_equal(
            active, candidate, source_changed_ranges
        ),
        "original_code_addresses_preserved": header_prefix_unchanged
        and descriptor_unchanged
        and len(candidate) >= len(active),
        "known_control_flow_targets_byte_identical": target_bytes_unchanged,
        "unknown_instruction_bytes_byte_identical": unknown_bytes_unchanged,
        "new_code_appended_only_at_physical_eof": candidate[: len(active)]
        == bytes(rebuilt),
        "changed_ranges_complete": _ranges_cover(
            observed_changed_ranges,
            patch_ranges,
        )
        and _outside_ranges_equal(active, candidate, source_changed_ranges),
        "zero_edit_byte_identical": not requested and candidate == active,
    }

    warning_messages = list(document.warnings)
    if len(active) > code_end:
        warning_messages.append(
            "sysdesc_offset 之后的既有字节按 hidden Overlay 尾部保留，"
            "本模块不对该不透明区域猜测指令边界。"
        )
    if document.warnings:
        warning_messages.append(
            "源 HCB 含未知操作码；本模块未重组代码，仅保留未知字节，"
            "其未知控制流目标不在 hcb.py 可证明范围内。"
        )
    if trampoline_count:
        warning_messages.append(
            "EOF trampoline 不属于 sysdesc 代码区的线性解析范围；"
            "它按绝对地址由源 JMP 进入，并跳回原 PUSHSTR 后的指令边界。"
        )

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "status": "memory-only-candidate",
        "installable": False,
        "writes_performed": False,
        "runtime_verified": False,
        "source_sha256": source_sha256,
        "candidate_sha256": candidate_sha256,
        "source_size": len(active),
        "candidate_size": len(candidate),
        "game_writes": False,
        "source": {
            "sha256": source_sha256,
            "size": len(active),
            "encoding": normalized_encoding,
            "sysdesc_offset": code_end,
            "sysdesc_offset_hex": f"0x{code_end:X}",
            "descriptor_end": descriptor_end,
            "descriptor_end_hex": f"0x{descriptor_end:X}",
            "entry_point": source_entry,
            "entry_point_hex": f"0x{source_entry:X}",
            "existing_trailing_bytes": len(active) - code_end,
            "existing_trailing_sha256": _sha256(active[code_end:]),
            "parsed_instruction_count": len(document.instructions),
            "parse_warning_count": len(document.warnings),
        },
        "output": {
            "sha256": candidate_sha256,
            "size": len(candidate),
            "appended_bytes": len(extension),
            "in_place_count": in_place_count,
            "trampoline_count": trampoline_count,
            "noop_count": noop_count,
            "append_offset": len(active) if extension else None,
            "append_offset_hex": f"0x{len(active):X}" if extension else None,
        },
        "requested_edits": len(requested),
        "effective_edits": in_place_count + trampoline_count,
        "edits": details,
        "changed_ranges": [
            [start, end] for start, end in observed_changed_ranges
        ],
        "patch_ranges": [[start, end] for start, end in patch_ranges],
        "control_flow": {
            "checked_reference_count": len(references),
            "checked_kinds": sorted({str(item["kind"]) for item in references}),
            "entry_point_checked": True,
            "interior_target_policy": "fail_closed",
            "patched_source_jump_offsets": sorted(control_flow_patch_exemptions),
            "unknown_control_flow_unproven": bool(
                document.warnings or len(active) > code_end
            ),
        },
        "checks": checks,
        "append_policy": "physical_eof_after_existing_sysdesc_and_trailing_bytes",
        "warnings": warning_messages,
    }
    return candidate, report


__all__ = [
    "JMP_OPCODE",
    "JMP_SIZE",
    "OriginalTextPatchError",
    "PUSH_STRING_OPCODE",
    "SCHEMA",
    "TextEdit",
    "build_text_candidate",
]

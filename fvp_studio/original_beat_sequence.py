"""Generic native HCB beat-sequence writeback (copy, move/reorder, and combined cuts).

Compiles deterministic linear original dialogue-group reorderings and duplications
(including distinct per-copy text, voice, prelude timing, and action edits) onto
a full HCB payload without shifting any original instruction addresses or breaking
``patch.dat`` mappings, control flow, parameter stacks, or original route successors.

Design:
1. Parse the edited scene into validated original dialogue groups (attached preludes
   + main dialogue beat), rejecting detached/missing/swapped preludes, unknown
   non-original beats, duplicate beat IDs, modified auto-join bridges, or mixing
   with legacy ``skippedDialogue`` / ``hiddenPortrait``.
2. Partition the selection into untouched monotonic anchor lines and minimal
   independent changed windows ``[win_first, win_last]``. Only lines inside a
   changed window are routed through EOF code; untouched anchors stay in place.
3. Prove every changed window is strictly linear, contiguous, instruction-boundary
   aligned, stack-balanced, free of forbidden control-flow/variable side effects,
   and safe against full-HCB incoming jumps, calls, thread starts, and entry point.
4. For each occurrence inside a window, align copied beat/action IDs back to the
   baseline group, compile its edits independently via the shared single-line
   exporter onto a clean scratch view (appending EOF helpers at final addresses),
   verify in-place diffs stay strictly inside the line's span, validate runtime
   stage-state preconditions strictly, and materialize its inline bytecode chunk
   with per-copy ``push_string`` (plus ``patch.dat`` additions for translated Sakura).
5. When a window's final stage state differs from baseline's expected end state,
   compile a minimal native exit bridge before jumping back to ``win_end`` (the
   next anchor or original route successor).
"""
from __future__ import annotations

import copy
import struct
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .hcb import HcbDocument, HcbError, normalize_encoding, parse_bytes
from .native_portrait_acceptance import _function_spans
from .original_action_delta import EXPR_CROSSFADE
from .original_beat_cut import (
    _BINARY_OPS,
    _CALL_OPCODE,
    _CONTROL_OPS,
    _DYNAMIC_PUSH_OPS,
    _FORBIDDEN_WRITE_OPS,
    _HOSHI_MOTION_CHAIN_LAST,
    _HOSHI_MOTION_ENTRY,
    _INIT_STACK_OPCODE,
    _JMP_OPCODE,
    _MAX_U32,
    _PUSH_LITERAL_OPS,
    _SAKURA_PARTICLE_GLOBALS,
    _UNARY_OPS,
    OriginalBeatCutError,
    _GenericState,
    _RowSpan,
    _SakuraState,
    _build_row_spans,
    _build_sakura_wrapper_lookup,
    _compile_generic_bridge,
    _compile_sakura_bridge,
    _extract_calls_in_slice,
    _generic_apply_call,
    _inspect_sakura_next_beat,
    _jmp,
    _locate_containing_function,
    _sakura_apply_call,
    _verify_hcb_headers,
)
from .original_call_table import OriginalCallTable
from .original_cut_timeline import JOIN_MS, _join
from .original_dialogue_index import FULL_NUMBER_START
from .original_import import SUPPORTED, OriginalImportError, read_active_string
from .original_performance import shake_targets
from .original_portrait_catalog import PortraitCatalog, discover_portraits
from .original_sakura import _translations
from .original_sakura_catalog import (
    ACTOR_FX_WRAPPER,
    MOTION_WRAPPER,
    PRINT_TARGET,
    SakuraCatalog,
    load_catalog,
)
from .original_sakura_full import (
    EYECATCH,
    PORTRAIT_EXIT,
    STAGE_CLEAR_BLACK,
    STAGE_CLEAR_WHITE,
)
from .original_stage_ops import WaitSyncSpec, discover_wait_sync
from .sakura_motion import MOTION as SAKURA_MOTION

__all__ = [
    "OriginalBeatSequenceError",
    "GroupOccurrence",
    "SequenceWindow",
    "SequencePlan",
    "build_sequence_plan",
    "apply_beat_sequence",
]

_PUSH_STRING_OPCODE = 0x0E
_MAX_PUSHSTR_PAYLOAD = 0xFF

_ORIGINAL_ACTION_KEYS = (
    "originalCommit",
    "originalPortrait",
    "originalMotion",
    "originalOverlay",
    "originalActorColor",
    "originalActorMotion",
    "originalAudioFade",
    "originalCgFrame",
    "originalShake",
    "originalLight",
)


class OriginalBeatSequenceError(ValueError):
    """Raised when beat copy/reorder edits cannot be safely compiled to native HCB."""


@dataclass(frozen=True)
class _BaselineGroup:
    line: int
    preludes: tuple[dict[str, Any], ...]
    main: dict[str, Any]


@dataclass(frozen=True)
class GroupOccurrence:
    index: int
    line: int
    preludes: tuple[dict[str, Any], ...]
    main: dict[str, Any]
    is_original_ids: bool


@dataclass(frozen=True)
class SequenceWindow:
    first_line: int
    last_line: int
    occurrences: tuple[GroupOccurrence, ...]


@dataclass(frozen=True)
class SequencePlan:
    scene_id: str
    baseline_lines: tuple[int, ...]
    baseline_groups: Mapping[int, _BaselineGroup]
    occurrences: tuple[GroupOccurrence, ...]
    anchors: Mapping[int, GroupOccurrence]
    windows: tuple[SequenceWindow, ...]


def _fail(msg: str) -> None:
    raise OriginalBeatSequenceError(msg)


def _is_int(v: Any) -> bool:
    return type(v) is int


def _parse_baseline_groups(original_beats: Sequence[dict[str, Any]]) -> list[_BaselineGroup]:
    groups: list[_BaselineGroup] = []
    pending: list[dict[str, Any]] = []
    seen_lines: set[int] = set()
    for beat in original_beats:
        if not isinstance(beat, dict) or not _is_int(beat.get("originalLine")):
            _fail("导入基线缺少有效的原作句号，请重新导入选段。")
        line = beat["originalLine"]
        if beat.get("originalPrelude"):
            pending.append(beat)
            continue
        if any(p["originalLine"] != line for p in pending):
            _fail(f"导入基线第 {line} 句的附属过场与句号不一致，请重新导入选段。")
        if line in seen_lines:
            _fail(f"导入基线包含重复的第 {line} 句。")
        seen_lines.add(line)
        groups.append(_BaselineGroup(line=line, preludes=tuple(pending), main=beat))
        pending = []
    if pending:
        _fail("导入基线末尾存在未归属台词的过场拍。")
    if not groups:
        _fail("导入基线不包含任何原作台词节拍。")
    return groups


def _is_standard_monotonic_beats(
    scene_beats: Sequence[dict[str, Any]],
    original_beats: Sequence[dict[str, Any]],
) -> bool:
    """Return True when scene_beats is strictly an in-order subset using original IDs."""
    non_join = [b for b in scene_beats if isinstance(b, dict) and "originalJoin" not in b]
    if len(non_join) != sum(1 for b in scene_beats if not (isinstance(b, dict) and "originalJoin" in b)):
        return False
    orig_by_id = {b["id"]: b for b in original_beats}
    ids = []
    for b in non_join:
        bid = b.get("id")
        if not isinstance(bid, str) or bid not in orig_by_id:
            return False
        if b.get("originalLine") != orig_by_id[bid].get("originalLine"):
            return False
        if bool(b.get("originalPrelude")) != bool(orig_by_id[bid].get("originalPrelude")):
            return False
        ids.append(bid)
    if len(set(ids)) != len(ids):
        return False
    kept_lines = {b["originalLine"] for b in non_join if not b.get("originalPrelude")}
    expected_ids = [b["id"] for b in original_beats if b["originalLine"] in kept_lines]
    return ids == expected_ids


def _validate_original_joins(
    scene_beats: Sequence[dict[str, Any]],
    original: Mapping[str, Any],
    baseline_groups: Mapping[int, _BaselineGroup],
    baseline_lines: Sequence[int],
    present_lines: set[int],
) -> None:
    """Ensure any retained ``originalJoin`` beats are unmodified auto-generated bridges."""
    join_beats = [b for b in scene_beats if isinstance(b, dict) and "originalJoin" in b]
    if not join_beats:
        return

    first_line, last_line = baseline_lines[0], baseline_lines[-1]
    # Precompute baseline actor visibility before each line (matching original_cut_timeline.assemble).
    visible_before: dict[int, set[str]] = {}
    visible = {a["key"] for a in original.get("actors") or () if a.get("atStart")}
    for line in baseline_lines:
        visible_before[line] = visible.copy()
        grp = baseline_groups[line]
        for beat in (*grp.preludes, grp.main):
            for act in beat.get("actions") or ():
                if act.get("type") == "enter":
                    visible.add(act["target"])
                elif act.get("type") == "exit":
                    visible.discard(act["target"])

    seen_ranges: list[tuple[int, int]] = []
    for jb in join_beats:
        span = jb.get("originalJoin")
        if (
            not isinstance(span, list)
            or len(span) != 2
            or not _is_int(span[0])
            or not _is_int(span[1])
            or not (first_line <= span[0] <= span[1] <= last_line)
        ):
            _fail("自动衔接拍范围无效，请先撤销后再导出。")
        a, b = span[0], span[1]
        for pa, pb in seen_ranges:
            if a <= pb and pa <= b:
                _fail("存在重复或重叠的自动衔接拍，请先撤销后再导出。")
        seen_ranges.append((a, b))
        if any(n in present_lines for n in range(a, b + 1)):
            _fail(f"第 {a}～{b} 句的自动衔接拍与保留/复制的同句台词冲突，请先清理后再导出。")
        removed: list[dict[str, Any]] = []
        for n in range(a, b + 1):
            grp = baseline_groups[n]
            removed.extend(grp.preludes)
            removed.append(grp.main)
        following = None
        if b + 1 in baseline_groups:
            nxt = baseline_groups[b + 1]
            following = nxt.preludes[0] if nxt.preludes else nxt.main
        expected_join = _join(a, b, removed, visible_before[a].copy(), following)
        if expected_join is None or jb != expected_join:
            _fail("自动衔接拍已被更改或不再匹配当前删减区间，请撤销该修改后再导出。")


def build_sequence_plan(
    project: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> SequencePlan | None:
    """Detect whether ``project`` reorders/duplicates original dialogue groups.

    Returns ``None`` when the beat list is unchanged or a pure monotonic subset
    using original beat IDs (handled by the existing cut/export path with zero
    behavioral change). Raises ``OriginalBeatSequenceError`` when structural
    changes are invalid or unsafe.
    """
    p_scenes = project.get("scenes")
    b_scenes = baseline.get("scenes")
    if (
        not isinstance(p_scenes, Mapping)
        or not isinstance(b_scenes, Mapping)
        or len(p_scenes) != 1
        or p_scenes.keys() != b_scenes.keys()
    ):
        return None

    sid, scene = next(iter(p_scenes.items()))
    original = b_scenes[sid]
    p_beats = scene.get("beats")
    b_beats = original.get("beats")
    if not isinstance(p_beats, list) or not isinstance(b_beats, list) or not b_beats:
        return None

    if _is_standard_monotonic_beats(p_beats, b_beats):
        return None

    groups = _parse_baseline_groups(b_beats)
    baseline_lines = tuple(g.line for g in groups)
    if list(baseline_lines) != list(range(baseline_lines[0], baseline_lines[-1] + 1)):
        _fail("原作选段句号不连续，无法执行节拍重排或复制。")
    baseline_by_line = {g.line: g for g in groups}
    baseline_ids = {b["id"] for b in b_beats}

    if scene.get("hiddenPortrait"):
        _fail("节拍复制或重排不能与旧版隐藏立绘混用。")

    # Validate unique beat IDs across the whole scene.
    seen_ids: set[str] = set()
    for b in p_beats:
        if not isinstance(b, dict):
            _fail("时间线上存在无效节拍对象。")
        bid = b.get("id")
        if not isinstance(bid, str) or not bid:
            _fail("时间线上存在缺少 ID 的节拍。")
        if bid in seen_ids:
            _fail(f"时间线上存在重复的节拍 ID（{bid}），无法安全导出。")
        seen_ids.add(bid)

    non_join = [b for b in p_beats if "originalJoin" not in b]
    occurrences: list[GroupOccurrence] = []
    pending_preludes: list[dict[str, Any]] = []

    for b in non_join:
        line = b.get("originalLine")
        if not _is_int(line):
            _fail(f"含新增非原作节拍（{b['id']}），无法映射回原作脚本位置。")
        if line not in baseline_by_line:
            _fail(f"第 {line} 句不在当前导入的原作选段范围内。")
        if b.get("skippedDialogue"):
            _fail("节拍复制或重排不能与旧版跳过台词混用。")
        if b.get("originalPrelude"):
            pending_preludes.append(b)
            continue

        ref_grp = baseline_by_line[line]
        for p in pending_preludes:
            if p["originalLine"] != line:
                _fail(
                    f"第 {p['originalLine']} 句的原作附属过场与所属台词分离，"
                    "请将附属过场和所属台词作为一个整体移动或复制。"
                )
        if len(pending_preludes) < len(ref_grp.preludes):
            _fail(
                f"第 {line} 句缺少原作附属过场（需要 {len(ref_grp.preludes)} 拍），"
                "请将附属过场和所属台词作为一个整体移动或复制。"
            )
        if len(pending_preludes) > len(ref_grp.preludes):
            _fail(
                f"第 {line} 句前出现多余的原作附属过场，请保持每份副本与原作过场一一对应。"
            )

        for p, ref_p in zip(pending_preludes, ref_grp.preludes):
            if (
                p.get("kind") != ref_p.get("kind")
                or p.get("originalCalls") != ref_p.get("originalCalls")
                or p.get("originalUnmapped") != ref_p.get("originalUnmapped")
            ):
                _fail(f"第 {line} 句的原作附属过场类型、顺序或调用记录已改变，无法映射回原作。")
            if p["id"] in baseline_ids and p["id"] != ref_p["id"]:
                _fail(f"第 {line} 句的原作附属过场顺序已被打乱，请恢复过场顺序。")

        if (
            b.get("originalCalls") != ref_grp.main.get("originalCalls")
            or b.get("originalUnmapped") != ref_grp.main.get("originalUnmapped")
        ):
            _fail(f"第 {line} 句的原作调用记录与导入基线不一致，请重新导入。")
        if b["id"] in baseline_ids and b["id"] != ref_grp.main["id"]:
            _fail(f"第 {line} 句的节拍 ID（{b['id']}）与原作基线不匹配。")

        orig_ids = all(
            cur["id"] == ref["id"]
            for cur, ref in zip((*pending_preludes, b), (*ref_grp.preludes, ref_grp.main))
        )
        occurrences.append(
            GroupOccurrence(
                index=len(occurrences),
                line=line,
                preludes=tuple(pending_preludes),
                main=b,
                is_original_ids=orig_ids,
            )
        )
        pending_preludes = []

    if pending_preludes:
        _fail(
            f"第 {pending_preludes[0]['originalLine']} 句的原作附属过场缺少所属台词，"
            "请将附属过场和所属台词作为一个整体移动或复制。"
        )
    if not occurrences:
        _fail("不能删除选段内的全部节拍。")

    present_lines = {occ.line for occ in occurrences}
    _validate_original_joins(p_beats, original, baseline_by_line, baseline_lines, present_lines)

    # Decompose into untouched partitioning anchors and minimal independent windows.
    occ_lines = [occ.line for occ in occurrences]
    pos_by_line: dict[int, list[int]] = {}
    for idx, line in enumerate(occ_lines):
        pos_by_line.setdefault(line, []).append(idx)

    prefix_max: list[int] = []
    cur_max = -1
    for line in occ_lines:
        cur_max = max(cur_max, line)
        prefix_max.append(cur_max)

    suffix_min: list[int] = [0] * len(occ_lines)
    cur_min = 1 << 60
    for idx in range(len(occ_lines) - 1, -1, -1):
        cur_min = min(cur_min, occ_lines[idx])
        suffix_min[idx] = cur_min

    anchor_pairs: list[tuple[int, int]] = []  # (baseline_idx, occ_idx)
    anchors: dict[int, GroupOccurrence] = {}
    for b_idx, line in enumerate(baseline_lines):
        positions = pos_by_line.get(line)
        if not positions or len(positions) != 1:
            continue
        o_idx = positions[0]
        if o_idx > 0 and prefix_max[o_idx - 1] >= line:
            continue
        if o_idx + 1 < len(occ_lines) and suffix_min[o_idx + 1] <= line:
            continue
        anchor_pairs.append((b_idx, o_idx))
        anchors[line] = occurrences[o_idx]

    windows: list[SequenceWindow] = []
    boundaries = [(-1, -1), *anchor_pairs, (len(baseline_lines), len(occurrences))]
    for (b_prev, o_prev), (b_next, o_next) in zip(boundaries, boundaries[1:]):
        win_base = baseline_lines[b_prev + 1 : b_next]
        win_occs = tuple(occurrences[o_prev + 1 : o_next])
        if not win_base:
            if win_occs:
                _fail("节拍重排分区异常，无法确定原作区间边界。")
            continue
        windows.append(
            SequenceWindow(
                first_line=win_base[0],
                last_line=win_base[-1],
                occurrences=win_occs,
            )
        )

    return SequencePlan(
        scene_id=sid,
        baseline_lines=baseline_lines,
        baseline_groups=baseline_by_line,
        occurrences=tuple(occurrences),
        anchors=anchors,
        windows=tuple(windows),
    )


# ---------------------------------------------------------------------------
# Action & beat alignment for copied beats (e.g. renewBeat new b.../x... IDs)
# ---------------------------------------------------------------------------


def _action_match_score(a: Mapping[str, Any], r: Mapping[str, Any]) -> int:
    a_tags = {k: a[k] for k in _ORIGINAL_ACTION_KEYS if k in a}
    r_tags = {k: r[k] for k in _ORIGINAL_ACTION_KEYS if k in r}
    if a_tags != r_tags:
        return 0
    if {k: v for k, v in a.items() if k != "id"} == {k: v for k, v in r.items() if k != "id"}:
        return 100
    if a.get("target") != r.get("target") or a.get("type") != r.get("type"):
        return 0
    if a_tags:
        return 50
    if a.get("type") in ("bgm", "se"):
        a_op = (a.get("p") or {}).get("op")
        r_op = (r.get("p") or {}).get("op")
        return 20 if a_op == r_op else 10
    return 20


def _align_actions_to_ref(
    beat_actions: Sequence[dict[str, Any]],
    ref_actions: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not beat_actions:
        return []
    if not ref_actions:
        return [copy.deepcopy(a) for a in beat_actions]

    ref_ids = {r["id"] for r in ref_actions}
    # If any action already carries a baseline action ID, preserve direct IDs without guessing.
    if any(isinstance(a, dict) and a.get("id") in ref_ids for a in beat_actions):
        return [copy.deepcopy(a) for a in beat_actions]

    m, n = len(beat_actions), len(ref_actions)
    # Fast exact positional match when counts match and every position is compatible.
    if m == n and all(_action_match_score(beat_actions[i], ref_actions[i]) > 0 for i in range(m)):
        return [dict(copy.deepcopy(a), id=ref_actions[i]["id"]) for i, a in enumerate(beat_actions)]

    # General monotonic weighted DP so copied beats with added/deleted actions align cleanly.
    dp: list[list[tuple[int, int]]] = [[(0, 0)] * (n + 1) for _ in range(m + 1)]
    choice: list[list[int]] = [[0] * (n + 1) for _ in range(m + 1)]  # 1=skip i, 2=skip j, 3=match
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            best = dp[i + 1][j]
            act = 1
            if dp[i][j + 1] > best:
                best = dp[i][j + 1]
                act = 2
            score = _action_match_score(beat_actions[i], ref_actions[j])
            if score > 0:
                cand = (dp[i + 1][j + 1][0] + score, dp[i + 1][j + 1][1] + 1)
                if cand >= best:
                    best = cand
                    act = 3
            dp[i][j] = best
            choice[i][j] = act

    mapping: dict[int, str] = {}
    i, j = 0, 0
    while i < m and j < n:
        c = choice[i][j]
        if c == 3:
            mapping[i] = ref_actions[j]["id"]
            i += 1
            j += 1
        elif c == 1:
            i += 1
        else:
            j += 1

    used_ids = set(ref_ids) | {a.get("id") for a in beat_actions if isinstance(a.get("id"), str)}
    aligned: list[dict[str, Any]] = []
    extra_seq = 0
    for idx, action in enumerate(beat_actions):
        item = copy.deepcopy(action)
        if idx in mapping:
            item["id"] = mapping[idx]
        else:
            aid = item.get("id")
            if not isinstance(aid, str) or not aid or aid in ref_ids:
                while True:
                    extra_seq += 1
                    cand_id = f"xseq-{extra_seq}"
                    if cand_id not in used_ids:
                        used_ids.add(cand_id)
                        item["id"] = cand_id
                        break
        aligned.append(item)
    return aligned


def _align_beat_to_ref(beat: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    if beat["id"] == ref["id"]:
        return copy.deepcopy(beat)
    aligned = copy.deepcopy(beat)
    aligned["id"] = ref["id"]
    sources = aligned.pop("copiedActionIds", None)
    if sources is None:
        # Older projects and third-party clients may only have the copied values.
        aligned["actions"] = _align_actions_to_ref(beat.get("actions") or (), ref.get("actions") or ())
    else:
        if not isinstance(sources, dict):
            _fail("副本中的动作来源记录无效。")
        original_ids = {a["id"] for a in ref["actions"]}
        for action in aligned["actions"]:
            aid = sources.get(action["id"])
            if isinstance(aid, str) and aid in original_ids:
                action["id"] = aid
        if len({a["id"] for a in aligned["actions"]}) != len(aligned["actions"]):
            _fail("同一副本有多个动作指向同一个原作调用。")
    return aligned


def _align_occurrence_beats(
    occ: GroupOccurrence,
    ref_grp: _BaselineGroup,
) -> list[dict[str, Any]]:
    beats = [_align_beat_to_ref(p, ref_p) for p, ref_p in zip(occ.preludes, ref_grp.preludes)]
    beats.append(_align_beat_to_ref(occ.main, ref_grp.main))
    return beats


def _build_scoped_actors(
    project_scene: Mapping[str, Any],
    baseline_scene: Mapping[str, Any],
    beats: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Keep baseline actors plus only newly added actors actually referenced by ``beats``."""
    b_actors = baseline_scene.get("actors") or ()
    p_actors = project_scene.get("actors") or ()
    b_keys = {a["key"] for a in b_actors}
    if p_actors == b_actors:
        return copy.deepcopy(list(b_actors))

    used_targets = {
        a.get("target")
        for b in beats
        for a in (b.get("actions") or ())
        if isinstance(a, Mapping)
    }
    p_by_key = {a["key"]: a for a in p_actors}
    out: list[dict[str, Any]] = []
    for b_act in b_actors:
        key = b_act["key"]
        if key in p_by_key:
            out.append(copy.deepcopy(p_by_key[key]))
        elif b_act.get("atStart"):
            # Preserve baseline-atStart deletion so validation rejects it fail-closed.
            continue
        else:
            out.append(copy.deepcopy(b_act))
    for p_act in p_actors:
        key = p_act["key"]
        if key not in b_keys:
            if p_act.get("atStart") or key in used_targets:
                out.append(copy.deepcopy(p_act))
    return out


# ---------------------------------------------------------------------------
# Window linearity, control-flow safety, and inline bytecode materialization
# ---------------------------------------------------------------------------


def _verified_translation_slot(
    active: bytes,
    row: Mapping[str, Any],
    encoding: str,
) -> tuple[int, int] | None:
    """Return ``(slot_offset, resolved_offset)`` when ``row`` uses a verified tail-JMP text slot."""
    src = row.get("source") or {}
    slot = src.get("text_slot_offset")
    resolved = src.get("resolved_text_offset")
    if not _is_int(slot) or not _is_int(resolved) or slot == resolved:
        return None
    try:
        _, checked_resolved = read_active_string(active, slot, encoding)
    except OriginalImportError as exc:
        raise OriginalBeatSequenceError(
            f"第 {row['number']} 句的尾部翻译文本跳转 0x{slot:X} 无法通过校验：{exc}"
        ) from exc
    if checked_resolved != resolved:
        _fail(f"第 {row['number']} 句的尾部翻译文本跳转目标不一致：0x{checked_resolved:X} != 0x{resolved:X}。")
    return slot, resolved


def _verify_window_safety(
    doc: HcbDocument,
    active: bytes,
    func: Any,
    spans: Mapping[int, _RowSpan],
    rows_by_num: Mapping[int, dict[str, Any]],
    win: SequenceWindow,
    by_start: Mapping[int, Any],
    *,
    allowed_pop_globals: frozenset[int],
    particle_targets: frozenset[int],
    text_encoding: str,
) -> tuple[int, int, bool]:
    """Prove every line in ``[win.first_line, win.last_line]`` is linear and entry-safe."""
    a, b = win.first_line, win.last_line
    for line_no in range(a, b + 1):
        if line_no not in spans:
            _fail(f"重排/复制区间缺少第 {line_no} 句的字节码边界。")
    for line_no in range(a, b):
        if spans[line_no].end_idx != spans[line_no + 1].start_idx:
            _fail(
                f"第 {line_no} 句与第 {line_no + 1} 句之间存在未归属的间隔指令，"
                "可能含分支或控制流，无法安全重排或复制。"
            )

    ins_list = func.instructions
    win_start = spans[a].start_offset
    win_end = spans[b].end_offset
    if win_end - win_start < 5:
        _fail(f"区间第 {a}～{b} 句字节长度不足 5 字节（{win_end - win_start}），无法写入跳转指令。")

    # Verify each individual line span is strictly linear and stack-balanced.
    for line_no in range(a, b + 1):
        sp = spans[line_no]
        row = rows_by_num[line_no]
        trans_slot = _verified_translation_slot(active, row, text_encoding)
        trans_slot_off = trans_slot[0] if trans_slot else None
        depth = 0
        pending_global_writes: list[tuple[int, int]] = []

        for idx in range(sp.start_idx, sp.end_idx):
            ins = ins_list[idx]
            if not ins.known or ins.warning:
                _fail(f"第 {line_no} 句 0x{ins.offset:X} 含未知或带警告指令，无法安全重排或复制。")
            op = ins.mnemonic
            if op == "jmp" and trans_slot_off is not None and ins.offset == trans_slot_off:
                # Verified translated-HCB tail PUSHSTR jump behaves as a single push_string (+1).
                depth += 1
                continue
            if op in _CONTROL_OPS:
                _fail(
                    f"第 {line_no} 句内 0x{ins.offset:X} 含控制流指令（{op}），"
                    "存在分支、循环或返回，无法安全重排或复制。"
                )
            if op == "syscall":
                _fail(f"第 {line_no} 句内 0x{ins.offset:X} 含直接系统调用，无法安全重排或复制。")
            if op == "push_return":
                _fail(f"第 {line_no} 句内 0x{ins.offset:X} 依赖函数返回值（push_return），无法安全重排或复制。")
            if op in _FORBIDDEN_WRITE_OPS:
                _fail(f"第 {line_no} 句内 0x{ins.offset:X} 存在变量写入副作用（{op}），无法安全重排或复制。")
            if op == "nop":
                continue
            if op in _PUSH_LITERAL_OPS or op == "push_string" or op in _DYNAMIC_PUSH_OPS:
                depth += 1
            elif op == "push_top":
                if depth < 1:
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 栈下溢。")
                depth += 1
            elif op in _UNARY_OPS:
                if depth < 1:
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 栈下溢。")
            elif op in _BINARY_OPS:
                if depth < 2:
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 栈下溢。")
                depth -= 1
            elif op == "pop_global":
                gid = ins.operands["value"]
                if depth < 1:
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 栈下溢。")
                depth -= 1
                if gid not in allowed_pop_globals:
                    _fail(
                        f"第 {line_no} 句内 0x{ins.offset:X} 写入全局变量 global[{gid}]，"
                        "含变量副作用，无法安全重排或复制。"
                    )
                if idx == sp.start_idx or ins_list[idx - 1].mnemonic not in ("push_i8", "push_i16", "push_i32"):
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 对 global[{gid}] 写入了非常量值。")
                pending_global_writes.append((ins.offset, gid))
            elif op == "call":
                target = ins.operands["target"]
                fn = by_start.get(target)
                if fn is None:
                    _fail(f"第 {line_no} 句内 0x{ins.offset:X} 调用了未知目标 0x{target:X}。")
                if depth != fn.args:
                    _fail(
                        f"第 {line_no} 句内 0x{ins.offset:X} 调用 0x{target:X} 时"
                        f"栈深度 {depth} 与参数数 {fn.args} 不一致。"
                    )
                depth = 0
                if pending_global_writes:
                    if target not in particle_targets:
                        w_off, w_gid = pending_global_writes[0]
                        _fail(
                            f"第 {line_no} 句内 0x{w_off:X} 的 global[{w_gid}] 写入"
                            "未绑定到受支持粒子调用，无法安全重排或复制。"
                        )
                    pending_global_writes.clear()
            else:
                _fail(f"第 {line_no} 句内 0x{ins.offset:X} 存在未支持指令（{op}），无法安全重排或复制。")

        if depth != 0:
            _fail(f"第 {line_no} 句末尾操作数栈未清零（剩余 {depth}），无法安全重排或复制。")
        if pending_global_writes:
            w_off, w_gid = pending_global_writes[0]
            _fail(f"第 {line_no} 句内 0x{w_off:X} 存在未消耗的 global[{w_gid}] 写入。")

    # Full-HCB incoming reference scan.
    if win_start <= doc.header.entry_point < win_end:
        _fail(f"原作入口点 0x{doc.header.entry_point:X} 落入重排/复制区间第 {a}～{b} 句内。")

    has_incoming_at_start = False
    for ins in doc.instructions:
        op = ins.mnemonic
        if op in ("jmp", "jz"):
            target = ins.operands["target"]
            if win_start < target < win_end:
                _fail(
                    f"存在跳入重排/复制区间第 {a}～{b} 句内部的外部跳转"
                    f"（0x{ins.offset:X} -> 0x{target:X}），无法安全改写。"
                )
            if target == win_start:
                has_incoming_at_start = True
        elif op == "call":
            target = ins.operands["target"]
            if win_start <= target < win_end:
                _fail(
                    f"存在调用指向重排/复制区间第 {a}～{b} 句内部"
                    f"（0x{ins.offset:X} -> 0x{target:X}），无法安全改写。"
                )
        elif ins.address_role == "thread_start_function_pointer":
            target = int(ins.operands.get("value", -1))
            if win_start <= target < win_end:
                _fail(
                    f"存在线程入口指向重排/复制区间第 {a}～{b} 句内部"
                    f"（0x{ins.offset:X} -> 0x{target:X}），无法安全改写。"
                )

    if has_incoming_at_start and win.occurrences and win.occurrences[0].line != a:
        _fail(
            f"重排区间第 {a}～{b} 句起点存在外部汇入跳转，"
            "移动首句会改变外部支线的跳转落点，无法安全导出。"
        )

    return win_start, win_end, has_incoming_at_start


def _encode_push_string(text: Any, encoding: str, label: str) -> tuple[bytes, bytes]:
    """Return ``(push_string_instruction_bytes, raw_encoded_without_nul)``."""
    if type(text) is not str:
        _fail(f"{label}必须是字符串。")
    if "\x00" in text:
        _fail(f"{label}不能包含空字符。")
    try:
        encoded = text.encode(encoding)
    except UnicodeError as exc:
        raise OriginalBeatSequenceError(f"{label}不能按 {encoding} 无损编码。") from exc
    if b"\x00" in encoded:
        _fail(f"{label}编码结果包含空字符。")
    payload_len = len(encoded) + 1
    if payload_len > _MAX_PUSHSTR_PAYLOAD:
        _fail(f"{label}超过 HCB PUSHSTR 255 字节上限（{payload_len}/255）。")
    return bytes((_PUSH_STRING_OPCODE, payload_len)) + encoded + b"\x00", encoded


def _materialize_occurrence_chunk(
    scratch: bytes,
    active: bytes,
    func: Any,
    span: _RowSpan,
    row: Mapping[str, Any],
    beat_text: str,
    *,
    translated_patch: bool,
    patch_table: Mapping[int, bytes | None] | None,
    text_encoding: str,
) -> tuple[bytes, list[tuple[int, bytes]]]:
    """Emit position-independent inline bytecode for one occurrence of ``span``.

    Returns ``(chunk_bytes, patch_entries)`` where ``patch_entries`` lists
    ``(rel_pushstr_offset_in_chunk, gbk_raw_without_nul)`` for ``patch.dat``.
    """
    ins_list = func.instructions
    text_slot = row["source"]["text_slot_offset"]
    out = bytearray()
    patch_entries: list[tuple[int, bytes]] = []
    saw_text_slot = False
    line_no = row["number"]

    for idx in range(span.start_idx, span.end_idx):
        ins = ins_list[idx]
        off = ins.offset
        size = ins.size

        if off == text_slot:
            saw_text_slot = True
            rel = len(out)
            enc_name = "gbk" if translated_patch else normalize_encoding(text_encoding)
            inst_bytes, raw_encoded = _encode_push_string(beat_text, enc_name, f"第 {line_no} 句台词")
            out.extend(inst_bytes)
            if translated_patch:
                patch_entries.append((rel, raw_encoded))
            continue

        if ins.mnemonic == "push_string":
            if scratch[off : off + size] != active[off : off + size]:
                _fail(f"第 {line_no} 句 0x{off:X} 的附属字符串已被其他补丁改写，无法安全内联。")
            if translated_patch and patch_table is not None:
                zh_raw = patch_table.get(off + 2)
                if zh_raw is not None:
                    payload_len = len(zh_raw) + 1
                    if payload_len > _MAX_PUSHSTR_PAYLOAD:
                        _fail(f"第 {line_no} 句 0x{off:X} 的附属汉化字符串超过 255 字节上限。")
                    rel = len(out)
                    out.extend(bytes((_PUSH_STRING_OPCODE, payload_len)) + zh_raw + b"\x00")
                    patch_entries.append((rel, zh_raw))
                    continue
            out.extend(scratch[off : off + size])
            continue

        if ins.mnemonic == "call":
            if size != 5 or scratch[off] != _CALL_OPCODE:
                _fail(
                    f"第 {line_no} 句调用点 0x{off:X} 已被非 CALL 补丁占用（0x{scratch[off]:02X}），"
                    "无法安全在复制/重排区间内内联。"
                )
            target = struct.unpack_from("<I", scratch, off + 1)[0]
            if not (0 <= target <= len(scratch) - 3) or scratch[target] != _INIT_STACK_OPCODE:
                _fail(f"第 {line_no} 句调用点 0x{off:X} 的目标 0x{target:X} 不是有效函数入口。")
            out.extend(scratch[off : off + 5])
            continue

        # Literal pushes, stack/global pushes, arithmetic, nop, allowed pop_global:
        # verify no unexpected JMP/control opcode was patched into this slot.
        raw_slice = scratch[off : off + size]
        if raw_slice != active[off : off + size]:
            if raw_slice[0] in (_JMP_OPCODE, 0x07, 0x04, 0x05, _INIT_STACK_OPCODE):
                _fail(f"第 {line_no} 句 0x{off:X} 含跳转式原地补丁，无法安全在复制/重排区间内内联。")
        out.extend(raw_slice)

    if not saw_text_slot:
        _fail(f"第 {line_no} 句字节码区间内未找到台词文本槽位 0x{text_slot:X}。")
    return bytes(out), patch_entries


# ---------------------------------------------------------------------------
# Strict runtime stage-state simulation for reordered / duplicated sequences
# ---------------------------------------------------------------------------


def _check_sakura_sequence_call_preconditions(
    st: _SakuraState,
    call: Any,
    catalog: SakuraCatalog,
    line_no: int,
    baseline_actors: Mapping[int, Any] | None = None,
) -> None:
    t = call.target
    args = call.args
    dyn = call.dyn

    if t == EXPR_CROSSFADE:
        if len(args) >= 1 and 0 not in dyn and _is_int(args[0]) and args[0] not in st.actors:
            _fail(f"第 {line_no} 句的表情渐换依赖角色 {args[0]} 在场，重排或复制后该角色不在舞台上。")
        return
    if t == PORTRAIT_EXIT:
        if len(args) >= 1 and 0 not in dyn and _is_int(args[0]) and args[0] not in st.actors:
            if baseline_actors is None or args[0] in baseline_actors:
                _fail(f"第 {line_no} 句的立绘退场依赖角色 {args[0]} 在场，重排或复制后该角色不在舞台上或已退场。")
        return
    if t == MOTION_WRAPPER:
        if len(args) >= 1 and 0 not in dyn and _is_int(args[0]) and args[0] not in st.actors:
            _fail(f"第 {line_no} 句的立绘移动依赖角色 {args[0]} 在场，重排或复制后该角色不在舞台上。")
        return
    if t == ACTOR_FX_WRAPPER:
        if len(args) >= 1 and 0 not in dyn and _is_int(args[0]) and args[0] not in st.actors:
            _fail(f"第 {line_no} 句的角色特效依赖角色 {args[0]} 在场，重排或复制后该角色不在舞台上。")
        return
    if t in catalog.portrait_wrappers:
        who = catalog.portrait_wrappers[t][0]
        if args and 0 not in dyn and args[0] == -10:
            return
        if len(args) > 1 and args[1] is None and 1 not in dyn and who not in st.actors:
            _fail(f"第 {line_no} 句的立绘调用继承在场站位，重排或复制后角色 {who} 不在舞台上。")


def _check_generic_sequence_call_preconditions(
    st: _GenericState,
    call: Any,
    portraits: PortraitCatalog,
    is_hoshi: bool,
    line_no: int,
    baseline_actors: Mapping[int, Any] | None = None,
) -> None:
    t = call.target
    args = call.args
    dyn = call.dyn

    if t in portraits.wrappers:
        if args and 0 not in dyn and _is_int(args[0]) and args[0] in portraits.non_show_size_codes:
            return
        who = portraits.wrappers[t][0]
        if who not in st.actors and (
            all(a is None for a in args)
            or (len(args) > 1 and args[1] is None and 1 not in dyn)
        ):
            _fail(f"第 {line_no} 句的立绘调用继承在场站位，重排或复制后角色 {who} 不在舞台上。")
        return
    if t in portraits.hide_targets:
        hspec = portraits.hide_targets[t]
        if hspec.kind == "single":
            who = hspec.fixed_actor
            if who is None and hspec.actor_arg_index is not None and hspec.actor_arg_index < len(args):
                if hspec.actor_arg_index not in dyn and _is_int(args[hspec.actor_arg_index]):
                    who = args[hspec.actor_arg_index]
            if who is not None and who not in st.actors:
                if baseline_actors is None or who in baseline_actors:
                    _fail(f"第 {line_no} 句的立绘退场依赖角色 {who} 在场，重排或复制后该角色不在舞台上或已退场。")
        return
    if is_hoshi and t == _HOSHI_MOTION_ENTRY:
        if args and 0 not in dyn and _is_int(args[0]) and args[0] not in st.actors:
            _fail(f"第 {line_no} 句的立绘移动依赖角色 {args[0]} 在场，重排或复制后该角色不在舞台上。")


def _sakura_actor_state_signature(actor: Any) -> tuple[Any, ...] | None:
    if actor is None:
        return None
    return (
        actor.who,
        actor.wrapper,
        actor.pose,
        actor.outfit,
        actor.frame,
        actor.size_code,
        actor.position,
        actor.z,
        actor.dx,
        actor.dy,
        actor.extra_args,
        actor.expr_override,
    )


def _touched_sakura_whos(
    project: Mapping[str, Any],
    baseline: Mapping[str, Any],
    scene_id: str,
    aligned_beats: Sequence[Mapping[str, Any]],
    ref_grp: _BaselineGroup,
) -> set[int]:
    """Return native actor numbers whose actions differ between ``aligned_beats`` and ``ref_grp``."""
    p_scene = project["scenes"][scene_id]
    b_scene = baseline["scenes"][scene_id]
    actors_by_key = {a["key"]: a for a in b_scene.get("actors") or ()}
    for a in p_scene.get("actors") or ():
        actors_by_key[a["key"]] = a

    ref_beats = [*ref_grp.preludes, ref_grp.main]
    touched_keys: set[str] = set()
    for cur, ref in zip(aligned_beats, ref_beats):
        cur_acts = cur.get("actions") or ()
        ref_acts = ref.get("actions") or ()
        if cur_acts == ref_acts:
            continue
        cur_by_id = {a["id"]: a for a in cur_acts}
        ref_by_id = {a["id"]: a for a in ref_acts}
        for aid in set(cur_by_id) | set(ref_by_id):
            ca, ra = cur_by_id.get(aid), ref_by_id.get(aid)
            if ca != ra:
                for item in (ca, ra):
                    if isinstance(item, Mapping) and isinstance(item.get("target"), str):
                        touched_keys.add(item["target"])

    whos: set[int] = set()
    for key in touched_keys:
        act = actors_by_key.get(key)
        if not act:
            continue
        cid = act.get("char")
        if isinstance(cid, str) and cid.startswith("native-actor-") and cid[13:].isdecimal():
            whos.add(int(cid[13:]))
    return whos


def _patch_text_with_additions(
    raw: bytes,
    zh_edits: Mapping[int, str],
    additions: Mapping[int, bytes],
) -> bytes:
    """Update existing ``patch.dat`` records and append sorted EOF string records."""
    vals = _translations(raw)
    if not zh_edits.keys() <= vals.keys():
        _fail("改动的台词没有对应的汉化记录。")
    overlap = set(additions.keys()) & set(vals.keys())
    if overlap:
        _fail(f"新增汉化地址 0x{min(overlap):X} 与原 patch.dat 地址冲突。")

    total = len(vals) + len(additions)
    blob = bytearray(struct.pack("<I", total))
    for address, value in vals.items():
        if value is None:
            blob.extend(struct.pack("<IH", address, 0))
            continue
        if address in zh_edits:
            try:
                value = zh_edits[address].encode("gbk")
            except UnicodeError as exc:
                raise OriginalBeatSequenceError(f"汉化台词不能按 GBK 无损编码。") from exc
            if len(value) >= 65535 or b"\x00" in value:
                _fail("汉化台词过长或含有空字符。")
        blob.extend(struct.pack("<IH", address, len(value) + 1))
        blob.extend(value)
        blob.append(0)

    for address, value in sorted(additions.items()):
        if not (0 <= address <= _MAX_U32):
            _fail(f"新增汉化记录地址越界：0x{address:X}。")
        if len(value) >= 65535 or b"\x00" in value:
            _fail("新增汉化台词过长或含有空字符。")
        blob.extend(struct.pack("<IH", address, len(value) + 1))
        blob.extend(value)
        blob.append(0)

    packed = zlib.compress(blob)
    return raw[:8] + struct.pack("<II", len(blob), len(packed)) + packed


def _verify_scratch_isolation(
    scratch_out: bytes,
    clean_head: bytes,
    result_tail: bytes,
    orig_len: int,
    span_start: int,
    span_end: int,
    line_no: int,
) -> None:
    if len(scratch_out) < orig_len + len(result_tail):
        _fail(f"第 {line_no} 句独立编译后字节长度异常缩减。")
    if scratch_out[:span_start] != clean_head[:span_start] or scratch_out[span_end:orig_len] != clean_head[span_end:orig_len]:
        _fail(f"第 {line_no} 句的编辑改动了本句字节码区间外的原作代码，无法在复制/重排中独立写回。")
    if scratch_out[orig_len : orig_len + len(result_tail)] != result_tail:
        _fail(f"第 {line_no} 句独立编译破坏了已有扩展区字节码。")


# ---------------------------------------------------------------------------
# Public compilation entry point
# ---------------------------------------------------------------------------


def apply_beat_sequence(
    project: Mapping[str, Any],
    baseline: Mapping[str, Any],
    index: Any,
    plan: SequencePlan,
    *,
    recast: Any = None,
    sidecars: dict[str, bytes] | None = None,
    compile_edits: Callable[..., tuple[bytes, dict[int, str]]],
) -> bytes:
    """Compile a reordered/duplicated (and optionally cut) original timeline to full HCB."""
    origin = project["originalHcb"]
    game = index.game
    active = index.active
    clean = index.clean
    source = Path(origin["path"])
    sakura = game == "sakura"
    translated = sakura and origin.get("translation") == "patch.dat"
    patch_path = source.with_name("patch.dat")
    patch_raw: bytes | None = None
    patch_table: dict[int, bytes | None] | None = None

    if translated:
        if sidecars is None:
            raise ValueError("汉化版需要同时另存 patch.dat。")
        patch_raw = patch_path.read_bytes()
        patch_table = _translations(patch_raw)

    if game not in ("sakura", "hoshi", "studio"):
        _fail(f"暂不支持原作类型 {game!r} 的节拍复制或重排。")

    first, last = origin["first"], origin["last"]
    if game == "hoshi" and first < FULL_NUMBER_START:
        _fail("旧版星空的记忆选段不支持通用节拍复制或重排。")

    rows_by_num = {r["number"]: r for r in index.rows}
    selected_rows = []
    for num in range(first, last + 1):
        row = rows_by_num.get(num)
        if row is None:
            _fail(f"原作索引缺少第 {num} 句。")
        selected_rows.append(row)

    # Check recast entry/exit boundary constraints before touching anything.
    if recast is not None:
        touches_ends = any(
            w.first_line <= first <= w.last_line or w.first_line <= last <= w.last_line
            for w in plan.windows
        )
        if touches_ends:
            _fail(
                "已启用原作换人时，暂不支持对选段首句或末句进行复制、删除或移位"
                "（避免重复或错位触发进出选段的换人隔离）。"
            )

    # Build HCB structural metadata (reusing original_beat_cut's verified parsers).
    catalog: SakuraCatalog | None = None
    doc: HcbDocument
    by_start: dict[int, Any]
    func: Any
    spans: dict[int, _RowSpan]
    shakes: frozenset[int]
    wrapper_lookup: dict[tuple[int, int, int, int], int] = {}
    particle_targets: frozenset[int] = frozenset()
    allowed_pop_globals: frozenset[int] = frozenset()
    portraits: PortraitCatalog | None = None
    print_target: int
    register_target: int | None = None
    speakers: frozenset[int] = frozenset()
    wait_sync: WaitSyncSpec | None = None
    dissolve: int | None = None
    is_hoshi = game == "hoshi"
    motion_entry: int | None = None
    motion_chain_last: tuple[int, int] | None = None
    call_meta: dict[int, dict[str, Any]] | None = None

    if sakura:
        catalog = load_catalog(active)
        doc = catalog.doc
        by_start = catalog.by_start
        _verify_hcb_headers(active, active, doc)
        func = _locate_containing_function(catalog.functions, by_start, selected_rows)
        sec_label = selected_rows[0].get("section")
        span_rows = list(selected_rows)
        after_last = rows_by_num.get(last + 1)
        if (
            after_last is not None
            and after_last.get("section") == sec_label
            and (after_last.get("source") or {}).get("function_offset") in (None, func.start)
        ):
            span_rows.append(after_last)
        spans = _build_row_spans(func, span_rows, PRINT_TARGET)
        shakes = frozenset(shake_targets(by_start))
        wrapper_lookup = _build_sakura_wrapper_lookup(catalog)
        particle_targets = frozenset(
            t for t in (catalog.particles_start, catalog.particles_stop) if t is not None
        )
        allowed_pop_globals = _SAKURA_PARTICLE_GLOBALS
        print_target = PRINT_TARGET
        motion_entry = MOTION_WRAPPER
        motion_chain_last = SAKURA_MOTION.chain[-1][:2]
        text_encoding = "sjis"
    else:
        parse_target = clean if is_hoshi else active
        try:
            doc = parse_bytes(parse_target, encoding="sjis")
        except HcbError as exc:
            raise OriginalBeatSequenceError(f"原作 HCB 解析失败：{exc}") from exc
        _verify_hcb_headers(active, active, doc)
        functions = _function_spans(doc)
        by_start = {f.start: f for f in functions}
        from .native_target_discovery import _discover_background_dissolve_family

        if is_hoshi:
            from .original_hoshi_catalog import HOSHI_CONVENTION

            table = OriginalCallTable(
                doc,
                print_target=HOSHI_CONVENTION.register_target,
                wait_target=HOSHI_CONVENTION.print_target,
            )
        else:
            table = OriginalCallTable(doc)
        family = _discover_background_dissolve_family(table.regions).get("selected")
        dissolve = int(family["start"]) if family else None
        if is_hoshi and dissolve is None and 0x57F42 in by_start and by_start[0x57F42].args == 9:
            dissolve = 0x57F42
        print_target = table.print_target if table.print_includes_wait else table.wait_target
        register_target = None if table.print_includes_wait else table.print_target
        speakers = frozenset(table.speakers.keys())
        shakes = frozenset(shake_targets(by_start))
        wait_sync = discover_wait_sync(by_start, doc)
        portraits = (
            index.portraits
            if isinstance(getattr(index, "portraits", None), PortraitCatalog)
            else discover_portraits(functions)
        )
        func = _locate_containing_function(functions, by_start, selected_rows)
        spans = _build_row_spans(func, selected_rows, print_target)
        call_meta = {
            c["offset"]: c
            for row in selected_rows
            for c in row["functions"]["source_ref"]["calls"]
        }
        motion_entry = _HOSHI_MOTION_ENTRY if is_hoshi else None
        motion_chain_last = _HOSHI_MOTION_CHAIN_LAST if is_hoshi else None
        text_encoding = "sjis" if origin.get("partialImport") else SUPPORTED[index.identity]

    # Step 1: Verify control-flow, boundary, stack, and external-entry safety of every window.
    window_meta: dict[int, tuple[SequenceWindow, int, int, bool]] = {}
    for win in plan.windows:
        try:
            win_start, win_end, incoming = _verify_window_safety(
                doc,
                active,
                func,
                spans,
                rows_by_num,
                win,
                by_start,
                allowed_pop_globals=allowed_pop_globals,
                particle_targets=particle_targets,
                text_encoding=text_encoding,
            )
        except OriginalBeatCutError as exc:
            raise OriginalBeatSequenceError(str(exc)) from exc
        window_meta[win.first_line] = (win, win_start, win_end, incoming)

    # Step 2: Compile anchors once onto recast_base using the shared exporter.
    sid = plan.scene_id
    p_scene = project["scenes"][sid]
    b_scene = baseline["scenes"][sid]

    anchor_beats: list[dict[str, Any]] = []
    for line in plan.baseline_lines:
        ref_grp = plan.baseline_groups[line]
        if line in plan.anchors:
            anchor_beats.extend(_align_occurrence_beats(plan.anchors[line], ref_grp))
        else:
            anchor_beats.extend(copy.deepcopy(p) for p in ref_grp.preludes)
            anchor_beats.append(copy.deepcopy(ref_grp.main))

    anchor_project = copy.deepcopy(dict(project))
    anchor_scene = dict(p_scene)
    anchor_scene["beats"] = anchor_beats
    anchor_scene["actors"] = _build_scoped_actors(p_scene, b_scene, anchor_beats)
    anchor_project["scenes"] = {sid: anchor_scene}

    recast_base = recast.write(active) if recast else active
    _verify_hcb_headers(recast_base, active, doc)

    # Reject unused newly-added actors across the entire project before per-unit scoping hides them.
    b_actor_keys = {a["key"] for a in b_scene.get("actors") or ()}
    p_added_actors = {a["key"] for a in p_scene.get("actors") or () if a["key"] not in b_actor_keys}
    if p_added_actors:
        all_used_targets = {
            a.get("target")
            for occ in plan.occurrences
            for b in (*occ.preludes, occ.main)
            for a in (b.get("actions") or ())
            if isinstance(a, Mapping)
        }
        unused = p_added_actors - all_used_targets
        if unused:
            raise ValueError(f"新增了未在时间线上入场的角色 {'、'.join(sorted(unused))}，无法写回原作。")

    payload_after_anchors, anchor_zh_edits = compile_edits(
        anchor_project,
        baseline,
        index,
        recast=recast,
        base_payload=recast_base,
        skip_text_lines=frozenset(),
        return_zh_edits=True,
    )

    if not plan.windows:
        if translated and patch_raw is not None:
            assert sidecars is not None
            sidecars["patch.dat"] = _patch_text_with_additions(patch_raw, anchor_zh_edits, {})
        return payload_after_anchors

    orig_len = len(active)
    clean_head = bytes(recast_base[:orig_len])
    for win, win_start, win_end, _ in window_meta.values():
        if payload_after_anchors[win_start:win_end] != clean_head[win_start:win_end]:
            _fail(
                f"锚点节拍的改写影响了重排/复制区间第 {win.first_line}～{win.last_line} 句的字节码"
                "（例如选段末尾状态还原钩子），无法安全混用。"
            )
    result = bytearray(payload_after_anchors)
    all_zh_edits = dict(anchor_zh_edits)
    patch_additions: dict[int, bytes] = {}

    def extract_calls(buf: bytes, start_idx: int, end_idx: int, *, read_payload: bool) -> list[Any]:
        return _extract_calls_in_slice(
            buf,
            active,
            func,
            start_idx,
            end_idx,
            by_start,
            read_payload=read_payload,
            watched_globals=allowed_pop_globals,
            particle_targets=particle_targets,
            motion_entry=motion_entry,
            motion_chain_last=motion_chain_last,
            call_meta_by_offset=call_meta,
        )

    # Step 3: Simulate prefix & baseline states before each line in [first, last].
    if sakura:
        assert catalog is not None
        prefix_st: Any = _SakuraState()
        for c in extract_calls(recast_base, 1, spans[first].start_idx, read_payload=False):
            _sakura_apply_call(prefix_st, c, catalog, shakes, wrapper_lookup, strict=False, line_hint=first)
        baseline_before: dict[int, _SakuraState] = {}
        b_walk = prefix_st.clone()
        for line_no in range(first, last + 1):
            baseline_before[line_no] = b_walk.clone()
            sp = spans[line_no]
            for c in extract_calls(recast_base, sp.start_idx, sp.end_idx, read_payload=True):
                _sakura_apply_call(b_walk, c, catalog, shakes, wrapper_lookup, strict=False, line_hint=line_no)
    else:
        assert portraits is not None
        prefix_st = _GenericState()
        for c in extract_calls(recast_base, 1, spans[first].start_idx, read_payload=False):
            _generic_apply_call(
                prefix_st,
                c,
                portraits=portraits,
                print_target=print_target,
                register_target=register_target,
                speakers=speakers,
                shakes=shakes,
                is_hoshi=is_hoshi,
                strict=False,
                line_hint=first,
                wait_sync=wait_sync,
            )
        baseline_before: dict[int, Any] = {}
        b_walk = prefix_st.clone()
        for line_no in range(first, last + 1):
            baseline_before[line_no] = b_walk.clone()
            sp = spans[line_no]
            for c in extract_calls(recast_base, sp.start_idx, sp.end_idx, read_payload=True):
                _generic_apply_call(
                    b_walk,
                    c,
                    portraits=portraits,
                    print_target=print_target,
                    register_target=register_target,
                    speakers=speakers,
                    shakes=shakes,
                    is_hoshi=is_hoshi,
                    strict=False,
                    line_hint=line_no,
                    wait_sync=wait_sync,
                )

    # Step 4: Walk [first, last], compiling and materializing each changed window in order.
    live_state = prefix_st.clone()
    num = first
    while num <= last:
        if num not in window_meta:
            sp = spans[num]
            for c in extract_calls(payload_after_anchors, sp.start_idx, sp.end_idx, read_payload=True):
                if sakura:
                    assert catalog is not None
                    _sakura_apply_call(live_state, c, catalog, shakes, wrapper_lookup, strict=False, line_hint=num)
                else:
                    assert portraits is not None
                    _generic_apply_call(
                        live_state,
                        c,
                        portraits=portraits,
                        print_target=print_target,
                        register_target=register_target,
                        speakers=speakers,
                        shakes=shakes,
                        is_hoshi=is_hoshi,
                        strict=False,
                        line_hint=num,
                        wait_sync=wait_sync,
                    )
            num += 1
            continue

        win, win_start, win_end, incoming = window_meta[num]
        cut_label = f"重排/复制区间第 {win.first_line}～{win.last_line} 句"

        # 4a. Compute expected post-window state (running untouched recast_base across [win_first, win_last]).
        expected_after = live_state.clone()
        saw_clear_expected = False
        for line_no in range(win.first_line, win.last_line + 1):
            sp = spans[line_no]
            for c in extract_calls(recast_base, sp.start_idx, sp.end_idx, read_payload=True):
                try:
                    if sakura:
                        assert catalog is not None
                        if c.target in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE, EYECATCH):
                            saw_clear_expected = True
                        _sakura_apply_call(
                            expected_after, c, catalog, shakes, wrapper_lookup, strict=True, line_hint=line_no
                        )
                    else:
                        assert portraits is not None
                        if dissolve is not None and c.target == dissolve and not c.dyn and (
                            not c.args or c.args[0] in (None, 0, 4, 8, 11)
                        ):
                            continue
                        _generic_apply_call(
                            expected_after,
                            c,
                            portraits=portraits,
                            print_target=print_target,
                            register_target=register_target,
                            speakers=speakers,
                            shakes=shakes,
                            is_hoshi=is_hoshi,
                            strict=True,
                            line_hint=line_no,
                            wait_sync=wait_sync,
                        )
                except OriginalBeatCutError as exc:
                    raise OriginalBeatSequenceError(str(exc)) from exc

        # 4b. Compile, validate, and materialize every occurrence in this window.
        materialized_chunks: list[tuple[bytes, list[tuple[int, bytes]]]] = []
        saw_clear_actual = False
        for occ in win.occurrences:
            n = occ.line
            sp = spans[n]
            ref_grp = plan.baseline_groups[n]
            aligned_occ_beats = _align_occurrence_beats(occ, ref_grp)

            # Moving a group or editing just its dialogue needs no project-wide
            # recompilation. The string is emitted separately for each occurrence.
            if aligned_occ_beats == [*ref_grp.preludes, dict(ref_grp.main, text=occ.main["text"])]:
                scratch_out = recast_base
            else:
                # Build single-line variant project against baseline.
                variant_beats: list[dict[str, Any]] = []
                for b_line in plan.baseline_lines:
                    if b_line == n:
                        variant_beats.extend(aligned_occ_beats)
                    else:
                        grp = plan.baseline_groups[b_line]
                        variant_beats.extend(copy.deepcopy(p) for p in grp.preludes)
                        variant_beats.append(copy.deepcopy(grp.main))

                variant_project = copy.deepcopy(dict(baseline))
                variant_project["externalGraphics"] = copy.deepcopy(project.get("externalGraphics", {}))
                variant_project["audioAssets"] = copy.deepcopy(project.get("audioAssets", {}))
                variant_project["externalSources"] = copy.deepcopy(project.get("externalSources", {}))
                variant_project["cast"] = copy.deepcopy(project["cast"])
                variant_scene = copy.deepcopy(dict(b_scene))
                variant_scene["beats"] = variant_beats
                variant_scene["actors"] = _build_scoped_actors(p_scene, b_scene, aligned_occ_beats)
                variant_project["scenes"] = {sid: variant_scene}

                def _validate_delta(_action_edits: Any) -> None:
                    if not sakura:
                        return
                    base_st = baseline_before[n]
                    if bool(live_state.cg_res) != bool(base_st.cg_res) or live_state.screen_hidden != base_st.screen_hidden:
                        _fail(
                            f"第 {n} 句重排或复制后的画面/CG 前置状态与原作不一致，"
                            "无法安全在该位置应用新增或删除的立绘动作。"
                        )
                    touched = _touched_sakura_whos(project, baseline, sid, aligned_occ_beats, ref_grp)
                    for who in sorted(touched):
                        if _sakura_actor_state_signature(live_state.actors.get(who)) != _sakura_actor_state_signature(
                            base_st.actors.get(who)
                        ):
                            _fail(
                                f"第 {n} 句重排或复制后角色 {who} 的前置舞台状态与原作不一致，"
                                "无法安全在该位置应用新增或删除的立绘动作。"
                            )

                result_tail = bytes(result[orig_len:])
                scratch_in = clean_head + result_tail
                scratch_out, _ = compile_edits(
                    variant_project,
                    baseline,
                    index,
                    recast=recast,
                    base_payload=scratch_in,
                    skip_text_lines=frozenset((n,)),
                    action_delta_span=(sp.start_offset, sp.end_offset),
                    validate_action_delta=_validate_delta,
                    return_zh_edits=True,
                )
                _verify_scratch_isolation(
                    scratch_out, clean_head, result_tail, orig_len, sp.start_offset, sp.end_offset, n
                )
                if len(scratch_out) > len(result):
                    result.extend(scratch_out[len(result) :])

            # Simulate actual compiled calls for this occurrence in strict mode.
            eff_calls = extract_calls(scratch_out, sp.start_idx, sp.end_idx, read_payload=True)
            for c in eff_calls:
                try:
                    if sakura:
                        assert catalog is not None
                        if c.target in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE, EYECATCH):
                            saw_clear_actual = True
                        base_actors = baseline_before[n].actors if n in baseline_before else None
                        _check_sakura_sequence_call_preconditions(live_state, c, catalog, n, base_actors)
                        _sakura_apply_call(
                            live_state, c, catalog, shakes, wrapper_lookup, strict=True, line_hint=n
                        )
                    else:
                        assert portraits is not None
                        if dissolve is not None and c.target == dissolve and not c.dyn and (
                            not c.args or c.args[0] in (None, 0, 4, 8, 11)
                        ):
                            continue
                        base_actors = baseline_before[n].actors if n in baseline_before else None
                        _check_generic_sequence_call_preconditions(live_state, c, portraits, is_hoshi, n, base_actors)
                        _generic_apply_call(
                            live_state,
                            c,
                            portraits=portraits,
                            print_target=print_target,
                            register_target=register_target,
                            speakers=speakers,
                            shakes=shakes,
                            is_hoshi=is_hoshi,
                            strict=True,
                            line_hint=n,
                            wait_sync=wait_sync,
                        )
                except OriginalBeatCutError as exc:
                    raise OriginalBeatSequenceError(str(exc)) from exc

            chunk_bytes, chunk_patches = _materialize_occurrence_chunk(
                scratch_out,
                active,
                func,
                sp,
                rows_by_num[n],
                occ.main["text"],
                translated_patch=translated,
                patch_table=patch_table,
                text_encoding=text_encoding,
            )
            materialized_chunks.append((chunk_bytes, chunk_patches))

        # 4c. Compile window-exit state bridge if post-window live state differs from expected.
        try:
            if sakura:
                assert catalog is not None
                next_span = spans.get(win.last_line + 1)
                next_has_trans, next_starts_clear = _inspect_sakura_next_beat(
                    bytes(result),
                    active,
                    func,
                    next_span,
                    catalog,
                    shakes,
                    read_payload=(win.last_line + 1 <= last),
                )
                bridge_code = _compile_sakura_bridge(
                    bytes(result),
                    catalog,
                    live_state,
                    expected_after,
                    next_has_transition=next_has_trans,
                    next_starts_with_clear=next_starts_clear,
                    transition_ms=JOIN_MS,
                    saw_stage_clear=(saw_clear_expected or saw_clear_actual)
                    and not win.occurrences,
                    has_incoming_at_start=incoming,
                    cut_label=cut_label,
                )
            else:
                assert portraits is not None
                following = rows_by_num.get(win.last_line + 1)
                has_trans = bool(
                    following
                    and following.get("section") == selected_rows[0].get("section")
                    and dissolve is not None
                    and any(c["target"] == dissolve for c in following["functions"]["source_ref"]["calls"])
                )
                bridge_code = _compile_generic_bridge(
                    bytes(result),
                    by_start,
                    portraits,
                    live_state,
                    expected_after,
                    is_hoshi=is_hoshi,
                    dissolve=dissolve,
                    transition_ms=0 if has_trans else JOIN_MS,
                    has_incoming_at_start=incoming,
                    cut_label=cut_label,
                )
        except OriginalBeatCutError as exc:
            raise OriginalBeatSequenceError(str(exc)) from exc

        # 4d. Emit window bytecode at physical EOF and patch 5-byte JMP at win_start.
        if not materialized_chunks and not bridge_code:
            target = win_end
        else:
            target = len(result)
            for chunk_bytes, chunk_patches in materialized_chunks:
                chunk_base = len(result)
                result.extend(chunk_bytes)
                for rel_off, gbk_raw in chunk_patches:
                    patch_additions[chunk_base + rel_off + 2] = gbk_raw
            if bridge_code:
                result.extend(bridge_code)
            result.extend(_jmp(win_end))
            if len(result) > _MAX_U32:
                _fail("附加节拍重排/复制代码超出 HCB 32 位地址上限。")

        result[win_start : win_start + 5] = _jmp(target)
        live_state = expected_after.clone()
        num = win.last_line + 1

    # Step 5: Emit patch.dat sidecar preserving all original entries + adding EOF entries.
    if translated and patch_raw is not None:
        assert sidecars is not None
        sidecars["patch.dat"] = _patch_text_with_additions(patch_raw, all_zh_edits, patch_additions)

    return bytes(result)

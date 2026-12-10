"""Generic structural portrait/pose/outfit/expression discovery for FVP HCB scripts.

This module identifies portrait dispatchers, wrappers, resource-name tables,
size suffixes, and portrait lifecycle/switch helpers purely from HCB bytecode
structure, call arguments, and resource string tables (such as ``CHR_``).
It never selects rules by game title, filename, or hardcoded addresses, and it
never fabricates default values for undetermined fields.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
from typing import Any, Iterable, Sequence

from .original_performance import portrait_table

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))
_CHR_ROOT_RE = re.compile(r"^(graph[A-Za-z0-9_]*)/(CHR_[^/\\]+)$", re.IGNORECASE)
_GEOMETRY_SYSCALLS = frozenset(("PrimSetRS", "PrimSetZ", "PrimSetOP", "PrimSetXY"))
_UNKNOWN = object()


@dataclass(frozen=True)
class _ArgRef:
    index: int


@dataclass(frozen=True)
class _ConstVal:
    value: Any


@dataclass(frozen=True)
class ActorBranch:
    actor: int
    archive: str
    base_name: str
    branch_start: int
    eval_start: int
    branch_end: int
    res_local: int


@dataclass(frozen=True)
class WrapperSpec:
    target: int
    args: int
    identity: tuple[int, int, int, int]
    size_expr: Any  # _ArgRef | _ConstVal | None


@dataclass(frozen=True)
class PartialWrapperSpec:
    target: int
    args: int
    identity_exprs: tuple[Any, Any, Any, Any]
    size_expr: Any


@dataclass(frozen=True)
class HideTargetSpec:
    target: int
    args: int
    kind: str  # "single" | "all"
    actor_arg_index: int | None = None
    mode_arg_index: int | None = None
    fixed_actor: int | None = None
    actors: tuple[int, ...] = ()
    known_actors: frozenset[int] = frozenset()


@dataclass(frozen=True)
class BubbleTargetSpec:
    target: int
    args: int
    global_id: int
    allowed_modes: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ExpressionTargetSpec:
    target: int
    args: int
    actor_arg_index: int | None
    frame_arg_index: int
    fixed_actor: int | None = None
    known_actors: frozenset[int] = frozenset()


def _int_literal(ins: Sequence[Any], idx: int) -> tuple[int | None, int]:
    """Read an integer literal push with optional trailing ``neg``."""
    if idx < 0 or idx >= len(ins):
        return None, idx
    item = ins[idx]
    if item.mnemonic not in _INT_PUSHES:
        return None, idx
    val = item.operands.get("value")
    if type(val) is not int:
        return None, idx
    nxt = idx + 1
    if nxt < len(ins) and ins[nxt].mnemonic == "neg":
        return -val, nxt + 1
    return val, nxt


def _match_slot_cmp_int(
    ins: Sequence[Any], idx: int
) -> tuple[int, int, str, int, int] | None:
    """Match ``push_stack slot; push_i* val; [neg]; set_e|set_ne; jz target``."""
    n = len(ins)
    if idx + 3 >= n or ins[idx].mnemonic != "push_stack":
        return None
    slot = ins[idx].operands.get("value")
    if type(slot) is not int:
        return None
    val, after_val = _int_literal(ins, idx + 1)
    if val is None or after_val + 1 >= n:
        return None
    cmp_op = ins[after_val].mnemonic
    if cmp_op not in ("set_e", "set_ne") or ins[after_val + 1].mnemonic != "jz":
        return None
    target = ins[after_val + 1].operands.get("target")
    if type(target) is not int:
        return None
    return slot, val, cmp_op, after_val + 2, target


def _match_slot_eq_int(
    ins: Sequence[Any], idx: int
) -> tuple[int, int, int, int] | None:
    """Match ``push_stack slot; push_i* val; [neg]; set_e; jz target``."""
    matched = _match_slot_cmp_int(ins, idx)
    if matched is None or matched[2] != "set_e":
        return None
    slot, val, _, branch_start, target = matched
    return slot, val, branch_start, target


def _syscall_map(span: Any) -> dict[int, str]:
    indices = [
        idx for idx, item in enumerate(span.instructions) if item.mnemonic == "syscall"
    ]
    if len(indices) != len(span.syscalls):
        return {}
    return dict(zip(indices, span.syscalls))


def _chr_root_match(text: str | None) -> tuple[str, str] | None:
    if not text or text.endswith("_表情"):
        return None
    m = _CHR_ROOT_RE.fullmatch(text)
    if not m:
        return None
    return m.group(1), m.group(2)


def _find_load_boundary(
    ins: Sequence[Any], sc_map: dict[int, str]
) -> tuple[int, int, int] | None:
    """Locate the unique paired ``GraphLoad`` + ``PartsLoad`` body/face load.

    Returns ``(graph_load_idx, face_copy_idx, res_local)`` or ``None``.
    """
    n = len(ins)
    pairs: list[int] = []
    for idx, name in sc_map.items():
        if name != "GraphLoad":
            continue
        if any(
            sc_map.get(k) == "PartsLoad" for k in range(idx + 1, min(n, idx + 20))
        ):
            pairs.append(idx)
    if len(pairs) != 1:
        # Fallback: accept PartsLoad closely preceding GraphLoad if unique.
        rev_pairs = [
            idx
            for idx, name in sc_map.items()
            if name == "GraphLoad"
            and any(
                sc_map.get(k) == "PartsLoad" for k in range(max(0, idx - 20), idx)
            )
        ]
        if len(rev_pairs) != 1:
            return None
        load_idx = rev_pairs[0]
    else:
        load_idx = pairs[0]

    if load_idx < 1 or ins[load_idx - 1].mnemonic != "push_stack":
        return None
    res_local = ins[load_idx - 1].operands.get("value")
    if type(res_local) is not int or res_local < 0:
        return None

    # Locate body->face string derivation immediately before GraphLoad, e.g.:
    #   push_stack res_local; pop_stack face_local;
    #   push_stack face_local; push_string "_..."; add; pop_stack face_local
    face_copy_idx = load_idx
    for k in range(max(0, load_idx - 32), max(0, load_idx - 4)):
        if (
            ins[k].mnemonic == "push_stack"
            and ins[k].operands.get("value") == res_local
            and ins[k + 1].mnemonic == "pop_stack"
            and type(ins[k + 1].operands.get("value")) is int
            and ins[k + 2].mnemonic == "push_stack"
            and ins[k + 2].operands.get("value") == ins[k + 1].operands["value"]
            and ins[k + 3].mnemonic == "push_string"
            and ins[k + 3].text
            and ins[k + 3].text.startswith("_")
            and ins[k + 4].mnemonic == "add"
            and k + 5 < load_idx
            and ins[k + 5].mnemonic == "pop_stack"
            and ins[k + 5].operands.get("value") == ins[k + 1].operands["value"]
        ):
            face_copy_idx = k
            break
        if (
            ins[k].mnemonic == "push_stack"
            and ins[k].operands.get("value") == res_local
            and ins[k + 1].mnemonic == "push_string"
            and ins[k + 1].text
            and ins[k + 1].text.startswith("_")
            and ins[k + 2].mnemonic == "add"
            and ins[k + 3].mnemonic == "pop_stack"
            and ins[k + 3].operands.get("value") != res_local
        ):
            face_copy_idx = k
            break
    return load_idx, face_copy_idx, res_local


def _find_actor_branches(
    ins: Sequence[Any],
    off_to_idx: dict[int, int],
    arg_slots: range,
    limit_idx: int,
    res_local: int,
) -> tuple[int, dict[int, ActorBranch]] | None:
    """Find the unique parameter slot guarding ``CHR_`` root branches."""
    by_slot: dict[int, list[ActorBranch]] = {}
    for idx in range(0, max(0, limit_idx - 3)):
        matched = _match_slot_eq_int(ins, idx)
        if matched is None:
            continue
        slot, actor_id, branch_start, false_target = matched
        if slot not in arg_slots:
            continue
        branch_end = off_to_idx.get(false_target)
        if branch_end is None or branch_end <= branch_start or branch_end > limit_idx:
            continue
        roots: list[tuple[int, str, str]] = []
        for k in range(branch_start, branch_end):
            item = ins[k]
            if item.mnemonic != "push_string":
                continue
            rm = _chr_root_match(item.text)
            if rm is None:
                continue
            # Require root string to write into res_local (or directly feed add -> res_local)
            writes_res = (
                k + 1 < branch_end
                and ins[k + 1].mnemonic == "pop_stack"
                and ins[k + 1].operands.get("value") == res_local
            ) or (
                k + 3 < branch_end
                and ins[k + 1].mnemonic == "push_string"
                and ins[k + 2].mnemonic == "add"
                and ins[k + 3].mnemonic == "pop_stack"
                and ins[k + 3].operands.get("value") == res_local
            )
            if writes_res:
                roots.append((k, rm[0], rm[1]))
        if not roots:
            continue
        if len(roots) == 1:
            root_idx, archive, base_name = roots[0]
            eval_start = root_idx
        else:
            # Multiple roots inside one actor branch (e.g. pose-specific root).
            # Check if a branch on another arg slot encloses the first root.
            first_root_idx, archive, first_base = roots[0]
            eval_start = first_root_idx
            for k in range(branch_start, first_root_idx):
                inner = _match_slot_eq_int(ins, k)
                if inner is not None and inner[0] in arg_slots and inner[0] != slot:
                    if inner[3] > ins[first_root_idx].offset:
                        eval_start = k
                        break
            parts = first_base.split("_")
            base_name = "_".join(parts[:2]) if len(parts) >= 2 else first_base
        by_slot.setdefault(slot, []).append(
            ActorBranch(
                actor=actor_id,
                archive=archive,
                base_name=base_name,
                branch_start=branch_start,
                eval_start=eval_start,
                branch_end=branch_end,
                res_local=res_local,
            )
        )

    if not by_slot:
        return None
    # Prefer the slot whose branches are disjoint actor branches; require uniqueness.
    valid_slots: list[tuple[int, dict[int, ActorBranch]]] = []
    for slot, items in by_slot.items():
        # Filter out outer enclosing guards that contain multiple distinct actor roots
        # when an inner slot already defines per-actor branches.
        grouped: dict[int, list[ActorBranch]] = {}
        for br in items:
            grouped.setdefault(br.actor, []).append(br)
        clean: dict[int, ActorBranch] = {}
        for aid, brs in grouped.items():
            if len(brs) == 1:
                clean[aid] = brs[0]
        if clean:
            valid_slots.append((slot, clean))
    if len(valid_slots) != 1:
        # If nested (e.g. one outer check + inner actor table), pick the one with
        # strictly more distinct actor IDs only if clearly unique.
        if len(valid_slots) > 1:
            valid_slots.sort(key=lambda pair: len(pair[1]), reverse=True)
            if len(valid_slots[0][1]) > len(valid_slots[1][1]) * 2:
                return valid_slots[0]
        return None
    return valid_slots[0]


def _local_aliases_for_args(
    ins: Sequence[Any],
    off_to_idx: dict[int, int],
    arg_slots: range,
    limit_idx: int,
) -> dict[int, int]:
    """Map local slots that copy an argument slot when the argument is non-Nil."""
    found: dict[int, set[int]] = {}
    n = min(len(ins), limit_idx)
    for idx in range(0, max(0, n - 1)):
        cur = ins[idx]
        nxt = ins[idx + 1]
        if (
            cur.mnemonic == "push_stack"
            and cur.operands.get("value") in arg_slots
            and nxt.mnemonic == "pop_stack"
            and type(nxt.operands.get("value")) is int
            and nxt.operands["value"] >= 0
        ):
            found.setdefault(nxt.operands["value"], set()).add(cur.operands["value"])
    return {
        loc: next(iter(args))
        for loc, args in found.items()
        if len(args) == 1
    }


def _discover_pose_outfit_slots(
    ins: Sequence[Any],
    actor_branches: dict[int, ActorBranch],
    res_local: int,
    arg_slots: range,
    actor_slot: int,
    local_aliases: dict[int, int] | None = None,
) -> tuple[int | None, int | None]:
    """Infer pose_slot (first suffix level) and outfit_slot (second suffix level)."""
    aliases = local_aliases or {}
    first_votes: Counter[int] = Counter()
    second_votes: Counter[int] = Counter()
    for br in actor_branches.values():
        order: list[int] = []
        for idx in range(br.eval_start, max(br.eval_start, br.branch_end - 3)):
            if not (
                ins[idx].mnemonic == "push_stack"
                and ins[idx].operands.get("value") == res_local
                and ins[idx + 1].mnemonic == "push_string"
                and ins[idx + 1].text
                and ins[idx + 1].text.startswith("_")
                and ins[idx + 1].text != "_表情"
                and "_吹出" not in ins[idx + 1].text
                and ins[idx + 2].mnemonic == "add"
                and ins[idx + 3].mnemonic == "pop_stack"
                and ins[idx + 3].operands.get("value") == res_local
            ):
                continue
            str_off = ins[idx + 1].offset
            # Find closest enclosing jz inside this actor branch
            jz_idx = None
            for k in range(idx - 1, max(br.eval_start - 1, idx - 16), -1):
                if ins[k].mnemonic == "jz" and ins[k].operands.get("target", -1) > str_off:
                    jz_idx = k
                    break
            if jz_idx is None:
                continue
            cond_start = jz_idx
            while cond_start > br.eval_start and jz_idx - cond_start < 32:
                if ins[cond_start - 1].mnemonic in (
                    "jz", "jmp", "pop_stack", "pop_global", "call", "syscall",
                    "push_string", "ret", "retv",
                ):
                    break
                cond_start -= 1
            for k in range(cond_start, jz_idx - 1):
                if ins[k].mnemonic != "push_stack":
                    continue
                raw_s = ins[k].operands.get("value")
                s = aliases.get(raw_s, raw_s)
                if s not in arg_slots or s == actor_slot:
                    continue
                code, after_code = _int_literal(ins, k + 1)
                if code is not None and after_code < jz_idx and ins[after_code].mnemonic == "set_e":
                    if s not in order:
                        order.append(s)
                    break
        if len(order) >= 1:
            first_votes[order[0]] += 1
        if len(order) >= 2:
            second_votes[order[1]] += 1

    pose_slot = first_votes.most_common(1)[0][0] if first_votes else None
    outfit_slot = second_votes.most_common(1)[0][0] if second_votes else None
    if pose_slot is None and (actor_slot + 1) in arg_slots:
        pose_slot = actor_slot + 1
    if outfit_slot is None and pose_slot is not None and (pose_slot + 1) in arg_slots:
        outfit_slot = pose_slot + 1
    if pose_slot == outfit_slot:
        outfit_slot = None
    return pose_slot, outfit_slot


def _discover_size_rules(
    ins: Sequence[Any],
    off_to_idx: dict[int, int],
    sc_map: dict[int, str],
    load_idx: int,
    face_copy_idx: int,
    res_local: int,
    arg_slots: range,
    excluded_slots: set[int],
    actor_end_idx: int,
) -> tuple[int | None, dict[int, str], frozenset[int]]:
    """Discover the form/size argument slot, proven size suffixes, and non-show sentinels."""
    n = len(ins)
    local_aliases = _local_aliases_for_args(ins, off_to_idx, arg_slots, load_idx)

    def _scan_suffix_window(win_start: int, win_end: int) -> dict[int, dict[int, set[str]]]:
        found: dict[int, dict[int, set[str]]] = {}
        for idx in range(win_start, max(win_start, win_end - 3)):
            matched = _match_slot_eq_int(ins, idx)
            if matched is None:
                continue
            slot, code, b_start, false_target = matched
            arg_slot = local_aliases.get(slot, slot)
            if arg_slot not in arg_slots or arg_slot in excluded_slots:
                continue
            b_end = off_to_idx.get(false_target)
            if b_end is None or b_end > win_end or b_end < b_start or b_end - b_start > 65:
                continue
            appends = [
                ins[k + 1].text
                for k in range(b_start, max(b_start, b_end - 3))
                if ins[k].mnemonic == "push_stack"
                and ins[k].operands.get("value") == res_local
                and ins[k + 1].mnemonic == "push_string"
                and ins[k + 1].text is not None
                and ins[k + 2].mnemonic == "add"
                and ins[k + 3].mnemonic == "pop_stack"
                and ins[k + 3].operands.get("value") == res_local
            ]
            if len(appends) == 1:
                suf = appends[0]
                if not any(ch in suf for ch in ("\x00", "/", "\\")):
                    found.setdefault(arg_slot, {}).setdefault(code, set()).add(suf)
            elif not appends and all(
                ins[k].mnemonic in ("jmp", "nop") for k in range(b_start, b_end)
            ):
                found.setdefault(arg_slot, {}).setdefault(code, set()).add("")
        return found

    win_start = actor_end_idx if actor_end_idx < face_copy_idx else max(0, face_copy_idx - 400)
    by_slot = _scan_suffix_window(win_start, face_copy_idx)
    if not by_slot and face_copy_idx < load_idx:
        by_slot = _scan_suffix_window(
            actor_end_idx if actor_end_idx < load_idx else max(0, load_idx - 400),
            load_idx,
        )
    if len(by_slot) != 1:
        return None, {}, frozenset()

    size_slot, raw_map = next(iter(by_slot.items()))
    ambiguous_codes = {code for code, sufs in raw_map.items() if len(sufs) != 1}
    suffixes: dict[int, str] = {
        code: next(iter(sufs))
        for code, sufs in raw_map.items()
        if len(sufs) == 1
    }

    # Detect non-show sentinels on size_slot that return early or jump strictly past GraphLoad.
    load_off = ins[load_idx].offset
    non_show: set[int] = set()
    for idx in range(0, load_idx):
        matched = _match_slot_cmp_int(ins, idx)
        if matched is None:
            continue
        slot, val, cmp_op, b_start, false_target = matched
        if local_aliases.get(slot, slot) != size_slot:
            continue
        if cmp_op == "set_ne":
            if false_target > load_off:
                non_show.add(val)
        else:
            b_end = off_to_idx.get(false_target)
            if b_end is None or b_end < b_start:
                continue
            scan_end = min(b_end, load_idx)
            has_load = any(sc_map.get(k) == "GraphLoad" for k in range(b_start, scan_end))
            if has_load:
                continue
            exits_early = any(
                ins[k].mnemonic in ("ret", "retv")
                or (ins[k].mnemonic == "jmp" and ins[k].operands.get("target", -1) > load_off)
                for k in range(b_start, scan_end)
            )
            if exits_early:
                non_show.add(val)

    # Also detect valid empty-suffix size codes proven by post-load geometry branches
    # (e.g. a normal size branch that sets PrimSetRS/PrimSetZ/PrimSetOP/PrimSetXY
    # without needing a suffix append before GraphLoad).
    post_aliases = _local_aliases_for_args(ins, off_to_idx, arg_slots, n)
    size_slots_set = {size_slot} | {
        loc for loc, a_slot in post_aliases.items() if a_slot == size_slot
    }
    for idx in range(load_idx + 1, max(load_idx + 1, n - 3)):
        matched = _match_slot_eq_int(ins, idx)
        if matched is None:
            continue
        slot, code, b_start, false_target = matched
        if slot not in size_slots_set:
            continue
        if code in suffixes or code in ambiguous_codes or code in non_show:
            continue
        b_end = off_to_idx.get(false_target)
        if b_end is None or b_end <= b_start:
            continue
        if any(sc_map.get(k) in _GEOMETRY_SYSCALLS for k in range(b_start, b_end)):
            suffixes[code] = ""

    for code in non_show:
        suffixes.pop(code, None)

    return size_slot, dict(sorted(suffixes.items())), frozenset(non_show)


def _discover_frame_slot(
    ins: Sequence[Any],
    off_to_idx: dict[int, int],
    sc_map: dict[int, str],
    arg_slots: range,
    actor_slot: int,
    pose_slot: int | None,
    outfit_slot: int | None,
    size_slot: int | None,
) -> int | None:
    """Identify the expression frame argument slot structurally."""
    excluded = {s for s in (actor_slot, pose_slot, outfit_slot, size_slot) if s is not None}
    local_aliases = _local_aliases_for_args(ins, off_to_idx, arg_slots, len(ins))

    # Primary evidence: arg slot feeding PartsSelect (directly or via a local alias).
    votes: Counter[int] = Counter()
    for idx, name in sc_map.items():
        if name != "PartsSelect":
            continue
        for back in range(max(0, idx - 4), idx):
            if ins[back].mnemonic == "push_stack":
                raw_slot = ins[back].operands.get("value")
                arg_slot = local_aliases.get(raw_slot, raw_slot)
                if arg_slot in arg_slots and arg_slot not in excluded:
                    votes[arg_slot] += 1
    if len(votes) == 1:
        return next(iter(votes))
    if votes:
        top, second = votes.most_common(2)[0], votes.most_common(2)[1]
        if top[1] > second[1]:
            return top[0]

    # Secondary evidence: PartsSelect reads a global written from an arg slot in this dispatcher.
    global_sources: dict[int, set[int]] = {}
    for idx in range(len(ins) - 1):
        if ins[idx].mnemonic == "push_stack" and ins[idx + 1].mnemonic == "pop_global":
            raw_slot = ins[idx].operands.get("value")
            arg_slot = local_aliases.get(raw_slot, raw_slot)
            if arg_slot in arg_slots and arg_slot not in excluded:
                global_sources.setdefault(ins[idx + 1].operands["value"], set()).add(arg_slot)
    g_votes: Counter[int] = Counter()
    for idx, name in sc_map.items():
        if name != "PartsSelect":
            continue
        for back in range(max(0, idx - 4), idx):
            if ins[back].mnemonic == "push_global":
                srcs = global_sources.get(ins[back].operands.get("value"))
                if srcs and len(srcs) == 1:
                    g_votes[next(iter(srcs))] += 1
    if len(g_votes) == 1:
        return next(iter(g_votes))

    # Fallback: adjacent slot immediately following outfit_slot (standard 4-tuple order)
    # when actor/pose/outfit are contiguous and size_slot follows frame_slot.
    if (
        pose_slot == actor_slot + 1
        and outfit_slot == actor_slot + 2
        and (actor_slot + 3) in arg_slots
        and (actor_slot + 3) not in excluded
    ):
        return actor_slot + 3
    return None


def _branch_writes_local(ins: Sequence[Any], start: int, end: int, target_local: int) -> bool:
    for k in range(start, end):
        if ins[k].mnemonic == "pop_stack" and ins[k].operands.get("value") == target_local:
            return True
    return False


def _branch_only_bubble_writes(ins: Sequence[Any], start: int, end: int, target_local: int) -> bool:
    """Return True if every write to target_local in [start, end) appends a ``_吹出`` string."""
    wrote = False
    for k in range(start, end):
        if ins[k].mnemonic == "pop_stack" and ins[k].operands.get("value") == target_local:
            wrote = True
            if not (
                k >= 2
                and ins[k - 1].mnemonic == "add"
                and ins[k - 2].mnemonic == "push_string"
                and ins[k - 2].text
                and "_吹出" in ins[k - 2].text
            ):
                return False
    return wrote


def _evaluate_actor_branch(
    ins: Sequence[Any],
    branch: ActorBranch,
    *,
    actor_slot: int,
    pose_slot: int | None,
    outfit_slot: int | None,
    pose: int,
    outfit: int,
    allow_fallthrough_empty_outfit: bool = False,
    local_aliases: dict[int, int] | None = None,
) -> str | None:
    """Bounded deterministic evaluator for one actor's resource-name branch.

    Evaluates ``ins[branch.eval_start : branch.branch_end]`` with concrete
    ``(actor, pose, outfit)`` and returns the resolved ``CHR_...`` bodyBase
    (without archive prefix or size suffix), or ``None`` if undetermined or
    ambiguous.
    """
    start = branch.eval_start
    end = branch.branch_end
    if start < 0 or end > len(ins) or start >= end:
        return None
    end_off = ins[end].offset if end < len(ins) else (ins[-1].offset + ins[-1].size)
    off_to_idx = {ins[i].offset: i for i in range(start, end)}
    res_local = branch.res_local

    slots: dict[int, Any] = {actor_slot: branch.actor}
    pose_slots: set[int] = set()
    outfit_slots: set[int] = set()
    if pose_slot is not None:
        slots[pose_slot] = pose
        pose_slots.add(pose_slot)
    if outfit_slot is not None:
        slots[outfit_slot] = outfit
        outfit_slots.add(outfit_slot)
    for loc, arg_s in (local_aliases or {}).items():
        if arg_s == pose_slot and pose_slot is not None:
            slots[loc] = pose
            pose_slots.add(loc)
        elif arg_s == outfit_slot and outfit_slot is not None:
            slots[loc] = outfit
            outfit_slots.add(loc)

    stack: list[tuple[Any, str | None]] = []
    tested_pose = False
    matched_pose = False
    tested_outfit = False
    matched_outfit = False

    def _combine_tag(a: str | None, b: str | None) -> str | None:
        if a == b:
            return a
        return a or b

    pc = start
    steps = 0
    while start <= pc < end and steps < 1000:
        steps += 1
        cur = ins[pc]
        op = cur.mnemonic
        if op == "nop":
            pc += 1
        elif op == "push_string":
            stack.append((cur.text, None))
            pc += 1
        elif op in _INT_PUSHES or op == "push_f32":
            stack.append((cur.operands["value"], None))
            pc += 1
        elif op == "push_nil":
            stack.append((None, None))
            pc += 1
        elif op == "push_true":
            stack.append((True, None))
            pc += 1
        elif op == "push_false":
            stack.append((False, None))
            pc += 1
        elif op == "push_top":
            stack.append(stack[-1] if stack else (_UNKNOWN, None))
            pc += 1
        elif op == "push_stack":
            s = cur.operands["value"]
            tag = "pose" if s in pose_slots else "outfit" if s in outfit_slots else None
            stack.append((slots.get(s, _UNKNOWN), tag))
            pc += 1
        elif op == "pop_stack":
            val = stack.pop()[0] if stack else _UNKNOWN
            slots[cur.operands["value"]] = val
            pc += 1
        elif op == "push_global":
            stack.append((_UNKNOWN, None))
            pc += 1
        elif op == "pop_global":
            if stack:
                stack.pop()
            pc += 1
        elif op in ("push_global_table", "push_local_table"):
            if stack:
                stack.pop()
            stack.append((_UNKNOWN, None))
            pc += 1
        elif op in ("pop_global_table", "pop_local_table"):
            if len(stack) >= 2:
                del stack[-2:]
            else:
                stack.clear()
            pc += 1
        elif op == "push_return":
            stack.append((_UNKNOWN, None))
            pc += 1
        elif op == "neg":
            if stack:
                v, t = stack.pop()
                if v is not _UNKNOWN and type(v) in (int, float):
                    stack.append((-v, t))
                else:
                    stack.append((_UNKNOWN, t))
            pc += 1
        elif op == "add":
            if len(stack) >= 2:
                (b, tb), (a, ta) = stack.pop(), stack.pop()
                if isinstance(a, str) and isinstance(b, str):
                    stack.append((a + b, None))
                elif type(a) is int and type(b) is int:
                    stack.append((a + b, _combine_tag(ta, tb)))
                else:
                    stack.append((_UNKNOWN, _combine_tag(ta, tb)))
            else:
                stack.clear()
            pc += 1
        elif op in ("sub", "mul", "div", "mod"):
            if len(stack) >= 2:
                (b, tb), (a, ta) = stack.pop(), stack.pop()
                tag = _combine_tag(ta, tb)
                if type(a) is int and type(b) is int:
                    if op == "sub":
                        stack.append((a - b, tag))
                    elif op == "mul":
                        stack.append((a * b, tag))
                    elif op == "div":
                        stack.append((a // b, tag) if b else (_UNKNOWN, tag))
                    else:
                        stack.append((a % b, tag) if b else (_UNKNOWN, tag))
                else:
                    stack.append((_UNKNOWN, tag))
            else:
                stack.clear()
            pc += 1
        elif op in ("set_e", "set_ne", "set_g", "set_ge", "set_l", "set_le"):
            if len(stack) >= 2:
                (b, tb), (a, ta) = stack.pop(), stack.pop()
                tag = _combine_tag(ta, tb)
                if a is _UNKNOWN or b is _UNKNOWN:
                    stack.append((_UNKNOWN, tag))
                elif op == "set_e":
                    stack.append((1 if (type(a) is type(b) and a == b) else 0, tag))
                elif op == "set_ne":
                    stack.append((0 if (type(a) is type(b) and a == b) else 1, tag))
                elif type(a) in (int, float) and type(b) in (int, float):
                    res = (
                        a > b if op == "set_g"
                        else a >= b if op == "set_ge"
                        else a < b if op == "set_l"
                        else a <= b
                    )
                    stack.append((1 if res else 0, tag))
                else:
                    stack.append((_UNKNOWN, tag))
            else:
                stack.clear()
            pc += 1
        elif op == "and":
            if len(stack) >= 2:
                (b, tb), (a, ta) = stack.pop(), stack.pop()
                tag = _combine_tag(ta, tb)
                if a is not _UNKNOWN and not a:
                    stack.append((0, tag))
                elif b is not _UNKNOWN and not b:
                    stack.append((0, tag))
                elif a is not _UNKNOWN and b is not _UNKNOWN:
                    stack.append((1 if (a and b) else 0, tag))
                else:
                    stack.append((_UNKNOWN, tag))
            else:
                stack.clear()
            pc += 1
        elif op == "or":
            if len(stack) >= 2:
                (b, tb), (a, ta) = stack.pop(), stack.pop()
                tag = _combine_tag(ta, tb)
                if a is not _UNKNOWN and a:
                    stack.append((1, tag))
                elif b is not _UNKNOWN and b:
                    stack.append((1, tag))
                elif a is not _UNKNOWN and b is not _UNKNOWN:
                    stack.append((1 if (a or b) else 0, tag))
                else:
                    stack.append((_UNKNOWN, tag))
            else:
                stack.clear()
            pc += 1
        elif op == "jz":
            cond, ctag = stack.pop() if stack else (_UNKNOWN, None)
            target = cur.operands["target"]
            if ctag == "pose" and cond is not _UNKNOWN:
                tested_pose = True
                if cond:
                    matched_pose = True
            elif ctag == "outfit" and cond is not _UNKNOWN:
                tested_outfit = True
                if cond:
                    matched_outfit = True
            if cond is not _UNKNOWN:
                if not cond:
                    if target >= end_off:
                        break
                    nxt = off_to_idx.get(target)
                    if nxt is None or nxt <= pc:
                        return None
                    pc = nxt
                else:
                    pc += 1
            else:
                # Unknown runtime condition: fail closed if either arm writes a
                # non-bubble resource string to res_local.
                t_idx = end if target >= end_off else off_to_idx.get(target)
                if t_idx is None or t_idx <= pc:
                    return None
                true_writes = _branch_writes_local(ins, pc + 1, t_idx, res_local)
                # Detect an else-arm if true-arm ends with a forward jmp.
                else_end = t_idx
                if (
                    t_idx > pc + 1
                    and ins[t_idx - 1].mnemonic == "jmp"
                    and ins[t_idx - 1].operands.get("target", -1) > target
                ):
                    jmp_t = ins[t_idx - 1].operands["target"]
                    else_end = end if jmp_t >= end_off else off_to_idx.get(jmp_t, t_idx)
                else_writes = (
                    _branch_writes_local(ins, t_idx, else_end, res_local)
                    if else_end > t_idx
                    else False
                )
                if not true_writes and not else_writes:
                    pc = else_end
                elif (
                    (not true_writes or _branch_only_bubble_writes(ins, pc + 1, t_idx, res_local))
                    and (not else_writes or _branch_only_bubble_writes(ins, t_idx, else_end, res_local))
                ):
                    pc = else_end
                else:
                    return None
        elif op == "jmp":
            target = cur.operands["target"]
            if target >= end_off:
                break
            nxt = off_to_idx.get(target)
            if nxt is None or nxt <= pc:
                return None
            pc = nxt
        elif op in ("ret", "retv"):
            return None
        elif op in ("call", "syscall"):
            stack.clear()
            pc += 1
        else:
            return None

    if steps >= 1000:
        return None
    res = slots.get(res_local)
    if not isinstance(res, str):
        return None
    rm = _chr_root_match(res)
    if rm is None:
        return None
    if tested_pose and not matched_pose:
        return None
    if tested_outfit and not matched_outfit and not allow_fallthrough_empty_outfit:
        return None
    return rm[1]


def _linear_call_arguments(
    span: Any, target: int, target_argc: int, allowed_calls: set[int]
) -> list[Any] | None:
    """Decode exact constant/arg-ref expressions passed to ``target`` in a straight-line function."""
    if span.syscalls:
        return None
    if span.calls.count(target) != 1 or not all(c in allowed_calls for c in span.calls):
        return None
    ins = span.instructions
    if not ins or ins[0].mnemonic != "init_stack":
        return None
    nargs = span.args
    arg_map = {-(nargs + 1) + i: _ArgRef(i) for i in range(nargs)}
    locals_env: dict[int, Any] = dict(arg_map)
    stack: list[Any] = []
    captured: list[Any] | None = None

    for item in ins[1:]:
        op = item.mnemonic
        if op == "nop":
            continue
        if op == "push_nil":
            stack.append(_ConstVal(None))
        elif op == "push_true":
            stack.append(_ConstVal(True))
        elif op == "push_false":
            stack.append(_ConstVal(False))
        elif op in _INT_PUSHES or op == "push_f32":
            stack.append(_ConstVal(item.operands["value"]))
        elif op == "push_string":
            stack.append(_ConstVal(item.text))
        elif op == "push_stack":
            stack.append(locals_env.get(item.operands["value"], _UNKNOWN))
        elif op == "pop_stack":
            locals_env[item.operands["value"]] = stack.pop() if stack else _UNKNOWN
        elif op == "neg":
            if stack and isinstance(stack[-1], _ConstVal) and type(stack[-1].value) in (int, float):
                stack[-1] = _ConstVal(-stack[-1].value)
            elif stack:
                stack[-1] = _UNKNOWN
        elif op == "call":
            callee = item.operands["target"]
            if callee == target:
                if len(stack) < target_argc:
                    return None
                captured = stack[-target_argc:] if target_argc else []
                if target_argc:
                    del stack[-target_argc:]
            else:
                stack.clear()
        elif op in ("ret", "retv"):
            continue
        else:
            return None
    return captured


def _forwarded_call_target(span: Any) -> int | None:
    """Return callee if ``span`` is an exact argument-forwarding thin wrapper."""
    body = span.instructions
    if not body or body[0].mnemonic != "init_stack" or span.locals != 0 or span.syscalls:
        return None
    argc = span.args
    if len(body) < argc + 3:
        return None
    expected = list(range(-(argc + 1), -1))
    forwarded = body[1 : 1 + argc]
    if [x.mnemonic for x in forwarded] != ["push_stack"] * argc:
        return None
    if [x.operands.get("value") for x in forwarded] != expected:
        return None
    call_ins = body[1 + argc]
    if call_ins.mnemonic != "call":
        return None
    tail = body[2 + argc :]
    if not tail or any(x.mnemonic != "ret" for x in tail):
        return None
    return call_ins.operands.get("target")


def _split_four_arg_apply(span: Any) -> tuple[int, int] | None:
    """Match a 4-arg apply wrapper forwarding 3 args + calling a 0-arg cleanup."""
    body = span.instructions
    if (
        span.args != 4
        or span.locals != 0
        or span.syscalls
        or len(body) < 7
        or [x.mnemonic for x in body[1:6]] != ["push_stack"] * 3 + ["call", "call"]
        or [x.operands.get("value") for x in body[1:4]] != [-5, -4, -3]
        or any(x.mnemonic != "ret" for x in body[6:])
    ):
        return None
    return body[4].operands["target"], body[5].operands["target"]


def _compared_ints_for_slot(ins: Sequence[Any], target_slot: int) -> set[int]:
    """Return all integers compared against ``target_slot`` via ``set_e; jz``."""
    found: set[int] = set()
    for idx in range(max(0, len(ins) - 3)):
        matched = _match_slot_eq_int(ins, idx)
        if matched is not None and matched[0] == target_slot:
            found.add(matched[1])
    return found


def _discover_lifecycle(
    functions: Sequence[Any],
    by_start: dict[int, Any],
    dispatcher: Any,
    known_actors: set[int],
) -> tuple[dict[int, HideTargetSpec], dict[int, int]]:
    """Discover portrait hide (clear) and apply (commit) targets structurally."""
    hide_targets: dict[int, HideTargetSpec] = {}
    apply_targets: dict[int, int] = {}
    if not known_actors:
        return hide_targets, apply_targets

    ordered = sorted(functions, key=lambda f: f.start)
    candidates: list[tuple[Any, Any, Any, set[int]]] = []

    for clear_f, apply_f in zip(ordered, ordered[1:]):
        if not (
            clear_f.end == apply_f.start
            and clear_f.args == 2
            and clear_f.locals == 0
            and not clear_f.syscalls
            and apply_f.args in (2, 3, 4)
            and apply_f.locals == 0
            and not apply_f.syscalls
        ):
            continue
        clear_del_addr = _forwarded_call_target(clear_f)
        if clear_del_addr is None or clear_del_addr not in by_start:
            continue
        clear_del = by_start[clear_del_addr]
        if clear_del.args != 2 or clear_del.locals != 0 or clear_del.syscalls:
            continue

        apply_cleanup = None
        if apply_f.args == 4:
            split = _split_four_arg_apply(apply_f)
            if split is None:
                continue
            apply_del_addr, cleanup_addr = split
            apply_cleanup = by_start.get(cleanup_addr)
            if apply_cleanup is None or apply_cleanup.args != 0 or not apply_cleanup.syscalls:
                continue
        else:
            apply_del_addr = _forwarded_call_target(apply_f)
        if apply_del_addr is None or apply_del_addr not in by_start:
            continue
        apply_del = by_start[apply_del_addr]
        if apply_del.args not in (2, 3):
            continue

        # Check clear body checks actor IDs overlapping the dispatcher's actor table.
        if not clear_del.calls:
            clear_body = clear_del
        elif len(clear_del.calls) == 1 and clear_del.calls[0] in by_start:
            inner = by_start[clear_del.calls[0]]
            if inner.args != 2 or inner.syscalls:
                continue
            clear_body = inner
        else:
            continue

        clear_actors = _compared_ints_for_slot(clear_body.instructions, -3)
        min_overlap = min(2, len(known_actors))
        if len(clear_actors & known_actors) < min_overlap:
            continue

        # Check apply delegate has balanced portrait GraphLoad/PartsLoad/PrimSetNull/MotionAlpha cluster
        # and does not itself define CHR_ roots.
        if any(
            item.mnemonic == "push_string" and _chr_root_match(item.text) is not None
            for item in apply_del.instructions
        ):
            continue
        sc_counts = Counter(apply_del.syscalls)
        if apply_cleanup is not None:
            sc_counts.update(apply_cleanup.syscalls)
        g_cnt = sc_counts["GraphLoad"]
        p_cnt = sc_counts["PartsLoad"]
        if not (
            g_cnt >= 2
            and p_cnt >= 2
            and g_cnt in (p_cnt, p_cnt * 2)
            and sc_counts["PrimSetNull"] >= p_cnt
            and sc_counts["MotionAlpha"] >= 2
        ):
            continue

        candidates.append((clear_f, apply_f, clear_del, clear_actors))

    if len(candidates) != 1:
        return hide_targets, apply_targets

    clear_f, apply_f, clear_del, clear_actors = candidates[0]
    actor_set = frozenset(clear_actors)
    clear_spec = HideTargetSpec(
        target=clear_f.start,
        args=clear_f.args,
        kind="single",
        actor_arg_index=0,
        mode_arg_index=1,
        known_actors=actor_set,
    )
    hide_targets[clear_f.start] = clear_spec
    if clear_del.start != clear_f.start:
        hide_targets[clear_del.start] = HideTargetSpec(
            target=clear_del.start,
            args=clear_del.args,
            kind="single",
            actor_arg_index=0,
            mode_arg_index=1,
            known_actors=actor_set,
        )
    apply_targets[apply_f.start] = apply_f.args

    # Discover batch/all-actor hide wrappers and per-actor hide wrappers.
    clear_addrs = {clear_f.start, clear_del.start}
    apply_addrs = {apply_f.start}
    if apply_f.calls:
        apply_addrs.add(apply_f.calls[0])

    for f in ordered:
        if f.start in hide_targets or f.start in apply_targets or f.start == dispatcher.start:
            continue
        if f.syscalls or not f.calls:
            continue
        if not any(c in clear_addrs for c in f.calls):
            continue
        if not all(c in (clear_addrs | apply_addrs) for c in f.calls):
            continue
        # Decode literal actor IDs passed to clear calls in straight-line code.
        ins = f.instructions
        if any(x.mnemonic in ("jz", "jmp") for x in ins):
            continue
        # Single-actor fixed hide wrapper: calls clear once with constant actor.
        if len(f.calls) == 1 and f.calls[0] in clear_addrs:
            cargs = _linear_call_arguments(f, f.calls[0], 2, clear_addrs)
            if (
                cargs is not None
                and isinstance(cargs[0], _ConstVal)
                and type(cargs[0].value) is int
                and cargs[0].value in actor_set
            ):
                mode_idx = cargs[1].index if isinstance(cargs[1], _ArgRef) else None
                hide_targets[f.start] = HideTargetSpec(
                    target=f.start,
                    args=f.args,
                    kind="single",
                    actor_arg_index=None,
                    mode_arg_index=mode_idx,
                    fixed_actor=cargs[0].value,
                    known_actors=actor_set,
                )
            continue
        # Batch/all-actor hide: calls clear >= 3 times with distinct known actor IDs.
        batch_actors: list[int] = []
        nargs = f.args
        arg_map = {-(nargs + 1) + i: _ArgRef(i) for i in range(nargs)}
        stk: list[Any] = []
        ok = True
        for item in ins[1:]:
            op = item.mnemonic
            if op == "push_nil":
                stk.append(_ConstVal(None))
            elif op in _INT_PUSHES:
                stk.append(_ConstVal(item.operands["value"]))
            elif op == "neg" and stk and isinstance(stk[-1], _ConstVal) and type(stk[-1].value) is int:
                stk[-1] = _ConstVal(-stk[-1].value)
            elif op == "push_stack":
                stk.append(arg_map.get(item.operands["value"], _UNKNOWN))
            elif op == "call":
                callee = item.operands["target"]
                if callee in clear_addrs:
                    if len(stk) < 2:
                        ok = False
                        break
                    a0 = stk[-2]
                    del stk[-2:]
                    if isinstance(a0, _ConstVal) and type(a0.value) is int:
                        batch_actors.append(a0.value)
                    else:
                        ok = False
                        break
                else:
                    stk.clear()
            elif op in ("ret", "retv", "nop"):
                continue
            else:
                ok = False
                break
        if ok and len(set(batch_actors) & known_actors) >= min(3, len(known_actors)):
            hide_targets[f.start] = HideTargetSpec(
                target=f.start,
                args=f.args,
                kind="all",
                actors=tuple(dict.fromkeys(batch_actors)),
                known_actors=actor_set,
            )

    return hide_targets, apply_targets


def _discover_bubble_targets(
    functions: Sequence[Any],
    dispatcher: Any,
    outfit_slot: int | None,
) -> dict[int, BubbleTargetSpec]:
    """Discover a 1-arg global bubble mode setter if proven by dispatcher ``_吹出`` or outfit+10/+20."""
    ins = dispatcher.instructions
    n = len(ins)
    bubble_globals: set[int] = set()
    for idx in range(n - 3):
        if ins[idx].mnemonic != "push_global":
            continue
        gid = ins[idx].operands.get("value")
        val, after_val = _int_literal(ins, idx + 1)
        if (
            val is None
            or after_val + 1 >= n
            or ins[after_val].mnemonic != "set_e"
            or ins[after_val + 1].mnemonic != "jz"
        ):
            continue
        false_target = ins[after_val + 1].operands.get("target", -1)
        # Check whether the true-branch either appends a _吹出 string or offsets outfit_slot by +10/+20.
        k = after_val + 2
        while k < n and ins[k].offset < false_target:
            cur = ins[k]
            if cur.mnemonic == "push_string" and cur.text and "_吹出" in cur.text:
                bubble_globals.add(gid)
                break
            if (
                outfit_slot is not None
                and k + 3 < n
                and cur.mnemonic == "push_stack"
                and cur.operands.get("value") == outfit_slot
                and ins[k + 1].mnemonic in _INT_PUSHES
                and ins[k + 1].operands.get("value") in (10, 20)
                and ins[k + 2].mnemonic == "add"
                and ins[k + 3].mnemonic == "pop_stack"
                and ins[k + 3].operands.get("value") == outfit_slot
            ):
                bubble_globals.add(gid)
                break
            k += 1

    if len(bubble_globals) != 1:
        return {}
    gid = next(iter(bubble_globals))
    found: dict[int, BubbleTargetSpec] = {}
    for f in functions:
        if f.args != 1 or f.locals != 0 or f.syscalls or f.calls or len(f.instructions) > 36:
            continue
        writes = [
            i for i in f.instructions if i.mnemonic == "pop_global"
        ]
        if not writes or any(i.operands.get("value") != gid for i in writes):
            continue
        # Extract explicitly compared mode integers on arg 0 (slot -2)
        modes = _compared_ints_for_slot(f.instructions, -2)
        # Include 0 if the function also writes 0 on fallthrough/default
        for idx in range(1, len(f.instructions)):
            if (
                f.instructions[idx].mnemonic == "pop_global"
                and f.instructions[idx].operands.get("value") == gid
            ):
                v, _ = _int_literal(f.instructions, idx - 1)
                if v is not None:
                    modes.add(v)
        found[f.start] = BubbleTargetSpec(
            target=f.start,
            args=f.args,
            global_id=gid,
            allowed_modes=frozenset(modes),
        )
    return found


def _discover_expression_targets(
    functions: Sequence[Any],
    dispatcher: Any,
    known_actors: set[int],
) -> dict[int, ExpressionTargetSpec]:
    """Discover dedicated direct ``PartsSelect`` expression-change functions."""
    found: dict[int, ExpressionTargetSpec] = {}
    if not known_actors:
        return found
    for f in functions:
        if f.start == dispatcher.start or f.args < 2:
            continue
        sc_set = set(f.syscalls)
        if "PartsSelect" not in sc_set or "GraphLoad" in sc_set or "PartsLoad" in sc_set:
            continue
        ins = f.instructions
        sc_map = _syscall_map(f)
        arg_slots = range(-(f.args + 1), -1)
        # Find an arg slot that branches over actor IDs overlapping known_actors.
        actor_slot: int | None = None
        actor_ids: set[int] = set()
        for slot in arg_slots:
            compared = _compared_ints_for_slot(ins, slot)
            if len(compared & known_actors) >= min(2, len(known_actors)):
                if actor_slot is not None:
                    actor_slot = None
                    break
                actor_slot = slot
                actor_ids = compared
        if actor_slot is None:
            continue
        # Find the arg slot passed as the 2nd argument to PartsSelect(part, frame).
        frame_slots: set[int] = set()
        for idx, name in sc_map.items():
            if name != "PartsSelect" or idx < 1:
                continue
            prev = ins[idx - 1]
            if prev.mnemonic == "push_stack":
                s = prev.operands.get("value")
                if s in arg_slots and s != actor_slot:
                    frame_slots.add(s)
        if len(frame_slots) != 1:
            continue
        frame_slot = next(iter(frame_slots))
        found[f.start] = ExpressionTargetSpec(
            target=f.start,
            args=f.args,
            actor_arg_index=actor_slot + f.args + 1,
            frame_arg_index=frame_slot + f.args + 1,
            known_actors=frozenset(actor_ids),
        )
    return found


def _dispatcher_accepts_nil_slot(ins: Sequence[Any], slot: int | None, limit_idx: int) -> bool:
    """Return True if the dispatcher explicitly checks ``slot == Nil`` or ``slot != Nil``."""
    if slot is None:
        return False
    n = min(len(ins), limit_idx)
    for idx in range(max(0, n - 3)):
        if (
            ins[idx].mnemonic == "push_stack"
            and ins[idx].operands.get("value") == slot
            and ins[idx + 1].mnemonic == "push_nil"
            and ins[idx + 2].mnemonic in ("set_e", "set_ne")
            and ins[idx + 3].mnemonic == "jz"
        ):
            return True
    return False


@dataclass
class PortraitCatalog:
    dispatcher: int | None = None
    dispatcher_args: int = 0
    wrappers: dict[int, tuple[int, int, int, int]] = field(default_factory=dict)
    bases: dict[int, str] = field(default_factory=dict)
    poses: dict[int, dict[int, str]] = field(default_factory=dict)
    outfits: dict[int, dict[int, str]] = field(default_factory=dict)
    size_suffixes: dict[int, str] = field(default_factory=dict)
    non_show_size_codes: frozenset[int] = frozenset()
    actor_slot: int | None = None
    pose_slot: int | None = None
    outfit_slot: int | None = None
    frame_slot: int | None = None
    size_slot: int | None = None
    hide_targets: dict[int, HideTargetSpec] = field(default_factory=dict)
    apply_targets: dict[int, int] = field(default_factory=dict)
    bubble_targets: dict[int, BubbleTargetSpec] = field(default_factory=dict)
    expression_targets: dict[int, ExpressionTargetSpec] = field(default_factory=dict)
    partial_wrappers: dict[int, PartialWrapperSpec] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)

    _dispatcher_ins: tuple[Any, ...] = field(default=(), repr=False)
    _actor_branches: dict[int, ActorBranch] = field(default_factory=dict, repr=False)
    _wrapper_specs: dict[int, WrapperSpec] = field(default_factory=dict, repr=False)
    _body_base_cache: dict[tuple[int, int, int, bool], str | None] = field(
        default_factory=dict, repr=False
    )
    _identity_arg_indices: tuple[int, int, int, int] | None = field(
        default=None, repr=False
    )
    _size_arg_index: int | None = field(default=None, repr=False)
    _local_aliases: dict[int, int] = field(default_factory=dict, repr=False)
    _nil_pose_supported: bool = field(default=False, repr=False)
    _nil_outfit_supported: bool = field(default=False, repr=False)

    def resolve_body_base(
        self,
        actor: int,
        pose: int,
        outfit: int,
        *,
        allow_fallthrough_empty_outfit: bool = False,
    ) -> str | None:
        """Resolve ``bodyBase`` (without size suffix) strictly from the dispatcher's bytecode."""
        if (
            self.dispatcher is None
            or self.actor_slot is None
            or type(actor) is not int
            or type(pose) is not int
            or type(outfit) is not int
        ):
            return None
        key = (actor, pose, outfit, bool(allow_fallthrough_empty_outfit))
        if key in self._body_base_cache:
            return self._body_base_cache[key]
        branch = self._actor_branches.get(actor)
        if branch is None:
            self._body_base_cache[key] = None
            return None
        resolved = _evaluate_actor_branch(
            self._dispatcher_ins,
            branch,
            actor_slot=self.actor_slot,
            pose_slot=self.pose_slot,
            outfit_slot=self.outfit_slot,
            pose=pose,
            outfit=outfit,
            allow_fallthrough_empty_outfit=allow_fallthrough_empty_outfit,
            local_aliases=self._local_aliases,
        )
        self._body_base_cache[key] = resolved
        return resolved

    def resolve_body_resource(
        self,
        actor: int,
        pose: int,
        outfit: int,
        size_code: int,
        *,
        allow_fallthrough_empty_outfit: bool = False,
    ) -> str | None:
        """Resolve full body resource name including size suffix when both are proven."""
        if type(size_code) is not int or size_code not in self.size_suffixes:
            return None
        base = self.resolve_body_base(
            actor,
            pose,
            outfit,
            allow_fallthrough_empty_outfit=allow_fallthrough_empty_outfit,
        )
        if base is None:
            return None
        return base + self.size_suffixes[size_code]

    @staticmethod
    def _eval_call_expr(
        expr: Any, args: Sequence[Any], dyn: set[int]
    ) -> tuple[bool, Any]:
        """Return ``(known, value)`` for a wrapper argument expression."""
        if isinstance(expr, _ConstVal):
            return True, expr.value
        if isinstance(expr, _ArgRef):
            idx = expr.index
            if 0 <= idx < len(args) and idx not in dyn:
                return True, args[idx]
            return False, None
        return False, None

    def _annotate_show(
        self,
        call: dict[str, Any],
        identity: tuple[int, int, int, int],
        size_known: bool,
        size_val: Any,
        *,
        from_wrapper: bool,
    ) -> dict[str, Any]:
        if size_known and type(size_val) is int and size_val in self.non_show_size_codes:
            return call
        actor, pose, outfit, frame = identity
        call["native_identity"] = [actor, pose, outfit, frame]
        call["event_kind"] = "portrait_show"
        body_base = self.resolve_body_base(
            actor, pose, outfit, allow_fallthrough_empty_outfit=from_wrapper
        )
        if body_base is not None:
            call["bodyBase"] = body_base
        if size_known and type(size_val) is int and size_val in self.size_suffixes:
            call["sizeCode"] = size_val
            if body_base is not None:
                call["bodyResource"] = body_base + self.size_suffixes[size_val]
        return call

    def annotate(self, call: dict[str, Any]) -> dict[str, Any]:
        """Annotate one ``original_dialogue_index`` call record in-place."""
        target = call.get("target")
        if type(target) is not int:
            return call
        args = call.get("literal_arguments") or ()
        dyn = set(call.get("dynamicArguments") or ())

        # 1. Verified 4-constant portrait wrapper
        wspec = self._wrapper_specs.get(target)
        if wspec is not None:
            size_known, size_val = self._eval_call_expr(wspec.size_expr, args, dyn)
            return self._annotate_show(
                call, wspec.identity, size_known, size_val, from_wrapper=True
            )

        # 2. Partial-constant wrapper calling the portrait dispatcher
        pspec = self.partial_wrappers.get(target)
        if pspec is not None:
            resolved_ids = [
                self._eval_call_expr(expr, args, dyn) for expr in pspec.identity_exprs
            ]
            size_known, size_val = self._eval_call_expr(pspec.size_expr, args, dyn)
            if all(known and type(val) is int for known, val in resolved_ids):
                identity = tuple(val for _, val in resolved_ids)
                return self._annotate_show(
                    call, identity, size_known, size_val, from_wrapper=False  # type: ignore[arg-type]
                )
            (ak, av), (pk, pv), (ok, ov), (fk, fv) = resolved_ids
            if ak and type(av) is int and av in self.bases:
                if (
                    pk and pv is None
                    and ok and ov is None
                    and fk and type(fv) is int
                    and self._nil_pose_supported
                    and self._nil_outfit_supported
                ):
                    call["event_kind"] = "portrait_expression"
                    call["native_actor"] = av
                    call["expressionFrame"] = fv
                    return call
                if (
                    pk and pv is None
                    and ok and type(ov) is int
                    and ov in self.outfits.get(av, {})
                    and self._nil_pose_supported
                ):
                    call["event_kind"] = "portrait_outfit"
                    call["native_actor"] = av
                    call["native_outfit"] = ov
                    call["outfitSuffix"] = self.outfits[av][ov]
                    if fk and type(fv) is int:
                        call["expressionFrame"] = fv
                    return call
            return call

        # 3. Direct call to the portrait dispatcher itself
        if (
            self.dispatcher is not None
            and target == self.dispatcher
            and self._identity_arg_indices is not None
            and len(args) == self.dispatcher_args
        ):
            a_i, p_i, o_i, f_i = self._identity_arg_indices
            s_i = self._size_arg_index
            size_known = s_i is not None and 0 <= s_i < len(args) and s_i not in dyn
            size_val = args[s_i] if size_known and s_i is not None else None
            if all(i not in dyn and type(args[i]) is int for i in (a_i, p_i, o_i, f_i)):
                identity = (args[a_i], args[p_i], args[o_i], args[f_i])
                return self._annotate_show(
                    call, identity, size_known, size_val, from_wrapper=False
                )
            if a_i not in dyn and type(args[a_i]) is int and args[a_i] in self.bases:
                actor_v = args[a_i]
                if (
                    p_i not in dyn and args[p_i] is None
                    and o_i not in dyn and args[o_i] is None
                    and f_i not in dyn and type(args[f_i]) is int
                    and self._nil_pose_supported
                    and self._nil_outfit_supported
                ):
                    call["event_kind"] = "portrait_expression"
                    call["native_actor"] = actor_v
                    call["expressionFrame"] = args[f_i]
                    return call
                if (
                    p_i not in dyn and args[p_i] is None
                    and o_i not in dyn and type(args[o_i]) is int
                    and args[o_i] in self.outfits.get(actor_v, {})
                    and self._nil_pose_supported
                ):
                    call["event_kind"] = "portrait_outfit"
                    call["native_actor"] = actor_v
                    call["native_outfit"] = args[o_i]
                    call["outfitSuffix"] = self.outfits[actor_v][args[o_i]]
                    if f_i not in dyn and type(args[f_i]) is int:
                        call["expressionFrame"] = args[f_i]
                    return call
            return call

        # 4. Portrait hide / exit
        hspec = self.hide_targets.get(target)
        if hspec is not None:
            call["event_kind"] = "portrait_hide"
            if hspec.kind == "all":
                call["hideAll"] = True
                if hspec.actors:
                    call["native_actors"] = list(hspec.actors)
            else:
                if hspec.fixed_actor is not None:
                    call["native_actor"] = hspec.fixed_actor
                elif (
                    hspec.actor_arg_index is not None
                    and 0 <= hspec.actor_arg_index < len(args)
                    and hspec.actor_arg_index not in dyn
                    and type(args[hspec.actor_arg_index]) is int
                ):
                    call["native_actor"] = args[hspec.actor_arg_index]
                if (
                    hspec.mode_arg_index is not None
                    and 0 <= hspec.mode_arg_index < len(args)
                    and hspec.mode_arg_index not in dyn
                    and (args[hspec.mode_arg_index] is None or type(args[hspec.mode_arg_index]) is int)
                ):
                    call["mode"] = args[hspec.mode_arg_index]
            return call

        # 5. Portrait apply / commit
        if target in self.apply_targets:
            call["event_kind"] = "portrait_apply"
            return call

        # 6. Portrait bubble mode setter
        bspec = self.bubble_targets.get(target)
        if bspec is not None:
            call["event_kind"] = "portrait_bubble"
            if len(args) >= 1 and 0 not in dyn and type(args[0]) is int:
                if not bspec.allowed_modes or args[0] in bspec.allowed_modes:
                    call["bubble_mode"] = args[0]
            return call

        # 7. Dedicated direct expression switch
        espec = self.expression_targets.get(target)
        if espec is not None:
            call["event_kind"] = "portrait_expression"
            if espec.fixed_actor is not None:
                call["native_actor"] = espec.fixed_actor
            elif (
                espec.actor_arg_index is not None
                and 0 <= espec.actor_arg_index < len(args)
                and espec.actor_arg_index not in dyn
                and type(args[espec.actor_arg_index]) is int
            ):
                call["native_actor"] = args[espec.actor_arg_index]
            if (
                0 <= espec.frame_arg_index < len(args)
                and espec.frame_arg_index not in dyn
                and type(args[espec.frame_arg_index]) is int
            ):
                call["expressionFrame"] = args[espec.frame_arg_index]
            return call

        return call


def discover_portraits(functions: Iterable[Any]) -> PortraitCatalog:
    """Discover portrait dispatcher, wrappers, resource tables, and lifecycle helpers.

    ``functions`` must be the function-span sequence produced by
    ``native_portrait_acceptance._function_spans(doc)``.
    """
    spans = list(functions)
    by_start = {f.start: f for f in spans}

    # 1. Locate portrait dispatcher structurally.
    candidates: list[tuple[Any, dict[int, str], dict[int, int], tuple[int, int, int], int, dict[int, ActorBranch]]] = []
    for f in spans:
        if f.args < 5:
            continue
        sc_set = set(f.syscalls)
        if "GraphLoad" not in sc_set or "PartsLoad" not in sc_set:
            continue
        ins = f.instructions
        if any(item.mnemonic.startswith("unknown") for item in ins):
            continue
        if not any(
            item.mnemonic == "push_string" and _chr_root_match(item.text) is not None
            for item in ins
        ):
            continue
        sc_map = _syscall_map(f)
        boundary = _find_load_boundary(ins, sc_map)
        if boundary is None:
            continue
        load_idx, _face_copy_idx, res_local = boundary
        off_to_idx = {item.offset: idx for idx, item in enumerate(ins)}
        arg_slots = range(-(f.args + 1), -1)
        actor_info = _find_actor_branches(ins, off_to_idx, arg_slots, load_idx, res_local)
        if actor_info is None:
            continue
        actor_slot, actor_branches = actor_info
        candidates.append((f, sc_map, off_to_idx, boundary, actor_slot, actor_branches))

    if len(candidates) != 1:
        reason = (
            "未发现符合立绘分派器结构的函数"
            if not candidates
            else f"发现 {len(candidates)} 个候选立绘分派器，结构不唯一，拒绝猜测"
        )
        return PortraitCatalog(diagnostics={"status": "unresolved", "reason": reason})

    disp, sc_map, off_to_idx, boundary, actor_slot, actor_branches = candidates[0]
    load_idx, face_copy_idx, res_local = boundary
    ins = disp.instructions
    arg_slots = range(-(disp.args + 1), -1)

    # 2. Prove pose, outfit, size, and frame slots.
    local_aliases = _local_aliases_for_args(ins, off_to_idx, arg_slots, load_idx)
    pose_slot, outfit_slot = _discover_pose_outfit_slots(
        ins, actor_branches, res_local, arg_slots, actor_slot, local_aliases
    )
    actor_end_idx = max(br.branch_end for br in actor_branches.values())
    excluded_for_size = {
        s for s in (actor_slot, pose_slot, outfit_slot) if s is not None
    }
    size_slot, size_suffixes, non_show_size_codes = _discover_size_rules(
        ins,
        off_to_idx,
        sc_map,
        load_idx,
        face_copy_idx,
        res_local,
        arg_slots,
        excluded_for_size,
        actor_end_idx,
    )
    frame_slot = _discover_frame_slot(
        ins,
        off_to_idx,
        sc_map,
        arg_slots,
        actor_slot,
        pose_slot,
        outfit_slot,
        size_slot,
    )

    # 3. Extract flat (bases, poses, outfits) summary via portrait_table and actor_branches.
    t_bases, t_poses, t_outfits = portrait_table(ins, actor_slot)
    bases = dict(t_bases)
    for aid, br in actor_branches.items():
        bases.setdefault(aid, br.base_name)
    poses = {aid: dict(t_poses.get(aid, {})) for aid in bases}
    outfits = {aid: dict(t_outfits.get(aid, {})) for aid in bases}

    # 4. Discover portrait hide/apply, bubble, and direct expression switch helpers.
    known_actors = set(bases)
    hide_targets, apply_targets = _discover_lifecycle(spans, by_start, disp, known_actors)
    bubble_targets = _discover_bubble_targets(spans, disp, outfit_slot)
    expression_targets = _discover_expression_targets(spans, disp, known_actors)

    # 5. Discover portrait wrappers (4-constant and partial-constant) + 2-hop aliases.
    wrappers: dict[int, tuple[int, int, int, int]] = {}
    wrapper_specs: dict[int, WrapperSpec] = {}
    partial_wrappers: dict[int, PartialWrapperSpec] = {}

    identity_arg_indices: tuple[int, int, int, int] | None = None
    size_arg_index = (size_slot + disp.args + 1) if size_slot is not None else None
    if None not in (actor_slot, pose_slot, outfit_slot, frame_slot):
        identity_arg_indices = (
            actor_slot + disp.args + 1,
            pose_slot + disp.args + 1,  # type: ignore[operator]
            outfit_slot + disp.args + 1,  # type: ignore[operator]
            frame_slot + disp.args + 1,  # type: ignore[operator]
        )
        allowed_calls = {disp.start} | set(apply_targets)
        for f in spans:
            if f.start == disp.start or disp.start not in f.calls or f.syscalls:
                continue
            cargs = _linear_call_arguments(f, disp.start, disp.args, allowed_calls)
            if cargs is None:
                continue
            id_exprs = tuple(cargs[i] for i in identity_arg_indices)
            s_expr = cargs[size_arg_index] if size_arg_index is not None else None
            if all(isinstance(e, _ConstVal) and type(e.value) is int for e in id_exprs):
                ident = tuple(e.value for e in id_exprs)  # type: ignore[assignment]
                wrappers[f.start] = ident  # type: ignore[assignment]
                wrapper_specs[f.start] = WrapperSpec(
                    target=f.start,
                    args=f.args,
                    identity=ident,  # type: ignore[arg-type]
                    size_expr=s_expr,
                )
            elif all(
                isinstance(e, _ArgRef)
                or (isinstance(e, _ConstVal) and (e.value is None or type(e.value) is int))
                for e in id_exprs
            ) and any(isinstance(e, _ArgRef) for e in id_exprs):
                partial_wrappers[f.start] = PartialWrapperSpec(
                    target=f.start,
                    args=f.args,
                    identity_exprs=id_exprs,  # type: ignore[arg-type]
                    size_expr=s_expr,
                )

        # 2-hop alias wrappers forwarding directly into a verified portrait wrapper.
        for f in spans:
            if f.start in wrappers or f.start == disp.start or f.syscalls or len(f.calls) != 1:
                continue
            callee = f.calls[0]
            base_spec = wrapper_specs.get(callee)
            if base_spec is None:
                continue
            cargs = _linear_call_arguments(f, callee, base_spec.args, {callee})
            if cargs is None:
                continue
            if isinstance(base_spec.size_expr, _ArgRef):
                s_idx = base_spec.size_expr.index
                new_size_expr = cargs[s_idx] if 0 <= s_idx < len(cargs) else None
            else:
                new_size_expr = base_spec.size_expr
            wrappers[f.start] = base_spec.identity
            wrapper_specs[f.start] = WrapperSpec(
                target=f.start,
                args=f.args,
                identity=base_spec.identity,
                size_expr=new_size_expr,
            )

    return PortraitCatalog(
        dispatcher=disp.start,
        dispatcher_args=disp.args,
        wrappers=wrappers,
        bases=bases,
        poses=poses,
        outfits=outfits,
        size_suffixes=size_suffixes,
        non_show_size_codes=non_show_size_codes,
        actor_slot=actor_slot,
        pose_slot=pose_slot,
        outfit_slot=outfit_slot,
        frame_slot=frame_slot,
        size_slot=size_slot,
        hide_targets=hide_targets,
        apply_targets=apply_targets,
        bubble_targets=bubble_targets,
        expression_targets=expression_targets,
        partial_wrappers=partial_wrappers,
        diagnostics={
            "status": "discovered",
            "dispatcher_hex": f"0x{disp.start:X}",
            "dispatcher_args": disp.args,
            "res_local": res_local,
            "actor_count": len(actor_branches),
            "wrapper_count": len(wrappers),
            "partial_wrapper_count": len(partial_wrappers),
            "size_suffix_count": len(size_suffixes),
            "non_show_size_codes": sorted(non_show_size_codes),
            "hide_target_count": len(hide_targets),
            "apply_target_count": len(apply_targets),
            "bubble_target_count": len(bubble_targets),
            "expression_target_count": len(expression_targets),
        },
        _dispatcher_ins=tuple(ins),
        _actor_branches=actor_branches,
        _wrapper_specs=wrapper_specs,
        _identity_arg_indices=identity_arg_indices,
        _size_arg_index=size_arg_index,
        _local_aliases=local_aliases,
        _nil_pose_supported=_dispatcher_accepts_nil_slot(ins, pose_slot, load_idx),
        _nil_outfit_supported=_dispatcher_accepts_nil_slot(ins, outfit_slot, load_idx),
    )

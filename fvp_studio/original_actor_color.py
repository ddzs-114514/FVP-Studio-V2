"""Cross-FVP bytecode discovery, decoding, and reversible write-back for actor RGB tinting.

Discovers the 4-argument actor RGB setter routine (e.g. Sakura ``0x69F71``) and its
deferred ``GraphRGB``/``PartsRGB`` portrait-commit consumer (e.g. Sakura ``0x60795``)
strictly from HCB bytecode structure rather than hardcoding game names, script
addresses, global indices, or line numbers.

Verified Sakura semantics (all extracted dynamically from bytecode):
- ``setter(who, r, g, b)`` writes integer RGB triplets into per-actor global slots
  (e.g. ``g[743..814]`` for 24 actors). It does **not** invoke ``GraphRGB``/``PartsRGB``
  directly; the consumer (``0x60795``) later reads those globals and calls
  ``GraphRGB`` + ``PartsRGB`` only for actors with a pending portrait reload/entry
  (``pending >= 1 and pending != 3 and skip_flag is nil``).
- Neutral RGB is ``(100, 100, 100)`` (percentage-like FVP scale where ``100`` is
  unchanged and ``0`` is black). Low positive triplets such as ``(5, 5, 5)`` and
  ``(2, 2, 2)`` in story calls are dark silhouette/backlight tints, not flag codes.
- Global guard conditions at function entry (e.g. config switch ``g[1989] != 1`` or
  indoor/disable flag ``g[1255] == 1``) rewrite ``arg1`` (R) to ``-2`` unless
  ``arg1 == -10``. In batch mode (``who == -1``), ``-2`` maps via the negative preset
  table (``-1/-2 -> (100,100,100)``, ``-3 -> (101,96,96)``, ``-4 -> (96,96,102)``) to
  a neutral reset. In single-actor mode (``who != -1``), that negative preset table is
  bypassed, so ``arg1 == -2`` writes raw ``-2`` into the R global without bytecode
  evidence of engine clamping/rendering behavior and must remain unmapped.
- Special mode ``arg1 == -10`` bypasses both guards and expands to ``(15, 20, 25)``
  before the single/batch split.
- Batch mode (``who == -1``) updates a subset of actors (e.g. ``2..4, 6..14``), forces
  exempt actors (e.g. ``1, 5``) to ``(100, 100, 100)``, and leaves remaining actors
  (e.g. ``0, 15..19, 21..24``) untouched.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

ACTOR_COLOR_MIN = 0
ACTOR_COLOR_MAX = 200

_INT_PUSHES = frozenset(("push_i8", "push_i16", "push_i32"))
_CMP_OPS = {"set_e": "==", "set_ne": "!="}


def _is_plain_int(value: Any) -> bool:
    return type(value) is int


def _changed(a: Mapping[str, Any], b: Mapping[str, Any], ignored: set[str]) -> set[str]:
    return {k for k in set(a) | set(b) if k not in ignored and a.get(k) != b.get(k)}


def _syscall_map(doc: Any) -> dict[int, str]:
    names = getattr(doc, "syscall_names", None)
    if isinstance(names, Mapping) and names:
        return {int(k): str(v) for k, v in names.items()}
    if isinstance(names, Sequence) and not isinstance(names, (str, bytes)) and names:
        return {idx: str(name) for idx, name in enumerate(names)}
    header = getattr(doc, "header", None)
    syscalls = getattr(header, "syscalls", ()) if header is not None else ()
    return {idx: sc.name for idx, sc in enumerate(syscalls)}


def _read_const_int(ins: Sequence[Any], idx: int) -> tuple[int | None, int]:
    """Read a signed integer constant starting at ``ins[idx]``, folding optional ``neg``."""
    if idx >= len(ins) or ins[idx].mnemonic not in _INT_PUSHES:
        return None, idx
    val = ins[idx].operands.get("value")
    if not _is_plain_int(val):
        return None, idx
    nxt = idx + 1
    if nxt < len(ins) and ins[nxt].mnemonic == "neg":
        return -val, nxt + 1
    return val, nxt


def _extract_call_literal_args(ins: Sequence[Any], call_idx: int, arity: int) -> list[Any] | None:
    """Walk backwards from a call instruction to recover ``arity`` literal arguments."""
    if arity <= 0:
        return []
    vals: list[Any] = []
    i = call_idx - 1
    while i >= 0 and len(vals) < arity:
        m = ins[i].mnemonic
        if m == "neg" and i > 0 and ins[i - 1].mnemonic in _INT_PUSHES:
            v = ins[i - 1].operands.get("value")
            if not _is_plain_int(v):
                return None
            vals.append(-v)
            i -= 2
        elif m in _INT_PUSHES:
            v = ins[i].operands.get("value")
            if not _is_plain_int(v):
                return None
            vals.append(v)
            i -= 1
        elif m == "push_nil":
            vals.append(None)
            i -= 1
        elif m == "push_true":
            vals.append(True)
            i -= 1
        else:
            return None
    if len(vals) != arity:
        return None
    vals.reverse()
    return vals


@dataclass(frozen=True)
class ActorColorGuard:
    """Global guard condition at the entry of the actor RGB setter."""

    global_id: int
    op: str  # "==" | "!="
    compare_value: int
    bypass_r: int | None
    override_r: int
    default_value: int | None = None
    is_config_like: bool = False

    def triggers(self, global_value: Any, raw_r: Any) -> bool:
        if self.bypass_r is not None and raw_r == self.bypass_r:
            return False
        if not _is_plain_int(global_value):
            return False
        if self.op == "==":
            return global_value == self.compare_value
        if self.op == "!=":
            return global_value != self.compare_value
        return False


@dataclass(frozen=True)
class ActorColorSpec:
    """Bytecode-discovered specification of an FVP actor RGB tinting routine."""

    target: int
    args_count: int
    apply_target: int
    apply_wrappers: frozenset[int]
    apply_requires_pending_portrait: bool
    actor_triplets: Mapping[int, tuple[int, int, int]]
    actor_ids: frozenset[int]
    default_rgb: tuple[int, int, int]
    guards: tuple[ActorColorGuard, ...]
    guard_constant_writers: Mapping[int, Mapping[int, int]]
    special_r_presets: Mapping[int, tuple[int, int, int]]
    batch_who: int | None
    batch_presets: Mapping[int, tuple[int, int, int]]
    batch_target_actors: frozenset[int]
    batch_fixed_actors: Mapping[int, tuple[int, int, int]]
    batch_untouched_actors: frozenset[int]
    batch_extra_triplets: tuple[tuple[int, int, int], ...]
    reset_helpers: frozenset[int]

    def is_neutral_rgb(self, rgb: tuple[int, int, int]) -> bool:
        return rgb == self.default_rgb

    def is_batch_reset_call(self, args: Sequence[Any]) -> bool:
        if self.batch_who is None or len(args) != self.args_count:
            return False
        if args[0] != self.batch_who:
            return False
        raw_r, raw_g, raw_b = args[1], args[2], args[3]
        if _is_plain_int(raw_r) and raw_r in self.batch_presets:
            return self.batch_presets[raw_r] == self.default_rgb
        r = self.default_rgb[0] if raw_r is None else raw_r
        g = self.default_rgb[1] if raw_g is None else raw_g
        b = self.default_rgb[2] if raw_b is None else raw_b
        return (r, g, b) == self.default_rgb

    def guard_writes_for_call(self, callee_target: int) -> dict[int, int]:
        """Return ``{guard_global_id: written_value}`` directly written by ``callee_target``."""
        updates: dict[int, int] = {}
        for gid, writers in self.guard_constant_writers.items():
            val = writers.get(callee_target)
            if val is not None:
                updates[gid] = val
        return updates

    def reset_state_after_batch(
        self,
        current_rgb_by_actor: Mapping[int, tuple[int, int, int]],
        batch_rgb: tuple[int, int, int],
    ) -> dict[int, tuple[int, int, int]]:
        """Compute per-actor RGB globals after a batch (``who == batch_who``) call."""
        updated = dict(current_rgb_by_actor)
        for aid, fixed in self.batch_fixed_actors.items():
            updated[aid] = fixed
        for aid in self.batch_target_actors:
            updated[aid] = batch_rgb
        # Actors in batch_untouched_actors keep their previous global triplet.
        return updated


@dataclass(frozen=True)
class DecodedActorColor:
    """Validated semantics of a single call to the discovered actor RGB setter."""

    scope: str  # "actor" | "batch"
    who: int
    rgb: tuple[int, int, int]
    raw_args: tuple[Any, Any, Any, Any]
    is_neutral: bool
    preset_code: int | None
    bypasses_guards: bool
    guard_triggered: bool
    depends_on_config_guards: tuple[int, ...]
    affected_actors: frozenset[int]
    fixed_actors: Mapping[int, tuple[int, int, int]]
    untouched_actors: frozenset[int]
    editable: bool
    reset_by_batch: bool


def _discover_rgb_consumer(
    by_start: Mapping[int, Any],
    syscalls: Mapping[int, str],
) -> tuple[Any, set[tuple[int, int, int]], bool] | None:
    """Find the portrait-commit function applying global RGB triplets via GraphRGB + PartsRGB."""
    best: tuple[Any, set[tuple[int, int, int]], bool] | None = None
    best_count = 0

    for func in by_start.values():
        ins = func.instructions
        if len(ins) < 80:
            continue
        graph_triplets: set[tuple[int, int, int]] = set()
        parts_triplets: set[tuple[int, int, int]] = set()
        guarded_graph_calls = 0

        for idx, cur in enumerate(ins):
            if cur.mnemonic != "syscall" or idx < 3:
                continue
            sid = cur.operands.get("id", cur.operands.get("index"))
            sname = syscalls.get(sid)
            if sname not in ("GraphRGB", "PartsRGB"):
                continue
            g0, g1, g2 = ins[idx - 3], ins[idx - 2], ins[idx - 1]
            if not (g0.mnemonic == g1.mnemonic == g2.mnemonic == "push_global"):
                continue
            triplet = (
                g0.operands.get("value"),
                g1.operands.get("value"),
                g2.operands.get("value"),
            )
            if not all(_is_plain_int(v) for v in triplet):
                continue
            if sname == "GraphRGB":
                graph_triplets.add(triplet)
                # Check for pending/skip guard shortly before GraphRGB:
                # e.g. g[pending] >= 1 and g[skip] == nil and g[pending] != 3 -> jz
                win = ins[max(0, idx - 22):max(0, idx - 3)]
                has_jz = any(w.mnemonic == "jz" for w in win)
                has_nil_eq = any(
                    win[k].mnemonic == "push_nil" and k + 1 < len(win) and win[k + 1].mnemonic == "set_e"
                    for k in range(len(win))
                )
                has_ge = any(w.mnemonic == "set_ge" for w in win)
                if has_jz and has_nil_eq and has_ge:
                    guarded_graph_calls += 1
            else:
                parts_triplets.add(triplet)

        shared = graph_triplets & parts_triplets
        if len(shared) >= 4 and len(shared) > best_count:
            requires_pending = guarded_graph_calls >= max(4, len(shared) // 2)
            best = (func, shared, requires_pending)
            best_count = len(shared)

    return best


def _parse_actor_dispatch(
    ins: Sequence[Any],
    start_idx: int,
    end_idx: int,
) -> dict[int, tuple[int, int, int]]:
    """Extract ``who -> (g_r, g_g, g_b)`` branches writing args (-4, -3, -2) to globals."""
    mapping: dict[int, tuple[int, int, int]] = {}
    idx = start_idx
    limit = min(end_idx, len(ins))
    while idx < limit - 9:
        if ins[idx].mnemonic == "push_stack" and ins[idx].operands.get("value") == -5:
            who, k = _read_const_int(ins, idx + 1)
            if (
                who is not None
                and k + 7 < limit
                and ins[k].mnemonic == "set_e"
                and ins[k + 1].mnemonic == "jz"
                and ins[k + 2].mnemonic == "push_stack"
                and ins[k + 2].operands.get("value") == -4
                and ins[k + 3].mnemonic == "pop_global"
                and ins[k + 4].mnemonic == "push_stack"
                and ins[k + 4].operands.get("value") == -3
                and ins[k + 5].mnemonic == "pop_global"
                and ins[k + 6].mnemonic == "push_stack"
                and ins[k + 6].operands.get("value") == -2
                and ins[k + 7].mnemonic == "pop_global"
            ):
                gr = ins[k + 3].operands.get("value")
                gg = ins[k + 5].operands.get("value")
                gb = ins[k + 7].operands.get("value")
                if _is_plain_int(gr) and _is_plain_int(gg) and _is_plain_int(gb):
                    mapping[who] = (gr, gg, gb)
                    idx = k + 8
                    continue
        idx += 1
    return mapping


def _find_batch_split(ins: Sequence[Any]) -> tuple[int | None, int | None, int]:
    """Locate ``arg0 != batch_who -> jz(batch_offset)`` and return ``(batch_who, batch_idx, split_idx)``."""
    offset_to_idx = {x.offset: i for i, x in enumerate(ins)}
    for idx in range(len(ins) - 4):
        if ins[idx].mnemonic != "push_stack" or ins[idx].operands.get("value") != -5:
            continue
        who_val, k = _read_const_int(ins, idx + 1)
        if who_val is None or k + 1 >= len(ins):
            continue
        if ins[k].mnemonic == "set_ne" and ins[k + 1].mnemonic == "jz":
            target = ins[k + 1].operands.get("target")
            b_idx = offset_to_idx.get(target)
            if b_idx is not None and b_idx > k + 1:
                return who_val, b_idx, idx
    return None, None, len(ins)


def _extract_rgb_preset_assignments(
    ins: Sequence[Any],
    start_idx: int,
    end_idx: int,
) -> dict[int, tuple[int, int, int]]:
    """Extract ``if arg1 == code: arg1, arg2, arg3 = (r, g, b)`` preset blocks."""
    presets: dict[int, tuple[int, int, int]] = {}
    idx = start_idx
    limit = min(end_idx, len(ins))
    while idx < limit - 7:
        if ins[idx].mnemonic == "push_stack" and ins[idx].operands.get("value") == -4:
            code, k = _read_const_int(ins, idx + 1)
            if code is not None and k + 1 < limit and ins[k].mnemonic == "set_e" and ins[k + 1].mnemonic == "jz":
                p = k + 2
                assigned: dict[int, int] = {}
                for _ in range(3):
                    val, p2 = _read_const_int(ins, p)
                    if val is None or p2 >= limit or ins[p2].mnemonic != "pop_stack":
                        break
                    slot = ins[p2].operands.get("value")
                    if slot in (-4, -3, -2):
                        assigned[slot] = val
                        p = p2 + 1
                    else:
                        break
                if len(assigned) == 3:
                    presets[code] = (assigned[-4], assigned[-3], assigned[-2])
                    idx = p
                    continue
        idx += 1
    return presets


def _extract_default_rgb(ins: Sequence[Any], end_idx: int) -> tuple[int, int, int]:
    """Extract nil-fallback defaults for arg1 (-4), arg2 (-3), arg3 (-2)."""
    defaults = {-4: 100, -3: 100, -2: 100}
    limit = min(end_idx, len(ins))
    for idx in range(limit - 5):
        if (
            ins[idx].mnemonic == "push_stack"
            and ins[idx].operands.get("value") in (-4, -3, -2)
            and ins[idx + 1].mnemonic == "push_nil"
            and ins[idx + 2].mnemonic == "set_e"
            and ins[idx + 3].mnemonic == "jz"
        ):
            slot = ins[idx].operands["value"]
            val, k = _read_const_int(ins, idx + 4)
            if val is not None and k < limit and ins[k].mnemonic == "pop_stack" and ins[k].operands.get("value") == slot:
                defaults[slot] = val
    return (defaults[-4], defaults[-3], defaults[-2])


def _extract_guards(ins: Sequence[Any], end_idx: int) -> list[ActorColorGuard]:
    """Extract top-of-function global guard blocks rewriting arg1 (-4)."""
    guards: list[ActorColorGuard] = []
    limit = min(end_idx, len(ins))
    idx = 0
    while idx < limit - 6:
        if ins[idx].mnemonic == "push_global":
            gid = ins[idx].operands.get("value")
            cmp_val, k = _read_const_int(ins, idx + 1)
            if _is_plain_int(gid) and cmp_val is not None and k < limit and ins[k].mnemonic in _CMP_OPS:
                op = _CMP_OPS[ins[k].mnemonic]
                k += 1
                bypass_r: int | None = None
                # Optional `and (arg1 != bypass_r)` clause
                if k + 4 < limit and ins[k].mnemonic == "push_stack" and ins[k].operands.get("value") == -4:
                    bval, kb = _read_const_int(ins, k + 1)
                    if bval is not None and kb + 1 < limit and ins[kb].mnemonic == "set_ne" and ins[kb + 1].mnemonic == "and":
                        bypass_r = bval
                        k = kb + 2
                if k + 2 < limit and ins[k].mnemonic == "jz":
                    ov_val, ko = _read_const_int(ins, k + 1)
                    if ov_val is not None and ko < limit and ins[ko].mnemonic == "pop_stack" and ins[ko].operands.get("value") == -4:
                        guards.append(
                            ActorColorGuard(
                                global_id=gid,
                                op=op,
                                compare_value=cmp_val,
                                bypass_r=bypass_r,
                                override_r=ov_val,
                            )
                        )
                        idx = ko + 1
                        continue
        idx += 1
    return guards


def _resolve_guard_metadata(
    by_start: Mapping[int, Any],
    guards: Sequence[ActorColorGuard],
) -> tuple[tuple[ActorColorGuard, ...], dict[int, dict[int, int]]]:
    """Discover constant writers and boot default values for each guard global."""
    guard_gids = {g.global_id for g in guards}
    if not guard_gids:
        return (), {}

    const_writers: dict[int, dict[int, int]] = {gid: {} for gid in guard_gids}
    copy_sources: dict[int, set[int]] = {gid: set() for gid in guard_gids}

    for func in by_start.values():
        ins = func.instructions
        per_func_vals: dict[int, set[int]] = {}
        for idx, cur in enumerate(ins):
            if cur.mnemonic != "pop_global" or idx == 0:
                continue
            gid = cur.operands.get("value")
            if gid not in guard_gids:
                continue
            prev = ins[idx - 1]
            if prev.mnemonic == "neg" and idx >= 2 and ins[idx - 2].mnemonic in _INT_PUSHES:
                v = ins[idx - 2].operands.get("value")
                if _is_plain_int(v):
                    per_func_vals.setdefault(gid, set()).add(-v)
            elif prev.mnemonic in _INT_PUSHES:
                v = prev.operands.get("value")
                if _is_plain_int(v):
                    per_func_vals.setdefault(gid, set()).add(v)
            elif prev.mnemonic == "push_global":
                src = prev.operands.get("value")
                if _is_plain_int(src):
                    copy_sources[gid].add(src)
        for gid, vals in per_func_vals.items():
            if len(vals) == 1:
                const_writers[gid][func.start] = next(iter(vals))

    # Trace 1-hop boot config defaults like: caller(lit) -> setter(arg -> g[src]) -> loader(g[src] -> g[gid])
    enriched: list[ActorColorGuard] = []
    for g in guards:
        writers = const_writers.get(g.global_id, {})
        is_config_like = len(writers) == 0 and bool(copy_sources.get(g.global_id))
        default_val: int | None = None

        if is_config_like and len(copy_sources[g.global_id]) == 1:
            src_gid = next(iter(copy_sources[g.global_id]))
            inferred_vals: set[int] = set()
            for func in by_start.values():
                ins = func.instructions
                for idx, cur in enumerate(ins):
                    if cur.mnemonic == "pop_global" and cur.operands.get("value") == src_gid and idx > 0:
                        prev = ins[idx - 1]
                        if prev.mnemonic == "push_stack":
                            slot = prev.operands.get("value")
                            if _is_plain_int(slot) and slot < 0 and func.args > 0:
                                arg_index = slot + func.args + 1
                                if 0 <= arg_index < func.args:
                                    # Inspect literal calls to `func.start`
                                    for caller in by_start.values():
                                        if func.start not in caller.calls:
                                            continue
                                        cins = caller.instructions
                                        for cidx, ci in enumerate(cins):
                                            if ci.mnemonic == "call" and ci.operands.get("target") == func.start:
                                                lits = _extract_call_literal_args(cins, cidx, func.args)
                                                if lits is not None and _is_plain_int(lits[arg_index]):
                                                    inferred_vals.add(lits[arg_index])
                        elif prev.mnemonic in _INT_PUSHES:
                            v = prev.operands.get("value")
                            if _is_plain_int(v):
                                inferred_vals.add(v)
            if len(inferred_vals) == 1:
                default_val = next(iter(inferred_vals))

        enriched.append(
            ActorColorGuard(
                global_id=g.global_id,
                op=g.op,
                compare_value=g.compare_value,
                bypass_r=g.bypass_r,
                override_r=g.override_r,
                default_value=default_val,
                is_config_like=is_config_like,
            )
        )

    return tuple(enriched), const_writers


def _parse_batch_writes(
    ins: Sequence[Any],
    batch_idx: int,
    actor_triplets: Mapping[int, tuple[int, int, int]],
) -> tuple[frozenset[int], dict[int, tuple[int, int, int]], tuple[tuple[int, int, int], ...]]:
    """Parse global triplet writes in the ``who == batch_who`` section."""
    triplet_to_actor = {trip: aid for aid, trip in actor_triplets.items()}
    # Locate the first pop_global after batch_idx (after preset table)
    writes: list[tuple[int, tuple[str, int]]] = []
    idx = batch_idx
    while idx < len(ins):
        if ins[idx].mnemonic == "pop_global" and idx > batch_idx:
            gid = ins[idx].operands.get("value")
            if not _is_plain_int(gid):
                idx += 1
                continue
            prev = ins[idx - 1]
            if prev.mnemonic == "push_stack":
                slot = prev.operands.get("value")
                if slot in (-4, -3, -2):
                    writes.append((gid, ("arg", slot)))
            elif prev.mnemonic == "neg" and idx >= 2 and ins[idx - 2].mnemonic in _INT_PUSHES:
                v = ins[idx - 2].operands.get("value")
                if _is_plain_int(v):
                    writes.append((gid, ("const", -v)))
            elif prev.mnemonic in _INT_PUSHES:
                v = prev.operands.get("value")
                if _is_plain_int(v):
                    writes.append((gid, ("const", v)))
        idx += 1

    target_actors: set[int] = set()
    fixed_actors: dict[int, tuple[int, int, int]] = {}
    extra_triplets: list[tuple[int, int, int]] = []

    i = 0
    while i + 2 < len(writes):
        (g0, s0), (g1, s1), (g2, s2) = writes[i], writes[i + 1], writes[i + 2]
        triplet = (g0, g1, g2)
        if s0 == ("arg", -4) and s1 == ("arg", -3) and s2 == ("arg", -2):
            aid = triplet_to_actor.get(triplet)
            if aid is not None:
                target_actors.add(aid)
            else:
                extra_triplets.append(triplet)
            i += 3
        elif s0[0] == "const" and s1[0] == "const" and s2[0] == "const":
            aid = triplet_to_actor.get(triplet)
            if aid is not None:
                fixed_actors[aid] = (s0[1], s1[1], s2[1])
            else:
                extra_triplets.append(triplet)
            i += 3
        else:
            i += 1

    return frozenset(target_actors), fixed_actors, tuple(extra_triplets)


def discover_actor_color(
    by_start: Mapping[int, Any],
    doc: Any,
) -> ActorColorSpec | None:
    """Discover the actor RGB tinting routine and its GraphRGB/PartsRGB consumer from bytecode.

    Returns an :class:`ActorColorSpec` (with ``.target`` set to the 4-arg setter entry
    offset) or ``None`` if the HCB does not match this structure.
    """
    syscalls = _syscall_map(doc)
    consumer_info = _discover_rgb_consumer(by_start, syscalls)
    if consumer_info is None:
        return None
    consumer_func, consumer_triplets, requires_pending = consumer_info

    best_func = None
    best_dispatch: dict[int, tuple[int, int, int]] = {}
    best_overlap = 0
    best_batch_split: tuple[int | None, int | None, int] = (None, None, 0)

    for func in by_start.values():
        if func.args != 4 or len(func.instructions) < 40:
            continue
        ins = func.instructions
        batch_who, batch_idx, split_idx = _find_batch_split(ins)
        dispatch_end = batch_idx if batch_idx is not None else len(ins)
        dispatch = _parse_actor_dispatch(ins, 0, dispatch_end)
        if len(dispatch) < 4:
            continue
        overlap = sum(1 for trip in dispatch.values() if trip in consumer_triplets)
        if overlap >= 4 and overlap > best_overlap:
            best_func = func
            best_dispatch = dispatch
            best_overlap = overlap
            best_batch_split = (batch_who, batch_idx, split_idx)

    if best_func is None:
        return None

    ins = best_func.instructions
    batch_who, batch_idx, split_idx = best_batch_split
    header_end = split_idx if batch_idx is not None else len(ins)

    raw_guards = _extract_guards(ins, header_end)
    guards, guard_writers = _resolve_guard_metadata(by_start, raw_guards)
    default_rgb = _extract_default_rgb(ins, header_end)
    special_r_presets = _extract_rgb_preset_assignments(ins, 0, header_end)

    batch_presets: dict[int, tuple[int, int, int]] = {}
    batch_target_actors: frozenset[int] = frozenset()
    batch_fixed_actors: dict[int, tuple[int, int, int]] = {}
    batch_extra_triplets: tuple[tuple[int, int, int], ...] = ()

    if batch_who is not None and batch_idx is not None:
        batch_presets = _extract_rgb_preset_assignments(ins, batch_idx, len(ins))
        batch_target_actors, batch_fixed_actors, batch_extra_triplets = _parse_batch_writes(
            ins, batch_idx, best_dispatch
        )

    actor_ids = frozenset(best_dispatch.keys())
    batch_untouched = actor_ids - batch_target_actors - frozenset(batch_fixed_actors.keys())

    # Discover direct short wrappers calling apply_target (e.g. 0x60441, 0x60462, 0x4CD33)
    apply_wrappers = frozenset(
        f.start
        for f in by_start.values()
        if consumer_func.start in f.calls
    )

    # Discover reset helpers calling setter(batch_who, neutral_preset_or_default, ...)
    reset_helpers: set[int] = set()
    if batch_who is not None:
        for f in by_start.values():
            if best_func.start not in f.calls:
                continue
            fins = f.instructions
            for idx, cur in enumerate(fins):
                if cur.mnemonic == "call" and cur.operands.get("target") == best_func.start:
                    lits = _extract_call_literal_args(fins, idx, 4)
                    if lits is None or lits[0] != batch_who:
                        continue
                    r_arg = lits[1]
                    if _is_plain_int(r_arg) and batch_presets.get(r_arg) == default_rgb:
                        reset_helpers.add(f.start)
                        break
                    eff = (
                        default_rgb[0] if lits[1] is None else lits[1],
                        default_rgb[1] if lits[2] is None else lits[2],
                        default_rgb[2] if lits[3] is None else lits[3],
                    )
                    if eff == default_rgb:
                        reset_helpers.add(f.start)
                        break

    return ActorColorSpec(
        target=best_func.start,
        args_count=best_func.args,
        apply_target=consumer_func.start,
        apply_wrappers=apply_wrappers,
        apply_requires_pending_portrait=requires_pending,
        actor_triplets=dict(best_dispatch),
        actor_ids=actor_ids,
        default_rgb=default_rgb,
        guards=guards,
        guard_constant_writers={gid: dict(w) for gid, w in guard_writers.items()},
        special_r_presets=dict(special_r_presets),
        batch_who=batch_who,
        batch_presets=dict(batch_presets),
        batch_target_actors=batch_target_actors,
        batch_fixed_actors=dict(batch_fixed_actors),
        batch_untouched_actors=batch_untouched,
        batch_extra_triplets=batch_extra_triplets,
        reset_helpers=frozenset(reset_helpers),
    )


def decode_actor_color(
    spec: ActorColorSpec,
    args: Sequence[Any],
    *,
    dynamic_args: Sequence[Any] | None = None,
    guard_state: Mapping[int, Any] | None = None,
    assume_default_config: bool = True,
    allow_batch: bool = False,
    allow_special_preset: bool = False,
) -> tuple[DecodedActorColor | None, str | None]:
    """Validate and decode a 4-arg call to the discovered actor RGB setter.

    By default (``allow_batch=False, allow_special_preset=False``), only safe
    single-actor literal RGB calls (``0..200`` per channel, no triggered guard
    producing raw negative R) are returned; all ambiguous, batch, no-op, negative-R,
    or guard-blocked cases return ``(None, reason)`` so the caller leaves them unmapped.
    """
    if dynamic_args:
        return None, f"角色 RGB 调色（0x{spec.target:X}）含运行时动态参数，暂未转换"
    if len(args) != spec.args_count:
        return None, f"角色 RGB 调色（0x{spec.target:X}）参数数量异常（期望 {spec.args_count}，实际 {len(args)}）"

    raw_who, raw_r, raw_g, raw_b = args
    for label, v in (("who", raw_who), ("R", raw_r), ("G", raw_g), ("B", raw_b)):
        if v is not None and not _is_plain_int(v):
            return None, f"角色 RGB 调色（0x{spec.target:X}）参数 {label}={v!r} 非整数或 nil"

    if raw_who is None:
        return None, f"角色 RGB 调色（0x{spec.target:X}）目标角色为 nil（空操作），留待原样保留"

    is_batch = spec.batch_who is not None and raw_who == spec.batch_who
    if not is_batch and raw_who not in spec.actor_ids:
        return None, f"角色 RGB 调色（0x{spec.target:X}）目标角色编号 {raw_who!r} 不在函数分发范围内"
    if is_batch and not allow_batch:
        return None, f"角色 RGB 调色（0x{spec.target:X}）批量全员调色（who={raw_who}）暂未转换"

    # 1. Evaluate entry guards (e.g. g[1989] != 1, g[1255] == 1)
    eff_r: Any = raw_r
    guard_triggered = False
    triggered_guard: ActorColorGuard | None = None
    depends_on_config: list[int] = []
    bypasses_guards = False

    for g in spec.guards:
        if g.bypass_r is not None and eff_r == g.bypass_r:
            bypasses_guards = True
            continue

        has_explicit = guard_state is not None and g.global_id in guard_state
        g_val = guard_state[g.global_id] if has_explicit else None

        if has_explicit:
            if g_val is None:
                return None, f"角色 RGB 调色（0x{spec.target:X}）控制条件全局 g[{g.global_id}] 当前状态未知，暂未转换"
            if g.triggers(g_val, eff_r):
                eff_r = g.override_r
                guard_triggered = True
                triggered_guard = g
        elif g.is_config_like:
            if assume_default_config and g.default_value is not None:
                if g.triggers(g.default_value, eff_r):
                    eff_r = g.override_r
                    guard_triggered = True
                    triggered_guard = g
                else:
                    depends_on_config.append(g.global_id)
            else:
                return None, f"角色 RGB 调色（0x{spec.target:X}）依赖配置开关 g[{g.global_id}]，无法确定运行时生效值"
        elif guard_state is not None:
            # Caller supplied a guard_state dict, but this scene guard is not tracked yet -> unknown
            return None, f"角色 RGB 调色（0x{spec.target:X}）缺少场景控制标志 g[{g.global_id}] 状态，暂未转换"

    # 2. Fill nil channels with default_rgb (100, 100, 100)
    r_val = spec.default_rgb[0] if eff_r is None else eff_r
    g_val_c = spec.default_rgb[1] if raw_g is None else raw_g
    b_val_c = spec.default_rgb[2] if raw_b is None else raw_b

    # 3. Top-level special R presets (e.g. -10 -> (15, 20, 25))
    preset_code: int | None = None
    if r_val in spec.special_r_presets:
        if not allow_special_preset and not is_batch:
            return None, (
                f"角色 RGB 调色（0x{spec.target:X}）使用特殊绕过预设 R={r_val} "
                f"（展开为 {spec.special_r_presets[r_val]}），暂未转换"
            )
        preset_code = r_val
        r_val, g_val_c, b_val_c = spec.special_r_presets[r_val]

    # 4. Branch: batch vs single actor
    if is_batch:
        if r_val <= -1:
            if r_val not in spec.batch_presets:
                return None, f"角色 RGB 调色（0x{spec.target:X}）批量预设 R={r_val} 未识别"
            preset_code = r_val
            r_val, g_val_c, b_val_c = spec.batch_presets[r_val]
        if not all(ACTOR_COLOR_MIN <= c <= ACTOR_COLOR_MAX for c in (r_val, g_val_c, b_val_c)):
            return None, f"角色 RGB 调色（0x{spec.target:X}）批量目标 RGB={(r_val, g_val_c, b_val_c)} 超出安全范围 ({ACTOR_COLOR_MIN}~{ACTOR_COLOR_MAX})"

        rgb = (r_val, g_val_c, b_val_c)
        return DecodedActorColor(
            scope="batch",
            who=raw_who,
            rgb=rgb,
            raw_args=(raw_who, raw_r, raw_g, raw_b),
            is_neutral=spec.is_neutral_rgb(rgb),
            preset_code=preset_code,
            bypasses_guards=bypasses_guards,
            guard_triggered=guard_triggered,
            depends_on_config_guards=tuple(depends_on_config),
            affected_actors=spec.batch_target_actors | frozenset(spec.batch_fixed_actors.keys()),
            fixed_actors=spec.batch_fixed_actors,
            untouched_actors=spec.batch_untouched_actors,
            editable=False,
            reset_by_batch=True,
        ), None

    # Single-actor branch: negative preset table is NOT executed here!
    if guard_triggered and triggered_guard is not None:
        return None, (
            f"角色 RGB 调色（0x{spec.target:X}）单角色调用触发控制条件 g[{triggered_guard.global_id}] "
            f"({triggered_guard.op} {triggered_guard.compare_value})，R 被改写为 {triggered_guard.override_r} "
            f"并原样写入全局三元组，缺少引擎负值渲染依据，暂未转换"
        )

    if any(c < 0 for c in (r_val, g_val_c, b_val_c)):
        return None, (
            f"角色 RGB 调色（0x{spec.target:X}）单角色模式含负通道值 RGB={(r_val, g_val_c, b_val_c)}，"
            f"单角色分支不走负值预设表，缺少引擎渲染依据，暂未转换"
        )

    if not all(ACTOR_COLOR_MIN <= c <= ACTOR_COLOR_MAX for c in (r_val, g_val_c, b_val_c)):
        return None, (
            f"角色 RGB 调色（0x{spec.target:X}）目标 RGB={(r_val, g_val_c, b_val_c)} "
            f"超出支持范围 ({ACTOR_COLOR_MIN}~{ACTOR_COLOR_MAX})"
        )

    rgb = (r_val, g_val_c, b_val_c)
    editable = preset_code is None and not guard_triggered
    reset_by_batch = raw_who in spec.batch_target_actors or raw_who in spec.batch_fixed_actors
    return DecodedActorColor(
        scope="actor",
        who=raw_who,
        rgb=rgb,
        raw_args=(raw_who, raw_r, raw_g, raw_b),
        is_neutral=spec.is_neutral_rgb(rgb),
        preset_code=preset_code,
        bypasses_guards=bypasses_guards,
        guard_triggered=False,
        depends_on_config_guards=tuple(depends_on_config),
        affected_actors=frozenset((raw_who,)),
        fixed_actors={},
        untouched_actors=frozenset(),
        editable=editable,
        reset_by_batch=reset_by_batch,
    ), None


def check_actor_color_apply_context(
    spec: ActorColorSpec,
    decoded: DecodedActorColor,
    *,
    has_pending_portrait: bool,
    same_graphic_skip: bool = False,
    has_following_commit: bool = True,
) -> str | None:
    """Verify whether a decoded single-actor RGB write will actually take effect on commit.

    Returns ``None`` when the call will apply cleanly through ``spec.apply_target``
    (e.g. ``0x60795``), or a diagnostic reason string indicating why it should stay unmapped.
    """
    if decoded.scope != "actor":
        return f"角色 RGB 调色（0x{spec.target:X}）非单角色作用域，不能直接绑定到单个立绘提交"
    if not spec.apply_requires_pending_portrait:
        return None
    if not has_pending_portrait:
        return (
            f"角色 {decoded.who} 的 RGB 调色（0x{spec.target:X}）前缺少待提交立绘，"
            f"仅改写全局状态不会立即触发 GraphRGB/PartsRGB"
        )
    if same_graphic_skip:
        return (
            f"角色 {decoded.who} 的立绘图像未变化，原作提交函数（0x{spec.apply_target:X}）"
            f"会跳过 GraphRGB/PartsRGB"
        )
    if not has_following_commit:
        return (
            f"角色 {decoded.who} 的 RGB 调色（0x{spec.target:X}）后未找到立绘提交调用"
            f"（0x{spec.apply_target:X}），生效时机未确定"
        )
    return None


def build_actor_color_arg_overrides(
    lit_args: Sequence[Any],
    target_rgb: Sequence[Any],
    *,
    spec: ActorColorSpec | None = None,
    dynamic_args: Sequence[Any] | None = None,
) -> dict[int, int]:
    """Compute HCB argument-index overrides ``{1: r, 2: g, 3: b}`` for a single-actor RGB call.

    Only returns indices whose effective integer value actually changed. Raises
    ``ValueError`` if the original call or requested RGB is not safely reversible.
    """
    if dynamic_args:
        raise ValueError("这段角色 RGB 调色依赖运行时计算，不能用固定数值覆盖。")
    expected_arity = spec.args_count if spec is not None else 4
    if len(lit_args) != expected_arity:
        raise ValueError("无法确认原作角色 RGB 调色的参数结构。")
    if len(target_rgb) != 3 or not all(_is_plain_int(c) for c in target_rgb):
        raise ValueError("角色 RGB 调色参数必须为 3 个整数 (R, G, B)。")

    new_r, new_g, new_b = int(target_rgb[0]), int(target_rgb[1]), int(target_rgb[2])
    if not all(ACTOR_COLOR_MIN <= c <= ACTOR_COLOR_MAX for c in (new_r, new_g, new_b)):
        raise ValueError(f"角色 RGB 调色通道须在 {ACTOR_COLOR_MIN}～{ACTOR_COLOR_MAX} 之间（100 为原色）。")

    raw_who, raw_r, raw_g, raw_b = lit_args
    if not _is_plain_int(raw_who):
        raise ValueError("原作角色 RGB 调色的目标角色无效，不能写回。")
    if spec is not None:
        if spec.batch_who is not None and raw_who == spec.batch_who:
            raise ValueError("原作批量角色调色调用不能按单角色 RGB 参数覆盖。")
        if raw_who not in spec.actor_ids:
            raise ValueError(f"原作角色 RGB 调色目标角色编号 {raw_who} 不在分发范围内。")
        default_rgb = spec.default_rgb
        special_presets = spec.special_r_presets
    else:
        if raw_who < 0:
            raise ValueError("原作批量角色调色调用不能按单角色 RGB 参数覆盖。")
        default_rgb = (100, 100, 100)
        special_presets = {-10: (15, 20, 25)}

    for label, v in (("R", raw_r), ("G", raw_g), ("B", raw_b)):
        if v is not None and not _is_plain_int(v):
            raise ValueError(f"原作角色 RGB 调色参数 {label}={v!r} 无法静态反算。")

    if _is_plain_int(raw_r) and raw_r in special_presets:
        preset_rgb = special_presets[raw_r]
        if (new_r, new_g, new_b) == preset_rgb:
            return {}
        raise ValueError(
            f"原作角色 RGB 调色使用特殊绕过模式 R={raw_r}（{preset_rgb}），"
            f"改写为普通 RGB 会改变条件绕过语义，不允许覆盖。"
        )

    orig_r = default_rgb[0] if raw_r is None else raw_r
    orig_g = default_rgb[1] if raw_g is None else raw_g
    orig_b = default_rgb[2] if raw_b is None else raw_b
    if any(c < 0 for c in (orig_r, orig_g, orig_b)):
        raise ValueError("原作角色 RGB 调色含负值通道，不能安全覆盖。")

    overrides: dict[int, int] = {}
    if new_r != orig_r:
        overrides[1] = new_r
    if new_g != orig_g:
        overrides[2] = new_g
    if new_b != orig_b:
        overrides[3] = new_b
    return overrides


def _extract_action_rgb(params: Mapping[str, Any]) -> tuple[tuple[int, int, int], set[str]]:
    """Extract ``((r, g, b), allowed_keys)`` from either ``{r, g, b}`` or ``{rgb: [r, g, b]}``."""
    if "rgb" in params:
        rgb = params.get("rgb")
        if not isinstance(rgb, (list, tuple)) or len(rgb) != 3 or not all(_is_plain_int(c) for c in rgb):
            raise ValueError("角色 RGB 调色参数 rgb 必须为 3 个整数。")
        return (rgb[0], rgb[1], rgb[2]), {"rgb"}
    r, g, b = params.get("r"), params.get("g"), params.get("b")
    if not (_is_plain_int(r) and _is_plain_int(g) and _is_plain_int(b)):
        raise ValueError("角色 RGB 调色参数 r/g/b 必须为整数。")
    return (r, g, b), {"r", "g", "b"}


def invert_actor_color_edits(
    call: Mapping[str, Any],
    act: Mapping[str, Any],
    ref: Mapping[str, Any],
    *,
    spec: ActorColorSpec | None = None,
) -> tuple[Mapping[str, Any], dict[int, int]]:
    """Invert Studio action edits bound to a single actor RGB call for HCB export.

    Accepts action params formatted as either ``{"r": int, "g": int, "b": int}`` or
    ``{"rgb": [r, g, b]}``. Rejects changes to action target, type, duration, curve,
    or unrelated parameter keys.
    """
    if _changed(act, ref, {"p"}):
        raise ValueError("原作角色 RGB 调色仅支持修改 R/G/B 数值，不能修改目标角色、类型或时长。")

    q = act.get("p") or {}
    before = ref.get("p") or {}
    if not isinstance(q, Mapping) or not isinstance(before, Mapping):
        raise ValueError("缺少角色 RGB 调色参数字典。")

    before_rgb, allowed_keys = _extract_action_rgb(before)
    if _changed(q, before, allowed_keys):
        raise ValueError("原作角色 RGB 调色仅支持修改 R/G/B 数值。")
    new_rgb, new_keys = _extract_action_rgb(q)
    if new_keys != allowed_keys:
        raise ValueError("角色 RGB 调色参数格式与原始动作不一致。")

    if new_rgb == before_rgb:
        return call, {}

    lit_args = call.get("literal_arguments") or ()
    overrides = build_actor_color_arg_overrides(
        lit_args,
        new_rgb,
        spec=spec,
        dynamic_args=call.get("dynamicArguments"),
    )
    return call, overrides

"""Full-HCB dialogue scanner and call annotator for Hoshimemo HD."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .hcb import parse_bytes
from .original_performance import portrait_table
from .original_portrait_catalog import discover_portraits
from .original_scene_import import PORTRAIT_TARGET, _ACTOR_OUTFIT_SUFFIX
from .original_stage_ops import (
    apply_eyecatch_state_call,
    discover_cg_load,
    discover_cg_motion,
    discover_eyecatch,
    discover_portrait_commit,
    discover_wait_sync,
    eval_eyecatch,
    resolve_camera_wait,
    resolve_portrait_commit,
    resolve_timed_wait,
    stage_calls,
)
from .native_portrait_acceptance import _function_spans
from .original_dialogue_index import (
    FULL_NUMBER_START,
    DialogueConvention,
    ScannedLine,
    discover_story_functions,
    scan_dialogue_lines,
)
from .original_import import SUPPORTED, read_active_string
from .original_scene_import import (
    BUBBLE_TARGET,
    PRINT_TEXT,
    REGISTER_TEXT,
    OriginalSceneImportError,
    _annotate_call,
    _background_profile,
)

SPEAKER_COMMIT_TARGET = 0x4F1F3
SPEAKER_ACTOR_GLOBAL = 218

HOSHI_CONVENTION = DialogueConvention(
    print_target=PRINT_TEXT,
    register_target=REGISTER_TEXT,
    text_arg_index=0,
    number_start=FULL_NUMBER_START,
    watched_globals=frozenset({934, 936, 937, 939}),
    string_args_as_slot_only=True,
    verify_active_calls=True,
)


@dataclass(frozen=True)
class HoshiSpeakerInfo:
    target: int
    actor_id: int
    args_count: int
    named_slot: int
    alt_slots: dict[int, int]
    fixed_selector: int | None = None


def _first_string_before_call(ins: tuple[Any, ...], call_idx: int) -> int | None:
    """Return the first push_string offset feeding a speaker commit call."""
    first_slot: int | None = None
    for j in range(call_idx - 1, -1, -1):
        op = ins[j].mnemonic
        if op == "push_string":
            first_slot = ins[j].offset
        elif op in ("call", "jz", "jmp", "init_stack", "ret", "ret_value"):
            break
    return first_slot


def _discover_speaker_wrappers(functions: list[Any]) -> dict[int, HoshiSpeakerInfo]:
    """Discover Hoshimemo HD speaker wrappers and forwarding aliases from bytecode."""
    speakers: dict[int, HoshiSpeakerInfo] = {}
    alias_candidates: list[Any] = []

    for f in functions:
        ins = f.instructions
        if SPEAKER_COMMIT_TARGET in f.calls:
            actor_id: int | None = None
            for idx, i in enumerate(ins):
                if (
                    i.mnemonic == "pop_global"
                    and i.operands["value"] == SPEAKER_ACTOR_GLOBAL
                    and idx > 0
                ):
                    prev = ins[idx - 1]
                    if prev.mnemonic in ("push_i8", "push_i16", "push_i32"):
                        actor_id = prev.operands["value"]
                        break
            if actor_id is None:
                continue

            alt_slots: dict[int, int] = {}
            name_arg_slot = -(f.args)
            n = len(ins)
            for idx, i in enumerate(ins):
                if (
                    i.mnemonic == "push_stack"
                    and i.operands["value"] == name_arg_slot
                    and idx + 3 < n
                    and ins[idx + 1].mnemonic in ("push_i8", "push_i16")
                ):
                    val = ins[idx + 1].operands["value"]
                    k = idx + 2
                    if ins[k].mnemonic == "neg":
                        val = -val
                        k += 1
                    if (
                        k + 1 < n
                        and ins[k].mnemonic == "set_e"
                        and ins[k + 1].mnemonic == "jz"
                    ):
                        end_off = ins[k + 1].operands["target"]
                        for m in range(k + 2, n):
                            if ins[m].offset >= end_off:
                                break
                            if ins[m].mnemonic == "push_string":
                                alt_slots.setdefault(val, ins[m].offset)
                                break

            last_commit = next(
                (
                    idx
                    for idx in range(n - 1, -1, -1)
                    if ins[idx].mnemonic == "call"
                    and ins[idx].operands["target"] == SPEAKER_COMMIT_TARGET
                ),
                None,
            )
            if last_commit is None:
                continue
            named_slot = _first_string_before_call(ins, last_commit)
            if named_slot is None:
                continue

            speakers[f.start] = HoshiSpeakerInfo(
                target=f.start,
                actor_id=actor_id,
                args_count=f.args,
                named_slot=named_slot,
                alt_slots=alt_slots,
            )
        elif len(f.calls) == 1 and f.args in (3, 5) and len(ins) <= 15:
            alias_candidates.append(f)

    for f in alias_candidates:
        base = speakers.get(f.calls[0])
        if base is None:
            continue
        forwarded: list[Any] = []
        fixed_selector: int | None = None
        for i in f.instructions:
            op = i.mnemonic
            if op in ("push_i8", "push_i16", "push_i32"):
                forwarded.append(i.operands["value"])
            elif op == "neg" and forwarded and type(forwarded[-1]) is int:
                forwarded[-1] = -forwarded[-1]
            elif op in ("push_stack", "push_nil"):
                forwarded.append(None)
            elif op == "call":
                if len(forwarded) == base.args_count and len(forwarded) > 1:
                    if type(forwarded[1]) is int:
                        fixed_selector = forwarded[1]
                break
        speakers[f.start] = HoshiSpeakerInfo(
            target=f.start,
            actor_id=base.actor_id,
            args_count=f.args,
            named_slot=base.named_slot,
            alt_slots=dict(base.alt_slots),
            fixed_selector=fixed_selector,
        )

    return speakers


def _resolve_speaker(
    sinfo: HoshiSpeakerInfo,
    call: dict[str, Any],
    active: bytes,
    encoding: str,
    name_cache: dict[int, tuple[str, int]],
) -> dict[str, Any] | None:
    args = call["literal_arguments"]
    if len(args) != sinfo.args_count:
        return None
    voice_arg = args[0] if args else None
    if voice_arg is not None and type(voice_arg) is not int:
        return None

    selector = (
        sinfo.fixed_selector
        if sinfo.fixed_selector is not None
        else (args[1] if len(args) > 1 else None)
    )
    if selector is None:
        branch = "named"
        slot = sinfo.named_slot
    elif type(selector) is int and selector in sinfo.alt_slots:
        slot = sinfo.alt_slots[selector]
        branch = (
            "anonymous"
            if selector == -1
            else "alias"
            if selector == -2
            else f"alt_{selector}"
        )
    else:
        return None

    cached = name_cache.get(slot)
    if cached is None:
        cached = read_active_string(active, slot, encoding)
        name_cache[slot] = cached
    name_text, resolved_off = cached
    return {
        "native_actor": sinfo.actor_id,
        "speaker_id": f"native-actor-{sinfo.actor_id}",
        "speaker": name_text.strip(),
        "voice_id": str(voice_arg) if type(voice_arg) is int else "",
        "speaker_call_offset": call["offset"],
        "speaker_wrapper": call["target"],
        "speaker_name_selector": selector,
        "speaker_name_branch": branch,
        "speaker_name_slot": slot,
        "resolved_speaker_name_offset": resolved_off,
    }


class _BackgroundState:
    """Evaluate date setters and image branches within one story function."""

    def __init__(self, functions):
        self.functions = functions
        self.jumps = {}
        self.section = None
        self.values = {}

    def run(self, target, args, state):
        f = self.functions[target]
        if target not in self.jumps:
            self.jumps[target] = {i.offset: n for n, i in enumerate(f.instructions)}
        return stage_calls(f, self.functions, args, state, len(f.instructions), self.jumps[target])

    def apply(self, line):
        if line.function_offset != self.section:
            self.section = line.function_offset
            self.values.clear()
        for c in line.calls:
            if "_bg_writes" in c:
                self.values.update(c.pop("_bg_writes"))
            t = c["target"]
            if t in (0x4D67F, 0x4D71C):
                if c.get("dynamicArguments"):
                    self.values.clear()
                    continue
                # The setters themselves implement omitted fields and day-kind defaults.
                for _ in self.run(t, c["literal_arguments"], self.values):
                    pass
            elif c.get("event_kind") == "background":
                self.choose(c)
            else:
                continue
            c["calendar"] = {name: self.values[k] for k, name in (
                (904, "month"), (905, "day"), (906, "kind"), (907, "period"), (909, "variant")
            ) if k in self.values}

    def choose(self, call):
        if call.get("dynamicArguments"):
            return
        state = self.values.copy()
        for target, args in self.run(call["target"], call["literal_arguments"], state):
            if target == 0x1AEFA:
                # This common setup derives g910 from the current time slot.
                for _ in self.run(target, args, state):
                    pass
            elif target == 0x52BBA:
                if args and args[0] in call.get("background_candidates", ()):
                    call["background_selected"] = args[0]
                    call["background_selection"] = "script-branch-from-section-prefix"
                    # 0x52BBA defaults, followed by 0x4B72F / 0x4AF07 and 0x4B0A3.
                    defaults = (0, 0, 1900, 0, 2000, 425, 375)
                    x, y, z, angle, scale, px, py = (
                        v if v is not None else d for v, d in zip(args[1:8], defaults))
                    py = int(py * 1.24) + (40 if px == 500 else 20)
                    call["background_plane"] = dict(
                        x=int(x * 2.4), y=int(y * 1.8), z=z, rotation=angle, scale=scale,
                        pivotX=int(px * 2.4), pivotY=int(py * 1.8))
                    call["background_camera"] = [0, 0, -200]
            elif target == 0x5465A and "background_selected" in call:
                call["background_camera"] = args[:3]


@lru_cache(maxsize=1)
def scan_hoshi(active: bytes, clean: bytes, identity: str) -> list[dict[str, Any]]:
    """Scan all Hoshimemo HD story functions and return rows numbered from 1001."""
    if identity not in SUPPORTED:
        raise OriginalSceneImportError("无法确定原作脚本版本。")
    active_sha = identity
    encoding = SUPPORTED[identity]

    doc = parse_bytes(clean, encoding="sjis")
    functions = _function_spans(doc)
    from .native_import_size_discovery import remember_rule_source, NativeSizeDiscoveryError
    try:
        remember_rule_source(doc, functions)
    except NativeSizeDiscoveryError:
        # Text indexing is still usable when native image sizing is unavailable.
        pass
    by_start = {f.start: f for f in functions}
    if REGISTER_TEXT not in by_start or PRINT_TEXT not in by_start:
        raise OriginalSceneImportError("clean HCB 缺少已验证的文本登记或显示函数入口")

    story_functions = discover_story_functions(functions, HOSHI_CONVENTION)
    portrait_wrappers = discover_portraits(functions).wrappers
    bases, poses, outfits = portrait_table(by_start[PORTRAIT_TARGET].instructions, -14)
    music = {}
    for f in functions:
        ins = f.instructions
        if (f.args == 1 and f.calls == (0x56C8C,) and len(ins) == 11
                and ins[3].mnemonic in ('push_i8', 'push_i16')
                and [i.mnemonic for i in ins[4:9]] == ['push_nil','push_nil','push_stack','push_nil','call']):
            music[f.start] = ins[3].operands['value']
    speaker_wrappers = _discover_speaker_wrappers(functions)
    cg_load_spec = discover_cg_load(functions, by_start, doc)
    cg_motion_spec = discover_cg_motion(by_start, doc, cg_load_spec)
    pcom_spec = discover_portrait_commit(by_start, doc)
    eye_spec = discover_eyecatch(by_start, doc)
    wait_sync_spec = discover_wait_sync(by_start, doc)
    background_profiles: dict[int, dict[str, Any] | None] = {}
    name_cache: dict[int, tuple[str, int]] = {}
    speaker_by_call_offset: dict[int, dict[str, Any]] = {}
    eye_globals_state: dict[int, Any] = {}
    backgrounds = _BackgroundState(by_start)
    from .original_hoshi import SCREEN_TARGETS, CLEANUP
    from .original_hoshi_cuts import CutSelectors
    cut_selectors = CutSelectors(doc, functions, by_start, CLEANUP, skip=SCREEN_TARGETS)

    def read_str(ins: Any) -> tuple[str, int]:
        return read_active_string(active, ins.offset, encoding)

    def on_call(call: dict[str, Any], _writes: list[list[Any]]) -> None:
        if _writes:
            call["_bg_writes"] = _writes.copy()
            _writes.clear()
        target = call["target"]
        args = call["literal_arguments"]
        sinfo = speaker_wrappers.get(target)
        if sinfo is not None:
            resolved_spk = _resolve_speaker(sinfo, call, active, encoding, name_cache)
            if resolved_spk is not None:
                speaker_by_call_offset[call["offset"]] = resolved_spk
                call.update(
                    {
                        "event_kind": "speaker",
                        "native_actor": resolved_spk["native_actor"],
                        "speaker_id": resolved_spk["speaker_id"],
                        "semantic_status": "verified-speaker-wrapper",
                    }
                )
            else:
                call["semantic_status"] = "unresolved-arguments"

        if target not in background_profiles:
            background_profiles[target] = _background_profile(doc, target)

        if target == BUBBLE_TARGET and (
            len(args) != 1 or type(args[0]) is not int or args[0] not in (0, 1, 2)
        ):
            call.update(
                {
                    "event_kind": "portrait_bubble",
                    "semantic_status": "unresolved-arguments",
                }
            )
            return
        if target == 0x1433B and len(args) <= 7:
            call.update(
                {
                    "event_kind": "background",
                    "semantic_status": "unresolved-arguments",
                }
            )
            return

        _annotate_call(call, portrait_wrappers, background_profiles)
        apply_eyecatch_state_call(eye_spec, target, args, eye_globals_state)
        if target in music:
            call["musicTrack"] = music[target]
        cut_selectors.annotate(call)
        if target in portrait_wrappers:
            who, pose, outfit, _ = portrait_wrappers[target]
            costume = outfits.get(who, {}).get(outfit)
            if costume is None and _ACTOR_OUTFIT_SUFFIX.get((who, outfit)) == "":
                costume = ""
            if who in bases and pose in poses[who] and costume is not None:
                call["bodyBase"] = bases[who] + poses[who][pose] + costume
        if cg_load_spec is not None and target in cg_load_spec.wrappers:
            call.update(
                event_kind="cg_load",
                cg_resource=cg_load_spec.wrappers[target],
                cg_rs_scale=cg_load_spec.rs_scale,
                cg_stage_scale=cg_load_spec.stage_scale,
                cg_xy_mult=list(cg_load_spec.xy_mult),
                semantic_status="verified-cg-wrapper",
            )
        elif cg_motion_spec is not None and target == cg_motion_spec.wrapper_target:
            call.update(
                event_kind="cg_motion",
                cg_rs_scale=cg_motion_spec.rs_scale,
                cg_stage_scale=cg_motion_spec.stage_scale,
                cg_xy_mult=list(cg_motion_spec.xy_mult),
                cg_arg0_mult=cg_motion_spec.arg0_mult,
                cg_default_dur=cg_motion_spec.default_dur_mode1,
                cg_default_curve=cg_motion_spec.default_curve,
                semantic_status="verified-cg-motion",
            )
        elif eye_spec is not None and target == eye_spec.target:
            if call.get("dynamicArguments"):
                call.update(
                    event_kind="eyecatch",
                    semantic_status="unresolved-arguments",
                    reason=f"过场动画/Eyecatch（0x{target:X}）含动态参数，暂未转换",
                )
            else:
                ev, ev_err = eval_eyecatch(eye_spec, by_start, args, eye_globals_state)
                if ev is not None:
                    call.update(
                        event_kind="eyecatch",
                        eyecatch_bg=ev.bg_image,
                        eyecatch_overlays=list(ev.overlay_images),
                        eyecatch_timing=dict(eye_spec.timing, inMs=ev.fade_in_ms, outMs=ev.fade_out_ms),
                        eyecatch_stop_bgm=ev.stop_bgm,
                        eyecatch_bgm_stop_ms=ev.bgm_stop_ms,
                        eyecatch_se_stop_ms=ev.se_stop_ms,
                        eyecatch_env_stop_ms=ev.env_stop_ms,
                        semantic_status="verified-eyecatch",
                    )
                else:
                    call.update(
                        event_kind="eyecatch",
                        semantic_status="unresolved-arguments",
                        reason=ev_err or f"过场动画/Eyecatch（0x{target:X}）无法解析画面",
                    )
        elif pcom_spec is not None and target == pcom_spec.wrapper_target:
            call.setdefault("event_kind", "portrait_apply")
            timing, reason = resolve_portrait_commit(pcom_spec, args)
            if timing and not call.get("dynamicArguments"):
                call["commitMs"] = timing[0]
            else:
                call["reason"] = reason or "立绘切换使用了运行时参数"
        elif target in wait_sync_spec.timed_waits:
            wspec = wait_sync_spec.timed_waits[target]
            dur_ms, reason = resolve_timed_wait(wspec, args)
            if dur_ms is not None and not call.get("dynamicArguments"):
                call.update(
                    event_kind="timed_wait",
                    waitMs=dur_ms,
                    waitArg=wspec.dur_arg_idx,
                    semantic_status="verified-timed-wait",
                )
            else:
                call.update(
                    event_kind="timed_wait",
                    semantic_status="unresolved-arguments",
                    reason=reason or "定时等待含动态或未支持参数",
                )
        elif target in wait_sync_spec.camera_waits:
            ok_cam, reason = resolve_camera_wait(wait_sync_spec.camera_waits[target], args)
            if ok_cam and not call.get("dynamicArguments"):
                call.update(
                    event_kind="camera_wait",
                    semantic_status="verified-camera-wait",
                )
            else:
                call.update(
                    event_kind="camera_wait",
                    semantic_status="unresolved-arguments",
                    reason=reason or "镜头等待含动态或未支持参数",
                )

    def build_row(line: ScannedLine) -> dict[str, Any]:
        backgrounds.apply(line)
        spk_call = next(
            (c for c in reversed(line.calls) if c.get("event_kind") == "speaker"),
            None,
        )
        speaker = (
            speaker_by_call_offset.pop(spk_call["offset"], None)
            if spk_call is not None
            else None
        )
        # Clear any earlier superseded speaker entries in this line span.
        for c in line.calls:
            speaker_by_call_offset.pop(c["offset"], None)

        source: dict[str, Any] = {
            "function_offset": line.function_offset,
            "text_slot_offset": line.text_slot_offset,
            "resolved_text_offset": line.resolved_text_offset,
            "registration_offset": line.registration_offset,
            "print_call_offset": line.print_call_offset,
            "start_offset": line.start_offset,
            "end_offset": line.end_offset,
        }
        if speaker is not None:
            for key in (
                "speaker_call_offset",
                "speaker_wrapper",
                "native_actor",
                "speaker_name_selector",
                "speaker_name_branch",
                "speaker_name_slot",
                "resolved_speaker_name_offset",
            ):
                source[key] = speaker[key]

        return {
            "number": line.number,
            "line_id": f"original:{active_sha[:16]}:{line.text_slot_offset:06x}",
            "kind": "dialogue" if speaker is not None else "narration",
            "text": line.text,
            "speaker_id": speaker["speaker_id"] if speaker is not None else "",
            "speaker": speaker["speaker"] if speaker is not None else "",
            "voice_id": speaker["voice_id"] if speaker is not None else "",
            "section": line.section,
            "source": source,
            "functions": {
                "placeholder": True,
                "call_count": len(line.calls),
                "source_ref": {
                    "hcb_sha256": active_sha,
                    "start_offset": line.start_offset,
                    "end_offset": line.end_offset,
                    "calls": line.calls,
                    "execution": "not-executed",
                    "scope": "source-span-not-runtime-trace",
                    "evidence_grade": "A-for-callsite-and-literals",
                },
            },
            "warnings": [],
        }

    return scan_dialogue_lines(
        story_functions,
        by_start,
        HOSHI_CONVENTION,
        read_string=read_str,
        active_bytes=active,
        on_call=on_call,
        build_row=build_row,
        error_type=OriginalSceneImportError,
    )

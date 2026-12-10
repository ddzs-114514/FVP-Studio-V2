"""Source-locked, pre-commit scene transactions for the original 158--210 range.

The speaker wrapper commits portraits too: PRINT_TEXT is *not* a safe staging
boundary. All added registrations are staged before the first native commit.
Original functions are never edited. Private copies have decoded relocations,
including translated string slots; CG text cleanup is scoped by call routing,
not by a temporary global flag that could leak across a yield/save operation.

Bytecode checks are not a renderer. This path still requires normal-speed game
acceptance; the independently accepted v74 probe covers only the CG loader.
"""
from __future__ import annotations

import copy
import hashlib
import struct

from .original_import import read_active_string
from .original_portrait_actions import (
    _arguments, _call, _push, _syscall, _source_ref, _source_geometry,
    _source_metadata, _resolved_registration_arguments, _inverse_editor_pose,
    _round_half_away_from_zero, compile_portrait_action,
)
from .original_scene_import import (
    BUBBLE_TARGET, CLEAR_PORTRAIT_TARGET, COMMIT_PORTRAIT_TARGET,
)

ALPHA = 0x54343
THREAD_NEXT = 0x37446


def global_get(index):
    return b"\x0f" + struct.pack("<H", index)


def global_set(index, value):
    return _push(value) + b"\x15" + struct.pack("<H", index)


class Fragment:
    """Small absolute-branch assembler; labels cannot target a byte operand."""
    def __init__(self, address):
        self.address, self.data, self.labels, self.fixups = address, bytearray(), {}, []

    def add(self, data):
        self.data.extend(data)

    def label(self, name):
        if name in self.labels:
            raise ValueError("duplicate native fragment label")
        self.labels[name] = self.address + len(self.data)

    def branch(self, opcode, label):
        self.fixups.append((len(self.data) + 1, label))
        self.add(bytes((opcode,)) + b"\0" * 4)

    def finish(self):
        for offset, name in self.fixups:
            struct.pack_into("<I", self.data, offset, self.labels[name])
        return bytes(self.data)


class NativeHelpers:
    def __init__(self, candidate, clean, active, document):
        self.candidate, self.clean, self.active = candidate, clean, active
        self.document = document
        for index, name, arity in ((42, "MotionAlpha", 6), (43, "MotionAlphaStop", 1),
                (44, "MotionAlphaTest", 1), (77, "PrimSetAlpha", 2),
                (79, "PrimSetDraw", 2), (82, "PrimSetRS", 3), (91, "PrimSetZ", 2),
                (145, "V3DMotionTest", 0)):
            item = document.header.syscalls[index]
            if (item.name, item.args) != (name, arity):
                raise ValueError("native transaction syscall ABI mismatch")
        self.instructions = {i.offset: i for i in document.instructions}
        self.entries = [i.offset for i in document.instructions if i.opcode == 1]
        self.cache, self.reports = {}, []

    def append(self, key, body):
        if key in self.cache:
            return self.cache[key]
        start = len(self.candidate)
        self.candidate.extend(body)
        self.cache[key] = start
        self.reports.append({"name": str(key), "address": start,
            "end": len(self.candidate), "sha256": hashlib.sha256(body).hexdigest()})
        return start

    def noop(self, arity):
        return self.append(("argument-consuming-noop", arity), bytes((1, arity, 0, 4)))

    def clone(self, start, *, key=None, routes=None, replacements=None, insertions=None):
        key = key or ("private", start)
        if key in self.cache:
            return self.cache[key]
        end = next(x for x in self.entries if x > start)
        items = [i for i in self.document.instructions if start <= i.offset < end]
        if not items or items[0].offset != start or items[-1].opcode not in (4, 5):
            raise ValueError(f"native function boundary not proven at {start:X}")
        routes, replacements, insertions = routes or {}, replacements or {}, insertions or {}
        if (set(replacements) | set(insertions)) - {i.offset for i in items}:
            raise ValueError("private copy edit is not an instruction boundary")
        address = len(self.candidate)
        offsets, chunks, cursor = {}, {}, address
        for ins in items:
            raw = self.active[ins.offset:ins.offset + ins.size]
            if ins.opcode == 14:
                _, resolved = read_active_string(self.active, ins.offset, "gb18030")
                size = 2 + self.active[resolved + 1]
                raw = self.active[resolved:resolved + size]
                if raw[:1] != b"\x0e" or len(raw) != size:
                    raise ValueError("invalid translated literal in private native copy")
            elif raw != ins.raw:
                raise ValueError("private native source changed outside a translated literal")
            raw = replacements.get(ins.offset, raw)
            offsets[ins.offset] = cursor  # branch to insertion, never past it
            chunks[ins.offset] = raw
            cursor += len(insertions.get(ins.offset, b"")) + len(raw)
        output = bytearray()
        relocations = []
        for ins in items:
            output.extend(insertions.get(ins.offset, b""))
            raw = chunks[ins.offset]
            if ins.offset not in replacements:
                target = ins.operands.get("target")
                if ins.opcode in (6, 7):
                    if target not in offsets:
                        raise ValueError("private native branch escapes its function")
                    raw = bytes((ins.opcode,)) + struct.pack("<I", offsets[target])
                elif ins.opcode == 2 and target in routes:
                    raw = _call(routes[target])
                if raw != chunks[ins.offset]:
                    relocations.append({"source": ins.offset, "copy": address + len(output),
                                        "from": target, "to": struct.unpack_from("<I", raw, 1)[0]})
            output.extend(raw)
        result = self.append(key, bytes(output))
        self.reports[-1].update(source=start, source_end=end, relocations=relocations,
            replaced_instructions=sorted(replacements), insertions=sorted(insertions))
        return result

    def protected_text(self):
        # Suppress only 4498 in this private text-preparation chain. No G16
        # save/set/restore around a yielding function and no global mutation.
        cleanup = self.clone(0x4C794, routes={0x68497: self.noop(0)})
        prepare = self.clone(0x4F268, routes={0x4C794: cleanup})
        return self.clone(0x4F429, routes={0x4F268: prepare})

    def hidden_cg_loader(self):
        key = ("private-cg-v74",)
        if key in self.cache:
            return self.cache[key]
        hidden = (b"\x10\xfc" + _arguments([0]) + _syscall(77)
                  + b"\x10\xfc" + _arguments([0]) + _syscall(79))
        sprite = self.clone(0x37104, key="cg-hidden-sprite",
                            insertions={0x3714A: hidden})
        part = self.clone(0x53B26, routes={0x37104: sprite})
        load = self.clone(0x53A6D, routes={0x53B26: part})
        replacements = {}
        for offset, target, arity in ((0x539E2, 0x5465A, 4), (0x53A62, 0x4B47E, 3)):
            if self.clean[offset:offset + 5] != _call(target):
                raise ValueError("v74 camera-reset callsite changed")
            replacements[offset] = _call(self.noop(arity))
        return self.clone(0x5368B, key=key, routes={0x53A6D: load}, replacements=replacements)

    def background_helpers(self):
        # Keep the original, possibly still moving camera; no restore-to-an-
        # endpoint jump after loading. 4383's reset is replaced only here.
        # 4391 commits pending portraits and yields AFTER creating the BG but
        # BEFORE 4383 sets its pivot/XY/Z/RS. Defer that commit to the caller;
        # the old dissolve is drained before any resource is replaced below.
        if self.clean[0x5327E:0x53281] != _syscall(15):
            raise ValueError("background loader wait callsite changed")
        load = self.clone(0x5313B, key="atomic-bg-loader",
            routes={COMMIT_PORTRAIT_TARGET: self.noop(3)},
            replacements={0x5327E: _call(self.noop(1))})
        primary = self.clone(0x52BBA, routes={0x5465A: self.noop(4), 0x5313B: load})
        blur = self.clone(0x52CCF, routes={0x5313B: load})
        transition = self.clone(0x57F42, key="bg-transition-without-text-replay",
                                routes={0x4F43B: self.noop(0)})
        return primary, blur, transition

    def active_primitive(self, actor):
        if actor not in (2, 4):
            raise ValueError("only the source-verified actor 2/4 buffer pairs are supported")
        key = ("active-primitive", actor)
        if key in self.cache:
            return self.cache[key]
        first = 100 + (actor - 1) * 2
        f = Fragment(len(self.candidate))
        f.add(bytes((1, 0, 0)) + global_get(328 + actor) + _push(1) + b"\x22")
        f.branch(7, "other")
        f.add(_push(first) + b"\x05")
        f.label("other")
        f.add(_push(first + 1) + b"\x05")
        return self.append(key, f.finish())

    def actor_alpha(self, actor, start, end, duration, wait=False):
        primitive = self.active_primitive(actor)
        # Only the front buffer receives the fade. Fading both to 255 revives
        # the old body/face buffer and defeats native double buffering.
        return (_call(primitive) + b"\x14" + _arguments([start, end, duration,
                1 if wait else None, None, None, None]) + _call(ALPHA))

    def alpha_wait(self, actor):
        primitive = self.active_primitive(actor)
        key = ("wait-owned-alpha", actor)
        if key in self.cache:
            return self.cache[key]
        f = Fragment(len(self.candidate))
        f.add(bytes((1, 0, 0)))
        f.label("test")
        f.add(_call(primitive) + b"\x14" + _syscall(44) + b"\x14\x09\x22")
        f.branch(7, "done")
        f.add(_call(THREAD_NEXT))
        f.branch(6, "test")
        f.label("done")
        f.add(b"\x04")
        return self.append(key, f.finish())

    def camera_wait(self):
        key = "wait-original-camera-without-stopping-or-resetting"
        if key in self.cache:
            return self.cache[key]
        f = Fragment(len(self.candidate))
        f.add(bytes((1, 0, 0)))
        f.label("test")
        f.add(_syscall(145) + b"\x14\x09\x22")
        f.branch(7, "done")
        f.add(_call(THREAD_NEXT))
        f.branch(6, "test")
        f.label("done")
        f.add(b"\x04")
        return self.append(key, f.finish())

    def clear_actor(self, actor):
        key = ("idempotent-in-place-exit", actor)
        if key in self.cache:
            return self.cache[key]
        f = Fragment(len(self.candidate))
        # 329/330/... is 0 or 1 while a buffer is registered and Nil after
        # native retirement. 690/691/... is only a same-body scratch flag:
        # 4483 resets it after EVERY commit, so it cannot test visibility.
        f.add(bytes((1, 0, 0)) + global_get(328 + actor) + b"\x08\x23")
        f.branch(7, "done")
        # A native 1 ms retirement starts from the cached target alpha. Zero
        # both owned buffers AND that target before scheduling retirement,
        # otherwise the completed fade can rebound for one render tick.
        for primitive in (100 + (actor - 1) * 2, 101 + (actor - 1) * 2):
            f.add(_arguments([primitive]) + _syscall(43))
            f.add(_arguments([primitive, 0]) + _syscall(77))
        f.add(global_set(727 + actor, 0))
        f.add(_arguments([actor, 0]) + _call(CLEAR_PORTRAIT_TARGET))
        f.label("done")
        f.add(b"\x04")
        return self.append(key, f.finish())

    def visible_actor_alpha(self, actor, start, end, duration):
        key = ("visible-actor-alpha", actor, start, end, duration)
        if key in self.cache:
            return self.cache[key]
        if end == "native-target":
            alpha = (_call(self.active_primitive(actor)) + b"\x14" + _push(start)
                + global_get(727 + actor) + _arguments([duration, None, None, None, None]) + _call(ALPHA))
        else:
            alpha = self.actor_alpha(actor, start, end, duration)
        f = Fragment(len(self.candidate))
        f.add(bytes((1, 0, 0)) + global_get(328 + actor) + b"\x08\x23")
        f.branch(7, "done")
        f.add(alpha)
        f.label("done")
        f.add(b"\x04")
        return self.append(key, f.finish())


def registered_pose(operation):
    """Invert editor size into native cached Z, not a disposable PrimSetRS.

    Untouched geometry keeps the original registration values even when the
    original camera moved. Only explicit pose changes are inverted.
    """
    source = _source_ref(operation)
    args = _resolved_registration_arguments(source, action="enter", method="cut")
    if operation["action"] == "enter":
        args[2] = 0  # new V1 entries are in-place, not the inherited slide-in code
    args[8] = _round_half_away_from_zero(operation["after"]["opacity"] * 255)
    _, pose = _source_geometry(source, operation["body_metadata"])
    desired = operation["after"]
    changed = any(abs(float(desired[k]) - float(operation["before"][k])) > t
                  for k, t in (("x", 1.0), ("y", 1.0), ("scale", 0.005)))
    if not changed:
        return args, {"mode": "native-pose-preserved", "reference_z": args[3]}
    geometry, _ = _source_geometry(source, operation["body_metadata"])
    camera = operation.get("runtime_camera") or source["camera"]
    native_xy, _, inverse = _inverse_editor_pose(source=source, source_geometry=geometry,
        source_pose=pose, desired=desired, metadata=_source_metadata(operation["body_metadata"]),
        runtime_camera=camera)
    projection = geometry["projection"]
    native_z = float(camera[2]) + inverse["target_depth"] * projection["native_scale"] / inverse["requested_primitive_scale"]
    reference_z = _round_half_away_from_zero(native_z + (400 if source["form"] == 0 else 0))
    if not 401 <= reference_z <= 8000:
        raise ValueError("缩放反演后的原生 Z 超出当前已验证范围")
    args[3] = reference_z
    args[4] = native_xy[0] - {0: 250, 1: 0, 2: -250}[source["position_code"]]
    args[5] = native_xy[1] - (260 if source["form"] == 0 else 340)
    return args, {"mode": "native-registration-xy-z", "reference_z": reference_z,
        "native_xy": native_xy, "native_scale": projection["native_scale"],
        "camera": list(camera), "direct_prim_set_rs": False}


def compile_portrait_batch(helpers, operations, source_targets):
    """Coalesce registrations before any commit; keep only final visibility."""
    actors, reports, deferred = {}, [], []
    for op in operations:
        if op["action"] == "move":
            deferred.append(op)
            continue
        # Reuse the source/identity/pose gate, never the late-render payload.
        _, gate = compile_portrait_action(helpers.clean, helpers.active, op)
        reports.append({"node_id": op["node_id"], "schema": gate["schema"],
            "source_verification": gate["source_verification"], "operation": gate["operation"],
            "geometry": {"before": gate["geometry"]["before"], "after": gate["geometry"]["after"]},
            "calls": [], "call_details_owner": "line_hooks.portrait_batches and private_native_helpers",
            "placement": "before-first-native-commit", "legacy_emitter_bytes_used": False,
            "runtime_verified": False, "writes_performed": False})
        record = actors.setdefault(op["actor"], {"op": op, "wrapper": None, "visibility": None})
        if op["action"] == "expression":
            record["wrapper"] = op["wrapper_target"]
            record["expression_only"] = record.get("expression_only", True)
        else:
            record["op"] = op
            record["expression_only"] = False
        if op["action"] in ("enter", "exit"):
            record["visibility"] = op["action"]
            record["visibility_op"] = op
    output, fades, exits, waiters = bytearray(), [], [], []
    lifecycle = any(v["visibility"] is not None for v in actors.values())
    registrations = []
    for actor, record in actors.items():
        op, visibility = copy.deepcopy(record["op"]), record["visibility"]
        if visibility is not None:
            control = record["visibility_op"]
            op.update(action=visibility, method=control["method"],
                      duration_ms=control["duration_ms"], wait_for_completion=control["wait_for_completion"])
        if visibility == "exit":
            if op["method"] == "fade" and op["duration_ms"] > 0:
                if not op["wait_for_completion"]:
                    raise ValueError("V1 原地淡出需启用等待完成；异步退场的延后注销尚未实现")
                fades.append(helpers.actor_alpha(actor, None, 0, op["duration_ms"]))
                waiters.append(actor)
                exits.append(actor)
            else:
                output.extend(_call(helpers.clear_actor(actor)))
            continue
        wrapper = record["wrapper"] or source_targets.get(op["source_ref"]["callsite"]) or op["wrapper_target"]
        if record.get("expression_only"):
            args, geometry = [None] * 9, {"mode": "native-expression-transition"}
        else:
            args, geometry = registered_pose(op)
            output.extend(_arguments([op["source_ref"]["resource_components"]["bubble_mode"]]) + _call(BUBBLE_TARGET))
        if visibility == "enter" and op["method"] == "fade" and op["duration_ms"] > 0:
            args[8] = 0
            fades.append(helpers.actor_alpha(actor, 0,
                _round_half_away_from_zero(op["after"]["opacity"] * 255), op["duration_ms"]))
            # Alpha=0 was only the hidden initial state, not the retained
            # logical target used by later native/CG transitions.
            fades[-1] += global_set(727 + actor, _round_half_away_from_zero(op["after"]["opacity"] * 255))
            if op["wait_for_completion"]:
                waiters.append(actor)
        output.extend(_arguments(args) + _call(wrapper))
        registrations.append({"actor": actor, "target": wrapper, "arguments": args, "geometry": geometry})
    for report in reports:
        actor = report["operation"]["actor"]
        report["effective_visibility"] = actors[actor]["visibility"]
        report["coalesced_into_actor"] = actor
        registration = next((r for r in registrations if r["actor"] == actor), None)
        if registration:
            report["geometry"]["compiled"] = copy.deepcopy(registration["geometry"])
    if lifecycle:
        output.extend(_arguments([1, None, None]) + _call(COMMIT_PORTRAIT_TARGET))
        for fade in fades:
            output.extend(fade)
        for actor in dict.fromkeys(waiters):
            output.extend(_call(helpers.alpha_wait(actor)))
        for actor in exits:
            output.extend(_call(helpers.clear_actor(actor)))
        if exits:
            output.extend(_arguments([1, None, None]) + _call(COMMIT_PORTRAIT_TARGET))
    # Existing move support is not added to the new acceptance workflow. It
    # remains explicit and goes after the native commit, never auto-generated.
    if deferred:
        if not lifecycle:
            output.extend(_arguments([None, None, None]) + _call(COMMIT_PORTRAIT_TARGET))
        for op in deferred:
            code, report = compile_portrait_action(helpers.clean, helpers.active, op)
            output.extend(code)
            reports.append({"node_id": op["node_id"], **report})
    return bytes(output), reports, {"registrations": registrations,
        "coalesced_actors": sorted(actors), "alpha_wait_actors": list(dict.fromkeys(waiters)),
        "commit_policy": "single-staging-commit" if lifecycle else "original-duration-and-parts-motion"}


def compile_visual_transaction(helpers, operation):
    from .original_visual_actions import (_validate_operation, compile_visual_action,
                                          _push_cp932_string)
    from .hoshimemo_scene_hook import HOSHIMEMO_SCENE_HOOK_ABI
    from .cg_workspace import fit_cg_scale
    op = copy.deepcopy(operation)
    if op["kind"] == "background":
        op.pop("stage_camera", None)
        code, report = compile_visual_action(helpers.clean, helpers.active, op)
        primary, blur, transition = helpers.background_helpers()
        # Exact call instructions emitted by the trusted visual emitter.
        for old, new in ((0x52BBA, primary), (0x52CCF, blur), (0x57F42, transition)):
            if code.count(_call(old)) != 1:
                raise ValueError("background compiler call signature changed")
            code = code.replace(_call(old), _call(new), 1)
        code = _arguments([True]) + _syscall(15) + code
        for call in report["call_chain"]:
            routes = {0x52BBA: primary, 0x52CCF: blur, 0x57F42: transition}
            if call["target"] in routes:
                call["source_target"] = call["target"]
                call["target"] = routes[call["target"]]
                call["target_hex"] = f'0x{call["target"]:X}'
        report["native"]["call_chain"] = copy.deepcopy(report["call_chain"])
        report["emitbytes"].update(byte_count=len(code), sha256=hashlib.sha256(code).hexdigest(),
            insertion_contract="before first native speaker/text portrait commit")
        report["original_wrapper_interaction"] = {"mode": "pre-commit-private-background",
            "loader_camera_reset_suppressed": True, "mid_load_commit_and_wait_suppressed": True,
            "old_dissolve_waited_before_resource_load": True, "runtime_verified": False}
        report.update(placement="before-first-native-commit", camera_policy="preserve-original-camera",
            text_replay_before_dissolve=False, scene_wide_clear=False)
        return code, report
    # Keep the ordinary resource/archive/shape gates, but never use 861 or the
    # old scene-wide clear/restore sequence for a local CG.
    if op["action"] == "clear":
        op["restore_underlying"] = True
    normalized = _validate_operation(op)
    duration = normalized["effective_duration_ms"] or 1
    output = bytearray(_arguments([None if op["action"] == "show" else 1, None, None])
                       + _call(COMMIT_PORTRAIT_TARGET))
    if op["action"] == "show":
        # Preserve native pose/face transition duration. Settle the existing
        # camera before using its cached endpoint as the CG's local frame of
        # reference; never force V3DSet or cancel that original track.
        output.extend(_call(helpers.camera_wait()))
        selector = dict(HOSHIMEMO_SCENE_HOOK_ABI.generic_event_visual_archive_selectors)[op["archive_name"]]
        load = helpers.hidden_cg_loader()
        output.extend(_push_cp932_string(op["resource_name"], "CG")
            + _arguments([0, 1, None, 0, 0, 2000, None, None, selector]) + _call(load))
        scale = fit_cg_scale(int(op["width"]), int(op["height"]))
        # Runtime native camera cache, not a hard-coded -200/400 snapshot.
        # Only this CG's depth changes; the original V3D track is untouched.
        z = global_get(844) + _push(2000) + b"\x1a"
        output.extend(_push(191) + z + _syscall(91))
        for index in (157, 158):
            output.extend(z + b"\x15" + struct.pack("<H", index))
        output.extend(_push(191) + global_get(842) + global_get(843) + _call(0x4B0A3))
        output.extend(_arguments([191, 0, scale]) + _syscall(82))
        for primitive in (190, 191):
            output.extend(_arguments([primitive]) + _syscall(43))
            output.extend(_arguments([primitive, 0]) + _syscall(77))
        output.extend(_arguments([190, 0]) + _syscall(79))
        output.extend(_arguments([191, 1]) + _syscall(79))
        for actor in (2, 4):
            output.extend(_call(helpers.visible_actor_alpha(actor, None, 0, duration)))
        output.extend(_arguments([191, 0, 255, duration, 1, None, None, None]) + _call(ALPHA))
    else:
        # Source body changes may have prepared a new back buffer while the CG
        # covered it. Hide both first, then fade only the current front buffer.
        for primitive in (102, 103, 106, 107):
            output.extend(_arguments([primitive, 0]) + _syscall(77))
        for actor in (2, 4):
            output.extend(_call(helpers.visible_actor_alpha(actor, 0, "native-target", duration)))
        output.extend(_arguments([191, None, 0, duration, 1, None, None, None]) + _call(ALPHA))
        for primitive in (190, 191):
            output.extend(_arguments([primitive, 0]) + _syscall(79))
        output.extend(_arguments([None]) + _call(0x53C16))  # 4399 logical reset; no scene clear
    return bytes(output), {"kind": "cg", "action": op["action"], "node_id": op["node_id"],
        "method": op["method"], "duration_ms": duration, "runtime_verified": False,
        "loader_evidence": "v72-hidden-load/v73-preserve-camera/v74-local-depth",
        "text_cleanup": "private-call-chain-no-global-guard", "scene_wide_clear": False,
        "camera_policy": "unchanged", "cg_depth": "native camera Z + 2000",
        "actor_policy": "front-buffer-alpha-only-no-destroy-or-reload"}

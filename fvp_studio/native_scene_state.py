"""Reuse the paired native state bridge for ordinary, non-CG scenes.

Binding only reads the registered target. Generated EXE/HCB bytes may enter a
fresh test copy together; no original file is changed. CG loading, geometry
and presentation are deliberately NOT prerequisites for this restoration.
"""
from copy import deepcopy

from .hoshimemo_scene_hook import HOSHIMEMO_SCENE_HOOK_ABI, _arguments, _call, _push_global, _pop_global, _syscall
from .native_background_layers import NativeBackgroundLayers
from .native_cg_motion_quiescence import CHANNELS
from .native_cg_motion_stop_binding import NativeCGMotionStopBinding
from .native_cg_original_resource_journal import NativeCGOriginalResourceJournal
from .native_cg_primitive_groups import NativeCGPrimitiveGroups
from .native_cg_scene_thread_image import NativeCGSceneThreadImage
from .native_cg_snapshot_storage import NativeCGSnapshotStorage
from .native_cg_thread_handoff import NativeCGThreadHandoff
from .native_cg_thread_slots import NativeCGThreadSlots
from .native_portrait_dialogue import NativePortraitDialogue
from .native_portrait_handles import extract_dispatcher_handles
from .native_portrait_slots import NativePortraitSlots
from .native_script_state import NativeScriptStateClosure


SCHEMA = "fvp-native-scene-state/1"


class NativeSceneState:
    def __init__(self, target, *, image_ed_slot=None, authored_portraits=False):
        self.target, self.context = target, target.context
        self.source, self.analysis = self.context.document, self.context.analysis_document
        executable = (target.root / target.executable).read_bytes()
        self.thread_handoff = NativeCGThreadHandoff(self.context, executable)
        self.snapshot_storage = NativeCGSnapshotStorage(self.thread_handoff)
        self.thread_slots = NativeCGThreadSlots(self.context, self.thread_handoff)
        self.native_groups = NativeCGPrimitiveGroups(executable)
        self.layers = NativeBackgroundLayers(self.context)
        fast_portrait_entry = (authored_portraits and image_ed_slot is None
            and self.analysis.source_sha256 == HOSHIMEMO_SCENE_HOOK_ABI.clean_source_sha256)
        self.catalog = NativePortraitSlots(self.source, self.analysis, target.discovery,
            with_handle_flow=True, runtime_context=self.context,
            fast_portrait_entry=fast_portrait_entry)
        primitives = {r['primitive'] for r in self.layers.layers.values()}
        graphs = {r['graph'] for r in self.layers.layers.values()}
        parts = set()
        for slot in self.catalog.slots:
            handles = slot.evidence['dispatcher_handles']
            primitives.update(handles['primitive_ids'])
            graphs.update(handles['graph_ids'])
            parts.update(handles['parts_ids'])
        self.has_image_ed = image_ed_slot is not None
        self.slot8_clear = b''
        self.slot8_range = None
        self.lookout_light_range = None
        self.slot8_buffers = []
        self.slot8_immediate_apply_used = False
        extra_globals = set()
        if ((self.has_image_ed or authored_portraits)
                and self.analysis.source_sha256 == HOSHIMEMO_SCENE_HOOK_ABI.clean_source_sha256
                and all(slot.selector != 8 for slot in self.catalog.slots)):
            # The lookout scene uses the original childhood Yume registration
            # (selector/action/outfit 8/10/9). Its timed exit is not a carrier
            # for authoring actors. Keep it separate from the allocatable slots.
            dispatcher = target.discovery['profile_seed']['native_symbols']['portrait_dispatcher']
            handles, _ = extract_dispatcher_handles(self.source, self.analysis, dispatcher,
                selector=8, primitive_ids=(114, 115), action_code=10, outfit_code=9)
            clear_prefix = _arguments([8, None]) + _call(self.catalog.clear_target)
            timed_clear = clear_prefix + _arguments([1000, None, None]) + _call(self.catalog.apply_target)
            start = 0x9B15A
            if any(doc.original_bytes[start:start+len(timed_clear)] != timed_clear for doc in (self.source, self.analysis)):
                raise ValueError('当前目标与原作展望台 8 号角色退场调用不一致。')
            entry_contract = getattr(self.catalog, '_entry_batch_contract', None)
            if (not self.has_image_ed and entry_contract
                    and entry_contract.get('immediate_apply_supported')
                    and entry_contract.get('immediate_apply_bytes')):
                # Ordinary authored-portrait entry uses the target's verified
                # 1ms non-waiting apply; ED keeps its existing 1000ms exit.
                self.slot8_clear = clear_prefix + entry_contract['immediate_apply_bytes']
                self.slot8_immediate_apply_used = True
            else:
                self.slot8_clear = timed_clear
            self.slot8_buffers = handles['buffers']
            primitives.update(handles['primitive_ids'])
            graphs.update(handles['graph_ids'])
            parts.update(handles['parts_ids'])
            extra_globals.update(handles['binding_global_ids'])
        if image_ed_slot is not None:
            self.native_groups.validate_pair(image_ed_slot, 0)
            if image_ed_slot in graphs or image_ed_slot in primitives:
                raise ValueError('ED 图层与当前目标的舞台素材共用了编号。')
            graphs.add(image_ed_slot)
        if 0 in primitives:
            raise ValueError("普通场景不能将原生全局图层 0 当作自己的角色或背景。")
        self.primitives, self.graphs = tuple(sorted(primitives)), tuple(sorted(graphs))
        self.original_graph_journal = NativeCGOriginalResourceJournal(
            self.thread_handoff, self.snapshot_storage, self.graphs, parts=sorted(parts))
        self.channels = {}
        table = self.thread_handoff.table
        reviewed = {name for start, _, stop in CHANNELS.values()
                    for name in (start, stop, start + 'Test')} | {'MotionPause'}
        unknown = sorted(n for n in table if n.startswith('Motion') and n not in reviewed)
        if unknown:
            raise ValueError("普通场景状态恢复尚未配对这些原生动画：" + "、".join(unknown))
        for name, (start, arities, stop) in CHANNELS.items():
            if start not in table:
                continue
            if table[start][1] not in arities or table.get(stop, (None, None))[1] != 1:
                raise ValueError("普通场景状态恢复的动画通道未配对：" + start)
            self.channels[name] = dict(start=start, start_arity=table[start][1],
                stop=stop, stop_arity=1, stop_syscall_id=table[stop][0])
        self.motion_binding = NativeCGMotionStopBinding(executable, self.channels)
        self.motion_binding.validate(self.channels, self.primitives)
        backend = self.layers.backend
        roots = [backend.primary_target, backend.dissolve_target]
        if backend.blur_target is not None:
            roots.append(backend.blur_target)
        self.background_state = NativeScriptStateClosure(self.source, self.analysis,
            sorted(set(roots)), runtime_context=self.context)
        lifecycle = self.catalog.compile_known_entry_lifecycle(self.source)
        self.ed_entry_clear = lifecycle['clear'] if image_ed_slot is not None else b''
        self.ed_entry_clear_range = None
        ids = sorted(set(lifecycle['report']['global_ids']) | set(self.background_state.global_ids) | extra_globals)
        self.snapshot = self.snapshot_storage.reserve(dict(
            snapshot=b''.join(_push_global(g) for g in ids),
            restore=b''.join(_pop_global(g) for g in reversed(ids)),
            report=dict(global_ids=ids)), 'original_non_cg_scene_globals')
        self.output = self.guard = self.dialogue = None
        self.thread_cleanups = []
        self.thread_image_report = None
        self.check_unchanged()

    def start(self, output, *, stage_hook=None):
        if self.output is not None or not isinstance(output, bytearray) or output != b'\x01\0\0':
            raise ValueError("普通场景状态恢复需要尚未使用的独立原生函数入口。")
        self.output = output
        output.extend(self.snapshot['snapshot'])
        if (stage_hook == 0x9B27A
                and self.analysis.source_sha256 == HOSHIMEMO_SCENE_HOOK_ABI.clean_source_sha256):
            # The lookout calls the EF_e08_B routine with (1, nil, 1).
            # Hide its sprite only. The paired scene restores the full
            # primitive table before the original callbacks resume.
            for lo, hi in ((0x9B0E4, 0x9B0EE), (0x98B95, 0x98CBB)):
                if self.source.original_bytes[lo:hi] != self.analysis.original_bytes[lo:hi]:
                    raise ValueError('当前脚本的展望台光影调用与原作不同。')
            draw, arity = self.thread_handoff.table['PrimSetDraw']
            if arity != 2:
                raise ValueError('展望台光影的显示操作未配对。')
            start = len(output)
            # Hoshi's draw flag is an integer: its original hide calls use
            # push_i8 0; nil is a distinct VM value.
            output.extend(_arguments([493, 0]) + _syscall(draw))
            self.lookout_light_range = [start, len(output)]
        if self.slot8_clear:
            start = len(output)
            output.extend(self.slot8_clear)
            self.slot8_range = [start, len(output)]

    def bind_camera(self, camera):
        from .native_scene_dialogue_guard import NativeSceneDialogueGuard
        if self.output is None or self.guard is not None:
            raise ValueError("普通场景的台词保护不能重复绑定。")
        self.guard = NativeSceneDialogueGuard(self.context, primitives=self.primitives,
            graphs=self.graphs, thread_slots=self.thread_slots, camera=camera)

    def bind_retained_scene(self, portraits):
        if self.guard is None or self.dialogue is not None:
            raise ValueError("普通场景的台词线程必须先绑定，再接入一次。")
        if portraits is not None:
            if portraits.loader.catalog is not self.catalog:
                raise ValueError("普通场景的角色槽与原剧情资源快照不一致。")
            self.dialogue = portraits.dialogue
        else:
            # The original story may already have a portrait on stage. With no
            # authored actors there is no NativePortraitScene to clear it. Use
            # the same catalogued entry calls after saving the original state.
            if self.ed_entry_clear:
                start = len(self.output)
                self.output.extend(self.ed_entry_clear)
                self.ed_entry_clear_range = [start, len(self.output)]
            family = self.target.discovery['profile_seed']['native_symbols']['portrait_lifecycle_family']
            self.dialogue = NativePortraitDialogue(self.context, family, self.output, cg_guard=self.guard)

    def cleanup_owned_threads(self, *, reason):
        cleanup = self.thread_slots.cleanup()
        before = len(self.output)
        self.output.extend(cleanup)
        if cleanup:
            self.thread_cleanups.append(dict(reason=reason, byte_range=[before, len(self.output)],
                owned_slots=sorted(self.thread_slots.owned_slots), global_zero_exit_emitted=False))

    def finish(self):
        self.output.extend(self.snapshot['restore'])
        self.check_unchanged()

    def prepare_threaded_scene_image(self, payload, anchor, *, _defer_preserved_source_cycles=False,
                                     voice_replay=None):
        self.check_unchanged()
        image, report = NativeCGSceneThreadImage(self.thread_handoff, self.thread_slots,
            snapshot_storage=self.snapshot_storage, original_graph_journal=self.original_graph_journal).assemble(
            payload, anchor, cleanup_sites=self.thread_cleanups,
            _defer_preserved_source_cycles=_defer_preserved_source_cycles, voice_replay=voice_replay)
        self.thread_image_report = deepcopy(report)
        return image, report

    def build_bridge(self, payload, thread_image, *, checkpoint_test=False):
        from .native_cg_state_bridge import build_state_bridge, link_state_bridge
        from .gui_audio_checkpoint import bridge_options
        checkpoint_options = bridge_options(checkpoint_test)
        self.check_unchanged()
        bridge = build_state_bridge((self.target.root / self.target.executable).read_bytes(),
            self.native_groups.report(), self.motion_binding.report(),
            thread_image['native_vm_syscall_catalogue'],
            original_volatile_globals=self.analysis.header.volatile_globals,
            audio_resume=getattr(self,'native_audio_resume',None), **checkpoint_options)
        image, report = link_state_bridge(payload, thread_image, bridge, encoding=self.source.encoding)
        self.check_unchanged()
        return image, dict(executable=bridge.executable, report=report)

    def check_unchanged(self):
        self.target.check_unchanged()
        self.thread_handoff.validate()
        self.thread_slots.validate()
        self.original_graph_journal.validate()
        self.layers.validate()
        self.motion_binding.validate(self.channels, self.primitives)
        self.background_state.validate_snapshot_source(self.source)

    def report(self):
        return dict(schema=SCHEMA, cg_loading_required=False, cg_events_added=False,
            actorless_ed_portrait_clear_range=self.ed_entry_clear_range,
            lookout_light_hide_range=self.lookout_light_range,
            inherited_slot8_clear_range=self.slot8_range, inherited_slot8_buffers=self.slot8_buffers,
            inherited_slot8_immediate_apply_used=self.slot8_immediate_apply_used,
            ed_slot8_clear_range=self.slot8_range if self.has_image_ed else None,
            ed_slot8_buffers=self.slot8_buffers if self.has_image_ed else [],
            owned_primitives=list(self.primitives), resource_graphs=list(self.graphs),
            original_resource_journal=self.original_graph_journal.report(),
            original_scene_globals=deepcopy(self.snapshot['report']),
            owned_dialogue_guard=self.guard.report() if self.guard else None,
            authored_thread_cleanup_sites=deepcopy(self.thread_cleanups),
            native_thread_image=deepcopy(self.thread_image_report),
            target_native_animation_binding=self.motion_binding.report(),
            paired_executable_required=True, original_game_modified=False,
            runtime_verified=False, scene_export_connected=False)

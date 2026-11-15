"""Own authored particle slots and rebuild the old cached preset on return."""
import struct
from copy import deepcopy

from .gui_particle import event_values
from .hoshimemo_scene_hook import _push_global
from .native_particles import NativeParticles
from .portrait_emitter import _encode_push


class NativeSceneParticles:
    def __init__(self, target, output, owner):
        if owner is None or owner.target is not target or owner.snapshot_storage is None:
            raise ValueError('粒子需要当前目标的原生场景状态接口。')
        self.target, self.output = target, output
        self.binding = NativeParticles(target)
        self.current, self.operations = None, []
        self.snapshot = owner.snapshot_storage.reserve(
            self.binding.closure.compile_snapshot(target.context.document), 'scene_particles')
        report = self.snapshot['report']
        self.saved_preset = report['private_global_ids'][report['global_ids'].index(self.binding.binding['cache'])]
        output.extend(self.snapshot['snapshot'])
        self.clear()

    def state(self):
        return deepcopy(self.current)

    def restore_compiler_state(self, value):
        self.current = deepcopy(value)

    def reassert(self):
        if self.current is None:
            self.clear()
        else:
            self.output.extend(self.binding.code('start', self.current))

    def clear(self):
        # Runtime-selected end branches can differ: always emit both stops.
        self.output.extend(self.binding.code('stop'))
        for primitive in self.binding.binding['primitives']:
            self.output.extend(self.binding.syscall('PrimSetNull', (primitive,)))
            self.output.extend(self.binding.syscall('GraphLoad', (primitive, None)))
        self.current = None

    def emit(self, event):
        value = event_values({k:v for k,v in event.items() if k != 'kind'})
        if value['target_id'] != self.target.context.target_id:
            raise ValueError('粒子预设属于其他输出游戏版本，请重新选择。')
        if value['op'] == 'stop':
            self.clear()
        else:
            if value['preset'] not in {p['id'] for p in self.binding.presets}:
                raise ValueError('粒子预设未识别或所需素材缺失。')
            self.output.extend(self.binding.code('start', value['preset']))
            self.current = value['preset']
        self.operations.append(value)

    def finish(self):
        self.clear()
        # Nil means stopped. Recreate the native cached preset, as opposed to
        # claiming a snapshot of per-particle positions or the running flag.
        self.output.extend(_push_global(self.saved_preset) + b'\x08\x23')
        at = len(self.output)
        self.output.extend(b'\x07\0\0\0\0')
        self.output.extend(_push_global(self.saved_preset) + _encode_push(0, self.binding.source.encoding)
            + b'\x02' + struct.pack('<I', self.binding.binding['start']))
        struct.pack_into('<I', self.output, at+1, len(self.binding.source.original_bytes)+len(self.output))
        self.output.extend(self.snapshot['restore'])
        self.binding.check_unchanged()

    def report(self):
        return dict(self.binding.report(), operations=deepcopy(self.operations),
            branch_state_includes_particles=True, cleared_at_scene_boundary=True,
            native_menu_return_rebuilds_selected_preset=True,
            original_particle_positions_restored=False, original_particle_running_flag_captured=False,
            snapshot=self.snapshot['report'])

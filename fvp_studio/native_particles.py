"""Discover the target's own two-slot particle presets without reading textures.

Calls are bound to this HCB, never addresses from another release. Returning
to the story rebuilds its cached preset; individual positions/running flags
are not captured by this adapter.
"""
from copy import deepcopy
from pathlib import PurePosixPath
import struct

from .bin_archive import archive_entry_names_file
from .gui_runtime import fingerprint
from .native_call_flow import NativeFunctionFlow
from .native_portrait_acceptance import _function_spans
from .native_script_state import NativeScriptStateClosure
from .native_read_session import memoized_native_read
from .portrait_emitter import _encode_push


SCHEMA = "fvp-native-particles/1"


def _constant(value):
    if value.get('kind') == 'literal':
        return value['value']
    op = value.get('kind')
    args = [_constant(v) for v in value.get('operands', ())]
    if len(args) == 2 and all(type(v) is int for v in args) and op in {'add', 'sub', 'mul'}:
        result = {'add': lambda: args[0]+args[1], 'sub': lambda: args[0]-args[1],
                  'mul': lambda: args[0]*args[1]}[op]()
        if -(2**31) <= result < 2**31:
            return result
    raise ValueError('粒子预设仍含未确定的运行参数。')


def _trace(flow, address, arguments):
    result = flow.trace(address, literal_arguments=arguments, max_instructions=8192)
    if result['status'] != 'proven_static_argument_flow':
        raise ValueError('粒子调用参数尚不能完整确定。')
    return result


def _discover(document, *, functions=None):
    if functions is None:
        functions = _function_spans(document)
    spans = {s.start: s for s in functions}
    configs = [s for s in spans.values() if s.args == 1 and s.locals == 0
               and 'Snow' in s.syscalls and 'PrimSetSnow' in s.syscalls
               and set(s.syscalls) <= {'Snow', 'PrimSetSnow', 'PrimSetNull', 'GraphLoad'}]
    if len(configs) != 1:
        raise ValueError('此版本尚未识别到唯一的原作粒子预设。')
    config = configs[0]
    starts = [s for s in spans.values() if s.args == 2 and s.locals == 0
              and s.calls == (config.start,) and s.syscalls == ('SnowStart', 'SnowStart')]
    if len(starts) != 1 or len(config.instructions) > 8192:
        raise ValueError('此版本的粒子开启入口尚未接通。')
    start, flow = starts[0], NativeFunctionFlow(document)
    start_trace = _trace(flow, start.start, {0: 0, 1: 0})
    calls = start_trace['calls']
    if (len(calls) != 3 or calls[0].get('address') != config.start
            or [_constant(v) for v in calls[0]['arguments']] != [0]
            or [(c.get('name'), [_constant(v) for v in c['arguments']]) for c in calls[1:]]
               != [('SnowStart', [0, 0]), ('SnowStart', [1, 0])]
            or start_trace['global_writes']):
        raise ValueError('原作粒子开启入口不符合双槽调用约定。')
    body = config.instructions
    if [i.mnemonic for i in body[:3]] != ['init_stack', 'push_nil', 'call']:
        raise ValueError('原作粒子切换没有独立的清理入口。')
    stop = spans.get(body[2].operands['target'])
    if not stop or stop.args != 1 or stop.calls or stop.syscalls != ('SnowStop', 'SnowStop'):
        raise ValueError('原作粒子关闭入口尚未接通。')
    stopped = _trace(flow, stop.start, {0: 0})
    if ([(c.get('name'), [_constant(v) for v in c['arguments']]) for c in stopped['calls']]
            != [('SnowStop', [0, None]), ('SnowStop', [1, None])]
            or len(stopped['global_writes']) != 1
            or _constant(stopped['global_writes'][0]['value']) is not None):
        raise ValueError('原作粒子关闭与预设缓存的关系尚未确定。')
    cache = stopped['global_writes'][0]['slot']
    ids = sorted({body[i+1].operands['value'] for i in range(len(body)-3)
        if body[i].mnemonic == 'push_stack' and body[i].operands['value'] == -2
        and body[i+1].mnemonic in {'push_i8', 'push_i16', 'push_i32'}
        and body[i+2].mnemonic == 'set_e' and body[i+3].mnemonic == 'jz'})
    if not 1 <= len(ids) <= 128:
        raise ValueError('原作粒子预设列表为空或超出范围。')
    presets, primitives = [], None
    for preset in ids:
        trace = _trace(flow, config.start, {0: preset})
        if (len(trace['global_writes']) != 1 or trace['global_writes'][0]['slot'] != cache
                or _constant(trace['global_writes'][0]['value']) != preset):
            raise ValueError('粒子预设没有独立的原作缓存。')
        snow = [[_constant(v) for v in c['arguments']] for c in trace['calls'] if c.get('name') == 'Snow']
        if not snow:
            continue  # Some native IDs are deliberately empty/disabled presets.
        if len(snow) != 2 or any(len(row) != 18 for row in snow) or [row[0] for row in snow] != [0, 1]:
            raise ValueError('粒子预设的槽位与参数尚未确定。')
        bind = [[_constant(v) for v in c['arguments']] for c in trace['calls'] if c.get('name') == 'PrimSetSnow']
        if len(bind) != 2 or any(len(row) != 4 for row in bind):
            raise ValueError('粒子预设的图层与槽位绑定不完整。')
        own = [row[0] for row in bind]
        if (len(set(own)) != 2 or any(type(v) is not int or not 0 <= v < 4096 for v in own)
                or primitives is not None and own != primitives or any(row[3] not in own for row in snow)):
            raise ValueError('粒子预设没有共用的独立图层。')
        primitives = own
        loaded = {}
        for c in trace['calls']:
            if c.get('name') == 'GraphLoad':
                graph, resource = [_constant(v) for v in c['arguments']]
                if graph not in own:
                    raise ValueError('粒子预设会改写其他画面素材。')
                if resource is not None:
                    path = PurePosixPath(resource)
                    if len(path.parts) != 2 or any(x in ('', '.', '..') for x in path.parts):
                        raise ValueError('粒子素材不是原作归档内的直接资源。')
                    loaded[graph] = dict(archive=path.parts[0]+'.bin', resource=path.parts[1])
        if set(loaded) != set(own):
            raise ValueError('粒子预设缺少图层素材。')
        if bind != [[own[0], 0, 0, 0], [own[1], 1, 0, 0]]:
            raise ValueError('粒子预设的图层与槽位绑定不一致。')
        assets = [loaded[p] for p in own]
        label = ' / '.join(dict.fromkeys(a['resource'] for a in assets)) + f' · {preset}'
        presets.append(dict(id=preset, label=label, assets=assets, slots=snow))
    return dict(config=config.start, start=start.start, stop=stop.start, cache=cache,
                primitives=primitives, presets=presets)


class NativeParticles:
    def __init__(self, target):
        self.target, self.context = target, target.context
        self.source = self.context.document
        self.binding = deepcopy(memoized_native_read(self.context.analysis_document,
            ('particle_presets', SCHEMA), lambda: _discover(self.context.analysis_document)))
        roots = [self.binding[k] for k in ('config', 'start', 'stop')]
        self.closure = NativeScriptStateClosure(self.source, self.context.analysis_document,
            roots, runtime_context=self.context, max_functions=64, max_instructions=32768)
        self.stamps, names, self.presets = {}, {}, []
        for row in self.binding['presets']:
            valid = True
            for asset in row['assets']:
                archive = asset['archive']
                if archive not in names:
                    matches = [p for p in target.root.iterdir() if p.name.casefold() == archive.casefold() and p.is_file()]
                    if len(matches) != 1:
                        names[archive] = set()
                    else:
                        path = matches[0]
                        before = fingerprint(path)
                        names[archive] = set(archive_entry_names_file(path))
                        if fingerprint(path) != before:
                            raise ValueError('粒子素材目录在读取时发生变化。')
                        self.stamps[path] = before
                valid &= asset['resource'] in names[archive]
            if valid:
                self.presets.append(row)
        if not self.presets:
            raise ValueError('原作粒子预设所需的素材没有找到。')

    def code(self, operation, preset=None):
        values = (preset, 0) if operation == 'start' else (0,)
        return b''.join(_encode_push(v, self.source.encoding) for v in values) + b'\x02' + struct.pack('<I', self.binding[operation])

    def syscall(self, name, values):
        candidates = [i for i, s in enumerate(self.source.header.syscalls) if s.name == name and s.args == len(values)]
        if len(candidates) != 1:
            raise ValueError('粒子图层清理接口不唯一。')
        return b''.join(_encode_push(v, self.source.encoding) for v in values) + b'\x03' + struct.pack('<H', candidates[0])

    def check_unchanged(self):
        self.target.check_unchanged()
        if any(fingerprint(p) != stamp for p, stamp in self.stamps.items()):
            raise ValueError('粒子素材在生成期间发生变化。')

    def report(self):
        return dict(schema=SCHEMA, supported=True, target_id=self.context.target_id,
            operations=['start', 'stop'], maximum_active_presets=1, duration_ms=0,
            presets=[{k: deepcopy(v) for k, v in p.items() if k != 'slots'} for p in self.presets],
            native_addresses={k:self.binding[k] for k in ('config', 'start', 'stop')},
            native_preference_respected=True, original_preset_rebuild=True,
            exact_particle_state_restore=False, new_test_copy_only=True, runtime_verified=False)

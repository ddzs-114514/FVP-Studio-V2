"""Convert native keyframes and compile edited paths without changing other call sites."""
from dataclasses import dataclass
from struct import pack, unpack_from

from .hcb import _OPERAND_FORMATS, _read_operand
from .original_portrait_actions import _call, _push, _syscall
from .original_scene_transaction import Fragment


@dataclass(frozen=True)
class MotionProfile:
    presets: dict
    entry: int
    actor_count: int
    planes: tuple
    offsets: tuple
    speed_block: tuple
    wait_block: tuple
    chain: tuple
    move_wrapper: int | None = None

    def segments(self, args, scale):
        if (len(args) < 3 or type(args[1]) != int or args[1] not in self.presets
                or any(v is not None for v in args[3:]) or min(scale) <= 0):
            return None
        _, default, offsets = self.presets[args[1]]
        ms = default if args[2] is None else args[2]
        if type(ms) != int or ms <= 0:
            return None
        return [dict(dx=0, dy=(end-start)*scale[1], dur=ms, curve=3)
                for start, end in zip((0,) + offsets, offsets)]


def _copy_code(source, start, end, address, routes, *, call_index=None):
    """Rebase local branches. Route only this actor's call in the shared thread."""
    code = bytearray(source[start:end])
    pos = start
    index = 0
    while pos < end:
        op = source[pos]
        if op == 14:
            raise ValueError('移动函数出现了额外字符串。')
        endpos = pos + 1
        if op in _OPERAND_FORMATS:
            _, endpos = _read_operand(source, endpos, _OPERAND_FORMATS[op], end)
        if op in (2, 6, 7, 10):
            target = unpack_from('<I', source, pos+1)[0]
            if op in (6, 7):
                if not start <= target <= end:
                    raise ValueError('移动函数跳出了原作区间。')
                code[pos-start+1:pos-start+5] = pack('<I', address + target - start)
            elif target in routes:
                index += 1
                if call_index is None or index == call_index:
                    code[pos-start+1:pos-start+5] = pack('<I', routes[target])
        pos = endpos
    if routes and index < (call_index or 1):
        raise ValueError('未找到原作移动函数的调用位置。')
    return code


def _stack(slot):
    return pack('<Bb', 16, slot)


def _path_code(source, address, segments, scale, profile):
    out = Fragment(address)
    out.add(bytes((1, -profile.planes[0]-1, 1)))
    x = y = 0
    for i, seg in enumerate(segments):
        x += seg['dx']
        y += seg['dy']
        dx, dy = round(x/scale[0]), round(y/scale[1])
        if seg['curve'] not in (2, 3) or not 0 < seg['dur'] <= 60000:
            raise ValueError('分段移动的时长或缓动无效。')
        out.add(_push(seg['dur']) + b'\x16\x00')
        out.add(_copy_code(source, *profile.speed_block, address + len(out.data), {}))
        for j, plane in enumerate(profile.planes):
            if j:
                out.add(_stack(plane) + b'\x08\x23')
                out.branch(7, ('wait', i))
            for offset in profile.offsets:
                out.add(_stack(plane) + _push(offset) + b'\x1a\x08\x08')
                out.add(_stack(plane+1) + _push(dx) + b'\x1a')
                out.add(_stack(plane+2) + _push(dy) + b'\x1a')
                out.add(_stack(0) + _push(seg['curve']) + b'\x08')
                if profile.move_wrapper:
                    out.add(b'\x08\x08' + _call(profile.move_wrapper))
                else:
                    out.add(_syscall(48))
        out.label(('wait', i))
        out.add(_copy_code(source, *profile.wait_block, address + len(out.data), {}))
    if not segments or abs(x) > .01 or abs(y) > .01:
        raise ValueError('原作往返动作需要回到起点，请调整最后一段位移。')
    out.add(b'\x04')
    return out.finish()


def write_paths(payload, edits, profile):
    result = bytearray(payload)
    for call, segments, scale in edits:
        actor, preset = call['literal_arguments'][:2]
        site = call['offset']
        if not 1 <= actor <= profile.actor_count or payload[site:site+5] != _call(profile.entry):
            raise ValueError('无法定位原作角色的移动调用。')
        # A path identical to an existing native preset needs only its selector.
        args = call['literal_arguments']
        if not call.get('dynamicArguments') and all(v is None for v in args[2:]):
            encoded = b''.join(_push(v) for v in args)
            match = next((key for key in profile.presets
                          if profile.segments([actor, key, *args[2:]], scale) == segments), None)
            if (match is not None and len(_push(match)) == len(_push(preset))
                    and result[site-len(encoded):site] == encoded):
                start = site - len(encoded) + len(_push(actor))
                result[start:start+len(_push(match))] = _push(match)
                continue
        address = len(result)
        result.extend(_path_code(payload, address, segments, scale, profile))
        # Clone only this call's chain. Patch the dispatcher for just this actor.
        callee = profile.presets[preset][0]
        for start, end, per_actor in profile.chain:
            target = len(result)
            result.extend(_copy_code(payload, start, end, target, {callee: address},
                                     call_index=actor if per_actor else None))
            address, callee = target, start
        result[site:site+5] = _call(address)
    return bytes(result)

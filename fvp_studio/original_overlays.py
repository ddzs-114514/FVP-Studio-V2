"""Discover original light and illustration planes from HCB bodies, independent of call addresses."""
import re
from copy import deepcopy
from functools import lru_cache


def _lit(i):
    return i.operands['value'] if i.mnemonic.startswith('push_i') else None


def _slot(i, n):
    return i.mnemonic == 'push_stack' and i.operands['value'] == n


def _default(ins, slot):
    for a, b, c, d, e, f in zip(ins, ins[1:], ins[2:], ins[3:], ins[4:], ins[5:]):
        if (_slot(a, slot) and b.mnemonic == 'push_nil' and c.mnemonic == 'set_e'
                and d.mnemonic == 'jz' and f.mnemonic == 'pop_stack' and f.operands['value'] == slot):
            return _lit(e)


def _branches(ins, slot):
    """Only straight literal selector arms. Never follow computed jumps."""
    offsets = {op.offset: i for i, op in enumerate(ins)}
    for i, op in enumerate(ins[:-4]):
        if not _slot(op, slot) or _lit(ins[i+1]) is None:
            continue
        value, j = _lit(ins[i+1]), i+2
        if ins[j].mnemonic == 'neg':
            value, j = -value, j+1
        if ins[j].mnemonic == 'set_e' and ins[j+1].mnemonic == 'jz':
            end = offsets.get(ins[j+1].operands['target'], 0)
            if end > j+2 and ins[end-1].mnemonic == 'jmp':
                yield value, ins[j+2:end-1]


def _light(ins, functions, syscall):
    variants, pulses, additive = {}, {}, set()
    for value, arm in _branches(ins, -5):
        if len(arm) >= 7 and arm[1].mnemonic == 'push_string' and arm[1].text.startswith('EF_'):
            if arm[4].mnemonic == 'call' and arm[6].mnemonic == 'pop_stack' and arm[6].operands['value'] == -2:
                variants[value] = (_lit(arm[0]), arm[1].text, _lit(arm[5]))
        elif len(arm) == 3 and syscall(arm[-1]) == 'ThreadStart':
            pulses[value] = _lit(arm[1])
        elif len(arm) == 3 and syscall(arm[-1]) == 'PrimSetBlend' and _lit(arm[1]) == 1:
            additive.add((_lit(arm[0]), value))
    default = _default(ins, -5)
    if default not in variants or default not in pulses or _default(ins, -4) != 1:
        return
    recipes = {}
    for mode, (plane, name, alpha) in variants.items():
        thread = functions.get(pulses.get(mode, pulses[default]))
        if not thread or not alpha or plane is None:
            continue
        body = thread.instructions
        steps = [(_lit(body[i-8]), _lit(body[i-5])) for i, op in enumerate(body)
                 if i >= 10 and op.mnemonic == 'call' and _lit(body[i-10]) == plane
                 and _lit(body[i-8]) == _lit(body[i-6])
                 and op.operands['target'] in functions and any(syscall(s) == 'MotionMoveS2' for s in functions[op.operands['target']].instructions)]
        if len(steps) == 2 and steps[1][0] == 1000 and steps[0][1] == steps[1][1] and all(steps[0]):
            recipes[mode] = dict(effect='lightPlane', op='start', images=[name], alpha=alpha,
                                 additive=(plane, mode) in additive, zoom=steps[0][0], halfMs=steps[0][1])
    if default in recipes:
        return default, recipes, False


def _ops(ins, functions, syscall, helper):
    # Collect literal arguments with their own instruction offsets for scoped edits.
    stack = []
    for op in ins:
        m = op.mnemonic
        if m.startswith('push_i') or m in ('push_true', 'push_nil', 'push_string'):
            v = op.text if m == 'push_string' else True if m == 'push_true' else _lit(op)
            stack.append((v, op.offset))
        elif m == 'neg' and stack and type(stack[-1][0]) is int:
            stack[-1] = (-stack[-1][0], stack[-1][1])
        elif m == 'div' and len(stack) >= 2 and stack[-1][0] == 2 and type(stack[-2][0]) is int:
            stack.pop()
            stack[-1] = (stack[-1][0] // 2, None)
        else:
            if m == 'call':
                target = op.operands['target']
                fn = functions.get(target)
                if fn and len(stack) == fn.instructions[0].operands.get('args'):
                    yield helper(target), stack
                else:
                    yield 'unknown', []
            elif m == 'syscall':
                yield syscall(op), stack
            elif m not in ('pop_global', 'ret', 'jmp', 'jz', 'init_stack'):
                yield 'unknown', []
            stack = []


def _clip(arm, decode, functions):
    layers, outgoing = {}, {}
    clocks, threads, extra = {}, [], set()
    children = []
    cleared = False
    duration = 0
    cursor = 0
    for kind, stack in decode(arm):
        v = [arg[0] for arg in stack]
        if kind == 'load' and len(v) == 4 and isinstance(v[1], str) and re.fullmatch(r'(?:sd_|cut_)[a-zA-Z0-9_]+', v[1]):
            layers[v[0]] = dict(name=v[1], plane=v[0], alpha=255, additive=False, intro=[], loop=[])
        elif kind in ('PrimSetAlpha', 'PrimSetBlend') and len(v) == 2 and v[0] in layers:
            if kind == 'PrimSetAlpha':
                layers[v[0]]['alpha'] = v[1]
            else:
                layers[v[0]]['additive'] = v[1] == 1
        elif kind == 'ThreadStart' and len(v) == 2:
            threads.append((v[1], cursor))
        elif kind == 'ThreadWait' and v and type(v[0]) is int and v[0] > 0 and stack[0][1] is not None:
            clocks[stack[0][1]] = v[0]
            cursor += v[0]
            duration = max(cursor, duration)
        elif kind in ('MotionAlpha', 'MotionMove'):
            alpha = kind == 'MotionAlpha'
            ms = v[3 if alpha else 5]
            if type(ms) != int or ms <= 0:
                return
            clocks[stack[3 if alpha else 5][1]] = ms
            duration = max(duration, cursor+ms)
            if v[0] in layers:
                layers[v[0]]['intro'].extend(_segments(kind, cursor, v))
            elif type(v[0]) is int:
                prev = outgoing.setdefault(v[0], dict(plane=v[0], intro=[], loop=[]))
                prev['intro'].extend(_segments(kind, cursor, v))
            else:
                extra.add('旧图层运动')
            if v[4 if alpha else 8] == 1:
                cursor += ms
        elif kind == 'clear':
            cleared = True
        elif kind in ('se', 'systemSe', 'exit') and v and type(v[0]) is int and all(a is None for a in v[1:]):
            children.append([kind, v[0]])
        elif kind == 'shake' and len(v) == 7 and all(x is None for x in v):
            children.append(['shake', v])
        elif kind == 'wipe' and len(v) == 9 and all(type(x) is int for x in v[:2]) and not any(x is not None for x in v[2:]):
            children.append(['wipe', v[:2]])
            duration = max(duration, v[1])
        elif kind == 'commit' and not any(a is not None for a in v):
            children.append(['commit', None])
        elif kind not in ('PrimSetOP', 'ThreadExit', 'release', 'message'):
            extra.add(kind)
    if not layers:
        if not cleared and not clocks:
            return
        return dict(op='stop', effect='illustration'), duration, clocks, extra, children
    for addr, start in threads:
        thread = functions.get(addr)
        if not thread:
            return
        elapsed = 0
        active = set()
        for kind, stack in decode(thread.instructions):
            v = [a[0] for a in stack]
            if kind == 'ThreadWait' and v and type(v[0]) is int:
                elapsed += v[0]
            elif kind in ('MotionAlpha', 'MotionMove'):
                ms = v[3 if kind == 'MotionAlpha' else 5]
                if type(ms) != int or ms <= 0:
                    return
                if type(v[0]) is int:
                    active.add(v[0])
                    layer = layers.get(v[0])
                    if layer is None:
                        layer = outgoing.setdefault(v[0], dict(plane=v[0], intro=[], loop=[]))
                    layer['loop'].extend(_segments(kind, elapsed, v))
                else:
                    extra.add('图层循环')
                # A wait on a different plane still delays this thread.
                if v[4 if kind == 'MotionAlpha' else 8] == 1:
                    elapsed += ms
            elif kind != 'ThreadNext':
                extra.add('图层循环')
        for plane in active:
            if elapsed <= 0 or not any(i.mnemonic == 'jmp' and i.operands['target'] < i.offset for i in thread.instructions):
                return
            (layers.get(plane) or outgoing[plane]).update(period=elapsed, delay=start)
    ordered = [layers[i] for i in sorted(layers)]
    return dict(effect='illustration', op='start', images=[l['name'] for l in ordered],
                layers=ordered, introMs=duration, outgoing=list(outgoing.values())), duration, clocks, extra, children


def _segments(kind, t, v):
    if kind == 'MotionAlpha':
        return [['alpha', t, v[3], v[1], v[2]]]
    return [[axis, t, v[5], v[i], v[i+2]] for i, axis in ((1, 'x'), (2, 'y')) if v[i+2] is not None]


def discover_overlays(functions, doc, *, nested=None):
    by = {f.start: f for f in functions}
    def syscall(op):
        return doc.syscall_names.get(op.operands['id']) if op.mnemonic == 'syscall' else None

    @lru_cache(None)
    def names(addr):
        return {syscall(i) for i in by[addr].instructions if i.mnemonic == 'syscall'} if addr in by else set()

    @lru_cache(None)
    def helper(addr):
        if nested and addr in nested:
            return nested[addr]
        fn = by[addr]
        ops = names(addr)
        count = fn.instructions[0].operands.get('args')
        if 'MotionAlpha' in ops and count in (7, 8):
            return 'MotionAlpha'
        for name, arity in (('MotionMove', 10), ('ThreadWait', 2), ('ThreadNext', 0)):
            if name in ops and count == arity:
                return name
        if count == 1 and {'MotionMoveStop', 'MotionMoveS2Stop'} <= ops:
            return 'clear'
        if count == 2 and 'PrimSetDraw' in ops:
            return 'release'
        if count == 4 and 'InputGetState' in ops and len(fn.instructions) < 25:
            return 'message'
        if count == 4:
            children = {s for i in fn.instructions if i.mnemonic == 'call' for s in names(i.operands['target'])}
            if {'GraphLoad', 'PrimSetSprt'} <= children:
                return 'load'
        if any(i.text == 'se/' for i in fn.instructions):
            return '音效'
        return '附带调用'

    def decode(arm):
        return _ops(arm, by, syscall, helper)

    lights, clips = {}, {}
    for f in functions:
        ins = f.instructions
        if not ins or not 30 <= len(ins) <= 1800:
            continue
        argc = ins[0].operands.get('args')
        if argc == 6 and {'PrimSetBlend', 'PrimSetOP', 'ThreadStart', 'ThreadExit'} <= names(f.start):
            spec = _light(ins, by, syscall)
            if spec:
                lights[f.start] = spec
        if argc not in (1, 2) or 'PrimSetAlpha' not in names(f.start) or not any(
                i.mnemonic == 'push_string' and i.text.startswith(('cut_', 'sd_')) for i in ins):
            continue
        arms = dict(_branches(ins, -argc-1))
        if not any(i.mnemonic == 'call' and i.operands['target'] in by
                   and helper(i.operands['target']) == 'clear' for i in ins):
            continue
        for mode, arm in arms.items():
            if any(i.mnemonic in ('jmp', 'jz', 'ret') for i in arm):
                continue
            clip = _clip(arm, decode, by)
            if clip:
                effect, ms, timers, extra, children = clip
                data = dict(params=effect, ms=ms, extra=sorted(extra), children=children)
                # The selected straight-line block may be copied for this call only.
                if timers and mode >= 0:
                    data['block'] = [arm[0].offset, arm[-1].offset+len(arm[-1].raw),
                                     [[pos, value] for pos, value in timers.items()]]
                clips[f.start, mode] = data
        # Cut-ins sometimes use an unconditional cleanup as the -1 arm.
        if (argc == 2 and (f.start, -1) in clips and _lit(ins[-6]) == 0 and ins[-5].mnemonic == 'call'
                and ins[-5].operands['target'] in by and helper(ins[-5].operands['target']) == 'clear'
                and syscall(ins[-3]) == 'ThreadExit'):
            clips[f.start, -2] = dict(params=dict(effect='illustration', op='stop'), ms=0, extra=[])
        if argc == 1 and (f.start, 1) in clips and len(ins) > 4 and ins[-4].mnemonic == 'push_nil' and (
                ins[-3].mnemonic == 'call' and ins[-3].operands['target'] in by and helper(ins[-3].operands['target']) == 'clear'):
            clips[f.start, -1] = dict(params=dict(effect='illustration', op='stop'), ms=0, extra=[])

    if lights:
        for f in functions:
            ins = f.instructions
            if not ins or len(ins) != 28 or ins[0].operands.get('args') != 6:
                continue
            targets = [i.operands['target'] for i in ins if i.mnemonic == 'call']
            if (len(targets) == 2 and targets[0] == targets[1] and targets[0] in lights
                    and all(_slot(ins[i+11], i-7) for i in range(4)) and _lit(ins[15]) == 0
                    and _lit(ins[19]) == 0 and all(i.mnemonic == 'push_nil' for i in ins[20:25])):
                default = _default(ins, -5)
                recipes = lights[targets[0]][1]
                if default in recipes:
                    lights[f.start] = default, recipes, True

    def annotate(call):
        if call.get('dynamicArguments'):
            return
        args, target = call['literal_arguments'], call['target']
        if target in lights and len(args) == 6 and (args[2] is None or type(args[2]) is int):
            default, recipes, wrapper = lights[target]
            if args[0] == 0:
                call['overlay'] = dict(params=dict(effect='lightPlane', op='stop'),
                                       ms=1 if wrapper else args[3] or 1, editable=not wrapper)
            elif args[0] == 1 and args[1] in (None, 0, 1) and (args[3] is None or type(args[3]) is int and 1 <= args[3] <= 6000):
                recipe = recipes.get(default if args[2] is None else args[2])
                if recipe:
                    call['overlay'] = dict(params=dict(recipe, pulse=args[1] != 0), ms=args[3] or 1, editable=True)
        elif (args and type(args[0]) is int and (target, args[0]) in clips
              and len(args) == by[target].instructions[0].operands['args'] and all(a is None for a in args[1:])):
            call['overlay'] = deepcopy(clips[target, args[0]])
    return annotate


def retime(payload, edits, rows):
    """Keep other uses of a shared function unchanged, including original control flow."""
    from .original_portrait_actions import _call, _push
    calls = {c['offset']: c for row in rows for c in row['functions']['source_ref']['calls']
             if c['offset'] in edits}
    result = bytearray(payload)
    for offset, ms in edits.items():
        call = calls.get(offset)
        spec = call.get('overlay') if call else None
        if not spec or not spec.get('block') or not spec['ms'] or not 1 <= ms <= 6000:
            raise ValueError('此插图的原作时长无法单独修改。')
        target = call['target']
        if result[offset:offset+5] != _call(target):
            raise ValueError('此插图与另一处脚本编辑重叠。')
        begin, end, timers = spec['block']
        result[offset:offset+5] = _call(len(result))
        result.extend(payload[target:target+3])
        for pos, value in sorted(timers):
            size = {10: 5, 11: 3, 12: 2}.get(payload[pos])
            if not size or not begin <= pos < end:
                raise ValueError('插图时长并非常量。')
            result.extend(payload[begin:pos])
            result.extend(_push(max(1, round(value * ms / spec['ms']))))
            begin = pos + size
        result.extend(payload[begin:end])
        result.append(4)
    return bytes(result)

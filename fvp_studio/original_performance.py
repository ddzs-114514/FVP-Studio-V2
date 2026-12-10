"""Game-independent decoding of FVP dispatcher tables and source spans."""


def shake_targets(by_start):
    """Identify a shake dispatcher from its argument handoff and motion loop, not its address."""
    found = set()
    for f in by_start.values():
        if f.args != 7 or not f.calls or f.calls[0] != f.end or f.end not in by_start:
            continue
        a = f.instructions
        b = by_start[f.end].instructions
        if len(a) < 16 or len(b) < 60:
            continue
        if not all(a[1+2*i].mnemonic == 'push_stack' and a[1+2*i].operands['value'] == i-8
                   and a[2+2*i].mnemonic == 'pop_global' and b[1+2*i].mnemonic == 'push_global'
                   and a[2+2*i].operands['value'] == b[1+2*i].operands['value']
                   and b[2+2*i].mnemonic == 'pop_stack' and b[2+2*i].operands['value'] == i+6
                   for i in range(7)):
            continue
        numbers = [i.operands['value'] for i in b if i.mnemonic in ('push_i8', 'push_i16')]
        if numbers[:8] != [0, 1, 4, 1, 0, 1, 1, 20] or not all(numbers.count(n) >= 4 for n in (32,64,96,164)):
            continue
        # Inclusive repetition count and four signed amplitudes decaying by 3/4.
        decay = {b[i+1].operands['value'] for i in range(3, len(b)-1)
                 if b[i].mnemonic == 'div' and b[i-1].operands.get('value') == 4
                 and b[i-2].mnemonic == 'mul' and b[i-3].operands.get('value') == 3
                 and b[i+1].mnemonic == 'pop_stack'}
        if decay == {2, 3, 4, 5} and any(i.mnemonic == 'set_le' for i in b):
            found.add(f.start)
    return found


def shake(args):
    """Both dispatchers count cycle zero and use four timed legs per cycle."""
    if len(args) != 7 or args[3] not in (None, True, 0, 1) or args[4:6] != [None, None]:
        return None
    cycles, axis, level, decay, _, _, step = [v if v is not None else default
        for v, default in zip(args, (4, 1, 0, True, 1, 1, 20))]
    if (not all(type(v) == int for v in (cycles, axis, level, step))
            or not (0 <= cycles < 100 and axis in range(4) and level in range(4) and 1 <= step <= 500)):
        return None
    return dict(op='start', effect='shake', images=[], cycles=cycles+1, axis=axis,
                intensity=level, decay=bool(decay), stepMs=step)


def _chr_base_name(text):
    if not text or '/' not in text or text.endswith('_表情'):
        return None
    prefix, name = text.split('/', 1)
    if prefix.lower().startswith('graph') and name.startswith('CHR_'):
        return name
    return None


def _read_int(ins, idx):
    if idx >= len(ins) or ins[idx].mnemonic not in ('push_i8', 'push_i16', 'push_i32'):
        return None, idx
    val = ins[idx].operands['value']
    if type(val) is not int:
        return None, idx
    nxt = idx + 1
    if nxt < len(ins) and ins[nxt].mnemonic == 'neg':
        return -val, nxt + 1
    return val, nxt


def solid_stage_fills(functions):
    """Read opaque palette entries from the tile painter and its clear wrappers."""
    palettes = {}
    for f in functions:
        if f.args != 5 or 'ColorSet' not in f.syscalls or 'PrimSetTile' not in f.syscalls:
            continue
        ins = f.instructions
        # Four locals are passed in RGBA order immediately before ColorSet.
        end = next(i for i, op in enumerate(ins) if op.mnemonic == 'syscall')
        if end < 4 or any(op.mnemonic != 'push_stack' for op in ins[end-4:end]):
            continue
        channels = [op.operands['value'] for op in ins[end-4:end]]
        for i, op in enumerate(ins[:end]):
            if op.mnemonic != 'push_stack' or op.operands['value'] != -5:
                continue
            key, k = _read_int(ins, i+1)
            if key is None or key >= 0 or [x.mnemonic for x in ins[k:k+2]] != ['set_e', 'jz']:
                continue
            k += 2
            rgba = []
            for slot in channels:
                val, k = _read_int(ins, k)
                if (val is None or not 0 <= val <= 255 or k >= end or
                        ins[k].mnemonic != 'pop_stack' or ins[k].operands['value'] != slot):
                    break
                rgba.append(val)
                k += 1
            if len(rgba) == 4 and rgba[3] == 255 and len(set(rgba[:3])) > 1:
                palettes.setdefault(f.start, {})[key] = '#%02x%02x%02x' % tuple(rgba[:3])
    dispatch = {f.start: palettes[t] for f in functions if f.args == 8 and 'DissolveWait' in f.syscalls
                for t in f.calls if t in palettes}
    fills = {}
    for f in functions:
        if f.args or len(f.calls) < 5 or not any(t in dispatch for t in f.calls):
            continue
        ins = f.instructions
        for i, op in enumerate(ins):
            if op.mnemonic != 'call' or op.operands['target'] not in dispatch or i < 9:
                continue
            key, k = _read_int(ins, i-7)
            if (k == i-5 and all(x.mnemonic == 'push_nil' for x in ins[k:i])
                    and all(x.mnemonic == 'ret' for x in ins[i+1:])):
                color = dispatch[op.operands['target']].get(key)
                if color:
                    fills[f.start] = color
    return fills


def dissolve_targets(functions):
    """Recognize FVP's simple dissolve and colour cover family by the arguments sent to Dissolve."""
    plain, colour = {}, {}
    for f in functions:
        if f.args not in (2, 8) or 'Dissolve' not in f.syscalls:
            continue
        ins = f.instructions
        if f.args == 2 and tuple(f.syscalls) == ('PrimSetAlpha', 'PrimSetAlpha', 'Dissolve'):
            table, tail = plain, 6
        elif f.args == 8 and tuple(f.syscalls) == ('ColorSet', 'Dissolve'):
            table, tail = colour, 5
        else:
            continue
        end = max(i for i, op in enumerate(ins) if op.mnemonic == 'syscall')
        slot = -f.args - 1
        if (end < 7 or ins[end-7].mnemonic != 'push_stack' or ins[end-7].operands['value'] != slot
                or any(op.mnemonic != 'push_nil' for op in ins[end-tail:end])):
            continue
        if table is colour:
            # The white (-2) and black (-1) palette slots must actually be assigned.
            if ins[end-6].mnemonic != 'push_stack':
                continue
            dest = ins[end-6].operands['value']
            palette = {}
            for i, op in enumerate(ins[:-6]):
                if op.mnemonic == 'push_stack' and op.operands['value'] == slot + 1:
                    key, k = _read_int(ins, i + 1)
                    if key in (-1, -2) and ins[k].mnemonic == 'set_e' and ins[k+1].mnemonic == 'jz':
                        value, k = _read_int(ins, k + 2)
                        if ins[k].mnemonic == 'pop_stack' and ins[k].operands['value'] == dest:
                            palette[key] = value
            if palette != {-1: 1, -2: 255}:
                continue
        for j in range(min(len(ins)-5, 24)):
            if (ins[j].mnemonic == 'push_stack' and ins[j].operands['value'] == slot
                    and [x.mnemonic for x in ins[j+1:j+4]] == ['push_nil', 'set_e', 'jz']):
                default, k = _read_int(ins, j+4)
                if default and default > 0 and ins[k].mnemonic == 'pop_stack' and ins[k].operands['value'] == slot:
                    table[f.start] = default
                break

    targets = {t: ('plain', ms) for t, ms in plain.items()}
    for f in functions:
        if f.args not in (2, 3, 7) or not f.calls:
            continue
        for j, op in enumerate(f.instructions):
            if op.mnemonic != 'call':
                continue
            t = op.operands['target']
            if t not in plain and t not in colour:
                continue
            n = 7 if t in colour else 2
            stop = j if n == 2 else j-1
            if n == 7 and f.instructions[j-1].mnemonic == 'neg':
                stop -= 1
            if stop < n or [i.operands.get('value') if i.mnemonic == 'push_stack' else None
                            for i in f.instructions[stop-n:stop]] != list(range(-f.args-1, -f.args-1+n)):
                continue
            if n == 2 and tuple(f.syscalls) in (('DissolveWait',), ('V3DMotionTest',)):
                targets[f.start] = ('plain', plain[t])
            elif n == 7 and f.args == 7 and f.syscalls and f.syscalls[0] == 'DissolveWait':
                if tuple(f.syscalls) == ('DissolveWait',) and _read_int(f.instructions, stop)[0] == -1:
                    targets[f.start] = ('cover', colour[t])
                elif 'PrimSetNull' in f.syscalls and 'GraphLoad' in f.syscalls and f.instructions[stop].mnemonic == 'push_nil':
                    targets[f.start] = ('clear', colour[t])
            break
    return targets


def screen_fade(call, targets):
    spec = targets.get(call['target'])
    if not spec or call.get('dynamicArguments'):
        return None
    mode, default = spec
    args = call['literal_arguments']
    if len(args) not in (2, 3, 7):
        return None
    ms = default if args[0] is None else args[0]
    if type(ms) != int or ms < 0 or any(x is not None for x in args[2:]):
        return None
    if mode == 'plain':
        if args[1] is not None:
            return None
        color = None
    else:
        if args[1] not in (None, -1, -2):
            return None
        color = 'white' if args[1] == -2 else 'black'
    return color, max(1, ms), mode == 'clear'


def _eval_literal_pushes(ins):
    vals = []
    for op in ins:
        m = op.mnemonic
        if m == 'push_nil':
            vals.append(None)
        elif m == 'push_true':
            vals.append(True)
        elif m in ('push_i8', 'push_i16', 'push_i32'):
            vals.append(op.operands['value'])
        elif m == 'neg' and vals and type(vals[-1]) is int:
            vals[-1] = -vals[-1]
        else:
            return None
    return vals


def cg_reveal_flag(commit_func, by_start, fades):
    """Discover a global flag cleared by CG commit to run a plain dissolve reveal."""
    if commit_func is None or not fades:
        return None
    ins = commit_func.instructions
    offsets = {op.offset: idx for idx, op in enumerate(ins)}
    matches = []
    for i in range(len(ins) - 5):
        if (ins[i].mnemonic != 'push_global' or ins[i+1].mnemonic != 'push_true'
                or ins[i+2].mnemonic != 'set_e' or ins[i+3].mnemonic != 'jz'):
            continue
        gid = ins[i].operands['value']
        end = offsets.get(ins[i+3].operands['target'])
        if end is None or end <= i + 6:
            continue
        body = ins[i+4:end]
        if (body[0].mnemonic != 'push_nil' or body[1].mnemonic != 'pop_global'
                or body[1].operands['value'] != gid or body[-1].mnemonic != 'call'):
            continue
        callee = body[-1].operands['target']
        spec = fades.get(callee)
        cf = by_start.get(callee)
        if not spec or spec[0] != 'plain' or cf is None:
            continue
        args = _eval_literal_pushes(body[2:-1])
        if args is None or len(args) != cf.args:
            continue
        decoded = screen_fade({'target': callee, 'literal_arguments': args}, fades)
        if decoded is not None and decoded[0] is None and 100 <= decoded[1] <= 3000:
            matches.append((gid, decoded[1]))
    unique = set(matches)
    return next(iter(unique)) if len(unique) == 1 else None


def flash_hold_wrappers(functions, by_start, fades, wait_sync_spec=None, reveal_globals=()):
    """Discover 0-arg wrappers that cover the screen, optionally wait, and arm a reveal flag."""
    from .original_stage_ops import resolve_timed_wait
    valid_flags = frozenset(reveal_globals)
    timed_waits = wait_sync_spec.timed_waits if wait_sync_spec is not None else {}
    wrappers = {}
    for f in functions:
        ins = f.instructions
        if f.args != 0 or f.locals != 0 or f.syscalls or not (4 <= len(ins) <= 40):
            continue
        if ins[0].mnemonic != 'init_stack':
            continue
        end = len(ins)
        while end > 1 and ins[end - 1].mnemonic == 'ret':
            end -= 1
        if end == len(ins) or end <= 1:
            continue
        stack = []
        fade_info = None
        wait_ms = None
        flag_gid = None
        ok = True
        for op in ins[1:end]:
            m = op.mnemonic
            if m == 'push_nil':
                stack.append(None)
            elif m == 'push_true':
                stack.append(True)
            elif m in ('push_i8', 'push_i16', 'push_i32'):
                stack.append(op.operands['value'])
            elif m == 'neg' and stack and type(stack[-1]) is int:
                stack[-1] = -stack[-1]
            elif m == 'call':
                callee = op.operands['target']
                cf = by_start.get(callee)
                if cf is None or len(stack) != cf.args:
                    ok = False
                    break
                cargs = list(stack)
                stack.clear()
                if (fade_info is None and cf.args == 4 and 'InputGetState' in cf.syscalls
                        and len(cf.instructions) < 25 and all(a is None for a in cargs)):
                    continue
                spec = fades.get(callee)
                if spec and spec[0] == 'cover' and fade_info is None and wait_ms is None:
                    decoded = screen_fade({'target': callee, 'literal_arguments': cargs}, fades)
                    if decoded is None or decoded[0] not in ('white', 'black') or not (1 <= decoded[1] <= 60000):
                        ok = False
                        break
                    fade_info = (decoded[0], decoded[1])
                elif callee in timed_waits and fade_info is not None and wait_ms is None:
                    dur, _ = resolve_timed_wait(timed_waits[callee], cargs)
                    if dur is None or not (1 <= dur <= 60000):
                        ok = False
                        break
                    wait_ms = dur
                else:
                    ok = False
                    break
            elif m == 'pop_global':
                gid = op.operands['value']
                if (len(stack) != 1 or stack[0] is not True or fade_info is None
                        or flag_gid is not None or gid not in valid_flags):
                    ok = False
                    break
                stack.clear()
                flag_gid = gid
            else:
                ok = False
                break
        if ok and not stack and fade_info is not None:
            wrappers[f.start] = (fade_info[0], fade_info[1], wait_ms, flag_gid)
    return wrappers


def portrait_table(ins, actor_slot):
    """Read CHR base, pose and costume strings from the actor's own branch."""
    bases, poses, outfits = {}, {}, {}
    n = len(ins)
    for i in range(n - 3):
        if ins[i].mnemonic != 'push_stack' or ins[i].operands['value'] != actor_slot:
            continue
        who, after_val = _read_int(ins, i + 1)
        if (who is None or after_val + 1 >= n
                or ins[after_val].mnemonic != 'set_e'
                or ins[after_val + 1].mnemonic != 'jz'):
            continue
        end = ins[after_val + 1].operands['target']
        j = after_val + 2
        res_local = None
        while j < n and ins[j].offset < end:
            item = ins[j]
            j += 1
            if item.mnemonic != 'push_string' or not item.text:
                continue
            name = item.text
            base = _chr_base_name(name)
            if base is not None:
                bases[who] = base
                poses[who], outfits[who] = {}, {}
                if j < n and ins[j].mnemonic == 'pop_stack':
                    res_local = ins[j].operands['value']
            elif (who in bases and name.startswith('_')
                  and name != '_表情' and '_吹出' not in name):
                if (res_local is not None and j + 1 < n
                        and ins[j].mnemonic == 'add'
                        and ins[j + 1].mnemonic == 'pop_stack'
                        and ins[j + 1].operands['value'] != res_local):
                    continue
                # Find the closest jz whose scope encloses this push_string, and
                # collect any OR-chained equality tests feeding that jz.
                str_off = item.offset
                jz_idx = None
                for k in range(j - 2, max(after_val + 1, j - 16), -1):
                    if ins[k].mnemonic == 'jz' and ins[k].operands['target'] > str_off:
                        jz_idx = k
                        break
                if jz_idx is None:
                    continue
                cond_start = jz_idx
                while cond_start > after_val + 2 and jz_idx - cond_start < 32:
                    prev_op = ins[cond_start - 1].mnemonic
                    if prev_op in ('jz', 'jmp', 'pop_stack', 'pop_global', 'call',
                                   'syscall', 'push_string', 'ret', 'retv'):
                        break
                    cond_start -= 1
                matched = []
                for k in range(cond_start, jz_idx - 1):
                    if ins[k].mnemonic != 'push_stack':
                        continue
                    field = ins[k].operands['value'] - actor_slot
                    if field not in (1, 2):
                        continue
                    code, after_code = _read_int(ins, k + 1)
                    if code is not None and after_code < jz_idx and ins[after_code].mnemonic == 'set_e':
                        matched.append((field, code))
                if matched:
                    # Only propagate multiple codes when joined by OR on the same field.
                    cond_ops = {ins[m].mnemonic for m in range(cond_start, jz_idx)}
                    fields = {f for f, _ in matched}
                    if len(fields) == 1 and ('or' in cond_ops or len(matched) == 1):
                        field = next(iter(fields))
                        table = poses if field == 1 else outfits
                        for _, code in matched:
                            table[who].setdefault(code, name)
                    elif len(matched) == 1:
                        field, code = matched[0]
                        table = poses if field == 1 else outfits
                        table[who].setdefault(code, name)
    return bases, poses, outfits


def section_rows(rows, first, last):
    """Only replay the prefix of the containing function, never an adjacent route."""
    from bisect import bisect_left
    start = bisect_left(rows, first, key=lambda r: r['number'])
    stop = start + last - first + 1
    if (first > last or stop > len(rows) or rows[start]['number'] != first
            or rows[stop-1]['number'] != last):
        raise ValueError('请选择一段连续的原作台词。')
    section = rows[start].get('section')
    if rows[stop-1].get('section') != section:
        raise ValueError('请选择同一剧情段内的连续台词。')
    begin = start
    while begin and rows[begin-1].get('section') == section:
        begin -= 1
    return rows[begin:stop]


def record_gaps(project, reasons=None):
    """Keep partial previews explicit without introducing an opaque extra track."""
    reasons = reasons or {}  # Importer reasons by call offset; source calls stay untouched.
    origin = project['originalHcb']
    report = origin.setdefault('unmappedReport', [])
    seen = {item['offset'] for item in report}
    beats = next(iter(project['scenes'].values()))['beats']
    for b in beats:
        dynamic = {c['offset'] for c in b['originalCalls'] if c.get('dynamicArguments')}
        if dynamic:
            offsets = set(b['originalUnmapped']) | dynamic
            b['originalUnmapped'] = [c['offset'] for c in b['originalCalls'] if c['offset'] in offsets]
        missing = set(b['originalUnmapped'])
        for c in b['originalCalls']:
            if c['offset'] not in missing or c['offset'] in seen:
                continue
            seen.add(c['offset'])
            report.append(dict(line=b['originalLine'], offset=c['offset'], target=c['target'],
                               reason=reasons.get(c['offset']) or c.get('reason')
                               or '此调用或参数还不能在时间线上还原'))

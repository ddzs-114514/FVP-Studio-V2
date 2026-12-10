"""Hoshimemo cut-in selectors: one-argument functions that load pictures on the shared
480.. planes and fade, slide or scale them in or out.

The selector is not table-driven. For a literal argument the function body is run
on a literal stack (branches on the argument, constant arithmetic) and the helper
calls it reaches are read by what they do, from their argument count and the
system calls under them:

* load          argc 4, GraphLoad + PrimSetSprt below it (plane, name, ...)
* alpha         PrimSetAlpha(plane, v), a direct system call
* fade          argc 8, MotionAlpha (plane, from, to, ms, wait, ...)
* move          argc 10, MotionMove (plane, x0, y0, x1, y1, ms, curve, -, wait, -)
* scale         argc 10, MotionMoveS2, 1/1000 units; the native call is (plane, sx from,
                sx to, sy from, sy to, ms, type, reverse) and the helper arguments that
                reach those slots are read from the bytecode (CutSelectors.arg_for)
* pivot / xy    argc 3, PrimSetOP / PrimSetXY (plane, x, y)
* release       0x682E2, the shared plane range release
* free          argc 1, only GraphLoad / PrimGroupOut / PrimSetNull under it: one plane is
                emptied at once (read as alpha 0 at that point of the arm)

A literal ``pop_global`` is read as no stage step when every function reading that global
draws nothing below it and returns no value (a flag only copied into other tables, as the
gallery list does). ``jz`` jumps on nil / false only, as the VM does (0 is true).

Script units are scaled by 0x4AE87's 2.4 / 1.8 to the 1920x1080 plane space. A wait
argument of 1 blocks the script for that motion. The helper argument that reaches the
motion call's native type slot is found from the bytecode (CutSelectors.type_arg);
move/scale types 2 (ease-in) and 3 (ease-out) ride as a sixth segment element, other
types are gaps, and fade is read only when its type is nil (linear, as before). A nil
start continues from the current value; an axis whose start and end are both nil is left
as it is (as for move). Scale rides the stage's one uniform 'scale' axis, so a motion
whose two axes differ stays a gap. Anything else (rotation, draw switches, sound, text)
leaves the arm unmapped with its reason.

A literal ThreadStart is read only when its body is one plain loop of waited plane
motions, one-frame yields and literal ThreadWaits (CutSelectors._thread_loop) on planes
the arm has loaded; it rides those layers as ``loop`` / ``period`` / ``delay``. A motion's
reverse flag only turns a negative frame step around, so a motion played forward ends at
its duration as without it (no added return trip). Once the arm's last wait is over the
script goes on while unwaited motions and the loops keep running (``tail``: the beat takes
the wait, not the picture's time). A looping layer stays until a stop releases its plane
and then exits that very thread.
"""
from __future__ import annotations

import copy
import re
from typing import Any

_MX, _MY = 2.4, 1.8
_NAME = re.compile(r'(?:sd_|cut_|ITEM_)[A-Za-z0-9_]+')
_DYN = object()
_FIRST = 480
# Native motion calls end in (..., ms, type, reverse); this is the type's index.
_TYPE_SLOT = {'MotionAlpha': 4, 'MotionMove': 6, 'MotionMoveS2': 6}
# MotionMoveS2's (sx from, sx to, sy from, sy to) slots, as the studio's own native writers.
_S2_AXES = (1, 2, 3, 4)
# Native motion types read: 2 quadratic ease-in, 3 quadratic ease-out (as original_camera).
_CURVES = (2, 3)
# Plane helpers (first argument is the plane) and the system call families that draw.
_PLANE_KINDS = ('load', 'fade', 'move', 'scale', 'pivot', 'xy', 'free')
_DRAW = ('Prim', 'Graph', 'Motion')
# What the one-plane free helper may reach: unload the picture, leave the group, empty it.
_FREE = frozenset({'GraphLoad', 'PrimGroupOut', 'PrimSetNull'})
# Motion helper kinds and the native call whose (type, reverse) slots they feed.
_MOTION_OF = {'fade': 'MotionAlpha', 'move': 'MotionMove', 'scale': 'MotionMoveS2'}
# Stage axes by the engine motion that drives them (one running motion per kind).
_GROUP = {'alpha': 'alpha', 'x': 'xy', 'y': 'xy', 'scale': 'scale'}


class _Gap(Exception):
    pass


class CutSelectors:
    def __init__(self, doc, functions, by_start, cleanup, skip=()):
        self.doc = doc
        self.functions = functions
        self.by = by_start
        self._readers: dict[int, set] | None = None
        self._inert: dict[int, bool] = {}
        self.cleanup = cleanup
        self.skip = set(skip)
        self._below: dict[tuple[int, int], frozenset] = {}
        self._kind: dict[int, str | None] = {}
        self._selector: dict[int, bool] = {}
        self._arm: dict[tuple, dict] = {}
        self._raw: dict[tuple, tuple] = {}
        self._type: dict[tuple[int, str, int, int], int | None] = {}

    # -- helper classification -------------------------------------------------
    def _syscall(self, i):
        return self.doc.syscall_names.get(i.operands['id'])

    def _direct(self, addr):
        return {self._syscall(i) for i in self.by[addr].instructions if i.mnemonic == 'syscall'}

    def below(self, addr, depth=4):
        """System calls reachable from ``addr`` through a few call levels."""
        key = (addr, depth)
        if key in self._below:
            return self._below[key]
        out = set(self._direct(addr)) if addr in self.by else set()
        if depth and addr in self.by:
            for i in self.by[addr].instructions:
                if i.mnemonic == 'call' and i.operands['target'] in self.by and i.operands['target'] != addr:
                    out |= self.below(i.operands['target'], depth - 1)
        self._below[key] = frozenset(out)
        return self._below[key]

    def kind(self, addr):
        if addr in self._kind:
            return self._kind[addr]
        k = None
        if addr == self.cleanup:
            k = 'release'
        elif addr in self.by:
            argc, direct, below = self.by[addr].args, self._direct(addr), self.below(addr)
            if argc == 4 and {'GraphLoad', 'PrimSetSprt'} <= below:
                k = 'load'
            elif argc == 8 and 'MotionAlpha' in direct:
                k = 'fade'
            elif argc == 10 and 'MotionMoveS2' in direct:
                k = 'scale'
            elif argc == 10 and 'MotionMove' in below and not below & {'MotionMoveS2', 'MotionMoveR', 'MotionMoveZ'}:
                k = 'move'
            elif argc == 3 and 'PrimSetOP' in direct:
                k = 'pivot'
            elif argc == 3 and 'PrimSetXY' in direct:
                k = 'xy'
            elif (argc == 1 and 'PrimSetNull' in direct and below <= _FREE
                    and not any(i.mnemonic == 'call' for i in self.by[addr].instructions)):
                k = 'free'
        self._kind[addr] = k
        return k

    def global_inert(self, g):
        """True when every function reading global ``g`` draws nothing below it and
        returns no value, so writing it changes nothing on the stage while the script
        plays (it is only copied into other state)."""
        if g not in self._inert:
            if self._readers is None:
                self._readers = {}
                for fn in self.functions:
                    for i in fn.instructions:
                        if i.mnemonic == 'push_global':
                            self._readers.setdefault(i.operands['value'], set()).add(fn.start)
            ok = True
            for addr in self._readers.get(g, ()):
                fn = self.by[addr]
                if (any(i.mnemonic == 'retv' for i in fn.instructions)
                        or any(s and s.startswith(_DRAW) for s in self.below(addr))):
                    ok = False
                    break
            self._inert[g] = ok
        return self._inert[g]

    def type_arg(self, addr, name, depth=4):
        """The helper argument that reaches the native type slot of ``name``."""
        return self.arg_for(addr, name, _TYPE_SLOT[name], depth)

    def arg_for(self, addr, name, slot, depth=4):
        """Which argument of helper ``addr`` reaches native ``slot`` of the motion
        system call ``name`` (directly or through forwarding helpers), or None when the
        slot is fed by anything else (a local, a global, a constant, a rewritten
        argument) or by more than one source."""
        key = (addr, name, slot, depth)
        if key in self._type:
            return self._type[key]
        fn = self.by.get(addr)
        found = set()
        if fn is not None and depth >= 0:
            ins = fn.instructions
            written = {i.operands['value'] for i in ins if i.mnemonic == 'pop_stack'}
            for k, i in enumerate(ins):
                if i.mnemonic == 'syscall' and self._syscall(i) == name:
                    n, at = self.doc.header.syscalls[i.operands['id']].args, slot
                elif (i.mnemonic == 'call' and i.operands['target'] in self.by and i.operands['target'] != addr
                        and name in self.below(i.operands['target'])):
                    n, at = self.by[i.operands['target']].args, self.arg_for(i.operands['target'], name, slot, depth - 1)
                else:
                    continue
                pushes = ins[k - n:k] if k >= n else ()
                if at is None or len(pushes) != n or any(x.mnemonic != 'push_stack' for x in pushes):
                    found.add(None)
                    continue
                v = pushes[at].operands['value']
                arg = v + fn.args + 1 if isinstance(v, int) and v < 0 and v not in written else None
                found.add(arg if arg is not None and 0 <= arg < fn.args else None)
        self._type[key] = found.pop() if len(found) == 1 else None
        return self._type[key]

    def is_selector(self, addr):
        """One argument, and some arm loads a literal picture name."""
        if addr not in self._selector:
            fn = self.by.get(addr)
            ok = False
            if fn is not None and fn.args == 1 and addr not in self.skip:
                ins = fn.instructions
                for k, i in enumerate(ins):
                    if (i.mnemonic == 'call' and self.kind(i.operands['target']) == 'load'
                            and k >= 3 and ins[k-3].mnemonic == 'push_string' and _NAME.fullmatch(ins[k-3].text)):
                        ok = True
                        break
            self._selector[addr] = ok
        return self._selector[addr]

    # -- running one arm -----------------------------------------------------------
    def _trace(self, fn, value):
        ins = fn.instructions
        at = {i.offset: k for k, i in enumerate(ins)}
        stack, local, ops = [], {}, []
        k = steps = 0

        def pop(n=1):
            if len(stack) < n:
                raise _Gap('切入叠层函数的栈形态未支持')
            out = stack[-n:]
            del stack[-n:]
            return out

        while k < len(ins):
            steps += 1
            if steps > 4000:
                raise _Gap('切入叠层函数含循环')
            i = ins[k]
            m = i.mnemonic
            if m in ('init_stack', 'nop'):
                pass
            elif m.startswith('push_i'):
                stack.append(i.operands['value'])
            elif m == 'push_nil':
                stack.append(None)
            elif m == 'push_true':
                stack.append(True)
            elif m == 'push_string':
                stack.append(i.text)
            elif m == 'push_stack':
                n = i.operands['value']
                stack.append(value if n == -2 else local.get(n, _DYN))
            elif m == 'pop_stack':
                local[i.operands['value']] = pop()[0]
            elif m == 'pop_global':
                v, = pop()
                if v is _DYN or not self.global_inert(i.operands['value']):
                    raise _Gap(f'切入叠层写入的全局变量 {i.operands["value"]} 还被绘图或取值的函数读取')
            elif m == 'neg':
                v, = pop()
                stack.append(-v if type(v) is int else _DYN)
            elif m in ('add', 'sub'):
                a, b = pop(2)
                ok = type(a) is int and type(b) is int
                stack.append((a + b if m == 'add' else a - b) if ok else _DYN)
            elif m in ('set_e', 'set_ne'):
                a, b = pop(2)
                if a is _DYN or b is _DYN or type(a) not in (int, type(None)) or type(b) not in (int, type(None)):
                    raise _Gap('切入叠层分支依赖运行时状态')
                stack.append((a == b) != (m == 'set_ne'))
            elif m == 'jz':
                c, = pop()
                if c is _DYN:
                    raise _Gap('切入叠层分支依赖运行时状态')
                if c is None or c is False:
                    k = at[i.operands['target']]
                    continue
            elif m == 'jmp':
                if i.operands['target'] <= i.offset:
                    raise _Gap('切入叠层函数含循环')
                k = at[i.operands['target']]
                continue
            elif m in ('ret', 'retv'):
                break
            elif m == 'call':
                t = i.operands['target']
                n = self.by[t].args if t in self.by else None
                if n is None:
                    raise _Gap(f'切入叠层调用了未知函数 0x{t:X}')
                ops.append((t, pop(n) if n else [], i.offset))
            elif m == 'syscall':
                name = self._syscall(i)
                n = self.doc.header.syscalls[i.operands['id']].args
                ops.append((name, pop(n) if n else [], i.offset))
            else:
                raise _Gap(f'切入叠层函数使用了未支持的指令 {m}')
            k += 1
        return ops

    def _read_arm(self, addr, value):
        """(the arm read on its own, (thread ids it starts, ids it stops))."""
        key = (addr, value)
        if key not in self._raw:
            try:
                cut = self._interpret(self._trace(self.by[addr], value), addr)
                tids = cut.pop('_tids', (frozenset(), frozenset()))
            except _Gap as gap:
                cut, tids = dict(kind='gap', reason=str(gap)), (frozenset(), frozenset())
            self._raw[key] = (cut, tids)
        return self._raw[key]

    def _arm_values(self, addr):
        """The selector values the function tests its argument against (compares of
        ``push_stack -2`` with a literal, or a negated literal), plus nil and 0."""
        ins = self.by[addr].instructions

        def operand(k):
            # (value, first index) of the operand ending at k: 'arg', an int, or None.
            if k < 0:
                return None, k
            i = ins[k]
            if i.mnemonic == 'push_stack' and i.operands.get('value') == -2:
                return 'arg', k
            if i.mnemonic.startswith('push_i'):
                return i.operands['value'], k
            if i.mnemonic == 'neg' and k >= 1 and ins[k - 1].mnemonic.startswith('push_i'):
                return -ins[k - 1].operands['value'], k - 1
            return None, k

        out = {None, 0}
        for k, i in enumerate(ins):
            if i.mnemonic in ('set_e', 'set_ne'):
                b, j = operand(k - 1)
                a, _ = operand(j - 1)
                for x, y in ((a, b), (b, a)):
                    if x == 'arg' and type(y) is int:
                        out.add(y)
        return out

    def arm(self, addr, value):
        key = (addr, value)
        if key not in self._arm:
            cut, (started, _) = self._read_arm(addr, value)
            if cut['kind'] == 'start' and started:
                # A looping thread runs until a ThreadExit: some other readable arm of
                # this function must stop each thread this one starts, else the loop
                # would stay on the stage.
                stopped = set()
                for v in self._arm_values(addr) - {value}:
                    other, (_, ends) = self._read_arm(addr, v)
                    if other['kind'] != 'gap':
                        stopped |= ends
                left = sorted(started - stopped)
                if left:
                    cut = dict(kind='gap', reason=f'切入叠层启动的线程 {"/".join(map(str, left))} 没有可读的退场分支')
            self._arm[key] = cut
        return self._arm[key]

    def annotate(self, call):
        target = call['target']
        if not self.is_selector(target):
            return
        args = call.get('literal_arguments') or []
        if call.get('dynamicArguments') or len(args) != 1 or (args[0] is not None and type(args[0]) is not int):
            call['hoshiCutGap'] = '切入叠层的选择参数为运行时值'
            return
        cut = self.arm(target, args[0])
        if cut['kind'] == 'gap':
            call['hoshiCutGap'] = cut['reason']
        else:
            call['hoshiCut'] = cut

    # -- threads the arm stops after its release ----------------------------------
    def _thread_bodies(self, addr):
        """Thread id -> body addresses, from the literal ``push id; push body;
        ThreadStart`` sequences anywhere in function ``addr`` (any arm)."""
        ins = self.by[addr].instructions
        out: dict[int, set] = {}
        for k, i in enumerate(ins):
            if (i.mnemonic == 'syscall' and self._syscall(i) == 'ThreadStart' and k >= 2
                    and self.doc.header.syscalls[i.operands['id']].args == 2
                    and all(ins[k - j].mnemonic.startswith('push_i') for j in (1, 2))):
                out.setdefault(ins[k - 2].operands['value'], set()).add(ins[k - 1].operands['value'])
        return out

    def _thread_gap(self, body, span):
        """Why stopping thread ``body`` right after the release is not a no-op on the
        stage, or None: everything it draws must be a plane helper on a literal plane
        inside the released range, and nothing else under it may draw."""
        fn = self.by.get(body)
        if fn is None:
            return f'退场结束的线程 0x{body:X} 不是已知函数'
        ins = fn.instructions
        for k, i in enumerate(ins):
            if i.mnemonic == 'syscall' and (self._syscall(i) or '').startswith(_DRAW):
                return f'退场结束的线程 0x{body:X} 直接调用了 {self._syscall(i)}'
            if i.mnemonic != 'call':
                continue
            t = i.operands['target']
            if t not in self.by:
                return f'退场结束的线程 0x{body:X} 调用了未知函数 0x{t:X}'
            kind = self.kind(t)
            if kind in _PLANE_KINDS:
                n = self.by[t].args
                pushes = ins[k - n:k] if k >= n else ()
                first = pushes[0] if len(pushes) == n and n else None
                if (first is None or any(not x.mnemonic.startswith('push_') for x in pushes)
                        or not first.mnemonic.startswith('push_i')
                        or not span[0] <= first.operands['value'] <= span[1]):
                    return f'退场结束的线程 0x{body:X} 操作了清理范围外或不确定的图层'
            elif kind is not None or any(s.startswith(_DRAW) for s in self.below(t) if s):
                return f'退场结束的线程 0x{body:X} 经 0x{t:X} 还有其他画面动作'
        return None

    def _yield(self, t):
        """A no-argument helper whose only system call is ThreadNext (one frame)."""
        return self.by[t].args == 0 and self.below(t) == frozenset({'ThreadNext'})

    def _wait_arg(self, t):
        """For a helper ending in ThreadWait(its own argument k) and drawing nothing,
        that k; else None. (Such a helper may also cut the wait short on input or a
        skip flag; that is not read.)"""
        fn = self.by[t]
        ins = fn.instructions
        if 'ThreadWait' not in self._direct(t) or any(s and s.startswith(_DRAW) for s in self.below(t)):
            return None
        written = {i.operands['value'] for i in ins if i.mnemonic == 'pop_stack'}
        found = set()
        for k, i in enumerate(ins):
            if i.mnemonic == 'syscall' and self._syscall(i) == 'ThreadWait':
                v = ins[k - 1].operands.get('value') if k and ins[k - 1].mnemonic == 'push_stack' else None
                arg = v + fn.args + 1 if isinstance(v, int) and v < 0 and v not in written else None
                found.add(arg if arg is not None and 0 <= arg < fn.args else None)
        return found.pop() if len(found) == 1 else None

    def _thread_loop(self, body):
        """Read a thread body the arm starts: {plane: loop segments}, period.

        Only one exact form is read: ``init_stack`` with no arguments or locals, a
        literal true head test (``jz`` to the ``ret`` after the loop; 0 is true), then
        calls with literal arguments only (a ``neg`` right after a literal negates it),
        then a jump back to the head. In the loop:
        a one-frame yield (ThreadNext only) is not timed; a fade / move / scale helper
        must wait for its motion and is read as in the arm (its reverse flag only turns
        a negative frame step around, so it does nothing to a motion played forward);
        a ThreadWait helper adds its literal time. The period is the sum of the waits.
        Anything else is a gap with its reason."""
        fn = self.by.get(body) if type(body) is int else None
        if fn is None:
            raise _Gap('切入叠层启动的线程体不是已知函数')
        ins, name = fn.instructions, f'0x{body:X}'
        back = [k for k, i in enumerate(ins) if i.mnemonic == 'jmp' and i.operands['target'] <= i.offset]
        if (fn.args or len(ins) < 5 or ins[0].mnemonic != 'init_stack' or ins[0].operands.get('locals')
                or len(back) != 1 or back[0] + 1 >= len(ins)):
            raise _Gap(f'切入叠层启动的线程 {name} 不是可读的单一循环形态')
        j = back[0]
        head, test = ins[1], ins[2]
        if (not (head.mnemonic.startswith('push_i') or head.mnemonic == 'push_true')
                or test.mnemonic != 'jz' or ins[j].operands['target'] != head.offset
                or test.operands['target'] != ins[j + 1].offset
                or any(i.mnemonic != 'ret' for i in ins[j + 1:])):
            raise _Gap(f'切入叠层启动的线程 {name} 的循环条件不是常量真')
        loop: dict[int, list] = {}
        clock, pending = 0, []
        for i in ins[3:j]:
            m = i.mnemonic
            if m.startswith('push_i'):
                pending.append(i.operands['value'])
                continue
            if m in ('push_nil', 'push_true'):
                pending.append(None if m == 'push_nil' else True)
                continue
            if m == 'neg':
                # Negating the literal just pushed is still a literal argument.
                if not pending or type(pending[-1]) is not int or type(pending[-1]) is bool:
                    raise _Gap(f'切入叠层启动的线程 {name} 的求负对象不是常量')
                pending[-1] = -pending[-1]
                continue
            if m != 'call' or i.operands['target'] not in self.by:
                raise _Gap(f'切入叠层启动的线程 {name} 含未支持的指令 {m}')
            t = i.operands['target']
            if len(pending) != self.by[t].args:
                raise _Gap(f'切入叠层启动的线程 {name} 的调用参数不是常量')
            a, pending = pending, []
            kind = self.kind(t)
            if kind in _MOTION_OF:
                p, parts, wait = self._motion(t, kind, a)
                if not wait:
                    raise _Gap(f'切入叠层启动的线程 {name} 内的运动未等待，循环节拍未确定')
                for axis, ms, start, end, curve in parts:
                    loop.setdefault(p, []).append([axis, clock, ms, start, end] + ([] if curve is None else [curve]))
                clock += wait
            elif self._yield(t):
                pass
            elif (k := self._wait_arg(t)) is not None:
                if type(a[k]) is not int or a[k] <= 0:
                    raise _Gap(f'切入叠层启动的线程 {name} 的等待时长不是正常量')
                clock += a[k]
            else:
                raise _Gap(f"切入叠层启动的线程 {name} 含未支持的动作 0x{t:X}"
                           f"（{'/'.join(sorted(self.below(t))[:4]) or '无系统调用'}）")
        if pending or not loop or clock <= 0:
            raise _Gap(f'切入叠层启动的线程 {name} 没有可读的循环动作')
        return loop, clock

    def _motion(self, callee, kind, a):
        """One fade / move / scale helper call: (plane, [(axis, ms, start, end, curve)],
        wait ms or 0)."""
        out = []
        if kind == 'fade':
            p, ms = _plane_of(a[0]), _lit(a[3], '淡变时长')
            start, end = _lit(a[1], '透明度', none=True), _lit(a[2], '透明度')
            if ms <= 0:
                raise _Gap('切入叠层淡变时长不是正数')
            slot = self.type_arg(callee, 'MotionAlpha')
            if slot is None:
                raise _Gap('切入叠层淡变曲线的来源未确定')
            if a[slot] is not None:
                # Only the unspecified (nil) type is read, as before; a given type is not.
                raise _Gap(f'切入叠层淡变曲线 {a[slot]!r} 未支持')
            out.append(('alpha', ms, start, end, None))
            return p, out, ms if a[4] not in (None, 0) else 0
        p, ms = _plane_of(a[0]), _lit(a[5], '移动时长')
        if ms <= 0:
            raise _Gap('切入叠层移动时长不是正数')
        slot = self.type_arg(callee, 'MotionMoveS2' if kind == 'scale' else 'MotionMove')
        if slot is None:
            raise _Gap('切入叠层移动曲线的来源未确定')
        curve = _lit(a[slot], '移动曲线')
        if curve not in _CURVES:
            raise _Gap(f'切入叠层移动曲线 {curve} 未支持')
        if kind == 'scale':
            src = [self.arg_for(callee, 'MotionMoveS2', s) for s in _S2_AXES]
            if None in src:
                raise _Gap('切入叠层缩放倍率的来源未确定')
            sx0, sx1, sy0, sy1 = (_lit(a[i], '缩放倍率', none=True) for i in src)
            if (sx0, sx1) != (sy0, sy1):
                raise _Gap('切入叠层横纵缩放不同，舞台缩放轨只有等比一轴')
            if sx1 is None and sx0 is not None:
                raise _Gap('切入叠层缩放终点不确定')
            if sx1 is not None:
                out.append(('scale', ms, sx0, sx1, curve))
        else:
            x0, y0, x1, y1 = (_lit(v, '坐标', none=True) for v in a[1:5])
            for axis, s, e, f in (('x', x0, x1, _MX), ('y', y0, y1, _MY)):
                if e is None and s is not None:
                    raise _Gap('切入叠层移动终点不确定')
                if e is not None:
                    out.append((axis, ms, None if s is None else round(s * f), round(e * f), curve))
        return p, out, ms if a[8] not in (None, 0) else 0

    # -- reading the reached helpers ---------------------------------------------
    def _interpret(self, ops, addr=None):
        loads: dict[int, str] = {}
        alpha: dict[int, int] = {}
        segs: dict[int, list] = {}
        pivots = set()
        release = None
        cursor = 0
        looped: dict[int, dict] = {}
        started, exited = set(), set()
        exits, exit_tids, marks, start_n = [], set(), [], {}
        lit, plane_of = _lit, _plane_of

        def seg(p, axis, ms, start, end, curve=None):
            # A motion's native type rides as an optional sixth element; five-element
            # segments keep the stage's old sampling.
            segs.setdefault(p, []).append([axis, cursor, ms, start, end] + ([] if curve is None else [curve]))
            marks.append((p, axis, cursor, n))

        def span_of(a):
            arg = a[0] if a else None
            if arg is _DYN or (arg is not None and type(arg) is not int):
                raise _Gap('共用图层清理使用动态参数')
            return [_FIRST, _FIRST + (12 if arg == 0 else 8)]

        threads = None
        for n, (callee, a, _) in enumerate(ops):
            kind = callee if callee == 'PrimSetAlpha' else self.kind(callee) if type(callee) is int else None
            if release is not None:
                # After the range release only steps that leave the stage as the release
                # left it are read: another release (no wait between, the spans add up) and
                # stopping a thread of this function whose drawing is all on released planes.
                if kind == 'release':
                    more = span_of(a)
                    release = [min(release[0], more[0]), max(release[1], more[1])]
                elif callee == 'ThreadExit' and addr is not None:
                    tid = a[0] if a else None
                    if threads is None:
                        threads = self._thread_bodies(addr)
                    if type(tid) is not int or tid not in threads:
                        raise _Gap('退场结束的线程不是本函数以常量启动的线程')
                    for body in sorted(threads[tid]):
                        why = self._thread_gap(body, release)
                        if why:
                            raise _Gap(why)
                    exited |= threads[tid]
                    exit_tids.add(tid)
                else:
                    raise _Gap('共用图层清理之后仍有叠层动作')
                continue
            wait = 0
            if kind == 'load':
                p = plane_of(a[0])
                if type(a[1]) is not str or not _NAME.fullmatch(a[1]) or p in loads:
                    raise _Gap('切入叠层载入的素材名或图层不确定')
                loads[p] = a[1]
            elif kind == 'PrimSetAlpha':
                p, v = plane_of(a[0]), lit(a[1], '透明度')
                if p in loads and p not in alpha and not segs.get(p):
                    alpha[p] = v
                else:
                    seg(p, 'alpha', 1, v, v)
            elif kind in _MOTION_OF:
                p, parts, wait = self._motion(callee, kind, a)
                for axis, ms, start, end, curve in parts:
                    seg(p, axis, ms, start, end, curve)
            elif kind == 'pivot':
                plane_of(a[0])
                pivots.add((round(lit(a[1], '缩放中心') * _MX), round(lit(a[2], '缩放中心') * _MY)))
            elif kind == 'xy':
                p = plane_of(a[0])
                for axis, v, f in (('x', a[1], _MX), ('y', a[2], _MY)):
                    if lit(v, '坐标', none=True) is not None:
                        seg(p, axis, 1, round(v * f), round(v * f))
            elif kind == 'free':
                # The plane is emptied where the arm has got to (after its waits).
                seg(plane_of(a[0]), 'alpha', 1, 0, 0)
            elif kind == 'release':
                release = span_of(a)
                if not cursor:
                    raise _Gap('退场未等待即清理共用图层')
            elif callee == 'ThreadStart':
                # The thread runs beside the arm from where the arm has got to; it may
                # only loop on planes this arm has loaded, one thread per plane.
                tid, body = (list(a) + [None, None])[:2]
                if type(tid) is not int or type(body) is not int:
                    raise _Gap('切入叠层启动的线程号或线程体不是常量')
                if tid in started:
                    raise _Gap('切入叠层重复启动同一线程号')
                started.add(tid)
                loop, period = self._thread_loop(body)
                for p in sorted(loop):
                    if p not in loads:
                        raise _Gap(f'线程 0x{body:X} 驱动的图层 {p} 不是本分支载入的图层')
                    if p in looped:
                        raise _Gap(f'两条线程驱动同一图层 {p}')
                    looped[p] = dict(loop=loop[p], period=period, delay=cursor, threadBody=body)
                    start_n[p] = n
            elif callee == 'ThreadExit' and addr is not None:
                # Before the release: the thread stops where the arm has got to. Motions it
                # already started keep running (the engine stops the thread, not its
                # motions); a later motion of the same kind replaces them.
                tid = a[0] if a else None
                if threads is None:
                    threads = self._thread_bodies(addr)
                if type(tid) is not int or tid not in threads:
                    raise _Gap('退场结束的线程不是本函数以常量启动的线程')
                for body in sorted(threads[tid]):
                    loop, _ = self._thread_loop(body)
                    for p in sorted(loop):
                        exits.append(dict(plane=p, at=cursor, n=n, threadBody=body,
                                          axes=sorted({s[0] for s in loop[p]})))
                    exited.add(body)
                exit_tids.add(tid)
            else:
                name = callee if type(callee) is str else (
                    f"0x{callee:X}（{'/'.join(sorted(self.below(callee))[:4]) or '无系统调用'}）")
                raise _Gap(f'切入叠层分支含未支持的动作 {name}')
            cursor += wait

        if not ops:
            return dict(kind='none')
        if len(pivots) > 1:
            raise _Gap('切入叠层的各图层缩放中心不一致')
        for e in exits:
            # Which of the looped properties keep their running motion after the exit:
            # an arm motion of the same kind at the exit moment, after it, replaces it
            # (the property stays where the loop had it, then the arm's motion takes it
            # from there); any other overlap with the arm is not read.
            groups, replaced = {_GROUP[x] for x in e['axes']}, set()
            for p, axis, t, m in marks:
                if p != e['plane'] or _GROUP[axis] not in groups:
                    continue
                if p in looped and m < start_n[p]:
                    continue
                if t != e['at'] or m < e['n']:
                    raise _Gap(f'线程退场前后切入叠层改动图层 {p} 的同一属性，先后覆盖关系未确定')
                replaced.add(_GROUP[axis])
            e['keep'] = [x for x in e['axes'] if _GROUP[x] not in replaced]
        exits = [dict(plane=e['plane'], at=e['at'], keep=e['keep'], threadBody=e['threadBody']) for e in exits]
        if loads:
            cut = self._start(loads, alpha, segs, pivots, cursor, release, looped, exits)
        else:
            if looped:
                raise _Gap('切入叠层退场时启动了线程')
            cut = self._stop(segs, pivots, cursor, release)
            if exits:
                cut['fx']['threadExit'] = exits
            if exited:
                cut['threadBodies'] = sorted(exited)
        # Thread ids this arm starts / stops, for the exit check across arms (arm()).
        cut['_tids'] = (frozenset(started), frozenset(exit_tids))
        return cut

    @staticmethod
    def _start(loads, alpha, segs, pivots, cursor, release, looped=None, exits=()):
        looped = looped or {}
        if release is not None:
            raise _Gap('切入叠层载入时同时清理共用图层')
        for p, th in looped.items():
            axes = {s[0] for s in th['loop']}
            if any(s[0] in axes and _seg_end(s) > th['delay'] for s in segs.get(p, ())):
                raise _Gap(f'线程与切入叠层同时驱动图层 {p} 的同一属性，先后覆盖关系未确定')
        # Motions on planes this arm does not load act on what the stage already shows
        # there; they are kept per plane and checked against the live stage (resolve).
        others = [dict(plane=p, intro=segs[p]) for p in sorted(set(segs) - set(loads))]
        layers = []
        for p in sorted(loads):
            intro = segs.get(p, [])
            a0 = alpha.get(p)
            first = next((s for s in intro if s[0] == 'alpha'), None)
            if a0 is None and first and first[1] == 0 and first[3] is not None:
                a0 = first[3]
            if a0 is None:
                raise _Gap('切入叠层图层的初始透明度不确定')
            layer = dict(name=loads[p], plane=p, alpha=a0, additive=False, intro=intro, loop=[])
            layer.update(looped.get(p, {}))
            for e in exits:
                if p in looped and e['plane'] == p and e['threadBody'] == looped[p]['threadBody']:
                    layer.update(loopEnd=e['at'], loopKeep=e['keep'])
            layers.append(layer)
        intro_ms = max((s[1] + s[2] for layer in layers for s in layer['intro']), default=0)
        # A set (start = end, one sample) takes no time of its own for the wait check.
        all_ms = max([_seg_end(s) for layer in layers for s in layer['intro']]
                     + [_seg_end(s) for o in others for s in o['intro']], default=0)
        if cursor > all_ms:
            raise _Gap('切入叠层的等待时长长于动作时长')
        # The script goes on after its last wait while unwaited motions and the
        # threads keep running: the beat takes the wait, the picture its own time.
        tail = bool(cursor) and (cursor < all_ms or bool(looped))
        fx = dict(effect='illustration', op='start', images=[layer['name'] for layer in layers],
                  layers=layers, stageScale=1280/1920, introMs=intro_ms,
                  # Reloading a plane replaces what it showed at once.
                  outgoing=[dict(plane=p, intro=[['alpha', 0, 1, 0, 0]], loop=[]) for p in sorted(loads)])
        if pivots:
            fx['pivot'] = list(next(iter(pivots)))
        cut = dict(kind='start', fx=fx, ms=cursor, blocking=bool(cursor), planes=sorted(loads))
        if others:
            cut['others'] = others
        if tail:
            cut['tail'] = True
        if looped:
            cut['threadBodies'] = sorted({th['threadBody'] for th in looped.values()})
        # Exits of threads looping on planes this arm does not load act on the live
        # layers there (_update).
        carried = [e for e in exits if e['plane'] not in loads]
        if carried:
            cut['threadExit'] = carried
        return cut

    @staticmethod
    def _stop(segs, pivots, cursor, release):
        if pivots:
            raise _Gap('切入叠层退场时改变了缩放中心')
        faded = sorted(p for p, ss in segs.items() if any(s[0] == 'alpha' for s in ss))
        if any(s[0] == 'alpha' and s[4] != 0 for ss in segs.values() for s in ss):
            raise _Gap('切入叠层退场含非零透明度变化')
        if not faded or (set(segs) - set(faded) and release is None):
            raise _Gap('切入叠层退场的图层与淡出图层不一致')
        if any(s[1] for ss in segs.values() for s in ss):
            raise _Gap('切入叠层退场含分段先后动作')
        dur = max(s[2] for ss in segs.values() for s in ss if s[0] == 'alpha')
        if cursor and cursor != dur:
            raise _Gap('切入叠层退场的等待时长与淡出时长不一致')
        fx = dict(effect='illustration', op='stop')
        exit_ = [dict(plane=p, intro=[s for s in segs[p] if s[0] != 'alpha'], loop=[]) for p in sorted(segs)]
        exit_ = [m for m in exit_ if m['intro']]
        if exit_:
            fx.update(exit=exit_, exitMs=dur)
        return dict(kind='stop', fx=fx, ms=dur, blocking=bool(cursor), planes=faded, release=release)


def _lit(v, what, none=False):
    if v is _DYN or (v is None and not none) or (v is not None and type(v) is not int):
        raise _Gap(f'切入叠层的{what}不是常量')
    return v


def _plane_of(v):
    p = _lit(v, '图层号')
    if not _FIRST <= p < _FIRST + 13:
        raise _Gap(f'切入叠层使用了共用范围外的图层 {p}')
    return p


def _seg_end(s):
    return s[1] if s[2] == 1 and s[3] is not None and s[3] == s[4] else s[1] + s[2]


def _final(layer, axis):
    """The value ``axis`` ends at after the layer's intro (segments apply in list
    order), or None when no segment sets it."""
    out = None
    for s in layer.get('intro') or ():
        if s[0] == axis and s[4] is not None:
            out = s[4]
    return out


def _end_alpha(layer):
    v = _final(layer, 'alpha')
    return layer.get('alpha') if v is None else v


def _running(layer):
    """The layer's thread loop is still going (started and not yet exited)."""
    return bool(layer.get('loop')) and 'loopEnd' not in layer


def _update(cut, live):
    """A start whose arm also moves or fades planes it does not load: those planes must
    be showing in the live illustration. The result is one illustration holding the
    live layers (at the pose their intro ended on, then this arm's motions on them) and
    the newly loaded ones; the old picture leaves at once since every plane of it is
    drawn again by the new one."""
    fx = cut['fx']
    if not live or live.get('effect') != 'illustration' or live.get('op') != 'start':
        return None, '切入叠层操作的已有图层在舞台上没有可接续的叠层'
    old = live.get('layers') or []
    if any(type(layer.get('plane')) is not int for layer in old):
        return None, '舞台上的叠层图层号不确定，无法接续'
    by_plane = {layer['plane']: layer for layer in old}
    if len(by_plane) != len(old):
        return None, '舞台上的叠层有重复图层号，无法接续'
    loaded = {layer['plane'] for layer in fx['layers']}
    moved = {o['plane']: o['intro'] for o in cut['others']}
    missing = sorted(set(moved) - set(by_plane))
    if missing:
        return None, f'切入叠层操作的图层 {"/".join(map(str, missing))} 在舞台上未载入'
    if live.get('stageScale') != fx.get('stageScale'):
        return None, '换图前后的舞台缩放不一致'
    # The scale centre is set per plane: a layer carried over keeps the one it was
    # drawn with when the new picture's differs.
    own_pivot = live.get('pivot') != fx.get('pivot')
    exits = {e['plane']: e for e in cut.get('threadExit', ())}
    layers = []
    for p in sorted(set(by_plane) | loaded):
        if p in loaded:
            if _running(by_plane.get(p, {})):
                return None, f'切入叠层重新载入图层 {p} 时其上的线程循环仍在运行'
            layers.append(copy.deepcopy(next(layer for layer in fx['layers'] if layer['plane'] == p)))
            continue
        layer = copy.deepcopy(by_plane[p])
        hold = [[axis, 0, 1, v, v] for axis in ('x', 'y', 'scale')
                if (v := _final(layer, axis)) is not None]
        intro = hold + copy.deepcopy(moved.get(p, []))
        if own_pivot and 'pivot' not in layer:
            layer['pivot'] = list(live.get('pivot') or (0, 0))
        e = exits.pop(p, None)
        if _running(layer):
            # The thread keeps running across the picture change: the loop goes on in
            # phase (playback re-times its start), until this arm's ThreadExit if any.
            groups = {_GROUP[s[0]] for s in layer['loop']}
            if any(_GROUP[s[0]] in groups for s in moved.get(p, ())):
                return None, f'切入叠层与仍在运行的线程同时驱动图层 {p} 的同一属性'
            keep = {k: layer[k] for k in ('loop', 'period', 'threadBody')}
            layer.update(alpha=_end_alpha(layer), intro=intro, delay=0, carry=True, **keep)
            if e is not None:
                if e['threadBody'] != layer['threadBody']:
                    return None, f'切入叠层结束的线程不是图层 {p} 上运行的线程'
                layer.update(loopEnd=e['at'], loopKeep=e['keep'])
        else:
            if e is not None:
                return None, f'切入叠层结束的线程在图层 {p} 上没有运行'
            if layer.get('loop') and (any(s[0] == 'alpha' for s in layer['loop']) or _end_alpha(layer) != 0):
                # An ended loop left the layer where the exit caught it, which only
                # playback knows; an empty (transparent) layer shows nothing either way.
                return None, f'图层 {p} 的线程循环已结束，停留的姿态未确定，无法接续'
            for k in ('loopEnd', 'loopKeep', 'period', 'delay', 'threadBody', 'carry'):
                layer.pop(k, None)
            layer.update(alpha=_end_alpha(layer), intro=intro, loop=[])
        layers.append(layer)
    if exits:
        return None, f'切入叠层结束的线程所在图层 {"/".join(map(str, sorted(exits)))} 在舞台上未载入'
    merged = dict(fx, images=[layer['name'] for layer in layers], layers=layers,
                  introMs=max((s[1] + s[2] for layer in layers for s in layer['intro']), default=0),
                  outgoing=[dict(plane=p, intro=[['alpha', 0, 1, 0, 0]], loop=[])
                            for p in sorted(set(by_plane) | loaded)])
    out = dict(kind='start', fx=merged, ms=cut['ms'], blocking=cut['blocking'],
               planes=[layer['plane'] for layer in layers])
    out.update({k: cut[k] for k in ('tail', 'threadBodies') if k in cut})
    return out, None


def resolve(cut, live_fx):
    """(the arm as it plays on the current stage, None) or (None, why it cannot).

    The stage keeps one illustration per moment: a start replaces it and a stop fades
    it whole. A start that also moves planes already showing continues the live
    illustration (_update). Otherwise layers on planes the arm does not touch must not
    be showing, except, for a stop that releases the range, layers inside the range
    whose intro already left them transparent. A stop whose faded planes are not on the
    stage but whose release range holds every layer showing plays as that release alone
    (releaseOnly; a cleanup, the fade itself is not shown). A release at the end of a
    stop would also cut other effects on the range, which a stop alone does not do.
    """
    if cut['kind'] == 'none':
        return cut, None
    live = live_fx.get('illustration')
    if cut['kind'] == 'start' and cut.get('others'):
        # Continues the live illustration: running loops on planes it keeps go on.
        return _update(cut, live)
    threaded = [layer for layer in (live or {}).get('layers') or () if _running(layer)]
    if threaded and cut['kind'] == 'start':
        return None, '舞台上叠层的线程循环仍在运行，这次切入叠层载入新图层但没有接续或结束它'
    if threaded:
        # A looping thread on the stage keeps drawing until its ThreadExit: only a stop
        # that releases its plane and then exits that very thread body ends it.
        rel, gone = cut.get('release'), set(cut.get('threadBodies') or ())
        if cut['kind'] != 'stop' or not rel or any(
                layer.get('threadBody') not in gone or type(layer.get('plane')) is not int
                or not rel[0] <= layer['plane'] <= rel[1] for layer in threaded):
            return None, '舞台上叠层的线程循环仍在运行，这次切入叠层没有在清理后结束它'
    planes = set(cut['planes'])
    rest = [layer for layer in (live or {}).get('layers') or () if layer.get('plane') not in planes]
    if live and rest:
        if cut['kind'] == 'start':
            return None, '切入叠层载入时其他共用图层仍在显示，叠加关系未确定'
        shown = {layer.get('plane') for layer in live.get('layers') or ()}
        missing = sorted(planes - shown)
        rel = cut.get('release')
        if missing:
            if not rel or any(type(layer.get('plane')) is not int or not rel[0] <= layer['plane'] <= rel[1]
                              for layer in live.get('layers') or ()):
                return None, (f'切入叠层退场淡出的图层 {"/".join(map(str, missing))} 在舞台上未载入，'
                              '其余图层的去留未确定')
            # The fade has nothing of its own on this stage (an earlier arm could not be
            # read), but the arm ends with the range release, which leaves every layer
            # still showing empty: only that release is played, with the arm's wait.
            cut = dict(cut, fx=dict(effect='illustration', op='stop', planes=list(rel)), releaseOnly=True)
        elif not rel or any(type(layer.get('plane')) is not int or not rel[0] <= layer['plane'] <= rel[1]
                          or _end_alpha(layer) != 0 or _running(layer) for layer in rest):
            return None, '切入叠层退场只淡出部分共用图层，其余图层的去留未确定'
    if cut['kind'] == 'stop' and cut.get('release'):
        from .original_hoshi import release_planes
        hit = range(cut['release'][0], cut['release'][1] + 1)
        if any(release_planes(fx, hit) is not fx for key, fx in live_fx.items() if key != 'illustration'):
            return None, '切入叠层退场后的共用图层清理还会切掉其他画面叠层'
    return cut, None


def conflict(cut, live_fx):
    """Why the current stage cannot take this arm, or None (see resolve)."""
    return resolve(cut, live_fx)[1]


def apply(cut, live_fx):
    """The stage effects after the arm (as resolved), for the opening inheritance and
    the beat state."""
    if cut['kind'] == 'start':
        # The decoded arm is shared by every call of it; the stage state is not.
        live_fx['illustration'] = copy.deepcopy(cut['fx'])
    elif cut['kind'] == 'stop':
        live_fx.pop('illustration', None)

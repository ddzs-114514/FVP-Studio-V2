# -*- coding: utf-8 -*-
"""第二十六阶段：粒子动作（输出目标自己的原作粒子预设：开始 / 停止）。约定同后端 gui_particle / native_particles /
gui_native_preflight：
・工程里的形状固定：{id, target:'stage', type:'particle', p:{op:'start', preset:<32 位整数>, targetId:<target_id>}, dur:0, curve:2}；
  停止＝p:{op:'stop', preset:null, targetId:<同一目标>}。没有数量、速度、透明度、时长、节奏可调（curve 固定 2，不显示）。
・能不能用：health 的 scene_export_contract.generic_targets.particle（fvp-native-particles/1）＝后台已载入；缺失＝旧服务，不冒充支持。
  预设只来自选中输出目标（按现在的入口 / 编码）的 scene-export-target 回应，即 TargetCaps 已有的那一份（不另外读取、不轮询）；
  particle.target_id 必须等于回应顶层的 target_id。不硬编码游戏名、地址或预设编号。
・换了输出目标或入口：旧动作的 targetId 对不上＝写明「请重新选择」，不把同一个数字静默算成新目标的预设。
・一个当前预设：开始＝换成这个预设，停止＝清空，切场景清空。只在台词 / 等待拍；同一拍最多一个；开拍时 CG 在场或同拍有 CG 显示 /
  退场 / 构图都不行。各条分支汇合时粒子状态必须一致（desktop_route_validation）。
・舞台只写当前预设（不画粒子）。能输出＝后端按原作预设重建（新测试副本），不等于逐颗粒子状态还原，也不等于实机通过。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QGridLayout, QVBoxLayout, QWidget

import desktop_actions as A
import desktop_model as M
import desktop_target_caps as TC
from desktop_theme import CrystalButton, make_label

PT_SCHEMA = 'fvp-native-particles/1'
OPS = ('start', 'stop')
OP_LABEL = {'start': '开始', 'stop': '停止'}
LABEL_MAX = 200
RETARGET = '__retarget__'        # 编辑面板里「旧目标的值」：作者必须重新选，不沿用
CG_MIX = (('stage', 'cg'), ('stage', 'cgexit'), ('cgview', 'cgxf'))
NOTE = '按原作预设在新测试副本里重建；不是逐颗粒子状态还原，未经实机验证。'


def is_i32(v):
    return M.is_int(v) and M.PT_I32[0] <= v <= M.PT_I32[1]


def is_particle(a):
    return M.is_obj(a) and a.get('target') == 'stage' and a.get('type') == 'particle' and M.is_obj(a.get('p'))


def state_key(st):
    return None if not st else (st.get('targetId'), st.get('preset'))


def state_text(k):
    return '关' if not k else f'预设 {M.fmt_val(k[1])}'


# ---------------------------------------------------------------- 约定（纯函数）
def health_problem(x):
    """generic_targets.particle（gen_from_health 存下的原样）：''＝符合约定。"""
    if not M.is_obj(x) or x.get('schema') != PT_SCHEMA or x.get('supported') is not True:
        return f'不是 {PT_SCHEMA}'
    if x.get('operations') != list(OPS) or x.get('maximum_active_presets') != 1 or x.get('duration_ms') != 0:
        return '操作、同时预设数或时长与约定不一致'
    if x.get('target_info_required') is not True or x.get('new_test_copy_only') is not True or x.get('runtime_verified') is not False:
        return '能力声明与约定不一致'
    return ''


def target_problem(k, info):
    """输出目标回应里的 particle（supported＝true 时）：''＝符合约定。"""
    if k.get('schema') != PT_SCHEMA:
        return f'不是 {PT_SCHEMA}'
    tid = info.get('target_id')
    if not (M.is_str(tid) and 0 < len(tid) <= 128) or k.get('target_id') != tid:
        return '粒子的 target_id 与这次回应的 target_id 不一致'
    if k.get('operations') != list(OPS) or k.get('maximum_active_presets') != 1 or k.get('duration_ms') != 0:
        return '操作、同时预设数或时长与约定不一致'
    if (k.get('native_preference_respected') is not True or k.get('original_preset_rebuild') is not True
            or k.get('exact_particle_state_restore') is not False or k.get('new_test_copy_only') is not True
            or k.get('runtime_verified') is not False):
        return '能力声明与约定不一致'
    if not isinstance(k.get('presets'), list):
        return '没有预设列表'
    return ''


def presets_of(k):
    """预设列表：只留合约定的项（32 位整数 ID 不重复、名称、至少一个素材 {archive, resource}）。不改写、不补。"""
    out, seen = [], set()
    for p in k.get('presets') or []:
        if not M.is_obj(p) or not is_i32(p.get('id')) or p['id'] in seen:
            continue
        lab, assets = p.get('label'), p.get('assets')
        if not (M.is_str(lab) and lab.strip() and len(lab) <= LABEL_MAX) or not isinstance(assets, list) or not assets:
            continue
        if not all(M.is_obj(x) and M.gx_archive_ok(x.get('archive')) and M.gx_res_ok(x.get('resource')) for x in assets):
            continue
        seen.add(p['id'])
        out.append({'id': p['id'], 'label': lab.strip()})
    return out


def gate(caps):
    """选中的输出目标（按现在的入口 / 编码）能不能放粒子：{'state', 'why', 'tid', 'name', 'presets'}；state＝'ok' 才能新加 / 改。"""
    out = {'state': '', 'why': '', 'tid': None, 'name': '', 'presets': []}
    st, why = TC._health_why(caps)
    if st:
        return dict(out, state=st, why=why)
    hx = (caps['gen'] or {}).get('particle')
    if hx is None:
        return dict(out, state='oldh', why='后台还没载入粒子（旧服务）；重载后台后点「重新读取能力」')
    bad = health_problem(hx)
    if bad:
        return dict(out, state='bad', why=f'后端的粒子约定与本程序不一致（{bad}）')
    st, why, info = TC._target_why(caps)
    if st:
        return dict(out, state=st, why=why)
    nm = TC._tgt(caps).get('name') or TC._tgt(caps).get('target')
    out['name'] = nm
    k = info.get('particle')
    if not M.is_obj(k):
        return dict(out, state='oldt', why=f'「{nm}」的能力回应里还没有粒子（后台还没载入；重载后点「重新读取能力」）')
    if k.get('supported') is not True:
        msg = k.get('message') if M.is_str(k.get('message')) else ''
        return dict(out, state='no', why=f'「{nm}」不能输出粒子' + (f'：{M.trunc(msg, 60)}' if msg else ''))
    bad = target_problem(k, info)
    if bad:
        return dict(out, state='bad', why=f'「{nm}」的粒子能力回应与约定不一致（{bad}）')
    return dict(out, state='ok', tid=info['target_id'], presets=presets_of(k))


def action_why(q, g):
    """已有的粒子动作对当前输出目标的问题（g 不是 ok 时不判断，返回 ''）。"""
    if g['state'] != 'ok':
        return ''
    if q.get('targetId') != g['tid']:
        return f'这个粒子是给另一组输出目标 / 入口选的，现在是「{g["name"]}」：请重新选择预设'
    if q.get('op') == 'start' and q.get('preset') not in {p['id'] for p in g['presets']}:
        return f'预设 {M.fmt_val(q.get("preset"))} 不在「{g["name"]}」现在的预设列表里：请重新选择'
    return ''


def marker_text(st, caps):
    """舞台 / 试演上的一句（不画粒子）。"""
    g = gate(caps)
    p = next((x for x in g['presets'] if x['id'] == st.get('preset')), None) if g['state'] == 'ok' and st.get('targetId') == g['tid'] else None
    return f'粒子 · {p["label"] if p else "预设 " + M.fmt_val(st.get("preset"))}（不绘制粒子）'


# ---------------------------------------------------------------- 检查（desktop_actions.beat_problems 调用）
def _cg_mix(acts):
    return any((a.get('target'), a.get('type')) in CG_MIX for a in acts)


def problems(P, sc, b, S0, acts, add, caps=None):
    pts = [a for a in acts if is_particle(a)]
    if not pts:
        return
    g = gate(caps)
    for a in pts:
        if b.get('kind') not in ('line', 'wait'):
            add('particle-beat', a, '粒子只能放在台词或等待节拍')
        elif _cg_mix(acts) or (S0 and S0.get('cg')):
            add('particle-cg', a, '粒子不能放在显示 CG 的时候，也不能与同一拍的 CG 显示 / 退场 / 构图一起（CG 动作请另放一拍）')
        why = action_why(a['p'], g)
        if why:
            add('particle-target', a, why)


def merge_problem(states):
    """同一拍从不同路线走来时的粒子状态（state_key 的集合）：不止一种＝不一致的说明；一致＝''。"""
    if len(states) < 2:
        return ''
    shown = sorted({state_text(s) for s in states}, key=str)
    return f'分支汇合时粒子状态不一致（{" / ".join(shown)}）：请在各条分支里把粒子开 / 关成一样'


def export_problem(P, sids, caps):
    """生成前：这些场景里有粒子动作时，当前目标必须支持粒子、每拍最多一个粒子（含没展开的分支）、每个粒子都是给它选的，
    各路线（含汇合）没有粒子问题。''＝可以。只拦粒子自己的问题，其他动作的规则不变。"""
    import desktop_route_validation as RV
    import desktop_export as DX
    has = [sid for sid in sids if any(is_particle(a) for b in DX.all_beats(P.scenes[sid]) for a in b.get('actions') or [])]
    if not has:
        return ''
    g = gate(caps)
    if g['state'] != 'ok':
        return f'场景里有粒子：{g["why"]}'
    for sid in has:
        sc = P.scenes[sid]
        for b in DX.all_beats(sc):                       # 同一拍最多一个粒子（含没展开的分支；复制出的副本留在同拍时在这里拦下）
            if sum(1 for a in b.get('actions') or [] if is_particle(a)) > 1:
                return (f'场景「{M.trunc(sc.get("title") or sid, 16)}」：节拍 {P.beat_label(sc, b["id"])} 有不止一个粒子动作'
                        '（同一拍只能有一个；把多出来的移到别的节拍或删掉）')
        r = RV.scene_problems(P, sc, caps)
        if not r['ok']:
            return f'场景「{M.trunc(sc.get("title") or sid, 16)}」：{r["why"]}'
        for route in r['by_route'].values():
            msg = next((m for (code, _a, _b), m in route['probs'].items() if code.startswith('particle')), '')
            if msg:
                return f'场景「{M.trunc(sc.get("title") or sid, 16)}」：{msg}'
    return ''


# ---------------------------------------------------------------- 添加
def _existing(b):
    return next((a for a in b['actions'] if is_particle(a)), None)


def _add_block(b, S0, g):
    if _cg_mix([a for a in b['actions'] if M.is_obj(a)]):
        return '这一拍有 CG 显示 / 退场 / 构图，粒子请另放一拍'
    if S0 and S0.get('cg'):
        return 'CG 显示期间不能放粒子'
    return g['why'] if g['state'] != 'ok' else ''


def add_items(P, sc, picks, b, S0, off_route, caps):
    """背景 / CG 行的粒子项（格式同 desktop_actions.add_items）。开始＝每个预设一项（放进「粒子 · 开始」子菜单，作者自己选）。"""
    ex = _existing(b)
    base = {'group': '粒子', 'target': 'stage'}
    if ex is not None:
        return [dict(base, label='粒子', short='粒子', spec='particle', why=off_route, select=ex['id'] if not off_route else None)]
    g = gate(caps)
    why = off_route or _add_block(b, S0, g)
    items = []
    if why or not g['presets']:
        items.append(dict(base, label='粒子 · 开始', short='开始', spec='particle:start', select=None,
                          why=why or f'「{g["name"]}」没有可用的粒子预设'))
    else:
        items += [dict(base, label=f'粒子 · 开始 · {p["label"]}', short=p['label'], sub='粒子 · 开始', sub_short='开始',
                       spec=f'particle:start:{p["id"]}', why='', select=None) for p in g['presets']]
    items.append(dict(base, label='粒子 · 停止', short='停止', spec='particle:stop', why=why, select=None))
    return items


def plan_add(P, sc, picks, b, spec, caps=None):
    """新粒子动作（还没有 ID）。返回格式同 desktop_actions.plan_add；按所有分支路线检查（desktop_extra_actions.scene_check）。"""
    import desktop_extra_actions as XA

    def no(why, select=None):
        return {'ok': False, 'why': why, 'action': None, 'select': select, 'label': '', 'warn': []}
    if b['kind'] not in ('line', 'wait'):
        return no('粒子只能放在台词或等待节拍')
    ex = _existing(b)
    if ex is not None:
        return no('这一拍已经有粒子动作（同一拍只能有一个）', ex['id'])
    _T, B, S0, _ = A.beat_ctx(P, sc, picks, b)
    if B is None:
        return no('这一拍不在当前时间轴的路线上（播放不会经过），不能添加动作')
    g = gate(caps)
    why = _add_block(b, S0, g)
    if why:
        return no(why)
    parts = spec.split(':')
    op = parts[1] if len(parts) > 1 else ''
    if op == 'start':
        p = next((x for x in g['presets'] if len(parts) == 3 and str(x['id']) == parts[2]), None)
        if p is None:
            return no(f'请从「{g["name"]}」的预设列表里选一个（列表可能已经变了，可以点「重新读取能力」）')
        q, label = {'op': 'start', 'preset': p['id'], 'targetId': g['tid']}, f'添加粒子 · 开始「{M.trunc(p["label"], 16)}」'
    elif op == 'stop':
        q, label = {'op': 'stop', 'preset': None, 'targetId': g['tid']}, '添加粒子 · 停止'
    else:
        return no('未知的粒子操作')
    act = {'target': 'stage', 'type': 'particle', 'p': q, 'dur': 0, 'curve': 2}
    sc2 = copy.deepcopy(sc)
    P.beat(sc2, b['id'])['actions'].append(dict({'id': '__new__'}, **copy.deepcopy(act)))
    why = XA.scene_check(P, sc, sc2, picks, caps)
    if why:
        return no(why)
    return {'ok': True, 'why': '', 'action': act, 'select': None, 'label': label, 'warn': _merge_warn(P, sc, sc2, caps)}


def _merge_warn(P, sc, sc2, caps):
    """分支汇合时粒子不一致：编辑时照样写入（要一条条分支去加），提醒生成前改成一致。"""
    import desktop_route_validation as RV
    w = RV.soft_new(P, sc, sc2, caps)
    return [f'{w}（生成测试副本前要改成一致）'] if w else []


# ---------------------------------------------------------------- 编辑
def plan_form(P, sc, picks, a, edits, caps=None):
    """右栏表单的修改（p.op / p.preset）→ 格式同 desktop_extra_actions.plan_form_edit。targetId 由当前输出目标给出；
    目标 / 入口换了而作者没有重新选预设＝不改（不把同一个编号算成新目标的预设）。"""
    import desktop_extra_actions as XA

    def no(why, field=''):
        return {'ok': False, 'why': why, 'field': field, 'changes': [], 'label': '', 'warn': []}
    g = gate(caps)
    if g['state'] != 'ok':
        return no(g['why'], 'p.op')
    q = a['p']
    op = edits.get('p.op', q.get('op'))
    if op == RETARGET:
        op = q.get('op')
    if op not in OPS:
        return no('粒子只有「开始」和「停止」', 'p.op')
    if op == 'start':
        pr = edits.get('p.preset', q.get('preset'))
        if pr == RETARGET or ('p.preset' not in edits and q.get('targetId') != g['tid']):
            return no(f'输出目标是「{g["name"]}」：请在「预设」里重新选择（不沿用旧目标的编号）', 'p.preset')
        if pr not in {p['id'] for p in g['presets']}:
            return no(f'请从「{g["name"]}」的预设列表里选一个', 'p.preset')
        new = {'op': 'start', 'preset': pr, 'targetId': g['tid']}
    else:
        new = {'op': 'stop', 'preset': None, 'targetId': g['tid']}
    changes = [('p.' + k, v) for k, v in new.items() if k not in q or q[k] != v or type(q[k]) is not type(v)]
    if not changes:
        return dict(no(''), ok=True)
    sc2 = copy.deepcopy(sc)
    a2, _ = P.find_action(sc2, a['id'])
    for k, v in changes:
        a2['p'][k[2:]] = v
    why = XA.scene_check(P, sc, sc2, picks, caps)
    if why:
        return no(why, next(iter(edits), ''))
    return {'ok': True, 'why': '', 'field': '', 'changes': changes, 'label': '修改粒子', 'warn': _merge_warn(P, sc, sc2, caps)}


class ParticleEditor(QWidget):
    """右栏：输出到（只属于本次会话，与 CG / 点头同一个）＋「重新读取能力」，下面是操作与预设（FieldForm，tag＝form）。
    对右栏表现为一个编辑面板（committed / stateChanged / retryCaps / targetChosen 与草稿接口）。"""
    committed = Signal(object)
    stateChanged = Signal()
    retryCaps = Signal()
    targetChosen = Signal(str)

    def __init__(self, P, sc, b, a, picks, caps):
        super().__init__()
        from desktop_extra_actions import F, FieldForm
        caps = caps or dict(A.IDLE_CAPS)
        g, q = gate(caps), a['p']
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        grid = QGridLayout()
        grid.setContentsMargins(14, 0, 0, 2)
        grid.setHorizontalSpacing(8)
        grid.setColumnStretch(1, 1)
        gen = caps.get('gen') or {}
        cb = A._Combo()
        cb.addItem('（请选择输出目标）', '')
        for tid, name, ok in gen.get('targets') or []:
            cb.addItem(name + ('' if ok else '（现在不可用）'), tid)
            if not ok:
                cb.model().item(cb.count() - 1).setEnabled(False)
        cb.setCurrentIndex(max(0, cb.findData(TC._tgt(caps).get('target') or '')))
        cb.setEnabled(bool(gen.get('targets')))
        cb.activated.connect(lambda _i: self.targetChosen.emit(cb.currentData() or ''))
        again = CrystalButton('重新读取能力')
        again.clicked.connect(self.retryCaps)
        lab = make_label('输出到', 'key', px=12)
        lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(lab, 0, 0)
        grid.addWidget(cb, 0, 1)
        grid.addWidget(again, 1, 1, Qt.AlignmentFlag.AlignLeft)       # 放下一行：右栏窄时下拉不被挤掉目标名
        v.addLayout(grid)
        why = action_why(q, g) or (g['why'] if g['state'] != 'ok' else '')
        old = g['state'] == 'ok' and q.get('targetId') != g['tid']           # 换了目标 / 入口：两栏都从「旧目标的值」开始
        ops = [(o, OP_LABEL[o]) for o in OPS]
        vals = {'p.op': q.get('op'), 'p.preset': q.get('preset') if q.get('op') == 'start' else ''}
        # 开始时列表前面有「（请选择预设）」：从停止改成开始时停在这里，由作者自己选（不自动挑第一个）
        presets = [('', '（请选择预设）')] + [(p['id'], p['label']) for p in g['presets']]
        if old:
            ops.insert(0, (RETARGET, f'{OP_LABEL.get(q.get("op"), "?")}（旧目标）'))
            vals['p.op'] = RETARGET
            if q.get('op') == 'start':
                presets.insert(0, (RETARGET, f'#{M.fmt_val(q.get("preset"))}（旧目标的预设，请重新选择）'))
                vals['p.preset'] = RETARGET
        starts = lambda vv: vv['p.op'] == 'start' or (vv['p.op'] == RETARGET and q.get('op') == 'start')  # noqa: E731
        ok = g['state'] == 'ok'
        fields = [F('p.op', '操作', 'combo', opts=ops, enabled=ok),
                  F('p.preset', '预设', 'combo', opts=lambda vv: presets if starts(vv) else [('', '—')],
                    enabled=lambda vv: ok and starts(vv))]
        self.form = FieldForm('', fields, vals, note=(why + '\n' if why else '') + NOTE)
        v.addWidget(self.form)
        self.form.committed.connect(self.committed)
        self.form.stateChanged.connect(self.stateChanged)

    @property
    def rejected(self):
        return self.form.rejected

    def modified(self):
        return self.form.modified()

    def edits(self):
        return self.form.edits()

    def commit(self):
        return self.form.commit()

    def revert(self, emit=True):
        self.form.revert(emit)

    def mark(self, why, field='', emit=True):
        self.form.mark(why, field, emit)


def make_editor(P, sc, b, a, picks, caps, T=None):
    return ParticleEditor(P, sc, b, a, picks, caps)

# -*- coding: utf-8 -*-
"""第六阶段：已有的镜头 / 移动 / 表情动作的「移到上一节拍 / 移到下一节拍 / 复制 / 删除」。

规则按现行 Studio（references_current_studio.html 的 moveAction / dupAction / delAction）：
・移动只在节拍所在的那一列（beatHome 的 arr）里前后一拍，动作 ID 不变；不移出分支、不移进汇合后的共用后续、不换场景。
  本阶段目标只能是普通的台词 / 等待节拍：相邻是选项 / 文字引言 / 转场 / OP 影片 / ED 时停用并写明原因，不越过、不新建节拍。
  移过去会带来新的检查错误（那一拍同一通道已有动作、角色不在场、表情超出那一拍立绘的帧数等）时不移，写明原因。
・复制＝同一拍里加一份深拷贝：新的唯一 ID，其余字段与参数原样（含未知字段），不改对象、时长、表情，也不送到别的节拍。
  同一通道必然重复：明确提示把副本移到前 / 后节拍再使用。
・删除＝从节拍里去掉，之后选中原来的节拍。
・只有可以编辑的九种（镜头 / 移动 / 表情，第七阶段起加上入场 / 退场 / 透明度，第八阶段起加上缩放 / 景深 / 倾斜）；
  其他动作只读。每个操作是一条撤销记录（desktop_edit.EditSession）。
・入场 / 退场 / 透明度会改变后面各拍的在场状态：在场景的深拷贝上做操作，用新的时间轴沿当前路线比较检查结果。
  移动带来新问题＝不移（写明节拍与原因）；复制 / 删除＝照做，把受影响的节拍写成提示（不自动改别的动作）。
  没有展开的分支不检查。
・缩放 / 景深 / 倾斜按两拍比较（与镜头 / 移动相同）：移到那一拍会与同一角色的移动成为暂时不能同拍的组合等＝不移。
  景深改变镜头的可用倍率：移动 / 复制 / 删除后新超出范围的镜头只写成提示（不改镜头）。
・第九阶段：换装与入场 / 退场 / 透明度一样会改变后面各拍（身体与表情帧数），按路线比较：移动带来新问题（例如那一拍的表情超出
  新立绘的帧数、同一拍已有换装）＝不移；复制 / 删除＝照做，把后面受影响的节拍写成提示（不自动改表情或别的动作）。
・第十阶段：点头按两拍比较（与移动相同）：移到那一拍会与同一角色的姿态动作 / 持续运动冲突＝不移。复制＝同一拍第二个点头（重复提示）。
  CG 动作只在右栏改转场，不在这里操作。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QGridLayout, QVBoxLayout, QWidget

import desktop_actions as A
import desktop_model as M
import desktop_operation_reasons as OR
from desktop_theme import CrystalButton

OPS = ('prev', 'next', 'dup', 'del')
OP_LABEL = {'prev': '移到上一节拍', 'next': '移到下一节拍', 'dup': '复制', 'del': '删除'}
HIST_LABEL = {'prev': '动作移到上一节拍', 'next': '动作移到下一节拍', 'dup': '复制动作', 'del': '删除动作'}
MOVE_KINDS = ('line', 'wait')
READONLY_WHY = '这种动作只读'
CG_OPS_WHY = '转场节拍里的 CG 由节拍负责：这里不复制 / 移动 / 删除（改节拍的转场或「只保留动作里的转场」）'


def _find(P, sc, aid):
    a, b = P.find_action(sc, aid)
    if a is None:
        return None, None, '这个动作已经不存在（可能已被撤销）'
    if not A.editable_action(a):
        return a, b, READONLY_WHY
    if a.get('type') in M.CG_TX_OPS and b.get('kind') == 'transition':
        return a, b, CG_OPS_WHY
    return a, b, ''


def _stateful(a):
    import desktop_extra_actions as XA     # 第十九阶段：持续运动、背景、CG、声音也会改变后面各拍
    return a['type'] in A.ROUTE_TYPES or a['type'] in XA.STATEFUL


def neighbor(P, sc, b, d):
    """同一列里前（d＝−1）/ 后（d＝1）一拍。返回 (节拍或 None, 不能移过去的原因)。"""
    h = P.beat_home(sc, b['id'])
    if h is None:
        return None, '找不到这个节拍所在的位置'
    j, word, inner = h['i'] + d, '上' if d < 0 else '下', h['cb'] is not None
    if j < 0:
        return None, '这是分支里的第一拍：不能移出这条分支' if inner else '这是场景的第一拍，前面没有节拍'
    if j >= len(h['arr']):
        return None, '这是分支里的最后一拍：不能移到汇合后的共用后续' if inner else '这是场景的最后一拍，后面没有节拍'
    nb = h['arr'][j]
    if not M.is_obj(nb) or nb.get('kind') not in MOVE_KINDS:
        what = ('选项（分支）' if nb.get('kind') == 'choice' else f'「{P.beat_kind_label(nb)}」') if M.is_obj(nb) else '无效的节拍'
        lab = P.beat_label(sc, nb['id']) if M.is_obj(nb) and M.is_str(nb.get('id')) else '?'
        return nb, f'{word}一拍（节拍 {lab}）是{what}：本阶段只能移到台词 / 等待节拍，不越过它'
    return nb, ''


def _keyed(P, sc, picks, beats, caps, T):
    """检查错误按（种类, 动作, 节拍）记下：同一个动作换了节拍也算新的问题。"""
    out = {}
    for b in beats:
        for p in A.beat_problems(P, sc, picks, b, caps, T):
            out.setdefault((p['code'], p['action'], b['id']), p['msg'])
    return out


def _name(P, sc, a):
    return '镜头' if a['type'] == 'camera' else f'{P.target_name(sc, a["target"])} {M.TYPE_LABEL[a["type"]]}'


def _candidate(P, sc, aid, op, dst_id=None):
    """场景的深拷贝上做这个操作（只用来检查，不改工程）。"""
    sc2 = copy.deepcopy(sc)
    a2, b2 = P.find_action(sc2, aid)
    if op == 'dup':
        c = copy.deepcopy(a2)
        c['id'] = '__copy__'
        b2['actions'].append(c)
    else:
        b2['actions'] = [x for x in b2['actions'] if x is not a2]
        if op in ('prev', 'next'):
            P.beat(sc2, dst_id)['actions'].append(a2)
    return sc2


def _plan_extra(P, sc, picks, a, b, op, caps, label):
    """第十九阶段的种类（持续运动、背景、CG、声音）：在深拷贝上做这个操作，按所有能走到的分支路线比较
    （desktop_extra_actions.route_check → desktop_route_validation）。移动 / 删除带来新问题＝不做；复制照做并写明（副本先在同一拍）。"""
    import desktop_extra_actions as XA

    def no(why):
        return {'ok': False, 'why': why, 'dst': None, 'warn': [], 'label': ''}
    dst = b['id']
    if op in ('prev', 'next'):
        nb, why = neighbor(P, sc, b, -1 if op == 'prev' else 1)
        if why:
            return no(why)
        dst = nb['id']
    why = XA.route_check(P, sc, _candidate(P, sc, a['id'], op, dst if op in ('prev', 'next') else None), picks, caps)
    if why and op != 'dup':
        return no(f'{why}。没有{OP_LABEL[op]}')
    warn = [why, '副本先放在同一拍：请用「移到上一节拍 / 移到下一节拍」把它移到别的节拍再使用'] if why else []
    return {'ok': True, 'why': '', 'dst': dst, 'warn': warn, 'label': label}


def _plan_presence(P, sc, picks, a, b, op, caps, label, base):
    """入场 / 退场 / 透明度 / 换装：会改变后面各拍的在场状态或身体，所以在场景的深拷贝上做这个操作，用新的时间轴沿当前路线
    与现在比较检查结果（旧的两拍比较用的是改动前的状态，不准）。移动带来新问题＝不移；复制 / 删除＝照做，写明受影响的节拍。"""
    def no(why):
        return {'ok': False, 'why': why, 'dst': None, 'warn': [], 'label': ''}
    T = P.timing(sc, picks)
    on_route = T.by_id.get(b['id']) is not None
    base = base if base is not None else A.route_problems(P, sc, picks, caps)
    if op in ('del', 'dup'):
        new = A.route_new(P, sc, _candidate(P, sc, a['id'], op), picks, caps, base)
        warn = A.brief_warn(new.values())
        if op == 'dup' and any(k[0] == 'channel-dup' for k in new):
            warn.append('副本先放在同一拍：请用「移到上一节拍 / 移到下一节拍」把它移到别的节拍再使用')
        if not on_route:
            warn.append('这一拍不在当前时间轴的路线上：后面各拍的影响没有检查')
        return {'ok': True, 'why': '', 'dst': b['id'], 'warn': warn, 'label': label}
    nb, why = neighbor(P, sc, b, -1 if op == 'prev' else 1)
    if why:
        return no(why)
    if not on_route:
        what = '换装' if a['type'] == 'swap' else '入场 / 退场' if a['type'] in A.ROUTE_TYPES else M.TYPE_LABEL.get(a['type'], '这个动作')
        return no(f'这一拍不在当前时间轴的路线上：无法检查{what}对后面各拍的影响，不移动')
    cand = _candidate(P, sc, a['id'], op, nb['id'])
    if a['type'] == 'sway':                 # 持续运动：停止节拍与运动期间的限制（同节拍整理的 swayIssues）
        import desktop_beat_ops as BO
        s0 = BO.sway_issues(P, sc)
        bad = next((m for k, m in BO.sway_issues(P, cand).items() if k not in s0), '')
        if bad:
            return no(f'{bad}。没有移动')
    new = A.route_new(P, sc, cand, picks, caps, base)
    if not new:
        return {'ok': True, 'why': '', 'dst': nb['id'], 'warn': [], 'label': label}
    (code, _aid, bid), msg = next(iter(new.items()))
    if code == 'channel-dup' and bid == nb['id']:
        chs = '、'.join(A.CH_LABEL.get(c, c) for c in A.channels_of(a))
        return no(f'节拍 {P.beat_label(sc, nb["id"])} 里「{P.target_name(sc, a["target"])}」已经有占用{chs}通道的动作：'
                  '移过去会重复（一拍里同一通道只能有一个）')
    return no(f'{msg}。没有移动' + (f'（另有 {len(new) - 1} 条）' if len(new) > 1 else ''))


def plan(P, sc, picks, aid, op, caps=None, T=None, base=None):
    """不改工程，只判断能不能做。返回 {'ok', 'why', 'dst'（之后选中的节拍）, 'warn': [提示], 'label'（撤销记录名）}。
    base＝当前路线的检查结果（同一次多问几个操作时由调用方算一次传进来）。"""
    def no(why):
        return {'ok': False, 'why': why, 'dst': None, 'warn': [], 'label': ''}
    if op not in OPS:
        return no('未知的操作')
    a, b, why = _find(P, sc, aid)
    if why:
        return no(why)
    T = T or P.timing(sc, picks)
    label = f'{HIST_LABEL[op]}（{_name(P, sc, a)}）'
    if _stateful(a):
        if a['type'] not in A.ROUTE_TYPES:
            return _plan_extra(P, sc, picks, a, b, op, caps, label)
        return _plan_presence(P, sc, picks, a, b, op, caps, label, base)
    def cam(dst_id=None):     # 景深：镜头的可用倍率随在场景深变化
        return A.brief_warn(A.cam_warn(P, sc, _candidate(P, sc, aid, op, dst_id), picks, caps)) if a['type'] == 'depth' else []
    if op == 'del':
        return {'ok': True, 'why': '', 'dst': b['id'], 'warn': cam(), 'label': label}
    if op == 'dup':
        b2 = copy.deepcopy(b)
        c = copy.deepcopy(a)
        c['id'] = '__copy__'
        b2['actions'].append(c)
        before, after = _keyed(P, sc, picks, [b], caps, T), _keyed(P, sc, picks, [b2], caps, T)
        warn = [msg for k, msg in after.items() if k not in before]
        if warn:
            warn.append('副本先放在同一拍：请用「移到上一节拍 / 移到下一节拍」把它移到别的节拍再使用')
        return {'ok': True, 'why': '', 'dst': b['id'], 'warn': warn, 'label': label}
    nb, why = neighbor(P, sc, b, -1 if op == 'prev' else 1)
    if why:
        return no(why)
    src2, dst2 = copy.deepcopy(b), copy.deepcopy(nb)
    src2['actions'] = [x for x in src2['actions'] if not (M.is_obj(x) and x.get('id') == aid)]
    dst2['actions'].append(copy.deepcopy(a))
    before = _keyed(P, sc, picks, [b, nb], caps, T)
    new = [(k, msg) for k, msg in _keyed(P, sc, picks, [src2, dst2], caps, T).items() if k not in before]
    lab = P.beat_label(sc, nb['id'])
    if new and new[0][0][0] == 'channel-dup':
        ch = A.CH_LABEL.get(A.channels_of(a)[0], '')
        return no(f'节拍 {lab} 里「{P.target_name(sc, a["target"])}」已经有占用{ch}通道的动作：移过去会重复（一拍里同一通道只能有一个）')
    if new:
        return no(f'{new[0][1]}。没有移动')
    warn = []
    if a['type'] == 'camera':
        lo, hi = A.zoom_limits(A.cam_zoom_range(P, sc, picks, nb, caps, T))
        z = a['p'].get('zoom')
        if M.is_num(z) and not (lo <= z <= hi):
            warn.append(f'节拍 {lab} 可用的倍率是 {lo}–{hi}%，这个镜头的 {M.fmt_val(z)}% 超出（没有自动修改）')
    if a['type'] in A.MOTION_TYPES:
        d, lo = a.get('dur'), 0 if A.zero_dur_ok(nb, a['type']) else A.DUR_RANGE[0]
        if M.is_num(d) and not (lo <= d <= A.DUR_RANGE[1]):
            warn.append(f'节拍 {lab} 里时长要在 {lo}～{A.DUR_RANGE[1]} ms，这个动作是 {M.fmt_val(d)} ms（没有自动修改）')
    return {'ok': True, 'why': '', 'dst': nb['id'], 'warn': warn + cam(nb['id']), 'label': label}


def op_states(P, sc, picks, aid, caps=None, T=None):
    """右栏按钮 / 右键菜单用：[(操作, 文字, 不能做的原因)]；不是可以编辑的动作＝None。"""
    a, _, why = _find(P, sc, aid)
    if a is None or why:
        return None
    T = T or P.timing(sc, picks)
    base = A.route_problems(P, sc, picks, caps) if _stateful(a) else None
    return [(op, OP_LABEL[op], '' if op in ('dup', 'del') else plan(P, sc, picks, aid, op, caps, T, base)['why']) for op in OPS]


class OpsBar(QWidget):
    """右栏的「动作操作」：移到上一节拍 / 移到下一节拍 / 复制 / 删除。不能做的按钮停用，下面一行短说明，
    长原因从「查看不可用原因…」看全文（第十六阶段，desktop_operation_reasons；context＝全文面板上写的位置）。"""
    opRequested = Signal(str)

    def __init__(self, states, context=''):
        super().__init__()
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 0, 0, 4)
        v.setSpacing(4)
        g = QGridLayout()
        g.setHorizontalSpacing(6)
        g.setVerticalSpacing(4)
        self.buttons = {}
        for i, (op, label, why) in enumerate(states):
            btn = CrystalButton(label)
            btn.setEnabled(not why)
            btn.setToolTip(why or {'prev': '移到同一列的上一拍（动作 ID 不变，可撤销）',
                                   'next': '移到同一列的下一拍（动作 ID 不变，可撤销）',
                                   'dup': '在同一拍里加一份副本（新 ID，参数原样，可撤销）',
                                   'del': '从这一拍删除（可撤销；时间轴有焦点时也可以按 Delete）'}[op])
            btn.clicked.connect(lambda _c=False, o=op: self.opRequested.emit(o))
            g.addWidget(btn, i // 2, i % 2)
            self.buttons[op] = btn
        v.addLayout(g)
        items = OR.unavailable(states)
        self.reasons = OR.ReasonsBlock(items, context) if items else None
        if self.reasons is not None:
            v.addWidget(self.reasons)

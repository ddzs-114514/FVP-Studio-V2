# -*- coding: utf-8 -*-
"""第十一阶段：场景内（普通节拍）的「原作遮罩」转场。

・作者格式：转场节拍 {kind: 'transition', method: 'mask', mask: 输出目标目录里的遮罩 ID, dur: 100～3000}；
  不填后端的内部元数据（native_mask_transitions 等），不按 dissNN 的名字猜方向，也不把一个游戏的编号套到另一个游戏。
・右栏：已有的转场节拍可以改方式（原有 6 种＋原作遮罩）、遮罩与时长；等待节拍可以就地改成原作遮罩转场（同拍动作保留，
  不另建第二个转场节拍）。
・同拍换背景必须直接切换（0 ms）：背景渐变与整幕遮罩共用一个画面通道。有渐变时不悄悄删改，说明原因并拒绝；
  作者明确点「背景改为直接切换并设为原作遮罩」才一起改（一条撤销记录）。
・能力按「输出到」的游戏：health 的 same_beat.transition_methods 有 mask＝后台已载入；目标回应的 screen_transition
  （methods 有 mask、mask_dissolve_supported、masks）与 chapter-transition-catalog 都有的遮罩才列出。与 CG 是否支持无关。
  读取中 / 未载入 / 读取失败 / 不支持分开写；工程里已有的值能力没有确认时原样保留，只有作者自己改才写入。
・空的遮罩拍＝当前画面到当前画面（不会变黑）。二维预览不模拟遮罩画面（写明后直接切换）。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

import desktop_actions as A          # 只在调用时取属性（互相引用）
import desktop_cg_nod as CN
import desktop_model as M
import desktop_target_caps as TC
from desktop_theme import CrystalButton

STM_DEFAULT_MS = 800
STM_SAME_BEAT = ('move', 'scale', 'depth', 'tilt', 'expr', 'fade', 'enter', 'exit', 'camera', 'bgblur', 'swap', 'bg',
                 'bgm', 'se', 'cg', 'cgexit', 'cgxf')     # 后端同拍约定里有的（CG 走 CG 转场的路径）
METHOD_HINT = {'black_out': '（保持黑屏）', 'white_out': '（保持白屏）', 'black_return': '（完整一次）', 'white_return': '（完整一次）',
               'mask': '…'}


def is_bg(a):
    return M.is_obj(a) and a.get('target') == 'stage' and a.get('type') == 'bg'


def fading_bgs(b):
    return [y for y in b['actions'] if is_bg(y) and M.is_num(y.get('dur')) and y['dur'] > 0]


# ---------------------------------------------------------------- 检查（desktop_actions.beat_problems 调用）
def problems(P, sc, b, acts, add):
    if b.get('kind') != 'transition':
        return
    n = P.beat_label(sc, b['id'])
    if b.get('method') == 'mask':
        for y in fading_bgs(b):
            add('stm-bg-dur', y, f'原作遮罩节拍里换背景必须直接切换（0 ms）：背景渐变 {M.fmt_val(y["dur"])} ms 与整幕遮罩共用一个画面通道')
        for y in acts:
            if y.get('type') not in STM_SAME_BEAT:
                add('stm-other', y, f'「{P.target_name(sc, y.get("target"))}」的{M.TYPE_LABEL.get(y.get("type"), "动作")}：'
                                    '后端没有声明可以与原作遮罩同拍（请放到前后的节拍）')
    elif 'mask' in b:
        add('stm-extra', None, f'转场方式不是原作遮罩，却带有 mask 字段（节拍 {n}；原样保留，生成时会被拒绝）')


# ---------------------------------------------------------------- 修改（纯数据）
def _fail(why, field=''):
    return {'ok': False, 'why': why, 'field': field, 'changes': [], 'act_changes': [], 'label': ''}


def plan_beat(P, sc, picks, b, edits, caps=None, T=None):
    """edits：method（转场节拍的方式；等待节拍只能是 '' / mask）、mask、dur、bg0（作者明确要把同拍的背景渐变改成直接切换）。
    返回 {'ok', 'why', 'field', 'changes': [(节拍字段, 值)，'-名'＝去掉], 'act_changes': [(动作 ID, [(键, 值)])], 'label'}。"""
    bad = [f for f in edits if f not in ('method', 'mask', 'dur', 'bg0')]
    if bad:
        return _fail(f'转场没有字段 {bad[0]}', bad[0])
    kind = b.get('kind')
    if kind not in ('wait', 'transition'):
        return _fail('只有转场节拍与等待节拍可以在这里设置整幕转场')
    if 'originalWait' in b:
        if edits.keys() - {'dur'}:
            return _fail('此处只能调整原作等待时长。', 'dur')
        dur, why = A._int_in(edits.get('dur', b['dur']), 1, 60000, '等待时长', ' ms')
        if why:
            return _fail(why, 'dur')
        return dict(ok=True, why='', field='', changes=[] if dur == b['dur'] else [('dur', dur)],
                    act_changes=[], label='修改等待时长')
    if 'originalFade' in b and edits.get('method', b.get('method')) != b.get('method'):
        return _fail('此处沿用原作淡入淡出方式，可以调整时长。', 'method')
    m0 = b.get('method') if kind == 'transition' else ''
    m = edits.get('method', m0) or ''
    changes, act_changes = [], []
    if kind == 'wait':
        if not m:
            return {'ok': True, 'why': '', 'field': '', 'changes': [], 'act_changes': [], 'label': ''}
        if m != 'mask':
            return _fail('等待节拍在这里只能改成原作遮罩转场（其他转场请用转场节拍）', 'method')
        changes.append(('kind', 'transition'))
    if m not in M.TRANS_LABEL:
        return _fail('转场方式只能是黑场淡出、白场淡出、淡入恢复、黑场过渡、白场过渡、溶解或原作遮罩', 'method')
    if m != m0:
        changes.append(('method', m))
    if m == 'mask':
        g = TC.stm_gate(caps)
        mk = edits.get('mask', b.get('mask') if m0 == 'mask' else None)
        if m0 != 'mask' or mk != b.get('mask'):      # 新选的遮罩：只能是输出目标目录里的（已有的值不动就原样保留）
            if g['state'] != 'ok':
                return _fail(g['why'], 'method')
            if mk not in {x['id'] for x in g['masks']}:
                return _fail('请从输出目标的遮罩目录里选一个遮罩' + (f'（{g["mask_why"]}）' if g['mask_why'] else ''), 'mask')
        if mk != b.get('mask'):
            changes.append(('mask', mk))
        d0 = b.get('dur') if kind == 'transition' and M.is_int(b.get('dur')) and M.TX_MIN <= b['dur'] <= M.TX_MAX else STM_DEFAULT_MS
        d, why = A._int_in(edits.get('dur', d0), M.TX_MIN, M.TX_MAX, '时长', ' ms')
        if why:
            return _fail(why, 'dur')
        if not M.num_eq(b.get('dur'), d):
            changes.append(('dur', d))
        bgs = fading_bgs(b)
        if bgs and edits.get('bg0'):
            # 作者明确选择：同拍背景渐变改成直接切换。节拍字段没有别的变化（已经是这个遮罩）时也照样计划（一条撤销记录）
            act_changes = [(y['id'], [('dur', 0)]) for y in bgs]
        elif bgs and changes:
            return _fail(f'同拍的「切换背景」是 {M.fmt_val(bgs[0]["dur"])} ms 渐变：背景渐变与整幕遮罩共用一个画面通道，不能叠加。'
                         '没有修改；要改请点「背景改为直接切换并设为原作遮罩」（明确操作，可撤销）', 'method')
    else:
        if 'mask' in b:
            changes.append(('-mask', None))
        if 'dur' in edits:
            lo, hi = (1, 60000) if b.get('originalPrelude') else (M.TX_MIN, M.TX_MAX)
            d, why = A._int_in(edits['dur'], lo, hi, '时长', ' ms')
            if why:
                return _fail(why, 'dur')
            if not M.num_eq(b.get('dur'), d):
                changes.append(('dur', d))
    label = ('改成原作遮罩转场' if kind == 'wait' else f'修改转场（{M.TRANS_LABEL[m]}）' if changes else
             '原作遮罩节拍：同拍背景改为直接切换')
    out = {'ok': True, 'why': '', 'field': '', 'changes': changes, 'act_changes': act_changes, 'label': label}
    if not changes and not act_changes:
        return out
    b2 = apply_beat_changes(copy.deepcopy(b), changes, act_changes)
    new = A.new_problems(A.beat_problems(P, sc, picks, b, caps, T), A.beat_problems(P, sc, picks, b2, caps, T))
    if new:
        return _fail(new[0]['msg'] + '。没有修改', 'method')
    return out


def apply_beat_changes(b, changes, act_changes=()):
    for k, v in changes:
        if k.startswith('-'):
            b.pop(k[1:], None)
        else:
            b[k] = v
    for aid, ch in act_changes:
        a = next(x for x in b['actions'] if M.is_obj(x) and x.get('id') == aid)
        for k, v in ch:
            a[k] = v
    return b


# ---------------------------------------------------------------- 右栏
class StageMaskEditor(CN._Panel):
    """转场节拍 / 等待节拍的「整幕转场」一节。草稿规则同动作面板（应用修改＝一条撤销记录；切换选择时有效的先应用、无效的拦下）。"""

    def __init__(self, P, sc, b, picks, caps, T=None):
        QWidget.__init__(self)
        self.P, self.sc, self.b, self.a, self.picks = P, sc, b, None, picks
        self.caps = caps or dict(A.IDLE_CAPS)
        self.T = T or P.timing(sc, picks)
        self.typ = 'beat'
        self.rejected = ''
        self._touched, self._orig, self._w, self._segs = set(), {}, {}, {}
        self.thumbs = None
        self.setStyleSheet(A.EDITOR_QSS)
        self._v = QVBoxLayout(self)
        self._v.setContentsMargins(0, 0, 0, 0)
        self._v.setSpacing(4)
        self.gate = TC.stm_gate(self.caps)
        self._build()
        self.revert(emit=False)

    def _build(self):
        b, g = self.b, self.gate
        mc = A._Combo()
        if b['kind'] == 'wait':
            mc.addItem('不改（保持「等待动作完成」节拍）', '')
        for k, lab in M.TRANS_LABEL.items():
            if b['kind'] == 'wait' and k != 'mask':
                continue
            why = '' if k != 'mask' or g['state'] == 'ok' or b.get('method') == 'mask' else g['why']
            mc.addItem(('改成' if b['kind'] == 'wait' else '') + lab + METHOD_HINT.get(k, '') + (f'（{why}）' if why else ''), k)
            if why:
                mc.model().item(mc.count() - 1).setEnabled(False)
                mc.setItemData(mc.count() - 1, why, Qt.ItemDataRole.ToolTipRole)
        mc.setEnabled('originalFade' not in b)
        mc.activated.connect(lambda _i: self._on_method())
        self._w['method'] = mc
        kc = A._Combo()
        for it in g['masks']:
            kc.addItem(f'{it["label"]} · {it["id"]}', it['id'])
        cur = b.get('mask') if b.get('method') == 'mask' else None
        if cur is not None and kc.findData(cur) < 0:
            kc.addItem(f'{M.fmt_val(cur)}（输出目标的目录里没有 / 能力未确认：保留原值）', cur)
        kc.activated.connect(lambda _i: (self._touch('mask'), self._show_thumb()))
        self._w['mask'] = kc
        self.thumb_lab = QLabel()
        self.mask_note, self.dur_hint = CN._wrap(''), CN._wrap('')
        self._grid('整幕转场' if b['kind'] == 'transition' else '整幕转场（可选）',
                   [('方式', mc), ('遮罩', kc), ('', self.thumb_lab), ('', self.mask_note),
                    ('时长', A._row(self._num('dur', 100, ' ms'))), ('', self.dur_hint)])
        self.bg_box = self._notes_box()
        self.notes = self._notes_box()
        self._target_section('场景内原作遮罩')
        self._foot()

    def set_thumbs(self, fn):
        self.thumbs = fn
        self._show_thumb()

    def revert(self, emit=True):
        b = self.b
        m = b.get('method') if b['kind'] == 'transition' else ''
        self._orig = {'method': m, 'mask': b.get('mask') if m == 'mask' else None,
                      'dur': b.get('dur') if b['kind'] == 'transition' else None}
        bl = [QSignalBlocker(w) for w in self._w.values()]
        try:
            self._w['method'].setCurrentIndex(max(0, self._w['method'].findData(m)))
            kc = self._w['mask']
            kc.setCurrentIndex(max(0, kc.findData(self._orig['mask'])))
            A.ActionEditor._show_num(self._w['dur'], b.get('dur') if b['kind'] == 'transition' else STM_DEFAULT_MS)
        finally:
            for x in bl:
                x.unblock()
        self._touched.clear()
        self.mark(None, emit=False)
        self._fill_notes()
        self._refresh(emit=emit)

    def value(self, f):
        if f == 'method':
            return self._w['method'].currentData() or ''
        if f == 'mask':
            return self._w['mask'].currentData() if self.value('method') == 'mask' else self._orig['mask']
        return self._w['dur'].value()

    def edits(self):
        out = super().edits()
        if out.get('method') == 'mask' and 'mask' not in out:
            out['mask'] = self._w['mask'].currentData()
        if self.b['kind'] == 'wait' and out.get('method') == 'mask':
            out.setdefault('dur', self._w['dur'].value())
        if self.b['kind'] == 'wait' and not self.value('method'):
            return {}
        return out

    def _on_method(self):
        self._touch('method')
        self._show_thumb()

    def _show_thumb(self):
        m = self._w['mask'].currentData() if self.value('method') == 'mask' else None
        e = self.thumbs(m) if (m and callable(self.thumbs)) else None
        if e and e.get('state') == 'ok' and e.get('pix') is not None:
            self.thumb_lab.setPixmap(e['pix'].scaledToHeight(min(90, e['pix'].height())))
            self.thumb_lab.setToolTip('原作遮罩图（不是转场后的画面）')
        else:
            self.thumb_lab.clear()
            self.thumb_lab.setText('读取遮罩缩略图…' if e and e.get('state') == 'loading' else
                                   f'缩略图读不到：{e.get("why")}' if e else '')

    def _bg0(self):
        """作者明确选择：同拍的背景渐变改成直接切换（0 ms），并把这个节拍设为原作遮罩（一条撤销记录）。"""
        ed = dict(self.edits(), bg0=True)      # 草稿里改过的方式 / 遮罩 / 时长一起应用；已经是这个遮罩时只改同拍背景
        self.rejected = ''
        self.committed.emit(ed)
        if not self.rejected:
            self._touched.clear()
            self.mark(None)

    def _refresh(self, emit=True):
        m = self.value('method')
        self._w['mask'].setEnabled(m == 'mask' and self._w['mask'].count() > 0)
        self._w['dur'].setEnabled(bool(m))
        g = self.gate
        self.mask_note.setText('' if m != 'mask' else (g['mask_why'] or g['why'] if g['state'] != 'ok' or g['mask_why'] else
                               '缩略图是原作遮罩图本身；名称不代表方向，也不代表游戏里的转场画面已核对。'))
        native = self.b.get('originalPrelude') and m != 'mask'
        self.dur_hint.setText('' if not m else '1～60000 ms' if native else f'{M.TX_MIN}～{M.TX_MAX} ms')
        bgs = fading_bgs(self.b)
        while self.bg_box.count():
            it = self.bg_box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        if m == 'mask' and bgs:
            self.bg_box.addWidget(CN._wrap(f'同拍的「切换背景」现在是 {M.fmt_val(bgs[0]["dur"])} ms 渐变：原作遮罩节拍里换背景必须直接切换'
                                           '（0 ms），背景渐变与整幕遮罩共用一个画面通道。不会悄悄改；', 'warn'))
            fix = CrystalButton('背景改为直接切换并设为原作遮罩')
            fix.setToolTip('同拍的背景渐变改成 0 ms，并应用这里的遮罩与时长（一条撤销记录）')
            fix.clicked.connect(self._bg0)
            self.bg_box.addWidget(A._row(fix))
        self._status(emit)

    def _fill_notes(self):
        box = self.notes
        while box.count():
            it = box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        P, sc, b, g = self.P, self.sc, self.b, self.gate

        def note(text, role='dim'):
            box.addWidget(CN._wrap(text, role))
        if b['kind'] == 'wait':
            note('改成原作遮罩＝这一拍就地变成转场节拍，同拍的动作保留。')
        note('原作遮罩：同拍先换好背景 / 角色，再由遮罩揭开；同拍换背景必须直接切换（0 ms）。')
        if g['state'] != 'ok':
            note(f'能力：{g["why"]}。' + ('工程里已有的遮罩原样保留。' if b.get('method') == 'mask' else '现在不能新设原作遮罩。'), 'warn')
        else:
            note(f'能力：可用原作遮罩 {len(g["masks"])} 个。')
        if b.get('method') == 'mask' and b.get('mask') not in {x['id'] for x in g['masks']}:
            note(f'工程里的遮罩「{M.fmt_val(b.get("mask"))}」不在输出目标的目录里（或能力未确认）：原样保留，作者自己改才写入。', 'warn')
        for p in A.beat_problems(P, sc, self.picks, b, self.caps, self.T):
            if p['code'].startswith('stm-'):
                note('检查：' + p['msg'], 'warn')
        note('试演：原作遮罩不模拟（直接切换）。')

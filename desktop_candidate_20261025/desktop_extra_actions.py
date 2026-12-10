# -*- coding: utf-8 -*-
"""第十九阶段：剩下的动作（持续运动、背景、背景模糊、CG 显示 / 退场 / 构图、音乐、音效）与台词配音的编辑和添加；
右栏用的通用表单 FieldForm（节拍、场景、工程设置的表单也用它）。

・只编辑工程里已有的数据：背景 / CG / 声音只从本工程已登记的素材里选（不导入、不扫描、不下载、不登记）。
  第二十二阶段：音乐 / 音效动作与台词配音旁有「试听」（desktop_media，只在作者点击时发声，不改工程）。
・检查不另写规则：改动先做在深拷贝上，用载入检查（desktop_model.check_project_doc，不放宽）、持续运动检查（swayIssues）
  与当前路线的动作检查（desktop_actions.route_new）比较，出现新的问题＝不写入，原因写回表单那一栏。
・CG 动作的转场仍由 desktop_cg_nod 的面板负责（谁负责转场、能力判断不变）；这里只加 CG 本身的参数。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QSizePolicy, QSpinBox,
                               QVBoxLayout, QWidget)

import desktop_actions as A
import desktop_edit as E
import desktop_media as MED
import desktop_model as M
from desktop_theme import CrystalButton, make_label

STAGE_TYPES = ('bg', 'bgblur', 'cg', 'cgexit', 'cgxf')
AUDIO_TYPES = ('bgm', 'se')
EXTRA_TYPES = ('sway',) + STAGE_TYPES + AUDIO_TYPES + ('particle',)     # 粒子（第二十六阶段）：细节在 desktop_particles
STATEFUL = EXTRA_TYPES          # 会改变后面各拍的舞台 / 声音状态：移动时沿当前路线比较
ADD_LABEL = {'bg': '切换背景', 'bgblur': '背景模糊', 'cg': '显示 CG', 'cgexit': 'CG 退场', 'cgxf': 'CG 构图',
             'bgm:play': '音乐 · 播放', 'bgm:stop': '音乐 · 停止', 'se:play': '音效 · 播放', 'sway': '持续运动'}


def is_extra(a):
    return (M.is_obj(a) and M.is_obj(a.get('p')) and (a.get('type') in EXTRA_TYPES
            or (a.get('type') == 'tint' and 'originalActorColor' in a)
            or (a.get('type') == 'stageFx' and 'originalOverlay' in a)
            or (a.get('type') == 'stageFx' and 'originalShake' in a and a['p'].get('effect') == 'shake')
            or (a.get('type') == 'stageFx' and 'originalLight' in a and a['p'].get('effect') == 'halo'
                and a['p'].get('images') != ['EF_e08_C'])))


# ---------------------------------------------------------------- 素材选项（只列本工程已登记的）
def graphic_opts(P, kind):
    out = []
    for aid in list(M.BUILTIN_ASSETS) + list(P.external_graphics):
        g = P.asset(aid)
        if g and g['kind'] == kind:
            out.append((aid, f'{g["name"]}（示意）' if g['builtin'] else g['res']))
    return out


def audio_opts(P, kind):
    return [(k, d.get('name') or k) for k, d in P.audio_assets.items() if M.is_obj(d) and d.get('kind') == kind]


def _with_current(opts, cur, none=None):
    out = ([('', none)] if none else []) + list(opts)
    if cur not in (None, '') and all(v != cur for v, _ in out):
        out.append((cur, f'「{cur}」（参照断开）'))
    return out


# ---------------------------------------------------------------- 通用表单
def F(key, label, kind, **kw):
    return dict(kw, key=key, label=label, kind=kind)


def _val(f, vals):
    return f(vals) if callable(f) else f


class _NoWheelSpin(QSpinBox):
    def wheelEvent(self, e):
        e.ignore()


class FieldForm(QWidget):
    """右栏表单：标签＋输入；「应用修改」/「还原」；有效的才写入，无效的原因写在那一栏下面、草稿留着。
    与 desktop_actions.ActionEditor 相同的接口（committed / stateChanged / retryCaps、modified / commit / revert / mark / rejected），
    所以右栏的草稿保护照旧。committed 发出 {字段: 新值, '_kind': tag}。"""
    committed = Signal(object)
    stateChanged = Signal()
    retryCaps = Signal()

    def __init__(self, title, fields, values, tag='form', note='', extra=None):
        super().__init__()
        self.tag, self.fields, self.rejected = tag, fields, ''
        self._orig = dict(values)
        self._w, self._row_lab, self._touched = {}, {}, set()
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 0, 0, 4)
        v.setSpacing(4)
        if title:
            v.addWidget(make_label(title, 'key', px=12, bold=True))
        g = QGridLayout()
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(4)
        g.setColumnStretch(1, 1)
        for i, f in enumerate(fields):
            k = f['key']
            lab = make_label(f['label'], 'key', px=12)
            lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            w = self._make(f)
            self._w[k], self._row_lab[k] = w, lab
            g.addWidget(lab, i, 0)
            g.addWidget(w, i, 1)
        v.addLayout(g)
        if extra is not None:                    # 表单下方的附加一行（例如声音的「试听」）
            v.addWidget(extra)
        if note:
            v.addWidget(make_label(note, 'dim', px=11, wrap=True))
        self.err = make_label('', 'err', px=11, wrap=True)
        self.err.setTextFormat(Qt.TextFormat.PlainText)
        self.err.hide()
        v.addWidget(self.err)
        self.btn_apply = CrystalButton('应用修改', primary=True)
        self.btn_apply.clicked.connect(self.commit)
        self.btn_revert = CrystalButton('还原')
        self.btn_revert.clicked.connect(lambda: self.revert())
        row = QHBoxLayout()
        row.addWidget(self.btn_apply)
        row.addWidget(self.btn_revert)
        row.addStretch(1)
        v.addLayout(row)
        self.revert(emit=False)

    def _make(self, f):
        k, kind = f['key'], f['kind']
        if kind == 'combo':
            w = A._Combo()
            w.activated.connect(lambda _i, kk=k: self._touch(kk))
        elif kind == 'int':
            w = _NoWheelSpin()
            w.setSingleStep(f.get('step', 1))
            w.valueChanged.connect(lambda _v, kk=k: self._touch(kk))
        elif kind == 'check':
            w = QCheckBox(f.get('text', ''))
            w.toggled.connect(lambda _v, kk=k: self._touch(kk))
        elif kind == 'text':
            w = QPlainTextEdit()
            w.setMaximumHeight(f.get('h', 90))
            w.textChanged.connect(lambda kk=k: self._touch(kk))
        else:
            w = QLineEdit()
            w.textEdited.connect(lambda _t, kk=k: self._touch(kk))
            w.returnPressed.connect(self.commit)
        w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed if kind != 'text' else QSizePolicy.Policy.Preferred)
        w.setMinimumWidth(60)
        return w

    # ---- 值
    def value(self, k):
        w = self._w[k]
        kind = next(f['kind'] for f in self.fields if f['key'] == k)
        if kind == 'combo':
            return w.currentData()
        if kind == 'int':
            return w.value()
        if kind == 'check':
            return w.isChecked()
        if kind == 'text':
            return w.toPlainText()
        return w.text()

    def values(self):
        return {f['key']: self.value(f['key']) for f in self.fields}

    def _set(self, f, v, vals):
        w, kind = self._w[f['key']], f['kind']
        w.blockSignals(True)
        try:
            if kind == 'combo':
                w.clear()
                for d, lab in _val(f.get('opts', []), vals):
                    w.addItem(lab, d)
                i = w.findData(v)
                if i < 0:
                    w.addItem(f'「{M.fmt_val(v)}」', v)
                    i = w.count() - 1
                w.setCurrentIndex(i)
            elif kind == 'int':
                lo, hi = _val(f.get('lo', 0), vals), _val(f.get('hi', 100000), vals)
                iv = int(v) if M.is_num(v) else 0
                w.setRange(min(lo, iv), max(hi, iv))        # 已有的值超出范围时照原样显示（不悄悄夹到范围内；改了才检查）
                w.setSuffix(_val(f.get('suffix', ''), vals))
                w.setValue(iv)
            elif kind == 'check':
                w.setChecked(bool(v))
            elif kind == 'text':
                w.setPlainText(v or '')
            else:
                w.setText('' if v is None else str(v))
        finally:
            w.blockSignals(False)

    def _refresh(self, normalize=False):
        """依赖别的栏的选项 / 范围 / 可用性（例如持续运动换了方式，方向与幅度跟着变）。
        normalize＝作者刚改了别的栏：依赖栏原来的值在新的选项 / 范围里不成立时，明确改成第一个有效值 / 夹到范围内，
        并算作这一栏的修改（显示的值＝检查与写入的值）。只是显示（还原、刚打开）时不改已有的值。"""
        vals = self.values()
        for f in self.fields:
            dyn = callable(f.get('opts')) or callable(f.get('lo')) or callable(f.get('hi')) or callable(f.get('suffix'))
            if dyn:
                k, v = f['key'], vals[f['key']]
                if normalize:
                    if f['kind'] == 'combo':
                        opts = [d for d, _l in _val(f.get('opts', []), vals)]
                        if opts and v not in opts:
                            v = opts[0]
                    elif f['kind'] == 'int' and M.is_num(v):
                        v = min(max(v, _val(f.get('lo', 0), vals)), _val(f.get('hi', 100000), vals))
                    if v != vals[k]:
                        self._touched.add(k)
                        vals[k] = v
                self._set(f, v, vals)
            en = _val(f.get('enabled', True), vals)
            self._w[f['key']].setEnabled(bool(en))

    def _touch(self, k):
        self._touched.add(k)
        if self.rejected:
            self.mark(None, emit=False)
        self._refresh(normalize=True)
        self.stateChanged.emit()

    def edits(self):
        out = {}
        for k in sorted(self._touched):
            v = self.value(k)
            if v != self._orig.get(k) and not (self._orig.get(k) is None and v == ''):
                out[k] = v
        return out

    def modified(self):
        return bool(self.edits())

    def commit(self):
        e = self.edits()
        if not e:
            return True
        self.rejected = ''
        self.committed.emit(dict(e, _kind=self.tag))
        return not self.rejected

    def revert(self, emit=True):
        vals = dict(self._orig)
        for f in self.fields:
            self._set(f, vals.get(f['key']), vals)
        self._touched.clear()
        self.mark(None, emit=False)
        self._refresh()
        if emit:
            self.stateChanged.emit()

    def mark(self, why, field='', emit=True):
        self.rejected = why or ''
        self.err.setText(f'没有写入：{why}' if why else '')
        self.err.setVisible(bool(why))
        for k, lab in self._row_lab.items():
            lab.setStyleSheet('color: #ff9d92;' if why and k == field else '')
        if emit:
            self.stateChanged.emit()


# ---------------------------------------------------------------- 检查（深拷贝上做改动，比较新增的问题）
def route_check(P, sc, sc2, picks, caps):
    """持续运动问题（还没选停止节拍除外）与所有能走到的分支路线上新增的动作检查问题（desktop_route_validation，同节拍整理；
    原有的问题不算、不修；路线超过上限＝不能逐条检查，不改并写明）。第一条说明；没有＝''。"""
    import desktop_beat_ops as BO
    import desktop_route_validation as RV
    s0 = BO.sway_issues(P, sc)
    bad = next((m for k, m in BO.sway_issues(P, sc2).items() if k not in s0 and k[1] != 'nostop'), '')
    return bad or RV.new_on_routes(P, sc, sc2, caps, picks)[0]


def apply_changes(a, changes):
    """desktop_edit.edit_action 的改法（'-p.名'＝去掉、'p.名'＝改 p、其他＝改动作本身），用在候选副本上。"""
    for k, v in changes:
        if k.startswith('-p.'):
            a['p'].pop(k[3:], None)
        elif k.startswith('p.'):
            a['p'][k[2:]] = v
        else:
            a[k] = v


def scene_check(P, sc, sc2, picks, caps):
    """sc2＝场景 sc 的改动版本。新的载入错误 → route_check。第一条说明；没有＝''。"""
    data2 = dict(P.data)
    data2['scenes'] = dict(P.data['scenes'])
    data2['scenes'][sc['id']] = sc2
    seen = {m for _p, m in E.doc_errors(P.data)}
    bad = next((m for _p, m in E.doc_errors(data2) if m not in seen), '')
    return bad or route_check(P, sc, sc2, picks, caps)


# ---------------------------------------------------------------- 表单的栏
def _plays(op):
    return op in ('play', 'restart')


def stop_opts(P, sc, b):
    h = P.beat_home(sc, b['id'])
    out = [('', '还没选')]
    if h:
        out += [(x['id'], f'节拍 {P.beat_label(sc, x["id"])} · {P.beat_kind_label(x)}') for x in h['arr'][h['i'] + 1:] if M.is_obj(x)]
    return out


def form_for(P, sc, b, a):
    """这种动作的表单 (栏, 现在的值)；值的键：'p.名' 或 'dur'。"""
    ty, q = a['type'], a['p']
    vals = {'p.' + k: v for k, v in q.items()}
    vals['dur'], vals['curve'] = a.get('dur'), a.get('curve')
    curve = F('curve', '节奏', 'combo', opts=list(M.CURVE_LABEL.items()), enabled=lambda v: (v.get('dur') or 0) > 0)
    if ty == 'tint':
        return [F('p.' + k, label, 'int', lo=0, hi=200, suffix='%') for k, label in zip('rgb', '红绿蓝')], vals
    if ty == 'stageFx' and 'originalOverlay' in a:
        fields = [F('dur', '入场时长' if q['op'] == 'start' else '退场时长',
                    'int', lo=1, hi=6000, step=50, suffix=' ms')]
        if q['effect'] == 'lightPlane' and q['op'] == 'start':
            fields.append(F('p.pulse', '循环缩放', 'combo', opts=[(True, '开启'), (False, '关闭')]))
        return fields, vals
    if ty == 'stageFx' and q['effect'] == 'shake':
        return [F('p.axis', '方向', 'combo', opts=list(enumerate(M.SHAKE_DIR))),
                F('p.intensity', '强度', 'combo', opts=list(enumerate(('轻', '中', '强', '极强')))),
                F('p.cycles', '次数', 'int', lo=1, hi=100),
                F('p.stepMs', '单步', 'int', lo=1, hi=500, suffix=' ms'),
                F('p.decay', '', 'check', text='逐次减弱')], vals
    if ty == 'stageFx':
        fields = [F('dur', '渐入' if q['op'] == 'start' else '渐出', 'int',
                    lo=1, hi=A.DUR_RANGE[1], step=50, suffix=' ms')]
        if q['op'] == 'start':
            fields.extend([F('p.pulse', '循环缩放', 'combo', opts=[(True, '开启'), (False, '关闭')]),
                           F('p.additive', '叠加方式', 'combo', opts=[(False, '正常'), (True, '加亮')])])
        return fields, vals
    if ty == 'sway':
        ax = lambda v: M.SWAY_AX.get(v['p.axis']) or M.SWAY_AX['r']  # noqa: E731
        fields = [F('p.axis', '方式', 'combo', opts=list(M.SWAY_LABEL.items())),
                  F('p.dir', '方向', 'combo', opts=lambda v: [(d, M.SWAY_DIR[d]) for d in ax(v)['dirs']]),
                  F('p.amp', '幅度', 'int', lo=lambda v: ax(v)['amp'][0], hi=lambda v: ax(v)['amp'][1],
                    suffix=lambda v: ' °' if v['p.axis'] == 'r' else ' px'),
                  F('p.periodMs', '一次往复', 'int', lo=M.SWAY_PERIOD[0], hi=M.SWAY_PERIOD[1], step=4, suffix=' ms'),
                  F('p.stopBeat', '停止节拍', 'combo', opts=stop_opts(P, sc, b))]
        return fields, vals
    if ty == 'bg':
        return [F('p.bg', '背景', 'combo', opts=_with_current(graphic_opts(P, 'bg'), q.get('bg'))),
                F('dur', '渐变', 'int', lo=0, hi=A.DUR_RANGE[1], step=100, suffix=' ms'), curve], vals
    if ty == 'bgblur':
        return [F('p.amount', '模糊强度', 'int', lo=0, hi=100),
                F('dur', '渐变', 'int', lo=0, hi=A.DUR_RANGE[1], step=100, suffix=' ms'), curve], vals
    if ty == 'cg':
        return [F('p.cg', 'CG', 'combo', opts=_with_current(graphic_opts(P, 'cg'), q.get('cg')))], vals
    if ty == 'cgexit':
        return [F('p.color', '退场颜色', 'combo', opts=[('black', '黑'), ('white', '白')])], vals
    if ty == 'cgxf':
        if a.get('originalCgFrame') is not None:
            curve = F('curve', '节奏', 'combo', opts=[*M.CURVE_LABEL.items(), (4, '原作缓入缓出')],
                      enabled=lambda v: (v.get('dur') or 0) > 0)
        return [F('p.s', '缩放', 'int', lo=10, hi=1000, suffix=' %'), F('p.x', 'X', 'int', lo=-4000, hi=4000),
                F('p.y', 'Y', 'int', lo=-4000, hi=4000), F('dur', '运动', 'int', lo=0, hi=A.DUR_RANGE[1], step=100, suffix=' ms'),
                curve], vals
    if ty in AUDIO_TYPES:
        plays = lambda v: _plays(v['p.op'])  # noqa: E731
        vals['p.asset'] = q.get('asset') or ''
        fields = [F('p.op', '操作', 'combo', opts=[(o, M.AU_OP[o]) for o in M.AU_OPS[ty]]),
                  F('p.asset', M.AU_KIND[ty], 'combo', opts=_with_current(audio_opts(P, ty), q.get('asset'), '（不用）'), enabled=plays),
                  F('p.volume', '音量', 'int', lo=0, hi=100),
                  F('p.loop', '', 'check', text='循环', enabled=plays)]
        if ty == 'bgm':
            vals.setdefault('p.fadeInMs', 0)
            fields.append(F('p.fadeInMs', '新曲淡入', 'int', lo=0, hi=M.AU_DUR_MAX, step=100, suffix=' ms', enabled=plays))
        bound = 'originalAudioFade' in a and bool(P.data.get('originalHcb'))
        label = ('淡入' if q['op'] == 'play' else '淡出') if bound else '切换 / 停止'
        sakura_stop = bound and ty == 'bgm' and P.data['originalHcb'].get('sourceId') == 'sakura'
        fields.append(F('dur', label, 'int', lo=2000 if sakura_stop else 0,
                        hi=M.ORIGINAL_AUDIO_MAX if bound else M.AU_DUR_MAX, step=100, suffix=' ms',
                        enabled=lambda v: v['p.op'] != 'keep'))
        return fields, vals
    return [], vals


def make_editor(P, sc, b, a, picks, caps, T=None):
    if a['type'] == 'particle':
        import desktop_particles as PT
        return PT.make_editor(P, sc, b, a, picks, caps, T)
    fields, vals = form_for(P, sc, b, a)
    held, listen = {}, None
    if a['type'] in AUDIO_TYPES:            # 试听表单里此刻选的声音（草稿也可以，不必先应用）
        listen = MED.ListenButton(lambda: P.audio_assets.get(held['f'].value('p.asset') or '')
                                  if 'f' in held and _plays(held['f'].value('p.op')) else None)
    form = held['f'] = FieldForm(f'{M.TYPE_LABEL.get(a["type"], a["type"])}参数' if a['type'] in M.CG_TX_OPS else '', fields, vals,
                                 note='只列本工程已登记的素材' if a['type'] in AUDIO_TYPES else '', extra=listen)
    if listen is not None:
        form.stateChanged.connect(listen.sync)
        listen.sync()
    if a['type'] in M.CG_TX_OPS:
        import desktop_cg_nod as CN
        return CgCombo(form, CN.make_editor(P, sc, b, a, picks, caps, T))
    return form


class CgCombo(QWidget):
    """CG 动作：上面是 CG 本身的参数（FieldForm），下面是原来的转场面板（谁负责转场、能力判断不变）。对右栏表现为一个编辑面板。"""
    committed = Signal(object)
    stateChanged = Signal()
    retryCaps = Signal()

    def __init__(self, form, tx):
        super().__init__()
        self.form, self.tx = form, tx
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        v.addWidget(form)
        v.addWidget(tx)
        # 只有一组「应用修改 / 还原」：参数与转场一起检查、一起写入（一条撤销记录）；任一边无效＝两边都不写、两份草稿都留着
        form.btn_apply.hide()
        form.btn_revert.hide()
        tx.btn_apply.clicked.disconnect()
        tx.btn_apply.clicked.connect(self.commit)
        tx.btn_revert.clicked.disconnect()
        tx.btn_revert.clicked.connect(lambda: self.revert())
        tx.commit = self.commit                # 转场面板里按 Enter 也走这里（不单独写入一半）
        for w in (form, tx):
            w.stateChanged.connect(self.stateChanged)
        tx.retryCaps.connect(self.retryCaps)

    def __getattr__(self, name):          # targetChosen / keepAction / set_thumbs 等交给转场面板
        if name in ('form', 'tx'):
            raise AttributeError(name)
        return getattr(self.tx, name)

    @property
    def rejected(self):
        return self.form.rejected or self.tx.rejected

    def modified(self):
        return self.form.modified() or self.tx.modified()

    def edits(self):
        return dict(self.form.edits(), **self.tx.edits())

    def commit(self):
        fe, te = self.form.edits(), self.tx.edits()
        if not fe and not te:
            return True
        self.form.rejected = self.tx.rejected = ''
        self.committed.emit({'_kind': 'cg', 'form': fe, 'tx': te})
        return not self.rejected

    def revert(self, emit=True):
        self.form.revert(emit)
        self.tx.revert(emit)

    def mark(self, why, field='', emit=True):
        if not why:
            self.form.mark(None, emit=emit)
            self.tx.mark(None, emit=emit)
        elif self.form.modified() and (field.startswith('p.') or field == 'dur' or not self.tx.modified()):
            self.form.mark(why, field, emit=emit)
        else:
            self.tx.mark(why, field, emit=emit)


# ---------------------------------------------------------------- 应用表单 / 添加
def plan_cg_edit(P, sc, picks, aid, fe, te, caps=None):
    """CG 动作：参数（表单）与转场（desktop_actions.plan_edit，能力与谁负责转场的判断不变）一起检查、一起写入。"""
    pre, label, warn = [], '', []
    if te:
        pt = A.plan_edit(P, sc, picks, aid, te, caps)
        if not pt['ok']:
            return dict(pt, field=pt.get('field') or 'tx')
        pre, label, warn = list(pt['changes']), pt['label'], pt.get('warn') or []
    if not fe:
        return dict(ok=True, why='', field='', changes=pre, label=label, warn=warn)
    pf = plan_form_edit(P, sc, picks, aid, fe, caps, pre)
    if not pf['ok']:
        return pf
    return dict(pf, changes=pre + pf['changes'], label=f'{label}与参数' if label else pf['label'], warn=warn + pf['warn'])


def plan_form_edit(P, sc, picks, aid, edits, caps=None, pre=()):
    """表单的修改 → {'ok', 'why', 'field', 'changes'（desktop_edit.edit_action 的格式）, 'label', 'warn'}。
    pre＝同一次写入里先做的改动（CG 的转场）：一起放进候选再检查。"""
    def no(why, field=''):
        return {'ok': False, 'why': why, 'field': field, 'changes': [], 'label': '', 'warn': []}
    a, b = P.find_action(sc, aid)
    if a is None or not is_extra(a):
        return no('这个动作已经不存在或不能在这里改')
    if a['type'] == 'particle':
        import desktop_particles as PT
        return PT.plan_form(P, sc, picks, a, edits, caps)
    vals = {'p.' + k: v for k, v in a['p'].items()}
    vals['dur'] = a.get('dur')
    if 'curve' in edits:
        vals['curve'] = a.get('curve')
    vals.update({k: v for k, v in edits.items() if k != '_kind'})
    ty = a['type']
    if 'originalShake' in a:
        vals['dur'] = vals['p.cycles'] * vals['p.stepMs'] * 4
    if ty in AUDIO_TYPES:
        if not _plays(vals['p.op']):
            vals['p.asset'], vals['p.loop'] = None, False
            if 'p.fadeInMs' in vals:
                vals['p.fadeInMs'] = 0
        elif not vals.get('p.asset'):
            return no(f'请选一个已登记的{M.AU_KIND[ty]}（工程里没有的不能用；这里不导入声音文件）', 'p.asset')
        if vals['p.op'] == 'keep':
            vals['dur'] = 0
        if ty == 'bgm' and 'fadeInMs' not in a['p'] and not vals.get('p.fadeInMs'):
            vals.pop('p.fadeInMs', None)
    if ty == 'sway':
        vals['p.stopBeat'] = vals.get('p.stopBeat') or ''
    changes = []
    for k, v in vals.items():
        cur = a['p'].get(k[2:], M.MISSING) if k.startswith('p.') else a.get(k, M.MISSING)
        if cur is M.MISSING or cur != v or type(cur) is not type(v):
            changes.append((k, v))
    if not changes:
        return dict(no(''), ok=True)
    sc2 = copy.deepcopy(sc)
    a2, _ = P.find_action(sc2, aid)
    for k, v in list(pre) + changes:
        if k.startswith('-p.'):
            a2['p'].pop(k[3:], None)
        elif k.startswith('p.'):
            a2['p'][k[2:]] = v
        else:
            a2[k] = v
    why = scene_check(P, sc, sc2, picks, caps)
    if why:
        return no(why, next(iter(edits), ''))
    return {'ok': True, 'why': '', 'field': '', 'changes': changes, 'label': f'修改{M.TYPE_LABEL.get(ty, ty)}', 'warn': []}


def _exists(b, target, ty):
    return next((x for x in b['actions'] if M.is_obj(x) and x.get('target') == target and x.get('type') == ty), None)


def add_items(P, sc, picks, b, row=None, S0=None, off_route='', caps=None):
    """这一拍还可以加的背景 / CG / 声音 / 持续运动 / 粒子（格式同 desktop_actions.add_items）。"""
    items = []
    if row in (None, 'stage'):
        cg_on = bool(S0 and S0.get('cg')) or bool(_exists(b, 'stage', 'cg'))
        for ty in STAGE_TYPES:
            tg = 'cgview' if ty == 'cgxf' else 'stage'
            why = off_route
            if not why and ty == 'bg' and not graphic_opts(P, 'bg'):
                why = '工程里没有可用的背景'
            if not why and ty == 'cg' and not graphic_opts(P, 'cg'):
                why = '工程里没有登记 CG（这里不导入）'
            if not why and ty in ('cgexit', 'cgxf') and not cg_on:
                why = '这一拍没有显示 CG'
            ex = _exists(b, tg, ty)
            items.append({'label': ADD_LABEL[ty], 'short': ADD_LABEL[ty], 'group': '背景 / CG', 'target': tg, 'spec': ty,
                          'why': why if ex is None else off_route, 'select': ex['id'] if ex is not None and not off_route else None})
        import desktop_particles as PT
        items += PT.add_items(P, sc, picks, b, S0, off_route, caps)
    for ty, row_key in (('bgm', 'bgm'), ('se', 'se')):
        if row not in (None, row_key):
            continue
        ex = _exists(b, 'audio', ty)
        for spec in ([f'{ty}:play', f'{ty}:stop'] if ty == 'bgm' else [f'{ty}:play']):
            why = off_route or ('' if not spec.endswith(':play') or audio_opts(P, ty) else f'工程里没有登记{M.AU_KIND[ty]}（这里不导入声音文件）')
            items.append({'label': ADD_LABEL[spec], 'short': ADD_LABEL[spec], 'group': '声音', 'target': 'audio', 'spec': spec,
                          'why': why if ex is None else off_route, 'select': ex['id'] if ex is not None and not off_route else None})
    for x in sc['actors']:
        if row not in (None, 'actor:' + x['key']):
            continue
        nm = P.actor_name(x)
        ex = _exists(b, x['key'], 'sway')
        on = S0 is not None and (S0['actors'].get(x['key']) or {}).get('vis')
        why = off_route or ('' if on else f'「{nm}」这一拍开始时不在场')
        items.append({'label': f'{nm} · 持续运动', 'short': '持续运动', 'group': nm, 'target': x['key'], 'spec': 'sway',
                      'why': why if ex is None else off_route, 'select': ex['id'] if ex is not None and not off_route else None})
    return items


def default_action(P, sc, b, target, spec, S0=None):
    """新动作（还没有 ID）。返回 (动作, 不能加的原因)。"""
    ty, _, sub = spec.partition(':')
    if ty == 'sway':
        nxt = [v for v, _l in stop_opts(P, sc, b)[1:]]
        return {'target': target, 'type': 'sway', 'p': {'axis': 'r', 'dir': 'right', 'amp': 4, 'periodMs': 1200,
                                                         'stopBeat': nxt[0] if nxt else ''}, 'dur': 0, 'curve': 3}, ''
    if ty == 'bg':
        opts = graphic_opts(P, 'bg')
        cur = S0.get('bg') if S0 else None
        pick = next((v for v, _l in opts if v != cur), opts[0][0] if opts else None)
        return ({'target': 'stage', 'type': 'bg', 'p': {'bg': pick}, 'dur': 0, 'curve': 3}, '') if pick else (None, '工程里没有可用的背景')
    if ty == 'bgblur':
        return {'target': 'stage', 'type': 'bgblur', 'p': {'amount': 40}, 'dur': 600, 'curve': 3}, ''
    if ty == 'cg':
        opts = graphic_opts(P, 'cg')
        return ({'target': 'stage', 'type': 'cg', 'p': {'cg': opts[0][0]}, 'dur': 1000, 'curve': 3}, '') if opts else (None, '工程里没有登记 CG')
    if ty == 'cgexit':
        return {'target': 'stage', 'type': 'cgexit', 'p': {'color': 'black'}, 'dur': 900, 'curve': 3}, ''
    if ty == 'cgxf':
        return {'target': 'cgview', 'type': 'cgxf', 'p': {'x': 0, 'y': 0, 's': 120}, 'dur': 1000, 'curve': 3}, ''
    if ty in AUDIO_TYPES:
        opts = audio_opts(P, ty)
        if sub == 'play' and not opts:
            return None, f'工程里没有登记{M.AU_KIND[ty]}（这里不导入声音文件）'
        p = ({'op': 'play', 'asset': opts[0][0], 'volume': 80, 'loop': ty == 'bgm'} if sub == 'play'
             else {'op': 'stop', 'asset': None, 'volume': 80, 'loop': False})
        return {'target': 'audio', 'type': ty, 'p': p, 'dur': 0 if sub == 'play' else 800, 'curve': 3}, ''
    return None, '未知的动作'


def plan_add(P, sc, picks, b, target, spec, caps=None):
    def no(why, select=None):
        return {'ok': False, 'why': why, 'action': None, 'select': select, 'label': '', 'warn': []}
    if b['kind'] not in ('line', 'wait'):
        return no('只有台词 / 等待节拍可以在这里添加动作')
    ty = spec.partition(':')[0]
    if ty == 'particle':
        import desktop_particles as PT
        return PT.plan_add(P, sc, picks, b, spec, caps)
    tg = 'cgview' if ty == 'cgxf' else 'audio' if ty in AUDIO_TYPES else 'stage' if ty in STAGE_TYPES else target
    ex = _exists(b, tg, ty)
    if ex is not None:
        return no(f'这一拍已经有「{M.TYPE_LABEL.get(ty, ty)}」', ex['id'])
    _T, _B, S0, _ = A.beat_ctx(P, sc, picks, b)
    act, why = default_action(P, sc, b, target, spec, S0)
    if why:
        return no(why)
    sc2 = copy.deepcopy(sc)
    P.beat(sc2, b['id'])['actions'].append(dict({'id': '__new__'}, **copy.deepcopy(act)))
    why = scene_check(P, sc, sc2, picks, caps)
    if why:
        return no(why)
    warn = ['还没选停止节拍'] if ty == 'sway' and not act['p']['stopBeat'] else []
    return {'ok': True, 'why': '', 'action': act, 'select': None, 'label': f'添加{ADD_LABEL.get(spec, M.TYPE_LABEL.get(ty, ty))}', 'warn': warn}


# ---------------------------------------------------------------- 台词配音（只从已登记的配音里选；可以试听）
class VoiceRow(QWidget):
    """台词的配音：下拉（无 / 已登记的配音）＋音量；下面一行「试听」（只放下拉里此刻选的配音）。
    选了或改完音量就记入（一条撤销记录，同说话人）。"""
    chosen = Signal(object)

    def __init__(self, P, b):
        super().__init__()
        vo = b.get('voice') if M.is_obj(b.get('voice')) else None
        self._cur = (vo.get('asset') if vo else None, vo.get('volume', 100) if vo else 100)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(3)
        h = QHBoxLayout()
        h.setSpacing(6)
        outer.addLayout(h)
        self.combo = A._Combo()
        for v, lab in _with_current(audio_opts(P, 'voice'), self._cur[0], '无'):
            self.combo.addItem(lab, v)
        self.combo.setCurrentIndex(max(0, self.combo.findData(self._cur[0] or '')))
        self.vol = _NoWheelSpin()
        self.vol.setRange(0, 100)
        self.vol.setSuffix(' 音量')
        self.vol.setValue(int(self._cur[1]) if M.is_num(self._cur[1]) else 100)
        self.vol.setEnabled(bool(self._cur[0]))
        h.addWidget(self.combo, 1)
        h.addWidget(self.vol)
        self.combo.activated.connect(lambda _i: self._emit())
        self.vol.editingFinished.connect(self._emit)
        self.listen = MED.ListenButton(lambda: P.audio_assets.get(self.combo.currentData() or ''))
        outer.addWidget(self.listen)

    def _emit(self):
        self.listen.sync()                       # 换了配音：在放的停下
        asset = self.combo.currentData() or None
        self.vol.setEnabled(bool(asset))
        new = (asset, self.vol.value())
        if new != self._cur and not (asset is None and self._cur[0] is None):
            self.chosen.emit({'asset': asset, 'volume': self.vol.value()})


def voice_fn(bid, choice):
    """commit_checked 用的改动：选「无」＝去掉 voice；否则写 {asset, volume}。"""
    def fn(sc):
        P_b = None
        stack = list(sc['beats'])
        while stack:
            x = stack.pop()
            if M.is_obj(x) and x.get('id') == bid:
                P_b = x
                break
            if M.is_track_choice(x):
                for o in x['options']:
                    stack += o['beats']
        if P_b is None or P_b.get('kind') != 'line':
            return False
        if choice['asset'] is None:
            P_b.pop('voice', None)
        else:
            P_b['voice'] = {'asset': choice['asset'], 'volume': choice['volume']}
    return fn

# -*- coding: utf-8 -*-
"""通用分段移动（type=move, p.x=null, p.y=null, p.segments=[...]）的校验、差异生成与属性栏分段编辑器。

与 desktop_actions.ActionEditor 配合：
・各段相对上一段结束位置：{dx, dy, dur, curve}，dx / dy 可小数（舞台像素），未改动某段位移时保留原高精度小数；
・属性栏支持独立修改每段 Δx / Δy、时长、缓动，支持添加、删除与上下调整分段顺序；
・外层自动保持 p.x=null、p.y=null、dur=各段时长之和、curve=3，通过同一套 commit / 撤销 / 保存链路生效。
"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)

import desktop_model as M
from desktop_theme import C, CrystalButton, make_label

MOVE_SEG_DELTA = (-2560, 2560)
MOVE_SEG_DUR = (0, 6000)
MOVE_SEG_TOTAL_MAX = 60000
MOVE_SEG_MAX = 64
SEG_CURVES = ((3, '慢收尾'), (2, '慢起步'))
_SEG_CORE_KEYS = ('dx', 'dy', 'dur', 'curve')


def _clean_delta(v):
    f = float(v)
    if abs(f) < 1e-12:
        return 0
    if f.is_integer():
        return int(f)
    return f


def default_segment(dur=200, curve=3, dx=0, dy=0):
    return {'dx': _clean_delta(dx), 'dy': _clean_delta(dy), 'dur': int(dur), 'curve': 2 if M.num_eq(curve, 2) else 3}


def segments_from_abs(x0, y0, target_x, target_y, dur, curve):
    """从普通移动（目标坐标）生成初始分段列表（1 段相对位移）。"""
    dx = round(float(target_x) - float(x0), 2) if M.is_num(target_x) and M.is_num(x0) else 0
    dy = 0 if target_y is None else (round(float(target_y) - float(y0), 2) if M.is_num(target_y) and M.is_num(y0) else 0)
    d = int(dur) if M.is_int(dur) and 1 <= dur <= MOVE_SEG_DUR[1] else 300
    c = 2 if M.num_eq(curve, 2) else 3
    return [default_segment(dur=d, curve=c, dx=dx, dy=dy)]


def plan_move_segments(a, raw_segs, zero_ok, changes):
    """校验分段列表并把需要写入的差异追加到 changes。返回 (错误原因, 错误字段)；空串表示通过。"""
    if not isinstance(raw_segs, list) or not raw_segs:
        return '分段移动至少需要 1 段', 'segments'
    if len(raw_segs) > MOVE_SEG_MAX:
        return f'分段数量不能超过 {MOVE_SEG_MAX} 段', 'segments'
    norm = []
    total = 0
    for i, s in enumerate(raw_segs):
        tag = f'第 {i + 1} 段'
        if not M.is_obj(s):
            return f'{tag}必须是对象', 'segments'
        dx, dy, d, c = s.get('dx'), s.get('dy'), s.get('dur'), s.get('curve')
        if not M.is_num(dx) or not (MOVE_SEG_DELTA[0] <= dx <= MOVE_SEG_DELTA[1]):
            return f'{tag}的 X 位移要在 {MOVE_SEG_DELTA[0]}～{MOVE_SEG_DELTA[1]} 像素之间', 'segments'
        if not M.is_num(dy) or not (MOVE_SEG_DELTA[0] <= dy <= MOVE_SEG_DELTA[1]):
            return f'{tag}的 Y 位移要在 {MOVE_SEG_DELTA[0]}～{MOVE_SEG_DELTA[1]} 像素之间', 'segments'
        if not M.is_int(d) or not (MOVE_SEG_DUR[0] <= d <= MOVE_SEG_DUR[1]):
            return f'{tag}的时长必须是 {MOVE_SEG_DUR[0]}～{MOVE_SEG_DUR[1]} ms 的整数', 'segments'
        if not (M.num_eq(c, 2) or M.num_eq(c, 3)):
            return f'{tag}的缓动只能是慢起步（2）或慢收尾（3）', 'segments'
        item = {'dx': _clean_delta(dx), 'dy': _clean_delta(dy), 'dur': int(d), 'curve': int(c)}
        for k in M.js_keys(s):
            if k not in _SEG_CORE_KEYS:
                item[k] = s[k]
        norm.append(item)
        total += int(d)
    if total <= 0 and not zero_ok:
        return '分段总时长必须大于 0 ms', 'segments'
    if total > MOVE_SEG_TOTAL_MAX:
        return f'分段总时长不能超过 {MOVE_SEG_TOTAL_MAX} ms（当前 {total} ms）', 'segments'
    q = a['p']
    if 'x' not in q or q.get('x') is not None:
        changes.append(('p.x', None))
    if 'y' not in q or q.get('y') is not None:
        changes.append(('p.y', None))
    old_segs = q.get('segments')
    if M.move_segments(a) is None or M.js_stringify(old_segs) != M.js_stringify(norm):
        changes.append(('p.segments', norm))
    if not M.num_eq(a.get('dur'), total):
        changes.append(('dur', total))
    if not M.num_eq(a.get('curve'), 3):
        changes.append(('curve', 3))
    return '', ''


# ---------------------------------------------------------------- 属性栏分段编辑控件
class SegDeltaBox(QDoubleSpinBox):
    """单段相对位移输入（舞台像素，支持小数）。未改动时保留工程原始高精度浮点，显示最多 2 位小数。"""
    enter = Signal()
    userEdited = Signal()

    def __init__(self, prefix=''):
        super().__init__()
        self._raw = 0
        self._edited = False
        self.setDecimals(2)
        self.setRange(-99999.0, 99999.0)
        self.setSingleStep(5.0)
        self.setKeyboardTracking(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccelerated(True)
        if prefix:
            self.setPrefix(prefix)
        self.setMinimumWidth(84)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.valueChanged.connect(self._on_val)

    def _on_val(self, _v):
        self._edited = True
        self.setToolTip('')
        self.userEdited.emit()

    def set_raw(self, v):
        raw = _clean_delta(v) if M.is_num(v) else 0
        self._raw = raw
        self._edited = False
        bl = QSignalBlocker(self)
        try:
            self.setValue(M.clamp(float(raw), self.minimum(), self.maximum()))
        finally:
            bl.unblock()
        if abs(float(raw) - self.value()) > 1e-6:
            self.setToolTip(f'精确值：{M.fmt_val(raw)}（未改动时保持原值）')
        else:
            self.setToolTip('')

    def raw_value(self):
        return self._raw if not self._edited else _clean_delta(self.value())

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.interpretText()
            self.enter.emit()
            return
        super().keyPressEvent(e)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class _SegDurBox(QSpinBox):
    enter = Signal()

    def __init__(self):
        super().__init__()
        self.setRange(-999999, 999999)
        self.setSingleStep(10)
        self.setSuffix(' ms')
        self.setKeyboardTracking(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccelerated(True)
        self.setMinimumWidth(84)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.interpretText()
            self.enter.emit()
            return
        super().keyPressEvent(e)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class _SegCurveCombo(QComboBox):
    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(78)
        for v, lab in SEG_CURVES:
            self.addItem(lab, v)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class _SegRow(QFrame):
    changed = Signal()
    enter = Signal()
    moveUp = Signal(object)
    moveDown = Signal(object)
    removeRequested = Signal(object)

    def __init__(self, seg):
        super().__init__()
        self._extras = {k: seg[k] for k in M.js_keys(seg) if k not in _SEG_CORE_KEYS} if M.is_obj(seg) else {}
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet(
            f'_SegRow {{ background: rgba(130,199,213,0.06); border: 1px solid rgba(126,171,184,0.35); border-radius: 3px; }}'
        )
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 5)
        v.setSpacing(4)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(4)
        self.title = make_label('第 1 段', 'key', px=11)
        head.addWidget(self.title)
        head.addStretch(1)
        self.btn_up = CrystalButton('↑')
        self.btn_up.setToolTip('上移这一段')
        self.btn_up.clicked.connect(lambda: self.moveUp.emit(self))
        self.btn_down = CrystalButton('↓')
        self.btn_down.setToolTip('下移这一段')
        self.btn_down.clicked.connect(lambda: self.moveDown.emit(self))
        self.btn_del = CrystalButton('删除')
        self.btn_del.setToolTip('删除这一段')
        self.btn_del.clicked.connect(lambda: self.removeRequested.emit(self))
        for b in (self.btn_up, self.btn_down, self.btn_del):
            b.setMinimumWidth(26)
            head.addWidget(b)
        v.addLayout(head)

        r1 = QHBoxLayout()
        r1.setContentsMargins(0, 0, 0, 0)
        r1.setSpacing(4)
        self.dx = SegDeltaBox('Δx ')
        self.dy = SegDeltaBox('Δy ')
        self.dx.userEdited.connect(self.changed)
        self.dy.userEdited.connect(self.changed)
        self.dx.enter.connect(self.enter)
        self.dy.enter.connect(self.enter)
        r1.addWidget(self.dx, 1)
        r1.addWidget(self.dy, 1)
        v.addLayout(r1)

        r2 = QHBoxLayout()
        r2.setContentsMargins(0, 0, 0, 0)
        r2.setSpacing(4)
        self.dur = _SegDurBox()
        self.dur.valueChanged.connect(lambda _v: self.changed.emit())
        self.dur.enter.connect(self.enter)
        self.curve = _SegCurveCombo()
        self.curve.activated.connect(lambda _i: self.changed.emit())
        r2.addWidget(self.dur, 1)
        r2.addWidget(self.curve, 1)
        v.addLayout(r2)

        self.load(seg)

    def load(self, seg):
        s = seg if M.is_obj(seg) else default_segment()
        self.dx.set_raw(s.get('dx', 0))
        self.dy.set_raw(s.get('dy', 0))
        bl1, bl2 = QSignalBlocker(self.dur), QSignalBlocker(self.curve)
        try:
            d = s.get('dur', 200)
            self.dur.setValue(int(M.clamp(round(float(d)), self.dur.minimum(), self.dur.maximum())) if M.is_num(d) else 200)
            c = 2 if M.num_eq(s.get('curve'), 2) else 3
            self.curve.setCurrentIndex(max(0, self.curve.findData(c)))
        finally:
            bl1.unblock()
            bl2.unblock()

    def set_index(self, idx, count):
        self.title.setText(f'第 {idx + 1} 段')
        self.btn_up.setEnabled(idx > 0)
        self.btn_down.setEnabled(idx < count - 1)
        self.btn_del.setEnabled(count > 1)
        self.btn_del.setToolTip('删除这一段' if count > 1 else '至少保留 1 段（切回「普通移动」可取消分段）')

    def segment_value(self):
        out = {'dx': self.dx.raw_value(), 'dy': self.dy.raw_value(),
               'dur': int(self.dur.value()), 'curve': int(self.curve.currentData() or 3)}
        for k, v in self._extras.items():
            if k not in out:
                out[k] = v
        return out


class MoveSegmentsEditor(QWidget):
    """分段移动的属性栏编辑区：各段独立改 Δx / Δy / 时长 / 缓动，支持增删与调序。"""
    changed = Signal()
    enter = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []
        self._start_pos = None
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(5)

        self.summary = make_label('', 'dim', px=11, wrap=True)
        self.summary.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        v.addWidget(self.summary)

        self._list_box = QVBoxLayout()
        self._list_box.setContentsMargins(0, 0, 0, 0)
        self._list_box.setSpacing(4)
        v.addLayout(self._list_box)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 2, 0, 0)
        bar.setSpacing(6)
        self.btn_add = CrystalButton('＋ 添加分段')
        self.btn_add.setToolTip('在末尾新增一段相对位移')
        self.btn_add.clicked.connect(lambda: self.add_segment())
        bar.addWidget(self.btn_add)
        bar.addStretch(1)
        v.addLayout(bar)

    def set_start_pos(self, pos):
        self._start_pos = pos
        self._update_summary()

    def _clear_rows(self):
        while self._rows:
            r = self._rows.pop()
            self._list_box.removeWidget(r)
            r.deleteLater()

    def _make_row(self, seg):
        r = _SegRow(seg)
        r.changed.connect(self._on_row_changed)
        r.enter.connect(self.enter)
        r.moveUp.connect(lambda row: self.move_segment(row, -1))
        r.moveDown.connect(lambda row: self.move_segment(row, 1))
        r.removeRequested.connect(self.remove_segment)
        return r

    def _sync_rows(self):
        n = len(self._rows)
        for i, r in enumerate(self._rows):
            r.set_index(i, n)
        self.btn_add.setEnabled(n < MOVE_SEG_MAX)
        self._update_summary()

    def _update_summary(self):
        segs = self.segments_value()
        tot = M.move_segments_dur(segs)
        tdx, tdy = M.move_segments_total(segs)
        text = f'共 {len(segs)} 段 · 总时长 {M.fmt_seg_num(tot)} ms · 净位移 Δx {M.fmt_seg_num(tdx, True)}, Δy {M.fmt_seg_num(tdy, True)}'
        if self._start_pos is not None:
            x0, y0 = self._start_pos
            text += (f'\n位置：{M.fmt_seg_num(x0)}, {M.fmt_seg_num(y0)} → '
                     f'{M.fmt_seg_num(x0 + tdx)}, {M.fmt_seg_num(y0 + tdy)}')
        self.summary.setText(text)

    def _on_row_changed(self):
        self._update_summary()
        self.changed.emit()

    def set_segments(self, segs):
        self._clear_rows()
        items = segs if isinstance(segs, list) and segs else [default_segment()]
        for s in items:
            r = self._make_row(s)
            self._rows.append(r)
            self._list_box.addWidget(r)
        self._sync_rows()

    def add_segment(self, seg=None):
        if len(self._rows) >= MOVE_SEG_MAX:
            return
        if seg is None:
            last = self._rows[-1].segment_value() if self._rows else default_segment()
            seg = default_segment(dur=last['dur'] if last['dur'] > 0 else 200, curve=last['curve'])
        r = self._make_row(seg)
        self._rows.append(r)
        self._list_box.addWidget(r)
        self._sync_rows()
        self.changed.emit()

    def remove_segment(self, row_or_idx):
        if len(self._rows) <= 1:
            return
        idx = row_or_idx if isinstance(row_or_idx, int) else (self._rows.index(row_or_idx) if row_or_idx in self._rows else -1)
        if not (0 <= idx < len(self._rows)):
            return
        r = self._rows.pop(idx)
        self._list_box.removeWidget(r)
        r.deleteLater()
        self._sync_rows()
        self.changed.emit()

    def move_segment(self, row_or_idx, delta):
        idx = row_or_idx if isinstance(row_or_idx, int) else (self._rows.index(row_or_idx) if row_or_idx in self._rows else -1)
        j = idx + delta
        if not (0 <= idx < len(self._rows) and 0 <= j < len(self._rows)):
            return
        self._rows[idx], self._rows[j] = self._rows[j], self._rows[idx]
        for r in self._rows:
            self._list_box.removeWidget(r)
        for r in self._rows:
            self._list_box.addWidget(r)
        self._sync_rows()
        self.changed.emit()

    def segments_value(self):
        return [r.segment_value() for r in self._rows]

    def total_dur(self):
        return M.move_segments_dur(self.segments_value())

    def row_count(self):
        return len(self._rows)

    def row(self, idx):
        return self._rows[idx]

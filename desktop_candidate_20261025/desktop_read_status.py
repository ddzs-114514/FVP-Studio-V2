# -*- coding: utf-8 -*-
"""第十七阶段：中央上方的「能力读取」状态行（舞台与时间轴、章节流程都看得到，不用滚动右栏）。

・显示：后端能力读取中 / 失败 / 没有通用输出约定，选中的输出目标，它的能力与遮罩目录各自是
  未读取 / 排队（还没开始读）/ 读取中 / 已读取 / 读取失败，以及经过时间（time.monotonic()）。
・只观察现有的读取（desktop_target_caps.TargetCaps.read_state / CapabilityProbe.caps）：不发请求、不改并发数、顺序、
  缓存、检查、超时与地址；没有开始时刻的（以前读好的、检查脚本写入的）不显示用时，不写成 0 秒。没有进度百分比与剩余时间。
・「已读取」只表示拿到了后端的回应：不等于各项功能都支持，也不是游戏里实测通过。读取失败不写成不支持。
・每秒的计时只改这一行的文字：不发 changed，不重画右栏，不碰输入框、草稿、选择、分支、工程、撤销记录与 ID。
  只有排队 / 读取中时计时器才走；窗口关闭时 stop()。
・「重新读取能力」按钮接到主窗口原有的 _retry_caps（只重读 health 与选中的这一款）；正在读时停用，不叠加请求；
  按钮不取焦点（点它不会让台词输入框失去焦点而记入草稿）。不自动重试、不自动读别的游戏、不轮询。
"""
from __future__ import annotations

import html
import time

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QWidget

from desktop_theme import C, CrystalButton, make_label, ui_font

WORD = {'ti': '能力', 'cat': '遮罩目录', 'mask': '遮罩缩略图'}
NOTE = ('读取时可以继续编辑；没有进度百分比，也不知道还要多久。'
        '「已读取」只表示拿到了回应，不等于各项功能都支持；读取失败也不等于不支持。')


def mmss(sec):
    s = max(0, int(sec))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def _phase(word, rs, now, target, name_of):
    """一项（能力 / 遮罩目录）的 (短文字, 完整说明)。"""
    ph, since, took = rs['phase'], rs['since'], rs['took']
    if ph == 'queued':
        a = rs['ahead']
        who = wait = ''
        if a:
            other = a['tid'] != target
            whose = f'「{name_of(a["tid"])}」' if other else '这个目标'
            who = f'；现在在读{whose}的{WORD.get(a["kind"], a["kind"])}'
            wait = f'（等{whose if other else ""}{WORD.get(a["kind"], a["kind"])}）'
        more = f'，前面还排着 {rs["before"]} 项' if rs['before'] else ''
        waited = f'，已等 {mmss(now - since)}' if since is not None else ''
        return (f'{word} 排队' + (f'已等 {mmss(now - since)}' if since is not None else '（未开始）') + wait,
                f'{word}：排队等待{waited}（还没开始读取：同一时间只读一项{who}{more}）')
    if ph == 'reading':
        if since is None:
            return f'{word} 读取中', f'{word}：读取中（没有记录开始时刻）'
        return (f'{word} 读取中 {mmss(now - since)}',
                f'{word}：读取中，从开始读已经过 {mmss(now - since)}（第一次读取一款游戏可能要一两分钟或更久）')
    if ph == 'ok':
        if took is None:
            return f'{word} 已读取', f'{word}：已读取（这次没有记录开始时刻，不显示用时）'
        return f'{word} 已读取 用时 {mmss(took)}', f'{word}：已读取，用时 {mmss(took)}'
    if ph == 'err':
        return f'{word} 读取失败', f'{word}：读取失败：{rs["why"] or "未知原因"}（这不等于不支持；可以点「重新读取能力」）'
    return f'{word} 未读取', f'{word}：还没有读取（点「重新读取能力」）'


def describe(health, h_since, h_took, tgt, name, ti, cat, now, name_of):
    """状态 → (短文字, 完整说明, 样式 'busy' / 'err' / 'ok' / 'idle')。health＝CapabilityProbe.caps；ti / cat＝read_state。"""
    short, full = [], []
    hs = (health or {}).get('state', 'idle')
    gen = (health or {}).get('gen') or {}
    busy = err = False
    if hs == 'loading':
        busy = True
        t = f' {mmss(now - h_since)}' if h_since is not None else ''
        short.append(f'后端能力 读取中{t}')
        full.append(f'后端能力：读取中{"，已经过" + t if t else ""}')
    elif hs == 'err':
        err = True
        short.append('后端能力 读取失败')
        full.append(f'后端能力读取失败：{(health or {}).get("why") or "未知原因"}（这不等于不支持；可以点「重新读取能力」）')
    elif hs != 'ok':
        short.append('后端能力 未读取')
        full.append('后端能力：还没有读取（点「重新读取能力」）')
    elif not gen.get('ok'):
        short.append('后端没有通用输出约定')
        full.append(f'后端能力已读取，但{gen.get("why") or "后端没有通用输出约定"}：不能按输出目标读取')
    elif h_took is not None:
        full.append(f'后端能力：已读取，用时 {mmss(h_took)}')
    if not tgt:
        if hs == 'ok' and gen.get('ok'):
            short.append('输出目标 未选（右栏「输出到」）')
            full.append('输出目标：还没有选（在右栏「输出到」选这次要输出到哪一款游戏）')
    else:
        short.append(f'目标「{name}」')
        full.append(f'输出目标：{name}')
        for word, rs in (('能力', ti), ('遮罩目录', cat)):
            s, f = _phase(word, rs, now, tgt, name_of)
            short.append(s)
            full.append(f)
            busy = busy or rs['phase'] in ('queued', 'reading')
            err = err or rs['phase'] == 'err'
    if busy:
        short.append('可继续编辑')
    elif err:
        short.append('可点「重新读取能力」')
    full.append(NOTE)
    kind = 'busy' if busy else 'err' if err else 'ok' if hs == 'ok' and tgt and ti['phase'] == cat['phase'] == 'ok' else 'idle'
    return '  ·  '.join(short), '\n'.join(full), kind


class _Elided(QLabel):
    """一行文字：放不下就在末尾省略（不把窗口撑宽）；完整文字放在提示框里。"""

    def __init__(self):
        super().__init__()
        self._full = ''
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def set_full(self, text):
        self._full = text
        self._fit()

    def _fit(self):
        super().setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, max(0, self.width())))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self):
        return QSize(240, super().sizeHint().height())


class ReadStatusBar(QWidget):
    """中央上方的一行状态（见模块说明）。caps＝CapabilityProbe，tcaps＝TargetCaps，name_of(目标 ID) → 显示名。"""
    retryRequested = Signal()

    def __init__(self, caps, tcaps, name_of, parent=None):
        super().__init__(parent)
        self.caps, self.tcaps, self.name_of = caps, tcaps, name_of
        self._hstate, self._h0, self._htook = None, None, None
        self.setObjectName('readStatus')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f'QWidget#readStatus {{ background: rgba(16,32,40,0.55); border: 1px solid #2f4a52; }}')
        self.setFixedHeight(28)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 2, 6, 2)
        lay.setSpacing(8)
        head = make_label('能力读取', 'dim', px=11, bold=True)
        lay.addWidget(head)
        self.label = _Elided()
        self.label.setFont(ui_font(12))
        lay.addWidget(self.label, 1)
        self.button = CrystalButton('重新读取能力')
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.clicked.connect(self.retryRequested.emit)
        lay.addWidget(self.button)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.kind, self.full = 'idle', ''
        self._stopped = False      # stop() 之后为 True：之后到达的 changed / stepped 不再改这一行，也不再启动计时器
        caps.changed.connect(self._on_health)
        tcaps.changed.connect(self.refresh)
        tcaps.stepped.connect(self.refresh)
        self._on_health()

    def _on_health(self):
        """health 进入 / 离开「读取中」的时刻（CapabilityProbe 开始读时同步发 changed）。"""
        if self._stopped:
            return
        st = self.caps.caps.get('state')
        now = time.monotonic()
        if st == 'loading' and self._hstate != 'loading':
            self._h0, self._htook = now, None
        elif st != 'loading' and self._hstate == 'loading':
            self._htook = now - self._h0 if self._h0 is not None else None
            self._h0 = None
        self._hstate = st
        self.refresh()

    def refresh(self):
        """重新读一遍内存里的状态，只改这一行（计时器每秒也只调这里）。"""
        if self._stopped:
            return
        t = self.tcaps
        tgt = t.target
        nm = (self.name_of(tgt) if tgt else '') or t.name or (tgt or '')
        short, self.full, self.kind = describe(self.caps.caps, self._h0, self._htook, tgt, nm,
                                               t.read_state('ti'), t.read_state('cat'), time.monotonic(), self.name_of)
        self.label.set_full(short)
        if self.label.property('st') != self.kind:
            self.label.setProperty('st', self.kind)
            self.label.setStyleSheet(f'color: {C["warn"]};' if self.kind == 'err' else f'color: {C["text_mut"]};')
        tip = '<qt>' + html.escape(self.full).replace('\n', '<br>') + '</qt>'   # 转义后显示原文，不把内容当 HTML
        self.label.setToolTip(tip)
        self.setToolTip(tip)
        busy = self.caps.caps.get('state') == 'loading' or t.busy()
        self.button.setEnabled(not busy)
        self.button.setToolTip('正在读取，读完前不能再点（不叠加请求）' if busy else
                               '重新读取后端能力与当前输出目标')
        if busy and not self.timer.isActive():
            self.timer.start()
        elif not busy and self.timer.isActive():
            self.timer.stop()

    def stop(self):
        """窗口关闭时调用（终止状态，重复调用也安全）：停计时器、断开观察。之后 shutdown 中止读取时
        到达的 finished / changed / stepped 不会再改这一行或启动计时器。"""
        self.timer.stop()
        if self._stopped:
            return
        self._stopped = True
        for sig, slot in ((self.caps.changed, self._on_health), (self.tcaps.changed, self.refresh),
                          (self.tcaps.stepped, self.refresh)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):   # 断开失败也没关系：上面的标记已让 refresh / _on_health 不再起作用
                pass

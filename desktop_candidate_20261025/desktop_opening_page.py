# -*- coding: utf-8 -*-
"""第二十八阶段：「OP / 引言」页。列出全部章节场景里的文字引言、OP 影片与图片字幕 ED（含没展开的分支）。

・每一项按（场景 ID, 节拍 ID）认，不按文字认；选中＝主窗口跳到那个场景与节拍（展开所在的分支），
  内容在右栏已有的表单里改（同时间轴，一条撤销记录）。
・「＋ 文字引言 / ＋ OP 影片 / ＋ 图片字幕 ED」「选择影片…」「删除…」「在时间轴打开」都发给主窗口已有的处理；这里不写工程。
"""
from __future__ import annotations

from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QListWidget, QListWidgetItem, QVBoxLayout, QWidget

import desktop_actions as A
import desktop_model as M
from desktop_theme import BADGE_KIND_ROLE, BADGE_ROLE, SUB_ROLE, CrystalButton, CrystalItemDelegate, SectionHeader, make_label

ROLE = Qt.ItemDataRole.UserRole
KINDS = ('intro', 'movie', 'ed')
BADGE = {'intro': '引言', 'movie': 'OP', 'ed': 'ED'}
FILTERS = (('', '全部'), ('intro', '文字引言'), ('movie', 'OP 影片'), ('ed', '图片字幕 ED'))
ADD = (('intro', '＋ 文字引言'), ('movie', '＋ OP 影片'), ('ed', '＋ 图片字幕 ED'))


def folded(P, sc, bid, picks):
    """这一拍在时间轴上没展开的分支里（任何一层选的不是它所在的选项）。"""
    h = P.beat_home(sc, bid)
    return bool(h) and any(P.pick_of(x['cb'], picks) != x['k'] for x in h['path'])


def rows(P, picks):
    """[(sid, bid, kind, 内容, 位置)]：按章节、场景、节拍树的顺序。"""
    out = []
    for ch in P.chapters:
        for i, sid in enumerate(ch['scenes']):
            sc = P.scenes[sid]
            for b, *_ in P.each_beat(sc):
                if b.get('kind') not in KINDS:
                    continue
                where = f'{M.tx_ch_name(ch)} #{i + 1}「{M.trunc(sc.get("title") or "（无标题）", 12)}」 · 节拍 {P.beat_label(sc, b["id"])}'
                if folded(P, sc, b['id'], picks):
                    where += ' · 分支未展开'
                out.append((sid, b['id'], b['kind'], P.beat_brief(b).split('：', 1)[-1].replace('\n', ' '), where))
    return out


def details(P, sid, bid):
    sc = P.scenes.get(sid)
    b = P.beat(sc, bid) if sc is not None else None
    if b is None or b.get('kind') not in KINDS:
        return None
    k, f = b['kind'], M.fmt_val
    out = [('类型', M.BEAT_KIND[k]), ('位置', f'{P.scene_tag(sid)} · 节拍 {P.beat_label(sc, bid)}')]
    if k == 'intro':
        out += [('文字', M.trunc(b.get('text') or '（空）', 120)),
                ('时间', f'淡入 {f(b.get("fadeInMs"))} · 停留 {f(b.get("holdMs"))} · 淡出 {f(b.get("fadeOutMs"))} ms'
                         + (' · 等点击' if b.get('waitClick') else ''))]
    elif k == 'movie':
        m = b.get('movie') if M.is_obj(b.get('movie')) else None
        out += [('影片', f'{m["resource"]}（{P.external_sources.get(m["source"], {}).get("name", m["source"])}）' if m else '还没选影片'),
                ('时长', f'{M.fmt_ms(b.get("dur") or 0)}' + (' · 可跳过' if b.get('skippable') else ''))]
    else:
        out += [('图片', P.asset_label(b.get('image')) if b.get('image') else '还没选图片'),
                ('方式', M.ED_MODE.get(b.get('mode'), str(b.get('mode')))), ('时长', M.fmt_ms(b.get('dur') or 0))]
    return out


class OpeningPanel(QWidget):
    """「OP / 引言」页：类型筛选、列表、选中项的资料与按钮、插入。"""
    locateRequested = Signal(str, str)      # (场景 ID, 节拍 ID)
    openRequested = Signal()                # 在时间轴打开（当前选中）
    addRequested = Signal(str)              # intro / movie / ed（插在主窗口当前节拍之后）
    movieRequested = Signal(str)            # 节拍 ID
    deleteRequested = Signal(str)           # 节拍 ID

    def __init__(self, parent=None):
        super().__init__(parent)
        self.P, self._rows, self.sel, self.cur, self._sync = None, [], None, None, False
        outer = QHBoxLayout(self)
        outer.setContentsMargins(24, 14, 24, 14)
        outer.setSpacing(18)
        left = QVBoxLayout()
        left.setSpacing(6)
        top = QHBoxLayout()
        self.filter = A._Combo()
        for k, lab in FILTERS:
            self.filter.addItem(lab, k)
        self.filter.activated.connect(lambda _i: self._fill())
        self.count = make_label('', 'dim', px=11)
        top.addWidget(self.filter)
        top.addWidget(self.count, 1)
        left.addLayout(top)
        self.list = QListWidget()
        self.list.setItemDelegate(CrystalItemDelegate(self.list))
        self.list.setMouseTracking(True)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.currentItemChanged.connect(self._on_item)
        left.addWidget(self.list, 1)
        self.empty = make_label('', 'dim', px=12, wrap=True)
        left.addWidget(self.empty)
        lw = QWidget()
        lw.setLayout(left)
        lw.setMinimumWidth(320)
        lw.setMaximumWidth(460)
        outer.addWidget(lw, 1)
        right = QVBoxLayout()
        right.setSpacing(6)
        right.addWidget(SectionHeader('选中的节拍'))
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(4)
        self.grid.setColumnStretch(1, 1)
        right.addLayout(self.grid)
        self.hint = make_label('', 'dim', px=11, wrap=True)
        right.addWidget(self.hint)
        row = QHBoxLayout()
        self.open = CrystalButton('在时间轴打开', primary=True)
        self.open.clicked.connect(self.openRequested)
        self.movie = CrystalButton('选择影片…')
        self.movie.clicked.connect(lambda: self.sel and self.movieRequested.emit(self.sel[1]))
        self.delete = CrystalButton('删除…')
        self.delete.clicked.connect(lambda: self.sel and self.deleteRequested.emit(self.sel[1]))
        for b in (self.open, self.movie, self.delete):
            row.addWidget(b)
        row.addStretch(1)
        right.addLayout(row)
        self.why = make_label('', 'dim', px=11, wrap=True)
        right.addWidget(self.why)
        right.addSpacing(10)
        right.addWidget(SectionHeader('插入'))
        self.where = make_label('', 'dim', px=11, wrap=True)
        right.addWidget(self.where)
        add = QHBoxLayout()
        self.add = {}
        for k, text in ADD:
            b = self.add[k] = CrystalButton(text)
            b.clicked.connect(lambda _c=False, kk=k: self._add(kk))
            add.addWidget(b)
        add.addStretch(1)
        right.addLayout(add)
        right.addStretch(1)
        rw = QWidget()
        rw.setLayout(right)
        rw.setMaximumWidth(560)
        outer.addWidget(rw, 1)
        outer.addStretch(0)
        self.gates = {'why': '尚未打开工程', 'where': '', 'add': '尚未打开工程', 'mv': '尚未打开工程'}

    # ---- 主窗口调用
    def show_state(self, P, cur, picks, gates, rebuild=True):
        """cur＝主窗口现在的（场景 ID, 节拍 ID）；gates：{'why': 不能修改的原因, 'where': 插入位置, 'add': 不能插入的原因,
        'mv': 不能选影片的原因}。rebuild＝工程 / 撤销记录 / 展开的分支变了：重排列表；否则只跟随选中项与按钮。"""
        self.gates = gates
        if rebuild or P is not self.P:
            self.P = P
            self._rows = rows(P, picks) if P is not None else []
        cur = tuple(cur) if P is not None and cur and cur[1] else None
        self.cur = cur if any(r[:2] == cur for r in self._rows) else None   # 主窗口选中的引言 / 影片 / ED
        self._fill()

    def _add(self, kind):
        if self.filter.currentData() not in ('', kind):      # 插入的节拍要在列表里看得到
            self.filter.setCurrentIndex(0)
            self._fill()
        self.addRequested.emit(kind)

    # ---- 列表
    def _fill(self):
        """筛选只改列表：不跳选择、不动右栏。当前节拍被筛掉时右边不对着它（按钮也不对着它），换回能看到的类别再选中。"""
        want = self.filter.currentData() or ''
        shown = [r for r in self._rows if not want or r[2] == want]
        self.sel = self.cur if any(r[:2] == self.cur for r in shown) else None
        self._sync = True
        # 同一组节拍（只是选中 / 展开的分支变了）：原地更新，不清空列表（选中项的信号里也会走到这里）
        same = [r[:2] for r in shown] == [self.list.item(i).data(ROLE) for i in range(self.list.count())]
        if not same:
            self.list.clear()
        cur = None
        for i, (sid, bid, kind, text, where) in enumerate(shown):
            it = self.list.item(i) if same else QListWidgetItem()
            it.setText(text or '（空）')
            it.setData(ROLE, (sid, bid))
            it.setData(SUB_ROLE, where)
            it.setData(BADGE_ROLE, BADGE[kind])
            it.setData(BADGE_KIND_ROLE, 'fork' if kind == 'movie' else '' if kind == 'intro' else 'end')
            it.setToolTip(f'{M.BEAT_KIND[kind]}：{text}\n{where}')
            if not same:
                self.list.addItem(it)
            if self.sel == (sid, bid):
                cur = it
        if cur is not None:
            self.list.setCurrentItem(cur)
            self.list.scrollToItem(cur)
        else:
            self.list.setCurrentIndex(QModelIndex())     # 明确「没有当前项」：列表拿到焦点时 Qt 不再自动选第一项（会跳走主窗口的选择）
            self.list.clearSelection()
        self._sync = False
        n = len(self._rows)
        self.count.setText(f'{len(shown)} / {n} 项' if want else f'{n} 项')
        self.empty.setText('尚未打开工程' if self.P is None else
                           '还没有引言、OP 影片或 ED：用下面的「＋」插在当前节拍之后。' if not n else
                           '这一类还没有。' if not shown else '')
        self.empty.setVisible(bool(self.empty.text()))
        self._detail()

    def _on_item(self, cur, _prev):
        if self._sync or cur is None:
            return
        sid, bid = cur.data(ROLE)
        self.locateRequested.emit(sid, bid)      # 主窗口按草稿规则决定能不能跳过去，之后用 show_state 回写选中

    # ---- 右边
    def _detail(self):
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        rows_ = details(self.P, *self.sel) if self.P is not None and self.sel else None
        g = self.gates
        if rows_ is None:
            self.hint.setText('当前节拍不在这一类里。' if self.cur else '选一项：跳到那个场景与节拍，在右栏修改内容。' if self._rows else '')
        else:
            for i, (k, v) in enumerate(rows_):
                self.grid.addWidget(make_label(k, 'key', px=12), i, 0)
                lab = make_label(str(v), None, px=12, wrap=True, selectable=True)
                lab.setTextFormat(Qt.TextFormat.PlainText)
                self.grid.addWidget(lab, i, 1)
            self.hint.setText('内容在右栏修改（Ctrl+Z 撤销）。')
        on = rows_ is not None
        is_mv = on and self.sel and any(r[:2] == self.sel and r[2] == 'movie' for r in self._rows)
        for b in (self.open, self.delete):
            b.setVisible(on)
        self.open.setEnabled(on)
        self.delete.setEnabled(on and not g['why'])
        self.movie.setVisible(bool(is_mv))
        self.movie.setEnabled(bool(is_mv) and not g['why'] and not g['mv'])
        why = g['why'] if on else ''
        if not why and is_mv and g['mv']:
            why = f'选择影片：{g["mv"]}'
        self.why.setText(why)
        self.where.setText(g['add'] or g['where'])
        for b in self.add.values():
            b.setEnabled(not g['add'])

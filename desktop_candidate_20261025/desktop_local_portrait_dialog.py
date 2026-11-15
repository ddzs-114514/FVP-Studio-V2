# -*- coding: utf-8 -*-
"""第三十四阶段 PNG：素材库「本地 PNG」的两个对话框（只收集作者的选择；写入由主窗口一次完成、可撤销）。

・ImportDialog：同一套衣服 / 姿势的整张 PNG，一张一个表情。新角色 / 已有角色的新立绘，或追加到已有的本地立绘（画布固定）。
  尺寸不同按「底边居中 / 左上对齐 / 手动偏移」补透明边，不缩放。新立绘给默认显示高度与底边。
・ExprDialog：改名、排序、设为默认（排到第一）、替换图、删除（用到的表情要选替代）。确定后全工程引用一起改写。
"""
from __future__ import annotations

import os

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QDialogButtonBox, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

import desktop_actions as A
import desktop_local_portrait as LP
import desktop_model as M
import desktop_structure as ST
from desktop_extra_actions import _NoWheelSpin
from desktop_theme import CrystalButton, make_label

PV_W, PV_H = 200, 260


def _spin(lo, hi, v):
    s = _NoWheelSpin()
    s.setRange(lo, hi)
    s.setValue(v)
    return s


def _item(text, edit=False):
    it = QTableWidgetItem(text)
    if not edit:
        it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return it


def canvas_preview(img, canvas, off, w=PV_W, h=PV_H, note=''):
    """预览：整张画布（棋盘格＝透明）里放这一张图，虚线＝画布边，十字＝底边中点（锚点）。只为显示缩小，不改图。
    没有画布时是空白底；note＝写在空白底中间的一句（空状态用）。"""
    out = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(QColor('#10181c'))
    if not canvas:
        if note:
            p = QPainter(out)
            p.setPen(QColor('#8fa3a8'))
            p.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, note)
            p.end()
        return QPixmap.fromImage(out)
    W, H = canvas
    s = min((w - 12) / W, (h - 12) / H)
    r = QRectF((w - W * s) / 2, (h - H * s) / 2, W * s, H * s)
    p = QPainter(out)
    for yy in range(int(r.top()), int(r.bottom()), 8):
        for xx in range(int(r.left()), int(r.right()), 8):
            c = QColor('#2a3338') if ((xx - int(r.left())) // 8 + (yy - int(r.top())) // 8) % 2 else QColor('#1c2428')
            p.fillRect(QRectF(xx, yy, min(8, r.right() - xx), min(8, r.bottom() - yy)), c)
    if img is not None and not img.isNull():
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawImage(QRectF(r.left() + off[0] * s, r.top() + off[1] * s, img.width() * s, img.height() * s), img)
    pen = QPen(QColor('#82cbd9'), 1, Qt.PenStyle.DashLine)
    p.setPen(pen)
    p.drawRect(r.adjusted(0, 0, -1, -1))
    p.setPen(QPen(QColor('#ffffff'), 1.4))
    a = QPointF(r.center().x(), r.bottom())
    p.drawLine(a + QPointF(-7, 0), a + QPointF(7, 0))
    p.drawLine(a + QPointF(0, -7), a + QPointF(0, 7))
    p.end()
    return QPixmap.fromImage(out)


class ImportDialog(ST.Dlg):
    """导入本地 PNG。body＝追加到这个本地立绘（画布固定）；None＝新立绘（owner＝默认归属角色 ID，None＝新角色）。"""

    def __init__(self, parent, P, body=None, owner=None, pick=None):
        super().__init__(parent)
        self.P, self.body, self.pick = P, body, pick
        self.rows, self._canvas, self._offs = [], None, []
        self._ok, self._hint = None, ''         # 「确定」按钮；底部那行此刻显示的即时原因（不是确定后的写入拒绝）
        self.fixed =((body['local']['canvas']['width'], body['local']['canvas']['height']) if M.is_local(body) else None)
        self.setWindowTitle('本地 PNG' + (' · 追加表情' if body else ' · 导入'))
        v = QVBoxLayout(self)
        g = QGridLayout()
        g.setColumnStretch(1, 1)
        if body:
            v.addWidget(make_label(f'追加到「{body.get("label") or body["id"]}」 · 画布 {self.fixed[0]}×{self.fixed[1]}（固定）',
                                   None, px=13, bold=True, wrap=True))
            self.owner = self.char_name = self.label = None
        else:
            self.owner = ST._combo([('', '新角色')] + [(c['id'], c.get('name') or c['id']) for c in P.cast], owner or '')
            self.char_name = QLineEdit('新角色')
            self.label = QLineEdit('本地立绘')
            self.owner.currentIndexChanged.connect(lambda _i: self.char_name.setEnabled(not self.owner.currentData()))
            self.char_name.setEnabled(not self.owner.currentData())
            for r, (k, w) in enumerate((('归属', self.owner), ('角色名', self.char_name), ('立绘名', self.label))):
                g.addWidget(make_label(k, 'key', px=12), r, 0)
                g.addWidget(w, r, 1)
        v.addLayout(g)
        v.addWidget(make_label('同一套衣服 / 姿势的整张 PNG（8 位 RGBA），一张一个表情；尺寸不同只补透明边，不缩放。'
                               '用了本地 PNG 的工程要在桌面版编辑，当前网页版不支持。', 'dim', px=11, wrap=True))
        top = QHBoxLayout()
        self.b_add = CrystalButton('选择 PNG…')
        self.b_add.clicked.connect(self._pick)
        self.b_del = CrystalButton('移除')
        self.b_del.clicked.connect(self._remove)
        self.align = ST._combo(list(LP.ALIGN), 'bottom')
        self.align.currentIndexChanged.connect(lambda _i: self._recalc())
        self.ox, self.oy = _spin(0, M.LP_SIDE_MAX, 0), _spin(0, M.LP_SIDE_MAX, 0)
        for s in (self.ox, self.oy):
            s.valueChanged.connect(self._manual)
        for w in (self.b_add, self.b_del, make_label('对齐', 'key', px=12), self.align, make_label('X', 'key', px=12), self.ox,
                  make_label('Y', 'key', px=12), self.oy):
            top.addWidget(w)
        top.addStretch(1)
        v.addLayout(top)
        mid = QHBoxLayout()
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['表情名', '原图', '放在画布', '状态'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemChanged.connect(self._renamed)
        self.table.currentCellChanged.connect(lambda *_a: self._sel())
        mid.addWidget(self.table, 1)
        self.pv = QLabel()
        self.pv.setFixedSize(PV_W, PV_H)
        mid.addWidget(self.pv)
        v.addLayout(mid)
        self.canvas_lab = make_label('', 'dim', px=11, wrap=True)
        v.addWidget(self.canvas_lab)
        self.height = self.bottom = None
        if not body:
            h = QHBoxLayout()
            lo, hi = M.LP_SRC_RANGE['height']
            self.height = _spin(lo, hi, LP.DEF_SRC['height'])
            lo, hi = M.LP_SRC_RANGE['bottomY']
            self.bottom = _spin(lo, hi, LP.DEF_SRC['bottomY'])
            for w in (make_label('显示高度', 'key', px=12), self.height, make_label('底边 Y', 'key', px=12), self.bottom,
                      make_label('（1280×720 编辑坐标；高度含透明边）', 'dim', px=11)):
                h.addWidget(w)
            h.addStretch(1)
            v.addLayout(h)
        self.finish(v)
        bb = self.findChild(QDialogButtonBox)
        self._ok = next((b for b in bb.buttons() if bb.buttonRole(b) == QDialogButtonBox.ButtonRole.AcceptRole), None) if bb else None
        self.resize(760, 520)
        self._recalc()

    # ---- 文件
    def _pick(self):
        paths = self.pick() if self.pick else QFileDialog.getOpenFileNames(self, '选择 PNG（可多选）', '', 'PNG 图像 (*.png)')[0]
        if paths:                               # 取消选择＝什么都不动，已选的表情、对齐与偏移照旧
            self.add_paths(paths)

    def add_paths(self, paths):
        for p in paths:
            data, head, why = LP.read_png(p)
            self.rows.append({'name': M.trunc(os.path.splitext(os.path.basename(p))[0], 32) or f'表情{len(self.rows)}',
                              'path': p, 'data': data, 'head': head, 'why': why, 'ox': 0, 'oy': 0, 'img': None})
        self._fill()

    def _remove(self):
        i = self.table.currentRow()
        if 0 <= i < len(self.rows):
            self.rows.pop(i)
            self._fill()

    def _fill(self):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.rows))
        for i, r in enumerate(self.rows):
            self.table.setItem(i, 0, _item(r['name'], edit=True))
            self.table.setItem(i, 1, _item(f'{r["head"]["w"]}×{r["head"]["h"]}' if r['head'] else '—'))
            self.table.setItem(i, 2, _item(''))
            self.table.setItem(i, 3, _item(r['why'] or ''))
        self.table.blockSignals(False)
        if self.rows and self.table.currentRow() < 0:
            self.table.setCurrentCell(0, 0)
        self._recalc()

    def _renamed(self, it):
        if it.column() == 0 and 0 <= it.row() < len(self.rows):
            self.rows[it.row()]['name'] = it.text().strip()
            self._sync()

    def _manual(self):
        i = self.table.currentRow()
        if self.align.currentData() == 'manual' and 0 <= i < len(self.rows):
            self.rows[i]['ox'], self.rows[i]['oy'] = self.ox.value(), self.oy.value()
            self._recalc()

    def set_align(self, key, offsets=None):
        """检查用：选对齐方式（手动时 offsets＝[(x, y)]）。"""
        for r, o in zip(self.rows, offsets or []):
            r['ox'], r['oy'] = o
        self.align.setCurrentIndex(max(0, self.align.findData(key)))
        self._recalc()

    # ---- 画布
    def _ok_rows(self):
        return [r for r in self.rows if r['head']]

    def _recalc(self):
        man = self.align.currentData() == 'manual'
        for s in (self.ox, self.oy):
            s.setEnabled(man)
        ok = self._ok_rows()
        items = [{'name': r['name'], 'w': r['head']['w'], 'h': r['head']['h'], 'ox': r['ox'], 'oy': r['oy']} for r in ok]
        self._canvas, self._offs, why = LP.place(items, self.align.currentData(), self.fixed) if items else (None, [], '')
        for i, r in enumerate(self.rows):
            k = ok.index(r) if r in ok else -1
            it = self.table.item(i, 2)
            if it is not None:
                it.setText(f'{self._offs[k][0]}, {self._offs[k][1]}' if self._canvas and k >= 0 else '')
        bad = sum(1 for r in self.rows if not r['head'])
        if why:
            txt = why
        elif self._canvas:
            n = len(ok) + (len(self.body['local']['frames']) if self.body else 0)
            txt = f'画布 {self._canvas[0]}×{self._canvas[1]}（整组共用，底边中点＝锚点）· {n} 个表情'
            if n > M.LP_MAX_FRAMES or self._canvas[0] * self._canvas[1] * n > M.LP_MAX_GROUP:
                txt = f'表情太多：一组最多 {M.LP_MAX_FRAMES} 个、合计 4800 万像素'
        else:
            txt = '没有能用的 PNG' if self.rows else ''        # 空状态的提示在预览里，这里不重复
        if bad:
            txt += f'　（{bad} 张不能用，见「状态」）'
        self.canvas_lab.setText(txt)
        self._sel()

    def _sel(self):
        i = self.table.currentRow()
        r = self.rows[i] if 0 <= i < len(self.rows) else None
        ok = self._ok_rows()
        if r is not None and r in ok and self._canvas:
            if r['img'] is None:
                r['img'] = QImage.fromData(QByteArray(r['data']), 'PNG')
            off = self._offs[ok.index(r)]
            for s, v in ((self.ox, off[0]), (self.oy, off[1])):
                s.blockSignals(True)
                s.setValue(v)
                s.blockSignals(False)
            self.pv.setPixmap(canvas_preview(r['img'], self._canvas, off))
        else:
            self.pv.setPixmap(canvas_preview(None, self._canvas, (0, 0), note='' if self.rows else '选择 PNG 后在此预览'))
        self._sync()

    def _sync(self):
        """按钮跟着现在的选择：没有 PNG＝「移除」「确定」灰掉；「确定」只在 problem() 为空时可用（确定后照旧再查一遍）。
        有 PNG 但不能导入时，具体原因写在底部那行（画布行已经写明的不重复）；确定后写入被拒绝的原因（show_error）不在这里清掉。"""
        if self._ok is None:
            return
        why = self.problem()
        self.b_del.setEnabled(0 <= self.table.currentRow() < len(self.rows))
        self._ok.setEnabled(not why)
        self._ok.setToolTip(why)
        live = why if self.rows and why != self.canvas_lab.text() else ''
        if live:
            self.err.setText(live)
            self.err.show()
        elif self._hint and self.err.text() == self._hint:
            self.err.setText('')
            self.err.hide()
        self._hint = live

    def problem(self):
        bad = [r for r in self.rows if not r['head']]
        if not self.rows:
            return '先选择 PNG'
        if bad:
            return f'「{bad[0]["name"]}」{bad[0]["why"]}（移除后再导入）'
        if any(not r['name'] for r in self.rows):
            return '表情名不能为空'
        txt = self.canvas_lab.text()
        return '' if self._canvas and not txt.startswith('表情太多') else (txt or '画布无效')

    def value(self):
        return {'body': self.body['id'] if self.body else None,
                'owner': (self.owner.currentData() or None) if self.owner is not None else None,
                'char_name': self.char_name.text().strip() if self.char_name is not None else '',
                'label': self.label.text().strip() if self.label is not None else '',
                'height': self.height.value() if self.height else None, 'bottomY': self.bottom.value() if self.bottom else None,
                'canvas': self._canvas, 'items': [dict(r, off=o) for r, o in zip(self._ok_rows(), self._offs)]}


class ExprDialog(ST.Dlg):
    """本地立绘的表情：改名 / 排序 / 设默认 / 替换图 / 删除。counts＝旧表情号 → 全工程引用次数；
    put(path) → (帧字段, 原因)：替换图按固定画布补边并放进暂存。"""

    def __init__(self, parent, P, body, counts, put, pick=None):
        super().__init__(parent)
        self.body, self.counts, self.put, self.pick = body, counts, put, pick
        self.rows = [dict(f, old=i) for i, f in enumerate(body['local']['frames'])]
        self.subs = {}                 # 删除的旧表情号 → 替代的那一行（对象）
        cv = body['local']['canvas']
        self.setWindowTitle('本地 PNG · 表情')
        v = QVBoxLayout(self)
        v.addWidget(make_label(f'「{body.get("label") or body["id"]}」 · 画布 {cv["width"]}×{cv["height"]}（固定）· 第一个＝默认表情',
                               None, px=13, bold=True, wrap=True))
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(['表情名', '用到'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemChanged.connect(self._renamed)
        v.addWidget(self.table, 1)
        row = QHBoxLayout()
        for text, fn in (('上移', lambda: self.move(self.table.currentRow(), -1)), ('下移', lambda: self.move(self.table.currentRow(), 1)),
                         ('设为默认', lambda: self.set_default(self.table.currentRow())), ('替换图…', self._replace),
                         ('删除', self._delete)):
            b = CrystalButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        sub = QHBoxLayout()
        self.sub_lab = make_label('', 'dim', px=11, wrap=True)
        self.sub = A._Combo()
        self.sub_ok = CrystalButton('改用它并删除')
        self.sub_ok.clicked.connect(self._delete_confirm)
        for w in (self.sub_lab, self.sub, self.sub_ok):
            sub.addWidget(w)
            w.hide()
        sub.addStretch(1)
        v.addLayout(sub)
        self.note = make_label('改名不影响引用；排序 / 设默认 / 删除会一起改写所有场景（含没展开的分支）、初始角色与换装里的表情号，'
                               '一次撤销恢复。', 'dim', px=11, wrap=True)
        v.addWidget(self.note)
        self.finish(v)
        self.resize(560, 440)
        self._fill(0)

    def _uses(self, r):
        """这一行此刻承担的引用：自己原来的＋删掉的表情改用它的。"""
        own = self.counts.get(r['old'], 0) if r.get('old') is not None else 0
        return own + sum(self.counts.get(k, 0) for k, t in self.subs.items() if t is r)

    def _fill(self, cur):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.rows))
        for i, r in enumerate(self.rows):
            self.table.setItem(i, 0, _item(r['name'], edit=True))
            n = self._uses(r)
            self.table.setItem(i, 1, _item(f'{n} 处' if n else '—'))
        self.table.blockSignals(False)
        if self.rows:
            self.table.setCurrentCell(max(0, min(cur, len(self.rows) - 1)), 0)

    def _renamed(self, it):
        if it.column() == 0 and 0 <= it.row() < len(self.rows):
            self.rows[it.row()]['name'] = it.text().strip()

    def rename(self, i, name):
        if 0 <= i < len(self.rows):
            self.rows[i]['name'] = name.strip()
            self._fill(i)

    def move(self, i, d):
        j = i + d
        if 0 <= i < len(self.rows) and 0 <= j < len(self.rows):
            self.rows[i], self.rows[j] = self.rows[j], self.rows[i]
            self._fill(j)

    def set_default(self, i):
        if 0 < i < len(self.rows):
            self.rows.insert(0, self.rows.pop(i))
            self._fill(0)

    def _replace(self):
        i = self.table.currentRow()
        if not 0 <= i < len(self.rows):
            return
        p = self.pick() if self.pick else QFileDialog.getOpenFileName(self, '替换这个表情的 PNG', '', 'PNG 图像 (*.png)')[0]
        if p:
            self.replace(i, p)

    def replace(self, i, path):
        """换成新图（新文件，旧文件不删）；表情号与名字不变。返回原因或 ''。"""
        f, why = self.put(path)
        if why:
            self.show_error(why)
            return why
        self.rows[i].update(file=f['file'], size=f['size'], sha256=f['sha256'])
        self.show_error('')
        self._fill(i)
        return ''

    def _delete(self):
        i = self.table.currentRow()
        if not 0 <= i < len(self.rows):
            return
        if len(self.rows) == 1:
            self.show_error('至少要留一个表情')
            return
        if self._uses(self.rows[i]):
            self._pending = i
            self.sub.clear()
            for j, r in enumerate(self.rows):
                if j != i:
                    self.sub.addItem(r['name'], j)
            self.sub_lab.setText(f'「{self.rows[i]["name"]}」用到 {self._uses(self.rows[i])} 处，改用：')
            for w in (self.sub_lab, self.sub, self.sub_ok):
                w.show()
            return
        self.delete(i)

    def _delete_confirm(self):
        i = getattr(self, '_pending', None)
        if i is not None and self.sub.currentData() is not None:
            self.delete(i, self.sub.currentData())
        for w in (self.sub_lab, self.sub, self.sub_ok):
            w.hide()

    def delete(self, i, sub=None):
        """删除第 i 行；用到的要给替代行 sub。返回原因或 ''。"""
        if not 0 <= i < len(self.rows) or len(self.rows) == 1:
            return '至少要留一个表情'
        r = self.rows[i]
        target = self.rows[sub] if sub is not None and sub != i and 0 <= sub < len(self.rows) else None
        if self._uses(r):
            if target is None:
                return '这个表情还在用：先选一个替代表情'
            self.subs[r['old']] = target
        for k, t in list(self.subs.items()):
            if t is r:                          # 之前改用它的，跟着改用它的替代
                self.subs[k] = target
        self.rows.pop(i)
        self._fill(i)
        return ''

    def problem(self):
        if any(not r['name'] for r in self.rows):
            return '表情名不能为空'
        if any(t is None or t not in self.rows for t in self.subs.values()):
            return '有删除的表情没有可用的替代'
        return ''

    def value(self):
        """(新的帧列表, 旧表情号 → 新表情号)。"""
        frames = [{k: r[k] for k in M.LP_FRAME_KEYS} for r in self.rows]
        m = {r['old']: i for i, r in enumerate(self.rows) if r.get('old') is not None}
        for old, t in self.subs.items():
            m[old] = self.rows.index(t)
        return frames, m

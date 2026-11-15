# -*- coding: utf-8 -*-
"""章节流程（只读）：章节入口 → 场景节点 → 章节出口，连线只走直线与直角。

连线就是各场景的出口（工程里不另存连线）：顺序 / 跳转 / 选项 / 条件 / 章节结束。
「顺序进入下一场景」以章内顺序为准，章的最后＝结束（不自动进入下一章）。
单击节点＝选中该场景；单击节点里的去向行＝前往目标场景（可以是别的章）；双击＝在「舞台与时间轴」打开。
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (QFrame, QGraphicsItem, QGraphicsObject, QGraphicsScene, QGraphicsView, QHBoxLayout,
                               QScrollArea, QWidget)

import desktop_model as M
from desktop_theme import (C, CrystalButton, PanelFrame, draw_constellation, draw_diamond, draw_l_corners, make_label,
                           qc, ui_font)

NODE_W = 440
ROW_H = 21
HEAD_H = 48
EDGE_STYLE = {'next': (C['accent'], Qt.PenStyle.SolidLine, '→'), 'jump': (C['warn'], Qt.PenStyle.DashLine, '⇢'),
              'choice': (C['transition'], Qt.PenStyle.SolidLine, '◇'), 'then': (C['leaf'], Qt.PenStyle.SolidLine, '◇'),
              'else': ('#9fb7bf', Qt.PenStyle.SolidLine, '◇'), 'end': (C['text_mut'], Qt.PenStyle.SolidLine, '■')}
LEGEND = ('→ 顺序进入下一场景　⇢ 跳转　◇ 选项 / 条件（按路线标记）　■ 章节结束　↗ 去别的章　'
          '◆字＝场景之间的衔接画面（切 / 黑 / 白 / 溶 / 罩）　· 只读：连线不能在这里修改')


class SceneNode(QGraphicsObject):
    def __init__(self, P, sid, idx, selected):
        super().__init__()
        self.P, self.sid, self.idx, self.selected = P, sid, idx, selected
        self.sc = P.scenes[sid]
        self.edges = P.exits(sid)
        self.tx, self.tx_default = P.tx_of(self.sc['exit'])
        self.h = HEAD_H + ROW_H * len(self.edges) + 8
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f'{P.scene_tag(sid)} {self.sc["title"] or "（无标题）"}\n单击选中 · 双击在舞台与时间轴打开')

    def boundingRect(self):
        return QRectF(-3, -6, NODE_W + 6, self.h + 9)

    def row_rect(self, i):
        return QRectF(8, HEAD_H + i * ROW_H, NODE_W - 16, ROW_H)

    def row_at(self, pos):
        for i, e in enumerate(self.edges):
            if self.row_rect(i).contains(pos):
                return e
        return None

    def port_y(self, i):
        return HEAD_H + i * ROW_H + ROW_H / 2

    def paint(self, p, _opt, _w=None):
        P, sc = self.P, self.sc
        r = QRectF(0, 0, NODE_W, self.h)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.selected:
            g = QLinearGradient(0, 0, NODE_W, 0)
            g.setColorAt(0, qc(C['active'], .32))
            g.setColorAt(1, qc(C['active'], .08))
            p.fillRect(r, g)
        else:
            p.fillRect(r, QColor(11, 106, 136, 62))
        p.fillRect(QRectF(0, 0, NODE_W, 25), QColor(8, 30, 38, 120))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setPen(QPen(QColor(238, 252, 252, 150), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(r.adjusted(.5, .5, -.5, -.5))
        p.setPen(QPen(QColor(189, 238, 247, 60), 1))
        p.drawRect(r.adjusted(3.5, 3.5, -3.5, -3.5))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.selected:
            p.fillRect(QRectF(0, 0, 2, self.h), QColor(C['white']))
            draw_l_corners(p, r.adjusted(-3, -3, 3, 3), size=10)
        # 抬头：序号 + 标题 + 出口小标
        badge, kind = P.exit_badge(self.sid)
        bf = ui_font(12, bold=True)
        bw = QFontMetrics(bf).horizontalAdvance(badge) + 6
        p.setFont(ui_font(13, bold=True))
        p.setPen(qc('#ffffff'))
        num = f'#{self.idx + 1}'
        nw = QFontMetrics(p.font()).horizontalAdvance(num)
        p.drawText(QRectF(12, 0, nw + 4, 25), Qt.AlignmentFlag.AlignVCenter, num)
        title = sc['title'] or '（无标题）'
        tf = ui_font(13)
        p.setFont(tf)
        p.setPen(qc(C['text_hi']))
        tmax = NODE_W - nw - bw - 40
        p.drawText(QRectF(20 + nw, 0, tmax, 25), Qt.AlignmentFlag.AlignVCenter,
                   QFontMetrics(tf).elidedText(title, Qt.TextElideMode.ElideRight, int(tmax)))
        tw = min(tmax, QFontMetrics(tf).horizontalAdvance(title))
        if NODE_W - bw - 20 - (24 + nw + tw) > 60:
            draw_constellation(p, QRectF(28 + nw + tw, 3, min(120, NODE_W - bw - 46 - nw - tw), 19), alpha=.32)
        p.setFont(bf)
        p.setPen(qc({'x': C['warn'], 'end': C['text_mut'], 'bad': C['err'], 'fork': C['transition']}.get(kind, C['accent'])))
        p.drawText(QRectF(NODE_W - bw - 10, 0, bw, 25), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, badge)
        # 场景概要
        n_beats = len(P.all_beats(sc))
        bg = P.asset(sc['setup'].get('bg'))
        meta = [self.sid, f'{n_beats} 拍', f'{len(sc["actors"])} 名角色', f'开场 {bg["res"] if bg else "无背景"}']
        if sc['setup'].get('cg'):
            meta.append('有 CG')
        if any(b['kind'] == 'transition' for b in P.all_beats(sc)):
            meta.append('◆场景内转场')
        mf = ui_font(11)
        p.setFont(mf)
        p.setPen(qc(C['text_dim']))
        p.drawText(QRectF(12, 26, NODE_W - 24, 20), Qt.AlignmentFlag.AlignVCenter,
                   QFontMetrics(mf).elidedText(' · '.join(meta), Qt.TextElideMode.ElideRight, NODE_W - 24))
        p.fillRect(QRectF(8, HEAD_H - 2, NODE_W - 16, 1), QColor(174, 214, 223, 40))
        # 去向行
        rf = ui_font(12)
        fm = QFontMetrics(rf)
        for i, e in enumerate(self.edges):
            rr = self.row_rect(i)
            col, _, icon = EDGE_STYLE[e['kind']]
            p.setFont(ui_font(12, bold=True))
            p.setPen(qc(col))
            p.drawText(QRectF(rr.left(), rr.top(), 16, rr.height()), Qt.AlignmentFlag.AlignCenter, icon)
            if e['target']:
                if e['broken']:
                    dest, dcol = f'「{e["target"]}」（目标已不存在）', C['err']
                else:
                    t = P.scenes[e['target']]
                    dest = f'{"↗ " if e["cross"] else ""}{P.scene_tag(e["target"])} {t["title"] or "（无标题）"}'
                    dcol = C['warn'] if e['cross'] else C['text']
                label = f'{e["label"]}  →  '
            else:
                dest, dcol, label = '', C['text'], e['label']
            if e['effects']:
                label = label.replace('  →  ', f'（{P.effects_text(e["effects"])}）  →  ')
            avail = rr.width() - 50
            p.setFont(rf)
            lw = min(fm.horizontalAdvance(label), avail * (.62 if dest else 1))
            p.setPen(qc(C['text_mut'] if e['kind'] == 'end' else '#d9eef2'))
            p.drawText(QRectF(rr.left() + 20, rr.top(), lw, rr.height()), Qt.AlignmentFlag.AlignVCenter,
                       fm.elidedText(label, Qt.TextElideMode.ElideRight, int(lw)))
            if dest:
                p.setPen(qc(dcol))
                dw = avail - lw
                p.drawText(QRectF(rr.left() + 20 + lw, rr.top(), dw, rr.height()), Qt.AlignmentFlag.AlignVCenter,
                           fm.elidedText(dest, Qt.TextElideMode.ElideRight, int(dw)))
                # 衔接画面：菱形 + 简称（默认值显示为淡色）
                cx, cy = rr.right() - 10, rr.center().y()
                draw_diamond(p, cx, cy, 8, fill='#1d4f5d' if self.tx_default else '#2b6f80', inner=None,
                             stroke='#bfeaf2' if not self.tx_default else '#7f9ca4', ratio=1)
                p.setFont(ui_font(11, bold=True))
                p.setPen(qc('#ffffff' if not self.tx_default else C['text_mut']))
                p.drawText(QRectF(cx - 8, cy - 8, 16, 16), Qt.AlignmentFlag.AlignCenter, M.TX_SHORT[self.tx['type']])


class FlowView(QGraphicsView):
    sceneSelected = Signal(str)
    sceneOpened = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setBackgroundBrush(QColor('#1a2a30'))
        self.nodes = {}
        self.first_scene = None

    def show_message(self, text):
        self._scene.clear()
        self.nodes = {}
        t = self._scene.addSimpleText(text, ui_font(14))
        t.setBrush(qc(C['text_mut']))
        self._scene.setSceneRect(QRectF(0, 0, 500, 200))

    def show_chapter(self, P, ch, selected=None):
        self._scene.clear()
        self.nodes = {}
        x0, y = 40.0, 14.0
        lanes_x = x0 + NODE_W + 26
        self.first_scene = ch['scenes'][0]
        # 章节入口门
        gate = self._gate(x0, y, f'▸ 章节入口　→　#1 {P.scenes[ch["scenes"][0]]["title"] or "（无标题）"}', C['accent'])
        gate.setData(0, ch['scenes'][0])
        y += 34
        self._arrow_down(x0 + NODE_W / 2, y, y + 22, C['accent'])
        y += 24
        for i, sid in enumerate(ch['scenes']):
            n = SceneNode(P, sid, i, sid == selected)
            n.setPos(x0, y)
            self._scene.addItem(n)
            self.nodes[sid] = n
            y += n.h + 34
        # 连线：顺序＝节点之间的竖线；其他本章目标＝右侧走廊的直角线（每条线一条走廊）
        lane = 0
        for i, sid in enumerate(ch['scenes']):
            n = self.nodes[sid]
            for r, e in enumerate(n.edges):
                tgt = e['target']
                if not tgt or e['broken'] or e['cross'] or tgt not in self.nodes:
                    continue
                col, style, _ = EDGE_STYLE[e['kind']]
                t = self.nodes[tgt]
                if e['kind'] == 'next' and i + 1 < len(ch['scenes']) and ch['scenes'][i + 1] == tgt:
                    self._arrow_down(x0 + NODE_W / 2, n.y() + n.h, t.y() - 2, col)
                    continue
                lx = lanes_x + 16 * lane
                lane += 1
                y1, y2 = n.y() + n.port_y(r), t.y() + 12
                path = QPainterPath(QPointF(x0 + NODE_W, y1))
                path.lineTo(lx, y1)
                path.lineTo(lx, y2)
                path.lineTo(x0 + NODE_W + 7, y2)
                pen = QPen(qc(col, .9), 1.4)
                pen.setStyle(style)
                it = self._scene.addPath(path, pen)
                it.setZValue(-1)
                self._head(QPointF(x0 + NODE_W + 1, y2), col, left=True)
        # 章节出口门
        ends, outs = P.chapter_exits(ch)
        lines = [f'#{i + 1} {P.scenes[s]["title"] or "（无标题）"}　■ 结束' for i, s in ends]
        lines += [f'#{i + 1} {P.scenes[s]["title"] or "（无标题）"}　↗ {P.scene_tag(t)} {P.scenes[t]["title"]}' for i, s, t in outs]
        gate = self._gate(x0, y, '▸ 章节出口', C['text_mut'], lines or ['（本章没有结束或去别章的出口）'])
        right = lanes_x + 16 * max(lane, 1) + 20
        self._scene.setSceneRect(QRectF(0, 0, max(right, x0 + NODE_W + 60), gate.y() + gate.boundingRect().height() + 20))
        if selected in self.nodes:
            n = self.nodes[selected]
            self.ensureVisible(QRectF(n.x(), n.y(), NODE_W, min(n.h, 200)), 40, 40)
        else:
            self.verticalScrollBar().setValue(0)

    def _gate(self, x, y, title, col, lines=()):
        h = 26 + 18 * len(lines) + (6 if lines else 0)
        r = self._scene.addRect(QRectF(0, 0, NODE_W, h), QPen(qc(col, .7), 1), QColor(8, 30, 38, 150))
        r.setPos(x, y)
        r.setCursor(Qt.CursorShape.PointingHandCursor)
        t = self._scene.addSimpleText(title, ui_font(12, bold=True))
        t.setBrush(qc(col))
        t.setParentItem(r)
        t.setPos(12, 5)
        for i, s in enumerate(lines):
            lt = self._scene.addSimpleText(s, ui_font(12))
            lt.setBrush(qc(C['text']))
            lt.setParentItem(r)
            lt.setPos(28, 26 + 18 * i)
        # 双线：章与章之间的衔接用双线标出
        for dy in (-3, h + 2):
            ln = self._scene.addLine(0, dy, NODE_W, dy, QPen(qc(col, .45), 1))
            ln.setParentItem(r)
        return r

    def _head(self, pt, col, left=False):
        if left:
            poly = QPolygonF([pt, QPointF(pt.x() + 8, pt.y() - 4.5), QPointF(pt.x() + 8, pt.y() + 4.5)])
        else:
            poly = QPolygonF([pt, QPointF(pt.x() - 4.5, pt.y() - 8), QPointF(pt.x() + 4.5, pt.y() - 8)])
        it = self._scene.addPolygon(poly, QPen(Qt.PenStyle.NoPen), qc(col))
        it.setZValue(2)

    def _arrow_down(self, x, y1, y2, col):
        it = self._scene.addLine(x, y1, x, y2 - 6, QPen(qc(col, .9), 1.4))
        it.setZValue(-1)
        self._head(QPointF(x, y2), col)

    def _node_at(self, pos):
        it = self.itemAt(pos)
        while it is not None and not isinstance(it, SceneNode) and it.data(0) is None:
            it = it.parentItem()
        return it

    def mousePressEvent(self, e):
        it = self._node_at(e.position().toPoint())
        if isinstance(it, SceneNode):
            local = it.mapFromScene(self.mapToScene(e.position().toPoint()))
            edge = it.row_at(local)
            if edge and edge['target'] and not edge['broken']:
                self.sceneSelected.emit(edge['target'])
            else:
                self.sceneSelected.emit(it.sid)
            return
        if it is not None and it.data(0):
            self.sceneSelected.emit(it.data(0))
            return
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        it = self._node_at(e.position().toPoint())
        if isinstance(it, SceneNode):
            self.sceneOpened.emit(it.sid)
            return
        super().mouseDoubleClickEvent(e)


class FlowPage(PanelFrame):
    sceneSelected = Signal(str)
    sceneOpened = Signal(str)
    chapterSelected = Signal(str)

    def __init__(self, parent=None):
        super().__init__('章节流程', 'CHAPTER FLOW', parent)
        self.note = self.header.add_widget(make_label('', 'dim'))
        self.chain = QScrollArea()
        self.chain.setFixedHeight(34)
        self.chain.setWidgetResizable(True)
        self.chain.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._chain_host = QWidget()
        self._chain_lay = QHBoxLayout(self._chain_host)
        self._chain_lay.setContentsMargins(2, 3, 2, 3)
        self._chain_lay.setSpacing(6)
        self.chain.setWidget(self._chain_host)
        self.body.addWidget(self.chain)
        self.view = FlowView()
        self.body.addWidget(self.view, 1)
        self.legend = make_label(LEGEND, 'dim', px=11, wrap=True)
        self.body.addWidget(self.legend)
        self.view.sceneSelected.connect(self.sceneSelected)
        self.view.sceneOpened.connect(self.sceneOpened)
        self._chain_key = None

    @staticmethod
    def _chip(c):
        """顶部章节按钮的文字与提示（也用作是否要重建的依据）。"""
        return (f'{c["title"]}（{len(c["scenes"])}）' + ('　测试章' if c.get('test') else ''),
                c.get('note') or c['title'])

    def _rebuild_chain(self, P, ch):
        while self._chain_lay.count():
            w = self._chain_lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        for i, c in enumerate(P.chapters):
            if i:
                self._chain_lay.addWidget(make_label('⇒', 'muted', px=14))
            text, tip = self._chip(c)
            b = CrystalButton(text, primary=c is ch)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, cid=c['id']: self.chapterSelected.emit(cid))
            self._chain_lay.addWidget(b)
        self._chain_lay.addStretch(1)

    def show_empty(self, text):
        self.note.setText('')
        self._rebuild_chain_empty()
        self.view.show_message(text)

    def _rebuild_chain_empty(self):
        while self._chain_lay.count():
            w = self._chain_lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        self._chain_key = None

    def show_chapter(self, P, ch, selected=None):
        # 章名 / 场景数 / 测试章 / 说明 / 顺序 / 增删（含撤销重做）都会改变按钮，同一章内也要重建；没变就不重建
        key = (id(P), ch['id'], tuple((c['id'],) + self._chip(c) for c in P.chapters))
        if key != self._chain_key:
            self._rebuild_chain(P, ch)
            self._chain_key = key
        idx = P.chapter_index(ch)
        self.note.setText(f'第 {idx + 1} / {len(P.chapters)} 章 · {len(ch["scenes"])} 个场景' + (f' · {ch["note"]}' if ch.get('note') else ''))
        self.view.show_chapter(P, ch, selected)

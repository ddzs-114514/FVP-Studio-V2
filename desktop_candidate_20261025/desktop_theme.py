# -*- coding: utf-8 -*-
"""桌面候选版的主题：配色、QSS 与 QPainter 自绘装饰。

配色与装饰规则按已确认的设计稿（深青绿底、半透明面板、细双线、四角亮线、水晶小菱形、
水晶竖轨、星座线、叶蔓）。全部是自绘几何，不含也不描摹任何原作图像。
"""
from __future__ import annotations

import os

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QLinearGradient,
                           QPainter, QPainterPath, QPalette, QPen, QPolygonF)
from PySide6.QtWidgets import (QAbstractButton, QButtonGroup, QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QStyleFactory,
                               QStyleOptionViewItem, QVBoxLayout, QWidget)

FONT_FAMILIES = ['Microsoft YaHei UI', 'Microsoft YaHei', 'Segoe UI', 'SimSun']
MONO_FAMILIES = ['Consolas', 'Microsoft YaHei UI']

C = {
    'bg': '#233238', 'menubar': '#1c2b31', 'status': '#284952', 'stage_bg': '#162228',
    'title0': '#26535f', 'title1': '#234955', 'title2': '#366e7b',
    'text': '#edf9fc', 'text_hi': '#f4fdff', 'text_mut': '#b2cbd2', 'text_dim': '#86a2aa', 'key': '#9fbcc4',
    'accent': '#bfeaf2', 'leaf': '#55e7e3', 'warn': '#f0c46c', 'err': '#ff9d92', 'err_text': '#ffd6d0',
    'input': '#112026', 'input_line': '#7eabb8', 'btn_line': '#aed6df', 'active': '#82cbd9', 'white': '#eaffff',
    # 时间轴各轨（声音三色沿用现行 Studio）
    'camera': '#8fa8e8', 'stage': '#b9a6e0', 'transition': '#d9a3d0', 'bgm': '#d6a35a', 'se': '#c9b27a',
    'voice': '#e0a6b8', 'beat': '#9fb7bf',
}

BADGE_ROLE = Qt.ItemDataRole.UserRole + 20
BADGE_KIND_ROLE = Qt.ItemDataRole.UserRole + 21
SUB_ROLE = Qt.ItemDataRole.UserRole + 22


def qc(spec, a=None):
    c = QColor(spec)
    if a is not None:
        c.setAlphaF(a)
    return c


def ui_font(px=12, bold=False, light=False, mono=False):
    f = QFont()
    f.setFamilies(MONO_FAMILIES if mono else FONT_FAMILIES)
    f.setPixelSize(px)
    if bold:
        f.setWeight(QFont.Weight.DemiBold)
    elif light:
        f.setWeight(QFont.Weight.Light)
    return f


def load_offscreen_fonts():
    """offscreen 平台没有系统字体：只在本进程内读取 Windows 已安装的字体文件（只读，不安装、不修改系统）。"""
    if QGuiApplication.platformName() != 'offscreen':
        return []
    windows = os.environ.get('WINDIR') or os.environ.get('SystemRoot')
    if not windows:
        return []
    root = os.path.join(windows, 'Fonts')
    loaded = []
    for name in ('msyh.ttc', 'msyhl.ttc', 'msyhbd.ttc', 'segoeui.ttf', 'segoeuil.ttf', 'consola.ttf'):
        path = os.path.join(root, name)
        if os.path.isfile(path) and QFontDatabase.addApplicationFont(path) >= 0:
            loaded.append(name)
    return loaded


QSS = f"""
QMainWindow {{ background: {C['bg']}; }}
QMainWindow::separator {{ background: {C['bg']}; width: 4px; height: 4px; }}
QWidget {{ color: {C['text']}; }}
QMenuBar {{ background: {C['menubar']}; color: #dcf1f5; border-bottom: 1px solid #2f4a52; padding: 1px 6px; }}
QMenuBar::item {{ padding: 4px 11px; background: transparent; }}
QMenuBar::item:selected {{ background: rgba(130,203,217,0.18); }}
QMenu {{ background: #1a2a30; border: 1px solid {C['input_line']}; padding: 4px; }}
QMenu::item {{ padding: 5px 26px 5px 20px; }}
QMenu::item:selected {{ background: rgba(130,203,217,0.24); }}
QMenu::item:disabled {{ color: #6f8a92; }}
QMenu::separator {{ height: 1px; background: #3d5a63; margin: 4px 6px; }}
QToolTip {{ background: #102028; color: {C['text']}; border: 1px solid {C['input_line']}; padding: 4px 6px; }}
QToolBar {{ border: 0; padding: 0; spacing: 0; background: {C['title1']}; }}
QStatusBar {{ background: {C['status']}; color: #d7eef2; border-top: 1px solid rgba(177,227,237,0.55); }}
QStatusBar::item {{ border: 0; }}
QStatusBar QLabel {{ color: #d7eef2; padding: 0 8px; }}
QScrollBar:vertical {{ background: rgba(0,0,0,0.18); width: 10px; margin: 0; }}
QScrollBar:horizontal {{ background: rgba(0,0,0,0.18); height: 10px; margin: 0; }}
QScrollBar::handle {{ background: rgba(174,214,223,0.34); min-width: 24px; min-height: 24px; }}
QScrollBar::handle:hover {{ background: rgba(174,214,223,0.55); }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QComboBox {{ background: {C['input']}; border: 1px solid rgba(126,171,184,0.8); padding: 3px 8px; min-height: 18px; }}
QComboBox:hover {{ border-color: {C['accent']}; }}
QComboBox::drop-down {{ border: 0; width: 18px; }}
QComboBox QAbstractItemView {{ background: {C['input']}; border: 1px solid {C['input_line']};
    selection-background-color: rgba(130,203,217,0.3); outline: 0; }}
QPlainTextEdit {{ background: {C['input']}; border: 1px solid rgba(126,171,184,0.8); padding: 3px 4px;
    selection-background-color: rgba(130,203,217,0.38); }}
QPlainTextEdit:focus {{ border: 1px solid {C['accent']}; }}
QListWidget, QTreeWidget, QListView, QTreeView {{ background: transparent; border: 0; outline: 0;
    selection-background-color: transparent; }}
QTreeView::item, QListView::item {{ padding: 2px 0; }}
QTreeView::item:selected, QListView::item:selected {{ background: transparent; }}
QScrollArea {{ background: transparent; border: 0; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QSplitter::handle {{ background: transparent; }}
QGraphicsView {{ background: {C['stage_bg']}; border: 0; }}
QLabel[role="muted"] {{ color: {C['text_mut']}; }}
QLabel[role="dim"] {{ color: {C['text_dim']}; }}
QLabel[role="key"] {{ color: {C['key']}; }}
QLabel[role="warn"] {{ color: {C['warn']}; }}
QLabel[role="err"] {{ color: {C['err_text']}; }}
QLabel[role="note"] {{ color: #d9eef2; background: rgba(240,196,108,0.07); border: 1px solid rgba(240,196,108,0.45); padding: 6px 8px; }}
QLabel[role="ro"] {{ color: {C['warn']}; border: 1px solid rgba(240,196,108,0.75); background: rgba(240,196,108,0.10); padding: 3px 9px; }}
QPushButton[flat="true"] {{ background: transparent; border: 0; color: {C['accent']}; text-align: left; padding: 2px 4px; }}
QPushButton[flat="true"]:hover {{ color: #ffffff; text-decoration: underline; }}
QMessageBox {{ background: #1f2f35; }}
QMessageBox QLabel {{ color: {C['text']}; }}
QDialog {{ background: #1f2f35; }}
"""


def apply_theme(app):
    app.setStyle(QStyleFactory.create('Fusion'))
    pal = QPalette()
    for role, col in ((QPalette.ColorRole.Window, C['bg']), (QPalette.ColorRole.WindowText, C['text']),
                      (QPalette.ColorRole.Base, C['input']), (QPalette.ColorRole.AlternateBase, '#1a2a30'),
                      (QPalette.ColorRole.Text, C['text']), (QPalette.ColorRole.Button, '#1f3a42'),
                      (QPalette.ColorRole.ButtonText, C['text']), (QPalette.ColorRole.ToolTipBase, '#102028'),
                      (QPalette.ColorRole.ToolTipText, C['text']), (QPalette.ColorRole.PlaceholderText, C['text_dim']),
                      (QPalette.ColorRole.Link, C['accent']), (QPalette.ColorRole.HighlightedText, '#ffffff')):
        pal.setColor(role, QColor(col))
    pal.setColor(QPalette.ColorRole.Highlight, qc(C['active'], .35))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor('#6f8a92'))
    app.setPalette(pal)
    app.setFont(ui_font(12))
    app.setStyleSheet(QSS)


def set_role(label, role):
    label.setProperty('role', role)
    label.style().unpolish(label)
    label.style().polish(label)
    return label


def make_label(text='', role=None, px=None, bold=False, wrap=False, mono=False, selectable=False):
    lab = QLabel(text)
    if role:
        lab.setProperty('role', role)
    if px or bold or mono:
        lab.setFont(ui_font(px or 12, bold=bold, mono=mono))
    lab.setWordWrap(wrap)
    if selectable:
        lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lab


# ---------------------------------------------------------------- 自绘装饰
def draw_diamond(p, cx, cy, r, fill='#298bad', inner='#4ee0fe', stroke=None, ratio=.62):
    w = r * ratio
    p.save()
    p.setPen(QPen(qc(stroke), .8) if stroke else Qt.PenStyle.NoPen)
    p.setBrush(qc(fill))
    p.drawPolygon(QPolygonF([QPointF(cx, cy - r), QPointF(cx + w, cy), QPointF(cx, cy + r), QPointF(cx - w, cy)]))
    if inner:
        r2, w2 = r * .45, w * .45
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qc(inner, .9))
        p.drawPolygon(QPolygonF([QPointF(cx, cy - r2), QPointF(cx + w2, cy), QPointF(cx, cy + r2), QPointF(cx - w2, cy)]))
    p.restore()


def draw_panel(p, r, corners=True, crystals=True, fill=True):
    """半透明面板：外白线 + 内缩 3px 淡青线（细双线）＋ 四角 14px 亮角线 ＋ 上两角水晶小菱形。"""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    if fill:
        p.fillRect(r, QColor(11, 106, 136, 51))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(238, 252, 252, 165), 1))
    p.drawRect(r.adjusted(.5, .5, -.5, -.5))
    p.setPen(QPen(QColor(189, 238, 247, 66), 1))
    p.drawRect(r.adjusted(3.5, 3.5, -3.5, -3.5))
    if corners:
        p.setPen(QPen(QColor(234, 255, 255, 245), 2))
        L = 14
        x0, y0, x1, y1 = r.left() + 1, r.top() + 1, r.right() - 1, r.bottom() - 1
        for (x, y, dx, dy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
            p.drawLine(QPointF(x, y), QPointF(x + dx * L, y))
            p.drawLine(QPointF(x, y), QPointF(x, y + dy * L))
    p.restore()
    if crystals:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        draw_diamond(p, r.left() + 21, r.top() + .5, 4.2, stroke='#e4fafa')
        draw_diamond(p, r.right() - 21, r.top() + .5, 4.2, stroke='#e4fafa')
        p.restore()


def draw_rail(p, x, y, h, w=6):
    """6px 水晶竖轨：菱形切面，中段淡出。"""
    cell = 26
    stops = ((0, 1), (.2, 1), (.42, .32), (.7, .32), (1, 1))

    def mask(t):
        for (a, va), (b, vb) in zip(stops, stops[1:]):
            if t <= b:
                return va + (vb - va) * (t - a) / (b - a)
        return 1
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    k = w / 8
    yy = y
    while yy < y + h:
        ch = min(cell, y + h - yy)
        p.setOpacity(.9 * mask((yy - y + ch / 2) / max(1, h)))
        p.fillRect(QRectF(x, yy, w, ch), QColor(25, 95, 119, 140))
        cx = x + 4 * k
        for oy, col, inner in ((7, '#298bad', '#4ee0fe'), (19, '#34a8d0', '#98eafc')):
            if oy + 6 <= ch:
                draw_diamond(p, cx, yy + oy, 6, fill=col, inner=inner, ratio=.58 * k)
        p.setPen(QPen(QColor(228, 250, 250, 170), 1))
        p.drawLine(QPointF(x + .5, yy), QPointF(x + .5, yy + ch))
        p.setPen(QPen(QColor(152, 234, 252, 115), 1))
        p.drawLine(QPointF(x + w - .5, yy), QPointF(x + w - .5, yy + ch))
        yy += cell
    p.restore()


_CONST_PTS = ((10.4, 11.6), (31.2, 29), (46.8, 5.8), (57.2, 48.1), (75.4, 27.8), (101.4, 36.5), (124.8, 11.6),
              (140.4, 42.9), (156, 20.9), (179.4, 8.1), (189.8, 38.3), (213.2, 20.9), (228.8, 49.9), (247, 26.1),
              (254.8, 7))
_CONST_EDGES = ((0, 1), (1, 2), (1, 3), (1, 4), (4, 5), (5, 6), (6, 7), (7, 8), (8, 9), (9, 10), (10, 11), (11, 12),
                (11, 13), (13, 14))


def draw_constellation(p, r, alpha=.5):
    """星座连线纹：只放在标题右侧等空白处。"""
    if r.width() < 40 or r.height() < 8:
        return
    sx, sy = min(1.0, r.width() / 260), r.height() / 56
    s = min(sx * 1.0, sy)
    n = sum(1 for (x, _) in _CONST_PTS if x * s <= r.width())
    pts = [QPointF(r.left() + x * s, r.top() + y * sy) for (x, y) in _CONST_PTS[:n]]
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(QPen(QColor(193, 246, 251, int(255 * alpha * .9)), 1))
    for a, b in _CONST_EDGES:
        if a < n and b < n:
            p.drawLine(pts[a], pts[b])
    p.setPen(Qt.PenStyle.NoPen)
    for i, pt in enumerate(pts):
        big = i in (1, 7, 11)
        p.setBrush(QColor(168, 242, 248, int(255 * alpha * .3)))
        p.drawEllipse(pt, 4.6 if big else 2.6, 4.6 if big else 2.6)
        p.setBrush(QColor(210, 251, 252, int(255 * min(1, alpha * 1.6))))
        p.drawEllipse(pt, 1.6 if big else 1.0, 1.6 if big else 1.0)
    p.restore()


def draw_leaf_vine(p, x0, y0, x1, y1, alpha=.6):
    """自绘叶蔓（#55E7E3）：只放在标题带与面板空白角。"""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath(QPointF(x0, y0))
    c1, c2 = QPointF(x0 + (x1 - x0) * .2, y0 - (y0 - y1) * .9), QPointF(x0 + (x1 - x0) * .7, y1 + (y0 - y1) * .5)
    path.cubicTo(c1, c2, QPointF(x1, y1))
    p.setPen(QPen(qc(C['leaf'], alpha * .8), 1.1))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)
    for i, t in enumerate((.18, .36, .54, .72, .88)):
        pt = path.pointAtPercent(t)
        ang = path.angleAtPercent(t) + (60 if i % 2 else -60)
        size = 7 - i * .8
        p.save()
        p.translate(pt)
        p.rotate(-ang)
        leaf = QPainterPath(QPointF(0, 0))
        leaf.quadTo(QPointF(size * .5, -size * .45), QPointF(size, 0))
        leaf.quadTo(QPointF(size * .5, size * .45), QPointF(0, 0))
        p.setPen(QPen(qc(C['leaf'], alpha), .8))
        p.setBrush(qc(C['leaf'], alpha * .35))
        p.drawPath(leaf)
        p.restore()
    p.restore()
    draw_diamond(p, x1, y1, 3.6, fill='#34a8d0', inner='#98eafc')


def draw_selection(p, r, diamond=True):
    """列表 / 标签页的选中：上下亮线 + 左 2px 白条 + 右端小菱形。"""
    p.save()
    g = QLinearGradient(r.left(), 0, r.right(), 0)
    g.setColorAt(0, QColor(130, 203, 217, 66))
    g.setColorAt(1, QColor(130, 203, 217, 8))
    p.fillRect(r, g)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    lg = QLinearGradient(r.left(), 0, r.right(), 0)
    lg.setColorAt(0, QColor(221, 252, 255, 200))
    lg.setColorAt(1, QColor(221, 252, 255, 20))
    p.setPen(QPen(QBrush(lg), 1))
    p.drawLine(QPointF(r.left(), r.top() + .5), QPointF(r.right(), r.top() + .5))
    p.drawLine(QPointF(r.left(), r.bottom() - .5), QPointF(r.right(), r.bottom() - .5))
    p.fillRect(QRectF(r.left(), r.top(), 2, r.height()), QColor(C['white']))
    p.restore()
    if diamond:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        draw_diamond(p, r.right() - 5, r.center().y(), 3.6, fill='#bfeaf2', inner=None)
        p.restore()


def draw_l_corners(p, r, size=8, color='#ffffff', width=1.6):
    """对象的选中：白色 L 形角标 + 淡青小刻。"""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    p.setPen(QPen(QColor(color), width))
    x0, y0, x1, y1 = r.left(), r.top(), r.right(), r.bottom()
    for (x, y, dx, dy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        p.drawLine(QPointF(x, y), QPointF(x + dx * size, y))
        p.drawLine(QPointF(x, y), QPointF(x, y + dy * size))
    p.setPen(QPen(qc('#7ee6f0', .8), 1))
    for (x, y, dx) in ((x0, y0, 1), (x1, y0, -1), (x0, y1, 1), (x1, y1, -1)):
        p.drawLine(QPointF(x + dx * (size + 3), y), QPointF(x + dx * (size + 6), y))
    p.restore()


def draw_caps(p, r, alpha=1.0):
    """按钮左右 3px 水晶帽。"""
    for x in (r.left() + 2, r.right() - 5):
        g = QLinearGradient(0, r.top(), 0, r.bottom())
        g.setColorAt(0, qc('#6ddeec', .5 * alpha))
        g.setColorAt(.5, qc('#6ddeec', .1 * alpha))
        g.setColorAt(1, qc('#befeff', .65 * alpha))
        p.fillRect(QRectF(x, r.top() + 2, 3, r.height() - 4), g)


def draw_section_title(p, r, text, font=None):
    """分节标题：菱形 + 粗体 + 原作式点划线（5px 点、2px 点、渐隐线）。"""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    cy = r.center().y()
    draw_diamond(p, r.left() + 5, cy, 4.5, fill='#34a8d0', inner='#98eafc')
    f = font or ui_font(12, bold=True)
    p.setFont(f)
    p.setPen(qc(C['text_hi']))
    fm = QFontMetrics(f)
    tw = fm.horizontalAdvance(text)
    p.drawText(QRectF(r.left() + 14, r.top(), tw + 2, r.height()), Qt.AlignmentFlag.AlignVCenter, text)
    x = r.left() + 14 + tw + 8
    if x + 20 < r.right():
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.fillRect(QRectF(x, cy, 5, 2), qc('#d5faff'))
        p.fillRect(QRectF(x + 8, cy, 2, 2), qc('#d5faff'))
        g = QLinearGradient(x + 13, 0, r.right(), 0)
        g.setColorAt(0, qc('#b1e7f2', .35))
        g.setColorAt(1, qc('#b1e7f2', 0))
        p.fillRect(QRectF(x + 13, cy + .5, r.right() - x - 13, 1), g)
    p.restore()


# ---------------------------------------------------------------- 组件
class _HeaderLead(QWidget):
    """标题占位：推荐宽度含英文小字，最窄只留中文标题（栏位窄时英文小字不画，避免与右侧控件重叠）。"""

    def __init__(self):
        super().__init__()
        self.full = self.least = 0
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        return QSize(self.full, 20)

    def minimumSizeHint(self):
        return QSize(self.least, 20)


class PanelHeader(QWidget):
    """面板标题：菱形标 + 文字 + 英文小字 + 下划线渐隐；右侧空白处放星座线。"""

    def __init__(self, title, subtitle='', parent=None):
        super().__init__(parent)
        self._title, self._sub = title, subtitle
        self.setFixedHeight(28)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 3)
        lay.setSpacing(6)
        self._lead = _HeaderLead()
        lay.addWidget(self._lead)
        lay.addStretch(1)
        self._lay = lay
        self._left = []
        self._size_lead()

    def set_title(self, title):
        self._title = title
        self._size_lead()
        self.update()

    def _size_lead(self):
        self._lead.least = QFontMetrics(ui_font(13, bold=True)).horizontalAdvance(self._title) + 30
        self._lead.full = self._text_width() + 30
        self._lead.updateGeometry()

    def _text_width(self):
        w = QFontMetrics(ui_font(13, bold=True)).horizontalAdvance(self._title) + 16
        if self._sub:
            w += 10 + QFontMetrics(ui_font(11, light=True)).horizontalAdvance(self._sub) + len(self._sub) * 2
        return w

    def add_widget(self, w, stretch=0, left=False):
        """left＝紧跟标题（在弹性空白之前），否则靠右。"""
        if left:
            self._lay.insertWidget(self._lay.indexOf(self._lead) + 1 + len(self._left), w, stretch)
            self._left.append(w)
        else:
            self._lay.addWidget(w, stretch)
        return w

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        h = self.height() - 3
        draw_diamond(p, 7, h / 2, 5, fill='#298bad', inner='#4ee0fe', stroke='#e4fafa')
        p.setFont(ui_font(13, bold=True))
        p.setPen(qc(C['text_hi']))
        tw = QFontMetrics(p.font()).horizontalAdvance(self._title)
        p.drawText(QRectF(18, 0, tw + 4, h), Qt.AlignmentFlag.AlignVCenter, self._title)
        x = 18 + tw + 10
        if self._sub:
            f = ui_font(11, light=True)
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)
            sw = QFontMetrics(f).horizontalAdvance(self._sub)
            if x + sw <= self._lead.width():
                p.setFont(f)
                p.setPen(qc(C['text_mut']))
                p.drawText(QRectF(x, 0, sw + 4, h), Qt.AlignmentFlag.AlignVCenter, self._sub)
                x += sw + 6
        g = QLinearGradient(4, 0, x + 60, 0)
        g.setColorAt(0, qc('#7dcfdb', .65))
        g.setColorAt(1, qc('#7dcfdb', 0))
        p.fillRect(QRectF(4, h + 1, x + 56, 1), g)
        # 星座线只放在标题（及紧跟的控件）右侧到右侧控件之间的空白处
        start, right = x, self.width()
        for i in range(self._lay.count()):
            w = self._lay.itemAt(i).widget()
            if w is None or w is self._lead or not w.isVisible():
                continue
            if w in self._left:
                start = max(start, w.geometry().right() + 1)
            else:
                right = min(right, w.x())
        space = QRectF(start + 14, 2, min(220, right - start - 24), h - 4)
        if space.width() > 70:
            draw_constellation(p, space, alpha=.42)


class PanelFrame(QWidget):
    """半透明面板（细双线框）。内容放进 self.body。"""

    def __init__(self, title, subtitle='', parent=None, margins=(11, 8, 11, 10)):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(*margins)
        v.setSpacing(6)
        self.header = PanelHeader(title, subtitle)
        v.addWidget(self.header)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(6)
        v.addLayout(self.body, 1)

    def paintEvent(self, _e):
        p = QPainter(self)
        draw_panel(p, QRectF(self.rect()).adjusted(1, 4, -1, -1))


class SectionHeader(QWidget):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self._text = text
        self.setFixedHeight(24)

    def paintEvent(self, _e):
        p = QPainter(self)
        draw_section_title(p, QRectF(self.rect()).adjusted(0, 2, 0, 0), self._text)


class CrystalButton(QPushButton):
    """细线框按钮 + 左右 3px 水晶帽；primary＝主操作（亮框 + 渐变）。"""

    def __init__(self, text, primary=False, parent=None):
        super().__init__(text, parent)
        self.primary = primary
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(12, bold=primary))

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(fm.horizontalAdvance(self.text()) + 30, 24)

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, _e):
        p = QPainter(self)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        en, hov, down = self.isEnabled(), self.underMouse(), self.isDown()
        k = 1.0 if en else .45
        if self.primary:
            g = QLinearGradient(r.left(), r.top(), r.right(), r.bottom() + r.height())
            g.setColorAt(0, qc('#5aabbd', (.62 if hov else .42) * k))
            g.setColorAt(1, qc('#c1eff3', .2 * k))
            p.fillRect(r, g)
            p.setPen(QPen(qc(C['white'], .95 * k), 1.3 if en else 1))
        else:
            p.fillRect(r, qc('#82c7d5', (.2 if down else .15 if hov or self.isChecked() else .08) * (1 if en else .6)))
            p.setPen(QPen(qc(C['btn_line'], .85 * k), 1))
        if not en:
            pen = p.pen()
            pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
        p.drawRect(r)
        draw_caps(p, r, alpha=k)
        p.setPen(qc('#ffffff' if self.primary and en else C['text'] if en else '#8aa3aa'))
        p.setFont(self.font())
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, self.text())


class BandTab(QAbstractButton):
    """标题带上的页面标签：选中＝渐变 + 左 2px 白条 + 上下亮线；停用＝暗字（下一阶段）。"""

    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(13))

    def sizeHint(self):
        return QSize(QFontMetrics(self.font()).horizontalAdvance(self.text()) + 34, 30)

    def paintEvent(self, _e):
        p = QPainter(self)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        if self.isChecked():
            draw_selection(p, r, diamond=False)
            p.setPen(QColor('#ffffff'))
        else:
            p.fillRect(r, qc('#0d3440', .35 if self.isEnabled() else .2))
            pen = QPen(qc(C['btn_line'], .45 if self.underMouse() and self.isEnabled() else .3), 1)
            if not self.isEnabled():
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawRect(r)
            p.setPen(qc('#cfe6eb' if self.isEnabled() else '#6f8a92'))
        p.setFont(self.font())
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, self.text())


class Breadcrumb(QWidget):
    """当前位置：工程 › 章 › 场景 › 节拍。可点的段落用浅青色；宽度不够时省略中间的文字。"""
    clicked = Signal(str)
    SEP = '  ›  '

    def __init__(self, parent=None):
        super().__init__(parent)
        self._segs = []
        self._hits = []
        self.setMouseTracking(True)
        self.setFont(ui_font(13))
        self.setMinimumWidth(120)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(24)

    def set_segments(self, segs):
        self._segs = list(segs)
        self.setToolTip(''.join(t for t, _ in self._segs[:1]) + ''.join(self.SEP + t for t, _ in self._segs[1:]))
        self.update()

    def _fit(self):
        fm = QFontMetrics(self.font())
        sep = fm.horizontalAdvance(self.SEP)
        texts = [t for t, _ in self._segs]
        avail = self.width() - sep * max(0, len(texts) - 1) - 4
        widths = [fm.horizontalAdvance(t) for t in texts]
        while sum(widths) > avail and max(widths, default=0) > 40:
            i = widths.index(max(widths))
            widths[i] = max(40, widths[i] - max(8, (sum(widths) - avail)))
        return [fm.elidedText(t, Qt.TextElideMode.ElideRight, w) for t, w in zip(texts, widths)], sep

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setFont(self.font())
        fm = QFontMetrics(self.font())
        texts, sep = self._fit()
        x, self._hits = 0, []
        for i, ((_, key), t) in enumerate(zip(self._segs, texts)):
            if i:
                p.setPen(qc(C['text_mut']))
                p.drawText(QRectF(x, 0, sep, self.height()), Qt.AlignmentFlag.AlignVCenter, self.SEP)
                x += sep
            w = fm.horizontalAdvance(t)
            last = i == len(texts) - 1
            p.setPen(qc('#ffffff' if last else C['accent'] if key else C['text_mut']))
            p.drawText(QRectF(x, 0, w + 2, self.height()), Qt.AlignmentFlag.AlignVCenter, t)
            if key:
                self._hits.append((QRectF(x, 0, w, self.height()), key))
            x += w

    def mouseMoveEvent(self, e):
        on = any(r.contains(e.position()) for r, _ in self._hits)
        self.setCursor(Qt.CursorShape.PointingHandCursor if on else Qt.CursorShape.ArrowCursor)

    def mousePressEvent(self, e):
        for r, key in self._hits:
            if r.contains(e.position()):
                self.clicked.emit(key)
                return


class TitleBand(QWidget):
    """标题带：页面标题 + 当前位置 + 页面标签。保留 Windows 标准标题栏，这里只是窗口内的页头。"""
    tabChanged = Signal(int)

    def __init__(self, tabs, parent=None):
        super().__init__(parent)
        self.setFixedHeight(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(26, 5, 96, 11)
        lay.setSpacing(8)
        left = QVBoxLayout()
        left.setSpacing(0)
        caps = QLabel('FVP STORY STUDIO · DESKTOP CANDIDATE')
        f = ui_font(11, light=True)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2.4)
        caps.setFont(f)
        caps.setStyleSheet('color: #dbf4f8;')
        left.addWidget(caps)
        row = QHBoxLayout()
        row.setSpacing(14)
        self.page_title = QLabel('')
        self.page_title.setFont(ui_font(21, light=True))
        self.page_title.setStyleSheet('color: #f8ffff;')
        glow = QGraphicsDropShadowEffect(self.page_title)
        glow.setColor(qc('#9ff3ff', .55))
        glow.setBlurRadius(10)
        glow.setOffset(0, 0)
        self.page_title.setGraphicsEffect(glow)
        row.addWidget(self.page_title)
        self.crumbs = Breadcrumb()
        row.addWidget(self.crumbs, 1)
        left.addLayout(row)
        lay.addLayout(left, 1)
        lay.addSpacing(10)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.tabs = []
        for i, (text, enabled, tip) in enumerate(tabs):
            b = BandTab(text)
            b.setEnabled(enabled)
            b.setToolTip(tip)
            self.group.addButton(b, i)
            lay.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
            self.tabs.append(b)
        lay.addSpacing(8)
        self.ro = QLabel('只读 · 第一阶段')
        self.ro.setProperty('role', 'ro')
        self.ro.setToolTip('本候选版只读取工程文件：不保存、不撤销、不写回游戏，也不连接素材 / 声音服务')
        lay.addWidget(self.ro, 0, Qt.AlignmentFlag.AlignVCenter)
        self.group.idClicked.connect(self.tabChanged)

    def set_page(self, i, title):
        self.tabs[i].setChecked(True)
        self.page_title.setText(title)

    def paintEvent(self, _e):
        p = QPainter(self)
        w, h = self.width(), self.height()
        g = QLinearGradient(0, 0, w, h * .35)
        g.setColorAt(0, QColor(C['title0']))
        g.setColorAt(.45, QColor(C['title1']))
        g.setColorAt(1, QColor(C['title2']))
        p.fillRect(self.rect(), g)
        s = QLinearGradient(0, 0, w, 0)
        s.setColorAt(0, qc('#378494', .1))
        s.setColorAt(.4, qc('#153e4c', .05))
        s.setColorAt(1, qc('#7bd1d8', .23))
        p.fillRect(self.rect(), s)
        # 标题带下沿：白线 + 2px 青带 + 淡白线，两端 7px 亮帽
        p.fillRect(QRectF(0, h - 5, w, 1), qc('#eefcfc', .55))
        p.fillRect(QRectF(0, h - 4, w, 2), qc('#52b1c2', .45))
        p.fillRect(QRectF(0, h - 1, w, 1), qc('#eefcfc', .18))
        p.fillRect(QRectF(24, h - 4, 7, 3), qc('#dcffff'))
        p.fillRect(QRectF(w - 31, h - 4, 7, 3), qc('#dcffff'))
        # 右端留白处：叶蔓 + 小星座（不压内容）
        draw_constellation(p, QRectF(w - 88, 8, 60, 26), alpha=.4)
        draw_leaf_vine(p, w - 84, h - 12, w - 18, 12, alpha=.55)


class RailHost(QWidget):
    """停靠栏外侧的 6px 水晶竖轨（窗体左右）。"""

    def __init__(self, inner, side='left', parent=None):
        super().__init__(parent)
        self.side = side
        lay = QVBoxLayout(self)
        lay.setContentsMargins(13 if side == 'left' else 1, 4, 13 if side == 'right' else 1, 4)
        lay.setSpacing(0)
        lay.addWidget(inner)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(C['bg']))
        x = 3 if self.side == 'left' else self.width() - 9
        draw_rail(p, x, 10, self.height() - 20)


class CrystalItemDelegate(QStyledItemDelegate):
    """列表 / 树的行：选中＝上下亮线 + 左白条 + 右菱形；可带右侧小标（BADGE_ROLE）与第二行（SUB_ROLE）。"""
    BADGE_COLORS = {'': C['accent'], 'x': C['warn'], 'end': C['text_mut'], 'bad': C['err'], 'fork': C['transition']}

    def paint(self, p, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        r = QRectF(opt.rect)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        enabled = bool(opt.state & QStyle.StateFlag.State_Enabled) and bool(index.flags() & Qt.ItemFlag.ItemIsSelectable)
        if selected:
            draw_selection(p, r.adjusted(0, .5, -1, -.5))
        elif opt.state & QStyle.StateFlag.State_MouseOver and enabled:
            p.fillRect(r, QColor(130, 203, 217, 22))
        badge = index.data(BADGE_ROLE)
        sub = index.data(SUB_ROLE)
        fm = QFontMetrics(opt.font)
        right = r.right() - (12 if selected else 6)
        if badge:
            kind = index.data(BADGE_KIND_ROLE) or ''
            bf = ui_font(12, bold=True)
            bw = QFontMetrics(bf).horizontalAdvance(badge) + 4
            p.setFont(bf)
            p.setPen(qc(self.BADGE_COLORS.get(kind, C['accent'])))
            p.drawText(QRectF(right - bw, r.top(), bw, r.height() if not sub else r.height() / 2 + 4),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, badge)
            right -= bw + 6
        fg = index.data(Qt.ItemDataRole.ForegroundRole)
        col = QColor('#ffffff') if selected else (fg.color() if isinstance(fg, QBrush) else fg if isinstance(fg, QColor)
                                                  else qc(C['text']))
        if not enabled:
            col = qc(C['text_dim'])
        text = opt.text or ''
        tr = QRectF(r.left() + 8, r.top(), right - r.left() - 8, r.height())
        p.setFont(opt.font)
        p.setPen(col)
        if sub:
            top = QRectF(tr.left(), r.top() + 3, tr.width(), r.height() / 2 - 1)
            p.drawText(top, Qt.AlignmentFlag.AlignVCenter, fm.elidedText(text, Qt.TextElideMode.ElideRight, int(top.width())))
            sf = ui_font(11)
            p.setFont(sf)
            p.setPen(qc(C['text_dim'] if not selected else C['accent']))
            bot = QRectF(r.left() + 8, r.top() + r.height() / 2, r.right() - r.left() - 20, r.height() / 2 - 3)
            p.drawText(bot, Qt.AlignmentFlag.AlignVCenter, QFontMetrics(sf).elidedText(str(sub), Qt.TextElideMode.ElideRight, int(bot.width())))
        else:
            p.drawText(tr, Qt.AlignmentFlag.AlignVCenter, fm.elidedText(text, Qt.TextElideMode.ElideRight, int(tr.width())))
        p.restore()

    def sizeHint(self, option, index):
        s = super().sizeHint(option, index)
        return QSize(s.width(), 40 if index.data(SUB_ROLE) else max(s.height(), 24))

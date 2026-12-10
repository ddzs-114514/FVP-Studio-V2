# -*- coding: utf-8 -*-
"""原作 HCB 专用对话框的共用界面件：沿用 desktop_theme 的面板标题、水晶按钮、列表选中与配色。

只放界面：进度、提示、结果、错误四种小窗口，原句列表的行绘制，以及按钮焦点 / 按下反馈。
不涉及读取、转换、导出等任何后端逻辑。
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QStyle, QStyledItemDelegate,
                               QStyleOptionViewItem, QVBoxLayout, QWidget)

from desktop_theme import C, CrystalButton, PanelHeader, draw_selection, make_label, qc, ui_font

ROW_ROLE = Qt.ItemDataRole.UserRole + 30          # 原句列表：整行数据（dict）

_LINE = 'rgba(126,171,184,0.8)'
HCB_QSS = f'''
QLineEdit {{ background: {C['input']}; color: {C['text']}; border: 1px solid {_LINE}; padding: 3px 6px;
             min-height: 18px; selection-background-color: rgba(130,203,217,0.38); }}
QLineEdit:hover {{ border-color: {C['input_line']}; }}
QLineEdit:focus {{ border-color: {C['accent']}; }}
QLineEdit:disabled {{ color: {C['text_dim']}; border-style: dashed; }}
QLineEdit[bad="true"] {{ border-color: {C['warn']}; }}
QLineEdit[readOnly="true"] {{ background: #16242a; border-color: #35545e; color: {C['text_mut']}; }}
QComboBox::down-arrow {{ image: none; }}
QComboBox:focus {{ border-color: {C['accent']}; }}
QComboBox:disabled {{ color: {C['text_dim']}; border-style: dashed; }}
QListView, QListWidget {{ background: #16242a; border: 1px solid #35545e; outline: 0; }}
QListView:focus, QListWidget:focus {{ border-color: {_LINE}; }}
QPlainTextEdit[readOnly="true"] {{ background: #16242a; border: 1px solid #35545e; color: {C['text_mut']};
                                   selection-background-color: rgba(130,203,217,0.38); }}
QTableWidget {{ background: #142228; alternate-background-color: #182930; gridline-color: #2b454e;
                border: 1px solid #35545e; color: {C['text']}; outline: 0; }}
QTableWidget:focus {{ border-color: {_LINE}; }}
QTableWidget::item {{ padding: 0 6px; }}
QTableWidget::item:hover {{ background: rgba(130,203,217,0.09); }}
QTableWidget::item:selected {{ background: rgba(130,203,217,0.22); color: #ffffff; }}
QHeaderView::section {{ background: #1e333b; color: {C['key']}; border: 0; border-right: 1px solid #2b454e;
                        border-bottom: 1px solid #35545e; padding: 4px 8px; font-size: 11px; }}
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: rgba(130,203,217,0.16); }}
'''


class HcbCombo(QComboBox):
    """深色主题去掉了系统下拉图标，补上可展开提示。"""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(qc(C['accent'] if self.isEnabled() else C['text_dim']), 1.4))
        x, y = self.width() - 10, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)


class HcbButton(CrystalButton):
    """CrystalButton + 键盘焦点细框 + 主按钮按下变暗；默认不抢回车（回车由各窗口自己决定）。"""

    def __init__(self, text, primary=False, parent=None):
        super().__init__(text, primary, parent)
        self.setAutoDefault(False)
        self._kbd = False

    def focusInEvent(self, e):
        self._kbd = e.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                   Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(e)

    def focusOutEvent(self, e):
        self._kbd = False
        super().focusOutEvent(e)

    def mousePressEvent(self, e):
        self._kbd = False
        super().mousePressEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if not (self.isEnabled() and ((self.primary and self.isDown()) or (self._kbd and self.hasFocus()))):
            return
        p = QPainter(self)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        if self.primary and self.isDown():
            p.fillRect(r.adjusted(1, 1, -1, -1), QColor(8, 22, 28, 70))
        if self._kbd and self.hasFocus():
            p.setPen(QPen(qc(C['accent'], .9), 1, Qt.PenStyle.DotLine))
            p.drawRect(r.adjusted(2.5, 2.5, -2.5, -2.5))


def button_row(lead=None, *buttons, spacing=6):
    """窗口底栏：左侧说明（可无）占满，右侧按钮依次排列（主按钮放最后）。"""
    row = QHBoxLayout()
    row.setContentsMargins(0, 2, 0, 0)
    row.setSpacing(spacing)
    if lead is not None:
        row.addWidget(lead, 1)
    else:
        row.addStretch(1)
    for b in buttons:
        row.addWidget(b)
    return row


def copy_text(text):
    QGuiApplication.clipboard().setText(text)


def _flash_button(btn, text='已复制', ms=1400):
    old = btn.text()
    if old == text:
        return
    btn.setText(text)
    QTimer.singleShot(ms, btn, lambda: btn.setText(old))


class _HcbDialog(QDialog):
    """所有 HCB 小窗口的底子：面板标题 + 统一边距 / 间距 / 样式。"""

    def __init__(self, parent, title, width=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setStyleSheet(HCB_QSS)
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(14, 10, 14, 12)
        self.root.setSpacing(8)
        self.header = PanelHeader(title)
        self.root.addWidget(self.header)
        if width:
            self.setMinimumWidth(width)


# ---------------------------------------------------------------- 进度
class _PulseBar(QWidget):
    """不确定进度：细轨道上来回移动的一段亮光。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(4)
        self.setMinimumWidth(220)
        self._t = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, e):
        self._timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def _tick(self):
        self._t = (self._t + .012) % 1.0
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        r = QRectF(self.rect())
        p.fillRect(r, qc('#35545e', .7))
        w = r.width() * .28
        x = -w + (r.width() + w) * self._t
        g = QLinearGradient(x, 0, x + w, 0)
        g.setColorAt(0, qc(C['active'], 0))
        g.setColorAt(.5, qc(C['accent'], .95))
        g.setColorAt(1, qc(C['active'], 0))
        p.fillRect(QRectF(x, r.top(), w, r.height()), g)


class BusyDialog(_HcbDialog):
    """后台任务进行中：任务说明 + 流动进度条；任务没结束前按 Esc / 关闭只提示“完成后自动关闭”。"""

    def __init__(self, parent, text=''):
        super().__init__(parent, '原作 HCB', width=360)
        self.worker = None
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.label = make_label(text, 'muted', px=12, wrap=True)
        self.root.addWidget(self.label)
        self.root.addSpacing(2)
        self.root.addWidget(_PulseBar(self))
        self.note = make_label('正在处理，完成后会自动关闭', 'dim', px=11)
        self.note.setVisible(False)
        self.root.addWidget(self.note)

    def set_text(self, text):
        self.label.setText(text)

    def reject(self):
        if self.worker is None or self.worker.isFinished():
            super().reject()
        else:
            self.note.setVisible(True)


# ---------------------------------------------------------------- 提示 / 结果 / 错误
def _detail_box(text, lines=8):
    box = QPlainTextEdit()
    box.setReadOnly(True)
    box.setFont(ui_font(11, mono=True))
    box.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    box.setPlainText(text)
    box.setMinimumHeight(QFontMetrics(box.font()).lineSpacing() * min(max(text.count('\n') + 1, 3), lines) + 14)
    return box


def confirm_details(parent, title, headline, details, ok_text='继续导入', cancel_text='取消'):
    """带可复制明细的确认窗口（例如部分演出无法还原）。返回是否选择继续。"""
    dlg = _HcbDialog(parent, title, width=560)
    dlg.resize(620, 400)
    dlg.root.addWidget(make_label(headline, None, px=13, bold=True, wrap=True))
    box = _detail_box(details, lines=14)
    dlg.root.addWidget(box, 1)
    copy = HcbButton('复制详情')
    copy.clicked.connect(lambda: (copy_text(details), _flash_button(copy)))
    cancel = HcbButton(cancel_text)
    ok = HcbButton(ok_text, primary=True)
    ok.setDefault(True)
    cancel.clicked.connect(dlg.reject)
    ok.clicked.connect(dlg.accept)
    row = button_row(None, cancel, ok)
    row.insertWidget(0, copy)
    dlg.root.addLayout(row)
    ok.setFocus()
    try:
        return dlg.exec() == QDialog.DialogCode.Accepted
    finally:
        dlg.deleteLater()


def show_paths(parent, title, headline, paths):
    """完成反馈：每个输出文件一行（只读、可选中），可单独复制路径。paths＝[(名称, 路径)]。"""
    dlg = _HcbDialog(parent, title, width=520)
    if headline:
        dlg.root.addWidget(make_label(headline, 'muted', px=12, wrap=True))
    for key, path in paths:
        row = QHBoxLayout()
        row.setSpacing(8)
        k = make_label(key, 'key', px=12)
        k.setMinimumWidth(40)
        edit = QLineEdit(str(path))
        edit.setReadOnly(True)
        edit.setCursorPosition(len(edit.text()))
        edit.setToolTip(str(path))
        btn = HcbButton('复制')
        btn.clicked.connect(lambda _=False, t=str(path), b=btn: (copy_text(t), _flash_button(b)))
        row.addWidget(k)
        row.addWidget(edit, 1)
        row.addWidget(btn)
        dlg.root.addLayout(row)
    done = HcbButton('完成', primary=True)
    done.setDefault(True)
    done.clicked.connect(dlg.accept)
    if len(paths) > 1:
        both = HcbButton('复制全部路径')
        text = '\n'.join(str(p) for _, p in paths)
        both.clicked.connect(lambda: (copy_text(text), _flash_button(both)))
        dlg.root.addLayout(button_row(None, both, done))
    else:
        dlg.root.addLayout(button_row(None, done))
    done.setFocus()
    try:
        dlg.exec()
    finally:
        dlg.deleteLater()


def alert(parent, title, message, kind='err'):
    """错误 / 提醒：同一风格，文字可选中、可复制；长内容放进只读明细框。kind＝'err' | 'warn' | 'info'。"""
    message = str(message or '')
    dlg = _HcbDialog(parent, title, width=380)
    head, _, rest = message.partition('\n')
    role = {'err': 'err', 'warn': 'warn'}.get(kind)
    lab = make_label(head, role, px=12, wrap=True, selectable=True)
    lab.setTextFormat(Qt.TextFormat.PlainText)
    lab.setMaximumWidth(560)
    dlg.root.addWidget(lab)
    if rest.strip():
        dlg.root.addWidget(_detail_box(rest.strip(), lines=10), 1)
    copy = HcbButton('复制')
    copy.clicked.connect(lambda: (copy_text(message), _flash_button(copy)))
    ok = HcbButton('知道了', primary=True)
    ok.setDefault(True)
    ok.clicked.connect(dlg.accept)
    dlg.root.addLayout(button_row(None, copy, ok))
    ok.setFocus()
    try:
        dlg.exec()
    finally:
        dlg.deleteLater()


# ---------------------------------------------------------------- 原句列表
class LineRowDelegate(QStyledItemDelegate):
    """原句行：句序（等宽、暗）｜说话人（键色、过长省略）｜台词（省略）。剧情段开头画一条分隔细线。
    行高固定，配合 uniformItemSizes 的虚拟列表，数万句也只画可见行。"""
    H = 26

    def __init__(self, rows, starts=(), parent=None):
        super().__init__(parent)
        self.starts = set(starts)
        self.f_num = ui_font(11, mono=True)
        self.f_spk = ui_font(12, bold=True)
        self.f_txt = ui_font(12)
        digits = len(str(max((r.get('number', 0) for r in rows), default=0)))
        self.num_w = QFontMetrics(self.f_num).horizontalAdvance('9' * max(digits, 3)) + 10
        fm = QFontMetrics(self.f_spk)
        names = {r.get('speaker') or '旁白' for r in rows}
        self.spk_w = min(max((fm.horizontalAdvance(n) for n in names), default=40), 110) + 12

    def sizeHint(self, option, index):
        return QSize(200, self.H)

    def paint(self, p, option, index):
        opt = QStyleOptionViewItem(option)
        r = QRectF(opt.rect)
        row = index.data(ROW_ROLE) or {}
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        p.save()
        if index.row() in self.starts and index.row():
            p.fillRect(QRectF(r.left() + 4, r.top(), r.width() - 8, 1), qc('#4d7581', .7))
        if selected:
            draw_selection(p, r.adjusted(0, .5, -1, -.5), diamond=False)
        elif opt.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(r, QColor(130, 203, 217, 22))
        if opt.state & QStyle.StateFlag.State_HasFocus and opt.widget is not None and opt.widget.hasFocus():
            p.setPen(QPen(qc(C['accent'], .55), 1, Qt.PenStyle.DotLine))
            p.drawRect(r.adjusted(3.5, 1.5, -1.5, -1.5))
        x = r.left() + 8
        p.setFont(self.f_num)
        p.setPen(qc(C['accent'] if selected else C['text_dim']))
        p.drawText(QRectF(x, r.top(), self.num_w - 10, r.height()),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(row.get('number', '')))
        x += self.num_w
        speaker = row.get('speaker') or '旁白'
        p.setFont(self.f_spk)
        p.setPen(qc('#ffffff' if selected else C['key'] if row.get('speaker') else C['text_dim']))
        sw = self.spk_w - 12
        p.drawText(QRectF(x, r.top(), sw, r.height()), Qt.AlignmentFlag.AlignVCenter,
                   QFontMetrics(self.f_spk).elidedText(speaker, Qt.TextElideMode.ElideRight, int(sw)))
        x += self.spk_w
        p.setFont(self.f_txt)
        p.setPen(qc('#ffffff' if selected else C['text']))
        tw = r.right() - x - 8
        text = str(row.get('text', '')).replace('\n', ' ')
        p.drawText(QRectF(x, r.top(), tw, r.height()), Qt.AlignmentFlag.AlignVCenter,
                   QFontMetrics(self.f_txt).elidedText(text, Qt.TextElideMode.ElideRight, int(max(tw, 0))))
        p.restore()

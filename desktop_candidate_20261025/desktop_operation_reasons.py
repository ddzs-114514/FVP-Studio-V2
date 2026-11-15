# -*- coding: utf-8 -*-
"""第十六阶段：「为什么这个操作不能做」的显示（时间轴右键菜单、右栏「节拍操作」「动作操作」共用）。

・菜单 / 右栏只放短的操作名：原因短（SHORT_WHY 字以内）就照旧写在后面；原因长（例如没有展开的嵌套分支路线）
  只写「原因较长」，全文从明确的入口「查看不可用原因…」打开（停用项的提示框只是附带的）。
・全文面板：中文操作名＋完整原因，纯文本（不当作 HTML），自动折行、可以滚动、选择、复制；「关闭」或 Esc 关闭，点面板外也会关闭。
  父对象＝主窗口。用弹出层（Qt.Popup）显示：打开时台词输入框不会因为失去焦点而记入草稿。
・只显示调用方已经算好的原因（菜单 / 右栏刚拿到的那一份），不重新检查；不切换节拍或分支、不应用 / 放弃草稿、不改工程、不取 ID、
  不产生撤销记录。
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QFontMetrics, QTextCharFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QPlainTextEdit, QSizePolicy, QVBoxLayout, QWidget

from desktop_theme import C, CrystalButton, make_label, ui_font

SHORT_WHY = 30                                   # 这么短的原因直接写在菜单 / 右栏里
LONG_NOTE = '原因较长，见「查看不可用原因…」'
ENTRY = '查看不可用原因…'


def unavailable(states):
    """[(操作, 文字, 原因)] → [(操作名, 完整原因)]（只要不能做的；去掉菜单文字末尾的「…」）。"""
    return [(label.rstrip('…'), why) for _op, label, why in states if why]


def brief(why):
    return why if len(why) <= SHORT_WHY else LONG_NOTE


def menu_text(label, why):
    return f'{label}（{brief(why)}）' if why else label


class ReasonsPopup(QFrame):
    """不可用原因的全文面板（弹出层，父对象＝主窗口）。"""
    W = 540

    def __init__(self, parent, context, items):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName('opReasons')
        self.setStyleSheet(f'QFrame#opReasons {{ background: #1f2f35; border: 1px solid {C["input_line"]}; }}')
        self.items = list(items)
        self.context = context
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(6)
        head = make_label('不可用的原因', px=13, bold=True)
        head.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(head)
        if context:
            sub = make_label(context, 'dim', px=11, wrap=True)
            sub.setTextFormat(Qt.TextFormat.PlainText)
            v.addWidget(sub)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                          Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.text.setFont(ui_font(13))
        cur = QTextCursor(self.text.document())
        bold, body = QTextCharFormat(), QTextCharFormat()
        bold.setFont(ui_font(13, bold=True))
        bold.setForeground(QApplication.palette().text())
        body.setFont(ui_font(13))
        for n, (label, why) in enumerate(self.items):
            if n:
                cur.insertBlock()
                cur.insertBlock()
            cur.insertText(label, bold)                # insertText＝纯文本，不解释 HTML
            cur.insertBlock()
            cur.insertText(why, body)
        self.text.moveCursor(QTextCursor.MoveOperation.Start)
        v.addWidget(self.text, 1)
        row = QHBoxLayout()
        self.btn_copy = CrystalButton('复制全部')
        self.btn_copy.clicked.connect(self.copy_all)
        self.btn_close = CrystalButton('关闭', primary=True)
        self.btn_close.clicked.connect(self.close)
        row.addWidget(self.btn_copy)
        row.addStretch(1)
        row.addWidget(self.btn_close)
        v.addLayout(row)
        self.resize(self.W, self._height())

    def _height(self):
        fm = QFontMetrics(ui_font(13))
        width = self.W - 28 - 24
        lines = sum(max(1, math.ceil(fm.horizontalAdvance(s) / width)) for label, why in self.items for s in (label, why))
        lines += 2 * max(0, len(self.items) - 1)
        return max(180, min(440, lines * fm.lineSpacing() + 130 + (24 if self.context else 0)))

    def all_text(self):
        return '\n\n'.join(([self.context] if self.context else []) + [f'{label}：{why}' for label, why in self.items])

    def copy_all(self):
        QApplication.clipboard().setText(self.all_text())

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(e)


def show_reasons(anchor, context, items, at=None):
    """打开全文面板：父对象＝anchor 所在的主窗口；at＝全局坐标（右键菜单的位置），None＝anchor 的下方。放在主窗口范围内。"""
    win = anchor.window()
    pop = ReasonsPopup(win, context, items)
    pos = at if at is not None else anchor.mapToGlobal(QPoint(0, anchor.height() + 2))
    area = QRect(win.mapToGlobal(QPoint(0, 0)), win.size())
    x = max(area.left(), min(pos.x(), area.right() - pop.width()))
    y = max(area.top(), min(pos.y(), area.bottom() - pop.height()))
    pop.move(x, y)
    pop.show()
    pop.text.setFocus()
    return pop


class ReasonsBlock(QWidget):
    """右栏按钮下面的不可用说明：每个不能做的操作一行短说明，另有「查看不可用原因…」打开全文。
    按钮不取焦点：点它不会让台词输入框失去焦点而记入草稿。"""

    def __init__(self, items, context):
        super().__init__()
        self.items, self.context = list(items), context
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 2, 0, 0)
        v.setSpacing(3)
        for label, why in self.items:
            lab = make_label(f'{label}：{brief(why)}', 'dim', px=11, wrap=True)
            lab.setTextFormat(Qt.TextFormat.PlainText)
            lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            lab.setMinimumWidth(40)
            v.addWidget(lab)
        row = QHBoxLayout()
        self.button = CrystalButton(ENTRY)
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.setToolTip('查看完整原因（可以复制）')
        self.button.clicked.connect(lambda: show_reasons(self.button, self.context, self.items))
        row.addWidget(self.button)
        row.addStretch(1)
        v.addLayout(row)

# -*- coding: utf-8 -*-
"""FVP Studio 桌面候选版：台词、镜头与角色动作编辑 · 跨场景试演（PySide6 Qt Widgets，保留 Windows 标准标题栏）。

用法：
  .venv\\Scripts\\python.exe -B main.py [--project 工程.json] [--assets-port 端口]

打开现行 Studio 的工程文件（fvp-story-studio-project/1）：章节 / 场景 / 节拍 / 动作的查看与编辑（台词、镜头、移动、表情、
入退场、换装等）、撤销 / 重做；舞台静态预览与跨场景连播试演（二维近似，含持续运动与背景模糊）；本地 PNG 立绘与原生引言。
保存只另存为新文件（规则见「使用说明.txt」）：不覆盖打开的原工程文件，不写回游戏。原作图像与后端能力从本机 127.0.0.1 后端读取；
声音只在「播放」或「试听」时放；测试副本只生成新的测试文件夹。
"""
from __future__ import annotations

import argparse
import copy
import html
import os
import re
import sys

sys.dont_write_bytecode = True  # 不在本目录生成 __pycache__
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from PySide6.QtCore import QRectF, QSettings, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QAction, QBrush, QCursor, QKeySequence, QPainter  # noqa: E402
from PySide6.QtWidgets import (QApplication, QComboBox, QDockWidget, QGridLayout, QLabel, QListWidget,  # noqa: E402
                               QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSplitter,
                               QStackedWidget, QToolBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
                               QFileDialog, QHBoxLayout, QSizePolicy, QPlainTextEdit, QDialog)

import desktop_action_ops as O  # noqa: E402
import desktop_actions as A  # noqa: E402
import desktop_asset_editor as AE  # noqa: E402
import desktop_asset_import as AI  # noqa: E402
import desktop_beat_cut as BC  # noqa: E402
import desktop_beat_ops as BO  # noqa: E402
from desktop_edit import BEAT_OPS_KINDS as BO_KINDS  # noqa: E402
import desktop_edit as E  # noqa: E402
import desktop_audio as AU  # noqa: E402
import desktop_particles as PT  # noqa: E402
import desktop_entry_selection as ES  # noqa: E402
import desktop_export as DX  # noqa: E402
import desktop_exit as EXIT  # noqa: E402
import desktop_extra_actions as XA  # noqa: E402
import desktop_library_page as LP  # noqa: E402
import desktop_opening_page as OPG  # noqa: E402
import desktop_media as MED  # noqa: E402
import desktop_model as M  # noqa: E402
import desktop_movie_playback as MOV  # noqa: E402
import desktop_background_blur as BB  # noqa: E402
import desktop_local_portrait as LPT  # noqa: E402
import desktop_local_portrait_dialog as LPD  # noqa: E402
import desktop_local_portrait_export as LPX  # noqa: E402
import desktop_speakers as SPK  # noqa: E402
import desktop_read_status as RS  # noqa: E402
import desktop_special_beats as SB  # noqa: E402
import desktop_structure as ST  # noqa: E402
import desktop_stage_mask as SM  # noqa: E402
import desktop_target_caps as TC  # noqa: E402
import desktop_transition_authoring as TA  # noqa: E402
import desktop_launcher as DL  # noqa: E402
from desktop_assets import DEFAULT_PORT as DEFAULT_ASSETS_PORT, AssetLoader, valid_port  # noqa: E402
from desktop_playback import PlaybackController  # noqa: E402
from desktop_flow import FlowPage  # noqa: E402
from desktop_stage import StagePanel  # noqa: E402
from desktop_theme import (BADGE_KIND_ROLE, BADGE_ROLE, SUB_ROLE, C, CrystalButton, CrystalItemDelegate, PanelFrame,  # noqa: E402
                           RailHost, SectionHeader, TitleBand, apply_theme, draw_l_corners, load_offscreen_fonts,
                           make_label, qc, ui_font)
from desktop_timeline import TimelinePanel  # noqa: E402

APP_NAME = 'FVP Studio 桌面候选版'
PAGES = [('章节流程', True, '章节与场景的连接（只读）'),
         ('舞台与时间轴', True, '舞台预览与时间轴：编辑台词、动作与节拍'),
         ('素材库', True, '本工程已登记的角色与素材：查看、修改、扫描导入'),
         ('OP / 引言', True, '全部场景里的文字引言、OP 影片与图片字幕 ED'),
         ('测试副本', True, '生成当前场景 / 当前章节的测试副本（新文件夹，不改原作、不启动游戏）')]
PAGE_FLOW, PAGE_STAGE, PAGE_LIBRARY, PAGE_OPENING, PAGE_EXPORT = 0, 1, 2, 3, 4
STACK_OF = {PAGE_FLOW: 0, PAGE_STAGE: 1, PAGE_EXPORT: 2, PAGE_LIBRARY: 3, PAGE_OPENING: 4}      # 页面 → 中央的哪一层
LINE_HINT = '离开输入框或按 Ctrl+Enter 记入（可撤销）'
EDIT_SCOPE = ('可编辑台词、配音、各种动作、节拍（含引言 / 影片 / ED / 选项）、场景与章节、路线标记；'
              '素材在素材库登记（原作素材、本地 PNG 立绘）。保存＝另存为新文件，不覆盖原文件。详见「帮助 → 使用说明」（F1）。')
ID_ROLE = Qt.ItemDataRole.UserRole
_LONG_RUN = re.compile(r'[^\s　-鿿＀-￯]{12,}')


def soft_wrap(text):
    """长的英数字串（文件名、ID、坐标）里每 8 个字插入零宽空格，让窄栏里的 QLabel 能折行；全文见 tooltip。"""
    return _LONG_RUN.sub(lambda m: '​'.join(m.group(0)[i:i + 8] for i in range(0, len(m.group(0)), 8)), str(text))


def wrap_label(text, role=None, px=12, selectable=True):
    """属性栏的值：自动折行、可缩窄（不把滚动区撑宽），长内容另有 tooltip。"""
    text = str(text)
    lab = make_label(soft_wrap(text), role, px=None if px == 12 else px, wrap=True, selectable=selectable)
    lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    lab.setMinimumWidth(40)
    if len(text) > 24:
        lab.setToolTip(text)
    return lab


def au_dur_label(a):
    op = a['p'].get('op')
    if op == 'stop':
        return '淡出时间'
    if op == 'volume':
        return '调整时间'
    if op == 'keep':
        return '时间'
    return '旧曲淡出时间' if a['type'] == 'bgm' else '淡入时间'


def action_rows(P, sc, a):
    """动作参数的只读显示（键, 值）。"""
    t, ty, q, v = a['target'], a['type'], a['p'], M.fmt_val
    if t == 'audio':
        rows = [('操作', M.AU_OP.get(q.get('op'), v(q.get('op')))), ('声音', P.audio_label(q.get('asset'))),
                ('音量', v(q.get('volume'))), ('循环', '是' if q.get('loop') else '否')]
        if 'fadeInMs' in q:
            rows.append(('新曲淡入', f'{v(q["fadeInMs"])} ms'))
        return rows + [(au_dur_label(a), f'{v(a.get("dur"))} ms')]
    if t == 'camera':
        return [('中心 X', v(q.get('cx'))), ('中心 Y', v(q.get('cy'))), ('倍率', f'{v(q.get("zoom"))}%')]
    if t == 'cgview':
        return [('X', v(q.get('x'))), ('Y', v(q.get('y'))), ('局部缩放', f'{v(q.get("s"))}%')]
    if t == 'stage':
        if ty == 'bg':
            return [('背景', P.asset_label(q.get('bg')))]
        if ty == 'cg':
            return [('CG', P.asset_label(q.get('cg')))]
        if ty == 'bgblur':
            return [('模糊强度', v(q.get('amount')))]
        if ty == 'particle':
            return [('操作', '开始' if q.get('op') == 'start' else '停止'),
                    ('预设', v(q.get('preset')) if q.get('op') == 'start' else '—'), ('输出目标', v(q.get('targetId')))]
        return [('退场颜色', '白' if q.get('color') == 'white' else '黑')]
    if ty == 'enter':
        return [('方式', M.ENTER_LABEL.get(q.get('preset'), v(q.get('preset'))))]
    if ty == 'exit':
        return [('方式', M.EXIT_LABEL.get(q.get('preset'), v(q.get('preset'))))]
    if ty == 'move':
        if M.move_segments(a):
            return [('移动路径', M.move_segments_tip(q['segments'], a['dur']))]
        return [('X', v(q.get('x'))), ('底边 Y', '保持高度（null）' if q.get('y') is None else v(q.get('y')))]
    if ty == 'fade':
        return [('透明度', f'{v(q.get("alpha"))}（0～255）')]
    if ty == 'scale':
        return [('横向', f'{v(q.get("sx"))}%'), ('纵向', f'{v(q.get("sy"))}%')]
    if ty == 'depth':
        return [('景深 Z', v(q.get('z')))]
    if ty == 'tilt':
        r = q.get('r')
        return [('角度', f'{r / 20:g}°（R {v(r)}）' if M.is_num(r) else v(r))]
    if ty == 'expr':
        return [('表情', f'#{v(q.get("expr"))}')]
    if ty == 'swap':
        nb = P.body(q.get('body'))
        return [('新身体', f'{nb["label"]} · {nb["res"]}' if nb else v(q.get('body'))),
                ('尺寸方针', A.SWAP_POLICY_UI.get(q.get('policy'), v(q.get('policy')))),
                ('开始表情', f'#{v(q["expr"])}' if 'expr' in q else '新身体的第 0 帧')]
    if ty == 'sway':
        ax = 'y' if q.get('axis') == 'y' else 'r'
        sb = q.get('stopBeat')
        stop = '（还没选）' if not sb else (f'节拍 {P.beat_label(sc, sb)}' if P.beat(sc, sb) else f'「{sb}」（不存在）')
        return [('方式', M.SWAY_LABEL[ax]), ('方向', M.SWAY_DIR.get(q.get('dir'), v(q.get('dir')))),
                ('幅度', f'{v(q.get("amp"))}{M.SWAY_AX[ax]["unit"]}'), ('一次往复', f'{v(q.get("periodMs"))} ms'),
                ('停止节拍', stop)]
    return []


class CornerHead(QWidget):
    """属性面板的抬头：L 形角标表示选中。"""

    def __init__(self, title, sub=''):
        super().__init__()
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(2)
        head = wrap_label(title, px=14)
        head.setFont(ui_font(14, bold=True))
        v.addWidget(head)
        if sub:
            v.addWidget(wrap_label(sub, 'muted', px=11))

    def paintEvent(self, _e):
        p = QPainter(self)
        r = QRectF(self.rect()).adjusted(1, 1, -2, -2)
        p.fillRect(r, qc(C['active'], .1))
        draw_l_corners(p, r, size=10)


# ---------------------------------------------------------------- 左栏
class ScenePanel(PanelFrame):
    chapterChosen = Signal(str)
    sceneChosen = Signal(str)

    def __init__(self):
        super().__init__('章节与场景', 'SCENES')
        self.count = self.header.add_widget(make_label('', 'dim'))
        self.manage = CrystalButton('管理…')     # 第十九阶段：场景 / 章节 / 开场布置 / 出口 / 路线标记 / 工程设置 / 新建工程
        self.manage.setToolTip('场景与章节的新建、改名、上下移、删除；开场布置、出口；路线标记；工程设置；新建工程')
        self.manage.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.combo = QComboBox()
        self.combo.setToolTip('切换章节')
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(self.combo, 1)
        row.addWidget(self.manage)
        self.body.addLayout(row)
        self.entry = make_label('', 'muted', px=11, wrap=True)
        self.body.addWidget(self.entry)
        self.list = QListWidget()
        self.list.setItemDelegate(CrystalItemDelegate(self.list))
        self.list.setMouseTracking(True)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.body.addWidget(self.list, 1)
        self.exits = make_label('', 'muted', px=11, wrap=True)
        self.body.addWidget(self.exits)
        self._sync = False
        self._ch = None
        self.combo.activated.connect(lambda i: self.chapterChosen.emit(self.combo.itemData(i)))
        self.list.currentItemChanged.connect(self._on_item)

    def _on_item(self, cur, _prev):
        if not self._sync and cur is not None:
            self.sceneChosen.emit(cur.data(ID_ROLE))

    def clear(self):
        self._sync = True
        self.combo.clear()
        self.list.clear()
        self._sync = False
        self._ch = None
        self.count.setText('')
        self.entry.setText('尚未打开工程')
        self.exits.setText('')

    def set_project(self, P):
        self._sync = True
        self.combo.clear()
        for i, ch in enumerate(P.chapters):
            self.combo.addItem(f'{i + 1}. {ch["title"]}' + ('（测试章）' if ch.get('test') else ''), ch['id'])
        self._sync = False
        self._ch = None
        self.count.setText(f'{len(P.chapters)} 章 · {len(P.scenes)} 场景')

    def show_chapter(self, P, ch, scene_id):
        self._sync = True
        chapter_changed = self._ch is not ch
        try:
            ci = P.chapter_index(ch)
            if self.combo.currentIndex() != ci:
                self.combo.setCurrentIndex(ci)
            if chapter_changed:
                self.list.setUpdatesEnabled(False)
                try:
                    self.list.clear()
                    for i, sid in enumerate(ch['scenes']):
                        sc = P.scenes[sid]
                        it = QListWidgetItem(f'#{i + 1}  {sc["title"] or "（无标题）"}')
                        it.setData(ID_ROLE, sid)
                        badge, kind = P.exit_badge(sid)
                        it.setData(BADGE_ROLE, badge)
                        it.setData(BADGE_KIND_ROLE, kind)
                        notes = P.scene_issue_notes(sc)
                        it.setData(SUB_ROLE, f'{sid} · {len(P.all_beats(sc))} 拍 · {len(sc["actors"])} 角色' + (' · 有提示' if notes else ''))
                        it.setToolTip('\n'.join([f'{P.scene_tag(sid)} {sc["title"]}'] + [e['label'] + (f' → {P.scene_tag(e["target"])}' if e['target'] else '') for e in P.exits(sid)] + notes))
                        self.list.addItem(it)
                    self._ch = ch
                finally:
                    self.list.setUpdatesEnabled(True)
            for i in range(self.list.count()):
                if self.list.item(i).data(ID_ROLE) == scene_id:
                    if self.list.currentRow() != i:
                        self.list.setCurrentRow(i)
                        self.list.scrollToItem(self.list.item(i))
                    break
        finally:
            self._sync = False
        if chapter_changed:
            first = ch['scenes'][0]
            self.entry.setText(f'章节入口 → #1 {P.scenes[first]["title"] or "（无标题）"}' + (f'\n{ch["note"]}' if ch.get('note') else ''))
            ends, outs = P.chapter_exits(ch)
            parts = [f'#{i + 1} ■ 结束' for i, _ in ends] + [f'#{i + 1} ↗ {P.scene_tag(t)}' for i, _, t in outs]
            self.exits.setText('章节出口：' + ('　'.join(parts) if parts else '（没有结束或去别章的出口）'))


class BeatPanel(PanelFrame):
    beatChosen = Signal(str)

    def __init__(self):
        super().__init__('台词与节拍', 'BEATS')
        self.count = self.header.add_widget(make_label('', 'dim'))
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        self.tree.setItemDelegate(CrystalItemDelegate(self.tree))
        self.tree.setMouseTracking(True)
        self.tree.setVerticalScrollMode(QTreeWidget.ScrollMode.ScrollPerPixel)
        self.body.addWidget(self.tree, 1)
        self.note = make_label('', 'warn', px=11, wrap=True)
        self.body.addWidget(self.note)
        self.items = {}
        self._sync = False
        self.tree.currentItemChanged.connect(self._on_item)

    def _on_item(self, cur, _prev):
        if not self._sync and cur is not None and cur.data(0, ID_ROLE):
            self.beatChosen.emit(cur.data(0, ID_ROLE))

    def clear(self, text=''):
        self._sync = True
        self.tree.clear()
        self._sync = False
        self.items = {}
        self.count.setText('')
        self.note.setText(text)

    def show_scene(self, P, sc):
        self._sync = True
        self.tree.setUpdatesEnabled(False)
        try:
            self.tree.clear()
            self.items = {}
            top_items = []
            br_line = QBrush(qc('#eef9fc'))
            br_mut = QBrush(qc(C['text_mut']))
            br_tx = QBrush(qc(C['transition']))
            n_all = [0]

            def add(parent, beats, inner, prefix):
                for j, b in enumerate(beats):
                    n_all[0] += 1
                    num = f'第 {j + 1} 拍' if inner else str(j + 1)
                    lab = str(j + 1) if prefix is None else f'{prefix} 第 {j + 1} 拍'
                    brief = P.beat_brief(b)
                    it = QTreeWidgetItem([f'{num}  {brief}'])
                    it.setData(0, ID_ROLE, b['id'])
                    it.setToolTip(0, f'节拍 {lab} · {P.beat_kind_label(b)}\n{brief}')
                    kind = b['kind']
                    if kind == 'line':
                        it.setForeground(0, br_line)
                    elif kind in ('transition', 'wait'):
                        it.setForeground(0, br_mut)
                    if parent is not None:
                        parent.addChild(it)
                    else:
                        top_items.append(it)
                    self.items[b['id']] = it
                    if kind == 'choice':
                        for k, o in enumerate(b.get('options') or []):
                            fx = P.effects_text(o.get('effects'))
                            oi = QTreeWidgetItem([f'选项 {k + 1}「{o.get("label", "")}」' + (f'（{fx}）' if fx else '')])
                            oi.setFlags(Qt.ItemFlag.ItemIsEnabled)
                            oi.setForeground(0, br_tx)
                            it.addChild(oi)
                            if isinstance(o.get('beats'), list):
                                add(oi, o['beats'], True, f'{lab} · 选项 {k + 1}')
                            else:
                                for ln in o.get('lines') or []:
                                    li = QTreeWidgetItem([f'{P.speaker_name(ln["speaker"])}：{ln["text"]}（旧格式台词）'])
                                    li.setFlags(Qt.ItemFlag.ItemIsEnabled)
                                    oi.addChild(li)
            add(None, sc['beats'], False, None)
            if top_items:
                self.tree.addTopLevelItems(top_items)
                if n_all[0] != len(sc['beats']):
                    self.tree.expandAll()
        finally:
            self.tree.setUpdatesEnabled(True)
            self._sync = False
        n_pub = len(sc['beats'])
        self.count.setText(f'{n_pub} 拍' + (f' · 含分支 {n_all[0]}' if n_all[0] != n_pub else ''))
        notes = P.scene_issue_notes(sc)
        self.note.setText('\n'.join(notes[:4]) + (f'\n……另有 {len(notes) - 4} 条' if len(notes) > 4 else ''))
        self.note.setVisible(bool(notes))

    def select(self, beat_id):
        self._sync = True
        try:
            it = self.items.get(beat_id)
            if it is not None:
                self.tree.setCurrentItem(it)
                self.tree.scrollToItem(it)
            else:
                self.tree.setCurrentItem(None)
                self.tree.clearSelection()
        finally:
            self._sync = False


# ---------------------------------------------------------------- 右栏：台词编辑部件
class LineTextEdit(QPlainTextEdit):
    """台词正文。只在用户真的改过（document 的 modified）时才记入：选中节拍、重建面板不会改写工程。
    取文字用 toRawText（toPlainText 会把不换行空格改成普通空格），段落分隔 U+2029 还原成换行。不拦截输入法事件。"""
    committed = Signal(str)

    def __init__(self, text):
        super().__init__()
        self.rejected = ''   # 最近一次记入被拒绝的原因（接收方在 committed 处理中设置）；草稿保留在框里
        self.note = None     # 显示拒绝原因的标签
        self.setPlainText(text)
        self.document().setModified(False)
        self.setTabChangesFocus(True)
        self.setFont(ui_font(13))
        self.setPlaceholderText('输入台词（可以换行；Ctrl+Enter 记入）')
        self.setMinimumHeight(86)
        self.setMaximumHeight(220)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)

    def text_value(self):
        return self.document().toRawText().replace(' ', '\n')

    def commit(self):
        """记入正文。返回 True＝没有草稿或已被接受；False＝被拒绝，草稿与修改标记都保留在框里。"""
        if not self.document().isModified():
            return True
        self.rejected = ''
        self.committed.emit(self.text_value())   # 接收方拒绝时调用 PropsPanel.reject_draft 设置 rejected
        if self.rejected:
            return False
        self.document().setModified(False)
        self.mark(None)
        return True

    def mark(self, why):
        """标出（why）或清除（None）被拒绝的草稿：红框 + 下方说明。"""
        self.rejected = why or ''
        self.setStyleSheet(f'QPlainTextEdit {{ border: 1px solid {C["err"]}; }}' if why else '')
        if self.note is not None:
            self.note.setText(f'没有记入：{why}。请修改；切换或保存时也可以选择放弃这段草稿。' if why else '')
            self.note.setVisible(bool(why))

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        if e.reason() != Qt.FocusReason.PopupFocusReason:
            self.commit()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.commit()
            return
        super().keyPressEvent(e)


class SpeakerCombo(QComboBox):
    """说话人：旁白 / 洋 / ？？？＋本场景角色＋其他已登记角色。只有用户选择（activated）才发出；滚轮不误改。"""
    chosen = Signal(str)

    def __init__(self, P, sc, current):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        fixed, here, others = E.speaker_choices(P, sc)

        def header(text):
            self.addItem(text)
            self.model().item(self.count() - 1).setEnabled(False)
        for v, label in fixed:
            self.addItem(label, v)
        header('— 本场景角色 —' if here else '— 本场景没有角色 —')
        for v, label in here:
            self.addItem(label, v)
        if others:
            header('— 其他已登记角色 —')
            for v, label in others:
                self.addItem(label, v)
        self.setCurrentIndex(max(0, self.findData(current)))
        self._current = current
        self.activated.connect(self._on_activated)

    def _on_activated(self, i):
        v = self.itemData(i)
        if v and v != self._current:
            self._current = v
            self.chosen.emit(v)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


# ---------------------------------------------------------------- 右栏：属性
class PropsPanel(PanelFrame):
    sceneChosen = Signal(str)
    beatChosen = Signal(str)
    actionChosen = Signal(str, str)
    pickChosen = Signal(str, int)
    textCommitted = Signal(str, str, str)  # 场景 ID、节拍 ID、正文
    speakerEdited = Signal(str, str, str)  # 场景 ID、节拍 ID、说话人
    addLineAfter = Signal(str)
    actionEdited = Signal(str, str, object)  # 场景 ID、动作 ID、{字段: 新值}
    actionDraftChanged = Signal()
    capsRetry = Signal()
    targetChosen = Signal(str)                  # 输出目标（CG 转场 / 点头的能力按它读取；只属于本次会话）
    beatTxEdited = Signal(str, str, object)     # 场景 ID、节拍 ID、{字段: 新值}（场景内整幕转场 / 原作遮罩）
    cgKeepAction = Signal(str, str)             # 场景 ID、CG 动作 ID（两份转场时「只保留动作里的转场」）
    beatOpRequested = Signal(str, str)          # 操作（up / down / del）、节拍 ID（第十四阶段）
    addActionRequested = Signal(str, str, str)  # 节拍 ID、对象、种类（camera:push / move / expr …）
    actionOpRequested = Signal(str, str)        # 操作（prev / next / dup / del）、动作 ID
    voiceEdited = Signal(str, str, object)      # 第十九阶段：场景 ID、节拍 ID、{asset, volume}
    beatFormEdited = Signal(str, str, object)   # 引言 / 影片 / ED / 选项的表单：场景 ID、节拍 ID、{字段: 新值}
    beatMetaRequested = Signal(str)             # 节拍说明 / 路线标记
    optionOpRequested = Signal(str, str, int)   # 选项节拍 ID、add / up / down / del、选项序号
    moviePickRequested = Signal(str)            # 第二十阶段：OP 影片节拍 ID →「选择影片…」
    speakerBindRequested = Signal(str)          # 第二十二阶段：角色 ID →「原作人物…」
    sceneEditRequested = Signal(str)            # 第二十七阶段：场景页的「修改…」→ props / setup / exit 对话框

    def __init__(self):
        super().__init__('属性', 'PROPERTIES')
        self.editable = False
        self.editor = None
        self.action_editor = None    # 可以编辑的动作的草稿（desktop_actions.ActionEditor）
        self.ops_bar = None          # 动作操作按钮（desktop_action_ops.OpsBar）
        self.add_items = None        # 节拍 ID → 可以添加的动作（主窗口提供）
        self.thumbs = None           # 遮罩 ID → 缩略图记录（主窗口的 TargetCaps.thumb）
        self.caps_fn = None          # () → 给检查与右栏的能力（主窗口提供；转场节拍的原作遮罩用）
        self.beat_ops_fn = None      # 节拍 ID → [(操作, 文字, 不能做的原因)]（主窗口提供；节拍的上移 / 下移 / 删除）
        self.kind = self.header.add_widget(make_label('只读', 'warn'))
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.addWidget(self.scroll, 1)
        self.show_empty('尚未打开工程')

    def _page(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(2, 2, 8, 6)
        v.setSpacing(5)
        return w, v

    def flush(self):
        """把输入框里还没记入的正文、动作面板里还没应用的修改写入（调用方在切换选择、保存、打开、关闭之前调用）。
        返回 False＝草稿被拒绝、仍留在面板上（调用方不得继续会重建右栏或丢掉草稿的操作）。"""
        if not self.flush_line():
            return False
        try:
            if self.action_editor is not None:
                return self.action_editor.commit()
        except RuntimeError:
            self.action_editor = None
        return True

    def flush_line(self):
        try:
            if self.editor is not None:
                return self.editor.commit()
        except RuntimeError:
            self.editor = None
        return True

    def reject_draft(self, why):
        if self.editor is not None:
            self.editor.mark(why)

    def reject_action(self, why, field=''):
        if self.action_editor is not None:
            self.action_editor.mark(why, field)

    def action_pending(self):
        """动作面板里有还没应用的修改（有效或无效）。"""
        try:
            return self.action_editor is not None and self.action_editor.modified()
        except RuntimeError:
            return False

    def discard_action_draft(self):
        """明确放弃：动作面板回到工程里的值。"""
        if self.action_editor is not None:
            self.action_editor.revert()

    def draft_problem(self):
        """被拒绝、还留在面板上的草稿的原因；没有＝''。"""
        try:
            ed, ae = self.editor, self.action_editor
            if ed is not None and ed.rejected and ed.document().isModified():
                return ed.rejected
            return ae.rejected if ae is not None and ae.rejected and ae.modified() else ''
        except RuntimeError:
            return ''

    def discard_draft(self, text):
        """明确放弃草稿：输入框回到工程里的正文。"""
        if self.editor is not None:
            self.editor.setPlainText(text)
            self.editor.document().setModified(False)
            self.editor.mark(None)

    def revert_speaker(self, speaker):
        combo = self.findChild(SpeakerCombo)
        if combo is not None:
            combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(speaker)))
            combo._current = speaker
            combo.blockSignals(False)

    def focus_editor(self):
        ed = self.editor
        if ed is not None:
            QTimer.singleShot(0, lambda: ed.setFocus() if self.editor is ed else None)

    def set_editable(self, on):
        self.editable = on
        self.kind.setText('可编辑' if on else '只读')

    def _done(self, w, v):
        v.addStretch(1)
        if not getattr(w, '_has_editor', False):
            self.editor = None
        if not getattr(w, '_has_action_editor', False):
            self.action_editor = None
        self.ops_bar = getattr(w, '_ops_bar', None)
        self.scroll.setUpdatesEnabled(False)
        try:
            old = self.scroll.takeWidget()
            if old is not None:
                old.deleteLater()
            self.scroll.setWidget(w)
        finally:
            self.scroll.setUpdatesEnabled(True)

    def _section(self, v, title, rows):
        v.addWidget(SectionHeader(title))
        g = QGridLayout()
        g.setContentsMargins(14, 0, 0, 4)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(3)
        g.setColumnStretch(1, 1)
        for i, row in enumerate(rows):
            key, val = row[0], row[1]
            role = row[2] if len(row) > 2 else None
            k = make_label(key, 'key', wrap=True)
            k.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            k.setMinimumWidth(56 if key else 0)
            k.setMaximumWidth(84)
            g.addWidget(k, i, 0)
            g.addWidget(val if isinstance(val, QWidget) else wrap_label(val, role), i, 1)
        v.addLayout(g)

    def _link(self, text, slot, enabled=True):
        """可折行的链接（QPushButton 不折行，会把属性栏撑宽，长内容被切掉）。"""
        if not enabled:
            return wrap_label(text, 'dim')
        lab = QLabel(f'<a href="go" style="color:{C["accent"]}; text-decoration:none;">{html.escape(soft_wrap(text))}</a>')
        lab.setTextFormat(Qt.TextFormat.RichText)
        lab.setWordWrap(True)
        lab.setFont(ui_font(12))
        lab.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        lab.setMinimumWidth(40)
        lab.setToolTip(text)
        lab.linkActivated.connect(lambda _href: slot())
        return lab

    def show_empty(self, text):
        w, v = self._page()
        v.addWidget(make_label(text, 'muted', wrap=True))
        self._done(w, v)

    def show_scene(self, P, sc):
        w, v = self._page()
        ch, i = P.scene_pos(sc['id'])
        v.addWidget(CornerHead(f'场景 #{i + 1} {sc["title"] or "（无标题）"}', f'{ch["title"]} · {sc["id"]}'))
        an = sc.get('anchor')
        # 可编辑时每段末尾一个「修改…」：打开与「管理…」同一个对话框（同一套检查，一条撤销记录）
        edit = (lambda what: [('', self._link('修改…', lambda: self.sceneEditRequested.emit(what)))]) if self.editable else (lambda _w: [])
        self._section(v, '场景', [
            ('标题', sc['title'] or '（无标题）'),
            ('位置', f'{ch["title"]} · 第 {i + 1} / {len(ch["scenes"])} 个场景'),
            ('挂接点', f'原作第 {an["line"]} 句 · {M.TIMING_LABEL[an["timing"]]}' if an else '无（不挂接原作句）'),
            ('节拍', f'公共 {len(sc["beats"])} 拍 · 含分支共 {len(P.all_beats(sc))} 拍')] + edit('props'))
        present = [P.actor_name(a) for a in sc['actors'] if a['atStart']]
        self._section(v, '开场布置', [('背景', P.asset_label(sc['setup'].get('bg'))), ('CG', P.asset_label(sc['setup'].get('cg'))),
                                    ('开场在场', '、'.join(present) or '无')] + edit('setup'))
        rows = []
        for a in sc['actors']:
            b = P.body(a['body'])
            txt = f'{b["label"] if b else a["body"]} · x {M.fmt_val(a["x"])} · {"开场在场" if a["atStart"] else "开场不在场"}'
            if b:
                txt += f'\n{M.EVIDENCE.get(b["ev"], b["ev"])} · {P.game_name(b)} · {b["res"]}'
            n = a.get('nativeSize')
            if n:
                txt += f'\n原生高度 {M.fmt_val(n.get("height"))} · 画幅 {M.fmt_val(n.get("source_viewport"))} → {M.fmt_val(n.get("target_viewport"))}'
            if a.get('ov'):
                txt += '\n手动尺寸 ' + '、'.join(f'{k} {M.fmt_val(x)}' for k, x in a['ov'].items())
            rows.append((P.actor_name(a), txt))
        self._section(v, f'本场景角色（{len(sc["actors"])}）', (rows or [('', '没有角色')]) + edit('setup'))     # 角色在开场布置里加 / 改
        ex = sc['exit']
        tx, default = P.tx_of(ex)
        rows = [('出口类型', M.EXIT_TYPE[ex['type']])]
        if ex['type'] == 'choice':
            rows.append(('提示', ex.get('prompt') or '（空）'))
        for e in P.exits(sc['id']):
            if e['target'] and not e['broken']:
                t = P.scenes[e['target']]
                dest = f'{"↗ " if e["cross"] else ""}{P.scene_tag(e["target"])} {t["title"] or "（无标题）"}'
                cell = QWidget()
                h = QVBoxLayout(cell)
                h.setContentsMargins(0, 0, 0, 0)
                h.setSpacing(0)
                h.addWidget(self._link(f'{e["label"]} → {dest}', lambda _=False, s=e['target']: self.sceneChosen.emit(s)))
                if e['effects']:
                    h.addWidget(wrap_label('路线标记：' + P.effects_text(e['effects']), 'muted', px=11))
                rows.append(('去向', cell))
            elif e['broken']:
                rows.append(('去向', f'{e["label"]} → 「{e["target"]}」（目标已不存在）', 'err'))
            else:
                rows.append(('去向', e['label']))
        rows.append(('衔接画面', M.tx_text(tx) + ('（未设置＝默认黑场 800 ms）' if default else '')))
        self._section(v, '出口与衔接' if self.editable else '出口与衔接（只读）', rows + edit('exit'))
        notes = P.scene_issue_notes(sc)
        if notes:
            self._section(v, '提示', [('', n, 'warn') for n in notes])
        self._done(w, v)

    def show_beat(self, P, sc, b, B, picks):
        w, v = self._page()
        label = P.beat_label(sc, b['id'])
        v.addWidget(CornerHead(f'节拍 {label} · {P.beat_kind_label(b)}', b['id']))
        k = b['kind']
        if k == 'line' and self.editable:
            vo = b.get('voice')
            sid, bid = sc['id'], b['id']
            combo = SpeakerCombo(P, sc, b['speaker'])
            combo.chosen.connect(lambda s: self.speakerEdited.emit(sid, bid, s))
            ed = LineTextEdit(b['text'])
            ed.committed.connect(lambda t: self.textCommitted.emit(sid, bid, t))
            ed.note = wrap_label('', 'err', px=11)
            ed.note.hide()
            self.editor = w._has_editor = ed
            h = P.beat_home(sc, bid)
            nxt = self._link('＋ 下一句（本节拍后' + ('，同一分支）' if h and h['cb'] is not None else '）'),
                             lambda: self.addLineAfter.emit(bid))
            voice = XA.VoiceRow(P, b)
            voice.chosen.connect(lambda c: self.voiceEdited.emit(sid, bid, c))
            ch = P.char(b['speaker'])
            ns = []
            if ch:                              # 说话人是已登记的角色：它的原作人物（点开选择 / 解除）
                r = ch.get('nativeSpeaker') if M.is_obj(ch.get('nativeSpeaker')) else None
                cid = ch['id']
                ns = [('原作人物', self._link(f'{r["name"]} · 更改…' if r else '未关联 · 选择…',
                                             lambda: self.speakerBindRequested.emit(cid)))]
            self._section(v, '台词（可编辑）', [('说话人', combo)] + ns + [
                ('正文', ed), ('', ed.note), ('', LINE_HINT, 'dim'), ('', nxt), ('配音', voice)])
        elif k == 'line':
            vo = b.get('voice')
            self._section(v, '台词', [
                ('说话人', f'{P.speaker_name(b["speaker"])}（{b["speaker"]}）'),
                ('正文', b['text'] or '（空）'),
                ('配音', f'{P.audio_label(vo["asset"])} · 音量 {vo["volume"]}' if vo else '无')])
        elif k == 'transition' and not (self.editable and self.caps_fn):
            self._section(v, '转场', [('方式', M.TRANS_LABEL.get(b['method'], b['method'])), ('时长', f'{M.fmt_val(b["dur"])} ms')]
                          + ([('遮罩', str(b.get('mask')))] if b.get('method') == 'mask' else []))
        elif k == 'intro' and not self.editable:
            self._section(v, '文字引言', [
                ('文字', b.get('text') or '（空）'), ('淡入 / 停留 / 淡出', f'{b.get("fadeInMs")} / {b.get("holdMs")} / {b.get("fadeOutMs")} ms'),
                ('进行', '等玩家点击' if b.get('waitClick') else '自动继续'), ('对齐', '居中' if b.get('align') == 'center' else '左对齐'),
                ('颜色 / 字号', f'{b.get("color")} · {b.get("fontSize", 36)}')])
        elif k == 'movie' and not self.editable:
            m = b.get('movie')
            self._section(v, 'OP 影片', [('影片', f'{m["resource"]}（来源 {m["source"]}）' if m else '还没选影片'),
                                       ('时长', f'{M.fmt_val(b.get("dur"))} ms'), ('允许跳过', '是' if b.get('skippable') else '否')])
        elif k == 'ed' and not self.editable:
            img = b.get('image')
            self._section(v, '图片字幕 ED', [('图片', P.asset_label(img) if img else '还没选图片'),
                                         ('方式', M.ED_MODE.get(b.get('mode'), b.get('mode'))), ('时长', f'{M.fmt_val(b.get("dur"))} ms')])
        elif k == 'choice':
            # 可以编辑时提示 / 出口在下面的表单里：这里只留各选项与「在时间轴展开」
            rows = [] if self.editable else [('提示', b.get('prompt') or '（空）'),
                                             ('格式', '完整分支（track_id / beats）' if M.is_track_choice(b) else '旧格式（选项后只接台词）')]
            pick = P.pick_of(b, picks) if b.get('options') else -1
            for i, o in enumerate(b.get('options') or []):
                cell = QWidget()
                h = QHBoxLayout(cell)
                h.setContentsMargins(0, 0, 0, 0)
                h.setSpacing(6)
                n = len(o['beats']) if isinstance(o.get('beats'), list) else len(o.get('lines') or [])
                txt = f'「{o.get("label", "")}」· {n} {"拍" if isinstance(o.get("beats"), list) else "句"}'
                fx = P.effects_text(o.get('effects'))
                lab = wrap_label(txt + (f'\n路线标记：{fx}' if fx else ''))
                h.addWidget(lab, 1)
                if i == pick:
                    h.addWidget(make_label('已展开', 'dim', px=11))
                else:
                    h.addWidget(self._link('在时间轴展开', lambda _=False, cid=b['id'], kk=i: self.pickChosen.emit(cid, kk)))
                rows.append((f'选项 {i + 1}', cell))
            m = b.get('merge')
            if M.is_track_choice(b) and not self.editable:
                if m and m.get('type') == 'beat':
                    rows.append(('汇合', f'回到节拍 {P.beat_label(sc, m["target"])}'))
                else:
                    rows.append(('汇合', '各自结束场景'))
            self._section(v, '场景中途的选项', rows)
        elif k == 'wait':
            if 'originalWait' in b and self.editable and self.caps_fn:
                sid, bid = sc['id'], b['id']
                form = XA.FieldForm('定时等待', [XA.F('dur', '时长', 'int', lo=1, hi=60000, step=100, suffix=' ms')],
                                    {'dur': b['dur']})
                form.committed.connect(lambda edits: self.beatTxEdited.emit(sid, bid, {'dur': edits['dur']}))
                form.stateChanged.connect(self.actionDraftChanged)
                self.action_editor = w._has_action_editor = form
                v.addWidget(form)
            elif M.is_num(b.get('dur')) and b['dur'] > 0:
                self._section(v, '定时等待', [('时长', f'{M.fmt_val(b["dur"])} ms')])
            else:
                self._section(v, '等待动作完成', [('说明', '没有台词：等本节拍的动作完成后进入下一拍')])
        if self.editable and k in SB.NEW_KINDS:
            # 第十九阶段：引言 / 影片 / ED / 选项的字段（表单；草稿保护同动作面板）
            form = SB.make_form(P, sc, b)
            if form is not None:
                sid, bid = sc['id'], b['id']
                v.addWidget(SectionHeader('编辑' if k == 'choice' else M.BEAT_KIND[k]))
                form.committed.connect(lambda edits: self.beatFormEdited.emit(sid, bid, edits))
                form.stateChanged.connect(self.actionDraftChanged)
                self.action_editor = w._has_action_editor = form
                v.addWidget(form)
                if k == 'choice':
                    v.addWidget(self._option_menu_button(b))
                if k == 'movie':
                    v.addWidget(self._link('选择影片…', lambda: self.moviePickRequested.emit(bid)))
        if k in ('transition', 'wait') and 'originalWait' not in b and self.editable and self.caps_fn:
            # 场景内整幕转场（第十一阶段）：转场节拍改方式 / 原作遮罩 / 时长；等待节拍可以就地改成原作遮罩转场
            ed = SM.StageMaskEditor(P, sc, b, picks, self.caps_fn())
            sid, bid = sc['id'], b['id']
            ed.committed.connect(lambda edits: self.beatTxEdited.emit(sid, bid, edits))
            ed.stateChanged.connect(self.actionDraftChanged)
            ed.retryCaps.connect(self.capsRetry)
            ed.targetChosen.connect(self.targetChosen)
            if self.thumbs is not None:
                ed.set_thumbs(self.thumbs)
            self.action_editor = w._has_action_editor = ed
            v.addWidget(ed)
        acts = b['actions']
        rows = []
        for a in acts:
            brief = A.swap_brief(P, a) if a.get('type') == 'swap' and M.is_obj(a.get('p')) else P.action_brief(sc, a)
            rows.append((P.target_name(sc, a['target']),
                         self._link(brief, lambda _=False, bid=b['id'], aid=a['id']: self.actionChosen.emit(bid, aid))))
        rows = rows or [('', '本节拍没有动作')]
        if self.editable and k in ('line', 'wait') and self.add_items:
            rows.append(('', self._link('＋ 添加动作…', lambda bid=b['id']: self._add_menu(bid))))
        self._section(v, f'动作（{len(acts)}）', rows)
        tag = BC.original_tag(b) if P.data.get('originalHcb') else None
        if tag:
            # 原作拍：原句号 / 类型 / 未还原演出，沿用属性栏键值行，不另开面板
            rows = []
            join = b.get('originalJoin')
            if isinstance(join, list) and len(join) == 2:
                first, last = join
                span = str(first) if first == last else f'{first}～{last}'
                rows.append(('已删', f'第 {span} 句'))
            elif tag[2]:
                rows.append(('原句', f'第 {tag[2]} 句'))
            rows.append(('类型', tag[1], 'dim' if tag[1] == '对白已跳过' else None))
            if tag[3]:
                rows.append(('演出', f'{tag[3]} 处暂未还原（HCB 中保留原调用，仅预览不完整）', 'warn'))
            if BC.is_bridge_beat(b):
                rows.append(('', '随删减范围自动更新，不能单独删除', 'dim'))
            elif BC.is_prelude_beat(b):
                rows.append(('', '删除所属台词时一起删除', 'dim'))
            self._section(v, '原作', rows)
        states = self.beat_ops_fn(b['id']) if self.editable and self.beat_ops_fn and k in BO_KINDS else None
        if states:
            v.addWidget(SectionHeader('节拍操作'))
            bar = BO.BeatOpsBar(states, f'节拍 {P.beat_label(sc, b["id"])} · 节拍操作（只在同一列里）')
            bid = b['id']
            bar.opRequested.connect(lambda op: self.beatOpRequested.emit(op, bid))
            v.addWidget(bar)
        if self.editable:
            mid = b['id']
            v.addWidget(self._link('节拍说明 / 路线标记…', lambda: self.beatMetaRequested.emit(mid)))
        if b.get('check'):
            self._section(v, '节拍说明', [('', b['check'])])
        if b.get('effects'):
            self._section(v, '路线标记变化', [('', P.effects_text(b['effects']))])
        if B:
            trows = [('开始', M.fmt_ms(B.start)), ('长度', f'{B.dur / 1000:.1f} 秒')]
            if B.click is not None:
                trows.append(('等待点击', f'{M.fmt_ms(B.click)} 起'))
        else:
            trows = [('时间轴', '这个节拍在没有展开的分支里')]
        self._section(v, '时间（估算）', trows)
        self._done(w, v)

    def _option_menu_button(self, b):
        """选项整理：添加选项；每个选项的上移 / 下移 / 删除（删除前主窗口会确认）。"""
        bid = b['id']
        opts = b.get('options') or []

        legacy = not M.is_track_choice(b)

        def show():
            menu = QMenu(self)
            menu.addAction('添加选项', lambda: self.optionOpRequested.emit(bid, 'add', -1))
            if legacy:      # 旧格式（选项后只接台词）：作者明确选了才转换
                menu.addAction('展开为分支…', lambda: self.optionOpRequested.emit(bid, 'expand', -1))
            for i, o in enumerate(opts):
                sm = menu.addMenu(f'选项 {i + 1}「{M.trunc(o.get("label", "") if M.is_obj(o) else "", 10)}」')
                rows = [('lines', '台词…', True)] if legacy else []
                rows += [('fx', '路线标记…', True), ('up', '上移', i > 0), ('down', '下移', i < len(opts) - 1), ('del', '删除…', len(opts) > 1)]
                for op, lab, ok in rows:
                    sm.addAction(lab, lambda o_=op, k=i: self.optionOpRequested.emit(bid, o_, k)).setEnabled(ok)
            menu.exec(QCursor.pos())
        return self._link('选项整理（添加 / 路线标记 / 上移 / 下移 / 删除）…', show)

    def _add_menu(self, beat_id):
        menu = QMenu(self)
        A.fill_add_menu(menu, self.add_items(beat_id, None),
                        lambda t, s: self.addActionRequested.emit(beat_id, t, s),
                        lambda aid: self.actionChosen.emit(beat_id, aid), group=True)
        menu.exec(QCursor.pos())

    def show_action(self, P, sc, b, a, ctx=None):
        """ctx＝{'picks', 'caps', 'T'}：可编辑时，desktop_actions.editable_action 的那几种显示编辑面板，其他动作只读。"""
        w, v = self._page()
        v.addWidget(CornerHead(f'动作 · {M.TYPE_LABEL.get(a["type"], a["type"])} · {P.target_name(sc, a["target"])}', a['id']))
        edit = self.editable and ctx is not None and A.editable_action(a)
        rows = [('所在节拍', self._link(f'节拍 {P.beat_label(sc, b["id"])} · {P.beat_kind_label(b)}', lambda: self.beatChosen.emit(b['id'])))]
        if not edit or a['target'] == 'camera':
            rows.append(('对象', P.target_name(sc, a['target'])))
        rows.append(('类型', M.TYPE_LABEL.get(a['type'], a['type'])))
        if self.editable and not edit:
            rows.append(('编辑', '这种动作只读'))
        self._section(v, '动作', rows)
        if edit:
            ed = A.make_editor(P, sc, b, a, ctx['picks'], ctx['caps'], ctx.get('T'))
            sid, aid = sc['id'], a['id']
            ed.committed.connect(lambda edits: self.actionEdited.emit(sid, aid, edits))
            ed.stateChanged.connect(self.actionDraftChanged)
            ed.retryCaps.connect(self.capsRetry)
            if hasattr(ed, 'targetChosen'):
                ed.targetChosen.connect(self.targetChosen)
            if hasattr(ed, 'keepAction'):
                ed.keepAction.connect(lambda: self.cgKeepAction.emit(sid, aid))
            if hasattr(ed, 'set_thumbs') and self.thumbs is not None:
                ed.set_thumbs(self.thumbs)
            self.action_editor = w._has_action_editor = ed
            v.addWidget(ed)
            states = O.op_states(P, sc, ctx['picks'], aid, ctx['caps'], ctx.get('T'))
            if states:
                v.addWidget(SectionHeader('动作操作'))
                bar = w._ops_bar = O.OpsBar(states, f'节拍 {P.beat_label(sc, b["id"])} · {P.target_name(sc, a["target"])} 的'
                                                    f'「{M.TYPE_LABEL.get(a["type"], a["type"])}」· 动作操作')
                bar.opRequested.connect(lambda op: self.actionOpRequested.emit(op, aid))
                v.addWidget(bar)
            self._done(w, v)
            return
        self._section(v, '参数（只读 · 不试听）' if a['target'] == 'audio' else '参数', action_rows(P, sc, a) or [('', '没有参数')])
        if a['target'] != 'audio' and a['type'] != 'particle':          # 粒子没有时长 / 节奏（固定直接切换）
            self._section(v, '时间', [('时长', f'{M.fmt_val(a.get("dur"))} ms'), ('节奏', M.CURVE_LABEL.get(a.get('curve'), M.fmt_val(a.get('curve'))))])
        self._done(w, v)


# ---------------------------------------------------------------- 主窗口
class MainWindow(QMainWindow):
    def __init__(self, interactive=True, assets_port=DEFAULT_ASSETS_PORT, probe_caps=True, port_source=''):
        super().__init__()
        self.interactive = interactive
        self.port_source = port_source   # 端口从哪来（命令行指定 / 本机启动器 / 默认）；只用于状态栏提示
        # 原作图像：只向 127.0.0.1:端口 的只读接口异步 GET；读不到也不影响编辑与保存
        self.assets = AssetLoader(assets_port, self)
        # 第三十四阶段 PNG：本地 PNG 立绘的托管文件（会话暂存＋工程目录）；离线读取，不经过后端
        self.store = LPT.AssetStore()
        self.assets.local_path = self.store.find
        self.lp_client = LPX.LocalPortraitClient(assets_port, self)
        self.lp_prep = LPX.LocalPortraitPrep(self.lp_client, self)
        self.lp_prep.finished.connect(self._lp_ready)
        self._lp_job = None
        self.stage_receipt = None     # 关闭窗口时暂存目录的回执：(是否已删除, 暂存目录或 '', 说明)
        # 后端能力（镜头取景约定、同拍组合约定）：同一端口的 health 只读 GET 一次；读不到时镜头倍率按 80～150%
        self.caps = A.CapabilityProbe(assets_port, self)
        # 第二十二阶段：唯一的声音试听器（只在作者点「试听」时读、放；换工程 / 关窗停下）
        self.preview = MED.AudioPreview(assets_port, self)
        self.preview.playable = lambda: bool(self.caps.caps.get('play'))
        MED.install(self.preview)
        # 第十阶段：CG 转场与点头按「输出目标」读取能力（scene-export-target / 遮罩目录，只读 GET；目标只属于本次会话）
        self.tcaps = TC.TargetCaps(assets_port, self)
        # 第二十四阶段：测试副本的这一次生成（作者点「生成」才发送；生成中读进度，主窗口关闭就停）
        self.exporter = DX.ExportController(assets_port, self)
        self.P = None
        self.scene_id = self.beat_id = self.action_id = None
        self.picks = {}
        self.last_scene = {}
        self.page = PAGE_STAGE
        self._serial = 0             # 第二十八阶段：每打开一份工程 +1（素材库 / OP·引言页据此与撤销记录判断要不要重建列表）
        self._page_rev = {}
        self._view_sig = None        # 最近一次完整刷新后的视图签名（用于安全判定真无操作同选）
        self._beats_sig = None       # 最近一次节拍树对应的 (serial, revision, scene_id)
        self.reports = []
        self._last_dir = ''
        self._docks_sized = False
        self.session = None          # 台词编辑的历史与未保存状态（desktop_edit.EditSession）
        self.protected = set()       # 本次会话打开过的原工程文件：始终不能被另存覆盖
        # 第三十六阶段：这次编辑（同一个 EditSession）自己成功另存过的文件，Ctrl+S 直接写回；记下写完时的文件状态（os.stat，不读内容）
        self._quick = None           # (session, 路径, 文件状态)：Ctrl+S 直接写回的资格
        # 非交互（检查脚本）时的决定：遇到未保存修改默认「取消」，绝不默默放弃；另存路径与覆盖确认由检查脚本给出
        self.unsaved_policy = 'cancel'
        self.draft_policy = 'cancel'   # 被拒绝的台词草稿：默认留在原处，不默默丢掉
        self.save_path_provider = None
        self.transition_choice_provider = None   # 检查脚本用：(位置, 方式, 能力) → {method, dur, mask?} 或 None（取消）
        self.beat_delete_confirm = None          # 检查脚本用：(计划) → True＝删除；没有时非交互默认「取消」
        self.dialog_provider = None              # 检查脚本用：(对话框) → True＝确定（第十九阶段的章节 / 场景 / 节拍对话框）；非交互默认取消
        self.confirm_overwrite = False
        self.setWindowTitle(f'{APP_NAME}[*]')
        self.setMinimumSize(1100, 620)
        self.setAcceptDrops(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setDockOptions(QMainWindow.DockOption.AnimatedDocks)
        self._build_band()
        self._build_docks()
        self._build_center()
        self.stage.set_loader(self.assets)
        # 第二十六阶段：舞台 / 试演上的当前粒子只写一句（有预设名就写名；不画粒子）
        self.stage.view.particle_text = lambda st: PT.marker_text(st, self._caps())
        # 单场景试演（第四阶段）：只算时间轴上的时刻与该时刻的舞台，不改工程、不进撤销记录
        self.playback = PlaybackController(self)
        self.playback.images = lambda S: self.stage.view.images_status(self.P, self.sc(), S)
        self.playback.snow_frame.connect(self.stage.view.advance_snow)
        self.playback.prefetch = lambda states: self.stage.view.request_prefetch(self.P, self.sc(), states)
        self.playback.nod_factor = lambda: TC.nod_gate(self._caps(), 'pixels')['factor']
        # 第二十五阶段：试演的声音（跟着上面的时间轴；只在「播放」时发声，停下 / 换位置 / 换场景 / 关窗即停）
        self.audio = AU.PlaybackAudio(self.playback, assets_port, self)
        self.audio.playable = lambda: bool(self.caps.caps.get('play'))
        self.audio.assets = lambda: self.P.audio_assets if self.P else {}
        self.audio.on_start = self.preview.stop                    # 与单段试听不重叠
        self.playback.changed.connect(self.audio.sync)             # 先于画面更新：状态行写的是这一刻的声音
        self.playback.changed.connect(self._on_playback)
        # 第三十三阶段：OP 影片在舞台上放映（只读后端已有的 movie-file，流式；跟「声音」开关静音）
        self.movie = MOV.MoviePlayer(self.assets.port, self)
        self.playback.movie = self.movie
        self.playback.movie_why = self._movie_why
        self.stage.view.movie_view = self.movie.view
        self.stage.view.actions = self._stage_actions
        # 第三十四阶段：背景模糊＝原作配对（只读 GET background-blur-pair，按登记身份缓存；模糊图走同一个图像读取器）
        self.blur = BB.BlurPairs(self.assets.port, self)
        self.blur.caps = lambda: self.caps.caps.get('blur') or {'ok': False, 'why': '还没有读到后端能力'}
        self.blur.changed.connect(self.stage.view.blur_changed)
        self.stage.view.blur_pair = self.blur.pair
        self.stage.view.blur_retry = self.blur.retry
        # 第三十四阶段：连播（按出口进入下一个场景）。界面跟着换场景，不走 select_scene；右栏有未记入的修改时不离开
        self.playback.can_leave = self._play_leave_why
        self.playback.entered.connect(self._on_play_enter)
        self._build_menus()
        self._build_status()
        self._connect()
        self.assets.changed.connect(lambda _k: self._update_assets_label())
        self.caps.changed.connect(self._on_health)
        self.tcaps.changed.connect(self._on_caps)
        self.props.thumbs = self.tcaps.thumb
        self.props.caps_fn = self._caps
        self.export_page.generateRequested.connect(self.start_export)
        self.export_page.targetChosen.connect(self.choose_target)
        self.export_page.retryCaps.connect(self._retry_caps)
        self.export_page.checkRequested.connect(self.exporter.check)
        self.export_page.entryRequested.connect(self.edit_entry)
        self.exporter.changed.connect(lambda: self._refresh_export() if self.page == PAGE_EXPORT else None)
        self.exporter.finished.connect(lambda msg, kind: self.flash(msg, kind, 15000))
        # 第二十八阶段：素材库 / OP·引言页只发请求，写入都走下面已有的处理
        self.library_page.editRequested.connect(lambda kind, key: self.edit_assets((kind, key)))
        self.library_page.speakerRequested.connect(self.bind_speaker)
        self.library_page.importRequested.connect(self.import_assets)
        self.library_page.pngRequested.connect(self.local_png)
        self.library_page.exprRequested.connect(self.local_exprs)
        self.exporter.changed.connect(self._lp_stale_retry)
        self.opening_page.locateRequested.connect(self.locate_beat)
        self.opening_page.openRequested.connect(lambda: self.set_page(PAGE_STAGE))
        self.opening_page.addRequested.connect(lambda kind: self.add_special(kind, stay=True))
        self.opening_page.movieRequested.connect(self.pick_movie)
        self.opening_page.deleteRequested.connect(lambda bid: self.beat_op('del', bid))
        self._update_assets_label()
        self.set_page(PAGE_STAGE)
        self._show_no_project()
        if probe_caps:
            QTimer.singleShot(0, self.caps.fetch)

    def _update_assets_label(self):
        L = self.assets
        word = '图像' if getattr(L, 'local_seen', False) else '原作图像'      # 读过本地 PNG 后不再写成「原作」
        txt = (f'{word} 已读取 {L.loaded}' + (f' · 失败 {L.failed}' if L.failed else '')) if L.loaded or L.failed else f'{word} 尚未读取'
        self.st_backend.setText(txt)
        src = DL.SOURCE_TEXT.get(self.port_source, '')
        self.st_backend.setToolTip(f'立绘 / 背景 / CG 的原作图像（本机后端，端口 {L.port}'
                                   + (f'，{src}' if src else '') + '）。读不到时舞台上写明原因，编辑与另存照常。')

    # ---- 构造
    def _build_menus(self):
        mb = self.menuBar()

        def act(menu, text, slot=None, key=None, enabled=True, tip=''):
            a = QAction(text, self)
            if key:
                a.setShortcut(QKeySequence(key))
            if slot:
                a.triggered.connect(slot)
            a.setEnabled(enabled)
            if tip:
                a.setToolTip(tip)
                a.setStatusTip(tip)
            menu.addAction(a)
            return a
        m = mb.addMenu('文件(&F)')
        act(m, '打开工程…', self.open_dialog, 'Ctrl+O')
        act(m, '导入原作选段（HCB）…', self.import_hcb,
            tip='从游戏剧本或汉化补丁挑选一段原作台词，连同演出导入为新工程')
        self.act_export_hcb = act(m, '导出完整 HCB…', self.export_hcb, enabled=False,
                                  tip='检查原作衔接后，把改动写回一份完整 HCB（不覆盖原文件）')
        self.act_reload = act(m, '重新读取当前文件', self.reload, 'F5', enabled=False)
        m.addSeparator()
        self.act_save_as = act(m, '另存为…', lambda: self.save_as(), 'Ctrl+Shift+S', enabled=False,
                               tip='写成新的工程 JSON；不覆盖打开的原工程文件')
        self.act_save = act(m, '保存', self._save_shortcut, 'Ctrl+S', enabled=False,
                            tip='第一次＝另存为新文件；之后直接写回这次另存的那个文件。不覆盖打开的原工程文件')
        m.addSeparator()
        prefs = QSettings('FVP', 'Studio')
        self.exit_confirm = m.addAction('退出前显示确认窗口')
        self.exit_confirm.setCheckable(True)
        self.exit_confirm.setChecked(prefs.value('confirmExit', True, type=bool))
        self.exit_confirm.toggled.connect(lambda checked: prefs.setValue('confirmExit', checked))
        act(m, '退出', self.close, 'Ctrl+Q')
        m = mb.addMenu('编辑(&E)')
        self.act_hcb_range = act(m, '原作选段处理…', self.edit_hcb_range, enabled=False)
        self.act_batch_del = act(m, '批量删除节拍…', lambda: self.batch_delete_beats(), enabled=False,
                                 tip='选择首末原作台词批量删除（包含两端，自动处理附属过场与衔接，可一次撤销）')
        self.act_undo = act(m, '撤销', self.undo, 'Ctrl+Z', enabled=False)
        self.act_redo = act(m, '重做', self.redo, 'Ctrl+Y', enabled=False)
        self.act_redo.setShortcuts([QKeySequence('Ctrl+Y'), QKeySequence('Ctrl+Shift+Z')])
        m.addSeparator()
        self.act_add_line = act(m, '＋ 台词', lambda: self.add_line(), 'Ctrl+L', enabled=False)
        self.act_add_wait = act(m, '＋ 节拍：等待动作完成', lambda: self.add_wait(), enabled=False)
        self.act_add_transition = act(m, '＋ 节拍：转场…', lambda: self.add_transition(), enabled=False)
        m = mb.addMenu('视图(&V)')
        act(m, '章节流程', lambda: self.set_page(PAGE_FLOW), 'Ctrl+1')
        act(m, '舞台与时间轴', lambda: self.set_page(PAGE_STAGE), 'Ctrl+2')
        act(m, '素材库', lambda: self.set_page(PAGE_LIBRARY), 'Ctrl+3')
        act(m, 'OP / 引言', lambda: self.set_page(PAGE_OPENING), 'Ctrl+4')
        act(m, '测试副本', lambda: self.set_page(PAGE_EXPORT), 'Ctrl+5')
        m.addSeparator()
        for d, text in ((self.dock_l, '左栏：章节与场景 / 节拍'), (self.dock_r, '右栏：属性')):
            a = d.toggleViewAction()
            a.setText(text)
            m.addAction(a)
        m = mb.addMenu('帮助(&H)')
        act(m, '使用说明', self.show_help, 'F1')
        act(m, '关于本候选版', self.show_about)

    def _build_band(self):
        tb = QToolBar('页头', self)
        tb.setObjectName('band')
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.toggleViewAction().setEnabled(False)
        tb.setContentsMargins(0, 0, 0, 0)
        self.band = TitleBand(PAGES)
        tb.addWidget(self.band)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)

    def _dock(self, title, inner, area, name, side, min_w):
        d = QDockWidget(title, self)
        d.setObjectName(name)
        d.setTitleBarWidget(QWidget())
        d.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        host = RailHost(inner, side)
        host.setMinimumWidth(min_w)
        d.setWidget(host)
        self.addDockWidget(area, d)
        return d

    def _build_docks(self):
        self.scenes = ScenePanel()
        self.beats = BeatPanel()
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(self.scenes)
        split.addWidget(self.beats)
        split.setSizes([300, 320])
        self.dock_l = self._dock('章节与场景', split, Qt.DockWidgetArea.LeftDockWidgetArea, 'dockLeft', 'left', 232)
        self.props = PropsPanel()
        self.dock_r = self._dock('属性', self.props, Qt.DockWidgetArea.RightDockWidgetArea, 'dockRight', 'right', 268)

    def _build_center(self):
        self.flow = FlowPage()
        self.stage = StagePanel()
        self.timeline = TimelinePanel()
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(self.stage)
        split.addWidget(self.timeline)
        split.setStretchFactor(0, 56)
        split.setStretchFactor(1, 44)
        split.setSizes([560, 440])
        self.center_split = split
        self.stack = QStackedWidget()
        self.stack.addWidget(self.flow)
        self.stack.addWidget(split)
        self.export_page = DX.ExportPanel()          # 第二十四阶段：测试副本
        self.stack.addWidget(self.export_page)
        self.library_page = LP.LibraryPanel(self.assets)     # 第二十八阶段：素材库
        self.stack.addWidget(self.library_page)
        self.opening_page = OPG.OpeningPanel()               # 第二十八阶段：OP / 引言
        self.stack.addWidget(self.opening_page)
        # 第十七阶段：中央上方的能力读取状态（两页都看得到；只观察现有读取，计时只改这一行）
        self.read_status = RS.ReadStatusBar(self.caps, self.tcaps, lambda tid: TC.target_name(self.caps.caps.get('gen'), tid))
        host = QWidget()
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(4)
        lay.addWidget(self.read_status)
        lay.addWidget(self.stack)
        self.setCentralWidget(host)

    def _build_status(self):
        sb = self.statusBar()
        sb.setSizeGripEnabled(True)
        self.st_mode = QLabel('未打开工程')
        self.st_backend = QLabel('')
        self.st_source = QLabel('')
        self.st_issues = QPushButton('')
        self.st_issues.setFlat(True)
        self.st_issues.setCursor(Qt.CursorShape.PointingHandCursor)
        self.st_issues.clicked.connect(self.show_issues)
        self.st_msg = QLabel('')
        self.st_pos = QLabel('')
        for w in (self.st_mode, self.st_backend, self.st_source, self.st_issues):
            sb.addWidget(w)
        sb.addWidget(self.st_msg, 1)
        sb.addPermanentWidget(self.st_pos)
        self._msg_timer = QTimer(self)
        self._msg_timer.setSingleShot(True)
        self._msg_timer.timeout.connect(lambda: self.st_msg.setText(''))

    def _connect(self):
        self.band.tabChanged.connect(self.set_page)
        self.band.crumbs.clicked.connect(self._on_crumb)
        self.scenes.chapterChosen.connect(self.select_chapter)
        self.scenes.sceneChosen.connect(lambda s: self.select_scene(s))
        self.beats.beatChosen.connect(lambda b: self.select_beat(b))
        self.timeline.beatClicked.connect(lambda b: self.select_beat(b))
        self.timeline.actionClicked.connect(lambda b, a: self.select_beat(b, a))
        self.props.sceneChosen.connect(lambda s: self.select_scene(s))
        self.props.beatChosen.connect(lambda b: self.select_beat(b))
        self.props.actionChosen.connect(lambda b, a: self.select_beat(b, a))
        self.props.pickChosen.connect(self._on_pick)
        self.props.textCommitted.connect(self._on_text_committed)
        self.props.speakerEdited.connect(self._on_speaker)
        self.props.addLineAfter.connect(lambda b: self.add_line(b, 'after'))
        self.props.actionEdited.connect(self._on_action_edit)
        self.props.actionDraftChanged.connect(self._update_edit_state)
        self.props.capsRetry.connect(self._retry_caps)
        self.read_status.retryRequested.connect(self._retry_caps)
        self.props.targetChosen.connect(self.choose_target)
        self.props.beatTxEdited.connect(self._on_beat_tx)
        self.props.addActionRequested.connect(self.add_action)
        self.props.add_items = lambda bid, row: self._add_items(bid, row)
        self.timeline.canvas.action_menu = lambda bid, row: self._add_items(bid, row)
        self.timeline.canvas.addActionRequested.connect(self.add_action)
        self.props.actionOpRequested.connect(self.action_op)
        self.props.voiceEdited.connect(self._on_voice)
        self.props.beatFormEdited.connect(self._on_beat_form)
        self.props.beatMetaRequested.connect(self.edit_beat_meta)
        self.props.optionOpRequested.connect(self.choice_option_op)
        self.props.moviePickRequested.connect(self.pick_movie)
        self.props.speakerBindRequested.connect(self.bind_speaker)
        self.props.sceneEditRequested.connect(lambda what: {'props': self.scene_props, 'setup': self.edit_setup,
                                                            'exit': self.edit_exit}[what]())
        self.scenes.manage.clicked.connect(self._structure_menu)
        self.timeline.canvas.actionOpRequested.connect(self.action_op)
        self.timeline.canvas.action_ops = lambda bid, aid: self._op_states(aid)
        self.timeline.canvas.select_for_menu = self._select_for_menu
        self.timeline.addLine.connect(lambda: self.add_line())
        self.timeline.addWait.connect(lambda: self.add_wait())
        self.timeline.addTransition.connect(lambda m: self.add_transition(None, 'after', m or None))
        self.props.cgKeepAction.connect(self._on_cg_keep_action)
        self.timeline.canvas.beat_menu = lambda bid: self._beat_menu(bid)
        self.timeline.canvas.beatOpRequested.connect(self.beat_op)
        self.timeline.canvas.speakerBindRequested.connect(self.bind_speaker)     # 带着所点角色行的角色 ID
        self.props.beat_ops_fn = lambda bid: (self._beat_menu(bid) or {}).get('ops')
        self.props.beatOpRequested.connect(self.beat_op)
        self.timeline.insertRequested.connect(self._on_insert_request)
        self.timeline.playClicked.connect(self.play_toggle)
        self.timeline.startClicked.connect(self.play_from_start)
        self.timeline.clickWaitToggled.connect(lambda on: setattr(self.playback, 'stop_at_click', bool(on)))
        self.timeline.soundToggled.connect(self.audio.set_enabled)
        self.timeline.soundToggled.connect(lambda on: self.movie.set_muted(not on))   # 影片的声音同一个开关
        self.timeline.autoNextToggled.connect(lambda on: setattr(self.playback, 'auto_next', bool(on)))
        self.stage.view.actionClicked.connect(self._stage_action)
        self.audio.changed.connect(lambda: self.timeline.set_sound_status(self.audio.status()))
        self.timeline.seekRequested.connect(self.seek)
        self.timeline.spacePressed.connect(self._space)
        self.stage.view.clicked.connect(self._stage_clicked)
        self.stage.view.spacePressed.connect(self._space)
        self.flow.sceneSelected.connect(lambda s: self.select_scene(s))
        self.flow.sceneOpened.connect(self._open_in_stage)
        self.flow.chapterSelected.connect(self.select_chapter)

    def showEvent(self, e):
        super().showEvent(e)
        if not self._docks_sized:
            self._docks_sized = True
            self.fit_docks()

    def fit_docks(self):
        wide = self.width() >= 1500
        self.resizeDocks([self.dock_l, self.dock_r], [272 if wide else 250, 336 if wide else 292], Qt.Orientation.Horizontal)

    # ---- 消息
    def flash(self, text, kind='info', ms=9000, tip=None):
        """状态栏消息；tip＝工具提示（默认同正文，例如保存时放实际路径）。"""
        self.st_msg.setStyleSheet(f'color: {C["warn"] if kind == "warn" else "#d7eef2"};')
        self.st_msg.setText(text)
        self.st_msg.setToolTip(tip or text)
        self._msg_timer.start(ms)

    def report(self, title, lines, kind='info'):
        if not self.interactive:
            self.reports.append((title, list(lines), kind))
            return
        box = QMessageBox(QMessageBox.Icon.Warning if kind == 'warn' else QMessageBox.Icon.Information, title,
                          '\n'.join(lines), QMessageBox.StandardButton.Ok, self)
        box.exec()

    # ---- 打开
    def accept_hcb(self, loaded, path):
        if not self._accept(*loaded, path.name):
            return False
        self._last_dir = str(path.parent)
        self.set_page(PAGE_STAGE)
        return True

    def import_hcb(self):
        if self.interactive and self._draft_ok('导入原作选段'):
            import desktop_original
            desktop_original.open_range(self)

    def export_hcb(self):
        if self.interactive and self.P and self._draft_ok('导出完整 HCB'):
            import desktop_original
            desktop_original.export_range(self)

    def edit_hcb_range(self):
        if self.interactive and self.P and self._draft_ok('处理原作选段'):
            import desktop_original
            desktop_original.edit_range(self)

    def open_dialog(self):
        start = self._last_dir or (os.path.dirname(self.P.path) if self.P and self.P.path else os.path.expanduser('~'))
        path, _ = QFileDialog.getOpenFileName(self, '打开工程', start, 'FVP 剧本工坊工程 (*.json);;所有文件 (*)')
        if path:
            self.open_path(path)

    def reload(self):
        if self.P and self.P.path:
            self.open_path(self.P.path)

    def open_path(self, path):
        P, R = M.load_project(path)
        if os.path.dirname(os.path.abspath(path)):
            self._last_dir = os.path.dirname(os.path.abspath(path))
        return self._accept(P, R, os.path.basename(path))

    def open_text(self, text, name):
        """检查用：从内存文本载入（与文件同一套检查）。"""
        P, R = M.load_project_text(text, name)
        return self._accept(P, R, name)

    def _accept(self, P, R, name):
        # 先检查新文件；没通过就什么都不换（当前工程与未保存的修改都保留）
        if P is None:
            keep = f'当前工程「{self.P.title}」保持不变' if self.P else '没有打开任何工程'
            if self.session and self.session.dirty:
                keep += '，未保存的修改也还在'
            keep += '。'
            first = R.errors[0].msg if R.errors else '检查未通过'
            self.report('未载入：工程文件没有通过检查',
                        [f'文件：{R.path or name}', ''] + R.summary() + ['', keep, '只读取了这个文件，没有修改它。'], 'warn')
            self.flash(f'未载入「{name}」：{M.trunc(first, 60)}　{keep}', 'warn', 15000)
            return False
        if not self._confirm_unsaved('打开另一个工程'):
            self.flash(f'没有打开「{name}」：当前工程与未保存的修改保持不变。', 'warn', 12000)
            return False
        self._set_project(P)
        msg = f'已打开「{R.name or name}」：{len(P.chapters)} 章 · {len(P.scenes)} 个场景 · {len(P.cast)} 名角色。'
        if R.warnings:
            msg += f'　载入提示 {len(R.warnings)} 条（点状态栏查看）'
        self.flash(msg, 'warn' if R.warnings else 'info')
        return True

    def _set_project(self, P):
        self.preview.stop()         # 换了工程：在放的试听停下，迟到的读取 / 转换结果不采用
        self.blur.reset()           # 第三十四阶段：模糊配对只属于这份工程的这次会话
        self._serial += 1           # 素材库 / OP·引言页按新工程重建（旧工程的列表与选中不沿用）
        self.P = P
        self.session = E.EditSession(P)
        self._quick = None          # 换了工程：上一份的 Ctrl+S 直接写回资格作废（不再引用旧会话；新工程第一次仍要另存）
        if P.path:                  # 第三十四阶段 PNG：这份工程目录下的 fvp_assets 可读（不往里写，另存时才写新位置）
            self.store.add_root(os.path.dirname(os.path.abspath(P.path)))
        self.lp_prep.cancel()
        self._lp_job = None
        self.tcaps.reset()          # 换了工程：输出目标回到这份工程的来源（作者可以再换），旧回应不再采用
        self._default_target()
        self.read_status.refresh()  # reset 不发 changed：状态行丢掉旧工程的读取与时间
        if P.path:
            self.protected.add(P.path)
        self.picks, self.last_scene = {}, {}
        self.scene_id = self.beat_id = self.action_id = None
        self._view_sig = None
        self._beats_sig = None
        self.scenes.set_project(P)
        self.st_source.setText(f'母本：{M.GAMES[P.source]["name"]}')
        self.act_reload.setEnabled(bool(P.path))
        self.act_export_hcb.setEnabled(bool(P.data.get('originalHcb')))
        self.act_hcb_range.setEnabled(self.act_export_hcb.isEnabled())
        self.act_batch_del.setEnabled(BC.is_supported(P.data))
        if self.act_export_hcb.isEnabled():
            from desktop_original import supported
            recast = supported(P.data)
            self.act_hcb_range.setText('原作立绘换人…' if recast else '原作选段处理…')
            tip = ('把原作立绘角色整段换成别的角色，并对应服装、姿势与表情' if recast
                   else '选一段原作台词：跳过其中对白，或让某名角色在区间内隐藏')
            self.act_hcb_range.setToolTip(tip)
            self.act_hcb_range.setStatusTip(tip)
        self.timeline.set_editable(True)
        self.props.set_editable(True)
        for a in (self.act_add_line, self.act_add_wait, self.act_add_transition, self.act_save_as, self.act_save):
            a.setEnabled(True)
        self.band.ro.setText('可编辑')
        self.band.ro.setToolTip(EDIT_SCOPE)
        self._update_issues()
        self.select_scene(P.chapters[0]['scenes'][0], announce=False)
        self._update_edit_state()

    def _show_no_project(self):
        self.act_export_hcb.setEnabled(False)
        self.act_hcb_range.setEnabled(False)
        self.act_batch_del.setEnabled(False)
        self._view_sig = None
        self._beats_sig = None
        self.scenes.clear()
        self.beats.clear('')
        self.timeline.show_message('尚未打开工程 · 文件 → 打开工程（Ctrl+O）')
        self.stage.show_empty('尚未打开工程', '文件 → 打开工程（Ctrl+O），或把工程 JSON 拖进窗口')
        self.props.show_empty('尚未打开工程。\n\n用「文件 → 打开工程…」选择现行 Studio 保存的工程 JSON'
                              f'（{M.PROJECT_SCHEMA}）。打开后可以编辑台词；保存时只能另存为新文件，不会改动这个文件。')
        self.flow.show_empty('尚未打开工程')
        self.band.crumbs.set_segments([('未打开工程', None)])
        self.st_source.setText('母本：—')
        self.st_issues.setText('')
        self.st_issues.setVisible(False)
        self.st_pos.setText('')

    def _update_issues(self):
        n = len(self.P.warnings)
        n_notes = sum(1 for s in self.P.scenes.values() if self.P.scene_issue_notes(s))
        parts = ([f'载入提示 {n}'] if n else []) + ([f'有提示的场景 {n_notes}'] if n_notes else [])
        self.st_issues.setText(' · '.join(parts))          # 只显示非零项；都没有提示时整块隐藏
        self.st_issues.setToolTip('点击查看载入提示与场景提示' if parts else '')
        self.st_issues.setVisible(bool(parts))
        self.st_issues.setStyleSheet(f'color: {C["warn"]}; padding: 0 8px;')

    def show_issues(self):
        if not self.P:
            return
        lines = [f'载入提示（{len(self.P.warnings)}）：'] + ([f'· {w.text()}' for w in self.P.warnings] or ['· 无'])
        lines.append('')
        lines.append('场景提示：')
        any_note = False
        for ch in self.P.chapters:
            for i, sid in enumerate(ch['scenes']):
                for n in self.P.scene_issue_notes(self.P.scenes[sid]):
                    lines.append(f'· {M.tx_ch_name(ch)} #{i + 1}：{n}')
                    any_note = True
        if not any_note:
            lines.append('· 无')
        self.report('载入提示与场景提示', lines)

    # ---- 页面与导航
    def set_page(self, i):
        if i not in STACK_OF:
            return
        self._flush()  # 换页不重建右栏：被拒绝的草稿照样留在框里，之后的切换 / 保存再拦下
        if i != PAGE_STAGE and getattr(self, 'playback', None) and self.playback.playing:
            self.playback.pause(f'切到{PAGES[i][0]}：试演已暂停')
        self.page = i
        self.stack.setCurrentIndex(STACK_OF[i])
        self.band.set_page(i, PAGES[i][0])
        if i == PAGE_FLOW and self.P and self.scene_id:
            self.flow.show_chapter(self.P, self.P.chapter_of(self.scene_id), self.scene_id)
        if i == PAGE_EXPORT:
            self._refresh_export()
            self.export_page.focus_primary()
        if i in (PAGE_LIBRARY, PAGE_OPENING):
            self._refresh_pages()
            (self.library_page if i == PAGE_LIBRARY else self.opening_page).list.setFocus(Qt.FocusReason.OtherFocusReason)

    def _refresh_pages(self):
        """素材库 / OP·引言页（第二十八阶段）：只更新正在显示的那一页。打开的工程、撤销记录（OP·引言页再加展开的分支）
        变了才按工程重建列表；否则只跟随选中项与按钮状态。不扫描、不读图（预览只在素材库里选中一项时读那一张）。"""
        if self.page not in (PAGE_LIBRARY, PAGE_OPENING):
            return
        s = self.session
        rev = (self._serial, len(s.undo_stack) if s else 0, len(s.redo_stack) if s else 0,
               s.undo_stack[-1] if s and s.undo_stack else None)       # 撤销记录本身（按对象认，不比内容）
        if self.page == PAGE_OPENING:
            rev += (tuple(sorted(self.picks.items())),)
        old = self._page_rev.get(self.page)
        same = old is not None and len(old) == len(rev) and all(
            a is b if isinstance(a, dict) or isinstance(b, dict) else a == b for a, b in zip(old, rev))
        self._page_rev[self.page] = rev
        none = '' if s else '尚未打开工程'
        caps = self.caps.caps
        cap_why = '' if caps.get('state') == 'ok' else '还没有读到后端能力（点上方的「重新读取能力」）'
        if self.page == PAGE_LIBRARY:
            self.library_page.show_state(self.P, {
                'why': none,
                'imp': none or cap_why or ('' if caps.get('imp') else '后端没有素材目录'),
                'ns': none or cap_why or ('' if (caps.get('ns') or {}).get('ok') else '后端没有原作人物名单')}, rebuild=not same)
            return
        add, where = none, ''
        if s and self.scene_id:
            spot = E.find_spot(self.P, self.sc(), self.beat_id, self.picks, 'after', reuse_blank=False)
            if spot['kind'] == 'insert':
                where = '插在：' + self._where_text(spot)
            else:
                add = spot['text']
        mv = caps.get('mv') or {}
        self.opening_page.show_state(self.P, (self.scene_id, self.beat_id), self.picks, {
            'why': none, 'where': where, 'add': add,
            'mv': none or cap_why or ('' if mv.get('ok') else mv.get('why') or '后端没有影片目录')}, rebuild=not same)

    def locate_beat(self, sid, bid):
        """OP·引言页选中一项：跳到那个场景与节拍（按 ID；展开所在的分支）。草稿被拦下时选择不变，列表回到原来的选中。"""
        if self.P and sid in self.P.scenes and self.P.beat(self.P.scenes[sid], bid) is not None:
            if sid != self.scene_id:
                self.select_scene(sid, bid)
            elif (bid, None) != (self.beat_id, self.action_id):
                self.select_beat(bid)
        self._refresh_pages()

    def _on_crumb(self, key):
        if key in ('project', 'chapter'):
            self.set_page(PAGE_FLOW)
        elif key == 'scene' and self.scene_id:
            self.select_scene(self.scene_id)

    def _open_in_stage(self, sid):
        self.select_scene(sid)
        self.set_page(PAGE_STAGE)

    def _on_pick(self, choice_id, k):
        if not self._draft_ok('切换展开的分支'):
            return
        self.picks[choice_id] = k
        self._refresh_views()

    def sc(self):
        return self.P.scenes[self.scene_id]

    def select_chapter(self, chapter_id):
        if not self.P:
            return
        ch = self.P.chapter(chapter_id)
        if ch:
            sid = self.last_scene.get(chapter_id)
            self.select_scene(sid if sid in ch['scenes'] else ch['scenes'][0])   # 记下的场景已移到别章＝本章第一个场景

    def _make_view_sig(self, sid, beat_id, action_id, picks_items=None):
        if picks_items is None:
            picks_items = tuple(sorted(self.picks.items()))
        return (
            self._serial,
            self.session.revision if self.session else -1,
            sid,
            beat_id,
            action_id,
            picks_items,
            self.page,
            self.props.editable,
            getattr(self.P, 'target_vp', None) if self.P else None,
            getattr(self.P, 'target_base', None) if self.P else None,
            id(self.scenes._ch),
        )

    def _is_same_selection_noop(self, sid, beat_id, action_id, ch, picks_items):
        if self._view_sig is None or self.playback.active:
            return False
        v = self.stage.view
        if v._overlay is not None or v._args is None or v._pending:
            return False
        if self.scenes._ch is not ch:
            return False
        if self.props.draft_problem() or self.props.action_pending():
            return False
        try:
            if self.props.editor is not None and self.props.editor.document().isModified():
                return False
        except RuntimeError:
            pass
        return self._view_sig == self._make_view_sig(sid, beat_id, action_id, picks_items)

    def select_scene(self, sid, beat_id=None, action_id=None, announce=True):
        if not self.P or sid not in self.P.scenes:
            return
        if not self._draft_ok('切换场景'):
            return
        ch = self.P.chapter_of(sid)
        sc = self.P.scenes[sid]
        if beat_id:
            test_picks = dict(self.picks)
            self.P.reveal_picks(sc, beat_id, test_picks)
            picks_items = tuple(sorted(test_picks.items()))
        else:
            test_picks = None
            picks_items = tuple(sorted(self.picks.items()))
        if self._is_same_selection_noop(sid, beat_id, action_id, ch, picks_items):
            self.last_scene[ch['id']] = sid
            return
        prev = self.P.chapter_of(self.scene_id) if self.scene_id else None
        rev = self.session.revision if self.session else -1
        beats_sig = (self._serial, rev, sid)
        same_scene_tree = (self._beats_sig == beats_sig and self.scene_id == sid)
        self.scene_id = sid
        self.last_scene[ch['id']] = sid
        self.beat_id, self.action_id = beat_id, action_id
        if test_picks is not None:
            self.picks.update(test_picks)
        self.scenes.show_chapter(self.P, ch, sid)
        if not same_scene_tree:
            self.beats.show_scene(self.P, sc)
            self._beats_sig = beats_sig
        self._refresh_views()
        if announce and prev is not None and prev is not ch:
            self.flash(f'已切换到 {ch["title"]}（第 {self.P.chapter_index(ch) + 1} / {len(self.P.chapters)} 章）')

    def select_beat(self, beat_id, action_id=None):
        if not self.P or not self.scene_id:
            return
        if not self._draft_ok('切换节拍'):
            return
        sc = self.sc()
        if beat_id and not self.P.beat(sc, beat_id):
            return
        ch = self.P.chapter_of(self.scene_id)
        if beat_id:
            test_picks = dict(self.picks)
            self.P.reveal_picks(sc, beat_id, test_picks)
            picks_items = tuple(sorted(test_picks.items()))
        else:
            test_picks = None
            picks_items = tuple(sorted(self.picks.items()))
        if self._is_same_selection_noop(self.scene_id, beat_id, action_id, ch, picks_items):
            return
        self.beat_id, self.action_id = beat_id, action_id
        if test_picks is not None:
            self.picks.update(test_picks)
        self._refresh_views()

    def _refresh_views(self, rebuild_props=True):
        """rebuild_props=False：正文刚从输入框记入时，不重建右栏（保留输入框与焦点），只刷新其他视图。
        选择、编辑、撤销、换场景都经过这里：试演先回到空闲（时刻与路线以新的工程内容为准）。"""
        self._stop_play()
        P, sc = self.P, self.sc()
        T = P.timing(sc, self.picks)
        self.timeline.show_scene(P, sc, T, self.beat_id, self.action_id, self.picks)
        if self.session:
            spot = E.find_spot(P, sc, self.beat_id, self.picks)
            self.timeline.set_spot('加在：' + self._where_text(spot), spot['kind'] == 'block')
        self.beats.select(self.beat_id)
        b = P.beat(sc, self.beat_id) if self.beat_id else None
        a = None
        if self.action_id:
            a, _ = P.find_action(sc, self.action_id)
        if not rebuild_props:
            pass
        elif a is not None:
            self.props.show_action(P, sc, b, a, {'picks': self.picks, 'caps': self._caps(), 'T': T})
        elif b is not None:
            self.props.show_beat(P, sc, b, T.by_id.get(b['id']), self.picks)
        else:
            self.props.show_scene(P, sc)
        self._refresh_stage()
        if self.page == PAGE_FLOW:
            self.flow.show_chapter(P, P.chapter_of(self.scene_id), self.scene_id)
        elif self.page == PAGE_EXPORT:
            self._refresh_export()
        self._refresh_pages()
        self._refresh_crumbs(b, a)
        self._view_sig = self._make_view_sig(self.scene_id, self.beat_id, self.action_id) if rebuild_props else None

    def _refresh_stage(self):
        """选中节拍（或开场布置）的静止画面；不动右栏。"""
        P, sc = self.P, self.sc()
        b = P.beat(sc, self.beat_id) if self.beat_id else None
        a = P.find_action(sc, self.action_id)[0] if self.action_id else None
        S = P.stage_state(sc, self.picks, self.beat_id)
        focus = set()
        if a is not None and a['target'] in S['actors']:
            focus = {a['target']}
        elif b is not None:
            focus = {x['target'] for x in b['actions'] if x['target'] in S['actors']}
        self.stage.show(P, sc, S, P.viewport(sc), P.beat_label(sc, self.beat_id) if b else None, focus)

    # ---- 试演（第四阶段；声音见 desktop_audio）
    def _stop_play(self):
        """编辑 / 换选择 / 换场景 / 撤销 / 打开 / 关闭：试演回到空闲（调用方接着重画静止画面）。"""
        if self.playback.active:
            self.playback.stop(emit=False)
            self.timeline.set_transport('', 0, 0)
        self.audio.stop_all()                       # stop(emit=False) 不发信号：声音在这里一起停下

    def _ensure_play_attached(self):
        if not self.P or not self.scene_id:
            return False
        if not self.playback.active:
            self.playback.attach(self.P, self.sc(), self.picks)
        if self.page != PAGE_STAGE:
            self.set_page(PAGE_STAGE)
        return True

    def play_toggle(self):
        """播放 / 暂停（等待点击时＝继续）。选中节拍时从该拍开头；暂停后原地继续；播完后从头。"""
        if self._ensure_play_attached():
            self.playback.toggle(self.beat_id)

    def play_from_start(self):
        if self._ensure_play_attached():
            self.stage.view.clear_blocking()     # 换到别的时刻：之前挡住下一帧的记录作废
            self.playback.from_start()

    def seek(self, t):
        """时间尺：先停下，画面是该时刻的中间状态（不改选择、不改工程）。"""
        if self._ensure_play_attached():
            self.stage.view.clear_blocking()
            self.playback.seek(t)

    def _space(self):
        if self.playback.playing and self.playback.hold in ('click', 'voice', 'intro'):
            self.playback.release()                 # 等点击＝继续；等配音＝跳过这一句
        else:
            self.play_toggle()

    def _stage_clicked(self):
        if self.playback.playing and self.playback.hold in ('click', 'voice', 'intro'):
            self.playback.release()

    # ---- 第三十三阶段：试演里的选项、影片（舞台上的可点控件；只改试演路线，不写工程）
    def _movie_why(self, b):
        caps = self.caps.caps
        if caps.get('state') != 'ok':
            return '还没有读到后端能力（点上方的「重新读取能力」），不能放映影片'
        mv = caps.get('mv') or {}
        return '' if mv.get('ok') else '后端没有影片文件接口（movie_file）或约定不一致，不能放映影片'

    def _stage_actions(self):
        k = self.playback.can_skip()
        return [(k, '跳过影片' if k == 'skip' else '跳过这一拍')] if k else []

    def _stage_action(self, key):
        pb = self.playback
        if key.startswith('choice:'):
            r = pb.choose(int(key[7:]))
            if r is None or r[0] == 'exit':       # 场景结尾的出口选项：进入下一个场景由 entered 同步界面
                return
            cid, k = r
            self.picks[cid] = k                   # 同现行 Studio：时间轴跟着显示玩家选的分支（界面状态，不写工程、不进撤销）
            self.timeline.show_scene(self.P, self.sc(), pb.T, self.beat_id, self.action_id, self.picks)
            self.timeline.set_transport(pb.status, pb.t, pb.total, pb.message)
        elif key in ('skip', 'pass'):
            pb.skip()

    # ---- 第三十四阶段：连播
    def _play_leave_why(self):
        """连播要离开当前场景前：右栏有还没记入 / 应用的修改就不离开（不自动记入、不丢掉）。"""
        try:
            ed = self.props.editor
            typing = ed is not None and ed.document().isModified()
        except RuntimeError:
            typing = False
        if typing or self.props.action_pending() or self.props.draft_problem():
            return '右栏有还没记入 / 应用的修改（先记入或还原，再继续连播）'
        return ''

    def _on_play_enter(self, sid):
        """连播进入了场景 sid：章节 / 场景列表、节拍栏、右栏、时间轴、位置跟着换（不走 select_scene，不停下试演）；
        溶解先留下旧画面；声音按 apEnter 延续；挡住旧场景下一帧的图像记录作废。"""
        self._view_sig = None
        self._beats_sig = None
        pb = self.playback
        if pb.tx is not None and pb.tx.get('type') == 'dissolve':
            self.stage.view.take_snapshot()
        self.audio.enter_scene(sid)
        self.stage.view.clear_blocking()
        self.scene_id, self.beat_id, self.action_id = sid, None, None
        ch = self.P.chapter_of(sid)
        if ch:
            self.last_scene[ch['id']] = sid
        self.scenes.show_chapter(self.P, ch, sid)
        self.beats.show_scene(self.P, self.sc())
        self.props.show_scene(self.P, self.sc())
        self.timeline.show_scene(self.P, self.sc(), pb.T, None, None, self.picks)
        spot = E.find_spot(self.P, self.sc(), None, self.picks)
        self.timeline.set_spot('加在：' + self._where_text(spot), spot['kind'] == 'block')
        self._refresh_crumbs(None, None)
        if self.page == PAGE_FLOW:
            self.flow.show_chapter(self.P, ch, sid)
        self._refresh_pages()

    def _on_playback(self):
        pb = self.playback
        if not self.P or not self.scene_id:
            return
        if not pb.active:
            self.timeline.set_transport('', 0, 0)
            self._refresh_stage()
            return
        self._view_sig = None
        word = {'playing': '播放中', 'loading': '读取中', 'hold': '等待点击', 'voice': '等配音', 'choice': '等待选择',
                'paused': '已暂停', 'stopped': '已停下', 'ended': '播完'}.get(pb.status, '')
        overlay = {'stamp': f'试演 · {word}', 'hint': pb.message if pb.status in ('hold', 'loading', 'voice') else ''}
        label = f'试演 {M.fmt_ms(pb.t)} / {M.fmt_ms(pb.total)}' + ('' if self.audio.enabled else ' · 静音')
        if pb.status in ('playing', 'choice') and pb.message:
            label += f' · {pb.message}'
        self.timeline.set_sound_status(self.audio.status())
        self.stage.show_frame(self.P, self.sc(), pb.S, self.P.viewport(self.sc()), overlay, label)
        self.timeline.set_transport(pb.status, pb.t, pb.total, pb.message)
        if pb.status in ('stopped', 'ended') and pb.message:
            self.flash(pb.message, 'warn' if pb.status == 'stopped' else 'info', 15000)

    def _refresh_crumbs(self, b, a):
        P, sc = self.P, self.sc()
        ch, i = P.scene_pos(self.scene_id)
        ci = P.chapter_index(ch)
        segs = [(P.title, 'project'), (f'{ch["title"]}（{ci + 1}/{len(P.chapters)}）', 'chapter'),
                (f'#{i + 1} {sc["title"] or "（无标题）"}（{i + 1}/{len(ch["scenes"])}）', 'scene')]
        if b is not None:
            segs.append((f'节拍 {P.beat_label(sc, b["id"])}', None))
        if a is not None:
            segs.append((f'{M.TYPE_LABEL.get(a["type"], a["type"])} · {P.target_name(sc, a["target"])}', None))
        self.band.crumbs.set_segments(segs)
        pos = f'{M.tx_ch_name(ch)} #{i + 1}'
        if b is not None:
            pos += f' · 节拍 {P.beat_label(sc, b["id"])}'
        self.st_pos.setText(pos)

    # ---- 台词编辑（第二阶段）
    def _flush(self):
        """记入输入框里的正文；False＝草稿被拒绝、仍在框里。"""
        return self.props.flush()

    def _draft_ok(self, what, apply_action=True):
        """输入框里有被拒绝的台词草稿、动作面板里有无效的修改时：默认留在原处（不切换、不撤销、不保存、不打开、不关闭）；
        只有明确选择「放弃」才继续。动作面板里有效的修改先应用（可撤销）；apply_action=False（撤销 / 重做）时不自动应用，
        有还没应用的动作修改同样拦下。返回 True＝可以继续。"""
        if apply_action:
            ok = self._flush()
        else:
            ok = self.props.flush_line() and not self.props.action_pending()
        if ok:
            return True
        act = self.props.editor is None and self.props.action_pending()
        if act:
            why = self.props.draft_problem() or '动作面板里有还没应用的修改（撤销 / 重做前不自动应用）'
            title, drop_text = '动作修改没有应用', '放弃这些修改'
            body = f'动作面板里的修改没有应用：{why}。\n{what}之前要怎么处理？'
        else:
            why = self.props.draft_problem() or '正文不符合工程文件规则'
            title, drop_text = '台词草稿没有记入', '放弃这段草稿'
            body = f'输入框里的台词没有记入：{why}。\n{what}之前要怎么处理？'
        if self.interactive:
            box = QMessageBox(QMessageBox.Icon.Warning, title, body, QMessageBox.StandardButton.NoButton, self)
            back = box.addButton('返回修改', QMessageBox.ButtonRole.RejectRole)
            drop = box.addButton(drop_text, QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(back)
            box.exec()
            choice = 'discard' if box.clickedButton() is drop else 'cancel'
        else:
            choice = self.draft_policy
            self.reports.append((title, [f'{what}：{why}', f'处理：{choice}'], 'warn'))
        if choice == 'discard' and act:
            self.props.discard_action_draft()
            self.flash('已放弃没有应用的动作修改（工程里的动作没有变化）。')
            self._update_edit_state()
            return not self.props.action_pending()
        if choice == 'discard':
            ed = self.props.editor
            b = self.P.beat(self.P.scenes[self.scene_id], self.beat_id) if self.P and self.scene_id and self.beat_id else None
            self.props.discard_draft(b['text'] if b and b.get('kind') == 'line' else '')
            self.flash('已放弃没有记入的台词草稿（工程里的正文没有变化）。')
            self._update_edit_state()
            return ed is None or not self.props.draft_problem()
        self._resync_selection()
        if act:
            self.flash(f'没有{what}：动作面板里的修改没有应用（{why}）。请先应用或改正，或点「还原」。', 'warn', 15000)
        else:
            self.props.focus_editor()
            self.flash(f'没有{what}：台词草稿没有记入（{why}）。请先修改，或选择放弃草稿。', 'warn', 15000)
        self._update_edit_state()
        return False

    def _resync_selection(self):
        """被拦下的切换：左栏、时间轴、流程的选中标记回到当前场景 / 节拍（不重建右栏，草稿留在框里）。"""
        if not self.P or not self.scene_id:
            return
        ch = self.P.chapter_of(self.scene_id)
        self.scenes.show_chapter(self.P, ch, self.scene_id)
        self.beats.select(self.beat_id)
        self.timeline.canvas.set_selection(self.beat_id, self.action_id)
        if self.page == PAGE_FLOW:
            self.flow.show_chapter(self.P, ch, self.scene_id)

    def _where_text(self, spot):
        """位置说明：先写节拍 / 分支里的位置，再写章与场景（窄的时候省略的是后面）。"""
        ch, i = self.P.scene_pos(self.scene_id)
        return f'{spot["text"]} · {M.tx_ch_name(ch)} #{i + 1}「{M.trunc(self.sc()["title"] or "（无标题）", 10)}」'

    def _after_edit(self, beat_id, action_id=None, rebuild_props=True):
        """改动之后刷新所有视图；场景列表与节拍树里的拍数、文字也跟着更新。"""
        self._view_sig = None
        self._beats_sig = None
        self.beat_id, self.action_id = beat_id, action_id
        if beat_id:
            self.P.reveal_picks(self.sc(), beat_id, self.picks)
        self.scenes._ch = None
        self.scenes.show_chapter(self.P, self.P.chapter_of(self.scene_id), self.scene_id)
        self.beats.show_scene(self.P, self.sc())
        self._beats_sig = (self._serial, self.session.revision if self.session else -1, self.scene_id)
        self._refresh_views(rebuild_props)
        self._update_issues()
        self._update_edit_state()

    def _insert(self, kind, beat_id, mode, use_selection):
        if not self.session or not self.scene_id:
            return None
        if not self._draft_ok('插入'):
            return None
        if self.page != PAGE_STAGE:
            self.set_page(PAGE_STAGE)
        anchor = self.beat_id if use_selection else beat_id
        spot = E.find_spot(self.P, self.sc(), anchor, self.picks, mode, reuse_blank=(kind == 'line'))
        where = self._where_text(spot)
        if spot['kind'] == 'block':
            self.select_beat(spot['beat'])
            self.flash(f'{where}。没有修改。', 'warn', 12000)
            return None
        if spot['kind'] == 'use':
            self.select_beat(spot['beat'])
            self.props.focus_editor()
            self.flash(f'{where}：直接在右侧输入。')
            return spot['beat']
        sel = (self.beat_id, self.action_id)
        if kind == 'line':
            nid = self.session.insert_line(self.scene_id, spot, sel_before=sel)
        else:
            nid = self.session.insert_wait(self.scene_id, spot, sel_before=sel)
        if not nid:
            self.flash(f'没有插入：{where} 已经不存在，请重新选择节拍。', 'warn')
            return None
        self._after_edit(nid)
        if kind == 'line':
            self.props.focus_editor()
        self.flash(f'已在 {where} 加{"一句台词" if kind == "line" else "一个「等待动作完成」节拍"}（Ctrl+Z 撤销）。')
        return nid

    def add_line(self, beat_id=None, mode='after'):
        """「＋台词」：没给节拍＝按当前选择决定位置（见 desktop_edit.find_spot）。"""
        return self._insert('line', beat_id, mode, use_selection=beat_id is None)

    def add_wait(self, beat_id=None, mode='after'):
        return self._insert('wait', beat_id, mode, use_selection=beat_id is None)

    def add_transition(self, beat_id=None, mode='after', method=None, choice=None):
        """插入转场节拍（位置同「＋ 等待节拍」）。method＝菜单里直接选的方式（非遮罩：800 ms 直接插入，同现行 Studio）；
        method 为 None 或原作遮罩＝先在对话框里选（检查脚本用 transition_choice_provider）；取消＝工程、撤销记录、ID 都不变。"""
        if not self.session or not self.scene_id:
            return None
        if not self._draft_ok('插入转场节拍'):
            return None
        if self.page != PAGE_STAGE:
            self.set_page(PAGE_STAGE)
        anchor = self.beat_id if beat_id is None else beat_id
        spot = E.find_spot(self.P, self.sc(), anchor, self.picks, mode, reuse_blank=False)
        where = self._where_text(spot)
        if spot['kind'] == 'block':
            self.select_beat(spot['beat'])
            self.flash(f'{where}。没有修改。', 'warn', 12000)
            return None
        caps = self._caps()
        if choice is None and method and method != 'mask':
            choice = {'method': method, 'dur': TA.INSERT_DEFAULT_MS}
        if choice is None:
            if self.transition_choice_provider is not None:
                choice = self.transition_choice_provider(spot, method, caps)
            elif self.interactive:
                dlg = TA.TransitionInsertDialog(self.P, self.sc(), self.picks, spot, where, caps, method, self.tcaps.thumb, self)
                choice = dlg.result_choice if dlg.exec() else None
                dlg.deleteLater()
            if choice is None:
                self.flash('已取消：没有插入转场节拍（工程没有变化）。')
                return None
        plan = TA.plan_insert(self.P, self.sc(), self.picks, spot, choice, caps)
        if not plan['ok']:
            self.flash(f'没有插入：{plan["why"]}', 'warn', 15000)
            return None
        self._stop_play()
        nid = self.session.insert_transition(self.scene_id, spot, plan['fields'], sel_before=(self.beat_id, self.action_id))
        if not nid:
            self.flash(f'没有插入：{where} 已经不存在，请重新选择节拍。', 'warn')
            return None
        self._after_edit(nid)
        warn = plan['warn']
        self.flash(f'已在 {where} {plan["label"]}（Ctrl+Z 撤销；右栏可以再改方式 / 遮罩 / 时长）。'
                   + (' 注意：' + '；'.join(warn) if warn else ''), 'warn' if warn else 'info', 20000 if warn else 9000)
        return nid

    def _on_insert_request(self, kind, beat_id, mode):
        if kind in SB.NEW_KINDS:
            self.add_special(kind, beat_id or None, mode)
        elif kind == 'line':
            self.add_line(beat_id, mode)
        elif kind.startswith('transition'):
            self.add_transition(beat_id, mode, kind.partition(':')[2] or None)
        else:
            self.add_wait(beat_id, mode)

    # ---- 第十九阶段：剩下的节拍、配音、节拍说明 / 路线标记、选项整理
    def _run_dialog(self, dlg):
        """对话框（父对象＝主窗口）：检查脚本用 dialog_provider；非交互又没有 provider＝取消。返回是否确定。"""
        if self.dialog_provider is not None:
            return bool(self.dialog_provider(dlg))
        return bool(self.interactive and dlg.exec())

    def _confirm_text(self, title, text, yes='删除'):
        if self.beat_delete_confirm is not None:
            return bool(self.beat_delete_confirm({'summary': text}))
        if not self.interactive:
            return False
        box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.NoButton, self)
        drop = box.addButton(yes, QMessageBox.ButtonRole.DestructiveRole)
        back = box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(back)
        box.setEscapeButton(back)
        box.exec()
        ok = box.clickedButton() is drop
        box.deleteLater()
        return ok

    def _scene_edit(self, label, fn, sel_after=None, guard=None):
        """当前场景里的一次修改（写入后跑载入检查；guard＝再按所有能走到的分支路线检查；一条撤销记录）。
        失败＝写明原因，工程、ID、历史都不变。"""
        s = self.session
        sel = (self.beat_id, self.action_id)
        self._stop_play()
        if not s.commit_checked(label, self.scene_id, fn, sel, sel_after or sel, guard=guard):
            self.flash(f'没有{label}：{s.refused or "工程没有变化"}', 'warn' if s.refused else 'info', 15000)
            return False
        return True

    def _route_guard(self):
        """写入时的再检查：持续运动与所有能走到的分支路线上新增的动作问题（desktop_route_validation；原有的不算、不修）。"""
        P, picks, caps = self.P, dict(self.picks), self._caps()
        return lambda pre, post: XA.route_check(P, pre, post, picks, caps)

    def _dialog_commit(self, dlg, apply):
        """对话框确定后用 apply(对话框) → (是否写入, 原因) 写入。被拒绝＝原因写在同一个对话框里、输入留着，可以接着改；
        写入成功 / 没有变化 / 取消才关闭。检查脚本（dialog_provider）与非交互不反复。返回是否写入。"""
        done = False
        try:
            while self._run_dialog(dlg):
                ok, why = apply(dlg)
                if ok or not why:
                    done = ok
                    break
                dlg.show_error(why)
                if self.dialog_provider is not None or not self.interactive:
                    break
        finally:
            if hasattr(dlg, 'shutdown'):        # 带网络读取的对话框：关闭后不再采用迟到的回应
                dlg.shutdown()
            dlg.deleteLater()
        return done

    def _commit_result(self, ok):
        return ok, '' if ok else self.session.refused

    def _attach_picks(self, before):
        """这次操作前后时间轴展开的分支（picks，只属于界面，不写入工程）的差别，跟这条撤销记录放在一起：撤销 / 重做时一起还原。"""
        d = {k: (before.get(k), self.picks.get(k)) for k in set(before) | set(self.picks) if before.get(k) != self.picks.get(k)}
        if d and self.session.undo_stack:
            self.session.undo_stack[-1]['picks'] = d

    def _subtree_choices(self, beats):
        return [x['id'] for x, *_ in self.P.each_beat({'beats': list(beats)}) if M.is_track_choice(x)]

    def add_special(self, kind, beat_id=None, mode='after', stay=False):
        """插入文字引言 / OP 影片 / 图片字幕 ED / 选项（位置同「＋ 等待节拍」；内容在右栏改）。stay＝留在当前页（OP·引言页）。"""
        if not self.session or not self.scene_id or not self._draft_ok('插入'):
            return None
        if self.page != PAGE_STAGE and not stay:
            self.set_page(PAGE_STAGE)
        anchor = self.beat_id if beat_id is None else beat_id
        spot = E.find_spot(self.P, self.sc(), anchor, self.picks, mode, reuse_blank=False)
        where = self._where_text(spot)
        if spot['kind'] != 'insert':
            if spot.get('beat'):
                self.select_beat(spot['beat'])
            self.flash(f'{where}。没有修改。', 'warn', 12000)
            return None
        P, s, out = self.P, self.session, {}

        def fn(sc):
            b = SB.new_beat(kind, s.new_id)
            if not E.place_beat(P, sc, spot['where'], b):
                return False
            if kind == 'choice':
                SB.set_merge(P, sc, b['id'])
            out['id'] = b['id']
        if not self._scene_edit(f'插入{SB.NEW_KINDS[kind]}', fn, guard=self._route_guard()):
            return None
        s.undo_stack[-1]['sel_after'] = (out['id'], None)
        self._after_edit(out['id'])
        self.flash(f'已在 {where} 插入{SB.NEW_KINDS[kind]}（Ctrl+Z 撤销；在右栏改内容）。')
        return out['id']

    def _on_voice(self, sid, bid, choice):
        if not self.session or sid != self.scene_id or not self._draft_ok('修改配音'):
            return
        if self._scene_edit('修改配音', XA.voice_fn(bid, choice), (bid, None)):
            self.flash('已修改配音（Ctrl+Z 撤销）。')
        self._after_edit(bid)

    def _on_beat_form(self, sid, bid, edits):
        if not self.session or sid != self.scene_id:
            return
        b = self.P.beat(self.sc(), bid)
        if b is None:
            return
        label = f'修改{M.BEAT_KIND.get(b["kind"], "节拍")}'
        self._stop_play()
        if not self.session.commit_checked(label, sid, SB.beat_edit_fn(self.P, b, edits), (bid, None), (bid, None),
                                           guard=self._route_guard()):
            why = self.session.refused or '值没有变化'
            self.props.reject_action(why, next((k for k in edits if k != '_kind'), ''))
            self.flash(f'没有{label}：{why}', 'warn', 15000)
            self._update_edit_state()
            return
        self._after_edit(bid)
        self.flash(f'已{label}（Ctrl+Z 撤销）。')

    def edit_beat_meta(self, bid):
        if not self.session or not self.scene_id or not self._draft_ok('修改节拍说明'):
            return
        b = self.P.beat(self.sc(), bid)
        if b is None:
            return
        if self._dialog_commit(SB.MetaDialog(self, self.P, b), lambda d: self._commit_result(
                self._scene_edit('修改节拍说明 / 路线标记', SB.meta_fn(self.P, bid, d.result_value()), (bid, None)))):
            self._after_edit(bid)
            self.flash('已修改节拍说明 / 路线标记（Ctrl+Z 撤销）。')

    def choice_option_op(self, bid, op, k):
        """选项整理：add / up / down / del、fx（这个选项的路线标记）、lines（旧格式选项的台词）、expand（展开为分支）。
        重排 / 删除时时间轴展开的分支跟着这个选项走；被删掉的分支里的展开记录去掉。前后的 picks 跟撤销记录放在一起。"""
        if not self.session or not self.scene_id or not self._draft_ok('整理选项', apply_action=False):
            return
        b = self.P.beat(self.sc(), bid)
        if b is None or b.get('kind') != 'choice':
            return
        P, s, opts = self.P, self.session, b['options']
        before = dict(self.picks)
        if op in ('fx', 'lines'):
            dlg = SB.OptionFxDialog(self, P, opts[k]) if op == 'fx' else SB.LinesDialog(self, P, self.sc(), opts[k])
            label = '修改选项的路线标记' if op == 'fx' else '修改选项的台词'
            mk = SB.option_fx_fn if op == 'fx' else SB.lines_fn
            if self._dialog_commit(dlg, lambda d: self._commit_result(self._scene_edit(label, mk(P, bid, k, d.result_value()), (bid, None)))):
                self._after_edit(bid)
                self.flash(f'已{label}（Ctrl+Z 撤销）。')
            return
        if op == 'del' and not self._confirm_text('删除选项', f'会删除{SB.option_summary(opts[k])}。可以撤销（Ctrl+Z）。'):
            self.flash('已取消：没有删除选项。')
            return
        if op == 'expand' and not self._confirm_text(
                '展开为分支', '会把每个选项后面的台词变成分支里的台词节拍（新 ID；说话人、正文、选项的路线标记保留），'
                              '出口汇合到这个选项的下一拍。可以撤销（Ctrl+Z）。', yes='展开'):
            self.flash('已取消：没有展开。')
            return
        gone = self._subtree_choices(opts[k].get('beats') or []) if op == 'del' and M.is_obj(opts[k]) else []
        label = {'add': '添加选项', 'up': '选项上移', 'down': '选项下移', 'del': '删除选项', 'expand': '展开为分支'}[op]
        fn = SB.expand_fn(P, bid, s.new_id) if op == 'expand' else SB.option_fn(P, bid, op, k, s.new_id)
        if not self._scene_edit(label, fn, (bid, None), guard=self._route_guard()):
            return
        cur = self.picks.get(bid)
        if cur is not None and op in ('up', 'down'):
            j = k + (-1 if op == 'up' else 1)
            self.picks[bid] = j if cur == k else k if cur == j else cur
        elif op == 'del':
            for cid in gone:
                self.picks.pop(cid, None)
            if cur == k:
                self.picks.pop(bid)
            elif cur is not None and cur > k:
                self.picks[bid] = cur - 1
        self._attach_picks(before)
        self._after_edit(bid)
        self.flash(f'已{label}（Ctrl+Z 撤销）。')

    # ---- 第十九阶段：章节 / 场景 / 工程设置（desktop_structure；整份快照，一条撤销记录）
    def _structure_menu(self):
        menu = QMenu(self)
        if self.session and self.scene_id:
            sm = menu.addMenu('场景')
            sm.addAction('新建场景（本场景之后）', self.scene_add)
            sm.addAction('属性（标题 / 挂接点）…', self.scene_props)
            sm.addAction('上移', lambda: self.scene_move(-1))
            sm.addAction('下移', lambda: self.scene_move(1))
            sm.addAction('移到其他章节…', self.scene_move_to)
            sm.addAction('删除场景…', self.scene_delete)
            menu.addAction('开场布置…', self.edit_setup)
            menu.addAction('出口与衔接…', self.edit_exit)
            cm = menu.addMenu('章节')
            cm.addAction('新建章节（本章之后）', self.chapter_add)
            cm.addAction('属性（标题 / 说明 / 测试章）…', self.chapter_props)
            cm.addAction('上移', lambda: self.chapter_move(-1))
            cm.addAction('下移', lambda: self.chapter_move(1))
            cm.addAction('删除章节…', self.chapter_delete)
            menu.addSeparator()
            menu.addAction('路线标记…', self.edit_vars)
            menu.addAction('素材与角色…', self.edit_assets)
            menu.addAction('扫描 / 导入素材…', self.import_assets)
            menu.addAction('原作人物…', self.bind_speaker)
            menu.addAction('工程设置…', self.edit_project)
        menu.addAction('新建工程…', self.new_project)
        menu.exec(QCursor.pos())

    def _project_edit(self, label, fn, out=None):
        s = self.session
        if not s or not self._draft_ok(label):
            return False
        self._stop_play()
        before = self.scene_id
        if not s.commit_project(label, fn, (self.beat_id, self.action_id), (None, None), (before, before)):
            self.flash(f'没有{label}：{s.refused or "工程没有变化"}', 'warn' if s.refused else 'info', 15000)
            return False
        after = (out or {}).get('sid') or before
        # 场景没变（改素材 / 原作人物 / 路线标记 / 工程设置 / 场景属性……）：写入与重做都回到原来的节拍 / 动作
        keep = (self.beat_id, self.action_id) if after == before else (None, None)   # 新建的元组：撤销 / 重做按对象认是哪一边
        s.undo_stack[-1].update(view=(before, after), sel_after=keep)
        self._after_structure(after, keep)
        self.flash(f'已{label}（Ctrl+Z 撤销）。')
        return True

    def _after_structure(self, sid, sel=None):
        """章节 / 场景改动或撤销之后：章节列表、场景列表、节拍、舞台、流程都按新的工程重画。
        sel＝(节拍, 动作)：还在这个场景里就选回它（第三十阶段；不在＝停在场景）。"""
        P = self.P
        self.last_scene = {k: v for k, v in self.last_scene.items() if v in P.scenes}
        if sid not in P.scenes:
            sid = P.chapters[0]['scenes'][0]
        bid, aid = sel or (None, None)
        if bid and P.beat(P.scenes[sid], bid) is None:
            bid = aid = None
        if aid and P.find_action(P.scenes[sid], aid)[0] is None:
            aid = None
        self.scenes.set_project(P)
        self._view_sig = None
        self._beats_sig = None
        self.scene_id = None
        self.select_scene(sid, bid, aid, announce=False)
        if self.page == PAGE_FLOW:
            self.flow.show_chapter(P, P.chapter_of(sid), sid)
        self._update_issues()
        self._update_edit_state()

    def scene_add(self):
        out = {}
        self._project_edit('新建场景', ST.add_scene(self.P.chapter_of(self.scene_id)['id'], self.scene_id, '新场景', out), out)

    def scene_props(self):
        if not self.session or not self._draft_ok('修改场景属性'):
            return
        sid = self.scene_id
        self._dialog_commit(ST.SceneDialog(self, self.sc()), lambda d: self._commit_result(
            self._project_edit('修改场景属性', ST.scene_props_fn(sid, *d.value()))))

    def scene_move_to(self):
        if not self.session or not self._draft_ok('移动场景'):
            return
        sid = self.scene_id
        if len(self.P.chapters) < 2:
            self.flash('没有移动：只有一个章节。', 'warn')
            return
        if len(self.P.chapter_of(sid)['scenes']) <= 1:
            self.flash('没有移动：这是本章唯一的场景，移走后本章会变空。', 'warn')
            return
        self._dialog_commit(ST.MoveSceneDialog(self, self.P, sid), lambda d: self._commit_result(
            self._project_edit('场景移到其他章节', ST.move_scene_to(sid, *d.value()), {'sid': sid})))

    def scene_move(self, d):
        self._project_edit('场景上移' if d < 0 else '场景下移', ST.move_scene(self.scene_id, d))

    def scene_delete(self):
        why = ST.delete_scene_why(self.P, self.scene_id)
        if why:
            self.flash(f'没有删除场景：{why}', 'warn', 15000)
            return
        sc, ch = self.sc(), self.P.chapter_of(self.scene_id)
        if not self._confirm_text('删除场景', f'会删除场景「{sc.get("title") or sc["id"]}」与它的 {len(self.P.all_beats(sc))} 拍。可以撤销（Ctrl+Z）。'):
            self.flash('已取消：没有删除场景。')
            return
        i = ch['scenes'].index(self.scene_id)
        out = {'sid': ch['scenes'][i + 1] if i + 1 < len(ch['scenes']) else ch['scenes'][i - 1]}
        self._project_edit('删除场景', ST.delete_scene(self.scene_id), out)

    def chapter_add(self):
        out = {}
        ch = self.P.chapter_of(self.scene_id)
        self._project_edit('新建章节', ST.add_chapter(ch['id'], f'第{len(self.P.chapters) + 1}章', out, self.session.new_id), out)

    def chapter_props(self):
        if not self.session or not self._draft_ok('修改章节属性'):
            return
        ch = self.P.chapter_of(self.scene_id)

        def apply(d):
            title, note, test = d.value()
            if not title:
                return False, '章节标题不能为空'
            return self._commit_result(self._project_edit('修改章节属性', ST.chapter_props_fn(ch['id'], title, note, test)))
        self._dialog_commit(ST.ChapterDialog(self, ch), apply)

    def chapter_move(self, d):
        self._project_edit('章节上移' if d < 0 else '章节下移', ST.move_chapter(self.P.chapter_of(self.scene_id)['id'], d))

    def chapter_delete(self):
        ch = self.P.chapter_of(self.scene_id)
        why = ST.delete_chapter_why(self.P, ch['id'])
        if why:
            self.flash(f'没有删除章节：{why}', 'warn', 15000)
            return
        if not self._confirm_text('删除章节', f'会删除章节「{ch["title"]}」与其中的 {len(ch["scenes"])} 个场景。可以撤销（Ctrl+Z）。'):
            self.flash('已取消：没有删除章节。')
            return
        rest = [c for c in self.P.chapters if c is not ch]
        self._project_edit('删除章节', ST.delete_chapter(ch['id']), {'sid': rest[0]['scenes'][0]})

    def _scene_dialog(self, label, dlg, guard=None):
        """场景级的对话框（开场布置 / 出口）：确定后写入（载入检查＋guard），被拒绝＝原因留在对话框里。"""
        sid = self.scene_id

        def apply(d):
            fn = (ST.scene_set_fn(sid, *d.value()) if isinstance(d, ST.SetupDialog) else ST.exit_set_fn(sid, d.value()))
            return self._commit_result(self._scene_edit(label, lambda sc: fn({'scenes': {sid: sc}}), guard=guard))
        return self._dialog_commit(dlg, apply)

    def edit_setup(self):
        if not self.session or not self._draft_ok('修改开场布置'):
            return
        if self._scene_dialog('修改开场布置', ST.SetupDialog(self, self.P, self.sc()), guard=self._route_guard()):
            self._after_edit(self.beat_id, self.action_id)
            self.flash('已修改开场布置（Ctrl+Z 撤销）。')

    def edit_exit(self):
        if not self.session or not self._draft_ok('修改出口'):
            return
        sid = self.scene_id
        if self._scene_dialog('修改出口', ST.ExitDialog(self, self.P, self.sc(), self._caps())):
            self._after_structure(sid, (self.beat_id, self.action_id))      # 出口改了场景列表 / 流程；选中的节拍照旧
            self.flash('已修改出口（Ctrl+Z 撤销）。')

    def edit_vars(self):
        if not self.session or not self._draft_ok('修改路线标记'):
            return
        self._dialog_commit(ST.VarsDialog(self, self.P), lambda d: self._commit_result(
            self._project_edit('修改路线标记', ST.vars_set_fn(d.value()))))

    def pick_movie(self, bid):
        """OP 影片：从后端的影片目录选（只读 GET；health 没声明这项能力时写明原因）。影片引用与需要的来源登记一次写入（一条撤销记录）。"""
        if not self.session or not self.scene_id or not self._draft_ok('选择影片'):
            return
        b = self.P.beat(self.sc(), bid)
        if b is None or b.get('kind') != 'movie':
            return
        mv = self.caps.caps.get('mv') or {'ok': False, 'why': '还没有读到后端能力（点上方的「重新读取能力」）', 'sources': []}
        sid, P0, s0 = self.scene_id, self.P, self.session      # 打开时的工程与编辑会话（按对象本身认，不另算指纹）

        def apply(d):
            sc = self.P.scenes.get(sid) if self.P is P0 and self.session is s0 else None
            t = self.P.beat(sc, bid) if sc is not None else None
            if t is None or t.get('kind') != 'movie':
                d.shutdown()                    # 旧窗口的选择作废：不写到别的工程 / 别的节拍
                self.flash('没有写入影片：打开选择窗口后工程、场景或这个 OP 影片节拍已经变了。请重新打开「选择影片…」。', 'warn', 15000)
                return False, ''
            v = d.result_value()
            if v is None:
                return False, '请先在列表里选一个影片，等它的资料读完'
            ok = self._project_edit('选择 OP 影片', SB.movie_fn(P0, sid, bid, v), {'sid': sid})
            if ok:      # 整份快照的撤销 / 重做之后仍选中这个影片节拍（右栏、OP·引言页不丢选中）
                self.session.undo_stack[-1]['sel_after'] = (bid, None)
            return self._commit_result(ok)
        if self._dialog_commit(SB.MovieDialog(self, self.P, b, mv, self.assets.port), apply):
            self.select_beat(bid)

    def edit_assets(self, keep=None):
        """已登记的角色与素材：名称、颜色、显示方式；没被用到的可以删除登记（第二十阶段，desktop_asset_editor）。
        keep＝(kind, key)：打开时选中这一项（素材库页）；没给＝当前台词的说话人 / 当前动作的角色。"""
        if not self.session or not self._draft_ok('修改素材与角色'):
            return
        cid = self._context_char()
        keep = keep if isinstance(keep, tuple) else ('char', cid) if cid else None
        dlg = AE.AssetDialog(self, self.P, self.caps.caps.get('ns'), self.assets.port, keep, loader=self.assets)
        self._dialog_commit(dlg, lambda d: self._commit_result(self._project_edit('修改素材与角色', d.apply_fn())))

    def _context_char(self):
        """当前角色：选中台词的说话人（已登记的角色），或选中动作所在的角色；没有＝None。"""
        sc = self.sc() if self.P and self.scene_id else None
        b = self.P.beat(sc, self.beat_id) if sc is not None and self.beat_id else None
        if b is None:
            return None
        if b.get('kind') == 'line' and self.P.char(b.get('speaker')):
            return b['speaker']
        a = next((x for x in b.get('actions') or [] if M.is_obj(x) and x.get('id') == self.action_id), None)
        act = self.P.actor(sc, a.get('target')) if a else None
        return act['char'] if act and self.P.char(act.get('char')) else None

    def bind_speaker(self, cid=None):
        """角色的原作人物（第二十二阶段，desktop_speakers）：从后端的原作说话人名单里选，或解除关联。
        只按作者选中的人物写入（名称、能确定的原作配色、nativeSpeaker 引用），一条撤销记录；不按资源名猜人物。"""
        if not self.session or not self._draft_ok('关联原作人物'):
            return
        if not self.P.cast:
            self.flash('工程里还没有角色：先用「扫描 / 导入素材…」导入立绘。', 'warn', 10000)
            return
        cid = cid if isinstance(cid, str) and self.P.char(cid) else (self._context_char() or self.P.cast[0]['id'])
        ns = self.caps.caps.get('ns') or {'ok': False, 'sources': []}
        P0, s0 = self.P, self.session                           # 打开时的工程与编辑会话（按对象本身认）

        def apply(d):
            if self.P is not P0 or self.session is not s0:
                d.shutdown()
                self.flash('没有修改原作人物：打开窗口后工程已经换了。请重新打开「原作人物…」。', 'warn', 15000)
                return False, ''
            act = d.result_value()
            if act is None:
                return False, '先选一个原作人物的名字，等它的资料读完'
            c = P0.char(act['cid'])
            if c is None:
                return False, '这个角色已经不在工程里'
            if act['op'] == 'unbind':
                r = c.get('nativeSpeaker')
                if not M.is_obj(r):
                    return False, ''
                return self._commit_result(self._project_edit(f'解除原作人物「{M.trunc(r.get("name", ""), 10)}」',
                                                              SPK.unbind_fn(c['id'])))
            if SPK.same(c, act['j']):
                return False, '已经是这个原作人物'
            return self._commit_result(self._project_edit(f'关联原作人物「{M.trunc(act["j"]["name"], 10)}」',
                                                          SPK.bind_fn(c['id'], act['j'])))
        self._dialog_commit(SPK.SpeakerDialog(self, P0.cast, cid, ns, self.assets.port, P0.source, pick_char=True, loader=self.assets),
                            apply)

    def import_assets(self):
        """扫描 / 导入素材（第二十一阶段，desktop_asset_import）：立绘、背景 / CG、音乐 / 音效 / 配音。登记与需要的来源、角色一次写入
        （一条撤销记录）；同一来源 / 资源 / 身份已登记＝复用不重复；不改场景。"""
        if not self.session or not self._draft_ok('导入素材'):
            return
        imp = self.caps.caps.get('imp')
        if not imp:
            self.flash('还没有读到后端能力：点上方的「重新读取能力」后再扫描素材。', 'warn', 12000)
            return
        P0, s0 = self.P, self.session                           # 打开时的工程与编辑会话（按对象本身认）

        def apply(d):
            if self.P is not P0 or self.session is not s0:
                d.shutdown()
                self.flash('没有导入：打开窗口后工程已经换了。请重新打开「扫描 / 导入素材…」。', 'warn', 15000)
                return False, ''
            v = d.result_value()
            if v is None:
                return False, '请先在列表里选一项，等它的资料读完'
            if v['owner'] and not any(c['id'] == v['owner'] for c in P0.cast):
                return False, '选定的归属角色已经不在工程里'
            had = AI.existing(P0, v)
            if had is not None:
                self.flash(f'已经登记过（{" / ".join(had) if isinstance(had, tuple) else had}），没有重复登记；直接在选择列表里用它。',
                           'info', 12000)
                return False, ''
            why = AI.conflict(P0, v)
            if why:
                return False, why
            fn, label = AI.commit_fn(P0, v, s0.new_id)
            return self._commit_result(self._project_edit(label, fn))
        self._dialog_commit(AI.ImportDialog(self, self.P, imp, self.assets.port, loader=self.assets), apply)

    # ---- 第三十四阶段 PNG：本地 PNG 立绘（不需要后端；文件先进会话暂存，另存时放到工程目录）
    def local_png(self, body_id='', owner=''):
        """素材库「本地 PNG…」：整张 PNG 导入成新角色 / 已有角色的新立绘，或追加表情到选中的本地立绘（画布固定）。
        图片、角色、立绘一次写入（一条撤销记录）。"""
        if not self.session or not self._draft_ok('导入本地 PNG'):
            return False
        P0, s0 = self.P, self.session
        body = P0.body(body_id) if body_id else None
        body = body if M.is_local(body) else None

        def apply(d):
            if self.P is not P0 or self.session is not s0:
                return False, ''
            why = d.problem()
            if why:
                return False, why
            v = d.value()
            b = P0.body(body['id']) if body is not None else None
            if body is not None and (not M.is_local(b) or (b['local']['canvas']['width'], b['local']['canvas']['height']) != tuple(v['canvas'])):
                return False, '这个本地立绘已经变了，请重新打开'
            asset = b['local']['asset'] if b is not None else LPT.new_asset_id()
            frames = []
            for it in v['items']:
                data, why = LPT.padded_png(it['data'], it['head'], v['canvas'], it['off'])
                f, why = self.store.put(asset, data) if data is not None else (None, why)
                if f is None:
                    return False, f'「{it["name"]}」{why}'
                frames.append({'name': it['name'], **f})
            if b is not None:
                old = [dict(x) for x in b['local']['frames']]
                fn = LPT.edit_frames_fn(b['id'], old + frames, {i: i for i in range(len(old))})
                label = f'追加 {len(frames)} 个表情到「{M.trunc(b["label"], 16)}」'
            else:
                nb = LPT.make_body(s0.new_id('lb'), v['label'] or '本地立绘', asset, v['canvas'], frames,
                                  {'height': v['height'], 'bottomY': v['bottomY'], 'depth': LPT.DEF_SRC['depth']})
                fn = LPT.add_body_fn(v['owner'], v['char_name'], nb, s0.new_id, AI.NEW_COLORS)
                label = f'导入本地 PNG「{M.trunc(nb["label"], 16)}」（{len(frames)} 个表情）'
            return self._commit_result(self._project_edit(label, fn))
        return self._dialog_commit(LPD.ImportDialog(self, P0, body, owner or None), apply)

    def _lp_frame(self, asset, canvas, path):
        """替换图：读 PNG，按固定画布底边居中补透明边（放不进＝要另建立绘），放进暂存。返回 (帧字段, 原因)。"""
        data, head, why = LPT.read_png(path)
        if data is None:
            return None, why
        _c, offs, why = LPT.place([{'name': os.path.basename(path), 'w': head['w'], 'h': head['h']}], 'bottom', canvas)
        if why:
            return None, why
        data, why = LPT.padded_png(data, head, canvas, offs[0])
        return self.store.put(asset, data) if data is not None else (None, why)

    def local_exprs(self, bid):
        """本地立绘的表情：改名 / 排序 / 设默认 / 替换 / 删除；全工程引用（含没展开的分支、初始角色、换装）一次改写，一条撤销记录。"""
        if not self.session or not self._draft_ok('编辑表情'):
            return False
        P0, s0 = self.P, self.session
        b = P0.body(bid)
        if not M.is_local(b):
            return False
        cv = (b['local']['canvas']['width'], b['local']['canvas']['height'])
        asset = b['local']['asset']

        def apply(d):
            if self.P is not P0 or self.session is not s0:
                return False, ''
            why = d.problem()
            if why:
                return False, why
            frames, m = d.value()
            why = LPT.remap_problem(P0.data, bid, m)
            if why:
                return False, why
            return self._commit_result(self._project_edit(f'编辑「{M.trunc(b["label"], 16)}」的表情', LPT.edit_frames_fn(bid, frames, m)))
        return self._dialog_commit(LPD.ExprDialog(self, P0, b, LPT.ref_counts(P0.data, bid), lambda p: self._lp_frame(asset, cv, p)), apply)

    def _lp_export(self, kind, pl, sx, sid, retry=False, doc=None):
        """要生成的范围引用了本地 PNG：冻结副本 → 上传 / 准备 → 带临时绑定发送（_lp_ready）。sid＝点击时的场景；
        请求的场景 / 章节 / 标题都按冻结副本，准备期间改工程、删场景、移章、切换选中只影响下一次（重试沿用同一副本与 ID）。"""
        if self.lp_prep.busy():
            self.flash('正在准备本地 PNG 立绘，请稍候。', 'warn', 8000)
            return
        doc = doc if doc is not None else DX.request_doc(self.P, pl, sx)
        bodies = LPX.referenced(doc['project'], pl['sids'])
        q = dict(pl.get('entry') or {})
        if pl.get('enc'):
            q['target_encoding'] = pl['enc']
        self._lp_job = {'kind': kind, 'sid': sid, 'pl': pl, 'sx': sx, 'doc': doc, 'P': self.P, 'retry': retry, 'run': None}
        self.lp_prep.run(bodies, pl['tid'], q, self.store.find)
        self.flash(f'正在上传并准备 {len(bodies)} 套本地 PNG 立绘…')

    def _lp_ready(self, ok, bindings, why):
        job = self._lp_job
        if job is None or job['P'] is not self.P:
            self._lp_job = None
            return
        if not ok:
            self._lp_job = None
            self.flash(f'没有生成：{why}', 'warn', 15000)
            self._refresh_export()
            return
        body, run = DX.build_request(self.P, job['kind'], job['sid'], job['pl'], job['sx'], doc=job['doc'], bindings=bindings)
        if body is None:
            self._lp_job = None
            self.flash(f'没有生成：{run}', 'warn', 12000)
        else:
            job['run'] = run
            if not self.exporter.start(body, run):
                self._lp_job = None
                self.flash('没有发送：上一次生成还在进行或结果待确认。', 'warn', 10000)
        self._refresh_export()

    def _lp_stale_retry(self):
        """绑定失效（服务重启等）：清掉这次会话的上传 / 绑定记录，用同一份冻结副本重新准备并发送一次。"""
        job, run = self._lp_job, self.exporter.cur
        if not job or run is None or run is not job.get('run') or run['phase'] in DX.LIVE:
            return
        self._lp_job = None
        if run['phase'] == 'rejected' and LPX.STALE.fullmatch(run.get('code') or '') and not job['retry'] and job['P'] is self.P:
            self.lp_prep.invalidate()
            self.flash('本地 PNG 的导出绑定已失效，正在重新准备…', 'warn', 8000)
            self._lp_export(job['kind'], job['pl'], job['sx'], job['sid'], retry=True, doc=job['doc'])

    def edit_project(self):
        if not self.session or not self._draft_ok('修改工程设置'):
            return

        def apply(d):
            title, cg_test = d.value()
            if not title:
                return False, '工程标题不能为空'
            return self._commit_result(self._project_edit('修改工程设置', ST.project_set_fn(title, cg_test)))
        self._dialog_commit(ST.ProjectDialog(self, self.P), apply)

    def new_project(self):
        """新建工程：一章一场景；可以沿用当前工程的角色与素材登记。打开后是未保存状态（用「另存为」保存）。"""
        if self.session and not self._draft_ok('新建工程'):
            return False
        made = {}

        def apply(d):
            title, source, inherit = d.value()
            if not self.open_text(M.js_stringify(ST.new_project_doc(self.P, title, source, inherit)), title):
                return False, '新工程没有通过检查，或当前的修改还没处理（见状态栏）'
            made['title'] = title
            return True, ''
        if not self._dialog_commit(ST.NewProjectDialog(self, self.P), apply):
            return False
        self.session._pbase = None         # 还没保存过：在另存为之前一直算未保存
        self.session._touch_all()
        self._update_edit_state()
        self.flash(f'已新建工程「{made["title"]}」（还没保存：用「另存为」保存）。')
        return True

    # ---- 第十四阶段：普通节拍的上移 / 下移 / 删除（规则在 desktop_beat_ops）
    def _beat_menu(self, beat_id):
        if not self.session or not self.scene_id or self.P.beat(self.sc(), beat_id) is None:
            return None
        return BO.menu_info(self.P, self.sc(), self.picks, beat_id, self._caps())

    def _confirm_delete(self, plan):
        """删除前确认（写明会删掉什么）；默认「取消」。非交互时用 beat_delete_confirm，没有＝取消。"""
        if self.beat_delete_confirm is not None:
            return bool(self.beat_delete_confirm(plan))
        if not self.interactive:
            return False
        box, drop = BO.delete_confirm_box(self, plan)
        box.exec()
        ok = box.clickedButton() is drop
        box.deleteLater()
        return ok

    def batch_delete_beats(self, anchor_beat_id=None):
        """原作选段批量删除节拍入口（菜单 / 右键 / 右栏共用）。"""
        return BC.open_batch_delete(self, anchor_beat_id)

    def beat_op(self, op, beat_id):
        """按节拍 ID 做「上移 / 下移 / 删除」（一条撤销记录）。要换选择而右栏有还没应用的修改＝不做（不自动应用、不丢掉）；
        计划时检查一次，写入时（guard）在写入后的场景上再检查一次；拒绝 / 取消＝工程、撤销记录、ID 都不变。"""
        if op == BO.BATCH_DEL_OP:
            if not self.session or not self.scene_id:
                return None
            sc = self.sc()
            if self.P.beat(sc, beat_id) is None:
                self.flash('没有操作：这个节拍已经不存在。', 'warn')
                return None
            if (self.beat_id, self.action_id) != (beat_id, None) and not self._select_for_menu(beat_id, None):
                return None
            return True if self.batch_delete_beats(beat_id) else None
        if not self.session or not self.scene_id or op not in BO.OPS:
            return None
        sc = self.sc()
        if self.P.beat(sc, beat_id) is None:
            self.flash('没有操作：这个节拍已经不存在。', 'warn')
            return None
        if (self.beat_id, self.action_id) != (beat_id, None) and not self._select_for_menu(beat_id, None):
            return None
        if not self._draft_ok(BO.OP_LABEL[op], apply_action=False):
            return None
        sc = self.sc()
        plan = BO.plan(self.P, sc, self.picks, beat_id, op, self._caps())
        if not plan['ok']:
            self.flash(f'没有{BO.OP_LABEL[op]}：{plan["why"]}', 'warn', 15000)
            return None
        if op == 'del' and not self._confirm_delete(plan):
            self.flash('已取消：没有删除节拍（工程没有变化）。')
            return None
        if op == 'del' and plan.get('original_cut'):
            return True if BC.commit_cut(
                self, [beat_id], label=plan['label'], raise_on_error=False, show_warning=True
            ) else None
        self._stop_play()
        guard = BO.make_guard(self.P, dict(self.picks), self._caps())
        before = dict(self.picks)
        gone = self._subtree_choices([self.P.beat(sc, beat_id)]) if op == 'del' else []
        if 'group' in plan:
            ok = BO.commit_group(self.session, self.scene_id, plan, guard)
        elif op == 'del':
            ok = self.session.delete_beat(self.scene_id, beat_id, plan['label'], (beat_id, None), (plan['sel_after'], None), guard=guard)
        else:
            ok = self.session.move_beat(self.scene_id, beat_id, -1 if op == 'up' else 1, plan['label'], (beat_id, None),
                                        expect=plan['expect'], guard=guard)
        if not ok:
            self.flash(f'没有{BO.OP_LABEL[op]}：{self.session.refused or "工程没有变化"}', 'warn', 15000)
            return None
        if op == 'del' and gone:              # 删掉的选项（连同分支）的展开记录去掉；撤销时一起还原
            for cid in gone:
                self.picks.pop(cid, None)
            self._attach_picks(before)
        self._after_edit(plan['sel_after'], None)
        self.flash(f'已{plan["label"]}（Ctrl+Z 撤销）。')
        return True

    def _on_cg_keep_action(self, sid, aid):
        """CG 转场写了两份时「只保留动作里的转场」：这一拍就地改成等待节拍（一条撤销记录）。不能安全改时说明原因、不修改。
        右栏有还没应用的修改时先拦下（不自动应用、不丢掉）。"""
        if not self.session or sid not in self.P.scenes:
            return False
        if self.props.action_pending() or self.props.draft_problem():
            self.flash('右栏有还没应用的修改：请先「应用修改」或「还原」，再处理两份转场（工程没有变化）。', 'warn', 12000)
            return False
        sc = self.P.scenes[sid]
        a, b = self.P.find_action(sc, aid)
        if a is None:
            return False
        plan = TA.keep_action_plan(self.P, sc, self.picks, b, a, self._caps())
        if not plan['ok']:
            self.flash(f'没有修改：{plan["why"]}', 'warn', 15000)
            return False
        self._stop_play()
        changed, why = self.session.edit_beat(sid, b['id'], plan['changes'], (), plan['label'], sel=(b['id'], aid))
        if why or not changed:
            self.flash(f'没有修改：{why or "工程没有变化"}', 'warn')
            return False
        if sid == self.scene_id:
            self._after_edit(b['id'], aid)
        self.flash(f'已{plan["label"]}：节拍 {self.P.beat_label(sc, b["id"])} 改成「等待动作完成」，转场由 CG 动作负责（Ctrl+Z 撤销）。')
        return True

    def _on_text_committed(self, sid, bid, text):
        if not self.session or sid not in self.P.scenes:
            return
        changed, why = self.session.edit_line(sid, bid, text=text, sel=(bid, None))
        if why:
            # 不接受：草稿与修改标记留在输入框（LineTextEdit.commit 返回 False），工程不变
            self.props.reject_draft(why)
            self.flash(f'正文没有记入：{why}。草稿还在输入框里。', 'warn', 15000)
            self._update_edit_state()
            return
        if changed and sid == self.scene_id:
            self._after_edit(self.beat_id, self.action_id, rebuild_props=False)
        elif changed:
            self._update_edit_state()

    def _on_speaker(self, sid, bid, speaker):
        if not self.session or sid not in self.P.scenes:
            return
        b = self.P.beat(self.P.scenes[sid], bid)
        if not self._draft_ok('修改说话人'):
            self.props.revert_speaker(b['speaker'] if b else speaker)
            return
        changed, why = self.session.edit_line(sid, bid, speaker=speaker, sel=(bid, None))
        if why:
            self.flash(f'说话人没有修改：{why}', 'warn')
        elif changed and sid == self.scene_id:
            QTimer.singleShot(0, lambda: self._after_edit(self.beat_id, self.action_id))

    # ---- 动作的编辑与添加（第五阶段起；第七阶段入场 / 退场 / 透明度，第八阶段缩放 / 景深 / 倾斜）
    def _on_action_edit(self, sid, aid, edits):
        """动作面板的「应用修改」：先按现行 Studio 的规则检查；不通过＝草稿与原因留在面板上，工程不变。
        通过后先停下试演（不与试演时钟同时更新），再写入一条撤销记录。"""
        if not self.session or sid not in self.P.scenes:
            return
        sc = self.P.scenes[sid]
        if edits.get('_kind') == 'form':     # 第十九阶段：背景 / CG / 声音 / 持续运动的表单
            plan = XA.plan_form_edit(self.P, sc, self.picks, aid, edits, self._caps())
        elif edits.get('_kind') == 'cg':     # CG：参数与转场一起检查、一起写入（一条撤销记录）
            plan = XA.plan_cg_edit(self.P, sc, self.picks, aid, edits['form'], edits['tx'], self._caps())
        else:
            plan = A.plan_edit(self.P, sc, self.picks, aid, edits, self._caps())
        if not plan['ok']:
            self.props.reject_action(plan['why'], plan['field'])
            self.flash(f'动作没有修改：{plan["why"]}', 'warn', 15000)
            self._update_edit_state()
            return
        if not plan['changes']:
            self.flash('动作参数没有变化（没有记入撤销）。')
            return
        if edits.get('_kind') not in ('form', 'cg'):
            # 旧的几种动作：除了展开的路线，再按所有能走到的分支路线比较（路线超过上限＝不改并写明）
            sc2 = copy.deepcopy(sc)
            XA.apply_changes(self.P.find_action(sc2, aid)[0], plan['changes'])
            why = XA.route_check(self.P, sc, sc2, self.picks, self._caps())
            if why:
                self.props.reject_action(why, plan.get('field') or '')
                self.flash(f'动作没有修改：{why}', 'warn', 15000)
                self._update_edit_state()
                return
        _, b = self.P.find_action(sc, aid)
        self._stop_play()
        changed, why = self.session.edit_action(sid, aid, plan['changes'], plan['label'], sel=(b['id'], aid))
        if why:
            self.props.reject_action(why)
            self.flash(f'动作没有修改：{why}', 'warn', 15000)
            return
        if changed and sid == self.scene_id:
            self._after_edit(b['id'], aid)
            warn = plan.get('warn') or []
            self.flash(f'已{plan["label"]}（Ctrl+Z 撤销）。' + (' 受影响的节拍：' + '；'.join(warn) if warn else ''),
                       'warn' if warn else 'info', 20000 if warn else 9000)

    def _add_items(self, beat_id, row=None):
        if not self.session or not self.scene_id:
            return []
        b = self.P.beat(self.sc(), beat_id)
        return A.add_items(self.P, self.sc(), self.picks, b, self._caps(), row) if b is not None else []

    def add_action(self, beat_id, target, spec):
        """在台词 / 等待节拍里加镜头或角色的动作（默认值同现行 Studio 的 newAction）。会带来检查错误的不加，写明原因。"""
        if not self.session or not self.scene_id:
            return None
        if not self._draft_ok('添加动作'):
            return None
        sc = self.sc()
        b = self.P.beat(sc, beat_id)
        if b is None:
            self.flash('没有添加：这个节拍已经不存在，请重新选择。', 'warn')
            return None
        plan = A.plan_add(self.P, sc, self.picks, b, target, spec, self._caps())
        if plan['ok'] and spec.partition(':')[0] not in XA.EXTRA_TYPES:
            sc2 = copy.deepcopy(sc)          # 旧的几种动作：也按所有能走到的分支路线比较
            self.P.beat(sc2, beat_id)['actions'].append(dict({'id': '__new__'}, **copy.deepcopy(plan['action'])))
            why = XA.route_check(self.P, sc, sc2, self.picks, self._caps())
            if why:
                plan = dict(plan, ok=False, why=why, select=None)
        if not plan['ok']:
            if plan['select']:
                self.select_beat(beat_id, plan['select'])
            self.flash(f'没有添加：{plan["why"]}' + ('；已选中已有的那个。' if plan['select'] else ''), 'warn', 15000)
            return None
        self._stop_play()
        aid = self.session.add_action(self.scene_id, beat_id, plan['action'], plan['label'], (self.beat_id, self.action_id))
        if not aid:
            self.flash('没有添加：工程没有变化。', 'warn')
            return None
        self._after_edit(beat_id, aid)
        warn = plan.get('warn') or []
        self.flash(f'已{plan["label"]}（节拍 {self.P.beat_label(sc, beat_id)}；Ctrl+Z 撤销）。可以在右侧修改参数。'
                   + (' 受影响的节拍：' + '；'.join(warn) if warn else ''), 'warn' if warn else 'info', 20000 if warn else 9000)
        return aid

    # ---- 动作的移动 / 复制 / 删除（第六阶段）
    def _op_states(self, aid):
        if not self.session or not self.scene_id:
            return None
        return O.op_states(self.P, self.sc(), self.picks, aid, self._caps())

    def _select_for_menu(self, beat_id, action_id=None):
        """右键菜单与动作操作用的选择（左键单击仍走 select_beat 的原有规则）：
        已经选中＝什么都不做（右栏不重建，草稿留着）；要换选择而右栏有还没应用 / 没记入的修改＝不换，
        不自动应用也不丢掉，只写明先「应用修改」或「还原」。返回是否已选中目标。"""
        if not self.P or not self.scene_id:
            return False
        if self.beat_id == beat_id and self.action_id == action_id:
            return True
        if self.props.action_pending() or self.props.draft_problem():
            self.flash('右栏有还没应用的修改：请先「应用修改」或「还原」，再对别的节拍 / 动作操作（工程没有变化）。', 'warn', 12000)
            self._update_edit_state()
            return False
        self.select_beat(beat_id, action_id)
        return self.beat_id == beat_id and self.action_id == action_id

    def action_op(self, op, aid):
        """按动作 ID 做「移到上一节拍 / 移到下一节拍 / 复制 / 删除」（一条撤销记录）。
        要先换选择时：右栏有还没应用的修改就停下，两边的动作都不改（不先自动应用再操作）。
        同一个动作有还没应用的修改时也先拦下，不自动应用、不丢掉。执行前停下试演。"""
        if not self.session or not self.scene_id or op not in O.OPS:
            return None
        sc = self.sc()
        a, b = self.P.find_action(sc, aid)
        if a is None:
            self.flash('没有操作：这个动作已经不存在。', 'warn')
            return None
        if not A.editable_action(a):
            self.flash(f'没有操作：{O.READONLY_WHY}。', 'warn')
            return None
        if self.action_id != aid and not self._select_for_menu(b['id'], aid):
            return None
        if not self._draft_ok(O.OP_LABEL[op], apply_action=False):
            return None
        plan = O.plan(self.P, sc, self.picks, aid, op, self._caps())
        if plan['ok'] and op in ('prev', 'next') and a['type'] not in XA.EXTRA_TYPES:
            # 旧的几种动作移到前后节拍：也按所有能走到的分支路线比较（新的几种在 desktop_action_ops 里已经这样查）
            why = XA.route_check(self.P, sc, O._candidate(self.P, sc, aid, op, plan['dst']), self.picks, self._caps())
            if why:
                plan = dict(plan, ok=False, why=f'{why}。没有移动')
        if not plan['ok']:
            self.flash(f'没有{O.OP_LABEL[op]}：{plan["why"]}', 'warn', 15000)
            return None
        self._stop_play()
        sel = (b['id'], aid)
        s = self.session
        if op == 'dup':
            res = s.dup_action(self.scene_id, aid, plan['label'], sel)
            after = (b['id'], res)
        elif op == 'del':
            res = s.delete_action(self.scene_id, aid, plan['label'], sel)
            after = (b['id'], None)
        else:
            res = s.move_action(self.scene_id, aid, plan['dst'], plan['label'], sel)
            after = (plan['dst'], aid)
        if not res:
            self.flash(f'没有{O.OP_LABEL[op]}：工程没有变化。', 'warn')
            return None
        self._after_edit(*after)
        lab = self.P.beat_label(self.sc(), after[0])
        msg = {'dup': f'已复制动作（新 ID {res}，在节拍 {lab}）', 'del': f'已删除动作（选中节拍 {lab}）',
               'prev': f'已把动作移到节拍 {lab}', 'next': f'已把动作移到节拍 {lab}'}[op] + '（Ctrl+Z 撤销）。'
        if plan['warn']:
            msg += ' 注意：' + '；'.join(plan['warn'])
        self.flash(msg, 'warn' if plan['warn'] else 'info', 20000 if plan['warn'] else 9000)
        return res

    def _target_geometry(self):
        """第三十四阶段 PNG / 坐标：所选输出目标声明的 camera.viewport / baseline 用于舞台画幅与景深透视（只属于本次会话，
        不写工程）；没有读到＝按工程里的原生画幅或 Studio 编辑空间，不猜 1920×1080 / Z −200。变了才重画静止画面。"""
        if self.P is None:
            return
        ti = LPX.ti_of(self._caps())
        cam = ti.get('camera') if M.is_obj(ti) else None
        ok = M.is_obj(cam) and cam.get('supported') is True
        vp, bl = (cam.get('viewport'), cam.get('baseline')) if ok else (None, None)
        tv = ((vp[0], vp[1], self.tcaps.name or self.tcaps.target or '')
              if isinstance(vp, list) and len(vp) == 2 and all(M.is_int(x) and x > 0 for x in vp) else None)
        tb = tuple(bl) if isinstance(bl, list) and len(bl) == 3 and all(M.is_num(x) for x in bl) and bl[2] < 0 else None
        if (tv, tb) != (getattr(self.P, 'target_vp', None), getattr(self.P, 'target_base', None)):
            self.P.target_vp, self.P.target_base = tv, tb
            if self.scene_id and not self.playback.playing and self.page == PAGE_STAGE:
                self._refresh_stage()

    def _caps(self):
        """给检查与右栏的能力：health 部分（CapabilityProbe）＋ 输出目标的快照（tgt：目标 ID、能力回应、遮罩目录）。"""
        c = dict(self.caps.caps)
        c['tgt'] = dict(self.tcaps.snap(), name=TC.target_name(c.get('gen'), self.tcaps.target))
        return c

    def _default_target(self):
        """还没选输出目标时：取工程的来源（project.source），它在后端登记的可用目标里才选；否则留空由作者选（不固定星空）。"""
        g = self.caps.caps.get('gen') or {}
        if not self.P or self.tcaps.target or not g.get('ok'):
            return
        src = self.P.source
        if any(t == src and ok for t, _n, ok in g.get('targets') or []):
            self.tcaps.choose(src, TC.target_name(g, src))

    def choose_target(self, tid):
        """作者在右栏换了输出目标（只改会话状态，不改工程、不进撤销记录）。"""
        g = self.caps.caps.get('gen') or {}
        if not tid:
            self.tcaps.choose(None)
            return
        if not any(t == tid and ok for t, _n, ok in g.get('targets') or []):
            self.flash('这个输出目标现在不可用，没有切换。', 'warn')
            return
        if self.tcaps.choose(tid, TC.target_name(g, tid)):
            self.flash(f'输出目标改为「{TC.target_name(g, tid)}」，正在读取它的能力（上方「能力读取」可看进度）。')

    def _retry_caps(self):
        """「重新读取能力」：health 与选中的输出目标都重读（只读 GET；正在读时不重复发）。"""
        self.caps.fetch()
        self.tcaps.reload()

    def _refresh_export(self):
        self.export_page.show_state(self.P, self.scene_id, self._caps(), self.exporter)

    def start_export(self, kind):
        """「生成当前场景 / 当前章节」（第二十四阶段，desktop_export）：先记入正在输入的修改，再把此刻的工程冻结成一份请求发出。
        当前工程、保存状态与撤销记录都不变；正在生成 / 结果待确认时不再发送；不能生成时写明原因（不代选编码 / 入口）。"""
        if not self.session or not self.scene_id or kind not in ('scene', 'chapter'):
            return
        if self.P.data.get('originalHcb'):
            self.export_hcb()
            return
        if self.exporter.busy() or self.lp_prep.busy():
            self.flash('上一次生成还在进行（或本地 PNG 还在准备）：先等它结束（或点「确认后端状态」）。', 'warn', 10000)
            return
        if not self._draft_ok('生成测试副本'):
            return
        caps = self._caps()
        pl = DX.plan(self.P, kind, self.scene_id, caps)
        if pl['ok'] and pl.get('lp'):            # 第三十四阶段 PNG：先上传 / 准备本地 PNG，再带临时绑定发送
            self._lp_export(kind, pl, caps['sx'], self.scene_id)
            self._refresh_export()
            return
        body, run = DX.build_request(self.P, kind, self.scene_id, pl, caps['sx']) if pl['ok'] else (None, pl['why'])
        if body is None:
            self.flash(f'没有生成：{run}', 'warn', 12000)
        else:
            self.exporter.start(body, run)
        self._refresh_export()

    def _on_health(self):
        self.blur.reset()           # 第三十四阶段：后端能力变了：模糊配对重新按新能力读（旧回包不采用）
        # 第二十五阶段：health 声明了游戏入口选择约定时，读能力 / 遮罩目录都按这次会话选的那一组
        self.tcaps.set_entry_mode((self.caps.caps.get('sx') or {}).get('entry') == 'ok')
        if (self.caps.caps.get('gen') or {}).get('ok'):
            self._default_target()
        self._on_caps()

    def edit_entry(self):
        """「游戏入口…」（第二十五阶段，desktop_entry_selection）：剧情文件 / 启动程序 / 文字编码，只属于本次会话、按目标区分。
        只接受后端列出的文件名与编码标识；确定后只重读这一款按这一组的能力与遮罩目录（不改工程与来源登记）。"""
        caps = self._caps()
        why, _text = DX.entry_state(caps, self.exporter)
        if why:
            self.flash(f'不能更换游戏入口：{why}', 'warn', 10000)
            return
        sx, t = caps['sx'], caps['tgt']
        tid, entry_ok = t['target'], sx['entry'] == 'ok'
        info = (t.get('ti') or {}).get('info') if (t.get('ti') or {}).get('state') == 'ok' else None
        need = ''
        if M.is_obj(info) and info.get('status') == 'needs_configuration':
            need = f'这款游戏需要先设置：{M.trunc(info["message"], 60)}' if M.is_str(info.get('message')) else '这款游戏需要先设置入口或编码'
        cur = t.get('opts') or {}
        dlg = ES.EntryDialog(self, t.get('name') or tid, cur, t.get('es'), sx['encs'], entry_ok, need)
        try:
            if not self._run_dialog(dlg):
                return
            v = dlg.value()
        finally:
            dlg.deleteLater()
        files, _reg = ES.files_of(t.get('es'))
        for k, x in v.items():                   # 只接受后端给的值（之前选过、列表暂时读不到的保持原样也可以）
            ok = (x in sx['encs']) if k == 'target_encoding' else (entry_ok and (x in files[k] or x == cur.get(k)))
            if not ok:
                self.flash(f'没有更换：{ES.LABEL[k]}「{x}」不在后端给出的列表里。', 'warn', 12000)
                return
        if self.tcaps.set_options(tid, v):
            self.flash('游戏入口已更换（只属于本次会话）：正在按新的一组重新读取这款游戏的能力。')
        self._refresh_export()

    def _on_beat_tx(self, sid, bid, edits):
        """转场节拍 / 等待节拍的「整幕转场」应用修改（第十一阶段）：检查不通过＝草稿与原因留在面板上，工程不变；
        通过后停下试演，写入一条撤销记录（作者明确选的同拍背景直接切换也在同一条里）。"""
        if not self.session or sid not in self.P.scenes:
            return
        sc = self.P.scenes[sid]
        b = self.P.beat(sc, bid)
        if b is None:
            return
        kind = '定时等待' if 'originalWait' in b else '转场'
        plan = SM.plan_beat(self.P, sc, self.picks, b, edits, self._caps())
        if not plan['ok']:
            self.props.reject_action(plan['why'], plan['field'])
            self.flash(f'{kind}没有修改：{plan["why"]}', 'warn', 15000)
            self._update_edit_state()
            return
        if not plan['changes'] and not plan['act_changes']:
            self.flash(f'{kind}没有变化（没有记入撤销）。')
            return
        self._stop_play()
        changed, why = self.session.edit_beat(sid, bid, plan['changes'], plan['act_changes'], plan['label'], sel=(bid, None))
        if why:
            self.props.reject_action(why)
            self.flash(f'{kind}没有修改：{why}', 'warn', 15000)
            return
        if changed and sid == self.scene_id:
            self._after_edit(bid, None)
            self.flash(f'已{plan["label"]}（Ctrl+Z 撤销）。' + ('同拍的背景渐变已按你的选择改成直接切换。' if plan['act_changes'] else ''))

    def _on_caps(self):
        """后端能力读好 / 读不到：镜头面板的倍率范围、移动 / 缩放 / 景深的同拍说明、CG 转场与点头、原作遮罩的能力按新的约定重画
        （不改工程；有还没应用的修改时不重建面板）。测试副本页按新的能力重写能不能生成。"""
        self._view_sig = None
        if self.page == PAGE_EXPORT:
            self._refresh_export()
        self._refresh_pages()
        self._target_geometry()
        if not self.P or not self.scene_id or self.props.action_pending():
            return
        sc = self.sc()
        if not self.action_id:
            b = self.P.beat(sc, self.beat_id) if self.beat_id else None
            if b is not None and b['kind'] in ('wait', 'transition') and self.props.action_editor is not None:
                self.props.show_beat(self.P, sc, b, self.P.timing(sc, self.picks).by_id.get(b['id']), self.picks)
            return
        a, b = self.P.find_action(sc, self.action_id)
        if (a is not None and a.get('type') in ('camera', 'move', 'scale', 'depth', 'nod', 'particle') + M.CG_TX_OPS
                and self.props.action_editor is not None):
            self.props.show_action(self.P, sc, b, a, {'picks': self.picks, 'caps': self._caps(), 'T': None})

    def undo(self):
        if not self._draft_ok('撤销', apply_action=False):
            return
        e = self.session.undo() if self.session else None
        if e is None:
            self.flash('没有可撤销的操作')
            return
        self._after_history(e, e['sel_before'], f'已撤销：{e["label"]}')

    def redo(self):
        if not self._draft_ok('重做', apply_action=False):
            return
        e = self.session.redo() if self.session else None
        if e is None:
            self.flash('没有可重做的操作')
            return
        self._after_history(e, e['sel_after'], f'已重做：{e["label"]}')

    def _after_history(self, e, sel, msg):
        undo = sel is e['sel_before']
        for k, (b0, a0) in (e.get('picks') or {}).items():   # 选项整理 / 删除时一起记下的展开分支（只属于界面）
            v = b0 if undo else a0
            if v is None:
                self.picks.pop(k, None)
            else:
                self.picks[k] = v
        if e.get('project') or 'part' in e:  # 第十九阶段：章节 / 场景 / 工程设置的整份快照（part＝只记几个顶层键的工程修改，同样按工程重画）
            view = e.get('view') or (None, None)
            self._after_structure(view[0] if undo else view[1], sel)     # 第三十阶段：回到记录里的节拍 / 动作（还在才选）
            self.flash(msg)
            return
        sid = e['scene']
        bid, aid = sel if sel else (None, None)
        if bid and not self.P.beat(self.P.scenes[sid], bid):
            bid, aid = None, None
        if sid != self.scene_id:
            self.select_scene(sid, bid, aid)
        self.scene_id = sid
        self._after_edit(bid, aid)
        self.flash(msg)

    def _update_edit_state(self):
        s = self.session
        self.act_undo.setEnabled(bool(s and s.undo_stack))
        self.act_redo.setEnabled(bool(s and s.redo_stack))
        self.act_undo.setText(f'撤销：{s.undo_stack[-1]["label"]}' if s and s.undo_stack else '撤销')
        self.act_redo.setText(f'重做：{s.redo_stack[-1]["label"]}' if s and s.redo_stack else '重做')
        pending = bool(s) and self.props.action_pending()
        draft = self.props.draft_problem() if s else ''
        dirty = bool(s and s.dirty)
        self.setWindowModified(dirty or bool(draft) or pending)
        if self.P:
            self.setWindowTitle(f'{APP_NAME} — {self.P.title} · {self.P.name or "（内存）"}[*]')
        if not s:
            self.st_mode.setText('未打开工程')
            self.st_mode.setStyleSheet('')
        elif dirty or draft or pending:
            ns = len(s.dirty_scenes - {E.PROJECT_KEY})
            parts = ([f'● 未保存（{ns} 个场景' + ('，含章节 / 工程设置' if E.PROJECT_KEY in s.dirty_scenes else '') + '）'] if dirty else []) + (
                ['● 动作修改未应用'] if pending else ['● 台词草稿未记入'] if draft else [])
            self.st_mode.setText(' · '.join(parts))
            self.st_mode.setToolTip(('没有记入 / 应用：' + draft + '\n' if draft else '')
                                    + 'Ctrl+S 保存（第一次是另存为）；文件 → 另存为…（Ctrl+Shift+S）写成新文件；不覆盖打开的原工程文件')
            self.st_mode.setStyleSheet(f'color: {C["warn"]}; font-weight: 600;')
        else:
            self.st_mode.setText('没有未保存的修改' + (f' · 已保存到 {os.path.basename(s.saved_path)}' if s.saved_path else ''))
            self.st_mode.setToolTip(f'Ctrl+S 直接写回 {s.saved_path}' if self._quick_path() else '')
            self.st_mode.setStyleSheet('')
        self._refresh_pages()

    # ---- 未保存的修改与另存为
    def _confirm_unsaved(self, what, *, exiting=False):
        """先处理草稿，再确认退出或处理未保存修改。取消、保存失败都留在当前工程。"""
        if not self._draft_ok(what):
            return False
        dirty = bool(self.session and self.session.dirty)
        if exiting and self.interactive:
            if self.exit_confirm.isChecked():
                menu = EXIT.load_menu()
                if menu:
                    # 对话框留给 closeEvent：选「是」等确认音放完再关，选「否」等取消音放完再删除
                    self._exit_dialog = EXIT.ExitDialog(self, menu, self.exit_confirm, self.audio.enabled)
                    if not self._exit_dialog.exec():
                        return False
                    if not dirty:
                        return True
            elif not dirty:
                return True
            box = QMessageBox(QMessageBox.Icon.Question, '退出 Studio',
                              '工程还有未保存的修改，要保存后退出吗？' if dirty else '确定要退出 Studio 吗？',
                              QMessageBox.StandardButton.NoButton, self)
            save = box.addButton('保存并退出', QMessageBox.ButtonRole.AcceptRole) if dirty else None
            leave = box.addButton('放弃修改并退出' if dirty else '退出',
                                  QMessageBox.ButtonRole.DestructiveRole if dirty else QMessageBox.ButtonRole.AcceptRole)
            stay = box.addButton('继续编辑', QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(stay)
            box.setEscapeButton(stay)
            box.exec()
            clicked = box.clickedButton()
            if save is not None and clicked is save:
                return self._save_shortcut()
            return clicked is leave
        if not dirty:
            return True
        n = max(1, len(self.session.dirty_scenes - {E.PROJECT_KEY}))
        if self.interactive:
            box = QMessageBox(QMessageBox.Icon.Warning, '有未保存的修改',
                              f'{n} 个场景有还没另存的修改。{what}之前要怎么处理？\n'
                              '（另存为新文件；不覆盖打开的原工程文件。）', QMessageBox.StandardButton.NoButton, self)
            b_save = box.addButton('另存为…', QMessageBox.ButtonRole.AcceptRole)
            b_drop = box.addButton('放弃这些修改', QMessageBox.ButtonRole.DestructiveRole)
            box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(b_save)
            box.exec()
            choice = 'save' if box.clickedButton() is b_save else 'discard' if box.clickedButton() is b_drop else 'cancel'
        else:
            choice = self.unsaved_policy
            self.reports.append(('有未保存的修改', [f'{what}：{n} 个场景有修改', f'处理：{choice}'], 'warn'))
        if choice == 'save':
            return self.save_as()
        return choice == 'discard'

    def _is_protected(self, path):
        return any(E.norm_path(path) == E.norm_path(p) for p in self.protected)

    def _ask_save_path(self):
        P = self.P
        start_dir = self._last_dir or (os.path.dirname(P.path) if P.path else os.path.expanduser('~'))
        path, _ = QFileDialog.getSaveFileName(self, '另存为新文件（不覆盖打开的原工程文件）', os.path.join(start_dir, E.suggest_name(P)),
                                              'FVP 剧本工坊工程 (*.json)', options=QFileDialog.Option.DontConfirmOverwrite)
        return path

    @staticmethod
    def _file_sig(path):
        """文件状态（只用 os.stat：卷 / 文件号、大小、修改时间、ctime，不读文件内容）；读不到＝None。
        本程序之外改写、替换或移走一般都会让它变化；刻意还原时间戳的改写不在防护范围内。"""
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            return None
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    def _quick_path(self):
        """Ctrl+S 可以直接写回的文件：只限这次编辑自己成功另存过、记下了文件状态、且不是打开过的原工程文件。没有＝''。"""
        q = self._quick
        if not q or q[0] is not self.session or q[2] is None or self._is_protected(q[1]):
            return ''
        return q[1]

    def _save_shortcut(self):
        """Ctrl+S：第一次＝另存为；这次编辑自己另存过之后直接写回那个文件（不弹对话框）。
        那个文件在本程序之外被改动 / 移走时不覆盖，改走另存为。"""
        path = self._quick_path()
        if not path:
            self.flash('第一次保存：请选择新的文件名另存（之后 Ctrl+S 直接写回这个文件）。')
            return self.save_as()
        if self._file_sig(path) != self._quick[2]:
            self._quick = None
            msg = f'「{os.path.basename(path)}」在本程序之外被改动或移走了：为了不覆盖，请重新选择保存位置。'
            self.report('没有直接保存', [msg, path], 'warn')
            self.flash(msg, 'warn', 12000)
            return self.save_as()
        return self.save_as(path, direct=True)

    def save_as(self, path=None, direct=False, *, writer=E.write_atomic):
        """另存为新文件。只有选了（或检查脚本明确给出）保存位置才写；失败或取消时未保存的修改保留。
        输入框里有被拒绝的草稿时先拦下：不会把草稿排除在外却显示「已保存」。
        direct＝Ctrl+S 写回这次编辑自己另存过的文件（_save_shortcut 已核对过文件状态），不再问覆盖。"""
        if not self._draft_ok('另存'):
            return False
        if not self.session:
            return False
        while True:
            if path is None:
                path = self._ask_save_path() if self.interactive else (self.save_path_provider() if self.save_path_provider else '')
            if not path:
                self.flash('已取消另存：没有写入任何文件，修改仍在。', 'warn', 12000)
                return False
            if not os.path.splitext(path)[1]:
                path += '.json'
            if self._is_protected(path):
                msg = '这是本次打开的原工程文件：这一阶段不覆盖原文件，请换一个文件名另存。'
                self.report('没有另存', [msg, path], 'warn')
                self.flash(msg, 'warn', 12000)
                if self.interactive:
                    path = None
                    continue
                return False
            allow = False
            if direct:
                allow = True
            elif os.path.exists(path):
                if self.interactive:
                    allow = QMessageBox.question(self, '覆盖已有文件？', f'「{os.path.basename(path)}」已经存在。\n要用当前工程覆盖它吗？',
                                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                                 QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
                else:
                    allow = bool(self.confirm_overwrite)
                if not allow:
                    if self.interactive:
                        path = None
                        continue
                    self.flash('没有覆盖已有文件：没有写入，修改仍在。', 'warn', 12000)
                    return False
            # 第三十四阶段 PNG：先把当前工程与撤销 / 重做记录用到的本地 PNG 放到新工程目录（不覆盖、不删），成功才写 JSON
            cur = LPT.refs_of([self.P.data])
            refs = {**LPT.refs_of(LPT.history_datas(self.session)), **cur}
            bad, copied = self.store.ensure(os.path.dirname(os.path.abspath(path)), refs) if refs else ([], 0)
            # 冲突 / 写入失败（当前用到的）＝不写 JSON；哪里都找不到的文件（打开时就缺）不拦保存，照实写明
            now = [t for k, kind, t in bad if k in cur and kind != 'missing']
            if now:
                self.report('没有另存', ['当前用到的本地 PNG 没有放好，工程文件没有写入：'] + now[:8] + ['', '未保存的修改仍在。'], 'warn')
                self.flash(f'没有另存：本地 PNG {M.trunc(now[0], 60)}', 'warn', 15000)
                return False
            ok, msg, state = E.save_as(self.session, path, protected=self.protected, allow_overwrite=allow, writer=writer)
            if not ok:
                self.report('没有另存', [msg, '', '未保存的修改仍在。'], 'warn')
                self.flash(f'{msg.splitlines()[0]}　未保存的修改仍在。', 'warn', 15000)
                return False
            # 正常成功只报「已保存 / 已另存：文件名」（实际路径在工具提示）；真有缺少的本地 PNG 才追加并弹警告
            head = '已保存' if direct else '已另存'
            extra = []
            if refs:
                self.store.add_root(os.path.dirname(os.path.abspath(path)))
                miss = [t for k, kind, t in bad if k in cur and kind == 'missing']
                if miss:
                    extra.append(f'当前缺少 {len(miss)} 个本地 PNG（{M.trunc(miss[0], 40)}）')
                if len(bad) > len(miss):
                    extra.append(f'撤销记录里 {len(bad) - len(miss)} 个本地 PNG 没有放好')
                if bad:
                    self.report(f'{head}（本地 PNG 有缺少的文件）', [t for _k, _kind, t in bad][:10], 'warn')
            self._last_dir = os.path.dirname(os.path.abspath(path))
            # 写完读不到文件状态＝不给 Ctrl+S 直接写回的资格（下次照常另存），不拿两个 None 当作「没被改动」
            sig = self._file_sig(self.session.saved_path)
            self._quick = (self.session, self.session.saved_path, sig) if sig is not None else None
            self.act_reload.setEnabled(True)
            self._update_edit_state()
            where = os.path.abspath(self.session.saved_path or path)
            text = f'{head}：{os.path.basename(where)}'
            if extra:
                self.flash(f'{text}　{"；".join(extra)}。', 'warn', 15000, tip=where)
            else:
                self.flash(text, 'info', 12000, tip=where)
            return True

    def _stage_hold(self):
        """关闭窗口时本地 PNG 暂存目录要保留的原因（'' ＝ 没有，再由 store.close 核实是否都已存进工程目录）。"""
        why = []
        if self.session is not None and self.session.dirty:
            why.append('还有未保存的修改')
        if self.exporter.busy():
            why.append('测试副本还在生成')
        if self.lp_prep.busy() or self._lp_job is not None:
            why.append('本地 PNG 的上传 / 准备还没结束')
        if any(j.get('local') for j in self.assets._running.values()):
            why.append('本地 PNG 还在读取')
        return '、'.join(why)

    def closeEvent(self, e):
        if getattr(self, '_close_ready', False):     # 渐隐结束后的那次关闭
            e.accept()
            return
        if getattr(self, '_close_fade', None) is not None or getattr(self, '_asking_exit', False):
            e.ignore()                                # 确认中或渐隐中：重复的关闭 / Ctrl+Q 不再弹第二个窗口
            return
        if self.playback.playing:
            self.playback.pause('关闭窗口前已暂停试演')
        self._exit_dialog = None
        self._asking_exit = True
        try:
            ok = self._confirm_unsaved('关闭窗口', exiting=True)
        finally:
            self._asking_exit = False
        dialog, self._exit_dialog = self._exit_dialog, None
        if not ok and dialog is not None:
            dialog.dispose_later()                    # 选「否」或之后取消保存：等按键音放完再删除
        if ok:
            # 本地 PNG 暂存目录的保留原因：先在任何取消 / 关闭之前记下（不先取消再说没有任务）
            hold = self._stage_hold()
            # 停止计时器；之后到达的图像回应不再重画已关闭的画面
            self.playback.shutdown()
            self.stage.view.detach()
            self.read_status.stop()
            self.caps.shutdown()
            self.tcaps.shutdown()
            self.preview.close()    # 试听停下，删除试听的临时目录
            self.audio.close()      # 试演声音停下，删除试演声音的临时目录
            self.movie.close()      # 舞台上的影片停下并释放读取
            self.blur.close()       # 模糊配对的读取作废
            self.lp_prep.cancel()   # 本地 PNG 的上传 / 准备不再采用
            self.lp_client.close()
            self.assets.close()     # 本地 PNG 的读取线程不再接新任务
            self.exporter.shutdown()  # 不再读测试副本的进度（后端的生成照常，不声称已取消）
            # 最后才处理暂存目录：有保留原因或未能核实都保留，路径留在回执里
            self.stage_receipt = self.store.close(hold)
            if self.interactive:
                # 保存或放弃修改后才渐隐。原作确认音由对话框保留到播放完毕。
                self._close_fade = EXIT.CloseFade(self, dialog, self._finish_close)
                e.ignore()
            else:
                e.accept()                            # 非交互窗口直接关闭
        else:
            e.ignore()

    def _finish_close(self):
        self._close_ready = True
        self.close()

    # ---- 拖放打开
    def dragEnterEvent(self, e):
        urls = e.mimeData().urls() if e.mimeData().hasUrls() else []
        if urls and urls[0].isLocalFile():
            e.acceptProposedAction()

    def dropEvent(self, e):
        urls = e.mimeData().urls()
        if urls and urls[0].isLocalFile():
            self.open_path(urls[0].toLocalFile())

    # ---- 帮助
    def show_help(self):
        path = os.path.join(HERE, '使用说明.txt')
        try:
            with open(path, 'rb') as f:
                text = f.read().decode('utf-8')
        except (OSError, UnicodeDecodeError):
            text = '找不到或读不了「使用说明.txt」。'
        if not self.interactive:
            self.reports.append(('使用说明', [text], 'info'))
            return
        # 只读、可滚动、可选中复制的文本窗；大小跟着屏幕的可用区域，不用很长的消息框
        dlg = QDialog(self)
        dlg.setWindowTitle('使用说明')
        view = QPlainTextEdit(dlg)
        view.setReadOnly(True)
        view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        view.setPlainText(text)
        close = QPushButton('关闭', dlg)
        close.clicked.connect(dlg.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        lay = QVBoxLayout(dlg)
        lay.addWidget(view, 1)
        lay.addLayout(row)
        scr = self.screen()
        geo = scr.availableGeometry() if scr is not None else None
        w, h = 820, 720
        if geo is not None:
            w, h = min(w, int(geo.width() * 0.9)), min(h, int(geo.height() * 0.85))
        dlg.resize(w, h)
        close.setFocus()
        dlg.exec()

    def show_about(self):
        self.report('关于本候选版', [
            f'{APP_NAME} · 台词、镜头与角色动作编辑 · 跨场景试演', '',
            f'打开现行 Studio 的工程文件（{M.PROJECT_SCHEMA}），载入与保存前检查与现行 Studio 相同。',
            EDIT_SCOPE,
            '舞台：节拍结束时的静态预览，试演为二维近似（含背景模糊、持续运动、引言逐字与镜头）。原作图像从本机后端读取，'
            '本地 PNG 立绘离线读取；声音只在「播放」或「试听」时放。都是预览，不是游戏画面。',
            '测试副本只生成新的测试文件夹（不改原作、不启动游戏）。'])


def main(argv=None):
    ap = argparse.ArgumentParser(description=f'{APP_NAME}（台词、镜头与角色动作编辑 · 跨场景试演 · 另存为新文件）')
    ap.add_argument('--project', help='启动时打开的工程 JSON（不会被覆盖）')
    ap.add_argument('--no-agent', action='store_true', help='本次窗口不接受本机 Agent 命令')
    ap.add_argument('--assets-port', type=int, default=None,
                    help='本机只读图像后端的端口（只连 127.0.0.1）。写了就用它；不写时先找本机启动器'
                         f'正在运行的那一个，找不到用 {DEFAULT_ASSETS_PORT}')
    ap.add_argument('path', nargs='?', help='同 --project（可以把工程文件拖到启动 BAT 上）')
    args, qt_args = ap.parse_known_args(sys.argv[1:] if argv is None else argv)
    if args.assets_port is not None and not valid_port(args.assets_port):
        ap.error('--assets-port 必须是 1024～65535 的整数')
    port, port_src = DL.resolve_port(args.assets_port, fallback=DEFAULT_ASSETS_PORT)   # 只在启动时找一次
    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName(APP_NAME)
    load_offscreen_fonts()
    apply_theme(app)
    w = MainWindow(assets_port=port, port_source=port_src)
    if not args.no_agent:
        from desktop_agent import DesktopAgent
        try:
            w.agent = DesktopAgent(w)
        except OSError as exc:
            w.flash(f'Agent 接口未启动：{exc}', 'warn', 15000)
    geo = app.primaryScreen().availableGeometry() if app.primaryScreen() else None
    if geo is not None and (geo.width() < 1600 or geo.height() < 1000):
        w.resize(min(1600, geo.width()), min(1000, geo.height()))
        w.showMaximized()
    else:
        w.resize(1600, 1000)
        w.show()
    path = args.project or args.path
    if path:
        QTimer.singleShot(0, lambda: w.open_path(path))
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())

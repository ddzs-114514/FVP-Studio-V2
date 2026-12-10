# -*- coding: utf-8 -*-
"""原作选段逐个及批量删除节拍：校验、批量对话框与共享提交（菜单、按钮与 Agent 共用）。"""
from __future__ import annotations

import copy

from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

import desktop_model as M
from desktop_hcb_ui import HCB_QSS, HcbButton, HcbCombo, alert
from desktop_theme import (BADGE_KIND_ROLE, BADGE_ROLE, CrystalItemDelegate,
                           make_label)

ID_ROLE = Qt.ItemDataRole.UserRole


# ---------------------------------------------------------------- 节拍判定（纯内存，不读源文件）
def is_supported(project) -> bool:
    if not M.is_obj(project) or not project.get('originalHcb'):
        return False
    import desktop_cut_scene
    return bool(desktop_cut_scene.supported(project))


def is_bridge_beat(b) -> bool:
    if not M.is_obj(b) or 'originalJoin' not in b:
        return False
    v = b.get('originalJoin')
    return v is not None and v is not False and v != ''


def is_prelude_beat(b) -> bool:
    return M.is_obj(b) and bool(b.get('originalPrelude'))


def has_original_line(b) -> bool:
    return M.is_obj(b) and type(b.get('originalLine')) is int and b['originalLine'] > 0


def is_original_line(b) -> bool:
    return (M.is_obj(b)
            and b.get('kind') == 'line'
            and has_original_line(b)
            and not is_prelude_beat(b)
            and not is_bridge_beat(b))


def group_start(beats, i):
    """只取紧邻这次出场的过场，同一句的其他副本不在内。"""
    n = beats[i]['originalLine']
    while i and is_prelude_beat(beats[i - 1]) and beats[i - 1].get('originalLine') == n:
        i -= 1
    return i


def original_tag(b):
    """原作节拍的统一称呼（时间轴抬头与属性面板共用）：(短标, 类型, 原句号或 None, 未还原演出数)；非原作拍返回 None。"""
    bridge = is_bridge_beat(b)
    if not bridge and not has_original_line(b):
        return None
    num = b['originalLine'] if has_original_line(b) else None
    if bridge:
        short, kind = '衔接', '自动衔接拍'
    elif is_prelude_beat(b):
        short, kind = f'原 {num} 过场', '附属过场'
    elif b.get('skippedDialogue'):
        short, kind = f'原 {num}', '对白已跳过'
    elif b.get('kind') == 'line':
        short, kind = f'原 {num}', '原作台词'
    else:
        short, kind = f'原 {num}', '原作演出'
    unmapped = b.get('originalUnmapped')
    return short, kind, num, len(unmapped) if isinstance(unmapped, (list, tuple, set)) else 0


def beat_cut_why(b) -> str:
    if not M.is_obj(b):
        return '找不到这个节拍'
    if is_bridge_beat(b):
        return '衔接拍随删减自动更新'
    if is_prelude_beat(b):
        return '过场随所属台词删除'
    if b.get('kind') != 'line' or not has_original_line(b):
        return '仅限原作台词'
    return ''


def original_line_beats(sc) -> list[dict]:
    if not M.is_obj(sc):
        return []
    return [b for b in (sc.get('beats') or ()) if is_original_line(b)]


def _one_line(text: str) -> str:
    return ' '.join(str(text or '').splitlines()).strip()


def copy_marks(sc) -> dict:
    """同一原句有多份（整拍复制）时的序号：{节拍 ID: (第几份, 共几份)}，按场景顺序；只有一份的不在内。"""
    seen: dict = {}
    for b in original_line_beats(sc):
        seen.setdefault(b['originalLine'], []).append(b['id'])
    return {bid: (k + 1, len(ids)) for ids in seen.values() if len(ids) > 1 for k, bid in enumerate(ids)}


def line_ref(b: dict, marks: dict | None = None) -> str:
    """「第 12 句」；同句多份时带份号「第 12 句 #2」。"""
    m = (marks or {}).get(b['id'])
    return f'第 {b["originalLine"]} 句 #{m[0]}' if m else f'第 {b["originalLine"]} 句'


def format_line_item(P, b: dict, limit: int = 34, marks: dict | None = None) -> str:
    ref = line_ref(b, marks)
    sp = P.line_speaker(b)
    txt = M.trunc(_one_line(b.get('text') or ''), limit)
    return f'{ref}  {sp}：{txt}' if txt else f'{ref}  {sp}'


def format_line_tooltip(P, b: dict, marks: dict | None = None) -> str:
    m = (marks or {}).get(b['id'])
    head = f'{line_ref(b, marks)}（{b["id"]}）' + (f'\n同句共 {m[1]} 份，这是第 {m[0]} 份' if m else '')
    sp = P.line_speaker(b)
    txt = str(b.get('text') or '').strip()
    return f'{head}\n{sp}：{txt}' if txt else f'{head}\n{sp}'


def delete_summary(P, sc, beat_id: str) -> dict:
    """原作单删计划（仅做内存校验，不重读源文件，也不沿用旧演员状态校验提前拦截）。"""
    b = P.beat(sc, beat_id)
    why = beat_cut_why(b)
    if why:
        return {'ok': False, 'why': why, 'label': '', 'expect': None, 'sel_after': None,
                'summary': '', 'original_cut': True}
    ref = line_ref(b, copy_marks(sc))      # 同句多份时标出是哪一份；确认里不写说话人
    line = _one_line(b.get('text') or '')
    txt = M.trunc(line, 24)
    i = P.beat_home(sc, beat_id)['i']
    preludes = i - group_start(sc['beats'], i)
    title = f'删除{ref}'
    note = (('仅删这一份，' if '#' in ref else '')
            + (f'连同 {preludes} 拍过场，' if preludes else '') + '自动衔接，可撤销。')
    return {
        'ok': True,
        'why': '',
        'label': f'删除原作节拍（{ref}）',
        'expect': None,
        'sel_after': None,
        'summary': f'{title}「{txt}」\n{note}',
        'original_cut': True,
        # 仅供确认框分行显示（不参与校验与提交）
        'confirm_title': title,
        'confirm_line': txt,
        'confirm_note': note,
        'confirm_tip': line,
    }


# ---------------------------------------------------------------- 共享提交（菜单 / 按钮 / Agent）
def _cut_label(sc: dict, ids: list[str]) -> str:
    deleted = set(ids)
    lines = original_line_beats(sc)
    picked = [(idx, b['originalLine']) for idx, b in enumerate(lines) if b['id'] in deleted]
    if len(ids) == 1 and picked:
        return f'删除原作节拍（第 {picked[0][1]} 句）'
    if picked:
        idxs = [i for i, _ in picked]
        nums = [n for _, n in picked]
        if idxs[-1] - idxs[0] + 1 == len(idxs):
            return f'批量删除原作节拍（第 {nums[0]}～{nums[-1]} 句，共 {len(ids)} 句）'
        return f'批量删除原作节拍（共 {len(ids)} 句）'
    return '删除原作节拍'


def _pick_selection_after(P, old_sc: dict, new_sc: dict, ids: list[str],
                          cur_beat_id, cur_action_id) -> tuple[str | None, str | None]:
    deleted = set(ids)
    if cur_beat_id and cur_beat_id not in deleted:
        kept = P.beat(new_sc, cur_beat_id)
        if kept is not None:
            if cur_action_id:
                act, owner = P.find_action(new_sc, cur_action_id)
                if act is not None and owner['id'] == cur_beat_id:
                    return cur_beat_id, cur_action_id
            return cur_beat_id, None

    old_beats = [b for b in (old_sc.get('beats') or ()) if M.is_obj(b) and b.get('id')]
    new_beats = [b for b in (new_sc.get('beats') or ()) if M.is_obj(b) and b.get('id')]
    new_map = {b['id']: b for b in new_beats}
    hit = [i for i, b in enumerate(old_beats) if b['id'] in deleted]
    if hit:
        first_i, last_i = hit[0], hit[-1]
        after = [new_map[b['id']] for b in old_beats[last_i + 1:] if b['id'] in new_map]
        before = [new_map[b['id']] for b in reversed(old_beats[:first_i]) if b['id'] in new_map]
        for pool in (after, before):
            for b in pool:
                if is_original_line(b):
                    return b['id'], None
        for pool in (after, before):
            if pool:
                return pool[0]['id'], None
    for b in new_beats:
        if is_original_line(b):
            return b['id'], None
    return (new_beats[0]['id'], None) if new_beats else (None, None)


def _fail(window, msg: str, *, raise_on_error: bool, show_warning: bool) -> bool:
    if window is not None and getattr(window, 'session', None) is not None:
        window.session.refused = msg
    if window is not None and hasattr(window, 'flash'):
        window.flash(f'没有删除节拍：{msg}', 'warn', 15000)
    if raise_on_error:
        raise ValueError(msg)
    if show_warning and window is not None and getattr(window, 'interactive', False):
        alert(window, '删除节拍', msg, kind='warn')
    return False


def _validate_ids(P, sc: dict, ids) -> list[str]:
    if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and bool(x.strip()) for x in ids):
        raise ValueError('ids 必须是非空节拍 ID 字符串列表')
    if len(set(ids)) != len(ids):
        raise ValueError('ids 包含重复的节拍 ID')
    by_id = {b['id']: b for b in sc['beats']}
    for bid in ids:
        b = by_id.get(bid)
        if b is None:
            raise ValueError(f'节拍不存在：{bid}')
        why = beat_cut_why(b)
        if why:
            raise ValueError(f'节拍 {P.beat_label(sc, bid)}（{bid}）无法删除：{why}')
    return list(ids)


def commit_cut(window, ids, *, label: str | None = None,
               raise_on_error: bool | None = None, show_warning: bool = False) -> bool:
    """删除一个或多个原作台词节拍并提交为单条撤销记录（菜单、按钮与 Agent 共用）。"""
    if raise_on_error is None:
        raise_on_error = bool(window is None or not getattr(window, 'interactive', True))
    if window is None or not getattr(window, 'P', None) or not getattr(window, 'session', None):
        return _fail(window, '窗口尚未打开工程', raise_on_error=raise_on_error, show_warning=show_warning)
    window.session.refused = ''
    sid = window.scene_id
    if not sid or sid not in window.P.scenes:
        return _fail(window, '当前没有选中的场景', raise_on_error=raise_on_error, show_warning=show_warning)
    if not is_supported(window.P.data):
        return _fail(window, '当前工程不支持原作节拍删除', raise_on_error=raise_on_error, show_warning=show_warning)

    sc = window.P.scenes[sid]
    try:
        id_list = _validate_ids(window.P, sc, ids)
    except ValueError as exc:
        return _fail(window, str(exc), raise_on_error=raise_on_error, show_warning=show_warning)

    op_label = label or _cut_label(sc, id_list)
    if not window._draft_ok(op_label, apply_action=False):
        msg = window.st_msg.text() if hasattr(window, 'st_msg') and window.st_msg.text() else '请先处理未提交的草稿'
        window.session.refused = msg
        if raise_on_error:
            raise ValueError(msg)
        return False

    # 草稿刷入可能触发状态更新，重新取当前场景与快照
    P0, s0, rev0 = window.P, window.session, window.session.revision
    sc = P0.scenes[sid]
    try:
        id_list = _validate_ids(P0, sc, id_list)
    except ValueError as exc:
        return _fail(window, str(exc), raise_on_error=raise_on_error, show_warning=show_warning)

    window._stop_play()
    snapshot = P0.data

    import desktop_cut_scene

    from desktop_original import _run
    new_scene = _run(window, '正在删除节拍并衔接前后剧情…',
                     lambda: desktop_cut_scene.cut_scene(snapshot, sid, id_list))
    if new_scene is None:
        return False

    if window.P is not P0 or window.session is not s0 or window.scene_id != sid or window.session.revision != rev0:
        return _fail(window, '工程或场景状态已变化，请重试', raise_on_error=raise_on_error, show_warning=show_warning)
    if not isinstance(new_scene, dict) or new_scene.get('id') != sid:
        return _fail(window, '删除原作节拍返回的场景无效', raise_on_error=raise_on_error, show_warning=show_warning)

    live_sc = P0.scenes[sid]
    sel_before = (window.beat_id, window.action_id)
    sel_after = _pick_selection_after(P0, live_sc, new_scene, id_list, window.beat_id, window.action_id)
    before_picks = dict(window.picks)

    def _replace(target_sc):
        target_sc.clear()
        target_sc.update(copy.deepcopy(new_scene))

    ok = s0.commit_checked(op_label, sid, _replace, sel_before, sel_after, guard=None)
    if not ok:
        msg = s0.refused or '场景未发生变化，没有删除节拍'
        return _fail(window, msg, raise_on_error=raise_on_error, show_warning=show_warning)

    if s0._ids is not None:
        s0._ids.update(s0._collect_ids())

    gone = [cid for cid in list(window.picks) if P0.beat(P0.scenes[sid], cid) is None]
    if gone:
        for cid in gone:
            window.picks.pop(cid, None)
        window._attach_picks(before_picks)

    window._after_edit(sel_after[0], sel_after[1])
    window.flash(f'已{op_label}（Ctrl+Z 撤销）。')
    return True


# ---------------------------------------------------------------- 批量删除对话框
class BatchDeleteDialog(QDialog):
    """选择首末原作台词（包含两端），一次删除并自动处理附属过场与衔接。"""

    def __init__(self, parent, P, sc: dict, anchor_beat_id: str | None = None):
        super().__init__(parent)
        self.P = P
        self.sc = sc
        self.beats = original_line_beats(sc)
        self._sync = False

        self.setWindowTitle('批量删除节拍')
        self.setMinimumWidth(460)
        self.resize(540, 460)
        # 与 Studio 其他编辑对话框一致：输入框焦点亮边，列表沿用水晶行选中（上下亮线 + 左白条 + 右菱形）
        self.setStyleSheet(HCB_QSS)
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        self.marks = copy_marks(sc)
        root.addWidget(make_label(
            '拖选或 Shift 连选。过场一起删除，自动衔接，可一次撤销。'
            + ('同句多份以 #序号 区分。' if self.marks else ''),
            'dim', px=11, wrap=True,
        ))

        def _range_row(key: str) -> tuple[QHBoxLayout, QComboBox]:
            row = QHBoxLayout()
            row.setSpacing(8)
            lab = make_label(key, 'key', px=12)
            lab.setMinimumWidth(40)
            combo = HcbCombo()
            combo.setMaxVisibleItems(16)
            # 长句不撑宽窗口：按最小内容长度计宽，文字由组合框自身省略，完整原文见悬停提示
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(18)
            combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            row.addWidget(lab)
            row.addWidget(combo, 1)
            return row, combo

        start_row, self.start_combo = _range_row('起始')
        end_row, self.end_combo = _range_row('结束')
        root.addLayout(start_row)
        root.addLayout(end_row)

        self.list_widget = QListWidget()
        self.list_widget.setItemDelegate(CrystalItemDelegate(self.list_widget))
        self.list_widget.setMouseTracking(True)
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ContiguousSelection)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.list_widget.setUniformItemSizes(True)
        root.addWidget(self.list_widget, 1)

        self.prelude_counts = {b['id']: i - group_start(sc['beats'], i)
                               for i, b in enumerate(sc['beats']) if is_original_line(b)}
        for idx, b in enumerate(self.beats):
            combo_text = format_line_item(P, b, limit=28, marks=self.marks)
            row_text = format_line_item(P, b, limit=60, marks=self.marks)
            tip = format_line_tooltip(P, b, self.marks)
            self.start_combo.addItem(combo_text, idx)
            self.start_combo.setItemData(idx, tip, Qt.ItemDataRole.ToolTipRole)
            self.end_combo.addItem(combo_text, idx)
            self.end_combo.setItemData(idx, tip, Qt.ItemDataRole.ToolTipRole)
            item = QListWidgetItem(row_text)
            item.setData(ID_ROLE, b['id'])
            item.setToolTip(tip)
            preludes = self.prelude_counts[b['id']]
            if preludes:
                # 右侧小标标出会一起删除的附属过场
                item.setData(BADGE_ROLE, f'+{preludes} 过场')
                item.setData(BADGE_KIND_ROLE, 'x')
            self.list_widget.addItem(item)

        self.err_label = make_label('', 'err', px=11, wrap=True)
        self.err_label.setTextFormat(Qt.TextFormat.PlainText)
        self.err_label.hide()
        root.addWidget(self.err_label)

        footer = QHBoxLayout()
        footer.setSpacing(6)
        self.summary_label = make_label('', 'key', px=12)
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        footer.addWidget(self.summary_label, 1)
        self.ok_btn = HcbButton('删除所选')
        self.ok_btn.setAutoDefault(False)
        self.ok_btn.setDefault(False)
        self.ok_btn.clicked.connect(self.accept)
        cancel_btn = HcbButton('取消', primary=True)
        cancel_btn.setAutoDefault(True)
        cancel_btn.setDefault(True)
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(self.ok_btn)
        footer.addWidget(cancel_btn)
        root.addLayout(footer)
        # 默认安全取消：「取消」为默认按钮，列表 / 组合框中按 Enter 也只会取消，不会误删
        self._cancel_btn = cancel_btn

        self.start_combo.currentIndexChanged.connect(self._on_start_changed)
        self.end_combo.currentIndexChanged.connect(self._on_end_changed)
        self.list_widget.itemSelectionChanged.connect(self._on_list_selection_changed)

        init_idx = 0
        if isinstance(anchor_beat_id, str):
            for i, b in enumerate(self.beats):
                if b['id'] == anchor_beat_id:
                    init_idx = i
                    break
        if self.beats:
            self._set_range(init_idx, init_idx, scroll_to=init_idx)
            self.list_widget.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.ok_btn.setEnabled(False)

    def show_error(self, message: str):
        text = str(message or '').strip()
        self.err_label.setText(text)
        self.err_label.setVisible(bool(text))

    def _set_range(self, start: int, end: int, scroll_to: int | None = None):
        if not self.beats:
            return
        start = max(0, min(start, len(self.beats) - 1))
        end = max(start, min(end, len(self.beats) - 1))
        self._sync = True
        try:
            self.start_combo.setCurrentIndex(start)
            self.end_combo.setCurrentIndex(end)
            model = self.list_widget.model()
            sel = QItemSelection(model.index(start, 0), model.index(end, 0))
            self.list_widget.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            focus_row = start if scroll_to is None else scroll_to
            self.list_widget.setCurrentRow(focus_row, QItemSelectionModel.SelectionFlag.NoUpdate)
            self.list_widget.scrollToItem(
                self.list_widget.item(focus_row),
                QAbstractItemView.ScrollHint.EnsureVisible,
            )
        finally:
            self._sync = False
        self.show_error('')
        self._update_summary()

    def _on_start_changed(self, idx: int):
        if self._sync or idx < 0:
            return
        end = max(idx, self.end_combo.currentIndex())
        self._set_range(idx, end, scroll_to=idx)

    def _on_end_changed(self, idx: int):
        if self._sync or idx < 0:
            return
        start = min(idx, self.start_combo.currentIndex())
        self._set_range(start, idx, scroll_to=idx)

    def _on_list_selection_changed(self):
        if self._sync:
            return
        rows = sorted({idx.row() for idx in self.list_widget.selectedIndexes()})
        if not rows:
            self.ok_btn.setEnabled(False)
            self.summary_label.setText('未选择台词')
            return
        self._sync = True
        try:
            self.start_combo.setCurrentIndex(rows[0])
            self.end_combo.setCurrentIndex(rows[-1])
        finally:
            self._sync = False
        self.show_error('')
        self._update_summary()

    def selected_range(self) -> tuple[int, int] | None:
        if not self.beats:
            return None
        s, e = self.start_combo.currentIndex(), self.end_combo.currentIndex()
        if s < 0 or e < 0 or s > e or e >= len(self.beats):
            return None
        return s, e

    def selected_ids(self) -> list[str]:
        rng = self.selected_range()
        if rng is None:
            return []
        s, e = rng
        return [b['id'] for b in self.beats[s:e + 1]]

    def _update_summary(self):
        rng = self.selected_range()
        if rng is None:
            self.ok_btn.setEnabled(False)
            self.summary_label.setText('未选择台词')
            return
        s, e = rng
        chosen = self.beats[s:e + 1]
        first_no, last_no = chosen[0]['originalLine'], chosen[-1]['originalLine']
        preludes = sum(self.prelude_counts[b['id']] for b in chosen)
        ends = (chosen[0]['id'], chosen[-1]['id'])
        if len(chosen) == 1:
            span = line_ref(chosen[0], self.marks)
        elif any(x in self.marks for x in ends):    # 端点是多份之一：写全两端，分得清是哪一份
            span = f'{line_ref(chosen[0], self.marks)}～{line_ref(chosen[-1], self.marks)}'
        else:
            span = f'第 {first_no}～{last_no} 句'
        parts = [span, f'删除 {len(chosen)} 句']
        if preludes:
            parts.append(f'含 {preludes} 拍过场')
        parts.append(f'剩余 {len(self.beats) - len(chosen)} 句')
        self.summary_label.setText(' · '.join(parts))
        self.ok_btn.setEnabled(True)


def open_batch_delete(window, anchor_beat_id: str | None = None) -> bool:
    """打开原作选段「批量删除节拍…」对话框并通过共享提交写入。"""
    if window is None or not getattr(window, 'P', None) or not getattr(window, 'session', None):
        return False
    if not window.scene_id or window.scene_id not in window.P.scenes:
        return False
    if not is_supported(window.P.data):
        window.flash('当前工程不支持批量删除原作节拍。', 'warn', 6000)
        return False
    if not window._draft_ok('批量删除节拍', apply_action=False):
        return False
    sc = window.P.scenes[window.scene_id]
    if not original_line_beats(sc):
        window.flash('当前场景没有可删除的原作台词节拍。', 'info', 6000)
        return False

    anchor = anchor_beat_id if isinstance(anchor_beat_id, str) else window.beat_id
    dlg = BatchDeleteDialog(window, window.P, sc, anchor)

    def _apply(dialog: BatchDeleteDialog):
        ids = dialog.selected_ids()
        if not ids:
            return False, '请先选择要删除的首末台词'
        ok = commit_cut(window, ids, raise_on_error=False, show_warning=False)
        return ok, '' if ok else (window.session.refused or '没有删除节拍')

    return window._dialog_commit(dlg, _apply)

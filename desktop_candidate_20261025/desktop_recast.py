# -*- coding: utf-8 -*-
"""通用原作立绘换人界面与提交接线。"""
from __future__ import annotations

import copy
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QGridLayout,
    QHeaderView,
    QListWidget,
    QListWidgetItem,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import desktop_launcher as launcher
from desktop_hcb_ui import HCB_QSS, HcbButton, HcbCombo, alert, button_row
from desktop_theme import (BADGE_KIND_ROLE, BADGE_ROLE, SUB_ROLE, C, CrystalItemDelegate, PanelHeader, SectionHeader,
                           make_label, qc)

if launcher.ROOT not in sys.path:
    sys.path.append(launcher.ROOT)

ID_ROLE = Qt.ItemDataRole.UserRole


def _recast_module():
    if launcher.ROOT not in sys.path:
        sys.path.append(launcher.ROOT)
    from fvp_studio import original_recast
    return original_recast


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _frame_key(item):
    return f'{int(item[0])}/{int(item[1])}/{int(item[2])}'


def _coerce_triple(value):
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(_is_int(x) for x in value):
        return [int(value[0]), int(value[1]), int(value[2])]
    return None


def _used_items(actor):
    seen = set()
    out = []
    for item in actor.get('used') or ():
        triple = _coerce_triple(item)
        if triple is None:
            continue
        key = _frame_key(triple)
        if key not in seen:
            seen.add(key)
            out.append((key, triple))
    return out


def _actor_label(entry):
    aid = int(entry['id'])
    name = str(entry.get('name') or '').strip()
    return f'{name}（#{aid}）' if name else f'角色 #{aid}'


def _body_label(body):
    pose = int(body['pose'])
    outfit = int(body['outfit'])
    label = str(body.get('label') or '').strip()
    base = f'姿势 {pose} / 服装 {outfit}'
    return f'{base} · {label}' if label else base


def _options_cache_key(window):
    origin = (window.P.data.get('originalHcb') or {}) if window and window.P else {}
    return (
        getattr(window, '_serial', None),
        origin.get('sourceId'),
        origin.get('path'),
        origin.get('first'),
        origin.get('last'),
        origin.get('translation'),
        origin.get('identity'),
    )


def _load_options(window):
    key = _options_cache_key(window)
    cached = getattr(window, '_recast_options_cache', None)
    if cached is not None and cached[0] == key:
        return cached[1]
    recast = _recast_module()
    snapshot = copy.deepcopy(window.P.data)
    if window.interactive:
        from desktop_original import _run
        opts = _run(window, '正在读取原作立绘与替换选项…', lambda: recast.options(snapshot))
    else:
        opts = recast.options(snapshot)
    if isinstance(opts, dict):
        window._recast_options_cache = (key, opts)
    return opts


class _SafeCombo(HcbCombo):
    """不随滚轮误改；按最短内容定宽，长名字在框内省略、悬停看全名，缩放时不把相邻控件挤走。"""

    def __init__(self, parent=None, min_chars=8):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(min_chars)
        self.currentTextChanged.connect(self.setToolTip)
        self._table = parent if isinstance(parent, QTableWidget) else None

    def focusInEvent(self, event):
        # 表格里的下拉框获得焦点时，同时选中所在行，便于看清正在改哪一项
        if self._table is not None:
            idx = self._table.indexAt(self.pos())
            if idx.isValid() and self._table.currentRow() != idx.row():
                self._table.selectRow(idx.row())
        super().focusInEvent(event)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class RecastDialog(QDialog):
    """按整段设置原立绘替换角色、服装与姿势，并逐一调整每个原表情对应的新姿势、服装与表情。"""

    def __init__(self, parent, options, existing_plan=None):
        super().__init__(parent)
        self.options = options
        self.actors = list(options.get('actors') or [])
        self.choices = list(options.get('choices') or [])
        self.actor_by_id = {int(a['id']): a for a in self.actors}
        self.choice_by_id = {int(c['id']): c for c in self.choices}
        self.choice_bodies = {}
        self.body_map = {}
        for choice in self.choices:
            cid = int(choice['id'])
            valid = []
            bmap = {}
            for body in choice.get('bodies') or ():
                frames = [int(f) for f in (body.get('frames') or ()) if _is_int(f)]
                if not frames:
                    continue
                pose, outfit = int(body['pose']), int(body['outfit'])
                rec = {'pose': pose, 'outfit': outfit, 'label': str(body.get('label') or ''), 'frames': frames}
                if (pose, outfit) not in bmap:
                    bmap[(pose, outfit)] = rec
                    valid.append(rec)
            self.choice_bodies[cid] = valid
            self.body_map[cid] = bmap

        self._sync = False
        self._current_old_id = None
        self.plan = self._init_plan(existing_plan)

        self.setWindowTitle('原作立绘换人')
        self.setStyleSheet(HCB_QSS)
        self.resize(940, 580)
        self.setMinimumSize(680, 420)
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 12)
        root.setSpacing(8)

        self.header = PanelHeader('原作立绘换人')
        root.addWidget(self.header)
        hint = make_label('只换立绘，说话人与配音不变', 'dim', px=11)
        hint.setToolTip('支持换人或同角色换装；可在同一窗口逐个设置多名角色，应用后一次写入工程。')
        self.header.add_widget(hint)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        root.addWidget(splitter, 1)

        # ---- 左侧：原立绘角色列表
        left = QWidget()
        left.setMinimumWidth(190)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 2, 0)
        left_lay.setSpacing(4)
        left_lay.addWidget(SectionHeader(f'原立绘角色（{len(self.actors)}）'))
        self.actor_list = QListWidget()
        self.actor_list.setItemDelegate(CrystalItemDelegate(self.actor_list))
        self.actor_list.setMouseTracking(True)
        self.actor_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.actor_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.actor_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        left_lay.addWidget(self.actor_list, 1)
        splitter.addWidget(left)

        # ---- 右侧：整段设置 + 逐表情映射表
        right = QWidget()
        right.setMinimumWidth(420)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(2, 0, 0, 0)
        right_lay.setSpacing(6)

        right_lay.addWidget(SectionHeader('整段替换'))
        self.actor_title = make_label('', 'muted', px=12)
        self.actor_title.setTextFormat(Qt.TextFormat.PlainText)
        self.actor_title.setMinimumWidth(1)
        right_lay.addWidget(self.actor_title)

        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 2)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(6)
        form.addWidget(make_label('新角色', 'key', px=12), 0, 0)
        self.new_actor_combo = _SafeCombo(min_chars=12)
        form.addWidget(self.new_actor_combo, 0, 1, 1, 3)
        self.reset_actor_btn = HcbButton('恢复原样')
        self.reset_actor_btn.setToolTip('这名角色改回原立绘')
        form.addWidget(self.reset_actor_btn, 0, 4)

        form.addWidget(make_label('服装', 'key', px=12), 1, 0)
        self.outfit_combo = _SafeCombo()
        form.addWidget(self.outfit_combo, 1, 1)
        form.addWidget(make_label('姿势', 'key', px=12), 1, 2)
        self.pose_combo = _SafeCombo()
        form.addWidget(self.pose_combo, 1, 3)
        self.suggest_btn = HcbButton('按整段重算')
        self.suggest_btn.setToolTip('按所选新角色、服装与姿势重新生成下方全部表情映射')
        form.addWidget(self.suggest_btn, 1, 4)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        right_lay.addLayout(form)

        right_lay.addWidget(SectionHeader('逐项表情'))
        self.frame_table = QTableWidget(0, 3)
        self.frame_table.setHorizontalHeaderLabels(['原立绘', '新姿势 / 服装', '新表情'])
        self.frame_table.horizontalHeaderItem(0).setToolTip('原姿势 / 服装 / 表情')
        self.frame_table.verticalHeader().setVisible(False)
        self.frame_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.frame_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.frame_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.frame_table.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.frame_table.setAlternatingRowColors(True)
        self.frame_table.setWordWrap(False)
        self.frame_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.frame_table.setMouseTracking(True)
        self.frame_table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.frame_table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.frame_table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setMinimumSectionSize(96)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 190)
        header.resizeSection(2, 128)
        right_lay.addWidget(self.frame_table, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([240, 670])

        self.err_label = make_label('', 'err', px=11, wrap=True, selectable=True)
        self.err_label.setTextFormat(Qt.TextFormat.PlainText)
        self.err_label.hide()
        root.addWidget(self.err_label)

        self.summary_label = make_label('', 'dim', px=11)
        self.summary_label.setMinimumWidth(1)
        self.clear_all_btn = HcbButton('全部恢复原样')
        self.clear_all_btn.setToolTip('清空本窗口里所有角色的替换设置（应用后生效）')
        cancel_btn = HcbButton('取消')
        self.ok_btn = HcbButton('应用', primary=True)
        cancel_btn.clicked.connect(self.reject)
        self.ok_btn.clicked.connect(self.accept)
        footer = button_row(self.summary_label, self.clear_all_btn, cancel_btn, self.ok_btn)
        footer.insertSpacing(2, 10)
        root.addLayout(footer)

        self._actor_items = {}
        self._populate_actor_list()

        self.actor_list.currentRowChanged.connect(self._on_actor_row_changed)
        self.new_actor_combo.activated.connect(self._on_new_actor_activated)
        self.outfit_combo.activated.connect(self._on_outfit_activated)
        self.pose_combo.activated.connect(self._on_pose_activated)
        self.suggest_btn.clicked.connect(self._on_recompute_clicked)
        self.reset_actor_btn.clicked.connect(self._on_reset_actor_clicked)
        self.clear_all_btn.clicked.connect(self._on_clear_all_clicked)

        initial_row = 0
        for idx, actor in enumerate(self.actors):
            if str(int(actor['id'])) in self.plan:
                initial_row = idx
                break
        if self.actors:
            self.actor_list.setCurrentRow(initial_row)
        self._refresh_summary()

    def show_error(self, message):
        text = str(message or '').strip()
        self.err_label.setText(text)
        self.err_label.setVisible(bool(text))

    def _triple_valid(self, choice_id, triple):
        if triple is None:
            return False
        body = self.body_map.get(choice_id, {}).get((triple[0], triple[1]))
        return body is not None and triple[2] in body['frames']

    def _default_triple(self, choice_id):
        bodies = self.choice_bodies.get(choice_id) or ()
        if not bodies:
            return None
        first = bodies[0]
        return [first['pose'], first['outfit'], first['frames'][0]]

    def _suggest_entry(self, old_id, new_id, pose=None, outfit=None):
        recast = _recast_module()
        suggested = recast.suggest(self.options, old_id, new_id, pose=pose, outfit=outfit)
        if not isinstance(suggested, dict):
            raise ValueError('推荐映射返回格式无效')
        target_id = int(suggested.get('actor', new_id))
        if target_id not in self.choice_by_id:
            raise ValueError(f'目标角色 #{target_id} 不在可选立绘列表中')
        raw_frames = suggested.get('frames') if isinstance(suggested.get('frames'), dict) else {}
        used = _used_items(self.actor_by_id[old_id])
        fallback = self._default_triple(target_id)
        frames = {}
        for key, _orig in used:
            triple = _coerce_triple(raw_frames.get(key))
            if not self._triple_valid(target_id, triple):
                triple = list(fallback) if fallback is not None else None
            if triple is None:
                raise ValueError(f'目标角色 {_actor_label(self.choice_by_id[target_id])} 没有可用立绘姿势或表情')
            frames[key] = triple
        return {'actor': target_id, 'frames': frames}

    def _init_plan(self, existing_plan):
        out = {}
        raw = existing_plan if isinstance(existing_plan, dict) else {}
        for actor in self.actors:
            old_id = int(actor['id'])
            old_key = str(old_id)
            entry = raw.get(old_key)
            if entry is None and old_id in raw:
                entry = raw.get(old_id)
            if not isinstance(entry, dict):
                continue
            new_id = entry.get('actor')
            if not _is_int(new_id) or int(new_id) not in self.choice_by_id:
                continue
            new_id = int(new_id)
            raw_frames = entry.get('frames') if isinstance(entry.get('frames'), dict) else {}
            used = _used_items(actor)
            frames = {}
            missing = []
            for key, _orig in used:
                triple = _coerce_triple(raw_frames.get(key))
                if self._triple_valid(new_id, triple):
                    frames[key] = triple
                else:
                    missing.append(key)
            if missing:
                try:
                    suggested = self._suggest_entry(old_id, new_id)
                except Exception:
                    suggested = None
                if suggested:
                    for key in missing:
                        if key in suggested['frames']:
                            frames[key] = suggested['frames'][key]
                else:
                    fallback = self._default_triple(new_id)
                    if fallback is not None:
                        for key in missing:
                            frames[key] = list(fallback)
            if len(frames) == len(used):
                out[old_key] = {'actor': new_id, 'frames': frames}
        return out

    def _populate_actor_list(self):
        self.actor_list.clear()
        self._actor_items.clear()
        for actor in self.actors:
            old_id = int(actor['id'])
            item = QListWidgetItem(_actor_label(actor))
            item.setData(ID_ROLE, old_id)
            self.actor_list.addItem(item)
            self._actor_items[old_id] = item
            self._refresh_actor_item(old_id)

    def _refresh_actor_item(self, old_id):
        item = self._actor_items.get(old_id)
        if item is None:
            return
        actor = self.actor_by_id[old_id]
        used_count = len(_used_items(actor))
        entry = self.plan.get(str(old_id))
        if entry is None:
            item.setData(BADGE_ROLE, '')
            item.setData(BADGE_KIND_ROLE, '')
            item.setData(SUB_ROLE, f'保持原立绘 · {used_count} 组表情')
            item.setToolTip(f'{_actor_label(actor)}：保持原立绘（{used_count} 组表情）')
            return
        new_id = int(entry['actor'])
        new_choice = self.choice_by_id.get(new_id)
        new_name = _actor_label(new_choice) if new_choice else f'角色 #{new_id}'
        outfits = {v[1] for v in entry['frames'].values()}
        outfit_note = f' · 服装 {next(iter(outfits))}' if len(outfits) == 1 else ''
        if new_id == old_id:
            item.setData(BADGE_ROLE, '换装')
            item.setData(BADGE_KIND_ROLE, 'x')
            item.setData(SUB_ROLE, f'同角色换装{outfit_note} · {used_count} 组表情')
            item.setToolTip(f'{_actor_label(actor)} → 同角色换装{outfit_note}')
        else:
            item.setData(BADGE_ROLE, '换人')
            item.setData(BADGE_KIND_ROLE, '')
            item.setData(SUB_ROLE, f'→ {new_name}{outfit_note}')
            item.setToolTip(f'{_actor_label(actor)} → {new_name}{outfit_note}')

    def _refresh_summary(self):
        total = len(self.actors)
        configured = len(self.plan)
        if configured:
            text = f'已设置 {configured} / {total} 名角色'
            tip = '应用后按以上设置替换立绘；未设置的角色保持原立绘。'
        else:
            text = f'未设置替换 · 共 {total} 名角色'
            tip = '应用后全部角色保持（或恢复为）原立绘。'
        self.summary_label.setText(text)
        self.summary_label.setToolTip(tip)
        self.clear_all_btn.setEnabled(configured > 0)

    def _set_editor_enabled(self, enabled):
        self.outfit_combo.setEnabled(enabled)
        self.pose_combo.setEnabled(enabled)
        self.suggest_btn.setEnabled(enabled)
        self.reset_actor_btn.setEnabled(enabled)
        self.frame_table.setEnabled(enabled)

    def _populate_outfit_pose(self, choice_id, sel_outfit, sel_pose):
        self.outfit_combo.clear()
        self.pose_combo.clear()
        self.outfit_combo.addItem('自动匹配', None)
        self.pose_combo.addItem('自动匹配', None)
        if choice_id is None:
            return
        bodies = self.choice_bodies.get(choice_id) or ()
        outfits = []
        outfit_labels = {}
        for body in bodies:
            o = body['outfit']
            if o not in outfit_labels:
                outfits.append(o)
                outfit_labels[o] = []
            if body['label']:
                outfit_labels[o].append(body['label'])
        for o in outfits:
            labels = outfit_labels[o]
            text = f'服装 {o}' + (f'（{labels[0]}）' if len(labels) == 1 else '')
            self.outfit_combo.addItem(text, o)
            if labels:
                self.outfit_combo.setItemData(self.outfit_combo.count() - 1, ' / '.join(labels[:4]), Qt.ItemDataRole.ToolTipRole)
        oi = self.outfit_combo.findData(sel_outfit) if sel_outfit is not None else 0
        self.outfit_combo.setCurrentIndex(oi if oi >= 0 else 0)
        active_outfit = self.outfit_combo.currentData()
        self._populate_pose_only(choice_id, active_outfit, sel_pose)

    def _populate_pose_only(self, choice_id, active_outfit, sel_pose):
        self.pose_combo.clear()
        self.pose_combo.addItem('自动匹配', None)
        if choice_id is None:
            return
        bodies = self.choice_bodies.get(choice_id) or ()
        poses = []
        pose_labels = {}
        for body in bodies:
            if active_outfit is not None and body['outfit'] != active_outfit:
                continue
            p = body['pose']
            if p not in pose_labels:
                poses.append(p)
                pose_labels[p] = []
            if body['label']:
                pose_labels[p].append(body['label'])
        for p in poses:
            labels = pose_labels[p]
            text = f'姿势 {p}' + (f' · {labels[0]}' if active_outfit is not None and labels else '')
            self.pose_combo.addItem(text, p)
            if labels:
                self.pose_combo.setItemData(self.pose_combo.count() - 1, ' / '.join(labels[:4]), Qt.ItemDataRole.ToolTipRole)
        pi = self.pose_combo.findData(sel_pose) if sel_pose is not None else 0
        self.pose_combo.setCurrentIndex(pi if pi >= 0 else 0)

    def _sync_whole_segment_display(self, entry):
        values = list(entry['frames'].values())
        outfits = {v[1] for v in values}
        poses = {v[0] for v in values}
        sel_outfit = next(iter(outfits)) if len(outfits) == 1 else None
        sel_pose = next(iter(poses)) if len(poses) == 1 else None
        prev = self._sync
        self._sync = True
        try:
            self._populate_outfit_pose(entry['actor'], sel_outfit, sel_pose)
        finally:
            self._sync = prev

    def _populate_frame_table(self, old_id, entry):
        actor = self.actor_by_id[old_id]
        used = _used_items(actor)
        old_bodies = self.body_map.get(old_id, {})
        self.frame_table.setUpdatesEnabled(False)
        try:
            self.frame_table.setRowCount(0)
            self.frame_table.setRowCount(len(used))
            bodies = self.choice_bodies.get(entry['actor'], []) if entry is not None else []
            for row, (frame_key, (op, oo, of)) in enumerate(used):
                self.frame_table.setRowHeight(row, 32)
                orig_text = f'姿势 {op} / 服装 {oo} / 表情 #{of}'
                orig_item = QTableWidgetItem(orig_text)
                orig_body = old_bodies.get((op, oo))
                if orig_body and orig_body['label']:
                    orig_item.setToolTip(f'{orig_body["label"]}（{orig_text}）')
                else:
                    orig_item.setToolTip(orig_text)
                self.frame_table.setItem(row, 0, orig_item)

                if entry is None:
                    dim = qc(C['text_dim'])
                    keep_body = QTableWidgetItem('保持原样')
                    keep_frame = QTableWidgetItem('—')
                    keep_body.setForeground(dim)
                    keep_frame.setForeground(dim)
                    keep_body.setToolTip('先在上方选择新角色')
                    self.frame_table.setItem(row, 1, keep_body)
                    self.frame_table.setItem(row, 2, keep_frame)
                    continue

                np, no, nf = entry['frames'][frame_key]
                body_combo = _SafeCombo(self.frame_table)
                for body in bodies:
                    body_combo.addItem(_body_label(body), (body['pose'], body['outfit']))
                bi = body_combo.findData((np, no))
                body_combo.setCurrentIndex(bi if bi >= 0 else 0)

                frame_combo = _SafeCombo(self.frame_table, min_chars=6)
                sel_body_key = body_combo.currentData()
                sel_body = self.body_map.get(entry['actor'], {}).get(sel_body_key)
                self._fill_frame_combo(frame_combo, sel_body['frames'] if sel_body else (), nf)

                body_combo.activated.connect(
                    lambda _i, fk=frame_key, bc=body_combo, fc=frame_combo: self._on_row_body_activated(fk, bc, fc)
                )
                frame_combo.activated.connect(
                    lambda _i, fk=frame_key, bc=body_combo, fc=frame_combo: self._on_row_frame_activated(fk, bc, fc)
                )
                self.frame_table.setCellWidget(row, 1, body_combo)
                self.frame_table.setCellWidget(row, 2, frame_combo)
        finally:
            self.frame_table.setUpdatesEnabled(True)

    @staticmethod
    def _fill_frame_combo(combo, frames, target_frame):
        combo.clear()
        for fr in frames:
            combo.addItem(f'表情 #{int(fr)}', int(fr))
        idx = combo.findData(int(target_frame)) if _is_int(target_frame) else 0
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def _load_actor_editor(self, old_id):
        actor = self.actor_by_id[old_id]
        used_count = len(_used_items(actor))
        title = f'{_actor_label(actor)} · 本段 {used_count} 组原表情'
        self.actor_title.setText(title)
        self.actor_title.setToolTip(title)
        self._sync = True
        try:
            self.new_actor_combo.clear()
            self.new_actor_combo.addItem('不替换（保持原立绘）', None)
            for choice in self.choices:
                cid = int(choice['id'])
                if not self.choice_bodies.get(cid):
                    continue
                suffix = ' · 同角色换装' if cid == old_id else ''
                self.new_actor_combo.addItem(_actor_label(choice) + suffix, cid)

            entry = self.plan.get(str(old_id))
            if entry is None:
                self.new_actor_combo.setCurrentIndex(0)
                self._populate_outfit_pose(None, None, None)
                self._set_editor_enabled(False)
                self._populate_frame_table(old_id, None)
            else:
                ci = self.new_actor_combo.findData(entry['actor'])
                self.new_actor_combo.setCurrentIndex(ci if ci >= 0 else 0)
                outfits = {v[1] for v in entry['frames'].values()}
                poses = {v[0] for v in entry['frames'].values()}
                sel_outfit = next(iter(outfits)) if len(outfits) == 1 else None
                sel_pose = next(iter(poses)) if len(poses) == 1 else None
                self._populate_outfit_pose(entry['actor'], sel_outfit, sel_pose)
                self._set_editor_enabled(True)
                self._populate_frame_table(old_id, entry)
        finally:
            self._sync = False

    def _apply_suggestion(self, old_id, new_id, pose=None, outfit=None):
        self.show_error('')
        try:
            entry = self._suggest_entry(old_id, new_id, pose=pose, outfit=outfit)
        except Exception as exc:
            self.show_error(str(exc) or type(exc).__name__)
            return False
        self.plan[str(old_id)] = entry
        self._sync = True
        try:
            self._populate_frame_table(old_id, entry)
        finally:
            self._sync = False
        self._refresh_actor_item(old_id)
        self._refresh_summary()
        return True

    def _on_actor_row_changed(self, row):
        if row < 0 or row >= self.actor_list.count():
            self._current_old_id = None
            return
        item = self.actor_list.item(row)
        old_id = int(item.data(ID_ROLE))
        self._current_old_id = old_id
        self.show_error('')
        self._load_actor_editor(old_id)

    def _on_new_actor_activated(self, _index):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        new_id = self.new_actor_combo.currentData()
        self.show_error('')
        if new_id is None:
            self.plan.pop(str(old_id), None)
            self._load_actor_editor(old_id)
            self._refresh_actor_item(old_id)
            self._refresh_summary()
            return
        new_id = int(new_id)
        current = self.plan.get(str(old_id))
        if current is not None and current['actor'] == new_id:
            return
        try:
            entry = self._suggest_entry(old_id, new_id, pose=None, outfit=None)
        except Exception as exc:
            self.show_error(str(exc) or type(exc).__name__)
            self._load_actor_editor(old_id)
            return
        self.plan[str(old_id)] = entry
        self._load_actor_editor(old_id)
        self._refresh_actor_item(old_id)
        self._refresh_summary()

    def _on_outfit_activated(self, _index):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        entry = self.plan.get(str(old_id))
        if entry is None:
            return
        new_id = entry['actor']
        outfit = self.outfit_combo.currentData()
        prev_pose = self.pose_combo.currentData()
        self._sync = True
        try:
            self._populate_pose_only(new_id, outfit, prev_pose)
            pose = self.pose_combo.currentData()
        finally:
            self._sync = False
        self._apply_suggestion(old_id, new_id, pose=pose, outfit=outfit)

    def _on_pose_activated(self, _index):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        entry = self.plan.get(str(old_id))
        if entry is None:
            return
        self._apply_suggestion(
            old_id,
            entry['actor'],
            pose=self.pose_combo.currentData(),
            outfit=self.outfit_combo.currentData(),
        )

    def _on_recompute_clicked(self):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        entry = self.plan.get(str(old_id))
        if entry is None:
            return
        self._apply_suggestion(
            old_id,
            entry['actor'],
            pose=self.pose_combo.currentData(),
            outfit=self.outfit_combo.currentData(),
        )

    def _on_reset_actor_clicked(self):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        if str(old_id) in self.plan:
            del self.plan[str(old_id)]
        self.show_error('')
        self._load_actor_editor(old_id)
        self._refresh_actor_item(old_id)
        self._refresh_summary()

    def _on_clear_all_clicked(self):
        if not self.plan:
            return
        self.plan.clear()
        self.show_error('')
        for actor in self.actors:
            self._refresh_actor_item(int(actor['id']))
        if self._current_old_id is not None:
            self._load_actor_editor(self._current_old_id)
        self._refresh_summary()

    def _on_row_body_activated(self, frame_key, body_combo, frame_combo):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        entry = self.plan.get(str(old_id))
        if entry is None:
            return
        body_key = body_combo.currentData()
        body = self.body_map.get(entry['actor'], {}).get(body_key)
        if body is None:
            return
        prev_frame = entry['frames'][frame_key][2]
        new_frame = prev_frame if prev_frame in body['frames'] else body['frames'][0]
        self._sync = True
        try:
            self._fill_frame_combo(frame_combo, body['frames'], new_frame)
        finally:
            self._sync = False
        entry['frames'][frame_key] = [body['pose'], body['outfit'], int(new_frame)]
        self._sync_whole_segment_display(entry)
        self._refresh_actor_item(old_id)

    def _on_row_frame_activated(self, frame_key, body_combo, frame_combo):
        if self._sync or self._current_old_id is None:
            return
        old_id = self._current_old_id
        entry = self.plan.get(str(old_id))
        if entry is None:
            return
        body_key = body_combo.currentData()
        new_frame = frame_combo.currentData()
        if body_key is None or not _is_int(new_frame):
            return
        entry['frames'][frame_key] = [int(body_key[0]), int(body_key[1]), int(new_frame)]

    def build_plan(self):
        """Return (normalized_plan, error_message)."""
        out = {}
        for actor in self.actors:
            old_id = int(actor['id'])
            old_key = str(old_id)
            entry = self.plan.get(old_key)
            if entry is None:
                continue
            new_id = int(entry['actor'])
            if new_id not in self.choice_by_id:
                return None, f'原角色 {_actor_label(actor)} 的目标角色 #{new_id} 无效'
            used = _used_items(actor)
            frames = {}
            for key, _orig in used:
                triple = _coerce_triple(entry.get('frames', {}).get(key))
                if not self._triple_valid(new_id, triple):
                    return None, f'原角色 {_actor_label(actor)} 的表情 {key} 缺少有效的新姿势、服装或表情'
                frames[key] = triple
            out[old_key] = {'actor': new_id, 'frames': frames}
        final_targets = {}
        for actor in self.actors:
            old_id = int(actor['id'])
            old_key = str(old_id)
            target_id = out[old_key]['actor'] if old_key in out else old_id
            if target_id in final_targets:
                return None, '多个角色占用同一个原作立绘位置，请分别选择角色。'
            final_targets[target_id] = old_id
        return out, ''


def commit_plan(window, plan):
    """Apply and commit an originalRecast plan through the main window edit session.

    Shared entry point for both the desktop Recast UI and DesktopAgent.
    """
    if not window or not window.P or not window.session:
        if window and not window.interactive:
            raise ValueError('窗口尚未打开工程')
        return False
    window.session.refused = ''
    if not isinstance(plan, dict):
        msg = '换人方案必须是 JSON 对象'
        if not window.interactive:
            raise ValueError(msg)
        alert(window, '原作立绘换人', msg, kind='warn')
        return False
    if not window._draft_ok('原作立绘换人'):
        return False
    window._stop_play()
    recast = _recast_module()
    if not recast.supported(window.P.data):
        msg = '当前工程不支持原作立绘换人'
        if not window.interactive:
            raise ValueError(msg)
        window.flash(msg, 'warn', 6000)
        return False

    snapshot = copy.deepcopy(window.P.data)
    plan_copy = copy.deepcopy(plan)
    if window.interactive:
        from desktop_original import _run
        err_holder = []

        def _work():
            try:
                return recast.apply_plan(snapshot, plan_copy)
            except Exception as exc:
                err_holder.append(str(exc) or type(exc).__name__)
                raise

        replaced = _run(window, '正在替换原作立绘并更新工程…', _work)
        if replaced is None:
            window.session.refused = err_holder[0] if err_holder else '替换原作立绘失败'
            return False
    else:
        try:
            replaced = recast.apply_plan(snapshot, plan_copy)
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            window.session.refused = msg
            window.flash(f'没有原作立绘换人：{msg}', 'warn', 15000)
            raise

    if not isinstance(replaced, dict):
        msg = '原作立绘换人返回的结果无效'
        window.session.refused = msg
        if not window.interactive:
            raise ValueError(msg)
        alert(window, '原作立绘换人', msg, kind='warn')
        return False

    def apply(data):
        data.clear()
        data.update(replaced)

    ok = window._project_edit('原作立绘换人', apply)
    if not ok and not window.interactive and window.session.refused:
        raise ValueError(window.session.refused)
    return ok


def open_recast(window):
    """Open the character recast dialog for a supported original HCB project."""
    if not window or not window.P or not window.session:
        return False
    if not window._draft_ok('原作立绘换人'):
        return False
    opts = _load_options(window)
    if not isinstance(opts, dict):
        return False
    if not opts.get('actors'):
        window.flash('当前选段没有可替换的原作立绘角色。', 'info', 6000)
        return False
    if not opts.get('choices'):
        window.flash('未找到可用于替换的原作立绘角色。', 'info', 6000)
        return False

    dlg = RecastDialog(window, opts, window.P.data.get('originalRecast') or {})

    def _apply(dialog):
        plan, err = dialog.build_plan()
        if err:
            return False, err
        ok = commit_plan(window, plan)
        return ok, '' if ok else (window.session.refused or '')

    return window._dialog_commit(dlg, _apply)

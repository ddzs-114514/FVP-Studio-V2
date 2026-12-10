"""原作 HCB 导入和完整脚本另存。工程仍由主窗口编辑、保存和撤销。"""
from pathlib import Path
import copy
import json
import os
import sys
import tempfile

from PySide6.QtCore import QAbstractListModel, QModelIndex, QThread, Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QListView, QVBoxLayout, QLineEdit)

import desktop_launcher as launcher
import desktop_model as model
from desktop_hcb_ui import (HCB_QSS, ROW_ROLE, BusyDialog, HcbButton, HcbCombo, LineRowDelegate, alert, button_row,
                            confirm_details, show_paths)
from desktop_theme import PanelHeader, make_label, set_role

if launcher.ROOT not in sys.path:
    sys.path.append(launcher.ROOT)

from fvp_studio.original_scene_import import REACTION_START
from fvp_studio.original_source import read_source
from fvp_studio.original_recast import supported


class _Task(QThread):
    def __init__(self, fn, parent):
        super().__init__(parent)
        self.fn = fn
        self.result = None
        self.error = ''

    def run(self):
        try:
            self.result = self.fn()
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class _BusyDialog(BusyDialog):
    """Esc must not exit the event loop and block the UI on worker.wait():
    before the worker finishes, reject() only shows “完成后会自动关闭”."""


def _run(window, title, fn):
    busy = _BusyDialog(window, title)
    worker = busy.worker = _Task(fn, busy)
    worker.finished.connect(busy.accept)
    worker.start()
    if not worker.isFinished():
        busy.exec()
    worker.wait()
    busy.deleteLater()
    if worker.error:
        if not window.interactive:
            raise ValueError(worker.error)
        alert(window, '原作 HCB · 未完成', worker.error)
        return None
    return worker.result


class _DialogueRows(QAbstractListModel):
    """Format only visible rows; a full script can contain tens of thousands of lines."""
    def __init__(self, rows, parent):
        super().__init__(parent)
        self.rows = rows

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == ROW_ROLE:
            return self.rows[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            row = self.rows[index.row()]
            return f"{row['number']}　{row['speaker'] or '旁白'}　{row['text']}"


class RangeDialog(QDialog):
    """从 HCB / patch 选一段连续原句。列表是虚拟模型 + 固定行高的自绘行，数万句也只画可见部分。
    也用于已导入时间线的旧版选段处理（add_option 在上方加“处理方式”一行）。"""

    def __init__(self, parent, rows, filename):
        super().__init__(parent)
        self.setWindowTitle('原作选段 · ' + filename)
        self.setStyleSheet(HCB_QSS)
        self.resize(760, 540)
        self.setMinimumSize(560, 380)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(8)
        self.header = PanelHeader('原作选段', filename)
        layout.addWidget(self.header)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.sections = HcbCombo()
        self.sections.setToolTip('跳到剧情段开头')
        self.sections.setMaximumWidth(235)
        self.sections.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.sections.setMinimumContentsLength(14)
        self.starts = []
        last = None
        for i, row in enumerate(rows):
            section = row.get('section')
            if section and section != last:
                self.starts.append(i)
                title = (f"第 {len(self.starts)} 段 · {row['number']}　{row['text'][:12]}"
                         if 'function_offset' in row.get('source', {}) else f"{section} · {row['number']}")
                self.sections.addItem(title, i)
                self.sections.setItemData(self.sections.count() - 1, title, Qt.ItemDataRole.ToolTipRole)
            last = section
        if self.starts:
            top.addWidget(self.sections)
            self.sections.activated.connect(lambda i: self.locate(self.starts[i]))
        self.query = QLineEdit()
        self.query.setPlaceholderText('搜台词、角色或句序，回车找下一处')
        self.query.setClearButtonEnabled(True)
        top.addWidget(self.query, 1)
        self.find_btn = HcbButton('下一处')
        self.find_btn.setToolTip('从当前句往后找（到末尾后从头继续）')
        top.addWidget(self.find_btn)
        layout.addLayout(top)
        self._top_index = layout.count() - 1
        self.lines = QListView()
        self.lines.setUniformItemSizes(True)
        self.lines.setMouseTracking(True)
        self.lines.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.lines.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.lines.setToolTip('拖选或按住 Shift 连选；只能选同一剧情段内的连续句子')
        self.dialogue = _DialogueRows(rows, self.lines)
        self.lines.setModel(self.dialogue)
        self.lines.setItemDelegate(LineRowDelegate(rows, self.starts, self.lines))
        self.numbers = [row['number'] for row in rows]
        self.lines.setSelectionMode(QListView.SelectionMode.ContiguousSelection)
        layout.addWidget(self.lines, 1)
        self.summary = make_label('', 'key', px=12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.position = make_label('', 'dim', px=11, mono=True)
        self.cancel = HcbButton('取消')
        self.ok = HcbButton('导入到时间线', primary=True)
        self.cancel.clicked.connect(self.reject)
        self.ok.clicked.connect(self.accept)
        footer = button_row(self.summary, self.position, self.cancel, self.ok)
        footer.insertSpacing(2, 8)
        layout.addLayout(footer)
        self.lines.selectionModel().selectionChanged.connect(self._update)
        self.lines.selectionModel().currentChanged.connect(self._update_position)
        self.query.returnPressed.connect(self._find)
        self.query.textChanged.connect(lambda: self._mark_query(False))
        self.find_btn.clicked.connect(self._find)
        self.locate(0)
        self._update()
        self.lines.setFocus()

    def add_option(self, label, widget):
        """旧版选段处理：在搜索行上方加一行“label ｜ 控件”。"""
        row = QHBoxLayout()
        row.setSpacing(8)
        key = make_label(label, 'key', px=12)
        key.setMinimumWidth(52)
        row.addWidget(key)
        row.addWidget(widget, 1)
        self.layout().insertLayout(self._top_index, row)
        self._top_index += 1
        return widget

    def locate(self, row):
        index = self.dialogue.index(row)
        self.lines.setCurrentIndex(index)
        self.lines.scrollTo(index, QListView.ScrollHint.PositionAtCenter)

    def _update_position(self, *_):
        row = self.lines.currentIndex().row()
        total = len(self.numbers)
        self.position.setText(f'列表 {row + 1:,} / {total:,}' if row >= 0 else f'共 {total:,} 句')

    def _say(self, text, role='key'):
        self.summary.setText(text)
        set_role(self.summary, role)

    def _update(self):
        from bisect import bisect_right
        self._update_position()
        indices = sorted(self.numbers[i.row()] for i in self.lines.selectedIndexes())
        if indices and self.starts:
            self.sections.setCurrentIndex(bisect_right(self.starts, self.lines.currentIndex().row()) - 1)
        contiguous = bool(indices) and indices[-1] - indices[0] + 1 == len(indices)
        if contiguous and self.starts:
            left = self.numbers.index(indices[0])
            right = left + len(indices) - 1
            contiguous = self.dialogue.rows[left].get('section') == self.dialogue.rows[right].get('section')
        self.ok.setEnabled(contiguous)
        if indices and not contiguous:
            self._say('请选择同一剧情段内的连续台词', 'warn')
            return
        if indices:
            self.span = indices[0], indices[-1]
            if len(indices) == 1:
                self._say(f'第 {indices[0]} 句 · 拖选或按住 Shift 连选')
            else:
                self._say(f'第 {indices[0]}～{indices[-1]} 句 · 共 {len(indices)} 句')
        else:
            self._say('请选一段连续台词', 'dim')

    def _find(self):
        text = self.query.text().strip()
        query = text.strip().casefold()
        if not query:
            self.query.setFocus()
            return
        if query.isdecimal() and len(query) <= 10 and int(query) in self.numbers:
            self.locate(self.numbers.index(int(query)))
            self._update()
            return
        rows = self.dialogue.rows
        start = self.lines.currentIndex().row()
        for step in range(1, len(rows) + 1):
            idx = (start + step) % len(rows)
            row = rows[idx]
            if query in row['text'].casefold() or query in (row.get('speaker') or '旁白').casefold():
                self.locate(idx)
                self._update()
                return
        self._say('未找到匹配台词或角色', 'warn')
        self._mark_query(True)

    def _mark_query(self, bad):
        if bool(self.query.property('bad')) != bad:
            self.query.setProperty('bad', bad)
            self.query.style().unpolish(self.query)
            self.query.style().polish(self.query)


def _source_rows(path):
    return read_source(path).rows


def _audit_beat(row, group):
    """按原指令位置核对。未生成对应动作的演出必须在时间线上有原生记录。"""
    calls = row['functions']['source_ref']['calls']
    observed = [call for b in group for call in b['originalCalls']]
    if (observed != calls or len({c['offset'] for c in observed}) != len(calls)
            or group[-1].get('text') != row['text'] or group[-1]['kind'] != 'line'):
        raise ValueError(f"第 {row['number']} 句的原作调用记录不完整，已停止导入。")
    for beat in group:
        _audit_actions(row, beat)


def _audit_actions(row, beat):
    calls = beat['originalCalls']
    native = set(beat['originalUnmapped'])
    if not native.issubset(c['offset'] for c in calls):
        raise ValueError(f"第 {row['number']} 句的原作调用归属有误。")
    # Only the decoder knows whether several source calls form one action.
    # Count unhandled calls by address, never by a guessed number of UI chips.
    if native and 'function_offset' not in row.get('source', {}):
        raise ValueError(f"第 {row['number']} 句仍有不能转换的演出（0x{min(native):X}），已停止导入。")


def _load_range(path, first, last):
    # Only data crosses threads. Unsaved changes and widget creation stay on the GUI thread.
    doc = import_document(path, first, last)
    return model.load_project_text(json.dumps(doc, ensure_ascii=False), path.name)


def open_range(window):
    name, _ = QFileDialog.getOpenFileName(window, '导入原作选段 · 选择游戏剧本或汉化补丁',
                                          window._last_dir, '原作剧本 (*.hcb patch.dat)')
    if not name:
        return
    path = Path(name)
    rows = _run(window, '正在读取原作台词和演出…', lambda: _source_rows(path))
    if not rows:
        return
    dlg = RangeDialog(window, rows, path.name)
    accepted = dlg.exec()
    dlg.deleteLater()
    if not accepted:
        return
    first, last = dlg.span
    loaded = _run(window, '正在转换原作演出并核对每一拍…', lambda: _load_range(path, first, last))
    if loaded and loaded[0]:
        scene = next(iter(loaded[0].scenes.values()))
        report = loaded[0].data['originalHcb'].get('unmappedReport', ())
        reasons = {item['offset']: item['reason'] for item in report}
        gaps = [f"第 {b['originalLine']} 句　0x{c['offset']:X} → 0x{c['target']:X}　{reasons.get(c['offset'], '')}"
                for b in scene['beats'] for c in b.get('originalCalls', ())
                if c['offset'] in b.get('originalUnmapped', ())]
        origin = loaded[0].data['originalHcb']
        warnings = origin.get('openingWarnings', [])
        if gaps or warnings or origin.get('partialImport'):
            headline = ('已导入台词和能识别的演出。未识别的调用保留在 HCB 中，预览不完整。'
                        if origin.get('partialImport') else
                        f'有 {len(gaps)+len(warnings)} 处演出暂时无法还原，明细如下。')
            details = '\n'.join([*warnings, *gaps]) or '（没有逐条明细）'
            if not confirm_details(window, '部分演出尚不能预览', headline, details):
                return
    if loaded and window.accept_hcb(loaded, path):
        beats = next(iter(window.P.scenes.values()))['beats']
        window.flash(f'第 {first}～{last} 句已导入 · {len(beats)} 拍', 'info', 9000)
        return True


def import_document(path, first, last):
    source = read_source(path, first)
    rows = source.rows
    doc = source.project(first, last)
    project = doc['project']
    beats = next(iter(project['scenes'].values()))['beats']
    expected = [r for r in rows if first <= r['number'] <= last]
    if [b.get('originalLine') for b in beats if not b.get('originalPrelude')] != [r['number'] for r in expected]:
        raise ValueError('时间线与原作起止句不一致，已停止导入。')
    pos = 0
    for row in expected:
        end = pos
        while end < len(beats) and beats[end].get('originalPrelude'):
            end += 1
        end += 1
        group = beats[pos:end]
        if any(b['originalLine'] != row['number'] for b in group):
            raise ValueError('原作动作与台词错位，已停止导入。')
        _audit_beat(row, group)
        pos = end
    if pos != len(beats):
        raise ValueError('原作选段末尾有未核对的动作。')
    return doc


def edit_range(window):
    if supported(window.P.data):
        import desktop_recast
        return desktop_recast.open_recast(window)
    origin = window.P.data['originalHcb']
    if origin['sourceId'] == 'sakura' or origin['first'] >= REACTION_START:
        window.flash('这一段暂未开放跳过剧情和区间隐藏，可在时间线上编辑台词。', 'info', 6000)
        return
    scene = window.sc()
    rows = [dict(number=b['originalLine'], text=b['text'], speaker=window.P.line_speaker(b))
            for b in scene['beats'] if b.get('originalLine') and b['kind'] == 'line']
    if not rows:
        return
    dlg = RangeDialog(window, rows, '处理已导入的时间线')
    dlg.setWindowTitle('原作选段处理')
    dlg.header.set_title('原作选段处理')
    choice = HcbCombo()
    choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    choice.setMinimumContentsLength(16)
    for actor in scene['actors']:
        choice.addItem('区间内隐藏 · ' + window.P.actor_name(actor), actor['key'])
    if scene.get('hiddenPortrait'):
        choice.addItem('取消当前区间隐藏', 'clear')
    choice.addItem('跳过选段对白、配音和点击等待，保留舞台动作', 'skip')
    dlg.add_option('处理方式', choice)
    dlg.ok.setText('应用')
    selected = window.P.beat(scene, window.beat_id) if window.beat_id else None
    if selected and selected.get('originalLine') in dlg.numbers:
        dlg.locate(dlg.numbers.index(selected['originalLine']))
    accepted = dlg.exec()
    dlg.deleteLater()
    if not accepted:
        return
    first, last = dlg.span
    key = choice.currentData()
    if key == 'skip' and scene.get('hiddenPortrait'):
        alert(window, '跳过选段', '已有区间隐藏，请先选“取消当前区间隐藏”并应用。', kind='warn')
        return

    def apply(project):
        sc = project['scenes'][scene['id']]
        if key == 'clear':
            sc.pop('hiddenPortrait', None)
        elif key == 'skip':
            for beat in sc['beats']:
                if beat['kind'] == 'line' and first <= beat.get('originalLine', -1) <= last:
                    beat.update(kind='wait', skippedDialogue=True)
                    for field in ('voice', 'speaker', 'text'):
                        beat.pop(field, None)
        else:
            sc['hiddenPortrait'] = dict(first=first, last=last, actor=key)
    window._project_edit(choice.currentText(), apply)


def export_to(project, folder):
    """Write the currently edited timeline to a new HCB and its companion files."""
    origin = project.get('originalHcb')
    if not origin or not folder.is_absolute() or not folder.is_dir():
        raise ValueError('请选择原作选段和已存在的独立导出目录。')
    source = Path(origin['path'])
    target = folder / source.name
    translated = origin.get('translation') == 'patch.dat'
    if (target.exists() or (translated and (folder / 'patch.dat').exists())
            or folder.resolve().is_relative_to(source.parent.resolve())):
        raise ValueError('请选择没有同名脚本的独立目录。')
    from fvp_studio.original_timeline_export import build_timeline
    selected = source.with_name('patch.dat') if translated else source
    baseline = import_document(selected, origin['first'], origin['last'])
    parsed = model.parse_project_text(json.dumps(baseline, ensure_ascii=False))
    if parsed.errors:
        raise ValueError(parsed.errors[0].msg)
    sidecars = {}
    data = build_timeline(project, parsed.data, sidecars=sidecars)
    # Windows 的 rename 在目标同名时拒绝覆盖。写完后才让用户看到成品。
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        temp = Path(staging) / target.name
        temp.write_bytes(data)
        for filename, content in sidecars.items():
            (Path(staging) / filename).write_bytes(content)
        installed = []
        try:
            for filename in sidecars:
                destination = target.parent / filename
                os.rename(Path(staging) / filename, destination)
                installed.append(destination)
            os.rename(temp, target)
        except OSError:
            for file in installed:
                file.unlink(missing_ok=True)
            raise
    return str(target) + ('\n' + str(target.parent / 'patch.dat') if sidecars else '')


def export_range(window):
    folder = QFileDialog.getExistingDirectory(window, '将完整 HCB 另存到独立目录')
    if not folder:
        return
    project = copy.deepcopy(window.P.data)
    output = _run(window, '正在检查原作衔接并生成完整 HCB…', lambda: export_to(project, Path(folder)))
    if output:
        parts = output.splitlines()
        show_paths(window, '完整 HCB 已导出', '原作衔接检查通过，已写入所选目录：',
                   [('HCB' if i == 0 else '补丁', p) for i, p in enumerate(parts)])

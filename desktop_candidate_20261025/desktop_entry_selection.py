# -*- coding: utf-8 -*-
"""第二十五阶段：测试副本的「游戏入口…」（剧情文件 / 启动程序 / 文字编码）。约定同后端 gui_target_selection 与现行 Studio：
・可选的文件名只来自这一款能力回应的 entry_selection.files（已登记游戏目录里的文件名，不能输入路径）；registered 只用来写明
  现在的登记；requested 必须就是这次读取带的那一组。编码只用后端 target_encoding_selection.allowed 给的标识（不按显示名生成）。
・不替作者选：默认＝沿用登记 / 自动识别（不发送）。只属于本次会话，按目标区分；不写入工程，不改来源登记与原作。
・需要设置的游戏（needs_configuration）同样能打开；读不到列表时仍可改回默认。星空沿用现有独立测试入口（后端不接受覆盖）。
"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QGridLayout, QVBoxLayout

import desktop_actions as A
from desktop_theme import make_label

ENTRY_SCHEMA = 'fvp-gui-export-entry/1'
ENTRY_KEYS = ('target_script', 'target_executable')
ENTRY_Q = ENTRY_KEYS + ('target_encoding',)
EXT = {'target_script': ('.hcb', '.bch'), 'target_executable': ('.exe',)}
LABEL = {'target_script': '剧情文件', 'target_executable': '启动程序', 'target_encoding': '文字编码'}
ENC_LABEL = {'shift_jis': '日文 Shift-JIS', 'cp932': '日文 CP932', 'gbk': '简体中文 GBK', 'utf-8': 'UTF-8'}
_BAD = re.compile(r'[\x00-\x1f/\\:<>"|?*]')


def name_ok(v, k):
    """文件名（不是路径）：与后端 validate_entry_name 相同的规则。"""
    if not isinstance(v, str) or not 1 <= len(v) <= 128 or k not in EXT or v in ('.', '..') or _BAD.search(v):
        return False
    if v[-1:] in ('.', ' ') or v.rfind('.') <= 0:
        return False
    return v[v.rfind('.'):].lower() in EXT[k]


def enc_label(v):
    return ENC_LABEL.get(v, v)


def entry_problems(es, q):
    """同 sxEntryProblems：(约定问题, 与这次选择不一致的问题)。"""
    contract, mismatch = [], []
    if not isinstance(es, dict):
        return ['缺少 entry_selection'], mismatch
    if es.get('schema') != ENTRY_SCHEMA:
        contract.append(f'entry_selection.schema 不是 {ENTRY_SCHEMA}')
    for k, v in (('session_only', True), ('persists_in_project', False), ('original_game_read_only', True)):
        if es.get(k) is not v:
            contract.append(f'entry_selection.{k} 不是 {v}')
    f, r, rq = es.get('files'), es.get('registered'), es.get('requested')
    if not isinstance(f, dict):
        contract.append('entry_selection.files 不是对象')
    else:
        for k in ENTRY_KEYS:
            x = f.get(k)
            if not isinstance(x, list) or len(x) > 64 or not all(name_ok(v, k) for v in x) or len(set(x)) != len(x):
                contract.append(f'entry_selection.files.{k} 不是文件名列表')
    if not isinstance(r, dict) or any(not (r.get(k) is None or isinstance(r.get(k), str)) for k in ENTRY_Q):
        contract.append('entry_selection.registered 不符')
    if not isinstance(rq, dict):
        contract.append('entry_selection.requested 不是对象')
    elif rq != q:
        mismatch.append('回应的游戏入口不是这次选的那一组')
    if not contract:
        for k in ENTRY_KEYS:
            if k in q and q[k] not in f[k]:
                mismatch.append(f'选中的{LABEL[k]}「{q[k]}」不在后端列出的文件里')
    return contract, mismatch


def files_of(es):
    """可以显示的文件列表与登记值（约定不符时都不用）。"""
    if not isinstance(es, dict) or entry_problems(es, es.get('requested') if isinstance(es.get('requested'), dict) else {})[0]:
        return {k: [] for k in ENTRY_KEYS}, {}
    reg = {k: es['registered'][k] for k in ENTRY_Q if isinstance(es['registered'].get(k), str) and es['registered'][k]}
    return {k: list(es['files'][k]) for k in ENTRY_KEYS}, reg


def describe(opts, es, encs, entry_ok):
    """这一组入口的一句话（同 sxEntryDesc）：没选的是「沿用登记 / 自动识别」。"""
    _files, reg = files_of(es)
    parts = []
    if entry_ok:
        for k in ENTRY_KEYS:
            parts.append(f'{LABEL[k]}「{opts[k]}」' if opts.get(k) else f'{LABEL[k]}沿用登记「{reg[k]}」' if reg.get(k)
                         else f'{LABEL[k]}自动识别')
    if encs:
        e = opts.get('target_encoding')
        parts.append(f'编码 {enc_label(e)}' if e else f'编码沿用登记（{enc_label(reg["target_encoding"])}）'
                     if reg.get('target_encoding') else '编码未选择')
    return ' · '.join(parts)


class EntryDialog(QDialog):
    """三个下拉（只列后端给的文件名 / 编码标识）＋「恢复默认」。确定后 value() 是这次会话的选项（只含选了的项）。"""

    def __init__(self, parent, name, opts, es, encs, entry_ok, need=''):
        super().__init__(parent)
        self.setWindowTitle(f'游戏入口 · {name}')
        files, reg = files_of(es)
        v = QVBoxLayout(self)
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setColumnStretch(1, 1)
        self.combo = {}
        rows = list(ENTRY_KEYS) if entry_ok else []
        if encs:
            rows.append('target_encoding')
        for r, k in enumerate(rows):
            c = self.combo[k] = A._Combo()
            cur = opts.get(k) or ''
            if k == 'target_encoding':
                c.addItem(f'沿用登记（{enc_label(reg[k])}）' if reg.get(k) else '未选择（沿用登记）', '')
                for e in encs:
                    c.addItem(enc_label(e), e)
            else:
                lst = list(files[k])
                if cur and cur not in lst:               # 列表还没读到（或已没有这个文件）：仍显示选过的值，可以改回默认
                    lst.insert(0, cur)
                c.addItem(f'沿用登记（{reg[k]}）' if reg.get(k) else '沿用登记 / 自动识别', '')
                for n in lst:
                    c.addItem(n + ('（已登记）' if n == reg.get(k) else ''), n)
                c.setEnabled(bool(lst))
            c.setCurrentIndex(max(0, c.findData(cur)))
            g.addWidget(make_label(LABEL[k], 'key', px=12), r, 0)
            g.addWidget(c, r, 1)
        v.addLayout(g)
        if entry_ok and not any(files[k] for k in ENTRY_KEYS):
            v.addWidget(make_label('还没有读到这款游戏目录里可选的文件（读到能力后再选）', 'dim', px=11, wrap=True))
        if not rows:
            v.addWidget(make_label('这个服务没有游戏入口与文字编码的选择', 'dim', px=11, wrap=True))
        if need:
            w = make_label(need, 'warn', px=11, wrap=True)
            w.setTextFormat(Qt.TextFormat.PlainText)
            v.addWidget(w)
        v.addWidget(make_label('只用于这次会话的测试副本，不写入工程，也不改原作；编码选错可能乱码。', 'dim', px=11, wrap=True))
        bb = QDialogButtonBox()
        bb.addButton('确定', QDialogButtonBox.ButtonRole.AcceptRole)
        reset = bb.addButton('恢复默认', QDialogButtonBox.ButtonRole.ResetRole)
        bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        reset.clicked.connect(lambda: [c.setCurrentIndex(0) for c in self.combo.values()])
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.resize(460, 220)

    def value(self):
        return {k: c.currentData() for k, c in self.combo.items() if c.currentData()}

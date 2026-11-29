# -*- coding: utf-8 -*-
"""第十九阶段：工程 / 章节 / 场景的编辑（新建工程、章节与场景的新建 / 属性 / 上下移 / 移到别章 / 删除、开场布置、出口、
路线标记、工程设置）。

・每个操作是 fn(data)：交给 desktop_edit.EditSession.commit_project（整份 project 快照，一条撤销记录；写入后跑载入检查，
  有新的错误就整次还原）。不写任何文件；保存仍是另存为。fn.keys＝它只改的顶层键（撤销记录只存这些键，检查不变）。
・被引用的东西不自动改写、不顺手删：删除场景 / 章节前先找出口与测试入口的引用，有就停下写明是谁引用的；
  删除路线标记、角色实例时被引用＝载入检查拦下（写明原因）。新 ID 不与已有的冲突。
・素材只从本工程已登记的里选；这里不导入、不扫描、不下载、不登记新素材，也不删除文件。
・对话框：确定后由主窗口写入；写入被拒绝时原因写在对话框里、输入留着（成功 / 没有变化 / 取消才关闭）。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLineEdit, QScrollArea,
                               QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

import desktop_actions as A
import desktop_model as M
from desktop_extra_actions import _NoWheelSpin, _with_current, graphic_opts
from desktop_special_beats import EffectsEdit
from desktop_theme import CrystalButton, make_label

EV_LOCK = {'form': True, 'reference': True, 'native': True, 'studio': False, 'none': False}   # 同现行 Studio 的 EVIDENCE[ev].lock
NATIVE_REF_KEYS = ('body_sha256', 'height', 'source_rs', 'source_z', 'source_viewport', 'target_viewport', 'runtime_visual_verified')


def bridge_native(body):
    """同现行 Studio 的 bridgeNative：身体登记里的原生尺寸证据 → 角色实例的 nativeSize 引用；没有＝None（不推算）。"""
    x = body.get('ext') if M.is_obj(body) else None
    if not M.is_obj(x) or not M.is_obj(x.get('native')) or x['native'].get('schema') != M.NATIVE_SIZE_CONTRACT:
        return None
    n = {'contract': x['native']['schema'], 'source': x.get('source'), 'body': x.get('body')}
    for k in NATIVE_REF_KEYS:
        if k in x['native']:
            n[k] = copy.deepcopy(x['native'][k])
    return n


def set_body(P, a, body_id):
    """换身体（同现行 Studio）：锁定按新身体的证据种类（作者有手动覆盖时不锁），原生证据随新身体更新或清空；ov 保留。"""
    b = P.body(body_id)
    a['body'] = body_id
    a['lock'] = bool(b and EV_LOCK.get(b.get('ev'))) and not (a.get('ov') or {})
    a['nativeSize'] = bridge_native(b)


# ---------------------------------------------------------------- 引用
def scene_refs(P, sid):
    """指向场景 sid 的出口 / 测试入口：[说明]（不含它自己）。"""
    out = []
    if P.data.get('cgTestSceneId') == sid:
        out.append('工程的测试场景入口')
    for k, sc in P.scenes.items():
        if k == sid:
            continue
        ex = sc.get('exit') or {}
        ts = [ex.get('target'), ex.get('then'), ex.get('else')] + [o.get('target') for o in ex.get('options') or [] if M.is_obj(o)]
        if sid in ts:
            out.append(f'场景「{sc.get("title") or k}」（{P.scene_tag(k)}）的出口')
    return out


def new_scene_id(data):
    n = data.get('nextSerial') if M.is_int(data.get('nextSerial')) else 1
    while f'story-scene-{n:04d}' in data['scenes']:
        n += 1
    data['nextSerial'] = n + 1
    return f'story-scene-{n:04d}'


def blank_scene(sid, title='新场景'):
    return {'id': sid, 'title': title, 'anchor': None, 'setup': {'bg': None, 'cg': None}, 'actors': [], 'beats': [],
            'exit': {'type': 'next'}}


def _chapter(d, chid):
    return next((c for c in d['chapters'] if c['id'] == chid), None)


# ---------------------------------------------------------------- 操作（fn(data)；返回 False＝不改）
def add_scene(chid, after_sid, title, out):
    def fn(d):
        ch = _chapter(d, chid)
        if ch is None:
            return False
        sid = new_scene_id(d)
        d['scenes'][sid] = blank_scene(sid, title)
        i = ch['scenes'].index(after_sid) + 1 if after_sid in ch['scenes'] else len(ch['scenes'])
        ch['scenes'].insert(i, sid)
        out['sid'] = sid
    return fn


def scene_props_fn(sid, title, anchor):
    def fn(d):
        sc = d['scenes'].get(sid)
        if sc is None:
            return False
        sc['title'] = title
        if anchor != sc.get('anchor'):
            sc['anchor'] = anchor
    return fn


def move_scene(sid, delta):
    def fn(d):
        ch = next((c for c in d['chapters'] if sid in c['scenes']), None)
        if ch is None:
            return False
        i = ch['scenes'].index(sid)
        j = i + delta
        if not 0 <= j < len(ch['scenes']):
            return False
        ch['scenes'][i], ch['scenes'][j] = ch['scenes'][j], ch['scenes'][i]
    return fn


def move_scene_to(sid, chid, index):
    """把场景移到别的章节（index＝放在那一章的第几个；-1＝末尾）。原来的章不能因此变空；出口按场景 ID 原样。"""
    def fn(d):
        src = next((c for c in d['chapters'] if sid in c['scenes']), None)
        dst = _chapter(d, chid)
        if src is None or dst is None or src is dst or len(src['scenes']) <= 1:
            return False
        src['scenes'].remove(sid)
        dst['scenes'].insert(len(dst['scenes']) if index < 0 else min(index, len(dst['scenes'])), sid)
    return fn


def delete_scene_why(P, sid):
    ch = P.chapter_of(sid)
    if ch is None:
        return '找不到这个场景'
    if len(ch['scenes']) <= 1:
        return '这是本章唯一的场景：章节至少要有一个场景（可以删除整个章节）'
    refs = scene_refs(P, sid)
    return f'{"、".join(refs[:3])}指向这个场景：请先改那里，再删除（不自动改别的出口）' if refs else ''


def delete_scene(sid):
    def fn(d):
        ch = next((c for c in d['chapters'] if sid in c['scenes']), None)
        if ch is None or len(ch['scenes']) <= 1:
            return False
        ch['scenes'].remove(sid)
        d['scenes'].pop(sid, None)
    return fn


def add_chapter(after_chid, title, out, new_id):
    def fn(d):
        sid = new_scene_id(d)
        d['scenes'][sid] = blank_scene(sid)
        ch = {'id': new_id('ch'), 'title': title, 'scenes': [sid]}
        i = next((k + 1 for k, c in enumerate(d['chapters']) if c['id'] == after_chid), len(d['chapters']))
        d['chapters'].insert(i, ch)
        out['sid'] = sid
    return fn


def chapter_props_fn(chid, title, note, test):
    """章节标题、说明（空＝去掉原来的说明）、测试章标记；没有改的字段不动。"""
    def fn(d):
        ch = _chapter(d, chid)
        if ch is None:
            return False
        ch['title'] = title
        if note != (ch.get('note') or ''):
            if note:
                ch['note'] = note
            else:
                ch.pop('note', None)
        if test != bool(ch.get('test')):
            ch['test'] = test
    fn.keys = ('chapters',)            # 只改这个顶层键：commit_project 只记它（同样整份检查）
    return fn


def move_chapter(chid, delta):
    def fn(d):
        i = next((k for k, c in enumerate(d['chapters']) if c['id'] == chid), -1)
        j = i + delta
        if i < 0 or not 0 <= j < len(d['chapters']):
            return False
        d['chapters'][i], d['chapters'][j] = d['chapters'][j], d['chapters'][i]
    return fn


def delete_chapter_why(P, chid):
    ch = P.chapter(chid)
    if ch is None:
        return '找不到这个章节'
    if len(P.chapters) <= 1:
        return '这是唯一的章节：工程至少要有一个章节'
    inside = set(ch['scenes'])
    refs = []
    for sid in ch['scenes']:
        refs += [r for r in scene_refs(P, sid) if not any(f'（{P.scene_tag(x)}）' in r for x in inside)]
    return f'{"、".join(refs[:3])}指向本章的场景：请先改那里，再删除' if refs else ''


def delete_chapter(chid):
    def fn(d):
        ch = _chapter(d, chid)
        if ch is None or len(d['chapters']) <= 1:
            return False
        d['chapters'].remove(ch)
        for sid in ch['scenes']:
            d['scenes'].pop(sid, None)
    return fn


def scene_set_fn(sid, setup, actors):
    """开场布置：只改 setup 的 bg / cg 与角色实例（每个实例里未改的字段与未知字段原样）。"""
    def fn(d):
        sc = d['scenes'].get(sid)
        if sc is None or (sc['setup'].get('bg'), sc['setup'].get('cg'), sc['actors']) == (setup['bg'], setup['cg'], actors):
            return False                       # 没有变化：不写、不记撤销
        sc['setup']['bg'], sc['setup']['cg'] = setup['bg'], setup['cg']
        sc['actors'] = actors
    return fn


def exit_set_fn(sid, ex):
    def fn(d):
        sc = d['scenes'].get(sid)
        if sc is None or sc.get('exit') == ex:      # 内容相同（只是字段顺序不同也算）＝没有变化
            return False
        sc['exit'] = ex
    return fn


def vars_set_fn(variables):
    def fn(d):
        d['variables'] = variables
    return fn


def project_set_fn(title, cg_test):
    def fn(d):
        d['title'] = title
        if cg_test != d.get('cgTestSceneId'):
            d['cgTestSceneId'] = cg_test
    fn.keys = ('title', 'cgTestSceneId')   # 只改这两个顶层键：commit_project 只记它们（同样整份检查）
    return fn


# ---------------------------------------------------------------- 新建工程
def new_project_doc(P, title, source, inherit):
    """新工程（一章一场景，空节拍）。inherit＝沿用当前工程的角色、外部来源、原作背景 / CG 与声音登记（明确选了才带）。"""
    sid = 'story-scene-0001'
    proj = {'title': title, 'source': source, 'nextSerial': 2, 'cgTestSceneId': None,
            'cast': copy.deepcopy(P.cast) if inherit and P else [],
            'chapters': [{'id': 'ch1', 'title': '第1章', 'scenes': [sid]}], 'scenes': {sid: blank_scene(sid)}}
    if inherit and P:
        for k in ('externalSources', 'externalGraphics', 'audioAssets'):
            if k in P.data:
                proj[k] = copy.deepcopy(P.data[k])
    proj['variables'] = {}
    return {'schema': M.PROJECT_SCHEMA, 'project': proj}


# ---------------------------------------------------------------- 对话框
def _combo(opts, cur):
    c = A._Combo()
    c.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)   # 对话框的横排里按内容宽度（右栏用的 Ignored 会被挤成 0）
    for d, lab in opts:
        c.addItem(lab, d)
    c.setCurrentIndex(max(0, c.findData(cur)))
    return c


def _scroll(inner_layout, h):
    host = QWidget()
    host.setLayout(inner_layout)
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setWidget(host)
    sa.setMinimumHeight(min(h, 120))
    sa.setMaximumHeight(h)
    return sa


class Dlg(QDialog):
    """对话框底部：写入被拒绝时的原因（留在对话框里，输入不丢）＋ 确定 / 取消。"""

    def finish(self, v):
        self.err = make_label('', 'err', px=11, wrap=True)
        self.err.setTextFormat(Qt.TextFormat.PlainText)
        self.err.hide()
        v.addWidget(self.err)
        bb = QDialogButtonBox()
        bb.addButton('确定', QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def show_error(self, why):
        self.err.setText(f'没有写入：{why}' if why else '')
        self.err.setVisible(bool(why))


class SceneDialog(Dlg):
    """场景属性：标题、挂接点（挂接到原作第几句、之前 / 之后；不挂接＝null）。"""

    def __init__(self, parent, sc):
        super().__init__(parent)
        self.setWindowTitle('场景属性')
        an = sc.get('anchor') if M.is_obj(sc.get('anchor')) else None
        v = QVBoxLayout(self)
        g = QGridLayout()
        self.title = QLineEdit(sc.get('title') or '')
        self.on = QCheckBox('挂接到原作的一句')
        self.on.setChecked(an is not None)
        self.line = _NoWheelSpin()
        n0 = an['line'] if an and M.is_int(an.get('line')) else 1
        self.line.setRange(1, max(999999, n0))          # 同上：已有的值不被夹住
        self.line.setValue(n0)
        self.timing = _combo(list(M.TIMING_LABEL.items()), an.get('timing') if an else 'after')
        g.addWidget(make_label('标题', 'key', px=12), 0, 0)
        g.addWidget(self.title, 0, 1, 1, 2)
        g.addWidget(self.on, 1, 0)
        g.addWidget(self.line, 1, 1)
        g.addWidget(self.timing, 1, 2)
        v.addLayout(g)
        self.on.toggled.connect(lambda c: (self.line.setEnabled(c), self.timing.setEnabled(c)))
        self.line.setEnabled(an is not None)
        self.timing.setEnabled(an is not None)
        self.finish(v)
        self.resize(400, 150)

    def value(self):
        an = {'line': self.line.value(), 'timing': self.timing.currentData()} if self.on.isChecked() else None
        return self.title.text(), an


class ChapterDialog(Dlg):
    def __init__(self, parent, ch):
        super().__init__(parent)
        self.setWindowTitle('章节属性')
        v = QVBoxLayout(self)
        g = QGridLayout()
        self.title = QLineEdit(ch.get('title') or '')
        self.note = QLineEdit(ch.get('note') or '')
        self.test = QCheckBox('测试章')
        self.test.setChecked(bool(ch.get('test')))
        g.addWidget(make_label('标题', 'key', px=12), 0, 0)
        g.addWidget(self.title, 0, 1)
        g.addWidget(make_label('说明', 'key', px=12), 1, 0)
        g.addWidget(self.note, 1, 1)
        g.addWidget(self.test, 2, 1)
        v.addLayout(g)
        self.finish(v)
        self.resize(420, 170)

    def value(self):
        return self.title.text().strip(), self.note.text(), self.test.isChecked()


class MoveSceneDialog(Dlg):
    """把场景移到别的章节：选章节与位置（默认末尾）。"""

    def __init__(self, parent, P, sid):
        super().__init__(parent)
        self.P = P
        self.setWindowTitle('移到其他章节')
        cur = P.chapter_of(sid)
        v = QVBoxLayout(self)
        self.ch = _combo([(c['id'], f'{i + 1}. {c["title"]}') for i, c in enumerate(P.chapters) if c is not cur], None)
        self.pos = A._Combo()
        v.addWidget(self.ch)
        v.addWidget(self.pos)
        self.ch.activated.connect(lambda _i: self._fill())
        self._fill()
        self.finish(v)
        self.resize(380, 150)

    def _fill(self):
        self.pos.clear()
        ch = self.P.chapter(self.ch.currentData())
        self.pos.addItem('放在末尾', -1)
        for i, s in enumerate(ch['scenes'] if ch else []):
            self.pos.addItem(f'放在 #{i + 1}「{M.trunc(self.P.scenes[s].get("title") or s, 16)}」之前', i)

    def value(self):
        return self.ch.currentData(), self.pos.currentData()


class SetupDialog(Dlg):
    """开场布置：背景、CG、本场景的角色实例（开场在场、横坐标、立绘、表情）；可以加角色、去掉没被动作用到的角色。"""

    def __init__(self, parent, P, sc):
        super().__init__(parent)
        self.P, self.sc = P, sc
        self.setWindowTitle(f'开场布置 · {sc.get("title") or sc["id"]}')
        v = QVBoxLayout(self)
        g = QGridLayout()
        self.bg = _combo(_with_current(graphic_opts(P, 'bg'), sc['setup'].get('bg'), '无'), sc['setup'].get('bg') or '')
        self.cg = _combo(_with_current(graphic_opts(P, 'cg'), sc['setup'].get('cg'), '无'), sc['setup'].get('cg') or '')
        g.addWidget(make_label('背景', 'key', px=12), 0, 0)
        g.addWidget(self.bg, 0, 1)
        g.addWidget(make_label('CG', 'key', px=12), 1, 0)
        g.addWidget(self.cg, 1, 1)
        v.addLayout(g)
        v.addWidget(make_label('角色（开场在场 · 横坐标 · 立绘 · 表情）', 'key', px=12))
        self.rows_box = QVBoxLayout()
        v.addWidget(_scroll(self.rows_box, 260), 1)
        add = QHBoxLayout()
        self.char = _combo([(c['id'], c['name']) for c in P.cast if c.get('bodies')], None)
        btn = CrystalButton('加这个角色')
        btn.clicked.connect(self._add)
        btn.setEnabled(bool(P.cast))
        add.addWidget(self.char, 1)
        add.addWidget(btn)
        v.addLayout(add)
        self.rows = []
        for a in sc['actors']:
            self._row(copy.deepcopy(a))
        self.finish(v)
        self.resize(560, 440)

    def _row(self, a):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        c = self.P.char(a.get('char')) or {}
        at = QCheckBox(c.get('name', a.get('key')))
        at.setChecked(bool(a.get('atStart')))
        x = _NoWheelSpin()
        x0 = int(a['x']) if M.is_num(a.get('x')) else 640
        x.setRange(min(-2000, x0), max(4000, x0))       # 已有的值超出范围时照原样显示（不悄悄夹到范围内再写回）
        x.setValue(x0)
        body = _combo(_with_current([(b['id'], b['label']) for b in c.get('bodies') or []], a.get('body')), a.get('body'))
        ex = _NoWheelSpin()
        e0 = a.get('expr') if M.is_int(a.get('expr')) else 0
        ex.setRange(0, max(999, e0))
        ex.setValue(e0)
        sz = CrystalButton('尺寸…')
        rm = CrystalButton('去掉')
        for wd in (at, x, body, ex, sz, rm):
            h.addWidget(wd)
        rec = {'a': a, 'w': w, 'at': at, 'x': x, 'body': body, 'expr': ex, 'x0': a.get('x'), 'body0': a.get('body')}
        rm.clicked.connect(lambda: self._remove(rec))
        sz.clicked.connect(lambda: self._size(rec))
        self.rows.append(rec)
        self.rows_box.addWidget(w)

    def _add(self):
        cid = self.char.currentData()
        c = self.P.char(cid)
        if not c:
            return
        keys = {r['a']['key'] for r in self.rows}
        key, n = cid, 2
        while key in keys or key in ('camera', 'stage', 'cgview', 'audio'):
            key, n = f'{cid}{n}', n + 1
        a = {'key': key, 'char': cid, 'body': None, 'x': 640, 'expr': 0, 'atStart': False, 'ov': {}, 'lock': False,
             'displayEvidence': None, 'nativeSize': None}
        set_body(self.P, a, c['bodies'][0]['id'])     # 新角色也按登记的原生证据（有才带）
        self._row(a)

    def _remove(self, rec):
        self.rows.remove(rec)
        rec['w'].deleteLater()

    def _size(self, rec):
        """这个角色的来源参数锁定与手动尺寸（ov）：在副本上改，确定后才记回这一行（随开场布置一起写入）；取消＝这一行不变。"""
        a = copy.deepcopy(rec['a'])
        nb = rec['body'].currentData()
        if nb != rec['body0']:                          # 已经选了新身体：按新身体的证据规则调尺寸
            set_body(self.P, a, nb)
        d = SizeDialog(self, self.P, a)
        while d.exec():
            why = d.apply(a)
            if not why:
                rec['a'] = a
                if nb != rec['body0']:
                    rec['body0'] = nb
                break
            d.show_error(why)
        d.deleteLater()

    def value(self):
        actors = []
        for r in self.rows:
            a = copy.deepcopy(r['a'])
            a['atStart'] = r['at'].isChecked()
            if not (M.is_num(r['x0']) and int(r['x0']) == r['x'].value()):
                a['x'] = r['x'].value()
            nb = r['body'].currentData()
            if nb != r['body0']:                      # 只有明确换了身体才同步锁定与原生证据
                set_body(self.P, a, nb)
            if not (M.is_int(a.get('expr')) and a['expr'] == r['expr'].value()):
                a['expr'] = r['expr'].value()
            actors.append(a)
        return {'bg': self.bg.currentData() or None, 'cg': self.cg.currentData() or None}, actors


class SizeDialog(Dlg):
    """来源参数锁定与手动尺寸（同现行 Studio：原作立绘只锁高度与景深；锁定时不能覆盖锁住的项，重新锁定＝去掉这些覆盖）。"""
    LABEL = (('bottomY', '底边 Y'), ('height', '高度'), ('depth', '景深 Z'))

    def __init__(self, parent, P, a):
        super().__init__(parent)
        self.setWindowTitle('尺寸')
        body = P.body(a.get('body')) or {}
        src, ov = body.get('src') or {}, a.get('ov') or {}
        self.lockf = ('height', 'depth') if body.get('ev') == 'native' else M.SRC_FIELDS
        self.touched = set()               # 作者动过的项（'lock' 或字段名）：只改这些，别的原样
        v = QVBoxLayout(self)
        self.lock = QCheckBox('锁定来源参数（防误改）')
        self.lock.setChecked(bool(a.get('lock')))
        v.addWidget(self.lock)
        g = QGridLayout()
        self.rows = {}
        for i, (f, lab) in enumerate(self.LABEL):
            chk = QCheckBox(f'覆盖{lab}')
            chk.setChecked(f in ov)
            ed = QLineEdit(M.fmt_val(ov[f]) if f in ov else M.fmt_val(src[f]) if M.is_num(src.get(f)) else '')
            g.addWidget(chk, i, 0)
            g.addWidget(ed, i, 1)
            g.addWidget(make_label(f'来源 {M.fmt_val(src.get(f, "—"))}', 'dim', px=11), i, 2)
            self.rows[f] = (chk, ed)
            chk.toggled.connect(lambda _c, ff=f: self.touched.add(ff))
            ed.textEdited.connect(lambda _t, ff=f, cc=chk: (self.touched.add(ff), cc.setChecked(True)))
        v.addLayout(g)
        self.lock.toggled.connect(self._relock)
        self._enable()
        self.finish(v)
        self.resize(380, 200)

    def _enable(self):
        """锁定时锁住的项不能改（只是不能改，已有的覆盖照样显示、照样保留）。"""
        for f, (chk, ed) in self.rows.items():
            on = not (self.lock.isChecked() and f in self.lockf)
            chk.setEnabled(on)
            ed.setEnabled(on)

    def _relock(self, on):
        """作者明确重新锁定＝去掉锁住的项的覆盖（同现行 Studio「恢复来源值并锁定」）；解锁不改任何值。"""
        self.touched.add('lock')
        if on:
            for f in self.lockf:
                chk = self.rows[f][0]
                if chk.isChecked():
                    chk.setChecked(False)
                    self.touched.add(f)
        self._enable()

    def apply(self, a):
        """只按动过的项改 a['ov'] / a['lock']；没动过的原样（值、类型都不变）。返回不能写入的原因（''＝已写入）。"""
        ov = dict(a.get('ov') or {})
        for f, (chk, ed) in self.rows.items():
            if f not in self.touched:
                continue
            if not chk.isChecked():
                ov.pop(f, None)
                continue
            t = ed.text().strip()
            if f in ov and t == M.fmt_val(ov[f]):
                continue                           # 显示的就是原来的值：原样保留
            try:
                x = float(t)
            except ValueError:
                return f'「{dict(self.LABEL)[f]}」要填数字'
            if x != x or x in (float('inf'), float('-inf')):
                return f'「{dict(self.LABEL)[f]}」要填数字'
            ov[f] = int(x) if x.is_integer() else x
        if 'ov' in a or ov:
            a['ov'] = ov
        if 'lock' in self.touched:
            a['lock'] = self.lock.isChecked()
        return ''


class ExitDialog(Dlg):
    """场景出口：顺序进入下一场景 / 跳转 / 玩家选 / 按路线标记 / 章节结束；衔接画面（不设置＝黑场 800 ms）。"""

    def __init__(self, parent, P, sc, caps=None):
        super().__init__(parent)
        self.P, self.sc = P, sc
        ex = sc.get('exit') or {'type': 'next'}
        self.setWindowTitle(f'出口 · {sc.get("title") or sc["id"]}')
        scenes = [(sid, f'{P.scene_tag(sid)} {P.scenes[sid].get("title") or ""}') for ch in P.chapters for sid in ch['scenes']]
        self.scenes = scenes
        v = QVBoxLayout(self)
        self.type = _combo(list(M.EXIT_TYPE.items()), ex.get('type'))
        v.addWidget(self.type)
        self.stack = QStackedWidget()
        v.addWidget(self.stack, 1)
        self.pages = {}
        for t in M.EXIT_TYPE:
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.setContentsMargins(0, 4, 0, 0)
            self.pages[t] = (w, lay)
            self.stack.addWidget(w)
        self.jump = _combo(_with_current(scenes, ex.get('target')), ex.get('target'))
        self.pages['jump'][1].addWidget(self.jump)
        self.pages['next'][1].addWidget(make_label('按章节里的顺序进入下一场景（本章最后一场＝章节结束）', 'dim', px=11, wrap=True))
        self.pages['end'][1].addWidget(make_label('章节在这里结束', 'dim', px=11))
        cl = self.pages['choice'][1]
        self.prompt = QLineEdit((ex.get('prompt') or '') if ex.get('type') == 'choice' else '')
        cl.addWidget(self.prompt)
        self.opt_box = QVBoxLayout()
        cl.addWidget(_scroll(self.opt_box, 200), 1)
        addo = CrystalButton('添加选项')
        addo.clicked.connect(lambda: self._opt({'label': f'选项 {len(self.opts) + 1}', 'target': scenes[0][0] if scenes else ''}))
        cl.addWidget(addo)
        self.opts = []
        for o in (ex.get('options') or []) if ex.get('type') == 'choice' else []:
            self._opt(copy.deepcopy(o))
        q = (ex.get('test') or {}) if ex.get('type') == 'condition' else {}
        dl = self.pages['condition'][1]
        row = QHBoxLayout()
        self.var = _combo([(k, d.get('name', k)) for k, d in P.variables.items()], q.get('variable'))
        self.cmp = _combo(list(M.CMP_OP.items()), q.get('op', 'eq'))
        self.cval = _NoWheelSpin()
        self.cval.setRange(M.VAR_INT_MIN, M.VAR_INT_MAX)
        self.bval = _combo([(True, 'true'), (False, 'false')], q.get('value') if isinstance(q.get('value'), bool) else True)
        if M.is_int(q.get('value')) and not isinstance(q.get('value'), bool):
            self.cval.setValue(q['value'])
        for wd in (self.var, self.cmp, self.cval, self.bval):
            row.addWidget(wd)
        dl.addLayout(row)
        self.then = _combo(_with_current(scenes, ex.get('then')), ex.get('then'))
        self.els = _combo(_with_current(scenes, ex.get('else')), ex.get('else'))
        dl.addWidget(make_label('满足时', 'key', px=12))
        dl.addWidget(self.then)
        dl.addWidget(make_label('否则', 'key', px=12))
        dl.addWidget(self.els)
        dl.addStretch(1)
        if not P.variables:
            dl.addWidget(make_label('工程里还没有路线标记：先在「路线标记…」里添加', 'warn', px=11, wrap=True))
        self.var.activated.connect(lambda _i: self._vt())
        self.type.activated.connect(lambda _i: self.stack.setCurrentWidget(self.pages[self.type.currentData()][0]))
        self.stack.setCurrentWidget(self.pages[self.type.currentData()][0])
        self._vt()
        # 衔接画面（exit.transition）：现有约定里的方式；原作遮罩＝已有的，加上输出目标已读到的遮罩目录（不另外读取）
        tx = ex.get('transition') if M.is_obj(ex.get('transition')) else None
        opts = [('', '衔接：不设置（黑场 800 ms）')] + [(t, f'衔接：{M.TX_LABEL[t]}') for t in M.TX_TYPES if t != 'mask']
        if tx and tx.get('type') == 'mask':
            opts.append(('mask', f'衔接：原作遮罩「{tx.get("mask")}」'))
        cat = ((caps or {}).get('tgt') or {}).get('cat') or {}
        for it in cat.get('items') or [] if cat.get('state') == 'ok' else []:
            if not (tx and tx.get('mask') == it['id']):
                opts.append((f'mask:{it["id"]}', f'衔接：原作遮罩「{it["label"]}」'))
        trow = QHBoxLayout()
        self.tx = _combo(opts, tx.get('type') if tx else '')
        self.txd = _NoWheelSpin()
        self.txd.setRange(M.TX_MIN, M.TX_MAX)
        self.txd.setSingleStep(100)
        self.txd.setSuffix(' ms')
        self.txd.setValue(tx['duration_ms'] if tx and M.is_int(tx.get('duration_ms')) and tx['duration_ms'] >= M.TX_MIN else 800)
        trow.addWidget(self.tx, 1)
        trow.addWidget(self.txd)
        v.addLayout(trow)
        self.tx.activated.connect(lambda _i: self.txd.setEnabled(self.tx.currentData() not in ('', 'cut')))
        self.txd.setEnabled(self.tx.currentData() not in ('', 'cut'))
        self.tx0 = copy.deepcopy(tx)
        self.finish(v)
        self.resize(540, 440)

    def _vt(self):
        ty = (self.P.variables.get(self.var.currentData()) or {}).get('type')
        self.cval.setVisible(ty != 'bool')
        self.bval.setVisible(ty == 'bool')

    def _opt(self, o):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        lab = QLineEdit(o.get('label', ''))
        tg = _combo(_with_current(self.scenes, o.get('target')), o.get('target'))
        fx = CrystalButton(f'标记（{len(o.get("effects") or [])}）')
        rm = CrystalButton('删除')
        for wd in (lab, tg, fx, rm):
            h.addWidget(wd)
        rec = {'o': o, 'w': w, 'label': lab, 'target': tg, 'fx': fx}
        rm.clicked.connect(lambda: (self.opts.remove(rec), w.deleteLater()))
        fx.clicked.connect(lambda: self._fx(rec))
        self.opts.append(rec)
        self.opt_box.addWidget(w)

    def _fx(self, rec):
        d = Dlg(self)
        d.setWindowTitle('选项的路线标记变化')
        v = QVBoxLayout(d)
        e = EffectsEdit(self.P, rec['o'].get('effects') or [])
        v.addWidget(e)
        d.finish(v)
        if d.exec():
            val = e.value()
            if val:
                rec['o']['effects'] = val
            elif rec['o'].get('effects'):         # 原来就是空数组＝原样（没改不算修改）
                rec['o'].pop('effects')
            rec['fx'].setText(f'标记（{len(val)}）')
        d.deleteLater()

    def value(self):
        t = self.type.currentData()
        ex = {'type': t}
        if t == 'jump':
            ex['target'] = self.jump.currentData()
        elif t == 'choice':
            ex['prompt'] = self.prompt.text()
            opts = []
            for r in self.opts:
                o = dict(r['o'])
                o['label'], o['target'] = r['label'].text(), r['target'].currentData()
                opts.append({k: o[k] for k in ('label', 'target', 'effects') if k in o})
            ex['options'] = opts
        elif t == 'condition':
            ty = (self.P.variables.get(self.var.currentData()) or {}).get('type')
            ex['test'] = {'variable': self.var.currentData(), 'op': self.cmp.currentData(),
                          'value': self.bval.currentData() if ty == 'bool' else self.cval.value()}
            ex['then'], ex['else'] = self.then.currentData(), self.els.currentData()
        tt = self.tx.currentData()
        if tt == 'mask':
            ex['transition'] = dict(self.tx0, duration_ms=self.txd.value())
        elif tt.startswith('mask:'):
            ex['transition'] = {'type': 'mask', 'duration_ms': self.txd.value(), 'mask': tt[5:]}
        elif tt:
            ex['transition'] = {'type': tt, 'duration_ms': 0 if tt == 'cut' else self.txd.value()}
        if self.tx0 is not None and ex.get('transition') == self.tx0:
            ex['transition'] = copy.deepcopy(self.tx0)
        return ex


class VarsDialog(Dlg):
    """路线标记：名称、类型（开关 / 整数）、初始值；添加 / 删除（被选项或出口用到的不能删，检查会写明）。"""

    def __init__(self, parent, P):
        super().__init__(parent)
        self.P = P
        self.setWindowTitle('路线标记')
        v = QVBoxLayout(self)
        self.box = QVBoxLayout()
        v.addWidget(_scroll(self.box, 300), 1)
        add = CrystalButton('添加路线标记')
        add.clicked.connect(self._add)
        v.addWidget(add)
        self.rows = []
        for k, d in P.variables.items():
            self._row(k, copy.deepcopy(d))
        self.finish(v)
        self.resize(520, 380)

    def _row(self, k, d):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        nm = QLineEdit(d.get('name', ''))
        ty = _combo(list(M.VAR_TYPE.items()), d.get('type', 'bool'))
        iv = _NoWheelSpin()
        iv.setRange(M.VAR_INT_MIN, M.VAR_INT_MAX)
        bv = _combo([(True, 'true'), (False, 'false')], d.get('initial') if isinstance(d.get('initial'), bool) else False)
        if M.is_int(d.get('initial')) and not isinstance(d.get('initial'), bool):
            iv.setValue(d['initial'])
        rm = CrystalButton('删除')
        for wd in (make_label(k, 'dim', px=11), nm, ty, iv, bv, rm):
            h.addWidget(wd)
        rec = {'k': k, 'd': d, 'w': w, 'name': nm, 'type': ty, 'iv': iv, 'bv': bv}

        def sync():
            b = ty.currentData() == 'bool'
            iv.setVisible(not b)
            bv.setVisible(b)
        ty.activated.connect(lambda _i: sync())
        sync()
        rm.clicked.connect(lambda: (self.rows.remove(rec), w.deleteLater()))
        self.rows.append(rec)
        self.box.addWidget(w)

    def _add(self):
        keys = {r['k'] for r in self.rows} | set(self.P.variables)
        n = 1
        while f'flag{n}' in keys:
            n += 1
        self._row(f'flag{n}', {'name': f'标记 {n}', 'type': 'bool', 'initial': False})

    def value(self):
        out = {}
        for r in self.rows:
            d = copy.deepcopy(r['d'])
            d['name'], d['type'] = r['name'].text().strip(), r['type'].currentData()
            d['initial'] = r['bv'].currentData() if d['type'] == 'bool' else r['iv'].value()
            out[r['k']] = d
        return out


class ProjectDialog(Dlg):
    """工程设置：标题、测试场景入口（已登记角色与素材的名称在「素材与角色…」里改）。"""

    def __init__(self, parent, P):
        super().__init__(parent)
        self.setWindowTitle('工程设置')
        v = QVBoxLayout(self)
        g = QGridLayout()
        self.title = QLineEdit(P.title)
        scenes = [(sid, f'{P.scene_tag(sid)} {P.scenes[sid].get("title") or ""}') for ch in P.chapters for sid in ch['scenes']]
        cur = P.data.get('cgTestSceneId')
        self.test = _combo(_with_current(scenes, cur, '无'), cur or '')
        g.addWidget(make_label('标题', 'key', px=12), 0, 0)
        g.addWidget(self.title, 0, 1)
        g.addWidget(make_label('测试场景入口', 'key', px=12), 1, 0)
        g.addWidget(self.test, 1, 1)
        v.addLayout(g)
        self.finish(v)
        self.resize(480, 160)

    def value(self):
        return self.title.text().strip(), self.test.currentData() or None


class NewProjectDialog(Dlg):
    def __init__(self, parent, P):
        super().__init__(parent)
        self.setWindowTitle('新建工程')
        v = QVBoxLayout(self)
        v.addWidget(make_label('标题', 'key', px=12))
        self.title = QLineEdit('新工程')
        v.addWidget(self.title)
        v.addWidget(make_label('母本游戏', 'key', px=12))
        self.source = _combo([(k, g['name']) for k, g in M.GAMES.items()], P.source if P else 'hoshi')
        v.addWidget(self.source)
        self.inherit = QCheckBox('沿用当前工程的角色与素材登记（立绘、原作背景 / CG、声音）')
        self.inherit.setChecked(bool(P))
        self.inherit.setEnabled(bool(P))
        v.addWidget(self.inherit)
        v.addWidget(make_label('不勾＝从空工程开始（素材之后用「管理… → 扫描 / 导入素材…」导入）', 'dim', px=11, wrap=True))
        self.finish(v)
        self.resize(420, 240)

    def value(self):
        return self.title.text().strip() or '新工程', self.source.currentData(), self.inherit.isChecked()

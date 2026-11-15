# -*- coding: utf-8 -*-
"""第十九阶段：文字引言、OP 影片、图片字幕 ED、场景中途的选项（分支）节拍的新建与编辑；节拍说明（check）与路线标记变化（effects）。

・字段与默认值按现行 Studio 的工程格式（desktop_model 的 INTRO_DEF / MOVIE_DEF / ED_DEF 与载入检查）；不放宽检查：
  写入在 desktop_edit.EditSession.commit_checked 里，写入后的整份工程跑载入检查，有新的错误就整次还原。
・影片只能选本工程里已经引用过的影片；ED 图片只能选已登记的原作背景 / CG（不导入、不扫描）。
・选项：提示、选项文字、出口（汇合到同一列后面的节拍 / 各自结束场景）；选项的添加、上移 / 下移、删除（删除前写明分支里有几拍）。
  分支里的节拍照旧用「＋ 台词 / ＋ 节拍」加在展开的分支末尾。
"""
from __future__ import annotations

import copy

from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLineEdit, QListWidget, QVBoxLayout, QWidget)

import desktop_actions as A
import desktop_model as M
from desktop_extra_actions import F, FieldForm, _NoWheelSpin, _with_current, graphic_opts
from desktop_theme import CrystalButton, make_label

NEW_KINDS = {'intro': '文字引言', 'movie': 'OP 影片', 'ed': '图片字幕 ED', 'choice': '选项（分支）'}
# 第三十四阶段：引言的原生呈现（后端契约 nativePresentation；textSpeed 不是毫秒，逐字间隔不会换算成它）
NATIVE_OPTS = (('', '未选（只预览）'), ('default', '原作样式 · 原作默认速度'), ('4000', '原作样式 · 逐字档 4000'))
NATIVE_VALUE = {'default': {'mode': 'original', 'textSpeed': None}, '4000': {'mode': 'original', 'textSpeed': 4000}}
INTRO_NOTE = '上面的逐字、淡入淡出与样式只用于预览；原生输出选「原作样式」时按原作的字号、布局与速度显示，两边不完全一样。'


def native_key(b):
    """引言节拍的原生呈现 → 表单的选项值（没选＝''；工程里有别的值时照原样显示为它自己）。"""
    v = b.get('nativePresentation')
    if v is None:
        return ''
    if M.is_obj(v) and v.get('mode') == 'original' and v.get('textSpeed') is None and 'textSpeed' in v:
        return 'default'
    if M.is_obj(v) and v.get('mode') == 'original' and v.get('textSpeed') == 4000:
        return '4000'
    return M.js_stringify(v)


def _pcombo():
    """对话框横排里的下拉：按内容宽度（desktop_actions._Combo 默认 Ignored，在横排里会被挤成 0）。"""
    from PySide6.QtWidgets import QSizePolicy
    c = A._Combo()
    c.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    return c


# ---------------------------------------------------------------- 新建
def new_beat(kind, new_id):
    """新节拍（字段顺序同现行 Studio）。选项的出口在放进场景之后由 set_merge 定。"""
    bid = new_id('b')
    if kind == 'intro':
        return dict({'id': bid, 'kind': 'intro', 'text': ''}, **copy.deepcopy(M.INTRO_DEF), actions=[])
    if kind == 'movie':
        return {'id': bid, 'kind': 'movie', 'actions': [], 'movie': None, 'dur': M.MOVIE_DEF['dur'], 'skippable': M.MOVIE_DEF['skippable']}
    if kind == 'ed':
        return {'id': bid, 'kind': 'ed', 'actions': [], 'image': None, 'mode': M.ED_DEF['mode'], 'dur': M.ED_DEF['dur']}
    return {'id': bid, 'kind': 'choice', 'prompt': '', 'actions': [],
            'options': [{'label': '选项 1', 'track_id': new_id('t'), 'beats': []},
                        {'label': '选项 2', 'track_id': new_id('t'), 'beats': []}],
            'merge': {'type': 'end'}}


def set_merge(P, sc, bid):
    """新选项的出口：同一列里后面有节拍＝汇合到它（位置一致），没有＝各自结束场景。"""
    h = P.beat_home(sc, bid)
    nxt = h['arr'][h['i'] + 1] if h and h['i'] + 1 < len(h['arr']) else None
    h['arr'][h['i']]['merge'] = {'type': 'beat', 'target': nxt['id']} if M.is_obj(nxt) else {'type': 'end'}


# ---------------------------------------------------------------- 表单
def _movie_refs(P):
    """本工程里已经引用过的影片（不导入新影片）：{键: (引用, 名称)}。"""
    out = {}
    for sc in P.scenes.values():
        for b, *_ in P.each_beat(sc):
            m = b.get('movie') if b.get('kind') == 'movie' else None
            if M.is_obj(m):
                out.setdefault(M.js_stringify(m), (m, str(m.get('resource'))))
    return out


def form_for(P, sc, b):
    k = b['kind']
    if k == 'intro':
        vals = {f: b.get(f) for f in ('text', 'fadeInMs', 'holdMs', 'fadeOutMs', 'waitClick', 'align', 'color')}
        vals['fontSize'] = b.get('fontSize', 36)
        vals['charIntervalMs'] = b.get('charIntervalMs', 0)
        vals['native'] = native_key(b)
        return [F('text', '文字', 'text', h=96),
                F('charIntervalMs', '逐字', 'int', lo=0, hi=M.INTRO_CHAR_MAX, step=5, suffix=' ms／字'),
                F('fadeInMs', '淡入', 'int', lo=0, hi=M.INTRO_FADE_MAX, step=100, suffix=' ms'),
                F('holdMs', '停留', 'int', lo=0, hi=M.INTRO_HOLD_MAX, step=100, suffix=' ms'),
                F('fadeOutMs', '淡出', 'int', lo=0, hi=M.INTRO_FADE_MAX, step=100, suffix=' ms'),
                F('waitClick', '', 'check', text='等玩家点击'), F('align', '对齐', 'combo', opts=[('center', '居中'), ('left', '左对齐')]),
                F('color', '颜色', 'line'), F('fontSize', '字号', 'int', lo=M.INTRO_SIZE_MIN, hi=M.INTRO_SIZE_MAX),
                F('native', '原生呈现', 'combo', opts=list(NATIVE_OPTS))], vals
    if k == 'movie':
        refs = _movie_refs(P)
        cur = M.js_stringify(b['movie']) if M.is_obj(b.get('movie')) else ''
        opts = [('', '还没选影片')] + [(key, nm) for key, (_m, nm) in refs.items()]
        return [F('movie', '影片', 'combo', opts=opts), F('dur', '时长', 'int', lo=M.MOVIE_DUR_MIN, hi=2000000000, step=1000, suffix=' ms'),
                F('skippable', '', 'check', text='允许跳过')], {'movie': cur, 'dur': b.get('dur'), 'skippable': b.get('skippable')}
    if k == 'ed':
        opts = [(v, lab) for v, lab in graphic_opts(P, 'bg') + graphic_opts(P, 'cg') if v in P.external_graphics]
        return [F('image', '图片', 'combo', opts=_with_current(opts, b.get('image'), '还没选图片')),
                F('mode', '方式', 'combo', opts=list(M.ED_MODE.items())),
                F('dur', '时长', 'int', lo=M.ED_DUR_MIN, hi=M.ED_DUR_MAX, step=500, suffix=' ms')], \
            {'image': b.get('image') or '', 'mode': b.get('mode'), 'dur': b.get('dur')}
    if k == 'choice':
        fields = [F('prompt', '提示', 'line')]
        vals = {'prompt': b.get('prompt')}
        for i, o in enumerate(b.get('options') or []):
            fields.append(F(f'opt:{i}', f'选项 {i + 1}', 'line'))
            vals[f'opt:{i}'] = o.get('label') if M.is_obj(o) else ''
        if M.is_track_choice(b):
            h = P.beat_home(sc, b['id'])
            later = h['arr'][h['i'] + 1:] if h else []
            opts = [('end', '各自结束场景')] + [(f'beat:{x["id"]}', f'汇合到节拍 {P.beat_label(sc, x["id"])}') for x in later if M.is_obj(x)]
            m = b.get('merge') or {}
            fields.append(F('merge', '出口', 'combo', opts=opts))
            vals['merge'] = 'end' if m.get('type') == 'end' else f'beat:{m.get("target")}'
        return fields, vals
    return [], {}


def make_form(P, sc, b):
    fields, vals = form_for(P, sc, b)
    note = INTRO_NOTE if b['kind'] == 'intro' else ''
    return FieldForm('', fields, vals, tag='beat', note=note) if fields else None


def beat_edit_fn(P, b, edits):
    """表单的修改 → commit_checked 用的 fn(sc)（按节拍 ID 找到再改，只改这些字段，其他字段与未知字段原样）。"""
    bid, kind = b['id'], b['kind']
    refs = _movie_refs(P) if kind == 'movie' else {}

    def fn(sc):
        x = P.beat(sc, bid)
        if x is None:
            return False
        for k, v in edits.items():
            if k == '_kind':
                continue
            if k.startswith('opt:'):
                x['options'][int(k[4:])]['label'] = v
            elif k == 'merge':
                x['merge'] = {'type': 'end'} if v == 'end' else {'type': 'beat', 'target': v[5:]}
            elif k == 'movie':
                x['movie'] = copy.deepcopy(refs[v][0]) if v else None
            elif k == 'image':
                x['image'] = v or None
            elif k == 'native':               # 原生呈现：明确选了才写；选「只预览」＝去掉（不替作者迁移）
                if v in NATIVE_VALUE:
                    x['nativePresentation'] = dict(NATIVE_VALUE[v])
                else:
                    x.pop('nativePresentation', None)
            else:
                x[k] = v
    return fn


# ---------------------------------------------------------------- 选项的整理（添加 / 上移 / 下移 / 删除）
def option_fn(P, bid, op, k, new_id=None):
    def fn(sc):
        x = P.beat(sc, bid)
        if x is None or x.get('kind') != 'choice' or not isinstance(x.get('options'), list):
            return False
        opts = x['options']
        if op == 'add':
            n = len(opts) + 1
            opts.append({'label': f'选项 {n}', 'track_id': new_id('t'), 'beats': []} if M.is_track_choice(x)
                        else {'label': f'选项 {n}', 'lines': []})
        elif op in ('up', 'down'):
            j = k + (-1 if op == 'up' else 1)
            if not (0 <= k < len(opts) and 0 <= j < len(opts)):
                return False
            opts[k], opts[j] = opts[j], opts[k]
        elif op == 'del':
            if len(opts) <= 1 or not 0 <= k < len(opts):
                return False
            del opts[k]
    return fn


def option_summary(o):
    n = len(o.get('beats') or []) if M.is_obj(o) and isinstance(o.get('beats'), list) else len(o.get('lines') or []) if M.is_obj(o) else 0
    return f'选项「{M.trunc(o.get("label", ""), 12)}」与分支里的 {n} 拍' if n else f'选项「{M.trunc(o.get("label", ""), 12)}」（分支是空的）'


# ---------------------------------------------------------------- 路线标记变化（effects）
class EffectsEdit(QWidget):
    """路线标记变化的列表：已有的每一条一行，下面选标记 / 设为或增减 / 值，「添加」「删除选中」。"""

    def __init__(self, P, effects):
        super().__init__()
        self.P, self.items = P, [copy.deepcopy(e) for e in effects or []]
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        self.list = QListWidget()
        self.list.setMaximumHeight(96)
        v.addWidget(self.list)
        row = QHBoxLayout()
        self.var, self.op, self.val = _pcombo(), _pcombo(), _NoWheelSpin()
        self.bval = _pcombo()
        self.bval.addItem('true', True)
        self.bval.addItem('false', False)
        self.val.setRange(M.VAR_INT_MIN, M.VAR_INT_MAX)
        for vid, d in P.variables.items():
            self.var.addItem(f'{d.get("name", vid)}（{M.VAR_TYPE.get(d.get("type"), "?")}）', vid)
        self.var.activated.connect(lambda _i: self._sync())
        add, rm = CrystalButton('添加'), CrystalButton('删除选中')
        add.clicked.connect(self._add)
        rm.clicked.connect(self._remove)
        for w in (self.var, self.op, self.val, self.bval, add, rm):
            row.addWidget(w)
        v.addLayout(row)
        self.note = make_label('' if P.variables else '工程里还没有路线标记：先在「章节与场景 ▸ 路线标记…」里添加', 'dim', px=11, wrap=True)
        v.addWidget(self.note)
        add.setEnabled(bool(P.variables))
        self._sync()
        self._fill()

    def _sync(self):
        ty = (self.P.variables.get(self.var.currentData()) or {}).get('type')
        self.op.clear()
        for o in (('set',) if ty == 'bool' else ('set', 'add')):
            self.op.addItem(M.FX_OP[o], o)
        self.val.setVisible(ty != 'bool')
        self.bval.setVisible(ty == 'bool')

    def _fill(self):
        self.list.clear()
        for e in self.items:
            self.list.addItem(self.P.effects_text([e]) if M.is_obj(e) else M.fmt_val(e))

    def _add(self):
        vid = self.var.currentData()
        ty = (self.P.variables.get(vid) or {}).get('type')
        if not vid:
            return
        self.items.append({'variable': vid, 'op': self.op.currentData(), 'value': self.bval.currentData() if ty == 'bool' else self.val.value()})
        self._fill()

    def _remove(self):
        i = self.list.currentRow()
        if 0 <= i < len(self.items):
            del self.items[i]
            self._fill()

    def value(self):
        return copy.deepcopy(self.items)


class MetaDialog(QDialog):
    """节拍说明（check）与这一拍的路线标记变化（effects）。确定＝交给主窗口写入（一条撤销记录）；取消＝不改。"""

    def __init__(self, parent, P, b):
        super().__init__(parent)
        self.setWindowTitle(f'节拍 {P.beat_label(P.scenes[parent.scene_id], b["id"])} · 说明与路线标记' if hasattr(parent, 'scene_id') else '节拍说明与路线标记')
        v = QVBoxLayout(self)
        v.addWidget(make_label('节拍说明（作者备注，不显示在游戏里）', 'key', px=12))
        self.check = QLineEdit(b.get('check') or '')
        v.addWidget(self.check)
        v.addWidget(make_label('这一拍的路线标记变化', 'key', px=12))
        self.fx = EffectsEdit(P, b.get('effects') or [])
        v.addWidget(self.fx)
        _finish(self, v)
        self.resize(460, 320)

    def result_value(self):
        return {'check': self.check.text(), 'effects': self.fx.value()}


def _finish(dlg, v):
    """对话框底部：写入被拒绝时的原因（输入留着）＋ 确定 / 取消。"""
    from PySide6.QtCore import Qt
    dlg.err = make_label('', 'err', px=11, wrap=True)
    dlg.err.setTextFormat(Qt.TextFormat.PlainText)
    dlg.err.hide()
    v.addWidget(dlg.err)
    bb = QDialogButtonBox()
    bb.addButton('确定', QDialogButtonBox.ButtonRole.AcceptRole)
    bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)
    v.addWidget(bb)

    def show_error(why):
        dlg.err.setText(f'没有写入：{why}' if why else '')
        dlg.err.setVisible(bool(why))
    dlg.show_error = show_error


class OptionFxDialog(QDialog):
    """一个选项的路线标记变化（选了这个选项时）。"""

    def __init__(self, parent, P, o):
        super().__init__(parent)
        self.setWindowTitle(f'选项「{M.trunc(o.get("label", ""), 16)}」的路线标记')
        v = QVBoxLayout(self)
        self.fx = EffectsEdit(P, o.get('effects') or [])
        v.addWidget(self.fx)
        _finish(self, v)
        self.resize(460, 240)

    def result_value(self):
        return self.fx.value()


class LinesDialog(QDialog):
    """旧格式选项（选项后只接台词）的台词：说话人＋正文，可以添加 / 删除 / 上移。不在这里转换格式。"""

    def __init__(self, parent, P, sc, o):
        super().__init__(parent)
        self.P = P
        self.setWindowTitle(f'选项「{M.trunc(o.get("label", ""), 16)}」的台词')
        sps = [(s, P.speaker_name(s)) for s in M.SPEAKER_FIXED] + [(c['id'], c['name']) for c in P.cast]
        self.sps = sps
        v = QVBoxLayout(self)
        self.box = QVBoxLayout()
        from PySide6.QtWidgets import QScrollArea
        host = QWidget()
        host.setLayout(self.box)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setWidget(host)
        sa.setMaximumHeight(300)
        v.addWidget(sa, 1)
        add = CrystalButton('添加一句')
        add.clicked.connect(lambda: self._row({'speaker': 'narration', 'text': ''}))
        v.addWidget(add)
        self.rows = []
        for ln in o.get('lines') or []:
            self._row(copy.deepcopy(ln) if M.is_obj(ln) else {'speaker': 'narration', 'text': ''})
        _finish(self, v)
        self.resize(520, 380)

    def _row(self, ln):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        sp = _pcombo()
        for s, lab in _with_current(self.sps, ln.get('speaker')):
            sp.addItem(lab, s)
        sp.setCurrentIndex(max(0, sp.findData(ln.get('speaker'))))
        tx = QLineEdit(ln.get('text') or '')
        up, rm = CrystalButton('上移'), CrystalButton('删除')
        for wd in (sp, tx, up, rm):
            h.addWidget(wd)
        h.setStretch(1, 1)
        rec = {'ln': ln, 'w': w, 'sp': sp, 'tx': tx}
        rm.clicked.connect(lambda: (self.rows.remove(rec), w.deleteLater()))
        up.clicked.connect(lambda: self._up(rec))
        self.rows.append(rec)
        self.box.addWidget(w)

    def _up(self, rec):
        i = self.rows.index(rec)
        if i > 0:
            self.rows[i - 1], self.rows[i] = self.rows[i], self.rows[i - 1]
            self.box.removeWidget(rec['w'])
            self.box.insertWidget(i - 1, rec['w'])

    def result_value(self):
        out = []
        for r in self.rows:
            ln = dict(r['ln'])
            ln['speaker'], ln['text'] = r['sp'].currentData(), r['tx'].text()
            out.append(ln)
        return out


def option_fx_fn(P, bid, k, effects):
    def fn(sc):
        x = P.beat(sc, bid)
        if x is None or not 0 <= k < len(x.get('options') or []):
            return False
        o = x['options'][k]
        if effects:
            o['effects'] = effects
        elif o.get('effects'):          # 原来有标记、现在都删了＝去掉；原来就是空数组＝原样（不算修改）
            o.pop('effects')
    return fn


def lines_fn(P, bid, k, lines):
    def fn(sc):
        x = P.beat(sc, bid)
        if x is None or not 0 <= k < len(x.get('options') or []) or not isinstance(x['options'][k].get('lines'), list):
            return False
        x['options'][k]['lines'] = lines
    return fn


def expand_fn(P, bid, new_id):
    """「展开为分支」（作者明确选了才做）：旧格式选项的每一句台词变成分支里的台词节拍（新 ID），选项文字、说话人、正文、
    选项的路线标记保留；出口＝汇合到同一列的下一拍（没有＝各自结束场景）。一条撤销记录。"""
    def fn(sc):
        x = P.beat(sc, bid)
        if (x is None or x.get('kind') != 'choice' or M.is_track_choice(x)
                or not all(M.is_obj(o) and isinstance(o.get('lines'), list) for o in x.get('options') or [])):
            return False
        opts = []
        for o in x['options']:
            beats = []
            for ln in o['lines']:
                nb = {'id': new_id('b'), 'kind': 'line', 'speaker': ln.get('speaker'), 'text': ln.get('text'), 'actions': []}
                nb.update({k2: copy.deepcopy(v2) for k2, v2 in ln.items() if k2 not in ('speaker', 'text')})
                beats.append(nb)
            no = {'label': o['label'], 'track_id': new_id('t'), 'beats': beats}
            if 'effects' in o:
                no['effects'] = o['effects']
            opts.append(no)
        x['options'] = opts
        set_merge(P, sc, bid)
    return fn


def meta_fn(P, bid, value):
    """说明清空＝去掉 check、路线标记都删了＝去掉 effects。原来就是空的（null、空文字、空数组）原样保留：没改就不算修改。只改这两项。"""
    def fn(sc):
        x = P.beat(sc, bid)
        if x is None:
            return False
        if value['check'].strip():
            x['check'] = value['check']
        elif M.is_str(x.get('check')) and x['check'].strip():
            x.pop('check')
        if value['effects']:
            x['effects'] = value['effects']
        elif x.get('effects'):
            x.pop('effects')
    return fn


# ---------------------------------------------------------------- 第二十阶段：选择 OP 影片（目录一页一页读；点一项才读资料；资料对上才可以选）
class MovieDialog(QDialog):
    """来源 / 查询 / 列表 / 下一页；点一项读它的资料（movie-info），资料与条目一致才可以「选择」。
    只读 GET（desktop_assets.MovieReader）；关闭后进行中的读取不再采用；不读影片文件、不导入、不复制。"""

    def __init__(self, parent, P, b, mv, port, autostart=True):
        super().__init__(parent)
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QCheckBox
        import desktop_assets as DA
        self.DA, self.P, self.mv = DA, P, mv
        self.reader = DA.MovieReader(port, self)
        self.reader.done.connect(self._done)
        self.seq_cat = self.seq_info = 0
        self.page = self.pick = self.info = None
        self.setWindowTitle('选择 OP 影片')
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.src = _pcombo()
        for sid, nm, _ar in mv.get('sources') or []:
            self.src.addItem(nm, sid)
        cur = b.get('movie').get('source') if M.is_obj(b.get('movie')) else None
        self.src.setCurrentIndex(max(0, self.src.findData(cur or P.source)))
        self.q = QLineEdit()
        self.q.setPlaceholderText('查找（文件名）')
        find = CrystalButton('查找')
        row.addWidget(self.src)
        row.addWidget(self.q, 1)
        row.addWidget(find)
        v.addLayout(row)
        st = QHBoxLayout()
        self.status = make_label('', 'dim', px=11, wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.again = CrystalButton('重新读取')
        st.addWidget(self.status, 1)
        st.addWidget(self.again)
        v.addLayout(st)
        self.list = QListWidget()
        self.list.setMinimumHeight(180)
        self.list.setMaximumHeight(240)
        v.addWidget(self.list)
        self.more = CrystalButton('下一页')
        self.more.hide()
        v.addWidget(self.more)
        self.detail = make_label('', 'dim', px=11, wrap=True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.detail)
        self.usedur = QCheckBox('按影片长度设时长')
        self.usedur.setChecked(True)
        v.addWidget(self.usedur)
        self.err = make_label('', 'err', px=11, wrap=True)
        self.err.setTextFormat(Qt.TextFormat.PlainText)
        self.err.hide()
        v.addWidget(self.err)
        bb = QDialogButtonBox()
        self.ok = bb.addButton('选择', QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        self.ok.setEnabled(False)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.src.activated.connect(lambda _i: self._catalog(0))
        find.clicked.connect(lambda: self._catalog(0))
        self.q.returnPressed.connect(lambda: self._catalog(0))
        self._off = 0                       # 这一页请求的 offset（按固定页宽 MV_PAGE 前进，同现行 Studio）
        self.again.clicked.connect(lambda: self._catalog(self._off))
        self.more.clicked.connect(lambda: self._catalog(self._next_off()))
        self.list.currentRowChanged.connect(self._choose)
        self.resize(520, 460)
        if not mv.get('ok') or not self.src.count():
            self.status.setText(mv.get('why') or '没有可用的来源')
            self.again.setEnabled(False)
        elif autostart:
            self._catalog(0)

    def show_error(self, why):
        self.err.setText(f'没有写入：{why}' if why else '')
        self.err.setVisible(bool(why))

    def _catalog(self, offset):
        src = self.src.currentData()
        if not src or not self.mv.get('ok'):
            return
        from urllib.parse import quote
        self.page = self.pick = self.info = None
        self.list.blockSignals(True)
        self.list.clear()
        self.list.blockSignals(False)
        self.more.hide()
        self.ok.setEnabled(False)
        self.detail.setText('')
        self.status.setText('正在读取影片目录…')
        self._off = max(0, offset)
        q = self.q.text().strip()[:64]
        self._want = (src, q)
        self.seq_cat = self.reader.get('cat', f'source={quote(src, safe="")}&q={quote(q, safe="")}&offset={max(0, offset)}&limit={self.DA.MV_PAGE}')

    def _next_off(self):
        """下一页＝这一页的 offset（请求的与回应的取大者）＋固定页宽：过滤掉的、重复的、空的页都不会停在原地。"""
        return max(self._off, (self.page or {}).get('offset', 0)) + self.DA.MV_PAGE

    def _choose(self, i):
        items = (self.page or {}).get('items') or []
        if not 0 <= i < len(items):
            return
        self.pick, self.info = items[i], None
        self.ok.setEnabled(False)
        self.detail.setText('正在读取影片资料…')
        self.seq_info = self.reader.get('info', self.DA.movie_query(self.pick))

    def _done(self, seq, kind, j, why):
        if kind == 'cat' and seq == self.seq_cat:
            page = self.DA.movie_page(j, self._want[0]) if j is not None else None
            if page is None:
                self.status.setText(f'读不到影片目录：{why or "格式与约定不一致"}')
                return
            self.page = page
            for x in page['items']:
                self.list.addItem(str(x['resource']).split('/')[-1])
            self.status.setText(f'共 {page["total"]} 个 · 这一页可选 {len(page["items"])} 个')
            self.more.setVisible(self._next_off() < page['total'])
        elif kind == 'info' and seq == self.seq_info and self.pick is not None:
            info = self.DA.movie_info(j, self.pick) if j is not None else None
            if info is None:
                self.detail.setText(f'读不到影片资料：{why or "资料与所选的条目不一致"}（不能选）')
                return
            self.info = info
            d = info['duration_ms']
            size = f' · {info["width"]}×{info["height"]}' if info['width'] and info['height'] else ''
            self.detail.setText(f'{self.pick["resource"]}{size}' + (f' · {d / 1000:.1f} 秒' if d else ' · 时长未知'))
            self.ok.setEnabled(True)

    def result_value(self):
        """{'ref', 'dur'（不改＝None）, 'src': (ID, 名称, archive)}；资料还没对上＝None（不伪造引用）。"""
        if self.pick is None or self.info is None:
            return None
        ref = {'source': self.pick['source'], 'resource': self.pick['resource'], 'file_identity': self.pick['file_identity']}
        if M.mv_ref_problem(ref):
            return None
        d = self.info['duration_ms']
        s = next((x for x in self.mv.get('sources') or [] if x[0] == ref['source']), (ref['source'], ref['source'], ''))
        return {'ref': ref, 'dur': d if self.usedur.isChecked() and M.mv_dur_ok(d) else None, 'src': s}

    def shutdown(self):
        """对话框最后关闭时（主窗口在 deleteLater 之前调用）：进行中的读取作废，之后到达的回应不再采用。"""
        self.reader.close()


def movie_fn(P, sid, bid, v):
    """一次写入（整份快照，一条撤销记录）：这一拍的 movie 引用（与按影片长度的时长）；来源还没登记才在 externalSources 里登记
    （名称 / archive 取自后端的来源说明；已有的来源原样，不覆盖它的字段）。"""
    def fn(d):
        sc = d['scenes'].get(sid)
        t = P.beat(sc, bid) if sc else None
        if t is None or t.get('kind') != 'movie':
            return False
        sid_, name, archive = v['src']
        xs = d.setdefault('externalSources', {})
        if sid_ not in xs:
            xs[sid_] = {'name': name or sid_, 'archive': archive or ''}
        t['movie'] = dict(v['ref'])
        if v['dur'] is not None:
            t['dur'] = v['dur']
    return fn

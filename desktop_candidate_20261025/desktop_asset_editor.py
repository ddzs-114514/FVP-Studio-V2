# -*- coding: utf-8 -*-
"""第二十阶段：已登记的角色与素材的本地编辑（「管理… → 素材与角色…」）。

・只改工程里已经登记的条目：角色的名称与颜色、立绘名称、原作背景 / CG 的显示方式、声音与外部来源的名称；
  没被任何地方用到的条目可以删除（只删登记，不删文件）。被用到的写明是谁在用，不顺手改写别处的引用。
・证据字段（档案、资源名、指纹、画布、原生尺寸）不在这里改，也不导入、不扫描新素材。
・确定后由主窗口整份写入（载入检查不放宽；一条撤销记录）；被拒绝时原因留在对话框里。
・第二十二阶段：角色的「原作人物」（desktop_speakers：从后端名单选、或解除关联；写进这里的草稿，与其他修改一起确定）；
  声音条目可以试听（desktop_media）。
"""
from __future__ import annotations

import copy

from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget
from PySide6.QtCore import Qt

import desktop_actions as A
import desktop_media as MED
import desktop_model as M
import desktop_speakers as SP
from desktop_structure import Dlg
from desktop_theme import CrystalButton, make_label

KEYS = ('cast', 'externalGraphics', 'audioAssets', 'externalSources')
ROLE = Qt.ItemDataRole.UserRole


def refs(P, kind, key):
    """这个登记条目被谁用到：[说明]（最多几条）。kind：char / body / gx / audio / source。"""
    out = []

    def add(s):
        if s not in out:
            out.append(s)
    for sid, sc in P.scenes.items():
        tag = f'场景「{sc.get("title") or sid}」'
        st = sc.get('setup') or {}
        if kind == 'char' and any(a.get('char') == key for a in sc['actors']):
            add(f'{tag}的角色')
        if kind == 'body' and any(a.get('body') == key for a in sc['actors']):
            add(f'{tag}的角色立绘')
        if kind == 'gx' and key in (st.get('bg'), st.get('cg')):
            add(f'{tag}的开场布置')
        for b, *_ in P.each_beat(sc):
            if kind == 'char' and (b.get('speaker') == key or any(
                    M.is_obj(ln) and ln.get('speaker') == key for o in b.get('options') or [] if M.is_obj(o) for ln in o.get('lines') or [])):
                add(f'{tag}的台词说话人')
            if kind == 'audio' and M.is_obj(b.get('voice')) and b['voice'].get('asset') == key:
                add(f'{tag}的配音')
            if kind == 'gx' and b.get('image') == key:
                add(f'{tag}的 ED 图片')
            if kind == 'source' and M.is_obj(b.get('movie')) and b['movie'].get('source') == key:
                add(f'{tag}的 OP 影片')
            for a in b['actions']:
                q = a.get('p') if M.is_obj(a) and M.is_obj(a.get('p')) else {}
                if (kind == 'body' and a.get('type') == 'swap' and q.get('body') == key) or \
                        (kind == 'gx' and a.get('type') in ('bg', 'cg') and key in (q.get('bg'), q.get('cg'))) or \
                        (kind == 'audio' and a.get('type') in ('bgm', 'se') and q.get('asset') == key):
                    add(f'{tag}的动作')
        if len(out) >= 3:
            break
    if kind == 'source':
        if any(M.is_obj(d) and d.get('source') == key for d in P.external_graphics.values()):
            add('原作背景 / CG 的登记')
        for c in P.cast:
            if any(M.is_obj(b.get('ext')) and b['ext'].get('source') == key for b in c['bodies']):
                add(f'角色「{c.get("name")}」的立绘')
            if M.is_obj(c.get('nativeSpeaker')) and c['nativeSpeaker'].get('source') == key:
                add(f'角色「{c.get("name")}」的原作人物')
    if kind == 'char':
        c = P.char(key)
        for b in (c or {}).get('bodies') or []:
            out += [r for r in refs(P, 'body', b['id']) if r not in out]
    return out[:3]


class AssetDialog(Dlg):
    """左边是条目列表（角色 / 立绘 / 原作背景·CG / 声音 / 来源），右边只显示选中条目能改的字段。"""

    def __init__(self, parent, P, ns=None, port=None, keep=None, loader=None):
        super().__init__(parent)
        self.P, self.ns, self.port, self.loader = P, ns or {'ok': False, 'sources': []}, port, loader
        self.d = {k: copy.deepcopy(P.data[k]) for k in KEYS if k in P.data}
        self.setWindowTitle('素材与角色')
        v = QVBoxLayout(self)
        h = QHBoxLayout()
        self.list = QListWidget()
        self.list.setMinimumWidth(230)
        self.list.setMaximumHeight(340)
        h.addWidget(self.list, 1)
        self.side = QVBoxLayout()
        host = QWidget()
        host.setLayout(self.side)
        host.setMinimumWidth(280)
        h.addWidget(host, 1)
        v.addLayout(h)
        self.list.currentItemChanged.connect(lambda cur, _p: self._show(cur))
        self._fill(keep)                         # 从主窗口带来的当前角色（选中台词的说话人 / 选中动作的角色）
        self.finish(v)
        self.resize(620, 430)

    # ---- 列表
    def _fill(self, keep=None):
        self.list.clear()

        def item(text, kind, key, extra=None):
            it = QListWidgetItem(text)
            it.setData(ROLE, (kind, key, extra))
            self.list.addItem(it)
            if keep == (kind, key):
                self.list.setCurrentItem(it)
        for c in self.d.get('cast') or []:
            item(f'角色 · {c.get("name") or c["id"]}', 'char', c['id'])
            for b in c.get('bodies') or []:
                item(f'　立绘 · {b.get("label") or b["id"]}', 'body', b['id'], c['id'])
        for k, g in (self.d.get('externalGraphics') or {}).items():
            item(f'{"背景" if g.get("category") == "background" else "CG"} · {g.get("resource") or k}', 'gx', k)
        for k, a in (self.d.get('audioAssets') or {}).items():
            item(f'{M.AU_KIND.get(a.get("kind"), "声音")} · {a.get("name") or k}', 'audio', k)
        for k, s in (self.d.get('externalSources') or {}).items():
            item(f'来源 · {s.get("name") or k}', 'source', k)
        if self.list.currentRow() < 0 and self.list.count():
            self.list.setCurrentRow(0)

    def _obj(self, kind, key, extra):
        if kind == 'char':
            return next((c for c in self.d['cast'] if c['id'] == key), None)
        if kind == 'body':
            c = next((c for c in self.d['cast'] if c['id'] == extra), None)
            return next((b for b in (c or {}).get('bodies') or [] if b['id'] == key), None)
        return (self.d.get({'gx': 'externalGraphics', 'audio': 'audioAssets', 'source': 'externalSources'}[kind]) or {}).get(key)

    # ---- 右边：选中条目能改的字段
    def _show(self, it):
        while self.side.count():
            w = self.side.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        if it is None:
            return
        kind, key, extra = it.data(ROLE)
        o = self._obj(kind, key, extra)
        if o is None:
            return
        box = QWidget()
        g = QGridLayout(box)
        g.setContentsMargins(0, 0, 0, 0)
        fields = {'char': [('name', '名称'), ('color', '颜色'), ('hair', '发色'), ('eye', '瞳色')], 'body': [('label', '名称')],
                  'audio': [('name', '名称')], 'source': [('name', '名称')]}.get(kind, [])
        for i, (f, lab) in enumerate(fields):
            e = QLineEdit(str(o.get(f, '')))
            e.textEdited.connect(lambda t, oo=o, ff=f: self._set(oo, ff, t))
            g.addWidget(make_label(lab, 'key', px=12), i, 0)
            g.addWidget(e, i, 1)
        if kind == 'gx':
            c = A._Combo()
            for k2, lab in M.GX_FIT.items():
                c.addItem(lab, k2)
            c.setCurrentIndex(max(0, c.findData(o.get('fit'))))
            c.activated.connect(lambda _i, oo=o, cc=c: oo.__setitem__('fit', cc.currentData()))
            g.addWidget(make_label('显示方式', 'key', px=12), 0, 0)
            g.addWidget(c, 0, 1)
        self.side.addWidget(box)
        if kind == 'char':
            self._speaker_row(o)
        if kind == 'audio':
            self.side.addWidget(MED.ListenButton(lambda oo=o: oo))
        why = self._del_why(kind, key, extra)
        rm = CrystalButton('删除这个登记')
        rm.setEnabled(not why)
        rm.clicked.connect(lambda: self._delete(kind, key, extra))
        self.side.addWidget(rm)
        if why:
            self.side.addWidget(make_label(why, 'dim', px=11, wrap=True))
        self.side.addStretch(1)

    def _speaker_row(self, c):
        """原作人物：现在的关联＋「选择…」/「解除关联」（只改草稿；确定时与其他修改一起写入）。"""
        r = c.get('nativeSpeaker') if M.is_obj(c.get('nativeSpeaker')) else None
        self.side.addWidget(make_label(f'原作人物：{r["name"]}' if r else '原作人物：未关联', 'key', px=12, wrap=True))
        row = QHBoxLayout()
        pick = CrystalButton('选择…')
        pick.clicked.connect(lambda: self._pick_speaker(c['id']))
        row.addWidget(pick)
        if r:
            drop = CrystalButton('解除关联')
            drop.clicked.connect(lambda: (c.pop('nativeSpeaker', None), self._fill(keep=('char', c['id']))))
            row.addWidget(drop)
        row.addStretch(1)
        host = QWidget()
        host.setLayout(row)
        self.side.addWidget(host)

    def _pick_speaker(self, cid):
        dlg = SP.SpeakerDialog(self, self.d['cast'], cid, self.ns, self.port, self.P.source, loader=self.loader)
        try:
            while dlg.exec():
                act, c = dlg.result_value(), self._obj('char', cid, None)
                if act is None or c is None:
                    dlg.show_error('这个角色已不在列表里' if c is None else '先选一个原作人物的名字，等它的资料读完')
                    continue
                if act['op'] == 'unbind':
                    c.pop('nativeSpeaker', None)
                elif SP.same(c, act['j']):
                    dlg.show_error('已经是这个原作人物')
                    continue
                else:
                    SP.apply_to(c, act['j'])
                self._fill(keep=('char', cid))
                break
        finally:
            dlg.shutdown()
            dlg.deleteLater()

    def _set(self, o, f, t):
        o[f] = t
        it = self.list.currentItem()
        if it is not None and f in ('name', 'label'):
            it.setText(it.text().split(' · ')[0] + ' · ' + (t or '（空）'))

    def _del_why(self, kind, key, extra):
        if kind == 'body':
            c = next((c for c in self.d['cast'] if c['id'] == extra), None)
            if c and len(c.get('bodies') or []) <= 1:
                return '每个角色至少要有一套立绘（可以删除整个角色）'
        r = refs(self.P, kind, key)
        return f'正在使用：{"、".join(r)}' if r else ''

    def _delete(self, kind, key, extra):
        if kind == 'char':
            self.d['cast'] = [c for c in self.d['cast'] if c['id'] != key]
        elif kind == 'body':
            c = next((c for c in self.d['cast'] if c['id'] == extra), None)
            c['bodies'] = [b for b in c['bodies'] if b['id'] != key]
        else:
            self.d[{'gx': 'externalGraphics', 'audio': 'audioAssets', 'source': 'externalSources'}[kind]].pop(key, None)
        self._fill()

    def apply_fn(self):
        """commit_project 用：只替换改过的登记部分（没改的键与其他字段原样）。"""
        d = copy.deepcopy(self.d)

        def fn(data):
            for k, v in d.items():
                if data.get(k) != v:
                    data[k] = v
        return fn

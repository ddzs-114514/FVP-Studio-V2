# -*- coding: utf-8 -*-
"""第二十八阶段：「素材库」页。只浏览本工程已登记的角色与素材；修改与导入都打开主窗口已有的对话框。

・左边按类别列出：角色（含立绘）、原作背景 / CG、声音、来源。右边是选中项的资料与用到的地方；
  立绘 / 背景 / CG 只在作者选中时读这一张预览（同一个图像读取器与缓存），声音可以试听。
・这里不写工程：「修改…」＝「素材与角色」对话框并选中这一项；「原作人物…」「扫描 / 导入素材…」同管理菜单。
"""
from __future__ import annotations

from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget

import desktop_actions as A
import desktop_asset_editor as AE
import desktop_assets as DA
import desktop_media as MED
import desktop_model as M
from desktop_theme import SUB_ROLE, CrystalButton, CrystalItemDelegate, SectionHeader, make_label

ROLE = Qt.ItemDataRole.UserRole
FILTERS = (('', '全部'), ('char', '角色'), ('gx', '背景 / CG'), ('audio', '声音'), ('source', '来源'))
GROUP = {'char': 'char', 'body': 'char', 'gx': 'gx', 'audio': 'audio', 'source': 'source'}
PREVIEW = 240


def _src_name(P, sid):
    s = P.external_sources.get(sid) if M.is_str(sid) else None
    return s.get('name') or sid if M.is_obj(s) else str(sid or '—')


def rows(P):
    """[(kind, key, extra, 标题, 第二行)]，顺序同「素材与角色」对话框。"""
    out = []
    for c in P.cast:
        ns = c.get('nativeSpeaker') if M.is_obj(c.get('nativeSpeaker')) else None
        out.append(('char', c['id'], None, f'角色 · {c.get("name") or c["id"]}',
                    f'{len(c["bodies"])} 套立绘' + (f' · 原作人物 {ns["name"]}' if ns else '')))
        for b in c['bodies']:
            out.append(('body', b['id'], c['id'], f'　立绘 · {b.get("label") or b["id"]}',
                        f'　{P.game_name(b)} · {b.get("res") or "—"}'))
    for k, d in P.external_graphics.items():
        out.append(('gx', k, None, f'{"背景" if d.get("category") == "background" else "CG"} · {d.get("resource") or k}',
                    f'{_src_name(P, d.get("source"))} · {d.get("archive", "")}'))
    for k, d in P.audio_assets.items():
        out.append(('audio', k, None, f'{M.AU_KIND.get(d.get("kind"), "声音")} · {d.get("name") or k}',
                    f'{d.get("format", "")} · ' + ('本地导入' if d.get('local') else _src_name(P, d.get('source')))))
    for k, s in P.external_sources.items():
        out.append(('source', k, None, f'来源 · {s.get("name") or k}', k))
    return out


def details(P, kind, key, extra):
    """选中项的 [(键, 值)]；条目已经不在＝None。"""
    if kind == 'char':
        c = P.char(key)
        if c is None:
            return None
        ns = c.get('nativeSpeaker') if M.is_obj(c.get('nativeSpeaker')) else None
        return [('ID', key), ('显示色', c.get('color', '')), ('立绘', f'{len(c["bodies"])} 套'),
                ('原作人物', ns['name'] if ns else '未关联')]
    if kind == 'body':
        c = P.char(extra)
        b = next((x for x in (c or {}).get('bodies') or [] if x['id'] == key), None)
        if b is None:
            return None
        if M.is_local(b):
            cv = b['local'].get('canvas') or {}
            names = [f.get('name', '?') for f in b['local'].get('frames') or [] if M.is_obj(f)]
            return [('角色', c.get('name') or extra), ('来源', '本地 PNG（工程目录 fvp_assets）'),
                    ('画布', f'{cv.get("width")}×{cv.get("height")}（固定，含透明边）'),
                    ('表情', f'{len(names)} 个：' + '、'.join(M.trunc(n, 10) for n in names[:12]) + ('…' if len(names) > 12 else '')),
                    ('默认尺寸', f'高 {b["src"]["height"]:g} · 底边 {b["src"]["bottomY"]:g} · 景深 {b["src"]["depth"]:g}')]
        x = b.get('ext') if M.is_obj(b.get('ext')) else {}
        im = x.get('image') if M.is_obj(x.get('image')) else {}
        out = [('角色', c.get('name') or extra), ('来源', P.game_name(b)), ('资源', x.get('body') or b.get('res') or '—'),
               ('档案', b.get('archive') or '—'), ('表情', f'{b.get("exprs")} 个')]
        if im:
            out.append(('画布', f'{im.get("width")}×{im.get("height")}'))
        return out
    if kind == 'gx':
        d = P.external_graphics.get(key)
        if d is None:
            return None
        return [('类别', '背景' if d.get('category') == 'background' else 'CG'), ('资源', d.get('resource', '')),
                ('来源', _src_name(P, d.get('source'))), ('档案', d.get('archive', '')),
                ('帧', f'{d.get("frame")} / {d.get("frame_count")}'), ('画布', f'{d.get("width")}×{d.get("height")}'),
                ('显示方式', M.GX_FIT.get(d.get('fit'), str(d.get('fit'))))]
    if kind == 'audio':
        d = P.audio_assets.get(key)
        if d is None:
            return None
        return [('类别', M.AU_KIND.get(d.get('kind'), '声音')), ('格式', d.get('format', '')),
                ('来源', '本地导入' if d.get('local') else _src_name(P, d.get('source'))),
                ('资源', d.get('resource') or '—'), ('档案', d.get('archive') or '—')]
    s = P.external_sources.get(key)
    if s is None:
        return None
    return [('ID', key), ('名称', s.get('name', ''))] + ([('档案', s['archive'])] if M.is_str(s.get('archive')) else [])


def image_spec(P, kind, key, extra):
    """预览的一张图：(ImageSpec, '') 或 (None, 原因)；声音 / 角色 / 来源没有图＝(None, '')。"""
    if kind == 'body':
        b = next((x for x in (P.char(extra) or {}).get('bodies') or [] if x['id'] == key), None)
        return DA.local_spec(b, 0) if M.is_local(b) else DA.portrait_spec(b, 0)
    if kind == 'gx':
        return DA.graphic_spec(P.external_graphics.get(key))
    return None, ''


class LibraryPanel(QWidget):
    """「素材库」页：类别、列表、选中项的资料与按钮。"""
    editRequested = Signal(str, str)        # (kind, key) → 素材与角色对话框
    speakerRequested = Signal(str)          # 角色 ID → 原作人物
    importRequested = Signal()
    pngRequested = Signal(str, str)         # 第三十四阶段 PNG：(追加到的本地立绘 ID, 归属角色 ID)；都空＝新角色
    exprRequested = Signal(str)             # 本地立绘 ID → 表情编辑

    def __init__(self, loader=None, parent=None):
        super().__init__(parent)
        self.loader = loader
        self.P, self._rows, self.sel = None, [], None
        self._img_key, self._sync = None, False
        self._listen = None                      # (工程, 声音 ID, 试听控件)：同一个声音仍选中时保留（不打断正在放的）
        outer = QHBoxLayout(self)
        outer.setContentsMargins(24, 14, 24, 14)
        outer.setSpacing(18)
        left = QVBoxLayout()
        left.setSpacing(6)
        top = QHBoxLayout()
        self.filter = A._Combo()
        for k, lab in FILTERS:
            self.filter.addItem(lab, k)
        self.filter.activated.connect(lambda _i: self._fill())
        self.count = make_label('', 'dim', px=11)
        top.addWidget(self.filter)
        top.addWidget(self.count, 1)
        left.addLayout(top)
        self.list = QListWidget()
        self.list.setItemDelegate(CrystalItemDelegate(self.list))
        self.list.setMouseTracking(True)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.currentItemChanged.connect(self._on_item)
        left.addWidget(self.list, 1)
        self.empty = make_label('', 'dim', px=12, wrap=True)
        left.addWidget(self.empty)
        imp = QHBoxLayout()
        self.imp = CrystalButton('扫描 / 导入素材…')
        self.imp.clicked.connect(self._import)
        self.imp_why = make_label('', 'dim', px=11, wrap=True)
        imp.addWidget(self.imp)
        self.png = CrystalButton('本地 PNG…')
        self.png.setToolTip('导入整张 PNG 立绘（不需要后端）；选中本地立绘＝追加表情，选中角色＝给它新建立绘')
        self.png.clicked.connect(self._png)
        imp.addWidget(self.png)
        imp.addWidget(self.imp_why, 1)
        left.addLayout(imp)
        lw = QWidget()
        lw.setLayout(left)
        lw.setMinimumWidth(300)
        lw.setMaximumWidth(420)
        outer.addWidget(lw, 1)
        right = QVBoxLayout()
        right.setSpacing(6)
        self.head = make_label('', None, px=14, bold=True, wrap=True)
        right.addWidget(SectionHeader('选中的条目'))
        right.addWidget(self.head)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(4)
        self.grid.setColumnStretch(1, 1)
        right.addLayout(self.grid)
        self.used = make_label('', 'dim', px=11, wrap=True)
        right.addWidget(self.used)
        self.img = QLabel()
        self.img.setFixedSize(PREVIEW, PREVIEW)
        self.img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img.setWordWrap(True)
        self.img.setStyleSheet('border: 1px solid rgba(130,203,217,0.35); color: #8aa3aa;')
        right.addWidget(self.img)
        self.listen_host = QVBoxLayout()
        right.addLayout(self.listen_host)
        row = QHBoxLayout()
        self.edit = CrystalButton('修改…', primary=True)
        self.edit.clicked.connect(lambda: self.sel and self.editRequested.emit(self.sel[0], self.sel[1]))
        self.speaker = CrystalButton('原作人物…')
        self.speaker.clicked.connect(lambda: self.sel and self.sel[0] == 'char' and self.speakerRequested.emit(self.sel[1]))
        row.addWidget(self.edit)
        row.addWidget(self.speaker)
        self.expr = CrystalButton('表情…')
        self.expr.clicked.connect(lambda: self.sel and self.sel[0] == 'body' and self.exprRequested.emit(self.sel[1]))
        row.addWidget(self.expr)
        row.addStretch(1)
        right.addLayout(row)
        self.why = make_label('', 'dim', px=11, wrap=True)
        right.addWidget(self.why)
        right.addStretch(1)
        rw = QWidget()
        rw.setLayout(right)
        rw.setMaximumWidth(560)
        outer.addWidget(rw, 1)
        outer.addStretch(0)
        self.gates = {'why': '尚未打开工程', 'imp': '尚未打开工程', 'ns': '尚未打开工程'}
        if loader is not None:
            loader.changed.connect(self._img_changed)

    # ---- 主窗口调用
    def show_state(self, P, gates, rebuild=True):
        """gates：{'why': 不能修改的原因, 'imp': 不能扫描导入的原因, 'ns': 不能选原作人物的原因}（''＝可以）。
        rebuild＝工程或撤销记录变了：按现在的工程重排列表（保留选中项）；否则只更新按钮。"""
        self.gates = gates
        if rebuild or P is not self.P:
            if P is not self.P:
                self.sel = None              # 换了工程：不沿用上一份工程的选中项（ID 可能碰巧相同）
            self.P = P
            self._rows = rows(P) if P is not None else []
            self._fill()
        self.imp.setEnabled(not gates['imp'])
        self.imp_why.setText(gates['imp'])
        self._buttons()

    def select(self, kind, key):
        for i in range(self.list.count()):
            if self.list.item(i).data(ROLE)[:2] == (kind, key):
                self.list.setCurrentRow(i)
                return True
        return False

    def _import(self):
        """扫描 / 导入（主窗口的对话框是模态的，回来时列表已按新的工程重建）：选中新登记的条目，筛选不含它时回到「全部」。"""
        P0, before = self.P, {r[:2] for r in self._rows}
        self.importRequested.emit()
        new = next((r for r in self._rows if r[:2] not in before and r[0] != 'source'), None)
        if new is None or self.P is not P0:
            return
        if (self.filter.currentData() or '') not in ('', GROUP[new[0]]):
            self.filter.setCurrentIndex(0)
            self._fill()
        self.select(new[0], new[1])

    def _png(self):
        """本地 PNG：选中本地立绘＝追加表情；选中角色 / 它的立绘＝给这个角色新建立绘；其他＝新角色。写入后选中新立绘。"""
        P0, before = self.P, {r[:2] for r in self._rows}
        sel = self.sel or (None, None, None)
        b = self.P.body(sel[1]) if self.P is not None and sel[0] == 'body' else None
        owner = sel[1] if sel[0] == 'char' else sel[2] if sel[0] == 'body' else ''
        self.pngRequested.emit(sel[1] if M.is_local(b) else '', '' if M.is_local(b) else (owner or ''))
        new = next((r for r in self._rows if r[:2] not in before and r[0] == 'body'), None)
        if new is not None and self.P is P0:
            if (self.filter.currentData() or '') not in ('', 'char'):
                self.filter.setCurrentIndex(0)
                self._fill()
            self.select(new[0], new[1])

    # ---- 列表
    def _fill(self):
        want = self.filter.currentData() or ''
        shown = [r for r in self._rows if not want or GROUP[r[0]] == want]
        self._sync = True
        self.list.clear()
        cur = None
        for kind, key, extra, text, sub in shown:
            it = QListWidgetItem(text)
            it.setData(ROLE, (kind, key, extra))
            it.setData(SUB_ROLE, sub)
            it.setToolTip(f'{text.strip()}\n{sub.strip()}')
            self.list.addItem(it)
            if self.sel and self.sel[:2] == (kind, key):
                cur = it
        if cur is not None:
            self.list.setCurrentItem(cur)
        else:
            self.list.setCurrentIndex(QModelIndex())     # 明确「没有当前项」：切到本页、列表拿到焦点时不自动选第一项（也不读它的预览）
        self._sync = False
        n = len(self._rows)
        self.count.setText(f'{len(shown)} / {n} 项' if want else f'{n} 项')
        if self.P is None:
            self.empty.setText('尚未打开工程')
        elif not n:
            self.empty.setText('还没有登记素材：用「扫描 / 导入素材…」登记。')
        elif not shown:
            self.empty.setText('这一类还没有登记。')
        else:
            self.empty.setText('')
        self.empty.setVisible(bool(self.empty.text()))
        keep = cur.data(ROLE) if cur is not None else None
        self.sel = keep
        self._detail(fetch=False)

    def _on_item(self, cur, _prev):
        if self._sync:
            return
        self.sel = cur.data(ROLE) if cur is not None else None
        self._detail(fetch=True)

    # ---- 右边
    def _detail(self, fetch):
        """fetch＝作者刚选中：这一张预览之前读失败的可以再读（重建列表时不重新请求失败的）。"""
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        rows_ = details(self.P, *self.sel) if self.P is not None and self.sel else None
        lt = self._listen
        if lt is not None and not (rows_ is not None and self.sel[0] == 'audio' and lt[0] is self.P and lt[1] == self.sel[1]):
            self.listen_host.removeWidget(lt[2])         # 换了选中 / 工程：控件销毁时自己停下
            lt[2].hide()
            lt[2].deleteLater()
            self._listen = None
        self.img.hide()
        self._img_key = None
        if rows_ is None:
            self.sel = None
            self.head.setText('选一项查看资料' if self.P is not None and self._rows else '')
            self.used.setText('')
            self._buttons()
            return
        kind, key, extra = self.sel
        self.head.setText(next((r[3].strip() for r in self._rows if r[:2] == (kind, key)), key))
        for i, (k, v) in enumerate(rows_):
            self.grid.addWidget(make_label(k, 'key', px=12), i, 0)
            lab = make_label(str(v), None, px=12, wrap=True, selectable=True)
            lab.setTextFormat(Qt.TextFormat.PlainText)
            self.grid.addWidget(lab, i, 1)
        r = AE.refs(self.P, kind, key)
        self.used.setText(f'用到：{"、".join(r)}' if r else '没有被用到')
        spec, why = image_spec(self.P, kind, key, extra)
        if spec is not None or why:
            self.img.show()
            if spec is None or self.loader is None:
                self.img.setText(f'没有预览：{why or "没有图像读取"}')
            else:
                self._img_key = spec.key
                if fetch:
                    self.loader.retry([spec.key])
                self.loader.request(spec)
                self._show_img()
        if kind == 'audio' and self._listen is not None:
            self._listen[2].sync()                       # 同一个声音：登记变了（撤销等）才停下
        elif kind == 'audio':
            P, k0 = self.P, key
            btn = MED.ListenButton(lambda: P.audio_assets.get(k0))
            self.listen_host.addWidget(btn)
            self._listen = (P, key, btn)
        self._buttons()

    def _img_changed(self, key):
        if key and key == self._img_key:
            self._show_img()

    def _show_img(self):
        st, v = self.loader.state(self._img_key) if self._img_key else ('none', '')
        self.img.clear()
        if st == 'ok':
            self.img.setPixmap(v.scaled(PREVIEW - 4, PREVIEW - 4, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation))
        else:
            self.img.setText({'wait': '正在读取图像…', 'err': f'图像读不到：{v}'}.get(st, ''))

    def _buttons(self):
        g, sel = self.gates, self.sel
        self.edit.setEnabled(bool(sel) and not g['why'])
        self.png.setEnabled(not g['why'])
        lb = bool(sel) and sel[0] == 'body' and self.P is not None and M.is_local(self.P.body(sel[1]))
        self.expr.setVisible(lb)
        self.expr.setEnabled(lb and not g['why'])
        is_char = bool(sel) and sel[0] == 'char'
        self.speaker.setVisible(is_char)
        self.speaker.setEnabled(is_char and not g['ns'])
        why = g['why'] if sel else ''
        if not why and is_char and g['ns']:
            why = f'原作人物：{g["ns"]}'
        self.why.setText(why)
        self.edit.setVisible(bool(sel))

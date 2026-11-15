# -*- coding: utf-8 -*-
"""第二十一阶段：素材的扫描与导入（「管理… → 扫描 / 导入素材…」）。约定同现行 Studio：
・立绘：catalog（一页）→ portrait（选中的一项：原生显示值、画布、原生尺寸证据）→ 登记到新角色或选定的已登记角色（rtEntries / rtPut）。
・背景 / CG：graphics-catalog → graphic（画布证据）→ externalGraphics（gxDefOf；显示方式沿用 contain / cover）。
・音乐 / 音效 / 配音：audio-catalog → audio-info → audioAssets（auDefFrom）；本地声音文件：作者选了文件并点导入才 POST audio-import。
只在作者打开 / 查找 / 翻页 / 选中时才读；目录按固定页宽一页一页读，选中一项才读它的资料；不递归扫描、不重算指纹。
新请求、换类别 / 来源、关闭窗口后，旧回应不采用。登记（含需要的来源、角色、ID）在主窗口的 commit_project 里一次写入（一条撤销记录）；
同一来源 / 资源 / 身份已登记就复用，不再登记一份；不改场景（要用时在开场布置 / 动作 / 配音里选）。
"""
from __future__ import annotations

import copy
import os
from urllib.parse import quote

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLineEdit, QListWidget, QSizePolicy,
                               QVBoxLayout, QWidget)

import desktop_actions as A
import desktop_assets as DA
import desktop_media as MED
import desktop_model as M
from desktop_extra_actions import _NoWheelSpin
from desktop_theme import CrystalButton, make_label

RT_PAGE, AU_PAGE, PREVIEW_SIDE = 40, 80, 200
GX_SCHEMA, AU_SCHEMA = 'fvp-gui-graphic/1', 'fvp-gui-audio/1'
AU_UPLOAD_MAX, AU_IMPORT_TIMEOUT_MS = 134217728, 180000
NEW_COLORS = ('#7fc8a9', '#e59f7d', '#8fa8e8', '#d9a3d0', '#c9c46a', '#77b7d8', '#e38c8c', '#a4b0c0')
KINDS = (('portrait', '立绘'), ('background', '背景'), ('cg', 'CG'), ('bgm', '音乐'), ('se', '音效'), ('voice', '配音'))


def _pint(v):
    return M.is_int(v) and v > 0


def _nn(v):
    return M.is_int(v) and v >= 0


# ---------------------------------------------------------------- health → 能导入什么（只看 health，不另外读取）
def import_caps(h):
    c = h.get('capabilities') if M.is_obj(h) else {}
    c = c if M.is_obj(c) else {}
    srcs = [s for s in (h.get('sources') if M.is_obj(h) and isinstance(h.get('sources'), list) else [])
            if M.is_obj(s) and M.full(M.RT_SOURCE_RE, s.get('id')) and s.get('available') is True]
    name = lambda s: s['name'] if M.is_str(s.get('name')) and s['name'] else s['id']  # noqa: E731
    out = {'portrait': {'ok': c.get('portrait_catalog') is True and c.get('native_size') is True,
                        'sources': [(s['id'], name(s)) for s in srcs]}}
    gx = c.get('graphics_catalog') is True and c.get('graphics_png') is True
    arcs = lambda s, cat: [a for a in ((s.get('graphics_archives') or {}).get(cat) or []) if M.gx_archive_ok(a)] \
        if M.is_obj(s.get('graphics_archives')) else []  # noqa: E731
    for cat in ('background', 'cg'):
        out[cat] = {'ok': gx, 'sources': [(s['id'], name(s), arcs(s, cat)) for s in srcs if arcs(s, cat)]}
    k = h.get('audio_contract') if M.is_obj(h) else None
    au = M.is_obj(k) and k.get('schema') == AU_SCHEMA and isinstance(k.get('kinds'), list) and c.get('audio_catalog') is True
    asrc = [s for s in (k.get('sources') if au and isinstance(k.get('sources'), list) else [])
            if M.is_obj(s) and M.full(M.RT_SOURCE_RE, s.get('source')) and isinstance(s.get('kinds'), list)]
    mx = k.get('upload_max_bytes') if au and _pint(k.get('upload_max_bytes')) else AU_UPLOAD_MAX
    for kind in ('bgm', 'se', 'voice'):
        out[kind] = {'ok': au and kind in k['kinds'], 'import': au and c.get('audio_import') is True, 'max': mx,
                     'sources': [(s['source'], s['name'] if M.is_str(s.get('name')) and s['name'] else s['source'])
                                 for s in asrc if kind in s['kinds']]}
    return out


# ---------------------------------------------------------------- 回应核对（与现行 Studio 相同的条件）
def page_of(kind, j, src):
    """目录一页 → {'offset', 'total', 'items'}；与约定不符＝None。只留合约定的条目。"""
    if not (M.is_obj(j) and _nn(j.get('total')) and _nn(j.get('offset'))):
        return None
    if kind == 'portrait':
        if j.get('source') != src or not isinstance(j.get('items'), list):
            return None
        items = [x for x in j['items'] if M.is_obj(x) and M.is_str(x.get('body')) and x['body']][:RT_PAGE]
    elif kind in ('background', 'cg'):
        if j.get('source') != src[0] or j.get('category') != kind or not isinstance(j.get('items'), list):
            return None
        items = [x for x in j['items'] if M.is_obj(x) and x.get('archive') in src[1] and M.gx_res_ok(x.get('resource'))][:RT_PAGE]
    else:
        if j.get('schema') != AU_SCHEMA or j.get('source') != src or j.get('kind') != kind or not isinstance(j.get('entries'), list):
            return None
        items = [x for x in j['entries'] if M.is_obj(x) and x.get('kind') == kind and x.get('source') == src
                 and M.is_str(x.get('archive')) and M.au_res_ok(x.get('resource')) and M.au_name_ok(x.get('name'))][:AU_PAGE]
    return {'offset': j['offset'], 'total': j['total'], 'items': items}


def portrait_problem(j, src, body):
    """同 rtPortraitProblem。''＝可以用。"""
    v, im, n, s = (j.get(k) if M.is_obj(j) else None for k in ('values', 'image', 'native_size', 'source'))
    if not M.is_obj(s) or s.get('id') != src or not M.is_str(s.get('name')) or not s['name'].strip():
        return '来源与请求不一致'
    if j.get('body') != body:
        return '身体与请求不一致'
    if not M.is_obj(v) or not _pint(v.get('height')) or not M.is_num(v.get('stage_x')) or not M.is_num(v.get('bottom_y')) or not _pint(v.get('depth')):
        return '缺少原生显示值'
    if not M.is_obj(im) or not _pint(im.get('width')) or not _pint(im.get('height')) or not _nn(im.get('expression_count')):
        return '缺少图像宽高'
    if not M.is_obj(n) or n.get('schema') != M.NATIVE_SIZE_CONTRACT:
        return f'缺少 {M.NATIVE_SIZE_CONTRACT} 原生尺寸证据'
    if n.get('body') != body or not M.full(M.SHA256_RE, str(n.get('body_sha256') or '')):
        return '原生尺寸证据的身体或指纹不完整'
    if n.get('height') != v['height']:
        return '原生尺寸证据的高度与显示值不一致'
    if n.get('uses_face_matching') is not False or n.get('uses_story_camera') is not False:
        return '原生尺寸证据不是导入用的中性尺寸'
    return ''


def graphic_problem(j, r):
    """同 gxMetaProblem。"""
    if not M.is_obj(j) or j.get('schema') != GX_SCHEMA:
        return f'后端返回的不是 {GX_SCHEMA} 画布证据'
    s, im, idn = j.get('source'), j.get('image'), j.get('identity')
    if not M.is_obj(s) or s.get('id') != r['source'] or not M.is_str(s.get('name')) or not s['name'].strip():
        return '来源与请求不一致'
    if j.get('category') != r['category'] or j.get('resource') != r['resource']:
        return '类别或资源名与请求不一致'
    if s.get('archive') != r['archive'] or not M.is_obj(idn) or idn.get('archive') != r['archive']:
        return '档案与请求不一致'
    if not M.is_obj(im) or not _pint(im.get('width')) or not _pint(im.get('height')) or im['width'] > M.GX_MAX_SIDE or im['height'] > M.GX_MAX_SIDE:
        return '缺少画布宽高'
    if not _pint(im.get('frame_count')) or im['frame_count'] > M.GX_MAX_FRAMES:
        return '缺少帧数'
    if not M.full(M.SHA256_RE, str(idn.get('payload_sha256') or '')):
        return '缺少资源指纹（payload_sha256）'
    if not _nn(idn.get('entry_index')):
        return '缺少条目序号'
    if 'category_basis' in j and not (M.is_str(j['category_basis']) and len(j['category_basis']) <= 200):
        return '类别依据格式不对'
    return ''


def audio_def(x, kind):
    """同 auDefFrom：(ID, 登记) 或 (None, 原因)。"""
    if not M.is_obj(x) or not M.full(M.ID_RE, x.get('id')):
        return None, '后端返回的声音 ID 无效'
    d = {k: x.get(k) for k in ('name', 'kind', 'source', 'archive', 'resource', 'sha256', 'size', 'format', 'mime')}
    if x.get('source') == M.AU_LOCAL_SRC:
        d['local'] = True
    if d['kind'] != kind:
        return None, f'后端返回的不是{M.AU_KIND[kind]}'
    why = M.au_def_problem(d)
    return (None, why) if why else (x['id'], d)


# ---------------------------------------------------------------- 登记（复用同一来源 / 资源 / 身份；写入由主窗口的 commit_project 做）
def graphic_def(j, frame, fit):
    return {'source': j['source']['id'], 'category': j['category'], 'archive': j['identity']['archive'], 'resource': j['resource'],
            'frame': frame, 'frame_count': j['image']['frame_count'], 'width': j['image']['width'], 'height': j['image']['height'],
            'sha256': j['identity']['payload_sha256'], 'entry_index': j['identity']['entry_index'],
            'category_basis': str(j.get('category_basis') or ''), 'fit': fit if fit in M.GX_FIT else 'contain'}


def existing(P, v):
    """已登记的同一份：立绘＝(char, body)，背景 / CG / 声音＝ID；没有＝None。"""
    t, j = v['type'], v['data']
    if t == 'portrait':
        for c in P.cast:
            if v['owner'] and c['id'] != v['owner']:
                continue
            for b in c['bodies']:
                x = b.get('ext') if M.is_obj(b.get('ext')) else {}
                if (x.get('source'), x.get('body'), x.get('sha256')) == (j['source']['id'], j['body'], j['native_size']['body_sha256']):
                    return c['id'], b['id']
        return None
    if t == 'graphic':
        d = graphic_def(j, v['frame'], v['fit'])
        same = ('source', 'category', 'archive', 'resource', 'frame', 'sha256')      # 身份；显示方式 / 类别依据不算
        return next((k for k, x in P.external_graphics.items() if all(x.get(f) == d[f] for f in same)), None)
    aid, d = v['data']
    same = ('source', 'archive', 'resource', 'sha256')
    x = P.audio_assets.get(aid)
    if x is not None and all(x.get(f) == d.get(f) for f in same):
        return aid
    return next((k for k, x in P.audio_assets.items() if all(x.get(f) == d.get(f) for f in same)), None)


def conflict(P, v):
    """声音 ID 已被另一份不同的声音用了：不覆盖，写明原因。"""
    if v['type'] == 'audio' and v['data'][0] in P.audio_assets and existing(P, v) is None:
        return f'声音 ID「{v["data"][0]}」已登记为另一份声音：没有覆盖'
    return ''


def commit_fn(P, v, new_id):
    """一次写入的 fn(data)（来源、角色、立绘 / 素材、ID 都在里面）。返回 (fn, 撤销记录名)。"""
    t, j = v['type'], v['data']

    def ensure_source(d, sid, name, archive):
        xs = d.setdefault('externalSources', {})
        if sid not in xs:                       # 已有的来源原样（不改它的字段）
            xs[sid] = {'name': name or sid, 'archive': archive or ''}
    if t == 'portrait':
        def fn(d):
            s = j['source']
            im = j['image']
            img = {'width': im['width'], 'height': im['height']}
            if M.is_int(im.get('offset_x')) and M.is_int(im.get('offset_y')):
                img.update(offset_x=im['offset_x'], offset_y=im['offset_y'])
            body = {'id': new_id('rb'), 'label': M.trunc(j['body'], 24), 'res': j['body'], 'game': M.EXT_GAME,
                    'archive': str(s.get('archive') or ''), 'exprs': max(1, im['expression_count']), 'ev': 'native',
                    'src': {'height': j['values']['height'], 'bottomY': j['values']['bottom_y'], 'depth': j['values']['depth']},
                    'note': str(j.get('notice') or ''),
                    'ext': {'source': s['id'], 'body': j['body'], 'sha256': j['native_size']['body_sha256'], 'image': img,
                            'native': copy.deepcopy(j['native_size'])}}
            ensure_source(d, s['id'], s['name'], str(s.get('archive') or ''))
            if v['owner']:
                c = next((x for x in d['cast'] if x['id'] == v['owner']), None)
                if c is None:
                    return False
            else:
                c = {'id': new_id('c'), 'name': M.trunc(j['body'], 16), 'color': NEW_COLORS[len(d['cast']) % len(NEW_COLORS)],
                     'hair': '#3a3440', 'eye': '#555555', 'long': False, 'bodies': []}
                d['cast'].append(c)
            c['bodies'].append(body)
        return fn, f'导入立绘「{M.trunc(j["body"], 20)}」'
    if t == 'graphic':
        def fn(d):
            gd = graphic_def(j, v['frame'], v['fit'])
            gid = new_id('gx-')
            while gid in M.BUILTIN_ASSETS:
                gid = new_id('gx-')
            ensure_source(d, gd['source'], j['source']['name'], str(j['source'].get('archive') or ''))
            d.setdefault('externalGraphics', {})[gid] = gd
        fr = f' · 帧 {v["frame"]}' if v['frame'] else ''
        return fn, f'导入{"背景" if j["category"] == "background" else "CG"}「{M.trunc(j["resource"], 20)}{fr}」'
    aid, ad = j

    def fn(d):
        d.setdefault('audioAssets', {})[aid] = copy.deepcopy(ad)
    return fn, f'导入{M.AU_KIND[ad["kind"]]}「{M.trunc(ad["name"], 20)}」'


# ---------------------------------------------------------------- 对话框
def _combo():
    c = A._Combo()
    c.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)     # 横排里按内容宽度（第二十阶段的教训）
    return c


class ImportDialog(QDialog):
    """类别＋来源＋查找＋一页列表＋下一页；选中一项读它的资料；立绘可以选归属；声音可以导入本地文件。资料对上才能「导入」。
    第二十二阶段：资料对上后右边显示图像预览（与舞台共用 AssetLoader 的异步读取、上限与缓存）：立绘可切换表情，
    多帧的背景 / CG 选具体的帧（登记的就是这一帧）；声音可以试听（desktop_media，只在点「试听」时）。"""

    def __init__(self, parent, P, caps, port, autostart=True, loader=None):
        super().__init__(parent)
        self.P, self.caps, self.loader, self._img_key = P, caps or {}, loader, None
        if loader is not None:
            loader.changed.connect(self._img_changed)
        self.reader = DA.MovieReader(port, self)
        self.reader.done.connect(self._done)
        self.seq_cat = self.seq_info = 0
        self.page = self.pick = self.detail = None
        self._off, self._want = 0, None
        self.setWindowTitle('扫描 / 导入素材')
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.kind, self.src = _combo(), _combo()
        for k, lab in KINDS:
            self.kind.addItem(lab, k)
        self.q = QLineEdit()
        self.q.setPlaceholderText('查找（资源名）')
        find = CrystalButton('查找')
        for w in (self.kind, self.src):
            row.addWidget(w)
        row.addWidget(self.q, 1)
        row.addWidget(find)
        v.addLayout(row)
        st = QHBoxLayout()
        self.status = make_label('', 'dim', px=11, wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.again, self.more = CrystalButton('重新读取'), CrystalButton('下一页')
        self.more.hide()
        st.addWidget(self.status, 1)
        st.addWidget(self.again)
        st.addWidget(self.more)
        v.addLayout(st)
        mid = QHBoxLayout()
        self.list = QListWidget()
        self.list.setMinimumHeight(160)
        self.list.setMaximumHeight(220)
        mid.addWidget(self.list, 1, Qt.AlignmentFlag.AlignTop)     # 预览列较高时列表仍贴顶
        side = QVBoxLayout()                     # 图像预览＋表情 / 帧（只在立绘、背景、CG 的资料对上后出现）
        self.img = make_label('', 'dim', px=11, wrap=True)
        self.img.setFixedSize(PREVIEW_SIDE, PREVIEW_SIDE)
        self.img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img.setStyleSheet('border: 1px solid #2f4a52; background: #101a1e;')
        side.addWidget(self.img)
        pick = QHBoxLayout()
        self.pick_lab, self.pick_spin = make_label('', 'key', px=12), _NoWheelSpin()
        self.pick_spin.valueChanged.connect(lambda _v: self._preview())
        pick.addWidget(self.pick_lab)
        pick.addWidget(self.pick_spin, 1)
        side.addLayout(pick)
        side.addStretch(1)
        self.side = QWidget()
        self.side.setLayout(side)
        self.side.hide()
        mid.addWidget(self.side)
        v.addLayout(mid)
        self.info = make_label('', 'dim', px=11, wrap=True)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.info)
        opt = QHBoxLayout()                      # 只在需要时出现：立绘的归属 / 背景·CG 的显示方式 / 声音的试听与本地文件
        self.owner_lab, self.owner = make_label('归属', 'key', px=12), _combo()
        self.owner.addItem('新角色', '')
        for c in P.cast:
            self.owner.addItem(c.get('name') or c['id'], c['id'])
        self.fit_lab, self.fit = make_label('显示方式', 'key', px=12), _combo()
        for k, lab in M.GX_FIT.items():
            self.fit.addItem(lab, k)
        self.local = CrystalButton('导入本地文件…')
        self.listen = MED.ListenButton(self._audio_def)
        for w in (self.owner_lab, self.owner, self.fit_lab, self.fit, self.listen, self.local):
            opt.addWidget(w)
        opt.addStretch(1)
        v.addLayout(opt)
        self.err = make_label('', 'err', px=11, wrap=True)
        self.err.setTextFormat(Qt.TextFormat.PlainText)
        self.err.hide()
        v.addWidget(self.err)
        bb = QDialogButtonBox()
        self.ok = bb.addButton('导入', QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        self.ok.setEnabled(False)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.kind.activated.connect(lambda _i: self._kind_changed())
        self.src.activated.connect(lambda _i: self._catalog(0))
        find.clicked.connect(lambda: self._catalog(0))
        self.q.returnPressed.connect(lambda: self._catalog(0))
        self.again.clicked.connect(lambda: self._catalog(self._off))
        self.more.clicked.connect(lambda: self._catalog(self._next_off()))
        self.list.currentRowChanged.connect(self._choose)
        self.local.clicked.connect(self._choose_file)
        self.resize(600, 480)
        self._kind_changed(start=autostart)

    # ---- 状态
    def show_error(self, why):
        self.err.setText(f'没有导入：{why}' if why else '')
        self.err.setVisible(bool(why))

    def shutdown(self):
        """窗口最后关闭时（主窗口调用）：进行中的读取 / 导入作废，之后到达的回应不采用；试听停下；不再接图像读取的通知。"""
        self.reader.close()
        self.listen.stop()
        if self.loader is not None:
            try:
                self.loader.changed.disconnect(self._img_changed)
            except (RuntimeError, TypeError):
                pass
            self.loader = None

    def _cap(self):
        return self.caps.get(self.kind.currentData()) or {'ok': False, 'sources': []}

    def _kind_changed(self, start=True):
        k, cap = self.kind.currentData(), self._cap()
        self.seq_cat = self.seq_info = -1          # 换类别：还在路上的旧回应一律不采用
        self._want = None
        self.src.clear()
        for s in cap.get('sources') or []:
            self.src.addItem(s[1], s[0])
        self.owner_lab.setVisible(k == 'portrait')
        self.owner.setVisible(k == 'portrait')
        self.fit_lab.setVisible(k in ('background', 'cg'))
        self.fit.setVisible(k in ('background', 'cg'))
        self.local.setVisible(k in ('bgm', 'se', 'voice') and bool(cap.get('import')))
        pv = MED.player()
        self.listen.setVisible(k in ('bgm', 'se', 'voice') and pv is not None and pv.playable())
        self._reset()
        if not cap.get('ok') or not self.src.count():
            self.status.setText('当前后端不支持读取这类素材' if not cap.get('ok') else '当前后端没有这类素材的可用来源')
            self.again.setEnabled(False)
        elif start:
            self.again.setEnabled(True)
            self._catalog(0)

    def _reset(self):
        self.page = self.pick = self.detail = None
        self.list.blockSignals(True)
        self.list.clear()
        self.list.blockSignals(False)
        self.more.hide()
        self.ok.setEnabled(False)
        self.info.setText('')
        self.show_error('')
        self._detail_shown()

    # ---- 资料对上后：图像预览（表情 / 帧）与试听
    def _detail_shown(self):
        """立绘 / 背景 / CG 显示预览（立绘可换表情；多帧的选帧，登记的就是这一帧）；声音可以试听。资料换了＝在放的试听停下。"""
        self.listen.sync()
        t = self.detail['type'] if self.detail else None
        if t not in ('portrait', 'graphic'):
            self._img_key = None
            self.side.hide()
            return
        im = self.detail['data']['image']
        n = max(1, im['expression_count']) if t == 'portrait' else im['frame_count']
        self.pick_lab.setText('表情' if t == 'portrait' else '帧')
        self.pick_spin.blockSignals(True)
        self.pick_spin.setRange(0, max(0, n - 1))
        self.pick_spin.setValue(0)
        self.pick_spin.blockSignals(False)
        self.pick_lab.setVisible(n > 1)
        self.pick_spin.setVisible(n > 1)
        self.side.show()
        self._preview()

    def _preview(self):
        t = self.detail['type'] if self.detail else None
        if t == 'portrait':
            j = self.detail['data']
            body = {'exprs': max(1, j['image']['expression_count']),
                    'ext': {'source': j['source']['id'], 'body': j['body'], 'sha256': j['native_size']['body_sha256'],
                            'image': {'width': j['image']['width'], 'height': j['image']['height']}}}
            spec, why = DA.portrait_spec(body, self.pick_spin.value())
        elif t == 'graphic':
            spec, why = DA.graphic_spec(graphic_def(self.detail['data'], self.pick_spin.value(), 'contain'))
        else:
            return
        if self.loader is None:
            spec, why = None, why or '没有图像读取'
        self._img_key = spec.key if spec else None
        if spec is None:
            self.img.clear()
            self.img.setText(f'没有预览：{why}')
            return
        self.loader.retry([spec.key])           # 作者换了选择 / 表情 / 帧：这一张之前读失败时可以再读
        self.loader.request(spec)
        self._show_img()

    def _img_changed(self, key):
        if key == self._img_key:
            self._show_img()

    def _show_img(self):
        st, v = self.loader.state(self._img_key) if self.loader is not None and self._img_key else ('none', '')
        self.img.clear()
        if st == 'ok':
            side = PREVIEW_SIDE - 4
            self.img.setPixmap(v.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self.img.setText({'wait': '正在读取图像…', 'err': f'图像读不到：{v}'}.get(st, ''))

    def _audio_def(self):
        return self.detail['data'][1] if self.detail and self.detail['type'] == 'audio' else None

    def _src_key(self):
        k, sid = self.kind.currentData(), self.src.currentData()
        if k in ('background', 'cg'):
            arcs = next((s[2] for s in self._cap().get('sources') or [] if s[0] == sid), [])
            return sid, arcs
        return sid

    # ---- 目录（固定页宽前进，同现行 Studio）
    def _next_off(self):
        return max(self._off, (self.page or {}).get('offset', 0)) + (AU_PAGE if self.kind.currentData() in ('bgm', 'se', 'voice') else RT_PAGE)

    def _catalog(self, offset):
        k, sid = self.kind.currentData(), self.src.currentData()
        if not sid or not self._cap().get('ok'):
            return
        self._reset()
        self._off = max(0, offset)
        q = quote(self.q.text().strip()[:64], safe='')
        self._want = (k, self._src_key())
        self.status.setText('正在读取目录…')
        s = quote(sid, safe='')
        if k == 'portrait':
            path, query = 'catalog', f'source={s}&q={q}&offset={self._off}&limit={RT_PAGE}'
        elif k in ('background', 'cg'):
            path, query = 'graphics-catalog', f'source={s}&category={k}&q={q}&offset={self._off}&limit={RT_PAGE}'
        else:
            path, query = 'audio-catalog', f'source={s}&kind={k}&q={q}&offset={self._off}&limit={AU_PAGE}'
        self.seq_cat = self.reader.get('cat', query, path)

    def _choose(self, i):
        items = (self.page or {}).get('items') or []
        if not 0 <= i < len(items):
            return
        k, x = self._want[0], items[i]
        self.pick, self.detail = x, None
        self.ok.setEnabled(False)
        self._detail_shown()
        self.info.setText('正在读取资料…')
        sid = quote(self._want[1][0] if k in ('background', 'cg') else self._want[1], safe='')
        if k == 'portrait':
            path, query = 'portrait', f'source={sid}&body={quote(x["body"], safe="")}'
        elif k in ('background', 'cg'):
            path, query = 'graphic', f'source={sid}&category={k}&archive={quote(x["archive"], safe="")}&resource={quote(x["resource"], safe="")}'
        else:
            path, query = 'audio-info', f'source={sid}&archive={quote(x["archive"], safe="")}&resource={quote(x["resource"], safe="")}'
        self.seq_info = self.reader.get('info', query, path)

    def _choose_file(self):
        """本地声音：作者选了文件、确认大小与格式后才 POST audio-import（导入到后端的本地声音库，不改游戏）。"""
        k, cap = self.kind.currentData(), self._cap()
        fn, _f = QFileDialog.getOpenFileName(self, '导入本地声音', '', '声音 (*.ogg *.wav *.mp3 *.flac)')
        if not fn:
            return
        name = os.path.basename(fn)
        ext = os.path.splitext(name)[1][1:].lower()
        mx = cap.get('max', AU_UPLOAD_MAX)
        if ext not in M.AU_FORMATS:
            return self.show_error('只能导入 OGG / WAV / MP3 / FLAC 文件')
        try:
            size = os.path.getsize(fn)
            if 0 < size <= mx:
                with open(fn, 'rb') as f:
                    data = f.read(mx + 1)          # 最多读到上限多一个字节：读的时候文件变大也不会超
                size = len(data)
        except OSError:
            return self.show_error('读不到这个文件（可能被占用、没有权限或已移走）')
        if not size:
            return self.show_error('文件是空的')
        if size > mx:
            return self.show_error(f'文件超过 {mx // 1048576} MB 上限')
        self._reset()
        self._want = (k, None)
        self.info.setText(f'正在导入「{name}」…')
        self.seq_info = self.reader.post('post', 'audio-import', f'kind={k}&name={quote(name, safe="")}', data, 'audio-import/1',
                                         AU_IMPORT_TIMEOUT_MS)

    def _done(self, seq, kind, j, why):
        if self._want is None:
            return
        k = self._want[0]
        if kind == 'cat' and seq == self.seq_cat:
            page = page_of(k, j, self._want[1]) if j is not None else None
            if page is None:
                self.status.setText(f'读不到目录：{why or "格式与约定不一致"}')
                return
            self.page = page
            for x in page['items']:
                self.list.addItem(str(x.get('body') or x.get('name') or x.get('resource')))
            self.status.setText(f'共 {page["total"]} 个 · 从第 {page["offset"] + 1} 个起，这一页可选 {len(page["items"])} 个')
            self.more.setVisible(self._next_off() < page['total'])
        elif kind in ('info', 'post') and seq == self.seq_info:
            self.detail, text = self._check(k, kind, j, why)
            self.info.setText(text)
            self.ok.setEnabled(self.detail is not None)
            self._detail_shown()

    def _check(self, k, kind, j, why):
        """资料 / 导入回应 → (可以登记的内容, 显示文字)；不符＝(None, 原因)。"""
        if j is None:
            return None, f'读不到资料：{why}'
        if not M.is_obj(j):
            return None, '回应不是约定的对象'
        if k == 'portrait':
            bad = portrait_problem(j, self._want[1], self.pick['body'])
            if bad:
                return None, f'不能导入：{bad}'
            return {'type': 'portrait', 'data': j}, f'{j["body"]} · 显示高度 {j["values"]["height"]} · 画布 {j["image"]["width"]}×{j["image"]["height"]}'
        if k in ('background', 'cg'):
            r = {'source': self._want[1][0], 'category': k, 'archive': self.pick['archive'], 'resource': self.pick['resource']}
            bad = graphic_problem(j, r)
            if bad:
                return None, f'不能导入：{bad}'
            return {'type': 'graphic', 'data': j}, f'{j["resource"]} · 画布 {j["image"]["width"]}×{j["image"]["height"]}'
        if kind == 'post':
            if j.get('ok') is not True or j.get('schema') != AU_SCHEMA or j.get('original_game_written') is not False:
                return None, '导入的回应与约定不一致'
            aid, d = audio_def(j.get('asset'), k)
            if aid is None or not d.get('local'):
                return None, f'没能确认导入结果：{d if aid is None else "不在本地声音库里"}'
            return {'type': 'audio', 'data': (aid, d)}, f'本地文件 · {d["name"]}'
        x = j.get('asset')
        if j.get('schema') != AU_SCHEMA or not M.is_obj(x) or any(x.get(f) != self.pick.get(f) for f in ('source', 'archive', 'resource')):
            return None, '声音信息与所选的条目不一致'
        aid, d = audio_def(x, k)
        if aid is None:
            return None, f'不能导入：{d}'
        return {'type': 'audio', 'data': (aid, d)}, f'{d["name"]} · {d["format"]}'

    def result_value(self):
        """可以登记的内容（主窗口用 existing / commit_fn 写入）；资料还没对上＝None。"""
        if self.detail is None:
            return None
        gx = self.detail['type'] == 'graphic'
        return dict(self.detail, owner=self.owner.currentData() or None if self.detail['type'] == 'portrait' else None,
                    frame=self.pick_spin.value() if gx else 0, fit=self.fit.currentData())

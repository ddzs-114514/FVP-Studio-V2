# -*- coding: utf-8 -*-
"""第二十二阶段：角色的原作人物（cast[].nativeSpeaker）。约定同现行 Studio（nsCap / nsCatalogProblem / nsInfoProblem / nsApplyTo）：
・名字只来自后端的原作说话人名单（GET speaker-catalog，fvp-gui-speaker-catalog/1）；不按立绘资源名或相似的字去猜人物，名单空就是空。
・点名字只是预览：读一次人物资料（GET speaker，fvp-gui-native-speaker/1，来源 / 名字必须与选择完全一致）。
・作者按「设为原作人物」才写入：角色名改成原作名字，原作配色确定时改显示色，另存 {schema, source, name, identity_sha256}；
  角色 ID、台词、配音、立绘与轨道引用不变。「解除关联」只去掉 nativeSpeaker（名称与显示色不变）。一次写入＝一条撤销记录。
・一次只发一个请求；换来源 / 查找 / 换选择 / 关窗后，旧回应不采用。
・第二十四阶段：资料对上后读这个人物的原作回看头像（普通格，与舞台共用 AssetLoader：同源固定地址、按资料核对宽高）；
  资料写明没有头像时只写「没有原作头像」，不用立绘裁切或生成图代替。
"""
from __future__ import annotations

import re
from urllib.parse import quote, unquote

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QHBoxLayout, QLineEdit, QListWidget, QVBoxLayout

import desktop_assets as DA
import desktop_model as M
from desktop_theme import CrystalButton, make_label

NS_CAT_SCHEMA, NS_PAGE, AV_SIDE = 'fvp-gui-speaker-catalog/1', 40, 96
AVATAR_PREFIX = DA.API_PATH + 'speaker-avatar.png?'
_URL_BAD = re.compile(r'[\s"\'<>\\#]')


def speaker_caps(h):
    """health → {'ok', 'sources': [(ID, 名称)]}（同 nsCap：名单、资料、头像三项能力与 speaker_gui_contract 都声明了才算）。"""
    c = h.get('capabilities') if M.is_obj(h) else None
    k = h.get('speaker_gui_contract') if M.is_obj(h) else None
    ok = (M.is_obj(c) and c.get('speaker_catalog') is True and c.get('speaker_info') is True and c.get('speaker_avatar_png') is True
          and M.is_obj(k) and k.get('schema') == M.NS_SCHEMA and k.get('native_names') is True
          and k.get('native_default_colour') is True and k.get('genuine_backlog_avatar') is True)
    srcs = [(s['id'], s['name'] if M.is_str(s.get('name')) and s['name'] else s['id'])
            for s in (h.get('sources') if ok and isinstance(h.get('sources'), list) else [])
            if M.is_obj(s) and M.full(M.RT_SOURCE_RE, s.get('id')) and s.get('available') is True]
    return {'ok': ok, 'sources': srcs}


def _ids(v):
    return isinstance(v, list) and all(M.is_int(x) for x in v)


def catalog_page(j, src, off):
    """名单一页 → ({'offset', 'total', 'names'}, '') 或 (None, 原因)。"""
    if not M.is_obj(j) or j.get('schema') != NS_CAT_SCHEMA:
        return None, '人物名单的格式版本不对'
    if j.get('source') != src:
        return None, '人物名单的来源与请求不一致'
    if j.get('native_names_only') is not True or j.get('read_only') is not True:
        return None, '人物名单不是只读的原作名字'
    if not isinstance(j.get('items'), list) or not (M.is_int(j.get('total')) and j['total'] >= 0) or j.get('offset') != off:
        return None, '人物名单的格式与约定不一致'
    names = [x['name'] for x in j['items'] if M.is_obj(x) and M.ns_name_ok(x.get('name')) and _ids(x.get('native_ids'))]
    return {'offset': off, 'total': j['total'], 'names': names[:NS_PAGE]}, ''


def _av_url_ok(u, j, state):
    """头像地址只接受同源只读的 speaker-avatar.png，参数正好是这个人物（来源 / 名字 / 状态 / 资料标记）。"""
    if not M.is_str(u) or len(u) >= 2048 or not u.startswith(AVATAR_PREFIX) or _URL_BAD.search(u):
        return False
    q = {}
    for kv in u[len(AVATAR_PREFIX):].split('&'):
        i = kv.find('=')
        if i < 0:
            return False
        k, v = unquote(kv[:i], errors='strict'), unquote(kv[i + 1:].replace('+', ' '), errors='strict')
        if k in q:
            return False
        q[k] = v
    return q == {'source': j['source'], 'name': j['name'], 'state': state, 'identity_sha256': j['identity_sha256']}


def info_problem(j, src, name):
    """人物资料（fvp-gui-native-speaker/1）的检查；''＝可以用。"""
    if not M.is_obj(j) or j.get('schema') != M.NS_SCHEMA:
        return '人物资料的格式版本不对'
    if j.get('source') != src or j.get('name') != name:
        return '人物资料与所选的来源 / 名字不一致'
    if j.get('read_only') is not True:
        return '人物资料不是只读回应'
    if not M.full(M.NS_SHA_RE, j.get('identity_sha256')):
        return '人物资料标记不正确'
    if not _ids(j.get('native_ids')):
        return '人物编号格式不正确'
    rgb, col = j.get('rgb'), j.get('color')
    if rgb is None or col is None:
        if rgb is not None or col is not None:
            return '原作配色只给了一半'
    elif not (isinstance(rgb, list) and len(rgb) == 3 and all(M.is_int(v) and 0 <= v <= 255 for v in rgb) and M.is_str(col)
              and col.lower() == '#' + ''.join(f'{v:02x}' for v in rgb)):
        return '原作配色的数值不正确'
    a = j.get('avatar')
    side = lambda v: M.is_int(v) and 0 < v <= 4096  # noqa: E731
    if not M.is_obj(a) or not isinstance(a.get('available'), bool):
        return '头像信息不完整'
    if a['available']:
        if not side(a.get('width')) or not side(a.get('height')):
            return '头像宽高不正确'
        try:
            good = _av_url_ok(a.get('normal_url'), j, 'normal') and _av_url_ok(a.get('selected_url'), j, 'selected')
        except UnicodeDecodeError:
            good = False
        if not good:
            return '头像地址不是这个人物的同源只读地址'
    elif any(a.get(f) is not None for f in ('width', 'height', 'normal_url', 'selected_url')):
        return '没有头像时不应给出头像宽高或地址'
    return ''


# ---------------------------------------------------------------- 写入（主窗口的 commit_project 或「素材与角色」的草稿）
def apply_to(c, j):
    c['name'] = j['name']
    if j.get('color'):
        c['color'] = j['color'].lower()
    c['nativeSpeaker'] = {'schema': M.NS_SCHEMA, 'source': j['source'], 'name': j['name'], 'identity_sha256': j['identity_sha256']}


def same(c, j):
    """已经是这个原作人物（引用、名称、能确定的配色都一样）。"""
    r = c.get('nativeSpeaker') if M.is_obj(c.get('nativeSpeaker')) else {}
    col = (j.get('color') or '').lower()
    return ((r.get('source'), r.get('name'), r.get('identity_sha256')) == (j['source'], j['name'], j['identity_sha256'])
            and c.get('name') == j['name'] and (not col or str(c.get('color', '')).lower() == col))


def bind_fn(cid, j):
    def fn(d):
        c = next((x for x in d['cast'] if x.get('id') == cid), None)
        if c is None:
            return False
        apply_to(c, j)
    return fn


def unbind_fn(cid):
    def fn(d):
        c = next((x for x in d['cast'] if x.get('id') == cid), None)
        if c is None or 'nativeSpeaker' not in c:
            return False
        del c['nativeSpeaker']
    return fn


def default_source(c, sources, project_source):
    """已关联的来源；否则它的原作立绘只来自一个可用来源时用那个；其余用工程母本或第一个可用来源（作者可以改）。"""
    ids = [s[0] for s in sources]
    if not ids:
        return ''
    r = c.get('nativeSpeaker') if c and M.is_obj(c.get('nativeSpeaker')) else None
    if r and r.get('source') in ids:
        return r['source']
    hit = {(b.get('ext') or {}).get('source') if M.is_obj(b.get('ext')) else b.get('game') for b in (c or {}).get('bodies') or []} & set(ids)
    if len(hit) == 1:
        return hit.pop()
    return project_source if project_source in ids else ids[0]


# ---------------------------------------------------------------- 对话框
def _combo():
    import desktop_asset_import as AI
    return AI._combo()


class SpeakerDialog(QDialog):
    """来源＋查找＋名单一页（下一页）；点名字读人物资料；「设为原作人物」/「解除关联」/ 取消。pick_char＝可以换角色。"""

    def __init__(self, parent, cast, cid, caps, port, project_source='', pick_char=False, autostart=True, loader=None):
        super().__init__(parent)
        self.cast, self.caps = cast, caps or {'ok': False, 'sources': []}
        self.loader, self._av_key = loader, None       # 第二十四阶段：原作回看头像（与舞台共用 AssetLoader；选中人物、资料对上后才读）
        if loader is not None:
            loader.changed.connect(self._av_changed)
        self.reader = DA.MovieReader(port, self)
        self.reader.done.connect(self._done)
        self.seq_cat = self.seq_info = -1
        self.page = self.detail = self._want = self._pick = self._action = None
        self._off = 0
        self.setWindowTitle('原作人物')
        v = QVBoxLayout(self)
        self.char = _combo()
        for c in cast:
            self.char.addItem(c.get('name') or c['id'], c['id'])
        self.char.setCurrentIndex(max(0, self.char.findData(cid)))
        self.char.setVisible(pick_char)
        row = QHBoxLayout()
        self.src, self.q = _combo(), QLineEdit()
        for sid, name in self.caps.get('sources') or []:
            self.src.addItem(name, sid)
        self.src.setCurrentIndex(max(0, self.src.findData(default_source(self._char(), self.caps.get('sources') or [], project_source))))
        self.q.setPlaceholderText('查找（原作名字）')
        find = CrystalButton('查找')
        row.addWidget(self.char)
        row.addWidget(self.src)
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
        self.list = QListWidget()
        self.list.setMinimumHeight(150)
        self.list.setMaximumHeight(220)
        v.addWidget(self.list)
        self.info = make_label('', None, px=12, wrap=True)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.effect = make_label('', 'dim', px=11, wrap=True)
        self.effect.setTextFormat(Qt.TextFormat.PlainText)
        self.cur = make_label('', 'key', px=11, wrap=True)
        self.cur.setTextFormat(Qt.TextFormat.PlainText)
        self.err = make_label('', 'err', px=11, wrap=True)
        self.err.setTextFormat(Qt.TextFormat.PlainText)
        self.err.hide()
        self.av = make_label('', 'dim', px=11, wrap=True)
        self.av.setFixedSize(AV_SIDE, AV_SIDE)
        self.av.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.av.setStyleSheet('border: 1px solid #2f4a52; background: #101a1e;')
        self.av.hide()
        card = QHBoxLayout()
        card.addWidget(self.av, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.addWidget(self.info)
        text.addWidget(self.effect)
        card.addLayout(text, 1)
        v.addLayout(card)
        for w in (self.cur, self.err):
            v.addWidget(w)
        bb = QDialogButtonBox()
        self.ok = bb.addButton('设为原作人物', QDialogButtonBox.ButtonRole.AcceptRole)
        self.unlink = bb.addButton('解除关联', QDialogButtonBox.ButtonRole.ActionRole)
        bb.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        self.ok.clicked.connect(lambda: self._finish('bind'))
        self.unlink.clicked.connect(lambda: self._finish('unbind'))
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.char.activated.connect(lambda _i: self._show_char())
        self.src.activated.connect(lambda _i: self._catalog(0))
        find.clicked.connect(lambda: self._catalog(0))
        self.q.returnPressed.connect(lambda: self._catalog(0))
        self.again.clicked.connect(lambda: self._catalog(self._off))
        self.more.clicked.connect(lambda: self._catalog(max(self._off, (self.page or {}).get('offset', 0)) + NS_PAGE))
        self.list.currentRowChanged.connect(self._choose)
        self.resize(560, 460)
        self._show_char()
        if not self.caps.get('ok') or not self.src.count():
            self.status.setText('当前后端不支持读取原作人物' if not self.caps.get('ok') else '当前后端没有可用的来源')
            self.again.setEnabled(False)
        elif autostart:
            self._catalog(0)

    # ---- 状态
    def _char(self):
        cid = self.char.currentData()
        return next((c for c in self.cast if c.get('id') == cid), None)

    def _show_char(self):
        c = self._char()
        r = c.get('nativeSpeaker') if c and M.is_obj(c.get('nativeSpeaker')) else None
        self.cur.setText(f'现在关联：{r["name"]}（{self._src_name(r["source"])}）' if r else '现在没有关联原作人物')
        self.unlink.setVisible(bool(r))
        self._show_detail()

    def _src_name(self, sid):
        return next((n for s, n in self.caps.get('sources') or [] if s == sid), sid)

    def show_error(self, why):
        self.err.setText(f'没有修改：{why}' if why else '')
        self.err.setVisible(bool(why))

    def shutdown(self):
        """窗口最后关闭时（主窗口调用）：进行中的读取作废，之后到达的回应不采用；不再接头像读取的通知。"""
        self.reader.close()
        if self.loader is not None:
            try:
                self.loader.changed.disconnect(self._av_changed)
            except (RuntimeError, TypeError):
                pass
            self.loader = None

    # ---- 原作回看头像（只在资料对上后读这一张；换人物 / 关窗后旧的不显示）
    def _avatar(self):
        j = self.detail
        self._av_key = None
        if j is None:
            self.av.hide()
            return
        self.av.show()
        self.av.clear()
        spec, why = DA.avatar_spec(j) if self.loader is not None else (None, '没有读取头像')
        if spec is None:
            self.av.setText(why)
            return
        self._av_key = spec.key
        self.loader.retry([spec.key])          # 作者重新选了这个人物：之前读失败的这一张可以再读
        self.loader.request(spec)
        self._av_show()

    def _av_changed(self, key):
        if key == self._av_key:
            self._av_show()

    def _av_show(self):
        st, v = self.loader.state(self._av_key) if self.loader is not None and self._av_key else ('none', '')
        self.av.clear()
        if st == 'ok':
            side = AV_SIDE - 4
            self.av.setPixmap(v.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self.av.setText({'wait': '正在读取头像…', 'err': f'头像读不到：{v}'}.get(st, ''))

    def result_value(self):
        """{'op': 'bind', 'cid', 'j'} / {'op': 'unbind', 'cid'}；还没有可以写入的选择＝None。"""
        return self._action

    def _finish(self, op):
        c = self._char()
        if c is None:
            return self.show_error('这个角色已不在工程里')
        if op == 'bind' and self.detail is None:
            return self.show_error('先选一个原作人物的名字，等它的资料读完')
        self._action = {'op': op, 'cid': c['id'], 'j': self.detail if op == 'bind' else None}
        self.accept()

    # ---- 名单（固定页宽前进）与人物资料
    def _catalog(self, offset):
        src = self.src.currentData()
        if not src or not self.caps.get('ok'):
            return
        self.page = self.detail = self._pick = None
        self.seq_info = -1
        self.list.blockSignals(True)
        self.list.clear()
        self.list.blockSignals(False)
        self.more.hide()
        self._show_detail()
        self._avatar()
        self.show_error('')
        self._off = max(0, offset)
        self._want = (src, self._off)
        self.status.setText('正在读取原作人物名单…（第一次可能要几十秒）')
        q = quote(self.q.text().strip()[:64], safe='')
        self.seq_cat = self.reader.get('cat', f'source={quote(src, safe="")}&q={q}&offset={self._off}&limit={NS_PAGE}', 'speaker-catalog')

    def _choose(self, i):
        names = (self.page or {}).get('names') or []
        if not 0 <= i < len(names) or self._want is None:
            return
        self._pick, self.detail = (self._want[0], names[i]), None
        self.show_error('')
        self.info.setText(f'正在读取「{names[i]}」的原作资料…')
        self.effect.setText('')
        self.ok.setEnabled(False)
        self._avatar()                          # 换了人物：旧头像不再显示
        self.seq_info = self.reader.get('info', f'source={quote(self._pick[0], safe="")}&name={quote(self._pick[1], safe="")}', 'speaker')

    def _done(self, seq, kind, j, why):
        if kind == 'cat' and seq == self.seq_cat and self._want is not None:
            page, bad = catalog_page(j, *self._want) if j is not None else (None, why)
            if page is None:
                self.status.setText(f'读不到人物名单：{bad or why}')
                return
            self.page = page
            self.list.addItems(page['names'])
            self.status.setText(f'共 {page["total"]} 人 · 从第 {page["offset"] + 1} 个起' if page['names'] else '名单里没有这样的名字')
            self.more.setVisible(page['offset'] + NS_PAGE < page['total'])
        elif kind == 'info' and seq == self.seq_info and self._pick is not None:
            bad = info_problem(j, *self._pick) if j is not None else f'读不到人物资料：{why}'
            self.detail = None if bad else j
            self._show_detail(bad)
            self._avatar()

    def _show_detail(self, bad=''):
        j, c = self.detail, self._char()
        self.ok.setEnabled(j is not None and c is not None)
        if bad:
            self.info.setText(f'不能使用：{bad}')
            self.effect.setText('')
            return
        if j is None:
            self.info.setText('' if self._pick is None else self.info.text())
            self.effect.setText('')
            return
        col = (j.get('color') or '').lower()
        self.info.setText(f'{j["name"]} · {self._src_name(j["source"])} · ' + (f'原作配色 {col}' if col else '原作配色不明'))
        if c is None:
            return
        other = next((x for x in self.cast if x.get('id') != c['id'] and M.is_obj(x.get('nativeSpeaker'))
                      and (x['nativeSpeaker'].get('source'), x['nativeSpeaker'].get('name')) == (j['source'], j['name'])), None)
        cur = str(c.get('color', '')).lower()
        self.effect.setText('；'.join([
            f'名称「{c.get("name")}」→「{j["name"]}」' if c.get('name') != j['name'] else f'名称保持「{c.get("name")}」',
            (f'显示色保持 {col}' if cur == col else f'显示色 {cur} → {col}') if col else '原作配色不明，显示色保持不变'])
            + '。角色 ID、台词、配音、立绘不变' + (f'。「{other.get("name")}」也关联了同一原作人物' if other else ''))

# -*- coding: utf-8 -*-
"""第三十四阶段 PNG：本地 PNG 立绘的测试副本导出（上传 → 按实际目标准备 → 临时绑定）。

・health.local_portrait_contract（fvp-local-portrait-contract/1）＋ capabilities.local_portrait_import＝后端已接上传 / 准备；
  旧服务没有＝写明「后台需重载」，不影响导入 / 预览 / 保存。
・目标能力 portrait.local_png：backend_connected≠supported；supported 不是 true＝原生导出尚待效果确认（照实写，不伪造已验证）。
・生成时冻结的工程副本里，这次场景 / 整章实际引用的本地身体（初始在场、入场、换装 swap.p.body，含没展开的分支）：
  先 POST portrait-import 上传原始 PNG（本次会话已传过的不重传），再 POST portrait-local-prepare 按这次的目标与入口准备，
  请求里只临时附 local_portrait_bindings＝{身体: {binding_id, manifest_sha256}}；不写回工程 / 撤销记录。
  converted＝true 但 export_ready 不是 true＝不发送。服务重启等让绑定失效（local_portrait_stale / *_changed / *_binding_missing）＝重新准备。
"""
from __future__ import annotations

import copy
import json
import re

from PySide6.QtCore import QByteArray, QCoreApplication, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest

import desktop_model as M
from desktop_assets import API_PATH, DEFAULT_PORT, HOST, valid_port

CONTRACT = 'fvp-local-portrait-contract/1'
IMPORT_SCHEMA, PREPARE_SCHEMA = 'fvp-local-portrait-import/1', 'fvp-local-portrait-prepare/1'
PATHS = {'import': ('portrait-import', 'portrait-import/1', 'application/octet-stream'),
         'prepare': ('portrait-local-prepare', 'portrait-local-prepare/1', 'application/json')}
FIELD = 'local_portrait_bindings'
BINDING_RE = re.compile(r'lpb_[0-9a-f]{32}')
STALE = re.compile(r'local_portrait_(stale|[a-z_]*changed|[a-z_]*binding_missing)')
REPLY_MAX, TIMEOUT_MS = 1024 * 1024, 180000
ENTRY_KEYS = ('target_script', 'target_executable', 'target_encoding')


def lp_caps(h):
    """health → {'ok', 'why'}：后端是否接上了本地 PNG 上传 / 准备（只看声明，不读别的）。"""
    c = h.get('capabilities') if M.is_obj(h) else None
    k = h.get('local_portrait_contract') if M.is_obj(h) else None
    ok = (M.is_obj(c) and c.get('local_portrait_import') is True and M.is_obj(k) and k.get('schema') == CONTRACT
          and k.get('project_schema') == M.LP_SCHEMA and k.get('import_endpoint') == PATHS['import'][0]
          and k.get('import_request_header') == PATHS['import'][1] and k.get('prepare_endpoint') == PATHS['prepare'][0]
          and k.get('prepare_schema') == PREPARE_SCHEMA and k.get('binding_field') == FIELD
          and k.get('project_tokens_persisted') is False and k.get('file_paths_accepted') is False)
    return {'ok': bool(ok), 'why': '' if ok else ('这个服务还没有本地 PNG 立绘的导出接口（后台需重载）' if not M.is_obj(k)
                                                   else '这个服务的本地 PNG 约定与本程序不一致')}


def referenced(project, sids):
    """冻结副本里这些场景实际引用的本地 PNG 身体 {身体 ID: 身体}（同后端 referenced_bodies：初始在场、入场、换装，含分支）。"""
    return referenced_in(project, [(project.get('scenes') or {}).get(sid) for sid in sids])


def scene_has_local(project, sc):
    """同后端 scene_has_local：这个场景（含没展开的分支）引用了本地 PNG 身体＝后端走原生导出。"""
    return bool(referenced_in(project, [sc]))


def referenced_in(project, scenes):
    bodies = {b['id']: b for c in project.get('cast') or [] if M.is_obj(c) for b in c.get('bodies') or []
              if M.is_obj(b) and M.is_str(b.get('id'))}
    refs = []
    for sc in scenes:
        if not M.is_obj(sc):
            continue
        acts = {a.get('key'): a for a in sc.get('actors') or [] if M.is_obj(a)}
        refs += [a.get('body') for a in acts.values() if a.get('atStart')]
        stack = list(sc.get('beats') or [])
        while stack:
            b = stack.pop(0)
            if not M.is_obj(b):
                continue
            for a in b.get('actions') or []:
                if not M.is_obj(a):
                    continue
                if a.get('type') == 'enter' and a.get('target') in acts:
                    refs.append(acts[a['target']].get('body'))
                if a.get('type') == 'swap' and M.is_obj(a.get('p')):
                    refs.append(a['p'].get('body'))
            for o in b.get('options') or []:
                if M.is_obj(o) and isinstance(o.get('beats'), list):
                    stack += o['beats']
    out = {}
    for r in refs:
        if r in bodies and M.is_local(bodies[r]) and r not in out:
            out[r] = bodies[r]
    return out


def ti_of(caps):
    """已经读到的输出目标能力回应（没有＝None）。"""
    e = ((caps or {}).get('tgt') or {}).get('ti') or {}
    return e.get('info') if e.get('state') == 'ok' and M.is_obj(e.get('info')) else None


def gate(P, sids, ti, lp, nm):
    """(原因, 身体 ID 列表)：这次要生成的场景引用了本地 PNG 时，后端约定、目标能力、身体本身都要可以。没有引用＝('', [])。"""
    refs = referenced(P.data, sids)
    if not refs:
        return '', []
    if not (lp or {}).get('ok'):
        return f'本地 PNG 立绘：{(lp or {}).get("why") or "还没有读到后端能力"}（导入、预览、保存不受影响）', []
    if not M.is_obj(ti):
        return f'本地 PNG 立绘：还没有读到「{nm}」的能力（点「重新读取能力」）', []
    x = ti.get('portrait', {}).get('local_png') if M.is_obj(ti.get('portrait')) else None
    if not M.is_obj(x) or x.get('backend_connected') is not True:
        return f'本地 PNG 立绘：「{nm}」的能力回应没有本地 PNG 项（后台需重载）', []
    if x.get('supported') is not True:
        msg = x.get('message') if M.is_str(x.get('message')) and x['message'].strip() else ''
        return (f'本地 PNG 立绘在「{nm}」的原生显示效果尚待确认，暂不能生成' + (f'（{M.trunc(msg, 60)}）' if msg else '')
                + '；导入、预览、保存不受影响'), []
    for bid, b in refs.items():
        bad = M.local_problems(b)
        if bad:
            return f'本地 PNG 身体「{b.get("label") or bid}」：{bad[0][1]}', []
    return '', list(refs)


def binding_key(tid, opts, body):
    """绑定缓存键：目标＋入口＋整个身体（有序帧、画布、锚点、尺寸都在里面；rev 相同也不当作同一份）。"""
    return json.dumps([tid, sorted((opts or {}).items()), body], ensure_ascii=False, sort_keys=True)


class LocalPortraitClient(QObject):
    """只连 http://127.0.0.1:端口/api/gui-runtime/ 的 portrait-import / portrait-local-prepare（POST，成功＝201）。
    一次一个请求；done(序号, 种类, HTTP 状态, JSON 或 None, 原因)。"""
    done = Signal(int, str, int, object, str)

    def __init__(self, port=DEFAULT_PORT, parent=None):
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self._nam, self._job, self._seq, self._closed = None, None, 0, False

    def post(self, kind, data):
        if self._closed or kind not in PATHS or not data:
            return 0
        path, tag, ctype = PATHS[kind]
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        self._seq += 1
        req = QNetworkRequest(QUrl(f'http://{HOST}:{self.port}{API_PATH}{path}'))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setTransferTimeout(TIMEOUT_MS)
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, ctype)
        req.setHeader(QNetworkRequest.KnownHeaders.ContentLengthHeader, len(data))
        req.setRawHeader(b'X-FVP-GUI-Request', tag.encode('ascii'))
        req.setRawHeader(b'Accept', b'application/json')
        reply = self._nam.post(req, QByteArray(bytes(data)))
        job = self._job = {'reply': reply, 'buf': bytearray(), 'why': '', 'kind': kind, 'seq': self._seq}
        reply.readyRead.connect(lambda: self._ready(job))
        reply.finished.connect(lambda: self._finished(job))
        return self._seq

    def close(self):
        self._closed = True
        job, self._job = self._job, None
        if job is not None:
            job['why'] = '窗口已关闭'
            job['reply'].abort()

    def _ready(self, job):
        job['buf'] += bytes(job['reply'].readAll().data())
        if len(job['buf']) > REPLY_MAX and not job['why']:
            job['why'] = '回应过大，已中止'
            job['reply'].abort()

    def _finished(self, job):
        reply = job['reply']
        reply.deleteLater()
        if job is not self._job or self._closed:
            return
        self._job = None
        st, body, why = 0, None, job['why']
        if not why:
            job['buf'] += bytes(reply.readAll().data())
            s = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if not isinstance(s, int):
                why = f'无法连接本机后端（{HOST}:{self.port}）'
            else:
                st = s
                try:
                    body = json.loads(bytes(job['buf']).decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    why = '回应不是 JSON'
        self.done.emit(job['seq'], job['kind'], st, body, why)


def _err(status, j, why):
    e = j.get('error') if M.is_obj(j) and M.is_obj(j.get('error')) else {}
    code = e.get('code') if M.is_str(e.get('code')) else ''
    msg = e.get('message') if M.is_str(e.get('message')) else ''
    return code, why or (f'HTTP {status}' + (f'：{M.trunc(msg, 80)}' if msg else ''))


class LocalPortraitPrep(QObject):
    """一次生成前的上传与准备。finished(成功, 绑定表 {身体: {binding_id, manifest_sha256}}, 原因)。
    已上传的内容（按摘要）与已准备的绑定（按 binding_key）只属于本次会话；invalidate() 之后全部重新准备。"""
    finished = Signal(bool, object, str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.client.done.connect(self._done)
        self.uploaded, self.bindings = set(), {}
        self.job = None
        self.log = []                        # 这次发出的请求（种类, 说明）：只给状态 / 检查看

    def busy(self):
        return self.job is not None

    def invalidate(self):
        self.uploaded.clear()
        self.bindings.clear()

    def cancel(self):
        self.job = None

    def run(self, bodies, tid, opts, find):
        """bodies＝冻结副本里的 {身体 ID: 身体}；find(asset, file) → 托管文件路径。"""
        if self.job is not None:
            return False
        q = {k: opts[k] for k in ENTRY_KEYS if k in (opts or {})}
        ups, seen = [], set()
        for bid, b in bodies.items():
            for i, f in enumerate(b['local']['frames']):
                if f['sha256'] not in self.uploaded and f['sha256'] not in seen:
                    seen.add(f['sha256'])
                    ups.append((bid, i, b, f))
        preps = [(bid, b) for bid, b in bodies.items() if binding_key(tid, q, b) not in self.bindings]
        self.job = {'tid': tid, 'q': q, 'bodies': copy.deepcopy(bodies), 'ups': ups, 'preps': preps, 'find': find, 'seq': 0, 'cur': None}
        self.log = []
        QTimer.singleShot(0, self._next)
        return True

    def _stop(self, ok, why):
        job, self.job = self.job, None
        if job is None:
            return
        out = {bid: dict(self.bindings[binding_key(job['tid'], job['q'], b)]) for bid, b in job['bodies'].items()} if ok else {}
        self.finished.emit(ok, out, why)

    def _next(self):
        job = self.job
        if job is None:
            return
        if job['ups']:
            bid, i, b, f = job['ups'][0]
            p = job['find'](b['local']['asset'], f['file'])
            data = None
            if p:
                try:
                    with open(p, 'rb') as fh:
                        data = fh.read(M.LP_MAX_BYTES + 1)
                except OSError:
                    data = None
            if data is None or len(data) != f['size']:
                return self._stop(False, f'{b.get("label") or bid} · 表情 #{i}「{f["name"]}」的托管文件不在或大小不符，没有上传')
            job['cur'] = ('import', bid, i, b, f)
            self.log.append(('import', f['sha256']))
            job['seq'] = self.client.post('import', data)
        elif job['preps']:
            bid, b = job['preps'][0]
            req = {'schema': PREPARE_SCHEMA, 'source': job['tid'], 'target': dict(job['q']), 'body': b}
            job['cur'] = ('prepare', bid, b)
            self.log.append(('prepare', bid))
            job['seq'] = self.client.post('prepare', json.dumps(req, ensure_ascii=False).encode('utf-8'))
        else:
            return self._stop(True, '')
        if not job['seq']:
            self._stop(False, '请求没有发出')

    def _done(self, seq, kind, status, j, why):
        job = self.job
        if job is None or seq != job['seq'] or not job['cur'] or kind != job['cur'][0]:
            return
        cur = job['cur']
        job['cur'] = None
        if status != 201 or why:
            code, msg = _err(status, j, why)
            if STALE.fullmatch(code or ''):
                self.invalidate()
            return self._stop(False, f'{"上传" if kind == "import" else "准备"}本地 PNG 没有成功：{msg}' + (f'（{code}）' if code else ''))
        if kind == 'import':
            _k, bid, i, b, f = cur
            a = j.get('asset') if M.is_obj(j) else None
            cv = b['local']['canvas']
            if not (M.is_obj(j) and j.get('ok') is True and j.get('schema') == IMPORT_SCHEMA and j.get('original_game_written') is False
                    and M.is_obj(a) and a.get('sha256') == f['sha256'] and a.get('blob_id') == f['sha256'] and a.get('size') == f['size']
                    and a.get('width') == cv['width'] and a.get('height') == cv['height']):
                return self._stop(False, f'上传 {b.get("label") or bid} · 表情 #{i} 后，后端回应的摘要 / 大小 / 画布与工程不一致')
            self.uploaded.add(f['sha256'])
            job['ups'].pop(0)
        else:
            _k, bid, b = cur
            x = j.get('binding') if M.is_obj(j) else None
            if not (M.is_obj(j) and j.get('ok') is True and j.get('schema') == PREPARE_SCHEMA and j.get('original_game_written') is False
                    and M.is_obj(x) and M.full(BINDING_RE, x.get('binding_id')) and M.full(M.NS_SHA_RE, x.get('manifest_sha256'))):
                return self._stop(False, f'准备「{b.get("label") or bid}」后，后端回应与约定不一致')
            if x.get('export_ready') is not True:
                cap = x.get('capability') if M.is_obj(x.get('capability')) else {}
                msg = cap.get('message') if M.is_str(cap.get('message')) else ''
                return self._stop(False, f'「{b.get("label") or bid}」已{"转换" if x.get("converted") else "上传"}，但目标尚未开放本地 PNG 原生导出'
                                  + (f'（{M.trunc(msg, 60)}）' if msg else ''))
            self.bindings[binding_key(job['tid'], job['q'], b)] = {'binding_id': x['binding_id'], 'manifest_sha256': x['manifest_sha256']}
            job['preps'].pop(0)
        self._next()

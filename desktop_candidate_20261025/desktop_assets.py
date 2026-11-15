# -*- coding: utf-8 -*-
"""原作素材的静止图像（第三阶段）：只从本机只读后端 GET 立绘 / 背景 / CG 的 PNG。

・URL 只由检查过的工程字段重建：固定 http://127.0.0.1:端口 + 固定接口路径 + 编码后的参数
  （同现行 Studio 的 rtPngUrl / gxPngUrl）；不使用工程或回应里的 URL、路径。
・只发 GET portrait.png / graphic.png（第二十四阶段另有原作回看头像 speaker-avatar.png）；不发登记、写入或其他请求。不使用代理；拒绝重定向。
・QNetworkAccessManager 异步读取（GUI 线程不等待）；无通信超时 + 整体超时；回应字节数与解码像素有上限；小的 LRU 缓存。
・身体 / 资源指纹（body_sha256 / payload_sha256）写在请求里由后端核对；解码后的画布尺寸必须与工程证据一致。
  失败不换别的素材，也不自动重试（需要时点「重新读取图像」）。
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict, deque
from urllib.parse import quote

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

import desktop_model as M

HOST = '127.0.0.1'
DEFAULT_PORT = 18826
API_PATH = '/api/gui-runtime/'
ENDPOINTS = ('portrait.png', 'graphic.png', 'speaker-avatar.png')
KIND_ENDPOINT = {'portrait': 'portrait.png', 'graphic': 'graphic.png', 'avatar': 'speaker-avatar.png'}
MAX_PIXELS = 24_000_000            # 与后端的只读预览上限相同
MAX_REPLY_BYTES = 96 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
IDLE_TIMEOUT_MS = 15000            # 无通信超时（QNetworkRequest.setTransferTimeout）
TOTAL_TIMEOUT_MS = 45000           # 整体超时（自己的计时器）
CACHE_BYTES = 256 * 1024 * 1024
CACHE_ITEMS = 24
MAX_PARALLEL = 1                   # 后端同时只处理 2 个重读取，桌面版一次只发 1 个，避免挤占
_BODY_BAD = re.compile(r'[\x00-\x1f\x7f]')


def valid_port(port):
    return isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535


class ImageSpec:
    """一张要读取的图：kind＝portrait / graphic；params＝按固定顺序的请求参数；expected＝工程证据里的画布宽高。"""
    __slots__ = ('kind', 'params', 'expected', 'label')

    def __init__(self, kind, params, expected, label):
        self.kind, self.params, self.expected, self.label = kind, tuple(params), tuple(expected), label

    @property
    def key(self):
        return self.kind + '|' + '|'.join(f'{k}={v}' for k, v in self.params)

    def __repr__(self):
        return f'ImageSpec({self.key!r})'


def portrait_spec(body, expression):
    """原作立绘（身体＋表情）。返回 (ImageSpec, '') 或 (None, 原因)。只用 body.ext 的 source / body / sha256 / image。"""
    x = body.get('ext') if M.is_obj(body) else None
    if not M.is_obj(x):
        return None, '不是原作立绘身体'
    src, name, sha, im = x.get('source'), x.get('body'), x.get('sha256'), x.get('image')
    if not M.full(M.RT_SOURCE_RE, src):
        return None, '来源 ID 无效'
    if not isinstance(name, str) or not name or len(name) > 256 or _BODY_BAD.search(name):
        return None, '原作资源名无效'
    if not M.full(M.SHA256_RE, sha):
        return None, '身体指纹无效'
    if not (M.is_obj(im) and M.is_int(im.get('width')) and M.is_int(im.get('height')) and im['width'] > 0 and im['height'] > 0):
        return None, '工程里没有画布宽高'
    if im['width'] * im['height'] > MAX_PIXELS:
        return None, '画布超过只读预览的上限'
    if not M.is_int(expression) or expression < 0:
        return None, f'表情 #{expression} 无效'
    if M.is_int(body.get('exprs')) and expression >= body['exprs']:
        return None, f'表情 #{expression} 超出该身体的表情数（{body["exprs"]}）'
    params = (('source', src), ('body', name), ('expression', int(expression)), ('body_sha256', sha.lower()))
    return ImageSpec('portrait', params, (int(im['width']), int(im['height'])), f'{name} · 表情 #{int(expression)}'), ''


def local_spec(body, expression):
    """第三十四阶段 PNG：本地 PNG 立绘的一帧（托管文件，离线读取，不经过后端）。键只含 asset＋内容文件名：
    改名 / 排序不让缓存失效，换图＝新文件＝新键。返回 (ImageSpec, '') 或 (None, 原因)。"""
    if not M.is_local(body):
        return None, '不是本地 PNG 身体'
    x = body['local']
    f = M.local_frame(body, expression)
    if f is None:
        return None, f'表情 #{expression} 不存在（共 {len(x.get("frames") or [])} 个）'
    cv = x.get('canvas') if M.is_obj(x.get('canvas')) else {}
    if not (M.is_int(cv.get('width')) and M.is_int(cv.get('height'))):
        return None, '工程里没有本地画布宽高'
    params = (('asset', x.get('asset')), ('file', f.get('file')))
    return ImageSpec('local', params, (cv['width'], cv['height']), f'{f.get("name")} · 本地 PNG'), ''


def read_local(path, expected):
    """（工作线程）读托管 PNG → (QImage, '') 或 (None, 原因)。不算摘要（导入 / 另存复制时才核对）。"""
    if not path:
        return None, '托管文件不在（工程目录的 fvp_assets 或本次会话暂存里都没有）'
    try:
        with open(path, 'rb') as f:
            data = f.read(M.LP_MAX_BYTES + 1)
    except OSError as e:
        return None, f'读不到托管文件（{e.strerror or e}）'
    if len(data) > M.LP_MAX_BYTES:
        return None, '托管文件超过 32 MiB'
    img, why = decode_png(data, expected, M.LP_MAX_PIXELS)
    if img is None:
        return None, why.replace('工程证据', '工程 local.canvas')
    return img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied), ''


def graphic_spec(d):
    """原作背景 / CG（externalGraphics 的一项）。返回 (ImageSpec, '') 或 (None, 原因)。"""
    if not M.is_obj(d):
        return None, '没有登记'
    if not M.full(M.RT_SOURCE_RE, d.get('source')):
        return None, '来源 ID 无效'
    if d.get('category') not in M.GX_KIND:
        return None, '类别无效'
    if not M.gx_archive_ok(d.get('archive')) or not M.gx_res_ok(d.get('resource')):
        return None, '档案名或资源名无效'
    fc, fr = d.get('frame_count'), d.get('frame')
    if not (M.is_int(fc) and fc > 0 and M.is_int(fr) and 0 <= fr < fc):
        return None, '帧序号无效'
    if not M.full(M.SHA256_RE, d.get('sha256')):
        return None, '资源指纹无效'
    w, h = d.get('width'), d.get('height')
    if not (M.is_int(w) and M.is_int(h) and w > 0 and h > 0):
        return None, '工程里没有画布宽高'
    if w * h > MAX_PIXELS:
        return None, '画布超过只读预览的上限'
    params = (('source', d['source']), ('category', d['category']), ('archive', d['archive']),
              ('resource', d['resource']), ('frame', int(fr)), ('payload_sha256', d['sha256'].lower()))
    return ImageSpec('graphic', params, (int(w), int(h)), f'{d["resource"]}{" · 帧 " + str(fr) if fr else ""}'), ''


def avatar_spec(j, state='normal'):
    """原作回看头像（第二十四阶段）：j＝已经核对过的人物资料（desktop_speakers.info_problem 为 ''，头像 available）。
    参数只用资料里核对过的来源 / 名字 / 资料标记（与资料给的同源地址参数完全相同），宽高按资料核对。返回 (ImageSpec, '') 或 (None, 原因)。"""
    a = j.get('avatar') if M.is_obj(j) else None
    if not M.is_obj(a) or a.get('available') is not True:
        return None, '没有原作头像'
    if state not in ('normal', 'selected') or not (M.is_int(a.get('width')) and M.is_int(a.get('height'))):
        return None, '头像宽高不正确'
    params = (('source', j['source']), ('name', j['name']), ('state', state), ('identity_sha256', j['identity_sha256']))
    return ImageSpec('avatar', params, (a['width'], a['height']), f'{j["name"]} · 回看头像'), ''


def build_url(spec, port=DEFAULT_PORT):
    """固定的本机来源 + 固定接口路径 + 按固定顺序编码的参数（不使用工程或回应里的 URL）。"""
    if not valid_port(port):
        raise ValueError('端口无效')
    endpoint = KIND_ENDPOINT[spec.kind]
    query = '&'.join(f'{k}={quote(str(v), safe="")}' for k, v in spec.params)
    return QUrl.fromEncoded(QByteArray(f'http://{HOST}:{port}{API_PATH}{endpoint}?{query}'.encode('ascii')),
                            QUrl.ParsingMode.StrictMode)


def is_trusted_url(url, port=DEFAULT_PORT):
    """只接受 http://127.0.0.1:端口 下的只读图像接口（立绘 / 背景·CG / 原作回看头像；没有用户信息、片段或别的路径）。"""
    return (url.isValid() and url.scheme() == 'http' and url.host() == HOST and url.port() == port
            and not url.userInfo() and not url.hasFragment()
            and url.path() in tuple(API_PATH + e for e in ENDPOINTS))


def plan_images(P, sc, S):
    """选中节拍结束时要显示的原作图像。返回 {'bg': entry, 'cg': entry, 'actors': {key: entry}}；
    entry＝{'spec': ImageSpec|None, 'why': 不能读取的原因, 'builtin': 是否是示意素材（内置示意图 / Studio 身体）}。"""
    def gx(aid):
        if not aid:
            return None
        a = P.asset(aid)
        if a is None:
            return {'spec': None, 'why': f'「{aid}」没有登记（参照断开）', 'builtin': False}
        if a['builtin']:
            return {'spec': None, 'why': '', 'builtin': True}
        spec, why = graphic_spec(a['ext'])
        return {'spec': spec, 'why': why, 'builtin': False}

    def portrait(b, expr):
        if M.is_local(b):
            spec, why = local_spec(b, expr)
            return {'spec': spec, 'why': why, 'builtin': False}
        if not b or not b.get('ext'):
            return {'spec': None, 'why': '', 'builtin': True}
        spec, why = portrait_spec(b, expr)
        return {'spec': spec, 'why': why, 'builtin': False}

    out = {'bg': gx(S.get('bg')), 'cg': gx(S.get('cg')), 'actors': {},
           'bg_prev': None, 'cg_prev': None, 'actors_from': {}, 'actors_old': {}}
    # 试演的中间状态：切换中的旧背景 / 旧 CG、表情渐变的旧表情、换装渐变的旧身体＋旧表情也要读
    if S.get('bgPrev') and S['bgPrev'] != S.get('bg') and S.get('bgMix', 1) < 1:
        out['bg_prev'] = gx(S['bgPrev'])
    if S.get('cgPrev') and S['cgPrev'] != S.get('cg') and S.get('cgMix', 1) < 1:
        out['cg_prev'] = gx(S['cgPrev'])
    for a in sc['actors']:
        A = S['actors'].get(a['key'])
        if not A or not A['vis']:
            continue
        b = P.body(A['body'])
        out['actors'][a['key']] = portrait(b, A['expr'])
        xf, sw = A.get('xf'), A.get('sw')
        if xf and xf.get('body') == A['body']:
            out['actors_from'][a['key']] = portrait(b, xf['from'])
        if sw:
            out['actors_old'][a['key']] = portrait(P.body(sw['body']), sw['expr'])
    # 第三十三阶段：图片字幕 ED 的图片（同背景 / CG 的读取与缓存）
    T = S.get('text') if M.is_obj(S.get('text')) else None
    out['ed'] = gx(T.get('image')) if T and T.get('kind') == 'ed' and T.get('image') else None
    return out


def plan_specs(plan):
    entries = [plan.get(k) for k in ('bg', 'cg', 'bg_prev', 'cg_prev', 'ed')]
    for k in ('actors', 'actors_from', 'actors_old'):
        entries += list(plan.get(k, {}).values())
    return [e['spec'] for e in entries if e and e['spec']]


def decode_png(data, expected=None, max_pixels=MAX_PIXELS):
    """解码 PNG：先看尺寸（不超过上限、与工程证据一致）再解码。返回 (QImage, '') 或 (None, 原因)。"""
    buf = QBuffer()
    buf.setData(QByteArray(bytes(data)))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf, QByteArray(b'png'))
    reader.setDecideFormatFromContent(False)
    size = reader.size()
    if not reader.canRead() or not size.isValid():
        return None, '回应不是可读取的 PNG'
    if size.width() * size.height() > max_pixels:
        return None, f'图像 {size.width()}×{size.height()} 超过预览上限'
    if expected and (size.width(), size.height()) != tuple(expected):
        return None, f'画布 {size.width()}×{size.height()} 与工程证据 {expected[0]}×{expected[1]} 不一致'
    img = reader.read()
    if img.isNull():
        return None, f'PNG 解码失败（{reader.errorString()}）'
    return img, ''


def error_text(status, body):
    """后端错误回应（JSON：{ok:false, error:{code, message}}）的简短说明；不是 JSON 时只写状态码。"""
    msg = ''
    try:
        j = json.loads(bytes(body[:MAX_ERROR_BYTES]).decode('utf-8'))
        e = j.get('error') if isinstance(j, dict) else None
        if isinstance(e, dict) and isinstance(e.get('message'), str):
            msg = M.trunc(e['message'], 60)
    except (ValueError, UnicodeDecodeError):
        pass
    hint = {404: '后端找不到该素材', 409: '指纹与后端不一致', 422: '后端无法解析该素材', 503: '后端忙或来源暂不可读'}.get(status, '后端拒绝')
    return f'{status} {hint}' + (f'：{msg}' if msg else '')


class AssetLoader(QObject):
    """异步读取原作图像（只读 GET）。changed(key) 在一张图读好或失败时发出；调用方据此决定是否重画（不保存图元引用）。
    第三十四阶段 PNG：kind＝local 的本地 PNG 立绘在工作线程里读托管文件（local_path(asset, file) → 路径），同一缓存 / 信号。"""
    changed = Signal(str)
    _ldone = Signal(str, object, str)      # 工作线程 → GUI 线程（排队连接）

    def __init__(self, port=DEFAULT_PORT, parent=None):
        # 必须有 Qt 父对象：没有父对象、被 Python 回收时，网络管理器的内部清理会在之后的事件处理中崩溃（已复现）。
        # 主窗口传入自己；没给时挂到应用程序上，随应用一起结束。
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self.nam = QNetworkAccessManager(self)
        self.nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        self.nam.setTransferTimeout(IDLE_TIMEOUT_MS)
        self._cache = OrderedDict()   # key → QPixmap
        self._cache_bytes = 0
        self._failed = {}             # key → 原因
        self._queue = deque()         # 等待中的 ImageSpec
        self._queued = set()
        self._running = {}            # key → job
        self.loaded = 0
        self.failed = 0
        self.local_path = None        # 本地 PNG：(asset, file) → 托管文件路径或 None（主窗口给）
        self._pool, self._closed, self._lgen = None, False, 0
        self._ldone.connect(self._on_local)

    def close(self):
        """窗口关闭：工作线程里还没开始的本地读取取消，迟到的结果不采用。"""
        self._closed = True
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def _start_local(self, spec):
        key = spec.key
        if self._closed:
            return
        params = dict(spec.params)
        self.local_seen = True        # 状态栏：有本地 PNG 时写「图像」而不是「原作图像」
        try:
            path = self.local_path(params.get('asset'), params.get('file')) if self.local_path else None
        except (OSError, ValueError):
            path = None
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='fvp-png')
        self._running[key] = {'spec': spec, 'local': True, 'gen': self._lgen}
        gen = self._lgen

        def work():
            try:
                img, why = read_local(path, spec.expected)
            except Exception as e:  # 读取出错也要落到「失败」，不能一直显示读取中
                img, why = None, f'读取出错（{type(e).__name__}）'
            if not self._closed:
                self._ldone.emit(f'{gen}\n{key}', img, why)
        self._pool.submit(work)

    def _on_local(self, tag, img, why):
        gen, key = tag.split('\n', 1)
        job = self._running.get(key)
        if self._closed or job is None or not job.get('local') or str(job['gen']) != gen:
            return
        self._running.pop(key, None)
        if img is None:
            self._fail(key, why or '读取失败')
        else:
            self._put(key, QPixmap.fromImage(img))
            self.loaded += 1
            self.changed.emit(key)

    # ---- 查询
    def state(self, key):
        """('ok', QPixmap) / ('wait', '') / ('err', 原因) / ('none', '')"""
        if key in self._cache:
            self._cache.move_to_end(key)
            return 'ok', self._cache[key]
        if key in self._failed:
            return 'err', self._failed[key]
        if key in self._running or key in self._queued:
            return 'wait', ''
        return 'none', ''

    def busy(self):
        return bool(self._running or self._queue)

    # ---- 请求
    def request(self, spec):
        """缓存里有、正在读、已失败（需明确重新读取）都不再发。"""
        k = spec.key
        if k in self._cache or k in self._failed or k in self._running or k in self._queued:
            return
        if spec.kind == 'local':          # 本地文件：不占后端读取的名额，直接交给工作线程
            self._start_local(spec)
            return
        self._queue.append(spec)
        self._queued.add(k)
        self._pump()

    def keep_only(self, keys):
        """画面换了：还没开始的请求里不再需要的丢掉（正在读的读完放进缓存）。"""
        keep = set(keys)
        self._queue = deque(s for s in self._queue if s.key in keep)
        self._queued = {s.key for s in self._queue}

    def retry(self, keys):
        """明确的「重新读取」：只清掉这些键的失败记录（下一次画面需要时重新请求）。"""
        n = 0
        for k in keys:
            if self._failed.pop(k, None) is not None:
                n += 1
        return n

    # ---- 内部
    def _pump(self):
        while sum(1 for j in self._running.values() if not j.get('local')) < MAX_PARALLEL and self._queue:
            spec = self._queue.popleft()
            self._queued.discard(spec.key)
            self._start(spec)

    def _fail(self, key, why):
        self._failed[key] = why
        self.failed += 1
        self.changed.emit(key)

    def _start(self, spec):
        key = spec.key
        try:
            url = build_url(spec, self.port)
        except (ValueError, UnicodeEncodeError) as e:
            self._fail(key, f'请求无法构造：{e}')
            return
        if not is_trusted_url(url, self.port):
            self._fail(key, '拒绝：不是本机只读图像接口')
            return
        req = QNetworkRequest(url)
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(IDLE_TIMEOUT_MS)
        req.setRawHeader(b'Accept', b'image/png')
        reply = self.nam.get(req)
        timer = QTimer(self)
        timer.setSingleShot(True)
        job = {'spec': spec, 'reply': reply, 'buf': bytearray(), 'why': '', 'timer': timer}
        self._running[key] = job
        reply.readyRead.connect(lambda: self._on_ready(key))
        reply.metaDataChanged.connect(lambda: self._on_meta(key))
        reply.finished.connect(lambda: self._on_finished(key))
        timer.timeout.connect(lambda: self._abort(key, f'读取超时（{TOTAL_TIMEOUT_MS // 1000} 秒）'))
        timer.start(TOTAL_TIMEOUT_MS)

    def _abort(self, key, why):
        job = self._running.get(key)
        if job and not job['why']:
            job['why'] = why
            job['reply'].abort()

    def _on_meta(self, key):
        job = self._running.get(key)
        if not job:
            return
        n = job['reply'].header(QNetworkRequest.KnownHeaders.ContentLengthHeader)
        if isinstance(n, int) and n > MAX_REPLY_BYTES:
            self._abort(key, '回应过大，已中止')

    def _on_ready(self, key):
        job = self._running.get(key)
        if not job:
            return
        data = job['reply'].readAll()
        job['buf'] += bytes(data.data())
        if len(job['buf']) > MAX_REPLY_BYTES:
            self._abort(key, '回应过大，已中止')

    def _on_finished(self, key):
        job = self._running.pop(key, None)
        if job is None:
            return
        reply, spec = job['reply'], job['spec']
        job['timer'].stop()
        job['timer'].deleteLater()
        try:
            if not job['why']:
                job['buf'] += bytes(reply.readAll().data())
            why = job['why'] or self._check(reply, spec, job['buf'])
        except Exception as e:  # 处理回应出错也必须落到「失败」，不能一直显示读取中
            why = f'处理回应时出错（{type(e).__name__}）'
        reply.deleteLater()
        if isinstance(why, str):
            self._fail(key, why)
        else:
            self._put(key, why)
            self.loaded += 1
            self.changed.emit(key)
        self._pump()

    def _check(self, reply, spec, buf):
        """返回失败原因（str）或 QPixmap。"""
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute) is not None or (
                isinstance(status, int) and 300 <= status < 400):
            return '后端要求重定向，已拒绝'
        if not isinstance(status, int):
            err = reply.error()
            if err == QNetworkReply.NetworkError.ConnectionRefusedError:
                return f'无法连接本机素材服务（{HOST}:{self.port}）'
            if err in (QNetworkReply.NetworkError.TimeoutError, QNetworkReply.NetworkError.OperationCanceledError):
                return '读取超时'
            return f'读取失败：{M.trunc(reply.errorString(), 50)}'
        if status != 200:
            return error_text(status, buf)
        if len(buf) > MAX_REPLY_BYTES:
            return '回应过大'
        ctype = str(reply.header(QNetworkRequest.KnownHeaders.ContentTypeHeader) or '')
        if not ctype.lower().startswith('image/png'):
            return '回应不是 PNG'
        etag = bytes(reply.rawHeader('ETag').data()).decode('ascii', 'replace').strip('"')
        if etag and M.full(M.SHA256_RE, etag) and hashlib.sha256(buf).hexdigest() != etag.lower():
            return '传输校验不一致'
        img, why = decode_png(buf, spec.expected)
        if img is None:
            return why
        return QPixmap.fromImage(img)

    def _put(self, key, pix):
        n = pix.width() * pix.height() * 4
        self._cache[key] = pix
        self._cache_bytes += n
        while self._cache and (len(self._cache) > CACHE_ITEMS or self._cache_bytes > CACHE_BYTES) and len(self._cache) > 1:
            _, old = self._cache.popitem(last=False)
            self._cache_bytes -= old.width() * old.height() * 4

    def summary(self, keys):
        """当前画面需要的图像状态计数：{'ok': n, 'wait': n, 'err': [(key, why)]}"""
        out = {'ok': 0, 'wait': 0, 'err': []}
        for k in keys:
            st, v = self.state(k)
            if st == 'ok':
                out['ok'] += 1
            elif st == 'err':
                out['err'].append((k, v))
            else:
                out['wait'] += 1
        return out


# ---------------------------------------------------------------- 第二十阶段：OP 影片目录（同源只读 GET movie-catalog / movie-info）
# 约定同现行 Studio（mvApi / mvCatalog / mvInfo）：目录一次读一页，点一项才读它的资料；不读影片文件、不重算指纹、不扫描。
MV_CAT_SCHEMA, MV_INFO_SCHEMA, MV_CONTRACT, MV_PAGE = 'fvp-gui-movie-catalog/1', 'fvp-gui-movie-info/1', 'fvp-gui-cinematics/1', 100
MV_JSON_MAX = 4 * 1024 * 1024
MV_TIMEOUT_MS = 120000


def movie_caps(h):
    """health → {'ok', 'why', 'sources': [(来源 ID, 名称, archive)]}。ok＝后端声明了影片目录 / 资料 / 文件三项，
    cinematic_contract 只读且不导出（同现行 Studio 的 mvApi）。来源＝health 里 available 的来源。"""
    c = h.get('capabilities') if M.is_obj(h) else None
    k = h.get('cinematic_contract') if M.is_obj(h) else None
    ok = (M.is_obj(c) and c.get('movie_catalog') is True and c.get('movie_info') is True and c.get('movie_file') is True
          and M.is_obj(k) and k.get('schema') == MV_CONTRACT and k.get('native_export') is False and k.get('original_files_read_only') is True)
    srcs = [(s['id'], s['name'] if M.is_str(s.get('name')) and s['name'] else s['id'], s['archive'] if M.is_str(s.get('archive')) else '')
            for s in (h.get('sources') if M.is_obj(h) and isinstance(h.get('sources'), list) else [])
            if M.is_obj(s) and M.full(M.RT_SOURCE_RE, s.get('id')) and s.get('available') is True]
    return {'ok': bool(ok), 'why': '' if ok else '后端没有影片目录（movie_catalog / movie_info）或约定不一致', 'sources': srcs}


def movie_item_ok(x, src):
    """同现行 Studio 的 mvItemOk：身份完整（来源、资源名、64 位 file_identity），不导出（native_export＝false），
    browser_preview 是 try / unsupported（只是目录约定，不代表能播放）。"""
    return (M.is_obj(x) and x.get('source') == src and M.mv_res_ok(x.get('resource'))
            and M.is_str(x.get('file_identity')) and M.full(M.MOVIE_ID_RE, x['file_identity'])
            and x.get('native_export') is False and x.get('browser_preview') in ('try', 'unsupported'))


def movie_page(j, src):
    """目录回应 → {'offset', 'total', 'items'}；与约定不符＝None（不采用）。只留合约定的条目。"""
    if not (M.is_obj(j) and j.get('schema') == MV_CAT_SCHEMA and j.get('source') == src and j.get('read_only') is True
            and j.get('native_export') is False and isinstance(j.get('items'), list)
            and M.is_int(j.get('total')) and j['total'] >= 0 and M.is_int(j.get('offset')) and j['offset'] >= 0):
        return None
    return {'offset': j['offset'], 'total': j['total'], 'items': [x for x in j['items'] if movie_item_ok(x, src)][:MV_PAGE]}


def movie_info(j, x):
    """影片资料回应 → {'duration_ms', 'width', 'height'}（没有的＝None）；与所选条目不一致＝None。"""
    if not (M.is_obj(j) and j.get('schema') == MV_INFO_SCHEMA and j.get('native_export') is False
            and all(j.get(k) == x.get(k) for k in ('source', 'resource', 'file_identity'))):
        return None
    pi = lambda v: v if M.is_int(v) and v > 0 else None  # noqa: E731
    return {'duration_ms': pi(j.get('duration_ms')), 'width': pi(j.get('width')), 'height': pi(j.get('height'))}


def movie_query(x):
    return '&'.join(f'{k}={quote(str(x[k]), safe="")}' for k in ('source', 'resource', 'file_identity'))


def movie_file_url(m, port=DEFAULT_PORT):
    """第三十三阶段：试演用的影片文件地址（后端已有的只读 movie-file，支持 Range）。只用核对过的影片引用三项拼出；
    引用无效 / 端口无效＝None。"""
    if not M.is_obj(m) or M.mv_ref_problem(m) or not valid_port(port):
        return None
    return QUrl.fromEncoded(QByteArray(f'http://{HOST}:{port}{API_PATH}movie-file?{movie_query(m)}'.encode('ascii')),
                            QUrl.ParsingMode.StrictMode)


class MovieReader(QObject):
    """影片目录 / 资料的只读 GET（127.0.0.1:端口，固定路径）；第二十一阶段的素材目录 / 资料与本地声音导入也用它。
    一次只有一个请求：新请求让旧的作废；close() 之后的回应不采用。done(序号, 种类, JSON 或 None, 原因)。"""
    done = Signal(int, str, object, str)

    def __init__(self, port=DEFAULT_PORT, parent=None):
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self._nam, self._job, self._seq, self._closed = None, None, 0, False

    def _request(self, path, query, timeout):
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req = QNetworkRequest(QUrl(f'http://{HOST}:{self.port}{API_PATH}{path}?{query}'))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(timeout)
        req.setRawHeader(b'Accept', b'application/json')
        return req

    def get(self, kind, query, path=None):
        """只读 GET（path 省略＝影片目录 / 影片资料；第二十一阶段的素材目录 / 资料也用它，路径固定在调用方）。"""
        if self._closed:
            return 0
        self._abort()
        self._seq += 1
        req = self._request(path or ('movie-catalog' if kind == 'cat' else 'movie-info'), query, MV_TIMEOUT_MS)
        return self._start(self._nam.get(req), kind, 200)

    def post(self, kind, path, query, data, tag, timeout=MV_TIMEOUT_MS):
        """作者明确选了本地文件并点导入时才用（第二十一阶段：audio-import）。成功＝HTTP 201。"""
        if self._closed:
            return 0
        self._abort()
        self._seq += 1
        req = self._request(path, query, timeout)
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, 'application/octet-stream')
        req.setRawHeader(b'X-FVP-GUI-Request', tag.encode('ascii'))
        return self._start(self._nam.post(req, QByteArray(data)), kind, 201)

    def _start(self, reply, kind, ok):
        job = self._job = {'reply': reply, 'buf': bytearray(), 'why': '', 'kind': kind, 'seq': self._seq, 'ok': ok}
        reply.readyRead.connect(lambda: self._ready(job))
        reply.finished.connect(lambda: self._finished(job))
        return self._seq

    def _abort(self, why='已作废'):
        job, self._job = self._job, None
        if job is not None:
            job['why'] = why
            job['reply'].abort()

    def close(self):
        self._closed = True
        self._abort('窗口已关闭')

    def _ready(self, job):
        if job is not self._job:
            return
        job['buf'] += bytes(job['reply'].readAll().data())
        if len(job['buf']) > MV_JSON_MAX:
            job['why'] = '回应过大，已中止'
            job['reply'].abort()

    def _finished(self, job):
        reply = job['reply']
        reply.deleteLater()
        if job is not self._job or self._closed:
            return
        self._job = None
        j, why = None, job['why']
        if not why:
            job['buf'] += bytes(reply.readAll().data())
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            try:
                body = json.loads(bytes(job['buf']).decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                body = None
            if not isinstance(status, int):
                why = f'无法连接本机后端（{HOST}:{self.port}）'
            elif status != job['ok']:
                e = body.get('error') if M.is_obj(body) else None
                msg = e.get('message') if M.is_obj(e) else None
                why = f'后端回应 HTTP {status}' + (f'：{M.trunc(msg, 80)}' if M.is_str(msg) and msg else '')
            elif body is None:
                why = '回应不是 JSON'
            else:
                j = body
        self.done.emit(job['seq'], job['kind'], j, why)

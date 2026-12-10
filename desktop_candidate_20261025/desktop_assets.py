# -*- coding: utf-8 -*-
"""原作素材的静止图像（第三阶段）：只从本机只读后端 GET 立绘 / 背景 / CG 的 PNG。

・URL 只由检查过的工程字段重建：固定 http://127.0.0.1:端口 + 固定接口路径 + 编码后的参数
  （同现行 Studio 的 rtPngUrl / gxPngUrl）；不使用工程或回应里的 URL、路径。
・只发 GET portrait.png / graphic.png（第二十四阶段另有原作回看头像 speaker-avatar.png）；不发登记、写入或其他请求。不使用代理；拒绝重定向。
・QNetworkAccessManager 异步读取（GUI 线程不等待）；无通信超时 + 整体超时；回应字节数与解码像素有上限；小的 LRU 缓存。
・身体 / 资源指纹（body_sha256 / payload_sha256）写在请求里由后端核对；解码后的画布尺寸必须与工程证据一致。
  后端素材队列忙时自动稍后再读，其他错误可点「重新读取图像」。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import struct
import tempfile
import threading
import time
from collections import OrderedDict, deque
from functools import lru_cache
from urllib.parse import quote

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

import desktop_model as M

HOST = '127.0.0.1'
DEFAULT_PORT = 18826
API_PATH = '/api/gui-runtime/'
ENDPOINTS = ('portrait.png', 'graphic.png', 'speaker-avatar.png')
KIND_ENDPOINT = {'portrait': 'portrait.png', 'graphic': 'graphic.png', 'avatar': 'speaker-avatar.png'}
RAW_IMAGE_MIME = 'application/x-fvp-image'
RAW_IMAGE_MAGIC = b'FVPIMG01'
RAW_HEADER_SIZE = 20
_CACHE_MAGIC = b'FVPCAC01'
_CACHE_HEADER_SIZE = 120
_CACHE_MAX_FILES = 128
_CACHE_MAX_BYTES = 512 * 1024 * 1024
MAX_PIXELS = 24_000_000            # 与后端的只读预览上限相同
MAX_REPLY_BYTES = 96 * 1024 * 1024 + 64
MAX_ERROR_BYTES = 64 * 1024
IDLE_TIMEOUT_MS = 15000            # 无通信超时（QNetworkRequest.setTransferTimeout）
TOTAL_TIMEOUT_MS = 45000           # 整体超时（自己的计时器）
CACHE_BYTES = 512 * 1024 * 1024
CACHE_ITEMS = 64
MAX_PARALLEL = 4                   # 与后端 BoundedSemaphore(4) 对齐，允许背景与多张立绘并行读取
MAX_PARALLEL_REVALIDATE = 4        # 轻量 304 核验（不占用后端重解码名额）的并发上限
_BODY_BAD = re.compile(r'[\x00-\x1f\x7f]')
_CACHE_RETRY_SENTINEL = '__FVP_CACHE_RETRY__'
_BACKEND_BUSY = '__FVP_BACKEND_BUSY__'
_PUMP_EVENT_TYPE = QEvent.Type(QEvent.registerEventType())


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


def _original_spec(origin, name, meta, expr=None):
    params = [('path', origin['path']), ('name', name), ('expression', expr)]
    spec = ImageSpec('hcb', params, (meta['width'], meta['height']), name)
    return {'spec': spec, 'why': '', 'builtin': False}


@lru_cache(maxsize=2)
def _project_runtime(root):
    from fvp_studio.gui_runtime import GuiRuntime, Source
    return GuiRuntime([Source('studio', root.name, root, 'graph_bs.bin')])


def read_original(params, expected):
    # Resolve imported graphics against the selected HCB's own game directory.
    from pathlib import Path
    import sys
    import desktop_launcher as launcher
    if launcher.ROOT not in sys.path:
        sys.path.append(launcher.ROOT)
    from fvp_studio.original_import import original_asset_record
    from fvp_studio.resource_builder import decoded_bin_entry_image
    path = Path(params['path'])
    if path.suffix.lower() != '.hcb' or not path.is_file():
        return None, '原作目录不可用'
    if params.get('category') == 'cg':
        runtime = _project_runtime(path.resolve().parent)
        pixels, _, _ = runtime.graphics.raw('studio', 'cg', params['archive'], params['resource'],
                                            params['frame'], params['payload_sha256'])
        return decode_fvp_image(pixels, expected)
    name = params['name']
    if name.startswith('CHR_') and params.get('expression') is not None and '吹出' not in name:
        runtime = _project_runtime(path.resolve().parent)
        pixels, _, _ = runtime.portrait_raw('studio', name, params['expression'])
        return decode_fvp_image(pixels, expected)
    sakura = path.name.lower() == 'sakura.hcb'
    card = re.fullmatch(r'(?:eyecatch_|cut_|sd_|ITEM_|EF_)[a-z0-9_]+|BG[0-9]+_[0-9]+', name, re.I)
    if not (card or sakura or path.name in ('.Hoshimemo_HD.hcb', 'Hoshimemo_HD.hcb')):
        return None, '原作目录不可用'
    root = path.resolve().parent
    # Any original bubble body (base + _吹出L/R); frame() still requires graph_bs.bin,
    # a valid frame index and the pixel limit, so this does not open arbitrary paths.
    bubble = (not sakura and type(params.get('expression')) is int
              and bool(re.fullmatch(r'CHR_[^\\/:*?"<>|_.]+(?:_[^\\/:*?"<>|_.]+)+_吹出[LR]', name)))
    if not card and sakura and not re.fullmatch(r'bu_effect[0-9]+_[LNMU]_[0-9]+|snow[0-9]{3}|particle[0-9]{3}|cracker001|diss[0-9]{2}|EF_e08(?:_[B-KM-O])?|EF_e17_1', name):
        return None, '选段图像不在樱花萌放范围内'
    if not card and not sakura and not bubble and not re.fullmatch(r'bu_effect[46]_[NL]_[12]|diss(?:[0-3][0-9]|4[0-8])|line_[abc]|mag_ef100_[1-8]|EF_e08_B|BG063_020_parts[12]', name):
        return None, '选段图像不在原作范围内'
    archive = root / ('graph_bs.bin' if bubble else 'graph.bin')

    def frame(resource, index):
        info, _ = original_asset_record(root, resource)
        if (info['archive'] != archive.name or not 0 <= index < info['frame_count']
                or info['width'] * info['height'] > MAX_PIXELS):
            raise ValueError('原作图像或帧号无效')
        pixels, _ = decoded_bin_entry_image(archive, info['entry_index'], index)
        return pixels, info
    image, _ = frame(name, 0)
    if image.size != expected:
        return None, '原作图像尺寸发生变化'
    if bubble:
        face, info = frame(name + '_表情', params['expression'])
        image.alpha_composite(face, (info['offset_x'], info['offset_y']))
    return QImage(image.tobytes(), *expected, QImage.Format.Format_RGBA8888).copy(), ''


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
        if (spec and origin and a['ext']['category'] == 'cg'
                and a['ext']['source'] == origin['sourceId']):
            params = (('path', origin['path']), *spec.params)
            spec = ImageSpec('hcb', params, spec.expected, spec.label)
        return {'spec': spec, 'why': why, 'builtin': False}

    origin = P.data.get('originalHcb')
    def portrait(b, expr):
        if (origin and b and b.get('ext') and ('吹出' in b.get('res', '') or
                (origin.get('partialImport') and b['ext']['source'] == origin['sourceId']))):
            return _original_spec(origin, b['res'], b['ext']['image'], expr)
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
    if S.get('bgPrev') and S['bgPrev'] != S.get('bg') and (S.get('maskPreview') or S.get('bgMix', 1) < 1):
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
    if origin:
        names = []
        if S.get('maskPreview'):
            names.append(S['maskPreview'][0])
        fx = S.get('actorFx')
        if fx and S['actors'].get(fx['target'], {}).get('vis'):
            names.extend(fx['p']['images'])
        preset = (S.get('particle') or {}).get('preset')
        names.extend(layer['name'] for layer in M.particle_layers(P, preset))
        sprite = M.SAKURA_PARTICLES.get(preset)
        if sprite and origin.get('sourceId') == 'sakura' and sprite in origin['images']:
            names.append(sprite)
        for effect in S.get('stageFx', {}).values():
            names.extend(effect['images'])
            if effect.get('previous'):
                names.extend(effect['previous']['images'])
        out['overlays'] = {name: _original_spec(origin, name, origin['images'][name]) for name in names}
    # 第三十三阶段：图片字幕 ED 的图片（同背景 / CG 的读取与缓存）
    T = S.get('text') if M.is_obj(S.get('text')) else None
    out['ed'] = gx(T.get('image')) if T and T.get('kind') == 'ed' and T.get('image') else None
    return out


def plan_specs(plan):
    entries = [plan.get(k) for k in ('bg', 'cg', 'bg_prev', 'cg_prev', 'ed')]
    for k in ('actors', 'actors_from', 'actors_old', 'overlays'):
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


def _parse_fvp_header(mv, total_len, expected=None, max_pixels=MAX_PIXELS):
    """核对 FVPIMG01 20 字节头部与总字节数。返回 (w, h, fmt_code, bpp, qfmt, target_fmt, why)。"""
    if len(mv) < RAW_HEADER_SIZE or bytes(mv[:8]) != RAW_IMAGE_MAGIC:
        return 0, 0, 0, 0, None, None, '回应不是可读取的图像包'
    w, h, fmt_code = struct.unpack_from('<III', mv, 8)
    if w <= 0 or h <= 0 or w * h > max_pixels:
        return 0, 0, 0, 0, None, None, f'图像 {w}×{h} 超过预览上限'
    if expected and (w, h) != tuple(expected):
        return 0, 0, 0, 0, None, None, f'画布 {w}×{h} 与工程证据 {expected[0]}×{expected[1]} 不一致'
    if fmt_code == 1:
        bpp, qfmt, target_fmt = 3, QImage.Format.Format_BGR888, QImage.Format.Format_RGB32
    elif fmt_code == 2:
        bpp, qfmt, target_fmt = 4, QImage.Format.Format_ARGB32_Premultiplied, None
    elif fmt_code == 3:
        bpp, qfmt, target_fmt = 4, QImage.Format.Format_RGBA8888, QImage.Format.Format_ARGB32_Premultiplied
    else:
        return 0, 0, 0, 0, None, None, '图像包像素格式不支持'
    if total_len != RAW_HEADER_SIZE + w * h * bpp:
        return 0, 0, 0, 0, None, None, '图像包长度与画布尺寸不一致'
    return w, h, fmt_code, bpp, qfmt, target_fmt, ''


def decode_fvp_image(data, expected=None, max_pixels=MAX_PIXELS):
    """解码本机无损原生像素包（FVPIMG01）：核对尺寸与长度，直接转为 Qt 原生画布格式（RGB32 / ARGB32_Premultiplied）。"""
    if hasattr(data, 'parts'):  # 本地读取的 BGR 图像分开提供包头和像素
        header, pixels = data.parts
    else:
        packet = memoryview(data)
        header, pixels = packet[:RAW_HEADER_SIZE], packet[RAW_HEADER_SIZE:]
    w, h, _, bpp, qfmt, target_fmt, why = _parse_fvp_header(
        header, RAW_HEADER_SIZE + len(pixels), expected, max_pixels)
    if why:
        return None, why
    img = QImage(pixels, w, h, w * bpp, qfmt)
    if img.isNull():
        return None, '图像包解码失败'
    out = img.convertToFormat(target_fmt) if target_fmt is not None else img.copy()
    if out.isNull():
        return None, '图像格式转换失败'
    return out, ''


def _default_disk_cache_dir():
    env = os.environ.get('FVP_DESKTOP_ASSET_CACHE_DIR')
    if env is not None:
        return env.strip() or None
    base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
    return os.path.join(base, 'FVPStudioDesktop', 'stage_image_cache_v1')


class _DiskCache:
    """只供桌面端使用的服务端核验磁盘缓存（键＝spec.key 的 SHA-256；必须经本机后端 304 核对后才采用）。"""

    def __init__(self, root=None):
        self.root = _default_disk_cache_dir() if root is None else root

    def _path(self, key):
        if not self.root:
            return None
        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()
        return os.path.join(self.root, digest + '.fvpc')

    def peek(self, key, expected):
        """仅读 120 字节头部，返回 (content_id, path) 或 None。不信任未核验像素。"""
        path = self._path(key)
        if not path:
            return None
        try:
            st = os.stat(path)
            if st.st_size < _CACHE_HEADER_SIZE:
                return None
            with open(path, 'rb') as f:
                hdr = f.read(_CACHE_HEADER_SIZE)
        except OSError:
            return None
        if len(hdr) != _CACHE_HEADER_SIZE or hdr[:8] != _CACHE_MAGIC:
            return None
        cid = hdr[8:72].decode('ascii', 'ignore')
        if not M.full(M.SHA256_RE, cid):
            return None
        if hdr[72:104] != hashlib.sha256(key.encode('utf-8')).digest():
            return None
        w, h, qfmt_code, plen = struct.unpack_from('<IIII', hdr, 104)
        if qfmt_code not in (1, 2) or (expected and (w, h) != tuple(expected)):
            return None
        if plen != w * h * 4 or st.st_size != _CACHE_HEADER_SIZE + plen:
            return None
        return cid.lower(), path

    @staticmethod
    def load(path, key, expected, expected_cid):
        """（工作线程）在后端 304 核验通过后直接零拷贝读入原生 Qt 像素。返回 QImage 或 None。"""
        try:
            with open(path, 'rb') as f:
                hdr = f.read(_CACHE_HEADER_SIZE)
                if len(hdr) != _CACHE_HEADER_SIZE or hdr[:8] != _CACHE_MAGIC:
                    return None
                cid = hdr[8:72].decode('ascii', 'ignore').lower()
                if cid != expected_cid.lower():
                    return None
                if hdr[72:104] != hashlib.sha256(key.encode('utf-8')).digest():
                    return None
                w, h, qfmt_code, plen = struct.unpack_from('<IIII', hdr, 104)
                if qfmt_code == 1:
                    qfmt = QImage.Format.Format_RGB32
                elif qfmt_code == 2:
                    qfmt = QImage.Format.Format_ARGB32_Premultiplied
                else:
                    return None
                if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
                    return None
                if expected and (w, h) != tuple(expected):
                    return None
                if plen != w * h * 4:
                    return None
                img = QImage(w, h, qfmt)
                if img.isNull() or img.bytesPerLine() != w * 4:
                    return None
                n = f.readinto(memoryview(img.bits())[:plen])
                if n != plen or f.read(1):
                    return None
                return img
        except OSError:
            return None

    def store(self, key, content_id, img):
        """（工作线程，异步）原子写入已验证图像并控制缓存目录大小上限。"""
        path = self._path(key)
        if not path or not content_id or not M.full(M.SHA256_RE, content_id):
            return
        qfmt = img.format()
        if qfmt == QImage.Format.Format_RGB32:
            qfmt_code = 1
        elif qfmt == QImage.Format.Format_ARGB32_Premultiplied:
            qfmt_code = 2
        else:
            return
        w, h = img.width(), img.height()
        row_bytes = w * 4
        if w <= 0 or h <= 0 or img.bytesPerLine() != row_bytes:
            return
        plen = row_bytes * h
        if plen > _CACHE_MAX_BYTES // 2:
            return
        try:
            os.makedirs(self.root, exist_ok=True)
            hdr = (
                _CACHE_MAGIC
                + content_id.lower().encode('ascii')
                + hashlib.sha256(key.encode('utf-8')).digest()
                + struct.pack('<IIII', w, h, qfmt_code, plen)
            )
            fd, tmp = tempfile.mkstemp(prefix='.fvpc_', suffix='.tmp', dir=self.root)
            try:
                with os.fdopen(fd, 'wb') as f:
                    f.write(hdr)
                    f.write(memoryview(img.constBits())[:plen])
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            self._prune()
        except OSError:
            pass

    def remove(self, key):
        path = self._path(key)
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _prune(self):
        if not self.root:
            return
        try:
            entries = []
            total = 0
            with os.scandir(self.root) as it:
                for ent in it:
                    if not ent.name.endswith('.fvpc') or not ent.is_file():
                        continue
                    st = ent.stat()
                    total += st.st_size
                    entries.append((st.st_mtime_ns, st.st_size, ent.path))
            if len(entries) <= _CACHE_MAX_FILES and total <= _CACHE_MAX_BYTES:
                return
            entries.sort()
            remaining = len(entries)
            for _, sz, p in entries:
                if remaining <= _CACHE_MAX_FILES and total <= _CACHE_MAX_BYTES:
                    break
                try:
                    os.unlink(p)
                    total -= sz
                    remaining -= 1
                except OSError:
                    pass
        except OSError:
            pass


def error_text(status, body, *, retry_busy=False):
    """后端错误回应（JSON：{ok:false, error:{code, message}}）的简短说明；不是 JSON 时只写状态码。"""
    msg = ''
    try:
        j = json.loads(bytes(body[:MAX_ERROR_BYTES]).decode('utf-8'))
        e = j.get('error') if isinstance(j, dict) else None
        if retry_busy and status == 503 and isinstance(e, dict) and e.get('code') == 'busy':
            return _BACKEND_BUSY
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
    _rdone = Signal(str, object, str)      # 远端图像解码（工作线程 → GUI 线程）

    def __init__(self, port=DEFAULT_PORT, parent=None):
        # 必须有 Qt 父对象：没有父对象、被 Python 回收时，网络管理器的内部清理会在之后的事件处理中崩溃（已复现）。
        # 主窗口传入自己；没给时挂到应用程序上，随应用一起结束。
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self._cache = OrderedDict()   # key → QPixmap
        self._cache_bytes = 0
        self._failed = {}             # key → 原因
        self._busy_retry = {}         # key → (deadline, delay_ms) while waiting for backend capacity
        self._queue = deque()         # 等待中的 ImageSpec
        self._queued = set()
        self._running = {}            # key → job
        self.loaded = 0
        self.failed = 0
        self.local_path = None        # 本地 PNG：(asset, file) → 托管文件路径或 None（主窗口给）
        self._disk = _DiskCache()
        self._pool, self._disk_pool, self._closed, self._lgen, self._rgen = None, None, False, 0, 0
        self._tls = threading.local()
        self._conns_lock = threading.Lock()
        self._conns = set()
        self._pump_pending = False
        self._ldone.connect(self._on_local)
        self._rdone.connect(self._on_remote)

    def _ensure_pool(self):
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL + MAX_PARALLEL_REVALIDATE, thread_name_prefix='fvp-img')
        return self._pool

    def _ensure_disk_pool(self):
        if self._disk_pool is None:
            self._disk_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='fvp-cache')
        return self._disk_pool

    def _get_conn(self, port):
        conn = getattr(self._tls, 'conn', None)
        if conn is not None and getattr(self._tls, 'port', None) == port and conn.sock is not None:
            return conn, True
        if conn is not None:
            self._drop_conn(conn)
        conn = http.client.HTTPConnection(HOST, port, timeout=IDLE_TIMEOUT_MS / 1000.0)
        conn.connect()
        try:
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        self._tls.conn = conn
        self._tls.port = port
        with self._conns_lock:
            self._conns.add(conn)
        return conn, False

    def _drop_conn(self, conn):
        if getattr(self._tls, 'conn', None) is conn:
            self._tls.conn = None
            self._tls.port = None
        with self._conns_lock:
            self._conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass

    def close(self):
        """窗口关闭：工作线程里还没开始的本地 / 远端解码取消，迟到的结果不采用。"""
        self._closed = True
        self._busy_retry.clear()
        self._pump_pending = False
        self._lgen += 1
        self._rgen += 1
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                sock = conn.sock
                if sock is not None:
                    sock.close()
                conn.close()
            except Exception:
                pass
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        if self._disk_pool is not None:
            self._disk_pool.shutdown(wait=False, cancel_futures=True)
            self._disk_pool = None

    def _start_local(self, spec):
        key = spec.key
        if self._closed:
            return
        params = dict(spec.params)
        if spec.kind == 'local':
            self.local_seen = True
        try:
            path = self.local_path(params.get('asset'), params.get('file')) if spec.kind == 'local' and self.local_path else None
        except (OSError, ValueError):
            path = None
        pool = self._ensure_pool()
        self._running[key] = {'spec': spec, 'local': True, 'gen': self._lgen}
        gen = self._lgen

        def work():
            try:
                if spec.kind == 'hcb':
                    img, why = read_original(params, spec.expected)
                else:
                    img, why = read_local(path, spec.expected)
            except Exception as e:  # 读取出错也要落到「失败」，不能一直显示读取中
                img, why = None, f'读取出错（{type(e).__name__}）'
            if not self._closed:
                self._ldone.emit(f'{gen}\n{key}', img, why)
        self._running[key]['future'] = pool.submit(work)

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
        if key in self._running or key in self._queued or key in self._busy_retry:
            return 'wait', ''
        return 'none', ''

    def busy(self):
        return bool(self._running or self._queue or any(k not in self._failed for k in self._busy_retry))

    # ---- 请求
    def request(self, spec):
        """缓存里有、正在读、已失败（需明确重新读取）都不再发。"""
        k = spec.key
        if k in self._running:
            self._running[k]['wanted'] = True
            return
        if k in self._cache or k in self._failed or k in self._queued or k in self._busy_retry:
            return
        if spec.kind in ('local', 'hcb'):   # 本地文件：不占后端读取的名额，直接交给工作线程
            self._start_local(spec)
            return
        self._queue.append(spec)
        self._queued.add(k)
        self._schedule_pump()

    def _schedule_pump(self):
        """合并同一同步调用栈里的多次请求 / keep_only，并在进入事件循环时优先于重绘立即派发。"""
        if not self._closed and not self._pump_pending:
            self._pump_pending = True
            QCoreApplication.postEvent(self, QEvent(_PUMP_EVENT_TYPE), int(Qt.EventPriority.HighEventPriority.value))

    def event(self, ev):
        if ev.type() == _PUMP_EVENT_TYPE:
            self._pump_deferred()
            return True
        return super().event(ev)

    def _pump_deferred(self):
        self._pump_pending = False
        self._pump()

    def keep_only(self, keys):
        """画面换了：还没开始的请求里不再需要的丢掉（正在读的读完放进缓存）。"""
        keep = set(keys)
        self._queue = deque(s for s in self._queue if s.key in keep)
        self._queued = {s.key for s in self._queue}
        for key, job in list(self._running.items()):
            job['wanted'] = key in keep
            # During scrubbing, skip stale local decodes still waiting in the worker queue.
            if not job['wanted'] and 'future' in job and job['future'].cancel():
                self._running.pop(key)
        for key in self._busy_retry.keys() - keep:
            self._busy_retry.pop(key)
            self._failed.pop(key, None)

    def retry(self, keys):
        """明确的「重新读取」：只清掉这些键的失败记录（下一次画面需要时重新请求）。"""
        n = 0
        for k in keys:
            if self._failed.pop(k, None) is not None:
                self._busy_retry.pop(k, None)
                n += 1
        return n

    # ---- 内部
    def _pump(self):
        if self._closed:
            return
        active_heavy = sum(
            1 for j in self._running.values()
            if not j.get('local') and not j.get('decoding') and not j.get('revalidate')
        )
        active_reval = sum(
            1 for j in self._running.values()
            if not j.get('local') and not j.get('decoding') and j.get('revalidate')
        )
        while self._queue:
            spec = self._queue[0]
            cache_hit = self._disk.peek(spec.key, spec.expected) if spec.kind in ('graphic', 'portrait') else None
            if cache_hit is not None:
                if active_reval >= MAX_PARALLEL_REVALIDATE:
                    break
                self._queue.popleft()
                self._queued.discard(spec.key)
                self._start(spec, cache_hit=cache_hit)
                active_reval += 1
            else:
                if active_heavy >= MAX_PARALLEL:
                    break
                self._queue.popleft()
                self._queued.discard(spec.key)
                self._start(spec, bypass_cache=True)
                active_heavy += 1

    def _fail(self, key, why):
        self._failed[key] = why
        self.failed += 1
        self.changed.emit(key)

    def _start(self, spec, bypass_cache=False, cache_hit=None):
        key = spec.key
        try:
            url = build_url(spec, self.port)
        except (ValueError, UnicodeEncodeError) as e:
            self._fail(key, f'请求无法构造：{e}')
            return
        if not is_trusted_url(url, self.port):
            self._fail(key, '拒绝：不是本机只读图像接口')
            return
        use_raw = spec.kind in ('graphic', 'portrait')
        if use_raw and not bypass_cache and cache_hit is None:
            cache_hit = self._disk.peek(key, spec.expected)
        pool = self._ensure_pool()
        preload_fut = None
        if cache_hit is not None:
            # Overlap SSD read with loopback 304 revalidation; result is NEVER exposed unless server confirms 304.
            preload_fut = pool.submit(self._disk.load, cache_hit[1], key, spec.expected, cache_hit[0])
        port = self.port
        req_target = url.path() + '?' + url.query(QUrl.ComponentFormattingOption.FullyEncoded)
        headers = {
            'Accept': f'{RAW_IMAGE_MIME}, image/png' if use_raw else 'image/png',
            'Connection': 'keep-alive',
        }
        if cache_hit is not None:
            headers['If-None-Match'] = f'"{cache_hit[0]}"'
        gen = self._rgen
        job = {
            'spec': spec,
            'cache_hit': cache_hit,
            'revalidate': cache_hit is not None,
            'decoding': False,
            'gen': gen,
        }
        self._running[key] = job
        disk = self._disk

        def work():
            deadline = time.monotonic() + TOTAL_TIMEOUT_MS / 1000.0
            try:
                status = None
                ctype = ''
                etag = ''
                cid = ''
                redir = False
                body_mv = None
                direct_img = None
                direct_err = ''
                err_why = ''

                def read_exact_into(resp_obj, dst_mv):
                    pos = 0
                    need = len(dst_mv)
                    while pos < need:
                        if self._closed:
                            return False
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError()
                        n = resp_obj.readinto(dst_mv[pos:])
                        if not n:
                            raise http.client.IncompleteRead(bytes(dst_mv[:pos]), need - pos)
                        pos += n
                    return True

                for attempt in range(2):
                    if self._closed:
                        return
                    conn = None
                    reused = False
                    try:
                        conn, reused = self._get_conn(port)
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            err_why = '读取超时'
                            self._drop_conn(conn)
                            break
                        conn.sock.settimeout(min(IDLE_TIMEOUT_MS / 1000.0, rem))
                        conn.request('GET', req_target, headers=headers)
                        resp = conn.getresponse()
                    except ConnectionRefusedError:
                        if conn is not None:
                            self._drop_conn(conn)
                        err_why = f'无法连接本机素材服务（{HOST}:{port}）'
                        break
                    except (TimeoutError, socket.timeout):
                        if conn is not None:
                            self._drop_conn(conn)
                        err_why = '读取超时'
                        break
                    except (http.client.HTTPException, OSError) as exc:
                        if conn is not None:
                            self._drop_conn(conn)
                        if reused and attempt == 0:
                            continue
                        err_why = f'读取失败：{M.trunc(str(exc), 50)}'
                        break

                    status = resp.status
                    ctype = resp.getheader('Content-Type') or ''
                    etag = (resp.getheader('ETag') or '').strip().strip('"')
                    cid = (resp.getheader('X-FVP-Content-Id') or '').strip()
                    loc = resp.getheader('Location')
                    redir = (loc is not None and 300 <= status < 400) or (300 <= status < 400 and status != 304)
                    cl_hdr = resp.getheader('Content-Length')
                    cl = None
                    if cl_hdr is not None:
                        try:
                            cl = int(cl_hdr)
                        except ValueError:
                            cl = None

                    if redir:
                        self._drop_conn(conn)
                        err_why = '后端要求重定向，已拒绝'
                        break
                    if cl is not None and cl > MAX_REPLY_BYTES:
                        self._drop_conn(conn)
                        err_why = '回应过大，已中止'
                        break

                    try:
                        if status == 304:
                            resp.read()
                            body_mv = memoryview(b'')
                        elif (status == 200 and ctype.lower().startswith(RAW_IMAGE_MIME)
                              and cl is not None and cl >= RAW_HEADER_SIZE):
                            hdr_buf = bytearray(RAW_HEADER_SIZE)
                            if not read_exact_into(resp, memoryview(hdr_buf)):
                                self._drop_conn(conn)
                                return
                            w, h, fmt_code, bpp, qfmt, _, hdr_why = _parse_fvp_header(
                                memoryview(hdr_buf), cl, spec.expected, MAX_PIXELS
                            )
                            if hdr_why:
                                self._drop_conn(conn)
                                direct_err = hdr_why
                                break
                            if fmt_code == 2:
                                img_buf = QImage(w, h, qfmt)
                                plen = w * h * 4
                                if img_buf.isNull() or img_buf.bytesPerLine() != w * 4:
                                    self._drop_conn(conn)
                                    direct_err = '图像包解码失败'
                                    break
                                if not read_exact_into(resp, memoryview(img_buf.bits())[:plen]):
                                    self._drop_conn(conn)
                                    return
                                direct_img = img_buf
                            else:
                                buf = bytearray(cl)
                                mv = memoryview(buf)
                                mv[:RAW_HEADER_SIZE] = hdr_buf
                                if not read_exact_into(resp, mv[RAW_HEADER_SIZE:]):
                                    self._drop_conn(conn)
                                    return
                                body_mv = mv
                        elif cl is not None and cl >= 0:
                            if cl == 0:
                                resp.read()
                                body_mv = memoryview(b'')
                            else:
                                buf = bytearray(cl)
                                mv = memoryview(buf)
                                if not read_exact_into(resp, mv):
                                    self._drop_conn(conn)
                                    return
                                body_mv = mv
                        else:
                            chunks = []
                            total = 0
                            while True:
                                if self._closed:
                                    self._drop_conn(conn)
                                    return
                                rem = deadline - time.monotonic()
                                if rem <= 0:
                                    raise TimeoutError()
                                chunk = resp.read(262144)
                                if not chunk:
                                    break
                                total += len(chunk)
                                if total > MAX_REPLY_BYTES:
                                    self._drop_conn(conn)
                                    err_why = '回应过大，已中止'
                                    break
                                chunks.append(chunk)
                            if err_why:
                                break
                            body_mv = memoryview(b''.join(chunks))
                    except (TimeoutError, socket.timeout):
                        self._drop_conn(conn)
                        err_why = '读取超时'
                        break
                    except (http.client.HTTPException, OSError) as exc:
                        self._drop_conn(conn)
                        err_why = f'读取失败：{M.trunc(str(exc), 50)}'
                        break

                    if resp.will_close:
                        self._drop_conn(conn)
                    break

                if self._closed:
                    return
                if err_why:
                    self._rdone.emit(f'{gen}\n{key}', None, err_why)
                    return

                if status == 304:
                    if not cache_hit:
                        self._rdone.emit(f'{gen}\n{key}', None, '后端返回 304 但本地无对应缓存')
                        return
                    if etag and M.full(M.SHA256_RE, etag) and etag.lower() != cache_hit[0]:
                        self._rdone.emit(f'{gen}\n{key}', None, _CACHE_RETRY_SENTINEL)
                        return
                    if preload_fut is not None:
                        img = preload_fut.result()
                    else:
                        img = disk.load(cache_hit[1], key, spec.expected, cache_hit[0])
                    if img is None:
                        if not self._closed:
                            self._rdone.emit(f'{gen}\n{key}', None, _CACHE_RETRY_SENTINEL)
                        return
                    if not self._closed:
                        self._rdone.emit(f'{gen}\n{key}', img, '')
                    return

                if status != 200:
                    why = error_text(status, bytes(body_mv[:MAX_ERROR_BYTES]) if body_mv is not None else b'', retry_busy=True)
                    if status in (404, 409, 422):
                        disk.remove(key)
                    self._rdone.emit(f'{gen}\n{key}', None, why)
                    return

                if direct_err:
                    self._rdone.emit(f'{gen}\n{key}', None, direct_err)
                    return

                if direct_img is not None:
                    img, decode_why = direct_img, ''
                else:
                    if len(body_mv) > MAX_REPLY_BYTES:
                        self._rdone.emit(f'{gen}\n{key}', None, '回应过大')
                        return
                    if not (ctype.lower().startswith(RAW_IMAGE_MIME) or ctype.lower().startswith('image/png')):
                        self._rdone.emit(f'{gen}\n{key}', None, '回应不是 PNG')
                        return
                    if (ctype.lower().startswith('image/png') and etag and M.full(M.SHA256_RE, etag)
                            and hashlib.sha256(body_mv).hexdigest() != etag.lower()):
                        self._rdone.emit(f'{gen}\n{key}', None, '传输校验不一致')
                        return
                    if ctype.lower().startswith(RAW_IMAGE_MIME):
                        img, decode_why = decode_fvp_image(body_mv, spec.expected)
                    else:
                        img, decode_why = decode_png(body_mv, spec.expected)
                        if img is not None:
                            target_fmt = (QImage.Format.Format_ARGB32_Premultiplied
                                          if img.hasAlphaChannel() else QImage.Format.Format_RGB32)
                            if img.format() != target_fmt:
                                img = img.convertToFormat(target_fmt)
                if img is None:
                    if not self._closed:
                        self._rdone.emit(f'{gen}\n{key}', None, decode_why or '解码失败')
                    return
                if not self._closed:
                    self._rdone.emit(f'{gen}\n{key}', img, '')
                if cid and M.full(M.SHA256_RE, cid) and not self._closed:
                    try:
                        self._ensure_disk_pool().submit(disk.store, key, cid, img)
                    except RuntimeError:
                        pass
            except Exception as e:
                if not self._closed:
                    self._rdone.emit(f'{gen}\n{key}', None, f'处理回应时出错（{type(e).__name__}）')

        pool.submit(work)

    def _on_remote(self, tag, img, why):
        gen, key = tag.split('\n', 1)
        job = self._running.get(key)
        if self._closed or job is None or job.get('local') or str(job.get('gen')) != gen:
            return
        self._running.pop(key, None)
        if why == _BACKEND_BUSY:
            if job.get('wanted', True):
                self._defer_busy(job['spec'])
            self._pump()
            return
        if why == _CACHE_RETRY_SENTINEL:
            self._disk.remove(key)
            self._start(job['spec'], bypass_cache=True)
            return
        self._busy_retry.pop(key, None)
        if img is None:
            self._fail(key, why or '读取失败')
        else:
            self._put(key, QPixmap.fromImage(img))
            self.loaded += 1
            self.changed.emit(key)
        self._pump()

    def _defer_busy(self, spec):
        key = spec.key
        now = time.monotonic()
        deadline, last_delay = self._busy_retry.get(key, (now + TOTAL_TIMEOUT_MS / 1000, 125))
        if now >= deadline:
            self._fail(key, '素材服务持续繁忙，可重新读取图像')
            return
        delay = min(2 * last_delay, 2000)
        ticket = (deadline, delay)
        self._busy_retry[key] = ticket

        def enqueue():
            if self._closed or self._busy_retry.get(key) is not ticket:
                return
            self._queue.append(spec)
            self._queued.add(key)
            self._schedule_pump()

        QTimer.singleShot(delay, self, enqueue)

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

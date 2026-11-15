# -*- coding: utf-8 -*-
"""第三十四阶段：背景模糊＝原作里成对的「清晰 / 模糊」背景（同现行 Studio 的 blurPair / blurPairProblem / blurLayer）。

・只在 health 声明 capabilities.background_blur_pair 与 background_blur_contract（fvp-gui-background-blur/1）时向本机后端
  只读 GET background-blur-pair?source&archive&resource（一次一个）；没有配对（422 / 404）就写明，不按文件名推测、不用本地滤镜。
・回包按 graphic 画布证据核对：清晰图＝登记的这张背景（来源 / 档案 / 资源 / 指纹 / 画布一致），模糊图证据完整、比例相同，
  uses_generated_blur 必须是 false。配对结果按登记背景的完整身份缓存（只属于本次会话，不写工程）。
・模糊图本身走现有的 graphic.png 读取与缓存（desktop_assets.graphic_spec / AssetLoader），这里不读 PNG、不算指纹。
"""
from __future__ import annotations

from collections import deque
from urllib.parse import quote

from PySide6.QtCore import QObject, Signal

import desktop_asset_import as AI
import desktop_assets as DA
import desktop_model as M

BLUR_CONTRACT, BLUR_PAIR_SCHEMA = 'fvp-gui-background-blur/1', 'fvp-gui-background-blur-pair/1'
ID_KEYS = ('source', 'category', 'archive', 'resource', 'frame', 'frame_count', 'width', 'height', 'sha256', 'entry_index',
           'category_basis')


def blur_caps(h):
    """health → {'ok', 'why'}（同 blurUnavailable）。"""
    c = h.get('capabilities') if M.is_obj(h) else None
    k = h.get('background_blur_contract') if M.is_obj(h) else None
    ok = M.is_obj(c) and c.get('background_blur_pair') is True and M.is_obj(k) and k.get('schema') == BLUR_CONTRACT
    return {'ok': bool(ok), 'why': '' if ok else '这个后端还不支持背景模糊（background_blur_pair）'}


def ev_key(d):
    """登记背景的完整身份（同 gxEvKey 的字段）：配对缓存的键。"""
    return tuple(str(d.get(k) if d.get(k) is not None else '') for k in ID_KEYS)


def pair_problem(j, d):
    """同 blurPairProblem：'' ＝可以用。"""
    if not M.is_obj(j) or j.get('schema') != BLUR_PAIR_SCHEMA or j.get('uses_generated_blur') is not False:
        return '后端的回应不是原作的模糊背景配对'
    s, b = j.get('sharp'), j.get('blur')
    if AI.graphic_problem(s, {'source': d['source'], 'category': 'background', 'archive': d['archive'], 'resource': d['resource']}):
        return '清晰背景与登记的不一致'
    if (s['identity'].get('payload_sha256') != d['sha256'] or s['image'].get('width') != d['width']
            or s['image'].get('height') != d['height']):
        return '清晰背景的画布证据与登记的不一致'
    r = {'source': d['source'], 'category': 'background',
         'archive': b['identity'].get('archive', '') if M.is_obj(b) and M.is_obj(b.get('identity')) else '',
         'resource': b.get('resource', '') if M.is_obj(b) else ''}
    if (not M.gx_archive_ok(r['archive']) or not M.gx_res_ok(r['resource']) or r['resource'] == d['resource']
            or AI.graphic_problem(b, r)):
        return '模糊背景的画布证据不完整'
    if abs(b['image']['width'] / b['image']['height'] - d['width'] / d['height']) > d['width'] / d['height'] * .005:
        return '模糊背景与清晰背景的画布比例不同'
    return ''


def blur_def(j, d):
    b = j['blur']
    return {'source': d['source'], 'category': 'background', 'archive': b['identity']['archive'], 'resource': b['resource'],
            'frame': 0, 'frame_count': b['image']['frame_count'], 'width': b['image']['width'], 'height': b['image']['height'],
            'sha256': b['identity']['payload_sha256'], 'entry_index': b['identity']['entry_index'],
            'category_basis': str(b.get('category_basis') or ''), 'fit': d.get('fit')}


class BlurPairs(QObject):
    """背景模糊配对：pair(登记的背景) → {'state': checking / ok / none / off / error, 'why', 'spec'（模糊图的 ImageSpec）}。
    changed() 在一份配对读好 / 失败时发出（舞台据此重画）。"""
    changed = Signal()

    def __init__(self, port=DA.DEFAULT_PORT, parent=None, reader=None):
        super().__init__(parent)
        self.caps = lambda: {'ok': False, 'why': '还没有读到后端能力'}      # 主窗口提供：blur_caps 的结果
        self.reader = reader or DA.MovieReader(port, self)                 # 现有的只读 JSON GET（一次一个）
        self.reader.done.connect(self._done)
        self.cache, self.queue, self.cur = {}, deque(), None

    def pair(self, d):
        if not M.is_obj(d) or d.get('category') != 'background':
            return {'state': 'none', 'why': '不是原作背景（内置示意背景没有原作模糊图）'}
        cap = self.caps() or {}
        if not cap.get('ok'):
            return {'state': 'off', 'why': cap.get('why') or '这个后端还不支持背景模糊'}
        k = ev_key(d)
        v = self.cache.get(k)
        if v is None:
            v = self.cache[k] = {'state': 'checking', 'why': '正在读取原作模糊图…', 'spec': None}
            self.queue.append((k, dict(d)))
            self._pump()
        return v

    def retry(self):
        """明确的「重新读取图像」：读取失败的配对作废，下次需要时再读。"""
        n = 0
        for k in [k for k, v in self.cache.items() if v['state'] == 'error']:
            del self.cache[k]
            n += 1
        return n

    def reset(self):
        """换工程 / 后端能力变了：全部作废，进行中的回包不采用。"""
        self.cache.clear()
        self.queue.clear()
        self.cur = None
        self.reader._abort()

    def close(self):
        self.reset()
        self.reader.close()

    def _pump(self):
        if self.cur is not None or not self.queue:
            return
        k, d = self.queue.popleft()
        q = '&'.join(f'{f}={quote(str(d[f]), safe="")}' for f in ('source', 'archive', 'resource'))
        seq = self.reader.get('blur', q, path='background-blur-pair')
        self.cur = (seq, k, d)

    def _done(self, seq, kind, j, why):
        cur = self.cur
        if kind != 'blur' or cur is None or cur[0] != seq:
            return                                      # 已作废的请求（换工程 / 重置）：不采用
        self.cur = None
        _, k, d = cur
        v = self.cache.get(k)
        if v is not None and v['state'] == 'checking':
            if j is None:
                none = 'HTTP 422' in why or 'HTTP 404' in why
                v.update(state='none' if none else 'error',
                         why=f'原作里没有与「{M.trunc(d["resource"], 30)}」配对的模糊背景（不按文件名推测）' if none
                         else f'读取原作模糊图失败：{why}')
            else:
                bad = pair_problem(j, d)
                if bad:
                    v.update(state='error', why=bad)
                else:
                    spec, swhy = DA.graphic_spec(blur_def(j, d))
                    v.update(state='ok' if spec else 'error', why=swhy, spec=spec)
        self._pump()
        self.changed.emit()

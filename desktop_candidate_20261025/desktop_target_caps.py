# -*- coding: utf-8 -*-
"""第十阶段：按「输出目标」读取 CG 转场与点头的能力（只读 GET），并给出能不能用的判断。

・health（desktop_actions.CapabilityProbe 已读）里的 scene_export_contract.generic_targets：
  cg.transitions（fvp-native-cg-transition/1）与 portrait_nod（fvp-native-actor-nod/2）＝后台是否已载入这两项实现；
  没有＝「后台还没载入」，不写成「不支持」。
・输出目标＝作者在右栏选的那一款游戏（只属于本次会话，不写入工程）。默认取工程的来源（project.source），
  作者可以换；不按游戏名猜，不固定星空，也不借别的游戏的回应。
・对选中的那一款只读 GET：scene-export-target?source=ID（cg.transitions / portrait.nod），
  chapter-transition-catalog?source=ID（原作遮罩目录），遮罩缩略图 chapter-transition-mask?source=ID&mask=ID。
  地址只用 127.0.0.1:端口 与固定路径重建（不使用回应里的地址），不走代理、拒绝重定向，有超时与大小上限。
  失败不自动重试，作者点「重新读取能力」才再读。读取中 / 读取失败 / 回应不符 / 不支持分开写。
・不写游戏、不生成、不登记；支持＝后端按这款游戏的原生调用接上（runtime_verified＝false），不是游戏里实测通过。
"""
from __future__ import annotations

import json
import math
import re
import time
from urllib.parse import quote

from PySide6.QtCore import QCoreApplication, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest

import desktop_model as M
from desktop_assets import API_PATH, DEFAULT_PORT, HOST, valid_port

TI_SCHEMA, TI_PATH = 'fvp-gui-export-target/1', 'scene-export-target'
CAT_SCHEMA, CAT_PATH, MASK_PATH = 'fvp-gui-chapter-transition-catalog/1', 'chapter-transition-catalog', 'chapter-transition-mask'
NOD_SCHEMA = 'fvp-native-actor-nod/2'
CGTX_SCHEMA = 'fvp-native-cg-transition/1'
GSCOPE = 'native_dialogue_hook_new_test_copy'
CG_TX_METHODS = ('cut', 'dissolve', 'black', 'white', 'mask')     # CG 右栏的下拉只列这几种（遮盖 / 揭开仍用转场节拍）
MASK_RE = re.compile(r'diss[0-9]{2,3}')
JSON_MAX, PNG_MAX = 4 * 1024 * 1024, 2 * 1024 * 1024
# 第一次读取一款游戏（冷读取）后端要分析游戏文件，可能要几分钟：能力 / 目录给 10 分钟；超时只写「读取超时」，不当作不支持
TIMEOUT_MS = 600000
THUMB_TIMEOUT_MS = 30000
LEGACY_TARGET = 'hoshi'      # 现行 Studio 测试副本窗口的旧固定输出（列在最前，只是列表顺序，不是默认值）
# 第二十五阶段：游戏入口 / 文字编码（gui_target_selection 的 OPTION_FIELDS；只属于本次会话，按目标区分）。
# health 声明了入口选择约定时，读能力 / 遮罩目录 / 缩略图都带上这一组（缓存键也含这一组）；没声明的旧服务照旧不带。
ENTRY_Q = ('target_script', 'target_executable', 'target_encoding')


# ---------------------------------------------------------------- health 里的通用约定（纯函数）
def gen_from_health(h):
    """health → 这里用到的通用输出约定：{'ok', 'nod', 'cgtx', 'targets': [(id, 名称, 可用)], 'why'}。
    nod / cgtx 为 None＝后台还没载入这一项（旧服务）。只保留这几项，不保存其他字段。"""
    out = {'ok': False, 'nod': None, 'cgtx': None, 'stm': None, 'particle': None, 'targets': [], 'why': ''}
    if not M.is_obj(h):
        return dict(out, why='health 不是对象')
    k = h.get('scene_export_contract')
    g = k.get('generic_targets') if M.is_obj(k) else None
    if not M.is_obj(g) or g.get('scope') != GSCOPE or not isinstance(g.get('source_ids'), list):
        return dict(out, why='后端没有通用输出约定（旧版服务）')
    srcs = {s['id']: s for s in h.get('sources') or [] if M.is_obj(s) and M.is_str(s.get('id'))}
    ids = ([LEGACY_TARGET] if LEGACY_TARGET in srcs else []) + [i for i in g['source_ids'] if M.is_str(i) and i != LEGACY_TARGET]
    seen = []
    for i in ids:
        if i in seen or not M.full(M.RT_SOURCE_RE, i):
            continue
        seen.append(i)
        s = srcs.get(i) or {}
        out['targets'].append((i, s['name'] if M.is_str(s.get('name')) and s['name'] else i, s.get('available') is True))
    nod = g.get('portrait_nod')
    out['nod'] = dict(nod) if M.is_obj(nod) else None
    sb = g.get('same_beat')       # 同拍约定里的整幕转场方式（有 mask＝后台已载入场景内原作遮罩）
    tm = sb.get('transition_methods') if M.is_obj(sb) else None
    out['stm'] = [m for m in tm if M.is_str(m)] if isinstance(tm, list) else None
    cg = g.get('cg')
    tx = cg.get('transitions') if M.is_obj(cg) else None
    out['cgtx'] = dict(tx) if M.is_obj(tx) else None
    pt = g.get('particle')          # 第二十六阶段：粒子（None＝后台还没载入；约定由 desktop_particles 核对）
    out['particle'] = dict(pt) if M.is_obj(pt) else None
    out['ok'] = True
    return out


def target_name(gen, tid):
    for i, n, _ok in (gen or {}).get('targets') or []:
        if i == tid:
            return n
    return M.GAMES.get(tid, {}).get('name', tid) if tid else ''


# ---------------------------------------------------------------- 回应核对（纯函数）
def ti_problems(j, tid):
    if not M.is_obj(j):
        return ['回应不是 JSON 对象']
    bad = []
    if j.get('schema') != TI_SCHEMA:
        bad.append(f'schema 不是 {TI_SCHEMA}')
    if j.get('source') != tid:
        bad.append(f'回应的游戏「{M.trunc(str(j.get("source")), 24)}」不是这次读取的「{tid}」')
    if not M.is_obj(j.get('portrait')) or not M.is_obj(j.get('cg')):
        bad.append('缺少 portrait / cg')
    return bad


def cat_items(j, tid):
    """遮罩目录回应 → (问题, methods, [{'id', 'label', 'w', 'h'}])。ID / 名称不符合约定的条目不列出（不改写、不补）。"""
    if not M.is_obj(j):
        return '回应不是 JSON 对象', [], []
    if j.get('schema') != CAT_SCHEMA or j.get('source') != tid or not isinstance(j.get('methods'), list) \
            or not isinstance(j.get('items'), list) or j.get('runtime_verified') is not False:
        return '遮罩目录的回应与约定不符', [], []
    methods = [m for m in j['methods'] if m in M.TX_TYPES]
    items, seen = [], set()
    if 'mask' in methods:
        for it in j['items']:
            if not M.is_obj(it):
                continue
            i, lab = it.get('id'), it.get('label')
            if M.is_str(i) and MASK_RE.fullmatch(i) and i not in seen and M.is_str(lab) and len(lab) <= 64:
                seen.add(i)
                items.append({'id': i, 'label': lab.strip() or i, 'w': it.get('width'), 'h': it.get('height')})
    return '', methods, items


# ---------------------------------------------------------------- 能不能用（纯函数；caps＝主窗口给编辑器的能力：health 部分＋tgt 快照）
def _tgt(caps):
    return (caps or {}).get('tgt') or {}


def _health_why(caps):
    st = (caps or {}).get('state')
    if st == 'loading':
        return 'loading', '正在读取后端能力…'
    if st != 'ok':
        return 'offline', f'没有读到后端能力（{(caps or {}).get("why") or "未连接"}）'
    g = (caps or {}).get('gen') or {}
    if not g.get('ok'):
        return 'offline', g.get('why') or '后端没有通用输出约定'
    return '', ''


def _target_why(caps):
    t = _tgt(caps)
    tid = t.get('target')
    if not tid:
        return 'notarget', '还没有选输出目标（在下面选这次要输出到哪一款游戏）', None
    nm = t.get('name') or tid
    e = t.get('ti') or {}
    st = e.get('state', 'idle')
    if st == 'idle':
        return 'idle', f'还没有读取输出目标「{nm}」的能力（点「重新读取能力」）', None
    if st == 'loading':
        return 'loading', f'正在读取「{nm}」的能力…（第一次读取一款游戏可能要几分钟）', None
    if st != 'ok':
        return 'err', f'没能读取「{nm}」的能力：{e.get("why") or "未知原因"}（这不等于不支持；可以点「重新读取能力」）', None
    return '', '', e.get('info')


def _masks(caps, listed, nm):
    """目标回应列出的遮罩 ID 与遮罩目录（缩略图、名称）都有的才列出。返回 (遮罩, 原因)。"""
    cat = _tgt(caps).get('cat') or {}
    if cat.get('state', 'idle') in ('idle', 'loading'):
        return [], f'正在读取「{nm}」的遮罩目录…'
    if cat.get('state') != 'ok':
        return [], f'没能读取「{nm}」的遮罩目录：{cat.get("why") or "未知原因"}（不借别的游戏的目录，也不改用黑场）'
    ms = [it for it in cat['items'] if it['id'] in listed]
    return ms, '' if ms else f'「{nm}」没有可用的原作遮罩'


def stm_gate(caps):
    """场景内（普通节拍）原作遮罩：后台是否已载入（health 的 same_beat.transition_methods 有 mask）、输出目标的
    screen_transition（methods 有 mask、mask_dissolve_supported、masks）与遮罩目录。与 CG 是否支持无关。
    返回 {'state', 'why', 'masks', 'mask_why'}。"""
    out = {'state': '', 'why': '', 'masks': [], 'mask_why': ''}
    st, why = _health_why(caps)
    if st:
        return dict(out, state=st, why=why)
    if 'mask' not in (caps['gen'].get('stm') or []):
        return dict(out, state='oldh', why='后台还没载入场景内原作遮罩；重载后台后点「重新读取能力」')
    st, why, info = _target_why(caps)
    if st:
        return dict(out, state=st, why=why)
    nm = _tgt(caps).get('name') or _tgt(caps).get('target')
    k = info.get('screen_transition')
    if not M.is_obj(k) or k.get('supported') is not True:
        return dict(out, state='no', why=f'「{nm}」不能输出整幕转场')
    if 'masks' not in k and 'mask_message' not in k:
        return dict(out, state='oldt', why=f'「{nm}」的能力回应里还没有原作遮罩（后台还没载入；重载后点「重新读取能力」）')
    if 'mask' not in (k.get('methods') or []) or k.get('mask_dissolve_supported') is not True:
        msg = k.get('mask_message')
        return dict(out, state='no', why=f'「{nm}」没有接上原作遮罩' + (f'（{M.trunc(msg, 50)}）' if M.is_str(msg) and msg else ''))
    ms, mw = _masks(caps, [x for x in k.get('masks') or [] if M.is_str(x)], nm)
    return dict(out, state='ok', masks=ms, mask_why=mw)


def nod_gate(caps, mode='script'):
    """点头能不能新加 / 按 mode（script＝原作脚本单位与原作时长，pixels＝旧的编辑像素与固定时长）输出到选中的目标。
    返回 {'ok', 'state', 'why', 'factor', 'orig', 'units'}；factor＝目标 portrait.nod.script_y_factor（没有＝None）。"""
    out = {'ok': False, 'state': '', 'why': '', 'factor': None, 'orig': False, 'units': False}
    st, why = _health_why(caps)
    if st:
        return dict(out, state=st, why=why)
    g = caps['gen']
    if g.get('nod') is None:
        return dict(out, state='oldh', why='后台还没载入点头（重载后台后点「重新读取能力」）')
    if mode == 'script' and g['nod'].get('schema') != NOD_SCHEMA:
        return dict(out, state='oldh', why='后台载入的是旧版点头（只认编辑像素）：原作默认值要等后台重载后才能新加')
    st, why, info = _target_why(caps)
    if st:
        return dict(out, state=st, why=why)
    nm = _tgt(caps).get('name') or _tgt(caps).get('target')
    k = info['portrait'].get('nod') if M.is_obj(info.get('portrait')) else None
    if not M.is_obj(k):
        return dict(out, state='oldt', why=f'「{nm}」的能力回应里还没有点头（后台还没载入；重载后点「重新读取能力」）')
    f = k.get('script_y_factor')
    fac = float(f) if M.is_num(f) and math.isfinite(f) and f > 0 and k.get('script_units_supported') is True else None
    out.update(factor=fac, orig=k.get('original_timing_supported') is True, units=fac is not None)
    if k.get('supported') is not True or info['portrait'].get('supported') is not True:
        msg = k.get('message') if M.is_str(k.get('message')) else ''
        return dict(out, state='no', why=f'「{nm}」不能输出点头' + (f'：{M.trunc(msg, 60)}' if msg else ''))
    if mode == 'script' and fac is None:
        return dict(out, state='nounits', why=f'「{nm}」没有给出原作脚本单位的换算（script_y_factor）：原作默认值暂不可新加（不按 1.6875 或 75 像素代替）')
    if mode == 'script' and not out['orig']:
        return dict(out, state='notiming', why=f'「{nm}」没有接上原作时长（V3DMotionTest）：原作默认值暂不可新加')
    return dict(out, ok=True, state='ok')


def cgtx_gate(caps):
    """CG 转场在选中目标上能用的方式与遮罩。返回 {'state', 'why', 'methods', 'masks': [{'id', 'label', 'w', 'h'}], 'mask_why'}；
    state＝'ok' 时 methods 只含目标回应里有的（与 CG_TX_METHODS 的交集）。"""
    out = {'state': '', 'why': '', 'methods': [], 'masks': [], 'mask_why': ''}
    st, why = _health_why(caps)
    if st:
        return dict(out, state=st, why=why)
    if caps['gen'].get('cgtx') is None:
        return dict(out, state='oldh', why='后台还没载入 CG 转场；重载后台后点「重新读取能力」')
    st, why, info = _target_why(caps)
    if st:
        return dict(out, state=st, why=why)
    nm = _tgt(caps).get('name') or _tgt(caps).get('target')
    cg = info.get('cg')
    if not M.is_obj(cg) or cg.get('supported') is not True:
        return dict(out, state='no', why=f'「{nm}」暂不支持 CG')
    k = cg.get('transitions')
    if not M.is_obj(k):
        return dict(out, state='oldt', why=f'「{nm}」的能力回应里还没有 CG 转场（后台还没载入；重载后点「重新读取能力」）')
    if k.get('supported') is not True or not isinstance(k.get('methods'), list):
        return dict(out, state='no', why=f'「{nm}」不能给 CG 指定转场')
    methods = [m for m in CG_TX_METHODS if m in k['methods']]
    out.update(state='ok', methods=methods)
    if 'mask' in methods:
        out['masks'], out['mask_why'] = _masks(caps, [x for x in k.get('masks') or [] if M.is_str(x)], nm)
    elif isinstance(k.get('methods'), list):
        msg = k.get('mask_message')
        out['mask_why'] = f'「{nm}」没有原作遮罩' + (f'（{M.trunc(msg, 50)}）' if M.is_str(msg) and msg else '')
    return out


# ---------------------------------------------------------------- 读取（Qt，只读 GET）
class TargetCaps(QObject):
    """选中的输出目标的能力回应、遮罩目录与遮罩缩略图。一次只发一个请求；失败不自动重试。"""
    changed = Signal()
    stepped = Signal()   # 第十七阶段：真正开始读一项时（只给状态行用；changed 照旧只在选择改变 / 回应到达时发）

    def __init__(self, port=DEFAULT_PORT, parent=None):
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self.target = None
        self.name = ''
        self.ti, self.cat, self.thumbs = {}, {}, {}      # 键＝(目标, 这一组入口选项)；缩略图＝(键, 遮罩)
        self.opts, self.es, self.entry_ok = {}, {}, False  # 目标 → 这次会话选的入口 / 编码；目标 → 最近核对过的 entry_selection
        self._nam = None
        self._queue, self._job = [], None
        self.epoch = 0
        # 第十七阶段：只供观察的记录（time.monotonic()）。(种类, 键) → {epoch, queued, started, ended}；_run＝正在读的那一项
        self._times, self._run = {}, None

    # ---- 入口选项（第二十五阶段）
    def query(self, tid=None):
        """读这一款的能力 / 目录时带的选项（入口选择约定下＝作者选的那一组；旧服务＝空）。"""
        tid = self.target if tid is None else tid
        o = self.opts.get(tid) or {}
        return {k: o[k] for k in ENTRY_Q if k in o} if self.entry_ok else {}

    def key(self, tid=None):
        tid = self.target if tid is None else tid
        q = self.query(tid)
        return tid, tuple((k, q[k]) for k in ENTRY_Q if k in q)

    def set_entry_mode(self, ok):
        """health 是否声明了入口选择约定（主窗口在读到 health 后告诉这里）。变了＝按新的键读取。"""
        if bool(ok) != self.entry_ok:
            self.entry_ok = bool(ok)
            self.ensure()
            self.changed.emit()

    def set_options(self, tid, opts):
        """换游戏入口 / 文字编码（只属于本次会话，不改工程与来源登记）。只重读这一款按新选项的能力与遮罩目录；
        还在排队的旧选项读取丢掉，已经在读的读完只落在旧的键上（不覆盖新选择）。"""
        clean = {k: v for k, v in (opts or {}).items() if k in ENTRY_Q and isinstance(v, str) and v}
        if clean == (self.opts.get(tid) or {}):
            return False
        if clean:
            self.opts[tid] = clean
        else:
            self.opts.pop(tid, None)
        keep = self.key(tid)
        for item in list(self._queue):
            _ep, (kind, k, mask) = item
            if k[0] != tid or k == keep:
                continue
            self._queue.remove(item)                    # 还没开始读：丢掉，并去掉「读取中」的记录（以后换回来会重新读）
            if kind == 'mask':
                self.thumbs.pop((k, mask), None)
            else:
                d = self.ti if kind == 'ti' else self.cat
                if (d.get(k) or {}).get('state') == 'loading':
                    del d[k]
        if tid == self.target:
            self.ensure()
        self.changed.emit()
        return True

    # ---- 选择
    def choose(self, tid, name=''):
        """换输出目标（只改会话状态，不改工程）。没读过的这一款接着读取。"""
        if tid == self.target:
            return False
        self.target, self.name = tid, name or tid or ''
        self.ensure()
        self.changed.emit()
        return True

    def reset(self):
        """换了工程 / 重新读取 health：清掉已读的回应（旧回应不再采用）。入口选项属于这次会话，保留。"""
        self.epoch += 1
        self.ti, self.cat, self.thumbs, self.es = {}, {}, {}, {}
        self._queue = []
        self._times = {}
        if self._job is not None:
            self._abort(self._job, '已重新读取')
        self.target, self.name = None, ''

    def ensure(self):
        tid = self.target
        if not tid:
            return
        k = self.key(tid)
        if self.ti.get(k, {}).get('state', 'idle') == 'idle':
            self.ti[k] = {'state': 'loading', 'info': None, 'why': ''}
            self._push(('ti', k, None))
        if self.cat.get(k, {}).get('state', 'idle') == 'idle':
            self.cat[k] = {'state': 'loading', 'items': [], 'methods': [], 'why': ''}
            self._push(('cat', k, None))

    def reload(self):
        """作者点「重新读取能力」：只重读选中的这一款、现在这一组入口（正在读时不重复发）。"""
        tid = self.target
        k = self.key(tid)
        if not tid or self.ti.get(k, {}).get('state') == 'loading' or self.cat.get(k, {}).get('state') == 'loading':
            return False
        self.ti.pop(k, None)
        self.cat.pop(k, None)
        for x in [x for x in self.thumbs if x[0] == k]:
            del self.thumbs[x]
        self.ensure()
        self.changed.emit()
        return True

    def snap(self):
        tid = self.target
        k = self.key(tid)
        return {'target': tid, 'name': self.name, 'ti': dict(self.ti.get(k) or {'state': 'idle'}),
                'cat': dict(self.cat.get(k) or {'state': 'idle'}), 'opts': dict(self.opts.get(tid) or {}),
                'q': self.query(tid), 'es': self.es.get(tid)}

    def read_state(self, kind, tid=None):
        """第十七阶段，状态行用（只读这里的记录：不发请求、不改队列、不发信号）。kind＝'ti'（能力）/ 'cat'（遮罩目录）。
        返回 {'phase': none / idle / queued / reading / ok / err, 'since', 'took', 'why', 'ahead', 'before'}：
        queued＝已排队、还没开始读（since＝排队时刻；ahead＝正在读的那一项 {kind, tid}；before＝前面还排着几项）；
        reading＝真的在读（since＝开始时刻）；took＝这次从开始到结束的秒数。时刻是 time.monotonic()，没有记录＝None（不编造）。"""
        tid = self.target if tid is None else tid
        out = {'phase': 'none', 'since': None, 'took': None, 'why': '', 'ahead': None, 'before': 0}
        if not tid:
            return out
        key = self.key(tid)
        e = (self.ti if kind == 'ti' else self.cat).get(key) or {}
        st = e.get('state', 'idle')
        rec = self._times.get((kind, key))
        rec = rec if rec is not None and rec['epoch'] == self.epoch else None
        out.update(phase=st if st in ('idle', 'ok', 'err') else 'queued', why=e.get('why') or '')
        if st == 'loading':
            if rec is not None and rec['started'] is not None:
                out.update(phase='reading', since=rec['started'])
            else:
                mine = [n for n, (ep, (k, t, _m)) in enumerate(self._queue) if ep == self.epoch and (k, t) == (kind, key)]
                out.update(since=rec['queued'] if rec is not None else None,
                           ahead={'kind': self._run['kind'], 'tid': self._run['tid']} if self._run else None,
                           before=sum(1 for ep, _r in self._queue[:mine[0]] if ep == self.epoch) if mine else 0)
        elif rec is not None and rec['started'] is not None and rec['ended'] is not None:
            out['took'] = rec['ended'] - rec['started']
        return out

    def busy(self, tid=None):
        """这一款（默认＝选中的）的能力或遮罩目录还在排队 / 读取。"""
        tid = self.target if tid is None else tid
        key = self.key(tid)
        return bool(tid) and 'loading' in (self.ti.get(key, {}).get('state'), self.cat.get(key, {}).get('state'))

    def thumb(self, mask):
        """遮罩缩略图（原作遮罩图本身，不是转场的成品画面）：{'state', 'pix', 'why'}；没读过就排队读取（按现在这一组入口）。"""
        tid = self.target
        if not tid or not (M.is_str(mask) and MASK_RE.fullmatch(mask)):
            return {'state': 'err', 'pix': None, 'why': '没有输出目标或遮罩 ID 无效'}
        key = self.key(tid)
        k = (key, mask)
        if k not in self.thumbs:
            self.thumbs[k] = {'state': 'loading', 'pix': None, 'why': ''}
            self._push(('mask', key, mask))
        return self.thumbs[k]

    # ---- 网络
    def _url(self, kind, key, mask):
        tid, opts = key
        q = 'source=' + quote(tid, safe='') + ''.join(f'&{k}={quote(v, safe="")}' for k, v in opts)
        if kind == 'mask':
            return f'http://{HOST}:{self.port}{API_PATH}{MASK_PATH}?{q}&mask={quote(mask, safe="")}'
        return f'http://{HOST}:{self.port}{API_PATH}{TI_PATH if kind == "ti" else CAT_PATH}?{q}'

    def _push(self, req):
        """req＝(种类, 键＝(目标, 入口选项), 遮罩)。"""
        self._queue.append((self.epoch, req))
        if req[0] != 'mask':
            self._times[(req[0], req[1])] = {'epoch': self.epoch, 'queued': time.monotonic(), 'started': None, 'ended': None}
        QTimer.singleShot(0, self._next)

    def _next(self):
        if self._job is not None or not self._queue:
            return
        ep, (kind, key, mask) = self._queue.pop(0)
        if ep != self.epoch:
            QTimer.singleShot(0, self._next)
            return
        tid = key[0]
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
            self._nam.setTransferTimeout(TIMEOUT_MS)
        req = QNetworkRequest(QUrl(self._url(kind, key, mask)))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        limit = THUMB_TIMEOUT_MS if kind == 'mask' else TIMEOUT_MS
        req.setTransferTimeout(limit)
        req.setRawHeader(b'Accept', b'image/png' if kind == 'mask' else b'application/json')
        reply = self._nam.get(req)
        timer = QTimer(self)
        timer.setSingleShot(True)
        job = self._job = {'reply': reply, 'buf': bytearray(), 'why': '', 'timer': timer, 'kind': kind, 'tid': tid, 'key': key,
                           'mask': mask, 'epoch': ep, 'max': PNG_MAX if kind == 'mask' else JSON_MAX}
        reply.readyRead.connect(lambda: self._on_ready(job))
        reply.finished.connect(lambda: self._on_finished(job))
        why = (f'读取超时（{limit // 1000} 秒）' if kind == 'mask' else
               f'读取超时（{limit // 60000} 分钟；冷读取可能更久，后端也可能还在分析）')
        timer.timeout.connect(lambda: self._abort(job, why))
        timer.start(limit + 2000)
        now = time.monotonic()
        self._run = {'kind': kind, 'tid': tid, 'epoch': ep, 'started': now}
        rec = self._times.get((kind, key)) if kind != 'mask' else None
        if rec is not None and rec['epoch'] == ep:
            rec['started'] = now
        self.stepped.emit()

    def shutdown(self):
        self._queue = []
        if self._job is not None:
            self._abort(self._job, '窗口已关闭')

    def _abort(self, job, why):
        if job is self._job and not job['why']:
            job['why'] = why
            job['reply'].abort()

    def _on_ready(self, job):
        if job is not self._job:
            return
        job['buf'] += bytes(job['reply'].readAll().data())
        if len(job['buf']) > job['max']:
            self._abort(job, '回应过大，已中止')

    def _on_finished(self, job):
        if job is not self._job:
            return
        self._job = self._run = None
        reply = job['reply']
        job['timer'].stop()
        job['timer'].deleteLater()
        try:
            if not job['why']:
                job['buf'] += bytes(reply.readAll().data())
            res = self._result(reply, job)
        except Exception as e:  # 处理回应出错也算读取失败
            res = {'state': 'err', 'why': f'处理回应时出错（{type(e).__name__}）'}
        reply.deleteLater()
        rec = self._times.get((job['kind'], job['key'])) if job['kind'] != 'mask' else None
        if rec is not None and rec['epoch'] == job['epoch'] and rec['started'] is not None:
            rec['ended'] = time.monotonic()
        if job['epoch'] == self.epoch:
            self.store(job['kind'], job['tid'], job['mask'], res, key=job['key'])     # 落在发出时的那一组入口上
            self.changed.emit()
        QTimer.singleShot(0, self._next)

    def _result(self, reply, job):
        if job['why']:
            return {'state': 'err', 'why': job['why']}
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute) is not None or (
                isinstance(status, int) and 300 <= status < 400):
            return {'state': 'err', 'why': '后端要求重定向，已拒绝'}
        if not isinstance(status, int):
            return {'state': 'err', 'why': f'无法连接本机后端（{HOST}:{self.port}）'}
        data = bytes(job['buf'])
        if status != 200:
            why = f'后端回应 HTTP {status}'
            try:
                j = json.loads(data.decode('utf-8'))
                e = j.get('error') if M.is_obj(j) else None
                msg = e.get('message') if M.is_obj(e) else j.get('message') if M.is_obj(j) else None
                if M.is_str(msg) and msg:
                    why += '：' + M.trunc(msg, 80)
            except (ValueError, UnicodeDecodeError):
                pass
            return {'state': 'err', 'why': why, 'status': status}
        if job['kind'] == 'mask':
            pix = QPixmap()
            if not data.startswith(b'\x89PNG') or not pix.loadFromData(data, 'PNG') or pix.isNull():
                return {'state': 'err', 'why': '缩略图不是 PNG'}
            return {'state': 'ok', 'pix': pix}
        try:
            return {'state': 'ok', 'json': json.loads(data.decode('utf-8'))}
        except (ValueError, UnicodeDecodeError):
            return {'state': 'err', 'why': '回应不是 JSON'}

    def store(self, kind, tid, mask, res, key=None):
        """把一次回应记下（检查脚本也直接调用，模拟后端的回应）。key＝发出时的 (目标, 入口选项)；没给＝现在这一组。"""
        key = self.key(tid) if key is None else key
        if kind == 'mask':
            self.thumbs[(key, mask)] = {'state': res['state'], 'pix': res.get('pix'), 'why': res.get('why', '')}
            return
        if res['state'] != 'ok':
            ent = {'state': 'err', 'why': res.get('why', '')}
            if kind == 'cat' and res.get('status') == 404:
                ent['why'] = '后端没有遮罩目录（后台需重载）'
            (self.ti if kind == 'ti' else self.cat)[key] = dict(ent, info=None, items=[], methods=[])
            return
        j = res['json']
        if kind == 'ti':
            bad = ti_problems(j, tid)
            es = j.get('entry_selection') if M.is_obj(j) else None
            if not bad and self.entry_ok and not (M.is_obj(es) and es.get('requested') == dict(key[1])):
                bad.append('回应的游戏入口不是这次选的那一组')      # 能力必须是按这一组入口读到的，不能借原入口的
            self.ti[key] = ({'state': 'err', 'why': '回应与约定不符：' + '；'.join(bad[:2]), 'info': None} if bad
                            else {'state': 'ok', 'info': j, 'why': ''})
            if not bad and M.is_obj(es):
                self.es[tid] = es                                 # 显示可选文件用（需要设置时也有，不要求 bound）
        else:
            why, methods, items = cat_items(j, tid)
            self.cat[key] = ({'state': 'err', 'why': why, 'items': [], 'methods': []} if why
                             else {'state': 'ok', 'items': items, 'methods': methods, 'why': ''})

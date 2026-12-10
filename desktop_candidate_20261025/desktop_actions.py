# -*- coding: utf-8 -*-
"""第五阶段：在右栏编辑已有的「镜头 / 移动 / 表情」动作，并能在台词 / 等待节拍里添加这三种动作。

规则按现行 Studio（references_current_studio.html 的 inspAction / applyField / newAction / addAction /
camZoomRange / camZoomNote / sxCameraWhy / channelsOf / validateScene）：
・镜头：中心 X 0～1280、中心 Y 0～720；倍率范围＝后端声明的取景约定（fvp-camera-zoom-range/1）按这一拍前后在场立绘的
  景深算出（没有约定或读不到时 80～150%，这不是原作上限）；时长 100～6000 ms（CG 退场的等待节拍里可以 0）；节奏 慢起步 / 慢收尾。
・移动：目标 X −640～1920，目标底边 Y −720～1440 或「保持」（null）；时长、节奏同上。
・表情：帧号 0～（这一拍身体的帧数−1）。身体＝同拍换装后的新身体，否则是这一拍开始前的身体（不借别的身体的帧数）；
  直接切换 0 ms，渐变 100～6000 ms（默认 200）。
・第八阶段：缩放（横 / 纵 50～150%）、景深（目标 Z 500～2400）、倾斜（−50～50°，工程里仍存 R，1° ＝ R 20）；
  时长 100～6000 ms（CG 退场的等待节拍里可以 0），节奏 慢起步 / 慢收尾。新加的默认值同 newAction。
・第九阶段：换装（swap.p = { body, policy, expr? }，同 inspAction / applyField / tiSwapOk / validateScene）：
  只能换成这个角色（按角色 ID）在工程里已登记的立绘，不借用别的角色的立绘，也不导入 / 登记新立绘；
  KEEP＝保持此刻的画素缩放倍率（按新旧画布高换算，不强制保持整张图的高度），SOURCE＝新身体的原尺寸；
  开始表情不写＝新身体的第 0 帧（不沿用旧表情号），写明的帧号要在新身体的帧数内（不符合＝不写入，不自动改成 0）；
  直接切换 0 ms，渐变 100～6000 ms（新加的默认 200 ms 渐变、KEEP）。同拍的表情 / 透明度 / 入退场照现有的合成规则
  （swap_merge：一次过渡，取较长时长），这里不另算。改换装会影响后面各拍的身体：路线上新出现的问题写成提示，不自动改别的动作。
・只写作者动过的字段；工程里已有的范围外的值只提示，不在打开时截断或改写。无效的输入说明原因、不写入。
・改动若会带来新的检查错误（同一通道重复、角色不在场、表情超出范围、换装开始表情不一致、移动与缩放 / 景深同拍、
  背景渐变时同拍动作）就不写入并说明原因；原本就有的问题只提示。
・后端能力（取景约定、同拍组合约定）只向 127.0.0.1:端口 的 health 只读 GET；失败时按旧范围，只在作者点「重新读取」时再读。
"""
from __future__ import annotations

import copy
import json
import math

from PySide6.QtCore import QCoreApplication, QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QGridLayout, QHBoxLayout, QSizePolicy,
                               QSpinBox, QVBoxLayout, QWidget)

import desktop_cg_nod as CN          # 第十阶段：CG 转场与点头（只在调用时取属性：两个模块互相引用）
import desktop_model as M
import desktop_move_segments as MS
import desktop_playback as PB
import desktop_target_caps as TC
from desktop_assets import API_PATH, DEFAULT_PORT, HOST, valid_port
from desktop_theme import C, CrystalButton, SectionHeader, make_label

EDIT_TYPES = ('camera', 'move', 'expr', 'enter', 'exit', 'fade', 'scale', 'depth', 'tilt', 'swap', 'nod')
PRESENCE_TYPES = ('enter', 'exit', 'fade')      # 第七阶段：入场 / 退场 / 透明度（会影响后面各拍的在场状态或透明度）
GEOM_TYPES = ('scale', 'depth', 'tilt')         # 第八阶段：缩放 / 景深 / 倾斜
ROUTE_TYPES = PRESENCE_TYPES + ('swap',)        # 会改变后面各拍状态（在场 / 透明度 / 身体）的动作：沿当前路线比较检查结果
SWAP_BLEND_DEFAULT, SWAP_BLEND_MIN, SWAP_BLEND_MAX = 200, 100, 6000   # 同现行 Studio：新加的换装默认 200 ms 渐变
SWAP_POLICY_UI = {'keep': 'KEEP · 保持当前画素缩放倍率', 'source': 'SOURCE · 用新身体的原尺寸'}
SWAP_POLICY_NOTE = {'keep': 'KEEP：沿用此刻的画素缩放倍率与局部缩放；新旧画布高度不同时显示高度随之变化（不强制保持整张图的高度）。',
                    'source': 'SOURCE：改用新身体的原尺寸（高 {h}），局部缩放回到 100%。'}
# 换装与同拍透明度 / 入退场的合成：后端 actor_actions_contract 的声明（同现行 Studio 的 sxFuseHoshi；只作提示，以生成检查为准）
FUSE_NOTE = {'ok': '后端声明同拍合成为一次渐变（取较长时长）', 'oldh': '后端没有声明这一种的同拍合成（以生成检查为准）',
             'offh': '后端声明暂时不能这样同拍合成（以生成检查为准）', 'none': '没有读到后端的角色动作约定（以生成检查为准）'}
SLIDES = ('slideL', 'slideR')
ALPHA_RANGE = (0, 255)
SCALE_RANGE, DEPTH_RANGE, TILT_DEG = (50, 150), (500, 2400), (-50, 50)
TILT_UNIT = 20                                  # 工程里的倾斜 R：1° ＝ 20（同现行 Studio 的 tiltDeg）
# 角色行能添加的动作（顺序同现行 Studio 的 ACTOR_ADD 里本阶段支持的部分）
ACTOR_ADD = (('enter:fade', '入场 · 淡入'), ('enter:slideL', '入场 · 从左滑入'), ('enter:slideR', '入场 · 从右滑入'),
             ('enter:cut', '入场 · 直接出现'), ('exit:fade', '退场 · 淡出'), ('exit:slideL', '退场 · 向左滑出'),
             ('exit:slideR', '退场 · 向右滑出'), ('exit:cut', '退场 · 直接消失'), ('move', '移动'), ('fade', '透明度'),
             ('scale', '缩放（演出效果）'), ('depth', '景深'), ('tilt', '倾斜'), ('expr', '表情'))
CURVES = ((2, '慢起步'), (3, '慢收尾'))
CAM_ZR_SCHEMA = 'fvp-camera-zoom-range/1'
CAM_ZMIN, CAM_ZOLD, CAM_CMIN, CAM_CMAX = 80, 150, -32768, 32767
CAM_HOME = {'cx': 640, 'cy': 360, 'zoom': 100}
CAM_X, CAM_Y = (0, M.STAGE_W), (0, M.STAGE_H)
MOVE_X, MOVE_Y = (-640, 1920), (-720, 1440)
DUR_RANGE = (100, 6000)
EXPR_BLEND_DEFAULT, EXPR_BLEND_MIN, EXPR_BLEND_MAX = 200, 100, 6000
MOTION_TYPES = ('camera', 'move', 'scale', 'depth', 'tilt')
RT_SCHEMA = 'fvp-gui-runtime/1'
SX_CONTRACT, SX_SCOPE, SX_TARGET = 'fvp-gui-scene-export/1', 'current_scene_new_test_copy', 'hoshi'
HEALTH_MAX_BYTES = 4 * 1024 * 1024
HEALTH_TIMEOUT_MS = 15000
CH_LABEL = {'xy': '位置', 'alpha': '透明度', 's2': '缩放', 'z': '景深', 'r': '旋转', 'sway': '持续运动', 'nod': '点头', 'parts': '表情',
            'body': '身体', 'presence': '出场', 'camera': '镜头', 'stage': '背景/CG', 'bgimg': '背景图像', 'bgblur': '背景模糊',
            'cgimg': 'CG 图像', 'cgout': 'CG 退场', 'cgxf': 'CG 构图', 'bgm': '音乐', 'se': '音效', 'particle': '粒子'}
IDLE_CAPS = {'state': 'idle', 'cam': None, 'actor': None, 'bgc': None, 'why': '还没有读取后端能力'}
ADD_CAMERA = (('camera:push', '镜头 · 推近'), ('camera:pan', '镜头 · 平移'), ('camera:reset', '镜头 · 归位'))


def js_round(v):
    """同 JavaScript 的 Math.round（.5 向上）。"""
    return int(math.floor(v + .5))


def tilt_deg(r):
    """工程保存的 R → 角度（同现行 Studio 的 tiltDeg：保留两位小数）。"""
    return js_round(r / TILT_UNIT * 100) / 100


def tilt_r(deg):
    """角度 → 工程保存的 R（同现行 Studio：Math.round(角度 × 20)）。"""
    return js_round(deg * TILT_UNIT)


def editable_action(a):
    """可以在右栏编辑的动作：镜头（target＝camera）、角色的移动 / 表情（第五阶段）、入场 / 退场 / 透明度（第七阶段）、
    缩放 / 景深 / 倾斜（第八阶段）、换装（第九阶段）、点头与 CG 动作的转场一行（第十阶段）。"""
    t, ty = a.get('target'), a.get('type')
    if ty == 'camera':
        return t == 'camera'
    if CN.is_cg(a):
        return True
    import desktop_extra_actions as XA      # 第十九阶段：持续运动、背景、背景模糊、CG、音乐、音效
    if XA.is_extra(a):
        return True
    return ty in EDIT_TYPES and t not in ('camera', 'stage', 'cgview', 'audio') and M.is_obj(a.get('p'))


def make_editor(P, sc, b, a, picks, caps, T=None):
    """右栏的编辑面板：点头 / CG 转场用 desktop_cg_nod 的面板，其他用 ActionEditor（接口相同）；
    第十九阶段的种类（含 CG 本身的参数＋原来的转场面板）用 desktop_extra_actions 的表单。"""
    import desktop_extra_actions as XA
    if XA.is_extra(a):
        return XA.make_editor(P, sc, b, a, picks, caps, T)
    if a.get('type') == 'nod' or CN.is_cg(a):
        return CN.make_editor(P, sc, b, a, picks, caps, T)
    return ActionEditor(P, sc, b, a, picks, caps, T)


def default_dur(ty, preset=None):
    """新加 / 换方式时的时长（同现行 Studio：入退场 淡入淡出 700、滑入滑出 900、直接 0；透明度 600）。"""
    if ty == 'fade':
        return 600
    return 0 if preset == 'cut' else 700 if preset == 'fade' else 900


def cxs_setup(b):
    """「CG 退场＋黑 / 白场里的直接设置」的等待节拍（同现行 Studio 的 cxsSetup）。"""
    return PB._cxs_setup(b)


def zero_dur_ok(b, typ):
    """镜头与移动 / 缩放 / 景深 / 倾斜：只有 CG 退场的等待节拍里时长可以是 0（同现行 Studio 的 cam0）。"""
    return typ in MOTION_TYPES and b['kind'] == 'wait' and any(
        y.get('target') == 'stage' and y.get('type') == 'cgexit' for y in b['actions'])


def channels_of(a):
    """同现行 Studio 的 channelsOf：同一拍里同一对象的同一通道只能有一个动作。"""
    ty, q = a.get('type'), a.get('p') if M.is_obj(a.get('p')) else {}
    if ty in ('enter', 'exit'):
        pr = q.get('preset')
        return ['alpha'] if pr == 'fade' else ['presence'] if pr == 'cut' else ['xy', 'alpha']
    return {'move': ['xy'], 'fade': ['alpha'], 'scale': ['s2'], 'depth': ['z'], 'tilt': ['r'], 'sway': ['sway'], 'nod': ['nod'],
            'expr': ['parts'], 'swap': ['body'], 'camera': ['camera'], 'bg': ['bgimg'], 'bgblur': ['bgblur'],
            'cg': ['cgimg'], 'cgexit': ['cgout'], 'cgxf': ['cgxf'], 'bgm': ['bgm'], 'se': ['se'],
            'particle': ['particle']}.get(ty, ['stage'])     # 粒子：同一拍最多一个（现有的通道重复检查）


# ---------------------------------------------------------------- 后端能力（只读）
def cam_zr_ok(r):
    """取景约定（fvp-camera-zoom-range/1）的格式检查，同现行 Studio 的 camZrOk。"""
    def i(v):
        return M.is_int(v) and CAM_CMIN <= v <= CAM_CMAX

    def ints(v, n):
        return isinstance(v, list) and len(v) == n and all(i(x) for x in v)
    return (M.is_obj(r) and r.get('schema') == CAM_ZR_SCHEMA and M.num_eq(r.get('min_percent'), CAM_ZMIN)
            and M.is_int(r.get('max_percent')) and CAM_ZMIN <= r['max_percent'] <= 100000
            and i(r.get('reference_plane_z')) and ints(r.get('baseline'), 3) and ints(r.get('viewport'), 2)
            and all(v > 0 for v in r['viewport']) and M.is_int(r.get('minimum_layer_distance'))
            and r['minimum_layer_distance'] > 0 and M.num_eq(r.get('coordinate_min'), CAM_CMIN)
            and M.num_eq(r.get('coordinate_max'), CAM_CMAX) and r.get('dynamic_scene_depth') is True
            and r.get('runtime_verified') is False
            and r['reference_plane_z'] - r['minimum_layer_distance'] > r['baseline'][2])


def caps_from_health(h):
    """health 回应 → 这里用到的能力（只看这几项，不保存其他字段）。目标是现行 Studio 默认的星空（hoshi）。"""
    out = {'state': 'ok', 'cam': None, 'actor': None, 'bgc': None, 'why': ''}
    c = h.get('capabilities') if M.is_obj(h) else None
    if (not M.is_obj(h) or h.get('schema') != RT_SCHEMA or h.get('read_only') is not True
            or not isinstance(h.get('sources'), list) or not M.is_obj(c) or c.get('portrait_catalog') is not True
            or c.get('native_size') is not True or c.get('portrait_png') is not True):
        return dict(out, state='contract', why=f'后端返回的不是 {RT_SCHEMA} 只读契约')
    out['actor'] = copy.deepcopy(h['actor_actions_contract']) if M.is_obj(h.get('actor_actions_contract')) else None
    out['bgc'] = copy.deepcopy(h['background_change_contract']) if M.is_obj(h.get('background_change_contract')) else None
    out['gen'] = TC.gen_from_health(h)      # 第十阶段：通用输出约定（CG 转场、点头是否已载入；可选的输出目标）
    import desktop_assets as DA
    out['mv'] = DA.movie_caps(h)            # 第二十阶段：OP 影片目录（health 已声明的能力与来源；不另外读取）
    import desktop_asset_import as AI
    out['imp'] = AI.import_caps(h)          # 第二十一阶段：立绘 / 背景 · CG / 声音的目录与导入（同上，只看 health）
    import desktop_media as MED
    import desktop_speakers as SP
    out['play'] = MED.play_caps(h)          # 第二十二阶段：试听（capabilities.audio_playback）
    out['ns'] = SP.speaker_caps(h)          # 第二十二阶段：原作人物名单 / 资料（同 nsCap）
    import desktop_export as DX
    out['sx'] = DX.export_caps(h)           # 第二十四阶段：测试副本的接口与约定（只看 health）
    import desktop_background_blur as BB
    out['blur'] = BB.blur_caps(h)           # 第三十四阶段：原作背景模糊配对（background_blur_pair）
    import desktop_local_portrait_export as LPX
    out['lp'] = LPX.lp_caps(h)              # 第三十四阶段 PNG：本地 PNG 上传 / 准备（local_portrait_contract）
    k = h.get('scene_export_contract')
    if c.get('scene_export') is not True or not M.is_obj(k):
        out['why'] = '后端还没有取景约定（旧版服务）'
    elif (k.get('schema') != SX_CONTRACT or k.get('scope') != SX_SCOPE or k.get('target') != SX_TARGET
          or k.get('original_game_read_only') is not True or k.get('launch_game') is not False):
        out['why'] = '后端的测试副本约定与本程序不一致'
    else:
        cam = k.get('camera')
        if (M.is_obj(cam) and cam.get('supported') is True and cam.get('runtime_verified') is False
                and cam_zr_ok(cam.get('zoom_range')) and cam_zr_ok(cam.get('cg_zoom_range'))):
            out['cam'] = {'bg': copy.deepcopy(cam['zoom_range']), 'cg': copy.deepcopy(cam['cg_zoom_range'])}
        else:
            out['why'] = '后端没有声明可用的取景约定'
    return out


class CapabilityProbe(QObject):
    """后端能力：只向 http://127.0.0.1:端口/api/gui-runtime/health 只读 GET。启动时读一次；失败不自动重试，
    作者点「重新读取」才再读。不使用代理，拒绝重定向；有无通信超时、整体超时与回应大小上限。"""
    changed = Signal()

    def __init__(self, port=DEFAULT_PORT, parent=None):
        # 与 AssetLoader 相同：必须有 Qt 父对象（没有时挂到应用程序上）
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self.caps = dict(IDLE_CAPS)
        self._nam = None
        self._job = None

    def busy(self):
        return self._job is not None

    def fetch(self):
        if self._job is not None:
            return False
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
            self._nam.setTransferTimeout(HEALTH_TIMEOUT_MS)
        req = QNetworkRequest(QUrl(f'http://{HOST}:{self.port}{API_PATH}health'))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(HEALTH_TIMEOUT_MS)
        req.setRawHeader(b'Accept', b'application/json')
        reply = self._nam.get(req)
        timer = QTimer(self)
        timer.setSingleShot(True)
        job = self._job = {'reply': reply, 'buf': bytearray(), 'why': '', 'timer': timer}
        reply.readyRead.connect(lambda: self._on_ready(job))
        reply.finished.connect(lambda: self._on_finished(job))
        timer.timeout.connect(lambda: self._abort(job, f'读取超时（{HEALTH_TIMEOUT_MS // 1000} 秒）'))
        timer.start(HEALTH_TIMEOUT_MS + 2000)
        self.caps = dict(IDLE_CAPS, state='loading', why='正在读取后端能力…')
        self.changed.emit()
        return True

    def shutdown(self):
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
        if len(job['buf']) > HEALTH_MAX_BYTES:
            self._abort(job, '回应过大，已中止')

    def _on_finished(self, job):
        if job is not self._job:
            return
        self._job = None
        reply = job['reply']
        job['timer'].stop()
        job['timer'].deleteLater()
        try:
            if not job['why']:
                job['buf'] += bytes(reply.readAll().data())
            caps = self._check(reply, job)
        except Exception as e:  # 处理回应出错也落到「读不到」
            caps = dict(IDLE_CAPS, state='err', why=f'处理回应时出错（{type(e).__name__}）')
        reply.deleteLater()
        self.caps = caps
        self.changed.emit()

    def _check(self, reply, job):
        def err(why):
            return dict(IDLE_CAPS, state='err', why=why)
        if job['why']:
            return err(job['why'])
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute) is not None or (
                isinstance(status, int) and 300 <= status < 400):
            return err('后端要求重定向，已拒绝')
        if not isinstance(status, int):
            return err(f'无法连接本机后端（{HOST}:{self.port}）')
        if status != 200:
            return err(f'后端回应 HTTP {status}')
        if len(job['buf']) > HEALTH_MAX_BYTES:
            return err('回应过大')
        try:
            h = json.loads(bytes(job['buf']).decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return err('回应不是 JSON')
        return caps_from_health(h)


# ---------------------------------------------------------------- 这一拍的状态与检查
def beat_ctx(P, sc, picks, b, T=None):
    """(T, B, 这一拍开始前的状态, 结束后的状态)。播放不经过的节拍（B＝None）按开场状态。"""
    T = T or P.timing(sc, picks)
    B = T.by_id.get(b['id'])
    if B is None:
        S0 = PB.initial_state(P, sc)
        return T, None, S0, S0
    return T, B, PB.state_after(P, sc, picks, B.i - 1, T), PB.state_after(P, sc, picks, B.i, T)


def expr_body(P, sc, picks, b, target, T=None):
    """表情按哪个身体的帧数：同拍有换装＝换装后的新身体，否则＝这一拍开始前的身体（不在路线上时用实例的身体）。
    返回 (身体或 None, 是否同拍换装)。"""
    sw = next((y for y in b['actions'] if y.get('type') == 'swap' and y.get('target') == target), None)
    if sw is not None:
        return P.body(sw['p'].get('body')), True
    _, B, S0, _ = beat_ctx(P, sc, picks, b, T)
    A = S0['actors'].get(target) if B is not None else None
    if A and P.body(A['body']):
        return P.body(A['body']), False
    act = P.actor(sc, target)
    return (P.body(act['body']) if act else None), False


def char_bodies(P, sc, target):
    """换装可以选的立绘：这个角色（按角色 ID）在工程里已登记的各套身体，按登记顺序；不列别的角色，也不另找示意身体。"""
    act = P.actor(sc, target)
    c = P.char(act['char']) if act else None
    return list(c['bodies']) if c else []


def body_before(P, sc, picks, b, target, T=None):
    """这一拍开始前这个角色的身体 ID（播放不经过的节拍按开场状态，即实例的身体）。"""
    _, _, S0, _ = beat_ctx(P, sc, picks, b, T)
    A0 = S0['actors'].get(target)
    if A0 and P.body(A0['body']):
        return A0['body']
    act = P.actor(sc, target)
    return act['body'] if act else None


def swap_brief(P, a):
    """换装动作的一行摘要（同现行 Studio 的 actionText）：换装 → 立绘 · 表情 N · 渐变 200ms / 直接切换。"""
    q, d = a['p'], a.get('dur')
    nb = P.body(q.get('body'))
    return (f'换装 → {nb["label"] if nb else M.fmt_val(q.get("body"))}' + (f' · 表情 {M.fmt_val(q["expr"])}' if 'expr' in q else '')
            + (f' · 渐变 {M.fmt_val(d)}ms' if M.is_num(d) and d > 0 else ' · 直接切换'))


def fuse_state(caps, kind):
    """换装与同拍透明度 / 入退场（kind＝swap_alpha_kind）合成为一次渐变：后端 actor_actions_contract 的声明
    （同现行 Studio 的 sxFuseHoshi）。'ok' / 'oldh'（没有声明这一种）/ 'offh'（声明不支持）/ 'none'（没有读到约定）。"""
    k = (caps or {}).get('actor')
    if (caps or {}).get('state') != 'ok':
        return 'none'
    if not M.is_obj(k) or 'same_beat_swap_alpha_fused' not in k:
        return 'oldh'
    if (('schema' in k and k['schema'] != 'fvp-gui-actor-actions/1') or ('target' in k and k['target'] != SX_TARGET)
            or k['same_beat_swap_alpha_fused'] is not True or k.get('swap_alpha_duration_policy') != 'max'
            or k.get('swap_alpha_event_field') != 'target_alpha' or not isinstance(k.get('swap_alpha_actions'), list)):
        return 'offh'
    return 'ok' if kind in k['swap_alpha_actions'] else 'oldh'


def on_stage(S0, b):
    """这一拍可以对谁做动作：开始时在场，或在这一拍入场。"""
    return {k for k, A in S0['actors'].items() if A.get('vis')} | {
        y.get('target') for y in b['actions'] if y.get('type') == 'enter'}


def cam_zr_max(r, zs):
    d = r['minimum_layer_distance']
    lim = min([r['reference_plane_z'] - d, CAM_CMAX] + [z - d for z in zs])
    return min(r['max_percent'], math.floor((r['reference_plane_z'] - r['baseline'][2]) * 100 / (r['reference_plane_z'] - lim)))


def cam_zoom_range(P, sc, picks, b, caps, T=None):
    """这一拍镜头倍率的可用范围 {min, max, mode, why}（同现行 Studio 的 camZoomRange）。
    mode：old（80～150）/ ok（按在场景深算出）/ guess（算不出景深，只按理论上限）/ none（没有可用范围）。"""
    decl = (caps or {}).get('cam')
    if not decl:
        st = (caps or {}).get('state')
        why = 'loading' if st == 'loading' else 'old' if st == 'ok' else 'offline'
        return {'min': CAM_ZMIN, 'max': CAM_ZOLD, 'mode': 'old', 'why': why}
    T, B, S0, S1 = beat_ctx(P, sc, picks, b, T)
    if B is None:
        return {'min': CAM_ZMIN, 'max': min(r['max_percent'] for r in (decl['bg'], decl['cg']) if r), 'mode': 'guess', 'why': ''}
    zs = [A['z'] for S in (S0, S1) for A in S['actors'].values() if A.get('vis')]
    for a in b['actions']:
        x = P.actor(sc, a.get('target'))
        if x and a.get('type') == 'enter':
            zs.append(P.base_of(x)['depth'])
        elif x and a.get('type') == 'depth' and M.is_obj(a.get('p')):
            zs.append(a['p'].get('z'))
    cg_on = bool(S0['cg'] or S1['cg'])
    bg_on = bool((S0['bg'] and not S0['cg']) or (S1['bg'] and not S1['cg']))
    if not cg_on and not bg_on:
        return {'min': CAM_ZMIN, 'max': CAM_ZOLD, 'mode': 'old', 'why': 'nobase'}
    if cg_on and not decl['cg']:
        return {'min': CAM_ZMIN, 'max': CAM_ZOLD, 'mode': 'old', 'why': 'cg'}
    planes = [r for r in ((decl['bg'] if bg_on else None), (decl['cg'] if cg_on else None)) if r]
    if not all(M.is_num(z) for z in zs):
        return {'min': CAM_ZMIN, 'max': min(r['max_percent'] for r in planes), 'mode': 'guess', 'why': ''}
    mx = min(cam_zr_max(r, zs) for r in planes)
    return {'min': CAM_ZMIN, 'max': mx, 'mode': 'none' if mx < CAM_ZMIN else 'ok', 'why': ''}


def zoom_limits(R):
    return R['min'], (R['min'] if R['mode'] == 'none' else R['max'])


def cam_zoom_note(R):
    """属性栏里的一句话（不说成原作上限，也不说成已确认安全）。"""
    if R['mode'] == 'none':
        return '取景：这一拍在场立绘离镜头太近，没有可用的取景范围（以生成检查为准）'
    t = f'取景：当前可用 {R["min"]}–{R["max"]}%'
    if R['mode'] == 'ok':
        return t + '（依这一拍前后在场立绘的景深计算；以生成检查为准）'
    if R['mode'] == 'guess':
        return t + '（未能按在场景深计算；以生成检查为准）'
    return t + {'cg': '（这款游戏 CG 上的镜头不放宽）', 'nobase': '（这一拍还没有背景或 CG）',
                'loading': '（正在读取后端的取景约定）', 'offline': '（没有读到后端的取景约定）'}.get(R['why'], '（后台更新后可用更大取景）')


def cam_export_why(a, R, z0=False):
    """生成测试副本时这个镜头能否输出（同现行 Studio 的 sxCameraWhy；只作提示，不阻止编辑）。'' ＝可以。"""
    p, fin = a.get('p') or {}, M.is_num
    if not (fin(p.get('cx')) and fin(p.get('cy'))) or not (0 <= p['cx'] <= M.STAGE_W and 0 <= p['cy'] <= M.STAGE_H):
        return f'取景中心要在编辑画面 {M.STAGE_W}×{M.STAGE_H} 之内。'
    if R['mode'] == 'none':
        return '这一拍在场立绘离镜头太近，没有可用的取景范围（可把立绘放远，或把镜头移到别的节拍）。'
    z = p.get('zoom')
    if not fin(z) or z < R['min'] or z > R['max']:
        return f'取景要在 {R["min"]}～{R["max"]}% 之间{"（依这一拍的在场景深）" if R["mode"] == "ok" else ""}。'
    d = a.get('dur')
    if M.intro_camera_from(a):                  # 持续镜头按后端契约，只管带 introFrom 的镜头
        if not M.is_int(d) or d < M.INTRO_CAMERA_MIN_MS or d > M.INTRO_CAMERA_MAX_MS:
            return (f'持续镜头时长 {M.fmt_val(d)} ms 不能用：要在 '
                    f'{M.INTRO_CAMERA_MIN_MS}～{M.INTRO_CAMERA_MAX_MS} ms（没有自动修改）。')
    elif not (z0 and M.num_eq(d, 0)) and (not M.is_int(d) or d < 200 or d > 6000):
        return f'时长 {M.fmt_val(d)} ms 不能用：这款游戏的镜头需要 200～6000 ms。'
    if not (M.num_eq(a.get('curve'), 2) or M.num_eq(a.get('curve'), 3)):
        return '节奏只能是慢起步或慢收尾。'
    return ''


def par_tail(caps, ty):
    """缩放 / 景深与移动同拍时，后端角色动作约定（actor_actions_contract.simultaneous_缩放或景深_move）的状态（一句括注）。"""
    AC, st = (caps or {}).get('actor'), (caps or {}).get('state')
    v = AC.get(f'simultaneous_{ty}_move') if AC else None
    if v is True:
        return '（后端声明可以同拍）'
    if AC is not None:
        return '（后端声明暂不支持同拍）' if v is False else '（后端没有声明可以同拍）'
    return '（正在读取后端的角色动作约定）' if st == 'loading' else '（后端没有声明可以同拍）' if st == 'ok' else '（没有读到后端的角色动作约定）'


def par_block(b, target, ty, caps):
    """在这一拍给角色加 ty（新加的动作时长不是 0）时，会不会与同一角色的移动 / 缩放 / 景深成为暂时不能同拍的组合
    （同 validateScene 的 scale-move / depth-move）。'' ＝不会。"""
    AC = (caps or {}).get('actor')
    have = {y.get('type') for y in b['actions'] if M.is_obj(y) and y.get('target') == target}
    for t in ('scale', 'depth'):
        if ((ty == t and 'move' in have) or (ty == 'move' and t in have)) and not (AC and AC.get(f'simultaneous_{t}_move') is True):
            return f'这一拍已有「{M.TYPE_LABEL["move" if ty == t else t]}」：{M.TYPE_LABEL[t]}和移动暂时不能在同一拍{par_tail(caps, t)}'
    return ''


def swap_fade_ok(l):
    """与换装合成的透明度本身仍要 100～6000 ms、0～255 的整数（同现行 Studio 的 swapFadeOk）。"""
    return l.get('type') != 'fade' or (M.is_int(l.get('dur')) and 100 <= l['dur'] <= 6000 and M.is_int(l['p'].get('alpha'))
                                        and ALPHA_RANGE[0] <= l['p']['alpha'] <= ALPHA_RANGE[1])


def beat_problems(P, sc, picks, b, caps=None, T=None, S0=None):
    """这一拍里与镜头 / 移动 / 表情 / 入场 / 退场 / 透明度有关的检查错误（现行 Studio validateScene 的对应部分）：
    [{code, action, msg}]。S0＝这一拍开始时的状态（整条路线一起检查时由调用方给出）。"""
    if S0 is None:
        _, _, S0, _ = beat_ctx(P, sc, picks, b, T)
    out, lab = [], []

    def n():
        if not lab:                                 # 节拍编号要遍历整个场景：只在真有问题要写说明时才算（第十五阶段，逐条路线检查用）
            lab.append(P.beat_label(sc, b['id']))
        return lab[0]

    def add(code, a, msg):
        out.append({'code': code, 'action': a.get('id') if a else None, 'msg': f'节拍 {n()}：{msg}'})
    acts = [a for a in b['actions'] if M.is_obj(a)]
    vis = {k: bool(A.get('vis')) for k, A in S0['actors'].items()}
    enters = {a.get('target') for a in acts if a.get('type') == 'enter'}
    first_enter = {}
    for a in acts:
        if a.get('type') == 'enter':
            first_enter.setdefault(a.get('target'), a)
    stage = [a for a in acts if a.get('target') == 'stage']
    bg0, cg0 = bool(S0.get('bg')), bool(S0.get('cg'))
    bg_now = any(a.get('type') == 'bg' for a in stage)
    cg_now = any(a.get('type') == 'cg' for a in stage)
    cg_out = any(a.get('type') == 'cgexit' for a in stage)
    chans = set()
    for a in acts:
        t, ty = a.get('target'), a.get('type')
        if t not in ('audio', 'camera', 'stage', 'cgview'):
            A = P.actor(sc, t)
            if not A:
                add('actor-missing', a, '动作指向已移除的角色')
                continue
            nm = P.actor_name(A)
            if ty == 'enter':
                if vis.get(t):
                    add('enter-twice', a, f'「{nm}」已经在场，重复入场')
                elif first_enter.get(t) is not a:
                    add('enter-twice', a, f'「{nm}」在同一节拍重复入场')
                if not bg0 and not cg0 and not bg_now and not cg_now:
                    add('bg-missing', a, f'「{nm}」入场前需要背景')
                if (cg0 or cg_now) and not (cg_out and not cg_now and not ((a.get('dur') or 0) > 0)):
                    add('enter-over-cg', a, f'CG 显示期间不能让「{nm}」入场')
            elif ty == 'exit' and t in enters:
                add('enter-exit-conflict', a, f'「{nm}」在同一节拍既入场又退场；请把退场拆到后面的节拍')
            elif ty != 'enter' and not vis.get(t) and t not in enters:
                add('not-on-stage', a, f'「{nm}」尚未入场或已退场，不能执行「{M.TYPE_LABEL.get(ty, ty)}」')
            if ty == 'expr':
                sw = next((y for y in acts if y.get('type') == 'swap' and y.get('target') == t), None)
                body = P.body(sw['p'].get('body')) if sw else P.body(S0['actors'][t]['body'] if t in S0['actors'] else A['body'])
                e = a['p'].get('expr')
                if body and M.is_num(e) and e >= body['exprs']:
                    add('expr-range', a, f'「{nm}」表情 {M.fmt_val(e)} 超出{"新立绘的" if sw else ""}范围（共 {body["exprs"]} 帧）')
                d = a.get('dur') or 0
                if M.is_num(d) and d > 0 and (d < EXPR_BLEND_MIN or d > EXPR_BLEND_MAX):
                    add('expr-dur', a, f'「{nm}」表情渐变 {M.fmt_val(d)} ms 不能用：直接切换用 0，渐变需要 {EXPR_BLEND_MIN}～{EXPR_BLEND_MAX} ms')
            if ty == 'swap':
                # 同 validateScene：目标立绘存在、开始表情在新立绘的帧数内、渐变 100～6000 ms；另外与载入检查一样要求立绘属于这个角色
                q = a['p']
                nb = P.body(q.get('body')) if M.is_str(q.get('body')) else None
                if not nb:
                    add('body-missing', a, '换装目标素材不存在')
                else:
                    if nb['id'] not in {x['id'] for x in char_bodies(P, sc, t)}:
                        add('swap-body-owner', a, f'「{nm}」换装的立绘「{nb["label"]}」不属于这个角色')
                    if 'expr' in q and M.is_num(q['expr']) and q['expr'] >= nb['exprs']:
                        add('swap-expr-range', a, f'「{nm}」换装的开始表情 {M.fmt_val(q["expr"])} 超出新立绘的范围（共 {nb["exprs"]} 帧）')
                d = a.get('dur') or 0
                if M.is_num(d) and d > 0 and (d < SWAP_BLEND_MIN or d > SWAP_BLEND_MAX):
                    add('swap-dur', a, f'「{nm}」换装渐变 {M.fmt_val(d)} ms 不能用：直接切换用 0，渐变需要 {SWAP_BLEND_MIN}～{SWAP_BLEND_MAX} ms')
                m = PB.swap_merge(b, a)
                if m['clash']:
                    add('swap-expr-clash', a, f'「{nm}」换装写明的开始表情 {M.fmt_val(a["p"]["expr"])} 与同一拍的表情 '
                                              f'{M.fmt_val(m["x"]["p"]["expr"])} 不同（同拍的换装和表情合成为一次过渡）；请改成一致，或把表情放到下一拍')
                # 换装与同一角色的透明度 / 淡入淡出·滑入滑出入退场合成为一次渐变；合成后是渐变时直接入场 / 退场不能同拍
                x = next((y for y in acts if y.get('target') == t and y.get('type') in ('enter', 'exit')
                          and not PB.swap_alpha_kind(y)), None) if (m['a'].get('dur') or 0) > 0 else None
                if x is not None:
                    w = M.TYPE_LABEL[x['type']]
                    add('swap-blend-alpha', a, f'「{nm}」换装合成为渐变时不能在同一拍直接{w}；请改用淡入淡出或滑入滑出，或把{w}放到前后的节拍')
                if m['l'] is not None and not swap_fade_ok(m['l']):
                    out.append({'code': 'swap-alpha-range', 'action': m['l'].get('id'),
                                'msg': f'节拍 {n()}：「{nm}」与换装合成的透明度要在 100～6000 ms 内变到 0～255 的整数'})
        for c in channels_of(a):
            if (t, c) in chans:
                add('channel-dup', a, f'「{P.target_name(sc, t)}」的{CH_LABEL.get(c, c)}通道重复；同一通道的第二个动作须拆到下一节拍')
            chans.add((t, c))
    AC, BC = (caps or {}).get('actor'), (caps or {}).get('bgc')
    by_target = {}
    for a in acts:
        by_target.setdefault(a.get('target'), {})[a.get('type')] = a
    cxs = cxs_setup(b)
    for tg, m in by_target.items():
        mv = m.get('move')
        if not mv:
            continue
        ok = cxs and all(not ((x.get('dur') or 0) > 0) for x in m.values())
        nm = P.target_name(sc, tg)
        if 'scale' in m and not (AC and AC.get('simultaneous_scale_move') is True) and not ok:
            add('scale-move', mv, f'「{nm}」的缩放和移动暂时不能在同一拍{par_tail(caps, "scale")}，请把移动放到下一拍')
        if 'depth' in m and not (AC and AC.get('simultaneous_depth_move') is True) and not ok:
            add('depth-move', mv, f'「{nm}」的景深和移动暂时不能在同一拍{par_tail(caps, "depth")}，请把移动放到下一拍')
    bg = next((a for a in acts if a.get('target') == 'stage' and a.get('type') == 'bg'), None)
    if (bg and (bg.get('dur') or 0) > 0 and not (BC and BC.get('simultaneous_visual_dissolve') is True)
            and any(a.get('target') not in ('stage', 'cgview', 'audio') for a in acts)):
        add('bg-fade-motion', bg, '背景渐变时角色和镜头暂时不能同时动作，请把背景改成直接切换，或把角色 / 镜头动作放到下一拍')
    CN.extra_problems(P, sc, b, S0, acts, add)     # 点头的同拍限制、CG 转场
    import desktop_stage_mask as SM                 # 场景内原作遮罩（第十一阶段；在这里引用，避免模块之间的引用顺序问题）
    SM.problems(P, sc, b, acts, add)
    import desktop_particles as PT                  # 第二十六阶段：粒子（拍类型、CG 冲突、目标 / 预设是否仍有效）
    PT.problems(P, sc, b, S0, acts, add, caps)
    return out


def new_problems(before, after):
    seen = {(p['code'], p['action']) for p in before}
    return [p for p in after if (p['code'], p['action']) not in seen]


def route_problems(P, sc, picks, caps=None):
    """当前路线（时间轴展开的分支）上每一拍的检查错误，按 (种类, 动作, 节拍) 记 → 说明。
    入场 / 退场会改变后面各拍的在场状态，所以沿路线走一遍（每拍开始时的状态与 state_after 相同）。不检查没有展开的分支。"""
    T = P.timing(sc, picks)
    S = PB.initial_state(P, sc)
    out = {}
    for B in T.beats:
        for p in beat_problems(P, sc, picks, B.b, caps, T, S0=S):
            out.setdefault((p['code'], p['action'], B.b['id']), p['msg'])
        PB.apply_beat(P, S, B, B.dur, True, sc)
    return out


def route_new(P, sc, sc2, picks, caps=None, base=None):
    """候选场景 sc2（工程的深拷贝上做了改动）比现在多出来的检查错误：{(种类, 动作, 节拍): 说明}。"""
    before = base if base is not None else route_problems(P, sc, picks, caps)
    return {k: m for k, m in route_problems(P, sc2, picks, caps).items() if k not in before}


def cam_route_out(P, sc, picks, caps=None):
    """当前路线上倍率不在这一拍可用范围内的镜头：{(动作, 节拍): 说明}。只在读到取景约定时检查（范围随在场景深变化）。"""
    if not (caps or {}).get('cam'):
        return {}
    T = P.timing(sc, picks)
    out = {}
    for B in T.beats:
        for a in B.b['actions']:
            if not (M.is_obj(a) and a.get('type') == 'camera' and a.get('target') == 'camera' and M.is_obj(a.get('p'))):
                continue
            z = a['p'].get('zoom')
            lo, hi = zoom_limits(cam_zoom_range(P, sc, picks, B.b, caps, T))
            if M.is_num(z) and not (lo <= z <= hi):
                out[(a.get('id'), B.b['id'])] = f'节拍 {P.beat_label(sc, B.b["id"])}：镜头 {M.fmt_val(z)}% 超出这一拍可用的 {lo}–{hi}%（没有自动修改）'
    return out


def cam_warn(P, sc, sc2, picks, caps=None):
    """景深改动后（sc2＝工程的深拷贝上做了改动），路线上新超出可用倍率的镜头（只提示，不改镜头）。"""
    if not (caps or {}).get('cam'):
        return []
    before = cam_route_out(P, sc, picks, caps)
    return [m for k, m in cam_route_out(P, sc2, picks, caps).items() if k not in before]


def brief_warn(msgs, n=4):
    """提示太多时只列前几条。"""
    msgs = list(dict.fromkeys(msgs))
    return msgs[:n] + ([f'另有 {len(msgs) - n} 条同类提示'] if len(msgs) > n else [])


# ---------------------------------------------------------------- 编辑与添加（纯数据，测试直接调用）
def _fail(why, field=''):
    return {'ok': False, 'why': why, 'field': field, 'changes': [], 'label': ''}


def _int_in(v, lo, hi, label, unit=''):
    if not M.is_int(v):
        return None, f'{label}必须是整数'
    if v < lo or v > hi:
        return None, f'{label}要在 {lo}～{hi}{unit} 之间（输入的是 {M.fmt_val(v)}）'
    return int(v), ''


def _swap_edit(P, sc, a, tgt, edits, changes):
    """换装的 body / policy / expr（开始表情）。返回 (原因, 字段)；'' ＝可以，改动追加到 changes。
    立绘只能是对象这个角色已登记的；写明的开始表情要在（新）立绘的帧数内：不符合就不写入，不自动改成第 0 帧。"""
    q = a['p']
    nm = P.target_name(sc, tgt)
    mine = {x['id']: x for x in char_bodies(P, sc, tgt)}
    body = q.get('body')
    if 'body' in edits:
        v = edits['body']
        if not (M.is_str(v) and v in mine):
            return f'只能换成「{nm}」在本工程已登记的立绘（不借用别的角色的立绘，也不在这里导入新立绘）', 'body'
        if v != body:
            changes.append(('p.body', v))
        body = v
    elif 'target' in edits and body not in mine:
        nb = P.body(body) if M.is_str(body) else None
        return f'这个换装的立绘「{nb["label"] if nb else M.fmt_val(body)}」不属于「{nm}」：换装的对象只能是同一角色', 'target'
    if 'policy' in edits:
        v = edits['policy']
        if v not in SWAP_POLICY_UI:
            return '尺寸方针只能是 KEEP 或 SOURCE', 'policy'
        if v != q.get('policy'):
            changes.append(('p.policy', v))
    nb = mine.get(body)
    n = nb['exprs'] if nb else 0
    has = 'expr' in q
    if 'expr' in edits:
        v = edits['expr']
        if v is None:                    # 不指定＝新立绘的第 0 帧（去掉 p.expr，同现行 Studio）
            if has:
                changes.append(('-p.expr', None))
        else:
            if not nb:
                return '立绘不存在：不知道有几个表情帧，不能指定开始表情', 'expr'
            v, why = _int_in(v, 0, n - 1, '开始表情')
            if why:
                return f'{why}（「{nb["label"]}」共 {n} 帧）', 'expr'
            if not (has and M.is_num(q['expr']) and q['expr'] == v):
                changes.append(('p.expr', v))
    elif nb and body != q.get('body') and has and not (M.is_int(q['expr']) and 0 <= q['expr'] < n):
        return (f'写明的开始表情 {M.fmt_val(q["expr"])} 超出「{nb["label"]}」的范围（共 {n} 帧），没有自动改成第 0 帧：'
                '请重新选开始表情（或「不指定 · 第 0 帧」），或换别的立绘'), 'expr'
    return '', ''


def plan_edit(P, sc, picks, action_id, edits, caps=None, T=None):
    """edits：作者改过的字段 → 新值（target / x / y / cx / cy / zoom / expr / preset / alpha / sx / sy / z / deg（角度）/
    body / policy / dur / curve；换装的 expr＝开始表情，None＝不指定）。返回 {'ok', 'why', 'field', 'changes': [(键, 值)],
    'label', 'warn': [后面节拍受影响的提示]}；键 '-p.名' ＝从 p 里去掉这个字段。
    changes 为空＝没有变化（不记入撤销）。这一拍里新出现的检查错误＝不写入；入场 / 退场 / 透明度 / 换装的改动让路线上
    别的节拍出现新的检查错误时照样写入，但把这些问题写在 warn 里（不自动改别的动作）；景深让镜头超出可用倍率时同样只提示。"""
    a, b = P.find_action(sc, action_id)
    if a is None:
        return _fail('这个动作已经不存在（可能已被撤销）')
    if not editable_action(a):
        return _fail('这种动作在本阶段只读')
    T = T or P.timing(sc, picks)
    if a['type'] == 'nod':
        return CN.plan_nod(P, sc, picks, a, b, edits, caps, T)
    if CN.is_cg(a):
        return CN.plan_cg(P, sc, picks, a, b, edits, caps, T)
    typ, q, changes = a['type'], a['p'], []
    tgt = a['target']
    unknown = [f for f in edits if f not in {'camera': ('cx', 'cy', 'zoom', 'dur', 'curve', 'from_cx', 'from_cy', 'from_zoom'),
                                              'move': ('target', 'x', 'y', 'dur', 'curve', 'segments'),
                                              'expr': ('target', 'expr', 'dur'),
                                              'enter': ('target', 'preset', 'dur', 'curve'),
                                              'exit': ('target', 'preset', 'dur', 'curve'),
                                              'fade': ('target', 'alpha', 'dur'),
                                              'scale': ('target', 'sx', 'sy', 'dur', 'curve'),
                                              'depth': ('target', 'z', 'dur', 'curve'),
                                              'tilt': ('target', 'deg', 'dur', 'curve'),
                                              'swap': ('target', 'body', 'policy', 'expr', 'dur')}[typ]]
    if unknown:
        return _fail(f'「{M.TYPE_LABEL[typ]}」没有字段 {unknown[0]}', unknown[0])

    def put(key, v, old):
        if v is None and old is None:
            return
        if v is None or old is None or not (M.is_num(old) and v == old):
            changes.append((key, v))
    if 'target' in edits:
        v = edits['target']
        if not (M.is_str(v) and P.actor(sc, v)):
            return _fail('对象必须是本场景的角色', 'target')
        if v != tgt:
            changes.append(('target', v))
            tgt = v
    seg_move_edit = False
    if typ == 'move':
        is_seg_before = M.move_segments(a) is not None
        if 'segments' in edits and edits['segments'] is not None:
            seg_move_edit = True
            why, field = MS.plan_move_segments(a, edits['segments'], zero_dur_ok(b, 'move'), changes)
            if why:
                return _fail(why, field)
        elif 'segments' in edits and edits['segments'] is None:
            if 'segments' in q:
                changes.append(('-p.segments', None))
            if 'x' not in edits:
                return _fail('切回普通移动需要目标 X', 'x')
            v, why = _int_in(edits['x'], *MOVE_X, '目标 X')
            if why:
                return _fail(why, 'x')
            put('p.x', v, q.get('x'))
            if 'y' in edits:
                yv = edits['y']
                if yv is not None:
                    yv, why = _int_in(yv, *MOVE_Y, '目标底边 Y')
                    if why:
                        return _fail(why, 'y')
                put('p.y', yv, q.get('y'))
        elif is_seg_before:
            if any(f in edits for f in ('x', 'y', 'dur', 'curve')):
                return _fail('分段移动请通过分段参数修改位移与时长', 'segments')
        else:
            if 'x' in edits:
                v, why = _int_in(edits['x'], *MOVE_X, '目标 X')
                if why:
                    return _fail(why, 'x')
                put('p.x', v, q.get('x'))
            if 'y' in edits:
                v = edits['y']
                if v is not None:
                    v, why = _int_in(v, *MOVE_Y, '目标底边 Y')
                    if why:
                        return _fail(why, 'y')
                put('p.y', v, q.get('y'))
    elif typ == 'camera':
        R = cam_zoom_range(P, sc, picks, b, caps, T)
        for f, lab, rg in (('cx', '中心 X', CAM_X), ('cy', '中心 Y', CAM_Y)):
            if f in edits:
                v, why = _int_in(edits[f], *rg, lab)
                if why:
                    return _fail(why, f)
                put('p.' + f, v, q.get(f))
        if 'zoom' in edits:
            lo, hi = zoom_limits(R)
            v, why = _int_in(edits['zoom'], lo, hi, '倍率', '%')
            if why:
                return _fail(f'{why}。{cam_zoom_note(R)}', 'zoom')
            put('p.zoom', v, q.get('zoom'))
        # 第三十四阶段：持续镜头（跨页）的起点 introFrom：只改动过的项，写成一个新的起点对象（一条撤销记录）
        f0 = M.intro_camera_from(a)
        fe = [k for k in ('from_cx', 'from_cy', 'from_zoom') if k in edits]
        if fe:
            if f0 is None:
                return _fail('这不是持续镜头，没有起点', fe[0])
            f2 = dict(f0)
            for k, lab, rg in (('cx', '起点 X', CAM_X), ('cy', '起点 Y', CAM_Y)):
                if 'from_' + k in edits:
                    v, why = _int_in(edits['from_' + k], *rg, lab)
                    if why:
                        return _fail(why, 'from_' + k)
                    f2[k] = v
            if 'from_zoom' in edits:
                lo, hi = zoom_limits(R)
                v, why = _int_in(edits['from_zoom'], lo, hi, '起点倍率', '%')
                if why:
                    return _fail(f'{why}。{cam_zoom_note(R)}', 'from_zoom')
                f2['zoom'] = v
            if f2 != f0:
                changes.append(('p.introFrom', f2))
    elif typ == 'scale':
        for f, lab in (('sx', '横向缩放'), ('sy', '纵向缩放')):
            if f in edits:
                v, why = _int_in(edits[f], *SCALE_RANGE, lab, '%')
                if why:
                    return _fail(why, f)
                put('p.' + f, v, q.get(f))
    elif typ == 'depth':
        if 'z' in edits:
            v, why = _int_in(edits['z'], *DEPTH_RANGE, '目标 Z')
            if why:
                return _fail(why, 'z')
            put('p.z', v, q.get('z'))
    elif typ == 'tilt':
        if 'deg' in edits:
            v = edits['deg']
            if not M.is_num(v):
                return _fail('角度必须是数字', 'deg')
            if v < TILT_DEG[0] or v > TILT_DEG[1]:
                return _fail(f'角度要在 {TILT_DEG[0]}～{TILT_DEG[1]}° 之间（输入的是 {M.fmt_val(v)}°）', 'deg')
            put('p.r', tilt_r(v), q.get('r'))      # 工程里仍按 R 保存（同现行 Studio）
    elif typ == 'swap':
        why, field = _swap_edit(P, sc, a, tgt, edits, changes)
        if why:
            return _fail(why, field)
    elif 'expr' in edits:
        body, via = expr_body(P, sc, picks, b, tgt, T)
        if not body:
            return _fail(f'不知道「{P.target_name(sc, tgt)}」这一拍的立绘有几个表情帧（立绘不存在），不能修改表情', 'expr')
        v, why = _int_in(edits['expr'], 0, body['exprs'] - 1, '表情帧')
        if why:
            return _fail(f'{why}（{"同拍换装后的新立绘" if via else "这一拍的立绘"}「{body["label"]}」共 {body["exprs"]} 帧）', 'expr')
        put('p.expr', v, q.get('expr'))
    if typ in ('enter', 'exit'):
        labels = M.ENTER_LABEL if typ == 'enter' else M.EXIT_LABEL
        preset = q.get('preset')
        if 'preset' in edits:
            v = edits['preset']
            if v not in labels:
                return _fail(f'方式只能是 {" / ".join(labels.values())}', 'preset')
            if v != preset:
                changes.append(('p.preset', v))
                if 'dur' not in edits:       # 现行 Studio 的规则：选直接＝0；从直接换回来、时长是 0＝淡入淡出 700 / 滑动 900；已有正的时长保留
                    d0 = a.get('dur')
                    if v == 'cut':
                        put('dur', 0, d0)
                    elif not (M.is_num(d0) and d0):
                        put('dur', default_dur(typ, v), d0)
            preset = v
        if 'dur' in edits:
            v = edits['dur']
            if preset == 'cut':
                if not M.num_eq(v, 0):
                    return _fail(f'{labels["cut"]}是即时生效的，时长只能是 0', 'dur')
                v = 0
            else:
                v, why = _int_in(v, *DUR_RANGE, '时长', ' ms')
                if why:
                    return _fail(why, 'dur')
            put('dur', v, a.get('dur'))
        if 'curve' in edits:
            v = edits['curve']
            if preset not in SLIDES:
                return _fail(f'只有滑入 / 滑出有节奏设置（{labels.get(preset, preset)}没有）', 'curve')
            if not (M.num_eq(v, 2) or M.num_eq(v, 3)):
                return _fail('节奏只能是慢起步或慢收尾', 'curve')
            put('curve', int(v), a.get('curve'))
    elif typ == 'fade':
        if 'alpha' in edits:
            v, why = _int_in(edits['alpha'], *ALPHA_RANGE, '不透明度')
            if why:
                return _fail(why, 'alpha')
            put('p.alpha', v, q.get('alpha'))
        if 'dur' in edits:
            v, why = _int_in(edits['dur'], *DUR_RANGE, '时长', ' ms')
            if why:
                return _fail(why, 'dur')
            put('dur', v, a.get('dur'))
    elif 'dur' in edits and not seg_move_edit:
        v = edits['dur']
        if typ in ('expr', 'swap'):      # 表情 / 换装：直接切换 0，渐变 100～6000 ms（两者范围相同）
            lo, hi = (EXPR_BLEND_MIN, EXPR_BLEND_MAX) if typ == 'expr' else (SWAP_BLEND_MIN, SWAP_BLEND_MAX)
            if not (M.num_eq(v, 0)):
                v, why = _int_in(v, lo, hi, '渐变时长', ' ms')
                if why:
                    return _fail(why + '（直接切换＝0）', 'dur')
            v = int(v)
        else:
            if M.intro_camera_from(a):      # 持续镜头按后端契约 200～600000 ms；普通镜头与其他动作不变
                lo, hi = M.INTRO_CAMERA_MIN_MS, M.INTRO_CAMERA_MAX_MS
            else:
                lo, hi = (0 if zero_dur_ok(b, typ) else DUR_RANGE[0]), DUR_RANGE[1]
            v, why = _int_in(v, lo, hi, '时长', ' ms')
            if why:
                return _fail(why, 'dur')
        put('dur', v, a.get('dur'))
    if 'curve' in edits and typ not in PRESENCE_TYPES and not seg_move_edit:
        v = edits['curve']
        if typ in ('expr', 'swap') or not (M.num_eq(v, 2) or M.num_eq(v, 3)):
            return _fail('节奏只能是慢起步或慢收尾', 'curve')
        put('curve', int(v), a.get('curve'))
    name = '镜头' if typ == 'camera' else f'{M.TYPE_LABEL[typ]}（{P.target_name(sc, tgt)}）'
    out = {'ok': True, 'why': '', 'field': '', 'changes': changes, 'label': f'修改{name}', 'warn': []}
    if not changes:
        return out
    b2 = copy.deepcopy(b)
    a2 = next(x for x in b2['actions'] if M.is_obj(x) and x.get('id') == action_id)
    apply_changes(a2, changes)
    bad = new_problems(beat_problems(P, sc, picks, b, caps, T), beat_problems(P, sc, picks, b2, caps, T))
    if bad:
        code = bad[0]['code']
        field = 'target' if 'target' in edits and code in (
            'channel-dup', 'not-on-stage', 'expr-range', 'enter-twice', 'enter-exit-conflict', 'scale-move', 'depth-move',
            'swap-body-owner') else \
            'body' if typ == 'swap' and 'body' in edits and code in ('expr-range', 'swap-body-owner', 'body-missing') else \
            'expr' if code in ('expr-range', 'swap-expr-clash', 'swap-expr-range') else \
            'dur' if typ == 'swap' and 'dur' in edits and code in ('swap-blend-alpha', 'swap-dur') else \
            'preset' if 'preset' in edits and code in ('channel-dup', 'swap-blend-alpha') else ''
        why = bad[0]['msg']
        if typ == 'swap' and code == 'expr-range':
            why += '（同一拍的表情与换装合成为一次过渡，按新立绘的帧数检查）；请先改那个表情，或换别的立绘'
        return _fail(why, field)
    if typ in ROUTE_TYPES:
        sc2 = copy.deepcopy(sc)
        apply_changes(P.find_action(sc2, action_id)[0], changes)
        out['warn'] = brief_warn(m for k, m in route_new(P, sc, sc2, picks, caps).items() if k[2] != b['id'])
    elif typ == 'depth':
        sc2 = copy.deepcopy(sc)
        apply_changes(P.find_action(sc2, action_id)[0], changes)
        out['warn'] = brief_warn(cam_warn(P, sc, sc2, picks, caps))
    return out


def apply_changes(a, changes):
    """把 plan_edit 的结果写进动作：只改这些键（'-p.名'＝去掉 p 里的这个字段），其他字段（含未知字段）原样保留。"""
    for k, v in changes:
        if k.startswith('-p.'):
            a['p'].pop(k[3:], None)
        elif k.startswith('p.'):
            a['p'][k[2:]] = v
        else:
            a[k] = v


def _existing(b, target, chans):
    return next((y for y in b['actions'] if M.is_obj(y) and y.get('target') == target and set(channels_of(y)) & set(chans)), None)


def _spec_action(spec):
    """'enter:fade' → {'type': 'enter', 'p': {'preset': 'fade'}}（只用来算通道）。"""
    ty, _, sub = spec.partition(':')
    return {'type': ty, 'p': {'preset': sub} if ty in ('enter', 'exit') else {}}


def presence_why(P, sc, S0, b, target, ty):
    """角色这一拍能不能做这种动作（按这一拍「开始前」的在场状态）：'' ＝可以。
    入场＝开始前不在场；退场＝开始前在场且不是同一拍入场；其他＝开始前在场或同一拍入场。"""
    A = S0['actors'].get(target)
    vis = bool(A and A.get('vis'))
    entering = any(y.get('type') == 'enter' and y.get('target') == target for y in b['actions'])
    nm = P.target_name(sc, target)
    if ty == 'enter':
        return f'「{nm}」这一拍开始前已经在场，不能再入场' if vis else ''
    if ty == 'exit':
        if entering:
            return f'「{nm}」在这一拍入场，同一拍不能再退场（请放到后面的节拍）'
        return '' if vis else f'「{nm}」这一拍开始前不在场，不能退场'
    return '' if vis or entering else f'「{nm}」在这一拍尚未入场或已退场'


def _same_type(b, target, ty):
    return next((y for y in b['actions'] if M.is_obj(y) and y.get('target') == target and y.get('type') == ty), None)


def add_items(P, sc, picks, b, caps=None, row=None, T=None):
    """这一拍可以加的镜头 / 移动 / 表情 / 入场 / 退场 / 透明度 / 缩放 / 景深 / 倾斜 / 换装（row＝'camera' / 'actor:键' 只列那一行）。
    返回 [{'label', 'short', 'group', 'target', 'spec', 'why', 'select'}]：why 非空＝不能加；
    select＝这一拍已有同种动作的 ID（点了就选中它，不加第二个）。"""
    if b['kind'] not in ('line', 'wait'):
        return [{'label': '只有台词 / 等待节拍可以添加镜头、移动、表情', 'target': '', 'spec': '', 'why': '其他节拍', 'select': None}]
    T, B, S0, _ = beat_ctx(P, sc, picks, b, T)
    off_route = '这一拍不在当前时间轴的路线上（播放不会经过）' if B is None else ''
    items = []
    if row in (None, 'camera'):
        ex = _existing(b, 'camera', ['camera'])
        if ex is not None:   # 同一通道只能一个：不再加第二个，点了选中已有的（同现行 Studio 对声音动作的做法）
            items.append({'label': '镜头', 'target': 'camera', 'spec': 'camera', 'why': '', 'select': ex['id']})
        else:
            items += [{'label': label, 'target': 'camera', 'spec': spec, 'why': off_route, 'select': None}
                      for spec, label in ADD_CAMERA]
    for x in sc['actors']:
        if row not in (None, 'actor:' + x['key']):
            continue
        nm = P.actor_name(x)
        for spec, short in ACTOR_ADD:
            ty = spec.partition(':')[0]
            same = _same_type(b, x['key'], ty)
            why = off_route or ('' if same is not None else presence_why(P, sc, S0, b, x['key'], ty))
            if same is None and not why:
                ex = _existing(b, x['key'], channels_of(_spec_action(spec)))
                if ex is not None:
                    chs = set(channels_of(ex)) & set(channels_of(_spec_action(spec)))
                    why = f'已有「{M.TYPE_LABEL.get(ex.get("type"), ex.get("type"))}」占用{"、".join(CH_LABEL[c] for c in chs)}通道'
                else:
                    why = par_block(b, x['key'], ty, caps) or CN.nod_conflict(P, sc, b, x['key'], ty)
                if not why and ty == 'nod':
                    why = CN.nod_add_why(P, sc, b, S0, x['key'], caps)
            items.append({'label': f'{nm} · {short}', 'short': short, 'group': nm, 'target': x['key'], 'spec': spec,
                          'why': why, 'select': same['id'] if same is not None and not off_route else None})
        items += _swap_items(P, sc, b, x, S0, off_route, nm)
    import desktop_extra_actions as XA      # 第十九阶段：背景 / CG / 声音 / 持续运动（第二十六阶段：粒子要 caps）
    return items + XA.add_items(P, sc, picks, b, row, S0, off_route, caps)


def _swap_items(P, sc, b, x, S0, off_route, nm):
    """「换装 / 换身体」：列出这个角色已登记、与这一拍之前不同的每一套立绘（作者自己选，不自动挑、不借别的角色的）。
    这一拍已有这个角色的换装＝选中它；不能加时只列一行并写明原因。"""
    key = x['key']
    base = {'group': nm, 'target': key, 'spec': 'swap', 'select': None}
    same = _same_type(b, key, 'swap')
    if same is not None:
        return [dict(base, label=f'{nm} · 换装', short='换装', why=off_route, select=None if off_route else same['id'])]
    why = off_route or presence_why(P, sc, S0, b, key, 'swap')
    bodies = char_bodies(P, sc, key)
    A0 = S0['actors'].get(key)
    cur = A0['body'] if A0 else x['body']
    cands = [y for y in bodies if y['id'] != cur]
    if not why and not cands:
        why = f'「{nm}」只有一套已登记的立绘；这里不导入、不登记新立绘'
    if why:
        return [dict(base, label=f'{nm} · 换装 / 换身体', short='换装 / 换身体', why=why)]
    tag = lambda y: '' if y.get('ext') else '（本地 PNG）' if M.is_local(y) else '（示意，无原作图像）'  # noqa: E731
    return [dict(base, label=f'{nm} · 换装 → {y["label"]}' + tag(y), short=f'换装 → {y["label"]}' + tag(y), spec='swap:' + y['id'], why='')
            for y in cands]


def fill_add_menu(menu, items, on_add, on_select, group=False):
    """把 add_items 的结果放进 QMenu：不能加的写明原因并停用；这一拍已有同种动作＝选中它。
    group＝角色的动作按角色放进子菜单（节拍右栏的「添加…」列出全部角色时用）。"""
    subs, shown = {}, set()
    for it in items:
        m, label = menu, it['label']
        if group and it.get('group'):
            if it['group'] not in subs:
                subs[it['group']] = menu.addMenu(it['group'])
            m, label = subs[it['group']], it.get('short', label)
        if it.get('sub'):                       # 一组同类的选择（例如粒子的各个预设）再放进一个子菜单
            key = (id(m), it['sub'])
            if key not in subs:
                subs[key] = m.addMenu(it['sub'] if m is menu else it.get('sub_short', it['sub']))
            m, label = subs[key], it.get('short', label)
        if it['select'] and not it['why']:
            if (id(m), it['select']) in shown:     # 同一个已有动作只列一次（例如四种入场方式都指向它）
                continue
            shown.add((id(m), it['select']))
            ty = it['spec'].partition(':')[0]
            if ty in ('enter', 'exit', 'swap'):     # 几种方式 / 几套立绘都指向同一个已有动作：只写「入场 / 退场 / 换装」
                label = M.TYPE_LABEL[ty] if m is not menu else f'{it["group"]} · {M.TYPE_LABEL[ty]}'
            act = m.addAction(f'{label}（这一拍已有，选中它）')
            act.triggered.connect(lambda _c=False, aid=it['select']: on_select(aid))
        elif it['why']:
            m.addAction(f'{label}（{it["why"]}）').setEnabled(False)
        else:
            act = m.addAction(label)
            act.triggered.connect(lambda _c=False, t=it['target'], s=it['spec']: on_add(t, s))


def plan_add(P, sc, picks, b, target, spec, caps=None, T=None):
    """新动作的默认值同现行 Studio 的 newAction（还没有 ID：调用方写入前再取）。
    返回 {'ok', 'why', 'action', 'select', 'label', 'warn'}：select＝这一拍已有同种动作（不再加第二个，选中它）；
    这一拍里会出现新的检查错误＝不加；路线上后面的节拍受影响（例如退场后还有这个角色的动作、景深让镜头超出可用倍率）
    ＝照样加，写在 warn 里。"""
    def no(why, select=None):
        return {'ok': False, 'why': why, 'action': None, 'select': select, 'label': '', 'warn': []}
    if b['kind'] not in ('line', 'wait'):
        return no('只有台词 / 等待节拍可以在这里添加动作')
    ty, _, sub = spec.partition(':')
    import desktop_extra_actions as XA
    if ty in XA.EXTRA_TYPES:
        return XA.plan_add(P, sc, picks, b, target, spec, caps)
    if ty not in EDIT_TYPES or (ty == 'camera') != (target == 'camera'):
        return no('本阶段只能添加镜头、移动、表情、入场、退场、透明度、缩放、景深、倾斜、换装')
    if ty in ('enter', 'exit') and sub not in M.ENTER_LABEL:
        return no('未知的入场 / 退场方式')
    if ty == 'swap' and sub not in {x['id'] for x in char_bodies(P, sc, target)}:
        return no(f'只能换成「{P.target_name(sc, target)}」在本工程已登记的立绘（不借用别的角色的立绘）')
    T, B, S0, _ = beat_ctx(P, sc, picks, b, T)
    if B is None:
        return no('这一拍不在当前时间轴的路线上（播放不会经过），不能添加动作')
    if ty != 'camera':
        if not P.actor(sc, target):
            return no('请选择本场景的角色')
        same = _same_type(b, target, ty)
        if same is not None:
            return no(f'这一拍「{P.target_name(sc, target)}」已经有「{M.TYPE_LABEL[ty]}」（不再加第二个）', same['id'])
        why = presence_why(P, sc, S0, b, target, ty)
        if why:
            return no(why)
    ex = _existing(b, target, channels_of(_spec_action(spec)))
    if ex is not None:
        what = M.TYPE_LABEL.get(ex.get('type'), ex.get('type'))
        return no(f'这一拍「{P.target_name(sc, target)}」已经有「{what}」（同一通道只能有一个动作，第二个须放到下一节拍）',
                  ex['id'] if ex.get('type') == ty else None)
    why = par_block(b, target, ty, caps) if ty != 'camera' else ''
    if why:
        return no(f'「{P.target_name(sc, target)}」{why}；请放到前后的节拍')
    why = CN.nod_conflict(P, sc, b, target, ty) if ty != 'camera' else ''
    if not why and ty == 'nod':
        why = CN.nod_add_why(P, sc, b, S0, target, caps)
    if why:
        return no(why)
    S = PB.state_at(P, sc, picks, B.start, T)
    A = S['actors'].get(target)
    if ty == 'camera':
        cm, sub = S['cam'], spec.split(':')[1] if ':' in spec else 'push'
        if sub == 'reset':
            act = {'target': 'camera', 'type': 'camera', 'p': dict(CAM_HOME), 'dur': 1400, 'curve': 3}
        elif sub == 'pan':
            act = {'target': 'camera', 'type': 'camera', 'p': {'cx': js_round(M.clamp(cm['cx'] + 120, 0, M.STAGE_W)),
                   'cy': js_round(cm['cy']), 'zoom': js_round(cm['zoom'])}, 'dur': 1600, 'curve': 3}
        else:
            lo, hi = zoom_limits(cam_zoom_range(P, sc, picks, b, caps, T))
            act = {'target': 'camera', 'type': 'camera', 'p': {'cx': 640, 'cy': 340,
                   'zoom': M.clamp(js_round(cm['zoom'] + 10), lo, hi)}, 'dur': 1600, 'curve': 3}
        label = dict(ADD_CAMERA)['camera:' + sub if sub in ('push', 'pan', 'reset') else 'camera:push']
    elif ty == 'move':
        x = js_round(M.clamp(A['x'] + (160 if A['x'] < 640 else -160), 80, 1200)) if A else 640
        act = {'target': target, 'type': 'move', 'p': {'x': x, 'y': None}, 'dur': 900, 'curve': 3}
        label = f'{P.target_name(sc, target)} 移动'
    elif ty in ('enter', 'exit'):
        act = {'target': target, 'type': ty, 'p': {'preset': sub}, 'dur': default_dur(ty, sub), 'curve': 3}
        label = f'{P.target_name(sc, target)} {M.TYPE_LABEL[ty]}（{(M.ENTER_LABEL if ty == "enter" else M.EXIT_LABEL)[sub]}）'
    elif ty == 'fade':
        act = {'target': target, 'type': 'fade', 'p': {'alpha': 128 if A and A['alpha'] > 128 else 255},
               'dur': default_dur('fade'), 'curve': 3}
        label = f'{P.target_name(sc, target)} 透明度'
    elif ty in GEOM_TYPES:
        # 同现行 Studio 的 newAction：缩放 110% × 110% · 600 ms；景深＝这一拍开始时的 Z −300（500～2400），没有状态时 1300 · 900 ms；
        # 倾斜 R 100（5°）· 600 ms。节奏都是慢收尾
        p = ({'sx': 110, 'sy': 110} if ty == 'scale' else {'r': 100} if ty == 'tilt' else
             {'z': M.clamp(js_round(A['z'] - 300), *DEPTH_RANGE) if A else 1300})
        act = {'target': target, 'type': ty, 'p': p, 'dur': 900 if ty == 'depth' else 600, 'curve': 3}
        label = f'{P.target_name(sc, target)} {M.TYPE_LABEL[ty]}'
    elif ty == 'swap':
        # 同现行 Studio 的 tiSwapOk：作者选的立绘、KEEP、200 ms 渐变；不写开始表情（＝新立绘的第 0 帧，不沿用旧表情号）
        if sub == body_before(P, sc, picks, b, target, T):
            return no(f'「{P.target_name(sc, target)}」这一拍之前已经是这套立绘')
        act = {'target': target, 'type': 'swap', 'p': {'body': sub, 'policy': 'keep'}, 'dur': SWAP_BLEND_DEFAULT, 'curve': 3}
        label = f'{P.target_name(sc, target)} 换装 → {P.body(sub)["label"]}'
    elif ty == 'nod':
        # 原作默认：75 脚本单位 · 原作时长（标称 450 ms）· 慢收尾（不是 24 像素）
        act = CN.new_nod(target)
        label = f'{P.target_name(sc, target)} 点头（原作默认）'
    else:
        body, _ = expr_body(P, sc, picks, b, target, T)
        if not body:
            return no(f'不知道「{P.target_name(sc, target)}」这一拍的立绘有几个表情帧，不能添加表情')
        n = body['exprs']
        sw = next((y for y in b['actions'] if y.get('type') == 'swap' and y.get('target') == target), None)
        if sw is not None and 'expr' in sw['p']:
            e = sw['p']['expr']
        else:
            cur = 0 if sw is not None else (A['expr'] if A and M.is_int(A.get('expr')) else 0)
            e = (int(cur) + 1) % n
        act = {'target': target, 'type': 'expr', 'p': {'expr': e}, 'dur': EXPR_BLEND_DEFAULT, 'curve': 3}
        label = f'{P.target_name(sc, target)} 表情'
    b2 = copy.deepcopy(b)
    b2['actions'].append(dict(act, id='__new__'))
    bad = new_problems(beat_problems(P, sc, picks, b, caps, T), beat_problems(P, sc, picks, b2, caps, T))
    if bad:
        return no(bad[0]['msg'] + ('（同一拍的表情与换装合成为一次过渡，按新立绘的帧数检查）'
                                   if ty == 'swap' and bad[0]['code'] == 'expr-range' else ''))
    warn = [w for w in [CN.nod_next_note(P, sc, b, act)] if w] if ty == 'nod' else []
    if ty in ROUTE_TYPES or ty == 'depth':
        sc2 = copy.deepcopy(sc)
        P.beat(sc2, b['id'])['actions'].append(dict(act, id='__new__'))
        warn = brief_warn(cam_warn(P, sc, sc2, picks, caps) if ty == 'depth' else
                          (m for k, m in route_new(P, sc, sc2, picks, caps).items() if k[2] != b['id']))
    return {'ok': True, 'why': '', 'action': act, 'select': None, 'label': f'添加动作：{label}', 'warn': warn}


# ---------------------------------------------------------------- 右栏编辑器
EDITOR_QSS = f"""
QSpinBox, QDoubleSpinBox {{ background: {C['input']}; border: 1px solid rgba(126,171,184,0.8); padding: 2px 4px; min-height: 18px; }}
QSpinBox:focus, QDoubleSpinBox:focus {{ border: 1px solid {C['accent']}; }}
QSpinBox:disabled, QDoubleSpinBox:disabled {{ color: #6f8a92; border: 1px dashed rgba(126,171,184,0.5); }}
QSpinBox[bad="true"], QDoubleSpinBox[bad="true"], QComboBox[bad="true"] {{ border: 1px solid {C['err']}; }}
QCheckBox {{ spacing: 6px; }}
"""


class NumBox(QSpinBox):
    """整数输入。keyboardTracking 关闭：输入过程中不逐字发出；Enter＝应用。范围放得很宽，合法范围在应用时检查
    （工程里已有的范围外的值照原样显示，不被输入框截断）。没有焦点时滚轮不改值。"""
    enter = Signal()

    def __init__(self, step=1, suffix=''):
        super().__init__()
        self.setRange(-999999, 999999)
        self.setSingleStep(step)
        self.setKeyboardTracking(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccelerated(True)
        if suffix:
            self.setSuffix(suffix)
        self.setMinimumWidth(78)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.interpretText()
            self.enter.emit()
            return
        super().keyPressEvent(e)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class DegBox(QDoubleSpinBox):
    """倾斜角度（°，两位小数，步长 0.5）。其余同 NumBox：Enter＝应用，没有焦点时滚轮不改值，范围放宽、应用时再检查。"""
    enter = Signal()

    def __init__(self):
        super().__init__()
        self.setDecimals(2)
        self.setRange(-99999, 99999)
        self.setSingleStep(.5)
        self.setKeyboardTracking(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSuffix(' °')
        self.setMinimumWidth(78)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.interpretText()
            self.enter.emit()
            return
        super().keyPressEvent(e)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class _Combo(QComboBox):
    """只有用户选择（activated）才算改动；没有焦点时滚轮不改值。"""

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(80)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


def _wrap(text, role=None, px=11):
    lab = make_label(str(text), role, px=px, wrap=True)
    lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    lab.setMinimumWidth(40)
    return lab


def _row(*widgets, stretch=True):
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)
    for x in widgets:
        h.addWidget(x)
    if stretch:
        h.addStretch(1)
    return w


def _same(v, old):
    if v is None or old is None:
        return v is None and old is None
    if isinstance(v, (list, dict)) or isinstance(old, (list, dict)):
        return type(v) is type(old) and M.js_stringify(v) == M.js_stringify(old)
    return M.is_num(old) and M.is_num(v) and v == old if not M.is_str(v) else v == old


class ActionEditor(QWidget):
    """一个镜头 / 移动 / 表情 / 入场 / 退场 / 透明度 / 缩放 / 景深 / 倾斜 / 换装动作的编辑草稿。读（填入工程里的值）与写（作者点「应用修改」或 Enter）分开：
    填入时屏蔽信号（下拉框只认 activated），不算作者的改动；只把作者动过且与工程不同的字段交给主窗口检查后一次写入（一条撤销记录）。"""
    committed = Signal(object)    # {字段: 新值}
    stateChanged = Signal()       # 草稿状态变了（有无未应用的修改 / 被拒绝）
    retryCaps = Signal()          # 作者要求重新读取后端能力

    def __init__(self, P, sc, b, a, picks, caps, T=None):
        super().__init__()
        self.P, self.sc, self.b, self.a, self.picks = P, sc, b, a, picks
        self.caps = caps or dict(IDLE_CAPS)
        self.T = T or P.timing(sc, picks)
        self.typ = a['type']
        self.rejected = ''
        self._touched = set()
        self._orig = {}
        self._w = {}
        self.curve_btns, self.mode_btns, self.curve_row = {}, {}, ()
        self.move_mode_btns = {}
        self._move_abs_rows, self._move_seg_rows = (), ()
        self._move_time_rows = ()
        self.seg_editor = self.move_start_lab = None
        self.setStyleSheet(EDITOR_QSS)
        self._v = QVBoxLayout(self)
        self._v.setContentsMargins(0, 0, 0, 0)
        self._v.setSpacing(4)
        _, self.B, self.S0, self.S1 = beat_ctx(P, sc, picks, b, self.T)
        self._build()
        self.revert(emit=False)

    # ---- 构造
    def _grid(self, title, rows):
        self._v.addWidget(title if isinstance(title, QWidget) else SectionHeader(title))
        g = QGridLayout()
        g.setContentsMargins(14, 0, 0, 4)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(4)
        g.setColumnStretch(1, 1)
        keys = []
        for i, (key, w) in enumerate(rows):
            k = make_label(key, 'key', px=12, wrap=True)
            k.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            k.setMinimumWidth(56 if key else 0)
            k.setMaximumWidth(84)
            g.addWidget(k, i, 0)
            g.addWidget(w, i, 1)
            keys.append(k)
        self._v.addLayout(g)
        return keys

    def _num(self, field, step=1, suffix=''):
        w = NumBox(step, suffix)
        w.valueChanged.connect(lambda _v, f=field: self._touch(f))
        w.enter.connect(self.commit)
        self._w[field] = w
        return w

    def _seg(self, options, on_click):
        """两个互斥按钮（节奏 / 切换方式）。"""
        grp = QButtonGroup(self)
        grp.setExclusive(True)
        btns = {}
        for v, label in options:
            btn = CrystalButton(label)
            btn.setCheckable(True)
            btn.setProperty('label', label)
            grp.addButton(btn)
            btn.clicked.connect(lambda _c=False, vv=v: on_click(vv))
            btns[v] = btn
        return btns, _row(*btns.values())

    def _build(self):
        P, sc, a, ty = self.P, self.sc, self.a, self.typ
        rows = []
        if ty != 'camera':
            cb = _Combo()
            ch0 = (P.actor(sc, a['target']) or {}).get('char')
            for x in sc['actors']:
                why = '' if x['key'] == a['target'] else presence_why(P, sc, self.S0, self.b, x['key'], ty)
                tag = ('（这一拍开始前已在场）' if ty == 'enter' else '（同一拍入场）' if '同一拍' in why else '（这一拍不在场）') if why else ''
                other = ty == 'swap' and x['char'] != ch0       # 立绘属于角色：换装不能换给别的角色
                cb.addItem(P.actor_name(x) + ('（别的角色，立绘不通用）' if other else tag), x['key'])
                if other:
                    cb.model().item(cb.count() - 1).setEnabled(False)
            cb.activated.connect(lambda _i: self._on_target())
            self._w['target'] = cb
            rows.append(('对象', cb))
        move_abs_idx, move_seg_idx = [], []
        if ty == 'move':
            self.move_mode_btns, mseg = self._seg((('abs', '普通移动'), ('seg', '分段移动')), self._on_move_mode)
            rows.append(('移动方式', mseg))
            move_abs_idx.append(len(rows))
            rows.append(('目标 X', _row(self._num('x', 10))))
            self.keep_y = QCheckBox('保持当前高度')
            self.keep_y.toggled.connect(lambda _on: (self._touch('y'), self._refresh()))
            move_abs_idx.append(len(rows))
            rows.append(('目标底边 Y', _row(self._num('y', 10), self.keep_y)))
            self.move_start_lab = _wrap('', 'dim')
            move_abs_idx.append(len(rows))
            rows.append(('', self.move_start_lab))
            self.seg_editor = MS.MoveSegmentsEditor()
            self.seg_editor.changed.connect(lambda: self._touch('segments'))
            self.seg_editor.enter.connect(self.commit)
            self._w['segments'] = self.seg_editor
            move_seg_idx.append(len(rows))
            rows.append(('分段', self.seg_editor))
        elif ty == 'camera':
            if M.intro_camera_from(a):            # 持续镜头（跨页）：起点 → 终点
                rows += [('起点 X', _row(self._num('from_cx', 10))), ('起点 Y', _row(self._num('from_cy', 10))),
                         ('起点倍率', _row(self._num('from_zoom', 5, ' %')))]
            rows += [('中心 X', _row(self._num('cx', 10))), ('中心 Y', _row(self._num('cy', 10))),
                     ('倍率', _row(self._num('zoom', 5, ' %')))]
            home = CrystalButton('复位 640, 360 · 100%')
            home.setToolTip('把中心与倍率填成 640, 360 · 100%（时长、节奏不变）；按「应用修改」才写入')
            home.clicked.connect(self._cam_home)
            rows.append(('', _row(home)))
        elif ty in ('enter', 'exit'):
            pc = _Combo()
            for k, lab in (M.ENTER_LABEL if ty == 'enter' else M.EXIT_LABEL).items():
                pc.addItem(lab, k)
            pc.activated.connect(lambda _i: self._on_preset())
            self._w['preset'] = pc
            rows.append(('方式', pc))
        elif ty == 'fade':
            rows.append(('不透明度', _row(self._num('alpha', 5), _wrap(f'{ALPHA_RANGE[0]}～{ALPHA_RANGE[1]}', 'dim'))))
        elif ty in GEOM_TYPES:
            if ty == 'scale':
                rows += [('横向', _row(self._num('sx', 5, ' %'), _wrap(f'{SCALE_RANGE[0]}～{SCALE_RANGE[1]}%', 'dim'))),
                         ('纵向', _row(self._num('sy', 5, ' %')))]
            elif ty == 'depth':
                rows.append(('目标 Z', _row(self._num('z', 50), _wrap(f'{DEPTH_RANGE[0]}～{DEPTH_RANGE[1]}（越大越远）', 'dim'))))
            else:
                w = DegBox()
                w.valueChanged.connect(lambda _v: self._touch('deg'))
                w.enter.connect(self.commit)
                self._w['deg'] = w
                self.r_lab = _wrap('', 'dim')
                rows += [('角度', _row(w, self.r_lab)), ('', _wrap(f'{TILT_DEG[0]}～{TILT_DEG[1]}°，正数向右倾斜', 'dim'))]
            A0 = self.S0['actors'].get(a['target'])
            if A0:
                now = (f'横 {M.fmt_val(js_round(A0["sx"]))}% · 纵 {M.fmt_val(js_round(A0["sy"]))}%' if ty == 'scale' else
                       f'Z {M.fmt_val(js_round(A0["z"]))}' if ty == 'depth' else f'{M.fmt_val(tilt_deg(A0["r"]))}°')
                rows.append(('', _wrap(f'这一拍开始时：{now}', 'dim')))
        elif ty == 'swap':
            # 换成哪套：只列这个角色已登记的立绘；尺寸方针 KEEP / SOURCE；开始表情（不指定＝新立绘的第 0 帧）
            bc = _Combo()
            bc.activated.connect(lambda _i: self._on_body())
            pc = _Combo()
            for k, lab in SWAP_POLICY_UI.items():
                pc.addItem(lab, k)
            pc.activated.connect(lambda _i: self._touch('policy'))
            fc = _Combo()
            fc.activated.connect(lambda _i: self._touch('expr'))
            self._w.update(body=bc, policy=pc, expr=fc)
            self.bodies_lab, self.policy_lab, self.frames_lab = _wrap('', 'dim'), _wrap('', 'dim'), _wrap('', 'dim')
            rows += [('换成', bc), ('', self.bodies_lab), ('尺寸方针', pc), ('', self.policy_lab),
                     ('开始表情', fc), ('', self.frames_lab)]
            A0 = self.S0['actors'].get(a['target'])
            ob = P.body(A0['body']) if A0 else None
            if A0 and ob:
                rows.append(('', _wrap(f'这一拍开始时：「{ob["label"]}」· 表情 {M.fmt_val(A0["expr"])} · 立绘高 {M.fmt_val(js_round(A0["h"]))}'
                                       f' · 局部缩放 {M.fmt_val(js_round(A0["sx"]))}% × {M.fmt_val(js_round(A0["sy"]))}%', 'dim')))
        else:
            fc = _Combo()
            fc.activated.connect(lambda _i: (self._touch('expr'), self._refresh()))
            self._w['expr'] = fc
            self.frames_lab = _wrap('', 'dim')
            rows += [('表情帧', fc), ('', self.frames_lab)]
        pkeys = self._grid('参数（可编辑）', rows)
        if ty == 'move':
            self._move_abs_rows = tuple(w for i in move_abs_idx for w in (pkeys[i], rows[i][1]))
            self._move_seg_rows = tuple(w for i in move_seg_idx for w in (pkeys[i], rows[i][1]))
        self.notes = QVBoxLayout()
        self.notes.setContentsMargins(14, 0, 0, 2)
        self.notes.setSpacing(3)
        self._v.addLayout(self.notes)
        rows = []
        if ty in ('expr', 'swap'):        # 表情 / 换装：直接切换 0 ms，渐变 100～6000 ms（默认都是 200）
            self.mode_btns, seg = self._seg((('cut', '直接切换'), ('blend', '渐变')), self._on_mode)
            rows.append(('切换方式', seg))
            dflt = CrystalButton(f'恢复默认 {EXPR_BLEND_DEFAULT if ty == "expr" else SWAP_BLEND_DEFAULT}ms')
            dflt.clicked.connect(self._expr_default)
            self.dflt_btn = dflt
            rows.append(('渐变时长', _row(self._num('dur', 10, ' ms'))))
            rows.append(('', _row(dflt)))
        elif ty in PRESENCE_TYPES:
            # 入退场：直接出现 / 消失＝0 ms；只有滑入滑出显示节奏（淡入淡出、直接没有节奏的界面，但保存的值不删）。透明度没有节奏
            rows.append(('时长', _row(self._num('dur', 100, ' ms'))))
            self.dur_hint = _wrap('', 'dim')
            rows.append(('', self.dur_hint))
            if ty != 'fade':
                self.curve_btns, seg = self._seg(CURVES, self._on_curve)
                rows.append(('节奏', seg))
        else:
            rows.append(('时长', _row(self._num('dur', 100, ' ms'))))
            if M.intro_camera_from(self.a):
                rows.append(('', _wrap(f'{M.INTRO_CAMERA_MIN_MS}～{M.INTRO_CAMERA_MAX_MS} ms（持续镜头，不占本拍时长）', 'dim')))
            else:
                lo = 0 if zero_dur_ok(self.b, ty) else DUR_RANGE[0]
                rows.append(('', _wrap(f'{lo}～{DUR_RANGE[1]} ms' + ('（0＝CG 退场后在黑／白场内直接设好）' if lo == 0 else ''), 'dim')))
            self.curve_btns, seg = self._seg(CURVES, self._on_curve)
            rows.append(('节奏', seg))
        header = SectionHeader('时间')
        keys = self._grid(header, rows)
        if ty == 'move':
            self._move_time_rows = (header,) + tuple(w for i in range(len(rows)) for w in (keys[i], rows[i][1]))
        if ty in ('enter', 'exit'):
            self.curve_row = (keys[-1], seg)
        self.time_notes = QVBoxLayout()
        self.time_notes.setContentsMargins(14, 0, 0, 2)
        self.time_notes.setSpacing(3)
        self._v.addLayout(self.time_notes)
        self.status = _wrap('', 'dim', px=12)
        self.btn_apply = CrystalButton('应用修改', primary=True)
        self.btn_apply.setToolTip('检查后一次写入工程（一条撤销记录）；输入框里按 Enter 也一样')
        self.btn_apply.clicked.connect(self.commit)
        self.btn_revert = CrystalButton('还原')
        self.btn_revert.setToolTip('放弃还没应用的修改，回到工程里的值')
        self.btn_revert.clicked.connect(lambda: self.revert())
        box = QVBoxLayout()
        box.setContentsMargins(14, 4, 0, 2)
        box.setSpacing(4)
        box.addWidget(_row(self.btn_apply, self.btn_revert))
        box.addWidget(self.status)
        box.addWidget(_wrap('按「应用修改」或 Enter 生效（可撤销）。', 'dim'))
        self._v.addLayout(box)

    def _move_start_pos(self, target):
        A = self.S0['actors'].get(target)
        if A:
            return float(A['x']), float(A['y'])
        act = self.P.actor(self.sc, target)
        if act:
            base = self.P.base_of(act)
            return float(base['x']), float(base['bottomY'])
        return None

    def _is_seg_mode(self):
        return self.typ == 'move' and bool(self.move_mode_btns.get('seg') and self.move_mode_btns['seg'].isChecked())

    def _update_move_start_hint(self, target):
        pos = self._move_start_pos(target)
        if self.seg_editor is not None:
            self.seg_editor.set_start_pos(pos)
        if self.move_start_lab is not None:
            self.move_start_lab.setText(f'这一拍开始时：X {js_round(pos[0])} · 底边 Y {js_round(pos[1])}' if pos else '')

    # ---- 读：工程里的值 → 输入框（屏蔽信号，不算改动）
    def revert(self, emit=True):
        a, q, ty = self.a, self.a['p'], self.typ
        self._orig = {'dur': a.get('dur')}
        if ty != 'camera':
            self._orig['target'] = a['target']
        if ty == 'move':
            segs = M.move_segments(a)
            self._orig.update(x=q.get('x'), y=q.get('y'), curve=a.get('curve'),
                              segments=copy.deepcopy(segs) if segs is not None else None)
        elif ty == 'camera':
            self._orig.update(cx=q.get('cx'), cy=q.get('cy'), zoom=q.get('zoom'), curve=a.get('curve'))
            f = M.intro_camera_from(a)
            if f:
                self._orig.update(from_cx=f.get('cx'), from_cy=f.get('cy'), from_zoom=f.get('zoom'))
        elif ty in ('enter', 'exit'):
            self._orig.update(preset=q.get('preset'), curve=a.get('curve'))
        elif ty == 'fade':
            self._orig['alpha'] = q.get('alpha')
        elif ty == 'scale':
            self._orig.update(sx=q.get('sx'), sy=q.get('sy'), curve=a.get('curve'))
        elif ty == 'depth':
            self._orig.update(z=q.get('z'), curve=a.get('curve'))
        elif ty == 'tilt':
            r = q.get('r')
            self._orig.update(deg=tilt_deg(r) if M.is_num(r) else None, curve=a.get('curve'))
        elif ty == 'swap':        # 开始表情没写＝None（新立绘的第 0 帧）
            self._orig.update(body=q.get('body'), policy=q.get('policy'), expr=q['expr'] if 'expr' in q else None)
        else:
            self._orig['expr'] = q.get('expr')
        blockers = [QSignalBlocker(w) for w in list(self._w.values())
                    + ([self.keep_y] + list(self.move_mode_btns.values()) if ty == 'move' else [])]
        try:
            if 'target' in self._w:
                cb = self._w['target']
                cb.setCurrentIndex(max(0, cb.findData(a['target'])))
            for f in ('x', 'cx', 'cy', 'zoom', 'from_cx', 'from_cy', 'from_zoom', 'alpha', 'sx', 'sy', 'z'):
                if f in self._w:
                    self._show_num(self._w[f], self._orig[f])
            if 'deg' in self._w and M.is_num(self._orig['deg']):
                w = self._w['deg']
                w.setValue(M.clamp(self._orig['deg'], w.minimum(), w.maximum()))   # 角度照原样显示（不截到 ±50°）
            if 'preset' in self._w:
                pc = self._w['preset']
                pc.setCurrentIndex(max(0, pc.findData(self._orig['preset'])))
            if ty == 'move':
                pos = self._move_start_pos(a['target'])
                x0, y0 = pos if pos else (640.0, 780.0)
                segs = self._orig['segments']
                self.move_mode_btns['seg' if segs is not None else 'abs'].setChecked(True)
                self._update_move_start_hint(a['target'])
                if segs is not None:
                    self.seg_editor.set_segments(segs)
                    tdx, tdy = M.move_segments_total(segs)
                    self._show_num(self._w['x'], M.clamp(js_round(x0 + tdx), *MOVE_X))
                    self.keep_y.setChecked(abs(tdy) < 1e-6)
                    self._show_num(self._w['y'], y0 if abs(tdy) < 1e-6 else M.clamp(js_round(y0 + tdy), *MOVE_Y))
                else:
                    y = self._orig['y']
                    self.keep_y.setChecked(y is None)
                    self._show_num(self._w['y'], y if y is not None else y0)
                    self.seg_editor.set_segments(MS.segments_from_abs(x0, y0, self._orig['x'], y, a.get('dur'), a.get('curve')))
            if ty == 'expr':
                self._fill_frames(a['target'], self._orig['expr'])
            elif ty == 'swap':
                self._fill_bodies(a['target'], self._orig['body'])
                pc = self._w['policy']
                pc.setCurrentIndex(max(0, pc.findData(self._orig['policy'])))
                self._fill_start(self._orig['body'], self._orig['expr'])
            if ty in ('expr', 'swap'):
                blend = M.is_num(a.get('dur')) and a['dur'] > 0
                self.mode_btns['blend' if blend else 'cut'].setChecked(True)
                self._show_num(self._w['dur'], a['dur'] if blend else self._blend_default())
            else:
                self._show_num(self._w['dur'], a.get('dur'))
                c = a.get('curve')
                for v, btn in self.curve_btns.items():
                    btn.setChecked(M.num_eq(c, v))
        finally:
            for bl in blockers:
                bl.unblock()
        self._touched.clear()
        self.mark(None, emit=False)
        if not self.notes.count():
            self._fill_notes()
        self._refresh(emit=emit)

    @staticmethod
    def _show_num(w, v):
        if M.is_num(v):
            w.setValue(int(M.clamp(js_round(v), w.minimum(), w.maximum())))

    def _fill_frames(self, target, keep):
        """表情帧的选项按这个对象这一拍的身体（不借别的身体的帧数）；工程里已有的超出范围的帧号照原样列出。"""
        fc = self._w['expr']
        body, via = expr_body(self.P, self.sc, self.picks, self.b, target, self.T)
        fc.clear()
        n = body['exprs'] if body else 0
        for k in range(n):
            fc.addItem(f'第 {k} 帧', k)
        if M.is_num(keep) and not (M.is_int(keep) and 0 <= keep < n):
            fc.addItem(f'第 {M.fmt_val(keep)} 帧（超出范围）', keep)
        fc.setCurrentIndex(max(0, fc.findData(keep)))
        fc.setEnabled(bool(body))
        if body:
            self.frames_lab.setText(f'{"同拍换装后的新立绘" if via else "这一拍的立绘"}「{body["label"]}」共 {n} 帧')
        else:
            self.frames_lab.setText('立绘不存在：不知道有几个表情帧，不能修改')

    def _blend_default(self):
        return SWAP_BLEND_DEFAULT if self.typ == 'swap' else EXPR_BLEND_DEFAULT

    def _fill_bodies(self, target, keep):
        """换装可选的立绘：只有这个角色已登记的（不借用别的角色的，也不导入）；标出这一拍之前的立绘与没有原作图像的示意身体。"""
        bc = self._w['body']
        bc.clear()
        bodies = char_bodies(self.P, self.sc, target)
        before = body_before(self.P, self.sc, self.picks, self.b, target, self.T)
        for x in bodies:
            tags = (['这一拍之前'] if x['id'] == before else []) + ([] if x.get('ext') else ['本地 PNG'] if M.is_local(x) else ['示意，无原作图像'])
            bc.addItem(x['label'] + (f'（{"，".join(tags)}）' if tags else ''), x['id'])
            bc.setItemData(bc.count() - 1, f'{x["label"]} · {x["res"]} · 共 {x["exprs"]} 帧', Qt.ItemDataRole.ToolTipRole)
        if M.is_str(keep) and keep not in {x['id'] for x in bodies}:
            nb = self.P.body(keep)
            bc.addItem(f'{nb["label"] if nb else keep}（不属于这个角色）', keep)
        bc.setCurrentIndex(max(0, bc.findData(keep)))
        self.bodies_lab.setText(f'只列「{self.P.target_name(self.sc, target)}」在本工程已登记的 {len(bodies)} 套立绘'
                                '（不借用别的角色的，也不在这里导入新立绘）')

    def _fill_start(self, body_id, keep):
        """开始表情的选项按要换成的立绘的帧数：不指定（＝第 0 帧，不沿用换装前的表情号）＋ 第 0～n−1 帧；
        写明的帧号超出这套立绘的范围时照原样列出并标明（不自动改成第 0 帧，作者重新选或换立绘）。"""
        fc = self._w['expr']
        nb = self.P.body(body_id) if M.is_str(body_id) else None
        n = nb['exprs'] if nb else 0
        fc.clear()
        fc.addItem('不指定 · 第 0 帧（不沿用旧表情号）', '')
        for k in range(n):
            fc.addItem(f'第 {k} 帧', k)
        if M.is_num(keep) and not (M.is_int(keep) and 0 <= keep < n):
            fc.addItem(f'第 {M.fmt_val(keep)} 帧（超出「{nb["label"] if nb else "?"}」的范围）', keep)
        fc.setCurrentIndex(max(0, fc.findData('' if keep is None else keep)))
        self.frames_lab.setText(f'「{nb["label"]}」共 {n} 帧' if nb else '立绘不存在：不知道有几个表情帧')

    def _on_body(self):
        """作者换了立绘：开始表情的选项按新立绘重列，草稿里的开始表情原样保留（超出范围时标明，应用时说明原因、不写入）。"""
        fc = self._w['expr']
        cur = self.value('expr')
        bl = QSignalBlocker(fc)
        try:
            self._fill_start(self._w['body'].currentData(), cur)
        finally:
            bl.unblock()
        self._touch('body')

    # ---- 作者的操作
    def _touch(self, f):
        self._touched.add(f)
        if self.rejected:
            self.mark(None, emit=False)
        self._refresh()

    def _on_move_mode(self, mode):
        pos = self._move_start_pos(self.value('target'))
        x0, y0 = pos if pos else (640.0, 780.0)
        if mode == 'seg':
            if self._orig.get('segments') is None and 'segments' not in self._touched:
                y = None if self.keep_y.isChecked() else self._w['y'].value()
                bl = QSignalBlocker(self.seg_editor)
                try:
                    self.seg_editor.set_segments(MS.segments_from_abs(
                        x0, y0, self._w['x'].value(), y, self._w['dur'].value(), self.value('curve')))
                finally:
                    bl.unblock()
            self._touch('segments')
        else:
            if self._orig.get('segments') is not None:
                segs = self.seg_editor.segments_value()
                tdx, tdy = M.move_segments_total(segs)
                tot = M.move_segments_dur(segs)
                lo = 0 if zero_dur_ok(self.b, 'move') else DUR_RANGE[0]
                bl = [QSignalBlocker(self._w[f]) for f in ('x', 'y', 'dur')] + [QSignalBlocker(self.keep_y)]
                try:
                    if 'x' not in self._touched:
                        self._show_num(self._w['x'], M.clamp(js_round(x0 + tdx), *MOVE_X))
                    if 'y' not in self._touched:
                        self.keep_y.setChecked(abs(tdy) < 1e-6)
                        self._show_num(self._w['y'], y0 if abs(tdy) < 1e-6 else M.clamp(js_round(y0 + tdy), *MOVE_Y))
                    if 'dur' not in self._touched:
                        self._show_num(self._w['dur'], M.clamp(js_round(tot), lo, DUR_RANGE[1]))
                finally:
                    for b in bl:
                        b.unblock()
                if not any(btn.isChecked() for btn in self.curve_btns.values()):
                    self.curve_btns[3].setChecked(True)
                self._touched.update(('segments', 'x', 'y', 'dur', 'curve'))
            self._touch('segments')

    def _on_target(self):
        self._touch('target')
        if self.typ == 'move':
            self._update_move_start_hint(self._w['target'].currentData())
            self._refresh()
        if self.typ == 'swap':        # 同一角色的另一个实例：立绘列表相同，「这一拍之前」按新对象重标
            bc = self._w['body']
            cur = bc.currentData()
            bl = QSignalBlocker(bc)
            try:
                self._fill_bodies(self._w['target'].currentData(), cur)
            finally:
                bl.unblock()
            self._refresh()
        if self.typ == 'expr':
            fc = self._w['expr']
            cur = fc.currentData()
            bl = QSignalBlocker(fc)
            try:
                self._fill_frames(self._w['target'].currentData(), cur)
            finally:
                bl.unblock()
            self._refresh()

    def _on_curve(self, v):
        self._touch('curve')

    def _on_preset(self):
        """作者换了入场 / 退场方式（同现行 Studio）：选直接＝时长 0；换成别的而草稿里的时长是 0＝淡入淡出 700 / 滑动 900；
        已有正的时长保留。只改草稿，按「应用修改」才写入。"""
        pr, w = self.value('preset'), self._w['dur']
        bl = QSignalBlocker(w)
        try:
            if pr == 'cut':
                w.setValue(0)
            elif not (w.value() > 0):
                w.setValue(default_dur(self.typ, pr))
        finally:
            bl.unblock()
        self._touched.add('dur')
        self._touch('preset')

    def _on_mode(self, m):
        w = self._w['dur']
        if m == 'blend' and not (w.value() > 0):
            bl = QSignalBlocker(w)
            w.setValue(self._blend_default())
            bl.unblock()
        self._touch('dur')

    def _expr_default(self):
        self.mode_btns['blend'].setChecked(True)
        self._w['dur'].setValue(self._blend_default())
        self._touch('dur')

    def _cam_home(self):
        for f, v in CAM_HOME.items():
            self._w[f].setValue(v)
            self._touch(f)

    # ---- 草稿
    def value(self, f):
        if f in ('target', 'expr', 'preset', 'body', 'policy'):
            v = self._w[f].currentData()
            return None if f == 'expr' and self.typ == 'swap' and v == '' else v   # 换装：'' ＝不指定开始表情
        if f == 'y':
            return None if self.keep_y.isChecked() else self._w['y'].value()
        if f == 'curve':
            return next((v for v, btn in self.curve_btns.items() if btn.isChecked()), self._orig.get('curve'))
        if f == 'dur' and self.typ in ('expr', 'swap'):
            return 0 if self.mode_btns['cut'].isChecked() else self._w['dur'].value()
        if f == 'segments':
            return self.seg_editor.segments_value() if self._is_seg_mode() else None
        return self._w[f].value()

    def edits(self):
        """作者动过、且与工程里不同的字段。入退场换成不是滑动的方式后，节奏不再显示，也不算改动。"""
        if self.typ == 'move':
            out = {}
            if 'target' in self._touched:
                v = self.value('target')
                if not _same(v, self._orig.get('target')):
                    out['target'] = v
            if self._is_seg_mode():
                v = self.value('segments')
                if not _same(v, self._orig.get('segments')):
                    out['segments'] = v
                return out
            if self._orig.get('segments') is not None:
                out.update(segments=None, x=self.value('x'), y=self.value('y'),
                           dur=self.value('dur'), curve=self.value('curve'))
                return out
            for f in sorted(self._touched):
                if f in ('target', 'segments'):
                    continue
                v = self.value(f)
                if not _same(v, self._orig.get(f)):
                    out[f] = v
            return out
        out = {}
        for f in sorted(self._touched):
            if f == 'curve' and self.typ in ('enter', 'exit') and self.value('preset') not in SLIDES:
                continue
            v = self.value(f)
            if not _same(v, self._orig.get(f)):
                out[f] = v
        return out

    def modified(self):
        return bool(self.edits())

    def commit(self):
        """应用草稿。True＝没有修改或已被接受；False＝被拒绝（草稿与原因留在面板上）。"""
        ed = self.edits()
        if not ed:
            if self._touched:
                self.revert()
            return True
        self.rejected = ''
        self.committed.emit(ed)          # 接收方拒绝时调用 mark(原因, 字段)
        if self.rejected:
            return False
        self._touched.clear()
        self.mark(None)
        return True

    def mark(self, why, field='', emit=True):
        self.rejected = why or ''
        for f, w in self._w.items():
            bad = bool(why) and f == field
            if bool(w.property('bad')) != bad:
                w.setProperty('bad', bad)
                w.style().unpolish(w)
                w.style().polish(w)
        if emit:
            self._refresh()

    def _refresh(self, emit=True):
        ty = self.typ
        if ty == 'move':
            seg_on = self._is_seg_mode()
            self._w['y'].setEnabled(not self.keep_y.isChecked())
            for btn in self.move_mode_btns.values():
                btn.setText(('● ' if btn.isChecked() else '') + btn.property('label'))
            for w in self._move_abs_rows:
                w.setVisible(not seg_on)
            for w in self._move_seg_rows:
                w.setVisible(seg_on)
            for w in self._move_time_rows:
                w.setVisible(not seg_on)
        if ty in ('expr', 'swap'):
            blend = self.mode_btns['blend'].isChecked()
            self._w['dur'].setEnabled(blend)
            self.dflt_btn.setEnabled(blend and self._w['dur'].value() != self._blend_default())
            btns = self.mode_btns
        else:
            btns = self.curve_btns
        if ty == 'swap':          # KEEP / SOURCE 的一句说明按草稿里选的方针与立绘
            nb = self.P.body(self._w['body'].currentData()) if M.is_str(self._w['body'].currentData()) else None
            pol = self.value('policy')
            self.policy_lab.setText(SWAP_POLICY_NOTE[pol].format(h=M.fmt_val(nb['src']['height']) if nb else '?')
                                    if pol in SWAP_POLICY_NOTE else '')
        if ty in PRESENCE_TYPES:
            pr = self.value('preset') if ty != 'fade' else None
            cut = pr == 'cut'
            self._w['dur'].setEnabled(not cut)
            self.dur_hint.setText(f'{(M.ENTER_LABEL if ty == "enter" else M.EXIT_LABEL)["cut"]}：即时生效，不占用时长（0 ms）'
                                  if cut else f'{DUR_RANGE[0]}～{DUR_RANGE[1]} ms')
            for w in self.curve_row:
                w.setVisible(pr in SLIDES)
        for btn in btns.values():
            btn.setText(('● ' if btn.isChecked() else '') + btn.property('label'))
        if ty == 'tilt':          # 工程里保存的 R；改了角度时写明应用后保存为多少
            v, r = self._w['deg'].value(), self.a['p'].get('r')
            self.r_lab.setText(f'R {M.fmt_val(r)}' if 'deg' not in self.edits() else
                               f'应用后 R {tilt_r(v)}' if TILT_DEG[0] <= v <= TILT_DEG[1] else f'R {M.fmt_val(r)}（未改）')
        mod = self.modified()
        self.btn_apply.setEnabled(mod)
        self.btn_revert.setEnabled(mod or bool(self._touched))
        if self.rejected:
            self.status.setText(f'没有应用：{self.rejected}')
            self.status.setStyleSheet(f'color: {C["err_text"]};')
        elif mod:
            self.status.setText('有还没应用的修改：' + '、'.join(
                '开始表情' if ty == 'swap' and f == 'expr' else FIELD_LABEL.get(f, f) for f in self.edits()))
            self.status.setStyleSheet(f'color: {C["warn"]};')
        else:
            self.status.setText('与工程里的值一致')
            self.status.setStyleSheet(f'color: {C["text_dim"]};')
        if emit:
            self.stateChanged.emit()

    def _fill_notes(self):
        """提示只按工程里的值写（读入时一次；输入过程中不重算）。"""
        for box in (self.notes, self.time_notes):
            while box.count():
                it = box.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
        P, sc, a, b, ty, q = self.P, self.sc, self.a, self.b, self.typ, self.a['p']

        def note(text, role='dim', box=self.notes):
            box.addWidget(_wrap(text, role))
        is_seg_move = ty == 'move' and self._is_seg_mode()
        for f in ('x', 'y', 'cx', 'cy', 'zoom', 'sx', 'sy', 'z', 'dur'):
            if is_seg_move and f in ('x', 'y', 'dur'):
                continue
            v = self._orig.get(f)
            if f in self._w and M.is_num(v) and not (M.is_int(v) and -999999 <= v <= 999999):
                note(f'工程里的{FIELD_LABEL[f]}是 {M.fmt_val(v)}（这里显示为整数）；不改这一项就保持原值。', 'warn',
                     self.time_notes if f == 'dur' else self.notes)
        if ty == 'move':
            if is_seg_move:
                if a.get('originalMotion') is not None:
                    dx, dy = M.move_segments_total(self.seg_editor.segments_value())
                    if abs(dx) > .01 or abs(dy) > .01:
                        note('另存原作时，最后一段需回到起点。', 'warn')
            else:
                v = q.get('x')
                if M.is_num(v) and not (MOVE_X[0] <= v <= MOVE_X[1]):
                    note(f'现在的目标 X {M.fmt_val(v)} 不在 {MOVE_X[0]}～{MOVE_X[1]} 内，没有自动修改。', 'warn')
                v = q.get('y')
                if M.is_num(v) and not (MOVE_Y[0] <= v <= MOVE_Y[1]):
                    note(f'现在的目标底边 Y {M.fmt_val(v)} 不在 {MOVE_Y[0]}～{MOVE_Y[1]} 内，没有自动修改。', 'warn')
                note('保持当前高度：只改横向位置。切到「分段移动」可按多段相对位移编辑。')
        elif ty == 'camera':
            R = cam_zoom_range(P, sc, self.picks, b, self.caps, self.T)
            note(cam_zoom_note(R), 'warn' if R['mode'] == 'none' else 'dim')
            z = q.get('zoom')
            lo, hi = zoom_limits(R)
            if M.is_num(z) and not (lo <= z <= hi):
                note(f'现在的 {M.fmt_val(z)}% 超出当前可用范围，没有自动修改。', 'warn')
            if self.caps.get('state') == 'err':
                note(f'没有读到后端的取景约定：{self.caps.get("why", "")}', 'warn')
                again = CrystalButton('重新读取取景约定')
                again.clicked.connect(self.retryCaps)
                self.notes.addWidget(_row(again))
            why = cam_export_why(a, R, cxs_setup(b))
            if why:
                note(f'生成测试副本时：{why}（只作提示）', 'warn', self.time_notes)
            if M.intro_camera_from(a):
                note(f'持续镜头：从起点走到终点（{M.fmt_val(a.get("dur"))} ms，{M.INTRO_CAMERA_MIN_MS}～{M.INTRO_CAMERA_MAX_MS} ms），不占本拍时长；'
                     '在引言 / 转场 / 等待拍里跨页继续，遇到台词、选项、影片、ED、换背景或场景结束时停在终点。', box=self.time_notes)
            note('以本场 BG/CG 为基准取景。')
        elif ty in PRESENCE_TYPES:
            self._presence_notes(note)
        elif ty in GEOM_TYPES:
            self._geom_notes(note)
        elif ty == 'swap':
            self._swap_notes(note)
        else:
            sw = next((y for y in b['actions'] if y.get('type') == 'swap' and y.get('target') == a['target']), None)
            m = PB.swap_merge(b, sw) if sw is not None else None
            if m and m['clash']:
                note(f'同一拍的换装写明了开始表情 {M.fmt_val(sw["p"]["expr"])}，与这里的表情 {M.fmt_val(q.get("expr"))} 不同：'
                     '只能有一个目标表情。请改成一致，或把这个表情移到下一拍。', 'warn')
            elif m:
                note(f'与同一拍的换装合成为一次过渡：新立绘直接以这个表情出现'
                     f'{"，渐变 " + M.fmt_val(m["a"]["dur"]) + " ms（取较长时长）" if (m["a"].get("dur") or 0) > 0 else "，直接切换"}。')
            d = a.get('dur')
            if M.is_num(d) and d > 0 and not (EXPR_BLEND_MIN <= d <= EXPR_BLEND_MAX):
                note(f'保存的时长是 {M.fmt_val(d)} ms，不在 {EXPR_BLEND_MIN}～{EXPR_BLEND_MAX} ms 内。保持原值，改了才会写入。',
                     'warn', self.time_notes)
            note(f'默认 {EXPR_BLEND_DEFAULT}ms 渐变，直接切换为 0 ms。', box=self.time_notes)
        if ty in MOTION_TYPES and not M.intro_camera_from(a) and not is_seg_move:
            d = a.get('dur')
            lo = 0 if zero_dur_ok(b, ty) else DUR_RANGE[0]
            if M.is_num(d) and not (lo <= d <= DUR_RANGE[1]):
                note(f'现在的时长 {M.fmt_val(d)} ms 不在 {lo}～{DUR_RANGE[1]} ms 内，没有自动修改。', 'warn', self.time_notes)
        B = self.B
        if not is_seg_move:
            note(f'与节拍 {P.beat_label(sc, b["id"])} 的其他动作同时开始'
                 + ('；玩家提前点击时，会等本动作完成再进入下一节拍' if B is not None and B.click is not None else '') + '。',
                 box=self.time_notes)
        for p in beat_problems(P, sc, self.picks, b, self.caps, self.T):
            if p['action'] == a['id']:
                note('检查：' + p['msg'], 'warn')

    def _presence_notes(self, note):
        """入场 / 退场 / 透明度的提示：站位基准、与同拍换装的合成、已有的不一致值（只提示不改）、路线上后面与这个角色有关的问题。"""
        P, sc, a, b, ty, q = self.P, self.sc, self.a, self.b, self.typ, self.a['p']
        act = P.actor(sc, a['target'])
        if ty == 'enter' and act:
            base = P.base_of(act)
            note(f'入场位置＝站位基准（X {M.fmt_val(act["x"])}，底边 {M.fmt_val(base["bottomY"])}）。')
        sw = next((y for y in b['actions'] if y.get('type') == 'swap' and y.get('target') == a['target']), None)
        m = PB.swap_merge(b, sw) if sw is not None else None
        if m and m['l'] is a:
            note(f'与同拍换装合成为一次渐变，采用较长时长（{M.fmt_val(m["a"].get("dur"))} ms）'
                 + (f'，最终透明度 {M.fmt_val(q.get("alpha"))}' if ty == 'fade' else '') + '。')
        if ty == 'fade':
            v = q.get('alpha')
            if M.is_num(v) and not (M.is_int(v) and ALPHA_RANGE[0] <= v <= ALPHA_RANGE[1]):
                note(f'现在的不透明度 {M.fmt_val(v)} 不是 0～255 的整数，没有自动修改。', 'warn')
            note('0＝看不见，255＝不透明。')
        d, pr = a.get('dur'), q.get('preset')
        if pr == 'cut' and M.is_num(d) and d != 0:
            note(f'方式是「直接」，但保存的时长是 {M.fmt_val(d)} ms（没有自动修改）；重新选一次方式或改时长才会写入。', 'warn', self.time_notes)
        elif pr != 'cut' and M.is_num(d) and not (DUR_RANGE[0] <= d <= DUR_RANGE[1]):
            note(f'现在的时长 {M.fmt_val(d)} ms 不在 {DUR_RANGE[0]}～{DUR_RANGE[1]} ms 内，没有自动修改。', 'warn', self.time_notes)
        if ty in ('enter', 'exit') and pr not in SLIDES and M.num_eq(a.get('curve'), 2):
            note('保存的节奏是「慢起步」：这种方式不用节奏，值原样保留。', box=self.time_notes)
        if ty in ('enter', 'exit'):
            self._later_notes(note)

    def _later_notes(self, note):
        """路线上这一拍之后、与这个角色有关的检查问题（入场 / 退场 / 换装会影响后面各拍；只提示，不自动改）。"""
        P, sc, a = self.P, self.sc, self.a
        if self.B is None:
            return
        later = []
        for (_code, aid, bid), msg in route_problems(P, sc, self.picks, self.caps).items():
            B = self.T.by_id.get(bid)
            x = P.find_action(sc, aid)[0] if aid else None
            if B is not None and B.i > self.B.i and x is not None and x.get('target') == a['target']:
                later.append(msg)
        if later:
            note('路线上后面与这个角色有关的检查：' + '；'.join(brief_warn(later, 3)), 'warn')

    def _swap_notes(self, note):
        """换装的提示（同现行 Studio 的检查器）：与同拍表情 / 透明度 / 入退场的合成、KEEP / SOURCE 的结果、
        没有原作图像的立绘、已有的范围外时长（只提示不改）、路线上后面与这个角色有关的问题。"""
        P, a, b, q = self.P, self.a, self.b, self.a['p']
        m = PB.swap_merge(b, a)
        x, l, D = m['x'], m['l'], m['a'].get('dur') or 0
        if m['clash']:
            note(f'同一拍还有「表情 {M.fmt_val(x["p"].get("expr"))}」，与这里的开始表情 {M.fmt_val(q.get("expr"))} 不同。同拍的换装和表情'
                 '是一次过渡，只能有一个目标表情：请改成一致，或把表情移到下一拍。', 'warn')
        elif x is not None:
            note(f'与同一拍的「表情 {M.fmt_val(x["p"].get("expr"))}」合成为一次过渡：新立绘直接以表情 {M.fmt_val(x["p"].get("expr"))} 出现，'
                 + (f'渐变 {M.fmt_val(D)} ms（取较长时长）。' if D > 0 else '直接切换。'))
        else:
            note('新立绘从开始表情出现，不沿用换装前的表情号；之后的表情变化放到下一拍。')
        if l is not None:
            note(f'同一拍的「{M.TYPE_LABEL.get(l.get("type"), l.get("type"))}」与换装合成为一次渐变，采用较长时长（{M.fmt_val(D)} ms）'
                 + ('' if (a.get('dur') or 0) > 0 else '：换装本身是直接切换也一样按这个时长交叉淡化') + '。')
            st = fuse_state(self.caps, PB.swap_alpha_kind(l))
            note(f'后端约定：{FUSE_NOTE[st]}。', 'dim' if st == 'ok' else 'warn')
        nb = P.body(q.get('body')) if M.is_str(q.get('body')) else None
        if nb and nb.get('ext'):
            im = nb['ext'].get('image') or {}
            note(f'新立绘是原作立绘（画布 {M.fmt_val(im.get("width"))}×{M.fmt_val(im.get("height"))}）。两种方针都保留此刻的站位、景深、'
                 '角度与透明度，不按脸 / 头对齐。')
        elif M.is_local(nb):
            cv = nb['local']['canvas']
            note(f'新立绘是本地 PNG（画布 {cv["width"]}×{cv["height"]}）：KEEP 保留此刻的像素倍率与底边，SOURCE 用它的作者高度；'
                 '与原作立绘不按同一档案的原点处理。')
        elif nb:
            note('新立绘没有原作图像（示意 / 自制身体）：舞台只画参考框；SOURCE 用工坊记录的来源 / 推算尺寸，不代表已核对原生尺寸。', 'warn')
        A1 = self.S1['actors'].get(a['target']) if self.B is not None else None
        if A1 and P.body(A1['body']):
            note(f'这一拍结束时（按工程里的值）：「{P.body(A1["body"])["label"]}」· 表情 {M.fmt_val(A1["expr"])} · '
                 f'立绘高 {M.fmt_val(js_round(A1["h"]))} · 局部缩放 {M.fmt_val(js_round(A1["sx"]))}% × {M.fmt_val(js_round(A1["sy"]))}%。')
        d = a.get('dur')
        if M.is_num(d) and d > 0 and not (SWAP_BLEND_MIN <= d <= SWAP_BLEND_MAX):
            note(f'保存的时长是 {M.fmt_val(d)} ms，不在 {SWAP_BLEND_MIN}～{SWAP_BLEND_MAX} ms 内。保持原值，改了才会写入。', 'warn', self.time_notes)
        note(f'新加的换装默认 {SWAP_BLEND_DEFAULT}ms 渐变，直接切换为 0 ms。渐变时新旧两套立绘（身体＋表情）交叉淡化，'
             '中间两张重叠是正常的。', box=self.time_notes)
        if (a.get('dur') or 0) > 0:
            note('这一拍里这个角色的透明度、淡入淡出 / 滑入滑出入退场与换装合成为一次渐变（取较长时长）；直接入场 / 退场不能同拍。',
                 box=self.time_notes)
        self._later_notes(note)

    def _geom_notes(self, note):
        """缩放 / 景深 / 倾斜的提示：已有的范围外的值（只提示不改）、与同一拍这个角色其他动作的组合（后端声明了的照声明说，
        没有声明的写明以生成检查为准）、景深与镜头取景的关系。"""
        P, sc, a, b, ty, q = self.P, self.sc, self.a, self.b, self.typ, self.a['p']
        if ty == 'scale':
            for f, lab in (('sx', '横向'), ('sy', '纵向')):
                v = q.get(f)
                if M.is_num(v) and not (SCALE_RANGE[0] <= v <= SCALE_RANGE[1]):
                    note(f'现在的{lab} {M.fmt_val(v)}% 不在 {SCALE_RANGE[0]}～{SCALE_RANGE[1]}% 内，没有自动修改。', 'warn')
            note('演出缩放是临时效果，不改尺寸基准。')
            if M.is_num(q.get('sx')) and M.is_num(q.get('sy')) and q['sx'] != q['sy']:
                note('横竖比例不同：生成测试副本时，之后的换装、或 CG 退场后黑／白场里的直接设置能否使用，要看所选游戏（以生成检查为准）。')
        elif ty == 'depth':
            v = q.get('z')
            if M.is_num(v) and not (DEPTH_RANGE[0] <= v <= DEPTH_RANGE[1]):
                note(f'现在的目标 Z {M.fmt_val(v)} 不在 {DEPTH_RANGE[0]}～{DEPTH_RANGE[1]} 内，没有自动修改。', 'warn')
            if self.caps.get('cam'):
                note('景深也决定这一拍及之后镜头的可用倍率（取景约定按在场立绘的景深计算）；应用后会写明超出范围的镜头，不自动修改。')
        else:
            r = q.get('r')
            if M.is_num(r) and not M.is_int(r):
                note(f'工程里的 R 是 {M.fmt_val(r)}（显示为 {M.fmt_val(tilt_deg(r))}°）；不改角度就保持原值。', 'warn')
            if M.is_num(r) and not (TILT_DEG[0] <= tilt_deg(r) <= TILT_DEG[1]):
                note(f'现在的角度 {M.fmt_val(tilt_deg(r))}°（R {M.fmt_val(r)}）不在 {TILT_DEG[0]}～{TILT_DEG[1]}° 内，没有自动修改。', 'warn')
            note(f'按角度输入（工程里保存为 R，1° ＝ R {TILT_UNIT}）。')
        # 同一拍这个角色的其他移动 / 缩放 / 景深 / 倾斜
        mine = {y.get('type'): y for y in b['actions'] if M.is_obj(y) and y is not a and y.get('target') == a['target']
                and y.get('type') in ('move',) + GEOM_TYPES and y.get('type') != ty}
        AC = self.caps.get('actor')
        if ty in ('scale', 'depth') and 'move' in mine:
            mv = mine.pop('move')
            hit = next((p for p in beat_problems(P, sc, self.picks, b, self.caps, self.T)
                        if p['code'] == f'{ty}-move' and p['action'] == mv.get('id')), None)
            if hit:
                note('检查：' + hit['msg'], 'warn')
            elif AC and AC.get(f'simultaneous_{ty}_move') is True:
                note(f'同一拍还有这个角色的「移动」：后端声明{M.TYPE_LABEL[ty]}可以和移动同拍（能否输出以生成检查为准）。')
            else:
                note('同一拍还有这个角色的「移动」：都是 0 ms，在 CG 退场后的黑／白场里直接设好，不算同拍运动。')
        if mine:
            what = '、'.join(f'「{M.TYPE_LABEL[t]}」' for t in ('move',) + GEOM_TYPES if t in mine)
            note(f'同一拍这个角色还有{what}：现行 Studio 的场景检查不拦；本程序读到的后端约定没有说明这个组合能否'
                 '一起输出到游戏，以生成检查为准。')


FIELD_LABEL = {'target': '对象', 'x': '目标 X', 'y': '目标底边 Y', 'cx': '中心 X', 'cy': '中心 Y', 'zoom': '倍率',
               'expr': '表情帧', 'dur': '时长', 'curve': '节奏', 'preset': '方式', 'alpha': '不透明度',
               'sx': '横向缩放', 'sy': '纵向缩放', 'z': '目标 Z', 'deg': '角度', 'body': '换成', 'policy': '尺寸方针',
               'segments': '分段移动'}

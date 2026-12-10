# -*- coding: utf-8 -*-
"""舞台：选中节拍结束时的静止画面（QGraphicsView，二维近似）。

第三阶段：原作背景 / CG / 立绘（含表情）从本机只读后端读取实际图像（desktop_assets），按现行 Studio 的计算放置：
・背景 / CG：画布按 fit（contain / cover）放进 1280×720 舞台、以舞台中心对齐（gxBox）；CG 构图 cgx 以舞台中心为原点；
・立绘：完整画布（含透明边，不裁切）；框高＝显示高度×景深比例（基准景深＋200）/（当前景深＋200），宽＝高×画布宽高比；
  位置用 originAt（默认底边中点＝锚点；同一来源 KEEP 换装保留的原点按裁切偏移）；角度 / 局部缩放以锚点为中心；
・层次：背景 → 立绘（按景深）→ CG → 黑 / 白场遮盖 → 文字；透明度与遮盖按节拍结束时的值。
不播放演出：模糊、渐变、持续运动等效果不绘制（画面上写明）。现行 Studio 的内置示意素材与 Studio 自制身体没有图像，
仍画成布局参考框。图像读不到时画同尺寸的说明框，不用别的素材代替。
画幅优先用工程里角色的 nativeSize.target_viewport；没有时用现行 Studio 编辑空间 1280×720。
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QFontMetrics, QImage, QPainter, QPainterPath, QPen, QPixmap, QTextCharFormat, QTextCursor,
                           QTransform)
from PySide6.QtWidgets import (QGraphicsOpacityEffect, QFrame, QGraphicsItem, QGraphicsPathItem, QGraphicsPixmapItem, QGraphicsRectItem,
                               QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsTextItem, QGraphicsView, QHBoxLayout,
                               QWidget)

import desktop_model as M
from desktop_assets import plan_images, plan_specs
from desktop_theme import C, CrystalButton, PanelFrame, make_label, qc, ui_font

STAMP = '布局预览'           # 没有原作图像时（参考框）；只写在舞台标题栏一处
STAMP_IMG = '静态预览'
CX, CY = M.STAGE_W / 2, M.STAGE_H / 2


def _pen(color, width=1.0, alpha=None, style=Qt.PenStyle.SolidLine):
    p = QPen(qc(color, alpha), width)
    p.setCosmetic(True)
    p.setStyle(style)
    return p


def gx_box(d):
    """原作背景 / CG 在 1280×720 编辑空间里的框（同现行 Studio 的 gxBox：按 fit 缩放、以舞台中心对齐，不裁画布）。"""
    s = (max if d.get('fit') == 'cover' else min)(M.STAGE_W / d['width'], M.STAGE_H / d['height'])
    w, h = d['width'] * s, d['height'] * s
    return QRectF(CX - w / 2, CY - h / 2, w, h)


def cam_transform(cam):
    """镜头视角：translate(640,360) scale(z) translate(-cx,-cy)（同现行 Studio 的 #cam）。"""
    t = QTransform()
    t.translate(CX, CY)
    t.scale(cam['zoom'] / 100, cam['zoom'] / 100)
    t.translate(-cam['cx'], -cam['cy'])
    return t


def cgx_transform(cgx):
    """CG 构图：以舞台中心为原点的 translate(x,y) scale(s)。"""
    t = QTransform()
    t.translate(CX + cgx['x'], CY + cgx['y'])
    t.scale(cgx['s'] / 100, cgx['s'] / 100)
    t.translate(-CX, -CY)
    return t


def actor_order(sc, S):
    """Draw back to front. Original groups take precedence over projected depth."""
    groups = S.get('portraitGroups', {})
    order = {key: (-group, i) for i, (key, group) in enumerate(groups.items())}
    def rank(actor):
        key = actor['key']
        return order.get(key, (0, -S['actors'][key]['z']))
    return sorted(sc['actors'], key=rank)


def actor_geometry(P, a, A):
    """立绘框（锚点坐标系）：返回 (锚点 x, 锚点 y, QRectF 框, 景深比例)。框可以超出舞台；不按图像内容调整。"""
    base = P.base_of(a)
    body = P.body(A['body'])
    f = P.depth_f(base['depth'], A['z'])
    h = A['h'] * f
    w = h * P.body_ratio(body)
    g = P.origin_at(body, A.get('og'), w, h) if body else {'l': -w / 2, 't': -h}
    return A['x'], A['y'], QRectF(g['l'], g['t'], w, h), f


def actor_transform(A, aspect=1.0):
    """aspect＝世界层横纵缩放比（画幅 kx / ky）：原生位图按目标高度等比缩放，不随 4:3 / 16:10 画幅横向拉伸，
    所以立绘自身（不含锚点位置）在世界层里横向补偿 1 / aspect。"""
    t = QTransform()
    t.rotate(A['r'] / 20)
    t.scale(A['sx'] / 100, A['sy'] / 100)
    if abs(aspect - 1) > 1e-9:
        t = t * QTransform.fromScale(1 / aspect, 1)
    return t


def old_layer_rect(P, A, f):
    """换装渐变的旧层（锚点坐标系）：换装前的身体与框高，宽按旧身体的画布宽高比；共享原点时按旧身体的裁切偏移，
    旧层自己的局部缩放（kx / ky）以锚点为中心（同现行 Studio 的 swapOldLayer）。"""
    W = A['sw']
    ob = P.body(W['body'])
    oh = W['h'] * f
    ow = oh * P.body_ratio(ob)
    G = P.origin_at(ob, W.get('og'), ow, oh) if ob else {'l': -ow / 2, 't': -oh}
    return QRectF(G['l'] * W['kx'], G['t'] * W['ky'], ow * W['kx'], oh * W['ky'])


def compose_layers(layers, max_pixels=6_000_000):
    """几层图像按权重线性相加（预乘透明度的 Plus 合成）＝线性交叉淡化：两层相同的像素保持原样，
    不会出现两层都半透明、身体变淡的情况。layers＝[(QPixmap, 锚点坐标系里的 QRectF, 权重)]；返回 (QPixmap, 外接矩形)。"""
    union = QRectF(layers[0][1])
    for _, r, _w in layers[1:]:
        union = union.united(r)
    s = 1.0
    if union.width() * union.height() > max_pixels:
        s = math.sqrt(max_pixels / (union.width() * union.height()))
    size = (max(1, math.ceil(union.width() * s)), max(1, math.ceil(union.height() * s)))
    fmt = QImage.Format.Format_ARGB32_Premultiplied
    out = QImage(*size, fmt)
    out.fill(0)
    acc = QPainter(out)
    # Plus 与 setOpacity 一起用时 Qt 先相加（截到 255）再插值，不是线性和；所以每层先按权重画到透明底上（＝预乘值 × 权重），
    # 再用不透明度 1 的 Plus 相加：结果＝Σ 权重 × 层（权重和为 1，不会溢出）
    acc.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
    for pix, r, w in layers:
        tmp = QImage(*size, fmt)
        tmp.fill(0)
        p = QPainter(tmp)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.scale(s, s)
        p.translate(-union.left(), -union.top())
        p.setOpacity(max(0.0, min(1.0, w)))
        p.drawPixmap(r, pix, QRectF(pix.rect()))
        p.end()
        acc.drawImage(0, 0, tmp)
    acc.end()
    return QPixmap.fromImage(out), union


# Period includes the hidden strip where each sprite wraps around.
# (margin, vertical speed, (layer, horizontal speed, opacity, count))
_PARTICLE_LAYOUTS = {
    'snow300': ((72, 14), 400, ((0, 1500, .85, 100), (1, 1300, .55, 100))),
    'particle000': ((177, 12), -500, ((0, 1700, .39, 50), (1, 1500, .39, 200))),
}
_SNOW_RECT = QRectF(0, 0, 1280, 720)


def _build_snow_tiles(sprite, layers, period):
    """每层一张可无缝平铺的预合成图。贴图超出原式隐藏边距时平铺与原式不等价，返回 None 走直接绘制。"""
    size = sprite.deviceIndependentSize()
    pw, ph = period
    if size.width() > pw-1280 or size.height() > ph-720:
        return None
    tiles = []
    for layer, _vx, alpha, count in layers:
        img = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setOpacity(alpha)
        for i in range(count):
            bx = (i*577 + layer*403) % pw
            by = (i*331 + layer*127) % ph
            p.drawPixmap(bx, by, sprite)
            if bx + size.width() > pw:
                p.drawPixmap(bx - pw, by, sprite)
            if by + size.height() > ph:
                p.drawPixmap(bx, by - ph, sprite)
                if bx + size.width() > pw:
                    p.drawPixmap(bx - pw, by - ph, sprite)
        p.end()
        tiles.append(QPixmap.fromImage(img))
    return tuple(tiles)


class _AdditiveLight(QGraphicsPixmapItem):
    def paint(self, painter, option, widget=None):
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
        super().paint(painter, option, widget)
        painter.restore()


class _SnowItem(QGraphicsItem):
    """1280×720 逻辑坐标；外部用 transform 缩放到舞台尺寸。"""

    def __init__(self, parent, sprite, tiles, ms, layout):
        super().__init__(parent)
        self._sprite, self._tiles, self._ms = sprite, tiles, ms
        self._margin, self._fall, self._layers = layout
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)

    def boundingRect(self):
        return _SNOW_RECT

    def shape(self):                     # 不拦截下方立绘的命中与提示
        return QPainterPath()

    def paint(self, painter, option, widget=None):
        ms = self._ms
        mx, my = self._margin
        pw, ph = 1280 + mx, 720 + my
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        if self._tiles:
            oy = math.floor((self._fall*ms/1000) % ph)
            for (_layer, vx, _a, _count), tile in zip(self._layers, self._tiles):
                ox = math.floor((-vx*ms/1000) % pw)
                painter.drawTiledPixmap(_SNOW_RECT, tile,
                                        QPointF((mx - ox) % pw, (my - oy) % ph))
        else:                            # 贴图过大：原式逐粒直接绘制，无画布、无整图缩放
            base = painter.opacity()
            painter.setClipRect(_SNOW_RECT)
            sprite = self._sprite
            for layer, vx, alpha, count in self._layers:
                painter.setOpacity(base*alpha)
                for i in range(count):
                    x = (i*577 + layer*403 - vx*ms/1000) % pw - mx
                    y = (i*331 + layer*127 + self._fall*ms/1000) % ph - my
                    painter.drawPixmap(int(x), int(y), sprite)
        painter.restore()


class StageView(QGraphicsView):
    MARGIN = 28
    rendered = Signal()
    particle_text = None        # 第二十六阶段：主窗口给的 (粒子状态) → 一句标记（有当前预设名）；不绘制粒子
    movie_view = None           # 第三十三阶段：(影片引用) → 正在放的这一部的 {'state', 'frame', 'why', 'duration'} 或 None
    actions = None              # 第三十三阶段：() → 试演此刻可点的 [(键, 文字)]（跳过影片 / 跳过这一拍）
    blur_pair = None            # 第三十四阶段：(登记的背景) → 原作模糊配对 {'state', 'why', 'spec'}（desktop_background_blur）
    blur_retry = None           # 第三十四阶段：「重新读取图像」时让读取失败的配对重新读
    clicked = Signal()        # 点击舞台（试演中＝继续）
    spacePressed = Signal()   # 舞台有焦点时按空格
    actionClicked = Signal(str)   # 第三十三阶段：点了舞台上的选项（'choice:序号'）或「跳过」（'skip' / 'pass'）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        # 不显示滚动条：fitInView 不会因为滚动条出现 / 消失而反复改变视口大小（避免 resize 再入）
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setBackgroundBrush(QColor(C['stage_bg']))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self._frame = QRectF(0, 0, M.STAGE_W, M.STAGE_H)
        self._fitting = False
        self._last_size = None
        self.loader = None
        self.cam_view = False
        self._args = None        # 最近一次要显示的状态（重画只用它，不用旧回应里的任何东西）
        self._wanted = set()     # 这个画面需要的图像键
        self._pending = False
        self.generation = 0
        self.render_count = 0
        self.has_images = False
        self._overlay = None     # 试演画面：{'stamp', 'hint'}；None＝选中节拍的静止画面
        self._prefetch = set()   # 试演中预读的图像键（换画面时不丢弃）
        # 挡住试演下一帧的图像（键 → ImageSpec）：还没读到或读取失败。与正在显示的画面需要的 _wanted 分开保存，
        # 停在旧时刻重画旧画面时也不丢；只有「重新读取图像」会清掉这些失败并按保存的 spec 再请求
        self._blocking = {}
        self._hits = []          # 这一帧里可点的区域（场景坐标, 键）：试演的选项与「跳过」
        self._snow_cache = {}
        self._tints = {}
        self._snow_item = []
        self._beat_snap = None
        self._snap = None        # 第三十四阶段：连播溶解时留下的旧画面（按 S['xfade'] 淡出）
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.show_message('尚未打开工程', '文件 → 打开工程（Ctrl+O），或把工程 JSON 拖进窗口')

    # ---- 视口适配：明确使用 KeepAspectRatio（Qt 默认是 IgnoreAspectRatio）
    def _fit(self, force=False):
        if self._fitting:
            return
        size = (self.viewport().width(), self.viewport().height())
        if not force and size == self._last_size:
            return
        self._fitting = True
        try:
            self._last_size = size
            self.resetTransform()
            self.fitInView(self._frame, Qt.AspectRatioMode.KeepAspectRatio)
        finally:
            self._fitting = False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def showEvent(self, e):
        super().showEvent(e)
        self._fit(force=True)

    def _set_frame(self, rect):
        if self._frame == rect and self._scene.sceneRect() == rect:
            return
        self._frame = rect
        self._scene.setSceneRect(rect)
        self._fit(force=True)

    # ---- 图像读取与世代
    def set_loader(self, loader):
        self.loader = loader
        loader.changed.connect(self._on_asset)

    def _on_asset(self, key):
        """某张图读好 / 失败：当前画面或挡住下一帧的图像才重画（整幅重建；旧画面的图元早已清除，不会被改动）。
        重画只为更新画面与状态说明，不会让试演自己继续。"""
        if (key in self._wanted or key in self._blocking) and not self._pending:
            self._beat_snap = None
            self._pending = True
            QTimer.singleShot(0, self._rerender)

    def _rerender(self):
        self._pending = False
        if self._args:
            self._render(*self._args)

    def wanted(self):
        return set(self._wanted)

    def blocking(self):
        """挡住试演下一帧的图像键（不含正在显示的画面）。"""
        return set(self._blocking)

    def blocking_specs(self):
        return dict(self._blocking)

    def clear_blocking(self):
        """换场景、试演结束、拖到别的时刻：之前挡住下一帧的记录作废（读取结果仍留在缓存，不删失败记录）。"""
        self._blocking = {}

    def reload_failed(self):
        """明确的「重新读取图像」：只清掉当前画面与挡住下一帧的那几张图的失败记录，并按保存的 spec 再请求一次。
        不清整个缓存、不自动重试；读好后由用户再按播放，从停下的位置继续。"""
        if not self.loader or not self._args:
            return 0
        n = self.loader.retry(self._wanted | set(self._blocking))
        if callable(self.blur_retry):
            n += self.blur_retry()                # 读取失败的背景模糊配对：下次需要时重新读
        self._request(self._args)
        for spec in self._blocking.values():
            self._prefetch.add(spec.key)
            self.loader.request(spec)
        self._rerender()
        return n

    def set_cam_view(self, on):
        self.cam_view = bool(on)
        self._rerender()

    def blur_changed(self):
        """一份背景模糊配对读好 / 失败：重画当前画面（不会让试演自己继续）。"""
        if self._args and not self._pending:
            self._pending = True
            QTimer.singleShot(0, self._rerender)

    def _blur_of(self, P, S):
        """此刻背景模糊需要的原作配对 {'state', 'why', 'spec'}；没有模糊＝None。只在用到时向配对读取器要（它自己缓存）。"""
        if not S.get('blur') or not S.get('bg'):
            return None
        a = P.asset(S['bg'])
        if a is None:
            return {'state': 'none', 'why': '背景参照断开'}
        if a['builtin']:
            return {'state': 'none', 'why': '内置示意背景没有原作模糊图'}
        if not callable(self.blur_pair):
            return {'state': 'off', 'why': '没有模糊图读取'}
        return self.blur_pair(a['ext'])

    def take_snapshot(self):
        """连播溶解：把此刻舞台（旧场景的最后一帧）画成一张图，新场景画好后按 S['xfade'] 淡出。"""
        self._snap = self._stage_picture()

    def _stage_picture(self):
        r = getattr(self, '_stage_rect', None)
        if r is None:
            return None
        pm = QPixmap(max(1, int(r.width())), max(1, int(r.height())))
        pm.fill(QColor('#000000'))
        p = QPainter(pm)
        self._scene.render(p, QRectF(0, 0, pm.width(), pm.height()), r)
        p.end()
        return pm

    def _request(self, args):
        P, sc, S = args[0], args[1], args[2]
        specs = plan_specs(plan_images(P, sc, S))
        if 'dissolveFrom' in S:
            specs.extend(plan_specs(plan_images(P, sc, S['dissolveFrom'])))
        v = self._blur_of(P, S)
        if v is not None and v['state'] == 'ok' and v.get('spec') is not None:
            specs.append(v['spec'])                 # 模糊图走同一个读取器与缓存
        self._wanted = {s.key for s in specs}
        if self.loader:
            self.loader.keep_only(self._wanted | self._prefetch | set(self._blocking))
            for s in specs:
                self.loader.request(s)

    # ---- 试演（第四阶段）
    def images_status(self, P, sc, S):
        """时刻 S（试演的下一帧）需要的原作图像是否都读好：('ok' | 'wait' | 'err', 原因)。
        没读的先请求（异步，不等待）；还没读到 / 失败的 spec 记在 _blocking（与正在显示的画面分开），供状态说明与手动重读使用。"""
        if 'dissolveFrom' in S:
            state, reason = self.images_status(P, sc, S['dissolveFrom'])
            if state != 'ok':
                return state, reason
        plan = plan_images(P, sc, S)
        entries = [plan.get(k) for k in ('bg', 'cg', 'bg_prev', 'cg_prev', 'ed')]
        for k in ('actors', 'actors_from', 'actors_old', 'overlays'):
            entries += list(plan.get(k, {}).values())
        blocking, first_err, checking = {}, '', False
        # 背景模糊：配对读取中＝等候；读取失败＝停下（可重新读取）；没有配对 / 后端不支持＝不挡（舞台写明只显示清晰背景）
        v = self._blur_of(P, S)
        if v is not None and v['state'] == 'checking':
            checking = True
        elif v is not None and v['state'] == 'error':
            first_err = f'背景模糊：{v["why"]}'
        elif v is not None and v['state'] == 'ok':
            entries.append({'spec': v['spec'], 'why': '', 'builtin': False})
        for e in entries:
            if not e or e['builtin']:
                continue
            if e['spec'] is None:
                self._blocking = blocking
                return 'err', e['why']
            if not self.loader:
                return 'err', '没有图像读取器'
            spec = e['spec']
            st, why = self.loader.state(spec.key)
            if st == 'ok':
                continue
            blocking[spec.key] = spec
            if st == 'err':
                first_err = first_err or f'{spec.label}：{why}'
            else:
                self._prefetch.add(spec.key)
                self.loader.request(spec)
        self._blocking = blocking
        if first_err:
            return 'err', first_err
        return ('wait', '') if blocking or checking else ('ok', '')

    def request_prefetch(self, P, sc, states):
        """小范围预读（当前拍与下一拍结束时的画面）：只发请求，不等待。"""
        if not self.loader:
            return
        self._prefetch.clear()
        for S in states:
            for s in plan_specs(plan_images(P, sc, S)):
                self._prefetch.add(s.key)
                self.loader.request(s)

    def show_frame(self, P, sc, S, vp, overlay):
        """试演画面（任意时刻的中间状态）。overlay＝{'stamp': 文字, 'hint': 等待提示}。"""
        self.generation += 1
        self._overlay = dict(overlay)
        self._args = (P, sc, S, vp, ())
        self._request(self._args)
        self._render(*self._args)

    def end_frames(self):
        """离开试演（换选择 / 换场景 / 编辑 / 关闭）：不再保留预读键、挡住下一帧的记录与试演叠加。"""
        self._overlay = None
        self._beat_snap = None
        self._prefetch = set()
        self._blocking = {}

    def detach(self):
        """窗口关闭：之后到达的图像回应不再重画这个画面。"""
        self.end_frames()
        self._args, self._wanted = None, set()
        if self.loader:
            self.loader.keep_only(())

    def mousePressEvent(self, e):
        self.setFocus()
        pt = self.mapToScene(e.position().toPoint())
        key = next((k for r, k in self._hits if r.contains(pt)), None)
        if key is not None:
            self.actionClicked.emit(key)
            return
        self.clicked.emit()
        super().mousePressEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Space and not e.isAutoRepeat():
            self.spacePressed.emit()
            return
        super().keyPressEvent(e)

    # ---- 内容
    def _text(self, text, x, y, px, color, bold=False, parent=None, z=50):
        t = QGraphicsSimpleTextItem(text, parent)
        t.setFont(ui_font(px, bold=bold))
        t.setBrush(qc(color))
        t.setPos(x, y)
        t.setZValue(z)
        if parent is None:
            self._scene.addItem(t)
        return t

    def _wrap(self, text, rect, px, color, align_center=False, z=60):
        t = QGraphicsTextItem()
        t.setDefaultTextColor(qc(color))
        t.setFont(ui_font(px))
        t.setTextWidth(rect.width())
        t.setPlainText(text)
        if align_center:
            opt = t.document().defaultTextOption()
            opt.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            t.document().setDefaultTextOption(opt)
        t.setPos(rect.topLeft())
        t.setZValue(z)
        self._scene.addItem(t)
        return t

    def _label_box(self, text, x, y, px, color, back=(8, 16, 20, 200), z=55, bold=False):
        t = self._text(text, x + px * .4, y + px * .2, px, color, bold=bold, z=z + 1)
        br = t.boundingRect()
        bg = self._scene.addRect(QRectF(x, y, br.width() + px * .8, br.height() + px * .4), QPen(Qt.PenStyle.NoPen),
                                 QColor(*back))
        bg.setZValue(z)
        return t

    def show_message(self, title, sub=''):
        self.generation += 1
        self.end_frames()
        self._args, self._wanted, self.has_images = None, set(), False
        if self.loader:
            self.loader.keep_only(())
        self._snow_item = []
        self._scene.clear()
        W, H = M.STAGE_W, M.STAGE_H
        self._scene.addRect(QRectF(0, 0, W, H), _pen(C['btn_line'], 1, .35, Qt.PenStyle.DashLine), QColor('#101a1e'))
        t = self._text(title, 0, 0, 30, C['text_hi'])
        t.setPos((W - t.boundingRect().width()) / 2, H / 2 - 40)
        if sub:
            s = self._text(sub, 0, 0, 20, C['text_mut'])
            s.setPos((W - s.boundingRect().width()) / 2, H / 2 + 6)
        self._set_frame(QRectF(-self.MARGIN, -self.MARGIN, W + 2 * self.MARGIN, H + 2 * self.MARGIN))
        self.rendered.emit()

    def show_state(self, P, sc, S, vp, beat=None, focus_keys=()):
        """S＝Project.stage_state(...) 的结果；vp＝Project.viewport(sc)。每次调用都是新的一代：之前的读取结果只进缓存。"""
        self.generation += 1
        self.end_frames()
        self._args = (P, sc, S, vp, tuple(focus_keys))
        self._request(self._args)
        self._render(*self._args)

    def _image_state(self, entry):
        """('ok', pixmap) / ('wait', '') / ('err', 原因) / ('ref', '')（示意素材，没有图像）"""
        if entry is None or entry['builtin']:
            return 'ref', ''
        if entry['spec'] is None:
            return 'err', entry['why']
        if not self.loader:
            return 'err', '没有图像读取器'
        st, v = self.loader.state(entry['spec'].key)
        return ('wait', '') if st == 'none' else (st, v)

    def _placeholder(self, parent, rect, title, sub, err):
        box = QGraphicsRectItem(rect, parent)
        box.setPen(_pen(C['err'] if err else '#d7dbe2', 1.5, .85, Qt.PenStyle.DashLine))
        box.setBrush(QColor(20, 22, 26, 165))
        k = max(.6, min(2.2, rect.width() / 420))
        t = QGraphicsSimpleTextItem(title, box)
        t.setFont(ui_font(int(20 * k), bold=True))
        t.setBrush(qc('#f2b0b0' if err else '#d7dbe2'))
        s = QGraphicsSimpleTextItem(sub, box)
        s.setFont(ui_font(int(15 * k)))
        s.setBrush(qc('#c9ccd3'))
        tw = max(t.boundingRect().width(), 1)
        sw = max(s.boundingRect().width(), 1)
        cx, cy = rect.center().x(), max(rect.top() + 30, min(rect.center().y(), CY))
        t.setPos(cx - tw / 2, cy - t.boundingRect().height())
        s.setPos(cx - sw / 2, cy + 4)
        box.setToolTip(f'{title}\n{sub}')
        return box

    def _draw_actor_fx(self, world, P, sc, S, plan, z):
        fx = S.get('actorFx')
        if not fx:
            return
        key, q = fx['target'], fx['p']
        actor, A = P.actor(sc, key), S['actors'].get(key)
        if not actor or not A or not A['vis']:
            return
        body = P.body(A['body'])
        if not body or not body.get('ext'):
            return
        image = body['ext']['image']
        x, y, rect, _ = actor_geometry(P, actor, A)
        ratio = rect.height() / image['height']
        ms = fx.get('ms', 300)
        mix = 1 - abs(ms % 600 - 300) / 300
        layer = QGraphicsRectItem(QRectF(), world)
        layer.setZValue(z)
        layer.setPos(x, y)
        layer.setTransform(actor_transform(A, self._aspect))
        for i,name in enumerate(q['images']):
            st, pix = self._image_state(plan['overlays'].get(name))
            if st != 'ok':
                continue
            meta = P.data['originalHcb']['images'][name]
            dx = meta['offset_x'] - image['offset_x']
            dy = meta['offset_y'] - image['offset_y']
            if q['preset'] in M.FLASH_TIMING:
                step = ms / M.FLASH_TIMING[q['preset']][0]
                if not q['loop']:
                    step = min(step, 5)
                phase = (step - i) % 4
                alpha = min(1, phase, max(0, 3-phase)) if step >= i else 0
                dx += q.get('offsetX', 0)
                dy += q.get('offsetY', -15)
            elif q['preset'] == 6:
                alpha = mix if i == 0 else 1 - mix
            else:
                alpha = M.clamp(min(ms, 650 - ms) / 300, 0, 1)
                shift = max(0, 1 - ms / 300)
                dx += 240 * shift
                dy += 180 * shift
            item = QGraphicsPixmapItem(pix, layer)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            item.setPos(rect.left() + dx * ratio, rect.top() + dy * ratio)
            item.setScale(ratio)
            item.setOpacity(fx.get('opacity', 1) * alpha * A['alpha'] / 255)

    def _snow_preview(self, stage, plan, ms, width, height, name, layer=None, index=0):
        st, sprite = self._image_state(plan['overlays'][name])
        if st != 'ok' or sprite.isNull():
            return
        if layer is None:
            layout = _PARTICLE_LAYOUTS[name]
        else:
            layout = ((sprite.width(), sprite.height()), layer['vy'],
                      ((index, -layer['vx'], layer['alpha']/255, layer['count']),))
        item = _SnowItem(stage, sprite, self._snow_tiles(sprite, layout), ms, layout)
        item.setTransform(QTransform.fromScale(width/1280, height/720))
        item.setZValue(35)
        self._snow_item.append(item)

    def _snow_tiles(self, sprite, layout):
        # cacheKey 在贴图被替换或改写时变化；同时持有 sprite，避免 key 被复用
        key = (sprite.cacheKey(), layout)
        if key not in self._snow_cache:
            (mx, my), _, layers = layout
            tiles = _build_snow_tiles(sprite, layers, (1280 + mx, 720 + my))
            if len(self._snow_cache) >= 2:
                self._snow_cache.pop(next(iter(self._snow_cache)))
            self._snow_cache[key] = (sprite, tiles)
        return self._snow_cache[key][1]

    def advance_snow(self, ms):
        if self._overlay is not None:
            for item in self._snow_item:
                item._ms = ms
                item.update()

    def _draw_reaction(self, stage, S, plan, width, height):
        effects = S.get('stageFx', {})
        if 'shake' in effects:
            effect = effects['shake']
            step = effect.get('stepMs', 20)
            cycle, t = divmod(effect['ms'], 4*step)
            if cycle < effect.get('cycles', 5):
                amplitude = (32, 64, 96, 164)[effect.get('intensity', 0)]
                if effect.get('decay', True):
                    for _ in range(int(cycle)):
                        amplitude = amplitude * 3 // 4
                phase = 1 - abs((t % (2*step)) - step) / step
                sx, sy = ((1, 0), (0, 1), (1, 1), (-1, 1))[effect.get('axis', 1)]
                delta = (1 if t < 2*step else -1) * phase * amplitude
                stage.moveBy(sx * delta * width / 800, sy * delta * height / 600)
        if 'speed' in effects:
            effect = effects['speed']
            index = int(effect['ms'] // 100) % 3
            scale, alpha = 1.2, 1
        elif 'impact' in effects:
            effect = effects['impact']
            ms = effect['ms']
            index = sum(ms >= t for t in (60, 110, 150, 180, 200, 220, 230))
            scale, alpha = .75 * (1 + ms / 300), min(1, ms / 300)
            if ms >= 240:
                flash = QGraphicsRectItem(QRectF(0, 0, width, height), stage)
                flash.setBrush(QColor('#fff'))
                flash.setPen(QPen(Qt.PenStyle.NoPen))
                flash.setOpacity(min(1, (ms - 240) / 50))
                flash.setZValue(38)
        else:
            return
        st, pix = self._image_state(plan['overlays'][effect['images'][index]])
        if st == 'ok':
            frame = QGraphicsPixmapItem(pix, stage)
            frame.setZValue(37)
            frame.setOpacity(alpha)
            frame.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            frame.setPos(width / 2, height / 2)
            frame.setOffset(-pix.width() / 2, -pix.height() / 2)
            frame.setTransform(QTransform.fromScale(scale * width / pix.width(), scale * height / pix.height()))

    def _draw_eyecatch(self, stage, P, effect, plan, width, height):
        images = effect['images']
        sizes = P.data['originalHcb']['images']
        layered = len(images) == 4
        base = sizes[images[1] if layered else images[0]]
        sx, sy = width / base['width'], height / base['height']
        ms = effect.get('ms', 0)
        title_ms = max(0, ms - effect['inMs'])
        fade = min(1, title_ms / effect['titleMs'])
        opacity = min(1, ms / effect['inMs'], (effect['duration'] - ms) / effect['outMs'])
        for index, name in enumerate(images):
            state, pix = self._image_state(plan['overlays'][name])
            if state != 'ok':
                continue
            meta = sizes[name]
            layer = QGraphicsPixmapItem(pix, stage)
            layer.setZValue(86 + index * .1)
            layer.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            layer.setOffset(meta['offset_x'] - base['width'] / 2, meta['offset_y'] - base['height'] / 2)
            scale, dx, dy, alpha = 1, 0, 0, opacity
            if index == 0 and layered:
                layer.setOffset(-meta['width'] / 2, -meta['height'] / 2)
                remaining = (1 - min(1, ms / effect['bgMs'])) ** 2
                scale = effect['bgTo'] + (effect['bgFrom'] - effect['bgTo']) * remaining
                dx = effect.get('panTo', 0) * (1 - remaining) + effect.get('panFrom', 0) * remaining
            elif index >= (2 if layered else len(images) - 1):
                alpha *= fade
                dy = effect['lineRise' if index == 3 else 'rise'] * (1 - fade) ** 2
            elif index and effect.get('zoomMs'):
                scale += (effect['zoomFrom'] - 1) * (1 - min(1, ms / effect['zoomMs'])) ** 2
            layer.setOpacity(alpha)
            layer.setPos(width / 2 + dx * sx, height / 2 + dy * sy)
            layer.setTransform(QTransform.fromScale(sx * scale, sy * scale))

    @staticmethod
    def _layer_pose(layer, elapsed, ratio, pose=None):
        if pose is None:
            pose = dict(alpha=layer['alpha'], x=0, y=0, scale=1000)

        def sample(segments, t, out=pose):
            for seg in segments:
                key, at, ms, start, end = seg[:5]
                if t < at:
                    continue
                a = out[key] if start is None else start
                f = min(1, (t-at) / ms)
                if key != 'alpha':
                    # Optional sixth element: native motion type 2 eases in; 3 (and the
                    # old five-element default) eases out, as desktop_playback.ease.
                    f = f*f if seg[5:] == [2] else 1 - (1-f)**2
                out[key] = a + (end-a)*f

        def cycle(clock, out=pose, tail=None):
            # Loop pose at ``clock``; with ``tail``, only the motions begun by then,
            # sampled ``tail`` ms later (a stopped thread's motions run to their end).
            period = layer['period']
            if clock >= period:
                sample(layer['loop'], period, out)
            s = clock % period
            if tail is None:
                sample(layer['loop'], s, out)
            else:
                sample([seg for seg in layer['loop'] if seg[1] <= s], s + tail, out)

        sample(layer['intro'], elapsed / ratio)
        if layer['loop']:
            clock = elapsed - layer['delay'] * ratio
            end = layer.get('loopEnd')
            if end is not None and elapsed > end * ratio:
                # ThreadExit: the loop stops where it was; kept axes finish the motion
                # they are in, the others hold (a motion of the same kind replaces them).
                stop = (end - layer['delay']) * ratio
                if stop >= 0:
                    base = dict(pose)
                    cycle(stop)
                    for key in layer.get('loopKeep') or ():
                        ran = dict(base)
                        cycle(stop, ran, clock - stop)
                        pose[key] = ran[key]
            elif clock >= 0:
                cycle(clock)
        return pose

    def _draw_illustration(self, stage, P, clip, plan, width, height):
        sizes = P.data['originalHcb']['images']
        previous = clip.get('previous')
        for base, fx in ((34, previous), (35, clip)):
            if not fx:
                continue
            first = sizes[fx.get('scaleBasis') or fx['images'][0]]
            if 'stageScale' in fx:
                sx = width * fx['stageScale'] / M.STAGE_W
                sy = height * fx['stageScale'] / M.STAGE_H
            elif first['offset_x'] == first['offset_y'] == 0:
                sx, sy = width / first['width'], height / first['height']
            else:
                sx, sy = width / M.STAGE_W, height / M.STAGE_H
            intro = fx['introMs']
            ratio = fx.get('duration', intro) / intro if intro else 1
            clock = fx.get('freezeMs', fx.get('ms', 0))
            elapsed = clock if 'duration' in fx else intro + clock
            if fx is previous:
                elapsed += clip.get('ms', 0)
            for i, layer in enumerate(fx['layers']):
                pose = self._layer_pose(layer, elapsed, ratio or 1)
                if fx is previous:
                    for motion in clip.get('outgoing', ()):
                        if motion['plane'] == layer.get('plane'):
                            self._layer_pose(motion, clip['ms'], clip['duration'] / max(1, clip['introMs']), pose)
                for motion in fx.get('exit', ()):
                    if motion['plane'] == layer.get('plane'):
                        self._layer_pose(motion, fx['exitAt'], fx['exitRatio'], pose)
                if pose['alpha'] <= 0:
                    continue
                name = layer['name']
                st, pix = self._image_state(plan['overlays'][name])
                if st != 'ok':
                    continue
                meta = sizes[name]
                item = (_AdditiveLight if layer['additive'] else QGraphicsPixmapItem)(pix, stage)
                item.setZValue(base + i * .01)
                item.setOpacity(fx.get('opacity', 1) * pose['alpha'] / 255)
                item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
                scale = pose['scale'] / 1000 * fx.get('exitScale', 1)
                px, py = layer.get('pivot') or fx.get('pivot', (0, 0))
                item.setPos((px + (meta['offset_x'] - px)*scale + pose['x'])*sx,
                            (py + (meta['offset_y'] - py)*scale + pose['y'])*sy)
                item.setTransform(QTransform.fromScale(sx * scale, sy * scale))

    def _draw_halo(self, stage, S, plan, width, height):
        for key in ('halo', 'screenLight', 'vignette', 'lightPlane'):
            light = S.get('stageFx', {}).get(key)
            if not light:
                continue
            st, pix = self._image_state(plan['overlays'][light['images'][0]])
            if st != 'ok':
                continue
            half = light.get('halfMs', 3000 if 'pulse' in light else 2000)
            amplitude = light.get('zoom', 1100) / 1000 - 1
            phase = light.get('ms', 0) % (2 * half)
            scale = 1 + amplitude * min(phase, 2 * half - phase) / half if light.get('pulse', key == 'halo') else 1
            item = _AdditiveLight if light.get('additive') else QGraphicsPixmapItem
            glow = item(pix, stage)
            glow.setZValue(36 if key == 'halo' else 37)
            opacity = light.get('alpha', 255) / 255 * light.get('opacity', 1)
            # Native alpha motion does not hold the dialogue or extend a beat.
            if light.get('fadeMs') and 'ms' in light:
                opacity *= min(1, max(0, light['ms'] / light['fadeMs']))
            glow.setOpacity(opacity)
            glow.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            glow.setPos(width / 2, height / 2)
            glow.setOffset(-pix.width() / 2, -pix.height() / 2)
            glow.setTransform(QTransform.fromScale(scale * width / pix.width(), scale * height / pix.height()))

    def _draw_stars(self, background, P, fx, plan):
        # Thread 10. Layer 240 waits on both one-second ramps. Layer 241
        # moves in parallel over two seconds, changing direction every other ramp.
        ms = fx.get('ms', 0)
        phase = ms % 2000
        initial = 255 if ms < 1000 else 200
        a = initial + (64 - initial) * phase / 1000 if phase < 1000 else 64 + 136 * (phase - 1000) / 1000
        phase = ms % 4000
        initial = 255 if ms < 2000 else 64
        b = initial + (225 - initial) * phase / 2000 if phase < 2000 else 225 - 161 * (phase - 2000) / 2000
        for name, alpha in zip(fx['images'], (a, b)):
            st, pix = self._image_state(plan['overlays'][name])
            if st == 'ok':
                meta = P.data['originalHcb']['images'][name]
                stars = QGraphicsPixmapItem(pix, background)
                stars.setPos(meta['offset_x'], meta['offset_y'])
                stars.setOpacity(alpha / 255)
                stars.setTransformationMode(Qt.TransformationMode.SmoothTransformation)

    @staticmethod
    def _dissolve(layer, pix, progress, width, height, *, outgoing=False):
        ramp = pix.toImage().convertToFormat(QImage.Format.Format_Alpha8)
        ramp.reinterpretAsFormat(QImage.Format.Format_Indexed8)
        alpha = (int(M.clamp((progress * 287 - i) * 8, 0, 255)) for i in range(256))
        ramp.setColorTable([((255-a) if outgoing else a) << 24 for a in alpha])
        brush = QBrush(ramp)
        brush.setTransform(QTransform.fromScale(width / ramp.width(), height / ramp.height()))
        effect = QGraphicsOpacityEffect()
        effect.setOpacity(1)
        effect.setOpacityMask(brush)
        layer.setGraphicsEffect(effect)

    def _place_graphic(self, item, P, S, aid, kind):
        d = P.asset(aid)['ext']
        pix = item.pixmap()
        plane = S.get('bgPlane' if aid == S['bg'] else 'bgPrevPlane')
        origin = P.data.get('originalHcb', {}).get('sourceId')
        if (kind == 'bg' and d['source'] == origin
                and (origin == 'sakura' or (origin == 'hoshi' and plane))):
            # Older imports only stored the asset. Use the regular BG wrapper defaults.
            if not plane:
                plane = dict(x=0, y=50, z=2000, rotation=0, scale=2050, pivotX=800, pivotY=500)
            cam = S['cam'] if self.cam_view else dict(cx=CX, cy=CY, zoom=100)
            # HD bitmaps use a 1920x1080 canvas and a 1900 plane with a -200 camera.
            # Undo the parent zoom here so the camera is applied only once.
            zoom = cam['zoom'] / 100
            depth, baseline, canvas = (1900, 2100, 1.5) if origin == 'hoshi' else (2000, 2000, 1)
            distance = max(1, plane['z'] - depth + baseline / zoom)
            ratio = baseline / (distance * zoom)
            scale = plane['scale'] / (distance * zoom * canvas)
            t = QTransform()
            t.translate(cam['cx'] - (cam['cx'] - CX) * ratio + plane['x'] * scale,
                        cam['cy'] - (cam['cy'] - CY) * ratio + plane['y'] * scale)
            t.scale(scale, scale)
            t.rotate(plane['rotation'] / 20)
            t.translate(-plane['pivotX'], -plane['pivotY'])
            item.setTransform(t)
        else:
            box = gx_box(d)
            item.setPos(box.topLeft())
            item.setTransform(QTransform.fromScale(box.width() / pix.width(), box.height() / pix.height()))

    def _graphic_layer(self, world, P, aid, entry, kind, S, z, opacity=1.0, mask=None, plan=None):
        """背景 / CG 一层：原作图像（或同尺寸的说明框）；内置示意素材画参考框。返回是否画出了实际图像。
        opacity：切换中的新层按进度（同现行 Studio 的 bgMix / cgMix），旧层在下面保持不透明。"""
        name = '背景' if kind == 'bg' else 'CG'
        layer = QGraphicsRectItem(QRectF(), world)
        layer.setPen(QPen(Qt.PenStyle.NoPen))
        layer.setZValue(z)
        layer.setOpacity(max(0.0, min(1.0, opacity)))
        if mask:
            st, pix = self._image_state(mask)
            name, progress = S['maskPreview']
            if st == 'ok' and name != 'diss00':
                self._dissolve(layer, pix, progress, M.STAGE_W, M.STAGE_H)
            else:
                layer.setOpacity(progress)
        if kind == 'cg' and S['cgx'] != {'x': 0, 'y': 0, 's': 100}:
            layer.setTransform(cgx_transform(S['cgx']))
        a = P.asset(aid)
        st, v = self._image_state(entry)
        if st == 'ref' or a is None:
            ref = QGraphicsRectItem(QRectF(0, 0, M.STAGE_W, M.STAGE_H), layer)
            ref.setBrush(qc('#1d3a44' if kind == 'bg' else '#2b2346', .55))
            ref.setPen(_pen('#7eabb8' if kind == 'bg' else C['transition'], 1.2, .9, Qt.PenStyle.DashLine))
            text = (f'{name}  {a["res"]} {a["name"]}（现行 Studio 内置示意图，桌面版不绘制）' if a
                    else f'{name}  「{aid}」（参照断开）')
            lab = QGraphicsSimpleTextItem(text, ref)
            lab.setFont(ui_font(17))
            lab.setBrush(qc(C['accent'] if kind == 'bg' else C['transition']))
            lab.setPos(16, 46 if kind == 'bg' else 76)
            return False
        d = a['ext']
        back = QGraphicsRectItem(QRectF(-160, -90, 1600, 900), layer)   # 同现行 Studio：图层底是黑色
        back.setBrush(QColor('#000000'))
        back.setPen(QPen(Qt.PenStyle.NoPen))
        tip = (f'原作{name} {d["resource"]}（{d["archive"]}{" · 帧 " + str(d["frame"]) if d.get("frame") else ""}）\n'
               f'画布 {d["width"]}×{d["height"]} · {M.GX_FIT.get(d.get("fit"), d.get("fit"))} · 二维构图预览')
        if st == 'ok':
            item = QGraphicsPixmapItem(v, layer)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            self._place_graphic(item, P, S, aid, kind)
            item.setToolTip(tip)
            if plan and d['resource'] == 'BG063_020' and S.get('stageFx', {}).get('stars'):
                self._draw_stars(item, P, S['stageFx']['stars'], plan)
            return True
        box = gx_box(d)
        if st == 'wait':
            self._placeholder(layer, box, f'读取原作{name}…', d['resource'], False)
        else:
            self._placeholder(layer, box, f'原作{name}未显示', f'{d["resource"]} · {v} · 不用别的素材代替', True)
        return False

    def _render(self, P, sc, S, vp, focus_keys, *, picture_only=False):
        if not picture_only:
            self.render_count += 1
            if 'dissolveFrom' in S:
                key = (id(sc), S['bi'], self.cam_view, vp['w'], vp['h'])
                if not self._beat_snap or self._beat_snap[0] != key:
                    self._render(P, sc, S['dissolveFrom'], vp, (), picture_only=True)
                    self._beat_snap = (key, self._stage_picture())
            else:
                self._beat_snap = None
        self._snow_item = []
        self._scene.clear()
        self._hits = []
        W, H = vp['w'], vp['h']
        kx, ky = W / M.STAGE_W, H / M.STAGE_H
        self._aspect = kx / ky
        k = min(kx, ky)
        fpx = lambda n: max(10, int(n * k))  # noqa: E731
        self._set_frame(QRectF(-self.MARGIN * k, -self.MARGIN * k, W + 2 * self.MARGIN * k, H + 2 * self.MARGIN * k))
        plan = plan_images(P, sc, S)
        cam = S['cam']
        self._stage_rect = QRectF(0, 0, W, H)

        stage = QGraphicsRectItem(QRectF(0, 0, W, H))
        stage.setPen(QPen(Qt.PenStyle.NoPen))
        stage.setBrush(QColor(S.get('fill') or '#0e171b'))
        stage.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape, True)
        stage.setZValue(0)
        self._scene.addItem(stage)
        border = self._scene.addRect(QRectF(0, 0, W, H), _pen(C['btn_line'], 1.2, .7))
        border.setZValue(90)
        # 世界层：编辑空间 1280×720 的坐标；镜头视角时整体套上镜头变换（背景、立绘、CG 都在里面）
        world = QGraphicsRectItem(QRectF(), stage)
        world.setPen(QPen(Qt.PenStyle.NoPen))
        wt = QTransform.fromScale(kx, ky)
        if self.cam_view:
            wt = cam_transform(cam) * wt
        world.setTransform(wt)
        world.setZValue(1)

        drawn = 0
        playing = self._overlay is not None
        # 背景：切换渐变中旧背景在下层保持不透明，新背景按进度淡入；之前没有背景时从黑底淡入（同现行 Studio）
        bg_mix = S.get('bgMix', 1)
        mask = S.get('maskPreview')
        if mask and 'dissolveFrom' in S:
            mask = None  # Full-scene transition is drawn on the outgoing snapshot below.
        if plan.get('bg_prev'):
            drawn += self._graphic_layer(world, P, S['bgPrev'], plan['bg_prev'], 'bg', S, .5)
        if S['bg']:
            drawn += self._graphic_layer(world, P, S['bg'], plan['bg'], 'bg', S, 1,
                                         bg_mix if S.get('bgPrev') != S['bg'] and bg_mix < 1 else 1,
                                         plan['overlays'].get(mask[0]) if mask else None, plan)
        if not S['bg'] and not S['cg'] and not playing and not P.data.get('originalHcb'):
            t = self._text('此刻没有背景', 0, 0, fpx(22), C['text_dim'], z=4)
            t.setPos((W - t.boundingRect().width()) / 2, H * .36)
        blur_note = self._blur_layer(world, P, S) if S.get('blur') else ''

        # 立绘：远的先画（同现行 Studio 的 zIndex＝5000−景深）
        planes = {}
        depths = {}
        if self.cam_view:
            for actor in sc['actors']:
                depth = actor.get('originalDepth')
                if M.is_num(depth) and depth > 0:
                    key = actor['key']
                    factor = P.depth_f(P.base_of(actor)['depth'], S['actors'][key]['z'])
                    depths[key] = depth / factor
        for depth in sorted(set(depths.values()), reverse=True):
            # Sprite size already includes RS. Camera translation uses 1000 / distance
            # on every plane, with Studio camera centers normalized to depth 2000.
            z = 2000 - 200000 / cam['zoom']
            actor_cam = dict(cx=CX+(cam['cx']-CX)*2000/depth, cy=CY+(cam['cy']-CY)*2000/depth,
                             zoom=100*depth/max(1, depth-z))
            actor_world = QGraphicsRectItem(QRectF(), stage)
            actor_world.setPen(QPen(Qt.PenStyle.NoPen))
            planes[depth] = actor_world
            actor_world.setZValue(2)
            actor_world.setTransform(cam_transform(actor_cam) * QTransform.fromScale(kx, ky))
        order = actor_order(sc, S)
        for i, a in enumerate(order):
            plane = planes.get(depths.get(a['key']), world)
            drawn += self._actor(plane, P, sc, S, a, plan, i, focus_keys, fpx)
            if S.get('actorFx') and S['actorFx']['target'] == a['key']:
                self._draw_actor_fx(plane, P, sc, S, plan, 10 + i + .5)

        if plan.get('cg_prev'):
            drawn += self._graphic_layer(world, P, S['cgPrev'], plan['cg_prev'], 'cg', S, 29.5)
        if S['cg']:
            cg_mix = 1 if S.get('cgPrev') and S.get('cgPrev') == S['cg'] else S.get('cgMix', 1)
            drawn += self._graphic_layer(world, P, S['cg'], plan['cg'], 'cg', S, 30, cg_mix)

        illustration = S.get('stageFx', {}).get('illustration')
        if illustration:
            self._draw_illustration(stage, P, illustration, plan, W, H)
        self._draw_halo(stage, S, plan, W, H)
        card = S.get('stageFx', {}).get('eyecatch')
        if card:
            self._draw_eyecatch(stage, P, card, plan, W, H)
        self._draw_reaction(stage, S, plan, W, H)
        notes = []
        if blur_note:
            notes.append(blur_note)
        if S['sway'] and not playing:
            notes.append('持续运动：静止画面显示开始前的基准位置（播放时演示）')
        pt = S.get('particle')
        sprite = M.SAKURA_PARTICLES.get(pt.get('preset')) if pt else None
        layers = M.particle_layers(P, pt.get('preset')) if pt else ()
        if layers:
            for index, layer in enumerate(layers):
                self._snow_preview(stage, plan, pt.get('ms', 0), W, H, layer['name'], layer, index)
            notes.append('粒子 · 原作贴图，轨迹近似')
        elif sprite and sprite in plan.get('overlays', {}):
            self._snow_preview(stage, plan, pt.get('ms', 0), W, H, sprite)
            notes.append(('暴雪' if sprite == 'snow300' else '车外光迹') + ' · 原作贴图，轨迹近似')
        elif pt:
            notes.append(self.particle_text(pt) if callable(self.particle_text) else f'粒子 · 预设 {pt.get("preset")}（不绘制粒子）')
        for n in S.get('notes') or ():          # 试演中的点头 / CG 转场说明（换算依据、未能模拟、原作遮罩不模拟）
            if n not in notes:
                notes.append(n)

        # 参考线（只在编辑视角的静止画面）
        if not self.cam_view and not playing:
            for i in (1, 2):
                for line in ((W * i / 3, 0, W * i / 3, H), (0, H * i / 3, W, H * i / 3)):
                    it = QGraphicsPathItem(stage)
                    path = QPainterPath(QPointF(line[0], line[1]))
                    path.lineTo(line[2], line[3])
                    it.setPath(path)
                    it.setPen(_pen('#9fd3de', 1, .1, Qt.PenStyle.DashLine))
                    it.setZValue(50)

        # 镜头：编辑视角＝镜头框（框外压暗）；镜头视角＝已套用，只写倍率
        moved = abs(cam['zoom'] - 100) > .1 or abs(cam['cx'] - CX) > .5 or abs(cam['cy'] - CY) > .5
        if moved and not self.cam_view:
            z = cam['zoom'] / 100
            cw, chh = M.STAGE_W / z * kx, M.STAGE_H / z * ky
            cr = QRectF(cam['cx'] * kx - cw / 2, cam['cy'] * ky - chh / 2, cw, chh)
            outside = QPainterPath()
            outside.addRect(QRectF(0, 0, W, H))
            inner = QPainterPath()
            inner.addRect(cr)
            dim = QGraphicsPathItem(outside.subtracted(inner), stage)
            dim.setBrush(QColor(0, 0, 0, 90))
            dim.setPen(QPen(Qt.PenStyle.NoPen))
            dim.setZValue(80)
            fr = QGraphicsRectItem(cr, stage)
            fr.setPen(_pen(C['warn'], 1.5, .95, Qt.PenStyle.DashLine))
            fr.setZValue(81)
            ctext = f'镜头 {cam["zoom"]:g}% · 中心 ({cam["cx"]:g}, {cam["cy"]:g})'
            cwid = QFontMetrics(ui_font(fpx(15))).horizontalAdvance(ctext) + fpx(15) * .8
            self._label_box(ctext, max(4, min(cr.right(), W) - cwid - 6), max(4, cr.top() + 4), fpx(15), C['warn'], z=82)
        elif self.cam_view:
            notes.append(f'镜头视角 {cam["zoom"]:g}% · 中心 ({cam["cx"]:g}, {cam["cy"]:g})')

        # 黑 / 白场遮盖：按节拍结束时的不透明度（遮住时画面就是黑 / 白）
        cov = S['cover']
        if cov['a'] > 0:
            o = QGraphicsRectItem(QRectF(0, 0, W, H), stage)
            c = QColor(cov['color'])
            c.setAlphaF(max(0.0, min(1.0, cov['a'])))
            o.setBrush(c)
            o.setPen(QPen(Qt.PenStyle.NoPen))
            o.setZValue(85)
            if cov['a'] >= .5:
                tone = {'#fff': '白', '#000': '黑', '#c80000': '红', '#002060': '蓝'}.get(cov['color'], '彩色')
                notes.append(f'{tone}场遮盖中')

        if picture_only:
            return
        if self._beat_snap:
            previous = QGraphicsPixmapItem(self._beat_snap[1])
            wipe = S.get('maskPreview')
            st, pix = self._image_state(plan['overlays'][wipe[0]]) if wipe and wipe[0] != 'diss00' else ('', None)
            if st == 'ok':
                self._dissolve(previous, pix, wipe[1], W, H, outgoing=True)
            else:
                previous.setOpacity(S['dissolveOpacity'])
            previous.setZValue(1)
            self._scene.addItem(previous)
        T = S.get('text')
        if T:
            self._text_layer(P, T, W, H, k, fpx, plan, frameless='framelessText' in S.get('stageFx', {}))
        xf = S.get('xfade')                     # 连播溶解：旧场景的画面按进度淡出（画在新场景上面）
        if xf and self._snap is not None:
            it = QGraphicsPixmapItem(self._snap)
            it.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            it.setTransform(QTransform.fromScale(W / self._snap.width(), H / self._snap.height()))
            it.setOpacity(max(0.0, min(1.0, xf)))
            it.setZValue(89)
            self._scene.addItem(it)
        elif not xf:
            self._snap = None
        if playing and callable(self.actions):
            self._buttons(self.actions(), W, H, k, fpx)

        self.has_images = drawn > 0 or bool(S.get('fill')) or any(
            self._image_state(plan['overlays'][name])[0] == 'ok'
            for fx in S.get('stageFx', {}).values() for name in fx['images'])
        # 「布局预览 / 静态预览 / 无声试演」只写在舞台标题栏（StagePanel.stamp）；画面里只写现在的状态
        if notes:
            self._label_box(' · '.join(notes), 14 * k, 10 * k, fpx(14), C['text'], back=(8, 16, 20, 200), z=95)
        hint = self._overlay.get('hint') if playing else ''
        if hint:
            hw = QFontMetrics(ui_font(fpx(18), bold=True)).horizontalAdvance(hint) + fpx(18) * .8
            self._label_box(hint, (W - hw) / 2, H * .6, fpx(18), '#ffffff', back=(10, 40, 50, 225), z=96, bold=True)
        self.rendered.emit()

    def _blur_layer(self, world, P, S):
        """背景模糊（同现行 Studio 的 blurLayer）：原作配对的模糊图放进与当前背景相同的画布框，不透明度＝强度 / 100，
        叠在清晰背景上（立绘、CG 不受影响）。读到之前 / 读不到 / 没有配对时只画清晰背景，返回一句说明（不用滤镜代替）。"""
        n = round(S['blur'])
        v = self._blur_of(P, S)
        if v is None:
            return ''
        if v['state'] != 'ok':
            return f'背景模糊 {n}：{v["why"]}' + ('' if v['state'] == 'checking' else '（只显示清晰背景）')
        st, pm = self.loader.state(v['spec'].key) if self.loader else ('err', '没有图像读取器')
        if st != 'ok':
            return f'背景模糊 {n}：' + ('正在读取原作模糊图…' if st in ('wait', 'none') else f'原作模糊图读不到（{pm}）')
        layer = QGraphicsRectItem(QRectF(), world)
        layer.setPen(QPen(Qt.PenStyle.NoPen))
        layer.setZValue(1.5)
        layer.setOpacity(max(0.0, min(1.0, S['blur'] / 100)))
        item = QGraphicsPixmapItem(pm, layer)
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._place_graphic(item, P, S, S['bg'], 'bg')
        item.setToolTip(f'原作模糊背景 {v["spec"].label} · 强度 {n}')
        return ''

    def _tinted(self, pix, rgb):
        if not rgb or rgb == (100, 100, 100):
            return pix
        key = (pix.cacheKey(), rgb)
        if key not in self._tints:
            from PIL import Image
            im = pix.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            src = Image.frombuffer('RGBA', (im.width(), im.height()), im.constBits(), 'raw',
                                   'RGBA', im.bytesPerLine(), 1)
            lut = [v * c // 100 if c <= 100 else min(255, v+c-100) for c in rgb for v in range(256)]
            data = src.point(lut + list(range(256))).tobytes()
            result = QPixmap.fromImage(QImage(data, im.width(), im.height(), QImage.Format.Format_RGBA8888))
            if len(self._tints) >= 6:
                self._tints.pop(next(iter(self._tints)))
            self._tints[key] = result
        return self._tints[key]

    def _actor(self, world, P, sc, S, a, plan, i, focus_keys, fpx):
        A = S['actors'][a['key']]
        entry = plan['actors'].get(a['key'])
        ghost = not A['vis'] and a['key'] in focus_keys
        if not A['vis'] and not ghost:
            return 0
        body = P.body(A['body'])
        ax, ay, rect, f = actor_geometry(P, a, A)
        color = (P.char(a['char']) or {}).get('color', '#aaaaaa')
        cont = QGraphicsRectItem(QRectF(), world)
        cont.setPen(QPen(Qt.PenStyle.NoPen))
        cont.setPos(ax, ay)
        cont.setTransform(actor_transform(A, getattr(self, '_aspect', 1.0)))
        cont.setZValue(10 + i)
        facts = [f'{P.actor_name(a)} · {body["label"] if body else A["body"]}（{body["res"] if body else ""}）',
                 f'锚点 x {A["x"]:.0f} · 底边 {A["y"]:.0f} · 显示高 {A["h"]:.0f} · 景深 {A["z"]:.0f} · 表情 #{A["expr"]}']
        if A['alpha'] < 255:
            facts.append(f'透明度 {A["alpha"]:.0f} / 255')
        if A['sx'] != 100 or A['sy'] != 100 or A['r']:
            facts.append(f'局部缩放 {A["sx"]:g}%×{A["sy"]:g}% · 倾斜 {A["r"] / 20:g}°')
        if A.get('og'):
            facts.append('同一来源 KEEP 换装：按保留的原点放置')
        if a['key'] in S['sway']:
            facts.append('持续运动中：静止预览显示基准位置')
        tip = '\n'.join(facts)
        st, v = self._image_state(entry) if not ghost else ('ghost', '')
        drawn = 0
        if st == 'ghost':
            g = QGraphicsRectItem(rect, cont)
            g.setPen(_pen(color, 1.2, .55, Qt.PenStyle.DashLine))
            g.setToolTip(tip + '\n（节拍结束时不在场）')
        elif st == 'ok':
            layers = None
            v = self._tinted(v, A.get('tint'))
            sw, xf = A.get('sw'), A.get('xf')
            if sw:
                # 换装渐变：旧身体＋旧表情（换装前的框）× (1−p) ＋ 新身体（目标表情）× p，线性相加；整体透明度＝A.alpha
                so, ov = self._image_state(plan['actors_old'].get(a['key']))
                if so == 'ok':
                    layers = [(self._tinted(ov, sw.get('tint')), old_layer_rect(P, A, f), 1 - sw['p']), (v, rect, sw['p'])]
                    tip += f'\n换装渐变中 {sw["p"] * 100:.0f}%'
            elif xf and xf.get('body') == A['body']:
                # 表情渐变：同一身体的旧表情 × (1−p) ＋ 新表情 × p（相同的像素保持原样，身体不会变淡）
                sf, fv = self._image_state(plan['actors_from'].get(a['key']))
                if sf == 'ok':
                    layers = [(self._tinted(fv, A.get('tint')), rect, 1 - xf['p']), (v, rect, xf['p'])]
                    tip += f'\n表情 #{xf["from"]} → #{A["expr"]} 渐变中 {xf["p"] * 100:.0f}%'
            if layers:
                pix, r0 = compose_layers(layers)
            else:
                pix, r0 = v, rect
            item = QGraphicsPixmapItem(pix, cont)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            item.setPos(r0.topLeft())
            item.setTransform(QTransform.fromScale(r0.width() / pix.width(), r0.height() / pix.height()))
            item.setToolTip(tip)
            cont.setOpacity(max(0.0, min(1.0, A['alpha'] / 255)))
            drawn = 1
        elif st in ('wait', 'err'):
            lp = M.is_local(body)
            fr = M.local_frame(body, A['expr']) if lp else None
            what = (f'{body["label"]} · 表情 #{A["expr"]}「{fr["name"] if fr else "不存在"}」' if lp else
                    f'{body["ext"]["body"] if body and body.get("ext") else A["body"]} · 表情 #{A["expr"]}')
            kind = '本地立绘' if lp else '原作立绘'
            self._placeholder(cont, rect, f'读取{kind}…' if st == 'wait' else f'{kind}未显示',
                              what + ('' if st == 'wait' else f' · {v}'), st == 'err').setToolTip(tip)
        else:
            # Studio 自制 / 示意身体：没有图像，画布局参考框（同第一阶段）
            g = QGraphicsRectItem(rect, cont)
            g.setPen(_pen(color, 2, .95))
            g.setBrush(qc(color, .16))
            hatch = QGraphicsRectItem(rect, g)
            hatch.setPen(QPen(Qt.PenStyle.NoPen))
            hb = QBrush(qc(color, .28), Qt.BrushStyle.BDiagPattern)
            hb.setTransform(QTransform.fromScale(3, 3))
            hatch.setBrush(hb)
            g.setToolTip(tip + '\n（示意身体：没有原作图像）')
            cont.setOpacity(max(.35, min(1.0, A['alpha'] / 255)))
        # 说明只在选中时显示（框角、锚点、名字）；其余信息在 tooltip。试演画面不叠加说明
        focused = a['key'] in focus_keys
        if self._overlay is None and (focused or st == 'ref'):
            br = cont.mapToScene(rect).boundingRect().intersected(self._stage_rect)
            if focused and br.isValid():
                self._corners(br.adjusted(-3, -3, 3, 3))
            anchor = world.mapToScene(QPointF(ax, ay))
            mark = QPainterPath(QPointF(-8, 0))
            mark.lineTo(8, 0)
            mark.moveTo(0, -8)
            mark.lineTo(0, 8)
            mk = self._scene.addPath(mark, _pen('#ffffff', 1.4, .9))
            mk.setPos(anchor)
            mk.setZValue(88)
            top = max(br.top() if br.isValid() else 0, 6)
            self._label_box(P.actor_name(a) + ('（不在场）' if ghost else ''), max(4, br.left() if br.isValid() else 4),
                            top + 4, fpx(16), '#ffffff', back=(8, 16, 20, 170), z=89, bold=True)
        return drawn

    def _corners(self, r):
        path = QPainterPath()
        s = min(16.0, r.width() / 3, r.height() / 3)
        for (x, y, dx, dy) in ((r.left(), r.top(), 1, 1), (r.right(), r.top(), -1, 1),
                               (r.left(), r.bottom(), 1, -1), (r.right(), r.bottom(), -1, -1)):
            path.moveTo(x + dx * s, y)
            path.lineTo(x, y)
            path.lineTo(x, y + dy * s)
        it = self._scene.addPath(path, _pen('#ffffff', 2))
        it.setZValue(88)

    def _clip(self, W, H, z):
        """舞台范围的裁切层（滚动的 ED 图片、影片画面不画到舞台外）。"""
        c = QGraphicsRectItem(QRectF(0, 0, W, H))
        c.setPen(QPen(Qt.PenStyle.NoPen))
        c.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape, True)
        c.setZValue(z)
        self._scene.addItem(c)
        return c

    def _card(self, W, H, k, fpx, lines, err=False):
        r = QRectF(W * .22, H * .3, W * .56, H * .3)
        it = self._scene.addRect(r, _pen(C['err'] if err else C['transition'], 1.4, .9, Qt.PenStyle.DashLine), QColor(16, 12, 26, 225))
        it.setZValue(71)
        for i, s in enumerate(lines):
            t = self._text(s, 0, 0, fpx(22 if i == 0 else 16), '#ffffff' if i == 0 else C['text_mut'], bold=i == 0, z=72)
            w = t.boundingRect().width()
            if w > r.width() - 16 * k:
                t.setText(QFontMetrics(t.font()).elidedText(s, Qt.TextElideMode.ElideMiddle, int(r.width() - 16 * k)))
                w = t.boundingRect().width()
            t.setPos(r.left() + (r.width() - w) / 2, r.top() + 22 * k + i * 36 * k)

    def _buttons(self, acts, W, H, k, fpx):
        """试演此刻可点的「跳过影片 / 跳过这一拍」：舞台右下角的小按钮。"""
        x = W - 16 * k
        for key, label in reversed(acts or []):
            t = self._text(label, 0, 0, fpx(17), '#ffffff', bold=True, z=98)
            br = t.boundingRect()
            r = QRectF(x - br.width() - 28 * k, H - br.height() - 30 * k, br.width() + 28 * k, br.height() + 14 * k)
            bg = self._scene.addRect(r, _pen('#ffffff', 1.2, .85), QColor(10, 40, 50, 230))
            bg.setZValue(97)
            t.setPos(r.left() + 14 * k, r.top() + 7 * k)
            self._hits.append((r, key))
            x = r.left() - 10 * k

    def _text_layer(self, P, T, W, H, k, fpx, plan=None, *, frameless=False):
        kind = T['kind']
        playing = self._overlay is not None
        if playing and kind == 'intro':
            self._intro(T, W, H, k)
            return
        if kind == 'movie' and playing:
            self._movie(T, W, H, k, fpx)
            return
        if kind == 'ed':
            self._ed(P, T, W, H, k, fpx, (plan or {}).get('ed'), playing)
            return
        box = QRectF(W * .06, H * .7, W * .88, H * .25)
        if kind in ('line', 'choice'):
            if not frameless:
                r = self._scene.addRect(box, _pen(C['btn_line'], 1, .6), QColor(8, 18, 22, 205))
                r.setZValue(70)
            speaker = P.line_speaker(T) if kind == 'line' else '旁白'
            col = P.speaker_color(T['speaker']) if kind == 'line' else '#8b919c'
            self._text(speaker, box.left() + 22 * k, box.top() + 12 * k, fpx(22), col, bold=True, z=72)
            body = T['text'] if kind == 'line' else T['prompt']
            if 'shown' in T:   # 试演：按打字速度显示到当前字数
                body = body[:max(0, T['shown'])]
            area = QRectF(box.left() + 20 * k, box.top() + 44 * k, box.width() - 40 * k, box.height())
            if frameless:
                self._wrap(body, area.translated(k, k), fpx(23), '#071015', z=71)
            self._wrap(body, area, fpx(23), '#f4fdff', z=72)
            if self._overlay is None and not frameless:
                self._text('台词框位置示意', box.right() - 150 * k, box.bottom() - 26 * k, fpx(13), C['text_dim'], z=72)
        if kind == 'choice':
            n = len(T['options'])
            bw, bh = W * .44, 46 * k
            y0 = H * .36 - (n * (bh + 12 * k)) / 2
            live = bool(T.get('live'))
            for i, lab in enumerate(T['options']):
                rr = QRectF((W - bw) / 2, y0 + i * (bh + 12 * k), bw, bh)
                it = self._scene.addRect(rr, _pen('#ffffff' if i == T['pick'] or live else C['btn_line'], 1.4, .9),
                                         QColor(10, 40, 50, 235) if live else QColor(10, 30, 38, 215))
                it.setZValue(74)
                t = self._text(f'{i + 1}. {lab}', 0, 0, fpx(21), '#ffffff', z=75)
                t.setPos(rr.left() + 18 * k, rr.top() + (bh - t.boundingRect().height()) / 2)
                if live:                         # 试演停在菜单：点一项＝玩家的选择（只改试演路线）
                    self._hits.append((rr, f'choice:{i}'))
            head = ('选一项继续' if live else '选项菜单' if playing or T['pick'] < 0
                    else f'选项菜单 · 时间轴展开的是第 {T["pick"] + 1} 项')
            self._text(head, (W - bw) / 2, y0 - 32 * k, fpx(15), '#ffffff' if live else C['text_mut'], bold=live, z=75)
        elif kind == 'intro':
            cover = self._scene.addRect(QRectF(0, 0, W, H), QPen(Qt.PenStyle.NoPen), QColor(0, 0, 0, 150))
            cover.setZValue(70)
            size = max(14, int(T['size'] * k))
            self._wrap(T['text'], QRectF(W * .1, H * .38, W * .8, H * .5), size, T['color'],
                       align_center=T['align'] == 'center', z=72)
            self._text('文字引言（静止画面；按播放试演淡入 / 停留 / 淡出）', W * .1, H * .3, fpx(15), C['text_mut'], z=72)
        elif kind == 'movie':
            m = T.get('movie')
            self._card(W, H, k, fpx, ['OP 影片', m['resource'] if m else '还没选影片', '按「播放」在舞台上放映' if m else ''])
        elif kind == 'transition':
            self._label_box(f'转场 · {M.TRANS_LABEL.get(T["method"], T["method"])} {M.fmt_val(T["dur"])} ms',
                            14 * k, H - 50 * k, fpx(16), C['transition'], z=72)

    def _intro(self, T, W, H, k):
        """试演中的文字引言：按淡入 / 停留 / 淡出的不透明度，按工程的对齐、颜色、字号画在舞台上（同现行 Studio，不加遮盖）。"""
        a = M.clamp(T.get('a', 1.0), 0.0, 1.0)
        if a <= 0 or not T['text']:
            return
        clip = self._clip(W, H, 71)
        rect = QRectF(96 * k, 48 * k, W - 192 * k, H - 96 * k)
        for shadow in (True, False):
            t = QGraphicsTextItem()
            # Register the text with the scene before parenting it to the clip.
            self._scene.addItem(t)
            t.setParentItem(clip)
            t.setDefaultTextColor(QColor(0, 0, 0, 140) if shadow else qc(T['color']))
            t.setFont(ui_font(max(10, int(T['size'] * k))))
            t.setTextWidth(rect.width())
            t.setPlainText(T['text'])
            pend = len(T.get('pending') or '')
            if pend:                          # 逐字：还没显示的字照样排版但不画（版面不跳）
                cur = QTextCursor(t.document())
                cur.setPosition(max(0, len(T['text']) - pend))
                cur.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
                fmt = QTextCharFormat()
                fmt.setForeground(QColor(0, 0, 0, 0))
                cur.mergeCharFormat(fmt)
            opt = t.document().defaultTextOption()
            opt.setAlignment(Qt.AlignmentFlag.AlignLeft if T['align'] == 'left' else Qt.AlignmentFlag.AlignHCenter)
            t.document().setDefaultTextOption(opt)
            h = min(t.boundingRect().height(), rect.height())
            off = 2 * k if shadow else 0
            t.setPos(rect.left() + off, rect.top() + (rect.height() - h) / 2 + off)
            t.setOpacity(a)
            t.setZValue(1 if shadow else 2)

    def _movie(self, T, W, H, k, fpx):
        """试演中的 OP 影片：黑底＋正在放的画面（按比例完整显示）。没在放 / 读取中 / 出错时写明，不假装在放。"""
        clip = self._clip(W, H, 70)
        back = QGraphicsRectItem(QRectF(0, 0, W, H), clip)
        back.setBrush(QColor('#000000'))
        back.setPen(QPen(Qt.PenStyle.NoPen))
        m = T.get('movie')
        v = self.movie_view(m) if callable(self.movie_view) else None
        img = v.get('frame') if v else None
        if img is not None and not img.isNull() and img.width() and img.height():
            s = min(W / img.width(), H / img.height())
            it = QGraphicsPixmapItem(QPixmap.fromImage(img), clip)
            it.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            it.setTransform(QTransform.fromScale(s, s))
            it.setPos((W - img.width() * s) / 2, (H - img.height() * s) / 2)
            return
        name = m['resource'] if M.is_obj(m) else '还没选影片'
        st = v['state'] if v else ''
        if st == 'loading':
            self._card(W, H, k, fpx, ['OP 影片', name, '正在读取影片…'])
        elif T.get('note'):
            self._card(W, H, k, fpx, ['OP 影片 · 没有播放', name, T['note'].split('：')[0]], err=True)
        else:
            self._card(W, H, k, fpx, ['OP 影片', name, f'这一拍第 {T.get("local", 0) / 1000:.1f} 秒 · 按「播放」从这里放映'])

    def _ed(self, P, T, W, H, k, fpx, entry, playing):
        """图片字幕 ED：已登记的原作图片按原比例（不放大）；still＝居中，scroll＝从画面下方向上滚出（同现行 Studio 的 edBox）。
        读取中 / 读不到 / 还没选图片时写明，不拿说明当作已经显示。"""
        img = T.get('image')
        d = P.external_graphics.get(img) if img else None
        st, v = self._image_state(entry) if entry else ('none', '')
        if d is None or st != 'ok':
            why = ('还没选图片' if not img else '读取图片…' if st == 'wait' else f'图片读不到：{v}' if st == 'err'
                   else '图片没有登记' if d is None else '没有图像')
            self._card(W, H, k, fpx, ['图片字幕 ED · ' + M.ED_MODE.get(T.get('mode'), ''), P.asset_label(img) if img else '', why],
                       err=st == 'err' or (bool(img) and d is None))
            return
        scroll = T.get('mode') == 'scroll'
        p = M.clamp(T.get('p', .5 if scroll else 0), 0.0, 1.0)      # 静止画面（选中节拍）：滚动的显示在中间
        dw, dh = d['width'], d['height']
        s = min(1, M.STAGE_W / dw) if scroll else min(1, M.STAGE_W / dw, M.STAGE_H / dh)
        w, h = dw * s, dh * s
        x, y = (M.STAGE_W - w) / 2, (M.STAGE_H + (-h - M.STAGE_H) * p) if scroll else (M.STAGE_H - h) / 2
        kx, ky = W / M.STAGE_W, H / M.STAGE_H
        it = QGraphicsPixmapItem(v, self._clip(W, H, 70))
        it.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        it.setTransform(QTransform.fromScale(w * kx / v.width(), h * ky / v.height()))
        it.setPos(x * kx, y * ky)


class StagePanel(PanelFrame):
    def __init__(self, parent=None):
        super().__init__('舞台', 'STAGE', parent)
        self.stamp = self.header.add_widget(make_label(STAMP, 'warn', bold=True))
        self.cam_btn = CrystalButton('镜头视角')
        self.cam_btn.setCheckable(True)
        self.cam_btn.setToolTip('切换编辑视角（整个 1280×720 舞台＋镜头框）/ 镜头视角（套用节拍结束时的镜头）')
        self.header.add_widget(self.cam_btn)
        self.reload_btn = CrystalButton('重新读取图像')
        self.reload_btn.setToolTip('重新读取当前画面里失败的原作图像（不会自动重试）')
        self.header.add_widget(self.reload_btn)
        info = QWidget()
        h = QHBoxLayout(info)
        h.setContentsMargins(2, 0, 2, 0)
        h.setSpacing(12)
        self.vp_label = make_label('', 'muted')
        self.img_label = make_label('', 'dim')
        self.state_label = make_label('', 'dim')
        h.addWidget(self.vp_label, 1)
        h.addWidget(self.img_label, 0)
        h.addWidget(self.state_label, 0)
        self.body.addWidget(info)
        self.view = StageView()
        self.body.addWidget(self.view, 1)
        self.cam_btn.toggled.connect(self._on_cam)
        self.reload_btn.clicked.connect(self.view.reload_failed)
        self.view.rendered.connect(self._update_images)

    def set_loader(self, loader):
        self.view.set_loader(loader)

    def _on_cam(self, on):
        self.cam_btn.setText('编辑视角' if on else '镜头视角')
        self.view.set_cam_view(on)

    def _update_images(self):
        """画面需要的图像（_wanted）与挡住试演下一帧的图像（blocking）分开说明；任一处有失败就可以手动重读。"""
        L, keys = self.view.loader, self.view.wanted()
        nxt = self.view.blocking_specs()
        nxt_keys = set(nxt) - keys
        ov = self.view._overlay
        self.stamp.setText(ov['stamp'] if ov else (STAMP_IMG if keys or nxt_keys else STAMP))
        if not L or not (keys or nxt_keys):
            self.img_label.setText('')
            self.img_label.setToolTip('')
            self.reload_btn.setEnabled(False)
            return
        s = L.summary(keys)
        local = any(k.startswith('local|') for k in keys)          # 第三十四阶段 PNG：有本地 PNG 立绘时不写成「原作」
        parts = [f'{"图像" if local else "原作图像"} {s["ok"]}/{len(keys)}'] if keys else []
        if s['wait']:
            parts.append(f'读取中 {s["wait"]}')
        if s['err']:
            parts.append(f'失败 {len(s["err"])}')
        n = L.summary(nxt_keys) if nxt_keys else {'ok': 0, 'wait': 0, 'err': []}
        if n['wait']:
            parts.append(f'下一帧读取中 {n["wait"]}')
        if n['err']:
            parts.append(f'下一帧失败 {len(n["err"])}')
        self.img_label.setText(' · '.join(parts))
        tips = [f'{k.split("|")[0]}：{why}' for k, why in s['err']]
        tips += [f'下一帧 {nxt[k].label}：{why}' for k, why in n['err']]
        self.img_label.setToolTip('\n'.join(tips))
        self.reload_btn.setEnabled(bool(s['err'] or n['err']))

    def show_empty(self, title, sub=''):
        self.vp_label.setText('')
        self.state_label.setText('')
        self.view.show_message(title, sub)

    def show(self, P, sc, S, vp, beat_label=None, focus_keys=()):
        src = (f'按{vp["scope"]}角色的原生画幅' if vp['source'] == 'native'
               else f'按输出目标「{vp["scope"]}」的画幅' if vp['source'] == 'target'
               else f'工程里没有画幅信息，按编辑空间 {M.STAGE_W}×{M.STAGE_H}')
        txt = f'画幅 {vp["w"]}×{vp["h"]}'
        if vp['conflict']:
            txt += ' · 注意：工程中有多种画幅 ' + '、'.join(f'{w}×{h}' for w, h in vp['all'])
        if (vp['w'], vp['h']) != (M.STAGE_W, M.STAGE_H):
            txt += f' · 坐标按 {M.STAGE_W}×{M.STAGE_H} 等比换算'
        self.vp_label.setText(txt)
        self.vp_label.setToolTip(f'{txt}（{src}）')
        self.state_label.setText(f'节拍 {beat_label} 结束时' if beat_label else '开场布置')
        self.view.show_state(P, sc, S, vp, focus_keys=focus_keys)

    def show_frame(self, P, sc, S, vp, overlay, label):
        """试演画面：只重画舞台（不动右栏）。label＝舞台上方的状态说明。"""
        self.state_label.setText(label)
        self.view.show_frame(P, sc, S, vp, overlay)

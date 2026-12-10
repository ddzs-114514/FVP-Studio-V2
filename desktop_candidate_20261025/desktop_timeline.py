# -*- coding: utf-8 -*-
"""时间轴（自绘 QWidget）：工程里的真实节拍与动作，按轨道排开。

轨道：台词 → 各角色 → 镜头 → 背景/CG/转场 ‖ BGM → 音效 → 人声（双线分隔）。
节拍列宽按现行 Studio 的估算时长（computeTiming）缩放；分支只展开「时间轴展开的那一项」。
第二阶段：「＋台词」（主要操作）与右键「之前 / 之后插入台词」；「＋节拍…」插入「等待动作完成」节拍，
第十三阶段起也可以插入转场节拍（desktop_transition_authoring）。
不播放声音或动态舞台。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QScrollArea, QSizePolicy, QToolTip, QWidget

import desktop_model as M
import desktop_operation_reasons as OR
from desktop_beat_cut import original_tag
from desktop_actions import fill_add_menu, swap_brief
from desktop_transition_authoring import INSERT_METHODS
from desktop_theme import C, CrystalButton, PanelFrame, draw_caps, draw_diamond, draw_l_corners, make_label, qc, ui_font

NO_PROJECT_REASON = '先打开工程'
OTHER_BEATS = (('intro', '文字引言'), ('movie', 'OP 影片'), ('ed', '图片字幕 ED'), ('choice', '选项（分支）'))
ADD_ROWS = ('camera', 'stage', 'bgm', 'se')     # 右键这些行（与角色行）列出这一拍可以添加的动作
EDIT_HINT = ('「＋台词」加在旁边写明的位置；右键时间轴上的节拍可以选「之前 / 之后」；只改当前场景，不会新建分支或场景。\n'
             '在台词 / 等待节拍的镜头行或角色行右键：添加镜头，或角色的入场 / 退场 / 移动 / 透明度 / 缩放 / 景深 / 倾斜 / 点头 / 表情 / 换装'
             '（换装只列这个角色已登记的立绘；同一拍已有同种动作时选中它，不加第二个）。CG 色块：右栏改「转场」。\n'
             '右键这些动作的色块：移到上一节拍 / 移到下一节拍 / 复制 / 删除；选中后时间轴有焦点时按 Delete 也是删除')
PLAY_REASON = ('试演 · 单场景 · 二维近似：按「播放」才放音乐 / 音效 / 配音（「声音」可关）；到选项菜单、文字引言、OP 影片、图片字幕 ED、'
               '持续运动、背景模糊时停下说明；「连播」关着时不自动进入下一场景')


class TimelineCanvas(QWidget):
    beatClicked = Signal(str)
    actionClicked = Signal(str, str)
    insertRequested = Signal(str, str, str)
    addActionRequested = Signal(str, str, str)   # 节拍 ID、对象、种类（spec，见 desktop_actions.add_items）
    action_menu = None                           # (节拍 ID, 行) → 可以添加的动作（主窗口提供）
    actionOpRequested = Signal(str, str)         # 操作（prev / next / dup / del）、动作 ID（第六阶段）
    action_ops = None                            # (节拍 ID, 动作 ID) → [(操作, 文字, 原因)]；只读的动作＝None
    select_for_menu = None                       # (节拍 ID, 动作 ID 或 None) → 是否已选中（不自动应用、不丢掉右栏的修改）
    beatOpRequested = Signal(str, str)           # 操作（up / down / del）、节拍 ID（第十四阶段）
    speakerBindRequested = Signal(str)           # 第二十四阶段：角色行右键 →「原作人物…」（带着所点那一行的角色 ID）
    beat_menu = None                             # 节拍 ID → {'before', 'after', 'branch_end', 'ops'}（主窗口提供；desktop_beat_ops.menu_info）
    editable = False
    picks = {}
    LABEL_W = 104
    RULER_H = 15              # 最上面的时间尺：点击 / 拖动＝定位试演时刻
    HEAD_H = 40 + RULER_H
    seekRequested = Signal(float)
    spacePressed = Signal()
    play_t = None             # 试演的播放头（毫秒）；None＝不显示
    _dragging = False

    def __init__(self, scroll, parent=None):
        super().__init__(parent)
        self._scroll = scroll
        self.P = self.sc = self.T = None
        self.sel_beat = self.sel_action = None
        self._msg = '尚未打开工程'
        self._cols, self._tracks, self._chips, self._empty = [], [], [], set()
        self._content_w = self._content_h = 0
        self._f11 = ui_font(11)
        self._f12b = ui_font(12, bold=True)
        self._fm11 = QFontMetrics(self._f11)
        self._fm12b = QFontMetrics(self._f12b)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        scroll.horizontalScrollBar().valueChanged.connect(self.update)

    # ---- 数据
    def show_message(self, text):
        self.P = self.sc = self.T = None
        self._msg = text
        self._cols, self._tracks, self._chips = [], [], []
        self._content_w = self._content_h = 0
        self._resize(0, 0)
        self.update()

    def set_data(self, P, sc, T):
        self.P, self.sc, self.T = P, sc, T
        self._msg = '' if T.beats else '这个场景还没有节拍（空场景）'
        self._build()
        self.update()

    def set_selection(self, beat_id, action_id=None):
        self.sel_beat, self.sel_action = beat_id, action_id
        self.update()
        self.ensure_visible(beat_id)

    def ensure_visible(self, beat_id):
        for B, x, w in self._cols:
            if B.b['id'] == beat_id:
                vw = self._scroll.viewport().width()
                bar = self._scroll.horizontalScrollBar()
                left = bar.value() + self.LABEL_W
                if x < left or x + w > bar.value() + vw:
                    bar.setValue(int(max(0, x - self.LABEL_W - 24)))
                return

    def _resize(self, w, h):
        vp = self._scroll.viewport()
        self.setFixedSize(max(w, vp.width()), max(h, vp.height()))

    def _build(self):
        P, sc, T = self.P, self.sc, self.T
        tracks = [('line', '台词', 30, C['beat'])]
        for a in sc['actors']:
            ch = P.char(a['char']) or {}
            tracks.append(('actor:' + a['key'], P.actor_name(a), 24, ch.get('color', C['beat'])))
        tracks += [('camera', '镜头', 24, C['camera']), ('stage', '背景/CG/转场', 24, C['stage']), ('gap', '', 11, None),
                   ('bgm', 'BGM', 24, C['bgm']), ('se', '音效', 24, C['se']), ('voice', '人声', 24, C['voice'])]
        y, self._tracks = self.HEAD_H, []
        for key, label, h, col in tracks:
            self._tracks.append({'key': key, 'label': label, 'y': y, 'h': h, 'color': col})
            y += h
        total_h = y + 6
        x, self._cols = self.LABEL_W + 6, []
        for B in T.beats:
            w = M.clamp(60 + B.dur * .016, 100, 240)
            if any(M.is_obj(a) and a.get('type') == 'move' and M.move_segments(a) is not None for a in B.b.get('actions') or ()):
                w = max(w, 196)
            if B.b.get('originalLine'):
                counts = {'stage': 1} if B.b['kind'] == 'transition' else {}
                for a in B.b['actions']:
                    track = a['type'] if a['target'] == 'audio' else a['target']
                    counts[track] = counts.get(track, 0) + 1
                w = max(w, 90 * max(counts.values(), default=1))
            self._cols.append((B, x, w))
            x += w + 2
        self._chips, used = [], set()
        rows = {t['key']: t for t in self._tracks}
        calendar = sc['setup'].get('originalCalendar')
        for B, x, w in self._cols:
            b = B.b
            calendar = b.get('originalCalendar', calendar)
            cells = {}

            def put(track, text, color, action_id=None, tip='', frac=0.0, muted=False, seg_cuts=()):
                if track == 'line' and calendar:
                    parts = []
                    if calendar.get('month') and calendar.get('day'):
                        parts.append(f"{calendar['month']} 月 {calendar['day']} 日")
                    period = calendar.get('period')
                    if period is not None:
                        parts.append(f'时段 {period}')
                    if parts:
                        tip = (tip or text) + '\n原作时间 · ' + ' · '.join(parts)
                if track == 'line' and b.get('originalAsyncFade'):
                    tip = (tip or text) + f"\n同步溶解 {b['originalAsyncFade']} ms"
                if track == 'line' and b.get('originalUnmapped'):
                    missing = set(b['originalUnmapped'])
                    refs = [f"0x{c['offset']:X} → 0x{c['target']:X}" for c in b['originalCalls']
                            if c['offset'] in missing]
                    tip = (tip or text) + '\n以下原作演出尚未预览\n' + '\n'.join(refs)
                    text = '⚠ ' + text
                cells.setdefault(track, []).append((text, color, action_id, tip or text, frac, muted, seg_cuts))
            kind = b['kind']
            mask = sc.get('hiddenPortrait')
            if mask and mask['first'] <= b.get('originalLine', -1) <= mask['last']:
                put('actor:' + mask['actor'], '区间隐藏', C['transition'])
            if kind == 'line':
                put('line', P.beat_brief(b), P.speaker_color(b['speaker']))
                if b.get('voice'):
                    v = b['voice']
                    put('voice', f'{P.audio_label(v["asset"]).split("（")[0]} · 音量 {v["volume"]}', C['voice'],
                        tip=f'配音：{P.audio_label(v["asset"])} · 音量 {v["volume"]}（不试听）')
            elif kind == 'transition':
                put('line', '（转场）', C['beat'], muted=True)
                put('stage', P.beat_brief(b).replace(' ms', 'ms'), C['transition'])
            elif kind == 'wait':
                label = ('（已跳过对白）' if b.get('skippedDialogue') else
                         f'（等待 {M.fmt_val(b["dur"])}ms）' if M.is_num(b.get('dur')) and b['dur'] > 0 else
                         '（等待动作完成）')
                put('line', label, C['beat'], muted=True)
            else:
                text = P.beat_brief(b)
                if kind == 'choice' and not M.is_track_choice(b) and b.get('options'):
                    text += '（旧格式：选项后只接台词）'
                put('line', text, C['transition'] if kind == 'choice' else C['beat'])
            for a in b['actions']:
                t, ty = a['target'], a['type']
                if t == 'audio':
                    track = 'bgm' if ty == 'bgm' else 'se'
                    color = C['bgm'] if ty == 'bgm' else C['se']
                elif t == 'camera':
                    track, color = 'camera', C['camera']
                elif t in ('stage', 'cgview'):
                    track, color = 'stage', C['stage']
                else:
                    track = 'actor:' + t
                    color = rows[track]['color'] if track in rows else C['beat']
                duration = M.act_dur(b, a)
                if duration and not a.get('dur') and ty in ('swap', 'expr'):
                    a = dict(a, dur=duration)
                frac = min(1.0, duration / B.dur) if B.dur else 0
                # 换装同现行 Studio 的时间轴：写出开始表情与直接切换 / 渐变
                text = swap_brief(P, a) if ty == 'swap' and M.is_obj(a.get('p')) else P.action_brief(sc, a, b)
                seg_cuts = ()
                segs = M.move_segments(a) if ty == 'move' else None
                if segs is not None and len(segs) > 1 and duration > 0:
                    cuts, acc = [], 0.0
                    for s in segs[:-1]:
                        acc += float(s['dur']) if M.is_obj(s) and M.is_num(s.get('dur')) and s['dur'] > 0 else 0.0
                        f_cut = acc / duration
                        if 0.0 < f_cut < 1.0:
                            cuts.append(f_cut)
                    seg_cuts = tuple(cuts)
                if t == 'audio':
                    tip = f'{M.AU_KIND[ty]}：{text}（{M.AU_OP.get(a["p"].get("op"), "")}；不试听、不播放）'
                elif segs is not None:
                    tip = f'{P.target_name(sc, t)}：{M.move_segments_tip(segs, duration)}'
                else:
                    tip = f'{P.target_name(sc, t)}：{text}'
                    if ty == 'swap' and M.is_obj(a.get('p')):
                        tip += ' · ' + {'keep': 'KEEP（保持当前画素缩放倍率）', 'source': 'SOURCE（新身体的原尺寸）'}.get(
                            a['p'].get('policy'), M.fmt_val(a['p'].get('policy')))
                put(track, text, color, a['id'], tip, frac, seg_cuts=seg_cuts)
            for track, items in cells.items():
                if track not in rows:
                    continue
                used.add(track)
                row = rows[track]
                n = len(items)
                cw = (w - 4) / n
                for i, (text, color, aid, tip, frac, muted, seg_cuts) in enumerate(items):
                    r = QRectF(x + 2 + i * cw, row['y'] + 2, cw - 2, row['h'] - 4)
                    self._chips.append({'rect': r, 'beat': b['id'], 'action': aid, 'text': text, 'tip': tip,
                                        'color': color, 'frac': frac, 'muted': muted, 'seg_cuts': seg_cuts})
        self._empty = {t['key'] for t in self._tracks if t['key'] not in used and t['key'] != 'gap'}
        self._content_w, self._content_h = int(x + 24), int(total_h)
        self._resize(self._content_w, self._content_h)

    # ---- 绘制
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        x0 = self._scroll.horizontalScrollBar().value()
        if not self.T or not self.T.beats:
            p.setFont(ui_font(13))
            p.setPen(qc(C['text_mut']))
            vw = self._scroll.viewport().width()
            p.drawText(QRectF(x0, 0, vw, max(60, self._scroll.viewport().height())), Qt.AlignmentFlag.AlignCenter, self._msg)
            return
        er = e.rect()
        draw_l = max(0, er.left())
        draw_r = min(self.width(), er.right() + 1)
        draw_w = max(0, draw_r - draw_l)
        vis_l = max(draw_l - 2, x0 + self.LABEL_W)
        vis_r = draw_r + 2
        H = self.height()
        # 轨道底色（只画可见脏区）
        for i, t in enumerate(self._tracks):
            if t['key'] == 'gap':
                cy = t['y'] + t['h'] / 2
                p.setPen(QPen(qc(C['btn_line'], .7), 1))
                p.drawLine(QPointF(draw_l, cy - 1.5), QPointF(draw_r, cy - 1.5))
                p.drawLine(QPointF(draw_l, cy + 1.5), QPointF(draw_r, cy + 1.5))
                continue
            if i % 2 == 0:
                p.fillRect(QRectF(draw_l, t['y'], draw_w, t['h']), QColor(255, 255, 255, 7))
            p.fillRect(QRectF(draw_l, t['y'] + t['h'] - 1, draw_w, 1), QColor(174, 214, 223, 22))
        # 节拍列：抬头 + 选中列（只画水平可见列）
        f11, f12b = self._f11, self._f12b
        fm_head, fm12b = self._fm11, self._fm12b
        R = self.RULER_H
        for B, x, w in self._cols:
            if x + w + 1 < vis_l:
                continue
            if x > vis_r:
                break
            sel = B.b['id'] == self.sel_beat
            col = QRectF(x, 0, w, H)
            if sel:
                g = QLinearGradient(0, 0, 0, H)
                g.setColorAt(0, qc(C['active'], .30))
                g.setColorAt(1, qc(C['active'], .08))
                p.fillRect(col, g)
            p.fillRect(QRectF(x + w, 0, 1, H), QColor(174, 214, 223, 30))
            # 时间尺：每秒一个刻度（列宽按估算时长缩放，刻度在列内线性分布）
            p.fillRect(QRectF(x, 0, w, R), QColor(8, 22, 28, 150))
            s = int(B.start // 1000) + 1
            while s * 1000 < B.end:
                tx = x + (s * 1000 - B.start) / B.dur * w
                p.fillRect(QRectF(tx, R - 5, 1, 5), qc(C['btn_line'], .55))
                s += 1
            # 原作拍：抬头上沿右侧小标（原句号 / 衔接；有未还原演出时用警示色），不加轨道
            tag = original_tag(B.b) if self.P.data.get('originalHcb') else None
            tag_w = 0
            if tag:
                tag_text = ('⚠ ' if tag[3] else '') + tag[0]
                p.setFont(f11)
                tag_w = min(fm_head.horizontalAdvance(tag_text) + 4, int(w * .6))
                p.setPen(qc(C['warn'] if tag[3] else C['key']))
                p.drawText(QRectF(x + w - 4 - tag_w, R + 3, tag_w, 15),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                           fm_head.elidedText(tag_text, Qt.TextElideMode.ElideRight, tag_w))
            if B.cb is not None:
                depth_col = qc(C['transition'], .35 + .15 * min(B.d, 3))
                p.fillRect(QRectF(x, R, w, 3), depth_col)
                opt = B.cb['options'][B.k]
                p.setFont(f11)
                p.setPen(qc(C['transition']))
                room = max(0, w - 8 - (tag_w + 6 if tag_w else 0))
                p.drawText(QRectF(x + 5, R + 3, room, 15), Qt.AlignmentFlag.AlignVCenter,
                           fm_head.elidedText(f'{"›" * B.d} 选项 {B.k + 1}「{opt.get("label", "")}」', Qt.TextElideMode.ElideRight, int(room)))
            num = B.lab if B.cb is None else f'第 {B.j + 1} 拍'
            p.setFont(f12b)
            p.setPen(qc('#ffffff' if sel else '#d8eef2'))
            p.drawText(QRectF(x + 5, R + 18, w - 8, 20), Qt.AlignmentFlag.AlignVCenter, num)
            nw = fm12b.horizontalAdvance(num)
            p.setFont(f11)
            p.setPen(qc(C['text_dim']))
            kind = M.BEAT_KIND.get(B.b['kind'], '') if B.b['kind'] != 'line' else '台词'
            p.drawText(QRectF(x + 10 + nw, R + 18, w - nw - 14, 20), Qt.AlignmentFlag.AlignVCenter,
                       fm_head.elidedText(kind, Qt.TextElideMode.ElideRight, int(max(0, w - nw - 60))))
            p.drawText(QRectF(x + 5, R + 18, w - 9, 20), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, M.fmt_ms(B.start))
            if sel:
                p.setPen(QPen(qc(C['white'], .9), 1))
                p.drawLine(QPointF(x, R + .5), QPointF(x + w, R + .5))
                draw_l_corners(p, QRectF(x + 1, R + 1, w - 2, H - R - 3), size=9)
        p.fillRect(QRectF(draw_l, self.RULER_H - 1, draw_w, 1), QColor(174, 214, 223, 60))
        p.fillRect(QRectF(draw_l, self.HEAD_H - 1, draw_w, 1), QColor(174, 214, 223, 70))
        # 动作块（只画水平可见块）
        p.setFont(f11)
        for c in self._chips:
            r = c['rect']
            if r.right() < vis_l or r.left() > vis_r:
                continue
            color = c['color']
            if c['muted']:
                p.setPen(qc(C['text_dim']))
                p.drawText(r.adjusted(5, 0, -2, 0), Qt.AlignmentFlag.AlignVCenter,
                           fm_head.elidedText(c['text'], Qt.TextElideMode.ElideRight, int(r.width() - 7)))
                continue
            p.fillRect(r, qc(color, .2))
            p.fillRect(QRectF(r.left(), r.top(), 3, r.height()), qc(color, .95))
            if c['frac'] > 0:
                bar_w = (r.width() - 3) * c['frac']
                p.fillRect(QRectF(r.left() + 3, r.bottom() - 2, bar_w, 2), qc(color, .85))
                for cut in c.get('seg_cuts') or ():
                    cx = r.left() + 3 + bar_w * cut
                    p.fillRect(QRectF(cx, r.top() + 2, 1, r.height() - 4), qc(color, .32))
                    p.fillRect(QRectF(cx - .5, r.bottom() - 3, 1.5, 3), QColor(12, 26, 32, 220))
            chosen = c['action'] and c['action'] == self.sel_action
            if chosen:
                p.setPen(QPen(QColor('#ffffff'), 1.4))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r.adjusted(.5, .5, -.5, -.5))
            p.setPen(qc('#ffffff' if chosen else '#eef9fc'))
            p.drawText(r.adjusted(7, 0, -3, 0), Qt.AlignmentFlag.AlignVCenter,
                       fm_head.elidedText(c['text'], Qt.TextElideMode.ElideRight, int(r.width() - 10)))
        # 固定的轨道名一栏（跟随横向滚动）
        lab = QRectF(x0, 0, self.LABEL_W, H)
        p.fillRect(lab, QColor('#1b2c32'))
        p.fillRect(QRectF(x0 + self.LABEL_W - 1, 0, 1, H), qc(C['btn_line'], .45))
        p.setFont(f11)
        p.setPen(qc(C['text_mut']))
        p.drawText(QRectF(x0 + 12, 0, self.LABEL_W - 16, self.RULER_H), Qt.AlignmentFlag.AlignVCenter, '时间尺')
        p.drawText(QRectF(x0 + 12, self.RULER_H + 18, self.LABEL_W - 16, 20), Qt.AlignmentFlag.AlignVCenter, '节拍')
        # 试演的播放头（画在轨道名一栏之外，不被它盖住）
        if self.play_t is not None:
            px = self.t_to_x(self.play_t)
            if px >= x0 + self.LABEL_W:
                col = qc(C['warn'])
                p.fillRect(QRectF(px - .75, 0, 1.5, H), col)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(col)
                p.drawPolygon(QPolygonF([QPointF(px - 6, 0), QPointF(px + 6, 0), QPointF(px, 9)]))
        for t in self._tracks:
            if t['key'] == 'gap':
                cy = t['y'] + t['h'] / 2
                p.setPen(QPen(qc(C['btn_line'], .7), 1))
                p.drawLine(QPointF(x0, cy - 1.5), QPointF(x0 + self.LABEL_W, cy - 1.5))
                p.drawLine(QPointF(x0, cy + 1.5), QPointF(x0 + self.LABEL_W, cy + 1.5))
                continue
            r = QRectF(x0 + 8, t['y'], self.LABEL_W - 12, t['h'])
            draw_diamond(p, r.left() + 3, r.center().y(), 3.5, fill=t['color'], inner=None)
            is_line = t['key'] == 'line'
            p.setFont(f12b if is_line else f11)
            p.setPen(qc('#e3f4f7'))
            p.drawText(r.adjusted(11, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter,
                       (fm12b if is_line else fm_head).elidedText(t['label'], Qt.TextElideMode.ElideRight, int(r.width() - 12)))
            if t['key'] in self._empty:
                p.setFont(f11)
                p.setPen(qc(C['text_dim']))
                p.drawText(QRectF(x0 + self.LABEL_W + 8, t['y'], 200, t['h']), Qt.AlignmentFlag.AlignVCenter, '本场景没有')

    # ---- 交互（只选择，不编辑）
    def _hit(self, pos):
        x0 = self._scroll.horizontalScrollBar().value()
        if pos.x() < x0 + self.LABEL_W:
            return None, None
        for c in self._chips:
            if c['rect'].contains(pos) and not c['muted']:
                return c['beat'], c['action']
        for B, x, w in self._cols:
            if x <= pos.x() <= x + w:
                return B.b['id'], None
        return None, None

    # ---- 时间尺与播放头（第四阶段）
    def t_to_x(self, t):
        """时间轴时刻 → 横坐标（列宽按估算时长缩放，列内线性）。"""
        if not self._cols:
            return self.LABEL_W + 6
        for B, x, w in self._cols:
            if B.start <= t < B.end:
                return x + (t - B.start) / B.dur * w if B.dur else x
        B, x, w = self._cols[-1]
        return x + w if t >= B.end else self._cols[0][1]

    def x_to_t(self, px):
        if not self._cols:
            return 0.0
        for B, x, w in self._cols:
            if px < x + w + 2:
                return float(B.start + M.clamp((px - x) / w, 0, 1) * B.dur) if px >= x else float(B.start)
        return float(self._cols[-1][0].end)

    def set_playhead(self, t):
        self.play_t = t
        if t is not None and self._cols:
            px = self.t_to_x(t)
            bar = self._scroll.horizontalScrollBar()
            vw = self._scroll.viewport().width()
            if px < bar.value() + self.LABEL_W + 10 or px > bar.value() + vw - 30:
                bar.setValue(int(max(0, px - self.LABEL_W - 60)))
        self.update()

    def _in_ruler(self, pos):
        x0 = self._scroll.horizontalScrollBar().value()
        return pos.y() < self.RULER_H and pos.x() >= x0 + self.LABEL_W and bool(self._cols)

    def mousePressEvent(self, e):
        self.setFocus()
        if self._in_ruler(e.position()):
            self._dragging = True
            self.seekRequested.emit(self.x_to_t(e.position().x()))
            return
        beat, action = self._hit(e.position())
        if action:
            self.actionClicked.emit(beat, action)
        elif beat:
            self.beatClicked.emit(beat)

    def mouseMoveEvent(self, e):
        if self._dragging and e.buttons() & Qt.MouseButton.LeftButton:
            self.seekRequested.emit(self.x_to_t(e.position().x()))
            return
        self.setCursor(Qt.CursorShape.SizeHorCursor if self._in_ruler(e.position()) else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._dragging = False
        super().mouseReleaseEvent(e)

    def contextMenuEvent(self, e):
        """右键节拍：在它之前 / 之后插入台词（只改当前场景里节拍所在的那一列）；
        在镜头 / 角色那一行右键，另外列出这一拍可以添加的镜头或角色的动作。
        右键动作色块：先选中这个动作（按它的 ID），选中成功才列出「移到上一节拍 / 移到下一节拍 / 复制 / 删除」。
        右键不走左键单击的选择规则：已经选中的不重建右栏；右栏有还没应用的修改时不换选择、不自动应用也不丢掉。
        只打开 / 取消菜单不改工程。菜单只按 exec 的返回值执行一次。"""
        if not self.editable or not self.T:
            return
        beat, action = self._hit(QPointF(e.pos()))
        if not beat:
            return
        row = next((t for t in self._tracks if t['y'] <= e.pos().y() < t['y'] + t['h']), None)
        if self.select_for_menu is not None:
            ok = self.select_for_menu(beat, action)
        else:
            if action:
                self.actionClicked.emit(beat, action)
            else:
                self.beatClicked.emit(beat)
            ok = self.sel_beat == beat and self.sel_action == action
        if not ok:
            menu = QMenu(self)
            menu.addAction('没能选中：右栏有还没应用的修改，请先「应用修改」或「还原」').setEnabled(False)
            menu.exec(e.globalPos())
            return
        ops = self.action_ops(beat, action) if action and self.action_ops else None
        items = []
        if row and (row['key'] in ADD_ROWS or row['key'].startswith('actor:')) and self.action_menu:
            items = self.action_menu(beat, row['key'])
        B = self.T.by_id.get(beat)
        b = B.b if B else self.P.beat(self.sc, beat)
        lab = B.lab if B else self.P.beat_label(self.sc, beat)
        if b is not None and M.is_track_choice(b):
            k = self.P.pick_of(b, self.picks)
            after = f'在选项 {k + 1}「{M.trunc(b["options"][k].get("label", ""), 8)}」分支末尾插入台词'
        else:
            after = f'在节拍 {lab} 之后插入台词'
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        op_acts = []
        why_acts = {}   # 「查看不可用原因…」→ (面板上写的位置, [(操作名, 完整原因)])：用这次菜单已经算好的原因，不重新检查

        def op_rows(rows, context):
            out = []
            for op, label, why in rows:
                act = menu.addAction(OR.menu_text(label, why))   # 短原因照写；长原因只写「原因较长」，全文从下面的入口看
                act.setEnabled(not why)
                if why:
                    act.setToolTip(why)
                out.append((act, op))
            bad = OR.unavailable(rows)
            if bad:
                why_acts[menu.addAction(OR.ENTRY)] = (context, bad)
            return out
        if ops:
            chip = next((c for c in self._chips if c['action'] == action), None)
            head = menu.addAction(f'节拍 {lab} · {M.trunc(chip["text"], 24) if chip else "动作"}')
            head.setEnabled(False)
            op_acts = op_rows(ops, f'节拍 {lab} · {chip["text"] if chip else "动作"} · 动作操作')
            menu.addSeparator()
        if items:
            head = menu.addAction(f'节拍 {lab} · {row["label"]} · 添加动作')
            head.setEnabled(False)
            fill_add_menu(menu, items, lambda t, s: self.addActionRequested.emit(beat, t, s),
                          lambda aid: self.actionClicked.emit(beat, aid))
            menu.addSeparator()
        bind = None                                  # 角色行：这一行的角色（不是当前台词的说话人）的原作人物
        if row and row['key'].startswith('actor:'):
            x = self.P.actor(self.sc, row['key'][6:])
            ch = self.P.char(x.get('char')) if x else None
            if ch:
                bind = (menu.addAction(f'「{M.trunc(ch.get("name") or ch["id"], 12)}」的原作人物…'), ch['id'])
                menu.addSeparator()
        a_before = menu.addAction(f'在节拍 {lab} 之前插入台词')
        a_after = menu.addAction(after)
        menu.addSeparator()
        # 等待 / 转场节拍：之前 / 之后都可以插；选项的「之后」＝展开的那条分支末尾（写明，不与选项之后的共用节拍混淆）
        info = self.beat_menu(beat) if self.beat_menu else None
        bt = info['before'] if info else f'节拍 {lab} 之前'
        at = info['after'] if info else f'节拍 {lab} 之后'
        ins = {menu.addAction(f'在{bt}插入「等待动作完成」节拍'): ('wait', 'before'),
               menu.addAction(f'在{at}插入「等待动作完成」节拍'): ('wait', 'after')}
        for mode, text in (('before', bt), ('after', at)):
            tm = menu.addMenu(f'在{text}插入转场节拍')
            for m, tl in INSERT_METHODS:
                ins[tm.addAction(tl)] = ('transition:' + m, mode)
        om = menu.addMenu(f'在{at}插入其他节拍')
        for kind, tl in OTHER_BEATS:
            ins[om.addAction(tl)] = (kind, 'after')
        beat_acts = []
        if info and not action and info.get('ops'):
            menu.addSeparator()
            menu.addAction(f'节拍 {lab} · 整理（只在同一列里）').setEnabled(False)
            beat_acts = op_rows(info['ops'], f'节拍 {lab} · 整理（只在同一列里）')
        chosen = menu.exec(e.globalPos())
        if chosen is None:
            return
        if chosen in why_acts:                       # 只是查看：不换选择、不改工程
            OR.show_reasons(self, *why_acts[chosen], at=e.globalPos())
            return
        if bind is not None and chosen is bind[0]:
            self.speakerBindRequested.emit(bind[1])
            return
        if chosen in ins:
            kind, mode = ins[chosen]
            self.insertRequested.emit(kind, beat, mode)
            return
        bop = next((o for act, o in beat_acts if act is chosen), None)
        if bop:
            self.beatOpRequested.emit(bop, beat)
            return
        op = next((o for act, o in op_acts if act is chosen), None)
        if op:
            self.actionOpRequested.emit(op, action)
        elif chosen is a_before:
            self.insertRequested.emit('line', beat, 'before')
        elif chosen is a_after:
            self.insertRequested.emit('line', beat, 'after')

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Space and not e.isAutoRepeat():
            self.spacePressed.emit()   # 只在时间轴有焦点时；输入框里的空格不受影响
            return
        if (e.key() == Qt.Key.Key_Delete and self.editable and self.sel_action and not e.isAutoRepeat()
                and e.modifiers() in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)):
            self.actionOpRequested.emit('del', self.sel_action)   # 只在时间轴自己有焦点、选中了动作时；不是整个窗口的快捷键
            return
        if (e.key() == Qt.Key.Key_Delete and self.editable and self.sel_beat and not self.sel_action and not e.isAutoRepeat()
                and e.modifiers() in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)):
            self.beatOpRequested.emit('del', self.sel_beat)       # 选中节拍（没选动作）时：删除节拍（先确认）；同样只在时间轴有焦点时
            return
        if not self._cols or e.key() not in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            return super().keyPressEvent(e)
        ids = [B.b['id'] for B, _, _ in self._cols]
        i = ids.index(self.sel_beat) if self.sel_beat in ids else -1
        i = max(0, min(len(ids) - 1, i + (1 if e.key() == Qt.Key.Key_Right else -1)))
        self.beatClicked.emit(ids[i])

    def event(self, e):
        if e.type() == QEvent.Type.ToolTip:
            pos = e.pos()
            if self._in_ruler(QPointF(pos)):
                QToolTip.showText(e.globalPos(), f'时间尺：点击 / 拖动＝试演定位到 {M.fmt_ms(self.x_to_t(pos.x()))}（会先暂停）', self)
                return True
            for c in self._chips:
                if c['rect'].contains(pos):
                    QToolTip.showText(e.globalPos(), c['tip'], self)
                    return True
            for B, x, w in self._cols:
                if x <= pos.x() <= x + w and pos.y() < self.HEAD_H:
                    tip = f'节拍 {B.lab} · {self.P.beat_kind_label(B.b)}\n{M.fmt_ms(B.start)}–{M.fmt_ms(B.end)}（估算）'
                    tag = original_tag(B.b) if self.P.data.get('originalHcb') else None
                    if tag:
                        tip += '\n' + ' · '.join(filter(None, (f'原作第 {tag[2]} 句' if tag[2] else '', tag[1])))
                        if tag[3]:
                            tip += f'\n有 {tag[3]} 处原作演出暂未还原（HCB 中保留原调用，仅预览不完整）'
                    QToolTip.showText(e.globalPos(), tip, self)
                    return True
            QToolTip.hideText()
            e.ignore()
            return True
        return super().event(e)


class ElideLabel(QLabel):
    """一行文字，放不下时省略号结尾；全文在 tooltip。"""

    def __init__(self, color, px=11):
        super().__init__()
        self._color = color
        self.setFont(ui_font(px))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(60)

    def set_text(self, text, color=None):
        self._color = color or self._color
        self.setText(text)
        self.setToolTip(text)
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(qc(self._color))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter,
                   QFontMetrics(self.font()).elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()))


class TransportButton(CrystalButton):
    """试演栏按钮：自画图标（不靠字体里的符号）＋文字，外观同 CrystalButton。
    悬停变亮；按下变暗、内容下沉 1px；用 Tab 移到按钮上时画虚线焦点框，空格 / 回车＝按下。
    开关（toggle）左侧有方灯：亮＝开，按钮框也换成亮青色。按钮文字写「点了会做什么」，试演状态写在下方时间里。
    鼠标点按钮不拿走焦点（TabFocus）：空格仍交给原来有焦点的时间轴 / 舞台（等点击＝继续、等配音＝跳过这一句）。"""

    def __init__(self, text, icon=None, primary=False, toggle=False, short=None):
        super().__init__(text, primary)
        self.icon, self.short, self.compact = icon, short, False
        self.min_text = 0                       # 主按钮：几种文字里最宽的那个，切换「播放 / 暂停 / 继续」时宽度不跳
        self._kbd = False
        self.setCheckable(toggle)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAccessibleName(text)

    def label(self):
        return self.short if self.compact and self.short is not None else self.text()

    def width_for(self, compact):
        text = self.short if compact and self.short is not None else self.text()
        w = (16 if compact else 24)
        if text:
            w += max(QFontMetrics(self.font()).horizontalAdvance(text), self.min_text)
        if self.icon:
            w += 10 + (5 if text else 0)
        if self.isCheckable():
            w += 13
        return max(w, 28)

    def sizeHint(self):
        return QSize(self.width_for(self.compact), 24)

    def minimumSizeHint(self):
        return self.sizeHint()

    def set_face(self, icon, text, tip):
        """换图标 / 文字 / 提示（同样的内容不重画）。"""
        if (self.icon, self.text(), self.toolTip()) != (icon, text, tip):
            self.icon = icon
            self.setText(text)
            self.setToolTip(tip)
            self.update()

    def focusInEvent(self, e):
        self._kbd = e.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                   Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(e)

    def focusOutEvent(self, e):
        self._kbd = False
        super().focusOutEvent(e)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not e.isAutoRepeat():
                self.animateClick()
            return
        super().keyPressEvent(e)

    def _draw_icon(self, p, r, color):
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        x, y, h = r.left(), r.top(), r.height()
        if self.icon == 'pause':
            p.drawRect(QRectF(x + 1, y, 3, h))
            p.drawRect(QRectF(x + 6, y, 3, h))
        elif self.icon == 'first':
            p.drawRect(QRectF(x, y, 2, h))
            p.drawPolygon(QPolygonF([QPointF(x + 10, y), QPointF(x + 10, y + h), QPointF(x + 3, y + h / 2)]))
        else:                                    # play
            p.drawPolygon(QPolygonF([QPointF(x + 1, y), QPointF(x + 1, y + h), QPointF(x + 10, y + h / 2)]))

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        en, hov, down, on = self.isEnabled(), self.underMouse(), self.isDown(), self.isChecked()
        k = 1.0 if en else .45
        if self.primary:
            g = QLinearGradient(r.left(), r.top(), r.right(), r.bottom() + r.height())
            g.setColorAt(0, qc('#5aabbd', (.28 if down else .62 if hov else .42) * k))
            g.setColorAt(1, qc('#c1eff3', (.12 if down else .2) * k))
            p.fillRect(r, g)
            pen = QPen(qc(C['white'], .95 * k), 1.3 if en else 1)
        else:
            p.fillRect(r, qc('#82c7d5', (.24 if down else .16 if hov else .11 if on else .06) * (1 if en else .6)))
            pen = QPen(qc(C['leaf'] if on else C['btn_line'], (.95 if on or hov else .7) * k), 1)
        if not en:
            pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(r)
        draw_caps(p, r, alpha=k)
        if self._kbd and self.hasFocus():
            p.setPen(QPen(qc(C['white'], .85), 1, Qt.PenStyle.DotLine))
            p.drawRect(r.adjusted(3, 3, -3, -3))
        text = self.label()
        fm = QFontMetrics(self.font())
        tw = fm.horizontalAdvance(text) if text else 0
        cw = tw + ((10 + (5 if text else 0)) if self.icon else 0) + (13 if self.isCheckable() else 0)
        dy = 1 if down else 0
        x, cy = r.center().x() - cw / 2 + dy, r.center().y() + dy
        fg = qc('#ffffff' if self.primary and en else C['text'] if en else '#8aa3aa')
        if self.isCheckable():
            lamp = QRectF(x, cy - 4, 8, 8)
            if on:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(qc(C['leaf'], .28 * k))
                p.drawRect(lamp.adjusted(-2, -2, 2, 2))
                p.setBrush(qc(C['leaf'], k))
            else:
                p.setPen(QPen(qc(C['btn_line'], .8 * k), 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(lamp)
            x += 13
        if self.icon:
            self._draw_icon(p, QRectF(x, cy - 5, 10, 10), fg)
            x += 10 + (5 if text else 0)
        if text:
            p.setPen(fg)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setFont(self.font())
            p.drawText(QRectF(x, r.top() + dy, tw + 2, r.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class TransportBar(QWidget):
    """试演栏：从头 · 播放（暂停 / 继续）｜等待点击 · 声音 · 连播。
    宽度够＝完整文字；不够时「从头」只留图标、按钮内边距收紧（文字本身不截断，全文在提示里）。"""

    GAP = 8                                      # 动作组与开关组之间多留的空

    def __init__(self, actions, toggles):
        super().__init__()
        self.buttons = list(actions) + list(toggles)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        for b in actions:
            lay.addWidget(b)
        lay.addSpacing(self.GAP)
        for b in toggles:
            lay.addWidget(b)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def _total(self, compact):
        return sum(b.width_for(compact) for b in self.buttons) + self.layout().spacing() * len(self.buttons) + self.GAP

    def sizeHint(self):
        return QSize(self._total(False), 24)

    def minimumSizeHint(self):
        return QSize(self._total(True), 24)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        compact = self.width() < self._total(False)
        for b in self.buttons:
            if b.compact != compact:
                b.compact = compact
                b.updateGeometry()
                b.update()


PLAY_TIPS = {
    'pause': '暂停（空格）：停在这一刻，声音原地暂停；再按「播放」从这里继续',
    'voice': '暂停（空格＝跳过这一句剩下的配音）：停在这一刻；再按「播放」从这里继续',
    'hold': '继续（空格 / 点击舞台）：台词后的等待点击到此为止，往下播',
    'paused': '播放（空格）：从暂停处原地继续',
    'stopped': '播放（空格）：从停下的位置再试；停下的原因见下方试演时间的提示',
    'ended': '播放（空格）：已播完，从场景开头重新试演（路线标记回到初始值）',
    '': '播放（空格）：选中节拍时从该拍开头，没有选中时从场景开头；时间轴或舞台有焦点时按空格',
}


class TimelinePanel(PanelFrame):
    beatClicked = Signal(str)
    actionClicked = Signal(str, str)
    addLine = Signal()
    addWait = Signal()
    addTransition = Signal(str)              # 转场方式（'' ＝打开对话框选）；位置同「＋ 等待节拍」
    insertRequested = Signal(str, str, str)  # kind（line / wait / transition:方式）、节拍 ID、before / after
    playClicked = Signal()
    startClicked = Signal()
    clickWaitToggled = Signal(bool)
    soundToggled = Signal(bool)              # 第二十五阶段：试演时放不放声音（只属于本次会话）
    autoNextToggled = Signal(bool)           # 第三十四阶段：连播（场景播完按出口进入下一个场景；只属于本次会话）
    seekRequested = Signal(float)
    spacePressed = Signal()

    def __init__(self, parent=None):
        super().__init__('时间轴', 'TIMELINE', parent)
        # 主要操作「＋台词」紧跟标题，旁边写明加在哪里；「＋节拍…」是放在右侧的次要操作，不与它并排同级
        self.add_line = CrystalButton('＋ 台词', primary=True)
        self.add_line.setEnabled(False)
        self.add_line.setToolTip(NO_PROJECT_REASON)
        self.add_line.clicked.connect(self.addLine)
        self.header.add_widget(self.add_line, left=True)
        self.spot = ElideLabel(C['accent'])
        self.header.add_widget(self.spot, stretch=1, left=True)
        self.add_beat = CrystalButton('＋ 节拍…')
        self.add_beat.setEnabled(False)
        self.add_beat.setToolTip(NO_PROJECT_REASON)
        menu = QMenu(self.add_beat)
        menu.addAction('等待动作完成（无台词）', self.addWait)
        # 转场节拍：直接点一种方式＝800 ms 插入（同现行 Studio）；原作遮罩先在对话框里选遮罩；「其他设置…」打开对话框选方式与时长
        tm = menu.addMenu('转场节拍')
        for m, lab in INSERT_METHODS:
            tm.addAction(lab, lambda mm=m: self.addTransition.emit(mm))
        tm.addSeparator()
        tm.addAction('选择方式与时长…', lambda: self.addTransition.emit(''))
        menu.addSeparator()
        for kind, lab in OTHER_BEATS:             # 第十九阶段：引言 / 影片 / ED / 选项（位置同「＋ 等待节拍」）
            menu.addAction(lab, lambda k=kind: self.insertRequested.emit(k, '', 'after'))
        self.add_beat.clicked.connect(lambda: menu.exec(self.add_beat.mapToGlobal(self.add_beat.rect().bottomLeft())))
        self.header.add_widget(self.add_beat)
        # 试演（第四阶段）：从头 / 播放·暂停 / 台词后等待点击；单场景、二维近似。第二十五阶段：「声音」开关
        # 本轮：试演栏改成 TransportBar——动作（从头 / 播放）在左，开关（等待点击 / 声音 / 连播）带灯在右；属性名与信号不变
        self.btn_start = TransportButton('从头播', icon='first', short='')
        self.btn_start.setToolTip('从头：从场景开头重新试演，路线标记回到初始值')
        self.play = TransportButton('播放', icon='play', primary=True)
        fm = QFontMetrics(self.play.font())
        self.play.min_text = max(fm.horizontalAdvance(s) for s in ('播放', '暂停', '继续'))
        self.play.setAccessibleName('播放 / 暂停')
        self.play.setToolTip(PLAY_TIPS[''])
        self.btn_click = TransportButton('等点击翻页', toggle=True, short='等点击')
        self.btn_click.setAccessibleName('台词后等待点击')
        self.btn_click.setToolTip('台词后等待点击（灯亮＝开）：模拟玩家，台词显示完后在预计点击处（时间轴 ▼）停下，'
                                  '按空格或点击舞台继续；继续后若动作未完成，先等动作完成再进入下一节拍')
        self.btn_sound = TransportButton('声音', toggle=True)
        self.btn_sound.setChecked(True)
        self.btn_sound.setAccessibleName('试演声音')
        self.btn_sound.setToolTip('声音（灯亮＝开）：试演时放音乐 / 音效 / 配音与影片声音，只在按「播放」后；关掉＝静音试演')
        self.btn_next = TransportButton('跨场连播', toggle=True, short='连播')   # 第三十四阶段：场景播完按出口进入下一个场景
        self.btn_next.setAccessibleName('连播后续场景')
        self.btn_next.setToolTip('连播后续场景（灯亮＝开）：场景播完后按出口继续播放（可以进入别的章）；'
                                 '场景结尾的选项在舞台上等你选，条件分支按试演中的路线标记')
        self.transport = TransportBar((self.btn_start, self.play), (self.btn_click, self.btn_sound, self.btn_next))
        for b in self.transport.buttons:
            b.setEnabled(False)
        self.header.add_widget(self.transport)
        self.btn_start.clicked.connect(self.startClicked)
        self.play.clicked.connect(self.playClicked)
        self.btn_click.toggled.connect(self.clickWaitToggled)
        self.btn_sound.toggled.connect(self.soundToggled)
        self.btn_next.toggled.connect(self.autoNextToggled)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.canvas = TimelineCanvas(self.scroll)
        self.scroll.setWidget(self.canvas)
        self.body.addWidget(self.scroll, 1)
        foot = QWidget()
        h = QHBoxLayout(foot)
        h.setContentsMargins(2, 0, 2, 0)
        h.setSpacing(10)
        self.reason = make_label('右键：插入台词 / 添加动作 / 动作的移动·复制·删除 · 时间尺：点击 / 拖动定位 · 试演：二维近似',
                                 'muted', px=11)
        self.reason.setToolTip(f'{EDIT_HINT}\n{PLAY_REASON}')
        self.reason.setMinimumWidth(80)
        self.sound_label = ElideLabel(C['warn'])          # 声音的一句状态（读取中 / 读不到 / 静音）；没有问题时空着
        self.sound_label.setMinimumWidth(40)
        self.time_label = make_label('', 'muted', px=11)
        self.time_label.setToolTip('时长按现行 Studio 的估算规则：台词按字数，选项菜单 1 秒；不是实机计时')
        h.addWidget(self.reason, 1)
        h.addWidget(self.sound_label, 1)
        h.addWidget(self.time_label, 0)
        self.body.addWidget(foot)
        self.canvas.beatClicked.connect(self.beatClicked)
        self.canvas.actionClicked.connect(self.actionClicked)
        self.canvas.insertRequested.connect(self.insertRequested)
        self.canvas.seekRequested.connect(self.seekRequested)
        self.canvas.spacePressed.connect(self.spacePressed)

    def set_transport(self, status, t, total, message=''):
        """试演状态：主按钮写「按了会做什么」（暂停 / 继续 / 播放），状态词写在下方时间里；播放头与时刻。
        status＝'' 表示没有试演画面。"""
        if status in ('playing', 'loading', 'choice'):
            self.play.set_face('pause', '暂停', PLAY_TIPS['pause'])
        elif status == 'voice':
            self.play.set_face('pause', '暂停', PLAY_TIPS['voice'])
        elif status == 'hold':
            self.play.set_face('play', '继续', PLAY_TIPS['hold'])
        else:
            self.play.set_face('play', '播放', PLAY_TIPS.get(status, PLAY_TIPS['']))
        self.canvas.set_playhead(t if status else None)
        if status:
            word = {'playing': '播放中', 'loading': '读取中', 'hold': '等待点击', 'voice': '等配音', 'choice': '等待选择',
                    'paused': '已暂停', 'stopped': '已停下', 'ended': '播完'}.get(status, '')
            self.time_label.setText(f'试演 {M.fmt_ms(t)} / {M.fmt_ms(total)} · {word}')
            self.time_label.setToolTip(message or '试演 · 二维近似；时长按现行 Studio 的估算规则')
        else:
            self.set_selection(self.canvas.sel_beat, self.canvas.sel_action)

    def set_sound_status(self, text):
        self.sound_label.set_text(f'声音：{text}' if text else '')

    def set_editable(self, on):
        self.canvas.editable = on
        for b in (self.add_line, self.add_beat, self.btn_start, self.play, self.btn_click, self.btn_sound, self.btn_next):
            b.setEnabled(on)
        self.add_line.setToolTip('在下面写明的位置加一句台词（Ctrl+L）' if on else NO_PROJECT_REASON)
        self.add_beat.setToolTip('在同一位置插入等待 / 转场 / 文字引言 / OP 影片 / 图片字幕 ED / 选项（分支）节拍' if on else NO_PROJECT_REASON)
        if not on:
            self.spot.set_text('')

    def set_spot(self, text, blocked=False):
        """「＋台词」会加在哪里（当前章 / 场景 / 分支里的位置）。"""
        self.spot.set_text(text, C['warn'] if blocked else C['accent'])

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.canvas.T and self.canvas.T.beats:
            self.canvas._resize(self.canvas._content_w, self.canvas._content_h)
        else:
            self.canvas._resize(0, 0)

    def show_message(self, text):
        self.time_label.setText('')
        self.canvas.show_message(text)

    def show_scene(self, P, sc, T, beat_id=None, action_id=None, picks=None):
        self.canvas.picks = picks if picks is not None else {}
        self.canvas.set_data(P, sc, T)
        self.set_selection(beat_id, action_id)

    def set_selection(self, beat_id, action_id=None):
        self.canvas.set_selection(beat_id, action_id)
        T = self.canvas.T
        if not T:
            return
        B = T.by_id.get(beat_id) if beat_id else None
        total = f'全长 {M.fmt_ms(T.total)}（估算）'
        self.time_label.setText(f'选中 {M.fmt_ms(B.start)}–{M.fmt_ms(B.end)} · {total}' if B else total)

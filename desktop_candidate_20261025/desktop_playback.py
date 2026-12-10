# -*- coding: utf-8 -*-
"""试演（跨场景连播）：任意时刻的舞台状态（state_at）与试演时钟。

时间模型移植自现行 Studio（references_current_studio.html 的 ease / initialState / applyTransition / applyAction /
swapMerge / swapAlphaAt / applyBeat / fillText / stateAt）：
・节拍 = 同时开始的一组动作；同拍处理顺序：入场 → CG 退场（→ 恢复 CG 前的舞台）→ 换装 / 换背景 → 其他；
  同拍同一角色的换装＋表情（＋透明度 / 淡入淡出·滑入滑出的入退场）合成为一次过渡，时长取最大值；
・曲线 2＝慢起步（p²），3＝慢收尾（1−(1−p)²）；透明度、背景 / CG 切换、模糊按线性进度；
・每次都从开场布置重新计算，不修改工程里的任何数据（结果是新的字典）。

时钟（PlaybackController）：QTimer 只负责「该更新画面了」，播放位置按 QElapsedTimer 的实际经过时间推进
（单步最多 100 ms，同现行 Studio）；暂停位置保存为普通的毫秒数。声音由 desktop_audio 跟着这里的时刻与状态放；
这里只在自动播放时按 voice_wait 停在台词拍尾等配音（第二十五阶段）。
第三十三阶段起：选项菜单停下等玩家点选（不替玩家选择；选择只改试演路线 picks）、文字引言按淡入 / 停留 / 淡出与等待点击、
OP 影片按影片的播放位置推进（播完才进下一拍）、图片字幕 ED 静止 / 向上滚动。
现在也演示持续运动（sway、引言镜头 introCam）与背景模糊，并可按出口跨场景连播；离开场景前先问 can_leave（有未记入的修改就停下写明原因）。

第十阶段：
・点头（nod）：只把立绘往下偏移再平滑回到原位（X、大小、景深、KEEP / SOURCE 不变）。编辑像素＝直接按 1280×720 的像素；
  原作脚本单位＝幅度 × 输出目标的 script_y_factor（原生 XY）× 这一刻立绘的「编辑像素 / 画布像素」（原生 XY 与画布像素按同一缩放投影），
  没有 script_y_factor 或画布尺寸时不偏移，写明「未能模拟」（不按 75 像素或 1.6875 代替）。原作时长：开始时同拍有镜头运动＝每程 250 ms，否则 225 ms。
・CG 转场（p.transition 或所在的转场节拍）：直切＝开始时换好；溶解＝新旧交叉淡化；黑 / 白场＝遮住到一半时换好再亮回来；
  只遮盖＝遮住后换好并保持遮住；淡入恢复＝开始时换好再揭开；原作遮罩不模拟（写明后直接切换）。CG 本身不再另外渐显。
  单独的 CG 构图：黑 / 白场画遮盖，溶解与遮罩只演示构图运动并写明未模拟（指定值不丢）。
・场景内原作遮罩节拍：已登记遮罩时让上一幅完整画面按遮罩渐隐。
  选了转场的 CG 退场：回到显示 CG 之前保留的舞台（背景与在场立绘），不留黑 / 白场。
"""
from __future__ import annotations

import copy
import math
from bisect import bisect_right

from PySide6.QtCore import QElapsedTimer, QObject, Qt, QTimer, Signal

import desktop_model as M

TYPE_MS = 45            # 预览打字速度（毫秒 / 字），同现行 Studio
FRAME_MS = 33           # 约 30 fps 的画面更新提示（不是时钟）
MAX_STEP_MS = 100       # 单步最多推进 100 ms（同现行 Studio 的 tick）
CGX0 = {'x': 0, 'y': 0, 's': 100}
# 现行后端声明 actor_actions_contract.slide_alpha＝full_duration_native_fade（没有后端信息时现行 Studio 也按这个）：
# 滑入 / 滑出的移动与透明度在整个时长内同时进行
SLIDE_FULL_FADE = True
CXS_TYPES = {'bg', 'bgblur', 'enter', 'exit', 'swap', 'expr', 'camera', 'move', 'scale', 'depth', 'tilt'}
SILENT_STAMP = '无声试演 · 二维近似'


def lerp(a, b, t):
    return a + (b - a) * t


def ease(curve, p):
    return p * p if curve == 2 else 1 - (1 - p) * (1 - p)


def prog(a, local):
    segs = M.move_segments(a) if a.get('type') == 'move' else None
    d = M.move_segments_dur(segs) if segs is not None else (a.get('dur') or 0)
    return 1.0 if d <= 0 else M.clamp(local / d, 0.0, 1.0)


# ---------------------------------------------------------------- 状态
def initial_state(P, sc):
    S = {'bg': sc['setup'].get('bg'), 'bgPrev': None, 'bgMix': 1, 'blur': 0, 'cg': sc['setup'].get('cg'),
         'cgPrev': None, 'cgMix': 1, 'cgx': dict(sc['setup'].get('originalCgView', CGX0)), 'cg_keep': None, 'cover': {'color': '#000', 'a': 0},
         'cam': M.opening_camera(sc), 'introCam': None, 'actors': {}, 'sway': {}, 'text': None, 'bi': -1,
         'particle': None}            # 第二十六阶段：当前粒子预设（每个场景从「关」开始；只显示标记，不绘制）
    for a in sc['actors']:
        b = P.base_of(a)
        S['actors'][a['key']] = {'vis': bool(a['atStart']), 'x': b['x'], 'y': b['bottomY'], 'h': b['height'],
                                 'z': b['depth'], 'alpha': 255 if a['atStart'] else 0, 'sx': 100, 'sy': 100, 'r': 0,
                                 'expr': a['expr'], 'body': a['body'], 'src_h': None, 'og': None}
    M.apply_portrait_groups(S, sc['setup'])
    for key, tint in sc['setup'].get('originalTints', {}).items():
        if key in S['actors']:
            S['actors'][key]['tint'] = tuple(tint)
    S['fill'] = sc['setup'].get('originalFill')
    S['bgPlane'] = sc['setup'].get('originalBgPlane')
    cover = 'white' if sc['setup'].get('originalWhite') else sc['setup'].get('originalCover')
    if cover:
        S['cover'] = M.native_cover(cover)
    S['stageFx'] = dict(sc['setup'].get('stageFx', {}))
    if sc['setup'].get('actorFx'):
        S['actorFx'] = sc['setup']['actorFx']
    return S


def apply_transition(S, F, b, p):
    m = b.get('method')
    col = '#fff' if str(m).startswith('white') else '#000'
    if m == 'color_out':
        col = b['originalCoverColor']
    if m in ('black_out', 'white_out', 'color_out'):
        S['cover'] = {'color': col, 'a': lerp(F['cover']['a'], 1, p)}
    elif m == 'reveal':
        S['cover'] = {'color': F['cover']['color'], 'a': lerp(F['cover']['a'], 0, p)}
    elif m in ('black_return', 'white_return'):
        S['cover'] = {'color': col, 'a': p * 2 if p < .5 else (1 - p) * 2}
    elif m == 'dissolve':
        S['cover'] = {'color': '#000', 'a': 0}


def swap_alpha_kind(y):
    """能和换装合成为一次渐变的同一角色动作：透明度 fade、淡入淡出 / 滑入滑出的入场与退场；直接入退场等为 ''。"""
    if y.get('type') == 'fade':
        return 'fade'
    if y.get('type') in ('enter', 'exit') and M.is_obj(y.get('p')):
        pr = y['p'].get('preset')
        if pr == 'fade':
            return y['type'] + '_fade'
        if pr in ('slideL', 'slideR'):
            return y['type'] + '_slide'
    return ''


def swap_merge(b, a):
    """同拍同一角色的换装＋表情（＋透明度 / 入退场）＝一次过渡到新身体的目标表情，时长取最大值（同现行 Studio 的 swapMerge）。"""
    x = next((y for y in b['actions'] if y.get('type') == 'expr' and y.get('target') == a['target']), None)
    d0 = max(a.get('dur') or 0, (x.get('dur') or 0) if x else 0)
    mine = [y for y in b['actions'] if y.get('target') == a['target'] and swap_alpha_kind(y)]
    l = next((y for y in mine if y.get('type') != 'fade'), None) or (mine[0] if mine else None)
    if not x and not l:
        return {'a': a, 'x': None, 'l': None, 'clash': False}
    merged = dict(a)
    merged['dur'] = max(d0, (l.get('dur') or 0) if l else 0)
    merged['p'] = dict(a['p'], expr=x['p']['expr']) if x else a['p']
    clash = bool(x) and 'expr' in a['p'] and a['p']['expr'] != x['p']['expr']
    return {'a': merged, 'x': x, 'l': l, 'clash': clash}


def swap_alpha_at(l, o0, p):
    """合成渐变的透明度：旧层从开始时的透明度 → 0，新层 0 → 目标，同一个进度 p（0～255）。"""
    k = swap_alpha_kind(l)
    o = 0 if k.startswith('enter') else o0
    t = M.clamp(float(l['p'].get('alpha') or 0), 0, 255) if k == 'fade' else 0 if k.startswith('exit') else 255
    return {'o': o * (1 - p), 'n': t * p, 't': o * (1 - p) + t * p}


def apply_action(P, S, F, a, p, sc, local=None):
    t, typ, q = a['target'], a['type'], a['p']
    if t == 'audio':
        return  # 声音不改变画面（声音由 desktop_audio 另外放）
    e = ease(a.get('curve'), p)
    if t == 'camera':
        S['cam'] = {'cx': lerp(F['cam']['cx'], q['cx'], e), 'cy': lerp(F['cam']['cy'], q['cy'], e),
                    'zoom': lerp(F['cam']['zoom'], q['zoom'], e)}
        return
    if t == 'cgview':
        if a.get('originalCgFrame') is not None:
            if a['curve'] == 4:
                e = 2*p*p if p < .5 else 1-2*(1-p)**2
            # Original moves interpolate X/Y and depth before projection.
            e = e*F['cgx']['s'] / lerp(q['s'], F['cgx']['s'], e)
        S['cgx'] = {'x': lerp(F['cgx']['x'], q['x'], e), 'y': lerp(F['cgx']['y'], q['y'], e), 's': lerp(F['cgx']['s'], q['s'], e)}
        return
    if t == 'stage':
        if typ == 'bg':
            S['bgPrevPlane'], S['bgPlane'] = S.get('bgPlane'), q.get('originalBgPlane')
            S['bgPrev'], S['bg'], S['bgMix'], S['blur'] = F['bg'], q['bg'], p, 0
            S.pop('fill', None)
            S['stageFx'].pop('stars', None)
        elif typ == 'bgblur':
            S['blur'] = lerp(F['blur'], M.clamp(q['amount'], 0, 100), p)
        elif typ == 'cg':
            if not F['cg']:
                S['cg_keep'] = {'bg': S['bg'], 'blur': S['blur']}
            S['cgPrev'], S['cg'], S['cgMix'], S['blur'] = F['cg'], q['cg'], p, 0
        elif typ == 'cgexit':
            S['blur'] = 0
            S['cover'] = {'color': '#fff' if q.get('color') == 'white' else '#000', 'a': lerp(F['cover']['a'], 1, p)}
            if p >= 1:
                S['cg'] = S['bg'] = S['cgPrev'] = S['bgPrev'] = None
                S['cgx'] = dict(CGX0)
        elif typ == 'particle':         # 开始＝换成这个预设；停止＝清空（直接切换）
            S['particle'] = {'preset': q.get('preset'), 'targetId': q.get('targetId')} if q.get('op') == 'start' else None
        return
    A, FA = S['actors'].get(t), F['actors'].get(t)
    if not A or not FA:
        return
    act = P.actor(sc, t)
    base = P.base_of(act) if act else {'x': A['x'], 'bottomY': A['y'], 'height': A['h'], 'depth': A['z']}
    if typ == 'tint':
        A['tint'] = tuple(q[k] for k in 'rgb')
        return
    if typ in ('enter', 'swap'):
        A.pop('tint', None)
    if typ == 'enter':
        # 再入场：位置与景深回到作者的入场基准，局部缩放复位；原点回到此刻身体的底边中点
        A.update(vis=True, y=base['bottomY'], h=A['src_h'] if A['src_h'] and act else base['height'], z=base['depth'],
                 sx=100, sy=100, r=0, og=None)
        pr = q.get('preset')
        if pr == 'cut':
            A['x'], A['alpha'] = base['x'], 255
        elif pr == 'fade':
            A['x'], A['alpha'] = base['x'], 255 * p
        else:
            off = -A['h'] * .3 if pr == 'slideL' else M.STAGE_W + A['h'] * .3
            A['x'] = lerp(off, base['x'], e)
            A['alpha'] = 255 * (p if SLIDE_FULL_FADE else M.clamp(p * 2.5, 0, 1))
    elif typ == 'exit':
        pr = q.get('preset')
        if pr == 'cut':
            A['vis'] = False
        elif pr == 'fade':
            A['alpha'] = FA['alpha'] * (1 - p)
        else:
            off = -A['h'] * .3 if pr == 'slideL' else M.STAGE_W + A['h'] * .3
            A['x'] = lerp(FA['x'], off, e)
            A['alpha'] = FA['alpha'] * ((1 - p) if SLIDE_FULL_FADE else M.clamp((1 - p) * 2.5, 0, 1))
        if p >= 1:
            A['vis'] = False
    elif typ == 'move':
        segs = M.move_segments(a)
        if segs is not None:
            x0, y0 = (A['x'], A['y']) if (not FA['vis'] and A['vis']) else (FA['x'], FA['y'])
            seg_local = local if local is not None else p * M.move_segments_dur(segs)
            dx, dy = M.move_segments_offset(segs, seg_local, done=(p >= 1.0))
            A['x'], A['y'] = x0 + dx, y0 + dy
        else:
            A['x'] = lerp(FA['x'], q['x'], e)
            if q.get('y') is not None:
                A['y'] = lerp(FA['y'], q['y'], e)
    elif typ == 'fade':
        A['alpha'] = lerp(FA['alpha'], q['alpha'], p)
    elif typ == 'scale':
        A['sx'], A['sy'] = lerp(FA['sx'], q['sx'], e), lerp(FA['sy'], q['sy'], e)
    elif typ == 'depth':
        A['z'] = lerp(FA['z'], q['z'], e)
    elif typ == 'tilt':
        A['r'] = lerp(FA['r'], q['r'], e)
    elif typ == 'expr':
        # 直接切换（0 ms）在节拍开始时换帧；渐变中记下旧表情与进度（同一身体只过渡不同的像素）
        if not ((a.get('dur') or 0) > 0):
            A['expr'] = q['expr'] if p > 0 else FA['expr']
        elif p <= 0:
            A['expr'] = FA['expr']
        else:
            A['expr'] = q['expr']
            if p < 1 and FA['expr'] != q['expr']:
                A['xf'] = {'from': FA['expr'], 'p': p, 'body': A['body']}
    elif typ == 'swap':
        nb, ob = P.body(q['body']), P.body(A['body'])
        oo, no = P.body_off(ob), P.body_off(nb)
        og = None
        if q.get('policy') != 'source' and oo and no and ob['ext'].get('source') == nb['ext'].get('source'):
            og = A.get('og') or {'src': ob['ext']['source'], 'x': oo['x'] + ob['ext']['image']['width'] / 2,
                                 'y': oo['y'] + ob['ext']['image']['height']}
        if not og and A.get('og'):
            d = P.og_shift(A, P.depth_f(base['depth'], A['z']))
            qx, qy, r = d['x'] * A['sx'] / 100, d['y'] * A['sy'] / 100, math.radians(A['r'] / 20)
            A['x'] = FA['x'] = A['x'] + qx * math.cos(r) - qy * math.sin(r)
            A['y'] = FA['y'] = A['y'] + qx * math.sin(r) + qy * math.cos(r)
        A['og'] = og
        A['body'] = q['body']
        A['expr'] = q['expr'] if 'expr' in q else 0   # 新身体从开始表情起，不沿用旧表情号
        if q.get('policy') == 'source':
            A['sx'] = A['sy'] = 100
            if nb:
                A['h'] = nb['src']['height'] / P.depth_f(base['depth'], A['z'])   # 此刻景深下＝新身体作者高度
                A['src_h'] = None if act and q['body'] == act['body'] else nb['src']['height']
        elif FA['body'] != q['body']:
            nh, oh = P.canvas_h(nb), P.canvas_h(P.body(FA['body']))
            if nh and oh:
                A['h'] = FA['h'] * nh / oh
                A['src_h'] = A['h']
            else:
                A['src_h'] = None
        if (a.get('dur') or 0) > 0 and p < 1 and FA['vis'] and (FA['body'] != A['body'] or FA['expr'] != A['expr']
                                                               or FA['h'] != A['h'] or FA['sx'] != A['sx'] or FA['sy'] != A['sy']):
            # 换装渐变：旧层＝换装前的身体＋表情、换装前的框（高与局部缩放），与新层按同一进度线性交叉淡化
            A['sw'] = {'body': FA['body'], 'expr': FA['expr'], 'tint': FA.get('tint'), 'h': FA['h'], 'kx': FA['sx'] / A['sx'] if A['sx'] else 1,
                       'ky': FA['sy'] / A['sy'] if A['sy'] else 1, 'p': max(0.0, p), 'og': og}


NOD_LEGS = M.NOD_LEGS
nod_legs = M.nod_legs     # 两程时长在 desktop_model（节拍长度也按它估算：原作时长 450 / 500 ms 不被节拍截断）


def mask_note(mask):
    return f'原作遮罩 {mask}：效果未模拟（预览直接切换），请在测试副本确认'


def nod_pixels(P, sc, a, A, factor):
    """点头的幅度换成编辑画面像素（向下为正）。返回 (像素或 None, 说明)；None＝缺少证据，未能模拟。"""
    q = a['p']
    amp = q.get('amp')
    if not M.is_num(amp):
        return None, '点头：幅度无效，未能模拟'
    if q.get('unit') != 'script':
        return float(amp), f'点头 {M.fmt_val(amp)} 编辑像素（1280×720）'
    if a.get('originalPreset') == 1 and P.data.get('originalHcb', {}).get('sourceId') == 'hoshi':
        factor = 1.8
    if not (M.is_num(factor) and factor > 0):
        return None, f'点头 {M.fmt_val(amp)} 脚本单位：没有读到输出目标的 script_y_factor，未能模拟位移'
    body = P.body(A['body'])
    ch = P.canvas_h(body) if body else None
    act = P.actor(sc, a['target'])
    if not ch or not act:
        return None, f'点头 {M.fmt_val(amp)} 脚本单位：这个立绘没有原作画布尺寸，未能按脚本单位模拟'
    f = P.depth_f(P.base_of(act)['depth'], A['z'])
    px = amp * factor * A['h'] * f * (A['sy'] / 100) / ch
    return px, f'点头 {M.fmt_val(amp)} 脚本单位 × {factor:g} → 约 {px:.0f} 编辑像素（按画布像素比例换算的示意）'


def nod_offset(P, sc, b, a, A, local, factor):
    """点头在节拍内时刻 local 的偏移 (像素, 说明)：下点（曲线）→ 回到原位（同一曲线）；结束后为 0。"""
    l1, l2 = nod_legs(b, a)
    if local is None or local <= 0 or local >= l1 + l2 or l1 <= 0:
        return 0.0, ''
    px, note = nod_pixels(P, sc, a, A, factor)
    if px is None:
        return 0.0, note
    c = a.get('curve')
    o = px * ease(c, local / l1) if local < l1 else px * (1 - ease(c, (local - l1) / l2))
    return o, note


def _tri(p):
    return p * 2 if p < .5 else (1 - p) * 2


def apply_cg_tx(S, F, a, tx, p, keep, notes):
    """CG 加载 / 差分 / 退场的一次切换由这份转场负责（CG 自身不再另外渐显）。p＝转场的进度 0～1。"""
    ty = tx.get('type')
    col = '#fff' if str(ty).startswith('white') else '#000'
    if ty in ('black', 'white'):
        S['cover'] = {'color': col, 'a': _tri(p)}
        switched = p >= .5
    elif ty in ('black_out', 'white_out'):
        S['cover'] = {'color': col, 'a': lerp(F['cover']['a'], 1, p)}
        switched = p >= 1
    elif ty == 'reveal':
        S['cover'] = {'color': F['cover']['color'], 'a': lerp(F['cover']['a'], 0, p)}
        switched = p > 0
    else:
        switched = p > 0
        if ty == 'mask' and p < 1:
            notes.append(mask_note(tx.get('mask')))
    if a['type'] == 'cg':
        if not F['cg']:
            S['cg_keep'] = {'bg': S['bg'], 'blur': S['blur']}
        S['blur'] = 0
        if ty == 'dissolve':
            S['cgPrev'], S['cg'], S['cgMix'] = F['cg'], a['p']['cg'], p
        else:
            S['cgPrev'], S['cg'], S['cgMix'] = None, a['p']['cg'] if switched else F['cg'], 1
        return
    # CG 退场：回到显示 CG 之前保留的舞台；溶解＝CG 在恢复的舞台上淡出
    rb, rbl = (keep['bg'], keep['blur']) if keep else (F['bg'], 0)
    if ty == 'dissolve':
        S['bg'], S['blur'], S['cgPrev'] = rb, rbl, None
        S['cg'], S['cgMix'] = (F['cg'], 1 - p) if p < 1 else (None, 1)
    elif switched:
        S['cg'], S['cgPrev'], S['cgMix'], S['bg'], S['blur'] = None, None, 1, rb, rbl
    if not S['cg']:
        S['cgx'] = dict(CGX0)


def sway_off(p, t):
    """持续运动的偏移（同现行 Studio 的 swayOff；t＝开始后的毫秒）：基准→所选方向的极值→基准→另一侧的极值→基准，
    各占一次往复的 1/4（对称的余弦缓动）。axis y＝底边 Y 像素（up＝先向上，负）；其他＝角度 R 单位（amp°×20，right＝先向右，正）。"""
    T, amp = p.get('periodMs'), p.get('amp')
    if not (M.is_num(t) and t > 0) or not (M.is_num(T) and T > 0) or not M.is_num(amp):
        return 0.0
    q = T / 4
    A = (-1 if p.get('dir') in ('left', 'up') else 1) * amp * (1 if p.get('axis') == 'y' else 20)
    u = t % T
    k = int(u // q)
    e = (1 - math.cos(math.pi * (u - k * q) / q)) / 2
    return A * e if k == 0 else A * (1 - e) if k == 1 else -A * e if k == 2 else -A * (1 - e)


def _cxs_setup(b):
    acts = b['actions']
    return (b['kind'] == 'wait' and any(a['target'] == 'stage' and a['type'] == 'cgexit' for a in acts)
            and any(not (a['target'] == 'stage' and a['type'] == 'cgexit') and a['target'] != 'audio'
                    and not ((a.get('dur') or 0) > 0) and a['type'] in CXS_TYPES for a in acts))


def _fx_ratio(fx, duration=None):
    """Arm ms -> stage ms for an illustration, as the stage samples it."""
    intro = fx.get('introMs') or 0
    d = fx.get('duration', intro) if duration is None else duration
    return (d / intro if intro else 1) or 1


def _fx_elapsed(fx, t, hold):
    """Stage ms the illustration effect has run at timeline time t (holds before t
    count, as for the running clock; an inherited effect without a beat duration
    starts with its intro done, as the stage draws it)."""
    start = fx.get('start', 0)
    pre = 0 if 'duration' in fx else fx.get('introMs') or 0
    return pre + t - start + sum(h['ms'] for h in hold or () if start <= h['t'] < t)


def _carry_loops(q, dur, old, t, hold):
    """Layers of a new illustration start whose thread loops carry on from the live
    one (same plane and thread): the loop keeps its phase across the picture change."""
    r_new = _fx_ratio(q, dur)
    by_plane = {l.get('plane'): l for l in old.get('layers') or ()}
    out = []
    for layer in q['layers']:
        was = by_plane.get(layer.get('plane'))
        if (layer.get('carry') and was and was.get('loop') and 'loopEnd' not in was
                and was.get('threadBody') == layer.get('threadBody')):
            clock = _fx_elapsed(old, t, hold) - was.get('delay', 0) * _fx_ratio(old)
            # (A loopEnd from this arm's own exit stays in this start's arm time.)
            layer = dict(layer, delay=-clock / r_new)
        out.append(layer)
    return out


def _exit_loops(fx, exits, t, hold):
    """The live layers with the stop's ThreadExit applied: the loop of the matching
    thread ends at this beat's start plus the exit's arm time, in the live effect's
    own arm time; ``loopKeep`` axes finish the motion they are in."""
    r = _fx_ratio(fx)
    out = []
    for layer in fx.get('layers') or ():
        e = next((e for e in exits if e['plane'] == layer.get('plane')
                  and e['threadBody'] == layer.get('threadBody')), None)
        if e is not None and layer.get('loop') and 'loopEnd' not in layer:
            layer = dict(layer, loopEnd=_fx_elapsed(fx, t + e['at'], hold) / r, loopKeep=e['keep'])
        out.append(layer)
    return out


def apply_beat(P, S, B, local, done, sc, ctx=None):
    """ctx＝{'nod_factor': 输出目标的 script_y_factor 或 None}（只有试演时钟给；静止状态与检查不需要）。"""
    b = B.b
    # Capture the outgoing set before a native clearStage drops its CG and snow.
    dissolve = b['kind'] == 'transition' and b.get('method') == 'dissolve' and (b.get('dur') or 0) > 0
    masked = (b['kind'] == 'transition' and b.get('method') == 'mask'
              and b.get('mask') in P.data.get('originalHcb', {}).get('images', {}))
    if not done:
        wipe = next((a for a in b['actions'] if a['type'] == 'stageFx' and a['p'].get('wipe')
                     and a['p']['wipe'] in P.data.get('originalHcb', {}).get('images', {})
                     and local < a['dur']), None)
        fade_ms = b.get('originalAsyncFade') or (b['dur'] if dissolve or masked else 0)
        if wipe or local < fade_ms:
            S['dissolveFrom'] = copy.deepcopy(S)
            S['dissolveOpacity'] = 1 - local / (wipe['dur'] if wipe else fade_ms)
            if wipe:
                S['maskPreview'] = (wipe['p']['wipe'], 1 - S['dissolveOpacity'])
    M.apply_portrait_groups(S, b)
    if b.get('originalFill'):
        M.clear_after_fade(S)
        S.update(fill=b['originalFill'], cover={'color': '#000', 'a': 0})
    elif 'clearStage' in b.get('stageSetup', ()):
        S.update(bg=None, cg=None, cg_keep=None, cgx=dict(CGX0), actorFx=None, particle=None)
    notes = S.setdefault('notes', [])
    clk = (ctx or {}).get('clk')
    hold = clk['hold'] if clk else None
    # 第三十四阶段：持续镜头（camera.p.introFrom）有自己的时钟，跨引言 / 转场 / 等待拍继续；台词 / 选项 / 影片 / ED 开始、
    # 或这一拍换背景时收到作者终点（同后端「结束引言」）。新的镜头动作接替它（从此刻的取景开始）
    ic = S.get('introCam')
    if ic is not None:
        if M.intro_cam_ends(b, ic):
            S['cam'], S['introCam'] = M.intro_cam_end(ic), None
        else:
            S['cam'], end = M.intro_cam_at(ic, B.start, hold)
            if end:
                S['introCam'] = None
    for k in list(S['sway']):
        w = S['sway'][k]
        if w['stop'] == b['id']:
            A = S['actors'].get(k)
            if A:
                A[w['ax']] = w['base']
            del S['sway'][k]
    for A in S['actors'].values():   # 渐变记录只属于正在进行的那一拍
        A.pop('xf', None)
        A.pop('sw', None)
    F = {'actors': {k: dict(v) for k, v in S['actors'].items()}, 'cam': dict(S['cam']), 'cgx': dict(S['cgx']), 'cover': dict(S['cover']),
         'bg': S['bg'], 'cg': S['cg']}
    S['bi'] = B.i
    acts = b['actions']
    if not F['cg'] and any(a['target'] == 'stage' and a['type'] == 'cg' for a in acts):
        F['cgx'] = dict(CGX0)
        S['cgx'] = dict(CGX0)
    if b['kind'] == 'transition':
        apply_transition(S, F, b, 1.0 if done else M.clamp(local / max(1, b.get('dur') or 0), 0.0, 1.0))
    F['blur'] = S['blur']

    def first(a):
        return a['type'] == 'swap' or (a['target'] == 'stage' and a['type'] == 'bg')
    mg, fu = {}, []
    for a in acts:
        if a['type'] == 'swap':
            m = swap_merge(b, a)
            if m['x'] or m['l']:
                mg[id(a)] = m['a']
            if m['x']:
                mg[id(m['x'])] = None
            if m['l']:
                fu.append(m)
    keep = S['cg_keep']
    cxa = next((a for a in acts if a['target'] == 'stage' and a['type'] == 'cgexit'), None)

    def held(a):
        return (cxa is not None and a is not cxa and not ((a.get('dur') or 0) > 0) and a['type'] in CXS_TYPES
                and not done and prog(cxa, local) < 1)

    def tx_p(tx):
        d = tx.get('duration_ms') if M.is_num(tx.get('duration_ms')) else 0
        return 1.0 if done else M.clamp(local / d, 0.0, 1.0) if d > 0 else (1.0 if local > 0 else 0.0)

    def run(a):
        if held(a):
            return
        if a['target'] == 'camera':
            S['introCam'] = None
            f = M.intro_camera_from(a)
            if f is not None:                 # 持续镜头：从起点开始，按自己的时长走（不占本拍时长）
                S['introCam'] = {'start': B.start, 'from': f, 'a': a}
                return
        if a['target'] == 'stage' and a['type'] in ('cg', 'cgexit'):
            tx, _src = M.cg_tx(b, a)
            if tx is not None:
                # The complete set is blended once, including the CG.
                progress = 1.0 if (dissolve or masked) and _src == 'beat' else tx_p(tx)
                apply_cg_tx(S, F, a, tx, progress, keep, notes if not done else [])
                return
        x = mg[id(a)] if id(a) in mg else a
        if x:
            if not done and x['type'] in ('swap', 'expr') and not x.get('dur'):
                x = dict(x, dur=M.act_dur(b, x))
            apply_action(P, S, F, x, 1.0 if done else prog(x, local), sc, local=None if done else local)
    for a in acts:
        if a['type'] == 'enter':
            run(a)
    for a in acts:
        if a['type'] == 'cgexit':
            run(a)
    if cxa and not S['cg'] and not any(a['target'] == 'stage' and a['type'] == 'cg' for a in acts):
        if _cxs_setup(b):
            S['bg'] = keep['bg'] if keep else F['bg']
            S['blur'] = keep['blur'] if keep else 0
            S['bgPrev'], S['bgMix'] = None, 1
        S['cg_keep'] = None
    for a in acts:
        if first(a):
            run(a)
    for a in acts:
        if a['type'] not in ('enter', 'cgexit') and not first(a):
            run(a)
    for t, r in M.anchor_plan(acts).items():     # 缩放 / 景深改变锚点投影；同拍移动按这一拍结束时的缩放 / 景深落在目标
        A, FA = S['actors'].get(t), F['actors'].get(t)
        if not A or not FA:
            continue
        fin = (r['fin'].get('sx', FA['sx']), r['fin'].get('sy', FA['sy']), r['fin'].get('z', FA['z']))
        mv, e = r['mv'], 0.0
        if mv is not None:
            segs = M.move_segments(mv)
            if segs is not None:
                if held(mv):
                    A['x'], A['y'] = M.anchor_at(FA, A, None, 0.0, fin, P.cam_d())
                elif done:
                    dx, dy = M.move_segments_total(segs)
                    A['x'], A['y'] = M.anchor_at(FA, A, (FA['x'] + dx, FA['y'] + dy), 1.0, fin, P.cam_d())
                else:
                    dx, dy = M.move_segments_offset(segs, local, done=False)
                    bx, by = M.anchor_at(FA, A, (FA['x'], FA['y']), prog(mv, local), fin, P.cam_d())
                    A['x'], A['y'] = bx + dx, by + dy
                continue
            e = 0.0 if held(mv) else ease(mv.get('curve'), 1.0 if done else prog(mv, local))
            mv = (mv['p']['x'], mv['p']['y'] if mv['p'].get('y') is not None else FA['y'])
        A['x'], A['y'] = M.anchor_at(FA, A, mv, e, fin, P.cam_d())
        if 'gesture' in r and not held(r['gesture']):
            dx, dy = M.move_segments_offset(M.move_segments(r['gesture']), local, done=done)
            A['x'] += dx
            A['y'] += dy
    for m in fu:
        A, FA = S['actors'].get(m['a']['target']), F['actors'].get(m['a']['target'])
        if not A or not FA:
            continue
        p = 1.0 if done else prog(m['a'], local)
        v = swap_alpha_at(m['l'], FA['alpha'] if FA['vis'] else 0, p)
        A['alpha'] = v['t']
        if A.get('sw'):
            A['sw']['ka'] = v['o'] / v['t'] if v['t'] > 0 else 0
            A['sw']['kn'] = v['n'] / v['t'] if v['t'] > 0 else 0
        if m['l']['type'] == 'exit':
            A['vis'] = p < 1
    # HCB 4480/4481 uses a short movement from the final pose, not a full
    # screen slide. Apply it after swap, depth and movement have been resolved.
    for a in acts:
        if a['type'] == 'actorFx':
            if a['p']['op'] == 'start':
                S['actorFx'] = dict(target=a['target'], p=a['p'], start=B.start)
            elif S.get('actorFx'):
                S['actorFx'] = None if done or local >= a['dur'] else dict(S['actorFx'], opacity=1-prog(a, local))
        P.apply_native_entry(S, a)
        mode = a.get('nativeMode')
        if done or not mode or a['p'].get('preset') != 'fade':
            continue
        actor = S['actors'][a['target']]
        t = ease(a['curve'], prog(a, local))
        f = t if a['type'] == 'exit' else 1 - t
        if 'nativeOffset' in a:
            # 0x66886 offset in Studio units; x/y follow the perspective of the
            # linearly interpolated native z, depth itself moves linearly.
            o = a['nativeOffset']
            wb = actor['z'] + P.cam_d()
            wa = wb + o['z']
            den = f * wa + (1 - f) * wb
            g = f * wa / den if den > 0 else f
            actor['x'] += o['x'] * g
            actor['y'] += o['y'] * g
            actor['z'] += o['z'] * f
            continue
        if 'nativeSlide' in a:
            shift = a['nativeSlide'] * f
            if mode in (1, 2, 5, 6, 7, 8):
                actor['x'] += shift if mode in (1, 5, 7) else -shift
            if mode in (3, 4, 5, 6, 7, 8):
                actor['y'] += shift if mode in (3, 5, 6) else -shift
            continue
        z = actor['z'] + 200
        actor['x'] += (1 if mode in (1,5) else -1) * 200000 / z * f
        if mode in (5,6):
            actor['y'] += 150000 / z * f
        if mode == 15:
            actor['z'] -= 300 * f
    for a in acts:
        if a['type'] == 'stageFx':
            q = a['p']
            if q['effect'] in M.TRANSIENT_EFFECTS:
                if not done and local < a['dur']:
                    S['stageFx'][q['effect']] = dict(q, start=B.start, duration=a['dur'])
                else:
                    S['stageFx'].pop(q['effect'], None)
            elif q['op'] == 'start':
                effect = dict(q, start=B.start, opacity=1 if done else prog(a, local))
                if q['effect'] == 'illustration':
                    effect.update(duration=a['dur'], opacity=1)
                    old = S['stageFx'].get('illustration')
                    if old and any(l.get('carry') for l in q['layers']):
                        effect['layers'] = _carry_loops(q, a['dur'], old, B.start, hold)
                    if old and not done and not q.get('wipe') and local < a['dur']:
                        effect['previous'] = old
                S['stageFx'][q['effect']] = effect
            elif 'planes' in q:
                # Instant release of the native plane range, on the stage as it is now.
                M.release_stage_planes(S['stageFx'], q['planes'])
            elif not done and local < a['dur'] and q['effect'] in S['stageFx']:
                fade = dict(S['stageFx'][q['effect']], opacity=1-prog(a, local))
                if q.get('threadExit'):
                    # The threads stop where this beat's arm stops them (before the fade).
                    fade['layers'] = _exit_loops(fade, q['threadExit'], B.start, hold)
                if 'endScale' in q:
                    # The loop thread stops before the planes fade and shrink.
                    fade['freezeMs'] = fade.get('ms', 0)
                    fade['exitScale'] = 1 + (q['endScale']/1000 - 1) * ease(a['curve'], prog(a, local))
                if q.get('exit'):
                    # Per-plane motions that run while the planes fade out.
                    fade.update(exit=q['exit'], exitAt=local, exitRatio=a['dur'] / q['exitMs'])
                S['stageFx'][q['effect']] = fade
            else:
                S['stageFx'].pop(q['effect'], None)
    if S.get('particle') and M.particle_preview(P, S['particle']['preset']):
        S['particle']['ms'] = B.start + (B.dur if done else local) + sum(e['ms'] for e in hold or ())
    for key, effect in list(S['stageFx'].items()):
        start = effect.get('start', 0)
        elapsed = B.start + (B.dur if done else local) - start
        if clk:
            elapsed += sum(h['ms'] for h in clk['hold'] if start <= h['t'] <= clk['t'])
        if key in M.TRANSIENT_EFFECTS and elapsed >= effect.get('duration', M.TRANSIENT_EFFECTS[key]):
            del S['stageFx'][key]
        else:
            S['stageFx'][key] = dict(effect, ms=elapsed)
    fx = S.get('actorFx')
    if fx:
        ms = B.start + (B.dur if done else local) - fx.get('start', 0)
        if clk:
            ms += sum(h['ms'] for h in clk['hold'] if fx.get('start', 0) <= h['t'] <= clk['t'])
        timing = M.FLASH_TIMING.get(fx['p']['preset'])
        duration = 650
        if timing and not fx['p']['loop']:
            step, fade = timing
            # Initial layer, four crossfades, then fade the last pair together.
            end = 5 * step
            duration = end + fade
            if ms >= end:
                fx = dict(fx, opacity=min(fx.get('opacity', 1), max(0, (duration - ms) / fade)))
        if not fx['p']['loop'] and ms >= duration:
            S['actorFx'] = None
        else:
            S['actorFx'] = dict(fx, ms=ms)
    for a in acts:
        if a['type'] == 'sway' and M.is_obj(a.get('p')) and a['target'] in S['actors']:
            ax = 'y' if a['p'].get('axis') == 'y' else 'r'
            S['sway'][a['target']] = {'ax': ax, 'base': F['actors'][a['target']][ax], 'p': a['p'], 't0': B.start,
                                      'stop': a['p'].get('stopBeat'), 'from': b['id']}
        elif a['type'] == 'nod' and M.is_obj(a.get('p')) and a['target'] in S['actors'] and not done:
            # 点头：下点再回到原位（只改底边 Y；X、大小、景深、身体不变），结束后没有偏移
            A = S['actors'][a['target']]
            o, note = nod_offset(P, sc, b, a, A, local, (ctx or {}).get('nod_factor'))
            A['y'] += o
            if note:
                notes.append(note)
        elif (a['target'] == 'cgview' and a['type'] == 'cgxf' and not done and M.cg_tx(b, a)[1] == 'action'
              and not any(y.get('target') == 'stage' and y.get('type') == 'cg' for y in acts)):
            # 单独的 CG 构图转场：构图运动照自己的时长；黑 / 白场只画遮盖，遮罩写明不模拟
            tx = M.cg_tx(b, a)[0]
            if tx['type'] in ('black', 'white'):
                S['cover'] = {'color': '#fff' if tx['type'] == 'white' else '#000', 'a': _tri(tx_p(tx))}
            elif tx['type'] == 'mask' and not masked and tx_p(tx) < 1:
                notes.append(mask_note(tx.get('mask')))
            elif tx['type'] == 'dissolve' and tx_p(tx) < 1:
                notes.append(f'CG 构图的溶解 {tx.get("duration_ms")}ms：预览只演示构图运动，溶解效果未模拟（请在测试副本确认）')
    ic = S.get('introCam')
    if ic is not None:                        # 持续镜头：这一刻（或这一拍结束时）的取景；等点击 / 等配音的时长也算进去
        S['cam'], end = M.intro_cam_at(ic, B.start + (B.dur if done else local), hold)
        if end:
            S['introCam'] = None
    # 第三十四阶段：持续运动只在试演时钟给了 clk（时刻＋等待记录）时按开始后经过的时间叠加偏移；
    # 绝对值＝开始前的基准＋偏移（不累计），静止画面与检查（没有 clk）仍按基准
    if S['sway'] and clk:
        for k, w in S['sway'].items():
            A = S['actors'].get(k)
            if A is None or not M.is_num(w.get('t0')):
                continue
            h = sum(e['ms'] for e in clk['hold'] if w['t0'] <= e['t'] <= clk['t'])
            A[w['ax']] = w['base'] + sway_off(w['p'], clk['t'] - w['t0'] + h)
    if b.get('originalClearAfter') and (done or local >= b['dur']):
        M.clear_after_fade(S)
    if b.get('originalMaskCover'):
        S['cover'] = M.native_cover(b['originalMaskCover'])
    elif masked or b.get('originalAsyncFade') or (b.get('mask') == 'diss08' and b.get('method') == 'mask' and P.data.get('originalHcb')):
        S['cover'] = {'color': '#fff', 'a': 0}
    if b['kind'] == 'transition' and b.get('method') == 'mask' and not done:
        if masked:
            S['maskPreview'] = (b['mask'], M.clamp(local / max(1,b['dur']), 0, 1))
            S['bgPrev'], S['bgMix'] = None, 1
        else:
            notes.append(mask_note(b.get('mask')))
    if not S['cg'] and not S['cgPrev']:
        S['cgx'] = dict(CGX0)
    if done:
        S['bgPrev'], S['bgMix'], S['cgPrev'], S['cgMix'] = None, 1, None, 1


def intro_alpha(g, local):
    """引言文字的不透明度（同现行 Studio 的 introAlpha）：淡入 [0, fi) → 停留 [fi, show] → 淡出 (show, total]。"""
    if local < g['fi']:
        return M.clamp(local / g['fi'], 0.0, 1.0)
    if local <= g['show']:
        return 1.0
    return M.clamp(1 - (local - g['show']) / g['fo'], 0.0, 1.0) if g['fo'] > 0 else 0.0


def intro_hold_at(B):
    """「等玩家点击」的引言停下的时刻：停留结束处（文字完全显示），在这一拍之内。"""
    return max(B.start, min(B.click, B.end - 1))


def fill_text(P, S, B, local, final, picks):
    b, k = B.b, B.b['kind']
    if k == 'line':
        S['text'] = {'kind': 'line', 'speaker': b['speaker'], 'text': b['text'],
                     'originalSpeakerName': b.get('originalSpeakerName'),
                     'shown': len(b['text']) if final else int(local // TYPE_MS),
                     'waiting': final or (B.click is not None and local >= B.click - B.start)}
    elif k == 'intro':
        g = M.intro_segs(b)
        text = str(b.get('text') or '')
        # 逐字（charIntervalMs＞0）：节拍开始就出现第一个字，每隔这么多毫秒多一个字；没显示的字占位但不画（版面不跳）
        vis = (''.join(g['letters'][:max(0, int(local // g['interval']) + 1)])
               if not final and g['letters'] and local < g['reveal'] else text)
        S['text'] = {'kind': 'intro', 'text': text, 'visible': vis, 'pending': text[len(vis):], 'align': b.get('align', 'center'),
                     'color': b['color'] if M.full(M.INTRO_COLOR_RE, b.get('color')) else '#ffffff',
                     'size': b['fontSize'] if M.is_int(b.get('fontSize')) else M.INTRO_DEF['fontSize'],
                     'a': intro_alpha(g, max(local, g['total']) if final else local)}
    elif k == 'movie':
        if not final:                      # 场景结束时影片已经放完，不再显示
            S['text'] = {'kind': 'movie', 'movie': b.get('movie'), 'bid': b['id'], 'skippable': b.get('skippable') is True,
                         'local': local}
    elif k == 'ed':
        d = M.ed_dur_of(b)
        S['text'] = {'kind': 'ed', 'image': b.get('image'), 'mode': 'scroll' if b.get('mode') == 'scroll' else 'still',
                     'p': 1.0 if final else M.clamp(local / d, 0.0, 1.0)}
    elif k == 'choice':
        cs = P.choice_segs(b, B.max_a, picks)
        t0, t1 = cs['menu_at'], cs['menu_at'] + M.CHOICE_MENU_MS
        if final:
            seg = ('line', cs['lines'][-1]) if cs['lines'] else ('menu', None)
        elif local < t0:
            seg = ('prompt', None)
        elif local < t1:
            seg = ('menu', None)
        else:
            seg = next((('line', x) for x in cs['lines'] if x[1] <= local < x[2]), ('line', cs['lines'][-1]) if cs['lines'] else ('menu', None))
        if seg[0] == 'prompt':
            S['text'] = {'kind': 'line', 'speaker': 'narration', 'text': b.get('prompt', ''), 'shown': int(local // TYPE_MS), 'waiting': False}
        elif seg[0] == 'menu':
            S['text'] = {'kind': 'choice', 'prompt': b.get('prompt', ''), 'options': [o.get('label', '') for o in b.get('options', [])],
                         'pick': P.pick_of(b, picks) if b.get('options') else -1}
        else:
            ln, s0, s1 = seg[1]
            S['text'] = {'kind': 'line', 'speaker': ln['speaker'], 'text': ln['text'],
                         'shown': len(ln['text']) if final else int((local - s0) // TYPE_MS), 'waiting': final}


def state_at(P, sc, picks, t, T=None, ctx=None):
    """每条原作试演路线只保留少量已完成的节拍快照。当前帧始终在独立状态上计算。"""
    T = T or P.timing(sc, picks)
    cache = None
    start = 0
    if P.data.get('originalHcb') and T.beats:
        if not hasattr(T, '_replayable'):
            # Sway and continuous cameras also sample the live clock on earlier beats.
            T._replayable = not any(a['type'] == 'sway' or M.intro_camera_from(a)
                                    for B in T.beats for a in B.b['actions'])
        if T._replayable:
            clk = (ctx or {}).get('clk')
            key = (id(P), id(sc), tuple(sorted(picks.items())),
                   tuple((h['t'], h['ms']) for h in clk['hold']) if clk else None)
            if getattr(T, '_frame_key', None) != key:
                T._frame_key, T._frames = key, {}
            cache = T._frames
            pos = bisect_right(T.beats, t, key=lambda beat: beat.end)
            start = max((i for i in cache if i <= pos), default=0)
    S = copy.deepcopy(cache[start]) if start else initial_state(P, sc)
    for i in range(start, len(T.beats)):
        B = T.beats[i]
        if t < B.start:
            break
        local, done = t - B.start, t >= B.end
        apply_beat(P, S, B, local, done, sc, ctx)
        if done and cache is not None and (i+1 == pos or (i+1) % 16 == 0):
            if len(cache) >= 64:
                del cache[next(iter(cache))]
            cache[i+1] = copy.deepcopy(S)
        if not done:
            fill_text(P, S, B, local, False, picks)
            P.apply_portrait_mask(sc, B.b, S)
            return S
    if T.beats and t >= T.total:
        last = T.beats[-1]
        fill_text(P, S, last, last.dur, True, picks)
        S['bi'] = last.i
        P.apply_portrait_mask(sc, last.b, S)
    return S


def state_after(P, sc, picks, i, T=None):
    """第 i 个节拍完成后的状态（i＝−1 为开场），与 state_at 共用 apply_beat。"""
    S = initial_state(P, sc)
    T = T or P.timing(sc, picks)
    for B in T.beats:
        if B.i > i:
            break
        apply_beat(P, S, B, B.dur, True, sc)
        if B.i == i:
            P.apply_portrait_mask(sc, B.b, S)
    return S


def beat_at(T, t):
    if not T.beats or t < 0:
        return None
    for B in T.beats:
        if B.start <= t < B.end:
            return B
    return T.beats[-1] if t >= T.total else None


def missing(b):
    """影片 / ED 还没选内容：试演停在这一拍（不拿说明卡片当作已经播过）。"""
    if b['kind'] == 'movie' and not M.is_obj(b.get('movie')):
        return 'OP 影片还没选影片'
    if b['kind'] == 'ed' and not b.get('image'):
        return '图片字幕 ED 还没选图片'
    return ''


def movie_key(b):
    m = b.get('movie')
    return f'{m["source"]}|{m["resource"]}|{m["file_identity"]}' if M.is_obj(m) and not M.mv_ref_problem(m) else ''


def test_route(q, vals):
    """同现行 Studio 的 testRoute：按试演中的路线标记判断条件。"""
    a, b = vals.get(q.get('variable')), q.get('value')
    try:
        return {'eq': a == b, 'ne': a != b, 'gt': a > b, 'ge': a >= b, 'lt': a < b, 'le': a <= b}.get(q.get('op'), False)
    except TypeError:
        return False


TX_HOW = {'cut': '直切', 'black': '黑场', 'white': '白场', 'dissolve': '溶解', 'mask': '原作遮罩'}


# ---------------------------------------------------------------- 试演时钟
class PlaybackController(QObject):
    """试演的时钟与停顿。只计算「时间轴上的时刻」与该时刻的舞台状态；不改工程、不进撤销记录、不算修改。
    changed()：时刻 / 状态变了，调用方按 self.t、self.S、self.status 重画舞台与时间轴。
    第三十三阶段：选项菜单等玩家选（choose）、引言等点击、OP 影片按影片的播放位置推进（movie＝desktop_movie_playback.MoviePlayer）、
    ED 按设定时长静止 / 滚动。玩家的选择只改这里的 picks（路线），不写工程。
    第三十四阶段：持续运动按时钟叠加（等待点击 / 配音时继续，暂停冻结）；连播（auto_next）按出口进入下一个场景（entered(场景 ID)），
    衔接画面由同一个时钟推进；路线标记是试演状态（vals），每次进入场景里每拍 / 每个选项的变化只执行一次。
    离开场景（自动连播或点出口选项）前都先问 can_leave；不能离开时出口选项留在画面上，不执行它的变化。"""
    changed = Signal()
    snow_frame = Signal(float)
    entered = Signal(str)       # 连播进入了另一个场景（先于这一帧的 changed）

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(FRAME_MS)
        self.timer.timeout.connect(self._tick)
        self.clock = QElapsedTimer()
        self.images = None          # images(S) → ('ok' | 'wait' | 'err', 原因)；没有＝不检查图像
        self.prefetch = None        # prefetch(list[S])：小范围预读（当前拍与下一拍结束时）
        self.nod_factor = None      # nod_factor() → 输出目标的 script_y_factor 或 None（点头的原作脚本单位换算）
        # 第二十五阶段：试演声音（desktop_audio）。voice_wait(B)＝这一拍的人声还在放（自动播放时停在拍尾等它）；voice_skip()＝跳过这一句
        self.voice_wait = None
        self.voice_skip = None
        self.movie = None           # 第三十三阶段：影片播放器（begin / pause / release / state / position / why / duration / key）
        self.movie_why = None       # movie_why(b) → 不能播放影片的原因（后端没有影片文件接口等）；'' ＝可以
        self.can_leave = None       # 第三十四阶段：can_leave() → 不能离开这个场景的原因（右栏有未记入的修改）；'' ＝可以
        self.stop_at_click = False
        self.auto_next = False      # 第三十四阶段：连播（只属于本次会话）
        self.vals, self.visit, self.fx_done, self.fx_t = None, 0, set(), -0.5
        self._reset()

    @property
    def resumable(self):
        """暂停后什么都没变（可以原地继续）；拖动定位 / 停下后为 False。"""
        return self._resume_key is not None

    def _reset(self):
        self.P = self.sc = self.T = None
        self.picks = {}
        self.active = False         # 有试演画面（播放中或暂停 / 拖动后的画面）
        self.playing = False
        self.hold = None            # None / 'click' / 'voice' / 'loading' / 'choice' / 'intro' / 'movie' / 'exit'
        self.held_beat = None
        self.wait_beat = None       # 正在等的选项 / 引言 / 影片节拍
        self.intro_passed = None    # 已经点击继续过的引言（这一次播放里不再等）
        self.skip_beat = None       # 影片没能播放而停下的节拍（可以「跳过这一拍」）
        self.sway_log = []          # 持续运动的等待记录 [{t, ms}]：台词 / 引言等点击、等配音时运动照常（明确暂停不记）
        self.tx = None              # 连播的衔接画面 {type, dur, to, note, phase, el}
        self.exit_pending = False   # 停在场景结尾的出口选项（暂停后继续时再等）
        self.t = 0.0
        self.S = None
        self.status = ''
        self.message = ''
        self._resume_key = None
        self._prefetched = set()
        self.timer.stop()
        self._release_movie()

    def _release_movie(self):
        if getattr(self, 'movie', None) is not None:
            self.movie.release()

    # ---- 场景
    def attach(self, P, sc, picks):
        """开始一次新的试演（从空闲）：当前场景、展开的分支；路线标记回到初始值。"""
        self.stop()
        self.P, self.sc, self.picks = P, sc, dict(picks)
        self.T = P.timing(sc, self.picks)
        self._route_reset()

    @property
    def total(self):
        return self.T.total if self.T else 0

    def _key(self):
        return (self.sc['id'] if self.sc else None, tuple(sorted(self.picks.items())), self.t)

    def _state(self, t):
        return state_at(self.P, self.sc, self.picks, t, self.T,
                        {'nod_factor': self.nod_factor() if callable(self.nod_factor) else None,
                         'clk': {'t': t, 'hold': self.sway_log}})

    def _decorate(self):
        """试演中的选项菜单：不预先标出任何一项；只有停在菜单等选择时才可以点。"""
        T = self.S.get('text') if self.S else None
        if T and T.get('kind') == 'choice':
            T['pick'] = -1
            T['live'] = bool(self.playing and self.hold == ('exit' if T.get('exit') else 'choice'))
        elif T and T.get('kind') == 'movie' and self.skip_beat and T.get('bid') == self.skip_beat:
            T['note'] = self.message                       # 影片没能播放而停下：画面上写明，不当作播过

    def _set(self, t, status, message=''):
        self.t = M.clamp(t, 0.0, float(self.total))
        self.S = self._exit_state() if self.exit_pending else self._state(self.t)
        self.status, self.message = status, message
        self._decorate()
        self.changed.emit()

    def _block_at(self, t):
        """在时刻 t 不能试演的原因：还没选内容的影片 / ED。"""
        B = beat_at(self.T, t)
        why = missing(B.b) if B is not None else ''
        return f'节拍 {B.lab}：{why}，试演停在这一拍' if why else ''

    # ---- 路线标记（试演状态：不写工程、不进撤销）
    def _route_reset(self):
        self.vals, self.fx_done, self.fx_t = None, set(), self.t - 0.5
        self.visit += 1

    def route_vals(self):
        """此刻的路线标记（同 routeVals：没有的 / 类型不对的取工程初始值；工程里没有的标记去掉）。"""
        V = self.P.variables if self.P else {}
        self.vals = {k: x for k, x in (self.vals or {}).items() if k in V}
        for k, v in V.items():
            x = self.vals.get(k)
            ok = isinstance(x, bool) if v.get('type') == 'bool' else (M.is_int(x) and not isinstance(x, bool))
            if k not in self.vals or not ok:
                self.vals[k] = v.get('initial')
        return self.vals

    def _run_fx(self, key, fx):
        """执行一组路线标记变化（同 runFx：按顺序；整数增减超出范围停在边界）。同一次进入场景里同一个 key 只执行一次。"""
        if not isinstance(fx, list) or not fx or (self.visit, key) in self.fx_done:
            return
        self.fx_done.add((self.visit, key))
        vals = self.route_vals()
        for e in fx:
            v = self.P.variables.get(e.get('variable')) if M.is_obj(e) else None
            if not v:
                continue
            if e.get('op') == 'add' and v.get('type') == 'int':
                cur = vals.get(e['variable'], v.get('initial'))
                vals[e['variable']] = int(M.clamp((cur if M.is_num(cur) else 0) + e.get('value', 0), M.VAR_INT_MIN, M.VAR_INT_MAX))
            else:
                vals[e['variable']] = e.get('value')

    def _fx_to(self, t):
        """播放经过的节拍（开始时刻在 (fx_t, t] 内）：执行节拍的路线标记变化。"""
        if t > self.fx_t:
            for B in self.T.beats:
                if self.fx_t < B.start <= t and isinstance(B.b.get('effects'), list):
                    self._run_fx(('b', B.b['id']), B.b['effects'])
            self.fx_t = t

    # ---- 操作
    def start(self, sel_beat_id=None):
        """播放：暂停后什么都没变＝原地继续；播完＝从头；选中节拍（静止画面）＝从该拍开头。"""
        if not self.T or not self.T.beats:
            self._set(0, 'stopped', '这个场景还没有节拍')
            return False
        if self.active and self.tx is not None and not self.playing:    # 衔接中暂停：接着衔接
            self.playing = True
            self._resume_key = None
            self.clock.start()
            self.timer.start()
            self._tx_step(0)
            return True
        # 真的播完（或定位到场景最末尾）才从头；暂停 / 拖动 / 停下后从当前位置继续——末拍是还没放完的影片
        # （播放头停在拍尾 total−1 等影片）、末尾很短的引言在等点击、场景结尾的出口选项也一样，不按「接近结尾」判断
        ended = self.status == 'ended' or (self.t >= self.total and not self.exit_pending)
        if not (self.active and not ended):
            B0 = self.T.by_id.get(sel_beat_id) if sel_beat_id else None
            self.t = 0.0 if (self.active and ended) or not B0 else float(B0.start)
            if self.active:                                  # 播完后再播放＝新的一次：路线标记回到初始值
                self._route_reset()
            self.fx_t = self.t - 0.5
            self.sway_log = []
        why = self._block_at(self.t)
        if why:
            self.active = True
            self.playing = False
            self._set(self.t, 'stopped', why)
            return False
        self.active, self.playing, self.hold, self.held_beat = True, True, None, None
        self.skip_beat = None
        self._resume_key = None
        self._prefetched = set()
        self._set(self.t, 'playing')
        self._prefetch_around()
        self.clock.start()
        self.timer.start()
        return True

    def pause(self, message='已暂停'):
        if not self.playing:
            return
        self.timer.stop()
        if self.hold == 'movie' and self.movie is not None:
            self.movie.pause()                    # 影片停在原处；继续时从这里接着放
        self.playing, self.hold = False, None     # 选项 / 引言 / 出口选项的等待不算等过：继续后到那里再等
        self._resume_key = self._key()
        if self.tx is not None:
            self.status, self.message = 'paused', message
            self.changed.emit()                   # 衔接中：画面停在这一刻（不重算成别的画面）
            return
        self._set(self.t, 'paused', message)

    def stop(self, emit=True):
        """回到空闲：停止计时，舞台回到选中节拍的静止画面（由调用方重画）。"""
        was = self.active
        self.timer.stop()
        self._release_movie()
        self.active = self.playing = False
        self.hold = self.held_beat = self.wait_beat = self.intro_passed = self.skip_beat = self.tx = None
        self.exit_pending = False
        self.sway_log = []
        self.S, self.status, self.message, self._resume_key = None, '', '', None
        if was and emit:
            self.changed.emit()

    def seek(self, t):
        """拖动 / 点击时间尺：先停下，画面是该时刻的中间状态（路线标记不变；定位后再经过的节拍不重复执行）。"""
        if not self.T:
            return
        self.timer.stop()
        self._release_movie()
        self.active, self.playing, self.hold, self.held_beat = True, False, None, None
        self.wait_beat = self.intro_passed = self.skip_beat = self.tx = None
        self.exit_pending = False
        self.sway_log = []
        self._resume_key = None
        self.fx_t = M.clamp(t, 0.0, float(self.total)) - 0.5
        self._set(t, 'paused', '已定位（拖动时间尺）')

    def from_start(self):
        """从这个场景开头重新试演：路线标记回到初始值。"""
        if not self.T:
            return False
        self.timer.stop()
        self._release_movie()
        self.active, self.playing, self.t = True, False, 0.0
        self.wait_beat = self.intro_passed = self.skip_beat = self.tx = None
        self.exit_pending = False
        self.sway_log = []
        self._resume_key = None
        self._route_reset()
        return self.start()

    def release(self):
        """等待点击时：点击舞台 / 空格 / 播放键＝继续（引言之后淡出）。等配音时：点击＝跳过这一句剩下的人声。"""
        if self.playing and self.hold in ('click', 'voice', 'intro'):
            if self.hold == 'voice' and callable(self.voice_skip):
                self.voice_skip()
            if self.hold == 'intro':
                self.intro_passed, self.wait_beat = self.wait_beat, None
            self.hold = None
            self.clock.restart()
            self._set(self.t, 'playing')
            return True
        return False

    def toggle(self, sel_beat_id=None):
        if self.playing:
            if self.hold in ('click', 'intro'):
                return self.release()
            self.pause()
            return False
        return self.start(sel_beat_id)

    def choose(self, k):
        """停在选项菜单时玩家选第 k 项：只改试演路线（picks），从菜单结束处接着放这一项（分支 / 旧格式的台词）；
        执行这一项的路线标记变化。停在场景结尾的出口选项时：执行这一项的变化，按它的去向连播。
        出口选项先问 can_leave：不能离开就停在出口菜单、写明原因，不执行变化。
        返回 (选项节拍 ID, k) / ('exit', k)；不在等选择 / 选项不存在 / 不能离开这个场景＝None。"""
        if self.playing and self.hold == 'exit':
            opts = (self.sc.get('exit') or {}).get('options') or []
            if not 0 <= k < len(opts) or not M.is_obj(opts[k]):
                return None
            o = opts[k]
            why = self.can_leave() if callable(self.can_leave) else ''
            if why:   # 不能离开（右栏有未记入的修改）：留在这个场景的出口菜单，不执行变化、不换场景，草稿不动
                self.message = f'没有离开这个场景：{why}'
                self.changed.emit()
                return None
            self.hold, self.exit_pending = None, False
            self._run_fx(('x', self.sc['id']), o.get('effects'))
            self.clock.restart()
            self._go(o.get('target'), f'（选择了「{M.trunc(str(o.get("label", "")), 16)}」）')
            return 'exit', k
        if not (self.playing and self.hold == 'choice'):
            return None
        B = self.T.by_id.get(self.wait_beat)
        opts = B.b.get('options') if B is not None and B.b.get('kind') == 'choice' else None
        if not isinstance(opts, list) or not 0 <= k < len(opts):
            return None
        cid = B.b['id']
        self.picks[cid] = k
        self.T = self.P.timing(self.sc, self.picks)
        B2 = self.T.by_id.get(cid)
        self.hold = self.wait_beat = None
        self._resume_key = None
        self._prefetched = set()
        self.sway_log = []
        self.clock.restart()
        if M.is_obj(opts[k]):
            self._run_fx(('o', cid), opts[k].get('effects'))
        lab = opts[k].get('label', '') if M.is_obj(opts[k]) else ''
        self._set(B2.menu_at + M.CHOICE_MENU_MS, 'playing', f'选择了「{M.trunc(str(lab), 16)}」')
        self._fx_to(self.t)
        return cid, k

    def can_skip(self):
        """舞台上的「跳过影片」（可跳过的影片放映中）/「跳过这一拍」（影片没能播放而停在这一拍）。"""
        if self.playing and self.hold == 'movie':
            B = self.T.by_id.get(self.wait_beat)
            return 'skip' if B is not None and B.b.get('skippable') is True else ''
        if not self.playing and self.active and self.skip_beat:
            B = beat_at(self.T, self.t)
            return 'pass' if B is not None and B.b['id'] == self.skip_beat else ''
        return ''

    def skip(self):
        kind = self.can_skip()
        if kind == 'skip':
            self._movie_advance(self.T.by_id[self.wait_beat], '已跳过影片，进入下一拍')
            return True
        if kind == 'pass':
            B = self.T.by_id.get(self.skip_beat)
            self.skip_beat = None
            self.t = float(B.end)
            self.playing, self.hold, self._resume_key = True, None, None
            self.clock.start()
            self.timer.start()
            if self.t >= self.total:
                self._fx_to(self.t)
                self._at_end('影片没有播放；')
            else:
                self._set(self.t, 'playing', '影片没有播放；已跳过这一拍')
                self._fx_to(self.t)
            return True
        return False

    # ---- 场景结尾：结束 / 出口选项 / 按出口连播（第三十四阶段）
    def _ended(self, msg):
        self.timer.stop()
        self.playing, self.hold, self.exit_pending, self.tx = False, None, False, None
        self._resume_key = None
        self._set(self.total, 'ended', msg)

    def _exit_state(self):
        S = self._state(self.total)
        ex = self.sc.get('exit') or {}
        S['text'] = {'kind': 'choice', 'exit': True, 'prompt': ex.get('prompt', ''), 'pick': -1,
                     'options': [o.get('label', '') if M.is_obj(o) else '' for o in ex.get('options') or []]}
        return S

    def _at_end(self, lead=''):
        """场景播完：连播关＝停在结尾；连播开＝按出口（同现行 Studio 的 followExit）。停下后再按播放＝从这个场景开头。"""
        if not self.auto_next:
            self._ended(lead + '播完：停在场景结尾（不自动进入下一场景）')
            return
        why = self.can_leave() if callable(self.can_leave) else ''
        if why:
            self._ended(f'{lead}连播没有继续：{why}')
            return
        ex = self.sc.get('exit') or {}
        ty, note, to = ex.get('type'), '', None
        if ty == 'choice':
            if not ex.get('options'):
                self._ended(f'{lead}场景结尾的选项是空的：连播停在这里')
                return
            self.hold, self.exit_pending = 'exit', True
            self.t = float(self.total)
            self.S = self._exit_state()
            self.status, self.message = 'choice', '场景结尾的选项 · 点击画面上的一项继续'
            self._decorate()
            self.changed.emit()
            return
        if ty == 'condition':
            q = ex.get('test') if M.is_obj(ex.get('test')) else {}
            if q.get('variable') not in self.P.variables:
                self._ended(f'{lead}出口条件用的路线标记不存在：连播停在这里')
                return
            ok = test_route(q, self.route_vals())
            to, note = (ex.get('then') if ok else ex.get('else')), f'（条件 {self.P.test_text(q)}：{"满足" if ok else "不满足"}）'
        elif ty == 'jump':
            to = ex.get('target')
        elif ty == 'next':
            ch, i = self.P.scene_pos(self.sc['id'])
            to = ch['scenes'][i + 1] if ch and i + 1 < len(ch['scenes']) else None
            if to is None:
                self._ended(lead + '播完：本章最后一个场景（顺序进入＝章节结束，不自动进入下一章）')
                return
        else:
            self._ended(lead + '播完：章节结束')
            return
        self._go(to, note)

    def _go(self, to, note):
        """按这个场景出口的衔接设置进入 to（没有设置＝黑场 800 ms）。衔接由试演时钟推进，没有另外的定时器。"""
        if not M.is_str(to) or to not in self.P.scenes:
            self._ended('出口的去向场景不存在（参照断开）：连播停在这里')
            return
        tr, _ = self.P.tx_of(self.sc.get('exit'))
        ty = tr.get('type') if tr.get('type') in TX_HOW else 'black'
        if ty == 'cut':
            self._enter(to, note)
            return
        self.tx = {'type': ty, 'dur': max(1, int(tr.get('duration_ms') or 0)), 'to': to, 'note': note, 'mask': tr.get('mask'),
                   'phase': 'swap' if ty == 'dissolve' else 'out', 'el': 0.0}
        self._tx_step(0)

    def _tx_step(self, dt):
        x = self.tx
        x['el'] += dt
        to_title = M.trunc(self.P.scenes[x['to']].get('title') or x['to'], 14)
        msg = f'连播 · 衔接：{TX_HOW[x["type"]]} {x["dur"]} ms → 「{to_title}」'
        if x['phase'] == 'swap':                          # 溶解：先进入新场景，旧画面由舞台淡出（主窗口在 entered 时留下旧画面）
            x['phase'], x['el'] = 'in', 0.0
            self._enter(x['to'], x['note'], keep_tx=True)
            if self.tx is None:
                return
        if x['phase'] == 'out':
            hold = M.clamp(x['dur'], 300, 1500) if x['type'] == 'mask' else x['dur']
            if x['el'] < hold:
                S = self._state(self.total)
                if x['type'] in ('black', 'white'):
                    S['cover'] = {'color': '#fff' if x['type'] == 'white' else '#000', 'a': max(S['cover']['a'], x['el'] / hold)}
                else:
                    S.setdefault('notes', []).append(f'原作遮罩「{x.get("mask")}」：预览不模拟，接着直接切换')
                self.S, self.status, self.message = S, 'playing', msg
                self.changed.emit()
                return
            if x['type'] == 'mask':                       # 原作遮罩不模拟：说明之后直接切换
                self.tx = None
                self._enter(x['to'], x['note'])
                return
            x['phase'], x['el'] = 'in', 0.0
            self._enter(x['to'], x['note'], keep_tx=True)
            if self.tx is None:
                return
        # Start the reveal clock only when the incoming scene can be drawn.
        S = self._state(0.0)
        if not x.get('ready') and self.images:
            st, why = self.images(S)
            if st == 'err':
                self.timer.stop()
                self.playing, self.tx = False, None
                self._set(0.0, 'stopped', f'连播所需图像读取失败：{why}')
                return
            if st == 'wait':
                x['el'] = 0.0
                msg = '正在读取下一场景的图像…'
            else:
                x['ready'] = True
        p = min(1.0, x['el'] / x['dur'])
        if p >= 1:
            self.tx = None
            self.clock.restart()
            self._set(0.0, 'playing', f'连播：进入「{to_title}」{x["note"]}')
            return
        if x['type'] in ('black', 'white'):
            S['cover'] = {'color': '#fff' if x['type'] == 'white' else '#000', 'a': max(S['cover']['a'], 1 - p)}
        else:
            S['xfade'] = 1 - p
        self.S, self.status, self.message = S, 'playing', msg
        self.changed.emit()

    def _enter(self, to, note, keep_tx=False):
        """连播进入场景 to（同现行 Studio 的 enterScene）：从开头放；路线标记保留；影片释放；界面由 entered 同步。"""
        self._release_movie()
        self.sc = self.P.scenes[to]
        self.T = self.P.timing(self.sc, self.picks)
        self.t = 0.0
        self.hold = self.held_beat = self.wait_beat = self.intro_passed = self.skip_beat = None
        self.exit_pending = False
        if not keep_tx:
            self.tx = None
        self.sway_log = []
        self.visit += 1
        self.fx_t = -0.5
        self._prefetched = set()
        self._resume_key = None
        self.entered.emit(to)
        if not self.T.beats:
            self._ended(f'场景「{M.trunc(self.sc.get("title") or to, 14)}」还没有节拍：连播停在这里')
            return
        self._fx_to(0.0)
        self.clock.restart()
        if self.tx is None:
            self._set(0.0, 'playing', f'连播：进入「{M.trunc(self.sc.get("title") or to, 14)}」{note}')

    # ---- 影片
    def _movie_msg(self, B):
        mv = self.movie
        d = mv.duration if mv is not None else 0
        s = '影片放映中' + (' · 可以跳过' if B.b.get('skippable') is True else '')
        if d and abs(d - B.dur) > 500:
            s += f' · 影片 {M.fmt_ms(d)}、工程时长 {M.fmt_ms(B.dur)}：按影片实际长度放完再继续'
        return s

    def _movie_begin(self, B):
        why = self.movie_why(B.b) if callable(self.movie_why) else ''
        if not why and self.movie is None:
            why = '没有影片播放器'
        if not why:
            why = self.movie.begin(B.b.get('movie'), self.t - B.start)
        return why

    def _movie_halt(self, B, why):
        self._release_movie()
        self.timer.stop()
        self.playing, self.hold, self.wait_beat = False, None, None
        self.skip_beat = B.b['id'] if B is not None else None
        self._resume_key = None
        self._set(self.t, 'stopped', f'{why}：影片没有播放，试演停在这一拍（按「播放」重试，或点「跳过这一拍」）')

    def _movie_advance(self, B, note=''):
        self._release_movie()
        self.hold = self.wait_beat = None
        self.clock.restart()
        if B.end >= self.total:
            self.t = float(self.total)
            self._fx_to(self.t)
            self._at_end()
            return
        self._set(float(B.end), 'playing', note)
        self._fx_to(self.t)

    def _movie_step(self):
        B = self.T.by_id.get(self.wait_beat)
        mv = self.movie
        if B is None or B.b['kind'] != 'movie' or mv is None or not mv.key or mv.key != movie_key(B.b):
            self._movie_halt(B, '影片在试演中被更换或停下')
            return
        if mv.state == 'error':
            self._movie_halt(B, mv.why or '影片不能播放')
            return
        if mv.state == 'ended':
            self._movie_advance(B)
            return
        if mv.state == 'playing':
            self.t = max(self.t, M.clamp(B.start + mv.position(), B.start, B.end - 1))   # 影片还没跳到要求的位置时不往回跳
            status, msg = 'playing', self._movie_msg(B)
        else:
            status, msg = 'loading', '正在读取影片…'
        self.S = self._state(self.t)
        self.status, self.message = status, msg
        self._fx_to(self.t)
        self.changed.emit()

    # ---- 时钟
    def _prefetch_around(self):
        """当前拍与下一拍结束时需要的图像先请求（只这两拍，不读整个素材库）。"""
        if not self.prefetch:
            return
        B = beat_at(self.T, self.t)
        if B is None or B.i in self._prefetched:
            return
        self._prefetched.add(B.i)
        states = []
        for x in self.T.beats[B.i:B.i+2]:
            # Short-lived flashes, old expressions and masks may already be gone at beat end.
            if x.b['actions'] or x.b.get('method') == 'mask':
                states.append(self._state(x.start))
            states.append(self._state(max(x.start, x.end - 1)))
        self.prefetch(states)

    def _sway_wait(self, dt):
        """台词 / 引言等点击、等配音：时间轴不动，持续运动照常进行（记下等待时长；明确暂停不经过这里）。"""
        L = self.sway_log
        if L and L[-1]['t'] == self.t:
            L[-1]['ms'] += dt
        else:
            L.append({'t': self.t, 'ms': dt})
        if not self.S:
            return
        fx = self.S.get('actorFx')
        effects = self.S.get('stageFx', {})
        if (self.S.get('sway') or self.S.get('introCam') or (fx and not fx['p'].get('loop'))
                or any(k in M.TRANSIENT_EFFECTS for k in effects)):
            self.S = self._state(self.t)
            self._decorate()
            self.changed.emit()
            return
        snow = self.S.get('particle')
        if snow and M.particle_preview(self.P, snow.get('preset')):
            snow['ms'] = snow.get('ms', self.t) + dt
            if not fx and not effects:
                self.snow_frame.emit(snow['ms'])
        if effects:
            self.S['stageFx'] = {k: dict(v, ms=v.get('ms', 0) + dt) for k, v in effects.items()}
        if fx:
            # A looping overlay only needs its clock advanced while the line is held.
            self.S['actorFx'] = dict(fx, ms=fx.get('ms', 0) + dt)
        if fx or effects:
            self.changed.emit()

    def _tick(self):
        if not self.playing:
            self.timer.stop()
            return
        snow = (self.S or {}).get('particle') or {}
        interval = 16 if snow and M.particle_preview(self.P, snow.get('preset')) else FRAME_MS
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        dt = min(MAX_STEP_MS, self.clock.restart())
        if self.tx is not None:                            # 连播的衔接画面：同一个时钟推进
            self._tx_step(dt)
            return
        if self.hold in ('click', 'intro'):
            self._sway_wait(dt)
            return
        if self.hold in ('choice', 'exit'):
            return
        if self.hold == 'movie':                          # 影片放映中：按影片的播放位置推进，播完才进入下一拍
            self._movie_step()
            return
        if self.hold == 'voice':                         # 等这一句人声放完（放完 / 失败 / 超时 / 跳过后接着走）
            B = beat_at(self.T, self.t)
            if B is not None and callable(self.voice_wait) and self.voice_wait(B):
                self._sway_wait(dt)
                return
            self.hold = None
        nt = self.t + dt
        T = self.T
        # 还没选内容的影片 / ED：停在那一拍开头，写明原因
        stop_t, why = None, ''
        for B in T.beats:
            if B.start > self.t and B.start <= nt:
                w = missing(B.b)
                if w:
                    stop_t, why = B.start, f'节拍 {B.lab}：{w}，试演停在这一拍开头'
                    break
        if stop_t is not None:
            nt = stop_t
        wait, wait_B = None, None
        if stop_t is None:
            # 选项：到菜单就停下等玩家选（不自动选择、不按时间继续；与「台词后等待点击」无关）
            CB = next((B for B in (beat_at(T, self.t), beat_at(T, nt)) if B is not None and B.b['kind'] == 'choice'
                       and B.menu_at is not None and self.t < B.menu_at + M.CHOICE_MENU_MS and nt >= B.menu_at), None)
            if CB is not None:
                nt, wait, wait_B = max(self.t, CB.menu_at), 'choice', CB
        if stop_t is None and wait is None:
            # 引言「等玩家点击」：停在停留结束处（文字完全显示）；很短的引言也不会被一帧跳过
            IB = next((B for B in T.beats if B.b['kind'] == 'intro' and B.click is not None and self.intro_passed != B.b['id']
                       and B.end > self.t and B.start <= nt and self.t <= intro_hold_at(B) <= nt), None)
            if IB is not None:
                nt, wait, wait_B = intro_hold_at(IB), 'intro', IB
        # 台词后等待点击（同现行 Studio：在预计点击处停下，继续后仍未完成的动作播完才进入下一拍）。
        # 这里只记下候选；等图像确认、时刻真正前进到那里时才算「已经等过」（图像等待 / 失败时不消耗这次等待）
        click_beat = None
        if self.stop_at_click and stop_t is None and wait is None:
            B = beat_at(T, self.t)
            if B and B.b['kind'] == 'line' and B.click is not None and self.held_beat != B.b['id']:
                at = min(B.click, B.end - 1)
                if self.t <= at <= nt:
                    nt, click_beat = at, B.b['id']
        if stop_t is None and wait is None and click_beat is None:
            # OP 影片：进入影片节拍就不再按时钟前进，改由影片的播放位置推进
            MB = next((B for B in T.beats if B.b['kind'] == 'movie' and B.end > self.t and B.start <= nt), None)
            if MB is not None:
                nt, wait, wait_B = max(self.t, MB.start), 'movie', MB
        # 自动播放（不等点击）：这一拍台词的人声还没放完，就停在拍尾等它（同现行 Studio 的 apVoiceHold）
        voice_beat = None
        if not self.stop_at_click and stop_t is None and wait is None and callable(self.voice_wait):
            B = beat_at(T, self.t)
            if B and B.b['kind'] == 'line' and self.t <= B.end - 1 <= nt and self.voice_wait(B):
                nt, voice_beat = B.end - 1, B.b['id']
        nt = min(nt, float(self.total))
        S = self._state(nt)
        if self.images:
            st, img_why = self.images(S)
            if st == 'wait':                                # 图像还没读好（含 ED 图片、背景模糊图）：时钟不前进（只等，不跳过）
                if self.hold != 'loading':
                    self.hold = 'loading'
                    self.status, self.message = 'loading', '正在读取需要的原作图像…（读好后继续）'
                    self.changed.emit()
                return
            if st == 'err':
                self.timer.stop()
                self.playing, self.hold = False, None
                self._resume_key = self._key()
                self._set(self.t, 'stopped', f'需要的原作图像读不到：{img_why}。可以点「重新读取图像」后再播放')
                return
        self.hold = None
        self.t, self.S = nt, S
        self._fx_to(self.t)
        if click_beat is not None:
            self.held_beat = click_beat                     # 时刻确实到了点击处：这一句的等待从现在开始
        self._prefetch_around()
        if stop_t is not None:
            self.timer.stop()
            self.playing = False
            self._resume_key = None
            self.status, self.message = 'stopped', why
        elif wait == 'choice':
            self.hold, self.wait_beat = 'choice', wait_B.b['id']
            self.status, self.message = 'choice', '等待选择 · 点击画面上的选项继续'
        elif wait == 'intro':
            self.hold, self.wait_beat = 'intro', wait_B.b['id']
            self.status, self.message = 'hold', '引言等待点击 · 点击舞台或按空格继续'
        elif wait == 'movie':
            self.hold, self.wait_beat = 'movie', wait_B.b['id']
            why = self._movie_begin(wait_B)
            if why:
                self._movie_halt(wait_B, why)
                return
            self.status, self.message = 'loading', '正在读取影片…'
        elif click_beat is not None:
            self.hold = 'click'
            self.status, self.message = 'hold', '等待点击 · 点击舞台或按空格继续'
        elif voice_beat is not None:
            self.hold = 'voice'
            self.status, self.message = 'voice', '等这一句配音放完 · 点击舞台或按空格跳过'
        elif self.t >= self.total:
            self._at_end()
            return
        else:
            self.status, self.message = 'playing', ''
        self._decorate()
        self.changed.emit()

    def shutdown(self):
        self.timer.stop()
        self._reset()

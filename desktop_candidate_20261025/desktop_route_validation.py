# -*- coding: utf-8 -*-
"""第十五阶段：节拍整理（上移 / 下移 / 删除）的动作检查覆盖场景里所有能走到的分支路线，不只时间轴展开的那一条。

・路线＝从场景开头按 Project.route 的规则一直走到结束的一条路：选项的出口 merge.type=end 在那里结束，明确的 merge.target
  跳过中间的节拍，走不到的选项不算，分支里结束的路线也算，回到共用节拍时接着用这条路线走过来的舞台状态（不重置）。
・只列出实际走得到的组合：沿着路线遇到第一个还没决定的选项才分开，后面的选项在各自的路线上再分；不做所有选项的直积。
・每条路线用现有的 beat_problems / apply_beat / timing 检查（与 desktop_actions.route_problems 相同的走法）；不另写动作规则。
  各条路线在分开之前的那一段完全相同，只检查一次，分开时复制舞台状态（不省略任何一条路线上的任何一拍）。
・「新增的问题」按同一条路线比较改前 / 改后：路线用 (选项节拍 ID, 分支 track_id) 的集合认定（不用显示编号），
  改后才走得到的路线上的问题全部算新增；不把各条路线的问题合在一起比较（A 路线原有的错误不会盖住 B 路线新出现的同一错误）。
・用私有的 picks 字典逐条检查，不改界面的 picks、选择、草稿、工程、撤销记录、ID 编号；不保存跨调用的缓存
  （同一次菜单里的三个操作共用改前的结果，由调用方传 base）。
・上限（每个场景版本分别计算，改前 / 改后各一次）：可以走到的路线最多 MAX_ROUTES 条，所有路线的节拍数合计最多 MAX_ROUTE_BEATS 拍。
  超过就不能逐条检查 → 调用方拒绝操作并写明原因（不退回只检查展开的路线）。数到超过上限就停止列举。
"""
from __future__ import annotations

import copy

import desktop_actions as A
import desktop_model as M
import desktop_playback as PB

MAX_ROUTES = 64            # 一个场景版本里可以走到的完整路线（从开头到结束）的条数上限
# 编辑时只提醒、不拦下的问题：分支汇合时的粒子不一致（作者要一条一条分支去加同样的粒子，第一条加上时必然暂时不一致）；
# 生成测试副本前由 desktop_particles.export_problem 拦下（同后端 branch_merge_conflict）
SOFT_CODES = ('particle-merge',)
MAX_ROUTE_BEATS = 4000     # 这些路线的节拍数合计上限（同一拍在几条路线上就算几次）


def _tid(o, k):
    """分支的稳定身份：track_id（载入检查保证唯一）；数据里没有时退回 #序号（只在不合格的数据上出现）。"""
    t = o.get('track_id') if M.is_obj(o) else None
    return t if M.is_str(t) and t else f'#{k}'


def list_routes(P, sc, max_routes=MAX_ROUTES, max_beats=MAX_ROUTE_BEATS):
    """场景里能走到的所有路线：{'ok', 'routes': [(决定, picks)], 'count', 'beats', 'why'}。
    决定＝((选项节拍 ID, 选项序号, track_id), …)，按路线上遇到的先后；picks＝只给这条路线用的新字典。
    超过上限＝ok False（数到超过就停）。"""
    routes, beats, stack = [], 0, [()]
    while stack:
        dec = stack.pop()
        picks = {cid: k for cid, k, _ in dec}
        R = P.route(sc, picks)
        c = next((B.b for B in R if M.is_track_choice(B.b) and B.d < M.NEST_WALK and B.b['id'] not in picks), None)
        if c is None:
            routes.append((dec, picks))
            beats += len(R)
            if len(routes) > max_routes or beats > max_beats:
                return {'ok': False, 'routes': [], 'count': len(routes), 'beats': beats,
                        'why': (f'这个场景能走到的分支路线超过 {max_routes} 条' if len(routes) > max_routes else
                                f'这个场景各条分支路线的节拍合计超过 {max_beats} 拍') +
                               '，不能逐条检查所有分支（不只检查展开的那条）'}
            continue
        for k in range(len(c['options']) - 1, -1, -1):     # 倒着压栈 → 按选项顺序检查
            stack.append(dec + ((c['id'], k, _tid(c['options'][k], k)),))
    return {'ok': True, 'routes': routes, 'count': len(routes), 'beats': beats, 'why': ''}


def route_key(dec):
    return frozenset((cid, tid) for cid, _, tid in dec)


def _walk(P, sc, caps):
    """沿路线树走一遍，结果与对每条路线调用 desktop_actions.route_problems 相同（同样的 beat_problems / apply_beat / timing）：
    分开之前的那一段（到选项节拍本身为止）各条路线完全一样，只检查一次；分开时复制舞台状态和已有的问题，各走各的。"""
    out = {}
    stack = [((), 0, PB.initial_state(P, sc), {}, {})]
    while stack:
        dec, start, S, probs, pt = stack.pop()
        picks = {cid: k for cid, k, _ in dec}
        T = P.timing(sc, picks)
        R = T.beats
        c = next((n for n in range(start, len(R)) if M.is_track_choice(R[n].b) and R[n].d < M.NEST_WALK
                  and R[n].b['id'] not in picks), None)
        for B in R[start:len(R) if c is None else c + 1]:
            for p in A.beat_problems(P, sc, picks, B.b, caps, T, S0=S):
                probs.setdefault((p['code'], p['action'], B.b['id']), p['msg'])
            ptx = S.get('particle')                                  # 第二十六阶段：这一拍开始时的粒子（汇合比较用）
            pt.setdefault(B.b['id'], (ptx.get('targetId'), ptx.get('preset')) if ptx else None)
            PB.apply_beat(P, S, B, B.dur, True, sc)
        if c is None:
            out[route_key(dec)] = {'dec': dec, 'picks': picks, 'probs': probs, 'pt': pt}
            continue
        b = R[c].b
        for k in range(len(b['options']) - 1, -1, -1):     # 倒着压栈 → 按选项顺序检查；选项 1 直接接着用原来的状态
            stack.append((dec + ((b['id'], k, _tid(b['options'][k], k)),), c + 1,
                          S if k == 0 else copy.deepcopy(S), probs if k == 0 else dict(probs), pt if k == 0 else dict(pt)))
    return out


def _particle_merge(P, sc, by_route):
    """第二十六阶段：不同路线走到同一拍时粒子状态不同＝分支汇合不一致（同后端 branch_merge_conflict 比较粒子）。
    记在每条走到那里的路线的第一处，原有的不一致照旧算原有。"""
    import desktop_particles as PT
    seen = {}
    for r in by_route.values():
        for bid, st in r['pt'].items():
            seen.setdefault(bid, set()).add(st)
    bad = {bid: s for bid, s in seen.items() if len(s) > 1}
    if not bad:
        return
    for r in by_route.values():
        first = next((bid for bid in r['pt'] if bid in bad), None)
        if first is not None:
            r['probs'].setdefault(('particle-merge', None, first),
                                  f'节拍 {P.beat_label(sc, first)}：{PT.merge_problem(bad[first])}')


def scene_problems(P, sc, caps=None):
    """每条路线上的检查错误：{'ok', 'why', 'count', 'beats', 'by_route': {路线: {'dec', 'picks', 'probs': {(种类, 动作, 节拍): 说明}}}}。
    先只数路线（不检查）；超过上限就不检查，ok False。"""
    L = list_routes(P, sc)
    out = {'ok': L['ok'], 'why': L['why'], 'count': L['count'], 'beats': L['beats'], 'by_route': {}}
    if L['ok']:
        out['by_route'] = _walk(P, sc, caps)
        _particle_merge(P, sc, out['by_route'])
    return out


def soft_new(P, before, after, caps=None):
    """改后才出现的「只提醒」问题（分支汇合的粒子不一致）的第一条说明；没有＝''。"""
    B0, B1 = scene_problems(P, before, caps), scene_problems(P, after, caps)
    if not (B0['ok'] and B1['ok']):
        return ''
    old = {k for r in B0['by_route'].values() for k in r['probs'] if k[0] in SOFT_CODES}
    return next((m for r in B1['by_route'].values() for k, m in r['probs'].items() if k[0] in SOFT_CODES and k not in old), '')


def route_text(P, sc, dec):
    """这条路线上做的选择（中文）：节拍 3 选「…」（选项 2）→ …；没有选项＝''。"""
    parts = []
    for cid, k, _ in dec:
        c = P.beat(sc, cid)
        o = c['options'][k] if c and k < len(c['options']) else {}
        lab = o.get('label') if M.is_str(o.get('label')) else ''
        parts.append(f'节拍 {P.beat_label(sc, cid)} 选{"「" + M.trunc(lab, 12) + "」" if lab else ""}（选项 {k + 1}）')
    return ' → '.join(parts)


def _where(P, sc, picks, dec, beat_id):
    """问题所在的节拍在这条路线上的位置：选项之后的共用节拍 / 分支里。"""
    if not dec:
        return ''
    R = P.route(sc, picks)
    i = next((n for n, B in enumerate(R) if B.b.get('id') == beat_id), -1)
    first = next((n for n, B in enumerate(R) if B.b.get('id') == dec[0][0]), -1)
    if i < 0 or i <= first:
        return ''
    h = P.beat_home(sc, beat_id)
    if h and h['cb'] is None:
        return f'节拍 {P.beat_label(sc, beat_id)} 是选项之后的共用节拍'
    if h:
        return f'节拍 {P.beat_label(sc, beat_id)} 在节拍 {P.beat_label(sc, h["cb"]["id"])} 的选项 {h["k"] + 1} 分支里'
    return ''


def _shown(P, sc, dec, ui_picks):
    return ui_picks is not None and all(P.pick_of(P.beat(sc, cid) or {'options': []}, ui_picks) == k
                                        for cid, k, _ in dec if P.beat(sc, cid))


def new_on_routes(P, before, after, caps=None, ui_picks=None, base=None):
    """改后（after）比改前（before）在同一条路线上新增的检查错误：(第一条的中文说明, 是否因为超过上限而没能检查)；没有＝('', False)。
    base＝before 的 scene_problems（同一次菜单里共用）；ui_picks 只用来说明这条路线时间轴有没有展开（不修改）。"""
    B0 = base if base is not None else scene_problems(P, before, caps)
    if not B0['ok']:
        return B0['why'], True
    B1 = scene_problems(P, after, caps)
    if not B1['ok']:
        return B1['why'], True
    items = list(B1['by_route'].items())
    items.sort(key=lambda kv: not _shown(P, after, kv[1]['dec'], ui_picks))     # 展开中的路线先说
    for key, r in items:
        old = B0['by_route'].get(key)
        seen = old['probs'] if old else {}
        for (code, act, bid), msg in r['probs'].items():
            if (code, act, bid) in seen or code in SOFT_CODES:
                continue
            path = route_text(P, after, r['dec'])
            if not path:
                return msg, False
            tail = []
            if old is None:
                tail.append('这条路线改动前走不到')
            w = _where(P, after, r['picks'], r['dec'], bid)
            if w:
                tail.append(w)
            shown = '时间轴展开的路线' if _shown(P, after, r['dec'], ui_picks) else '时间轴没有展开的分支路线'
            return f'在{shown}「{path}」上：{msg}' + (f'（{"；".join(tail)}）' if tail else ''), False
    return '', False

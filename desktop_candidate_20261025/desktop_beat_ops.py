# -*- coding: utf-8 -*-
"""第十四阶段：时间轴的节拍整理——普通节拍（台词 / 等待 / 转场）的上移 / 下移 / 删除，与等待 / 转场节拍「之前 / 之后插入」的位置说明。

规则按现行 Studio（moveBeat / delBeat / mergeGuard）：
・只在节拍所在的那一列（公共节拍或同一条分支）里，与相邻的普通节拍对调；选项、文字引言、OP 影片、ED 这些结构节拍本身不移动、
  不删除，也不越过它们（写明原因）；不跨分支 / 场景，不拖动，不多选。
・移动：节拍对象、ID、动作与顺序、配音、未知字段都不变。删除：只去掉这一拍和它自己的动作（一条撤销记录，删除前确认写明会删掉什么）。
・选项的出口（merge）：原本与位置一致的按 merge_guard 跟着新位置更新；原本就不一致的明确出口原样保留，不「修复」。
・明确的引用不改写、不删除：持续运动停在这一拍（stopBeat）、不一致的明确出口指向这一拍 → 不删除，写明原因。
・检查按「新增的问题」比较（工程里原有的问题不算、也不修）：持续运动的停止节拍与运动期间的限制（同现行 Studio 的 swayIssues）、
  选项出口是否还指向同一列里后面的节拍、场景里所有能走到的分支路线上的动作检查（第十五阶段 desktop_route_validation：
  每条路线用 desktop_actions.route_problems，改前 / 改后按同一条路线比较；时间轴没有展开的分支也检查）。有新问题＝不改，写明原因；
  分支路线超过上限没法逐条检查＝也不改，写明原因。
・计划时检查一次；真正写入时（desktop_edit.move_beat / delete_beat 的 guard）在写入后的场景上再检查一次，菜单过时也不会改错。
"""
from __future__ import annotations

import copy
import html

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QGridLayout, QLabel, QMessageBox, QVBoxLayout, QWidget

import desktop_beat_cut as BC
import desktop_edit as E
import desktop_model as M
import desktop_operation_reasons as OR
import desktop_route_validation as RV
from desktop_theme import C, CrystalButton

OPS = ('up', 'down', 'dup', 'del')
BATCH_DEL_OP = 'batch_del'
OP_LABEL = {'up': '上移', 'down': '下移', 'dup': '复制节拍', 'del': '删除节拍'}
# 原作工程（HCB 选段）的短标签：右键菜单与右栏共用，顺序＝移动 → 复制 → 删除 → 批量删除
ORIG_LABEL = {'up': '上移', 'down': '下移', 'dup': '复制', 'del': '删除…', BATCH_DEL_OP: '批量删除…'}
ORIG_TIP = {'up': '与上一句对调，过场随行（可撤销）',
            'down': '与下一句对调，过场随行（可撤销）',
            'dup': '在后面复制本句，含过场、配音与动作（可撤销）',
            'del': '删除本句及其过场，自动衔接（先确认，可撤销；Delete）',
            BATCH_DEL_OP: '选首末两句连续删除，自动衔接（一次撤销）'}
STRUCT_WORD = {'choice': '选项（分支）', 'intro': '文字引言', 'movie': 'OP 影片', 'ed': '图片字幕 ED'}


def kind_word(b):
    k = b.get('kind') if M.is_obj(b) else None
    if k == 'transition':
        return '转场 · ' + M.TRANS_LABEL.get(b.get('method'), '?')
    if k == 'line':
        return '台词'
    if k == 'wait':
        return '等待动作完成'
    return STRUCT_WORD.get(k, M.BEAT_KIND.get(k, str(k)))


# ---------------------------------------------------------------- 检查（按新增的问题比较）
def sway_issues(P, sc):
    """持续运动的问题（同现行 Studio 的 swayIssues）：{(动作 ID, 种类): 说明}。停止节拍要在同一列、这一拍之后；
    运动期间不能有整幕转场、选项、CG；这个角色只能换表情；其他角色不能入场 / 退场 / 换装。"""
    out = {}
    for b, *_ in P.each_beat(sc):
        for a in b['actions']:
            if not (M.is_obj(a) and a.get('type') == 'sway' and M.is_obj(a.get('p'))):
                continue
            h = P.beat_home(sc, b['id'])
            nm, lab = P.target_name(sc, a.get('target')), P.beat_label(sc, b['id'])

            def say(code, msg):
                out[(a.get('id'), code)] = f'节拍 {lab}：「{nm}」的持续运动：{msg}'
            stop = a['p'].get('stopBeat')
            if not stop:
                say('nostop', '还没有选在哪里停止')
                continue
            j = next((k for k, x in enumerate(h['arr']) if M.is_obj(x) and x.get('id') == stop), -1)
            if j < 0:
                say('stop-col', '停止节拍要在同一列（公共节拍或同一条分支）里' if P.beat(sc, stop) else '停止节拍已删除或不存在')
                continue
            if j <= h['i']:
                say('stop-order', '停止节拍要在开始的这一拍之后')
                continue
            for x in h['arr'][h['i']:j]:
                at = '这一拍' if x is b else f'节拍 {P.beat_label(sc, x["id"])}'
                if x.get('kind') == 'transition':
                    say('tx:' + x['id'], f'运动期间不能有整幕转场（{at}）')
                elif x.get('kind') == 'choice':
                    say('choice:' + x['id'], f'运动期间不能跨过选项分支（{at}）')
                if any(M.is_obj(y) and (y.get('target') == 'cgview' or (y.get('target') == 'stage' and y.get('type') in ('cg', 'cgexit')))
                       for y in x['actions']):
                    say('cg:' + x['id'], f'运动期间不能有 CG（{at}）')
                for y in x['actions']:
                    if y is a or not M.is_obj(y) or not P.actor(sc, y.get('target')):
                        continue
                    if y.get('target') == a.get('target') and y.get('type') == 'sway':
                        say('sway:' + str(y.get('id')), f'同一个角色不能同时进行两种持续运动（{at}）')
                    elif y.get('target') == a.get('target') and y.get('type') != 'expr':
                        say('pose:' + str(y.get('id')), f'运动期间这个角色只能换表情（{at}有「{M.TYPE_LABEL.get(y.get("type"), "动作")}」）')
                    elif y.get('target') != a.get('target') and y.get('type') in ('enter', 'exit', 'swap'):
                        say('other:' + str(y.get('id')), f'运动期间其他角色不能{M.TYPE_LABEL[y["type"]]}（{at}）')
    return out


def merge_issues(P, sc):
    """选项出口指向的节拍不在同一列里、选项之后：{选项 ID: 说明}（原有的不算，只比较新增的）。"""
    out = {}
    for b, arr, i, *_ in P.each_beat(sc):
        m = b.get('merge') if M.is_track_choice(b) else None
        if M.is_obj(m) and m.get('type') == 'beat':
            if not any(M.is_obj(x) and x.get('id') == m.get('target') for x in arr[i + 1:]):
                out[b['id']] = f'节拍 {P.beat_label(sc, b["id"])} 的选项汇合到的节拍「{M.fmt_val(m.get("target"))}」不在同一列的后面'
    return out


def check(P, before, after, picks, caps=None, memo=None):
    """改后比改前新增的问题：(第一条的说明, 是否因为分支路线超过上限而没能检查)；没有＝('', False)。
    动作检查覆盖所有能走到的分支路线（desktop_route_validation；picks 只用来说明哪条是时间轴展开的，不修改）。
    memo＝同一次菜单里共用改前结果的字典（只在这一次调用里用，不跨调用保存）。"""
    s0, s1 = sway_issues(P, before), sway_issues(P, after)
    for k, msg in s1.items():
        if k not in s0:
            return msg, False
    m0, m1 = merge_issues(P, before), merge_issues(P, after)
    for k, msg in m1.items():
        if k not in m0:
            return msg, False
    base = memo.get('base') if memo is not None else None
    if base is None:
        base = RV.scene_problems(P, before, caps)
        if memo is not None:
            memo['base'] = base
    return RV.new_on_routes(P, before, after, caps, picks, base)


def new_problem(P, before, after, picks, caps=None, memo=None):
    """改后比改前新增的问题（第一条的说明；没有＝''）。"""
    return check(P, before, after, picks, caps, memo)[0]


def _refuse(bad, limit, lead, tail):
    return _no(f'{bad}。{tail}' if limit else f'{lead}会出现新的问题：{bad}。{tail}')


def make_guard(P, picks, caps):
    """交给 desktop_edit.move_beat / delete_beat：写入后的场景再检查一次（与计划时同样覆盖所有分支路线）。"""
    return lambda before, after: new_problem(P, before, after, picks, caps)


# ---------------------------------------------------------------- 计划（不改工程）
def _no(why):
    return {'ok': False, 'why': why, 'label': '', 'expect': None, 'sel_after': None, 'summary': ''}


def _plain_why(b):
    if not M.is_obj(b):
        return '找不到这个节拍'
    if b.get('kind') not in E.BEAT_OPS_KINDS:
        return f'这一拍是{kind_word(b)}：选项节拍本身不移动、不删除（可以在右栏整理它的选项）'
    return ''


def plan_move(P, sc, picks, beat_id, d, caps=None, memo=None):
    """d＝−1 上移 / 1 下移。返回 {'ok', 'why', 'label', 'expect'（相邻节拍 ID）}。"""
    b, h = P.beat(sc, beat_id), P.beat_home(sc, beat_id)
    why = _plain_why(b)
    if why or not h:
        return _no(why or '找不到这个节拍')
    j, inner = h['i'] + d, h['cb'] is not None
    word = '上' if d < 0 else '下'
    if j < 0:
        return _no('这是分支里的第一拍：不能移出这条分支' if inner else '这是场景的第一拍，上面没有节拍')
    if j >= len(h['arr']):
        return _no('这是分支里的最后一拍：不能移到汇合后的共用后续' if inner else '这是场景的最后一拍，下面没有节拍')
    nb = h['arr'][j]
    if not M.is_obj(nb) or nb.get('kind') not in E.BEAT_OPS_KINDS:
        return _no(f'{word}一拍（节拍 {P.beat_label(sc, nb["id"]) if M.is_obj(nb) else "?"}）是{kind_word(nb)}：不越过结构节拍')
    sc2 = copy.deepcopy(sc)
    h2 = P.beat_home(sc2, beat_id)
    sync = E.merge_guard(P, sc2)
    h2['arr'][h2['i']], h2['arr'][j] = h2['arr'][j], h2['arr'][h2['i']]
    sync()
    bad, limit = check(P, sc, sc2, picks, caps, memo)
    if bad:
        return _refuse(bad, limit, f'{word}移后', '没有移动')
    lab = P.beat_label(sc, beat_id)
    return {'ok': True, 'why': '', 'label': f'节拍{word}移（节拍 {lab} 与 {P.beat_label(sc, nb["id"])} 对调）',
            'expect': nb['id'], 'sel_after': beat_id, 'summary': ''}


def _neighbors_after_delete(P, sc, h):
    arr, i = h['arr'], h['i']
    if i + 1 < len(arr):
        return arr[i + 1]['id']
    if i > 0:
        return arr[i - 1]['id']
    return h['cb']['id'] if h['cb'] is not None else None


def plan_delete(P, sc, picks, beat_id, caps=None, memo=None):
    """返回 {'ok', 'why', 'label', 'summary'（会删掉什么）, 'sel_after'（删除后选中的节拍，None＝场景）}。"""
    if BC.is_supported(getattr(P, 'data', None)):
        return BC.delete_summary(P, sc, beat_id)
    b, h = P.beat(sc, beat_id), P.beat_home(sc, beat_id)
    why = _plain_why(b)
    if why or not h:
        return _no(why or '找不到这个节拍')
    lab = P.beat_label(sc, beat_id)
    for x, *_ in P.each_beat(sc):
        if x is b:
            continue
        for a in x['actions']:
            if M.is_obj(a) and a.get('type') == 'sway' and M.is_obj(a.get('p')) and a['p'].get('stopBeat') == beat_id:
                return _no(f'节拍 {P.beat_label(sc, x["id"])} 的「{P.target_name(sc, a.get("target"))}」持续运动停在这一拍：'
                           '删除后停止节拍会消失（不自动改停止节拍）。请先改那个持续运动的停止节拍')
    for x, arr, i, *_ in P.each_beat(sc):
        m = x.get('merge') if M.is_track_choice(x) else None
        if M.is_obj(m) and m.get('type') == 'beat' and m.get('target') == beat_id and not E.same_merge(m, E.merge_at(arr, i)):
            return _no(f'节拍 {P.beat_label(sc, x["id"])} 的选项明确汇合到这一拍（与位置不一致的出口）：删除后汇合目标会消失，'
                       '不自动改出口。请先处理那个选项的汇合')
    sc2 = copy.deepcopy(sc)
    h2 = P.beat_home(sc2, beat_id)
    sync = E.merge_guard(P, sc2)
    del h2['arr'][h2['i']]
    sync()
    bad, limit = check(P, sc, sc2, picks, caps, memo)
    if bad:
        return _refuse(bad, limit, '删除后', '没有删除')
    acts = [a for a in b['actions'] if M.is_obj(a)]
    if b.get('kind') == 'choice':          # 选项连同它的分支：写明会一起删掉多少拍
        inner = sum(1 for x, *_ in P.each_beat({'beats': [b]}) if x is not b)
        return {'ok': True, 'why': '', 'label': '删除节拍（选项与分支）', 'expect': None, 'sel_after': _neighbors_after_delete(P, sc, h),
                'summary': f'会删除：节拍 {lab}（选项，{len(b.get("options") or [])} 个选项）与分支里的全部 {inner} 拍及它们的动作。'
                           '其他节拍不变；别处的引用不会被改写。可以撤销（Ctrl+Z）。'}
    what = [f'节拍 {lab}（{kind_word(b)}' + (f'：{M.trunc(b.get("text") or "", 24)}' if b.get('kind') == 'line' else
                                         f' {M.fmt_val(b.get("dur"))} ms' if b.get('kind') == 'transition' else '') + '）']
    if acts:
        names = list(dict.fromkeys(f'{P.target_name(sc, a.get("target"))} {M.TYPE_LABEL.get(a.get("type"), a.get("type"))}' for a in acts))
        what.append(f'它的 {len(acts)} 个动作（{"、".join(names[:6])}{" 等" if len(names) > 6 else ""}）')
    if b.get('voice'):
        what.append(f'配音「{P.audio_label(b["voice"].get("asset"))}」')
    if isinstance(b.get('effects'), list) and b['effects']:
        what.append('这一拍的路线标记变化')
    syncs = [x['id'] for x, arr, i, *_ in P.each_beat(sc) if M.is_track_choice(x) and M.is_obj(x.get('merge'))
             and x['merge'].get('target') == beat_id]
    summary = '会删除：' + '、'.join(what) + '。'
    if syncs:
        summary += f'节拍 {"、".join(P.beat_label(sc, i) for i in syncs)} 的选项原本汇合到这一拍，会改为汇合到删除后的下一拍。'
    summary += '其他节拍与动作不变。可以撤销（Ctrl+Z）。'
    return {'ok': True, 'why': '', 'label': f'删除节拍（{kind_word(b)}）', 'expect': None,
            'sel_after': _neighbors_after_delete(P, sc, h), 'summary': summary}


def _group_plan(P, sc, beat_id, op):
    beats = sc['beats']
    h = P.beat_home(sc, beat_id)
    if not h or h['cb'] is not None or not BC.is_original_line(beats[h['i']]):
        b = P.beat(sc, beat_id)
        return _no('找不到这个节拍' if not h else '过场随所属台词操作' if BC.is_prelude_beat(b)
                   else '衔接拍随删减自动更新' if BC.is_bridge_beat(b) else '仅限原作台词')
    i = h['i']
    start, end = BC.group_start(beats, i), i + 1
    split = None
    if op == 'up':
        if not start or not BC.is_original_line(beats[start - 1]):
            return _no('已在最前' if not start else '上方没有可对调的台词')
        split, start = start, BC.group_start(beats, start - 1)
    elif op == 'down':
        split = end
        while end < len(beats) and BC.is_prelude_beat(beats[end]):
            end += 1
        if end >= len(beats) or not BC.is_original_line(beats[end]) or BC.group_start(beats, end) != split:
            return _no('已在最后' if end >= len(beats) else '下方没有可对调的台词')
        end += 1
    # 标签＝撤销记录与提示里的文字（只是文案）：「上移第 12 句」
    label = f'{ORIG_LABEL[op]}第 {beats[i]["originalLine"]} 句'
    return dict(ok=True, why='', label=label, sel_after=beat_id,
                group=(start, split, end), expect=[b['id'] for b in beats[start:end]])


def commit_group(session, sid, plan, guard):
    """整组变动只记一次历史。复制保留来源，节拍和动作各自获得独立 ID。"""
    start, split, end = plan['group']
    before = plan['sel_after']
    after = session.new_id('b') if split is None else before

    def update(sc):
        beats = sc['beats']
        if [b['id'] for b in beats[start:end]] != plan['expect']:
            session.refused = '节拍的位置已经变了，请重新选择'
            return False
        if split is not None:
            beats[start:end] = beats[split:end] + beats[start:split]
            return
        clones = copy.deepcopy(beats[start:end])
        for b in clones:
            b['id'] = after if b is clones[-1] else session.new_id('b')
            previous = b.get('copiedActionIds', {})
            sources = {}
            for a in b['actions']:
                old = a['id']
                a['id'] = session.new_id('x')
                sources[a['id']] = previous.get(old, old)
            b['copiedActionIds'] = sources
        beats[end:end] = clones

    if not session.commit_checked(plan['label'], sid, update, (before, None), (after, None), guard):
        return False
    plan['sel_after'] = after
    return True


def plan(P, sc, picks, beat_id, op, caps=None, memo=None):
    if op == 'del':
        return plan_delete(P, sc, picks, beat_id, caps, memo)
    if op in ('up', 'down', 'dup') and BC.is_supported(P.data):
        return _group_plan(P, sc, beat_id, op)
    if op in ('up', 'down'):
        return plan_move(P, sc, picks, beat_id, -1 if op == 'up' else 1, caps, memo)
    return _no('未知的操作')


# ---------------------------------------------------------------- 右键菜单 / 右栏用
def insert_texts(P, sc, picks, beat_id):
    """「之前 / 之后插入」的实际位置说明（同 desktop_edit.find_spot；选项的「之后」＝展开的那条分支末尾，写明不是共用后续）。"""
    before = E.find_spot(P, sc, beat_id, picks, 'before', reuse_blank=False)
    after = E.find_spot(P, sc, beat_id, picks, 'after', reuse_blank=False)
    b = P.beat(sc, beat_id)
    branch_end = M.is_track_choice(b)
    return {'before': before['text'], 'after': after['text'] + ('（分支里，不是选项之后的共用节拍）' if branch_end else ''),
            'branch_end': branch_end}


def menu_info(P, sc, picks, beat_id, caps=None):
    """右键菜单：插入位置说明与 [(操作, 文字, 不能做的原因)]。三个操作共用改前的分支路线检查（只在这一次里）。"""
    info = insert_texts(P, sc, picks, beat_id)
    memo = {}
    if BC.is_supported(P.data):
        # 原作工程：每一拍都给出同样五项（不能做的停用并写短原因），菜单与右栏位置不跳动
        ops = [(op, ORIG_LABEL[op], plan(P, sc, picks, beat_id, op, caps, memo)['why']) for op in OPS]
        ops.append((BATCH_DEL_OP, ORIG_LABEL[BATCH_DEL_OP], ''))
    else:
        ops = [(op, OP_LABEL[op] + ('…' if op == 'del' else ''), plan(P, sc, picks, beat_id, op, caps, memo)['why'])
               for op in OPS if op != 'dup']
    info['ops'] = ops
    return info


def delete_confirm_box(parent, plan_):
    """删除前的确认（父对象＝主窗口）。默认按钮＝取消。返回 (对话框, 删除按钮)。"""
    title = plan_.get('confirm_title') if plan_.get('original_cut') else None
    if title:
        # 原作选段单删：标题只显示原作句号，下面一行原文摘录 + 一行简短说明（Studio 配色，不用系统警告图标）
        box = QMessageBox(QMessageBox.Icon.NoIcon, '删除节拍', title, QMessageBox.StandardButton.NoButton, parent)
        line = html.escape(str(plan_.get('confirm_line') or ''))
        note = html.escape(str(plan_.get('confirm_note') or ''))
        quote = (f'<p style="margin:0 0 6px 0; color:{C["text"]};">「{line}」</p>' if line else '')
        box.setInformativeText(f'<div>{quote}<p style="margin:0; color:{C["text_dim"]};">{note}</p></div>')
        box.setStyleSheet(
            f'QLabel#qt_msgbox_label {{ color: {C["accent"]}; font-size: 13px; font-weight: bold; }}'
            'QLabel#qt_msgbox_informativelabel { font-size: 12px; min-width: 300px; }'
        )
        tip = plan_.get('confirm_tip')
        info_label = box.findChild(QLabel, 'qt_msgbox_informativelabel')
        if tip and info_label is not None:
            info_label.setToolTip(str(tip))
    else:
        box = QMessageBox(QMessageBox.Icon.Warning, '删除节拍', plan_['summary'], QMessageBox.StandardButton.NoButton, parent)
    if title:
        # Retain the Python button wrappers for the lifetime of the native message box.
        drop = CrystalButton('删除', parent=box)
        drop.setAutoDefault(False)
        back = CrystalButton('取消', primary=True, parent=box)
        box.cut_buttons = (drop, back)
        box.addButton(drop, QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(back, QMessageBox.ButtonRole.RejectRole)
    else:
        drop = box.addButton('删除', QMessageBox.ButtonRole.DestructiveRole)
        back = box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(back)
    box.setEscapeButton(back)
    return box, drop


class BeatOpsBar(QWidget):
    """右栏的「节拍操作」：上移 / 下移 / 删除节拍…；不能做的停用，下面一行短说明，长原因从「查看不可用原因…」看全文
    （第十六阶段，desktop_operation_reasons；context＝全文面板上写的位置，如「节拍 5 · 节拍操作」）。
    原作工程（states 里有「复制」）排成三列两行：上排「上移 / 下移 / 复制」，下排「删除… / 批量删除…」（删除类单独一排）。"""
    opRequested = Signal(str)

    # 原作工程的格位：(行, 列, 跨列)
    ORIG_GRID = {'up': (0, 0, 1), 'down': (0, 1, 1), 'dup': (0, 2, 1), 'del': (1, 0, 1), BATCH_DEL_OP: (1, 1, 2)}

    def __init__(self, states, context=''):
        super().__init__()
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 0, 0, 4)
        v.setSpacing(4)
        g = QGridLayout()
        g.setHorizontalSpacing(6)
        g.setVerticalSpacing(4)
        self.buttons = {}
        original = any(s[0] == 'dup' for s in states)
        tips = ORIG_TIP if original else {
            'up': '与同一列的上一拍对调（节拍 ID、动作、配音不变，可撤销）',
            'down': '与同一列的下一拍对调（节拍 ID、动作、配音不变，可撤销）',
            'del': '删除这一拍和它的动作（先确认，可撤销；时间轴有焦点时也可以按 Delete）'}
        col = 0
        for op, label, why in states:
            btn = CrystalButton(label)
            btn.setEnabled(not why)
            btn.setToolTip(why or tips.get(op, label))
            btn.clicked.connect(lambda _c=False, o=op: self.opRequested.emit(o))
            cell = self.ORIG_GRID.get(op) if original else None
            if cell:
                g.addWidget(btn, cell[0], cell[1], 1, cell[2])
            else:
                g.addWidget(btn, 0, col)
                g.setColumnStretch(col, 1)
                col += 1
            self.buttons[op] = btn
        if original:
            for c in range(3):
                g.setColumnStretch(c, 1)
        v.addLayout(g)
        items = OR.unavailable(states)
        self.reasons = OR.ReasonsBlock(items, context) if items else None
        if self.reasons is not None:
            v.addWidget(self.reasons)

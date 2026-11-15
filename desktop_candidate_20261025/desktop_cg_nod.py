# -*- coding: utf-8 -*-
"""第十阶段：CG 动作的「转场」一行，与角色的「点头（一次，自动回位）」。

CG 转场（显示 CG / 换差分 cg、CG 退场 cgexit、CG 构图 cgxf）：
・作者只改 CG 动作上的这一处：p.transition＝{type, duration_ms[, mask]}（形状同场景衔接）；不为 CG 另建转场节拍。
  cg / cgexit：动作 dur 与 duration_ms 写成同一个值；cgxf：构图运动的 dur 不改，转场时长另算。
・下拉只列输出目标能力里有的：直切｜溶解｜黑场｜白场｜原作遮罩（遮罩只列目标回应与遮罩目录都有的）。
  另有「不指定（沿用原来的 CG 渐显）」：已有工程不自动补转场。只遮盖 / 揭开（黑场淡出 / 白场淡出 / 淡入恢复）仍用转场节拍。
・同拍 CG 加载＋构图：只在加载上写一份，构图这一行显示「与同拍的 CG 加载共用」并停用。
・转场节拍里的 CG：由节拍负责，这一行停用；两处都写了＝标出，可一键「只保留节拍的」（去掉动作里的那份），
  或「只保留动作里的转场」（这一拍就地改成等待节拍，规则见 desktop_transition_authoring；不能安全改时停用并写明原因）。
・p.transition 的方式 / 遮罩不在能力里、或格式无效：原值保留并写明，不当作黑场；只有作者自己改才写入。
・这一拍开始时画面被遮住（前面的黑 / 白场淡出）：CG 加载只能「直切（遮住时换好）」，揭开交给后面的「淡入恢复」节拍。
・CG 退场选了转场＝回到显示 CG 之前保留的舞台；旧的 p.color 保留（不再使用），没有转场时照旧按 color 退场。

点头（type＝nod）：
・新加＝原作默认：p＝{amp: 75, unit: 'script', timing: 'original'}，dur 450，curve 3（五彩斑斓的曙光 HD 已核对的预设）。
  75 是输出目标脚本坐标单位，不是 75 像素；原作时长＝游戏开始时查询一次镜头是否在运动，每程 225 / 250 ms。
・作者改时长＝去掉 timing（固定总时长）；「恢复原作默认」一键回到上面的值（p 里其他字段保留）。
  旧工程只有 amp（没写单位）＝编辑像素、固定时长，不改含义。
・只往下点一次再平滑回到原位，自动结束，不用选停止节拍。
・同拍可以：这个角色的表情、镜头、台词 / 配音。不可以（写明原因、不写入）：同一角色的移动、缩放、景深、倾斜、换装、入场、退场、
  透明度（后端没有声明）、持续运动（含前面开始、还没到停止节拍的）、第二个点头。别的角色各自独立。
・新加要求后台已载入 portrait_nod（/2）且输出目标的 portrait.nod 支持、有 script_y_factor 与原作时长；未载入 / 读取失败 / 不支持分开写。
  已有工程里的点头在能力缺失时照样显示、保留、可以编辑（生成时以生成检查为准）。
"""
from __future__ import annotations

import copy

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QGridLayout, QLabel, QVBoxLayout, QWidget

import desktop_actions as A          # 只在调用时取属性（两个模块互相引用）
import desktop_model as M
import desktop_playback as PB
import desktop_target_caps as TC
from desktop_theme import C, CrystalButton, SectionHeader, make_label

NOD_DEF_P = {'amp': 75, 'unit': 'script', 'timing': 'original'}
NOD_DEF_DUR, NOD_DEF_CURVE = M.NOD_ORIG_DUR, 3
NOD_POSE = {'move': '移动', 'scale': '缩放', 'depth': '景深', 'tilt': '倾斜', 'swap': '换装', 'enter': '入场',
            'exit': '退场', 'fade': '透明度', 'sway': '持续运动'}
NEXT_WAIT = {'move': '移动', 'swap': '换装', 'exit': '退场', 'scale': '缩放', 'depth': '景深', 'tilt': '倾斜'}
NOD_ORIG_NOTE = ('原作＝五彩斑斓的曙光 HD 镜路线已核对的点头预设：往下 75 脚本单位再回到原位；每程 225 ms'
                 '（游戏开始时镜头正在运动则 250 ms，只选一次），慢收尾。其他 FVP 游戏未必是同一预设。')
NOD_CUSTOM_NOTE = '自定义＝作者自己设的幅度（原作脚本单位或编辑像素）与固定总时长（下点与回位各一半）。'
UNIT_UI = {'script': '原作脚本单位', 'pixels': '编辑像素（1280×720）'}
TIMING_UI = {'original': '原作时长', 'fixed': '固定时长'}
CG_TX_UI = (('', '不指定（沿用原来的 CG 渐显）'), ('cut', '直切'), ('dissolve', '溶解'), ('black', '黑场'), ('white', '白场'),
            ('mask', '原作遮罩…'))
TX_DEFAULT_MS = 800
COLOR_WORDS = ('黑场 / 白场：一次完成——变黑（白）→ 遮住时换好 → 亮回来。',
               '黑场淡出 / 白场淡出（保持）：变黑后停在黑屏，后面要有「淡入恢复」才会再看到画面（用转场节拍）。',
               '淡入恢复：只负责把画面亮回来（用转场节拍）。')


def is_nod(a):
    return M.is_obj(a) and a.get('type') == 'nod' and a.get('target') not in ('camera', 'stage', 'cgview', 'audio') \
        and M.is_obj(a.get('p'))


def is_cg(a):
    return M.is_obj(a) and a.get('type') in M.CG_TX_OPS and a.get('target') in ('stage', 'cgview') and M.is_obj(a.get('p'))


# ---------------------------------------------------------------- 检查（desktop_actions.beat_problems 调用）
def extra_problems(P, sc, b, S0, acts, add):
    """点头的同拍限制与参数、CG 转场（无效值、写了两份、时长不一致、构图另写一份）。add(种类, 动作, 说明)。"""
    loads = [y for y in acts if y.get('target') == 'stage' and y.get('type') == 'cg']
    for a in acts:
        t, ty = a.get('target'), a.get('type')
        if ty == 'nod' and P.actor(sc, t):
            nm = P.target_name(sc, t)
            y = next((y for y in acts if y is not a and y.get('target') == t and y.get('type') in NOD_POSE), None)
            if y is not None:
                w = NOD_POSE[y['type']]
                add('nod-pose', a, f'「{nm}」这一拍已有「{w}」：点头和{w}不能同拍'
                    + ('（后端没有声明点头可以和透明度同拍）' if y['type'] == 'fade' else '') + '，请放到前后的节拍')
            w = (S0.get('sway') or {}).get(t)
            if w and w.get('stop') != b['id']:
                frm = P.beat_label(sc, w['from']) if w.get('from') and P.beat(sc, w['from']) else '?'
                add('nod-sway', a, f'「{nm}」从节拍 {frm} 开始的持续运动还没停：点头不能和持续运动同时进行，请放到停止节拍或之后')
            q = a.get('p') if M.is_obj(a.get('p')) else {}
            extra = [k for k in M.js_keys(q) if k not in M.NOD_P_KEYS]
            if extra:
                add('nod-extra', a, f'「{nm}」点头的参数里有后端不认的字段 {"、".join(extra[:3])}（原样保留；生成时会被拒绝）')
        elif is_cg(a) and 'transition' in a['p']:
            tr, lab = a['p']['transition'], M.TYPE_LABEL[ty]
            why = M.cg_tx_problem(tr)
            if why:
                add('cgtx-bad', a, f'{lab}的转场无效：{why}（原值保留，不当作黑场）')
                continue
            if b.get('kind') == 'transition':
                add('cgtx-double', a, f'{lab}：同一次切换写了两份转场（所在的转场节拍和动作里的转场）')
            if ty in ('cg', 'cgexit') and not M.num_eq(a.get('dur'), tr['duration_ms']):
                add('cgtx-dur', a, f'{lab}的时长 {M.fmt_val(a.get("dur"))} ms 与转场时长 {tr["duration_ms"]} ms 不一致（两者要相同）')
            if ty == 'cgxf' and loads:
                add('cgtx-xf', a, 'CG 构图：同一拍有 CG 加载，加载＋构图只在加载上写一份转场（这里请改成「不指定」）')


def nod_conflict(P, sc, b, key, ty):
    """在这一拍给角色加 ty 时与点头的冲突原因（'' ＝没有）：已有点头时不能加姿态动作；已有姿态动作时不能加点头。"""
    nm = P.target_name(sc, key)
    mine = [y for y in b['actions'] if M.is_obj(y) and y.get('target') == key]
    if ty == 'nod':
        y = next((y for y in mine if y.get('type') in NOD_POSE), None)
        if y is not None:
            w = NOD_POSE[y['type']]
            return f'这一拍「{nm}」已有{w}：点头和{w}不能同拍' + ('（后端没有声明）' if y['type'] == 'fade' else '') + '，请放到前后的节拍'
    elif ty in NOD_POSE and any(y.get('type') == 'nod' for y in mine):
        return f'这一拍「{nm}」有点头：{NOD_POSE[ty]}和点头不能同拍，请放到前后的节拍'
    return ''


def nod_add_why(P, sc, b, S0, key, caps):
    """「点头」菜单项能不能用（'' ＝可以）：同拍冲突、持续运动、能力（新加按原作默认，要求原作单位与原作时长）。"""
    why = nod_conflict(P, sc, b, key, 'nod')
    if why:
        return why
    w = (S0.get('sway') or {}).get(key)
    if w and w.get('stop') != b['id']:
        return f'「{P.target_name(sc, key)}」的持续运动还没停：点头要放到停止节拍或之后'
    g = TC.nod_gate(caps, 'script')
    return '' if g['ok'] else g['why']


def new_nod(target):
    return {'target': target, 'type': 'nod', 'p': dict(NOD_DEF_P), 'dur': NOD_DEF_DUR, 'curve': NOD_DEF_CURVE}


def nod_next_note(P, sc, b, a):
    """下一拍同一角色有移动 / 换装 / 退场等：只提示「游戏里会等点头做完再开始」，不改任何动作。"""
    h = P.beat_home(sc, b['id'])
    nx = h['arr'][h['i'] + 1] if h and h['i'] + 1 < len(h['arr']) else None
    if not M.is_obj(nx):
        return ''
    ws = [NEXT_WAIT[y['type']] for y in nx.get('actions') or [] if M.is_obj(y) and y.get('target') == a['target']
          and y.get('type') in NEXT_WAIT]
    if not ws:
        return ''
    return (f'下一拍（节拍 {P.beat_label(sc, nx["id"])}）「{P.target_name(sc, a["target"])}」有{"、".join(dict.fromkeys(ws))}：'
            '游戏里会等点头做完再开始（不改任何动作）。')


# ---------------------------------------------------------------- 点头的修改（纯数据）
def plan_nod(P, sc, picks, a, b, edits, caps=None, T=None):
    """edits：target / unit（script / pixels）/ amp / timing（original / fixed）/ dur / curve。规则：
    选原作时长＝写 timing original 与 dur 450；作者改时长（≠450 或原来是原作时长）＝去掉 timing（固定总时长）；
    选固定时长＝去掉原来的 timing original（显式的 fixed 保留）；p 里其他字段原样保留。"""
    q, changes = a['p'], []
    u0, tm0, _legacy = M.nod_mode(q)
    bad = [f for f in edits if f not in ('target', 'unit', 'amp', 'timing', 'dur', 'curve')]
    if bad:
        return A._fail(f'「点头」没有字段 {bad[0]}', bad[0])
    tgt = a['target']
    if 'target' in edits:
        v = edits['target']
        if not (M.is_str(v) and P.actor(sc, v)):
            return A._fail('对象必须是本场景的角色', 'target')
        if v != tgt:
            changes.append(('target', v))
            tgt = v
    unit = edits.get('unit', u0)
    if unit not in M.NOD_UNITS:
        return A._fail('幅度单位只能是原作脚本单位或编辑像素', 'unit')
    if 'unit' in edits and unit != u0:
        changes.append(('p.unit', unit))
    amp = q.get('amp')
    if 'amp' in edits:
        amp, why = A._int_in(edits['amp'], *M.NOD_AMP, '幅度')
        if why:
            return A._fail(why, 'amp')
        if not M.num_eq(q.get('amp'), amp):
            changes.append(('p.amp', amp))
    elif unit == 'script' and not M.is_int(amp):
        return A._fail(f'原作脚本单位的幅度必须是整数（现在是 {M.fmt_val(amp)}）：请重新输入幅度', 'amp')
    manual = 'dur' in edits and tm0 == 'original' and not M.num_eq(edits['dur'], M.NOD_ORIG_DUR)
    timing = edits.get('timing', 'fixed' if manual else tm0)     # 作者改了时长＝固定总时长
    if timing not in M.NOD_TIMINGS:
        return A._fail('时长方式只能是原作时长或固定时长', 'timing')
    dur = a.get('dur')
    if timing == 'original':
        if 'dur' in edits and not M.num_eq(edits['dur'], M.NOD_ORIG_DUR):
            return A._fail(f'原作时长的标称总时长固定 {M.NOD_ORIG_DUR} ms；要自己定时长请选「固定时长」', 'dur')
        if q.get('timing') != 'original':
            changes.append(('p.timing', 'original'))
        dur = M.NOD_ORIG_DUR
    else:
        if 'dur' in edits:
            dur = edits['dur']
            if not M.is_int(dur) or dur < M.NOD_DUR[0] or dur > M.NOD_DUR[1] or dur % 2:
                return A._fail(f'总时长要是 {M.NOD_DUR[0]}～{M.NOD_DUR[1]} 的偶数毫秒（下点与回位各一半）', 'dur')
            dur = int(dur)
        if q.get('timing') == 'original':
            changes.append(('-p.timing', None))     # 作者改了时长 / 选了固定时长：去掉原作时长
    if not M.num_eq(a.get('dur'), dur):
        changes.append(('dur', dur))
    if 'curve' in edits:
        v = edits['curve']
        if not (M.num_eq(v, 2) or M.num_eq(v, 3)):
            return A._fail('节奏只能是慢起步或慢收尾', 'curve')
        if not M.num_eq(a.get('curve'), v):
            changes.append(('curve', int(v)))
    out = {'ok': True, 'why': '', 'field': '', 'changes': changes, 'label': f'修改点头（{P.target_name(sc, tgt)}）', 'warn': []}
    if not changes:
        return out
    return _no_new_problems(P, sc, picks, a, b, changes, caps, T, out, 'target' in edits)


def _no_new_problems(P, sc, picks, a, b, changes, caps, T, out, target_edited=False):
    b2 = copy.deepcopy(b)
    a2 = next(x for x in b2['actions'] if M.is_obj(x) and x.get('id') == a['id'])
    A.apply_changes(a2, changes)
    bad = A.new_problems(A.beat_problems(P, sc, picks, b, caps, T), A.beat_problems(P, sc, picks, b2, caps, T))
    if bad:
        return A._fail(bad[0]['msg'], 'target' if target_edited else '')
    return out


# ---------------------------------------------------------------- CG 转场（纯数据）
def cg_state(P, sc, picks, b, a, T=None):
    """右栏用：{'own': p.transition 原值（没有＝None）, 'has', 'valid', 'beat': 所在的转场节拍负责, 'shared': 构图与同拍加载共用,
    'covered': 这一拍开始时被黑 / 白场遮住}。"""
    q = a['p']
    has = 'transition' in q
    own = q.get('transition') if has else None
    _T, _B, S0, _S1 = A.beat_ctx(P, sc, picks, b, T)
    loads = [y for y in b['actions'] if M.is_obj(y) and y.get('target') == 'stage' and y.get('type') == 'cg']
    return {'own': own, 'has': has, 'valid': has and not M.cg_tx_problem(own), 'beat': b.get('kind') == 'transition',
            'shared': a['type'] == 'cgxf' and bool(loads), 'covered': (S0.get('cover') or {}).get('a', 0) >= 1,
            'load_tx': next((y['p'].get('transition') for y in loads if M.is_obj(y.get('p'))), None)}


def cg_options(caps, a, st):
    """下拉可选的方式（'' ＝不指定）与不能选的原因 {方式: 原因}。"""
    g = TC.cgtx_gate(caps)
    lab = dict(CG_TX_UI)
    why = {}
    for m, _l in CG_TX_UI[1:]:
        if st['beat']:
            why[m] = '这一拍是转场节拍：转场由节拍负责'
        elif st['shared']:
            why[m] = '与同拍的 CG 加载共用转场：请在 CG 加载上选'
        elif g['state'] != 'ok':
            why[m] = g['why']
        elif m not in g['methods']:
            why[m] = f'输出目标的能力里没有「{lab[m].rstrip("…")}」'
        elif st['covered'] and a['type'] == 'cg' and m != 'cut':
            why[m] = '这一拍开始时画面被遮住：只能直切（遮住时换好），揭开交给后面的「淡入恢复」'
        elif m == 'mask' and not g['masks']:
            why[m] = g['mask_why'] or '没有可用的原作遮罩'
    return g, why


def plan_cg(P, sc, picks, a, b, edits, caps=None, T=None):
    """edits：tx（'' / None＝不指定；cut / dissolve / black / white / mask）、mask、txdur。返回同 desktop_actions.plan_edit。"""
    bad = [f for f in edits if f not in ('tx', 'mask', 'txdur')]
    if bad:
        return A._fail(f'「{M.TYPE_LABEL[a["type"]]}」在这里只能改转场（没有字段 {bad[0]}）', bad[0])
    q, changes = a['p'], []
    st = cg_state(P, sc, picks, b, a, T)
    g, why = cg_options(caps, a, st)
    cur = st['own'] if st['valid'] else None
    ty = cur['type'] if cur else None
    if (st['beat'] or st['shared']) and any(k != 'tx' or edits[k] for k in edits):
        return A._fail('这一拍是转场节拍：转场由节拍负责，这里只能去掉动作里多写的那份' if st['beat'] else
                       '与同拍的 CG 加载共用转场：请在 CG 加载上改，这里只能去掉构图自己多写的那份', 'tx')
    if 'tx' in edits:
        v = edits['tx'] or None
        if v is None:
            if st['has']:
                changes.append(('-p.transition', None))
            ty = None
        else:
            if v not in dict(CG_TX_UI) or v in M.CG_TX_HOLD:
                return A._fail('CG 的转场只能选直切、溶解、黑场、白场或原作遮罩（遮盖 / 揭开请用转场节拍）', 'tx')
            if why.get(v) and not (cur and cur['type'] == v):
                return A._fail(why[v], 'tx')
            ty = v
    elif ('mask' in edits or 'txdur' in edits) and not cur:
        return A._fail('请先选转场方式' if not st['has'] else '现在的转场无效：请先重新选转场方式', 'tx')
    if ty is not None and ('tx' in edits or 'mask' in edits or 'txdur' in edits):
        new = {'type': ty}
        if ty == 'cut':
            d = 0
        else:
            d0 = (cur['duration_ms'] if cur and cur['type'] != 'cut' else
                  a.get('dur') if a['type'] != 'cgxf' and M.is_int(a.get('dur')) and M.TX_MIN <= a['dur'] <= M.TX_MAX else TX_DEFAULT_MS)
            d, w = A._int_in(edits.get('txdur', d0), M.TX_MIN, M.TX_MAX, '转场时长', ' ms')
            if w:
                return A._fail(w + '（直切为 0）', 'txdur')
        new['duration_ms'] = d
        if ty == 'mask':
            m = edits.get('mask', cur.get('mask') if cur and cur['type'] == 'mask' else None)
            ok_ids = {x['id'] for x in g['masks']}
            if ('mask' in edits or not (cur and cur['type'] == 'mask')) and m not in ok_ids:
                return A._fail('请从输出目标的遮罩目录里选一个遮罩' + (f'（{g["mask_why"]}）' if g['mask_why'] else ''), 'mask')
            new['mask'] = m
        if not (cur and M.js_stringify(cur) == M.js_stringify(new)):
            changes.append(('p.transition', new))
        if a['type'] in ('cg', 'cgexit') and not M.num_eq(a.get('dur'), d):
            changes.append(('dur', d))
    out = {'ok': True, 'why': '', 'field': '', 'changes': changes, 'label': f'修改转场（{M.TYPE_LABEL[a["type"]]}）', 'warn': []}
    if not changes:
        return out
    return _no_new_problems(P, sc, picks, a, b, changes, caps, T, out)


# ---------------------------------------------------------------- 右栏（共用的部分）
def _wrap(text, role='dim', px=11):
    return A._wrap(text, role, px)


class _Panel(QWidget):
    """点头 / CG 转场面板的共同部分：与 desktop_actions.ActionEditor 相同的草稿规则（填入时屏蔽信号，只交作者动过且与工程
    不同的字段，「应用修改」或 Enter 一次写入＝一条撤销记录），另加「输出目标」与「重新读取能力」。"""
    committed = Signal(object)
    stateChanged = Signal()
    retryCaps = Signal()
    targetChosen = Signal(str)

    def __init__(self, P, sc, b, a, picks, caps, T=None):
        super().__init__()
        self.P, self.sc, self.b, self.a, self.picks = P, sc, b, a, picks
        self.caps = caps or dict(A.IDLE_CAPS)
        self.T = T or P.timing(sc, picks)
        self.typ = a['type']
        self.rejected = ''
        self._touched, self._orig, self._w, self._segs = set(), {}, {}, {}
        self.setStyleSheet(A.EDITOR_QSS)
        self._v = QVBoxLayout(self)
        self._v.setContentsMargins(0, 0, 0, 0)
        self._v.setSpacing(4)
        _T, self.B, self.S0, self.S1 = A.beat_ctx(P, sc, picks, b, self.T)

    def _grid(self, title, rows):
        self._v.addWidget(SectionHeader(title))
        g = QGridLayout()
        g.setContentsMargins(14, 0, 0, 4)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(4)
        g.setColumnStretch(1, 1)
        for i, (key, w) in enumerate(rows):
            k = make_label(key, 'key', px=12, wrap=True)
            k.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            k.setMinimumWidth(56 if key else 0)
            k.setMaximumWidth(84)
            g.addWidget(k, i, 0)
            g.addWidget(w if isinstance(w, QWidget) else _wrap(w), i, 1)
        self._v.addLayout(g)

    def _num(self, field, step=1, suffix=''):
        w = A.NumBox(step, suffix)
        w.valueChanged.connect(lambda _v, f=field: self._touch(f))
        w.enter.connect(self.commit)
        self._w[field] = w
        return w

    def _seg(self, field, options):
        btns, row = A.ActionEditor._seg(self, options, lambda v, f=field: self._pick(f, v))
        self._segs[field] = btns
        return row

    def _seg_value(self, field):
        return next((v for v, btn in self._segs[field].items() if btn.isChecked()), None)

    def _set_seg(self, field, v):
        for k, btn in self._segs[field].items():
            btn.setChecked(k == v)

    def _pick(self, field, v):
        self._touch(field)

    def _notes_box(self):
        box = QVBoxLayout()
        box.setContentsMargins(14, 0, 0, 2)
        box.setSpacing(3)
        self._v.addLayout(box)
        return box

    def _target_section(self, what):
        """输出目标（只属于本次会话，不写入工程）与能力的读取状态。"""
        t = self.caps.get('tgt') or {}
        gen = self.caps.get('gen') or {}
        cb = A._Combo()
        cb.addItem('（请选择输出目标）', '')
        for tid, name, ok in gen.get('targets') or []:
            cb.addItem(name + ('' if ok else '（现在不可用）'), tid)
            if not ok:
                cb.model().item(cb.count() - 1).setEnabled(False)
        cb.setCurrentIndex(max(0, cb.findData(t.get('target') or '')))
        cb.setEnabled(bool(gen.get('targets')))
        cb.activated.connect(lambda _i: self.targetChosen.emit(cb.currentData() or ''))
        self.target_combo = cb
        again = CrystalButton('重新读取能力')
        again.setToolTip('重新读取后端能力与这款游戏的能力 / 遮罩目录（只属于本次会话，不写入工程）')
        again.clicked.connect(self.retryCaps)
        self._grid(f'输出目标 · {what}能力', [('输出到', cb), ('', A._row(again))])

    def _foot(self):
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
        box.addWidget(A._row(self.btn_apply, self.btn_revert))
        box.addWidget(self.status)
        box.addWidget(_wrap('按「应用修改」或 Enter 生效（可撤销）。'))
        self._v.addLayout(box)

    # ---- 草稿
    def _touch(self, f):
        self._touched.add(f)
        if self.rejected:
            self.mark(None, emit=False)
        self._refresh()

    def edits(self):
        out = {}
        for f in sorted(self._touched):
            v = self.value(f)
            if not A._same(v, self._orig.get(f)):
                out[f] = v
        return out

    def modified(self):
        return bool(self.edits())

    def commit(self):
        ed = self.edits()
        if not ed:
            if self._touched:
                self.revert()
            return True
        self.rejected = ''
        self.committed.emit(ed)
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

    def _status(self, emit):
        mod = self.modified()
        self.btn_apply.setEnabled(mod)
        self.btn_revert.setEnabled(mod or bool(self._touched))
        for btns in self._segs.values():
            for btn in btns.values():
                btn.setText(('● ' if btn.isChecked() else '') + btn.property('label'))
        if self.rejected:
            self.status.setText(f'没有应用：{self.rejected}')
            self.status.setStyleSheet(f'color: {C["err_text"]};')
        elif mod:
            self.status.setText('有还没应用的修改：' + '、'.join(FIELD_LABEL.get(f, f) for f in self.edits()))
            self.status.setStyleSheet(f'color: {C["warn"]};')
        else:
            self.status.setText('与工程里的值一致')
            self.status.setStyleSheet(f'color: {C["text_dim"]};')
        if emit:
            self.stateChanged.emit()


FIELD_LABEL = {'target': '对象', 'unit': '幅度单位', 'amp': '幅度', 'timing': '时长方式', 'dur': '总时长', 'curve': '节奏',
               'tx': '转场', 'mask': '遮罩', 'txdur': '转场时长', 'method': '方式'}


# ---------------------------------------------------------------- 点头面板
class NodEditor(_Panel):
    def __init__(self, P, sc, b, a, picks, caps, T=None):
        super().__init__(P, sc, b, a, picks, caps, T)
        self._build()
        self.revert(emit=False)

    def _build(self):
        P, sc, a = self.P, self.sc, self.a
        cb = A._Combo()
        for x in sc['actors']:
            why = '' if x['key'] == a['target'] else A.presence_why(P, sc, self.S0, self.b, x['key'], 'nod')
            cb.addItem(P.actor_name(x) + ('（这一拍不在场）' if why else ''), x['key'])
        cb.activated.connect(lambda _i: self._touch('target'))
        self._w['target'] = cb
        self.mode_lab = _wrap('', 'warn', px=12)
        reset = CrystalButton('恢复原作默认（75 脚本单位 · 原作时长 · 慢收尾）')
        reset.setToolTip('把幅度单位、幅度、时长、节奏填回原作默认值；按「应用修改」才写入（p 里其他字段保留）')
        reset.clicked.connect(self._reset)
        self.btn_reset = reset
        self.amp_hint, self.dur_hint = _wrap(''), _wrap('')
        self._grid('点头（一次，自动回位）', [
            ('对象', cb), ('现在', self.mode_lab), ('', A._row(reset)),
            ('幅度单位', self._seg('unit', tuple(UNIT_UI.items()))),
            ('幅度', A._row(self._num('amp', 1), _wrap(f'{M.NOD_AMP[0]}～{M.NOD_AMP[1]}'))), ('', self.amp_hint),
            ('时长', self._seg('timing', tuple(TIMING_UI.items()))),
            ('总时长', A._row(self._num('dur', 50, ' ms'))), ('', self.dur_hint),
            ('节奏', self._seg('curve', A.CURVES))])
        self.notes = self._notes_box()
        self._target_section('点头')
        self.cap_notes = self._notes_box()
        self._foot()

    def revert(self, emit=True):
        a, q = self.a, self.a['p']
        u0, tm0, _legacy = M.nod_mode(q)
        self._orig = {'target': a['target'], 'unit': u0, 'amp': q.get('amp'), 'timing': tm0, 'dur': a.get('dur'),
                      'curve': a.get('curve')}
        bl = [QSignalBlocker(w) for w in self._w.values()]
        try:
            cb = self._w['target']
            cb.setCurrentIndex(max(0, cb.findData(a['target'])))
            A.ActionEditor._show_num(self._w['amp'], q.get('amp'))
            A.ActionEditor._show_num(self._w['dur'], a.get('dur'))
            self._set_seg('unit', u0)
            self._set_seg('timing', tm0)
            self._set_seg('curve', a.get('curve'))
        finally:
            for x in bl:
                x.unblock()
        self._touched.clear()
        self.mark(None, emit=False)
        self._fill_notes()
        self._refresh(emit=emit)

    def value(self, f):
        if f == 'target':
            return self._w['target'].currentData()
        if f in ('unit', 'timing', 'curve'):
            return self._seg_value(f)
        return self._w[f].value()

    def _pick(self, field, v):
        if field == 'timing' and v == 'original':
            bl = QSignalBlocker(self._w['dur'])
            self._w['dur'].setValue(M.NOD_ORIG_DUR)
            bl.unblock()
            self._touched.add('dur')
        self._touch(field)

    def _touch(self, f):
        if f == 'dur' and self._seg_value('timing') == 'original' and self._w['dur'].value() != M.NOD_ORIG_DUR:
            self._set_seg('timing', 'fixed')        # 作者改了时长＝固定总时长（去掉原作时长）
            self._touched.add('timing')
        super()._touch(f)

    def _reset(self):
        bl = [QSignalBlocker(self._w[f]) for f in ('amp', 'dur')]
        try:
            self._w['amp'].setValue(NOD_DEF_P['amp'])
            self._w['dur'].setValue(NOD_DEF_DUR)
        finally:
            for x in bl:
                x.unblock()
        self._set_seg('unit', 'script')
        self._set_seg('timing', 'original')
        self._set_seg('curve', NOD_DEF_CURVE)
        self._touched.update(('unit', 'amp', 'timing', 'dur', 'curve'))
        self._touch('amp')

    def _refresh(self, emit=True):
        u, tm = self._seg_value('unit'), self._seg_value('timing')
        orig = (u == 'script' and tm == 'original' and self._w['amp'].value() == NOD_DEF_P['amp']
                and self._seg_value('curve') == NOD_DEF_CURVE)
        self.mode_lab.setText('原作默认（75 脚本单位 · 原作时长 · 慢收尾）' if orig else
                              '自定义：' + f'{UNIT_UI.get(u, "?")} · ' + (TIMING_UI.get(tm, '?')))
        self.mode_lab.setStyleSheet(f'color: {C["text"] if orig else C["warn"]};')
        self.btn_reset.setEnabled(not orig or self._w['dur'].value() != NOD_DEF_DUR)
        self.amp_hint.setText('输出目标脚本坐标单位（不是像素；预览按目标的 script_y_factor 换算）' if u == 'script' else
                              '1280×720 编辑画面的像素（旧写法没写单位时也是这个含义）')
        self.dur_hint.setText(f'原作时长：标称 {M.NOD_ORIG_DUR} ms，游戏开始时选每程 225 / 250 ms；改时长＝固定总时长' if tm == 'original'
                              else f'{M.NOD_DUR[0]}～{M.NOD_DUR[1]} ms 偶数，下点与回位各一半')
        self._status(emit)

    def _fill_notes(self):
        for box in (self.notes, self.cap_notes):
            while box.count():
                it = box.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
        P, sc, a, b, q = self.P, self.sc, self.a, self.b, self.a['p']

        def note(text, role='dim', box=self.notes):
            box.addWidget(_wrap(text, role))
        u, tm, legacy = M.nod_mode(q)
        note(NOD_ORIG_NOTE)
        note(NOD_CUSTOM_NOTE)
        if legacy:
            note('这个点头是旧写法（只有幅度、没写单位）：按编辑像素、固定时长，不当作原作脚本单位。', 'warn')
        note('只往下点一次再平滑回到原位，自动结束，不用选停止节拍；左右摇摆、上下往返是持续运动，要选停止节拍。')
        note('同一拍可以：这个角色的表情、镜头、台词 / 配音（点头可以跨过短台词自然做完）。'
             '同一角色的移动、缩放、景深、倾斜、换装、入场、退场、透明度、持续运动不能同拍；别的角色不受影响。')
        n = nod_next_note(P, sc, b, a)
        if n:
            note(n)
        for p in A.beat_problems(P, sc, self.picks, b, self.caps, self.T):
            if p['action'] == a['id']:
                note('检查：' + p['msg'], 'warn')
        g = TC.nod_gate(self.caps, u)
        if g['ok']:
            note(f'能力：输出目标支持这一种点头' + (f'（script_y_factor {g["factor"]:g}）' if u == 'script' else '') + '。',
                 box=self.cap_notes)
        else:
            note(f'能力：{g["why"]}。工程里的点头照样保存。', 'warn', self.cap_notes)
        if u == 'script' and g['factor'] is None:
            note('试演：没有 script_y_factor 时不画位移，写明「未能模拟」（不按 75 像素或 1.6875 代替）。', box=self.cap_notes)
        elif u == 'script':
            A0 = self.S0['actors'].get(a['target'])
            _px, why = PB.nod_pixels(P, sc, a, A0, g['factor']) if A0 else (None, '这一拍开始时不在场')
            note(f'试演：{why}。', box=self.cap_notes)


# ---------------------------------------------------------------- CG 转场面板
class CgTxEditor(_Panel):
    keepAction = Signal()       # 两份转场时「只保留动作里的转场」（主窗口按节拍改写，一条撤销记录）

    def __init__(self, P, sc, b, a, picks, caps, T=None):
        super().__init__(P, sc, b, a, picks, caps, T)
        self.thumbs = None          # (遮罩 ID) → {'state', 'pix'}：主窗口给（TargetCaps.thumb）
        self.st = cg_state(P, sc, picks, b, a, self.T)
        self.gate, self.why = cg_options(self.caps, a, self.st)
        self._build()
        self.revert(emit=False)

    def _build(self):
        P, a, q, st = self.P, self.a, self.a['p'], self.st
        rows = []
        if self.typ == 'cg':
            rows.append(('CG', P.asset_label(q.get('cg'))))
        elif self.typ == 'cgexit':
            rows.append(('退场颜色', f'{"白" if q.get("color") == "white" else "黑"}（旧字段{"，有转场时不再使用，原样保留" if st["valid"] else ""}）'))
        else:
            rows.append(('构图', f'{M.fmt_val(q.get("s"))}% · ({M.fmt_val(q.get("x"))}, {M.fmt_val(q.get("y"))}) · '
                                f'运动 {M.fmt_val(a.get("dur"))} ms'))
        rows.append(('', '其他参数只读。'))
        self._grid('CG 动作', rows)
        tc = A._Combo()
        names = dict(CG_TX_UI)
        for m, lab in CG_TX_UI:
            w = self.why.get(m, '')
            tc.addItem(lab + (f'（{w}）' if w else ''), m)
            if w:
                tc.model().item(tc.count() - 1).setEnabled(False)
                tc.setItemData(tc.count() - 1, w, Qt.ItemDataRole.ToolTipRole)
        own = st['own']
        if st['has'] and (not st['valid'] or own.get('type') not in names or self.why.get(own.get('type'))):
            tag = ('格式无效' if not st['valid'] else '与节拍的转场重复' if st['beat'] else '与同拍加载共用' if st['shared']
                   else '不在 CG 下拉里' if own.get('type') in M.CG_TX_HOLD else '这款游戏的能力里没有')
            tc.addItem(f'{M.cg_tx_text(own) if st["valid"] else M.trunc(M.fmt_val(own), 30)}（{tag}，保留原值，不当作黑场）', '__keep__')
        tc.activated.connect(lambda _i: self._on_tx())
        self._w['tx'] = tc
        mc = A._Combo()
        for it in self.gate['masks']:
            mc.addItem(f'{it["label"]} · {it["id"]}', it['id'])
        if own and own.get('type') == 'mask' and mc.findData(own.get('mask')) < 0:
            mc.addItem(f'{M.fmt_val(own.get("mask"))}（不在目录里，保留原值）', own.get('mask'))
        mc.activated.connect(lambda _i: (self._touch('mask'), self._show_thumb()))
        self._w['mask'] = mc
        self.thumb_lab = QLabel()
        self.thumb_lab.setMinimumHeight(10)
        self.mask_note = _wrap('')
        self.dur_hint = _wrap('')
        self._grid('转场', [('转场', tc), ('遮罩', mc), ('', self.thumb_lab), ('', self.mask_note),
                          ('时长', A._row(self._num('txdur', 100, ' ms'))), ('', self.dur_hint)])
        self.notes = self._notes_box()
        self._target_section('CG 转场')
        self._foot()

    def revert(self, emit=True):
        st = self.st
        own = st['own'] if st['valid'] else None
        keep = st['has'] and self._w['tx'].findData('__keep__') >= 0
        tx = '__keep__' if keep else (own['type'] if own else '')
        self._orig = {'tx': tx, 'mask': own.get('mask') if own and own.get('type') == 'mask' else None,
                      'txdur': own['duration_ms'] if own else None}
        bl = [QSignalBlocker(w) for w in self._w.values()]
        try:
            self._w['tx'].setCurrentIndex(max(0, self._w['tx'].findData(tx)))
            mc = self._w['mask']
            mc.setCurrentIndex(max(0, mc.findData(self._orig['mask'])))
            A.ActionEditor._show_num(self._w['txdur'], own['duration_ms'] if own else self._dur0(''))
        finally:
            for x in bl:
                x.unblock()
        self._touched.clear()
        self.mark(None, emit=False)
        self._fill_notes()
        self._refresh(emit=emit)

    def set_thumbs(self, fn):
        """遮罩缩略图的来源（主窗口的 TargetCaps.thumb）；设好后显示当前选中的遮罩。"""
        self.thumbs = fn
        self._show_thumb()

    def _dur0(self, ty):
        a = self.a
        if ty == 'cut':
            return 0
        return a['dur'] if a['type'] != 'cgxf' and M.is_int(a.get('dur')) and M.TX_MIN <= a['dur'] <= M.TX_MAX else TX_DEFAULT_MS

    def value(self, f):
        if f == 'tx':
            v = self._w['tx'].currentData()
            return self._orig['tx'] if v == '__keep__' else v
        if f == 'mask':
            return self._w['mask'].currentData() if self.value('tx') == 'mask' else self._orig['mask']
        return self._w['txdur'].value()

    def edits(self):
        out = super().edits()
        if out.get('tx') == '__keep__':
            out.pop('tx')
        if 'tx' in out and out['tx'] == 'mask' and 'mask' not in out:
            out['mask'] = self._w['mask'].currentData()
        if 'tx' in out and out['tx'] not in ('', 'cut') and 'txdur' not in out:
            out['txdur'] = self._w['txdur'].value()
        if self.value('tx') in ('', 'cut', '__keep__'):
            out.pop('txdur', None)
        return {k: (None if k == 'tx' and v == '' else v) for k, v in out.items()}

    def _on_tx(self):
        ty = self.value('tx')
        if ty not in ('', '__keep__'):
            w = self._w['txdur']
            bl = QSignalBlocker(w)
            if ty == 'cut':
                w.setValue(0)
            elif not (M.TX_MIN <= w.value() <= M.TX_MAX):
                w.setValue(self._dur0(ty))
            bl.unblock()
        self._touch('tx')
        self._show_thumb()

    def _show_thumb(self):
        m = self._w['mask'].currentData() if self.value('tx') == 'mask' else None
        e = self.thumbs(m) if (m and callable(self.thumbs)) else None
        if e and e.get('state') == 'ok' and e.get('pix') is not None:
            self.thumb_lab.setPixmap(e['pix'].scaledToHeight(min(90, e['pix'].height())))
            self.thumb_lab.setToolTip('原作遮罩图本身（不是转场完成后的画面）')
        else:
            self.thumb_lab.clear()
            self.thumb_lab.setText('读取遮罩缩略图…' if e and e.get('state') == 'loading' else
                                   f'缩略图读不到：{e.get("why")}' if e else '')

    def _refresh(self, emit=True):
        ty, st = self.value('tx'), self.st
        mask_on = ty == 'mask'
        self._w['mask'].setEnabled(mask_on and self._w['mask'].count() > 0)
        self._w['txdur'].setEnabled(ty not in ('', 'cut', '__keep__') and not st['beat'] and not st['shared'])
        self.mask_note.setText(('' if not mask_on else self.gate['mask_why'] or
                                '缩略图是原作的遮罩图本身，不是转场完成后的画面；预览不模拟遮罩效果。'))
        same = '动作时长与转场时长写成同一个值。' if self.typ != 'cgxf' else f'构图运动的时长（{M.fmt_val(self.a.get("dur"))} ms）另算，不改。'
        self.dur_hint.setText('不指定：沿用原来的 CG 渐显（时长＝动作时长）' if ty == '' else
                              '直切：0 ms' if ty == 'cut' else f'{M.TX_MIN}～{M.TX_MAX} ms；{same}')
        self._status(emit)

    def _fill_notes(self):
        box = self.notes
        while box.count():
            it = box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        P, sc, a, b, st = self.P, self.sc, self.a, self.b, self.st

        def note(text, role='dim'):
            box.addWidget(_wrap(text, role))
        if st['beat']:
            note(f'转场由所在的转场节拍负责（节拍 {P.beat_label(sc, b["id"])} · {M.TRANS_LABEL.get(b.get("method"), "转场")} '
                 f'{M.fmt_val(b.get("dur"))} ms），这一行停用；不自动改写成动作里的转场。')
            if st['has']:
                note('同一次切换写了两份转场（节拍＋动作）：没有自动删除。', 'err')
                fix = CrystalButton('只保留节拍的（去掉动作里的转场）')
                fix.setToolTip('从这个 CG 动作里去掉 p.transition（一条撤销记录）；节拍不变')
                fix.clicked.connect(self._keep_beat)
                box.addWidget(A._row(fix))
                # 只保留动作里的转场：这一拍就地改成等待节拍（作者明确点了才做；不能安全改时停用并写明原因）
                import desktop_transition_authoring as TA
                kp = TA.keep_action_plan(P, sc, self.picks, b, a, self.caps, self.T)
                keep = CrystalButton('只保留动作里的转场（这一拍改成等待节拍）')
                keep.setEnabled(kp['ok'])
                keep.setToolTip('一条撤销记录；节拍 ID、同拍动作与顺序、所在分支不变' if kp['ok'] else kp['why'])
                keep.clicked.connect(self._keep_action)
                self.btn_keep_action = keep
                box.addWidget(A._row(keep))
                note(TA.keep_action_text(b, a) if kp['ok'] else f'「只保留动作里的转场」现在不能用：{kp["why"]}',
                     'dim' if kp['ok'] else 'warn')
        elif st['shared']:
            lt = st['load_tx']
            note('与同拍的 CG 加载共用转场' + (f'（{M.cg_tx_text(lt)}）' if lt is not None and not M.cg_tx_problem(lt) else
                                          '（加载上还没指定，沿用原来的渐显）') + '：加载＋构图只在加载上写一份，这一行停用。')
            if st['has']:
                note('这个构图自己也写了转场：请改成「不指定」（加载上的那份负责）。', 'err')
        else:
            note('选了转场：这次由转场负责出现，CG 不再另外渐显（不会两次淡入）。一次应用＝一条撤销记录。')
            if st['covered'] and self.typ == 'cg':
                note('这一拍开始时画面被黑 / 白场遮住：CG 只能「直切（遮住时换好）」，揭开交给后面的「淡入恢复」节拍；'
                     '不指定时后端会拒绝遮盖下的 CG 加载（以生成检查为准）。', 'warn')
            if self.typ == 'cgexit':
                note('CG 退场选了转场＝回到显示 CG 之前保留的舞台（原来的背景与在场立绘），同一下不换另一张背景；'
                     '要换新舞台放到后面的节拍。没有转场时照旧按退场颜色变黑 / 白。')
            if self.typ == 'cgxf':
                note('单独的 CG 构图也可以选转场；构图运动在转场等待之前开始。')
        for w in COLOR_WORDS:
            note(w)
        g = self.gate
        if g['state'] != 'ok':
            note(f'能力：{g["why"]}。下拉只有「不指定」；工程里已有的转场照样保留。', 'warn')
        else:
            names = dict(CG_TX_UI)
            note('能力：输出目标可用 ' + '、'.join(names[m].rstrip('…') for m in g['methods'])
                 + (f'（遮罩 {len(g["masks"])} 个）' if g['masks'] else '') + '。')
            if 'mask' in g['methods'] and g['mask_why']:
                note(g['mask_why'], 'warn')
        for p in A.beat_problems(P, sc, self.picks, b, self.caps, self.T):
            if p['action'] == a['id']:
                note('检查：' + p['msg'], 'warn')
        note('试演：原作遮罩不模拟（直接切换）。')

    def _keep_action(self):
        """「只保留动作里的转场」：交给主窗口（右栏有还没应用的修改时主窗口先拦下）。"""
        self.keepAction.emit()

    def _keep_beat(self):
        """「只保留节拍的」：去掉动作里的 p.transition（作者明确点了才写入）。"""
        self._touched = {'tx'}
        bl = QSignalBlocker(self._w['tx'])
        self._w['tx'].setCurrentIndex(max(0, self._w['tx'].findData('')))
        bl.unblock()
        self._orig['tx'] = '__had__'
        self.commit()


def make_editor(P, sc, b, a, picks, caps, T=None):
    return NodEditor(P, sc, b, a, picks, caps, T) if a['type'] == 'nod' else CgTxEditor(P, sc, b, a, picks, caps, T)

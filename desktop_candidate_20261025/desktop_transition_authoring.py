# -*- coding: utf-8 -*-
"""第十三阶段：插入普通的转场节拍，与 CG 转场写了两份时的「只保留动作里的转场」。

插入转场节拍
・入口：时间轴「＋ 节拍…」→「转场节拍」、时间轴节拍的右键「在节拍 N 之后插入转场节拍」、菜单「＋ 节拍：转场…」。
  位置同「＋ 等待节拍」（desktop_edit.find_spot：选中节拍之后 / 选中选项＝展开的那条分支末尾 / 没选＝场景最后；空场景＝开头；
  场景最后是选项时不加），只在同一列（公共节拍或同一条分支），不跨分支或汇合。
・方式：黑场过渡 / 白场过渡 / 黑场淡出（保持）/ 白场淡出（保持）/ 淡入恢复 / 溶解 / 原作遮罩。新节拍＝{id, kind: transition, method,
  [mask,] dur: 800, actions: []}（同现行 Studio 的 Tb(method, 800)）。菜单直接点一种方式＝作者的选择；原作遮罩要先在对话框里选遮罩，
  确定后才写入，取消不改工程、不记入撤销、不占用 ID。
・原作遮罩只列「输出到」游戏的目录与目标回应都有的遮罩；未连接 / 读取中 / 读取失败 / 后台未载入 / 不支持时说明原因、不插入，
  不另造遮罩 ID，也不改用黑场。空的遮罩拍＝当前画面到当前画面。
・持续运动期间不能插入整幕转场（同现行 Studio 的持续运动检查）；插入后路线上新出现的检查问题与「画面一直被遮住」写成提示，
  不自动删改已有动作。

只保留动作里的转场（CG 转场写了两份：转场节拍＋CG 动作的 p.transition）
・作者明确点了才做：这一拍就地改成「等待动作完成」节拍（去掉节拍的 method / dur / mask），CG 动作的 p.transition 成为唯一的转场。
  节拍 ID、同拍的动作与顺序、所在的分支都不变，不移动、不拆分；一次操作＝一条撤销记录。
・不能安全改的情况说明原因、不修改：动作里的转场无效；CG 加载 / 退场的动作时长与转场时长不一致；动作是与同拍加载共用的构图；
  这一拍还有别的 CG 动作也写了转场；还有其他画面动作（背景、角色、镜头等，原来由节拍的整幕转场一起遮住 / 揭开）；
  节拍是跨节拍的遮盖状态（黑场淡出 / 白场淡出 / 淡入恢复）而动作里的方式不同；改了之后路线上出现新的检查问题。
"""
from __future__ import annotations

import copy

from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout

import desktop_edit as E
import desktop_model as M
import desktop_playback as PB
import desktop_target_caps as TC
from desktop_theme import CrystalButton, make_label

INSERT_METHODS = (('black_return', '黑场过渡（完整一次）'), ('white_return', '白场过渡（完整一次）'),
                  ('black_out', '黑场淡出（保持黑屏）'), ('white_out', '白场淡出（保持白屏）'), ('reveal', '淡入恢复'),
                  ('dissolve', '溶解'), ('mask', '原作遮罩…'))
INSERT_DEFAULT_MS = 800          # 同现行 Studio 插入转场节拍的 Tb(method, 800)
METHOD_NOTE = {'black_return': '一拍里完成变暗再变亮，不用再加「淡入恢复」。',
               'white_return': '一拍里完成变白再变亮，不用再加「淡入恢复」。',
               'black_out': '停在黑屏：可以在后面的节拍里换背景等，再用「淡入恢复」显示。',
               'white_out': '停在白屏：可以在后面的节拍里换背景等，再用「淡入恢复」显示。',
               'reveal': '从黑 / 白屏恢复显示。',
               'dissolve': '整幕溶解一次。',
               'mask': '用输出目标的原作遮罩整幕过渡一次；空的遮罩拍＝当前画面到当前画面（不会变黑）。'}
HOLD = ('black_out', 'white_out', 'reveal')


def _fail(why):
    return {'ok': False, 'why': why, 'fields': None, 'warn': [], 'label': '', 'changes': []}


def _prev_ref(P, sc, where):
    """插入位置前面那一拍的 ID（None＝场景开头）。"""
    if 'after' in where:
        return where['after']
    if 'cid' in where:
        cb = P.beat(sc, where['cid'])
        bs = cb['options'][where['k']]['beats'] if M.is_track_choice(cb) else []
        return bs[-1]['id'] if bs else where['cid']
    if 'before' in where:
        h = P.beat_home(sc, where['before'])
        if not h:
            return None
        if h['i'] > 0:
            return h['arr'][h['i'] - 1]['id']
        return h['cb']['id'] if h['cb'] is not None else None
    return None


def spot_state(P, sc, picks, where, T=None):
    """插入位置开始时的舞台状态。(状态, '') ；前一拍不在当前时间轴的路线上＝(None, 说明)。"""
    T = T or P.timing(sc, picks)
    ref = _prev_ref(P, sc, where)
    if ref is None:
        return PB.initial_state(P, sc), ''
    B = T.by_id.get(ref)
    if B is None:
        return None, '插入位置不在当前时间轴的路线上：没有检查持续运动与遮盖状态'
    return PB.state_after(P, sc, picks, B.i, T), ''


def plan_insert(P, sc, picks, spot, choice, caps=None):
    """检查要插入的转场节拍（不改工程）。choice＝{method, dur?, mask?}。
    返回 {'ok', 'why', 'fields': {method, dur, mask?}, 'warn': [提示], 'label'}。"""
    import desktop_actions as A
    if not M.is_obj(spot) or spot.get('kind') != 'insert' or spot.get('where') is None:
        return _fail((spot or {}).get('text') or '这里不能插入节拍')
    m = (choice or {}).get('method')
    if m not in M.TRANS_LABEL:
        return _fail('请选择转场方式')
    d = choice.get('dur', INSERT_DEFAULT_MS)
    if not M.is_int(d) or d < M.TX_MIN or d > M.TX_MAX:
        return _fail(f'转场时长要是 {M.TX_MIN}～{M.TX_MAX} 的整数毫秒')
    fields = {'method': m}
    if m == 'mask':
        g = TC.stm_gate(caps)
        if g['state'] != 'ok':
            return _fail(f'原作遮罩现在不能用：{g["why"]}。没有插入（不改用黑场）')
        mk = choice.get('mask')
        if mk not in {x['id'] for x in g['masks']}:
            return _fail('请从输出目标的遮罩目录里选一个遮罩' + (f'（{g["mask_why"]}）' if g['mask_why'] else ''))
        fields['mask'] = mk
    fields['dur'] = int(d)
    where = spot['where']
    S, off = spot_state(P, sc, picks, where)
    warn = [off] if off else []
    if S is not None and S.get('sway'):
        k, w = next(iter(S['sway'].items()))
        frm = P.beat_label(sc, w['from']) if w.get('from') and P.beat(sc, w['from']) else '?'
        return _fail(f'「{P.target_name(sc, k)}」从节拍 {frm} 开始的持续运动还没停：运动期间不能有整幕转场，'
                     '请插在停止节拍或之后。没有插入')
    sc2 = copy.deepcopy(sc)
    nb = dict({'id': '__new_transition__', 'kind': 'transition'}, **fields, actions=[])
    if not E.place_beat(P, sc2, where, nb):
        return _fail('插入位置已经不存在，请重新选择节拍')
    warn += A.brief_warn(msg for k, msg in A.route_new(P, sc, sc2, picks, caps).items() if k[2] != nb['id'])
    if S is not None:
        covered = (S.get('cover') or {}).get('a', 0) >= 1
        if m == 'reveal' and not covered:
            warn.append('插入位置开始时画面没有被黑 / 白场遮住：「淡入恢复」不会有变化')
        if m in ('black_out', 'white_out') and covered:
            warn.append('插入位置开始时画面已经被遮住')
        if m in ('black_out', 'white_out'):
            T2 = P.timing(sc2, picks)
            if T2.beats and PB.state_after(P, sc2, picks, T2.beats[-1].i, T2)['cover']['a'] >= 1 and not (
                    P.timing(sc, picks).beats and PB.state_after(P, sc, picks, P.timing(sc, picks).beats[-1].i)['cover']['a'] >= 1):
                warn.append('之后没有「淡入恢复」：到场景结束画面都被遮住（可以在后面插入「淡入恢复」）')
    label = f'插入转场节拍（{M.TRANS_LABEL[m]}{" " + fields["mask"] if m == "mask" else ""} · {fields["dur"]}ms）'
    return {'ok': True, 'why': '', 'fields': fields, 'warn': warn, 'label': label, 'changes': []}


# ---------------------------------------------------------------- 只保留动作里的转场
def keep_action_plan(P, sc, picks, b, a, caps=None, T=None):
    """「只保留动作里的转场」：返回 {'ok', 'why', 'changes': [(节拍字段, 值)，'-名'＝去掉], 'label'}（交给 EditSession.edit_beat）。"""
    import desktop_actions as A
    import desktop_cg_nod as CN
    if not M.is_obj(b) or b.get('kind') != 'transition':
        return _fail('这一拍不是转场节拍：没有两份转场')
    if not CN.is_cg(a) or not any(x is a for x in b['actions']):
        return _fail('只有转场节拍里的 CG 动作可以这样做')
    if 'transition' not in a['p']:
        return _fail('这个 CG 动作里没有写转场：转场只由节拍负责，不需要处理')
    tx = a['p']['transition']
    why = M.cg_tx_problem(tx)
    if why:
        return _fail(f'动作里的转场无效：{why}。原值保留，不能由它负责；可以用「只保留节拍的」')
    lab = M.TYPE_LABEL[a['type']]
    if a['type'] != 'cgxf' and not M.num_eq(a.get('dur'), tx['duration_ms']):
        return _fail(f'{lab}的时长 {M.fmt_val(a.get("dur"))} ms 与它的转场时长 {tx["duration_ms"]} ms 不一致：'
                     '请先在右栏把两者改成一致。没有修改')
    loads = [y for y in b['actions'] if M.is_obj(y) and y.get('target') == 'stage' and y.get('type') == 'cg']
    if a['type'] == 'cgxf' and loads:
        return _fail('这个构图与同拍的 CG 加载共用转场：不能由构图单独负责（加载＋构图只在加载上写一份）。没有修改')
    others = [y for y in b['actions'] if y is not a and CN.is_cg(y) and 'transition' in y['p']]
    if others:
        return _fail(f'这一拍还有别的 CG 动作（{"、".join(M.TYPE_LABEL[y["type"]] for y in others)}）也写了转场：'
                     '不能安全地只留一份，没有修改')
    block = []
    for y in b['actions']:
        if y is a or not M.is_obj(y) or y.get('target') == 'audio':
            continue
        if a['type'] == 'cg' and y.get('target') == 'cgview' and y.get('type') == 'cgxf':
            continue                     # 加载＋构图：共用加载上的那一份
        block.append(M.TYPE_LABEL.get(y.get('type'), '动作'))
    if block:
        return _fail(f'这一拍还有「{"、".join(dict.fromkeys(block))}」：它们原来由节拍的整幕转场一起遮住 / 揭开，'
                     '改成等待节拍会改变它们的效果。没有修改（可以用「只保留节拍的」）')
    m = b.get('method')
    if m in HOLD and tx['type'] != m:
        return _fail(f'节拍是「{M.TRANS_LABEL[m]}」（跨节拍的遮盖状态），动作里的是「{M.cg_tx_text(tx)}」：'
                     '改成等待节拍会改变后面各拍的画面。没有修改（可以用「只保留节拍的」）')
    changes = [('kind', 'wait')] + [('-' + k, None) for k in ('method', 'mask', 'dur') if k in b]
    b2 = copy.deepcopy(b)
    for k, v in changes:
        if k.startswith('-'):
            b2.pop(k[1:], None)
        else:
            b2[k] = v
    new = A.new_problems(A.beat_problems(P, sc, picks, b, caps, T), A.beat_problems(P, sc, picks, b2, caps, T))
    if not new:
        sc2 = copy.deepcopy(sc)
        bb = P.beat(sc2, b['id'])
        for k, v in changes:
            if k.startswith('-'):
                bb.pop(k[1:], None)
            else:
                bb[k] = v
        later = A.route_new(P, sc, sc2, picks, caps)
        new = [{'msg': msg} for msg in later.values()]
    if new:
        return _fail(f'{new[0]["msg"]}。没有修改')
    return {'ok': True, 'why': '', 'fields': None, 'warn': [], 'changes': changes, 'label': f'只保留动作里的转场（{lab}）'}


def keep_action_text(b, a):
    """面板上的一句：会改什么。"""
    tx = a['p'].get('transition')
    return (f'这一拍从「{M.TRANS_LABEL.get(b.get("method"), "转场")}{" " + str(b.get("mask")) if b.get("method") == "mask" else ""} '
            f'{M.fmt_val(b.get("dur"))} ms」转场节拍改成「等待动作完成」节拍，由动作里的「{M.cg_tx_text(tx)}」负责这次切换；'
            '节拍 ID、同拍动作与顺序、所在分支不变。')


# ---------------------------------------------------------------- 插入对话框
class TransitionInsertDialog(QDialog):
    """插入转场节拍：方式 / 原作遮罩 / 时长。按「插入」才检查并交给主窗口写入；取消不改工程。"""

    def __init__(self, P, sc, picks, spot, where_text, caps, method=None, thumbs=None, parent=None):
        super().__init__(parent)
        import desktop_actions as A
        self.P, self.sc, self.picks, self.spot, self.caps = P, sc, picks, spot, caps
        self.thumbs = thumbs
        self.result_choice = None
        self.gate = TC.stm_gate(caps)
        self.setWindowTitle('插入转场节拍')
        self.setStyleSheet(A.EDITOR_QSS)
        v = QVBoxLayout(self)
        v.addWidget(make_label(f'位置：{where_text}', 'dim', px=12, wrap=True))
        mc = A._Combo()
        for k, lab in INSERT_METHODS:
            why = self.gate['why'] if k == 'mask' and self.gate['state'] != 'ok' else ''
            mc.addItem(lab + (f'（{why}）' if why else ''), k)
            if why:
                mc.model().item(mc.count() - 1).setEnabled(False)
        mc.setCurrentIndex(max(0, mc.findData(method or 'black_return')))
        mc.activated.connect(lambda _i: self._refresh())
        kc = A._Combo()
        for it in self.gate['masks']:
            kc.addItem(f'{it["label"]} · {it["id"]}', it['id'])
        kc.activated.connect(lambda _i: self._refresh())
        dur = A.NumBox(100, ' ms')
        dur.setValue(INSERT_DEFAULT_MS)
        self.method, self.mask, self.dur = mc, kc, dur
        self.thumb = QLabel()
        self.note = make_label('', 'dim', px=11, wrap=True)
        self.status = make_label('', 'warn', px=12, wrap=True)
        for key, w in (('方式', mc), ('遮罩', kc), ('', self.thumb), ('时长', dur)):
            row = QHBoxLayout()
            k = make_label(key, 'key', px=12)
            k.setMinimumWidth(40)
            row.addWidget(k)
            row.addWidget(w, 1)
            v.addLayout(row)
        v.addWidget(self.note)
        v.addWidget(make_label('按「插入」才写入工程（一条撤销记录）；取消不改工程。插入后可以在右栏再改方式、遮罩与时长。', 'dim', px=11, wrap=True))
        v.addWidget(self.status)
        btns = QHBoxLayout()
        self.ok = CrystalButton('插入', primary=True)
        self.ok.clicked.connect(self.try_accept)
        cancel = CrystalButton('取消')
        cancel.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(self.ok)
        btns.addWidget(cancel)
        v.addLayout(btns)
        self.setMinimumWidth(420)
        self._refresh()

    def choice(self):
        c = {'method': self.method.currentData(), 'dur': self.dur.value()}
        if c['method'] == 'mask':
            c['mask'] = self.mask.currentData()
        return c

    def _refresh(self):
        m = self.method.currentData()
        self.mask.setEnabled(m == 'mask' and self.mask.count() > 0)
        g = self.gate
        txt = METHOD_NOTE.get(m, '')
        if m == 'mask':
            txt += ' ' + (g['mask_why'] or g['why'] if (g['state'] != 'ok' or g['mask_why']) else
                          '只列「输出到」游戏的目录与目标回应都有的遮罩；缩略图是遮罩图本身，不代表游戏里的转场画面已核对。')
        self.note.setText(txt)
        e = self.thumbs(self.mask.currentData()) if (m == 'mask' and callable(self.thumbs) and self.mask.currentData()) else None
        if e and e.get('state') == 'ok' and e.get('pix') is not None:
            self.thumb.setPixmap(e['pix'].scaledToHeight(min(70, e['pix'].height())))
        else:
            self.thumb.clear()
            self.thumb.setText('' if not e else '读取遮罩缩略图…' if e.get('state') == 'loading' else f'缩略图读不到：{e.get("why")}')
        self.status.setText('')

    def try_accept(self):
        """检查通过才关闭（不通过时写明原因，留在对话框里）。"""
        plan = plan_insert(self.P, self.sc, self.picks, self.spot, self.choice(), self.caps)
        if not plan['ok']:
            self.status.setText(plan['why'])
            return False
        self.result_choice = self.choice()
        self.accept()
        return True

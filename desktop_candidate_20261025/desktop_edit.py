# -*- coding: utf-8 -*-
"""台词编辑（第二阶段）：插入台词 / 等待节拍、修改说话人与正文、撤销 / 重做、另存为。
第五阶段：镜头 / 移动 / 表情动作的修改与添加（规则与检查在 desktop_actions；这里只写入并记入同一套历史）。
第六阶段：这三种动作的移到前 / 后节拍、复制、删除（规则在 desktop_action_ops）。
第七～九阶段：入场 / 退场 / 透明度、缩放 / 景深 / 倾斜、换装同样经过这里（同一套历史）。

规则按现行 Studio（references_current_studio.html 的 uid / lineSpot / insertBeat / mergeGuard / commit / projectDoc）：
・新节拍 ID＝'b' + 36 进制计数；计数越过工程里所有 b… / x… / t… 形式的 ID，并且再与全工程已有 ID 比对，不重复。
・插入在节拍所在的那一列（公共节拍或同一条分支）。选中选项节拍＝时间轴展开的那条分支末尾；没选节拍＝场景最后；
  场景最后是选项时不加（会把「各自结束」变成共用后续），只提示；要加的位置已经有空台词＝直接用它，不再多加空拍。
  不会自动新建分支或场景。插入后，原本与位置一致的选项出口（merge）跟着更新到新位置。
・历史按场景快照记录（最多 300 步）；内容没有变化的操作不记入，也不算修改。
・另存为：整份文档原样写出（未知字段保留），只更新 generator / savedAt / contentHash；写出前用同一套载入检查自检；
  用 QSaveFile 写入（不允许直接写的退路），本次会话打开过的原工程文件路径一律不能被覆盖。
"""
from __future__ import annotations

import copy
import datetime
import os
import re

from PySide6.QtCore import QIODevice, QSaveFile

import desktop_model as M

HIST_MAX = 300
GENERATOR = 'FVP Studio 桌面候选版（台词与镜头 / 移动 / 表情编辑）'
NOTICE = '工坊工程文件：只含编辑数据与素材 / 身体 ID，不含图像，不是游戏文件；保存成功不代表已写回游戏。'
_UID_RE = re.compile(r'[bxt]([0-9a-z]{1,8})')
_DIGITS = '0123456789abcdefghijklmnopqrstuvwxyz'


def base36(n):
    s = ''
    while True:
        n, r = divmod(n, 36)
        s = _DIGITS[r] + s
        if not n:
            return s


def blank_line(b):
    """还没写的台词：没有文字、动作、配音、路线标记的台词节拍（「＋台词」直接用它）。"""
    return (M.is_obj(b) and b.get('kind') == 'line' and not str(b.get('text') or '').strip() and not b.get('actions')
            and not b.get('voice') and not (isinstance(b.get('effects'), list) and b['effects']))


def line_text_problem(text):
    """台词正文能否写入工程文件（与载入检查相同的限制）；'' ＝可以。"""
    if not isinstance(text, str):
        return '台词必须是文字'
    if re.match(r'\s*data:', text, re.I):
        return '台词不能以「data:」开头（工程文件不接受嵌入数据的写法）'
    if len(text) * 2 > M.FILE_MAX_STR and M._u16len(text) > M.FILE_MAX_STR:
        return f'台词过长（上限 {M.FILE_MAX_STR} 字）'
    return ''


def speaker_choices(P, sc):
    """说话人：旁白 / 洋 / ？？？＋本场景角色＋其他已登记角色（与现行 Studio 的 speakerOptions 相同；没有立绘的角色也能选）。"""
    in_scene = []
    for a in sc['actors']:
        if a['char'] not in in_scene and P.char(a['char']):
            in_scene.append(a['char'])
    others = [c['id'] for c in P.cast if c['id'] not in in_scene]
    fixed = [('narration', '旁白'), ('you', '洋（主角·无立绘）'), ('unknown', '？？？')]
    return fixed, [(c, P.char(c)['name']) for c in in_scene], [(c, P.char(c)['name']) for c in others]


BEAT_OPS_KINDS = ('line', 'wait', 'transition', 'intro', 'movie', 'ed', 'choice')   # 可以上移 / 下移 / 删除的节拍（选项连同分支）


# ---------------------------------------------------------------- 选项出口（mergeGuard）
def merge_at(arr, i):
    nx = arr[i + 1] if i + 1 < len(arr) else None
    return {'type': 'beat', 'target': nx['id']} if M.is_obj(nx) else {'type': 'end'}


def same_merge(m, e):
    if not M.is_obj(m) or m.get('type') != e['type']:
        return False
    return len(m) == 1 if e['type'] == 'end' else (m.get('target') == e['target'] and len(m) == 2)


def merge_guard(P, sc):
    """调整节拍前记下出口与位置一致的选项节拍，调整后只把这些（和没有出口的）更新到新位置；原本就不一致的保持原样。"""
    ok = {b['id'] for b, arr, i, *_ in P.each_beat(sc) if M.is_track_choice(b) and same_merge(b.get('merge'), merge_at(arr, i))}

    def sync():
        for b, arr, i, *_ in P.each_beat(sc):
            if M.is_track_choice(b) and (b['id'] in ok or 'merge' not in b):
                want = merge_at(arr, i)
                if not same_merge(b.get('merge'), want):
                    b['merge'] = want
    return sync


# ---------------------------------------------------------------- 插入位置
def branch_text(h):
    if not h or h['cb'] is None:
        return ''
    o = h['cb']['options'][h['k']]
    return f'（选项 {h["k"] + 1}「{M.trunc(o.get("label", ""), 8)}」分支）'


def find_spot(P, sc, beat_id, picks, mode='after', reuse_blank=True):
    """「＋台词」加在哪里。返回 {'kind': 'insert'|'use'|'block', 'where': …, 'beat': …, 'text': 位置说明}。"""
    def use(b, text):
        return {'kind': 'use', 'beat': b['id'], 'where': None, 'text': text}

    if beat_id:
        b, h = P.beat(sc, beat_id), P.beat_home(sc, beat_id)
        if b is not None and h is not None:
            no, br = P.beat_label(sc, beat_id), branch_text(h)
            arr, i = h['arr'], h['i']
            if reuse_blank and blank_line(b):
                return use(b, f'节拍 {no}（还是空的）')
            if mode == 'before':
                prev = arr[i - 1] if i > 0 else None
                if reuse_blank and blank_line(prev):
                    return use(prev, f'节拍 {P.beat_label(sc, prev["id"])}（还是空的）')
                return {'kind': 'insert', 'where': {'before': beat_id}, 'beat': None, 'text': f'节拍 {no} 之前{br}'}
            if M.is_track_choice(b):
                k = P.pick_of(b, picks)
                o = b['options'][k]
                last = o['beats'][-1] if o['beats'] else None
                if reuse_blank and blank_line(last):
                    return use(last, f'选项 {k + 1} 分支的空台词')
                return {'kind': 'insert', 'where': {'cid': b['id'], 'k': k}, 'beat': None,
                        'text': f'节拍 {no} 的选项 {k + 1}「{M.trunc(o.get("label", ""), 8)}」分支末尾'}
            nx = arr[i + 1] if i + 1 < len(arr) else None
            if reuse_blank and blank_line(nx):
                return use(nx, f'节拍 {P.beat_label(sc, nx["id"])}（还是空的）')
            return {'kind': 'insert', 'where': {'after': beat_id}, 'beat': None, 'text': f'节拍 {no} 之后{br}'}
    beats = sc['beats']
    if not beats:
        return {'kind': 'insert', 'where': {}, 'beat': None, 'text': '场景开头（还没有节拍）'}
    last = beats[-1]
    if reuse_blank and blank_line(last):
        return use(last, f'节拍 {len(beats)}（还是空的）')
    if M.is_track_choice(last):
        return {'kind': 'block', 'where': None, 'beat': last['id'], 'text': '场景最后是选项：先在时间轴选中要接着写的节拍或分支'}
    return {'kind': 'insert', 'where': {'after': last['id']}, 'beat': None, 'text': f'场景最后（节拍 {len(beats)} 之后）'}


def place_beat(P, sc, where, beat):
    """把节拍放到 find_spot 给的位置（同一列：公共节拍或同一条分支；不跨分支 / 汇合）。False＝位置已经不存在。
    插入后按 merge_guard 更新原本与位置一致的选项出口（同现行 Studio 的 insertBeat）。检查用的场景副本也用它。"""
    sync = merge_guard(P, sc)
    if 'cid' in where:
        cb = P.beat(sc, where['cid'])
        if not M.is_track_choice(cb):
            return False
        cb['options'][where['k']]['beats'].append(beat)
    elif 'after' in where or 'before' in where:
        h = P.beat_home(sc, where.get('after') or where.get('before'))
        if not h:
            return False
        h['arr'].insert(h['i'] + (1 if 'after' in where else 0), beat)
    else:
        sc['beats'].insert(0, beat)
    sync()
    return True


PROJECT_KEY = '__project__'    # dirty_scenes 里的标记：场景以外的工程部分（章节、设置、素材登记、路线标记）有未保存的修改


def doc_errors(data):
    """工程数据（project 对象）按载入检查（M.check_project_doc，不放宽）得到的错误 [(路径, 说明)]。
    在深拷贝上检查：检查时的规范化不写回工程。"""
    errs = []
    M.check_project_doc({'schema': M.PROJECT_SCHEMA, 'project': copy.deepcopy(data)},
                        lambda p, m: errs.append((p, m)), lambda _p, _m: None)
    return errs


_UNSET = object()


# ---------------------------------------------------------------- 编辑会话（历史与未保存状态）
class EditSession:
    def __init__(self, P):
        self.P = P
        self.revision = 0
        self.undo_stack, self.redo_stack = [], []
        self._ids = None
        self._uidn = None
        self._base = None
        self._pbase = _UNSET
        self.dirty_scenes = set()
        self.saved_path = ''
        self.refused = ''            # 节拍移动 / 删除在写入时被再次检查拦下的原因（desktop_beat_ops 的 guard）
        self._set_baseline()

    def _ensure_ids(self):
        if self._ids is None:
            self._ids = self._collect_ids()
            self._uidn = self._bump()

    def _ensure_baseline(self):
        if self._base is None:
            self._base = {sid: M.js_stringify(sc) for sid, sc in self.P.scenes.items()}
        if self._pbase is _UNSET:
            self._pbase = self._proj_key()

    def _collect_ids(self):
        P, ids = self.P, set()
        for c in P.cast:
            ids.add(c['id'])
            ids.update(b['id'] for b in c['bodies'])
        for ch in P.chapters:
            ids.add(ch['id'])
        for coll in (P.external_graphics, P.audio_assets, P.variables, P.scenes):
            ids.update(coll.keys())
        for sc in P.scenes.values():
            ids.update(a['key'] for a in sc['actors'])
            for b, *_ in P.each_beat(sc):
                ids.add(b['id'])
                ids.update(a['id'] for a in b['actions'])
                if M.is_track_choice(b):
                    ids.update(o['track_id'] for o in b['options'])
        return ids

    def _bump(self):
        top = 0
        for sc in self.P.scenes.values():
            for b, *_ in self.P.each_beat(sc):
                found = [b['id']] + [a['id'] for a in b['actions']]
                if M.is_track_choice(b):
                    found += [o['track_id'] for o in b['options']]
                for x in found:
                    m = _UID_RE.fullmatch(x) if isinstance(x, str) else None
                    if m:
                        top = max(top, int(m.group(1), 36))
        return top + 1

    def new_id(self, prefix='b'):
        self._ensure_ids()
        while True:
            cand = prefix + base36(self._uidn)
            self._uidn += 1
            if cand not in self._ids:
                self._ids.add(cand)
                return cand

    def _set_baseline(self):
        self._base = None
        self._pbase = _UNSET
        self.dirty_scenes.clear()

    def _proj_key(self):
        """场景以外的工程部分（标题、章节、角色、素材登记、路线标记……）：章节 / 工程设置的修改按它判断是否未保存。"""
        return M.js_stringify({k: v for k, v in self.P.data.items() if k != 'scenes'})

    def _touch_all(self):
        self._ensure_baseline()
        cur = {sid for sid in set(self._base) | set(self.P.scenes)
               if (M.js_stringify(self.P.scenes[sid]) if sid in self.P.scenes else None) != self._base.get(sid)}
        if self._proj_key() != self._pbase:
            cur.add(PROJECT_KEY)
        self.dirty_scenes.clear()
        self.dirty_scenes.update(cur)

    # ---- 第十九阶段：写入后按载入检查再查一次（不放宽检查；有新的错误＝不写入，原因放在 self.refused）
    def _new_error(self, base):
        """写入后新出现的载入检查错误（第一条说明，没有＝''）。base＝改前的错误列表，或算出它的函数
        （改后没有任何错误时结果一定是 ''，不必再查改前）。"""
        now = doc_errors(self.P.data)
        if not now:
            return ''
        seen = {m for _p, m in (base() if callable(base) else base)}
        return next((m for _p, m in now if m not in seen), '')

    def commit_checked(self, label, sid, fn, sel_before, sel_after, guard=None):
        """同 _commit（场景快照，一条撤销记录），另外在写入后的整份工程上跑载入检查：出现新的错误就整次还原。
        guard(改前副本, 改后) → 原因：再按动作检查（所有能走到的分支路线等）查一次，有原因也整次还原。
        失败 / 没有变化时 ID 编号也退回（不留下用过的编号）。"""
        self.refused = ''
        self._ensure_ids()
        base = doc_errors(self.P.data)
        uid = (self._uidn, set(self._ids))

        def run(sc):
            pre = copy.deepcopy(sc) if guard else None
            if fn(sc) is False:
                return False
            bad = self._new_error(base) or (guard(pre, sc) if guard else '')
            if bad:
                self.refused = bad
                return False
        ok = self._commit(label, sid, run, sel_before, sel_after)
        if not ok:
            self._uidn, self._ids = uid
        return ok

    def commit_project(self, label, fn, sel_before=(None, None), sel_after=(None, None), view=(None, None)):
        """章节 / 场景 / 工程设置：整份 project 的快照（一条撤销记录）。fn(data) 直接改 P.data，返回 False＝不改。
        写入后跑载入检查，有新的错误＝整份还原（原因放在 self.refused）；没有变化 / 失败时历史、ID 编号、未保存状态都不变。
        view＝(撤销后显示的场景, 重做后显示的场景)。不写任何文件。
        fn.keys＝fn 只改这些顶层键（场景与其他部分都不碰）：走 _commit_part（检查相同，历史只记这些键）。"""
        keys = getattr(fn, 'keys', None)
        if keys:
            return self._commit_part(label, tuple(keys), fn, sel_before, sel_after, view)
        P = self.P
        self.refused = ''
        self._ensure_ids()
        self._ensure_baseline()
        before = copy.deepcopy(P.data)
        uid = (self._uidn, set(self._ids))
        ok = fn(P.data) is not False
        if ok:
            P.reindex()
            bad = self._new_error(lambda: doc_errors(before))     # 改前的错误：只在改后有错误时才查（before 与改前内容相同）
            if bad:
                self.refused, ok = bad, False
        if ok and M.js_stringify(before) == M.js_stringify(P.data):
            ok = False
        if not ok:
            self._restore_project(before, own=True)
            self._uidn, self._ids = uid
            return False
        self.revision += 1
        self.undo_stack.append({'label': label, 'scene': None, 'project': True, 'before': before, 'after': copy.deepcopy(P.data),
                                'sel_before': sel_before, 'sel_after': sel_after, 'view': view})
        if len(self.undo_stack) > HIST_MAX:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self._touch_all()
        return True

    def _restore_project(self, snap, own=False):
        """own＝snap 不再被别处引用（写入失败时的改前副本），直接放回，不再复制。"""
        P = self.P
        P.data.clear()
        P.data.update(snap if own else copy.deepcopy(snap))
        P.reindex()
        self._touch_all()

    # ---- 只改几个顶层键的工程修改（工程设置：标题 / CG 测试场景；章节属性：chapters）
    def _part(self, keys):
        """局部快照：顶层键的顺序＋这些键的深拷贝（没有的键不记）。不是整份工程，不能当 project 数据用。"""
        d = self.P.data
        return {'order': list(d), 'data': {k: copy.deepcopy(d[k]) for k in keys if k in d}}

    def _part_same(self, keys, snap):
        d = self.P.data
        return (M.js_keys(dict.fromkeys(snap['order'])) == M.js_keys(d)
                and M.js_stringify(snap['data']) == M.js_stringify({k: d[k] for k in keys if k in d}))

    def _part_data(self, keys, snap, own=False):
        """把这些键换回 snap 里的值、顶层顺序按 snap 的工程数据（其他键仍是当前的对象）。"""
        d, s = self.P.data, snap['data']
        return {k: (s[k] if own else copy.deepcopy(s[k])) if k in keys else d[k] for k in snap['order'] if k in s or k in d}

    def _restore_part(self, keys, snap, own=False):
        P = self.P
        items = self._part_data(keys, snap, own)
        P.data.clear()
        P.data.update(items)
        P.reindex()

    def _touch_project(self):
        """场景没有动过：场景的未保存标记不变，只重新判断场景以外的部分。"""
        self._ensure_baseline()
        if self._proj_key() != self._pbase:
            self.dirty_scenes.add(PROJECT_KEY)
        else:
            self.dirty_scenes.discard(PROJECT_KEY)

    def _commit_part(self, label, keys, fn, sel_before, sel_after, view):
        """同 commit_project（写入后整份工程跑载入检查，有新错误＝还原；没有变化 / 失败＝历史、ID 编号、未保存状态都不变），
        但 fn 只改 keys 这些顶层键：撤销记录只存这些键与顶层顺序（'part'，没有 'project'：不是整份快照），场景标记不重算。"""
        P = self.P
        self.refused = ''
        self._ensure_ids()
        self._ensure_baseline()
        before = self._part(keys)
        uid = (self._uidn, set(self._ids))
        ok = fn(P.data) is not False
        if ok:
            P.reindex()
            bad = self._new_error(lambda: doc_errors(self._part_data(keys, before)))
            if bad:
                self.refused, ok = bad, False
        if ok and self._part_same(keys, before):
            ok = False
        if not ok:
            self._restore_part(keys, before, own=True)
            self._uidn, self._ids = uid
            return False
        self.revision += 1
        self.undo_stack.append({'label': label, 'scene': None, 'part': keys, 'before': before, 'after': self._part(keys),
                                'sel_before': sel_before, 'sel_after': sel_after, 'view': view})
        if len(self.undo_stack) > HIST_MAX:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self._touch_project()
        return True

    @property
    def dirty(self):
        return bool(self.dirty_scenes)

    def _touch(self, sid):
        self._ensure_baseline()
        if M.js_stringify(self.P.scenes[sid]) == self._base.get(sid):
            self.dirty_scenes.discard(sid)
        else:
            self.dirty_scenes.add(sid)

    def _restore(self, sid, snap):
        sc = self.P.scenes[sid]
        sc.clear()
        sc.update(copy.deepcopy(snap))

    def _commit(self, label, sid, fn, sel_before, sel_after):
        self._ensure_baseline()
        sc = self.P.scenes[sid]
        before = copy.deepcopy(sc)
        if fn(sc) is False:
            self._restore(sid, before)
            return False
        if M.js_stringify(before) == M.js_stringify(sc):
            return False
        self.revision += 1
        self.undo_stack.append({'label': label, 'scene': sid, 'before': before, 'after': copy.deepcopy(sc),
                                'sel_before': sel_before, 'sel_after': sel_after})
        if len(self.undo_stack) > HIST_MAX:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self._touch(sid)
        return True

    def undo(self):
        if not self.undo_stack:
            return None
        e = self.undo_stack.pop()
        if e.get('project'):
            self._restore_project(e['before'])
        elif 'part' in e:
            self._restore_part(e['part'], e['before'])
            self._touch_project()
        else:
            self._restore(e['scene'], e['before'])
            self._touch(e['scene'])
        self.revision += 1
        self.redo_stack.append(e)
        return e

    def redo(self):
        if not self.redo_stack:
            return None
        e = self.redo_stack.pop()
        if e.get('project'):
            self._restore_project(e['after'])
        elif 'part' in e:
            self._restore_part(e['part'], e['after'])
            self._touch_project()
        else:
            self._restore(e['scene'], e['after'])
            self._touch(e['scene'])
        self.revision += 1
        self.undo_stack.append(e)
        return e

    # ---- 操作
    def _insert(self, label, sid, spot, beat, sel_before):
        where = spot.get('where')
        if spot.get('kind') != 'insert' or where is None:
            return None
        P = self.P

        def fn(sc):
            if not place_beat(P, sc, where, beat):
                return False
        return beat['id'] if self._commit(label, sid, fn, sel_before, (beat['id'], None)) else None

    def insert_line(self, sid, spot, speaker='narration', text='', sel_before=(None, None)):
        """新台词的字段与顺序同现行 Studio 的 Lb()：{ id, kind, speaker, text, actions }。"""
        b = {'id': self.new_id('b'), 'kind': 'line', 'speaker': speaker, 'text': text, 'actions': []}
        return self._insert('插入台词', sid, spot, b, sel_before)

    def insert_wait(self, sid, spot, sel_before=(None, None)):
        """「等待动作完成」节拍，同现行 Studio 的 Wb([])：{ id, kind: 'wait', actions: [] }。"""
        b = {'id': self.new_id('b'), 'kind': 'wait', 'actions': []}
        return self._insert('插入节拍（等待）', sid, spot, b, sel_before)

    # ---- 第十四阶段：同一列里的普通节拍上移 / 下移 / 删除（规则与检查在 desktop_beat_ops；这里写入时再核对一次结构）
    @staticmethod
    def _plain(b):
        return M.is_obj(b) and b.get('kind') in BEAT_OPS_KINDS

    def move_beat(self, sid, beat_id, d, label='移动节拍', sel=None, expect=None, guard=None):
        """与同一列（公共节拍或同一条分支）的相邻普通节拍对调（同现行 Studio 的 moveBeat）：节拍对象与 ID、动作、配音、未知字段不变；
        出口与位置一致的选项按 merge_guard 跟着更新。expect＝计划时看到的相邻节拍 ID（不同＝菜单已过时，不改）；
        guard(改前副本, 改后) → 原因：写入时再检查一次，有原因就整次还原（原因放在 self.refused）。返回是否有变化。"""
        P = self.P
        self.refused = ''

        def fn(sc):
            h = P.beat_home(sc, beat_id)
            if not h or d not in (-1, 1):
                self.refused = '这个节拍已经不存在'
                return False
            arr, i = h['arr'], h['i']
            j = i + d
            if not (0 <= j < len(arr)) or not self._plain(arr[i]) or not self._plain(arr[j]) or (
                    expect is not None and arr[j].get('id') != expect):
                self.refused = '节拍的位置已经变了，请重新打开菜单'
                return False
            pre = copy.deepcopy(sc) if guard else None
            sync = merge_guard(P, sc)
            arr[i], arr[j] = arr[j], arr[i]
            sync()
            if guard:
                self.refused = guard(pre, sc) or ''
                if self.refused:
                    return False
        sel = sel or (beat_id, None)
        return self._commit(label, sid, fn, sel, sel)

    def delete_beat(self, sid, beat_id, label='删除节拍', sel_before=None, sel_after=(None, None), guard=None):
        """从所在的那一列删除这一拍（连同它的动作）（同现行 Studio 的 delBeat）；出口与位置一致的选项按 merge_guard 更新。
        guard 同 move_beat：写入时再检查一次，有原因就整次还原。"""
        P = self.P
        self.refused = ''

        def fn(sc):
            h = P.beat_home(sc, beat_id)
            if not h or not self._plain(h['arr'][h['i']]):
                self.refused = '这个节拍已经不存在或不是普通节拍'
                return False
            pre = copy.deepcopy(sc) if guard else None
            sync = merge_guard(P, sc)
            del h['arr'][h['i']]
            sync()
            if guard:
                self.refused = guard(pre, sc) or ''
                if self.refused:
                    return False
        return self._commit(label, sid, fn, sel_before or (beat_id, None), sel_after)

    def insert_transition(self, sid, spot, fields, sel_before=(None, None)):
        """转场节拍（同现行 Studio 的 Tb(method, dur)：{ id, kind: 'transition', method, dur, actions: [] }；原作遮罩另有 mask）。
        fields＝desktop_transition_authoring.plan_insert 检查过的 {method, dur, mask?}。ID 只在真正插入时才取。"""
        b = {'id': self.new_id('b'), 'kind': 'transition', 'method': fields['method']}
        if 'mask' in fields:
            b['mask'] = fields['mask']
        b['dur'] = fields['dur']
        b['actions'] = []
        return self._insert(f'插入转场节拍（{M.TRANS_LABEL.get(fields["method"], "转场")}）', sid, spot, b, sel_before)

    def replace_scene(self, sid, candidate, selection, guard):
        """Validate a full scene submitted by an external editor before touching live state."""
        if not isinstance(candidate, dict) or candidate.get('id') != sid:
            raise ValueError('场景 ID 不匹配')
        doc = {'schema': M.PROJECT_SCHEMA, 'project': copy.deepcopy(self.P.data)}
        doc['project']['scenes'][sid] = copy.deepcopy(candidate)
        errors = []
        M.check_project_doc(doc, lambda p, m: errors.append(f'{p}：{m}'), lambda p, m: None)
        if errors:
            raise ValueError(errors[0])
        checked = doc['project']['scenes'][sid]
        reason = guard(self.P.scenes[sid], checked)
        if reason:
            raise ValueError(reason)

        def replace(sc):
            sc.clear()
            sc.update(checked)
        changed = self._commit('Agent 编辑场景', sid, replace, selection, (None, None))
        if changed and self._ids is not None:
            self._ids.update(self._collect_ids())
        return changed

    def edit_line(self, sid, beat_id, *, speaker=None, text=None, sel=None):
        """改说话人 / 正文。返回 (是否有变化, 问题文字)；没有变化不记入历史。"""
        P = self.P
        sc = P.scenes[sid]
        b = P.beat(sc, beat_id)
        if b is None or b.get('kind') != 'line':
            return False, '只能修改台词节拍'
        if text is not None:
            why = line_text_problem(text)
            if why:
                return False, why
        if speaker is not None and not (speaker in M.SPEAKER_FIXED or P.char(speaker)):
            return False, f'说话人「{speaker}」不存在'

        def fn(sc2):
            bb = P.beat(sc2, beat_id)
            if speaker is not None:
                bb['speaker'] = speaker
            if text is not None:
                bb['text'] = text
        label = '修改说话人' if text is None else '修改台词'
        sel = sel or (beat_id, None)
        return self._commit(label, sid, fn, sel, sel), ''

    def edit_action(self, sid, action_id, changes, label='编辑动作参数', sel=None):
        """按 desktop_actions.plan_edit 的结果改一个动作：只写这些键（'-p.名'＝去掉 p 里的这个字段，例如换装改回不指定开始表情），
        其他字段（含未知字段）原样保留。返回 (是否有变化, 问题文字)；没有变化不记入历史。"""
        P = self.P
        a, b = P.find_action(P.scenes[sid], action_id)
        if a is None:
            return False, '这个动作已经不存在'

        def fn(sc2):
            a2, _ = P.find_action(sc2, action_id)
            if a2 is None:
                return False
            for k, v in changes:
                if k.startswith('-p.'):
                    a2['p'].pop(k[3:], None)
                elif k.startswith('p.'):
                    a2['p'][k[2:]] = v
                else:
                    a2[k] = v
        sel = sel or (b['id'], action_id)
        return self._commit(label, sid, fn, sel, sel), ''

    def edit_beat(self, sid, beat_id, changes, act_changes=(), label='修改转场', sel=None):
        """按 desktop_stage_mask.plan_beat 的结果改节拍的字段（'-名'＝去掉这个字段，例如不再是遮罩时去掉 mask），
        act_changes＝[(动作 ID, [(键, 值)])]（作者明确选了「背景改为直接切换」时的同拍背景时长）。一条撤销记录；
        其他字段与动作原样。返回 (是否有变化, 问题文字)。"""
        P = self.P
        if P.beat(P.scenes[sid], beat_id) is None:
            return False, '这个节拍已经不存在'

        def fn(sc2):
            b2 = P.beat(sc2, beat_id)
            if b2 is None:
                return False
            for k, v in changes:
                if k.startswith('-'):
                    b2.pop(k[1:], None)
                else:
                    b2[k] = v
            for aid, ch in act_changes:
                a2 = next((x for x in b2['actions'] if M.is_obj(x) and x.get('id') == aid), None)
                if a2 is None:
                    return False
                for k, v in ch:
                    a2[k] = v
        sel = sel or (beat_id, None)
        return self._commit(label, sid, fn, sel, sel), ''

    def add_action(self, sid, beat_id, action, label='添加动作', sel_before=(None, None)):
        """在节拍末尾加一个动作（字段与顺序同现行 Studio 的 Ax：id / target / type / p / dur / curve）。返回新动作 ID。"""
        P = self.P
        if P.beat(P.scenes[sid], beat_id) is None:
            return None
        a = dict({'id': self.new_id('x')}, **{k: copy.deepcopy(v) for k, v in action.items() if k != 'id'})

        def fn(sc2):
            b = P.beat(sc2, beat_id)
            if b is None:
                return False
            b['actions'].append(copy.deepcopy(a))
        return a['id'] if self._commit(label, sid, fn, sel_before, (beat_id, a['id'])) else None

    # ---- 第六阶段：动作的移动 / 复制 / 删除（规则在 desktop_action_ops；这里按动作 ID 写入，一条撤销记录）
    @staticmethod
    def _take(b, a):
        """按对象本身（不是按内容相等）从节拍里取下动作。"""
        i = next((k for k, x in enumerate(b['actions']) if x is a), None)
        if i is None:
            return False
        del b['actions'][i]
        return True

    def move_action(self, sid, action_id, dst_beat_id, label='移动动作', sel_before=None):
        """把动作移到另一个节拍的末尾（同现行 Studio 的 moveAction：动作对象与 ID 不变）。返回是否有变化。"""
        P = self.P
        a, b = P.find_action(P.scenes[sid], action_id)
        if a is None or P.beat(P.scenes[sid], dst_beat_id) is None:
            return False

        def fn(sc2):
            a2, b2 = P.find_action(sc2, action_id)
            dst = P.beat(sc2, dst_beat_id)
            if a2 is None or dst is None or dst is b2 or not self._take(b2, a2):
                return False
            dst['actions'].append(a2)
        return self._commit(label, sid, fn, sel_before or (b['id'], action_id), (dst_beat_id, action_id))

    def dup_action(self, sid, action_id, label='复制动作', sel_before=None):
        """同一拍末尾加一份深拷贝（同现行 Studio 的 dupAction）：只换成新的唯一 ID，其余字段原样。返回新 ID。"""
        P = self.P
        a, b = P.find_action(P.scenes[sid], action_id)
        if a is None:
            return None
        nid = self.new_id('x')

        def fn(sc2):
            a2, b2 = P.find_action(sc2, action_id)
            if a2 is None:
                return False
            na = copy.deepcopy(a2)
            na['id'] = nid
            b2['actions'].append(na)
        return nid if self._commit(label, sid, fn, sel_before or (b['id'], action_id), (b['id'], nid)) else None

    def delete_action(self, sid, action_id, label='删除动作', sel_before=None):
        """从节拍里删除动作（同现行 Studio 的 delAction）；之后选中原来的节拍。返回是否有变化。"""
        P = self.P
        a, b = P.find_action(P.scenes[sid], action_id)
        if a is None:
            return False

        def fn(sc2):
            a2, b2 = P.find_action(sc2, action_id)
            if a2 is None or not self._take(b2, a2):
                return False
        return self._commit(label, sid, fn, sel_before or (b['id'], action_id), (b['id'], None))

    # ---- 保存
    def mark_saved(self, path, doc):
        P = self.P
        P.doc.clear()
        P.doc.update(doc)
        P.path, P.name, P.saved_at = path, os.path.basename(path), doc.get('savedAt', '')
        self.saved_path = path
        self._set_baseline()


def iso_now():
    t = datetime.datetime.now(datetime.timezone.utc)
    return t.strftime('%Y-%m-%dT%H:%M:%S.') + f'{t.microsecond // 1000:03d}Z'


def build_document(P, saved_at=None):
    """要写出的整份文档：原文档的顶层字段与 project 原样保留（未知字段不丢），只更新 generator / savedAt / contentHash。"""
    src, project = P.doc, P.data
    out = {'schema': src.get('schema', M.PROJECT_SCHEMA), 'generator': GENERATOR, 'savedAt': saved_at or iso_now(),
           'notice': src['notice'] if 'notice' in src else NOTICE,
           'contentHash': 'fnv1a32:' + M.fnv1a(M.js_stringify(project))}
    for k in M.js_keys(src):
        if k not in out and k != 'project':
            out[k] = src[k]
    out['project'] = project
    return out


def render_document(P, saved_at=None):
    doc = build_document(P, saved_at)
    return M.js_pretty(doc), doc


def norm_path(p):
    return os.path.normcase(os.path.realpath(os.path.abspath(p))) if p else ''


def write_atomic(path, data):
    """QSaveFile：写到临时文件，commit 成功才替换目标；不允许退回直接写。返回 (成功, 错误说明)。"""
    f = QSaveFile(path)
    f.setDirectWriteFallback(False)
    if not f.open(QIODevice.OpenModeFlag.WriteOnly):
        return False, f.errorString() or '无法打开目标文件'
    n = f.write(data)
    if n != len(data):
        err = f.errorString()
        f.cancelWriting()
        f.commit()  # 已取消：不会替换目标文件，只清掉临时文件
        return False, f'只写入了 {n} / {len(data)} 字节：{err}'
    if not f.commit():
        return False, f.errorString() or '提交失败'
    return True, ''


def save_as(session, path, *, protected=(), allow_overwrite=False, writer=write_atomic, saved_at=None):
    """另存为。返回 (成功, 说明, 状态)；状态：'ok' / 'protected' / 'exists' / 'invalid' / 'io'。失败时不改动未保存状态。"""
    if not path:
        return False, '没有选择保存位置，没有写入任何文件。', 'cancel'
    path = os.path.abspath(path)
    target = norm_path(path)
    if any(target == norm_path(p) for p in protected if p):
        return False, '这是本次打开的原工程文件：这一阶段不覆盖原文件，请换一个文件名另存。', 'protected'
    if os.path.isdir(path):
        return False, '选择的是文件夹，请输入文件名。', 'invalid'
    if os.path.exists(path) and not allow_overwrite:
        return False, f'「{os.path.basename(path)}」已经存在，需要确认后才覆盖。', 'exists'
    text, doc = render_document(session.P, saved_at)
    R = M.parse_project_text(text)
    hash_warn = [w for w in R.warnings if w.path == 'contentHash']
    if not R.ok or hash_warn:
        lines = R.summary(6) + [w.text() for w in hash_warn]
        return False, '保存前自检未通过，没有写入任何文件：\n' + '\n'.join(lines), 'invalid'
    ok, err = writer(path, text.encode('utf-8'))
    if not ok:
        return False, f'写入失败，目标文件没有被改动：{err}', 'io'
    session.mark_saved(path, doc)
    return True, f'已另存为「{os.path.basename(path)}」（{len(text.encode("utf-8"))} 字节）。', 'ok'


def suggest_name(P):
    """建议的文件名（同现行 Studio 的 exportFileName：标题 + 时间）。"""
    t = datetime.datetime.now()
    title = re.sub(r'[\\/:*?"<>|\s]+', '_', P.title)[:40] or 'fvp_story'
    return f'{title}_{t:%Y%m%d-%H%M}.json'

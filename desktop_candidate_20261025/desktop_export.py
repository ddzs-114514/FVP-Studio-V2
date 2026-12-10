# -*- coding: utf-8 -*-
"""第二十四阶段：「测试副本」页。约定同后端 gui_scene_export / gui_chapter_server / gui_native_chapter_export
与现行 Studio 的 sxStart / sxJobProblems / sxPoll：
・当前场景＝POST scene-export（fvp-gui-scene-export-request/1：schema / request_id / scene_id / document）。
  当前章节＝普通星空整章 POST chapter-export（fvp-gui-chapter-export-request/1）；其他游戏，以及连通场景里有影片 / 开场 CG /
  点头 / 粒子 / 原作遮罩 / 带转场的 CG 的星空整章，POST native-chapter-export（fvp-gui-native-chapter-export-request/1）。
  这些原生特征的判断同后端 gui_native_feature_routing（含未展开分支）；星空单场景含这些特征时后端同样走原生导出（scope 按原生）。
  请求头 X-FVP-GUI-Request＝<接口>/1。
・输出目标＝作者选的那一款（与右栏「输出到」同一个，只属于本次会话），只写进这次请求的工程副本的 project.source。
  不发 target_source（那是回应的任务字段）。作者在「游戏入口…」明确选了的剧情文件 / 启动程序 / 文字编码，按同名顶层字段
  一起发（星空与星空章节不发）；没选的不发、不代选。任务回来按这次实际发出的那一组核对。
・请求的工程副本＝点击时的完整工程（含未展开的分支与外部来源）；与现行 Studio 的 nativeDoc 一样只省略没用到的声音登记、
  后端没有衔接约定时省略 exit.transition、后端按角度约定时把倾斜换成角度。当前工程、保存状态、撤销记录都不变。
・作者点「生成」才发送；正在生成 / 结果待确认时不再发送。只采用这一次的任务（request_id、job ID、场景 / 章节、目标、
  文档指纹都要对上）。生成中约 2 秒读一次进度（GET <接口>/jobs/<ID>），完成 / 失败 / 主窗口关闭就停；送达不明时只用
  GET <接口>/active 按 request_id 找回，不重发。后端没有取消接口：不做取消，也不声称已取消。
・结果里的路径只来自核对过的任务；作者点按钮才打开输出目录。不启动游戏、不写回原作。
"""
from __future__ import annotations

import copy
import itertools
import os
import re
import secrets
import time

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget

import desktop_actions as A
import desktop_edit as E
import desktop_entry_selection as ES
import desktop_export_io as IO
import desktop_model as M
from desktop_theme import CrystalButton, SectionHeader, make_label

SX_TARGET = 'hoshi'
API = {'scene': ('scene-export', 'fvp-gui-scene-export-request/1', 'fvp-gui-scene-export-job/1'),
       'chapter': ('chapter-export', 'fvp-gui-chapter-export-request/1', 'fvp-gui-chapter-export-job/1'),
       'gchapter': ('native-chapter-export', 'fvp-gui-native-chapter-export-request/1', 'fvp-gui-native-chapter-export-job/1')}
SX_CONTRACT, SX_SCOPE = 'fvp-gui-scene-export/1', 'current_scene_new_test_copy'
CX_CONTRACT, CX_SCOPE = 'fvp-gui-chapter-export/1', 'connected_chapter_new_test_copy'
GSCOPE = 'native_dialogue_hook_new_test_copy'
TI_SCHEMA, TI_PATH, TI_STATUS = 'fvp-gui-export-target/1', 'scene-export-target', ('bound', 'needs_configuration', 'unavailable')
ENTRY_SCHEMA, ENTRY_KEYS = 'fvp-gui-export-entry/1', ('target_script', 'target_executable')
MV_SCHEMA, TX_CONTRACT = 'fvp-native-movie-capability/1', 'fvp-gui-chapter-transition/1'
LEVELS = ('error', 'warn', 'info')
JOB_RE, SHA_RE = re.compile(r'[0-9a-f]{32}'), re.compile(r'[0-9a-fA-F]{64}')
POLL_MS, POLL_FAILS = 2000, 5
LIVE = ('posting', 'running', 'unknown', 'paused')
SX_WHY = {'old': '这个服务还不支持生成测试副本', 'contract': '这个服务的测试副本功能与本程序的约定不一致'}
PHASE = {'posting': '正在发送…', 'running': '正在生成…', 'completed': '已生成', 'failed': '没有生成', 'rejected': '后端没有接受',
         'unknown': '还不能确认是否开始', 'paused': '暂时读不到进度', 'invalid': '回应与约定不一致', 'missing': '后端没有这次的记录'}
NOTE = '在新的测试副本文件夹里生成，不改原作、不启动游戏；能生成不等于已在游戏里实测通过。'
_RID = itertools.count(1)


def _obj(v):
    return isinstance(v, dict)


def _str(v):
    return isinstance(v, str)


# ---------------------------------------------------------------- health → 能用哪些接口（desktop_actions.caps_from_health 调用）
def export_caps(h):
    c = h.get('capabilities') if _obj(h) else None
    c = c if _obj(c) else {}

    def fixed(k, schema, scope):
        return (k.get('schema') == schema and k.get('scope') == scope and k.get('target') == SX_TARGET
                and k.get('original_game_read_only') is True and k.get('launch_game') is False)
    k, kc = h.get('scene_export_contract'), h.get('chapter_export_contract')
    scene = 'old' if c.get('scene_export') is not True or not _obj(k) else '' if fixed(k, SX_CONTRACT, SX_SCOPE) else 'contract'
    chapter = 'old' if c.get('chapter_export') is not True or not _obj(kc) else '' if fixed(kc, CX_CONTRACT, CX_SCOPE) else 'contract'
    g = k.get('generic_targets') if not scene else None
    g = g if (_obj(g) and g.get('scope') == GSCOPE and isinstance(g.get('source_ids'), list)
              and g.get('standalone_startup') is False and g.get('job_target_field') == 'target_source') else None
    ti = ('none' if not g or (g.get('target_info_schema') is None and g.get('target_info_endpoint') is None)
          else 'ok' if g.get('target_info_schema') == TI_SCHEMA and g.get('target_info_endpoint') == TI_PATH else 'bad')
    es = g.get('entry_selection') if g else None
    same = lambda a, b: isinstance(a, list) and len(a) == len(b) and set(a) == set(b)  # noqa: E731
    entry = ('none' if es is None else 'ok' if (
        _obj(es) and es.get('schema') == ENTRY_SCHEMA and same(es.get('request_fields'), ENTRY_KEYS)
        and same(es.get('query_fields'), ENTRY_KEYS + ('target_encoding',)) and es.get('basenames_only') is True
        and es.get('session_only') is True and es.get('persists_in_project') is False
        and es.get('original_game_read_only') is True and ti == 'ok') else 'bad')
    gcx = None
    if g and ti == 'ok':
        decl = lambda d: (_obj(d) and _str(d.get('schema')) and re.fullmatch(r'fvp-gui-[a-z0-9-]+/\d+', d['schema']) is not None  # noqa: E731
                          and d.get('endpoint') == API['gchapter'][0])
        lin = g.get('linear_chapter') if decl(g.get('linear_chapter')) else None
        r = g.get('scene_route_chapter')
        route = r if (decl(r) and r.get('cross_chapter_explicit_jumps') is True and r.get('selected_route_only') is True
                      and isinstance(r.get('exit_modes'), list)) else None
        if lin or route:
            pick = lambda f: next((d[f] for d in (route, lin) if d and f in d), None)  # noqa: E731
            gcx = {'job': pick('job_schema') if _str(pick('job_schema')) else API['gchapter'][2],
                   'scope': pick('scope') if _str(pick('scope')) else ''}
    mv = k.get('movie') if not scene and ti == 'ok' else None
    mv_ok = (_obj(mv) and mv.get('schema') == MV_SCHEMA and mv.get('endpoint') == API['scene'][0] and mv.get('beat_kind') == 'movie'
             and mv.get('target_info_required') is True and mv.get('same_target_files_only') is True
             and mv.get('external_transcoding') is False and mv.get('waits_for_native_end') is True
             and mv.get('duration_is_preview_estimate') is True and mv.get('runtime_verified') is False)
    tx = kc.get('transitions') if _obj(kc) else None
    tx_ok = (_obj(tx) and tx.get('schema') == TX_CONTRACT and tx.get('field') == 'exit.transition'
             and tx.get('catalog_endpoint') == 'chapter-transition-catalog' and tx.get('runtime_verified') is False
             and isinstance(tx.get('methods'), list) and all(_str(m) for m in tx['methods']) and tx.get('duration_ms') == [100, 3000]
             and _obj(tx.get('default')) and tx['default'].get('type') == 'black' and tx['default'].get('duration_ms') == 800)
    aa = h.get('actor_actions_contract')
    ek = g.get('target_encoding_selection') if g else None           # 文字编码：只用后端给的标识（同 sxEncContract）
    encs = []
    if _obj(ek) and ek.get('request_field') == 'target_encoding' and ek.get('session_only') is True and isinstance(ek.get('allowed'), list):
        for e in ek['allowed']:
            if _str(e) and re.fullmatch(r'[a-z0-9_-]{1,24}', e) and e not in encs:
                encs.append(e)
    return {'scene': scene, 'chapter': chapter, 'gids': [i for i in g['source_ids'] if _str(i)] if g else [], 'ti': ti, 'encs': encs,
            'entry': entry, 'gcx': gcx, 'mv': bool(mv_ok), 'mv_chap': bool(mv_ok and _obj(mv) and mv.get('chapter_mainline') is True
                                                                          and mv.get('chapter_endpoint') == API['gchapter'][0] and gcx),
            'tx': bool(tx_ok), 'tilt_deg': _obj(aa) and aa.get('tilt_degrees') is True}


# ---------------------------------------------------------------- 工程内容的判断（纯函数）
def all_beats(sc):
    stack = list(reversed(sc.get('beats') or []))
    while stack:
        b = stack.pop()
        if not M.is_obj(b):
            continue
        yield b
        if M.is_track_choice(b):
            for o in reversed(b['options']):
                stack += list(reversed(o.get('beats') or []))


def has_movie(sc):
    return any(b.get('kind') == 'movie' for b in all_beats(sc))


def needs_native(sc):
    """同后端 gui_native_feature_routing.needs_native_gestures_or_cg_transition（含未展开的分支）：点头、粒子、原作遮罩转场、
    显式带转场的 CG 动作 → 走原生导出。超过 512 拍按后端的做法也算（交给原生导出检查）。"""
    pending = list(sc.get('beats') or []) if isinstance(sc.get('beats'), list) else []
    for _ in range(512):
        if not pending:
            return False
        b = pending.pop()
        if not _obj(b):
            continue
        if b.get('kind') == 'transition' and (b.get('method') == 'mask' or 'mask' in b):
            return True
        for a in b.get('actions') or []:
            if not _obj(a):
                continue
            if a.get('type') in ('nod', 'particle'):
                return True
            if a.get('type') in ('cg', 'cgxf', 'cgexit') and (b.get('kind') == 'transition' or 'transition' in (a.get('p') or {})):
                return True
        for o in b.get('options') or []:
            if _obj(o) and isinstance(o.get('beats'), list):
                pending.extend(o['beats'])
    return True


def has_intro(sc):
    """第三十四阶段：场景里有文字引言或持续镜头（含未展开分支）：后端按目标绑定的原生引言导出（旧入口也会转过去）。"""
    return any(b.get('kind') == 'intro' or any(M.intro_camera_from(a) for a in b.get('actions') or [] if _obj(a))
               for b in all_beats(sc))


def ed_beats(sc):
    """场景里的图片字幕 ED 节拍（含所有选项分支，展开与否都算；同 sceneHasEd）。"""
    return [b for b in all_beats(sc) if b.get('kind') == 'ed']


def ed_problem(P, sids, ti, nm):
    """图片字幕 ED 的导出门禁（目标能力 image_ed）：'' ＝可以。只认这一款能力回应的 image_ed.supported＝true，
    不把目标可用当作支持 ED；缺图 / 图片登记不在 / 不是原作背景或 CG / 这款不支持的显示方式 / 时长无效 → 说明原因（不自动修改）。
    来源图片与画布由后端核对；runtime_verified 是验收状态（布尔即可）。独立 ED 场景不需要台词、背景与角色。"""
    scenes = [P.scenes[s] for s in sids if s in P.scenes and ed_beats(P.scenes[s])]
    if not scenes:
        return ''
    cap = ti.get('image_ed') if _obj(ti) else None
    if not _obj(cap) or not isinstance(cap.get('supported'), bool):
        return f'图片字幕 ED：还没有读到「{nm}」的 ED 能力（后台需重载后点「重新读取能力」），工程可以保存'
    if cap['supported'] is not True:
        msg = cap.get('message') if _str(cap.get('message')) else ''
        return f'图片字幕 ED：「{nm}」现在还不能输出' + (f'（{M.trunc(msg.strip(), 50)}）' if msg.strip() else '') + '，工程可以保存'
    modes = cap.get('modes')
    if (not isinstance(modes, list) or not modes or any(m not in M.ED_MODE for m in modes)
            or not isinstance(cap.get('runtime_verified'), bool)):     # 验收状态：true / false 都可以
        return f'图片字幕 ED：「{nm}」的能力回应与本程序的约定不一致，现在不能输出'
    xg = P.external_graphics if _obj(P.external_graphics) else {}
    for sc in scenes:
        tag = f'场景「{M.trunc(sc.get("title") or sc["id"], 12)}」的图片字幕 ED'
        for b in ed_beats(sc):
            img, d = b.get('image'), xg.get(b.get('image')) if _str(b.get('image')) else None
            if not img:
                return f'{tag}还没选择图片'
            if not _obj(d):
                return f'{tag}：图片登记已不在本工程中，请重新选择图片'
            if d.get('category') not in M.GX_KIND:                      # background / cg
                return f'{tag}：「{M.trunc(str(d.get("resource") or img), 30)}」不是原作的背景或 CG'
            if b.get('mode') not in modes:
                ok = '、'.join(f'「{M.ED_MODE[m]}」' for m in modes)
                return f'{tag}：「{nm}」不支持「{M.ED_MODE.get(b.get("mode"), b.get("mode"))}」，只能用{ok}'
            if not M.ed_dur_ok(b.get('dur')):
                return f'{tag}：时长需要 {M.ED_DUR_MIN}～{M.ED_DUR_MAX} 毫秒的整数（没有自动修改）'
    return ''


def native_scene(sc, project=None):
    """后端会把这个场景交给原生导出（同 SceneExporter.run / ChapterExporter.run 的判断）：顶层有影片、开场 CG、引言 / 持续镜头、
    图片字幕 ED（含分支，走目标绑定的单场景 / 整章入口）、needs_native，
    或（给了 project 时）引用了本地 PNG 身体（同后端 scene_has_local：初始在场、入场、换装，含未展开分支）。"""
    top_movie = isinstance(sc.get('beats'), list) and any(_obj(b) and b.get('kind') == 'movie' for b in sc['beats'])
    opening_cg = _obj(sc.get('setup')) and sc['setup'].get('cg') is not None
    if top_movie or opening_cg or has_intro(sc) or ed_beats(sc) or needs_native(sc):
        return True
    if project is None:
        return False
    import desktop_local_portrait_export as LPX
    return LPX.scene_has_local(project, sc)


def intro_problem(P, sids, ti, nm):
    """原生引言 / 持续镜头的导出门禁（后端契约 intro.*）：'' ＝可以。只按目标声明的能力放行，不替作者选原生呈现。
    现在支持的边界：根级引言段（引言 / 转场 / 等待拍）、背景空镜（引言拍没有在场角色或 CG）；场景内分支里的引言不支持。"""
    scenes = [P.scenes[s] for s in sids if s in P.scenes and has_intro(P.scenes[s])]
    if not scenes:
        return ''
    # 原作导入的跨页长镜头（经过普通台词继续）：原生引言只到台词前，不能照原作输出，只能「导出完整 HCB」原样写回
    if any(_obj(a) and a.get('originalLongCamera') is not None for sc in scenes for b in all_beats(sc) for a in b.get('actions') or []):
        return '测试副本无法保留跨台词移动的长镜头。请用「文件 → 导出完整 HCB」原样写回。'
    cap = ti.get('intro') if _obj(ti) else None
    if not _obj(cap) or cap.get('supported') is not True:
        msg = cap.get('message') if _obj(cap) and _str(cap.get('message')) else ''
        return f'「{nm}」还不支持原生引言 / 持续镜头' + (f'：{M.trunc(msg, 50)}' if msg else '（目标能力没有声明 intro）')
    speeds = cap.get('native_text_speed_values') if isinstance(cap.get('native_text_speed_values'), list) else []
    cmax = cap.get('continuous_camera_max_ms') if M.is_int(cap.get('continuous_camera_max_ms')) else 0

    def cam_problem(b, a, f, where):
        if not cap.get('continuous_camera'):
            return f'「{nm}」还不支持持续镜头'
        if b.get('kind') not in M.INTRO_SEGMENT_KINDS:
            return f'{where}：持续镜头只能放在引言 / 转场 / 等待拍'
        vals = [f[k] for k in ('cx', 'cy', 'zoom')] + [a['p'].get(k) for k in ('cx', 'cy', 'zoom')]
        if not all(M.is_int(v) for v in vals) or a.get('curve') not in (2, 3):
            return f'{where}：持续镜头的起点 / 终点要是整数、节奏是慢起步或慢收尾'
        hi = min(cmax, M.INTRO_CAMERA_MAX_MS) if cmax else M.INTRO_CAMERA_MAX_MS     # 后端契约 200～600000 ms
        if not (M.is_int(a.get('dur')) and M.INTRO_CAMERA_MIN_MS <= a['dur'] <= hi):
            return f'{where}：持续镜头时长要在 {M.INTRO_CAMERA_MIN_MS}～{hi} ms（现在 {M.fmt_val(a.get("dur"))}，没有自动修改）'
        return ''
    for sc in scenes:
        tag = f'场景「{M.trunc(sc.get("title") or sc["id"], 12)}」'
        prev = None
        for b in sc['beats']:
            if not _obj(b):
                continue
            lab = P.beat_label(sc, b['id'])
            if b.get('kind') == 'intro':
                np_ = b.get('nativePresentation')
                if np_ is None:
                    return f'{tag}节拍 {lab} 的引言还没选原生呈现：在右栏「原生呈现」选「原作样式」'
                why = M.native_presentation_problem(np_)
                if why or np_.get('textSpeed') not in speeds:
                    return f'{tag}节拍 {lab}：{why or "目标不接受这个逐字档"}'
                S = P.stage_state(sc, {}, prev) if prev else P.initial_state(sc)
                if S.get('cg') or any(A.get('vis') and A.get('alpha', 0) > 0 for A in S['actors'].values()):
                    return f'{tag}节拍 {lab}：引言时舞台上有角色或 CG，原生引言目前只支持背景空镜'
            for a in b.get('actions') or []:
                f = M.intro_camera_from(a) if _obj(a) else None
                why = cam_problem(b, a, f, f'{tag}节拍 {lab}') if f is not None else ''
                if why:
                    return why
            prev = b['id']
        # 选项分支（含没展开的）里的引言页或持续镜头：目标没有声明 local_choice_tracks＝原生导出不支持（不丢弃、不改成普通镜头）
        for b in all_beats(sc):
            if not M.is_track_choice(b):
                continue
            for o in b['options']:
                for x in all_beats({'beats': o.get('beats') or []}):
                    cams = [(a, M.intro_camera_from(a)) for a in x.get('actions') or [] if _obj(a) and M.intro_camera_from(a)]
                    if cap.get('local_choice_tracks') is not True and (x.get('kind') == 'intro' or cams):
                        return f'{tag}：选项分支里的{"引言" if x.get("kind") == "intro" else "持续镜头"}，原生导出目前不支持'
                    for a, f in cams:
                        why = cam_problem(x, a, f, f'{tag}分支节拍 {x.get("id")}')
                        if why:
                            return why
    return ''


def op_scene(sc):
    """独立的 OP 场景（同 sxOpScene）：有影片，没有角色、其他节拍、同拍动作、路线标记与开场 CG。"""
    bs = list(all_beats(sc))
    return (any(b.get('kind') == 'movie' for b in bs) and not sc.get('actors') and all(b.get('kind') == 'movie' for b in bs)
            and not any(b.get('actions') for b in bs) and not any(b.get('effects') for b in bs) and not (sc.get('setup') or {}).get('cg'))


def story_in_scene(sc):
    """场景里记录了路线标记的变化（单场景副本不包含，同 sxStoryInScene）。"""
    fx = lambda o: isinstance(o.get('effects'), list) and bool(o['effects'])  # noqa: E731
    ex = sc.get('exit') or {}
    return (any(fx(b) or (b.get('kind') == 'choice' and any(fx(o) for o in b.get('options') or [] if M.is_obj(o))) for b in all_beats(sc))
            or (ex.get('type') == 'choice' and any(fx(o) for o in ex.get('options') or [] if M.is_obj(o))))


def chapter_plan(P, ch):
    """从章节第一个场景出发，沿出口连到的场景（同 cxPlan）。"""
    ids, seen, q = [], set(), list(ch['scenes'][:1])
    while q:
        sid = q.pop(0)
        if sid in seen or sid not in P.scenes or P.chapter_of(sid) is None:
            continue
        seen.add(sid)
        ids.append(sid)
        q += [e['target'] for e in P.exits(sid) if e['target'] and not e['broken']]
    return ids


def ti_problem(j, tid, entry, q=None):
    """输出目标能力回应（用于生成）的核对，同 sxTiProblems＋sxEntryProblems；''＝符合。q＝这次读取带的入口选项。"""
    strs = lambda v: isinstance(v, list) and all(_str(x) for x in v)  # noqa: E731
    if not _obj(j) or j.get('source') != tid:
        return '回应不是这一款游戏的'
    if j.get('schema') != TI_SCHEMA or j.get('scope') != GSCOPE or j.get('status') not in TI_STATUS:
        return 'schema / scope / status 不符'
    if (j.get('probe_is_read_only') is not True or j.get('writes_game_files') is not False
            or j.get('standalone_startup') is not False or j.get('runtime_verified') is not False):
        return '只读 / 不写游戏 / 不单独启动的声明不符'
    if not isinstance(j.get('chapter_export'), bool) and not _obj(j.get('chapter_export')):
        return 'chapter_export 不是 true / false 或对象'
    if not strs(j.get('allowed_features')) or not strs(j.get('native_motion_channels')):
        return 'allowed_features / native_motion_channels 不是文字数组'
    if not _obj(j.get('portrait')) or not isinstance(j['portrait'].get('supported'), bool) or not isinstance(j.get('encoding_confirmed'), bool):
        return 'portrait / encoding_confirmed 不符'
    if 'limitations' in j and not strs(j['limitations']):
        return 'limitations 不是文字数组'
    if entry == 'ok':
        contract, mismatch = ES.entry_problems(j.get('entry_selection'), q or {})
        if contract or mismatch:
            return (contract or mismatch)[0]
    return ''


def _ti_tilt(ti):
    return (_obj(ti) and 'target_native_portrait' in ti['allowed_features'] and ti['portrait'].get('supported') is True
            and ti.get('rotation_degrees_supported') is True and 'portrait_tilt' in ti['allowed_features']
            and 'r' in ti['native_motion_channels'])


def plan(P, kind, sid, caps):
    """点「生成」前的判断：{'ok', 'why', 'api', 'nat', 'tid', 'name', 'ti'}。只看已经读到的能力（不另外读取）。"""
    out = {'ok': False, 'why': '', 'api': '', 'nat': False, 'tid': '', 'name': '', 'ti': None}
    no = lambda why: dict(out, why=why)  # noqa: E731
    caps = caps or {}
    sx = caps.get('sx')
    if caps.get('state') == 'loading':
        return no('正在读取后端能力…')
    if caps.get('state') != 'ok' or not sx:
        return no('还没有读到后端能力（点「重新读取能力」）')
    t = caps.get('tgt') or {}
    tid = t.get('target')
    nm = t.get('name') or tid or ''
    out.update(tid=tid or '', name=nm)
    if not tid:
        return no('先选输出目标')
    gen = tid != SX_TARGET
    if gen and tid not in sx['gids']:
        return no(f'这个服务没有登记「{nm}」的测试副本输出')
    if not any(i == tid and ok for i, _n, ok in (caps.get('gen') or {}).get('targets') or []) and gen:
        return no(f'「{nm}」现在不可用')
    sc = P.scenes.get(sid)
    if sc is None:
        return no('先选一个场景')
    if kind == 'scene':
        if sx['scene']:
            return no(SX_WHY[sx['scene']])
        # 其他游戏，或星空场景含影片 / 开场 CG / 点头 / 粒子 / 原作遮罩 / 带转场的 CG / 图片字幕 ED / 本地 PNG（含未展开分支）：后端走原生导出（scope 不同，要读目标能力）
        api, nat, sids = 'scene', gen or native_scene(sc, P.data), [sid]
        if has_movie(sc) and not (sx['mv'] and op_scene(sc)):
            return no('OP 影片要单独成一个场景，并且要后端声明影片输出')
        if story_in_scene(sc):
            return no('这个场景里有路线标记的变化：单场景测试副本不包含，请生成当前章节')
    else:
        ch = P.chapter_of(sid)
        if ch is None:
            return no('这个场景不属于任何章节')
        sids = chapter_plan(P, ch)
        scenes = [P.scenes[i] for i in sids]                             # 连通的场景（各自的未展开分支由 needs_native 递归）
        native = gen or any(native_scene(s, P.data) for s in scenes)
        api = 'gchapter' if native else 'chapter'                        # 普通星空整章仍走 chapter-export
        if api == 'chapter' and sx['chapter']:
            return no(SX_WHY[sx['chapter']])
        if api == 'gchapter' and (sx['scene'] or not sx['gcx']):
            return no(f'输出到「{nm}」的整章：现在的后端还不支持（后台需重载）' if gen else
                      '这一章含影片、开场 CG、点头、原作遮罩、带转场的 CG、图片字幕 ED 或本地 PNG，要后端声明原生整章才能生成（后台需重载）')
        if any(has_movie(s) for s in scenes) and not sx['mv_chap']:
            return no('这一章有 OP 影片：现在的后端还不能把影片放进整章（后台需重载）')
        nat = api == 'gchapter'
    if any(a.get('type') == 'move' and 'segments' in a['p'] for sid in sids
           for beat in all_beats(P.scenes[sid]) for a in beat.get('actions', ())):
        return no('分段移动请用「导出完整 HCB」写回原作。普通场景导出暂不支持分段移动。')
    out.update(api=api, nat=nat)
    if nat:
        if sx['ti'] == 'bad':
            return no('这个服务声明的逐款输出能力与本程序的约定不一致')
        if sx['entry'] == 'bad':
            return no('这个服务声明的游戏入口选择与本程序的约定不一致')
        if sx['ti'] == 'ok':
            e = t.get('ti') or {}
            st = e.get('state', 'idle')
            if st in ('idle', 'loading'):
                return no(f'正在读取「{nm}」的能力…' if st == 'loading' else f'还没有读取「{nm}」的能力（点「重新读取能力」）')
            if st != 'ok':
                return no(f'没能读取「{nm}」的能力：{e.get("why") or "未知原因"}')
            j = e['info']
            bad = ti_problem(j, tid, sx['entry'], t.get('q') or {})
            if bad:
                return no(f'「{nm}」的能力回应与约定不一致（{bad}）')
            msg = j.get('message') if _str(j.get('message')) and j['message'].strip() else ''
            if j['status'] == 'needs_configuration':
                can = gen and (sx['entry'] == 'ok' or sx['encs'])
                return no(f'「{nm}」还不能确定用哪个游戏入口' + (f'（{M.trunc(msg, 40)}）' if msg else '')
                          + ('：点「游戏入口…」选择剧情文件、启动程序或文字编码' if can else '：请在本机来源登记里设置'))
            if j['status'] != 'bound':
                return no(f'「{nm}」现在还不能输出测试场景' + (f'：{M.trunc(msg, 60)}' if msg else ''))
            if api == 'gchapter' and not (j.get('chapter_export') is True or (_obj(j.get('chapter_export')) and j['chapter_export'].get('supported') is True)):
                return no(f'「{nm}」的能力回应还没有确认整章')
            out['ti'] = j
    # 第三十四阶段：引言 / 持续镜头按目标声明的 intro 能力与作者选的原生呈现放行
    why = intro_problem(P, sids, out.get('ti'), nm)
    if why:
        return no(why)
    # 图片字幕 ED：只按这一款能力回应的 image_ed 放行（含 ED 的星空也走目标绑定的单场景 / 整章入口，见 native_scene）
    why = ed_problem(P, sids, out.get('ti'), nm)
    if why:
        return no(why)
    # 第二十六阶段：要生成的场景里有粒子：当前目标（这一组入口）要支持粒子，每个粒子都是给它选的，各路线（含汇合）没有粒子问题
    import desktop_particles as PT
    why = PT.export_problem(P, sids, caps)
    if why:
        return no(why)
    # 第三十四阶段 PNG：引用了本地 PNG 身体（含没展开的分支）＝后端约定＋目标 portrait.local_png 要支持；生成前另外上传 / 准备
    import desktop_local_portrait_export as LPX
    why, lp = LPX.gate(P, sids, out.get('ti') or LPX.ti_of(caps), caps.get('lp'), nm)
    if why:
        return no(why)
    out['lp'], out['sids'] = lp, list(sids)
    # 这次生成用的入口 / 编码＝读到能力时的同一组（点击时冻结）；星空与星空整章不带（后端不接受覆盖）
    o = t.get('opts') or {}
    out['entry'] = {k: o[k] for k in ES.ENTRY_KEYS if k in o} if gen and sx['entry'] == 'ok' else {}
    out['enc'] = o['target_encoding'] if gen and o.get('target_encoding') in sx['encs'] else ''
    out['entry_mode'] = gen and sx['entry'] == 'ok'
    return dict(out, ok=True)


def entry_state(caps, ctl=None):
    """「游戏入口…」能不能打开（'' ＝可以）与现在这一组的一句话。需要设置的游戏同样可以打开（不要求 bound）。"""
    caps = caps or {}
    sx, t = caps.get('sx'), caps.get('tgt') or {}
    tid = t.get('target')
    if not sx or caps.get('state') != 'ok':
        return '还没有读到后端能力', ''
    if not tid:
        return '先选输出目标', ''
    if tid == SX_TARGET:
        return '星空沿用现有独立测试入口（后端不接受另选）', ''
    if sx['entry'] == 'bad':
        return '这个服务声明的游戏入口选择与本程序的约定不一致', ''
    if sx['entry'] != 'ok' and not sx['encs']:
        return '这个服务没有游戏入口与文字编码的选择', ''
    if ctl is not None and ctl.busy():
        return '结果确认前不能更换游戏入口与文字编码', ''
    return '', ES.describe(t.get('opts') or {}, t.get('es'), sx['encs'], sx['entry'] == 'ok')


def new_rid():
    return f'desk-{int(time.time() * 1000):x}-{next(_RID):x}-{secrets.token_hex(12)}'


def request_doc(P, pl, sx):
    """请求用的工程副本（同 nativeDoc）：完整复制；目标只写进副本的 project.source。当前工程不改。"""
    doc = copy.deepcopy(E.build_document(P))
    proj = doc['project']
    proj['source'] = pl['tid']
    au = proj.get('audioAssets')
    if M.is_obj(au):
        used = set()
        for sc in proj['scenes'].values():
            for b in all_beats(sc):
                for a in b.get('actions') or []:
                    if M.is_obj(a) and a.get('target') == 'audio' and M.is_obj(a.get('p')) and a['p'].get('op') in ('play', 'restart'):
                        used.add(a['p'].get('asset'))
                if b.get('kind') == 'line' and M.is_obj(b.get('voice')):
                    used.add(b['voice'].get('asset'))
        for k in [k for k in au if k not in used]:
            del au[k]
        if not au:
            del proj['audioAssets']
    if not sx['tx']:
        for sc in proj['scenes'].values():
            if M.is_obj(sc.get('exit')):
                sc['exit'].pop('transition', None)
    if sx['tilt_deg'] or (pl['nat'] and _ti_tilt(pl['ti'])):
        for sc in proj['scenes'].values():
            for b in all_beats(sc):
                for a in b.get('actions') or []:
                    if M.is_obj(a) and a.get('type') == 'tilt' and M.is_obj(a.get('p')) and M.is_num(a['p'].get('r')):
                        a['p']['r'] = A.tilt_deg(a['p']['r'])
    return doc


def build_request(P, kind, sid, pl, sx, doc=None, bindings=None):
    """(请求的 UTF-8 JSON, 这一次的记录) 或 (None, 原因)。doc＝点击时已冻结的副本（本地 PNG 先上传 / 准备时用）；
    bindings＝本地 PNG 的临时绑定 {身体: {binding_id, manifest_sha256}}（只进这次请求，不写回工程）。"""
    path, schema, _job = API[pl['api']]
    if doc is not None:              # 冻结副本：场景 / 章节 / 标题都按副本（准备期间工程的修改、删除、移章只影响下一次）
        src = doc['project']
        sc0 = (src.get('scenes') or {}).get(sid)
        ch = next((c for c in src.get('chapters') or [] if sid in (c.get('scenes') or [])), None)
        if not _obj(sc0) or (kind != 'scene' and ch is None):
            return None, '冻结的副本里没有这个场景或章节'
    else:
        doc = request_doc(P, pl, sx)
        sc0, ch = P.scenes[sid], P.chapter_of(sid)
    rid = new_rid()
    if kind == 'scene':
        body = {'schema': schema, 'request_id': rid, 'scene_id': sid, 'document': doc}
        title = sc0.get('title') or sid
    else:
        body = {'schema': schema, 'request_id': rid, 'chapter_id': ch['id'], 'document': doc}
        title = ch.get('title') or ch['id']
    if pl['api'] != 'chapter':                   # 作者明确选了才加同名顶层字段（星空 chapter-export 不接受）
        body.update(pl.get('entry') or {})
        if pl.get('enc'):
            body['target_encoding'] = pl['enc']
    if bindings:
        body['local_portrait_bindings'] = {k: {'binding_id': v['binding_id'], 'manifest_sha256': v['manifest_sha256']}
                                           for k, v in bindings.items()}
    data = M.js_stringify(body).encode('utf-8')
    if len(data) > IO.REQ_MAX:
        return None, f'工程约 {len(data) / 1048576:.1f} MiB，超过 16 MiB 上限，没有发送'
    gcx = sx['gcx'] if pl['api'] == 'gchapter' else None             # 其他游戏整章：任务 schema / scope 按 health 的声明（点击时冻结）
    run = {'kind': kind, 'api': pl['api'], 'rid': rid, 'scene_id': sid if kind == 'scene' else '', 'chapter_id': ch['id'] if kind != 'scene' else '',
           'title': title, 'target': pl['tid'], 'name': pl['name'], 'nat': pl['nat'], 'phase': 'posting', 'job': None, 'fails': 0,
           'why': '', 'code': '', 'at': time.strftime('%H:%M'),
           'job_schema': gcx['job'] if gcx else API[pl['api']][2], 'gscope': gcx['scope'] if gcx else '',
           # 这次实际发出的入口 / 编码（任务回来按它核对）
           'entry': {k: body[k] for k in ES.ENTRY_KEYS if k in body}, 'enc': body.get('target_encoding', ''),
           'entry_mode': bool(pl.get('entry_mode')) and pl['api'] != 'chapter'}
    return data, run


# ---------------------------------------------------------------- 回应的核对（纯函数，同 sxJobProblems）
def path_ok(v):
    return _str(v) and 2 < len(v) <= 1024 and re.match(r'([A-Za-z]:[\\/]|\\\\[^\\]|/)', v) is not None and not re.search(r'[\x00-\x1f]', v)


def exe_in(exe, d):
    n = lambda s: s.replace('/', '\\').rstrip('\\').lower()  # noqa: E731
    e, dd = n(exe), n(d)
    return e.startswith(dd + '\\') and e.endswith('.exe') and not re.search(r'\\\.\.?(\\|$)', e[len(dd):])


def job_problems(job, run):
    if not _obj(job):
        return ['job 不是对象']
    bad = []
    none = lambda v: v is None  # noqa: E731
    opt = lambda v: v is None or _str(v)  # noqa: E731
    if not _str(job.get('id')) or not JOB_RE.fullmatch(job['id']):
        bad.append('job.id 不是 32 位小写十六进制')
    elif run['job'] and job['id'] != run['job']['id']:
        bad.append('job.id 与这次生成的任务不一致')
    if job.get('request_id') != run['rid']:
        bad.append('request_id 与这次请求不一致')
    chap = run['kind'] != 'scene'
    if chap:
        if job.get('chapter_id') != run['chapter_id']:
            bad.append('chapter_id 与点击时的章节不一致')
        if not _str(job.get('chapter_title')) or not (_str(job.get('entry_scene_id')) and job['entry_scene_id']):
            bad.append('chapter_title / entry_scene_id 不符')
        if not isinstance(job.get('scene_ids'), list) or not job['scene_ids'] or not all(_str(x) and x for x in job['scene_ids']):
            bad.append('scene_ids 不是场景 ID 的数组')
    else:
        if job.get('scene_id') != run['scene_id']:
            bad.append('scene_id 与点击时的场景不一致')
        if not _str(job.get('scene_title')):
            bad.append('scene_title 不是文字')
    ts = job.get('target_source')
    if not none(ts) and not M.full(M.RT_SOURCE_RE, ts):
        bad.append('target_source 不是游戏 ID')
    elif (run['target'] != SX_TARGET) if none(ts) else ts != run['target']:
        bad.append('缺少 target_source，不能确认是哪款游戏' if none(ts) else 'target_source 与点击时的目标游戏不一致')
    te = job.get('target_encoding')                      # 文字编码与游戏入口：按这次实际发出的核对（同 sxJobProblems）
    if not none(te) and not _str(te):
        bad.append('target_encoding 不是文字')
    elif run['enc'] and not none(te) and te != run['enc']:
        bad.append('target_encoding 与点击时选的文字编码不一致')
    elif run['entry_mode'] and (none(te) if run['enc'] else not none(te)):
        bad.append('缺少 target_encoding，不能确认用的是哪种文字编码' if run['enc'] else 'target_encoding 不是这次选的')
    for k in ENTRY_KEYS:
        v = job.get(k)
        if (v != run['entry'][k]) if k in run['entry'] else not none(v):
            bad.append(f'{k} 与点击时选的游戏入口不一致' if k in run['entry'] else f'{k} 不是这次选的（点击时没有指定）')
    if not M.full(SHA_RE, job.get('document_sha256')):
        bad.append('document_sha256 不是 64 位十六进制指纹')
    elif run['job'] and job['document_sha256'] != run['job']['document_sha256']:
        bad.append('document_sha256 与之前的回应不一致')
    st = job.get('status')
    if st not in ('queued', 'running', 'completed', 'failed'):
        bad.append('status 不是 queued / running / completed / failed')
    if not _str(job.get('stage')) or not _str(job.get('message')):
        bad.append('stage / message 不是文字')
    own = lambda v: none(v) or (_str(v) if chap else v == run['scene_id'])  # noqa: E731
    iss = job.get('issues')
    if not isinstance(iss, list) or not all(_obj(i) and i.get('level') in LEVELS and _str(i.get('code')) and _str(i.get('message'))
                                            and own(i.get('scene_id')) and all(opt(i.get(f)) for f in ('beat_id', 'action_id', 'actor_key', 'field'))
                                            for i in iss):
        bad.append('issues 格式不符')
    o = job.get('output')
    if st == 'completed':
        if job.get('stage') != 'completed' or job.get('error') is not None:
            bad.append('status=completed，但 stage / error 不符')
        if isinstance(iss, list) and any(_obj(i) and i.get('level') == 'error' for i in iss):
            bad.append('status=completed，却含有 error 级问题')
        if not _obj(o):
            bad.append('status=completed，但缺少 output')
        else:
            for k in ('test_directory', 'game_executable'):
                if not path_ok(o.get(k)):
                    bad.append(f'output.{k} 不是完整路径')
            for k in ('candidate_directory', 'project_file'):
                if not opt(o.get(k)):
                    bad.append(f'output.{k} 不是文字')
            if path_ok(o.get('test_directory')) and path_ok(o.get('game_executable')) and not exe_in(o['game_executable'], o['test_directory']):
                bad.append('output.game_executable 不是 test_directory 里的 .exe')
            if o.get('original_unchanged') is not True or o.get('runtime_verified') is not False:
                bad.append('output.original_unchanged / runtime_verified 不符')
            gch = run['api'] == 'gchapter'
            gen = run['target'] != SX_TARGET or run['nat']
            scope = run['gscope'] if gch else GSCOPE if gen else (CX_SCOPE if chap else SX_SCOPE)
            if (o.get('scope') != scope) if scope else not _str(o.get('scope')):
                bad.append(f'output.scope 不是 {scope or "文字"}')
            if gen and not gch and (o.get('standalone_startup') is not False or not _obj(o.get('native_hook'))):
                bad.append('output.standalone_startup / native_hook 不符')
            if gch and o.get('native_hook') is not None and not _obj(o.get('native_hook')):
                bad.append('output.native_hook 不是对象')
    elif st == 'failed':
        if job.get('stage') != 'failed' or not (_obj(job.get('error')) and _str(job['error'].get('code')) and _str(job['error'].get('message'))):
            bad.append('status=failed，但 stage / error 不符')
        if not none(o) and not _obj(o):
            bad.append('status=failed 时 output 须为 null 或对象')
    elif not none(o) or not none(job.get('error')):
        bad.append(f'status={st} 时 output / error 须为 null')
    return bad


def hook_text(h):
    """插入位置（同 sxHookText）：「说话人」的台词「…」。"""
    if not _obj(h):
        return ''
    t = next((v for v in (h.get('text'), h.get('indexed_text'), h.get('analysis_text')) if _str(v) and v.strip()), '')
    sp = h['speaker'].strip() if _str(h.get('speaker')) else ''
    return (f'「{M.trunc(sp, 20)}」的' if sp else '') + f'台词「{M.trunc(t.strip(), 60)}」' if t else ''


# ---------------------------------------------------------------- 这一次的生成（主窗口持有；页面关掉也继续读进度，主窗口关闭就停）
class ExportController(QObject):
    changed = Signal()
    finished = Signal(str, str)        # 结束时的一句话、种类（info / warn）

    def __init__(self, port, parent=None):
        super().__init__(parent)
        self.client = IO.ExportClient(port, self)
        self.client.done.connect(self._done)
        self.cur, self._wait, self._seq, self._closed = None, None, 0, False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._poll)

    def busy(self):
        return bool(self.cur and self.cur['phase'] in LIVE)

    def start(self, body, run):
        if self._closed or self.busy():
            return False
        self._timer.stop()
        self.cur = run
        self._send('post', run, self.client.post(API[run['api']][0], body))
        return True

    def check(self):
        """「确认后端状态」：读不到进度 / 回应不完整时重读这个任务；送达不明时读 active。都只是 GET。"""
        run = self.cur
        if run is None or self._wait is not None or self._closed:
            return
        if run['job'] and run['phase'] in ('paused', 'invalid'):
            self._set(run, 'running', fails=0)
            self._poll()
        elif not run['job'] and run['phase'] in ('unknown', 'missing'):
            self._active(run)

    def shutdown(self):
        """主窗口关闭：停止读取（后端的生成不受影响，也不声称已取消）。"""
        self._closed = True
        self._timer.stop()
        self.client.close()

    # ---- 内部
    def _send(self, what, run, seq):
        if not seq:                              # 没有发出（窗口已关闭、路径或大小不符）：不算开始
            return self._set(run, 'rejected' if what == 'post' else run['phase'], why='请求没有发出')
        self._seq, self._wait = seq, (what, run)
        self.changed.emit()

    def _set(self, run, phase, **kw):
        was = run['phase']
        run.update({'why': '', 'code': ''}, **kw)
        run['phase'] = phase
        if run is not self.cur:
            return run
        if phase != 'running':
            self._timer.stop()
        if was != phase and was in ('posting', 'running', 'unknown') and phase in ('completed', 'failed', 'rejected', 'missing', 'invalid', 'paused'):
            what = f'{"整章" if run["kind"] != "scene" else ""}「{M.trunc(run["title"], 24)}」→「{M.trunc(run["name"], 16)}」'
            self.finished.emit(f'测试副本已生成：{what}。原作没有修改。' if phase == 'completed'
                               else f'测试副本：{what}{PHASE[phase]}（见「测试副本」页）。', 'info' if phase == 'completed' else 'warn')
        self.changed.emit()
        return run

    def _done(self, seq, status, j, why):
        if seq != self._seq or self._wait is None:
            return
        what, run = self._wait
        self._wait = None
        if run is not self.cur or self._closed:
            return
        if what == 'post':
            self._accepted(run, status, j, why)
        elif what == 'poll':
            self._polled(run, status, j, why)
        else:
            self._found(run, status, j, why)

    @staticmethod
    def _wrapper(j, run):
        if not _obj(j) or j.get('ok') is not True:
            return ['回应不是 {ok: true, …}']
        return ([f'schema 不是 {run["job_schema"]}'] if j.get('schema') != run['job_schema'] else []) + job_problems(j.get('job'), run)

    def _accepted(self, run, status, j, why):
        if status == 202:
            bad = self._wrapper(j, run)
            if not bad:
                return self._take(run, j['job'])
            self._set(run, 'unknown', why='后端的回应无法识别：' + bad[0])
            return self._active(run)
        e = j.get('error') if _obj(j) and _obj(j.get('error')) else {}
        code = M.trunc(e['code'], 60) if _str(e.get('code')) else ''
        msg = M.trunc(e['message'], 200) if _str(e.get('message')) else ''
        if 400 <= status < 500 or status == 503:
            return self._set(run, 'rejected', why=msg or f'HTTP {status}', code=code)
        self._set(run, 'unknown', why=why or msg or f'后端返回 HTTP {status}')
        self._active(run)

    def _take(self, run, job):
        run['job'], run['fails'] = job, 0
        if job['status'] in ('queued', 'running'):
            self._set(run, 'running')
            self._timer.start(POLL_MS)
        else:
            self._set(run, job['status'])

    def _poll(self):
        run = self.cur
        if run is None or self._closed or run['phase'] != 'running' or not run['job'] or self._wait is not None:
            return
        self._send('poll', run, self.client.get(f'{API[run["api"]][0]}/jobs/{run["job"]["id"]}'))

    def _polled(self, run, status, j, why):
        if status == 404:
            return self._set(run, 'missing', why='后端找不到这个生成任务（后端可能重新启动过）')
        if status != 200:
            run['fails'] += 1
            if run['fails'] >= POLL_FAILS:
                return self._set(run, 'paused', why=why or f'HTTP {status}')
            self._timer.start(POLL_MS)
            return self.changed.emit()
        bad = self._wrapper(j, run)
        if bad:
            return self._set(run, 'invalid', why=bad[0])
        self._take(run, j['job'])

    def _active(self, run):
        self._send('active', run, self.client.get(f'{API[run["api"]][0]}/active'))

    def _found(self, run, status, j, why):
        if (status != 200 or not _obj(j) or j.get('ok') is not True or j.get('schema') != run['job_schema']
                or not (j.get('job') is None or _obj(j.get('job')))):
            return self._set(run, 'unknown', why=f'还不能确认：{why or "回应不符合约定"}（可以点「确认后端状态」再读一次）')
        job = j.get('job')
        if _obj(job) and job.get('request_id') == run['rid']:
            bad = job_problems(job, run)
            return self._set(run, 'invalid', why=bad[0]) if bad else self._take(run, job)
        self._set(run, 'missing', why='后端最近的记录里没有这次请求，可能没有收到；没有自动重新发送，需要时可以再生成一次')


# ---------------------------------------------------------------- 页面
class ExportPanel(QWidget):
    """「测试副本」页：输出目标、生成当前场景 / 当前章节、这一次的状态与结果。"""
    generateRequested = Signal(str)        # scene / chapter
    targetChosen = Signal(str)
    retryCaps = Signal()
    checkRequested = Signal()
    entryRequested = Signal()              # 第二十五阶段：「游戏入口…」

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(24, 14, 24, 14)
        box = QWidget()
        box.setMaximumWidth(820)
        outer.addWidget(box, 1)
        outer.addStretch(0)
        v = QVBoxLayout(box)
        v.setSpacing(8)
        v.addWidget(make_label(NOTE, 'dim', px=12, wrap=True))
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(6)
        g.setColumnStretch(1, 1)
        self.target = A._Combo()
        self.target.activated.connect(lambda _i: self.targetChosen.emit(self.target.currentData() or ''))
        again = CrystalButton('重新读取能力')
        again.clicked.connect(self.retryCaps)
        g.addWidget(make_label('输出到', 'key', px=12), 0, 0)
        g.addWidget(self.target, 0, 1)
        g.addWidget(again, 0, 2)
        self.entry = make_label('', 'dim', px=11, wrap=True)          # 这一组入口的一句话（详细的在对话框里）
        self.entry.setTextFormat(Qt.TextFormat.PlainText)
        self.entry_btn = CrystalButton('游戏入口…')
        self.entry_btn.clicked.connect(self.entryRequested)
        g.addWidget(make_label('游戏入口', 'key', px=12), 1, 0)
        g.addWidget(self.entry, 1, 1)
        g.addWidget(self.entry_btn, 1, 2)
        self.btn = {}
        self.why = {}
        for r, (kind, text) in enumerate((('scene', '生成当前场景'), ('chapter', '生成当前章节')), 2):
            b = self.btn[kind] = CrystalButton(text, primary=True)
            b.clicked.connect(lambda _c=False, k=kind: self.generateRequested.emit(k))
            self.why[kind] = make_label('', 'dim', px=11, wrap=True)
            g.addWidget(b, r, 0)
            g.addWidget(self.why[kind], r, 1, 1, 2)
        v.addLayout(g)
        v.addWidget(SectionHeader('这一次'))
        self.state = make_label('还没有生成过（只显示本次打开程序后发出的那一次）', 'dim', px=12, wrap=True)
        self.state.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.state)
        self.issues = make_label('', None, px=12, wrap=True)
        self.issues.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.issues)
        self.out = {}
        og = QGridLayout()
        og.setHorizontalSpacing(8)
        og.setColumnStretch(1, 1)
        for r, (k, lab) in enumerate((('test_directory', '输出目录'), ('game_executable', '游戏程序'))):
            e = self.out[k] = QLineEdit()
            e.setReadOnly(True)
            cp = CrystalButton('复制')
            cp.clicked.connect(lambda _c=False, w=e: QGuiApplication.clipboard().setText(w.text()))
            og.addWidget(make_label(lab, 'key', px=12), r, 0)
            og.addWidget(e, r, 1)
            og.addWidget(cp, r, 2)
        self.out_box = QWidget()
        self.out_box.setLayout(og)
        v.addWidget(self.out_box)
        self.extra = make_label('', 'dim', px=11, wrap=True)
        self.extra.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.extra)
        row = QHBoxLayout()
        self.open_dir = CrystalButton('打开输出目录')
        self.open_dir.clicked.connect(self._open_dir)
        self.recheck = CrystalButton('确认后端状态')
        self.recheck.clicked.connect(self.checkRequested)
        row.addWidget(self.open_dir)
        row.addWidget(self.recheck)
        row.addStretch(1)
        v.addLayout(row)
        v.addStretch(1)
        self._dir = ''

    def focus_primary(self):
        b = self.btn['scene'] if self.btn['scene'].isEnabled() else self.target
        b.setFocus(Qt.FocusReason.OtherFocusReason)

    def show_state(self, P, sid, caps, ctl):
        """按现在的工程 / 选择 / 能力与这一次的记录重画（不发请求）。"""
        gen = (caps or {}).get('gen') or {}
        tid = ((caps or {}).get('tgt') or {}).get('target') or ''
        self.target.blockSignals(True)
        self.target.clear()
        self.target.addItem('（请选择输出目标）', '')
        for i, name, ok in gen.get('targets') or []:
            self.target.addItem(name + ('' if ok else '（现在不可用）'), i)
            if not ok:
                self.target.model().item(self.target.count() - 1).setEnabled(False)
        self.target.setCurrentIndex(max(0, self.target.findData(tid)))
        self.target.setEnabled(bool(gen.get('targets')) and not ctl.busy())
        self.target.blockSignals(False)
        why, text = entry_state(caps, ctl)
        self.entry.setText(why or text)
        self.entry_btn.setEnabled(not why)
        for kind in ('scene', 'chapter'):
            if P is None or not sid:
                why = '先打开工程并选一个场景'
            elif ctl.busy():
                why = '这一次还在进行或结果待确认：先等它结束（或点「确认后端状态」）'
            else:
                why = plan(P, kind, sid, caps)['why']
            name = ''
            if P is not None and sid in P.scenes:
                ch = P.chapter_of(sid)
                name = (P.scenes[sid].get('title') or sid) if kind == 'scene' else ((ch or {}).get('title') or '')
            self.btn[kind].setEnabled(not why)
            self.why[kind].setText(why or (f'「{M.trunc(name, 30)}」' if name else ''))
            self.why[kind].setProperty('role', 'warn' if why else 'dim')
            self.why[kind].style().unpolish(self.why[kind])
            self.why[kind].style().polish(self.why[kind])
        self._show_run(ctl.cur)

    def _show_run(self, run):
        self._dir = ''
        self.open_dir.setVisible(False)
        self.recheck.setVisible(bool(run) and run['phase'] in ('unknown', 'paused', 'invalid', 'missing'))
        self.out_box.setVisible(False)
        self.issues.setText('')
        self.extra.setText('')
        if not run:
            return
        job = run['job'] or {}
        what = f'{"整章" if run["kind"] != "scene" else "场景"}「{M.trunc(run["title"], 30)}」→ {run["name"]} · {run["at"]}'
        st = PHASE.get(run['phase'], run['phase'])
        msg = job.get('message') if _str(job.get('message')) and run['phase'] in ('running', 'completed', 'failed') else ''
        lines = [what, f'{st}' + (f'：{msg}' if msg else '') + (f'（{run["why"]}）' if run['why'] and run['why'] != msg else '')]
        if run['phase'] == 'failed' and _obj(job.get('error')):
            lines.append(f'原因：{job["error"].get("message")}')
        if run['phase'] == 'rejected' and run['code']:
            lines[-1] += f' · {run["code"]}'
        self.state.setText('\n'.join(lines))
        iss = [i for i in job.get('issues') or [] if _obj(i)]
        if iss:
            lv = {'error': '错误', 'warn': '注意', 'info': '说明'}
            self.issues.setText('\n'.join(f'{lv.get(i.get("level"), "")}：{M.trunc(str(i.get("message")), 120)}' for i in iss[:8])
                                + (f'\n…另有 {len(iss) - 8} 条' if len(iss) > 8 else ''))
        o = job.get('output') if _obj(job.get('output')) else None
        if run['phase'] == 'completed' and o:
            for k, e in self.out.items():
                e.setText(o.get(k) or '')
            self.out_box.setVisible(True)
            self._dir = o['test_directory']
            self.open_dir.setVisible(True)
            hk = hook_text(o.get('native_hook'))
            self.extra.setText((f'插入位置：{hk}之前，播完回到原作。' if hk else '') + '游戏不会自动启动；是否正确请打开测试副本确认。')
        elif run['phase'] == 'failed' and o and path_ok(o.get('test_directory')):
            self.out['test_directory'].setText(o['test_directory'])
            self.out['game_executable'].setText('')
            self.out_box.setVisible(True)
            self.extra.setText('已生成的文件会保留在这个目录，供查看。')

    def _open_dir(self):
        """作者点了才打开（路径来自核对过的任务；目录不在就不打开）。"""
        if self._dir and os.path.isdir(self._dir):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._dir))
        else:
            self.extra.setText('输出目录现在不存在，没有打开。')

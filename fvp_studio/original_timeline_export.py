"""Compile edits against a fresh import. Original bytecode remains authoritative."""
from pathlib import Path
from struct import pack, unpack_from

from .original_import import SUPPORTED
from .original_scene_import import REGISTER_TEXT, REACTION_START, V3D_SET_TARGET, V3D_MOTION_TARGET
from .original_source import read_source
from .original_preservation import _options, _verified_wrappers
from .original_portrait_actions import _call, _push
from .original_text_patch import TextEdit, build_text_candidate


def _changed(a, b, ignored):
    return {k for k in set(a) | set(b) if k not in ignored and a.get(k) != b.get(k)}


def _matches_body(body, bodies, source):
    if body in bodies:
        return True
    # Older Sakura projects also bound the entire BIN. Recreate that check
    # only for a legacy entry, without rewriting either project's metadata.
    ext = body.get('ext') or {}
    native = ext.get('native') or {}
    if ext.get('source') != 'sakura' or 'archive_sha256' in native:
        return False
    candidate = next((b for b in bodies if b.get('id') == body['id']), None)
    if not candidate or 'archive_sha256' not in ((candidate.get('ext') or {}).get('native') or {}):
        return False
    from .performance_portrait_defaults import _cached_sha256, _fingerprint
    archive = source.with_name('graph_bs.bin')
    stamp = _fingerprint(archive)
    legacy = dict(native, archive_sha256=_cached_sha256(str(archive), stamp))
    return _fingerprint(archive) == stamp and dict(body, ext=dict(ext, native=legacy)) == candidate


def _actor_id(scene, project, key):
    actor = next(item for item in scene['actors'] if item['key'] == key)
    char = next(c for c in project['cast'] if c['id'] == actor['char'])
    from .original_scene_import import _ACTOR_NAMES
    for number, name in _ACTOR_NAMES.items():
        if any(b.get('res', '').startswith('CHR_' + name + '_') for b in char['bodies']):
            return number
    raise ValueError(f'角色 {key} 没有对应的原作立绘。')


def _asset(project, key, kind):
    audio = kind in ('voice', 'bgm', 'se')
    entry = project['audioAssets' if audio else 'externalGraphics'].get(key)
    if not entry or entry.get('source') != project['originalHcb']['sourceId']:
        raise ValueError('请选用当前原作已收录的素材。')
    if entry.get('kind' if audio else 'category') != kind:
        raise ValueError('替换素材的类型与轨道不符。')
    return entry


def _audio_id(project, key, kind):
    entry = _asset(project, key, kind)
    name = entry['resource']
    # BIN filenames are zero-padded. SPEAK, BGM and SE wrappers take integers.
    if entry['archive'] != kind + '.bin' or not name.isascii() or not name.isdecimal():
        raise ValueError(f'声音资源 {name} 不能映射到原作 {kind} 编号。')
    return str(int(name))


def _visual_change(project, action, row):
    from .original_import import original_asset_record
    entry = _asset(project, action['p']['bg'], 'background')
    root = Path(project['originalHcb']['path']).parent
    info, _ = original_asset_record(root, entry['resource'])
    if info['archive'] != entry['archive'] or entry['frame'] != 0:
        raise ValueError('背景必须来自原作对应档案的首帧。')
    duration = action['dur']
    return dict(kind='background', action='show', resource_name=entry['resource'],
                archive_name=entry['archive'], focus='sharp', node_id=action['id'],
                method='dissolve' if duration else 'cut', duration_ms=duration,
                wait_for_completion=True, line=row['number'])


def _visual_hooks(payload, active, clean, rows, changes):
    from .hcb import parse_bytes
    from .original_scene_transaction import NativeHelpers, compile_visual_transaction
    result = bytearray(payload)
    helpers = NativeHelpers(result, clean, active, parse_bytes(clean))
    for number, operation in sorted(changes.items()):
        slot = rows[number]['source']['registration_offset']
        original = active[slot:slot + 5]
        if original != _call(REGISTER_TEXT) or result[slot:slot + 5] != original:
            raise ValueError(f'第 {number} 句已经有其他动作占用背景提交位置。')
        body, _ = compile_visual_transaction(helpers, operation)
        result[slot:slot + 5] = b'\x06' + pack('<I', len(result))
        result.extend(body + original + b'\x06' + pack('<I', slot + 5))
    return bytes(result)


def _action_edits(project, scene, before, beat, row, faces, visuals, audio):
    number = row['number']
    old = {a['id']: a for a in before['actions']}
    new = {a['id']: a for a in beat['actions']}
    if [k for k in old if k in new] != [k for k in new if k in old]:
        raise ValueError(f'第 {number} 句调整了原作动作顺序，无法安全写回。')
    for key in dict.fromkeys([*old, *new]):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        kind = (a or b)['type']
        if a and b and _changed(a, b, {'p', 'dur'}):
            raise ValueError(f'第 {number} 句改动了 {kind} 的目标或曲线，无法安全写回。')
        if kind in ('expr', 'swap') and a and b:
            if a['dur'] != b['dur'] or _changed(a['p'], b['p'], {'expr'}):
                raise ValueError(f'第 {number} 句仅支持修改原立绘的表情编号。')
            actor = _actor_id(scene, project, b['target'])
            calls = [c for c in row['functions']['source_ref']['calls']
                     if c.get('event_kind') == 'portrait_show' and c['native_identity'][0] == actor]
            if len(calls) != 1 or 'expr' not in b['p']:
                raise ValueError(f'第 {number} 句没有唯一的原作表情调用。')
            call = calls[0]
            if call['offset'] in faces:
                raise ValueError(f'第 {number} 句重复修改了同一处表情。')
            faces[call['offset']] = (call['target'], b['p']['expr'])
        elif kind == 'bg' and b and number not in visuals:
            if sum(c.get('event_kind') == 'background' for c in row['functions']['source_ref']['calls']) > 1:
                raise ValueError(f'第 {number} 句连续切换了多个背景，无法只改其中一次。')
            visuals[number] = _visual_change(project, b, row)
        elif kind in ('bgm', 'se'):
            if a and kind == 'bgm' and not any(c['target'] in (0x36773, 0x367DC, 0x5731E, 0x56C8C)
                                               for c in before['originalCalls']):
                raise ValueError(f'第 {number} 句音乐来自选段之前，请从播放音乐的原句开始导入再改。')
            if kind in audio.get(number, {}):
                raise ValueError(f'第 {number} 句有多条同类音频修改。')
            if a and b and (a['dur'] != b['dur'] or _changed(a['p'], b['p'], {'asset', 'op'})):
                raise ValueError(f'第 {number} 句的原作音量、循环或淡入时间已变动。')
            value = ''
            if b and b['p']['op'] == 'play':
                value = _audio_id(project, b['p']['asset'], kind)
            elif b and b['p']['op'] != 'stop':
                raise ValueError(f'第 {number} 句无法写回该声音操作。')
            audio.setdefault(number, {})[kind] = value
        else:
            raise ValueError(f'第 {number} 句的 {kind} 修改尚不能写回原作，已停止整份导出。')


def _replace_arguments(payload, substitutions):
    # Leave source addresses intact, including text offsets used by patch.dat.
    # Each local wrapper forwards untouched arguments verbatim.
    result = bytearray(payload)
    for call, values in substitutions:
        site, target = call['offset'], call['target']
        count = len(call['literal_arguments'])
        if set(values).intersection(call.get('dynamicArguments', ())):
            raise ValueError(f'0x{site:X} 含运行时计算参数，不能覆盖。')
        if (payload[target:target+2] != bytes((1, count)) or result[site:site+5] != _call(target)
                or not all(0 <= i < count for i in values)):
            raise ValueError(f'无法确认 0x{site:X} 的原作参数。')
        result[site:site+5] = _call(len(result))
        result.extend((1, count, 0))
        for i in range(count):
            result.extend(_push(values[i]) if i in values else pack('<Bb', 16, i-count-1))
        result.extend(_call(target) + b'\x04')
    return bytes(result)


def _sakura_camera(ref, action, calls):
    candidates = [c for c in calls if c['target'] in (0x5261B, 0x526A3)]
    if len(candidates) != 1 or _changed(action, ref, {'p', 'dur'}) or _changed(action['p'], ref['p'], {'cx', 'cy', 'zoom'}):
        raise ValueError('无法唯一确定原作镜头或缓动。')
    call = candidates[0]
    params = action['p']
    def native(p):
        return [round((p['cx']-640)*2), round((p['cy']-360)*2), round(2000-200000/p['zoom'])]
    if native(ref['p']) != call['literal_arguments'][:3]:
        raise ValueError('原作镜头坐标无法反算。')
    values = dict(enumerate(native(params)))
    if ref['dur'] != action['dur']:
        if call['target'] != 0x526A3 or not action['dur']:
            raise ValueError('不能将瞬切镜头与持续移动直接互换。')
        values[3] = round(action['dur']) + 25
    return call, values


def _cg_frame_edit(call, ref, action):
    """Invert the imported CG plane projection, leaving untouched native defaults intact."""
    arity = len(call['literal_arguments'])
    moving = arity == 12
    allowed = {'p', 'curve', 'dur'} if moving else {'p'}
    q, before = action['p'], ref['p']
    if (arity not in (6, 12) or _changed(action, ref, allowed)
            or _changed(q, before, {'x', 'y', 's'})
            or (moving and (round(action['dur']) < 1 or action['curve'] not in (2, 3, 4)))):
        raise ValueError('请保留原作 CG 构图的运动类型和有效时长。')
    z = round(200000 / q['s'])
    base = 0 if moving else 1
    values = {}
    for i, field in enumerate(('x', 'y')):
        if q[field] != before[field] or q['s'] != before['s']:
            coordinate = round(q[field] * z / ref.get('originalCgScale', (2000, 2000))[i])
            if coordinate == -1:
                raise ValueError('CG 坐标与原作保留值冲突。')
            values[base + i] = coordinate
    if q['s'] != before['s']:
        values[base + 2] = z
    if action['dur'] != ref['dur']:
        values[4] = round(action['dur'])
    if action['curve'] != ref['curve']:
        values[5] = action['curve']
    return call, values


def _bound_actions(beat, old, scene, substitutions, paths, *, clips, sakura=False):
    """Handle edits bound to one original call, including pre-dialogue actions."""
    if beat['actions'] == old['actions']:
        return beat
    actions = list(beat['actions'])
    calls = {c['offset']: c for c in old['originalCalls']}
    # Several actor tracks can share a single native duration argument.
    commits = {}
    actor_motions = set()
    for i, (a, ref) in enumerate(zip(actions, old['actions'])):
        if a == ref or a['id'] != ref['id']:
            continue
        q = a['p']
        if 'originalCommit' in ref and not _changed(a, ref, {'dur'}):
            site = ref['originalCommit']
            ms = round(a['dur'])
            if not 2 <= ms <= 6000:
                raise ValueError('原作批量立绘切换时长须在 2 到 6000 毫秒之间。')
            if site not in commits:
                group = {r['id'] for r in old['actions'] if r.get('originalCommit') == site}
                durations = [round(x['dur']) for x in beat['actions'] if x['id'] in group]
                if len(durations) != len(group) or any(d != ms for d in durations):
                    raise ValueError('原作同批立绘共用时长，请把这批动作设为相同的毫秒数。')
                commits[site] = ms
                substitutions.append((calls[site], {0: ms}))
        elif 'originalActorColor' in ref:
            from .original_actor_color import invert_actor_color_edits
            substitutions.append(invert_actor_color_edits(calls[ref['originalActorColor']], a, ref))
        elif 'originalOverlay' in ref:
            site = ref['originalOverlay']
            if type(a['dur']) is not int or not 1 <= a['dur'] <= 6000:
                raise ValueError('图层渐变时长须为 1～6000 毫秒。')
            if ref['p']['effect'] == 'illustration':
                if _changed(a, ref, {'dur'}):
                    raise ValueError('原作多层插图仅能修改渐变时长。')
                clips[site] = a['dur']
            else:
                fields = {'pulse'} if ref['p']['op'] == 'start' else set()
                if (_changed(a, ref, {'dur', 'p'}) or _changed(q, ref['p'], fields)
                        or fields and type(q.get('pulse')) is not bool):
                    raise ValueError('原作光影仅能修改渐变与循环缩放。')
                values = {3: a['dur']} if a['dur'] != ref['dur'] else {}
                if q.get('pulse') != ref['p'].get('pulse'):
                    values[1] = int(q['pulse'])
                substitutions.append((calls[site], values))
        elif 'originalAudioFade' in ref and not _changed(a, ref, {'dur'}):
            site, arg = ref['originalAudioFade']
            # Sakura adds two seconds. Hoshi passes the literal to both AudioStop calls.
            bias = 2000 if sakura and ref['type'] == 'bgm' else 0
            if type(a['dur']) is not int or not bias <= a['dur'] <= 60000:
                raise ValueError(f'原作声音渐变时长须为 {bias}～60000 毫秒的整数。')
            substitutions.append((calls[site], {arg: a['dur'] - bias}))
        elif 'originalCgFrame' in ref:
            substitutions.append(_cg_frame_edit(calls[ref['originalCgFrame']], ref, a))
        elif 'originalShake' in ref:
            if (_changed(a, ref, {'p', 'dur'}) or _changed(q, ref['p'], {'cycles', 'axis', 'intensity', 'decay', 'stepMs'})
                    or a['dur'] != 4*q['cycles']*q['stepMs']):
                raise ValueError('震动参数与时长不一致。')
            values = {0: q['cycles']-1, 1: q['axis'], 2: q['intensity'], 3: True if q['decay'] else 0, 6: q['stepMs']}
            substitutions.append((calls[ref['originalShake']], values))
        elif 'originalActorMotion' in ref:
            site = ref['originalActorMotion']
            if site not in actor_motions:
                from .original_actor_motion import invert_actor_motion_edits
                by_new = {x['id']: x for x in beat['actions']}
                group_refs = [r for r in old['actions'] if r.get('originalActorMotion') == site]
                if any(r['id'] not in by_new for r in group_refs):
                    raise ValueError('不能单独删除原作角色立绘运动的组成动作。')
                group_pairs = [(by_new[r['id']], r) for r in group_refs]
                call_obj, values = invert_actor_motion_edits(calls[site], group_pairs)
                if values:
                    substitutions.append((call_obj, values))
                actor_motions.add(site)
        elif 'originalMotion' in ref:
            if calls[ref['originalMotion']].get('dynamicArguments'):
                raise ValueError('这段移动依赖运行时计算，不能用固定数值覆盖。')
            if (_changed(a, ref, {'p', 'dur'}) or _changed(q, ref['p'], {'segments'})
                    or not q.get('segments') or a['dur'] != sum(step['dur'] for step in q['segments'])):
                raise ValueError('请保留原作移动的目标角色和分段总时长。')
            scale = ref.get('motionScale')
            if not scale:
                actor = next(act for act in scene['actors'] if act['key'] == ref['target'])
                scale = (600/actor['originalDepth'],)*2
            paths.append((calls[ref['originalMotion']], q['segments'], scale))
        elif ref['type'] == 'camera' and not _changed(a, ref, {'p', 'dur'}):
            if sakura:
                if any(c['target'] in (0x5261B, 0x526A3) for c in calls.values()):
                    substitutions.append(_sakura_camera(ref, a, list(calls.values())))
                else:
                    continue
            else:
                native = [c for c in calls.values() if c['target'] in (V3D_SET_TARGET, V3D_MOTION_TARGET)]
                if len(native) != 1 or _changed(q, ref['p'], {'cx', 'cy', 'zoom'}):
                    continue
                from .original_timeline_import import _v3d_to_studio_camera
                call = native[0]
                if _v3d_to_studio_camera(call.get('static_endpoint')) != ref['p']:
                    raise ValueError('无法验证这处镜头的初始参数。')
                vals = {k: v for k, (field, v) in enumerate((
                    ('cx', round((q['cx']-640)*1.3125)), ('cy', round((q['cy']-360)*1.75)),
                    ('zoom', round(1900-210000/q['zoom'])))) if q[field] != ref['p'][field]}
                if a['dur'] != ref['dur']:
                    if call['target'] != V3D_MOTION_TARGET or a['dur'] <= 0:
                        raise ValueError('瞬切和持续镜头不能直接互换。')
                    vals[3] = round(a['dur'])
                substitutions.append((call, vals))
        else:
            continue
        actions[i] = ref
    return dict(beat, actions=actions)


def _compile_aligned_timeline(
    project,
    baseline,
    index,
    *,
    recast=None,
    sidecars=None,
    base_payload=None,
    skip_text_lines=frozenset(),
    action_delta_span=None,
    validate_action_delta=None,
    return_zh_edits=False,
):
    origin = project['originalHcb']
    source = Path(origin['path'])
    sakura = origin['sourceId'] == 'sakura'
    translated = origin.get('translation') == 'patch.dat'
    patch = source.with_name('patch.dat')
    active, clean, identity, source_rows = index.active, index.clean, index.identity, index.rows
    zh_edits, sakura_faces, paths, substitutions = {}, [], [], []
    clips = {}
    portrait_edits = {}
    action_edits = []
    from .original_extra_actions import prepare_extra_actions, write_extra_actions
    project, extras = prepare_extra_actions(project, baseline, index)
    if extras and action_delta_span is not None:
        from dataclasses import replace
        # A copied occurrence owns only the commands before its own dialogue.
        # The sequence compiler restores the stage once at the real window exit.
        lo, hi = action_delta_span
        if any(h.before_ops and not lo <= h.site < hi for h in extras.hooks):
            raise ValueError('新增动作的调用点超出当前节拍，无法独立写回。')
        if validate_action_delta is not None:
            validate_action_delta(extras)
        extras = replace(extras, hooks=tuple(replace(h, after_ops=()) for h in extras.hooks if h.before_ops))
    if sakura:
        from .original_dialogue_index import FULL_NUMBER_START
        if origin['first'] >= FULL_NUMBER_START:
            from .original_action_delta import ActionDeltaPlan, CommitHookOp, prepare_actions
            from .original_sakura_catalog import load_catalog
            project, action_edits = prepare_actions(project, baseline, load_catalog(active))
            if action_edits and validate_action_delta is not None:
                validate_action_delta(action_edits)
            if action_edits and action_delta_span is not None:
                span_start, span_end = action_delta_span
                for rep in action_edits.replacements:
                    if not (span_start <= rep.site < span_end):
                        raise ValueError(f'动作改写调用点 0x{rep.site:X} 超出当前节拍字节码区间，无法在复制/重排中独立写回。')
                scoped_hooks = []
                for hook in action_edits.hooks:
                    if span_start <= hook.site < span_end:
                        if hook.before_ops:
                            scoped_hooks.append(
                                CommitHookOp(
                                    line=hook.line,
                                    site=hook.site,
                                    arity=hook.arity,
                                    before_ops=hook.before_ops,
                                    after_ops=(),
                                )
                            )
                action_edits = ActionDeltaPlan(
                    replacements=action_edits.replacements,
                    hooks=tuple(scoped_hooks),
                )
        from .original_sakura import change_music, change_face, patch_text
    for section in ('externalGraphics', 'audioAssets', 'externalSources'):
        for key, entry in baseline.get(section, {}).items():
            if project.get(section, {}).get(key) != entry:
                raise ValueError(f'来源素材 {key} 被改写或移除，请在时间线上替换素材。')
    if project['source'] != baseline['source']:
        raise ValueError('导出来源与导入时不一致。')
    if _changed(project, baseline, {'title', 'nextSerial', 'externalGraphics', 'audioAssets',
                                     'externalSources', 'cast', 'scenes', 'chapters'}):
        raise ValueError('工程包含无法映射回原作的全局设置，已停止导出。')
    for old in baseline['cast']:
        char = next((c for c in project['cast'] if c['id'] == old['id']), None)
        if not char or char['name'] != old['name'] or any(not _matches_body(b, char['bodies'], source) for b in old['bodies']):
            raise ValueError(f"角色 {old['name']} 的原作身份或立绘已变更。")
    if project['scenes'].keys() != baseline['scenes'].keys() or project['chapters'] != baseline['chapters']:
        raise ValueError('新增场景或章节发生变化，无法映射回原作。')
    scene = next(iter(project['scenes'].values()))
    original = baseline['scenes'][scene['id']]
    if _changed(scene, original, {'beats', 'title', 'hiddenPortrait'}):
        raise ValueError('开场状态、演员或场景出口已修改，无法完整导出。')
    expected = {b['originalLine']: b for b in original['beats'] if not b.get('originalPrelude')}
    numbers = [b.get('originalLine') for b in scene['beats'] if not b.get('originalPrelude')]
    retained = set(numbers)
    if not numbers or numbers != [n for n in expected if n in retained]:
        raise ValueError('含新增、重复或移位的拍，原作位置无法确定。')
    if [b['id'] for b in scene['beats']] != [b['id'] for b in original['beats']
                                              if b['originalLine'] in retained]:
        raise ValueError('原作过场与所属台词不匹配，请保留过场拍。')
    skipped = {b['originalLine'] for b in scene['beats'] if b.get('skippedDialogue')}
    missing = sorted((set(expected) - retained) | skipped)
    if missing and len(missing) != missing[-1] - missing[0] + 1:
        raise ValueError('一次只能跳过一个连续区间。')
    if (sakura or origin['first'] >= REACTION_START) and (missing or scene.get('hiddenPortrait')):
        raise ValueError('这一段还不能跳过剧情或隐藏立绘。')
    rows = {r['number']: r for r in source_rows}
    music = []
    texts, audio, faces, visuals = [], {}, {}, {}
    by_id = {b['id']: b for b in original['beats']}
    for beat in scene['beats']:
        n = beat['originalLine']
        beat = _bound_actions(beat, by_id[beat['id']], original, substitutions, paths, clips=clips, sakura=sakura)
        if beat.get('originalPrelude'):
            old = by_id[beat['id']]
            if old != beat and old['kind'] == 'transition' and not _changed(beat, old, {'dur'}):
                if 'originalFade' in old:
                    call = next(c for c in old['originalCalls'] if c['offset'] == old['originalFade'])
                    if type(beat['dur']) is not int or not 1 <= beat['dur'] <= 60000:
                        raise ValueError(f'第 {n} 句原作淡入淡出时长须为 1～60000 毫秒的整数。')
                    substitutions.append((call, {0: beat['dur']}))
                    continue
                target = 0x55D3D if sakura else 0x57F42
                transitions = [c for c in old['originalCalls'] if c['target'] == target]
                if len(transitions) == 1 and transitions[0]['literal_arguments'][1] in (None, old['dur']):
                    substitutions.append((transitions[0], {1: round(beat['dur'])}))
                    continue
            if old != beat and old['kind'] == 'wait' and 'originalWait' in old and not _changed(beat, old, {'dur'}):
                wait_call = next((c for c in old['originalCalls'] if c['offset'] == old['originalWait']), None)
                arg_idx = old.get('originalWaitArg', 0)
                new_dur = beat.get('dur')
                if (wait_call is None or type(new_dur) is not int or not 1 <= new_dur <= 60000
                        or not (0 <= arg_idx < len(wait_call['literal_arguments']))
                        or wait_call['literal_arguments'][arg_idx] not in (None, old.get('dur'))):
                    raise ValueError(f'第 {n} 句原作等待时长须为 1～60000 毫秒的整数。')
                substitutions.append((wait_call, {arg_idx: new_dur}))
                continue
            if beat != old:
                raise ValueError(f'第 {n} 句前有连续转场，目前只支持原样保留这段过场。')
            continue
        old = expected[n]
        if n in skipped:
            if beat['kind'] != 'wait' or _changed(beat, old, {'kind', 'text', 'speaker', 'voice', 'skippedDialogue'}):
                raise ValueError(f'第 {n} 句已跳过，不能同时修改这一拍的演出。')
            continue
        if _changed(beat, old, {'text', 'voice', 'actions', 'note'}):
            raise ValueError(f'第 {n} 句有无法还原的原作字段变更。')
        row = rows[n]
        if beat['text'] != old['text'] and n not in skip_text_lines:
            src = row['source']
            if sakura and translated:
                zh_edits[src['text_slot_offset'] + 2] = beat['text']
            else:
                texts.append(TextEdit(src['resolved_text_offset'], row['text'], beat['text'], src['text_slot_offset']))
        if origin.get('partialImport'):
            if _changed(beat, old, {'text', 'note', 'actions'}) or len(beat['actions']) != len(old['actions']):
                raise ValueError('此版本只支持回写台词和已识别的原作演出。')
            for action, ref in zip(beat['actions'], old['actions']):
                if action == ref:
                    continue
                if ('originalPortrait' not in ref or ref['type'] not in ('expr', 'swap')
                        or _changed(action, ref, {'p'}) or _changed(action['p'], ref['p'], {'expr'})):
                    raise ValueError(f'第 {n} 句只能回写已绑定的原作表情。')
                site = ref['originalPortrait']
                call = next(c for c in old['originalCalls'] if c['offset'] == site)
                portrait_edits[site] = call, action['p']['expr']
            continue
        if sakura:
            if beat.get('voice') != old.get('voice'):
                if not beat.get('voice') or not old.get('voice') or _changed(beat['voice'], old['voice'], {'asset'}):
                    raise ValueError(f'第 {n} 句只能替换已有配音。')
                voice_id = int(_audio_id(project, old['voice']['asset'], 'voice'))
                candidates = [c for c in old['originalCalls'] if c['literal_arguments'] == [voice_id, None, None]]
                if len(candidates) != 1:
                    raise ValueError(f'第 {n} 句配音调用不唯一。')
                substitutions.append((candidates[0], {0: int(_audio_id(project, beat['voice']['asset'], 'voice'))}))
            if beat['actions'] != old['actions']:
                if len(beat['actions']) != len(old['actions']):
                    raise ValueError(f'第 {n} 句不能增删原作动作。')
                for action, ref in zip(beat['actions'], old['actions']):
                    if action == ref:
                        continue
                    if ref.get('originalLight') is not None and ref['p']['effect'] == 'halo':
                        if (_changed(action, ref, {'p', 'dur'}) or _changed(action['p'], ref['p'], {'pulse', 'additive'})
                                or ref['p'].get('images') == ['EF_e08_C']):
                            raise ValueError(f'第 {n} 句光影图层的修改无法还原。')
                        call = next(c for c in old['originalCalls'] if c['offset'] == ref['originalLight'])
                        values = {3: action['dur']}
                        if ref['p']['op'] == 'start':
                            values[1] = int(action['p']['pulse'])
                            values[4] = int(action['p']['additive'])
                        substitutions.append((call, values))
                        continue
                    if ref['type'] == 'camera':
                        substitutions.append(_sakura_camera(ref, action, old['originalCalls']))
                        continue
                    if _changed(action, ref, {'p'}):
                        raise ValueError(f'第 {n} 句动作时间、目标或顺序发生变化。')
                    if ref['type'] == 'bgm' and ref['p']['op'] == 'play' and not _changed(action['p'], ref['p'], {'asset'}):
                        track = int(_audio_id(project, ref['p']['asset'], 'bgm'))
                        from .original_sakura import MUSIC
                        candidates = [c for c in old['originalCalls'] if c['target'] == MUSIC + (track-19)*20]
                        if len(candidates) != 1:
                            raise ValueError(f'第 {n} 句没有独立的原作配乐调用。')
                        music.append((candidates[0], int(_audio_id(project, action['p']['asset'], 'bgm'))))
                    elif ref['type'] in ('expr', 'swap') and not _changed(action['p'], ref['p'], {'expr'}):
                        candidates = [c for c in row['functions']['source_ref']['calls']
                                      if c.get('event_kind') == 'portrait_show'
                                      and 'a'+str(c['native_identity'][0]) == ref['target'].split('-', 1)[0]]
                        if len(candidates) != 1:
                            raise ValueError(f'第 {n} 句找不到对应的表情调用。')
                        sakura_faces.append((candidates[0], action['p']['expr']))
                    else:
                        raise ValueError(f"第 {n} 句的 {ref['type']} 改动不能写回 Sakura.hcb。")
            continue
        if beat.get('voice') != old.get('voice'):
            voice = beat.get('voice')
            if voice and voice['volume'] != (old.get('voice') or {}).get('volume', 100):
                raise ValueError(f'第 {n} 句不支持单独改写原作语音音量。')
            if origin.get('section'):
                matches = [c for c in old['originalCalls'] if c.get('event_kind') == 'speaker']
                if (len(matches) != 1 or not voice or not old.get('voice')
                        or _changed(voice, old['voice'], {'asset'}) or not matches[0]['literal_arguments']):
                    raise ValueError(f'第 {n} 句没有唯一可替换的配音。')
                substitutions.append((matches[0], {0: int(_audio_id(project, voice['asset'], 'voice'))}))
            else:
                audio[n] = {'voice': _audio_id(project, voice['asset'], 'voice') if voice else ''}
        _action_edits(project, scene, old, beat, row, faces, visuals, audio)

    if base_payload is None:
        if recast and sakura:
            # Bind per-beat expression overrides before emitting entry/exit helpers.
            remaining = []
            for call, frame in sakura_faces:
                site = call['offset']
                if site in recast.targets:
                    recast.targets[site] = (*recast.targets[site][:3], frame)
                else:
                    remaining.append((call, frame))
            sakura_faces = remaining
        payload = recast.write(active) if recast else active
    else:
        payload = base_payload
        if recast and sakura and sakura_faces:
            rebound = []
            for call, frame in sakura_faces:
                site = call['offset']
                if site in recast.targets:
                    if payload[site] != 2:
                        raise ValueError(f'调用点 0x{site:X} 已被换人辅助补丁占用，无法在复制/重排中单独改写表情。')
                    cur_target = unpack_from('<I', payload, site + 1)[0]
                    if cur_target >= len(active):
                        raise ValueError(f'调用点 0x{site:X} 指向扩展换人辅助函数，无法在复制/重排中单独改写表情。')
                    rebound.append((dict(call, target=cur_target, native_identity=list(recast.targets[site])), frame))
                else:
                    rebound.append((call, frame))
            sakura_faces = rebound
    if portrait_edits:
        from .original_portrait_track import replace_frames
        if recast:
            for site, (call, frame) in list(portrait_edits.items()):
                if site in recast.replacements:
                    portrait_edits[site] = dict(call, target=recast.replacements[site][1]), frame
        payload = replace_frames(payload, index.portraits, portrait_edits)
    for call, track in music:
        payload = change_music(payload, track, call['offset'])
    if sakura:
        for call, frame in sakura_faces:
            payload = change_face(payload, call, frame)
        if translated and not return_zh_edits:
            if sidecars is None:
                raise ValueError("汉化版需要同时另存 patch.dat。")
            sidecars["patch.dat"] = patch_text(patch.read_bytes(), zh_edits)
    mask = scene.get('hiddenPortrait')
    if mask:
        from .original_portrait_range import build_hidden_portrait
        start, end = mask['first'], mask['last']
        if not origin['first'] <= start <= end <= origin['last'] or missing:
            raise ValueError('隐藏区间必须在原选段内，且不能和剧情删除混用。')
        payload = build_hidden_portrait(active, clean, start_line=start, end_line=end,
                                        actor=_actor_id(scene, project, mask['actor']))
    if texts:
        payload, _ = build_text_candidate(payload, texts, encoding="sjis" if sakura or origin.get('partialImport') else SUPPORTED[identity])
    if faces:
        wrappers = _verified_wrappers(clean)
        result = bytearray(payload)
        for slot, (target, frame) in faces.items():
            wrapper = _options(active, wrappers, target).get(frame)
            if wrapper is None or result[slot:slot + 5] != _call(target):
                raise ValueError('表情帧没有对应原作调用，或与隐藏区间重叠。')
            result[slot:slot + 5] = _call(wrapper)
        payload = bytes(result)
    if visuals:
        payload = _visual_hooks(payload, active, clean, rows, visuals)
    if audio:
        from .original_range_audio import apply_audio
        payload = apply_audio(payload, active, clean, audio)
    if missing:
        from .original_range_skip import apply_skip
        payload = apply_skip(payload, active, clean, start_line=missing[0], end_line=missing[-1])
    if clips:
        from .original_overlays import retime
        payload = retime(payload, clips, source_rows)
    if substitutions:
        payload = _replace_arguments(payload, substitutions)
    if paths:
        from .original_motion import write_paths
        if sakura:
            from .sakura_motion import MOTION
        else:
            from .original_hoshi import MOTION
        if recast:
            updated = []
            for call, segments, scale in paths:
                args = list(call['literal_arguments'])
                args[0] = recast.actor_map.get(args[0], args[0])
                updated.append((dict(call, literal_arguments=args), segments, scale))
            paths = updated
        payload = write_paths(payload, paths, MOTION)
    if action_edits:
        from .original_action_delta import write_actions
        payload = write_actions(payload, action_edits)
    if extras:
        payload = write_extra_actions(payload, extras)
    if return_zh_edits:
        return payload, zh_edits
    return payload


def build_timeline(project, baseline, *, sidecars=None):
    """Compile only edits which can be traced to their original native calls."""
    origin = project['originalHcb']
    if origin != baseline['originalHcb']:
        raise ValueError('原作来源或选区已变化，请重新导入。')
    source = Path(origin['path'])
    translated = origin.get('translation') == 'patch.dat'
    patch = source.with_name('patch.dat')
    index = read_source(patch if translated else source, origin['first'])
    if index.game != origin['sourceId'] or index.identity != origin['identity']:
        raise ValueError('原作脚本已变化，请重新导入选段。')
    recast = None
    if project.get('originalRecast'):
        from .original_recast import Selection
        recast = Selection(index, origin)
        baseline = recast.rebuild(baseline, project['originalRecast'])
    from .original_beat_sequence import apply_beat_sequence, build_sequence_plan
    sequence_plan = build_sequence_plan(project, baseline)
    if sequence_plan is not None:
        return apply_beat_sequence(
            project,
            baseline,
            index,
            sequence_plan,
            recast=recast,
            sidecars=sidecars,
            compile_edits=_compile_aligned_timeline,
        )
    from .original_cut_timeline import JOIN_MS, normalize_cuts
    project, cut_ranges = normalize_cuts(project, baseline)
    payload = _compile_aligned_timeline(project, baseline, index, recast=recast, sidecars=sidecars)
    if cut_ranges:
        from .original_beat_cut import apply_cuts
        payload = apply_cuts(payload, index, baseline, cut_ranges, transition_ms=JOIN_MS)
    return payload

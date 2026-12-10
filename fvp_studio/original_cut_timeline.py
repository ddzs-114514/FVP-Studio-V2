"""Map removed original dialogue groups to native spans and compact stage joins."""
from itertools import groupby

from .original_dialogue_index import FULL_NUMBER_START

JOIN_MS = 450


def supported(project):
    origin = project.get('originalHcb') or {}
    return (origin.get('sourceId') in ('sakura', 'hoshi', 'studio')
            and origin.get('first', 0) >= FULL_NUMBER_START)


def _join(first, last, removed, visible, next_beat):
    """Keep only persistent endpoints. Never replay speech, gestures or one-shot SE."""
    before = visible.copy()
    latest = {}
    clear = False
    for beat in removed:
        if 'clearStage' in beat.get('stageSetup', ()):
            clear = True
            latest = {k: a for k, a in latest.items() if a['target'] not in ('stage', 'cgview')}
        for a in beat['actions']:
            t, typ, q = a['target'], a['type'], a['p']
            key = (t, typ)
            if typ in ('enter', 'exit'):
                if typ == 'enter':
                    visible.add(t)
                else:
                    visible.discard(t)
                for k in list(latest):
                    if k[0] == t:
                        del latest[k]
                key = (t, 'presence')
                a = dict(a, p={'preset': 'cut'})
            elif typ == 'move' and q.get('segments'):
                dx = sum(v['dx'] for v in q['segments'])
                dy = sum(v['dy'] for v in q['segments'])
                if not dx and not dy:
                    continue
                prev = latest.get(key)
                if prev and prev['p'].get('x') is not None and prev['p'].get('y') is not None:
                    a = dict(a, p=dict(x=prev['p']['x'] + dx, y=prev['p']['y'] + dy))
                else:
                    segs = prev['p'].get('segments', []) if prev else []
                    a = dict(a, p=dict(x=None, y=None, segments=[dict(
                        dx=dx + sum(v['dx'] for v in segs), dy=dy + sum(v['dy'] for v in segs),
                        dur=0, curve=3)]))
            elif typ == 'swap':
                latest.pop((t, 'expr'), None)
            elif typ == 'expr' and (t, 'swap') in latest:
                swap = latest[t, 'swap']
                latest[t, 'swap'] = dict(swap, p=dict(swap['p'], expr=q['expr']))
                continue
            elif typ == 'stageFx':
                if q.get('effect') in ('shake', 'impact', 'speed', 'eyecatch'):
                    continue
                if 'planes' in q:
                    # A plane cleanup trims the starts kept so far and is replayed before them.
                    from .original_hoshi import release_planes
                    prior = latest.pop((t, 'planes'), None)
                    if prior:
                        lo, hi = prior['p']['planes']
                        a = dict(a, p=dict(q, planes=[min(lo, q['planes'][0]), max(hi, q['planes'][1])]))
                    latest[t, 'planes'] = a
                    span = range(q['planes'][0], q['planes'][1] + 1)
                    for k in [k for k, v in latest.items() if k[0] == t and v['type'] == 'stageFx'
                              and v['p'].get('op') == 'start']:
                        start = latest.pop(k)
                        kept = release_planes(start['p'], span)
                        if kept is not None:
                            latest[k] = dict(start, p=kept)
                    continue
                key = (t, q['effect'])
            elif typ == 'actorFx':
                if q.get('op') == 'start' and not q.get('loop'):
                    continue
            elif typ == 'se':
                if q.get('op') == 'play' and not q.get('loop'):
                    continue
            elif typ == 'bgm' and q.get('op') in ('keep', 'volume'):
                if q['op'] == 'volume':
                    music = latest.get(key, a)
                    latest[key] = dict(music, p=dict(music['p'], volume=q['volume']))
                continue
            elif typ in ('cg', 'cgexit'):
                key = (t, 'cg')
                # A new CG may inherit the current framing. Only an exit resets the plane.
                if typ == 'cgexit':
                    latest.pop(('cgview', 'cgxf'), None)
            elif typ == 'bg':
                latest.pop((t, 'bgblur'), None)
            elif typ in ('nod', 'sway'):
                continue
            latest[key] = a
    bid = f'join-{first}-{last}'
    actions = []
    for a in latest.values():
        t, typ = a['target'], a['type']
        if t not in ('stage', 'camera', 'audio', 'cgview') and t not in visible:
            if typ != 'exit' or t not in before:
                continue
        item = dict(id=f'{bid}-{len(actions)+1}', target=t, type=typ, p=a['p'],
                    dur=0, curve=3 if typ == 'cgxf' else a['curve'])
        if 'nativeBaseHeight' in a:
            item['nativeBaseHeight'] = a['nativeBaseHeight']
        actions.append(item)
    if not actions and not clear:
        return None
    visual = clear or any(a['target'] != 'audio' for a in actions)
    dissolve = visual and not (next_beat and next_beat.get('originalPrelude'))
    beat = dict(id=bid, originalJoin=[first, last], actions=actions, kind='wait', dur=0)
    if dissolve:
        beat.update(kind='transition', method='dissolve', dur=JOIN_MS)
    if clear:
        beat['stageSetup'] = ['clearStage']
    return beat


def assemble(scene, original, delete=()):
    """Build a compact preview and a complete source-addressed view for writeback."""
    kept = [b for b in scene['beats'] if 'originalJoin' not in b]
    numbers = {b.get('originalLine') for b in kept if not b.get('originalPrelude')}
    old = original['beats']
    if [b['id'] for b in kept] != [b['id'] for b in old if b['originalLine'] in numbers]:
        raise ValueError('原作节拍顺序或附属转场已改变，无法定位要删除的区间。')
    numbers.difference_update(delete)
    current = {b['id']: b for b in kept if b.get('originalLine') in numbers}
    full, preview, ranges = [], [], []
    visible = {a['key'] for a in original['actors'] if a['atStart']}
    for keep, group in groupby(old, lambda b: b['originalLine'] in numbers):
        if keep:
            for ref in group:
                b = current[ref['id']]
                if b.get('originalLine') != ref['originalLine']:
                    raise ValueError('原作句号已变化，请重新导入。')
                preview.append(b)
                full.append(b)
                for a in b['actions']:
                    if a['type'] == 'enter':
                        visible.add(a['target'])
                    elif a['type'] == 'exit':
                        visible.discard(a['target'])
        else:
            removed = list(group)
            full.extend(removed)
            first, last = removed[0]['originalLine'], removed[-1]['originalLine']
            ranges.append((first, last))
            following = old[len(full)] if len(full) < len(old) else None
            join = _join(first, last, removed, visible, following)
            if join:
                preview.append(join)
    return preview, full, ranges


def normalize_cuts(project, baseline):
    if not supported(project) or len(project['scenes']) != 1:
        return project, []
    sid, scene = next(iter(project['scenes'].items()))
    original = baseline['scenes'].get(sid)
    if not original or (len(scene['beats']) == len(original['beats'])
                        and not any('originalJoin' in b for b in scene['beats'])):
        return project, []
    preview, full, ranges = assemble(scene, original)
    if preview != scene['beats']:
        raise ValueError('自动衔接拍已被更改或移除，请撤销该修改后再导出。')
    if ranges and (scene.get('hiddenPortrait') or any(b.get('skippedDialogue') for b in full)):
        raise ValueError('删除剧情不能与旧版隐藏或跳过台词混用。')
    return dict(project, scenes={sid: dict(scene, beats=full)}), ranges

"""Desktop entry point for deleting original timeline groups."""
from functools import lru_cache
import json
from pathlib import Path
import sys

import desktop_launcher as launcher

if launcher.ROOT not in sys.path:
    sys.path.append(launcher.ROOT)

from fvp_studio.original_cut_timeline import assemble, supported
from fvp_studio.original_source import read_source


@lru_cache(maxsize=1)
def _baseline(path, first, last, plan, stamps):
    # Reuse one immutable import across individual deletions. A changed source invalidates it.
    source = read_source(path, first)
    project = source.project(first, last)['project']
    if plan:
        from fvp_studio.original_recast import Selection
        project = Selection(source, project['originalHcb']).rebuild(project, json.loads(plan))
    return project


def cut_scene(project, scene_id, ids):
    if not supported(project) or scene_id not in project['scenes']:
        raise ValueError('请在已导入的原作选段上删除节拍。')
    scene = project['scenes'][scene_id]
    lines = {b['id']: b['originalLine'] for b in scene['beats']
             if b['kind'] == 'line' and 'originalLine' in b and not b.get('originalPrelude')}
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= lines.keys():
        raise ValueError('请选择当前场景中不重复的原作台词，附属过场和衔接拍会一起处理。')
    # A copied line shares its source number with the original. Only the selected
    # occurrence and its own prelude disappear while another occurrence survives.
    from desktop_beat_cut import group_start
    selected = set(ids)
    remaining = {n for key, n in lines.items() if key not in selected}
    beats = scene['beats']
    removed = set()
    for i, beat in enumerate(beats):
        if beat['id'] in selected:
            removed.update(range(group_start(beats, i), i + 1))
    kept = [b for i, b in enumerate(beats) if i not in removed]
    if set(lines.values()) == remaining:
        return dict(scene, beats=kept)
    origin = project['originalHcb']
    paths = [Path(origin['path'])]
    if origin.get('translation') == 'patch.dat':
        paths.append(paths[0].with_name('patch.dat'))
    plan = project.get('originalRecast')
    base = _baseline(paths[-1], origin['first'], origin['last'], json.dumps(plan) if plan else '',
                     tuple(p.stat().st_mtime_ns for p in paths))
    if base['originalHcb'] != origin or scene_id not in base['scenes']:
        raise ValueError('原作脚本或选段已经变化，请重新导入。')
    original = base['scenes'][scene_id]
    from fvp_studio.original_beat_sequence import build_sequence_plan
    sequence = build_sequence_plan(project, base)
    if sequence is not None:
        # Only a missing source line creates a bridge. Keep the user's occurrence
        # order and IDs, including copies with their own text and actions.
        missing = set(sequence.baseline_lines) - remaining
        canonical, _, _ = assemble(original, original, missing)
        joins = iter(b for b in canonical if 'originalJoin' in b)
        join = next(joins, None)
        preview = []
        for b in kept:
            if 'originalJoin' in b:
                continue
            while join and join['originalJoin'][1] < b['originalLine']:
                preview.append(join)
                join = next(joins, None)
            preview.append(b)
        if join:
            preview.extend([join, *joins])
        return dict(scene, beats=preview)
    if any('originalJoin' in b for b in scene['beats']) and assemble(scene, original)[0] != scene['beats']:
        raise ValueError('自动衔接拍已被更改，请先撤销该修改。')
    preview, _, _ = assemble(scene, original, {lines[key] for key in ids})
    return dict(scene, beats=preview)

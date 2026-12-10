"""One source selection and range API for desktop import and complete HCB export."""
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable
from pathlib import Path

from .original_dialogue_index import FULL_NUMBER_START
from .original_performance import record_gaps, section_rows, shake
from .original_scene_import import _extract_scene, _validated_source, REACTION_START


@dataclass
class Source:
    game: str
    path: Path
    identity: str
    active: bytes
    clean: bytes
    rows: list
    build: Callable
    portraits: object = None
    portrait_layout: object = None
    stage_specs: tuple = ()

    def project(self, first, last):
        window = section_rows(self.rows, first, last)
        doc = self.build(self, first, last, window)
        reasons = doc.pop('_gapReasons', None)
        project = doc['project']
        project['originalHcb']['identity'] = self.identity
        if 'function_offset' in window[-1]['source']:
            record_gaps(project, reasons)
        return doc


def _sakura_project(source, first, last, window):
    from .original_sakura import make_prologue
    return make_prologue(source.path, first, last, window)


def _read_sakura(path, first):
    from .original_sakura import read_prologue
    data, identity, rows = read_prologue(path)
    if first is None or first >= FULL_NUMBER_START:
        rows = [r for r in rows if 'function_offset' in r['source']]
    return Source('sakura', path, identity, data, data, rows, _sakura_project)


def _hoshi_project(source, first, last, window):
    from .original_timeline_import import make_project
    if 'function_offset' not in window[-1]['source']:
        return make_project(source.path.parent, source.path, first, last)
    from .original_hoshi import make_indexed_project
    return make_indexed_project(source, first, last, window)


def _read_hoshi(path, first):
    _, path, active, clean, identity = _validated_source(path.parent, path, '')
    if first is not None and first < FULL_NUMBER_START:
        rows = _extract_scene(active, clean, timeline=True, reaction=first >= REACTION_START)
    else:
        from .original_hoshi_catalog import scan_hoshi
        rows = scan_hoshi(active, clean, identity)
        if first is None:
            # The test menu's sample opening and speaker test precede the real story.
            # Filter only the picker, keeping original IDs for saved ranges and export.
            from .original_import import OPENING
            start = next((i for i, row in enumerate(rows)
                          if row['source']['function_offset'] == OPENING), None)
            if start is not None:
                rows = rows[start:]
    return Source('hoshi', path, identity, active, clean, rows, _hoshi_project)


@lru_cache(maxsize=1)
def _index_other(active):
    from .hcb import parse_bytes
    from .original_call_table import OriginalCallTable
    from .native_portrait_acceptance import _function_spans
    from .original_dialogue_index import DialogueConvention, discover_story_functions, scan_dialogue_lines
    doc = parse_bytes(active, encoding='sjis')
    table = OriginalCallTable(doc)
    rule = (DialogueConvention(table.print_target) if table.print_includes_wait
            else DialogueConvention(table.wait_target, register_target=table.print_target))
    functions = _function_spans(doc)
    from .original_portrait_catalog import discover_portraits
    from .native_import_size_discovery import remember_rule_source, NativeSizeDiscoveryError
    from .original_portrait_track import PortraitLayout
    portraits = discover_portraits(functions)
    from .original_stage_ops import discover_stage
    stage = discover_stage(functions, doc)
    from .original_performance import dissolve_targets, screen_fade
    from .original_overlays import discover_overlays
    annotate_overlay = discover_overlays(functions, doc)
    fades = dissolve_targets(functions)
    layout = None
    if portraits.dispatcher is not None:
        try:
            rules = remember_rule_source(doc, functions).rules
        except NativeSizeDiscoveryError:
            pass  # Identity is still useful when a source has no proven stage geometry.
        else:
            if portraits.dispatcher == rules['dispatcher']:
                dispatcher = next(f for f in functions if f.start == portraits.dispatcher)
                layout = PortraitLayout(dispatcher, rules)
    stories = discover_story_functions(functions, rule)
    def annotate(call, writes):
        if writes:
            call['stateWrites'] = list(writes)
            writes.clear()
    if stage[3]:
        from dataclasses import replace
        rule = replace(rule, watched_globals=stage[3].state_globals)
    rows = scan_dialogue_lines(stories, {f.start: f for f in functions}, rule, on_call=annotate)
    if not rows:
        raise ValueError('没有找到能确定原文位置的台词。')
    for row in rows:
        calls = row['functions']['source_ref']['calls']
        for call in calls:
            portraits.annotate(call)
            annotate_overlay(call)
            fade = screen_fade(call, fades)
            if fade:
                call['screenFade'] = list(fade)
        speakers = [c for c in calls if c['target'] in table.speakers]
        if len(speakers) == 1:
            names = table.speakers[speakers[0]['target']].get('name_variants', [])
            if len(names) == 1:
                row['speaker'] = names[0]
        row['textCalls'] = [row['source'][k] for k in ('registration_offset', 'print_call_offset')
                            if k in row['source']]
    return rows, portraits, layout, stage


def _dialogue_project(source, first, last, window):
    from .original_timeline_import import _OriginalTimelineBuilder, _DEFAULT_CAMERA
    builder = _OriginalTimelineBuilder(source.path.parent, str(source.path), first, last, source.game, window)
    try:
        from .original_portrait_track import PortraitTrack
        builder.external_sources[source.game]['name'] = source.path.stem
        track = PortraitTrack(builder, source.portrait_layout, source.portraits)
        from .original_stage_ops import StageTrack
        stage = StageTrack(builder, source.stage_specs, track)
        for row in window:
            n = row['number']
            calls = row['functions']['source_ref']['calls']
            if n < first:
                for call in calls:
                    track.observe(call)
                    stage.apply(call)
                continue
            if n == first:
                setup = stage.opening()
            def line_beat():
                return dict(id=f'b-line-{n}', kind='line', speaker='unknown' if row['speaker'] else 'narration',
                            text=row['text'], check='', actions=[], originalLine=n, originalCalls=[],
                            originalUnmapped=[])
            beat = line_beat()
            stage.pending.clear()
            for call in calls:
                beat['originalCalls'].append(call)
                if call['offset'] in row['textCalls']:
                    continue
                pos = len(beat['actions'])
                handled = track.apply(call, beat)
                stage.pending.extend(beat['actions'][pos:])
                if handled or stage.apply(call, beat):
                    if beat.get('originalPrelude'):
                        beat['id'] = f"b-pre-{n}-{call['offset']}"
                        del beat['speaker'], beat['text']
                        builder.beats.append(beat)
                        beat = line_beat()
                    continue
                beat['originalUnmapped'].append(call['offset'])
                if call.get('presentation') != 'shake':
                    continue
                effect = shake(call['literal_arguments'])
                if effect:
                    beat['actions'].append(dict(id=f"act-{n}-{call['offset']}", target='stage',
                        type='stageFx', p=effect, curve=3, dur=4*effect['cycles']*effect['stepMs'],
                        originalShake=call['offset']))
                    beat['originalUnmapped'].remove(call['offset'])
            if row['speaker']:
                beat['originalSpeakerName'] = row['speaker']
            builder.beats.append(beat)
        if not builder.scene_actors and not builder.external_graphics:
            builder.external_sources.clear()
        doc = builder._project(_DEFAULT_CAMERA, title=source.path.stem)
        next(iter(doc['project']['scenes'].values()))['setup'].update(setup)
        doc['project']['originalHcb'].update(section=window[-1]['section'], partialImport=True)
        return doc
    finally:
        builder.close()


def _read_other(path, first):
    if path.suffix.lower() != '.hcb' or path.name.startswith('.'):
        raise ValueError('不认识这份补丁的编码和原作对应关系，请选择原版 HCB。')
    active = path.read_bytes()
    stat = path.stat()
    rows, portraits, layout, stage = _index_other(active)
    return Source('studio', path, f'fvp-{stat.st_size}-{stat.st_mtime_ns}', active, active,
                  rows, _dialogue_project, portraits, layout, stage)


# File names only route to a reader. Each reader verifies its actual script layout.
READERS = {'sakura.hcb': _read_sakura, 'patch.dat': _read_sakura,
           '.hoshimemo_hd.hcb': _read_hoshi, 'hoshimemo_hd.hcb': _read_hoshi}


def read_source(path, first=None):
    path = Path(path).resolve(strict=True)
    reader = READERS.get(path.name.lower(), _read_other)
    return reader(path, first)

"""Hoshimemo HD runtime conventions for the shared original timeline."""
from .original_motion import MotionProfile
from .original_scene_import import (_POSITION_X, _FORM_SUFFIX, _BUBBLE_SUFFIX,
                                    APPLY_PORTRAIT_TARGET, REGISTER_TEXT)
from .original_stage_ops import cg_frame, cg_view

# The thread moves the body and its adjacent expression plane together.
MOTION = MotionProfile(
    {1: (0x736A4, 200, (75, 0)), 2: (0x737B1, 150, (50, 0, 50, 0)),
     11: (0x7408A, 130, (-60, 0))},
    0x75E23, 19, (-8,), (0, 1), (0x736D3, 0x73711), (0x73740, 0x73763),
    ((0x732AD, 0x736A4, False), (0x72CA8, 0x732AD, True),
     (0x759C1, 0x75E23, False), (0x75E23, 0x75E34, False)), 0x543F0)


def _illustration(mode, variant):
    """0x8E816 binds a body and two alternating planes on thread 8."""
    if mode in (-2, -1, 0) and variant is None:
        return (dict(effect='illustration', op='stop', endScale=100 if mode != -2 else 1000),)
    if mode not in (1, 2, 3) or variant not in range(1, 7):
        return ()
    body = f"sd_e02_{variant}{0 if mode == 1 else 5}"
    layers = [dict(name=body, plane=480 if mode == 1 else 481, alpha=0, additive=False,
                   intro=[['alpha', 0, 250, 0, 255]], loop=[])]
    if mode != 2:
        layers[0]['intro'].append(['scale', 0, 250, 2000, 1000])
    # 0x8EC7C: each 250 ms pair waits only for the second plane.
    for n, peak in enumerate((0, 255)):
        layers.append(dict(name=f"sd_e02_{100 + n * 10}", plane=484+n, alpha=0,
                           additive=False, intro=[], delay=250 if mode == 2 else 0, period=500,
                           loop=[['alpha', 0, 250, None, peak], ['alpha', 250, 250, peak, 255-peak]]))
    return (dict(effect='illustration', op='start', images=[p['name'] for p in layers],
                 layers=layers, stageScale=1280/1920, pivot=[960, 432], introMs=250),)


# 0x4AE87 scales MotionMove script units to the 1920x1080 plane space.
_MX, _MY = 2.4, 1.8
# PrimSetOP (400, 240) is the shared pivot of the scaling planes.
_PIVOT = [960, 432]


def _plane(name, plane, intro):
    return dict(name=name, plane=plane, alpha=0, additive=False, intro=intro, loop=[])


def _shown(layers, intro_ms, **extra):
    return dict(effect='illustration', op='start', images=[p['name'] for p in layers], layers=layers,
                stageScale=1280/1920, introMs=intro_ms, **extra)


def _gone(**extra):
    return dict(effect='illustration', op='stop', **extra)


def _slide_out(plane, ms):
    # MotionMove(prim, nil, nil, nil, 150, ms): the band leaves downward while it fades.
    return dict(exit=[dict(plane=plane, intro=[['y', 0, ms, None, round(150*_MY)]], loop=[])], exitMs=ms)


# 0x9396B arms: image suffix, plane and blocking fade/slide duration.
_CUT_IN = {**{n: (n*10, 300) for n in range(1, 11)}, 20: (200, 400), 30: (300, 300), 40: (400, 600)}


def _cut_in(arm):
    """0x9396B loads one cut-in band; every stop arm waits and then runs 0x682E2."""
    if arm == 11:
        # 481 fades in over the band still on 480, which is hidden after the wait.
        return (_shown([_plane('cut_e12_110', 481, [['alpha', 0, 300, 0, 255]])], 300),), 300, True
    if arm in _CUT_IN:
        suffix, ms = _CUT_IN[arm]
        band = _plane(f'cut_e12_{suffix}', 480, [['alpha', 0, ms, 0, 255], ['y', 0, ms, round(150*_MY), 0]])
        # Reloading plane 480 replaces whatever it showed at once.
        cut = [dict(plane=480, intro=[['alpha', 0, 1, 0, 0]], loop=[])]
        return (_shown([band], ms, outgoing=cut),), ms, True
    if arm == -1:
        return (_gone(**_slide_out(481, 300)),), 300, True
    if arm in (-2, -3):
        ms = 400 if arm == -2 else 600
        return (_gone(),), ms, True
    if arm is not None and arm <= 0:
        return (_gone(**_slide_out(480, 300)),), 300, True
    return (), 0, False


def _slide_in(variant, flag):
    """0x912F9: two layered sets; threads 8/9 of each set never draw."""
    if variant == 1:
        x = round(500*_MX)
        layers = [_plane('sd_e26_10', 480, [['alpha', 0, 250, 0, 255], ['x', 0, 300, x, 0]]),
                  _plane('sd_e26_11', 484, [['alpha', 0, 350, 0, 255], ['x', 0, 300, x, 0]]),
                  _plane('sd_e26_12', 485, [['alpha', 0, 350, 0, 255], ['x', 0, 300, x, 0]])]
        return (_shown(layers, 300),), 300, True
    if variant == 2:
        # 487 stays at alpha 0. The first set is released after the 400 ms wait.
        layers = [_plane('sd_e26_20', 481, [['alpha', 0, 400, 0, 255]]),
                  _plane('sd_e26_21', 486, [['alpha', 0, 500, 0, 255], ['x', 0, 500, round(-30*_MX), 0],
                                            ['y', 0, 500, round(60*_MY), 0]])]
        return (_shown(layers, 400, pivot=_PIVOT),), 400, True
    if variant is None or variant > 0:
        return (), 0, False
    if flag == -1:
        return (_gone(),), 0, False
    return (_gone(),), 250, True


_PAIRS = {1: (10, 15), 2: (20, 25), 3: (30, 35), 4: (40, 45)}


def _zoom_in(show, pair, stop):
    """0x90613: a zooming body plus a sliding detail started by thread 8, without waiting."""
    if show in (1, 2):
        if pair not in _PAIRS:
            return (), 0, False
        body, (name, plane, delay, dx, dy) = (
            (_PAIRS[pair][0], ('sd_e16_11', 484, 100, 64, 64)) if show == 1 else
            (_PAIRS[pair][1], ('sd_e16_16', 485, 150, 60, 90)))
        # Variant B's 486 (sd_e16_17) belongs to dead thread 9 and is never shown.
        layers = [_plane(f'sd_e16_{body}', 480 + show - 1, [['alpha', 0, 300, 0, 255], ['scale', 0, 300, 800, 1000]]),
                  _plane(name, plane, [['alpha', delay, 300, 0, 255], ['x', delay, 300, round(dx*_MX), 0],
                                       ['y', delay, 300, round(dy*_MY), 0]])]
        return (_shown(layers, delay + 300, pivot=_PIVOT),), 0, False
    if show is None or show > 0:
        return (), 0, False
    if stop == -2:
        return (_gone(),), 0, False
    # MotionMoveS2 enlarges the fading planes to 1200; -1/-3 leave without waiting.
    return (_gone(endScale=1200),), 300, stop not in (-1, -3)


# 0x8ECDE image sets (480, 481); any other set number takes the default branch. 482 is always sd_e03_11.
_SD_E03 = {3: (30, 35), 4: (40, 45), 5: (10, 85), 6: (60, 65), 7: (70, 75)}


def _side_in(mode, variant, flag):
    """0x8ECDE: a body slides in from the left; thread 8 (0x8F123) then brings in detail 482."""
    first, second = _SD_E03.get(variant, (10, 15))
    if mode == 1:
        # Fades and moves are started without waiting; 0x8F123 first waits 50 ms.
        layers = [_plane(f'sd_e03_{first}', 480, [['alpha', 0, 300, 0, 255], ['x', 0, 300, round(-300*_MX), 0]]),
                  _plane('sd_e03_11', 482, [['alpha', 50, 100, 0, 255], ['x', 50, 350, round(-20*_MX), 0],
                                           ['y', 50, 350, round(200*_MY), 0]])]
        return (_shown(layers, 400),), 0, False
    if mode == 2:
        # 481 fades in over the set and the script waits; 480 and 482 are then released.
        return (_shown([_plane(f'sd_e03_{second}', 481, [['alpha', 0, 300, 0, 255]])], 300),), 300, True
    if mode == 3:
        # Same slide on 481 without a wait. 480/482 are left as they are; its only use follows a
        # release, so the plane is shown alone.
        return (_shown([_plane(f'sd_e03_{second}', 481, [['alpha', 0, 300, 0, 255],
                                                         ['x', 0, 300, round(-300*_MX), 0]])], 300),), 0, False
    if mode in (0, -2) or mode == -1 and flag != -1:
        # 0 fades 481, -2/-1 fade 482 and 480, over 300 ms. Unless the flag is -1 the script
        # waits and 0x682E2 releases 480..488. (-1 with flag -1 releases without waiting.)
        return (_gone(),), 300, flag != -1
    return (), 0, False


SCREEN_TARGETS = (0x98B95, 0x98FC9, 0x99028, 0x8E816, 0x9396B, 0x912F9, 0x90613, 0x8ECDE)
_SEQUENCES = {0x9396B: (1, _cut_in), 0x912F9: (2, _slide_in), 0x90613: (3, _zoom_in), 0x8ECDE: (3, _side_in)}

# 0x682E2 has no state test: nil means 1, then for each plane of the range it stops
# MotionMove/MoveZ/MoveR/MoveS2 and calls 0x371E8 (GraphLoad nil, PrimGroupOut,
# PrimSetNull). It starts or exits no thread and leaves alpha motions alone.
CLEANUP = 0x682E2
# Planes of the decoded overlays that are not illustration layers: 0x98B95 loads
# 493, 0x99028 494, 0x98FC9 495 (its window switch owns no plane), and the star
# background 0x19E4C -> 0x1AB69 uses 240/241.
_EFFECT_PLANES = {'halo': (493,), 'vignette': (494,), 'screenLight': (495,),
                  'framelessText': (), 'stars': (240, 241)}


def released_planes(call):
    """Planes 0x682E2 empties, or None when the argument is not a literal."""
    args = call.get('literal_arguments')
    if (call.get('dynamicArguments') or not args or len(args) != 1
            or args[0] is not None and type(args[0]) is not int):
        return None
    return range(480, 493) if args[0] == 0 else range(480, 489)


def release_planes(fx, planes):
    """One stage effect after 0x682E2 empties ``planes``: None when nothing of it stays,
    the same dict when nothing is hit, else a copy with the hit layers removed.

    Shared by playback (state at that moment) and the opening inheritance. Layers
    without a plane number and effects whose planes are unknown stay untouched.
    Timing fields stay; the scale basis stays the first image of the original set.
    """
    if fx.get('effect') != 'illustration':
        own = _EFFECT_PLANES.get(fx.get('effect'))
        return None if own and all(p in planes for p in own) else fx
    hit = lambda motion: type(motion.get('plane')) is int and motion['plane'] in planes
    layers = fx.get('layers') or []
    keep = [layer for layer in layers if not hit(layer)]
    previous = fx.get('previous')
    rest = previous and release_planes(previous, planes)
    if len(keep) == len(layers) and rest is previous:
        return fx
    if not keep and not rest:
        return None
    out = dict(fx, layers=keep, images=[layer['name'] for layer in keep])
    if fx.get('images'):
        out['scaleBasis'] = fx.get('scaleBasis', fx['images'][0])
    for key in ('outgoing', 'exit'):
        if key in fx:
            out[key] = [m for m in fx[key] if not hit(m)]
    if rest:
        out['previous'] = rest
    else:
        out.pop('previous', None)
        out.pop('outgoing', None)
    return out


def _sequence(call):
    args = call.get('literal_arguments')
    spec = _SEQUENCES.get(call['target'])
    if (not spec or not args or len(args) != spec[0] or call.get('dynamicArguments')
            or any(v is not None and type(v) != int for v in args)):
        return (), 0, False
    return spec[1](*args)


def screen_timing(call):
    """Action duration and whether the original script waits for it."""
    if call['target'] == 0x8E816:
        args = call.get('literal_arguments') or ()
        return (250, True) if args and args[0] in (-1, 0, 2) else (0, False)
    _, ms, blocking = _sequence(call)
    return ms, blocking


def screen_effects(call):
    """Decode persistent planes independently of background and camera cuts."""
    target = call['target']
    args = call.get('literal_arguments')
    if not args or call.get('dynamicArguments') or any(v is not None and type(v) != int for v in args):
        return ()
    if target in _SEQUENCES:
        return _sequence(call)[0]
    if target == 0x8E816 and len(args) == 2:
        return _illustration(*args)
    if args[0] not in (0, 1):
        return ()

    def switch(effect, image=None, **params):
        if not args[0]:
            return dict(effect=effect, op='stop')
        return dict(effect=effect, op='start', images=[image] if image else [],
                    persistent=True, **params)

    if target == 0x98FC9 and len(args) == 2 and args[1] in (None, -1):
        # g110 affects the message window even when -1 leaves plane 495 alone.
        window = switch('framelessText')
        return (window,) if args[1] == -1 else (switch('screenLight', 'EF_e17_1', alpha=255), window)
    if target == 0x99028 and len(args) == 1:
        return (switch('vignette', 'EF_e18_1'),)
    if target == 0x98B95 and len(args) == 3 and args[1] in (None, 0, 1) and args[2] in (None, 1, 2):
        # Thread 12 (0x98C73) alternates 1000 and 1100 over two seconds each.
        # Variant C starts a non-blocking alpha motion on plane 493.
        name = {None: 'EF_e08', 1: 'EF_e08_B', 2: 'EF_e08_C'}[args[2]]
        return (switch('halo', name, alpha=150 if args[2] == 2 else 255, fadeMs=500 if args[2] == 2 else 0,
                       additive=True, pulse=args[1] != 0, halfMs=2000, zoom=1100),)
    return ()


def movement_scale(state):
    # 0x4AE87 applies the two axis factors before projection to a 1280x720 stage.
    scale = 600 if state['form'] == 0 else 1000
    factor = scale / (state['depth'] + 200) * (1280 / 1920)
    return 2.4*factor, 1.8*factor


def _show(call, old, bubble):
    args = call['literal_arguments']
    base = call.get('bodyBase')
    if (not base or len(args) != 9 or any(x is not None and type(x) != int for x in args)
            or args[6] not in (None, 0) or args[7] not in (None, 0, 1, 2, 3, 4) or args[8] is not None):
        return None
    prev = old['source_ref'] if old else {}
    form = prev.get('form') if args[0] is None else args[0]
    pos = prev.get('position_code') if args[1] is None else args[1]
    if form not in _FORM_SUFFIX or pos not in _POSITION_X or bubble not in _BUBBLE_SUFFIX:
        return None
    base += _BUBBLE_SUFFIX[bubble]
    name = base + ('' if bubble else _FORM_SUFFIX[form])
    if old and old['resource_id'] == name:
        xy, depth = prev['native_xy'], prev['reference_z']
        # Expression-only updates reuse the plane and its sibling position.
        layer, bound = prev['portrait_layer'], prev['group_order']
    else:
        # 0x5FF1F..0x603F9: omitting both fields inherits the previous layer.
        # Supplying the form resets it to 2 unless the layer is explicit.
        layer = args[7]
        if layer is None:
            layer = prev.get('portrait_layer', 2) if args[0] is None else 2
        bound = call['offset']
        xy = [prev['native_xy'][0] if old and args[4] is None else _POSITION_X[pos] + (args[4] or 0),
              prev['native_xy'][1] if old and args[5] is None else (260 if form == 0 else 340) + (args[5] or 0)]
        depth = prev.get('reference_z', 1200) if args[3] is None else args[3]
    # 0x3725D attaches 27..23 behind 10..6. PrimSetZ controls projection.
    group = (6 if form == 0 else 23) + layer
    ref = dict(callsite=call['offset'], native_identity=call['native_identity'], form=form,
               portrait_group=group, portrait_layer=layer, group_order=bound,
               native_xy=xy, position_code=pos, reference_z=depth,
               resource_components=dict(base_resource=base, bubble_mode=bubble))
    return dict(resource_id=name, source_ref=ref)


def _prepare(window, first):
    """Reduce the prefix without loading any of its off-stage images."""
    visible, bg, camera = {}, None, None
    cg, cg_xyz, cg_meta = None, (0, 0, 2000), None
    prepared = []
    for row in window:
        selected = row['number'] >= first
        events, pending = [], []
        bubble = 0
        for call in row['functions']['source_ref']['calls']:
            target, args = call['target'], call['literal_arguments']
            kind = call.get('event_kind')
            if kind == 'background':
                bg = call.get('background_selected')
                camera = call.get('background_camera')
                plane = call.get('background_plane')
                cg, cg_xyz, cg_meta = None, (0, 0, 2000), None
                visible.clear()
            elif target in (0xD10C, 0xD150, 0xD194, 0x57C5A) or kind == 'eyecatch':
                visible.clear()
                bg = camera = None
                cg, cg_xyz, cg_meta = None, (0, 0, 2000), None
            elif kind == 'cg_load' and not call.get('dynamicArguments'):
                prev_v = cg_xyz if cg else (0, 0, 2000)
                fr, _ = cg_frame(args, prev_v, motion=False)
                cg = call.get('cg_resource')
                cg_xyz = fr or (0, 0, 2000)
                cg_meta = call
                bg = None
                visible.clear()
            elif kind == 'cg_motion' and cg and not call.get('dynamicArguments'):
                fr, _ = cg_frame(args, cg_xyz, motion=True)
                if fr is not None:
                    cg_xyz = fr
                    cg_meta = call
            elif kind in ('v3d_set', 'v3d_move') and call.get('static_endpoint'):
                camera = call['static_endpoint']
            elif kind == 'portrait_bubble':
                bubble = call.get('bubble_mode')
            elif kind == 'portrait_show':
                who = call['native_identity'][0]
                actor = _show(call, visible.get(who), bubble)
                bubble = 0
                if not actor:
                    visible.pop(who, None)
                    continue
                visible[who] = actor
                if selected:
                    pending.append(dict(kind='show', source_ref=actor['source_ref'],
                                        static_endpoint={'entry_mode': args[2]}))
            elif kind == 'portrait_hide':
                visible.pop(call.get('native_actor'), None)
                if selected:
                    pending.append(dict(kind='hide', cause='source-hide-registration', mode=call.get('mode'),
                                        source_ref=dict(callsite=call['offset'])))
            elif (target == 0x66A44 and len(args) == 9 and args[0] in visible and not call.get('dynamicArguments')
                  and all(v is None or type(v) == int for v in args) and args[4] is None):
                # Mirror the builder: XY relative, Z absolute plane depth.
                ref = visible[args[0]]['source_ref']
                z = ref['reference_z'] if args[3] is None else args[3] + (400 if ref['form'] == 0 else 0)
                ref = dict(ref, native_xy=[ref['native_xy'][0]+(args[1] or 0), ref['native_xy'][1]+(args[2] or 0)],
                           reference_z=z)
                visible[args[0]] = dict(visible[args[0]], source_ref=ref)
            if pending and (target in (APPLY_PORTRAIT_TARGET, REGISTER_TEXT) or kind in ('speaker', 'portrait_apply')):
                for event in pending:
                    event['commit_callsite'] = call['offset']
                events.extend(pending)
                pending.clear()
        if selected:
            prepared.append(dict(row, actor_events=events))
        elif row['number'] == first-1:
            cg_info = None
            if cg:
                xy_m = tuple(cg_meta.get('cg_xy_mult', (1.0, 1.0))) if cg_meta else (1.0, 1.0)
                view = cg_view(
                    cg_xyz,
                    rs_scale=int(cg_meta.get('cg_rs_scale', 1000)) if cg_meta else 1000,
                    stage_scale=float(cg_meta.get('cg_stage_scale', 1.0)) if cg_meta else 1.0,
                    xy_mult=xy_m,
                    arg0_mult=float(cg_meta.get('cg_arg0_mult', 1.0)) if cg_meta else 1.0,
                    motion=bool(cg_meta and cg_meta.get('event_kind') == 'cg_motion'),
                )
                cg_info = dict(resource_id=cg, frame=list(cg_xyz), view=view)
            prepared.append(dict(row, actors=list(visible.values()), visible_state=dict(camera=camera),
                                 background=dict(resource_id=bg, plane=plane) if bg else None, cg=cg_info))
        else:
            prepared.append(row)
    return prepared


def make_indexed_project(source, first, last, window):
    from .original_timeline_import import _OriginalTimelineBuilder
    builder = _OriginalTimelineBuilder(source.path.parent, str(source.path), first, last, source.game,
                                       _prepare(window, first))
    try:
        doc = builder.build()
        doc['project']['originalHcb']['section'] = window[-1]['section']
        # Source.project removes this before the document leaves the importer.
        doc['_gapReasons'] = dict(builder.gap_reasons)
        return doc
    finally:
        builder.close()

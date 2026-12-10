"""Translate paired HCB body/face calls into the existing Studio actor tracks."""
from .native_import_size_discovery import _comparison, _literal_assignment


def replace_frames(active, catalog, edits):
    from .original_portrait_actions import _call
    options = {}
    for target, identity in catalog.wrappers.items():
        options.setdefault(tuple(identity), []).append(target)
    result = bytearray(active)
    for site, (call, frame) in edits.items():
        original = call['target']
        if original not in catalog.wrappers:
            raise ValueError('这种直接表情调用还不能改写，请保留原作表情。')
        identity = catalog.wrappers[original]
        targets = options.get((*identity[:3], frame), ())
        if (len(targets) != 1 or result[site:site+5] != _call(original)
                or active[original+1] != active[targets[0]+1]):
            raise ValueError('无法唯一确认相同角色、姿势和服装下的目标表情。')
        result[site:site+5] = _call(targets[0])
    return bytes(result)


class PortraitLayout:
    def __init__(self, dispatcher, rules):
        self.count = dispatcher.args - 4
        form_slot = -self.count - 1
        self.suffix = {r['form']: r['suffix'] for r in rules['source_suffix_forms']
                       if r['form_slot'] == form_slot}
        # Read the left/centre/right branches, including their per-form overrides.
        self.x = {}
        ins = dispatcher.instructions
        for i, item in enumerate(ins):
            if item.mnemonic != 'push_stack' or item.operands['value'] != form_slot + 1:
                continue
            branch = _comparison(ins, i)
            if not branch:
                continue
            _, position, cursor, stop = branch
            options = {}
            while cursor < stop:
                inner = _comparison(ins, cursor)
                if not inner or inner[0] != form_slot or inner[3] > stop:
                    break
                value = _literal_assignment(ins, inner[2], inner[3])
                if not value:
                    break
                options[inner[1]] = value
                cursor = inner[3]
            default = _literal_assignment(ins, cursor, stop)
            if default and all(v[0] == default[0] for v in options.values()):
                for form in self.suffix:
                    self.x[form, position] = options.get(form, default)[1]


class PortraitTrack:
    def __init__(self, builder, layout, catalog):
        self.catalog = catalog
        self.builder = builder
        self.layout = layout
        self.previous = {}
        self.on_stage = {}

    def observe(self, call):
        if call.get('event_kind') == 'portrait_hide':
            self.previous.pop(call.get('native_actor'), None)
            return None
        kind = call.get('event_kind')
        if not self.layout:
            return None
        if kind in ('portrait_expression', 'portrait_outfit'):
            who = call.get('native_actor')
            prev = self.previous.get(who)
            if not prev or call.get('dynamicArguments'):
                return None
            state = dict(prev)
            if kind == 'portrait_outfit':
                base = self.catalog.resolve_body_base(who, state['pose'], call['native_outfit'])
                if not base:
                    self.previous.pop(who, None)
                    return None
                state['body'] = base + self.layout.suffix[state['form']]
            elif 'expressionFrame' not in call:
                return None
            state['frame'] = call.get('expressionFrame', prev['frame'])
            self.previous[who] = state
            return state
        if kind != 'portrait_show':
            return None
        args = self._args(call)
        who, pose, _, frame = call['native_identity']
        if len(args) != self.layout.count or len(args) < 6 or args[0] == -10:
            return None
        if (call.get('dynamicArguments') or not call.get('bodyBase')
                or any(v is not None and type(v) is not int for v in (args[0], args[1], args[4], args[5]))):
            self.previous.pop(who, None)
            return None
        old = self.previous.get(who)
        def inherit(index, key, default=None):
            return args[index] if args[index] is not None else old[key] if old else default
        form, pos = inherit(0, 'form'), inherit(1, 'pos')
        if form not in self.layout.suffix or pos is None:
            self.previous.pop(who, None)
            return None
        name = call['bodyBase'] + self.layout.suffix[form]
        state = dict(form=form, pos=pos, body=name, frame=frame, who=who, pose=pose,
                     dx=inherit(4, 'dx', 0), dy=inherit(5, 'dy', 0))
        self.previous[who] = state
        return state

    def _args(self, call):
        if call['event_kind'] != 'portrait_show':
            return [None] * self.layout.count
        args = call['literal_arguments']
        if call['target'] == self.catalog.dispatcher and self.catalog._identity_arg_indices == (0, 1, 2, 3):
            return args[4:]
        return args

    def register(self, state):
        who = state['who']
        reg = self.builder._register_portrait(who, state['body'])
        if not reg or not 0 <= state['frame'] < reg[2]['image']['expression_count']:
            return None
        char, body, meta = reg
        self.builder._cast_by_id[char]['name'] = state['body'].split('_')[1]
        x = self.layout.x.get((state['form'], state['pos']))
        v = meta['values']
        scale = v['height'] / meta['image']['height']
        place = dict(x=round(v['stage_x'] + ((x or 0) + state['dx']) * scale),
                     bottomY=round(v['bottom_y'] + state['dy'] * scale),
                     height=v['height'], depth=v['depth'])
        return char, body, place, x is not None

    def apply(self, call, beat):
        if call.get('event_kind') not in ('portrait_show', 'portrait_hide', 'portrait_outfit', 'portrait_expression'):
            return False
        def add(kind, params, ms):
            beat['actions'].append(dict(id=f"act-{beat['originalLine']}-{call['offset']}-{kind}",
                type=kind, target=key, p=params, curve=3, dur=ms, originalPortrait=call['offset']))
        who = (call.get('native_identity') or [call.get('native_actor')])[0]
        old = self.previous.get(who)
        state = self.observe(call)
        if call.get('event_kind') == 'portrait_hide':
            if who not in self.on_stage:
                return False
            key = self.on_stage.pop(who)[0]
            add('exit', {'preset': 'fade'}, 325)
            return True
        if not state:
            return False
        reg = self.register(state)
        if not reg:
            self.previous.pop(who, None)
            return False
        char, body, place, located = reg
        args = self._args(call)
        inherited = None
        entering = who not in self.on_stage
        if entering:
            # Only materialize a prefix actor when a selected call refers to it.
            inherited = self.register(old) if old and args[0] is None else None
            first_body, first_frame, first_place = ((inherited[1], old['frame'], inherited[2])
                                     if inherited else (body, state['frame'], place))
            actors = self.builder.scene_actors
            if who in actors:
                outgoing = actors.pop(who)
                actors[outgoing['key']] = outgoing
            actor = self.builder._ensure_scene_actor(who, char_id=char, body_id=first_body,
                        expr=first_frame, placement=first_place, at_start=bool(inherited))
            key = actor['key']
            if key in actors:
                key = actor['key'] = f"{key}-{len(actors)}"
            if not inherited:
                add('enter', {'preset': 'fade'}, 325)
            self.on_stage[who] = key, first_body, first_place
        key, prev_body, prev_place = self.on_stage[who]
        if body != prev_body:
            add('swap', dict(body=body, policy='keep' if old and old['form'] == state['form']
                             else 'source', expr=state['frame']), 325)
        elif old and (not entering or inherited) and old['frame'] != state['frame']:
            add('expr', dict(expr=state['frame']), 150)
        if place['x'] != prev_place['x'] or place['bottomY'] != prev_place['bottomY']:
            add('move', dict(x=place['x'], y=place['bottomY']), 325)
        self.on_stage[who] = key, body, place
        # The body may be known while depth, transitions or extra planes aren't.
        return located and all(v is None for i, v in enumerate(args) if i not in (0, 1, 4, 5))

"""Rebuild a selected cast from the source's own portrait directory."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

from .original_dialogue_index import FULL_NUMBER_START
from .original_performance import section_rows
from .original_source import read_source


def supported(project):
    origin = project.get('originalHcb') or {}
    return (origin.get('sourceId') in ('sakura', 'studio')
            and origin.get('first', 0) >= FULL_NUMBER_START
            and any(s.get('actors') for s in project['scenes'].values()))


def _source(project):
    if not supported(project):
        raise ValueError('这段原作尚无可核对的立绘目录。')
    origin = project['originalHcb']
    path = Path(origin['path'])
    if origin.get('translation') == 'patch.dat':
        path = path.with_name('patch.dat')
    source = read_source(path, origin['first'])
    if source.identity != origin['identity'] or source.game != origin['sourceId']:
        raise ValueError('原作脚本已变化，请重新导入选段。')
    return source


def _key(frame):
    return '/'.join(map(str, frame))


def suggest(options, old, new, pose=None, outfit=None):
    actor = next((a for a in options['actors'] if a['id'] == old), None)
    choice = next((a for a in options['choices'] if a['id'] == new), None)
    if not actor or not choice:
        raise ValueError('请先选择原立绘和替换角色。')
    bodies = [b for b in choice['bodies'] if (pose is None or pose == b['pose'])
              and (outfit is None or outfit == b['outfit'])]
    if not bodies:
        raise ValueError('目标角色没有这套姿势和服装。')
    frames = {}
    for p, o, f in actor['used']:
        body = min(bodies, key=lambda b: (p != b['pose'], o != b['outfit'], f not in b['frames']))
        frame = min(body['frames'], key=lambda v: abs(v - f))
        frames[_key((p, o, f))] = [body['pose'], body['outfit'], frame]
    return dict(actor=new, frames=frames)


def _calls(row):
    return row['functions']['source_ref']['calls']


class Selection:
    def __init__(self, source, origin):
        self.source = source
        self.first, self.last = origin['first'], origin['last']
        self.rows = section_rows(source.rows, self.first, self.last)
        prefix = self.rows[:-(self.last - self.first + 1)]
        self.opening = {}
        if source.game == 'sakura':
            from .original_sakura_catalog import load_catalog
            from .original_sakura_full import _simulate_prefix
            self.catalog = load_catalog(source.active)
            self.wrappers = self.catalog.portrait_wrappers
            for role, slot in _simulate_prefix(self.catalog, prefix).actors.items():
                self.opening[role] = (slot.pose, slot.outfit, slot.frame)
        elif source.game == 'studio' and source.portrait_layout:
            self.catalog = source.portraits
            self.wrappers = self.catalog.wrappers
        else:
            raise ValueError('原作缺少可验证的立绘位置和调用信息。')
        self.used = defaultdict(set)
        for role, frame in self.opening.items():
            self.used[role].add(frame)
        self.shows = {}
        for row in self.rows[len(prefix):]:
            for call in _calls(row):
                ident = self.wrappers.get(call['target'])
                if ident and call['literal_arguments'][:1] != [-10]:
                    self.used[ident[0]].add(ident[1:])
                    self.shows[call['offset']] = ident

    def choices(self):
        bodies = defaultdict(list)
        for role, pose, outfit, expr in self.wrappers.values():
            bodies[role, pose, outfit].append(expr)
        names = {}
        choices = defaultdict(list)
        for (role, pose, outfit), frames in sorted(bodies.items()):
            if self.source.game == 'sakura':
                rules = self.catalog.portrait_rules
                name = rules.resolve_name(role, pose, outfit, 0)
            else:
                name = self.catalog.resolve_body_base(role, pose, outfit)
            if not name:
                continue
            label = name.removeprefix('CHR_')
            names[role] = label.split('_')[0]
            choices[role].append(dict(pose=pose, outfit=outfit, label=label, frames=sorted(set(frames))))
        return dict(actors=[dict(id=k, name=names.get(k, f'角色 {k}'), used=[list(f) for f in sorted(v)])
                            for k, v in sorted(self.used.items())],
                    choices=[dict(id=k, name=names[k], bodies=v) for k, v in choices.items()])

    def bind(self, plan):
        if not isinstance(plan, dict) or not set(plan) <= {str(k) for k in self.used}:
            raise ValueError('角色对应表与当前选段不匹配。')
        available = set(self.wrappers.values())
        mapped, identities = {}, {}
        for key, item in plan.items():
            role = int(key)
            if (not isinstance(item, dict) or type(item.get('actor')) is not int
                    or not isinstance(item.get('frames'), dict)
                    or set(item['frames']) != {_key(f) for f in self.used[role]}):
                raise ValueError(f'请补全角色 {role} 的姿势和表情对应。')
            mapped[role] = item['actor']
            for f in self.used[role]:
                value = item['frames'][_key(f)]
                if (not isinstance(value, list) or len(value) != 3 or any(type(v) is not int for v in value)
                        or (item['actor'], *value) not in available):
                    raise ValueError(f'角色 {role} 的 {_key(f)} 没有对应的原生表情。')
                identities[(role, *f)] = (item['actor'], *value)
        if len({mapped.get(k, k) for k in self.used}) != len(self.used):
            raise ValueError('多个角色占用同一个原作立绘位置，请分别选择角色。')
        self.actor_map = mapped
        self.entry = {k: identities[(k, *f)] for k, f in self.opening.items() if k in mapped}
        self.targets = {site: identities[v] for site, v in self.shows.items() if v in identities}

    def rebuild(self, base, plan):
        self.bind(plan)
        if not plan:
            return base
        if self.source.game == 'sakura':
            from .original_sakura import _translations
            from .original_sakura_full import _SakuraFullBuilder
            path = self.source.path
            table = _translations(path.read_bytes()) if path.name.lower() == 'patch.dat' else None
            builder = _SakuraFullBuilder(path.parent, base['originalHcb']['path'], self.first,
                                         self.last, self.rows, self.catalog, table)
            try:
                raw = builder.make(self.rows[-1]['section'], table is not None,
                                   entry=self.entry, targets=self.targets)['project']
            finally:
                builder.close()
        else:
            raw = self._portable_project()
        scene = next(iter(raw['scenes'].values()))
        prior = base['scenes'][scene['id']]
        if ({a['key'] for a in scene['actors']} != {a['key'] for a in prior['actors']}
                or [b['id'] for b in scene['beats']] != [b['id'] for b in prior['beats']]):
            raise ValueError('替换后有立绘或节拍缺失，请检查所选服装、尺寸和表情。')
        result = deepcopy(base)
        result['originalRecast'] = deepcopy(plan)
        result['cast'] = raw['cast']
        current = result['scenes'][scene['id']]
        current['actors'] = scene['actors']
        current['setup'] = scene['setup']
        for before, after in zip(current['beats'], scene['beats']):
            if set(after.get('originalUnmapped', ())) - set(before.get('originalUnmapped', ())):
                raise ValueError(f"第 {before['originalLine']} 句缺少对应立绘或无法还原演出。")
            before['actions'] = after['actions']
        return result

    def _portable_project(self):
        # A discovered dispatcher can be used without a game-specific entry script
        # when every affected lifetime is fully contained in the selection.
        addresses = defaultdict(list)
        for target, identity in self.wrappers.items():
            addresses[identity].append(target)
        roles = set(self.actor_map) | set(self.actor_map.values())
        active = set()
        self.hides = []
        self.replacements = {}
        rows = deepcopy(self.rows)
        for row in rows:
            for c in _calls(row):
                site = c['offset']
                kind = c.get('event_kind')
                role = (c.get('native_identity') or [c.get('native_actor')])[0]
                if row['number'] < self.first:
                    if kind == 'portrait_show':
                        active.add(role)
                    elif kind == 'portrait_hide':
                        if c.get('hideAll'):
                            active.clear()
                        else:
                            active.discard(role)
                    continue
                if active.intersection(roles) and row['number'] == self.first and not self.replacements:
                    raise ValueError('请把选段向前扩展到角色首次登场。')
                if role not in roles:
                    continue
                if site in self.targets:
                    ident = self.targets[site]
                    matches = [t for t in addresses[ident] if self.source.active[t+1] == self.source.active[c['target']+1]]
                    if len(matches) != 1 or c.get('dynamicArguments'):
                        raise ValueError('原作的目标姿势调用不唯一或依赖动态参数。')
                    self.replacements[site] = (c['target'], matches[0])
                    c.update(target=matches[0], native_identity=list(ident),
                             bodyBase=self.catalog.resolve_body_base(*ident[:3]))
                    active.add(role)
                elif kind == 'portrait_hide' and role in active:
                    active.remove(role)
                    spec = self.catalog.hide_targets[c['target']]
                    if self.actor_map[role] != role:
                        if spec.actor_arg_index is None:
                            raise ValueError('该版本的退场角色固定，不能直接换人。')
                        self.hides.append((c, {spec.actor_arg_index: self.actor_map[role]}))
                        c['native_actor'] = self.actor_map[role]
                else:
                    raise ValueError('该段含未能独立重定向的角色调用。')
        if active.intersection(roles):
            raise ValueError('请把选段扩展到角色退场，以免影响后续剧情。')
        raw = self.source.build(self.source, self.first, self.last, rows)['project']
        scene = next(iter(raw['scenes'].values()))
        reverse = {f'a{v}': f'a{k}' for k, v in self.actor_map.items()}
        for actor in scene['actors']:
            head, sep, tail = actor['key'].partition('-')
            actor['key'] = reverse.get(head, head) + sep + tail
        for beat in scene['beats']:
            for action in beat['actions']:
                head, sep, tail = action['target'].partition('-')
                action['target'] = reverse.get(head, head) + sep + tail
        return raw

    def write(self, payload):
        if self.source.game == 'sakura':
            from .original_recast_native import apply_recast
            return apply_recast(payload, self.catalog, self.source.rows, self.first, self.last,
                                self.targets, self.actor_map, entry=self.entry)
        from .original_portrait_actions import _call
        from .original_timeline_export import _replace_arguments
        result = bytearray(payload)
        for site, (original, target) in self.replacements.items():
            if result[site:site+5] != _call(original):
                raise ValueError('原作立绘调用已发生变化。')
            result[site:site+5] = _call(target)
        return _replace_arguments(bytes(result), self.hides)


def options(project):
    return Selection(_source(project), project['originalHcb']).choices()


def _merge_actions(current, before, after):
    # Keep independent timing, motion, audio and text edits across a second recast.
    if current == before:
        return after
    if before == after:
        return current
    previous = {a['id']: a for a in before}
    updated = {a['id']: a for a in after}
    if previous.keys() != updated.keys():
        raise ValueError('换人会改变已编辑拍的动作数量，请先撤销该拍的修改。')
    result = []
    for a in current:
        key = a['id']
        if key not in previous or previous[key] == updated[key]:
            result.append(a)
        elif a == previous[key]:
            result.append(updated[key])
        else:
            raise ValueError('换人和时间线修改涉及同一表情，请先撤销该处修改。')
    return result


def apply_plan(project, plan):
    source = _source(project)
    origin = project['originalHcb']
    base = source.project(origin['first'], origin['last'])['project']
    if base['originalHcb'] != origin:
        raise ValueError('原作演出记录已变化，请重新导入。')
    selection = Selection(source, origin)
    old = selection.rebuild(base, project.get('originalRecast', {}))
    new = selection.rebuild(base, plan)
    result = deepcopy(project)
    if plan:
        result['originalRecast'] = deepcopy(plan)
    else:
        result.pop('originalRecast', None)
    prior = {c['id']: c for c in old['cast']}
    extra = [c for c in result['cast'] if c['id'] not in prior]
    if (any(c != prior[c['id']] for c in result['cast'] if c['id'] in prior)
            or {c['id'] for c in extra}.intersection(c['id'] for c in new['cast'])):
        raise ValueError('原作角色素材已编辑，请先保存副本并还原冲突的素材。')
    result['cast'] = new['cast'] + extra
    for sid, before in old['scenes'].items():
        current, after = result['scenes'][sid], new['scenes'][sid]
        if current['actors'] != before['actors'] or current['setup'] != before['setup']:
            raise ValueError('开场角色或舞台已有改动，请先还原冲突的设置。')
        from .original_cut_timeline import assemble
        cut = any('originalJoin' in b for b in current['beats']) or len(current['beats']) != len(before['beats'])
        if cut and assemble(current, before)[0] != current['beats']:
            raise ValueError('自动衔接拍已被更改，请先撤销该修改。')
        current.update(actors=after['actors'], setup=after['setup'])
        pairs = {a['id']: (a, b) for a, b in zip(before['beats'], after['beats'])}
        for beat in current['beats']:
            if beat['id'] in pairs:
                previous, updated = pairs[beat['id']]
                beat['actions'] = _merge_actions(beat['actions'], previous['actions'], updated['actions'])
        if cut:
            current['beats'] = assemble(current, after)[0]
    return result

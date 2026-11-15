"""Portable authoring contract for one target-bound native particle preset."""
from copy import deepcopy

KIND = 'GuiParticle'
SCHEMA = 'fvp-gui-particle/1'


def event_values(fields):
    if not isinstance(fields, dict) or set(fields) != {'op', 'preset', 'target_id'}:
        raise ValueError('粒子参数不完整。')
    target_id, op, preset = fields['target_id'], fields['op'], fields['preset']
    if not isinstance(target_id, str) or not target_id or len(target_id) > 128:
        raise ValueError('请先选择输出游戏并读取它的粒子预设。')
    if op not in {'start', 'stop'} or (op == 'start' and (type(preset) is not int or not -(2**31) <= preset < 2**31)) or (op == 'stop' and preset is not None):
        raise ValueError('开启粒子须选择预设，关闭粒子不带预设。')
    return deepcopy(fields)

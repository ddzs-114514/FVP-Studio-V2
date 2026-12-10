# -*- coding: utf-8 -*-
"""FVP Studio 桌面候选版 · 工程数据（载入检查与查看；编辑见 desktop_edit）

工程格式 fvp-story-studio-project/1 与载入检查移植自现行 Studio
（references_current_studio.html：PROJECT_SCHEMA / parseProjectText / checkProjectDoc），
节拍路线与时长按同一文件的 routeOf / computeTiming，舞台状态按 applyBeat / applyAction 在节拍结束时的结果推算。

本模块不依赖 Qt。工程文件只用 'rb' 读取，从不写回；检查不通过时不产生工程对象，调用方保留原来的工程。
"""
from __future__ import annotations

import copy
import hashlib
import json
from json.encoder import encode_basestring as _encode_basestring
import math
import os
import re
import struct
from collections import Counter
from decimal import Decimal

# ---------------------------------------------------------------- 常量（与现行 Studio 相同）
PROJECT_SCHEMA = 'fvp-story-studio-project/1'
NATIVE_SIZE_CONTRACT = 'fvp-native-import-size/1'
FILE_MAX_BYTES = 16 * 1024 * 1024
FILE_MAX_STR = 20000
FILE_MAX_ISSUES = 80
STAGE_W, STAGE_H = 1280, 720
PORTRAIT_RATIO = 100 / 220
NEST_MAX = 8
NEST_WALK = 32
CHOICE_MENU_MS = 1000

ID_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')
SCENE_ID_RE = re.compile(r'story-scene-(\d{4,9})')
COLOR_RE = re.compile(r'#[0-9a-fA-F]{3,8}')
INTRO_COLOR_RE = re.compile(r'#[0-9a-fA-F]{6}')
RT_SOURCE_RE = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
SHA256_RE = re.compile(r'[0-9a-fA-F]{64}')
NS_SHA_RE = re.compile(r'[0-9a-f]{64}')
VAR_ID_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
MOVIE_ID_RE = re.compile(r'[0-9a-f]{64}')
_DATA_URL_RE = re.compile(r'\s*data:', re.I)
_CTRL = re.compile(r'[\x00-\x1f\x7f]')

SPEAKER_FIXED = ('narration', 'you', 'unknown')
ACTOR_TYPES = ('enter', 'exit', 'move', 'fade', 'scale', 'depth', 'tilt', 'expr', 'swap', 'sway', 'nod')
# 点头（type＝nod，第十阶段）：p＝{ amp, unit?, timing? }，dur＝两程总时长（200～6000 偶数），curve 2 / 3。
# unit＝script：amp 是输出目标 MotionMove 包装的脚本坐标单位（整数）；pixels 或不写（旧写法）＝1280×720 编辑像素。
# timing＝original：dur 固定 450（标称），游戏开始时查询一次 V3DMotionTest，每程 225 或 250 ms；fixed 或不写＝dur 就是固定总时长。
NOD_P_KEYS, NOD_UNITS, NOD_TIMINGS = ('amp', 'unit', 'timing'), ('script', 'pixels'), ('original', 'fixed')
NOD_AMP, NOD_DUR, NOD_ORIG_DUR = (1, 120), (200, 6000), 450
SWAY_P_KEYS = ('axis', 'dir', 'amp', 'periodMs', 'stopBeat')
SWAY_PERIOD = (400, 6000)
SWAY_AX = {'r': {'dirs': ('right', 'left'), 'amp': (1, 15), 'unit': '°'},
           'y': {'dirs': ('up', 'down'), 'amp': (1, 120), 'unit': ' 像素'}}
EXIT_FIELDS = {'next': ('type',), 'end': ('type',), 'jump': ('type', 'target'),
               'choice': ('type', 'prompt', 'options'), 'condition': ('type', 'test', 'then', 'else')}
TX_TYPES = ('cut', 'black', 'white', 'dissolve', 'mask')
TX_MIN, TX_MAX = 100, 3000
TX_DEF = {'type': 'black', 'duration_ms': 800}
TX_LABEL = {'cut': '直切', 'black': '黑场', 'white': '白场', 'dissolve': '画面溶解', 'mask': '原作遮罩'}
TX_SHORT = {'cut': '切', 'black': '黑', 'white': '白', 'dissolve': '溶', 'mask': '罩'}
VAR_LIMIT, VAR_INT_MIN, VAR_INT_MAX = 64, -1000000, 1000000
VAR_TYPE = {'bool': '开关', 'int': '整数'}
FX_OP = {'set': '设为', 'add': '增减'}
CMP_OP = {'eq': '等于', 'ne': '不等于', 'gt': '大于', 'ge': '大于等于', 'lt': '小于', 'le': '小于等于'}

GAMES = {'hoshi': {'name': '星空的记忆HD', 'short': '星空HD'},
         'sakura': {'name': 'Sakura（外部 FVP 作品）', 'short': 'Sakura'},
         'snow': {'name': 'Snow（外部 FVP 作品）', 'short': 'Snow'},
         'studio': {'name': 'Studio 自制素材', 'short': '自制'}}
EVIDENCE = {'form': '来源景别已核对', 'reference': '来源参考构图', 'studio': 'Studio 推算',
            'none': '无来源信息', 'native': '原生尺寸 · 后端证据', 'author': '作者设定'}
TYPE_LABEL = {'enter': '入场', 'exit': '退场', 'move': '移动', 'fade': '透明度', 'scale': '缩放', 'depth': '景深',
              'tilt': '倾斜', 'sway': '持续运动', 'nod': '点头', 'expr': '表情', 'swap': '换装', 'camera': '镜头', 'bg': '切换背景',
              'bgblur': '背景模糊', 'cg': '显示 CG', 'cgexit': 'CG 退场', 'cgxf': 'CG 构图', 'bgm': '音乐', 'se': '音效',
              'particle': '粒子', 'tint': '立绘调色', 'actorFx': '角色特效', 'stageFx': '画面特效'}
# 第二十六阶段：粒子动作（输出目标的原作预设）的固定形状：p＝{op, preset, targetId}，dur 0、curve 2（见 desktop_particles）
SAKURA_PARTICLES = {20000100: 'snow300', 10000200: 'particle000'}


def particle_layers(P, preset):
    origin = P.data.get('originalHcb') if P else None
    if not origin or origin.get('sourceId') != 'sakura':
        return ()
    catalog = origin.get('particleLayers')
    layers = catalog.get(str(preset)) if is_obj(catalog) else None
    if (isinstance(layers, list) and len(layers) == 2 and
            all(is_obj(layer) and is_str(layer.get('name')) and layer['name'] in origin['images']
                and all(is_int(layer.get(k)) for k in ('vx', 'vy', 'alpha', 'count'))
                and 0 <= layer['count'] <= 4096 and 0 <= layer['alpha'] <= 255 for layer in layers)):
        return layers
    return ()


def particle_preview(P, preset):
    return preset in SAKURA_PARTICLES or bool(particle_layers(P, preset))


PT_P_KEYS, PT_OPS, PT_I32 = ('op', 'preset', 'targetId'), ('start', 'stop'), (-2 ** 31, 2 ** 31 - 1)
SWAY_LABEL = {'r': '左右摇摆', 'y': '上下往返'}
SWAY_DIR = {'right': '先向右', 'left': '先向左', 'up': '先向上', 'down': '先向下'}
ENTER_LABEL = {'fade': '淡入', 'slideL': '从左滑入', 'slideR': '从右滑入', 'cut': '直接出现'}
EXIT_LABEL = {'fade': '淡出', 'slideL': '向左滑出', 'slideR': '向右滑出', 'cut': '直接消失'}
TRANS_LABEL = {'black_out': '黑场淡出', 'white_out': '白场淡出', 'color_out': '彩色淡出', 'reveal': '淡入恢复', 'black_return': '黑场过渡',
               'white_return': '白场过渡', 'dissolve': '溶解', 'mask': '原作遮罩'}
# 场景内原作遮罩（第十一阶段）：转场节拍 method＝mask、mask＝输出目标目录里的遮罩 ID、dur 100～3000 整数；
# 同拍换背景必须直接切换（0 ms）。空的遮罩拍＝当前画面到当前画面（不会变黑）。
MASK_ID_RE = re.compile(r'diss[0-9]{2,3}')
# CG 动作的 p.transition（第十阶段；形状同场景衔接的 transition，另可是只遮盖的 black_out / white_out 与只揭开的 reveal）
CG_TX_OPS = ('cg', 'cgexit', 'cgxf')
CG_TX_HOLD = ('black_out', 'white_out', 'reveal')
CG_TX_LABEL = dict(TX_LABEL, black_out='黑场淡出（保持遮盖）', white_out='白场淡出（保持遮盖）', reveal='淡入恢复')
BEAT_CG_TX = {'black_return': 'black', 'white_return': 'white'}   # 转场节拍里的 CG：节拍的方式按后端 from_beat 对应
CURVE_LABEL = {2: '慢起步', 3: '慢收尾'}
SRC_FIELDS = ('bottomY', 'height', 'depth')
BEAT_KIND = {'line': '台词', 'wait': '等待动作完成', 'transition': '转场', 'choice': '场景中途的选项',
             'intro': '文字引言', 'movie': 'OP 影片', 'ed': '图片字幕 ED'}
TIMING_LABEL = {'before': '本句之前', 'after': '本句之后'}
EXIT_TYPE = {'next': '顺序进入下一场景', 'jump': '跳转到指定场景', 'choice': '场景结束后的分支（玩家选）',
             'condition': '条件分支（按路线标记自动走）', 'end': '章节结束'}
SWAP_POLICY = {'keep': '保持当前缩放倍率', 'source': '采用新身体的来源尺寸'}

INTRO_TEXT_MAX, INTRO_FADE_MAX, INTRO_HOLD_MAX = 8000, 10000, 600000
INTRO_SIZE_MIN, INTRO_SIZE_MAX = 16, 96
# 第三十四阶段（同正式网页）：逐字间隔（预览的每字毫秒，0／省略＝整页显示）与持续镜头（camera.p.introFrom＝起点，自己的时钟）
INTRO_CHAR_MAX = 250
# 第三十六阶段：持续镜头时长按后端契约（gui_intro_program duration_ms）200～600000 ms；只管 camera.p 带 introFrom 的镜头。
# 旧工程（正式网页曾允许 100～199）照常载入、不自动改，载入提示写明，生成测试副本时拦下
INTRO_CAMERA_MIN_MS, INTRO_CAMERA_MAX_MS = 200, 600000
INTRO_CAMERA_LOAD_MIN_MS = 100
# 原生呈现（后端契约 intro.project_field＝nativePresentation）：textSpeed null＝原作默认速度，4000＝已有实测参考的逐字档（不是毫秒）
NATIVE_TEXT_SPEEDS = (None, 4000)
INTRO_SEGMENT_KINDS = ('intro', 'transition', 'wait')   # 持续镜头跨页继续的节拍（引言段）；其他节拍开始时收到作者终点
INTRO_DEF = {'fadeInMs': 800, 'holdMs': 2500, 'fadeOutMs': 800, 'waitClick': False, 'align': 'center',
             'color': '#ffffff', 'fontSize': 36}
MOVIE_DUR_MIN, MOVIE_DUR_MAX = 1000, 86400000
MOVIE_DEF = {'dur': 60000, 'skippable': True}
MOVIE_REF_KEYS = ('source', 'resource', 'file_identity')
MOVIE_BEAT_KEYS = ('id', 'kind', 'actions', 'check', 'effects', 'movie', 'dur', 'skippable')
ED_DUR_MIN, ED_DUR_MAX = 500, 1800000
ED_DEF = {'mode': 'still', 'dur': 5000}
ED_MODE = {'still': '静止显示', 'scroll': '向上滚动'}
ED_BEAT_KEYS = ('id', 'kind', 'actions', 'check', 'effects', 'image', 'mode', 'dur')

EXT_GAME = 'ext'
# 本地 PNG 立绘（后端契约 fvp-local-portrait/1）：body.local 与 ext 互斥，game＝studio、ev＝author；frames 有序＝表情号，
# 文件＝<完整 SHA-256>.png（工程目录 fvp_assets/portrait/<asset>/ 下），canvas 为整组共用画布（含透明边）
LP_SCHEMA, LP_GAME, LP_EV = 'fvp-local-portrait/1', 'studio', 'author'
LP_ASSET_RE = re.compile(r'lp_[A-Za-z0-9_-]{1,80}')
LP_KEYS, LP_FRAME_KEYS = ('schema', 'asset', 'rev', 'canvas', 'anchor', 'frames'), ('name', 'file', 'size', 'sha256')
LP_MAX_BYTES, LP_MIN_BYTES, LP_MAX_PIXELS = 32 * 1024 * 1024, 33, 24_000_000
LP_MAX_FRAMES, LP_MAX_GROUP, LP_NAME_MAX, LP_SIDE_MAX = 64, 48_000_000, 128, 65535
LP_SRC_RANGE = {'height': (1, 10000), 'bottomY': (-720, 1800), 'depth': (1000, 2400)}
NS_SCHEMA = 'fvp-gui-native-speaker/1'
NS_KEYS = ('schema', 'source', 'name', 'identity_sha256')
NS_NAME_MAX = 128
GX_KIND = {'background': 'bg', 'cg': 'cg'}
GX_FIT = {'contain': '完整显示（contain）', 'cover': '铺满舞台（cover）'}
GX_MAX_SIDE, GX_MAX_FRAMES = 16384, 4096
GX_DEF_KEYS = ('source', 'category', 'archive', 'resource', 'frame', 'frame_count', 'width', 'height', 'sha256',
               'entry_index', 'category_basis', 'fit')

AU_LOCAL_SRC = 'project-audio'
AU_DUR_MAX = 6000
ORIGINAL_AUDIO_MAX = 60000
AU_KIND = {'bgm': '音乐', 'se': '音效', 'voice': '配音'}
AU_FORMATS = ('ogg', 'wav', 'mp3', 'flac')
AU_ARCHIVES = {'bgm': ('bgm.bin', 'bgm2.bin'), 'se': ('se.bin', 'se_env.bin'), 'voice': ('voice.bin', 'voice2.bin')}
AU_DEF_KEYS = ('name', 'kind', 'source', 'archive', 'resource', 'sha256', 'size', 'format', 'mime', 'local')
AU_P_KEYS = ('op', 'asset', 'volume', 'loop')
AU_OPS = {'bgm': ('play', 'restart', 'volume', 'keep', 'stop'), 'se': ('play', 'stop')}
AU_OP = {'play': '播放', 'restart': '重新播放', 'volume': '调音量', 'keep': '保持', 'stop': '停止'}

# 现行 Studio 内置示意图（页面内程序绘制）的 ID 表：工程可以按这些 ID 引用背景 / CG。
# 桌面版只认 ID 与名称，不绘制示意图，也不含任何图像。
BUILTIN_ASSETS = {a[0]: {'id': a[0], 'kind': a[1], 'name': a[2], 'res': a[3], 'game': a[4], 'archive': a[5]} for a in (
    ('bg-obs', 'bg', '天文台·夜', 'BG012_000', 'hoshi', 'graph_bg.bin'),
    ('bg-class', 'bg', '教室·黄昏', 'BG003_000', 'hoshi', 'graph_bg.bin'),
    ('bg-roof', 'bg', '屋顶·白天', 'BG021_000', 'hoshi', 'graph_bg.bin'),
    ('bg-path', 'bg', '坡道·清晨', 'BG015_000', 'hoshi', 'graph_bg.bin'),
    ('bg-street', 'bg', '商店街·夜', 'BG030_010', 'sakura', 'graph_bg.bin'),
    ('bg-room', 'bg', '卧室·夜', 'BG040_000', 'snow', 'graph_bg.bin'),
    ('cg-ev01a', 'cg', '长椅许愿 a · 仰望', 'EVT_DEMO_01a', 'studio', '页面内程序绘制'),
    ('cg-ev01b', 'cg', '长椅许愿 b · 发现流星', 'EVT_DEMO_01b', 'studio', '页面内程序绘制'),
    ('cg-ev01c', 'cg', '长椅许愿 c · 许愿', 'EVT_DEMO_01c', 'studio', '页面内程序绘制'),
    ('cg-e01a', 'cg', '流星 · 差分 a', 'MARE_e01a', 'hoshi', 'graph_vis.bin'),
    ('cg-e01b', 'cg', '流星 · 差分 b', 'MARE_e01b', 'hoshi', 'graph_vis.bin'),
    ('cg-e01c', 'cg', '流星 · 差分 c', 'MARE_e01c', 'hoshi', 'graph_vis.bin'),
    ('cg-fire', 'cg', '烟花', 'EV_S12_a', 'sakura', 'graph_vis1.bin'),
)}


# ---------------------------------------------------------------- JS 语义的小工具
class _Missing:
    """JS 的 undefined（字段不存在），与 null（None）区分。"""
    __slots__ = ()

    def __repr__(self):
        return 'undefined'


MISSING = _Missing()


def _int_fits_float(v):
    try:
        float(v)
        return True
    except OverflowError:
        return False


def _g(o, k):
    if type(o) is dict:
        return o.get(k, MISSING)
    return o[k] if isinstance(o, dict) and k in o else MISSING


def is_obj(v):
    return type(v) is dict or isinstance(v, dict)


def is_str(v):
    return type(v) is str or isinstance(v, str)


def is_num(v):
    t = type(v)
    if t is int:
        return v.bit_length() < 1024 or _int_fits_float(v)
    if t is float:
        return math.isfinite(v)
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return _int_fits_float(v)
    return isinstance(v, float) and math.isfinite(v)


def is_int(v):
    t = type(v)
    if t is int:
        return v.bit_length() < 1024 or _int_fits_float(v)
    if t is float:
        return math.isfinite(v) and v.is_integer()
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return _int_fits_float(v)
    return isinstance(v, float) and math.isfinite(v) and v.is_integer()


def num_eq(v, n):
    return is_num(v) and v == n


def nullish(v):
    return v is None or v is MISSING


def has(o, k):
    return (type(o) is dict or isinstance(o, dict)) and (type(k) is str or isinstance(k, str)) and k in o


def full(rx, v):
    return (type(v) is str or isinstance(v, str)) and rx.fullmatch(v) is not None


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def trunc(s, n):
    s = str(s)
    return s[:n] + '…' if len(s) > n else s


def _u16len(s):
    return len(s.encode('utf-16-le', 'surrogatepass')) // 2


_INDEX_KEY = re.compile(r'0|[1-9][0-9]*')


def js_keys(o):
    """Object.keys 的顺序：数组下标形式的键按数值在前，其余按插入顺序。"""
    ks = list(o.keys())
    has_digit = False
    for k in ks:
        if k and '0' <= k[0] <= '9':
            has_digit = True
            break
    if not has_digit:
        return ks
    idx = [k for k in ks if _INDEX_KEY.fullmatch(k) and int(k) < 4294967295]
    if not idx:
        return ks
    idx_set = set(idx)
    rest = [k for k in ks if k not in idx_set]
    return sorted(idx, key=int) + rest


def _js_num(x):
    if isinstance(x, int):
        return str(x)
    if not math.isfinite(x):
        return 'null'
    if x == 0:
        return '0'
    sign = '-' if x < 0 else ''
    t = Decimal(repr(abs(x))).as_tuple()
    digits = ''.join(map(str, t.digits)).rstrip('0') or '0'
    n = len(t.digits) + t.exponent
    k = len(digits)
    if k <= n <= 21:
        s = digits + '0' * (n - k)
    elif 0 < n <= 21:
        s = digits[:n] + '.' + digits[n:]
    elif -6 < n <= 0:
        s = '0.' + '0' * (-n) + digits
    else:
        e = n - 1
        s = (digits if k == 1 else digits[0] + '.' + digits[1:]) + 'e' + ('+' if e >= 0 else '-') + str(abs(e))
    return sign + s


_LONE_SURROGATE = re.compile('[\ud800-\udfff]')


def _escape_surrogates(out):
    try:
        out.encode('utf-8')
        return out
    except UnicodeEncodeError:
        return _LONE_SURROGATE.sub(lambda m: '\\u%04x' % ord(m.group(0)), out)


def js_str(s):
    """JSON.stringify 的字符串写法（落单的代理码元按 JS 写成 \\uXXXX，可以编码成 UTF-8）。"""
    return _escape_surrogates(_encode_basestring(s))


def _can_fast_json(v):
    stack = [v]
    isfinite = math.isfinite
    while stack:
        x = stack.pop()
        t = type(x)
        if t is dict:
            for k, val in x.items():
                if type(k) is not str or (k and '0' <= k[0] <= '9'):
                    return False
                tv = type(val)
                if tv is str or tv is int or tv is bool or val is None:
                    continue
                if tv is dict or tv is list:
                    stack.append(val)
                elif tv is float:
                    if not isfinite(val) or str(val) != _js_num(val):
                        return False
                else:
                    return False
        elif t is list:
            for val in x:
                tv = type(val)
                if tv is str or tv is int or tv is bool or val is None:
                    continue
                if tv is dict or tv is list:
                    stack.append(val)
                elif tv is float:
                    if not isfinite(val) or str(val) != _js_num(val):
                        return False
                else:
                    return False
        elif t is str or t is int or t is bool or x is None:
            continue
        elif t is float:
            if not isfinite(x) or str(x) != _js_num(x):
                return False
        else:
            return False
    return True


def _js_stringify_slow(v):
    if v is MISSING:
        return None
    if v is None:
        return 'null'
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    if isinstance(v, (int, float)):
        return _js_num(v)
    if isinstance(v, str):
        return js_str(v)
    if isinstance(v, list):
        return '[' + ','.join(_js_stringify_slow(x) or 'null' for x in v) + ']'
    if isinstance(v, dict):
        parts = []
        for k in js_keys(v):
            s = _js_stringify_slow(v[k])
            if s is not None:
                parts.append(js_str(k) + ':' + s)
        return '{' + ','.join(parts) + '}'
    return js_str(str(v))


def js_stringify(v):
    """JSON.stringify(v)（无缩进）；undefined 返回 None。"""
    t = type(v)
    if t is dict or t is list:
        if _can_fast_json(v):
            return _escape_surrogates(json.dumps(v, ensure_ascii=False, separators=(',', ':')))
        return _js_stringify_slow(v)
    return _js_stringify_slow(v)


def js_pretty(v, indent=' ', level=0):
    """JSON.stringify(v, null, 1) 的写法（现行 Studio 保存工程时的格式）：键顺序、数字写法与 JS 相同。"""
    if isinstance(v, list):
        if not v:
            return '[]'
        pad = indent * (level + 1)
        items = [pad + ('null' if x is MISSING else js_pretty(x, indent, level + 1)) for x in v]
        return '[\n' + ',\n'.join(items) + '\n' + indent * level + ']'
    if isinstance(v, dict):
        pad = indent * (level + 1)
        items = [pad + js_str(k) + ': ' + js_pretty(v[k], indent, level + 1) for k in js_keys(v) if v[k] is not MISSING]
        if not items:
            return '{}'
        return '{\n' + ',\n'.join(items) + '\n' + indent * level + '}'
    return js_stringify(v)


def fnv1a(s):
    """与现行 Studio 相同的 fnv1a32（按 UTF-16 码元）。"""
    h = 0x811c9dc5
    b = s.encode('utf-16-le', 'surrogatepass')
    mv = memoryview(b)
    end = len(b) & ~15
    M = 0xffffffff
    P = 0x01000193
    for a, c, d, e, f, g, k, m in struct.iter_unpack('<8H', mv[:end]):
        h = ((h ^ a) * P) & M
        h = ((h ^ c) * P) & M
        h = ((h ^ d) * P) & M
        h = ((h ^ e) * P) & M
        h = ((h ^ f) * P) & M
        h = ((h ^ g) * P) & M
        h = ((h ^ k) * P) & M
        h = ((h ^ m) * P) & M
    for (a,) in struct.iter_unpack('<H', mv[end:]):
        h = ((h ^ a) * P) & M
    return f'{h:08x}'


def _clone_json(v):
    """独立深拷贝 JSON 文档树（dict/list 全部新建，不可变标量直接复用；非 JSON 类型回退 copy.deepcopy）。"""
    t = type(v)
    if t is dict:
        return {k: _clone_json(val) for k, val in v.items()}
    if t is list:
        return [_clone_json(x) for x in v]
    if t is str or t is int or t is float or t is bool or v is None:
        return v
    return copy.deepcopy(v)


def show(v):
    if is_str(v):
        return trunc(v, 40)
    s = js_stringify(v)
    return trunc('undefined' if s is None else s, 40)


def fmt_val(v):
    """属性面板里显示原始值（布尔 / 数字按 JSON 写法）。"""
    if is_str(v):
        return v
    s = js_stringify(v)
    return '（未填写）' if s is None else s


# ---------------------------------------------------------------- 字段规则（与现行 Studio 相同）
_MASK_RE = re.compile(r'diss[0-9]{2,3}')
_GX_ARCH_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}')
_GX_RES_BAD_RE = re.compile(r'[\\/\x00-\x1f\x7f]')
_AU_RES_BAD_RE = re.compile(r'[\\/:\x00-\x1f\x7f]')
_AU_SCHEME_RE = re.compile(r'[a-z][a-z0-9+.-]*:', re.I)
_AU_MIME_RE = re.compile(r'audio/[a-z0-9.+-]{1,40}', re.I)
_MV_RES_BAD_RE = re.compile(r'[\\:\x00-\x1f\x7f]')
_TX_CH_RE = re.compile(r'(?:第\s*[0-9０-９一二三四五六七八九十百千零〇两]+\s*[章节話话幕回部卷]|(?:chapter|ch\.?)\s*[0-9]+)', re.I)


def tx_problem(t):
    if not is_obj(t):
        return '衔接设置 transition 必须是对象（不设置时省略＝黑场 800 ms）'
    ty = _g(t, 'type')
    if ty not in TX_TYPES:
        return f'衔接方式「{trunc(fmt_val(ty), 20)}」无效（只能是 cut / black / white / dissolve / mask）'
    keys = ('type', 'duration_ms', 'mask') if ty == 'mask' else ('type', 'duration_ms')
    extra = [k for k in js_keys(t) if k not in keys]
    if extra:
        return f'衔接设置带有不支持的字段 {"、".join(extra[:4])}（只保存方式、时长与遮罩 ID，不保存路径或调用）'
    d = _g(t, 'duration_ms')
    if ty == 'cut':
        return '' if num_eq(d, 0) else '直切的 duration_ms 必须是 0'
    if not is_int(d) or d < TX_MIN or d > TX_MAX:
        return f'{TX_LABEL[ty]}的时长必须是 {TX_MIN}～{TX_MAX} 的整数毫秒'
    if ty == 'mask' and not (is_str(_g(t, 'mask')) and _MASK_RE.fullmatch(t['mask'])):
        return '遮罩 ID 无效（只能是后端目录里 dissNN 形式的遮罩 ID，不保存路径）'
    return ''


def cg_tx_problem(t):
    """CG 动作 p.transition 的问题（'' ＝可以；同后端 gui_cg_transition.values）。载入时不检查（旧工程照常打开、原样保留），
    由场景检查与右栏写明。"""
    if is_obj(t) and _g(t, 'type') in CG_TX_HOLD:
        extra = [k for k in js_keys(t) if k not in ('type', 'duration_ms')]
        if extra:
            return f'转场带有不支持的字段 {"、".join(extra[:4])}'
        d = _g(t, 'duration_ms')
        return '' if is_int(d) and TX_MIN <= d <= TX_MAX else f'{CG_TX_LABEL[t["type"]]}的时长必须是 {TX_MIN}～{TX_MAX} 的整数毫秒'
    why = tx_problem(t)
    return why.replace('衔接', '转场') if why else ''


def cg_tx(b, a):
    """这一次 CG 切换由哪一份转场负责：(转场 dict 或 None, 'action'＝动作的 p.transition / 'beat'＝所在的转场节拍 / '')。
    两份都写时按动作的那份返回（另由场景检查标出「写了两份」）。无效的 p.transition 不算（不当作黑场）。"""
    q = a.get('p') if is_obj(a) else None
    t = q.get('transition') if is_obj(q) else None
    if t is not None and not cg_tx_problem(t):
        return t, 'action'
    if is_obj(b) and b.get('kind') == 'transition' and b.get('method') in TRANS_LABEL:
        t = {'type': BEAT_CG_TX.get(b['method'], b['method']), 'duration_ms': b.get('dur')}
        if b['method'] == 'mask':
            t['mask'] = b.get('mask')
        return t, 'beat'
    return None, ''


NOD_LEGS = (225, 250)    # 原作时长：开始时 V3DMotionTest 为 False / True 的每程时长


def nod_legs(b, a):
    """点头两程的时长 (下点, 回位)。原作时长：开始时同拍有镜头运动＝每程 250 ms，否则 225 ms（只选一次，往返共用）；
    固定时长＝dur 各一半。"""
    if is_obj(a.get('p')) and a['p'].get('timing') == 'original':
        moving = any(is_obj(y) and y.get('target') == 'camera' and is_num(y.get('dur')) and y['dur'] > 0
                     for y in b.get('actions') or [])
        leg = NOD_LEGS[1] if moving else NOD_LEGS[0]
        return leg, leg
    d = a.get('dur') if is_num(a.get('dur')) and a['dur'] > 0 else 0
    return d / 2, d / 2


def move_segments(a_or_p):
    """分段移动的 segments 列表；不是分段移动返回 None。
    约定：type=='move'（或直接传 p），p.x 与 p.y 均为 null 且 p.segments 为非空数组。"""
    if not is_obj(a_or_p):
        return None
    if 'p' in a_or_p and 'type' in a_or_p:
        if a_or_p.get('type') != 'move':
            return None
        q = a_or_p.get('p')
    else:
        q = a_or_p
    if not is_obj(q):
        return None
    segs = q.get('segments')
    if q.get('x') is None and q.get('y') is None and isinstance(segs, list) and segs:
        return segs
    return None


def move_segments_dur(segs):
    """分段移动的总时长（各段 dur 之和；全为整数时返回 int）。"""
    total = 0
    all_int = True
    for s in segs or ():
        if is_obj(s) and is_num(s.get('dur')) and s['dur'] >= 0:
            d = s['dur']
            if is_int(d):
                total += int(d)
            else:
                all_int = False
                total += float(d)
    return int(total) if all_int else total


def move_segments_total(segs):
    """分段移动的总相对位移 (sum_dx, sum_dy)。"""
    dx = dy = 0.0
    for s in segs or ():
        if is_obj(s):
            if is_num(s.get('dx')):
                dx += float(s['dx'])
            if is_num(s.get('dy')):
                dy += float(s['dy'])
    return dx, dy


def move_segments_offset(segs, local, done=False):
    """分段移动在节拍内时刻 local（ms）相对起点的位移 (dx, dy)；各段按序相对上一段终点插值。"""
    if not segs:
        return 0.0, 0.0
    if done:
        return move_segments_total(segs)
    total = move_segments_dur(segs)
    if total <= 0:
        return move_segments_total(segs)
    if local is None or local <= 0:
        return 0.0, 0.0
    ax = ay = 0.0
    elapsed = 0.0
    for s in segs:
        if not is_obj(s):
            continue
        dx = float(s['dx']) if is_num(s.get('dx')) else 0.0
        dy = float(s['dy']) if is_num(s.get('dy')) else 0.0
        d = float(s['dur']) if is_num(s.get('dur')) and s['dur'] > 0 else 0.0
        c = s.get('curve')
        if d <= 0:
            ax += dx
            ay += dy
            continue
        if local >= elapsed + d:
            ax += dx
            ay += dy
            elapsed += d
        else:
            p = clamp((local - elapsed) / d, 0.0, 1.0)
            e = p * p if num_eq(c, 2) else 1.0 - (1.0 - p) * (1.0 - p)
            return ax + dx * e, ay + dy * e
    return ax, ay


def fmt_seg_num(v, signed=False):
    """分段移动的紧凑数值显示：隐藏冗长小数（最多 1 位，极小非零值保留 2 位），去掉尾部 .0 与 -0。"""
    if not is_num(v):
        return fmt_val(v)
    f = float(v)
    if abs(f) < 1e-9:
        return '0'
    r = round(f, 1)
    if abs(r) < 1e-9:
        r = round(f, 2)
    if abs(r) < 1e-9:
        return '0'
    if r.is_integer():
        s = str(int(r))
    else:
        s = f'{r:.2f}'.rstrip('0').rstrip('.')
    if signed and r > 0:
        return '+' + s
    return s


def _seg_item_brief(s):
    dx = float(s['dx']) if is_obj(s) and is_num(s.get('dx')) else 0.0
    dy = float(s['dy']) if is_obj(s) and is_num(s.get('dy')) else 0.0
    d = fmt_seg_num(s.get('dur', 0)) if is_obj(s) else '0'
    hx, hy = abs(dx) > 1e-9, abs(dy) > 1e-9
    if hx and hy:
        body = f'x{fmt_seg_num(dx, True)},y{fmt_seg_num(dy, True)}'
    elif hx:
        body = f'x{fmt_seg_num(dx, True)}'
    elif hy:
        body = f'y{fmt_seg_num(dy, True)}'
    else:
        body = '停'
    return f'{body}({d})'


def move_segments_brief(segs, total_dur=None):
    """时间轴与动作列表的分段移动可读摘要：隐藏冗长小数，显示段数、总时长与各段位移/时长。"""
    n = len(segs)
    tot = fmt_seg_num(total_dur if is_num(total_dur) else move_segments_dur(segs))
    parts = [_seg_item_brief(s) for s in segs[:3]]
    chain = '→'.join(parts) + ('→…' if n > 3 else '')
    if n == 2 and all(abs(v) < .01 for v in move_segments_total(segs)):
        x, y = segs[0]['dx'], segs[0]['dy']
        if x == 0 or y == 0:
            direction = ('右' if x > 0 else '左') if x else ('下' if y > 0 else '上')
            if x or y:
                return f'{direction}移 {fmt_seg_num(abs(x or y))} → 回位 · {tot} ms'
    return f'移动 {n}段 {tot}ms · {chain}'


def move_segments_tip(segs, total_dur=None):
    """分段移动的多行提示：列出每一段的相对位移、时长与缓动（隐藏冗长小数）。"""
    tot = fmt_seg_num(total_dur if is_num(total_dur) else move_segments_dur(segs))
    lines = [f'分段移动（{len(segs)} 段 · 共 {tot}ms）']
    for i, s in enumerate(segs):
        if not is_obj(s):
            continue
        dx = fmt_seg_num(s.get('dx', 0), signed=True)
        dy = fmt_seg_num(s.get('dy', 0), signed=True)
        d = fmt_seg_num(s.get('dur', 0))
        c = CURVE_LABEL.get(s.get('curve'), fmt_val(s.get('curve')))
        lines.append(f'第 {i + 1} 段：Δx {dx}, Δy {dy} · {d}ms · {c}')
    tdx, tdy = move_segments_total(segs)
    lines.append(f'净位移：Δx {fmt_seg_num(tdx, True)}, Δy {fmt_seg_num(tdy, True)}')
    return '\n'.join(lines)


def intro_camera_from(a):
    """持续镜头（跨页）的起点 {cx, cy, zoom}；不是持续镜头＝None（同正式网页的 introCameraFrom）。"""
    q = a.get('p') if is_obj(a) and a.get('target') == 'camera' and a.get('type') == 'camera' and is_obj(a.get('p')) else None
    f = q.get('introFrom') if q else None
    return f if is_obj(f) else None


def apply_portrait_groups(S, record):
    """Rebinding a plane appends it to its group. Expression updates do not."""
    bindings = record.get('originalPortraitGroups')
    if not isinstance(bindings, list):
        return
    groups = S.setdefault('portraitGroups', {})
    for pair in bindings:
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        key, group = pair
        if isinstance(key, str) and key in S['actors'] and is_int(group):
            groups.pop(key, None)
            groups[key] = group


def native_cover(color):
    return {'color': {'white': '#fff', 'black': '#000'}.get(color, color), 'a': 1}


def clear_after_fade(S):
    """Clear the outgoing stage only once its colour cover is opaque."""
    S.update(bg=None, bgPlane=None, fill=None, blur=0, cg=None, cg_keep=None, cgx={'x': 0, 'y': 0, 's': 100},
             cam={'cx': 640, 'cy': 360, 'zoom': 100}, introCam=None,
             actorFx=None, particle=None, sway={},
             stageFx={k: v for k, v in S.get('stageFx', {}).items() if v.get('persistent')})
    for actor in S['actors'].values():
        actor.update(vis=False, alpha=0)


def opening_camera(sc):
    """场景开头的取景：第一拍有持续镜头时从它的起点开始（同正式网页 initialState），否则 640, 360 · 100%。"""
    b0 = sc['beats'][0] if isinstance(sc.get('beats'), list) and sc['beats'] and is_obj(sc['beats'][0]) else None
    f = next((intro_camera_from(a) for a in b0.get('actions') or [] if intro_camera_from(a)), None) if b0 else None
    if f:
        return {'cx': f['cx'], 'cy': f['cy'], 'zoom': f['zoom']}
    return dict(sc.get('setup', {}).get('originalCamera', {'cx': 640, 'cy': 360, 'zoom': 100}))


def intro_cam_at(ic, at, hold=None):
    """持续镜头 ic＝{start, from, a} 在时间轴时刻 at 的取景：(cam, 是否已到终点)。hold＝试演的等待记录 [{t, ms}]
    （等点击 / 等配音时镜头继续）。倍率按景深空间插值（同正式网页 sampleIntroCamera）。"""
    a = ic['a']
    d = a.get('dur') if is_num(a.get('dur')) else 0
    waited = sum(e['ms'] for e in hold or () if ic['start'] <= e['t'] <= at)
    p = 1.0 if d <= 0 else clamp((at - ic['start'] + waited) / d, 0.0, 1.0)
    u = p * p if a.get('curve') == 2 else 1 - (1 - p) * (1 - p)
    f, to = ic['from'], a['p']
    z = 1 / (1 / f['zoom'] + (1 / to['zoom'] - 1 / f['zoom']) * u)
    return {'cx': f['cx'] + (to['cx'] - f['cx']) * u, 'cy': f['cy'] + (to['cy'] - f['cy']) * u, 'zoom': z}, p >= 1


def intro_cam_ends(b, ic=None):
    """这一拍开始时，前面还在走的持续镜头是否收到作者终点（同后端：进入台词 / 影片 / 选项 / ED，或换背景，就结束引言段的镜头）。
    例外：原作导入的跨页长镜头（originalLongCamera，原作点击推进不终止这段移动）经过普通台词拍继续，不变成等待；
    选项 / 影片 / ED 与换背景照旧结束。"""
    bg = any(is_obj(a) and a.get('target') == 'stage' and a.get('type') == 'bg' for a in b.get('actions') or [])
    if ic is not None and b.get('kind') == 'line' and not bg and ic['a'].get('originalLongCamera') is not None:
        return False
    return b.get('kind') not in INTRO_SEGMENT_KINDS or bg


def intro_cam_end(ic):
    return {'cx': ic['a']['p']['cx'], 'cy': ic['a']['p']['cy'], 'zoom': ic['a']['p']['zoom']}


def native_presentation_problem(v):
    """nativePresentation 的问题（'' ＝可以）：{mode: "original", textSpeed: null | 4000}。"""
    if not is_obj(v) or set(js_keys(v)) != {'mode', 'textSpeed'}:
        return '原生呈现 nativePresentation 必须是 { mode, textSpeed }'
    if v.get('mode') != 'original':
        return '原生呈现目前只有原作样式（mode: "original"）'
    if v.get('textSpeed') not in NATIVE_TEXT_SPEEDS or isinstance(v.get('textSpeed'), bool):
        return '原生逐字档 textSpeed 只能是 null（原作默认）或 4000'
    return ''


def is_local(b):
    """本地 PNG 立绘身体（body.local）。"""
    return is_obj(b) and is_obj(b.get('local'))


def local_problems(b):
    """本地 PNG 身体按后端契约（fvp-local-portrait/1）的问题 [(字段, 说明)]；空＝可以。画布、帧数、文件名、大小、作者尺寸都查。"""
    out = []
    if 'ext' in b:
        out.append(('ext', '本地 PNG 身体不能同时带原作来源 ext'))
    if b.get('game') != LP_GAME:
        out.append(('game', f'本地 PNG 身体的 game 必须是「{LP_GAME}」'))
    if b.get('ev') != LP_EV:
        out.append(('ev', f'本地 PNG 身体的尺寸依据必须是 {LP_EV}（作者设定）'))
    x = b.get('local')
    if not is_obj(x) or set(js_keys(x)) != set(LP_KEYS):
        return out + [('local', '本地立绘 local 必须正好包含 ' + ' / '.join(LP_KEYS))]
    if x['schema'] != LP_SCHEMA:
        out.append(('local.schema', f'本地立绘 schema 必须是 {LP_SCHEMA}'))
    if not full(LP_ASSET_RE, x['asset']):
        out.append(('local.asset', '本地立绘 asset 必须是 lp_ 开头的字母数字标识'))
    if not is_int(x['rev']) or x['rev'] < 1:
        out.append(('local.rev', 'rev 必须是 ≥1 的整数'))
    if x['anchor'] != 'bottom-center':
        out.append(('local.anchor', '锚点只能是 bottom-center（整画布底边中点）'))
    cv = x['canvas']
    W = H = 0
    if (not is_obj(cv) or set(js_keys(cv)) != {'width', 'height'}
            or not all(is_int(cv.get(k)) and 1 <= cv[k] <= LP_SIDE_MAX for k in ('width', 'height'))):
        out.append(('local.canvas', '画布必须是 { width, height } 正整数'))
    else:
        W, H = cv['width'], cv['height']
        if W * H > LP_MAX_PIXELS:
            out.append(('local.canvas', f'画布 {W}×{H} 超过 2400 万像素上限'))
    fr = x['frames']
    if not isinstance(fr, list) or not 1 <= len(fr) <= LP_MAX_FRAMES:
        return out + [('local.frames', f'表情帧必须是 1～{LP_MAX_FRAMES} 项的数组')]
    if b.get('exprs') != len(fr) or isinstance(b.get('exprs'), bool):
        out.append(('exprs', f'表情数 exprs 必须等于帧数 {len(fr)}'))
    if W * H * len(fr) > LP_MAX_GROUP:
        out.append(('local.frames', '整组画布像素超过 4800 万上限'))
    for i, f in enumerate(fr):
        ft = f'local.frames[{i}]'
        if not is_obj(f) or set(js_keys(f)) != set(LP_FRAME_KEYS):
            out.append((ft, '表情帧必须正好包含 name / file / size / sha256'))
            continue
        nm = f['name']
        if not is_str(nm) or not nm.strip() or len(nm) > LP_NAME_MAX or '\0' in nm:
            out.append((ft + '.name', f'表情名必须是 1～{LP_NAME_MAX} 字的文字'))
        if not full(NS_SHA_RE, f['sha256']):
            out.append((ft + '.sha256', '内容摘要必须是 64 位小写十六进制 SHA-256'))
        elif f['file'] != f['sha256'] + '.png':
            out.append((ft + '.file', '文件名必须是「<sha256>.png」'))
        if not is_int(f['size']) or not LP_MIN_BYTES <= f['size'] <= LP_MAX_BYTES:
            out.append((ft + '.size', '文件大小超出 PNG 上传范围（≤32 MiB）'))
    s = b.get('src')
    if not is_obj(s) or set(js_keys(s)) != set(SRC_FIELDS):
        out.append(('src', '作者尺寸 src 必须正好包含 height / bottomY / depth'))
    else:
        for k, (lo, hi) in LP_SRC_RANGE.items():
            if not (is_num(s.get(k)) and lo <= s[k] <= hi):
                out.append((f'src.{k}', f'作者尺寸 {k} 必须在 {lo}～{hi}'))
    return out


def local_frame(b, i):
    fr = b['local']['frames'] if is_local(b) and isinstance(b['local'].get('frames'), list) else []
    return fr[i] if is_int(i) and 0 <= i < len(fr) and is_obj(fr[i]) else None


def anchor_at(FA, A, mv, e, fin, cd=200):
    """原生 RS／Z 的锚点投影（后端 projected_anchor / native_xy；基准镜头在舞台中心）：
    锚点相对舞台中心的偏移 ∝ 局部缩放 / (景深＋200)。FA＝这一拍开始时；A＝此刻（缩放 / 景深已按进度）；
    mv＝这一拍显式移动的目标 (x, y)（按这一拍结束时的缩放 / 景深 fin＝(sx, sy, z) 换算，结束时正好落在目标）或 None；
    e＝移动进度（已按曲线）。返回此刻锚点 (x, y)；数值退化时不改。"""
    d0, d = FA['z'] + cd, A['z'] + cd
    if min(d0, d, fin[2] + cd) <= 0 or min(FA['sx'], FA['sy'], A['sx'], A['sy'], fin[0], fin[1]) <= 0:
        return A['x'], A['y']
    cx, cy = STAGE_W / 2, STAGE_H / 2
    wx, wy = (FA['x'] - cx) * d0 / FA['sx'], (FA['y'] - cy) * d0 / FA['sy']
    if mv is not None:
        d1 = fin[2] + cd
        wx += ((mv[0] - cx) * d1 / fin[0] - wx) * e
        wy += ((mv[1] - cy) * d1 / fin[1] - wy) * e
    return cx + wx * A['sx'] / d, cy + wy * A['sy'] / d


def anchor_plan(acts):
    """这一拍里要按投影重算锚点的演员：有缩放 / 景深、且同拍没有入场 / 退场 / 换装（那些自己定位）。
    返回 {演员: {'mv': 最后一个移动动作或 None, 'fin': {'sx','sy','z'} 这一拍结束时的值（没有＝None）}}。"""
    out, skip = {}, set()
    for a in acts:
        if not is_obj(a) or not is_obj(a.get('p')):
            continue
        t, ty = a.get('target'), a.get('type')
        if ty in ('enter', 'exit', 'swap'):
            skip.add(t)
        elif ty in ('scale', 'depth', 'move'):
            r = out.setdefault(t, {'mv': None, 'sd': False, 'fin': {}})
            if ty == 'move':
                if 'originalMotion' in a and move_segments(a):
                    r['gesture'] = a
                else:
                    r['mv'] = a
            else:
                r['sd'] = True
                if ty == 'depth' and 'originalActorMotion' in a:
                    r['nativeDepth'] = True
                r['fin'].update({'sx': a['p']['sx'], 'sy': a['p']['sy']} if ty == 'scale' else {'z': a['p']['z']})
    for r in out.values():
        if 'gesture' in r and not r.get('nativeDepth'):
            r['mv'] = r.pop('gesture')
    return {t: r for t, r in out.items() if r['sd'] and t not in skip}


TRANSIENT_EFFECTS = {'speed': 350, 'impact': 290, 'shake': 400, 'eyecatch': 4400}


def release_stage_planes(stage_fx, span):
    """Apply a native shared-plane release to the live stage effects, in place.

    Same pure rule as the importer's opening inheritance: hit layers go, the rest of a
    mixed illustration (and its previous/outgoing/exit bindings) and its timing stay.
    """
    from fvp_studio.original_hoshi import release_planes
    planes = range(span[0], span[1] + 1)
    for key, fx in list(stage_fx.items()):
        kept = release_planes(fx, planes)
        if kept is None:
            del stage_fx[key]
        elif kept is not fx:
            stage_fx[key] = kept
STAGE_EFFECTS = {'speed': ['line_a', 'line_b', 'line_c'],
                 'impact': [f'mag_ef100_{i}' for i in range(1, 9)], 'shake': [],
                 'halo': ['EF_e08_B'], 'stars': ['BG063_020_parts1', 'BG063_020_parts2']}


SHAKE_DIR = ('水平', '垂直', '右下 ↔ 左上', '左下 ↔ 右上')


def _fx_seg_ok(seg):
    """[key, at, ms, start, end] with an optional sixth native motion type on a move or
    scale: 2 ease-in, 3 ease-out (five elements keep the stage's old ease-out)."""
    return (isinstance(seg, list) and len(seg) in (5, 6) and seg[0] in ('alpha', 'x', 'y', 'scale')
            and is_int(seg[1]) and seg[1] >= 0 and is_int(seg[2]) and seg[2] > 0
            and (seg[3] is None or is_int(seg[3])) and is_int(seg[4])
            and (len(seg) == 5 or seg[0] != 'alpha' and is_int(seg[5]) and seg[5] in (2, 3)))


def stage_fx_ok(q, origin):
    if not is_obj(q) or not is_obj(origin) or not is_str(q.get('effect')):
        return False
    if q['effect'] == 'shake' and any(k in q for k in ('cycles', 'stepMs', 'axis', 'intensity', 'decay')):
        if not (all(is_int(q.get(k)) for k in ('axis', 'intensity', 'cycles', 'stepMs'))
                and q['axis'] in range(4) and q['intensity'] in range(4)
                and 1 <= q['cycles'] <= 100 and 1 <= q['stepMs'] <= 500 and type(q.get('decay')) == bool):
            return False
    names = STAGE_EFFECTS.get(q['effect'])
    if q['effect'] == 'eyecatch':
        names = q.get('images')
        if (q.get('op') != 'start' or not isinstance(names, list) or len(names) not in (2, 3, 4)
                or not all(is_str(n) and re.fullmatch(r'eyecatch_[a-z0-9_]+', n, re.I) for n in names[1:])
                or not is_str(names[0]) or not re.fullmatch(r'eyecatch_[a-z0-9_]+|BG[0-9]+_[0-9]+', names[0], re.I)
                or not is_obj(origin.get('images'))
                or not all(is_int(q.get(k)) and q[k] > 0 for k in ('inMs', 'outMs', 'titleMs'))
                or not is_num(q.get('rise')) or (q.get('zoomMs') and not (
                    is_int(q['zoomMs']) and q['zoomMs'] > 0 and is_num(q.get('zoomFrom'))))):
            return False
        if len(names) == 4 and not (is_int(q.get('bgMs')) and q['bgMs'] > 0
                and all(is_num(q.get(k)) for k in ('bgFrom', 'bgTo', 'lineRise'))
                and all(is_num(q.get(k, 0)) for k in ('panFrom', 'panTo'))):
            return False
        if not all(is_obj(origin['images'].get(n)) and all(
                is_int(origin['images'][n].get(k)) and origin['images'][n][k] > 0
                for k in ('width', 'height')) for n in names):
            return False
    if q['effect'] in ('lightPlane', 'illustration'):
        if q.get('op') == 'stop' and 'planes' in q:
            # Native shared-plane release: cuts whatever sits on the range when it plays.
            span = q['planes']
            return (q['effect'] == 'illustration' and set(q) == {'effect', 'op', 'planes'}
                    and isinstance(span, list) and len(span) == 2 and all(is_int(v) for v in span)
                    and 0 <= span[0] <= span[1])
        if q.get('op') == 'stop':
            exits = q.get('exit', [])
            ends = q.get('threadExit', [])
            if not (isinstance(ends, list) and all(
                    is_obj(e) and is_int(e.get('plane')) and is_int(e.get('at')) and e['at'] >= 0
                    and is_int(e.get('threadBody')) and isinstance(e.get('keep'), list)
                    and all(k in ('alpha', 'x', 'y', 'scale') for k in e['keep']) for e in ends)):
                return False
            return (q.get('endScale', 1000) in (100, 1000, 1200)
                    and isinstance(exits, list) and (not exits or is_int(q.get('exitMs')) and q['exitMs'] > 0)
                    and all(is_obj(x) and is_int(x.get('plane')) and x.get('loop') == []
                            and isinstance(x.get('intro'), list) and all(_fx_seg_ok(seg) for seg in x['intro'])
                            for x in exits))
        names = q.get('images')
        if not isinstance(names, list) or not names or not all(is_str(n) for n in names):
            return False
        if q['effect'] == 'lightPlane':
            if not (len(names) == 1 and re.fullmatch(r'EF_[a-zA-Z0-9_]+', names[0])
                    and is_int(q.get('alpha')) and 0 <= q['alpha'] <= 255
                    and all(type(q.get(k)) is bool for k in ('pulse', 'additive'))
                    and all(is_int(q.get(k)) and q[k] > 0 for k in ('zoom', 'halfMs'))):
                return False
        else:
            layers = q.get('layers')
            if 'pivot' in q and not (isinstance(q['pivot'], list) and len(q['pivot']) == 2
                                      and all(is_num(v) for v in q['pivot'])):
                return False
            if not (isinstance(layers, list) and len(layers) == len(names)
                    and is_int(q.get('introMs')) and q['introMs'] >= 0
                    and is_num(q.get('stageScale', 1)) and q.get('stageScale', 1) > 0):
                return False
            for layer, name in zip(layers, names):
                if not (is_obj(layer) and layer.get('name') == name and re.fullmatch(r'(sd_|cut_|ITEM_)[a-zA-Z0-9_]+', name)
                        and is_int(layer.get('alpha')) and 0 <= layer['alpha'] <= 255
                        and type(layer.get('additive')) is bool):
                    return False
            outgoing = q.get('outgoing', [])
            if not isinstance(outgoing, list) or any(not is_obj(x) or not is_int(x.get('plane')) for x in outgoing):
                return False
            if 'wipe' in q and not (is_str(q['wipe']) and MASK_ID_RE.fullmatch(q['wipe'])
                                    and q['wipe'] in origin.get('images', {})):
                return False
            for layer in layers + outgoing:
                for key in ('intro', 'loop'):
                    if not isinstance(layer.get(key), list) or not all(_fx_seg_ok(seg) for seg in layer[key]):
                        return False
                if layer['loop'] and not (is_int(layer.get('period')) and layer['period'] > 0
                                          and is_int(layer.get('delay')) and layer['delay'] >= 0):
                    return False
                if 'loopEnd' in layer and not (layer['loop'] and is_int(layer['loopEnd']) and layer['loopEnd'] >= 0
                                               and isinstance(layer.get('loopKeep'), list)
                                               and all(k in ('alpha', 'x', 'y', 'scale') for k in layer['loopKeep'])):
                    return False
                if 'carry' in layer and not (layer['carry'] is True and layer['loop']):
                    return False
                if 'pivot' in layer and not (isinstance(layer['pivot'], list) and len(layer['pivot']) == 2
                                             and all(is_num(v) for v in layer['pivot'])):
                    return False
    if origin.get('sourceId') == 'hoshi':
        if q['effect'] == 'framelessText':
            names = []
        elif q['effect'] == 'vignette':
            names = ['EF_e18_1']
        elif q['effect'] == 'screenLight':
            names = ['EF_e17_1']
        elif q['effect'] == 'halo' and q.get('op') == 'start' and q.get('persistent'):
            names = q.get('images')
            if (names not in (['EF_e08'], ['EF_e08_B'], ['EF_e08_C'])
                    or q.get('halfMs') != 2000 or q.get('zoom') != 1100
                    or q.get('alpha') != (150 if names == ['EF_e08_C'] else 255)
                    or q.get('fadeMs', 0) not in (0, 500) or type(q.get('pulse')) is not bool
                    or q.get('additive') is not True):
                return False
    if origin.get('sourceId') == 'sakura' and q['effect'] in ('halo', 'screenLight'):
        if q.get('op') == 'stop':
            return True
        names = q.get('images')
        if not isinstance(names, list) or len(names) != 1 or not is_str(names[0]):
            return False
        pattern = r'EF_e08(?:_[B-KM-O])?' if q['effect'] == 'halo' else r'EF_e17_1'
        if not re.fullmatch(pattern, names[0]) or not is_int(q.get('alpha')) or not 0 <= q['alpha'] <= 255:
            return False
        if any(type(q.get(k, False)) is not bool for k in ('pulse', 'additive')):
            return False
    if names is None or q.get('op') not in ('start', 'stop'):
        return False
    if q['op'] == 'stop':
        return True
    catalog = origin.get('images')
    return (q.get('images') == names and is_obj(catalog)
            and all(is_obj(catalog.get(n)) and all(is_int(catalog[n].get(k)) for k in
                    ('width', 'height', 'offset_x', 'offset_y')) for n in names))


# Step duration and final fade for the two four-layer sparkle sequences.
FLASH_TIMING = {22: (235, 235), 23: (170, 300)}


def bg_plane_ok(plane):
    return (is_obj(plane) and all(is_int(plane.get(k)) for k in
            ('x', 'y', 'z', 'rotation', 'scale', 'pivotX', 'pivotY'))
            and plane['z'] > 0 and plane['scale'] > 0)


def actor_fx_ok(q, origin):
    if not is_obj(q):
        return False
    if q.get('op') == 'stop':
        return True
    images = q.get('images')
    catalog = origin.get('images', {})
    if q.get('preset') in (22, 23) and origin.get('sourceId') == 'sakura':
        return (q.get('op') == 'start' and isinstance(q.get('loop'), bool)
                and any(images == [f'bu_effect22_{size}_{i}' for i in range(1, 5)] for size in 'LNU')
                and is_obj(catalog) and all(name in catalog for name in images)
                and all(is_int(q.get(k, 0)) for k in ('offsetX', 'offsetY')))
    return (q.get('op') == 'start' and q.get('preset') in (4, 6)
            and isinstance(images, list) and len(images) == (2 if q['preset'] == 6 else 1)
            and is_obj(catalog) and all(is_str(name) and name in catalog for name in images))


def act_dur(b, a):
    """动作实际占用的时间（节拍长度的估算用）：原作时长的点头按开始时选的两程（450 / 500 ms），分段移动按各段之和，其他按 dur。"""
    if a.get('type') == 'nod' and is_obj(a.get('p')) and a['p'].get('timing') == 'original':
        return sum(nod_legs(b, a))
    if a.get('type') == 'move':
        segs = move_segments(a)
        if segs is not None:
            return move_segments_dur(segs)
    # Sakura train: nil arguments select the original default, not a cut.
    # 0x60795 initializes body fade to 355-30 ms, 0x6996D defaults Parts to 150 ms.
    if not a.get('dur') and a.get('target') == 'a1' and a.get('type') in ('swap', 'expr'):
        for call in b.get('originalCalls', ()):
            if call.get('event_kind') != 'portrait_show' or call.get('literal_arguments') != [None] * 10:
                continue
            if (a['type'], call.get('target')) == ('swap', 0x1DCA9):
                return 325
            if (a['type'], call.get('target')) == ('expr', 0x1DC5F):
                return 150
    return a.get('dur') or 0


def cg_tx_text(t):
    """一份转场的短说明：「溶解 800ms」「遮罩 diss08 · 800ms」「直切」。"""
    if not is_obj(t):
        return '（无效的转场）'
    ty = t.get('type')
    if ty == 'cut':
        return '直切'
    lab = '遮罩 ' + str(t.get('mask')) if ty == 'mask' else CG_TX_LABEL.get(ty, f'「{trunc(fmt_val(ty), 16)}」')
    return f'{lab} · {fmt_val(t.get("duration_ms"))}ms'


def nod_mode(q):
    """点头参数的模式：(单位 'script' / 'pixels', 时长 'original' / 'fixed', 单位是否没写（旧写法）)。"""
    q = q if is_obj(q) else {}
    return ('script' if q.get('unit') == 'script' else 'pixels', 'original' if q.get('timing') == 'original' else 'fixed',
            'unit' not in q)


def var_val_ok(ty, v):
    return isinstance(v, bool) if ty == 'bool' else (is_int(v) and VAR_INT_MIN <= v <= VAR_INT_MAX)


def gx_archive_ok(s):
    return is_str(s) and _GX_ARCH_RE.fullmatch(s) is not None and '..' not in s


def gx_res_ok(s):
    return is_str(s) and 0 < len(s) <= 200 and _GX_RES_BAD_RE.search(s) is None


def au_res_ok(s):
    return is_str(s) and 0 < len(s) <= 200 and _AU_RES_BAD_RE.search(s) is None


def au_name_ok(s):
    return (is_str(s) and bool(s.strip()) and len(s) <= 200 and _GX_RES_BAD_RE.search(s) is None
            and _AU_SCHEME_RE.match(s) is None)


def au_vol_ok(v):
    return is_int(v) and 0 <= v <= 100


def au_plays(q):
    return is_obj(q) and _g(q, 'op') in ('play', 'restart')


def au_def_problem(d):
    if not is_obj(d):
        return '声音登记必须是对象'
    extra = [f for f in js_keys(d) if f not in AU_DEF_KEYS]
    if extra:
        return f'声音登记带有不支持的字段 {"、".join(extra[:4])}（不保存 URL、entry_index 或路径）'
    kind = _g(d, 'kind')
    if not has(AU_KIND, kind):
        return f'声音类别「{trunc(fmt_val(kind), 20)}」无效（只能是 bgm / se / voice）'
    if not au_name_ok(_g(d, 'name')):
        return '声音名称无效（只用文件名，不能是路径或网址）'
    if not full(RT_SOURCE_RE, _g(d, 'source')):
        return '声音来源 ID 无效'
    local = _g(d, 'local')
    if local is not MISSING and local is not True:
        return 'local 只能是 true（本地声音）或省略'
    if local is True:
        if d['source'] != AU_LOCAL_SRC or _g(d, 'archive') != 'local-' + kind:
            return f'本地声音的来源必须是 {AU_LOCAL_SRC}、档案必须是 local-{kind}'
    elif d['source'] == AU_LOCAL_SRC or _g(d, 'archive') not in AU_ARCHIVES[kind]:
        return f'{AU_KIND[kind]}的档案「{trunc(fmt_val(_g(d, "archive")), 30)}」不是已登记的档案（{" / ".join(AU_ARCHIVES[kind])}）'
    if not au_res_ok(_g(d, 'resource')):
        return '声音的资源 ID 无效（不能含路径分隔符、冒号或控制字符）'
    if not full(SHA256_RE, _g(d, 'sha256')):
        return '声音指纹必须是 64 位十六进制 SHA-256'
    if not (is_int(_g(d, 'size')) and d['size'] > 0):
        return '声音大小 size 必须是正整数'
    if _g(d, 'format') not in AU_FORMATS:
        return f'声音格式「{trunc(fmt_val(_g(d, "format")), 12)}」无效（ogg / wav / mp3 / flac）'
    if not (is_str(_g(d, 'mime')) and _AU_MIME_RE.fullmatch(d['mime'])):
        return '声音 mime 无效'
    return ''


def mv_res_ok(r):
    return (is_str(r) and 0 < len(r) <= 256 and _MV_RES_BAD_RE.search(r) is None and not r.startswith('/')
            and all(x and x not in ('.', '..') for x in r.split('/')))


def mv_ref_problem(m):
    if m is None:
        return ''
    if not is_obj(m):
        return '影片引用必须是 null 或 { source, resource, file_identity }'
    extra = [k for k in js_keys(m) if k not in MOVIE_REF_KEYS]
    if extra:
        return f'影片引用带有不支持的字段 {"、".join(extra[:4])}（不保存 URL 或路径）'
    if not full(RT_SOURCE_RE, _g(m, 'source')):
        return '影片的来源 ID 无效'
    if not mv_res_ok(_g(m, 'resource')):
        return '影片资源名无效（只能是登记游戏里的相对名称，不能是绝对路径、..、\\、冒号或网址）'
    if not full(MOVIE_ID_RE, _g(m, 'file_identity')):
        return '影片的文件标识 file_identity 必须是 64 位小写十六进制（文件属性标识，不是内容指纹）'
    return ''


def mv_dur_ok(v):
    return is_int(v) and MOVIE_DUR_MIN <= v <= MOVIE_DUR_MAX


def ed_dur_ok(v):
    return is_int(v) and ED_DUR_MIN <= v <= ED_DUR_MAX


def ns_name_ok(n):
    return is_str(n) and bool(n.strip()) and len(n) <= NS_NAME_MAX and '\0' not in n and '�' not in n


def rt_im_off(im):
    return is_obj(im) and is_int(_g(im, 'offset_x')) and is_int(_g(im, 'offset_y'))


def is_track_choice(b):
    return (is_obj(b) and b.get('kind') == 'choice' and isinstance(b.get('options'), list) and len(b['options']) > 0
            and all(is_obj(o) and isinstance(o.get('beats'), list) for o in b['options']))


# ---------------------------------------------------------------- 载入检查（checkProjectDoc 的移植）
def check_project_doc(doc, err0, warn, _meta=None):
    count = [0]
    fast_json = [True]
    mutated = [False]
    before_mutate = _meta.get('before_mutate') if _meta is not None else None

    def _will_mutate():
        if not mutated[0]:
            mutated[0] = True
            if before_mutate is not None:
                before_mutate(fast_json[0])

    def err(path, msg):
        count[0] += 1
        err0(path, msg)

    def R0():
        return count[0]

    if not is_obj(doc):
        err('', '顶层必须是 JSON 对象')
        return None
    schema = _g(doc, 'schema')
    if schema != PROJECT_SCHEMA:
        if not is_str(schema):
            err('schema', '缺少 schema 字段：这不是 FVP 剧本工坊的工程文件')
        elif schema.startswith('fvp-story-studio-project/'):
            err('schema', f'不支持的工程格式版本「{show(schema)}」：本工坊只能载入 {PROJECT_SCHEMA}')
        else:
            err('schema', f'未知的文件格式「{show(schema)}」：本工坊只能载入 {PROJECT_SCHEMA}')
        return None
    p = _g(doc, 'project')
    if not is_obj(p):
        err('project', '缺少 project 对象')
        return None
    original = p.get('originalHcb')
    if 'originalRecast' in p and (not original or not is_obj(p['originalRecast'])):
        err('project.originalRecast', '立绘替换需要有效的原作选段和角色对应表')
        return None
    if original is not None and not (
            is_obj(original) and is_str(original.get('path')) and original['path']
            and is_int(original.get('first')) and is_int(original.get('last'))
            and original['first'] <= original['last']):
        err('project.originalHcb', '原作脚本路径或选段范围无效')
        return None

    def _fmt_path(parts):
        out = 'project'
        for seg in parts:
            out += f'[{seg}]' if type(seg) is int else f'.{seg}'
        return out

    isfinite = math.isfinite
    data_url_match = _DATA_URL_RE.match

    def scan(v, parts, depth):
        if depth > 40:
            err(_fmt_path(parts), '嵌套层级过深')
            return
        tv = type(v)
        if tv is str:
            if ':' in v and data_url_match(v):
                err(_fmt_path(parts), '不支持在工程文件中嵌入图像或二进制数据（data: URL）；素材只按 ID 引用')
            elif len(v) * 2 > FILE_MAX_STR and _u16len(v) > FILE_MAX_STR:
                err(_fmt_path(parts), f'文字过长（{_u16len(v)} 字符，上限 {FILE_MAX_STR}）')
        elif tv is list:
            nd = depth + 1
            for i, x in enumerate(v):
                tx = type(x)
                if tx is str:
                    if nd > 40:
                        parts.append(i)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                    elif ':' in x and data_url_match(x):
                        parts.append(i)
                        err(_fmt_path(parts), '不支持在工程文件中嵌入图像或二进制数据（data: URL）；素材只按 ID 引用')
                        parts.pop()
                    elif len(x) * 2 > FILE_MAX_STR and _u16len(x) > FILE_MAX_STR:
                        parts.append(i)
                        err(_fmt_path(parts), f'文字过长（{_u16len(x)} 字符，上限 {FILE_MAX_STR}）')
                        parts.pop()
                elif tx is dict or tx is list:
                    parts.append(i)
                    scan(x, parts, nd)
                    parts.pop()
                elif tx is int or tx is bool or x is None:
                    if nd > 40:
                        parts.append(i)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                elif tx is float:
                    if fast_json[0] and (not isfinite(x) or str(x) != _js_num(x)):
                        fast_json[0] = False
                    if nd > 40:
                        parts.append(i)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                else:
                    fast_json[0] = False
                    if nd > 40:
                        parts.append(i)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
        elif tv is dict:
            nd = depth + 1
            keys = None
            for k in v:
                if type(k) is not str:
                    fast_json[0] = False
                elif k and '0' <= k[0] <= '9':
                    fast_json[0] = False
                    if keys is None:
                        keys = js_keys(v)
            if keys is not None:
                items = [(k, v[k]) for k in keys]
            else:
                items = v.items()
            for k, val in items:
                tx = type(val)
                if tx is str:
                    if nd > 40:
                        parts.append(k)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                    elif ':' in val and data_url_match(val):
                        parts.append(k)
                        err(_fmt_path(parts), '不支持在工程文件中嵌入图像或二进制数据（data: URL）；素材只按 ID 引用')
                        parts.pop()
                    elif len(val) * 2 > FILE_MAX_STR and _u16len(val) > FILE_MAX_STR:
                        parts.append(k)
                        err(_fmt_path(parts), f'文字过长（{_u16len(val)} 字符，上限 {FILE_MAX_STR}）')
                        parts.pop()
                elif tx is dict or tx is list:
                    parts.append(k)
                    scan(val, parts, nd)
                    parts.pop()
                elif tx is int or tx is bool or val is None:
                    if nd > 40:
                        parts.append(k)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                elif tx is float:
                    if fast_json[0] and (not isfinite(val) or str(val) != _js_num(val)):
                        fast_json[0] = False
                    if nd > 40:
                        parts.append(k)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
                else:
                    fast_json[0] = False
                    if nd > 40:
                        parts.append(k)
                        err(_fmt_path(parts), '嵌套层级过深')
                        parts.pop()
        elif tv is float:
            if fast_json[0] and (not isfinite(v) or str(v) != _js_num(v)):
                fast_json[0] = False
        elif tv is not int and tv is not bool and v is not None:
            fast_json[0] = False

    scan(p, [], 0)
    title = _g(p, 'title')
    if not is_str(title) or not title.strip():
        err('project.title', '缺少工程标题')
    if not has(GAMES, _g(p, 'source')):
        err('project.source', f'未知的母本「{show(_g(p, "source"))}」')

    # 外部来源（原作立绘）
    XS = {} if _g(p, 'externalSources') is MISSING else p['externalSources']
    if not is_obj(XS):
        err('project.externalSources', 'externalSources 必须是以来源 ID 为键的对象')
    else:
        for k in js_keys(XS):
            v, at = XS[k], f'project.externalSources["{trunc(k, 32)}"]'
            if not full(RT_SOURCE_RE, k):
                err(at, f'外部来源 ID「{show(k)}」无效（小写字母、数字、_、-）')
            if (not is_obj(v) or not is_str(_g(v, 'name')) or not v['name'].strip()
                    or (not nullish(_g(v, 'archive')) and not is_str(v['archive']))):
                err(at, '外部来源需要文字 name（与可选的 archive）')

    # 原作背景 / CG
    XG = {} if _g(p, 'externalGraphics') is MISSING else p['externalGraphics']
    xg_cat = {}
    if not is_obj(XG):
        err('project.externalGraphics', 'externalGraphics 必须是以素材 ID 为键的对象')
    else:
        for k in js_keys(XG):
            d, at, n0 = XG[k], f'project.externalGraphics["{trunc(k, 32)}"]', R0()
            if not full(ID_RE, k):
                err(at, f'原作素材 ID「{show(k)}」无效（只允许字母、数字、_、-）')
            elif k in BUILTIN_ASSETS:
                err(at, f'原作素材 ID「{k}」与内置示意图的 ID 相同，引用不明确')
            if not is_obj(d):
                err(at, '原作素材定义必须是对象')
                continue
            extra = [f for f in js_keys(d) if f not in GX_DEF_KEYS]
            if extra:
                err(at, f'原作素材定义带有不支持的字段 {"、".join(extra[:4])}（图像 URL 不保存，由已检查的字段重建）')
            src = _g(d, 'source')
            if not full(RT_SOURCE_RE, src):
                err(at + '.source', f'来源 ID「{show(src)}」无效')
            elif not is_obj(XS) or not has(XS, src):
                err(at + '.source', f'来源「{src}」没有在 externalSources 中定义（参照断开）')
            if not has(GX_KIND, _g(d, 'category')):
                err(at + '.category', f'类别「{show(_g(d, "category"))}」无效（只能是 background / cg）')
            if not gx_archive_ok(_g(d, 'archive')):
                err(at + '.archive', f'档案名「{show(_g(d, "archive"))}」无效（只能是档案文件名，不能是路径）')
            if not gx_res_ok(_g(d, 'resource')):
                err(at + '.resource', '缺少资源名（不能含路径分隔符或控制字符）')

            def pos_int(v):
                return is_int(v) and v > 0
            w, h = _g(d, 'width'), _g(d, 'height')
            if not pos_int(w) or not pos_int(h) or w > GX_MAX_SIDE or h > GX_MAX_SIDE:
                err(at, '缺少画布宽高（正整数 width / height）')
            fc = _g(d, 'frame_count')
            if not pos_int(fc) or fc > GX_MAX_FRAMES:
                err(at + '.frame_count', '帧数 frame_count 必须是正整数')
            fr = _g(d, 'frame')
            if not is_int(fr) or fr < 0 or (pos_int(fc) and fr >= fc):
                err(at + '.frame', f'帧序号「{show(fr)}」超出范围')
            if not full(SHA256_RE, _g(d, 'sha256')):
                err(at + '.sha256', '资源指纹必须是 64 位十六进制 SHA-256（payload_sha256）')
            ei = _g(d, 'entry_index')
            if not is_int(ei) or ei < 0:
                err(at + '.entry_index', '条目序号 entry_index 必须是 ≥0 的整数')
            cb = _g(d, 'category_basis')
            if cb is not MISSING and not (is_str(cb) and len(cb) <= 200):
                err(at + '.category_basis', '类别依据必须是文字')
            if not has(GX_FIT, _g(d, 'fit')):
                err(at + '.fit', '显示方式 fit 只能是 contain / cover')
            if R0() == n0 and has(GX_KIND, d['category']):
                xg_cat[k] = d['category']

    def bg_ref(i):
        return is_str(i) and ((i in BUILTIN_ASSETS and BUILTIN_ASSETS[i]['kind'] == 'bg') or xg_cat.get(i) == 'background')

    def cg_ref(i):
        return is_str(i) and ((i in BUILTIN_ASSETS and BUILTIN_ASSETS[i]['kind'] == 'cg') or xg_cat.get(i) == 'cg')

    body_ext, body_local = {}, set()

    def check_ext_body(b, bt):
        x = b['ext']
        if _g(b, 'game') != EXT_GAME:
            err(bt + '.game', f'原作立绘身体的 game 必须是「{EXT_GAME}」')
        if _g(b, 'ev') != 'native':
            err(bt + '.ev', '原作立绘身体的尺寸依据必须是 native（后端原生尺寸证据）')
        if not is_obj(x):
            err(bt + '.ext', '原作立绘的来源引用必须是对象')
            return
        xs = _g(x, 'source')
        if not full(RT_SOURCE_RE, xs):
            err(bt + '.ext.source', f'来源 ID「{show(xs)}」无效')
        elif not is_obj(XS) or not has(XS, xs):
            err(bt + '.ext.source', f'来源「{xs}」没有在 externalSources 中定义（参照断开）')
        xb = _g(x, 'body')
        if not is_str(xb) or not xb.strip() or len(xb) > 200:
            err(bt + '.ext.body', '缺少原作资源名')
        if not full(SHA256_RE, _g(x, 'sha256')):
            err(bt + '.ext.sha256', '身体指纹必须是 64 位十六进制 SHA-256')
        im = _g(x, 'image')
        if not is_obj(im) or not (is_int(_g(im, 'width')) and im['width'] > 0) or not (is_int(_g(im, 'height')) and im['height'] > 0):
            err(bt + '.ext.image', '缺少画布宽高（正整数 width / height）')
        elif (_g(im, 'offset_x') is not MISSING or _g(im, 'offset_y') is not MISSING) and not rt_im_off(im):
            err(bt + '.ext.image', '画布偏移 offset_x / offset_y 必须同时是整数（旧文件可以没有）')
        n = _g(x, 'native')
        if not is_obj(n) or _g(n, 'schema') != NATIVE_SIZE_CONTRACT:
            err(bt + '.ext.native', f'原生尺寸证据必须是 schema 为 {NATIVE_SIZE_CONTRACT} 的对象')
            return
        if _g(n, 'body') != xb or _g(n, 'body_sha256') != _g(x, 'sha256'):
            err(bt + '.ext.native', '原生尺寸证据的身体 / 指纹与来源引用不一致')
        nh = _g(n, 'height')
        if not is_int(nh) or nh <= 0:
            err(bt + '.ext.native.height', '原生尺寸证据缺少高度')
        elif is_obj(_g(b, 'src')) and not num_eq(_g(b['src'], 'height'), nh):
            err(bt + '.src.height', f'来源高度 {show(_g(b["src"], "height"))} 与原生尺寸证据 {nh} 不一致（作者调整应写在角色实例的 ov 中）')
        if _g(n, 'uses_face_matching') is not False or _g(n, 'uses_story_camera') is not False:
            err(bt + '.ext.native', '原生尺寸证据必须是不按脸对齐、不含剧情镜头的导入尺寸')
        body_ext[b['id']] = x

    # 角色与立绘身体
    cast_ids, body_owner = set(), {}
    cast = _g(p, 'cast')
    if not isinstance(cast, list):
        err('project.cast', '角色列表必须是数组（还没有角色时为 []）')
    else:
        for i, c in enumerate(cast):
            at = f'project.cast[{i}]'
            if not is_obj(c):
                err(at, '角色必须是对象')
                continue
            cid = _g(c, 'id')
            if not full(ID_RE, cid):
                err(at + '.id', f'角色 ID「{show(cid)}」无效（只允许字母、数字、_、-）')
                continue
            if cid in cast_ids:
                err(at + '.id', f'角色 ID「{cid}」重复')
            elif cid in SPEAKER_FIXED:
                err(at + '.id', f'角色 ID「{cid}」与保留的说话人冲突')
            cast_ids.add(cid)
            nm = _g(c, 'name')
            if not is_str(nm) or not nm.strip():
                err(at + '.name', '角色缺少名称')
            for f in ('color', 'hair', 'eye'):
                if not full(COLOR_RE, _g(c, f)):
                    err(f'{at}.{f}', '颜色必须是 #RRGGBB 形式')
            if not nullish(_g(c, 'ribbon')) and not full(COLOR_RE, c['ribbon']):
                err(at + '.ribbon', '颜色必须是 #RRGGBB 形式')
            r = _g(c, 'nativeSpeaker')
            if r is not MISSING:
                rt = at + '.nativeSpeaker'
                if not is_obj(r):
                    err(rt, 'nativeSpeaker 必须是对象（没有关联原作人物时省略该字段）')
                else:
                    extra = [f for f in js_keys(r) if f not in NS_KEYS]
                    if extra:
                        err(rt, f'原作人物引用带有不支持的字段 {"、".join(extra[:4])}（只保存 schema / source / name / identity_sha256，不保存路径、头像地址或图像）')
                    if _g(r, 'schema') != NS_SCHEMA:
                        err(rt + '.schema', f'原作人物引用的 schema 必须是 {NS_SCHEMA}')
                    if not full(RT_SOURCE_RE, _g(r, 'source')):
                        err(rt + '.source', f'来源 ID「{show(_g(r, "source"))}」无效')
                    if not ns_name_ok(_g(r, 'name')):
                        err(rt + '.name', f'原作人物名字必须是 1～{NS_NAME_MAX} 字的文字')
                    if not full(NS_SHA_RE, _g(r, 'identity_sha256')):
                        err(rt + '.identity_sha256', '人物资料标记必须是 64 位小写十六进制')
            bodies = _g(c, 'bodies')
            if not isinstance(bodies, list) or not bodies:
                err(at + '.bodies', '每个角色至少需要一套立绘身体')
                continue
            for j, b in enumerate(bodies):
                bt = f'{at}.bodies[{j}]'
                if not is_obj(b):
                    err(bt, '身体必须是对象')
                    continue
                bid = _g(b, 'id')
                if not full(ID_RE, bid):
                    err(bt + '.id', f'身体 ID「{show(bid)}」无效')
                    continue
                if bid in body_owner:
                    err(bt + '.id', f'身体 ID「{bid}」重复（已属于角色「{body_owner[bid]}」）')
                else:
                    body_owner[bid] = cid
                for f in ('label', 'res', 'archive'):
                    if not is_str(_g(b, f)):
                        err(f'{bt}.{f}', f'缺少文字字段 {f}')
                if _g(b, 'local') is not MISSING:
                    for f, m in local_problems(b):
                        err(f'{bt}.{f}', m)
                    body_local.add(bid)
                elif _g(b, 'ext') is not MISSING:
                    check_ext_body(b, bt)
                else:
                    if not has(GAMES, _g(b, 'game')):
                        err(bt + '.game', f'未知的来源作品「{show(_g(b, "game"))}」')
                    if _g(b, 'ev') == 'native':
                        err(bt + '.ev', '尺寸依据 native 只能用于带后端原生尺寸证据的原作立绘身体')
                    if _g(b, 'ev') == LP_EV:
                        err(bt + '.ev', f'尺寸依据 {LP_EV} 只能用于本地 PNG 立绘身体')
                if not has(EVIDENCE, _g(b, 'ev')):
                    err(bt + '.ev', f'未知的尺寸依据「{show(_g(b, "ev"))}」')
                ex = _g(b, 'exprs')
                if not is_int(ex) or ex < 1:
                    err(bt + '.exprs', '表情帧数必须是 ≥1 的整数')
                src = _g(b, 'src')
                if not is_obj(src) or not all(is_num(_g(src, f)) for f in SRC_FIELDS):
                    err(bt + '.src', '来源尺寸需要数值 bottomY、height、depth')
                if not nullish(_g(b, 'tint')) and not full(COLOR_RE, b['tint']):
                    err(bt + '.tint', '颜色必须是 #RRGGBB 形式')

    # 路线标记
    VARS = {} if _g(p, 'variables') is MISSING else p['variables']
    var_type = {}
    if not is_obj(VARS):
        err('project.variables', 'variables 必须是以标记 ID 为键的对象')
    else:
        ks = js_keys(VARS)
        if len(ks) > VAR_LIMIT:
            err('project.variables', f'路线标记最多 {VAR_LIMIT} 项（现在 {len(ks)} 项）')
        for k in ks:
            v, at, n0 = VARS[k], f'project.variables["{trunc(k, 32)}"]', R0()
            if not full(VAR_ID_RE, k):
                err(at, f'路线标记 ID「{show(k)}」无效（字母、数字、_，不以数字开头）')
            if not is_obj(v):
                err(at, '路线标记必须是对象')
                continue
            extra = [f for f in js_keys(v) if f not in ('name', 'type', 'initial')]
            if extra:
                err(at, f'路线标记带有不支持的字段 {"、".join(extra[:4])}')
            vn = _g(v, 'name')
            if not is_str(vn) or not vn.strip() or len(vn) > 40:
                err(at + '.name', '路线标记需要名称（40 字以内）')
            if not has(VAR_TYPE, _g(v, 'type')):
                err(at + '.type', '类型只能是 bool（开关）或 int（整数）')
            elif not var_val_ok(v['type'], _g(v, 'initial')):
                err(at + '.initial', '开关的初始值只能是 true / false' if v['type'] == 'bool' else f'整数的初始值必须是 {VAR_INT_MIN}～{VAR_INT_MAX} 的整数')
            if R0() == n0:
                var_type[k] = v['type']

    # 声音登记
    AUD = {} if _g(p, 'audioAssets') is MISSING else p['audioAssets']
    au_kind = {}
    if not is_obj(AUD):
        err('project.audioAssets', 'audioAssets 必须是以声音 ID 为键的对象')
    else:
        for k in js_keys(AUD):
            at = f'project.audioAssets["{trunc(k, 32)}"]'
            if not full(ID_RE, k):
                err(at, f'声音 ID「{show(k)}」无效（只允许字母、数字、_、-）')
                continue
            why = au_def_problem(AUD[k])
            if why:
                err(at, why)
            else:
                au_kind[k] = AUD[k]['kind']

    def check_effects(fx, t):
        if fx is MISSING:
            return
        if not isinstance(fx, list):
            err(t, 'effects 必须是数组')
            return
        for i, e in enumerate(fx):
            et = f'{t}[{i}]'
            if not is_obj(e) or any(f not in ('variable', 'op', 'value') for f in e):
                err(et, '路线标记的变化只能有 variable / op / value')
                continue
            ty = var_type.get(e['variable']) if is_str(_g(e, 'variable')) else None
            if not ty:
                err(et + '.variable', f'路线标记「{show(_g(e, "variable"))}」不存在（参照断开）')
                continue
            if not has(FX_OP, _g(e, 'op')):
                err(et + '.op', 'op 只能是 set（设为）或 add（增减）')
            elif ty == 'bool' and e['op'] == 'add':
                err(et + '.op', '开关不能增减，只能设为 true / false')
            if not var_val_ok(ty, _g(e, 'value')):
                err(et + '.value', '开关的值只能是 true / false' if ty == 'bool' else f'整数的值必须是 {VAR_INT_MIN}～{VAR_INT_MAX} 的整数')

    # 章节
    S = p['scenes'] if is_obj(_g(p, 'scenes')) else None
    if S is None:
        err('project.scenes', 'scenes 必须是以场景 ID 为键的对象')
    ch_ids, home = set(), {}
    chapters = _g(p, 'chapters')
    if not isinstance(chapters, list) or not chapters:
        err('project.chapters', '至少需要一个章节')
    else:
        for i, ch in enumerate(chapters):
            at = f'project.chapters[{i}]'
            if not is_obj(ch):
                err(at, '章节必须是对象')
                continue
            chid = _g(ch, 'id')
            if not full(ID_RE, chid):
                err(at + '.id', f'章节 ID「{show(chid)}」无效')
                continue
            if chid in ch_ids:
                err(at + '.id', f'章节 ID「{chid}」重复')
            ch_ids.add(chid)
            ct = _g(ch, 'title')
            if not is_str(ct) or not ct.strip():
                err(at + '.title', '章节缺少标题')
            if not nullish(_g(ch, 'note')) and not is_str(ch['note']):
                err(at + '.note', '章节说明必须是文字')
            if not nullish(_g(ch, 'test')) and not isinstance(ch['test'], bool):
                err(at + '.test', 'test 必须是 true / false')
            sl = _g(ch, 'scenes')
            if not isinstance(sl, list) or not sl:
                err(at + '.scenes', '章节至少需要一个场景')
                continue
            for k, sid in enumerate(sl):
                st = f'{at}.scenes[{k}]'
                if not is_str(sid):
                    err(st, f'场景引用必须是场景 ID，不能是 {show(sid)}（不按序号推测场景）')
                    continue
                if sid in home:
                    err(st, f'场景「{trunc(sid, 40)}」在本章出现两次，顺序去向不明确' if home[sid] == chid
                        else f'场景「{trunc(sid, 40)}」同时属于章节「{home[sid]}」和「{chid}」，归属与顺序去向不明确')
                    continue
                home[sid] = chid
                if S is not None and sid not in S:
                    err(st, f'引用的场景「{trunc(sid, 40)}」不存在（参照断开）')

    # 场景
    beat_ids, act_ids, track_ids = set(), set(), set()
    max_serial = 0

    def speaker_ok(sp):
        return is_str(sp) and (sp in SPEAKER_FIXED or sp in cast_ids)

    def check_action(a, t, keys):
        if not is_obj(a):
            err(t, '动作必须是对象')
            return
        aid = _g(a, 'id')
        if not full(ID_RE, aid):
            err(t + '.id', f'动作 ID「{show(aid)}」无效')
        elif aid in act_ids:
            err(t + '.id', f'动作 ID「{aid}」重复')
        else:
            act_ids.add(aid)
        dur, curve = _g(a, 'dur'), _g(a, 'curve')
        if not is_num(dur) or dur < 0:
            err(t + '.dur', '时长必须是 ≥0 的数值')
        if not num_eq(curve, 2) and not num_eq(curve, 3) and not (
                original and a.get('originalCgFrame') is not None and a.get('type') == 'cgxf' and num_eq(curve, 4)):
            err(t + '.curve', '节奏 curve 只能是 2 或 3')
        q = _g(a, 'p')
        if not is_obj(q):
            err(t + '.p', '缺少动作参数 p')
            return
        target, typ = _g(a, 'target'), _g(a, 'type')
        if target == 'audio':
            if 'resourceFadeMs' in a and not (
                    original and typ == 'se' and q.get('op') == 'stop' and is_obj(a['resourceFadeMs'])
                    and all(is_int(ms) and 0 <= ms <= AU_DUR_MAX for ms in a['resourceFadeMs'].values())):
                err(t, '分素材淡出时间无效')
            if typ not in ('bgm', 'se'):
                err(t + '.type', f'声音的动作类型只能是 bgm / se，不能是「{show(typ)}」')
                return
            fi = typ == 'bgm' and has(q, 'fadeInMs')
            if len(q) != len(AU_P_KEYS) + (1 if fi else 0) or any(not has(q, f) for f in AU_P_KEYS):
                err(t + '.p', f'声音动作的参数只能是 op / asset / volume / loop{"（音乐另可有 fadeInMs）" if typ == "bgm" else ""}')
            op, asset = _g(q, 'op'), _g(q, 'asset')
            if op not in AU_OPS[typ]:
                err(t + '.p.op', f'{AU_KIND[typ]}的 op 只能是 {" / ".join(AU_OPS[typ])}')
            elif not au_plays(q) and asset is not None:
                err(t + '.p.asset', f'{AU_OP[op]}时 asset 必须是 null')
            elif au_plays(q) and not (is_str(asset) and asset in au_kind):
                err(t + '.p.asset', f'声音「{show(asset)}」不在 audioAssets 中（参照断开）')
            elif au_plays(q) and au_kind[asset] != typ:
                err(t + '.p.asset', f'声音「{asset}」是{AU_KIND[au_kind[asset]]}，不能用来播放{AU_KIND[typ]}')
            if not au_vol_ok(_g(q, 'volume')):
                err(t + '.p.volume', '音量 volume 必须是 0～100 的整数')
            loop = _g(q, 'loop')
            if not isinstance(loop, bool):
                err(t + '.p.loop', 'loop 必须是 true / false')
            elif loop and not au_plays(q):
                err(t + '.p.loop', '只有播放 / 重新播放可以循环')
            fim = _g(q, 'fadeInMs')
            if fi and (not is_int(fim) or fim < 0 or fim > AU_DUR_MAX):
                err(t + '.p.fadeInMs', f'新曲淡入 fadeInMs 必须是 0～{AU_DUR_MAX} 的整数 ms')
            elif fi and fim and not au_plays(q):
                err(t + '.p.fadeInMs', '只有播放 / 重新播放音乐可以设新曲淡入')
            audio_max = ORIGINAL_AUDIO_MAX if original and 'originalAudioFade' in a else AU_DUR_MAX
            if not is_int(dur) or dur < 0 or dur > audio_max:
                err(t + '.dur', f'声音的切换 / 停止时间必须是 0～{audio_max} 的整数 ms')
            elif op == 'keep' and not num_eq(dur, 0):
                err(t + '.dur', '保持音乐不发指令，dur 必须是 0')
            if not num_eq(curve, 3):
                err(t + '.curve', '声音动作的 curve 必须是 3')
            return

        def num(*fs):
            for f in fs:
                if not is_num(_g(q, f)):
                    err(f'{t}.p.{f}', f'参数 {f} 必须是数值')

        if target == 'camera':
            if typ != 'camera':
                err(t + '.type', f'镜头的动作类型只能是 camera，不能是「{show(typ)}」')
            else:
                num('cx', 'cy', 'zoom')
                if _g(q, 'introFrom') is not MISSING:         # 第三十四阶段：持续镜头（同正式网页的检查）
                    f, z = q['introFrom'], _g(q, 'zoom')
                    if (not is_obj(f) or set(js_keys(f)) != {'cx', 'cy', 'zoom'} or not all(is_num(f[k]) for k in ('cx', 'cy', 'zoom'))
                            or not (f['zoom'] > 0 and is_num(z) and z > 0)):
                        err(t + '.p.introFrom', '持续镜头需要起点 cx、cy、zoom，起点和终点的取景倍率都须大于 0')
                    if not is_int(_g(a, 'dur')) or a['dur'] < INTRO_CAMERA_LOAD_MIN_MS or a['dur'] > INTRO_CAMERA_MAX_MS:
                        err(t + '.dur', f'持续镜头时长须为 {INTRO_CAMERA_MIN_MS}～{INTRO_CAMERA_MAX_MS} 毫秒')
                    elif a['dur'] < INTRO_CAMERA_MIN_MS:     # 旧值：照常载入、不自动改
                        warn(t + '.dur', f'持续镜头时长 {a["dur"]} ms 低于 {INTRO_CAMERA_MIN_MS}（旧值，照常载入、没有自动修改）；'
                                         f'生成测试副本需要 {INTRO_CAMERA_MIN_MS}～{INTRO_CAMERA_MAX_MS} 毫秒')
            return
        if target == 'cgview':
            if typ != 'cgxf':
                err(t + '.type', f'CG 构图的动作类型只能是 cgxf，不能是「{show(typ)}」')
                return
            num('x', 'y', 's')
            s = _g(q, 's')
            if is_num(s) and (s < 10 or s > 1000):
                err(t + '.p.s', 'CG 局部缩放 s 必须在 10～1000（%）之间')
            return
        if target == 'stage':
            if typ == 'bg':
                if 'originalBgPlane' in q and not bg_plane_ok(q['originalBgPlane']):
                    err(t + '.p.originalBgPlane', '原作背景取景参数无效')
                if not bg_ref(_g(q, 'bg')):
                    err(t + '.p.bg', f'背景「{show(_g(q, "bg"))}」不存在或不是背景（参照断开）')
            elif typ == 'bgblur':
                am = _g(q, 'amount')
                if not is_num(am) or am < 0 or am > 100:
                    err(t + '.p.amount', '背景模糊强度 amount 必须是 0～100 的数值')
                elif len(q) != 1:
                    err(t + '.p', '背景模糊只有参数 amount')
            elif typ == 'cg':
                if not cg_ref(_g(q, 'cg')):
                    err(t + '.p.cg', f'CG「{show(_g(q, "cg"))}」不存在或不是 CG（参照断开）')
            elif typ == 'cgexit':
                if _g(q, 'color') not in ('white', 'black'):
                    err(t + '.p.color', 'CG 退场颜色只能是 white / black')
            elif typ == 'stageFx':
                if not stage_fx_ok(q, original) or ('originalShake' in a and
                        (q.get('effect') != 'shake' or dur != 4*q.get('cycles', 0)*q.get('stepMs', 0))):
                    err(t, '原作画面特效与图像不匹配')
            elif typ == 'particle':           # 第二十六阶段：形状同后端 gui_particle.event_values（targetId→target_id）
                if len(q) != len(PT_P_KEYS) or any(not has(q, f) for f in PT_P_KEYS):
                    err(t + '.p', '粒子动作的参数只能是 op / preset / targetId')
                op, pr, tg = _g(q, 'op'), _g(q, 'preset'), _g(q, 'targetId')
                if op not in PT_OPS:
                    err(t + '.p.op', '粒子的 op 只能是 start / stop')
                elif op == 'start' and not (is_int(pr) and PT_I32[0] <= pr <= PT_I32[1]):
                    err(t + '.p.preset', '开始粒子时 preset 必须是 32 位整数（原作预设编号）')
                elif op == 'stop' and pr is not None:
                    err(t + '.p.preset', '停止粒子时 preset 必须是 null')
                if not (is_str(tg) and 0 < len(tg) <= 128):
                    err(t + '.p.targetId', '粒子的 targetId 必须是输出目标的 ID')
                if not (is_int(dur) and dur == 0):
                    err(t + '.dur', '粒子动作的 dur 必须是 0')
                if not num_eq(curve, 2):
                    err(t + '.curve', '粒子动作的 curve 必须是 2')
            else:
                err(t + '.type', f'背景 / CG 不支持动作类型「{show(typ)}」')
            return
        if not is_str(target) or target not in keys:
            err(t + '.target', f'动作对象「{show(target)}」不是本场景的角色（参照断开）')
            return
        if typ == 'tint' and original:
            if not (is_int(a.get('originalActorColor')) and dur == 0 and
                    all(is_int(q.get(k)) and 0 <= q[k] <= 200 for k in 'rgb')):
                err(t, '原作立绘调色须是 0～200 的整数百分比')
            return
        if typ == 'actorFx' and original:
            if not actor_fx_ok(q, original):
                err(t, '原作角色特效与图像不匹配')
            return
        if typ not in ACTOR_TYPES:
            err(t + '.type', f'角色不支持动作类型「{show(typ)}」')
            return
        if typ in ('enter', 'exit'):
            if 'nativeBaseHeight' in a and not (original and typ == 'enter' and is_num(a['nativeBaseHeight'])
                                                and 0 < a['nativeBaseHeight'] <= 30000):
                err(t, '原作入场尺寸无效')
            if 'nativeSlide' in a and not (original and is_num(a['nativeSlide']) and a['nativeSlide'] >= 0):
                err(t, '原作立绘滑动距离无效')
            if 'nativeOffset' in a and not (original and isinstance(a['nativeOffset'], dict)
                                            and set(a['nativeOffset']) == {'x', 'y', 'z'}
                                            and all(is_num(v) for v in a['nativeOffset'].values())):
                err(t, '原作立绘位移无效')
            if 'nativeMode' in a and not (original and is_int(a['nativeMode']) and a['nativeMode'] in (1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15)):
                err(t, '原作入退场方式无效')
            if not has(ENTER_LABEL, _g(q, 'preset')):
                err(t + '.p.preset', f'未知的方式「{show(_g(q, "preset"))}」')
        elif typ == 'move':
            x, y, segs = _g(q, 'x'), _g(q, 'y'), _g(q, 'segments')
            if segs is not MISSING or (x is None and y is None):
                if x is not None or y is not None:
                    err(t + '.p', '分段移动（segments）的 x 和 y 必须都为 null')
                if not isinstance(segs, list) or not segs:
                    err(t + '.p.segments', '分段移动的 segments 必须是非空数组')
                else:
                    seg_dur_ok, seg_total = True, 0.0
                    for si, s in enumerate(segs):
                        st = f'{t}.p.segments[{si}]'
                        if not is_obj(s):
                            err(st, '分段项必须是对象')
                            seg_dur_ok = False
                            continue
                        if not is_num(_g(s, 'dx')):
                            err(st + '.dx', '分段位移 dx 必须是数值')
                        if not is_num(_g(s, 'dy')):
                            err(st + '.dy', '分段位移 dy 必须是数值')
                        sd = _g(s, 'dur')
                        if not is_num(sd) or sd < 0:
                            err(st + '.dur', '分段时长 dur 必须是 ≥0 的数值')
                            seg_dur_ok = False
                        else:
                            seg_total += float(sd)
                        sc_c = _g(s, 'curve')
                        if not num_eq(sc_c, 2) and not num_eq(sc_c, 3):
                            err(st + '.curve', '分段缓动 curve 只能是 2 或 3')
                    if seg_dur_ok and is_num(dur) and abs(float(dur) - seg_total) > 1e-6:
                        err(t + '.dur', f'分段移动的外层时长 dur 必须等于各段时长之和（{fmt_seg_num(seg_total)}）')
            else:
                num('x')
                if y is not None and not is_num(y):
                    err(t + '.p.y', '参数 y 必须是数值或 null（保持高度）')
        elif typ == 'fade':
            num('alpha')
        elif typ == 'scale':
            num('sx', 'sy')
        elif typ == 'depth':
            num('z')
        elif typ == 'tilt':
            num('r')
        elif typ == 'sway':
            if len(q) != len(SWAY_P_KEYS) or any(not has(q, f) for f in SWAY_P_KEYS):
                err(t + '.p', '持续运动的参数只能是 axis / dir / amp / periodMs / stopBeat')
            axis = _g(q, 'axis')
            X = SWAY_AX.get(axis) if is_str(axis) else None
            if not X:
                err(t + '.p.axis', '持续运动的 axis 只能是 r（左右摇摆）或 y（上下往返）')
            else:
                if _g(q, 'dir') not in X['dirs']:
                    err(t + '.p.dir', f'方向 dir 只能是 {" / ".join(X["dirs"])}')
                amp = _g(q, 'amp')
                if not is_int(amp) or amp < X['amp'][0] or amp > X['amp'][1]:
                    err(t + '.p.amp', f'幅度 amp 必须是 {X["amp"][0]}～{X["amp"][1]} 的整数（{"度" if axis == "r" else "编辑画面像素"}）')
            pm = _g(q, 'periodMs')
            if not is_int(pm) or pm < SWAY_PERIOD[0] or pm > SWAY_PERIOD[1] or pm % 4:
                err(t + '.p.periodMs', f'一次往复 periodMs 必须是 {SWAY_PERIOD[0]}～{SWAY_PERIOD[1]} 的 4 的倍数（毫秒）')
            sb = _g(q, 'stopBeat')
            if not (sb == '' or full(ID_RE, sb)):
                err(t + '.p.stopBeat', '停止节拍 stopBeat 必须是节拍 ID（还没选时为空）')
            if not num_eq(dur, 0):
                err(t + '.dur', '持续运动的 dur 必须是 0（只是开始，停在指定的节拍）')
        elif typ == 'nod':
            # 点头：其他字段（含 p 里未知的字段）照原样保留，由场景检查指出；这里只检查格式本身
            u, tm, amp = _g(q, 'unit'), _g(q, 'timing'), _g(q, 'amp')
            if u is not MISSING and u not in NOD_UNITS:
                err(t + '.p.unit', '点头的幅度单位 unit 只能是 script（原作脚本单位）或 pixels（编辑像素）；不写＝旧写法的编辑像素')
            if tm is not MISSING and tm not in NOD_TIMINGS:
                err(t + '.p.timing', '点头的时长方式 timing 只能是 original（原作时长）或 fixed（固定时长）；不写＝固定时长')
            if not is_num(amp) or amp < NOD_AMP[0] or amp > NOD_AMP[1] or (u == 'script' and not is_int(amp)):
                err(t + '.p.amp', f'点头幅度 amp 必须是 {NOD_AMP[0]}～{NOD_AMP[1]}' + ('的整数（原作脚本单位）' if u == 'script' else '（编辑画面像素）'))
            if not is_int(dur) or dur < NOD_DUR[0] or dur > NOD_DUR[1] or dur % 2:
                err(t + '.dur', f'点头的总时长 dur 必须是 {NOD_DUR[0]}～{NOD_DUR[1]} 的偶数毫秒（下点与回位各一半）')
            elif tm == 'original' and not num_eq(dur, NOD_ORIG_DUR):
                err(t + '.dur', f'原作时长（timing＝original）的 dur 必须是 {NOD_ORIG_DUR}（每程 225 / 250 ms 由游戏开始时选）')
        elif typ == 'expr':
            e = _g(q, 'expr')
            if not is_int(e) or e < 0:
                err(t + '.p.expr', '表情必须是 ≥0 的整数')
        elif typ == 'swap':
            body = _g(q, 'body')
            if not (is_str(body) and body in body_owner):
                err(t + '.p.body', f'换装目标身体「{show(body)}」不存在（参照断开）')
            elif body_owner[body] != keys.get(target):
                err(t + '.p.body', f'换装目标身体「{body}」不属于该角色')
            if _g(q, 'policy') not in ('keep', 'source'):
                err(t + '.p.policy', '尺寸方针只能是 keep（保持当前缩放倍率）或 source（采用新身体的来源尺寸）')
            if has(q, 'expr') and (not is_int(q['expr']) or q['expr'] < 0):
                err(t + '.p.expr', '换装的开始表情 expr 必须是 ≥0 的整数（不写＝新身体的第 0 帧）')

    if S is not None:
        for key in js_keys(S):
            sc, at = S[key], f'scenes["{trunc(key, 40)}"]'
            m = SCENE_ID_RE.fullmatch(key)
            if not m:
                err(at, f'场景 ID「{show(key)}」格式不对（应为 story-scene-NNNN）')
                continue
            max_serial = max(max_serial, int(m.group(1)))
            if not is_obj(sc):
                err(at, '场景必须是对象')
                continue
            if _g(sc, 'id') != key:
                err(at + '.id', f'场景内的 id「{show(_g(sc, "id"))}」与键「{key}」不一致')
            if key not in home:
                err(at, f'场景「{key}」不属于任何章节（孤立场景，载入后无法打开）')
            if not is_str(_g(sc, 'title')):
                err(at + '.title', '场景缺少标题')
            an = _g(sc, 'anchor')
            if an is not None and not (is_obj(an) and is_int(_g(an, 'line')) and an['line'] >= 1 and has(TIMING_LABEL, _g(an, 'timing'))):
                err(at + '.anchor', '挂接点必须是 null 或 { line: 正整数, timing: "before" | "after" }')
            setup = _g(sc, 'setup')
            if not is_obj(setup):
                err(at + '.setup', '缺少开场布置')
            else:
                if _g(setup, 'bg') is not None and not bg_ref(_g(setup, 'bg')):
                    err(at + '.setup.bg', f'背景「{show(_g(setup, "bg"))}」不存在或不是背景（参照断开）')
                if _g(setup, 'cg') is not None and not cg_ref(_g(setup, 'cg')):
                    err(at + '.setup.cg', f'CG「{show(_g(setup, "cg"))}」不存在或不是 CG（参照断开）')
            if is_obj(setup) and 'originalCgView' in setup:
                frame = setup['originalCgView']
                if not (original and is_obj(frame) and all(is_num(frame.get(k)) for k in ('x', 'y', 's'))
                        and 10 <= frame['s'] <= 1000):
                    err(at + '.setup.originalCgView', '选段起始 CG 构图无效')
            if is_obj(setup) and 'originalBgPlane' in setup and not bg_plane_ok(setup['originalBgPlane']):
                err(at + '.setup.originalBgPlane', '选段起始背景取景参数无效')
            if is_obj(setup) and 'originalCamera' in setup:
                camera = setup['originalCamera']
                if not (original and is_obj(camera) and all(is_num(camera.get(k)) for k in ('cx', 'cy', 'zoom'))
                        and camera['zoom'] > 0):
                    err(at + '.setup.originalCamera', '选段起始镜头无效')
            if is_obj(setup) and 'stageFx' in setup:
                effects = setup['stageFx']
                if not is_obj(effects) or not all(stage_fx_ok(q, original) and q['op'] == 'start'
                                                  and k == q['effect'] for k, q in effects.items()):
                    err(at + '.setup.stageFx', '开场画面特效无效')
            if is_obj(setup) and 'originalFill' in setup and not re.fullmatch(r'#[0-9a-fA-F]{6}', str(setup['originalFill'])):
                err(at + '.setup.originalFill', '原作底色无效')
            if is_obj(setup) and 'originalTints' in setup:
                tints = setup['originalTints']
                if not (is_obj(tints) and all(isinstance(v, list) and len(v) == 3 and
                        all(is_int(c) and 0 <= c <= 200 for c in v) for v in tints.values())):
                    err(at + '.setup.originalTints', '开场立绘调色无效')
            if is_obj(setup) and 'actorFx' in setup:
                fx = setup['actorFx']
                if not (is_obj(original) and is_obj(fx) and is_str(fx.get('target'))
                        and actor_fx_ok(fx.get('p'), original) and fx['p']['op'] == 'start'):
                    err(at + '.setup.actorFx', '开场角色特效无效')
            keys = {}
            actors = _g(sc, 'actors')
            if not isinstance(actors, list):
                err(at + '.actors', 'actors 必须是数组')
            else:
                for i, a in enumerate(actors):
                    t = f'{at}.actors[{i}]'
                    if not is_obj(a):
                        err(t, '角色实例必须是对象')
                        continue
                    ak = _g(a, 'key')
                    if not full(ID_RE, ak) or ak in ('camera', 'stage', 'cgview', 'audio'):
                        err(t + '.key', f'角色实例键「{show(ak)}」无效（camera / stage / cgview / audio 为保留字）')
                        continue
                    if ak in keys:
                        err(t + '.key', f'角色实例键「{ak}」在本场景重复')
                    keys[ak] = _g(a, 'char')
                    ach, abody = _g(a, 'char'), _g(a, 'body')
                    if not (is_str(ach) and ach in cast_ids):
                        err(t + '.char', f'角色「{show(ach)}」不存在（参照断开）')
                    if not (is_str(abody) and abody in body_owner):
                        err(t + '.body', f'立绘身体「{show(abody)}」不存在（参照断开）')
                    elif body_owner[abody] != ach:
                        err(t + '.body', f'立绘身体「{abody}」属于角色「{body_owner[abody]}」，不是「{show(ach)}」')
                    if not is_num(_g(a, 'x')):
                        err(t + '.x', '作者坐标 x 必须是数值')
                    ae = _g(a, 'expr')
                    if not is_int(ae) or ae < 0:
                        err(t + '.expr', '表情必须是 ≥0 的整数')
                    if not isinstance(_g(a, 'atStart'), bool):
                        err(t + '.atStart', 'atStart 必须是 true / false')
                    if not isinstance(_g(a, 'lock'), bool):
                        err(t + '.lock', 'lock 必须是 true / false')
                    ov = _g(a, 'ov')
                    if not is_obj(ov) or any(f not in SRC_FIELDS or not is_num(ov[f]) for f in ov):
                        err(t + '.ov', '手动尺寸 ov 只能包含数值 bottomY / height / depth')
                    if _g(a, 'displayEvidence') is MISSING:
                        _will_mutate()
                        a['displayEvidence'] = None
                    elif a['displayEvidence'] is not None and not is_obj(a['displayEvidence']):
                        err(t + '.displayEvidence', '原作显示尺寸证据必须是 null 或对象')
                    if _g(a, 'nativeSize') is MISSING:
                        _will_mutate()
                        a['nativeSize'] = None
                    elif a['nativeSize'] is not None and not (is_obj(a['nativeSize']) and _g(a['nativeSize'], 'contract') == NATIVE_SIZE_CONTRACT):
                        err(t + '.nativeSize', f'原生尺寸证据必须是 null 或 contract 为 {NATIVE_SIZE_CONTRACT} 的对象')
                    elif a['nativeSize'] is not None and is_str(abody) and abody in body_local:
                        err(t + '.nativeSize', f'本地 PNG 身体「{abody}」没有原作尺寸证据：nativeSize 必须是 null')
                    elif a['nativeSize'] is not None and is_str(abody) and abody in body_ext:
                        x, n = body_ext[abody], a['nativeSize']
                        if (_g(n, 'source') != _g(x, 'source') or _g(n, 'body') != _g(x, 'body')
                                or _g(n, 'body_sha256') != _g(x, 'sha256') or not num_eq(_g(n, 'height'), _g(x['native'], 'height'))):
                            err(t + '.nativeSize', f'原生尺寸证据引用与身体「{abody}」的来源 / 指纹 / 高度不一致')
            mask = sc.get('hiddenPortrait')
            if mask is not None and not (
                    is_obj(mask) and is_str(mask.get('actor')) and mask['actor'] in keys
                    and type(mask.get('first')) is int and type(mask.get('last')) is int
                    and 1 <= mask['first'] <= mask['last'] and original):
                err(at + '.hiddenPortrait', '原作隐藏区间或目标角色无效')
            beats = _g(sc, 'beats')
            pub_ids = [b.get('id') if is_obj(b) else None for b in beats] if isinstance(beats, list) else []

            def check_beat(b, t, depth, ids, bi):
                if not is_obj(b):
                    err(t, '节拍必须是对象')
                    return
                bid = _g(b, 'id')
                if not full(ID_RE, bid) or bid == 'setup':
                    err(t + '.id', f'节拍 ID「{show(bid)}」无效')
                elif bid in beat_ids:
                    err(t + '.id', f'节拍 ID「{bid}」重复')
                else:
                    beat_ids.add(bid)
                kind = _g(b, 'kind')
                for key in ('originalAsyncFade', 'originalHoldMs'):
                    if key in b and (not is_int(b[key]) or not 1 <= b[key] <= 60000):
                        err(t + '.' + key, '原作转场时长须为 1～60000 的整数毫秒')
                if 'originalMaskCover' in b and b['originalMaskCover'] not in ('black', 'white', '#c80000'):
                    err(t + '.originalMaskCover', '原作遮罩底色无效')
                if original and 'originalLine' in b:
                    calls = b.get('originalCalls')
                    inherited = b.get('originalInherited', [])
                    retained = b.get('originalUnmapped')
                    if not (is_int(b['originalLine']) and isinstance(calls, list) and isinstance(inherited, list)
                            and all(is_obj(c) and type(c.get('offset')) is int
                                    and type(c.get('target')) is int and isinstance(c.get('literal_arguments'), list)
                                    for c in calls + inherited)
                            and isinstance(retained, list) and all(type(i) is int for i in retained)
                            and set(retained).issubset(c['offset'] for c in calls)):
                        err(t, '原作调用记录无效，请从来源重新导入')
                        return
                if not has(BEAT_KIND, kind):
                    err(t + '.kind', f'未知的节拍类型「{show(kind)}」')
                    return
                if kind == 'line':
                    if not speaker_ok(_g(b, 'speaker')):
                        err(t + '.speaker', f'说话人「{show(_g(b, "speaker"))}」不存在（参照断开）')
                    if not is_str(_g(b, 'text')):
                        err(t + '.text', '台词必须是文字')
                    v = _g(b, 'voice')
                    if not nullish(v):
                        if not is_obj(v) or len(v) != 2 or not has(v, 'asset') or not has(v, 'volume'):
                            err(t + '.voice', '台词配音只能是 { asset, volume }')
                        else:
                            va = v['asset']
                            if not (is_str(va) and va in au_kind):
                                err(t + '.voice.asset', f'配音「{show(va)}」不在 audioAssets 中（参照断开）')
                            elif au_kind[va] != 'voice':
                                err(t + '.voice.asset', f'「{va}」是{AU_KIND[au_kind[va]]}，不能作为台词配音')
                            if not au_vol_ok(v['volume']):
                                err(t + '.voice.volume', '配音音量必须是 0～100 的整数')
                elif _g(b, 'voice') is not MISSING:
                    err(t + '.voice', '只有台词节拍可以设置配音')
                elif kind == 'wait':
                    wd = _g(b, 'dur')
                    if 'originalWait' in b and (not is_int(wd) or not 1 <= wd <= 60000):
                        err(t + '.dur', '原作等待时长必须是 1～60000 的整数 ms')
                    elif wd is not MISSING and (not is_num(wd) or wd < 0):
                        err(t + '.dur', '等待时长必须是 ≥0 的数值')
                elif kind == 'transition':
                    if not has(TRANS_LABEL, _g(b, 'method')):
                        err(t + '.method', f'未知的转场方式「{show(_g(b, "method"))}」')
                    if not is_num(_g(b, 'dur')) or b['dur'] < 0:
                        err(t + '.dur', '转场时长必须是 ≥0 的数值')
                    elif _g(b, 'method') == 'mask':
                        limit = 60000 if original and b.get('originalPrelude') else TX_MAX
                        if not is_int(b['dur']) or not TX_MIN <= b['dur'] <= limit:
                            err(t + '.dur', f'原作遮罩的时长必须是 {TX_MIN}～{limit} 的整数毫秒')
                    elif _g(b, 'method') == 'color_out' and not re.fullmatch(r'#[0-9a-fA-F]{6}', str(b.get('originalCoverColor'))):
                        err(t + '.originalCoverColor', '原作转场颜色无效')
                    if _g(b, 'method') == 'mask' and not full(MASK_ID_RE, _g(b, 'mask')):
                        err(t + '.mask', '原作遮罩的 mask 必须是输出目标目录里的遮罩 ID（dissNN），不保存路径或编号地址')
                elif kind == 'choice':
                    if depth >= NEST_MAX:
                        err(t + '.kind', f'选项最多套 {NEST_MAX} 层（含最外层）')
                    if not is_str(_g(b, 'prompt')):
                        err(t + '.prompt', '选择提示必须是文字')
                    opts = _g(b, 'options')
                    if not isinstance(opts, list):
                        err(t + '.options', '场景内选项需要选项数组')
                    else:
                        fmt = ['track' if is_obj(o) and isinstance(o.get('beats'), list) else
                               'lines' if is_obj(o) and isinstance(o.get('lines'), list) else 'bad' for o in opts]
                        if 'track' in fmt and 'lines' in fmt:
                            err(t + '.options', '同一个选项节拍不能混用旧格式 lines 与新格式 track_id / beats')
                        elif depth and 'lines' in fmt:
                            err(t + '.options', '分支里的选项要用完整分支格式 track_id / beats')
                        for k, o in enumerate(opts):
                            ot = f'{t}.options[{k}]'
                            if not is_obj(o) or not is_str(_g(o, 'label')):
                                err(ot, '选项需要文字 label')
                                continue
                            check_effects(_g(o, 'effects'), ot + '.effects')
                            if isinstance(o.get('beats'), list):
                                ox = [f for f in js_keys(o) if f not in ('label', 'track_id', 'beats', 'effects')]
                                if ox:
                                    err(ot, f'完整分支的选项带有不支持的字段 {"、".join(ox[:4])}')
                                tid = _g(o, 'track_id')
                                if not full(ID_RE, tid):
                                    err(ot + '.track_id', f'分支轨道 ID「{show(tid)}」无效')
                                elif tid in track_ids:
                                    err(ot + '.track_id', f'分支轨道 ID「{tid}」重复')
                                else:
                                    track_ids.add(tid)
                                if depth < NEST_MAX:
                                    sub = [x.get('id') if is_obj(x) else None for x in o['beats']]
                                    for j, x in enumerate(o['beats']):
                                        check_beat(x, f'{ot}.beats[{j}]', depth + 1, sub, j)
                            elif isinstance(o.get('lines'), list):
                                if _g(o, 'track_id') is not MISSING:
                                    err(ot, '旧格式的选项（lines）不能带 track_id')
                                for j, ln in enumerate(o['lines']):
                                    if not is_obj(ln) or not speaker_ok(_g(ln, 'speaker')) or not is_str(_g(ln, 'text')):
                                        err(f'{ot}.lines[{j}]', '分支台词需要有效的 speaker 与文字 text')
                                    elif has(ln, 'voice'):
                                        err(f'{ot}.lines[{j}].voice', '旧格式选项的台词不能带配音：请先「展开为分支」，在分支的台词节拍里设置配音')
                            else:
                                err(ot, '选项需要 lines（旧格式）或 track_id 与 beats（完整分支）')
                        m = _g(b, 'merge')
                        if fmt and all(f == 'track' for f in fmt):
                            if not is_obj(m) or _g(m, 'type') not in ('beat', 'end'):
                                err(t + '.merge', '完整分支需要出口 merge：{ type: "beat", target: 下一个公共节拍 ID } 或 { type: "end" }')
                            elif (len(m) != 1) if m['type'] == 'end' else any(f not in ('type', 'target') for f in m):
                                err(t + '.merge', '出口 merge 带有不支持的字段，去向不明确')
                            elif m['type'] == 'beat':
                                mt = _g(m, 'target')
                                if not (is_str(mt) and mt in ids and ids.index(mt) > bi):
                                    err(t + '.merge.target', f'汇合目标「{show(mt)}」不是这条分支里后面的节拍（参照断开）' if depth
                                        else f'汇合目标「{show(mt)}」不是本场景中后面的公共节拍（参照断开）')
                        elif m is not MISSING:
                            err(t + '.merge', '旧格式的选项不使用 merge')
                elif kind == 'intro':
                    tx = _g(b, 'text')
                    if not is_str(tx):
                        err(t + '.text', '引言文字必须是文字')
                    elif len(tx) > INTRO_TEXT_MAX:
                        err(t + '.text', f'引言文字最多 {INTRO_TEXT_MAX} 字（现在 {len(tx)} 字）')
                    for f, mx, nm in (('fadeInMs', INTRO_FADE_MAX, '淡入'), ('holdMs', INTRO_HOLD_MAX, '停留'), ('fadeOutMs', INTRO_FADE_MAX, '淡出')):
                        v = _g(b, f)
                        if not (is_int(v) and 0 <= v <= mx):
                            err(f'{t}.{f}', f'{nm}时间必须是 0～{mx} 的整数毫秒')
                    if not isinstance(_g(b, 'waitClick'), bool):
                        err(t + '.waitClick', 'waitClick 必须是 true（等玩家点击）/ false（自动继续）')
                    if _g(b, 'align') not in ('left', 'center'):
                        err(t + '.align', '对齐只能是 left / center')
                    if not full(INTRO_COLOR_RE, _g(b, 'color')):
                        err(t + '.color', '文字颜色必须是 #RRGGBB')
                    fs = _g(b, 'fontSize')
                    if fs is not MISSING and not (is_int(fs) and INTRO_SIZE_MIN <= fs <= INTRO_SIZE_MAX):
                        err(t + '.fontSize', f'字号必须是 {INTRO_SIZE_MIN}～{INTRO_SIZE_MAX} 的整数（可以省略＝36）')
                    if _g(b, 'speaker') is not MISSING:
                        err(t + '.speaker', '文字引言没有说话人')
                    ci = _g(b, 'charIntervalMs')
                    if ci is not MISSING and not (is_int(ci) and 0 <= ci <= INTRO_CHAR_MAX):
                        err(t + '.charIntervalMs', f'逐字间隔必须是 0～{INTRO_CHAR_MAX} 的整数毫秒（0 或省略＝整页显示）')
                    if _g(b, 'nativePresentation') is not MISSING:
                        w = native_presentation_problem(b['nativePresentation'])
                        if w:
                            err(t + '.nativePresentation', w)
                elif kind == 'movie':
                    extra = [f for f in js_keys(b) if f not in MOVIE_BEAT_KEYS]
                    if extra:
                        err(t, f'OP 影片节拍带有不支持的字段 {"、".join(extra[:4])}')
                    if not has(b, 'movie'):
                        err(t + '.movie', '缺少 movie（还没选影片时为 null）')
                    else:
                        w = mv_ref_problem(b['movie'])
                        if w:
                            err(t + '.movie', w)
                        elif b['movie'] and (not is_obj(XS) or not has(XS, b['movie']['source'])):
                            err(t + '.movie.source', f'来源「{b["movie"]["source"]}」没有在 externalSources 中定义（参照断开）')
                    if not mv_dur_ok(_g(b, 'dur')):
                        err(t + '.dur', f'影片时长必须是 {MOVIE_DUR_MIN}～{MOVIE_DUR_MAX} 的整数毫秒')
                    if not isinstance(_g(b, 'skippable'), bool):
                        err(t + '.skippable', 'skippable 必须是 true（允许跳过）/ false')
                elif kind == 'ed':
                    extra = [f for f in js_keys(b) if f not in ED_BEAT_KEYS]
                    if extra:
                        err(t, f'图片字幕 ED 节拍带有不支持的字段 {"、".join(extra[:4])}（不保存 URL、路径或图像）')
                    if not has(b, 'image'):
                        err(t + '.image', '缺少 image（还没选图片时为 null）')
                    elif b['image'] is not None and not (is_str(b['image']) and b['image'] in xg_cat):
                        err(t + '.image', f'ED 图片「{show(b["image"])}」不是 externalGraphics 里登记的原作背景 / CG（参照断开；内置示意图不能用作 ED 图片）')
                    if not has(ED_MODE, _g(b, 'mode')):
                        err(t + '.mode', '显示方式 mode 只能是 still（静止显示）/ scroll（向上滚动）')
                    if not ed_dur_ok(_g(b, 'dur')):
                        err(t + '.dur', f'ED 时长必须是 {ED_DUR_MIN}～{ED_DUR_MAX} 的整数毫秒')
                if kind != 'movie' and (_g(b, 'movie') is not MISSING or _g(b, 'skippable') is not MISSING):
                    err(t + '.movie', '只有 OP 影片节拍可以设置影片')
                if kind != 'ed' and (_g(b, 'image') is not MISSING or _g(b, 'mode') is not MISSING):
                    err(t + '.image', '只有图片字幕 ED 节拍可以设置 image / mode')
                if not nullish(_g(b, 'check')) and not is_str(b['check']):
                    err(t + '.check', '节拍说明必须是文字')
                check_effects(_g(b, 'effects'), t + '.effects')
                acts = _g(b, 'actions')
                if not isinstance(acts, list):
                    err(t + '.actions', 'actions 必须是数组')
                    return
                for ai, a in enumerate(acts):
                    check_action(a, f'{t}.actions[{ai}]', keys)

            if not isinstance(beats, list):
                err(at + '.beats', 'beats 必须是数组')
            else:
                for bi, b in enumerate(beats):
                    check_beat(b, f'{at}.beats[{bi}]', 0, pub_ids, bi)

            # 出口：只按场景 ID 连接（可以是别的章的场景）
            ex, et = _g(sc, 'exit'), at + '.exit'
            if not is_obj(ex) or not has(EXIT_FIELDS, _g(ex, 'type')):
                err(et, f'出口类型「{show(_g(ex, "type") if is_obj(ex) else ex)}」无效（只能是 next / jump / choice / condition / end）')
            else:
                extra = [k for k in js_keys(ex) if k not in EXIT_FIELDS[ex['type']] and k != 'transition']
                if extra:
                    err(et, f'出口类型为「{ex["type"]}」却带有 {"、".join(extra)}，去向不明确')
                if has(ex, 'transition'):
                    why = tx_problem(ex['transition'])
                    if why:
                        err(et + '.transition', why)

                def target(v, path):
                    if not is_str(v):
                        err(path, f'出口目标必须是场景 ID，不能是 {show(v)}（不按列表序号推测去向）')
                        return
                    if S is None or v not in S:
                        err(path, f'出口目标「{trunc(v, 40)}」不存在（参照断开）')
                        return
                    if v not in home:
                        err(path, f'出口目标「{v}」不属于任何章节')

                if ex['type'] == 'jump':
                    target(_g(ex, 'target'), et + '.target')
                if ex['type'] == 'choice':
                    if not is_str(_g(ex, 'prompt')):
                        err(et + '.prompt', '选择提示必须是文字')
                    eo = _g(ex, 'options')
                    if not isinstance(eo, list) or not eo:
                        err(et + '.options', '场景级选项需要选项数组')
                    else:
                        for k, o in enumerate(eo):
                            ot = f'{et}.options[{k}]'
                            if not is_obj(o):
                                err(ot, '选项必须是对象')
                                continue
                            ox = [f for f in js_keys(o) if f not in ('label', 'target', 'effects')]
                            if ox:
                                err(ot, f'选项带有未知字段 {"、".join(ox)}，去向不明确')
                            if not is_str(_g(o, 'label')):
                                err(ot + '.label', '选项标题必须是文字')
                            target(_g(o, 'target'), ot + '.target')
                            check_effects(_g(o, 'effects'), ot + '.effects')
                if ex['type'] == 'condition':
                    q, ct = _g(ex, 'test'), et + '.test'
                    if not is_obj(q) or any(f not in ('variable', 'op', 'value') for f in q):
                        err(ct, '条件需要 { variable, op, value }')
                    else:
                        ty = var_type.get(q['variable']) if is_str(_g(q, 'variable')) else None
                        if not ty:
                            err(ct + '.variable', f'路线标记「{show(_g(q, "variable"))}」不存在（参照断开）')
                        else:
                            if not has(CMP_OP, _g(q, 'op')):
                                err(ct + '.op', '比较只能是 eq / ne / gt / ge / lt / le')
                            elif ty == 'bool' and q['op'] not in ('eq', 'ne'):
                                err(ct + '.op', '开关只能比较「等于 / 不等于」')
                            if not var_val_ok(ty, _g(q, 'value')):
                                err(ct + '.value', '开关的比较值只能是 true / false' if ty == 'bool' else f'整数的比较值必须是 {VAR_INT_MIN}～{VAR_INT_MAX} 的整数')
                    target(_g(ex, 'then'), et + '.then')
                    target(_g(ex, 'else'), et + '.else')

    ns = _g(p, 'nextSerial')
    if not is_int(ns) or ns < 1:
        err('project.nextSerial', 'nextSerial 必须是正整数')
    elif ns <= max_serial:
        warn('project.nextSerial', f'nextSerial {_js_num(ns)} 不大于已有的最大场景编号 {max_serial}：载入时改为 {max_serial + 1}，避免新建场景时 ID 重复')
        _will_mutate()
        p['nextSerial'] = max_serial + 1
    cg_test = _g(p, 'cgTestSceneId')
    if nullish(cg_test):
        if cg_test is MISSING:
            _will_mutate()
        p['cgTestSceneId'] = None
    elif not is_str(cg_test) or S is None or cg_test not in S:
        err('project.cgTestSceneId', f'测试场景入口指向的「{show(cg_test)}」不存在（参照断开）')
    if S is None or not isinstance(chapters, list):
        return None
    scenes = {}
    for ch in chapters:
        if is_obj(ch) and isinstance(ch.get('scenes'), list):
            for sid in ch['scenes']:
                if is_str(sid) and sid in S:
                    scenes[sid] = S[sid]
    out = {'title': p.get('title'), 'source': p.get('source'), 'nextSerial': p.get('nextSerial'),
           'cgTestSceneId': p.get('cgTestSceneId'), 'cast': cast, 'chapters': chapters, 'scenes': scenes}
    for k in ('externalSources', 'externalGraphics', 'variables', 'audioAssets', 'originalHcb', 'originalRecast'):
        if k in p:
            out[k] = p[k]
    if _meta is not None:
        _meta['fast_json'] = fast_json[0]
        _meta['mutated'] = mutated[0]
        _meta['same_as_raw'] = (
            not mutated[0]
            and len(out) == len(p)
            and all(a == b for a, b in zip(out, p))
            and is_obj(S)
            and len(scenes) == len(S)
            and all(a == b for a, b in zip(scenes, S))
        )
    return out


class Issue:
    __slots__ = ('path', 'msg')

    def __init__(self, path, msg):
        self.path, self.msg = path, msg

    def text(self):
        return f'{self.path}：{self.msg}' if self.path else self.msg

    def __repr__(self):
        return f'Issue({self.path!r}, {self.msg!r})'


class LoadResult:
    """载入检查的结果：ok 为 False 时 data 为 None，调用方不得替换当前工程。"""

    def __init__(self):
        self.ok = False
        self.errors = []
        self.warnings = []
        self.more = 0
        self.data = None
        self.doc = None  # 检查通过的整份文档（含 schema 以外的顶层字段与各处未知字段；检查时的规范化已写入）
        self.hash = ''
        self.meta = {}
        self.name = ''
        self.path = ''
        self.size = 0
        self.file_sha256 = ''

    def summary(self, limit=12):
        lines = [i.text() for i in self.errors[:limit]]
        rest = len(self.errors) - limit + self.more
        if rest > 0:
            lines.append(f'……另有 {rest} 项问题')
        return lines


def _reject_constant(name):
    raise ValueError(f'不支持 {name}')


def parse_project_text(text):
    R = LoadResult()

    def err(path, msg):
        if len(R.errors) < FILE_MAX_ISSUES:
            R.errors.append(Issue(path, msg))
        else:
            R.more += 1

    if not isinstance(text, str):
        err('', '无法读取文件内容')
        return R
    if len(text) > FILE_MAX_BYTES // 2 and _u16len(text) > FILE_MAX_BYTES:
        err('', f'文件过大（约 {_u16len(text) / 1048576:.1f} MB，上限 {FILE_MAX_BYTES // 1048576} MB）。工程文件只保存编辑数据与 ID，不应包含图像')
        return R
    try:
        doc = json.loads(text[1:] if text.startswith('﻿') else text, parse_constant=_reject_constant)
    except json.JSONDecodeError as e:
        err('', f'不是有效的 JSON：第 {e.lineno} 行第 {e.colno} 列（{e.msg}）')
        return R
    except (ValueError, RecursionError) as e:
        err('', f'不是有效的 JSON：{e}')
        return R
    ch = doc.get('contentHash') if is_obj(doc) else None
    raw_holder = [None]

    def _stringify_with_hint(obj, fast_ok):
        if fast_ok:
            return _escape_surrogates(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))
        return _js_stringify_slow(obj)

    def _capture_raw(fast_ok):
        if is_str(ch) and doc.get('project') and raw_holder[0] is None:
            raw_holder[0] = _stringify_with_hint(doc['project'], fast_ok)

    meta = {'before_mutate': _capture_raw}
    data = check_project_doc(doc, err, lambda path, msg: R.warnings.append(Issue(path, msg)), _meta=meta)
    if data is None or R.errors or R.more:
        return R
    fast_ok = bool(meta.get('fast_json'))
    raw_str = raw_holder[0]
    raw_hash = None
    if is_str(ch) and doc.get('project'):
        if raw_str is None:
            raw_str = _stringify_with_hint(doc['project'], fast_ok)
        raw_hash = fnv1a(raw_str)
    if (data.get('originalHcb') or {}).get('sourceId') == 'sakura':
        # Early imports stored the two equal legs as a fixed pixel amplitude.
        for scene in data['scenes'].values():
            actors = {a['key']: a['char'] for a in scene['actors']}
            for beat in scene['beats']:
                calls = [c for c in beat.get('originalCalls', ()) if c['target'] == 0x822AD]
                for action in beat['actions']:
                    if action['type'] != 'nod' or len(calls) != 1:
                        continue
                    q, args = action['p'], calls[0]['literal_arguments']
                    if (q.get('unit') != 'pixels' or q.get('timing') != 'fixed' or not args
                            or actors.get(action['target']) != f'native-actor-{args[0]}'):
                        continue
                    legs = [dict(dx=0, dy=dy, dur=action['dur']//2, curve=action['curve'])
                            for dy in (q['amp'], -q['amp'])]
                    action.update(type='move', p=dict(x=None, y=None, segments=legs),
                                  originalMotion=calls[0]['offset'], curve=3)
                    meta.update(same_as_raw=False, mutated=True)
    R.ok = True
    R.data = data
    R.doc = doc
    if raw_str is not None and meta.get('same_as_raw'):
        R.hash = raw_hash
    else:
        normalized = _stringify_with_hint(data, fast_ok) if not meta.get('mutated') else js_stringify(data)
        R.hash = raw_hash if normalized == raw_str else fnv1a(normalized)
    R.meta = {'savedAt': doc['savedAt'] if is_str(doc.get('savedAt')) else ''}
    if is_str(ch) and ch != 'fnv1a32:' + (raw_hash or ''):
        R.warnings.append(Issue('contentHash', '文件记录的内容指纹与实际内容不一致（文件可能被手动修改过）。内容已通过全部检查，可以载入'))
    return R


def load_project_file(path):
    """只读打开工程文件（'rb'）。不写入、不改名、不创建任何文件。"""
    path = os.path.abspath(path)
    R = LoadResult()
    try:
        size = os.path.getsize(path)
        if size > FILE_MAX_BYTES * 4:
            R.errors.append(Issue('', f'文件过大（约 {size / 1048576:.1f} MB）。工程文件只保存编辑数据与 ID，不应包含图像'))
            R.name, R.path, R.size = os.path.basename(path), path, size
            return R
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError as e:
        R.errors.append(Issue('', f'无法读取文件：{e.strerror or e}'))
        R.name, R.path = os.path.basename(path), path
        return R
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        R.errors.append(Issue('', '文件不是 UTF-8 文本，不能作为工程文件读取'))
        R.name, R.path, R.size = os.path.basename(path), path, len(raw)
        return R
    R = parse_project_text(text)
    R.name, R.path, R.size = os.path.basename(path), path, len(raw)
    R.file_sha256 = hashlib.sha256(raw).hexdigest()
    return R


# ---------------------------------------------------------------- 只读工程视图
class RouteBeat:
    """时间轴路线上的一拍（routeOf / computeTiming 的一行）。"""
    __slots__ = ('b', 'pi', 'cb', 'k', 'j', 'lab', 'd', 'i', 'start', 'dur', 'end', 'click', 'max_a', 'menu_at')

    def __init__(self, b, pi, cb, k, j, lab, d):
        self.b, self.pi, self.cb, self.k, self.j, self.lab, self.d = b, pi, cb, k, j, lab, d
        self.i = 0
        self.start = self.dur = self.end = 0
        self.click = None
        self.max_a = 0
        self.menu_at = None


class Timing:
    def __init__(self, beats):
        self.beats = beats
        self.total = beats[-1].end if beats else 0
        self.by_id = {B.b['id']: B for B in beats}


def read_ms(text):
    return clamp(900 + len(text or '') * 110, 1200, 9000)


def intro_segs(b):
    def ms(v, mx, d):
        return v if is_int(v) and 0 <= v <= mx else d
    fi = ms(b.get('fadeInMs'), INTRO_FADE_MAX, INTRO_DEF['fadeInMs'])
    hold = ms(b.get('holdMs'), INTRO_HOLD_MAX, INTRO_DEF['holdMs'])
    fo = ms(b.get('fadeOutMs'), INTRO_FADE_MAX, INTRO_DEF['fadeOutMs'])
    # 同正式网页 introSegs：淡入与逐字同时开始，两者都完成后开始停留
    interval = ms(b.get('charIntervalMs'), INTRO_CHAR_MAX, 0)
    letters = list(str(b.get('text') or '')) if interval > 0 else None
    reveal = len(letters) * interval if letters else 0
    show = max(fi, reveal) + hold
    return {'fi': fi, 'hold': hold, 'fo': fo, 'interval': interval, 'letters': letters, 'reveal': reveal,
            'show': show, 'total': show + fo}


def ed_dur_of(b):
    return b['dur'] if ed_dur_ok(b.get('dur')) else ED_DEF['dur']


def fmt_ms(ms):
    s = ms / 1000
    return f'{int(s // 60)}:{s % 60:04.1f}'


def tx_ch_name(c):
    t = str(c.get('title', '')).strip()
    m = _TX_CH_RE.match(t)
    return trunc(m.group(0) if m else (t.split()[0] if t.split() else t), 8)


def tx_text(tx):
    if tx['type'] == 'cut':
        return '直切'
    sec = f'{tx["duration_ms"] / 1000:g} 秒'
    return f'{TX_LABEL[tx["type"]]}{"「" + tx["mask"] + "」" if tx["type"] == "mask" else ""} {sec}'


class Project:
    """检查通过的工程数据的视图。picks（时间轴展开哪条分支）只属于界面，不写入工程。

    data 是整份文档里的 project 对象本身（doc['project']），未知字段原样留在里面；
    第二阶段的台词编辑直接改 data 里的场景（见 desktop_edit），另存时写出整份 doc。"""

    def __init__(self, data, *, name='', path='', content_hash='', warnings=(), saved_at='', file_sha256='', doc=None):
        self.doc = doc if doc is not None else {'schema': PROJECT_SCHEMA, 'project': data}
        self.data = data
        self.title = data['title']
        self.source = data['source']
        self.cast = data['cast']
        self.chapters = data['chapters']
        self.scenes = data['scenes']
        self.external_sources = data.get('externalSources') or {}
        self.external_graphics = data.get('externalGraphics') or {}
        self.variables = data.get('variables') or {}
        self.audio_assets = data.get('audioAssets') or {}
        self.name, self.path = name, path
        self.hash = content_hash
        self.warnings = list(warnings)
        self.saved_at = saved_at
        self.file_sha256 = file_sha256
        self._char = {c['id']: c for c in self.cast}
        self._body, self._owner = {}, {}
        for c in self.cast:
            for b in c['bodies']:
                self._body[b['id']] = b
                self._owner[b['id']] = c['id']
        self._home = {}
        for ch in self.chapters:
            for sid in ch['scenes']:
                self._home[sid] = ch

    def reindex(self):
        """第十九阶段：章节 / 场景 / 工程设置整体改动（或撤销）后，按 self.data 重建这里缓存的引用与索引（不改数据）。"""
        d = self.data
        self.title, self.source = d['title'], d['source']
        self.cast, self.chapters, self.scenes = d['cast'], d['chapters'], d['scenes']
        self.external_sources = d.get('externalSources') or {}
        self.external_graphics = d.get('externalGraphics') or {}
        self.variables = d.get('variables') or {}
        self.audio_assets = d.get('audioAssets') or {}
        self._char = {c['id']: c for c in self.cast}
        self._body, self._owner = {}, {}
        for c in self.cast:
            for b in c['bodies']:
                self._body[b['id']] = b
                self._owner[b['id']] = c['id']
        self._home = {}
        for ch in self.chapters:
            for sid in ch['scenes']:
                self._home[sid] = ch

    @classmethod
    def from_result(cls, R):
        # 用整份文档（顶层的 generator / notice / 未知字段与 project 里的未知字段都保留），不用只含已知字段的 R.data
        doc = _clone_json(R.doc)
        return cls(doc['project'], name=R.name, path=R.path, content_hash=R.hash, warnings=R.warnings,
                   saved_at=R.meta.get('savedAt', ''), file_sha256=R.file_sha256, doc=doc)

    # ---- 查询
    def chapter(self, chapter_id):
        return next((c for c in self.chapters if c['id'] == chapter_id), None)

    def chapter_of(self, scene_id):
        return self._home.get(scene_id)

    def chapter_index(self, ch):
        return self.chapters.index(ch) if ch in self.chapters else -1

    def scene_pos(self, scene_id):
        ch = self.chapter_of(scene_id)
        return (ch, ch['scenes'].index(scene_id)) if ch else (None, -1)

    def scene_tag(self, scene_id):
        ch, i = self.scene_pos(scene_id)
        return f'{tx_ch_name(ch)} #{i + 1}' if ch and scene_id in self.scenes else '（目标已不存在）'

    def char(self, cid):
        return self._char.get(cid)

    def body(self, bid):
        return self._body.get(bid)

    def speaker_name(self, sp):
        if sp == 'narration':
            return '旁白'
        if sp == 'you':
            return '大雅' if self.data.get('originalHcb', {}).get('sourceId') == 'sakura' else '洋'
        if sp == 'unknown':
            return '？？？'
        c = self.char(sp)
        return c['name'] if c else str(sp)

    def line_speaker(self, b):
        if b['speaker'] == 'unknown' and b.get('originalSpeakerName'):
            return b['originalSpeakerName']
        return self.speaker_name(b['speaker'])

    def speaker_color(self, sp):
        if sp == 'narration':
            return '#8b919c'
        if sp == 'you':
            return '#8fb0d8'
        if sp == 'unknown':
            return '#aaaaaa'
        c = self.char(sp)
        return c.get('color', '#aaaaaa') if c else '#aaaaaa'

    def actor(self, sc, key):
        return next((a for a in sc['actors'] if a['key'] == key), None)

    def actor_name(self, a):
        c = self.char(a['char'])
        return c['name'] if c else a['key']

    def target_name(self, sc, t):
        if t == 'camera':
            return '镜头'
        if t == 'stage':
            return '背景/CG'
        if t == 'cgview':
            return 'CG 构图'
        if t == 'audio':
            return '声音'
        a = self.actor(sc, t)
        return self.actor_name(a) if a else '（已移除）'

    def game_name(self, b):
        if b and b.get('ext'):
            s = self.external_sources.get(b['ext'].get('source'))
            return s['name'] if s else b['ext'].get('source', '')
        if is_local(b):
            return '本地 PNG'
        g = GAMES.get(b.get('game')) if b else None
        return g['short'] if g else str(b.get('game') if b else '')

    def asset(self, aid):
        """背景 / CG 引用：内置示意图或本工程登记的原作素材；不存在时返回 None。"""
        if not is_str(aid):
            return None
        if aid in BUILTIN_ASSETS:
            a = BUILTIN_ASSETS[aid]
            return dict(a, builtin=True, ext=None)
        d = self.external_graphics.get(aid)
        if not d:
            return None
        return {'id': aid, 'kind': GX_KIND.get(d['category']), 'name': d['resource'], 'res': d['resource'],
                'archive': d['archive'], 'builtin': False, 'ext': d}

    def asset_label(self, aid):
        if aid is None:
            return '无'
        a = self.asset(aid)
        if not a:
            return f'「{aid}」（参照断开）'
        if a['builtin']:
            return f'{a["name"]} · {a["res"]}（现行 Studio 内置示意图）'
        d = a['ext']
        src = self.external_sources.get(d['source'], {}).get('name', d['source'])
        frame = f' · 帧 {d["frame"]}' if d.get('frame') else ''
        return f'{d["resource"]}（{src} · {d["archive"]}{frame} · {d["width"]}×{d["height"]}）'

    def audio_label(self, aid):
        d = self.audio_assets.get(aid) if is_str(aid) else None
        if not d:
            return '无' if aid is None else f'「{aid}」（参照断开）'
        return f'{d["name"]}（{AU_KIND[d["kind"]]} · {d["format"]}{" · 本地导入" if d.get("local") else " · " + d["archive"]}）'

    def var_name(self, vid):
        v = self.variables.get(vid) if is_str(vid) else None
        return v['name'] if v else f'「{vid}」（不存在）'

    def effects_text(self, fx):
        if not fx:
            return ''
        out = []
        for e in fx:
            v = fmt_val(e.get('value'))
            if e.get('op') == 'add' and is_num(e.get('value')) and e['value'] >= 0:
                v = '+' + v
            out.append(f'{FX_OP.get(e.get("op"), e.get("op"))}「{self.var_name(e.get("variable"))}」{v}')
        return '；'.join(out)

    def test_text(self, q):
        return f'「{self.var_name(q.get("variable"))}」{CMP_OP.get(q.get("op"), q.get("op"))} {fmt_val(q.get("value"))}'

    # ---- 节拍树（公共节拍与各层分支）
    @staticmethod
    def each_beat(sc):
        seen = set()

        def go(arr, d, cb, k):
            for i, b in enumerate(arr):
                if not is_obj(b) or id(b) in seen:
                    continue
                seen.add(id(b))
                yield b, arr, i, d, cb, k
                if is_track_choice(b) and d < NEST_WALK:
                    for kk, o in enumerate(b['options']):
                        yield from go(o['beats'], d + 1, b, kk)
        yield from go(sc['beats'], 0, None, -1)

    def all_beats(self, sc):
        return [x[0] for x in self.each_beat(sc)]

    def beat(self, sc, beat_id):
        return next((b for b in self.all_beats(sc) if b['id'] == beat_id), None)

    def find_action(self, sc, action_id):
        for b in self.all_beats(sc):
            for a in b['actions']:
                if a['id'] == action_id:
                    return a, b
        return None, None

    def beat_home(self, sc, beat_id):
        seen = set()

        def go(arr, path):
            for i, b in enumerate(arr):
                if not is_obj(b) or id(b) in seen:
                    continue
                seen.add(id(b))
                if b['id'] == beat_id:
                    last = path[-1] if path else None
                    return {'arr': arr, 'i': i, 'cb': last['cb'] if last else None, 'k': last['k'] if last else -1,
                            'pi': path[0]['i'] if path else i, 'd': len(path), 'path': path}
                if is_track_choice(b) and len(path) < NEST_WALK:
                    for k, o in enumerate(b['options']):
                        r = go(o['beats'], path + [{'cb': b, 'k': k, 'i': i}])
                        if r:
                            return r
            return None
        return go(sc['beats'], [])

    @staticmethod
    def home_label(h):
        if not h['path']:
            return str(h['i'] + 1)
        s = str(h['path'][0]['i'] + 1)
        for n in range(1, len(h['path'])):
            s += f' · 选项 {h["path"][n - 1]["k"] + 1} 第 {h["path"][n]["i"] + 1} 拍'
        return f'{s} · 选项 {h["path"][-1]["k"] + 1} 第 {h["i"] + 1} 拍'

    def beat_label(self, sc, beat_id):
        h = self.beat_home(sc, beat_id)
        return self.home_label(h) if h else '?'

    @staticmethod
    def pick_of(b, picks):
        return clamp(picks.get(b['id'], 0), 0, max(0, len(b['options']) - 1))

    def reveal_picks(self, sc, beat_id, picks):
        """让分支里的节拍出现在时间轴上：展开从外到内的每一层（只改界面状态 picks）。"""
        h = self.beat_home(sc, beat_id) if beat_id else None
        if h:
            for x in h['path']:
                picks[x['cb']['id']] = x['k']

    def route(self, sc, picks):
        out, seen = [], set()

        def go(arr, pi0, cb, k, lab0, d):
            j = 0
            while j < len(arr):
                b = arr[j]
                if not is_obj(b) or id(b) in seen:
                    return True
                seen.add(id(b))
                pi = pi0 if cb else j
                lab = f'{lab0} · 选项 {k + 1} 第 {j + 1} 拍' if cb else str(j + 1)
                out.append(RouteBeat(b, pi, cb, k, j if cb else -1, lab, d))
                if is_track_choice(b) and d < NEST_WALK:
                    kk = self.pick_of(b, picks)
                    if go(b['options'][kk]['beats'], pi, b, kk, lab, d + 1):
                        return True
                    m = b.get('merge')
                    if is_obj(m) and m.get('type') == 'end':
                        return True
                    ti = next((x for x, y in enumerate(arr) if is_obj(y) and y.get('id') == m.get('target')), -1) \
                        if is_obj(m) and m.get('type') == 'beat' else -1
                    if ti > j + 1:
                        j = ti - 1
                j += 1
            return False

        go(sc['beats'], 0, None, -1, '', 0)
        return out

    def choice_segs(self, b, max_a, picks):
        t0 = max(read_ms(b.get('prompt')), max_a)
        t = t0 + CHOICE_MENU_MS
        lines = []
        if not is_track_choice(b) and b.get('options'):
            opt = b['options'][self.pick_of(b, picks)]
            for ln in opt.get('lines') or []:
                d = read_ms(ln.get('text'))
                lines.append((ln, t, t + d))
                t += d
        return {'menu_at': t0, 'total': t, 'lines': lines}

    def timing(self, sc, picks):
        t, beats = 0, []
        for i, B in enumerate(self.route(sc, picks)):
            b = B.b
            # 声音与持续镜头有自己的进度，不占用本节拍的时间（同正式网页 computeTiming）
            max_a = max((act_dur(b, a) for a in b['actions'] if a.get('target') != 'audio' and not intro_camera_from(a)), default=0)
            click = None
            kind = b['kind']
            if kind == 'line':
                click = read_ms(b.get('text'))
                dur = max(click, max_a)
            elif kind == 'intro':
                g = intro_segs(b)
                if b.get('waitClick') is True:
                    click = g['show']
                dur = max(g['total'], max_a, 1)
            elif kind == 'movie':
                dur = max(b['dur'] if mv_dur_ok(b.get('dur')) else MOVIE_DEF['dur'], max_a)
            elif kind == 'ed':
                dur = max(ed_dur_of(b), max_a)
            elif kind == 'choice':
                cs = self.choice_segs(b, max_a, picks)
                click = cs['menu_at']
                B.menu_at = t + cs['menu_at']
                dur = cs['total']
            elif kind == 'transition':
                dur = max((b.get('dur') or 0) + b.get('originalHoldMs', 0), max_a, 1 if b.get('originalPrelude') else 100)
            else:
                wait_dur = b.get('dur') if kind == 'wait' and is_num(b.get('dur')) and b['dur'] > 0 else 0
                dur = max(wait_dur, max_a) if wait_dur else max(max_a, 1 if b.get('originalCameraSync') else 300)
            B.i, B.start, B.dur, B.end, B.max_a = i, t, dur, t + dur, max_a
            B.click = None if click is None else t + click
            t += dur
            beats.append(B)
        return Timing(beats)

    # ---- 舞台（二维近似：节拍结束时的状态；不是引擎渲染）
    def base_of(self, a):
        b = self.body(a['body'])
        s = b['src'] if b else {'height': 600, 'bottomY': 780, 'depth': 1600}
        o = a.get('ov') or {}
        return {'x': a['x'], 'bottomY': o.get('bottomY', s['bottomY']), 'height': o.get('height', s['height']),
                'depth': o.get('depth', s['depth'])}

    def cam_d(self):
        """景深的镜头距离：所选输出目标声明了 camera.baseline 时＝−基准镜头 Z；没有时按 Studio 编辑约定 200（不是目标证据）。"""
        b = getattr(self, 'target_base', None)
        return -b[2] if b and is_num(b[2]) and b[2] < 0 else 200

    def depth_f(self, base_depth, z):
        """景深比例（同原生透视）：(基准景深＋距离) / (当前景深＋距离)。"""
        cd = self.cam_d()
        return (base_depth + cd) / (z + cd) if z + cd > 0 else 1.0

    @staticmethod
    def _canvas(b):
        """画布宽高：原作＝ext.image，本地 PNG＝local.canvas（整组共用，含透明边）；没有＝None。"""
        im = b['ext'].get('image') if b and is_obj(b.get('ext')) else b['local'].get('canvas') if is_local(b) else None
        return im if is_obj(im) and all(is_num(im.get(k)) and im[k] > 0 for k in ('width', 'height')) else None

    def body_ratio(self, b):
        im = self._canvas(b)
        return im['width'] / im['height'] if im else PORTRAIT_RATIO

    def canvas_h(self, b):
        im = self._canvas(b)
        return im['height'] if im else None

    @staticmethod
    def body_off(b):
        """画布在来源全局坐标里的裁切偏移（工程里的 ext.image.offset_x / offset_y，整数）；没有＝None。
        现行 Studio 对没有偏移的旧文件会在同一次连接里用后端核对到的偏移；桌面版不另取，按没有偏移处理。"""
        im = b['ext'].get('image') if b and b.get('ext') else None
        return {'x': im['offset_x'], 'y': im['offset_y']} if rt_im_off(im) else None

    def origin_at(self, b, og, w, h):
        """立绘框左上角相对锚点（A.x / A.y）的偏移（同现行 Studio 的 originAt）：默认＝框的底边中点；
        og＝同一来源 KEEP 换装保留的原点（来源坐标）：按此刻身体的裁切偏移画（画素倍率＝框高 / 画布高）。"""
        o = self.body_off(b) if og else None
        H = self.canvas_h(b)
        if o and H and og.get('src') == b['ext'].get('source'):
            return {'l': (o['x'] - og['x']) * h / H, 't': (o['y'] - og['y']) * h / H}
        return {'l': -w / 2, 't': -h}

    def og_shift(self, A, f):
        """框底边中点相对锚点的偏移（同现行 Studio 的 ogShift；f＝景深比例）：没有共享原点时为 0。"""
        if not A.get('og'):
            return {'x': 0, 'y': 0}
        vb = self.body(A['body'])
        h = A['h'] * f
        w = h * self.body_ratio(vb)
        g = self.origin_at(vb, A['og'], w, h)
        return {'x': g['l'] + w / 2, 'y': g['t'] + h}

    def initial_state(self, sc):
        S = {'bg': sc['setup'].get('bg'), 'blur': 0, 'cg': sc['setup'].get('cg'),
             'cgx': dict(sc['setup'].get('originalCgView', {'x': 0, 'y': 0, 's': 100})),
             'cg_keep': None, 'cover': {'color': '#000', 'a': 0}, 'cam': opening_camera(sc),
             'actors': {}, 'sway': {}, 'text': None, 'particle': None}     # 粒子：每个场景从「关」开始
        for a in sc['actors']:
            b = self.base_of(a)
            S['actors'][a['key']] = {'vis': bool(a['atStart']), 'x': b['x'], 'y': b['bottomY'], 'h': b['height'],
                                     'z': b['depth'], 'alpha': 255 if a['atStart'] else 0, 'sx': 100, 'sy': 100,
                                     'r': 0, 'expr': a['expr'], 'body': a['body'], 'src_h': None, 'og': None}
        apply_portrait_groups(S, sc['setup'])
        for key, tint in sc['setup'].get('originalTints', {}).items():
            if key in S['actors']:
                S['actors'][key]['tint'] = tuple(tint)
        S['fill'] = sc['setup'].get('originalFill')
        S['bgPlane'] = sc['setup'].get('originalBgPlane')
        cover = 'white' if sc['setup'].get('originalWhite') else sc['setup'].get('originalCover')
        if cover:
            S['cover'] = native_cover(cover)
        S['stageFx'] = dict(sc['setup'].get('stageFx', {}))
        if sc['setup'].get('actorFx'):
            S['actorFx'] = sc['setup']['actorFx']
        return S

    def _apply_action(self, S, F, a, sc):
        t, typ, q = a['target'], a['type'], a['p']
        if t == 'audio':
            return
        if t == 'camera':
            S['cam'] = {'cx': q['cx'], 'cy': q['cy'], 'zoom': q['zoom']}
            return
        if t == 'cgview':
            S['cgx'] = {'x': q['x'], 'y': q['y'], 's': q['s']}
            return
        if t == 'stage':
            if typ == 'bg':
                S['bg'], S['blur'] = q['bg'], 0
                S['bgPlane'] = q.get('originalBgPlane')
                S.pop('fill', None)
                S['stageFx'].pop('stars', None)
            elif typ == 'stageFx':
                if q['op'] == 'start':
                    if q['effect'] not in TRANSIENT_EFFECTS:
                        S['stageFx'][q['effect']] = q
                elif 'planes' in q:
                    release_stage_planes(S['stageFx'], q['planes'])
                else:
                    S['stageFx'].pop(q['effect'], None)
            elif typ == 'bgblur':
                S['blur'] = clamp(q['amount'], 0, 100)
            elif typ == 'cg':
                if not F['cg']:
                    S['cg_keep'] = {'bg': S['bg'], 'blur': S['blur']}
                S['cg'], S['blur'] = q['cg'], 0
            elif typ == 'cgexit':
                S['blur'] = 0
                S['cover'] = {'color': '#fff' if q.get('color') == 'white' else '#000', 'a': 1}
                S['cg'] = S['bg'] = None
                S['cgx'] = {'x': 0, 'y': 0, 's': 100}
            elif typ == 'particle':     # 一个当前预设：开始＝换成它，停止＝清空
                S['particle'] = {'preset': q.get('preset'), 'targetId': q.get('targetId')} if q.get('op') == 'start' else None
            return
        A, FA = S['actors'].get(t), F['actors'].get(t)
        if not A or not FA:
            return
        act = self.actor(sc, t)
        base = self.base_of(act) if act else {'x': A['x'], 'bottomY': A['y'], 'height': A['h'], 'depth': A['z']}
        if typ == 'tint':
            A['tint'] = tuple(q[k] for k in 'rgb')
            return
        if typ in ('enter', 'swap'):
            A.pop('tint', None)
        if typ == 'actorFx':
            S['actorFx'] = {'target': t, 'p': q} if q['op'] == 'start' else None
        elif typ == 'enter':
            # 再入场：原点回到此刻身体的底边中点（og 不带到再入场）
            A.update(vis=True, y=base['bottomY'], h=A['src_h'] if A['src_h'] and act else base['height'],
                     z=base['depth'], sx=100, sy=100, r=0, x=base['x'], alpha=255, og=None)
        elif typ == 'exit':
            pr = q.get('preset')
            if pr == 'fade':
                A['alpha'] = 0
            elif pr in ('slideL', 'slideR'):
                A['x'] = -A['h'] * .3 if pr == 'slideL' else STAGE_W + A['h'] * .3
                A['alpha'] = 0
            A['vis'] = False
        elif typ == 'move':
            segs = move_segments(a)
            if segs is not None:
                dx, dy = move_segments_total(segs)
                A['x'] += dx
                A['y'] += dy
            else:
                A['x'] = q['x']
                if q.get('y') is not None:
                    A['y'] = q['y']
        elif typ == 'fade':
            A['alpha'] = q['alpha']
        elif typ == 'scale':
            A['sx'], A['sy'] = q['sx'], q['sy']
        elif typ == 'depth':
            A['z'] = q['z']
        elif typ == 'tilt':
            A['r'] = q['r']
        elif typ == 'expr':
            A['expr'] = q['expr']
        elif typ == 'swap':
            # 同现行 Studio：KEEP 且新旧是同一来源、都有裁切偏移＝保留（或建立）共享原点 og，锚点不动；
            # 其他情况按底边中点：有共享原点时锚点先移到旧立绘此刻实际的底边中点（含局部缩放、角度）
            nb, ob = self.body(q['body']), self.body(A['body'])
            oo, no = self.body_off(ob), self.body_off(nb)
            og = None
            if q.get('policy') != 'source' and oo and no and ob['ext'].get('source') == nb['ext'].get('source'):
                og = A.get('og') or {'src': ob['ext']['source'], 'x': oo['x'] + ob['ext']['image']['width'] / 2,
                                     'y': oo['y'] + ob['ext']['image']['height']}
            if not og and A.get('og'):
                d = self.og_shift(A, self.depth_f(base['depth'], A['z']))
                qx, qy, r = d['x'] * A['sx'] / 100, d['y'] * A['sy'] / 100, math.radians(A['r'] / 20)
                A['x'] = FA['x'] = A['x'] + qx * math.cos(r) - qy * math.sin(r)
                A['y'] = FA['y'] = A['y'] + qx * math.sin(r) + qy * math.cos(r)
            A['og'] = og
            A['body'] = q['body']
            A['expr'] = q['expr'] if 'expr' in q else 0
            if q.get('policy') == 'source':
                A['sx'] = A['sy'] = 100
                if nb:
                    # SOURCE：在此刻景深下显示新身体的作者高度（同后端 swap_parameters＋load），不再乘一次旧的景深比例
                    A['h'] = nb['src']['height'] / self.depth_f(base['depth'], A['z'])
                    A['src_h'] = None if act and q['body'] == act['body'] else nb['src']['height']
            elif FA['body'] != q['body']:
                nh, oh = self.canvas_h(nb), self.canvas_h(self.body(FA['body']))
                if nh and oh:
                    A['h'] = FA['h'] * nh / oh
                    A['src_h'] = A['h']
                else:
                    A['src_h'] = None

    @staticmethod
    def apply_native_entry(S, a):
        # 同拍换装先执行完，再使用原作这一拍的身高和底边中点。
        if a['type'] == 'enter' and 'nativeBaseHeight' in a:
            A = S['actors'][a['target']]
            A.update(h=a['nativeBaseHeight'], src_h=a['nativeBaseHeight'], og=None)

    def _apply_beat(self, S, b, sc):
        apply_portrait_groups(S, b)
        if S.get('actorFx') and not S['actorFx']['p']['loop']:
            S['actorFx'] = None
        if b.get('originalFill'):
            clear_after_fade(S)
            S.update(fill=b['originalFill'], cover={'color': '#000', 'a': 0})
        elif 'clearStage' in b.get('stageSetup', ()):
            S.update(bg=None, cg=None, actorFx=None, particle=None)
        for k in list(S['sway']):
            w = S['sway'][k]
            if w['stop'] == b['id']:
                A = S['actors'].get(k)
                if A:
                    A[w['ax']] = w['base']
                del S['sway'][k]
        F = {'actors': copy.deepcopy(S['actors']), 'cover': dict(S['cover']), 'bg': S['bg'], 'cg': S['cg']}
        acts = b['actions']
        if not F['cg'] and any(a['target'] == 'stage' and a['type'] == 'cg' for a in acts):
            S['cgx'] = {'x': 0, 'y': 0, 's': 100}
        if b.get('originalAsyncFade'):
            S['cover'] = {'color': '#000', 'a': 0}
        if b['kind'] == 'transition':
            m = b.get('method')
            if b.get('originalMaskCover') or m == 'color_out':
                S['cover'] = native_cover(b.get('originalMaskCover') or b['originalCoverColor'])
            elif m in ('black_out', 'white_out'):
                S['cover'] = {'color': '#fff' if m.startswith('white') else '#000', 'a': 1}
            elif m == 'reveal' or (m == 'mask' and self.data.get('originalHcb')):
                S['cover'] = {'color': F['cover']['color'], 'a': 0}
            elif m in ('black_return', 'white_return'):
                S['cover'] = {'color': '#fff' if m.startswith('white') else '#000', 'a': 0}
            elif m == 'dissolve':
                S['cover'] = {'color': '#888', 'a': 0}
        keep = S['cg_keep']
        cxa = next((a for a in acts if a['target'] == 'stage' and a['type'] == 'cgexit'), None)
        for a in acts:
            if a['type'] == 'enter':
                self._apply_action(S, F, a, sc)
        for a in acts:
            if a['type'] == 'cgexit':
                tx, _src = cg_tx(b, a)
                if tx is None:
                    self._apply_action(S, F, a, sc)
                else:
                    # 选了转场的 CG 退场：回到显示 CG 之前保留的舞台（背景与模糊），不留黑 / 白场（旧的 color 不再使用）
                    S['cg'], S['cgx'] = None, {'x': 0, 'y': 0, 's': 100}
                    S['bg'], S['blur'] = (keep['bg'], keep['blur']) if keep else (S['bg'], 0)
                    self._tx_cover(S, F, tx)
        if cxa and not S['cg'] and not any(a['target'] == 'stage' and a['type'] == 'cg' for a in acts):
            cxs = {'bg', 'bgblur', 'enter', 'exit', 'swap', 'expr', 'camera', 'move', 'scale', 'depth', 'tilt'}
            setup = b['kind'] == 'wait' and any(not (a['target'] == 'stage' and a['type'] == 'cgexit') and a['target'] != 'audio'
                                                and not (a.get('dur', 0) > 0) and a['type'] in cxs for a in acts)
            if setup:
                S['bg'] = keep['bg'] if keep else F['bg']
                S['blur'] = keep['blur'] if keep else 0
            S['cg_keep'] = None

        def first(a):
            return a['type'] == 'swap' or (a['target'] == 'stage' and a['type'] == 'bg')
        for a in acts:
            if first(a):
                self._apply_action(S, F, a, sc)
        for a in acts:
            if a['type'] not in ('enter', 'cgexit') and not first(a):
                self._apply_action(S, F, a, sc)
        for t, r in anchor_plan(acts).items():       # 缩放 / 景深改变锚点投影；同拍移动按最终缩放 / 景深落在目标
            A, FA = S['actors'].get(t), F['actors'].get(t)
            if A and FA:
                mv = r['mv']
                if mv:
                    segs = move_segments(mv)
                    if segs is not None:
                        dx, dy = move_segments_total(segs)
                        mv = (FA['x'] + dx, FA['y'] + dy)
                    else:
                        mv = (mv['p']['x'], mv['p']['y'] if mv['p'].get('y') is not None else FA['y'])
                A['x'], A['y'] = anchor_at(FA, A, mv, 1.0, (A['sx'], A['sy'], A['z']), self.cam_d())
                if 'gesture' in r:
                    dx, dy = move_segments_total(move_segments(r['gesture']))
                    A['x'] += dx
                    A['y'] += dy
        for a in acts:
            self.apply_native_entry(S, a)
            if a['type'] == 'sway' and is_obj(a.get('p')) and a['target'] in S['actors']:
                ax = 'y' if a['p'].get('axis') == 'y' else 'r'
                S['sway'][a['target']] = {'ax': ax, 'base': F['actors'][a['target']][ax], 'p': a['p'],
                                          'stop': a['p'].get('stopBeat'), 'from': b['id']}
            elif a['target'] == 'stage' and a['type'] == 'cg' and cg_tx(b, a)[1] == 'action':
                self._tx_cover(S, F, cg_tx(b, a)[0])     # 遮盖 / 揭开的 CG 转场：结束时的遮盖状态
        if b.get('originalClearAfter'):
            clear_after_fade(S)
        if not S['cg']:
            S['cgx'] = {'x': 0, 'y': 0, 's': 100}

    @staticmethod
    def _tx_cover(S, F, tx):
        """CG 转场结束时的黑 / 白遮盖：只遮盖＝保持遮住，只揭开＝揭开；其他方式一次完成，不改变遮盖。"""
        ty = tx.get('type')
        if ty in ('black_out', 'white_out'):
            S['cover'] = {'color': '#fff' if ty == 'white_out' else '#000', 'a': 1}
        elif ty == 'reveal':
            S['cover'] = {'color': F['cover']['color'], 'a': 0}

    @staticmethod
    def apply_portrait_mask(sc, beat, state):
        # 只处理输出帧。下一拍仍按原作的表情、换装、位置与退场记录演算。
        mask = sc.get('hiddenPortrait')
        line = beat.get('originalLine')
        if mask and line and mask['first'] <= line <= mask['last']:
            actor = state['actors'].get(mask['actor'])
            if actor:
                actor['vis'] = False
                actor['alpha'] = 0

    def stage_state(self, sc, picks, beat_id=None):
        """选中节拍结束时的舞台状态（beat_id 为 None＝开场布置）。只用于布局参考。"""
        S = self.initial_state(sc)
        if not beat_id:
            return S
        ic = None                                     # 还在走的持续镜头：按时间轴取这一拍结束时的取景（不是镜头的终点）
        for B in self.timing(sc, picks).beats:
            if ic is not None and intro_cam_ends(B.b, ic):
                S['cam'], ic = intro_cam_end(ic), None
            self._apply_beat(S, B.b, sc)
            ca = next((a for a in B.b['actions'] if is_obj(a) and a.get('target') == 'camera'), None)
            if ca is not None:
                f = intro_camera_from(ca)
                ic = {'start': B.start, 'from': f, 'a': ca} if f else None
            if ic is not None:
                S['cam'], done = intro_cam_at(ic, B.end)
                if done:
                    ic = None
            if B.b['id'] == beat_id:
                S['text'] = self._beat_text(B.b, picks)
                for act in B.b['actions']:
                    if act['type'] == 'stageFx' and act['p']['effect'] == 'eyecatch':
                        q = act['p']
                        S['stageFx']['eyecatch'] = dict(q, ms=q['inMs'] + q['titleMs'], duration=act['dur'])
                self.apply_portrait_mask(sc, B.b, S)
                return S
        return S

    def _beat_text(self, b, picks):
        k = b['kind']
        if k == 'line':
            return {'kind': 'line', 'speaker': b['speaker'], 'text': b['text']}
        if k == 'choice':
            return {'kind': 'choice', 'prompt': b.get('prompt', ''), 'options': [o.get('label', '') for o in b.get('options', [])],
                    'pick': self.pick_of(b, picks) if b.get('options') else -1}
        if k == 'intro':
            return {'kind': 'intro', 'text': b.get('text', ''), 'align': b.get('align', 'center'),
                    'color': b['color'] if full(INTRO_COLOR_RE, b.get('color')) else '#ffffff',
                    'size': b['fontSize'] if is_int(b.get('fontSize')) else INTRO_DEF['fontSize']}
        if k == 'movie':
            return {'kind': 'movie', 'movie': b.get('movie')}
        if k == 'ed':
            return {'kind': 'ed', 'image': b.get('image'), 'mode': b.get('mode')}
        if k == 'transition':
            return {'kind': 'transition', 'method': b.get('method'), 'dur': b.get('dur')}
        return {'kind': k}

    def viewport(self, sc=None):
        """舞台画幅：优先用工程里角色 nativeSize.target_viewport 的实际值；没有时用现行 Studio 编辑空间 1280×720。"""
        def collect(scenes):
            c = Counter()
            for s in scenes:
                for a in s['actors']:
                    n = a.get('nativeSize')
                    tv = n.get('target_viewport') if is_obj(n) else None
                    if isinstance(tv, list) and len(tv) == 2 and all(is_int(v) and v > 0 for v in tv):
                        c[(int(tv[0]), int(tv[1]))] += 1
            return c
        scope = '本场景'
        c = collect([sc]) if sc else Counter()
        if not c:
            c, scope = collect(self.scenes.values()), '工程中的其他场景'
        tv = getattr(self, 'target_vp', None)       # 所选输出目标能力的 camera.viewport（只属于本次会话，不写工程）
        if tv:
            return {'w': tv[0], 'h': tv[1], 'source': 'target', 'scope': tv[2], 'conflict': bool(c) and set(c) != {tv[:2]},
                    'all': sorted(set(c) | {tv[:2]})}
        if c:
            (w, h), _ = c.most_common(1)[0]
            return {'w': w, 'h': h, 'source': 'native', 'scope': scope, 'conflict': len(c) > 1,
                    'all': sorted(c)}
        return {'w': STAGE_W, 'h': STAGE_H, 'source': 'studio', 'scope': '', 'conflict': False, 'all': []}

    # ---- 出口与章节流程
    def tx_of(self, ex):
        t = ex.get('transition') if is_obj(ex) else None
        return (t, False) if t else (dict(TX_DEF), True)

    def exits(self, scene_id):
        """场景结束后的去向：[{kind, label, target, cross, broken, effects}]。顺序进入以章内顺序为准，章的最后＝结束。"""
        sc = self.scenes[scene_id]
        ex = sc['exit']
        ch, i = self.scene_pos(scene_id)
        out = []

        def edge(kind, label, target=None, effects=None):
            broken = target is not None and target not in self.scenes
            cross = bool(target and not broken and self.chapter_of(target) is not ch)
            out.append({'kind': kind, 'label': label, 'target': target, 'cross': cross, 'broken': broken,
                        'effects': effects or []})

        ty = ex['type']
        if ty == 'next':
            nx = ch['scenes'][i + 1] if ch and i + 1 < len(ch['scenes']) else None
            if nx:
                edge('next', '顺序进入下一场景', nx)
            else:
                edge('end', '本章最后一个场景：顺序进入＝章节结束（不自动进入下一章）')
        elif ty == 'end':
            edge('end', '章节结束')
        elif ty == 'jump':
            edge('jump', '跳转', ex['target'])
        elif ty == 'choice':
            for k, o in enumerate(ex['options']):
                edge('choice', f'选项 {k + 1}「{o["label"]}」', o['target'], o.get('effects'))
        elif ty == 'condition':
            edge('then', f'条件成立：{self.test_text(ex["test"])}', ex['then'])
            edge('else', '否则', ex['else'])
        return out

    def exit_badge(self, scene_id):
        """场景行右端的出口小标：→3 / ↗第2章 / ◇2 / ■ / ?"""
        E = self.exits(scene_id)
        ex = self.scenes[scene_id]['exit']
        to = [e['target'] for e in E if e['target'] and not e['broken']]
        broken = any(e['broken'] for e in E)
        if not to:
            return ('?' if broken else '■'), ('bad' if broken else 'end')
        cross = [t for t in to if self.chapter_of(t) is not self.chapter_of(scene_id)]
        if ex['type'] in ('choice', 'condition'):
            return f'◇{len(ex["options"]) if ex["type"] == "choice" else 2}', ('x' if cross else 'fork')
        if cross:
            return f'↗{tx_ch_name(self.chapter_of(cross[0]))}', 'x'
        _, j = self.scene_pos(to[0])
        return f'→{j + 1}', ''

    def chapter_exits(self, ch):
        """章节出口：本章哪些场景结束、哪些去别的章。"""
        ends, outs = [], []
        for i, sid in enumerate(ch['scenes']):
            for e in self.exits(sid):
                if e['kind'] == 'end':
                    ends.append((i, sid))
                elif e['cross']:
                    outs.append((i, sid, e['target']))
        return ends, outs

    # ---- 文字摘要
    def beat_kind_label(self, b):
        if b['kind'] == 'line':
            return '台词 · ' + self.line_speaker(b)
        if b['kind'] == 'transition':
            return TRANS_LABEL.get(b.get('method'), '转场')
        return BEAT_KIND.get(b['kind'], b['kind'])

    def beat_brief(self, b):
        k = b['kind']
        if k == 'line':
            return f'{self.line_speaker(b)}：{b["text"]}'
        if k == 'choice':
            return f'◇ 选项：{b.get("prompt", "")}'
        if k == 'intro':
            return f'引言：{b.get("text", "")}'
        if k == 'transition':
            m = b.get('method')
            return (f'{TRANS_LABEL.get(m, "转场")}{" " + str(b.get("mask")) if m == "mask" else ""} '
                    f'{fmt_val(b.get("dur"))} ms')
        if k == 'movie':
            m = b.get('movie')
            return f'OP 影片：{m["resource"] if m else "还没选影片"}'
        if k == 'ed':
            img = b.get('image')
            return f'图片字幕 ED：{self.asset(img)["res"] if img and self.asset(img) else "还没选图片"}'
        if is_num(b.get('dur')) and b['dur'] > 0:
            suffix = f'（{len(b["actions"])} 个动作）' if b['actions'] else ''
            return f'等待 {fmt_val(b["dur"])} ms{suffix}'
        return f'等待动作完成（{len(b["actions"])} 个动作）'

    def action_brief(self, sc, a, beat=None):
        t, ty, q = a['target'], a['type'], a['p']
        d = a.get('dur', 0)
        if t == 'audio':
            s = AU_OP.get(q.get('op'), q.get('op'))
            if au_plays(q):
                d0 = self.audio_assets.get(q.get('asset'), {})
                s += (' 环境声 ' if d0.get('archive') == 'se_env.bin' else ' ') + d0.get('name', str(q.get('asset')))
            if q.get('loop'):
                s += ' · 循环'
            if q.get('fadeInMs'):
                s += f' · 淡入 {q["fadeInMs"]}ms'
            if q.get('op') == 'stop':
                if a.get('stopArchive') == 'se_env.bin':
                    s += '环境声'
                return (s + ' ' + a.get('stopResource', '')).rstrip() + f' · {fmt_val(d)}ms'
            return s + f' · 音量 {fmt_val(q.get("volume"))}'
        if t == 'camera':
            display = fmt_seg_num if self.data.get('originalHcb') else fmt_val
            return f'镜头 {display(q.get("zoom"))}% · ({display(q.get("cx"))}, {display(q.get("cy"))}) · {fmt_val(d)}ms'
        if t == 'cgview':
            return f'CG 构图 {fmt_val(q.get("s"))}% · ({fmt_val(q.get("x"))}, {fmt_val(q.get("y"))})' + self.cg_tx_brief(sc, a, beat)
        if t == 'stage':
            if ty == 'bg':
                a0 = self.asset(q.get('bg'))
                return f'背景 {a0["res"] if a0 else q.get("bg")} · {fmt_val(d)}ms'
            if ty == 'cg':
                a0 = self.asset(q.get('cg'))
                return f'CG {a0["res"] if a0 else q.get("cg")}' + (self.cg_tx_brief(sc, a, beat) or f' · {fmt_val(d)}ms')
            if ty == 'bgblur':
                return f'背景模糊 {fmt_val(q.get("amount"))}'
            if ty == 'cgexit':
                tb = self.cg_tx_brief(sc, a, beat)
                return f'CG 退场{tb}' if tb else f'CG 退场（{"白" if q.get("color") == "white" else "黑"}）{fmt_val(d)}ms'
            if ty == 'stageFx':
                if q['effect'] == 'eyecatch':
                    return f"幕间动画 · {fmt_val(d)}ms"
                if q['effect'] == 'shake' and 'axis' in q:
                    return f"震动 · {SHAKE_DIR[q['axis']]} × {q['cycles']} · {fmt_val(d)}ms"
                if q['effect'] == 'illustration':
                    if 'planes' in q:
                        return f"共用图层清理 · 平面 {q['planes'][0]}–{q['planes'][1]}"
                    return '插图 · 退场' if q['op'] == 'stop' else f"插图 · {len(q['layers'])} 层"
                if q['effect'] == 'framelessText':
                    return '隐藏台词框' if q['op'] == 'start' else '恢复台词框'
                name = {'halo': '光晕', 'screenLight': '光影叠层', 'lightPlane': '环境光影', 'vignette': '暗角',
                        'stars': '星光闪烁', 'speed': '速度线',
                        'impact': '打击闪光', 'shake': '整屏震动'}[q['effect']]
                return name + (' · 停止' if q['op'] == 'stop' else '')
            if ty == 'particle':
                return f'粒子 · 开始 #{fmt_val(q.get("preset"))}' if q.get('op') == 'start' else '粒子 · 停止'
        if ty == 'tint':
            return '调色 ' + '/'.join(str(q[k]) for k in 'rgb') + '%'
        if ty == 'actorFx':
            if q.get('preset') in FLASH_TIMING:
                label = '快速闪光' if q['preset'] == 23 else '角色闪光'
                return label + (' · 循环' if q['loop'] else '')
            return '停止特效' if q['op'] == 'stop' else ('气泡闪动' if q['preset'] == 6 else '惊叹闪光')
        lab = TYPE_LABEL.get(ty, ty)
        if ty in ('enter', 'exit') and a.get('nativeMode') and q.get('preset') == 'fade':
            side = {1:'右侧', 2:'左侧', 3:'下方', 4:'上方', 5:'右下', 6:'左下',
                    7:'右上', 8:'左上', 10:'后方', 11:'前方', 12:'下后方',
                    13:'下前方', 14:'左后方', 15:'左前方'}.get(a['nativeMode'], '')
            return ('气泡' if a.get('bubbleSide') else '') + side + lab + f' · {fmt_val(d)}ms'
        if ty == 'enter':
            return f'{lab} · {ENTER_LABEL.get(q.get("preset"), q.get("preset"))} {fmt_val(d)}ms'
        if ty == 'exit':
            return f'{lab} · {EXIT_LABEL.get(q.get("preset"), q.get("preset"))} {fmt_val(d)}ms'
        if ty == 'move':
            segs = move_segments(a)
            if segs is not None:
                return move_segments_brief(segs, d)
            return f'{lab} → x {fmt_val(q.get("x"))}' + ('' if q.get('y') is None else f', y {fmt_val(q.get("y"))}')
        if ty == 'fade':
            return f'{lab} → {fmt_val(q.get("alpha"))}'
        if ty == 'scale':
            return f'{lab} {fmt_val(q.get("sx"))}% × {fmt_val(q.get("sy"))}%'
        if ty == 'depth':
            return f'{lab} Z {fmt_val(q.get("z"))}'
        if ty == 'tilt':
            return f'{lab} {q.get("r", 0) / 20:g}°' if is_num(q.get('r')) else lab
        if ty == 'expr':
            return f'{lab} → #{fmt_val(q.get("expr"))}'
        if ty == 'swap':
            nb = self.body(q.get('body'))
            return f'{lab} → {nb["label"] if nb else q.get("body")}'
        if ty == 'sway':
            ax = 'y' if q.get('axis') == 'y' else 'r'
            return f'{SWAY_LABEL[ax]} {fmt_val(q.get("amp"))}{SWAY_AX[ax]["unit"]}'
        if ty == 'nod':
            if a.get('originalPreset') == 1:
                return f'受击回弹 · {fmt_val(d)}ms'
            u, tm, _legacy = nod_mode(q)
            return (f'{lab} {fmt_val(q.get("amp"))} {"脚本单位" if u == "script" else "像素"} · '
                    + ('原作时长' if tm == 'original' else f'{fmt_val(d)}ms'))
        return lab

    def cg_tx_brief(self, sc, a, b=None):
        """CG 动作上的转场（时间轴色块与动作列表）：' · 遮罩 diss08 · 800ms' / ' · 由转场节拍负责' / ' · 与 CG 加载共用转场'；
        没有指定＝''（沿用原来的 CG 渐显）。"""
        q = a.get('p') if is_obj(a.get('p')) else {}
        if b is None and is_str(a.get('id')):
            _, b = self.find_action(sc, a['id'])
        t = q.get('transition')
        if t is not None:
            why = cg_tx_problem(t)
            return ' · 转场无效（保留原值）' if why else f' · {cg_tx_text(t)}'
        if b is not None and b.get('kind') == 'transition':
            return ' · 由转场节拍负责'
        if b is not None and a.get('type') == 'cgxf' and any(
                is_obj(y) and y.get('target') == 'stage' and y.get('type') == 'cg' and is_obj(y.get('p'))
                and y['p'].get('transition') is not None for y in b['actions']):
            return ' · 与 CG 加载共用转场'
        return ''

    def scene_issue_notes(self, sc):
        """载入检查之外、只读查看时值得提示的情况（短中文）。"""
        notes = []
        if not sc['beats']:
            notes.append('这个场景还没有节拍（空场景）')
            return notes
        seen = set()
        entries = []
        beat_ids = set()

        def walk(arr, prefix, d):
            for i, b in enumerate(arr):
                if not is_obj(b) or id(b) in seen:
                    continue
                seen.add(id(b))
                lab = str(i + 1) if prefix is None else f'{prefix} 第 {i + 1} 拍'
                beat_ids.add(b['id'])
                entries.append((b, lab))
                if is_track_choice(b) and d < NEST_WALK:
                    for k, o in enumerate(b['options']):
                        walk(o['beats'], f'{lab} · 选项 {k + 1}', d + 1)

        walk(sc['beats'], None, 0)
        for b, lab in entries:
            for a in b['actions']:
                if a['type'] == 'sway' and is_obj(a.get('p')):
                    sb = a['p'].get('stopBeat')
                    if not sb:
                        notes.append(f'节拍 {lab}：持续运动还没有选停止节拍')
                    elif sb not in beat_ids:
                        notes.append(f'节拍 {lab}：持续运动的停止节拍「{sb}」不存在（参照断开）')
            if b['kind'] == 'line' and b['speaker'] not in SPEAKER_FIXED and not self.char(b['speaker']):
                notes.append(f'节拍 {lab}：说话人「{b["speaker"]}」不存在')
        return notes


def load_project(path):
    """返回 (Project 或 None, LoadResult)。失败时调用方保留当前工程。"""
    R = load_project_file(path)
    return (Project.from_result(R) if R.ok else None), R


def load_project_text(text, name='（内存）'):
    R = parse_project_text(text)
    R.name = name
    return (Project.from_result(R) if R.ok else None), R

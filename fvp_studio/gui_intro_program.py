"""Explicit native opening pages; preview timings are not engine parameters."""
from .camera_zoom_limits import ZOOM_MIN, ZOOM_SCHEMA_MAX

PAGE = 'GuiIntroPage'
END = 'GuiIntroEnd'
CAMERA = 'GuiIntroCamera'
KINDS = {PAGE, END, CAMERA}
MAX_CAMERA_MS = 600000
PREVIEW_FIELDS = {'fadeInMs', 'holdMs', 'fadeOutMs', 'waitClick', 'align',
                  'color', 'fontSize', 'charIntervalMs'}


def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label}须为 {low}～{high} 的整数。')
    return value


def framing(value):
    if not isinstance(value, dict) or set(value) != {'cx', 'cy', 'zoom'}:
        raise ValueError('持续镜头起点须包含 cx、cy、zoom。')
    return dict(cx=integer(value['cx'], 0, 1280, '取景 X'),
                cy=integer(value['cy'], 0, 720, '取景 Y'),
                zoom=integer(value['zoom'], ZOOM_MIN, ZOOM_SCHEMA_MAX, '镜头倍率'))


def event_values(kind, fields):
    if not isinstance(fields, dict):
        raise ValueError('引言事件须为对象。')
    if kind == END:
        if fields:
            raise ValueError('结束引言不接受额外参数。')
        return {}
    if kind == PAGE:
        from .gui_native_preflight import ident
        if set(fields) != {'line_id', 'text', 'native_presentation'}:
            raise ValueError('引言事件字段不完整。')
        text, presentation = fields['text'], fields['native_presentation']
        if not isinstance(text, str) or not text.strip() or '\0' in text or len(text) > 4096:
            raise ValueError('引言文字须为 1～4096 字且不含空字符。')
        if (not isinstance(presentation, dict) or set(presentation) != {'mode', 'textSpeed'}
                or presentation['mode'] != 'original'):
            raise ValueError('导出引言须明确选择原作样式：nativePresentation={mode:"original",textSpeed:null}；网页样式仍单独保留。')
        speed = presentation['textSpeed']
        if speed is not None:
            # Only the historically reviewed setting is currently calibrated.
            if type(speed) is not int or speed != 4000:
                raise ValueError('原生引言速度目前支持原作默认 null 或已核对的逐字档 4000；不能使用每字毫秒数代替。')
        return dict(line_id=ident(fields['line_id'], '引言 ID'), text=text,
                    native_presentation=dict(mode='original', textSpeed=speed))
    if kind == CAMERA:
        if set(fields) != {'from', 'to', 'duration_ms', 'curve'}:
            raise ValueError('持续镜头事件字段不完整。')
        curve = integer(fields['curve'], 2, 3, '镜头曲线')
        return {'from': framing(fields['from']), 'to': framing(fields['to']),
                'duration_ms': integer(fields['duration_ms'], 200, MAX_CAMERA_MS, '持续镜头时长'),
                'curve': curve}
    raise ValueError('未知引言事件。')


def validate_events(events):
    """Native intro state cannot leak into a local alternative/CG/movie."""
    from .native_scene_choice_tracks import KINDS as CHOICES
    from .gui_native_cg import KINDS as CG
    active = False
    branch_depth = 0
    for event in events:
        kind = event['kind']
        if kind in {'GuiChoice', 'Choice'}:
            branch_depth += 1
        if kind in KINDS:
            event_values(kind, {k: v for k, v in event.items() if k != 'kind'})
            if branch_depth:
                raise ValueError('原作引言暂不放入场景内选项轨道；请使用独立场景及场景出口连线。')
            active = kind != END
        elif active and kind in CHOICES | CG | {'Text', 'Speech', 'GuiVoiceLine', 'GuiMovie', 'Scene', 'End', 'GuiNativeChapterExit'}:
            raise ValueError('引言须先结束，再进入台词、选项、CG、影片或下一场景。')
        if kind in {'GuiChoiceEnd', 'ChoiceEnd'}:
            branch_depth -= 1
    if active:
        raise ValueError('引言缺少结束事件。')

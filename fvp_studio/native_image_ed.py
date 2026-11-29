"""An authored image-credit beat is a temporary 2D sprite on the native stage."""
from __future__ import annotations

import math
from pathlib import PurePosixPath
import struct
import zlib

from .gui_graphics import ARCHIVES, MAX_DECODE_BYTES, MAX_PIXELS
from .gui_runtime import ID_RE, SHA_RE, fingerprint
from .hoshimemo_scene_hook import HOSHIMEMO_SCENE_HOOK_ABI, _push_global, _pop_global
from .native_graphics_imports import default_archive
from .native_import_size_discovery import extract_exe_viewport
from .native_read_session import shared_document_read
from .performance_compile import sha
from .portrait_emitter import _encode_push


KIND = 'GuiImageED'
MODES = ('still', 'scroll')
IMAGE_FIELDS = ('source', 'category', 'archive', 'resource', 'frame', 'frame_count',
                'width', 'height', 'entry_index', 'sha256')


def image_fields(image):
    if not isinstance(image, dict) or any(k not in image for k in IMAGE_FIELDS):
        raise ValueError('请为图片字幕 ED 选择已登记的背景或 CG。')
    image = {k: image[k] for k in IMAGE_FIELDS}
    name = image['resource']
    if (not isinstance(image['source'], str) or not ID_RE.fullmatch(image['source'])
            or not isinstance(image['category'], str) or image['archive'] not in ARCHIVES.get(image['category'], ())
            or not isinstance(name, str) or not 0 < len(name) <= 256 or '\0' in name
            or not isinstance(image['sha256'], str) or not SHA_RE.fullmatch(image['sha256'])):
        raise ValueError('ED 图片的来源或登记指纹不完整，请重新选择。')
    if (any(type(image[k]) is not int for k in ('width','height','frame','frame_count','entry_index'))
            or min(image['width'], image['height']) <= 0 or image['width'] * image['height'] > MAX_PIXELS
            or not 0 <= image['frame'] < image['frame_count'] <= 256 or image['entry_index'] < 0):
        raise ValueError('ED 图片的帧或画布尺寸无效。')
    image['sha256'] = image['sha256'].lower()
    return image


def event_values(fields):
    if fields.get('mode') not in MODES or type(fields.get('duration_ms')) is not int or not 500 <= fields['duration_ms'] <= 1800000:
        raise ValueError('图片字幕 ED 需要静止或向上滚动，时长为 500～1800000 毫秒。')
    return dict(image=image_fields(fields.get('image')), mode=fields['mode'], duration_ms=fields['duration_ms'])


def selected_frame(payload, meta, frame):
    """Keep original channel/alpha bytes. Discard atlas offsets and other frames."""
    expected = meta['raw_length']
    if expected > MAX_DECODE_BYTES:
        raise ValueError('ED 图片超出可解码大小。')
    inflater = zlib.decompressobj()
    try:
        pixels = inflater.decompress(payload[44:], expected + 1)
    except zlib.error as exc:
        raise ValueError('ED 图片压缩数据损坏。') from exc
    if len(pixels) != expected or not inflater.eof:
        raise ValueError('ED 图片解压后的尺寸与登记不一致。')
    if meta['kind'] != 2 and payload[24:32] == bytes(8):
        return payload
    header = bytearray(payload[:44])
    header[24:32] = bytes(8)
    if meta['kind'] != 2:
        return bytes(header) + payload[44:]
    stride = meta['width'] * meta['height'] * 4
    struct.pack_into('<I', header, 4, stride)
    struct.pack_into('<H', header, 18, 1)
    struct.pack_into('<I', header, 32, 0)
    return bytes(header) + zlib.compress(memoryview(pixels)[frame * stride:(frame + 1) * stride])


def image_key(image):
    return tuple(image[k] for k in IMAGE_FIELDS)


def bind_black_background(imports, viewport):
    """An ED created without a set gets an opaque black native background."""
    width, height = viewport
    if not (0 < width <= 65535 and 0 < height <= 65535 and width * height <= MAX_PIXELS):
        raise ValueError('ED 黑底超出目标画幅大小。')
    archive = default_archive(imports.routes['background'])
    name = f'FVP_GUI_ED_BLACK_{width}X{height}'
    if name not in imports.payloads.get(archive, {}):
        size = width * height * 3
        header = struct.pack('<4sII4sHHHH20x', b'hzc1', size, 32, b'NVSG', 0x100, 0, width, height)
        imports._queue(archive, {name: header + zlib.compress(bytes(size), level=1)})
        imports.normalized_ed_archives.add(archive)
    return dict(target_archive=archive, target_resource_name=name, kind=0, frame_count=1,
                generated='ed_black', width=width, height=height)


def bind_images(runtime, target, imports, events):
    bound = {}
    cg_routes = None
    for event in events:
        if event['kind'] != KIND:
            continue
        image = event_values(event)['image']
        key = image_key(image)
        if key in bound:
            continue
        _, path, stamp, index, payload, meta = runtime.graphics._entry(
            image['source'], image['category'], image['archive'], image['resource'])
        if (image['entry_index'] != index or any(image[k] != meta[k] for k in ('width','height','frame_count'))
                or sha(payload) != image['sha256']):
            raise ValueError('ED 图片与登记时的条目、帧数、画布或内容不同，请重新选择。')
        single = selected_frame(payload, meta, image['frame'])
        if imports._freeze(path) != path or fingerprint(path) != stamp:
            raise ValueError('读取 ED 图片时原作档案发生变化。')
        routes = imports.routes['background']
        if image['category'] == 'cg' and path.parent == imports.root and cg_routes is None:
            from .native_cg_backend import NativeCGBackend
            try:
                cg_routes = NativeCGBackend(target.context).archive_selectors
            except (ValueError, KeyError):
                cg_routes = {}
        same_pack = path.parent == imports.root and (path.name.casefold() in routes or path.name.casefold() in (cg_routes or {}))
        name = image['resource']
        direct = (same_pack and single is payload and name not in {'.','..'}
                  and not any(c in name for c in ('/', '\\', ':')) and name.isascii()
                  and len(name) <= 200)
        archive = path.name.casefold() if direct else default_archive(routes)
        if not direct:
            name = 'FVP_GUI_ED_' + image['sha256'] + '_' + str(image['frame'])
            imports._queue(archive, {name: single})
            if single is not payload:
                imports.normalized_ed_archives.add(archive)
        bound[key] = dict(target_archive=archive, target_resource_name=name,
                          resource_path=PurePosixPath(archive).stem + '/' + name,
                          frame=image['frame'], source_sha256=image['sha256'],
                          registered_resource=image['resource'], imported=not direct,
                          selected_frame_pixels_preserved=True, image_resampled=False)
    return bound


@shared_document_read
def _reserved_literals(document):
    return frozenset(i.operands['value'] for i in document.instructions
                     if i.mnemonic in ('push_i8','push_i16','push_i32') and 0 < i.operands['value'] < 4096)


class NativeImageED:
    def __init__(self, target):
        from .native_cg_primitive_groups import NativeCGPrimitiveGroups
        self.target = target
        source, analysis = target.context.document, target.context.analysis_document
        self.encoding = source.encoding
        self.table = {s.name: (i, s.args) for i, s in enumerate(source.header.syscalls)}
        self.window_hide = self.window_restore = self.reset_name = self.redraw_name = b''
        self.name_snapshot = None
        if analysis.source_sha256 == HOSHIMEMO_SCENE_HOOK_ABI.clean_source_sha256:
            # Hoshi HD's message-close and message-open routines toggle these
            # five groups together. The normal message printer uses layer 5 for
            # the name. Only use the reviewed script and its matching translation.
            for start, end in ((0x37423, 0x37446), (0x4CECF, 0x4CEFD),
                               (0x4C877, 0x4C8A5), (0x4F259, 0x4F266)):
                if analysis.original_bytes[start:end] != source.original_bytes[start:end]:
                    raise ValueError('当前脚本的消息窗或姓名栏与已核对的星空 HD 演出不同。')
            if self.table.get('PrimSetDraw', (None,None))[1] != 2:
                raise ValueError('尚未绑定 ED 的消息窗绘制操作。')
            self.window_hide = source.original_bytes[0x4CECF:0x4CEFD]
            # G65 is the game's own message visibility flag. Leave it untouched
            # while drawing credits, so an originally closed window stays closed.
            draw = b'\x03' + struct.pack('<H', self.table['PrimSetDraw'][0])
            self.window_restore = b''.join(_encode_push(group, self.encoding) + _push_global(65) + draw
                                           for group in (4, 3, 2, 1, 551))
            self.redraw_name = source.original_bytes[0x4F259:0x4F266]
            self.reset_name = b''.join(_encode_push(value, self.encoding) + _pop_global(g)
                for g,value in ((218,0), (224,None), (225,None), (276,None), (277,None)))
            self.reset_name += source.original_bytes[0x4F259:0x4F25E]  # TextClear(5)
        required = dict(GraphLoad=2, PrimSetSprt=4, PrimGroupIn=2, PrimGroupOut=1, PrimSetNull=1,
                        PrimSetDraw=2, PrimSetOP=3, PrimSetZ=2, PrimSetXY=3, PrimSetRS=3,
                        PrimSetAlpha=2, ThreadWait=1)
        if len(self.table) != len(source.header.syscalls) or any(self.table.get(n, (None,None))[1] != a for n,a in required.items()):
            raise ValueError('此目标未配齐 ED 需要的二维图层调用。')
        self.modes = list(MODES) if self.table.get('MotionMove', (None,None))[1] == 8 and self.table.get('MotionMoveStop', (None,None))[1] == 1 else ['still']
        executable = (target.root / target.executable).read_bytes()
        self.viewport = tuple(extract_exe_viewport(executable, analysis.header.game_mode)['viewport'])
        limit = min(4095, NativeCGPrimitiveGroups(executable).report()['primitive_range'][1])
        used = _reserved_literals(analysis) | _reserved_literals(source)
        self.slot = next((s for s in range(limit, max(0, limit - 128), -1) if s not in used), None)
        if self.slot is None:
            raise ValueError('找不到与目标脚本资源分开的 ED 图层。')

    def capability(self):
        return dict(supported=True, modes=list(self.modes), viewport=list(self.viewport),
                    native_state_pair_required=True, runtime_verified=False)

    def save_speaker(self, code, storage):
        if self.reset_name:
            ids = [218, 224, 225, 276, 277]
            self.name_snapshot = storage.reserve(dict(snapshot=b''.join(_push_global(g) for g in ids),
                restore=b''.join(_pop_global(g) for g in reversed(ids)), report=dict(global_ids=ids)),
                'image_ed_source_speaker')
            code.extend(self.name_snapshot['snapshot'])

    def restore_speaker(self, code):
        if self.name_snapshot:
            code.extend(self.name_snapshot['restore'] + self.redraw_name)

    def emit(self, output, event, bound):
        value = event_values(event)
        image, mode, duration = value['image'], value['mode'], value['duration_ms']
        if mode not in self.modes or image_key(image) not in bound:
            raise ValueError('ED 的模式或图片未配对。')
        resource = bound[image_key(image)]
        w, h = image['width'], image['height']
        vw, vh = self.viewport
        # Studio designs on a 1280-wide stage. The target viewport can be 4:3.
        canvas_unit = vw / 1280
        scale = min(canvas_unit, vw/w, vh/h) if mode=='still' else min(canvas_unit, vw/w)
        factor = math.floor(scale*1000 + .5)
        if not 100 <= factor <= 10000:
            raise ValueError('ED 图像的目标缩放超出了原生范围。')
        sw, sh = round(w*factor/1000), round(h*factor/1000)
        x = (vw-sw)//2
        y, end = ((vh-sh)//2, (vh-sh)//2) if mode=='still' else (vh, -sh)
        if any(n < -32768 or n > 32767 for n in (x, y, end)):
            raise ValueError('ED 滚动坐标超出游戏图层的范围。')
        slot = self.slot
        def call(name, *args):
            index, count = self.table[name]
            if len(args) != count:
                raise ValueError('ED 图层调用参数数目不符。')
            for arg in args:
                output.extend(_encode_push(arg, self.encoding))
            output.extend(b'\x03' + struct.pack('<H', index))
        output.extend(self.window_hide)
        call('GraphLoad', slot, resource['resource_path'])
        call('PrimSetSprt', slot, slot, x, y)
        call('PrimSetDraw', slot, None)
        call('PrimSetOP', slot, 0, 0)
        call('PrimSetZ', slot, None)
        call('PrimSetRS', slot, 0, factor)
        call('PrimSetAlpha', slot, 255)
        call('PrimGroupIn', slot, 0)
        call('PrimSetDraw', slot, True)
        elapsed, pos, segments = 0, y, []
        while elapsed < duration:
            length = min(300000, duration-elapsed)
            elapsed += length
            new_pos = round(y+(end-y)*elapsed/duration)
            if mode == 'scroll':
                call('MotionMove', slot, x, pos, x, new_pos, length, 1, None)
            call('ThreadWait', length)
            if mode == 'scroll':
                call('MotionMoveStop', slot)
                call('PrimSetXY', slot, x, new_pos)
            segments.append(length)
            pos = new_pos
        call('PrimSetDraw', slot, None)
        call('PrimGroupOut', slot)
        call('PrimSetNull', slot)
        call('GraphLoad', slot, None)
        output.extend(self.window_restore)
        return dict(mode=mode, duration_ms=duration, start_xy=[x,y], end_xy=[x,end],
                    viewport=list(self.viewport), scale_per_mille=factor, segment_ms=segments,
                    source_frame=image['frame'], resource=resource['resource_path'], overlay_released=True,
                    message_hidden_during_credits=bool(self.window_hide))

"""Bounded PNG -> opaque-patch HZC pairs; encoding is not runtime acceptance."""
from dataclasses import dataclass
from io import BytesIO
import struct
import zlib

from PIL import Image, ImageChops, ImageFilter

from .bin_archive import hzc_metadata

MAX_PNG_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 24_000_000
MAX_FRAMES = 64
MAX_GROUP_PIXELS = 48_000_000
MAX_RAW_BYTES = 256 * 1024 * 1024
STRATEGY = "opaque_patch/1"
CODEC = "fvp-png-hzc-nvsg0100/1"
# Hoshi HD kind1/kind2 native headers: 32-byte NVSG header, version 0x100,
# reserved words zero; single-frame entries store frame_count=0.
HEADER = b"hzc1" + bytes(4) + struct.pack("<I", 32) + b"NVSG" + struct.pack("<H", 0x100) + bytes(26)


class PortraitConversionError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details


def reject(code, message, **details):
    raise PortraitConversionError(code, message, **details)


def decode_png(payload):
    if type(payload) is not bytes or not 33 <= len(payload) <= MAX_PNG_BYTES:
        reject("local_png_size", "PNG 文件大小须在 32 MiB 以内。")
    if (payload[:8] != b"\x89PNG\r\n\x1a\n" or payload[12:16] != b"IHDR"
            or payload[24:26] != b"\x08\x06"):
        reject("local_png_format", "请选择静态、8 位 RGBA 格式的 PNG 整图。")
    w, h = struct.unpack_from(">II", payload, 16)
    if not 0 < w <= 65535 or not 0 < h <= 65535 or w*h > MAX_PIXELS:
        reject("local_png_dimensions", "PNG 画布须在 2400 万像素及原生尺寸范围内。")
    try:
        with Image.open(BytesIO(payload)) as probe:
            if probe.format != "PNG" or probe.mode != "RGBA" or getattr(probe, "n_frames", 1) != 1:
                reject("local_png_format", "不支持动画 PNG 或非 RGBA 整图。")
            probe.verify()
        with Image.open(BytesIO(payload)) as source:
            source.load()
            return source.copy()
    except PortraitConversionError:
        raise
    except (OSError, ValueError, SyntaxError) as exc:
        reject("local_png_decode", "PNG 内容不完整或不能解码。", reason=str(exc)[:160])


def header_family(header):
    """Recognize only the sampled encoding family, never unknown reserved fields."""
    if len(header) != 44:
        return False
    probe = bytearray(header)
    for start, end in ((4, 8), (18, 28), (32, 36)):
        probe[start:end] = bytes(end-start)
    return bytes(probe) == HEADER


def _canonical(image):
    image = image.copy()
    invisible = image.getchannel("A").point(lambda a: 255 if a == 0 else 0)
    image.paste((0, 0, 0, 0), mask=invisible)
    return image


def _difference(a, b):
    channels = ImageChops.difference(a, b).split()
    combined = channels[0]
    for channel in channels[1:]:
        combined = ImageChops.lighter(combined, channel)
    return combined.getbbox()


def patch_rectangle(frames, margin=2):
    if type(margin) is not int or not 1 <= margin <= 8:
        reject("local_png_margin", "表情采样缓冲设置不受支持。")
    if not frames or len(frames) > MAX_FRAMES:
        reject("local_png_frames", "一套立绘须有 1～64 个表情。")
    w, h = frames[0].size
    if w*h*len(frames) > MAX_GROUP_PIXELS:
        reject("local_png_group_size", "整套立绘解码像素超过 4800 万，请减少帧数或画布。")
    if any(im.mode != "RGBA" or im.size != (w, h) for im in frames):
        reject("local_png_canvas", "同一套表情必须先对齐到相同 RGBA 画布。")
    base = _canonical(frames[0])
    rect = None
    for image in frames[1:]:
        changed = _difference(base, _canonical(image))
        if changed:
            rect = changed if rect is None else (
                min(rect[0], changed[0]), min(rect[1], changed[1]),
                max(rect[2], changed[2]), max(rect[3], changed[3]))
    if rect is None:
        # A repeated expression still needs an ordinary nontransparent parts layer.
        opaque = frames[0].getchannel("A").point(lambda a: 255 if a == 255 else 0)
        inner = opaque.filter(ImageFilter.MinFilter(2*margin+1))
        if w <= 2*margin or h <= 2*margin:
            reject("local_png_patch", "画布没有足够的不透明表情区域。")
        crop = inner.crop((margin, margin, w-margin, h-margin))
        index = crop.tobytes().find(b"\xff")
        if index < 0:
            reject("local_png_patch", "没有可用于原生表情层的不透明区域。")
        x, y = index % crop.width + margin, index // crop.width + margin
        rect = (x, y, x+1, y+1)
    left, top, right, bottom = (rect[0]-margin, rect[1]-margin, rect[2]+margin, rect[3]+margin)
    if left < 0 or top < 0 or right > w or bottom > h or left > 32767 or top > 32767:
        reject("local_png_patch_bounds", "表情变化过于靠近画布边缘，暂不能原生导出。")
    expanded = (left, top, right, bottom)
    for index, image in enumerate(frames):
        alpha = image.getchannel("A").crop(expanded)
        if alpha.getextrema() != (255, 255):
            histogram = alpha.histogram()
            reject("local_png_patch_alpha", "表情变化及缓冲区域含透明或半透明像素；仍可用于桌面预览。",
                   frame=index, nonopaque_pixels=sum(histogram[:255]), rectangle=list(expanded))
    return expanded


def encode_hzc(frames, *, kind, offset=(0, 0)):
    if kind not in (1, 2) or not frames or kind == 1 and len(frames) != 1:
        reject("local_hzc_pair", "原生身体须单帧，表情须为有效帧列表。")
    w, h = frames[0].size
    count = len(frames)
    if (not 0 < w <= 65535 or not 0 < h <= 65535 or w*h*count*4 > MAX_RAW_BYTES
            or any(im.mode != "RGBA" or im.size != (w, h) for im in frames)
            or len(offset) != 2 or any(type(v) is not int or not -32768 <= v <= 32767 for v in offset)):
        reject("local_hzc_dimensions", "原生立绘尺寸、偏移或解码大小超出范围。")
    header = bytearray(HEADER)
    struct.pack_into("<I", header, 4, w*h*count*4)
    struct.pack_into("<H", header, 18, kind)
    struct.pack_into("<HHhh", header, 20, w, h, *offset)
    struct.pack_into("<I", header, 32, count if kind == 2 else 0)
    compressor = zlib.compressobj(6)
    chunks = [bytes(header)]
    # Pillow's C conversion performs the same rounded premultiplication as the
    # existing codec. Avoid a Python loop for millions of imported pixels.
    for image in frames:
        raw = image.convert("RGBa").tobytes("raw", "BGRa")
        for start in range(0, len(raw), 256*1024):
            chunk = compressor.compress(raw[start:start+256*1024])
            if chunk:
                chunks.append(chunk)
    chunks.append(compressor.flush())
    return b"".join(chunks)


@dataclass(frozen=True)
class PortraitPair:
    body: bytes
    face: bytes
    rectangle: tuple
    canvas: tuple
    frames: int

    def describe(self):
        return dict(codec=CODEC, strategy=STRATEGY, canvas=dict(width=self.canvas[0], height=self.canvas[1]),
                    rectangle=list(self.rectangle), expression_count=self.frames, alpha_storage="premultiplied_bgra",
                    image_resampled=False, runtime_verified=False)


def convert_frames(frames, *, margin=2):
    rect = patch_rectangle(frames, margin)
    body = encode_hzc([frames[0]], kind=1)
    face = encode_hzc([im.crop(rect) for im in frames], kind=2, offset=rect[:2])
    # Metadata checks are bounded to newly encoded buffers, not game archives.
    hzc_metadata(body, validate_pixels=False)
    hzc_metadata(face, validate_pixels=False)
    return PortraitPair(body, face, rect, frames[0].size, len(frames))

"""Read-only GUI bridge to the shared, fail-closed native portrait importer.

Source registration selects files, never game-specific size rules. Browser
requests contain opaque registered IDs and exact BIN resource names, not paths.
No scene/session mutation, archive builder, compiler or installer is imported.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import struct
import sys
from threading import RLock
from urllib.parse import urlencode
import zlib

try:
    import numpy as _np
except ImportError:  # pragma: no cover - optional fast premultiplied BGRA path
    _np = None

from .bin_archive import archive_entry_table_file, hzc_metadata
from .performance_compile import resource_reference
from .performance_portrait_defaults import native_portrait_defaults, PORTRAIT_ARCHIVES
from .resource_builder import _decode_hzc_frame, decoded_bin_entry_image

SCHEMA = "fvp-gui-runtime/1"
SOURCE_SCHEMA = "fvp-gui-runtime-sources/1"
API_ROOT = "/api/gui-runtime/"
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
SHA_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
MAX_BODY_PIXELS = 24_000_000
MAX_FACE_PIXELS = 8_000_000
MAX_PORTRAIT_PAYLOAD_BYTES = 256 * 1024 * 1024
RAW_IMAGE_MAGIC = b"FVPIMG01"
RAW_FMT_ARGB32_PREMUL = 2
RAW_FMT_RGBA8888 = 3
_USE_NATIVE_PREMUL_BGRA = sys.byteorder == "little" and _np is not None
MAX_PNG_CACHE_ITEMS = 32
MAX_RAW_PORTRAIT_ITEMS = 64
MAX_RAW_PORTRAIT_BYTES = 256 * 1024 * 1024
MAX_RAW_BODY_ITEMS = 16


def _qt_color_tables():
    """Map a single channel to the same 8-bit value as Pillow BGRa -> Qt premultiplied."""
    values = _np.arange(256, dtype=_np.uint32)
    alpha = values[:, None]
    product = alpha * values
    straight_to_qt = ((product + (product >> 8) + 128) >> 8).astype(_np.uint8)
    unpremultiplied = _np.minimum(255, (values * 255) // _np.maximum(alpha, 1))
    native_to_qt = straight_to_qt[alpha, unpremultiplied]
    return straight_to_qt, native_to_qt


if _USE_NATIVE_PREMUL_BGRA:
    _STRAIGHT_TO_QT, _NATIVE_TO_QT = _qt_color_tables()
    _NATIVE_TO_QT_FLAT = _NATIVE_TO_QT.reshape(-1)


class _SegmentedPacket:
    """Zero-copy segmented binary payload for loopback HTTP responses."""
    __slots__ = ("parts", "_nbytes")

    def __init__(self, *parts):
        self.parts = parts
        self._nbytes = sum(len(part) for part in parts)

    def __len__(self):
        return self._nbytes

    def __bytes__(self):
        return b"".join(bytes(part) for part in self.parts)


def _normalize_native_slice(src_words, dst_words, dst_pixels):
    # Cache-friendly single-pass check: (w - 1) < 0xFEFFFFFF skips both
    # 0x00000000 (clean transparent) and >= 0xFF000000 (opaque) pixels.
    n = src_words.size
    if not n:
        return
    step = 65536
    u_buf = _np.empty(min(n, step), dtype=_np.uint32)
    m_buf = _np.empty(min(n, step), dtype=_np.bool_)
    c_one = _np.uint32(1)
    c_lim = _np.uint32(0xFEFFFFFF)
    c_min = _np.uint32(0x01000000)
    lut = _NATIVE_TO_QT_FLAT
    in_place = dst_words is src_words
    for i in range(0, n, step):
        j = min(i + step, n)
        k = j - i
        sw = src_words[i:j]
        dw = dst_words[i:j]
        u = u_buf[:k]
        m = m_buf[:k]
        _np.subtract(sw, c_one, out=u)
        _np.less(u, c_lim, out=m)
        if not in_place:
            dw[:] = sw
        if not m.any():
            continue
        # Some original portraits keep non-black RGB under hundreds of thousands
        # of transparent pixels. Clear those together; only edge pixels need a LUT.
        if int(_np.count_nonzero(m)) > (k >> 3):
            _np.less(dw, c_min, out=m)
            if m.any():
                dw[m] = 0
            _np.subtract(dw, c_one, out=u)
            _np.less(u, c_lim, out=m)
            if not m.any():
                continue
        idx = _np.flatnonzero(m)
        px = dst_pixels[i:j]
        rows = px[idx]
        pa = rows[:, 3].astype(_np.uint32) << 8
        rows[:, 0] = lut[pa | rows[:, 0]]
        rows[:, 1] = lut[pa | rows[:, 1]]
        rows[:, 2] = lut[pa | rows[:, 2]]
        px[idx] = rows


def _copy_and_normalize_native_body(src_pixels, dst_pixels):
    _normalize_native_slice(
        src_pixels.view(_np.uint32).reshape(-1),
        dst_pixels.view(_np.uint32).reshape(-1),
        dst_pixels.reshape(-1, 4),
    )


def _normalize_native_body(body_pixels):
    words = body_pixels.view(_np.uint32).reshape(-1)
    _normalize_native_slice(words, words, body_pixels.reshape(-1, 4))


def _blend_native_face(native_body, destination, face_img):
    # Composite only the face rectangle in straight alpha, just as the PNG path does.
    from PIL import Image
    patch = Image.frombytes("RGBA", face_img.size, native_body.tobytes(), "raw", "BGRa")
    patch.alpha_composite(face_img)
    rgba = _np.asarray(patch)
    destination[:, :, :3] = _STRAIGHT_TO_QT[rgba[:, :, 3:4], rgba[:, :, 2::-1]]
    destination[:, :, 3] = rgba[:, :, 3]


def _sha256_hex(data):
    return sha256(data).hexdigest()


def _portrait_aux_work(body_payload, face_payload, need_bytes):
    body_sha = sha256(body_payload).hexdigest()
    face_sha = sha256(face_payload).hexdigest()
    f_inf = zlib.decompressobj()
    f_raw = f_inf.decompress(memoryview(face_payload)[44:], need_bytes)
    return body_sha, face_sha, f_raw


class GuiRuntimeError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def integer(value, name, minimum, maximum):
    if isinstance(value, bool):
        raise GuiRuntimeError("invalid_request", f"{name} 必须为整数")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        result = int(value)
    else:
        raise GuiRuntimeError("invalid_request", f"{name} 必须为整数")
    if not minimum <= result <= maximum:
        raise GuiRuntimeError("invalid_request", f"{name} 超出允许范围")
    return result


def fingerprint(path: Path):
    stat = path.stat()
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size,
            stat.st_mtime_ns, stat.st_ctime_ns)


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    root: Path
    archive: str
    # Local registration only: the browser cannot supply script/executable
    # paths or change the target's text encoding in an export request.
    target_script: str | None = None
    target_executable: str | None = None
    target_encoding: str | None = None
    target_analysis_encoding: str | None = None
    target_hook_offset: int | None = None

    @property
    def path(self):
        return self.root / self.archive

    def descriptor(self):
        # Availability is cheap; source rule verification occurs on selection.
        return dict(id=self.id, name=self.name, archive=self.archive,
                    available=self.root.is_dir() and self.path.is_file())


def load_sources(path: Path, *, allow_empty=False) -> list[Source]:
    content = path.read_bytes()
    if len(content) > 1024 * 1024:
        raise GuiRuntimeError("invalid_config", "来源注册文件过大")
    config = json.loads(content)
    if not isinstance(config, dict) or config.get("schema") != SOURCE_SCHEMA:
        raise GuiRuntimeError("invalid_config", "来源注册格式或版本不正确")
    rows = config.get("sources")
    if not isinstance(rows, list) or (not rows and not allow_empty) or len(rows) > 64:
        raise GuiRuntimeError("invalid_config", "来源注册应含 1 至 64 项")
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise GuiRuntimeError("invalid_config", "来源注册项必须为对象")
        sid, name, root, archive = (row.get(key) for key in ("id", "name", "root", "archive"))
        if not isinstance(sid, str) or not ID_RE.fullmatch(sid) or sid in seen:
            raise GuiRuntimeError("invalid_config", "来源 ID 不合法或重复")
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise GuiRuntimeError("invalid_config", "来源显示名称不合法")
        if sid == "sakura" and name.strip() == "樱花开了":
            name = "樱花萌放"
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise GuiRuntimeError("invalid_config", "来源根目录必须为绝对路径")
        if not isinstance(archive, str) or archive not in PORTRAIT_ARCHIVES:
            raise GuiRuntimeError("invalid_config", "立绘档案须为 graph_bs.bin 或 graph.bin")
        seen.add(sid)
        options = {}
        for key, suffixes in (("target_script", {".hcb", ".bch"}),
                              ("target_executable", {".exe"})):
            value = row.get(key)
            if value is not None and (not isinstance(value, str) or not value
                    or any(c in value for c in ("/", "\\", ":", "\0"))
                    or Path(value).name != value or Path(value).suffix.casefold() not in suffixes):
                raise GuiRuntimeError("invalid_config", "目标脚本/程序须为游戏根目录直属文件名")
            options[key] = value
        for key in ("target_encoding", "target_analysis_encoding"):
            encoding = row.get(key)
            if encoding is not None:
                from .hcb import normalize_encoding
                try:
                    if not isinstance(encoding, str):
                        raise ValueError("编码须为字符串")
                    encoding = normalize_encoding(encoding)
                except ValueError as exc:
                    raise GuiRuntimeError("invalid_config", "目标文本编码不支持") from exc
            options[key] = encoding
        hook = row.get("target_hook_offset")
        if hook is not None and (type(hook) is not int or not 4 <= hook <= 0xFFFFFFFF):
            raise GuiRuntimeError("invalid_config", "目标剧情接入位置须为脚本中的整数偏移")
        options["target_hook_offset"] = hook
        result.append(Source(sid, name.strip(), Path(root).resolve(), archive, **options))
    return result


class GuiRuntime:
    def __init__(self, sources: list[Source]):
        self.sources = {source.id: source for source in sources}
        if len(self.sources) != len(sources) or (not sources and not getattr(self, "allow_empty_sources", False)):
            raise GuiRuntimeError("invalid_config", "来源不能为空或重复")
        self._catalogs = {}
        self._entry_maps = {}
        self._pngs = OrderedDict()
        self._raw_portraits = OrderedDict()
        self._raw_portrait_bytes = 0
        self._raw_bodies = OrderedDict()
        self._lock = RLock()
        self._aux_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fvp-aux")
        # Kept separate from native portrait size discovery and compilation.
        from .gui_graphics import GuiGraphics
        self.graphics = GuiGraphics(self)
        from .gui_speakers import GuiSpeakers
        self.speakers = GuiSpeakers(self)

    def health(self):
        return dict(ok=True, schema=SCHEMA, read_only=True, stage=[1280, 720],
                    capabilities=dict(background_blur_pair=True, portrait_catalog=True, native_size=True,
                                      native_position=True,
                                      portrait_png=True, speaker_catalog=True, speaker_info=True,
                                      speaker_avatar_png=True, graphics_catalog=True,
                                      graphics_png=True, native_compile=False,
                                      game_writeback=False),
                    sources=[self.graphics.descriptor(source) for source in self.sources.values()],
                    speaker_gui_contract=dict(schema='fvp-gui-native-speaker/1',
                        native_names=True, native_default_colour=True, genuine_backlog_avatar=True,
                        source='registered_hcb_native_calls', readonly=True,
                        body_name_matching=False, age_variant_guessing=False))

    def _source(self, source_id):
        if not isinstance(source_id, str) or not ID_RE.fullmatch(source_id):
            raise GuiRuntimeError("invalid_request", "来源 ID 不合法")
        source = self.sources.get(source_id)
        if source is None:
            raise GuiRuntimeError("source_not_found", "该来源尚未注册", 404)
        if not source.descriptor()["available"]:
            raise GuiRuntimeError("source_unavailable", "来源立绘档案不存在或暂不可读取", 404)
        # A replaced symlink must not silently change the registered source root.
        if source.path.resolve().parent != source.root:
            raise GuiRuntimeError("source_changed", "立绘档案已指向注册目录之外", 409)
        return source

    def _bodies(self, source):
        stamp = fingerprint(source.path)
        with self._lock:
            cached = self._catalogs.get(source.id)
            if cached and cached[0] == stamp:
                return cached[1]
        entries = archive_entry_table_file(source.path)
        names = [entry[2] for entry in entries]
        available = set(names)
        if len(names) != len(available):
            raise GuiRuntimeError("ambiguous_resource", "BIN 中资源重名，拒绝选择", 422)
        bodies = tuple(name for name in names if name + "_表情" in available
                       and not name.endswith("_表情") and "吹出" not in name)
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在读取目录时变化", 409)
        entry_map = {entry[2]: (i, entry[0], entry[1]) for i, entry in enumerate(entries)}
        with self._lock:
            self._catalogs[source.id] = (stamp, bodies)
            self._entry_maps[source.id] = (stamp, entry_map)
        return bodies

    def _entry_map(self, source):
        stamp = fingerprint(source.path)
        with self._lock:
            cached = self._entry_maps.get(source.id)
            if cached and cached[0] == stamp:
                return cached[1], stamp
        entries = archive_entry_table_file(source.path)
        entry_map = {entry[2]: (i, entry[0], entry[1]) for i, entry in enumerate(entries)}
        if len(entry_map) != len(entries):
            raise GuiRuntimeError("ambiguous_resource", "BIN 中资源重名，拒绝选择", 422)
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在读取目录时变化", 409)
        with self._lock:
            self._entry_maps[source.id] = (stamp, entry_map)
        return entry_map, stamp

    @staticmethod
    def _url(source_id, body, expression=0, body_sha=None):
        query = dict(source=source_id, body=body, expression=expression)
        if body_sha:
            query["body_sha256"] = body_sha
        return API_ROOT + "portrait.png?" + urlencode(query)

    def catalog(self, source_id, q="", offset=0, limit=40):
        source = self._source(source_id)
        if not isinstance(q, str) or len(q) > 128 or "\x00" in q:
            raise GuiRuntimeError("invalid_request", "检索文字过长或不合法")
        offset = integer(offset, "offset", 0, 1_000_000)
        limit = integer(limit, "limit", 1, 60)
        bodies = self._bodies(source)
        query = q.casefold()
        filtered = [body for body in bodies if query in body.casefold()]
        return dict(ok=True, source=source.id, offset=offset, limit=limit,
                    total=len(filtered), items=[dict(body=body, display_name=body,
                        preview_url=self._url(source.id, body))
                        for body in filtered[offset:offset + limit]])

    def _pair(self, source_id, body):
        source = self._source(source_id)
        if (not isinstance(body, str) or not body or len(body) > 256
                or "\x00" in body or body not in self._bodies(source)):
            raise GuiRuntimeError("portrait_not_found", "该分层立绘不存在或未配对", 404)
        stamp = fingerprint(source.path)
        _, b = resource_reference(source.path, body)
        _, f = resource_reference(source.path, body + "_表情")
        if (b["kind"] != 1 or b["frame_count"] != 1 or f["kind"] != 2
                or f["frame_count"] < 1 or min(f["offset_x"], f["offset_y"]) < 0
                or f["offset_x"] + f["width"] > b["width"]
                or f["offset_y"] + f["height"] > b["height"]):
            raise GuiRuntimeError("invalid_pair", "身体和表情 HZC 的格式或原生区域不配对", 422)
        if (min(b["width"], b["height"], f["width"], f["height"]) <= 0
                or b["width"] * b["height"] > MAX_BODY_PIXELS
                or f["width"] * f["height"] > MAX_FACE_PIXELS):
            raise GuiRuntimeError("image_too_large", "素材尺寸超过当前只读预览的上限", 422)
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在读取分层素材时变化", 409)
        return source, b, f, stamp

    def portrait(self, source_id, body, *, archive_digest=True):
        source, b, f, stamp = self._pair(source_id, body)
        try:
            planned = native_portrait_defaults(dict(source_game=str(source.root),
                archive=str(source.path), body=body, actor=1, expression=0),
                archive_digest=archive_digest)
        except ValueError as exc:
            raise GuiRuntimeError("native_size_unresolved", str(exc), 422) from exc
        contract = planned.get("size_contract", {})
        if (contract.get("schema") != "fvp-native-import-size/1"
                or contract.get("body") != body
                or contract.get("body_sha256") != b["payload_sha256"]
                or contract.get("uses_face_matching") is not False
                or contract.get("uses_story_camera") is not False
                or contract.get("height") != planned["values"]["height"]):
            raise GuiRuntimeError("invalid_native_evidence", "原生大小证据与选定身体不一致", 422)
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在解析大小期间变化", 409)
        values = {key: planned["values"][key] for key in
                  ("stage_x", "bottom_y", "height", "depth", "alpha")}
        return dict(ok=True, source=dict(id=source.id, name=source.name, archive=source.archive),
                    body=body, values=values, image=dict(width=b["width"], height=b["height"],
                    offset_x=b["offset_x"], offset_y=b["offset_y"],
                    expression_count=f["frame_count"], url=self._url(source.id, body,
                        body_sha=b["payload_sha256"])),
                    native_size=deepcopy(contract),
                    native_position=deepcopy(planned.get("position_contract")),
                    notice=planned["notice"])

    def portrait_png(self, source_id, body, expression=0, body_sha256=None):
        source, b, f, stamp = self._pair(source_id, body)
        expression = integer(expression, "expression", 0, f["frame_count"] - 1)
        if body_sha256 is not None:
            if not isinstance(body_sha256, str) or not SHA_RE.fullmatch(body_sha256):
                raise GuiRuntimeError("invalid_request", "身体指纹须为 SHA256")
            if body_sha256.lower() != b["payload_sha256"].lower():
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
        key = (stamp, b["payload_sha256"], f["payload_sha256"], expression)
        with self._lock:
            cached = self._pngs.get(key)
            if cached:
                self._pngs.move_to_end(key)
                return cached
        bitmap, _ = decoded_bin_entry_image(source.path, b["entry_index"], 0)
        face, _ = decoded_bin_entry_image(source.path, f["entry_index"], expression)
        if bitmap.size != (b["width"], b["height"]) or face.size != (f["width"], f["height"]):
            raise GuiRuntimeError("invalid_pair", "解码尺寸与原生 HZC 元数据不一致", 422)
        result = bitmap.convert("RGBA")
        result.alpha_composite(face.convert("RGBA"), (f["offset_x"], f["offset_y"]))
        buffer = BytesIO()
        result.save(buffer, format="PNG", compress_level=1)
        payload = buffer.getvalue()
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在解码期间变化", 409)
        answer = (payload, sha256(payload).hexdigest())
        with self._lock:
            self._pngs[key] = answer
            self._pngs.move_to_end(key)
            while len(self._pngs) > MAX_PNG_CACHE_ITEMS:
                self._pngs.popitem(last=False)
        return answer

    def portrait_raw(self, source_id, body, expression=0, body_sha256=None, if_none_match=None, revalidate_only=False):
        """Single-pass lossless raw RGBA portrait transport for loopback desktop clients.

        Reads the exact frozen body & expression HZC payloads from the archive once,
        verifies body_sha256 against the actual bytes on disk, supports 304 Not Modified
        via deterministic content_id before inflating zlib, caches decoded bodies, and
        partially inflates only up to the requested expression frame.
        """
        source = self._source(source_id)
        if (not isinstance(body, str) or not body or len(body) > 256
                or "\x00" in body or body.endswith("_表情") or "吹出" in body):
            raise GuiRuntimeError("portrait_not_found", "该分层立绘不存在或未配对", 404)
        entry_map, stamp = self._entry_map(source)
        b_hit = entry_map.get(body)
        f_hit = entry_map.get(body + "_表情")
        if b_hit is None or f_hit is None:
            raise GuiRuntimeError("portrait_not_found", "该分层立绘不存在或未配对", 404)
        _, b_off, b_size = b_hit
        _, f_off, f_size = f_hit
        if b_size > MAX_PORTRAIT_PAYLOAD_BYTES or f_size > MAX_PORTRAIT_PAYLOAD_BYTES:
            raise GuiRuntimeError("image_too_large", "素材大小超过当前只读预览上限", 422)
        with source.path.open("rb") as stream:
            stream.seek(b_off)
            if b_off + b_size == f_off:
                pair = memoryview(stream.read(b_size + f_size))
                body_payload, face_payload = pair[:b_size], pair[b_size:]
            else:
                body_payload = stream.read(b_size)
                stream.seek(f_off)
                face_payload = stream.read(f_size)
        if (len(body_payload) != b_size or len(face_payload) != f_size
                or fingerprint(source.path) != stamp):
            raise GuiRuntimeError("source_changed", "来源档案在读取分层素材时变化", 409)
        if body_sha256 is not None:
            if not isinstance(body_sha256, str) or not SHA_RE.fullmatch(body_sha256):
                raise GuiRuntimeError("invalid_request", "身体指纹须为 SHA256")
            expected_body_sha = body_sha256.lower()
        else:
            expected_body_sha = None
        try:
            b = hzc_metadata(body_payload, validate_pixels=False).to_dict()
            f = hzc_metadata(face_payload, validate_pixels=False).to_dict()
        except ValueError as exc:
            if expected_body_sha is not None and sha256(body_payload).hexdigest() != expected_body_sha:
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409) from exc
            raise GuiRuntimeError("invalid_pair", "身体或表情 HZC 无法解析", 422) from exc
        if (b["kind"] != 1 or b["frame_count"] != 1 or f["kind"] != 2
                or f["frame_count"] < 1 or min(f["offset_x"], f["offset_y"]) < 0
                or f["offset_x"] + f["width"] > b["width"]
                or f["offset_y"] + f["height"] > b["height"]):
            if expected_body_sha is not None and sha256(body_payload).hexdigest() != expected_body_sha:
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
            raise GuiRuntimeError("invalid_pair", "身体和表情 HZC 的格式或原生区域不配对", 422)
        if (min(b["width"], b["height"], f["width"], f["height"]) <= 0
                or b["width"] * b["height"] > MAX_BODY_PIXELS
                or f["width"] * f["height"] > MAX_FACE_PIXELS):
            if expected_body_sha is not None and sha256(body_payload).hexdigest() != expected_body_sha:
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
            raise GuiRuntimeError("image_too_large", "素材尺寸超过当前只读预览的上限", 422)
        expression = integer(expression, "expression", 0, f["frame_count"] - 1)
        bw, bh = int(b["width"]), int(b["height"])
        ox, oy = int(f["offset_x"]), int(f["offset_y"])
        fw, fh = int(f["width"]), int(f["height"])
        face_frame_bytes = fw * fh * 4
        need_bytes = (expression + 1) * face_frame_bytes
        fmt_code = RAW_FMT_ARGB32_PREMUL if _USE_NATIVE_PREMUL_BGRA else RAW_FMT_RGBA8888
        header = RAW_IMAGE_MAGIC + struct.pack("<III", bw, bh, fmt_code)

        aux_fut = None
        cached_body = None
        if if_none_match or revalidate_only:
            body_sha = sha256(body_payload).hexdigest()
            if expected_body_sha is not None and expected_body_sha != body_sha:
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
            face_sha = sha256(face_payload).hexdigest()
            content_id = sha256(
                f"fvp-img-v1|portrait|{body_sha}|{face_sha}|{expression}|{fmt_code}|{bw}|{bh}".encode("ascii")
            ).hexdigest()
            if if_none_match and if_none_match.lower() == content_id:
                if fingerprint(source.path) != stamp:
                    raise GuiRuntimeError("source_changed", "来源档案在核对期间变化", 409)
                return None, content_id, content_id
            key = (stamp, body_sha, face_sha, expression, fmt_code)
            with self._lock:
                cached = self._raw_portraits.get(key)
                if cached:
                    self._raw_portraits.move_to_end(key)
                    if if_none_match and if_none_match.lower() in (cached[1], cached[2]):
                        return None, cached[2], cached[2]
                    return cached
            if revalidate_only:
                return False, None, None
            body_key = (stamp, body_sha, fmt_code)
            with self._lock:
                cached_body = self._raw_bodies.get(body_key)
                if cached_body is not None:
                    self._raw_bodies.move_to_end(body_key)
        else:
            if expected_body_sha is not None:
                with self._lock:
                    cached_body = self._raw_bodies.get((stamp, expected_body_sha, fmt_code))
                    if cached_body is not None:
                        self._raw_bodies.move_to_end((stamp, expected_body_sha, fmt_code))
            aux_fut = self._aux_pool.submit(_portrait_aux_work, body_payload, face_payload, need_bytes)

        new_cached_body = None
        try:
            if fmt_code == RAW_FMT_ARGB32_PREMUL:
                body_nbytes = bw * bh * 4
                out_arr = _np.empty(20 + body_nbytes, dtype=_np.uint8)
                out_arr[:20] = _np.frombuffer(header, dtype=_np.uint8)
                body_buf = out_arr[20:]
                if cached_body is None:
                    b_raw_len = int(b["raw_length"])
                    if b_raw_len != body_nbytes:
                        raise GuiRuntimeError("invalid_pair", "解码尺寸与原生 HZC 元数据不一致", 422)
                    inflater = zlib.decompressobj()
                    b_raw = inflater.decompress(memoryview(body_payload)[44:], b_raw_len + 1)
                    if len(b_raw) != b_raw_len or not inflater.eof:
                        raise ValueError("身体 HZC 解压长度不一致")
                    new_cached_body = b_raw
                else:
                    b_raw = cached_body
                native = _np.frombuffer(b_raw, dtype=_np.uint8).reshape(bh, bw, 4)
                display = body_buf.reshape(bh, bw, 4)
                _copy_and_normalize_native_body(native, display)
                if aux_fut is not None:
                    body_sha, face_sha, f_raw = aux_fut.result()
                    if expected_body_sha is not None and expected_body_sha != body_sha:
                        raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
                else:
                    f_inf = zlib.decompressobj()
                    f_raw = f_inf.decompress(memoryview(face_payload)[44:], need_bytes)
                if len(f_raw) != need_bytes:
                    raise ValueError("表情 HZC 解压长度不足")
                face_img = _decode_hzc_frame(f_raw, f, expression)
                _blend_native_face(native[oy:oy+fh, ox:ox+fw], display[oy:oy+fh, ox:ox+fw], face_img)
                packet = memoryview(out_arr).cast("B").toreadonly()
            else:
                if cached_body is None:
                    b_raw_len = int(b["raw_length"])
                    inflater = zlib.decompressobj()
                    b_raw = inflater.decompress(memoryview(body_payload)[44:], b_raw_len + 1)
                    if len(b_raw) != b_raw_len or not inflater.eof:
                        raise ValueError("身体 HZC 解压长度不一致")
                    body_img = _decode_hzc_frame(b_raw, b, 0)
                    if body_img.size != (bw, bh):
                        raise GuiRuntimeError("invalid_pair", "解码尺寸与原生 HZC 元数据不一致", 422)
                    body_rgba = body_img.tobytes()
                    new_cached_body = body_rgba
                else:
                    from PIL import Image
                    body_rgba = cached_body
                    body_img = Image.frombuffer("RGBA", (bw, bh), body_rgba, "raw", "RGBA", 0, 1)
                if aux_fut is not None:
                    body_sha, face_sha, f_raw = aux_fut.result()
                    if expected_body_sha is not None and expected_body_sha != body_sha:
                        raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409)
                else:
                    f_inf = zlib.decompressobj()
                    f_raw = f_inf.decompress(memoryview(face_payload)[44:], need_bytes)
                if len(f_raw) != need_bytes:
                    raise ValueError("表情 HZC 解压长度不足")
                face_img = _decode_hzc_frame(f_raw, f, expression)
                if face_img.size != (fw, fh):
                    raise GuiRuntimeError("invalid_pair", "解码尺寸与原生 HZC 元数据不一致", 422)
                out = bytearray(20 + bw * bh * 4)
                out[0:20] = header
                if ox == 0 and oy == 0 and fw == bw and fh == bh:
                    result = body_img.copy()
                    result.alpha_composite(face_img, (0, 0))
                    out[20:] = result.tobytes()
                else:
                    out[20:] = body_rgba
                    patch = body_img.crop((ox, oy, ox + fw, oy + fh))
                    patch.alpha_composite(face_img)
                    patch_bytes = patch.tobytes()
                    stride = bw * 4
                    fstride = fw * 4
                    base_off = 20 + oy * stride + ox * 4
                    for row in range(fh):
                        p_off = row * fstride
                        d_off = base_off + row * stride
                        out[d_off:d_off + fstride] = patch_bytes[p_off:p_off + fstride]
                packet = memoryview(out).toreadonly()
        except GuiRuntimeError:
            raise
        except (ValueError, zlib.error) as exc:
            if expected_body_sha is not None and sha256(body_payload).hexdigest() != expected_body_sha:
                raise GuiRuntimeError("source_changed", "身体指纹已变化，请重新核对原生大小", 409) from exc
            raise GuiRuntimeError("invalid_pair", "分层立绘 HZC 解码失败", 422) from exc
        if aux_fut is not None:
            content_id = sha256(
                f"fvp-img-v1|portrait|{body_sha}|{face_sha}|{expression}|{fmt_code}|{bw}|{bh}".encode("ascii")
            ).hexdigest()
            key = (stamp, body_sha, face_sha, expression, fmt_code)
            body_key = (stamp, body_sha, fmt_code)
        if fingerprint(source.path) != stamp:
            raise GuiRuntimeError("source_changed", "来源档案在解码期间变化", 409)
        answer = (packet, content_id, content_id)
        with self._lock:
            if new_cached_body is not None:
                self._raw_bodies[body_key] = new_cached_body
                self._raw_bodies.move_to_end(body_key)
                while len(self._raw_bodies) > MAX_RAW_BODY_ITEMS:
                    self._raw_bodies.popitem(last=False)
            if len(packet) <= MAX_RAW_PORTRAIT_BYTES:
                old = self._raw_portraits.pop(key, None)
                if old:
                    self._raw_portrait_bytes -= len(old[0])
                self._raw_portraits[key] = answer
                self._raw_portrait_bytes += len(packet)
                while (len(self._raw_portraits) > MAX_RAW_PORTRAIT_ITEMS
                       or self._raw_portrait_bytes > MAX_RAW_PORTRAIT_BYTES):
                    _, removed = self._raw_portraits.popitem(last=False)
                    self._raw_portrait_bytes -= len(removed[0])
        return answer

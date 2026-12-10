"""Convert a verified Hoshimemo HD original scene slice into a desktop Studio project.

Produces a ``fvp-story-studio-project/1`` document with real initial background,
cast/actor registrations, and beat-by-beat editable timeline actions (dialogue,
voice, actor enter/exit/expression/body-swap/move/depth, camera, background, and
confirmed BGM/SE).

Source evidence comes strictly from :mod:`fvp_studio.original_scene_import`
(desktop lines 158--362), :func:`fvp_studio.original_import.original_asset_record`,
:class:`fvp_studio.gui_runtime.GuiRuntime` (portrait/graphics metadata), and
:class:`fvp_studio.gui_audio.GuiAudio` (audio confirmation).

Raw call evidence stays on its own beat for export and is never a UI track.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import math
from pathlib import Path
import re
import threading
from typing import Any

from .camera_zoom_limits import ZOOM_MIN, ZOOM_SCHEMA_MAX
from .gui_audio import GuiAudio
from .gui_runtime import GuiRuntime, GuiRuntimeError, Source, fingerprint
from .performance_portrait_defaults import _source_code_fingerprints
from .hoshimemo_scene_hook import HOSHIMEMO_SCENE_HOOK_ABI
from .hoshimemo_stage_geometry import EDITOR_HEIGHT
from .original_import import original_asset_record
from .original_performance import screen_fade, shake
from .original_hoshi import MOTION, movement_scale
from .original_scene_import import (
    APPLY_PORTRAIT_TARGET,
    BUBBLE_TARGET,
    CAMERA_PREPARE_TARGET,
    CLEAR_PORTRAIT_TARGET,
    PRINT_TEXT,
    REGISTER_TEXT,
    SCENE_END_LINE,
    REACTION_START,
    SCENE_START_LINE,
    V3D_MOTION_TARGET,
    V3D_SET_TARGET,
    _BUBBLE_SUFFIX,
    _POSITION_X,
    OriginalSceneImportError,
    attach_original_scene_materials,
    extract_original_scene,
    scene_line_range,
    scene_portrait_preview_geometry,
)
from .performance_portrait_limits import checked_portrait_scale


PROJECT_SCHEMA = "fvp-story-studio-project/1"
NATIVE_SIZE_CONTRACT = "fvp-native-import-size/1"

_SOURCE_DISPLAY_NAME = "星空的记忆 HD"
_PROJECT_GAMES = frozenset(("hoshi", "sakura", "snow", "studio"))
_RT_SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

_NATIVE_REF_KEYS = (
    "body_sha256",
    "height",
    "source_rs",
    "source_z",
    "source_viewport",
    "target_viewport",
    "runtime_visual_verified",
)
_AU_DEF_FIELDS = (
    "name",
    "kind",
    "source",
    "archive",
    "resource",
    "sha256",
    "size",
    "format",
    "mime",
)
_AU_FORMATS = frozenset(("ogg", "wav", "mp3", "flac"))
_AU_ARCHIVES = {
    "bgm": ("bgm.bin", "bgm2.bin"),
    "se": ("se.bin", "se_env.bin"),
    "voice": ("voice.bin", "voice2.bin"),
}
_BG_ARCHIVES = ("graph_bg.bin", "graph.bin")

_ACTOR_NAMES = {2: "明日歩", 4: "こさめ", 6: "千波", 8: "夢"}
_ACTOR_COLORS = {2: "#e59f7d", 4: "#7fc8a9"}
_PALETTE = (
    "#7fc8a9",
    "#e59f7d",
    "#8fa8e8",
    "#d9a3d0",
    "#c9c46a",
    "#77b7d8",
    "#e38c8c",
    "#a4b0c0",
)

_ACTION_CHANNEL = {
    "actorFx": "actorFx",
    "stageFx": "stageFx",
    "enter": "alpha",
    "exit": "alpha",
    "fade": "alpha",
    "expr": "parts",
    "scale": "s2",
    "move": "xy",
    "nod": "xy",
    "depth": "z",
    "tilt": "r",
    "sway": "r",
    "swap": "body",
    "camera": "camera",
    "bg": "bg",
    "bgblur": "bgblur",
    "particle": "particle",
    "cg": "cg",
    "cgexit": "cg",
    "cgxf": "cgxf",
    "bgm": "bgm",
    "se": "se",
}

_BGM_PLAY_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.bgm_play_target      # 0x056C8C
_BGM_STOP_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.bgm_stop_target      # 0x05731E
_SE_PLAY_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.se_play_target        # 0x0566D6
_SE_STOP_ALL_TARGET = HOSHIMEMO_SCENE_HOOK_ABI.se_stop_all_target  # 0x0569DA
_MUSIC_WRAPPERS = {0x36749: 11, 0x36773: 13, 0x367DC: 18, 0x36899: 27}
# Hoshi screen fades reach Dissolve only through the 0x4ADB7 wrapper, so the generic
# dissolve_targets scan misses them; their arguments still fit screen_fade.
# 0x57BA4 -> 0x57BBE: plain dissolve + wait (default 700).
# 0x57EBA -> 0x57D54: ColorSet cover + dissolve (arg6 == 1 adds 0x4CB7A, left unmapped).
# 0x57C5A -> 0x57D54 cover, wait, then null prims/graphics and 0x1B21F SE stop over 2000 ms.
_HOSHI_FADES = {0x57BA4: ("plain", 700), 0x57EBA: ("cover", 700), 0x57C5A: ("clear", 700),
                0x57BBE: ("plain", 700), 0x8E32A: ("flash", 450)}
_HOSHI_CLEAR = {0xD10C: "black", 0xD150: "white", 0xD194: "#c80000"}


def _hoshi_fade(call):
    target = call["target"]
    if target == 0x8E32A:  # white dissolve, then a separate 350 ms wait
        return "white", 450, False
    if target == 0x57EBA and call["literal_arguments"][1] in (-3, -4):
        # 0x57EBA selects palette slots 250/251, initialized in 0x1752.
        args = list(call["literal_arguments"])
        color = {-3: "#c80000", -4: "#002060"}[args[1]]
        args[1] = -1
        fade = screen_fade(dict(call, literal_arguments=args), _HOSHI_FADES)
        return (color, *fade[1:]) if fade else None
    return screen_fade(call, _HOSHI_FADES)


# No syscalls besides save data: 0x4D743 writes chapter globals read only by the save
# functions and the chapter-name menu; 0x68483 -> 0x8761E only runs SaveCreate.
_HOSHI_BOOKKEEPING = {0x4D743: "chapter", 0x68483: "autosave",
                      0x8B2CC: "empty", 0x8B2D6: "empty"}  # init_stack, ret, ret
_HOSHI_GAP_REASON = {
    0x4FC23: "画面字幕文字（TextPrint），时间线没有对应轨道",
    0x4B979: "对话框显示模式切换，时间线没有对应轨道",
}

_DEFAULT_CAMERA = {"cx": 640, "cy": 360, "zoom": 100}


def _is_plain_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _nearest(value: float) -> int:
    return int(math.floor(value + 0.5)) if value >= 0 else int(math.ceil(value - 0.5))


def _trunc(text: str, limit: int) -> str:
    return text[:limit] + "…" if len(text) > limit else text


def _v3d_to_studio_camera(endpoint: Any) -> dict[str, int] | None:
    """Invert performance_geometry.shot_camera(cx, cy, zoom, plane=1900, baseline=-200)."""
    if not isinstance(endpoint, list) or len(endpoint) != 3:
        return None
    if any(not _is_finite_num(v) for v in endpoint):
        return None
    vx, vy, vz = float(endpoint[0]), float(endpoint[1]), float(endpoint[2])
    denom = 1900.0 - vz
    if denom <= 0.0:
        return None
    cx = _nearest(640.0 + vx * 2.4 * 1000.0 / (1.5 * 2100.0))
    cy = _nearest(360.0 + vy * 1.8 * 1000.0 / (1.5 * 2100.0))
    zoom = _nearest(2100.0 * 100.0 / denom)
    if not (0 <= cx <= 1280 and 0 <= cy <= 720 and ZOOM_MIN <= zoom <= ZOOM_SCHEMA_MAX):
        return None
    return {"cx": cx, "cy": cy, "zoom": zoom}


def _baseline_placement(
    body_image: dict[str, Any],
    *,
    selector: int,
    form: int,
    reference_z: float,
    native_xy: list[float],
) -> dict[str, int] | None:
    """Project an original portrait onto Studio's baseline camera (0, 0, -200)."""
    try:
        geom = scene_portrait_preview_geometry(
            body_image,
            selector=selector,
            form=form,
            reference_z=reference_z,
            native_xy=native_xy,
            camera=(0.0, 0.0, -200.0),
        )
    except OriginalSceneImportError:
        return None
    native_z = _nearest(float(reference_z) - 400.0 if form == 0 else float(reference_z))
    stage_x = _nearest(float(geom["x"]))
    bottom_y = _nearest(float(geom["y"]))
    projected_h = _nearest(float(geom["scale"]) * (EDITOR_HEIGHT * 0.88))
    if not (
        -640 <= stage_x <= 1920
        and -720 <= bottom_y <= 1800
        and 1 <= projected_h <= 10000
        # Match desktop_actions.DEPTH_RANGE for native actors. The 1000
        # minimum belongs to local PNG sources, not close-up HCB poses.
        and 500 <= native_z <= 2400
    ):
        return None
    try:
        checked_portrait_scale(projected_h, int(body_image["height"]), native_z)
    except ValueError:
        return None
    return {
        "x": stage_x,
        "bottomY": bottom_y,
        "height": projected_h,
        "depth": native_z,
    }


def _bridge_native(body: dict[str, Any]) -> dict[str, Any] | None:
    """Build scene.actors[].nativeSize matching desktop_structure.bridge_native."""
    ext = body.get("ext")
    if not isinstance(ext, dict):
        return None
    native = ext.get("native")
    if not isinstance(native, dict) or native.get("schema") != NATIVE_SIZE_CONTRACT:
        return None
    result: dict[str, Any] = {
        "contract": native["schema"],
        "source": ext.get("source"),
        "body": ext.get("body"),
    }
    for key in _NATIVE_REF_KEYS:
        if key in native:
            result[key] = copy.deepcopy(native[key])
    return result


def _portrait_meta_valid(j: Any, source_id: str, body_name: str) -> bool:
    if not isinstance(j, dict):
        return False
    src, val, im, nat = (j.get(k) for k in ("source", "values", "image", "native_size"))
    if not isinstance(src, dict) or src.get("id") != source_id or not str(src.get("name") or "").strip():
        return False
    if j.get("body") != body_name:
        return False
    if (
        not isinstance(val, dict)
        or not (_is_plain_int(val.get("height")) and val["height"] > 0)
        or not _is_finite_num(val.get("stage_x"))
        or not _is_finite_num(val.get("bottom_y"))
        or not (_is_plain_int(val.get("depth")) and val["depth"] > 0)
    ):
        return False
    if (
        not isinstance(im, dict)
        or not (_is_plain_int(im.get("width")) and im["width"] > 0)
        or not (_is_plain_int(im.get("height")) and im["height"] > 0)
        or not (_is_plain_int(im.get("expression_count")) and im["expression_count"] >= 1)
    ):
        return False
    if not isinstance(nat, dict) or nat.get("schema") != NATIVE_SIZE_CONTRACT:
        return False
    if nat.get("body") != body_name or not _SHA256_RE.fullmatch(str(nat.get("body_sha256") or "")):
        return False
    if nat.get("height") != val["height"]:
        return False
    if nat.get("uses_face_matching") is not False or nat.get("uses_story_camera") is not False:
        return False
    return True


def _graphic_meta_valid(g: Any, source_id: str, archive: str, resource: str) -> bool:
    if not isinstance(g, dict) or g.get("schema") != "fvp-gui-graphic/1":
        return False
    src, im, idn = g.get("source"), g.get("image"), g.get("identity")
    if not isinstance(src, dict) or src.get("id") != source_id or not str(src.get("name") or "").strip():
        return False
    if g.get("category") != "background" or g.get("resource") != resource:
        return False
    if not isinstance(idn, dict) or idn.get("archive") != archive:
        return False
    if (
        not isinstance(im, dict)
        or not (_is_plain_int(im.get("width")) and 0 < im["width"] <= 16384)
        or not (_is_plain_int(im.get("height")) and 0 < im["height"] <= 16384)
        or not (_is_plain_int(im.get("frame_count")) and 0 < im["frame_count"] <= 4096)
    ):
        return False
    if not _SHA256_RE.fullmatch(str(idn.get("payload_sha256") or "")):
        return False
    if not (_is_plain_int(idn.get("entry_index")) and idn["entry_index"] >= 0):
        return False
    return True


def _graphic_def(g: dict[str, Any], *, fit: str = "cover") -> dict[str, Any]:
    return {
        "source": g["source"]["id"],
        "category": g["category"],
        "archive": g["identity"]["archive"],
        "resource": g["resource"],
        "frame": 0,
        "frame_count": int(g["image"]["frame_count"]),
        "width": int(g["image"]["width"]),
        "height": int(g["image"]["height"]),
        "sha256": g["identity"]["payload_sha256"],
        "entry_index": int(g["identity"]["entry_index"]),
        "category_basis": str(g.get("category_basis") or ""),
        "fit": fit if fit in ("contain", "cover") else "cover",
    }


def _body_def(body_id: str, j: dict[str, Any]) -> dict[str, Any]:
    s = j["source"]
    im = j["image"]
    img: dict[str, Any] = {"width": int(im["width"]), "height": int(im["height"])}
    if _is_plain_int(im.get("offset_x")) and _is_plain_int(im.get("offset_y")):
        img["offset_x"] = int(im["offset_x"])
        img["offset_y"] = int(im["offset_y"])
    return {
        "id": body_id,
        "label": _trunc(j["body"], 24),
        "res": j["body"],
        "game": "ext",
        "archive": str(s.get("archive") or "graph_bs.bin"),
        "exprs": max(1, int(im["expression_count"])),
        "ev": "native",
        "src": {
            "height": j["values"]["height"],
            "bottomY": j["values"]["bottom_y"],
            "depth": j["values"]["depth"],
        },
        "note": str(j.get("notice") or ""),
        "ext": {
            "source": s["id"],
            "body": j["body"],
            "sha256": j["native_size"]["body_sha256"],
            "image": img,
            "native": copy.deepcopy(j["native_size"]),
        },
    }


def _audio_def(info: Any, expected_kind: str) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(info, dict):
        return None
    aid = info.get("id")
    if not isinstance(aid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", aid):
        return None
    entry = {k: info.get(k) for k in _AU_DEF_FIELDS}
    if entry.get("kind") != expected_kind:
        return None
    if entry.get("archive") not in _AU_ARCHIVES.get(expected_kind, ()):
        return None
    if not _SHA256_RE.fullmatch(str(entry.get("sha256") or "")):
        return None
    if not (_is_plain_int(entry.get("size")) and entry["size"] > 0):
        return None
    if entry.get("format") not in _AU_FORMATS:
        return None
    if not isinstance(entry.get("mime"), str) or not entry["mime"].startswith("audio/"):
        return None
    return aid, entry


def _ov_for_placement(body_src: dict[str, Any], placement: dict[str, int]) -> dict[str, int]:
    ov: dict[str, int] = {}
    for field in ("bottomY", "height", "depth"):
        if placement[field] != body_src[field]:
            ov[field] = placement[field]
    return ov


_SHARED_LOCK = threading.Lock()
_SHARED_RUNTIMES: "OrderedDict[tuple[str, str], tuple[GuiRuntime, OrderedDict]]" = OrderedDict()


def _shared_runtime(source_id: str, root) -> tuple[GuiRuntime, OrderedDict]:
    """Read-only runtime + answer memo for one game root (never written to disk)."""
    key = (source_id, str(root))
    with _SHARED_LOCK:
        hit = _SHARED_RUNTIMES.get(key)
        if hit is None:
            runtime = GuiRuntime([Source(source_id, _SOURCE_DISPLAY_NAME, root, "graph_bs.bin")])
            hit = _SHARED_RUNTIMES[key] = (runtime, OrderedDict())
            while len(_SHARED_RUNTIMES) > 4:
                _SHARED_RUNTIMES.popitem(last=False)  # A builder still using it keeps it alive.
        _SHARED_RUNTIMES.move_to_end(key)
        return hit


class _OriginalTimelineBuilder:
    def __init__(
        self,
        root: Path,
        source_display: str,
        first: int,
        last: int,
        source_id: str,
        rows: list[dict[str, Any]],
    ):
        self.root = root
        self.source_display = source_display
        self.first = first
        self.last = last
        self.source_id = source_id
        self.rows = rows
        self.indexed = bool(rows and "function_offset" in rows[-1]["source"])
        self.prefix_gaps = []
        self.opening_groups = []
        # Report reasons by call offset; originalCalls must stay identical to the source.
        self.gap_reasons = {}
        self.screen_hidden = False
        self.opening_cover = None
        self.opening_calendar = None
        self.flash_pending = False

        # One read-only runtime per game root: its archive indexes are
        # fingerprint-checked, so re-imports skip re-reading them.  Audio stays
        # per builder so its payload cache is freed with the import.
        self.runtime, self._shared_memo = _shared_runtime(source_id, root)
        self.audio = GuiAudio(self.runtime)

        self.external_sources: dict[str, dict[str, str]] = {
            source_id: {"name": _SOURCE_DISPLAY_NAME, "archive": "graph_bs.bin"}
        }
        self.external_graphics: dict[str, dict[str, Any]] = {}
        self.audio_assets: dict[str, dict[str, Any]] = {}
        self.cast_list: list[dict[str, Any]] = []
        self._cast_by_id: dict[str, dict[str, Any]] = {}
        self._body_by_id: dict[str, dict[str, Any]] = {}
        self._portrait_meta_cache: dict[str, dict[str, Any] | None] = {}
        self._portrait_reg_cache: dict[tuple[int, str], tuple[str, str, dict[str, Any]] | None] = {}
        self._bg_cache: dict[tuple[str, str], str | None] = {}
        self._audio_tables: dict[str, set[str] | None] = {}
        self._audio_lookup_cache: dict[tuple[str, str, str], str | None] = {}

        # Stage tracking across lines 158..last
        self.setup_bg: str | None = None
        self.setup_bg_plane = None
        self.setup_cg = self.current_cg = None
        self.cg_frame = (0, 0, 2000)
        self.current_bg: str | None = None
        self.current_cam: dict[str, int] = dict(_DEFAULT_CAMERA)
        self.inherited_music = None
        self.inherited_native = []
        self.lookout_ambient = False
        self.room_ambient = False
        self.initial_effects = {}
        # Persistent stage effects the emitted beats leave on screen, used by 0x682E2.
        self.live_fx = {}
        self.overlay_images = {}
        self.fx_actor = None
        self.scene_actors: dict[int, dict[str, Any]] = {}
        self.actor_state: dict[int, dict[str, Any]] = {}
        self.beats: list[dict[str, Any]] = []

    def close(self) -> None:
        # The runtime is shared by later imports; its idle pool is reused.
        pass

    def _memo(self, kind, item, path, compute, *, code=False):
        """Re-use a read-only answer only while its archive (and, for native
        portrait sizes, the HCB/EXE they are proven from) is unchanged."""
        try:
            key = (kind, item, fingerprint(path),
                   _source_code_fingerprints(Path(self.root)) if code else None)
        except OSError:
            return compute()
        memo = self._shared_memo
        with _SHARED_LOCK:
            hit = memo.get(key)
            if hit is not None:
                memo.move_to_end(key)
                return copy.deepcopy(hit)
        value = compute()
        with _SHARED_LOCK:
            memo[key] = copy.deepcopy(value)
            while len(memo) > 1024:
                memo.popitem(last=False)
        return value

    # ---------------------------------------------------------------- Assets
    def _ensure_character(self, native_actor: int) -> dict[str, Any]:
        cid = f"native-actor-{native_actor}"
        char = self._cast_by_id.get(cid)
        if char is None:
            color = _ACTOR_COLORS.get(
                native_actor, _PALETTE[len(self.cast_list) % len(_PALETTE)]
            )
            char = {
                "id": cid,
                "name": _ACTOR_NAMES.get(native_actor, f"角色 {native_actor}"),
                "color": color,
                "hair": "#3a3440",
                "eye": "#555555",
                "long": False,
                "bodies": [],
            }
            self._cast_by_id[cid] = char
            self.cast_list.append(char)
        return char

    def _bubble_meta(self, body_name: str, native_actor: Any) -> dict[str, Any] | None:
        # Bubble bodies have real face sheets, but no ordinary size preset.
        # The name is base + _BUBBLE_SUFFIX[mode]; the side fixes the rest X
        # (L -> _POSITION_X[2], R -> _POSITION_X[0]) on the form-1 canvas.
        # The selector is the caller's native actor, never a name lookup.
        key = (body_name, native_actor)
        if key in self._portrait_meta_cache:
            return self._portrait_meta_cache[key]
        self._portrait_meta_cache[key] = None
        side_x = {_BUBBLE_SUFFIX[1]: _POSITION_X[2], _BUBBLE_SUFFIX[2]: _POSITION_X[0]}
        suffix = next((s for s in side_x if body_name.endswith(s)), None)
        base = body_name[: -len(suffix)] if suffix else ""
        if (type(native_actor) is not int or suffix is None
                or not re.fullmatch(r"CHR_[^\\/:*?\"<>|_.]+(?:_[^\\/:*?\"<>|_.]+)+", base)):
            return None
        from .gui_runtime import resource_reference
        archive = self.root / "graph_bs.bin"
        try:
            _, body = resource_reference(archive, body_name)
            _, face = resource_reference(archive, body_name + "_表情")
        except (GuiRuntimeError, ValueError, OSError, KeyError):
            return None
        if body.get("kind") != 1 or face.get("kind") != 2 or not _is_plain_int(face.get("frame_count")) \
                or face["frame_count"] < 1 or not body.get("payload_sha256"):
            return None
        pos = _baseline_placement(body, selector=native_actor, form=1, reference_z=1400,
                                  native_xy=[side_x[suffix], 340])
        if not pos:
            return None
        image = {k: body[k] for k in ("width", "height", "offset_x", "offset_y")}
        image["expression_count"] = face["frame_count"]
        meta = dict(source=dict(id=self.source_id, name=_SOURCE_DISPLAY_NAME, archive=archive.name),
                    body=body_name, image=image,
                    values=dict(height=pos["height"], bottom_y=pos["bottomY"], depth=pos["depth"], stage_x=pos["x"]),
                    native_size=dict(schema=NATIVE_SIZE_CONTRACT, body=body_name, body_sha256=body["payload_sha256"],
                                     height=pos["height"], uses_face_matching=False, uses_story_camera=False,
                                     runtime_visual_verified=False))
        self._portrait_meta_cache[key] = meta
        return meta

    def _portrait_meta(self, body_name: str, native_actor: Any = None) -> dict[str, Any] | None:
        if "吹出" in body_name:
            return self._bubble_meta(body_name, native_actor)
        if body_name in self._portrait_meta_cache:
            return self._portrait_meta_cache[body_name]
        try:
            # Indexed selections only depend on the referenced portrait frames.
            digest = not self.indexed and self.source_id != "sakura"
            meta = self._memo(("portrait", digest), body_name, self.root / "graph_bs.bin",
                              lambda: self.runtime.portrait(self.source_id, body_name,
                                                            archive_digest=digest), code=True)
        except (GuiRuntimeError, ValueError, OSError):
            self._portrait_meta_cache[body_name] = None
            return None
        if not _portrait_meta_valid(meta, self.source_id, body_name):
            self._portrait_meta_cache[body_name] = None
            return None
        self._portrait_meta_cache[body_name] = meta
        return meta

    def _register_portrait(
        self, native_actor: int, body_name: str
    ) -> tuple[str, str, dict[str, Any]] | None:
        key = (native_actor, body_name)
        if key in self._portrait_reg_cache:
            return self._portrait_reg_cache[key]
        meta = self._portrait_meta(body_name, native_actor)
        if meta is None:
            self._portrait_reg_cache[key] = None
            return None
        char = self._ensure_character(native_actor)
        if self.indexed and native_actor not in _ACTOR_NAMES and body_name.startswith("CHR_"):
            char["name"] = body_name.split("_")[1]
        sha = meta["native_size"]["body_sha256"]
        for existing in char["bodies"]:
            ext = existing.get("ext") or {}
            if (
                ext.get("source") == self.source_id
                and ext.get("body") == body_name
                and ext.get("sha256") == sha
            ):
                res = (char["id"], existing["id"], meta)
                self._portrait_reg_cache[key] = res
                return res
        bid = f"rb-a{native_actor}-{len(char['bodies']) + 1}"
        body_dict = _body_def(bid, meta)
        char["bodies"].append(body_dict)
        self._body_by_id[bid] = body_dict
        res = (char["id"], bid, meta)
        self._portrait_reg_cache[key] = res
        return res

    def _register_background(
        self, resource: str, archive_hint: str | None = None
    ) -> str | None:
        archives: list[str] = []
        if archive_hint in _BG_ARCHIVES:
            archives.append(archive_hint)
        for cand in _BG_ARCHIVES:
            if cand not in archives:
                archives.append(cand)
        for archive in archives:
            ckey = (archive, resource)
            if ckey in self._bg_cache:
                cached = self._bg_cache[ckey]
                if cached is not None:
                    return cached
                continue
            try:
                g = self.runtime.graphics.graphic(
                    self.source_id, "background", archive, resource
                )
            except (GuiRuntimeError, ValueError, OSError):
                self._bg_cache[ckey] = None
                continue
            if not _graphic_meta_valid(g, self.source_id, archive, resource):
                self._bg_cache[ckey] = None
                continue
            gd = _graphic_def(g, fit="cover")
            same = ("source", "category", "archive", "resource", "frame", "sha256")
            found = next(
                (
                    k
                    for k, existing in self.external_graphics.items()
                    if all(existing.get(f) == gd[f] for f in same)
                ),
                None,
            )
            if found is not None:
                self._bg_cache[ckey] = found
                return found
            safe_res = _ID_SAFE_RE.sub("_", resource).strip("_")[:48] or "bg"
            gid = f"orig-bg-{safe_res}"
            suffix = 1
            while gid in self.external_graphics:
                suffix += 1
                gid = f"orig-bg-{safe_res[:40]}-{suffix}"
            self.external_graphics[gid] = gd
            self._bg_cache[ckey] = gid
            return gid
        return None

    def _audio_names(self, archive: str) -> set[str]:
        if archive in self._audio_tables:
            cached = self._audio_tables[archive]
            return cached if cached is not None else set()
        if not (self.root / archive).is_file():
            self._audio_tables[archive] = None
            return set()
        try:
            _path, _stamp, rows = self.audio._table(self.source_id, archive)
        except (GuiRuntimeError, ValueError, OSError):
            self._audio_tables[archive] = None
            return set()
        names = {row[2] for row in rows}
        self._audio_tables[archive] = names
        return names

    def _lookup_audio(
        self,
        kind: str,
        archives: tuple[str, ...],
        candidates: list[str],
    ) -> str | None:
        for res_name in candidates:
            if not res_name:
                continue
            hits = [arch for arch in archives if res_name in self._audio_names(arch)]
            if len(hits) > 1:
                # Ambiguous across archives: fail closed, never guess.
                return None
            if len(hits) == 1:
                archive = hits[0]
                ckey = (kind, archive, res_name)
                if ckey in self._audio_lookup_cache:
                    return self._audio_lookup_cache[ckey]
                try:
                    resp = self._memo("audio", (archive, res_name), self.root / archive,
                                      lambda: self.audio.info(self.source_id, archive, res_name))
                except (GuiRuntimeError, ValueError, OSError):
                    self._audio_lookup_cache[ckey] = None
                    return None
                parsed = _audio_def(resp.get("asset"), kind)
                if parsed is None:
                    self._audio_lookup_cache[ckey] = None
                    return None
                aid, entry = parsed
                existing = self.audio_assets.get(aid)
                if existing is not None:
                    same = ("source", "archive", "resource", "sha256")
                    if not all(existing.get(f) == entry.get(f) for f in same):
                        self._audio_lookup_cache[ckey] = None
                        return None
                else:
                    self.audio_assets[aid] = entry
                self._audio_lookup_cache[ckey] = aid
                return aid
        return None

    def _lookup_voice(self, voice_id: str) -> str | None:
        if not isinstance(voice_id, str) or not voice_id or not voice_id.isascii() or not voice_id.isdigit():
            return None
        num = int(voice_id)
        if num < 0:
            return None
        candidates: list[str] = []
        for cand in (f"{num:07d}", voice_id, f"{num:08d}"):
            if cand not in candidates:
                candidates.append(cand)
        return self._lookup_audio("voice", _AU_ARCHIVES["voice"], candidates)

    def _lookup_bgm(self, track_id: int) -> str | None:
        if not _is_plain_int(track_id) or track_id < 1:
            return None
        if track_id < 1000:
            archives = ("bgm.bin",)
            num = track_id
        else:
            archives = ("bgm2.bin",)
            num = track_id - 1000
            if num < 0:
                return None
        candidates: list[str] = []
        for cand in (f"{num:02d}", f"{num:03d}", str(num)):
            if cand not in candidates:
                candidates.append(cand)
        return self._lookup_audio("bgm", archives, candidates)

    def _lookup_se(self, se_id: int) -> str | None:
        if not _is_plain_int(se_id) or not 1 <= se_id <= 9999:
            return None
        return self._lookup_audio("se", ("se.bin",), [f"{se_id:03d}"])

    # ---------------------------------------------------------------- Scene actor helper
    def _ensure_scene_actor(
        self,
        native_actor: int,
        *,
        char_id: str,
        body_id: str,
        expr: int,
        placement: dict[str, int],
        at_start: bool,
    ) -> dict[str, Any]:
        existing = self.scene_actors.get(native_actor)
        if existing is not None:
            return existing
        body_dict = self._body_by_id[body_id]
        ov = _ov_for_placement(body_dict["src"], placement)
        actor_inst = {
            "key": f"a{native_actor}",
            "char": char_id,
            "body": body_id,
            "x": placement["x"],
            "expr": expr,
            "atStart": at_start,
            "ov": ov,
            "lock": not bool(ov),
            "displayEvidence": None,
            "nativeSize": _bridge_native(body_dict),
        }
        self.scene_actors[native_actor] = actor_inst
        return actor_inst

    # Replay persistent light, sky and sound state before a partial selection.
    def _replay_prefix(self, prefix):
        """Stage snapshots are cumulative. Only resolve assets still present at entry."""
        from .original_hoshi import SCREEN_TARGETS, screen_effects, CLEANUP, released_planes, release_planes
        effects = {}
        cut_note = None
        for row in prefix:
            pending_cover = None
            for call in row["functions"]["source_ref"]["calls"]:
                target = call["target"]
                if "calendar" in call:
                    self.opening_calendar = call["calendar"]
                if target == 0x8E32A:
                    self.flash_pending = True
                elif self.flash_pending and call.get("event_kind") == "cg_load":
                    self.opening_cover = None
                    self.flash_pending = False
                if self.indexed and target in _HOSHI_CLEAR:
                    pending_cover = _HOSHI_CLEAR[target]
                    self.opening_cover = pending_cover
                    effects.clear()
                    cut_note = None
                    self.lookout_ambient = self.room_ambient = False
                if pending_cover and call.get("event_kind") in ("background", "cg_load"):
                    pending_cover = None
                if self.indexed and target == 0x57F42:
                    # A dissolve that commits a cover keeps it. Only the next
                    # dissolve reveals the picture, even across a range boundary.
                    self.opening_cover = pending_cover
                    pending_cover = None
                fade = self.indexed and _hoshi_fade(call)
                if fade:
                    self.opening_cover = fade[0]
                    pending_cover = None
                    if fade[2]:
                        effects.clear()
                        cut_note = None
                        self.lookout_ambient = self.room_ambient = False
                if self.indexed and target == CLEANUP:
                    planes = released_planes(call)
                    if planes is None and self.initial_effects:
                        note = "开场前共用图层清理使用动态参数，叠层保留"
                        if note not in self.prefix_gaps:
                            self.prefix_gaps.append(note)
                    for key, fx in list(self.initial_effects.items()) if planes is not None else ():
                        # Same rule as playback: drop the hit planes, keep the rest.
                        kept = release_planes(fx, planes)
                        if kept is None:
                            self.initial_effects.pop(key)
                        else:
                            self.initial_effects[key] = kept
                if self.indexed and ("hoshiCut" in call or "hoshiCutGap" in call):
                    from .original_hoshi_cuts import resolve as cut_resolve, apply as cut_apply
                    cut, reason = None, call.get("hoshiCutGap")
                    if not reason:
                        cut, reason = cut_resolve(call["hoshiCut"], self.initial_effects)
                    if reason:
                        # The planes are unknown from here until a decoded arm, a range
                        # release or a scene clear settles them again.
                        cut_note = f"开场前{reason}"
                    elif cut["kind"] != "none":
                        cut_apply(cut, self.initial_effects)
                        cut_note = None
                elif self.indexed and target in SCREEN_TARGETS:
                    for fx in screen_effects(call):
                        if fx["op"] == "start":
                            self.initial_effects[fx["effect"]] = fx
                        else:
                            self.initial_effects.pop(fx["effect"], None)
                elif target == 0x98B95:
                    if call["literal_arguments"][0] == 1:
                        effects["halo"] = call
                    else:
                        effects.pop("halo", None)
                if call.get("event_kind") == "background":
                    self.lookout_ambient = target == 0x1433B
                    self.room_ambient = target == 0xD424
                    effects.pop("stars", None)
                    if target == 0x19E4C and (not self.indexed or call.get("background_selected") == "BG063_020"):
                        effects["stars"] = call
                if target == _BGM_STOP_TARGET:
                    self.inherited_music = None
                elif target in _MUSIC_WRAPPERS or call.get("musicTrack"):
                    self.inherited_music = call.get("musicTrack") or _MUSIC_WRAPPERS[target]
                elif target == _BGM_PLAY_TARGET and type(call["literal_arguments"][0]) is int:
                    self.inherited_music = call["literal_arguments"][0]
                elif target == 0x58EC0 and call['literal_arguments'][2] == -1:
                    effects['fx'] = call
                elif target == 0x5BA6E:
                    effects.pop('fx', None)
                elif target == _SE_PLAY_TARGET:
                    args = call['literal_arguments']
                    if args[2] == 0:
                        effects.pop(args[0], None)
                    else:
                        effects[args[0]] = call
        if cut_note and cut_note not in self.prefix_gaps:
            self.prefix_gaps.append(cut_note)
        self.screen_hidden = self.opening_cover is not None
        self.inherited_native = list(effects.values())
        for fx in self.initial_effects.values():
            # This plane was already active before the selection began.
            fx.pop("fadeMs", None)
            for name in fx["images"]:
                self._image(name)
        row = prefix[-1]
        if self.indexed and row.get("cg"):
            from .original_stage_ops import register_cg
            info = row["cg"]
            self.current_cg = register_cg(self, info["resource_id"])
            if self.current_cg:
                self.cg_frame = tuple(info["frame"])
                self.setup_cg = dict(cg=self.current_cg, originalCgView=info["view"])
            else:
                self.prefix_gaps.append("开场 CG 不可用 · " + info["resource_id"])
        bg = row.get("background")
        if isinstance(bg, dict) and bg.get("resource_id"):
            meta = (bg.get("asset_ref") or {}).get("metadata") or {}
            bg_id = self._register_background(bg["resource_id"], meta.get("archive"))
            if bg_id is None:
                if not self.indexed:
                    raise OriginalSceneImportError("无法恢复选段开场背景：" + bg["resource_id"])
                self.prefix_gaps.append("开场背景不可用 · " + bg["resource_id"])
            self.current_bg = bg_id
            self.setup_bg_plane = bg.get("plane")

        cam = (row.get("visible_state") or {}).get("camera")
        if cam is not None:
            converted = _v3d_to_studio_camera(cam)
            if converted is None:
                if not self.indexed:
                    raise OriginalSceneImportError("选段开场镜头超出 Studio 范围。")
                self.prefix_gaps.append("开场镜头超出编辑范围")
            else:
                self.current_cam = converted

        # Track committed non-bubble actors at the end of this prefix row.
        for actor in row.get("actors") or []:
            ref = actor.get("source_ref") or {}
            identity = ref.get("native_identity") or []
            if len(identity) != 4:
                raise OriginalSceneImportError("选段开场立绘缺少原作身份。")
            native_actor = identity[0]
            expr_frame = identity[3]
            body_name = actor.get("resource_id") or ""
            reg = self._register_portrait(native_actor, body_name)
            if reg is None:
                if self.indexed:
                    self.prefix_gaps.append(f"开场立绘不可用 · {body_name}")
                    continue
                raise OriginalSceneImportError("无法恢复选段开场立绘：" + body_name)
            char_id, body_id, portrait_meta = reg
            if not 0 <= expr_frame < portrait_meta["image"]["expression_count"]:
                if self.indexed:
                    self.prefix_gaps.append("开场表情超出立绘帧数 · " + body_name)
                    continue
                raise OriginalSceneImportError("开场表情超出立绘帧数：" + body_name)
            placement = _baseline_placement(
                portrait_meta["image"],
                selector=native_actor,
                form=int(ref["form"]),
                reference_z=float(ref["reference_z"]),
                native_xy=list(ref["native_xy"]),
            )
            if placement is None:
                if self.indexed:
                    self.prefix_gaps.append(f"开场坐标超出编辑范围 · {body_name}")
                    continue
                raise OriginalSceneImportError("无法恢复选段开场坐标：" + body_name)
            if "group_order" in ref:
                self.opening_groups.append((ref["group_order"], f"a{native_actor}", ref["portrait_group"]))
            self.actor_state[native_actor] = {
                "present": True,
                "char_id": char_id,
                "body_id": body_id,
                "body_name": body_name,
                "form": int(ref["form"]),
                "expr": int(expr_frame),
                "x": placement["x"],
                "bottomY": placement["bottomY"],
                "height": placement["height"],
                "depth": placement["depth"],
                "native_xy": list(ref["native_xy"]),
                "reference_z": float(ref["reference_z"]),
            }

    def _finalize_prefix_state(self) -> None:
        """Freeze inherited background and atStart actors before processing ``first``."""
        if self.current_bg is not None:
            self.setup_bg = self.current_bg
        for native_actor in sorted(self.actor_state):
            st = self.actor_state[native_actor]
            if not st["present"]:
                continue
            placement = {
                "x": st["x"],
                "bottomY": st["bottomY"],
                "height": st["height"],
                "depth": st["depth"],
            }
            self._ensure_scene_actor(
                native_actor,
                char_id=st["char_id"],
                body_id=st["body_id"],
                expr=st["expr"],
                placement=placement,
                at_start=True,
            )

    # ---------------------------------------------------------------- Beat builder (first..last)
    @staticmethod
    def _commit_timing(
        commit_call: dict[str, Any] | None,
    ) -> tuple[int, bool, bool]:
        """Return (dur_ms, use_fade, apply_valid) for a portrait commit callsite.

        Never fabricates durations: explicit 4480 durations in 100..6000 map to
        fade with that exact duration; 0/1 or None/implicit commits map to cut
        (0 ms). Out-of-range explicit apply durations mark the apply call invalid.
        """
        if commit_call and "commitMs" in commit_call:
            ms = commit_call["commitMs"]
            return ms, ms > 0, True
        if commit_call is None or commit_call.get("target") != APPLY_PORTRAIT_TARGET:
            return 0, False, True
        args = commit_call.get("literal_arguments") or []
        raw_dur = args[0] if args else None
        if raw_dur is None:
            return 0, False, True
        if _is_plain_int(raw_dur):
            if raw_dur in (0, 1):
                return 0, False, True
            if 100 <= raw_dur <= 6000:
                return raw_dur, True, True
        return 0, False, False

    @staticmethod
    def _implicit_commit(commit_call: dict[str, Any] | None) -> bool:
        # Text (0x4F268@0x4F299) and speaker (0x4F1F3@0x4F226) commits both call
        # 0x620E6(nil, nil, nil); its nil duration g839 defaults to 400.
        return bool(commit_call and "commitMs" not in commit_call and (
            commit_call.get("target") == REGISTER_TEXT or commit_call.get("event_kind") == "speaker"))

    # 0x66886: native (x, y, z) end offset per mode, x/y in units of 0x620E6
    # arg2 (nil -> 125), z a fixed +/-300 on the reference depth.
    _MODE_OFFSET = {
        1: (1, 0, 0), 2: (-1, 0, 0), 3: (0, 1, 0), 4: (0, -1, 0),
        5: (1, 1, 0), 6: (-1, 1, 0), 10: (0, 0, 300), 11: (0, 0, -300),
        12: (0, 1, 300), 13: (0, 1, -300), 14: (-1, 0, 300), 15: (-1, 0, -300),
    }

    def _native_offset(self, commit_call, selector, state, mode):
        """Studio (x, bottomY, depth) delta of the 0x66886 offset at this pose."""
        ux, uy, dz = self._MODE_OFFSET[mode]
        args = (commit_call or {}).get("literal_arguments") or []
        d = args[2] if (commit_call or {}).get("target") == APPLY_PORTRAIT_TARGET and len(args) == 3 else None
        d = 125 if d is None else d
        if not _is_plain_int(d):
            return None
        image = self._body_by_id[state["body_id"]]["ext"]["image"]
        nx, ny = state["native_xy"]
        base = dict(selector=selector, form=state["form"])
        a = _baseline_placement(image, reference_z=state["reference_z"], native_xy=[nx, ny], **base)
        b = _baseline_placement(image, reference_z=state["reference_z"] + dz,
                                native_xy=[nx + ux * d, ny + uy * d], **base)
        if a is None or b is None:
            return None
        return {"x": b["x"] - a["x"], "y": b["bottomY"] - a["bottomY"], "z": b["depth"] - a["depth"]}

    def _image(self, name):
        if name not in self.overlay_images:
            info, _ = original_asset_record(self.root, name)
            if info["archive"] != "graph.bin":
                raise OriginalSceneImportError(f"{name} 不在原作图像档案里")
            self.overlay_images[name] = {k: info[k] for k in ("width","height","offset_x","offset_y")}

    def _stage_fx(self, kind):
        names = {"halo": ["EF_e08_B"], "stars": ["BG063_020_parts1", "BG063_020_parts2"],
                 "speed": ["line_a", "line_b", "line_c"],
                 "impact": [f"mag_ef100_{i}" for i in range(1, 9)], "shake": []}[kind]
        for name in names:
            self._image(name)
        return dict(op="start", effect=kind, images=names)

    def _actor_fx(self, args):
        actor, preset, loops = args
        state = self.actor_state.get(actor)
        if not state or not state["present"] or preset not in (4, 6):
            raise OriginalSceneImportError("角色特效缺少在场对象或图像")
        self.fx_actor = actor
        form = "N" if state["form"] == 1 else "L"
        names = [f"bu_effect{preset}_{form}_{i}" for i in range(1, 3 if preset == 6 else 2)]
        for name in names:
            self._image(name)
        return dict(op="start", preset=preset, loop=loops == -1, images=names)

    def _build_beat(self, row, *, is_first_beat, part, prelude=False):
        line_num = int(row["number"])
        calls = copy.deepcopy(part)
        calls_by_offset = {c["offset"]: c for c in calls}

        show_events_by_offset: dict[int, dict[str, Any]] = {}
        hide_events_by_offset: dict[int, dict[str, Any]] = {}
        for ev in row.get("actor_events") or []:
            callsite = (ev.get("source_ref") or {}).get("callsite")
            if ev.get("kind") == "show" and _is_plain_int(callsite):
                show_events_by_offset[callsite] = ev
            elif (
                ev.get("kind") == "hide"
                and ev.get("cause") == "source-hide-registration"
                and _is_plain_int(callsite)
            ):
                hide_events_by_offset[callsite] = ev

        bg_change_by_offset: dict[int, dict[str, Any]] = {}
        for chg in row.get("background_changes") or []:
            callsite = (chg.get("source_ref") or {}).get("callsite")
            if _is_plain_int(callsite):
                bg_change_by_offset[callsite] = chg

        actions: list[dict[str, Any]] = []
        used_channels: set[tuple[str, str]] = set()
        act_seq = 0

        def next_act_id() -> str:
            nonlocal act_seq
            act_seq += 1
            return f"act-{line_num}-{calls[0]['offset']}-{act_seq}"

        def add_action(
            target: str,
            typ: str,
            p: dict[str, Any],
            dur: int,
            curve: int = 3,
        ) -> bool:
            chan = _ACTION_CHANNEL.get(typ)
            if chan is None:
                return False
            mark = (target, chan)
            # Multiple independent plane operations may occur before the same
            # commit. Keep even stop + start on one plane in script order.
            if mark in used_channels:
                return False
            if typ != "stageFx":
                used_channels.add(mark)
            actions.append(
                {
                    "id": next_act_id(),
                    "target": target,
                    "type": typ,
                    "p": p,
                    "dur": int(dur),
                    "curve": int(curve),
                }
            )
            return True

        def ambience(play, resource="012"):
            if play:
                aid = self._lookup_audio("se", ("se_env.bin",), [resource])
                if not aid or not add_action("audio", "se", dict(op="play", asset=aid, volume=80, loop=True), 0):
                    raise OriginalSceneImportError(f"环境声 {resource} 无法加载或与其他音效冲突")
            else:
                if not add_action("audio", "se", dict(op="stop", asset=None, volume=0, loop=False), 2000):
                    raise OriginalSceneImportError("展望台环境声停止与其他音效冲突")
                actions[-1].update(stopResource="012", stopArchive="se_env.bin")

        mapped_offsets: set[int] = set()
        unmapped_offsets: set[int] = set()
        apply_drove_materialized: set[int] = set()
        apply_invalid_dur: set[int] = set()

        # Track the latest camera action index & originating call offset on this beat
        # so an explicit later camera call cleanly supersedes an earlier one while
        # recording the superseded call in originalUnmapped.
        camera_action_idx: int | None = None
        camera_call_offset: int | None = None

        def set_beat_camera(
            cam: dict[str, int],
            dur: int,
            curve: int,
            *,
            call_offset: int | None,
        ) -> None:
            nonlocal camera_action_idx, camera_call_offset
            if camera_action_idx is not None:
                if camera_call_offset is not None:
                    mapped_offsets.discard(camera_call_offset)
                    unmapped_offsets.add(camera_call_offset)
                actions[camera_action_idx]["p"] = dict(cam)
                actions[camera_action_idx].pop("originalLongCamera", None)
                actions[camera_action_idx]["dur"] = int(dur)
                actions[camera_action_idx]["curve"] = int(curve)
            else:
                used_channels.add(("camera", "camera"))
                camera_action_idx = len(actions)
                actions.append(
                    {
                        "id": next_act_id(),
                        "target": "camera",
                        "type": "camera",
                        "p": dict(cam),
                        "dur": int(dur),
                        "curve": int(curve),
                    }
                )
            camera_call_offset = call_offset
            self.current_cam = dict(cam)

        # If this is the first beat of a subrange (first > 158) and the inherited
        # camera differs from Studio's default (640, 360, 100), seed it unless
        # this beat itself sets a camera.
        inherited_cam_needed = (
            is_first_beat and SCENE_START_LINE < self.first <= SCENE_END_LINE and self.current_cam != _DEFAULT_CAMERA
        )
        inherited_cam_snapshot = dict(self.current_cam)

        transition = None
        wait_meta = None
        bubble = None
        setup = []
        cover = async_fade = calendar = None
        bookkeeping: list[int] = []
        portrait_groups = []
        beat_speaker = "narration"
        beat_voice: dict[str, Any] | None = None
        sound_split = None
        self._sound_rest = None

        # 0x57C5A stops SE after its cover completes, i.e. when the next beat starts.
        after_fade, self._after_fade = getattr(self, "_after_fade", None), None
        if after_fade is not None:
            add_action("audio", "se", dict(op="stop", asset=None, volume=0, loop=False), 2000)
            actions[-1]["originalAfterFade"] = after_fade

        def emits_se(call):
            target, kind = int(call["target"]), call.get("event_kind")
            args = call.get("literal_arguments") or []
            if kind == "background":
                return target in (0xD424, 0x1433B) or self.lookout_ambient
            if target == 0x57C5A:
                return False  # its stop is carried to the next beat
            return (target in (_SE_PLAY_TARGET, _SE_STOP_ALL_TARGET)
                    or (target in _HOSHI_CLEAR and (self.indexed or target == 0xD10C and is_first_beat))
                    or (target == 0x99063 and args == [1, None]))

        def can_split(done):
            # One SE per beat: end this part just before the next SE so the
            # rest keeps the original call order without an added wait.
            if not done or transition is not None or wait_meta is not None or beat_voice is not None:
                return False
            if any(int(c["target"]) in (REGISTER_TEXT, PRINT_TEXT, BUBBLE_TARGET, 0x1167, APPLY_PORTRAIT_TARGET)
                   or c.get("event_kind") in ("speaker", "portrait_show", "portrait_hide", "portrait_apply")
                   for c in done):
                return False
            return not any(a["target"] != "audio" and a["dur"] > 0 for a in actions)

        # A fade may be followed immediately by a new SE. Its stop belongs
        # to the preceding fade, so this prelude owns no new source calls.
        if after_fade is not None and calls and emits_se(calls[0]):
            actions[-1]["id"] = f"act-stop-{after_fade}"
            self._sound_rest = part
            return dict(id=f"b-stop-{after_fade}", kind="wait", dur=1, check="",
                        originalLine=line_num, originalPrelude=True, originalCalls=[],
                        originalUnmapped=[], originalSoundSplit=calls[0]["offset"], actions=actions)

        from .original_hoshi import SCREEN_TARGETS, screen_effects, screen_timing, CLEANUP, released_planes, release_planes
        for index, call in enumerate(calls):
            offset = int(call["offset"])
            target = int(call["target"])
            kind = call.get("event_kind")
            args = call.get("literal_arguments") or []
            if (self.indexed and kind == "background" and target == 0xD424 and self.lookout_ambient
                    and ("audio", "se") not in used_channels and can_split(calls[:index])):
                # Leaving the lookout for the room needs two SE ops: stop 012, then play 103.
                ambience(False)
                actions[-1]["originalAmbienceFor"] = offset
                self.lookout_ambient = False
            # Split a leading stop before motion, while the prefix is still
            # audio-only. The next sound should start with the movement.
            stop_before_motion = (
                target == MOTION.entry and index == 1 and calls[0]["target"] == _SE_PLAY_TARGET
                and actions and actions[0].get("stopResource") and any(map(emits_se, calls[index+1:]))
            )
            # Once a shake or other timed action starts it cannot be split off
            # without delaying the clear. Keep the leading SE on its own channel beat.
            sound_before_clear = (
                index == 1 and calls[0]["target"] == _SE_PLAY_TARGET
                and any(c["target"] in _HOSHI_CLEAR for c in calls[index:])
            )
            if (self.indexed and ("audio", "se") in used_channels and (emits_se(call) or stop_before_motion or sound_before_clear)
                    and can_split(calls[:index])):
                self._sound_rest = calls[index:]
                sound_split = offset
                del calls[index:]
                break

            if self.indexed and kind in ("cg_load", "cg_motion"):
                from .original_stage_ops import cg_frame, cg_view, register_cg
                moving = kind == "cg_motion"
                if call.get("dynamicArguments") or (moving and not self.current_cg):
                    unmapped_offsets.add(offset)
                    continue
                previous = self.cg_frame if self.current_cg else (0, 0, 2000)
                frame, _ = cg_frame(args, previous, motion=moving)
                if not moving:
                    key = register_cg(self, call["cg_resource"])
                    ms = args[5] if len(args) == 6 and type(args[5]) is int else 0
                    if not key or ms < 0 or not add_action("stage", "cg", {"cg": key}, ms):
                        unmapped_offsets.add(offset)
                        continue
                    self.current_cg = key
                    if self.flash_pending:
                        # 0xCF0E consumes g888 at CG commit and waits for 0x57BA4.
                        transition = dict(kind="transition", method="reveal", dur=700)
                        self.screen_hidden = self.flash_pending = False
                if not frame:
                    unmapped_offsets.add(offset)
                    continue
                if moving or frame != previous or any(v is not None for v in args[1:4]):
                    rs, scale = call["cg_rs_scale"], call["cg_stage_scale"]
                    mx, my = call["cg_xy_mult"]
                    extra = call.get("cg_arg0_mult", 1)
                    view = cg_view(frame, rs_scale=rs, stage_scale=scale, xy_mult=(mx, my),
                                   arg0_mult=extra, motion=moving)
                    ms = (args[4] or call["cg_default_dur"]) if moving else 0
                    curve = (args[5] or call["cg_default_curve"]) if moving else 3
                    if not add_action("cgview", "cgxf", view, ms, curve):
                        unmapped_offsets.add(offset)
                        continue
                    actions[-1].update(originalCgFrame=offset, originalCgScale=[rs*scale*mx*extra, rs*scale*my])
                self.cg_frame = frame
                mapped_offsets.add(offset)
                continue
            if self.indexed and kind == "eyecatch":
                from .original_stage_ops import card_effect
                if "eyecatch_bg" not in call:
                    unmapped_offsets.add(offset)
                    continue
                names = [call["eyecatch_bg"], *call["eyecatch_overlays"]]
                fx = card_effect(self, names, call["eyecatch_timing"])
                if not fx or not add_action("stage", "stageFx", fx, fx["inMs"] + fx["titleMs"] + fx["outMs"]):
                    unmapped_offsets.add(offset)
                    continue
                setup.append("clearStage")
                self.current_cg = self.current_bg = None
                self.screen_hidden = True
                for who, st in self.actor_state.items():
                    if st["present"] and who in self.scene_actors:
                        add_action(self.scene_actors[who]["key"], "exit", {"preset": "cut"}, 0)
                    st["present"] = False
                mapped_offsets.add(offset)
                continue
            if self.indexed and self.current_cg and (kind == "background" or target in _HOSHI_CLEAR):
                self.current_cg = None
                if kind == "background":
                    setup.append("clearStage")

            # Living-room sequence. Separate the slide and each waited effect
            # at the native barriers so their timing does not merge with speech.
            if target == 0x66A44:
                # 0x66A44(actor, dx, dy, z, r, T=500, type=3, wait, ui): XY relative to
                # the actor's cached position via 0x543F0, Z absolute via 0x5447C.
                st = self.actor_state.get(args[0]) if len(args) == 9 and type(args[0]) == int else None
                end = None
                if not (st and st["present"] and args[0] in self.scene_actors):
                    self.gap_reasons[offset] = "角色此时不在台上或立绘未能登记，原作移动没有可作用的立绘"
                elif call.get("dynamicArguments") or any(v is not None and type(v) != int for v in args):
                    self.gap_reasons[offset] = "角色移动参数来自运行时变量，无法静态确定"
                elif args[4] is not None:
                    self.gap_reasons[offset] = "角色旋转（0x54578）的单位与轴心未能核对，未映射到倾斜"
                elif args[7] not in (None, 0) or args[8] is not None:
                    self.gap_reasons[offset] = "角色移动的同步等待或界面参数未核对"
                elif args[6] not in (None, 2, 3) or not 0 < (args[5] or 500) <= 60000:
                    self.gap_reasons[offset] = "角色移动的缓动类型或时长不在已核对范围"
                else:
                    xy = [st["native_xy"][0] + (args[1] or 0), st["native_xy"][1] + (args[2] or 0)]
                    # 0x66A44 hands Z unchanged to 0x5447C (plane Z); close-ups project at reference-400.
                    z = st["reference_z"] if args[3] is None else args[3] + (400 if st["form"] == 0 else 0)
                    end = _baseline_placement(self._body_by_id[st["body_id"]]["ext"]["image"],
                                              selector=args[0], form=st["form"], reference_z=z, native_xy=xy)
                    if end is None:
                        self.gap_reasons[offset] = "立绘坐标、景深或投影尺寸超出预览范围"
                if end:
                    key, dur, curve = self.scene_actors[args[0]]["key"], args[5] or 500, args[6] or 3
                    # Z-only calls keep the native XY: the depth action alone re-projects the
                    # anchor (anchor_plan / anchor_at, offset ∝ 1/(z+200)), leaving the XY
                    # channel free for a same-beat MOTION preset.
                    moved = bool(args[1] or args[2]) and (end["x"] != st["x"] or end["bottomY"] != st["bottomY"])
                    # Check both channels first so a half-applied move never stays behind.
                    ok = not ((moved and (key, "xy") in used_channels)
                              or (end["depth"] != st["depth"] and (key, "z") in used_channels))
                    if ok and moved:
                        y = end["bottomY"] if end["bottomY"] != st["bottomY"] else None
                        ok = add_action(key, "move", {"x": end["x"], "y": y}, dur, curve)
                    if ok and end["depth"] != st["depth"]:
                        ok = add_action(key, "depth", {"z": end["depth"]}, dur, curve)
                    if ok:
                        st.update(native_xy=xy, reference_z=z, x=end["x"], bottomY=end["bottomY"],
                                  height=end["height"], depth=end["depth"])
                        mapped_offsets.add(offset)
                    else:
                        self.gap_reasons[offset] = "同一节拍内该角色的位置通道已被占用，未合并两次移动"
                continue
            if target in (0x67507, 0x548EC) and prelude and args in ([None], [1]):
                # 0x67507 waits XY/Z/R on portrait planes 100..131; [1] only adds 128/129 under g748.
                if target == 0x548EC and args != [None]:
                    continue
                dependency = (0x66A44, MOTION.entry) if target == 0x67507 else (V3D_MOTION_TARGET,)
                deps = [c["offset"] for c in calls if c["target"] in dependency]
                if deps and all(d in mapped_offsets for d in deps):
                    mapped_offsets.add(offset)
                elif target == 0x67507:
                    self.gap_reasons[offset] = ("同步等待之前的角色移动未全部还原，等待时长无法确定" if deps
                                                else "同步等待之前没有本句内可确定的角色移动")
                continue
            if self.indexed and kind == "timed_wait" and prelude and call.get("waitMs"):
                wait_meta = {"dur": call["waitMs"], "originalWait": offset}
                if call.get("waitArg", 0) != 0:
                    wait_meta["originalWaitArg"] = call["waitArg"]
                mapped_offsets.add(offset)
                continue
            if self.indexed and target == 0x542F6 and prelude:
                # 0x54214 waits for XY, depth and rotation on CG planes 190 and 191.
                if any(a["type"] == "cgxf" and a["dur"] for a in actions):
                    wait_meta = {"originalCgSync": offset}
                    mapped_offsets.add(offset)
                continue
            if self.indexed and kind == "camera_wait" and prelude and call.get("semantic_status") == "verified-camera-wait":
                if any(c["target"] == V3D_MOTION_TARGET and c["offset"] in mapped_offsets for c in calls):
                    wait_meta = {"originalCameraSync": offset}
                    mapped_offsets.add(offset)
                continue
            if target == 0x5886E and args == [0, True, None, None, None]:
                if add_action("stage", "stageFx", self._stage_fx("speed"), 350):
                    mapped_offsets.add(offset)
                continue
            if target == 0x99063 and args == [1, None]:
                se = self._lookup_se(77)
                if (se and add_action("audio", "se", dict(op="play", asset=se, volume=100, loop=False), 0)
                        and add_action("stage", "stageFx", self._stage_fx("impact"), 290)):
                    mapped_offsets.add(offset)
                continue
            if target == 0x5886E and args == [0, None, None, 0, None]:
                if any(c["target"] == 0x99063 and c["offset"] in mapped_offsets for c in calls):
                    setup.append("stopSpeedLines")
                    mapped_offsets.add(offset)
                continue
            if self.indexed and target == MOTION.entry and len(args) == 4 and type(args[0]) == int:
                st = self.actor_state.get(args[0])
                if st and st["present"]:
                    scale = movement_scale(st)
                    legs = MOTION.segments(args, scale)
                    if legs and add_action(self.scene_actors[args[0]]["key"], "move",
                                           dict(x=None, y=None, segments=legs), sum(s["dur"] for s in legs)):
                        actions[-1].update(originalMotion=offset, motionScale=list(scale))
                        mapped_offsets.add(offset)
                    elif args[1] is None and not call.get("dynamicArguments"):
                        self.gap_reasons[offset] = "动作预设为空，原作分派表不执行任何动作"
                    elif args[1] not in MOTION.presets:
                        self.gap_reasons[offset] = "该动作预设的关键帧未核对"
                    elif not legs:
                        self.gap_reasons[offset] = "动作预设的速度参数不在已核对范围"
                    else:
                        self.gap_reasons[offset] = "同一节拍内该角色的位置通道已被占用，未合并两次移动"
                else:
                    self.gap_reasons[offset] = "角色此时不在台上或立绘未能登记，原作动作没有可作用的立绘"
                continue
            if call.get('presentation') == 'shake':
                effect = shake(args)
                if effect and add_action("stage", "stageFx", effect, 4*effect['cycles']*effect['stepMs']):
                    actions[-1]["originalShake"] = offset
                    mapped_offsets.add(offset)
                continue
            if target == 0x75E23 and args == [6, 1, None, None]:
                # 0x736A4: Y+75 and back. Use the normal-speed 200 ms legs.
                if 6 in self.scene_actors and add_action(self.scene_actors[6]["key"], "nod", dict(amp=75, unit="script", timing="fixed"), 400):
                    actions[-1]["originalPreset"] = 1
                    mapped_offsets.add(offset)
                continue
            if not self.indexed and target == 0x54B19 and args == [None] * 7:
                if add_action("stage", "stageFx", self._stage_fx("shake"), 400):
                    mapped_offsets.add(offset)
                continue
            # 1. Text registration & print calls
            if target == REGISTER_TEXT or target == PRINT_TEXT:
                mapped_offsets.add(offset)
                continue

            # Resolve selector and show together. Do not count an orphan selector as handled.
            if target == BUBBLE_TARGET:
                bubble = call
                continue
            if target == 0x1167 and args == [None] * 5:
                beat_speaker = "you"
                mapped_offsets.add(offset)
                continue
            if self.indexed and target in _HOSHI_FADES:
                fade = _hoshi_fade(call)
                if target == 0x57BBE and fade and async_fade is None:
                    # This entry omits DissolveWait: reveal on the following action/text clock.
                    async_fade = fade[1]
                    self.screen_hidden = False
                    mapped_offsets.add(offset)
                    continue
                if not prelude or transition is not None or not fade or fade[1] > 60000:
                    self.gap_reasons[call["offset"]] = (
                        "屏幕淡入淡出含动态、颜色或附加参数，暂未转换" if not fade
                        else "屏幕淡入淡出时长超出可写回范围" if fade[1] > 60000
                        else "同一过场里有多个转场，暂未拆分")
                    unmapped_offsets.add(offset)
                    continue
                color, ms, clear = fade
                if clear:
                    # 0x57C5A stops SE (0x1B21F, 2000 ms) once the cover is complete.
                    self._after_fade = offset
                    # The player keeps only persistent stage effects after this cover.
                    self.live_fx = {k: v for k, v in self.live_fx.items() if v.get("persistent")}
                    for st in self.actor_state.values():
                        st["present"] = False
                    self.fx_actor = None
                    self.current_bg = self.current_cg = None
                    self.lookout_ambient = self.room_ambient = False
                method = f"{color}_out" if color else "reveal" if self.screen_hidden else "dissolve"
                self.screen_hidden = color is not None
                transition = dict(kind="transition", method=method, dur=ms, originalClearAfter=clear)
                if color and color.startswith("#"):
                    transition.update(method="color_out", originalCoverColor=color)
                if target == 0x8E32A:
                    self.flash_pending = True
                    transition["originalHoldMs"] = 350
                else:
                    transition["originalFade"] = offset
                mapped_offsets.add(offset)
                continue
            if self.indexed and target in _HOSHI_BOOKKEEPING and not call.get("dynamicArguments"):
                bookkeeping.append(offset)
                mapped_offsets.add(offset)
                continue
            if self.indexed and target == CLEANUP:
                planes = released_planes(call)
                if planes is None:
                    self.gap_reasons[offset] = "共用图层清理使用动态参数，释放范围无法确定"
                    unmapped_offsets.add(offset)
                    continue
                # The release acts on whatever is on the planes when the beat plays, so the
                # action carries only the native range; playback cuts the stage at that moment.
                bounds = [planes.start, planes.stop - 1]
                last = next((a for a in reversed(actions) if a["type"] == "stageFx"), None)
                if last is not None and "originalPlaneRelease" in last:
                    # Back-to-back releases with no stage effect between them act as one.
                    lo, hi = last["p"]["planes"]
                    last["p"]["planes"] = [min(lo, bounds[0]), max(hi, bounds[1])]
                    last["originalPlaneRelease"].append(offset)
                else:
                    add_action("stage", "stageFx", dict(effect="illustration", op="stop", planes=bounds), 0)
                    actions[-1]["originalPlaneRelease"] = [offset]
                for key, fx in list(self.live_fx.items()):
                    kept = release_planes(fx, planes)
                    if kept is None:
                        self.live_fx.pop(key)
                    else:
                        self.live_fx[key] = kept
                mapped_offsets.add(offset)
                continue
            if self.indexed and target in _HOSHI_GAP_REASON:
                self.gap_reasons[call["offset"]] = _HOSHI_GAP_REASON[target]
            if self.indexed and target in _HOSHI_CLEAR:
                cover = _HOSHI_CLEAR[target]
                for st in self.actor_state.values():
                    st["present"] = False
                self.fx_actor = None
                self.current_bg = None
                self.screen_hidden = True
                self.room_ambient = self.lookout_ambient = False
                setup.append("clearStage")
                if add_action("audio", "se", dict(op="stop", asset=None, volume=0, loop=False), 2000):
                    mapped_offsets.add(offset)
                continue
            if target == 0xD150 and not args:
                setup.append("fadeToWhite")
                mapped_offsets.add(offset)
                continue
            if self.indexed and target in (0x4D67F, 0x4D71C):
                if "calendar" in call:
                    calendar = call["calendar"]
                    mapped_offsets.add(offset)
                else:
                    self.gap_reasons[offset] = "日期或时段使用动态参数，无法确定后续背景"
                    unmapped_offsets.add(offset)
                continue
            if target == 0x4D67F and args[0] in (3, 13) and args[1:] == [None] * 4:
                setup.append("night" if args[0] == 13 else "morning")
                mapped_offsets.add(offset)
                continue
            if self.indexed and target == 0x57F42 and prelude and len(args) >= 2:
                mode, duration = args[0] or 0, args[1] or 700
                if type(duration) != int or duration <= 0:
                    continue
                if type(mode) is not int or mode < 0 or call.get("dynamicArguments") or any(x is not None for x in args[2:]):
                    continue
                if any(a["type"] in ("bg", "cg") for a in actions):
                    cover = None
                # 0x58131..0x58742: 01..48 are named masks, all larger IDs use diss00.
                if 1 <= mode <= 48:
                    mask = f"diss{mode:02d}"
                    self._image(mask)
                    transition = dict(kind="transition", method="mask", mask=mask, dur=duration)
                    if cover:
                        transition["originalMaskCover"] = cover
                elif cover:
                    transition = dict(kind="transition", method=f"{cover}_out", dur=duration)
                    if cover.startswith("#"):
                        transition.update(method="color_out", originalCoverColor=cover)
                else:
                    transition = dict(kind="transition", method="reveal" if self.screen_hidden else "dissolve", dur=duration)
                self.screen_hidden = bool(cover)
                mapped_offsets.add(offset)
                continue
            if target == 0x57F42 and prelude and args[0] in (0, 4, 8, 11):
                if "fadeToWhite" in setup:
                    transition = dict(kind="transition", method="white_out", dur=args[1])
                elif line_num == 341:
                    transition = dict(kind="transition", method="reveal", dur=args[1])
                elif line_num in (158, REACTION_START):
                    transition = dict(kind="transition", method="black_out" if "clearStage" in setup else "reveal",
                                      dur=args[1])
                else:
                    mask = f"diss{args[0]:02d}"
                    self._image(mask)
                    transition = dict(kind="transition", method="mask", mask=mask, dur=args[1] or 700)
                mapped_offsets.add(offset)
                continue
            if target == 0xD10C and is_first_beat:
                setup.append("clearStage")
                if add_action("audio", "se", dict(op="stop", asset=None, volume=0, loop=False), 2000):
                    mapped_offsets.add(offset)
                continue
            if self.indexed and ("hoshiCut" in call or "hoshiCutGap" in call):
                from .original_hoshi_cuts import resolve as cut_resolve, apply as cut_apply
                cut, reason = None, call.get("hoshiCutGap")
                if not reason:
                    # The arm as it plays on the current stage (a start that also moves
                    # planes already showing continues the live illustration).
                    cut, reason = cut_resolve(call["hoshiCut"], self.live_fx)
                if reason:
                    self.gap_reasons[offset] = reason
                    unmapped_offsets.add(offset)
                    continue
                if cut["kind"] != "none":
                    fx = copy.deepcopy(cut["fx"])
                    for name in fx.get("images", ()):
                        self._image(name)
                    # A start the script does not wait for runs at its own pace (no beat
                    # time); a stop carries its fade either way, as the screen overlays do.
                    # A start whose motions or threads run on past its wait (tail) plays at
                    # its own pace too, and only the wait holds the beat.
                    dur = cut["ms"] if cut["kind"] == "stop" or (cut["blocking"] and not cut.get("tail")) else 0
                    add_action("stage", "stageFx", fx, dur)
                    cut_apply(cut, self.live_fx)
                    if prelude and cut["blocking"] and cut["ms"] and wait_meta is None:
                        wait_meta = {"dur": cut["ms"]}
                mapped_offsets.add(offset)
                continue
            if self.indexed and target in SCREEN_TARGETS:
                planes = screen_effects(call)
                if not planes:
                    self.gap_reasons[offset] = "原作画面叠层的开关或变体参数未确定"
                    continue
                duration, blocking = screen_timing(call)
                for fx in planes:
                    for name in fx.get("images", ()):
                        self._image(name)
                    add_action("stage", "stageFx", fx, duration)
                    key = fx["effect"]
                    if fx["op"] == "start":
                        self.live_fx[key] = fx
                    else:
                        self.live_fx.pop(key, None)
                    if prelude and blocking and duration and wait_meta is None:
                        wait_meta = {"dur": duration}
                if target == 0x8E816 and args[0] <= 0:
                    stop_all = next((a for a in actions if a["type"] == "se" and a["p"]["op"] == "stop"
                                     and not a.get("stopResource") and not a.get("stopArchive")), None)
                    if stop_all:
                        # The frame closes during a room-wide fade. Only SE 103
                        # gets the shorter ramp, without starting a second beat.
                        stop_all.setdefault("resourceFadeMs", {})["se.bin/103"] = 1000
                    elif add_action("audio", "se", dict(op="stop", asset=None, volume=0, loop=False), 1000):
                        actions[-1]["stopResource"] = "103"
                    else:
                        self.gap_reasons[offset] = "插图已退场，音效 103 的淡出与同拍音效冲突"
                        continue
                mapped_offsets.add(offset)
                continue
            if target == 0x98B95 and args == [1, None, 1]:
                if add_action("stage", "stageFx", self._stage_fx("halo"), 0):
                    mapped_offsets.add(offset)
                continue
            if target == 0x98B95 and args == [0, None, None]:
                if line_num == 158:
                    setup.append("stopLight")
                else:
                    add_action("stage", "stageFx", dict(op="stop", effect="halo"), 0)
                mapped_offsets.add(offset)
                continue
            if target == CAMERA_PREPARE_TARGET and args == [1, None]:
                setup.append("hideMessage")
                mapped_offsets.add(offset)
                continue
            if target == 0x58EC0:
                if (len(args) != 3 or not self.actor_state.get(args[0], {}).get("present")
                        or args[1] not in (4, 6)):
                    continue
                if add_action(self.scene_actors[args[0]]["key"], "actorFx", self._actor_fx(args), 0):
                    mapped_offsets.add(offset)
                continue
            if target == 0x5BA6E and self.fx_actor is not None:
                if add_action(self.scene_actors[self.fx_actor]["key"], "actorFx", {"op":"stop"}, 100):
                    self.fx_actor = None
                    mapped_offsets.add(offset)
                continue

            # 4. Speaker call
            if kind == "speaker":
                src_info = row.get("source") or {}
                if (
                    src_info.get("speaker_name_branch") == "anonymous"
                    or row.get("speaker") in ("？？？", "???")
                ):
                    beat_speaker = "unknown"
                else:
                    sid = row.get("speaker_id") or ""
                    if target in (0x614, 0x494) and sid in self._cast_by_id:
                        self._cast_by_id[sid]["name"] = row["speaker"]
                    beat_speaker = sid if sid in self._cast_by_id else "unknown"
                voice_id = str(row.get("voice_id") or "")
                if voice_id:
                    aid = self._lookup_voice(voice_id)
                    if aid is not None:
                        beat_voice = {"asset": aid, "volume": 100}
                        mapped_offsets.add(offset)
                    else:
                        unmapped_offsets.add(offset)
                else:
                    mapped_offsets.add(offset)
                continue

            # 5. Background call
            if kind == "background":
                if target == 0xD424:
                    ambience(True, "103")
                if self.indexed:
                    self.room_ambient = target == 0xD424
                if self.lookout_ambient or target == 0x1433B:
                    self.lookout_ambient = target == 0x1433B
                    ambience(self.lookout_ambient)
                if target == 0x19E4C and (not self.indexed or call.get("background_selected") == "BG063_020"):
                    add_action("stage", "stageFx", self._stage_fx("stars"), 0)
                # Background wrappers clear visible portraits first.
                for native_actor in sorted(self.actor_state):
                    st = self.actor_state[native_actor]
                    if not st["present"]:
                        continue
                    actor_inst = self.scene_actors.get(native_actor)
                    if actor_inst is None:
                        st["present"] = False
                        continue
                    if add_action(
                        actor_inst["key"],
                        "exit",
                        {"preset": "cut"},
                        0,
                        3,
                    ):
                        st["present"] = False
                    else:
                        unmapped_offsets.add(offset)

                resource = call.get("background_selected" if self.indexed else "background_static_default")
                if self.indexed and not resource:
                    self.gap_reasons[offset] = "未能确定原作背景分支，未用默认图替代"
                chg = bg_change_by_offset.get(offset) or {}
                meta = ((chg.get("asset_ref") or {}).get("metadata")) or {}
                bg_id = (
                    self._register_background(resource, meta.get("archive"))
                    if resource
                    else None
                )
                bg_cam = _v3d_to_studio_camera(call.get(
                    "background_camera", [0, 0, -225 if target in (0x19851, 0x19E4C) else -200]))
                if bg_id is None:
                    unmapped_offsets.add(offset)
                else:
                    params = {"bg": bg_id}
                    if call.get("background_plane"):
                        params["originalBgPlane"] = call["background_plane"]
                    if add_action("stage", "bg", params, 0, 3):
                        self.current_bg = bg_id
                        if bg_cam is not None and bg_cam != self.current_cam:
                            set_beat_camera(bg_cam, 0, 3, call_offset=None)
                        if offset not in unmapped_offsets:
                            mapped_offsets.add(offset)
                    else:
                        unmapped_offsets.add(offset)
                continue

            # 6. Portrait show / swap / expression update
            if kind == "portrait_show":
                show_ev = show_events_by_offset.get(offset)
                if show_ev is None:
                    unmapped_offsets.add(offset)
                    if self.indexed:
                        self.gap_reasons[offset] = "立绘的尺寸、站位、附加参数或生效时机未能确定"
                    continue
                ref = show_ev.get("source_ref") or {}
                comp = ref.get("resource_components") or {}
                bubble_mode = comp.get("bubble_mode", 0)
                bubble_off = None
                if bubble_mode:
                    if bubble is None or bubble["bubble_mode"] != bubble_mode:
                        # Keep the rest of the scene importable; only this show is a gap.
                        unmapped_offsets.add(offset)
                        if self.indexed:
                            self.gap_reasons[offset] = "吹出立绘与同行的方向选择不一致，未能确定吹出素材"
                        continue
                    bubble_off = bubble["offset"]
                    mapped_offsets.add(bubble_off)
                    bubble = None
                identity = ref.get("native_identity") or []
                if len(identity) != 4:
                    unmapped_offsets.add(offset)
                    continue
                native_actor = int(identity[0])
                expr_frame = int(identity[3])
                form = int(ref["form"])
                native_xy = list(ref["native_xy"])
                reference_z = float(ref["reference_z"])
                body_name = str(comp["base_resource"]) + ("L" if form == 0 and not bubble_mode else "")

                reg = self._register_portrait(native_actor, body_name)
                if reg is None:
                    unmapped_offsets.add(offset)
                    if bubble_off is not None:
                        mapped_offsets.discard(bubble_off)
                        unmapped_offsets.add(bubble_off)
                        if self.indexed:
                            self.gap_reasons[offset] = "原作 graph_bs.bin 中缺少该吹出立绘或其表情帧，未用替代图"
                    continue
                char_id, body_id, portrait_meta = reg
                if not 0 <= expr_frame < int(portrait_meta["image"]["expression_count"]):
                    unmapped_offsets.add(offset)
                    continue
                placement = _baseline_placement(
                    portrait_meta["image"],
                    selector=native_actor,
                    form=form,
                    reference_z=reference_z,
                    native_xy=native_xy,
                )
                if placement is None:
                    unmapped_offsets.add(offset)
                    if self.indexed:
                        self.gap_reasons[offset] = "立绘坐标、景深或投影尺寸超出预览范围"
                    continue

                commit_off = show_ev.get("commit_callsite")
                commit_call = calls_by_offset.get(commit_off) if _is_plain_int(commit_off) else None
                commit_dur, use_fade, apply_ok = self._commit_timing(commit_call)
                if not apply_ok and _is_plain_int(commit_off):
                    apply_invalid_dur.add(commit_off)

                actor_inst = self._ensure_scene_actor(
                    native_actor,
                    char_id=char_id,
                    body_id=body_id,
                    expr=expr_frame,
                    placement=placement,
                    at_start=False,
                )
                actor_key = actor_inst["key"]
                st = self.actor_state.get(native_actor)
                entry_mode = (show_ev.get("static_endpoint") or {}).get("entry_mode")

                # Compute actor's base bottomY / depth for re-entry comparisons
                init_body_src = self._body_by_id[actor_inst["body"]]["src"]
                base_x = actor_inst["x"]
                base_bottom_y = actor_inst["ov"].get("bottomY", init_body_src["bottomY"])
                base_depth = actor_inst["ov"].get("depth", init_body_src["depth"])

                if st is None or not st["present"]:
                    # Actor entering (or re-entering) stage
                    enter_ok = add_action(
                        actor_key,
                        "enter",
                        {"preset": "fade" if use_fade else "cut"},
                        commit_dur if use_fade else 0,
                        3,
                    )
                    if not enter_ok:
                        unmapped_offsets.add(offset)
                        continue
                    # Studio scales height from the actor's first depth. The HCB
                    # height is already projected at this particular entrance.
                    actions[-1]["nativeBaseHeight"] = placement["height"] * (placement["depth"] + 200) / (base_depth + 200)
                    # 0x620E6 offsets the start pose by 0x66886 and fades in over
                    # g839: the explicit 0x61E37 duration, or 400 for nil/implicit.
                    entry_offset = None
                    if entry_mode in self._MODE_OFFSET and (use_fade or self._implicit_commit(commit_call)):
                        if not use_fade:
                            actions[-1].update(dur=400, p={"preset": "fade"})
                        entry_offset = self._native_offset(commit_call, native_actor, dict(
                            body_id=body_id, form=form, reference_z=reference_z, native_xy=native_xy), entry_mode)
                        if entry_offset is not None:
                            actions[-1]["nativeMode"] = entry_mode
                            actions[-1]["nativeOffset"] = entry_offset
                        else:
                            self.gap_reasons[offset] = f"立绘进场方式 {entry_mode} 的位移起点超出预览范围，已按淡入进场"
                    # A cut commit (0/1 ms) shows at once, so its start offset is never visible.
                    entry_cut = actions[-1]["p"].get("preset") != "fade" and (
                        entry_mode in (1, 2, 5, 6) or bool(commit_call and "commitMs" in commit_call))
                    if bubble_mode:
                        actions[-1]["bubbleSide"] = bubble_mode
                    bound_body = st["body_id"] if st is not None else actor_inst["body"]
                    bound_expr = st["expr"] if st is not None else actor_inst["expr"]
                    bound_form = st["form"] if st is not None else form
                    all_ok = True
                    if body_id != bound_body:
                        policy = "keep" if form == bound_form and "吹出" not in st["body_name"] else "source"
                        if not add_action(
                            actor_key,
                            "swap",
                            {"body": body_id, "policy": policy, "expr": expr_frame},
                            commit_dur if use_fade else 0,
                            3,
                        ):
                            all_ok = False
                    elif expr_frame != bound_expr:
                        if not add_action(actor_key, "expr", {"expr": expr_frame}, 0, 3):
                            all_ok = False
                    if placement["x"] != base_x or placement["bottomY"] != base_bottom_y:
                        y_val = placement["bottomY"] if placement["bottomY"] != base_bottom_y else None
                        if not add_action(
                            actor_key,
                            "move",
                            {"x": placement["x"], "y": y_val},
                            commit_dur if use_fade else 0,
                            3,
                        ):
                            all_ok = False
                    if placement["depth"] != base_depth:
                        if not add_action(
                            actor_key,
                            "depth",
                            {"z": placement["depth"]},
                            commit_dur if use_fade else 0,
                            3,
                        ):
                            all_ok = False
                    self.actor_state[native_actor] = {
                        "present": True,
                        "char_id": char_id,
                        "body_id": body_id,
                        "body_name": body_name,
                        "form": form,
                        "expr": expr_frame,
                        "x": placement["x"],
                        "bottomY": placement["bottomY"],
                        "height": placement["height"],
                        "depth": placement["depth"],
                        "native_xy": native_xy,
                        "reference_z": reference_z,
                    }
                    if _is_plain_int(commit_off):
                        apply_drove_materialized.add(commit_off)
                    if all_ok and (entry_mode in (None, 0) or entry_offset is not None or entry_cut):
                        mapped_offsets.add(offset)
                    else:
                        unmapped_offsets.add(offset)
                else:
                    # Actor already present: swap body, change expression, and/or move/depth
                    all_ok = True
                    xy_changed = native_xy != st["native_xy"]
                    depth_changed = placement["depth"] != st["depth"]
                    if body_id != st["body_id"]:
                        policy = "keep" if form == st["form"] else "source"
                        if not add_action(
                            actor_key,
                            "swap",
                            {"body": body_id, "policy": policy, "expr": expr_frame},
                            commit_dur if use_fade else 0,
                            3,
                        ):
                            all_ok = False
                        need_move = (
                            xy_changed
                            if policy == "keep"
                            else (placement["x"] != st["x"] or placement["bottomY"] != st["bottomY"])
                        )
                        if need_move:
                            y_val = placement["bottomY"] if placement["bottomY"] != st["bottomY"] else None
                            if not add_action(
                                actor_key,
                                "move",
                                {"x": placement["x"], "y": y_val},
                                commit_dur if use_fade else 0,
                                3,
                            ):
                                all_ok = False
                        if depth_changed:
                            if not add_action(
                                actor_key,
                                "depth",
                                {"z": placement["depth"]},
                                commit_dur if use_fade else 0,
                                3,
                            ):
                                all_ok = False
                    else:
                        if expr_frame != st["expr"]:
                            if not add_action(actor_key, "expr", {"expr": expr_frame}, 0, 3):
                                all_ok = False
                        if xy_changed and (
                            placement["x"] != st["x"] or placement["bottomY"] != st["bottomY"]
                        ):
                            y_val = placement["bottomY"] if placement["bottomY"] != st["bottomY"] else None
                            if not add_action(
                                actor_key,
                                "move",
                                {"x": placement["x"], "y": y_val},
                                commit_dur if use_fade else 0,
                                3,
                            ):
                                all_ok = False
                        if depth_changed:
                            if not add_action(
                                actor_key,
                                "depth",
                                {"z": placement["depth"]},
                                commit_dur if use_fade else 0,
                                3,
                            ):
                                all_ok = False
                    if all_ok:
                        st.update(
                            body_id=body_id,
                            body_name=body_name,
                            form=form,
                            expr=expr_frame,
                            x=placement["x"],
                            bottomY=placement["bottomY"],
                            height=placement["height"],
                            depth=placement["depth"],
                            native_xy=native_xy,
                            reference_z=reference_z,
                        )
                        if _is_plain_int(commit_off):
                            apply_drove_materialized.add(commit_off)
                        mapped_offsets.add(offset)
                    else:
                        unmapped_offsets.add(offset)
                if all_ok and ref.get("group_order") == offset:
                    portrait_groups.append([actor_key, ref["portrait_group"]])
                continue

            # 7. Portrait hide
            if kind == "portrait_hide" or target == CLEAR_PORTRAIT_TARGET:
                hide_ev = hide_events_by_offset.get(offset)
                native_actor = call.get("native_actor")
                if hide_ev is None or not _is_plain_int(native_actor):
                    unmapped_offsets.add(offset)
                    continue
                st = self.actor_state.get(native_actor)
                actor_inst = self.scene_actors.get(native_actor)
                if st is None or not st["present"] or actor_inst is None:
                    unmapped_offsets.add(offset)
                    continue
                commit_off = hide_ev.get("commit_callsite")
                commit_call = calls_by_offset.get(commit_off) if _is_plain_int(commit_off) else None
                commit_dur, use_fade, apply_ok = self._commit_timing(commit_call)
                if not apply_ok and _is_plain_int(commit_off):
                    apply_invalid_dur.add(commit_off)
                if not add_action(
                    actor_inst["key"],
                    "exit",
                    {"preset": "fade" if use_fade else "cut"},
                    commit_dur if use_fade else 0,
                    3,
                ):
                    unmapped_offsets.add(offset)
                    continue
                st["present"] = False
                if _is_plain_int(commit_off):
                    apply_drove_materialized.add(commit_off)
                # 0x61954 stores the mode in g518+k; at commit 0x66886 turns it into
                # the end offset of 0x4AE87 (d=125 when 0x620E6 arg2 is nil) while
                # 0x64B70 fades alpha to 0 over the same commit duration g839.
                mode = hide_ev.get("mode")
                directional = mode in self._MODE_OFFSET
                # 0x64B70 fades every mode except 9 (nil/0 included) over g839.
                if (directional or mode in (None, 0)) and not use_fade and self._implicit_commit(commit_call):
                    actions[-1].update(dur=400, p={"preset": "fade"})
                    use_fade = True
                exit_offset = self._native_offset(commit_call, native_actor, st, mode) if directional and use_fade else None
                if exit_offset is not None:
                    actions[-1]["nativeMode"] = mode
                    actions[-1]["nativeOffset"] = exit_offset
                    mapped_offsets.add(offset)
                elif mode in (None, 0) or (directional and not use_fade and commit_call
                                           and "commitMs" in commit_call):
                    # A 0/1 ms commit hides at once, so its end offset is never visible.
                    mapped_offsets.add(offset)
                else:
                    unmapped_offsets.add(offset)
                    self.gap_reasons[offset] = (
                        f"立绘退场方式 {mode} 已按淡出退场，但位移终点超出预览范围"
                        if directional and use_fade else
                        f"立绘退场方式 {mode} 的提交时长未能从原调用确定"
                        if directional else
                        f"立绘退场方式 {mode} 在原作 0x66886 中没有位移分支")
                continue

            # 8. Explicit portrait apply (0x61E37) - finalized after loop
            if kind == "portrait_apply" and target == APPLY_PORTRAIT_TARGET:
                continue

            # 9. Camera V3DSet
            if kind == "v3d_set" or target == V3D_SET_TARGET:
                cam = _v3d_to_studio_camera(call.get("static_endpoint"))
                if cam is None:
                    unmapped_offsets.add(offset)
                    continue
                if cam == self.current_cam and camera_action_idx is None:
                    mapped_offsets.add(offset)
                else:
                    set_beat_camera(cam, 0, 3, call_offset=offset)
                    mapped_offsets.add(offset)
                continue

            # 10. Camera V3DMotion
            if kind == "v3d_move" or target == V3D_MOTION_TARGET:
                cam = _v3d_to_studio_camera(call.get("static_endpoint"))
                raw_dur = call.get("duration")
                # function_4412 assigns 500 to stack[-9] and 3 to stack[-8] for Nil.
                if raw_dur is None and len(args) == 11 and args[3] is None:
                    raw_dur = 500
                raw_curve = args[4] if len(args) > 4 else None
                curve = 3 if raw_curve in (None, 3) else (2 if raw_curve == 2 else None)
                # 星空 HD 跨页长镜头：4412 第 6 参数 True＝点击推进不终止这段移动，4412 本身不等待，
                # 原作在随后的普通台词里继续移动（如第 1044 / 1068 句 140000 ms）。
                # 映射成一条持续镜头（introFrom＝本拍已瞬切的起点或当前镜头），不加长本拍、不另加镜头；
                # 本拍已有带时长的移动或已有持续镜头时没有准确起点，保持未映射。
                if (
                    self.indexed
                    and cam is not None
                    and curve is not None
                    and len(args) == 11
                    and args[5] is True
                    and _is_plain_int(raw_dur)
                    and 6000 < raw_dur <= 600000
                ):
                    prev = actions[camera_action_idx] if camera_action_idx is not None else None
                    if prev is not None and (prev.get("dur") != 0 or "introFrom" in prev["p"]):
                        unmapped_offsets.add(offset)
                        continue
                    start = dict(prev["p"]) if prev is not None else dict(self.current_cam)
                    if prev is None:
                        used_channels.add(("camera", "camera"))
                        camera_action_idx = len(actions)
                        prev = {"id": next_act_id(), "target": "camera", "type": "camera"}
                        actions.append(prev)
                    prev["p"] = {**cam, "introFrom": start}
                    prev["dur"] = int(raw_dur)
                    prev["curve"] = int(curve)
                    prev["originalLongCamera"] = offset
                    # 起点那条调用仍由这条动作承载（不标未映射）；同拍再有镜头覆盖时把这条长镜头记为未映射
                    camera_call_offset = offset
                    self.current_cam = dict(cam)
                    mapped_offsets.add(offset)
                    continue
                if (
                    cam is None
                    or not (_is_plain_int(raw_dur) and 0 <= raw_dur <= 6000)
                    or curve is None
                ):
                    unmapped_offsets.add(offset)
                    continue
                set_beat_camera(cam, raw_dur, curve, call_offset=offset)
                mapped_offsets.add(offset)
                continue

            # 11. BGM play (0x56C8C)
            if (target in _MUSIC_WRAPPERS or call.get("musicTrack")) and len(args) == 1:
                args = [call.get("musicTrack") or _MUSIC_WRAPPERS[target], 1000, 1, args[0], None]
                target = _BGM_PLAY_TARGET
            if target == _BGM_PLAY_TARGET:
                if len(args) == 5 and _is_plain_int(args[0]):
                    aid = self._lookup_bgm(args[0])
                    dur = 0 if args[1] is None else (args[1] if _is_plain_int(args[1]) and 0 <= args[1] <= 6000 else None)
                    loop = True if args[2] in (None, True, 1) else (False if args[2] in (False, 0) else None)
                    vol = 100 if args[3] is None else (args[3] if _is_plain_int(args[3]) and 0 <= args[3] <= 100 else None)
                    if (
                        aid is not None
                        and dur is not None
                        and loop is not None
                        and vol is not None
                        and add_action(
                            "audio",
                            "bgm",
                            {"op": "play", "asset": aid, "volume": vol, "loop": loop},
                            dur,
                            3,
                        )
                    ):
                        mapped_offsets.add(offset)
                        continue
                unmapped_offsets.add(offset)
                continue

            # 12. BGM stop (0x5731E)
            if target == _BGM_STOP_TARGET:
                bound = self.indexed and len(args) == 1 and _is_plain_int(args[0]) and not call.get("dynamicArguments")
                if args == [None]:
                    args = [3000]
                if len(args) == 1 and _is_plain_int(args[0]) and 0 <= args[0] <= (60000 if bound else 6000):
                    if add_action(
                        "audio",
                        "bgm",
                        {"op": "stop", "asset": None, "volume": 0, "loop": False},
                        args[0],
                        3,
                    ):
                        if bound:
                            actions[-1]["originalAudioFade"] = [offset, 0]
                        mapped_offsets.add(offset)
                        continue
                unmapped_offsets.add(offset)
                continue

            # 13. SE play (0x566D6)
            if target == _SE_PLAY_TARGET:
                if len(args) == 4 and args[2] == 0:
                    if add_action("audio", "se", {"op": "stop", "asset": None, "volume": 0, "loop": False}, args[1] or 0):
                        actions[-1]["stopResource"] = f"{args[0]:03d}"
                        mapped_offsets.add(offset)
                    continue
                if len(args) == 4 and _is_plain_int(args[0]) and args[2] in (None, True, 1):
                    aid = self._lookup_se(args[0])
                    dur = 0 if args[1] is None else (args[1] if _is_plain_int(args[1]) and 0 <= args[1] <= 6000 else None)
                    vol = 100 if args[3] is None else (args[3] if _is_plain_int(args[3]) and 0 <= args[3] <= 100 else None)
                    if (
                        aid is not None
                        and dur is not None
                        and vol is not None
                        and add_action(
                            "audio",
                            "se",
                            {"op": "play", "asset": aid, "volume": vol, "loop": False},
                            dur,
                            3,
                        )
                    ):
                        mapped_offsets.add(offset)
                        continue
                unmapped_offsets.add(offset)
                continue

            # 14. SE stop all (0x569DA)
            if target == _SE_STOP_ALL_TARGET:
                if len(args) == 1 and _is_plain_int(args[0]) and 0 <= args[0] <= 6000:
                    if add_action(
                        "audio",
                        "se",
                        {"op": "stop", "asset": None, "volume": 0, "loop": False},
                        args[0],
                        3,
                    ):
                        mapped_offsets.add(offset)
                        continue
                unmapped_offsets.add(offset)
                continue

            # 15. Any other native call cannot be reliably materialized -> unmapped
            unmapped_offsets.add(offset)

        # Finalize explicit 0x61E37 portrait_apply calls
        for call in calls:
            offset = int(call["offset"])
            if call.get("target") == APPLY_PORTRAIT_TARGET:
                if offset in apply_drove_materialized and offset not in apply_invalid_dur:
                    mapped_offsets.add(offset)
                else:
                    unmapped_offsets.add(offset)

        # Seed inherited camera on first beat of a subrange if beat didn't emit its own camera
        if inherited_cam_needed and camera_action_idx is None:
            set_beat_camera(inherited_cam_snapshot, 0, 3, call_offset=None)
        if is_first_beat and self.room_ambient and ("audio", "se") not in used_channels:
            ambience(True, "103")
        if is_first_beat and self.lookout_ambient and ("audio", "se") not in used_channels:
            ambience(True)
        if is_first_beat and self.inherited_music and ("audio", "bgm") not in used_channels:
            music = self._lookup_bgm(self.inherited_music)
            if music:
                add_action("audio", "bgm", {"op": "play", "asset": music, "volume": 100, "loop": True}, 0)
            elif self.indexed:
                self.prefix_gaps.append("开场音乐不可用")
            else:
                raise OriginalSceneImportError("选段开始前的音乐资源不可用，无法恢复开场状态。")

        # Preserve exact call order for originalUnmapped; never lose any call silently
        original_unmapped: list[int] = []
        seen_unmapped: set[int] = set()
        for call in calls:
            offset = int(call["offset"])
            if offset in unmapped_offsets or offset not in mapped_offsets:
                if offset not in seen_unmapped:
                    seen_unmapped.add(offset)
                    original_unmapped.append(offset)

        beat: dict[str, Any] = {
            "id": f"b-line-{line_num}",
            "kind": "line",
            "speaker": beat_speaker,
            "text": str(row.get("text") or ""),
            "check": "",
            "actions": actions,
            "originalLine": line_num,
            "originalCalls": calls,
            "originalUnmapped": original_unmapped,
        }
        if prelude or sound_split is not None:
            beat.update(id=f"b-pre-{line_num}-{calls[0]['offset']}", kind="wait", originalPrelude=True)
            if sound_split is not None:
                # Audio-only cut point: 1 ms keeps the next SE in its own channel slot.
                beat.update(dur=1, originalSoundSplit=sound_split)
            elif transition:
                beat.update(transition)
            elif wait_meta:
                beat.update(wait_meta)
            del beat["text"], beat["speaker"]
        elif beat_voice is not None:
            beat["voice"] = beat_voice
        if self.indexed and not prelude and beat_speaker == "unknown" and row.get("speaker"):
            beat["originalSpeakerName"] = row["speaker"]
        if setup:
            beat["stageSetup"] = setup
        if calendar is not None:
            beat["originalCalendar"] = calendar
        if async_fade is not None:
            beat["originalAsyncFade"] = async_fade
        if portrait_groups:
            beat["originalPortraitGroups"] = portrait_groups
        if bookkeeping:
            # Bookkeeping and empty functions have no stage effect and stay in the HCB.
            beat["originalBookkeeping"] = bookkeeping
        return beat

    def _emit_beats(self, row, *, part, prelude=False):
        # A part split before a second SE continues with the remaining calls in order.
        while True:
            self.beats.append(self._build_beat(row, is_first_beat=not self.beats, part=part, prelude=prelude))
            part, self._sound_rest = self._sound_rest, None
            if not part:
                return

    def build(self) -> dict[str, Any]:
        from .original_hoshi import SCREEN_TARGETS as hoshi_screens, screen_timing
        prefix = [row for row in self.rows if int(row["number"]) < self.first]
        if prefix:
            self._replay_prefix(prefix)
        self._finalize_prefix_state()
        opening_camera = dict(self.current_cam)

        initial_fx = None
        for call in self.inherited_native:
            if call["target"] in (0x98B95, 0x19E4C):
                key = "halo" if call["target"] == 0x98B95 else "stars"
                self.initial_effects[key] = self._stage_fx(key)
            if call["target"] == 0x58EC0:
                args = call["literal_arguments"]
                if not self.actor_state.get(args[0], {}).get("present") or args[1] not in (4, 6):
                    self.prefix_gaps.append("开场角色特效无法还原")
                    continue
                initial_fx = dict(target=f"a{call['literal_arguments'][0]}", p=self._actor_fx(call["literal_arguments"]))
        self.live_fx = dict(self.initial_effects)
        for row in self.rows:
            if not self.first <= row["number"] <= self.last:
                continue
            calls = row["functions"]["source_ref"]["calls"]
            # Commit a separate transition beat at each dissolve. A prior
            # actor exit must finish on the old set before the background changes.
            start = 0
            for i, call in enumerate(calls):
                if (self.indexed and call["target"] == 0x542F6
                        and any(c.get("event_kind") == "cg_motion" for c in calls[start:i])):
                    self._emit_beats(row, part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if self.flash_pending and call.get("event_kind") == "cg_load":
                    self._emit_beats(row, part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if self.indexed and call["target"] in hoshi_screens and screen_timing(call)[1]:
                    # The original waits for the overlay crossfade / exit before continuing.
                    self._emit_beats(row, part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if self.indexed and (call.get("hoshiCut") or {}).get("blocking"):
                    # A cut-in arm that waits on its own tween holds the script there.
                    self._emit_beats(row, part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if call.get("event_kind") == "eyecatch" or call["target"] in (0x67507, 0x548EC) or (
                        call["target"] == 0x5886E and call["literal_arguments"][1] is None):
                    self._emit_beats(row,
                                                       part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if self.indexed and (
                        (call.get("event_kind") == "timed_wait" and call.get("waitMs"))
                        or (call.get("event_kind") == "camera_wait"
                            and call.get("semantic_status") == "verified-camera-wait")):
                    self._emit_beats(row,
                                                       part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if (row["number"] > SCENE_END_LINE and call["target"] == V3D_MOTION_TARGET
                        and not any(c["target"] == 0x548EC for c in calls[i+1:])
                        and any(c["target"] == CAMERA_PREPARE_TARGET for c in calls[start:i])):
                    self._emit_beats(row,
                                                       part=calls[start:i + 1], prelude=True)
                    start = i + 1
                    continue
                if call["target"] == REGISTER_TEXT and any(
                        c["target"] == CAMERA_PREPARE_TARGET for c in calls[start:i]):
                    self._emit_beats(row,
                                                       part=calls[start:i], prelude=True)
                    start = i
                fades = (0x57F42, *_HOSHI_FADES) if self.indexed else (0x57F42,)
                if (row["number"] > SCENE_END_LINE and call["target"] == APPLY_PORTRAIT_TARGET
                        and any(c["target"] in fades for c in calls[i + 1:])):
                    continue
                if call["target"] == APPLY_PORTRAIT_TARGET or (call["target"] in fades and call["target"] != 0x57BBE):
                    self._emit_beats(row,
                                                       part=calls[start:i+1], prelude=True)
                    start = i + 1
            self._emit_beats(row, part=calls[start:])

        doc = self._project(opening_camera, initial_fx)
        if self.prefix_gaps:
            doc['project']['originalHcb']['openingWarnings'] = self.prefix_gaps
        return doc

    def _project(self, opening_camera, initial_fx=None, title="星空的记忆 HD"):
        # Only keep cast characters that actually have at least one verified body
        valid_cast = [c for c in self.cast_list if c.get("bodies")]
        valid_cast_ids = {c["id"] for c in valid_cast}
        actors_list = [
            actor
            for actor in self.scene_actors.values()
            if actor["char"] in valid_cast_ids
        ]

        scene_id = "story-scene-0001"
        scene_title = f"{title} · 第 {self.first}～{self.last} 句"
        scene = {
            "id": scene_id,
            "title": scene_title,
            "anchor": None,
            "setup": {
                "bg": self.setup_bg,
                "cg": None,
            },
            "actors": actors_list,
            "beats": self.beats,
            "exit": {"type": "end"},
        }

        if self.setup_cg:
            scene["setup"].update(self.setup_cg)
        if self.setup_bg_plane:
            scene["setup"]["originalBgPlane"] = self.setup_bg_plane
        if self.opening_cover:
            scene["setup"]["originalCover"] = self.opening_cover
        if self.opening_calendar:
            scene["setup"]["originalCalendar"] = self.opening_calendar
        if self.opening_groups:
            scene["setup"]["originalPortraitGroups"] = [[k, g] for _, k, g in sorted(self.opening_groups)]
        if self.first > SCENE_END_LINE and opening_camera != _DEFAULT_CAMERA:
            scene["setup"]["originalCamera"] = opening_camera
        if self.initial_effects:
            scene["setup"]["stageFx"] = self.initial_effects
        if initial_fx:
            scene["setup"]["actorFx"] = initial_fx
        project_source = self.source_id if self.source_id in _PROJECT_GAMES else "hoshi"
        project: dict[str, Any] = {
            "title": f"原作导入 · {scene_title}",
            "source": project_source,
            "nextSerial": 2,
            "cgTestSceneId": None,
            "originalHcb": {
                "path": self.source_display,
                "first": self.first,
                "last": self.last,
                "sourceId": self.source_id,
                "images": self.overlay_images,
            },
            "externalSources": self.external_sources,
            "externalGraphics": self.external_graphics,
            "audioAssets": self.audio_assets,
            "variables": {},
            "cast": valid_cast,
            "chapters": [
                {
                    "id": "ch-original-1",
                    "title": f"原作选段（第 {self.first}～{self.last} 句）",
                    "note": f"自动导入自 {Path(self.source_display).name} 第 {self.first}～{self.last} 句",
                    "test": False,
                    "scenes": [scene_id],
                }
            ],
            "scenes": {scene_id: scene},
        }
        return {
            "schema": PROJECT_SCHEMA,
            "project": project,
        }


def make_project(
    root: Path,
    source: Path,
    first: int,
    last: int,
    source_id: str = "hoshi",
) -> dict[str, Any]:
    """Import a verified Hoshimemo HD original scene slice into a desktop project dict."""
    if not isinstance(source_id, str) or not _RT_SOURCE_RE.fullmatch(source_id):
        raise OriginalSceneImportError("source_id 格式不合法")
    first_line, last_line = scene_line_range(first, last, timeline=True)
    root_path = Path(root).resolve(strict=True)
    source_arg = Path(source) if source is not None else (root_path / ".Hoshimemo_HD.hcb")

    manifest = extract_original_scene(
        root_path,
        source_arg,
        start_line=REACTION_START if first_line >= REACTION_START else SCENE_START_LINE,
        end_line=last_line, timeline=True,
    )

    def _source_asset(name: str) -> dict[str, Any]:
        record, _ = original_asset_record(root_path, name)
        return {
            "asset_id": f"original-{record['archive']}-{record['entry_index']}",
            "metadata": record,
            "source_record": record,
        }

    attach_original_scene_materials(manifest, _source_asset)

    source_display = str(source) if source is not None else str(manifest["source"]["hcb_path"])
    builder = _OriginalTimelineBuilder(
        root=root_path,
        source_display=source_display,
        first=first_line,
        last=last_line,
        source_id=source_id,
        rows=manifest["lines"],
    )
    try:
        return builder.build()
    finally:
        builder.close()


__all__ = ["PROJECT_SCHEMA", "make_project"]

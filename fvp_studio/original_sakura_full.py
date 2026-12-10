"""On-demand full-HCB Sakura timeline converter, prefix restorer, and unmapped reporter."""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gui_runtime import GuiRuntimeError
from .original_actor_motion import decode_actor_motion, plan_actor_motion_actions
from .original_actor_color import decode_actor_color, check_actor_color_apply_context
from .sakura_motion import gesture
from .original_performance import shake
from .original_sakura_catalog import (
    ACTOR_FX_STOP,
    ACTOR_FX_WRAPPER,
    HALO_WRAPPER,
    MOTION_WRAPPER,
    PRINT_TARGET,
    SCREEN_LIGHT,
    SE_PLAY,
    SE_SYS_PLAY,
    PORTRAIT_EXIT,
    PORTRAIT_BATCH_HIDE,
    TRANSITION_TARGET,
    SakuraCatalog,
    eval_bg_wrapper,
    speaker_display_name,
)
from .original_scene_import import OriginalSceneImportError
from .original_stage_ops import (
    CG_ARCHIVES,
    card_effect,
    apply_commit,
    apply_eyecatch_state_call,
    cg_frame,
    cg_motion_timing,
    cg_view,
    eval_eyecatch,
    portrait_preset_for_mode,
    resolve_camera_wait,
    resolve_portrait_commit,
    resolve_timed_wait,
)
from .original_timeline_import import (
    _DEFAULT_CAMERA,
    _OriginalTimelineBuilder,
    _graphic_def,
)

STAGE_CLEAR_BLACK = 0x104E8
STAGE_CLEAR_WHITE = 0x1052C
STAGE_CLEAR_ALT1 = 0x10570
STAGE_CLEAR_ALT2 = 0x105B4

CAM_CUT = 0x5261B
CAM_MOVE = 0x526A3
CAM_RESET = 0x529E4
# CAM_MOVE substitutes 495 for nil before subtracting 25 on the regular path.
CAM_DEFAULT_MS = 495 - 25

BGM_STOP = 0x5525F
ENV_STOP = 0x550BF
ENV_UNMUTE = 0x55113

EYECATCH = 0x4B836
CALENDAR_SET = 0x4B135
CALENDAR_SAVE = 0x4B1D2
CALENDAR_RESTORE = 0x4B1DD
FLASHBACK_SET = 0x4B1F4
CHAPTER_META = 0x4B21B
LOCATION_TITLE = 0x4D788

CG_MOTION = 0x5207E
SCREEN_EFFECT_ALT = 0x55A57
SCREEN_EFFECT_ALT2 = 0x55CB5

_AU_DUR_MAX = 60000
_TX_MASK_MIN = 100
_TX_MASK_MAX = 3000
_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SUPPORTED_ACTOR_FX = frozenset((4, 6, 22, 23))
_SIZE_FX_CODE = {0: "L", 1: "N", 2: "F", -1: "U"}

_KNOWN_UNMAPPED_REASONS: dict[int, str] = {
    CG_MOTION: "CG 局部平移/缩放演出（0x5207E）缺少当前 CG 或含未支持参数",
    PORTRAIT_BATCH_HIDE: "批量立绘提交（0x60441）前缺少待提交动作或含未支持参数",
    SCREEN_EFFECT_ALT: "原作屏幕闪烁/特效（0x55A57）暂未转换",
    SCREEN_EFFECT_ALT2: "原作屏幕遮罩特效（0x55CB5）暂未转换",
    0x68C85: "原作角色立绘运动（0x68C85）缺少在场角色或含未支持参数",
    0x69F71: "原作色调/光照调整（0x69F71）暂未转换",
    0x16F51: "原作光影叠层含未识别参数",
    0x493AC: "原作特殊菜单/系统交互（0x493AC）暂未转换",
    0x37708: "原作定时等待（0x37708）含未支持参数或无限等待",
    0x376B4: "原作线程等待（0x376B4）含未支持参数",
    0x528FF: "原作镜头运动同步等待（0x528FF）缺少前置镜头动作或含未支持参数",
    0x4A5DE: "原作对话框隐藏动画暂未转换",
    0x4A128: "原作对话框显示控制暂未转换",
    0x55946: "原作特殊转场控制（0x55946）暂未转换",
    0x5599D: "原作特殊视觉效果（0x5599D）暂未转换",
    0x6D041: "原作分支选项（0x6D041）暂未转换",
    STAGE_CLEAR_ALT1: "非黑白清屏方式（0x10570）暂未转换",
    STAGE_CLEAR_ALT2: "非黑白清屏方式（0x105B4）暂未转换",
}


@dataclass
class _ActorSlot:
    who: int
    pose: int
    outfit: int
    frame: int
    size_code: int
    position: int
    z: int
    dx: int
    dy: int
    prim_z: int | None = None
    tint: tuple[int, int, int] | None = None


@dataclass
class _PrefixState:
    globals_state: dict[int, Any] = field(
        default_factory=lambda: {1247: 1, 1248: 1, 1250: 0, 1253: -2, 273: None, 310: 0}
    )
    bg: str | None = None
    bg_plane: dict[str, int] = field(default_factory=dict)
    cg: str | None = None
    cg_view: tuple[int, int, int] = (0, 0, 2000)
    screen_color: str | None = None  # "black" | "white" | None
    camera: tuple[int, int, int] = (0, 0, 0)
    bgm: int | None = None
    env: int | None = None
    loop_se: dict[int, int] = field(default_factory=dict)  # se_id -> volume
    particle: int | None = None
    stage_fx: dict[str, dict[str, Any]] = field(default_factory=dict)
    actor_fx: tuple[int, int, bool] | None = None  # (who, preset, loop)
    actors: dict[int, _ActorSlot] = field(default_factory=dict)


def _apply_bookkeeping(target: int, args: list[Any], g: dict[int, Any]) -> bool:
    """Apply pure global-state bookkeeping calls. Returns True if handled."""
    if target == CALENDAR_SET:
        if args and isinstance(args[0], int):
            g[1247] = args[0]
        return True
    if target == CALENDAR_SAVE:
        g[1248] = g.get(1247, 1)
        return True
    if target == CALENDAR_RESTORE:
        g[1247] = g.get(1248, 1)
        return True
    if target == FLASHBACK_SET:
        if args and isinstance(args[0], int) and 0 <= args[0] <= 2:
            g[1250] = args[0]
        return True
    if target in (CHAPTER_META, LOCATION_TITLE):
        return True
    if target == ENV_UNMUTE:
        g[273] = None
        return True
    return False


def _resolve_halo_params(catalog: SakuraCatalog, args: list[Any]) -> tuple[str, dict[str, Any] | None, str | None]:
    """Return (op, params_or_None, error_reason_or_None) for 0x9CF45."""
    enable = 1 if (not args or args[0] is None) else args[0]
    if enable != 1:
        return "stop", {"op": "stop", "effect": "halo"}, None
    pulse_arg = 1 if (len(args) < 2 or args[1] is None) else args[1]
    variant_arg = args[2] if len(args) > 2 else None
    blend_arg = -1 if (len(args) < 5 or args[4] is None) else args[4]
    var_info = catalog.halo_variants.get(variant_arg)
    if var_info is None:
        return "error", None, f"光晕特效变体 {variant_arg!r} 无法映射到 Studio 图像"
    if blend_arg == 0:
        additive = False
    elif blend_arg == 1:
        additive = True
    else:
        additive = var_info.default_additive
    params = {
        "op": "start",
        "effect": "halo",
        "images": [var_info.image],
        "alpha": var_info.alpha,
        "pulse": bool(pulse_arg == 1),
        "additive": bool(additive),
    }
    return "start", params, None


def _cg_frame(args, previous, *, motion):
    # Backward-compatible wrapper imported by original_beat_cut.py.
    frame, _ = cg_frame(args, previous, motion=motion)
    return frame


def _cg_view(frame, catalog: SakuraCatalog | None = None, *, motion: bool = False):
    spec = (
        catalog.cg_motion_spec
        if (catalog is not None and motion and catalog.cg_motion_spec is not None)
        else (catalog.cg_load_spec if catalog is not None else None)
    )
    if spec is None:
        return cg_view(frame, rs_scale=2000, motion=motion)
    return cg_view(
        frame,
        rs_scale=spec.rs_scale,
        stage_scale=spec.stage_scale,
        xy_mult=spec.xy_mult,
        arg0_mult=getattr(spec, "arg0_mult", 1.0),
        motion=motion,
    )


def _simulate_prefix(
    catalog: SakuraCatalog,
    prefix_rows: list[dict[str, Any]],
) -> _PrefixState:
    """Fast pure-memory state simulation from function start up to selection start."""
    st = _PrefixState()
    g = st.globals_state
    p_start = catalog.particles_start
    p_stop = catalog.particles_stop
    cg_motion_target = (
        catalog.cg_motion_spec.wrapper_target
        if catalog.cg_motion_spec is not None
        else CG_MOTION
    )
    pcom_target = (
        catalog.portrait_commit_spec.wrapper_target
        if catalog.portrait_commit_spec is not None
        else PORTRAIT_BATCH_HIDE
    )
    eye_spec = catalog.eyecatch_spec
    eye_target = eye_spec.target if eye_spec is not None else EYECATCH
    actor_motion_spec = catalog.actor_motion_spec
    actor_motion_target = actor_motion_spec.target if actor_motion_spec is not None else None

    for row in prefix_rows:
        pending_bodies = set()
        for c in row["functions"]["source_ref"]["calls"]:
            for gid, val in c.get("stateWrites") or ():
                g[gid] = val
            t = c["target"]
            args = c["literal_arguments"]
            if t == PRINT_TARGET:
                continue
            if catalog.actor_color_spec and t == catalog.actor_color_spec.target:
                decoded, _ = decode_actor_color(catalog.actor_color_spec, args, guard_state=g,
                                                dynamic_args=c.get("dynamicArguments"))
                if decoded and c.get("colorCommit") and decoded.who in pending_bodies and decoded.who in st.actors:
                    st.actors[decoded.who].tint = decoded.rgb
                continue
            if "overlay" in c:
                params = c["overlay"]["params"]
                for kind, who in c["overlay"].get("children", ()):
                    if kind == "exit":
                        st.actors.pop(who, None)
                        if st.actor_fx and st.actor_fx[0] == who:
                            st.actor_fx = None
                if params["op"] == "start":
                    st.stage_fx[params["effect"]] = params
                else:
                    st.stage_fx.pop(params["effect"], None)
                continue
            apply_eyecatch_state_call(eye_spec, t, args, g)
            if _apply_bookkeeping(t, args, g):
                continue
            fade = c.get("screenFade")
            if fade and not fade[2]:
                st.screen_color = fade[0]
                if not fade[0]:
                    g[310] = 0
                continue
            if t in catalog.flash_hold_wrappers and not args and not c.get("dynamicArguments"):
                color, _, _, flag_gid = catalog.flash_hold_wrappers[t]
                st.screen_color = color
                g[310] = 0
                if flag_gid is not None:
                    g[flag_gid] = True
                continue
            if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE) or t in catalog.stage_fills or fade:
                st.screen_color = (fade[0] if fade else catalog.stage_fills.get(t, "black" if t == STAGE_CLEAR_BLACK else "white"))
                st.particle = None
                st.bg = None
                st.cg = None
                st.cg_view = (0, 0, 2000)
                st.actors.clear()
                st.camera = (0, 0, 0)
                st.stage_fx.clear()
                st.actor_fx = None
                g[310] = 1
            elif t == TRANSITION_TARGET:
                g[310] = 0
            elif t in catalog.bg_wrappers:
                plane = {}
                bg_res, env_num, new_g = eval_bg_wrapper(catalog, t, args, g, plane=plane)
                g.update(new_g)
                if bg_res:
                    st.bg = bg_res
                    st.bg_plane = plane
                    st.cg = None
                    st.cg_view = (0, 0, 2000)
                    st.screen_color = None
                if env_num is not None and not g.get(273):
                    st.env = env_num
            elif t in catalog.cg_wrappers:
                st.cg_view = _cg_frame(args, st.cg_view if st.cg else (0, 0, 2000), motion=False) or (0, 0, 2000)
                st.cg = catalog.cg_wrappers[t]
                st.screen_color = None
                st.actors.clear()
                st.actor_fx = None
                if catalog.cg_reveal_flag is not None and g.get(catalog.cg_reveal_flag[0]) is True:
                    g[catalog.cg_reveal_flag[0]] = None
            elif t == cg_motion_target and st.cg and not c.get("dynamicArguments"):
                st.cg_view = _cg_frame(args, st.cg_view, motion=True) or st.cg_view
            elif t in catalog.bgm_wrappers:
                st.bgm = catalog.bgm_wrappers[t]
            elif t == BGM_STOP:
                st.bgm = None
            elif t == ENV_STOP:
                st.env = None
                g[273] = True
            elif t == eye_target:
                ev = eval_eyecatch(eye_spec, catalog.by_start, args, g)[0] if eye_spec is not None else None
                st.screen_color = "black"
                st.bg = None
                st.bg_plane = {}
                st.cg = None
                st.cg_view = (0, 0, 2000)
                st.actors.clear()
                st.camera = (0, 0, 0)
                st.stage_fx.clear()
                st.actor_fx = None
                st.particle = None
                st.env = None
                st.loop_se.clear()
                if ev is None or ev.stop_bgm:
                    st.bgm = None
                g[310] = 1
            elif t == SE_PLAY and len(args) >= 3 and isinstance(args[0], int):
                se_id, arg1, arg2 = args[0], args[1], args[2]
                vol = args[3] if (len(args) > 3 and isinstance(args[3], int) and 0 <= args[3] <= 100) else 100
                if arg2 == 0:
                    st.loop_se.pop(se_id, None)
                elif arg2 in (None, 1) and arg1 == 1:
                    st.loop_se[se_id] = vol
            elif t == CAM_RESET:
                st.camera = (0, 0, 0)
            elif t in (CAM_CUT, CAM_MOVE) and len(args) >= 3:
                cx = args[0] if isinstance(args[0], int) else st.camera[0]
                cy = args[1] if isinstance(args[1], int) else st.camera[1]
                cz = args[2] if isinstance(args[2], int) else st.camera[2]
                st.camera = (cx, cy, cz)
                g[310] = 0
            elif t in catalog.portrait_wrappers:
                who, pose, outfit, frame = catalog.portrait_wrappers[t]
                if args and args[0] == -10:
                    continue
                prev = st.actors.get(who)
                if all(a is None for a in args):
                    if prev is not None:
                        if (
                            (prev.pose, prev.outfit) != (pose, outfit)
                            and actor_motion_spec is not None
                            and actor_motion_spec.z_writeback_preserves_old
                        ):
                            prev.prim_z = None
                        if (prev.pose, prev.outfit) != (pose, outfit):
                            prev.tint = None
                            pending_bodies.add(who)
                        prev.pose = pose
                        prev.outfit = outfit
                        prev.frame = frame
                else:
                    size_code = args[0] if isinstance(args[0], int) else (prev.size_code if prev else 0)
                    pos = args[1] if isinstance(args[1], int) else (prev.position if prev else 1)
                    z = args[3] if (len(args) > 3 and isinstance(args[3], int)) else (prev.z if prev else 1200)
                    dx = args[4] if (len(args) > 4 and isinstance(args[4], int)) else (prev.dx if prev and args[1] is None else 0)
                    dy = args[5] if (len(args) > 5 and isinstance(args[5], int)) else (prev.dy if prev and args[1] is None else 0)
                    same_body = prev and (prev.pose, prev.outfit, prev.size_code) == (pose, outfit, size_code)
                    if not same_body:
                        pending_bodies.add(who)
                    st.actors[who] = _ActorSlot(
                        who=who, pose=pose, outfit=outfit, frame=frame,
                        size_code=size_code, position=pos, z=z, dx=dx, dy=dy,
                        tint=prev.tint if same_body else None,
                    )
            elif t == PORTRAIT_EXIT and args and isinstance(args[0], int):
                who = args[0]
                st.actors.pop(who, None)
                if st.actor_fx and st.actor_fx[0] == who:
                    st.actor_fx = None
            elif t == pcom_target:
                pending_bodies.clear()
            elif actor_motion_target is not None and t == actor_motion_target and not c.get("dynamicArguments"):
                assert actor_motion_spec is not None
                decoded, _ = decode_actor_motion(actor_motion_spec, args)
                if decoded is not None and decoded.who in st.actors:
                    slot = st.actors[decoded.who]
                    slot.dx += decoded.dx
                    slot.dy += decoded.dy
                    if decoded.target_z is not None:
                        slot.prim_z = decoded.target_z
            elif p_start is not None and t == p_start and args and isinstance(args[0], int):
                if args[0] in catalog.particle_presets:
                    st.particle = args[0]
            elif p_stop is not None and t == p_stop:
                st.particle = None
            elif t == HALO_WRAPPER:
                op, params, _ = _resolve_halo_params(catalog, args)
                if op == "start" and params is not None:
                    st.stage_fx["halo"] = params
                elif op == "stop":
                    st.stage_fx.pop("halo", None)
            elif t == SCREEN_LIGHT and args:
                enable = args[0]
                flag = args[1] if len(args) > 1 else None
                if enable == 1 and flag != -2:
                    st.stage_fx["screenLight"] = {
                        "op": "start",
                        "effect": "screenLight",
                        "images": ["EF_e17_1"],
                        "alpha": 220,
                        "pulse": False,
                        "additive": False,
                    }
                elif enable != 1 and flag != -1:
                    st.stage_fx.pop("screenLight", None)
            elif t == ACTOR_FX_WRAPPER and len(args) >= 3:
                who, preset, loop_flag = args[0], args[1], args[2]
                if (isinstance(who, int) and isinstance(preset, int) and preset in _SUPPORTED_ACTOR_FX
                        and not (preset in (22, 23) and args[3:4] == [1])):
                    st.actor_fx = (who, preset, loop_flag == -1)
            elif t == ACTOR_FX_STOP:
                st.actor_fx = None
    return st


class _SakuraFullBuilder(_OriginalTimelineBuilder):
    """On-demand converter for any contiguous single-function span of Sakura.hcb."""

    def __init__(
        self,
        root: Path,
        source_display: str,
        first: int,
        last: int,
        rows: list[dict[str, Any]],
        catalog: SakuraCatalog,
        patch_table: dict[int, bytes | None] | None,
    ):
        super().__init__(root, source_display, first, last, "sakura", rows)
        self.catalog = catalog
        self.patch_table = patch_table
        self._used_actor_keys: set[str] = set()
        self._cg_cache: dict[str, str | None] = {}
        self.unmapped_report: list[dict[str, Any]] = []

    def _actor_display_name(self, who: int) -> str:
        info = self.catalog.speaker_by_actor.get(who)
        if info is not None:
            return speaker_display_name(info, [None, None, None], self.patch_table)
        base = self.catalog.portrait_rules.base_by_actor.get(who)
        if base and base.startswith("CHR_"):
            return base[4:]
        return f"角色 {who}"

    def _image_safe(self, name: str) -> bool:
        try:
            self._image(name)
            return True
        except (OriginalSceneImportError, KeyError, ValueError, OSError):
            return False

    def _register_cg_safe(self, resource: str) -> str | None:
        if resource in self._cg_cache:
            return self._cg_cache[resource]
        for archive in CG_ARCHIVES:
            if not (self.root / archive).is_file():
                continue
            try:
                g = self.runtime.graphics.graphic("sakura", "cg", archive, resource)
            except (GuiRuntimeError, ValueError, OSError):
                continue
            gd = _graphic_def(g)
            same = ("source", "category", "archive", "resource", "frame", "sha256")
            found = next(
                (k for k, ex in self.external_graphics.items() if all(ex.get(f) == gd[f] for f in same)),
                None,
            )
            if found is not None:
                self._cg_cache[resource] = found
                return found
            safe_res = _ID_SAFE_RE.sub("_", resource).strip("_")[:48] or "cg"
            key = f"orig-cg-{safe_res}"
            suffix = 1
            while key in self.external_graphics:
                suffix += 1
                key = f"orig-cg-{safe_res[:40]}-{suffix}"
            self.external_graphics[key] = gd
            self._cg_cache[resource] = key
            return key
        self._cg_cache[resource] = None
        return None

    def _body_safe(
        self, who: int, pose: int, outfit: int, frame: int, size_code: int = 0
    ) -> tuple[str, str, dict[str, Any]] | None:
        name = self.catalog.portrait_rules.resolve_name(who, pose, outfit, size_code)
        if not name:
            return None
        reg = self._register_portrait(who, name)
        if not reg:
            return None
        expr_count = reg[2]["image"]["expression_count"]
        if not (0 <= frame < expr_count):
            return None
        self._cast_by_id[reg[0]]["name"] = self._actor_display_name(who)
        return reg

    def _ensure_speaker_cast(self, who: int) -> str | None:
        cid = f"native-actor-{who}"
        existing = self._cast_by_id.get(cid)
        if existing is not None and existing.get("bodies"):
            existing["name"] = self._actor_display_name(who)
            return cid
        default_id = self.catalog.portrait_rules.default_identity.get(who)
        if default_id is None:
            return None
        pose, outfit, frame = default_id
        for sz in (0, 1, -1, 2):
            reg = self._body_safe(who, pose, outfit, frame, sz)
            if reg is not None:
                return reg[0]
        return None

    def _placement(
        self, image: dict[str, Any], who: int, pose: int, size_code: int, position: int, z: int, dx: int, dy: int
    ) -> dict[str, int] | None:
        if z <= 400 or position not in (0, 1, 2):
            return None
        pivot_x, pivot_y = self.catalog.portrait_rules.resolve_pivot(size_code, who, pose)
        x = (335, 0, -335)[position] + dx
        scale = 600.0 / (z - 400)
        return {
            "x": round(640 + (x + image["offset_x"] + image["width"] / 2 - pivot_x) * scale),
            "bottomY": round(360 + (dy + image["offset_y"] + image["height"] - pivot_y) * scale),
            "height": max(1, round(image["height"] * scale)),
            "depth": 1000,
        }

    def _spawn_actor(
        self, slot: _ActorSlot, *, role: int, initial: bool = False
    ) -> tuple[str, str, dict[str, int]] | None:
        reg = self._body_safe(slot.who, slot.pose, slot.outfit, slot.frame, slot.size_code)
        if reg is None:
            return None
        char_id, body_id, meta = reg
        place_z = slot.z
        if slot.prim_z is not None and self.catalog.actor_motion_spec is not None:
            eff_z = self.catalog.actor_motion_spec.z_arg_for_prim_z(slot.size_code, slot.prim_z)
            if eff_z is not None and eff_z > 400:
                place_z = eff_z
        placement = self._placement(
            meta["image"], slot.who, slot.pose, slot.size_code, slot.position, place_z, slot.dx, slot.dy
        )
        if placement is None:
            return None
        if slot.who in self.scene_actors:
            outgoing = self.scene_actors.pop(slot.who)
            self.scene_actors[outgoing["key"]] = outgoing
        a = self._ensure_scene_actor(
            slot.who,
            char_id=char_id,
            body_id=body_id,
            expr=slot.frame,
            placement=placement,
            at_start=initial,
        )
        base_key = f"a{role}"
        key = base_key
        if key in self._used_actor_keys:
            idx = 2
            while f"{base_key}-{idx}" in self._used_actor_keys:
                idx += 1
            key = f"{base_key}-{idx}"
        a["key"] = key
        self._used_actor_keys.add(key)
        a["originalDepth"] = place_z - 400
        return key, body_id, placement

    @staticmethod
    def _camera(x: int, y: int, z: int) -> dict[str, float] | None:
        denom = 2000 - z
        if denom <= 0:
            return None
        return {"cx": 640 + x / 2, "cy": 360 + y / 2, "zoom": 200000 / denom}

    def _actor_effect(self, preset: int, loop: bool, slot: _ActorSlot) -> dict[str, Any] | None:
        size = slot.size_code
        if preset in (22, 23):
            # Both branches load the same four layers. F uses a fixed screen anchor.
            variant = {1: "N", -1: "U"}.get(size, "L")
            images = self.catalog.actor_fx_images.get((22, variant))
            if not images or len(images) != 4 or not all(self._image_safe(n) for n in images):
                return None
            px, py = self.catalog.portrait_rules.resolve_pivot(size, slot.who, slot.pose)
            return dict(op="start", preset=preset, loop=loop, images=list(images),
                        offsetX=px - 1100, offsetY=py - 750)
        for variant in (_SIZE_FX_CODE.get(size, "L"), "L", "N", "U", "F"):
            images = self.catalog.actor_fx_images.get((preset, variant))
            if images and len(images) == (2 if preset == 6 else 1) and all(self._image_safe(n) for n in images):
                return dict(op="start", preset=preset, loop=loop, images=list(images))
        return None

    def make(self, label: str, chinese: bool, *, entry=None, targets=None) -> dict[str, Any]:
        # Timeline keys follow the role. Resource resolution follows its current performer.
        entry, targets = entry or {}, targets or {}
        selected_rows = [r for r in self.rows if self.first <= r["number"] <= self.last]
        if not selected_rows:
            raise ValueError("所选范围内没有台词。")
        prefix_rows = [
            r for r in self.rows if r["section"] == label and r["number"] < self.first
        ]
        state = _simulate_prefix(self.catalog, prefix_rows)
        g = state.globals_state

        setup: dict[str, Any] = {}
        inherited_audio: list[tuple[str, int, int, bool]] = []  # (kind, num, vol, loop)
        inherited_particle: int | None = None

        if state.screen_color in self.catalog.stage_fills.values():
            setup["originalFill"] = state.screen_color
        elif state.screen_color == "white":
            setup["originalWhite"] = True
        elif state.screen_color == "black" and (state.bg or state.cg):
            setup["originalCover"] = "black"
        if state.cg:
            cg_key = self._register_cg_safe(state.cg)
            if cg_key is not None:
                setup["cg"] = cg_key
                setup["originalCgView"] = _cg_view(state.cg_view, self.catalog, motion=False)
        elif state.bg:
            bg_uid = self._register_background(state.bg, "graph_bg.bin")
            if bg_uid is not None:
                self.setup_bg = bg_uid
                if state.bg_plane:
                    setup['originalBgPlane'] = state.bg_plane

        if state.camera != (0, 0, 0):
            cam = self._camera(*state.camera)
            if cam is not None:
                setup["originalCamera"] = cam

        # Materialize starting actors
        actor_motion_spec = self.catalog.actor_motion_spec
        actor_motion_target = actor_motion_spec.target if actor_motion_spec is not None else None

        def _make_actor_info(key: str, body_id: str, pl: dict[str, int], slot: _ActorSlot) -> dict[str, Any]:
            spec_pz = actor_motion_spec.prim_z_for(slot.size_code, slot.z) if actor_motion_spec is not None else None
            base_pz = slot.prim_z if slot.prim_z is not None else (spec_pz if spec_pz is not None else max(1, slot.z - 400))
            return {
                "key": key,
                "body": body_id,
                "slot": copy.copy(slot),
                "anchor": (float(pl["x"]), float(pl["bottomY"])),
                "base_prim_z": base_pz,
                "prim_z": base_pz,
            }

        active_actors: dict[int, dict[str, Any]] = {}
        for who in sorted(state.actors):
            slot = state.actors[who]
            if who in entry:
                slot.who, slot.pose, slot.outfit, slot.frame = entry[who]
            spawned = self._spawn_actor(slot, role=who, initial=True)
            if spawned is not None:
                active_actors[who] = _make_actor_info(*spawned, slot)
                if slot.tint:
                    setup.setdefault("originalTints", {})[spawned[0]] = list(slot.tint)

        # Materialize starting stageFx
        init_stage_fx: dict[str, Any] = {}
        opening_warnings = []
        for eff_name, params in state.stage_fx.items():
            imgs = params.get("images") or []
            if imgs and all(self._image_safe(n) for n in imgs):
                init_stage_fx[eff_name] = copy.deepcopy(params)
            elif imgs:
                opening_warnings.append("开场特效贴图读取失败：" + "、".join(imgs))
        if init_stage_fx:
            setup["stageFx"] = init_stage_fx

        # Materialize starting actorFx
        active_actor_fx: tuple[int, str, int] | None = None
        if state.actor_fx is not None:
            fx_who, fx_preset, fx_loop = state.actor_fx
            if fx_who in active_actors:
                effect = self._actor_effect(fx_preset, fx_loop, active_actors[fx_who]["slot"])
                if effect:
                    target_key = active_actors[fx_who]["key"]
                    setup["actorFx"] = {"target": target_key, "p": effect}
                    active_actor_fx = (fx_who, target_key, fx_preset)

        if state.bgm is not None:
            inherited_audio.append(("bgm", state.bgm, 100, True))
        if state.env is not None:
            inherited_audio.append(("env", state.env, 100, True))
        for se_id, vol in sorted(state.loop_se.items()):
            inherited_audio.append(("se", se_id, vol, True))
        if state.particle is not None and state.particle in self.catalog.particle_presets:
            inherited_particle = state.particle

        cur_cam = state.camera
        cur_env = state.env
        cur_cg = state.cg
        cur_view = state.cg_view
        cur_screen_hidden = state.screen_color if state.screen_color in ("black", "white") else None
        pending_clear: str | None = None  # clear happened before next transition
        had_visual_since_clear = False
        pending_clear_stage = False
        active_stage_fx: set[str] = set(init_stage_fx)
        active_particle = inherited_particle is not None

        p_start = self.catalog.particles_start
        p_stop = self.catalog.particles_stop
        cg_motion_spec = self.catalog.cg_motion_spec
        cg_motion_target = cg_motion_spec.wrapper_target if cg_motion_spec is not None else CG_MOTION
        pcom_spec = self.catalog.portrait_commit_spec
        pcom_target = pcom_spec.wrapper_target if pcom_spec is not None else PORTRAIT_BATCH_HIDE
        default_commit_dur = pcom_spec.default_dur_ms if pcom_spec is not None else 325
        eye_spec = self.catalog.eyecatch_spec
        eye_target = eye_spec.target if eye_spec is not None else EYECATCH
        wait_sync_spec = self.catalog.wait_sync_spec
        post_commit_barrier_targets = {
            STAGE_CLEAR_BLACK,
            STAGE_CLEAR_WHITE,
            STAGE_CLEAR_ALT1,
            STAGE_CLEAR_ALT2,
            TRANSITION_TARGET,
            PORTRAIT_EXIT,
            MOTION_WRAPPER,
            ACTOR_FX_WRAPPER,
            ACTOR_FX_STOP,
            CAM_CUT,
            CAM_MOVE,
            CAM_RESET,
            cg_motion_target,
            eye_target,
            pcom_target,
        }
        post_commit_barrier_targets.update(self.catalog.stage_fills)
        post_commit_barrier_targets.update(self.catalog.flash_hold_wrappers)
        if wait_sync_spec is not None:
            post_commit_barrier_targets |= wait_sync_spec.all_targets
        if actor_motion_target is not None:
            post_commit_barrier_targets.add(actor_motion_target)

        for row in selected_rows:
            n = row["number"]
            calls = row["functions"]["source_ref"]["calls"]
            actions: list[dict[str, Any]] = []
            serial = 0
            prelude = 0

            def add(target: str, kind: str, params: dict[str, Any], dur: int = 0, **extra: Any) -> dict[str, Any]:
                nonlocal serial
                serial += 1
                act = {
                    "id": f"act-{n}-{serial}",
                    "target": target,
                    "type": kind,
                    "p": params,
                    "dur": dur,
                    "curve": 2 if kind == "particle" else 3,
                    **extra,
                }
                actions.append(act)
                return act

            def play_audio(
                kind: str,
                num: int | None,
                dur: int = 0,
                stop: bool = False,
                volume: int = 100,
                loop: bool | None = None,
                fade_arg: int | None = None,
            ) -> bool:
                archive = "se_env.bin" if kind == "env" else f"{kind}.bin"
                typ = "bgm" if kind == "bgm" else "se"
                binding = {"originalAudioFade": [c["offset"], fade_arg]} if fade_arg is not None else {}
                if stop:
                    stop_fields: dict[str, Any] = {}
                    if kind == "env":
                        stop_fields["stopArchive"] = "se_env.bin"
                    elif num:
                        stop_fields["stopArchive"] = archive
                        stop_fields["stopResource"] = f"{num:03}"
                    add("audio", typ, {"op": "stop", "asset": None, "volume": 0, "loop": False}, dur, **stop_fields, **binding)
                    return True
                if num is None:
                    return False
                cands = [f"{num:04}", f"{num:03}"] if num >= 1000 else [f"{num:03}", f"{num:02}"]
                aid = self._lookup_audio(typ, (archive,), cands)
                if not aid:
                    return False
                is_loop = (kind != "se") if loop is None else bool(loop)
                add("audio", typ, {"op": "play", "asset": aid, "volume": volume, "loop": is_loop}, dur, **binding)
                return True

            def emit_particle(start: bool, preset_id: int | None = None) -> bool:
                if start:
                    assets = self.catalog.particle_presets.get(preset_id) if preset_id is not None else None
                    if not assets:
                        return False
                    for res in assets:
                        if not self._image_safe(res):
                            return False
                add(
                    "stage",
                    "particle",
                    {
                        "op": "start" if start else "stop",
                        "preset": preset_id if start else None,
                        "targetId": "original:Sakura.hcb",
                    },
                )
                return True

            if n == self.first:
                for kind, num, vol, is_loop in inherited_audio:
                    play_audio(kind, num, 0, False, vol, is_loop)
                if inherited_particle is not None:
                    emit_particle(True, inherited_particle)

            part: list[dict[str, Any]] = []
            unmapped: list[int] = []
            unmapped_details: list[dict[str, Any]] = []
            speaker = "narration"
            speaker_orig_name: str | None = None
            voice: dict[str, Any] | None = None

            def mark_unmapped(call: dict[str, Any], reason: str) -> None:
                off = call["offset"]
                if off not in unmapped:
                    unmapped.append(off)
                unmapped_details.append({
                    "line": n,
                    "offset": off,
                    "address": f"0x{off:X}",
                    "target": call["target"],
                    "targetAddress": f"0x{call['target']:X}",
                    "arguments": call["literal_arguments"],
                    "reason": reason,
                })

            pending_portraits: list[tuple[dict[str, Any], int | None, str]] = []
            pending_cam_motion_ids: set[str] = set()
            for call_idx, c in enumerate(calls):
                for gid, val in c.get("stateWrites") or ():
                    g[gid] = val
                t = c["target"]
                args = c["literal_arguments"]
                # Keep the editable timeline independent of the shared HCB row index.
                part.append(copy.deepcopy(c))

                if t == PRINT_TARGET:
                    break

                apply_eyecatch_state_call(eye_spec, t, args, g)
                if _apply_bookkeeping(t, args, g):
                    continue

                if t in (STAGE_CLEAR_BLACK, STAGE_CLEAR_WHITE) or t in self.catalog.stage_fills:
                    fill = self.catalog.stage_fills.get(t)
                    color = fill or ("black" if t == STAGE_CLEAR_BLACK else "white")
                    for who in list(active_actors):
                        add(active_actors[who]["key"], "exit", {"preset": "fade"}, 0 if fill else 1550)
                    active_actors.clear()
                    pending_portraits.clear()
                    pending_cam_motion_ids.clear()
                    active_actor_fx = None
                    for key in sorted(active_stage_fx):
                        add("stage", "stageFx", {"op": "stop", "effect": key})
                    active_stage_fx.clear()
                    active_particle = False
                    if cur_cg is not None:
                        pending_clear_stage = True
                        cur_cg = None
                        cur_view = (0, 0, 2000)
                    if fill:
                        pending_clear_stage = True
                    pending_clear = color
                    had_visual_since_clear = False
                    cur_cam = (0, 0, 0)
                    g[310] = 1
                    continue

                fade = c.get("screenFade")
                if t == TRANSITION_TARGET or fade:
                    mode = 0 if fade or not args or args[0] is None else args[0]
                    dur_arg = fade[1] if fade else args[1] if len(args) > 1 else None
                    extra_non_nil = not fade and any(a is not None for a in args[2:])
                    dur = 400 if dur_arg is None else (dur_arg if isinstance(dur_arg, int) and dur_arg >= 0 else None)
                    if extra_non_nil or dur is None:
                        mark_unmapped(c, "转场参数（0x55D3D）包含未支持的附加项或时长")
                        continue
                    beat_extra: dict[str, Any] = {}
                    if pending_clear in self.catalog.stage_fills.values():
                        if not had_visual_since_clear:
                            beat_extra["originalFill"] = pending_clear
                        pending_clear = cur_screen_hidden = None
                    if fade:
                        color, _, clear = fade
                        beat_extra.update(originalFade=c["offset"], originalClearAfter=clear)
                        if color:
                            method = color + "_out"
                            cur_screen_hidden = color
                        elif pending_clear and not had_visual_since_clear:
                            method = pending_clear + "_out"
                            cur_screen_hidden = pending_clear
                        else:
                            method = "reveal" if cur_screen_hidden else "dissolve"
                            cur_screen_hidden = None
                        if clear:
                            active_actors.clear()
                            active_actor_fx = None
                            for key in sorted(active_stage_fx):
                                add("stage", "stageFx", {"op": "stop", "effect": key})
                            active_stage_fx.clear()
                            active_particle = False
                            cur_cg = None
                            cur_view = (0, 0, 2000)
                            cur_cam = (0, 0, 0)
                    elif mode == 0:
                        if pending_clear == "white" and not had_visual_since_clear:
                            method = "white_out"
                            cur_screen_hidden = "white"
                        elif pending_clear == "black" and not had_visual_since_clear:
                            method = "black_out"
                            cur_screen_hidden = "black"
                        elif cur_screen_hidden is not None and had_visual_since_clear:
                            method = "reveal"
                            cur_screen_hidden = None
                        else:
                            method = "dissolve"
                    elif isinstance(mode, int) and mode in self.catalog.masks:
                        if _TX_MASK_MIN <= dur <= _TX_MASK_MAX:
                            method = "mask"
                            beat_extra["mask"] = self.catalog.masks[mode]
                            if not self._image_safe(beat_extra["mask"]):
                                mark_unmapped(c, f"原作遮罩 {beat_extra['mask']} 读取失败")
                            cur_screen_hidden = None
                        else:
                            mark_unmapped(
                                c,
                                f"原作遮罩转场 {self.catalog.masks[mode]} 时长 {dur}ms 超出 Studio 支持范围 ({_TX_MASK_MIN}~{_TX_MASK_MAX}ms)",
                            )
                            continue
                    else:
                        mark_unmapped(c, f"未识别的转场模式 {mode!r}（0x55D3D）")
                        continue

                    prelude += 1
                    bid = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    beat: dict[str, Any] = {
                        "id": bid,
                        "originalLine": n,
                        "originalPrelude": True,
                        "kind": "transition",
                        "method": method,
                        "dur": dur,
                        "actions": actions,
                        "originalCalls": part,
                        "originalUnmapped": unmapped,
                        **beat_extra,
                    }
                    if pending_clear_stage:
                        beat["stageSetup"] = ["clearStage"]
                        pending_clear_stage = False
                    for item in unmapped_details:
                        item["beatId"] = bid
                        self.unmapped_report.append(item)
                    self.beats.append(beat)
                    actions, part, unmapped, unmapped_details = [], [], [], []
                    pending_portraits.clear()
                    pending_clear = None
                    had_visual_since_clear = False
                    g[310] = 1 if fade and fade[2] else 0
                    continue

                if t in self.catalog.flash_hold_wrappers and not args and not c.get("dynamicArguments"):
                    color, cover_ms, wait_ms, flag_gid = self.catalog.flash_hold_wrappers[t]
                    prelude += 1
                    bid = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    beat = {
                        "id": bid,
                        "originalLine": n,
                        "originalPrelude": True,
                        "kind": "transition",
                        "method": f"{color}_out",
                        "dur": cover_ms,
                        "actions": actions,
                        "originalCalls": part,
                        "originalUnmapped": unmapped,
                    }
                    if pending_clear_stage:
                        beat["stageSetup"] = ["clearStage"]
                        pending_clear_stage = False
                    for item in unmapped_details:
                        item["beatId"] = bid
                        self.unmapped_report.append(item)
                    self.beats.append(beat)
                    actions, part, unmapped, unmapped_details = [], [], [], []
                    pending_portraits.clear()
                    pending_cam_motion_ids.clear()
                    pending_clear = None
                    cur_screen_hidden = color
                    had_visual_since_clear = False
                    g[310] = 0
                    if flag_gid is not None:
                        g[flag_gid] = True
                    if wait_ms is not None:
                        prelude += 1
                        bid_wait = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                        self.beats.append({
                            "id": bid_wait,
                            "originalLine": n,
                            "originalPrelude": True,
                            "kind": "wait",
                            "dur": wait_ms,
                            "actions": [],
                            "originalCalls": [],
                            "originalUnmapped": [],
                        })
                    continue

                if t in self.catalog.bg_wrappers:
                    plane = {}
                    bg_res, env_num, new_g = eval_bg_wrapper(self.catalog, t, args, g, plane=plane)
                    g.update(new_g)
                    if not bg_res:
                        mark_unmapped(c, f"背景包装 0x{t:X} 无法解析背景资源名")
                        continue
                    uid = self._register_background(bg_res, "graph_bg.bin")
                    if not uid:
                        mark_unmapped(c, f"背景资源 {bg_res} 不在 graph_bg.bin 中或元数据无效")
                        continue
                    if cur_cg is not None:
                        pending_clear_stage = True
                        cur_cg = None
                        cur_view = (0, 0, 2000)
                    params = {"bg": uid}
                    if plane:
                        params["originalBgPlane"] = plane
                    add("stage", "bg", params)
                    had_visual_since_clear = True
                    if env_num is not None and not g.get(273) and env_num != cur_env:
                        if play_audio("env", env_num):
                            cur_env = env_num
                    continue

                if t in self.catalog.cg_wrappers:
                    cg_res = self.catalog.cg_wrappers[t]
                    reveal_flag = self.catalog.cg_reveal_flag
                    armed_reveal: int | None = None
                    if reveal_flag is not None and g.get(reveal_flag[0]) is True:
                        g[reveal_flag[0]] = None
                        armed_reveal = reveal_flag[1]
                    cg_key = self._register_cg_safe(cg_res)
                    if not cg_key:
                        cur_cg = None
                        cur_view = (0, 0, 2000)
                        active_actors.clear()
                        pending_portraits.clear()
                        active_actor_fx = None
                        mark_unmapped(c, f"CG 资源 {cg_res} 不在原作图库中")
                        continue
                    previous = cur_view if cur_cg else (0, 0, 2000)
                    frame, frame_err = cg_frame(args, previous, motion=False)
                    duration = args[5] if len(args) == 6 and type(args[5]) == int else 0
                    cg_params = {"cg": cg_key}
                    reveal_dur = armed_reveal if armed_reveal is not None else duration
                    # A CG with its own commit duration (or armed reveal flag) reveals the image under a flash.
                    if cur_screen_hidden and 100 <= reveal_dur <= 3000 and not c.get("dynamicArguments"):
                        cg_params["transition"] = {"type": "reveal", "duration_ms": reveal_dur}
                        cur_screen_hidden = None
                        duration = reveal_dur
                    add("stage", "cg", cg_params, max(0, duration))
                    cur_cg = cg_res
                    had_visual_since_clear = True
                    active_actors.clear()
                    pending_portraits.clear()
                    active_actor_fx = None
                    cur_view = frame or previous
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"CG {cg_res} 含运行时动态参数，构图暂未转换")
                    elif frame is None or duration < 0:
                        mark_unmapped(c, frame_err or f"CG {cg_res} 的构图参数暂未支持")
                    elif frame != previous or any(v is not None for v in args[1:4]):
                        add("cgview", "cgxf", _cg_view(frame, self.catalog, motion=False), originalCgFrame=c["offset"])
                    continue

                if t == cg_motion_target:
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"CG 局部运动（0x{t:X}）含运行时动态参数，暂未转换")
                        continue
                    if not cur_cg:
                        mark_unmapped(c, f"CG 局部运动（0x{t:X}）触发时当前没有已加载的 CG")
                        continue
                    frame, frame_err = cg_frame(args, cur_view, motion=True)
                    if frame is None:
                        mark_unmapped(c, frame_err or f"CG 局部运动（0x{t:X}）含未支持的旋转或控制参数")
                    else:
                        cur_view = frame
                        if cg_motion_spec is not None:
                            move_dur, move_curve = cg_motion_timing(cg_motion_spec, args)
                        else:
                            move_dur, move_curve = args[4] or 900, args[5] or 4
                        move = add(
                            "cgview",
                            "cgxf",
                            _cg_view(frame, self.catalog, motion=True),
                            move_dur,
                            originalCgFrame=c["offset"],
                        )
                        move["curve"] = move_curve
                    continue

                if t in self.catalog.bgm_wrappers:
                    track = self.catalog.bgm_wrappers[t]
                    if not play_audio("bgm", track):
                        mark_unmapped(c, f"找不到 bgm.bin 内的配乐 {track:03}")
                    continue

                if t == BGM_STOP:
                    raw_ms = args[0] if args else None
                    if raw_ms is None:
                        dur = 4500
                    elif isinstance(raw_ms, int) and raw_ms >= 0:
                        dur = raw_ms + 2000
                    else:
                        mark_unmapped(c, f"音乐停止（0x5525F）时长参数 {raw_ms!r} 无效")
                        continue
                    if dur > _AU_DUR_MAX:
                        mark_unmapped(c, f"音乐停止淡出时长 {dur}ms 超出 Studio 上限 ({_AU_DUR_MAX}ms)")
                        continue
                    play_audio("bgm", None, dur, stop=True, fade_arg=0)
                    continue

                if t == ENV_STOP:
                    raw_ms = args[0] if args else None
                    dur = 2000 if raw_ms is None else raw_ms
                    if not isinstance(dur, int) or not (0 <= dur <= _AU_DUR_MAX):
                        mark_unmapped(c, f"环境音停止（0x550BF）时长参数 {raw_ms!r} 超出范围")
                        continue
                    g[273] = True
                    cur_env = None
                    play_audio("env", None, dur, stop=True, fade_arg=0)
                    continue

                if t == eye_target:
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"过场动画/Eyecatch（0x{t:X}）含运行时动态参数，暂未转换")
                        continue
                    if eye_spec is None:
                        mark_unmapped(c, f"过场动画/Eyecatch（0x{t:X}）缺少字节码规格")
                        continue
                    ev, ev_err = eval_eyecatch(eye_spec, self.catalog.by_start, args, g)
                    if ev is None:
                        mark_unmapped(c, ev_err or f"过场动画/Eyecatch（0x{t:X}）无法解析画面")
                        continue
                    effect = card_effect(self, [ev.bg_image, *ev.overlay_images],
                                         dict(eye_spec.timing, inMs=ev.fade_in_ms, outMs=ev.fade_out_ms))
                    if not effect:
                        mark_unmapped(c, f"幕间动画 {ev.bg_image} 的分层图像或运动尚未解析")
                        continue
                    for who in list(active_actors):
                        add(active_actors[who]["key"], "exit", {"preset": "cut"}, 0)
                    active_actors.clear()
                    pending_portraits.clear()
                    if active_actor_fx is not None:
                        add(active_actor_fx[1], "actorFx", {"op": "stop"}, 0)
                        active_actor_fx = None
                    for fx_key in sorted(active_stage_fx):
                        add("stage", "stageFx", {"op": "stop", "effect": fx_key}, 0)
                    active_stage_fx.clear()
                    if active_particle:
                        emit_particle(False)
                        active_particle = False
                    if cur_cam != (0, 0, 0):
                        cam = self._camera(0, 0, 0)
                        if cam is not None:
                            add("camera", "camera", cam, 0)
                        cur_cam = (0, 0, 0)
                    duration = effect["inMs"] + effect["titleMs"] + effect["outMs"]
                    add("stage", "stageFx", effect, duration)
                    if ev.stop_bgm:
                        play_audio("bgm", None, ev.bgm_stop_ms, stop=True)
                    play_audio("se", None, ev.se_stop_ms, stop=True)
                    play_audio("env", None, ev.env_stop_ms, stop=True)
                    prelude += 1
                    bid = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    for item in unmapped_details:
                        item["beatId"] = bid
                        self.unmapped_report.append(item)
                    self.beats.append(dict(id=bid, originalLine=n, originalPrelude=True,
                                           kind="wait", stageSetup=["clearStage"], actions=actions,
                                           originalCalls=part, originalUnmapped=unmapped))
                    actions, part, unmapped, unmapped_details = [], [], [], []
                    pending_clear_stage = False
                    cur_cg = None
                    cur_view = (0, 0, 2000)
                    cur_screen_hidden = "black"
                    cur_env = None
                    pending_clear = None
                    had_visual_since_clear = False
                    g[310] = 1
                    continue

                if t == SE_PLAY and len(args) == 5 and isinstance(args[0], int):
                    se_id, arg1, arg2, arg3, arg4 = args
                    if arg2 == 0:
                        dur = arg1 if isinstance(arg1, int) else 0
                        if not (0 <= dur <= _AU_DUR_MAX):
                            mark_unmapped(c, f"音效 {se_id:03} 停止时长 {dur}ms 超出范围")
                            continue
                        play_audio("se", se_id, dur, stop=True, fade_arg=1)
                    elif arg2 in (None, 1):
                        vol = 100 if arg3 is None else arg3
                        dur = 0 if arg4 is None else arg4
                        if not isinstance(vol, int) or not (0 <= vol <= 100):
                            mark_unmapped(c, f"音效 {se_id:03} 音量 {vol!r} 超出范围")
                            continue
                        if not isinstance(dur, int) or not (0 <= dur <= _AU_DUR_MAX):
                            mark_unmapped(c, f"音效 {se_id:03} 淡入时长 {dur!r}ms 超出范围")
                            continue
                        if not play_audio("se", se_id, dur, False, vol, loop=(arg1 == 1), fade_arg=4):
                            mark_unmapped(c, f"找不到 se.bin 内的音效 {se_id:03}")
                    else:
                        mark_unmapped(c, f"音效调用（0x547D2）模式 {arg2!r} 未识别")
                    continue

                if t == SE_SYS_PLAY and len(args) >= 1 and isinstance(args[0], int):
                    se_num = 9000 + args[0]
                    if not play_audio("se", se_num, 0, False, 100, loop=False):
                        mark_unmapped(c, f"找不到 se.bin 内的系统音效 {se_num:04}")
                    continue

                if t == CAM_RESET and not args:
                    cur_cam = (0, 0, 0)
                    pending_cam_motion_ids.clear()
                    cam = self._camera(0, 0, 0)
                    if cam is not None:
                        add("camera", "camera", cam)
                    continue

                if t == CAM_CUT and len(args) >= 3:
                    cx = args[0] if isinstance(args[0], int) else cur_cam[0]
                    cy = args[1] if isinstance(args[1], int) else cur_cam[1]
                    cz = args[2] if isinstance(args[2], int) else cur_cam[2]
                    cam = self._camera(cx, cy, cz)
                    if cam is None:
                        mark_unmapped(c, f"镜头坐标 ({cx}, {cy}, {cz}) 超出投影范围")
                        continue
                    cur_cam = (cx, cy, cz)
                    pending_cam_motion_ids.clear()
                    g[310] = 0
                    add("camera", "camera", cam, 0)
                    continue

                if t == CAM_MOVE and len(args) >= 4:
                    extra_cam = any(a is not None for a in args[4:])
                    cx = args[0] if isinstance(args[0], int) else cur_cam[0]
                    cy = args[1] if isinstance(args[1], int) else cur_cam[1]
                    cz = args[2] if isinstance(args[2], int) else cur_cam[2]
                    dur_arg = args[3]
                    cam = self._camera(cx, cy, cz)
                    if cam is None:
                        mark_unmapped(c, f"镜头移动目标 ({cx}, {cy}, {cz}) 超出投影范围")
                        continue
                    if g.get(310) == 1:
                        ms = 0
                    elif dur_arg is None:
                        ms = CAM_DEFAULT_MS
                    elif isinstance(dur_arg, int) and dur_arg >= 0:
                        ms = 1 if dur_arg <= 24 else dur_arg - 25
                    else:
                        mark_unmapped(c, f"镜头移动时长 {dur_arg!r} 无效")
                        continue
                    cur_cam = (cx, cy, cz)
                    g[310] = 0
                    cam_act = add("camera", "camera", cam, ms)
                    pending_cam_motion_ids.add(cam_act["id"])
                    if extra_cam:
                        mark_unmapped(c, f"镜头移动（0x526A3）含附加控制参数 {args[4:]!r}")
                    continue

                if wait_sync_spec is not None and t in wait_sync_spec.timed_waits:
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"原作定时等待（0x{t:X}）含运行时动态参数，暂未转换")
                        continue
                    wspec = wait_sync_spec.timed_waits[t]
                    dur_ms, wait_err = resolve_timed_wait(wspec, args)
                    if dur_ms is None:
                        mark_unmapped(c, wait_err or f"原作定时等待（0x{t:X}）参数不支持")
                        continue
                    prelude += 1
                    bid_wait = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    for item in unmapped_details:
                        item["beatId"] = bid_wait
                        self.unmapped_report.append(item)
                    wait_beat: dict[str, Any] = {
                        "id": bid_wait,
                        "originalLine": n,
                        "originalPrelude": True,
                        "kind": "wait",
                        "dur": dur_ms,
                        "originalWait": c["offset"],
                        "actions": actions,
                        "originalCalls": part,
                        "originalUnmapped": unmapped,
                    }
                    if wspec.dur_arg_idx != 0:
                        wait_beat["originalWaitArg"] = wspec.dur_arg_idx
                    self.beats.append(wait_beat)
                    actions, part, unmapped, unmapped_details = [], [], [], []
                    pending_portraits.clear()
                    pending_cam_motion_ids.clear()
                    continue

                if wait_sync_spec is not None and t in wait_sync_spec.camera_waits:
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"原作镜头等待（0x{t:X}）含运行时动态参数，暂未转换")
                        continue
                    ok_cam, cam_wait_err = resolve_camera_wait(wait_sync_spec.camera_waits[t], args)
                    if not ok_cam:
                        mark_unmapped(c, cam_wait_err or f"原作镜头等待（0x{t:X}）参数不支持")
                        continue
                    if not any(a["id"] in pending_cam_motion_ids for a in actions):
                        mark_unmapped(c, f"原作镜头等待（0x{t:X}）前缺少待等待的镜头移动动作")
                        continue
                    prelude += 1
                    bid_wait = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    for item in unmapped_details:
                        item["beatId"] = bid_wait
                        self.unmapped_report.append(item)
                    self.beats.append({
                        "id": bid_wait,
                        "originalLine": n,
                        "originalPrelude": True,
                        "kind": "wait",
                        "originalCameraSync": c["offset"],
                        "actions": actions,
                        "originalCalls": part,
                        "originalUnmapped": unmapped,
                    })
                    actions, part, unmapped, unmapped_details = [], [], [], []
                    pending_portraits.clear()
                    pending_cam_motion_ids.clear()
                    continue

                if t in self.catalog.portrait_wrappers:
                    role = self.catalog.portrait_wrappers[t][0]
                    who, pose, outfit, frame = targets.get(c["offset"], self.catalog.portrait_wrappers[t])
                    if args and args[0] == -10:
                        continue
                    cur_info = active_actors.get(role)
                    if all(a is None for a in args):
                        if cur_info is None:
                            mark_unmapped(c, f"角色 {who} 尚不在舞台上，无法仅切表情/换装")
                            continue
                        slot = cur_info["slot"]
                        reg = self._body_safe(who, pose, outfit, frame, slot.size_code)
                        if reg is None:
                            mark_unmapped(c, f"找不到角色 {who} 姿势 {pose} 服装 {outfit} 尺寸 {slot.size_code} 表情 #{frame}")
                            continue
                        _, body_id, _ = reg
                        if cur_info["body"] == body_id:
                            act = add(cur_info["key"], "expr", {"expr": frame}, 150)
                            pending_portraits.append((act, None, "expr"))
                        else:
                            act = add(cur_info["key"], "swap", {"body": body_id, "policy": "keep", "expr": frame}, default_commit_dur)
                            pending_portraits.append((act, None, "swap"))
                            cur_info["body"] = body_id
                            if actor_motion_spec is not None and actor_motion_spec.z_writeback_preserves_old:
                                reset_pz = actor_motion_spec.prim_z_for(slot.size_code, slot.z)
                                if reset_pz is not None:
                                    cur_info["prim_z"] = reset_pz
                        slot.pose, slot.outfit, slot.frame = pose, outfit, frame
                        continue

                    size_code = args[0] if isinstance(args[0], int) else (cur_info["slot"].size_code if cur_info else 0)
                    pos = args[1] if isinstance(args[1], int) else (cur_info["slot"].position if cur_info else 1)
                    z = args[3] if (len(args) > 3 and isinstance(args[3], int)) else (cur_info["slot"].z if cur_info else 1200)
                    dx = args[4] if (len(args) > 4 and isinstance(args[4], int)) else (cur_info["slot"].dx if cur_info and args[1] is None else 0)
                    dy = args[5] if (len(args) > 5 and isinstance(args[5], int)) else (cur_info["slot"].dy if cur_info and args[1] is None else 0)
                    # The third argument selects the entrance. The eighth sets layer order.
                    entrance = args[2] if len(args) > 2 else None
                    ru_flag = args[9] if len(args) > 9 else None

                    new_slot = _ActorSlot(
                        who=who, pose=pose, outfit=outfit, frame=frame,
                        size_code=size_code, position=pos, z=z, dx=dx, dy=dy,
                    )
                    if cur_info is None:
                        spawned = self._spawn_actor(new_slot, role=role, initial=False)
                        if spawned is None:
                            mark_unmapped(
                                c,
                                f"立绘角色 {who}（pose={pose}, outfit={outfit}, size={size_code}, pos={pos}, z={z}, frame={frame}）无法解析",
                            )
                            continue
                        key = spawned[0]
                        active_actors[role] = _make_actor_info(*spawned, new_slot)
                        preset = portrait_preset_for_mode(entrance)
                        dur = 0 if preset == "cut" else default_commit_dur
                        act = add(key, "enter", {"preset": preset}, dur)
                        pending_portraits.append((act, entrance, "enter"))
                        had_visual_since_clear = True
                    else:
                        reg = self._body_safe(who, pose, outfit, frame, size_code)
                        if reg is None:
                            mark_unmapped(c, f"找不到角色 {who} 姿势 {pose} 服装 {outfit} 尺寸 {size_code} 表情 #{frame}")
                            continue
                        _, body_id, meta = reg
                        placement = self._placement(meta["image"], who, pose, size_code, pos, z, dx, dy)
                        if placement is None:
                            mark_unmapped(c, f"角色 {who} 重定位参数 pos={pos}, z={z} 无效")
                            continue
                        key = cur_info["key"]
                        old_slot = cur_info["slot"]
                        if cur_info["body"] != body_id:
                            act = add(key, "swap", {"body": body_id, "policy": "keep", "expr": frame}, default_commit_dur)
                            pending_portraits.append((act, entrance, "swap"))
                            cur_info["body"] = body_id
                        elif old_slot.frame != frame:
                            act = add(key, "expr", {"expr": frame}, 150)
                            pending_portraits.append((act, None, "expr"))
                        if (old_slot.position, old_slot.dx, old_slot.dy) != (pos, dx, dy):
                            act = add(key, "move", {"x": placement["x"], "y": placement["bottomY"]}, default_commit_dur)
                            pending_portraits.append((act, entrance, "move"))
                            cur_info["anchor"] = (float(placement["x"]), float(placement["bottomY"]))
                        if actor_motion_spec is not None:
                            new_pz = actor_motion_spec.prim_z_for(size_code, z)
                            if new_pz is not None:
                                cur_info["prim_z"] = new_pz
                        cur_info["slot"] = new_slot
                    if ru_flag in (1, -1):
                        mark_unmapped(c, f"角色 {who} 立绘带有额外叠加层标志 _ru ({ru_flag})，暂未转换")
                    continue

                color = self.catalog.actor_color_spec
                if color and t == color.target:
                    decoded, why = decode_actor_color(color, args, guard_state=g, dynamic_args=c.get("dynamicArguments"))
                    if decoded:
                        actor = active_actors.get(decoded.who)
                        pending = bool(actor and any(a["target"] == actor["key"] and kind in ("enter", "swap")
                                                     for a, _, kind in pending_portraits))
                        why = check_actor_color_apply_context(color, decoded, has_pending_portrait=pending,
                                                              has_following_commit=c.get("colorCommit", False))
                    if why:
                        mark_unmapped(c, why)
                    else:
                        add(actor["key"], "tint", dict(zip("rgb", decoded.rgb)), originalActorColor=c["offset"])
                    continue

                if t == PORTRAIT_EXIT and args and isinstance(args[0], int):
                    who = args[0]
                    exit_mode = args[1] if len(args) > 1 else None
                    cur_info = active_actors.pop(who, None)
                    if cur_info is not None:
                        preset = portrait_preset_for_mode(exit_mode)
                        dur = 0 if preset == "cut" else default_commit_dur
                        act = add(cur_info["key"], "exit", {"preset": preset}, dur)
                        pending_portraits.append((act, exit_mode, "exit"))
                    if active_actor_fx is not None and active_actor_fx[0] == who:
                        active_actor_fx = None
                    continue

                if t == pcom_target:
                    if c.get("dynamicArguments"):
                        mark_unmapped(c, f"批量立绘提交（0x{t:X}）含运行时动态参数，暂未转换")
                        continue
                    if pcom_spec is None:
                        mark_unmapped(c, f"批量立绘提交（0x{t:X}）缺少字节码规格")
                        continue
                    resolved_commit, commit_err = resolve_portrait_commit(pcom_spec, args, max_dur_ms=6000)
                    if resolved_commit is None:
                        mark_unmapped(c, commit_err or f"批量立绘提交（0x{t:X}）参数不支持")
                        continue
                    if not pending_portraits:
                        mark_unmapped(c, f"批量立绘提交（0x{t:X}）前没有待提交的已转换立绘动作")
                        continue
                    apply_commit((act for act, _, _ in pending_portraits), resolved_commit, c["offset"])
                    slide_px = resolved_commit[2]
                    for act, pmode, role_kind in pending_portraits:
                        if role_kind in ("enter", "exit") and act["dur"] and pmode in range(1, 9):
                            actor = next(a for a in self.scene_actors.values() if a["key"] == act["target"])
                            act["p"]["preset"] = "fade"
                            act.update(nativeMode=pmode, nativeSlide=slide_px * 600 / actor["originalDepth"])
                    pending_portraits.clear()
                    # Flush a wait prelude beat if later stage/actor/motion/clear calls follow in this row.
                    has_post_visual = False
                    for nxt in calls[call_idx + 1:]:
                        nt = nxt["target"]
                        if nt == PRINT_TARGET:
                            break
                        if (
                            nt in post_commit_barrier_targets
                            or nt in self.catalog.portrait_wrappers
                            or nt in self.catalog.bg_wrappers
                            or nt in self.catalog.cg_wrappers
                        ):
                            has_post_visual = True
                            break
                    if has_post_visual:
                        prelude += 1
                        bid_wait = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                        for item in unmapped_details:
                            item["beatId"] = bid_wait
                            self.unmapped_report.append(item)
                        self.beats.append({
                            "id": bid_wait,
                            "originalLine": n,
                            "originalPrelude": True,
                            "kind": "wait",
                            "actions": actions,
                            "originalCalls": part,
                            "originalUnmapped": unmapped,
                        })
                        actions, part, unmapped, unmapped_details = [], [], [], []
                    continue

                if t == MOTION_WRAPPER and len(args) >= 2 and type(args[0]) == int and type(args[1]) == int:
                    who, mid = args[:2]
                    cur_info = active_actors.get(who)
                    if cur_info is None:
                        mark_unmapped(c, f"移动目标角色 {who} 不在舞台上")
                        continue
                    path = gesture(args, cur_info["slot"].z - 400) if mid in self.catalog.motions else None
                    if not path:
                        mark_unmapped(c, f"未识别的移动方式或参数（编号 {mid}）")
                        continue
                    add(cur_info["key"], "move", dict(x=None, y=None, segments=path),
                        sum(step["dur"] for step in path), originalMotion=c["offset"])
                    continue

                if actor_motion_target is not None and t == actor_motion_target:
                    assert actor_motion_spec is not None
                    decoded, dec_err = decode_actor_motion(
                        actor_motion_spec, args, dynamic_args=c.get("dynamicArguments")
                    )
                    if decoded is None:
                        mark_unmapped(c, dec_err or f"角色立绘运动（0x{t:X}）参数不支持")
                        continue
                    cur_info = active_actors.get(decoded.who)
                    if cur_info is None:
                        mark_unmapped(c, f"角色立绘运动目标角色 {decoded.who} 不在舞台上")
                        continue
                    slot = cur_info["slot"]
                    planned, new_anchor, new_prim_z, plan_err = plan_actor_motion_actions(
                        actor_motion_spec,
                        decoded,
                        anchor=cur_info["anchor"],
                        slot_z=slot.z,
                        size_code=slot.size_code,
                        base_prim_z=cur_info["base_prim_z"],
                        cur_prim_z=cur_info["prim_z"],
                        call_offset=c["offset"],
                    )
                    if planned is None or new_anchor is None:
                        mark_unmapped(c, plan_err or f"角色立绘运动（0x{t:X}）无法换算为 Studio 动作")
                        continue
                    key = cur_info["key"]
                    conflict_kind = next(
                        (
                            kind
                            for kind, _, _, _, _ in planned
                            if any(a["target"] == key and a["type"] == kind for a in actions)
                        ),
                        None,
                    )
                    if conflict_kind is not None:
                        mark_unmapped(c, f"角色 {decoded.who} 在同一拍已有 {conflict_kind} 动作，立绘运动暂未合并")
                        continue
                    if any(kind == "move" for kind, _, _, _, _ in planned):
                        later_move = False
                        for nxt in calls[call_idx + 1:]:
                            nt = nxt["target"]
                            if nt in (PRINT_TARGET, TRANSITION_TARGET) or nxt.get("screenFade"):
                                break
                            nargs = nxt.get("literal_arguments") or ()
                            if nt == MOTION_WRAPPER and nargs and nargs[0] == decoded.who:
                                later_move = True
                                break
                        if later_move:
                            mark_unmapped(c, f"角色 {decoded.who} 在同一拍随后有分段移动（0x{MOTION_WRAPPER:X}），立绘运动暂未合并")
                            continue
                    for kind, params, dur_ms, curve, extra in planned:
                        act = add(key, kind, params, dur_ms, **extra)
                        act["curve"] = curve
                    slot.dx += decoded.dx
                    slot.dy += decoded.dy
                    cur_info["anchor"] = new_anchor
                    if decoded.target_z is not None and new_prim_z is not None:
                        cur_info["prim_z"] = new_prim_z
                    continue

                if p_start is not None and t == p_start and args and isinstance(args[0], int):
                    if emit_particle(True, args[0]):
                        active_particle = True
                    else:
                        mark_unmapped(c, f"粒子预设 {args[0]} 缺少定义或贴图资源")
                    continue

                if p_stop is not None and t == p_stop:
                    emit_particle(False)
                    active_particle = False
                    continue

                if "overlay" in c:
                    clip = c["overlay"]
                    params = clip["params"]
                    missing = list(clip.get("extra", ()))
                    for kind, num in clip.get("children", ()):
                        if kind in ("se", "systemSe"):
                            sound = num + 9000 if kind == "systemSe" else num
                            if not play_audio("se", sound, loop=False):
                                missing.append(f"音效 {sound}")
                        elif kind == "exit":
                            actor = active_actors.pop(num, None)
                            if actor:
                                exit_act = add(actor["key"], "exit", {"preset": "fade"}, default_commit_dur)
                                pending_portraits.append((exit_act, None, "exit"))
                            if active_actor_fx and active_actor_fx[0] == num:
                                active_actor_fx = None
                        elif kind == "shake":
                            effect = shake(num)
                            add("stage", "stageFx", effect, 4*effect["cycles"]*effect["stepMs"])
                        elif kind == "wipe":
                            mode, ms = num
                            mask = self.catalog.masks.get(mode)
                            if mask and _TX_MASK_MIN <= ms <= _TX_MASK_MAX and self._image_safe(mask):
                                params = dict(params, wipe=mask)
                            else:
                                missing.append(f"插图遮罩 {mode}")
                        elif kind == "commit":
                            # This is an inner call. Its duration isn't an argument of the outer clip.
                            if pending_portraits:
                                if pcom_spec:
                                    for act, _, _ in pending_portraits:
                                        if act["type"] in ("enter", "exit", "move", "swap") and act["dur"]:
                                            act["dur"] = default_commit_dur
                                else:
                                    missing.append("立绘切换时长")
                                pending_portraits.clear()
                    if not all(self._image_safe(img) for img in params.get("images", ())):
                        mark_unmapped(c, "插图或光影贴图缺失")
                        continue
                    if params["op"] == "start":
                        active_stage_fx.add(params["effect"])
                    else:
                        active_stage_fx.discard(params["effect"])
                    binding = {"originalOverlay": c["offset"]} if clip.get("editable") or clip.get("block") else {}
                    add("stage", "stageFx", copy.deepcopy(params), clip["ms"], **binding)
                    if missing:
                        mark_unmapped(c, "插图已导入，尚未还原：" + "、".join(missing))
                    continue

                if t == HALO_WRAPPER:
                    op, params, err_reason = _resolve_halo_params(self.catalog, args)
                    if op == "error" or params is None:
                        mark_unmapped(c, err_reason or "光晕特效（0x9CF45）无法识别")
                        continue
                    if op == "start":
                        img = params["images"][0]
                        if not self._image_safe(img):
                            mark_unmapped(c, f"光晕贴图 {img} 不在 graph.bin 中")
                            continue
                        active_stage_fx.add("halo")
                    else:
                        active_stage_fx.discard("halo")
                    duration = args[3] or 1
                    if params.get("images") == ["EF_e08_C"]:
                        duration = 0
                    add("stage", "stageFx", params, duration, originalLight=c["offset"])
                    continue

                if t == SCREEN_LIGHT and args:
                    enable = args[0]
                    flag = args[1] if len(args) > 1 else None
                    if enable == 1 and flag != -2:
                        if not self._image_safe("EF_e17_1"):
                            mark_unmapped(c, "画面光效贴图 EF_e17_1 不在 graph.bin 中")
                            continue
                        active_stage_fx.add("screenLight")
                        add(
                            "stage",
                            "stageFx",
                            {
                                "op": "start",
                                "effect": "screenLight",
                                "images": ["EF_e17_1"],
                                "alpha": 220,
                                "pulse": False,
                                "additive": False,
                            },
                        )
                    elif enable != 1 and flag != -1:
                        active_stage_fx.discard("screenLight")
                        add("stage", "stageFx", {"op": "stop", "effect": "screenLight"})
                    continue

                if c.get('presentation') == 'shake':
                    effect = shake(args)
                    if effect is None:
                        mark_unmapped(c, "震动使用了尚未支持的分层或强度参数")
                    else:
                        add("stage", "stageFx", effect, 4*effect['cycles']*effect['stepMs'],
                            originalShake=c['offset'])
                    continue

                if t == ACTOR_FX_WRAPPER and len(args) >= 3:
                    who, preset, loop_flag = args[0], args[1], args[2]
                    cur_info = active_actors.get(who) if isinstance(who, int) else None
                    if cur_info is None:
                        mark_unmapped(c, f"角色特效（0x56FB6, preset={preset}）目标角色 {who} 不在舞台上")
                        continue
                    if not isinstance(preset, int) or preset not in _SUPPORTED_ACTOR_FX:
                        mark_unmapped(c, f"角色特效预设 preset={preset}（0x56FB6）Studio 暂不支持")
                        continue
                    if preset in (22, 23) and args[3:4] == [1]:
                        mark_unmapped(c, "固定在屏幕上的闪光还不能绑定到角色")
                        continue
                    effect = self._actor_effect(preset, loop_flag == -1, cur_info["slot"])
                    if not effect:
                        mark_unmapped(c, f"角色特效预设 preset={preset} 缺少对应贴图资源")
                        continue
                    add(cur_info["key"], "actorFx", effect)
                    active_actor_fx = (who, cur_info["key"], preset)
                    continue

                if t == ACTOR_FX_STOP:
                    if active_actor_fx is not None:
                        _, key, preset = active_actor_fx
                        fade = 200 if preset in (22, 23) and args != [-1] else 0
                        add(key, "actorFx", {"op": "stop"}, fade)
                        active_actor_fx = None
                    continue

                if t in self.catalog.speaker_wrappers:
                    sinfo = self.catalog.speaker_wrappers[t]
                    who = sinfo.actor_id
                    name_flag = args[1] if len(args) > 1 else None
                    if who in (98, 99):
                        speaker = "you"
                    elif name_flag == -1:
                        speaker = "unknown"
                    else:
                        cid = self._ensure_speaker_cast(who)
                        if cid is not None:
                            speaker = cid
                        else:
                            # NPC with no portrait body in graph_bs.bin: keep beat valid & editable.
                            speaker = "unknown"
                            speaker_orig_name = speaker_display_name(sinfo, args, self.patch_table)
                    voice_num = args[0] if args else None
                    if isinstance(voice_num, int) and voice_num > 0:
                        aid = self._lookup_audio("voice", ("voice.bin",), [f"{voice_num:08}"])
                        if aid:
                            voice = {"asset": aid, "volume": 100}
                        else:
                            mark_unmapped(c, f"找不到 voice.bin 内的配音 {voice_num:08}")
                    continue

                reason = _KNOWN_UNMAPPED_REASONS.get(t, f"未识别的原作函数调用 0x{t:X}")
                mark_unmapped(c, reason)

            bid = f"b-line-{n}"
            for item in unmapped_details:
                item["beatId"] = bid
                self.unmapped_report.append(item)
            beat = {
                "id": bid,
                "originalLine": n,
                "kind": "line",
                "speaker": speaker,
                "text": row["text"],
                "check": "",
                "actions": actions,
                "originalCalls": part,
                "originalUnmapped": unmapped,
            }
            if speaker_orig_name:
                beat["originalSpeakerName"] = speaker_orig_name
            if voice:
                beat["voice"] = voice
            self.beats.append(beat)

        doc = self._project(_DEFAULT_CAMERA, title=f"樱花萌放 · {label}")
        self.external_sources["sakura"]["name"] = "樱花萌放"
        next(iter(doc["project"]["scenes"].values()))["setup"].update(setup)
        if chinese:
            doc["project"]["originalHcb"]["translation"] = "patch.dat"
        doc["project"]["originalHcb"]["section"] = label
        used = {a["p"]["preset"] for b in self.beats for a in b["actions"]
                if a["type"] == "particle" and a["p"]["op"] == "start"}
        if used:
            doc["project"]["originalHcb"]["particleLayers"] = {
                str(p): self.catalog.particle_layers[p] for p in used
            }
        if opening_warnings:
            doc["project"]["originalHcb"].setdefault("openingWarnings", []).extend(opening_warnings)
        doc["project"]["originalHcb"]["unmappedReport"] = self.unmapped_report
        return doc

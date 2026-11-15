"""Owned local portraits and target-bound export references; no game registration."""
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import secrets
from threading import RLock
from weakref import WeakValueDictionary, finalize

from .bin_archive import archive_entry_table_file, build_archive, hzc_metadata
from .gui_runtime import GuiRuntimeError, ID_RE, fingerprint
from .local_portrait_codec import (CODEC, STRATEGY, MAX_FRAMES, MAX_GROUP_PIXELS,
    MAX_PIXELS, MAX_PNG_BYTES, PortraitConversionError, convert_frames, decode_png, header_family)
from .performance_install import _safe
from .local_portrait_profiles import REVIEWED_PROFILES

LOCAL_SCHEMA = "fvp-local-portrait/1"
BINDING_FIELD = "local_portrait_bindings"
PREPARE_SCHEMA = "fvp-local-portrait-prepare/1"
SIZE_SCHEMA = "fvp-local-portrait-size/1"
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
ASSET_RE = re.compile(r"lp_[A-Za-z0-9_-]{1,80}\Z")
BINDING_RE = re.compile(r"lpb_[0-9a-f]{32}\Z")
MAX_BINDINGS = 256


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return sha256(canonical(value)).hexdigest()


def coordinate_contract():
    return dict(editor_viewport=[1280, 720], anchor="canvas-bottom-center",
        height_reference="full_canvas_including_transparent_padding",
        horizontal_position="normalized_to_target_width",
        image_scale="uniform_from_target_height", image_resampled=False,
        expression_offset_space="body_canvas_pixels", expression_changes_geometry=False,
        transparent_padding_cropped_on_export=False,
        native_coordinates="target_baseline_and_integer_quantization",
        native_geometry_capability="camera.viewport_and_camera.baseline",
        depth_scale_moves_projected_anchor=True,
        viewport_must_not_be_inferred_from_local_nativeSize=True)


def fail(code, message, status=422):
    raise GuiRuntimeError(code, message, status)


def _object(value, fields, label):
    if type(value) is not dict or set(value) != set(fields):
        fail("invalid_local_portrait", label + "字段不完整或含未知字段。")
    return value


def _number(value, low, high, label):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        fail("invalid_local_portrait", label + "超出范围或不是有限数值。")
    return value


def local_manifest(body):
    if type(body) is not dict or "ext" in body:
        fail("invalid_local_portrait", "本地立绘不能同时携带原作 ext 来源。")
    if (type(body.get("id")) is not str or not ID_RE.fullmatch(body["id"])
            or body.get("game") != "studio" or body.get("ev") != "author"):
        fail("invalid_local_portrait", "本地立绘须使用有效身体 ID 和作者尺寸来源。")
    local = _object(body.get("local"), ("schema", "asset", "rev", "canvas", "anchor", "frames"), "本地立绘")
    if (local["schema"] != LOCAL_SCHEMA or type(local["asset"]) is not str
            or not ASSET_RE.fullmatch(local["asset"]) or type(local["rev"]) is not int or local["rev"] < 1
            or local["anchor"] != "bottom-center"):
        fail("invalid_local_portrait", "本地立绘版本、标识或锚点不正确。")
    canvas = _object(local["canvas"], ("width", "height"), "本地画布")
    if (any(type(v) is not int or not 1 <= v <= 65535 for v in canvas.values())
            or canvas["width"]*canvas["height"] > MAX_PIXELS):
        fail("local_png_dimensions", "本地立绘画布超出范围。")
    frames = local["frames"]
    if (type(frames) is not list or not 1 <= len(frames) <= MAX_FRAMES
            or type(body.get("exprs")) is not int or body["exprs"] != len(frames)
            or canvas["width"]*canvas["height"]*len(frames) > MAX_GROUP_PIXELS):
        fail("local_png_frames", "表情数量或整组画布预算不正确。")
    rows = []
    for frame in frames:
        _object(frame, ("name", "file", "size", "sha256"), "表情")
        if (type(frame["name"]) is not str or not frame["name"].strip() or len(frame["name"]) > 128
                or "\0" in frame["name"] or type(frame["sha256"]) is not str
                or not SHA_RE.fullmatch(frame["sha256"])
                or frame["file"] != frame["sha256"] + ".png"
                or type(frame["size"]) is not int or not 33 <= frame["size"] <= MAX_PNG_BYTES):
            fail("invalid_local_portrait", "表情文件名、大小或内容标识不正确。")
        rows.append({key: frame[key] for key in ("file", "size", "sha256")})
    src = _object(body.get("src"), ("height", "bottomY", "depth"), "作者尺寸")
    _number(src["height"], 1, 10000, "显示高度")
    _number(src["bottomY"], -720, 1800, "下缘位置")
    _number(src["depth"], 1000, 2400, "景深")
    # Names and rev are editorial; ordering, pixels and size semantics are not.
    return dict(body_id=body["id"], asset=local["asset"], canvas=deepcopy(canvas),
                anchor=local["anchor"], frames=rows, src=deepcopy(src))


def validate_bindings(value):
    if type(value) is not dict or len(value) > MAX_BINDINGS:
        fail("invalid_local_portrait_bindings", "本地立绘绑定表不正确。")
    for body_id, row in value.items():
        if type(body_id) is not str or not ID_RE.fullmatch(body_id):
            fail("invalid_local_portrait_bindings", "本地立绘身体 ID 不正确。")
        _object(row, ("binding_id", "manifest_sha256"), "本地导出绑定")
        if (type(row["binding_id"]) is not str or not BINDING_RE.fullmatch(row["binding_id"])
                or type(row["manifest_sha256"]) is not str or not SHA_RE.fullmatch(row["manifest_sha256"])):
            fail("invalid_local_portrait_bindings", "本地立绘绑定标识不正确。")
    return deepcopy(value)


def referenced_bodies(project, scenes):
    bodies = {}
    cast = project.get("cast", [])
    if not isinstance(cast, list):
        fail("invalid_local_portrait", "角色表格式不正确。")
    for character in cast:
        if not isinstance(character, dict) or not isinstance(character.get("bodies", []), list):
            fail("invalid_local_portrait", "角色身体表格式不正确。")
        for body in character.get("bodies", []):
            if not isinstance(body, dict) or not isinstance(body.get("id"), str):
                fail("invalid_local_portrait", "角色身体缺少有效 ID。")
            bid = body.get("id")
            if bid in bodies:
                fail("invalid_local_portrait", "角色表含有重复身体 ID。")
            bodies[bid] = body
    if not any("local" in body for body in bodies.values()):
        return {}  # Scene validation belongs to the exporter, not PNG routing.
    refs = set()
    for scene in scenes:
        actors = {a.get("key"): a for a in scene.get("actors", []) if isinstance(a, dict)}
        refs.update(a.get("body") for a in actors.values() if a.get("atStart"))
        pending = list(scene.get("beats", []))
        seen = 0
        while pending:
            beat = pending.pop()
            seen += 1
            if seen > 2048:
                fail("invalid_scene", "场景含分支的节拍数超过 2048，请拆分场景后再导出。")
            if not isinstance(beat, dict):
                fail("invalid_scene", "场景分支含有不完整的节拍。")
            for action in beat.get("actions", []):
                if not isinstance(action, dict):
                    continue
                actor = actors.get(action.get("target"))
                if actor and action.get("type") == "enter":
                    refs.add(actor.get("body"))
                params = action.get("p") or {}
                if action.get("type") == "swap" and isinstance(params, dict):
                    refs.add(params.get("body"))
            for option in beat.get("options", []):
                if isinstance(option, dict) and isinstance(option.get("beats"), list):
                    pending.extend(option["beats"])
    return {bid: bodies[bid] for bid in refs if bid in bodies and "local" in bodies[bid]}


def scene_has_local(project, scene):
    return bool(referenced_bodies(project, [scene]))


def target_identity(target):
    return digest(dict(root=str(target.root.resolve()), script=target.script,
        analysis_script=target.analysis_script, executable=target.executable,
        executable_sha256=target.executable_sha256,
        script_sha256=target.context.document.source_sha256,
        target_id=target.context.target_id, codec=CODEC))


def capability(target=None):
    """PNG follows normal target-native support; visual evidence is informational."""
    key = target_identity(target) if target is not None else None
    profile = REVIEWED_PROFILES.get(key)
    record = (getattr(target, "discovery", {}).get("profile_seed", {})
              .get("native_symbols", {}).get("portrait_dispatcher")) if target is not None else None
    namespace = record.get("resource_namespace", "").rstrip("/\\") if record else ""
    ready = bool(namespace and Path(namespace).name == namespace)
    evidence = bool(profile and profile.get("runtime_verified") and profile.get("evidence_id"))
    return dict(schema="fvp-local-portrait-capability/1", backend_connected=True,
        supported=ready, runtime_verified=False, strategy=STRATEGY, codec=CODEC,
        expression_select=ready, expression_blend=ready,
        transform_scope=["xy", "z", "r", "s2", "alpha", "parts", "camera",
                         "GuiActorSlide", "GuiActorMove", "GuiActorSwap",
                         "GuiActorNod", "GuiActorSwayStart", "GuiActorSwayStop",
                         "body_swap_blend"] if ready else [],
        geometry_limits={}, canvas_max=[65535, 65535] if ready else [],
        export_policy="target-native/1", support_confirmed_on_export=True,
        runtime_evidence_available=evidence, verified_scope_enforced=False,
        verified_scope=deepcopy(profile.get("verified_scope", {})) if evidence else {},
        profile_identity=digest(dict(policy="target-native/1", evidence=profile)),
        target_identity=key, evidence_id=profile["evidence_id"] if evidence else None,
        message=("本地 PNG 按目标原生能力导出。" if ready else
                 "当前目标没有已接通的原生立绘载体。" if target is not None else
                 "请先选择已接通原生立绘的输出目标。"))


def encoding_profile(target):
    record = target.discovery.get("profile_seed", {}).get("native_symbols", {}).get("portrait_dispatcher")
    if not record:
        fail("local_portrait_target", "当前目标没有已绑定的原生立绘载体。")
    namespace = record.get("resource_namespace", "").rstrip("/\\").casefold()
    if not namespace or Path(namespace).name != namespace:
        fail("local_portrait_target", "目标立绘资源包路由不正确。")
    path = _safe(target.root / (namespace + ".bin"), file=True, independent=False)
    stamp = fingerprint(path)
    table = archive_entry_table_file(path)
    names = {row[2] for row in table}
    found = {1: [], 2: []}
    with path.open("rb") as stream:
        checked = 0
        for offset, size, name in table:
            if not (name + "_表情" in names or name.endswith("_表情")):
                continue
            if size < 44:
                continue
            checked += 1
            if checked > 128:
                break
            stream.seek(offset)
            header = stream.read(44)
            if not header_family(header):
                fail("local_portrait_codec", "目标原生立绘头部不属于已接通的 PNG 编码格式。")
            kind = int.from_bytes(header[18:20], "little")
            if kind in found and len(found[kind]) < 3:
                found[kind].append(dict(resource=name, width=int.from_bytes(header[20:22], "little"),
                    height=int.from_bytes(header[22:24], "little")))
            if all(len(rows) == 3 for rows in found.values()):
                break
    if not all(found.values()) or fingerprint(path) != stamp:
        fail("local_portrait_codec", "未找到稳定的原生身体／表情编码样本。")
    target.check_unchanged()
    cap = capability(target)
    reviewed = REVIEWED_PROFILES.get(cap["target_identity"], {}) if cap["supported"] else {}
    return dict(codec=CODEC, margin=reviewed.get("margin", 2), header_samples=found,
                sampling_verified=bool(reviewed.get("runtime_verified")), capability=cap), (path, stamp)


@dataclass(frozen=True)
class LocalPortraitBinding:
    binding_id: str
    manifest_sha256: str
    manifest: dict
    target_key: str
    archive: Path
    body_name: str
    body_meta: dict
    face_meta: dict
    archive_stamp: tuple
    pair_report: dict
    profile: dict
    source_reference: tuple
    blob_references: tuple

    def wire(self):
        return dict(binding_id=self.binding_id, manifest_sha256=self.manifest_sha256,
            converted=True, export_ready=self.profile["capability"]["supported"],
            capability=deepcopy(self.profile["capability"]), conversion=deepcopy(self.pair_report),
            size_contract=dict(schema=SIZE_SCHEMA, provenance="author", canvas=self.manifest["canvas"],
                anchor="bottom-center", body_offset=[0, 0], authored=self.manifest["src"],
                coordinates=coordinate_contract(), source_native_size=False, uses_face_matching=False))

    def check_unchanged(self):
        for path, stamp in ((self.archive, self.archive_stamp), self.source_reference, *self.blob_references):
            try:
                current = fingerprint(path)
            except OSError:
                current = None
            if current != stamp:
                fail("local_portrait_changed", "本地立绘绑定或目标资源已变化，请重新准备。", 409)


def _remove_owned_binding(root, archive, stamp):
    """Release only our unchanged converted file, never inputs or other sessions."""
    try:
        if (archive.parent != root / "bindings" or archive.suffix != ".bin"
                or not BINDING_RE.fullmatch(archive.stem)):
            return
        if _safe(root) != root or _safe(archive, file=True) != archive:
            return
        if fingerprint(archive) == stamp:
            archive.unlink()
    except (OSError, ValueError):
        # A changed/moved/in-use file is retained, not forcefully removed.
        pass


class LocalPortraitBank:
    def __init__(self, root, protected_roots=()):
        raw = Path(root)
        if not raw.is_absolute() or str(raw).startswith(("\\\\", "//")):
            raise ValueError("本地立绘库需要本机绝对路径。")
        ancestor = raw
        while not ancestor.exists():
            ancestor = ancestor.parent
        _safe(ancestor)
        self.root = raw.resolve(strict=False)
        for other in protected_roots:
            other = Path(other).resolve(strict=False)
            if self.root == other or self.root in other.parents or other in self.root.parents:
                raise ValueError("本地立绘库不能与游戏来源重叠。")
        self.root.mkdir(parents=True, exist_ok=True)
        self.root = _safe(self.root)
        self.lock = RLock()
        self.blobs, self.cache, self.targets = {}, {}, OrderedDict()
        self.bindings = OrderedDict()  # Recent prepared bindings, not a lifetime quota.
        self._live_bindings = WeakValueDictionary()

    def _path(self, directory, name):
        folder = self.root / directory
        folder.mkdir(exist_ok=True)
        path = _safe(folder) / name
        if path.exists():
            path = _safe(path, file=True, independent=False)
        if self.root not in path.parents:
            fail("invalid_local_portrait", "本地素材路径超出托管目录。")
        return path

    @staticmethod
    def _write(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(payload)
                stream.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def import_bytes(self, payload):
        image = decode_png(payload)
        identity = sha256(payload).hexdigest()
        info = dict(blob_id=identity, sha256=identity, file=identity+".png",
                    size=len(payload), width=image.width, height=image.height)
        image.close()
        with self.lock:
            path = self._path("blobs", info["file"])
            if path.exists():
                admitted = self.blobs.get(identity)
                if not (admitted and admitted[1] == fingerprint(path)) and path.read_bytes() != payload:
                    fail("local_portrait_collision", "同名素材内容不一致，未覆盖原文件。", 409)
            else:
                self._write(path, payload)
            self.blobs[identity] = (info, fingerprint(path))
        return dict(ok=True, schema="fvp-local-portrait-import/1", asset=deepcopy(info),
                    original_game_written=False)

    def blob(self, identity):
        if type(identity) is not str or not SHA_RE.fullmatch(identity):
            fail("invalid_local_portrait", "PNG 内容标识不正确。")
        path = self._path("blobs", identity+".png")
        if not path.is_file() or path.stat().st_size > MAX_PNG_BYTES:
            fail("local_portrait_missing", "本地 PNG 未上传或已缺失，请重新准备。", 404)
        before = fingerprint(path)
        payload = path.read_bytes()
        cached = self.blobs.get(identity)
        # Once per process/content admission, never per beat or playback frame.
        if cached is None:
            if sha256(payload).hexdigest() != identity:
                fail("local_portrait_changed", "PNG 内容与记录不一致。", 409)
        elif cached[1] != before:
            fail("local_portrait_changed", "已托管 PNG 被外部修改，请重新导入。", 409)
        image = decode_png(payload)
        if fingerprint(path) != before:
            image.close()
            fail("local_portrait_changed", "读取 PNG 时文件发生变化。", 409)
        info = dict(blob_id=identity, sha256=identity, file=identity+".png",
                    size=len(payload), width=image.width, height=image.height)
        self.blobs[identity] = info, before
        return image, info

    def bind_target(self, runtime, source_id, options):
        from .gui_native_scene_export import bind_target
        from .gui_target_selection import select_source
        source = select_source(runtime._source(source_id), options)
        key = (source.id, str(source.root), tuple(sorted(options.items())))
        with self.lock:
            target = self.targets.get(key)
            if target is not None:
                try:
                    target.check_unchanged()
                    self.targets.move_to_end(key)
                    return target
                except (ValueError, OSError):
                    self.targets.pop(key, None)
            target = bind_target(source)
            self.targets[key] = target
            while len(self.targets) > 4:
                self.targets.popitem(last=False)
            return target

    def prepare(self, body, target):
        manifest = local_manifest(body)
        manifest_sha = digest(manifest)
        profile, source_reference = encoding_profile(target)
        target_key = target_identity(target)
        cache_key = (manifest_sha, target_key, digest(profile))
        with self.lock:
            cached = self.cache.get(cache_key)
            if cached:
                cached.check_unchanged()
                self.bindings.move_to_end(cached.binding_id)
                return cached.wire()
            images = []
            decoded = {}
            try:
                for frame in manifest["frames"]:
                    if frame["sha256"] not in decoded:
                        decoded[frame["sha256"]] = self.blob(frame["sha256"])
                    image, info = decoded[frame["sha256"]]
                    images.append(image)
                    if (info["size"] != frame["size"] or image.size !=
                            (manifest["canvas"]["width"], manifest["canvas"]["height"])):
                        fail("local_png_canvas", "上传 PNG 的大小／画布与工程声明不一致。")
                pair = convert_frames(images, margin=profile["margin"])
            except PortraitConversionError as exc:
                detail = ("（第 %s 帧，%s 个非不透明像素）" %
                    (exc.details["frame"]+1, exc.details.get("nonopaque_pixels", 0))) if "frame" in exc.details else ""
                raise GuiRuntimeError(exc.code, str(exc)+detail, 422) from exc
            finally:
                for image, _info in decoded.values():
                    image.close()
            target.check_unchanged()
            if fingerprint(source_reference[0]) != source_reference[1]:
                fail("local_portrait_changed", "准备期间目标资源发生变化。", 409)
            binding_id = "lpb_" + secrets.token_hex(16)
            archive = self._path("bindings", binding_id+".bin")
            # One logical body/manifest per path: native KEEP uses archive origin.
            body_name = "LP_" + manifest_sha
            payload = build_archive([(body_name, pair.body), (body_name+"_表情", pair.face)])
            self._write(archive, payload)
            b, f = hzc_metadata(pair.body, validate_pixels=False).to_dict(), hzc_metadata(pair.face, validate_pixels=False).to_dict()
            b["payload_sha256"], f["payload_sha256"] = sha256(pair.body).hexdigest(), sha256(pair.face).hexdigest()
            binding = LocalPortraitBinding(binding_id, manifest_sha, manifest, target_key,
                archive, body_name, b, f, fingerprint(archive), pair.describe(), profile, source_reference,
                tuple((self._path("blobs", key+".png"), self.blobs[key][1]) for key in decoded))
            finalize(binding, _remove_owned_binding, self.root, archive, binding.archive_stamp)
            # Exports retain strong references from submission through installation.
            # Retired entries remain resolvable while an export owns them; their
            # converted files are released only after the last owner lets go.
            self._live_bindings[binding_id] = binding
            while len(self.bindings) >= MAX_BINDINGS:
                old_id, old = self.bindings.popitem(last=False)
                for key, value in tuple(self.cache.items()):
                    if value is old:
                        del self.cache[key]
            self.bindings[binding_id] = binding
            self.cache[cache_key] = binding
            return binding.wire()

    def retain_bindings(self, wires):
        """Hold a frozen export's binding files, including while its worker starts."""
        wires = validate_bindings(wires)
        retained = []
        with self.lock:
            for wire in wires.values():
                binding = self._live_bindings.get(wire["binding_id"])
                if binding is None:
                    fail("local_portrait_binding_missing", "本地立绘导出绑定已失效，请重新准备。", 409)
                if binding.manifest_sha256 != wire["manifest_sha256"]:
                    fail("local_portrait_stale", "本地立绘绑定与本次导出声明不一致，请重新准备。", 409)
                if binding.binding_id in self.bindings:
                    self.bindings.move_to_end(binding.binding_id)
                retained.append(binding)
        return tuple(retained)

    def resolve(self, body, wire, target):
        manifest = local_manifest(body)
        if digest(manifest) != wire["manifest_sha256"]:
            fail("local_portrait_stale", "表情顺序、图片或作者尺寸已变化，请重新准备导出。", 409)
        with self.lock:
            binding = self._live_bindings.get(wire["binding_id"])
            if binding is not None and binding.binding_id in self.bindings:
                self.bindings.move_to_end(binding.binding_id)
        if binding is None:
            fail("local_portrait_binding_missing", "本地立绘导出绑定已失效，请重新准备。", 409)
        if (binding.manifest != manifest or binding.manifest_sha256 != wire["manifest_sha256"]
                or binding.target_key != target_identity(target)
                or binding.profile["capability"] != capability(target)):
            fail("local_portrait_stale", "本地立绘绑定不属于当前身体或目标游戏。", 409)
        binding.check_unchanged()
        return binding


class LocalPortraitResolver:
    def __init__(self, bank, target, bindings, expected):
        self.bank, self.target = bank, target
        self.bindings = validate_bindings(bindings)
        if set(self.bindings) != set(expected):
            fail("local_portrait_bindings_mismatch", "本次场景／章节的本地立绘绑定缺失或多余，请重新准备。")
        self.resolved = {}
        for key, body in expected.items():
            self.resolved[key] = bank.resolve(body, self.bindings[key], target)

    def resolve(self, body, resources):
        key = body["id"]
        if key not in self.resolved:
            fail("local_portrait_binding_missing", "本地立绘缺少本次导出绑定。")
        binding = self.resolved[key]
        if local_manifest(body) != binding.manifest:
            fail("local_portrait_stale", "编译时本地立绘声明发生变化。", 409)
        path = str(binding.archive)
        if (path, binding.body_name) in resources.local_portraits:
            return binding
        binding.check_unchanged()
        resources.portraits[(path, binding.body_name)] = (
            binding.body_name, deepcopy(binding.body_meta), deepcopy(binding.face_meta))
        resources.references.extend(((binding.archive, binding.archive_stamp), binding.source_reference))
        resources.references.extend(binding.blob_references)
        resources.local_portraits[(path, binding.body_name)] = dict(body_id=key,
            asset=binding.manifest["asset"],
            target_identity=binding.target_key, **binding.wire())
        return binding

    def require_export_capability(self, program):
        # Frame indexes, geometry, motion channels and target-specific support
        # are checked by the same translator/compiler used for native portraits.
        # PNG adds no separate visual-acceptance allowlist.
        cap = capability(self.target)
        if not cap["supported"]:
            fail("local_portrait_target", cap["message"])


def prepare_request(runtime, request):
    if (type(request) is not dict or set(request) != {"schema", "source", "target", "body"}
            or request["schema"] != PREPARE_SCHEMA):
        fail("invalid_local_portrait_prepare", "本地立绘准备请求格式不正确。")
    from .gui_target_selection import validate_options
    options = validate_options(request["target"])
    local_manifest(request["body"])
    bank = runtime.local_portraits
    target = bank.bind_target(runtime, request["source"], options)
    binding = bank.prepare(request["body"], target)
    return dict(ok=True, schema=PREPARE_SCHEMA, binding=binding, original_game_written=False)


def contract():
    return dict(schema="fvp-local-portrait-contract/1", project_schema=LOCAL_SCHEMA,
        import_endpoint="portrait-import", import_request_header="portrait-import/1",
        prepare_endpoint="portrait-local-prepare", prepare_schema=PREPARE_SCHEMA,
        binding_field=BINDING_FIELD, upload_max_bytes=MAX_PNG_BYTES,
        max_pixels=MAX_PIXELS, max_frames=MAX_FRAMES, max_group_pixels=MAX_GROUP_PIXELS,
        asset_pattern=ASSET_RE.pattern, hash_on_every_read=False, file_paths_accepted=False,
        offline_preview_requires_backend=False, project_tokens_persisted=False,
        coordinates=coordinate_contract(),
        source_native_size=False, native_export_requires_target_verification=False,
        native_export_requires_target_binding=True, native_export_requires_compatible_codec=True,
        conversion_connected=True, scene_export_connected=True, chapter_export_connected=True)

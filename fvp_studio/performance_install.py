"""Hash-bound performance installation to a brand-new Hoshimemo test copy."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import datetime, timezone
import ctypes
import hashlib
import os
import json
from pathlib import Path
import shutil
import stat
import subprocess
import secrets
from threading import RLock

from .performance_compile import SOURCE_SHA, EXE_SHA, PROFILE, EMITTER, sha, validate_program
from .performance_workflow import digest
from .hoshimemo_portrait_transaction import (SceneTransactionTarget, ValidatedSceneOutput,
    install_scene_transaction, _sha256_file)

def _safe(path, *, file=False, independent=True, allow_missing=False):
    """Reject links/reparse points; absent registered roots can be compared only."""
    raw = Path(path)
    if not raw.is_absolute() or str(raw).startswith(("\\\\", "//")) or "\x00" in str(raw):
        raise ValueError("须使用本机绝对路径，不接受相对路径或网络共享")
    raw = Path(os.path.abspath(raw))
    for part in [*reversed(raw.parents), raw]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"路径包含符号链接或目录联接: {part}")
    if not raw.exists():
        if allow_missing and not file:
            return raw.resolve(strict=False)
        raise ValueError(f"路径不存在: {raw}")
    if file:
        info = raw.stat()
        if not stat.S_ISREG(info.st_mode) or (independent and info.st_nlink != 1):
            raise ValueError(f"不是独立普通文件: {raw}")
    return raw.resolve(strict=True)


MIN_PIN_BYTES = 1024 * 1024
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ACTIVE_VERIFICATION: ContextVar[InstallVerificationContext | None] = ContextVar(
    "fvp_install_verification", default=None
)

if os.name == "nt":
    import msvcrt

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CREATE_FILE_W = _KERNEL32.CreateFileW
    _CREATE_FILE_W.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    _CREATE_FILE_W.restype = ctypes.c_void_p
    _CLOSE_HANDLE = _KERNEL32.CloseHandle
    _CLOSE_HANDLE.argtypes = [ctypes.c_void_p]
    _CLOSE_HANDLE.restype = ctypes.c_int
else:
    msvcrt = None
    _CREATE_FILE_W = None
    _CLOSE_HANDLE = None


def _stat_tuple(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _reliable_file_id(info) -> bool:
    return bool(getattr(info, "st_dev", 0) and getattr(info, "st_ino", 0))


class _PinnedHandle:
    __slots__ = ("fd", "stat_id", "meta", "size", "sha256", "closed")

    def __init__(self, fd: int, stat_id: tuple[int, int], meta: tuple[int, int, int]):
        self.fd = fd
        self.stat_id = stat_id
        self.meta = meta
        self.size = meta[0]
        self.sha256: str | None = None
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                os.close(self.fd)
            except OSError:
                pass


def _open_readonly_handle(path: Path) -> _PinnedHandle | None:
    """Pin an existing regular single-link file with GENERIC_READ + FILE_SHARE_READ only."""
    if _CREATE_FILE_W is None or msvcrt is None:
        return None
    try:
        handle = _CREATE_FILE_W(
            str(path),
            _GENERIC_READ,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
    except OSError:
        return None
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        return None
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except (OSError, ValueError):
        _CLOSE_HANDLE(handle)
        return None
    try:
        hstat = os.stat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(hstat.st_mode) or hstat.st_nlink != 1:
        os.close(fd)
        raise ValueError(f"不是独立普通文件: {path}")
    if not _reliable_file_id(hstat):
        os.close(fd)
        return None
    return _PinnedHandle(
        fd,
        (hstat.st_dev, hstat.st_ino),
        (hstat.st_size, hstat.st_mtime_ns, hstat.st_ctime_ns),
    )


def _fingerprint_unpinned(path: Path) -> dict:
    before = path.stat()
    identity = _stat_tuple(before)
    digest = _sha256_file(path)
    after = path.stat()
    if identity != _stat_tuple(after):
        raise ValueError(f"读取时文件发生变化: {path}")
    return {"sha256": digest, "size": before.st_size}


class InstallVerificationContext:
    """Install-local read-only Windows handle pinning for large unchanged target files."""

    def __init__(self, root: str | Path, *, min_pin_bytes: int = MIN_PIN_BYTES):
        self.root = _safe(Path(root))
        self.min_pin_bytes = max(1, int(min_pin_bytes))
        self._stack = ExitStack()
        self._lock = RLock()
        self._pins: dict[str, _PinnedHandle] = {}
        self._closed = False
        self._token = None

    def _rel_key(self, path: str | Path) -> str | None:
        candidate = Path(path)
        if candidate.is_absolute():
            try:
                rel = candidate.resolve(strict=False).relative_to(self.root)
            except ValueError:
                return None
        else:
            rel = candidate
        parts = rel.parts
        if not parts or "." in parts or ".." in parts:
            return None
        return os.path.normcase(str(Path(*parts)))

    def __enter__(self) -> InstallVerificationContext:
        self._stack.__enter__()
        self._token = _ACTIVE_VERIFICATION.set(self)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            self.close()
        finally:
            if self._token is not None:
                _ACTIVE_VERIFICATION.reset(self._token)
                self._token = None
        return False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pins = list(self._pins.values())
            self._pins.clear()
        for pin in pins:
            pin.close()
        self._stack.close()

    def _drop_pin(self, key: str, pin: _PinnedHandle) -> None:
        with self._lock:
            if self._pins.get(key) is pin:
                self._pins.pop(key, None)
        pin.close()

    def _reuse_pinned(self, safe_path: Path, key: str) -> dict | None:
        with self._lock:
            if self._closed:
                return None
            pin = self._pins.get(key)
        if pin is None or pin.closed or pin.sha256 is None:
            return None
        try:
            cur = safe_path.stat()
            hstat = os.stat(pin.fd)
        except OSError:
            self._drop_pin(key, pin)
            return None
        if not stat.S_ISREG(hstat.st_mode) or hstat.st_nlink != 1 or cur.st_nlink != 1:
            self._drop_pin(key, pin)
            raise ValueError(f"不是独立普通文件: {safe_path}")
        if (
            not _reliable_file_id(cur)
            or not _reliable_file_id(hstat)
            or (cur.st_dev, cur.st_ino) != (hstat.st_dev, hstat.st_ino)
            or (hstat.st_dev, hstat.st_ino) != pin.stat_id
            or (cur.st_size, cur.st_mtime_ns, cur.st_ctime_ns) != pin.meta
            or (hstat.st_size, hstat.st_mtime_ns, hstat.st_ctime_ns) != pin.meta
        ):
            self._drop_pin(key, pin)
            return None
        return {"sha256": pin.sha256, "size": pin.size}

    def _pin_around_hash(self, safe_path: Path, key: str, before) -> dict | None:
        pin = _open_readonly_handle(safe_path)
        if pin is None:
            return None
        with self._lock:
            if self._closed:
                pin.close()
                return None
            self._stack.callback(pin.close)
        if pin.stat_id != (before.st_dev, before.st_ino) or pin.meta != (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ):
            pin.close()
            raise ValueError(f"读取时文件发生变化: {safe_path}")
        try:
            digest = hashlib.sha256()
            with os.fdopen(os.dup(pin.fd), "rb") as stream:
                while block := stream.read(1024 * 1024):
                    digest.update(block)
            after = safe_path.stat()
            hstat = os.stat(pin.fd)
        except Exception:
            pin.close()
            raise
        if not stat.S_ISREG(hstat.st_mode) or hstat.st_nlink != 1 or after.st_nlink != 1:
            pin.close()
            raise ValueError(f"不是独立普通文件: {safe_path}")
        if (
            not _reliable_file_id(after)
            or not _reliable_file_id(hstat)
            or _stat_tuple(after) != _stat_tuple(before)
            or _stat_tuple(hstat) != _stat_tuple(before)
        ):
            pin.close()
            raise ValueError(f"读取时文件发生变化: {safe_path}")
        pin.sha256 = digest.hexdigest()
        with self._lock:
            if self._closed:
                pin.close()
            else:
                old = self._pins.get(key)
                self._pins[key] = pin
                if old is not None and old is not pin:
                    old.close()
        return {"sha256": pin.sha256, "size": before.st_size}

    def file_identity(self, path: Path, identity_fn) -> dict:
        """Use a digest only while its verified file remains continuously pinned."""
        safe = _safe(path, file=True)
        key = self._rel_key(safe)
        if key is None:
            return identity_fn(safe)
        reused = self._reuse_pinned(safe, key)
        if reused is not None:
            return reused
        before = safe.stat()
        if before.st_size >= self.min_pin_bytes and _reliable_file_id(before):
            pinned = self._pin_around_hash(safe, key, before)
            if pinned is not None:
                return pinned
        return identity_fn(safe)

    def release(self, path: Path) -> None:
        """Drop the read handle immediately before this install renames the file."""
        key = self._rel_key(path)
        with self._lock:
            pin = self._pins.pop(key, None)
        if pin is not None:
            pin.close()


def _fingerprint(path, *, independent, verification: InstallVerificationContext | None = None):
    active = verification if verification is not None else _ACTIVE_VERIFICATION.get()
    if active is not None and independent:
        return active.file_identity(path, _fingerprint_unpinned)
    path = _safe(path, file=True, independent=independent)
    return _fingerprint_unpinned(path)

TEST_PARENT = Path(os.environ.get("FVP_STUDIO_TEST_ROOT", "").strip()
                   or Path.home() / "FVPStudio" / "test-copies").expanduser().absolute()


def checked_new_target(source, target, parent=None):
    """Pure new-copy gate; never creates a directory or touches a game."""
    source = _safe(source)
    parent = _safe(parent or TEST_PARENT)
    raw = Path(target)
    if not raw.is_absolute() or raw.is_symlink() or ".." in raw.parts:
        raise ValueError("新副本须为明确本机绝对路径，不能含链接或父目录跳转")
    _safe(raw.parent)
    target = raw.resolve()
    if target.parent != parent or target.exists() or target.is_symlink() or not target.name:
        raise ValueError("只能创建指定测试根下全新的独立目录；不覆盖任何旧副本")
    if source == target or source in target.parents or target in source.parents:
        raise ValueError("新副本与来源目录重叠")
    return target


def _robocopy_executable() -> str:
    """Use the Windows system copy tool even if ComfyUI changed its PATH."""
    if os.name != "nt":
        raise ValueError("独立副本复制只支持具备 robocopy 的 Windows 主机")
    system_dir = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(system_dir, len(system_dir))
    if not 0 < length < len(system_dir):
        raise ValueError("无法确定 Windows 系统目录，拒绝复制独立副本")
    executable = Path(system_dir.value) / "robocopy.exe"
    if not executable.is_file():
        raise ValueError(f"Windows 系统目录缺少 robocopy.exe: {executable}")
    return str(executable)


def new_test_target(plan_sha256: str) -> Path:
    """Choose, but never create, a collision-resistant child of the test root."""
    if not isinstance(plan_sha256, str) or len(plan_sha256) != 64 or not all(
        char in "0123456789abcdef" for char in plan_sha256.lower()
    ):
        raise ValueError("候选计划摘要无效，不能生成测试副本名称")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return TEST_PARENT / f"Hoshimemo_HD_Run_{stamp}_{plan_sha256[:12]}_{secrets.token_hex(4)}"


def load_candidate(folder):
    folder = _safe(Path(folder).absolute())
    for name in ("report.json", "program.json", "candidate.hcb"):
        _safe(folder / name, file=True)
    report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
    program = json.loads((folder / "program.json").read_text(encoding="utf-8"))
    validate_program(program)
    if report.get("dry_run_passed") is not True or report.get("install_ready") is not True:
        raise ValueError("候选尚未通过完整静态自检与安装安全门；拒绝写入")
    if report.get("plan_sha256") != digest(program) or report.get("profile_id") != PROFILE or report.get("emitter_id") != EMITTER:
        raise ValueError("候选/程序身份不匹配")
    identity = json.dumps({"report": report, "program": program}, ensure_ascii=False,
                          sort_keys=True, separators=(",", ":")).encode()
    expected_folder = report["plan_sha256"][:20] + "-" + sha(identity)[:12]
    if folder.name != expected_folder or report.get("schema") != "fvp-studio.performance-candidate.v1":
        raise ValueError("候选目录身份或报告格式不匹配；请重新构建")
    source_archives = report.get("source", {}).get("resource_archives", {})
    output_archives = report.get("output", {}).get("resource_archives", {})
    if (not isinstance(source_archives, dict) or not isinstance(output_archives, dict)
            or set(source_archives) != set(output_archives)
            or not {"graph.bin", "graph_bs.bin"} <= set(source_archives)):
        raise ValueError("候选资源归档集合不完整或前后不一致")
    allowed = {"graph.bin", "graph_bs.bin", "graph_vis.bin", "graph_vis1.bin", "graph_vis2.bin"}
    if set(output_archives) - allowed:
        raise ValueError("候选包含未审核的资源归档名称")
    changed = {}
    for name, entry in output_archives.items():
        path = folder / name
        if path.is_symlink() or not path.is_file() or _sha256_file(path) != entry.get("sha256"):
            raise ValueError(f"候选 {name} 丢失或哈希与报告不一致")
        if entry.get("sha256") != source_archives[name].get("sha256"):
            changed[name] = path
    output = ValidatedSceneOutput(hcb=(folder / "candidate.hcb").read_bytes(), source_sha256=SOURCE_SHA,
        plan_sha256=digest(program), emitter_id=EMITTER, profile_id=PROFILE, validation=report,
        resource_archive_files=changed,
        resource_archive_source_sha256={n: source_archives[n]["sha256"] for n in changed})
    return output, program


def inventory(root, independent, *, verification: InstallVerificationContext | None = None):
    active = verification if verification is not None else _ACTIVE_VERIFICATION.get()
    paths = sorted(p for p in root.rglob("*") if p.is_file())
    def entry(p):
        return str(p.relative_to(root)), _fingerprint(
            p, independent=independent, verification=active
        )
    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(entry, paths))


def preflight(folder, target):
    robocopy_executable = _robocopy_executable()
    try:
        import psutil  # noqa: F401 - ensure process gate exists before copying
    except ImportError as exc:
        raise ValueError("缺少进程检查依赖 psutil，拒绝准备写入") from exc
    outputs, program = load_candidate(folder)
    source = _safe(Path(program["source_root"]))
    target = checked_new_target(source, target)
    from .local_binding import require_binding
    require_binding(root=source)
    protected = tuple(p for p in TEST_PARENT.iterdir() if p.is_dir())
    if (Path(folder) / "installation.json").exists():
        raise ValueError("该候选已有安装记录；先查看或回滚原事务")
    protected_hashes = {str(p / ".Hoshimemo_HD.hcb"): _sha256_file(_safe(p / ".Hoshimemo_HD.hcb", file=True, independent=False))
                        for p in protected if (p / ".Hoshimemo_HD.hcb").exists()}
    def protect():
        if _sha256_file(source / ".Hoshimemo_HD.hcb") != SOURCE_SHA or _sha256_file(source / "Hoshimemo_HD.exe") != EXE_SHA:
            raise ValueError("原作母本身份漂移")
        for name, record in outputs.validation["source"]["resource_archives"].items():
            if _sha256_file(_safe(source / name, file=True, independent=False)) != record["sha256"]:
                raise ValueError(f"原作母本资源归档漂移: {name}")
        for p, expected in protected_hashes.items():
            if _sha256_file(Path(p)) != expected:
                raise ValueError("已接受/旧副本发生变化")
    protect()
    required = sum(p.stat().st_size for p in source.rglob("*") if p.is_file()) + 4 * 1024**3
    if shutil.disk_usage(TEST_PARENT).free < required:
        raise ValueError("独立副本和可回滚安装空间不足")
    return dict(outputs=outputs, program=program, source=source, target=target,
                protected_roots=protected,
                protect=protect, protected_hashes=protected_hashes, required_bytes=required,
                robocopy_executable=robocopy_executable)


def install(folder, target):
    checked = preflight(folder, target)
    outputs, source, target = checked["outputs"], checked["source"], checked["target"]
    protect = checked["protect"]
    # Reserve the exact new directory atomically. If another task created it
    # after preflight, fail before robocopy can merge into an existing game.
    target.mkdir(exist_ok=False)
    _safe(target)
    print(json.dumps({"stage": "copy-new-independent-game", "target": str(target)}, ensure_ascii=False), flush=True)
    result = subprocess.run([checked["robocopy_executable"], str(source), str(target), "/E", "/COPY:DAT", "/DCOPY:DAT", "/XJ",
        "/R:1", "/W:1", "/NFL", "/NDL", "/NP", "/NJH", "/NJS"], capture_output=True)
    if result.returncode >= 8:
        raise RuntimeError(f"独立复制失败({result.returncode})；保留不完整目录供检查")
    _safe(target)
    print(json.dumps({"stage": "hash-full-copy"}), flush=True)
    before = inventory(source, False)
    copied = inventory(target, True)
    if copied != before:
        raise ValueError("独立副本完整性不符；没有安装补丁")
    protect()
    if _sha256_file(target / ".Hoshimemo_HD.hcb") != SOURCE_SHA or _sha256_file(target / "Hoshimemo_HD.exe") != EXE_SHA:
        raise ValueError("安装前目标身份漂移")
    import psutil
    for process in psutil.process_iter(["exe"]):
        try:
            exe = process.info.get("exe")
            if exe and target in Path(exe).resolve().parents:
                raise ValueError("新副本游戏已在运行；请先关闭该副本再安装")
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied as exc:
            raise ValueError("无法确认目标游戏进程是否关闭，拒绝写入") from exc
    print(json.dumps({"stage": "journaled-install"}), flush=True)
    transaction = install_scene_transaction(SceneTransactionTarget(target, PROFILE,
        protected_roots=(source, *checked["protected_roots"]), active_hcb_name=".Hoshimemo_HD.hcb"), outputs)
    protect()
    record = {"schema": "fvp-performance-install.v1", "target_root": str(target), "source_root": str(source),
        "candidate_directory": str(folder), "runtime_verified": False,
        "copy_file_count": len(copied), "copy_bytes": sum(v["size"] for v in copied.values()),
        "copy_all_sha256_equal": True, "copy_all_files_single_link": True,
        "protected_hashes": checked["protected_hashes"], "transaction": transaction}
    with (Path(folder) / "installation.json").open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"stage": "installed-not-launched", "target": str(target),
        "receipt": str(Path(folder) / "installation.json"), "runtime_verified": False}, ensure_ascii=False), flush=True)
    return record

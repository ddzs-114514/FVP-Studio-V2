"""One launcher-owned loopback service. Never stops unrelated listeners."""
from __future__ import annotations

import hashlib
from pathlib import Path
import threading
import uuid

from .launcher_config import atomic_json, local_path, root_key
from .launcher_discovery import INSTANCE_SCHEMA, read_launcher_instance, find_launcher_instance


def locate_html(root):
    candidates = (
        root / 'web' / 'fvp_story_studio_prototype.html',
        root / 'fvp_story_studio_prototype.html',
    )
    for path in candidates:
        if path.is_file():
            return local_path(path, exists=True)
    raise ValueError('缺少 Studio 界面文件，请保留完整的下载文件夹，不要单独移动 BAT。')


def create_server(address, sources, html, directory, identity):
    from .gui_cinematic_server import CinematicRuntime, CinematicServer
    from .gui_scene_export import SceneExporter
    from .gui_chapter_export import ChapterExporter
    from .gui_native_chapter_export import NativeChapterExporter, NativeChapterExportJobs

    class LauncherRuntime(CinematicRuntime):
        def health(self):
            result = super().health()
            result['launcher_instance'] = dict(identity)
            return result

    paths = {name: local_path(directory / name) for name in ('audio', 'exports', 'test_copies')}
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    runtime = LauncherRuntime(sources, paths['audio'])
    options = dict(test_parent=paths['test_copies'])
    server = CinematicServer(address, runtime, html, paths['exports'],
        exporter=SceneExporter(runtime, paths['exports'], **options),
        chapter_exporter=ChapterExporter(runtime, paths['exports'], **options))
    try:
        # All export routes, including generic chapters, use this installation's
        # output paths rather than a developer-machine default drive.
        server._native_chapter_exports = NativeChapterExportJobs(
            NativeChapterExporter(runtime, paths['exports'], **options),
            worker_gate=server.exports.worker_gate)
    except Exception:
        server.server_close()
        raise
    return server


class LauncherService:
    def __init__(self, settings, root, *, preferred_port=18826, factory=create_server):
        self.settings = settings
        self.root = Path(root).resolve()
        self.preferred_port = preferred_port
        self.factory = factory
        self.instance_path = settings.directory / 'runtime' / 'instance.json'
        self.root_id = hashlib.sha256(root_key(settings.directory).encode('utf-8')).hexdigest()
        self.server = None
        self.thread = None
        self.identity = None
        self.reused = False
        self.url = ''
        self.loaded_digest = None

    @property
    def owns_server(self):
        return self.server is not None and self.thread is not None and self.thread.is_alive()

    @property
    def is_running(self):
        return self.owns_server or self.reused

    def _record(self):
        return read_launcher_instance(self.settings.directory, root_id=self.root_id)

    def _existing(self):
        return find_launcher_instance(self.settings.directory, root_id=self.root_id)

    def start(self):
        if self.owns_server:
            return dict(url=self.url, reused=False)
        with self.settings.locked():
            digest = self.settings.digest()
            existing = self._existing()
            if existing:
                self.loaded_digest = existing['config_digest']
                self.url = f'http://127.0.0.1:{existing["port"]}/fvp_story_studio_prototype.html'
                self.reused = True
                if digest != self.loaded_digest:
                    raise ValueError('游戏设置已保存，但正在运行的 Studio 仍使用旧设置。请先在原启动窗口关闭 Studio，再启动；请先保存工程。')
                return dict(url=self.url, reused=True)
            self.reused = False
            sources = self.settings.validated_sources()
            html = locate_html(self.root)
            ident = dict(schema=INSTANCE_SCHEMA, root_id=self.root_id,
                token=uuid.uuid4().hex, config_digest=digest)
            address = ('127.0.0.1', self.preferred_port)
            try:
                server = self.factory(address, sources, html, self.settings.directory, ident)
            except OSError as exc:
                if getattr(exc, 'winerror', None) not in (10048, 10013) and exc.errno not in (98, 48, 10048, 10013, 13):
                    raise
                # A busy/reserved port is not permission to stop its listener.
                server = self.factory(('127.0.0.1', 0), sources, html, self.settings.directory, ident)
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1},
                name='FVP Studio loopback', daemon=True)
            try:
                local_path(self.instance_path)
                thread.start()
                atomic_json(self.instance_path, dict(ident, port=server.server_port))
            except Exception:
                if thread.is_alive():
                    server.shutdown()
                server.server_close()
                raise
            self.server, self.thread = server, thread
            self.identity, self.loaded_digest = ident, digest
            self.url = f'http://127.0.0.1:{server.server_port}/fvp_story_studio_prototype.html'
            return dict(url=self.url, reused=False)

    def stop(self):
        if self.reused:
            raise ValueError('请回到已运行的 Studio 启动窗口关闭服务。')
        if self.server is None:
            return
        with self.settings.locked():
            server = self.server
            gate = server.exports.worker_gate
            if not gate.acquire(blocking=False):
                raise ValueError('正在生成测试副本，请等生成结束后再关闭 Studio。')
            try:
                if self.thread.is_alive():
                    server.shutdown()
                server.server_close()
                self.thread.join(timeout=2)
                row = self._record()
                if row and row.get('token') == self.identity['token']:
                    try:
                        self.instance_path.unlink(missing_ok=True)
                    except OSError:
                        pass  # A stale receipt is harmless: reuse requires live health.
                self.server = self.thread = None
                self.url = ''
            finally:
                gate.release()

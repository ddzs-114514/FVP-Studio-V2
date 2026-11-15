"""Simple BAT entry point: one saved game registry and one owned Studio service."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import traceback
import webbrowser

from .launcher_config import GameSettings, local_path
from .launcher_server import LauncherService


class LauncherController:
    def __init__(self, root=None, *, data_dir=None, preferred_port=18826, service_factory=None):
        self.root = Path(root or Path(__file__).resolve().parent.parent).resolve()
        self.settings = GameSettings(data_dir or self.root / 'user_data', references=(
            self.root / 'sources.json',))
        options = {'factory': service_factory} if service_factory else {}
        self.service = LauncherService(self.settings, self.root, preferred_port=preferred_port, **options)

    def list_games(self):
        return self.settings.list_games()

    def save_game(self, folder, name='', source_id=None):
        return self.settings.save_game(folder, name, source_id)

    def remove_game(self, source_id):
        self.settings.remove_game(source_id)

    def start(self):
        return self.service.start()

    def stop(self):
        self.service.stop()

    def open_editor(self):
        if not self.is_running:
            raise ValueError('Studio 还未启动。')
        if not webbrowser.open(self.url):
            raise RuntimeError('系统没有打开浏览器，请复制窗口中的地址手动打开。')

    @property
    def owns_server(self):
        return self.service.owns_server

    @property
    def is_running(self):
        return self.service.is_running

    @property
    def url(self):
        return self.service.url

    @property
    def config_changed(self):
        return self.is_running and self.service.loaded_digest != self.settings.digest()


def check_environment():
    if sys.version_info < (3, 10):
        raise RuntimeError('需要 Python 3.10 或以上版本。')
    try:
        import tkinter  # noqa: F401
        import PIL  # noqa: F401
        import psutil  # noqa: F401
    except ImportError as exc:
        raise RuntimeError('缺少 Python 组件。请安装含 Tcl/Tk 的 Python，并在 Studio 目录运行：\n'
                           'python -m pip install -r requirements.txt') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--detach', action='store_true', help='Open the launcher without keeping a console.')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    try:
        check_environment()
        if args.detach:
            data = local_path(root / 'user_data')
            data.mkdir(parents=True, exist_ok=True)
            python = Path(sys.executable)
            windowed = python.with_name('pythonw.exe')
            if sys.platform == 'win32' and windowed.is_file():
                python = windowed
            log_path = local_path(data / 'launcher.log')
            with log_path.open('ab') as log:
                subprocess.Popen([str(python), '-X', 'utf8', '-B', '-m', 'fvp_studio.launcher'],
                    cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return 0
        from .launcher_ui import run
        run(LauncherController(root))
        return 0
    except Exception as exc:
        if sys.stderr is not None:
            traceback.print_exc()
        try:
            import tkinter as tk
            from tkinter import messagebox
            window = tk.Tk()
            window.withdraw()
            messagebox.showerror('FVP Studio 无法启动', str(exc), parent=window)
            window.destroy()
        except Exception:
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())

"""Local JSON commands for a running Studio window, dispatched on its Qt thread."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import tempfile

from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWidgets import QApplication

import desktop_structure as ST

MAX_REQUEST = 4 * 1024 * 1024
COMMANDS = ('state', 'project.open', 'project.read', 'scene.read', 'select', 'line.edit',
            'scene.apply', 'chapter.add', 'scene.add', 'undo', 'redo', 'save_as', 'save')


def directory():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home() / '.local/share') / 'FVPStudio' / 'agent'


def write_new(path, data):
    """Publish a complete new JSON without overwriting a concurrent save."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=Path(path).parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
        if os.name == 'nt':
            os.rename(tmp, path)
        else:
            os.link(tmp, path)
        return True, ''
    except OSError as exc:
        return False, str(exc)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


class DesktopAgent(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.instance = secrets.token_hex(12)
        self.generation = 0
        self.snapshot = None
        self.descriptor = directory() / f'{os.getpid()}.json'
        name = 'fvp-studio-' + self.instance
        if not self.server.listen(name):
            raise OSError(self.server.errorString())
        try:
            self.descriptor.parent.mkdir(parents=True, exist_ok=True)
            temp = self.descriptor.with_suffix('.tmp')
            temp.write_text(json.dumps(dict(pid=os.getpid(), pipe=name)), encoding='utf-8')
            os.replace(temp, self.descriptor)
        except OSError:
            self.server.close()
            raise
        self.server.newConnection.connect(self.accept)
        QApplication.instance().aboutToQuit.connect(self.close)

    def close(self):
        self.server.close()
        self.descriptor.unlink(missing_ok=True)

    def accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            sock.setReadBufferSize(MAX_REQUEST + 1)
            timer = QTimer(sock)
            timer.setSingleShot(True)
            timer.timeout.connect(sock.abort)
            timer.start(10000)
            sock.disconnected.connect(sock.deleteLater)
            sock.readyRead.connect(lambda s=sock, t=timer: self.receive(s, t))
            if sock.bytesAvailable():
                self.receive(sock, timer)

    def receive(self, sock, timer):
        if not timer.isActive():
            return
        if sock.bytesAvailable() > MAX_REQUEST:
            sock.abort()
            return
        if not sock.canReadLine():
            return
        timer.stop()
        try:
            request = json.loads(bytes(sock.readLine()).decode('utf-8'))
            if not isinstance(request, dict):
                raise ValueError('请求必须是 JSON 对象')
            json.dumps(request, allow_nan=False)
            response = dict(ok=True, **self.execute(request))
        except Exception as exc:
            response = dict(ok=False, error=str(exc) or type(exc).__name__)
        sock.write(json.dumps(response, ensure_ascii=True, separators=(',', ':'),
                              allow_nan=False).encode('ascii') + b'\n')
        sock.disconnectFromServer()

    def state(self):
        w = self.window
        s = w.session
        sig = (w._serial, s.revision if s else 0, w.scene_id, w.beat_id, w.action_id,
               tuple(sorted(w.picks.items())), s.saved_path if s else '')
        if sig != self.snapshot:
            self.generation += 1
            self.snapshot = sig
        return dict(version=f'{self.instance}-{self.generation}', pid=os.getpid(),
                    project=w.P.title if w.P else None, path=(s.saved_path or w.P.path) if s else None,
                    scene=w.scene_id, beat=w.beat_id, action=w.action_id, dirty=bool(s and s.dirty),
                    draft=bool(w._play_leave_why()) if s else False,
                    playing=w.playback.playing,
                    modal=bool(QApplication.activeModalWidget() or QApplication.activePopupWidget()),
                    undo=bool(s and s.undo_stack), redo=bool(s and s.redo_stack))

    @contextmanager
    def noninteractive(self):
        w = self.window
        previous = w.interactive
        w.interactive = False
        try:
            yield
        finally:
            w.interactive = previous

    def execute(self, req):
        w = self.window
        cmd = req.get('op')
        st = self.state()
        if cmd not in COMMANDS:
            raise ValueError('未知操作，可用操作：' + ', '.join(COMMANDS))
        if cmd == 'state':
            return dict(state=st, commands=COMMANDS)
        if cmd not in ('project.read', 'scene.read'):
            if req.get('version') != st['version']:
                raise ValueError('窗口状态已变化，请重新读取 state')
            if st['draft'] or st['modal'] or st['playing']:
                raise ValueError('请先处理未提交的草稿、对话框或进行中的试演')
        if cmd == 'project.open':
            if st['dirty']:
                raise ValueError('请先保存当前工程的修改')
            path = Path(req.get('path', ''))
            if not path.is_absolute() or not path.is_file() or path.suffix.lower() != '.json':
                raise ValueError('请提供工程 JSON 的绝对路径')
            with self.noninteractive():
                if not w.open_path(str(path)):
                    raise ValueError(w.st_msg.text())
            return dict(state=self.state())
        if not w.P:
            raise ValueError('窗口尚未打开工程')
        if cmd == 'project.read':
            return dict(state=st, project=w.P.data)
        sid = req.get('scene', w.scene_id)
        if not isinstance(sid, str) or sid not in w.P.scenes:
            raise ValueError('场景不存在')
        sc = w.P.scenes[sid]
        if cmd == 'scene.read':
            return dict(state=st, scene=sc)
        if cmd != 'select' and sid != w.scene_id:
            raise ValueError('请先用 select 选中要编辑的场景')
        bid = req.get('beat', None if cmd == 'select' else w.beat_id)
        if cmd in ('select', 'line.edit') and bid is not None:
            if not isinstance(bid, str) or w.P.beat(sc, bid) is None:
                raise ValueError('节拍不存在')
        if cmd == 'select':
            aid = req.get('action')
            if aid is not None:
                a, b = w.P.find_action(sc, aid)
                if not a or b['id'] != bid:
                    raise ValueError('动作不属于选中的节拍')
            w.select_scene(sid, bid, aid)
        elif cmd == 'line.edit':
            edits = {k:req[k] for k in ('speaker', 'text') if k in req}
            if not edits or not all(isinstance(v, str) for v in edits.values()):
                raise ValueError('请提供 text 或 speaker 字符串')
            if bid != w.beat_id:
                raise ValueError('请先选中要编辑的台词')
            changed, why = w.session.edit_line(sid, bid, **edits)
            if why:
                raise ValueError(why)
            if changed:
                w._after_edit(bid)
        elif cmd == 'scene.apply':
            candidate = req.get('value')
            if not isinstance(candidate, dict) or candidate.get('id') != sid:
                raise ValueError('value 必须是同一 ID 的完整场景')
            changed = w.session.replace_scene(sid, candidate, (w.beat_id, w.action_id), w._route_guard())
            if changed:
                w._after_edit(None)
        elif cmd in ('chapter.add', 'scene.add'):
            title = req.get('title')
            if not isinstance(title, str) or not title.strip():
                raise ValueError('请提供标题 title')
            chapter = w.P.chapter_of(sid)['id']
            out = {}
            if cmd == 'chapter.add':
                label = '新建章节'
                edit = ST.add_chapter(chapter, title, out, w.session.new_id)
            else:
                label = '新建场景'
                edit = ST.add_scene(chapter, sid, title, out)
            if not w._project_edit(label, edit, out):
                raise ValueError(w.session.refused or '无法提交结构修改')
        elif cmd in ('undo', 'redo'):
            if not st[cmd]:
                raise ValueError('没有可用的历史记录')
            getattr(w, cmd)()
        elif cmd == 'save_as':
            path = Path(req.get('path', ''))
            if (not path.is_absolute() or path.suffix.lower() != '.json' or os.path.lexists(path)
                    or not path.parent.is_dir() or w._is_protected(str(path))):
                raise ValueError('另存为需要已存在目录内的全新 JSON 绝对路径')
            # Reuse the normal PNG-aware save. An unattended request must never open dialogs.
            with self.noninteractive():
                if not w.save_as(str(path), writer=write_new):
                    raise ValueError(w.st_msg.text())
            return dict(state=self.state(), message=w.st_msg.text())
        elif cmd == 'save':
            path = w._quick_path()
            if not path or w._file_sig(path) != w._quick[2]:
                raise ValueError('请先用 save_as 另存为新文件；当前没有可安全写回的位置')
            with self.noninteractive():
                if not w.save_as(path, direct=True):
                    raise ValueError(w.st_msg.text())
            return dict(state=self.state(), message=w.st_msg.text())
        return dict(state=self.state())

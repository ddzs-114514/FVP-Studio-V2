"""Local launcher settings; game folders are read-only inputs."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

SCHEMA = 'fvp-gui-runtime-sources/1'
ARCHIVES = ('graph_bs.bin', 'graph.bin')
ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


def local_path(value, *, exists=False):
    raw = os.fspath(value).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    path = Path(raw)
    if not path.is_absolute() or raw.startswith(('\\\\', '//')):
        raise ValueError('请选择本机的完整文件夹路径，不支持相对路径或网络共享。')
    for part in (path, *path.parents):
        try:
            st = part.lstat()
        except FileNotFoundError:
            continue
        if part.is_symlink() or getattr(st, 'st_file_attributes', 0) & 0x400:
            raise ValueError('请选择实际文件夹，不要选择链接或联接目录。')
    try:
        return path.resolve(strict=exists)
    except FileNotFoundError as exc:
        raise ValueError('文件夹不存在，请检查路径或连接对应硬盘。') from exc


def overlaps(first, second):
    return first == second or first in second.parents or second in first.parents


def root_key(path):
    return os.path.normcase(str(path))


def atomic_json(path, document):
    """Replace a settings file only after its complete UTF-8 content is on disk."""
    payload = (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class GameSettings:
    def __init__(self, data_dir, *, references=()):
        self.directory = local_path(data_dir)
        self.path = self.directory / 'sources.json'
        self.references = tuple(Path(p) for p in references)

    @contextmanager
    def locked(self):
        # OS locks are released on process exit; a stale lock file is harmless.
        local_path(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / 'launcher.lock'
        local_path(path)
        with path.open('a+b') as stream:
            if stream.seek(0, 2) == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError('另一个启动窗口正在保存或启动，请稍后重试。') from exc
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    @staticmethod
    def read_document(path):
        local_path(path)
        if path.stat().st_size > 1024 * 1024:
            raise ValueError('游戏设置文件过大。')
        try:
            doc = json.loads(path.read_text(encoding='utf-8-sig'))
            if not isinstance(doc, dict) or doc.get('schema') != SCHEMA:
                raise ValueError('版本不正确')
            rows = doc['sources']
            if not isinstance(rows, list) or len(rows) > 64:
                raise ValueError('游戏列表不正确')
            seen = set()
            roots = set()
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError('游戏项目不正确')
                sid, name, root, archive = (row[k] for k in ('id', 'name', 'root', 'archive'))
                if not isinstance(sid, str) or not ID.fullmatch(sid) or sid in seen:
                    raise ValueError('游戏 ID 不正确或重复')
                if not isinstance(name, str) or not name.strip() or len(name) > 256:
                    raise ValueError('游戏名称不正确')
                if not isinstance(root, str) or not Path(root).is_absolute() or archive not in ARCHIVES:
                    raise ValueError('游戏路径或档案名称不正确')
                canonical = root_key(Path(root).resolve())
                if canonical in roots:
                    raise ValueError('同一游戏目录登记了两次')
                seen.add(sid)
                roots.add(canonical)
            return doc
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f'游戏设置无法读取：{path}\n{exc}。原文件未被覆盖。') from exc

    def document(self):
        local_path(self.path)
        if not self.path.exists():
            return dict(schema=SCHEMA, sources=[])
        return self.read_document(self.path)

    def folder(self, value, archive=None):
        path = local_path(value, exists=True)
        if not path.is_dir():
            raise ValueError('请选择游戏文件夹，不是 EXE 文件。')
        if overlaps(path, self.directory):
            raise ValueError('游戏目录不能包含 Studio 的 user_data，也不能放在 user_data 内。')
        names = (archive,) if archive else ARCHIVES
        found = next((n for n in names if (path / n).is_file()), None)
        if not found:
            raise ValueError('文件夹内没有 graph_bs.bin 或 graph.bin，请选择游戏实际安装目录。')
        local_path(path / found, exists=True)
        return path, found

    def list_games(self):
        result = []
        for row in self.document()['sources']:
            try:
                self.folder(row['root'], row['archive'])
                available = True
            except (ValueError, OSError):
                available = False
            result.append(dict(row, available=available))
        return result

    def _known_registration(self, root):
        # Reuse an existing project's ID only for the exact folder selected by
        # the user. Never silently register the developer's other game paths.
        for reference in self.references:
            try:
                for row in self.read_document(reference)['sources']:
                    if root_key(Path(row['root']).resolve()) == root_key(root):
                        return dict(row)
            except (ValueError, OSError):
                continue
        return {}

    def _write(self, doc, old):
        local_path(self.path)
        backup = self.directory / 'sources.previous.json'
        local_path(backup)
        if self.path.exists():
            atomic_json(backup, old)
        atomic_json(self.path, doc)

    def save_game(self, folder, name='', source_id=None):
        root, archive = self.folder(folder)
        name = name.strip() or root.name
        if not name or len(name) > 256:
            raise ValueError('游戏名称请保持在 1 至 256 个字以内。')
        with self.locked():
            old = self.document()
            rows = old['sources']
            if source_id is not None and not any(r['id'] == source_id for r in rows):
                raise ValueError('这项游戏登记已不存在，请重新打开管理列表。')
            if any(root_key(Path(r['root']).resolve()) == root_key(root) and r['id'] != source_id for r in rows):
                raise ValueError('这个游戏目录已经登记，不需要重复添加。')
            if source_id is None and len(rows) >= 64:
                raise ValueError('最多可登记 64 个游戏。')
            row = next((dict(r) for r in rows if r['id'] == source_id), None)
            row = row if row is not None else self._known_registration(root)
            sid = source_id or row.get('id') or ('g_' + hashlib.sha256(root_key(root).encode('utf-8')).hexdigest()[:16])
            if source_id is None and any(r['id'] == sid for r in rows):
                sid = 'g_' + hashlib.sha256(root_key(root).encode('utf-8')).hexdigest()[:24]
            row.update(id=sid, name=name, root=str(root), archive=archive)
            updated = [row if r['id'] == source_id else r for r in rows]
            if source_id is None:
                updated.append(row)
            self._write(dict(old, sources=updated), old)
        return dict(row, available=True)

    def remove_game(self, source_id):
        with self.locked():
            old = self.document()
            rows = [r for r in old['sources'] if r['id'] != source_id]
            if len(rows) == len(old['sources']):
                raise ValueError('这项游戏登记已不存在。')
            self._write(dict(old, sources=rows), old)

    def validated_sources(self):
        from .gui_runtime import load_sources
        rows = self.document()['sources']
        if not rows:
            raise ValueError('请先添加一个游戏目录。')
        for row in rows:
            try:
                self.folder(row['root'], row['archive'])
            except (OSError, ValueError) as exc:
                raise ValueError(f'“{row["name"]}”暂不可用：{exc}\n可在「管理游戏」中修改路径。') from exc
        return load_sources(self.path)

    def digest(self):
        raw = json.dumps(self.document(), sort_keys=True, ensure_ascii=False).encode('utf-8')
        return hashlib.sha256(raw).hexdigest()

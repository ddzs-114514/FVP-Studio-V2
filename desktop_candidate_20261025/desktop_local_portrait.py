# -*- coding: utf-8 -*-
"""第三十四阶段 PNG：本地 PNG 立绘（工程 body.local，后端契约 fvp-local-portrait/1）的导入、托管文件与表情引用。

・只接静态 8 位 RGBA PNG（≤32 MiB、≤2400 万像素；一组 ≤64 表情、≤4800 万像素）。同一身体的表情共用一张画布：
  尺寸相同直接用原文件；不同尺寸按「底边居中 / 左上 / 手动偏移」只在四周补透明边（逐行复制像素，不缩放、不重采样）。
  建成后画布固定：追加 / 替换的图放不进既有画布＝另建身体。
・托管文件＝<工程目录>/fvp_assets/portrait/<asset>/<完整 SHA-256>.png。导入时先复制进本次会话的暂存目录（不写打开的工程目录、
  不改用户原图）；另存时把当前工程与撤销记录用到的文件放到新工程目录，再原子写工程 JSON。替换图＝新文件；旧文件不清理。
・表情号＝frames 的顺序。改名 / 排序 / 设默认 / 替换 / 删除在一条撤销记录里改写全工程对这个身体的表情引用：
  初始角色、换装（swap.p.expr）、表情动作，含没展开的分支；分支汇合后同一动作可能属于不同身体、而且序号会变＝不改写，说明原因。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import struct
import tempfile
from collections import Counter

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSaveFile
from PySide6.QtGui import QImage

import desktop_model as M

PNG_SIG = b'\x89PNG\r\n\x1a\n'
ALIGN = (('bottom', '底边居中'), ('topleft', '左上对齐'), ('manual', '手动偏移'))
DEF_SRC = {'height': 600, 'bottomY': 720, 'depth': 1800}
REL = ('fvp_assets', 'portrait')
FILE_RE = re.compile(r'[0-9a-f]{64}\.png')


# ---------------------------------------------------------------- PNG
def png_head(data):
    """只读 PNG 头：({'w', 'h'}, '') 或 (None, 原因)。颜色类型 6＋位深 8＝RGBA8；有 acTL＝动画 PNG，不接。"""
    if len(data) < M.LP_MIN_BYTES or data[:8] != PNG_SIG:
        return None, '不是 PNG 文件'
    if len(data) > M.LP_MAX_BYTES:
        return None, '文件超过 32 MiB'
    ln, typ = struct.unpack('>I4s', data[8:16])
    if typ != b'IHDR' or ln != 13:
        return None, 'PNG 头不完整'
    w, h, depth, ctype = struct.unpack('>IIBB', data[16:26])
    if not (1 <= w <= M.LP_SIDE_MAX and 1 <= h <= M.LP_SIDE_MAX):
        return None, '图像尺寸无效'
    if w * h > M.LP_MAX_PIXELS:
        return None, f'{w}×{h} 超过 2400 万像素'
    if ctype != 6 or depth != 8:
        return None, f'不是 8 位 RGBA（颜色类型 {ctype}、位深 {depth}）：请先存成带透明通道的 32 位 PNG'
    pos = 8
    while pos + 8 <= len(data):
        ln, typ = struct.unpack('>I4s', data[pos:pos + 8])
        if typ == b'acTL':
            return None, '动画 PNG 不支持'
        if typ in (b'IDAT', b'IEND'):
            break
        pos += 12 + ln
    return {'w': w, 'h': h}, ''


def read_png(path):
    """读一张作者选的 PNG（只读）：(bytes, head, '') 或 (None, None, 原因)。"""
    try:
        if os.path.getsize(path) > M.LP_MAX_BYTES:
            return None, None, '文件超过 32 MiB'
        with open(path, 'rb') as f:
            data = f.read()
    except OSError as e:
        return None, None, f'读不到文件（{e.strerror or e}）'
    head, why = png_head(data)
    return (data, head, '') if head else (None, None, why)


def place(items, align, canvas=None):
    """items＝[{'name', 'w', 'h', 'ox', 'oy'}]（手动时用 ox / oy）；canvas＝既有画布 (W, H)（追加 / 替换时固定）或 None。
    返回 (画布 (W, H), [(ox, oy)], 原因)。只补透明边，不缩放。"""
    if not items:
        return None, [], '没有选择 PNG'
    if align == 'manual':
        offs = [(int(it.get('ox') or 0), int(it.get('oy') or 0)) for it in items]
        if any(o[0] < 0 or o[1] < 0 for o in offs):
            return None, [], '手动偏移不能是负数（只能在右边 / 下边以外补透明边）'
        W = canvas[0] if canvas else max(o[0] + it['w'] for o, it in zip(offs, items))
        H = canvas[1] if canvas else max(o[1] + it['h'] for o, it in zip(offs, items))
    else:
        W = canvas[0] if canvas else max(it['w'] for it in items)
        H = canvas[1] if canvas else max(it['h'] for it in items)
        offs = [((W - it['w']) // 2, H - it['h']) if align == 'bottom' else (0, 0) for it in items]
    for (ox, oy), it in zip(offs, items):
        if ox < 0 or oy < 0 or ox + it['w'] > W or oy + it['h'] > H:
            return None, [], (f'「{it["name"]}」{it["w"]}×{it["h"]} 放不进既有画布 {W}×{H}：画布建成后固定，请另建身体'
                              if canvas else f'「{it["name"]}」超出画布')
    if W * H > M.LP_MAX_PIXELS:
        return None, [], f'对齐后的画布 {W}×{H} 超过 2400 万像素'
    return (W, H), offs, ''


def padded_png(data, head, canvas, off):
    """补透明边到整组画布：同尺寸＝原文件不动；否则逐行复制 RGBA 字节（不缩放、不预乘）再存 PNG。返回 (bytes, 原因)。"""
    if (head['w'], head['h']) == tuple(canvas) and tuple(off) == (0, 0):
        return bytes(data), ''
    src = QImage.fromData(QByteArray(bytes(data)), 'PNG')
    if src.isNull() or (src.width(), src.height()) != (head['w'], head['h']):
        return None, 'PNG 解码失败'
    src = src.convertToFormat(QImage.Format.Format_RGBA8888)
    dst = QImage(canvas[0], canvas[1], QImage.Format.Format_RGBA8888)
    dst.fill(0)
    sb, db = src.constBits(), dst.bits()
    sl, dl, n = src.bytesPerLine(), dst.bytesPerLine(), head['w'] * 4
    for y in range(head['h']):
        d0 = (off[1] + y) * dl + off[0] * 4
        db[d0:d0 + n] = sb[y * sl:y * sl + n]
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not dst.save(buf, 'PNG'):
        return None, 'PNG 写出失败'
    out = bytes(buf.data())
    h2, why = png_head(out)
    if not h2 or (h2['w'], h2['h']) != tuple(canvas):
        return None, f'补边后的 PNG 不符合要求（{why or "尺寸不一致"}）'
    return out, ''


# ---------------------------------------------------------------- 托管文件
def _atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = QSaveFile(path)
    f.setDirectWriteFallback(False)
    if not f.open(QIODevice.OpenModeFlag.WriteOnly):
        return f.errorString() or '无法写入'
    if f.write(data) != len(data):
        err = f.errorString()
        f.cancelWriting()
        f.commit()
        return err or '写入不完整'
    return '' if f.commit() else (f.errorString() or '提交失败')


STAGE_PREFIX = 'fvp_png_session_'
_REPARSE = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


def _norm(p):
    return os.path.normcase(os.path.abspath(p))


def _lstat(p):
    try:
        return os.lstat(p)
    except (OSError, ValueError):
        return None


def _reparse(st):
    """符号链接或 Windows 的连接点 / 其他重解析点。"""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) & _REPARSE)


def _plain_dir(p):
    st = _lstat(p)
    return st is not None and stat.S_ISDIR(st.st_mode) and not _reparse(st)


def _fstate(p):
    """普通文件的轻量状态（lstat：卷 / 文件号、大小、修改时间；不读内容）；不是普通文件或是链接＝None。"""
    st = _lstat(p)
    if st is None or not stat.S_ISREG(st.st_mode) or _reparse(st):
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _ls(p):
    with os.scandir(p) as it:
        return [(e.name, e.path) for e in it]


def frame_label(b, i):
    f = M.local_frame(b, i)
    return f'{b.get("label") or b.get("id")} · 表情 #{i}「{f["name"] if f else "?"}」'


class AssetStore:
    """本地 PNG 的托管文件：本次会话的暂存目录（导入即复制到这里）＋已知工程目录（打开 / 另存过的位置，只读查找）。
    托管文件不可变：同名＝同内容。已有的文件第一次采用时核对一次大小与摘要，记下（摘要, 大小, 修改时间）；
    文件状态没变就不再读；内容不符＝冲突，不覆盖。预览读取不算摘要。
    关闭时（close）只在确认安全时删除本实例自己 mkdtemp 建的那一个暂存目录，否则保留（见 close）。"""

    def __init__(self):
        self._stage, self.stage_parent = None, None     # stage_parent：暂存目录建在哪里（None＝系统临时目录）
        self.roots = []
        self._seen = {}          # 规范化路径 → (sha256, size, mtime_ns)：已核对过内容的文件
        self._made = None        # 本实例建的暂存目录：{path, parent, real, id}（建好时记下，删除前逐项核对）
        self._staged = {}        # (asset, file) → 放进暂存时的文件状态 _fstate（卷 / 文件号、大小、mtime_ns；取不到＝None，关闭时保留）
        self._placed = {}        # (asset, file) → {规范化目标路径: (工程目录, 文件状态)}：ensure 已核实放好的位置
        self.kept_stage = ''     # 关闭时没有删除的暂存目录（供回执）

    def _stat(self, p):
        try:
            st = os.stat(p)
        except OSError:
            return None
        return st.st_size, st.st_mtime_ns

    def _accept(self, p, size, sha, data=None):
        """已有文件能否当作 (size, sha) 采用：'ok' / 'absent' / 'conflict'。第一次（或文件状态变了）核对一次内容。"""
        st = self._stat(p)
        if st is None or not os.path.isfile(p):
            return 'absent'
        key = os.path.normcase(os.path.abspath(p))
        if st[0] != size:                 # 缓存命中也先核对要求的大小（不重算摘要）
            return 'conflict'
        if self._seen.get(key) == (sha, *st):
            return 'ok'
        try:
            if data is None:
                with open(p, 'rb') as f:
                    data = f.read(size + 1)
        except OSError:
            return 'conflict'
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            return 'conflict'
        self._seen[key] = (sha, *st)
        return 'ok'

    def _write_new(self, p, data, sha):
        """只在文件不存在时写（原子写入）；写完记下状态。返回原因或 ''。"""
        why = _atomic(p, data)
        if not why:
            st = self._stat(p)
            if st:
                self._seen[os.path.normcase(os.path.abspath(p))] = (sha, *st)
        return why

    @staticmethod
    def rel_ok(asset, file):
        return M.full(M.LP_ASSET_RE, asset) and M.full(FILE_RE, file)

    @staticmethod
    def path_in(root, asset, file):
        return os.path.join(root, *REL, asset, file)

    def staging(self):
        if self._stage is None:
            p = os.path.abspath(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=self.stage_parent))
            self._stage = p
            st = _lstat(p)
            self._made = {'path': p, 'parent': _norm(os.path.dirname(p)), 'real': _norm(os.path.realpath(p)),
                          'id': (st.st_dev, st.st_ino) if st else None}
        return self._stage

    def add_root(self, d):
        d = os.path.abspath(d) if d else ''
        if d and d not in self.roots:
            self.roots.insert(0, d)

    def find(self, asset, file):
        if not self.rel_ok(asset, file):
            return None
        for r in ([self._stage] if self._stage else []) + self.roots:
            p = self.path_in(r, asset, file)
            if os.path.isfile(p):
                return p
        return None

    def put(self, asset, data):
        """写进会话暂存（内容寻址：同内容不重复写）。返回 (frame 字段 {file, size, sha256}, 原因)。导入时算一次摘要。
        暂存里已有同名文件但内容不同＝冲突，不覆盖。"""
        sha = hashlib.sha256(data).hexdigest()
        file = sha + '.png'
        if not self.rel_ok(asset, file):
            return None, '托管标识无效'
        p = self.path_in(self.staging(), asset, file)
        st = self._accept(p, len(data), sha)
        if st == 'conflict':
            return None, f'托管文件冲突：已有同名文件 {file[:12]}… 内容不同，没有覆盖'
        if st == 'absent':
            why = self._write_new(p, data, sha)
            if why:
                return None, f'暂存失败：{why}'
        self._staged[(asset, file)] = _fstate(p)   # 记下此刻的完整轻量状态；关闭时状态不同（哪怕同长度改写）就保留
        return {'file': file, 'size': len(data), 'sha256': sha}, ''

    def ensure(self, root, refs):
        """把 refs（{(asset, file): (size, sha256, 说明)}）放到 root/fvp_assets/portrait/ 下。目标已有：核对一次（之后按文件状态），
        相同＝不动，不同＝冲突（不覆盖）；没有：从暂存 / 已知工程目录里核对过的同一份复制。返回 ([((asset, file), 种类 missing / conflict / error, 说明)], 复制数)。"""
        bad, copied = [], 0
        for (asset, file), (size, sha, label) in sorted(refs.items(), key=lambda kv: kv[0]):
            if not self.rel_ok(asset, file) or not M.is_int(size) or not M.full(M.NS_SHA_RE, sha) or file != sha + '.png':
                bad.append(((asset, file), 'error', f'{label}（文件记录无效）'))
                continue
            dst = self.path_in(root, asset, file)
            st = self._accept(dst, size, sha)
            if st == 'ok':
                self._mark_placed(root, asset, file, dst)
                continue
            if st == 'conflict':
                bad.append(((asset, file), 'conflict', f'{label}（目标位置已有同名文件但内容不同，没有覆盖）'))
                continue
            data = None
            for r in ([self._stage] if self._stage else []) + self.roots:
                src = self.path_in(r, asset, file)
                if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)) or not os.path.isfile(src):
                    continue
                try:
                    with open(src, 'rb') as f:
                        buf = f.read(size + 1)
                except OSError:
                    continue
                if self._accept(src, size, sha, buf) == 'ok':
                    data = buf
                    break
            if data is None:
                bad.append(((asset, file), 'missing', f'{label}（找不到内容一致的 {file[:12]}…）'))
                continue
            why = self._write_new(dst, data, sha)
            if why:
                bad.append(((asset, file), 'error', f'{label}（写入失败：{why}）'))
                continue
            self._mark_placed(root, asset, file, dst)
            copied += 1
        return bad, copied

    def _mark_placed(self, root, asset, file, dst):
        """记下 dst 已核实是这份内容（ensure 刚核对或写好）与此刻的文件状态；关闭时只比文件状态，不重算摘要。"""
        fs = _fstate(dst)
        if fs is not None:
            self._placed.setdefault((asset, file), {})[_norm(dst)] = (os.path.abspath(root), fs)

    def _kept_elsewhere(self, key, stage_real):
        """key 这个暂存 PNG 是否已放在暂存之外、而且另存 / 打开过的工程目录里，并且文件状态与核实时相同。"""
        roots = {_norm(r) for r in self.roots}
        for dst, (root, fs) in (self._placed.get(key) or {}).items():
            if _norm(root) not in roots:
                continue
            real = _norm(os.path.realpath(dst))
            if real == stage_real or real.startswith(stage_real + os.sep) or _fstate(dst) != fs:
                continue
            return True
        return False

    def _stage_plan(self, p):
        """暂存目录 p 能否删除：('', (文件, 目录)) ＝可以；否则 (原因, None)。只看本实例建的那一个目录、逐项核对；
        不扫描系统临时目录，也不碰别的会话留下的目录。"""
        m = self._made
        if not m or p != m['path']:
            return '暂存目录不是本次建的那一个', None
        if _norm(os.path.dirname(os.path.abspath(p))) != m['parent'] or not os.path.basename(p).startswith(STAGE_PREFIX):
            return '暂存目录的位置变了', None
        st = _lstat(p)
        if st is None or not stat.S_ISDIR(st.st_mode) or _reparse(st) or m['id'] is None or (st.st_dev, st.st_ino) != m['id']:
            return '暂存目录已被替换、改成链接或不存在', None
        real = _norm(os.path.realpath(p))
        if real != m['real']:
            return '暂存目录的实际位置变了', None
        files, dirs = [], []
        try:                                               # 只允许 fvp_assets/portrait/<asset>/<sha>.png
            for n1, p1 in _ls(p):
                if n1 != REL[0] or not _plain_dir(p1):
                    return f'暂存目录里有不认识的项目「{n1[:24]}」', None
                dirs.append(p1)
                for n2, p2 in _ls(p1):
                    if n2 != REL[1] or not _plain_dir(p2):
                        return f'暂存目录里有不认识的项目「{n2[:24]}」', None
                    dirs.append(p2)
                    for n3, p3 in _ls(p2):
                        if not M.full(M.LP_ASSET_RE, n3) or not _plain_dir(p3):
                            return f'暂存目录里有不认识的项目「{n3[:24]}」', None
                        dirs.append(p3)
                        for n4, p4 in _ls(p3):
                            key, fs = (n3, n4), _fstate(p4)    # 普通文件、非链接；与放进暂存时的状态完全相同
                            if key not in self._staged or fs is None or fs != self._staged[key]:
                                return f'暂存目录里有不认识或变了的文件「{n4[:24]}」', None
                            files.append((key, p4))
        except OSError as e:
            return f'读不到暂存目录（{type(e).__name__}）', None
        if {k for k, _f in files} != set(self._staged):
            return '暂存目录里的文件与本次放进去的不一致', None
        for key, _f in files:
            if not self._kept_elsewhere(key, real):
                return f'有暂存的 PNG 还没有核实放进已保存的工程目录（{key[1][:12]}…）', None
        return '', (files, dirs)

    def close(self, hold=''):
        """窗口关闭：不再使用暂存目录。hold＝调用方关闭前记下的保留原因（未保存的修改、导出中、PNG 准备中、本地读取未完）。
        没有保留原因，暂存里的每个 PNG 文件状态（卷 / 文件号、大小、mtime_ns）都与放进暂存时相同，
        且都已核实在暂存之外、另存 / 打开过的工程目录里（文件状态与核实时相同），
        才删除本实例 mkdtemp 建的那一个暂存目录：逐个删文件（删每个之前再比一次状态，变了就停下保留）、再删空目录，
        不递归强删、不跟随链接、不读内容；别的情况都保留，路径留在 kept_stage。工程目录的 fvp_assets 与用户原图从不删除。
        返回 (是否已删除, 暂存目录或 '', 说明)。"""
        p, self._stage = self._stage, None
        if not p:
            return True, '', '本次没有建暂存目录'
        why, plan = (hold, None) if hold else self._stage_plan(p)
        if why:
            self.kept_stage = p
            return False, p, f'暂存目录保留：{why}'
        files, dirs = plan
        done = 0
        try:
            for key, fp in files:
                fs = _fstate(fp)
                if fs is None or fs != self._staged.get(key):   # 核对之后又变了：不删它，暂存目录保留
                    self.kept_stage = p
                    head = '暂存目录没有删完' if done else '暂存目录保留'
                    return False, p, f'{head}：暂存的 PNG 在核对后变了（{key[1][:12]}…），剩下的保留'
                os.remove(fp)
                done += 1
            for d in reversed(dirs):
                os.rmdir(d)                                # 只删空目录：意外多出来的东西会让这里失败而保留
            os.rmdir(p)
        except OSError as e:
            self.kept_stage = p
            return False, p, f'暂存目录没有删完（{type(e).__name__}），剩下的保留'
        self._made, self._staged = None, {}
        return True, p, '已删除本次会话的暂存目录'


def refs_of(datas):
    """几份工程数据（当前＋撤销 / 重做记录）里本地身体用到的托管文件：{(asset, file): (size, sha256, 说明)}。"""
    out = {}
    for d in datas:
        for c in (d.get('cast') if M.is_obj(d) and isinstance(d.get('cast'), list) else []):
            for b in (c.get('bodies') if M.is_obj(c) and isinstance(c.get('bodies'), list) else []):
                if not M.is_local(b) or not isinstance(b['local'].get('frames'), list):
                    continue
                for i, f in enumerate(b['local']['frames']):
                    if M.is_obj(f) and M.is_str(f.get('file')):
                        out.setdefault((b['local'].get('asset'), f['file']), (f.get('size'), f.get('sha256'), frame_label(b, i)))
    return out


def history_datas(session):
    """撤销 / 重做记录里的整份工程快照（场景快照不含角色，不用看；'part' 记录只有工程设置 / 章节几个顶层键、
    不含角色，前后的角色与相邻记录 / 当前工程相同，也不用看）。"""
    out = []
    for e in list(session.undo_stack) + list(session.redo_stack):
        if e.get('project'):
            out += [e['before'], e['after']]
    return out


# ---------------------------------------------------------------- 新身体 / 角色
def new_asset_id():
    return 'lp_' + secrets.token_hex(8)


def make_body(bid, label, asset, canvas, frames, src):
    return {'id': bid, 'label': M.trunc(label, 24) or bid, 'res': '本地 PNG', 'game': M.LP_GAME, 'archive': '',
            'exprs': len(frames), 'ev': M.LP_EV, 'src': {'height': src['height'], 'bottomY': src['bottomY'], 'depth': src['depth']},
            'local': {'schema': M.LP_SCHEMA, 'asset': asset, 'rev': 1, 'canvas': {'width': canvas[0], 'height': canvas[1]},
                      'anchor': 'bottom-center', 'frames': [dict(f) for f in frames]}}


def add_body_fn(owner, char_name, body, new_id, colors):
    """fn(data)：owner＝已有角色 ID（None＝新建角色 char_name）。"""
    def fn(d):
        if owner:
            c = next((x for x in d['cast'] if x['id'] == owner), None)
            if c is None:
                return False
        else:
            c = {'id': new_id('c'), 'name': M.trunc(char_name, 16) or '新角色', 'color': colors[len(d['cast']) % len(colors)],
                 'hair': '#3a3440', 'eye': '#555555', 'long': False, 'bodies': []}
            d['cast'].append(c)
        c['bodies'].append(body)
    return fn


# ---------------------------------------------------------------- 表情引用（全工程，含没展开的分支）
def walk_refs(d, visit):
    """visit(holder, 可能的身体集合, 位置说明)：holder['expr'] 是表情号。按节拍顺序走每个场景（所有分支选项都走），
    换装之后这个演员的身体＝换装的身体；分支汇合后取各分支的并集。"""
    for sid, sc in (d.get('scenes') or {}).items():
        if not M.is_obj(sc):
            continue
        nm = sc.get('title') or sc.get('name') or sid
        acts = {a['key']: a for a in sc.get('actors') or [] if M.is_obj(a) and M.is_str(a.get('key'))}
        st = {k: frozenset([a.get('body')]) for k, a in acts.items()}
        for k, a in acts.items():
            visit(a, st[k], f'「{nm}」初始角色 {k}')

        def run(beats, st):
            for b in beats:
                if not M.is_obj(b):
                    continue
                xs = [a for a in b.get('actions') or [] if M.is_obj(a) and M.is_obj(a.get('p')) and a.get('target') in st]
                for a in xs:
                    if a.get('type') == 'swap':
                        st = dict(st)
                        st[a['target']] = frozenset([a['p'].get('body')])
                        if 'expr' in a['p']:
                            visit(a['p'], st[a['target']], f'「{nm}」节拍 {b.get("id")} 换装')
                for a in xs:
                    if a.get('type') == 'expr':
                        visit(a['p'], st[a['target']], f'「{nm}」节拍 {b.get("id")} 表情动作')
                if M.is_track_choice(b):
                    outs = [run(o['beats'], dict(st)) for o in b['options']]
                    st = {k: frozenset().union(*(o[k] for o in outs)) for k in st}
            return st
        run(sc.get('beats') or [], st)


def ref_counts(d, bid):
    """这个身体每个表情号被引用的次数（含分支里身体不确定的）。"""
    n = Counter()
    walk_refs(d, lambda h, bodies, _w: bid in bodies and M.is_int(h.get('expr')) and n.update([h['expr']]))
    return n


def remap_problem(d, bid, old_to_new):
    """改写前检查：分支汇合后同一处可能属于别的身体、而序号要变＝不能自动改写。返回原因或 ''。"""
    bad = []

    def visit(h, bodies, where):
        v = h.get('expr')
        if bid in bodies and len(bodies) > 1 and M.is_int(v) and old_to_new.get(v, v) != v:
            bad.append(where)
    walk_refs(d, visit)
    return (f'{bad[0]}在不同分支下可能是别的身体，表情号无法自动改写（共 {len(bad)} 处）：请先把那处的换装 / 表情理顺'
            if bad else '')


def edit_frames_fn(bid, frames, old_to_new):
    """fn(data)：身体 bid 的表情帧换成 frames（有序），全工程引用按 old_to_new（旧序号 → 新序号）改写；
    帧的文件 / 顺序变了 rev＋1（只改名不加）。"""
    def fn(d):
        b = next((x for c in d['cast'] for x in c['bodies'] if x['id'] == bid), None)
        if not M.is_local(b) or not frames:
            return False
        old = [(f.get('file'), f.get('size')) for f in b['local']['frames']]
        new = [(f['file'], f['size']) for f in frames]
        if remap_problem(d, bid, old_to_new):
            return False

        def visit(h, bodies, _w):
            v = h.get('expr')
            if bodies == frozenset([bid]) and M.is_int(v) and v in old_to_new:
                h['expr'] = old_to_new[v]
        walk_refs(d, visit)
        b['local']['frames'] = [{k: f[k] for k in M.LP_FRAME_KEYS} for f in frames]
        b['exprs'] = len(frames)
        if old != new:
            b['local']['rev'] = (b['local']['rev'] if M.is_int(b['local'].get('rev')) else 0) + 1
    return fn

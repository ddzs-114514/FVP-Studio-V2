# -*- coding: utf-8 -*-
"""第二十二阶段：声音试听（只在作者点「试听」时发声）。

・只读同源 GET audio?source&archive&resource&sha256（后端声明 capabilities.audio_playback 时；同现行 Studio 的 apUrl）。
  固定 http://127.0.0.1:端口；不用代理、不跟重定向；回应不超过登记的大小，状态 / 长度 / 类型 / ETag 都要与登记一致
  （资源身份由请求里的 sha256 交给后端核对；客户端不再整段重算指纹）。
・播放用 Windows 自带的 winsound。这台电脑已有 ffmpeg（PATH）时，先在后台把声音转成 16 位 PCM 的临时 WAV（OGG / MP3 / FLAC 必须）；
  没有 ffmpeg 时只能试听 WAV。不安装软件、不开别的窗口，写临时文件在后台线程里做，界面不等。
・一次只放一段：新的试听、换素材、关窗、换工程都先停下；过时的读取 / 转换结果不采用。临时文件停下就删，程序结束时删整个临时目录。
・不改工程，不进撤销记录。
"""
from __future__ import annotations

import itertools
import os
import shutil
import tempfile
import threading
import wave
from urllib.parse import quote

from PySide6.QtCore import QByteArray, QObject, QProcess, QTimer, QUrl, Signal
from PySide6.QtWidgets import QHBoxLayout, QWidget
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

import desktop_assets as DA
import desktop_model as M
from desktop_theme import CrystalButton, make_label

try:
    import winsound
except ImportError:          # 不是 Windows：试听不可用（写明原因）
    winsound = None

PLAY_MAX_BYTES = 134217728       # 与本地声音导入的上限相同
FETCH_TIMEOUT_MS, DECODE_TIMEOUT_MS = 60000, 60000
DECODE_MAX_S = 600               # 试听最多转换前 10 分钟（临时 WAV 不会过大）
STATE_TEXT = {'loading': '正在读取…', 'decoding': '正在准备…', 'playing': '正在试听'}
_PV = None                       # 主窗口安装的唯一试听器（install）
_TOKENS = itertools.count(1)


def play_caps(h):
    c = h.get('capabilities') if M.is_obj(h) else None
    return M.is_obj(c) and c.get('audio_playback') is True


def def_key(d):
    return tuple(d.get(k) for k in ('source', 'archive', 'resource', 'sha256')) if M.is_obj(d) else None


def install(pv):
    global _PV
    _PV = pv


def player():
    return _PV


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


class AudioPreview(QObject):
    """唯一的试听器（主窗口持有）。owner＝哪个按钮在用（整数记号）；状态：'' / loading / decoding / playing / error。"""
    changed = Signal()
    _ready = Signal(int, str, str)       # 后台线程 → 界面线程：世代、临时文件、原因

    def __init__(self, port=DA.DEFAULT_PORT, parent=None):
        super().__init__(parent)
        self.port = port if DA.valid_port(port) else DA.DEFAULT_PORT
        self.playable = lambda: False    # 主窗口提供：当前后端是否声明 audio_playback
        self.owner = self.key = None
        self.state = self.why = ''
        self._gen, self._closed, self._d = 0, False, None
        self._nam = self._reply = self._proc = None
        self._buf, self._abort_why, self._files, self._dir = bytearray(), '', [], ''
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timeout)
        self._end = QTimer(self)
        self._end.setSingleShot(True)
        self._end.timeout.connect(lambda: self.stop())
        self._ready.connect(self._on_ready)

    # ---- 对外
    def status(self, owner):
        return (self.state, self.why) if owner is not None and owner == self.owner else ('', '')

    def toggle(self, owner, d):
        if owner == self.owner and self.key == def_key(d) and self.state in STATE_TEXT:
            self.stop()
        else:
            self.play(owner, d)

    def play(self, owner, d):
        self.stop()
        if self._closed:
            return
        self.owner, self.key = owner, def_key(d)
        why = ''
        if not self.playable():
            why = '当前后端不支持试听'
        elif winsound is None:
            why = '这台电脑不能试听（不是 Windows）'
        elif not M.is_obj(d) or M.au_def_problem(d):
            why = '这段声音的登记不完整'
        elif d['size'] > PLAY_MAX_BYTES:
            why = '文件太大，不能试听'
        elif d['format'] != 'wav' and not shutil.which('ffmpeg'):
            why = f'试听 {d["format"].upper()} 需要这台电脑上的 ffmpeg（没有找到）'
        if why:
            return self._set('error', why)
        self._gen += 1
        gen, self._d = self._gen, dict(d)
        q = '&'.join(f'{k}={quote(str(d[k]), safe="")}' for k in ('source', 'archive', 'resource', 'sha256'))
        url = QUrl.fromEncoded(QByteArray(f'http://{DA.HOST}:{self.port}{DA.API_PATH}audio?{q}'.encode('ascii')),
                               QUrl.ParsingMode.StrictMode)
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req = QNetworkRequest(url)
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(DA.IDLE_TIMEOUT_MS)
        req.setRawHeader(b'Accept', d['mime'].encode('ascii', 'replace'))
        self._buf, self._abort_why = bytearray(), ''
        r = self._reply = self._nam.get(req)
        r.readyRead.connect(lambda: self._on_data(r, gen))
        r.finished.connect(lambda: self._on_done(r, gen))
        self._timer.start(FETCH_TIMEOUT_MS)
        self._set('loading')

    def stop(self, owner=None):
        """停下（owner 给了时只停这个按钮的）。正在读的中止、正在转的结束、正在放的停掉，临时文件删除。"""
        if owner is not None and owner != self.owner:
            return
        self._gen += 1
        self._timer.stop()
        self._end.stop()
        r, self._reply = self._reply, None
        if r is not None:
            r.abort()
        p, self._proc = self._proc, None
        if p is not None:
            p.finished.connect(p.deleteLater)
            p.kill()
        if self.state == 'playing' and winsound is not None:
            try:
                winsound.PlaySound(None, 0)
            except RuntimeError:
                pass
        for f in self._files:
            _rm(f)
        self._files = []
        was = bool(self.owner or self.state)
        self.owner = self.key = self._d = None
        self.state = self.why = ''
        if was:
            self.changed.emit()

    def close(self):
        """主窗口关闭：停下并删除整个临时目录；之后不再试听。"""
        self.stop()
        self._closed = True
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    # ---- 内部
    def _set(self, state, why=''):
        self.state, self.why = state, why
        if state == 'error':
            self._timer.stop()
            for f in self._files:
                _rm(f)
            self._files = []
        self.changed.emit()

    def _tmp(self):
        if not self._dir:
            self._dir = tempfile.mkdtemp(prefix='fvp_desktop_listen_')
        return self._dir

    def _timeout(self):
        if self.state == 'loading' and self._reply is not None:
            self._abort_why = '读取超时'
            self._reply.abort()
        elif self.state == 'decoding':
            p, self._proc = self._proc, None
            self._gen += 1
            if p is not None:
                p.finished.connect(p.deleteLater)
                p.kill()
            self._set('error', '准备声音超时')

    def _on_data(self, r, gen):
        if gen != self._gen or self._abort_why:
            return
        self._buf += bytes(r.readAll().data())
        if len(self._buf) > self._d['size']:
            self._abort_why = '回应大于登记的大小'
            r.abort()

    def _on_done(self, r, gen):
        r.deleteLater()
        if gen != self._gen or self._closed:
            return
        self._reply = None
        self._timer.stop()
        d = self._d
        why = self._abort_why
        if not why:
            self._buf += bytes(r.readAll().data())
            status = r.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if not isinstance(status, int):
                refused = r.error() == QNetworkReply.NetworkError.ConnectionRefusedError
                why = f'无法连接本机后端（{DA.HOST}:{self.port}）' if refused else '读取失败'
            elif status != 200:
                why = DA.error_text(status, self._buf)
            elif len(self._buf) != d['size']:
                why = '声音大小与登记不一致'
            elif not str(r.header(QNetworkRequest.KnownHeaders.ContentTypeHeader) or '').lower().startswith(d['mime'].lower()):
                why = '回应的声音类型与登记不一致'
            else:
                etag = bytes(r.rawHeader('ETag').data()).decode('ascii', 'replace').strip('"')
                if etag and etag.lower() != d['sha256'].lower():
                    why = '声音指纹与登记不一致'
        if why:
            return self._set('error', why)
        data, self._buf = bytes(self._buf), bytearray()
        try:
            path = os.path.join(self._tmp(), f'{gen}.{d["format"]}')
        except OSError:
            return self._set('error', '临时目录不能建立')
        self._set('decoding')
        threading.Thread(target=self._prepare, args=(gen, data, path), daemon=True).start()

    def _prepare(self, gen, data, path):
        """后台线程：写临时文件（不碰界面对象，只发 _ready；资源身份由请求里的 sha256 交给后端核对，这里不再整段重算）。
        写到一半失败、或试听器已经销毁（emit 抛 RuntimeError）＝自己删掉这个文件，不留临时声音。"""
        why = ''
        try:
            with open(path, 'wb') as f:
                f.write(data)
        except OSError:
            _rm(path)
            path, why = '', '临时文件写不进去'
        try:
            self._ready.emit(gen, path, why)
        except RuntimeError:             # 试听器已经销毁（程序结束）：没有人接手这个文件
            if path:
                _rm(path)
                try:
                    os.rmdir(os.path.dirname(path))      # 目录空了就一并删掉（不空时保留）
                except OSError:
                    pass

    def _on_ready(self, gen, path, why):
        if gen != self._gen or self._closed:
            if path:
                _rm(path)                # 过时的结果（换了素材 / 停下 / 换工程）或已经关窗：删掉，不播放
            if self._closed and self._dir:
                shutil.rmtree(self._dir, ignore_errors=True)
            return
        if why:
            return self._set('error', why)
        self._files.append(path)
        ff = shutil.which('ffmpeg')
        if not ff:                       # 只有 WAV 走到这里（play 已检查）
            return self._start_play(path)
        out = path + '.wav'
        self._files.append(out)
        p = self._proc = QProcess(self)
        p.setProgram(ff)
        p.setArguments(['-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', path, '-vn', '-t', str(DECODE_MAX_S),
                        '-acodec', 'pcm_s16le', '-f', 'wav', out])
        p.setStandardOutputFile(QProcess.nullDevice())
        p.setStandardErrorFile(QProcess.nullDevice())
        p.finished.connect(lambda code, st: self._decoded(p, gen, out, code == 0 and st == QProcess.ExitStatus.NormalExit))
        p.errorOccurred.connect(lambda e: self._decoded(p, gen, out, False) if e == QProcess.ProcessError.FailedToStart else None)
        self._timer.start(DECODE_TIMEOUT_MS)
        p.start()

    def _decoded(self, p, gen, out, ok):
        p.deleteLater()
        if gen != self._gen:
            return
        self._proc = None
        self._timer.stop()
        if not ok or not os.path.isfile(out):
            return self._set('error', '这段声音没能转换（ffmpeg 失败）')
        self._start_play(out)

    def _start_play(self, wav):
        try:
            with wave.open(wav, 'rb') as w:
                secs = w.getnframes() / float(w.getframerate() or 1)
        except (wave.Error, OSError, EOFError):
            return self._set('error', '这段声音不能在这台电脑上播放')
        try:
            winsound.PlaySound(wav, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except RuntimeError:
            return self._set('error', '这台电脑没能播放这段声音')
        self._end.start(int(secs * 1000) + 300)       # 放完自然回到空闲（并删临时文件）
        self._set('playing')


class ListenButton(QWidget):
    """「试听 / 停止」＋一行短状态。get_def() → 当前选中的声音登记（没有＝None）。按钮被销毁（右栏重建、关窗）时自己停下。
    没有安装试听器或当前后端不支持试听时整行隐藏。"""

    def __init__(self, get_def, parent=None):
        super().__init__(parent)
        self.get_def, self.tok = get_def, next(_TOKENS)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        self.btn = CrystalButton('试听')
        self.msg = make_label('', 'dim', px=11)
        h.addWidget(self.btn)
        h.addWidget(self.msg, 1)
        pv = player()
        if pv is None or not pv.playable():
            self.hide()                  # 只隐藏（这时还没有父对象，setVisible(True) 会变成独立窗口）
        if pv is None:
            return
        self.btn.clicked.connect(self._click)
        pv.changed.connect(self._show)
        tok = self.tok
        self.destroyed.connect(lambda *_a: _release(tok))
        self.sync()

    def _click(self):
        pv, d = player(), self.get_def()
        if pv is not None and d is not None:
            pv.toggle(self.tok, d)

    def stop(self):
        if player() is not None:
            player().stop(self.tok)

    def sync(self):
        """选中的声音换了：在放别的就停下；按钮可用性跟着选择。"""
        pv, d = player(), self.get_def()
        if pv is not None and pv.owner == self.tok and pv.key != def_key(d):
            pv.stop(self.tok)
        self.btn.setEnabled(d is not None)
        self._show()

    def _show(self):
        pv = player()
        st, why = pv.status(self.tok) if pv is not None else ('', '')
        self.btn.setText('停止' if st in STATE_TEXT else '试听')
        self.msg.setText(STATE_TEXT.get(st, why if st == 'error' else ''))
        self.msg.setProperty('role', 'err' if st == 'error' else 'dim')
        self.msg.style().unpolish(self.msg)
        self.msg.style().polish(self.msg)


def _release(tok):
    pv = player()
    try:
        if pv is not None:
            pv.stop(tok)
    except RuntimeError:                 # 程序结束时试听器已经不在
        pass

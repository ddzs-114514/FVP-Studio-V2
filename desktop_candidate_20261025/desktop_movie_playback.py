# -*- coding: utf-8 -*-
"""第三十三阶段：OP 影片在舞台上的试演（Qt Multimedia：QMediaPlayer＋QVideoSink＋QAudioOutput）。

・只读后端已有的 movie-file（http://127.0.0.1:端口/api/gui-runtime/movie-file?source&resource&file_identity，后端支持 Range）；
  流式播放，不整片下载、不缓存整片、不算指纹；地址只由工程里已核对的影片引用拼出（desktop_assets.movie_file_url）。
・每次开始一部影片都用新的播放器；停下 / 换影片时旧播放器断开信号并释放（setSource 空地址），迟到的信号不采用（世代）。
・状态：'' / loading / playing / paused / ended / error；试演时钟（desktop_playback）按这里的状态与播放位置推进，
  这里不决定什么时候进入下一拍。画面只保留最新的一帧（QImage），给舞台绘制。声音跟「声音」开关静音。
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QUrl, Signal

import desktop_assets as DA
import desktop_model as M

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
    MM_WHY = ''
except ImportError:                                   # 没有 PySide6-Addons：照常编辑，只是不能播放影片
    QAudioOutput = QMediaPlayer = QVideoSink = None
    MM_WHY = '这台电脑缺少 Qt 多媒体组件（PySide6-Addons），不能播放影片'


def movie_key(m):
    return f'{m["source"]}|{m["resource"]}|{m["file_identity"]}' if M.is_obj(m) and not M.mv_ref_problem(m) else ''


def _err_text(player):
    e = player.error()
    E = QMediaPlayer.Error
    head = {E.ResourceError: '影片读不到', E.FormatError: '影片格式或编码不能解码', E.NetworkError: '读取影片时连接中断',
            E.AccessDeniedError: '后端拒绝读取影片'}.get(e, '影片不能播放')
    s = player.errorString()
    return f'{head}（{M.trunc(s, 60)}）' if s else head


class MoviePlayer(QObject):
    changed = Signal()                    # 状态变了（读好 / 开始 / 播完 / 出错）；画面按试演时钟的节奏重画

    def __init__(self, port=DA.DEFAULT_PORT, parent=None):
        super().__init__(parent)
        self.port = port
        self.gen = 0
        self.player = self.out = self.sink = None
        self.key, self.state, self.why = '', '', ''
        self.frame = None                 # 最新的一帧（QImage）
        self.frames = 0                   # 这部影片已经收到的帧数（检查与状态用）
        self.duration = 0                 # 媒体自己的长度（毫秒；0＝还不知道）
        self.muted = False
        self._seek = None
        self._want = 'play'

    # ---- 对外
    def position(self):
        return self.player.position() if self.player is not None else 0

    def begin(self, m, offset_ms=0):
        """开始 / 继续放影片 m。同一部影片暂停后＝从媒体自己现在的位置继续（不按时间轴的位置重定位：影片比工程时长长时，
        时间轴停在拍尾，媒体位置已经更后）；否则用新的播放器从 offset_ms 处读取（定位 / 停止后都会先 release，走这里）。
        返回 ''，或不能开始的原因（不发请求）。"""
        if MM_WHY:
            return MM_WHY
        key = movie_key(m)
        url = DA.movie_file_url(m, self.port) if key else None
        if url is None:
            return '影片引用无效：不能读取'
        offset_ms = max(0, int(offset_ms))
        self._want = 'play'
        if key == self.key and self.player is not None and self.state in ('playing', 'paused', 'loading'):
            self.player.play()
            if self.state == 'paused':
                self.state = 'playing'
            return ''
        self.release()
        self.gen += 1
        g = self.gen
        self.player, self.out, self.sink = QMediaPlayer(self), QAudioOutput(self), QVideoSink(self)
        self.out.setMuted(self.muted)
        self.player.setAudioOutput(self.out)
        self.player.setVideoSink(self.sink)
        self.player.mediaStatusChanged.connect(lambda st, g=g: self._status(g, st))
        self.player.errorOccurred.connect(lambda _e, _s, g=g: self._error(g))
        self.player.durationChanged.connect(lambda d, g=g: self._duration(g, d))
        self.sink.videoFrameChanged.connect(lambda f, g=g: self._frame(g, f))
        self.key, self.state, self.why, self.frame, self.frames, self.duration = key, 'loading', '', None, 0, 0
        self._seek = offset_ms if offset_ms > 0 else None
        self.player.setSource(url)
        self.player.play()
        return ''

    def pause(self):
        self._want = 'pause'
        if self.player is not None and self.state in ('playing', 'loading'):
            self.player.pause()
            if self.state == 'playing':
                self.state = 'paused'

    def set_muted(self, on):
        self.muted = bool(on)
        if self.out is not None:
            self.out.setMuted(self.muted)

    def release(self):
        """停下并释放（停止 / 换影片 / 换场景 / 换工程 / 关窗）。之后到达的信号不采用。"""
        self.gen += 1
        p, o, s = self.player, self.out, self.sink
        self.player = self.out = self.sink = None
        self.key, self.state, self.why, self.frame, self._seek = '', '', '', None, None
        if p is not None:
            for sig in (p.mediaStatusChanged, p.errorOccurred, p.durationChanged):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            if s is not None:
                try:
                    s.videoFrameChanged.disconnect()
                except (RuntimeError, TypeError):
                    pass
            p.stop()
            p.setSource(QUrl())            # 释放这部影片的读取
            for x in (p, o, s):
                if x is not None:
                    x.deleteLater()

    def close(self):
        self.release()

    def view(self, m):
        """舞台用：这部影片此刻的 {'state', 'frame', 'why', 'duration'}；不是正在放的这一部＝None。"""
        if not self.key or movie_key(m) != self.key:
            return None
        return {'state': self.state, 'frame': self.frame, 'why': self.why, 'duration': self.duration}

    # ---- 播放器信号（只采用这一代）
    def _status(self, g, st):
        if g != self.gen or self.player is None:
            return
        S = QMediaPlayer.MediaStatus
        if st in (S.LoadedMedia, S.BufferedMedia, S.BufferingMedia):
            if self._seek is not None and self.player.isSeekable():
                self.player.setPosition(self._seek)
                self._seek = None
            if self.state == 'loading' and self.frames:
                self.state = 'playing' if self._want == 'play' else 'paused'
        elif st == S.EndOfMedia:
            if self.state not in ('error', ''):
                self.state = 'ended'
        elif st == S.InvalidMedia:
            self.state, self.why = 'error', _err_text(self.player)
        self.changed.emit()

    def _error(self, g):
        if g != self.gen or self.player is None or self.state == 'ended':
            return
        self.state, self.why = 'error', _err_text(self.player)
        self.changed.emit()

    def _duration(self, g, d):
        if g == self.gen:
            self.duration = max(0, int(d))

    def _frame(self, g, f):
        if g != self.gen or self.player is None or not f.isValid():
            return
        img = f.toImage()
        if img.isNull():
            return
        self.frame = img
        self.frames += 1
        if self.state == 'loading':
            self.state = 'playing' if self._want == 'play' else 'paused'
            self.changed.emit()

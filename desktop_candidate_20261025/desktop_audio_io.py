# -*- coding: utf-8 -*-
"""第二十五阶段：试演用的声音准备（读取＋转成 PCM 临时文件），只在用到时做。

・读取：同试听，只用同源 GET audio?source&archive&resource&sha256（固定 127.0.0.1:端口；不用代理、不跟重定向）；
  状态 / 长度 / 类型 / ETag 要与登记一致；资源身份由请求里的 sha256 交给后端核对，这里不再整段重算。
・转换：这台电脑已有的 ffmpeg（PATH）在后台转成 44.1 kHz 立体声 16 位 PCM 临时文件；长度＝实际解码出的帧数。
  一次最多 2 段在读 / 转；最长 10 分钟、单段不超过 64 MB；转好的文件按最近使用保留，合计超过上限时删最久没用、且没在放的。
・同一段声音只读、只转一次；失败记下原因（作者再按「播放」时可以重试）。程序结束时删除整个临时目录。
"""
from __future__ import annotations

import itertools
import os
import shutil
import tempfile
import threading
from collections import OrderedDict
from urllib.parse import quote

from PySide6.QtCore import QByteArray, QObject, QProcess, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

import desktop_assets as DA
import desktop_audio_output as AO
import desktop_model as M

FETCH_MAX_BYTES = 64 * 1024 * 1024
DECODE_MAX_S = 600
CACHE_MAX_BYTES = 384 * 1024 * 1024
FETCH_TIMEOUT_MS, DECODE_TIMEOUT_MS = 60000, 120000
MAX_JOBS = 2


def key_of(d):
    return '|'.join(str(d.get(k)) for k in ('source', 'archive', 'resource', 'sha256')) if M.is_obj(d) else ''


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


class AudioCache(QObject):
    """state(d) → ('ok', {'path', 'frames'}) / ('wait', '') / ('err', 原因) / ('none', '')；ready(键) 在读好或失败时发出。"""
    ready = Signal(str)
    _wrote = Signal(str, str, str)            # 后台线程 → 界面线程：键、源文件、原因

    def __init__(self, port=DA.DEFAULT_PORT, parent=None):
        super().__init__(parent)
        self.port = port if DA.valid_port(port) else DA.DEFAULT_PORT
        self.in_use = lambda: set()           # 正在放的 PCM 文件（不删）
        self._ok = OrderedDict()              # 键 → {'path', 'frames', 'bytes'}
        self._err, self._jobs, self._queue = {}, {}, []
        self._nam, self._dir, self._closed = None, '', False
        self._n = itertools.count(1)          # 临时文件名用的计数（并发完成也不会同名）
        self._wrote.connect(self._decode)

    def state(self, d):
        k = key_of(d)
        if k in self._ok:
            self._ok.move_to_end(k)
            return 'ok', self._ok[k]
        if k in self._err:
            return 'err', self._err[k]
        if k in self._jobs or any(x[0] == k for x in self._queue):
            return 'wait', ''
        return 'none', ''

    def request(self, d):
        """要用这段声音：没读过才排队（同一段不重复读、重复转）。"""
        k = key_of(d)
        if self._closed or not k or self.state(d)[0] != 'none':
            return
        why = self._why_not(d)
        if why:
            self._fail(k, why)
            return
        self._queue.append((k, dict(d)))
        self._pump()

    def retry_failed(self):
        self._err.clear()

    def close(self):
        """程序结束：先结束读取与 ffmpeg（等它退出、放开文件），再删整个临时目录。还在写的后台线程写完自己删。"""
        self._closed = True
        jobs, self._jobs = list(self._jobs.values()), {}
        self._queue.clear()
        for job in jobs:
            r, p = job.get('reply'), job.get('proc')
            if r is not None:
                r.abort()
            if p is not None and p.state() != QProcess.ProcessState.NotRunning:
                p.kill()
                p.waitForFinished(2000)
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    # ---- 内部
    @staticmethod
    def _why_not(d):
        if not M.is_obj(d) or M.au_def_problem(d):
            return '声音登记不完整'
        if d['size'] > FETCH_MAX_BYTES:
            return '文件太大，试演不放'
        if not shutil.which('ffmpeg'):
            return '这台电脑没有找到 ffmpeg，试演不能放声音'
        return ''

    def _tmp(self):
        if not self._dir:
            self._dir = tempfile.mkdtemp(prefix='fvp_desktop_play_')
        return self._dir

    def _fail(self, k, why):
        self._err[k] = why
        self.ready.emit(k)

    def _pump(self):
        while len(self._jobs) < MAX_JOBS and self._queue and not self._closed:
            k, d = self._queue.pop(0)
            try:
                self._fetch(k, d)
            except Exception as e:  # noqa: BLE001 — 没能发出：这一项记为失败，不占读取名额
                self._jobs.pop(k, None)
                self._fail(k, f'读取没能开始（{type(e).__name__}）')

    def _fetch(self, k, d):
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        q = '&'.join(f'{f}={quote(str(d[f]), safe="")}' for f in ('source', 'archive', 'resource', 'sha256'))
        req = QNetworkRequest(QUrl.fromEncoded(QByteArray(f'http://{DA.HOST}:{self.port}{DA.API_PATH}audio?{q}'.encode('ascii')),
                                               QUrl.ParsingMode.StrictMode))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(FETCH_TIMEOUT_MS)
        req.setRawHeader(b'Accept', d['mime'].encode('ascii', 'replace'))
        r = self._nam.get(req)
        job = self._jobs[k] = {'d': d, 'reply': r, 'buf': bytearray(), 'why': '', 'proc': None}
        r.readyRead.connect(lambda: self._data(k, job))
        r.finished.connect(lambda: self._done(k, job))

    def _data(self, k, job):
        if self._jobs.get(k) is not job or job['why']:
            return
        job['buf'] += bytes(job['reply'].readAll().data())
        if len(job['buf']) > job['d']['size']:
            job['why'] = '回应大于登记的大小'
            job['reply'].abort()

    def _done(self, k, job):
        r = job['reply']
        r.deleteLater()
        if self._jobs.get(k) is not job or self._closed:
            return
        job['reply'] = None
        try:
            self._checked(k, job, r)
        except Exception as e:  # noqa: BLE001 — 处理回应出错也要结束这一项（显示原因、放开读取名额），不能一直「读取中」
            self._finish(k, f'读取出错（{type(e).__name__}）')

    def _checked(self, k, job, r):
        d, why = job['d'], job['why']
        if not why:
            job['buf'] += bytes(r.readAll().data())
            st = r.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if not isinstance(st, int):
                why = '无法连接本机后端' if r.error() == QNetworkReply.NetworkError.ConnectionRefusedError else '读取失败'
            elif st != 200:
                why = DA.error_text(st, job['buf'])
            elif len(job['buf']) != d['size']:
                why = '声音大小与登记不一致'
            elif not str(r.header(QNetworkRequest.KnownHeaders.ContentTypeHeader) or '').lower().startswith(d['mime'].lower()):
                why = '回应的声音类型与登记不一致'
            else:
                etag = bytes(r.rawHeader('ETag').data()).decode('ascii', 'replace').strip('"')     # 这套 PySide6 要 str
                if etag and etag.lower() != d['sha256'].lower():
                    why = '声音身份与登记不一致'
        if why:
            return self._finish(k, why)
        data, job['buf'] = bytes(job['buf']), bytearray()
        try:
            src = os.path.join(self._tmp(), f'{next(self._n)}.{d["format"]}')
        except OSError:
            return self._finish(k, '临时目录不能建立')
        job['src'] = src
        threading.Thread(target=self._write, args=(k, src, data), daemon=True).start()

    def _write(self, k, src, data):
        """后台线程：写源文件（不碰界面对象）。失败或程序已结束＝删掉自己写的文件。"""
        why = ''
        try:
            with open(src, 'wb') as f:
                f.write(data)
        except OSError:
            _rm(src)
            src, why = '', '临时文件写不进去'
        try:
            self._wrote.emit(k, src, why)
        except RuntimeError:
            if src:
                _rm(src)

    def _decode(self, k, src, why):
        job = self._jobs.get(k)
        if job is None or self._closed:
            if src:
                _rm(src)
                if self._closed:
                    try:
                        os.rmdir(os.path.dirname(src))          # 关闭后才写完的：目录空了就一并删掉
                    except OSError:
                        pass
            return
        if why:
            return self._finish(k, why)
        try:
            self._start_ffmpeg(k, job, src)
        except Exception as e:  # noqa: BLE001
            _rm(src)
            self._finish(k, f'转换没能开始（{type(e).__name__}）')

    def _start_ffmpeg(self, k, job, src):
        out = src + '.pcm'
        job['out'] = out
        p = job['proc'] = QProcess(self)
        p.setProgram(shutil.which('ffmpeg') or 'ffmpeg')
        p.setArguments(['-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', src, '-vn', '-t', str(DECODE_MAX_S),
                        '-ac', str(AO.CH), '-ar', str(AO.RATE), '-acodec', 'pcm_s16le', '-f', 's16le', out])
        p.setStandardOutputFile(QProcess.nullDevice())
        p.setStandardErrorFile(QProcess.nullDevice())
        p.finished.connect(lambda code, st: self._decoded(k, job, code == 0 and st == QProcess.ExitStatus.NormalExit))
        p.errorOccurred.connect(lambda e: self._decoded(k, job, False) if e == QProcess.ProcessError.FailedToStart else None)
        timer = QTimer(p)
        timer.setSingleShot(True)
        timer.timeout.connect(p.kill)
        timer.start(DECODE_TIMEOUT_MS)
        p.start()

    def _decoded(self, k, job, ok):
        p = job.get('proc')
        if p is not None:
            p.deleteLater()
            job['proc'] = None
        _rm(job.get('src', ''))
        if self._jobs.get(k) is not job or self._closed:
            _rm(job.get('out', ''))
            return
        out = job.get('out', '')
        try:
            size = os.path.getsize(out) if ok and os.path.isfile(out) else 0
        except OSError:
            size = 0
        if not ok or size < AO.FRAME:
            _rm(out)
            return self._finish(k, '这段声音没能转换（ffmpeg 失败）')
        self._jobs.pop(k, None)
        self._ok[k] = {'path': out, 'frames': size // AO.FRAME, 'bytes': size}
        self._evict()
        self.ready.emit(k)
        self._pump()

    def _finish(self, k, why):
        self._jobs.pop(k, None)
        self._fail(k, why)
        self._pump()

    def _evict(self):
        total = sum(e['bytes'] for e in self._ok.values())
        busy = self.in_use()
        for k in list(self._ok):
            if total <= CACHE_MAX_BYTES:
                break
            e = self._ok[k]
            if e['path'] in busy:
                continue
            _rm(e['path'])
            total -= e['bytes']
            del self._ok[k]

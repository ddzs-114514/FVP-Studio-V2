# -*- coding: utf-8 -*-
"""第二十四阶段：测试副本请求的网络部分（desktop_export 用）。

・只连 http://127.0.0.1:端口/api/gui-runtime/ 下的固定接口：POST scene-export / chapter-export / native-chapter-export，
  GET 这三项的 jobs/<32 位十六进制> 与 active。路径在这里核对，不使用回应里的地址。
・不走代理、不跟随重定向；请求不超过 16 MiB，回应不超过 4 MiB；每次 60 秒超时。一次只有一个请求，新请求让旧的作废，
  close() 之后的回应不采用。POST 不在这里重试。
"""
from __future__ import annotations

import json
import re

from PySide6.QtCore import QByteArray, QCoreApplication, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

from desktop_assets import API_PATH, DEFAULT_PORT, HOST, valid_port

REQ_MAX, REPLY_MAX, TIMEOUT_MS = 16 * 1024 * 1024, 4 * 1024 * 1024, 60000
POST_PATHS = {'scene-export': 'scene-export/1', 'chapter-export': 'chapter-export/1', 'native-chapter-export': 'native-chapter-export/1'}
_GET_RE = re.compile(r'(scene-export|chapter-export|native-chapter-export)/(active|jobs/[0-9a-f]{32})')


class ExportClient(QObject):
    """done(序号, HTTP 状态（0＝没有回应）, JSON 或 None, 原因)。"""
    done = Signal(int, int, object, str)

    def __init__(self, port=DEFAULT_PORT, parent=None):
        super().__init__(parent if parent is not None else QCoreApplication.instance())
        self.port = port if valid_port(port) else DEFAULT_PORT
        self._nam, self._job, self._seq, self._closed = None, None, 0, False

    def _request(self, path):
        if self._nam is None:
            self._nam = QNetworkAccessManager(self)
            self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            self._nam.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req = QNetworkRequest(QUrl(f'http://{HOST}:{self.port}{API_PATH}{path}'))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        req.setTransferTimeout(TIMEOUT_MS)
        req.setRawHeader(b'Accept', b'application/json')
        return req

    def get(self, path):
        """GET <接口>/active 或 <接口>/jobs/<ID>；路径不符＝不发（返回 0）。"""
        if self._closed or not _GET_RE.fullmatch(path):
            return 0
        self._abort('已作废')
        self._seq += 1
        return self._start((self._request(path), None))

    def post(self, path, body):
        """POST 生成请求（body＝已编码的 UTF-8 JSON）。路径不符或超过上限＝不发（返回 0）。"""
        if self._closed or path not in POST_PATHS or not 1 <= len(body) <= REQ_MAX:
            return 0
        self._abort('已作废')
        self._seq += 1
        req = self._request(path)
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, 'application/json')
        req.setRawHeader(b'X-FVP-GUI-Request', POST_PATHS[path].encode('ascii'))
        return self._start((req, body))

    def _start(self, rb):
        req, body = rb
        reply = self._nam.get(req) if body is None else self._nam.post(req, QByteArray(body))
        timer = QTimer(self)
        timer.setSingleShot(True)
        job = self._job = {'reply': reply, 'buf': bytearray(), 'why': '', 'seq': self._seq, 'timer': timer}
        reply.readyRead.connect(lambda: self._ready(job))
        reply.finished.connect(lambda: self._finished(job))
        timer.timeout.connect(lambda: self._cut(job, f'后端 {TIMEOUT_MS // 1000} 秒内没有回应（超时）'))
        timer.start(TIMEOUT_MS + 2000)
        return self._seq

    def _cut(self, job, why):
        if not job['why']:
            job['why'] = why
            job['reply'].abort()

    def _abort(self, why):
        job, self._job = self._job, None
        if job is not None:
            job['timer'].stop()
            self._cut(job, why)

    def close(self):
        """主窗口关闭：进行中的请求作废（不代表后端的生成被取消）。"""
        self._closed = True
        self._abort('窗口已关闭')

    def _ready(self, job):
        if job is not self._job:
            return
        job['buf'] += bytes(job['reply'].readAll().data())
        if len(job['buf']) > REPLY_MAX:
            self._cut(job, '回应过大，已中止')

    def _finished(self, job):
        reply = job['reply']
        reply.deleteLater()
        job['timer'].stop()
        job['timer'].deleteLater()
        if job is not self._job or self._closed:
            return
        self._job = None
        status, body, why = 0, None, job['why']
        if not why:
            job['buf'] += bytes(reply.readAll().data())
            st = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if len(job['buf']) > REPLY_MAX:              # 最后一次读入后再核对一次（与 _ready 相同的上限）
                why = '回应过大，已中止'
            elif reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute) is not None or (
                    isinstance(st, int) and 300 <= st < 400):
                why = '后端要求重定向，已拒绝'
            elif not isinstance(st, int):
                refused = reply.error() == QNetworkReply.NetworkError.ConnectionRefusedError
                why = f'无法连接本机后端（{HOST}:{self.port}）' if refused else '网络中断或无法连接后端'
            else:
                status = st
                try:
                    body = json.loads(bytes(job['buf']).decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    body, why = None, '回应不是 JSON'
        self.done.emit(job['seq'], status, body, why)

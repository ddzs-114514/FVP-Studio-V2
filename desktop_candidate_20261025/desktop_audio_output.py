# -*- coding: utf-8 -*-
"""第二十五阶段：试演声音的混音与输出（只用 Python 自带的 audioop 与 Windows 自带的 winmm waveOut，不需要额外的库）。

・每一路声音（音乐、每个音效、配音）是一个独立声道：读自己的 PCM 临时文件（44.1 kHz、立体声、16 位），按自己的音量包络
  混在一起，互不打断。音量包络按混音时钟计算（淡入 / 淡出 / 调音量），淡出到 0 且标了 release 的声道自动结束。
・混音在后台线程里一块一块（40 ms）做，交给 waveOut 排队（4 块）。暂停＝设备暂停（队列保留，继续时接着放）；
  清空＝设备复位并丢掉所有声道。输出设备打不开时只记下原因（不抛到界面）。
・输出设备可以注入（检查用的假设备）；Mixer(autostart=False) 时不开线程，由调用方 step()。
"""
from __future__ import annotations

import audioop
import ctypes
import threading
import time

RATE, CH, SW = 44100, 2, 2
FRAME = CH * SW
BLOCK_FRAMES = 1764               # 40 ms
BLOCK = BLOCK_FRAMES * FRAME
SUB = 4                           # 每块分 4 段换一次音量（10 ms）
NBUF = 4


def ms_frames(ms):
    return max(0, int(round(ms * RATE / 1000)))


class Channel:
    """一路声音。env＝(起始音量, 目标音量, 开始的混音帧, 帧数)。"""
    __slots__ = ('cid', 'path', 'fh', 'frames', 'pos', 'loop', 'env', 'release', 'ended')

    def __init__(self, cid, path, frames, gain, loop, fade, offset, clock, start=0.0):
        self.cid, self.path, self.frames, self.loop = cid, path, max(0, int(frames)), bool(loop)
        self.pos = offset % self.frames if self.loop and self.frames else min(offset, self.frames)
        self.env = (start, gain, clock, fade) if fade > 0 else (gain, gain, clock, 0)
        self.release, self.ended, self.fh = False, False, None

    def level(self, frame):
        a, b, t0, n = self.env
        if n <= 0 or frame >= t0 + n:
            return b
        return a + (b - a) * max(0.0, (frame - t0) / n)

    def read(self, n):
        """读 n 帧（循环＝回到开头接着读；不循环＝不够的补静音并结束）。"""
        out = bytearray()
        while len(out) < n * FRAME and not self.ended:
            if self.pos >= self.frames:
                if self.loop and self.frames:
                    self.pos = 0
                else:
                    self.ended = True
                    break
            if self.fh is None:
                self.fh = open(self.path, 'rb')
            want = min(n - len(out) // FRAME, self.frames - self.pos)
            self.fh.seek(self.pos * FRAME)
            chunk = self.fh.read(want * FRAME)
            if not chunk:
                self.ended = True
                break
            chunk = chunk[:len(chunk) - len(chunk) % FRAME]
            out += chunk
            self.pos += len(chunk) // FRAME
        if len(out) < n * FRAME:
            out += bytes(n * FRAME - len(out))
        return bytes(out)

    def close(self):
        if self.fh is not None:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None


class Mixer:
    """所有声道的混音。GUI 线程调用 add / ramp / kill / clear / pause / resume；混音线程（或 step()）读写声道时都持锁。"""

    def __init__(self, output_factory=None, autostart=True):
        self.lock = threading.Lock()
        self.ch = {}
        self.clock = 0                # 已经混好、交出的帧数（暂停时不前进）
        self.paused = True
        self.error = ''
        self._factory = output_factory or WaveOut
        self._out = None
        self._dev_paused = False
        self._reset = False
        self._autostart = autostart
        self._thread = None
        self._quit = False

    # ---- GUI 线程
    def add(self, cid, path, frames, gain, loop, fade_ms, offset_frames, start=0.0):
        """start＝淡入的起始音量（读取晚到时接着已经过去的那部分淡入，不从 0 重来，也不整段跳过）。"""
        with self.lock:
            self.ch[cid] = Channel(cid, path, frames, gain, loop, ms_frames(fade_ms), offset_frames, self.clock, start)
        self._ensure_thread()

    def ramp(self, cid, to, ms, release=False):
        with self.lock:
            c = self.ch.get(cid)
            if c is None:
                return
            if ms <= 0 and release:
                self._drop(cid)
                return
            c.env = (c.level(self.clock), to, self.clock, ms_frames(ms))
            c.release = c.release or release

    def kill(self, cid):
        with self.lock:
            self._drop(cid)

    def alive(self, cid):
        with self.lock:
            c = self.ch.get(cid)
            return c is not None and not c.ended

    def clear(self):
        """丢掉所有声道，设备里排着的也丢掉（换位置 / 停止）。"""
        with self.lock:
            for cid in list(self.ch):
                self._drop(cid)
            self._reset = True

    def pause(self):
        with self.lock:
            self.paused = True

    def resume(self):
        with self.lock:
            self.paused = False
        self._ensure_thread()

    def in_use(self):
        with self.lock:
            return {c.path for c in self.ch.values()}

    def close(self):
        self._quit = True
        with self.lock:
            for cid in list(self.ch):
                self._drop(cid)
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(1.0)
        self._close_out()

    # ---- 混音
    def _drop(self, cid):
        c = self.ch.pop(cid, None)
        if c is not None:
            c.close()

    def mix(self):
        """混一块（持锁调用）。返回 PCM。"""
        acc = bytes(BLOCK)
        sub = BLOCK_FRAMES // SUB
        for cid, c in list(self.ch.items()):
            try:
                data = c.read(BLOCK_FRAMES)
            except OSError:
                self._drop(cid)
                continue
            parts = []
            for i in range(SUB):
                seg = data[i * sub * FRAME:(i + 1) * sub * FRAME]
                g = c.level(self.clock + i * sub)
                if g <= 0.0005:
                    parts.append(bytes(len(seg)))
                elif g >= 0.9995:
                    parts.append(seg)
                else:
                    parts.append(audioop.mul(seg, SW, g))
            acc = audioop.add(acc, b''.join(parts), SW)
            a, b, t0, n = c.env
            if c.ended or (c.release and self.clock + BLOCK_FRAMES >= t0 + n and b <= 0.0005):
                self._drop(cid)
        self.clock += BLOCK_FRAMES
        return acc

    def step(self, out):
        """检查用：没有线程时由调用方推进一块（out＝假设备）。"""
        with self.lock:
            if self.paused:
                return None
            block = self.mix()
        out.write(block)
        return block

    def _ensure_thread(self):
        if self._autostart and (self._thread is None or not self._thread.is_alive()) and not self._quit:
            self._thread = threading.Thread(target=self._run, name='fvp-play-audio', daemon=True)
            self._thread.start()

    def _run(self):
        while not self._quit:
            with self.lock:
                paused, reset, empty = self.paused, self._reset, not self.ch
                self._reset = False
            if self._out is None and not paused and not empty:
                try:
                    self._out = self._factory()
                    self.error = ''
                except Exception as e:  # noqa: BLE001 — 输出设备打不开：记下原因，不让后台线程退出
                    self.error = str(e) if isinstance(e, OSError) and str(e) else '这台电脑不能打开声音输出'
                    with self.lock:
                        self.paused = True
                    continue
            out = self._out
            if out is None:
                time.sleep(0.02)
                continue
            try:
                if reset:
                    out.reset()
                if paused != self._dev_paused:
                    (out.pause if paused else out.resume)()
                    self._dev_paused = paused
                if paused or out.free() == 0:
                    time.sleep(0.01)
                    continue
                with self.lock:
                    block = self.mix()
                out.write(block)
            except Exception as e:  # noqa: BLE001 — 输出出错：写明原因，关掉设备、放开所有声道并停下（不静默丢音，线程不退出）
                self.error = str(e) if isinstance(e, OSError) and str(e) else f'声音输出出错（{type(e).__name__}），已停下'
                with self.lock:
                    for cid in list(self.ch):
                        self._drop(cid)
                    self.paused = True
                self._close_out()
        self._close_out()

    def _close_out(self):
        out, self._out = self._out, None
        self._dev_paused = False                 # 下次新开的设备从「没暂停」开始
        if out is not None:
            try:
                out.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- Windows waveOut（winmm）
class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [('wFormatTag', ctypes.c_ushort), ('nChannels', ctypes.c_ushort), ('nSamplesPerSec', ctypes.c_uint),
                ('nAvgBytesPerSec', ctypes.c_uint), ('nBlockAlign', ctypes.c_ushort), ('wBitsPerSample', ctypes.c_ushort),
                ('cbSize', ctypes.c_ushort)]


class WAVEHDR(ctypes.Structure):
    _fields_ = [('lpData', ctypes.c_void_p), ('dwBufferLength', ctypes.c_uint), ('dwBytesRecorded', ctypes.c_uint),
                ('dwUser', ctypes.c_void_p), ('dwFlags', ctypes.c_uint), ('dwLoops', ctypes.c_uint),
                ('lpNext', ctypes.c_void_p), ('reserved', ctypes.c_void_p)]


WHDR_DONE, WAVE_MAPPER, WAVE_FORMAT_PCM = 0x1, 0xFFFFFFFF, 1


class WaveOut:
    """一个 waveOut 流（Windows 自己把几个程序 / 几个流混在一起；我们这里只开一个流，放混好的声音）。"""

    def __init__(self):
        try:
            w = ctypes.WinDLL('winmm')
        except (OSError, AttributeError) as e:
            raise OSError('这台电脑没有 Windows 的声音输出（winmm）') from e
        H, P = ctypes.c_void_p, ctypes.POINTER
        w.waveOutOpen.argtypes = [P(H), ctypes.c_uint, P(WAVEFORMATEX), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        for f in ('waveOutPrepareHeader', 'waveOutUnprepareHeader', 'waveOutWrite'):
            getattr(w, f).argtypes = [H, P(WAVEHDR), ctypes.c_uint]
        for f in ('waveOutPause', 'waveOutRestart', 'waveOutReset', 'waveOutClose'):
            getattr(w, f).argtypes = [H]
        for f in ('waveOutOpen', 'waveOutPrepareHeader', 'waveOutUnprepareHeader', 'waveOutWrite', 'waveOutPause',
                  'waveOutRestart', 'waveOutReset', 'waveOutClose'):
            getattr(w, f).restype = ctypes.c_uint
        self.w, self.h = w, H()
        fmt = WAVEFORMATEX(WAVE_FORMAT_PCM, CH, RATE, RATE * FRAME, FRAME, SW * 8, 0)
        rc = w.waveOutOpen(ctypes.byref(self.h), WAVE_MAPPER, ctypes.byref(fmt), None, None, 0)
        if rc != 0:
            raise OSError(f'这台电脑不能打开声音输出（waveOut 错误 {rc}）')
        self.bufs = [ctypes.create_string_buffer(BLOCK) for _ in range(NBUF)]
        self.hdrs = [WAVEHDR() for _ in range(NBUF)]
        self.busy = [False] * NBUF
        self.size = ctypes.sizeof(WAVEHDR)

    def _reap(self):
        for i, hd in enumerate(self.hdrs):
            if self.busy[i] and hd.dwFlags & WHDR_DONE:
                self.w.waveOutUnprepareHeader(self.h, ctypes.byref(hd), self.size)
                self.busy[i] = False

    def free(self):
        self._reap()
        return self.busy.count(False)

    def write(self, data):
        self._reap()
        i = self.busy.index(False)
        ctypes.memmove(self.bufs[i], data, len(data))
        hd = self.hdrs[i]
        hd.lpData = ctypes.cast(self.bufs[i], ctypes.c_void_p)
        hd.dwBufferLength, hd.dwFlags, hd.dwLoops = len(data), 0, 0
        rc = self.w.waveOutPrepareHeader(self.h, ctypes.byref(hd), self.size)
        if rc != 0:
            raise OSError(f'声音输出出错（waveOutPrepareHeader 错误 {rc}），已停下')
        rc = self.w.waveOutWrite(self.h, ctypes.byref(hd), self.size)
        if rc != 0:
            self.w.waveOutUnprepareHeader(self.h, ctypes.byref(hd), self.size)
            raise OSError(f'声音输出出错（waveOutWrite 错误 {rc}），已停下')
        self.busy[i] = True

    def pause(self):
        self.w.waveOutPause(self.h)

    def resume(self):
        self.w.waveOutRestart(self.h)

    def reset(self):
        self.w.waveOutReset(self.h)
        self._reap()

    def close(self):
        if self.h:
            self.w.waveOutReset(self.h)
            for _ in range(50):
                self._reap()
                if not any(self.busy):
                    break
                time.sleep(0.01)
            self.w.waveOutClose(self.h)
            self.h = ctypes.c_void_p()


class FakeOutput:
    """检查用的假设备：记下写入的块与暂停 / 复位，不发声。"""

    def __init__(self):
        self.blocks, self.events = [], []

    def free(self):
        return NBUF

    def write(self, data):
        self.blocks.append(data)

    def pause(self):
        self.events.append('pause')

    def resume(self):
        self.events.append('resume')

    def reset(self):
        self.events.append('reset')

    def close(self):
        self.events.append('close')

# -*- coding: utf-8 -*-
"""第二十五阶段：试演的声音（跟着 desktop_playback.PlaybackController 的真实时间轴，只在「播放」时发声）。

规则同现行 Studio 的时间轴播放（apBeat / apCmd / apStep / apRebuild / apVoiceHold）：
・一拍开始时：先停掉上一拍台词的人声，再放这一拍台词的人声（b.voice）与音乐 / 音效动作。
  音乐 play：同一首仍占着音乐声道（放完的非循环曲也算）＝继续，不从头、不改参数；play / restart＝旧曲按 dur 淡出、新曲按 fadeInMs 淡入；
  volume＝按 dur 变到新音量；stop＝按 dur 淡出；keep＝不发指令。音效 play：dur＝起播淡入，可循环；stop＝全部音效按 dur 淡出。
  同时最多 8 个音效（超过时停掉最早的一个，只是预览的上限）。
・从中途播放（拖动 / 选节拍）：按这条路线（时间轴展开的分支）重建音乐与循环音效，位置＝已经过的时间（循环取余数，放完的非循环不放）；
  已经过去的非循环音效与人声不补放。暂停＝全部停在原处，原地继续时接着放；换位置 / 停止 / 换场景 / 换分支 / 换工程 / 关窗＝全部停下，
  之后到达的读取结果不采用（世代）。等图像时声音也停在原处；台词后等待点击时声音照常，点击继续时这一句的人声停下。
・自动播放（不等点击）时，这一句人声还没放完，时间轴停在这一拍结束前等它（点击舞台或空格跳过）；读取 10 秒还没开始就不再等。
・读不到 / 转不了的声音不假装放过：状态栏写明原因（只说一句）。长度按实际解码出的帧数，不按节拍的估计时长。
"""
from __future__ import annotations

import itertools
import time

from PySide6.QtCore import QObject, Signal

import desktop_audio_io as AIO
import desktop_audio_output as AO
import desktop_model as M

MAX_SE, LATE_MS, VOICE_START_MS, PREFETCH_MAX = 8, 1500, 10000, 6


def _stop_matches(action, asset):
    resource = action.get('stopResource')
    archive = action.get('stopArchive', 'se.bin')
    if not resource:
        return 'stopArchive' not in action or asset.get('archive') == archive
    return asset.get('resource') == resource and asset.get('archive') == archive


def _vol(v, default=100):
    return M.clamp((v if M.is_num(v) else default) / 100.0, 0.0, 1.0)


class PlaybackAudio(QObject):
    changed = Signal()                      # 状态文字变了

    def __init__(self, pb, port, parent=None, mixer=None, cache=None):
        super().__init__(parent)
        self.pb = pb
        self.cache = cache or AIO.AudioCache(port, self)
        self.mixer = mixer or AO.Mixer()
        self.cache.in_use = self.mixer.in_use
        self.cache.ready.connect(self._ready)
        self.enabled = True
        self.playable = lambda: False       # 主窗口提供：当前后端是否声明 audio_playback
        self.assets = lambda: {}            # 主窗口提供：当前工程的 audioAssets
        self.on_start = None                # 主窗口提供：开始发声前（停下单段试听）
        self._ids = itertools.count(1)
        self.gen = 0
        self.info = {}                      # 声道 ID → 这一路的记录
        self.bgm = self.voice = None
        self.se = []
        self.running = self.held = False
        self.route, self.last_t, self.paused_at, self.prev_hold = None, 0.0, None, None
        self.carry = None                   # 第三十四阶段：连播进入场景时仍在放的音乐 / 循环音效（这一次进入里定位后重建用）
        self.msg = ''
        self._ac, self._ac_t = 0.0, None    # 声音时钟（毫秒；只在发声时前进）
        pb.voice_wait = self.voice_wait
        pb.voice_skip = self.voice_skip

    # ---- 对外
    def status(self):
        if not self.enabled:
            return '声音关'
        if self.pb.active and not self.playable():
            return '后端不支持试听，试演不发声'
        if self.mixer.error:
            return self.mixer.error
        if any(i['state'] == 'wait' for i in self.info.values()):
            return '声音读取中…'
        return self.msg

    def set_enabled(self, on):
        self.enabled = bool(on)
        self.stop_all()
        self.sync()                          # 打开时正在播放＝按现在的位置重建
        self.changed.emit()

    def close(self):
        self.stop_all()
        self.mixer.close()
        self.cache.close()

    def stop_all(self):
        """全部停下（换位置 / 停止 / 换场景 / 换工程 / 关窗）。之后到达的读取结果不采用。"""
        self.gen += 1
        self.mixer.clear()
        self.mixer.pause()
        had = bool(self.info) or self.running
        self.info.clear()
        self.bgm = self.voice = None
        self.se = []
        self.running = self.held = False
        self.paused_at, self.prev_hold = None, None
        self._ac, self._ac_t = 0.0, None
        if had:
            self.changed.emit()

    def _route(self):
        pb = self.pb
        return (id(pb.P), pb.sc['id'] if pb.sc else None, tuple(sorted(pb.picks.items())), id(pb.T))

    def enter_scene(self, _sid=None):
        """连播进入下一个场景（同现行 Studio 的 apEnter）：音乐 / 音效照常继续（不从头），上一场景的人声停下；
        新场景从开头的节拍起照常执行（同一首 play＝继续，stop / restart / 换曲照常）。记下此刻仍在放的音乐与循环音效，
        这一次进入里定位后重建时接着它们。"""
        self.carry = None
        if not self.enabled or not self.running:
            return
        if self.voice is not None:
            self._fade(self.voice, 0)
            self.voice = None
        now = self.now()

        def kept(cid):
            inf = self.info.get(cid)
            if inf is None or inf['state'] not in ('play', 'wait'):
                return None
            return {'d': inf['d'], 'id': inf.get('asset'), 'gain': inf['gain'], 'loop': inf['loop'],
                    'pos': inf['offset'] + max(0.0, now - inf['req'])}
        self.carry = {'visit': getattr(self.pb, 'visit', None), 'bgm': kept(self.bgm),
                      'se': [x for x in (kept(c) for c in self.se) if x and x['loop']]}
        self.route, self.last_t = self._route(), -0.5          # 新场景开头的节拍在下一次 sync 时执行一次

    def sync(self):
        """试演每次变化（每帧、暂停、定位、停下）时调用：按时间轴的状态开始 / 继续 / 暂停 / 停下声音。"""
        pb = self.pb
        if not self.enabled or not pb.active or pb.P is None or pb.T is None:
            self.carry = None
            if self.running or self.info:
                self.stop_all()
            return
        route = self._route()
        if not pb.playing:
            if self.running and pb.status == 'paused' and pb.resumable:      # 暂停：停在原处，原地继续时接着放
                self.mixer.pause()
                self._clock(False)
                self.running, self.held = False, False
                self.paused_at = (route, pb.t)
            elif not (pb.status == 'paused' and pb.resumable and self.paused_at):
                self.stop_all()                                              # 停下 / 播完 / 拖动定位：全部停下
            return
        if not self.playable():
            return
        if pb.hold == 'loading':                                             # 等图像：时间轴不走，声音也停在原处
            if self.running and not self.held:
                self.mixer.pause()
                self._clock(False)
                self.held = True
            return
        if self.held:
            self.held = False
            self.mixer.resume()
            self._clock(True)
        if not self.running:
            if self.paused_at == (route, pb.t):
                self.running, self.paused_at = True, None
                self.mixer.resume()
                self._clock(True)
            else:
                self.rebuild(route, pb.t)
            self.prev_hold = pb.hold
            return
        if route != self.route or pb.t + 1 < self.last_t:
            self.rebuild(route, pb.t)
            return
        self._step(self.last_t, pb.t)
        if (self.prev_hold == 'click' and pb.hold != 'click' and self.voice is not None
                and self.info.get(self.voice, {}).get('beat') == pb.held_beat):
            self._fade(self.voice, 0)                                        # 点击继续：这一句人声到此为止
            self.voice = None
        self.prev_hold = pb.hold
        self.last_t = pb.t

    # ---- 自动播放等配音（PlaybackController 调用）
    def voice_wait(self, B):
        inf = self.info.get(self.voice)
        if not self.enabled or not self.running or inf is None or inf['beat'] != B.b.get('id') or self.pb.held_beat == inf['beat']:
            return False
        if inf['state'] == 'wait':
            if self.now() - inf['req'] < VOICE_START_MS:
                return True
            self._fail(self.voice, f'配音 {VOICE_START_MS // 1000} 秒内没能开始，不再等这一句')
            return False
        return inf['state'] == 'play' and self.mixer.alive(self.voice)

    def voice_skip(self):
        if self.voice is not None:
            self._fade(self.voice, 0)
            self.voice = None

    # ---- 时钟
    def now(self):
        return self._ac + ((time.monotonic() - self._ac_t) * 1000 if self._ac_t is not None else 0.0)

    def _clock(self, on):
        if on and self._ac_t is None:
            self._ac_t = time.monotonic()
        elif not on and self._ac_t is not None:
            self._ac, self._ac_t = self.now(), None

    # ---- 重建与经过的节拍
    def rebuild(self, route, t0):
        self.stop_all()
        if callable(self.on_start):
            self.on_start()
        self.cache.retry_failed()                 # 作者再按「播放」：之前读失败的可以重新读
        self.route, self.last_t, self.running, self.msg = route, t0, True, ''
        self.mixer.resume()
        self._clock(True)
        assets, bgm, loops = self.assets() or {}, None, []
        cy = self.carry if self.carry and self.carry.get('visit') == getattr(self.pb, 'visit', None) else None
        if cy:                                     # 连播带进这个场景的音乐 / 循环音效：从进入时的位置接着算
            bgm = dict(cy['bgm'], t0=-cy['bgm']['pos']) if cy.get('bgm') else None
            loops = [dict(x, t0=-x['pos']) for x in cy['se']]
        for B in self.pb.T.beats:                  # ① 已经过去的：只重放音乐与循环音效的状态（不出声的部分不补）
            if B.start >= t0:
                break
            for a in self._acts(B.b):
                q, d = a['p'], assets.get(a['p'].get('asset'))
                if a['type'] == 'bgm':
                    if q.get('op') == 'play' and bgm and d is not None and AIO.key_of(bgm['d']) == AIO.key_of(d):
                        continue
                    if q.get('op') in ('play', 'restart'):
                        bgm = {'d': d, 'id': q.get('asset'), 'gain': _vol(q.get('volume')), 'loop': bool(q.get('loop')), 't0': B.start}
                    elif q.get('op') == 'volume' and bgm:
                        bgm['gain'] = _vol(q.get('volume'))
                    elif q.get('op') == 'stop':
                        bgm = None
                elif a['type'] == 'se':
                    if q.get('op') == 'stop':
                        loops = [x for x in loops if not _stop_matches(a, x['d'] or {})]
                    elif q.get('op') == 'play' and q.get('loop'):
                        loops.append({'d': d, 'id': q.get('asset'), 'gain': _vol(q.get('volume')), 't0': B.start})
        if bgm:
            self.bgm = self._start('bgm', bgm['d'], bgm['id'], bgm['gain'], bgm['loop'], 0, t0 - bgm['t0'])
        for x in loops[-MAX_SE:]:
            cid = self._start('se', x['d'], x['id'], x['gain'], True, 0, t0 - x['t0'])
            if cid is not None:
                self.se.append(cid)
        for B in self.pb.T.beats:                  # ② 正好从这一拍开头：这一拍照常执行（含人声）
            if B.start == t0:
                self._beat(B)
        self._prefetch(t0)
        self.changed.emit()

    def _step(self, t_prev, t_now):
        for B in self.pb.T.beats:
            if t_prev < B.start <= t_now:
                self._beat(B)

    @staticmethod
    def _acts(b):
        return [a for a in b.get('actions') or [] if M.is_obj(a) and a.get('target') == 'audio' and M.is_obj(a.get('p'))]

    def _beat(self, B):
        b = B.b
        if self.voice is not None:                 # 离开上一拍：那一句人声停下
            self._fade(self.voice, 0)
            self.voice = None
        vo = b.get('voice') if b.get('kind') == 'line' and M.is_obj(b.get('voice')) else None
        assets = self.assets() or {}
        if vo:
            self.voice = self._start('voice', assets.get(vo.get('asset')), vo.get('asset'), _vol(vo.get('volume')), False, 0, 0,
                                     beat=b.get('id'))
        for a in self._acts(b):
            self._cmd(a, assets)

    def _cmd(self, a, assets):
        q, dur = a['p'], a.get('dur') if M.is_int(a.get('dur')) and a['dur'] > 0 else 0
        d = assets.get(q.get('asset')) if q.get('op') in ('play', 'restart') else None
        if a['type'] == 'bgm':
            cur = self.info.get(self.bgm)
            if q.get('op') == 'play' and cur and d is not None and cur['key'] == AIO.key_of(d):
                return                              # 同一首仍占着音乐声道：继续，不从头、不改参数
            if q.get('op') in ('play', 'restart'):
                self._fade(self.bgm, dur)
                fi = q.get('fadeInMs') if M.is_int(q.get('fadeInMs')) else 0
                self.bgm = self._start('bgm', d, q.get('asset'), _vol(q.get('volume')), bool(q.get('loop')), fi, 0)
            elif q.get('op') == 'volume' and cur:
                cur['gain'] = _vol(q.get('volume'))
                if cur['state'] == 'play':
                    self.mixer.ramp(self.bgm, cur['gain'], dur)
            elif q.get('op') == 'stop':
                self._fade(self.bgm, dur)
                self.bgm = None
            return
        if a['type'] != 'se':
            return
        if q.get('op') == 'stop':
            keep = []
            for cid in self.se:
                asset = self.info.get(cid, {}).get('d') or {}
                if not _stop_matches(a, asset):
                    keep.append(cid)
                else:
                    key = f"{asset.get('archive')}/{asset.get('resource')}"
                    self._fade(cid, a.get('resourceFadeMs', {}).get(key, dur))
            self.se = keep
        elif q.get('op') == 'play':
            cid = self._start('se', d, q.get('asset'), _vol(q.get('volume')), bool(q.get('loop')), dur, 0)
            if cid is not None:
                self.se.append(cid)
            if len(self.se) > MAX_SE:
                self._fade(self.se.pop(0), 0)
                self._say(f'试演里最多同时 {MAX_SE} 个音效，停掉了最早的一个')

    # ---- 声道
    def _start(self, kind, d, asset, gain, loop, fade, offset, beat=None):
        if not asset:                             # 没有指定声音（例如没有配音的台词）：不开声道，也不提示
            return None
        cid = next(self._ids)
        inf = self.info[cid] = {'kind': kind, 'd': d, 'asset': asset, 'key': AIO.key_of(d), 'gain': gain, 'loop': loop, 'fade': fade,
                                'offset': max(0.0, float(offset)), 'req': self.now(), 'beat': beat, 'state': 'wait', 'gen': self.gen,
                                'name': (d or {}).get('name') or str(asset)}
        if d is None:
            self._fail(cid, f'「{M.trunc(str(asset), 20)}」不在声音登记里，没有放')
            return cid
        st, v = self.cache.state(d)
        if st == 'ok':
            self._begin(cid, v)
        elif st == 'err':
            self._fail(cid, f'「{M.trunc(inf["name"], 20)}」读不到：{v}')
        else:
            self.cache.request(d)
        return cid

    def _begin(self, cid, entry):
        inf = self.info.get(cid)
        if inf is None or inf['state'] != 'wait' or inf['gen'] != self.gen:
            return
        late = max(0.0, self.now() - inf['req'])
        if inf['kind'] == 'se' and not inf['loop'] and late > LATE_MS:
            inf['state'] = 'done'                     # 读得太晚的一次性音效不补放
            return
        off = 0 if inf['kind'] == 'voice' else AO.ms_frames(inf['offset'] + late)
        frames = entry['frames']
        if not inf['loop'] and off >= frames:
            inf['state'] = 'done'                     # 按时间已经放完（非循环）：不放
            return
        fade, start, gone = inf['fade'], 0.0, (0.0 if inf['kind'] == 'voice' else late)
        if fade > 0 and gone > 0:                     # 读取晚到：淡入按命令开始的时刻接着算（剩下的部分照常淡入）
            fade, start = (0, 0.0) if gone >= fade else (fade - gone, inf['gain'] * gone / fade)
        self.mixer.add(cid, entry['path'], frames, inf['gain'], inf['loop'], fade, off, start)
        inf['state'] = 'play'

    def _fade(self, cid, ms):
        inf = self.info.get(cid)
        if inf is None:
            return
        if inf['state'] == 'play':
            self.mixer.ramp(cid, 0.0, ms, release=True)
        inf['state'] = 'done' if inf['state'] in ('wait', 'play') else inf['state']

    def _fail(self, cid, why):
        inf = self.info.get(cid)
        if inf is not None:
            inf['state'] = 'err'
        self._say(why)

    def _say(self, why):
        if why != self.msg:
            self.msg = why
            self.changed.emit()

    def _ready(self, key):
        for cid, inf in list(self.info.items()):
            if inf['key'] == key and inf['state'] == 'wait' and inf['gen'] == self.gen:
                st, v = self.cache.state(inf['d'])
                if st == 'ok':
                    self._begin(cid, v)
                elif st == 'err':
                    self._fail(cid, f'「{M.trunc(inf["name"], 20)}」读不到：{v}')
        self.changed.emit()

    def _prefetch(self, t0):
        """接下来要用的声音先排队准备（到下一个选项为止、最多几段；不读没有展开的分支）。"""
        assets, seen = self.assets() or {}, set()
        for B in self.pb.T.beats:
            if B.start < t0:
                continue
            ids = [a['p'].get('asset') for a in self._acts(B.b) if a['p'].get('op') in ('play', 'restart')]
            if B.b.get('kind') == 'line' and M.is_obj(B.b.get('voice')):
                ids.append(B.b['voice'].get('asset'))
            for i in ids:
                d = assets.get(i)
                if d is not None and AIO.key_of(d) not in seen and len(seen) < PREFETCH_MAX:
                    seen.add(AIO.key_of(d))
                    self.cache.request(d)
            if B.b.get('kind') == 'choice':
                break

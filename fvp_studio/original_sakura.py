"""Verified Sakura story spans, with optional address-indexed Chinese text."""
import copy
import struct
import zlib
from functools import lru_cache
from pathlib import Path

from .native_import_size_discovery import NativeSizeDiscoveryError, remember_rule_source
from .original_sakura_catalog import (
    FULL_NUMBER_START,
    load_catalog,
    scan_full_rows,
    speaker_display_name,
)
from .original_sakura_full import CAM_DEFAULT_MS, _SakuraFullBuilder
from .sakura_motion import gesture
from .original_scene_import import _source_call
from .original_timeline_import import _OriginalTimelineBuilder, _DEFAULT_CAMERA, _graphic_def

PRINT = 0x4CEFD
MUSIC = 0x36654
# Dialogue numbers are local to the corresponding story function.
SPANS = ((1, 11, 0xA1D50, 0xA1FDA, "序章"), (47, 68, 0xDBDBF, 0xDC284, "列车"),
         (827, 885, 0x12E53A, 0x12F6A8, "车厢牌局"))
PORTRAITS = {0x1FEC5: (2, 2, 0, 1), 0x24C3D: (3, 2, 0, 1), 0x2A389: (4, 2, 0, 1),
             0x1941B: (1, 1, 4, 45), 0x1DCA9: (1, 3, 4, 11), 0x1DC5F: (1, 3, 4, 9)}
PORTRAITS.update({
    0x1EA89: (2, 1, 0, 29), 0x202D1: (2, 2, 0, 29), 0x1E711: (2, 1, 0, 5),
    0x21835: (2, 3, 0, 1), 0x218C9: (2, 3, 0, 5), 0x1FF59: (2, 2, 0, 5),
    0x204D7: (2, 2, 0, 43), 0x30E7D: (6, 2, 6, 3), 0x30EC7: (6, 2, 6, 5),
    0x310CD: (6, 2, 6, 19), 0x2F7A7: (6, 1, 6, 21),
    0x345FD: (9, 1, 2, 33), 0x347B9: (9, 3, 2, 1),
})
NAMES = {1: "クロ", 2: "ハル", 3: "千和", 4: "姫織", 6: "十夜", 9: "ナナ", 99: "大雅"}
CHINESE = {1: "小黑", 2: "春", 3: "千和", 4: "姬织", 6: "十夜", 9: "七七", 99: "大雅"}
SPEAKERS = {4: 1, 0xDC: 2, 0x43A: 6, 0x6C2: 9, 0x1918: 99}
POSES = {1: "基", 2: "喜", 3: "悲"}
# Generated per-actor wrappers take ten arguments and add four fixed selectors.
def _wrapper(identity):
    return (bytes((1, 10, 0)) + b"".join(bytes((12, v)) for v in identity)
            + b"".join(bytes((16, v)) for v in range(245, 255))
            + struct.pack("<BIB", 2, 0x58B8C, 4))


@lru_cache(maxsize=2)
def _translations(raw):
    if len(raw) < 16:
        raise ValueError("汉化补丁缺少文件头。")
    version, stamp, size, packed = struct.unpack_from("<4I", raw)
    if version or size > 16_000_000 or packed != len(raw)-16:
        raise ValueError("不能识别这个版本的 patch.dat。")
    dec = zlib.decompressobj()
    blob = dec.decompress(raw[16:], size+1)
    if not dec.eof or dec.unused_data or len(blob) != size or size < 4:
        raise ValueError("汉化文本表不完整。")
    vals = {}
    pos = 4
    for _ in range(struct.unpack_from("<I", blob)[0]):
        if pos+6 > size:
            raise ValueError("汉化记录缺少地址或长度。")
        addr, length = struct.unpack_from("<IH", blob, pos)
        pos += 6
        if pos+length > size or (length and blob[pos+length-1]) or addr in vals:
            raise ValueError(f"汉化记录 0x{addr:X} 长度或地址异常。")
        # Older patches mark untranslated records with length zero (no NUL).
        vals[addr] = blob[pos:pos+length-1] if length else None
        pos += length
    if pos != size:
        raise ValueError("汉化记录数与文件不符。")
    return vals


def patch_text(raw, edits):
    vals = _translations(raw)
    if not edits.keys() <= vals.keys():
        raise ValueError("改动的台词没有对应的汉化记录。")
    blob = bytearray(struct.pack("<I", len(vals)))
    for address, value in vals.items():
        if value is None:
            blob.extend(struct.pack("<IH", address, 0))
            continue
        if address in edits:
            value = edits[address].encode("gbk")
            if len(value) >= 65535 or b"\0" in value:
                raise ValueError("汉化台词过长或含有空字符。")
        blob.extend(struct.pack("<IH", address, len(value)+1))
        blob.extend(value)
        blob.append(0)
    packed = zlib.compress(blob)
    return raw[:8] + struct.pack("<II", len(blob), len(packed)) + packed


def _translate_rows(rows, catalog, table):
    out = []
    speakers = catalog.speaker_wrappers
    for row in rows:
        item = dict(row)
        address = row["source"]["text_slot_offset"] + 2
        raw_text = table.get(address)
        if raw_text is None:
            raise ValueError(f"第 {row['number']} 句缺少汉化文本，不能混入日文。")
        item["text"] = raw_text.decode("gbk")
        if row["speaker"]:
            if row["number"] < FULL_NUMBER_START:
                item["speaker"] = (
                    CHINESE[row["speakerId"]]
                    if "speakerId" in row
                    else table[0x7B].decode("gbk").strip()
                )
            else:
                calls = row["functions"]["source_ref"]["calls"]
                spk_call = next((c for c in reversed(calls[:-1]) if c["target"] in speakers), None)
                if spk_call is not None:
                    item["speaker"] = speaker_display_name(
                        speakers[spk_call["target"]], spk_call["literal_arguments"], table
                    )
        out.append(item)
    return out


# Read-only cache of the source bytes and their decoded/translated rows. The key is
# the resolved HCB and patch path plus size and mtime, so an edited file is reread
# and Sakura.hcb / patch.dat never share rows. Callers always get fresh row dicts.
def _load(path):
    path = Path(path).resolve(strict=True)
    patch = path if path.name.lower() == "patch.dat" else None
    if patch:
        path = path.with_name("Sakura.hcb")
    stat = path.stat()
    if path.name.lower() != "sakura.hcb" or stat.st_size != 5002852:
        raise ValueError("请选择《樱花萌放》Sakura.hcb 或同目录的 patch.dat。")
    pstat = patch.stat() if patch else None
    key = (str(path), stat.st_size, stat.st_mtime_ns,
           str(patch) if patch else None, pstat and (pstat.st_size, pstat.st_mtime_ns))
    return _load_version(path, patch, key)


@lru_cache(maxsize=2)
def _load_version(path, patch, key):
    data = path.read_bytes()
    identity = f"sakura-{key[1]}-{key[2]}"
    base_rows = _decode(data)
    raw = None
    if patch:
        identity += f"-chs-{key[4][1]}"
        raw = patch.read_bytes()
        rows = tuple(_translate_rows(base_rows, load_catalog(data), _translations(raw)))
    else:
        rows = base_rows
    return data, identity, rows, raw


def read_prologue(path):
    data, identity, rows, _ = _load(path)
    return data, identity, [dict(r) for r in rows]


@lru_cache(maxsize=1)
def _decode(data):
    catalog = load_catalog(data)
    doc = catalog.doc
    functions = catalog.functions
    for addr, identity in PORTRAITS.items():
        if not data.startswith(_wrapper(identity), addr):
            raise ValueError(f"立绘函数 0x{addr:X} 与此版本不匹配。")
    snow = catalog.particle_presets.get(20000100)
    if (catalog.particles_start, catalog.particles_stop) != (0x6C5A4, 0x6C5D5) or not snow:
        raise ValueError("没有找到原作暴雪的两层粒子。")
    streaks = catalog.particle_presets.get(10000200)
    if streaks != ["particle000", "particle000"]:
        raise ValueError("车厢牌局的车外粒子预设与原作不一致。")
    rows = []
    for first, last, start, end, label in SPANS:
        writes = []
        calls, args, number, slot = [], [], first, None
        for ins in doc.instructions:
            if ins.offset < start:
                continue
            if ins.offset >= end:
                break
            op = ins.mnemonic
            if op == "push_string" and slot is None:
                slot, line = ins.offset, ins.text
                args.append({"text_slot_offset": slot})
            elif op == "push_nil":
                args.append(None)
            elif op in ("push_i8", "push_i16", "push_i32"):
                args.append(ins.operands["value"])
            elif op == "neg" and args and type(args[-1]) is int:
                args[-1] *= -1
            elif op == "add" and len(args) >= 2 and all(type(a) is int for a in args[-2:]):
                args[-2:] = [sum(args[-2:])]
            elif op == "pop_global" and ins.offset in (0x12EF32, 0x12EF38, 0x12F041):
                writes.append((ins.operands["value"], args.pop()))
            elif op == "call":
                target = ins.operands["target"]
                call = _source_call(ins, args)
                if writes:
                    expected = {0x6C5A4: [(942, 1), (943, 1100)], 0x6C5D5: [(942, 0)]}
                    if writes != expected.get(target):
                        raise ValueError("车外粒子的开关参数已变化。")
                    call["particleSetup"] = [list(w) for w in writes]
                    writes = []
                if target in PORTRAITS and args[0] != -10:
                    call.update(native_identity=list(PORTRAITS[target]), event_kind="portrait_show")
                calls.append(call)
                if target == PRINT:
                    flag = -1 if ins.offset == 0x12EFB1 else None
                    if slot is None or args != [{"text_slot_offset": slot}, None, None, None, flag]:
                        raise ValueError(f"第 {number} 句的显示参数未识别。")
                    who = next((SPEAKERS[c["target"]] for c in calls if c["target"] in SPEAKERS), None)
                    name = NAMES.get(who, "")
                    rows.append(dict(number=number, speaker=name, text=line, section=label,
                                     source=dict(text_slot_offset=slot, resolved_text_offset=slot),
                                     functions=dict(source_ref=dict(calls=calls))))
                    if label == "车厢牌局" and who:
                        rows[-1]["speakerId"] = who
                    number += 1
                    slot, calls = None, []
                args = []
            else:
                raise ValueError(f"{label} 0x{ins.offset:X} 存在未识别指令。")
        if number != last+1 or args or calls or rows[-1]["functions"]["source_ref"]["calls"][-1]["offset"] != end-5:
            raise ValueError(f"{label} 起止位置有变化，已停止导入。")
    rows.extend(scan_full_rows(catalog))
    # The picker can still show dialogue if the portrait rules are unsupported.
    # Reuse the particle scan while the parsed script is alive.
    try:
        remember_rule_source(doc, functions)
    except NativeSizeDiscoveryError:
        pass
    return tuple(rows)


class _SakuraBuilder(_OriginalTimelineBuilder):
    def body(self, who, pose, frame):
        outfit = {1: "フード", 6: "私服ネコ", 9: "車掌服"}.get(who, "制服")
        name = f"CHR_{NAMES[who]}_{POSES[pose]}_{outfit}L"
        reg = self._register_portrait(who, name)
        if not reg or not 0 <= frame < reg[2]["image"]["expression_count"]:
            raise ValueError(f"找不到原作立绘或表情 {name} #{frame}。")
        self._cast_by_id[reg[0]]["name"] = self.names[who]
        return reg

    def actor(self, who, pose, frame, position, initial=False, *, z=1200, dx=0, dy=0):
        char, body, meta = self.body(who, pose, frame)
        image = meta["image"]
        # Sakura M uses RS 600 and subtracts 400 from the supplied Z.
        pivot_y = {3: 777, 6: 850, 9: 825}.get(who, 775)
        x = (335, 0, -335)[position] + dx
        scale = 600 / (z - 400)
        placement = dict(x=round(640 + (x+image["offset_x"]+image["width"]/2-1100)*scale),
                         bottomY=round(360 + (dy+image["offset_y"]+image["height"]-pivot_y)*scale),
                         height=round(image["height"]*scale), depth=1000)
        # A later entrance can have a different mark and body after the cut.
        if who in self.scene_actors:
            outgoing = self.scene_actors.pop(who)
            self.scene_actors[outgoing["key"]] = outgoing
        a = self._ensure_scene_actor(who, char_id=char, body_id=body, expr=frame,
                                     placement=placement, at_start=initial)
        if f"a{who}" in self.scene_actors:
            a["key"] += "-return"
        a["originalDepth"] = z - 400
        return a["key"]

    def fx(self):
        images = [f"bu_effect22_L_{i}" for i in range(1, 5)]
        for name in images:
            self._image(name)
        return dict(op="start", preset=22, loop=True, images=images)

    def background(self, resource):
        uid = self._register_background(resource, "graph_bg.bin")
        if not uid:
            raise ValueError("原作背景不可用：" + resource)
        return uid

    def train_cg(self, resource="ETC_e203b"):
        key = "orig-cg-train"
        g = self.runtime.graphics.graphic("sakura", "cg", "graph_vis.bin", resource)
        self.external_graphics[key] = _graphic_def(g)
        return key

    @staticmethod
    def camera(x, y, z):
        # The background plane is at 2000. The actor plane is projected independently.
        return dict(cx=640+x/2, cy=360+y/2, zoom=200000/(2000-z))

    def card_setup(self, setup, inherited):
        # The section begins after the camera change and Nana's exit at 826.
        if self.first <= 863:
            self.setup_bg = self.background("BG081_000")
            inherited.extend([("bgm", 10), ("env", 75)])
            poses = {2: (2, 13, 1, 0, 25)}
            setup["originalCamera"] = self.camera(0, -40, 50)
        elif self.first <= 865:
            setup["cg"] = self.train_cg("ETC_e203c")
            inherited.append(("se", 66))
            return
        else:
            self.setup_bg = self.background("BG081_000")
            inherited.extend([("bgm", 12), ("env", 75)])
            poses = {}
        for row in self.rows:
            if not 827 <= row["number"] < self.first:
                continue
            for c in row["functions"]["source_ref"]["calls"]:
                target, args = c["target"], c["literal_arguments"]
                if target == 0x104E8:
                    poses.clear()
                    setup.pop("originalCamera", None)
                if target in PORTRAITS:
                    who, pose, _, frame = PORTRAITS[target]
                    mark = (args[1], args[4] or 0, args[5] or 0) if args[0] == 0 else poses[who][2:]
                    poses[who] = (pose, frame, *mark)
        for who, (pose, frame, position, dx, dy) in poses.items():
            self.actor(who, pose, frame, position, True, z=1100, dx=dx, dy=dy)

    def make(self, label, chinese):
        self.names = CHINESE if chinese else NAMES
        first = self.first
        setup = {}
        inherited = []
        if 2 <= first <= 6:
            setup["originalWhite"] = True
            inherited.append(("bgm", 19))
        if 7 <= first <= 11:
            self.setup_bg = self.background("BG045_000")
            for who, position in ((2, 2), (3, 0), (4, 1)):
                self.actor(who, 2, 1, position, True)
            setup["actorFx"] = dict(target="a2", p=self.fx())
            inherited.extend([("bgm", 2), ("env", 30)])
        cards = label == "车厢牌局"
        if cards:
            self.card_setup(setup, inherited)
        elif first >= 47:
            inherited.append(("bgm", 25))
            if first == 47:
                inherited.append(("se", 56))
            if 47 < first <= 57:
                setup["cg"] = self.train_cg()
                inherited.extend([("se", 57), ("se", 264)])
            if first > 57:
                self.setup_bg = self.background("BG081_000")
                pose, frame = (1, 45) if first <= 63 else (3, 11 if first <= 65 else 9)
                self.actor(1, pose, frame, 1, True)
                inherited.append(("env", 75))
        current_body = {i: a["body"] for i, a in self.scene_actors.items()}
        for row in self.rows:
            n = row["number"]
            if row["section"] != label or n > self.last:
                continue
            calls = row["functions"]["source_ref"]["calls"]
            if n < first:
                for c in calls:
                    if cards and c["target"] == 0x104E8:
                        setup.pop("originalCamera", None)
                    if c["target"] in (0x5261B, 0x526A3):
                        setup["originalCamera"] = self.camera(*c["literal_arguments"][:3])
                continue
            actions = []
            serial = 0
            prelude = 0
            def add(target, kind, params, dur=0, **extra):
                nonlocal serial
                serial += 1
                actions.append(dict(id=f"act-{n}-{serial}", target=target, type=kind, p=params, dur=dur,
                                    curve=2 if kind == "particle" else 3, **extra))

            def sound(kind, num, dur=0, stop=False):
                archive = "se_env.bin" if kind == "env" else kind+".bin"
                typ = "bgm" if kind == "bgm" else "se"
                if stop:
                    stop_fields = dict(stopArchive=archive, stopResource=f"{num:03}") if num else {}
                    add("audio", typ, dict(op="stop", asset=None, volume=0, loop=False), dur, **stop_fields)
                    return
                aid = self._lookup_audio(typ, (archive,), [f"{num:03}"])
                if not aid:
                    raise ValueError(f"找不到 {archive} 内的 {num:03}。")
                add("audio", typ, dict(op="play", asset=aid, volume=100,
                                       loop=kind != "se" or num in (56, 66, 264)), dur)

            def snow(start):
                if start:
                    self._image("particle000" if cards else "snow300")
                add("stage", "particle", dict(op="start" if start else "stop",
                    preset=(10000200 if cards else 20000100) if start else None, targetId="original:Sakura.hcb"))

            if n == first:
                for kind, num in inherited:
                    sound(kind, num)
                if 47 < first < 57 or (cards and 863 < first <= 865):
                    snow(True)
            part = []
            speaker, voice = "narration", None
            for c in calls:
                t, args = c["target"], c["literal_arguments"]
                part.append(c)
                if t == PRINT:
                    break
                if t == 0x1052C and not args and n == 1:
                    continue
                if t == 0x55D3D and args == [0, args[1]] + [None]*7:
                    prelude += 1
                    method = {1: "white_out", 6: "reveal"}.get(n, "dissolve")
                    if n == 863:
                        method = "black_out" if prelude == 1 else "reveal"
                    bid = f"b-pre-{n}" if prelude == 1 else f"b-pre-{n}-{prelude}"
                    beat = dict(id=bid, originalLine=n, originalPrelude=True, kind="transition",
                                method=method, dur=args[1], actions=actions, originalCalls=part, originalUnmapped=[])
                    if n in (57, 865) or (n == 863 and prelude == 2):
                        beat["stageSetup"] = ["clearStage"]
                    self.beats.append(beat)
                    actions, part = [], []
                elif cards and t == 0x104E8 and not args:
                    for who in current_body:
                        add(self.scene_actors[who]["key"], "exit", dict(preset="fade"), 1550)
                    current_body.clear()
                elif cards and t == 0x4B836 and args == [None, None, 1, None, None]:
                    sound("env", None, 0, True)
                    actions[-1]["stopArchive"] = "se_env.bin"
                elif cards and t == 0x529E4 and not args:
                    add("camera", "camera", self.camera(0, 0, 0))
                elif cards and t == 0xEE31 and args == [0, 0, 0, 1900, None, None]:
                    add("stage", "cg", dict(cg=self.train_cg("ETC_e203c")))
                elif cards and t == 0x365C8 and args == [None]:
                    sound("bgm", 12)
                elif cards and t == 0x822AD and args == [6, 1, None, None, None]:
                    path = gesture(args, self.scene_actors[6]["originalDepth"])
                    add("a6", "move", dict(x=None, y=None, segments=path),
                        sum(step["dur"] for step in path), originalMotion=c["offset"])
                elif t in (MUSIC, 0x36500) and args == [None]:
                    sound("bgm", 19 if t == MUSIC else 2)
                elif t == 0x5525F and args == [None]:
                    sound("bgm", None, 4500, True)
                elif t in (0x12F3D, 0x14A8D) and args == [None]*10:
                    bg, env = ("BG045_000", 30) if t == 0x12F3D else ("BG081_000", 75)
                    add("stage", "bg", dict(bg=self.background(bg)))
                    sound("env", env)
                elif t == 0xEDFB and args == [0]+[None]*5:
                    add("stage", "cg", dict(cg=self.train_cg()))
                elif t == 0x550BF and args == [None]:
                    sound("env", None, 2000, True)
                    actions[-1]["stopArchive"] = "se_env.bin"
                elif cards and t == 0x547D2 and args == [66, 1, None, None, 2000]:
                    sound("se", 66, 2000)
                elif t == 0x547D2 and len(args) == 5 and args[3:] == [None, None]:
                    sound("se", args[0], args[1] if args[2] == 0 else 0, args[2] == 0)
                elif t == 0x6C5A4 and args == [10000200 if cards else 20000100, None]:
                    snow(True)
                elif t == 0x6C5D5 and args == [None]:
                    snow(False)
                elif cards and t == 0x526A3 and args[3:] == [550] + [None]*8:
                    add("camera", "camera", self.camera(*args[:3]), args[3]-25)
                elif t in (0x5261B, 0x526A3) and args[3:] == [None]*(1 if t == 0x5261B else 9):
                    add("camera", "camera", self.camera(*args[:3]), 0 if t == 0x5261B or n == 6 else CAM_DEFAULT_MS)
                elif t in PORTRAITS:
                    who, pose, outfit, frame = PORTRAITS[t]
                    if args == [-10]+[None]*9:
                        # 0x58B9C returns after updating the gallery record.
                        continue
                    if args == [None]*10:
                        old = self.scene_actors[who]
                        _, body, _ = self.body(who, pose, frame)
                        if current_body[who] == body:
                            add(old["key"], "expr", dict(expr=frame), 150 if cards else 0)
                        else:
                            add(old["key"], "swap", dict(body=body, policy="keep", expr=frame), 325 if cards else 0)
                            current_body[who] = body
                    elif cards and args[:4] == [0, args[1], None, 1100] and args[6:] == [None, args[7], None, None]:
                        key = self.actor(who, pose, frame, args[1], z=1100, dx=args[4] or 0, dy=args[5] or 0)
                        current_body[who] = self.scene_actors[who]["body"]
                        add(key, "enter", dict(preset="fade"), 325)
                    elif args == [0, args[1], None, 1200, None, None, None, 0 if who == 1 else 4, None, None]:
                        key = self.actor(who, pose, frame, args[1])
                        current_body[who] = self.scene_actors[who]["body"]
                        add(key, "enter", dict(preset="cut"))
                    else:
                        raise ValueError(f"第 {n} 句的立绘位置或动作未识别。")
                elif t == 0x56FB6 and args == [2, 22, -1, None]:
                    add("a2", "actorFx", self.fx())
                elif t == 0x1918 and args == [None]*5:
                    speaker = "you"
                elif t in SPEAKERS and args[1:] == [None, None]:
                    who = SPEAKERS[t]
                    if who == 1 and who not in self.scene_actors:
                        self.body(1, 1, 1)
                    speaker = f"native-actor-{who}"
                    if args[0] is not None:
                        aid = self._lookup_audio("voice", ("voice.bin",), [f"{args[0]:08}"])
                        if not aid:
                            raise ValueError(f"第 {n} 句缺少原作配音。")
                        voice = dict(asset=aid, volume=100)
                else:
                    raise ValueError(f"第 {n} 句 0x{c['offset']:X} 的演出未转换。")
            beat = dict(id=f"b-line-{n}", originalLine=n, kind="line", speaker=speaker,
                        text=row["text"], check="", actions=actions, originalCalls=part, originalUnmapped=[])
            if voice:
                beat["voice"] = voice
            self.beats.append(beat)
        doc = self._project(_DEFAULT_CAMERA, title=f"樱花萌放 · {label}")
        self.external_sources["sakura"]["name"] = "樱花萌放"
        next(iter(doc["project"]["scenes"].values()))["setup"].update(setup)
        if chinese:
            doc["project"]["originalHcb"]["translation"] = "patch.dat"
        return doc


def make_prologue(path, first, last, rows):
    path = Path(path).resolve(strict=True)
    source = path.with_name("Sakura.hcb") if path.name.lower() == "patch.dat" else path
    chinese = source != path
    label = next((name for lo, hi, _, _, name in SPANS if lo <= first <= last <= hi), None)
    if label:
        builder = _SakuraBuilder(source.parent, str(source), first, last, "sakura", rows)
        try:
            return builder.make(label, chinese)
        finally:
            builder.close()

    selected = [r for r in rows if first <= r["number"] <= last]
    expected_len = last - first + 1
    if (
        first < FULL_NUMBER_START
        or last < first
        or len(selected) != expected_len
        or [r["number"] for r in selected] != list(range(first, last + 1))
    ):
        raise ValueError("请选择同一章节/函数内的一段连续台词。")
    sections = {r["section"] for r in selected}
    if len(sections) != 1:
        raise ValueError("所选台词跨越了多个章节/函数，请在同一段内选择连续区间。")
    full_label = next(iter(sections))
    # Same bytes objects as the picker read: the catalog/translation caches hit at once.
    data, _, _, raw = _load(path)
    catalog = load_catalog(data)
    patch_table = _translations(raw) if chinese else None
    builder = _SakuraFullBuilder(source.parent, str(source), first, last, rows, catalog, patch_table)
    try:
        return builder.make(full_label, chinese)
    finally:
        builder.close()


def change_face(data, call, frame):
    who, pose, outfit, old = call["native_identity"]
    if type(frame) is not int or not 0 <= frame <= 127:
        raise ValueError("表情编号超出原作范围。")
    target = call["target"] + (frame-old)*len(_wrapper((who, pose, outfit, old)))
    if not data.startswith(_wrapper((who, pose, outfit, frame)), target):
        raise ValueError("没有找到同角色、姿势及服装的表情函数。")
    pos = call["offset"]+1
    return data[:pos] + struct.pack("<I", target) + data[pos+4:]


def change_music(data, track, site=0xA1D67):
    # Each original music wrapper also unlocks its own sound gallery entry.
    # Only redirect to a wrapper with the exact same one-argument contract.
    offset = MUSIC + (track - 19) * 20
    if 1 <= track <= 127 and data[offset:offset+20] == struct.pack(
            "<5BHBb6BIB", 1, 1, 0, 9, 21, 2027+track, 12, track, 8, 8, 16, 254, 8, 2, 0x5511C, 4):
        if data[site] != 2:
            raise ValueError("原作配乐调用位置无效。")
        return data[:site+1] + struct.pack("<I", offset) + data[site+5:]
    raise ValueError("没有找到与这首配乐对应的序章原作函数。")

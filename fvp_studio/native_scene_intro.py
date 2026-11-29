"""Reviewed Hoshimemo HD opening layout, bound to the current parsed image.

The clean-image identity is already cached by HcbDocument. No extra file hash
pass is performed here. The paired Chinese overlay re-encodes one punctuation
string. All remaining bytes of every dependency must match the clean image.
"""
from copy import deepcopy
import struct

from .hoshimemo_scene_hook import HOSHIMEMO_SCENE_HOOK_ABI, _call, _push_global
from .native_script_state import NativeScriptStateClosure
from .portrait_emitter import _encode_push

SCHEMA = 'fvp-native-scene-intro/1'
MODE_HELPER = 0x4B979
MODE_GLOBAL = 859
# Same line-breaking characters in the reviewed Chinese layout, including
# the final ideographic space. The instruction length and offsets are fixed.
INTRO_PUNCTUATION = (0x4F101, "“”。、？！」』☆）\u3000", "gbk")


class NativeSceneIntro:
    def __init__(self, target, output):
        context = target.context
        source, analysis, abi = context.document, context.analysis_document, context.abi
        reviewed = HOSHIMEMO_SCENE_HOOK_ABI
        if (analysis.source_sha256 != reviewed.clean_source_sha256
                or abi.print_target != reviewed.print_target
                or abi.wait_target != reviewed.wait_target
                or abi.print_argument_count != 4 or abi.print_includes_wait):
            raise ValueError('此目标尚未绑定原作引言布局；当前仅开放已审核的星空 HD 原版及其配对汉化脚本。')
        self.closure = NativeScriptStateClosure(source, analysis, [MODE_HELPER],
            runtime_context=context, reencoded_literal=INTRO_PUNCTUATION)
        self.snapshot = self.closure.compile_snapshot(source)
        if MODE_GLOBAL not in self.closure.global_ids:
            raise ValueError('原作引言模式变量不在已绑定的恢复范围。')
        table = {s.name: (i, s.args) for i, s in enumerate(source.header.syscalls)}
        if len(table) != len(source.header.syscalls) or table.get('TextSpeed', (None, None))[1] != 2:
            raise ValueError('原生引言文字速度调用未匹配。')
        self.speed_index = table['TextSpeed'][0]
        self.source_size = len(source.original_bytes)
        self.output, self.active, self.operations = output, False, []

    def begin(self):
        if not self.active:
            self.output.extend(_encode_push(1, 'shift_jis') + _encode_push(-1, 'shift_jis') + _call(MODE_HELPER))
            self.active = True
            self.operations.append(dict(op='enter', helper=MODE_HELPER, arguments=[1, -1]))

    def after_prepare(self, event):
        speed = event['native_presentation']['textSpeed']
        self.operations.append(dict(op='page', line_id=event['line_id'], text_speed=speed,
            timing='after_native_prepare_before_native_submit', native_history_preserved=True))
        if speed is None:
            return b''
        return (_encode_push(0, 'shift_jis') + _encode_push(speed, 'shift_jis')
                + b'\x03' + struct.pack('<H', self.speed_index))

    def close(self):
        if self.active:
            self.output.extend(_encode_push(0, 'shift_jis') + _encode_push(-1, 'shift_jis') + _call(MODE_HELPER))
            self.active = False
            self.operations.append(dict(op='leave', helper=MODE_HELPER, arguments=[0, -1]))

    def restore_original_mode(self):
        """After restoring snapshot globals, rebuild the entry layout.

        Emit this unconditionally at the shared cleanup exit: an abort may
        jump over an authored GuiIntroEnd. The host story may itself have
        been in intro mode, so a forced ordinary layout would be incorrect.
        """
        enter = _encode_push(1, 'shift_jis') + _encode_push(-1, 'shift_jis') + _call(MODE_HELPER)
        leave = _encode_push(0, 'shift_jis') + _encode_push(-1, 'shift_jis') + _call(MODE_HELPER)
        prefix = _push_global(MODE_GLOBAL)
        start = self.source_size + len(self.output)
        ordinary = start + len(prefix) + 5 + len(enter) + 5
        finish = ordinary + len(leave)
        self.output.extend(prefix + b'\x07' + struct.pack('<I', ordinary) + enter
                           + b'\x06' + struct.pack('<I', finish) + leave)
        self.active = False
        self.operations.append(dict(op='restore_entry_mode', mode_global=MODE_GLOBAL,
                                    unconditional_cleanup=True, prior_custom_style_claimed=False))

    def report(self):
        return dict(schema=SCHEMA, supported=True, presentation='original',
            preview_style_and_timing_equivalence=False, native_text_speed_values=[None, 4000],
            native_text_speed_is_milliseconds=False, native_input_and_history_preserved=True,
            extra_save_snapshot_added=False, source_dependencies=self.closure.describe(),
            original_intro_or_ordinary_mode_restored=True, shared_abort_cleanup=True,
            operations=deepcopy(self.operations), runtime_verified=False)

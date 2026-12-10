"""Use the registered Hoshimemo HD menu artwork without bundling game assets."""
import json
from pathlib import Path
import sys
import zlib

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QElapsedTimer, QTemporaryDir, QTimer, QUrl
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QAbstractButton, QApplication, QDialog

try:
    from PySide6.QtMultimedia import QSoundEffect
except ImportError:
    QSoundEffect = None


def load_menu():
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.append(str(root))
    try:
        from fvp_studio.bin_archive import archive_entry_table_file, hzc_metadata
    except ImportError:
        return None
    wanted = {'menu_bg', 'menu_exit_mes', 'menu_yes_1', 'menu_yes_2',
              'menu_no_1', 'menu_no_2', 'menu_chk'}
    for config in (root/'user_data/sources.json', root/'sources.json'):
        if not config.is_file():
            continue
        try:
            sources = json.loads(config.read_text(encoding='utf-8-sig'))['sources']
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for source in sources:
            game = Path(source['root'])
            if not (game/'Hoshimemo_HD.exe').is_file():
                continue
            archive = game/'graph.bin'
            sprites = {}
            try:
                rows = archive_entry_table_file(archive)
                with archive.open('rb') as stream:
                    for offset, size, name in rows:
                        if name not in wanted:
                            continue
                        stream.seek(offset)
                        data = stream.read(size)
                        meta = hzc_metadata(data, validate_pixels=False)
                        if meta.kind != 1 or meta.raw_length > 4 * 1024 * 1024:
                            break
                        raw = zlib.decompressobj().decompress(data[44:], meta.raw_length + 1)
                        if len(raw) != meta.raw_length:
                            break
                        # These Hoshimemo menu sprites store straight BGRA, even at near-zero alpha.
                        image = QImage(raw, meta.width, meta.height, meta.width * 4,
                                       QImage.Format.Format_ARGB32)
                        sprites[name] = (QPoint(meta.offset_x, meta.offset_y), QPixmap.fromImage(image.copy()))
            except (OSError, ValueError, zlib.error):
                continue
            if sprites.keys() == wanted:
                return sprites, game
    return None


class MenuControl(QAbstractButton):
    """An accessible hit area. The dialog paints every visible pixel from the archive."""
    def paintEvent(self, event):
        pass

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def enterEvent(self, event):
        self.parentWidget().point_at(self)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.parentWidget().point_at(None)
        super().leaveEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason):
            self.parentWidget().point_at(self)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Down, Qt.Key.Key_Up,
                           Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.parentWidget().keyPressEvent(event)
        else:
            super().keyPressEvent(event)


class ExitDialog(QDialog):
    def __init__(self, parent, menu, confirm_action, sound_enabled=True):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle('退出 Studio')
        self.sprites, game = menu
        self.origin, background = self.sprites['menu_bg']
        self.setFixedSize(background.size())
        self.selected = None
        self.choice = None
        self.yes = self.control('是，退出', 'menu_yes_1')
        self.no = self.control('否，继续编辑', 'menu_no_1')
        self.yes.clicked.connect(lambda: self.choose(True))
        self.no.clicked.connect(lambda: self.choose(False))
        self.check = self.control('显示退出确认窗口', 'menu_chk')
        self.check.setFixedWidth(self.width() - 2 * self.check.x())
        self.check.setCheckable(True)
        self.check.setChecked(confirm_action.isChecked())
        self.check.toggled.connect(confirm_action.setChecked)
        self.check.clicked.connect(lambda: self.play('003'))
        self.check.toggled.connect(lambda _: self.update())
        self.no.setFocus()
        self.clock = QElapsedTimer()
        self.timer = QTimer(self)
        self.timer.setInterval(12)
        self.timer.timeout.connect(self.tick)
        self.phase = 'opening'
        self.sounds = {}
        self.last_sound = None
        self.sound_clock = QElapsedTimer()
        if sound_enabled and QSoundEffect is not None and (game/'se_sys.bin').is_file():
            self.load_sounds(game/'se_sys.bin')

    def load_sounds(self, archive):
        from fvp_studio.bin_archive import archive_entry_table_file
        self.sound_dir = QTemporaryDir()
        if not self.sound_dir.isValid():
            return
        try:
            with archive.open('rb') as stream:
                for offset, size, name in archive_entry_table_file(archive):
                    if name not in ('002', '003', '005'):
                        continue
                    stream.seek(offset)
                    wav = Path(self.sound_dir.path()) / (name + '.wav')
                    wav.write_bytes(stream.read(size))
                    sound = QSoundEffect(self)
                    sound.setSource(QUrl.fromLocalFile(str(wav)))
                    self.sounds[name] = sound
        except (OSError, ValueError):
            return

    def play(self, name):
        if name in self.sounds:
            self.last_sound = name
            self.sound_clock.start()
            self.sounds[name].play()

    def sound_playing(self):
        """最后按下的那个按键音（002 是 / 005 否 / 003 勾选）是否还在响。
        对话框 270 ms 就关上，按键音常比它长：选「是」后主窗口要等它放完再关，不砍掉尾巴。
        还在读取（Loading）也算在响；读不到（Error）不算，免得白等。"""
        sound = self.sounds.get(self.last_sound)
        if sound is None:
            return False
        if sound.status() == QSoundEffect.Status.Loading:
            return self.sound_clock.elapsed() < 3000
        return sound.isPlaying()

    def dispose_later(self):
        """对话框用完：按键音放完再删除（声音和临时 wav 都属于对话框，提早删除会把声音切断）。
        仅对始终未能加载的音频限时，正在播放时保留至结束。"""
        if getattr(self, '_disposing', False):
            return
        self._disposing = True
        if not self.sound_playing():
            self.deleteLater()
            return
        for sound in self.sounds.values():
            sound.playingChanged.connect(self._dispose_check)
            sound.statusChanged.connect(self._dispose_check)
        cap = QTimer(self)                       # 随对话框一起删除，不会对已删除的对象再动作
        cap.setSingleShot(True)
        cap.timeout.connect(self._dispose_check)
        cap.start(3000)

    def _dispose_check(self):
        if not self.sound_playing():
            self.deleteLater()

    def control(self, text, sprite):
        pos, pix = self.sprites[sprite]
        button = MenuControl(self)
        button.setText(text)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.move(pos - self.origin)
        button.setFixedSize(pix.size())
        return button

    def showEvent(self, event):
        super().showEvent(event)
        self.phase = 'opening'
        self.check.setEnabled(False)
        self.clock.start()
        self.timer.start()

    def point_at(self, button):
        if self.choice is None:
            self.selected = button
            self.update()

    def choose(self, yes):
        if self.choice is not None or self.phase != 'ready':
            return
        self.choice = yes
        self.check.setEnabled(False)
        self.selected = self.yes if yes else self.no
        self.play('002' if yes else '005')
        self.phase = 'confirming'
        self.clock.start()
        self.timer.start()
        self.update()

    def reject(self):
        if self.phase == 'ready':
            self.choose(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.reject()
        else:
            super().mousePressEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            button = self.no if self.selected is self.yes else self.yes
            button.setFocus()
            self.point_at(button)
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if not event.isAutoRepeat() and self.phase == 'ready':
                button = self.selected or self.no
                button.click()
        else:
            super().keyPressEvent(event)

    def tick(self):
        elapsed = self.clock.elapsed()
        if self.phase == 'opening' and elapsed >= 120:
            self.phase = 'ready'
            self.check.setEnabled(True)
            self.timer.stop()
        elif self.phase == 'confirming' and elapsed >= 270:
            self.timer.stop()
            self.done(int(self.choice))
            return
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        elapsed = self.clock.elapsed()
        closing = self.phase == 'confirming' and elapsed >= 150
        progress = 1.0
        if self.phase == 'opening':
            progress = min(1.0, elapsed / 120)
        elif closing:
            progress = max(0.0, 1 - (elapsed - 150) / 120)
        painter.setOpacity(progress)
        painter.translate(0, self.height() / 2)
        painter.scale(1, 0.1 + 0.9 * progress)
        painter.translate(0, -self.height() / 2)
        def draw(name, shift=QPoint()):
            pos, pix = self.sprites[name]
            painter.drawPixmap(pos - self.origin + shift, pix)
        draw('menu_bg')
        draw('menu_exit_mes')
        if self.check.isChecked():
            draw('menu_chk')
        for button, prefix in ((self.yes, 'menu_yes_'), (self.no, 'menu_no_')):
            selected = self.selected is button and not closing
            shift = QPoint()
            if selected and self.phase == 'confirming':
                # HCB 4528: (3,3) out and back; 4277 converts this to (7,5) HD pixels.
                fraction = 1 - abs(75 - elapsed) / 75
                shift = QPoint(round(7 * fraction), round(5 * fraction))
            draw(prefix + ('2' if selected else '1'), shift)


class CloseFade(QObject):
    """在原生退出窗口选了「是」之后：主窗口渐隐，等按键音放完才真正关闭。

    原作证据只覆盖对话框本身（120 ms 展开、150 ms 按钮位移、270 ms 收起）；
    主窗口的 220 ms 渐隐是 Studio 的界面节奏；原声按实际播放状态结束。
    渐隐期间吞掉鼠标、键盘、快捷键、滚轮，避免误操作已关闭的编辑器或重复触发退出。"""
    FADE_MS = 220
    BLOCK = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
             QEvent.Type.MouseButtonDblClick, QEvent.Type.KeyPress, QEvent.Type.KeyRelease,
             QEvent.Type.Shortcut, QEvent.Type.ShortcutOverride, QEvent.Type.Wheel,
             QEvent.Type.ContextMenu, QEvent.Type.DragEnter, QEvent.Type.Drop}

    def __init__(self, window, dialog, finish):
        super().__init__(window)
        self.window, self.dialog, self.finish = window, dialog, finish
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.tick)
        QApplication.instance().installEventFilter(self)
        self.timer.start()

    def eventFilter(self, obj, event):
        return event.type() in self.BLOCK

    def tick(self):
        elapsed = self.clock.elapsed()
        self.window.setWindowOpacity(max(0.0, 1 - elapsed / self.FADE_MS))
        if elapsed < self.FADE_MS:
            return
        if self.dialog is not None and self.dialog.sound_playing():
            return
        self.timer.stop()
        QApplication.instance().removeEventFilter(self)
        if self.dialog is not None:
            self.dialog.deleteLater()
        self.finish()

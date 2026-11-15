"""FVP Studio launcher window (tkinter/ttk, UI layer only).

The controller owns settings, the server and the browser. Slow controller
calls (start/stop/open_editor) run in a worker thread; the result comes back
through a queue polled with root.after, so Tk is only touched on the main
thread. Importing this module has no side effects; call run(controller).
"""
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

TITLE = 'FVP Studio'
POLL_MS = 50
WRAP = 400
ERROR_FG = '#b00020'
HEADING_FONT = ('Microsoft YaHei UI', 12, 'bold')


def describe_error(exc):
    """Short Chinese text for an exception raised by the controller."""
    text = str(exc).strip()
    if len(text) > 300:
        text = text[:300] + '…'
    if isinstance(exc, ValueError):
        return text or '输入或设置有误。'
    if isinstance(exc, OSError):
        return '文件或网络错误：' + (text or type(exc).__name__)
    return '出错了：' + (text or type(exc).__name__)


class LauncherApp:
    """One small window whose content is swapped page by page."""

    def __init__(self, root, controller):
        self.root = root
        self.controller = controller
        self.page = ''
        self.buttons = {}
        self.tree = None
        self.closed = False
        self.status = tk.StringVar(root)
        self.folder = tk.StringVar(root)
        self.name = tk.StringVar(root)
        self.url = tk.StringVar(root)
        self._body = None
        self._status_label = None
        self._bar = None
        self._primary = None
        self._rows = {}
        self._busy = False
        self._pending = None
        self._results = queue.Queue()
        self._close_confirmed = False
        root.title(TITLE)
        root.minsize(420, 0)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.bind('<Return>', self._on_return)

    # ----- startup -------------------------------------------------------

    def boot(self):
        """Broken settings -> warning, no games -> first-run form, else start."""
        games = self._list_games()
        if games is None:
            return
        if games:
            self.start()
        else:
            self.show_form(first=True)

    def _list_games(self):
        try:
            return self.controller.list_games()
        except Exception as exc:
            self.show_broken(exc)
            return None

    def start(self):
        body = self._new_page('starting', '正在启动 Studio…')
        ttk.Label(body, text='请稍候，完成后会自动打开编辑器。').pack(anchor='w')
        self._bar = ttk.Progressbar(body, mode='indeterminate', length=300)
        self._bar.pack(anchor='w', pady=(10, 0))
        self._bar.start(15)
        self._add_status(body)
        self._run(self._start_work, self._started, self.show_start_error)

    def _start_work(self):
        # Worker thread: controller calls only.
        info = self.controller.start()
        try:
            self.controller.open_editor()
        except Exception as exc:
            return info, exc
        return info, None

    def _started(self, result):
        info, open_error = result
        reused = bool(info.get('reused')) or not self.controller.owns_server
        if reused and open_error is None:
            # The first launcher window still owns the service; never stop it.
            self._destroy()
            return
        self.show_running(info.get('url'))
        if open_error is None:
            self.root.iconify()
        else:
            self._say('无法自动打开浏览器：' + describe_error(open_error)
                      + '\n请点「打开编辑器」，或复制上面的地址。', error=True)

    # ----- pages ---------------------------------------------------------

    def show_broken(self, exc):
        body = self._new_page('broken', '无法读取游戏设置')
        self._message(body, describe_error(exc), error=True)
        self._message(body, '为避免覆盖原有设置，已停止启动。请修复设置文件后重新打开。')
        row = self._button_row(body)
        self._button(row, '关闭', self.close)
        self._add_status(body)

    def show_start_error(self, exc):
        body = self._new_page('error', 'Studio 未能启动')
        self._message(body, describe_error(exc), error=True)
        row = self._button_row(body)
        self._button(row, '重试', self.boot)
        self._button(row, '管理游戏', self.show_manage)
        self._button(row, '关闭', self.close)
        self._add_status(body)

    def show_form(self, game=None, first=False):
        if first:
            body = self._new_page('first', TITLE)
        else:
            body = self._new_page('form', '修改游戏' if game else '添加游戏')
        self.folder.set(game.get('root', '') if game else '')
        self.name.set(game.get('name', '') if game else '')
        grid = ttk.Frame(body)
        grid.pack(fill='x')
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text='游戏文件夹').grid(row=0, column=0, sticky='w', padx=(0, 8))
        folder_entry = ttk.Entry(grid, textvariable=self.folder, width=44)
        folder_entry.grid(row=0, column=1, sticky='we')
        browse = ttk.Button(grid, text='浏览…', command=self.browse)
        browse.grid(row=0, column=2, padx=(6, 0))
        self.buttons['浏览…'] = browse
        ttk.Label(grid, text='游戏名称').grid(row=1, column=0, sticky='w', padx=(0, 8), pady=(8, 0))
        ttk.Entry(grid, textvariable=self.name, width=44).grid(row=1, column=1, sticky='we', pady=(8, 0))
        ttk.Label(grid, text='可不填，默认使用文件夹名').grid(row=2, column=1, sticky='w')
        row = self._button_row(body)
        if first:
            self._primary = self._save_and_start
            self._button(row, '保存并启动', self._save_and_start)
        else:
            source_id = game.get('id') if game else None
            self._primary = lambda: self._save_from_manage(source_id)
            self._button(row, '保存', self._primary)
            self._button(row, '取消', self.show_manage)
        self._add_status(body)
        folder_entry.focus_set()

    def show_running(self, url=None):
        c = self.controller
        owns = c.owns_server
        body = self._new_page('running', 'Studio 已启动' if owns else 'Studio 已在另一个窗口运行')
        line = ttk.Frame(body)
        line.pack(fill='x')
        ttk.Label(line, text='地址').pack(side='left', padx=(0, 8))
        self.url.set(url or c.url)
        ttk.Entry(line, textvariable=self.url, state='readonly', width=44).pack(
            side='left', fill='x', expand=True)
        if c.config_changed:
            self._message(body, '游戏设置已修改，下次启动生效。')
        if not owns:
            self._message(body, '请在原来的启动窗口关闭 Studio。')
        row = self._button_row(body, anchor='w')
        self._button(row, '打开编辑器', self.open_editor)
        if owns:
            self._button(row, '管理游戏', self.show_manage)
            self._button(row, '关闭 Studio', self.close)
        else:
            self._button(row, '关闭此窗口', self.close)
        self._add_status(body)

    def show_manage(self, note=''):
        games = self._list_games()
        if games is None:
            return
        body = self._new_page('manage', '管理游戏')
        self.tree = ttk.Treeview(body, columns=('name', 'root', 'state'), show='headings',
                                 height=6, selectmode='browse')
        for col, text, width in (('name', '名称', 120), ('root', '文件夹', 260), ('state', '状态', 70)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor='w')
        self._rows = {}
        for index, game in enumerate(games):
            iid = str(index)
            self._rows[iid] = game
            state = '正常' if game.get('available') else '不可用'
            self.tree.insert('', 'end', iid=iid,
                             values=(game.get('name', ''), game.get('root', ''), state))
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<Double-1>', lambda _event: self._edit_selected())
        if not games:
            self._message(body, '还没有登记游戏，请点「添加游戏」。')
        row = ttk.Frame(body)
        row.pack(fill='x', pady=(10, 0))
        self._button(row, '添加游戏', self.show_form)
        self._button(row, '修改', self._edit_selected)
        self._button(row, '移除登记', self._remove_selected)
        if self.controller.is_running:
            self._button(row, '返回', self.show_running, side='right')
        else:
            self._button(row, '启动 Studio', self.boot, side='right')
        self._add_status(body)
        if note:
            self._say(note)

    # ----- actions -------------------------------------------------------

    def browse(self):
        current = self.folder.get().strip().strip('"')
        path = filedialog.askdirectory(parent=self.root, title='选择游戏文件夹',
                                       mustexist=True, initialdir=current or None)
        if path:
            self.folder.set(os.path.normpath(path))

    def _save_form(self, source_id):
        folder = self.folder.get().strip().strip('"')
        if not folder:
            self._say('请先填写或选择游戏文件夹。', error=True)
            return None
        try:
            return self.controller.save_game(folder, self.name.get().strip(), source_id=source_id)
        except Exception as exc:
            self._say(describe_error(exc), error=True)
            return None

    def _save_and_start(self):
        if self._save_form(None) is not None:
            self.start()

    def _save_from_manage(self, source_id):
        if self._save_form(source_id) is not None:
            self.show_manage(self._saved_note('已保存'))

    def _saved_note(self, done):
        # Saving never restarts or reloads the running service.
        if self.controller.is_running and self.controller.config_changed:
            return done + '，下次启动生效'
        return done

    def _selected(self):
        selection = self.tree.selection() if self.tree is not None else ()
        if not selection:
            self._say('请先在列表里选择一款游戏。', error=True)
            return None
        return self._rows.get(selection[0])

    def _edit_selected(self):
        game = self._selected()
        if game is not None:
            self.show_form(game)

    def _remove_selected(self):
        game = self._selected()
        if game is None:
            return
        name = game.get('name') or game.get('root', '')
        if not messagebox.askyesno('移除登记', f'从列表移除「{name}」？\n只移除登记，不会删除游戏文件和工程。',
                                   parent=self.root):
            return
        try:
            self.controller.remove_game(game['id'])
        except Exception as exc:
            self._say(describe_error(exc), error=True)
            return
        self.show_manage(self._saved_note('已移除'))

    def open_editor(self):
        self._run(self.controller.open_editor,
                  lambda _result: self._say('已在浏览器中打开编辑器。'),
                  lambda exc: self._say(describe_error(exc), error=True),
                  '正在打开浏览器…')

    def close(self):
        """Window X and every close button end up here."""
        if self.closed:
            return
        if self._busy:
            self._say('正在处理，请稍候…')
            return
        c = self.controller
        if not (c.is_running and c.owns_server):
            self._destroy()
            return
        if not self._close_confirmed:
            if self.root.state() == 'iconic':
                self.root.deiconify()
            if not messagebox.askokcancel('关闭 Studio', '关闭前请先在编辑器里保存工程。\n确定要关闭 Studio 吗？',
                                          parent=self.root, icon='warning'):
                return
            self._close_confirmed = True
        self._run(c.stop, lambda _result: self._destroy(),
                  lambda exc: self._say('暂时无法关闭：' + describe_error(exc), error=True),
                  '正在关闭 Studio…')

    def _destroy(self):
        self.closed = True
        self._stop_bar()
        self.root.destroy()

    # ----- helpers -------------------------------------------------------

    def _run(self, work, done, failed, note=''):
        """Run work() off the Tk thread; done/failed are called on it."""
        self._busy = True
        self._set_controls(False)
        if note:
            self._say(note)
        results = self._results

        def worker():
            try:
                outcome = (True, work())
            except Exception as exc:
                outcome = (False, exc)
            results.put(outcome)

        self._pending = (done, failed)
        threading.Thread(target=worker, name='fvp-launcher-worker', daemon=True).start()
        self.root.after(POLL_MS, self._poll)

    def _poll(self):
        try:
            ok, value = self._results.get_nowait()
        except queue.Empty:
            self.root.after(POLL_MS, self._poll)
            return
        done, failed = self._pending
        self._pending = None
        self._busy = False
        self._set_controls(True)
        (done if ok else failed)(value)

    def _set_controls(self, enabled):
        stack = [self._body] if self._body is not None else []
        while stack:
            widget = stack.pop()
            stack.extend(widget.winfo_children())
            if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Treeview)):
                widget.state(['!disabled'] if enabled else ['disabled'])

    def _on_return(self, _event=None):
        if self._primary is not None and not self._busy:
            self._primary()

    def _stop_bar(self):
        # Cancels the progressbar timer so it never fires after destroy.
        if self._bar is not None:
            self._bar.stop()
            self._bar = None

    def _new_page(self, page, heading):
        self._stop_bar()
        if self._body is not None:
            self._body.destroy()
        self.page = page
        self.buttons = {}
        self.tree = None
        self._primary = None
        self._status_label = None
        self.status.set('')
        self._body = ttk.Frame(self.root, padding=14)
        self._body.pack(fill='both', expand=True)
        ttk.Label(self._body, text=heading, font=HEADING_FONT).pack(anchor='w', pady=(0, 10))
        return self._body

    def _message(self, parent, text, error=False):
        label = ttk.Label(parent, text=text, wraplength=WRAP, justify='left')
        if error:
            label.configure(foreground=ERROR_FG)
        label.pack(anchor='w', pady=(6, 0))
        return label

    def _button_row(self, parent, anchor='e'):
        row = ttk.Frame(parent)
        row.pack(anchor=anchor, pady=(12, 0))
        return row

    def _button(self, parent, text, command, side='left'):
        button = ttk.Button(parent, text=text, command=command)
        button.pack(side=side, padx=(0, 6))
        self.buttons[text] = button
        return button

    def _add_status(self, parent):
        self._status_label = ttk.Label(parent, textvariable=self.status, wraplength=WRAP, justify='left')
        self._status_label.pack(anchor='w', pady=(10, 0))

    def _say(self, text, error=False):
        self.status.set(text)
        if self._status_label is not None:
            self._status_label.configure(foreground=ERROR_FG if error else '')


def run(controller):
    """Open the launcher window and block until it is closed."""
    root = tk.Tk()
    app = LauncherApp(root, controller)
    app.boot()
    root.mainloop()

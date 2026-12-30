"""Windows selection toolbar. Observe a drag, then verify it again on click."""
import ctypes
import logging
import os
import queue
import threading
from ctypes import wintypes
from time import monotonic

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLayout, QPushButton, QWidget

from interfaces import theme
from interfaces.selection_uia import SelectionMiss, probe_selection, uia_session


class WindowsPointer:
    """Never inject input. Clipboard metadata is used only for explicit copies."""
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetClipboardOwner.restype = wintypes.HWND
        self.user.GetClipboardSequenceNumber.restype = wintypes.DWORD
        self.user.GetAsyncKeyState.restype = ctypes.c_short
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.double_click = self.user.GetDoubleClickTime() / 1000

    def down(self, key):
        return bool(self.user.GetAsyncKeyState(key) & 0x8000)

    def position(self):
        point = wintypes.POINT()
        if self.user.GetPhysicalCursorPos(ctypes.byref(point)):
            return point.x, point.y
        return None

    def foreground(self):
        return self.user.GetForegroundWindow()

    def clipboard_version(self):
        return self.user.GetClipboardSequenceNumber()

    def owns_copy(self, hwnd, version, *, allow_ownerless=False):
        if not version or self.foreground() != hwnd or self.clipboard_version() != version:
            return False
        if not self.user.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
            return False
        owner = self.user.GetClipboardOwner()
        if not owner:
            # An absent owner is not proof of origin. Only an explicit opt-in
            # and recent manual copy can enter this path; never accept another PID.
            return allow_ownerless
        source_pid, owner_pid = wintypes.DWORD(), wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(source_pid))
        self.user.GetWindowThreadProcessId(owner, ctypes.byref(owner_pid))
        return bool(source_pid.value and source_pid.value == owner_pid.value)

    def allowed(self, hwnd):
        pid = wintypes.DWORD()
        if not hwnd or not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            return False
        if pid.value == os.getpid():
            return False
        handle = self.kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            name = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(name))
            if not self.kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
                return False
            return os.path.basename(name.value).lower() not in {
                'keepass.exe', 'keepassxc.exe', '1password.exe', 'bitwarden.exe',
                'credentialuibroker.exe', 'logonui.exe', 'consent.exe', 'renaclip.exe',
            }
        finally:
            self.kernel.CloseHandle(handle)


class SelectionWorker:
    """Keep slow UI Automation calls off both the UI and the network loop."""
    def __init__(self):
        self.requests = queue.Queue(maxsize=1)
        self.results = queue.SimpleQueue()
        self.thread = threading.Thread(target=self._run, name='renabar-uia', daemon=True)
        self.thread.start()

    def submit(self, item):
        try:
            self.requests.get_nowait()  # a more recent selection supersedes a queued one
        except queue.Empty:
            pass
        self.requests.put_nowait(item)

    def _run(self):
        try:
            with uia_session() as available:
                if not available:
                    self.results.put((None, None))
                    return
                while (item := self.requests.get()) is not None:
                    token, hwnd, point = item
                    try:
                        text = probe_selection(hwnd, *point)
                    except Exception:
                        # The source window can disappear at any time. Never log its text.
                        text = None
                    if os.getenv('RENABAR_DEBUG') == '1':
                        status = text.name if isinstance(text, SelectionMiss) else ('FOUND' if text else 'REJECTED')
                        logging.info('RenaBar: UIA %s', status)
                    self.results.put((token, text))
                    del text
        except Exception:
            self.results.put((None, None))

    def close(self):
        self.submit(None)
        self.thread.join(timeout=0.2)


class SelectionToolbar(QWidget):
    interacted = Signal()
    chosen = Signal(str, int)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle('RenaBar')
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        panel = QWidget(self)
        panel.setObjectName('selectionPanel')
        outer.addWidget(panel)
        self.row = QHBoxLayout(panel)
        self.row.setContentsMargins(5, 5, 5, 5)
        self.row.setSpacing(2)
        self.setStyleSheet(f'''
            QWidget#selectionPanel {{background:{theme.SURFACE};border:1px solid {theme.OUTLINE};border-radius:12px;}}
            QPushButton {{color:{theme.TEXT};background:transparent;border:0;border-radius:7px;padding:6px 10px;}}
            QPushButton:hover {{background:{theme.SURFACE_RAISED};color:{theme.ACCENT_LIGHT};}}
            QPushButton#askChat {{color:{theme.ACCENT_LIGHT};background:{theme.SURFACE_ACCENT};}}
        ''')
        self.buttons = []
        self.chat = self._button('Ask RenaChat', 'chat')
        self.chat.setObjectName('askChat')
        self.copy = self._button('Copy', 'copy')
        self.copy.setToolTip('Copy selection')
        self.skills = [self._button('', 'skill', index) for index in range(8)]
        self.more = self._button('···', 'more')
        self.more.setToolTip('More skills')
        self.more.setAccessibleName('More skills')
        self.page = 0
        self.names = []

    def _button(self, label, action, index=-1):
        button = QPushButton(label, self)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.pressed.connect(self.interacted)
        button.clicked.connect(lambda: self._next_page() if action == 'more' else self.chosen.emit(action, index))
        self.row.addWidget(button)
        self.buttons.append(button)
        return button

    def mousePressEvent(self, event):
        # Presses in the panel margins and between buttons bubble up here.
        if event.button() == Qt.MouseButton.LeftButton:
            self.interacted.emit()
        super().mousePressEvent(event)

    def _next_page(self):
        self.page = (self.page + 1) % ((len(self.names) + 1) // 2)
        self._place()

    def present(self, anchor, names, chat_enabled, *, copied=False):
        self.copy.setVisible(not copied)
        self.anchor = QPoint(anchor)
        self.names = names[:8]
        self.page = 0
        self.chat.setVisible(chat_enabled)
        self.more.setVisible(len(self.names) > 2)
        self._place()
        self.show()

    def _place(self):
        screen = QApplication.screenAt(self.anchor) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        visible_skills = []
        for index, button in enumerate(self.skills):
            visible = index < len(self.names) and index // 2 == self.page
            button.setVisible(visible)
            if visible:
                name = self.names[index]
                button.setText(name.replace('&', '&&'))
                button.setToolTip('Send selection to skill: ' + name)
                visible_skills.append((button, name))

        # Measure this page, not the previous popup's cached size. Keep short
        # labels intact and split only the remaining space between long ones.
        self.ensurePolished()
        self.row.invalidate()
        width_limit = min(500, area.width())  # Qt logical pixels for the entire toolbar
        overflow = self.row.sizeHint().width() - width_limit
        if overflow > 0 and visible_skills:
            measured = sorted((btn.fontMetrics().horizontalAdvance(name), i)
                              for i, (btn, name) in enumerate(visible_skills))
            remaining = sum(width for width, _ in measured) - overflow - 2 * len(measured)
            for i, (width, index) in enumerate(measured):
                button, name = visible_skills[index]
                budget = max(1, remaining // (len(measured) - i))
                if width > budget:
                    name = button.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, budget)
                    button.setText(name.replace('&', '&&'))
                remaining -= button.fontMetrics().horizontalAdvance(name)
            self.row.invalidate()
        self.row.activate()
        self.layout().invalidate()
        self.layout().activate()
        x = self.anchor.x() - self.width() // 2
        y = self.anchor.y() - self.height() - 24
        if y < area.top():
            y = self.anchor.y() + 20
        self.move(max(area.left(), min(x, area.right() - self.width() + 1)),
                  max(area.top(), min(y, area.bottom() - self.height() + 1)))


class SelectionController(QObject):
    action = Signal(str, int, str)
    unavailable = Signal()

    def __init__(self, parent=None, *, pointer=None, worker=None):
        super().__init__(parent)
        self.pointer = pointer or WindowsPointer()
        self.worker = worker or SelectionWorker()
        self.bar = SelectionToolbar()
        self.bar.interacted.connect(self._keep_open)
        self.bar.chosen.connect(self._choose)
        self.token = 0
        self.target = None
        self.selected = None
        self.verifying = None
        self._copy_version = None
        self._copy_chord_until = 0.0
        self._copy_down = False
        self.clipboard_compatibility = False
        self._waiting_for_copy = False
        self._attempt = 0
        self.press = self.last_click = None
        self.left = self.pointer.down(1)
        self.skills = []
        self.chat_enabled = False
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.setInterval(120)
        self.delay.timeout.connect(self._query)
        self.timer = QTimer(self)
        self.timer.setInterval(25)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def configure(self, skills, chat_enabled, *, clipboard_compatibility=False):
        self._dismiss()
        self.press = self.last_click = None
        self.clipboard_compatibility = clipboard_compatibility is True
        self.skills = [str(spec['name']) for spec in skills[:8]]
        self.chat_enabled = chat_enabled

    def _keep_open(self):
        # Only the visible popup may outlive its deadline, not UIA verification.
        if self.target and self.bar.isVisible() and monotonic() < self.expires:
            self.expires = float('inf')

    def _dismiss(self):
        self.token += 1
        self.delay.stop()
        self.bar.hide()
        self.target = self.selected = self.verifying = None
        self._copy_version = None
        self._waiting_for_copy = self._copy_down = False
        self._copy_chord_until = 0.0

    def _valid_copy(self, hwnd, version):
        return self.pointer.owns_copy(hwnd, version, allow_ownerless=self.clipboard_compatibility)

    def _check_manual_copy(self, now):
        # Only observe a user-initiated Ctrl+C just after a drag when UIA has
        # not supplied text. Never synthesize keystrokes or read old clipboard data.
        version = self.pointer.clipboard_version()
        if self._copy_version is not None:
            if version != self._copy_version:
                self._dismiss()
            return
        if self.selected or self.verifying or not self._initial_version:
            return
        down = self.pointer.down(0x11) and self.pointer.down(0x43)
        if down and not self._copy_down and now <= self._copy_deadline:
            self._copy_chord_until = min(now + 0.5, self._copy_deadline)
        self._copy_down = down
        if version == self._initial_version:
            return
        if now > self._copy_chord_until or not self._valid_copy(self.target[0], version):
            self._dismiss()
            return
        self._copy_version = version
        self._show_copied_if_ready(now)

    def _show_copied_if_ready(self, now):
        if self._waiting_for_copy and self._copy_version is not None:
            if not self.skills and not self.chat_enabled:
                self._dismiss()
                return
            self.expires = now + 10
            self.bar.present(self.anchor, self.skills, self.chat_enabled, copied=True)

    def _tick(self):
        now = monotonic()
        left = self.pointer.down(1)
        if self.target and (self.pointer.foreground() != self.target[0] or now >= self.expires
                            or self.pointer.down(0x1B) or self.pointer.down(2)):
            self._dismiss()
        if left != self.left:
            self.left = left
            if left:
                self.press = None
                if not (self.bar.isVisible() and self.bar.geometry().contains(QCursor.pos())):
                    self._dismiss()
                    self.press = self.pointer.position()
            elif self.press is not None:
                self._released(now)
        if self.target and not self.selected:
            self._check_manual_copy(now)
        while not self.worker.results.empty():
            token, text = self.worker.results.get_nowait()
            if token is None:
                self._dismiss()
                self.timer.stop()
                self.unavailable.emit()
                return
            if token == self.token and self.target:
                self._received(text)

    def _released(self, now):
        start, self.press = self.press, None
        point = self.pointer.position()
        hwnd = self.pointer.foreground()
        if not point or not hwnd:
            return
        dragged = abs(point[0] - start[0]) + abs(point[1] - start[1]) >= 4
        previous = self.last_click
        self.last_click = None if dragged else (hwnd, point, now)
        if not dragged:
            if not previous or previous[0] != hwnd or now - previous[2] > self.pointer.double_click:
                return
            if max(abs(a-b) for a, b in zip(previous[1], point)) > 5:
                return
        if not self.pointer.allowed(hwnd):
            return
        self.target = (hwnd, point)
        self.anchor = QCursor.pos()  # Qt logical coordinates, not the physical UIA point
        self.expires = now + 1.8
        self._initial_version = self.pointer.clipboard_version()
        self._copy_deadline = now + 3
        self._copy_down = self.pointer.down(0x11) and self.pointer.down(0x43)
        self._attempt = 0
        self.delay.start(120)

    def _query(self):
        if self.target and self.pointer.foreground() == self.target[0] and monotonic() < self.expires:
            self.worker.submit((self.token, *self.target))
        else:
            self._dismiss()

    def _choose(self, action, index):
        if not self.target or self.verifying:
            return
        if self._copy_version is not None:
            hwnd, version = self.target[0], self._copy_version
            self._dismiss()
            if monotonic() >= self.expires or not self.pointer.allowed(hwnd) or not self._valid_copy(hwnd, version):
                return
            text = QApplication.clipboard().text()
            if text.strip() and len(text) <= 16_000 and self._valid_copy(hwnd, version):
                self.action.emit(action, index, text)
            return
        if not self.selected:
            return
        self.verifying = action, index
        self.bar.hide()
        self.expires = monotonic() + 1.5
        self.token += 1
        self._query()

    def _received(self, text):
        if isinstance(text, SelectionMiss):
            if self.verifying:
                self._dismiss()
                return
            # Chromium may populate the document and range geometry in separate
            # accessibility updates. Retry the same point; never chase focus.
            intervals = (180, 400)
            if self._attempt < len(intervals) and self._copy_version is None:
                self.delay.start(intervals[self._attempt])
                self._attempt += 1
            else:
                self._waiting_for_copy = True
                self.expires = self._copy_deadline
                self._show_copied_if_ready(monotonic())
            return
        if not text or not text.strip() or self.pointer.foreground() != self.target[0]:
            self._dismiss()
        elif self.verifying:
            action, index = self.verifying
            matches = text == self.selected
            self._dismiss()
            if matches:
                self.action.emit(action, index, text)
        else:
            self._copy_version = None
            self.selected = text
            self.expires = monotonic() + 10
            self.bar.present(self.anchor, self.skills, self.chat_enabled)

    def close(self):
        self.timer.stop()
        self._dismiss()
        self.worker.close()
        self.bar.deleteLater()
        self.deleteLater()

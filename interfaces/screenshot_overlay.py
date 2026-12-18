"""Qt screenshot selection and progressive Markdown answer bubbles.

All coordinates are Qt logical pixels. Network callbacks arrive through the
application's AsyncExecutor; the overlay never owns a thread or event loop.
"""
import base64
import hashlib
import logging
from uuid import uuid4
from copy import deepcopy
from urllib.parse import urlsplit

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPoint, QRect, QRectF, Qt, QTimer, Signal, QEvent, QThread, QUrl, QMimeData
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen, QPixmap, QTextDocument, QTextCursor, QTextImageFormat, QTextCharFormat, QTextOption, QRegion, QIcon, QTextFormat
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QTextBrowser, QWidget, QVBoxLayout, QHBoxLayout, QToolButton, QCheckBox

from interfaces import theme
from interfaces.screenshot_annotations import BOX_REFERENCE_PREFIX, COORDINATE_SCALE, annotation_prompt, split_annotation_answer
from interfaces.screenshot_layout import place_question, place_answer
from constants import RESOURCE_ROOT
from interfaces.formula_rendering import FormulaRenderer, protect_formulas, markdown_math_delimiters
from openai_client.screenshot_chat import ScreenshotConversation


def safe_url(value):
    value = str(value)
    if any(ord(c) < 32 for c in value) or "\\" in value:
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname) and not (parsed.username or parsed.password)
    except ValueError:
        return False


def capture_desktop(screens):
    """Grab all screens before showing UI, composing each at its logical size."""
    virtual = QRect()
    for screen in screens:
        virtual = virtual.united(screen.geometry())
    if virtual.isEmpty():
        raise RuntimeError("No screen is available")
    ratio = max(float(screen.devicePixelRatio()) for screen in screens)
    result = QPixmap(round(virtual.width() * ratio), round(virtual.height() * ratio))
    result.setDevicePixelRatio(ratio)
    result.fill(Qt.GlobalColor.black)
    painter = QPainter(result)
    for screen in screens:
        geometry = screen.geometry().translated(-virtual.topLeft())
        grabbed = screen.grabWindow(0)
        painter.drawPixmap(QRectF(geometry), grabbed, QRectF(grabbed.rect()))
    painter.end()
    return result, virtual


class QuestionEdit(QPlainTextEdit):
    submit = Signal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            if not event.isAutoRepeat():
                self.submit.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class AnswerBrowser(QTextBrowser):
    """Markdown with local formula images; remote resources remain disabled."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.formula_renderer = FormulaRenderer()
        self.formula_sources = {}
        self._markdown_source = None

    def clear(self):
        self._markdown_source = None
        self.formula_sources.clear()
        super().clear()

    def setPlainText(self, text):
        self._markdown_source = None
        self.formula_sources.clear()
        super().setPlainText(text)

    def setMarkdown(self, source):
        # Tokenized Markdown is an intermediate state, never a display state.
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            self._set_formula_markdown(source)
        except Exception as error:
            # Do not log model output or TeX, which can contain private text.
            logging.warning("Could not format answer (%s); showing original text", type(error).__name__)
            self.setPlainText(source)
        finally:
            self.setUpdatesEnabled(updates_enabled)

    def _set_formula_markdown(self, source):
        self._markdown_source = source
        protected, formulas = protect_formulas(source)
        self.formula_sources.clear()
        super().setMarkdown(protected)
        document = self.document()
        for formula in formulas:
            cursor = document.find(formula.marker)
            if cursor.isNull():
                if formula.marker in document.toPlainText():
                    raise ValueError("Formula marker was not selectable")
                continue
            if not formula.complete:
                cursor.insertText(formula.source)
                continue
            try:
                image, width, height = self.formula_renderer.render(
                    formula.tex, formula.display, theme.TEXT, theme.BODY_SIZE,
                    self.devicePixelRatioF())
            except (OSError, RuntimeError, ValueError):
                # Unsupported/unfinished TeX remains readable without allowing
                # Markdown to reinterpret its underscores and matrix rows.
                cursor.insertText(formula.source)
                continue
            # Stable names reuse Qt's image resources across streaming updates.
            digest = hashlib.sha256((formula.source + str(self.devicePixelRatioF())).encode("utf-8")).hexdigest()
            name = "renaclip-math:" + digest
            document.addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), image)
            self.formula_sources[name] = formula.source
            image_format = QTextImageFormat()
            image_format.setName(name)
            image_format.setWidth(width)
            image_format.setHeight(height)
            image_format.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
            if formula.display and cursor.selectionStart() > cursor.block().position():
                cursor.setPosition(cursor.selectionStart())
                cursor.insertBlock()
                cursor = document.find(formula.marker)
            cursor.insertImage(image_format)
            if formula.display and not cursor.atBlockEnd():
                cursor.insertBlock()

    def _selection_is_code(self, selection):
        start, end = selection.selectionStart(), selection.selectionEnd()
        block = self.document().findBlock(start)
        found_code = False
        while block.isValid() and block.position() < end:
            fmt = block.blockFormat()
            block_code = (fmt.hasProperty(QTextFormat.Property.BlockCodeFence) or
                          fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage) or
                          block.charFormat().fontFixedPitch())
            if block_code:
                found_code = True
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.position() < end and fragment.position() + fragment.length() > start:
                    if not block_code and not fragment.charFormat().fontFixedPitch():
                        return False
                    found_code = True
                iterator += 1
            if not block_code and block.length() == 1:
                return False
            block = block.next()
        return found_code

    def createMimeDataFromSelection(self):
        selection = self.textCursor()
        mime = QMimeData()
        if selection.hasSelection() and self._selection_is_code(selection):
            mime.setText(selection.selectedText().replace('\u2029', '\n').replace('\u2028', '\n'))
            return mime
        if self._markdown_source is None:
            mime.setText(selection.selectedText().replace('\u2029', '\n'))
            return mime
        if not selection.hasSelection():
            mime.setText('')
            return mime
        if selection.selectionStart() == 0 and selection.selectionEnd() == self.document().characterCount() - 1:
            # Preserve original Markdown apart from normalized math delimiters.
            text = markdown_math_delimiters(self._markdown_source)
        else:
            # Export only the selected rich-text fragment. Replace local formula
            # images before Markdown conversion; restore the TeX afterwards so
            # the exporter cannot escape math delimiters or matrix backslashes.
            document = QTextDocument()
            document.setDefaultFont(self.document().defaultFont())
            cursor = QTextCursor(document)
            cursor.insertFragment(selection.selection())
            replacements = []
            formulas = {}
            prefix = 'RENACLIPCOPY' + uuid4().hex.upper()
            block = document.begin()
            while block.isValid():
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    fmt = fragment.charFormat()
                    if fmt.isImageFormat():
                        source = self.formula_sources.get(fmt.toImageFormat().name())
                        if source is not None:
                            for position in range(fragment.position(), fragment.position() + fragment.length()):
                                marker = prefix + str(len(formulas)) + 'END'
                                formulas[marker] = source
                                replacements.append((position, marker))
                    iterator += 1
                block = block.next()
            for position, marker in reversed(replacements):
                cursor.setPosition(position)
                cursor.setPosition(position + 1, QTextCursor.MoveMode.KeepAnchor)
                cursor.insertText(marker, QTextCharFormat())
            text = document.toMarkdown().rstrip('\n')
            for marker, source in formulas.items():
                text = text.replace(marker, markdown_math_delimiters(source))
        mime.setText(text)
        mime.setData('text/markdown', QByteArray(text.encode('utf-8')))
        # Omit text/html: rich-text paste should not take precedence over the
        # Markdown text in editors that accept both clipboard representations.
        return mime

    def loadResource(self, resource_type, name):
        return QByteArray()


class SpinnerWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.angle = 0
        self.setFixedSize(22, 22)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(theme.ACCENT), 2))
        painter.drawArc(QRectF(2, 2, 18, 18), self.angle * 16, 250 * 16)


class ScreenshotOverlay(QWidget):
    closed = Signal()
    pin_requested = Signal(object)

    def __init__(self, provider, executor, parent=None, *, screenshot=None, screens=None, work_area=None):
        app = QApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            raise RuntimeError("ScreenshotOverlay requires the Qt UI thread")
        super().__init__(parent, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.provider = deepcopy(provider)
        self.executor = executor
        self.screens = list(screens if screens is not None else app.screens())
        if screenshot is None:
            self.snapshot, self.virtual_geometry = capture_desktop(self.screens)
        elif isinstance(screenshot, tuple):
            self.snapshot, self.virtual_geometry = screenshot
        else:
            self.snapshot = screenshot
            size = screenshot.deviceIndependentSize().toSize()
            self.virtual_geometry = QRect(QPoint(), size)
        self.setGeometry(self.virtual_geometry)
        self._work_area = QRect(work_area) if work_area is not None else None
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.bounds = QRect()
        self.question_bounds = QRect()
        self.answer_bounds = QRect()
        self._max_panel = QRect()
        self.drag_start = None
        self.generation = 0
        self.pending = self.sent = self.editing = False
        self.answer_visible = self.waiting_visible = False
        self.question = self.answer = ""
        self.annotation_boxes = ()
        self._highlighted_box = None
        self._annotation_requested = False
        self.request = None
        self._closed = False
        self.is_pinned = False
        self._pin_drag_offset = None
        effort = str(provider.get("reasoning_effort") or "default").lower()
        effort = effort if effort in ("low", "medium", "high") else "default"
        self.model_caption = f"{provider.get('model') or 'Model'} / {effort.capitalize()}"
        self.spinner_angle = 0
        self.spinner = QTimer(self)
        self.spinner.setInterval(60)
        self.spinner.timeout.connect(self._spin)
        self._answer_refresh = QTimer(self)
        self._answer_refresh.setSingleShot(True)
        self._answer_refresh.setInterval(60)
        self._answer_refresh.timeout.connect(self._render_answer)
        self.question_bubble = QWidget(self)
        self.question_bubble.setObjectName("questionBubble")
        qlayout = QVBoxLayout(self.question_bubble)
        qlayout.setContentsMargins(theme.CONTENT_PADDING, theme.CONTENT_PADDING, theme.CONTENT_PADDING, theme.CONTENT_PADDING)
        self.question_widget = QuestionEdit(self.question_bubble)
        self.question_widget.setPlaceholderText("Ask something...")
        self.question_widget.submit.connect(self.send_question)
        qlayout.addWidget(self.question_widget, 1)
        self.annotation_checkbox = QCheckBox("RenaBox", self.question_bubble)
        self.annotation_checkbox.setToolTip("Mark objects with boxes on the screenshot.")
        qlayout.addWidget(self.annotation_checkbox)
        self.pin_button = QToolButton(self)
        self.pin_button.setObjectName('capturePin')
        self.pin_button.setFixedSize(30, 30)
        glyph = QPixmap(48, 48)
        glyph.fill(Qt.GlobalColor.transparent)
        icon_painter = QPainter(glyph)
        icon = QIcon(str(RESOURCE_ROOT / 'interfaces' / 'qml' / 'icons' / 'push_pin.svg'))
        icon.paint(icon_painter, 0, 0, 48, 48)
        icon_painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        icon_painter.fillRect(glyph.rect(), QColor(theme.ACCENT_LIGHT))
        icon_painter.end()
        glyph.setDevicePixelRatio(2)
        self.pin_button.setIcon(QIcon(glyph))
        self.pin_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_button.setToolTip('Pin capture')
        self.pin_button.setStyleSheet(
            f'QToolButton {{background:{theme.SURFACE};border:1px solid {theme.ACCENT_LIGHT};border-radius:8px;padding:3px;}}'
            f'QToolButton:hover {{background:{theme.SURFACE_ACCENT};}}')
        self.pin_button.clicked.connect(self.pin_answer)
        self.pin_button.hide()
        self.answer_bubble = QWidget(self)
        self.answer_bubble.setObjectName("answerBubble")
        alayout = QVBoxLayout(self.answer_bubble)
        alayout.setContentsMargins(theme.CONTENT_PADDING, theme.CONTENT_PADDING, theme.CONTENT_PADDING, theme.CONTENT_PADDING)
        header = QHBoxLayout()
        self.answer_caption = QLabel(self.model_caption, self.answer_bubble)
        self.answer_caption.setStyleSheet(f"color:{theme.ACCENT_LIGHT};font-weight:600;")
        self.answer_caption.setMinimumWidth(0)
        header.addWidget(self.answer_caption, 1)
        self.header_spinner = SpinnerWidget(self.answer_bubble)
        self.header_spinner.hide()
        header.addWidget(self.header_spinner)
        alayout.addLayout(header)
        self.annotation_status = QLabel("No valid box coordinates received.", self.answer_bubble)
        self.annotation_status.setStyleSheet(f"color:{theme.TEXT_MUTED};")
        self.annotation_status.hide()
        alayout.addWidget(self.annotation_status)
        self.answer_widget = AnswerBrowser(self.answer_bubble)
        self.answer_widget.setOpenLinks(False)
        self.answer_widget.setOpenExternalLinks(False)
        self.answer_widget.anchorClicked.connect(self._open_link)
        self.answer_widget.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.answer_widget.document().setDefaultStyleSheet(f"a {{ color:{theme.ACCENT_LIGHT}; text-decoration:underline; }}")
        alayout.addWidget(self.answer_widget, 1)
        self.setStyleSheet(f"""
            QWidget#questionBubble {{background:{theme.SURFACE_ACCENT};border-radius:{theme.RADIUS}px;}}
            QWidget#answerBubble {{background:{theme.SURFACE};border-radius:{theme.RADIUS}px;}}
            QPlainTextEdit,QTextBrowser {{background:transparent;color:{theme.TEXT};border:0;selection-background-color:{theme.ACCENT};font-family:'{theme.FONT_FAMILY}';font-size:{theme.BODY_SIZE}px;}}
            QCheckBox {{color:{theme.TEXT_MUTED};spacing:6px;}}
            QCheckBox::indicator {{width:14px;height:14px;border:1px solid {theme.OUTLINE};border-radius:3px;}}
            QCheckBox::indicator:checked {{background:{theme.ACCENT};border-color:{theme.ACCENT_LIGHT};}}
            QScrollBar:vertical {{background:{theme.SURFACE};width:{theme.SCROLLBAR_WIDTH}px;margin:0;}}
            QScrollBar::handle:vertical {{background:{theme.ACCENT};min-height:24px;border-radius:4px;}}
            QScrollBar::handle:vertical:hover {{background:{theme.ACCENT_LIGHT};}}
            QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {{height:0;}}
            QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical {{background:transparent;}}
        """)
        self.question_bubble.hide()
        self.answer_bubble.hide()
        for child in (self.question_bubble, self.question_widget, self.question_widget.viewport(),
                      self.annotation_checkbox, self.annotation_status, self.answer_bubble, self.answer_caption,
                      self.answer_widget, self.answer_widget.viewport(),
                      self.answer_widget.verticalScrollBar(), self.header_spinner):
            child.installEventFilter(self)

    def start(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        return self

    def _point(self, x, y=None):
        point = QPoint(x) if isinstance(x, QPoint) else QPoint(int(x), int(y))
        return QPoint(max(0, min(point.x(), self.width() - 1)), max(0, min(point.y(), self.height() - 1)))

    def begin_selection(self, x, y=None):
        point = self._point(x, y)
        if self._closed or self.is_pinned:
            return False
        if self.question_bubble.isVisible() and self.question_bounds.contains(point):
            if self.sent:
                self.begin_editing()
            return False
        if self.answer_visible and self.answer_bounds.contains(point):
            if self.sent:
                self.begin_editing()
            return False
        if self.bounds.contains(point):
            return False
        self._answer_refresh.stop()
        self._cancel_request()
        self.generation += 1
        self.pending = self.sent = self.editing = False
        self.answer_visible = self.waiting_visible = False
        self.question = self.answer = ""
        self.annotation_boxes = ()
        self._highlighted_box = None
        self._annotation_requested = False
        self.annotation_checkbox.setEnabled(True)
        self.annotation_status.hide()
        self.pin_button.hide()
        self.question_widget.clear()
        self.answer_widget.clear()
        self.question_bubble.hide()
        self.answer_bubble.hide()
        self.spinner.stop()
        self.bounds = QRect()
        self.drag_start = point
        self.update()
        return True

    def drag_selection(self, x, y=None):
        if self.drag_start is not None:
            self.bounds = QRect(self.drag_start, self._point(x, y)).normalized()
            self.update()

    def finish_selection(self, x, y=None):
        if self.drag_start is None or self._closed:
            return False
        self.bounds = QRect(self.drag_start, self._point(x, y)).normalized()
        self.drag_start = None
        if self.bounds.width() < 8 or self.bounds.height() < 8:
            self.bounds = QRect()
            self.update()
            return False
        self._place_panel()
        self.question_bubble.setGeometry(self.question_bounds)
        self.question_bubble.show()
        self.question_widget.setReadOnly(False)
        self.question_widget.setFocus()
        self.editing = True
        self.update()
        return True

    def _available(self):
        if self._work_area is not None:
            return self._work_area.intersected(self.rect())
        global_rect = self.bounds.translated(self.virtual_geometry.topLeft())
        screen = max(self.screens, key=lambda s: s.geometry().intersected(global_rect).width() * s.geometry().intersected(global_rect).height())
        return screen.availableGeometry().translated(-self.virtual_geometry.topLeft()).intersected(self.rect())

    def _place_panel(self):
        area = self._available()
        self._max_panel = QRect(area)
        self.question_bounds = place_question(self.bounds, area, height=120)
        self.answer_direction = None
        self.waiting_bounds, self.waiting_direction = place_answer(self.question_bounds, area, 36)
        self._place_pin_icon()

    def _place_pin_icon(self):
        # Overlay the pin inside the screenshot so its hit area remains available
        # after the rest of the desktop is released by the native window mask.
        x = max(self.bounds.left(), self.bounds.right() - self.pin_button.width() - 5)
        y = self.bounds.top() + 6
        self.pin_button.move(x, y)
        self.pin_button.setEnabled(not self.is_pinned)
        self.pin_button.setToolTip('Pinned; double-click image to close / 已固定，双击图片取消'
                                   if self.is_pinned else 'Pin capture / 固定截图')
        self.pin_button.show()
        self.pin_button.raise_()

    def _physical_crop_bounds(self):
        ratio = self.snapshot.devicePixelRatio()
        return QRect(round(self.bounds.x() * ratio), round(self.bounds.y() * ratio),
                     round(self.bounds.width() * ratio), round(self.bounds.height() * ratio))

    def cropped_screenshot(self):
        return self.snapshot.copy(self._physical_crop_bounds())

    def _image_url(self):
        # Snapshot and crop are logical; crop QPixmap.copy requires physical pixels.
        crop = self.cropped_screenshot()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        crop.save(buffer, "PNG")
        return "data:image/png;base64," + base64.b64encode(bytes(buffer.data())).decode("ascii")

    def send_question(self, question=None):
        if self._closed or self.bounds.isEmpty() or self.pending or (self.sent and not self.editing):
            return False
        text = (self.question_widget.toPlainText() if question is None else str(question)).strip()
        if not text:
            return False
        self.question = text
        self.question_widget.setPlainText(text)
        self.question_widget.setReadOnly(True)
        self._annotation_requested = self.annotation_checkbox.isChecked()
        self.annotation_checkbox.setEnabled(False)
        self.annotation_boxes = ()
        self._highlighted_box = None
        self.annotation_status.hide()
        self.answer = ""
        self.answer_widget.clear()
        self.answer_bubble.hide()
        self.answer_visible = False
        self.waiting_visible = True
        self.pending, self.sent, self.editing = True, False, False
        self.generation += 1
        token = self.generation
        self.spinner.start()
        self._update_pin_mask()
        self.update()
        image = self._image_url()
        annotate = self._annotation_requested
        prompt = annotation_prompt(text, model=self.provider.get('model')) if annotate else text
        # Wait for the complete annotated response so that even malformed or
        # split metadata never appears in the visible answer or clipboard.
        on_delta = None if annotate else lambda delta: self.executor.post(self.receive_delta, token, delta)
        async def request():
            conversation = ScreenshotConversation(self.provider, image)
            return await conversation.send(prompt, on_delta=on_delta)
        coro = request()
        try:
            self.request = self.executor.submit(coro,
                on_result=lambda result: self.receive_result(token, result),
                on_error=lambda error: self.receive_error(token, error))
        except Exception as error:
            coro.close()
            self.receive_error(token, error)
        return True

    def receive_delta(self, token, text):
        if token != self.generation or not self.pending or self._annotation_requested:
            return
        if self._closed:
            return
        self.answer += text
        if self.answer.strip():
            if not self.answer_visible:
                self.answer_visible, self.waiting_visible = True, False
                self._render_answer()
            elif not self._answer_refresh.isActive():
                self._answer_refresh.start()

    def receive_result(self, token, text):
        if token != self.generation or not self.pending:
            return
        if self._closed:
            return
        if not str(text or "").strip():
            self.receive_error(token, RuntimeError("Empty answer"))
            return
        answer = str(text)
        if self._annotation_requested:
            answer, boxes = split_annotation_answer(answer)
            self.annotation_boxes = boxes or ()
            if not answer:
                answer = "The model did not return a text answer. Please try again."
            self.annotation_status.setVisible(boxes is None)
        self.answer = answer
        self.annotation_checkbox.setEnabled(True)
        self.pending, self.sent, self.editing = False, True, False
        self.answer_visible, self.waiting_visible = True, False
        self.request = None
        self.spinner.stop()
        self._render_answer()
        self.update()

    def receive_error(self, token, error):
        if token != self.generation or not self.pending:
            return
        if self._closed:
            return
        status = getattr(error, "status_code", None)
        self.answer = f"Request failed (HTTP {status}). Please retry." if isinstance(status, int) else "Request failed. Please retry."
        self.pending = self.sent = self.waiting_visible = False
        self.editing = self.answer_visible = True
        self.request = None
        self.question_widget.setReadOnly(False)
        self.annotation_checkbox.setEnabled(True)
        self.spinner.stop()
        self._render_answer()
        self.update()

    def _render_answer(self):
        self._answer_refresh.stop()
        bar = self.answer_widget.verticalScrollBar()
        old_value, at_bottom = bar.value(), bar.value() >= bar.maximum() - 2
        self.answer_widget.setMarkdown(self.answer)
        document = self.answer_widget.document()
        document.setTextWidth(max(1, self.question_bounds.width() - 2 * theme.CONTENT_PADDING - theme.SCROLLBAR_WIDTH - 8))
        desired = int(document.size().height()) + 2 * theme.CONTENT_PADDING + 34
        if not self.annotation_status.isHidden():
            desired += self.annotation_status.sizeHint().height() + theme.SPACING
        self.answer_bounds, self.answer_direction = place_answer(
            self.question_bounds, self._max_panel, max(90, desired), preferred_direction=self.answer_direction)
        self.answer_bubble.setGeometry(self.answer_bounds)
        self.answer_bubble.setVisible(not self.answer_bounds.isEmpty())
        self.header_spinner.setVisible(self.pending)
        self._update_pin_mask()
        fm = self.answer_caption.fontMetrics()
        header_space = (30 if self.pending else 0) + 12
        self.answer_caption.setText(fm.elidedText(self.model_caption, Qt.TextElideMode.ElideRight, max(1, self.answer_bounds.width() - 2 * theme.CONTENT_PADDING - header_space)))
        bar.setValue(bar.maximum() if at_bottom else old_value)

    def pin_answer(self):
        if self.is_pinned:
            return True
        if self._closed or self.bounds.isEmpty():
            return False
        # The same widgets, request and coordinates survive. The native window
        # region removes every desktop-covering pixel outside the visible UI.
        self.is_pinned = True
        self._place_pin_icon()
        self.answer_caption.setCursor(Qt.CursorShape.SizeAllCursor)
        self._update_pin_mask()
        self.pin_requested.emit(self)
        self.update()
        return True

    def _update_pin_mask(self):
        if not self.is_pinned:
            return
        region = QRegion(self.bounds.adjusted(-theme.SELECTION_WIDTH, -theme.SELECTION_WIDTH,
                                               theme.SELECTION_WIDTH, theme.SELECTION_WIDTH))
        region |= QRegion(self.pin_button.geometry())
        region |= QRegion(self.question_bounds)
        if self.answer_visible:
            region |= QRegion(self.answer_bounds)
        elif self.waiting_visible:
            region |= QRegion(self.waiting_bounds)
        self.setMask(region)

    def begin_editing(self):
        if self._closed or self.pending or not self.sent:
            return False
        self.editing = True
        self.question_widget.setReadOnly(False)
        self.question_widget.setFocus()
        return True

    def _open_link(self, url):
        destination = url.toString()
        if destination.startswith(BOX_REFERENCE_PREFIX):
            box = next((box for box in self.annotation_boxes if box.reference == destination), None)
            if box is not None:
                self._highlighted_box = box.number
                self.update(self.bounds)
            return
        if safe_url(destination):
            QDesktopServices.openUrl(url)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.close()
            return True
        if self.is_pinned and watched in (self.answer_caption, self.question_bubble, self.answer_bubble):
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._pin_drag_offset = event.globalPosition().toPoint() - self.pos()
                return True
            if event.type() == QEvent.Type.MouseMove and self._pin_drag_offset is not None:
                self.move(event.globalPosition().toPoint() - self._pin_drag_offset)
                return True
            if event.type() == QEvent.Type.MouseButtonRelease:
                self._pin_drag_offset = None
                return True
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            if watched is self.answer_widget.viewport():
                if self.answer_widget.anchorAt(event.position().toPoint()):
                    return False
            if self.sent:
                # Keep browser focus for text selection, but reopen question editing.
                self.editing = True
                self.question_widget.setReadOnly(False)
                if watched not in (self.answer_widget, self.answer_widget.viewport(), self.annotation_checkbox):
                    self.question_widget.setFocus()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.is_pinned:
                self._pin_drag_offset = event.globalPosition().toPoint() - self.pos()
            else:
                self.begin_selection(event.position().toPoint())

    def mouseMoveEvent(self, event):
        if self.is_pinned and self._pin_drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._pin_drag_offset)
        elif self.drag_start is not None:
            self.drag_selection(event.position().toPoint())

    def mouseDoubleClickEvent(self, event):
        if (self.is_pinned and event.button() == Qt.MouseButton.LeftButton
                and self.bounds.contains(event.position().toPoint())):
            self.close()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        if self.is_pinned:
            self._pin_drag_offset = None
        elif event.button() == Qt.MouseButton.LeftButton:
            self.finish_selection(event.position().toPoint())

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def _spin(self):
        self.spinner_angle = (self.spinner_angle + 24) % 360
        self.header_spinner.angle = self.spinner_angle
        self.header_spinner.update()
        self.update()

    def _paint_annotations(self, painter):
        if not self.annotation_boxes:
            return
        crop = QRectF(self.bounds)
        sx, sy = crop.width() / COORDINATE_SCALE, crop.height() / COORDINATE_SCALE
        painter.save()
        painter.setClipRect(crop)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(QFont(theme.FONT_FAMILY, 9))
        metrics = painter.fontMetrics()
        label_height = metrics.height() + 4
        def box_rect(box):
            left, top, right, bottom = box.coordinates
            return QRectF(crop.x() + left * sx, crop.y() + top * sy,
                          (right - left) * sx, (bottom - top) * sy)

        def draw_box(box, rect, color, *, selected=False):
            for stroke, width in ((QColor(theme.BACKGROUND), 2.5), (color, 1.0)):
                pen = QPen(stroke)
                pen.setWidthF(width)
                painter.setPen(pen)
                painter.drawRect(rect)
            if crop.width() < 12 or crop.height() < label_height:
                return None
            text = f"#{box.number} {box.label}" if box.label else f"#{box.number}"
            text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, int(crop.width()) - 8)
            if not text:
                return None
            width = metrics.horizontalAdvance(text) + 8
            x = min(rect.left(), crop.right() - width)
            y = rect.top() - label_height if rect.top() - crop.top() >= label_height else rect.top()
            text_color = theme.BACKGROUND if selected else theme.TEXT
            return QRectF(x, min(y, crop.bottom() - label_height), width, label_height), text, color, text_color

        def draw_tag(tag, text, color, text_color):
            painter.fillRect(tag, color)
            painter.setPen(QColor(text_color))
            painter.drawText(tag.adjusted(4, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter, text)

        active = None
        tags = []
        for box in self.annotation_boxes:
            rect = box_rect(box)
            if box.number == self._highlighted_box:
                active = box, rect
            else:
                tag = draw_box(box, rect, QColor(theme.ACCENT))
                if tag is not None:
                    tags.append(tag)
        for tag in tags:
            draw_tag(*tag)
        if active is not None:
            box, rect = active
            # Use the same physical-to-logical mapping as the base screenshot.
            # Restore the selected pixels after both the other outlines and tags.
            source = self._physical_crop_bounds()
            dx, dy = source.width() / crop.width(), source.height() / crop.height()
            painter.drawPixmap(rect, self.snapshot, QRectF(
                source.x() + (rect.x() - crop.x()) * dx,
                source.y() + (rect.y() - crop.y()) * dy,
                rect.width() * dx, rect.height() * dy,
            ))
            color = QColor(theme.ACCENT_LIGHT)
            tint = QColor(color)
            tint.setAlpha(40)
            painter.fillRect(rect, tint)
            tag = draw_box(box, rect, color, selected=True)
            if tag is not None:
                draw_tag(*tag)
        painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        if not self.is_pinned:
            painter.drawPixmap(QRectF(self.rect()), self.snapshot, QRectF(self.snapshot.rect()))
            painter.fillRect(self.rect(), QColor(0, 0, 0, 166))
        elif self.waiting_visible:
            painter.fillRect(self.waiting_bounds, QColor(theme.SURFACE))
        if not self.bounds.isEmpty():
            source = QRectF(self._physical_crop_bounds())
            painter.drawPixmap(QRectF(self.bounds), self.snapshot, source)
            painter.setPen(QPen(QColor(theme.ACCENT), theme.SELECTION_WIDTH))
            painter.drawRect(self.bounds)
            self._paint_annotations(painter)
        if self.pending:
            # Paint in parent only outside child bubbles; header spinner is painted via overlay above children.
            if self.waiting_visible:
                ring = QRectF(self.waiting_bounds.left() + 12, self.waiting_bounds.top() + 8, 18, 18)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(QPen(QColor(theme.ACCENT), 2))
                painter.drawArc(ring, self.spinner_angle * 16, 250 * 16)
                painter.setPen(QColor(theme.TEXT))
                painter.setFont(QFont(theme.FONT_FAMILY, 10))
                painter.drawText(int(ring.right() + 10), int(ring.bottom() - 2), "Thinking...")
        painter.end()

    def _cancel_request(self):
        if self.request is not None:
            self.request.cancel()
            self.request = None

    def closeEvent(self, event):
        if not self._closed:
            self._answer_refresh.stop()
            self._closed = True
            self.generation += 1
            self._cancel_request()
            self.spinner.stop()
            self.closed.emit()
        event.accept()

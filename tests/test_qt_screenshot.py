"""Real Qt controls with synthetic screenshots and a non-network executor."""
import asyncio
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from unittest.mock import AsyncMock, Mock, patch
from PySide6.QtCore import QPoint, QRect, Qt, QUrl
from PySide6.QtGui import QPixmap, QColor, QTextCharFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from interfaces import theme
from interfaces.screenshot_annotations import AnnotationBox, BOX_MARKER, annotation_prompt, split_annotation_answer
from interfaces.screenshot_overlay import ScreenshotOverlay, safe_url, capture_desktop

APP = QApplication.instance() or QApplication([])

class Executor:
    def __init__(self):
        self.calls = []
    def submit(self, coro, on_result=None, on_error=None):
        coro.close()
        future = Mock()
        self.calls.append((future, on_result, on_error))
        return future
    def post(self, callback, *args):
        callback(*args)

class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.executor = Executor()
        pixmap = QPixmap(1000, 900)
        pixmap.fill(QColor("#334455"))
        self.overlay = ScreenshotOverlay({"name":"SECRET-PROVIDER", "model":"vision", "reasoning_effort":"high"}, self.executor,
            screenshot=(pixmap, QRect(-100, -40, 1000, 900)), work_area=QRect(0,0,1000,860))
        self.overlay.start()
        APP.processEvents()
        self.addCleanup(self.overlay.close)
    def select(self):
        self.overlay.begin_selection(20, 30)
        self.overlay.finish_selection(240, 230)
        APP.processEvents()
    def test_initial_question_and_enter(self):
        self.select()
        self.assertEqual(self.overlay.geometry().topLeft(), QPoint(-100,-40))
        self.assertEqual(self.overlay.question_widget.placeholderText(), "Ask something...")
        self.assertFalse(self.overlay.answer_visible)
        QTest.keyClick(self.overlay.question_widget, Qt.Key.Key_Return)
        self.assertEqual(len(self.executor.calls), 0)
        self.overlay.question_widget.setPlainText("Question")
        QTest.keyClick(self.overlay.question_widget, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        self.assertIn("\n", self.overlay.question_widget.toPlainText())
        QTest.keyClick(self.overlay.question_widget, Qt.Key.Key_Return)
        self.assertTrue(self.overlay.pending)
        self.assertTrue(self.overlay.waiting_visible)
        self.assertFalse(self.overlay.answer_visible)
        self.assertEqual(len(self.executor.calls), 1)
    def test_long_answer_wraps_without_horizontal_scrollbar(self):
        self.select()
        self.overlay.send_question('What?')
        self.overlay.receive_result(self.overlay.generation,
            '**Long answer**\n\n' + 'https://example.com/' + 'longsegment' * 70 + '\n\n' + 'A normal answer. ' * 200)
        APP.processEvents()
        browser = self.overlay.answer_widget
        self.assertEqual(browser.horizontalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.assertFalse(browser.horizontalScrollBar().isVisible())
        self.assertGreater(browser.verticalScrollBar().maximum(), 0)
        self.assertGreater(browser.viewport().height(), 0)
        self.assertLessEqual(browser.document().idealWidth(), browser.viewport().width() + 1)

    def test_bottom_selection_keeps_question_near_image_and_answer_opens_above(self):
        self.overlay.begin_selection(20, 680)
        self.overlay.finish_selection(240, 800)
        APP.processEvents()
        question = QRect(self.overlay.question_bounds)
        self.assertEqual(question.top(), 680)
        self.overlay.send_question('Explain')
        self.assertLessEqual(self.overlay.waiting_bounds.bottom(), 859)
        self.overlay.receive_delta(self.overlay.generation, 'A short answer')
        self.assertEqual(self.overlay.question_bounds, question)
        self.assertEqual(self.overlay.answer_direction, 'above')
        self.assertLess(self.overlay.answer_bounds.bottom(), question.top())
        self.overlay.receive_result(self.overlay.generation, 'A much longer answer. ' * 500)
        self.assertEqual(self.overlay.question_bounds, question)
        self.assertLess(self.overlay.answer_bounds.bottom(), question.top())
        self.assertTrue(self.overlay._work_area.contains(self.overlay.answer_bounds))
        self.assertFalse(self.overlay.answer_bounds.intersects(question))
        self.assertLessEqual(self.overlay.answer_bounds.height(), 560)

    def test_top_selection_answer_stays_below_without_moving_question(self):
        self.select()
        question = QRect(self.overlay.question_bounds)
        self.overlay.send_question('Explain')
        self.overlay.receive_result(self.overlay.generation, 'A long answer. ' * 300)
        self.assertEqual(self.overlay.question_bounds, question)
        self.assertEqual(self.overlay.answer_direction, 'below')
        self.assertGreater(self.overlay.answer_bounds.top(), question.bottom())

    def test_annotation_mode_sends_prompt_and_only_displays_prose(self):
        self.select()
        self.assertEqual(self.overlay.annotation_checkbox.text(), 'RenaBox')
        self.assertEqual(self.overlay.annotation_checkbox.toolTip(), 'Mark objects with boxes on the screenshot.')
        QTest.mouseClick(self.overlay.annotation_checkbox, Qt.MouseButton.LeftButton,
                         pos=QPoint(8, self.overlay.annotation_checkbox.height() // 2))
        self.assertTrue(self.overlay.annotation_checkbox.isChecked())
        prose = 'Two cats: [Box 1](renaclip-box:1) and [Box 2](renaclip-box:2).'
        reply = (prose + '\n' + BOX_MARKER + '\n{"boxes":['
                 '{"id":1,"label":"Left cat","bbox":[50,70,220,280]},'
                 '{"id":2,"bbox":[640,300,920,960]}]}')
        send = AsyncMock(return_value=reply)
        captured = []
        future = Mock()

        def submit(coro, on_result, on_error):
            captured.append((asyncio.run(coro), on_result))
            return future

        with patch.object(self.executor, 'submit', side_effect=submit), \
                patch('interfaces.screenshot_overlay.ScreenshotConversation') as conversation:
            conversation.return_value.send = send
            self.assertTrue(self.overlay.send_question('Find all cats'))
            conversation.assert_called_once()
            self.assertTrue(conversation.call_args.args[1].startswith('data:image/png;base64,'))
        prompt = send.call_args.args[0]
        self.assertIn('answer the user question in natural language', prompt)
        self.assertIn('a short label in the language of the answer', prompt)
        self.assertNotIn('in English', prompt)
        self.assertIn(BOX_MARKER, prompt)
        self.assertIn('[left,top,right,bottom]', prompt)
        self.assertIn('[Box 1](renaclip-box:1)', prompt)
        self.assertIn('"label"', prompt)
        self.assertIn('relative to the attached screenshot crop', prompt)
        self.assertTrue(prompt.endswith('Find all cats'))
        self.assertIsNone(send.call_args.kwargs['on_delta'])
        self.assertFalse(self.overlay.annotation_checkbox.isEnabled())
        self.overlay.receive_delta(self.overlay.generation, reply[:reply.index('"boxes"') + 2])
        self.assertTrue(self.overlay.waiting_visible)
        self.assertEqual(self.overlay.answer_widget.toPlainText(), '')
        result, receive = captured[0]
        receive(result)
        self.assertEqual(self.overlay.question_widget.toPlainText(), 'Find all cats')
        browser = self.overlay.answer_widget
        self.assertEqual(browser.toPlainText(), 'Two cats: Box 1 and Box 2.')
        self.assertEqual(self.overlay.annotation_boxes, (
            AnnotationBox(1, (50, 70, 220, 280), 'Left cat'),
            AnnotationBox(2, (640, 300, 920, 960)),
        ))
        box_link = browser.document().find('Box 2')
        self.assertEqual(box_link.charFormat().anchorHref(), 'renaclip-box:2')
        box_link.setPosition(box_link.selectionStart() + 1)
        APP.processEvents()
        with patch('interfaces.screenshot_overlay.QDesktopServices.openUrl') as open_url:
            QTest.mouseClick(browser.viewport(), Qt.MouseButton.LeftButton,
                             pos=browser.cursorRect(box_link).center())
            self.assertEqual(self.overlay._highlighted_box, 2)
            self.overlay._open_link(QUrl('renaclip-box:999'))
            self.assertEqual(self.overlay._highlighted_box, 2)
            open_url.assert_not_called()
        browser.selectAll()
        self.assertEqual(browser.createMimeDataFromSelection().text(), prose)
        self.assertTrue(self.overlay.annotation_checkbox.isEnabled())
        self.assertTrue(self.overlay.annotation_status.isHidden())

    def test_coordinate_formats_normalize_without_model_based_guessing(self):
        prefix = 'Found cats.\n' + BOX_MARKER + '\n'
        _, boxes = split_annotation_answer(prefix + '{"boxes":['
            '{"id":1,"bbox":[100,200,400,500]},'
            '{"id":2,"box_2d":[300,150,700,550]},'
            '{"id":3,"bbox":[100,200,400,500],"box_2d":[200,100,500,400]}]}')
        self.assertEqual(boxes, (AnnotationBox(1, (100, 200, 400, 500)),
                                 AnnotationBox(2, (150, 300, 550, 700))))
        _, boxes = split_annotation_answer(prefix + '{"coordinate_order":"yxyx","boxes":[[200,100,500,400]]}')
        self.assertEqual(boxes, (AnnotationBox(1, (100, 200, 400, 500)),))
        _, boxes = split_annotation_answer(prefix + '[{"box_2d":[300,150,700,550],"label":"Cat"}]')
        self.assertEqual(boxes, (AnnotationBox(1, (150, 300, 550, 700), 'Cat'),))
        self.assertEqual(split_annotation_answer(prefix + '{"coordinate_order":"unknown","boxes":[]}'),
                         ('Found cats.', None))

    def test_gemini_annotation_prompt_uses_native_field_and_order(self):
        prompt = annotation_prompt('Find the cat', model='google/gemini-2.5-pro')
        self.assertIn('"box_2d":[150,100,600,350]', prompt)
        self.assertIn('[top,left,bottom,right]', prompt)
        self.assertNotIn('"bbox"', prompt)
        self.overlay.provider['model'] = 'gemini-2.5-pro'
        self.select()
        self.overlay.annotation_checkbox.setChecked(True)
        def submit(coro, on_result, on_error):
            on_result(asyncio.run(coro))
            return Mock()
        reply = 'Found the cat.\n' + BOX_MARKER + '\n{"boxes":[{"id":1,"box_2d":[300,150,700,550]}]}'
        with patch.object(self.executor, 'submit', side_effect=submit), \
                patch('interfaces.screenshot_overlay.ScreenshotConversation') as conversation:
            conversation.return_value.send = AsyncMock(return_value=reply)
            self.assertTrue(self.overlay.send_question('Find the cat'))
            self.assertEqual(conversation.return_value.send.call_args.args[0], prompt)
        self.assertEqual(self.overlay.annotation_boxes, (AnnotationBox(1, (150, 300, 550, 700)),))

    def test_annotation_validation_and_no_result(self):
        prefix = 'Found cats.\n' + BOX_MARKER + '\n'
        answer, boxes = split_annotation_answer(prefix + '```json\n{"boxes":'
            '[[0,1,1000,999],[0,1,1000,999],[false,0,20,20],[-1,0,1,2],'
            '[100,0,90,30],[0,0,NaN,30],[0,0,1.5,4],[0,0,10,1001],[10,10,20,20]]}\n```')
        self.assertEqual(answer, 'Found cats.')
        self.assertEqual(boxes, (AnnotationBox(1, (0, 1, 1000, 999)), AnnotationBox(9, (10, 10, 20, 20))))
        answer, boxes = split_annotation_answer(prefix + '{"boxes":['
            '{"id":3,"label":"Left\\n cat\\u0000","bbox":[0,0,30,40]},'
            '{"id":3,"bbox":[0,0,50,60]},'
            '{"id":false,"bbox":[0,0,40,50]},'
            '{"id":5,"label":42,"bbox":[40,50,60,70]}]}')
        self.assertEqual(boxes, (AnnotationBox(3, (0, 0, 30, 40), 'Left cat'),
                                 AnnotationBox(5, (40, 50, 60, 70))))
        self.assertEqual(split_annotation_answer(prefix + '{"boxes":[]}'), (answer, ()))
        self.assertEqual(split_annotation_answer(prefix + '{invalid'), (answer, None))
        self.assertEqual(split_annotation_answer('{"boxes":[[0,0,10,10]]}'), ('', None))
        self.select()
        self.overlay.annotation_checkbox.setChecked(True)
        self.overlay.send_question('Find cats')
        self.overlay.receive_result(self.overlay.generation, prefix + '{invalid')
        self.assertEqual(self.overlay.answer_widget.toPlainText(), answer)
        self.assertEqual(self.overlay.annotation_status.text(), 'No valid box coordinates received.')
        self.assertFalse(self.overlay.annotation_status.isHidden())
        self.assertFalse(self.overlay.annotation_boxes)
        self.overlay.begin_editing()
        self.overlay.send_question('Find dogs')
        self.overlay.receive_result(self.overlay.generation, 'No dogs.\n' + BOX_MARKER + '\n{"boxes":[]}')
        self.assertTrue(self.overlay.annotation_status.isHidden())
        self.assertEqual(self.overlay.answer_widget.toPlainText(), 'No dogs.')
        self.assertFalse(self.overlay.annotation_boxes)

    def test_annotation_paints_on_crop_and_moves_with_pin(self):
        pixmap = QPixmap(1500, 1350)
        pixmap.setDevicePixelRatio(1.5)
        background = QColor('#334455')
        pixmap.fill(background)
        self.overlay.snapshot = pixmap
        self.select()
        self.overlay.annotation_checkbox.setChecked(True)
        original = self.overlay._image_url()
        self.overlay.send_question('Mark the cat')
        reply = ('One cat.\n' + BOX_MARKER + '\n'
                 '{"boxes":[{"id":1,"label":"Cat","bbox":[250,250,750,750]}]}')
        self.overlay.receive_result(self.overlay.generation, reply)

        def check_pixels():
            capture = self.overlay.grab(self.overlay.bounds)
            image = capture.toImage()
            x = round(image.width() * 0.25)
            y = image.height() // 2
            outline = image.pixelColor(x, y)
            self.assertGreater(outline.red() - outline.blue(), 45)
            self.assertEqual(image.pixelColor(x + 2, y), background)
            self.assertEqual(image.pixelColor(image.width() // 2, y), background)
            self.assertEqual(image.pixelColor(x + 1, round(image.height() * 0.25) - 1), QColor(theme.ACCENT))

        check_pixels()
        self.assertTrue(self.overlay.pin_answer())
        self.overlay.move(self.overlay.pos() + QPoint(30, 20))
        check_pixels()
        self.assertEqual(self.overlay._image_url(), original)
        self.overlay._open_link(QUrl('renaclip-box:1'))
        highlighted = self.overlay.grab(self.overlay.bounds).toImage()
        x = round(highlighted.width() * 0.25)
        outline = highlighted.pixelColor(x, highlighted.height() // 2)
        self.assertGreater(outline.green(), 100)
        self.assertEqual(highlighted.pixelColor(x + 1, round(highlighted.height() * 0.25) - 1), QColor(theme.ACCENT_LIGHT))
        self.overlay.begin_editing()
        self.assertTrue(self.overlay.send_question('Mark dogs instead'))
        self.assertFalse(self.overlay.annotation_boxes)
        self.assertIsNone(self.overlay._highlighted_box)

    def test_referenced_box_pixels_cover_overlapping_annotations_only(self):
        self.select()
        self.overlay.annotation_boxes = (
            AnnotationBox(1, (200, 200, 800, 800)),
            AnnotationBox(2, (500, 500, 900, 950), 'Overlapping'),
        )

        def grab():
            return self.overlay.grab(self.overlay.bounds).toImage()

        def pixel(image, x, y):
            return image.pixelColor(round(image.width() * x), round(image.height() * y))

        before = grab()
        self.assertGreater(pixel(before, .50, .65).red(), 120)  # Box 2 outline
        self.assertEqual(pixel(before, .51, .48), QColor(theme.ACCENT))  # Box 2 label
        self.overlay._open_link(QUrl('renaclip-box:1'))
        selected = grab()
        expected = pixel(selected, .45, .65)  # Highlighted image with no overlap
        self.assertEqual(pixel(selected, .50, .65), expected)
        self.assertEqual(pixel(selected, .51, .48), expected)
        self.assertEqual(pixel(selected, .90, .65), pixel(before, .90, .65))
        self.overlay._highlighted_box = None
        self.assertEqual(grab(), before)

    def test_progressive_markdown_and_caption(self):
        self.select()
        self.overlay.send_question("What?")
        token=self.overlay.generation
        self.overlay.receive_delta(token, " ")
        self.assertFalse(self.overlay.answer_visible)
        self.overlay.receive_delta(token, "**Bold** [Source](https://example.com)")
        APP.processEvents()
        self.assertTrue(self.overlay.answer_visible)
        self.assertFalse(self.overlay.waiting_visible)
        doc=self.overlay.answer_widget.document()
        self.assertNotIn("**", doc.toPlainText())
        cursor=doc.find("Bold")
        self.assertGreater(cursor.charFormat().fontWeight(), 400)
        self.assertEqual(doc.find("Source").charFormat().anchorHref(), "https://example.com")
        self.assertEqual(self.overlay.model_caption, "vision / High")
        self.assertNotIn("SECRET", self.overlay.answer_caption.text())
    def test_progressive_matrix_and_inline_formulas(self):
        self.select()
        self.overlay.send_question("Explain the matrix")
        token = self.overlay.generation
        self.overlay.receive_delta(token, r"Inline \(\hat{x}_i^m\)." + "\n\n" + r"\[\begin{bmatrix}x\\")
        APP.processEvents()
        browser = self.overlay.answer_widget
        self.assertEqual(len(browser.formula_sources), 1)
        self.assertIn(r"\begin{bmatrix}", browser.toPlainText())
        self.overlay.receive_delta(token, r"y\\1\end{bmatrix}\]")
        self.assertTrue(self.overlay._answer_refresh.isActive())
        QTest.qWait(95)
        self.assertEqual(len(browser.formula_sources), 2)
        self.assertNotIn(r"\begin{bmatrix}", browser.toPlainText())
        self.assertTrue(self.overlay.answer_visible)
        self.assertLessEqual(self.overlay.answer_bounds.height(), 560)
        self.overlay.receive_result(token, self.overlay.answer)
        self.assertEqual(len(browser.formula_sources), 2)
        self.assertFalse(self.overlay.pending)

    def test_stream_batches_rapid_deltas_and_finishes_without_stale_refresh(self):
        self.select()
        self.overlay.send_question('OCR')
        token = self.overlay.generation
        browser = self.overlay.answer_widget
        self.overlay.receive_delta(token, '### OCR')
        for chunk in ('\n\n1. **Mode:** ', r'\(p(x', r')\)', '\n2. Next'):
            self.overlay.receive_delta(token, chunk)
        self.assertEqual(browser.toPlainText(), 'OCR')
        self.assertTrue(self.overlay._answer_refresh.isActive())
        self.overlay.receive_result(token, self.overlay.answer)
        self.assertFalse(self.overlay._answer_refresh.isActive())
        self.assertIn('Next', browser.toPlainText())
        self.assertEqual(len(browser.formula_sources), 1)
        self.assertNotIn('RENACLIPMATH', browser.toPlainText())

    def test_reselection_cancel_and_stale_callbacks(self):
        self.select(); self.overlay.send_question("old")
        token=self.overlay.generation
        future=self.executor.calls[-1][0]
        self.overlay.begin_selection(10,700)
        self.overlay.finish_selection(100,800)
        future.cancel.assert_called_once()
        self.overlay.receive_delta(token,"stale")
        self.overlay.receive_result(token,"stale")
        self.assertEqual(self.overlay.answer, "")
        self.assertFalse(self.overlay.pending)
    def test_completed_click_edit_preserves_answer(self):
        self.select(); self.overlay.send_question("old")
        self.overlay.receive_result(self.overlay.generation,"old answer")
        self.assertFalse(self.overlay.send_question("locked"))
        QTest.mouseClick(self.overlay.question_widget.viewport(), Qt.MouseButton.LeftButton)
        self.assertTrue(self.overlay.editing)
        self.assertEqual(self.overlay.answer,"old answer")
        self.assertTrue(self.overlay.send_question("edited"))
        self.assertFalse(self.overlay.answer_visible)
        self.assertTrue(self.overlay.waiting_visible)
    def test_escape_and_reopen(self):
        self.select(); self.overlay.send_question("pending")
        signal=Mock(); self.overlay.closed.connect(signal)
        QTest.keyClick(self.overlay.question_widget, Qt.Key.Key_Escape)
        self.assertFalse(self.overlay.isVisible())
        self.executor.calls[-1][0].cancel.assert_called_once()
        signal.assert_called_once()
        self.overlay.close(); signal.assert_called_once()
        another=ScreenshotOverlay({"model":"new"},self.executor,screenshot=QPixmap(600,500),work_area=QRect(0,0,600,500))
        another.start(); APP.processEvents()
        self.assertTrue(another.isVisible()); another.close()
    def test_adaptive_height_and_failure_retry(self):
        self.select(); self.overlay.send_question("ask")
        self.overlay.receive_delta(self.overlay.generation,"short")
        short=self.overlay.answer_bounds.height()
        self.overlay.receive_delta(self.overlay.generation," long text "*1000)
        QTest.qWait(95)
        self.assertGreater(self.overlay.answer_bounds.height(),short)
        self.assertLessEqual(self.overlay.answer_bounds.height(),560)
        self.assertLessEqual(self.overlay.answer_bounds.bottom(),860)
        self.overlay.receive_error(self.overlay.generation,RuntimeError("secret error"))
        self.assertNotIn("secret",self.overlay.answer)
        self.assertTrue(self.overlay.send_question("retry"))
    def test_links_validate_and_do_not_edit(self):
        self.select(); self.overlay.send_question("ask")
        self.overlay.receive_result(self.overlay.generation,"[Source](https://example.com)")
        with patch("interfaces.screenshot_overlay.QDesktopServices.openUrl") as opening:
            self.overlay._open_link(QUrl("https://example.com"))
            self.overlay._open_link(QUrl("file:///C:/test"))
            opening.assert_called_once()
        self.assertFalse(self.overlay.editing)
        APP.processEvents()
        cursor = self.overlay.answer_widget.document().find("Source")
        cursor.setPosition(cursor.selectionStart() + 1)
        position = self.overlay.answer_widget.cursorRect(cursor).center()
        with patch("interfaces.screenshot_overlay.QDesktopServices.openUrl") as opening:
            QTest.mouseClick(self.overlay.answer_widget.viewport(), Qt.MouseButton.LeftButton, pos=position)
            opening.assert_called_once()
        self.assertFalse(self.overlay.editing)
        self.assertFalse(safe_url("javascript:alert(1)"))
        self.assertFalse(safe_url("https://user:pass@example.com"))
    def test_remote_resources_blocked_and_dpr_crop(self):
        import base64
        from PySide6.QtGui import QImage
        from PySide6.QtGui import QTextDocument
        self.assertTrue(self.overlay.answer_widget.loadResource(QTextDocument.ResourceType.ImageResource, QUrl("https://example.com/a.png")).isEmpty())
        pixmap = QPixmap(1200, 1000)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(QColor("red"))
        self.overlay.snapshot = pixmap
        self.overlay.bounds = QRect(10, 20, 100, 80)
        payload = self.overlay._image_url().split(",", 1)[1]
        image = QImage.fromData(base64.b64decode(payload))
        self.assertEqual((image.width(), image.height()), (200, 160))

    def test_composite_respects_negative_origin_and_dpr(self):
        class Screen:
            def __init__(self, geometry, dpr, color):
                self.rect,self.dpr,self.color=geometry,dpr,color
            def geometry(self): return self.rect
            def devicePixelRatio(self): return self.dpr
            def grabWindow(self, handle):
                p=QPixmap(int(self.rect.width()*self.dpr),int(self.rect.height()*self.dpr)); p.setDevicePixelRatio(self.dpr); p.fill(QColor(self.color)); return p
        pixmap,virtual=capture_desktop([Screen(QRect(-100,0,100,100),1,"red"),Screen(QRect(0,0,100,100),2,"blue")])
        self.assertEqual(virtual,QRect(-100,0,200,100))
        self.assertEqual(pixmap.devicePixelRatio(),2)
        self.assertEqual(pixmap.toImage().pixelColor(50,50),QColor("red"))
        self.assertEqual(pixmap.toImage().pixelColor(250,50),QColor("blue"))

if __name__ == "__main__": unittest.main()

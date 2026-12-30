"""Synthetic pointer/UIA inputs; no live desktop monitoring or provider calls."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from concurrent.futures import Future
from pathlib import Path
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QPoint, QRect, Qt, QEvent, QCoreApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import config_loader
from interfaces.application import Runtime
from interfaces.selection_toolbar import SelectionController, SelectionMiss, WindowsPointer

APP = QApplication.instance() or QApplication([])


class ToolbarTests(unittest.TestCase):
    def setUp(self):
        self.keys = set()
        self.pointer = Mock(double_click=0.5)
        self.pointer.down.side_effect = lambda key: key in self.keys
        self.pointer.foreground.return_value = 123
        self.pointer.allowed.return_value = True
        self.worker = Mock(results=queue.SimpleQueue())
        self.controller = SelectionController(pointer=self.pointer, worker=self.worker)
        self.controller.timer.stop()
        self.controller.configure([{'name': 'Translate'}, {'name': 'Explain'}, {'name': 'Summarize'}], True)
        self.action = Mock()
        self.controller.action.connect(self.action)
        self.addCleanup(self.controller.close)
        self.enterContext(patch('interfaces.selection_toolbar.QCursor.pos', return_value=QPoint(150, 100)))

    def gesture(self, start=(90, 100), end=(150, 100)):
        self.pointer.position.return_value = start
        self.keys.add(1)
        self.controller._tick()
        self.pointer.position.return_value = end
        self.keys.clear()
        self.controller._tick()

    def respond(self, text='sample'):
        token, hwnd, point = self.worker.submit.call_args.args[0]
        self.assertEqual(hwnd, 123)
        self.assertEqual(point, (150, 100))
        self.worker.results.put((token, text))
        self.controller._tick()
        APP.processEvents()

    def select(self):
        self.gesture()
        self.assertTrue(self.controller.delay.isActive())
        self.controller.delay.stop()
        self.controller._query()
        self.respond()
        self.assertTrue(self.controller.bar.isVisible())
        self.action.assert_not_called()

    def test_chromium_rechecks_warming_document_and_bounds(self):
        self.gesture()
        for result in (SelectionMiss.NO_PATTERN, SelectionMiss.NO_BOUNDS, 'sample'):
            self.assertTrue(self.controller.delay.isActive())
            self.controller.delay.stop()
            self.controller._query()
            self.respond(result)
        self.assertTrue(self.controller.bar.isVisible())
        self.assertEqual(self.worker.submit.call_count, 3)
        self.controller.bar.copy.click()
        self.respond(SelectionMiss.EMPTY)
        self.assertFalse(self.controller.delay.isActive())
        self.action.assert_not_called()

    def test_manual_copy_only_after_drag_and_keyboard_copy_with_matching_owner(self):
        self.pointer.clipboard_version.return_value = 5
        self.pointer.owns_copy.return_value = True
        self.gesture()
        self.controller.delay.stop()
        self.controller._query()
        self.keys.update((0x11, 0x43))
        self.pointer.clipboard_version.return_value = 6
        with patch('interfaces.selection_toolbar.QApplication.clipboard') as clipboard:
            clipboard.return_value.text.return_value = 'manually copied text'
            self.respond(SelectionMiss.NO_PATTERN)
            self.assertTrue(self.controller.bar.isVisible())
            self.assertFalse(self.controller.bar.copy.isVisible())
            clipboard.assert_not_called()
            self.controller.bar.chat.click()
            self.action.assert_called_once_with('chat', -1, 'manually copied text')
            self.pointer.owns_copy.assert_called_with(123, 6, allow_ownerless=False)

    def test_unidentified_copy_requires_opt_in_and_text_format(self):
        pointer = WindowsPointer.__new__(WindowsPointer)
        pointer.user = Mock()
        pointer.user.GetForegroundWindow.return_value = 123
        pointer.user.GetClipboardSequenceNumber.return_value = 6
        pointer.user.GetClipboardOwner.return_value = None
        pointer.user.IsClipboardFormatAvailable.return_value = True
        self.assertFalse(pointer.owns_copy(123, 6))
        self.assertTrue(pointer.owns_copy(123, 6, allow_ownerless=True))
        self.assertFalse(pointer.owns_copy(123, 7, allow_ownerless=True))
        self.assertFalse(pointer.owns_copy(321, 6, allow_ownerless=True))
        pointer.user.IsClipboardFormatAvailable.return_value = False
        self.assertFalse(pointer.owns_copy(123, 6, allow_ownerless=True))
        pointer.user.IsClipboardFormatAvailable.return_value = True
        pointer.user.GetClipboardOwner.return_value = 456
        def pid(hwnd, out):
            out._obj.value = hwnd
        pointer.user.GetWindowThreadProcessId.side_effect = pid
        self.assertFalse(pointer.owns_copy(123, 6, allow_ownerless=True))
        pointer.user.GetClipboardOwner.return_value = 123
        self.assertTrue(pointer.owns_copy(123, 6))

    def _ownerless_gesture(self):
        self.controller.configure([], True, clipboard_compatibility=True)
        self.pointer.clipboard_version.return_value = 11
        self.pointer.owns_copy.side_effect = lambda h, v, *, allow_ownerless: (
            allow_ownerless and self.pointer.foreground() == h and self.pointer.clipboard_version() == v)
        self.gesture()
        for _ in range(3):
            self.controller.delay.stop()
            self.controller._query()
            self.respond(SelectionMiss.NO_PATTERN)
        self.assertTrue(self.controller._waiting_for_copy)
        self.assertFalse(self.controller.bar.isVisible())

    def test_ownerless_copy_reads_only_after_action_and_checks_again(self):
        self._ownerless_gesture()
        with patch('interfaces.selection_toolbar.QApplication.clipboard') as clipboard:
            self.keys.update((0x11, 0x43))
            self.pointer.clipboard_version.return_value = 12
            self.controller._tick()
            self.assertTrue(self.controller.bar.isVisible())
            self.assertFalse(self.controller.bar.copy.isVisible())
            clipboard.assert_not_called()
            clipboard.return_value.text.return_value = 'user copy'
            self.controller.bar.chat.click()
            self.action.assert_called_once_with('chat', -1, 'user copy')
            self.assertEqual(self.pointer.owns_copy.call_count, 3)

    def test_ownerless_copy_rejected_when_stale_or_window_changes(self):
        for reason in ('timeout', 'other_window', 'new_copy', 'during_read', 'no_chord'):
            with self.subTest(reason=reason), patch('interfaces.selection_toolbar.QApplication.clipboard') as cb:
                self.pointer.foreground.return_value = 123
                self.keys.clear()
                self._ownerless_gesture()
                if reason == 'timeout':
                    self.controller._copy_deadline = 0
                if reason != 'no_chord':
                    self.keys.update((0x11, 0x43))
                self.pointer.clipboard_version.return_value = 12
                self.controller._tick()
                if reason == 'other_window':
                    self.pointer.foreground.return_value = 456
                if reason == 'new_copy':
                    self.pointer.clipboard_version.return_value = 13
                if reason == 'during_read':
                    def change_version():
                        self.pointer.clipboard_version.return_value = 13
                        return 'replaced'
                    cb.return_value.text.side_effect = change_version
                self.controller.bar.chat.click()
                if reason != 'during_read':
                    cb.assert_not_called()
                self.action.assert_not_called()
                self.assertFalse(self.controller.bar.isVisible())

    def test_rejected_selection_cannot_fall_back_to_clipboard(self):
        self.pointer.clipboard_version.return_value = 7
        self.gesture()
        self.controller.delay.stop()
        self.controller._query()
        self.respond(None)
        self.keys.update((0x11, 0x43))
        self.pointer.clipboard_version.return_value = 8
        self.controller._tick()
        self.assertFalse(self.controller.bar.isVisible())
        self.assertIsNone(self.controller.target)
        self.pointer.owns_copy.assert_not_called()

    def test_external_clipboard_change_never_becomes_selection(self):
        self.pointer.clipboard_version.return_value = 44
        self.gesture()
        for _ in range(3):
            self.controller.delay.stop()
            self.controller._query()
            self.respond(SelectionMiss.NO_PATTERN)
        self.assertFalse(self.controller.delay.isActive())
        self.pointer.clipboard_version.return_value = 45
        self.controller._tick()
        self.assertIsNone(self.controller.target)
        self.assertFalse(self.controller.bar.isVisible())
        self.action.assert_not_called()

    def test_copied_toolbar_omits_copy_slot_and_restores_it_on_selection(self):
        bar = self.controller.bar
        bar.present(QPoint(300, 200), ['Short'], True, copied=True)
        APP.processEvents()
        copied_width = bar.width()
        self.assertFalse(bar.copy.isVisible())
        bar.hide()
        bar.present(QPoint(300, 200), ['Short'], True)
        APP.processEvents()
        self.assertTrue(bar.copy.isVisible())
        self.assertEqual(bar.copy.text(), 'Copy')
        self.assertGreaterEqual(bar.width() - copied_width, bar.copy.width())

    def test_more_cancels_only_this_popup_timeout(self):
        bar = self.controller.bar
        with patch('interfaces.selection_toolbar.monotonic', return_value=100) as clock:
            self.select()
            QTest.mouseClick(bar.more, Qt.MouseButton.LeftButton)
            clock.return_value = 160
            self.controller._tick()
            self.assertTrue(bar.skills[2].isVisible())
            self.action.assert_not_called()
            self.gesture((150, 100))
            self.assertFalse(bar.isVisible())
            self.select()
            clock.return_value = 171
            self.controller._tick()
            self.assertFalse(bar.isVisible())
            self.assertIsNone(self.controller.selected)

    def test_panel_press_keeps_open_but_escape_still_dismisses(self):
        self.select()
        bar = self.controller.bar
        deadline = self.controller.expires
        QTest.mouseClick(bar.row.parentWidget(), Qt.MouseButton.LeftButton, pos=QPoint(3, 3))
        with patch('interfaces.selection_toolbar.monotonic', return_value=deadline + 60):
            self.controller._tick()
            self.assertTrue(bar.isVisible())
            self.keys.add(0x1B)
            self.controller._tick()
            self.assertFalse(bar.isVisible())

    def test_more_keeps_manual_copy_usable_but_not_if_clipboard_changes(self):
        for changed in (False, True):
            with self.subTest(changed=changed), patch('interfaces.selection_toolbar.QApplication.clipboard') as cb:
                self.keys.clear()
                self.action.reset_mock()
                self.pointer.clipboard_version.return_value = 5
                self.pointer.owns_copy.return_value = True
                self.gesture()
                self.controller.delay.stop()
                self.controller._query()
                self.keys.update((0x11, 0x43))
                self.pointer.clipboard_version.return_value = 6
                self.respond(SelectionMiss.NO_PATTERN)
                bar = self.controller.bar
                deadline = self.controller.expires
                bar.more.click()
                with patch('interfaces.selection_toolbar.monotonic', return_value=deadline + 60):
                    self.controller._tick()
                    self.assertTrue(bar.skills[2].isVisible())
                    cb.assert_not_called()
                    if changed:
                        self.pointer.clipboard_version.return_value = 7
                        self.controller._tick()
                        self.assertFalse(bar.isVisible())
                        cb.assert_not_called()
                        self.action.assert_not_called()
                    else:
                        cb.return_value.text.return_value = 'sample'
                        bar.skills[2].click()
                        self.action.assert_called_once_with('skill', 2, 'sample')

    def test_toolbar_uses_current_labels_and_shrinks_on_reopen(self):
        bar = self.controller.bar
        screen = Mock()
        screen.availableGeometry.return_value = QRect(0, 0, 1920, 1080)
        names = ['Chinese to English Translator', 'Terminology expert', 'Short']
        if APP.platformName() == 'offscreen':
            # Fontless Qt uses square placeholder glyphs. Exercise the same
            # fit-without-elision case without depending on Windows font metrics.
            names = ['Translate', 'Explain', 'Short']
        with patch('interfaces.selection_toolbar.QApplication.screenAt', return_value=screen):
            bar.present(QPoint(600, 300), names, True, copied=True)
            APP.processEvents()
            self.assertEqual(bar.skills[0].text(), names[0])
            self.assertEqual(bar.skills[1].text(), names[1])
            wide = bar.width()
            bar.more.click()
            APP.processEvents()
            self.assertLess(bar.width(), wide)
            self.assertEqual(bar.width(), bar.row.sizeHint().width())
            bar.hide()
            bar.present(QPoint(600, 300), ['A', 'B', 'C'], True)
            APP.processEvents()
            self.assertLess(bar.width(), wide)
            self.assertEqual(bar.width(), bar.row.sizeHint().width())
            self.assertEqual(bar.more.width(), bar.more.sizeHint().width())

    def test_toolbar_caps_width_and_retains_full_tooltips(self):
        bar = self.controller.bar
        screen = Mock()
        names = ['Translate ' * 20, 'Explain ' * 20, 'Short']
        with patch('interfaces.selection_toolbar.QApplication.screenAt', return_value=screen):
            screen.availableGeometry.return_value = QRect(0, 0, 1920, 1080)
            bar.present(QPoint(600, 300), names, True, copied=True)
            APP.processEvents()
            self.assertLessEqual(bar.width(), 600)
            for button, name in zip(bar.skills[:2], names):
                self.assertTrue(button.text().endswith(('…', '...')))
                self.assertTrue(button.toolTip().endswith(name))
            wide = bar.width()
            bar.more.click()
            APP.processEvents()
            self.assertLess(bar.width(), wide)
            self.assertEqual(bar.skills[2].text(), 'Short')

    def test_toolbar_shortens_only_overflowing_skill_on_small_monitor(self):
        bar = self.controller.bar
        screen = Mock()
        screen.availableGeometry.return_value = QRect(0, 0, 550, 480)
        with patch('interfaces.selection_toolbar.QApplication.screenAt', return_value=screen):
            bar.present(QPoint(535, 300), ['Test ' * 90, 'Short'], True, copied=True)
            APP.processEvents()
            self.assertLessEqual(bar.width(), 550)
            self.assertEqual(bar.skills[1].text(), 'Short')
            self.assertNotEqual(bar.skills[0].text(), 'Test ' * 90)
            self.assertTrue(bar.skills[0].toolTip().endswith('Test ' * 90))

    def test_drag_actions_revalidate_selection_before_dispatch(self):
        self.select()
        bar = self.controller.bar
        self.assertTrue(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        self.assertTrue(bar.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bar.geometry().bottom() < 100)
        self.assertTrue(bar.skills[0].isVisible())
        self.assertFalse(bar.skills[2].isVisible())
        QTest.mouseClick(bar.more, Qt.MouseButton.LeftButton)
        self.assertTrue(bar.skills[2].isVisible())
        QTest.mouseClick(bar.skills[2], Qt.MouseButton.LeftButton)
        self.action.assert_not_called()
        self.respond()
        self.action.assert_called_once_with('skill', 2, 'sample')
        self.assertIsNone(self.controller.selected)
        self.assertFalse(bar.isVisible())

    def test_stale_and_changed_selection_never_send(self):
        self.select()
        self.controller.bar.chat.click()
        self.respond('different')
        self.action.assert_not_called()
        self.select()
        self.controller.bar.copy.click()
        self.pointer.foreground.return_value = 456
        self.respond()
        self.action.assert_not_called()
        self.assertFalse(self.controller.bar.isVisible())

    def test_escape_and_outside_click_clear_ephemeral_selection(self):
        self.select()
        self.keys.add(0x1B)
        self.controller._tick()
        self.assertIsNone(self.controller.selected)
        self.keys.clear()
        self.select()
        self.gesture((150, 100))
        self.assertFalse(self.controller.bar.isVisible())
        self.assertIsNone(self.controller.selected)

    def test_reject_disallowed_source_and_single_click(self):
        self.pointer.allowed.return_value = False
        self.gesture()
        self.assertFalse(self.controller.delay.isActive())
        self.pointer.allowed.return_value = True
        self.gesture((150, 100))
        self.assertFalse(self.controller.delay.isActive())
        self.gesture((150, 100))
        self.assertTrue(self.controller.delay.isActive())
        self.controller.delay.stop()
        self.controller._query()
        self.respond('')
        self.assertFalse(self.controller.bar.isVisible())
        self.action.assert_not_called()

    def test_reconfigure_invalidates_old_result_and_hides_disabled_chat(self):
        self.select()
        self.controller.configure([], False)
        self.respond('late')
        self.assertFalse(self.controller.bar.isVisible())
        self.select()
        self.assertFalse(self.controller.bar.chat.isVisible())
        self.assertFalse(self.controller.bar.more.isVisible())
        self.controller.bar.copy.click()
        self.respond()
        self.action.assert_called_once_with('copy', -1, 'sample')


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        config = Path(directory) / 'config.json'
        self.enterContext(patch.object(config_loader, 'CONFIG_PATH', config))
        self.enterContext(patch('interfaces.application.CONFIG_PATH', config))
        self.enterContext(patch('interfaces.application.DATA_DIR', Path(directory)))
        self.enterContext(patch('interfaces.conversation_window.foreground_window'))
        config_loader.save_config([{'name': 'Translate', 'prompt': 'Translate', 'popup_mode': False}],
                                  {'SELECTION_TOOLBAR_ENABLED': True})
        self.runtime = Runtime(APP, hooks=False, show=False)
        self.addCleanup(self.cleanup_runtime)
        self.assertIsNone(self.runtime.selection_controller)

    def cleanup_runtime(self):
        self.runtime.close()
        self.runtime.window.hide_on_close = False
        self.runtime.window.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_chat_is_preview_only_and_preserves_existing_draft(self):
        self.runtime.run_chat()
        chat = self.runtime.chat_window
        chat.input.setPlainText('explain this')
        with patch.object(self.runtime.executor, 'submit') as submit:
            self.runtime._selection_action('chat', -1, 'line one\nline two')
            self.assertEqual(chat.input.toPlainText(), 'explain this')
            self.assertTrue(chat.quote_panel.isVisible())
            self.assertEqual(chat._selection_quote, 'line one\nline two')
            chat._save()
            self.assertNotIn('line one', str(chat.store.load()))
            submit.assert_not_called()
            chat.quote_selection('')
            self.assertFalse(chat.quote_panel.isVisible())
            chat.quote_selection('selected')
            submit.side_effect = lambda coro, **kw: (coro.close(), Future())[1]
            self.assertTrue(chat.send_message())
            self.assertEqual(chat._turn['text'], '> selected\n\nexplain this')
            self.assertFalse(chat.quote_panel.isVisible())

    def test_selection_skill_uses_popup_not_clipboard(self):
        observed = []
        def capture(coro, **kwargs):
            observed.append(coro.cr_frame.f_locals['text'])
            coro.close()
            return Future()
        with patch.object(self.runtime.executor, 'submit', side_effect=capture), \
                patch.object(self.runtime, 'set_clipboard') as copy:
            self.runtime._selection_action('skill', 0, 'selected text')
            self.assertEqual(observed, ['selected text'])
            self.assertEqual(len(self.runtime.skill_popups), 1)
            copy.assert_not_called()
            self.runtime._selection_action('copy', -1, 'selected text')
            copy.assert_called_once_with('selected text')

    def test_setting_toggle_and_teardown(self):
        with patch('interfaces.application.sys.platform', 'win32'), \
                patch('interfaces.selection_toolbar.SelectionController') as controller:
            self.runtime.hooks_enabled = True
            self.runtime._configure_selection_toolbar()
            controller.assert_called_once_with(self.runtime)
            self.runtime.state.selection_toolbar_enabled = False
            self.runtime._configure_selection_toolbar()
            controller.return_value.close.assert_called_once()
            self.assertIsNone(self.runtime.selection_controller)


if __name__ == '__main__':
    unittest.main()

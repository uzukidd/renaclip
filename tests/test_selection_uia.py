import ctypes
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from interfaces import selection_uia as selection


_HWND = 37
_UIA = SimpleNamespace(UIA_DocumentControlTypeId=50030, UIA_EditControlTypeId=50004,
                       UIA_TextPatternId=10014, IUIAutomationTextPattern=object())


def _element(native=None, parent=None, control=50020, password=False, pattern=None):
    unknown = Mock() if pattern else None
    if unknown:
        unknown.QueryInterface.return_value = pattern
    return SimpleNamespace(CurrentNativeWindowHandle=native, CurrentControlType=control,
                           CurrentIsPassword=password, parent=parent,
                           GetCurrentPattern=Mock(return_value=unknown))


class SelectionTests(unittest.TestCase):
    """All window, focus and text calls here operate on fakes only."""

    def setUp(self):
        self.user = Mock()
        self.user.GetForegroundWindow.return_value = _HWND
        self.user.WindowFromPhysicalPoint.return_value = 38
        self.user.GetAncestor.side_effect = lambda h, ga: _HWND if h == 38 else h
        self.api = Mock()
        self.api.CompareElements.side_effect = lambda a, b: a is b
        self.api.RawViewWalker.GetParentElement.side_effect = lambda e: e.parent
        self.pattern = Mock(SupportedTextSelection=1)
        self.ranges = self.pattern.GetSelection.return_value
        self.ranges.Length = 1
        self.selected = self.ranges.GetElement.return_value
        self.selected.CompareEndpoints.return_value = -3
        self.selected.GetBoundingRectangles.return_value = (-120, 5, 20, 16)
        self.selected.GetText.return_value = ' 示例 '
        self.root = _element(native=_HWND)
        self.edit = _element(parent=self.root, control=50004, pattern=self.pattern)
        self.api.ElementFromPoint.return_value = self.edit
        self.api.GetFocusedElement.return_value = self.edit
        self.enterContext(patch.object(sys, 'platform', 'win32'))
        self.enterContext(patch.object(selection, '_user32', return_value=self.user))
        self.enterContext(patch.object(selection._local, 'client', (self.api, _UIA), create=True))

    def read(self):
        return selection.read_selection(_HWND, -98, 15)

    def test_nested_point_takes_precedence_and_preserves_whitespace(self):
        focus = _element(parent=self.root)
        self.api.GetFocusedElement.return_value = focus
        self.assertEqual(self.read(), ' 示例 ')
        point, = self.api.ElementFromPoint.call_args.args
        self.assertIsInstance(point, ctypes.wintypes.POINT)
        self.assertEqual((point.x, point.y), (-98, 15))
        self.api.GetFocusedElement.assert_called_once_with()
        focus.GetCurrentPattern.assert_not_called()
        self.selected.GetText.assert_called_once_with(16001)
        self.pattern.DocumentRange.GetText.assert_not_called()

    def test_document_ancestor_and_focus_fallback(self):
        self.edit.CurrentControlType = 50030
        self.api.ElementFromPoint.return_value = _element(parent=self.edit)
        self.api.GetFocusedElement.return_value = None
        self.assertEqual(self.read(), ' 示例 ')
        self.api.ElementFromPoint.return_value = _element(native=38)
        self.api.GetFocusedElement.return_value = self.edit
        self.assertEqual(self.read(), ' 示例 ')
        self.assertEqual(self.api.GetFocusedElement.call_count, 2)

    def test_invalid_handle_or_wrapped_coordinates_skip_uia(self):
        self.assertIsNone(selection.read_selection(0, -98, 15))
        self.assertIsNone(selection.read_selection(_HWND, 2**32 - 98, 15))
        self.api.ElementFromPoint.assert_not_called()

    def test_wrong_foreground_or_occluded_point_skips_uia(self):
        self.user.GetForegroundWindow.return_value = 99
        self.assertIsNone(self.read())
        self.user.GetForegroundWindow.return_value = _HWND
        self.user.WindowFromPhysicalPoint.return_value = 99
        self.assertIsNone(self.read())
        self.api.ElementFromPoint.assert_not_called()
        self.api.GetFocusedElement.assert_not_called()

    def test_password_or_foreign_ancestor_stops_before_pattern(self):
        self.root.CurrentIsPassword = True
        self.assertIsNone(self.read())
        self.root.CurrentIsPassword = False
        self.root.CurrentNativeWindowHandle = 99
        self.assertIsNone(self.read())
        self.api.ElementFromPoint.return_value = _element(native=38)
        self.assertIsNone(self.read())
        self.edit.GetCurrentPattern.assert_not_called()

    def test_password_focus_blocks_other_hit_selection_before_pattern(self):
        password = _element(parent=self.root, password=True)
        for focus in (password, _element(parent=password)):
            self.api.GetFocusedElement.return_value = focus
            self.assertIsNone(self.read())
        self.edit.GetCurrentPattern.assert_not_called()
        self.pattern.GetSelection.assert_not_called()

    def test_parent_search_is_bounded(self):
        self.edit.parent = self.edit
        self.assertIsNone(self.read())
        self.assertLessEqual(self.api.RawViewWalker.GetParentElement.call_count, selection._MAX_PARENTS)
        self.edit.GetCurrentPattern.assert_not_called()

    def test_deep_document_and_qt_editor_are_reachable(self):
        for levels in (14, 18, 28):
            with self.subTest(levels=levels):
                current = self.root
                for _ in range(levels - 1):
                    current = _element(parent=current, control=50026)
                self.edit.parent = current
                self.assertEqual(self.read(), ' 示例 ')

    def test_empty_chromium_leaf_does_not_hide_document_selection(self):
        leaf = Mock(SupportedTextSelection=1)
        leaf.GetSelection.return_value.Length = 0
        self.edit.CurrentControlType = _UIA.UIA_DocumentControlTypeId
        self.api.ElementFromPoint.return_value = _element(parent=self.edit, pattern=leaf)
        self.assertEqual(self.read(), ' 示例 ')
        leaf.GetSelection.assert_called_once()
        self.pattern.GetSelection.assert_called_once()

    def test_missing_pattern_and_delayed_geometry_are_retryable_but_password_is_not(self):
        self.edit.GetCurrentPattern.return_value = None
        self.assertIs(selection.probe_selection(_HWND, -98, 15), selection.SelectionMiss.NO_PATTERN)
        self.edit.GetCurrentPattern.return_value = _element(pattern=self.pattern).GetCurrentPattern.return_value
        self.selected.GetBoundingRectangles.return_value = ()
        self.assertIs(selection.probe_selection(_HWND, -98, 15), selection.SelectionMiss.NO_BOUNDS)
        self.edit.GetCurrentPattern.reset_mock()
        self.edit.CurrentIsPassword = True
        self.assertIsNone(selection.probe_selection(_HWND, -98, 15))
        self.selected.GetText.assert_not_called()
        self.edit.GetCurrentPattern.assert_not_called()

    def test_unsupported_multiple_or_caret_does_not_read_or_fall_back(self):
        other = _element(native=38, pattern=self.pattern)
        self.api.GetFocusedElement.return_value = other
        self.pattern.SupportedTextSelection = 0
        self.assertIsNone(self.read())
        self.pattern.SupportedTextSelection = 2
        for count in (0, 2):
            self.ranges.Length = count
            self.assertIsNone(self.read())
        self.ranges.Length = 1
        self.selected.CompareEndpoints.return_value = 0
        self.assertIsNone(self.read())
        other.GetCurrentPattern.assert_not_called()
        self.selected.GetText.assert_not_called()

    def test_proximity_uses_individual_valid_rectangles(self):
        for bounds in ((), None, (0, 1), (-100, 10, 0, 10), (-100, 10, float('inf'), 10),
                       (-600, 5, 40, 14, 20, 6, 30, 15)):
            with self.subTest(bounds=bounds):
                self.selected.GetBoundingRectangles.return_value = bounds
                self.assertIsNone(self.read())
        self.selected.GetText.assert_not_called()
        self.selected.GetBoundingRectangles.return_value = (440, 5, 40, 14, -108, 6, 30, 15)
        self.assertEqual(self.read(), ' 示例 ')

    def test_text_limit_empty_and_provider_failure(self):
        for text in ('', ' \t\r\n', None, 'x' * 16001, '😀' * 8000 + 'x', '\ud800'):
            self.selected.GetText.return_value = text
            self.assertIsNone(self.read())
        self.selected.GetText.return_value = 'x' * 16000
        self.assertEqual(self.read(), 'x' * 16000)
        self.pattern.GetSelection.side_effect = OSError('provider unavailable')
        self.assertIsNone(self.read())

    def test_foreground_lost_before_or_during_text_read(self):
        def lose_foreground(*args):
            self.user.GetForegroundWindow.return_value = 99
            return 'stale' if args else (-100, 6, 15, 10)

        self.selected.GetText.side_effect = lose_foreground
        self.assertIsNone(self.read())
        self.user.GetForegroundWindow.return_value = _HWND
        self.selected.GetBoundingRectangles.side_effect = lose_foreground
        self.assertIsNone(self.read())
        self.selected.GetText.assert_called_once()


class SessionTests(unittest.TestCase):
    def test_windows_smoke_test_fails_for_missing_comtypes_before_opening_ui(self):
        from interfaces import application
        with patch.object(sys, 'platform', 'win32'), patch('logging.basicConfig'), \
                patch.object(selection, 'comtypes', None), \
                patch.object(application, 'QApplication') as app, self.assertLogs(level='ERROR') as log:
            self.assertEqual(application.run(['--smoke-test', '--hidden']), 1)
        app.assert_not_called()
        app.instance.assert_not_called()
        self.assertIn('comtypes is unavailable', '\n'.join(log.output))

    def test_unavailable_client_still_releases_apartment(self):
        with patch.object(sys, 'platform', 'win32'), patch.object(selection, '_init_mta') as init, \
                patch.object(selection, '_create_client', side_effect=OSError), self.assertLogs(level='ERROR'):
            with self.assertRaisesRegex(RuntimeError, 'caller'):
                with selection.uia_session() as ready, selection.uia_session() as nested:
                    self.assertIs(ready, False)
                    self.assertIs(nested, False)
                    self.assertIsNone(selection._local.client)
                    raise RuntimeError('caller')
            init.assert_called_once_with()
            init.return_value.CoUninitialize.assert_called_once_with()
            self.assertFalse(hasattr(selection._local, 'client'))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows COM')
    def test_native_worker_mta_reuse_without_querying_windows(self):
        def worker():
            for _ in range(2):
                with selection.uia_session() as ready:
                    self.assertIs(ready, True)
                    api, uia = selection._local.client
                    method = next(m for m in uia.IUIAutomation._methods_ if m.name == 'ElementFromPoint')
                    self.assertIs(method.argtypes[0], ctypes.wintypes.POINT)
                    apartment, qualifier = ctypes.c_int(), ctypes.c_int()
                    result = ctypes.windll.ole32.CoGetApartmentType(ctypes.byref(apartment), ctypes.byref(qualifier))
                    self.assertEqual((result, apartment.value), (0, 1))  # APTTYPE_MTA
                    self.assertLess(api.TransactionTimeout, 1000)
                    self.assertLess(api.ConnectionTimeout, 1000)
                    with selection.uia_session() as nested:
                        self.assertIs(nested, True)
                        self.assertIs(api, selection._local.client[0])
                    del api
                self.assertFalse(hasattr(selection._local, 'client'))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(worker).result(timeout=10)


if __name__ == '__main__':
    unittest.main()

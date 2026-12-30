"""Read a Windows UIA selection on a dedicated worker, never via the clipboard."""
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from enum import Enum, auto
from functools import cache
import logging
import math
import os
import sys
import threading


# Both the toolbar and the startup self-test import this module on the UI
# thread before spawning a worker. comtypes initializes the importing thread
# and registers CoUninitialize at process exit, which runs on the main thread.
comtypes = None
if sys.platform == 'win32':
    try:
        import comtypes
    except Exception:
        logging.exception('RenaBar: could not load comtypes on the UI thread')


_MAX_TEXT = 16_000
# Chromium and nested Qt widgets can be more than 17 parents below an HWND.
_MAX_PARENTS = 48
_GA_ROOT = 2
_local = threading.local()
_init_lock = threading.Lock()


@cache
def _user32():
    user = ctypes.WinDLL('user32')
    user.GetForegroundWindow.restype = wintypes.HWND
    user.WindowFromPhysicalPoint.argtypes = [wintypes.POINT]
    user.WindowFromPhysicalPoint.restype = wintypes.HWND
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    return user


def _init_mta():
    if comtypes is None:
        raise RuntimeError('comtypes is unavailable')
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    return comtypes


def _create_client():
    import comtypes.client as client
    from comtypes import COMError

    # Generate bindings in memory, including in read-only PyInstaller bundles.
    directory = client.gen_dir
    client.gen_dir = None
    try:
        uia = client.GetModule(os.path.join(os.environ['SystemRoot'], 'System32', 'UIAutomationCore.dll'))
    finally:
        client.gen_dir = directory
    try:
        api = client.CreateObject(uia.CUIAutomation8, interface=uia.IUIAutomation2)
        api.ConnectionTimeout = 350
        api.TransactionTimeout = 350
    except (AttributeError, OSError, COMError):
        api = client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    return api, uia


@contextmanager
def uia_session():
    """Yield UIA availability while keeping one MTA client on this worker."""
    if hasattr(_local, 'client'):
        yield _local.client is not None
        return
    com = None
    _local.client = None
    try:
        if sys.platform == 'win32':
            try:
                with _init_lock:
                    com = _init_mta()
                    _local.client = _create_client()
            except Exception:
                logging.exception('RenaBar: Windows UI Automation initialization failed')
        yield _local.client is not None
    finally:
        del _local.client  # Release COM pointers before tearing down the apartment.
        if com is not None:
            com.CoUninitialize()


def _on_target(user, hwnd, point):
    return (user.GetForegroundWindow() == hwnd and
            user.GetAncestor(user.WindowFromPhysicalPoint(point), _GA_ROOT) == hwnd)


def _window_path(api, user, hwnd, element):
    # Qt and browser descendants often expose no HWND. Prove ownership before
    # asking *any* of them for a selection, and never walk past a native root.
    path = []
    walker = api.RawViewWalker
    for depth in range(_MAX_PARENTS + 1):
        if not element or element.CurrentIsPassword:
            return None
        path.append(element)
        native = element.CurrentNativeWindowHandle
        if native:
            return path if user.GetAncestor(native, _GA_ROOT) == hwnd else None
        if depth < _MAX_PARENTS:
            element = walker.GetParentElement(element)
    return None


def _near_selection(rects, point):
    # Rectangles are (left, top, width, height) in physical screen pixels. A
    # release just beyond a line end is normal; a gap between lines is not a box.
    if not rects or len(rects) % 4:
        return False
    for i in range(0, len(rects), 4):
        left, top, width, height = rects[i:i + 4]
        if width <= 0 or height <= 0 or not all(map(math.isfinite, (left, top, width, height))):
            continue
        margin = min(32, max(10, height * 0.75))
        if (left - margin <= point.x <= left + width + margin and
                top - margin <= point.y <= top + height + margin):
            return True
    return False


class SelectionMiss(Enum):
    # Only these non-sensitive misses are eligible for a delayed recheck.
    NO_PATTERN = auto()
    EMPTY = auto()
    NO_BOUNDS = auto()


def _selected_text(pattern, user, hwnd, point):
    ranges = pattern.GetSelection()
    if not ranges or ranges.Length == 0:
        return SelectionMiss.EMPTY
    if ranges.Length != 1:
        return None
    selected = ranges.GetElement(0)
    if not selected or selected.CompareEndpoints(0, selected, 1) >= 0:
        return SelectionMiss.EMPTY  # A caret is not selected text.
    if not _near_selection(selected.GetBoundingRectangles(), point):
        return SelectionMiss.NO_BOUNDS
    if not _on_target(user, hwnd, point):
        return None
    text = selected.GetText(_MAX_TEXT + 1)
    # Providers may count UTF-16 code units, not Python code points. Reject
    # the extra sentinel unit rather than returning a truncated selection.
    if (not text or len(text) > _MAX_TEXT or not text.strip() or
            len(text.encode('utf-16-le')) > 2 * _MAX_TEXT):
        return None
    return text if _on_target(user, hwnd, point) else None


def _read(api, uia, user, hwnd, point):
    if not _on_target(user, hwnd, point):
        return None
    hit = api.ElementFromPoint(point)
    hit_path = _window_path(api, user, hwnd, hit)
    if not hit_path or not _on_target(user, hwnd, point):
        return None

    # A document may keep an old selection while a nested password field has
    # focus. Validate focus before asking even the hit element for a pattern.
    paths = [hit_path]
    focus = api.GetFocusedElement()
    if focus and focus.CurrentIsPassword:
        return None
    if focus and not api.CompareElements(hit, focus):
        focus_path = _window_path(api, user, hwnd, focus)
        if not focus_path:
            return None
        paths.append(focus_path)
    for path in paths:
        miss = SelectionMiss.NO_PATTERN
        for depth, candidate in enumerate(path):
            control = candidate.CurrentControlType
            if depth and control not in (uia.UIA_DocumentControlTypeId, uia.UIA_EditControlTypeId):
                continue
            unknown = candidate.GetCurrentPattern(uia.UIA_TextPatternId)
            if not unknown:
                continue
            if not _on_target(user, hwnd, point):
                return None
            pattern = unknown.QueryInterface(uia.IUIAutomationTextPattern)
            result = (_selected_text(pattern, user, hwnd, point) if pattern.SupportedTextSelection
                      else SelectionMiss.EMPTY)
            # A Chromium text leaf can expose only a caret while its containing
            # document owns the cross-node selection. Never jump from one editor
            # to another or relax bounds/ownership/password checks.
            if (not isinstance(result, SelectionMiss) or control in
                    (uia.UIA_DocumentControlTypeId, uia.UIA_EditControlTypeId)):
                return result
            miss = result
        if miss is not SelectionMiss.NO_PATTERN:
            return miss
    return SelectionMiss.NO_PATTERN


def probe_selection(hwnd: int, x: int, y: int) -> str | SelectionMiss | None:
    """Return a selection, a retryable miss, or None for a rejected target."""
    if sys.platform != 'win32' or not hwnd:
        return None
    try:
        user = _user32()
        point = wintypes.POINT(x, y)
        if (point.x, point.y) != (x, y) or not _on_target(user, hwnd, point):
            return None
        with uia_session():
            if _local.client:
                return _read(*_local.client, user, hwnd, point)
    except Exception:
        # Providers may time out or disappear during any COM call.
        return None
    return None


def read_selection(hwnd: int, x: int, y: int) -> str | None:
    """Read only the selection near a physical release point in the foreground HWND."""
    result = probe_selection(hwnd, x, y)
    return result if isinstance(result, str) else None

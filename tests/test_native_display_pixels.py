"""On a native mixed-DPI Windows desktop, compare composed LabelImg2 pixels."""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QPoint, QRect
from PyQt5.QtGui import QImage
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

import labelImg
from libs.main_window_display import configure_application_display
from test_main_window_screen import _WindowFixture


class _BitmapInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('width', W.LONG), ('height', W.LONG),
                ('planes', W.WORD), ('bitcount', W.WORD), ('compression', W.DWORD),
                ('size_image', W.DWORD), ('xppm', W.LONG), ('yppm', W.LONG),
                ('used', W.DWORD), ('important', W.DWORD), ('colors', W.DWORD)]


class _ComposedClient:
    def __init__(self):
        user32, gdi32, dwmapi = (C.WinDLL(name, use_last_error=True)
                                 for name in ('user32', 'gdi32', 'dwmapi'))

        def bind(dll, name, result, *args):
            function = getattr(dll, name)
            function.argtypes, function.restype = args, result
            return function

        self.dpi = bind(user32, 'GetDpiForWindow', W.UINT, W.HWND)
        self._client = bind(user32, 'GetClientRect', W.BOOL, W.HWND, C.POINTER(W.RECT))
        self._print = bind(user32, 'PrintWindow', W.BOOL, W.HWND, W.HDC, W.UINT)
        self._new_dc = bind(gdi32, 'CreateCompatibleDC', W.HDC, W.HDC)
        self._delete_dc = bind(gdi32, 'DeleteDC', W.BOOL, W.HDC)
        self._delete_object = bind(gdi32, 'DeleteObject', W.BOOL, W.HANDLE)
        self._select = bind(gdi32, 'SelectObject', W.HANDLE, W.HDC, W.HANDLE)
        self._dib = bind(gdi32, 'CreateDIBSection', W.HANDLE, W.HDC,
                         C.POINTER(_BitmapInfo), W.UINT, C.POINTER(C.c_void_p),
                         W.HANDLE, W.DWORD)
        self._gdi_flush = bind(gdi32, 'GdiFlush', W.BOOL)
        self._dwm_flush = bind(dwmapi, 'DwmFlush', W.LONG)

    def capture(self, hwnd):
        self._dwm_flush()
        dimensions = W.RECT()
        if not self._client(hwnd, C.byref(dimensions)):
            raise OSError('GetClientRect failed for the test window')
        width, height = dimensions.right, dimensions.bottom
        bitmap_info = _BitmapInfo(40, width, -height, 1, 32)
        bits = C.c_void_p()
        dc = self._new_dc(None)
        bitmap = self._dib(dc, C.byref(bitmap_info), 0, C.byref(bits), None, 0)
        if not bitmap:
            self._delete_dc(dc)
            raise OSError('CreateDIBSection failed for the test window')
        previous = self._select(dc, bitmap)
        try:
            # PW_CLIENTONLY | PW_RENDERFULLCONTENT captures the actual native
            # client surface instead of re-rendering the widget tree with grab().
            if not self._print(hwnd, dc, 0x3):
                raise OSError('PrintWindow failed for the test window')
            self._gdi_flush()
            raw = C.string_at(bits, width * height * 4)
            return QImage(raw, width, height, width * 4, QImage.Format_RGB32).copy()
        finally:
            self._select(dc, previous)
            self._delete_object(bitmap)
            self._delete_dc(dc)


def _fraction_different(actual, clean):
    """Compare RGB only; ignore tiny antialiasing/rasterisation differences."""
    if actual.size() != clean.size():
        raise AssertionError((actual.size(), clean.size()))
    length = actual.byteCount()
    a, b = actual.constBits().asstring(length), clean.constBits().asstring(length)
    return sum(any(abs(a[pixel + i] - b[pixel + i]) >= 32 for i in range(3))
               for pixel in range(0, length, 4)) / (length / 4)


@unittest.skipUnless(sys.platform == 'win32' and os.environ['QT_QPA_PLATFORM'] == 'windows',
                     'requires a native mixed-DPI Windows desktop')
class NativeDisplayPixelTests(_WindowFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if QApplication.instance() is None:
            configure_application_display()
        super().setUpClass()

    def _wait_for_screen(self, window, target):
        for _ in range(30):
            if int(self._capture.dpi(int(window.winId()))) == round(96 * target.devicePixelRatio()):
                self.assertIs(window.windowHandle().screen(), target)
                return
            QTest.qWait(50)
        self.fail(f'Window did not move to {target.name()}')

    def _move_and_maximize(self, window, target):
        window.showNormal()
        window.move(target.availableGeometry().center() - window.rect().center())
        self._wait_for_screen(window, target)
        window.showMaximized()
        QTest.qWait(450)
        self.assertTrue(window.isMaximized())

    def _snapshot(self, window, name):
        handle = int(window.winId())
        image = self._capture.capture(handle)
        scale = self._capture.dpi(handle) / 96
        output = os.environ.get('LABELIMG2_NATIVE_TEST_OUTPUT')
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            image.save(str(Path(output) / (name + '.png')))
        result = {}
        for label, widget, max_height in (
                ('toolbar', window.tools, None),
                ('drawing toolbar', window.editTools, None),
                ('label actions', window.editButton.parentWidget(), None),
                ('file navigation', window.filedock, 52)):
            top_left = widget.mapTo(window, QPoint())
            x, y = top_left.x(), top_left.y()
            width, height = widget.width(), min(widget.height(), max_height or widget.height())
            area = QRect(round(x * scale), round(y * scale),
                         round(width * scale), round(height * scale))
            self.assertTrue(image.rect().contains(area), (label, area))
            result[label] = image.copy(area)
        return result

    def _expect_same_pixels(self, actual, clean, title):
        for label in clean:
            with self.subTest(frame=title, area=label):
                percentage = 100 * _fraction_different(actual[label], clean[label])
                if os.environ.get('LABELIMG2_NATIVE_TEST_OUTPUT'):
                    print(f'{title}: {label} {percentage:.3f}% changed', flush=True)
                self.assertLess(percentage, 0.65, f'{label}: {percentage:.2f}% changed')

    def test_chrome_matches_fresh_window_after_cross_screen_and_maximize(self):
        primary = self.app.primaryScreen()
        second = next((screen for screen in self.app.screens()
                       if screen.devicePixelRatio() != primary.devicePixelRatio()), None)
        if second is None:
            self.skipTest('requires two monitors with different DPI scales')
        self._capture = _ComposedClient()

        def start_on_target(window, *_):
            window.resize(1040, 650)
            window.move(second.availableGeometry().topLeft() + QPoint(80, 80))

        # Reference starts directly on the target screen, never inheriting
        # cached chrome drawn at the other scale.
        with patch.object(labelImg, 'place_on_primary', start_on_target):
            reference, _ = self.create_window()
        self._move_and_maximize(reference, second)
        fresh_high = self._snapshot(reference, 'fresh-secondary')
        reference.close()

        moved, _ = self.create_window()
        self._move_and_maximize(moved, primary)
        fresh_primary = self._snapshot(moved, 'fresh-primary')
        for screen, expected, label in ((second, fresh_high, 'onto-secondary'),
                                        (primary, fresh_primary, 'back-to-primary'),
                                        (second, fresh_high, 'onto-secondary-again')):
            self._move_and_maximize(moved, screen)
            self._expect_same_pixels(self._snapshot(moved, label), expected, label)

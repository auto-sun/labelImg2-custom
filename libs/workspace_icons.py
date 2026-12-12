"""Monochrome line icons for the workspace (viewBox 24 × 24)."""
from functools import lru_cache

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QIcon, QPainter, QPixmap
from PyQt5.QtSvg import QSvgRenderer

from .workspace_theme import colors

_PATHS = {
    'image': 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2z M3 16l5-5 4 4 3-3 6 6 M16 8a1 1 0 1 0 .01 0',
    'folder': 'M3 7q0-2 2-2h5l2 2h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2z M3 10h18',
    'tags': 'M2 5h8l9 9-7 7-10-10z M14 4l8 8 M6 9h.1',
    'auto': 'M9 4H5a1 1 0 0 0-1 1v4 M4 15v4a1 1 0 0 0 1 1h4 M15 20h4a1 1 0 0 0 1-1v-4 M12 7l1.5 3.5L17 12l-3.5 1.5L12 17l-1.5-3.5L7 12l3.5-1.5z M19 2v6 M16 5h6',
    'batch': 'M12 3L2 8l10 5 10-5-10-5z M2 12l10 5 10-5 M2 16l10 5 10-5',
    'verify': 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M8 12l3 3 5-6',
    'save': 'M4 4h13l3 3v13H4z M8 4v6h8V4 M8 20v-6h8v6',
    'empty': 'M3 4h9l9 9-8 8-10-10z M7 8h.1 M10 14h6',
    'rect': 'M5 5h14v14H5z M2 5h6 M5 2v6',
    'box': 'M3 5h18v14H3z M2 4h3v3H2z M19 17h3v3h-3z',
    'rotate': 'M2 9l16-6 4 12-16 6z M1 8l3-1 1 3-3 1z M19 13l3-1 1 3-3 1z',
    'copy': 'M9 9h11v12H9z M5 16H3V3h11v2',
    'delete': 'M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7 M14 10v7',
    'plus': 'M12 5v14 M5 12h14',
    'close': 'M6 6l12 12 M18 6L6 18',
    'zoomIn': 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6 M7 10h6 M10 7v6',
    'zoomOut': 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6 M7 10h6',
    'actual': 'M3 8l3-2v12 M16 8l3-2v12 M12 9v.5 M12 15v.5',
    'fit': 'M3 9V4h5 M16 4h5v5 M21 15v5h-5 M8 20H3v-5 M8 9h8v6H8z',
    'width': 'M3 5v14 M21 5v14 M6 12h12 M9 9l-3 3 3 3 M15 9l3 3-3 3',
    'prev': 'M15 5l-7 7 7 7',
    'next': 'M9 5l7 7-7 7',
    'play': 'M7 4l12 8-12 8z',
    'refresh': 'M20 10a8 8 0 1 0 0 5 M20 4v6h-6',
    'keyboard': 'M2 5h20v14H2z M6 9h.1 M10 9h.1 M14 9h.1 M18 9h.1 M6 12h.1 M10 12h.1 M14 12h.1 M18 12h.1 M8 15h8'
}


def bind_icon(target, name):
    target.setProperty('workspaceIcon', name)
    target.setIcon(_icon(name, colors['TEXT'], colors['ACCENT']))


@lru_cache(maxsize=64)
def _icon(name, text, accent):
    result = QIcon()
    for mode, state, color, opacity in (
            (QIcon.Normal, QIcon.Off, text, 1),
            (QIcon.Disabled, QIcon.Off, text, .42),
            (QIcon.Normal, QIcon.On, accent, 1)):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
               f'<path fill="none" stroke="{color}" stroke-width="1.8" '
               f'stroke-linejoin="round" stroke-linecap="round" d="{_PATHS[name]}"/></svg>')
        renderer = QSvgRenderer(svg.encode())
        for side in (16, 24, 32, 48):
            image = QPixmap(side, side)
            image.fill(Qt.transparent)
            p = QPainter(image)
            p.setOpacity(opacity)
            renderer.render(p)
            p.end()
            result.addPixmap(image, mode, state)
    return result

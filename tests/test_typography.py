"""
Testo alla dimensione del carattere di sistema (gui/typography.py): niente
dimensioni in pixel, che mescolavano 12, 13, 14 px e il carattere del
desktop nella stessa pagina.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from klamav_py.gui import typography  # noqa: E402

GUI = Path(__file__).resolve().parent.parent / "klamav_py" / "gui"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_nessuna_dimensione_fissa_in_pixel():
    for path in GUI.glob("*.py"):
        src = path.read_text(encoding="utf-8")
        assert not re.search(r"font-size:\s*\d+(\.\d+)?px", src), path.name


@pytest.mark.parametrize("pt", [9, 10, 12])
def test_titoli_proporzionali_al_carattere_di_sistema(app, pt):
    old = app.font()
    try:
        app.setFont(QFont("Sans Serif", pt))
        assert typography.title_style() == f"font-size: {round(pt * 1.7, 1)}pt; font-weight: bold;"
        assert typography.section_style() == f"font-size: {round(pt * 1.25, 1)}pt; font-weight: bold;"
    finally:
        app.setFont(old)

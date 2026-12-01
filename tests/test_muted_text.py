"""
Testo secondario leggibile (dopo la 0.2.0): le descrizioni delle pagine
usavano color: palette(mid), il colore dei bordi, e su Breeze risultavano
grigio su grigio (contrasto 1.7:1 col tema chiaro, 1.5:1 con lo scuro).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from klamav_py.gui.muted import (  # noqa: E402
    MUTED_PROPERTY, contrast_ratio, muted_color, muted_rule, set_muted,
)

GUI = Path(__file__).resolve().parent.parent / "klamav_py" / "gui"

# Window, WindowText, Mid dei temi più comuni.
THEMES = {
    "breeze-chiaro": ("#eff0f1", "#232629", "#b8babc"),
    "breeze-scuro": ("#202326", "#fcfcfc", "#3b4045"),
    "adwaita-chiaro": ("#f6f5f4", "#2e3436", "#c0bfbc"),
    "adwaita-scuro": ("#353535", "#eeeeec", "#4a4a4a"),
    "fusion": ("#efefef", "#000000", "#b8b8b8"),
}


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _palette(window, text, mid):
    p = QPalette()
    p.setColor(QPalette.Window, QColor(window))
    p.setColor(QPalette.WindowText, QColor(text))
    p.setColor(QPalette.Mid, QColor(mid))
    return p


@pytest.mark.parametrize("theme", sorted(THEMES))
def test_contrasto_leggibile(app, theme):
    window, text, mid = THEMES[theme]
    p = _palette(window, text, mid)
    assert contrast_ratio(muted_color(p), QColor(window)) >= 4.5
    # Resta più tenue del testo normale.
    assert contrast_ratio(muted_color(p), QColor(window)) < contrast_ratio(QColor(text), QColor(window))


def test_il_mid_di_breeze_era_illeggibile():
    window, _text, mid = THEMES["breeze-chiaro"]
    assert contrast_ratio(QColor(mid), QColor(window)) < 2


def test_nessun_testo_con_il_colore_dei_bordi():
    for path in GUI.glob("*.py"):
        if path.name == "muted.py":
            continue
        src = path.read_text(encoding="utf-8")
        assert not re.search(r"(?<![-\w])color:\s*palette\((mid|midlight|dark|light|shadow)\)", src), path.name


def test_etichetta_segnata_prende_il_colore(app):
    p = _palette(*THEMES["breeze-chiaro"])
    from PySide6.QtWidgets import QWidget, QVBoxLayout
    host = QWidget()
    host.setStyleSheet(muted_rule(p))
    label = QLabel("descrizione")
    QVBoxLayout(host).addWidget(label)
    set_muted(label)
    label.ensurePolished()
    assert label.property(MUTED_PROPERTY) is True
    assert label.palette().color(QPalette.WindowText).name() == muted_color(p).name()
    set_muted(label, False)
    assert label.palette().color(QPalette.WindowText).name() != muted_color(p).name()


def test_descrizioni_delle_pagine_segnate(app, tmp_path, monkeypatch):
    import klamav_py.gui.main_window as mw
    from klamav_py.clamd_client import ClamdEndpoint
    from klamav_py.acknowledged import AckRegistry
    from klamav_py.pending_reports import PendingStore
    from klamav_py.gui.info_page import InfoPage

    monkeypatch.setenv("HOME", str(tmp_path))
    pages = [
        mw.UpdatePage(lambda: ClamdEndpoint()),
        mw.ReportsPage(AckRegistry(tmp_path / "a.json"), pending_store=PendingStore(tmp_path / "p.json")),
        InfoPage(),
    ]
    for page in pages:
        muted = [lab for lab in page.findChildren(QLabel) if lab.property(MUTED_PROPERTY)]
        assert muted, type(page).__name__


def test_la_finestra_segue_il_cambio_di_tema(app):
    import klamav_py.gui.main_window as mw

    class Fake:
        _sheet = ""

        def styleSheet(self):  # noqa: N802
            return self._sheet

        def setStyleSheet(self, sheet):  # noqa: N802
            self._sheet = sheet

    old = app.palette()
    try:
        fake = Fake()
        for theme in ("breeze-chiaro", "breeze-scuro"):
            app.setPalette(_palette(*THEMES[theme]))
            mw.MainWindow._apply_stylesheet(fake)
            assert muted_color(app.palette()).name() in fake.styleSheet()
            assert fake.styleSheet().startswith(mw.KDE_STYLESHEET)
    finally:
        app.setPalette(old)

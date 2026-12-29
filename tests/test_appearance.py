"""
Impostazioni → Aspetto: tema Sistema, Chiaro o Scuro (gui/appearance.py).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QGroupBox, QMessageBox  # noqa: E402

import klamav_py.gui.main_window as mw  # noqa: E402
from klamav_py.gui import appearance  # noqa: E402
from klamav_py.gui.muted import contrast_ratio, muted_color  # noqa: E402
from klamav_py.quarantine_location import decide  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MOUNTS_EXT4 = "22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def restore_palette(app):
    yield
    app.setPalette(QPalette())


@pytest.fixture
def env(app, tmp_path, monkeypatch, restore_palette):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for fmt in (QSettings.NativeFormat, QSettings.IniFormat):
        QSettings.setPath(fmt, QSettings.UserScope, str(tmp_path / "config"))
    monkeypatch.setattr(mw, "DEFAULT_QUARANTINE_DIR", home / ".local/share/klamav-py/quarantine")
    monkeypatch.setattr(
        mw, "decide_quarantine_dir",
        lambda raw, **kw: decide(raw, unit_hidden=(), mountinfo=MOUNTS_EXT4, volatile_roots=(), **kw),
    )
    for name in ("information", "warning"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    return home


@pytest.mark.parametrize("value, mode", [
    ("system", "system"), ("light", "light"), ("dark", "dark"),
    (None, "system"), ("", "system"), ("Scuro", "system"), (1, "system"),
])
def test_valore_salvato(value, mode):
    assert appearance.normalize(value) == mode


@pytest.mark.parametrize("mode", [appearance.LIGHT, appearance.DARK])
def test_palette_leggibili(app, mode):
    p = appearance.palette_for(mode)
    for fg, bg in ((QPalette.WindowText, QPalette.Window), (QPalette.Text, QPalette.Base),
                   (QPalette.ButtonText, QPalette.Button),
                   (QPalette.HighlightedText, QPalette.Highlight)):
        assert contrast_ratio(p.color(fg), p.color(bg)) >= (3 if fg == QPalette.HighlightedText else 7)
    assert contrast_ratio(muted_color(p), p.color(QPalette.Window)) >= 4.5
    # Testo disabilitato distinguibile, ma più tenue di quello attivo.
    disabled = p.color(QPalette.Disabled, QPalette.WindowText)
    assert 2 <= contrast_ratio(disabled, p.color(QPalette.Window)) < contrast_ratio(
        p.color(QPalette.WindowText), p.color(QPalette.Window))


def test_scuro_e_ritorno_al_sistema(app, restore_palette):
    system_window = app.palette().color(QPalette.Window).name()
    assert appearance.apply_appearance("dark", app) == "dark"
    assert app.palette().color(QPalette.Window).name() == "#202326"
    assert appearance.apply_appearance("light", app) == "light"
    assert app.palette().color(QPalette.Window).name() == "#eff0f1"
    assert appearance.apply_appearance("valore strano", app) == "system"
    assert app.palette().color(QPalette.Window).name() == system_window


def test_gruppo_aspetto_nelle_impostazioni(env):
    page = mw.SettingsPage()
    groups = [g.title() for g in page.findChildren(QGroupBox)]
    assert groups[0] == "Aspetto"
    assert [r.text() for r in page.appearance_radios.values()] == ["Sistema", "Chiaro", "Scuro"]
    assert page.appearance_mode() == "system"


def test_salvataggio_e_ripristino(env, monkeypatch):
    monkeypatch.setattr(mw, "run_off_gui_thread", lambda fn, cb: cb(fn()))
    page = mw.SettingsPage()
    page.appearance_radios["dark"].setChecked(True)
    page._save_settings()
    assert QSettings(mw.APP_NAME, mw.APP_NAME).value("appearance") == "dark"
    assert mw.SettingsPage().appearance_mode() == "dark"
    page._reset_defaults()
    assert page.appearance_mode() == "system"


def test_valore_non_valido_mostra_sistema(env):
    s = QSettings(mw.APP_NAME, mw.APP_NAME)
    s.setValue("appearance", "viola")
    s.sync()
    assert mw.SettingsPage().appearance_mode() == "system"


def test_applicato_all_avvio_e_al_salvataggio():
    app_src = (ROOT / "klamav_py/gui/app.py").read_text(encoding="utf-8")
    assert app_src.index("appearance.apply_appearance(") < app_src.index("window = MainWindow(")
    mw_src = (ROOT / "klamav_py/gui/main_window.py").read_text(encoding="utf-8")
    body = mw_src[mw_src.index("    def _on_settings_saved(self)"):]
    body = body[:body.index("\n    def ", 10)]
    assert "appearance.apply_appearance(" in body

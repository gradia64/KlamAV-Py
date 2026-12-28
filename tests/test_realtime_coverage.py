"""L'indicatore Real-Time deve riflettere le registrazioni effettive."""
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")
from klamav_py.gui.main_window import MainWindow


def test_radici_per_componenti_e_supporti_rimovibili(monkeypatch):
    monkeypatch.setattr("os.walk", lambda *a, **k: iter(()))
    allowed = ["/run/media/utente/USB", "/progetti", "/devdata", "/system", "/runner"]
    paths, truncated = MainWindow._expand_recursive(
        ["/proc", "/sys/kernel", "/run", "/dev/shm", "/run/mediator"] + allowed)
    assert paths == allowed
    assert not truncated


@pytest.mark.parametrize("watched, expected", [
    ([], "Real-Time non attivo"),
    (["/A"], "Real-Time parziale"),
    (["/A", "/B"], "Real-Time attivo"),
])
def test_stato_dai_watch_effettivi(watched, expected):
    window = Mock()
    window._realtime_roots = ["/A", "/B"]
    window._realtime_configured_paths = ["/A", "/B"]
    window._realtime_watch_truncated = False
    window._realtime_watch_failures = []
    window._realtime_dropped = 0
    window.fs_watcher.directories.return_value = watched
    MainWindow._update_realtime_status_label(window)
    label = window.settings_page.rt_status_label.setText.call_args.args[0]
    assert expected in label
    if "/B" not in watched:
        assert "/B" in label


def test_radice_esclusa_segnalata():
    window = Mock()
    window._realtime_roots = ["/proc"]
    window._realtime_configured_paths = []
    window._realtime_watch_truncated = False
    window._realtime_watch_failures = []
    window._realtime_dropped = 0
    window.fs_watcher.directories.return_value = []
    MainWindow._update_realtime_status_label(window)
    label = window.settings_page.rt_status_label.setText.call_args.args[0]
    assert "Real-Time non attivo" in label and "/proc" in label

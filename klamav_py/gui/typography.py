"""Dimensioni del testo: tutte dal carattere di sistema.

Fino alla 0.2.0 le pagine fissavano le dimensioni in pixel (descrizioni a
14 px, note a 12 px, avvisi a 13 px, titoli a 22 px) mentre tabelle,
pulsanti e caselle usavano il carattere del desktop (con Plasma, Noto Sans
10 pt): nella stessa pagina c'erano quattro dimensioni diverse, e nessuna
seguiva la dimensione scelta dall'utente nelle impostazioni dei caratteri.

Ora il testo usa il carattere di sistema così com'è; solo i titoli sono più
grandi, in proporzione a quello. Il testo secondario si distingue per il
colore (gui/muted.py), non per la dimensione.
"""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

TITLE_SCALE = 1.7      # titolo della pagina
SECTION_SCALE = 1.25   # titolo di una sezione dentro la pagina
_FALLBACK_PT = 10.0


def _base_pt() -> float:
    app = QApplication.instance()
    pt = app.font().pointSizeF() if app is not None else -1
    return pt if pt > 0 else _FALLBACK_PT


def heading_style(scale: float) -> str:
    return f"font-size: {round(_base_pt() * scale, 1)}pt; font-weight: bold;"


def title_style() -> str:
    return heading_style(TITLE_SCALE)


def section_style() -> str:
    return heading_style(SECTION_SCALE)

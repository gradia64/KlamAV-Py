"""Testo secondario (descrizioni, contatori, stati) leggibile su ogni tema.

Fino alla 0.2.0 il testo secondario usava color: palette(mid). Mid è il
colore dei bordi e dei riempimenti, non del testo: su Breeze chiaro è un
grigio a un passo dallo sfondo della finestra, e le descrizioni delle
pagine risultavano grigio su grigio, illeggibili.

Qui il colore si ricava dal testo e dallo sfondo del tema: una miscela
che pende verso il testo, quindi più tenue del testo normale ma con un
contrasto sufficiente sia sui temi chiari sia su quelli scuri.

Le etichette si segnano con la proprietà dinamica «muted»; la regola che
le colora sta nel foglio di stile della finestra principale
(muted_rule), che MainWindow ricalcola quando cambia la palette, così il
passaggio fra tema chiaro e scuro non lascia colori dell'altro tema.
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QWidget

MUTED_PROPERTY = "muted"
# Quota del colore del testo nella miscela: 0.7 tiene il contrasto sopra
# 4.5:1 (WCAG AA) con Breeze chiaro e scuro, Fusion e Adwaita.
TEXT_WEIGHT = 0.7


def muted_color(palette: QPalette, weight: float = TEXT_WEIGHT) -> QColor:
    text = palette.color(QPalette.WindowText)
    window = palette.color(QPalette.Window)
    return QColor(
        round(text.red() * weight + window.red() * (1 - weight)),
        round(text.green() * weight + window.green() * (1 - weight)),
        round(text.blue() * weight + window.blue() * (1 - weight)),
    )


def muted_rule(palette: QPalette) -> str:
    """Regola del foglio di stile per le etichette segnate da set_muted."""
    return f'\n    QLabel[{MUTED_PROPERTY}="true"] {{ color: {muted_color(palette).name()}; }}\n'


def set_muted(widget: QWidget, muted: bool = True) -> None:
    """Segna (o toglie dal) testo secondario. Un colore nel foglio di
    stile proprio del widget (il rosso degli avvisi) vince comunque, ma
    chi lo imposta toglie il segno per chiarezza."""
    if widget.property(MUTED_PROPERTY) == muted:
        return
    widget.setProperty(MUTED_PROPERTY, muted)
    # Le proprietà dinamiche non ripassano lo stile da sole.
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


def contrast_ratio(a: QColor, b: QColor) -> float:
    """Rapporto di contrasto WCAG fra due colori (1..21)."""
    def luminance(c: QColor) -> float:
        def channel(v: int) -> float:
            s = v / 255
            return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
        return 0.2126 * channel(c.red()) + 0.7152 * channel(c.green()) + 0.0722 * channel(c.blue())
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)

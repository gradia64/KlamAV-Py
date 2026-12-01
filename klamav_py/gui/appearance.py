"""Aspetto della GUI: tema del sistema, chiaro o scuro.

«Sistema» lascia a Qt la palette della piattaforma (il tema del desktop) e
la segue quando cambia. «Chiaro» e «Scuro» impostano una palette completa,
con i colori di Breeze, sopra lo stile in uso: funziona allo stesso modo con
Breeze, Fusion e gli altri stili che disegnano con la palette, e non dipende
da QStyleHints.setColorScheme (Qt ≥ 6.8, ignorato da diversi temi della
piattaforma, Plasma compreso).

Le icone restano quelle del tema di icone del desktop: con Plasma il motore
delle icone le ricolora secondo la palette, altrove un'icona scura può
risaltare meno su «Scuro».
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

SETTINGS_KEY = "appearance"
SYSTEM, LIGHT, DARK = "system", "light", "dark"
MODES = (SYSTEM, LIGHT, DARK)
LABELS = {SYSTEM: "Sistema", LIGHT: "Chiaro", DARK: "Scuro"}

# Ruolo → (attivo, disabilitato). Colori dei temi Breeze e Breeze Dark,
# tranne Highlight: il #3daee9 di Breeze con il testo bianco ha contrasto
# 2.4:1 (voce selezionata del menu laterale), #2471a8 arriva a 5.1:1.
_LIGHT = {
    QPalette.Window: ("#eff0f1", "#e3e5e7"),
    QPalette.WindowText: ("#232629", "#a0a4a8"),
    QPalette.Base: ("#ffffff", "#f3f3f3"),
    QPalette.AlternateBase: ("#f7f7f7", "#efefef"),
    QPalette.Text: ("#232629", "#a0a4a8"),
    QPalette.Button: ("#fcfcfc", "#e3e5e7"),
    QPalette.ButtonText: ("#232629", "#a0a4a8"),
    QPalette.BrightText: ("#ffffff", "#ffffff"),
    QPalette.Light: ("#ffffff", "#ffffff"),
    QPalette.Midlight: ("#f5f6f7", "#f0f0f0"),
    QPalette.Mid: ("#b8babc", "#c8cacc"),
    QPalette.Dark: ("#888e93", "#a0a4a8"),
    QPalette.Shadow: ("#474a4c", "#6e7175"),
    QPalette.Highlight: ("#2471a8", "#c8cacc"),
    QPalette.HighlightedText: ("#ffffff", "#ffffff"),
    QPalette.Link: ("#2980b9", "#a0a4a8"),
    QPalette.LinkVisited: ("#9b59b6", "#a0a4a8"),
    QPalette.ToolTipBase: ("#f7f7f7", "#f7f7f7"),
    QPalette.ToolTipText: ("#232629", "#232629"),
    QPalette.PlaceholderText: ("#707579", "#a0a4a8"),
}
_DARK = {
    QPalette.Window: ("#202326", "#1c1e21"),
    QPalette.WindowText: ("#fcfcfc", "#7f8387"),
    QPalette.Base: ("#141618", "#17191b"),
    QPalette.AlternateBase: ("#1d1f22", "#1b1d1f"),
    QPalette.Text: ("#fcfcfc", "#7f8387"),
    QPalette.Button: ("#292c30", "#25282b"),
    QPalette.ButtonText: ("#fcfcfc", "#7f8387"),
    QPalette.BrightText: ("#ffffff", "#ffffff"),
    QPalette.Light: ("#40454a", "#363a3e"),
    QPalette.Midlight: ("#33373b", "#2e3135"),
    QPalette.Mid: ("#4d5257", "#3b4045"),
    QPalette.Dark: ("#15171a", "#17191b"),
    QPalette.Shadow: ("#0b0c0d", "#0b0c0d"),
    QPalette.Highlight: ("#2471a8", "#3b4045"),
    QPalette.HighlightedText: ("#fcfcfc", "#7f8387"),
    QPalette.Link: ("#1d99f3", "#7f8387"),
    QPalette.LinkVisited: ("#9b59b6", "#7f8387"),
    QPalette.ToolTipBase: ("#292c30", "#292c30"),
    QPalette.ToolTipText: ("#fcfcfc", "#fcfcfc"),
    QPalette.PlaceholderText: ("#a1a9b1", "#7f8387"),
}


def normalize(value: object) -> str:
    """Valore salvato → modalità; un valore sconosciuto vale «Sistema»."""
    return value if value in MODES else SYSTEM


def palette_for(mode: str) -> QPalette:
    """Palette completa di «Chiaro» o «Scuro»; una vuota per «Sistema»,
    cioè nessun ruolo impostato: Qt usa quella della piattaforma."""
    colors = {LIGHT: _LIGHT, DARK: _DARK}.get(mode)
    palette = QPalette()
    if colors is None:
        return palette
    for role, (active, disabled) in colors.items():
        for group in (QPalette.Active, QPalette.Inactive):
            palette.setColor(group, role, QColor(active))
        palette.setColor(QPalette.Disabled, role, QColor(disabled))
    return palette


def apply_appearance(mode: object, app: QApplication | None = None) -> str:
    """Applica la modalità all'applicazione e la restituisce normalizzata.

    Per «Sistema» si imposta una palette vuota: in Qt 6 i ruoli non
    impostati si risolvono su quelli della piattaforma, anche dopo un
    cambio di tema del desktop.
    """
    mode = normalize(mode)
    app = app or QApplication.instance()
    if app is not None:
        app.setPalette(palette_for(mode))
    return mode

"""GTK4 + Libadwaita graphical companion application for Canonical Myna."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio  # noqa: E402


def make_action_row(
    title: str,
    subtitle: str = "",
    *,
    activatable: bool = False,
) -> Adw.ActionRow:
    """Create an Adw.ActionRow with markup disabled before assigning text."""
    row = Adw.ActionRow(use_markup=False, activatable=activatable)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def make_combo_row(
    title: str,
    subtitle: str = "",
    *,
    model: Gio.ListModel,
) -> Adw.ComboRow:
    """Create an Adw.ComboRow with markup disabled before assigning text."""
    row = Adw.ComboRow(use_markup=False, model=model)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row

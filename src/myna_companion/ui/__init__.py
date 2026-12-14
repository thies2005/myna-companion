"""GTK4 + Libadwaita graphical companion application for Canonical Myna."""

from __future__ import annotations

from collections.abc import Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GObject, Gtk  # noqa: E402


class ChoiceItem(GObject.Object):
    """One combo row option: a short title plus the description listed under it in the popover."""

    title = GObject.Property(type=str, default="")
    subtitle = GObject.Property(type=str, default="")


def make_choice_combo_row(
    title: str,
    subtitle: str = "",
    *,
    choices: Sequence[ChoiceItem],
) -> Adw.ComboRow:
    """Create an Adw.ComboRow whose popover lists every option with its full description.

    The popover is only as wide as the row, so a plain string list elides long values such
    as model IDs down to a prefix they all share. Short titles with wrapped subtitles keep
    each option readable and tellable apart.
    """
    store = Gio.ListStore.new(ChoiceItem)
    for choice in choices:
        store.append(choice)

    def setup_option(_factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        check_icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check_icon.set_valign(Gtk.Align.CENTER)
        Gtk.PropertyExpression.new(Gtk.ListItem, None, "selected").bind(
            check_icon, "visible", list_item
        )

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)
        heading = Gtk.Label(xalign=0)
        description = Gtk.Label(xalign=0, wrap=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        description.add_css_class("dim-label")

        text_box.append(heading)
        text_box.append(description)
        row_box.append(check_icon)
        row_box.append(text_box)
        list_item.set_child(row_box)

    def bind_option(_factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        item = list_item.get_item()
        text_box = list_item.get_child().get_last_child()
        text_box.get_first_child().set_label(item.title)
        text_box.get_last_child().set_label(item.subtitle)

    list_factory = Gtk.SignalListItemFactory()
    list_factory.connect("setup", setup_option)
    list_factory.connect("bind", bind_option)

    row = Adw.ComboRow(use_markup=False, model=store)
    row.set_expression(Gtk.PropertyExpression.new(ChoiceItem, None, "title"))
    row.set_list_factory(list_factory)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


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

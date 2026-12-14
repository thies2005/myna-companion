"""AdwApplication entrypoint, icon registration, and CSS styling."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from myna_companion import APP_ID, APP_NAME
from myna_companion.ui.window import MainWindow

log = logging.getLogger(__name__)

_APP_CSS = """
.myna-banner {
    border-radius: 12px;
    padding: 12px 14px;
    background: linear-gradient(90deg, alpha(#E95420, 0.14), alpha(#C463B1, 0.12));
    border: 1px solid alpha(#E95420, 0.35);
}

.myna-keycap {
    padding: 3px 8px;
    border-radius: 6px;
    border: 1px solid alpha(currentColor, 0.22);
    background: alpha(currentColor, 0.06);
    font-family: monospace;
    font-size: 0.85em;
    font-weight: 700;
}

.myna-keycap-accent {
    padding: 3px 8px;
    border-radius: 6px;
    background: linear-gradient(135deg, #b8370c, #8a2876);
    color: #ffffff;
    font-family: monospace;
    font-size: 0.85em;
    font-weight: 700;
}

.myna-pill-online {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 600;
    background: #1b7a46;
    color: #ffffff;
}

.myna-pill-local {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 600;
    background: alpha(currentColor, 0.12);
}

.myna-pill-warn {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 600;
    background: #9a5b00;
    color: #ffffff;
}

.myna-tag {
    padding: 2px 7px;
    border-radius: 6px;
    font-size: 0.78em;
    font-weight: 600;
    background: alpha(currentColor, 0.10);
}

.myna-tag-accent {
    padding: 2px 7px;
    border-radius: 6px;
    font-size: 0.78em;
    font-weight: 600;
    background: alpha(#C463B1, 0.22);
}
"""


class CompanionApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        GLib.set_application_name(APP_NAME)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", self._on_quit)
        self.add_action(quit_action)

        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("win.reload-daemon", ["<Control>r"])
        self.set_accels_for_action("win.focus-search", ["<Control>f"])

        # Make sure icon theme finds our SVG even when launched directly from source tree.
        assets_dir = Path(__file__).resolve().parent.parent / "assets"
        if display := Gdk.Display.get_default():
            theme = Gtk.IconTheme.get_for_display(display)
            if assets_dir.exists():
                theme.add_search_path(str(assets_dir))
            local_icons = Path.home() / ".local" / "share" / "icons"
            if local_icons.exists():
                theme.add_search_path(str(local_icons))

            provider = Gtk.CssProvider()
            provider.load_from_string(_APP_CSS)
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    def _on_quit(self, _action: Gio.SimpleAction, _param: Any) -> None:
        self.quit()

    def do_activate(self) -> None:
        win = self.props.active_window
        if win is None:
            win = MainWindow(self)
        win.present()


def main(argv: list[str] | None = None) -> int:
    app = CompanionApplication()
    return int(app.run(argv if argv is not None else sys.argv))


if __name__ == "__main__":
    sys.exit(main())

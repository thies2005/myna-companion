"""AdwApplication entrypoint, icon registration, and CSS styling."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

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
    background: linear-gradient(135deg, #E95420, #C463B1);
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
    background: alpha(#2ec27e, 0.16);
    color: #26a269;
}

.myna-pill-local {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 600;
    background: alpha(currentColor, 0.10);
}

.myna-pill-warn {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 600;
    background: alpha(#e5a50a, 0.18);
    color: #c68600;
}

.myna-tag {
    padding: 2px 7px;
    border-radius: 6px;
    font-size: 0.78em;
    font-weight: 600;
    background: alpha(currentColor, 0.08);
}

.myna-tag-accent {
    padding: 2px 7px;
    border-radius: 6px;
    font-size: 0.78em;
    font-weight: 600;
    background: alpha(#C463B1, 0.20);
}
"""


class CompanionApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        GLib.set_application_name(APP_NAME)
        self._window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)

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

    def do_activate(self) -> None:
        if self._window is None:
            self._window = MainWindow(self)
        self._window.present()


def main(argv: list[str] | None = None) -> int:
    app = CompanionApplication()
    return int(app.run(argv if argv is not None else sys.argv))


if __name__ == "__main__":
    sys.exit(main())

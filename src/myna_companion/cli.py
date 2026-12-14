"""CLI manager (`myna-companionctl`) for installation, status, bypass, and diagnostics."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

from myna_companion import system_integration as sysint
from myna_companion.trigger import call_daemon


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="myna-companionctl",
        description="Install, inspect, and control Myna Companion.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inst = sub.add_parser(
        "install",
        help="Compile trigger, install desktop/systemd assets, hook shortcut, and start services",
    )
    p_inst.add_argument(
        "--no-shortcut-hook", action="store_true", help="Do not modify GNOME custom keybinding"
    )

    sub.add_parser(
        "uninstall", help="Restore original shortcut & Myna service and remove user units"
    )
    sub.add_parser("status", help="Query live daemon status JSON")
    sub.add_parser("diagnostics", help="Print full non-sensitive diagnostics report")
    sub.add_parser("bypass", help="Bypass companion backend proxy without uninstalling")
    sub.add_parser("enable-proxy", help="Re-enable companion backend proxy for Myna")
    sub.add_parser("restore-shortcut", help="Restore original GNOME shortcut command")
    sub.add_parser("hook-shortcut", help="Hook GNOME Myna shortcut to myna-companion-trigger")
    sub.add_parser("restart", help="Restart myna-companion and snap.myna.myna services")

    args = parser.parse_args(argv)

    if args.cmd == "install":
        res = sysint.install_all(hook_shortcut=not args.no_shortcut_hook)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "uninstall":
        sysint.uninstall_all()
        print("Myna Companion uninstalled; stock Myna restored (config & history preserved).")
        return 0

    if args.cmd == "bypass":
        sysint.bypass_proxy_dropin()
        print("Companion proxy bypassed; Myna talks directly to local provider.")
        return 0

    if args.cmd == "enable-proxy":
        sysint.enable_proxy_dropin()
        print("Companion proxy enabled.")
        return 0

    if args.cmd == "restore-shortcut":
        st = sysint.restore_gnome_shortcut()
        print(f"Restored shortcut -> {st.command if st else 'none'}")
        return 0

    if args.cmd == "hook-shortcut":
        st = sysint.hook_gnome_shortcut()
        print(f"Hooked shortcut -> {st.command if st else 'none'}")
        return 0

    if args.cmd == "restart":
        subprocess.run(
            ["systemctl", "--user", "restart", "myna-companion.service", "snap.myna.myna.service"],
            check=True,
            timeout=15,
        )
        print("Restarted myna-companion.service and snap.myna.myna.service")
        return 0

    if args.cmd == "status":
        try:
            resp = call_daemon("status", timeout_s=3.0)
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1

    if args.cmd == "diagnostics":
        try:
            st = call_daemon("status", timeout_s=2.0)
        except Exception:
            st = None
        print(sysint.collect_diagnostics(st))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

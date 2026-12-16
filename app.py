#!/usr/bin/python3
"""Gist desktop app: a native GTK window around the local recorder service.

Runs with the system Python, which has GTK and WebKit. The recorder lives in the
`meeting-mom` user service, so closing this window never stops a recording.
"""
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2  # noqa: E402

APP_DIR = Path(__file__).resolve().parent
PORT = json.loads((APP_DIR / "config.json").read_text()).get("port", 8765)
URL = f"http://127.0.0.1:{PORT}/"


def service_up():
    try:
        urllib.request.urlopen(URL + "api/state", timeout=1)
        return True
    except Exception:
        return False


def ensure_service():
    if service_up():
        return True
    subprocess.run(["systemctl", "--user", "start", "meeting-mom"], check=False)
    for _ in range(40):
        if service_up():
            return True
        time.sleep(0.25)
    return False


class App(Gtk.Application):
    def __init__(self):
        # One window only: launching again brings the existing window to the front.
        super().__init__(application_id="com.local.MeetingMOM", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.window = None

    def do_activate(self):
        if self.window:
            self.window.present()
            return
        GLib.set_application_name("Gist")
        win = Gtk.ApplicationWindow(application=self, title="Gist")
        win.set_default_size(1240, 820)
        win.set_icon_name("audio-input-microphone")

        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)  # dark title bar
        view = WebKit2.WebView()
        bg = Gdk.RGBA()
        bg.parse("#09090C")
        view.set_background_color(bg)  # no white flash while the page loads
        settings = view.get_settings()
        settings.set_javascript_can_access_clipboard(True)
        settings.set_enable_developer_extras(False)
        # Links to anything other than the local service open in the normal browser.
        view.connect("decide-policy", self.on_policy)
        win.add(view)
        win.show_all()
        self.window = win

        if ensure_service():
            view.load_uri(URL)
        else:
            view.load_html("<body style='font-family:sans-serif;padding:40px;background:#09090C;color:#EDEDF2'><h2>Gist service is not running</h2>"
                           "<p>Start it with: <code>systemctl --user start meeting-mom</code></p></body>", None)

    def on_policy(self, view, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if not uri.startswith(URL) and not uri.startswith("about:"):
                Gio.AppInfo.launch_default_for_uri(uri, None)
                decision.ignore()
                return True
        return False


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))

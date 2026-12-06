"""Shared helpers: settings, logging, paths, plugin URLs and the tracking store."""

import json
import os
import re
import socket
from urllib.parse import urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from . import perf

ADDON_ID = "plugin.video.tally"
ADDON = xbmcaddon.Addon(ADDON_ID)
ADDON_NAME = ADDON.getAddonInfo("name")
ADDON_ICON = ADDON.getAddonInfo("icon")
PROFILE_DIR = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))

# Home window properties shared between the plugin and the service.
HOME = 10000
PROP_RELOAD = "tally.widget_reload"
# Sync (player_service.SyncRunner): the plugin's request (pair: open a code, unpair_code: close
# it, now: sync now), the code open, and the name of the device that paired with it.
PROP_SYNC_REQUEST = "tally.sync.request"
PROP_SYNC_CODE = "tally.sync.code"
PROP_SYNC_PAIRED = "tally.sync.paired"

# What is about to play, set just before playback by Tally's play route or by a skin
# (tally.play.kind, tally.play.tmdb, ...); the service reads it when the video starts.
PLAY_PREFIX = "tally.play."
# Set by skin.ultra while it plays a trailer behind Home: that playback is not tracked.
PROP_BG_TRAILER = "ultra.bg.trailer"
PLAY_FIELDS = ("kind", "tmdb", "imdb", "tvdb", "season", "episode", "title", "resume")

# A plugin run lasts well under a second, so it reads each setting once (see freeze_settings).
_frozen = None
_store = None


def addon():
    """Return a fresh Addon object so settings changed at runtime are seen."""
    return xbmcaddon.Addon(ADDON_ID)


def freeze_settings():
    """Read each setting at most once for the rest of this run (plugin runs only, not the service)."""
    global _frozen
    if _frozen is None:
        _frozen = {}


def _raw_setting(key):
    if _frozen is not None and key in _frozen:
        return _frozen[key]
    with perf.span("settings"):
        value = (ADDON if _frozen is not None else addon()).getSetting(key)
    if _frozen is not None:
        _frozen[key] = value
    return value


def setting(key, default=""):
    value = _raw_setting(key)
    return value if value != "" else default


def setting_int(key, default=0):
    try:
        return int(_raw_setting(key))
    except (TypeError, ValueError):
        return default


def setting_bool(key, default=False):
    value = _raw_setting(key)
    if value == "":
        return default
    return value.lower() == "true"


def log(message, level=xbmc.LOGDEBUG):
    if level == xbmc.LOGDEBUG and setting_bool("debug"):
        level = xbmc.LOGINFO
    xbmc.log("[{}] {}".format(ADDON_ID, message), level)


def notify(message, heading=None, time_ms=4000):
    xbmcgui.Dialog().notification(heading or ADDON_NAME, message, ADDON_ICON, time_ms)


_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _routed_address():
    """The address this device reaches the network from: a UDP socket "connected" towards a
    private address (nothing is sent) says which of its addresses it would use; "" when none."""
    for target in ("10.255.255.255", "192.168.255.255", "172.31.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((target, 1))
                address = sock.getsockname()[0]
        except OSError:
            continue
        if _IPV4.match(address) and not address.startswith(("127.", "0.")):
            return address
    return ""


def network_address():
    """This device's address on the home network, for a phone or another device to reach it; ""
    when it has none. Kodi's Network.IPAddress label only when the network doesn't say: Kodi
    gives "Busy" while it works that label out."""
    address = _routed_address()
    if address:
        return address
    label = xbmc.getInfoLabel("Network.IPAddress")
    return label if _IPV4.match(label or "") and not label.startswith(("127.", "0.")) else ""


def open_url(url, prompt):
    """Open url in the system's browser; where there's none (or it fails), show it to type elsewhere."""
    try:
        if xbmc.getCondVisibility("System.Platform.Android"):
            xbmc.executebuiltin('StartAndroidActivity("","android.intent.action.VIEW","","{}")'.format(url))
            return
        if xbmc.getCondVisibility("System.Platform.Windows"):
            os.startfile(url)
            return
        opener = ("open" if xbmc.getCondVisibility("System.Platform.OSX") else
                  "xdg-open" if xbmc.getCondVisibility("System.Platform.Linux") else None)
        if opener:
            import subprocess
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    except Exception as exc:  # noqa: BLE001 - fall back to showing the address
        log("Couldn't open {}: {}".format(url, exc))
    xbmcgui.Dialog().ok(ADDON_NAME, "{}\n[B]{}[/B]".format(prompt, url))


def ensure_profile_dir():
    if not os.path.isdir(PROFILE_DIR):
        os.makedirs(PROFILE_DIR, exist_ok=True)
    return PROFILE_DIR


def store():
    """The tracking database (tally.db in the add-on's profile), one connection per process."""
    global _store
    if _store is None:
        from .store import Store

        with perf.span("store_open"):
            _store = Store(os.path.join(ensure_profile_dir(), "tally.db"))
    return _store


def sync_name():
    """This device's name to the others: the Sync setting's, else Kodi's device name."""
    return setting("sync_name") or xbmc.getInfoLabel("System.FriendlyName") or "Kodi"


def plugin_url(**params):
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return "plugin://{}/?{}".format(ADDON_ID, urlencode(clean))


CONTEXT_TITLE = "Tally"  # the context menu entry its own entries go under


def context_submenu(items):
    """Kodi's context menu has no submenus: the add-on's entries (label, builtin) go under one
    entry titled after it, which lists them in Kodi's context menu dialog (router action submenu)."""
    if not items:
        return []
    prefix = CONTEXT_TITLE + ": "
    entries = [(label[len(prefix):] if label.startswith(prefix) else label, action) for label, action in items]
    return [(CONTEXT_TITLE, "RunPlugin({})".format(plugin_url(action="submenu", items=json.dumps(entries))))]


def home_property(name, value=None):
    window = xbmcgui.Window(HOME)
    if value is None:
        return window.getProperty(name)
    window.setProperty(name, value)
    return value


def clear_home_property(name):
    xbmcgui.Window(HOME).clearProperty(name)


def background_trailer():
    """True while a skin's background trailer is starting, playing or stopping."""
    return bool(home_property(PROP_BG_TRAILER))


def read_play_handoff():
    """The tally.play.* properties that are set, as {field: value}."""
    window = xbmcgui.Window(HOME)
    values = {f: window.getProperty(PLAY_PREFIX + f) for f in PLAY_FIELDS}
    return {f: v for f, v in values.items() if v}


def set_play_handoff(**values):
    window = xbmcgui.Window(HOME)
    for field in PLAY_FIELDS:
        value = values.get(field)
        if value is None or value == "":
            window.clearProperty(PLAY_PREFIX + field)
        else:
            window.setProperty(PLAY_PREFIX + field, str(value))


# skin.ultra plays what it didn't start (Kodi's context menu's Play / Play from beginning) behind
# its loading screen: while its helper takes plays over (ultra.play.external.ready), the play
# builtin goes to it (ultra.play.external) instead of running here, unless a play of the skin's
# own is starting (ultra.player.pending, its loading screen 1111 up): that one called this route.
ULTRA_EXTERNAL_READY = "ultra.play.external.ready"
ULTRA_EXTERNAL_PLAY = "ultra.play.external"


def skin_play_starting():
    """True while skin.ultra starts a play of its own (ultra.player.pending, or its loading screen
    1111 is up): this route was called from it."""
    if xbmc.getSkinDir() != "skin.ultra":
        return False
    pending = xbmcgui.Window(HOME).getProperty("ultra.player.pending")
    return bool(pending) or xbmc.getCondVisibility("Window.IsVisible(1111)")


def hand_play_to_skin(command):
    """True when skin.ultra took the play builtin over; False to run it here."""
    window = xbmcgui.Window(HOME)
    if xbmc.getSkinDir() != "skin.ultra" or window.getProperty(ULTRA_EXTERNAL_READY) != "1":
        return False
    if skin_play_starting():
        return False
    window.setProperty(ULTRA_EXTERNAL_PLAY, command)
    return True


def clear_play_handoff():
    set_play_handoff()


def get_json_property(name):
    raw = home_property(name)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def bump_widget_reload():
    """Change the reload token that widget paths include, so Kodi lists the widgets again.

    The token is the time in milliseconds: TMDb Helper's Tally sync reads it to resync after a change.
    """
    import time

    home_property(PROP_RELOAD, str(int(time.time() * 1000)))

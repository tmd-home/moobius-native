"""MPRIS 2.0 D-Bus exporter.

Exposes org.mpris.MediaPlayer2 and org.mpris.MediaPlayer2.Player on the
session bus so GNOME Shell media controls and extensions (e.g. Advanced
Media Controller) can display and control the player.
"""

import hashlib
import os
import sys
from typing import Callable, Optional

from gi.repository import Gio, GLib

from .library import Track

BUS_NAME = "org.mpris.MediaPlayer2.io.github.moobius.Player"
OBJECT_PATH = "/org/mpris/MediaPlayer2"

APP_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"

INTROSPECTION_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg type="x" name="Offset"/>
    </method>
    <method name="SetPosition">
      <arg type="o" name="TrackId"/>
      <arg type="x" name="Position"/>
    </method>
    <method name="OpenUri">
      <arg type="s" name="Uri"/>
    </method>
    <signal name="Seeked">
      <arg type="x" name="Position"/>
    </signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="readwrite"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Shuffle" type="b" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


def _cover_art_uri(track: Track) -> Optional[str]:
    """Extract embedded cover art into the cache dir, returning a file:// URI."""
    if not track.has_cover or not track.path:
        return None
    try:
        from mutagen.flac import FLAC
        from mutagen.id3 import ID3
        from mutagen.mp3 import MP3
    except ImportError:
        return None

    data = None
    mime = ""
    try:
        if track.path.lower().endswith(".flac"):
            audio = FLAC(track.path)
            for pic in getattr(audio, "pictures", None) or []:
                if getattr(pic, "data", None):
                    data = pic.data
                    mime = getattr(pic, "mime", "") or ""
                    break
        else:
            try:
                tags = ID3(track.path, translate=False)
            except Exception:
                tags = MP3(track.path).tags
            if tags:
                for frame in tags.values():
                    if getattr(frame, "FrameID", "") == "APIC" and getattr(frame, "data", None):
                        data = frame.data
                        mime = getattr(frame, "mime", "") or ""
                        break
    except Exception:
        return None
    if not data:
        return None

    try:
        ext = ".png" if "png" in mime else ".jpg"
        cache_dir = os.path.join(
            GLib.get_user_cache_dir() or os.path.expanduser("~/.cache"),
            "moobius",
            "covers",
        )
        os.makedirs(cache_dir, exist_ok=True)
        key = hashlib.sha1(f"{track.path}:{os.path.getmtime(track.path)}".encode()).hexdigest()
        cache_file = os.path.join(cache_dir, key + ext)
        if not os.path.exists(cache_file):
            with open(cache_file, "wb") as fh:
                fh.write(data)
        return Gio.File.new_for_path(cache_file).get_uri()
    except Exception:
        return None


class MprisExporter:
    """Exposes an AudioPlayer over MPRIS 2.0 on the session D-Bus.

    The active window registers handlers for queue-dependent operations
    (next/previous, raise/quit, loop/shuffle) on this object.
    """

    def __init__(self, player):
        self.player = player

        self.raise_handler: Optional[Callable[[], None]] = None
        self.quit_handler: Optional[Callable[[], None]] = None
        self.next_handler: Optional[Callable[[], None]] = None
        self.previous_handler: Optional[Callable[[], None]] = None
        self.can_go_next_handler: Optional[Callable[[], bool]] = None
        self.can_go_previous_handler: Optional[Callable[[], bool]] = None
        self.loop_status_getter: Optional[Callable[[], str]] = None
        self.loop_status_setter: Optional[Callable[[str], None]] = None
        self.shuffle_getter: Optional[Callable[[], bool]] = None
        self.shuffle_setter: Optional[Callable[[bool], None]] = None

        self._track_seq = 0
        self._current_track_id = f"{OBJECT_PATH}/Track/0"
        self._cover_for_path: Optional[str] = None
        self._cover_uri: Optional[str] = None

        self._connection: Optional[Gio.DBusConnection] = None
        try:
            node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
            self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            for iface_name in (APP_IFACE, PLAYER_IFACE):
                info = node.lookup_interface(iface_name)
                self._connection.register_object(
                    OBJECT_PATH,
                    info,
                    self._on_method_call,
                    self._on_get_property,
                    self._on_set_property,
                )
            # PyGObject has no request_name_sync; use the bus's RequestName
            # method directly. Flags: 4 = DO_NOT_QUEUE. Reply: 1 = PRIMARY_OWNER,
            # 4 = ALREADY_OWNER.
            reply = self._connection.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "RequestName",
                GLib.Variant("(su)", (BUS_NAME, 4)),
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
            if reply.unpack()[0] not in (1, 4):
                raise RuntimeError(f"could not own {BUS_NAME}")
        except Exception as exc:
            print(f"moobius: MPRIS export failed: {exc}", file=sys.stderr)
            self._connection = None

        player.connect("state-changed", self._on_state_changed)
        player.connect("track-changed", self._on_track_changed)

    # --- D-Bus dispatch -------------------------------------------------

    def _on_method_call(self, _connection, _sender, _object_path, interface_name, method_name, parameters, invocation):
        try:
            if interface_name == APP_IFACE:
                self._handle_app_method(method_name, invocation)
            else:
                self._handle_player_method(method_name, parameters, invocation)
        except Exception as exc:
            invocation.return_dbus_error("org.mpris.MediaPlayer2.Failed", str(exc))

    def _handle_app_method(self, method_name: str, invocation):
        if method_name == "Raise" and self.raise_handler:
            self.raise_handler()
            invocation.return_value(None)
        elif method_name == "Quit" and self.quit_handler:
            self.quit_handler()
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.mpris.MediaPlayer2.Error.NotSupported", method_name)

    def _handle_player_method(self, method_name: str, parameters, invocation):
        player = self.player
        if method_name == "Next" and self.next_handler:
            self.next_handler()
        elif method_name == "Previous" and self.previous_handler:
            self.previous_handler()
        elif method_name == "Play":
            player.play()
        elif method_name == "Pause":
            player.pause()
        elif method_name == "PlayPause":
            player.toggle_play_pause()
        elif method_name == "Stop":
            player.stop()
        elif method_name == "Seek":
            offset_us = parameters.unpack()[0]
            if player.current_track is not None:
                player.seek(player.get_position_seconds() + offset_us / 1_000_000)
                self._emit_seeked()
        elif method_name == "SetPosition":
            track_id, position_us = parameters.unpack()
            if track_id == self._current_track_id and player.current_track is not None:
                player.seek(position_us / 1_000_000)
                self._emit_seeked()
        elif method_name == "OpenUri":
            invocation.return_dbus_error("org.mpris.MediaPlayer2.Error.NotSupported", "OpenUri is not supported")
            return
        else:
            invocation.return_dbus_error("org.mpris.MediaPlayer2.Error.NotSupported", method_name)
            return
        invocation.return_value(None)

    def _on_get_property(self, _connection, _sender, _object_path, interface_name, property_name):
        if interface_name == APP_IFACE:
            return self._get_app_property(property_name)
        return self._get_player_property(property_name)

    def _on_set_property(self, _connection, _sender, _object_path, _interface_name, property_name, value):
        if property_name == "Volume":
            self.player.set_volume(value.unpack())
            return True
        if property_name == "LoopStatus" and self.loop_status_setter:
            self.loop_status_setter(value.unpack())
            return True
        if property_name == "Shuffle" and self.shuffle_setter:
            self.shuffle_setter(value.unpack())
            return True
        if property_name == "Rate":
            return value.unpack() == 1.0
        return False

    # --- Properties -----------------------------------------------------

    def _get_app_property(self, name: str):
        if name == "CanQuit":
            return GLib.Variant("b", self.quit_handler is not None)
        if name == "CanRaise":
            return GLib.Variant("b", self.raise_handler is not None)
        if name == "HasTrackList":
            return GLib.Variant("b", False)
        if name == "Identity":
            return GLib.Variant("s", "Moobius")
        if name == "DesktopEntry":
            return GLib.Variant("s", "io.github.moobius.Player")
        if name == "SupportedUriSchemes":
            return GLib.Variant("as", ["file"])
        if name == "SupportedMimeTypes":
            return GLib.Variant("as", ["audio/mpeg", "audio/flac", "audio/x-flac"])
        return None

    def _get_player_property(self, name: str):
        player = self.player
        if name == "PlaybackStatus":
            if player.is_playing:
                status = "Playing"
            elif player.current_track is not None:
                status = "Paused"
            else:
                status = "Stopped"
            return GLib.Variant("s", status)
        if name == "LoopStatus":
            value = self.loop_status_getter() if self.loop_status_getter else "None"
            return GLib.Variant("s", value)
        if name == "Rate":
            return GLib.Variant("d", 1.0)
        if name == "Shuffle":
            value = self.shuffle_getter() if self.shuffle_getter else False
            return GLib.Variant("b", bool(value))
        if name == "Metadata":
            return self._build_metadata()
        if name == "Volume":
            return GLib.Variant("d", player.master_volume)
        if name == "Position":
            return GLib.Variant("x", int(player.get_position_seconds() * 1_000_000))
        if name == "MinimumRate":
            return GLib.Variant("d", 1.0)
        if name == "MaximumRate":
            return GLib.Variant("d", 1.0)
        if name == "CanGoNext":
            allowed = bool(self.can_go_next_handler()) if self.can_go_next_handler else self.next_handler is not None
            return GLib.Variant("b", allowed)
        if name == "CanGoPrevious":
            allowed = bool(self.can_go_previous_handler()) if self.can_go_previous_handler else self.previous_handler is not None
            return GLib.Variant("b", allowed)
        if name == "CanPlay":
            return GLib.Variant("b", player.current_track is not None)
        if name == "CanPause":
            return GLib.Variant("b", player.current_track is not None)
        if name == "CanSeek":
            return GLib.Variant("b", player.current_track is not None)
        if name == "CanControl":
            return GLib.Variant("b", True)
        return None

    def _build_metadata(self) -> GLib.Variant:
        track = self.player.current_track
        if track is None:
            return GLib.Variant("a{sv}", {})
        meta = {
            "mpris:trackid": GLib.Variant("o", self._current_track_id),
            "mpris:length": GLib.Variant("x", int(track.duration * 1_000_000)),
            "xesam:title": GLib.Variant("s", track.title or ""),
            "xesam:artist": GLib.Variant("as", [track.artist or "Unknown Artist"]),
            "xesam:album": GLib.Variant("s", track.album or ""),
            "xesam:url": GLib.Variant("s", Gio.File.new_for_path(track.path).get_uri()),
        }
        art_uri = self._get_cover_uri(track)
        if art_uri:
            meta["mpris:artUrl"] = GLib.Variant("s", art_uri)
        return GLib.Variant("a{sv}", meta)

    def _get_cover_uri(self, track: Track) -> Optional[str]:
        if track.path != self._cover_for_path:
            self._cover_for_path = track.path
            self._cover_uri = _cover_art_uri(track)
        return self._cover_uri

    # --- Signals ----------------------------------------------------------

    def _on_state_changed(self, _player, _is_playing: bool):
        self._emit_properties_changed(PLAYER_IFACE, {
            "PlaybackStatus": self._get_player_property("PlaybackStatus"),
            "CanPlay": self._get_player_property("CanPlay"),
            "CanPause": self._get_player_property("CanPause"),
            "CanSeek": self._get_player_property("CanSeek"),
        })

    def _on_track_changed(self, _player):
        self._track_seq += 1
        self._current_track_id = f"{OBJECT_PATH}/Track/{self._track_seq}"
        self._emit_properties_changed(PLAYER_IFACE, {
            "Metadata": self._build_metadata(),
            "PlaybackStatus": self._get_player_property("PlaybackStatus"),
            "CanPlay": self._get_player_property("CanPlay"),
            "CanPause": self._get_player_property("CanPause"),
            "CanSeek": self._get_player_property("CanSeek"),
        })

    def _emit_seeked(self):
        if self._connection is None:
            return
        position_us = int(self.player.get_position_seconds() * 1_000_000)
        self._connection.emit_signal(
            None,
            OBJECT_PATH,
            PLAYER_IFACE,
            "Seeked",
            GLib.Variant("(x)", (position_us,)),
        )

    def _emit_properties_changed(self, interface_name: str, changed: dict):
        if self._connection is None or not changed:
            return
        params = GLib.Variant("(sa{sv}as)", (interface_name, changed, []))
        self._connection.emit_signal(None, OBJECT_PATH, PROPERTIES_IFACE, "PropertiesChanged", params)

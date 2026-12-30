from gi.repository import GObject, Gst, GLib
from typing import Optional
import time
from .library import Track
from .mpris import MprisExporter


class AudioPlayer(GObject.Object):
    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
        "position-updated": (GObject.SignalFlags.RUN_FIRST, None, (float, float)),
        "track-ended": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "track-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self):
        super().__init__()
        self._playbin_counter = 0
        self.playbin = self._create_playbin()
        self._fade_playbin = None
        self._fade_timer_id = 0
        self._fade_start_time = 0.0
        self._fade_duration = 0.0
        self.master_volume = 1.0
        self.crossfade_seconds = 0
        self.is_playing = False
        self.current_track: Optional[Track] = None
        self._poll_id = 0
        self._last_sec = -1
        self.mpris = MprisExporter(self)

    def _create_playbin(self):
        self._playbin_counter += 1
        pb = Gst.ElementFactory.make("playbin", f"moobius-playbin-{self._playbin_counter}")
        self._attach_bus(pb)
        return pb

    def _attach_bus(self, playbin):
        bus = playbin.get_bus()
        bus.add_signal_watch()
        bus.connect("message::eos", self._on_eos)
        bus.connect("message::state-changed", self._on_bus_state_changed)

    def _detach_bus(self, playbin):
        if playbin is None:
            return
        try:
            bus = playbin.get_bus()
            if bus is not None:
                bus.remove_signal_watch()
        except Exception:
            pass

    def _cancel_crossfade(self):
        if self._fade_timer_id != 0:
            GLib.source_remove(self._fade_timer_id)
            self._fade_timer_id = 0
        if self._fade_playbin is not None:
            self._detach_bus(self._fade_playbin)
            try:
                self._fade_playbin.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._fade_playbin = None
        if self.playbin is not None:
            self.playbin.set_property("volume", self.master_volume)

    def set_crossfade_seconds(self, seconds: int):
        allowed = (0, 4, 8, 12)
        self.crossfade_seconds = min(allowed, key=lambda v: abs(v - int(seconds)))

    def load_and_play(self, track: Track):
        self._cancel_crossfade()
        self.stop()
        self.current_track = track
        self._last_sec = -1
        uri = Gst.filename_to_uri(track.path)
        self.playbin.set_property("uri", uri)
        self.playbin.set_property("volume", self.master_volume)
        self.play()
        self.emit("track-changed")

    def crossfade_to(self, track: Track, duration: float):
        if duration <= 0 or not self.is_playing or self.current_track is None:
            self.load_and_play(track)
            return

        self._cancel_crossfade()
        old_playbin = self.playbin
        new_playbin = self._create_playbin()
        if new_playbin is None:
            self.load_and_play(track)
            return

        uri = Gst.filename_to_uri(track.path)
        new_playbin.set_property("uri", uri)
        new_playbin.set_property("volume", 0.0)

        self._fade_playbin = old_playbin
        self.playbin = new_playbin
        self.current_track = track
        self._last_sec = -1

        self.playbin.set_state(Gst.State.PLAYING)
        self.is_playing = True
        self._start_polling()
        self.emit("state-changed", True)
        self.emit("track-changed")

        self._fade_start_time = time.monotonic()
        self._fade_duration = float(duration)
        self._fade_timer_id = GLib.timeout_add(50, self._tick_crossfade)

    def _tick_crossfade(self) -> bool:
        if self._fade_playbin is None or self.playbin is None:
            self._fade_timer_id = 0
            return False
        elapsed = time.monotonic() - self._fade_start_time
        progress = min(1.0, max(0.0, elapsed / self._fade_duration)) if self._fade_duration > 0 else 1.0
        vol = self.master_volume
        try:
            self._fade_playbin.set_property("volume", vol * (1.0 - progress))
            self.playbin.set_property("volume", vol * progress)
        except Exception:
            pass
        if progress >= 1.0:
            self._cancel_crossfade()
            return False
        return True

    def play(self):
        if not self.current_track:
            return
        self.playbin.set_state(Gst.State.PLAYING)
        self.is_playing = True
        self._start_polling()
        self.emit("state-changed", True)

    def pause(self):
        self._cancel_crossfade()
        self.playbin.set_state(Gst.State.PAUSED)
        self.is_playing = False
        self._stop_polling()
        self.emit("state-changed", False)

    def toggle_play_pause(self):
        if self.is_playing:
            self.pause()
        else:
            self.play()

    def stop(self):
        self._cancel_crossfade()
        self._stop_polling()
        self.playbin.set_state(Gst.State.NULL)
        self.is_playing = False
        self._last_sec = -1
        self.emit("state-changed", False)

    def seek(self, seconds: float):
        if not self.current_track:
            return
        ns = max(0, int(seconds * Gst.SECOND))
        self.playbin.seek_simple(
            Gst.Format.TIME,
            Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
            ns,
        )
        self._last_sec = -1

    def set_volume(self, value: float):
        clamped = max(0.0, min(1.0, value))
        self.master_volume = clamped
        if self._fade_playbin is None:
            self.playbin.set_property("volume", clamped)

    def get_position_seconds(self) -> float:
        if self.playbin is None or self.current_track is None:
            return 0.0
        ok, pos_ns = self.playbin.query_position(Gst.Format.TIME)
        return (pos_ns / Gst.SECOND) if ok else 0.0

    def _start_polling(self):
        if self._poll_id == 0:
            self._poll_id = GLib.timeout_add(500, self._poll_position)

    def _stop_polling(self):
        if self._poll_id != 0:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0

    def _poll_position(self) -> bool:
        if not self.is_playing:
            self._poll_id = 0
            return False
        ok_pos, pos_ns = self.playbin.query_position(Gst.Format.TIME)
        ok_dur, dur_ns = self.playbin.query_duration(Gst.Format.TIME)
        pos = (pos_ns / Gst.SECOND) if ok_pos else 0.0
        dur = (dur_ns / Gst.SECOND) if ok_dur else (self.current_track.duration if self.current_track else 0.0)
        whole_sec = int(pos)
        if whole_sec != self._last_sec:
            self._last_sec = whole_sec
            self.emit("position-updated", pos, dur)
        return True

    def _on_eos(self, _bus, msg):
        if msg.src != self.playbin:
            return
        self._stop_polling()
        self.is_playing = False
        self._last_sec = -1
        self.emit("state-changed", False)
        self.emit("track-ended")

    def _on_bus_state_changed(self, _bus, msg):
        if msg.src != self.playbin:
            return
        _old, new, _pending = msg.parse_state_changed()
        playing = new == Gst.State.PLAYING
        if playing != self.is_playing:
            self.is_playing = playing
            self.emit("state-changed", playing)

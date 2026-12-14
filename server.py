#!/usr/bin/env python3

from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import bisect
import cmath
import csv
import ctypes
import datetime
import importlib.util
import json
import math
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median

RECORD_DIR = Path.home() / ".sleeposc" / "recordings"

PARAMS = {
    "asleep": "IsSleeping",
    "dreaming": "IsDreaming",
    "state": "SleepState",
    "confidence": "SleepConfidence",
    "active": "SleepTrackerActive",
    "heartRate": "HeartRate",
    "hrConnected": "hr_connected",
    "hrPercent": "hr_percent",
    "headsetBattery": "HeadsetBattery",
    "headsetCharging": "HeadsetCharging",
}
HR_PERCENT_MAX = 200
RESEND_SECONDS = 5


AWAKE, RESTING, ASLEEP, DREAMING, UNKNOWN = "awake", "resting", "asleep", "dreaming", "unknown"
STATE_CODES = {UNKNOWN: 0, AWAKE: 0, RESTING: 1, ASLEEP: 2, DREAMING: 3}


@dataclass
class Params:
    epoch: int = 30
    second_move: float = 0.02
    quiet_max_moving: int = 2
    quiet_max_posture: float = 10.0
    active_min_moving: int = 6
    active_min_posture: float = 30.0
    min_coverage: float = 0.5
    resting_after: float = 2.0
    onset: float = 12.0
    enter_sleep: float = 0.8
    minor_penalty: float = 1.0
    arousal_penalty: float = 3.0
    wake_window: int = 4
    wake_moving: int = 45
    wake_hr_ratio: float = 1.05
    reset_gap: float = 10.0
    stale: float = 120.0
    hr_window: float = 5.0
    hr_full_drop: float = 0.10
    hr_baseline: float | None = None
    hr_baseline_tau: float = 20.0
    hr_baseline_resting_tau: float = 120.0
    w_still: float = 0.6
    w_hr: float = 0.4
    voice_min: int = 3
    dream_after: float = 45.0
    dream_enter: float = 0.5
    dream_exit: float = 0.3


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def _angle(a, b):
    na, nb = math.hypot(*a), math.hypot(*b)
    if na == 0 or nb == 0:
        return 0.0
    cos = sum(x * y for x, y in zip(a, b)) / (na * nb)
    return math.degrees(math.acos(_clamp(cos, -1.0, 1.0)))


_BR_N = 120
_BR_BAND = [k for k in range(1, _BR_N // 2) if 0.13 <= k / _BR_N <= 0.5]
_BR_BASIS = {k: [cmath.exp(-2j * math.pi * k * i / _BR_N) for i in range(_BR_N)] for k in _BR_BAND}
_BR_HANN = [0.5 - 0.5 * math.cos(2 * math.pi * i / (_BR_N - 1)) for i in range(_BR_N)]


def breathing(rows: list) -> tuple | None:
    if len(rows) < _BR_N or max(r[0] for r in rows) > 0.02:
        return None
    mt = (_BR_N - 1) / 2
    denom = sum((i - mt) ** 2 for i in range(_BR_N))
    power = dict.fromkeys(_BR_BAND, 0.0)
    for axis in (1, 2, 3):
        x = [r[axis] for r in rows]
        mx = sum(x) / _BR_N
        slope = sum((i - mt) * (v - mx) for i, v in enumerate(x)) / denom
        y = [(v - mx - slope * (i - mt)) * _BR_HANN[i] for i, v in enumerate(x)]
        for k in _BR_BAND:
            power[k] += abs(sum(y[i] * _BR_BASIS[k][i] for i in range(_BR_N))) ** 2
    total = sum(power.values())
    if total <= 0:
        return None
    k = max(power, key=power.get)
    return k / _BR_N * 60, power[k] / (total / len(power))


def _robust_z(values: list, v: float) -> float:
    xs = sorted(values)
    spread = (xs[3 * len(xs) // 4] - xs[len(xs) // 4]) / 1.35 or 1.0
    return (v - xs[len(xs) // 2]) / spread


class DreamDetector:

    WEIGHTS = {"hr_rel": 1.0, "hr_sd": 0.7, "br_rate": 0.8, "br_irreg": 0.6}

    def __init__(self, p: Params):
        self.p = p
        self.reset()

    def reset(self):
        self.rows = deque(maxlen=_BR_N)
        self.hr = deque()
        self.feats = deque()
        self.scores = deque(maxlen=10)
        self.sleep_onset = None
        self.dreaming = False
        self.above = self.below = self.moved = 0

    def add_second(self, t: int, row: tuple):
        if self.rows and t - self.rows[-1][0] != 1:
            self.rows.clear()
        self.rows.append((t, row[0], row[2], row[3], row[4]))

    def add_hr(self, t: float, bpm: float):
        self.hr.append((t, bpm))
        while self.hr[0][0] < t - 2700:
            self.hr.popleft()

    def update(self, t: int, asleep: bool, moving: int) -> bool:
        if not asleep:
            self.sleep_onset, self.dreaming, self.above = None, False, 0
            self.scores.clear()
            return False
        if self.sleep_onset is None:
            self.sleep_onset = t

        feat = {}
        epoch_hr = [b for ts, b in self.hr if ts >= t - self.p.epoch]
        since_onset = sorted(b for ts, b in self.hr if ts >= self.sleep_onset)
        if epoch_hr and len(since_onset) >= 10:
            feat["hr_rel"] = sum(epoch_hr) / len(epoch_hr) - since_onset[len(since_onset) // 5]
        last5 = [b for ts, b in self.hr if ts >= t - 300]
        if len(last5) > 5:
            m = sum(last5) / len(last5)
            feat["hr_sd"] = math.sqrt(sum((b - m) ** 2 for b in last5) / len(last5))
        br = breathing([r[1:] for r in self.rows])
        if br:
            feat["br_rate"], feat["br_irreg"] = br[0], -br[1]
        self.feats.append((t, feat))
        while self.feats[0][0] < t - 4 * 3600:
            self.feats.popleft()

        parts = []
        for name, w in self.WEIGHTS.items():
            history = [f[name] for _, f in self.feats if name in f]
            if name in feat and len(history) >= 20:
                parts.append((w, _robust_z(history, feat[name])))
        if parts:
            self.scores.append(sum(w * z for w, z in parts) / sum(w for w, _ in parts))
        score = sum(self.scores) / len(self.scores) if len(self.scores) >= 4 else None

        if self.dreaming:
            self.below = self.below + 1 if score is None or score < self.p.dream_exit else 0
            self.moved = self.moved + 1 if moving >= self.p.active_min_moving else 0
            if self.below >= 3 or self.moved >= 2:
                self.dreaming, self.above = False, 0
        else:
            self.below = self.moved = 0
            eligible = (t - self.sleep_onset >= self.p.dream_after * 60 and moving <= self.p.quiet_max_moving
                        and score is not None and score > self.p.dream_enter)
            self.above = self.above + 1 if eligible else 0
            self.dreaming = self.above >= 2
        return self.dreaming


class Classifier:
    def __init__(self, p: Params | None = None):
        self.p = p or Params()
        self.motion = {}
        self.hr_pending = {}
        self.hr_hist = deque()
        self.vr = {}
        self.next_epoch = None
        self.latest_motion = None
        self.latest_t = None
        self.latest_hr = None
        self.strap_seconds = set()
        self.baseline = self.p.hr_baseline
        self.session = None
        self.stopped = False
        self.dream = DreamDetector(self.p)
        self._reset_state()

    def _reset_state(self):
        self.state = AWAKE
        self.dreaming = False
        self.still_min = self.quiet_min = self.missing_min = 0.0
        self.recent = deque(maxlen=self.p.wake_window)
        self.prev_gravity = None
        self.confidence = 0.0
        self.dream.reset()

    def note_vr(self, t: float, kind: str):
        if self.next_epoch is None or t >= self.next_epoch:
            self.vr.setdefault(int(t), set()).add(kind)

    def ingest(self, batch: dict) -> list[dict]:
        if batch.get("session") != self.session:
            self.session = batch.get("session")
            self.stopped = False
            self._reset_state()
        for ev in batch.get("events", ()):
            if ev.get("type") == "start":
                self.stopped = False
                self._reset_state()
            elif ev.get("type") == "stop":
                self.stopped = True

        for row in batch.get("motion", ()):
            s = int(row[0])
            if self.next_epoch is None or s >= self.next_epoch:
                self.motion[s] = tuple(row[1:6])
                self.latest_motion = max(self.latest_motion or s, s)
        for t, bpm in batch.get("hr", ()):
            if not any(int(t) + d in self.strap_seconds for d in range(-5, 6)):
                self._add_hr(t, bpm)
        newest = max([self.latest_motion or 0] + [t for t, _ in batch.get("hr", ())])
        self.latest_t = max(self.latest_t or newest, newest)

        if self.next_epoch is None and self.motion:
            first = min(self.motion)
            self.next_epoch = first - first % self.p.epoch
        done = []
        while self.latest_motion is not None and self.next_epoch + self.p.epoch <= self.latest_motion + 1:
            done.append(self._process(self.next_epoch))
            self.next_epoch += self.p.epoch
        return done

    def _add_hr(self, t: float, bpm: float):
        if self.next_epoch is None or t >= self.next_epoch:
            self.hr_pending[t] = bpm
            if self.latest_hr is None or t > self.latest_hr[0]:
                self.latest_hr = (t, bpm)

    def add_strap(self, hr: list):
        for t, bpm in hr:
            self.strap_seconds.add(int(t))
            self._add_hr(t, bpm)

    def _process(self, start: int) -> dict:
        p, E = self.p, self.p.epoch
        self.strap_seconds = {s for s in self.strap_seconds if s >= start - 600}
        end, epoch_min = start + E, E / 60
        for s in range(start, end):
            if s in self.motion:
                self.dream.add_second(s, self.motion[s])
        rows = [self.motion.pop(s) for s in range(start, end) if s in self.motion]
        epoch_hr = [b for t, b in self.hr_pending.items() if t < end]
        for t in sorted(t for t in self.hr_pending if t < end):
            self.hr_hist.append((t, self.hr_pending[t]))
            self.dream.add_hr(t, self.hr_pending.pop(t))
        while self.hr_hist and self.hr_hist[0][0] < end - p.hr_window * 60:
            self.hr_hist.popleft()
        vr = [self.vr.pop(s) for s in sorted(self.vr) if s < end]
        voice_s = sum(1 for kinds in vr if "voice" in kinds)
        handsy = any(kinds & {"gesture", "move"} for kinds in vr)

        rec = {"t": start}
        if len(rows) < p.min_coverage * E:
            self.missing_min += epoch_min
            if self.missing_min >= p.reset_gap and self.state != AWAKE:
                self._reset_state()
            rec.update(cls="missing", state=self.state, conf=self.confidence)
            return rec
        self.missing_min = 0.0

        moving = sum(1 for r in rows if r[0] > p.second_move)
        gravity = tuple(sum(r[i] for r in rows) / len(rows) for i in (2, 3, 4))
        posture = _angle(self.prev_gravity, gravity) if self.prev_gravity else 0.0
        self.prev_gravity = gravity
        if moving >= p.active_min_moving or posture >= p.active_min_posture:
            cls = "active"
        elif moving <= p.quiet_max_moving and posture < p.quiet_max_posture:
            cls = "quiet"
        else:
            cls = "minor"

        asleep = self.state == ASLEEP
        hr_med = median(b for _, b in self.hr_hist) if self.hr_hist else None
        if handsy and self.state == AWAKE:
            cls = "active"
        elif voice_s >= p.voice_min and not asleep:
            cls = "active"

        if p.hr_baseline is None and epoch_hr and self.state != ASLEEP and cls != "active":
            hr_e = sum(epoch_hr) / len(epoch_hr)
            falling = self.state == RESTING and self.baseline is not None and hr_e < self.baseline
            alpha = 1 - math.exp(-epoch_min / (p.hr_baseline_resting_tau if falling else p.hr_baseline_tau))
            self.baseline = hr_e if self.baseline is None else self.baseline + alpha * (hr_e - self.baseline)
        hr_ratio = hr_med / self.baseline if hr_med and self.baseline else None
        p_hr = _clamp((1 - hr_ratio) / p.hr_full_drop) if hr_ratio else 0.5

        if cls == "quiet":
            self.still_min += epoch_min
            self.quiet_min += epoch_min
        elif cls == "minor":
            if not asleep:
                self.still_min = max(0.0, self.still_min - p.minor_penalty)
        else:
            self.still_min = max(0.0, self.still_min - p.arousal_penalty) if asleep else 0.0
            self.quiet_min = 0.0

        p_still = _clamp(self.still_min / p.onset)
        conf = p.w_still * p_still + p.w_hr * p_hr
        self.confidence = conf + (1 - conf) * _clamp((self.still_min - p.onset) / (2 * p.onset))

        self.recent.append(moving)
        if asleep:
            hr_wake = cls != "quiet" and hr_ratio is not None and hr_ratio >= p.wake_hr_ratio
            if sum(self.recent) >= p.wake_moving or hr_wake:
                self.state = AWAKE
                self.still_min = self.quiet_min = 0.0
                self.confidence = p.w_hr * p_hr
        elif self.confidence >= p.enter_sleep:
            self.state = ASLEEP
            self.recent.clear()
        elif self.state == RESTING and cls == "active":
            self.state = AWAKE
        elif self.state == AWAKE and self.quiet_min >= p.resting_after:
            self.state = RESTING

        self.dreaming = self.dream.update(end, self.state == ASLEEP, moving)
        rec.update(cls=cls, moving=moving, act=sum(r[0] for r in rows) / len(rows), posture=posture,
                   hr=hr_med, baseline=self.baseline, stillMin=self.still_min, conf=self.confidence,
                   state=DREAMING if self.dreaming else self.state,
                   vr="hands" if handsy else "voice" if voice_s >= p.voice_min else None)
        return rec

    def output(self, now: float) -> dict:
        stale = self.stopped or self.latest_t is None or now - self.latest_t > self.p.stale
        state = UNKNOWN if stale else DREAMING if self.dreaming else self.state
        fresh_hr = not stale and self.latest_hr and now - self.latest_hr[0] < 90
        return {
            "state": state,
            "asleep": state in (ASLEEP, DREAMING),
            "dreaming": state == DREAMING,
            "stateCode": STATE_CODES[state],
            "confidence": 0.0 if stale else round(self.confidence, 3),
            "active": not stale,
            "heartRate": int(min(255, round(self.latest_hr[1]))) if fresh_hr else None,
        }


SETTINGS_FILE = Path.home() / ".sleeposc" / "settings.json"
DEFAULT_SETTINGS = {"oscHost": "127.0.0.1", "oscPort": 9000,
                    "chatbox": False, "chatboxText": "{heart} {hr}\\n{state}",
                    "chatboxRefresh": 4,
                    "chatboxPresets": ["{media}\\n{bar}\\n{iso}\\n{headset} {heart} {hr}",
                                       "{headset} {heart} {hr}", "{hr}"],
                    "sayFor": 15,
                    "chestStrap": True,
                    "closeToTray": True, "minimizeToTray": True,
                    "vrchatPort": 9001,
                    "uploadAwake": 5, "uploadAsleep": 30}


def load_settings() -> dict:
    try:
        return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)


def save_settings(settings: dict):
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=1), encoding="utf-8")


def _pad(b: bytes) -> bytes:
    return b + b"\0" * (4 - len(b) % 4)


def osc_message(address: str, *args) -> bytes:
    tags, payload = ",", b""
    for a in args:
        if isinstance(a, bool):
            tags += "T" if a else "F"
        elif isinstance(a, int):
            tags += "i"
            payload += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            payload += struct.pack(">f", a)
        else:
            tags += "s"
            payload += _pad(str(a).encode())
    return _pad(address.encode()) + _pad(tags.encode()) + payload


CHATBOX_STATE = {ASLEEP: "Sleeping...", DREAMING: "Sleeping..."}
CHATBOX_MIN_GAP = 1.5
SMALL = str.maketrans("0123456789+-=()/:.abcdefghijklmnoprstuvwxyzABCDEFGHIJKLMNOPRSTUVWXYZ",
                      "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᐟ˸·ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᶜᴰᴱᶠᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿˢᵀᵁⱽᵂˣʸᶻ")
PLACEHOLDER = re.compile(r"\{(\w+)((?::\w+)*)\}")


def _date() -> str:
    now = time.localtime()
    return f"{time.strftime('%a', now)} {now.tm_mday} {time.strftime('%b', now)}"


def _utc_offset() -> str:
    minutes = round(time.localtime().tm_gmtoff / 60)
    sign, minutes = "+-"[minutes < 0], abs(minutes)
    return f"UTC{sign}{minutes // 60}" + (f":{minutes % 60:02}" if minutes % 60 else "")


def chatbox_text(template: str, out: dict, extra: dict | None = None) -> str:
    hr = str(out["heartRate"]) if out["heartRate"] else "--" if out["active"] else ""
    values = {"hr": hr, "rate": hr, "heart": "❤" if hr else "", "state": CHATBOX_STATE.get(out["state"], ""),
              "time": time.strftime("%H:%M"), "date": _date(), "tz": _utc_offset(),
              "iso": datetime.datetime.now().astimezone().isoformat(timespec="minutes"),
              "media": "", "progress": "", "bar": lambda width: "", "lyric": "", "watch": "", "headset": "",
              **(extra or {})}

    def value(name, options):
        v = values.get(name)
        if callable(v):
            v = v(next((min(40, max(3, int(o))) for o in options if o.isdigit()), 12))
        return v.translate(SMALL) if v and "small" in options else v

    def blank(part):
        found = [value(n, o.split(":")) for n, o in PLACEHOLDER.findall(part)]
        found = [v for v in found if v is not None]
        return found and not any(found)

    def fill(m):
        v = value(m.group(1), m.group(2).split(":"))
        return m.group(0) if v is None else v

    lines = []
    for line in re.split(r"\\n|\n", template):
        parts = re.split(r"(\s+[-·|]\s+)", line)
        kept = []
        for i in range(0, len(parts), 2):
            if not blank(parts[i]):
                kept += [parts[i - 1]] * bool(kept) + [parts[i]]
        line = PLACEHOLDER.sub(fill, "".join(kept)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)[:144]


def _mmss(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02}"


class MediaWatcher:

    def __init__(self):
        self.text = ""
        self.track = None
        self.at = (0.0, 0.0)
        if sys.platform == "win32":
            threading.Thread(target=self._run, daemon=True).start()

    def position(self) -> float | None:
        if not self.track or not self.track[2]:
            return None
        pos, taken = self.at
        return min(pos + time.time() - taken, self.track[2])

    def progress(self) -> str:
        pos = self.position()
        return "" if pos is None else f"{_mmss(pos)} / {_mmss(self.track[2])}"

    def bar(self, width: int = 12) -> str:
        pos = self.position()
        if pos is None:
            return ""
        done = min(width - 1, int(pos / self.track[2] * width))
        return "━" * done + "●" + "─" * (width - 1 - done)

    def _run(self):
        try:
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager as Manager,
                GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status)
        except ImportError:
            return

        async def poll():
            manager = await Manager.request_async()
            while True:
                text, track = "", None
                with suppress(OSError, ValueError, OverflowError):
                    session = manager.get_current_session()
                    if session and session.get_playback_info().playback_status == Status.PLAYING:
                        props = await session.try_get_media_properties_async()
                        artist = props.artist
                        if not props.album_title and " — " in artist:
                            artist = artist.split(" — ")[0]
                        text = " - ".join(x for x in (artist, props.title) if x)
                        timeline = session.get_timeline_properties()
                        length = timeline.end_time.total_seconds()
                        track = (artist, props.title, length)
                        if length:
                            self.at = (timeline.position.total_seconds(), timeline.last_updated_time.timestamp())
                self.text, self.track = text, track
                await asyncio.sleep(1)

        with suppress(OSError):
            asyncio.run(poll())


class Lyrics:

    LEAD = 0.5

    def __init__(self):
        self.key = None
        self.lines = []

    def line(self, track: tuple | None, pos: float | None) -> str:
        if not track or pos is None:
            return ""
        if track != self.key:
            self.key, self.lines = track, []
            threading.Thread(target=self._fetch, args=(track,), daemon=True).start()
        i = bisect.bisect_right(self.lines, pos + self.LEAD, key=lambda line: line[0]) - 1
        return self.lines[i][1] if i >= 0 else ""

    def _fetch(self, track: tuple):
        artist, title, length = track
        query = urllib.parse.urlencode({"artist_name": artist, "track_name": title, "duration": round(length)})
        request = urllib.request.Request(f"https://lrclib.net/api/get?{query}",
                                         headers={"User-Agent": "SleepOSC"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                synced = json.load(response).get("syncedLyrics") or ""
        except (OSError, ValueError):
            return
        lines = []
        for stamp, text in re.findall(r"^\[(\d+:\d+(?:\.\d+)?)\](.*)$", synced, re.M):
            minutes, seconds = stamp.split(":")
            lines.append((int(minutes) * 60 + float(seconds), text.strip()))
        if self.key == track:
            self.lines = sorted(lines)


class HeadsetBattery:

    READ_EVERY = 60.0
    STALE_AFTER = 5

    def __init__(self):
        self.text = ""
        self.level = None
        self.charging = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            import openvr
        except ImportError:
            return
        while True:
            try:
                vr = openvr.init(openvr.VRApplication_Background)
            except (openvr.OpenVRError, OSError):
                self.text, self.level = "", None
                time.sleep(self.READ_EVERY)
                continue
            try:
                self._connected(openvr, vr)
            except (openvr.OpenVRError, OSError):
                pass
            finally:
                openvr.shutdown()
            self.text, self.level = "", None
            time.sleep(self.READ_EVERY)

    def _connected(self, openvr, vr):
        hmd = openvr.k_unTrackedDeviceIndex_Hmd
        quits = (openvr.VREvent_Quit, openvr.VREvent_DriverRequestedQuit)
        event = openvr.VREvent_t()
        next_read, missing = 0.0, 0
        while True:
            while vr.pollNextEvent(event):
                if event.eventType in quits:
                    return
            if time.monotonic() >= next_read:
                next_read = time.monotonic() + self.READ_EVERY
                if vr.isTrackedDeviceConnected(hmd):
                    missing = 0
                    self.text, self.level, self.charging = self._read(openvr, vr, hmd)
                else:
                    self.text, self.level = "", None
                    missing += 1
                    if missing >= self.STALE_AFTER:
                        return
            time.sleep(1)

    @staticmethod
    def _read(openvr, vr, hmd) -> tuple[str, float | None, bool]:
        try:
            level = vr.getFloatTrackedDeviceProperty(hmd, openvr.Prop_DeviceBatteryPercentage_Float)
        except openvr.OpenVRError:
            return "", None, False
        text = f"{level:.0%}"
        charging = False
        with suppress(openvr.OpenVRError):
            charging = bool(vr.getBoolTrackedDeviceProperty(hmd, openvr.Prop_DeviceIsCharging_Bool))
        if charging:
            text += " ⚡"
        return text, round(min(max(level, 0.0), 1.0), 3), charging


class OscSender:

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.last = {}
        self.last_full = 0.0
        self.chat, self.chat_at = "", 0.0
        self.said, self.said_until = "", 0.0
        self.error = None
        self.media = MediaWatcher()
        self.headset = HeadsetBattery()
        self.lyrics = Lyrics()

    def say(self, text: str, seconds: float):
        self.said, self.said_until = text.strip()[:144], time.monotonic() + seconds

    def _send(self, addr, address, *args):
        try:
            self.sock.sendto(osc_message(address, *args), addr)
            self.error = None
        except OSError as e:
            self.error = str(e)

    def update(self, out: dict, settings: dict, battery: float | None = None):
        addr = (settings["oscHost"], int(settings["oscPort"]))
        now = time.monotonic()
        hr = out["heartRate"]
        values = {"asleep": out["asleep"], "dreaming": out["dreaming"], "state": out["stateCode"],
                  "confidence": out["confidence"],
                  "active": out["active"], "heartRate": hr, "hrConnected": hr is not None,
                  "hrPercent": round(min(hr / HR_PERCENT_MAX, 1.0), 4) if hr else None,
                  "headsetBattery": self.headset.level,
                  "headsetCharging": self.headset.charging if self.headset.level is not None else None}
        full = now - self.last_full >= RESEND_SECONDS
        for key, value in values.items():
            name = PARAMS.get(key)
            if name and value is not None and (full or self.last.get(key) != value):
                self._send(addr, f"/avatar/parameters/{name}", value)
                self.last[key] = value
        if full:
            self.last_full = now

        said = now < self.said_until
        if said:
            text = self.said
        elif settings["chatbox"]:
            watch = f"{battery:.0%}" if out["active"] and battery is not None else ""
            template = settings["chatboxText"]
            lyric = self.lyrics.line(self.media.track, self.media.position()) if "{lyric}" in template else ""
            text = chatbox_text(template, out, {"media": self.media.text, "progress": self.media.progress(),
                                                "bar": self.media.bar,
                                                "lyric": lyric, "watch": watch, "headset": self.headset.text})
        else:
            text = ""
        refresh = max(CHATBOX_MIN_GAP, int(settings["chatboxRefresh"]))
        changed = text != self.chat and now - self.chat_at >= CHATBOX_MIN_GAP
        if changed or (text and now - self.chat_at >= refresh):
            self._send(addr, "/chatbox/input", text, True, said and text != self.chat)
            self.chat, self.chat_at = text, now


def osc_parse(data: bytes):
    if data.startswith(b"#bundle\0"):
        i = 16
        while i + 4 <= len(data):
            size = struct.unpack_from(">i", data, i)[0]
            yield from osc_parse(data[i + 4:i + 4 + size])
            i += 4 + size
        return

    def string(i):
        end = data.index(b"\0", i)
        return data[i:end].decode(errors="replace"), (end + 4) & ~3

    address, i = string(0)
    tags, i = string(i) if i < len(data) else (",", i)
    args = []
    for tag in tags[1:]:
        if tag in "TF":
            args.append(tag == "T")
        elif tag == "i":
            args.append(struct.unpack_from(">i", data, i)[0])
            i += 4
        elif tag == "f":
            args.append(struct.unpack_from(">f", data, i)[0])
            i += 4
        elif tag == "s":
            value, i = string(i)
            args.append(value)
        else:
            return
    yield address, args


class VRChatListener:

    PREFIX = "/avatar/parameters/"

    def __init__(self, engine, port: int):
        self.engine = engine
        self.gestures = {}
        self.last_sent = {}
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", port))
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                data, _ = self.sock.recvfrom(65535)
                messages = list(osc_parse(data))
            except (OSError, ValueError, struct.error):
                continue
            for address, args in messages:
                if address.startswith(self.PREFIX) and args:
                    self._param(address[len(self.PREFIX):], args[0])

    def _param(self, name: str, value):
        kind = None
        if name == "Voice" and isinstance(value, float) and value > 0.1:
            kind = "voice"
        elif name in ("GestureLeft", "GestureRight"):
            if value != 0 and self.gestures.get(name, value) != value:
                kind = "gesture"
            self.gestures[name] = value
        elif name == "VelocityMagnitude" and isinstance(value, float) and value > 1.0:
            kind = "move"
        if kind:
            now = time.time()
            if self.last_sent.get(kind) != int(now):
                self.last_sent[kind] = int(now)
                self.engine.note_vr(now, kind)


class ChestStrap:

    SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
    MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
    BATTERY = "00002a19-0000-1000-8000-00805f9b34fb"
    FRESH = 5
    SPIKE = 0.25

    def __init__(self):
        self.lock = threading.Lock()
        self.enabled = False
        self.name = None
        self.status = "off"
        self.bpm = None
        self.at = None
        self.battery = None
        self.window = deque(maxlen=10)
        self.samples = []
        self.started = False

    def set_enabled(self, on: bool):
        self.enabled = on
        if on and not self.started:
            if importlib.util.find_spec("bleak") is None:
                self.status = "bleak not installed"
                return
            self.started = True
            threading.Thread(target=lambda: asyncio.run(self._loop()), daemon=True).start()
        if not on:
            self.status = "off"

    def latest(self, now: float) -> int | None:
        with self.lock:
            return self.bpm if self.at and now - self.at < self.FRESH else None

    def take(self) -> list:
        with self.lock:
            samples, self.samples = self.samples, []
            return samples

    def _on_data(self, _, data: bytearray):
        data = bytes(data)
        flags = data[0]
        bpm, i = (int.from_bytes(data[1:3], "little"), 3) if flags & 1 else (data[1], 2)
        if flags & 8:
            i += 2
        rr = [int.from_bytes(data[j:j + 2], "little") / 1024 for j in range(i, len(data) - 1, 2)] if flags & 16 else []
        contact = (flags >> 1) & 3
        if contact == 2 or not 30 <= bpm <= 230:
            return
        self.window.append(bpm)
        mid = median(self.window)
        if len(self.window) >= 5 and abs(bpm - mid) > self.SPIKE * mid:
            return
        now = time.time()
        with self.lock:
            self.bpm, self.at = bpm, now
            self.samples.append((now, bpm, rr))
            del self.samples[:-600]

    async def _loop(self):
        from bleak import BleakClient, BleakScanner
        while True:
            if not self.enabled:
                await asyncio.sleep(2)
                continue
            self.status = "searching"
            try:
                device = await BleakScanner.find_device_by_filter(
                    lambda d, adv: self.SERVICE in adv.service_uuids, timeout=10)
                if device is None:
                    await asyncio.sleep(5)
                    continue
                async with BleakClient(device, timeout=20) as client:
                    self.name = device.name or device.address
                    self.status = "connected"
                    log(f"chest strap connected: {self.name}")
                    await client.start_notify(self.MEASUREMENT, self._on_data)
                    last_battery = 0.0
                    while client.is_connected and self.enabled:
                        if time.monotonic() - last_battery > 300:
                            with suppress(Exception):
                                self.battery = (await client.read_gatt_char(self.BATTERY))[0]
                            last_battery = time.monotonic()
                        await asyncio.sleep(1)
                    if client.is_connected:
                        with suppress(Exception):
                            await asyncio.wait_for(client.stop_notify(self.MEASUREMENT), 5)
                log(f"chest strap disconnected: {self.name}")
            except Exception as e:
                self.status = f"not connected ({e.__class__.__name__})"
            self.name, self.battery = None, None
            self.window.clear()
            await asyncio.sleep(3)


class Engine:

    def __init__(self, record: bool, verbose: bool):
        self.lock = threading.Lock()
        self.clf = Classifier()
        self.osc = OscSender()
        self.settings = load_settings()
        self.files = {} if record else None
        self.verbose = verbose
        self.out = self.clf.output(time.time())
        self.last_data = None
        self.battery = None
        self.client = None
        self.history = deque(maxlen=50)
        self.vr_last = None
        self.vr_error = None
        self.strap = ChestStrap()

    def note_vr(self, t: float, kind: str):
        with self.lock:
            self.clf.note_vr(t, kind)
            self.vr_last = t
            if self.files is not None and self.clf.session in self.files:
                with open(self.files[self.clf.session], "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "vr", "t": round(t, 2), "kind": kind}) + "\n")

    def ingest(self, batch: dict):
        with self.lock:
            client = client_label(batch)
            if client != self.client:
                self.client = client
                log(self.client)
            if self.files is not None:
                record(batch, self.files)
            for ep in self.clf.ingest(batch):
                if self.verbose:
                    log(fmt_epoch(ep))
            self.last_data = time.time()
            if batch.get("battery") is not None:
                self.battery = batch["battery"]

    def tick(self) -> dict:
        samples = self.strap.take()
        strap_bpm = self.strap.latest(time.time())
        with self.lock:
            if samples and self.clf.session is not None and not self.clf.stopped:
                hr = [[round(t, 2), bpm] for t, bpm, _ in samples]
                self.clf.add_strap(hr)
                if self.files is not None and self.clf.session in self.files:
                    rr = [[round(t, 2), [round(x, 4) for x in rr]] for t, _, rr in samples if rr]
                    with open(self.files[self.clf.session], "a", encoding="utf-8") as f:
                        f.write(json.dumps({"type": "strap", "hr": hr, "rr": rr}, separators=(",", ":")) + "\n")
            out = self.clf.output(time.time())
            if strap_bpm:
                out["heartRate"] = strap_bpm
            if out["state"] != self.out["state"]:
                log(f"state -> {out['state']}")
                self.history.appendleft((time.time(), out["state"]))
            self.out = out
            settings = dict(self.settings)
            battery = self.battery
        self.osc.update(out, settings, battery)
        return out

    def upload_interval(self) -> int:
        with self.lock:
            key = "uploadAsleep" if self.clf.output(time.time())["asleep"] else "uploadAwake"
            return max(1, min(60, int(self.settings[key])))

    def reply(self) -> dict:
        with self.lock:
            out = self.clf.output(time.time())
        return {"interval": self.upload_interval(), "state": out["state"],
                "label": STATE_LOOK[out["state"]][0], "confidence": out["confidence"]}

    def update_settings(self, **changes):
        with self.lock:
            self.settings.update(changes)
            save_settings(self.settings)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _reply(self, status: int, body: bytes = b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self._reply(200, json.dumps({"app": "SleepOSC", "name": socket.gethostname().split(".")[0]}).encode())
        self._reply(404)

    def do_POST(self):
        if self.path != "/v1/ingest":
            return self._reply(404)
        try:
            batch = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        except ValueError:
            return self._reply(400)
        if not isinstance(batch, dict):
            return self._reply(400)
        self.server.engine.ingest(batch)
        self._reply(200, json.dumps(self.server.engine.reply()).encode())


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "<this machine's IP>"


class Firewall:

    SETUP = """
$p = '{program}'
$rules = Get-NetFirewallApplicationFilter | Where-Object {{ $_.Program -eq $p }} | Get-NetFirewallRule
$here = Get-NetConnectionProfile | ForEach-Object {{ $_.NetworkCategory.ToString() -replace 'DomainAuthenticated', 'Domain' }}
"""
    CHECK = SETUP + """
$off = Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object {{ $_.Enabled.ToString() -eq 'False' }} | ForEach-Object {{ $_.Name }}
$on = $rules | Where-Object {{ $_.Direction -eq 'Inbound' -and $_.Enabled -eq 'True' }}
foreach ($n in $here | Where-Object {{ $_ -notin $off }}) {{
  $match = $on | Where-Object {{ $_.Profile -eq 'Any' -or $_.Profile.ToString() -match $n }}
  if (($match | Where-Object {{ $_.Action -eq 'Block' }}) -or -not ($match | Where-Object {{ $_.Action -eq 'Allow' }})) {{ 'blocked'; exit }}
}}
'ok'
"""
    ALLOW = SETUP + """
$rules | Remove-NetFirewallRule
$profiles = @('Private') + $here | Select-Object -Unique
New-NetFirewallRule -DisplayName 'SleepOSC' -Direction Inbound -Program $p -Action Allow -Profile $profiles
$name = 'SleepOSC (watch, TCP {port})'
Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $name -Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile $profiles
"""

    def __init__(self, port: int):
        self.port = port
        self.blocked = False
        self.active = sys.platform == "win32" and getattr(sys, "frozen", False)
        if self.active:
            threading.Thread(target=self.check, daemon=True).start()

    def script(self, template: str) -> str:
        return template.format(program=sys.executable.replace("'", "''"), port=self.port)

    def check(self):
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", self.script(self.CHECK)],
                                 capture_output=True, text=True, timeout=60,
                                 creationflags=subprocess.CREATE_NO_WINDOW).stdout
        except (OSError, subprocess.SubprocessError):
            return
        self.blocked = "blocked" in out
        if self.blocked:
            log("Windows Firewall is blocking the watch")

    def allow(self):
        encoded = base64.b64encode(self.script(self.ALLOW).encode("utf-16-le")).decode()
        ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe",
                                            f"-NoProfile -NonInteractive -EncodedCommand {encoded}", None, 0)

        def recheck():
            for _ in range(10):
                time.sleep(3)
                self.check()
                if not self.blocked:
                    return
        threading.Thread(target=recheck, daemon=True).start()


class Announcer:

    SERVICE = "_sleeposc._tcp.local."

    def __init__(self, port: int):
        self.port = port
        self.name = socket.gethostname().split(".")[0]
        self.ip = lan_ip()
        if sys.platform == "darwin":
            self.zc, self.proc = None, self._dns_sd()
        else:
            from zeroconf import ServiceInfo, Zeroconf
            self.zc = Zeroconf()
            self.info = self._info(ServiceInfo)
            self.zc.register_service(self.info, allow_name_change=True)
        threading.Thread(target=self._watch_ip, daemon=True).start()

    def _txt(self) -> dict:
        return {"app": "SleepOSC", "name": self.name, "url": f"http://{self.ip}:{self.port}"}

    def _dns_sd(self):
        txt = [f"{k}={v}" for k, v in self._txt().items()]
        return subprocess.Popen(["dns-sd", "-R", self.name, "_sleeposc._tcp", "local", str(self.port), *txt],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _info(self, ServiceInfo):
        return ServiceInfo(
            self.SERVICE, f"{self.name}.{self.SERVICE}",
            addresses=[socket.inet_aton(self.ip)], port=self.port,
            server=f"sleeposc-{self.name}.local.",
            properties=self._txt(),
        )

    def _watch_ip(self):
        while True:
            time.sleep(60)
            ip = lan_ip()
            if ip == self.ip:
                continue
            self.ip = ip
            if self.zc:
                from zeroconf import ServiceInfo
                self.info = self._info(ServiceInfo)
                self.zc.update_service(self.info)
            else:
                self.proc.terminate()
                self.proc = self._dns_sd()
            log(f"address changed: http://{ip}:{self.port}")

    def close(self):
        if self.zc:
            self.zc.unregister_service(self.info)
            self.zc.close()
        else:
            self.proc.terminate()


STATE_LOOK = {
    DREAMING: ("Dreaming", "#d0508a"),
    ASLEEP: ("Asleep", "#7c5cff"),
    RESTING: ("Falling asleep", "#3b82f6"),
    AWAKE: ("Awake", "#2f9e5f"),
    UNKNOWN: ("No data", "#8a8a93"),
}


def run_window(engine: Engine, watch_url: str, firewall: Firewall):
    from PySide6.QtCore import QEvent, Qt, QTimer
    from PySide6.QtGui import QAction, QFont, QGuiApplication, QIcon
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import (QApplication, QCheckBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
                                   QLineEdit, QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton,
                                   QSpinBox, QStyle, QSystemTrayIcon, QVBoxLayout, QWidget)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("SleepOSC")
    if hasattr(sys, "_MEIPASS"):
        app.setWindowIcon(QIcon(str(Path(sys._MEIPASS) / "icon.png")))

    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        icon = app.windowIcon()
        tray = QSystemTrayIcon(icon if not icon.isNull() else app.style().standardIcon(QStyle.SP_ComputerIcon))
        tray.setToolTip("SleepOSC")
    class Window(QWidget):
        quitting = False
        told_tray = False

        def to_tray(self):
            self.hide()
            if not self.told_tray:
                self.told_tray = True
                tray.showMessage("SleepOSC", "Running in the tray. Right-click to quit.",
                                 QSystemTrayIcon.Information, 4000)

        def closeEvent(self, event):
            if tray and not self.quitting and engine.settings["closeToTray"]:
                event.ignore()
                self.to_tray()
            else:
                event.accept()
                app.quit()

        def changeEvent(self, event):
            super().changeEvent(event)
            if (event.type() == QEvent.WindowStateChange and self.isMinimized()
                    and tray and engine.settings["minimizeToTray"]):
                QTimer.singleShot(0, self.to_tray)

    window = Window()
    if tray:
        app.setQuitOnLastWindowClosed(False)

    def show_window():
        window.showNormal()
        window.raise_()
        window.activateWindow()

    def quit_app():
        window.quitting = True
        app.quit()

    def on_tray_click(reason):
        if reason != QSystemTrayIcon.Trigger:
            return
        if window.isVisible() and not window.isMinimized():
            window.hide()
        else:
            show_window()

    if tray:
        menu = QMenu()
        show_action = QAction("Show", menu)
        show_action.triggered.connect(show_window)
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(quit_app)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(on_tray_click)
        tray.show()

    instance = QLocalServer(window)
    if not instance.listen(INSTANCE):
        QLocalServer.removeServer(INSTANCE)
        instance.listen(INSTANCE)

    def on_second_launch():
        conn = instance.nextPendingConnection()
        if conn:
            conn.readyRead.connect(conn.readAll)
            conn.disconnected.connect(conn.deleteLater)
        show_window()

    instance.newConnection.connect(on_second_launch)
    window.setWindowTitle("SleepOSC")
    window.setMinimumWidth(440)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)

    def line():
        rule = QFrame()
        rule.setFrameShape(QFrame.HLine)
        rule.setFrameShadow(QFrame.Sunken)
        return rule

    def muted(text=""):
        label = QLabel(text)
        label.setStyleSheet("color: palette(placeholder-text);")
        return label

    vitals = QHBoxLayout()
    heart = QLabel("♥")
    heart.setStyleSheet("color: #e5484d; font-size: 26px;")
    hr_label = QLabel("--")
    hr_font = QFont()
    hr_font.setPointSize(36)
    hr_font.setBold(True)
    hr_label.setFont(hr_font)
    state_label = QLabel("No data")
    state_label.setStyleSheet("font-size: 17px; font-weight: 600;")
    vitals.addWidget(heart, 0, Qt.AlignBottom)
    vitals.addWidget(hr_label, 0, Qt.AlignBottom)
    vitals.addStretch()
    vitals.addWidget(state_label, 0, Qt.AlignVCenter)
    layout.addLayout(vitals)

    confidence = QProgressBar()
    confidence.setRange(0, 1000)
    confidence.setTextVisible(False)
    confidence.setFixedHeight(8)
    layout.addWidget(confidence)
    info = muted("Waiting for watch")
    info.setWordWrap(True)
    layout.addWidget(info)
    blocked = QWidget()
    blocked_row = QHBoxLayout(blocked)
    blocked_row.setContentsMargins(0, 0, 0, 0)
    blocked_label = QLabel("Windows Firewall is blocking the watch")
    blocked_label.setStyleSheet("color: #e5484d; font-weight: 600;")
    allow = QPushButton("Allow")
    allow.clicked.connect(firewall.allow)
    blocked_row.addWidget(blocked_label)
    blocked_row.addStretch()
    blocked_row.addWidget(allow)
    blocked.setVisible(False)
    layout.addWidget(blocked)
    layout.addWidget(line())

    s = engine.settings
    form = QFormLayout()
    form.setLabelAlignment(Qt.AlignLeft)

    address_row = QHBoxLayout()
    address = QLineEdit(watch_url)
    address.setReadOnly(True)
    copy = QPushButton("Copy")
    copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(watch_url))
    address_row.addWidget(address)
    address_row.addWidget(copy)
    form.addRow("Address", address_row)

    strap_on = QCheckBox("Chest strap")
    strap_on.setChecked(bool(s["chestStrap"]))
    strap_status = muted("")

    def strap_toggled(on):
        engine.strap.set_enabled(on)
        engine.update_settings(chestStrap=on)

    strap_on.toggled.connect(strap_toggled)
    form.addRow(strap_on, strap_status)

    if tray:
        tray_row = QHBoxLayout()
        close_tray = QCheckBox("Close to tray")
        close_tray.setChecked(bool(s["closeToTray"]))
        close_tray.toggled.connect(lambda on: engine.update_settings(closeToTray=on))
        min_tray = QCheckBox("Minimize to tray")
        min_tray.setChecked(bool(s["minimizeToTray"]))
        min_tray.toggled.connect(lambda on: engine.update_settings(minimizeToTray=on))
        tray_row.addWidget(close_tray)
        tray_row.addWidget(min_tray)
        tray_row.addStretch()
        form.addRow("Tray", tray_row)

    osc_row = QHBoxLayout()
    osc_host = QLineEdit(s["oscHost"])
    osc_port = QSpinBox()
    osc_port.setRange(1, 65535)
    osc_port.setValue(int(s["oscPort"]))
    osc_row.addWidget(osc_host)
    osc_row.addWidget(osc_port)
    form.addRow("OSC", osc_row)

    chat_on = QCheckBox("Chatbox")
    chat_on.setChecked(bool(s["chatbox"]))
    chat_text = QLineEdit(s["chatboxText"])
    form.addRow(chat_on, chat_text)
    hint = muted("{heart} {hr} {state} {time} {date} {tz} {iso} {media} {progress} {bar} {lyric} {watch} {headset}"
                 "   {bar:20} = longer bar   {name:small} = small text"
                 "   \\n = new line")
    hint.setWordWrap(True)
    form.addRow("", hint)

    presets = QListWidget()
    presets.setFixedHeight(112)
    presets.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    syncing = False

    def fill_presets():
        nonlocal syncing
        syncing = True
        presets.clear()
        for text in engine.settings["chatboxPresets"]:
            item = QListWidgetItem(text)
            item.setToolTip(text.replace("\\n", "\n"))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if text == chat_text.text() else Qt.Unchecked)
            presets.addItem(item)
        syncing = False

    def preset_ticked(item):
        if syncing:
            return
        if item.checkState() == Qt.Checked:
            chat_text.setText(item.text())
        elif item.text() == chat_text.text():
            item.setCheckState(Qt.Checked)

    def sync_presets(text):
        nonlocal syncing
        syncing = True
        for i in range(presets.count()):
            item = presets.item(i)
            item.setCheckState(Qt.Checked if item.text() == text else Qt.Unchecked)
        syncing = False

    def save_preset():
        text = chat_text.text()
        if text.strip() and text not in engine.settings["chatboxPresets"]:
            engine.update_settings(chatboxPresets=engine.settings["chatboxPresets"] + [text])
            fill_presets()

    def remove_preset():
        item = presets.currentItem()
        if item:
            engine.update_settings(chatboxPresets=[t for t in engine.settings["chatboxPresets"] if t != item.text()])
            fill_presets()

    presets.itemChanged.connect(preset_ticked)
    chat_text.textChanged.connect(sync_presets)
    fill_presets()
    preset_buttons = QVBoxLayout()
    preset_save = QPushButton("Save")
    preset_save.setToolTip("Save the template")
    preset_save.clicked.connect(save_preset)
    preset_remove = QPushButton("Remove")
    preset_remove.setToolTip("Remove the selected template")
    preset_remove.clicked.connect(remove_preset)
    preset_buttons.addWidget(preset_save)
    preset_buttons.addWidget(preset_remove)
    preset_buttons.addStretch()
    preset_row = QHBoxLayout()
    preset_row.addWidget(presets, 1)
    preset_row.addLayout(preset_buttons)
    form.addRow("Presets", preset_row)

    chat_refresh = QSpinBox()
    chat_refresh.setRange(math.ceil(CHATBOX_MIN_GAP), 60)
    chat_refresh.setSuffix(" s")
    chat_refresh.setValue(int(s["chatboxRefresh"]))
    form.addRow("Refresh", chat_refresh)

    say_row = QHBoxLayout()
    say_text = QLineEdit()
    say_text.setPlaceholderText("Show once in the chatbox")
    say_text.setMaxLength(144)
    say_for = QSpinBox()
    say_for.setRange(math.ceil(CHATBOX_MIN_GAP), 300)
    say_for.setSuffix(" s")
    say_for.setValue(int(s["sayFor"]))
    say_for.setMaximumWidth(90)
    say_send = QPushButton("Send")
    say_row.addWidget(say_text, 1)
    say_row.addWidget(say_for)
    say_row.addWidget(say_send)
    form.addRow("Say", say_row)

    def say():
        if say_text.text().strip():
            engine.osc.say(say_text.text(), say_for.value())
            say_text.clear()

    say_text.returnPressed.connect(say)
    say_send.clicked.connect(say)
    chat_preview = QLabel()
    chat_preview.setTextFormat(Qt.PlainText)
    chat_preview.setWordWrap(True)
    chat_preview.setAlignment(Qt.AlignCenter)
    chat_preview.setStyleSheet("background: rgba(18, 18, 22, 0.92); color: white; font-size: 14px;"
                               "border-radius: 12px; padding: 8px 14px;")
    chat_none = muted("nothing")
    preview_row = QHBoxLayout()
    preview_row.addWidget(chat_preview)
    preview_row.addWidget(chat_none)
    preview_row.addStretch()
    form.addRow("Showing", preview_row)
    layout.addLayout(form)

    def save(*_):
        engine.update_settings(oscHost=osc_host.text().strip() or "127.0.0.1", oscPort=osc_port.value(),
                               chatbox=chat_on.isChecked(), chatboxText=chat_text.text(),
                               chatboxRefresh=chat_refresh.value(), sayFor=say_for.value())

    osc_host.editingFinished.connect(save)
    osc_port.valueChanged.connect(save)
    chat_on.toggled.connect(save)
    chat_text.textChanged.connect(save)
    chat_refresh.valueChanged.connect(save)
    say_for.valueChanged.connect(save)

    layout.addWidget(line())
    history = QListWidget()
    history.setFixedHeight(120)
    layout.addWidget(history)

    def refresh():
        out = engine.tick()
        with engine.lock:
            last_data, battery, items = engine.last_data, engine.battery, list(engine.history)
        label, color = STATE_LOOK[out["state"]]
        if tray:
            tray.setToolTip(f"SleepOSC · {label}" + (f" · {out['heartRate']} bpm" if out["heartRate"] else ""))
        hr_label.setText(str(out["heartRate"]) if out["heartRate"] else "--")
        state_label.setText(label)
        state_label.setStyleSheet(f"font-size: 17px; font-weight: 600; color: {color};")
        confidence.setValue(int(out["confidence"] * 1000))
        parts = ["Waiting for watch" if last_data is None else f"Last data {int(time.time() - last_data)} s ago"]
        if battery is not None:
            parts.append(f"Battery {battery:.0%}")
        if engine.osc.error:
            parts.append(f"OSC error: {engine.osc.error}")
        if engine.vr_error:
            parts.append(f"Not reading VRChat ({engine.vr_error})")
        elif engine.vr_last and time.time() - engine.vr_last < 15:
            parts.append("VRChat activity")
        info.setText("  ·  ".join(parts))
        strap = engine.strap
        if strap.name:
            bpm = strap.latest(time.time())
            strap_status.setText("  ·  ".join(x for x in (
                strap.name, f"{bpm} bpm" if bpm else "no signal",
                f"battery {strap.battery}%" if strap.battery is not None else "") if x))
        else:
            strap_status.setText(strap.status)
        chat_preview.setText(engine.osc.chat)
        chat_preview.setVisible(bool(engine.osc.chat))
        chat_none.setVisible(not engine.osc.chat)
        blocked.setVisible(firewall.blocked)
        rows = [f"{time.strftime('%H:%M', time.localtime(t))}    {STATE_LOOK[st][0]}" for t, st in items]
        if [history.item(i).text() for i in range(history.count())] != rows:
            history.clear()
            history.addItems(rows)

    timer = QTimer(window)
    timer.timeout.connect(refresh)
    timer.start(500)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    refresh()
    window.show()
    if os.environ.get("SLEEPOSC_SCREENSHOT"):
        QTimer.singleShot(4000, lambda: (window.grab().save(os.environ["SLEEPOSC_SCREENSHOT"]), app.quit()))
    app.exec()


def log(msg: str):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def fmt_epoch(ep: dict) -> str:
    clock = time.strftime("%H:%M:%S", time.localtime(ep["t"]))
    if ep["cls"] == "missing":
        return f"{clock} missing  {ep['state']}"
    hr = f"{ep['hr']:5.1f}" if ep["hr"] else "    -"
    base = f"{ep['baseline']:5.1f}" if ep["baseline"] else "    -"
    return (f"{clock} {ep['cls']:<7} mv {ep['moving']:2d} act {ep['act']:.4f} pos {ep['posture']:5.1f}° "
            f"hr {hr}/{base} still {ep['stillMin']:5.1f}m conf {ep['conf']:.2f} {ep['state']}"
            + (f"  [VRChat: {ep['vr']}]" if ep.get("vr") else ""))


def client_label(batch: dict) -> str:
    c = batch.get("client")
    if not c:
        return "unversioned watch app"
    return f"watch app {c.get('version')} ({c.get('build')}), watchOS {c.get('os')}, {c.get('model')}"


def record(batch: dict, files: dict):
    session = str(batch.get("session", "unknown"))
    if session not in files:
        RECORD_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(batch.get("sentAt") or time.time()))
        files[session] = RECORD_DIR / f"{stamp}-{session[:8]}.jsonl"
    with open(files[session], "a", encoding="utf-8") as f:
        f.write(json.dumps(batch, separators=(",", ":")) + "\n")


class Server(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def port_in_use(e: OSError) -> bool:
    return isinstance(e, PermissionError) or e.errno in (48, 98, 10048)


def fail(message: str, headless: bool):
    log(message)
    if not headless:
        with suppress(ImportError):
            from PySide6.QtWidgets import QApplication, QMessageBox
            app = QApplication.instance() or QApplication(sys.argv)
            QMessageBox.critical(None, "SleepOSC", message)
    sys.exit(1)


INSTANCE = "SleepOSC-window"


def show_running_copy() -> bool:
    from PySide6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE)
    if not sock.waitForConnected(500):
        return False
    sock.write(b"show")
    sock.waitForBytesWritten(500)
    sock.disconnectFromServer()
    return True


def run(args):
    if not args.headless:
        try:
            from PySide6.QtWidgets import QApplication
            QApplication(sys.argv)
            if show_running_copy():
                return
        except ImportError:
            pass
    engine = Engine(record=not args.no_record, verbose=args.verbose)
    try:
        server = Server(("0.0.0.0", args.port), Handler)
    except OSError as e:
        fail(f"Port {args.port} is already in use" if port_in_use(e)
             else f"Can't listen on port {args.port}: {e}", args.headless)
    server.daemon_threads = True
    server.engine = engine
    threading.Thread(target=server.serve_forever, daemon=True).start()
    firewall = Firewall(args.port)
    watch_url = f"http://{lan_ip()}:{args.port}"
    log(f"watch URL: {watch_url}")
    try:
        announcer = Announcer(args.port)
        atexit.register(announcer.close)
        log(f"announced as {announcer.name}")
    except ImportError:
        log("zeroconf not installed; not announcing")
    except OSError as e:
        log(f"not announcing: {e}")
    engine.strap.set_enabled(bool(engine.settings["chestStrap"]))
    vr_port = int(engine.settings["vrchatPort"])
    if vr_port:
        try:
            VRChatListener(engine, vr_port)
            log(f"reading VRChat's OSC output on port {vr_port}")
        except OSError as e:
            engine.vr_error = f"port {vr_port} is in use" if port_in_use(e) else str(e)
            log(f"not reading VRChat: {engine.vr_error}")

    if not args.headless:
        try:
            return run_window(engine, watch_url, firewall)
        except ImportError:
            log("PySide6 not installed; running headless")
    while True:
        engine.tick()
        time.sleep(0.5)


def summarize(batches: list[dict]):
    seconds = sorted({int(r[0]) for b in batches for r in b.get("motion", ())})
    hr = sorted(h[0] for b in batches for h in b.get("hr", ()))
    if not seconds:
        print("no motion data")
        return
    span = seconds[-1] - seconds[0] + 1
    gaps = sorted((b - a for a, b in zip(seconds, seconds[1:]) if b - a > 5), reverse=True)
    print(f"client    {'; '.join(dict.fromkeys(client_label(b) for b in batches))}")
    print(f"span      {span / 3600:.2f} h, {len(batches)} batches")
    print(f"motion    {len(seconds) / span:.1%} of seconds covered; gaps >5 s: {len(gaps)}"
          + (f", longest {gaps[0] / 60:.1f} min" if gaps else ""))
    if len(hr) > 1:
        intervals = [b - a for a, b in zip(hr, hr[1:])]
        print(f"heart     {len(hr)} samples, median interval {median(intervals):.1f} s, "
              f"longest {max(intervals) / 60:.1f} min")
    battery = [(b["sentAt"], b["battery"]) for b in batches if b.get("battery") is not None]
    if len(battery) > 1 and battery[-1][0] > battery[0][0]:
        (t0, b0), (t1, b1) = battery[0], battery[-1]
        print(f"battery   {b0:.0%} -> {b1:.0%}, {(b0 - b1) / ((t1 - t0) / 3600):.1%}/h")
    print()


def replay(args):
    with open(args.replay, encoding="utf-8") as f:
        lines = [json.loads(line) for line in f if line.strip()]
    batches = [b for b in lines if b.get("type") not in ("vr", "strap")]
    summarize(batches)
    vr = sum(1 for b in lines if b.get("type") == "vr")
    strap = sum(len(b["hr"]) for b in lines if b.get("type") == "strap")
    if vr:
        print(f"vrchat    {vr} activity events")
    if strap:
        print(f"strap     {strap} chest strap readings")
    if vr or strap:
        print()
    clf, epochs = Classifier(), []
    for b in lines:
        if b.get("type") == "vr":
            clf.note_vr(b["t"], b["kind"])
        elif b.get("type") == "strap":
            clf.add_strap(b["hr"])
        else:
            epochs += clf.ingest(b)
    last = None
    for ep in epochs:
        if args.verbose:
            print(fmt_epoch(ep))
        elif ep["state"] != last:
            print(f"{time.strftime('%H:%M:%S', time.localtime(ep['t']))} -> {ep['state']}")
        last = ep["state"]
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, ["t", "cls", "moving", "act", "posture", "hr", "baseline", "stillMin", "conf", "state", "vr"])
            w.writeheader()
            w.writerows(epochs)


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="SleepOSC")
    ap.add_argument("--port", type=int, default=8787, help="port the watch posts to")
    ap.add_argument("--headless", action="store_true", help="no window; log to the console only")
    ap.add_argument("--no-record", action="store_true", help=f"don't save batches to {RECORD_DIR}")
    ap.add_argument("--replay", type=Path, help="re-run the classifier over a recorded .jsonl night")
    ap.add_argument("--csv", type=Path, help="with --replay: write per-epoch features to CSV")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every 30-s epoch")
    args = ap.parse_args()
    with suppress(KeyboardInterrupt):
        if args.replay:
            replay(args)
        else:
            run(args)


if __name__ == "__main__":
    main()

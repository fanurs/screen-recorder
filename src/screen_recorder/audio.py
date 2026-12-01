"""Capture each selected endpoint to timestamped PCM; align and mix once on Stop."""
from __future__ import annotations

import math
import tempfile
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import wasapi
from .encoder import render_wav


@dataclass(frozen=True)
class Meter:
    device: str = ""
    peak: float = 0.0
    error: str = ""


def _peak(data: bytes, codec: str) -> float:
    if codec == "pcm_f32le":
        values = np.frombuffer(data, dtype="<f4")
        return min(1.0, float(np.max(np.abs(values))))
    if codec == "pcm_u8":
        values = np.frombuffer(data, dtype="u1").astype("i2") - 128
        return float(np.max(np.abs(values))) / 128
    # The most significant 16 bits suffice for the display, including packed 24-bit PCM.
    width = {"pcm_s16le": 2, "pcm_s24le": 3, "pcm_s32le": 4}[codec]
    octets = np.frombuffer(data, dtype="u1").reshape(-1, width)
    high = octets[:, -2:].copy().view("<i2").astype("i4")
    return float(np.max(np.abs(high))) / 32768


class AudioSource(threading.Thread):
    def __init__(self, session: AudioSession, loopback: bool):
        self.label = "Computer sound" if loopback else "Microphone"
        super().__init__(name=self.label, daemon=True)
        self.session = session
        self.loopback = loopback
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.device = ""
        self.error = ""
        self.peak = 0.0
        self.packets = 0
        self.timestamp_errors = 0
        self.path = session.directory / ("computer.nut" if loopback else "microphone.nut")

    def meter(self):
        with self.lock:
            value = Meter(self.device, self.peak, self.error)
            self.peak = 0.0
            return value

    def run(self) -> None:
        try:
            # Delay native library loading until audio is requested.
            import av

            with wasapi.open_endpoint(self.loopback) as (name, fmt, reader):
                with av.open(str(self.path), "w", format="nut") as container:
                    stream = container.add_stream(fmt.codec, rate=fmt.rate)
                    stream.codec_context.layout = fmt.layout
                    base = Fraction(1, fmt.rate)
                    stream.time_base = base
                    container.start_encoding()
                    with self.lock:
                        self.device = name
                    self.ready.set()
                    self._capture(av, container, stream, base, fmt, reader)
        except Exception as exc:
            with self.lock:
                self.error = f"{self.label}: {exc}"
        finally:
            self.ready.set()

    def _capture(self, av, container, stream, base, fmt, reader):
        anchor = None
        previous_pts = -1
        while not self.session.cancel.is_set():
            # Give WASAPI a little time to deliver the packet spanning Stop.
            stop = self.session.end_ticks
            block = reader.read()
            if block is None:
                if stop is not None and wasapi.qpc_ticks() > stop + wasapi.HUNDRED_NS // 10:
                    break
                self.session.cancel.wait(0.004)
                continue
            data, count, flags, position, ticks = block
            start = self.session.start_ticks
            if not count:
                continue
            if flags & wasapi.TIMESTAMP_ERROR:
                # Neither returned position is trustworthy. Continue the previous packet.
                if start is not None:
                    self.timestamp_errors += 1
                if anchor is None or flags & wasapi.DATA_DISCONTINUITY:
                    anchor = None
                    continue
                position, ticks = anchor
            anchor = (position + count, ticks + round(count * wasapi.HUNDRED_NS / fmt.rate))
            if start is None:
                continue
            pts = round((ticks - start) * fmt.rate / wasapi.HUNDRED_NS)
            # Trim pre-roll and reconcile small backward jumps without ever reversing PTS.
            skip = max(0, -pts, previous_pts + 1 - pts)
            if stop is not None:
                if ticks >= stop:
                    break
                count = min(count, math.ceil((stop - start) * fmt.rate / wasapi.HUNDRED_NS) - pts)
            if skip >= count:
                continue
            if data is None:
                fill = b"\x80" if fmt.codec == "pcm_u8" else b"\x00"
                data = fill * ((count - skip) * fmt.block_size)
                peak = 0.0
            else:
                data = data[skip * fmt.block_size:count * fmt.block_size]
                peak = _peak(data, fmt.codec)
            packet = av.Packet(data)
            packet.stream = stream
            packet.time_base = base
            packet.pts = packet.dts = pts + skip
            packet.duration = count - skip
            packet.is_keyframe = True
            container.mux(packet)
            previous_pts = pts + skip
            self.packets += 1
            with self.lock:
                self.peak = max(self.peak, peak)


class AudioSession:
    def __init__(self, computer: bool, microphone: bool):
        self.directory = Path(tempfile.mkdtemp(prefix="screenrec-audio-"))
        self.start_ticks: int | None = None
        self.end_ticks: int | None = None
        self.cancel = threading.Event()
        self.sources = [AudioSource(self, loopback) for enabled, loopback in
                        ((computer, True), (microphone, False)) if enabled]

    def prepare(self):
        for source in self.sources:
            source.start()
        deadline = time.monotonic() + 10
        for source in self.sources:
            if not source.ready.wait(max(0.0, deadline - time.monotonic())):
                raise RuntimeError(f"{source.label} did not start")
            if source.error:
                raise RuntimeError(source.error)

    def abort(self):
        self.cancel.set()
        for source in self.sources:
            if source.ident is not None:
                source.join()
        self.cleanup()

    def finish(self, destination: Path, samples: int) -> list[str]:
        for source in self.sources:
            source.join()
        issues = [s.error for s in self.sources if s.error]
        if any(s.timestamp_errors for s in self.sources):
            issues.append("Windows reported unreliable timing for some audio packets.")
        paths = [s.path for s in self.sources if s.packets]
        if not paths and issues:
            raise RuntimeError("\n".join(issues))
        render_wav(paths, destination, samples)
        self.cleanup()
        return issues

    def cleanup(self):
        for source in self.sources:
            source.path.unlink(missing_ok=True)
        self.directory.rmdir()

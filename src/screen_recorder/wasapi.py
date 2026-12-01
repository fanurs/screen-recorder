"""Read timestamped packets from the Windows default WASAPI endpoints.

COM objects and their buffers belong to the capture thread that opened them.
The vtable slots below follow the Windows SDK's mmdeviceapi.h and audioclient.h.
"""
from __future__ import annotations

import ctypes as C
import struct
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache

P = C.c_void_p
UINT = C.c_uint32
UINT64 = C.c_uint64
HUNDRED_NS = 10_000_000
DATA_DISCONTINUITY, SILENT, TIMESTAMP_ERROR = 1, 2, 4


class Guid(C.Structure):
    _fields_ = [("bytes", C.c_ubyte * 16)]

    @classmethod
    def parse(cls, value: str) -> Guid:
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


def _check(hr: int, action: str) -> None:
    if hr < 0:
        raise OSError(f"{action} failed (Windows error 0x{hr & 0xffffffff:08X})")


def _method(obj, slot, result, *types):
    table = C.cast(obj, C.POINTER(C.POINTER(P))).contents
    return C.WINFUNCTYPE(result, P, *types)(table[slot])


def _call(obj, slot, action, types, *args):
    hr = _method(obj, slot, C.c_int32, *types)(obj, *args)
    _check(hr, action)
    return hr


def _release(obj):
    _method(obj, 2, UINT)(obj)


@lru_cache(maxsize=1)
def _qpc_frequency() -> int:
    frequency = C.c_int64()
    C.windll.kernel32.QueryPerformanceFrequency(C.byref(frequency))
    return frequency.value


def qpc_ticks() -> int:
    """WASAPI reports QPC positions converted to units of 100 ns."""
    counter = C.c_int64()
    C.windll.kernel32.QueryPerformanceCounter(C.byref(counter))
    return counter.value * HUNDRED_NS // _qpc_frequency()


class _PropertyKey(C.Structure):
    _fields_ = [("fmtid", Guid), ("pid", UINT)]


class _PropVariant(C.Structure):
    _fields_ = [("vt", C.c_uint16), ("reserved", C.c_uint16 * 3),
                ("value", P), ("extra", P)]


def _device_name(device, stack):
    store = P()
    _call(device, 4, "OpenPropertyStore", [UINT, C.POINTER(P)], 0, C.byref(store))
    stack.callback(_release, store)
    key = _PropertyKey(Guid.parse("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)
    value = _PropVariant()
    _call(store, 5, "Get device name", [P, P], C.byref(key), C.byref(value))
    try:
        return C.wstring_at(value.value) if value.vt == 31 and value.value else "Default device"
    finally:
        C.windll.ole32.PropVariantClear(C.byref(value))


@dataclass(frozen=True)
class Format:
    rate: int
    channels: int
    block_size: int
    codec: str
    layout: str


def _format(ptr) -> Format:
    tag, channels, rate, _, block, bits, extra = struct.unpack(
        "<HHIIHHH", C.string_at(ptr, 18)
    )
    mask = 0
    if tag == 0xfffe and extra >= 22:
        _, mask, subtype = struct.unpack("<HI16s", C.string_at(ptr.value + 18, 22))
        if subtype == uuid.UUID("00000003-0000-0010-8000-00aa00389b71").bytes_le:
            tag = 3
        elif subtype == uuid.UUID("00000001-0000-0010-8000-00aa00389b71").bytes_le:
            tag = 1
    codecs = {(3, 32): "pcm_f32le", (1, 32): "pcm_s32le", (1, 24): "pcm_s24le",
              (1, 16): "pcm_s16le", (1, 8): "pcm_u8"}
    codec = codecs.get((tag, bits))
    if not codec or block != channels * (bits // 8) or not rate or not channels:
        raise ValueError(f"Unsupported endpoint format ({tag}, {channels} ch, {bits} bit)")
    layout = f"0x{mask:x}" if mask else f"{channels}c"
    return Format(rate, channels, block, codec, layout)


@contextmanager
def open_endpoint(loopback: bool):
    """Start a shared-mode render loopback or microphone. Never open exclusive mode."""
    ole = C.windll.ole32
    with ExitStack() as stack:
        _check(ole.CoInitializeEx(None, 0), "Initialize COM")
        stack.callback(ole.CoUninitialize)
        enum, device, client, fmt, capture = P(), P(), P(), P(), P()
        clsid = Guid.parse("bcde0395-e52f-467c-8e3d-c4579291692e")
        iid = Guid.parse("a95664d2-9614-4f35-a746-de8db63617e6")
        _check(ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(enum)),
               "Create audio device enumerator")
        stack.callback(_release, enum)
        _call(enum, 4, "Get default endpoint", [UINT, UINT, C.POINTER(P)],
              0 if loopback else 1, 1, C.byref(device))
        stack.callback(_release, device)
        name = _device_name(device, stack)
        iid = Guid.parse("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
        _call(device, 3, "Activate audio client", [P, UINT, P, C.POINTER(P)],
              C.byref(iid), 1, None, C.byref(client))
        stack.callback(_release, client)
        _call(client, 8, "GetMixFormat", [C.POINTER(P)], C.byref(fmt))
        stack.callback(ole.CoTaskMemFree, fmt)
        audio_format = _format(fmt)
        _call(client, 3, "Initialize shared audio",
              [UINT, UINT, C.c_int64, C.c_int64, P, P],
              0, 0x20000 if loopback else 0, HUNDRED_NS // 5, 0, fmt, None)
        iid = Guid.parse("c8adbd64-e71e-48a0-a4de-185c395cd317")
        _call(client, 14, "Get capture service", [P, C.POINTER(P)], C.byref(iid), C.byref(capture))
        stack.callback(_release, capture)
        _call(client, 10, "Start audio", [])
        stack.callback(_call, client, 11, "Stop audio", [])
        yield name, audio_format, PacketReader(capture, audio_format.block_size)


class PacketReader:
    def __init__(self, capture, block_size):
        self.capture = capture
        self.block_size = block_size
        self._get = _method(capture, 3, C.c_int32, C.POINTER(P), C.POINTER(UINT),
                            C.POINTER(UINT), C.POINTER(UINT64), C.POINTER(UINT64))
        self._release = _method(capture, 4, C.c_int32, UINT)

    def read(self):
        data, frames, flags, position, ticks = P(), UINT(), UINT(), UINT64(), UINT64()
        hr = self._get(self.capture, C.byref(data), C.byref(frames), C.byref(flags),
                       C.byref(position), C.byref(ticks))
        if hr == 0x08890001:  # AUDCLNT_S_BUFFER_EMPTY
            return None
        _check(hr, "Get audio packet")
        try:
            size = frames.value * self.block_size
            payload = None if flags.value & SILENT else C.string_at(data, size)
            return payload, frames.value, flags.value, position.value, ticks.value
        finally:
            _check(self._release(self.capture, frames), "Release audio packet")

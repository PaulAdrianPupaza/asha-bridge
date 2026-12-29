"""Audio: codificador G.722, búfer con control de deriva y captura del sonido de Windows."""

from __future__ import annotations

import math
import struct
import threading
from collections.abc import Callable
from typing import BinaryIO

import av
import numpy as np

RATE = 16000
FRAME_SAMPLES = 320  # 20 ms a 16 kHz
FRAME_BYTES = 160  # G.722 a 64 kbit/s


class G722Encoder:
    """20 ms de PCM mono s16 a 16 kHz -> 160 bytes de G.722."""

    def __init__(self) -> None:
        self._codec = av.codec.CodecContext.create("g722", "w")
        self._codec.sample_rate = RATE
        self._codec.layout = "mono"
        self._codec.format = "s16"
        self._codec.open()
        if self._codec.frame_size != FRAME_SAMPLES:
            raise RuntimeError(f"tamaño de trama G.722 inesperado: {self._codec.frame_size}")
        self._pts = 0

    def encode(self, pcm: np.ndarray) -> bytes:
        frame = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = RATE
        frame.pts = self._pts
        self._pts += FRAME_SAMPLES
        data = b"".join(bytes(p) for p in self._codec.encode(frame))
        if len(data) != FRAME_BYTES:
            raise RuntimeError(f"trama G.722 de {len(data)} bytes, se esperaban {FRAME_BYTES}")
        return data


class PcmBuffer:
    """Cola entre la captura y la radio.

    Windows y el audífono tienen relojes distintos: si se acumula demasiado audio se descarta lo
    más antiguo, y si falta se rellena con silencio (el loopback de Windows no entrega nada
    cuando no suena nada).
    """

    def __init__(self, target_ms: int = 60, max_ms: int = 200) -> None:
        self._target = RATE * target_ms // 1000
        self._max = RATE * max_ms // 1000
        self._data = np.zeros(0, dtype=np.int16)
        self._primed = False
        self._lock = threading.Lock()
        self.trims = 0

    def push(self, pcm: np.ndarray) -> None:
        with self._lock:
            self._data = np.concatenate((self._data, pcm))
            if len(self._data) > self._max:
                self._data = self._data[-self._target :]
                self.trims += 1

    def pull(self) -> np.ndarray:
        with self._lock:
            if not self._primed:
                if len(self._data) < self._target:
                    return np.zeros(FRAME_SAMPLES, dtype=np.int16)
                self._primed = True
            chunk, self._data = self._data[:FRAME_SAMPLES], self._data[FRAME_SAMPLES:]
            if len(chunk) < FRAME_SAMPLES:
                self._primed = False
                chunk = np.concatenate((chunk, np.zeros(FRAME_SAMPLES - len(chunk), np.int16)))
            return chunk

    def clear(self) -> None:
        with self._lock:
            self._data = np.zeros(0, dtype=np.int16)
            self._primed = False


class Downmixer:
    """PCM s16 intercalado, de cualquier frecuencia y número de canales -> mono a 16 kHz."""

    def __init__(self, rate: int, channels: int) -> None:
        self._rate = rate
        self._channels = channels
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        self._pts = 0

    def process(self, raw: bytes) -> np.ndarray:
        pcm = np.frombuffer(raw, dtype=np.int16).reshape(-1, self._channels)
        mono = pcm.astype(np.int32).mean(axis=1).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(mono.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = self._rate
        frame.pts = self._pts
        self._pts += len(mono)
        out = [f.to_ndarray().reshape(-1) for f in self._resampler.resample(frame)]
        return np.concatenate(out) if out else np.zeros(0, dtype=np.int16)


class ToneSource:
    """Tono de prueba suave (-20 dBFS)."""

    def __init__(self, freq: float = 440.0, dbfs: float = -20.0) -> None:
        self._step = 2 * math.pi * freq / RATE
        self._amp = 32767 * 10 ** (dbfs / 20)
        self._phase = 0.0

    def pull(self) -> np.ndarray:
        phases = self._phase + self._step * np.arange(FRAME_SAMPLES)
        self._phase = (self._phase + self._step * FRAME_SAMPLES) % (2 * math.pi)
        return (self._amp * np.sin(phases)).astype(np.int16)

    def clear(self) -> None:
        pass

    def close(self) -> None:
        pass


KIND_AUDIO, KIND_KEY = b"A", b"K"


def pack_message(kind: bytes, payload: bytes) -> bytes:
    """Mensaje de la tubería Windows -> Ubuntu: tipo (1), longitud (4) y contenido."""
    return struct.pack("<cI", kind, len(payload)) + payload


class PipeSource:
    """Recibe por una tubería el audio capturado en Windows y las teclas de volumen."""

    name = "Windows"

    def __init__(self, stream: BinaryIO, on_key: Callable[[str], None], on_end: Callable[[], None]) -> None:
        self._stream = stream
        self._on_key = on_key
        self._on_end = on_end
        self._buffer = PcmBuffer()
        threading.Thread(target=self._read, daemon=True).start()

    def _exactly(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self._stream.read(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def _read(self) -> None:
        try:
            while True:
                kind, size = struct.unpack("<cI", self._exactly(5))
                payload = self._exactly(size)
                if kind == KIND_AUDIO:
                    self._buffer.push(np.frombuffer(payload, dtype=np.int16))
                elif kind == KIND_KEY:
                    self._on_key(payload.decode("ascii", "replace"))
        except (EOFError, OSError):
            self._on_end()

    def pull(self) -> np.ndarray:
        return self._buffer.pull()

    def clear(self) -> None:
        self._buffer.clear()

    def close(self) -> None:
        pass


def _pyaudio():
    try:
        import pyaudiowpatch
    except ImportError as error:
        raise RuntimeError("La captura de audio solo funciona en Windows (falta PyAudioWPatch).") from error
    return pyaudiowpatch


def list_outputs() -> list[str]:
    pa = _pyaudio().PyAudio()
    try:
        return [d["name"] for d in pa.get_loopback_device_info_generator()]
    finally:
        pa.terminate()


class LoopbackSource:
    """Captura lo que Windows reproduce por una salida (WASAPI loopback).

    Con `sink`, entrega cada bloque de PCM en cuanto llega en vez de guardarlo.
    """

    def __init__(self, name: str | None = None, sink: Callable[[np.ndarray], None] | None = None) -> None:
        pyaudio = _pyaudio()
        self._pa = pyaudio.PyAudio()
        self._stream = None
        try:
            if name is None:
                info = self._pa.get_default_wasapi_loopback()
            else:
                devices = list(self._pa.get_loopback_device_info_generator())
                matches = [d for d in devices if name.lower() in d["name"].lower()]
                if len(matches) != 1:
                    names = "\n  ".join(d["name"] for d in devices)
                    raise RuntimeError(f"'{name}' coincide con {len(matches)} salidas. Disponibles:\n  {names}")
                info = matches[0]
            self.name = info["name"]
            rate, channels = int(info["defaultSampleRate"]), int(info["maxInputChannels"])
            self._buffer = PcmBuffer()
            mixer = Downmixer(rate, channels)
            deliver = sink or self._buffer.push

            def on_audio(data, _count, _time, _status):
                deliver(mixer.process(data))
                return (None, pyaudio.paContinue)

            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                input=True,
                input_device_index=info["index"],
                frames_per_buffer=rate // 100,
                stream_callback=on_audio,
            )
        except BaseException:
            self.close()
            raise

    def pull(self) -> np.ndarray:
        return self._buffer.pull()

    def clear(self) -> None:
        self._buffer.clear()

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._pa.terminate()

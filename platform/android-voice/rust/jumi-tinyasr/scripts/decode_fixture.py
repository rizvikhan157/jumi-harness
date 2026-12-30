#!/usr/bin/env python3
"""Host decode smoke test for the Jumi TinyASR wrapper (CI + local).

Loads the built host shared library (the same crate that builds the Android
arm64 .so) through ctypes, initialises one verified pack + the Silero VAD
model, decodes a short 16 kHz mono audio fixture and asserts the expected
keyword(s). Nothing here is a WER claim: this is a keyword smoke decode on a
TTS-generated fixture.

Usage:
  python decode_fixture.py --lib target/release/libjumi_tinyasr.so \
      --asr bn.tzf.gz --vad silero_vad.onnx.gz --lang bn \
      --audio bn.wav --expect "মিটিং|meeting"
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import shutil
import sys
import tempfile
import wave
from pathlib import Path


def _gunzip_to(src: Path, dest_dir: Path) -> Path:
    if src.suffix != ".gz":
        return src
    out = dest_dir / src.name[:-3]
    with gzip.open(src, "rb") as fin, out.open("wb") as fout:
        shutil.copyfileobj(fin, fout, length=1024 * 1024)
    return out


def _read_wav(path: Path) -> list[float]:
    with wave.open(str(path), "rb") as w:
        if w.getnchannels() != 1:
            raise SystemExit(f"fixture must be mono, got {w.getnchannels()} channels")
        if w.getsampwidth() != 2:
            raise SystemExit(f"fixture must be 16-bit PCM, got {w.getsampwidth() * 8}-bit")
        if w.getframerate() != 16000:
            raise SystemExit(f"fixture must be 16 kHz, got {w.getframerate()}")
        raw = w.readframes(w.getnframes())
    import array

    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return [s / 32768.0 for s in samples]


def _load(lib_path: Path) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(lib_path))
    lib.jumi_tinyasr_version.restype = ctypes.c_uint32
    lib.jumi_tinyasr_create.restype = ctypes.c_void_p
    lib.jumi_tinyasr_create.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32,
    ]
    lib.jumi_tinyasr_decode.restype = ctypes.c_void_p
    lib.jumi_tinyasr_decode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
    lib.jumi_tinyasr_langs.restype = ctypes.c_void_p
    lib.jumi_tinyasr_langs.argtypes = [ctypes.c_void_p]
    lib.jumi_tinyasr_lang.restype = ctypes.c_void_p
    lib.jumi_tinyasr_lang.argtypes = [ctypes.c_void_p]
    lib.jumi_tinyasr_destroy.argtypes = [ctypes.c_void_p]
    lib.jumi_tinyasr_free_string.argtypes = [ctypes.c_void_p]
    lib.jumi_tinyasr_last_error.restype = ctypes.c_void_p
    return lib


def _take_string(lib: ctypes.CDLL, ptr: int) -> str:
    if not ptr:
        return ""
    try:
        return ctypes.cast(ptr, ctypes.c_char_p).value.decode("utf-8", errors="replace")
    finally:
        lib.jumi_tinyasr_free_string(ptr)


def _last_error(lib: ctypes.CDLL) -> str:
    return _take_string(lib, lib.jumi_tinyasr_last_error())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lib", required=True)
    parser.add_argument("--asr", required=True)
    parser.add_argument("--vad", required=True)
    parser.add_argument("--lang", required=True)
    parser.add_argument("--audio", required=True)
    parser.add_argument("--expect", default="")
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()

    lib = _load(Path(args.lib))
    version = lib.jumi_tinyasr_version()
    print(f"wrapper_api={version} tinyasr_api={version // 100} wrapper={version % 100}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        asr_path = _gunzip_to(Path(args.asr), tmp_path)
        vad_path = _gunzip_to(Path(args.vad), tmp_path)
        samples = _read_wav(Path(args.audio))
        handle = lib.jumi_tinyasr_create(
            str(asr_path).encode(), str(vad_path).encode(),
            args.lang.encode(), args.threads,
        )
        if not handle:
            print(f"INIT FAILED: {_last_error(lib)}", file=sys.stderr)
            return 2
        try:
            langs = _take_string(lib, lib.jumi_tinyasr_langs(handle))
            active = _take_string(lib, lib.jumi_tinyasr_lang(handle))
            print(f"langs={langs} active={active}")
            pcm = (ctypes.c_float * len(samples))(*samples)
            out = lib.jumi_tinyasr_decode(handle, pcm, len(samples))
            if not out:
                print(f"DECODE FAILED: {_last_error(lib)}", file=sys.stderr)
                return 3
            transcript = _take_string(lib, out)
        finally:
            lib.jumi_tinyasr_destroy(handle)
    print(f"transcript[{args.lang}]={transcript!r}")
    if not transcript.strip():
        print("FAILED: empty transcript", file=sys.stderr)
        return 4
    if args.expect:
        lowered = transcript.lower()
        for word in [w.strip().lower() for w in args.expect.split("|") if w.strip()]:
            if word not in lowered:
                print(f"FAILED: transcript missing keyword {word!r}", file=sys.stderr)
                return 5
        print(f"OK keyword(s) found: {args.expect}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

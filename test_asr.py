import sys
import time
from pathlib import Path

import numpy as np
import sherpa_onnx
import soundfile as sf

MODEL_DIR = Path.home() / ".local/share/vinput/models/sherpa-onnx/qwen3-asr-0.6b-int8"


def build_recognizer(num_threads=6):
    return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(MODEL_DIR / "conv_frontend.onnx"),
        encoder=str(MODEL_DIR / "encoder.int8.onnx"),
        decoder=str(MODEL_DIR / "decoder.int8.onnx"),
        tokenizer=str(MODEL_DIR / "tokenizer"),
        num_threads=num_threads,
        max_total_len=4096,
        max_new_tokens=1024,
    )


def load_wav(path):
    data, rate = sf.read(path, dtype="float32", always_2d=True)
    data = data.mean(axis=1)
    if rate != 16000:
        import soxr
        data = soxr.resample(data, rate, 16000)
    return data


def main():
    wav = sys.argv[1] if len(sys.argv) > 1 else str(MODEL_DIR / "test_wavs/ja1.wav")
    t0 = time.perf_counter()
    rec = build_recognizer()
    print(f"model load: {time.perf_counter() - t0:.2f}s")

    samples = load_wav(wav)
    dur = len(samples) / 16000
    t0 = time.perf_counter()
    stream = rec.create_stream()
    stream.accept_waveform(16000, samples)
    rec.decode_stream(stream)
    elapsed = time.perf_counter() - t0
    print(f"audio: {dur:.2f}s  asr: {elapsed:.2f}s  RTF: {elapsed / dur:.3f}")
    print("text:", stream.result.text)


if __name__ == "__main__":
    main()
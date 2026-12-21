import json
import sys
import time

import sherpa_onnx
import soundfile as sf

from test_asr import build_recognizer


def make_vad(max_speech=20.0, min_silence=0.6):
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = "assets/silero_vad.onnx"
    config.silero_vad.threshold = 0.45
    config.silero_vad.min_silence_duration = min_silence
    config.silero_vad.min_speech_duration = 0.25
    config.silero_vad.max_speech_duration = max_speech
    config.silero_vad.window_size = 512
    config.sample_rate = 16000
    return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=120)


def segment_file(path):
    data, rate = sf.read(path, dtype="float32", always_2d=True)
    data = data.mean(axis=1)
    assert rate == 16000
    vad = make_vad()
    window = 512
    segments = []
    for i in range(0, len(data), window):
        vad.accept_waveform(data[i : i + window])
        while not vad.empty():
            seg = vad.front
            start = seg.start / 16000
            samples = seg.samples
            segments.append((start, start + len(samples) / 16000, samples))
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        start = seg.start / 16000
        segments.append((start, start + len(seg.samples) / 16000, seg.samples))
        vad.pop()
    return segments


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "assets/bili_test.wav"
    t0 = time.perf_counter()
    segments = segment_file(path)
    print(f"VAD: {len(segments)} segments in {time.perf_counter() - t0:.2f}s")

    rec = build_recognizer()
    out = []
    for start, end, samples in segments:
        t0 = time.perf_counter()
        stream = rec.create_stream()
        stream.accept_waveform(16000, samples)
        rec.decode_stream(stream)
        elapsed = time.perf_counter() - t0
        text = stream.result.text.strip()
        dur = end - start
        print(f"[{start:6.2f} - {end:6.2f}] ({dur:5.2f}s audio, {elapsed:5.2f}s asr, RTF {elapsed/dur:.2f}) {text}")
        out.append({"start": start, "end": end, "text": text, "asr_seconds": elapsed})
    with open("assets/segments.json", "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
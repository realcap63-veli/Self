"""Small local audio utilities for the JARVIS music studio."""
from __future__ import annotations

import io
import importlib.util
import math
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np


SAMPLE_RATE = 44_100


def process_audio(samples, *, gain_db: float = 0.0, tone_db: float = 0.0,
                  compression: float = 0.0, echo: float = 0.0,
                  reverb: float = 0.0, sample_rate: int = SAMPLE_RATE):
    """Apply simple tone, compression, echo, gain and room reverb."""
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    if not audio.size:
        return audio

    gain = 10.0 ** (float(gain_db) / 20.0)
    out = audio * gain

    tone = max(-9.0, min(9.0, float(tone_db)))
    if abs(tone) > 0.01:
        width = max(3, int(sample_rate / 220.0))
        if width % 2 == 0:
            width += 1
        half = width // 2
        padded = np.pad(out, (half, half), mode="edge")
        sums = np.concatenate(([0.0], np.cumsum(padded, dtype=np.float64)))
        low = ((sums[width:] - sums[:-width]) / width).astype(np.float32)
        out += low * (10.0 ** (tone / 20.0) - 1.0)

    strength = min(1.0, max(0.0, float(compression)))
    if strength:
        threshold = 0.62
        ratio = 1.0 + strength * 7.0
        magnitude = np.abs(out)
        over = magnitude > threshold
        out[over] = np.sign(out[over]) * (
            threshold + (magnitude[over] - threshold) / ratio
        )

    if echo > 0:
        delay = max(1, int(sample_rate * 0.28))
        delayed = np.zeros_like(out)
        if delay < out.size:
            delayed[delay:] = out[:-delay]
        out += delayed * min(0.75, max(0.0, float(echo)))

    if reverb > 0:
        mix = min(0.8, max(0.0, float(reverb)))
        room = np.zeros_like(out)
        for seconds, level in ((0.031, 0.42), (0.047, 0.28), (0.071, 0.18)):
            delay = max(1, int(sample_rate * seconds))
            if delay < out.size:
                room[delay:] += out[:-delay] * level
        out += room * mix

    return np.clip(out, -1.0, 1.0).astype(np.float32)


def analyze_song(samples, sample_rate: int = SAMPLE_RATE):
    """Estimate a backing track's tempo and musical key without uploading audio."""
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    if not audio.size:
        raise ValueError("There is no backing audio to analyze.")
    audio = audio[:int(sample_rate) * 60]

    frame_size = 4096
    hop = 2048
    spectra = []
    window = np.hanning(frame_size).astype(np.float32)
    for start in range(0, audio.size, hop):
        frame = audio[start:start + frame_size]
        if frame.size < frame_size:
            frame = np.pad(frame, (0, frame_size - frame.size))
        spectra.append(np.abs(np.fft.rfft(frame * window)))

    spectrum = np.mean(spectra, axis=0)
    frequencies = np.fft.rfftfreq(frame_size, 1.0 / sample_rate)
    valid = (frequencies >= 65.0) & (frequencies <= 2000.0)
    midi = np.rint(69.0 + 12.0 * np.log2(np.maximum(frequencies[valid], 1.0) / 440.0))
    chroma = np.zeros(12, dtype=np.float64)
    np.add.at(chroma, midi.astype(int) % 12, spectrum[valid])
    major_profile = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09,
                              2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    minor_profile = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53,
                              2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    chroma_centered = chroma - chroma.mean()
    chroma_norm = float(np.linalg.norm(chroma_centered))
    candidates = []
    if chroma_norm > 1e-8:
        for root in range(12):
            for mode, profile in (("major", major_profile), ("minor", minor_profile)):
                rotated = np.roll(profile, root)
                rotated -= rotated.mean()
                score = float(np.dot(chroma_centered, rotated) /
                              (chroma_norm * np.linalg.norm(rotated)))
                candidates.append((score, root, mode))
    names = ("C", "C#", "D", "D#", "E", "F",
             "F#", "G", "G#", "A", "A#", "B")
    _, root, mode = max(candidates) if candidates else (0.0, 0, "major")

    energy_hop = 512
    energy = np.asarray([
        np.sqrt(np.mean(audio[start:start + energy_hop] ** 2))
        for start in range(0, audio.size, energy_hop)
    ], dtype=np.float64)
    onset = np.maximum(0.0, np.diff(energy, prepend=energy[:1]))
    if onset.size > 2 and float(onset.std()) > 1e-8:
        onset -= onset.mean()
        fft_size = 1 << (2 * onset.size - 1).bit_length()
        spectrum = np.fft.rfft(onset, n=fft_size)
        correlations = np.fft.irfft(spectrum * spectrum.conjugate(), n=fft_size)[:onset.size]
        min_lag = max(1, int(sample_rate * 60.0 / 180.0 / energy_hop))
        max_lag = min(correlations.size - 1,
                      int(sample_rate * 60.0 / 60.0 / energy_hop))
        if max_lag >= min_lag:
            lag_index = min_lag + int(np.argmax(correlations[min_lag:max_lag + 1]))
            lag = float(lag_index)
            if min_lag < lag_index < max_lag:
                left, center, right = correlations[lag_index - 1:lag_index + 2]
                denominator = left - 2.0 * center + right
                if abs(denominator) > 1e-12:
                    lag += 0.5 * float(left - right) / denominator
            bpm = int(round(60.0 * sample_rate / (lag * energy_hop)))
            if bpm < 75:
                bpm *= 2
            elif bpm > 150:
                bpm //= 2
            bpm = max(60, min(180, bpm))
        else:
            bpm = 100
    else:
        bpm = 100
    return {"bpm": bpm, "key": names[root], "mode": mode}


_PITCH_CLASSES = {
    "C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3,
    "E": 4, "F": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8,
    "AB": 8, "A": 9, "A#": 10, "BB": 10, "B": 11,
}


def _noise_reduce(audio):
    frame_size = 2048
    hop = 512
    window = np.hanning(frame_size).astype(np.float32)
    padded = np.pad(audio, (frame_size // 2, frame_size // 2))
    starts = list(range(0, max(1, padded.size - frame_size + 1), hop))
    levels = np.asarray([
        np.sqrt(np.mean(padded[start:start + frame_size] ** 2))
        for start in starts
    ])
    quiet_count = min(200, max(1, int(len(starts) * 0.2)))
    quiet = set(np.argsort(levels)[:quiet_count].tolist())
    noise_frames = [
        np.abs(np.fft.rfft(padded[start:start + frame_size] * window))
        for index, start in enumerate(starts) if index in quiet
    ]
    noise = np.median(noise_frames, axis=0)
    output = np.zeros(padded.size, dtype=np.float32)
    weights = np.zeros(padded.size, dtype=np.float32)
    for start in starts:
        spectrum = np.fft.rfft(padded[start:start + frame_size] * window)
        magnitude = np.abs(spectrum)
        # A hard spectral gate makes room tone pump and gives consonants a
        # watery edge. Keep this deliberately gentle; the vocal should retain
        # its natural breath and articulation.
        floor = noise * 1.15
        gain = np.clip((magnitude - floor) / np.maximum(magnitude, 1e-8), 0.38, 1.0)
        cleaned = np.fft.irfft(spectrum * gain, n=frame_size).astype(np.float32)
        output[start:start + frame_size] += cleaned * window
        weights[start:start + frame_size] += window * window
    output /= np.maximum(weights, 1e-5)
    return output[frame_size // 2:frame_size // 2 + audio.size]


def _pitch_correct(audio, sample_rate: int, key: str, mode: str):
    root = _PITCH_CLASSES.get(str(key).strip().upper())
    if root is None:
        return audio
    scale = (0, 2, 4, 5, 7, 9, 11) if mode != "minor" else (0, 2, 3, 5, 7, 8, 10)
    allowed = set((root + degree) % 12 for degree in scale)
    frame_size = 4096
    hop = 2048
    window = np.hanning(frame_size).astype(np.float32)
    padded = np.pad(audio, (frame_size // 2, frame_size // 2))
    starts = list(range(0, max(1, padded.size - frame_size + 1), hop))
    output = np.zeros(padded.size, dtype=np.float32)
    weights = np.zeros(padded.size, dtype=np.float32)
    min_lag = max(1, int(sample_rate / 1000))
    max_lag = min(frame_size // 2, int(sample_rate / 70))
    bins = np.arange(frame_size // 2 + 1, dtype=np.float64)

    for start in starts:
        frame = padded[start:start + frame_size]
        centered = frame - float(frame.mean())
        spectrum = np.fft.rfft(centered * window)
        power = np.abs(np.fft.rfft(centered, n=frame_size * 2)) ** 2
        correlation = np.fft.irfft(power)[:frame_size]
        if correlation[0] > 1e-8 and max_lag > min_lag:
            normalized = correlation[min_lag:max_lag + 1] / correlation[0]
            lag = min_lag + int(np.argmax(normalized))
            confidence = float(normalized[lag - min_lag])
            frequency = sample_rate / lag
            if confidence >= 0.3 and 70.0 <= frequency <= 1000.0:
                note = int(round(69.0 + 12.0 * math.log2(frequency / 440.0)))
                choices = [candidate for candidate in range(note - 2, note + 3)
                           if candidate % 12 in allowed]
                target = min(choices, key=lambda candidate: abs(candidate - note))
                shift = max(-2.0, min(2.0, float(target - note)))
                if shift:
                    ratio = 2.0 ** (shift / 12.0)
                    source_bins = bins / ratio
                    real = np.interp(source_bins, bins, spectrum.real, left=0.0, right=0.0)
                    imag = np.interp(source_bins, bins, spectrum.imag, left=0.0, right=0.0)
                    spectrum = real + 1j * imag
        corrected = np.fft.irfft(spectrum, n=frame_size).astype(np.float32)
        output[start:start + frame_size] += corrected * window
        weights[start:start + frame_size] += window * window
    output /= np.maximum(weights, 1e-5)
    return output[frame_size // 2:frame_size // 2 + audio.size]


def recommend_vocal_mix(song_analysis: dict, vocal_level: float):
    """Ask the configured model for bounded mix settings using audio measurements only."""
    fallback = {"compression": 0.55, "gain_db": 0.0}
    try:
        from core import gemini
        result = gemini.as_json(
            "Recommend conservative vocal mastering settings from these measured "
            "audio features. Return JSON with compression (0-1) and gain_db (-6 to 6). "
            "Do not infer lyrics or speaker identity. Backing analysis: "
            f"{song_analysis}; vocal RMS level: {float(vocal_level):.5f}.",
            tier=gemini.FAST,
            timeout_ms=12_000,
        )
    except Exception as exc:
        print(f"[Music Studio] AI vocal mix advice unavailable: {exc}")
        result = None
    if not isinstance(result, dict):
        return fallback

    def bounded(value, default, low, high):
        try:
            return max(low, min(high, float(value)))
        except (TypeError, ValueError):
            return default

    return {
        "compression": bounded(result.get("compression"), fallback["compression"], 0.0, 1.0),
        "gain_db": bounded(result.get("gain_db"), fallback["gain_db"], -6.0, 6.0),
    }


def polish_vocal(samples, sample_rate: int, key: str, mode: str = "major",
                 compression: float = 0.35, gain_db: float = 0.0,
                 tune_amount: float = 0.15, tone_db: float = -1.5,
                 reverb: float = 0.04):
    """Denoise, key-correct and gently master a vocal take."""
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    if not audio.size:
        raise ValueError("There is no vocal audio to polish.")
    if sample_rate <= 0:
        raise ValueError("The vocal sample rate must be positive.")
    cleaned = _noise_reduce(audio)
    # The simple local tuner is intentionally blended with the original take.
    # Full-strength frame shifts sound metallic on vibrato and consonants.
    # Keep key correction very light until a proper phase-vocoder is available.
    # The lightweight FFT shifter otherwise smears consonants and sounds robotic.
    tune_amount = max(0.0, min(1.0, float(tune_amount)))
    if tune_amount > 0.0:
        corrected = _pitch_correct(cleaned, int(sample_rate), key, mode)
        tuned = cleaned * (1.0 - tune_amount) + corrected * tune_amount
    else:
        tuned = cleaned
    peak = float(np.max(np.abs(tuned)))
    if peak < 1e-6:
        return np.zeros_like(tuned)
    rms = float(np.sqrt(np.mean(tuned * tuned)))
    # Avoid lifting quiet breaths and residual room noise to the same level as
    # the sung notes. A modest target is more natural and leaves headroom.
    level_gain = min(1.8, max(0.75, 0.105 / max(rms, 1e-5)))
    mastered = process_audio(
        tuned,
        gain_db=20.0 * math.log10(level_gain) + float(gain_db),
        # The tone control's positive direction adds low frequencies, so users
        # can cut muddiness or add warmth with the vocal tone control.
        tone_db=max(-9.0, min(9.0, float(tone_db))),
        compression=max(0.0, min(1.0, float(compression))),
        reverb=max(0.0, min(0.3, float(reverb))),
        sample_rate=int(sample_rate),
    )
    return np.clip(mastered, -0.95, 0.95).astype(np.float32)


def to_wav_bytes(samples, sample_rate: int = SAMPLE_RATE) -> bytes:
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm)
    return buf.getvalue()


def from_pcm16(raw: bytes):
    usable = len(raw) - (len(raw) % 2)
    if not usable:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw[:usable], dtype="<i2").astype(np.float32) / 32768.0


def load_audio_file(path):
    """Load WAV directly, or decode a common compressed format with miniaudio."""
    source = Path(path)
    data = source.read_bytes()
    if source.suffix.lower() == ".wav":
        from providers.audio import wav_to_pcm
        samples = from_pcm16(wav_to_pcm(data, SAMPLE_RATE))
        if samples.size:
            return samples, SAMPLE_RATE

    try:
        import miniaudio
    except ImportError as exc:
        raise RuntimeError(
            "This format needs miniaudio. Install the app's media dependencies and retry."
        ) from exc
    decoded = miniaudio.decode(
        data,
        output_format=miniaudio.SampleFormat.FLOAT32,
        nchannels=1,
    )
    samples = np.asarray(decoded.samples, dtype=np.float32).reshape(-1)
    if decoded.sample_rate != SAMPLE_RATE and samples.size:
        count = int(round(samples.size * SAMPLE_RATE / decoded.sample_rate))
        positions = np.arange(count, dtype=np.float64) * decoded.sample_rate / SAMPLE_RATE
        samples = np.interp(positions, np.arange(samples.size), samples).astype(np.float32)
    if not samples.size:
        raise RuntimeError(f"No audio samples could be decoded from {source.name}.")
    return samples, SAMPLE_RATE


def separate_stems(source_path, output_dir):
    """Use the optional local Demucs model to split a song into four stems."""
    if importlib.util.find_spec("demucs") is None:
        raise RuntimeError("Install the local stem separator from the Music Studio first.")
    source = Path(source_path).resolve()
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            sys.executable, "-m", "demucs.separate", "-n", "htdemucs",
            "-d", "cpu", "-o", str(output), str(source),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "Demucs returned an error.").strip()
        raise RuntimeError(detail[-1800:])

    tracks = {}
    for stem in ("drums", "bass", "vocals", "other"):
        stem_name = f"{stem}.wav"
        matches = [
            path for path in output.rglob(stem_name)
            if path.is_file()
        ]
        stem_path = None
        source_matches = [
            path for path in matches
            if source.stem.lower() in str(path.parent).lower()
        ]
        candidates = source_matches or matches
        if candidates:
            stem_path = max(candidates, key=lambda path: path.stat().st_mtime)
        if stem_path is None:
            raise RuntimeError(f"Separation finished but the {stem} stem was not created.")
        tracks[stem.title()] = load_audio_file(stem_path)
    return tracks


def _drum_hit(kind: str, length: int, sample_rate: int, rng):
    t = np.arange(length, dtype=np.float32) / sample_rate
    if kind == "kick":
        freq = 135.0 - 95.0 * np.minimum(t / 0.12, 1.0)
        phase = 2.0 * math.pi * np.cumsum(freq) / sample_rate
        return (np.sin(phase) * 0.88 + np.sin(phase * 2.0) * 0.12) * np.exp(-t * 12.0)
    noise = rng.uniform(-1.0, 1.0, length).astype(np.float32)
    if kind == "snare":
        return (noise * np.exp(-t * 18.0) * 0.65
                + np.sin(2.0 * math.pi * 185.0 * t) * np.exp(-t * 28.0) * 0.3)
    if kind == "clap":
        clap = np.zeros(length, dtype=np.float32)
        for offset, level in ((0.0, 1.0), (0.012, 0.55), (0.026, 0.32)):
            start = int(offset * sample_rate)
            if start < length:
                clap[start:] += noise[:length - start] * level * np.exp(
                    -t[:length - start] * 30.0
                )
        return clap * 0.24
    return noise * np.exp(-t * 75.0) * 0.3


def _default_drums(genre: str):
    name = str(genre or "").lower()
    if any(tag in name for tag in ("trap", "drill", "hip-hop", "hip hop", "rap")):
        return {
            "kick": [0, 5, 8, 11, 14],
            "snare": [4, 12],
            "clap": [4, 12],
            "hat": list(range(0, 16, 2)),
        }
    if any(tag in name for tag in ("house", "dance", "edm", "club")):
        return {
            "kick": [0, 4, 8, 12],
            "snare": [4, 12],
            "clap": [4, 12],
            "hat": [2, 6, 10, 14],
        }
    return {
        "kick": [0, 7, 10],
        "snare": [4, 12],
        "clap": [4, 12],
        "hat": [0, 2, 4, 6, 8, 10, 12, 14],
    }


def render_beat(spec: dict, sample_rate: int = SAMPLE_RATE):
    """Render a simple drum track from a validated producer response."""
    bpm = max(60, min(180, int(spec.get("bpm", 100))))
    bars = max(1, min(64, int(spec.get("bars", 4))))
    step_count = 16
    step_s = 60.0 / bpm / 4.0
    length = int(round(sample_rate * step_s * step_count * bars))
    out = np.zeros(length, dtype=np.float32)
    rng = np.random.default_rng(42)
    patterns = spec.get("drums") if isinstance(spec.get("drums"), dict) else {}
    defaults = _default_drums(spec.get("genre", ""))

    for kind in ("kick", "snare", "clap", "hat"):
        positions = patterns.get(kind, defaults[kind])
        if not isinstance(positions, list) or not positions:
            positions = defaults[kind]
        positions = {int(p) % 16 for p in positions
                     if isinstance(p, (int, float)) and 0 <= int(p) < 16}
        hit_len = {"kick": 0.42, "snare": 0.22, "clap": 0.16, "hat": 0.08}[kind]
        hit = _drum_hit(kind, int(sample_rate * hit_len), sample_rate, rng)
        for bar in range(bars):
            for step in positions:
                start = int(round((bar * step_count + step) * step_s * sample_rate))
                end = min(length, start + hit.size)
                if end > start:
                    out[start:end] += hit[:end - start]

    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > 0:
        out *= 0.82 / peak
    return out


def render_count_in(bpm: float, sample_rate: int = SAMPLE_RATE, beats: int = 4):
    """Render an accented click track for a vocal overdub count-in."""
    tempo = max(60.0, min(180.0, float(bpm)))
    rate = max(1, int(sample_rate))
    beat_count = max(1, int(beats))
    beat_samples = int(round(60.0 * rate / tempo))
    audio = np.zeros(beat_samples * beat_count, dtype=np.float32)
    click_size = min(int(rate * 0.075), beat_samples)
    time_axis = np.arange(click_size, dtype=np.float32) / rate
    envelope = np.exp(-time_axis * 48.0)
    for beat in range(beat_count):
        frequency = 1320.0 if beat == 0 else 880.0
        click = 0.7 * np.sin(2.0 * math.pi * frequency * time_axis) * envelope
        start = beat * beat_samples
        audio[start:start + click_size] += click.astype(np.float32)
    return audio


def build_beatbox_arrangement(samples, sample_rate: int):
    """Turn a recorded beatbox into a beat spec, with optional model ideas.

    The rhythm and tempo come from the recording. The configured model may add
    genre, harmony and supporting percussion ideas, but the detected kick and
    snare pattern remains the source of the beat.
    """
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    rate = int(sample_rate)
    if not audio.size or rate <= 0:
        raise ValueError("Record a beatbox pattern before generating a beat.")
    audio = audio[:rate * 20]
    hop = max(1, int(rate * 0.01))
    frame = max(hop, int(rate * 0.02))
    energy = np.asarray([
        np.sqrt(np.mean(audio[start:start + frame] ** 2))
        for start in range(0, max(1, audio.size - frame + 1), hop)
    ], dtype=np.float64)
    if energy.size < 8 or float(energy.max()) < 0.004:
        raise ValueError("I could not hear a clear beatbox. Try again closer to the microphone.")

    novelty = np.maximum(0.0, np.diff(energy, prepend=energy[:1]))
    fft_size = 1 << (2 * novelty.size - 1).bit_length()
    spectrum = np.fft.rfft(novelty - novelty.mean(), n=fft_size)
    correlations = np.fft.irfft(spectrum * spectrum.conjugate(), n=fft_size)[:novelty.size]
    min_lag = max(1, int(60.0 * rate / (180.0 * hop)))
    max_lag = min(correlations.size - 1, int(60.0 * rate / (60.0 * hop)))
    bpm = 100.0
    if max_lag > min_lag:
        lag_index = min_lag + int(np.argmax(correlations[min_lag:max_lag + 1]))
        lag = float(lag_index)
        if min_lag < lag_index < max_lag:
            left, center, right = correlations[lag_index - 1:lag_index + 2]
            denom = left - 2.0 * center + right
            if abs(denom) > 1e-12:
                lag += 0.5 * float(left - right) / denom
        bpm = 60.0 * rate / (lag * hop)
        if bpm < 75:
            bpm *= 2
        elif bpm > 150:
            bpm *= 0.5
        bpm = max(60.0, min(180.0, bpm))

    # Keep clear energy attacks, then enforce a short gap so one mouth sound
    # does not become multiple drum hits.
    rise = np.maximum(0.0, np.diff(energy, prepend=energy[:1]))
    threshold = max(float(rise.max()) * 0.12, 0.0015)
    active_floor = max(float(energy.max()) * 0.07, 0.003)
    candidates = [i for i in range(1, len(rise) - 1)
                  if rise[i] >= threshold and rise[i] >= rise[i - 1]
                  and rise[i] > rise[i + 1] and energy[i] >= active_floor]
    # Prefer the strongest attack inside each 70 ms window.
    candidates.sort(key=lambda i: rise[i], reverse=True)
    kept = []
    min_gap = max(1, int(0.07 * rate / hop))
    for i in candidates:
        if all(abs(i - chosen) >= min_gap for chosen in kept):
            kept.append(i)
    onset_frames = sorted(kept)
    if not onset_frames:
        raise ValueError("I could not find separate hits in that beatbox. Try a clearer pattern.")

    patterns = {"kick": set(), "snare": set(), "hat": set(), "clap": set()}
    origin = onset_frames[0] * hop / rate
    subdivision = 60.0 / bpm / 4.0
    frequencies = np.fft.rfftfreq(frame, 1.0 / rate)
    for onset_frame in onset_frames:
        start = onset_frame * hop
        clip = audio[start:start + frame]
        if clip.size < frame:
            clip = np.pad(clip, (0, frame - clip.size))
        power = np.abs(np.fft.rfft(clip * np.hanning(frame))) ** 2
        total = float(power.sum()) + 1e-10
        low_ratio = float(power[frequencies < 220.0].sum() / total)
        high_ratio = float(power[frequencies > 2600.0].sum() / total)
        centroid = float(np.sum(frequencies * power) / total)
        if low_ratio > 0.32 and centroid < 1300.0:
            kind = "kick"
        elif high_ratio > 0.42 or centroid > 3200.0:
            kind = "hat"
        else:
            kind = "snare"
        seconds = onset_frame * hop / rate - origin
        step = int(round(seconds / subdivision)) % 16
        patterns[kind].add(step)

    drums = {name: sorted(values) for name, values in patterns.items()}
    if not drums["kick"] and not drums["snare"]:
        drums["kick"] = [0, 8]
        drums["snare"] = [4, 12]
    spec = {
        "title": "Beatbox Beat", "genre": "beatbox-inspired hip-hop",
        "bpm": int(round(bpm)), "key": "C", "mode": "minor",
        "chords": ["Am", "F", "C", "G"], "bars": 16,
        "drums": drums, "hook": "", "generated_locally": True,
        "model_ideas": False,
    }

    # Use the user's configured model for arrangement inspiration when it is
    # available. The locally detected tempo and kick/snare stay authoritative.
    try:
        from core import gemini
        ideas = gemini.as_json(
            "Create arrangement ideas for this original user beatbox. Return JSON "
            "with genre, key, mode, chords (four symbols), and optional extra_hat "
            "and clap arrays of 16th-note positions 0-15. Do not change the tempo "
            "or copy any existing song. Detected tempo: " + str(spec["bpm"]) +
            " BPM. Detected user rhythm: " + str(drums),
            tier=gemini.FAST, timeout_ms=12_000,
        )
        if isinstance(ideas, dict):
            spec["model_ideas"] = True
            spec["genre"] = str(ideas.get("genre") or spec["genre"])[:60]
            spec["key"] = str(ideas.get("key") or spec["key"])[:12]
            spec["mode"] = "minor" if str(ideas.get("mode", "minor")).lower() == "minor" else "major"
            chords = ideas.get("chords")
            if isinstance(chords, list) and len(chords) >= 4:
                spec["chords"] = [str(chord)[:16] for chord in chords[:4]]
            for source, target in (("extra_hat", "hat"), ("clap", "clap")):
                values = ideas.get(source, [])
                if isinstance(values, list):
                    valid = {int(value) % 16 for value in values
                             if isinstance(value, (int, float)) and 0 <= int(value) < 16}
                    drums[target] = sorted(set(drums[target]) | valid)
    except Exception as exc:
        print(f"[Music Studio] Beatbox arrangement ideas unavailable: {exc}")

    return spec, render_arrangement(spec, SAMPLE_RATE)


_NOTE_NAMES = {
    "C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3,
    "E": 4, "F": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8,
    "AB": 8, "A": 9, "A#": 10, "BB": 10, "B": 11,
}


def _note_number(name: str, default: int = 60) -> int:
    text = str(name or "").strip().upper()
    root = text[:2] if len(text) > 1 and text[1] in "#B" else text[:1]
    return 60 + _NOTE_NAMES.get(root, default - 60)


def _add_tone(track, start: int, duration: int, frequency: float,
              sample_rate: int, level: float, bright: bool = False):
    if duration <= 0 or start >= track.size:
        return
    count = min(duration, track.size - start)
    t = np.arange(count, dtype=np.float32) / sample_rate
    envelope = np.ones(count, dtype=np.float32)
    attack = min(count, max(1, int(sample_rate * 0.025)))
    release = min(count, max(1, int(sample_rate * 0.12)))
    envelope[:attack] = np.linspace(0.0, 1.0, attack, dtype=np.float32)
    envelope[-release:] *= np.linspace(1.0, 0.0, release, dtype=np.float32)
    phase = 2.0 * math.pi * frequency * t
    tone = np.sin(phase)
    if bright:
        tone = 0.72 * tone + 0.2 * np.sin(phase * 2.0) + 0.08 * np.sin(phase * 3.0)
    track[start:start + count] += tone * envelope * level


def render_arrangement(spec: dict, sample_rate: int = SAMPLE_RATE):
    """Create aligned, editable drum, bass, chord and melody tracks locally."""
    bpm = max(60, min(180, int(spec.get("bpm", 100))))
    bars = max(16, min(64, int(spec.get("bars", 32))))
    beat_s = 60.0 / bpm
    bar_samples = int(round(beat_s * 4 * sample_rate))
    total_samples = bar_samples * bars
    drums_spec = dict(spec)
    drums_spec["bars"] = bars
    drums = render_beat(drums_spec, sample_rate)
    bass = np.zeros(total_samples, dtype=np.float32)
    chords = np.zeros(total_samples, dtype=np.float32)
    melody = np.zeros(total_samples, dtype=np.float32)

    progression = spec.get("chords")
    if not isinstance(progression, list) or not progression:
        progression = ["C", "G", "Am", "F"]
    progression = [str(chord) for chord in progression[:8]]
    roots = [_note_number(chord) for chord in progression]
    minor = str(spec.get("mode") or "").lower() == "minor"
    scale = (0, 2, 3, 7, 10) if minor else (0, 2, 4, 7, 9)
    intro_bars = max(2, bars // 8)
    outro_start = bars - intro_bars
    chorus_start = max(intro_bars, bars // 3)
    second_chorus = max(chorus_start + 2, (bars * 3) // 4)

    for bar in range(bars):
        start = bar * bar_samples
        if bar < intro_bars:
            energy = 0.48 + 0.12 * bar / intro_bars
        elif bar >= outro_start:
            energy = max(0.12, 0.72 * (bars - bar) / intro_bars)
        elif chorus_start <= bar < min(outro_start, chorus_start + bars // 4):
            energy = 1.12
        elif second_chorus <= bar < outro_start:
            energy = 1.12
        else:
            energy = 0.82
        drums[start:start + bar_samples] *= energy

        chord_name = progression[bar % len(progression)]
        root = roots[bar % len(roots)]
        chord_suffix = chord_name[2:] if len(chord_name) > 1 and chord_name[1] in "#bB" else chord_name[1:]
        suffix_lower = chord_suffix.lower()
        chord_is_minor = suffix_lower == "m" or suffix_lower.startswith("min")
        if not chord_suffix and minor:
            chord_is_minor = True
        triad = (0, 3, 7) if chord_is_minor else (0, 4, 7)
        for beat in range(4):
            pos = start + int(beat * beat_s * sample_rate)
            _add_tone(bass, pos, int(beat_s * 0.86 * sample_rate),
                      440.0 * (2.0 ** ((root - 24 - 69) / 12.0)),
                      sample_rate, 0.28 * energy, bright=True)

        chord_duration = int(beat_s * 3.8 * sample_rate)
        for interval in triad:
            midi = root + interval + 12
            frequency = 440.0 * (2.0 ** ((midi - 69) / 12.0))
            _add_tone(chords, start, chord_duration, frequency,
                      sample_rate, 0.12 * energy, bright=True)

        for step in range(8):
            degree = (bar * 3 + step * 2) % len(scale)
            midi = root + 12 + scale[degree] + (12 if step in (2, 3, 6, 7) else 0)
            pos = start + int(step * beat_s * 0.5 * sample_rate)
            _add_tone(melody, pos, int(beat_s * 0.43 * sample_rate),
                      440.0 * (2.0 ** ((midi - 69) / 12.0)),
                      sample_rate, 0.2 if energy > 1.0 else 0.11, bright=True)

    for track in (bass, chords, melody):
        peak = float(np.max(np.abs(track))) if track.size else 0.0
        if peak > 0.95:
            track *= 0.95 / peak
    return {
        "Drums": drums,
        "Bass": bass,
        "Chords": chords,
        "Melody": melody,
    }


def mix_tracks(tracks, sample_rate: int = SAMPLE_RATE):
    """Align and sum unmuted audio tracks with per-track volume."""
    prepared = []
    length = 0
    for track in tracks:
        if track.get("muted"):
            continue
        samples = np.asarray(track.get("samples", ()), dtype=np.float32).reshape(-1)
        source_rate = int(track.get("sample_rate", sample_rate))
        if source_rate != sample_rate and samples.size:
            count = int(round(samples.size * sample_rate / source_rate))
            positions = np.arange(count, dtype=np.float64) * source_rate / sample_rate
            samples = np.interp(positions, np.arange(samples.size), samples).astype(np.float32)
        level = max(0.0, min(1.5, float(track.get("volume", 1.0))))
        offset = int(round(float(track.get("offset_seconds", 0.0)) * sample_rate))
        prepared.append((samples, level, offset))
        length = max(length, offset + samples.size)
    origin = min([0] + [offset for _, _, offset in prepared])
    length -= origin
    if length <= 0:
        return np.zeros(0, dtype=np.float32)
    mixed = np.zeros(length, dtype=np.float32)
    for samples, level, offset in prepared:
        start = offset - origin
        mixed[start:start + samples.size] += samples * level
    peak = float(np.max(np.abs(mixed)))
    if peak > 0.95:
        mixed *= 0.95 / peak
    return mixed


def produce_song_idea(prompt: str):
    """Ask the configured model for a full, locally renderable song arrangement."""
    from core import gemini

    lower_prompt = str(prompt or "").lower()
    if any(tag in lower_prompt for tag in ("trap", "drill", "hip-hop", "hip hop", "rap")):
        genre, bpm, mode = "modern trap", 140, "minor"
        chords = ["Am", "F", "C", "G"]
    elif any(tag in lower_prompt for tag in ("house", "dance", "edm", "club")):
        genre, bpm, mode = "modern dance", 124, "minor"
        chords = ["Am", "F", "C", "G"]
    elif any(tag in lower_prompt for tag in ("afro", "amapiano")):
        genre, bpm, mode = "Afrobeats", 112, "major"
        chords = ["C", "G", "Am", "F"]
    else:
        genre, bpm, mode = "modern pop", 108, "major"
        chords = ["C", "G", "Am", "F"]

    def local_preset():
        return {
            "title": f"Local {genre.title()}",
            "genre": genre,
            "bpm": bpm,
            "key": "A" if mode == "minor" else "C",
            "mode": mode,
            "chords": chords,
            "hook": "",
            "bars": 32,
            "drums": _default_drums(genre),
            "generated_locally": True,
        }

    request = (
        "Act as a songwriter and arranger. Return one JSON object with keys: "
        "title, genre, bpm (integer 60-180), key, mode (major or minor), "
        "chords (array of 4 chord symbols such as C, G, Am, F), hook (two "
        "original lyric lines), bars (integer 16-64; use 32 for a short song), "
        "drums (object with kick, snare, clap, hat arrays of integer 16th-note "
        "positions 0-15). Make a current, genre-appropriate beat with syncopation "
        "and modern hi-hat placement; do not copy a specific song. Arrange it "
        "with verse/chorus dynamics. User's idea: "
        + str(prompt)[:500]
    )
    try:
        result = gemini.as_json(request, tier=gemini.SMART, timeout_ms=60_000)
    except Exception as exc:
        print(f"[Music Studio] AI producer unavailable: {exc}")
        result = None
    if not isinstance(result, dict):
        return local_preset()

    def bounded_int(value, default, low, high):
        try:
            return max(low, min(high, int(value)))
        except (TypeError, ValueError):
            return default

    result["title"] = str(result.get("title") or "New idea")[:80]
    result["genre"] = str(result.get("genre") or "Unspecified")[:60]
    result["bpm"] = bounded_int(result.get("bpm"), 100, 60, 180)
    result["bars"] = bounded_int(result.get("bars"), 32, 16, 64)
    result["key"] = str(result.get("key") or "C")[:12]
    mode = str(result.get("mode") or "major").lower()
    result["mode"] = "minor" if mode == "minor" else "major"
    chords = result.get("chords")
    if not isinstance(chords, list):
        chords = []
    result["chords"] = [str(x)[:16] for x in chords[:4]]
    result["hook"] = str(result.get("hook") or "")[:400]
    result["generated_locally"] = False

    drums = result.get("drums")
    if not isinstance(drums, dict):
        drums = {}
    clean_drums = {}
    for name in ("kick", "snare", "clap", "hat"):
        values = drums.get(name, [])
        if not isinstance(values, list):
            values = []
        clean_drums[name] = [
            int(value) for value in values[:16]
            if isinstance(value, (int, float)) and 0 <= int(value) < 16
        ]
    result["drums"] = clean_drums
    return result

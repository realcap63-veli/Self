import io
from pathlib import Path
import tempfile
import unittest
import wave
from unittest.mock import patch

import numpy as np

from core.music_studio import (
    SAMPLE_RATE,
    analyze_song,
    from_pcm16,
    load_audio_file,
    mix_tracks,
    process_audio,
    polish_vocal,
    produce_song_idea,
    recommend_vocal_mix,
    render_arrangement,
    render_beat,
    separate_stems,
    to_wav_bytes,
)


class MusicStudioTests(unittest.TestCase):
    def test_wav_export_is_mono_16_bit_at_requested_rate(self):
        samples = np.array([0.0, 0.5, -0.5], dtype=np.float32)
        with wave.open(io.BytesIO(to_wav_bytes(samples, 44_100)), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), 44_100)
            self.assertEqual(wav.getnframes(), 3)

    def test_import_resamples_a_wav_to_studio_rate(self):
        samples = np.linspace(-0.5, 0.5, 2205, dtype=np.float32)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "beat.wav"
            path.write_bytes(to_wav_bytes(samples, 22_050))
            loaded, rate = load_audio_file(path)
        self.assertEqual(rate, SAMPLE_RATE)
        self.assertLessEqual(abs(loaded.size - 4410), 1)
        self.assertTrue(np.all(np.isfinite(loaded)))

    def test_effects_keep_samples_finite_and_clipped(self):
        samples = np.full(SAMPLE_RATE, 0.9, dtype=np.float32)
        processed = process_audio(samples, gain_db=6, tone_db=3,
                                  compression=0.8, echo=0.5, reverb=0.5)
        self.assertEqual(processed.shape, samples.shape)
        self.assertTrue(np.all(np.isfinite(processed)))
        self.assertLessEqual(float(np.max(np.abs(processed))), 1.0)

    def test_song_analysis_returns_key_and_tempo(self):
        samples = render_beat({"bpm": 120, "bars": 4})
        analysis = analyze_song(samples)
        self.assertIn(analysis["key"], {
            "C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B",
        })
        self.assertIn(analysis["mode"], {"major", "minor"})
        self.assertGreaterEqual(analysis["bpm"], 60)
        self.assertLessEqual(analysis["bpm"], 180)
        self.assertLessEqual(abs(analysis["bpm"] - 120), 2)

    def test_vocal_polish_corrects_pitch_and_preserves_duration(self):
        duration = 0.6
        t = np.arange(int(SAMPLE_RATE * duration), dtype=np.float32) / SAMPLE_RATE
        vocal = (0.25 * np.sin(2 * np.pi * 466.16 * t)).astype(np.float32)
        polished = polish_vocal(vocal, SAMPLE_RATE, "C", "major")
        self.assertEqual(polished.shape, vocal.shape)
        self.assertTrue(np.all(np.isfinite(polished)))
        spectrum = np.abs(np.fft.rfft(polished * np.hanning(polished.size)))
        frequencies = np.fft.rfftfreq(polished.size, 1.0 / SAMPLE_RATE)
        pitch = frequencies[int(np.argmax(spectrum))]
        self.assertLess(pitch, 466.16)
        self.assertGreater(pitch, 420.0)

    @patch("core.gemini.as_json")
    def test_ai_vocal_settings_are_bounded(self, ask_model):
        ask_model.return_value = {"compression": 4, "gain_db": -30}
        settings = recommend_vocal_mix({"key": "C", "bpm": 120}, 0.1)
        self.assertEqual(settings, {"compression": 1.0, "gain_db": -6.0})

    def test_produced_beat_has_expected_duration_and_audio(self):
        beat = render_beat({"bpm": 120, "bars": 2, "drums": {
            "kick": [0, 8], "snare": [4, 12], "hat": [0, 4, 8, 12],
        }})
        expected = SAMPLE_RATE * 4
        self.assertLessEqual(abs(beat.size - expected), 1)
        self.assertGreater(float(np.max(np.abs(beat))), 0.1)
        self.assertEqual(from_pcm16(b"\x00").size, 0)

    def test_arrangement_produces_aligned_instrument_tracks(self):
        tracks = render_arrangement({
            "bpm": 120,
            "bars": 16,
            "chords": ["C", "G", "Am", "F"],
        })
        self.assertEqual(set(tracks), {"Drums", "Bass", "Chords", "Melody"})
        lengths = {track.size for track in tracks.values()}
        self.assertEqual(len(lengths), 1)
        self.assertGreater(float(np.max(np.abs(tracks["Bass"]))), 0.0)

    def test_mix_aligns_tracks_and_obeys_mute(self):
        mixed = mix_tracks([
            {"samples": np.array([0.2, 0.2], dtype=np.float32),
             "sample_rate": 2, "volume": 1.0},
            {"samples": np.ones(4, dtype=np.float32),
             "sample_rate": 4, "volume": 1.0, "muted": True},
        ], sample_rate=4)
        self.assertEqual(mixed.size, 4)
        self.assertTrue(np.allclose(mixed, 0.2))

    @patch("core.gemini.as_json")
    def test_song_idea_sanitizes_model_fields(self, ask_model):
        ask_model.return_value = {
            "bpm": 250,
            "bars": 0,
            "chords": "not a list",
            "drums": {"kick": [0, 17, "bad"]},
        }
        idea = produce_song_idea("upbeat funk")
        self.assertEqual(idea["bpm"], 180)
        self.assertEqual(idea["bars"], 16)
        self.assertEqual(idea["chords"], [])
        self.assertEqual(idea["drums"]["kick"], [0])

    @patch("core.gemini.as_json", return_value=None)
    def test_builtin_modern_style_works_without_ai(self, ask_model):
        idea = produce_song_idea("modern trap beat")
        self.assertTrue(idea["generated_locally"])
        self.assertEqual(idea["bpm"], 140)
        self.assertTrue(idea["drums"]["clap"])

    @patch("core.music_studio.importlib.util.find_spec", return_value=None)
    def test_separation_reports_optional_local_dependency(self, find_spec):
        with self.assertRaisesRegex(RuntimeError, "Install the local stem separator"):
            separate_stems("unused.wav", "unused-output")

    @patch("core.music_studio.subprocess.run")
    @patch("core.music_studio.importlib.util.find_spec")
    def test_separation_finds_stems_recursively(self, find_spec, run):
        find_spec.return_value = object()
        run.return_value.returncode = 0
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "song.wav"
            source.write_bytes(b"not-read-by-the-test")
            stem_dir = root / "separated" / "htdemucs" / "song"
            stem_dir.mkdir(parents=True)
            silent = np.zeros(100, dtype=np.float32)
            wav_bytes = to_wav_bytes(silent, 44_100)
            for stem in ("drums", "bass", "vocals", "other"):
                (stem_dir / f"{stem}.wav").write_bytes(wav_bytes)
            tracks = separate_stems(source, root / "separated")
        self.assertEqual(set(tracks), {"Drums", "Bass", "Vocals", "Other"})


if __name__ == "__main__":
    unittest.main()

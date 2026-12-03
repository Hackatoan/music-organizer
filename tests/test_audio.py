"""Offline audio tests with synthetic signals (no ffmpeg/Tidal): python -m unittest discover -s tests"""
import os, sys, tempfile, unittest
os.environ["DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
import audio


def clicks(bpm, sr=audio.SR, secs=20, amp=0.8):
    y = np.zeros(sr * secs, dtype=np.float32)
    for i in range(int(secs * bpm / 60)):
        p = int(i * 60 / bpm * sr); y[p:p + 400] = amp * np.hanning(400)
    return y


class Audio(unittest.TestCase):
    def test_tempo_detected(self):
        self.assertAlmostEqual(audio.features(clicks(120))["bpm"], 120, delta=6)

    def test_loud_busy_vs_quiet_calm(self):
        t = np.arange(audio.SR * 20) / audio.SR
        calm = (0.02 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        loud = clicks(150, amp=0.9) + (0.03 * np.random.RandomState(0).randn(len(t))).astype(np.float32)
        a, b = audio.features(calm), audio.features(loud)
        self.assertGreater(b["rms_db"], a["rms_db"])
        pop = [dict(a, rms_db=a["rms_db"] + i * 0.3, onsets=1 + i * 0.1, bpm=60 + i * 0.3, centroid=300 + i * 50, bass=0.2) for i in range(40)] + [b]
        vibes, acts = audio.moods(b, pop)
        self.assertIn("Energetic", vibes); self.assertIn("Workout", acts)
        vibes, acts = audio.moods(pop[0], pop)
        self.assertIn("Mellow", vibes); self.assertIn("Chill", acts)


if __name__ == "__main__":
    unittest.main()

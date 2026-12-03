"""Listen to a track: decode a short clip with ffmpeg and measure loudness, brightness,
bass, onset density and tempo; then turn library-relative percentiles into vibe/activity
tags. No LLM involved, so moods keep working when Gemini quota is exhausted."""
import subprocess
import numpy as np

SR = 22050
HOP = 512
VIBES = ["Energetic", "Upbeat", "Groovy", "Mellow", "Dark", "Dreamy", "Easygoing"]
MIN_POP = 30   # percentiles are meaningless on tiny libraries


def decode(url, start=40, seconds=25, timeout=60):
    """Mono float32 PCM at SR from `url`. Tries `start` offset, falls back to 0 for short tracks."""
    for ss in (start, 0):
        cmd = ["ffmpeg", "-v", "error", "-ss", str(ss), "-t", str(seconds), "-i", url,
               "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
        out = subprocess.run(cmd, capture_output=True, timeout=timeout).stdout
        if len(out) >= SR * 4 * 8:     # need >= 8 s
            return np.frombuffer(out, dtype=np.float32)
    raise RuntimeError("clip too short or undecodable")


def features(y):
    y = y - y.mean()
    rms = float(np.sqrt(np.mean(y ** 2)) + 1e-9)
    n = (len(y) - 2048) // HOP
    win = np.hanning(2048)
    frames = np.stack([y[i * HOP:i * HOP + 2048] * win for i in range(n)])
    mag = np.abs(np.fft.rfft(frames, axis=1))
    freqs = np.fft.rfftfreq(2048, 1 / SR)
    tot = mag.sum(axis=1) + 1e-9
    centroid = float(np.median((mag * freqs).sum(axis=1) / tot))
    low = float(np.median(mag[:, freqs < 150].sum(axis=1) / tot))
    flux = np.maximum(np.diff(np.log1p(mag), axis=0), 0).sum(axis=1)
    thr = flux.mean() + 0.5 * flux.std()
    peaks = (flux[1:-1] > flux[:-2]) & (flux[1:-1] >= flux[2:]) & (flux[1:-1] > thr)
    onset_rate = float(peaks.sum() / (len(flux) * HOP / SR))
    # tempo: autocorrelation of flux over 60-180 BPM, folded into 70-170
    f = flux - flux.mean()
    ac = np.correlate(f, f, "full")[len(f) - 1:]
    fps = SR / HOP
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 60)
    lag = lo + int(np.argmax(ac[lo:hi])) if hi < len(ac) else lo
    bpm = 60 * fps / lag
    while bpm < 70:
        bpm *= 2
    while bpm > 170:
        bpm /= 2
    return {"rms_db": round(float(20 * np.log10(rms)), 2), "centroid": round(centroid, 1),
            "bass": round(low, 4), "onsets": round(onset_rate, 2), "bpm": round(float(bpm), 1)}


def _pct(pop, key, v):
    arr = np.array([f[key] for f in pop])
    return float((arr < v).sum() + 0.5 * (arr == v).sum()) / len(arr)


def moods(f, pop):
    """-> (vibes, activities) for one feature dict relative to the library `pop` (list of dicts)."""
    loud, bright = _pct(pop, "rms_db", f["rms_db"]), _pct(pop, "centroid", f["centroid"])
    busy, bass, tempo = _pct(pop, "onsets", f["onsets"]), _pct(pop, "bass", f["bass"]), _pct(pop, "bpm", f["bpm"])
    en = 0.4 * loud + 0.3 * busy + 0.3 * tempo
    v = []
    if en >= 0.72: v.append("Energetic")
    if bright >= 0.7 and en >= 0.45: v.append("Upbeat")
    if bass >= 0.7 and busy >= 0.5: v.append("Groovy")
    if en <= 0.28: v.append("Mellow")
    if bright <= 0.28 and en < 0.6: v.append("Dark")
    if busy <= 0.3 and loud < 0.5: v.append("Dreamy")
    vibes = v[:2] or ["Easygoing"]
    a = []
    if en >= 0.68: a.append("Workout")
    if en >= 0.68 and f["bpm"] >= 120: a.append("Running")
    if en >= 0.55 and bass >= 0.6: a.append("Party")
    if en >= 0.6 and bright >= 0.5: a.append("Gaming")
    if 0.4 <= en <= 0.8: a.append("Drive")
    if busy <= 0.4 and 0.2 <= en <= 0.6: a.append("Focus")
    if en <= 0.45 and loud <= 0.6: a.append("Study")
    if en <= 0.4: a.append("Chill")
    if en <= 0.15 and f["bpm"] < 100: a.append("Sleep")
    return vibes, a

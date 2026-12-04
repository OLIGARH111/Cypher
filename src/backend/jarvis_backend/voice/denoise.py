"""Conservative spectral noise attenuation, local and bounded; no cloud processing."""


def denoise(samples, sample_rate=16000):
    import numpy as np
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim != 1 or not np.isfinite(x).all():
        raise ValueError('Invalid audio samples')
    if len(x) < 512:
        return x.copy()
    # Estimate the noise spectrum from quiet frames, not from a presumed silent prefix.
    size, hop = 512, 128
    padding = size + ((-len(x)) % hop)
    padded = np.pad(x, (size, padding))
    frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
    window = np.hanning(size).astype(np.float32)
    spectrum = np.fft.rfft(frames * window, axis=1)
    magnitude = np.abs(spectrum)
    energies = np.mean(frames*frames, axis=1)
    quiet = energies <= np.quantile(energies, 0.2)
    noise = np.median(magnitude[quiet], axis=0)
    gain = np.clip(1.0 - 0.8*noise/(magnitude+1e-8), 0.35, 1.0)
    # Remove rumble below 70 Hz without changing normal speech loudness.
    gain[:, np.fft.rfftfreq(size, 1/sample_rate) < 70] *= 0.25
    reconstructed = np.fft.irfft(spectrum*gain, n=size, axis=1) * window
    out = np.zeros(len(padded), dtype=np.float64)
    weights = np.zeros(len(padded), dtype=np.float64)
    for index, frame in enumerate(reconstructed):
        start = index*hop
        out[start:start+size] += frame
        weights[start:start+size] += window*window
    out = out[size:size+len(x)] / np.maximum(weights[size:size+len(x)],1e-8)
    return np.clip(out, -1, 1).astype(np.float32)

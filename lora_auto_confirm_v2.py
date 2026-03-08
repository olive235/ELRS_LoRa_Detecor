import argparse
import json
from pathlib import Path

import numpy as np


def make_upchirp(ns: int, samp_rate: float, bw: float) -> np.ndarray:
    tsym = ns / samp_rate
    t = np.arange(ns, dtype=np.float64) / samp_rate
    k = bw / tsym
    phase = 2.0 * np.pi * ((-bw / 2.0) * t + 0.5 * k * t * t)
    return np.exp(1j * phase).astype(np.complex64)


def analyze(iq: np.ndarray, samp_rate: float, bw_hz: int, sf: int, min_symbols: int = 4) -> dict:
    ns = int(round(float(samp_rate) * (2 ** int(sf)) / float(bw_hz)))
    if ns <= 0:
        return {"confirmed": False, "title": "LoRa не подтверждено", "details": "bad symbol length"}
    if iq.size < ns * min_symbols:
        return {"confirmed": False, "title": "LoRa не подтверждено", "details": "too few samples"}

    usable_symbols = min(iq.size // ns, 8)
    if usable_symbols < min_symbols:
        return {"confirmed": False, "title": "LoRa не подтверждено", "details": "too few symbols"}

    iq = np.asarray(iq[: usable_symbols * ns], dtype=np.complex64)
    ref = np.conjugate(make_upchirp(ns, samp_rate, bw_hz))

    ratios = []
    bins = []
    energies = []
    for i in range(usable_symbols):
        seg = iq[i * ns : (i + 1) * ns]
        dechirped = seg * ref
        spec = np.fft.fft(dechirped)
        pwr = np.abs(spec) ** 2
        peak_bin = int(np.argmax(pwr))
        peak_val = float(pwr[peak_bin])
        med_val = float(np.median(pwr) + 1e-12)
        ratios.append(peak_val / med_val)
        bins.append(peak_bin)
        energies.append(float(np.mean(np.abs(seg) ** 2)))

    bins = np.array(bins, dtype=np.int32)
    bins_centered = np.where(bins > (ns // 2), bins - ns, bins)
    bin_spread = float(np.std(bins_centered))
    bin_drift = float(np.max(bins_centered) - np.min(bins_centered)) if bins_centered.size else 0.0
    ratio_min = float(np.min(ratios))
    ratio_mean = float(np.mean(ratios))
    energy_mean = float(np.mean(energies))
    energy_cv = float(np.std(energies) / (energy_mean + 1e-12)) if energy_mean > 0 else 999.0
    score = ratio_mean / (1.0 + bin_spread)

    confirmed = bool(
        ratio_min >= 8.6
        and ratio_mean >= 10.5
        and bin_spread <= 2.8
        and bin_drift <= 4.0
        and energy_mean > 1e-9
        and energy_cv <= 0.50
    )
    details = (
        f"bw={bw_hz/1e3:.0f}k sf={sf} symbols={usable_symbols} "
        f"ratio_mean={ratio_mean:.2f} ratio_min={ratio_min:.2f} "
        f"spread={bin_spread:.2f} drift={bin_drift:.2f} energy_cv={energy_cv:.2f}"
    )
    return {
        "confirmed": confirmed,
        "title": "LoRa ПОДТВЕРЖДЕНО" if confirmed else "LoRa не подтверждено",
        "details": details,
        "score": round(score, 3),
        "ratio_mean": round(ratio_mean, 3),
        "ratio_min": round(ratio_min, 3),
        "bin_spread": round(bin_spread, 3),
        "bin_drift": round(bin_drift, 3),
        "energy_cv": round(energy_cv, 3),
        "symbols": int(usable_symbols),
    }


def main():
    p = argparse.ArgumentParser(description="Heuristic second-stage LoRa confirmation for saved IQ snippets")
    p.add_argument("--iq-file", required=True, help="Path to .cfile / complex64 IQ file")
    p.add_argument("--meta-json", required=True, help="Path to JSON metadata file with sample rate, BW and SF")
    args = p.parse_args()

    iq_path = Path(args.iq_file)
    meta_path = Path(args.meta_json)

    if not iq_path.exists():
        raise SystemExit(json.dumps({"confirmed": False, "title": "LoRa не подтверждено", "details": f"IQ file not found: {iq_path}"}, ensure_ascii=False))
    if not meta_path.exists():
        raise SystemExit(json.dumps({"confirmed": False, "title": "LoRa не подтверждено", "details": f"Meta JSON not found: {meta_path}"}, ensure_ascii=False))

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    samp_rate = float(meta.get("sample_rate_sps") or meta.get("wav_sample_rate_hz") or 0)
    bw_hz = int(meta.get("bandwidth_hz") or 0)
    sf = int(meta.get("spreading_factor") or 0)

    if samp_rate <= 0 or bw_hz <= 0 or sf <= 0:
        print(json.dumps({"confirmed": False, "title": "LoRa не подтверждено", "details": "Missing sample_rate_sps / bandwidth_hz / spreading_factor in metadata"}, ensure_ascii=False))
        return

    iq = np.fromfile(str(iq_path), dtype=np.complex64)
    result = analyze(iq, samp_rate=samp_rate, bw_hz=bw_hz, sf=sf)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

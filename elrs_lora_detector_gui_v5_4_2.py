import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from gnuradio import gr, qtgui
from gnuradio.fft import window
import osmosdr
try:
    from gnuradio import iio as gr_iio
except Exception:
    gr_iio = None
import sip
from PyQt5 import QtCore, QtGui, QtWidgets

@dataclass(frozen=True)
class LoraMode:
    bw: int
    sf: int

class GuiBridge(QtCore.QObject):
    log_signal = QtCore.pyqtSignal(str)
    freq_signal = QtCore.pyqtSignal(float)
    status_signal = QtCore.pyqtSignal(str)
    recording_signal = QtCore.pyqtSignal(bool)
    confirm_signal = QtCore.pyqtSignal(bool, str, str)

class BaseSdrControl:
    display_name = "Unknown SDR"

    def __init__(self, block):
        self.block = block

    def set_sample_rate(self, samp_rate: float):
        raise NotImplementedError

    def set_center_freq(self, freq_hz: float, chan: int = 0):
        raise NotImplementedError

    def set_gain(self, gain: float, chan: int = 0):
        raise NotImplementedError

    def set_freq_corr(self, ppm: float, chan: int = 0):
        return False

    def apply_defaults(self, samp_rate: float, center_hz: float, gain: float, ppm: float = 0.0):
        self.set_sample_rate(samp_rate)
        self.set_center_freq(center_hz, 0)
        self.set_gain(gain, 0)
        self.set_freq_corr(ppm, 0)

    def describe(self) -> str:
        return self.display_name


class RtlSdrControl(BaseSdrControl):
    display_name = "RTL-SDR V3 Pro"

    def __init__(self, rtl_args: str):
        self.rtl_args = rtl_args
        super().__init__(osmosdr.source(args=rtl_args))

    def set_sample_rate(self, samp_rate: float):
        self.block.set_sample_rate(float(samp_rate))

    def set_center_freq(self, freq_hz: float, chan: int = 0):
        self.block.set_center_freq(float(freq_hz), int(chan))

    def set_gain(self, gain: float, chan: int = 0):
        try:
            self.block.set_gain_mode(False, int(chan))
        except Exception:
            pass
        self.block.set_gain(float(gain), int(chan))

    def set_freq_corr(self, ppm: float, chan: int = 0):
        try:
            self.block.set_freq_corr(float(ppm), int(chan))
            return True
        except Exception:
            return False

    def apply_defaults(self, samp_rate: float, center_hz: float, gain: float, ppm: float = 0.0):
        super().apply_defaults(samp_rate=samp_rate, center_hz=center_hz, gain=gain, ppm=ppm)
        for meth, args in (
            ("set_dc_offset_mode", (1, 0)),
            ("set_iq_balance_mode", (0, 0)),
            ("set_bandwidth", (0, 0)),
        ):
            try:
                getattr(self.block, meth)(*args)
            except Exception:
                pass

    def describe(self) -> str:
        return f"{self.display_name} | args={self.rtl_args}"


class PlutoSdrControl(BaseSdrControl):
    display_name = "PlutoSDR"

    def __init__(self, uri: str = ""):
        if gr_iio is None:
            raise RuntimeError(
                "PlutoSDR support requires gnuradio.iio / gr-iio. "
                "Install gr-iio in your GNU Radio environment and try again."
            )
        resolved_uri = str(uri).strip()
        if not resolved_uri:
            getter = getattr(gr_iio, "get_pluto_uri", None)
            try:
                resolved_uri = getter() if callable(getter) else "ip:192.168.2.1"
            except Exception:
                resolved_uri = "ip:192.168.2.1"
        self.uri = resolved_uri
        # Use one enabled RX channel; newer gr-iio builds expose Pluto via fmcomms2_source_fc32.
        block = gr_iio.fmcomms2_source_fc32(self.uri, [True, False], 32768)
        super().__init__(block)
        try:
            self.block.set_len_tag_key("packet_len")
        except Exception:
            pass

    def set_sample_rate(self, samp_rate: float):
        self.block.set_samplerate(int(round(float(samp_rate))))
        try:
            self.block.set_filter_params("Auto", "", 0, 0)
        except Exception:
            pass

    def set_center_freq(self, freq_hz: float, chan: int = 0):
        self.block.set_frequency(int(round(float(freq_hz))))

    def set_gain(self, gain: float, chan: int = 0):
        try:
            self.block.set_gain_mode(int(chan), "manual")
        except Exception:
            pass
        self.block.set_gain(int(chan), float(gain))

    def apply_defaults(self, samp_rate: float, center_hz: float, gain: float, ppm: float = 0.0):
        super().apply_defaults(samp_rate=samp_rate, center_hz=center_hz, gain=gain, ppm=ppm)
        for meth, args in (
            ("set_quadrature", (True,)),
            ("set_rfdc", (True,)),
            ("set_bbdc", (True,)),
        ):
            try:
                getattr(self.block, meth)(*args)
            except Exception:
                pass
        try:
            self.block.set_filter_params("Auto", "", 0, 0)
        except Exception:
            pass

    def describe(self) -> str:
        return f"{self.display_name} | uri={self.uri}"


def create_sdr_control(sdr_type: str, rtl_args: str = "rtl=0", pluto_uri: str = "") -> BaseSdrControl:
    sdr_type = str(sdr_type or "rtl").strip().lower()
    if sdr_type == "pluto":
        return PlutoSdrControl(uri=pluto_uri)
    return RtlSdrControl(rtl_args=rtl_args)


class SdrStartupDialog(QtWidgets.QDialog):
    def __init__(self, initial_sdr: str = "rtl", initial_pluto_uri: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Выбор SDR")
        self.setModal(True)
        self.resize(460, 220)

        layout = QtWidgets.QVBoxLayout(self)
        title = QtWidgets.QLabel("Выберите SDR при запуске проекта")
        title.setStyleSheet("font-size: 16px; font-weight: 700; color: #111827;")
        layout.addWidget(title)

        note = QtWidgets.QLabel(
            "RTL-SDR работает через gr-osmosdr. PlutoSDR требует gnuradio.iio / gr-iio."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #374151;")
        layout.addWidget(note)

        form = QtWidgets.QFormLayout()
        self.sdr_combo = QtWidgets.QComboBox()
        self.sdr_combo.addItem("RTL-SDR V3 Pro", "rtl")
        self.sdr_combo.addItem("PlutoSDR", "pluto")
        if gr_iio is None:
            self.sdr_combo.setItemText(1, "PlutoSDR (gr-iio не найден)")
            item = self.sdr_combo.model().item(1)
            if item is not None:
                item.setEnabled(False)

        self.uri_edit = QtWidgets.QLineEdit(str(initial_pluto_uri or ""))
        self.uri_edit.setPlaceholderText("Например: ip:192.168.2.1 или local:")
        form.addRow("Тип SDR:", self.sdr_combo)
        form.addRow("Pluto URI:", self.uri_edit)
        layout.addLayout(form)

        self.status_label = QtWidgets.QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #6b7280;")
        layout.addWidget(self.status_label)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        self.ok_button = buttons.button(QtWidgets.QDialogButtonBox.Ok)
        self.ok_button.setText("Запустить")
        buttons.button(QtWidgets.QDialogButtonBox.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        wanted = str(initial_sdr or "rtl").strip().lower()
        idx = max(0, self.sdr_combo.findData(wanted))
        if wanted == "pluto" and gr_iio is None:
            idx = 0
        self.sdr_combo.setCurrentIndex(idx)
        self.sdr_combo.currentIndexChanged.connect(self._sync_state)
        self._sync_state()

    def _sync_state(self):
        sdr_type = self.selected_sdr_type()
        is_pluto = sdr_type == "pluto"
        self.uri_edit.setEnabled(is_pluto)
        if is_pluto:
            self.status_label.setText("Для Pluto можно оставить URI пустым и попробовать автоопределение.")
        else:
            self.status_label.setText("Для RTL-SDR будут использованы параметры gr-osmosdr из командной строки.")

    def selected_sdr_type(self) -> str:
        return str(self.sdr_combo.currentData() or "rtl")

    def selected_pluto_uri(self) -> str:
        return self.uri_edit.text().strip()

class RssiMeter(gr.sync_block):
    """
    Very lightweight power estimator. Reports approximate dBFS from the current chunk.
    """
    def __init__(self):
        gr.sync_block.__init__(
            self,
            name="rssi_meter",
            in_sig=[np.complex64],
            out_sig=None,
        )
        self._dbfs = -120.0
        self._lock = threading.Lock()

    def get_dbfs(self) -> float:
        with self._lock:
            return float(self._dbfs)

    def work(self, input_items, output_items):
        x = np.asarray(input_items[0], dtype=np.complex64)
        if len(x):
            pwr = float(np.mean(np.abs(x) ** 2) + 1e-15)
            dbfs = 10.0 * np.log10(pwr)
            with self._lock:
                self._dbfs = 0.85 * self._dbfs + 0.15 * dbfs
        return len(x)

class ElrsLoraDetector(gr.sync_block):
    """
    Searches for LoRa/ELRS-like preambles by dechirping candidate symbol windows and
    checking several consistency metrics over repeated symbols.
    """
    def __init__(
        self,
        samp_rate: float,
        modes: List[LoraMode],
        min_symbols: int = 4,
        save_preamble_symbols: int = 4,
        ratio_gate: float = 9.0,
        score_gate: float = 9.0,
        holdoff_sec: float = 0.35,
        adaptive_gate_margin: float = 1.4,
        adaptive_history: int = 48,
        report_cb: Optional[Callable[[dict], None]] = None,
    ):
        gr.sync_block.__init__(
            self,
            name="elrs_lora_detector",
            in_sig=[np.complex64],
            out_sig=None,
        )
        self.samp_rate = float(samp_rate)
        self.modes = list(modes)
        self.min_symbols = int(min_symbols)
        self._save_preamble_symbols = int(save_preamble_symbols) if int(save_preamble_symbols) in (4, 6, 8) else int(min_symbols)
        self.ratio_gate = float(ratio_gate)
        self.score_gate = float(score_gate)
        self.holdoff_sec = float(holdoff_sec)
        self.adaptive_gate_margin = max(0.2, float(adaptive_gate_margin))
        self.adaptive_history = max(12, int(adaptive_history))
        self.report_cb = report_cb

        self._lock = threading.Lock()
        self._cfreq_hz = 0.0
        self._buffer = np.zeros(0, dtype=np.complex64)
        self._last_detection_ts = 0.0
        self._enabled = True

        self._mode_tables: Dict[LoraMode, Dict[str, np.ndarray]] = {}
        self._score_history: Dict[Tuple[int, int], deque] = {}
        self._ratio_history: Dict[Tuple[int, int], deque] = {}
        self._max_ns = 0
        for mode in self.modes:
            ns = int(round(self.samp_rate * (2 ** mode.sf) / mode.bw))
            ref = self._make_upchirp(ns, mode.bw)
            self._mode_tables[mode] = {
                "upchirp_conj": np.conjugate(ref).astype(np.complex64),
                "ns": ns,
            }
            key = (int(mode.bw), int(mode.sf))
            self._score_history[key] = deque(maxlen=self.adaptive_history)
            self._ratio_history[key] = deque(maxlen=self.adaptive_history)
            self._max_ns = max(self._max_ns, ns)

        self._max_buffer_len = max(10 * self._max_ns, int(self.samp_rate * 0.20))

    def set_center_freq(self, cfreq_hz: float) -> None:
        with self._lock:
            self._cfreq_hz = float(cfreq_hz)
            self._buffer = np.zeros(0, dtype=np.complex64)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._buffer = np.zeros(0, dtype=np.complex64)

    def is_enabled(self) -> bool:
        with self._lock:
            return bool(self._enabled)

    def set_preamble_save_symbols(self, symbols: int) -> None:
        symbols = int(symbols)
        if symbols not in (4, 6, 8):
            return
        with self._lock:
            self._save_preamble_symbols = symbols

    def _make_upchirp(self, ns: int, bw: float) -> np.ndarray:
        tsym = ns / self.samp_rate
        t = np.arange(ns, dtype=np.float64) / self.samp_rate
        k = bw / tsym
        phase = 2.0 * np.pi * ((-bw / 2.0) * t + 0.5 * k * t * t)
        return np.exp(1j * phase)

    def _base_ratio_gate_for_mode(self, mode: LoraMode) -> float:
        gate = float(self.ratio_gate)
        if int(mode.bw) >= 500_000:
            gate += 0.4
        if int(mode.sf) >= 8:
            gate += 0.2
        return gate

    def _base_score_gate_for_mode(self, mode: LoraMode) -> float:
        gate = float(self.score_gate)
        if int(mode.sf) >= 8:
            gate += 0.2
        return gate

    def _adaptive_thresholds(self, mode: LoraMode) -> Tuple[float, float]:
        key = (int(mode.bw), int(mode.sf))
        base_ratio = self._base_ratio_gate_for_mode(mode)
        base_score = self._base_score_gate_for_mode(mode)
        ratio_hist = self._ratio_history.get(key)
        score_hist = self._score_history.get(key)
        ratio_gate = base_ratio
        score_gate = base_score
        if ratio_hist is not None and len(ratio_hist) >= 8:
            arr = np.asarray(list(ratio_hist), dtype=np.float64)
            ratio_gate = max(ratio_gate, float(np.median(arr)) + 0.9)
        if score_hist is not None and len(score_hist) >= 8:
            arr = np.asarray(list(score_hist), dtype=np.float64)
            score_gate = max(score_gate, float(np.percentile(arr, 90)) + self.adaptive_gate_margin)
        return ratio_gate, score_gate

    def _update_background(self, mode: LoraMode, result: Optional[dict]) -> None:
        if result is None:
            return
        if float(result.get("spread", 99.0)) > 6.0:
            return
        if float(result.get("energy_mean", 0.0)) <= 1e-12:
            return
        key = (int(mode.bw), int(mode.sf))
        if key in self._score_history:
            self._score_history[key].append(float(result.get("score", 0.0)))
        if key in self._ratio_history:
            self._ratio_history[key].append(float(result.get("mean_ratio", 0.0)))

    def _analyze_mode(self, data: np.ndarray, mode: LoraMode) -> Optional[dict]:
        ns = self._mode_tables[mode]["ns"]
        needed = self.min_symbols * ns
        if len(data) < needed:
            return None

        save_needed = max(needed, self._save_preamble_symbols * ns)
        detect_tail = np.asarray(data[-needed:], dtype=np.complex64).copy()
        save_tail = np.asarray(data[-min(len(data), save_needed):], dtype=np.complex64).copy()
        ref = self._mode_tables[mode]["upchirp_conj"]

        ratios = []
        bins = []
        energies = []

        for i in range(self.min_symbols):
            seg = detect_tail[i * ns : (i + 1) * ns]
            dechirped = seg * ref
            spec = np.fft.fft(dechirped)
            pwr = np.abs(spec) ** 2
            peak_bin = int(np.argmax(pwr))
            peak_val = float(pwr[peak_bin])
            median_val = float(np.median(pwr) + 1e-12)
            ratios.append(peak_val / median_val)
            bins.append(peak_bin)
            energies.append(float(np.mean(np.abs(seg) ** 2)))

        bins = np.asarray(bins, dtype=np.int32)
        bins_centered = np.where(bins > (ns // 2), bins - ns, bins)

        min_ratio = float(np.min(ratios))
        mean_ratio = float(np.mean(ratios))
        spread = float(np.std(bins_centered))
        bin_drift = float(np.max(bins_centered) - np.min(bins_centered)) if bins_centered.size else 0.0
        energy_mean = float(np.mean(energies))
        energy_cv = float(np.std(energies) / (energy_mean + 1e-12)) if energy_mean > 0 else 999.0
        offset_bin = float(np.median(bins_centered))
        offset_hz = offset_bin * self.samp_rate / ns
        score = mean_ratio / (1.0 + spread)
        actual_saved_symbols = int(len(save_tail) // ns) if ns > 0 else 0
        return {
            "score": score,
            "offset_hz": offset_hz,
            "preamble_iq": save_tail,
            "preamble_samples": int(len(save_tail)),
            "symbol_samples": int(ns),
            "preamble_symbols": int(actual_saved_symbols),
            "preamble_symbols_requested": int(self._save_preamble_symbols),
            "detector_symbols": int(self.min_symbols),
            "min_ratio": min_ratio,
            "mean_ratio": mean_ratio,
            "spread": spread,
            "bin_drift": bin_drift,
            "energy_mean": energy_mean,
            "energy_cv": energy_cv,
        }

    def _passes_candidate(self, mode: LoraMode, result: Optional[dict], ratio_gate: float, score_gate: float) -> bool:
        if result is None:
            return False
        if float(result.get("energy_mean", 0.0)) <= 1e-12:
            return False
        if float(result.get("min_ratio", 0.0)) < ratio_gate:
            return False
        if float(result.get("score", 0.0)) < score_gate:
            return False
        if float(result.get("spread", 99.0)) > 2.5:
            return False
        if float(result.get("bin_drift", 99.0)) > 4.0:
            return False
        if float(result.get("energy_cv", 99.0)) > 0.55:
            return False
        return True

    def work(self, input_items, output_items):
        x = np.asarray(input_items[0], dtype=np.complex64)
        with self._lock:
            enabled = bool(self._enabled)
            if enabled:
                self._buffer = np.concatenate((self._buffer, x))
                if len(self._buffer) > self._max_buffer_len:
                    self._buffer = self._buffer[-self._max_buffer_len :]
                data = self._buffer.copy()
            else:
                data = np.zeros(0, dtype=np.complex64)
            cfreq = self._cfreq_hz

        if not enabled:
            return len(x)

        best_result = None
        best_mode = None

        for mode in self.modes:
            result = self._analyze_mode(data, mode)
            ratio_gate, score_gate = self._adaptive_thresholds(mode)
            if self._passes_candidate(mode, result, ratio_gate, score_gate):
                result["ratio_gate_used"] = float(ratio_gate)
                result["score_gate_used"] = float(score_gate)
                if best_result is None or result["score"] > best_result["score"]:
                    best_result = result
                    best_mode = mode
            else:
                self._update_background(mode, result)

        now = time.time()
        if best_mode is not None and best_result is not None:
            if now - self._last_detection_ts >= self.holdoff_sec:
                hit_hz = cfreq + best_result["offset_hz"]
                if self.report_cb is not None:
                    self.report_cb(
                        {
                            "timestamp": now,
                            "center_hz": cfreq,
                            "hit_hz": hit_hz,
                            "bw_hz": best_mode.bw,
                            "sf": best_mode.sf,
                            "score": best_result["score"],
                            "offset_hz": best_result["offset_hz"],
                            "preamble_iq": best_result["preamble_iq"],
                            "preamble_samples": best_result["preamble_samples"],
                            "symbol_samples": best_result["symbol_samples"],
                            "preamble_symbols": best_result["preamble_symbols"],
                            "preamble_symbols_requested": best_result["preamble_symbols_requested"],
                            "detector_symbols": best_result["detector_symbols"],
                            "min_ratio": best_result["min_ratio"],
                            "mean_ratio": best_result["mean_ratio"],
                            "spread": best_result["spread"],
                            "bin_drift": best_result["bin_drift"],
                            "energy_mean": best_result["energy_mean"],
                            "energy_cv": best_result["energy_cv"],
                            "ratio_gate_used": best_result.get("ratio_gate_used", self.ratio_gate),
                            "score_gate_used": best_result.get("score_gate_used", self.score_gate),
                        }
                    )
                self._last_detection_ts = now

        return len(x)

class DetectionCsvLogger:
    def __init__(self, out_dir: Path, csv_name: str, bridge: Optional[GuiBridge] = None):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = self.out_dir / csv_name
        self.bridge = bridge
        self._lock = threading.Lock()
        self._ensure_header()

    def _ensure_header(self):
        if self.csv_path.exists() and self.csv_path.stat().st_size > 0:
            return
        with self.csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "timestamp_iso",
                    "timestamp_unix",
                    "center_hz",
                    "hit_hz",
                    "offset_hz",
                    "bw_hz",
                    "sf",
                    "score",
                    "iq_file",
                    "meta_file",
                    "meta_json_file",
                    "preamble_iq_file",
                    "preamble_wav_file",
                    "preamble_meta_file",
                    "preamble_meta_json_file",
                    "preamble_samples",
                    "preamble_symbols_requested",
                    "preamble_symbols",
                ]
            )

    def append(
        self,
        hit: dict,
        iq_path: Optional[Path],
        meta_path: Optional[Path],
        meta_json_path: Optional[Path],
        preamble_iq_path: Optional[Path],
        preamble_wav_path: Optional[Path],
        preamble_meta_path: Optional[Path],
        preamble_meta_json_path: Optional[Path],
    ):
        row = [
            datetime.fromtimestamp(hit["timestamp"]).isoformat(timespec="milliseconds"),
            f"{hit['timestamp']:.3f}",
            f"{hit['center_hz']:.3f}",
            f"{hit['hit_hz']:.3f}",
            f"{hit['offset_hz']:.3f}",
            str(int(hit["bw_hz"])),
            str(int(hit["sf"])),
            f"{hit['score']:.3f}",
            str(iq_path) if iq_path is not None else "",
            str(meta_path) if meta_path is not None else "",
            str(meta_json_path) if meta_json_path is not None else "",
            str(preamble_iq_path) if preamble_iq_path is not None else "",
            str(preamble_wav_path) if preamble_wav_path is not None else "",
            str(preamble_meta_path) if preamble_meta_path is not None else "",
            str(preamble_meta_json_path) if preamble_meta_json_path is not None else "",
            str(int(hit.get("preamble_samples", 0))),
            str(int(hit.get("preamble_symbols_requested", hit.get("preamble_symbols", 0)))),
            str(int(hit.get("preamble_symbols", 0))),
        ]
        with self._lock:
            with self.csv_path.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(row)
        if self.bridge is not None:
            self.bridge.status_signal.emit(f"CSV updated: {self.csv_path}")

class IqCaptureWriter(gr.sync_block):
    """
    Keeps a rolling pre-trigger buffer and writes a .cfile snippet when armed.
    File format: interleaved complex64 IQ samples compatible with GNU Radio cfile readers.
    """
    def __init__(
        self,
        samp_rate: float,
        out_dir: Path,
        pre_ms: float,
        post_ms: float,
        bridge: Optional[GuiBridge] = None,
        state_cb: Optional[Callable[[bool], None]] = None,
    ):
        gr.sync_block.__init__(
            self,
            name="iq_capture_writer",
            in_sig=[np.complex64],
            out_sig=None,
        )
        self.samp_rate = float(samp_rate)
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.pre_samples = max(1, int(round(self.samp_rate * float(pre_ms) / 1000.0)))
        self.post_samples = max(1, int(round(self.samp_rate * float(post_ms) / 1000.0)))
        self.bridge = bridge
        self.state_cb = state_cb

        self._lock = threading.Lock()
        self._prebuf = np.zeros(0, dtype=np.complex64)
        self._capture = None

    def _build_metadata(self, hit: dict, iq_path: Path) -> dict:
        ts_iso = datetime.fromtimestamp(hit["timestamp"]).isoformat(timespec="milliseconds")
        return {
            "title": "ELRS/LoRa IQ capture metadata",
            "timestamp_iso": ts_iso,
            "timestamp_unix": round(float(hit["timestamp"]), 3),
            "iq_file": iq_path.name,
            "sample_rate_sps": round(float(self.samp_rate), 6),
            "center_hz": round(float(hit["center_hz"]), 3),
            "hit_hz": round(float(hit["hit_hz"]), 3),
            "offset_hz": round(float(hit["offset_hz"]), 3),
            "bandwidth_hz": int(hit["bw_hz"]),
            "spreading_factor": int(hit["sf"]),
            "score": round(float(hit["score"]), 3),
            "pre_ms": round(1000.0 * self.pre_samples / self.samp_rate, 3),
            "post_ms": round(1000.0 * self.post_samples / self.samp_rate, 3),
            "pre_samples": int(self.pre_samples),
            "post_samples": int(self.post_samples),
            "sample_format": "complex64",
            "iq_layout": "interleaved IQ pairs",
            "component_type": "float32",
            "endianness": "little-endian on typical x86/x64 systems",
            "gnu_radio_file_source_item_type": "Complex",
        }

    def _write_metadata(self, hit: dict, iq_path: Path, meta_path: Path, meta_json_path: Path) -> None:
        meta = self._build_metadata(hit, iq_path)
        lines = [
            meta["title"],
            f"timestamp_iso: {meta['timestamp_iso']}",
            f"timestamp_unix: {meta['timestamp_unix']:.3f}",
            f"iq_file: {meta['iq_file']}",
            f"sample_rate_sps: {meta['sample_rate_sps']:.6f}",
            f"center_hz: {meta['center_hz']:.3f}",
            f"hit_hz: {meta['hit_hz']:.3f}",
            f"offset_hz: {meta['offset_hz']:.3f}",
            f"bandwidth_hz: {meta['bandwidth_hz']}",
            f"spreading_factor: {meta['spreading_factor']}",
            f"score: {meta['score']:.3f}",
            f"pre_ms: {meta['pre_ms']:.3f}",
            f"post_ms: {meta['post_ms']:.3f}",
            f"pre_samples: {meta['pre_samples']}",
            f"post_samples: {meta['post_samples']}",
            f"sample_format: {meta['sample_format']}",
            f"iq_layout: {meta['iq_layout']}",
            f"component_type: {meta['component_type']}",
            f"endianness: {meta['endianness']}",
            f"gnu_radio_file_source_item_type: {meta['gnu_radio_file_source_item_type']}",
        ]
        meta_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        meta_json_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def arm_capture(self, hit: dict) -> Tuple[Path, Path, Path]:
        ts = datetime.fromtimestamp(hit["timestamp"])
        stem = (
            f"elrs_{ts.strftime('%Y%m%d_%H%M%S_%f')[:-3]}"
            f"_{hit['hit_hz']/1e6:.3f}MHz_sf{int(hit['sf'])}_bw{int(hit['bw_hz']/1000)}k"
        )
        safe_stem = stem.replace(" ", "_").replace(":", "-")
        path = self.out_dir / f"{safe_stem}.cfile"
        meta_path = self.out_dir / f"{safe_stem}.txt"
        meta_json_path = self.out_dir / f"{safe_stem}.json"
        self._write_metadata(hit, path, meta_path, meta_json_path)

        with self._lock:
            if self._capture is not None:
                try:
                    self._capture["fh"].close()
                except Exception:
                    pass
                self._capture = None

            pre = self._prebuf.copy()
            fh = path.open("wb")
            if len(pre):
                np.asarray(pre, dtype=np.complex64).tofile(fh)
            self._capture = {
                "fh": fh,
                "path": path,
                "remaining": int(self.post_samples),
                "started_at": time.time(),
            }

        if callable(self.state_cb):
            try:
                self.state_cb(True)
            except Exception:
                pass
        if self.bridge is not None:
            self.bridge.log_signal.emit(
                f"[IQ] recording started -> {path.name} | meta {meta_path.name} | json {meta_json_path.name} | pre {self.pre_samples} samp | post {self.post_samples} samp"
            )
        return path, meta_path, meta_json_path

    def close_capture(self):
        with self._lock:
            capture = self._capture
            self._capture = None
        if capture is not None:
            try:
                capture["fh"].flush()
                capture["fh"].close()
            except Exception:
                pass
        if callable(self.state_cb):
            try:
                self.state_cb(False)
            except Exception:
                pass

    def work(self, input_items, output_items):
        x = np.asarray(input_items[0], dtype=np.complex64)
        log_msg = None
        with self._lock:
            if len(x):
                self._prebuf = np.concatenate((self._prebuf, x))
                if len(self._prebuf) > self.pre_samples:
                    self._prebuf = self._prebuf[-self.pre_samples :]

            capture = self._capture
            if capture is not None and len(x):
                nwrite = min(len(x), capture["remaining"])
                if nwrite > 0:
                    np.asarray(x[:nwrite], dtype=np.complex64).tofile(capture["fh"])
                    capture["remaining"] -= nwrite
                if capture["remaining"] <= 0:
                    try:
                        capture["fh"].flush()
                        capture["fh"].close()
                    finally:
                        self._capture = None
                    if callable(self.state_cb):
                        try:
                            self.state_cb(False)
                        except Exception:
                            pass
                    log_msg = f"[IQ] saved -> {capture['path'].name}"
        if log_msg and self.bridge is not None:
            self.bridge.log_signal.emit(log_msg)
        return len(x)

class PreambleCaptureWriter:
    """
    Saves only the IQ segment that triggered the LoRa/ELRS preamble detection.
    This is a short standalone .cfile with matching TXT/JSON metadata.
    """
    def __init__(
        self,
        samp_rate: float,
        out_dir: Path,
        enabled: bool = False,
        wav_enabled: bool = True,
        bridge: Optional[GuiBridge] = None,
    ):
        self.samp_rate = float(samp_rate)
        self.out_dir = Path(out_dir)
        self.enabled = bool(enabled)
        self.wav_enabled = bool(wav_enabled)
        self.bridge = bridge
        self._lock = threading.Lock()
        if self.enabled:
            self.out_dir.mkdir(parents=True, exist_ok=True)

    def set_wav_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.wav_enabled = bool(enabled)

    def _build_metadata(self, hit: dict, iq_path: Path, wav_path: Optional[Path]) -> dict:
        preamble_iq = np.asarray(hit.get("preamble_iq", np.zeros(0, dtype=np.complex64)), dtype=np.complex64)
        preamble_samples = int(hit.get("preamble_samples", len(preamble_iq)))
        preamble_symbols = int(hit.get("preamble_symbols", 0))
        preamble_symbols_requested = int(hit.get("preamble_symbols_requested", preamble_symbols))
        symbol_samples = int(hit.get("symbol_samples", 0))
        duration_ms = 1000.0 * preamble_samples / self.samp_rate if self.samp_rate > 0 else 0.0
        peak = float(np.max(np.abs(np.concatenate((preamble_iq.real, preamble_iq.imag))))) if preamble_iq.size else 0.0
        return {
            "title": "ELRS/LoRa preamble-only IQ capture metadata",
            "capture_kind": "preamble_only",
            "timestamp_iso": datetime.fromtimestamp(hit["timestamp"]).isoformat(timespec="milliseconds"),
            "timestamp_unix": round(float(hit["timestamp"]), 3),
            "iq_file": iq_path.name,
            "wav_file": wav_path.name if wav_path is not None else "",
            "wav_enabled": bool(wav_path is not None),
            "sample_rate_sps": round(float(self.samp_rate), 6),
            "wav_sample_rate_hz": int(round(self.samp_rate)),
            "wav_channels": 2,
            "wav_sample_format": "PCM signed 16-bit stereo",
            "wav_channel_map": "left=I, right=Q",
            "wav_normalization_peak": round(peak, 6),
            "center_hz": round(float(hit["center_hz"]), 3),
            "hit_hz": round(float(hit["hit_hz"]), 3),
            "offset_hz": round(float(hit["offset_hz"]), 3),
            "bandwidth_hz": int(hit["bw_hz"]),
            "spreading_factor": int(hit["sf"]),
            "score": round(float(hit["score"]), 3),
            "preamble_symbols_requested": preamble_symbols_requested,
            "preamble_symbols": preamble_symbols,
            "detector_symbols": int(hit.get("detector_symbols", 4)),
            "symbol_samples": symbol_samples,
            "preamble_samples": preamble_samples,
            "preamble_duration_ms": round(duration_ms, 3),
            "sample_format": "complex64",
            "iq_layout": "interleaved IQ pairs",
            "component_type": "float32",
            "endianness": "little-endian on typical x86/x64 systems",
            "gnu_radio_file_source_item_type": "Complex",
        }

    def _write_wav(self, preamble_iq: np.ndarray, wav_path: Path) -> None:
        iq = np.asarray(preamble_iq, dtype=np.complex64)
        stereo = np.column_stack((iq.real.astype(np.float32), iq.imag.astype(np.float32)))
        peak = float(np.max(np.abs(stereo))) if stereo.size else 0.0
        if peak > 0.0:
            stereo = stereo / peak
        stereo_i16 = np.clip(np.round(stereo * 32767.0), -32768, 32767).astype(np.int16)
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(int(round(self.samp_rate)))
            wf.writeframes(stereo_i16.tobytes())

    def save(self, hit: dict) -> Tuple[Optional[Path], Optional[Path], Optional[Path], Optional[Path]]:
        if not self.enabled:
            return None, None, None, None

        preamble_iq = np.asarray(hit.get("preamble_iq", np.zeros(0, dtype=np.complex64)), dtype=np.complex64)
        if preamble_iq.size == 0:
            return None, None, None, None

        ts = datetime.fromtimestamp(hit["timestamp"])
        stem = (
            f"elrs_{ts.strftime('%Y%m%d_%H%M%S_%f')[:-3]}"
            f"_{hit['hit_hz']/1e6:.3f}MHz_sf{int(hit['sf'])}_bw{int(hit['bw_hz']/1000)}k_preamble"
        )
        safe_stem = stem.replace(" ", "_").replace(":", "-")
        iq_path = self.out_dir / f"{safe_stem}.cfile"
        wav_path = self.out_dir / f"{safe_stem}.wav"
        meta_path = self.out_dir / f"{safe_stem}.txt"
        meta_json_path = self.out_dir / f"{safe_stem}.json"

        with self._lock:
            wav_enabled = bool(self.wav_enabled)

        np.asarray(preamble_iq, dtype=np.complex64).tofile(str(iq_path))
        wav_path_used = wav_path if wav_enabled else None
        if wav_enabled:
            self._write_wav(preamble_iq, wav_path)
        meta = self._build_metadata(hit, iq_path, wav_path_used)
        lines = [
            meta["title"],
            f"capture_kind: {meta['capture_kind']}",
            f"timestamp_iso: {meta['timestamp_iso']}",
            f"timestamp_unix: {meta['timestamp_unix']:.3f}",
            f"iq_file: {meta['iq_file']}",
            f"wav_file: {meta['wav_file']}",
            f"wav_enabled: {str(meta['wav_enabled']).lower()}",
            f"sample_rate_sps: {meta['sample_rate_sps']:.6f}",
            f"wav_sample_rate_hz: {meta['wav_sample_rate_hz']}",
            f"wav_channels: {meta['wav_channels']}",
            f"wav_sample_format: {meta['wav_sample_format']}",
            f"wav_channel_map: {meta['wav_channel_map']}",
            f"wav_normalization_peak: {meta['wav_normalization_peak']:.6f}",
            f"center_hz: {meta['center_hz']:.3f}",
            f"hit_hz: {meta['hit_hz']:.3f}",
            f"offset_hz: {meta['offset_hz']:.3f}",
            f"bandwidth_hz: {meta['bandwidth_hz']}",
            f"spreading_factor: {meta['spreading_factor']}",
            f"score: {meta['score']:.3f}",
            f"preamble_symbols_requested: {meta['preamble_symbols_requested']}",
            f"preamble_symbols: {meta['preamble_symbols']}",
            f"detector_symbols: {meta['detector_symbols']}",
            f"symbol_samples: {meta['symbol_samples']}",
            f"preamble_samples: {meta['preamble_samples']}",
            f"preamble_duration_ms: {meta['preamble_duration_ms']:.3f}",
            f"sample_format: {meta['sample_format']}",
            f"iq_layout: {meta['iq_layout']}",
            f"component_type: {meta['component_type']}",
            f"endianness: {meta['endianness']}",
            f"gnu_radio_file_source_item_type: {meta['gnu_radio_file_source_item_type']}",
        ]
        meta_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        meta_json_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        if self.bridge is not None:
            self.bridge.log_signal.emit(
                f"[PREAMBLE] saved -> {iq_path.name} | wav {wav_path_used.name if wav_path_used is not None else 'disabled'} | meta {meta_path.name} | json {meta_json_path.name} | "
                f"{meta['preamble_symbols']}/{meta['preamble_symbols_requested']} sym | "
                f"{meta['preamble_samples']} samp / {meta['preamble_duration_ms']:.2f} ms"
            )
        return iq_path, wav_path_used, meta_path, meta_json_path

class AutoConfirmRunner:
    def __init__(
        self,
        bridge: GuiBridge,
        script_path: Optional[Path] = None,
        timeout_sec: float = 8.0,
        strong_score_gate: float = 10.5,
    ):
        self.bridge = bridge
        self.timeout_sec = max(1.0, float(timeout_sec))
        self.strong_score_gate = max(8.5, float(strong_score_gate))
        self.strong_ratio_mean = 10.5
        self.strong_ratio_min = 8.6
        self.strong_spread_gate = 2.8
        self.python_exe = sys.executable or "python"
        self.script_path = self._resolve_script(script_path)
        self.enabled = self.script_path is not None and self.script_path.exists()
        self._warned = False
        if self.enabled:
            self.bridge.log_signal.emit(
                f"[CONFIRM] auto confirm script -> {self.script_path} | strong gate score>={self.strong_score_gate:.1f}"
            )
        else:
            self.bridge.log_signal.emit("[CONFIRM] auto confirm disabled: script not found")

    def _resolve_script(self, script_path: Optional[Path]) -> Optional[Path]:
        if script_path is not None:
            p = Path(script_path).expanduser()
            try:
                p = p.resolve()
            except Exception:
                pass
            return p
        for name in ("lora_auto_confirm_v2.py", "lora_auto_confirm.py"):
            candidate = Path(__file__).with_name(name)
            if candidate.exists():
                return candidate.resolve()
        return None

    def request_confirm(self, iq_path: Optional[Path], meta_json_path: Optional[Path], hit: Optional[dict] = None) -> None:
        if not self.enabled:
            if not self._warned:
                self._warned = True
                self.bridge.log_signal.emit("[CONFIRM] skipped: confirm script is not available")
            return
        if iq_path is None or meta_json_path is None:
            self.bridge.log_signal.emit("[CONFIRM] skipped: no IQ/meta file for confirmation")
            return
        thread = threading.Thread(
            target=self._run_confirm,
            args=(Path(iq_path), Path(meta_json_path), dict(hit or {})),
            daemon=True,
        )
        thread.start()

    def _run_confirm(self, iq_path: Path, meta_json_path: Path, hit: dict) -> None:
        cmd = [
            self.python_exe,
            str(self.script_path),
            "--iq-file",
            str(iq_path),
            "--meta-json",
            str(meta_json_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
            )
        except subprocess.TimeoutExpired:
            self.bridge.log_signal.emit(f"[CONFIRM] timeout: {iq_path.name}")
            return
        except Exception as exc:
            self.bridge.log_signal.emit(f"[CONFIRM] launch error: {exc}")
            return

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            msg = stderr or stdout or f"exit code {proc.returncode}"
            self.bridge.log_signal.emit(f"[CONFIRM] analyzer failed: {msg}")
            return

        result = {}
        if stdout:
            try:
                result = json.loads(stdout.splitlines()[-1])
            except Exception:
                result = {"confirmed": False, "title": "LoRa not confirmed", "details": stdout[:240]}

        analyzer_confirmed = bool(result.get("confirmed", False))
        title = str(result.get("title") or ("LoRa ПОДТВЕРЖДЕНО" if analyzer_confirmed else "LoRa не подтверждено"))
        details = str(result.get("details") or "")
        score = result.get("score", None)
        ratio_mean = result.get("ratio_mean", None)
        ratio_min = result.get("ratio_min", None)
        spread = result.get("bin_spread", None)
        extra = f" | score {float(score):.2f}" if isinstance(score, (int, float)) else ""

        strong_confirmed = bool(analyzer_confirmed)
        if strong_confirmed and isinstance(score, (int, float)):
            strong_confirmed = float(score) >= self.strong_score_gate
        if strong_confirmed and isinstance(ratio_mean, (int, float)):
            strong_confirmed = float(ratio_mean) >= self.strong_ratio_mean
        if strong_confirmed and isinstance(ratio_min, (int, float)):
            strong_confirmed = float(ratio_min) >= self.strong_ratio_min
        if strong_confirmed and isinstance(spread, (int, float)):
            strong_confirmed = float(spread) <= self.strong_spread_gate

        if strong_confirmed:
            self.bridge.log_signal.emit(f"[CONFIRM] {title}{extra} | {iq_path.name}")
            self.bridge.confirm_signal.emit(True, title, details)
        else:
            reason = details if details else "без подтверждения"
            if analyzer_confirmed:
                reason = f"слабое подтверждение ниже жёсткого порога: {reason}"
                self.bridge.log_signal.emit(f"[CONFIRM] weak confirm suppressed{extra} | {iq_path.name} | {reason}")
            else:
                self.bridge.log_signal.emit(f"[CONFIRM] LoRa не подтверждено | {iq_path.name} | {reason}")
            self.bridge.confirm_signal.emit(False, "LoRa не подтверждено", reason)


class DetectionManager:
    def __init__(
        self,
        bridge: GuiBridge,
        csv_logger: DetectionCsvLogger,
        iq_writer: IqCaptureWriter,
        preamble_writer: Optional[PreambleCaptureWriter] = None,
        auto_confirmer: Optional[AutoConfirmRunner] = None,
        dedupe_time_sec: float = 0.9,
    ):
        self.bridge = bridge
        self.csv_logger = csv_logger
        self.iq_writer = iq_writer
        self.preamble_writer = preamble_writer
        self.auto_confirmer = auto_confirmer
        self.dedupe_time_sec = max(0.1, float(dedupe_time_sec))
        self._lock = threading.Lock()
        self._recent_hits = deque(maxlen=12)

    def _is_duplicate(self, hit: dict) -> Tuple[bool, Optional[dict]]:
        ts = float(hit.get("timestamp", 0.0))
        bw = int(hit.get("bw_hz", 0))
        sf = int(hit.get("sf", 0))
        hit_hz = float(hit.get("hit_hz", 0.0))
        score = float(hit.get("score", 0.0))
        freq_tol_hz = max(350_000.0, min(1_500_000.0, 2.0 * float(max(bw, 1))))
        for prev in reversed(self._recent_hits):
            if ts - float(prev.get("timestamp", 0.0)) > self.dedupe_time_sec:
                continue
            if int(prev.get("bw_hz", -1)) != bw or int(prev.get("sf", -1)) != sf:
                continue
            prev_hit_hz = float(prev.get("hit_hz", 0.0))
            if abs(prev_hit_hz - hit_hz) > freq_tol_hz:
                continue
            prev_score = float(prev.get("score", 0.0))
            if score <= (prev_score * 1.20 + 0.5):
                return True, prev
        return False, None

    def handle_detection(self, hit: dict):
        ts = time.strftime("%H:%M:%S", time.localtime(hit["timestamp"]))
        with self._lock:
            duplicate, prev = self._is_duplicate(hit)
            if duplicate:
                prev_freq = float(prev.get("hit_hz", 0.0)) / 1e6 if prev is not None else 0.0
                self.bridge.log_signal.emit(
                    f"[DEDUPE] suppressed neighbor hit | {hit['hit_hz']/1e6:.3f} MHz | "
                    f"BW {hit['bw_hz']/1e3:.0f} kHz | SF {hit['sf']} | score {hit['score']:.1f} | "
                    f"near previous {prev_freq:.3f} MHz"
                )
                return
            self._recent_hits.append(
                {
                    "timestamp": float(hit.get("timestamp", 0.0)),
                    "hit_hz": float(hit.get("hit_hz", 0.0)),
                    "bw_hz": int(hit.get("bw_hz", 0)),
                    "sf": int(hit.get("sf", 0)),
                    "score": float(hit.get("score", 0.0)),
                }
            )

        iq_path, meta_path, meta_json_path = self.iq_writer.arm_capture(hit)

        preamble_iq_path = None
        preamble_wav_path = None
        preamble_meta_path = None
        preamble_meta_json_path = None
        if self.preamble_writer is not None:
            preamble_iq_path, preamble_wav_path, preamble_meta_path, preamble_meta_json_path = self.preamble_writer.save(hit)

        self.csv_logger.append(
            hit,
            iq_path,
            meta_path,
            meta_json_path,
            preamble_iq_path,
            preamble_wav_path,
            preamble_meta_path,
            preamble_meta_json_path,
        )
        msg = (
            f"[{ts}] ELRS/LoRa candidate | "
            f"CF {hit['center_hz']/1e6:.3f} MHz | "
            f"HIT {hit['hit_hz']/1e6:.3f} MHz | "
            f"BW {hit['bw_hz']/1e3:.0f} kHz | "
            f"SF {hit['sf']} | "
            f"score {hit['score']:.1f} (gate {float(hit.get('score_gate_used', 0.0)):.1f}) | "
            f"ratio {float(hit.get('mean_ratio', 0.0)):.1f}/{float(hit.get('min_ratio', 0.0)):.1f} | "
            f"spread {float(hit.get('spread', 0.0)):.2f} | "
            f"IQ {iq_path.name} | "
            f"META {meta_path.name} | "
            f"JSON {meta_json_path.name}"
        )
        if preamble_iq_path is not None:
            msg += (
                f" | PREAMBLE {preamble_iq_path.name}"
                f" | WAV {preamble_wav_path.name if preamble_wav_path is not None else '-'}"
                f" ({int(hit.get('preamble_symbols', 0))}/{int(hit.get('preamble_symbols_requested', hit.get('preamble_symbols', 0)))} sym)"
            )
        self.bridge.log_signal.emit(msg)

        if self.auto_confirmer is not None:
            target_iq = preamble_iq_path if preamble_iq_path is not None else iq_path
            target_meta_json = preamble_meta_json_path if preamble_meta_json_path is not None else meta_json_path
            self.auto_confirmer.request_confirm(target_iq, target_meta_json, hit)

def preset_config(name: str) -> Tuple[float, float, float, int]:
    name = name.lower()
    presets = {
        "fullscan": (900e6, 1050e6, 1.6e6, 60),
        "fcc915": (902e6, 928e6, 1.2e6, 80),
        "au915": (915e6, 928e6, 1.2e6, 80),
        "eu868": (863e6, 870e6, 1.0e6, 100),
        "in866": (865e6, 867e6, 0.8e6, 120),
    }
    if name not in presets:
        raise ValueError(f"Unknown preset: {name}")
    return presets[name]

class SweepThread(threading.Thread):
    def __init__(
        self,
        src,
        detector: ElrsLoraDetector,
        bridge: GuiBridge,
        start_hz: float,
        stop_hz: float,
        step_hz: float,
        dwell_ms: int,
    ):
        super().__init__(daemon=True)
        self.src = src
        self.detector = detector
        self.bridge = bridge
        self.start_hz = float(start_hz)
        self.stop_hz = float(stop_hz)
        self.step_hz = float(step_hz)
        self.dwell_ms = int(dwell_ms)
        self.stop_evt = threading.Event()
        self.pause_evt = threading.Event()
        self._cfg_lock = threading.Lock()
        self.freqs = self._make_freqs(self.start_hz, self.stop_hz, self.step_hz)

    def _make_freqs(self, start_hz: float, stop_hz: float, step_hz: float) -> List[float]:
        out = []
        f = float(start_hz)
        step_hz = float(step_hz)
        while f <= float(stop_hz) + 1.0:
            out.append(float(f))
            f += step_hz
        if not out:
            out = [float(start_hz)]
        return out

    def update_scan_range(self, start_hz: float, stop_hz: float, step_hz: Optional[float] = None, dwell_ms: Optional[int] = None):
        with self._cfg_lock:
            self.start_hz = float(start_hz)
            self.stop_hz = float(stop_hz)
            if step_hz is not None:
                self.step_hz = float(step_hz)
            if dwell_ms is not None:
                self.dwell_ms = int(dwell_ms)
            self.freqs = self._make_freqs(self.start_hz, self.stop_hz, self.step_hz)
            start = self.start_hz
            stop = self.stop_hz
            step = self.step_hz
            dwell = self.dwell_ms
        self.bridge.status_signal.emit(
            f"Sweep active: {start/1e6:.3f}-{stop/1e6:.3f} MHz, step {step/1e6:.3f} MHz, dwell {dwell} ms"
        )
        self.bridge.log_signal.emit(
            f"[SWEEP] range -> {start/1e6:.3f}-{stop/1e6:.3f} MHz | center {(0.5*(start+stop))/1e6:.3f} MHz | width {(stop-start)/1e6:.1f} MHz | step {step/1e6:.3f} MHz | dwell {dwell} ms"
        )

    def _snapshot(self):
        with self._cfg_lock:
            return self.start_hz, self.stop_hz, self.step_hz, self.dwell_ms, list(self.freqs)

    def run(self):
        start, stop, step, dwell, _ = self._snapshot()
        self.bridge.status_signal.emit(
            f"Sweep active: {start/1e6:.3f}-{stop/1e6:.3f} MHz, step {step/1e6:.3f} MHz, dwell {dwell} ms"
        )
        while not self.stop_evt.is_set():
            _, _, _, dwell, freqs = self._snapshot()
            for f in freqs:
                if self.stop_evt.is_set():
                    return
                while self.pause_evt.is_set() and not self.stop_evt.is_set():
                    time.sleep(0.05)
                self.src.set_center_freq(f, 0)
                self.detector.set_center_freq(f)
                self.bridge.freq_signal.emit(float(f))
                time.sleep(dwell / 1000.0)

    def stop(self):
        self.stop_evt.set()

    def toggle_pause(self) -> bool:
        if self.pause_evt.is_set():
            self.pause_evt.clear()
            self.bridge.status_signal.emit("Sweep resumed")
            return False
        self.pause_evt.set()
        self.bridge.status_signal.emit("Sweep paused")
        return True

class ElrsGuiTopBlock(gr.top_block, QtWidgets.QWidget):
    def __init__(
        self,
        start_hz: float,
        stop_hz: float,
        step_hz: float,
        dwell_ms: int,
        samp_rate: float,
        gain: float,
        ppm: float,
        sdr_type: str,
        rtl_args: str,
        pluto_uri: str,
        fft_size: int,
        detector_holdoff: float,
        out_dir: Path,
        csv_name: str,
        pre_ms: float,
        post_ms: float,
        save_preamble_only: bool,
        preamble_dir: Path,
        preamble_symbols: int,
        preamble_wav_enabled: bool,
        waterfall_update_ms: int,
        band_center_mhz: Optional[int] = None,
        inspectrum_cmd: str = "inspectrum",
        confirm_script: Optional[Path] = None,
        confirm_timeout_sec: float = 8.0,
        confirm_overlay_ms: int = 3500,
        adaptive_gate_margin: float = 1.4,
        dedupe_time_sec: float = 0.9,
        confirm_score_gate: float = 10.5,
    ):
        gr.top_block.__init__(self, "ELRS LoRa Detector GUI")
        QtWidgets.QWidget.__init__(self)
        self.sdr_type = str(sdr_type or "rtl").strip().lower()
        self.sdr_display_name = "RTL-SDR V3 Pro" if self.sdr_type == "rtl" else "PlutoSDR"
        self.pluto_uri = str(pluto_uri or "").strip()
        self.setWindowTitle(f"ELRS / LoRa Detector v5.4 — {self.sdr_display_name}")
        self.resize(1620, 980)

        self.bridge = GuiBridge()
        self.current_center_hz = start_hz
        self.current_preamble_symbols = int(preamble_symbols) if int(preamble_symbols) in (4, 6, 8) else 4
        self.current_waterfall_ms = int(waterfall_update_ms) if int(waterfall_update_ms) > 0 else 100
        self.current_preamble_wav_enabled = bool(preamble_wav_enabled)
        self.current_waterfall_visible_ms = 0
        self.current_band_center_mhz = int(band_center_mhz) if band_center_mhz in (700, 800, 900) else None
        self.current_band_width_mhz = 100
        self.save_preamble_only = bool(save_preamble_only)
        self.out_dir = Path(out_dir)
        self.csv_path = self.out_dir / csv_name
        self.preamble_dir = Path(preamble_dir)
        self.inspectrum_cmd = str(inspectrum_cmd).strip() if str(inspectrum_cmd).strip() else "inspectrum"
        self.confirm_script = Path(confirm_script).expanduser() if confirm_script is not None else None
        self.confirm_timeout_sec = max(1.0, float(confirm_timeout_sec))
        self.confirm_overlay_ms = max(1000, int(confirm_overlay_ms))
        self.adaptive_gate_margin = max(0.2, float(adaptive_gate_margin))
        self.dedupe_time_sec = max(0.1, float(dedupe_time_sec))
        self.confirm_score_gate = max(8.5, float(confirm_score_gate))
        self.detection_count = 0
        self.true_detection_count = 0
        self.log_records: List[str] = []
        self.scan_running = False
        self.recording_active = False
        self._initial_scan_cfg = (float(start_hz), float(stop_hz), float(step_hz), int(dwell_ms))

        self._build_ui()

        self.bridge.log_signal.connect(self._append_log)
        self.bridge.freq_signal.connect(self._set_center_label)
        self.bridge.status_signal.connect(self._set_status_label)
        self.bridge.recording_signal.connect(self._set_recording_state)
        self.bridge.confirm_signal.connect(self._on_confirm_result)

        self.sdr_control = create_sdr_control(
            sdr_type=self.sdr_type,
            rtl_args=rtl_args,
            pluto_uri=self.pluto_uri,
        )
        self.src = self.sdr_control.block
        self.sdr_control.apply_defaults(
            samp_rate=samp_rate,
            center_hz=start_hz,
            gain=gain,
            ppm=ppm,
        )
        self.bridge.log_signal.emit(f"[SDR] {self.sdr_control.describe()}")

        modes = [
            LoraMode(250_000, 5),
            LoraMode(250_000, 6),
            LoraMode(250_000, 7),
            LoraMode(250_000, 8),
            LoraMode(500_000, 5),
            LoraMode(500_000, 6),
            LoraMode(500_000, 7),
            LoraMode(500_000, 8),
            LoraMode(500_000, 9),
        ]

        self.rssi = RssiMeter()
        self.csv_logger = DetectionCsvLogger(out_dir=self.out_dir, csv_name=csv_name, bridge=self.bridge)
        self.iq_writer = IqCaptureWriter(
            samp_rate=samp_rate,
            out_dir=self.out_dir,
            pre_ms=pre_ms,
            post_ms=post_ms,
            bridge=self.bridge,
            state_cb=lambda active: self.bridge.recording_signal.emit(bool(active)),
        )
        self.preamble_writer = PreambleCaptureWriter(
            samp_rate=samp_rate,
            out_dir=preamble_dir,
            enabled=save_preamble_only,
            wav_enabled=preamble_wav_enabled,
            bridge=self.bridge,
        )
        self.auto_confirmer = AutoConfirmRunner(
            bridge=self.bridge,
            script_path=self.confirm_script,
            timeout_sec=self.confirm_timeout_sec,
            strong_score_gate=self.confirm_score_gate,
        )
        self.det_manager = DetectionManager(
            bridge=self.bridge,
            csv_logger=self.csv_logger,
            iq_writer=self.iq_writer,
            preamble_writer=self.preamble_writer,
            auto_confirmer=self.auto_confirmer,
            dedupe_time_sec=self.dedupe_time_sec,
        )
        self.bridge.log_signal.emit(
            f"[FILTER] adaptive threshold margin {self.adaptive_gate_margin:.1f} | dedupe {int(self.dedupe_time_sec*1000)} ms | confirm gate {self.confirm_score_gate:.1f}"
        )

        self.detector = ElrsLoraDetector(
            samp_rate=samp_rate,
            modes=modes,
            min_symbols=4,
            save_preamble_symbols=self.current_preamble_symbols,
            ratio_gate=9.0,
            score_gate=9.0,
            holdoff_sec=detector_holdoff,
            adaptive_gate_margin=self.adaptive_gate_margin,
            report_cb=self.det_manager.handle_detection,
        )

        self.freq_sink = qtgui.freq_sink_c(
            fft_size,
            window.WIN_BLACKMAN_hARRIS,
            0.0,
            samp_rate,
            "Spectrum",
            1,
            None,
        )
        self.freq_sink.set_update_time(0.10)
        self.freq_sink.enable_grid(True)
        self.freq_sink.set_fft_average(0.20)
        self._safe_qtgui_call(self.freq_sink, "enable_axis_labels", True)
        self._safe_qtgui_call(self.freq_sink, "set_plot_pos_half", False)

        self.wfall_sink = qtgui.waterfall_sink_c(
            1024,
            window.WIN_BLACKMAN_hARRIS,
            0.0,
            samp_rate,
            "Waterfall",
            1,
            None,
        )
        self.wfall_sink.set_update_time(self.current_waterfall_ms / 1000.0)
        self.wfall_sink.enable_grid(False)
        self._safe_qtgui_call(self.wfall_sink, "enable_axis_labels", True)
        self._safe_qtgui_call(self.wfall_sink, "set_intensity_range", -140, 10)

        self._embed_sink(self.freq_sink, self.spectrum_container)
        self._embed_sink(self.wfall_sink, self.waterfall_container)
        self._place_confirm_overlay()

        self.connect((self.src, 0), (self.detector, 0))
        self.connect((self.src, 0), (self.rssi, 0))
        self.connect((self.src, 0), (self.iq_writer, 0))
        self.connect((self.src, 0), (self.freq_sink, 0))
        self.connect((self.src, 0), (self.wfall_sink, 0))

        self.sweeper = SweepThread(
            src=self.sdr_control,
            detector=self.detector,
            bridge=self.bridge,
            start_hz=start_hz,
            stop_hz=stop_hz,
            step_hz=step_hz,
            dwell_ms=dwell_ms,
        )
        self._refresh_summary_labels()
        self._update_detection_labels()
        self.bridge.status_signal.emit(f"Готово: {self.sdr_display_name}")

        self.stats_timer = QtCore.QTimer(self)
        self.stats_timer.timeout.connect(self._poll_stats)
        self.stats_timer.start(250)

        self.start_button.clicked.connect(self._start_scan)
        self.stop_button.clicked.connect(self._stop_scan)
        self.pause_button.clicked.connect(self._toggle_pause)
        self.clear_button.clicked.connect(self._clear_log)
        self.choose_out_button.clicked.connect(self._choose_output_dir)
        self.open_out_button.clicked.connect(lambda: self._open_path(self.out_dir))
        self.open_preamble_button.clicked.connect(lambda: self._open_path(self.preamble_dir))
        self.inspectrum_button.clicked.connect(self._open_latest_preamble_in_inspectrum)
        self.exit_button.clicked.connect(self.close)
        self.preamble_combo.currentTextChanged.connect(self._on_preamble_symbols_changed)
        self.preamble_wav_combo.currentTextChanged.connect(self._on_preamble_wav_changed)
        self.waterfall_combo.currentTextChanged.connect(self._on_waterfall_ms_changed)
        self.band_combo.currentTextChanged.connect(self._on_band_center_changed)
        self.log_filter_combo.currentTextChanged.connect(self._refresh_log_view)

        self._refresh_output_path_labels()
        wav_state = "on" if self.current_preamble_wav_enabled else "off"
        band_state = (
            f" | 100 MHz band centered at {self.current_band_center_mhz} MHz"
            if self.current_band_center_mhz in (700, 800, 900)
            else ""
        )
        self._set_scan_state(False)
        self._set_recording_state(False)
        self.bridge.status_signal.emit(
            f"Готово к запуску | преамбула {self.current_preamble_symbols} симв. | wav {wav_state} | водопад {self.current_waterfall_ms} мс/линия | подтверждение {self.confirm_overlay_ms} мс{band_state}"
        )

    def _safe_qtgui_call(self, obj, method_name, *args):
        method = getattr(obj, method_name, None)
        if callable(method):
            try:
                return method(*args)
            except Exception:
                return None
        return None

    def _apply_friendly_style(self):
        self.setStyleSheet("""
            QWidget {
                background: #0f172a;
                color: #e5e7eb;
                font-size: 11pt;
            }
            QGroupBox {
                border: 1px solid #334155;
                border-radius: 12px;
                margin-top: 12px;
                padding-top: 12px;
                background: #111827;
                font-weight: 700;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 6px;
                color: #e2e8f0;
            }
            QPushButton {
                background: #0b5ed7;
                color: #ffffff;
                border: 2px solid #083b91;
                border-radius: 10px;
                padding: 10px 16px;
                font-weight: 800;
                min-height: 22px;
            }
            QPushButton:hover {
                background: #0a58ca;
                border: 2px solid #072d6a;
            }
            QPushButton:pressed {
                background: #084298;
                border: 2px solid #052c65;
            }
            QPushButton:disabled {
                background: #64748b;
                color: #f8fafc;
                border: 2px solid #475569;
            }
            QComboBox, QLineEdit, QPlainTextEdit {
                background: #ffffff;
                color: #111827;
                border: 2px solid #334155;
                border-radius: 10px;
                padding: 6px 8px;
                selection-background-color: #bfdbfe;
                selection-color: #111827;
            }
            QComboBox QAbstractItemView {
                background: #ffffff;
                color: #111827;
                border: 2px solid #334155;
                selection-background-color: #bfdbfe;
                selection-color: #111827;
            }
            QTabWidget::pane {
                border: 1px solid #334155;
                border-radius: 12px;
                top: -1px;
                background: #111827;
            }
            QTabBar::tab {
                background: #1f2937;
                color: #e5e7eb;
                border: 1px solid #334155;
                border-bottom: none;
                border-top-left-radius: 10px;
                border-top-right-radius: 10px;
                padding: 8px 14px;
                margin-right: 4px;
                font-weight: 700;
            }
            QTabBar::tab:selected {
                background: #0b5ed7;
                color: #ffffff;
                border-color: #083b91;
            }
            QTabBar::tab:hover {
                background: #2563eb;
                color: #ffffff;
            }
            QCheckBox {
                color: #f8fafc;
                font-weight: 700;
                spacing: 8px;
            }
            QLabel[role="card"] {
                background: #111827;
                border: 1px solid #334155;
                border-radius: 14px;
                padding: 10px 12px;
            }
            QLabel[role="value"] {
                font-size: 15pt;
                font-weight: 700;
                color: #f8fafc;
            }
            QLabel[role="caption"] {
                color: #94a3b8;
                font-size: 9.5pt;
            }
            QLabel[role="muted"] {
                color: #94a3b8;
            }
        """)

    def _make_info_card(self, title: str, value: str):
        box = QtWidgets.QFrame()
        box.setProperty("role", "card")
        layout = QtWidgets.QVBoxLayout(box)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        title_lbl = QtWidgets.QLabel(title)
        title_lbl.setProperty("role", "caption")
        value_lbl = QtWidgets.QLabel(value)
        value_lbl.setProperty("role", "value")
        value_lbl.setWordWrap(True)
        layout.addWidget(title_lbl)
        layout.addWidget(value_lbl)
        return box, value_lbl


    def _build_ui(self):
        self._apply_friendly_style()
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        title_row = QtWidgets.QHBoxLayout()
        title_col = QtWidgets.QVBoxLayout()
        title_col.setSpacing(2)
        title_lbl = QtWidgets.QLabel("ELRS / LoRa Detector")
        title_lbl.setStyleSheet("font-size: 20pt; font-weight: 800; color: #f8fafc;")
        subtitle_lbl = QtWidgets.QLabel("Дружественный интерфейс для обзора диапазона, записи IQ и анализа преамбулы")
        subtitle_lbl.setProperty("role", "muted")
        title_col.addWidget(title_lbl)
        title_col.addWidget(subtitle_lbl)
        title_row.addLayout(title_col, 1)

        version_badge = QtWidgets.QLabel("v5.4.2")
        version_badge.setStyleSheet("background:#0b5ed7; color:white; padding:6px 10px; border-radius:12px; font-weight:700;")
        title_row.addWidget(version_badge, 0, QtCore.Qt.AlignRight | QtCore.Qt.AlignTop)
        outer.addLayout(title_row)

        cards_row = QtWidgets.QHBoxLayout()
        cards_row.setSpacing(10)
        self.status_card, self.status_label = self._make_info_card("Состояние поиска", "Остановлено")
        card2, self.center_label = self._make_info_card("Текущая частота", "—")
        card3, self.rssi_label = self._make_info_card("Уровень сигнала", "—")
        card4, self.detection_label = self._make_info_card("Срабатываний", "0")
        card5, self.true_detection_label = self._make_info_card("Истинных", "0")
        self.recording_card, self.recording_label = self._make_info_card("Запись IQ", "Нет записи")
        for card in (self.status_card, card2, card3, card4, card5, self.recording_card):
            cards_row.addWidget(card, 1)
        outer.addLayout(cards_row)

        body_split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        body_split.setChildrenCollapsible(False)
        body_split.setHandleWidth(8)

        control_scroll = QtWidgets.QScrollArea()
        control_scroll.setWidgetResizable(True)
        control_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        control_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        control_widget = QtWidgets.QWidget()
        control_layout = QtWidgets.QVBoxLayout(control_widget)
        control_layout.setContentsMargins(0, 0, 6, 0)
        control_layout.setSpacing(10)

        action_group = QtWidgets.QGroupBox("Быстрые действия")
        action_layout = QtWidgets.QVBoxLayout(action_group)
        self.start_button = QtWidgets.QPushButton("Начать поиск ELRS")
        self.start_button.setMinimumHeight(48)
        self.start_button.setStyleSheet("QPushButton {background:#16a34a; color:#ffffff; border:2px solid #166534; border-radius:12px; padding:12px; font-weight:800; font-size:14pt;} QPushButton:hover {background:#22c55e; border:2px solid #166534;} QPushButton:pressed {background:#15803d; border:2px solid #14532d;}")
        row = QtWidgets.QHBoxLayout()
        self.stop_button = QtWidgets.QPushButton("Стоп")
        self.pause_button = QtWidgets.QPushButton("Пауза")
        self.stop_button.setStyleSheet("QPushButton {background:#dc2626; color:#ffffff; border:2px solid #991b1b; border-radius:12px; padding:10px 16px; font-weight:800;} QPushButton:hover {background:#ef4444; border:2px solid #991b1b;} QPushButton:pressed {background:#b91c1c; border:2px solid #7f1d1d;}")
        self.pause_button.setStyleSheet("QPushButton {background:#d97706; color:#ffffff; border:2px solid #92400e; border-radius:12px; padding:10px 16px; font-weight:800;} QPushButton:hover {background:#f59e0b; border:2px solid #92400e;} QPushButton:pressed {background:#b45309; border:2px solid #78350f;}")
        self.stop_button.setMinimumHeight(40)
        self.pause_button.setMinimumHeight(40)
        row.addWidget(self.stop_button)
        row.addWidget(self.pause_button)
        action_layout.addWidget(self.start_button)
        action_layout.addLayout(row)
        control_layout.addWidget(action_group)

        summary_group = QtWidgets.QGroupBox("Обзор")
        summary_layout = QtWidgets.QVBoxLayout(summary_group)
        self.range_value = QtWidgets.QLabel("—")
        self.range_value.setWordWrap(True)
        self.range_value.setProperty("role", "muted")
        self.capture_value = QtWidgets.QLabel("—")
        self.capture_value.setWordWrap(True)
        self.capture_value.setProperty("role", "muted")
        self.last_event_value = QtWidgets.QLabel("Пока нет событий")
        self.last_event_value.setWordWrap(True)
        self.last_event_value.setProperty("role", "muted")
        summary_layout.addWidget(QtWidgets.QLabel("Диапазон обзора"))
        summary_layout.addWidget(self.range_value)
        summary_layout.addSpacing(4)
        summary_layout.addWidget(QtWidgets.QLabel("Режим записи"))
        summary_layout.addWidget(self.capture_value)
        summary_layout.addSpacing(4)
        summary_layout.addWidget(QtWidgets.QLabel("Последнее событие"))
        summary_layout.addWidget(self.last_event_value)

        scan_group = QtWidgets.QGroupBox("Сканирование")
        scan_form = QtWidgets.QFormLayout(scan_group)
        scan_form.setLabelAlignment(QtCore.Qt.AlignLeft)
        scan_form.setFormAlignment(QtCore.Qt.AlignTop)
        self.band_combo = QtWidgets.QComboBox()
        self.band_combo.addItems(["Custom", "700", "800", "900"])
        band_text = str(getattr(self, "current_band_center_mhz", "Custom")) if getattr(self, "current_band_center_mhz", None) in (700, 800, 900) else "Custom"
        band_idx = self.band_combo.findText(band_text)
        if band_idx >= 0:
            self.band_combo.setCurrentIndex(band_idx)
        self.waterfall_combo = QtWidgets.QComboBox()
        self.waterfall_combo.addItems(["20", "50", "100", "200", "500", "1000"])
        wf_idx = self.waterfall_combo.findText(str(getattr(self, "current_waterfall_ms", 100)))
        if wf_idx >= 0:
            self.waterfall_combo.setCurrentIndex(wf_idx)
        scan_form.addRow("Центр окна 100 МГц", self.band_combo)
        scan_form.addRow("Водопад, мс/линия", self.waterfall_combo)

        capture_group = QtWidgets.QGroupBox("Преамбула и запись")
        capture_form = QtWidgets.QFormLayout(capture_group)
        self.preamble_combo = QtWidgets.QComboBox()
        self.preamble_combo.addItems(["4", "6", "8"])
        idx = self.preamble_combo.findText(str(getattr(self, "current_preamble_symbols", 4)))
        if idx >= 0:
            self.preamble_combo.setCurrentIndex(idx)
        self.preamble_wav_combo = QtWidgets.QComboBox()
        self.preamble_wav_combo.addItems(["ON", "OFF"])
        self.preamble_wav_combo.setCurrentIndex(0 if bool(getattr(self, "current_preamble_wav_enabled", True)) else 1)
        self.preamble_wav_combo.setEnabled(bool(getattr(self, "save_preamble_only", False)))
        self.preamble_mode_label = QtWidgets.QLabel("Отдельная запись преамбулы включена" if bool(getattr(self, "save_preamble_only", False)) else "Отдельная запись преамбулы выключена")
        self.preamble_mode_label.setWordWrap(True)
        self.preamble_mode_label.setProperty("role", "muted")
        capture_form.addRow("Сохранять символов", self.preamble_combo)
        capture_form.addRow("WAV экспорт", self.preamble_wav_combo)
        capture_form.addRow(self.preamble_mode_label)

        files_group = QtWidgets.QGroupBox("Файлы")
        files_layout = QtWidgets.QVBoxLayout(files_group)
        self.out_dir_label = QtWidgets.QLabel("Output dir: ---")
        self.csv_label = QtWidgets.QLabel("CSV log: ---")
        self.out_dir_label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.csv_label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.out_dir_label.setWordWrap(True)
        self.csv_label.setWordWrap(True)
        self.choose_out_button = QtWidgets.QPushButton("Выбрать папку сохранения")
        self.open_out_button = QtWidgets.QPushButton("Открыть папку захватов")
        self.open_preamble_button = QtWidgets.QPushButton("Открыть папку преамбул")
        files_layout.addWidget(self.out_dir_label)
        files_layout.addWidget(self.csv_label)
        files_layout.addWidget(self.choose_out_button)
        files_layout.addWidget(self.open_out_button)
        files_layout.addWidget(self.open_preamble_button)

        analysis_group = QtWidgets.QGroupBox("Анализ")
        analysis_layout = QtWidgets.QVBoxLayout(analysis_group)
        self.inspectrum_button = QtWidgets.QPushButton("Открыть последнюю преамбулу в Inspectrum")
        self.exit_button = QtWidgets.QPushButton("Выход")
        analysis_tip = QtWidgets.QLabel("Кнопка запускает последний сохранённый файл *_preamble.cfile в Inspectrum.")
        analysis_tip.setWordWrap(True)
        analysis_tip.setProperty("role", "muted")
        analysis_layout.addWidget(self.inspectrum_button)
        analysis_layout.addWidget(analysis_tip)
        analysis_layout.addWidget(self.exit_button)

        help_group = QtWidgets.QGroupBox("Подсказки")
        help_layout = QtWidgets.QVBoxLayout(help_group)
        help_text = QtWidgets.QLabel(
            "• Для ELRS обычно удобнее начинать с узкого домена вроде FCC915.\n"
            "• Для стабильной работы RTL-SDR оставляйте sample rate около 2.0 MS/s.\n"
            "• Для коротких образцов включайте запись только преамбулы."
        )
        help_text.setWordWrap(True)
        help_text.setProperty("role", "muted")
        help_layout.addWidget(help_text)

        tabs = QtWidgets.QTabWidget()
        tabs.setDocumentMode(True)
        tab_search = QtWidgets.QWidget()
        tab_search_layout = QtWidgets.QVBoxLayout(tab_search)
        tab_search_layout.setContentsMargins(8, 8, 8, 8)
        tab_search_layout.setSpacing(10)
        tab_search_layout.addWidget(summary_group)
        tab_search_layout.addWidget(scan_group)
        tab_search_layout.addStretch(1)

        tab_capture = QtWidgets.QWidget()
        tab_capture_layout = QtWidgets.QVBoxLayout(tab_capture)
        tab_capture_layout.setContentsMargins(8, 8, 8, 8)
        tab_capture_layout.setSpacing(10)
        tab_capture_layout.addWidget(capture_group)
        tab_capture_layout.addStretch(1)

        tab_files = QtWidgets.QWidget()
        tab_files_layout = QtWidgets.QVBoxLayout(tab_files)
        tab_files_layout.setContentsMargins(8, 8, 8, 8)
        tab_files_layout.setSpacing(10)
        tab_files_layout.addWidget(files_group)
        tab_files_layout.addStretch(1)

        tab_analysis = QtWidgets.QWidget()
        tab_analysis_layout = QtWidgets.QVBoxLayout(tab_analysis)
        tab_analysis_layout.setContentsMargins(8, 8, 8, 8)
        tab_analysis_layout.setSpacing(10)
        tab_analysis_layout.addWidget(analysis_group)
        tab_analysis_layout.addStretch(1)

        tab_help = QtWidgets.QWidget()
        tab_help_layout = QtWidgets.QVBoxLayout(tab_help)
        tab_help_layout.setContentsMargins(8, 8, 8, 8)
        tab_help_layout.setSpacing(10)
        tab_help_layout.addWidget(help_group)
        tab_help_layout.addStretch(1)

        tabs.addTab(tab_search, "Поиск")
        tabs.addTab(tab_capture, "Запись")
        tabs.addTab(tab_files, "Файлы")
        tabs.addTab(tab_analysis, "Анализ")
        tabs.addTab(tab_help, "Подсказки")

        control_layout.addWidget(action_group)
        control_layout.addWidget(tabs, 1)

        control_scroll.setWidget(control_widget)
        control_scroll.setMinimumWidth(390)
        control_scroll.setMaximumWidth(450)

        right_widget = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        self.spectrum_container = QtWidgets.QWidget()
        self.spectrum_container.setLayout(QtWidgets.QVBoxLayout())
        self.spectrum_container.layout().setContentsMargins(0, 0, 0, 0)
        self.spectrum_container.installEventFilter(self)
        self.spectrum_overlay = QtWidgets.QLabel(self.spectrum_container)
        self.spectrum_overlay.setAlignment(QtCore.Qt.AlignCenter)
        self.spectrum_overlay.setWordWrap(True)
        self.spectrum_overlay.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)
        self.spectrum_overlay.setStyleSheet("background: rgba(2, 6, 23, 215); color: #f8fafc; border: 3px solid #22c55e; border-radius: 18px; padding: 18px; font-size: 24pt; font-weight: 900;")
        self.spectrum_overlay.hide()
        self.confirm_overlay_timer = QtCore.QTimer(self)
        self.confirm_overlay_timer.setSingleShot(True)
        self.confirm_overlay_timer.timeout.connect(self._hide_confirm_overlay)
        spectrum_group = QtWidgets.QGroupBox("Спектр")
        spectrum_layout = QtWidgets.QVBoxLayout(spectrum_group)
        spectrum_layout.addWidget(self.spectrum_container)

        self.waterfall_container = QtWidgets.QWidget()
        self.waterfall_container.setLayout(QtWidgets.QVBoxLayout())
        self.waterfall_container.layout().setContentsMargins(0, 0, 0, 0)
        waterfall_group = QtWidgets.QGroupBox("Водопад")
        waterfall_layout = QtWidgets.QVBoxLayout(waterfall_group)
        waterfall_layout.addWidget(self.waterfall_container)

        plots_split = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        plots_split.setChildrenCollapsible(False)
        plots_split.addWidget(spectrum_group)
        plots_split.addWidget(waterfall_group)
        plots_split.setSizes([360, 360])

        log_group = QtWidgets.QGroupBox("Журнал событий")
        log_layout = QtWidgets.QVBoxLayout(log_group)
        log_toolbar = QtWidgets.QHBoxLayout()
        filter_label = QtWidgets.QLabel("Показывать:")
        self.log_filter_combo = QtWidgets.QComboBox()
        self.log_filter_combo.addItems(["Все", "Только детекции", "Только запись", "Только ошибки"])
        self.clear_button = QtWidgets.QPushButton("Очистить журнал")
        self.clear_button.setStyleSheet("QPushButton {background:#475569; color:#ffffff; border:2px solid #334155; border-radius:10px; padding:8px 14px; font-weight:800;} QPushButton:hover {background:#64748b;} QPushButton:pressed {background:#334155;}")
        log_toolbar.addWidget(filter_label)
        log_toolbar.addWidget(self.log_filter_combo, 1)
        log_toolbar.addWidget(self.clear_button)
        self.log_box = QtWidgets.QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Здесь будут появляться срабатывания, записи IQ и сообщения об ошибках.")
        log_layout.addLayout(log_toolbar)
        log_layout.addWidget(self.log_box)

        right_layout.addWidget(plots_split, 4)
        right_layout.addWidget(log_group, 2)

        body_split.addWidget(control_scroll)
        body_split.addWidget(right_widget)
        body_split.setSizes([410, 1180])
        outer.addWidget(body_split, 1)
    def eventFilter(self, obj, event):
        if obj is getattr(self, "spectrum_container", None) and event.type() in (QtCore.QEvent.Resize, QtCore.QEvent.Show):
            self._place_confirm_overlay()
        return QtWidgets.QWidget.eventFilter(self, obj, event)

    def _place_confirm_overlay(self):
        overlay = getattr(self, "spectrum_overlay", None)
        parent = getattr(self, "spectrum_container", None)
        if overlay is None or parent is None:
            return
        pw = max(360, parent.width())
        ph = max(140, parent.height())
        w = min(max(360, int(pw * 0.72)), pw - 24 if pw > 48 else pw)
        h = min(max(96, int(ph * 0.28)), ph - 24 if ph > 48 else ph)
        x = max(12, (pw - w) // 2)
        y = max(12, (ph - h) // 2)
        overlay.setGeometry(int(x), int(y), int(w), int(h))
        overlay.raise_()

    def _show_confirm_overlay(self, text: str, ok: bool = True):
        overlay = getattr(self, "spectrum_overlay", None)
        if overlay is None:
            return
        border = "#22c55e" if ok else "#ef4444"
        overlay.setStyleSheet(
            f"background: rgba(2, 6, 23, 215); color: #f8fafc; border: 3px solid {border}; border-radius: 18px; padding: 18px; font-size: 24pt; font-weight: 900;"
        )
        overlay.setText(text)
        self._place_confirm_overlay()
        overlay.show()
        overlay.raise_()
        self.confirm_overlay_timer.start(self.confirm_overlay_ms)

    def _hide_confirm_overlay(self):
        overlay = getattr(self, "spectrum_overlay", None)
        if overlay is not None:
            overlay.hide()

    def _on_confirm_result(self, confirmed: bool, title: str, details: str):
        if confirmed:
            self.true_detection_count += 1
            self._update_detection_labels()
            self._show_confirm_overlay(title or "LoRa ПОДТВЕРЖДЕНО", ok=True)
            self.last_event_value.setText(self._format_last_event(f"{title} {details}".strip()))
        else:
            self._show_confirm_overlay(title or "LoRa не подтверждено", ok=False)
            self.last_event_value.setText(self._format_last_event(f"{title} {details}".strip()))

    def _format_last_event(self, text: str) -> str:
        clean = " ".join(str(text).split())
        return clean if len(clean) <= 140 else (clean[:137] + "...")

    def _refresh_summary_labels(self):
        sweeper = getattr(self, "sweeper", None)
        if sweeper is not None:
            start_hz, stop_hz, step_hz, dwell_ms, _ = sweeper._snapshot()
        else:
            start_hz, stop_hz, step_hz, dwell_ms = getattr(self, "_initial_scan_cfg", (0.0, 0.0, 0.0, 0))
        band_txt = f" | центр {self.current_band_center_mhz} МГц" if self.current_band_center_mhz in (700, 800, 900) else ""
        self.range_value.setText(
            f"{start_hz/1e6:.3f}–{stop_hz/1e6:.3f} МГц\nШаг {step_hz/1e6:.3f} МГц, задержка {int(dwell_ms)} мс{band_txt}"
        )
        wav_txt = "вкл" if self.current_preamble_wav_enabled else "выкл"
        preamble_txt = "вкл" if self.save_preamble_only else "выкл"
        state_txt = "идёт поиск" if self.scan_running else "остановлено"
        self.capture_value.setText(
            f"SDR: {self.sdr_display_name}\nРежим: {state_txt}\nПреамбула: {preamble_txt}\nСимволов: {self.current_preamble_symbols}\nWAV: {wav_txt}\nВодопад: {self.current_waterfall_ms} мс/линия"
        )


    def _refresh_output_path_labels(self):
        if hasattr(self, "out_dir_label"):
            self.out_dir_label.setText(f"Папка захватов: {self.out_dir}")
        if hasattr(self, "csv_label"):
            self.csv_label.setText(f"CSV журнал: {self.csv_path}")

    def _apply_output_dir(self, new_dir: Path):
        try:
            new_dir = Path(new_dir).expanduser().resolve()
        except Exception:
            new_dir = Path(new_dir).expanduser()
        new_dir.mkdir(parents=True, exist_ok=True)

        new_preamble_dir = new_dir / "preambles"
        new_preamble_dir.mkdir(parents=True, exist_ok=True)

        self.out_dir = new_dir
        self.preamble_dir = new_preamble_dir
        csv_name = getattr(self.csv_logger.csv_path, "name", "detections.csv")
        self.csv_path = self.out_dir / csv_name

        self.csv_logger.out_dir = self.out_dir
        self.csv_logger.csv_path = self.csv_path
        self.csv_logger.out_dir.mkdir(parents=True, exist_ok=True)
        self.csv_logger._ensure_header()

        self.iq_writer.out_dir = self.out_dir
        self.iq_writer.out_dir.mkdir(parents=True, exist_ok=True)

        if getattr(self, "preamble_writer", None) is not None:
            self.preamble_writer.out_dir = self.preamble_dir
            self.preamble_writer.out_dir.mkdir(parents=True, exist_ok=True)

        self._refresh_output_path_labels()
        self.bridge.log_signal.emit(f"[FILES] output dir changed -> {self.out_dir}")
        self.bridge.log_signal.emit(f"[FILES] preambles -> {self.preamble_dir}")
        self.bridge.status_signal.emit("Папка сохранения обновлена")
        self._refresh_summary_labels()

    def _choose_output_dir(self):
        selected = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Выберите папку сохранения",
            str(self.out_dir),
        )
        if not selected:
            return
        self._apply_output_dir(Path(selected))

    def _open_path(self, path: Path):
        try:
            path = Path(path)
            if not path.exists():
                self.bridge.status_signal.emit("Путь не найден")
                self.bridge.log_signal.emit(f"[FILES] path not found -> {path}")
                return
            if sys.platform.startswith("win"):
                os.startfile(str(path))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
            self.bridge.status_signal.emit(f"Открыт путь: {path.name}")
        except Exception as e:
            self.bridge.status_signal.emit("Не удалось открыть путь")
            self.bridge.log_signal.emit(f"[FILES] open failed -> {e}")

    def _embed_sink(self, sink, container):
        sink_widget = sip.wrapinstance(sink.qwidget(), QtWidgets.QWidget)
        container.layout().addWidget(sink_widget)

    def _matches_log_filter(self, text: str) -> bool:
        mode = self.log_filter_combo.currentText() if hasattr(self, "log_filter_combo") else "Все"
        s = str(text)
        if mode == "Все":
            return True
        if mode == "Только детекции":
            return "ELRS/LoRa candidate" in s
        if mode == "Только запись":
            return any(tag in s for tag in ("[PREAMBLE] saved", "[IQ]", "[CSV]", "saved ->"))
        if mode == "Только ошибки":
            sl = s.lower()
            return any(tag in sl for tag in ("error", "ошибка", "failed", "not found", "traceback"))
        return True

    def _refresh_log_view(self, *_args):
        if not hasattr(self, "log_box"):
            return
        self.log_box.setPlainText("")
        for entry in self.log_records:
            if self._matches_log_filter(entry):
                self.log_box.appendPlainText(entry)
        sb = self.log_box.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _clear_log(self):
        self.log_records.clear()
        if hasattr(self, "log_box"):
            self.log_box.setPlainText("")
        self.last_event_value.setText("Журнал очищен")
        self.bridge.status_signal.emit("Журнал очищен")

    def _update_detection_labels(self):
        if hasattr(self, "detection_label"):
            self.detection_label.setText(str(int(self.detection_count)))
        if hasattr(self, "true_detection_label"):
            self.true_detection_label.setText(str(int(self.true_detection_count)))

    def _append_log(self, text: str):
        text = str(text)
        self.log_records.append(text)
        if self._matches_log_filter(text):
            self.log_box.appendPlainText(text)
            sb = self.log_box.verticalScrollBar()
            if sb is not None:
                sb.setValue(sb.maximum())
        self.last_event_value.setText(self._format_last_event(text))
        if "ELRS/LoRa candidate" in text:
            self.detection_count += 1
            self._update_detection_labels()

    def _set_center_label(self, hz: float):
        self.current_center_hz = hz
        self.center_label.setText(f"{hz/1e6:.3f} МГц")


    def _set_card_color(self, card: QtWidgets.QFrame, border: str, bg: str):
        card.setStyleSheet(f"QFrame {{ background: {bg}; border: 1px solid {border}; border-radius: 14px; }}")

    def _set_scan_state(self, running: bool, paused: bool = False):
        self.scan_running = bool(running)
        if paused:
            self.status_label.setText("Пауза")
            self._set_card_color(self.status_card, "#f59e0b", "#3b2a0a")
            self.pause_button.setText("Продолжить")
        elif running:
            self.status_label.setText("Идёт поиск")
            self._set_card_color(self.status_card, "#22c55e", "#0c2a1a")
            self.pause_button.setText("Пауза")
        else:
            self.status_label.setText("Остановлено")
            self._set_card_color(self.status_card, "#64748b", "#1e293b")
            self.pause_button.setText("Пауза")
        self._refresh_summary_labels()

    def _set_recording_state(self, active: bool):
        self.recording_active = bool(active)
        self.recording_label.setText("Идёт запись" if active else "Нет записи")
        if active:
            self._set_card_color(self.recording_card, "#ef4444", "#3b1212")
        else:
            self._set_card_color(self.recording_card, "#334155", "#111827")

    def _set_status_label(self, text: str):
        text = str(text)
        if "ошибка" in text.lower() or "failed" in text.lower():
            self._set_card_color(self.status_card, "#ef4444", "#3b1212")
        self.status_label.setText(text)

    def _start_scan(self):
        detector = getattr(self, "detector", None)
        if detector is not None:
            detector.set_enabled(True)
        sweeper = getattr(self, "sweeper", None)
        if sweeper is not None and sweeper.pause_evt.is_set():
            sweeper.pause_evt.clear()
        self._set_scan_state(True, paused=False)
        self.bridge.status_signal.emit("Поиск ELRS запущен")
        self.bridge.log_signal.emit("[CONTROL] scan -> start")

    def _stop_scan(self):
        detector = getattr(self, "detector", None)
        if detector is not None:
            detector.set_enabled(False)
        sweeper = getattr(self, "sweeper", None)
        if sweeper is not None and not sweeper.pause_evt.is_set():
            sweeper.pause_evt.set()
        self._set_scan_state(False, paused=False)
        self.bridge.status_signal.emit("Поиск ELRS остановлен")
        self.bridge.log_signal.emit("[CONTROL] scan -> stop")

    def _poll_stats(self):
        self.rssi_label.setText(f"{self.rssi.get_dbfs():.1f} dBFS")

    def _toggle_pause(self):
        if not self.scan_running and not self.sweeper.pause_evt.is_set():
            self._start_scan()
            return
        paused = self.sweeper.toggle_pause()
        detector = getattr(self, "detector", None)
        if detector is not None:
            detector.set_enabled(not paused and self.scan_running)
        if self.scan_running:
            self._set_scan_state(True, paused=paused)
        else:
            self._set_scan_state(False, paused=False)

    def _resolve_inspectrum_executable(self) -> Optional[str]:
        raw_cmd = str(getattr(self, "inspectrum_cmd", "inspectrum")).strip()

        def _append_candidate(items: List[str], value: Optional[Path]) -> None:
            if value is None:
                return
            s = str(value)
            if s and s not in items:
                items.append(s)

        candidates: List[str] = []

        # 1) User-specified command/path first.
        if raw_cmd:
            _append_candidate(candidates, Path(raw_cmd).expanduser())

        # 2) Search by executable name in PATH.
        for extra in ("inspectrum", "inspectrum.exe"):
            if extra not in candidates:
                candidates.append(extra)

        # 3) Search typical Conda/Radioconda locations relative to the running Python.
        roots: List[Path] = []
        for root in (
            Path(sys.executable).resolve().parent,
            Path(getattr(sys, "prefix", "")).resolve() if getattr(sys, "prefix", "") else None,
            Path(getattr(sys, "base_prefix", "")).resolve() if getattr(sys, "base_prefix", "") else None,
            Path.cwd(),
            Path(raw_cmd).expanduser().resolve().parent if raw_cmd and any(ch in raw_cmd for ch in ("\\", "/")) else None,
            Path(Path.home(), "radioconda"),
        ):
            if root is None:
                continue
            try:
                if root.exists() and root not in roots:
                    roots.append(root)
            except Exception:
                pass

        rel_paths = (
            "inspectrum.exe",
            "inspectrum",
            "Library/bin/inspectrum.exe",
            "Library/bin/inspectrum",
            "Scripts/inspectrum.exe",
            "Scripts/inspectrum",
            "bin/inspectrum.exe",
            "bin/inspectrum",
        )
        for root in roots:
            for rel in rel_paths:
                _append_candidate(candidates, root / rel)

        for candidate in candidates:
            try:
                candidate_path = Path(candidate).expanduser()
                if candidate_path.exists():
                    return str(candidate_path)
            except Exception:
                pass
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
        return None

    def _find_latest_preamble_file(self) -> Optional[Path]:
        search_dirs = []
        preamble_dir = getattr(self, "preamble_dir", None)
        if preamble_dir is not None:
            search_dirs.append(Path(preamble_dir))
        out_dir = getattr(self, "out_dir", None)
        if out_dir is not None and Path(out_dir) not in search_dirs:
            search_dirs.append(Path(out_dir))
        candidates = []
        for directory in search_dirs:
            if not directory.exists():
                continue
            candidates.extend(sorted(directory.glob("*_preamble.cfile"), key=lambda p: p.stat().st_mtime, reverse=True))
        return candidates[0] if candidates else None

    def _open_latest_preamble_in_inspectrum(self):
        preamble_path = self._find_latest_preamble_file()
        if preamble_path is None:
            self.bridge.status_signal.emit("Inspectrum: preamble file not found")
            self.bridge.log_signal.emit("[INSPECTRUM] no saved preamble .cfile found")
            return
        exe = self._resolve_inspectrum_executable()
        if exe is None:
            self.bridge.status_signal.emit("Inspectrum executable not found")
            self.bridge.log_signal.emit(
                f"[INSPECTRUM] executable not found | auto-search checked PATH and typical Conda/Radioconda folders | set --inspectrum-cmd if needed | target {preamble_path.name}"
            )
            return
        try:
            subprocess.Popen([exe, str(preamble_path)])
        except Exception as e:
            self.bridge.status_signal.emit("Inspectrum launch failed")
            self.bridge.log_signal.emit(f"[INSPECTRUM] launch failed -> {e}")
            return
        self.bridge.status_signal.emit(f"Inspectrum opened: {preamble_path.name}")
        self.bridge.log_signal.emit(f"[INSPECTRUM] opened -> {preamble_path}")

    def _apply_center_band(self, center_mhz: int):
        center_hz = float(center_mhz) * 1.0e6
        half_width_hz = 50.0e6
        start_hz = center_hz - half_width_hz
        stop_hz = center_hz + half_width_hz
        self.current_band_center_mhz = int(center_mhz)
        self.sweeper.update_scan_range(start_hz=start_hz, stop_hz=stop_hz)
        self._refresh_summary_labels()
        self.bridge.status_signal.emit(
            f"Выбрано окно 100 МГц с центром {center_mhz} МГц | диапазон {start_hz/1e6:.3f}-{stop_hz/1e6:.3f} МГц"
        )

    def _on_band_center_changed(self, text: str):
        text = str(text).strip()
        if text == "Custom":
            self.current_band_center_mhz = None
            self._refresh_summary_labels()
            self.bridge.status_signal.emit("Выбран пользовательский диапазон обзора")
            self.bridge.log_signal.emit("[SWEEP] 100 MHz center band selector -> Custom")
            return
        try:
            center_mhz = int(text)
        except Exception:
            return
        if center_mhz not in (700, 800, 900):
            return
        self._apply_center_band(center_mhz)

    def _on_preamble_symbols_changed(self, text: str):
        try:
            symbols = int(text)
        except Exception:
            return
        if symbols not in (4, 6, 8):
            return
        self.current_preamble_symbols = symbols
        detector = getattr(self, "detector", None)
        if detector is not None:
            detector.set_preamble_save_symbols(symbols)
        wav_state = "on" if self.current_preamble_wav_enabled else "off"
        self._refresh_summary_labels()
        self.bridge.status_signal.emit(f"Длина сохраняемой преамбулы: {symbols} символов | wav {wav_state}")
        self.bridge.log_signal.emit(f"[PREAMBLE] save length -> {symbols} symbols | wav {wav_state}")

    def _on_preamble_wav_changed(self, text: str):
        enabled = str(text).strip().upper() == "ON"
        self.current_preamble_wav_enabled = bool(enabled)
        writer = getattr(self, "preamble_writer", None)
        if writer is not None:
            writer.set_wav_enabled(enabled)
        state = "enabled" if enabled else "disabled"
        self._refresh_summary_labels()
        self.bridge.status_signal.emit(f"WAV для преамбулы: {state}")
        self.bridge.log_signal.emit(f"[PREAMBLE] wav -> {state}")

    def _refresh_waterfall_scale(self):
        ruler = getattr(self, "waterfall_ruler", None)
        if ruler is not None:
            ruler.set_line_ms(self.current_waterfall_ms)
            self.current_waterfall_visible_ms = ruler._visible_ms()

    def resizeEvent(self, event):
        super().resizeEvent(event)

    def _on_waterfall_ms_changed(self, text: str):
        try:
            ms = int(text)
        except Exception:
            return
        if ms <= 0:
            return
        self.current_waterfall_ms = ms
        self._safe_qtgui_call(self.wfall_sink, "set_update_time", ms / 1000.0)
        self._refresh_summary_labels()
        self.bridge.status_signal.emit(f"Скорость водопада: {ms} мс/линия")
        self.bridge.log_signal.emit(f"[WATERFALL] scale -> {ms} ms/line")

    def start(self, max_noutput_items=10000000):
        super().start(max_noutput_items=max_noutput_items)
        self.detector.set_enabled(False)
        self.sweeper.pause_evt.set()
        self.sweeper.start()

    def stop(self):
        self.sweeper.stop()
        self.stats_timer.stop()
        self.iq_writer.close_capture()
        return super().stop()

    def closeEvent(self, event):
        self.stop()
        self.wait()
        event.accept()

def parse_args():
    p = argparse.ArgumentParser(
        description="ELRS/LoRa detector with friendly GUI, startup SDR picker (RTL-SDR V3 Pro or PlutoSDR), IQ capture, optional preamble-only cfile+wav capture, Open in Inspectrum button, selectable 4/6/8-symbol preamble save length, configurable waterfall update in milliseconds, selectable 100 MHz sweep bands centered at 700/800/900 MHz, TXT+JSON metadata, CSV logging, auto-confirm banner overlay, adaptive thresholding, anti-duplicate filtering and GUI exit button"
    )
    p.add_argument("--preset", default="fullscan", choices=["fullscan", "fcc915", "au915", "eu868", "in866", "custom"])
    p.add_argument("--start", type=float, default=None, help="Custom scan start frequency in Hz")
    p.add_argument("--stop", type=float, default=None, help="Custom scan stop frequency in Hz")
    p.add_argument("--step", type=float, default=None, help="Custom scan step in Hz")
    p.add_argument("--dwell-ms", type=int, default=None, help="Custom dwell in milliseconds")
    p.add_argument("--rate", type=float, default=2.0e6, help="RX sample rate")
    p.add_argument("--gain", type=float, default=35.0, help="RX gain in dB")
    p.add_argument("--ppm", type=float, default=0.0, help="Frequency correction")
    p.add_argument("--sdr", default=None, choices=["rtl", "pluto"], help="SDR backend to use")
    p.add_argument("--pluto-uri", default="", help="PlutoSDR URI, for example ip:192.168.2.1 or local:")
    p.add_argument("--no-sdr-picker", action="store_true", help="Skip the startup SDR selection dialog and use command-line values")
    p.add_argument("--rtl-args", default="rtl=0", help="osmosdr device arguments")
    p.add_argument("--fft-size", type=int, default=2048, help="FFT size for spectrum display")
    p.add_argument("--out-dir", default="elrs_captures", help="Directory for IQ captures and CSV log")
    p.add_argument("--csv-name", default="detections.csv", help="CSV filename inside output dir")
    p.add_argument("--pre-ms", type=float, default=80.0, help="Milliseconds of IQ kept before trigger")
    p.add_argument("--post-ms", type=float, default=220.0, help="Milliseconds of IQ kept after trigger")
    p.add_argument("--save-preamble-only", action="store_true", help="Also save only the detected preamble segment into a separate .cfile with TXT+JSON metadata")
    p.add_argument("--preamble-symbols", type=int, default=4, choices=[4, 6, 8], help="How many LoRa symbols to save into the separate preamble-only file")
    p.add_argument("--preamble-dir", default=None, help="Directory for preamble-only captures. Default: <out-dir>/preambles when --save-preamble-only is set")
    p.add_argument("--waterfall-ms", type=int, default=100, choices=[20, 50, 100, 200, 500, 1000], help="Initial waterfall line time in milliseconds")
    p.add_argument("--center-band", type=int, default=None, choices=[700, 800, 900], help="Use a fixed 100 MHz-wide sweep band centered at 700, 800 or 900 MHz")
    p.add_argument("--inspectrum-cmd", default="inspectrum", help="Inspectrum executable name or full path for the Open in Inspectrum button")
    p.add_argument("--confirm-script", default=None, help="Path to the auto-confirm helper script. Default: lora_auto_confirm.py next to the main GUI script")
    p.add_argument("--confirm-timeout", type=float, default=8.0, help="Timeout in seconds for the auto-confirm helper script")
    p.add_argument("--confirm-overlay-ms", type=int, default=3500, help="How long the confirmation banner stays visible over the spectrum")
    p.add_argument("--adaptive-gate-margin", type=float, default=1.4, help="Extra dynamic margin added above local background score")
    p.add_argument("--dedupe-ms", type=int, default=900, help="Suppress near-duplicate detections inside this time window")
    p.add_argument("--confirm-score-gate", type=float, default=10.5, help="Stricter second-stage score required for green confirmation banner")
    wav_group = p.add_mutually_exclusive_group()
    wav_group.add_argument("--preamble-wav", action="store_true", help="Start with WAV export for preamble-only files enabled")
    wav_group.add_argument("--no-preamble-wav", action="store_true", help="Start with WAV export for preamble-only files disabled")
    return p.parse_args()

def resolve_scan(args):
    if args.preset == "custom":
        if args.start is None or args.stop is None:
            raise SystemExit("For --preset custom you must set --start and --stop.")
        start_hz = float(args.start)
        stop_hz = float(args.stop)
        step_hz = float(args.step if args.step is not None else 1.6e6)
        dwell_ms = int(args.dwell_ms if args.dwell_ms is not None else 60)
    else:
        start_hz, stop_hz, step_hz, dwell_ms = preset_config(args.preset)
        if args.start is not None:
            start_hz = float(args.start)
        if args.stop is not None:
            stop_hz = float(args.stop)
        if args.step is not None:
            step_hz = float(args.step)
        if args.dwell_ms is not None:
            dwell_ms = int(args.dwell_ms)

    if args.center_band in (700, 800, 900):
        center_hz = float(args.center_band) * 1.0e6
        start_hz = center_hz - 50.0e6
        stop_hz = center_hz + 50.0e6

    if stop_hz <= start_hz:
        raise SystemExit("stop must be greater than start.")
    return start_hz, stop_hz, step_hz, dwell_ms

def choose_sdr_runtime(app: QtWidgets.QApplication, args):
    default_sdr = str(args.sdr or "rtl").strip().lower()
    if args.no_sdr_picker:
        return default_sdr, str(args.pluto_uri or "").strip()
    dlg = SdrStartupDialog(
        initial_sdr=default_sdr,
        initial_pluto_uri=str(args.pluto_uri or "").strip(),
    )
    if dlg.exec_() != QtWidgets.QDialog.Accepted:
        return None, None
    return dlg.selected_sdr_type(), dlg.selected_pluto_uri()


def main():
    args = parse_args()
    start_hz, stop_hz, step_hz, dwell_ms = resolve_scan(args)

    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])

    selected_sdr, selected_pluto_uri = choose_sdr_runtime(app, args)
    if not selected_sdr:
        return

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    preamble_dir = Path(args.preamble_dir).expanduser().resolve() if args.preamble_dir else (out_dir / "preambles")
    if args.save_preamble_only:
        preamble_dir.mkdir(parents=True, exist_ok=True)

    if selected_sdr == "rtl" and args.rate > 2.56e6:
        print("Warning: RTL-SDR often drops samples above ~2.56 MS/s.")
    print(
        f"SDR={'RTL-SDR V3 Pro' if selected_sdr == 'rtl' else 'PlutoSDR'} | "
        f"Preset={args.preset} | scan {start_hz/1e6:.3f}-{stop_hz/1e6:.3f} MHz | "
        f"step {step_hz/1e6:.3f} MHz | dwell {dwell_ms} ms | rate {args.rate/1e6:.3f} MS/s"
    )
    if selected_sdr == "pluto":
        print(f"Pluto URI: {selected_pluto_uri or 'auto'}")
    else:
        print(f"RTL args: {args.rtl_args}")
    if args.center_band in (700, 800, 900):
        print(f"100 MHz center-band mode: center {args.center_band} MHz | range {start_hz/1e6:.3f}-{stop_hz/1e6:.3f} MHz")
    print(
        f"IQ capture: pre {args.pre_ms:.1f} ms | post {args.post_ms:.1f} ms | "
        f"out {out_dir} | csv {(out_dir / args.csv_name)} | txt+json meta alongside each .cfile"
    )
    if args.save_preamble_only:
        print(
            f"Preamble-only capture: enabled | dir {preamble_dir} | "
            f"save length {args.preamble_symbols} symbols | initial wav {'off' if args.no_preamble_wav else 'on'} | separate .cfile + optional .wav + txt + json per detection"
        )
    else:
        print(
            f"Preamble-only capture: disabled | configured save length {args.preamble_symbols} symbols | initial wav {'off' if args.no_preamble_wav else 'on'}"
        )
    print(f"Waterfall update: {args.waterfall_ms} ms per line")
    print(f"Inspectrum command: {args.inspectrum_cmd}")
    print(
        f"False-hit filters: adaptive margin {args.adaptive_gate_margin:.1f} | dedupe {args.dedupe_ms} ms | confirm gate {args.confirm_score_gate:.1f}"
    )

    try:
        tb = ElrsGuiTopBlock(
            start_hz=start_hz,
            stop_hz=stop_hz,
            step_hz=step_hz,
            dwell_ms=dwell_ms,
            samp_rate=args.rate,
            gain=args.gain,
            ppm=args.ppm,
            sdr_type=selected_sdr,
            rtl_args=args.rtl_args,
            pluto_uri=selected_pluto_uri,
            fft_size=args.fft_size,
            detector_holdoff=max(0.30, dwell_ms / 1000.0),
            out_dir=out_dir,
            csv_name=args.csv_name,
            pre_ms=args.pre_ms,
            post_ms=args.post_ms,
            save_preamble_only=args.save_preamble_only,
            preamble_dir=preamble_dir,
            preamble_symbols=args.preamble_symbols,
            preamble_wav_enabled=(False if args.no_preamble_wav else True),
            waterfall_update_ms=args.waterfall_ms,
            band_center_mhz=args.center_band,
            inspectrum_cmd=args.inspectrum_cmd,
            confirm_script=args.confirm_script,
            confirm_timeout_sec=args.confirm_timeout,
            confirm_overlay_ms=args.confirm_overlay_ms,
            adaptive_gate_margin=args.adaptive_gate_margin,
            dedupe_time_sec=max(0.1, args.dedupe_ms / 1000.0),
            confirm_score_gate=args.confirm_score_gate,
        )
    except Exception as e:
        QtWidgets.QMessageBox.critical(
            None,
            "Ошибка запуска SDR",
            f"Не удалось инициализировать {'PlutoSDR' if selected_sdr == 'pluto' else 'RTL-SDR V3 Pro'}:\n\n{e}",
        )
        raise
    tb.show()
    tb.start()
    app.exec_()
    tb.stop()
    tb.wait()

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""
LLM Functional Test (inference benchmark)
==========================================
Runs multi-instance AIC inference benchmark.

When multiple levels are requested (e.g. --level L2,L3), each level is run
as a **separate sequential batch**:
  - All L2 instances load → run → unload (in parallel within the batch)
  - Then all L3 instances load → run → unload (in parallel within the batch)

PCIe/AER monitoring and dmesg collection are handled by the orchestrator
(run_all_benchmarks.py) which wraps this script.
"""
import argparse
import csv
import logging
import os
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from time import perf_counter
from typing import Any, Dict, List, Optional, Tuple
from warnings import warn
import numpy as np
try:
    import qaicrt
except ImportError:
    import platform
    import sys
    sys.path.append(f"/opt/qti-aic/dev/lib/{platform.machine()}")
    import qaicrt
try:
    import QAicApi_pb2 as aicapi
except ImportError:
    import sys
    sys.path.append("/opt/qti-aic/dev/python")
    import QAicApi_pb2 as aicapi

# ---------------------------------------------------------------------------
# AIC dtype mapping
# ---------------------------------------------------------------------------
aic_to_np_dtype_mapping = {
    aicapi.FLOAT_TYPE:    np.dtype(np.float32),
    aicapi.FLOAT_16_TYPE: np.dtype(np.float16),
    aicapi.INT8_Q_TYPE:   np.dtype(np.int8),
    aicapi.UINT8_Q_TYPE:  np.dtype(np.uint8),
    aicapi.INT16_Q_TYPE:  np.dtype(np.int16),
    aicapi.INT32_Q_TYPE:  np.dtype(np.int32),
    aicapi.INT32_I_TYPE:  np.dtype(np.int32),
    aicapi.INT64_I_TYPE:  np.dtype(np.int64),
    aicapi.INT8_TYPE:     np.dtype(np.int8),
}

# ---------------------------------------------------------------------------
# AIC inference session
# ---------------------------------------------------------------------------
class QAICInferenceSession:
    def __init__(
        self,
        qpc_path: str,
        device_ids: Optional[List[int]] = None,
        activate: bool = True,
        enable_debug_logs: bool = False,
    ):

        if device_ids is not None:
            devices = qaicrt.QIDList(device_ids)
            self.context = qaicrt.Context(devices)
            self.queue = qaicrt.Queue(self.context, device_ids[0])
        else:
            self.context = qaicrt.Context()
            self.queue = qaicrt.Queue(self.context, 0)
        if enable_debug_logs:
            assert (
                self.context.setLogLevel(qaicrt.QLogLevel.QL_DEBUG) == qaicrt.QStatus.QS_SUCCESS
            ), "Failed to setLogLevel"
        qpc = qaicrt.Qpc(qpc_path)
        iodesc = aicapi.IoDesc()
        status, iodesc_data = qpc.getIoDescriptor()
        assert status == qaicrt.QStatus.QS_SUCCESS, "Failed to getIoDescriptor"
        iodesc.ParseFromString(bytes(iodesc_data))
        self.allowed_shapes = [
            [(aic_to_np_dtype_mapping[x.type].itemsize, list(x.dims)) for x in s.shapes]
            for s in iodesc.allowed_shapes
        ]
        self.bindings = iodesc.selected_set.bindings
        self.binding_index_map = {b.name: b.index for b in self.bindings}
        prog_properties = qaicrt.QAicProgramProperties()
        prog_properties.dataPathTimeoutMs = 60_000
        dev_id_non_mq = None
        if device_ids:
            if len(device_ids) == 1:
                dev_id_non_mq = device_ids[0]
            elif len(device_ids) > 1:
                prog_properties.devMapping = ":".join(map(str, device_ids))
        self.program = qaicrt.Program(self.context, dev_id_non_mq, qpc, prog_properties)
        assert self.program.load() == qaicrt.QStatus.QS_SUCCESS, "Failed to load program"
        if activate:
            self.activate()
        self.qbuffers = [qaicrt.QBuffer(bytes(b.size)) for b in self.bindings]
        self.buf_dims = qaicrt.BufferDimensionsVecRef(
            [(aic_to_np_dtype_mapping[b.type].itemsize, list(b.dims)) for b in self.bindings]
        )

    @property
    def input_names(self) -> List[str]:
        return [b.name for b in self.bindings if b.dir == aicapi.BUFFER_IO_TYPE_INPUT]

    @property
    def output_names(self) -> List[str]:
        return [b.name for b in self.bindings if b.dir == aicapi.BUFFER_IO_TYPE_OUTPUT]

    def activate(self):
        self.program.activate()
        self.execObj = qaicrt.ExecObj(self.context, self.program)

    def deactivate(self):
        del self.execObj
        self.program.deactivate()

    def unload(self):
        if hasattr(self, "execObj"):
            self.deactivate()
        assert self.program.unload() == qaicrt.QStatus.QS_SUCCESS, "Failed to unload program"

    def set_buffers(self, buffers: Dict[str, np.ndarray]):
        for name, buf in buffers.items():
            if name not in self.binding_index_map:
                warn(f'Buffer: "{name}" not found')
                continue
            idx = self.binding_index_map[name]
            self.qbuffers[idx] = qaicrt.QBuffer(buf.tobytes())
            self.buf_dims[idx] = (buf.itemsize, buf.shape if len(buf.shape) > 0 else (1,))

    def skip_buffers(self, names: List[str]):
        self.set_buffers({k: np.array([]) for k in names})

    def run(self, inputs: Dict[str, np.ndarray]) -> Dict[str, np.ndarray]:
        self.set_buffers(inputs)
        assert (
            self.execObj.setData(self.qbuffers, self.buf_dims) == qaicrt.QStatus.QS_SUCCESS
        ), "Failed to setData"
        assert self.queue.enqueue(self.execObj) == qaicrt.QStatus.QS_SUCCESS, "Failed to enqueue"
        if self.execObj.waitForCompletion() != qaicrt.QStatus.QS_SUCCESS:
            msg = "Failed to run"
            if self.allowed_shapes:
                msg += "\n\n(Only if 'No matching dimension found' error is present above)"
                msg += "\nAllowed shapes:"
                for i, shape in enumerate(self.allowed_shapes):
                    msg += f"\n{i}\n"
                    for binding, (elemsize, s), (_, ps) in zip(self.bindings, shape, self.buf_dims):
                        if ps[0] == 0:
                            if not binding.is_partial_buf_allowed:
                                warn(f"Partial buffer not allowed for: {binding.name}")
                            continue
                        msg += f"{binding.name}:\t{elemsize}\t{s}\n"
                msg += "\n\nPassed shapes:\n"
                for binding, (elemsize, s) in zip(self.bindings, self.buf_dims):
                    if s[0] == 0:
                        continue
                    msg += f"{binding.name}:\t{elemsize}\t{s}\n"
            raise ValueError(msg)
        status, out_qbuffers = self.execObj.getData()
        assert status == qaicrt.QStatus.QS_SUCCESS, "Failed to getData"
        outputs = {}
        for name in self.output_names:
            idx = self.binding_index_map[name]
            if self.qbuffers[idx].size == 0:
                continue
            outputs[name] = np.frombuffer(
                bytes(out_qbuffers[idx]),
                aic_to_np_dtype_mapping[self.bindings[idx].type],
            ).reshape(self.buf_dims[idx][1])
        return outputs


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------
class QAICBenchmark:
    def __init__(self, qpc, device_id, context_length, logger):
        self.logger = logger
        self.logger.info("Loading QPC ...")
        t0 = perf_counter()
        self.session = QAICInferenceSession(qpc, device_id, activate=True)
        self.load_time_s = perf_counter() - t0
        self.logger.info(f"QPC loaded in {self.load_time_s:.2f}s")
        self.session.skip_buffers([
            x for x in self.session.input_names + self.session.output_names
            if x.startswith("past_")
        ])
        if self.session.allowed_shapes:
            self.batch_size = max(
                x[self.session.binding_index_map["input_ids"]][1][0]
                for x in self.session.allowed_shapes
            )
            self.prefill_seq_len = max(
                x[self.session.binding_index_map["input_ids"]][1][1]
                for x in self.session.allowed_shapes
            )
        else:
            self.batch_size, self.prefill_seq_len = self.session.bindings[
                self.session.binding_index_map["input_ids"]
            ].dims
        self.logits_size = self.session.allowed_shapes[-1][
            self.session.binding_index_map["logits"]
        ][1][-1]
        self.context_length = context_length
        self.logger.debug(
            f"Session info | batch_size={self.batch_size} | prefill_seq_len={self.prefill_seq_len} "
            f"| logits_size={self.logits_size} | context_length={self.context_length}"
        )

    def unload(self):
        self.logger.info("Unloading QPC ...")
        t0 = perf_counter()
        self.session.unload()
        self.logger.info(f"QPC unloaded in {perf_counter() - t0:.2f}s")

    def _set_prefill_logits_buf(self):
        self.session.set_buffers({"logits": np.zeros((1, 1, self.logits_size), dtype=np.float32)})

    def _set_decode_logits_buf(self):
        self.session.set_buffers(
            {"logits": np.zeros((self.batch_size, 1, self.logits_size), dtype=np.float32)}
        )

    def _create_inputs(self, input_seq_len):
        num_chunks = -(input_seq_len // -self.prefill_seq_len)
        padded_len = num_chunks * self.prefill_seq_len
        self.num_chunks = num_chunks
        self.logger.debug(
            f"Input | input_seq_len={input_seq_len} | padded_len={padded_len} | num_chunks={num_chunks}"
        )
        input_ids = np.random.randint(1, self.logits_size, (self.batch_size, padded_len), dtype=np.int64)
        attention_mask = np.zeros((self.batch_size, padded_len), dtype=np.int64)
        attention_mask[:, :input_seq_len] = 1
        position_ids = (np.cumsum(attention_mask, 1) - 1) * attention_mask
        position_ids[~attention_mask.astype(bool)] = -1
        return {"input_ids": input_ids, "attention_mask": attention_mask, "position_ids": position_ids}

    def _prefill(self, inputs):
        decode_start_pos_id = inputs["attention_mask"].sum(1, keepdims=True)
        inputs.pop("attention_mask")
        self._set_prefill_logits_buf()
        t0 = perf_counter()
        first_tokens = []
        for bs in range(self.batch_size):
            inputs["batch_index"] = np.array([[bs]], np.int64)
            for i in range(self.num_chunks):
                chunk = inputs.copy()
                chunk["input_ids"] = inputs["input_ids"][
                    [bs], i * self.prefill_seq_len:(i + 1) * self.prefill_seq_len
                ]
                chunk["position_ids"] = inputs["position_ids"][
                    [bs], i * self.prefill_seq_len:(i + 1) * self.prefill_seq_len
                ]
                outputs = self.session.run(chunk)
            first_tokens.append(outputs["logits"].argmax(2))
        ttft = perf_counter() - t0
        self.logger.debug(f"Prefill done | TTFT={ttft * 1000:.2f}ms")
        inputs["input_ids"] = np.array(first_tokens).reshape(self.batch_size, -1)
        inputs["position_ids"] = np.array([[0]]) + decode_start_pos_id
        inputs["batch_index"] = np.arange(self.batch_size, dtype=np.int64).reshape(self.batch_size, -1)
        return inputs, ttft

    def _decode(self, inputs, max_new_tokens):
        self._set_decode_logits_buf()
        token_times = []
        for step in range(max_new_tokens):
            t = perf_counter()
            outputs = self.session.run(inputs)
            elapsed = perf_counter() - t
            token_times.append(elapsed)
            self.logger.debug(f"Decode step {step + 1}/{max_new_tokens} | {elapsed * 1000:.2f}ms")
            inputs["input_ids"] = outputs["logits"].argmax(2)
            inputs["position_ids"] += 1
        return token_times

    def run(self, input_seq_len, max_new_tokens, run_duration: Optional[float] = None):
        self.logger.info(
            f"Benchmark config | batch={self.batch_size} | input_len={input_seq_len} "
            f"| max_new_tokens={max_new_tokens} | vocab_size={self.logits_size}"
            + (f" | run_duration={run_duration}s" if run_duration else "")
        )
        self.logger.info("Warming up ...")
        warm_inputs = self._create_inputs(128)
        dec_inputs, _ = self._prefill(warm_inputs)
        self._decode(dec_inputs, 128)
        self.logger.info("Warmup done.")
        all_ttfts: List[float] = []
        all_token_times: List[float] = []
        iteration = 0
        run_start = perf_counter()
        while True:
            iteration += 1
            self.logger.debug(f"Iteration {iteration} start")
            inputs = self._create_inputs(input_seq_len)
            dec_inputs, ttft = self._prefill(inputs)
            token_times = self._decode(dec_inputs, max_new_tokens)
            all_ttfts.append(ttft)
            all_token_times.extend(token_times)
            self.logger.debug(f"Iteration {iteration} done | TTFT={ttft * 1000:.2f}ms")
            if run_duration is None or perf_counter() - run_start >= run_duration:
                break
        total_elapsed = perf_counter() - run_start
        n = len(all_token_times)
        total_decode_time = sum(all_token_times)
        total_prefill_time = sum(all_ttfts)
        avg_ttft_ms = (total_prefill_time / len(all_ttfts)) * 1000
        tpot_ms = (total_decode_time / n) * 1000
        decode_tps = (self.batch_size * n) / total_decode_time
        total_tps = (self.batch_size * n) / (total_prefill_time + total_decode_time)
        self.logger.info("=" * 46)
        self.logger.info(f"  Iterations      : {iteration:>10}")
        self.logger.info(f"  Total elapsed   : {total_elapsed:>10.2f} s")
        self.logger.info(f"  Avg TTFT        : {avg_ttft_ms:>10.2f} ms")
        self.logger.info(f"  TPOT            : {tpot_ms:>10.2f} ms/token")
        self.logger.info(f"  Decode tok/sec  : {decode_tps:>10.2f}")
        self.logger.info(f"  Total  tok/sec  : {total_tps:>10.2f}")
        self.logger.info("=" * 46)
        return {
            "ttft_ms": avg_ttft_ms,
            "tpot_ms": tpot_ms,
            "decode_tps": decode_tps,
            "total_tps": total_tps,
            "num_iterations": iteration,
        }


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def _setup_logger(log_dir="logs"):
    os.makedirs(log_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"benchmark_{timestamp}.log")
    logger = logging.getLogger("aic_benchmark")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_path)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    logger.info(f"Log file: {log_path}")
    return logger


def _write_results_csv(
    results: List[Dict],
    qpc_paths: List[str],
    device_ids: List[str],
    input_seq_len: int,
    max_new_tokens: int,
    load_times_s: List[float],
    instance_statuses: List[str],
    overall_status: str,
    log_dir: str = "logs",
    level_labels: Optional[List[str]] = None,
):
    os.makedirs(log_dir, exist_ok=True)
    csv_path = os.path.join(log_dir, "results.csv")
    write_header = not os.path.exists(csv_path)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    with open(csv_path, "a", newline="") as f:
        fieldnames = [
            "timestamp", "instance", "level", "qpc", "device_id",
            "input_seq_len", "max_new_tokens",
            "load_time_s", "num_iterations", "ttft_ms", "tpot_ms", "decode_tps", "total_tps",
            "instance_status", "overall_status",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        for i, result in enumerate(results):
            row = {
                "timestamp":       timestamp,
                "instance":        i,
                "level":           level_labels[i] if level_labels else "",
                "qpc":             qpc_paths[i],
                "device_id":       device_ids[i],
                "input_seq_len":   input_seq_len,
                "max_new_tokens":  max_new_tokens,
                "load_time_s":     f"{load_times_s[i]:.3f}" if load_times_s[i] is not None else "",
                "instance_status": instance_statuses[i],
                "overall_status":  overall_status,
            }
            if result is not None:
                row["num_iterations"] = result.get("num_iterations", 1)
                row.update({k: f"{result[k]:.3f}" for k in ("ttft_ms", "tpot_ms", "decode_tps", "total_tps")})
            else:
                row.update({"num_iterations": "", "ttft_ms": "", "tpot_ms": "", "decode_tps": "", "total_tps": ""})
            writer.writerow(row)
    return csv_path


def _print_results_table(
    all_results: List[Optional[Dict]],
    device_id_chunks: List[List[int]],
    load_times_s: List[Optional[float]],
    instance_statuses: List[str],
    overall_status: str,
    logger,
):
    headers = ["Instance", "Devices",  "Load (s)", "TTFT (ms)", "TPOT (ms)", "Dec TPS",  "Tot TPS",  "Status"]
    aligns  = ["center",   "center",   "right",    "right",     "right",     "right",    "right",    "center"]
    rows = []
    for i, result in enumerate(all_results):
        devices = ",".join(map(str, device_id_chunks[i]))
        load    = f"{load_times_s[i]:.3f}" if load_times_s[i] is not None else "N/A"
        if result is not None:
            rows.append([
                str(i), devices, load,
                f"{result['ttft_ms']:.2f}",
                f"{result['tpot_ms']:.2f}",
                f"{result['decode_tps']:.2f}",
                f"{result['total_tps']:.2f}",
                instance_statuses[i],
            ])
        else:
            rows.append([str(i), devices, load, "N/A", "N/A", "N/A", "N/A", "FAIL"])
    successful = [r for r in all_results if r is not None]
    summary = None
    if successful:
        summary = [
            "AVG/TOT", "", "",
            f"{sum(r['ttft_ms']    for r in successful) / len(successful):.2f}",
            f"{sum(r['tpot_ms']    for r in successful) / len(successful):.2f}",
            f"{sum(r['decode_tps'] for r in successful):.2f}",
            f"{sum(r['total_tps']  for r in successful):.2f}",
            overall_status,
        ]
    widths = [len(h) for h in headers]
    for row in rows:
        for j, cell in enumerate(row):
            widths[j] = max(widths[j], len(cell))
    if summary:
        for j, cell in enumerate(summary):
            widths[j] = max(widths[j], len(cell))

    def _fmt(text, width, align):
        if align == "right":  return str(text).rjust(width)
        if align == "center": return str(text).center(width)
        return str(text).ljust(width)

    sep    = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    header = "| " + " | ".join(_fmt(h, w, a) for h, w, a in zip(headers, widths, aligns)) + " |"
    logger.info(sep)
    logger.info(header)
    logger.info(sep)
    for row in rows:
        logger.info("| " + " | ".join(_fmt(v, w, a) for v, w, a in zip(row, widths, aligns)) + " |")
    if summary:
        logger.info(sep)
        logger.info("| " + " | ".join(_fmt(v, w, a) for v, w, a in zip(summary, widths, aligns)) + " |")
    logger.info(sep)


def _compute_status(results: List[Optional[Dict]], tolerance_pct: float):
    instance_statuses = ["PASS" if r is not None else "FAIL" for r in results]
    if any(s == "FAIL" for s in instance_statuses):
        return "FAIL", instance_statuses
    metrics = ["ttft_ms", "tpot_ms", "decode_tps", "total_tps"]
    for metric in metrics:
        values = [r[metric] for r in results]
        mean = sum(values) / len(values)
        if mean == 0:
            continue
        if any(abs(v - mean) / mean * 100 > tolerance_pct for v in values):
            return "FAIL", instance_statuses
    return "PASS", instance_statuses


# ---------------------------------------------------------------------------
# Device discovery  (merged from qualcomm_device_info.py)
# ---------------------------------------------------------------------------

_RE_BDF_PATH = re.compile(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]')
_RE_RC_PATH  = re.compile(r'pci([0-9a-fA-F]{4}:[0-9a-fA-F]{2})')


def _sysfs_pci_path(bdf: str) -> Tuple[Optional[str], List[str]]:
    for candidate in (bdf, bdf.split(":", 1)[-1]):
        try:
            target = os.readlink(f"/sys/bus/pci/devices/{candidate}")
            break
        except OSError:
            continue
    else:
        return None, []
    rc_m = _RE_RC_PATH.search(target)
    return (rc_m.group(1) if rc_m else None), _RE_BDF_PATH.findall(target)


def _pci_hierarchy(root_complex: Optional[str], path: List[str]) -> Dict[str, Any]:
    n = len(path)

    def at(neg_idx: int) -> Optional[str]:
        pos = n + neg_idx
        return path[pos] if 0 <= pos < n else None

    return {
        "root_complex": root_complex,
        "l3_up":        at(-7),
        "l2_up":        at(-5),
        "l1_up":        at(-3),
        "device":       at(-1),
        "path_depth":   n,
    }


def _parse_qaic_devices(output: str) -> List[Dict[str, Any]]:
    _re_qid    = re.compile(r'^QID\s+(\d+)\s*$')
    _re_pci    = re.compile(
        r'PCI\s+Address\s*:\s*([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])',
        re.IGNORECASE,
    )
    _re_status = re.compile(r'^Status\s*:\s*(\S+)', re.IGNORECASE)

    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for line in output.splitlines():
        stripped = line.strip()
        m = _re_qid.match(stripped)
        if m:
            if current is not None:
                devices.append(current)
            current = {"qid": int(m.group(1)), "bdf": None, "status": None}
            continue
        if current is None:
            continue
        m = _re_pci.search(stripped)
        if m:
            current["bdf"] = m.group(1)
            continue
        m = _re_status.match(stripped)
        if m:
            current["status"] = m.group(1).lower()

    if current is not None:
        devices.append(current)
    return devices


def _get_ready_qid_groups(
    mqts: int,
    level: str,
    qaic_util_cmd: str = "/opt/qti-aic/tools/qaic-util -q",
    allowed_qids: Optional[set] = None,
    logger=None,
) -> Tuple[List[List[int]], str]:
    """
    Discover ready QIDs via qaic-util and group them for inference instances.

    Parameters
    ----------
    mqts  : int  – total QIDs per instance
    level : str  – topology boundary: "L1", "L2", "L3", or "CROSS"

    CROSS – cross-L3-switch (inter-L3) grouping
        Ignores L3 switch boundaries entirely.
        Groups QIDs across ALL cards in the system.
        qids_per_card = mqts // total_num_cards
        Each instance takes qids_per_card QIDs from every card.
        This tests communication that must traverse between L3 switches.
        Example: 8 cards × 24 SOCs, mqts=8 → 1 QID/card/instance → 24 instances,
                 each spanning all 8 cards (4 from L3-switch-1 + 4 from L3-switch-2).
    """
    def log(msg: str):
        if logger:
            logger.info(msg)
        else:
            print(msg)

    log(f"[Device Discovery] Running: {qaic_util_cmd}")
    try:
        result = subprocess.run(
            shlex.split(qaic_util_cmd), shell=False, capture_output=True, text=True, timeout=60
        )
        output = result.stdout
    except Exception as exc:
        raise RuntimeError(f"Failed to run '{qaic_util_cmd}': {exc}") from exc

    all_devices = _parse_qaic_devices(output)
    ready = [d for d in all_devices if d["status"] == "ready" and d["bdf"] is not None]

    log(f"[Device Discovery] {len(all_devices)} total device(s), {len(ready)} Ready.")
    if not ready:
        raise RuntimeError(
            f"No Ready devices found from '{qaic_util_cmd}'. "
            "Ensure devices are powered on and the driver is loaded."
        )

    if allowed_qids is not None:
        unknown = allowed_qids - {d["qid"] for d in ready}
        if unknown:
            log(f"[Device Discovery] Warning: QID(s) {sorted(unknown)} not found or not ready — skipping.")
        ready = [d for d in ready if d["qid"] in allowed_qids]
        log(f"[Device Discovery] Using user-specified QIDs: {sorted(d['qid'] for d in ready)}")
        if not ready:
            raise RuntimeError(
                f"None of the specified QIDs {sorted(allowed_qids)} are ready. "
                "Check QID numbers and device status."
            )

    for dev in ready:
        rc, path = _sysfs_pci_path(dev["bdf"])
        dev["hier"] = _pci_hierarchy(rc, path)

    log("[Device Discovery] Ready QIDs with PCI hierarchy:")
    for dev in sorted(ready, key=lambda d: d["qid"]):
        h = dev["hier"]
        log(f"  QID {dev['qid']:4d}  BDF={dev['bdf']}  depth={h['path_depth']}"
            f"  L1={h['l1_up']}  L2={h['l2_up']}  L3={h['l3_up']}")

    level_upper = level.strip().upper()
    if level_upper not in ("L1", "L2", "L3", "CROSS"):
        raise ValueError(f"--level must be L1, L2, L3, or CROSS, got: {level!r}")

    level_key = {"L1": "l1_up", "L2": "l2_up", "L3": "l3_up"}.get(level_upper)

    if level_upper in ("L1", "L2"):
        switch_groups: Dict[str, List[int]] = {}
        for dev in ready:
            sw = dev["hier"].get(level_key)
            if not sw:
                log(f"[Device Discovery] QID {dev['qid']} has no {level_upper} switch "
                    f"(depth={dev['hier']['path_depth']}). Skipping.")
                continue
            switch_groups.setdefault(sw, []).append(dev["qid"])

        if not switch_groups:
            raise RuntimeError(
                f"No devices could be grouped at {level_upper} level. "
                "Check PCI hierarchy depth."
            )

        max_qids_per_switch = max(len(q) for q in switch_groups.values())
        if max_qids_per_switch < mqts:
            next_level = {"L1": "L2", "L2": "L3"}.get(level_upper, "a higher level")
            raise RuntimeError(
                f"Cannot form any instance at {level_upper} level with mqts={mqts}.\n"
                f"  Largest {level_upper} switch has only {max_qids_per_switch} ready QID(s), "
                f"but mqts={mqts} requires at least {mqts} QIDs per switch.\n"
                f"  Options:\n"
                f"    1. Reduce --mqts to <= {max_qids_per_switch}\n"
                f"    2. Use --level {next_level}"
            )

        chunks: List[List[int]] = []
        insufficient_switches: List[Tuple[str, int]] = []

        for sw_bdf, qids in sorted(switch_groups.items()):
            sorted_qids = sorted(qids)
            n_qids      = len(sorted_qids)
            usable      = (n_qids // mqts) * mqts

            if usable == 0:
                log(f"[Device Discovery] Switch {sw_bdf}: only {n_qids} QID(s) "
                    f"< mqts={mqts}. No instances from this switch (skipped).")
                insufficient_switches.append((sw_bdf, n_qids))
                continue

            if usable < n_qids:
                log(f"[Device Discovery] Switch {sw_bdf}: {n_qids} QIDs, "
                    f"not evenly divisible by mqts={mqts}. "
                    f"Using {usable} ({n_qids - usable} QID(s) unused).")

            for i in range(usable // mqts):
                chunks.append(sorted_qids[i * mqts:(i + 1) * mqts])

        if insufficient_switches:
            log(f"[Device Discovery] {len(insufficient_switches)} switch(es) skipped "
                f"(< mqts={mqts} QIDs each): "
                + ", ".join(f"{bdf}({n} QIDs)" for bdf, n in insufficient_switches))

        if not chunks:
            raise RuntimeError(
                f"No instances could be formed at {level_upper} level with mqts={mqts}. "
                f"All {level_upper} switches have fewer than {mqts} ready QIDs."
            )

        desc = (f"level={level_upper}, mqts={mqts}, "
                f"{len(switch_groups)} switch(es) total, "
                f"{len(switch_groups) - len(insufficient_switches)} usable, "
                f"{len(chunks)} instance(s)")

    elif level_upper == "CROSS":
        # ── CROSS: span ALL cards across ALL L3 switches ──────────────────
        # Group by L2 switch (card), ignoring L3 boundaries entirely
        all_cards: Dict[str, List[int]] = {}
        for dev in ready:
            l2 = dev["hier"].get("l2_up")
            if not l2:
                log(f"[Device Discovery] QID {dev['qid']} has no L2 switch "
                    f"(depth={dev['hier']['path_depth']}). Skipping.")
                continue
            all_cards.setdefault(l2, []).append(dev["qid"])

        if not all_cards:
            raise RuntimeError(
                "No devices could be grouped at CROSS level. "
                "Check PCI hierarchy depth (need depth >= 5)."
            )

        # ── Identify L3 switches early for boundary validation ─────────────
        # Build a QID→L3 mapping used both for the global check and for the
        # per-instance validation that follows chunk construction.
        l3_switches: set = set()
        qid_to_l3: Dict[int, Optional[str]] = {}
        for dev in ready:
            l3 = dev["hier"].get("l3_up")
            qid_to_l3[dev["qid"]] = l3
            if l3:
                l3_switches.add(l3)

        log(f"[Device Discovery] L3 switches spanned by ready devices: {sorted(l3_switches)}")

        if len(l3_switches) < 2:
            raise RuntimeError(
                "All selected devices are under the same L3 switch. "
                "CROSS-level test is invalid for this configuration."
            )

        n_cards = len(all_cards)

        # ── Uneven distribution: when mqts is not evenly divisible by
        #    n_cards, distribute the mqts QIDs as evenly as possible so
        #    that every instance still uses exactly mqts QIDs while
        #    spanning ALL cards.
        #
        #    base_per_card : minimum QIDs every card contributes
        #    extra_cards   : first `extra_cards` cards contribute one more
        #
        #    Example – mqts=8, n_cards=6:
        #      base_per_card=1, extra_cards=2
        #      → cards 0,1 contribute 2 QIDs each
        #      → cards 2,3,4,5 contribute 1 QID each
        #      → 2+2+1+1+1+1 = 8 QIDs per instance  ✓
        base_per_card = mqts // n_cards
        extra_cards   = mqts % n_cards   # 0 when perfectly even

        if base_per_card == 0:
            raise RuntimeError(
                f"Cannot form CROSS instances with mqts={mqts} across {n_cards} card(s): "
                f"mqts must be >= n_cards ({n_cards}) so that every card contributes "
                f"at least 1 QID per instance. "
                f"Increase --mqts to at least {n_cards}."
            )

        # Deterministic card order (sorted by L2 BDF)
        sorted_card_items = sorted(all_cards.items())

        # Per-card QID contribution for each instance
        card_contributions = [
            base_per_card + (1 if i < extra_cards else 0)
            for i in range(n_cards)
        ]

        if extra_cards > 0:
            log(
                f"[Device Discovery] CROSS: mqts={mqts} is not evenly divisible by "
                f"n_cards={n_cards}. Distributing unevenly: "
                f"{extra_cards} card(s) contribute {base_per_card + 1} QID(s), "
                f"{n_cards - extra_cards} card(s) contribute {base_per_card} QID(s). "
                f"Each instance uses exactly {mqts} QIDs spanning all {n_cards} card(s)."
            )

        # Sorted QID list per card
        sorted_card_qids = [sorted(qids) for _, qids in sorted_card_items]

        # Number of instances is limited by whichever card runs out of QIDs first
        n_instances = min(
            len(sorted_card_qids[i]) // card_contributions[i]
            for i in range(n_cards)
        )

        if n_instances == 0:
            raise RuntimeError(
                f"Cannot form any CROSS instance with mqts={mqts} across {n_cards} card(s): "
                f"at least one card has fewer ready QIDs than its required contribution "
                f"(per-card contributions: {card_contributions})."
            )

        log(f"[Device Discovery] CROSS level: {n_cards} card(s) across "
            f"{len(l3_switches)} L3 switch(es), mqts={mqts} → "
            f"per-card contributions: {card_contributions}, "
            f"{n_instances} instance(s)")

        chunks = []
        for slot in range(n_instances):
            instance_qids: List[int] = []
            for i, card_qids in enumerate(sorted_card_qids):
                n_from_card = card_contributions[i]
                start = slot * n_from_card
                instance_qids.extend(card_qids[start:start + n_from_card])
            chunks.append(sorted(instance_qids))

        # ── Per-instance L3 switch boundary validation ─────────────────────
        # Every CROSS instance must have at least one QID under a *different*
        # L3 switch than the rest.  Instances where all QIDs share the same
        # L3 switch are skipped; inference is not executed for them.
        valid_chunks: List[List[int]] = []
        skipped_count = 0
        for chunk in chunks:
            chunk_l3_switches = {
                qid_to_l3.get(qid) for qid in chunk if qid_to_l3.get(qid)
            }
            if len(chunk_l3_switches) < 2:
                log(
                    f"[Device Discovery] CROSS: Instance QIDs {chunk} skipped — "
                    "All selected devices are under the same L3 switch. "
                    "CROSS-level test is invalid for this configuration."
                )
                skipped_count += 1
            else:
                valid_chunks.append(chunk)

        if skipped_count > 0:
            log(
                f"[Device Discovery] CROSS: {skipped_count} instance(s) skipped "
                f"(same-L3-switch constraint). "
                f"{len(valid_chunks)} valid instance(s) remain."
            )

        if not valid_chunks:
            raise RuntimeError(
                "All selected devices are under the same L3 switch. "
                "CROSS-level test is invalid for this configuration."
            )

        chunks = valid_chunks

        if extra_cards > 0:
            desc = (
                f"level=CROSS(uneven), mqts={mqts}, "
                f"{extra_cards} card(s)×{base_per_card + 1} QIDs + "
                f"{n_cards - extra_cards} card(s)×{base_per_card} QIDs, "
                f"{n_cards} card(s) across {len(l3_switches)} L3 switch(es), "
                f"{len(chunks)} instance(s)"
            )
        else:
            desc = (
                f"level=CROSS, mqts={mqts}, "
                f"{n_cards} card(s) across {len(l3_switches)} L3 switch(es), "
                f"{len(chunks)} instance(s)"
            )

    else:  # L3
        l3_groups: Dict[str, Dict[str, List[int]]] = {}
        for dev in ready:
            l3 = dev["hier"].get("l3_up")
            l2 = dev["hier"].get("l2_up")
            if not l3 or not l2:
                log(f"[Device Discovery] QID {dev['qid']} missing L3/L2 switch "
                    f"(depth={dev['hier']['path_depth']}). Skipping.")
                continue
            l3_groups.setdefault(l3, {}).setdefault(l2, []).append(dev["qid"])

        if not l3_groups:
            raise RuntimeError(
                "No devices could be grouped at L3 level. "
                "Check PCI hierarchy depth (need depth >= 7)."
            )

        chunks = []
        for l3_bdf, cards in sorted(l3_groups.items()):
            n_cards = len(cards)
            if mqts % n_cards != 0:
                raise ValueError(
                    f"mqts={mqts} is not evenly divisible by the number of cards "
                    f"({n_cards}) under L3 switch {l3_bdf}. "
                    f"Choose a mqts that is a multiple of {n_cards}."
                )
            qids_per_card = mqts // n_cards

            sorted_cards = {l2: sorted(qids) for l2, qids in sorted(cards.items())}
            min_qids_per_card = min(len(q) for q in sorted_cards.values())
            usable_per_card   = (min_qids_per_card // qids_per_card) * qids_per_card
            n_instances       = usable_per_card // qids_per_card

            log(f"[Device Discovery] L3 switch {l3_bdf}: {n_cards} card(s), "
                f"min {min_qids_per_card} QIDs/card, mqts={mqts} → "
                f"{qids_per_card} QIDs/card/instance, {n_instances} instance(s)")

            for slot in range(n_instances):
                instance_qids: List[int] = []
                for l2_bdf, qids in sorted_cards.items():
                    start = slot * qids_per_card
                    instance_qids.extend(qids[start:start + qids_per_card])
                chunks.append(sorted(instance_qids))

        desc = (f"level=L3, mqts={mqts}, "
                f"{len(l3_groups)} L3 switch(es), {len(chunks)} instance(s)")

    log(f"[Device Discovery] Grouping: {desc}")
    for idx, chunk in enumerate(chunks):
        log(f"  Instance {idx:3d} → QIDs {chunk}")

    return chunks, desc


# ---------------------------------------------------------------------------
# Level argument validator
# ---------------------------------------------------------------------------

def _parse_level_bench(value: str) -> str:
    _VALID = {"L1", "L2", "L3", "CROSS"}
    parts = [p.strip().upper() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("--level cannot be empty")
    invalid = [p for p in parts if p not in _VALID]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"Invalid level(s): {invalid}. "
            f"Valid values: {sorted(_VALID)}. "
            f"Combine with comma, e.g. l2,l3 or l2,l3,cross"
        )
    return ",".join(dict.fromkeys(parts))


# ---------------------------------------------------------------------------
# Per-level batch runner
# ---------------------------------------------------------------------------

def _run_level_batch(
    level: str,
    qpc: str,
    mqts: int,
    qaic_util_cmd: str,
    context_length: int,
    input_len: int,
    max_new_tokens: int,
    run_duration: Optional[float],
    tolerance: float,
    logger,
    allowed_qids: Optional[set] = None,
) -> Tuple[List[List[int]], List[Optional[Dict]], List[Optional[float]]]:
    """
    For a single level (L1, L2, or L3):
      1. Discover and group QIDs
      2. Load all instances in parallel
      3. Run all instances in parallel
      4. Unload all instances in parallel
    Returns (device_id_chunks, results, load_times).
    """
    logger.info("=" * 60)
    logger.info(f"  Discovering QID groups for level {level} ...")
    logger.info("=" * 60)
    chunks, desc = _get_ready_qid_groups(
        mqts=mqts,
        level=level,
        qaic_util_cmd=qaic_util_cmd,
        allowed_qids=allowed_qids,
        logger=logger,
    )
    num_instances = len(chunks)
    logger.info(f"  Grouping: {desc}")
    for i, chunk in enumerate(chunks):
        logger.info(f"    Instance {i:3d} → QIDs {chunk}")

    # ── Load all instances in parallel ────────────────────────────────────
    logger.info("-" * 60)
    logger.info(f"  [{level}] Loading {num_instances} instance(s) in parallel ...")
    logger.info("-" * 60)
    benchmarks: List[Optional[QAICBenchmark]] = [None] * num_instances

    def _load(i, dev_chunk):
        logger.info(f"  [{level}] Instance {i} | devices={dev_chunk}")
        return QAICBenchmark(qpc, dev_chunk, context_length, logger)

    with ThreadPoolExecutor(max_workers=num_instances) as executor:
        futures = {executor.submit(_load, i, chunk): i for i, chunk in enumerate(chunks)}
        for future in as_completed(futures):
            i = futures[future]
            try:
                benchmarks[i] = future.result()
            except Exception as exc:
                logger.error(f"  [{level}] Instance {i} failed to load: {exc}")

    logger.info(f"  [{level}] All QPCs loaded.")

    # ── Run all instances in parallel ─────────────────────────────────────
    logger.info("-" * 60)
    logger.info(f"  [{level}] Running inference for {num_instances} instance(s) in parallel ...")
    logger.info("-" * 60)
    results: List[Optional[Dict]] = [None] * num_instances

    with ThreadPoolExecutor(max_workers=num_instances) as executor:
        futures = {
            executor.submit(bench.run, input_len, max_new_tokens, run_duration): i
            for i, bench in enumerate(benchmarks)
            if bench is not None
        }
        for future in as_completed(futures):
            i = futures[future]
            try:
                results[i] = future.result()
            except Exception as exc:
                logger.error(f"  [{level}] Instance {i} inference failed: {exc}")

    logger.info(f"  [{level}] All instances completed inference.")

    # ── Unload all instances in parallel ──────────────────────────────────
    logger.info("-" * 60)
    logger.info(f"  [{level}] Unloading {num_instances} instance(s) in parallel ...")
    logger.info("-" * 60)

    def _unload(i, bench):
        logger.info(f"  [{level}] Unloading instance {i} ...")
        bench.unload()

    with ThreadPoolExecutor(max_workers=num_instances) as executor:
        futures = {
            executor.submit(_unload, i, bench): i
            for i, bench in enumerate(benchmarks)
            if bench is not None
        }
        for future in as_completed(futures):
            i = futures[future]
            try:
                future.result()
            except Exception as exc:
                logger.error(f"  [{level}] Instance {i} failed to unload: {exc}")

    logger.info(f"  [{level}] All QPCs unloaded.")

    load_times = [b.load_time_s if b is not None else None for b in benchmarks]
    return chunks, results, load_times


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="LLM functional test: multi-instance AIC inference benchmark.\n\n"
                    "When multiple levels are given (e.g. --level L2,L3), each level\n"
                    "runs as a separate sequential batch (all L2 instances first,\n"
                    "then all L3 instances). Within each batch, instances run in parallel."
    )
    parser.add_argument("--qpc", required=True, help="Path to compiled QPC")
    parser.add_argument(
        "--mqts", type=int, required=True,
        help="Total number of QIDs per inference instance.",
    )
    parser.add_argument(
        "--level", default="L2,L3,CROSS", type=_parse_level_bench,
        metavar="{L1|L2|L3|CROSS|L2,L3|L2,L3,CROSS|...}",
        help=(
            "Topology boundary for QID grouping (case-insensitive, comma-separated).\n"
            "Each level runs as a separate sequential batch:\n"
            "  L1     cluster-local (QIDs within same L1 switch)\n"
            "  L2     card-local    (QIDs within same card / L2 switch)\n"
            "  L3     intra-L3      (QIDs spread across cards under same L3 switch)\n"
            "  CROSS  inter-L3      (QIDs spread across ALL cards, spanning L3 switches)\n"
            "Example: --level L2,L3,CROSS  → L2 batch, then L3 batch, then CROSS batch\n"
            "         --level CROSS        → only cross-L3-switch instances"
        ),
    )
    parser.add_argument(
        "--qaic-util", dest="qaic_util",
        default="/opt/qti-aic/tools/qaic-util -q",
        help="Command used to query device status",
    )
    parser.add_argument(
        "--qids", default=None,
        help=(
            "Comma-separated QIDs or ranges to use, e.g. --qids 0,1,4,5 or "
            "--qids 0-23 or --qids 0-7,16-23. Ranges are inclusive on both ends. "
            "If omitted, all ready QIDs are used."
        ),
    )
    parser.add_argument("--context-length", type=int, required=True)
    parser.add_argument("--input-len", type=int, default=128)
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument(
        "--tolerance", type=float, default=5.0,
        help="Max allowed %% deviation of any metric from the mean for PASS (default: 5.0)",
    )
    parser.add_argument(
        "--log-dir", default=datetime.now().strftime("%Y%m%d_%H%M%S"),
        help="Directory for log files",
    )
    parser.add_argument(
        "--run-duration", type=float, default=None,
        help="Wall-clock seconds to run inference per instance. "
             "If omitted, one prefill+decode cycle is run.",
    )
    args = parser.parse_args()

    levels = args.level.split(",")   # e.g. ["L2", "L3"]

    logger = _setup_logger(args.log_dir)

    allowed_qids: Optional[set] = None
    if args.qids:
        allowed_qids = set()
        for part in args.qids.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                start, end = part.split("-", 1)
                allowed_qids.update(range(int(start.strip()), int(end.strip()) + 1))
            else:
                allowed_qids.add(int(part))
        logger.info(f"User-specified QIDs: {sorted(allowed_qids)}")

    logger.info(
        f"LLM Functional Test | mqts={args.mqts} | levels={levels} | "
        f"input_len={args.input_len} | max_new_tokens={args.max_new_tokens}"
    )
    logger.info(
        "Run order: each level is a separate sequential batch "
        "(instances within a batch run in parallel)."
    )

    # Accumulate results across all levels
    all_chunks:       List[List[int]]          = []
    all_results:      List[Optional[Dict]]     = []
    all_load_times:   List[Optional[float]]    = []
    all_level_labels: List[str]                = []   # for logging

    for level_idx, level in enumerate(levels):
        logger.info("")
        logger.info("=" * 60)
        logger.info(
            f"▶  LEVEL BATCH {level_idx + 1}/{len(levels)}  –  {level}"
        )
        logger.info("=" * 60)

        try:
            chunks, results, load_times = _run_level_batch(
                level=level,
                qpc=args.qpc,
                mqts=args.mqts,
                qaic_util_cmd=args.qaic_util,
                context_length=args.context_length,
                input_len=args.input_len,
                max_new_tokens=args.max_new_tokens,
                run_duration=args.run_duration,
                tolerance=args.tolerance,
                logger=logger,
                allowed_qids=allowed_qids,
            )
        except (RuntimeError, ValueError) as exc:
            logger.error(f"  [{level}] Level batch failed: {exc}")
            continue

        all_chunks.extend(chunks)
        all_results.extend(results)
        all_load_times.extend(load_times)
        all_level_labels.extend([level] * len(chunks))

        # Per-level status summary
        level_status, level_inst_statuses = _compute_status(results, args.tolerance)
        logger.info(f"  [{level}] Level status: {level_status}")

    if not all_results:
        logger.error("No instances ran successfully across any level. Exiting.")
        import sys; sys.exit(1)

    # ── Final aggregated results ──────────────────────────────────────────
    logger.info("")
    logger.info("=" * 60)
    logger.info("AGGREGATED RESULTS (all levels)")
    logger.info("=" * 60)

    overall_status, instance_statuses = _compute_status(all_results, args.tolerance)

    _print_results_table(
        all_results, all_chunks, all_load_times,
        instance_statuses, overall_status, logger,
    )

    csv_path = _write_results_csv(
        all_results,
        [args.qpc] * len(all_results),
        [",".join(map(str, chunk)) for chunk in all_chunks],
        args.input_len, args.max_new_tokens,
        all_load_times,
        instance_statuses, overall_status,
        args.log_dir,
        level_labels=all_level_labels,
    )
    logger.info(f"Results CSV    : {csv_path}")
    logger.info(f"Overall status : {overall_status}")


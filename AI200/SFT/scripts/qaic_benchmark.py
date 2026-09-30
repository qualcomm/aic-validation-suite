# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear
import argparse
import logging
import os
from datetime import datetime
from time import perf_counter
from typing import Dict, List, Optional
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
aic_to_np_dtype_mapping = {
    aicapi.FLOAT_TYPE: np.dtype(np.float32),
    aicapi.FLOAT_16_TYPE: np.dtype(np.float16),
    aicapi.INT8_Q_TYPE: np.dtype(np.int8),
    aicapi.UINT8_Q_TYPE: np.dtype(np.uint8),
    aicapi.INT16_Q_TYPE: np.dtype(np.int16),
    aicapi.INT32_Q_TYPE: np.dtype(np.int32),
    aicapi.INT32_I_TYPE: np.dtype(np.int32),
    aicapi.INT64_I_TYPE: np.dtype(np.int64),
    aicapi.INT8_TYPE: np.dtype(np.int8),
}
class QAICInferenceSession:
    def __init__(
        self,
        qpc_path: str,
        device_ids: Optional[List[int]] = None,
        activate: bool = True,
        enable_debug_logs: bool = False,
    ):
        # Load QPC
        if device_ids is not None:
            devices = qaicrt.QIDList(device_ids)
            self.context = qaicrt.Context(devices)
            self.queue = qaicrt.Queue(self.context, device_ids[0])
        else:
            self.context = qaicrt.Context()
            self.queue = qaicrt.Queue(self.context, 0)  # Async API
        if enable_debug_logs:
            assert (
                self.context.setLogLevel(qaicrt.QLogLevel.QL_DEBUG) == qaicrt.QStatus.QS_SUCCESS
            ), "Failed to setLogLevel"
        qpc = qaicrt.Qpc(qpc_path)
        # Load IO Descriptor
        iodesc = aicapi.IoDesc()
        status, iodesc_data = qpc.getIoDescriptor()
        assert status == qaicrt.QStatus.QS_SUCCESS, "Failed to getIoDescriptor"
        iodesc.ParseFromString(bytes(iodesc_data))
        self.allowed_shapes = [
            [(aic_to_np_dtype_mapping[x.type].itemsize, list(x.dims)) for x in allowed_shape.shapes]
            for allowed_shape in iodesc.allowed_shapes
        ]
        self.bindings = iodesc.selected_set.bindings
        self.binding_index_map = {binding.name: binding.index for binding in self.bindings}
        # Create and load Program
        prog_properties = qaicrt.QAicProgramProperties()
        prog_properties.SubmitRetryTimeoutMs = 60_000
        if device_ids and len(device_ids) > 1:
            prog_properties.devMapping = ":".join(map(str, device_ids))
        self.program = qaicrt.Program(self.context, None, qpc, prog_properties)
        assert self.program.load() == qaicrt.QStatus.QS_SUCCESS, "Failed to load program"
        if activate:
            self.activate()
        # Create input qbuffers and buf_dims
        self.qbuffers = [qaicrt.QBuffer(bytes(binding.size)) for binding in self.bindings]
        self.buf_dims = qaicrt.BufferDimensionsVecRef(
            [
                (aic_to_np_dtype_mapping[binding.type].itemsize, list(binding.dims))
                for binding in self.bindings
            ]
        )
    @property
    def input_names(self) -> List[str]:
        return [
            binding.name for binding in self.bindings if binding.dir == aicapi.BUFFER_IO_TYPE_INPUT
        ]
    @property
    def output_names(self) -> List[str]:
        return [
            binding.name for binding in self.bindings if binding.dir == aicapi.BUFFER_IO_TYPE_OUTPUT
        ]
    def activate(self):
        self.program.activate()
        self.execObj = qaicrt.ExecObj(self.context, self.program)
    def deactivate(self):
        del self.execObj
        self.program.deactivate()
    def set_buffers(self, buffers: Dict[str, np.ndarray]):
        for buffer_name, buffer in buffers.items():
            if buffer_name not in self.binding_index_map:
                warn(f'Buffer: "{buffer_name}" not found')
                continue
            buffer_index = self.binding_index_map[buffer_name]
            self.qbuffers[buffer_index] = qaicrt.QBuffer(buffer.tobytes())
            self.buf_dims[buffer_index] = (
                buffer.itemsize,
                buffer.shape if len(buffer.shape) > 0 else (1,),
            )
    def skip_buffers(self, skipped_buffer_names: List[str]):
        self.set_buffers({k: np.array([]) for k in skipped_buffer_names})
    def run(self, inputs: Dict[str, np.ndarray]) -> Dict[str, np.ndarray]:
        # Set inputs
        self.set_buffers(inputs)
        assert (
            self.execObj.setData(self.qbuffers, self.buf_dims) == qaicrt.QStatus.QS_SUCCESS
        ), "Failed to setData"
        # # Run with sync API
        # if self.execObj.run(self.qbuffers) != qaicrt.QStatus.QS_SUCCESS:
        # Run with async API
        assert self.queue.enqueue(self.execObj) == qaicrt.QStatus.QS_SUCCESS, "Failed to enqueue"
        if self.execObj.waitForCompletion() != qaicrt.QStatus.QS_SUCCESS:
            error_message = "Failed to run"
            # Print additional error messages for unmatched dimension error
            if self.allowed_shapes:
                error_message += "\n\n"
                error_message += '(Only if "No matching dimension found" error is present above)'
                error_message += "\nAllowed shapes:"
                for i, allowed_shape in enumerate(self.allowed_shapes):
                    error_message += f"\n{i}\n"
                    for binding, (elemsize, shape), (_, passed_shape) in zip(
                        self.bindings, allowed_shape, self.buf_dims
                    ):
                        if passed_shape[0] == 0:
                            if not binding.is_partial_buf_allowed:
                                warn(f"Partial buffer not allowed for: {binding.name}")
                            continue
                        error_message += f"{binding.name}:\t{elemsize}\t{shape}\n"
                error_message += "\n\nPassed shapes:\n"
                for binding, (elemsize, shape) in zip(self.bindings, self.buf_dims):
                    if shape[0] == 0:
                        continue
                    error_message += f"{binding.name}:\t{elemsize}\t{shape}\n"
            raise ValueError(error_message)
        # Get output buffers
        status, output_qbuffers = self.execObj.getData()
        assert status == qaicrt.QStatus.QS_SUCCESS, "Failed to getData"
        # Build output
        outputs = {}
        for output_name in self.output_names:
            buffer_index = self.binding_index_map[output_name]
            if self.qbuffers[buffer_index].size == 0:
                continue
            outputs[output_name] = np.frombuffer(
                bytes(output_qbuffers[buffer_index]),
                aic_to_np_dtype_mapping[self.bindings[buffer_index].type],
            ).reshape(self.buf_dims[buffer_index][1])
        return outputs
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
class QAICBenchmark:
    def __init__(self, qpc, device_id, context_length, logger):
        self.logger = logger
        self.logger.info("Loading QPC ...")
        t0 = perf_counter()
        self.session = QAICInferenceSession(qpc, device_id, activate=True)
        self.logger.info(f"QPC loaded in {perf_counter() - t0:.2f}s")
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
    def _set_prefill_logits_buf(self):
        self.session.set_buffers(
            {"logits": np.zeros((1, 1, self.logits_size), dtype=np.float32)}
        )
    def _set_decode_logits_buf(self):
        self.session.set_buffers(
            {"logits": np.zeros((self.batch_size, 1, self.logits_size), dtype=np.float32)}
        )
    def _create_inputs(self, input_seq_len):
        num_chunks = -(input_seq_len // -self.prefill_seq_len)  # ceil divide
        padded_len = num_chunks * self.prefill_seq_len
        self.num_chunks = num_chunks
        self.logger.debug(f"Input | input_seq_len={input_seq_len} | padded_len={padded_len} | num_chunks={num_chunks}")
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
    def run(self, input_seq_len, max_new_tokens):
        self.logger.info(
            f"Benchmark config | batch={self.batch_size} | input_len={input_seq_len} "
            f"| max_new_tokens={max_new_tokens} | vocab_size={self.logits_size}"
        )
        self.logger.info("Warming up ...")
        warm_inputs = self._create_inputs(input_seq_len)
        dec_inputs, _ = self._prefill(warm_inputs)
        self._decode(dec_inputs, max_new_tokens)
        self.logger.info("Warmup done.")
        inputs = self._create_inputs(input_seq_len)
        dec_inputs, ttft = self._prefill(inputs)
        token_times = self._decode(dec_inputs, max_new_tokens)
        n = len(token_times)
        total_decode_time = sum(token_times)
        tpot_ms = (total_decode_time / n) * 1000
        decode_tps = (self.batch_size * n) / total_decode_time
        total_tps = (self.batch_size * n) / (ttft + total_decode_time)
        self.logger.info("=" * 46)
        self.logger.info(f"  TTFT            : {ttft * 1000:>10.2f} ms")
        self.logger.info(f"  TPOT            : {tpot_ms:>10.2f} ms/token")
        self.logger.info(f"  Decode tok/sec  : {decode_tps:>10.2f}")
        self.logger.info(f"  Total  tok/sec  : {total_tps:>10.2f}")
        self.logger.info("=" * 46)
        return {
            "ttft_ms": ttft * 1000,
            "tpot_ms": tpot_ms,
            "decode_tps": decode_tps,
            "total_tps": total_tps,
        }
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AIC inference benchmark")
    parser.add_argument("--qpc", required=True, help="Path to compiled QPC")
    parser.add_argument("--device-id", type=str, default='0')
    parser.add_argument("--context-length", type=int, required=True)
    parser.add_argument("--input-len", type=int, default=128)
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument("--log-dir", default="logs", help="Directory for log files")
    args = parser.parse_args()
    args.device_id = [int(i) for i in args.device_id.split(',')]
    logger = _setup_logger(args.log_dir)
    bench = QAICBenchmark(args.qpc, args.device_id, args.context_length, logger)
    bench.run(args.input_len, args.max_new_tokens)

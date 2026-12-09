"""Streaming dual-endian parser and verifier.

A single sequential pass over the file drives two interpretation state
machines (little- and big-endian) at once, so peak memory stays bounded by
the 64 KiB read chunk plus a 16-byte sample carry, regardless of file size.
"""

from __future__ import annotations

import struct
import zlib

from .format import (
    BLOCK_HEAD_SIZE,
    HEADER_SIZE,
    READ_CHUNK,
    SAMPLE_SIZE,
    FormatError,
    parse_header,
)

_LE = struct.Struct("<Qii")
_BE = struct.Struct(">Qii")
ENDIANS = ("le", "be")


class _Stream:
    """Chunked reader with exact-take semantics; short take means EOF."""

    def __init__(self, f):
        self._f = f
        self._buf = bytearray()
        self.eof = False

    def take(self, n: int) -> bytes:
        while len(self._buf) < n and not self.eof:
            chunk = self._f.read(READ_CHUNK)
            if not chunk:
                self.eof = True
                break
            self._buf.extend(chunk)
        if not self._buf:
            return b""
        out = bytes(self._buf[:n])
        del self._buf[: n]
        return out

    def take_required(self, n: int, what: str) -> bytes:
        out = self.take(n)
        if len(out) < n:
            raise FormatError(f"truncated file while reading {what}")
        return out


class _SemanticState:
    """Per-endian running verdict for one interpretation."""

    __slots__ = (
        "tmin",
        "tmax",
        "valid",
        "prev_ts",
        "first_error",
        "first_sample",
        "last_sample",
    )

    def __init__(self, tmin: int, tmax: int):
        self.tmin = tmin
        self.tmax = tmax
        self.valid = True
        self.prev_ts = None
        self.first_error = None
        self.first_sample = None
        self.last_sample = None

    def check(self, global_index: int, block_index: int, in_block: int,
              ts: int, torque: int) -> None:
        """Validate an already-unpacked sample; freeze on first failure."""
        if not self.valid:
            return
        if not (self.tmin <= torque <= self.tmax):
            self.valid = False
            self.first_error = {
                "kind": "torque_out_of_range",
                "global_index": global_index,
                "block_index": block_index,
                "in_block": in_block,
                "timestamp_ns": ts,
                "torque_mnm": torque,
                "detail": (
                    f"torque {torque} mN*m outside "
                    f"[{self.tmin}, {self.tmax}]"
                ),
            }
            return
        if self.prev_ts is not None and ts <= self.prev_ts:
            self.valid = False
            self.first_error = {
                "kind": "timestamp_not_strictly_increasing",
                "global_index": global_index,
                "block_index": block_index,
                "in_block": in_block,
                "timestamp_ns": ts,
                "torque_mnm": torque,
                "detail": (
                    f"timestamp {ts} not greater than previous {self.prev_ts}"
                ),
            }
            return
        self.prev_ts = ts


def analyze(path: str) -> dict:
    """Verify structure/CRC and interpret samples under both endians.

    Returns a result dict.  Structural problems set ``ok=False`` with a
    ``reason``; otherwise per-endian verdicts and a decision are provided.
    """
    states = {}
    first_diff = None
    total_samples = 0
    header = None

    with open(path, "rb") as f:
        stream = _Stream(f)
        try:
            header = parse_header(stream.take_required(HEADER_SIZE, "file header"))
            tmin, tmax = header["torque_min"], header["torque_max"]
            states = {
                "le": _SemanticState(tmin, tmax),
                "be": _SemanticState(tmin, tmax),
            }

            for block_index in range(header["nblocks"]):
                head = stream.take_required(BLOCK_HEAD_SIZE, f"block {block_index} header")
                block_len = _ascii_field(head[0:8], "block_len")
                sample_count = _ascii_field(head[8:16], "sample_count")
                try:
                    stored_crc = int(head[16:24], 16)
                except ValueError as exc:
                    raise FormatError(
                        f"block {block_index}: CRC not ASCII hex {head[16:24]!r}"
                    ) from exc

                expected_len = BLOCK_HEAD_SIZE + sample_count * SAMPLE_SIZE
                if block_len != expected_len:
                    raise FormatError(
                        f"block {block_index}: bad block length {block_len}, "
                        f"expected {expected_len} "
                        f"(24 header + {sample_count} samples x 16)"
                    )
                if sample_count < 1:
                    raise FormatError(f"block {block_index}: sample_count must be >= 1")

                payload_need = block_len - BLOCK_HEAD_SIZE
                running_crc = 0
                pending = bytearray()
                in_block = 0
                le = states["le"]
                be = states["be"]
                while payload_need:
                    piece = stream.take(min(payload_need, READ_CHUNK))
                    if not piece:
                        raise FormatError(
                            f"truncated file in block {block_index} payload"
                        )
                    payload_need -= len(piece)
                    running_crc = zlib.crc32(piece, running_crc)
                    pending.extend(piece)
                    usable = len(pending) - (len(pending) % SAMPLE_SIZE)
                    view = memoryview(pending)[:usable]
                    any_live = le.valid or be.valid
                    need_diff = first_diff is None
                    # iter_unpack runs the decode in C; pair the two endians.
                    for (le_ts, le_tq, _r), (be_ts, be_tq, _r2) in zip(
                        _LE.iter_unpack(view), _BE.iter_unpack(view)
                    ):
                        global_index = total_samples
                        if le.first_sample is None:
                            le.first_sample = [le_ts, le_tq]
                            be.first_sample = [be_ts, be_tq]
                        le.last_sample = [le_ts, le_tq]
                        be.last_sample = [be_ts, be_tq]
                        if any_live:
                            if le.valid:
                                le.check(global_index, block_index, in_block,
                                         le_ts, le_tq)
                            if be.valid:
                                be.check(global_index, block_index, in_block,
                                         be_ts, be_tq)
                            any_live = le.valid or be.valid
                        if need_diff and (le_ts, le_tq) != (be_ts, be_tq):
                            first_diff = {
                                "global_index": global_index,
                                "block_index": block_index,
                                "in_block": in_block,
                                "le": {"timestamp_ns": le_ts, "torque_mnm": le_tq},
                                "be": {"timestamp_ns": be_ts, "torque_mnm": be_tq},
                            }
                            need_diff = False
                        in_block += 1
                        total_samples += 1
                    view.release()
                    del pending[:usable]
                if pending:  # pragma: no cover - guarded by length math
                    raise FormatError(f"block {block_index}: payload not sample-aligned")
                got_crc = running_crc & 0xFFFFFFFF
                if got_crc != stored_crc:
                    raise FormatError(
                        f"block {block_index}: payload CRC mismatch: stored "
                        f"{stored_crc:08X}, computed {got_crc:08X}"
                    )

            tail = stream.take(1)
            if tail:
                raise FormatError("trailing bytes after last block")
        except FormatError as exc:
            file_size = f.seek(0, 2)
            return {
                "ok": False,
                "reason": str(exc),
                "header": header,
                "file_size": file_size,
            }

    interp = {}
    for key in ENDIANS:
        s = states[key]
        interp[key] = {
            "valid": s.valid,
            "first_error": s.first_error,
            "first_sample": s.first_sample,
            "last_sample": s.last_sample,
        }

    le_ok = interp["le"]["valid"]
    be_ok = interp["be"]["valid"]
    if le_ok and be_ok:
        decision = "auto_le" if first_diff is None else "ambiguous"
        chosen = "le" if first_diff is None else None
    elif le_ok:
        decision, chosen = "auto_le", "le"
    elif be_ok:
        decision, chosen = "auto_be", "be"
    else:
        decision, chosen = "reject", None

    return {
        "ok": True,
        "reason": None,
        "header": header,
        "file_size": f.seek(0, 2) if False else _file_size(path),
        "total_samples": total_samples,
        "interpretations": interp,
        "first_diff": first_diff,
        "decision": decision,
        "chosen": chosen,
    }


def _ascii_field(field: bytes, name: str) -> int:
    if not field.strip() or any(c not in b"0123456789" for c in field):
        raise FormatError(f"{name}: expected ASCII decimal digits, got {field!r}")
    return int(field)


def _file_size(path: str) -> int:
    import os

    return os.path.getsize(path)

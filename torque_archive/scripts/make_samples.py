"""Generate local sample packages covering every adjudication branch.

Run:  python3 -I scripts/make_samples.py [out_dir]

Samples (all legacy mark = blank, i.e. byte order unspecified):
  01_good_le_only.trq          LE valid, BE invalid (timestamps)
  02_good_be_only.trq          BE valid, LE invalid (torque range)
  03_both_valid_identical.trq  both valid, identical samples (auto LE)
  04_ambiguous_both_valid.trq  both valid but different (needs technician)
  05_both_invalid.trq          neither interpretation passes
  06_bad_magic.trq             wrong magic bytes
  07_bad_block_len.trq         block length field inconsistent
  08_truncated.trq             cut off mid payload
  09_bad_crc.trq               block payload corrupted, CRC fails
  10_last_block_eliminates_be.trq  LE valid; BE only fails inside final block
  11_big_128mib_ambiguous.trq  128 MiB dual-valid file for the RSS benchmark
"""

from __future__ import annotations

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.format import (  # noqa: E402
    BLOCK_HEAD_SIZE,
    DEFAULT_TMAX,
    DEFAULT_TMIN,
    ENDIAN_UNKNOWN,
    HEADER_SIZE,
    MAGIC,
    SAMPLE_SIZE,
    build_header,
)
import zlib  # noqa: E402

LE = struct.Struct("<Qii")
BE = struct.Struct(">Qii")


def block(samples: list[tuple[int, int, int]], endian: str) -> bytes:
    st = LE if endian == "le" else BE
    payload = b"".join(st.pack(*s) for s in samples)
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    head = (
        f"{BLOCK_HEAD_SIZE + len(payload):08d}".encode()
        + f"{len(samples):08d}".encode()
        + f"{crc:08X}".encode()
    )
    return head + payload


def package(blocks: list[bytes], nblocks: int, tmin: int, tmax: int,
            mark: bytes = ENDIAN_UNKNOWN, magic: bytes = MAGIC) -> bytes:
    out = bytearray(build_header(nblocks, tmin, tmax, mark))
    if magic != MAGIC:
        out[0:4] = magic
    for b in blocks:
        out.extend(b)
    return bytes(out)


def write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    print(f"wrote {os.path.relpath(path)}  ({len(data)} bytes)")


def main(out_dir: str) -> None:
    tmin, tmax = DEFAULT_TMIN, DEFAULT_TMAX  # +/- 500 N*m in mN*m

    # 01: LE-only. LE timestamps climb (i in the top byte dominates); their
    # BE view starts with byte 00..05 while its last byte is 06..01, so the
    # BE sequence decreases at the first transition.
    le_only = [
        ((i << 56) + (6 - i), 1000 * (i + 1), 0) for i in range(6)
    ]
    write(
        os.path.join(out_dir, "01_good_le_only.trq"),
        package([block(le_only[:3], "le"), block(le_only[3:], "le")], 2, tmin, tmax),
    )

    # 02: BE-only. BE timestamps climb and torque in range; LE view of torque
    # bytes becomes ~0x7B000000-scale values, outside +/- 500_000.
    be_only = [
        (1000 * (i + 1), (i + 1) * 10_000, 0) for i in range(5)
    ]
    # packed BE torque 10000 = 00 00 27 10 -> LE read = 0x10270000 = 270_921_728
    write(
        os.path.join(out_dir, "02_good_be_only.trq"),
        package([block(be_only[:2], "be"), block(be_only[2:4], "be"),
                 block(be_only[4:], "be")], 3, tmin, tmax),
    )

    # 03: both valid and identical: bytes palindromic per field, so LE and BE
    # unpacking yield exactly the same (timestamp, torque) for every sample.
    identical = []
    for i in range(1, 7):
        ts = i * 0x0101010101010101  # mirrored u64: same value in either order
        identical.append((ts, 0, 0))
    write(
        os.path.join(out_dir, "03_both_valid_identical.trq"),
        package([block(identical[:4], "le"), block(identical[4:], "le")], 2, tmin, tmax),
    )

    # 04: ambiguous. Widen range so BE torque view (up to ~2.1e9) is allowed.
    wide_min, wide_max = -2_100_000_000, 2_100_000_000
    amb = []
    for i in range(9):
        ts = 1_000_000 + i * 10_000                 # LE climb
        ts_bytes = ts.to_bytes(8, "little")
        be_ts = int.from_bytes(ts_bytes, "big")     # BE view: also climbs here
        tq = (i + 1) * 1_000                         # LE torque climb-ish
        amb.append((ts, tq, 0))
    # Verify BE ts monotonic with the chosen low-24-bit construction.
    be_views = [int.from_bytes(s[0].to_bytes(8, "little"), "big") for s in amb]
    assert all(be_views[i] < be_views[i + 1] for i in range(len(be_views) - 1))
    write(
        os.path.join(out_dir, "04_ambiguous_both_valid.trq"),
        package([block(amb[:4], "le"), block(amb[4:7], "le"),
                 block(amb[7:], "le")], 3, wide_min, wide_max),
    )

    # 05: both invalid by construction.
    #   LE view: every torque is outside +/- 500_000.
    #   BE view: timestamps are not strictly increasing (BE bytes place the
    #            varying part at the most significant end, in descending order).
    bad = [
        (((6 - i) << 56) + 1000 + i, 900_000 + i, 0) for i in range(4)
    ]
    write(
        os.path.join(out_dir, "05_both_invalid.trq"),
        package([block(bad[:2], "le"), block(bad[2:], "le")], 2, tmin, tmax),
    )

    # 06: bad magic.
    good = block([(1000, 100, 0), (2000, 200, 0)], "le")
    write(
        os.path.join(out_dir, "06_bad_magic.trq"),
        package([good], 1, tmin, tmax, magic=b"XXXX"),
    )

    # 07: bad block length (claim one byte more than header+payload).
    data = bytearray(package([good], 1, tmin, tmax))
    data[HEADER_SIZE:HEADER_SIZE + 8] = b"00000099"
    write(os.path.join(out_dir, "07_bad_block_len.trq"), bytes(data))

    # 08: truncated mid second block.
    two = package([good, block([(3000, 300, 0), (4000, 400, 0)], "le")], 2, tmin, tmax)
    cut = HEADER_SIZE + len(good) + BLOCK_HEAD_SIZE + SAMPLE_SIZE  # 1 of 2 samples
    write(os.path.join(out_dir, "08_truncated.trq"), two[:cut])

    # 09: bad CRC: flip one payload byte without updating CRC.
    data = bytearray(package([good], 1, tmin, tmax))
    data[-1] ^= 0xFF
    write(os.path.join(out_dir, "09_bad_crc.trq"), bytes(data))

    # 10: last block eliminates BE. All timestamps are palindromic (identical
    # and strictly increasing under both orders). Only the final sample's
    # torque differs: LE 123 is in range, its byteswapped BE view is not.
    neutral = [(i * 0x0101010101010101, 0, 0) for i in range(1, 5)]
    last_ts = 5 * 0x0101010101010101
    last = (last_ts, 123, 0)
    assert last[0] > neutral[-1][0]
    last_be_torque = struct.unpack(">i", struct.pack("<i", 123))[0]
    assert not (tmin <= last_be_torque <= tmax), last_be_torque
    final_block_samples = neutral[2:] + [last]
    write(
        os.path.join(out_dir, "10_last_block_eliminates_be.trq"),
        package(
            [block(neutral[:2], "le"), block(final_block_samples, "le")],
            2, tmin, tmax,
        ),
    )

    # 11: 128 MiB dual-valid ambiguous benchmark file.
    big_path = os.path.join(out_dir, "11_big_128mib_ambiguous.trq")
    write_big(big_path, wide_min, wide_max)


def write_big(path: str, tmin: int, tmax: int) -> None:
    target = 128 * 1024 * 1024
    per_block = 64 * 1024  # samples per block -> 1 MiB payload + 24 B
    payload_bytes = per_block * SAMPLE_SIZE
    block_total = BLOCK_HEAD_SIZE + payload_bytes
    usable = target - HEADER_SIZE
    nblocks = usable // block_total
    nblocks = max(1, nblocks)
    with open(path, "wb") as f:
        f.write(build_header(nblocks, tmin, tmax, ENDIAN_UNKNOWN))
        global_i = 0
        for b in range(nblocks):
            payload = bytearray(payload_bytes)
            for j in range(per_block):
                i = global_i
                # Endian-neutral, strictly increasing u64 timestamp.
                # 64-bit word bytes = c3 c2 c1 c0 c0 c1 c2 c3 (palindrome),
                # where c = i+1 climbs. LE and BE reads yield the same value,
                # and the high nibble-byte guarantees global monotonic growth.
                c = i + 1
                c3 = (c >> 24) & 0xFF
                c2 = (c >> 16) & 0xFF
                c1 = (c >> 8) & 0xFF
                c0 = c & 0xFF
                word = bytes((c3, c2, c1, c0, c0, c1, c2, c3))
                ts = int.from_bytes(word, "little")  # == big, palindrome
                # Torque that is valid under BOTH endians but differs:
                # small positive values (1..200 mN*m) are in range under LE,
                # while their byteswapped BE views (~16.8M..3.35G) stay inside
                # the wide +/- 2.1e9 range for small indices. Cap a so the BE
                # view never leaves the range, and verify both readings pass.
                a = 1 + (i % 100)
                tq = a
                be_tq = int.from_bytes(
                    tq.to_bytes(4, "little", signed=True), "big", signed=True
                )
                assert abs(be_tq) <= 2_100_000_000
                LE.pack_into(payload, j * SAMPLE_SIZE, ts, tq, 0)
                global_i += 1
            crc = zlib.crc32(payload) & 0xFFFFFFFF
            f.write(
                f"{block_total:08d}".encode()
                + f"{per_block:08d}".encode()
                + f"{crc:08X}".encode()
            )
            f.write(payload)
    size = os.path.getsize(path)
    print(f"wrote {os.path.relpath(path)}  ({size} bytes, {nblocks} blocks, "
          f"{global_i} samples)")


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tests", "samples",
    )
    main(os.path.abspath(out))

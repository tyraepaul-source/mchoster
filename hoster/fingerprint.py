"""CurseForge's number for a file, by which it recognises a mod: a checksum (Murmur2)
that leaves white space out. Slow in Python, so it runs as a program of its own, at the
lowest priority, and every file is only ever done once (see packs.prints).

    fingerprint.py <server folder>  <  lines of "sha1 path"   >  lines of "sha1 number"
"""
import array
import os
import sys
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import safefs

LIMIT = 300 << 20


def murmur2(data: bytes) -> int:
    data = data.translate(None, b"\t\n\r ")
    whole = len(data) & ~3
    words = array.array("I", data[:whole])
    if sys.byteorder == "big":
        words.byteswap()
    h = 1 ^ len(data)
    for k in words:
        k = k * 0x5bd1e995 & 0xffffffff
        h = (h * 0x5bd1e995 & 0xffffffff) ^ ((k ^ k >> 24) * 0x5bd1e995 & 0xffffffff)
    if rest := data[whole:]:
        h = (h ^ int.from_bytes(rest, "little")) * 0x5bd1e995 & 0xffffffff
    h = (h ^ h >> 13) * 0x5bd1e995 & 0xffffffff
    return h ^ h >> 15


def one(job):
    base, sha1, path = job
    try:
        fh, size = safefs.open_read(base, path)
        with fh:
            return sha1, murmur2(fh.read()) if size <= LIMIT else 0
    except (safefs.FsError, OSError):
        return sha1, None


def main():
    os.nice(19)
    jobs = [(sys.argv[1], *line.rstrip("\n").split(" ", 1)) for line in sys.stdin]
    with Pool(max(1, min(4, (os.cpu_count() or 2) // 2))) as pool:
        for sha1, number in pool.imap_unordered(one, jobs):
            if number is not None:
                print(sha1, number, flush=True)


if __name__ == "__main__":
    main()

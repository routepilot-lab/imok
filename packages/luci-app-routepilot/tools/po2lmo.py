#!/usr/bin/env python3
"""Minimal po2lmo compatible writer for LuCI's binary translation catalogs.

Usage: po2lmo.py input.po output.lmo
Only plain msgid/msgstr pairs are supported (no plurals or contexts), which is
all update_catalogs.cjs emits.
"""

import json
import re
import struct
import sys


def sfh_hash(data):
    """Paul Hsieh's SuperFastHash as used by LuCI (template_lmo.c)."""
    length = len(data)
    if length <= 0:
        return 0
    mask = 0xFFFFFFFF
    h = length
    rem = length & 3
    i = 0

    def get16(at):
        return data[at] | (data[at + 1] << 8)

    def signed(byte):
        return byte - 256 if byte > 127 else byte

    for _ in range(length >> 2):
        h = (h + get16(i)) & mask
        tmp = ((get16(i + 2) << 11) ^ h) & mask
        h = ((h << 16) ^ tmp) & mask
        i += 4
        h = (h + (h >> 11)) & mask
    if rem == 3:
        h = (h + get16(i)) & mask
        h ^= (h << 16) & mask
        h ^= (signed(data[i + 2]) << 18) & mask
        h = (h + (h >> 11)) & mask
    elif rem == 2:
        h = (h + get16(i)) & mask
        h ^= (h << 11) & mask
        h = (h + (h >> 17)) & mask
    elif rem == 1:
        h = (h + signed(data[i])) & mask
        h ^= (h << 10) & mask
        h = (h + (h >> 1)) & mask
    h ^= (h << 3) & mask
    h = (h + (h >> 5)) & mask
    h ^= (h << 4) & mask
    h = (h + (h >> 17)) & mask
    h ^= (h << 25) & mask
    h = (h + (h >> 6)) & mask
    return h


def entries(text):
    for key, value in re.findall(r'^msgid (".*")\nmsgstr (".*")$', text, re.M):
        key, value = json.loads(key), json.loads(value)
        if key and value:
            yield key.encode(), value.encode()


def compile_catalog(pairs):
    out = bytearray()
    index = []
    for key, value in pairs:
        # Current po2lmo stores the plural count (always 1 here) in the second field.
        index.append((sfh_hash(key), 1, len(out), len(value)))
        out += value
        out += b"\0" * (-len(out) % 4)
    index.sort(key=lambda row: row[0])
    start = len(out)
    for row in index:
        out += struct.pack(">IIII", *row)
    out += struct.pack(">I", start)
    return bytes(out)


def main(argv):
    source, destination = argv[1], argv[2]
    with open(source, encoding="utf-8") as handle:
        data = compile_catalog(entries(handle.read()))
    with open(destination, "wb") as handle:
        handle.write(data)


if __name__ == "__main__":
    main(sys.argv)

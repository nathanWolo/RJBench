"""Summarise the entities in a Source engine .bsp map file.

Usage: python -I harness/bsp_info.py path/to/map.bsp [--dump classname ...]

Prints a count of every entity class, the player spawn points, and the
key values of entities that affect a replay (round timers, game rules).
`--dump` prints every entity of the given classes in full.
"""

import lzma
import re
import struct
import sys
from collections import Counter

HEADER_LUMPS = 64
LUMP_ENTITIES = 0
SHOW_FULL = {"team_round_timer", "tf_gamerules", "tf_logic_arena", "tf_logic_koth",
             "point_servercommand", "game_round_win", "logic_auto"}


def read_lump(data, index):
    offset, length, _version, _fourcc = struct.unpack_from("<iii4s", data, 8 + index * 16)
    lump = data[offset:offset + length]
    if lump[:4] == b"LZMA":
        actual_size, lzma_size = struct.unpack_from("<II", lump, 4)
        props = lump[12:17]
        filters = [lzma._decode_filter_properties(lzma.FILTER_LZMA1, props)]
        # The stream has no end marker, so stop at the stated size.
        lump = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters).decompress(
            lump[17:17 + lzma_size], max_length=actual_size)
    return lump


def parse_entities(text):
    entities = []
    for block in re.findall(r"\{(.*?)\}", text, re.S):
        pairs = re.findall(r'"([^"]*)"\s+"([^"]*)"', block)
        entity = {}
        outputs = []
        for key, value in pairs:
            if key in entity:
                outputs.append((key, value))  # repeated keys are entity outputs
            else:
                entity[key] = value
        entity["_extra"] = outputs
        entities.append(entity)
    return entities


def show(entity):
    for key, value in entity.items():
        if key == "_extra":
            for k, v in value:
                print(f"      {k} = {v}")
        else:
            print(f"      {key} = {value}")


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    path = args[0]
    dump = set(args[2:]) if len(args) > 2 and args[1] == "--dump" else set()

    with open(path, "rb") as f:
        data = f.read()
    ident, version = struct.unpack_from("<4si", data, 0)
    print(f"{path}: {len(data)} bytes, ident={ident!r}, bsp version={version}")
    if ident != b"VBSP":
        sys.exit("not a Source engine BSP file")

    text = read_lump(data, LUMP_ENTITIES).split(b"\0", 1)[0].decode("latin-1")
    entities = parse_entities(text)
    counts = Counter(e.get("classname", "?") for e in entities)
    print(f"{len(entities)} entities, {len(counts)} classes")
    for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {count:5d}  {name}")

    print("player spawn points:")
    for e in entities:
        if e.get("classname") in ("info_player_teamspawn", "info_player_start"):
            print(f"  {e['classname']} origin=({e.get('origin')}) angles=({e.get('angles')}) "
                  f"team={e.get('TeamNum')} disabled={e.get('StartDisabled')} "
                  f"name={e.get('targetname')}")

    for e in entities:
        name = e.get("classname")
        if name in SHOW_FULL or name in dump:
            print(f"  {name}:")
            show(e)


if __name__ == "__main__":
    main()

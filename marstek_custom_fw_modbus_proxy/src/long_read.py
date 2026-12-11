"""Send long reads to the device in two parts.

Control firmware before 9013 copies a reply with an 8 bit index: a read of 123
registers or more never gets an answer, and the device stops answering for good.
The firmware version is not known without the cache, so every such read is
split.
"""

import struct

from marstek_map import MIRROR

# Longest read the device is ever asked for, and the longest one Modbus allows.
SAFE_WORDS = 122
MAX_REPLY_WORDS = 125


def _inner_words():
    """Addresses of the second and later words of the known long values."""
    inner = set()
    for start, entries in MIRROR.values():
        address = start
        for source, words in entries:
            for word in range(1, words):
                inner.add(source + word)
                inner.add(address + word)
            address += words
    return frozenset(inner)


INNER_WORDS = _inner_words()


def is_long_read(request):
    """A register read the device cannot answer in one reply."""
    if len(request) < 12 or request[7] not in (0x03, 0x04):
        return False
    count = int.from_bytes(request[10:12], "big")
    return SAFE_WORDS < count <= MAX_REPLY_WORDS


async def read_in_parts(request, send):
    """Answer `request` with two reads of the device through `send`.

    Returns the joined reply, the device's exception reply, or None when the
    device did not answer properly.
    """
    unit, function, address, count = struct.unpack(">BBHH", request[6:12])
    cut = address + SAFE_WORDS
    # Never between the words of one value.
    while cut in INNER_WORDS:
        cut -= 1
    data = b""
    for first, words in ((address, cut - address), (cut, address + count - cut)):
        part = request[0:2] + struct.pack(">HHBBHH", 0, 6, unit, function, first, words)
        reply = await send(bytes(part))
        if reply is None or len(reply) < 9:
            return None
        if reply[7] == function | 0x80:
            return reply
        if reply[7] != function or reply[8] != 2 * words or len(reply) != 9 + 2 * words:
            return None
        data += reply[9:]
    header = request[0:2] + struct.pack(
        ">HHBBB", 0, 3 + 2 * count, unit, function, 2 * count
    )
    return bytes(header) + data

"""Poll the mirror block of the custom Venus D firmware and answer from memory.

The proxy only ever reads, on its own, the mirror block, the custom registers
and the firmware version (30200). Clients keep asking for whatever they like:
a read is answered from the cache when every requested word is in it, and is
passed on to the device unchanged otherwise.
"""

import asyncio
import collections
import itertools
import struct
import time

from long_read import INNER_WORDS
from marstek_map import CUSTOM, MIRROR, NEWER, OPTIONAL
from priority_lock import POLL

GROUPS = ("fast", "low", "ultra")
VERSION_REGISTER = 30200
# Longest read ever sent to the device. Control firmware before 9013 copies the
# reply with an 8 bit index: from 123 registers on it stops answering for good.
MAX_WORDS = 122
# Longest read the protocol allows; answering that from memory is harmless.
MAX_REPLY_WORDS = 125
READ_HOLDING = 0x03
READ_INPUT = 0x04
# Exception codes that mean "this build does not serve that", as opposed to busy.
REFUSALS = (1, 2, 3)
MAX_BACKOFF = 30.0
# Pause between two polls, so that polling never occupies the device completely.
MIN_PAUSE = 0.02
STATS_ADDRESSES = 20

# Registers outside the mirror that hold the same value, from the same memory,
# as a mirrored one: requested address -> mirrored source register.
ALIASES = {30100: 34000, 30204: 34010, 37007: 34005, 37008: 34006}
# Pack 1 voltage and cell voltages sit in the slow mirror block, but their
# aliases are read every few seconds. They are polled again at the fast rate.
FAST_AGAIN = (34000, 34005, 34006)

DEFAULTS = {
    "enabled": False,
    "unit_id": 1,
    "fast": 1.0,
    "low": 60.0,
    "ultra": 300.0,
    "write_hold": 1.0,
    "stats_interval": 300.0,
    "clock": "low",
}

# The device clock: seconds since 1970 as local time, high word first.
CLOCK = 48000
CLOCK_MODES = ("low", "fast", "off")
# The firmware reads the two words one after the other, so a reading this close
# to the roll over of the low word may be off by 65536 seconds.
CLOCK_ROLLOVER = 5

# Remote control of power and mode. A write there changes only what is polled at
# the fast rate, besides the written registers themselves.
REMOTE_CONTROL = range(42000, 42022)


def is_mirror_version(version):
    """Releases from 902 (three digits) and betas from 9012 (four digits)."""
    return 902 <= version <= 999 or 9012 <= version <= 9998


class Chunk:
    """One poll request and the words it returned last."""

    def __init__(self, group, start, count, mirror):
        self.group = group
        self.start = start
        self.full_count = count
        self.mirror = mirror
        self.clock = start <= CLOCK < start + count
        # Writes in flight that change these words, the number of times they
        # were dropped, and the pause after the last such write.
        self.writes = 0
        self.epoch = 0
        self.hold_until = 0.0
        self.reset()

    def reset(self):
        self.count = self.full_count
        self.words = None
        self.time = 0.0
        self.due = 0.0
        self.refused = False


def build_layout(clock="low"):
    """Return the poll requests and the address -> (chunk, offset) index."""
    chunks = []
    index = {}
    for group in GROUPS:
        start, entries = MIRROR[group]
        # Split into requests of at most MAX_WORDS without cutting a value.
        parts = [[]]
        for source, words in entries:
            if sum(w for _, w in parts[-1]) + words > MAX_WORDS:
                parts.append([])
            parts[-1].append((source, words))
        address = start
        for part in parts:
            chunk = Chunk(group, address, sum(w for _, w in part), mirror=True)
            chunks.append(chunk)
            offset = 0
            for source, words in part:
                for word in range(words):
                    index[source + word] = (chunk, offset)
                    index[address + offset] = (chunk, offset)
                    offset += 1
            address += offset
        for custom_group, first, count in CUSTOM:
            if custom_group == group:
                if clock != "off" and first == CLOCK + 2:
                    # Read the clock along with its neighbours.
                    first, count = CLOCK, count + 2
                chunk = Chunk(group, first, count, mirror=False)
                chunks.append(chunk)
                for offset in range(count):
                    index[first + offset] = (chunk, offset)
    # One more fast request over the mirror words of FAST_AGAIN.
    spots = [index[source][0].start + index[source][1] for source in FAST_AGAIN]
    first = min(spots)
    again = Chunk("fast", first, max(spots) - first + 1, mirror=True)
    chunks.append(again)
    words = {address: key for key, (chunk, offset) in index.items()
             for address in [chunk.start + offset] if key != address}
    for offset in range(again.count):
        index[first + offset] = (again, offset)
        index[words[first + offset]] = (again, offset)
    for alias, source in ALIASES.items():
        index[alias] = index[source]
    return chunks, index


class Cache:
    def __init__(self, bridge, config):
        unknown = set(config) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"unknown cache option(s): {', '.join(sorted(unknown))}")
        options = {**DEFAULTS, **config}
        self.bridge = bridge
        self.log = bridge.log.getChild("cache")
        self.unit_id = int(options["unit_id"])
        self.intervals = {group: float(options[group]) for group in GROUPS}
        if min(self.intervals.values()) < 0.1:
            raise ValueError("poll intervals must be at least 0.1 s")
        self.write_hold = float(options["write_hold"])
        self.stats_interval = float(options["stats_interval"])
        # YAML reads a bare `off` as False.
        clock = "off" if options["clock"] is False else str(options["clock"])
        if clock not in CLOCK_MODES:
            raise ValueError(f"clock must be one of {', '.join(CLOCK_MODES)}")
        self.chunks, self.index = build_layout(clock)
        self.pending_writes = 0
        self.last_reply = 0.0
        self.checked_generation = None
        self.enabled = False
        self.asked = False
        self._tid = itertools.count(1)
        self._tasks = []
        self._wake = None
        self._stopping = False
        self._reset_stats()

    # -- life cycle ---------------------------------------------------------

    def start(self):
        if self._tasks:
            return
        self._wake = asyncio.Event()
        self._stopping = False
        self._tasks = [asyncio.ensure_future(self._poll_forever())]
        if self.stats_interval > 0:
            self._tasks.append(asyncio.ensure_future(self._log_forever()))

    async def stop(self):
        # Before Python 3.12 wait_for() can swallow a cancellation, so the poll
        # loop is told to end as well.
        self._stopping = True
        if self._wake is not None:
            self._wake.set()
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def drop(self, chunks=None):
        """Forget what was read, everything unless `chunks` are named."""
        for chunk in self.chunks if chunks is None else chunks:
            chunk.epoch += 1
            chunk.words = None
            chunk.due = 0.0

    # -- client side --------------------------------------------------------

    def lookup(self, request):
        """The reply to `request` from the cache, or None."""
        if len(request) != 12 or request[2:6] != b"\x00\x00\x00\x06":
            return None
        unit, function, address, count = struct.unpack(">BBHH", request[6:12])
        if function != READ_HOLDING or unit != self.unit_id:
            return None
        if not 1 <= count <= MAX_REPLY_WORDS or not self._usable():
            return None
        now = time.monotonic()
        # A device that stopped answering must not be spoken for.
        if now - self.last_reply > 3 * self.intervals["fast"]:
            return None
        words = []
        for register in range(address, address + count):
            chunk, offset = self.index.get(register, (None, 0))
            if chunk is None or chunk.words is None or offset >= len(chunk.words):
                return None
            if now - chunk.time > 3 * self.intervals[chunk.group]:
                return None
            word = chunk.words[offset]
            if register in (CLOCK, CLOCK + 1):
                word = self._clock_word(chunk, register, now)
                if word is None:
                    return None
            words.append(word)
        header = request[0:2] + struct.pack(
            ">HHBBB", 0, 3 + 2 * count, unit, function, 2 * count
        )
        return bytes(header) + struct.pack(f">{count}H", *words)

    def _clock_word(self, chunk, register, now):
        """One word of the clock as it reads now, or None if it cannot be told."""
        first = CLOCK - chunk.start
        high, low = chunk.words[first], chunk.words[first + 1]
        if not CLOCK_ROLLOVER < low < 0x10000 - CLOCK_ROLLOVER:
            return None
        value = ((high << 16 | low) + int(now - chunk.time)) & 0xFFFFFFFF
        return value >> 16 if register == CLOCK else value & 0xFFFF

    def learn(self, request, reply):
        """Take over what a passed on read returned.

        It is newer than the cache. Without this the next answer from memory
        could hand a client an older value than it has already seen.
        """
        if not reply or len(request) < 12 or not self._usable():
            return
        unit, function, address, count = struct.unpack(">BBHH", request[6:12])
        if function != READ_HOLDING or unit != self.unit_id:
            return
        if len(reply) != 9 + 2 * count or reply[7] != READ_HOLDING:
            return
        values = struct.unpack(f">{count}H", reply[9:])
        # Only whole values: never one word of a long one.
        first, end = address, address + count
        while first < end and first in INNER_WORDS:
            first += 1
        while end > first and end in INNER_WORDS:
            end -= 1
        for register in range(first, end):
            if register in (CLOCK, CLOCK + 1):
                # Served with its age added, which a newer word would break.
                continue
            chunk, offset = self.index.get(register, (None, 0))
            if (chunk is None or chunk.words is None or chunk.writes
                    or offset >= len(chunk.words)):
                continue
            words = list(chunk.words)
            words[offset] = values[register - address]
            chunk.words = tuple(words)

    def client_arrived(self):
        """Polling starts with the first request of a client."""
        if not self.asked:
            self.asked = True
            if self._wake is not None:
                self._wake.set()

    def client_request(self, request):
        """Count a request and return the cached reply, if there is one."""
        self.client_requests += 1
        reply = self.lookup(request)
        if reply is not None:
            self.hits += 1
        elif len(request) >= 12 and request[7] in (READ_HOLDING, READ_INPUT):
            self.passed[struct.unpack(">BHH", request[7:12])] += 1
        return reply

    @staticmethod
    def is_write(request):
        """Anything that is not a plain read may change registers."""
        return len(request) < 8 or request[7] not in (READ_HOLDING, READ_INPUT)

    def _changed_by(self, request):
        """The chunks a write may change."""
        everything = self.chunks
        if len(request) < 12 or request[6] != self.unit_id:
            return everything
        function, address, argument = struct.unpack(">BHH", request[7:12])
        if function not in (0x06, 0x10):
            return everything
        count = 1 if function == 0x06 else argument
        written = range(address, address + count)
        if not written or any(r not in REMOTE_CONTROL for r in written):
            return everything
        holding = {self.index[r][0] for r in written if r in self.index}
        # The custom settings from 48000 on are polled fast as well, but remote
        # control does not set them, so what was read of them stays.
        return [
            c for c in everything
            if (c.group == "fast" and c.start < CLOCK) or c in holding
        ]

    def write_started(self, request):
        """Drop what the write may change; returns it for write_finished()."""
        self.writes += 1
        self.pending_writes += 1
        changed = self._changed_by(request)
        for chunk in changed:
            chunk.writes += 1
        self.drop(changed)
        return changed

    def write_finished(self, changed):
        self.pending_writes -= 1
        for chunk in changed:
            chunk.writes -= 1
            chunk.hold_until = time.monotonic() + self.write_hold
        self.drop(changed)
        if self._wake is not None:
            self._wake.set()

    def device_replied(self):
        self.device_requests += 1
        self.last_reply = time.monotonic()

    def _usable(self):
        return (
            self.enabled
            and self.bridge.opened
            and self.checked_generation == self.bridge.generation
        )

    # -- polling ------------------------------------------------------------

    async def _read(self, address, count):
        """Read registers for the cache.

        Returns (words, None), (None, exception code) or (None, None) when the
        device did not answer properly.
        """
        tid = next(self._tid) & 0xFFFF
        request = struct.pack(
            ">HHHBBHH", tid, 0, 6, self.unit_id, READ_HOLDING, address, count
        )
        reply = await self.bridge.write_read(request, priority=POLL, attempts=1)
        if reply is None:
            return None, None
        if len(reply) >= 9 and reply[0:2] == request[0:2] and reply[6] == self.unit_id:
            if reply[7] == READ_HOLDING | 0x80:
                return None, reply[8]
            if (
                reply[7] == READ_HOLDING
                and reply[8] == 2 * count
                and len(reply) == 9 + 2 * count
            ):
                return struct.unpack(f">{count}H", reply[9:]), None
        self.log.error("unexpected reply to a poll of %d+%d: %r", address, count, reply)
        await self.bridge.close()
        return None, None

    async def _check_version(self):
        """Decide whether this connection may be served from the cache."""
        words, exception = await self._read(VERSION_REGISTER, 1)
        if words is None and exception not in REFUSALS:
            # Silent or busy: decide later.
            return False
        for chunk in self.chunks:
            chunk.reset()
        self.checked_generation = self.bridge.generation
        self.enabled = words is not None and is_mirror_version(words[0])
        if self.enabled:
            self.log.info("firmware %d serves the mirror block, caching", words[0])
        else:
            self.log.info(
                "register %d reads %s: no mirror block, passing through",
                VERSION_REGISTER,
                words[0] if words else f"exception {exception}",
            )
        return True

    async def _poll(self, chunk):
        """Read one chunk. Returns False when the device did not answer."""
        epoch = chunk.epoch
        started = time.monotonic()
        words, exception = await self._read(chunk.start, chunk.count)
        chunk.due = max(
            started + self.intervals[chunk.group], time.monotonic() + MIN_PAUSE
        )
        if exception is not None:
            last = chunk.start + chunk.count - 1
            if exception in REFUSALS and last in OPTIONAL:
                self.log.info(
                    "register %d not served (exception %d), reading %d+%d",
                    last, exception, chunk.start, chunk.count - 1,
                )
                chunk.count -= 1
                chunk.words = None
                chunk.due = 0.0
                return True
            if chunk.clock:
                # The clock can fail on its own for a moment; ask again later.
                self.log.warning(
                    "poll %d+%d: exception %d", chunk.start, chunk.count, exception
                )
                chunk.words = None
                return True
            if exception not in REFUSALS:
                self.log.warning(
                    "poll %d+%d: exception %d", chunk.start, chunk.count, exception
                )
                self.drop()
                return False
            # Older firmware refusing a newer block is nothing to warn about.
            report = self.log.info if chunk.start in NEWER else self.log.warning
            report(
                "poll %d+%d refused with exception %d, not asking again until "
                "reconnected",
                chunk.start,
                chunk.count,
                exception,
            )
            if chunk.mirror:
                self.enabled = False
                self.drop()
            else:
                chunk.refused = True
                chunk.words = None
            return True
        if words is None:
            return False
        # A write that arrived meanwhile makes this reading worthless.
        if epoch == chunk.epoch and not chunk.writes:
            chunk.words = words
            chunk.time = started
        else:
            chunk.due = 0.0
        return True

    async def _sleep(self, seconds):
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def _poll_forever(self):
        backoff = 0.0
        while not self._stopping:
            try:
                answered = await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("polling failed")
                answered = False
            if answered:
                backoff = 0.0
            else:
                self.drop()
                backoff = min(MAX_BACKOFF, max(1.0, 2 * backoff))
                await asyncio.sleep(backoff)

    async def _poll_once(self):
        """One step of the poll loop. Returns False when the device is silent."""
        bridge = self.bridge
        if not self.asked:
            await self._sleep(1.0)
            return True
        if not bridge.opened or self.checked_generation != bridge.generation:
            return await self._check_version()
        if not self.enabled:
            await self._sleep(1.0)
            return True
        if self.pending_writes:
            await self._sleep(0.1)
            return True
        now = time.monotonic()
        wanted = [chunk for chunk in self.chunks if not chunk.refused]
        # Blocks read before the last write are all due; fast comes first.
        def ready(chunk):
            return max(chunk.due, chunk.hold_until)

        chunk = min(wanted, key=lambda c: (ready(c), GROUPS.index(c.group)))
        wait = ready(chunk) - now
        if wait > 0:
            await self._sleep(wait)
            return True
        return await self._poll(chunk)

    # -- statistics ---------------------------------------------------------

    def _reset_stats(self):
        self.client_requests = 0
        self.device_requests = 0
        self.hits = 0
        self.writes = 0
        self.passed = collections.Counter()

    def log_stats(self):
        top = ", ".join(
            f"FC{function:02d} {address}+{count} x{number}"
            for (function, address, count), number in self.passed.most_common(
                STATS_ADDRESSES
            )
        )
        self.log.info(
            "client requests %d, device requests %d, cache hits %d, writes %d, "
            "reads passed through %d%s",
            self.client_requests,
            self.device_requests,
            self.hits,
            self.writes,
            sum(self.passed.values()),
            f" ({top})" if top else "",
        )
        self._reset_stats()

    async def _log_forever(self):
        while True:
            await asyncio.sleep(self.stats_interval)
            self.log_stats()

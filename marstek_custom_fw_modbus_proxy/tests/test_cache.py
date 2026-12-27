"""The cache in front of a fake Venus D with the custom firmware."""

import asyncio
import struct
import time

import pytest
import pytest_asyncio

from marstek_cache import ALIASES, Cache, build_layout
from long_read import INNER_WORDS
from marstek_map import CUSTOM, MIRROR
from modbus_proxy import ModBus
from priority_lock import PriorityLock

# Ranges the proxy must never read on its own.
FORBIDDEN = [
    (30030, 30035),
    (30214, 30214),
    (37021, 37022),
    (38000, 39014),
    (41500, 41631),
    (45000, 45031),
    (45603, 45605),
    (46000, 46000),
]


class Device:
    """Mirror words follow their source registers, like the firmware does."""

    def __init__(self, version=9012):
        self.version = version
        # A clock well away from the roll over of its low word.
        self.values = {48000: 0x6A00, 48001: 1000}
        self.links = {}
        for start, entries in MIRROR.values():
            address = start
            for source, words in entries:
                for word in range(words):
                    self.links[address] = source + word
                    address += 1
        self.requests = []
        self.mirror = True
        self.silent = False
        # Like firmware before 9013: a long read hangs the device for good.
        self.hung = False
        self.clock_fails = False
        # Registers this firmware does not have.
        self.missing = set()
        # Registers it refuses to have written: address -> exception code.
        self.rejects = {}
        # Like the firmware, what else a write changes: address -> {register: value}.
        self.side_effects = {}
        # Every request that was not a read: (function, address, argument).
        self.writes = []
        # Registers whose write it takes without ever answering.
        self.unanswered = set()
        self.delay = 0.0
        self.writers = []

    def read(self, address):
        if address == 30200:
            return self.version
        address = self.links.get(address, address)
        return self.values.get(address, address % 1000)

    async def handle(self, reader, writer):
        self.writers.append(writer)
        try:
            while True:
                head = await reader.readexactly(6)
                data = await reader.readexactly(int.from_bytes(head[4:], "big"))
                unit, function, address, argument = struct.unpack(">BBHH", data[:6])
                if function == 3 and self.version < 9013 and argument > 122:
                    self.requests.append((address, argument))
                    self.hung = True
                if self.silent or self.hung:
                    continue
                if function == 3:
                    self.requests.append((address, argument))
                    await asyncio.sleep(self.delay)
                    if self.clock_fails and address == 48000:
                        body = struct.pack(">BBB", unit, 0x83, 2)
                    elif self.missing.intersection(range(address, address + argument)):
                        body = struct.pack(">BBB", unit, 0x83, 2)
                    elif not self.mirror and 20100 <= address < 20700:
                        body = struct.pack(">BBB", unit, 0x83, 2)
                    else:
                        words = [self.read(address + i) for i in range(argument)]
                        body = struct.pack(
                            f">BBB{argument}H", unit, 3, 2 * argument, *words
                        )
                else:
                    self.writes.append((function, address, argument))
                    if address in self.unanswered:
                        break
                    if address in self.rejects:
                        body = struct.pack(
                            ">BBB", unit, function | 0x80, self.rejects[address]
                        )
                    else:
                        self.values[address] = argument
                        self.values.update(self.side_effects.get(address, {}))
                        body = data[:6]
                writer.write(head[:4] + struct.pack(">H", len(body)) + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def frame(function, address, argument, unit=1, tid=7):
    return struct.pack(">HHHBBHH", tid, 0, 6, unit, function, address, argument)


async def ask(bridge, request):
    reader, writer = await asyncio.open_connection(*bridge.address)
    try:
        writer.write(request)
        head = await asyncio.wait_for(reader.readexactly(6), 3)
        size = int.from_bytes(head[4:], "big")
        return head + await asyncio.wait_for(reader.readexactly(size), 3)
    finally:
        writer.close()


async def words(bridge, address, count, **kwargs):
    reply = await ask(bridge, frame(3, address, count, **kwargs))
    assert reply[7] == 3, reply
    assert reply[:2] == b"\x00\x07"
    return list(struct.unpack(f">{count}H", reply[9:]))


async def until(condition, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not condition():
        assert loop.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


def full(bridge):
    return all(chunk.words is not None for chunk in bridge.cache.chunks)


@pytest_asyncio.fixture
async def make():
    stack = []

    async def _make(device=None, wait=True, timeout=1, asked=True, **cache):
        device = device or Device()
        server = await asyncio.start_server(device.handle, "127.0.0.1")
        port = server.sockets[0].getsockname()[1]
        options = {"enabled": True, "fast": 0.1, "write_hold": 0.2, **cache}
        bridge = ModBus(
            {
                "modbus": {
                    "url": f"127.0.0.1:{port}",
                    "timeout": timeout,
                    # The test intervals are far below what the pause allows.
                    "request_gap": 0,
                },
                "listen": {"bind": "127.0.0.1:0"},
                "cache": options,
            }
        )
        await bridge.start()
        stack.append((bridge, server, device))
        if asked:
            bridge.cache.client_arrived()
        if wait:
            await until(lambda: full(bridge))
        return bridge, device

    yield _make
    for bridge, server, device in stack:
        await bridge.stop()
        server.close()
        for writer in device.writers:
            writer.close()


def test_layout_is_complete_and_safe():
    chunks, index = build_layout()
    for chunk in chunks:
        assert 1 <= chunk.count <= 125
        for first, last in FORBIDDEN:
            assert chunk.start + chunk.count <= first or chunk.start > last
    for start, entries in MIRROR.values():
        address = start
        for source, count in entries:
            # A value is never cut in two.
            assert len({id(index[source + i][0]) for i in range(count)}) == 1
            for i in range(count):
                assert index[source + i] == index[address]
                for first, last in FORBIDDEN:
                    # Mirrored sources are read by the firmware, not by Modbus.
                    assert not (38000 <= source + i <= 39014)
                address += 1
    assert (48000 in index, 48011 in index, 48014 in index) == (True, False, False)
    assert sum(count for _, _, count in CUSTOM) == 82


@pytest.mark.asyncio
async def test_original_mirror_and_custom_addresses_hit(make):
    bridge, device = await make(low=60, ultra=60)
    device.requests.clear()
    assert await words(bridge, 30001, 1) == [device.read(30001)]
    assert await words(bridge, 20100, 68) == [device.read(a) for a in range(20100, 20168)]
    assert await words(bridge, 20000, 45) == [device.read(a) for a in range(20000, 20045)]
    assert await words(bridge, 48002, 9) == [device.read(a) for a in range(48002, 48011)]
    assert await words(bridge, 31000, 10) == [device.read(a) for a in range(31000, 31010)]
    assert all(address in (20100, 20000, 20230) for address, _ in device.requests)
    assert bridge.cache.hits == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address, count", [(37006, 2), (30000, 2), (20160, 20), (30100, 2)]
)
async def test_anything_incomplete_is_passed_through(make, address, count):
    bridge, device = await make()
    assert await words(bridge, address, count) == [
        device.read(a) for a in range(address, address + count)
    ]
    assert (address, count) in device.requests
    assert bridge.cache.passed[(3, address, count)] == 1


@pytest.mark.asyncio
async def test_other_unit_id_is_passed_through(make):
    bridge, device = await make()
    await words(bridge, 30001, 1, unit=2)
    assert (30001, 1) in device.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [901, 9011, 150])
async def test_old_firmware_behaves_as_before(make, version):
    bridge, device = await make(Device(version), wait=False)
    await until(lambda: bridge.cache.checked_generation == 1)
    await words(bridge, 30001, 1)
    await words(bridge, 30001, 1)
    await asyncio.sleep(0.3)
    assert device.requests == [(30200, 1), (30001, 1), (30001, 1)]


@pytest.mark.asyncio
async def test_refused_mirror_passes_through(make):
    device = Device()
    device.mirror = False
    bridge, _ = await make(device, wait=False)
    await until(lambda: bridge.cache.checked_generation and not bridge.cache.enabled)
    device.requests.clear()
    await words(bridge, 30001, 1)
    await asyncio.sleep(0.3)
    assert device.requests == [(30001, 1)]


@pytest.mark.asyncio
async def test_reconnect_checks_the_version_again(make):
    bridge, device = await make()
    device.version = 901
    device.writers[-1].close()
    await until(lambda: bridge.cache.checked_generation == 2)
    assert not bridge.cache.enabled
    assert not full(bridge)


@pytest.mark.asyncio
async def test_silent_device_closes_the_client_like_before(make):
    bridge, device = await make(timeout=0.3)
    device.silent = True
    await asyncio.sleep(0.5)
    with pytest.raises(asyncio.IncompleteReadError):
        await words(bridge, 30001, 1)


@pytest.mark.asyncio
async def test_no_stale_value_while_the_device_is_silent(make):
    bridge, device = await make(timeout=5, low=60)
    device.silent = True
    await asyncio.sleep(0.45)
    # Even the slow blocks are no longer served.
    assert bridge.cache.lookup(frame(3, 31000, 10)) is None


@pytest.mark.asyncio
async def test_write_goes_through_and_is_read_back(make):
    bridge, device = await make(low=60, ultra=60)
    assert await words(bridge, 43000, 1) == [0]
    reply = await ask(bridge, frame(6, 43000, 1))
    assert reply == frame(6, 43000, 1)
    # Held back: asked at the device.
    device.requests.clear()
    assert await words(bridge, 43000, 1) == [1]
    assert (43000, 1) in device.requests
    await until(lambda: full(bridge))
    device.requests.clear()
    assert await words(bridge, 43000, 1) == [1]
    assert (43000, 1) not in device.requests


@pytest.mark.asyncio
async def test_poll_running_during_a_write_is_discarded(make):
    device = Device()
    device.delay = 0.05
    bridge, _ = await make(device)
    for value in range(1, 8):
        await asyncio.sleep(0.03)
        await ask(bridge, frame(6, 43000, value))
        for _ in range(5):
            assert await words(bridge, 43000, 1) == [value]
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_disabled_by_default():
    bridge = ModBus({"modbus": {"url": "127.0.0.1:1"}, "listen": {"bind": ":0"}})
    assert bridge.cache is None


@pytest.mark.asyncio
async def test_statistics(make, caplog):
    bridge, _ = await make()
    await words(bridge, 30001, 1)
    await words(bridge, 37006, 2)
    with caplog.at_level("INFO"):
        bridge.cache.log_stats()
    assert "client requests 2" in caplog.text
    assert "cache hits 1" in caplog.text
    assert "FC03 37006+2 x1" in caplog.text


@pytest.mark.asyncio
async def test_lock_serves_clients_before_polls():
    lock = PriorityLock()
    order = []

    async def job(name, priority):
        async with lock(priority):
            order.append(name)

    async with lock():
        tasks = [
            asyncio.create_task(job("poll", 1)),
            asyncio.create_task(job("gone", 0)),
            asyncio.create_task(job("client", 0)),
        ]
        await asyncio.sleep(0)
        tasks[1].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert order == ["client", "poll"]
    assert not lock.locked()


@pytest.mark.asyncio
async def test_lock_does_not_starve_polls(monkeypatch):
    monkeypatch.setattr("priority_lock.YIELD_SECONDS", 0.05)
    lock = PriorityLock()
    order = []

    async def job(name, priority):
        async with lock(priority):
            order.append(name)

    async with lock():
        poll = asyncio.create_task(job("poll", 1))
        await asyncio.sleep(0.1)
        client = asyncio.create_task(job("client", 0))
        await asyncio.sleep(0)
    await asyncio.gather(poll, client)
    assert order == ["poll", "client"]


@pytest.mark.asyncio
async def test_aliases_are_answered_from_their_mirrored_twin(make):
    bridge, device = await make(low=60, ultra=60)
    # The device gives these the same value; the fake one has to be told.
    for alias, source in ALIASES.items():
        device.values[alias] = device.values[source] = source % 977
    await until(lambda: bridge.cache.lookup(frame(3, 37007, 2)) is not None)
    device.values[34005] = 3456
    device.requests.clear()
    # Cell voltages are refreshed at the fast rate although they are LOW values.
    await asyncio.sleep(0.35)
    assert await words(bridge, 37007, 1) == [3456]
    assert await words(bridge, 34005, 1) == [3456]
    bridge.cache.drop()
    await until(lambda: full(bridge))
    device.requests.clear()
    for alias, source in ALIASES.items():
        assert await words(bridge, alias, 1) == [device.read(source)]
    assert not {(alias, 1) for alias in ALIASES} & set(device.requests)


@pytest.mark.asyncio
async def test_no_connection_before_the_first_client(make):
    bridge, device = await make(wait=False, asked=False)
    await asyncio.sleep(0.3)
    assert not device.writers and not bridge.opened
    await words(bridge, 30200, 1)
    await until(lambda: full(bridge))


@pytest.mark.asyncio
async def test_reconnect_waits_for_the_device(make):
    bridge, _ = await make()
    await bridge.cache.stop()
    await bridge.close()
    started = time.monotonic()
    await bridge.connect()
    # 0.3 s after the close, then 0.2 s after the connect.
    assert time.monotonic() - started >= 0.49


@pytest.mark.asyncio
async def test_failed_connect_is_not_repeated_at_once(monkeypatch):
    attempts = []

    async def refuse(*args):
        attempts.append(time.monotonic())
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", refuse)
    bridge = ModBus({"modbus": {"url": "127.0.0.1:1"}, "listen": {"bind": ":0"}})
    for _ in range(5):
        assert await bridge.write_read(frame(3, 30200, 1)) is None
    assert len(attempts) == 1
    bridge.blocked_until = 0
    assert await bridge.write_read(frame(3, 30200, 1)) is None
    # The pause doubles.
    assert len(attempts) == 2
    assert 1.5 < bridge.blocked_until - time.monotonic() <= 2


@pytest.mark.asyncio
async def test_requests_to_the_device_are_spaced(make):
    bridge, device = await make(wait=False, asked=False)
    bridge.request_gap = 0.1
    await words(bridge, 30200, 1)
    started = time.monotonic()
    await asyncio.gather(*(bridge.write_read(frame(3, 41200, 1)) for _ in range(3)))
    assert time.monotonic() - started >= 0.29


@pytest.mark.parametrize("version", [902, 9012])
@pytest.mark.asyncio
async def test_polls_never_exceed_what_the_firmware_can_send(make, version):
    bridge, device = await make(Device(version), low=0.2, ultra=0.2)
    await asyncio.sleep(0.5)
    assert not device.hung
    assert max(count for _, count in device.requests) <= 122
    assert max(chunk.count for chunk in bridge.cache.chunks) <= 122
    assert sum(c.group == "low" and c.mirror for c in bridge.cache.chunks) == 2


@pytest.mark.asyncio
async def test_a_long_read_is_still_answered_from_memory(make):
    bridge, device = await make(low=60)
    assert len(await words(bridge, 20200, 125)) == 125
    assert not device.hung


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("count", [123, 125])
@pytest.mark.asyncio
async def test_long_client_read_is_split(make, enabled, count):
    bridge, device = await make(wait=False, asked=False, enabled=enabled)
    # Registers outside the mirror, so the request has to reach the device.
    values = await words(bridge, 31000, count)
    assert values == [device.read(31000 + i) for i in range(count)]
    assert not device.hung
    parts = [(a, n) for a, n in device.requests if 31000 <= a < 31200]
    assert parts == [(31000, 122), (31122, count - 122)]


@pytest.mark.asyncio
async def test_split_does_not_cut_a_value(make):
    bridge, device = await make(wait=False, asked=False, enabled=False)
    inner = min(a for a in INNER_WORDS if a > 30122)
    assert len(await words(bridge, inner - 122, 125)) == 125
    assert device.requests == [(inner - 122, 121), (inner - 1, 4)]


@pytest.mark.asyncio
async def test_exception_of_one_part_reaches_the_client(make):
    bridge, device = await make(wait=False, asked=False, enabled=False)
    device.mirror = False
    reply = await ask(bridge, frame(3, 20200, 125))
    assert reply[7:] == b"\x83\x02"
    assert not device.hung


@pytest.mark.parametrize("name, label", [("Garage", "Garage"), (None, "127.0.0.1")])
@pytest.mark.asyncio
async def test_every_line_names_the_device(caplog, name, label):
    device = Device()
    server = await asyncio.start_server(device.handle, "127.0.0.1")
    config = {
        "modbus": {"url": "127.0.0.1:%d" % server.sockets[0].getsockname()[1]},
        "listen": {"bind": "127.0.0.1:0"},
        "cache": {"enabled": True},
    }
    if name:
        config["name"] = name
    caplog.set_level("DEBUG", logger="modbus-proxy")
    bridge = ModBus(config)
    await bridge.start()
    try:
        await words(bridge, 30200, 1)
        await until(lambda: full(bridge))
        bridge.cache.log_stats()
    finally:
        await bridge.stop()
        server.close()
        for writer in device.writers:
            writer.close()
    names = {r.name for r in caplog.records if r.name.startswith("modbus-proxy")}
    prefix = f"modbus-proxy.{label}"
    assert all(n == prefix or n.startswith(prefix + ".") for n in names), names
    assert any(".client(" in n for n in names) and prefix + ".cache" in names


def clock_of(values):
    return values[0] << 16 | values[1]


def clock_chunk(bridge):
    return next(chunk for chunk in bridge.cache.chunks if chunk.clock)


@pytest.mark.asyncio
async def test_clock_block_is_answered_from_memory(make):
    bridge, device = await make(low=60)
    device.requests.clear()
    assert clock_of(await words(bridge, 48000, 10)) >> 16 == 0x6A00
    assert not [r for r in device.requests if r[0] == 48000]
    assert (clock_chunk(bridge).start, clock_chunk(bridge).count) == (48000, 11)


@pytest.mark.asyncio
async def test_clock_carries_into_the_high_word(make):
    bridge, device = await make(fast=60, low=60, wait=False)
    device.values[48001] = 0xFFF0
    await until(lambda: full(bridge))
    clock_chunk(bridge).time -= 100
    assert await words(bridge, 48000, 2) == [0x6A01, 0xFFF0 + 100 - 0x10000]
    # One word alone belongs to the same moment.
    assert await words(bridge, 48001, 1) == [0xFFF0 + 100 - 0x10000]


@pytest.mark.parametrize("low", [0, 5, 0xFFFB, 0xFFFF])
@pytest.mark.asyncio
async def test_clock_near_the_roll_over_is_passed_through(make, low):
    bridge, device = await make(low=60, wait=False)
    device.values[48001] = low
    await until(lambda: full(bridge))
    assert bridge.cache.lookup(frame(3, 48000, 2)) is None
    assert bridge.cache.lookup(frame(3, 48002, 5)) is not None
    assert await words(bridge, 48000, 2) == [0x6A00, low]


@pytest.mark.asyncio
async def test_clock_set_through_the_proxy_is_never_old(make):
    bridge, device = await make(low=60)
    await ask(bridge, frame(6, 48001, 5000))
    assert (await words(bridge, 48000, 2))[1] == 5000
    await until(lambda: bridge.cache.lookup(frame(3, 48000, 2)) is not None)
    assert (await words(bridge, 48000, 2))[1] in (5000, 5001)


@pytest.mark.parametrize("mode, chunk", [("low", (48000, 11)), ("fast", (48000, 11)), ("off", None), (False, None)])
def test_clock_modes(mode, chunk):
    cache = Cache(ModBus({"modbus": {"url": "127.0.0.1:1"}, "listen": {"bind": ":0"}}), {"clock": mode})
    assert [(c.start, c.count) for c in cache.chunks if c.clock] == ([chunk] if chunk else [])
    assert (48000 in cache.index) == bool(chunk)
    assert 48002 in cache.index


def test_unknown_clock_mode_is_rejected():
    with pytest.raises(ValueError):
        Cache(ModBus({"modbus": {"url": "127.0.0.1:1"}, "listen": {"bind": ":0"}}), {"clock": "slow"})


@pytest.mark.asyncio
async def test_a_clock_error_does_not_block_its_neighbours(make):
    bridge, device = await make(wait=False, asked=False, low=0.2)
    device.clock_fails = True
    bridge.cache.client_arrived()
    await until(lambda: any(a == 48000 for a, _ in device.requests))
    await asyncio.sleep(0.1)
    assert bridge.cache.lookup(frame(3, 48002, 5)) is None
    device.clock_fails = False
    await until(lambda: bridge.cache.lookup(frame(3, 48000, 10)) is not None)
    assert not clock_chunk(bridge).refused


def cached(bridge, address, count=1):
    return bridge.cache.lookup(frame(3, address, count)) is not None


@pytest.mark.asyncio
async def test_remote_control_write_keeps_the_slow_values(make):
    bridge, _ = await make(low=60, ultra=60, write_hold=30)
    await ask(bridge, frame(6, 42021, 500))
    assert cached(bridge, 41200) and cached(bridge, 44002, 2)
    assert not cached(bridge, 42021) and not cached(bridge, 30001)
    # Never the old value, and the device answers during the pause.
    assert await words(bridge, 42021, 1) == [500]


@pytest.mark.asyncio
async def test_remote_control_write_is_read_back_from_memory(make):
    bridge, _ = await make(low=60, ultra=60)
    await ask(bridge, frame(6, 42021, 495))
    await until(lambda: cached(bridge, 42021))
    assert await words(bridge, 42021, 1) == [495]


@pytest.mark.asyncio
async def test_written_slow_register_is_dropped_too(make):
    bridge, _ = await make(low=60, ultra=60, write_hold=30)
    await ask(bridge, frame(6, 42000, 21930))
    assert not cached(bridge, 42000) and not cached(bridge, 41200)
    assert cached(bridge, 44002)
    assert await words(bridge, 42000, 1) == [21930]


@pytest.mark.parametrize("request_", [
    frame(6, 44002, 800),
    frame(16, 42021, 2),  # runs past the remote control registers
    frame(6, 42021, 500, unit=2),
])
@pytest.mark.asyncio
async def test_any_other_write_empties_the_cache(make, request_):
    bridge, _ = await make(low=60, ultra=60, write_hold=30)
    await ask(bridge, request_)
    assert all(chunk.words is None for chunk in bridge.cache.chunks)


@pytest.mark.asyncio
async def test_unaffected_blocks_are_polled_during_the_pause(make):
    bridge, device = await make(low=0.2, ultra=60, write_hold=30)
    await ask(bridge, frame(6, 42021, 500))
    device.requests.clear()
    await asyncio.sleep(0.5)
    polled = {address for address, _ in device.requests}
    assert 20322 in polled and 20100 not in polled


def drop_one(bridge, address):
    """Make a read that includes `address` go to the device."""
    bridge.cache.drop([bridge.cache.index[address][0]])


@pytest.mark.asyncio
async def test_a_passed_on_value_never_goes_back(make):
    bridge, device = await make(low=60, ultra=60)
    device.values[33002], device.values[33003] = 0, 35600
    device.values[33000], device.values[33001] = 0, 1
    # The fast copy of the pack voltage is missing, so the whole read passes.
    await bridge.cache.stop()
    drop_one(bridge, 34000)
    await words(bridge, 20200, 100)
    assert await words(bridge, 33000, 4) == [0, 1, 0, 35600]
    assert bridge.cache.lookup(frame(3, 33000, 4)) is not None


@pytest.mark.asyncio
async def test_half_a_value_is_not_taken_over(make):
    bridge, device = await make(low=60, ultra=60)
    before = bridge.cache.lookup(frame(3, 33000, 2))
    device.values[33000], device.values[33001] = 7, 8
    for address in (33000, 33001):
        bridge.cache.learn(frame(3, address, 1), frame(3, address, 1)[:4]
                           + b"\x00\x05\x01\x03\x02\x00\x09")
    assert bridge.cache.lookup(frame(3, 33000, 2)) == before


@pytest.mark.asyncio
async def test_a_passed_on_clock_is_not_taken_over(make):
    bridge, _ = await make(low=60)
    before = bridge.cache.lookup(frame(3, 48000, 2))
    bridge.cache.learn(frame(3, 48000, 2), frame(3, 48000, 2)[:4]
                       + b"\x00\x07\x01\x03\x04\x00\x01\x00\x02")
    assert bridge.cache.lookup(frame(3, 48000, 2))[9:11] == before[9:11]


@pytest.mark.asyncio
async def test_newest_registers_come_from_memory(make):
    bridge, device = await make(low=60, ultra=60)
    assert cached(bridge, 20000, 46) and cached(bridge, 48016, 4)
    device.requests.clear()
    assert await words(bridge, 20045, 1) == [device.read(20045)]
    assert await words(bridge, 48019, 1) == [device.read(48019)]


@pytest.mark.parametrize("register", [20045, 48019])
@pytest.mark.asyncio
async def test_firmware_without_a_new_register_keeps_the_rest(make, register):
    device = Device()
    device.missing = {register}
    bridge, _ = await make(device, wait=False)
    await until(lambda: cached(bridge, register - 1))
    assert not cached(bridge, register)
    assert not cached(bridge, register - 1, 2)
    chunk = bridge.cache.index[register][0]
    assert chunk.start + chunk.count == register and not chunk.refused


@pytest.mark.asyncio
async def test_a_new_register_is_tried_again_after_a_reconnect(make):
    device = Device()
    device.missing = {20045}
    bridge, _ = await make(device, wait=False)
    await until(lambda: cached(bridge, 20044))
    device.missing = set()
    await bridge.close()
    await until(lambda: cached(bridge, 20045))


@pytest.mark.asyncio
async def test_registers_of_9024_come_from_memory(make):
    bridge, device = await make(low=60, ultra=60)
    device.requests.clear()
    assert await words(bridge, 20045, 15) == [device.read(a) for a in range(20045, 20060)]
    assert await words(bridge, 48019, 3) == [device.read(a) for a in range(48019, 48022)]
    assert not {20046, 48020} & {address for address, _ in device.requests}
    assert bridge.cache.hits == 2


@pytest.mark.asyncio
async def test_a_written_charge_limit_is_read_back(make):
    bridge, _ = await make(low=60, ultra=60)
    await ask(bridge, frame(6, 48020, 90))
    assert await words(bridge, 48020, 1) == [90]
    await until(lambda: cached(bridge, 48020))
    assert await words(bridge, 48020, 1) == [90]


@pytest.mark.asyncio
async def test_firmware_before_9024_keeps_the_rest(make, caplog):
    device = Device()
    device.missing = {*range(20046, 20060), 48020, 48021}
    with caplog.at_level("INFO"):
        bridge, _ = await make(device, wait=False)
        index = bridge.cache.index
        await until(lambda: index[20046][0].refused and index[48020][0].refused)
        await until(lambda: cached(bridge, 20045) and cached(bridge, 48019))
    assert not cached(bridge, 20046) and not cached(bridge, 48020)
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


@pytest.mark.asyncio
async def test_off_grid_and_pack_selection_come_from_memory(make):
    bridge, device = await make(low=60, ultra=60)
    index = bridge.cache.index
    chunks = [index[register][0] for register in (48022, 48023, 48024)]
    # Each arrived with another firmware, so each is a fast request of its own.
    assert [(c.group, c.start, c.count) for c in chunks] == [
        ("fast", 48022, 1), ("fast", 48023, 1), ("fast", 48024, 1),
    ]
    assert await words(bridge, 48019, 6) == [device.read(a) for a in range(48019, 48025)]
    assert bridge.cache.hits == 1


@pytest.mark.parametrize("first_missing", [48022, 48023, 48024, 48025])
@pytest.mark.asyncio
async def test_firmware_without_the_newest_registers_keeps_the_rest(
    make, caplog, first_missing
):
    device = Device()
    device.missing = set(range(first_missing, 48026))
    with caplog.at_level("INFO"):
        bridge, _ = await make(device, wait=False)
        index = bridge.cache.index
        await until(lambda: all(index[r][0].refused for r in device.missing))
        rest = set(index) - device.missing
        await until(lambda: all(cached(bridge, r) for r in rest))
    assert not any(cached(bridge, r) for r in device.missing)
    reply = await ask(bridge, frame(3, first_missing, 1))
    assert reply[7:] == bytes((0x83, 2))
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


@pytest.mark.parametrize("register, value, code", [
    (48022, 0, 6), (48023, 3000, 3), (48024, 5, 6), (48024, 200, 3),
    (42020, 500, 6), (48017, 1, 6), (48025, 2, 3), (48025, 1, 6),
])
@pytest.mark.asyncio
async def test_a_refused_write_reaches_the_client_and_is_not_cached(
    make, register, value, code
):
    bridge, device = await make(low=60, ultra=60)
    device.values[register] = 1
    device.rejects = {register: code}
    reply = await ask(bridge, frame(6, register, value))
    assert reply[7:] == bytes((0x86, code))
    await until(lambda: cached(bridge, register))
    assert await words(bridge, register, 1) == [1]


@pytest.mark.asyncio
async def test_empty_pack_balancing_is_only_ever_read(make):
    bridge, device = await make(low=60, ultra=60, write_hold=0.1)
    chunk = bridge.cache.index[48025][0]
    assert (chunk.group, chunk.start, chunk.count) == ("ultra", 48025, 1)
    device.requests.clear()
    assert await words(bridge, 48025, 1) == [device.read(48025)]
    assert not [a for a, _ in device.requests if a == 48025]
    # What a client writes goes to the device once and is read back.
    await ask(bridge, frame(6, 48025, 1))
    await until(lambda: cached(bridge, 48025))
    assert await words(bridge, 48025, 1) == [1]
    await asyncio.sleep(0.5)
    assert device.writes == [(6, 48025, 1)]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("register", [48025, 48022, 42010])
@pytest.mark.asyncio
async def test_an_unanswered_write_is_not_sent_again(make, register, enabled):
    bridge, device = await make(enabled=enabled, wait=enabled, asked=enabled)
    device.unanswered = {register}
    reader, writer = await asyncio.open_connection(*bridge.address)
    writer.write(frame(6, register, 1))
    # No reply for the client either: whether to try again is up to it.
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    await asyncio.sleep(0.5)
    assert device.writes == [(6, register, 1)]


@pytest.mark.asyncio
async def test_a_pack_selection_the_firmware_clears_is_noticed(make):
    bridge, device = await make(low=60, ultra=60)
    await ask(bridge, frame(6, 48024, 5))
    await until(lambda: cached(bridge, 48024))
    assert await words(bridge, 48024, 1) == [5]
    device.values[48024] = 0
    await until(lambda: bridge.cache.lookup(frame(3, 48024, 1))[-2:] == b"\x00\x00")


@pytest.mark.asyncio
async def test_a_schedule_is_read_again_after_a_write(make):
    bridge, device = await make(low=60, ultra=60)
    assert await words(bridge, 43104, 1) == [device.read(43104)]
    # Writing days, start or end switches the slot off.
    device.side_effects = {43100: {43104: 0}}
    await ask(bridge, frame(6, 43100, 127))
    await until(lambda: cached(bridge, 43100, 30))
    device.requests.clear()
    assert await words(bridge, 43100, 5) == [127, *(device.read(a) for a in range(43101, 43104)), 0]
    assert not [a for a, _ in device.requests if a == 43100]


@pytest.mark.parametrize("clock", ["low", "off"])
def test_calibration_and_force_charge_are_polled_fast(clock):
    index = build_layout(clock)[1]
    assert {index[r][0].group for r in (20045, 48007, 48017)} == {"fast"}


@pytest.mark.asyncio
async def test_remote_control_write_keeps_the_custom_settings(make):
    bridge, _ = await make(low=60, ultra=60, write_hold=30)
    await ask(bridge, frame(6, 42021, 500))
    assert cached(bridge, 48007) and cached(bridge, 48017)
    assert not cached(bridge, 20045)

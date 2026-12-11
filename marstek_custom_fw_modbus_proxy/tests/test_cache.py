"""The cache in front of a fake Venus D with the custom firmware."""

import asyncio
import struct
import time

import pytest
import pytest_asyncio

from marstek_cache import ALIASES, build_layout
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
    (48000, 48001),
]


class Device:
    """Mirror words follow their source registers, like the firmware does."""

    def __init__(self, version=9012):
        self.version = version
        self.values = {}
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
                    if not self.mirror and 20100 <= address < 20700:
                        body = struct.pack(">BBB", unit, 0x83, 2)
                    else:
                        words = [self.read(address + i) for i in range(argument)]
                        body = struct.pack(
                            f">BBB{argument}H", unit, 3, 2 * argument, *words
                        )
                else:
                    self.values[address] = argument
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
    assert (48000 in index, 48011 in index, 48014 in index) == (False, False, False)
    assert sum(count for _, _, count in CUSTOM) == 60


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
    "address, count", [(37006, 2), (30000, 2), (48000, 2), (20160, 20), (30100, 2)]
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

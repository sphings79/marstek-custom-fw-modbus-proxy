# -*- coding: utf-8 -*-
#
# This file is part of the modbus-proxy project
#
# Copyright (c) 2020-2021 Tiago Coutinho
# Distributed under the GPLv3 license. See LICENSE for more info.


import asyncio
import pathlib
import argparse
import time
import warnings
import contextlib
import logging.config
from urllib.parse import urlparse

from long_read import is_long_read, read_in_parts
from priority_lock import CLIENT, PriorityLock

__version__ = "1.0.2"

# The battery's network stack needs time: it refuses a connect that follows a
# close too closely, and a burst of connects can keep it from recovering.
SETTLE_AFTER_CLOSE = 0.3
SETTLE_AFTER_CONNECT = 0.2
CONNECT_BACKOFF_BASE = 1.0
CONNECT_BACKOFF_MAX = 30.0
# Pause between the end of one request to the device and the next one.
DEFAULT_REQUEST_GAP = 0.08


DEFAULT_LOG_CONFIG = {
    "version": 1,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)8s %(name)s: %(message)s"}
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"}
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

# Function codes that only read. A request with any other one may change the
# device and is sent to it once, also when no reply comes back.
READ_FUNCTIONS = (0x01, 0x02, 0x03, 0x04)

log = logging.getLogger("modbus-proxy")


def parse_url(url):
    if "://" not in url:
        url = f"tcp://{url}"
    result = urlparse(url)
    if not result.hostname:
        url = result.geturl().replace("://", "://0")
        result = urlparse(url)
    return result


class Connection:
    def __init__(self, name, reader, writer, logger=None):
        self.name = name
        self.reader = reader
        self.writer = writer
        self.log = (logger or log).getChild(name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, tb):
        await self.close()

    @property
    def opened(self):
        return (
            self.writer is not None
            and not self.writer.is_closing()
            and not self.reader.at_eof()
        )

    async def close(self):
        if self.writer is not None:
            self.log.info("closing connection...")
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception as error:
                self.log.info("failed to close: %r", error)
            else:
                self.log.info("connection closed")
            finally:
                self.reader = None
                self.writer = None

    async def _write(self, data):
        self.log.debug("sending %r", data)
        self.writer.write(data)
        await self.writer.drain()

    async def write(self, data):
        try:
            await self._write(data)
        except Exception as error:
            self.log.error("writting error: %r", error)
            await self.close()
            return False
        return True

    async def _read(self):
        """Read ModBus TCP message"""
        # TODO: Handle Modbus RTU and ASCII
        header = await self.reader.readexactly(6)
        size = int.from_bytes(header[4:], "big")
        reply = header + await self.reader.readexactly(size)
        self.log.debug("received %r", reply)
        return reply

    async def read(self):
        try:
            return await self._read()
        except asyncio.IncompleteReadError as error:
            if error.partial:
                self.log.error("reading error: %r", error)
            else:
                self.log.info("client closed connection")
            await self.close()
        except Exception as error:
            self.log.error("reading error: %r", error)
            await self.close()


class ConnectBackoff(Exception):
    """The last connect failed and it is too early for the next one."""


class Client(Connection):
    def __init__(self, reader, writer, logger):
        peer = writer.get_extra_info("peername")
        super().__init__(f"client({peer[0]}:{peer[1]})", reader, writer, logger)
        self.log.info("new client connection")


class ModBus(Connection):
    def __init__(self, config):
        modbus = config["modbus"]
        url = parse_url(modbus["url"])
        bind = parse_url(config["listen"]["bind"])
        # Every line about this device, its clients included, carries this.
        super().__init__(str(config.get("name") or url.hostname), None, None)
        self.host = bind.hostname
        self.port = 502 if bind.port is None else bind.port
        self.modbus_host = url.hostname
        self.modbus_port = url.port
        self.timeout = modbus.get("timeout", None)
        self.connection_time = modbus.get("connection_time", 0)
        self.unit_id_remapping = config.get("unit_id_remapping") or {}
        self.server = None
        self.lock = PriorityLock()
        # Counts connections to the device: what was learnt on one says
        # nothing about the next.
        self.generation = 0
        self.request_gap = float(modbus.get("request_gap", DEFAULT_REQUEST_GAP))
        self.closed_at = None
        self.finished_at = None
        self.connect_failures = 0
        self.blocked_until = 0.0
        self.cache = None
        cache = config.get("cache") or {}
        if cache.get("enabled"):
            # Imported late: a proxy without a cache needs none of it.
            from marstek_cache import Cache

            self.cache = Cache(self, cache)

    @property
    def address(self):
        if self.server is not None:
            return self.server.sockets[0].getsockname()

    async def open(self):
        self.log.info(
            "connecting to %s:%s...", self.modbus_host, self.modbus_port
        )
        self.reader, self.writer = await asyncio.open_connection(
            self.modbus_host, self.modbus_port
        )
        self.generation += 1
        self.log.info("connected!")

    async def close(self):
        if self.cache is not None:
            self.cache.drop()
        if self.writer is None:
            return
        try:
            await super().close()
        finally:
            self.closed_at = time.monotonic()

    async def __aexit__(self, exc_type, exc_value, tb):
        if self.cache is not None:
            await self.cache.stop()
        await self.close()

    @staticmethod
    async def _wait_since(moment, seconds):
        """Sleep until `seconds` have passed since `moment`."""
        if moment is not None:
            remaining = moment + seconds - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)

    async def connect(self):
        if self.opened:
            return
        remaining = self.blocked_until - time.monotonic()
        if remaining > 0:
            raise ConnectBackoff(f"next connect in {remaining:.1f} s")
        # A connection the device closed is still ours to release.
        await self.close()
        await self._wait_since(self.closed_at, SETTLE_AFTER_CLOSE)
        try:
            await asyncio.wait_for(self.open(), self.timeout)
        except Exception:
            self.connect_failures += 1
            delay = min(
                CONNECT_BACKOFF_MAX,
                CONNECT_BACKOFF_BASE * 2 ** min(self.connect_failures - 1, 10),
            )
            self.blocked_until = time.monotonic() + delay
            self.log.warning("connect failed, next attempt in %.0f s", delay)
            raise
        self.connect_failures = 0
        delay = max(self.connection_time, SETTLE_AFTER_CONNECT)
        self.log.info("delay after connect: %s", delay)
        await asyncio.sleep(delay)

    async def _read(self):
        """Read a ModBus TCP reply, tolerating a wrong length on exception frames.

        A Modbus exception PDU is always exactly two bytes: the function code
        with bit 7 set, followed by the exception code. Some devices declare a
        length that does not match it. The Marstek Venus D (Control/EMS v150)
        sends a nine byte exception whose MBAP length field reads 4 where it
        must read 3, so a reader that trusts the field waits for a byte that is
        never sent. Here that costs the client its reply and this bridge its
        device lock for the full timeout, twice over, because write_read
        retries. The device is in fact answering, and answering promptly.

        For an exception the length field is therefore not consulted. Anything
        the header announced beyond the three bytes is drained without waiting,
        so a firmware that one day pads the frame instead of correcting the
        field cannot leave a stray byte in front of the next reply. The reply
        is passed on with a corrected length, which keeps every client
        downstream on a well formed frame whatever the device sent.

        Only replies from the device go through here. Requests from clients are
        read by Connection._read, where bit 7 of the function code is not an
        exception marker and must not be treated as one.
        """
        header = await self.reader.readexactly(6)
        size = int.from_bytes(header[4:], "big")

        if size < 2:
            return header + await self.reader.readexactly(size)

        body = await self.reader.readexactly(2)          # unit id + function code
        if not body[1] & 0x80:
            body += await self.reader.readexactly(size - 2)
            reply = header + body
            self.log.debug("received %r", reply)
            return reply

        body += await self.reader.readexactly(1)         # exception code
        surplus = size - 3
        if surplus > 0:
            self.log.debug(
                "exception frame declared %d bytes after the length field, read 3",
                size,
            )
            try:
                await asyncio.wait_for(self.reader.readexactly(surplus), 0.05)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                pass

        reply = header[:4] + (3).to_bytes(2, "big") + body
        self.log.debug("received %r", reply)
        return reply

    async def write_read(self, data, attempts=2, priority=CLIENT):
        async with self.lock(priority):
            for i in range(attempts):
                try:
                    await self.connect()
                    await self._wait_since(self.finished_at, self.request_gap)
                    try:
                        coro = self._write_read(data)
                        reply = await asyncio.wait_for(coro, self.timeout)
                    finally:
                        self.finished_at = time.monotonic()
                    if self.cache is not None:
                        self.cache.device_replied()
                    return reply
                except asyncio.CancelledError:
                    # The reply is still on its way and would answer the next
                    # request.
                    await self.close()
                    raise
                except ConnectBackoff as error:
                    self.log.debug("not connecting: %s", error)
                    break
                except Exception as error:
                    self.log.error(
                        "write_read error [%s/%s]: %r", i + 1, attempts, error
                    )
                    await self.close()

    async def _write_read(self, data):
        await self._write(data)
        return await self._read()

    def _transform_request(self, request):
        uid = request[6]
        new_uid = self.unit_id_remapping.setdefault(uid, uid)
        if uid != new_uid:
            request = bytearray(request)
            request[6] = new_uid
            self.log.debug("remapping unit ID %s to %s in request", uid, new_uid)
        return request

    def _transform_reply(self, reply):
        uid = reply[6]
        inverse_unit_id_map = {v: k for k, v in self.unit_id_remapping.items()}
        new_uid = inverse_unit_id_map.setdefault(uid, uid)
        if uid != new_uid:
            reply = bytearray(reply)
            reply[6] = new_uid
            self.log.debug("remapping unit ID %s to %s in reply", uid, new_uid)
        return reply

    async def handle_client(self, reader, writer):
        async with Client(reader, writer, self.log) as client:
            while True:
                request = await client.read()
                if not request:
                    break
                reply = await self.handle_request(self._transform_request(request))
                if not reply:
                    break
                result = await client.write(self._transform_reply(reply))
                if not result:
                    break

    async def handle_request(self, request):
        """Answer one client request, from the cache or from the device."""
        cache = self.cache
        repeatable = len(request) >= 8 and request[7] in READ_FUNCTIONS
        if cache is None:
            if repeatable:
                return await self._forward(request)
            return await self.write_read(request, attempts=1)
        cache.client_arrived()
        if cache.is_write(request):
            cache.client_requests += 1
            changed = cache.write_started(request)
            try:
                return await self.write_read(request, attempts=1)
            finally:
                cache.write_finished(changed)
        reply = cache.client_request(request)
        if reply is not None:
            return reply
        reply = await self._forward(request)
        cache.learn(request, reply)
        return reply

    async def _forward(self, request):
        """Pass a request on, in parts if the device cannot answer it in one."""
        if is_long_read(request):
            return await read_in_parts(request, self.write_read)
        return await self.write_read(request)

    async def start(self):
        self.server = await asyncio.start_server(
            self.handle_client, self.host, self.port, start_serving=True
        )
        if self.cache is not None:
            self.cache.start()

    async def stop(self):
        if self.cache is not None:
            await self.cache.stop()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        await self.close()

    async def serve_forever(self):
        if self.server is None:
            await self.start()
        async with self.server:
            self.log.info(
                "Ready to accept requests on %s:%d for %s:%s",
                self.host,
                self.port,
                self.modbus_host,
                self.modbus_port,
            )
            await self.server.serve_forever()


def load_config(file_name):
    file_name = pathlib.Path(file_name)
    ext = file_name.suffix
    if ext.endswith("toml"):
        from toml import load
    elif ext.endswith("yml") or ext.endswith("yaml"):
        import yaml

        def load(fobj):
            return yaml.load(fobj, Loader=yaml.Loader)

    elif ext.endswith("json"):
        from json import load
    else:
        raise NotImplementedError
    with open(file_name) as fobj:
        return load(fobj)


def prepare_log(config):
    cfg = config.get("logging")
    if not cfg:
        cfg = DEFAULT_LOG_CONFIG
    if cfg:
        cfg.setdefault("version", 1)
        cfg.setdefault("disable_existing_loggers", False)
        logging.config.dictConfig(cfg)
    warnings.simplefilter("always", DeprecationWarning)
    logging.captureWarnings(True)
    return log


def parse_args(args=None):
    parser = argparse.ArgumentParser(
        description="ModBus proxy",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config-file", default=None, type=str, help="config file"
    )
    parser.add_argument("-b", "--bind", default=None, type=str, help="listen address")
    parser.add_argument(
        "--modbus",
        default=None,
        type=str,
        help="modbus device address (ex: tcp://plc.acme.org:502)",
    )
    parser.add_argument(
        "--modbus-connection-time",
        type=float,
        default=0,
        help="delay after establishing connection with modbus before first request",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10,
        help="modbus connection and request timeout in seconds",
    )
    options = parser.parse_args(args=args)

    if not options.config_file and not options.modbus:
        parser.exit(1, "must give a config-file or/and a --modbus")
    return options


def create_config(args):
    if args.config_file is None:
        assert args.modbus
    config = load_config(args.config_file) if args.config_file else {}
    prepare_log(config)
    log.info("Starting...")
    devices = config.setdefault("devices", [])
    if args.modbus:
        listen = {"bind": ":502" if args.bind is None else args.bind}
        devices.append(
            {
                "modbus": {
                    "url": args.modbus,
                    "timeout": args.timeout,
                    "connection_time": args.modbus_connection_time,
                },
                "listen": listen,
            }
        )
    return config


def create_bridges(config):
    return [ModBus(cfg) for cfg in config["devices"]]


async def start_bridges(bridges):
    coros = [bridge.start() for bridge in bridges]
    await asyncio.gather(*coros)


async def run_bridges(bridges, ready=None):
    async with contextlib.AsyncExitStack() as stack:
        coros = [stack.enter_async_context(bridge) for bridge in bridges]
        await asyncio.gather(*coros)
        await start_bridges(bridges)
        if ready is not None:
            ready.set(bridges)
        coros = [bridge.serve_forever() for bridge in bridges]
        await asyncio.gather(*coros)


async def run(args=None, ready=None):
    args = parse_args(args)
    config = create_config(args)
    bridges = create_bridges(config)
    await run_bridges(bridges, ready=ready)


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.warning("Ctrl-C pressed. Bailing out!")


if __name__ == "__main__":
    main()

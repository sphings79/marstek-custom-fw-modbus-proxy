# Marstek Custom FW Modbus Proxy

A Modbus TCP proxy for the Marstek Venus D with **custom control firmware**,
packaged as a Home Assistant add-on. It lets several clients share one battery
and answers most of their reads from memory.

Based on [modbus-proxy](https://github.com/tiagocoutinho/modbus-proxy).
With the cache switched off it behaves like that proxy, plus a fix for the
firmware's [malformed exception replies](docs/exception-frame.md).

## Requirements

The cache needs control firmware **release 902 or later, or beta 9012 or
later** (register 30200), which serves a mirror block of all polled registers.
With any other firmware every request is passed on to the device.

## Installation

1. In Home Assistant add this repository to the add-on store:
   `https://github.com/sphings79/marstek-custom-fw-modbus-proxy`
2. Install **Marstek Custom FW Modbus Proxy**.
3. Add each battery under `devices`, map the ports, start the add-on.

```yaml
devices:
  - name: Garage
    upstreamhost: 192.168.1.10
    upstreamport: 502
    listenport: 502
    cache: true
  - name: Cellar
    upstreamhost: 192.168.1.11
    upstreamport: 502
    listenport: 503
    cache: true
```

## Options

Each option can be set per device or, as a default for all devices, globally.
In `devices` only `upstreamhost` is required. `upstreamport` defaults to 502,
`listenport` to the next free port from 502.

A device with `status: disabled` is not contacted and nothing listens on its
port. The port stays taken, so the ports of the other devices do not change.

| option | default | meaning |
|---|---|---|
| `connection_time` | `0.2` | seconds between connecting and the first request, at least 0.2 |
| `request_gap` | `0.08` | seconds between two requests to the battery |
| `name` | address | shown in every log line of the device |
| `cache` | `true` | poll the battery and answer from memory |
| `unit_id` | `1` | unit id that is polled and served from the cache |
| `fast` | `1` | seconds between polls of power, state of charge and the like |
| `low` | `15` | seconds between polls of the slower values |
| `ultra` | `100` | seconds between polls of versions and settings |
| `write_hold` | `0.3` | seconds after a write during which nothing is cached |
| `stats_interval` | `300` | seconds between statistics in the log, `0` for none |
| `clock` | `low` | whether the clock is cached: `low` or `fast` (the same now) or `off` |

## How the cache works

- On its own the proxy reads only register 30200, the mirror block (20100,
  20200, 20600) and the custom registers 20000-20059, 48002-48010, 48012-48013
  and 48015-48025. Nothing with side effects is ever touched.
- The custom registers are polled at the `fast` rate, 48012-48013 at the `low`
  rate. 20045 (control firmware 9021 on) and 48019 (9022 on) are read along
  with their neighbours; a firmware that refuses one is read without it.
- Days and cycles since each pack was full (20046-20059) and the charge limit
  per pack (48020/48021), both from control firmware 9024 on, are two requests
  of their own at the `ultra` rate. Older firmware refuses them once per
  connection and the rest is cached as before.
- The off-grid charge source (48022, control firmware 9025 on), its charge power
  (48023, 9026 on) and the packs to calibrate (48024, 9027 on) are one request
  each at the `fast` rate, refused by older firmware in the same way.
- Balancing of an empty pack (48025, control firmware 9027 on) is a request of
  its own at the `ultra` rate. It sits in the EEPROM of the control chip: the
  proxy only reads it.
- A client's write is sent to the battery once. When no reply comes back, the
  client gets none either and decides itself whether to try again; only reads
  are repeated by the proxy.
- Clients may ask for original, mirror or custom addresses. A read is answered
  from memory only if **every** requested word is there; otherwise it goes to
  the device unchanged.
- The clock (48000/48001) is read along with the custom registers next to it,
  at the `fast` rate and without an extra request, or not at all (`off`). The
  time since it was read is added to the answer. Within 5 s of the low word
  rolling over the request goes to the device. A clock set past the proxy shows
  up with the next poll.
- A value is served for at most three poll intervals. A device that stops
  answering empties the cache, and nothing is served if its last reply is older
  than three fast intervals.
- Four registers outside the mirror are answered from their identical twin
  inside it: 30100 (pack 1 voltage, 34000), 30204 (BMS version, 34010), 37007
  and 37008 (highest and lowest cell voltage, 34005 and 34006). The twins of
  30100, 37007 and 37008 are polled at the `fast` rate.
- Writes go to the device at once. The cache is emptied, polls already running
  are thrown away, and everything is read again after `write_hold`. A write to
  the remote control registers (42000-42021) does this only for the fast values
  below 48000 and the block holding the written registers.
- Client requests go ahead of polls.
- What a passed on read returns is taken over into the cache, so a value never
  goes back to an older one.
- Polling starts with the first request of a client.
- The battery is never asked for more than 122 registers at once, because
  control firmware before 9013 hangs from 123 on. A longer read of a client is
  answered from the cache or sent as two reads, with or without the cache.

The connection to the battery is handled with care, with or without the cache:
0.3 s between closing and reconnecting, a 1 to 30 s pause after a failed
connect, and `request_gap` between requests. To see every frame, set
`loglevel` to `DEBUG`.

Changes made past the proxy (the Marstek app, a client connected directly to
the battery) show up with the next poll, so after up to `ultra` seconds for
settings. Point every Modbus client at the proxy.

The log shows how many reads were answered from memory and which addresses had
to be passed on:

```
client requests 3, device requests 16, cache hits 2, writes 0, reads passed through 1 (FC03 41200+1 x1)
```

## Development

```bash
cd marstek_custom_fw_modbus_proxy
python3 -m venv venv
venv/bin/pip install pytest pytest-asyncio pyyaml toml
venv/bin/pytest
```

`src/marstek_map.py` is generated. After a firmware change of the register
layout, run:

```bash
python3 tools/generate_map.py d_mirror.yaml Register-Map_Custom-FW.csv
```

`d_mirror.yaml` comes from
[marstek-modbus-suite](https://github.com/sphings79/marstek-modbus-suite).

# Changelog

## 1.0.2

- The registers of control firmware 9025 to 9027 are answered from the cache, polled at the `fast` rate: the off-grid charge source (48022), its charge power (48023) and the packs to calibrate (48024). Each is read on its own, so older firmware is read as before. On firmware that has them this is up to three more requests per second and battery.
- Balancing of an empty pack (48025, control firmware 9027) is answered from the cache, polled at the `ultra` rate. The proxy only reads it.
- A write that gets no reply is no longer sent to the battery a second time. The client gets no reply and decides itself; reads are still repeated once.
- A write the battery refuses (exception 3 or 6) reaches the client unchanged, as before; the refused value is never cached.

## 1.0.1

- The registers of control firmware 9024 are answered from the cache, polled at the `ultra` rate: days and charge cycles since each pack was last full (20046-20059) and the charge limit per pack with its restart offset (48020/48021). Older firmware is read as before.

## 1.0.0

First final release.

- Corrected help text of the device clock option: `low` and `fast` both read the clock along with the fast values, without an extra request.

## 1.0.0-beta.9

- **Breaking:** the switch `disabled` is now the choice `status` (`enabled` or `disabled`), so the device list reads "disabled" instead of "true". Set a disabled battery again after the update, or it is contacted.

## 1.0.0-beta.8

- New per device option `disabled`: the battery is left alone, its port stays reserved and the other ports do not move.
- 20045 (balancing mask) and 48019 (balancing hold power) are answered from the cache. Firmware without them is read as before.
- The custom registers from 48002 on, among them the calibration status (48017) and force charge (48007), are now polled at the `fast` rate. This is two more requests per second and battery.
- `clock: low` and `clock: fast` now do the same.

## 1.0.0-beta.7

- **Breaking:** every battery is now an entry under `devices`. The single device fields below the list are gone, so after the update add your battery there.
- The listen port is now called "proxy port (internal)".

## 1.0.0-beta.6

- Translated labels and descriptions for the fields of an additional device.
- In `devices`, `upstreamport` and `listenport` may be left empty; the listen port is then the next free one from 502.
- New installations start with `low` 15, `ultra` 100 and `write_hold` 0.3.

## 1.0.0-beta.5

- Fix: a read passed on to the battery could return a newer value than the cache, which then served the older one again. Passed on values are now taken over into the cache.

## 1.0.0-beta.4

- Optional `name` per device. Every log line of a battery, its clients included, carries it (or the battery's address).
- The device clock (48000/48001) is answered from memory, its age added. New option `clock`: `low` (default), `fast` or `off`.
- A write to the remote control registers (42000-42021) drops only the fast values and the written block; slow values stay cached.

## 1.0.0-beta.3

- Gentler connection handling: 0.3 s between closing and reconnecting, at least 0.2 s between connecting and the first request, 1 to 30 s pause after a failed connect.
- New option `request_gap` (default 0.08 s) between two requests to the battery.
- The cache opens no connection of its own before a client has asked.
- Polls ask for at most 122 registers: control firmware before 9013 stops answering for good from 123 on.
- Client reads of 123 to 125 registers are sent to the battery as two reads and joined again.

## 1.0.0-beta.2

- The cache is on by default. Existing installations keep their stored setting.
- Names and descriptions for the options, in English and German.

## 1.0.0-beta.1

- Optional cache: polls the mirror block of the custom Venus D control firmware (release 902+, beta 9012+) and answers clients from memory.
- 30100, 30204, 37007 and 37008 are answered from their mirrored twins.
- Exception frames with a wrong MBAP length are framed by the protocol.

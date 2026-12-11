# Changelog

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

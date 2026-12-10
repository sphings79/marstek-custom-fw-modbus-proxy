# Exception replies with a wrong MBAP length
## The problem

`modbus-proxy` reads a reply by trusting the MBAP length field:

```python
async def _read(self):
    header = await self.reader.readexactly(6)
    size = int.from_bytes(header[4:], "big")
    reply = header + await self.reader.readexactly(size)
```

The Marstek Venus D (Control/EMS v150) answers a read of an unimplemented
register with a nine byte exception frame whose length field reads **4** where
the protocol requires **3**:

```
18 58 00 00 00 04 01 83 03      reg 39000 -> exception 3
1F C8 00 00 00 04 01 83 02      reg 45000 -> exception 2
```

`readexactly(4)` therefore waits for a tenth byte the device never sends. The
request is lost, and `write_read` holds the device lock for the full timeout and
then retries once more. With the Home Assistant add-on's default of 10 seconds
that is **up to 20 seconds of blocked device lock for one rejected register**,
during which every other client of the proxy waits too.

The device is not slow and not silent: it answers immediately and correctly
apart from that one byte. Behind the proxy the rejection is invisible, which is
why it took a capture straight at the device to find it.

The firmware defect is documented separately in the Marstek Venus D FW Debug
project (`Modbus_RS485_TCP/FW_Bug_Exception_Frame_MBAP_Length_2026-09-20.md`).
This repository is about surviving it in the proxy, whatever the vendor does.

## The fix

`ModBus._read` is overridden so that an exception reply is framed by the
protocol rather than by the header. A Modbus exception PDU is always exactly two
bytes - the function code with bit 7 set, and the exception code - so the length
field is simply not needed for it.

Three details:

- **The reply is re-emitted with a corrected length.** Clients downstream see a
  well formed frame no matter what the device sent, so the fix is not just for
  this proxy but for everything behind it.
- **Any surplus the header announced is drained without waiting.** If a firmware
  one day pads the frame to match its oversized field instead of correcting the
  field, the extra byte cannot end up in front of the next reply.
- **The override sits in `ModBus`, not in `Connection`.** The same `_read` also
  parses *requests* coming from clients, where bit 7 of the function code is not
  an exception marker and must not be treated as one.

The fix is transparent to a device that behaves correctly, so it can be deployed
before the vendor fixes anything and left in place afterwards.


---
title: "Sidecar: framed transport layer with auth (both endpoints)"
labels: sidecar
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #3.** Implement the wire format from the approved RFC as a
transport module usable by both server (#5) and client (#6). Stdlib only.

## Scope

- Frame reader/writer over a socket: length-prefix handling, partial-read loops
  (`recv` returns short reads — handle them; this is where lazy implementations break),
  max-frame enforcement, clean EOF vs mid-frame EOF distinction.
- Handshake + version negotiation + bearer auth per RFC.
- Localhost TCP baseline; unix socket where the RFC put it.

## Non-negotiables

- **Handle short reads and short writes.** `sendall` for writes; a read loop that
  accumulates until the frame is complete. A transport that assumes one `recv` = one
  frame will pass toy tests and fail under load.
- Constant-time token comparison (`hmac.compare_digest`).
- Oversized frame → structured error + connection close, never a blind `MemoryError`.
- No busy-waiting; blocking sockets with timeouts per RFC.

## Testing requirements (write these before the happy path)

- Hypothesis fuzz: arbitrary byte prefixes, truncated frames, length prefix larger than
  payload, length prefix of 2^31-1, zero-length frames, invalid UTF-8, valid UTF-8 that
  is not JSON, JSON that is not an object.
- Split-delivery test: a frame delivered one byte at a time must parse identically.
- Auth: wrong token, missing token, token with wrong scheme, replayed handshake.
- Both OSes in CI.

## Rejected shortcuts

- Testing only with loopback-in-one-thread where writes never fragment. Use a real
  socketpair and force fragmentation.
- Catching `Exception` around the read loop and returning `None` — every failure mode
  in the RFC has a specified behavior; implement each.
- Adding a dependency "for framing". It is ~80 lines of stdlib code.

## Acceptance criteria

- [ ] Transport module + frozen tests incl. the fuzz corpus above
- [ ] Gate stack green, output pasted
- [ ] Audit log entry

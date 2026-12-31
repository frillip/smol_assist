# The SmolAssist library

A `content=ubx` client's core, in C99 with no dependencies beyond the C
library: what a Smol Clock's ESP32 reads `/assist` with. For Arduino, put the
whole repository in the sketchbook's `libraries` folder (as `SmolAssist`), a
clone or a git submodule, and include `SmolAssist.h`. Elsewhere, compile the
three `.c` files here.

| File | What |
| --- | --- |
| `assist_json.c/.h` | A JSON reader fed as the bytes arrive: the body is never held whole. It reports each value with its path, and each object and array as it closes. Limits and what happens past them: the header |
| `assist_store.c/.h` | The response read into a store of MGA frames: each frame checked (sync, class, ID, length, checksum, type, satellite), its window kept, dropped if the receiver family cannot take it (`assist_family_rules`), one small allocation each. The header fields (`generated`, `expires`, `location`) and the server's error code |
| `assist_plan.c/.h` | What to send: every usable parameter set and each usable ephemeris the receiver does not hold (`AssistHeld`, bit n-1 for svId n), in the API's injection order; nothing if no ephemeris is missing |

Not here, because it depends on where the client runs: the fetch (HTTPS,
TLS buffers), when to fetch, and how frames reach the receiver (a UART with
MGA-ACK pacing, or a Smol Clock's SML link to its PIC). Those are each
client's own for now.

## Using it

```c
#include <SmolAssist.h>

static AssistStore store;                      // zeroed once (static)

assist_store_start(&store, ASSIST_STORE_CAPACITY, ASSIST_FAMILY_M9);
while (/* body bytes arrive */)
    assist_store_feed(&store, chunk, length);  // false on a JSON error
if (assist_store_finish(&store, utc_now) == ASSIST_PARSE_OK) {
    AssistHeld held = {0};                      // from NAV-ORB, or NULL for all
    uint16_t order[ASSIST_STORE_CAPACITY];
    AssistPlanCounts counts;
    uint16_t n = assist_plan(&store, &held, utc_now, order, ASSIST_STORE_CAPACITY, &counts);
    for (uint16_t i = 0; i < n; i++) {
        const AssistItem *item = store.items[order[i]];
        /* write item->frame (item->length bytes) to the receiver, wait for its MGA-ACK */
    }
}
assist_store_free(&store);
```

Request `content=ubx`, the systems the receiver takes (`gnss=gps,gal,bds,qzss`
for an F10, add `glo` otherwise), and a position rounded to `prec=1` or none.
The client's obligations (`service/API.md`, *Clients*): a response more than 10 minutes
from your UTC is refused by `assist_store_finish`, and `assist_plan` sends
only what stays valid 10 more minutes; send the receiver your time
(MGA-INI-TIME_UTC) first, and pace the frames by MGA-ACK.

## Tests

- `../tests/`: `make` runs the unit tests (`test_core.c`, against two real
  responses in `fixtures/`) with the address and undefined-behaviour
  sanitisers.
- The contract test, `service/tests/test_library.py`, run with the
  service's tests: responses rendered by the service (frames and fields,
  with and without a position, each family, errors, the rate limit) read by
  this code, cut into random pieces. It also runs the unit tests.
  `SMOL_ASSIST_C_DIR=/path/to/src` runs it against another copy of these
  files, such as an earlier release's.

## Version

`SMOL_ASSIST_VERSION` in `SmolAssist.h`, and `library.properties`: one version
for the whole repository, so a release may change the service only. The
changelog says which.

# Migrating to 0.3.0

## Compiler progress

Previously a retry reset the waiting clock. Compiler progress now keeps elapsed
waiting time across retries. A queue position appears only when the supervisor
supplies one. After admission, the heartbeat clock starts for that invocation.
Under a stalled output reader, pulses may be dropped and a sustained stall can
delay one-time notices. The interval accepts the first positive finite value
from `BUILD_LIMITS_HEARTBEAT_SECS` and `RUSTC_HEARTBEAT_SECS`, then clamps it
to 0.1 seconds through one day. Run the adapter without `notdeadyet` to avoid
duplicate progress and cache layers. See
[Compiler progress observations](users-guide.md#what-a-build-sees) and
[ADR 023](adrs/adr-0023-compiler-progress.md).

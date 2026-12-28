# Migration guide: partial caller resource limits

**Release version: pending.** This guide describes the release that adds
warnings for caller resource limits that an adapter could not capture. Update
the release identifier and filename when the release is selected.

## Who should read this

Read this guide if you operate a buildlimits supervisor or compiler adapter, or
consume its journal. The supervisor now identifies resource limits omitted by
an older or partially functioning adapter. It accepts a partial declaration and
uses its own value for each omitted limit when admission succeeds. A warning
that cannot be written causes a final refusal.

## Impact at a glance

| Priority    | Area             | What to do                                                                |
| ----------- | ---------------- | ------------------------------------------------------------------------- |
| Required    | Host upgrade     | Upgrade the supervisor and compiler adapters together.                    |
| Required    | Journal access   | Keep warning-priority writes available and inspect `attributes` refusals. |
| Recommended | Partial captures | Find why an adapter omitted limits and restore complete capture.          |

_Table 1: Obligations when enabling partial resource-limit diagnostics._

## Upgrade the supervisor and adapters together

Install the supervisor and compiler adapters from the same release as one host
upgrade. During a rolling upgrade, a newer supervisor remains compatible with
older adapters that omit resource limits, but it emits a warning and
substitutes its own values for the omitted limits on admitted requests.
Complete captures do not produce this warning.

Check that the supervisor can write warning-priority journal entries before
relying on the new diagnostic. If it cannot write a warning for a partial
capture, it refuses the request and closes the received descriptors. Repair the
journal path before retrying the build.

## Review partial-capture warnings

The supervisor writes one line with omitted resource names in sorted order. The
example wraps that line for readability.

<!-- tested-example: buildlimits-partial-limit-warning -->
```plaintext
caller attributes incomplete: 2 resource limit(s): RLIMIT_CORE,
RLIMIT_STACK; omitted limits will inherit supervisor values if admission succeeds
```

The warning is emitted before request registration. Its presence does not mean
that the request was admitted. A later descriptor-pressure refusal can still
reject it as `busy`. If admission succeeds, omitted limits use the values
sampled from the supervisor for that request. Supplied limits continue through
the usual reachability and descriptor-budget checks.

Update or repair the adapter so it captures and sends the supported limits.
Inspect the warning's names and the adapter's host-query environment. Do not
silence the warning by assuming the compiler inherited the caller's omitted
values.

## Recover from an attributes refusal

If the warning cannot be written, the request receives the `attributes`
refusal. The exact refusal message is:

<!-- tested-example: buildlimits-partial-limit-refusal -->
```plaintext
cannot report omitted resource limits
```

The corresponding `request_finished` record is emitted on a best-effort basis.
When delivered, it has `BUILD_LIMITS_REASON=attributes`. Metric transport
failure does not alter the refusal. The request was not registered, and its
received descriptors are closed. Restore the supervisor's journal connection or
writer, then retry the build. If the warning is writable but the request is
refused as `busy`, address descriptor pressure and retry; the `busy` refusal
does not identify a partial-capture failure.

## What does not need to change

Complete caller captures keep their existing behaviour and produce no partial
capture warning. Partial captures remain accepted when the warning is written
and the request otherwise passes admission checks. Supplied values are still
checked for reachability, and descriptor-budget refusals remain unchanged. No
configuration key is required to enable the diagnostic.

## Migration checklist

- [ ] Upgrade the supervisor and compiler adapters together.
- [ ] Confirm warning-priority journal writes work on the supervisor.
- [ ] Review partial-capture warnings and repair adapters that omit limits.
- [ ] Confirm any `attributes` refusal is resolved before retrying the build.

## Common errors and fixes

| Diagnostic                                                                                                                                          | Fix                                                                                                                                    |
| --------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `caller attributes incomplete: 2 resource limit(s): RLIMIT_CORE, RLIMIT_STACK; omitted limits will inherit supervisor values if admission succeeds` | Restore capture and transmission of the named limits. Until then, confirm that using supervisor values is acceptable for the workload. |
| `cannot report omitted resource limits` with `BUILD_LIMITS_REASON=attributes`                                                                       | Restore the supervisor's journal warning path, then retry. The request was refused and its received descriptors were closed.           |

_Table 2: Diagnostics produced by partial resource-limit handling._

For user-facing behaviour and journal fields, see
[Descriptor pressure](users-guide.md#descriptor-pressure). The release version
for this guide remains pending release selection.

# Proposal

## Why

`docs/contracts.md` and the `queue-observation` spec require a new contract
identifier and a new contract reading when the recorded Forgejo version changes,
rather than re-declaring the existing reading. `SUPPORTED_CONTRACTS` and the
manifest currently pin only `v17.0.1`.

## What Changes

- Add `forgejo-17.0.3-runners-jobs` to `SUPPORTED_CONTRACTS` alongside the
  unchanged `forgejo-17.0.1-runners-jobs` contract.
- Return the configured `forgejo.contract` value on `Observation` from
  `ForgejoObserver` instead of the fixed default constant.
- Add a separate source-reading manifest and fixture copy under
  `tests/fixtures/forgejo-17.0.3/`, replayed by a parameterized matrix test.

## Impact

- Operators may select `forgejo-17.0.3-runners-jobs` in configuration. The
  default example contract stays `forgejo-17.0.1-runners-jobs`.
- The new reading is a source reading, not a live observation. Live
  qualification was not obtained (a non-owner read received HTTP 403 from
  `reqOwner`), and `qualification = "fixtures-only"` still blocks `apply`.
- Non-goal: a schema-based alias or a `qualify` command (see issue #406).

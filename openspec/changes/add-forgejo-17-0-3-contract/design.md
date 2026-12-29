# Design

Comparing raw tag files of Forgejo `v17.0.1` and `v17.0.3` (byte-identical
SHA-256): `routers/api/v1/api.go` (`addActionsRoutes`, `reqOwner(unit.TypeActions)`),
`routers/api/v1/repo/action.go` (`SearchActionRunJobs`),
`routers/api/v1/shared/runners.go` (`GetActionRunJobs`),
`services/convert/action.go` (`ToActionRunJob`),
`modules/structs/action.go` (`ActionRunJob`) and
`routers/api/v1/permissions/req_owner.go` are identical. The handler still
selects `waiting` and `running` jobs, splits `labels` on commas and marshals a
nil slice as JSON `null`, so parser rules are unchanged.

The 17.0.3 reading lives in its own directory because the 17.0.1 matrix test
asserts that its manifest covers every `*.json` file in its fixture directory.
`ForgejoContractMatrixTests` is parameterized by contract id, directory and tag
so both manifests replay every fixture and enforce `provenance`.

Failure behavior: unknown contract strings and unknown `qualification` values
remain refused. Live provisioning still requires `qualification = "live-verified"`
via `require_live_contract()`. No new credential or API call is introduced.

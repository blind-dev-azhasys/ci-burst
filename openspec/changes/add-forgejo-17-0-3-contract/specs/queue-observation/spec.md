## ADDED Requirements

### Requirement: Forgejo 17.0.3 queue contract reading is distinct and non-live
The product MUST accept `forgejo-17.0.3-runners-jobs` alongside `forgejo-17.0.1-runners-jobs` and MUST report the configured contract id on queue observations. The 17.0.3 manifest MUST pin tag `v17.0.3` and state that it is a contract reading rather than a live observation. Live-admission checks MUST refuse fixtures-only configuration.

#### Scenario: Both contract identifiers load
- **WHEN** configuration names either `forgejo-17.0.1-runners-jobs` or `forgejo-17.0.3-runners-jobs`
- **THEN** the loader accepts the contract and the observer reports that contract id on its observations

#### Scenario: Source reading does not enable apply
- **WHEN** configuration selects `forgejo-17.0.3-runners-jobs` with `qualification = "fixtures-only"`
- **THEN** `require_live_contract()` refuses with `FORGEJO_CONTRACT_UNQUALIFIED`

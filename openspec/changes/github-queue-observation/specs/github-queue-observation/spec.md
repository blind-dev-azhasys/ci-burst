## ADDED Requirements

### Requirement: A GitHub worker runs at most one job

The GitHub worker script SHALL run one just-in-time runner and SHALL then shut the worker down. It SHALL
end a runner that reports no job inside the claim window.

#### Scenario: No job arrives
- **WHEN** the runner reports no job inside the claim window
- **THEN** the worker ends the runner and shuts down

### Requirement: Queued GitHub jobs are counted without a change

The reader SHALL send only GET requests and SHALL count a job as demand only when it is queued and the
worker has all of its labels.

#### Scenario: A queued job with supported labels
- **WHEN** a queued job asks only for labels that the worker has
- **THEN** it is counted as demand

### Requirement: An incomplete read refuses

The reader SHALL refuse, and SHALL NOT report an empty queue, when an answer is unreadable or incomplete.

#### Scenario: More records than one page
- **WHEN** a list reports more records than it returns
- **THEN** the read refuses

### Requirement: A GitHub configuration never launches

`apply` SHALL refuse a configuration with a `[github]` table.

#### Scenario: Apply with GitHub
- **WHEN** an operator runs `apply` with a `[github]` table
- **THEN** it refuses with `GITHUB_APPLY_UNSUPPORTED` and launches nothing

### Requirement: A runner config is stored for one worker or not at all

The controller side SHALL store a just-in-time config only as a SecureString of its own instance, SHALL
refuse an unexpected answer, and SHALL NOT put the config or the token in a refusal.

#### Scenario: The store fails
- **WHEN** the runner is registered and the parameter cannot be written
- **THEN** the registration is removed and the step refuses

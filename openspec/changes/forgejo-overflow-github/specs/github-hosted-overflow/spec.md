## ADDED Requirements

### Requirement: Only admitted waiting jobs overflow

The controller SHALL dispatch a worker only for a waiting job whose complete label set one pool offers and whose
name that pool admits, after the configured queue wait.

#### Scenario: A job needs another label

- **WHEN** no pool offers every label of a waiting job
- **THEN** no worker is dispatched for it

### Requirement: Unknown state starts nothing

The controller SHALL NOT dispatch when the queue or the run list cannot be read, or when the mirror is not private.

#### Scenario: The run list is unavailable

- **WHEN** GitHub does not answer the run list
- **THEN** the pass refuses and dispatches nothing

### Requirement: Spend is bounded before it happens

The controller SHALL record a dispatch and reserve its run limit before it sends it, and SHALL NOT dispatch past
the monthly budget or the running limits.

#### Scenario: A dispatch has no known outcome

- **WHEN** a dispatch request is cut off
- **THEN** its reservation stays and the job gets no second worker until no run is found for ten minutes

### Requirement: A worker takes only its job

The worker SHALL register an ephemeral runner and request the job by its handle, and SHALL end without running
another job when that one no longer waits.

#### Scenario: A forge runner took the job first

- **WHEN** the handle is no longer waiting
- **THEN** the worker ends successfully without running a job

### Requirement: Failures pause dispatch
The controller SHALL pause further dispatches for a growing, bounded time after GitHub refuses a dispatch, after a
run that GitHub does not start, and after three runs of one pool in a row end while their job still waits. A failure
to read one run SHALL NOT stop the pass or the cancellation of other runs.

#### Scenario: GitHub refuses dispatches
- **WHEN** every dispatch fails
- **THEN** the controller creates fewer attempts over time, and releases each reservation after a day without a run

### Requirement: A host pool is an explicit choice
The controller SHALL refuse a pool that runs job steps on the runner itself unless the pool states that such a job
can read the registration token.

#### Scenario: A host pool without the statement
- **WHEN** a pool has `image = "host"` and no `expose_registration_token = true`
- **THEN** the configuration is refused

### Requirement: One-job credential hand-over
With a handover key configured, the controller SHALL register one ephemeral runner for each dispatch and SHALL send
only its encrypted credential. It SHALL NOT dispatch when the registration fails.

#### Scenario: A mirror without a registration token
- **WHEN** a handover key is configured
- **THEN** the dispatch holds no readable credential and the mirror needs no registration token

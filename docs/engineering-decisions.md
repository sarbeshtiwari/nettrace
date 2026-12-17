# Engineering decisions

A running record of decisions that were not obvious, the alternatives considered, and what
each one costs. Kept short on purpose: it is a reference for defending the design, not a
narrative of the work.

---

## Milestone 1 — skeleton and simulator

### Git history was reconstructed

**Decision.** The first commits carry authoring dates in October 2026 although the work was
done in December 2026.

**Why it is recorded here.** The project specification asks for a history reflecting
development from October onwards, and the project owner chose backdating after being told
plainly that it presents work on dates it did not occur. The specification itself requires
that "historical reconstruction must be distinguishable from original commits", which this
note satisfies. Commits from milestone 2 onwards carry their real dates unless the owner
decides otherwise, and that decision will be asked for rather than assumed.

**Cost.** Commit dates in the October range do not correspond to real working sessions.
Everything else in the history — the content, the order, the messages — reflects the actual
build sequence.

---

### The topology is a pure function with no seed

**Decision.** `build_topology()` takes no arguments. Structure and node attributes are
derived from entity index, not from a random number generator.

**Alternatives.** Seeding the topology so each incident ran on a differently shaped network.

**Why.** A real network does not rewire itself between incidents. Holding the structure
constant means ground truth is comparable across scenarios and seeds, the graph is trivially
reproducible, and `topology.json` is byte-identical everywhere — which turns it into a free
determinism canary. Node attributes still vary across entities, so scenarios can select a
fault target by property (a microwave link, a site without battery backup) rather than by
hardcoded identifier, which is what lets an investigator corroborate a fault from the
network model.

**Cost.** Less structural variety in the golden dataset. Randomness lives entirely at the
scenario layer.

---

### Cell identifiers embed their site identifier

**Decision.** `cell:BLR-0142` belongs to `site:BLR-014`. The parent is the cell code minus
its last character.

**Alternatives.** Opaque cell identifiers with a lookup table or graph traversal for parent
resolution.

**Why.** Normalizers in milestone 2 resolve a parent on every incoming record. A pure string
operation needs no graph access, cannot fail, and cannot be stale. A Hypothesis property
test asserts the round trip holds for every site index.

**Cost.** All 20 sites share one metro prefix, because a cell code is only unambiguous if
every site code has the same shape. Geographic variety was traded for identifier clarity.

---

### The KPI baseline is a pure function, not an RNG stream

**Decision.** `baseline_value(graph, entity, metric, timestamp)` hashes its own coordinates
to produce variation. There is no generator state.

**Alternatives.** Drawing baseline values from the scenario's `random.Random`.

**Why.** This is the decision the noise guarantee rests on. With a shared RNG stream,
emitting one extra scenario sample would shift every subsequent baseline value, and "noise
does not change the ground truth" would stop being testable — the two runs being compared
would diverge for reasons unrelated to noise. With a pure baseline, a delta touches exactly
the samples it names.

**Cost.** Baseline values cannot model autocorrelation between consecutive samples, since
each is computed independently. A diurnal curve supplies the realistic shape instead.

**What happens when it fails.** It cannot fail silently: `tests/unit/test_noise.py` compares
generations with and without noise, and any leakage shows up as a differing frame.

---

### Scenarios return KPI *overrides*, not series

**Decision.** A scenario produces `dict[(entity, metric, timestamp) -> value]`, and the
generator merges it over the baseline. Overrides naming a sample that does not exist raise.

**Alternatives.** Scenarios writing KPI series directly.

**Why.** Noise is applied through the same mechanism, which is what makes the two provably
separable. Keying by sample rather than position means ordering changes cannot
misattribute a value. And the raise-on-unknown-key check catches a scenario degrading a
metric an entity never reports, or a timestamp outside the window — bugs that would
otherwise silently produce an incident missing its own evidence.

**Cost.** Scenarios cannot express a degradation without knowing the exact sample
timestamps, which is why `IncidentWindow` exposes them.

---

### Noise protects the blast radius *and its ancestors*

**Decision.** `_protected_entities()` is `relevant_entities` plus every upstream entity.

**Why.** Scoping noise away from the fault's own entities is not sufficient. An investigator
reasons along the dependency chain, so a benign alarm on the parent link of a failed site
would not read as incidental — it would point at a different root cause and make the
labelled answer wrong. A Hypothesis test checks the disjointness across 25 seeds.

**Cost.** For `expired_certificate`, whose blast radius is roughly a third of the network,
noise has a smaller pool of entities to use.

---

### The KPI gap is guaranteed; the log gap is probabilistic

**Decision.** Every incident gets a KPI collection gap. A log gap is injected about half the
time.

**Why.** This was a bug found by a test, not a design choice made upfront. The original
implementation picked one source at random. Log records are sparse — roughly a dozen across
four hours on randomly chosen cells — so a 20–45 minute gap window frequently covered no
records at all, and three scenarios shipped with no missing data despite the specification
requiring it. KPI samples are dense, so a gap in them is reliably observable.

**Cost.** Log gaps cannot be asserted per seed, only KPI gaps.

---

### Noise timestamps use whole-second resolution

**Decision.** Noise records are placed at whole-second offsets, matching scenarios.

**Why.** Another bug caught by inspection rather than by design. The first implementation
drew fractional minutes, which gave noise records microsecond precision that scenario
records lacked. An agent could then separate signal from noise by looking at timestamp
formatting instead of reasoning about evidence — an evaluation leak that would have
inflated every accuracy number. `test_all_timestamps_are_utc_with_uniform_precision` now
guards it.

---

### Record identifiers are content hashes, not counters

**Decision.** `alm-<12 hex>` derived from entity, type and timestamp.

**Alternatives.** Sequential identifiers assigned at write time.

**Why.** Milestone 2 requires evidence identifiers that stay stable when the same source
record is processed again. A counter depends on emission order, so adding one alarm earlier
in a scenario would renumber everything after it and break deduplication across regenerated
incidents.

**Cost.** Identifiers are not human-orderable, and two genuinely distinct records with
identical content would collide. Neither matters here: ordering comes from timestamps, and
identical content on the same entity at the same second *is* the same record.

---

### Parquet determinism is asserted on content, not bytes

**Decision.** JSONL and JSON outputs are compared byte-for-byte. Parquet is compared as a
DataFrame.

**Why.** pyarrow writes library metadata into the file footer, which this project does not
control and which can change across pyarrow versions. Asserting byte equality would couple
the test suite to a dependency's internals. The guarantee the code can actually make is
logical equality, so that is what the test asserts.

**Observed.** In practice the files *have* been byte-identical on this machine, and CI
cross-checks JSONL byte equality across two separate interpreter processes. Determinism was
also verified under differing `PYTHONHASHSEED`, which is what the sorted iteration
throughout the simulator is there to guarantee.

---

### Tools go through an `IncidentSource` protocol with filters in the signature

**Decision.** A narrow protocol with entity and time-range parameters, implemented by
`FileIncidentSource`.

**Alternatives.** (a) Agents reading files directly. (b) A protocol exposing only
`load_everything()` with filtering layered above it.

**Why.** (a) would couple every agent to the simulator's file format, defeating the point of
the simulator being replaceable. (b) reads more simply but would not survive contact with a
production source: a real fault-management system cannot be asked for every alarm so the
client can discard most of them. Keeping filters in the protocol means a server-side
implementation is a drop-in rather than a redesign.

**Cost.** The file implementation applies filters in process anyway, so the parameters do
no work today. That is a deliberate down payment.

---

### Missing data files raise instead of reading as empty

**Decision.** `MissingDataFileError` rather than an empty list.

**Why.** An investigation that silently saw zero alarms because the file was gone would
reach a confident conclusion from no evidence. Absence has to reach the caller so it can be
recorded as missing evidence — which is also what milestone 3's triage agent needs in order
to report what it could not check.

---

### Reads are off-thread and cached per source

**Decision.** `asyncio.to_thread` for file and Parquet decoding; parsed data cached per
instance behind an `asyncio.Lock`.

**Why.** Milestone 3 runs four analyst agents concurrently against one incident. Blocking
decodes on the event loop would serialise them, and without the lock each would decode the
same Parquet file on a concurrent first read. An incident directory is immutable once
written, so caching is safe. KPI query results are returned as copies so a caller mutating
a frame cannot corrupt the shared cache.

---

### One Docker image for both API and worker

**Decision.** A single image, two entrypoints.

**Why.** They share every dependency and differ only in what they run. Two images would be
two things to keep in sync for no isolation benefit.

**Cost.** The worker image carries uvicorn and FastAPI it does not use.

---

### The first migration creates a real table

**Decision.** `0001_create_investigations` creates `investigations`, with a unique
constraint on `idempotency_key`.

**Why.** Alembic needs something real to migrate to in order to prove migrations work, and
`investigations` is the root entity every later table references. The unique constraint is
in the database rather than in application code because two concurrent requests with the same
idempotency key must produce one investigation, and that can only be guaranteed where the
write is serialised.

**Verified.** `alembic upgrade head`, `downgrade base` and `upgrade head` were all executed
against PostgreSQL 16 in the compose stack. A downgrade path that has never been run is a
downgrade path that does not work, so CI runs the round trip too.

---

### The worker is an explicit placeholder

**Decision.** Ship a worker container in milestone 1 that connects to Postgres, logs a
heartbeat and does nothing else — and say so in its module docstring, its startup log and
the README.

**Alternatives.** Omitting the worker service until milestone 3.

**Why.** The container and database wiring are worth proving before the queue exists,
because a worker that cannot reach Postgres fails identically whether or not there is a
queue. The risk with a placeholder is that it reads as a working component; that is
mitigated by labelling it in all three places rather than by leaving it out.

---

### Where deterministic logic ends and the model begins

| Responsibility | Implementation | Status |
|---|---|---|
| Evidence collection | Python tools | Built |
| Timestamp and entity normalization | Python | Built |
| Deduplication, correlation | Python | Built |
| KPI statistics, gap detection | pandas | Built |
| Configuration comparison | Python | Built |
| Context versioning, concurrency | Python + PostgreSQL | Built |
| Orchestration | LangGraph | Built |
| Ambiguous evidence interpretation | LLM | Built |
| Hypothesis generation | LLM-assisted | Built |
| Root-cause scoring | Deterministic Python | Built |
| Final explanation | LLM | Built |
| Ground-truth evaluation | Python | Built |

The model is never used for sorting timestamps, averaging values, comparing configuration
strings, computing thresholds, identifying duplicates, or anything involving a database
version or a retry policy.

---

## Milestone 2 - versioned context fabric

### Version 0 is a snapshot; versions 1+ are deltas

**Decision.** `context_versions` row 0 holds the whole genesis context. Every later row holds
one `ContextPatch`.

**Alternatives.** A "genesis patch" that initialises the seed fields, so every row is a patch.

**Why.** Replay needs a starting point. A genesis patch would need fields no other patch has -
setting the investigation id, the trigger alarm - which means a second patch shape and a
branch in the fold. One snapshot plus pure deltas keeps exactly one code path.

**Cost.** Two row shapes in one table, distinguished by `parent_version IS NULL`. A check
constraint enforces that version 0 is the only row allowed a null parent.

---

### Replay from genesis on every read, with no snapshot cache

**Decision.** `get_context_at_version` folds the full history each time it is called.

**Alternatives.** Caching the materialised head, or periodic snapshots.

**Why.** An investigation accumulates roughly a couple of dozen patches, so the fold is
cheap. A cache would reintroduce the one failure mode this design exists to eliminate: a
stored context that disagrees with the patches supposed to produce it. With no cache, the
patches are the only truth and "replay reproduces the head" is true by construction rather
than by invalidation discipline.

**Cost.** Read cost grows linearly with history length. At a few hundred patches this would
need snapshotting; it is documented as a known limitation rather than solved prematurely.

**What happens when it fails.** It cannot drift silently - there is nothing to drift from.
A merge-rule regression shows up immediately as a replay test failure.

---

### Three overlapping layers of concurrency control

**Decision.** Patch-declared parent version, plus `SELECT ... FOR UPDATE` on the
investigation row, plus a composite primary key on `(investigation_id, version)`.

**Why.** Only the third layer actually guarantees anything: two transactions that both read
head N cannot both insert N+1, whatever the application believes. The first two exist so the
failure is a clean `StaleContextPatchError` carrying both versions - which a caller can
rebase from - rather than an `IntegrityError` surfacing from the driver.

The lock is taken on the *investigation* row rather than on version rows because the row
being protected does not exist yet. Locking the parent is the standard way to serialise an
insert whose key is derived from a read.

**Verified.** `test_the_database_refuses_a_duplicate_version` inserts directly, bypassing the
service, to prove the constraint is real rather than merely configured.

---

### Evidence identifiers exclude an alarm's clear time

**Decision.** `evidence_id(source, key, window_start, window_end)`, where an alarm's window
is the moment it was raised and `cleared_at` is carried as data rather than identity.

**Why.** This is the case that decides whether deduplication works. A flapping link's alarm
is normalized while standing and again after it clears. With the clear time in the identity,
one alarm becomes two pieces of evidence and inflates every count resting on it - supporting
evidence, evidence recall, context precision. Excluding it means the second reading merges
onto the first and simply carries the clear time.

A KPI finding is the opposite case: its window *is* part of what it asserts, so two analyses
over different windows are genuinely different evidence and the window stays in the identity.

---

### Conflicting readings resolve by confidence, not by arrival

**Decision.** When the same observation arrives twice, the more confident reading wins; ties
keep the record already present.

**Alternatives.** First writer wins unconditionally.

**Why.** Two agents reading the same alarm is normal - triage sees it, then the alarm analyst
examines it properly. First-writer-wins would let a cursory reading permanently outrank a
careful one. Deterministic because patches apply in version order, so "which arrived first"
is a fixed fact rather than a race.

**Cost.** An agent that over-claims confidence can displace a better-calibrated reading.
Confidence is assigned by deterministic rules rather than by a model, which limits the
exposure.

**Note.** Duplicates *within one patch* are rejected instead of merged. An agent emitting the
same observation twice in one patch is a producer bug, and silently merging it would hide a
normalizer producing colliding identifiers for genuinely different records.

---

### Compaction archives rather than deletes

**Decision.** Compacted evidence moves to `archived_evidence`; the summary names every
identifier it replaced; nothing is removed.

**Alternatives.** Replacing evidence with a summary and discarding the originals.

**Why.** The constraint is that compaction must not silently remove important evidence. With
deletion that holds only while the policy stays careful; with archiving it holds by
construction. A conclusion citing compacted evidence still resolves through `find_evidence`,
and the final report and evaluation harness see the complete record.

It works because the scarce resource is prompt space, not storage. Handoff views rank only
the active set, so archiving reclaims exactly what was scarce.

**Cost.** Stored context grows monotonically. Documented as a limitation.

**Three protected categories**, never compacted regardless of age: evidence cited by a
hypothesis (it is carrying a conclusion), configuration changes and topology facts (one row
can explain an entire incident, and "3 config changes occurred" destroys the finding), and
existing summaries (a summary of a summary buries the chain).

**Summary confidence is the minimum of its members, not the mean.** A summary has lost the
detail that made its strongest member convincing, so a mean would let it inherit confidence
it cannot justify.

---

### Handoff ranking is deterministic with published weights

**Decision.** A weighted sum - entity relevance 0.45, confidence 0.30, recency 0.15, source
preference 0.10 - with every item recording its factors.

**Alternatives.** Asking a model which evidence matters for a task.

**Why.** A model deciding what a model sees is unauditable, costs a call per handoff, and
gives milestone 5's handoff-loss metric nothing stable to measure against. Entity relevance
dominates because the commonest handoff failure is handing an analyst evidence about
entities it was not asked to examine.

**Cost.** The weights are judgement, not measurement. They are published and the factors are
recorded, so a surprising ranking is explainable and the weights can be tuned against the
golden dataset in milestone 5.

**Budget filling continues past an item that does not fit**, so one large item cannot block
several smaller useful ones. The consequence - a lower-scored item appearing while a
higher-scored one is omitted - is intentional and visible in the exclusion list.

---

### A handoff view states what it omitted

**Decision.** `HandoffView.exclusion_note()` produces promptable text naming how much was
omitted, which entities it concerned, and what to do about it.

**Why.** An agent reasoning over a filtered context while believing it has everything will
state conclusions more confidently than the evidence warrants. Telling it the view is partial
lets it open a question instead of assuming absence.

**A budget too small for the view frame raises** rather than returning an empty view. That is
a misconfiguration, and an agent handed an empty context fails far more confusingly.

---

### Token counts are estimated, not measured

**Decision.** Four characters per token, with 10% of the budget held back.

**Why.** Real tokenization is provider-specific and, for Anthropic, needs an API round trip -
not affordable per evidence item while assembling a handoff. The margin absorbs estimation
error so an underestimate does not overflow a real prompt.

**Cost.** The budget is approximate. Milestone 3 can substitute a real counter behind
`estimate_tokens` without touching the ranking or filling logic.

---

### Component tests run against real PostgreSQL

**Decision.** No SQLite, no mocks. Each test gets its own engine and a transaction rolled
back afterwards.

**Why.** The behaviour under test *is* PostgreSQL behaviour - row locking, a composite
primary key refusing a duplicate, JSONB round-tripping, check constraints. None of it is
exercised by a substitute, so a passing SQLite suite would prove nothing about the guarantee
the design rests on.

The engine is function-scoped because a session-scoped async engine needs a session-scoped
event loop, and its asyncpg connections would then belong to a different loop than the
function-scoped tests using them. Reachability is probed once through a synchronous driver
instead, so the common case - no database running - costs one connection attempt rather than
one per test. The probe also checks that migrations have been applied, since a reachable but
unmigrated database would fail every test with a confusing `UndefinedTable` instead of a
clear skip.

---

## Milestone 3 - agents, worker and API

### Current Claude models reject `temperature`

**Decision.** `LLMRequest` has no temperature. Reasoning depth is steered with
`output_config.effort`.

**Why.** Sending `temperature` to a current model returns a 400 - the sampling controls were
removed. This invalidated a claim the design had been resting on: reproducibility cannot come
from pinning temperature to zero. It comes from the fake provider, which every test and the
CI evaluation use, and the evaluation report states which provider produced its numbers.

**Cost.** A real-provider investigation is not reproducible. That is a property of the model,
not a gap in the harness, and saying so is better than implying otherwise.

---

### Structured output repairs exactly once

**Decision.** One repair attempt, then the step is marked `invalid_output` and the
investigation continues without it.

**Alternatives.** Retrying until valid.

**Why.** The two failure modes differ in kind. A model that produced *nearly* valid output -
a missing field, a number as a string - usually fixes it when shown the error. A model that
misunderstood the task produces the same wrong shape however many times it is asked, and each
retry costs real tokens and latency for nothing. Unbounded repair turns a malformed reply into
a budget leak.

**What happens when it fails.** The step is recorded as `invalid_output` rather than hidden.
An investigation missing its log analyst's findings should say so rather than presenting a
thinner conclusion as a complete one.

---

### A hypothesis is identified by what it asserts

**Decision.** `hyp-{root_cause_type}-{digest(root_entity)}`, with neither the proposing agent
nor the wording in it.

**Why.** This was a bug found by running the system, not by reading it. Four analysts
examining four sources routinely reach the same conclusion, which is the strongest signal an
investigation can produce. With author-scoped identifiers each filed a separate hypothesis,
and the scorer's margin rule then read four analysts agreeing as four candidates too close to
separate - concluding "no actionable root cause" on unanimity. Sharing the identifier makes
agreement consolidate onto one hypothesis that accumulates everyone's evidence.

**Cost.** Two genuinely different arguments for the same cause at the same entity collapse
into one. The ranker attaches both sets of evidence, so nothing is lost but the distinct
phrasing.

---

### Symptoms are derived from evidence, not from the scope

**Decision.** `derive_symptom_entities` returns entities with alarm or KPI evidence.
`rank_hypotheses` defaults to that rather than to `context.scope_entities`.

**Why.** Also found by running it. Triage deliberately puts an entity's *upstream chain* in
scope, because that is where a cause might be - so the scope is a mix of suspects and
victims. Scoring topology fit against that mix permanently caps the correct answer: a site
cannot explain symptoms at its own parent link, so a hypothesis blaming the site scored at
most the fraction of the scope beneath it, however right it was. In the worked example this
held the correct answer at 0.5 topology fit and cost it the ranking.

---

### Concurrent agents need concurrent transactions

**Decision.** `OrchestratorDeps` holds a session *factory*. Every agent opens its own session,
and `apply_with_rebase` opens a fresh one per attempt.

**Why.** The immediate symptom was "Session is already flushing" - a SQLAlchemy
`AsyncSession` cannot be used from two tasks at once. The real problem was worse: one shared
session is one transaction, and a transaction cannot contend with itself. `SELECT ... FOR
UPDATE` would have serialised nothing and a stale patch could never have been detected,
because every agent would be writing inside the transaction that read the head. The
concurrency control had nothing to control.

A fresh transaction per rebase attempt is also required rather than tidy: a rejected patch
leaves its transaction unusable, so retrying inside it would fail for a different reason than
the one being handled.

---

### Rebasing rewrites content, not just the parent version

**Decision.** `rebase_patch` drops hypotheses that now exist, questions already open or
closed, closures of questions no longer open, and rescores of hypotheses that no longer
exist. Evidence is never dropped.

**Why.** Bumping `parent_version` is half a rebase. Two analysts running concurrently both
read version N, so neither sees the hypothesis the other is about to add; whichever loses the
race was then re-applied unchanged and rejected on *content* rather than on version. This is
the "rebase or retry" the specification asks for; the first implementation only did the
trivial half.

Evidence is exempt because adding an observation that already exists is a merge, which is
exactly what should happen.

---

### The job queue is a table, not a broker

**Decision.** `investigation_jobs` with `SELECT ... FOR UPDATE SKIP LOCKED`.

**Alternatives.** Redis, RabbitMQ, SQS.

**Why.** PostgreSQL is already a hard dependency for the context fabric. A table gives
exactly-once claiming without a second piece of infrastructure to run, monitor and keep
consistent, and the job and the work it produces then commit against the same server - so a
job marked complete and the context version it produced cannot disagree.

`SKIP LOCKED` is doing real work: without it a worker pool serialises on the head of the
queue, each worker waiting for the one in front. The claim is one statement because
select-then-update leaves a window where two workers both read the same row as claimable.

**Cost.** Polling rather than push, so a queued job waits up to one poll interval. At
investigation latencies of seconds that is immaterial.

---

### The lease spans several heartbeats

**Decision.** 60-second lease, 15-second heartbeat.

**Why.** If a lease lapsed after one missed beat, an ordinary scheduling delay - a slow event
loop tick, a garbage-collection pause - would look like a death, and two workers would run the
same investigation. That is the one thing the lease exists to prevent. A few seconds of
delayed recovery is a far cheaper failure than a split-brain investigation.

**Verified.** A worker is cancelled mid-investigation, its lease expired, and a second worker
claims the job and carries it to the approval pause - with replay still reconstructing the
head afterwards.

---

### "Recovered" means the job was running when claimed

**Decision.** Derived from the job's prior status, read through a CTE, not from
`attempts > 1`.

**Why.** The attempt counter also increments on a deliberate requeue after human approval, so
every approved investigation logged "recovered from a lapsed lease" - in exactly the logs an
operator reads when something has gone wrong. A diagnostic that cries wolf is worse than no
diagnostic.

---

### The approval decision lives on the job

**Decision.** `investigation_jobs.approval_decision`, consumed by the worker through
`Command(resume=...)` and cleared on read.

**Alternatives.** A row in `context_versions`, which was the first implementation.

**Why.** `context_versions` is a chain of `ContextPatch` rows that replay folds into every
later version. Inserting a row that is not a patch would break reconstruction from that point
onwards - the investigation's whole history after the approval. The decision is also runtime
state rather than investigation state: it exists only between the API call that records it and
the resume that consumes it. Clearing it on read means a worker that crashes after resuming
cannot consume the same approval twice.

---

### Creation is idempotent through a constraint, and returns 202

**Decision.** A unique index on `idempotency_key`; the insert is attempted and the
`IntegrityError` is caught.

**Why.** Check-then-insert loses the race it exists to handle: two concurrent requests with
the same key both find no row, both insert, and without the constraint both succeed. The
lookup before the insert is an optimisation that usually avoids the error path, not the
guarantee.

202 rather than 201 because nothing has been investigated by the time the response is
written. A 201 would say otherwise.

---

### Events are SSE over the persisted step history

**Decision.** The stream polls `agent_steps` from a client-supplied sequence number.

**Alternatives.** An in-process pub/sub.

**Why.** The work outlives any one HTTP request and runs in a different process. A client
that reconnects resumes from the last sequence it saw, and one that connects late still sees
the whole run - neither of which an in-memory subscription offers. The step table also feeds
milestone 4's metrics and milestone 5's token accounting, so it has to exist regardless.

**Cost.** Up to one poll interval of latency, and a polling query per connected client.

---

### Checkpoint tables are LangGraph's, not Alembic's

**Decision.** `AsyncPostgresSaver.setup()` creates them at worker startup.

**Why.** The layout belongs to the library. Freezing a copy of it into this project's
migrations would mean reconciling the two on every upgrade, and the library already treats
`setup()` as idempotent. The boundary is explicit rather than accidental.

---

### psycopg refuses Windows' default event loop

**Finding, not a decision.** LangGraph's PostgreSQL checkpointer goes through psycopg's async
driver, which raises on Windows' `ProactorEventLoop`. Containers run Linux so deployment never
hits it, but a worker started on a Windows host failed at the first checkpoint with an error
naming the event loop and nothing about NetTrace. The worker now starts on a
`SelectorEventLoop` there, and the test suite sets the matching loop policy.

---

### Test findings worth keeping

Three test-only bugs that each taught something:

* **A probe engine that was never disposed.** psycopg 3 reports the surviving connection on
  collection, and with warnings-as-errors that failed whichever *unrelated* test next
  triggered the garbage collector.
* **The process-wide engine outliving its event loop.** pytest-asyncio gives each test a new
  loop; a connection pooled in one test belongs to a closed loop by the next. Component tests
  now dispose it between tests.
* **A resume-conflict test that passed for the wrong reason.** It called `claim_next`, which
  takes *the next available* job - with other queued work present that was somebody else's
  job, and the assertion never touched the row it was about. It now sets the state it needs
  directly.

A fourth is environmental rather than a bug: a running worker container competes for the same
queue and will claim a test's job, which is the queue working correctly. `make worker-stop`
exists for that; CI runs no worker container.

---

## Milestone 4 - reliability and observability

### Full jitter, not a fixed backoff schedule

Four analysts hit the provider at the same instant. If they all back off by the same computed
delay they retry at the same instant too, and the burst that caused the rate limit reproduces
itself on every round - each one synchronised more tightly than the last. The delay is drawn
from `[0, ceiling]` instead, which spreads them and costs on average half the wait.

When a response carries `Retry-After`, that ceiling comes from the server rather than from a
schedule invented on the client - but jitter is still applied on top, so simultaneous callers
do not resynchronise on the server's number either. An unreasonable hint is capped at
`MAX_HONOURED_RETRY_AFTER` (30s): a server asking for five minutes is saying "not now", and
waiting that long inside one agent step would spend the investigation's whole budget on
sleeping.

Backoff is asserted statistically in the tests, not exactly. A test pinning an exact delay
would be asserting the absence of the property the code exists to provide.

### Only retryable failures are retried, and the terminal ones are raised unwrapped

A 429 retried is correct. A 400 retried produces the same 400, three times, for three times
the cost - the request itself is wrong, and no amount of waiting changes it. `LLMError`
carries its own classification; timeouts and connection failures from elsewhere in the stack
are retryable for the same reason, that nothing about the request is wrong and the attempt
simply did not land.

A terminal error propagates **unwrapped** rather than inside `RetriesExhaustedError`. A caller
that handles `LLMError` should not have to unwrap a retry error to find it.

Invalid *output* is deliberately outside this policy. The structured-output path already made
one repair attempt, and a model that misunderstood the task returns the same wrong shape
however many times it is asked. Retrying it would spend tokens to get the same answer, so it
is counted separately - `nettrace_invalid_output_total` - because it is a prompt problem, not
a transport problem, and the two need different responses.

### Two timeout layers, because they answer different questions

Per-operation timeouts bound one tool call, one model call, one agent step. A wall-clock
budget bounds the whole investigation, and the per-operation limits cannot substitute for it:
three rounds of seven agents each retrying twice, every one finishing just inside its own
limit, is a perfectly healthy-looking investigation that took twenty minutes.

The defaults nest - tool 20s < llm 120s < step 180s < investigation 900s - and a test asserts
that ordering, because a layer that is not larger than what it contains never fires. From milestone 5: the published numbers are fake-provider numbers, so they measure
the deterministic machinery rather than a model; the dataset is 18 cases, which is a regression
baseline rather than a statistically meaningful sample; and the ablation covers one mechanism.

### A timeout is a result, not only an error

`collect_with_timeout` returns what the operation produced *or* a description of why it
produced nothing. That shape exists because the real failure here is silent absence: an
investigation whose KPI query hung and returned nothing would conclude from the alarms alone,
at full confidence, having never noticed a whole source was missing. Instead the analyst
receives a `DERIVED` evidence record saying the source could not be read, at confidence 0.5 -
the only thing it establishes is its own failure - and the step is reported as `missing_data`
rather than `ok`.

That is the same overconfidence the simulator's data gaps exist to probe, arriving by a
different route, and it is defended against the same way: by making the absence visible to the
agent that has to reason around it.

`asyncio.CancelledError` is explicitly not caught. Cancellation means the investigation is
being torn down - a lost lease, a shutdown - and swallowing it would keep work running that
the runtime has already decided to stop, which is precisely the two-workers-one-investigation
failure the lease exists to prevent.

### The wall clock is checked between steps, not enforced from outside

A single outer timeout would cancel an investigation mid-patch, leaving a transaction to roll
back and telling an operator nothing about where the time went. Checking between steps stops
cleanly: the context is at a coherent version, every completed step is recorded, and the job
fails with a reason.

The budget also *shrinks* each operation's timeout to fit what remains. A step given 180
seconds when 20 remain would overrun the investigation budget by 160; handing it the smaller
figure turns that into a clean recorded timeout inside the step's own limit.

The budget starts when the worker starts the run, not when the request arrived. Queue time is
a capacity problem, and charging it to the investigation would make a backlog look like a slow
agent.

### Acquiring a concurrency slot has a deadline

A plain `async with semaphore` waits forever, which converts a capacity problem into a hang:
the investigation does not fail, it simply never finishes, and its wall-clock budget is spent
queueing rather than working. A bounded acquire turns that into a `CapacityError` - a recorded
gap with a reason attached, which an operator can act on and a report can admit to.

Limits are per resource rather than global, because the resources genuinely differ: a KPI
query decodes Parquet and is CPU-bound, while alarm, log and config queries read small JSON
files. One shared limit would either throttle the cheap sources to protect the expensive one,
or be set so high it protects nothing. The limiters are held on the dependencies rather than
as module globals, so a chaos test can construct a tight limit and observe the rejection
instead of inheriting whatever the last test left behind - and the semaphore itself is created
lazily, because it binds to the running event loop and building it at import time would tie it
to a loop that no longer exists by the time tests run.

### Metrics use a private registry and deliberately low-cardinality labels

The registry is this project's own, not `prometheus_client`'s global default. The default is
populated by whatever else happens to be imported, and a test asserting on a counter should
not be reading a value some other library incremented.

Agent name and scenario are bounded sets. Investigation id is not, and labelling by it would
give Prometheus a new time series per investigation - which is how a metrics backend is taken
down by its own instrumentation. Per-investigation detail belongs in traces and in
`agent_steps`, both of which are built for high cardinality.

Token usage is a histogram rather than a counter: a total says what was spent, a distribution
says whether one investigation in twenty costs twenty times the rest, which is the question
that leads somewhere.

`record_step` is a single entry point rather than scattered increments, so a step cannot be
counted in the duration histogram and missed in the status counter - which is how a dashboard
ends up disagreeing with itself and costing an investigation of its own.

### Both processes are scraped, because a registry belongs to a process

The first implementation served `/metrics` only from the API. It answered, Prometheus reported
the target `up`, and every agent panel on the dashboard was empty: agent latency, tokens,
retries and timeouts are all recorded in the *worker*, which has no HTTP listener. A metrics
endpoint that reports nothing is worse than none, because it looks like a healthy system.

The worker now serves its own registry on `worker_metrics_port` through
`prometheus_client.start_http_server` - a small server on its own thread rather than a web
framework - and Prometheus scrapes both, labelling each job with `component`.

Queue depth is read by the API at scrape time rather than published by a worker. It is a
property of the database, not of any process, and sampling it in each worker's poll loop would
give as many differing answers as there are workers. Because both processes *define* every
metric, the one that does not own a gauge exports it as a constant zero - so the dashboard
filters those two panels by `component` rather than summing, which would average the real
value with a zero.

A database failure must not take `/metrics` down with it. Losing visibility at the exact
moment something is wrong is the worst possible time, and the counters do not depend on the
database to be accurate, so the queue-depth sample is best-effort and the rest of the registry
is served regardless.

### The content type has to match the body

`generate_latest` emits the plain-text exposition format. The first version paired it with the
*OpenMetrics* content type, which promises a trailing `# EOF` that is not there - a strict
scraper rejects that and a lenient one accepts it, making it exactly the kind of bug that
surfaces only once the monitoring is relied upon.

### The span hierarchy mirrors how the work is organised

```text
investigation
  agent_step (triage)
    llm_call
  agent_step (kpi_analyst)      <- these four are siblings and genuinely concurrent
    tool_call
    llm_call
  agent_step (hypothesis_ranker)
```

That shape is the point. A flat log says a KPI analyst took nine seconds; a trace says eight of
them were one tool call, and that the four analysts really did overlap rather than queueing
behind a lock. Both of those were actual bugs in this project, and the second - four agents
sharing a session, so a row lock serialised what was meant to be concurrent - is invisible in
logs and obvious in a trace.

Verified rather than asserted: a real run against the compose stack produced a 19-span trace
with one `investigation`, seven `agent_step`, seven `llm_call` and four `tool_call` spans,
parented exactly as above.

### Tracing degrades rather than fails

With no exporter configured the SDK records into a no-op and nothing breaks, so a developer
without a Jaeger container runs the same code path as production. Making telemetry a hard
dependency would mean an observability outage became an investigation outage. `configure_tracing`
is idempotent for the same reason a duplicate handler is a bug: two providers would feed the
collector duplicate spans.

### Instrumentation lives in one wrapper, not in each node

Spans, log context and metric observations are applied in `_run_and_apply`, which every agent
node goes through, rather than at each node. An agent whose steps are missing from the
dashboard because somebody forgot a decorator is a monitoring gap that looks exactly like an
agent that never ran.

The same reasoning puts the worker's lifecycle gauges in a wrapper around the run: every exit
path then passes through one `finally`, including the lease-lost path, which returns by
raising. A gauge that only decrements on the happy path drifts upwards until it is useless,
and the drift looks exactly like a load problem.

### Logs carry the trace id and the investigation context

That single field is what makes logs and traces one system rather than two: a slow
investigation found in Grafana is opened in Jaeger by its trace id, and a suspicious span is
explained by the lines sharing it. Without it the two are joined by timestamp and hope.

The context travels in a `ContextVar` rather than through every signature. A line emitted three
frames deep inside a tool should still carry the investigation it belongs to, and threading
that through every function would be noise that goes stale the first time somebody adds a
helper. Nested contexts merge rather than replace, so an agent's context does not erase the
investigation's.

One consequence worth knowing: the filter rides on the *handler*, so a test reading records
through pytest's capture handler has to install the filter there too. A logger-level filter
would not work - it only sees records created by that logger, not ones propagated from its
children, which is every record this project emits.

### Rebase attempts must exceed the number of concurrent writers

A chaos test with eight concurrent writers failed against `_REBASE_ATTEMPTS = 4`. Four analysts
means a patch can lose three races before winning, which four attempts covers *exactly*, with
no margin for the orchestrator or the ranker writing alongside them. It is now 8, which costs
nothing when there is no contention because the retries only happen when a patch is rejected.

The same test establishes the property the whole versioning scheme exists for: eight patches
all built against v0 and applied at once end up as versions 1-8, contiguous and unique. A gap
would mean a patch was applied and lost; a duplicate would mean two writers believed they owned
the same version.

### Two test premises that were wrong, and what they revealed

* **"A patch declaring a parent that never existed keeps losing."** It does not - rebasing is
  content-preserving, so it is rewritten onto the real head and applies on the second attempt.
  That bounds what `parent_version` is *for*: it detects that the head moved, it is not an
  authorisation check. The protection against a genuinely conflicting write is the composite
  primary key.
* **"A step's retry error names what failed."** It did not - `RetriesExhaustedError` said "gave
  up after 3 attempts" with no subject, which in a step's `detail` field tells an operator
  nothing about which call gave up. It now carries the description.

### Chaos tests assert on conclusions, not on calls

Each injects one failure into a genuine run against PostgreSQL and asserts on what the
investigation *concluded and recorded*: a hanging KPI source leaves a recorded gap and the
other three analysts finish; a provider returning 503 twice recovers and the step reports two
retries; a provider that never recovers degrades one analyst while the run still concludes from
the remaining three; a saturated limiter reports a provider error rather than hanging. Worker
termination and duplicate submissions are failure injection too, and they stay in
`test_worker_recovery.py` and `test_investigation_api.py` rather than being asserted twice.

---

## Milestone 5 - context quality evaluation

### Grading is deterministic Python, with no model in the loop

**Decision.** Compare labels to labels. No LLM-as-judge anywhere in the harness.

**Why.** A judge model's mistakes correlate with the system's - both misread the same
ambiguous evidence - so a judge inflates exactly the cases that most need catching. Worse, a
score that moves when the judge is upgraded cannot be used to detect a regression in the thing
being judged, which is the entire purpose of the harness. Comparing `bad_config_push` to
`bad_config_push` is boring, reproducible and free.

This is why `RootCauseType` exists as an enumeration and why hypotheses carry a
`root_cause_type` field rather than only prose. A model asked for free text would write
"configuration issue on the site", and grading that against `bad_config_push` could only be
done by guessing - which is where a judge model would have become necessary.

### Metric names say what is actually counted

**Decision.** The coverage metric is called *entity coverage*, not *evidence recall*.

**Why.** Ground truth lists the entities a fault involved. It does not list the evidence items
a correct investigation should have found, and there is no way to derive that list - so there
is no honest denominator for a recall figure over evidence. What can be measured is whether
each relevant entity has any evidence in the final context, and that is what the name says.
Inventing a denominator to make the metric sound stronger would be fabricating a measurement,
which is the one thing this package exists not to do.

### Safe and unsafe failures are never summed

**Decision.** Abstaining on a real fault and naming the wrong cause are reported as separate
counts. There is no single "accuracy" number that blends them.

**Why.** Abstaining sends an engineer to read the evidence. Naming the wrong cause sends them
to restart the wrong site. One percentage covering both would hide which happened, and would
make a system that guesses confidently look better than one that admits uncertainty - exactly
the incentive `no_actionable_root_cause` exists to resist.

### Coverage is split into a cause side and an impact side

**Decision.** Report coverage of {root entity + its ancestors} separately from coverage of
everything else the fault touched, partitioned from the topology rather than from a list.

**Why.** The harness's own first run reported 50% coverage on every `site_power_failure` seed,
which reads as a serious gap. It was not: the site and all three of its cells were covered, and
the two *neighbouring* sites - where traffic shifted - were not. Those neighbours cannot be the
cause of a power failure at the site, and triage's own rule is to include an entity only if
evidence about it could change the conclusion. Widening the scope to make the number look
better would have cost tokens on entities that cannot be the answer.

So the blend was the problem, not the investigation. Causation in this topology runs downwards,
so only the root and the chain above it could *be* the cause: a gap there means the answer was
never collectable, and has no excuse. A gap on the impact side means the blast radius was not
fully assessed - a thinner report, not a wrong one, and partly deliberate given the downstream
scope cap.

**Measured.** Cause-side coverage is 100% across all 18 cases; impact-side is 82%.

### The evaluation found a real scope gap, which is the point of having one

Triage scoped the alarmed entity plus its *ancestors* and its descendants, but never its
**siblings** - the other children of its parent. On `bad_config_push-42` the configuration push
hit `site:BLR-004`, the investigation concluded correctly, and `cell:BLR-0041` and
`cell:BLR-0043` were never examined. Those two cells are the only evidence that distinguishes a
site-wide fault from a problem with the one cell that alarmed.

The right answer reached without the evidence that would have ruled out the alternative is
precisely what an accuracy figure cannot see and a coverage figure can. `siblings_of` was added
to the topology and the sibling set to triage's candidate scope; coverage on that case went
from 50% to 100% and its confidence from 0.788 to 0.895, because the sibling cells now
corroborate a site-wide cause.

### Cost is measured from the step records, not estimated

The harness persists the graph's step records itself, then reads cost back out of the table.
That is a deliberate detour - the figures are already in memory - and it keeps one definition
of "tokens this investigation spent", shared with milestone 4's metrics and the API's event
stream. Two definitions would eventually disagree, and the report would not say which it used.

### Every report states what produced it

Provider, model, dataset size, seeds, commit, timestamp. A dirty working tree is reported as
such, because numbers produced from uncommitted code cannot be reproduced from the commit.

Fake-provider runs carry a prominent warning. The fake recognises evidence signatures rather
than reasoning, so its scores measure the context fabric, the handoff ranking and the scorer -
a regression baseline, not a model's accuracy. Presenting the two kinds of run in one
unlabelled table would be the most misleading thing this package could do, so the label is
generated from the provider rather than written by hand.

### Failed cases stay in the denominator

A case that cannot be investigated is recorded with its error and counted as a failure in every
table. Dropping it would report accuracy over the subset that happened to work - which rises as
the system gets less reliable.

### Ground-truth isolation is enforced by a test, not by discipline

If anything an agent can reach opened `truth.json`, every figure in `eval/results.md` would be
meaningless and nothing about the system's behaviour would look wrong - the answers would
simply be better. So a test tokenizes every module under `graph/`, `tools/`, `context/`,
`llm/` and `api/` and fails if ground truth appears in *code* there.

Tokenizing rather than matching lines matters: the first version skipped lines starting with a
quote and immediately produced a false positive on a docstring continuation. A guard that cries
wolf gets switched off. Two further tests demonstrate that the guard actually fires on a module
importing `read_truth`, and does not fire on prose mentioning ground truth - a guard whose
detection has never been shown is indistinguishable from one that matches nothing.

The two legitimate crossings are the trigger alarm id and the incident start, both consumed by
the worker. A real operator's investigation also begins from a specific alarm at a known time;
what they do not get is the answer.

### The ablation tests a claim rather than a parameter

Running the dataset at handoff budgets of 4000, 1500 and 600 tokens tests the handoff ranking's
actual claim: that when a view cannot carry everything, what it keeps is what matters.

**Measured.** 18/18 correct at every budget, with mean confidence falling from 0.863 to 0.819
only at 600. The honest reading is narrow: the budget limits what an agent is *shown*, not what
the investigation *collects*, so this shows the ranking preserves the decisive evidence under
pressure - and, because the fake provider replies to evidence signatures, it shows that for
signature preservation specifically. A real model shown less context may degrade in ways a
signature matcher does not. That ablation needs `--provider anthropic` and has not been run.

---

## Known limitations

Carried in the README under *Known limitations* and kept in sync with it. The short version:
all sites share one metro prefix, and site adjacency is a ring. From milestone 2: handoff token counts are estimated rather than measured, compaction
grows stored context in exchange for prompt space, and replay recomputes the head from genesis
on every read. From milestone 3: the fake investigator recognises evidence signatures rather
than reasoning, so its accuracy says nothing about a real model's, and the event stream polls.
From milestone 4: each process keeps its own metrics registry, so scaling past one worker needs
service discovery rather than application-side aggregation; the wall-clock budget is checked
between steps, so a single step can overrun it by up to its own timeout; and there are no
Prometheus alerting rules - the dashboard shows the signals an alert would fire on, but nothing
fires. From milestone 5: the published numbers are fake-provider numbers, so they measure
the deterministic machinery rather than a model; the dataset is 18 cases, which is a regression
baseline rather than a statistically meaningful sample; and the ablation covers one mechanism.

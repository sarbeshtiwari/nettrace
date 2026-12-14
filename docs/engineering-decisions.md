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
| Ground-truth evaluation | Python | Milestone 5 |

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

## Known limitations

Carried in the README under *Known limitations* and kept in sync with it. The short version:
the worker does no work, there are no agents or evaluation numbers yet, `/metrics` is
unimplemented, all sites share one metro prefix, and site adjacency is a ring. From
milestone 2: handoff token counts are estimated rather than measured, compaction grows
stored context in exchange for prompt space, and replay recomputes the head from genesis
on every read. From milestone 3: there is no timeout, retry policy or concurrency limit
yet - those are milestone 4 - and the fake investigator recognises evidence signatures
rather than reasoning, so its accuracy says nothing about a real model's.

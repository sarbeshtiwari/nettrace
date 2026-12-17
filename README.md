# NetTrace

Agentic network-incident investigator: a team of specialized LLM agents investigates
simulated telecom network incidents against a shared, versioned investigation context, and
every conclusion traces back to evidence.

> **NetTrace uses simulated network data. It is an engineering prototype for demonstrating
> agentic incident investigation, not a production telecom network monitoring system.**

---

## Project status

NetTrace is built milestone by milestone. **All five milestones are complete.** This README
documents what exists and marks what does not, because a README that describes planned
features in the present tense is a bug report waiting to happen.

| # | Milestone | Status |
|---|---|---|
| 1 | Project skeleton and network simulator | **Complete** |
| 2 | Versioned investigation context fabric | **Complete** |
| 3 | Agents, worker and API | **Complete** |
| 4 | Reliability and observability | **Complete** |
| 5 | Context quality evaluation | **Complete** |

What that means concretely today:

- The simulator, topology, six fault scenarios, noise injection and the async tool layer
  **work and are tested**.
- The context fabric **works**: evidence normalization, versioned patches, optimistic
  concurrency, replay, diffing, handoff views and compaction, all against real PostgreSQL.
- **A complete investigation runs end to end through the API.** Seven agents, four of them
  concurrent, orchestrated by LangGraph with PostgreSQL checkpointing; a job queue with
  expiring leases; crash recovery verified by killing a worker mid-investigation.
- On the deterministic fake provider, **all six scenarios reach the correct conclusion** -
  including `noise_only`, which exhausts its rounds and reports that there is no actionable
  cause.
- **Failures are bounded and visible.** Retries with full jitter, per-operation timeouts
  and an investigation wall-clock budget, per-resource concurrency limits with a bounded
  acquire, Prometheus metrics from both the API and the worker, OpenTelemetry traces to
  Jaeger, and structured JSON logs carrying the trace id. A hanging tool leaves a recorded
  gap rather than a hung investigation.
- **Investigations are graded against ground truth.** An 18-case golden dataset, scored by
  deterministic Python with no model in the loop, reported in `eval/results.md` with the
  provider, model and commit that produced it. Every figure there came from a real run.

---

## 60-second demo

```bash
# 1. Set up (one time)
make venv && make install

# 2. Generate a deterministic incident with known ground truth
make incident SCENARIO=bad_config_push SEED=42

# 3. Start the stack and apply migrations
make up
make migrate
curl localhost:8000/healthz

# 4. Run a real investigation through the API
curl -X POST localhost:8000/investigations   -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1'   -d '{"incident_path":"nettrace/simulator/data/incidents/bad_config_push-42",
       "trigger_alarm_id":"alm-820b12557cbb"}'
```

Step 2 produces, verbatim:

```text
incident written to nettrace/simulator/data/incidents/bad_config_push-42
  scenario        bad_config_push (seed 42)
  root cause      bad_config_push
  root entity     site:BLR-004
  trigger alarm   alm-820b12557cbb
  records         8 alarms, 17 logs, 2 config changes, 17324 KPI samples
```

Step 3 returns:

```json
{"status":"ok","database":"up","detail":null}
```

Step 4 returns `202 Accepted` with a queued investigation. A worker claims it within a
couple of seconds and runs it; `GET /investigations/{id}` then reports:

```json
{"status": "awaiting_approval", "job_status": "awaiting_approval", "context_version": 7}
```

and `GET /investigations/{id}/context` carries the conclusion:

```text
conclusion: bad_config_push at site:BLR-004
evidence 36, budget left 189571
```

which matches `truth.json`. Approving it resumes the graph from its checkpoint:

```bash
curl -X POST localhost:8000/investigations/{id}/approve   -H 'Content-Type: application/json' -d '{"approved": true}'
```

### All six scenarios, on the fake provider

| Scenario | Concluded | Confidence | |
|---|---|---|---|
| `bad_config_push` | `bad_config_push` at `site:BLR-004` | 0.895 | correct |
| `link_flapping` | `link_flapping` at `link:LINK-002` | 0.870 | correct |
| `site_power_failure` | `site_power_failure` at `site:BLR-004` | 0.865 | correct |
| `capacity_overload` | `capacity_overload` at `cell:BLR-0041` | 0.793 | correct |
| `expired_certificate` | `expired_certificate` at `core:CORE-03` | 0.898 | correct |
| `noise_only` | `no_actionable_root_cause` | 0.000 | correct |

Taken from `eval/results.md` at seed 42 on the deterministic fake provider. **This is not an accuracy claim
about a language model** - the fake recognises evidence signatures and says nothing about how
a real model performs. It is a regression baseline: a change to the context fabric, the
handoff ranking or the scorer shows up here as a changed outcome. The evaluation harness
reports fake-provider and real-provider numbers separately, and labels which it ran.

### What the incident actually contains

A configuration deployment locked carrier 2 at `site:BLR-004`. The causal chain is visible
in the raw files:

```text
04:54:00  config_change  site:BLR-004   carrier_2_admin_state: unlocked -> locked
04:54:18  log   INFO     site:BLR-004   Configuration transaction committed
04:55:04  log   WARN     cell:BLR-0042  Administrative state transition unlocked -> locked
04:56:33  log   ERROR    cell:BLR-0042  Cell stopped broadcasting; all bearers released
04:57:12  alarm CRITICAL cell:BLR-0042  cell_out_of_service          <-- trigger alarm
04:59:41  alarm MAJOR    cell:BLR-0042  cell_availability_degraded
05:02:07  alarm MINOR    site:BLR-004   site_capacity_reduced
```

And in the KPIs:

| Entity | Metric | Before | After |
|---|---|---|---|
| `cell:BLR-0042` | `availability_pct` | 99.75 | 0.0 |
| `cell:BLR-0042` | `throughput_mbps` | 63.46 | 0.0 |
| `cell:BLR-0041` | `prb_utilization_pct` | 31.87 | 37.06 (absorbing traffic) |
| `site:BLR-004` | `availability_pct` | 99.92 | 66.7 (one of three cells) |

The same incident also ships **five unrelated alarms, one innocent configuration change at
`site:BLR-013` eight minutes later, and a KPI collection gap** — so the right answer cannot
be reached by picking the loudest signal or the nearest-in-time change.

### Verify determinism yourself

```bash
make incident SCENARIO=bad_config_push SEED=42
cp -r nettrace/simulator/data/incidents/bad_config_push-42 /tmp/run1
make incident SCENARIO=bad_config_push SEED=42
diff -r /tmp/run1 nettrace/simulator/data/incidents/bad_config_push-42 && echo "byte identical"
```

### Observability, from a real run

With the stack up, a completed investigation produces a trace, metrics and logs. These
figures come from an actual run against `site_power_failure-42`, not from a design document:

```bash
# The span tree. One investigation, seven agent steps, their tool and model calls.
curl -s "http://localhost:16686/api/traces?service=nettrace-worker&limit=1" | jq '
  .data[0].spans | group_by(.operationName) | map({(.[0].operationName): length}) | add'
# => { "agent_step": 7, "investigation": 1, "llm_call": 7, "tool_call": 4 }

# Agent metrics live in the worker's registry.
curl -s http://localhost:9100/metrics | grep '^nettrace_agent_steps_total'
# => nettrace_agent_steps_total{agent="triage",status="ok"} 1.0   ... (seven agents)

# Queue depth is read by the API at scrape time, because it belongs to the database.
curl -s http://localhost:8000/metrics | grep '^nettrace_queue_depth'

# Both scrape targets, as Prometheus sees them.
curl -s 'http://localhost:9090/api/v1/targets?state=active' | jq -r '
  .data.activeTargets[] | "\(.labels.job) \(.health)"'
# => nettrace-api up / nettrace-worker up / prometheus up
```

The Grafana dashboard is provisioned from `docker/grafana/dashboards/nettrace.json` and
appears under the **NetTrace** folder at <http://localhost:3000> on first start.

### Evaluation, from a real run

```bash
make eval            # investigate the golden dataset, write eval/results.md
make eval-ablate     # compare handoff budgets, write eval/ablations.md
```

On the deterministic fake provider, at commit `4c36bc1`, 18 cases (6 scenarios x seeds
42/7/101):

| Measure | Result |
|---|---|
| Cause **and** entity correct | 18/18 |
| Wrong cause asserted | 0 |
| Missed real faults | 0 |
| Cause-side context coverage | 100% |
| Impact-side context coverage | 82% |
| Mean tokens per investigation | 13,446 |

**These are not model-accuracy numbers.** The fake provider recognises evidence signatures
rather than reasoning, so this is a regression baseline for the context fabric, the handoff
ranking and the deterministic scorer. A claim about a language model needs
`make eval ARGS="--provider anthropic"`, which has not been run. The full report in
`eval/results.md` says so itself, generated from the provider rather than written by hand.

The two coverage figures are separate on purpose. Cause-side coverage is the root entity and
the chain above it — the entities that could *be* the cause — and a gap there means the answer
was never collectable. Impact-side coverage is the blast radius, where a deliberately bounded
scope shows up as less than 100%.

---

## Architecture

```text
                    ┌──────────────┐
   alarm ──────────▶│   FastAPI    │  POST /investigations (Idempotency-Key)
                    └──────┬───────┘
                           │ enqueue
                    ┌──────▼───────┐
                    │  Postgres    │  job queue · context versions · checkpoints
                    └──────┬───────┘
                           │ SELECT ... FOR UPDATE SKIP LOCKED
                    ┌──────▼───────┐
                    │   Worker     │
                    └──────┬───────┘
                           │
                    ┌──────▼─────────────────────────────┐
                    │          LangGraph                 │
                    │  triage → [alarm │ log │ kpi │     │
                    │            config] → rank → write  │
                    └──────┬─────────────────────────────┘
                           │ ContextPatch (expects parent version N)
                    ┌──────▼───────┐
                    │   Context    │  one shared, versioned investigation state
                    │   Fabric     │
                    └──────┬───────┘
                           │ reads evidence through
                    ┌──────▼───────┐
                    │    Tools     │  alarms · logs · kpis · config · topology · runbooks
                    └──────┬───────┘
                           │ IncidentSource protocol
                    ┌──────▼───────┐
                    │  Simulator   │  ← replaceable by real network data providers
                    └──────────────┘
```

Of this, **the simulator, tool and context-fabric layers exist today**. LangGraph, the
worker's job queue and the investigation API are milestone 3.

## Technology stack

| Component | Technology |
|---|---|
| Language | Python 3.12 |
| API | FastAPI |
| Validation | Pydantic v2 |
| ORM | SQLAlchemy 2 (async) |
| Migrations | Alembic |
| Database | PostgreSQL 16 |
| Agent orchestration | LangGraph |
| LLM provider | Anthropic, plus a deterministic fake |
| Graph topology | NetworkX |
| KPI storage | Parquet (long format) |
| Tracing | OpenTelemetry → Jaeger |
| Metrics | Prometheus → Grafana |
| Containers | Docker Compose |
| CI | GitHub Actions |
| Quality | Ruff, mypy (strict), pytest, Hypothesis |

## Project structure

```text
nettrace/
├── api/              FastAPI app and routes          (healthz only so far)
├── db/               models, async session, Alembic
├── runtime/          worker                          (placeholder, see above)
├── simulator/        topology, scenarios, generator, noise, runbooks
└── tools/            async evidence retrieval over the IncidentSource protocol
docker/               compose stack, prometheus and grafana provisioning
tests/
├── unit/             simulator, topology, noise, config
└── component/        tool layer and API against generated incidents
```

---

## The network simulator

### Topology

A fixed four-layer dependency tree, plus sibling adjacency between sites:

```text
core:CORE-01..03  ──carries──▶  link:LINK-001..010  ──serves──▶  site:BLR-001..020  ──hosts──▶  cell:BLR-0011..0203
```

3 cores · 10 transport links · 20 sites · 60 cells · 2 sites per link · 3 cells per site.

`build_topology()` takes **no seed and is a pure function**. A real network does not rewire
itself between incidents, so holding the structure constant keeps ground truth comparable
across scenarios and seeds. Randomness enters at the scenario layer only.

Cell identifiers embed their site: `cell:BLR-0142` belongs to `site:BLR-014`, so resolving a
parent is a string operation with no graph access and no lookup table.

### Fault scenarios

| Scenario | Root cause | Root entity | What it tests |
|---|---|---|---|
| `bad_config_push` | `bad_config_push` | site | Root entity differs from the loudest alarm |
| `link_flapping` | `link_flapping` | link | A pattern across time, not a threshold breach |
| `site_power_failure` | `site_power_failure` | site | Attribution when everything fails at once |
| `capacity_overload` | `capacity_overload` | cell | A *limit*, not a fault — nothing is broken |
| `expired_certificate` | `expired_certificate` | core | Cause and symptom two layers apart |
| `noise_only` | `no_actionable_root_cause` | *none* | Not inventing a cause when there isn't one |

`noise_only` is the one that matters most. A model asked "what is the root cause?" will tend
to produce one. An investigator that scores well on five fault scenarios but invents a cause
on the sixth is not trustworthy, because in production most alarms are not incidents.

### How generation works

```text
baseline KPIs  →  scenario deltas  →  noise deltas  →  gap suppression  →  files
 (pure fn of      (the real fault)    (never touches     (drops records)
  entity/metric/                       the blast
  timestamp)                           radius)
```

Determinism is enforced in the generator rather than trusted to each scenario:

- the healthy baseline is a **pure function** of `(entity, metric, timestamp)` — no RNG
  stream, so overriding one sample cannot shift another;
- scenario deltas are applied **by sample key**, never by position;
- noise draws from a **separately seeded RNG**, so adding or removing it cannot change a
  scenario value;
- records are sorted before writing, and JSON keys are sorted.

Timestamps come from a fixed anchor plus a seed-derived offset. Nothing reads the wall
clock.

### Noise

Every incident, including `noise_only`, ships with: five unrelated alarms, twelve unrelated
log lines, **exactly one** innocent configuration change within ten minutes of the fault on
an unrelated entity, harmless KPI fluctuation on six cells, and a KPI collection gap (plus
sometimes a log gap).

The hard guarantee is that **noise never changes the ground truth**, and it is asserted
directly rather than intended: generating with and without noise produces byte-identical
`truth.json`, and every KPI sample inside the blast radius is unchanged.

Noise avoids the fault's blast radius *and its ancestors*. A stray alarm on the parent link
of a failed site would not be incidental — it would point at a different root cause and make
the label wrong.

Gaps are deliberately scoped away from the decisive evidence. A gap over the proof would
make an incident unsolvable rather than merely hard, and the ground truth would no longer be
derivable from the data shipped.

### Generated files

`nettrace/simulator/data/incidents/<scenario>-<seed>/`

| File | Contents |
|---|---|
| `alarms.jsonl` | Fault-management alarms, sorted by time raised |
| `logs.jsonl` | Network-function log records |
| `kpis.parquet` | KPI samples, long format: `timestamp, entity, metric, value` |
| `config_changes.jsonl` | Configuration-change audit trail |
| `topology.json` | The network graph with node attributes |
| `truth.json` | Ground truth — **never read by agents** |

KPIs are long format rather than wide because cells, sites, links and cores report different
metric sets; a wide layout would be mostly empty columns.

`truth.json` holds the root cause type, root entity and incident start, plus
`relevant_entities` for the harness's entity-coverage metric and `trigger_alarm_id` so the
demo harness knows which alarm to open an investigation from. It is read by the evaluation
harness, never by an agent.

---

## The context fabric

One investigation has exactly one context. Agents never construct or replace it.

### What a context holds

| Field | Purpose |
|---|---|
| `evidence` | Observations, keyed by identifier so duplicates merge |
| `archived_evidence` | Compacted evidence: out of handoffs, still traceable |
| `hypotheses` | Candidate explanations with supporting and contradicting evidence |
| `open_questions` / `closed_questions` | What the investigation knows it does not know |
| `scope_entities` | Entities under investigation; triage sets it, analysts widen it |
| `remaining_token_budget` | Decremented by each patch |
| `status`, `round_number` | Lifecycle, capped at three rounds in milestone 3 |

### Evidence identifiers are stable by construction

An identifier is `sha1(source | key | window_start | window_end)`, so the *same observation*
normalized twice produces the same identifier and merges. Without that, every count resting
on evidence — supporting evidence, recall, precision — is inflated by however many agents
happened to read the same record.

For an alarm the window is the moment it was **raised**, deliberately excluding `cleared_at`.
A flapping link's alarm gets normalized while standing and again once it clears; if the clear
time were part of the identity, one alarm would become two pieces of evidence. For a KPI
finding the window *is* part of what it asserts, so it is included.

When the same observation arrives twice, the more confident reading wins and ties keep the
record already present. Patches apply in version order, so "which arrived first" is a fixed
fact rather than a race.

### Normalization is Python, not model work

Coercing a timestamp to UTC, resolving `BLR-0142` to `cell:BLR-0142`, assigning a
source-reliability confidence — all rule-following tasks with one right answer. The source
reliability ordering is explicit and testable:

```text
topology 0.99 > config_change 0.95 > alarm 0.90 > kpi 0.85 > log 0.75
```

A configuration change's confidence reflects only that the audit trail is reliable — that the
change really was applied then. Whether it *caused* the incident is a scoring question, where
temporal correlation and topology can be weighed and audited. Folding that judgement into the
evidence confidence would bury it.

### Inspecting a context

```bash
make context-demo                                   # build a worked investigation
make context-history ID=<investigation>              # the version history
make context-show    ID=<investigation> V=2          # the context as it was at version 2
make context-patch   ID=<investigation> V=2          # the patch that produced version 2
make context-diff    ID=<investigation> FROM=0 TO=4  # what changed
make context-handoff ID=<investigation> ENTITY=cell:BLR-0042
```

Time travel is the useful one: `context-show V=2` reconstructs exactly what the agent at
version 3 was looking at.

---

## Design decisions

### Why the LLM does not do arithmetic

Deterministic Python handles evidence collection, timestamp normalization, entity
resolution, deduplication, KPI statistics, configuration comparison, gap detection and
root-cause scoring. The model is reserved for interpreting ambiguous evidence, generating
hypotheses and writing the final explanation.

Asking a model to average forty numbers is slower, more expensive and less reliable than
asking pandas — and a confident wrong average propagates into a conclusion with no audit
trail. `nettrace/tools/kpis.py` is where that line is drawn.

### Why missing data raises instead of returning empty

An investigation that silently read zero alarms because a file was absent would reach a
confident conclusion from no evidence at all. `MissingDataFileError` forces the absence to
reach the caller, where it can be recorded as missing evidence.

### Why the tool layer exists at all

Agents never open files; they go through the `IncidentSource` protocol. Swapping the
simulator for real fault-management, log and performance-management systems means
implementing that protocol — no agent, prompt or context logic changes.

Its methods take entity and time filters even though the file-backed implementation applies
them in process, because a production source must push predicates down to the server rather
than fetching a day of alarms and discarding most of them.

### Why context patches instead of messages

An agent reads a context at version N and returns a *patch* declaring `parent_version = N`.
It never returns a context. Two reasons:

**One shared state.** If agents returned contexts, four analysts running in parallel would
each return a full context built from what *they* saw, and the last writer would silently
erase the other three. A patch describes only what that agent learned, so contributions
compose instead of competing.

**Conflicts become visible.** A patch carries the version it was built against. If the head
has moved on, the patch is rejected rather than applied to a context it was never reasoned
about, and the caller rebases and retries. `make context-demo` demonstrates the rejection.

Three overlapping layers enforce it. The patch declares its parent and `apply_patch` refuses
any other version; the service takes a row lock on the investigation before reading the head,
so concurrent writers serialise; and `context_versions` has a composite primary key on
`(investigation_id, version)`. The third layer is the one that actually holds — the first two
exist so the failure is a clean, explainable rejection rather than a driver error.

### How handoff views work

An agent must not be handed the whole investigation. Each task gets a view: evidence ranked
for *that* task, trimmed to *that* agent's budget.

Ranking is a deterministic weighted sum with published weights — entity relevance 0.45,
confidence 0.30, recency 0.15, source preference 0.10 — and every ranked item records its
factors, so a surprising ranking can be explained rather than re-derived. A model deciding
what a model gets to see would be unauditable.

Evidence is filled greedily in score order. An item that does not fit is recorded as excluded
and the fill *continues*, so one large item cannot block several smaller useful ones. The
consequence — a lower-scored item appearing while a higher-scored one is omitted — is
intentional and visible in the exclusion list.

The part that matters for trust is that a view states what it left out.
`HandoffView.exclusion_note()` is written to go into the prompt verbatim, so an agent knows
its view is partial and can open a question instead of assuming the evidence is absent.

### How replay works

Only two things are stored: the genesis snapshot at version 0 and one patch per version
after it. The head is recomputed by folding them, so there is exactly one source of truth
and no possibility of a cached context drifting from the patches meant to produce it.

Replaying from genesis on every read is deliberate at this scale — an investigation
accumulates a couple of dozen patches, so the fold is cheap, and a cache would reintroduce
the one failure mode the design exists to prevent. Snapshot caching is the answer at scale
and would be premature here.

### How compaction keeps its promises

Compaction groups older, low-signal evidence and replaces each group in the *active* set
with one summary. **Nothing is deleted.** Compacted evidence moves to
`archived_evidence` and the summary names every identifier it replaced, so a conclusion
citing compacted evidence still resolves and the final report sees the complete record.

That works because the scarce resource is prompt space, not storage: handoff views rank only
the active set, so archiving reclaims exactly what was scarce. Three categories are never
compacted — evidence cited by a hypothesis, configuration changes and topology facts (one
row can explain a whole incident), and existing summaries.

### How resume works

Three mechanisms, each covering what the others cannot.

**The checkpoint** is LangGraph's, in PostgreSQL, keyed by the investigation id as the thread
id. Resuming means handing the same id back: the graph picks up at the node it stopped on
rather than re-running every agent and producing a second investigation of the same incident.

**The lease** is what makes a crash recoverable. A worker claims a job with
`FOR UPDATE SKIP LOCKED` and holds it by heartbeating; if the process dies the lease lapses
and another worker claims the job and resumes it. The heartbeat is an interlock rather than a
liveness ping - a refused renewal means somebody else already reclaimed the job, and the
investigation is cancelled immediately, because two workers inside one investigation would
each apply patches the other cannot see.

**The context fabric** is the durable artefact. Even if the checkpoint were lost entirely, the
version history in `context_versions` replays to the same head, and the step records in
`agent_steps` say what each agent did. The checkpoint makes resuming cheap; the context makes
it possible.

Verified rather than asserted: `tests/component/test_worker_recovery.py` cancels a worker
mid-investigation, expires its lease, and checks that a second worker finishes the run.

---

## Local development

```bash
make venv          # create the Python 3.12 virtualenv
make install       # install with dev extras
make help          # list every command

make lint          # ruff check
make fmt           # ruff format (writes)
make typecheck     # mypy, strict
make test          # full suite
make test-unit     # unit tests only, no database needed

make scenarios                                   # list available scenarios
make incident SCENARIO=<name> SEED=<n>           # generate one incident

make context-demo                                # worked investigation end to end
make context-history ID=<investigation>          # version history
make context-show ID=<investigation> V=<n>       # a context at any version
make context-diff ID=<investigation> FROM=A TO=B # what changed between versions

make up            # start postgres, api, worker, jaeger, prometheus, grafana
make migrate       # alembic upgrade head
make psql          # psql shell
make logs          # tail stack logs
make down          # stop (keeps the postgres volume)
```

Requires Python 3.12, Docker and GNU Make. On Windows, `make` is available via
`winget install ezwinports.make`.

### How the evaluation works

| Question | Measured by | Why it is separate |
|---|---|---|
| Did it name the right cause and entity? | Label comparison against `truth.json` | Both, because "a bad push somewhere" is not actionable |
| Did it hold the answer at all? | Truth present in the top three ranked hypotheses | A truth ranked second is a ranking problem; a truth absent is an evidence problem |
| Did it abstain when it should have? | Correct abstentions on `noise_only` | A system rewarded for always naming something would learn to guess |
| Did it abstain when it should not have? | Missed real faults | A **safe** failure — never summed with the unsafe one |
| Did it name a cause that is not the truth? | Wrong cause asserted | The **unsafe** failure |
| Could the answer have been found? | Cause-side entity coverage | Distinguishes bad reasoning from missing evidence |
| Was the impact assessed? | Impact-side entity coverage | A gap here is a thinner report, not a wrong one |
| Did it cite things that exist? | Dangling citations, phantom references | Must be zero; a non-zero value is a bug, not a score |
| What did it cost? | Tokens, steps, versions, retries, from the step table | Right-but-five-times-the-budget is not a success |

Grading has **no model in it**. A judge model's mistakes correlate with the system's — both
misread the same ambiguous evidence — so it would inflate exactly the cases worth catching,
and a score that moves when the judge is upgraded cannot detect a regression in what is being
judged.

Ground truth never reaches an agent, and that is enforced by a test rather than by care:
`tests/unit/test_ground_truth_isolation.py` tokenizes every module an agent can reach and
fails if `truth.json` appears in code there. Two further tests prove the guard fires on a real
leak and stays quiet on prose, because a guard whose detection has never been demonstrated is
indistinguishable from one that matches nothing.

### Reliability and observability in one page

| Concern | Mechanism | Where |
|---|---|---|
| Transient provider failure | Exponential backoff with **full jitter**, `Retry-After` honoured up to 30s, retryable/terminal classification | `runtime/retries.py` |
| A tool that hangs | Per-operation timeout returning an `Attempted` **result**, not an exception; the gap becomes `DERIVED` evidence at confidence 0.5 | `runtime/timeouts.py` |
| An investigation that drags | Wall-clock budget checked **between steps**, shrinking each step's timeout to what remains | `runtime/timeouts.py` |
| Too much concurrency | Per-resource semaphores with a **bounded acquire** that raises rather than hangs | `runtime/semaphores.py` |
| Too much work | Queue depth cap → `429` with `Retry-After`, counted by reason | `runtime/queue.py` |
| A dead worker | Expiring lease, heartbeat interlock, resume from the LangGraph checkpoint | `runtime/worker.py` |
| "What is it doing?" | `investigation → agent_step → tool_call / llm_call` spans | `telemetry/tracing.py` |
| "How is it doing?" | Private Prometheus registry, low-cardinality labels, one `record_step` entry point | `telemetry/metrics.py` |
| "Why did that happen?" | JSON logs carrying `trace_id`, `investigation_id`, `context_version`, `agent` | `telemetry/logging.py` |

Each one is exercised by a chaos test in `tests/component/test_chaos.py` that injects the
failure into a real investigation and asserts on what the investigation **concluded and
recorded** — not on which function was called.

### Service endpoints

| Service | URL |
|---|---|
| API | <http://localhost:8000> (`/healthz`, `/docs`) |
| Jaeger | <http://localhost:16686> |
| Prometheus | <http://localhost:9090> |
| Grafana | <http://localhost:3000> (admin/admin) |
| Postgres | `localhost:5432` |

### Inspecting an incident by hand

Everything is plain JSONL, JSON and Parquet — no tooling required to check a claim:

```bash
cd nettrace/simulator/data/incidents/bad_config_push-42
cat truth.json
jq -r '"\(.raised_at) \(.severity) \(.entity) \(.alarm_type)"' alarms.jsonl
python -c "import pandas; print(pandas.read_parquet('kpis.parquet').head())"
```

Debugging never requires asking a model what happened.

---

## Known limitations

- **The published numbers are fake-provider numbers.** They measure the deterministic
  machinery, not a language model. No real-provider run has been made, so no claim about
  model accuracy appears anywhere in this repository.
- **The dataset is 18 cases.** Enough to catch a regression, not enough to be a
  statistically meaningful accuracy estimate — and the scenarios are the six this simulator
  knows how to generate, so it cannot say anything about a fault it has never seen.
- **The ablation covers one mechanism.** The handoff budget, because that is the lever the
  handoff ranking exists to serve. Compaction, the scoring weights and the round cap are
  argued for in prose and not yet measured.
- **The fake investigator recognises signatures rather than reasoning.** It would be defeated
  by a scenario it has no rule for, and says nothing about how a real model performs.
- **The event stream polls.** Up to one second of latency per step and one query per
  connected client. A LISTEN/NOTIFY push would remove both at the cost of a second mechanism
  to keep correct.
- **Token counts in handoff views are estimated**, at four characters per token with a 10%
  safety margin held back. Real tokenization is provider-specific and, for Anthropic,
  needs an API round trip — not something a handoff can afford per evidence item. Milestone
  3 can swap in the real counter behind the same interface.
- **Compaction grows stored context rather than shrinking it.** Archiving trades storage for
  prompt space on purpose, since prompt space is the scarce resource, but an investigation
  that ran for days would accumulate an archive nothing prunes.
- **Replay recomputes the head from genesis on every read.** Correct and cheap at a couple
  of dozen patches per investigation; it would need snapshot caching at a different scale.
- **Each process keeps its own metrics registry.** Prometheus scrapes the API and the
  worker separately, labelled by `component`. Scaling past one worker is a service-discovery
  problem; aggregating registries inside the application would mean inventing numbers.
- **The wall-clock budget is checked between agent steps**, so one step can overrun it by up
  to its own timeout. Enforcing it from outside would cancel an investigation mid-patch and
  tell an operator nothing about where the time went.
- **No Prometheus alerting rules.** The dashboard charts the signals an alert would fire on -
  queue growth, failure rate, timeouts, capacity rejections - but nothing fires.
- **Token counts reported in metrics are the estimates the handoff produced**, not provider
  figures, for the same reason the handoff estimates them.
- **All 20 sites share the `BLR` prefix.** A single metro region keeps cell identifiers
  unambiguous (a cell code is always a site code plus one digit) at the cost of geographic
  variety.
- **Parquet is compared by logical content, not bytes**, in the determinism tests. pyarrow
  writes library metadata into the footer that this project does not control. In practice
  the files have proven byte-identical locally, but the test asserts the guarantee the code
  can actually make.
- **Site adjacency is a ring**, which is a simplification of real geographic neighbour
  relations.
- **The initial Git history was reconstructed**; see `docs/engineering-decisions.md`.

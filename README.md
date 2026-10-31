# NetTrace

Agentic network-incident investigator: a team of specialized LLM agents investigates
simulated telecom network incidents against a shared, versioned investigation context, and
every conclusion traces back to evidence.

> **NetTrace uses simulated network data. It is an engineering prototype for demonstrating
> agentic incident investigation, not a production telecom network monitoring system.**

---

## Project status

NetTrace is built milestone by milestone. **Milestone 1 is complete; milestones 2–5 have
not been started.** This README documents what exists and marks what does not, because a
README that describes planned features in the present tense is a bug report waiting to
happen.

| # | Milestone | Status |
|---|---|---|
| 1 | Project skeleton and network simulator | **Complete** |
| 2 | Versioned investigation context fabric | Not started |
| 3 | Agents, worker and API | Not started |
| 4 | Reliability and observability | Not started |
| 5 | Context quality evaluation | Not started |

What that means concretely today:

- The simulator, topology, six fault scenarios, noise injection and the async tool layer
  **work and are tested**.
- Postgres, Alembic, Docker Compose, Jaeger, Prometheus and Grafana **start and are
  wired up**; the API currently serves only `/healthz`.
- The worker container **is a labelled placeholder**. It connects to Postgres and
  heartbeats; the job queue arrives in milestone 3.
- There are **no agents, no LLM calls, no context fabric, no evaluation numbers yet**.
  Sections below describing those are marked as design intent, not shipped behaviour.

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

### Not yet available

- **Jaeger trace of an investigation** — milestone 4. The Jaeger UI starts at
  <http://localhost:16686> but nothing emits spans yet.
- **Evaluation results table** — milestone 5. `eval/results.md` does not exist, and no
  accuracy numbers are quoted anywhere in this repository until it is produced by a real
  run.
- **Prometheus metrics** — milestone 4. The `nettrace-api` scrape target is configured and
  currently reports `down`, which is accurate: `/metrics` is not implemented.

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

Of this, **the simulator and tool layers exist today**. Everything from the context fabric
upwards is milestone 2 and beyond.

## Technology stack

| Component | Technology |
|---|---|
| Language | Python 3.12 |
| API | FastAPI |
| Validation | Pydantic v2 |
| ORM | SQLAlchemy 2 (async) |
| Migrations | Alembic |
| Database | PostgreSQL 16 |
| Agent orchestration | LangGraph *(milestone 3)* |
| LLM provider | Anthropic, plus a deterministic fake *(milestone 3)* |
| Graph topology | NetworkX |
| KPI storage | Parquet (long format) |
| Tracing | OpenTelemetry → Jaeger *(milestone 4)* |
| Metrics | Prometheus → Grafana *(milestone 4)* |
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
`relevant_entities` for milestone 5's evidence-recall metric and `trigger_alarm_id` so the
demo harness knows which alarm to open an investigation from. It is read by the evaluation
harness, never by an agent.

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

### Why context patches instead of messages *(design intent — milestone 2)*

Agents will return `ContextPatch` objects against an expected parent version rather than
rewriting the whole context, so that one shared investigation state exists and optimistic
concurrency rejects conflicting updates instead of silently losing them. Not yet built.

### How handoff views, resume and evaluation will work

Described in the project specification; **not implemented**. Those sections will be written
here when the code exists, with measured numbers rather than projections.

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

make up            # start postgres, api, worker, jaeger, prometheus, grafana
make migrate       # alembic upgrade head
make psql          # psql shell
make logs          # tail stack logs
make down          # stop (keeps the postgres volume)
```

Requires Python 3.12, Docker and GNU Make. On Windows, `make` is available via
`winget install ezwinports.make`.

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

- **The worker does no work.** It is a labelled placeholder until milestone 3.
- **No agents, no LLM integration, no context fabric, no evaluation.** Milestones 2–5.
- **`/metrics` is not implemented**, so the Prometheus scrape target reports down.
- **No Grafana dashboard JSON yet** — the provisioning directory is in place and empty.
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

# NetTrace developer commands.
#
# The venv layout differs between Windows (.venv/Scripts) and POSIX (.venv/bin), and CI
# runs without a venv at all, so the interpreter is resolved once here instead of being
# hardcoded into every target.
ifeq ($(OS),Windows_NT)
  VENV_PY := .venv/Scripts/python.exe
else
  VENV_PY := .venv/bin/python
endif
PY := $(if $(wildcard $(VENV_PY)),$(VENV_PY),python)

COMPOSE := docker compose -f docker/docker-compose.yml
SEED    ?= 42

.DEFAULT_GOAL := help
.PHONY: help venv install lint fmt fmt-check typecheck test test-unit incident scenarios         eval eval-ablate \
        up down logs migrate revision psql api worker worker-stop worker-start clean

help: ## Show available commands
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n",$$1,$$2}'

# --- environment ----------------------------------------------------------
venv: ## Create the 3.12 virtualenv
	py -3.12 -m venv .venv || python3.12 -m venv .venv

install: ## Install the project with dev extras
	$(PY) -m pip install -e ".[dev]"

# --- quality gates --------------------------------------------------------
lint: ## Ruff lint
	$(PY) -m ruff check nettrace tests

fmt: ## Ruff format (writes)
	$(PY) -m ruff format nettrace tests

fmt-check: ## Ruff format check (CI)
	$(PY) -m ruff format --check nettrace tests

typecheck: ## mypy strict
	$(PY) -m mypy nettrace

test: ## Full test suite
	$(PY) -m pytest -q

test-unit: ## Unit tests only (no database required)
	$(PY) -m pytest -q tests/unit

# --- simulator ------------------------------------------------------------
incident: ## Generate one incident: make incident SCENARIO=<name> SEED=<n>
	@test -n "$(SCENARIO)" || { echo "SCENARIO is required, e.g. make incident SCENARIO=bad_config_push SEED=42"; exit 2; }
	$(PY) -m nettrace.simulator.cli generate --scenario $(SCENARIO) --seed $(SEED)

scenarios: ## List available scenarios
	$(PY) -m nettrace.simulator.cli list

# --- evaluation -----------------------------------------------------------
eval: ## Investigate the golden dataset and write eval/results.md
	$(PY) -m nettrace.eval run $(ARGS)

eval-ablate: ## Compare handoff budgets and write eval/ablations.md
	$(PY) -m nettrace.eval ablate $(ARGS)

# --- context fabric -------------------------------------------------------
context-demo: ## Build a worked investigation and walk its version history
	$(PY) -m nettrace.context.cli demo

context-show: ## Print a context: make context-show ID=<investigation> [V=<version>]
	@test -n "$(ID)" || { echo "ID is required"; exit 2; }
	$(PY) -m nettrace.context.cli show --investigation $(ID) $(if $(V),--version $(V),)

context-history: ## List the version history: make context-history ID=<investigation>
	@test -n "$(ID)" || { echo "ID is required"; exit 2; }
	$(PY) -m nettrace.context.cli history --investigation $(ID)

context-patch: ## Print one patch: make context-patch ID=<investigation> V=<version>
	@test -n "$(ID)" || { echo "ID is required"; exit 2; }
	@test -n "$(V)" || { echo "V is required"; exit 2; }
	$(PY) -m nettrace.context.cli patch --investigation $(ID) --version $(V)

context-diff: ## Diff two versions: make context-diff ID=<investigation> FROM=A TO=B
	@test -n "$(ID)" || { echo "ID is required"; exit 2; }
	$(PY) -m nettrace.context.cli diff --investigation $(ID) --from $(FROM) --to $(TO)

context-handoff: ## Preview a handoff: make context-handoff ID=<investigation> ENTITY=<entity>
	@test -n "$(ID)" || { echo "ID is required"; exit 2; }
	@test -n "$(ENTITY)" || { echo "ENTITY is required"; exit 2; }
	$(PY) -m nettrace.context.cli handoff --investigation $(ID) --entity $(ENTITY)

# --- infrastructure -------------------------------------------------------
up: ## Start the full stack
	$(COMPOSE) up -d --build

down: ## Stop the stack (keeps the postgres volume)
	$(COMPOSE) down

logs: ## Tail stack logs
	$(COMPOSE) logs -f --tail=100

migrate: ## Apply migrations inside the api container
	$(COMPOSE) exec api alembic upgrade head

revision: ## Autogenerate a migration: make revision M="message"
	@test -n "$(M)" || { echo 'M is required, e.g. make revision M="add context versions"'; exit 2; }
	$(COMPOSE) exec api alembic revision --autogenerate -m "$(M)"

worker-stop: ## Stop the worker container (the recovery tests want the queue to themselves)
	$(COMPOSE) stop worker

worker-start: ## Start the worker container again
	$(COMPOSE) start worker

psql: ## Open a psql shell
	$(COMPOSE) exec postgres psql -U nettrace -d nettrace

api: ## Run the API locally against a containerised database
	$(PY) -m uvicorn nettrace.api.app:app --reload --port 8000

worker: ## Run the worker locally
	$(PY) -m nettrace.runtime.worker

clean: ## Remove caches and generated incident data
	rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis
	rm -rf nettrace/simulator/data/incidents

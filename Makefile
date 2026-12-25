# One entry point for everything. `make help` lists the targets.
.DEFAULT_GOAL := help
LAB := uv run lab
S ?= bad-release

.PHONY: help setup up load status drill drills publish page rules test lint containers containers-down

help: ## Show this list
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  make %-16s %s\n", $$1, $$2}'

setup: ## Install the Python dependencies into .venv
	uv sync

up: ## Start the service and its platform as local processes (needs only Python)
	$(LAB) up

load: ## Send steady traffic to a running lab
	$(LAB) load

status: ## Processes, traffic split and firing alerts of a running lab
	$(LAB) status

drill: ## Run one failure drill and record it, e.g. make drill S=database-lock
	$(LAB) drill $(S)

drills: ## Run all five drills, then rebuild the incident page data
	$(LAB) drills
	$(LAB) publish

publish: ## Rebuild the incident page data from runs/
	$(LAB) publish

page: ## Serve the incident page on http://127.0.0.1:47140
	$(LAB) page

rules: ## Generate the Prometheus rules from slo/slos.yaml
	$(LAB) rules

test: ## Unit and integration tests with coverage (fails under 80%)
	uv run pytest --cov --cov-report=term-missing -m "not drill"

lint: ## Lint, formatting and generated files up to date
	uv run ruff check .
	uv run ruff format --check .
	$(LAB) rules --check

containers: ## The same service in containers with PostgreSQL, Prometheus, Grafana and Jaeger
	docker compose -f deploy/compose.yaml up --build

containers-down: ## Stop the containers and remove their volumes
	docker compose -f deploy/compose.yaml down --volumes

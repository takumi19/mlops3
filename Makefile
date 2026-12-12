DOCKER ?= docker
COMPOSE_EXTRA ?=
COMPOSE = $(DOCKER) compose -f compose.yaml $(COMPOSE_EXTRA)
CONFIG ?= baseline
CONCURRENCY ?= 4
ATTEMPTS ?= 2
CASES ?= data/cases_eval.jsonl
export CONFIG

TEST_PROJECT ?= nimbus-hw3-test
TEST_COMPOSE = $(DOCKER) compose -f compose.yaml -f compose.test.yaml -p $(TEST_PROJECT) --profile test
TEST_HTTP = NIMBUS_URL=http://127.0.0.1:8034 NIMBUS_PORT=8034

.PHONY: env up health seed test eval load down clean prefetch release switch
env:
	python3 tools/init_env.py

up: prefetch
	$(COMPOSE) --profile gpu up -d --build
	python3 tools/wait_ready.py --llm
	$(COMPOSE) exec -T agent python -m nimbus.maintenance --if-empty
	python3 -m nimbus.cli seed
	$(MAKE) health

prefetch: env
	$(COMPOSE) --profile download run --rm prefetch

health:
	python3 -m nimbus.cli health
	python3 -c 'import json, os, urllib.request as u; print("Jaeger OK, services", json.load(u.urlopen("http://127.0.0.1:" + os.getenv("JAEGER_PORT", "16693") + "/api/services", timeout=4))["data"] or [])'

seed:
	$(COMPOSE) exec -T agent python -m nimbus.maintenance
	python3 -m nimbus.cli seed

test: env
	$(TEST_COMPOSE) build agent
	$(TEST_COMPOSE) up -d db domain jaeger fake agent
	$(TEST_HTTP) NIMBUS_READY_TIMEOUT="$${NIMBUS_READY_TIMEOUT:-90}" python3 tools/wait_ready.py --llm
	$(TEST_COMPOSE) exec -T agent python -m nimbus.maintenance
	$(TEST_HTTP) python3 -m nimbus.cli seed
	$(TEST_COMPOSE) exec -T agent python -m pytest -q
	$(TEST_HTTP) python3 -m nimbus.bench smoke

eval: switch
	NIMBUS_RESTART_CMD='$(COMPOSE) restart agent' python3 -m nimbus.bench eval --config $(CONFIG) --attempts $(ATTEMPTS) --cases $(CASES)

load: switch
	python3 -m nimbus.bench load --config $(CONFIG) --concurrency $(CONCURRENCY)

switch: env
	$(COMPOSE) up -d --no-deps agent

release: test
	@echo 'For GPU release evidence run make eval for both configurations and make load at 1, 4 and 8.'

down: env
	$(COMPOSE) --profile gpu --profile test down
	$(TEST_COMPOSE) down

clean: env
	$(COMPOSE) --profile gpu --profile test down --volumes
	$(TEST_COMPOSE) down --volumes

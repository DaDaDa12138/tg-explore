SHELL := /bin/bash
VENV := .venv
PY := $(VENV)/bin/python
UV := $(VENV)/bin/uv
PNPM := pnpm
SCRATCH := $(CURDIR)/.tmp/pytest
TEST_LOCK := $(CURDIR)/.tmp/pytest.lock
RESOURCE := $(PY) scripts/dev/resource_gate.py

.PHONY: help install lock dev-api dev-web build test test-api test-web lint check check-light resource-check ci gen-api-check hooks audit docker-build docker-up docker-down clean

help:
	@echo "make install      创建虚拟环境并安装后端/前端依赖"
	@echo "make dev-api      启动后端 (http://127.0.0.1:8000)"
	@echo "make dev-web      启动前端开发服务器 (http://127.0.0.1:5173)"
	@echo "make lock         重新解析依赖并生成 uv.lock / requirements.lock"
	@echo "make build        构建前端静态资源"
	@echo "make test         运行后端与前端测试"
	@echo "make gen-api-check 校验 openapi.json 与 types.gen.ts 无漂移（CI 用）"
	@echo "make lint         运行后端 ruff + 前端 eslint + tsc 类型检查"
	@echo "make check        lint + test（提交前跑这个）"
	@echo "make ci           check + 前端生产构建（GitHub CI；本地需 TGCOPY_LOCAL_HEAVY=1）"
	@echo "make check-light  无 pytest 的 secret/whitespace 检查（低资源 pre-push）"
	@echo "make hooks        启用仓库内的 Git 钩子（.githooks/pre-push）"
	@echo "make audit        只读审计：数据库不变量 + 日志（scripts/audit.py）"
	@echo "make docker-build 构建镜像"
	@echo "make docker-up    启动容器 (docker compose up -d)"

install:
	python3 -m venv $(VENV)
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev]"
	cd frontend && $(PNPM) install

# The image installs requirements.lock, so this is what pins production.
# uv.lock is the source of truth; requirements.lock is its pip-readable export.
lock:
	$(UV) lock
	$(UV) export --frozen --no-dev --no-emit-project --no-hashes -o requirements.lock

dev-api:
	$(PY) -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

dev-web:
	cd frontend && $(PNPM) dev

build:
	$(RESOURCE) --mode frontend --scratch $(SCRATCH)
	cd frontend && $(PNPM) build

lint:
	$(RESOURCE) --mode lint --scratch $(SCRATCH)
	$(PY) -m ruff check backend/app backend/tests
	cd frontend && $(PNPM) lint
	cd frontend && $(PNPM) exec tsc --noEmit

test-api:
	$(RESOURCE) --mode test --scratch $(SCRATCH)
	@mkdir -p $(CURDIR)/.tmp
	@flock -n -E 75 $(TEST_LOCK) env TMPDIR=$(CURDIR)/.tmp $(PY) -m pytest -q --basetemp=$(SCRATCH)

test-web:
	$(RESOURCE) --mode frontend --scratch $(SCRATCH)
	cd frontend && $(PNPM) test

test: test-api test-web

check: lint test

# Cheap, no-pytest checks allowed below the memory reserve. The remote CI
# remains the required quality gate for the pushed tree.
check-light:
	$(PY) scripts/dev/secret_scan.py --diff origin/main...HEAD
	git diff --check

resource-check:
	$(RESOURCE) --mode pre-push --scratch $(SCRATCH)

# Same gate as .github/workflows/ci.yml. The pre-push hook runs this only
# when TGCOPY_LOCAL_HEAVY=1 and the resource gate admits it.
ci: check build

# Regenerating must be a no-op; this is the contract drift gate. Keep it in CI
# rather than pre-push so a local review does not rewrite tracked files.
gen-api-check:
	cd frontend && $(PNPM) gen:api
	git diff --exit-code frontend/openapi.json frontend/src/types.gen.ts

hooks:
	git config core.hooksPath .githooks
	@echo "已启用 .githooks/pre-push；临时跳过用 git push --no-verify"

audit:
	$(PY) scripts/audit.py --data ./data

docker-build:
	docker build -t tg-copy:latest .

docker-up:
	docker compose up -d --build

docker-down:
	docker compose down

clean:
	rm -rf frontend/dist .pytest_cache .tmp

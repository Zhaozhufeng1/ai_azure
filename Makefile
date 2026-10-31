# IGM Pilot 1 — developer convenience targets
# Usage: make <target>

SHELL := /bin/bash
REGISTRY ?= crigmpilot.azurecr.io
TAG ?= latest
FRONTEND_STORAGE ?= stigmpilotweb
BACKEND := backend
AGENTS := supervisor specialist_hr specialist_research

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
.PHONY: install
install: ## Install shared lib + all backend deps (into current venv)
	pip install -e $(BACKEND)/shared
	for a in $(AGENTS); do pip install -r $(BACKEND)/agents/$$a/requirements.txt; done
	pip install -r $(BACKEND)/mcp_server/requirements.txt
	pip install -r $(BACKEND)/ingestion/requirements.txt

.PHONY: frontend-install
frontend-install: ## Install frontend deps
	cd frontend && npm install

# ---------------------------------------------------------------------------
# Quality
# ---------------------------------------------------------------------------
.PHONY: compile
compile: ## Byte-compile all Python (syntax check)
	python3 -m py_compile $$(find $(BACKEND) -name '*.py')

.PHONY: fmt
fmt: ## Format Terraform
	terraform -chdir=infra fmt -recursive

.PHONY: tf-validate
tf-validate: ## Validate Terraform
	terraform -chdir=infra init -backend=false
	terraform -chdir=infra validate

.PHONY: frontend-build
frontend-build: ## Type-check + build the SPA
	cd frontend && npm run build

.PHONY: check
check: compile frontend-build tf-validate ## Run all checks

# ---------------------------------------------------------------------------
# Run locally
# ---------------------------------------------------------------------------
.PHONY: up
up: ## Start backend (agents + MCP) via docker compose
	docker compose up --build

.PHONY: down
down: ## Stop local stack
	docker compose down

.PHONY: dev-frontend
dev-frontend: ## Run the Vite dev server
	cd frontend && npm run dev

.PHONY: ingest
ingest: ## Create index + load HR sample docs
	cd $(BACKEND)/ingestion && python ingest.py --all

# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
.PHONY: images
images: ## Build all backend container images
	docker build -f $(BACKEND)/mcp_server/Dockerfile -t $(REGISTRY)/igmpilot-mcp:$(TAG) $(BACKEND)
	for a in $(AGENTS); do \
		name=$$(echo $$a | tr '_' '-'); \
		docker build -f $(BACKEND)/agents/$$a/Dockerfile -t $(REGISTRY)/igmpilot-$$name:$(TAG) $(BACKEND); \
	done
	docker build -t $(REGISTRY)/igmpilot-frontend:$(TAG) frontend

.PHONY: push
push: ## Push all images to the registry
	docker push $(REGISTRY)/igmpilot-mcp:$(TAG)
	for a in $(AGENTS); do name=$$(echo $$a | tr '_' '-'); docker push $(REGISTRY)/igmpilot-$$name:$(TAG); done
	docker push $(REGISTRY)/igmpilot-frontend:$(TAG)

# ---------------------------------------------------------------------------
# Infra
# ---------------------------------------------------------------------------
.PHONY: tf-plan
tf-plan: ## terraform plan
	terraform -chdir=infra plan

.PHONY: deploy-frontend
deploy-frontend: frontend-build ## Build the SPA and upload it to the static website ($$web)
	az storage blob upload-batch --account-name $(FRONTEND_STORAGE) --auth-mode login \
		-s frontend/dist -d '$$web' --overwrite

.PHONY: tf-apply
tf-apply: ## terraform apply
	terraform -chdir=infra apply

# IGM Pilot 1 — developer convenience targets
# Usage: make <target>

SHELL := /bin/bash
REGISTRY ?= crigmpilot.azurecr.io
TAG ?= latest
FRONTEND_STORAGE ?= stigmpilotweb
BACKEND := backend
AGENTS := supervisor specialist_hr specialist_research
# Terraform stage (make tf-plan STAGE=staging), all in infra/env/$(STAGE)/:
#   stage.tfvars         platform settings (committed)
#   backend.hcl          where the platform state lives (committed)
#   access.tfvars        access settings (committed)
#   access-backend.hcl   where the access state lives (committed)
#   members.tfvars       people: user object IDs (gitignored; access only)
# Two configurations per stage: the platform (infra/, tf-* targets, also run
# by CI/CD) and access (infra/access, access-* targets, operators only).
STAGE ?= dev
STAGE_DIR := env/$(STAGE)
STAGE_VARS = -var-file=$(STAGE_DIR)/stage.tfvars
ACCESS_VARS = -var-file=../$(STAGE_DIR)/access.tfvars -var-file=../$(STAGE_DIR)/members.tfvars
# One Terraform data directory per stage, .terraform-<stage> (dev too), so a
# stage can never plan against another stage's state. Relative to the
# configuration: infra/.terraform-<stage> and infra/access/.terraform-<stage>.
# Exported for every target that runs terraform, including make ingest.
# Running terraform by hand: export TF_DATA_DIR=.terraform-<stage> first.
export TF_DATA_DIR := .terraform-$(STAGE)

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
	pip install -e $(BACKEND)/kill_switch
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
up: ## Start backend (agents + MCP) and the SPA via docker compose
	docker compose up --build

.PHONY: down
down: ## Stop local stack
	docker compose down

.PHONY: dev-frontend
dev-frontend: ## Run the Vite dev server
	cd frontend && npm run dev

.PHONY: ingest
# Settings default to the deployed values (terraform outputs); anything already
# set in the environment wins. Runs as your `az login` user (needs the
# ingestion_* roles from infra/modules/identity).
TF_OUT = terraform -chdir=$(CURDIR)/infra output -raw

ingest: ## Create index + load HR sample docs (settings from terraform outputs)
	cd $(BACKEND)/ingestion && \
	python -m pip install -q -r requirements.txt && \
	SEARCH_ENDPOINT="$${SEARCH_ENDPOINT:-$$($(TF_OUT) search_endpoint 2>/dev/null)}" \
	APIM_BASE_URL="$${APIM_BASE_URL:-$$($(TF_OUT) apim_gateway_url 2>/dev/null)}" \
	STORAGE_DOCS_ENDPOINT="$${STORAGE_DOCS_ENDPOINT:-$$($(TF_OUT) storage_docs_primary_blob_endpoint 2>/dev/null)}" \
	DOCUMENT_GROUP_IDS="$${DOCUMENT_GROUP_IDS:-$$($(TF_OUT) document_group_ids 2>/dev/null)}" \
	python ingest.py --all

# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
# Image repositories match the image variables in infra/variables.tf:
#   <service>:<Dockerfile under backend/>:<repository>:<container app suffix>
SERVICES := \
	supervisor:agents/supervisor/Dockerfile:agents/supervisor:supervisor \
	hr:agents/specialist_hr/Dockerfile:agents/hr:hr \
	research:agents/specialist_research/Dockerfile:agents/research:research \
	mcp:mcp_server/Dockerfile:mcp-server:mcp
ACR_NAME ?= crigmpilot
RESOURCE_GROUP ?= rg-igm-architecture-design
NAME_PREFIX ?= igmpilot
# Turn-envelope curator (audit envelope): a scheduled Container Apps job, built
# from its own folder (not backend/). Repository matches curator_image in
# infra/modules/audit_envelope.
CURATOR_DIR = $(BACKEND)/audit_envelope/curator
CURATOR_REPO = audit/turn-curator
CURATOR_JOB = caj-$(NAME_PREFIX)-turn-curator

.PHONY: images
images: ## Build backend images and the curator locally (linux/amd64, as Container Apps runs) + frontend
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker build --platform linux/amd64 -f "$(BACKEND)/$$file" -t "$(REGISTRY)/$$repo:$(TAG)" $(BACKEND); \
	done
	docker build --platform linux/amd64 -t "$(REGISTRY)/$(CURATOR_REPO):$(TAG)" $(CURATOR_DIR)
	docker build -t igmpilot-frontend:$(TAG) frontend

.PHONY: push
push: ## Push locally built backend and curator images to the registry
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker push "$(REGISTRY)/$$repo:$(TAG)"; \
	done
	docker push "$(REGISTRY)/$(CURATOR_REPO):$(TAG)"

.PHONY: acr-build
acr-build: ## Build + push backend and curator images in ACR (no local Docker): tags TAG and git SHA
	sha=$$(git rev-parse --short HEAD); \
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		az acr build --registry $(ACR_NAME) \
			--image "$$repo:$(TAG)" --image "$$repo:$$sha" \
			--file "$(BACKEND)/$$file" $(BACKEND) || exit 1; \
	done; \
	az acr build --registry $(ACR_NAME) \
		--image "$(CURATOR_REPO):$(TAG)" --image "$(CURATOR_REPO):$$sha" \
		$(CURATOR_DIR)

.PHONY: rollout
rollout: ## Roll the container apps and the curator job to REGISTRY/<repo>:TAG
	suffix="r$$(date +%m%d%H%M)"; \
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		az containerapp update -n "ca-$(NAME_PREFIX)-$$app" -g $(RESOURCE_GROUP) \
			--image "$(REGISTRY)/$$repo:$(TAG)" --revision-suffix "$$suffix" \
			--query properties.latestRevisionName -o tsv || exit 1; \
	done; \
	az containerapp job update -n "$(CURATOR_JOB)" -g $(RESOURCE_GROUP) \
		--image "$(REGISTRY)/$(CURATOR_REPO):$(TAG)" --query name -o tsv

.PHONY: min-replicas
min-replicas: ## Keep 1 replica of each specialist (they pull from Service Bus; terraform apply resets to 0)
	for app in hr research; do \
		az containerapp update -n "ca-$(NAME_PREFIX)-$$app" -g $(RESOURCE_GROUP) --min-replicas 1 \
			--query properties.latestRevisionName -o tsv || exit 1; \
	done

# ---------------------------------------------------------------------------
# Infra
# ---------------------------------------------------------------------------
.PHONY: kill-switch-status
kill-switch-status: ## Show engaged kills (APIM named value; needs az login)
	cd $(BACKEND)/kill_switch && python -m igm_kill_switch status

.PHONY: tf-init
tf-init: ## terraform init for STAGE against its remote state (env/<stage>/backend.hcl)
	@test -f infra/$(STAGE_DIR)/backend.hcl || { echo "infra/$(STAGE_DIR)/backend.hcl not found"; exit 1; }
	terraform -chdir=infra init -input=false -backend-config=$(STAGE_DIR)/backend.hcl

.PHONY: tf-plan
tf-plan: ## terraform plan for STAGE (default dev), saved to infra/env/<stage>/<stage>.tfplan
	@test -f infra/$(STAGE_DIR)/stage.tfvars || { echo "infra/$(STAGE_DIR)/stage.tfvars not found"; exit 1; }
	terraform -chdir=infra plan $(STAGE_VARS) -out=$(STAGE_DIR)/$(STAGE).tfplan

.PHONY: deploy-frontend
deploy-frontend: frontend-build ## Build the SPA and upload it to the static website ($$web)
	az storage blob upload-batch --account-name $(FRONTEND_STORAGE) --auth-mode login \
		-s frontend/dist -d '$$web' --overwrite

.PHONY: tf-apply
tf-apply: ## Apply the plan saved by make tf-plan (same STAGE)
	terraform -chdir=infra apply $(STAGE_DIR)/$(STAGE).tfplan

# --- Access configuration (infra/access): operators only, never CI ---
.PHONY: access-init
access-init: ## terraform init of infra/access for STAGE (env/<stage>/access-backend.hcl)
	@test -f infra/$(STAGE_DIR)/access-backend.hcl || { echo "infra/$(STAGE_DIR)/access-backend.hcl not found"; exit 1; }
	terraform -chdir=infra/access init -input=false -backend-config=../$(STAGE_DIR)/access-backend.hcl

.PHONY: access-plan
access-plan: ## Plan who may do what for STAGE, saved to infra/env/<stage>/<stage>-access.tfplan
	@test -f infra/$(STAGE_DIR)/access.tfvars || { echo "infra/$(STAGE_DIR)/access.tfvars not found"; exit 1; }
	@test -f infra/$(STAGE_DIR)/members.tfvars || { \
		echo "infra/$(STAGE_DIR)/members.tfvars not found (copy env/members.tfvars.example)."; \
		echo "Every member list is authoritative: without it the plan removes everyone."; exit 1; }
	@test -n "$$GITHUB_TOKEN" || { \
		echo "GITHUB_TOKEN not set (the GitHub environments and variables):"; \
		echo "  gh auth login && export GITHUB_TOKEN=\$$(gh auth token)"; exit 1; }
	terraform -chdir=infra/access plan $(ACCESS_VARS) -out=../$(STAGE_DIR)/$(STAGE)-access.tfplan

.PHONY: access-apply
access-apply: ## Apply the plan saved by make access-plan (same STAGE)
	terraform -chdir=infra/access apply ../$(STAGE_DIR)/$(STAGE)-access.tfplan

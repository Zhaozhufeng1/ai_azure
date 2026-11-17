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
# Exported for every target that runs terraform, including make ingest_local.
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
	pip install -r $(BACKEND)/ingestion_local/requirements.txt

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
.PHONY: dev-frontend
dev-frontend: ## Run the Vite dev server
	cd frontend && npm run dev

.PHONY: ingest_local
# Settings default to the deployed values (terraform outputs); anything already
# set in the environment wins. Runs as your `az login` user (needs the
# ingestion_* roles from infra/modules/identity).
TF_OUT = terraform -chdir=$(CURDIR)/infra output -raw
# Document ingestion only (backend/ingestion_local): the documents index and the HR
# documents. Long-term memory is the memory job (below), never ingestion.

ingest_local: ## Create the documents index + load HR sample docs (settings from terraform outputs)
	cd $(BACKEND)/ingestion_local && \
	python -m pip install -q -r requirements.txt && \
	SEARCH_ENDPOINT="$${SEARCH_ENDPOINT:-$$($(TF_OUT) search_endpoint 2>/dev/null)}" \
	APIM_BASE_URL="$${APIM_BASE_URL:-$$($(TF_OUT) apim_gateway_url 2>/dev/null)}" \
	STORAGE_DOCS_ENDPOINT="$${STORAGE_DOCS_ENDPOINT:-$$($(TF_OUT) storage_docs_primary_blob_endpoint 2>/dev/null)}" \
	DOCUMENT_GROUP_IDS="$${DOCUMENT_GROUP_IDS:-$$($(TF_OUT) document_group_ids 2>/dev/null)}" \
	python ingest_local.py --all

.PHONY: doc-index
# The definition is igm_shared.doc_index, shared by both ingestion paths
# (backend/ingestion_local, backend/ingest_docs), so neither is needed here.
doc-index: ## Create/update documents indexes (DOC_INDEX="a [b ...]", required; as your az login)
	@test -n "$(strip $(DOC_INDEX))" || { echo 'DOC_INDEX not set (no default): make doc-index DOC_INDEX=<name>'; exit 2; }
	cd $(BACKEND)/shared && \
	SEARCH_ENDPOINT="$${SEARCH_ENDPOINT:-$$($(TF_OUT) search_endpoint 2>/dev/null)}" \
	python -m igm_shared.doc_index $(DOC_INDEX)

# ---------------------------------------------------------------------------
# Long-term memory job (backend/memory_job): a scheduled Container Apps job
# (caj-<prefix>-memory-builder, infra/modules/container_apps) builds users'
# memory. Its index is created by operators, never by the job (whose identity
# may write documents in one index only). No default index names.
# ---------------------------------------------------------------------------
.PHONY: memory-index
memory-index: ## Create/update memory indexes (MEMORY_INDEX_NAME="a [b ...]", required; as your az login)
	@test -n "$(strip $(MEMORY_INDEX_NAME))" || { echo 'MEMORY_INDEX_NAME not set (no default): make memory-index MEMORY_INDEX_NAME="<name> ..."'; exit 2; }
	SEARCH_ENDPOINT="$${SEARCH_ENDPOINT:-$$($(TF_OUT) search_endpoint 2>/dev/null)}" \
	python $(BACKEND)/memory_job/memory_job.py create-index $(MEMORY_INDEX_NAME)

.PHONY: memory-job-run
memory-job-run: ## Start one run of the memory job now (outside its schedule)
	az containerapp job start -n "$(MEMORY_JOB)" -g $(RESOURCE_GROUP) --query name -o tsv

.PHONY: memory-job-status
memory-job-status: ## Show the memory job's last runs
	az containerapp job execution list -n "$(MEMORY_JOB)" -g $(RESOURCE_GROUP) \
		--query "[:5].{name:name, status:properties.status, start:properties.startTime, end:properties.endTime}" -o table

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
# Long-term memory job: built from backend/ (it installs the shared library).
# Repository matches memory_job_image in infra/env/<stage>/stage.tfvars.
MEMORY_JOB_DOCKERFILE = memory_job/Dockerfile
MEMORY_JOB_REPO = jobs/memory-builder
MEMORY_JOB = caj-$(NAME_PREFIX)-memory-builder
# Kill-switch job (automatic containment, infra/modules/kill_switch_automation):
# built from backend/. Repository matches kill_switch_job_image.
KILL_SWITCH_JOB_DOCKERFILE = kill_switch/Dockerfile
KILL_SWITCH_JOB_REPO = jobs/kill-switch
KILL_SWITCH_JOB = caj-$(NAME_PREFIX)-kill-switch

.PHONY: images
images: ## Build backend images, the curator and the memory job locally (linux/amd64, as Container Apps runs) + frontend
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker build --platform linux/amd64 -f "$(BACKEND)/$$file" -t "$(REGISTRY)/$$repo:$(TAG)" $(BACKEND); \
	done
	docker build --platform linux/amd64 -t "$(REGISTRY)/$(CURATOR_REPO):$(TAG)" $(CURATOR_DIR)
	docker build --platform linux/amd64 -f "$(BACKEND)/$(MEMORY_JOB_DOCKERFILE)" \
		-t "$(REGISTRY)/$(MEMORY_JOB_REPO):$(TAG)" $(BACKEND)
	docker build --platform linux/amd64 -f "$(BACKEND)/$(KILL_SWITCH_JOB_DOCKERFILE)" \
		-t "$(REGISTRY)/$(KILL_SWITCH_JOB_REPO):$(TAG)" $(BACKEND)
	docker build -t igmpilot-frontend:$(TAG) frontend

.PHONY: push
push: ## Push locally built backend, curator and memory job images to the registry
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker push "$(REGISTRY)/$$repo:$(TAG)"; \
	done
	docker push "$(REGISTRY)/$(CURATOR_REPO):$(TAG)"
	docker push "$(REGISTRY)/$(MEMORY_JOB_REPO):$(TAG)"
	docker push "$(REGISTRY)/$(KILL_SWITCH_JOB_REPO):$(TAG)"

.PHONY: acr-build
acr-build: ## Build + push backend, curator and memory job images in ACR (no local Docker): tags TAG and git SHA
	sha=$$(git rev-parse --short HEAD); \
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		az acr build --registry $(ACR_NAME) \
			--image "$$repo:$(TAG)" --image "$$repo:$$sha" \
			--file "$(BACKEND)/$$file" $(BACKEND) || exit 1; \
	done; \
	az acr build --registry $(ACR_NAME) \
		--image "$(CURATOR_REPO):$(TAG)" --image "$(CURATOR_REPO):$$sha" \
		$(CURATOR_DIR) || exit 1; \
	az acr build --registry $(ACR_NAME) \
		--image "$(MEMORY_JOB_REPO):$(TAG)" --image "$(MEMORY_JOB_REPO):$$sha" \
		--file "$(BACKEND)/$(MEMORY_JOB_DOCKERFILE)" $(BACKEND) || exit 1; \
	az acr build --registry $(ACR_NAME) \
		--image "$(KILL_SWITCH_JOB_REPO):$(TAG)" --image "$(KILL_SWITCH_JOB_REPO):$$sha" \
		--file "$(BACKEND)/$(KILL_SWITCH_JOB_DOCKERFILE)" $(BACKEND)

.PHONY: rollout
rollout: ## Roll the container apps, the curator, the memory job and the kill-switch job to REGISTRY/<repo>:TAG
	suffix="r$$(date +%m%d%H%M)"; \
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		az containerapp update -n "ca-$(NAME_PREFIX)-$$app" -g $(RESOURCE_GROUP) \
			--image "$(REGISTRY)/$$repo:$(TAG)" --revision-suffix "$$suffix" \
			--query properties.latestRevisionName -o tsv || exit 1; \
	done; \
	az containerapp job update -n "$(CURATOR_JOB)" -g $(RESOURCE_GROUP) \
		--image "$(REGISTRY)/$(CURATOR_REPO):$(TAG)" --query name -o tsv || exit 1; \
	az containerapp job update -n "$(MEMORY_JOB)" -g $(RESOURCE_GROUP) \
		--image "$(REGISTRY)/$(MEMORY_JOB_REPO):$(TAG)" --query name -o tsv || exit 1; \
	if az containerapp job show -n "$(KILL_SWITCH_JOB)" -g $(RESOURCE_GROUP) --query name -o tsv >/dev/null 2>&1; then \
		az containerapp job update -n "$(KILL_SWITCH_JOB)" -g $(RESOURCE_GROUP) \
			--image "$(REGISTRY)/$(KILL_SWITCH_JOB_REPO):$(TAG)" --query name -o tsv; \
	fi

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

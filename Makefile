# STSS Pilot 1 — developer convenience targets
# Usage: make <target>

SHELL := /bin/bash
REGISTRY ?= crstsspilot.azurecr.io
TAG ?= latest
FRONTEND_STORAGE ?= ststsspilotweb
BACKEND := backend
AGENTS := supervisor specialist_hr specialist_research
# Terraform stage (make tf-plan STAGE=staging), all in infra/env/$(STAGE)/:
#   stage.tfvars         platform settings (committed)
#   backend.hcl          where the platform state lives (committed)
#   access.tfvars        access settings (committed)
#   access-backend.hcl   where the access state lives (committed)
#   people/              who may do what: one YAML file per group (committed;
#                        access only, applied after the pull request merges)
# Two configurations per stage: the platform (infra/, tf-* targets, also run
# by CI/CD) and access (infra/access, access-* targets, operators only).
STAGE ?= dev
STAGE_DIR := env/$(STAGE)
STAGE_VARS = -var-file=$(STAGE_DIR)/stage.tfvars
ACCESS_VARS = -var-file=../$(STAGE_DIR)/access.tfvars
PEOPLE_DIR = infra/$(STAGE_DIR)/people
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
	pip install -r $(BACKEND)/audit_envelope/curator/requirements.txt
	pip install -e $(BACKEND)/eval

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
# set in the environment wins. Runs as your `az login` user: an operator
# (people/operators.yaml: docs blob and search roles) with the Agent role for
# embeddings (people/app-roles.yaml, ingestion), both applied by infra/access.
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
# The definition is stss_shared.doc_index, shared by both ingestion paths
# (backend/ingestion_local, backend/ingest_docs), so neither is needed here.
doc-index: ## Create/update documents indexes (DOC_INDEX="a [b ...]", required; as your az login)
	@test -n "$(strip $(DOC_INDEX))" || { echo 'DOC_INDEX not set (no default): make doc-index DOC_INDEX=<name>'; exit 2; }
	cd $(BACKEND)/shared && \
	SEARCH_ENDPOINT="$${SEARCH_ENDPOINT:-$$($(TF_OUT) search_endpoint 2>/dev/null)}" \
	python -m stss_shared.doc_index $(DOC_INDEX)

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
ACR_NAME ?= crstsspilot
RESOURCE_GROUP ?= rg-stss-architecture-design
NAME_PREFIX ?= stsspilot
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
images: ## Build the service images and the curator, memory and kill-switch job images locally (linux/amd64) + frontend
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker build --platform linux/amd64 -f "$(BACKEND)/$$file" -t "$(REGISTRY)/$$repo:$(TAG)" $(BACKEND); \
	done
	docker build --platform linux/amd64 -t "$(REGISTRY)/$(CURATOR_REPO):$(TAG)" $(CURATOR_DIR)
	docker build --platform linux/amd64 -f "$(BACKEND)/$(MEMORY_JOB_DOCKERFILE)" \
		-t "$(REGISTRY)/$(MEMORY_JOB_REPO):$(TAG)" $(BACKEND)
	docker build --platform linux/amd64 -f "$(BACKEND)/$(KILL_SWITCH_JOB_DOCKERFILE)" \
		-t "$(REGISTRY)/$(KILL_SWITCH_JOB_REPO):$(TAG)" $(BACKEND)
	docker build -t stsspilot-frontend:$(TAG) frontend

.PHONY: push
push: ## Push the locally built service, curator, memory and kill-switch job images to the registry
	for s in $(SERVICES); do \
		IFS=: read -r svc file repo app <<< "$$s"; \
		docker push "$(REGISTRY)/$$repo:$(TAG)"; \
	done
	docker push "$(REGISTRY)/$(CURATOR_REPO):$(TAG)"
	docker push "$(REGISTRY)/$(MEMORY_JOB_REPO):$(TAG)"
	docker push "$(REGISTRY)/$(KILL_SWITCH_JOB_REPO):$(TAG)"

.PHONY: acr-build
acr-build: ## Build + push service, curator, memory and kill-switch job images in ACR (no Docker): TAG + git SHA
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
min-replicas: ## Set min replicas 1 on the specialists again (Terraform sets 1; they pull from Service Bus)
	for app in hr research; do \
		az containerapp update -n "ca-$(NAME_PREFIX)-$$app" -g $(RESOURCE_GROUP) --min-replicas 1 \
			--query properties.latestRevisionName -o tsv || exit 1; \
	done

# ---------------------------------------------------------------------------
# Eval platform (Arize Phoenix: infra/modules/phoenix, backend/eval)
# ---------------------------------------------------------------------------
# Phoenix's image is pinned (backend/eval/phoenix/requirements.txt) and rolled
# out on its own, not with `make rollout`: Phoenix migrates its database on
# start, and never back. CD does the same (deploy.yml with phoenix) when
# backend/eval/phoenix changes.
PHOENIX_DIR = $(BACKEND)/eval/phoenix
PHOENIX_REPO = eval/phoenix
PHOENIX_APP = ca-$(NAME_PREFIX)-phoenix
# Front Door's origin for Phoenix (nginx in the same image, edge/).
PHOENIX_EDGE_APP = ca-$(NAME_PREFIX)-phoenix-edge
EVAL_DATASET ?= golden
EVAL_FILE ?= $(BACKEND)/eval/datasets/golden.jsonl
# Settings for the eval runner, from terraform outputs unless already set.
# The key: PHOENIX_API_KEY in the environment, else the agents' key in Key Vault.
EVAL_ENV = \
	PHOENIX_URL="$${PHOENIX_URL:-$$($(TF_OUT) phoenix_url)}" \
	PHOENIX_PROJECT_NAME="$${PHOENIX_PROJECT_NAME:-$$($(TF_OUT) phoenix_project_name)}" \
	PHOENIX_API_KEY="$${PHOENIX_API_KEY:-$$(az keyvault secret show \
		--vault-name "$$($(TF_OUT) key_vault_name)" -n phoenix-ingest-key --query value -o tsv)}" \
	APIM_BASE_URL="$${APIM_BASE_URL:-$$($(TF_OUT) apim_gateway_url)}" \
	JUDGE_DEPLOYMENT="$${JUDGE_DEPLOYMENT:-$$($(TF_OUT) aoai_eval_deployment)}" \
	APP_INSIGHTS_CONNECTION_STRING="$${APP_INSIGHTS_CONNECTION_STRING:-$$($(TF_OUT) app_insights_connection_string)}"

.PHONY: phoenix-image
phoenix-image: ## Build + push the Phoenix image in ACR (tags TAG and git SHA)
	sha=$$(git rev-parse --short HEAD); \
	az acr build --registry $(ACR_NAME) \
		--image "$(PHOENIX_REPO):$(TAG)" \
		--image "$(PHOENIX_REPO):$$sha" \
		$(PHOENIX_DIR)

.PHONY: phoenix-rollout
phoenix-rollout: ## Roll Phoenix, its sign-in sidecar and its edge app to REGISTRY/eval/phoenix:TAG
	for c in phoenix entra-assertion; do \
		az containerapp update -n "$(PHOENIX_APP)" -g $(RESOURCE_GROUP) \
			--container-name "$$c" \
			--image "$(REGISTRY)/$(PHOENIX_REPO):$(TAG)" \
			--query properties.latestRevisionName -o tsv || exit 1; \
	done
	az containerapp update -n "$(PHOENIX_EDGE_APP)" -g $(RESOURCE_GROUP) \
		--container-name edge \
		--image "$(REGISTRY)/$(PHOENIX_REPO):$(TAG)" \
		--query properties.latestRevisionName -o tsv

.PHONY: phoenix-ingest-key
# Phoenix mints its API keys itself, so Terraform cannot: this creates a
# system key with Phoenix's admin secret and stores it in Key Vault, where the
# agents and the curator read it (phoenix_export_enabled). Run once, and to
# rotate (the apps pick up the new version within 30 minutes). Needs az login
# as an operator (Key Vault Secrets Officer); goes through Front Door.
phoenix-ingest-key: ## Mint the agents' Phoenix system API key and store it in Key Vault
	@set -euo pipefail; \
	url="$$($(TF_OUT) phoenix_url)"; \
	app="$$($(TF_OUT) phoenix_app_name)"; \
	vault="$$($(TF_OUT) key_vault_name)"; \
	test -n "$$url" || { echo "Phoenix is not deployed (phoenix_enabled)"; exit 1; }; \
	admin="$$(az containerapp secret show -n "$$app" -g $(RESOURCE_GROUP) \
		--secret-name phoenix-admin-secret --query value -o tsv)"; \
	key="$$(curl -sSf -X POST "$$url/v1/system/api_keys" \
		-H "Authorization: Bearer $$admin" \
		-H "Content-Type: application/json" \
		-d '{"data": {"name": "stss-agents-ingest", "description": "Agents and curator: make phoenix-ingest-key"}}' \
		| python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["key"])')"; \
	az keyvault secret set --vault-name "$$vault" -n phoenix-ingest-key \
		--value "$$key" --content-type "Phoenix system API key" -o none; \
	echo "Stored in $$vault/phoenix-ingest-key. Next (first time): phoenix_export_enabled = true, make tf-plan tf-apply."

.PHONY: eval-dataset
eval-dataset: ## Upload EVAL_FILE (default the golden set) as Phoenix dataset EVAL_DATASET (APPEND=1 adds a version)
	$(EVAL_ENV) \
	python -m stss_eval dataset upload "$(EVAL_FILE)" --name "$(EVAL_DATASET)" $(if $(APPEND),--append)

.PHONY: eval-feedback-dataset
eval-feedback-dataset: ## Dataset EVAL_DATASET of the turns users rated down in the last DAYS (default 7)
	$(EVAL_ENV) \
	python -m stss_eval dataset from-feedback --name "$(EVAL_DATASET)" --days "$(or $(DAYS),7)" $(if $(APPEND),--append)

.PHONY: eval-experiment
# Asks the deployed agents (APIM /supervisor) as your az login user: you need
# to be in an agent user group (people/agent-users/) and, for the LLM judge,
# the Agent role (people/app-roles.yaml, ingestion).
eval-experiment: ## Run dataset EVAL_DATASET against the agents, judge it, check the gates (LABEL=release)
	$(EVAL_ENV) \
	python -m stss_eval experiment --dataset "$(EVAL_DATASET)" $(if $(LABEL),--label "$(LABEL)")

.PHONY: eval-annotate
eval-annotate: ## LLM-judge the production turns of the last HOURS (default 24) and annotate them in Phoenix
	$(EVAL_ENV) \
	python -m stss_eval annotate --hours "$(or $(HOURS),24)"

# ---------------------------------------------------------------------------
# Infra
# ---------------------------------------------------------------------------
.PHONY: kill-switch-status
kill-switch-status: ## Show engaged kills (APIM named value; needs az login)
	cd $(BACKEND)/kill_switch && python -m stss_kill_switch status

.PHONY: tf-init
tf-init: ## terraform init for STAGE against its remote state (env/<stage>/backend.hcl)
	@test -f infra/$(STAGE_DIR)/backend.hcl || { echo "infra/$(STAGE_DIR)/backend.hcl not found"; exit 1; }
	terraform -chdir=infra init -input=false -backend-config=$(STAGE_DIR)/backend.hcl

.PHONY: tf-plan
tf-plan: ## terraform plan for STAGE (default dev), saved to infra/env/<stage>/<stage>.tfplan; TF_TARGET=<address> plans only that (new stage: module.search first)
	@test -f infra/$(STAGE_DIR)/stage.tfvars || { echo "infra/$(STAGE_DIR)/stage.tfvars not found"; exit 1; }
	terraform -chdir=infra plan $(STAGE_VARS) $(if $(TF_TARGET),-target=$(TF_TARGET)) -out=$(STAGE_DIR)/$(STAGE).tfplan

.PHONY: deploy-frontend
deploy-frontend: frontend-build ## Build the SPA and upload it to the static website ($web)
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
	@test -f $(PEOPLE_DIR)/operators.yaml || { \
		echo "$(PEOPLE_DIR)/ not found (copy infra/env/people.example/ and commit it)."; exit 1; }
	@# Who may do what is what main says: the people files must be merged
	@# first. ALLOW_UNMERGED_PEOPLE=1 skips this (an urgent removal, or a plan
	@# of a branch to review it); say so in the pull request.
	@if [ -z "$$ALLOW_UNMERGED_PEOPLE" ]; then \
		git fetch -q origin main || { echo "git fetch origin main failed"; exit 1; }; \
		if ! git diff --quiet origin/main -- $(PEOPLE_DIR) \
			|| [ -n "$$(git ls-files --others --exclude-standard -- $(PEOPLE_DIR))" ]; then \
			echo "$(PEOPLE_DIR) differs from origin/main:"; \
			git diff --stat origin/main -- $(PEOPLE_DIR); \
			git ls-files --others --exclude-standard -- $(PEOPLE_DIR); \
			echo "Merge the pull request first (or ALLOW_UNMERGED_PEOPLE=1, see the Makefile)."; \
			exit 1; \
		fi; \
	fi
	@test -n "$$GITHUB_TOKEN" || { \
		echo "GITHUB_TOKEN not set (the GitHub environments and variables):"; \
		echo "  gh auth login && export GITHUB_TOKEN=\$$(gh auth token)"; exit 1; }
	terraform -chdir=infra/access plan $(ACCESS_VARS) -out=../$(STAGE_DIR)/$(STAGE)-access.tfplan

.PHONY: access-apply
access-apply: ## Apply the plan saved by make access-plan (same STAGE)
	terraform -chdir=infra/access apply ../$(STAGE_DIR)/$(STAGE)-access.tfplan

.PHONY: access-review
access-review: ## Report the platform groups: members, inactive users, guests, owners (read-only; az login)
	python scripts/access_review.py \
		--workspace "$$(terraform -chdir=infra output -raw log_analytics_workspace_guid 2>/dev/null || echo none)" \
		--out infra/$(STAGE_DIR)/access-review

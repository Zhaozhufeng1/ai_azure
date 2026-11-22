# Test and deploy a change

The order to follow for every change, from your laptop to dev. CI and CD
check only part of it (see [What runs where](#what-runs-where)), so some steps
are by hand.

Branch: work on `dev_zz1`, merge into `main` by pull request. Only `main` can
deploy.

## 1. Before committing: local tests

Run the phases the change touches (all of them when in doubt). These test your
working tree, uncommitted changes included, and do not touch Azure.

```bash
./scripts/test.sh phase1    # static analysis and compilation
./scripts/test.sh phase2    # backend unit tests
./scripts/test.sh phase3    # backend integration tests (mocked)
./scripts/test.sh phase4    # agent app tests
./scripts/test.sh phase5    # frontend tests
./scripts/test.sh phase7    # kill switch
```

| Changed | Phases | Also |
| --- | --- | --- |
| `backend/` code | 1, 2, 3, 4, 7 | |
| a `Dockerfile`, a `requirements.txt`, `backend/shared/` or `backend/kill_switch/` packaging | 1, 2, 3, 4, 7 | [Image check](#image-check) |
| `frontend/` | 1, 5 | |
| `backend/kill_switch/` or APIM policies | 3, 7 | |
| `infra/` | | the Terraform checks below |

For infra changes:

```bash
terraform -chdir=infra fmt -recursive
TF_DATA_DIR=.terraform-dev terraform -chdir=infra validate
```

### Image check

The tests run in one environment with every package installed. Each image
installs only what its Dockerfile says, so a missing package or file breaks
the image while the tests still pass. Build the images when the change can
affect them (see the table above). With Docker running:

```bash
for f in agents/supervisor agents/specialist_research agents/specialist_hr mcp_server; do
  docker build -f "backend/$f/Dockerfile" -t "check/${f##*/}" backend/
done
docker build -t check/curator backend/audit_envelope/curator/
```

Or let CI build them (step 2). Nothing is pushed either way.

## 2. Commit and push

Stage only the files of this change: `git commit -a` or `git add -A` would
include unrelated work in progress.

```bash
git add <the files of this change>
git commit
git push
gh run watch
```

The push runs CI (`ci.yml`) on the commit as pushed: ruff, pytest over
`backend/`, vitest and the frontend build, `terraform fmt` and `validate`, and a
Terraform plan against dev. Fix any failure before going on.

**Images in CI (off by default).** CI's `images` job builds the five backend
images (supervisor, research, hr, mcp, curator) with `docker build`, without
pushing. It is skipped unless one of these is true:

- **For one run:** start CI by hand with **images** ticked (Actions > CI > Run
  workflow, your branch), or:

  ```bash
  gh workflow run ci.yml --ref "$(git branch --show-current)" -f images=true
  gh run watch
  ```

- **For every run:** set the repository variable `CI_IMAGE_CHECK` to `true`.
  Repository variables are managed in `infra/access` (operator only): add
  `CI_IMAGE_CHECK = "true"` to `github_repository_variables` in
  `infra/env/dev/access.tfvars`, then `make access-plan` and
  `make access-apply`. CD then builds them in its checks too, before the deploy.

Each build takes a few minutes; the five run in parallel with the other jobs.

## 3. Infra changes only: read the plan

Open the CI run's summary and read the plan. It should contain your change and
nothing else.

> **Known noise:** until the image fix is on `main` (see
> [Known gaps](#known-gaps)), every plan also shows the four apps
> (`supervisor`, `hr`, `research`, `mcp`) switching to `:latest` and their
> diagnostic settings being replaced. That is not your change, and it must not
> be applied.

## 4. Pull request and merge

Fetch first, so `--fill` lists only the commits `main` does not have:

```bash
git fetch origin
gh pr create --base main --head dev_zz1 --fill
gh pr checks                 # CI on the test merge of dev_zz1 into main
gh pr merge --merge          # keeps dev_zz1 in step with main
git fetch origin
git merge origin/main        # on dev_zz1: fast-forward to main's merge commit
```

Use `--merge`, not `--squash` or `--rebase`: `dev_zz1` is reused, and the other
two rewrite its commits on `main`, which then needs a reset and force push.

## 5. CD deploys

The merge is a push to `main` and starts CD (`cd.yml`):

```
checks (ci.yml) ─▶ plan ─▶ apply ─▶ deploy (agents and SPA, no reindex)
```

In that run, `Checks / Terraform plan (dev)` is always skipped (CD makes its
own plan, `Terraform plan (dev)`), and `Terraform apply (dev)` is skipped
because CD never applies on a push.

- **Plan has no changes:** CD deploys on its own. Nothing to do.
- **Plan has changes:** CD stops before the deploy. Read the plan in the run's
  summary; if it is what you expect, start CD by hand with **apply** ticked.
  That one run plans again, applies exactly that plan, then deploys:

  ```bash
  gh workflow run cd.yml --ref main -f apply=true
  gh run watch
  ```

  Not before the image fix is on `main`: until then the plan also switches the
  agents to `:latest`. Meanwhile, apply locally with a plan limited to your
  change and the deployed image tags pinned:

  ```bash
  TAG=$(az containerapp show -g rg-igm-architecture-design -n ca-igmpilot-supervisor \
    --query "properties.template.containers[0].image" -o tsv | sed 's/.*://')
  R=crigmpilot.azurecr.io
  TF_DATA_DIR=.terraform-dev terraform -chdir=infra plan \
    -var-file=env/dev/stage.tfvars \
    -var "supervisor_image=$R/agents/supervisor:$TAG" \
    -var "hr_image=$R/agents/hr:$TAG" \
    -var "research_image=$R/agents/research:$TAG" \
    -var "mcp_image=$R/mcp-server:$TAG" \
    -target='<the resources of your change>' \
    -out=change.tfplan
  TF_DATA_DIR=.terraform-dev terraform -chdir=infra apply change.tfplan
  ```

  Plan from a checkout of the merged commit, not from a working tree with
  uncommitted infra changes: Terraform plans files, not commits. Then deploy
  with CD by hand (Actions > CD > Run workflow, branch `main`,
  **skip_terraform** ticked), or only the parts you need:

  ```bash
  gh workflow run deploy.yml --ref main -f environment=dev \
    -f agents=true -f frontend=true -f ingest=false
  ```

To reindex the HR documents (CD never does):

```bash
gh workflow run deploy.yml --ref main -f environment=dev \
  -f agents=false -f frontend=false -f ingest=true
```

## 6. After the deploy: test against Azure

The only tests of the deployed system. CI and CD do not run them.

```bash
unset AGENT_TOKEN           # test.sh gets a fresh token from your az login
./scripts/test.sh phase6    # end-to-end smoke tests
./scripts/test.sh phase8    # unified audit envelope
```

Your account must be in the agent user groups for the questions to be
answered. Each question waits for the answer (up to `TASK_POLL_TIMEOUT`, 360 s),
so Phase 6 takes several minutes. Record the results in `test-plan.md`.

At the least, send one chat message and check the outbound facades in Log
Analytics:

```kusto
AppRequests
| where TimeGenerated > ago(15m)
| extend api = tostring(parse_json(Properties)["API Name"])
| where api startswith "out-"
| summarize calls = count(), codes = make_set(ResultCode) by api
```

Every facade should show only 200 or 204. A 401 is a token the facade rejected
(look for `IDX10214` in `AppTraces`); a 403 is a missing role on the backend.

## What runs where

| Check | Local | CI (push, PR) | CD (merge) |
| --- | --- | --- | --- |
| 1 Static analysis | `test.sh` | ruff, frontend type check | as CI |
| 2–4 Backend tests | `test.sh` | pytest over `backend/` | as CI |
| 5 Frontend tests | `test.sh` | vitest, build | as CI |
| 7 Kill switch | `test.sh` | pytest over `backend/` | as CI |
| 8 Audit envelope, unit | `test.sh` | pytest over `backend/` | as CI |
| Image builds (5 images, no push) | `docker build` | only with `CI_IMAGE_CHECK`, or in a run started by hand with **images** ticked | only with `CI_IMAGE_CHECK` |
| 6, 8 Against Azure | `test.sh`, by hand | no | no |
| Terraform fmt, validate | by hand | yes | yes |
| Terraform plan | by hand | yes | yes (its own) |
| Terraform apply | by hand (exception) | no | only in a run started by hand with **apply** |
| Deploy | — | no | yes, when nothing is left to apply |

CI tests only pushed commits: a new, untracked test file runs in CI only once
it is committed.

## Known gaps

- **Image tags in Terraform.** The image variables default to `:latest`, while
  `deploy.yml` deploys commit-tagged images, so every plan shows the Container
  Apps changing and CD's plan is never empty: after a merge, **Deploy apps** is
  always skipped. Fix: `lifecycle { ignore_changes =
  [template[0].container[0].image] }` on the agent and MCP apps in
  `infra/modules/container_apps` (images are `deploy.yml`'s job). Tested: with
  it, the plan of `main` is empty. Until it is merged, deploy by hand (step 5).
- **Images are not checked by default.** With `CI_IMAGE_CHECK` off, a broken
  image first shows as a failed **Deploy apps** after the merge (the running
  revision keeps serving). Run the image check for changes that can affect
  the images (step 1 or 2).
- **No smoke tests after a deploy.** Phases 6 and 8 run only by hand. A CD job
  after `deploy` could run them without a user token (skipping the checks that
  ask the supervisor questions), given Reader and Log Analytics Reader for the
  deploy identity in `infra/access`.

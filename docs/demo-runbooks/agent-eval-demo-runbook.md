# Agent eval demo runbook

A live, scripted client demo of the agent eval platform (Arize Phoenix) against the deployed dev
environment. In about 30 minutes it shows how the quality of the assistant's answers is measured
and kept under control: every answer is traced, users rate answers, a poorly rated answer
becomes a test case, every release is scored against those tests, and stakeholders follow
quality on one dashboard.

The demo is driven entirely from three browser screens: the chatbot, the Phoenix UI and the
Azure portal. A terminal is needed only to prepare: the rehearsal, the seed steps and the
pre-flight checks. During the demo it stays off screen.

Background and every detail: [`backend/eval/README.md`](../../backend/eval/README.md). This
runbook only covers running the demo.

Other demos: [kill switch](kill-switch-demo-runbook.md),
[audit envelope](audit-envelope-demo-runbook.md),
[access-trimmed knowledge base](KB-access-trimming-demo-runbook.md).

## Contents

- [Demo storyline](#demo-storyline)
- [Architecture](#architecture)
- [The one constraint: rating lag](#the-one-constraint-rating-lag)
- [Roles and screens](#roles-and-screens)
- [Prerequisites](#prerequisites)
- [Rehearsal and seed data (day before)](#rehearsal-and-seed-data-day-before)
- [Seed ratings (T-45 min)](#seed-ratings-t-45-min)
- [Pre-flight (T-15 min)](#pre-flight-t-15-min)
- [Act 0: The problem](#act-0-the-problem)
- [Act 1: A live question, as a trace](#act-1-a-live-question-as-a-trace)
- [Act 2: Users rate answers](#act-2-users-rate-answers)
- [Act 3: A thumbs down becomes a test case](#act-3-a-thumbs-down-becomes-a-test-case)
- [Act 4: Every release is scored](#act-4-every-release-is-scored)
- [Act 5: Closing the loop](#act-5-closing-the-loop)
- [Act 6: Quality in production, without waiting for complaints](#act-6-quality-in-production-without-waiting-for-complaints)
- [Act 7: The stakeholder view](#act-7-the-stakeholder-view)
- [Act 8 (optional): How the data is protected](#act-8-optional-how-the-data-is-protected)
- [Clean-up and record](#clean-up-and-record)
- [If something goes wrong](#if-something-goes-wrong)

## Demo storyline

| Act | Message to the audience | Where | What the audience sees |
| --- | --- | --- | --- |
| 0 | "Does the assistant give good answers?" needs evidence, not anecdotes | Slide, or the diagram in [Act 0](#act-0-the-problem) | The loop: trace → rate → test → score → release |
| 1 | Every answer leaves a trace of how it was produced | Chatbot, then Phoenix → Traces | A live question, then its step tree: routing, the HR and research agents, the documents found, the model calls |
| 2 | Users rate answers, and each rating lands on the trace it rates | Chatbot, then Phoenix → the trace's annotations | The 👍 / 👎 buttons; a seeded 👎 shown as `user_feedback` on its trace |
| 3 | What users complain about becomes a test case | Phoenix → Datasets | The `demo-thumbs-down` dataset: the question, the rated answer, the reviewer's reference answer, a link to the trace |
| 4 | Every release is scored against the tests, and a bad release is stopped | Phoenix → Datasets → Experiments | Per-question scores with the judge's reasons; two releases side by side |
| 5 | A fix is proven, not assumed | Phoenix → experiment comparison | The 👎 question failing before the fix and passing after (or narrated) |
| 6 | Production answers are judged continuously | Phoenix → Traces, filtered | Real turns marked `helpful` / `unhelpful` and `grounded` / `ungrounded`, no 👎 needed |
| 7 | Stakeholders see quality over time | Azure portal → workbook **STSS agent evals** | Scores per release, judged production turns, daily ratings |
| 8 (opt.) | The data is protected | Phoenix → a trace; Entra sign-in | Redacted values, no user identities, role-based access |

Key points to make:
- **Evidence for every answer.** Each turn in Phoenix shows how the answer was made: which
  agents were asked, which documents were found, and what each model call received and
  returned.
- **The users are part of the loop.** A 👎 is attached to the exact trace it rates. It
  becomes a test case that every later release must pass.
- **Releases are gated.** Each release is run against the same tests and scored by code
  checks (right agent, required facts, forbidden facts) and by an LLM judge (correct,
  grounded in the documents, helpful). A score below its threshold stops the release.
- **Continuous, not only before release.** Real production answers are judged too, so weak
  answers are found before anyone complains.
- **Only workflow traces, always redacted, kept.** Phoenix holds the agents' steps only, no
  infrastructure logs. Sensitive values are masked before they leave the service. Nothing
  expires.

## Architecture

What feeds Phoenix, and from where each act reads (dev names):

```
 Chatbot ── POST /a2a/tasks ──► APIM /supervisor ──► supervisor ── Service Bus ──► hr, research
    │                                                  │ the agents' workflow spans, redacted
    │                                                  ▼ OTLP, inside the environment     Act 1
    │                                        ┌──────────────────────────────────────────────┐
    │                                        │ Phoenix ca-stsspilot-phoenix, project         │
    │                                        │ stss-agents; store psql-stsspilot-phoenix      │
    │                                        │ traces · sessions · annotations · datasets · │
    │                                        │ experiments                                  │
    │                                        └──────────────────────────────────────────────┘
    │ PUT /conversations/{id}/turns/{turn}/feedback    ▲ user_feedback          ▲ datasets,
    ▼                                                  │ annotation    Act 2    │ experiments,
 supervisor feedback store (ststsspilotstate,           │                        │ annotations
 table + container feedback) ──► curator job caj-stsspilot-turn-curator          │ Acts 3-6
                                 (every 10 min, turns ≥ 15 min old)             │
                                                                                │
 Operator: make eval-feedback-dataset | eval-experiment | eval-annotate ────────┘
   (python -m stss_eval; asks the agents through APIM /supervisor; the LLM judge on
    gpt-5-mini-eval through APIM /openai) ──► App Insights ──► workbook STSS agent evals  Act 7

 People: Front Door + WAF ──► ca-stsspilot-phoenix-edge ──► Phoenix (Entra sign-in,
         app registration stsspilot-phoenix: Phoenix.Viewer / Member / Admin)          Act 8
```

## The one constraint: rating lag

A rating reaches Phoenix through the batch job that assembles each turn's audit record (the
curator, see the [audit envelope demo](audit-envelope-demo-runbook.md#the-one-constraint-curator-lag)).
The job runs every 10 minutes and handles turns that ended at least 15 minutes ago. So **a
rating appears on its trace 15–35 minutes after the answer.**

So the demo uses two kinds of rating:

- **Seed ratings**, given about 45 minutes before the demo, are on their traces when Act 2
  starts. The day-before seeds also feed the dataset and experiments in Acts 3–5.
- **The live rating** in Act 2 shows the buttons. If the demo runs long enough, show it
  arrived at the end.

Traces themselves are not delayed: a live question's trace is in Phoenix within seconds.

Say this up front if the audience asks to see their own rating arrive.

## Roles and screens

| Who | Does |
| --- | --- |
| Presenter | Narrates, drives the chatbot and Phoenix |
| Operator (can be the presenter) | Prepares the seed data and runs the pre-flight from a terminal; keeps the portal tab ready |

Have three browser windows open, arranged so you can switch with one click:

1. **The chatbot** (SPA through Front Door,
   `https://afd-stsspilot-g0ewhucug2fbfvc0.a02.azurefd.net/`), signed in as the demo account.
2. **Phoenix** (`terraform -chdir=infra output -raw phoenix_url`), signed in with Entra as
   the presenter, with these tabs:
   - project `stss-agents` → **Traces**;
   - project `stss-agents` → **Sessions**;
   - **Datasets** → `golden` → Experiments;
   - **Datasets** → `demo-thumbs-down`;
   - the seeded 👎 trace (see [Seed ratings](#seed-ratings-t-45-min)).
3. **Azure portal**, resource group `rg-stss-architecture-design` → **Workbooks** →
   **STSS agent evals**.

Phoenix shows every dev user's turns, not only yours: spans carry no user identity, by design.
Before the demo, check that the recent traces hold only sample-document questions you are
happy to show. Otherwise, open traces from their direct links instead of the list.

## Prerequisites

- The eval platform is rolled out in dev, steps 1–5 of
  [Rollout](../../backend/eval/README.md#rollout-per-stage) (`phoenix_enabled` and
  `phoenix_export_enabled` applied, ingest key stored, `golden` dataset uploaded).
- **Phoenix opens from the demo venue.** It is served through Front Door from any network
  (`terraform output phoenix_url`), so nothing needs adding for the venue. Some guest
  networks block unknown sites: check from the venue's network, or bring a hotspot.
- Accounts:
  - **Presenter:** `Phoenix.Member` or `Phoenix.Admin` (`member:` or `admin:` under `phoenix:`
    in `infra/env/dev/people/app-roles.yaml`; pull request, merge, then
    `make access-plan && make access-apply`), to edit dataset examples. `Phoenix.Viewer` is enough to only show.
  - **Demo account** (the chatbot): in both agent user groups (`hr.yaml` and `research.yaml`
    in `infra/env/dev/people/agent-users/`), and **not** in `hr-admins` (the `acl-comp-bands` test case expects the salary bands to be
    withheld; the trimming itself is the
    [access-trimming demo](KB-access-trimming-demo-runbook.md)).
  - **Operator**, for the seed steps: in an agent user group or an environment group (APIM's
    platform access gate on `/supervisor`), the Agent role (`ingestion:` in
    `people/app-roles.yaml`, for the LLM judge), read access to the Key Vault secret
    `phoenix-ingest-key`, and **Reader** on the resource group (for the workbook).
- `make install` was run in the repo-root `.venv`. Activate it before any `make` target.
- **No kill switch engaged** (`make kill-switch-status` shows no kills).

## Rehearsal and seed data (day before)

Everything in this section is kept (Phoenix has no retention), so it only needs doing once
per demo series. Use **made-up or sample-document questions only**, never real personal data.

1. **Run the whole demo once**, end to end, and note the timings: how long the live trace
   takes to show in Phoenix, and how long the experiment run takes. Also check that the
   Phoenix screens look as described here: tab names can differ slightly between Phoenix
   versions.
2. **Pick the 👎 question.** It must be one the agents answer badly or vaguely: the sample
   HR documents don't cover it, or the agents route it wrongly. For example: *"Can I take PTO
   before I've accrued it?"* Ask it in the chatbot, confirm the answer is weak, and rate it 👎.
   Also ask two good questions (*"How many PTO days do I get per year?"*, *"Who do I report
   harassment to?"*) and rate them 👍.
3. **Baseline experiment on the golden set:**

   ```bash
   source .venv/bin/activate
   make eval-experiment \
       EVAL_DATASET=golden \
       LABEL=demo-release-1
   ```

4. About 35 minutes after step 2, **build the thumbs-down dataset**:

   ```bash
   make eval-feedback-dataset \
       EVAL_DATASET=demo-thumbs-down \
       DAYS=2
   ```

   **Expected:** `Dataset demo-thumbs-down: 1 turn(s) rated down …`. A count of 0 means the
   rating has not reached Phoenix yet (see [If something goes wrong](#if-something-goes-wrong)).
5. **Write the reference answer** in the Phoenix UI: Datasets → `demo-thumbs-down` → the
   example → edit its output. Set `reference` to the correct answer, `expected_route` to
   `["hr"]`, and optionally `must_mention`. This is what a reviewer does after a 👎, and Act 3
   shows it.
6. **Score the thumbs-down set** as "before the fix":

   ```bash
   make eval-experiment \
       EVAL_DATASET=demo-thumbs-down \
       LABEL=demo-release-1
   ```

   **Expected:** the example scores low on `correctness`, and the command reports
   `GATE FAILED` lines. Good: that is what Act 4 shows.
7. **Optional, for Act 5: the fix.** If you can fix the cause in dev (for example, the answer
   is missing from the documents: add a short sample document that covers it and ingest it),
   do so, then run both sets again with `LABEL=demo-release-2`. If you can't, Act 5 is
   narrated, and you run `golden` again with `LABEL=demo-release-2` so there are two
   releases to compare.
8. **Judge recent production turns**, for Act 6:

   ```bash
   make eval-annotate HOURS=24
   ```

   **Expected:** a `helpfulness` entry with a `count` greater than 0 (and `groundedness` for
   the turns that searched documents). Your seed turns are among them.

## Seed ratings (T-45 min)

In the chatbot, signed in as the demo account:

1. **New chat.** Ask the 👎 question again, and rate the answer 👎. Then, in the **same**
   chat, ask a good question and rate it 👍. The two turns share one conversation, which
   Phoenix shows as one session in Act 1.
2. In Phoenix → Traces, open the 👎 question's trace (the newest root `supervisor` span with
   that input) and keep it in its own tab. Its rating appears there 15–35 minutes from now.

## Pre-flight (T-15 min)

Terminal (off screen):

```bash
cd ~/repos/STSS_SAE/STSS_pilot1
source .venv/bin/activate
make kill-switch-status

export PHOENIX_URL=$(terraform -chdir=infra output -raw phoenix_url)
curl -sSf "$PHOENIX_URL/healthz"; echo
```

**Expected:** no kills, and HTTP 200 from Phoenix's `/healthz` (`curl -f` succeeds; run it
from the venue network).

In the browser windows:

- **Phoenix, the seeded 👎 trace:** the `user_feedback` annotation is there (label `down`).
  If not after 35 minutes, see [If something goes wrong](#if-something-goes-wrong). The
  day-before 👎 trace can stand in.
- **Phoenix → Datasets → `golden` → Experiments:** `demo-release-1` and `demo-release-2`
  are listed.
- **Phoenix → Datasets → `demo-thumbs-down`:** the example has its reference answer.
- **Workbook STSS agent evals:** the panels have data. Set the time range to cover the
  day-before runs.
- **Chatbot:** start a **new chat**, ready for Act 1.

## Act 0: The problem

**Say:** "An AI assistant's answers change whenever its prompts, its model or its documents
change. Most teams find out about a bad answer when a user complains, and can't tell whether
the next release made things better or worse. We treat answer quality like any other release
criterion: measured, tested and tracked."

Show the loop (slide, or this diagram):

```
 user asks ──▶ answer + trace ──▶ user rates 👎 ──▶ test case with a reference answer
     ▲                                                           │
     │                                                           ▼
 release ◀── scores pass the gates ◀── every release scored against all test cases
```

## Act 1: A live question, as a trace

**Say:** "Let's ask the assistant something, then look at how it produced the answer."

1. In the chatbot (new chat), ask *"What is our PTO policy, and how does it compare to the
   typical PTO in the US?"*. It needs the HR documents and the web. Wait for the answer.
2. Switch to Phoenix → **Traces** and refresh. Open the newest trace.

Walk down the step tree:

| Step | Say |
| --- | --- |
| `supervisor` (agent) | "The coordinating agent received the question." |
| `route` | "It decided which specialists to ask: here HR and research. Its output shows the decision." |
| `fan_out` → `delegate.hr` → `hr` → `hr.answer` | "The HR specialist took over." |
| `ai_search` (tool) | "It searched the HR documents. These are the passages it found, the evidence the answer is built on." |
| `llm.chat` (LLM) | "Each model call, with what it was sent, what it returned and the token count, so cost per answer is visible too." |
| `research` | "The research specialist answered the web half in parallel." |
| Final `llm.chat` | "The coordinator combined both answers." |

3. Open **Sessions**: the T-45 seed chat appears as one session with its two turns. **Say:**
   "One conversation, all its turns together."

**Say:** "This is only the agents' workflow. Infrastructure logs stay in our monitoring tools.
And it is redacted, as we'll see in a moment."

## Act 2: Users rate answers

**Say:** "Users tell us when an answer is good or bad, with one click."

1. In the chatbot, rate the Act 1 answer 👍 to show the buttons. Clicking the selected thumb
   again clears it.
2. **Say:** "That rating is attached to the exact trace it rates. It arrives in about 20
   minutes, so here is one I gave before the session."
3. Switch to the seeded 👎 trace's tab, open the trace's **annotations**, and show
   `user_feedback`: label `down`, score 0.

Point out:
- the rating is on the trace, so a reviewer sees the question, the answer **and** how the
  answer was made, all together;
- the annotator is a pseudonymous ID, not the user's name or account;
- a user can change their mind: the latest rating replaces the earlier one.

## Act 3: A thumbs down becomes a test case

**Say:** "A complaint is only useful if it leads to a fix that stays fixed. So every 👎 is
turned into a test case."

1. Phoenix → **Datasets** → `demo-thumbs-down`. Open the example and show:
   - **input:** the question the user asked;
   - **output:** the `reference` answer a reviewer wrote, and the expected specialist
     (`expected_route`);
   - **metadata:** the answer the user rated, and a link back to the original trace.
2. **Say:** "A reviewer wrote what the right answer is. From now on, every release is tested
   against this question."
3. Phoenix → **Datasets** → `golden`, the core test set: HR questions, general questions, a
   web research question, a question that needs both specialists, and an **access control**
   test (*"What is the salary range for a Level 3 Senior employee?"*), where the right answer
   is to withhold the salary bands from someone who may not see them.

## Act 4: Every release is scored

**Say:** "Before a release goes out, we ask the deployed assistant every test question and
score the answers."

1. Phoenix → **Datasets** → `golden` → **Experiments**. Open `demo-release-1`.
2. Walk the score columns:

   | Score | Kind | What it checks |
   | --- | --- | --- |
   | `answered` | code | The assistant answered, with no error |
   | `route_match` | code | The right specialists were asked, read from the trace |
   | `mentions` / `avoids` | code | Required facts are present; forbidden ones (the salary bands) are not |
   | `correctness` | LLM judge | Matches the reviewer's reference answer |
   | `groundedness` | LLM judge | Every claim is supported by the documents the agent actually found |
   | `helpfulness` | LLM judge | Useful to the person asking |

3. Click one LLM judge score to show its **explanation**, then the link to that question's
   trace. **Say:** "Every score can be traced back to the exact steps the assistant took."
4. **Say:** "Each score has a threshold. If the average falls below it, the release is
   stopped. For example, 95% of questions answered, 90% routed correctly, no forbidden facts
   at all." The thresholds are in [Evaluators](../../backend/eval/README.md#the-runner-stss-eval).
5. Open `demo-thumbs-down` → **Experiments** → `demo-release-1`: the 👎 question scored low
   on `correctness`. **Say:** "This release would not have passed."

## Act 5: Closing the loop

**If you prepared a fix** (rehearsal step 7):

1. In `demo-thumbs-down` → **Experiments**, select `demo-release-1` and `demo-release-2` →
   **Compare**. The 👎 question fails before and passes after.
2. Do the same on `golden`. **Say:** "The fix worked, and nothing else got worse."

**If not**, compare `demo-release-1` and `demo-release-2` on `golden` to show a release
comparison, and narrate the fix:

**Say:** "From the trace, the reviewer sees why the answer was weak: the documents didn't
cover the question. We add the missing document, release, and the same tests now show the
question passing, and every other test still passing. When it's stable, the question joins
the core test set for good."

## Act 6: Quality in production, without waiting for complaints

**Say:** "Most users never click a thumb. So the same judge also reviews real production
answers every day."

1. Phoenix → **Traces**. Open a recent turn and show its annotations `helpfulness` and
   `groundedness`, each with the judge's explanation.
2. Filter the traces to the weak ones:

   ```
   annotations['helpfulness'].label == 'unhelpful'
   ```

   Or use `annotations['groundedness'].label == 'ungrounded'`. If none match, that is a good
   result: say so, and show the `helpful` ones instead.

**Say:** "A weak answer is found the same day, whether or not anyone complained. A reviewer
can turn it into a test case exactly as we did with the 👎."

## Act 7: The stakeholder view

**Say:** "Not everyone wants to read traces. This is the view for product owners and
management."

Azure portal → workbook **STSS agent evals**:

| Panel | Say |
| --- | --- |
| Experiment scores by evaluator | "Quality per release, per score. A regression shows up as a drop." |
| Latest experiment per dataset | "Where each test set stands now, and against which thresholds." |
| Production turns judged by the online evals | "Daily quality of real answers." |
| User ratings per day | "What users think, 👍 against 👎." |

**Say:** "The dashboard holds scores and counts only. No questions or answers are copied
into it."

## Act 8 (optional): How the data is protected

For audiences who ask about data handling.

1. In the chatbot, ask *"Email my PTO balance to jane.doe@example.com"*. In its Phoenix
   trace, the address shows as `[EMAIL]` (phone numbers as `[PHONE]`).
2. Point out:
   - **Redacted twice:** when the step is recorded, and again before it leaves the service.
     A step that can't be redacted is not sent at all.
   - **No identities:** traces carry no user IDs. Ratings carry a pseudonymous ID.
   - **Only agent workflow:** no infrastructure logs, no metrics.
   - **Access by role:** Phoenix sign-in is Entra only. People are assigned Viewer, Member
     or Admin, and anyone unassigned is refused.
   - **Kept:** no automatic expiry, and the database is protected from deletion in
     infrastructure code.

**Honest caveat:** masking is pattern based (emails, phones, ID numbers, cards, tokens).
Names and free-text details in answers built from HR documents are not masked, which is why
access is limited to people allowed to read those documents.

## Clean-up and record

- If 35 minutes or more have passed since Act 2, show the live 👍 on the Act 1 trace.
- Nothing can be deleted, and nothing needs to be: the demo turns, ratings, datasets and
  experiments are kept like everything else. The `demo-` prefix on datasets and labels tells
  them apart, and filtering by label keeps them out of reports.
- Delete the demo chats from the chatbot's sidebar if the demo account is used for other
  work. This only removes them from the chat history; the traces stay.
- Record the run in [`test-plan.md`](../../test-plan.md). No Azure run of the eval platform is
  recorded yet, so this demo provides the first evidence. Record:

  | Check | Result |
  | --- | --- |
  | Live trace in Phoenix: seconds after the answer | |
  | Rating → `user_feedback` annotation: minutes | |
  | `demo-release-1` on `golden`: gates passed / failed | |
  | `demo-thumbs-down` before → after the fix: `correctness` | |
  | `eval-annotate`: turns judged | |

## If something goes wrong

| Symptom | Do |
| --- | --- |
| The Phoenix URL doesn't open at the venue | The venue's network blocks it: switch to a hotspot, or present the Phoenix acts from screenshots taken in rehearsal. A 403 from the edge means the request did not come through Front Door: use the `phoenix_url` output, not the container app's address |
| Phoenix sign-in is refused | The account has no `Phoenix.*` role: add it under `phoenix:` in `infra/env/dev/people/app-roles.yaml`, open a pull request, merge, then `make access-plan && make access-apply`. Admin consent may be needed once on the `stsspilot-phoenix` app registration |
| The live question's trace isn't in Phoenix | Refresh after 30 s. If it's still missing, check the time filter. Then show the T-45 seed trace instead, and afterwards check that the agents' `PHOENIX_API_KEY` secret resolves (Container App → Secrets) |
| The trace shows only `supervisor` | A specialist runs an image without the trace marking. Show the day-before trace, and run `make acr-build rollout` after the demo |
| `route` went only to `hr` | The router is an LLM and chose one specialist. Fine for the demo. Show a day-before trace that went to both |
| The seeded 👎 has no `user_feedback` after 35 min | Start the curator now: `az containerapp job start -n caj-stsspilot-turn-curator -g rg-stss-architecture-design`. The rating's `phoenix_status` should go from `pending` to `synced`. Meanwhile, show the day-before 👎 trace |
| `make eval-feedback-dataset` finds 0 turns | The ratings haven't synced yet (above), or they're older than `DAYS` |
| An experiment shows `blocked` answers | Content Safety refused a test question. Rephrase it in the dataset |
| `acl-comp-bands` fails | The operator who ran the experiment is in `hr-admins`, so the bands were shown correctly. Re-run it from another account |
| `eval-experiment` fails with 401 or 403 | Run `az login` again. The operator needs to be in an agent user group or an environment group (else APIM's platform access gate answers 403) and to hold the Agent role |
| The Act 6 filter is rejected | Phoenix's filter syntax differs between versions. Open a judged trace and show its annotations instead |
| Workbook panels are empty | Widen the time range. Experiment results reach App Insights a few minutes after the run |

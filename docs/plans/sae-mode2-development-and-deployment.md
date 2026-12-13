# SAE Mode 2 — Development and Deployment Plan

> **Status:** Draft, not started · **First surface:** Gemini Enterprise, wrapped as a vendor-hosted
> app (decided 2026-12-01, see D-1 and §4.9) · **Owner:** TBD (proposed: the Gateway Owner, see §9) ·
> **Last updated:** 2026-12-01
>
> **Reference:** STSS SAE Foundations — Sunrise-Aligned AI Reference Architecture, Supporting
> Document V0.3.4 (Draft), "the reference". Its sections are cited with §: Mode 2 is §2.3.4–§2.3.6,
> §2.5.2–§2.5.7, §7.11–§7.13, §7.15, §7.18 and the PRG rows N-1, N-5, N-6, N-7 (§8).
>
> **Related:** the pilot is Mode 1 only today (Technical Design Document v2.0, sections 3 and 19,
> in `docs/addnl/`). This plan adds Mode 2 beside it. It changes nothing on the Mode-1 path.

---

## 1. Purpose and scope

### What Mode 2 is

The reference's cardinal rule is *route what you can, wrap what you can't, own the evidence for
both* (§2.3). Mode 1 ("route it") puts STSS-owned choke points on the data path and **prevents** a
bad call. Mode 2 ("wrap it") governs AI surfaces whose runtime the vendor owns, such as claude.ai
Enterprise, Microsoft 365 Copilot or Agentforce Atlas reasoning. No STSS proxy sits on that path,
so Mode 2 can only **detect and contain**, through four control-plane levers (§2.3.4):

| Lever | What it does |
|---|---|
| 1. Identity | The surface is reachable only through Entra: SSO, SCIM provisioning and deprovisioning, Conditional Access. No local vendor accounts. |
| 2. Network boundary | PrivateLink to the vendor where offered, else an egress proxy with a vendor allow-list; boundary DLP on what crosses the wire. |
| 3. Posture / config | The vendor tenant is locked to a known-good posture (no-train / zero retention, residency, risky features off, SSO-only), captured as code; drift raises a Sentinel incident. |
| 4. Evidence ingestion | The vendor's own audit, usage and compliance APIs are pulled into Sentinel as the attestation of record, normalised to the unified envelope with `gateway_mode = attested`. |

### Goals

1. Onboard **one** vendor-hosted surface end to end in Mode 2, using all four levers, in the dev
   stage. The first surface is **Gemini Enterprise** (the reference's M2-08 class, `google_hosted`),
   used as Google ships it: the Gemini Enterprise app and Google's prebuilt agents, governed from
   outside (decision D-1, §4.9).
2. Extend the platform's **unifiers** so that Mode 1 and Mode 2 share them, not run in parallel:
   the manifest gains surface rows with a mode, and the audit envelope gains `gateway_mode` /
   `gateway_product`. Both modes surface in one Sentinel view.
3. Extend the **kill switch** with a Mode-2 *contain* action (revoke identity, cut network)
   beside the existing Mode-1 *stop*, and drill it (the Mode-2 half of POC-3).
4. Stand up the **governance registers** the reference requires: the onboarding decision record,
   the control-of-record register, and the blind-spot register with an escalation path.
5. Produce acceptance evidence for PRG rows **N-1, N-5, N-6, N-7** and proof of concept
   **POC-4**, and the Mode-2 half of **POC-5** (one envelope across both modes).

### Non-goals

- Any change to the Mode-1 request path, agents or MCP.
- Inline inspection or redaction inside a vendor's runtime. Mode 2 cannot do it, and the plan
  does not pretend otherwise (§2.3.4, §7.13).
- Moving the pilot's own agents to Google, or deploying STSS-built agents on Gemini Enterprise's
  agent runtime or Vertex Agent Engine. Agents STSS builds and runs in its own GCP project pass
  onboarding Q1 and Q2. The reference therefore places them in **Mode 1 on the Vertex plane**
  (§2.3.7, use case 4), enforced by Google Agent Gateway + Model Armor, adopted only when data
  gravity calls for it (§4 item 19) and gated by VERIFY-3 (Assured Workloads). That is a separate
  plan. The Mode-2 test wraps Google's own surface; it does not host STSS agents there.
- The Vertex-plane governance feeds (row 9k) as a programme. This plan uses Google Cloud audit
  logs only as the evidence of the one wrapped surface.
- Salesforce / Agentforce (M2-03, M2-04, M2-05, M2-14) until STSS has a Salesforce tenant in
  scope. The design below is vendor-neutral so it can be added as a second connector.
- Purview AI Hub / DSPM for AI rollout itself (a licensing and tenant decision). The plan
  consumes DSPM findings if they exist (§7.18) and does not depend on them.
- Production stages. Everything here lands in dev first. Staging and prod follow the existing
  promotion path once they exist.

---

## 2. Starting point

### What already exists and is reused

| Asset | Where | Reused for |
|---|---|---|
| Entra tenant, people files, groups | `infra/access/` (applied by operators) | Lever 1: the vendor's enterprise app, its assignments and its groups |
| Log Analytics workspace with Sentinel | `infra/modules/core`, `infra/modules/monitoring` | One pane for both modes |
| Logs Ingestion API path (DCE + DCR) | `infra/modules/audit_envelope` (`dce-<prefix>-audit`) | Lever 4: a second stream for attested records. This is the path the reference requires, not the legacy HTTP Data Collector API |
| Unified audit envelope, curator, KQL functions | `backend/audit_envelope/`, `infra/modules/audit_envelope/kql` | The common envelope core and the `StssEnvelope` union view |
| Kill switch: state, controller, CLI, automation, Sentinel playbook | `backend/kill_switch/`, `infra/modules/kill_switch*` | A new `surface` scope with a *contain* action |
| Agent registry and tests | `infra/agents.yaml`, `backend/tests/test_agent_registry.py` | The pattern for the surface registry and its tests |
| Operator-set secrets kept out of Git and state | the `outbound_terms_secret` pattern (a Key Vault secret named by a variable, set by its owner) | Vendor admin / compliance API keys |
| Container Apps jobs on a schedule | memory builder, turn curator | Evidence connectors and the posture checker |
| VNet with a Container Apps subnet | `infra/modules/network` | Egress for the connectors (server-side only) |

### Blockers and gaps that Mode 2 hits first

| # | Blocker | Why it matters | Resolution |
|---|---|---|---|
| B-1 | **Entra ID Free**: no Conditional Access, no group-based app assignment | Lever 1 requires Conditional Access (device, location, sign-in risk) and group-based assignment. Without them identity binding is SSO plus per-user assignment only, and the network lever for browser SaaS has no session control. | Decision D-2: Entra ID P1 for the users of Mode-2 surfaces. Until then, run Lever 1 in a reduced form and register the gap in the blind-spot register. |
| B-2 | **No egress proxy or DLP for user traffic** | Users reach browser SaaS (claude.ai) from their own devices, not from the platform's VNet. The VNet can only govern server-side calls (the connectors). | Decision D-3. For browser surfaces the network lever is Conditional Access plus Defender for Cloud Apps session control and the corporate egress (which needs P1/E5-class licensing). The VNet egress allow-list covers server-side vendor API calls. |
| B-3 | **Envelope has no `gateway_mode` / `gateway_product`** | Mode-1 and Mode-2 records cannot be told apart in one view. | Phase 1 (shared with Mode-1 gap G-01 in the TDD v2). |
| B-4 | **Kill state is capped at 4,096 characters in an APIM named value** | Mode-2 contain does not go through APIM, and adding surfaces to that value would use up its small budget. | Keep Mode-2 contain state in its own store (§4.6); APIM state is untouched. |
| B-5 | **Vendor tenant and API access** | Evidence and posture levers need the vendor tenant and read access to its audit and configuration APIs. | For Gemini Enterprise: the GCP project and Gemini Enterprise licence are available, with Owner on the project. Some controls sit at the Google Cloud **organization** level (identity federation, org policies, org-level log sinks), and project Owner may not reach them (VERIFY-G-1). |

---

## 3. Decisions needed before development

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D-1 | First Mode-2 surface | (a) Gemini Enterprise (M2-08 class); (b) claude.ai Enterprise (M2-01); (c) Microsoft 365 Copilot (M2-06) | **Decided: (a)**, because the GCP project and licence are in hand. It exercises all four levers, the Entra ↔ Google identity bridge the reference calls load-bearing (DATA-ID.1), and the cross-cloud evidence path. The trade-off: Google Cloud audit logs reach Sentinel through Microsoft's own connector, so the custom-connector part of the design is exercised less. (b) is the recommended second surface for that reason. |
| D-2 | Entra licensing for Mode-2 users | Stay on Free (reduced Lever 1) or P1 for a pilot group | **P1 for the pilot group.** Without Conditional Access, Lever 1 and the browser network lever are both weak, and the reference's contain action ("revoke identity") is slower. |
| D-3 | Network lever for browser surfaces | Defender for Cloud Apps session control; a secure web gateway; nothing (register a gap) | Defender for Cloud Apps if licensed. Otherwise register a blind spot (no boundary DLP for browser traffic) with an owner and a sunset date. |
| D-4 | Where surface rows live | Extend `infra/agents.yaml`; a new `infra/surfaces.yaml` | **New `infra/surfaces.yaml`**, one row per surface and plane, with the same schema family. Agents are infrastructure the platform deploys; surfaces are vendor tenants it governs. Both compile into one generated Gateway Control Manifest (§4.1). |
| D-5 | Vendor API credentials | Key Vault secret set by the vendor-tenant owner; workload identity federation where the vendor supports it | Federation where offered. For Gemini Enterprise this is possible: the connector's Azure managed identity federates into a GCP **workload** identity pool and impersonates a read-only service account, so **no service-account key exists** (VERIFY-G-3). For vendors without federation: a Key Vault secret named by a variable and set by the owner (never in Git or Terraform state), read through the `/keyvault` facade, registered as an exception to the secretless principle. |
| D-6 | Attested-record table | Extend `StssTurnEnvelope_CL`; a sibling table plus a union function | **Sibling table `StssAttestedEnvelope_CL`** with the shared core columns, plus a KQL function `StssEnvelope()` that unions both with `gateway_mode`. A turn and a vendor event are different units; one table would force nulls into half its columns. The union function gives the reference its one view. |
| D-7 | Accountable owner | — | Name the **Gateway Owner** (§7.16) before Phase 2; each surface row also names a business owner. |

---

## 4. Target design

### 4.1 Overview

```text
 Users ── Entra SSO (+ Conditional Access with P1) ──► Vendor surface (vendor runtime, NOT routable)
   │                                                     │  posture locked as code
   │  Mode 1 surfaces: unchanged                         │  (no-train / ZDR, residency, SSO-only)
   ▼                                                     │
 Front Door ► APIM ► agents ► MCP                        │ vendor Admin / Compliance / Usage APIs
                                                         ▼
 ┌─ Mode-2 plane in the STSS subscription (new) ───────────────────────────────────────────────┐
 │  caj-<prefix>-m2-connector-<vendor>  (ACA job, every 5–15 min, own managed identity)       │
 │     ├─ pulls events since its cursor; cursor in Table storage (via /tables)                 │
 │     ├─ normalises each to the attested envelope (gateway_mode=attested,                    │
 │     │   gateway_product=<vendor>_hosted, surface, plane, actor, residency, event)          │
 │     └─ uploads through dce-<prefix>-audit ► dcr-<prefix>-attested ► StssAttestedEnvelope_CL │
 │  caj-<prefix>-m2-posture  (ACA job, hourly)                                                │
 │     └─ reads the vendor's config, diffs it against surfaces.yaml's baseline,               │
 │        emits posture_ok | posture_drift records                                            │
 │  Vendor credentials: Key Vault secret set by the tenant owner, read via /keyvault          │
 │  Egress: Container Apps subnet ► allow-list of the vendor's API endpoints only             │
 └────────────────────────────────────────────────────────────────────────────────────────────┘
                                                         │
                                                         ▼
 Sentinel (same workspace)
   StssEnvelope() = StssTurnEnvelope_CL (inline) ∪ StssAttestedEnvelope_CL (attested)
   rules: posture drift · evidence-feed loss or lag · residency mismatch · unsanctioned actor
          · Restricted-tier policy breach
   playbook ► approval ► kill switch "surface" contain:
          disable the vendor app's sign-in in Entra · remove assignments · rotate/revoke vendor keys
          · block the vendor endpoint on the egress allow-list
```

### 4.2 Surface registry and the Gateway Control Manifest

`infra/surfaces.yaml` holds one row per surface and plane (§2.5.2). Proposed schema:

```yaml
surfaces:
  gemini_enterprise:
    display_name: Gemini Enterprise
    owner: <business owner>
    catalogue_id: M2-08                   # reference class: Google Gemini app / Workspace AI surfaces
    plane: reasoning                      # orchestration | reasoning | grounding | action | voice
    gateway_mode: attested                # inline | attested
    gateway_product: google_hosted
    vendor_tenant: {gcp_project: <project id>, app: <Gemini Enterprise app id>, location: <global|us|eu>}
    onboarding: {q1: false, q2: false, q3: true, decided: 2026-12-01, record: <link>}
    sensitivity_ceiling: internal         # never restricted on a Mode-2-only surface (N-5); see §4.9
    identity:
      federation: workforce_identity_federation   # Entra -> Google, no Google-local accounts
      enterprise_app: <app name>          # created in infra/access
      assignment_group: stss-m2-gemini-users
      conditional_access: <policy name>   # requires Entra ID P1 (D-2)
    network:
      browser: defender_for_cloud_apps | none   # D-3
      server_side_allow_list: [<Google API hosts the connector calls>]
    posture_baseline:                     # compared by the posture job (§4.4, §4.9)
      data_access_audit_logs: enabled
      app_location: <multi-region>
      connectors_allowed: [<approved data store connectors only>]
      external_sharing: disabled
      iam_users: assignment_group_only
    evidence:
      connector: google
      feeds: [cloud_audit_admin_activity, cloud_audit_data_access, iam_policy]
      max_lag_minutes: 30
    control_of_record:
      identity: entra
      audit: vendor_audit_feed
      pii_masking: none                   # no STSS mask on this surface; declared, not hidden
    explainability_ceiling: posture_and_citations_only
```

The Terraform root reads it alongside `agents.yaml` and generates **`gateway-control-manifest.json`**,
one file covering both modes. The file is published as a build artefact and served from
`/governance/surfaces` beside `/governance/agents`. CI fails if:

- a surface has no onboarding record, or Q3 is false without a blind-spot entry (escalation);
- `gateway_mode: attested` with `sensitivity_ceiling: restricted` (the absolute backstop, N-5);
- `control_of_record` is missing for a control the surface duplicates;
- a feed has no connector, or a connector has no `max_lag_minutes`.

### 4.3 Lever 1 — Identity

In `infra/access/` (applied by operators, like the rest of people and access):

- One Entra enterprise application per vendor surface, with SAML/OIDC SSO configured to the
  vendor's tenant. The vendor tenant enforces SSO-only (posture baseline, §4.4).
- Assignment required. Group-based assignment and Conditional Access require P1 (D-2). On Free,
  assignment is per user, from a people file reviewed like the existing ones.
- SCIM provisioning and deprovisioning to the vendor where it supports it (VERIFY-M2-2 for the
  tier needed). Offboarding a person in Entra removes their vendor account.
- Deprovisioning evidence: Entra audit logs (sign-in, provisioning) already flow to the
  workspace through diagnostic settings. Add the provisioning log category if it is not present.

### 4.4 Lever 3 — Posture as code

- The baseline lives in `surfaces.yaml` (`posture_baseline`) and is reviewed by pull request.
- `caj-<prefix>-m2-posture` (hourly) calls the vendor's admin/config API through its connector
  client, compares the live configuration with the baseline field by field, and writes one
  attested record per surface per run: `event = posture_ok` or `posture_drift` with the
  differing fields (values, never secrets).
- Sentinel rule `m2-posture-drift`: any `posture_drift` → incident, severity from the field
  (residency or retention drift = High).
- The job only reads posture. It never changes the vendor tenant. Remediation is a person, or the
  contain action (§4.6).

### 4.5 Lever 4 — Evidence connectors

One connector package per vendor under `backend/mode2/connectors/<vendor>/`, sharing a small
core in `backend/mode2/core/`:

| Concern | Design |
|---|---|
| Runtime | Container Apps job on a schedule, its own user-assigned managed identity, image `mode2/connector-<vendor>` |
| Cursor | Last event time / page token per feed in a table `m2cursors` (through `/tables`); a run resumes from the cursor; at-least-once delivery, deduplicated on the vendor's event ID |
| Normalisation | Vendor event → attested envelope: `gateway_mode`, `gateway_product`, `surface`, `plane`, `event_type`, `actor_oid` (matched to Entra by UPN/email), `vendor_event_id`, `occurred_at`, `ingested_at`, `lag_seconds`, `residency` (for Anthropic, the `inference_geo` field of the Usage & Cost API), `sensitivity_ceiling`, `control_of_record`, `raw_ref` (pointer, not content) |
| Upload | Logs Ingestion API through the existing DCE, a new DCR `dcr-<prefix>-attested`, stream `Custom-StssAttestedEnvelope_CL` |
| Content | Metadata only. Vendor feeds carry no inference content (§7.13), and the connector never stores prompts or answers even where a feed offers them |
| Health | A heartbeat record per run (`event = feed_heartbeat`, counts, newest event age); Sentinel rule `m2-feed-loss` when no heartbeat for 2 × schedule or newest age > `max_lag_minutes` |
| Day one | Evidence must exist before users do. Gemini Enterprise: Data Access audit logs are off by default and the log sink exports only what happens after it exists. claude.ai (Phase 5): the Compliance Activity Feed has **no backfill** (§2.5.5). In both cases, enable evidence before assigning users |

KQL in `infra/modules/audit_envelope/kql/` (extending, not replacing):

- `StssEnvelope()`: union of the Mode-1 turn envelope (projected to the common core, with
  `gateway_mode = "inline"`, `gateway_product = "apim"`) and `StssAttestedEnvelope_CL`.
- `StssSurfacePosture()`: the latest posture record per surface.
- `StssFeedHealth()`: lag and heartbeat per feed.

### 4.6 Detection and containment (kill switch, Mode-2 half)

The reference's kill switch has the same scopes in both modes but a different action (§7.15).
Mode 1 stops the call at the choke point. Mode 2 contains: it revokes identity and cuts the
network, which is the four levers run in reverse.

- **New scope `surface`** in `stss_kill_switch` (`SCOPES` gains `"surface"`; the manifest gains
  `SurfaceEntry` validated against the generated Gateway Control Manifest).
- **State store:** surface kills are recorded in a Table (`m2contain`) through `/tables`, not in
  the APIM named value (B-4). APIM never sees Mode-2 traffic.
- **Contain actions** (each idempotent, each logged as a security event, each reversible):
  1. disable sign-in on the vendor enterprise app's service principal (`accountEnabled = false`),
     which works on Entra ID Free;
  2. with P1, a Conditional Access block policy for the app (faster and auditable);
  3. revoke or rotate the vendor API keys STSS holds, through the vendor's admin API where it
     allows it;
  4. remove the vendor's endpoints from the server-side egress allow-list.
- **Authority:** engage by an operator through the CLI, or by the Sentinel playbook after a
  person approves, the same model as the existing automatic containment. Release is always a
  person.
- **Rights:** the contain identity needs Graph permission to update the one service principal and
  write access to the `m2contain` table and the allow-list. Grant it in `infra/access`
  (operator-only), scoped as narrowly as Graph allows (VERIFY-M2-4).
- **Response tiers** (§7.18): Low = alert only; Medium = tighten (remove high-risk users from
  assignment, raise the feed polling rate); High = contain. DSPM findings, if Purview is
  adopted later, feed the same playbook.

### 4.7 Governance registers

Kept in the repository as reviewed files and published to the governance API:

- **Onboarding decision records** (`docs/governance/surfaces/<surface>.md`): the Q1/Q2/Q3 answers
  with evidence, the mode, the tier ceiling, the owner.
- **Control-of-record register:** generated from `surfaces.yaml` `control_of_record` blocks.
- **Blind-spot register** (`docs/governance/blind-spots.md`): every residual risk the reference
  names for the onboarded surface (no inference content, no backfill, evidence lag, posture-drift
  delay), plus the local blind spots of this plan (B-1, B-2 while unresolved). Each entry has an
  owner, a review date and either a resolution or an accepted-risk sunset date. A surface that
  fails Q3 (for example Claude Cowork, M2-02) gets an entry here and is **not** onboarded.

### 4.8 The Restricted backstop

The reference's absolute rule (N-5) is that Restricted-tier data never rides a Mode-2-only surface.
Mode 2 cannot enforce this inline, so the plan enforces it at the three points it can reach:

1. **Policy:** the manifest's `sensitivity_ceiling` can never be `restricted` for an attested
   surface (a CI failure).
2. **Identity:** the assignment group excludes users whose role handles Restricted data (owner
   decision, recorded in the onboarding record).
3. **Detection:** where Purview sensitivity labels or DSPM signals exist, a Sentinel rule raises an
   incident when a Restricted label appears in activity on the surface. Where neither exists,
   this is a blind-spot entry.

### 4.9 First surface: Gemini Enterprise (decided 2026-12-01)

**What is wrapped.** The Gemini Enterprise app and the agents Google ships with it, as users would
use them, in the GCP project STSS owns. The pilot's own agents stay on Azure. No STSS-built agent is
deployed to Gemini Enterprise or Agent Engine, because that would be Mode 1 on the Vertex plane,
not Mode 2 (§1, Non-goals).

**Onboarding (§2.3.2).** Q1: no, inference and orchestration run on Google's infrastructure. Q2:
no, STSS cannot force the app's model calls through an STSS endpoint. Q3: yes, *if* the checks below
show that Google exposes enough identity, posture and audit data (VERIFY-G-2). The result is
**Mode 2, `gateway_product = google_hosted`.**

**Access needed.** Owner on the GCP project covers the project-level work: enabling audit logs,
IAM bindings, the Pub/Sub export, a workload identity pool and service accounts, and the Gemini
Enterprise app settings. Workforce identity federation pools, organization policies and
organization-level log sinks are created at the **organization** level. If the project has no
organization, or Owner does not extend to it, those parts need an org admin, or a reduced form
recorded as a blind spot (VERIFY-G-1).

| Lever | Gemini Enterprise binding | Notes |
|---|---|---|
| 1. Identity | Entra is the identity provider: **workforce identity federation** (an Entra OIDC/SAML app → a Google workforce pool), or Entra → Cloud Identity SSO with provisioning, whichever Gemini Enterprise supports for this tenant (VERIFY-G-1). The assignment group in Entra decides who reaches it. Google IAM grants the Gemini Enterprise user role only to the federated principal set of that group. No Google-local accounts. | With Entra ID P1, Conditional Access applies to the Entra app at sign-in. |
| 2. Network | Browser traffic: Conditional Access + Defender for Cloud Apps session control if licensed (D-3), else a blind spot. Server-side: the connector's egress allow-list covers only the Google APIs it calls. Where available, VPC Service Controls around the project limit which data the app's connectors can reach (VERIFY-G-4). | Boundary DLP on browser traffic is out of reach without an SSE product. |
| 3. Posture | The posture job reads the project's audit-log config (Data Access logs on for the Gemini Enterprise and Discovery Engine services), the IAM policy (only the federated group holds user roles), the app's location, the enabled data-store connectors and sharing settings through the Google APIs, and diffs them against `posture_baseline`. | The exact configuration API surface is VERIFY-G-2. |
| 4. Evidence | Google Cloud **Admin Activity** audit logs (always on) and **Data Access** audit logs (off by default, so **enable them before users are assigned**) for the services behind Gemini Enterprise, plus IAM policy changes. Export through a log sink → Pub/Sub. Ingest either with Microsoft Sentinel's Google Cloud Platform audit-logs connector or with this plan's connector job (`connectors/google`) pulling Pub/Sub and writing attested envelopes. | **Recommended:** the Sentinel connector for raw logs (`GCPAuditLogs`), plus a small normaliser job that turns them into `StssAttestedEnvelope_CL` rows so `StssEnvelope()` stays one view (VERIFY-G-5). |
| Contain | (1) Disable sign-in on the Entra app (works on Free); (2) remove the federated group's IAM binding for Gemini Enterprise users; (3) with P1, a Conditional Access block; (4) disable the provider in the workforce pool as the last resort (it affects every federated Google access). | Actions 2 and 4 run with a GCP service account the contain job impersonates through workload identity federation, with IAM admin on this project only. |
| Residency | Record the app's location (for example a US or EU multi-region) in the envelope as `residency`. Gemini residency in Canada is partial in the reference (§4 item 2, VERIFY-4). Until it is confirmed, the surface's `sensitivity_ceiling` stays at **Internal**. | That is lower than claude.ai's Confidential, on purpose: residency cannot be proven today. |

**Secretless across clouds.** The connector, posture and contain jobs run on Azure with managed
identities. Each one federates into a GCP **workload** identity pool (trusting the STSS Entra tenant
and that identity's object ID) and impersonates one GCP service account with only the roles it needs:

- **Connector:** Pub/Sub subscriber.
- **Posture job:** IAM and logging viewer, plus read on the Gemini Enterprise configuration.
- **Contain job:** IAM admin on the project.

No service-account key is created. An organization policy that blocks key creation should be in
place if the org admin can set it.

**Terraform.** GCP resources live in a new configuration `infra/gcp/`. It uses the Google
provider and its own state, applied by operators, the same model as `infra/access/`. It holds:

- the workload identity pool, its providers and the service accounts;
- the log sink, Pub/Sub topic and subscription;
- the IAM bindings and the audit-log config.

The platform configuration takes the pool's audience and service-account emails as variables.

**Blind spots to register on day one:**

- **No inline control:** prompts and answers inside Gemini Enterprise are not inspected by STSS.
- **Content visibility:** whether Data Access logs carry prompt content, or only that an action
  happened, depends on the service (VERIFY-G-2). The connector keeps metadata only either way.
- **Residency:** not Canada until VERIFY-4 closes.
- **Data-store connectors:** the app's grounding connectors (Drive, SharePoint and others) can
  widen what it reads. Only approved connectors are allowed (posture), but their content is not
  inspected.
- **Lag:** Pub/Sub export, then ingestion, then normalisation; set `max_lag_minutes` from the
  measured lag.

---

## 5. Development plan

Phases are ordered by dependency. Each phase ends with its exit evidence.

### Phase 0 — Decisions and prerequisites

- Close D-2 to D-7 (D-1 is decided: Gemini Enterprise). Confirm who can act at the Google Cloud
  organization level for this project.
- Confirm VERIFY-G-1, G-2, G-3 and G-5 against current Google and Microsoft documentation. They
  decide the identity path and the evidence path. In a sandbox, sign in once and read the audit
  logs it produces to see what Gemini Enterprise records.
- **Exit:** a signed decision record; the identity and evidence paths confirmed; the Gateway
  Owner named.

### Phase 1 — Shared foundations (both modes)

| Work item | Location |
|---|---|
| Envelope contract: add `gateway_mode`, `gateway_product`, `surface`, `plane`, `sensitivity_ceiling`, `control_of_record` to the envelope schema (1.1); the curator writes `inline` / `apim` for Mode-1 turns | `backend/audit_envelope/schema/`, `infra/modules/audit_envelope/kql/` |
| `StssAttestedEnvelope_CL` table, `dcr-<prefix>-attested`, the `StssEnvelope()` union function | `infra/modules/audit_envelope/` |
| `infra/surfaces.yaml` schema, loader, and the generated `gateway-control-manifest.json` with its CI checks (§4.2) | `infra/`, `backend/tests/test_surface_registry.py` |
| `/governance/surfaces` served by APIM, like `/governance/agents` | `infra/modules/kill_switch` |

**Exit:** a dev turn's envelope carries `gateway_mode = inline`; a hand-written test record in
`StssAttestedEnvelope_CL` shows up in `StssEnvelope()`; CI fails on a Restricted attested row.

### Phase 2 — First surface: identity, posture, evidence

| Work item | Location |
|---|---|
| Entra app for the Google federation, assignment group and its people file | `infra/access/` |
| GCP side: workforce pool or SSO, workload identity pool and service accounts, audit-log config (Data Access on), log sink → Pub/Sub, IAM bindings for the federated group | `infra/gcp/` (new, operator-applied) |
| Sentinel Google Cloud Platform audit-logs connector on the workspace | `infra/modules/monitoring` |
| `backend/mode2/core` (cursor, normaliser base, uploader, heartbeat) and `backend/mode2/connectors/google` (normalise `GCPAuditLogs` rows, or pull Pub/Sub directly, into attested envelopes) | `backend/mode2/` |
| Posture job and the baseline comparison | `backend/mode2/posture/` |
| Terraform module `mode2`: the jobs, their identities and roles, the Key Vault secret reference, the `m2cursors` table, the egress allow-list entries | `infra/modules/mode2/` (count on `mode2_enabled`) |
| Images in the CI build matrix and `deploy.yml` | `.github/workflows/` |

**Exit:** attested records with residency arrive within `max_lag_minutes`; the posture job
reports `posture_ok`; changing one baseline field in a test tenant produces `posture_drift`.

### Phase 3 — Detection and contain

| Work item | Location |
|---|---|
| Sentinel rules: posture drift, feed loss or lag, residency mismatch, unsanctioned actor (vendor actor with no matching Entra user), Restricted policy breach | `infra/modules/monitoring` or `infra/modules/mode2` |
| `surface` scope, `SurfaceEntry`, the `m2contain` store, the contain actions, the CLI verbs | `backend/kill_switch/stss_kill_switch/` |
| Playbook mapping: Mode-2 incidents → approval → contain | `infra/modules/kill_switch_automation` |
| The Mode-2 contain drill (the Mode-2 half of POC-3): engage, measure time to sign-in blocked, release | runbook in `docs/demo-runbooks/` |

**Exit:** a drill record showing contain within the agreed SLA and a clean release; every
action is visible as a security event in Sentinel.

### Phase 4 — Network lever and registers

- Defender for Cloud Apps session policy for the surface, or the blind-spot entry (D-3).
- The server-side egress allow-list enforced on the Container Apps subnet (default-deny egress
  for the Mode-2 jobs' subnet or workload profile). Deny other destinations and alarm on denied
  attempts. This also lays the ground for Mode-1 gap G-09.
- Onboarding record, control-of-record register and blind-spot register published.

**Exit:** a connector cannot reach any host outside its allow-list (tested); the registers are
reviewed and signed by the Gateway Owner.

### Phase 5 — Second surface and PRG evidence

- Onboard a second surface to prove the design is vendor-neutral. The recommendation is
  claude.ai Enterprise (M2-01): it needs the custom connector over the Admin, Compliance Activity
  Feed and Usage & Cost APIs (no backfill, so enable the feed on day one), which Gemini Enterprise
  did not exercise. Microsoft 365 Copilot (M2-06, Purview audit) is the alternative if licensed.
- Assemble PRG evidence (§10) and run POC-4 end to end.

**Exit:** two surfaces in `StssEnvelope()` beside the Mode-1 turns; POC-4 and the Mode-2 half of
POC-5 signed off.

---

## 6. Deployment plan

### Configuration split

| What | Configuration | Applied by |
|---|---|---|
| `mode2` module: jobs, identities, roles, tables, DCR, egress rules, Sentinel rules | Platform (`infra/`) | CI/CD (`cd.yml`), like every platform change |
| Enterprise apps, SSO, assignments, SCIM, Conditional Access, the contain identity's Graph rights | Access (`infra/access/`) | Operators only, from reviewed people files on `main` |
| GCP side for Gemini Enterprise: identity federation, workload identity pool, service accounts, audit-log config, log sink, Pub/Sub, IAM bindings | GCP (`infra/gcp/`, own state) | Operators with Owner on the project (and an org admin for organization-level parts, VERIFY-G-1) |
| Vendor API credentials, only for vendors without federation | Key Vault secret named by `mode2_<vendor>_secret` | The vendor-tenant owner, by hand, never in Git or state |
| Vendor tenant posture | The vendor's admin console, matched to `posture_baseline` | The vendor-tenant owner; drift is detected, not auto-corrected |

### Order on a stage (first rollout in dev)

1. Platform apply with `mode2_enabled = false`: Phase 1 (schema, table, DCR, union function,
   manifest generation). This is safe to ship with no surface.
2. Access apply: the enterprise app with SSO and assignment, still **unassigned** to users.
3. Operators apply `infra/gcp/`: federation, service accounts, **Data Access audit logs on**, the
   log sink and Pub/Sub. The tenant owner locks the Gemini Enterprise settings to the baseline. Turn
   evidence on before access: events before the sink exists are not exported. For a vendor without
   federation, the owner sets its secret in Key Vault here, and enables any feed without backfill
   (claude.ai's compliance feed).
4. Platform apply with `mode2_enabled = true`: jobs, identities, rules. Deploy the connector images.
5. Verify (checklist below), then assign the pilot user group. The surface is open from
   this point.
6. Run the contain drill before widening the group.

### Verification checklist

- [ ] `StssFeedHealth()` shows each feed with a heartbeat and lag below `max_lag_minutes`.
- [ ] `StssSurfacePosture()` shows `posture_ok`.
- [ ] A test sign-in by a pilot user appears as an attested record with the user's Entra oid.
- [ ] A usage record carries the residency field.
- [ ] `StssEnvelope()` returns both inline and attested rows.
- [ ] The Sentinel rules are enabled and each has fired once in a test.
- [ ] The contain drill met its SLA; release restored access.

### Rollback

- Remove the user assignment (access apply), which closes the surface to users without losing
  evidence.
- Set `mode2_enabled = false` to remove the jobs. The table and its data stay (retention policy),
  and so does the record of what happened.
- Never delete the attested table or its DCR during a rollback. Evidence that is lost cannot be
  recreated, because the vendor feed does not backfill.

---

## 7. Testing

| Level | What | Where |
|---|---|---|
| Unit | Normalisers against recorded vendor payload fixtures (redacted); cursor and dedupe; posture diff; manifest generation and its CI rules; the `surface` scope and contain actions with fakes | `backend/tests/mode2/`, `backend/tests/test_surface_registry.py` |
| Contract | Every attested record validates against the envelope schema 1.1; `StssEnvelope()` projections type-check in KQL | `backend/tests/audit_envelope/`, `run_kql.py` |
| Integration (dev) | A connector run against the real vendor tenant; posture drift by changing one setting in a test tenant; feed-loss detection by stopping the job | new phase in `scripts/test.sh` (run by hand against Azure, like phases 6 and 8) |
| Drill | Mode-2 contain: engage, time to effect, release, evidence in Sentinel | runbook, recorded result |

The Mode-1 suites must stay green. Phase 1 changes the envelope schema version, so the
curator's tests are updated in the same change.

---

## 8. Operations

- **Runbooks** (`docs/demo-runbooks/` or a new `docs/runbooks/mode2/`): onboard a surface; rotate
  a vendor credential; respond to posture drift; respond to feed loss; contain and release.
- **Alerts:** the Sentinel rules of Phase 3, plus job failure alerts on the connector and posture
  jobs (reuse the monitoring module's job-failure pattern).
- **Cost:** two small scheduled jobs per vendor and a low ingestion volume (metadata only).
  Track it with the existing budget alert.
- **Review cadence:** the Gateway Owner reviews the blind-spot register monthly and the
  onboarding records when a vendor changes its APIs or plan.

---

## 9. Ownership (RACI, after §7.16)

| Domain | Accountable | Responsible | Consulted | Informed |
|---|---|---|---|---|
| Mode 2 overall, manifest, registers | Gateway Owner | Platform engineering | CISO, Compliance & Privacy | Executive sponsor |
| Vendor tenant posture and credentials | Surface business owner | Vendor-tenant admin | Gateway Owner, Security | CISO |
| Identity lever (apps, assignment, CA) | Identity Lead | Operators | Gateway Owner | CISO |
| Detection and contain | Incident Commander (per incident) | Security, Gateway Owner | Compliance & Privacy | Business owner |
| Network substitution posture | Security / Network | Platform engineering | Gateway Owner | CISO |

---

## 10. PRG and proof-of-concept mapping

| PRG row / POC | Commitment | Evidence this plan produces | Phase |
|---|---|---|---|
| N-1 (P0) | Mode-2 vendor evidence connectors | Google Cloud audit logs (Data Access on before access) in Sentinel and normalised; feed-health view; the claude.ai custom connector in Phase 5 | 2, 5 |
| N-5 (P0) | Restricted never on Mode 2 | CI rule on the manifest; assignment exclusion; detection rule or a blind-spot entry | 1, 3 |
| N-6 (P0) | Mode-2 network-substitution posture | Identity and network levers, posture-as-code drift alarms | 2, 4 |
| N-7 (P0) | Escalation process and standing blind-spot register | Onboarding records, blind-spot register, review cadence | 4 |
| N-3 (P0) | Envelope contract across both modes | Schema 1.1, `StssEnvelope()` | 1 |
| STSS-9.3 (P0) | DSPM → gateway response, Mode-2 contain tier | Playbook tiers; contain actions | 3 |
| ADD-4 / STSS-9.6 (P0) | Two-mode kill switch, drilled | Mode-2 contain drill record | 3 |
| POC-3 | Two-mode kill-switch drill | Mode-2 half (the Mode-1 half is in the TDD v2 plan) | 3 |
| POC-4 | Mode-2 attestation wrap | Phases 2–4 end to end | 5 |
| POC-5 | Unified envelope across both modes | Mode-2 half | 1, 2 |

---

## 11. Risks, honest limits and VERIFY items

### What Mode 2 will not do

These limits come from the reference itself (§2.3.4, §7.13) and stay true after this plan:

- It cannot block an individual call or inspect content inside the vendor's runtime.
- Evidence lags the event by minutes to hours, and posture drift is detected after it happens.
- The vendor feeds prove that events happened and that posture held, not what the model
  reasoned. Explainability is capped at what the vendor exposes.

### Risks

| Risk | Mitigation |
|---|---|
| The vendor changes or rate-limits its APIs | Contract tests on recorded fixtures; feed-loss alerts; a vendor-API watch in the review cadence |
| Evidence lost before the connector runs (no backfill) | Deployment order step 3: the feed is enabled before the surface opens; heartbeat alerts |
| Actor matching fails (vendor email ≠ Entra UPN) | Match by SCIM-provisioned ID where available; unsanctioned-actor rule surfaces mismatches |
| Contain is slower than an incident needs on Entra Free | P1 Conditional Access block (D-2); a measured SLA in the drill |
| A vendor admin credential is a secret in the secretless platform | Federation where offered; Key Vault with owner-only write; a rotation runbook; a registered exception |
| The surface is opened before its levers are live | The surface stays unassigned until the verification checklist passes |

### VERIFY items

Each must be confirmed against current vendor and Microsoft documentation before the phase
that depends on it.

| # | Confirm | Blocks |
|---|---|---|
| VERIFY-M2-1 | The Anthropic Admin, Compliance Activity Feed and Usage & Cost APIs: plan tier, authentication method, event types, rate limits, and the residency field (`inference_geo`) | Phase 5 |
| VERIFY-M2-2 | Entra SCIM provisioning to the chosen vendor, and which Entra licence tier it needs | Phase 2 |
| VERIFY-M2-3 | Defender for Cloud Apps session control for the vendor's web app, and its licensing | Phase 4 |
| VERIFY-M2-4 | The narrowest Graph permission that lets the contain identity disable sign-in on one service principal | Phase 3 |
| VERIFY-M2-5 | Default-deny egress for a Container Apps environment or workload profile (NSG / Azure Firewall / UDR) without breaking Entra, ACR and the gateway | Phase 4 |
| VERIFY-M2-6 | Purview audit coverage and licensing for Microsoft 365 Copilot interactions | Phase 5 |
| VERIFY-G-1 | How Gemini Enterprise accepts a third-party identity provider (workforce identity federation or Cloud Identity SSO), and whether the project has an organization in which project Owner can create the pool, org policies and sinks | Phase 2 |
| VERIFY-G-2 | Which Gemini Enterprise and agent actions appear in Admin Activity and Data Access audit logs, with which fields (user, agent, data store, prompt metadata or content), and which configuration APIs expose the app's settings | Phase 2 |
| VERIFY-G-3 | Azure managed identity → GCP workload identity pool → service-account impersonation, for a Container Apps job | Phase 2 |
| VERIFY-G-4 | VPC Service Controls support for the services behind Gemini Enterprise, and its effect on the app's data-store connectors | Phase 4 |
| VERIFY-G-5 | Microsoft Sentinel's Google Cloud Platform audit-logs connector: its setup (Pub/Sub, federation, no key), table schema and lag | Phase 2 |

---

## 12. Acceptance criteria

Mode 2 is done for this pilot when:

1. One vendor surface (D-1) is reachable only through Entra SSO by an assigned group, with its
   posture locked to the baseline and checked hourly.
2. Its evidence arrives in `StssAttestedEnvelope_CL` within `max_lag_minutes`, with residency, and
   appears beside Mode-1 turns in `StssEnvelope()`.
3. Posture drift, feed loss and residency mismatch each raise a Sentinel incident.
4. A surface contain, engaged by an operator and by the approved playbook, blocks sign-in within
   the agreed SLA and is released by a person, with every step in Sentinel.
5. The manifest's CI checks reject a Restricted attested surface and an onboarding without a
   record.
6. The onboarding record, control-of-record register and blind-spot register are published
   and signed by the Gateway Owner.
7. Evidence for N-1, N-5, N-6, N-7 and POC-4 is filed.

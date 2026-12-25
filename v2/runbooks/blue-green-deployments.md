# Blue-green delivery

**Bootstrap must be reviewed before enabling `DEVELOPMENT_BLUE_GREEN_BOOTSTRAPPED`.**
Production uses the same release phases behind `PRODUCTION_BLUE_GREEN_BOOTSTRAPPED`.
Both flags are enabled (development since 2026-09-17, production since
2026-09-18). The production planner stages immutable objects and saves the exact
preparation plan; the protected migration workflow revalidates that plan, applies
compatible migrations, and validates the candidate. **Production then waits for
Ryan to approve cutover.** Green stays running as the candidate while blue keeps
serving ordinary traffic (the colors alternate on subsequent releases).
Production claims remain the existing numeric deployment IDs.

The bootstrap binary-plan gate admits only development plans unless given
`--environment production`.

## Architecture

```mermaid
flowchart LR
  Browser[Ordinary requests] --> Primary[CloudFront primary + WAF]
  Runner[Test runner with SSM header] --> Primary
  Primary -->|ordinary requests| Active[Active published Lambda + pinned AgentCore endpoint]
  Primary -->|matching header| Staging[Native CloudFront staging]
  Staging --> Candidate[Inactive published Lambda + pinned AgentCore endpoint]
  Private[Private API Gateway] --> Active
  Primary --> Assets[S3 bucket-root /releases/release-id/*]
  Staging --> Assets
  Active --> Shared[Shared database and session table]
  Candidate --> Shared
```

The header value is read from SSM `/nova-toll/development/candidate-header` into
runner memory. Never print it or upload private plans as evidence. WAF redacts
it. CloudFront may fall back to primary, so candidate checks verify the actual
Lambda ARN/version, runtime ARN/version/endpoint, and runtime-emitted release ID.
[CloudFront considerations](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/continuous-deployment-quotas-considerations.html)

## Release state

| Phase | Action | Failure behavior |
|---|---|---|
| Bootstrap | Review exact development identities, permissions, resource moves, proxy allocations, protected traces and saved plan | Ordinary release gates still reject moves |
| Prepare | Gate one saved inactive-slot plan; run approved compatible migrations under the fixed migration role; re-assume delivery and apply that exact plan | Ordinary routing stays active |
| Validate | Readiness, grounded terminal answer, guardrail rejection, archive redaction, origin/session/reset, assets and actual identity; absent/wrong headers reach primary | No promotion |
| Approve (production) | Persist the exact prepared state in the existing private, versioned recovery record; wait for Ryan's `production-cutover` approval | Candidate remains running; public/private traffic remains on the active slot |
| Promote | Recheck claim, evidence and state; persist recovery record; apply a separate routing-only plan | Inspect state and attempt one fresh restoration plan |
| Observe | Wait for public/private deployment; five core probes one minute apart, each with a 60-second deadline | Two consecutive failures trigger one rollback; the final two probes must both pass, otherwise restore once |
| Recover | Fresh gated Terraform plan restores retained public/private routing; verify both streamed answers and retained assets | Report recovery separately; deployment remains failed |
| Complete | Record active/previous identities and keep the previous slot | After observation, cancellation or runner loss, use manual recovery |

Preparation admits verified code-only updates to the fixed loader
and cost Lambdas, plus the existing reviewed billing changes and
the pinned annotation-only CloudFront transition in either environment.
Other active-slot, primary-routing, IAM, network, scheduled-job and shared
configuration changes require a separate infrastructure review.
Promotion/recovery reject artifacts or unrelated changes. Drift exceptions include
the reviewed chat function finishing publication (`IN_PROGRESS` to `DEPLOYED`)
and a revision-only refresh of the fixed primary distribution, with all configuration
unchanged. Other drift, unexpected moves and uncertain routing targets are rejected.
A retry may reuse the identical
inactive descriptor but cannot change artifacts under its release ID.

**Shared code stays installed when application routing rolls back.** Preparation
approval authorizes those immediate shared-component effects and compatible
migrations; the later production cutover approval authorizes application routing.
Before preparation apply, the trusted gate requires the reviewed package hashes,
unchanged schema contracts and serving baseline in
`v2/scripts/shared-package-compatibility.json`. Its `baseline` and
`development_baseline` name the release each environment must be serving before a
preparation that changes shared components; from any other serving release that
preparation fails with `shared_compatibility`. CI also re-runs the `baseline`
release's database contracts. Preparation checks compatibility
before migrations and repeats the check before applying the saved plan.
An already-completed preparation retains these verified packages without needing
to repeat that transition from the original baseline. Extending it requires
review and focused compatibility tests; do not replace the baseline merely to
silence a gate. Credential-free CI exercises old/new loader events,
the independently scheduled costs handler, and the retained
database contracts against the disposable upgraded schema.

The trusted PR plan, initial preparation and saved-plan revalidation share the
same package checks. The development manifest further limits allowed mutations;
it does not grant blanket permission. Credentialed PR jobs execute policy from
main, so a policy PR proves its new behavior through credential-free tests until
merge. A retained-slot PR plan cannot prove state-dependent inactive-slot
preparation or a future partial-application retry.

On any partial preparation, create a **fresh plan against current state** and
reuse the verified immutable release objects. Never reapply the stale plan,
delete the release identity, or overwrite an immutable object to force rebuilding.
Authority-bearing no-ops undergo the same identity and hash checks.

After preparation and again before cutover, bounded Lambda configuration reads
verify all four fixed identities, package hashes, `Active` state and `Successful`
update status, including updates completed by earlier attempts. Existing exact
`lambda:GetFunctionConfiguration` permissions are a prerequisite; missing access
must be reviewed, never addressed by broadening IAM. These checks do not invoke
business handlers. Private delivery context retains the expected identities and
compatibility baseline. Failure summaries mark each shared component `verified`,
`failed`, or `unknown`; shared readback failure does not prevent attempting routing
recovery. A `recovered` routing result never claims shared code or schema restoration.

Only fixed component/phase/action/field labels and unknown-resource counts appear
in mutation summaries. Plans, arbitrary resource addresses, values and exception
text remain private. The last pre-fix development failure preceded migrations
and Terraform apply; its exact rejected resource was not confirmed.

Descriptors freeze versioned S3 artifacts, configuration and asset prefixes;
release-state output records actual published versions. Promotion only changes
active selection. Private API Gateway invokes the selected slot's `live` alias,
pinned to its published version without weighted alias routing.

Both retained pages reference `/releases/<id>/*` on the bucket-root origin.
Document caching is disabled. Shared reports keep their existing root paths.
Uploads use conditional writes and checksum/version verification.

## Development retry after promotion

Admission waits for exact CI evidence. Workflow-level concurrency runs one
delivery at a time ([RUNBOOK](../RUNBOOK.md)). The apply queue serializes mutations,
and admission is rechecked inside that lock before credentials. The stale-rerun
guard recognizes both historical and reusable-workflow job names.

Every completed result job retains bounded failure evidence as well as success
evidence. Failed records include available bundle identity and sanitized stage,
reason, deployment, and recovery outcomes; they never qualify a production release.

Use **Re-run failed jobs** when a development runner fails after promotion. The
workflow detects the already-active release before planning or applying changes.
It verifies the original bundle and recovery record, checks installed schema
versions/history in a read-only transaction, then runs fresh active-route checks
and a complete observation window. Success evidence belongs to the new attempt.

Before promotion, new development runs write an immutable per-run pointer at
`releases/<release>/recovery/<run>.json` to the original attempt's versioned
recovery record. Resume pins both versions and verifies both slots and the state
lineage/serial. It needs no bucket-list permission. Missing, legacy, conflicting,
or inaccessible records fail closed. A changed state, bundle, or schema never
initiates rollback. Once authorized, failed operational checks retain the existing
single restoration attempt and observation failure threshold, guarded against a
newer deployment.

Resume does not reapply preparation, promote again, or execute migrations. Normal
partial-preparation retries still create a fresh plan. Production keeps its
existing approval and recovery procedures.

Re-running all jobs remains subject to the retained immutable-artifact build guard.

## Production cutover approval

Production release, deployment, and recovery share a FIFO queue (`queue: max`),
so a new release cannot replace a pending recovery. An approval-waiting deployment
still owns the lock. For emergency recovery, cancel that workflow, wait until all
its jobs are terminal, and dispatch the fixed recovery workflow with the reviewed
claim, record version, and current state hash. Keep the common lock: recovery and
delivery must never mutate routing concurrently.

Before production migrations, delivery archives the verified GitHub bundle and
its admission record under `releases/<commit>/recovery/<claim>/` in the existing
private, versioned AgentCore artifact bucket. Recovery pins S3 object versions,
checks the original claim and the selected recovery record's bundle digest, and
verifies the bundle against the original checkout before receiving write credentials.
These objects have no automatic expiry; retain them while either slot is recoverable.
Releases predating archival retain the original GitHub-artifact recovery path and
its retention limit.

Production admission uses the exact successful development artifact and its
provenance checks. The private holdout qualification workflows are retired. Saved
plans use schema version 2.

The existing `production` environment still protects preparation and migration.
A separate `production-cutover` environment protects the later approval job,
after preparation and candidate validation succeed. That job has no AWS
credentials. The following protected job reuses the existing delivery identity;
no IAM expansion or new deployment service is needed.

Configure `production-cutover` with required reviewer `rhprasad0` (user ID
`91573985`) only, administrator bypass disabled, self-review allowed so Ryan
can approve his own release, and a custom deployment policy allowing only the
`main` branch. The workflow verifies these settings before obtaining delivery
credentials; a missing or weakened gate stops the release.

In the Actions run, inspect the preparation summary and test the candidate using
the existing private SSM header. Then select **Review deployments → production-cutover
→ Approve and deploy**. Approval of preparation does not approve cutover.
GitHub may also request the existing `production` environment approval for the
resumed protected job; keep that protection in place.

After approval, the workflow revalidates the release claim, artifact and checkout,
loads the exact S3 version of the prepared record, and requires an unchanged state
lineage, serial and both slot descriptors. It runs fresh candidate/security/private
checks and gates a new routing-only plan before switching traffic. It does not
rerun migrations or reapply the earlier preparation plan. The legacy automatic
`finish --environment production` command is rejected.

No timer switches traffic. Rejecting approval, cancelling, or exceeding GitHub's
30-day approval wait fails the run and leaves the candidate provisioned and
ordinary routing unchanged. Expired release artifacts or intervening changes can
require a newly reviewed release sooner; an old approval never overrides the
fresh checks. The existing production concurrency group holds the release
sequence during the wait.

Automatic rollback remains enabled after approved cutover: two consecutive
observation failures trigger one saved-plan restore. This approval governs
promotion, not emergency restoration of the previously serving release.

[GitHub environment approval behavior](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/control-deployments)
and [environment configuration](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments).

## Sessions

Sessions carry `release_id`. Foreign-release and legacy sessions expire before
either AgentCore chat or reset. The cookie clears and the browser displays:

> The application was updated. Start a new conversation.

Executing requests may finish; prompts are never replayed automatically.
Public/private updates are not globally atomic. Both retained frontend/API
contracts must remain compatible. There is no draining, custom router, weighted
customer canary or watchdog.

## Bootstrap review

Read-only development inventory on 2026-09-16 found account `903859731897`,
primary distribution `E33DVF3KT7BTAC`, blue runtime
`nova_toll_v2_development-Y69XBf88Bl` version `18`, and blue proxy
`tollchat-v2-chat-proxy-dev` published version `51`. No green runtime or staging
distribution existed; the site bucket was not versioned. Re-read these facts
before setup. **This inventory is not an approved plan.**

1. Keep delivery disabled. Review both complete descriptors. Bootstrap blue with
   the current application plus release/session instrumentation; green initially
   uses a compatible copy with a distinct release ID. Review/apply site-bucket
   versioning before uploading immutable packages and release assets.
2. Pre-provision `nova_toll_v2_development_green`; import its generated ID into
   `aws_bedrockagentcore_agent_runtime.tollchat["green"]`. AgentCore assigns this
   ID; do not invent it. If initial creation requires a temporary name-scoped
   execution role, that is a **separate reviewed setup action**. Remove that role
   after assigning the final exact-identity execution role.
3. Populate reviewed `release_slots`, keep `active_slot=blue`, and create the
   candidate header as an SSM SecureString without logging its value.
4. Generate a saved application bootstrap plan with the fixed development
   backend, foundation output and reviewed variables. Inspect every change
   privately and approve the binary SHA-256. Generate the JSON from that same
   binary with `terraform -chdir=v2/infra show -json`, then:
   ```sh
   python3 v2/scripts/blue_green.py bootstrap \
     --plan "$PRIVATE/bootstrap.json" --saved-plan "$PRIVATE/bootstrap.tfplan" \
     --approved-sha256 "$REVIEWED_PLAN_SHA256"
   terraform -chdir=v2/infra apply -input=false "$PRIVATE/bootstrap.tfplan"
   ```
   The bootstrap gate permits only declared moves and retained-object forgets.
   Do not commit the private plan, state or header.
5. Record green's runtime ID and the generated staging/policy IDs in foundation
   `development_blue_green`; review/apply that foundation plan. Delivery gets
   the exact additional identities/routing permissions; the PR planner gets
   corresponding reads. Trace subscription trust includes both exact runtimes'
   DEFAULT/preview log groups.
6. Prove both runtimes produce masked archived traces, inspect concurrency and
   origin permissions, and confirm ordinary public/private requests still serve
   blue. Only then enable the repository bootstrap variable.

AWS-generated IDs make bootstrap a sequence of dependent reviewed plans. Do not
substitute wildcard final permissions or relax ordinary release gates.

### Production release and cutover

The one-time production bootstrap (ordering, evaluation activation, and the
approval packet) completed on 2026-09-18. It is recoverable from
[`ed784c8e`](https://github.com/rhprasad0/nova-toll-budget-agent/blob/ed784c8e/v2/runbooks/blue-green-deployments.md#production-ordering-and-approval-packet).

Publish the next unused stable release tag at the exact development-verified SHA.
Require release admission, artifact verification, a zero-change foundation plan and
the reviewed inactive-slot preparation plan. After the `production` approval, the
workflow connects Tailscale as `tag:ci` and checks the fixed production
`/preview/api/config` endpoint **before migrations or application apply**, requiring
HTTP 200 and `chatEnabled=true`. The HTTPS destination is pinned to `172.31.225.174`
(endpoint `vpce-0a618eb71eb2882b1`, interface `eni-0bc7a43fe0b90c14c`, verified
2026-09-18). If the interface changes, verify its replacement and update both the
ACL and preflight through review. An owner-device probe does not establish CI access.

At `production-cutover`, supply the run URL, candidate SHA, validation summary and
exact recovery-record identity. Capture browser screenshots before explicit human
approval. Browse `https://tollchat.ai` with the
`aws-cf-cd-tollchat` header from the existing
`/nova-toll/production/candidate-header` SSM SecureString to requests for that
production origin only (for example, a scoped Playwright route); the reviewed
CloudFront policy selects staging for matching requests. Keep the header and
cookies out of screenshots, logs and saved evidence. Verify the candidate identity,
chat/session/reset behavior and assets, then inspect ordinary public/private blue
traffic separately.

After approval, fresh candidate/state checks and a new routing-only plan still gate
cutover; honor any additional protected-environment approval GitHub requests. Observe
the five existing probes one minute apart. Two consecutive failures trigger one
routing restore; verify both ingress paths after recovery. Never roll back the
database automatically. Completion requires both ingress paths serving the approved
candidate, a healthy retained slot, the observation window, a clean final plan and
a fresh persisted/published/rendered evaluation. Save sanitized release/recovery
evidence and limitations. A failed check holds the next stage; source or state changes
invalidate earlier plans and require fresh review.

## AgentCore platform version

Both runtime slots set `platform_version` in [agentcore.tf](../infra/agentcore.tf).
A release cannot change it ([infrastructure_plan.py](../scripts/infrastructure_plan.py)
rejects it), so an administrator applies the change with a saved plan targeted at
both runtimes; their endpoints, proxy Lambdas and aliases follow in the same plan.
On V2 every runtime update builds a snapshot and takes minutes. To roll back, set
`"V1"` explicitly: omitting the argument keeps the current platform. Everything the
agent creates at import is shared by every restored session, so keep per-session
values in the request path.

## Runtime role policies

`v2/infra` owns the runtime role ([agentcore.tf](../infra/agentcore.tf)) and every
policy on it (there and in [main.tf](../infra/main.tf)).
A release cannot change them, so an administrator applies a policy change with a
saved plan targeted at that policy. Then sync state, because the role still records
the old policy text and release gates reject that as `incomplete_or_drift`: save a
`-refresh-only` plan targeting `aws_iam_role.tollchat_runtime`, require exactly one
drift entry (that role, `inline_policy` only) and no resource changes, and apply that
exact file.

Three of these policies moved here from root `infra/` (#1041). Do this once per
environment, in this order:

1. Development: start from the reviewed PR head **before merge**, with no delivery
   running. Production: start after merge, when no production recovery is pending,
   and start the next protected production release right away. Between this apply and
   that merge or release, plans from older source propose deleting the policies and
   release gates reject them, recovery included. Never apply such a plan.
2. In `v2/infra`, save a plan targeting `aws_iam_role_policy.runtime_trace_export`
   and `aws_iam_role_policy.runtime_documents` with the currently deployed release
   inputs. Require only imports with no field changes: two in development, one in
   production. Apply that exact file.
3. In `infra`, save a plan targeting the addresses in its `removed` blocks for these
   policies. Require only `forget` actions: two in development, one in production.
   Apply that exact file.
   The next full `infra` apply also drops an unused delivery-role permission
   (`ManageAgentCoreTraceRuntimePolicy`); it can wait.
4. Development: re-run the PR's `trusted-development-plan` check and merge only when
   it is green. Other open PRs need `main` merged into them before theirs passes. If
   the PR is abandoned, first remove the imported addresses from the `v2/infra`
   state with `terraform state rm`, then import them back into `infra`.

## Manual application recovery

Automatic recovery ends with the observation window. For cancellation or runner
loss, stop newer delivery work and hold the same `v2-development-apply`
serialization boundary before manual recovery. No background watchdog runs.
For production, hold `v2-production-release-delivery` instead. GitHub concurrency
does not lock a local shell: disable new delivery and confirm no run is active
before taking this operator-held boundary.

Use the original admitted release checkout/bundle and verified foundation
variables in an isolated worktree. Set `TRUSTED_CHECKOUT` to a separate checkout
of reviewed current `main` containing the recovery controller. Verify the bundle
with `verify_release_bundle.py verify --verify-checkout`; do not rebuild artifacts.
The private record is
`releases/<candidate-id>/recovery/<run-id>:<attempt>.json` in the fixed artifact
bucket. Read its exact S3 version from the delivery summary, or from the exact
key after runner loss. Do not use an unversioned record.

Review both retained identities and the current state lineage/serial. Compute
the reviewed state identity hash without publishing state:

```sh
terraform -chdir="$APPLICATION_ROOT" state pull |
  python3 -c 'import hashlib,json,sys; s=json.load(sys.stdin); v={k:s[k] for k in ("lineage","serial")}; print(hashlib.sha256(json.dumps(v,sort_keys=True,separators=(",",":")).encode()).hexdigest())'
```

Using the fixed delivery role or the recorded development SSO administrator role:

```sh
AWS_PROFILE=nova-toll-dev python3 "$TRUSTED_CHECKOUT/v2/scripts/release_blue_green.py" recover \
  --environment development --terraform-root "$APPLICATION_ROOT" \
  --bundle-root "$VERIFIED_BUNDLE" --foundation-vars "$FOUNDATION_VARS" \
  --work-dir "$PRIVATE/recovery" --output "$PRIVATE/recovery-result.json" \
  --claim "$ORIGINAL_RUN_ID:$ORIGINAL_ATTEMPT" --release-id "$CANDIDATE_ID" \
  --record-version "$RECOVERY_RECORD_VERSION" \
  --expected-state-sha256 "$REVIEWED_STATE_IDENTITY_SHA256"
```

For production, dispatch `v2-production-recovery.yml` from `main` with the original
numeric `claim_id`, exact `record_version`, and reviewed `expected_state_sha256`.
Approve its protected `production` environment. The workflow serializes with
production delivery and uses the existing deployment role; no local production
administrator session is required. Its record key is
`releases/<candidate-id>/recovery/<claim-id>.json` in the fixed production bucket.
It verifies the completed original release run and development evidence, restores
the exact admitted bundle and original candidate checkout, and reads foundation
variables from the versioned record. Records without an exact bundle ID/digest
binding are rejected. Package verification uses the admitted original release ID,
including when the trusted workflow SHA is newer or a local shell has no
`GITHUB_SHA`. The retained production baseline
`4f6334a8e0cba0b6ccda8bc45fee82a9a5cdfafe` alone may use its original record
without shared-package fields: evidence comes from the verified original bundle,
and its pinned old CloudFront chat code must remain an unchanged no-op. Partial
or conflicting newer records are rejected. The serving application need not pass
a health check before restoration; both ingress paths must pass afterward.

The command checks claim, lineage, both descriptors and reviewed state identity,
generates a fresh routing-only plan, rechecks serial before apply, and attempts
restoration once. A newer release is rejected. Exit status remains nonzero on
successful recovery: `deployment=failed, recovery=recovered`. Inspect that
separate result. The production workflow reports that recovery operation as
successful while preserving `deployment=failed`. No migration or database
downgrade is performed. Investigate a
failed restore; never repeatedly apply a stale plan or mutate routing directly.

Development private probes connect through the existing Tailscale site-1 4via6
route while retaining the API hostname for TLS, HTTP and origin checks. Public
candidate checks pace chat and reset requests below the existing WAF limit
(35 seconds apart in development; 17 in production). Allow several minutes for
validation; pacing occurs outside the individual canary deadline.

Shared loader and cost publisher packages use paths relative to the
Terraform module (`build/*.zip`) in both planning and delivery. Bootstrap must
use these same paths: absolute workstation or runner paths violate the package
evidence contract, even when the bytes match.

## CI and delivery timings

Development admission waits for exact-commit CI evidence (`--timeout-seconds`
in `v2-development-delivery.yml`). Failed evidence still rejects immediately;
the wait does not bypass any release check.

The covered Python suite prints its 30 slowest setup, call and teardown phases
lasting at least one second. Terraform validation and the Python test job reuse
verified provider binaries within each job. IAM rendering uses the foundation's
locked AWS provider, and the two delivery-policy tests share one rendering.
When an installed provider mirror is available, rendering uses it without the
cache: installed-provider symlinks may already point back into that cache.
The npm cache key includes both tooling and proxy lockfiles.

Blue-green substeps append fixed `stage`, `status`, `elapsed` (whole seconds),
`exit` and `reason` fields to stderr and the job summary, even when the workflow
redirects command output to private files. Stages cover planning, Terraform
apply, shared/runtime readiness, routing, private probes, candidate canaries,
promotion, observation and recovery. Repeated stages describe separate calls;
parent timings include nested stages, so do not add them together. A recovered
failed observation remains `status=fail`, with recovery reported separately.
Diagnostic output failures do not change deployment or recovery outcomes.

Compare successful runs of the same event type and record cache state, test
counts and coverage alongside elapsed time. The full disposable release database
contract, trusted builds, canary pacing and five observation probes retain their
existing behavior. Use hosted measurements before splitting jobs, parallelizing
tests, consolidating builds or adding caches shared across runs.

The [experiment journal](../journal/pages/2026-09-21.md#september-21-local-iam-test-timings)
preserves the September 21 local provider-cache comparison and its limitations.

## Rehearsal and evidence

Local tests exercise controller branches with mocked AWS/Terraform I/O: invalid
candidate, healthy promotion, two failed probes, partial switch, stale state and
restore failure. SQL tests run the reviewed compatibility baseline and candidate
contracts against the same upgraded disposable database; the command's base-ref
argument still selects migration-upgrade inputs. Before approving migrations,
review the recorded baseline against the actual serving release and require
compatibility evidence for both retained applications. A new shared-package
transition requires updating the reviewed record and its focused tests together.
**These tests do not prove a live deployment.**

The [experiment journal](../journal/pages/2026-09-14.md#september-16-simulated-controller-outcomes)
summarizes the historical mocked controller outcomes separately from live evidence.

After bootstrap review, rehearse through protected exact-release delivery:

1. Deliver a reviewed broken candidate. Validation fails while ordinary blue
   public/private requests continue succeeding.
2. Deliver good green, record its actual proxy/runtime identities, promote it,
   and demonstrate the old-session restart.
3. Inject a reviewed development post-promotion check failure. Two consecutive
   failures must trigger exactly one restore. Record terminal streamed answers
   from both public and private blue ingress and retained green assets.
4. Deliver again to prove preparation preserves whichever slot is active.
   Use the retained release commit as the disposable SQL test baseline.

Preserve release IDs, published identities, timestamps, probe booleans,
public/private verification outcomes and separate deployment/recovery status.
Exclude candidate headers, cookies, prompts, private plans and credentials.

Run live rehearsal only after the fixed development bootstrap and protected
delivery succeed. Shared database and capacity failures remain shared.

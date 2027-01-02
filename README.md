# TollChat

**One engineer and an AI software factory that finds its own work.** Claude agents read TollChat's error logs, answer its alarms, check published toll rates and scan for vulnerabilities. They file an issue for what they find, build each change test first in an isolated sandbox, have a separate session review it, and open a pull request that CI checks. I merge everything except dependency upgrades, CVE fixes and moved document addresses, which the factory merges itself once required CI passes. TollChat, a Northern Virginia toll-pricing chat agent, is the production application the factory builds and maintains.

**[Factory dashboard](https://factory.tollchat.ai/)**: what each automation ran this month and whether an agent or a script does it, diagrams of how each one works and how the data heals itself, a [log](https://factory.tollchat.ai/documents) the document agents write about their own runs, and what the factory spent, refreshed daily from GitHub and Anthropic.

**[TollChat live demo](https://tollchat.ai/)**: live toll prices and an agent that answers questions about them, from priced routes and official toll documents.

[![TollChat in production: toll price cards and a candlestick chart of I-95 northbound tolls, beside an agent answer about riding free with an E-ZPass Flex that links two official pages](v2/docs/assets/tollchat-toll-markets.png)](https://tollchat.ai/)

*[tollchat.ai](https://tollchat.ai/) on December 31, 2026. The agent searched the toll documents and linked its sources.*

**Built with:** Python, SQL, JavaScript, Terraform and GitHub Actions; Claude Managed Agents for the factory; Strands Agents on Amazon Bedrock AgentCore for TollChat; PostgreSQL with PostGIS and pgvector; Apache Iceberg on S3 Tables; AWS Lambda, CloudFront and WAF; Phoenix for evals.

**The factory:** [How it works](#how-the-factory-works) · [Self-healing data pipeline](#a-data-pipeline-that-heals-itself) · [What runs without me](#what-runs-without-me) · [Controls](#factory-controls)

**The product:** [Toll markets](#toll-markets) · [RAG](#answers-from-documents-rag) · [Architecture and safety](#architecture-and-safety) · [Blue-green deployments](#blue-green-deployments-and-conversation-cutover) · [Engineering evidence](#engineering-evidence) · [Technical guide](v2/README.md)

Built by [Ryan Prasad](https://github.com/rhprasad0).

## How the factory works

1. **Intake.** Adding the `factory` label to an issue triggers [a workflow](.github/workflows/factory-dispatch.yml) that starts a managed-agent session for that issue. The issue body and my comments are the spec; other comments are evidence, never requirements.
2. **Build.** A worker session in a [sandbox](factory/sandbox/) writes an end-to-end test first, confirms it fails for the reported reason, makes the change, runs the checks the sandbox supports, and pushes a branch. [Its definition](factory/agents/worker.md) tells it to choose the likeliest intent where the issue is open and to list each choice as an assumption.
3. **Grade and review.** A grader reruns the checks in the worker's sandbox against [a rubric](factory/rubrics/worker.md); a branch that misses it stops there. A separate [reviewer session](factory/agents/reviewer.md) that has not seen the worker's reasoning then checks the branch once. The worker fixes the findings it agrees with and rebuts the rest.
4. **Pull request and CI.** The [dispatcher](factory/dispatch.py) opens the pull request. Required CI, run through one entry point ([`verify.sh`](.github/scripts/verify.sh)), decides whether it can merge. Failing logs go back to the worker as evidence.
5. **Merge.** I review and merge, except a `[deps]` or `[cves]` work order the factory filed itself: the [dispatcher](factory/dispatch.py)'s `merges_itself` lets it merge those once required CI passes, unless the reviewer's findings were left open. It also merges [a tracked document's new address](#the-documents-heal-themselves-too) when the content there is the same. The factory never pushes to `main` or moves tags.

[The factory's README](factory/README.md) explains each piece and run with diagrams. Design history is in the [factory plan](v2/plans/FACTORY-PLAN.md) and the earlier [local-runner spec](v2/plans/FACTORY-SPEC.md), which it replaced.

## A data pipeline that heals itself

TollChat's prices come from two VDOT feeds that [a Lambda](v2/lambdas/fetcher/handler.py) polls every 5 and 6 minutes. VDOT's live files hold only the current prices, so a lost poll used to leave a permanent gap. In development, the pipeline now repairs itself. The travel times that [a second Lambda](infra/road-feeds.tf) stores every minute heal the same way, except that no loader has to confirm the files:

```mermaid
flowchart TB
  poll["Poll of a VDOT toll feed fails"] --> retry{"Retry works?"}
  retry -- yes --> data[("No gap in the toll data")]
  retry -- no --> issue["The alarm files an issue"]
  issue --> agent["Remediation agent reads<br/>the logs and metrics"]
  agent -- "our code is at fault" --> build["Factory builds a fix"]
  build --> merge([I merge and deploy])
  agent -- "VDOT is down, or it needs a person" --> me([It tags me])
  agent -- "a passing failure" --> ok["Polls succeed again<br/>and the alarm clears"]
  merge --> ok
  me --> ok
  ok --> backfill["Backfill every lost poll<br/>from VDOT's archive"]
  backfill --> check{"All of it loaded?"}
  check -- yes --> closed["Close the issue"] --> data
  check -- no --> me
```

- **Quiet until data is lost.** The alarm counts polls whose retry failed too, not single errors.
- **The agent judges; code repairs.** The [remediation agent](factory/agents/remediate.md), graded by [its rubric](factory/rubrics/remediate.md), holds no AWS credentials and only decides what went wrong. [A script](factory/remediate.py) does the backfill, the same way every time.
- **Nothing is guessed.** Each archived file must hold the exact toll interval that was lost, and the issue closes only once the loader confirms every file. A gap the archive cannot fill stays open and tags me.

[The workflow](.github/workflows/factory-remediate.yml) runs both halves: the assessment when the alarm fires and the backfill when it clears.

[See one healed outage](https://github.com/rhprasad0/nova-toll-budget-agent/issues/1002). It was a drill: I stopped the development fetcher for 10 minutes, which lost four polls. The alarm filed the issue, the agent assessed it, and all four polls were backfilled and loaded within 33 minutes of the issue opening, with nobody touching it.

### The documents heal themselves too

The toll rules, orders and notices TollChat answers from are refreshed each month by [a workflow](.github/workflows/factory-corpus-refresh.yml) with no agent in it. A page that fails is tried again after 20 minutes, and TollChat keeps its stored copy meanwhile. If it still fails, the job files an issue, and a [remediation agent](factory/agents/corpus-remediate.md), graded by [its rubric](factory/rubrics/corpus-remediate.md), decides once for each broken page what to do:

- **The publisher is down.** The job runs again every day until the page is back.
- **The page moved or is gone.** The dispatcher opens a pull request that edits only [`sources.json`](v2/corpus/sources.json). It merges that itself only when required CI passes and [`refresh.py`](v2/corpus/refresh.py) finds the same content at the new address. I merge any other.
- **Our code is at fault.** The factory builds a fix, and I merge it.
- **Anything else,** such as a publisher blocking the job, tags me.

The job closes the issue once every page refreshes, and tags me each week until then.

## What runs without me

These lanes find work on their own. The first six can file an issue that the same dispatcher builds, so every change still gets a failing test first, a grade, an independent review and required CI.

- **Nightly log triage.** [A workflow](.github/workflows/factory-log-scan.yml) collects the errors TollChat's development deployment logged. A [log-triage agent](factory/agents/log-triage.md), graded by [its rubric](factory/rubrics/log-triage.md), files a `[bug]` issue for each new one, and I label the ones worth building.
- **Alarm to fix.** When a CloudWatch alarm on the factory dashboard fires, [a Lambda](dashboard/alarm_issues.py) files an issue as its own GitHub App and labels it `factory`, so a build starts without me.
- **Data healing.** When a toll or travel time poll is lost, [a workflow](.github/workflows/factory-remediate.yml) has a [remediation agent](factory/agents/remediate.md) assess the outage, files a `[heal]` issue when our code is at fault, and [backfills the lost data](#a-data-pipeline-that-heals-itself) once polls succeed again.
- **Monthly rate check.** [A workflow](.github/workflows/factory-rate-check.yml) runs one [rate checker](factory/agents/rate-check.md) per publisher against the rates TollChat hardcodes in [`rates.py`](v2/agent_tools/rates.py). When a rate changed it files a `[rates]` issue, a [rate reviewer](factory/agents/rate-review.md) re-reads the publisher in a separate session, and its approval starts the build.
- **Weekly dependency upgrades.** [A workflow](.github/workflows/factory-deps.yml) files a `[deps]` work order to upgrade the application's dependencies past a short cooldown, majors included; I upgrade the factory's own by hand. The dispatcher merges the result once required CI passes.
- **Daily CVE fixes.** [A workflow](.github/workflows/factory-cves.yml) runs Trivy against `main`. For a fixable HIGH or CRITICAL vulnerability it files a `[cves]` work order, and the dispatcher merges the fix once required CI, including [the Trivy scan](.github/workflows/trivy.yml), passes.
- **Monthly document research.** [A workflow](.github/workflows/factory-corpus.yml) has an agent in the corpus sandbox search Exa, the publishers' sitemaps and the toll agencies' meeting pages for public toll documents TollChat does not track yet. It follows news stories only to the official documents behind them. It writes nothing to the data lake: the dispatcher checks its list of URLs against the allowed publishers and opens a pull request that edits only [`sources.json`](v2/corpus/sources.json), which I merge.
- **Monthly document refresh.** [A workflow](.github/workflows/factory-corpus-refresh.yml) runs [`refresh.py`](v2/corpus/refresh.py), which fetches every URL in [`sources.json`](v2/corpus/sources.json) again and makes the development data lake match. A page whose text changed gets a new version, a new URL gets its first, and one dropped from the list is marked superseded. The silver audit then quarantines the new versions, and the quarantine agent completes their catalogs. No agent does the fetching. When a URL stays broken, the job files an issue and [heals itself](#the-documents-heal-themselves-too).
- **Daily silver audit.** [A workflow](.github/workflows/factory-corpus-silver.yml) audits every document in the development data lake with [`silver.py`](v2/corpus/silver.py). Documents whose catalog is complete go to `silver.documents`, and the rest go to `silver.quarantine` with their problems. Both tables are written to audit copies first and published only once the audit passes. The commuter documents that are not superseded are then promoted to `gold.documents`, ready for retrieval, and production receives read-only replicas of `silver.documents` and `gold.documents`.
- **Quarantine repair.** When the silver audit quarantines a document for catalog problems, [a workflow](.github/workflows/factory-corpus-quarantine.yml) has an agent in the corpus sandbox read the document and rewrite its catalog, then audits again. That audit publishes nothing if any other document changed, and posts an issue for any document still quarantined. When the agent's grader is not satisfied, the workflow posts an issue naming the documents, because the audit checks that a catalog is complete, not that it is right.
- **Monthly FinOps report.** [A workflow](.github/workflows/factory-finops.yml) totals what the development and production AWS accounts cost with [`finops.py`](factory/finops.py). A [FinOps agent](factory/agents/finops.md), graded by [its rubric](factory/rubrics/finops.md), explains what needs attention and ranks what could cost less. The dispatcher rejects a report that holds a private detail such as an account or resource ID, and posts the rest as one public `[finops]` issue. Nothing builds from it; I decide what to change.
- **Factory Sync.** When a merge changes an agent, environment or vault, [a workflow](.github/workflows/factory-sync.yml) applies [`main.tf`](factory/main.tf) so the running agents match `main`.

One document step waits for me: a workflow I start by hand, one for [development](.github/workflows/v2-development-corpus-chunks.yml) and one for [production](.github/workflows/v2-production-corpus-chunks.yml), runs [`chunks.py`](v2/corpus/chunks.py) to embed `gold.documents` into pgvector, in its own database on that environment's instance. Production reads the copies of the documents that replicate from development.

```mermaid
flowchart LR
  mine[Issues I write] --> label([I label])
  logs[Nightly log triage] -- "[bug] issue" --> label
  label --> D
  alarm[CloudWatch alarm] -- "issue, labelled by its app" --> D
  heal[Lost VDOT feed poll] -- "[heal] issue, if our code is at fault" --> D
  rates[Monthly rate check] -- "[rates] issue, re-reviewed" --> D
  deps[Weekly upgrades] -- "[deps] order" --> D
  cves[Daily Trivy scan] -- "[cves] order" --> D
  D["Dispatcher: build, grade, review"] --> PR[Pull request and required CI]
  PR -- "everything else" --> me([I merge])
  PR -- "[deps] and [cves]" --> auto([Dispatcher merges])
```

The [factory dashboard](https://factory.tollchat.ai/) counts each lane's sessions, pull requests and merges from GitHub, and its cost from Anthropic.

## Factory controls

Each row links a claim to its implementation and a way to inspect it. These controls limit what the factory can do; they do not prove its output is correct.

| Claim | Implementation | Verification evidence | Status / limits |
| --- | --- | --- | --- |
| The factory cannot change the files that govern it or production | [Guard](factory/host/guard.py) rejects pull requests touching protected paths such as infrastructure, workflows, `factory/`, and `CLAUDE.md` | [Guard tests](factory/host/test_guard.py) and the [guard workflow](.github/workflows/factory-guard.yml) | Changes to those paths need a human-authored pull request. |
| Closing keywords, secrets, and manifest edits are screened | [Guard](factory/host/guard.py) checks commit messages, scans for secrets, and limits release-manifest edits | [Guard tests](factory/host/test_guard.py) | Pattern-based; it catches known shapes only. |
| Agent sandboxes reach only an allowlist of hosts | [Egress rules](factory/sandbox/egress.nft) and the [proxy allowlist](factory/proxy/allowlist.py) | [Proxy tests](factory/host/test_proxy.py) and [sandbox spawn tests](factory/host/test_sandbox_spawn.py) | The sandbox is isolated from production credentials; the host holds a push token scoped to this repository. |
| Each role has its own narrow definition | [Worker and reviewer agents](factory/agents/) | Each agent's `tools` in [`main.tf`](factory/main.tf), applied by [Factory Sync](.github/workflows/factory-sync.yml) | The reviewer reports and cannot push. |
| One dispatcher admits and sequences work | [Dispatcher](factory/dispatch.py) admits only issues that I or the factory's own apps wrote, once I or the alarm app label them, then runs the build, the review, the pull request and the CI rounds | [Dispatcher tests](factory/test_dispatch.py) | One run per issue at a time; a rerun waits until the last run's pull request is closed and its branch deleted. |
| Every run is visible | The [dispatcher](factory/dispatch.py) reports how each run ended on its issue, linking the worker's and reviewer's sessions and, for a finished run, its cost | [Dispatcher tests](factory/test_dispatch.py) | Each run's rubric result is on the issue; the grader sees the sandbox, not the transcript. |
| Only dependency and CVE work orders and moved document addresses merge without me | The [dispatcher](factory/dispatch.py)'s `merges_itself` merges only an issue the factory's App filed whose title and body are exactly a `[deps]` or `[cves]` order, only once required CI passes, and never while the worker rebuts the reviewer's findings without a push; a [moved document address](#the-documents-heal-themselves-too) must also serve the same content | [Dispatcher tests](factory/test_dispatch.py); the [Trivy scan](.github/workflows/trivy.yml) is a required check | Everything else waits for my review. An upgrade that breaks something CI does not test can reach `main`. |
| Rules are enforced by checks, not prose | [`CLAUDE.md`](CLAUDE.md) lists each rule beside the check that enforces it; [`verify.sh`](.github/scripts/verify.sh) runs them | [Documentation tests](v2/tests/test_documentation.py) | Judgment calls that no check covers go to me. |

**Limits.** I approve every merge except dependency and CVE work orders, which required CI alone gates, and moved document addresses, which must also serve the same content. Review by another model session is a second opinion, not a proof. Checks that need AWS or the deployed app run only in CI.

## The product: TollChat

[Cost dashboard](https://tollchat.ai/cost-dashboard) · Daily AWS and OpenAI billing; per-answer cost is not yet measured.

**A deployed AI application with separate development and production environments, deterministic pricing tools, a credential check on user messages, and PII redaction before trace export.**

**[Experiment journal: how I test and improve the agent](v2/journal/EXPERIMENT_JOURNAL.md)**
Follow the hypotheses, baseline comparisons, measured results, costs, limitations, and decisions behind changes to TollChat.

### Toll markets

**[Open the toll markets page](https://tollchat.ai/)**: the homepage charts I-95/I-395 Express and I-66 Inside the Beltway tolls like a market, with candlesticks, the trips furthest from their usual price, and the hours that cost most. Prices are for the longest trip in each direction.

- **The analysis is in SQL.** The `pricing.markets_*` views in [`analysis.sql`](v2/db/analysis.sql) turn the stored VDOT toll polls into candles, rolling averages, a usual price for each time of the week from the last 12 weeks, top movers and counts of polls received against expected.
- **The page only displays it.** [A Lambda](v2/lambdas/markets/handler.py) reads the views every 5 minutes, checks the result against [a data contract](v2/markets/contract.py) and publishes one JSON file, which the browser draws.
- **The views are tested on PostgreSQL.** [The tests](v2/tests/test_markets_views.py) cover I-95 lanes closed in one direction, I-66's toll hours, daylight saving days and missing prices.

### Answers from documents (RAG)

**[Try it](https://tollchat.ai/#dock)**: choose "Document search (RAG)" in the chat panel. **[How it works](https://tollchat.ai/assets/rag.html)** follows one question through the pipeline and shows the measured results.

Toll rules live in FAQs, fee schedules and regulators' orders, not in a price feed. For those questions the agent searches a library of official documents, answers from the passages it finds, and links them.

```mermaid
flowchart LR
  subgraph prepare["Prepare the library"]
    pages["Official pages and PDFs"] --> s3[("S3, versioned")] --> audit["Audit and quarantine<br/>(Iceberg tables)"]
    audit --> chunk["Overlapping passages"] --> embed["Titan embeddings"] --> pg[("pgvector")]
  end
  subgraph answer["Answer a question"]
    q["Toll-rule question"] --> tool["Agent writes a search query"] --> near["Closest passages"] --> reply["Answer with links"]
  end
  pg --> near
```

- **Built on a maintained library.** The factory [finds, refreshes and audits the documents](#the-documents-heal-themselves-too); [`chunks.py`](v2/corpus/chunks.py) splits and embeds the approved ones.
- **A narrow tool.** [`search_toll_documents`](v2/agent_tools/search_toll_documents.py) can only read, treats document text as untrusted, and leaves pricing working if search fails. Pricing tools still own current prices.
- **Search and answers are measured separately.** One eval checks [whether search finds the right passage](v2/eval/document_retrieval.py), and another checks [whether the real agent's answer is right and links its source](v2/eval/document_answers.py). Both run in Phoenix.
- **Measured results.** On a 10-question test on December 24, 2026, 9 of 10 answers agreed with the written facts, as judged by a second model. On the eight questions the library can answer, 8 of 8 answers linked an expected source, and searching with the user's exact words found the right document for 6 of 8. It was one run of a small test, so it shows the approach works rather than how accurate it is.

## Engineering evidence

Each row links a claim to its implementation and a way to inspect or verify it. Tests describe checked behavior; workflow definitions describe delivery controls. Neither alone proves a successful live deployment. Recorded results below retain their original scope.

| Claim | Implementation | Verification evidence | Status / limits |
| --- | --- | --- | --- |
| Separate development and production environments | [Development backend](infra/backend.development.hcl), [production backend](infra/backend.production.hcl), and [account contract](infra/account-contract.json) | [Foundation contract tests](v2/tests/test_infrastructure_foundation.py) and [delivery documentation](v2/README.md#verify-the-build) | Separate account/state configuration; release evidence is specific to an artifact and run. |
| Reviewed, reproducible delivery | [Development delivery](.github/workflows/v2-development-delivery.yml), [production release](.github/workflows/v2-production-release.yml), and [production plan/apply](.github/workflows/v2-production-plan.yml) | [Release checks](v2/tests/test_check_production_release.py), [plan workflow tests](v2/tests/test_production_plan_workflow.py), and [operator runbook](v2/RUNBOOK.md) | Production delivery checks the candidate and saved plan, and starts only from a release I publish. PR checks use disposable database validation. |
| Blue-green delivery protects release and conversation boundaries | [Release controller](v2/scripts/release_blue_green.py) and [chat proxy](v2/lambdas/chat_proxy/handler.mjs) | [Deployment tests](v2/tests/test_blue_green.py), [session isolation tests](v2/lambdas/chat_proxy/handler.test.mjs), and [browser restart tests](v2/tests/test_public_chat_ui.mjs) | Automatic cutover after fresh candidate checks; retained release for recovery. Sessions restart across releases. See the [deployment runbook](v2/runbooks/blue-green-deployments.md). |
| The model delegates route validation and money arithmetic to deterministic tools | [Current toll tool](v2/agent_tools/get_current_toll_price.py), [annual commute tool](v2/agent_tools/get_annual_toll_ballpark.py), and [routing contract](v2/db/oracle/CONTRACT.md) | [Tool contract tests](v2/tests/test_tool_contract.py) and [historical live-check summary](v2/journal/pages/2026-08-17.md#august-22-live-integration-checks) | Tools own pricing; generated explanations still need grounding evaluation. |
| Toll-rule answers come from retrieved documents and link them | [Search tool](v2/agent_tools/search_toll_documents.py), [vector search](v2/agent_tools/document_search.py) and [chunk loader](v2/corpus/chunks.py) | [End-to-end tests on pgvector](v2/tests/test_search_toll_documents.py), [retrieval eval](v2/eval/document_retrieval.py) and [answer eval](v2/eval/document_answers.py) | The evals are small and run by hand. |
| The runtime blocks credentials in user messages; replies are not scanned | [Runtime check](v2/agent/agentcore_entrypoint.py) | [Credential blocking and safe-failure tests](v2/tests/test_agentcore_entrypoint.py), [harmful-request eval](v2/eval/harmful_request.py) and [live release gates](v2/scripts/check_development_release.py) | The conversation guardrail was removed for latency ([measurements](v2/agent/assets/latency.html)). Declining harmful requests depends on the model and prompt, which the eval samples; it does not guarantee prevention. |
| Detected PII is redacted from telemetry before export | [Telemetry exporter](v2/agent/telemetry.py) and [additional masking and alarms](v2/infra/trace_redaction.tf) | [Redaction and failure-path tests](v2/tests/test_telemetry_redaction.py), [observed trace example](#observed-trace-redaction), and [verification runbook](v2/runbooks/telemetry-pii-redaction.md) | Detection can miss information. Redaction failures omit affected content; the screenshot demonstrates one address-redaction example. |
| Runtime access and credentials have explicit boundaries | [Runtime IAM permissions](v2/infra/agentcore.tf), [database roles](v2/db/roles.sql), and [security policy](SECURITY.md) | [IAM contract tests](v2/tests/test_infrastructure_iam.py) and [database validation instructions](v2/README.md#verify-the-build) | IAM-authenticated database access; deployed credentials live in SSM Parameter Store. |
| v1.2.0 was compared with the agent it replaced (holdout since retired) | [Release scorecard](v2/agent/assets/releases.html), live at [tollchat.ai/release-dashboard](https://tollchat.ai/release-dashboard) | [Holdout procedure](https://github.com/rhprasad0/nova-toll-budget-agent/blob/2181e7e2fffbc3576f0093c86fa0da796deddc18/v2/eval/GOLDEN_RUNNER.md#external-holdout-checkpoints) and [experiment journal](v2/journal/pages/2026-10-12.md#october-15-compare-the-v120-candidate-with-the-production-agent-on-holdout) | v1.2.0 and v1.1.2 ran on the same 25 holdout cases, five runs each. The holdout is not blind, and only aggregate results are published. |

## Architecture and safety

The agent resolves intent and helps users choose supported entrances and exits. It can call exactly three tools: two for pricing, and [document search](#answers-from-documents-rag). The pricing tools validate directed routes, apply schedules and freshness rules, and return pricing components and totals. The model cannot submit its own route plan or pricing components.

```mermaid
flowchart LR
    U[User] --> I[Credential check]
    I --> A[Strands agent on AgentCore]
    A --> C[Current toll tool]
    A --> B[Annual commute tool]
    A --> D[Document search tool]
    D --> K[(pgvector: toll documents)]
    C --> O[(PostgreSQL / PostGIS routing and pricing)]
    B --> O
    V[VDOT feeds] --> S[S3 snapshots and loader] --> O
    P[Operator maps and rate schedules] --> O
    A --> R[Streamed snapshots and completed answer]
    A -. Telemetry copies .-> T[PII redaction before export]
    T --> L[CloudWatch traces and logs]
```

The public interface uses CloudFront and WAF. Inside the runtime, a credential check on the user's message runs before the agent and returns a fixed blocked reply. No guardrail scans the conversation: streamed assistant-text snapshots and the completed answer go out unscanned, and tool activity can also stream.

Telemetry uses its own guardrail, the only one left. It scans copies of diagnostic content without changing the active conversation or tool results. If redaction times out, fails, or cannot process content safely, the exporter substitutes an omission marker. CloudWatch masking adds another layer, but does not erase underlying originals. See the [privacy notice](v2/agent/privacy.txt) for processing and retention limits.

### Observed trace redaction

![A gen_ai.user.message trace event whose content reads: How do I get from {ADDRESS} to {ADDRESS}?](v2/docs/assets/tollchat-trace-address-redaction.png)

*Supplied trace capture: both addresses appear as `{ADDRESS}` in a `gen_ai.user.message` event.*

The visible message is `How do I get from {ADDRESS} to {ADDRESS}?`. This is evidence of address redaction in this trace, not a measurement of detection coverage across PII types or environments. Automated detection can miss information; the [telemetry runbook](v2/runbooks/telemetry-pii-redaction.md) describes synthetic verification across export destinations.

### Source-backed routing and pricing

Northern Virginia has four distinct pricing systems: I-66 Inside the Beltway, the I-95/I-395/I-495 Express Lanes, Dulles Toll Road, and Dulles Greenway. Their dynamic prices, directional schedules, ramp charges, and cross-road connections require different rules.

I reverse-engineered VDOT feed identifiers against public calculators and operator maps to recover directed ramps, aliases, pricing keys, and cross-road handoffs. The [source mappings](v2/oracle/sources/) and [data builder](v2/oracle/build_oracle_data.py) produce the routing oracle's checked-in SQL inputs. Coordinates help identify nearby ramps; proximity alone never creates a road connection.

That work exposed 330 pricing IDs in the I-95/I-495 route map but only 314 in retained VDOT history. The missing 16 affected 107 of 685 published routes. The [proxy mapping](v2/db/analysis.sql) uses source-overlap evidence to select available price proxies and labels those prices as modeled. The [historical holdout summary](v2/journal/pages/2026-09-21.md#i-95i-495-identity-proxy-validation) documents their measured error and limitations.

## Blue-green deployments and conversation cutover

**An agent release changes both the application and the context in which a conversation runs.** I built blue-green delivery to validate the next release while the active release continues serving traffic. Candidate checks verify the actual release identity, a grounded agent answer, credential blocking, and trace redaction. Production starts only from a release I publish and repeats the validation before traffic switches.

Promotion changes routing to the validated candidate and retains the previous release for recovery. During post-cutover observation, two consecutive probe failures trigger one rollback attempt. The [deployment runbook](v2/runbooks/blue-green-deployments.md) documents the validation gates and recovery procedure; public and private routing updates are not globally atomic.

**Conversation state has an explicit release boundary.** Each session carries a release ID. If a request reaches a different release—or uses a legacy session without an ID—the chat proxy rejects it before invoking or resetting AgentCore, clears the session cookie, and tells the user to start a new conversation. In-flight requests may finish, but prompts are never automatically replayed. I chose a visible restart so an existing conversation is not silently continued under a different agent release.

![TollChat deployment notice: The application was updated. Start a new conversation.](v2/docs/assets/tollchat-deployment-cutover.png)

*The user-facing restart message when a session does not match the serving release.*

## Evaluation status

The train, shadow, holdout and scheduled evaluation suites were retired on
November 17, 2026 because they did not represent real use. Evaluation restarts
from scratch in Phoenix, starting with the [document search evals](#answers-from-documents-rag). Production delivery uses the artifact
provenance, release-publisher, saved-plan, migration, and canary checks
described in the [runbook](v2/RUNBOOK.md#production-release-checks); these do
not measure agent accuracy. The [experiment journal](v2/journal/EXPERIMENT_JOURNAL.md)
records past experiments, results, costs, and decisions.

## Reproduce and inspect

- See what the factory built, merged and spent on the [factory dashboard](https://factory.tollchat.ai/).
- [Run the local agent](v2/README.md#local-agent-console) or try the [deployed application](https://tollchat.ai/).
- Inspect [daily AWS and OpenAI billing](https://tollchat.ai/cost-dashboard) in the cost dashboard; per-answer cost is not yet measured.
- [Build and validate](v2/README.md#verify-the-build), including disposable database checks.
- Inspect [release operations](v2/RUNBOOK.md), [telemetry verification](v2/runbooks/telemetry-pii-redaction.md), and [shared foundation changes](v2/README.md#shared-foundation-changes).

| Area | Contents |
| --- | --- |
| [`factory/`](factory/) and [`.github/scripts/`](.github/scripts/) | The software factory: dispatcher, guard, agent definitions, sandbox, and CI entry point |
| [`dashboard/`](dashboard/) | The public factory dashboard: daily ingest from Anthropic and GitHub, and the page |
| [`v2/agent/`](v2/agent/) and [`v2/agent_tools/`](v2/agent_tools/) | Agent, frontend, versioned prompt/tool contracts, and deterministic tools |
| [`v2/db/`](v2/db/), [`v2/oracle/`](v2/oracle/), and [`v2/lambdas/`](v2/lambdas/) | Database, migrations, source mappings, data ingestion, and chat proxy |
| [`v2/tests/`](v2/tests/) and [`v2/journal/`](v2/journal/) | Executable checks and recorded experiments |
| [`v2/infra/`](v2/infra/), [`infra/`](infra/), and [`.github/workflows/`](.github/workflows/) | Application/shared infrastructure and delivery workflows |

## License

Unless otherwise noted, project-authored source code and documentation are available under the [Apache License 2.0](LICENSE).

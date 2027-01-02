# The factory

The factory turns a GitHub issue into a pull request. Ryan labels an issue `factory`; a worker agent builds it on a branch in a sandbox, a grader checks the branch against a rubric, a separate reviewer checks it again for up to three rounds, the dispatcher opens the pull request and feeds failing CI back to the worker, and Ryan merges. The exceptions are `[deps]` and `[cves]` work orders the factory filed itself, which the dispatcher merges once required CI passes. The factory never pushes to `main` or moves tags.

[factory.tollchat.ai](https://factory.tollchat.ai/) opens on what each automation ran this month, explains each one with a diagram, and shows each lane's pull requests, merges and cost.

The agents run on Claude Managed Agents. Their tools run in self-hosted sandboxes on a small machine at home, the factory box. GitHub Actions runs the dispatcher.

## The pieces

```mermaid
flowchart TB
  ryan([Ryan]) -- "labels an issue `factory`" --> actions["factory-dispatch workflow<br/>runs dispatch.py"]
  actions -- "creates and watches sessions" --> api[Claude Managed Agents]
  subgraph box [Factory box]
    poll["ant beta:worker poll<br/>one per slot"] -- spawn.sh --> write["write sandbox<br/>worker, its verifier and grader"]
    poll -- spawn.sh --> read["read sandbox<br/>reviewer and its verifier"]
    poll -- spawn.sh --> corpus["corpus sandbox<br/>document agents"]
    write --> pw["proxy-write<br/>adds the push credential"]
    read --> pr["proxy-read<br/>read-only"]
  end
  api -- "tool calls" --> poll
  pw --> gh[(GitHub)]
  pr --> gh
  actions -- "opens the PR, reports on the issue" --> gh
  gh -- "factory-guard and CI" --> ryan
```

| Piece | Where | What it does |
| --- | --- | --- |
| Dispatcher | [`dispatch.py`](dispatch.py), run by [`factory-dispatch.yml`](../.github/workflows/factory-dispatch.yml) | Admits the issue, starts the worker session, waits for it, runs up to three review rounds, opens the pull request, runs CI feedback rounds, posts the outcome on the issue, and archives every session it is done with, which stops its sandbox container. |
| Worker | [`agents/worker.md`](agents/worker.md) | Has the verifier reproduce the issue, makes the change, has the verifier check it, runs what the sandbox can of CI, pushes a branch, and returns the pull request body. |
| Verifier | [`agents/verifier.md`](agents/verifier.md) | A subagent of the worker and the reviewer that never writes the change. Before it, it writes a failing test and an acceptance test that drives what a person uses, often a chat turn to TollChat against the development pricing data; after it, it reruns both unchanged and reports `FIXED` or `NOT_FIXED`. |
| Rubric | [`rubrics/worker.md`](rubrics/worker.md) | What the grader checks before review. |
| Reviewer | [`agents/reviewer.md`](agents/reviewer.md) | Checks the branch against the issue and `CLAUDE.md` from a session that has not seen the worker's reasoning; reports `APPROVE`, `CHANGES REQUESTED` or `BLOCKED` and changes nothing. |
| Environments | [`main.tf`](main.tf) | Self-hosted sandboxes, a write one for the worker and a read one for the reviewer: `tollchat-box-*`. |
| Sandbox | [`sandbox/`](sandbox/) | On the factory box, a poller per slot takes work from Managed Agents and [`spawn.sh`](sandbox/spawn.sh) starts one container per session from the [toolchain image](sandbox/Dockerfile), with a fresh clone and two disposable PostGIS databases. |
| Egress | [`sandbox/egress.nft`](sandbox/egress.nft), [`proxy/allowlist.py`](proxy/allowlist.py) | Sandbox users can reach only their proxy. The sandbox proxies allow any HTTPS host but keep GitHub and Anthropic to listed paths, where they add the GitHub credentials themselves, and add the Phoenix API key to requests for the development Phoenix, so no sandbox holds a token. Only `proxy-write` can push; it and `proxy-read` add the OpenAI and Anthropic keys to model calls, so either verifier can run TollChat. `proxy-corpus` adds only the Exa key, and the corpus sandbox alone reaches `corpus-metadata`, which serves one-hour credentials for `nova-toll-corpus-agent` (bronze documents and catalogs, no deletes) from the Roles Anywhere helper; the certificate key never enters a sandbox. |
| Guard | [`host/guard.py`](host/guard.py), run by [`factory-guard.yml`](../.github/workflows/factory-guard.yml) | Fails a factory pull request that touches a protected path, puts a closing keyword in a commit message, or adds a secret. Protected paths include `factory/`, `.github/`, infrastructure, every `CLAUDE.md` and the Trivy and gitleaks ignore files, so the factory cannot change the rules it runs under. |
| Bootstrap | [`bootstrap.sh`](bootstrap.sh) | Each session's first step: runs `v2/scripts/setup.sh` and reports which [`verify.sh`](../.github/scripts/verify.sh) jobs the sandbox can trust. |
| Log scan | [`log_scan.py`](log_scan.py), then `dispatch.py log-triage`, run by [`factory-log-scan.yml`](../.github/workflows/factory-log-scan.yml) | Each night, collects the errors TollChat's development deployment logged. If there are any, the [log triager](agents/log-triage.md), graded by [its rubric](rubrics/log-triage.md), files an issue for each new bug. Nothing labels those issues `factory`; Ryan does, after reading them. |
| FinOps | [`finops.py`](finops.py), then `dispatch.py finops`, run by [`factory-finops.yml`](../.github/workflows/factory-finops.yml) | On the fifth of each month, reads the closed month and the two before it from Cost Explorer in both accounts, with a role in each that can do nothing else. The [FinOps agent](agents/finops.md), graded by [its rubric](rubrics/finops.md), writes the commentary with no AWS or GitHub access. The dispatcher checks it against `PRIVATE` in [`dispatch.py`](dispatch.py) and posts it under the script's tables as one `[finops]` issue per month, which nothing labels `factory`. |
| Remediation | [`remediate.py`](remediate.py) and `dispatch.py remediate`, run by [`factory-remediate.yml`](../.github/workflows/factory-remediate.yml) | When development loses a poll of a VDOT feed (tolls or travel times), the alarm app files an issue labelled `remediate`. `remediate.py collect` gathers the fetcher's logs, metrics and lost polls, and the [remediation agent](agents/remediate.md), graded by [its rubric](rubrics/remediate.md), gives one verdict: `TRANSIENT`, `CODE` or `HUMAN`. `CODE` files a `[heal]` issue, which the workflow builds the way the rate check does; `HUMAN` tags Ryan. If the alarm fires again while the issue is open, the app adds `remediate` again for a fresh assessment. When it clears, the app adds `recovered`, and `remediate.py heal` has the fetcher backfill the lost polls from VDOT's archive, waits for the loader to load the toll polls, and closes the issue or tags Ryan with what is still missing. |
| Corpus refresh | [`refresh.py`](../v2/corpus/refresh.py), then `dispatch.py corpus-heal` and `corpus-sources`, run by [`factory-corpus-refresh.yml`](../.github/workflows/factory-corpus-refresh.yml) | On the second of each month, and daily while its issue is open, fetches every tracked document again. When one stays broken, the [corpus remediation agent](agents/corpus-remediate.md), graded by [its rubric](rubrics/corpus-remediate.md), gives one verdict: `TRANSIENT`, `SOURCES`, `CODE` or `HUMAN`. `SOURCES` opens a pull request that edits only `sources.json`, merged without Ryan only when `refresh.py --moved` finds the stored content at each new address and required CI passes. |
| Rate check | `dispatch.py rate-check`, run by [`factory-rate-check.yml`](../.github/workflows/factory-rate-check.yml) | On the first of each month, one agent per source in `RATE_SOURCES` runs the [rate checker](agents/rate-check.md) with its source's rules, such as [AAA's](agents/rate-check-aaa.md), graded by [its rubric](rubrics/rate-check.md), against the figures in [`rates.py`](../v2/agent_tools/rates.py), and files an issue when one changed. The [rate reviewer](agents/rate-review.md) re-reads the publisher in a separate session and sends findings back up to three times. On its approval the workflow labels the issue and dispatches `factory-dispatch.yml`, whose admission takes `github-actions[bot]` only for a `[rates]` issue the factory App wrote. |
| Deps | `dispatch.py deps`, run by [`factory-deps.yml`](../.github/workflows/factory-deps.yml) | Each Monday, files a `[deps]` work order as the factory App and starts its build the way the rate check does; while an order is still open, the run fails and names it. The order, `DEPS_BODY` in [`dispatch.py`](dispatch.py), upgrades every dependency outside `factory/` and `.github/` to its newest release at least 7 days old, majors included. Once required CI passes, the dispatcher merges the pull request, but only for an issue whose title and body are that exact order. Ryan bumps the Actions pins, `factory/uv.lock`, the toolchain image and the loader's `loader-requirements.in` by hand; a change to `loader.zip` needs the reviewed compatibility baseline the development plan checks. |
| CVEs | `dispatch.py cves`, run by [`factory-cves.yml`](../.github/workflows/factory-cves.yml) | Each day, Trivy scans `main` for HIGH or CRITICAL vulnerabilities that have a fixed release, dev dependencies included. When it finds one, the workflow files a `[cves]` work order the way the deps lane does. The order, `CVES_BODY` in [`dispatch.py`](dispatch.py), moves only the vulnerable packages to their fixed releases, with no cooldown. Trivy's `scan` in [`trivy.yml`](../.github/workflows/trivy.yml) is a required check, so the dispatcher merges only once the vulnerability is gone. |
| Dashboard | [`dashboard/`](../dashboard/) | Each day, ingests Managed Agents sessions, Anthropic usage and cost, and this repository's issues and `factory/issue-<n>` pull requests into Postgres, and serves [factory.tollchat.ai](https://factory.tollchat.ai/), which sorts work into lanes by issue title prefix. Its alarms file issues through the alarm app. |
| Sync | [`factory-sync.yml`](../.github/workflows/factory-sync.yml) | On a push to `main` that changes an agent, environment or vault, applies [`main.tf`](main.tf) with the Anthropic Terraform provider, state in S3, and stores its `lock` output as `claude-lock.json` on the `factory-state` branch, where the dispatcher reads them. |

## One run

```mermaid
sequenceDiagram
  autonumber
  actor Ryan
  participant GH as GitHub
  participant D as dispatch.py
  participant W as Worker session
  participant G as Grader
  participant R as Reviewer session
  Ryan->>GH: label issue `factory`
  GH->>D: factory-dispatch (start)
  D->>GH: admission checks
  D->>W: user.define_outcome: kickoff + rubric
  D->>GH: "started session …" comment
  W->>W: bootstrap, test, change, push branch
  W->>W: write /mnt/session/outputs/pr-body.md
  loop up to 3 grades
    W->>G: turn ends
    G->>G: rerun checks in the worker's sandbox
    G-->>W: unmet criteria, if any
  end
  D->>D: read the last outcome evaluation
  alt failed: a step only Ryan can take
    D->>GH: open draft pull request, blocked
  else not satisfied
    D->>D: flawed, keep the grader's explanation
  else satisfied
    loop up to 3 reviews
      D->>R: review request + current body
      R-->>D: APPROVE, CHANGES REQUESTED or BLOCKED
      opt changes requested, before the third review
        D->>W: findings
        W-->>D: fixes pushed, updated body
      end
    end
    D->>GH: open draft pull request
    loop up to 3 CI rounds
      GH-->>D: required checks
      D->>W: failing job logs
    end
    D->>GH: mark ready for review
  end
  D->>GH: outcome comment, remove label
```

1. **Admission.** [`admission_problem`](dispatch.py) starts a run only for an open issue that Ryan or the factory's own apps wrote and that Ryan or the alarm app labeled, with no open pull request and no existing `factory/issue-<n>` branch. Otherwise the dispatcher says why on the issue and removes the label. The [issue template](../.github/ISSUE_TEMPLATE/factory.md) shows what a buildable issue looks like.
2. **Build.** [`start_session`](dispatch.py) starts the worker with a `user.define_outcome` event: the kickoff message is the task and [the rubric](rubrics/worker.md) is how it is graded. The worker reads the issue, has its verifier reproduce it, makes the change, has the verifier check it, pushes, and ends its turn with the pull request body, which it also writes to `/mnt/session/outputs/pr-body.md`.
3. **Grade.** When the worker ends its turn, Managed Agents runs a grader in the worker's own sandbox. The grader sees the task, the rubric and the sandbox, not the transcript, so every criterion is something it can rerun or read: the pushed branch, the test both ways, `verify.sh quick`, the guard's protected paths, the verifier's reports in `/mnt/session/outputs/`, and `pr-body.md`. When the verifier could not reproduce the issue and nothing was pushed, the rubric is satisfied and the dispatcher reports `manual`. Unmet criteria go back to the worker, up to the dispatcher's `FEEDBACK_ROUNDS`. The session stays running until the grading ends, so the dispatcher's wait already covers it. When the worker's body starts with a `Blocked:` line naming a step only Ryan can take, the rubric tells the grader to return `failed`, which the dispatcher reports as `blocked`, opening a draft pull request without review.
4. **Review.** A reviewer session in the read sandbox reads the branch and the worker's body; the grader has already run the checks. Its own verifier reproduces the issue on the branch with its non-test changes taken out, then checks it with them put back; `NOT_FIXED` is a finding. If it requests changes, the worker fixes what it agrees with, rebuts the rest in the body and pushes, and a fresh reviewer checks the new head, up to `REVIEW_ROUNDS` reviews. Findings still open after the last review end `flawed`, and a `BLOCKED` verdict ends `blocked`; both open a draft pull request with the findings and skip CI. A round where the worker pushes nothing ends review and goes on to CI. A work order that gets there this way waits for Ryan instead of merging itself.
5. **Pull request and CI.** The dispatcher opens a draft pull request from the worker's final message, adding `Closes #<n>`. While required checks fail, it sends the failing logs to the worker, up to `FEEDBACK_ROUNDS` times. When they pass it marks the pull request ready.
6. **Report.** The dispatcher posts the outcome as a new comment, deletes its "started" comment, removes the label, and Ryan reviews.

Budgets and time limits are the defaults in [`main`](dispatch.py); the workflow does not override them.

## Outcomes

Every run ends with one comment on its issue:

```
The factory's session <link> opened <pr>; required CI passed and it is ready for review.

Outcome: **success** · rubric: `satisfied` · stop reason: `end_turn` · cost: $4.12
```

```mermaid
flowchart TD
  start([worker session stops]) --> ended{ended its turn?}
  ended -- "no, or ran out of time" --> blocked[blocked]
  ended -- yes --> graded{rubric satisfied?}
  graded -- "failed: needs Ryan" --> blocked2["blocked<br/>draft pull request"]
  graded -- no --> flawed1["flawed<br/>grader's explanation attached"]
  graded -- yes --> branch{branch pushed?}
  branch -- no --> manual["manual<br/>worker's last message attached"]
  branch -- yes --> review{reviewer finished with a verdict?}
  review -- no --> blocked
  review -- BLOCKED --> blocked2
  review -- "changes requested after 3 reviews" --> flawed3["flawed<br/>draft pull request"]
  review -- "approved, or no push" --> ci{required CI}
  ci -- passes --> success[success]
  ci -- "still failing after the last round,<br/>or the worker pushed no fix" --> flawed2[flawed]
  ci -- "PR closed" --> manual
  ci -- "out of time" --> blocked
```

| Outcome | Meaning | What to do |
| --- | --- | --- |
| `success` | The rubric was satisfied, the reviewer finished and required CI passes. The only outcome that needs Ryan's review, except a `[deps]` or `[cves]` build, which the dispatcher has already merged. | Review the pull request as deeply as its Assessment's review depth says. |
| `flawed` | The agent produced the wrong thing: it missed the rubric, left review findings open after the last review, or could not make CI pass. | Read the grader's explanation, the findings or the CI rounds, then fix the issue, the prompt or the rubric and rerun. |
| `blocked` | Something outside the agent stopped it: the grader or the reviewer found a step only Ryan can take, time ran out, a session stopped early, or the reviewer gave no verdict. | Take the named step on the draft pull request, or check the linked sessions and the workflow run. |
| `manual` | A deliberate stop for a human, such as a closed pull request. | Decide what happens next. |

## Rerunning an issue

Delete the `factory/issue-<n>` branch, close any open pull request for the issue, and add the `factory` label again.

## Changing the factory

The guard protects all of `factory/`, so changes here go through an ordinary pull request, never the factory itself. When one merges, Factory Sync updates the agents, environments and vaults it changed; the dispatcher and rubric are read from `main` on each run.

[`compose.yaml`](compose.yaml) runs the factory box's trace stack and database relays, including `relay-tollchat` and `relay-pricing`, which let the verifiers run TollChat against its development database with the development agent's two logins; [`guard.py`](host/guard.py) is the part every run depends on.

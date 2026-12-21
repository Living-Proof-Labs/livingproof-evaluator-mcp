# Living Proof MCP evaluator

[Read the published manual](https://docs.livingprooflabs.com/livingproof-evaluator-mcp/).

The MCP evaluator lets a human and an AI assistant review a saved Living Proof
run without rerunning the trial or rewriting its original evidence. See
[human review submissions](docs/human-review-submission.md) for the GitHub
workflow, approval step, and receipt.

A robot trial should not have to wait for an external evaluator. Publish the first judgment from the deterministic checks, then let an authorized evaluator add a second opinion on the same run. Start with one recorded run and one external evaluator. Roboto is a candidate, not a dependency.

## Run the mock verification workflow

In GitHub Actions, choose **Verify and report**. It uses the same released
Verify, Results, and Report actions as the customer workflow, with only a mock
robot and simulator. It saves an initial Results snapshot and attaches the
report built from that exact artifact. This is mock evidence, not a real robot
evaluation. It renders the report with the released
`livingproof-evaluator-mcp` AI Agent view, installed through Report Action's
`packages` input.

An authorized review submitted for a saved mock run through **Receive a human
evaluation** is handed to this workflow. It saves the next Results revision of
that run without rerunning Verify and renders the reviewed revision as a new
`mock-report-<run UUID>-r<revision>` artifact. Mock reports are kept as workflow
artifacts; they are not published to Pages.

## Run the existing G1 MuJoCo hallway demo

In GitHub Actions, choose **G1 MuJoCo hallway → Run workflow** on `main`.
It never runs on commit or push. It uses the pinned verification template trial,
saves the original Results as `livingproof-results-<run UUID>-r1`, and publishes
the report with the Dot evaluation offer. The
[G1 hallway history](https://docs.livingprooflabs.com/livingproof-evaluator-mcp/reports/g1-hallway/)
keeps up to 20 recent successful workflow runs whose report artifacts are still
retained (requested retention: 90 days). Each run gets a separate URL. A workflow
success does not imply that the recorded robot verdict is PASS.

## Prepare a review-ready report history in GitHub Actions

The `prepare-review-history` composite Action
(`.github/actions/prepare-review-history`) builds the multi-run report history
that a consumer workflow publishes for human review. It loads the
default-branch Results history, optionally merges the Results the calling run
just saved (`current-results`), overlays accepted review revisions, and
attaches the AI Agent offer to every run with relative `run/<run id>/` links.
It works for one run or many, up to 20. Consumer workflows call it with one
`uses:` step. See
[human review submissions](docs/human-review-submission.md#prepare-the-review-ready-history-in-a-consumer-workflow).

## Develop the evaluator

Open the shared devcontainer, then run `task verify` and `task package`. From its project environment, run `.venv/bin/livingproof evaluator-mcp --help` or `.venv/bin/livingproof evaluator-mcp status`. These commands do not contact a provider.

Protected main publishes immutable GitHub release assets first. For releases made with the PyPI workflow enabled, the same wheel and source archive are verified and sent to PyPI through [Trusted Publishing](https://github.com/Living-Proof-Labs/livingproof-evaluator-mcp/issues/3) (`publish-pypi.yml`, environment `pypi`). Earlier GitHub releases are not replayed.

## What the offline test proves

The candidate wheel ships a fixture-only module. The installed Verifier invokes
it through a descriptor kept under `tests/fixtures/`, using synthetic evidence
and a separate test run. It returns a synchronous, schema-valid advisory and
does not grade. The test then applies the local lifecycle to the original run
and verifies Pending, completion, replay, rejection, timeout, and unchanged
original evidence.

The released descriptor has no Pending result or late-callback input. Those
states are separate local records in the test, not new Verifier behavior.
Verifier v11.6.0 also includes non-grading advisory results in its aggregate,
so do not add this fixture as an evaluator in a judged run. Nothing contacts
a provider or registers the fixture as a production evaluator.

## Agent-only evaluation design

The remainder of this document describes the separate outbound agent-only flow.

### Connect the systems

These are two separately authorized connections. The evaluator can be Roboto or another service that implements the evaluation contract.

```mermaid
sequenceDiagram
    actor Customer
    participant Repo as Customer GitHub repo
    participant Eval as Evaluator MCP endpoint
    participant GH as GitHub MCP server

    Customer->>Repo: Configure the evaluator, rubric, and deadline
    Customer->>Eval: Approve access to the selected evidence
    opt Evaluator supports GitHub Actions OIDC
        Customer->>Eval: Trust the designated GitHub job identity
    end
    Customer->>GH: Authorize the evaluator's scoped GitHub identity
    Note over Repo,Eval: Outbound: the GitHub job requests an evaluation
    Note over Eval,GH: Return: the evaluator calls the fixed intake workflow
```

## How a run progresses

1. **Publish the preliminary judgment.** Verifier runs the trial once, records the evidence and deterministic outputs, and writes the run manifest. It records which external evaluations were requested, whether they are required or advisory, and when they are due. Reporter shows the preliminary judgment and a **Pending** entry for each outstanding evaluation.
2. **Request the evaluation and exit.** The request identifies the run, the evaluator request, and the exact evidence and rubric to review. The GitHub job saves the request and exits without waiting. The external evaluator works independently.
3. **Accept the response.** The evaluator returns the same Living Proof run ID and request ID with a reference to its structured result. A customer-owned intake job validates the caller, request, and result, and stores the response as a separate record. An identical retry does nothing; a conflicting response does not silently replace an accepted one.
4. **Finalize without running the robot again.** A follow-up Verifier step reads the records for that run and publishes a final judgment when the required evaluations arrive or the deadline is reached. A scheduled check handles deadlines if no one calls back. Reporter reads the latest judgment and available results at the same URL; it does not rebuild the viewer.

### Sequence: from preliminary to final

The open arrows are asynchronous: the first workflow exits after submission, and the result starts a separate workflow.

```mermaid
sequenceDiagram
    participant Verify as Verify job
    participant History as GitHub Actions history
    participant Eval as External evaluator
    participant GH as GitHub MCP
    participant Final as Intake and finalization jobs
    participant View as Reporter

    Verify->>Verify: Run the trial and deterministic checks once
    Verify->>History: Save evidence, preliminary judgment, and pending request
    Verify->>Eval: Submit via MCP with run ID, request ID, and evidence reference
    Eval-->>Verify: Acknowledge receipt
    Note over Verify,Eval: Verify exits without waiting for the judgment
    View->>History: Show preliminary judgment and Pending via published JSON

    alt Evaluator replies before deadline
        Eval-)GH: Return run ID, request ID, and result reference
        GH-)Final: Dispatch the fixed intake workflow
        Final->>History: Validate request and save a separate evaluator record
    else Deadline expires
        Note over Final,History: Scheduled job finds the overdue pending request
    end

    Final->>History: Publish final judgment when ready or overdue
    View->>History: Show latest judgment and available results via published JSON
```

Reporter reads the published JSON, not GitHub's artifact API. The history store stays behind the Results adapter and publishing job.

## One run ID, separate records

Keep the original run and its evidence unchanged. Requests, evaluator responses, and any final judgment are separately identifiable records associated with the same Living Proof run ID. Do not merge the original result files or overwrite the original `run.json`.

The [GitHub Actions Results adapter](https://github.com/Living-Proof-Labs/livingproof-results-github-actions) already lists and loads artifacts by workflow, name prefix, or exact reference as appropriate. For the prototype, put the Living Proof run ID in artifact names for discovery and verify it inside each payload. The existing store rejects different run manifests under the same run ID; correlation and finalization are new behavior, not duplicate run uploads handled by today's adapter.

Keep **judgment** separate from **evaluation state**. A run may have a preliminary PASS and a Pending advisory. A timeout is not a robot failure. If required evidence never comes in, the final judgment should say it is inconclusive rather than claim a pass. An advisory, including a late or timed-out one, never changes the official verdict.

## GitHub return path

The proposed return path is [GitHub MCP's Actions tools](https://github.com/github/github-mcp-server) calling a fixed intake workflow with the run ID, request ID, and an approved result reference. GitHub still dispatches a workflow; Living Proof does not need to host a callback endpoint. The evaluator gets only the access required for the approved integration. The workflow, not the evaluator, decides what to accept and publish. Do not send credentials or raw recordings in dispatch inputs.

[GitHub Actions OIDC](https://docs.github.com/en/actions/reference/security/oidc) is an option for the outbound request if the evaluator supports that trust. It does not authorize the return trip. The evaluator still needs a scoped GitHub identity; the goal is to avoid static credentials in the customer repository. Exact authorization and result transport are part of the prototype, not a claim of existing provider support.

## Proof of concept

- Use one saved public G1 run, one evaluator, and one customer-owned GitHub workflow.
- Show the preliminary PASS and Pending evaluation before the response. After an authenticated reply, show the attributed advisory and final PASS at the same report URL. No robot rerun, evidence rewrite, or viewer rebuild.
- Verify that a duplicate reply is harmless, a wrong run or request ID is rejected, and a deadline completes the judgment without inventing a result.
- Keep scoring changes, general provider onboarding, and a managed service out of scope.

Background: [Living Proof evaluator proposal #10](https://github.com/Living-Proof-Labs/livingproof-evaluator/issues/10) · [Verifier](https://github.com/Living-Proof-Labs/livingproof-verifier) · [Results](https://github.com/Living-Proof-Labs/livingproof-results) · [Reporter](https://github.com/Living-Proof-Labs/livingproof-reporter)

## Add human-assisted evaluation to a saved report

With evaluator-mcp and a Reporter version that supports evaluator views
installed in the same environment, prepare a new report input from an existing
Results run:

```sh
livingproof evaluator-mcp compose-review-run \
  --run saved-results/runs/"$RUN_ID" \
  --output report-results/runs/"$RUN_ID" \
  --public-run-url "https://reports.example/site/print/$RUN_ID/"
```

Rebuild the index in `report-results` with Living Proof Results and pass that
directory to Reporter. Use a URL that the viewer is intentionally allowed to
share. Omit the option for a private or offline report. The installed evaluator
supplies the **AI Agent** offer and the versioned Markdown guide; opening the
offer leaves no pending request.

After a review has been accepted, add `--receipt PATH` for each extracted
artifact from a verified run of the designated intake workflow. Select the
artifact by the authorized workflow run, not by a name supplied in a chat.
Composition checks the receipt's recorded actor and digest; it is not a
signature verifier and cannot make an arbitrary local file trusted. Older
receipts without `accepted-review.json` are not imported. The workflow verifies
the GitHub caller separately from the optional, self-reported
`assisting_client`.

Each accepted request becomes its own result, for example
**aroller + ChatGPT** and **aroller + Claude**. Submitted Markdown and safe
raster images render inline inside the interactive report (Reporter 5.13.0 or
later), its printable pages, and the standalone no-JavaScript run page; active
or unlinked content is omitted safely. The exact rationale, Markdown, and image
bytes stay linked in their original evaluator files, and the original saved
Results stay byte-identical.

## How reviews take part in the run grade

Saved review revisions are graded by Living Proof Verifier
(`livingproof-verifier grade-revision`, Verifier 20.14.0 or later, with
Living Proof Results 4.8.0 or later):

- The **AI Agent** offer is instructional: it is saved with
  `participation: "instructional"` and no `verdict`, so it never grades the run.
- An approved `PASS` or `FAIL` review accepted from the configured submission
  workflow is saved with `participation: "grading"`. An approved `ADVISORY`
  review is saved with `participation: "advisory"` and never changes the grade.
- Each revision keeps the original automated grade as `automated_verdict` and
  records the SHA-256 of the revision it continues as `predecessor_sha256`.
  Its overall `verdict` is the lowest of `automated_verdict` and every approved
  grading review (`FAIL` < `INCONCLUSIVE` < `PASS`). An approved `FAIL` on an
  automated `PASS` run therefore publishes a new revision graded `FAIL`, while
  the original `PASS` and all original evidence stay visible and unchanged.
- Reviews recorded before this change have no `participation`. They stay
  non-grading in later revisions, and published revisions are never rewritten.

The static `run/<run id>/index.html` page shows the revision's overall
`verdict`, and adds the original automated verdict when the two differ.
Checks that a revision continues the original run compare the original
automated verdict, artifacts, and evaluator rows rather than requiring the
overall verdict to stay the same. Automatic publication and inline rendering of
the submitted Markdown and images are not part of this first pass.

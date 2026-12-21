<!-- SPDX-License-Identifier: Apache-2.0 -->

# Human review submissions

A human and an assistant review one saved run. The human approves the exact
payload, and the assistant submits it to the GitHub repository that owns
the results. The original trial evidence does not change.

## Configure a review destination

The receiving workflow is `.github/workflows/submit-review.yml` on `main`.
Install it in the report-owning repository with the matching MCP evaluator
intake code. Reviewers use a GitHub account with permission to dispatch the
workflow. The receiver trusts GitHub’s authenticated caller metadata, not
identity supplied in the review payload. No provider credentials belong in
the report, prompt, or workflow inputs.

Set `--submission-workflow` on `compose-review-run` to the workflow's full
GitHub URL. The attached guide directs assistants to that workflow. With no
destination configured, the guide only offers a draft. To validate a
submission without recording it, use the same workflow with
[`dry_run: true`](review-dry-run.md).

The workflow records the submitted review and GitHub attribution in one
receipt artifact. Select the receipt from the successful workflow run using
the repository, actor, run ID, and request ID. The composer accepts a trusted
receipt from that configured workflow only when it matches the reviewed
`run.json` bytes. The receipt is not proof the result was published.
Production attachment and republication still depend on the Results resolver
and Verifier's validation and indexing of the updated snapshot.

## Reusable intake Action

The intake is packaged as the composite Action
`.github/actions/human-evaluation-intake` in this repository. A consuming
repository checks in a minimal `workflow_dispatch` wrapper at
`.github/workflows/submit-review.yml` on `main` and calls the Action pinned to a
full commit SHA of a release. The wrapper declares the same
`workflow_dispatch` inputs as this repository's `submit-review.yml`
(`dry_run`, `run_id`, `run_sha256`, `request_id`, `verdict`, `rationale`,
`assisting_client`, `review_bundle`) and keeps the trigger and repository
permissions visible:

```yaml
# .github/workflows/submit-review.yml in the consuming repository
name: Receive a human evaluation
on:
  workflow_dispatch:
    inputs:
      dry_run:
        description: Validate without saving a review.
        required: false
        type: boolean
        default: false
      run_id:
        description: Living Proof Results run ID
        required: true
        type: string
      run_sha256:
        description: SHA-256 of the saved run.json bytes shown to the reviewer
        required: true
        type: string
      request_id:
        description: Review request ID
        required: true
        type: string
      verdict:
        description: The user-approved verdict.
        required: true
        type: choice
        options: [PASS, FAIL, ADVISORY]
      rationale:
        description: The user-approved rationale, saved verbatim.
        required: true
        type: string
      assisting_client:
        description: "Optional assisting client: dot, chatgpt, claude, grok, or antigravity."
        required: false
        type: string
      review_bundle:
        description: "Optional base64 ZIP: one Markdown review and small images."
        required: false
        type: string

permissions:
  contents: read
  actions: read

jobs:
  record:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: Living-Proof-Labs/livingproof-evaluator-mcp/.github/actions/human-evaluation-intake@<commit-sha>
```

The Action installs the `livingproof-evaluator-mcp` package from its own pinned
commit and runs the tested `python -m livingproof_evaluator_mcp.submit_review` entry point
(the same `receive` logic as `livingproof evaluator-mcp receive-review`, without needing the
umbrella `livingproof` CLI),
so the Action pin is the intake version. It needs no checkout of this
repository and does not depend on this repository's name, a personal actor
allowlist, or fixture IDs. The receiver trusts GitHub's authenticated caller
metadata for the consuming repository.

An accepted review is retained as the `accepted-review-<workflow run id>`
artifact in the consuming repository, containing `submitted-payload.json`,
`accepted-review.json`, and any `review-bundle/` files. A dry run validates the
caller and payload and records nothing. A rejected request fails the job and
records nothing. The Action exposes an `accepted` output (`true` or `false`).
The Action does not publish, deploy, or send feedback.

## Pull request preview

The PR's verification workflow builds a downloadable report preview with a
synthetic review. This exercises the report format without dispatching a
review or writing to run history. A PR preview is not a submission route.

The PR also uploads **MCP installed-view preview**: Reporter assembles a copy
of the saved system-test run with the exact candidate wheel installed in the
assembly environment. Extract the artifact and serve the directory, for example
with `python -m http.server --bind 127.0.0.1 8000`. Open the report and select
**AI Agent**. In a published PR or release report, the panel opens an agent
chat with the run’s direct URL. An approved submission goes to the repository’s
workflow on `main`. The downloaded
artifact does not publish Pages.

## Composing stacked revisions and attaching the offer in a consumer repository

`human-evaluation-intake` composes accepted receipts into stacked
`livingproof-results-<run id>-r<N>` revisions by default using relative
`run/<run id>/` links, so consumer repositories do not need to hardcode a public
report URL:

```yaml
      - uses: Living-Proof-Labs/livingproof-evaluator-mcp/.github/actions/human-evaluation-intake@<commit-sha>
```

By default, the Action trusts revision-1 `livingproof-results-<run id>-r1`
artifacts produced by `.github/workflows/verify-and-report.yml` on the
repository's default branch (via `push` or `workflow_dispatch`) and retains
reviewed report sites with the `livingproof-report-site-` prefix. When a review
is accepted (not a dry run), it runs
`python -m livingproof_evaluator_mcp.review_publication`, exposes the
`snapshot` output (`<run id>-r<N>`), and retains both the verified successor
Results artifact (`livingproof-results-<run id>-r<N>`) and the reviewed report
site (`<site-prefix><run id>-r<N>`).

Consumer workflows with a custom producer workflow, artifact prefix, or explicit
public report URL can pass optional overrides (`original-workflow`,
`site-prefix`, `public-report-root`, and `report-layout: shared` or `per-run`).

To attach the `ai-agent` view and `review-instructions` role to a rendered
single-run report without modifying the saved `r1` Results or verdict, call
`.github/actions/attach-review-offer` (passing `image` to run inside a released
Living Proof container image with no package overrides, or omitting `image` to
run from the pinned Action commit). Without `public-report-root`, it writes a
relative `run/<run id>/` link into `offer.json` and generates the static
`run/<run id>/index.html` page; the AI Agent panel resolves that relative link
against the hosting HTTPS page URL.

To assemble a multi-run report history that overlays trusted stacked review
revisions (`r2+`) onto loaded `r1` runs, attaches the `ai-agent` offer to
unreviewed `r1` runs, and writes static `run/<run id>/index.html` pages, run
`python -m livingproof_evaluator_mcp.review_history` (or
`livingproof evaluator-mcp prepare-review-history`).

## Prepare the review-ready history in a consumer workflow

To publish a report history that is ready for human review, call
`.github/actions/prepare-review-history`. One `uses:` step replaces loading the
history, falling back when no history exists yet, overlaying accepted review
revisions, attaching offers, and checking that the offers are relative. The
step needs no inline `docker run`, shell, or Python, and it does not call
`report-action` or `attach-review-offer`, so there is no second report artifact
to collide with. The same step works in the `verify-and-report` job and in a
job that republishes the history after a review:

```yaml
      # verify-and-report: merge the Results this run just saved, which the
      # default-branch history cannot list yet because this workflow is still
      # running. On a pull request, also allow them as the fallback.
      - name: Prepare the review-ready history
        uses: Living-Proof-Labs/livingproof-evaluator-mcp/.github/actions/prepare-review-history@<commit-sha>
        with:
          output: ${{ runner.temp }}/livingproof-review-history
          current-results: ${{ runner.temp }}/livingproof-results
          fallback-results: ${{ github.event_name == 'pull_request' && format('{0}/livingproof-results', runner.temp) || '' }}
          image: ${{ env.RUNTIME }}

      # republish after a review: no current-results and no fallback, so a
      # missing history fails.
      - name: Prepare the review-ready history
        uses: Living-Proof-Labs/livingproof-evaluator-mcp/.github/actions/prepare-review-history@<commit-sha>
        with:
          output: ${{ runner.temp }}/livingproof-review-history
          image: ${{ env.RUNTIME }}
```

The Action loads the `livingproof-results-*` saves of `verify-and-report.yml`
on the repository's default branch, keeping up to `limit` recent distinct runs
(default and maximum 20). It publishes at most `limit` runs: the Results
adapter also stages one older run to record whether more history exists, and
that extra run is not published. Only Results saved by producer runs that
completed successfully are eligible. A recorded `FAIL` verdict still completes
the producer successfully. Results from a producer that failed later, was
cancelled, or is still running are left out. It needs `actions: read` and passes
`github.token` by default. When that history does not exist yet, for example on
the first
pull request in a new repository, it uses `fallback-results` if the caller gave
it. Otherwise the step fails. A `fallback-results` path that does not exist or
holds no saved runs counts as no fallback. Pass `fallback-results` only on pull
requests, and leave it empty on default-branch pushes and when republishing
after a review, so a missing history fails instead of publishing only this
run.

`current-results` is the saved Results directory that the calling workflow run
just saved. The default-branch history cannot include that run yet, because
only Results saved by producer runs that completed successfully are eligible
and the calling workflow is still running. When `current-results` is given,
its runs are merged into the completed default-branch history, and a run ID
that appears in both comes from `current-results`. The merged history is then
capped to the newest `limit` runs, including the current run, and the index is
rebuilt before accepted revisions are overlaid and offers are attached. When
no default-branch history exists yet, for example on a new repository's first
default-branch push, `current-results` alone is published, and `source` is
`current-results`. The `current-results` directory itself is never changed. A
`current-results` path that does not exist or holds no saved runs fails the
step. Pass `current-results` in `verify-and-report` after saving this run's
Results, and leave it empty when republishing after a review, so a missing
history still fails. `fallback-results` differs from `current-results`: it is
used only when no default-branch history exists, and it is never merged into
an existing history. When `current-results` is given, `fallback-results` is
not used, because `current-results` already covers a missing history. Passing
only `fallback-results`, or neither input, keeps the earlier behavior.

Load failures other than a missing history always fail the step. That
includes an HTTP or network error, and a download failure for an artifact that
GitHub listed, such as an HTTP 404 on that artifact's download. The Action then
overlays
the latest trusted stacked review revision of each run, attaches the `ai-agent`
offer to every run, and writes the static `run/<run id>/index.html` pages.
Without `public-report-root`, it fails unless every offer links to the relative
`run/<run id>/` page. It sets the `runs` output (the number of runs) and the
`source` output (`default-branch-history`, `current-results` when
`current-results` was published alone because no default-branch history exists
yet, or `fallback-results`). Pass
`artifact-name` to upload the history under a name you choose. Omit `image` to
run the pinned Action commit's package instead of a container image.

The same behavior is available from the command line as
`python -m livingproof_evaluator_mcp.review_history prepare-ready` or
`livingproof evaluator-mcp prepare-review-ready-history`.

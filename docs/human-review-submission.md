<!-- SPDX-License-Identifier: Apache-2.0 -->

# Human review submissions

A human and an assistant review one saved run. The human approves the exact
payload, and the assistant submits it to the GitHub repository that owns
the results. The original verdict and trial evidence do not change.

## Configure a review destination

The receiving workflow is `.github/workflows/submit-review.yml` on `main`.
Install it in the report-owning repository with the matching MCP evaluator
intake code. Set the repository Actions variable `LIVINGPROOF_REVIEWER_IDS`
to the space-separated numeric GitHub IDs of authorized reviewers. An unset
or invalid allowlist rejects submissions. No provider credentials belong in
the report, prompt, workflow inputs, or repository variable.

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
workflow on `main`; it does not change the recorded verdict. The downloaded
artifact does not publish Pages.

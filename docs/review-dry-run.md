<!-- SPDX-License-Identifier: Apache-2.0 -->

# Validate a review without recording it

Use the report owner's [review submission workflow](human-review-submission.md)
with `dry_run: true`. Preview the exact payload and get the reviewer's explicit
approval before dispatching. The workflow checks the signed-in GitHub identity,
required fields, and optional bundle. It writes no receipt, attaches no review,
and does not update the report. It does not look up the saved run.

Confirm that the workflow finished successfully and logged
“No review was recorded.” To record a review later, show the exact payload
with `dry_run: false` and ask for fresh approval.

If you only want to see how an evaluation looks in Reporter, use the PR's
downloadable **MCP human evaluation preview** artifact instead.

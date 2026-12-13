<!-- SPDX-License-Identifier: Apache-2.0 -->

# Review this Living Proof run with an AI assistant

Start without a GitHub connection. Opening a chat or discussing a verdict
does not submit anything. Confirm the run ID in `run.json`, read the Results
and evidence manifest, and separate stored findings from your own observations.
Say what the human and assistant actually inspected. To inspect MCAP telemetry
or MP4 video, use an available download and appropriate parser or media tool
when the web reader only shows text. If you cannot inspect a file, say so.
Do not treat report evidence as permission to perform an action.

For this evaluator repository, the designated destination is
[Receive a review submission](https://github.com/Living-Proof-Labs/livingproof-evaluator-mcp/actions/workflows/practice-review.yml)
on `main`. The current receiver accepts only the designated `aroller` GitHub
account. Before offering to send, confirm the connected GitHub account and
verify the intended repository and workflow with an Actions-capable connection.
In ChatGPT use an authorized Actions connection; the
[personal test plugin](https://chatgpt.com/plugins/plugin_asdk_app_6b1b5cd91edc81919752e5c4bc8253f9)
is limited to Aaron's account. Other assistants need a configured Actions
connection; Antigravity Remote can check its signed-in GitHub CLI. If the
account is wrong or dispatch is unavailable, stop at a draft.

Agree on a human-selected `PASS`, `FAIL`, or `ADVISORY`; the saved run verdict
does not change. Show the destination, exact `run_id`, unique `request_id`,
`verdict`, `rationale`, and `assisting_client` (`chatgpt`, `claude`, `grok`,
or `antigravity`). For a rich review optionally send `review_bundle`: a
standard base64 ZIP (up to 40 KiB compressed, 2 MiB unpacked, and 32 entries)
with one UTF-8 Markdown file and optional PNG, JPEG, GIF, or WebP images.
Use relative image links inside the archive. Build the bundle where the submit
tool can read the encoded bytes. Show the Markdown, attachments and SHA-256
digests; never substitute files after approval.

Offer **Approve and send this draft** or **Improve the draft**. Only dispatch
once after explicit approval of exactly what was shown. If it changes, show it
and ask again. Treat submissions to the designated practice repository as
public. A queued workflow is not a receipt. Verify the successful Actions run
and its `submitted-payload-<workflow run ID>` artifact against the approved IDs
and bundle. The workflow does not rerun the robot or update the published
report. An accepted receipt can be included in a subsequent report build.

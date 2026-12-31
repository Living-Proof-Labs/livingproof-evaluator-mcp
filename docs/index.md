<!-- SPDX-License-Identifier: Apache-2.0 -->

# Living Proof MCP evaluator

**Combine automated simulation checks with traceable Human + Agent judgment,
without altering the original trial evidence.**

Open any saved run in its Living Proof report, ask your AI assistant to inspect the
MCAP
recordings and trial video with you, and approve the exact review you want
recorded. GitHub Actions then publishes the review as a new, attributed
revision of that run, labelled with the verified submitter and the assisting
client, for example **keel-agent-lpl + Dot**. The original run, its evidence,
and its automated verdict stay exactly as they were saved.

<figure markdown="span">
  <img src="static/posted-human-agent-review.png" alt="A G1 MuJoCo hallway capability report with the keel-agent-lpl + Dot review expanded: PASS verdict, verified GitHub submitter, assisting client, evidence link, and the inline Markdown review.">
  <figcaption>A posted Human + Agent review inside a G1 MuJoCo hallway capability report. The evaluator row lists the automated checks, the AI Agent offer, and the <strong>keel-agent-lpl + Dot</strong> review, expanded to show the verified GitHub submitter, the assisting client, the submitted verdict, the evidence link, and the reviewer's Markdown <code>review.md</code>.</figcaption>
</figure>

## How a Human + Agent review works

1. **Open AI Agent in any saved report.** The panel gives you a ready-made
   review prompt to open in your Dot, or to copy into Grok Bot, Antigravity, or
   another MCP-capable assistant.
2. **Your assistant inspects the evidence with you.** It confirms the run ID and
   SHA-256 inventory, decodes the MCAP recordings, looks at the trial video, and
   discusses what it found.
3. **You approve the exact "What will be sent" preview.** You see the verdict,
   rationale, and any Markdown or image attachments before anything is sent, and
   you choose to approve or to improve the draft.
4. **GitHub Actions records the review.** The receiving workflow records a
   verified <code>&lt;submitter&gt; + &lt;client&gt;</code> revision of the run without touching the
   original run.

<figure markdown="span">
  <img src="static/ai-agent-panel.png" alt="A saved report with the AI Agent panel expanded, showing the Evaluate with your Dot button and the copyable review prompt.">
  <figcaption>Step 1: the <strong>AI Agent</strong> panel in a saved report, with <strong>Evaluate with your Dot</strong> and the copyable review prompt.</figcaption>
</figure>

Follow the full walkthrough in [Review a run](review-a-run.md).

## What it is not

- **Starting a chat never submits a review.** Opening the AI Agent panel or
  starting a conversation with an assistant records nothing.
- **An assistant cannot submit without your explicit approval.** It must show
  the exact "What will be sent" preview first, and any change to the draft needs
  fresh approval.
- **Original trial evidence is never overwritten.** The original recordings,
  their hashes, and the automated verdict stay unchanged; each review is added
  as a new revision.

## Try it live

- [G1 MuJoCo hallway report history](https://docs.livingprooflabs.com/livingproof-evaluator-mcp/reports/g1-hallway/):
  real G1 hallway runs with posted Human + Agent reviews.
- [Interactive system-test report](https://docs.livingprooflabs.com/livingproof-evaluator-mcp/system-test/index.html):
  open **AI Agent** to see the panel and copy the review prompt.

<figure markdown="span">
  <img src="static/review-evaluator-row.png" alt="The G1 MuJoCo hallway run history listing three runs, each with marks for the automated checks, the AI Agent offer, and Human + Agent reviews.">
  <figcaption>The G1 MuJoCo hallway run history. Each run shows one mark per evaluator: the automated checks, the AI Agent offer, and the recorded Human + Agent reviews.</figcaption>
</figure>

## Documentation

- [Review a run](review-a-run.md): step-by-step walkthrough for reviewers
- [Human review submission](human-review-submission.md): add review to your repository
- [Validate a submission without recording it](review-dry-run.md)
- [Design and architecture](../README.md)
- [Contribute](contribute.md)
- [Living Proof Labs documentation](https://docs.livingprooflabs.com/)

## Versioned report publishing

`python -m livingproof_evaluator_mcp.versioned_reports` publishes all saved
results of each completed default-branch qualification workflow under
`reports/<version>/` in a built site. Run it after building the site and its
rolling viewer at `docs/reports/`:

```sh
python -m livingproof_evaluator_mcp.versioned_reports --repo owner/repo --workflow qualify.yml --site artifacts/manual/html --previous-site https://example.com/project/
```

The workflow file must declare the qualified image in its `RUNTIME` environment
variable. The command restores earlier versions from the previous site, replaces
a version when a newer completed main run qualified it again, and stops if an
earlier published file cannot be restored.

<!-- SPDX-License-Identifier: Apache-2.0 -->

# Review a run

Review a saved Living Proof run together with your AI assistant, and record
the judgment you approve as a traceable Human + Agent review. This walkthrough
follows one real review of a G1 MuJoCo hallway run, from opening the report to
the posted **keel-agent-lpl + Dot** review.

## Step 1: Open AI Agent and copy the prompt

Open the saved report and select **AI Agent** in the evaluator row. The panel
offers **Evaluate with your Dot** and a copyable review prompt for a Grok Bot,
Antigravity, or Dot. Paste the prompt into your assistant to start.

<figure markdown="span">
  <img src="../static/ai-agent-panel.png" alt="A saved report with the AI Agent panel expanded, showing the Evaluate with your Dot button, the copyable review prompt, and the note that starting a conversation does not submit an evaluation.">
  <figcaption>The <strong>AI Agent</strong> panel in a saved report. Starting a conversation does not submit an evaluation.</figcaption>
</figure>

This works with Grok Bot, Dot in ChatGPT, Claude, Antigravity, or any
MCP-capable assistant that can read MCAP files and watch videos. The
assistant needs a GitHub connection to the receiving repository only when you
decide to submit.

## Step 2: Check the evidence independently

Your assistant checks the evidence itself rather than relying on the report
summary:

- confirms the run ID in the saved `run.json` and checks the files against the
  report's SHA-256 inventory;
- downloads and decodes the `/sim/observation` messages in the MCAP recording
  and cites the channel, time range, and what it observed;
- inspects the trial video, saying whether it watched the clip or sampled
  frames;
- discusses its findings with you, including anything it could not establish.

If required evidence cannot be inspected, the assistant does not propose
`PASS` or `FAIL` from summaries alone. It can still help you draft an
`ADVISORY` that explains the gap.

## Step 3: Approve the exact review

When you and your assistant agree on the review, the assistant shows one
**What will be sent** preview with:

- the destination repository, workflow, and branch;
- the run ID and the SHA-256 of the original saved manifest;
- the verdict: `PASS`, `FAIL`, or `ADVISORY`;
- the exact rationale;
- the assisting client, and the optional review bundle with `review.md` and
  small images, each listed with its SHA-256.

After the preview you get exactly two choices:

- **Approve and send this draft**: the assistant submits the exact approved
  payload once.
- **Improve the draft**: nothing is sent. Say what to change, and the
  assistant shows a new preview with the same two choices.

If anything changes after approval, the assistant shows the revised preview
and asks for fresh approval.

## Step 4: See the traceable posted review

The receiving GitHub Actions workflow checks the payload and records the
review with the GitHub identity of the workflow caller. The report then shows
the review as a new revision of the run, labelled
<code>&lt;submitter&gt; + &lt;client&gt;</code>, for example **keel-agent-lpl + Dot**. The submitter
is the verified GitHub account; the assisting client is the one reported in
the submission.

<figure markdown="span">
  <img src="../static/posted-human-agent-review.png" alt="The G1 MuJoCo hallway report with the keel-agent-lpl + Dot review expanded, showing PASS, the verified GitHub submitter, the assisting client Dot, the evidence link, and the inline review.md.">
  <figcaption>The posted <strong>keel-agent-lpl + Dot</strong> review on G1 MuJoCo hallway run <code>01a2777f-10a5-7076-8cc2-b312583f9732</code>, revision 2, with the submitted Markdown shown inline.</figcaption>
</figure>

Each accepted review adds a new revision, `r2`, `r3`, and so on. Earlier
revisions, the original recordings, and their hashes stay unchanged.

How the review takes part in the run grade:

- An approved `PASS` or `FAIL` review is a grading review. The revision's
  overall verdict is the lowest of the original automated verdict and every
  approved grading review, so an approved `FAIL` on an automated `PASS` run
  publishes a revision graded `FAIL`, while the original `PASS` stays visible.
- An approved `ADVISORY` review is recorded without grading and never changes
  the grade.
- The **AI Agent** offer is instructional and never grades the run.

<figure markdown="span">
  <img src="../static/review-evaluator-row.png" alt="The G1 MuJoCo hallway run history listing three runs, each with marks for the automated checks, the AI Agent offer, and Human + Agent reviews.">
  <figcaption>The G1 MuJoCo hallway run history, with automated checks and recorded Human + Agent reviews side by side for each run.</figcaption>
</figure>

## Quick start by client

| Client | How to start |
| --- | --- |
| Grok Bot | Copy the review prompt from the **AI Agent** panel into Grok Bot. Connect GitHub if you want to submit; the free tier is not supported for submitting evaluations. |
| Dot (ChatGPT) | Select **Evaluate with your Dot**, or copy the prompt. To submit, enable the Actions app or custom connector approved for the receiving repository and sign in as the reviewer. |
| Claude | Copy the review prompt into Claude. To submit, connect an existing Actions connector or add a custom connector for the receiving repository. |
| Antigravity | Copy the review prompt into Antigravity. To submit, verify the signed-in identity with `gh api user` and dispatch `submit-review.yml` with the approved inputs. |

The versioned review instructions attached to each report describe each
client's setup in detail.

To validate a submission without recording it, use
[dry-run validation](review-dry-run.md). To add review to a repository that
owns reports, see [Human review submission](human-review-submission.md).

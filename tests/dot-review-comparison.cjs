// SPDX-License-Identifier: Apache-2.0
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");

const script = readFileSync(process.argv[2], "utf8");
const run = "01a2777f-10a5-7076-8cc2-b312583f9732";
const other = "01a27775-6e83-7439-85ef-38b866ac833a";
const root = "https://docs.example.test/mcp/reports/g1-hallway/";
const offered = `${root}${run}/run/${run}/`;

function offeredPrompt(page, offer, { details = false, failRead = false } = {}) {
  const parent = { postMessage() {} };
  const handlers = {};
  const nodes = new Map();
  const getElementById = (name) => {
    if (!nodes.has(name)) {
      nodes.set(name, {
        addEventListener() {},
        removeAttribute(attribute) { delete this[attribute]; },
        setAttribute(attribute, value) { this[attribute] = value; },
      });
    }
    return nodes.get(name);
  };
  vm.runInNewContext(script, {
    document: { getElementById },
    window: { parent, addEventListener(type, handler) { handlers[type] = handler; } },
    ResizeObserver: class { observe() {} },
    URL, URLSearchParams,
  });
  const path = "evaluators/ai-agent/output/offer.json";
  getElementById("view").getBoundingClientRect = () => ({ bottom: 0 });
  const receive = (data) => handlers.message({
    source: parent, data: { protocol: "livingproof-view/1", ...data },
  });
  receive({ type: "init", page_url: page, files: offer === undefined ? [] : [{ path }] });
  if (offer !== undefined) {
    receive({ type: "file", ok: !failRead, id: 1, path, text: JSON.stringify({ run_url: offer }) });
  }
  if (details) return {
    buttonHidden: getElementById("dot").hidden,
    copyHidden: getElementById("prompt-copy").hidden,
    reason: getElementById("launch-unavailable").textContent,
    reasonHidden: getElementById("launch-unavailable").hidden,
  };
  const href = getElementById("dot").href;
  return href ? new URL(href).searchParams.get("q") : undefined;
}

const expected = "Help me evaluate this robot run: " + offered;
assert.equal(offeredPrompt(`${root}compare/#run=${run}`, offered), expected);
assert.equal(offeredPrompt(`${root}compare/index.html#run=${run}`, offered), expected);
assert.equal(offeredPrompt(`${root}${run}/#run=${run}`, offered), expected);
assert.equal(offeredPrompt(`${root}compare/#run=${other}`, offered), undefined);
assert.equal(offeredPrompt(`${root}compare/`, offered), undefined);
assert.equal(offeredPrompt(`${root}other/compare/#run=${run}`, offered), undefined);
assert.equal(offeredPrompt(`${root}compare/#run=${run}`, offered.replace("docs.example", "bad.example")), undefined);

assert.deepEqual(offeredPrompt(`${root}compare/#run=${run}`, offered, { details: true }), {
  buttonHidden: false, copyHidden: false, reason: "No shareable review link is configured for this run.", reasonHidden: true,
});
const mismatch = offeredPrompt(`${root}compare/#run=${other}`, offered, { details: true });
assert.equal(mismatch.buttonHidden, true);
assert.equal(mismatch.copyHidden, true);
assert.equal(mismatch.reasonHidden, false);
assert.match(mismatch.reason, /does not match the saved run/);
assert.match(offeredPrompt(`${root}compare/`, offered, { details: true }).reason, /Select a run/);
assert.match(offeredPrompt(`${root}compare/#run=${run}`, undefined, { details: true }).reason, /has no review link/);
assert.match(offeredPrompt(`${root}compare/#run=${run}`, offered, { details: true, failRead: true }).reason, /could not read/);

// Relative run/<run_id>/ links resolve against the hosting page URL on custom
// domains, *.github.io/<repo>/, and /pr/<n>/ preview paths.
const relativeOffer = `run/${run}/`;
const hosts = [
  "https://docs.example.test/robot-reports/reports/history/",
  "https://owner.github.io/robot-reports/",
  "https://docs.example.test/livingproof-evaluator-mcp/pr/111/system-test/",
];
for (const host of hosts) {
  const expectedRelative = `Help me evaluate this robot run: ${host}run/${run}/`;
  assert.equal(offeredPrompt(host, relativeOffer), expectedRelative);
  assert.equal(offeredPrompt(`${host}#run=${run}`, relativeOffer), expectedRelative);
  assert.equal(offeredPrompt(`${host}index.html#run=${run}`, relativeOffer), expectedRelative);
  assert.equal(offeredPrompt(`${host}#run=${other}`, relativeOffer), undefined);
  assert.equal(offeredPrompt(`${host}#run=${run}`, `../other/run/${run}/`), undefined);
  assert.equal(offeredPrompt(`${host}#run=${run}`, `//evil.example/run/${run}/`), undefined);
  assert.equal(offeredPrompt(`${host}#run=${run}`, ""), undefined);
  assert.equal(offeredPrompt(`${host}#run=${run}`, "   "), undefined);
}
assert.equal(offeredPrompt(`http://localhost:8000/#run=${run}`, relativeOffer), undefined);
assert.equal(offeredPrompt(`file:///tmp/report/index.html#run=${run}`, relativeOffer), undefined);

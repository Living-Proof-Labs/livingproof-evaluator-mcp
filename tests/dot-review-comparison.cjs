// SPDX-License-Identifier: Apache-2.0
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");

const script = readFileSync(process.argv[2], "utf8");
const run = "01a2777f-10a5-7076-8cc2-b312583f9732";
const other = "01a27775-6e83-7439-85ef-38b866ac833a";
const root = "https://docs.example.test/mcp/reports/g1-hallway/";
const offered = `${root}${run}/run/${run}/`;

function offeredPrompt(page, offer) {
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
  receive({ type: "init", page_url: page, files: [{ path }] });
  receive({ type: "file", ok: true, id: 1, path, text: JSON.stringify({ run_url: offer }) });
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

// SPDX-License-Identifier: Apache-2.0
(() => {
  "use strict";
  const protocol = "livingproof-view/1";
  const panel = document.getElementById("view");
  const dot = document.getElementById("dot");
  const copyPanel = document.getElementById("prompt-copy");
  const promptField = document.getElementById("review-prompt");
  const copyButton = document.getElementById("copy-prompt");
  const copyStatus = document.getElementById("copy-status");
  const unavailable = document.getElementById("launch-unavailable");
  let initialized = false;
  let pageUrl;
  let offeredRunUrl;
  let noOfferReason;

  // Grow the read-only prompt so a long run link wraps in full instead of
  // scrolling sideways or hiding lines inside the field.
  function fitPrompt() {
    if (copyPanel.hidden || !promptField.style) return;
    promptField.style.height = "auto";
    const border = promptField.offsetHeight - promptField.clientHeight;
    promptField.style.height = promptField.scrollHeight + border + "px";
  }

  let copyReset;
  function showCopyResult(copied) {
    clearTimeout(copyReset);
    copyButton.textContent = copied ? "Copied" : "Copy review prompt";
    copyStatus.dataset.state = copied ? "copied" : "manual";
    copyStatus.textContent = copied
      ? "Copied. Paste it into your Grok Bot, Antigravity, or Dot."
      : "Automatic copy is unavailable. Copy the selected prompt.";
    if (copied) {
      copyReset = setTimeout(() => {
        copyButton.textContent = "Copy review prompt";
      }, 2000);
    }
  }

  function setLaunch(sharedUrl, reason = "No shareable review link is configured for this run.") {
    dot.removeAttribute("href");
    dot.hidden = true;
    copyPanel.hidden = true;
    promptField.value = "";
    copyStatus.textContent = "";
    copyButton.textContent = "Copy review prompt";
    unavailable.hidden = false;
    unavailable.textContent = reason;
    if (typeof sharedUrl !== "string" || typeof pageUrl !== "string") return;
    if (!sharedUrl.trim()) {
      unavailable.textContent = "The report supplied an invalid review link.";
      return;
    }
    let report, opened;
    try {
      opened = new URL(pageUrl);
      report = new URL(sharedUrl, opened);
    } catch {
      unavailable.textContent = "The report supplied an invalid review link.";
      return;
    }
    if (report.protocol !== "https:" || report.origin !== opened.origin ||
        report.username || report.password || report.search || report.hash) {
      unavailable.textContent = "The review link is not a shareable HTTPS link on this report site.";
      return;
    }
    const run = report.pathname.match(/\/(?:run|print)\/([0-9a-f-]{36})\/$/)?.[1];
    if (!run) {
      unavailable.textContent = "The review link does not identify a saved run.";
      return;
    }
    const selected = new URLSearchParams(opened.hash.slice(1)).get("run");
    const root = report.pathname.replace(/(?:run|print)\/[0-9a-f-]{36}\/$/, "");
    const reportIndex = [root, root + "index.html"].includes(opened.pathname);
    // Older Reporter versions mount the selected run's evaluator without setting
    // a hash on single-run reports. The file response is scoped to that frame.
    const matchingIndex = reportIndex && (!opened.hash || selected === run);
    // A G1 comparison embeds a standalone offer for the selected saved run.
    // Permit only its sibling comparison page and only with that exact run selected.
    const standaloneSuffix = run + "/";
    const compareRoot = root.endsWith("/g1-hallway/" + standaloneSuffix)
      ? root.slice(0, -standaloneSuffix.length) + "compare/"
      : null;
    const matchingComparison = compareRoot && selected === run &&
      [compareRoot, compareRoot + "index.html"].includes(opened.pathname);
    if (opened.pathname !== root + "run/" + run + "/" && !matchingIndex && !matchingComparison) {
      unavailable.textContent = compareRoot && [compareRoot, compareRoot + "index.html"].includes(opened.pathname) && !selected
        ? "Select a run in the comparison to review it with an AI agent."
        : "This page does not match the saved run in the review link. Open the standalone report from the history.";
      return;
    }
    const reviewUrl = report;
    const prompt = "Help me evaluate this robot run: " + reviewUrl.href;
    const chat = new URL("https://chatgpt.com/dots");
    chat.searchParams.set("q", prompt);
    dot.href = chat.href;
    promptField.value = prompt;
    copyPanel.hidden = false;
    fitPrompt();
    dot.hidden = false;
    unavailable.hidden = true;
  }

  dot.addEventListener("click", (event) => {
    event.preventDefault();
    if (dot.hasAttribute("href")) send("open", { url: dot.href });
  });

  copyButton.addEventListener("click", async (event) => {
    if (!event.isTrusted || copyPanel.hidden || !promptField.value) return;
    const prompt = promptField.value;
    let copied = false;
    try {
      await navigator.clipboard.writeText(prompt);
      copied = true;
    } catch {
      // A sandboxed document may lack the async clipboard API. Use the user's
      // click to copy the selected field instead of loosening iframe permissions.
      if (promptField.value !== prompt || copyPanel.hidden) return;
      promptField.focus();
      promptField.select();
      try {
        copied = document.execCommand("copy");
      } catch {
        // Leave the field selected for the reader to copy manually.
      }
    }
    if (promptField.value !== prompt || copyPanel.hidden) return;
    if (copied) copyButton.focus();
    showCopyResult(copied);
  });

  function send(type, fields = {}) {
    window.parent.postMessage({ protocol, type, ...fields }, "*");
  }

  function sendHeight(type) {
    send(type, { height: Math.ceil(panel.getBoundingClientRect().bottom) });
  }

  function applyTheme(theme) {
    if (!theme) return;
    const style = document.documentElement.style;
    const tokens = theme.tokens || {};
    for (const name of ["bg", "surface", "text", "muted", "border", "link", "pass", "fail", "inconclusive", "font"]) {
      if (typeof tokens[name] === "string") style.setProperty("--" + name, tokens[name]);
    }
    document.documentElement.style.colorScheme = theme.scheme === "dark" ? "dark" : "light";
  }

  window.addEventListener("message", (event) => {
    const message = event.data;
    if (event.source !== window.parent || message?.protocol !== protocol) return;
    if (message.type === "init") {
      applyTheme(message.theme);
      pageUrl = message.page_url;
      offeredRunUrl = undefined;
      const offer = message.files?.find(({ path }) => path === "evaluators/ai-agent/output/offer.json");
      if (offer) {
        noOfferReason = "Loading the review link for this run…";
        setLaunch(null, noOfferReason);
        send("read", { id: 1, path: offer.path });
      } else {
        noOfferReason = "This report has no review link for the selected run.";
        setLaunch(null, noOfferReason);
      }
      initialized = true;
      sendHeight("rendered");
    } else if (message.type === "page" && initialized) {
      pageUrl = message.page_url;
      setLaunch(offeredRunUrl, noOfferReason);
    } else if (message.type === "file" && message.id === 1 &&
        message.path === "evaluators/ai-agent/output/offer.json") {
      if (!message.ok) {
        offeredRunUrl = undefined;
        noOfferReason = "Reporter could not read the review link for this run.";
        setLaunch(null, noOfferReason);
        return;
      }
      try {
        offeredRunUrl = JSON.parse(message.text).run_url;
        noOfferReason = undefined;
        setLaunch(offeredRunUrl);
      } catch {
        offeredRunUrl = undefined;
        noOfferReason = "The report supplied an invalid review link.";
        setLaunch(null, noOfferReason);
      }
    } else if (message.type === "theme") {
      applyTheme(message.theme);
    }
  });
  new ResizeObserver(() => {
    if (initialized) sendHeight("resize");
  }).observe(panel);
  let lastWidth = panel.clientWidth;
  new ResizeObserver(() => {
    if (panel.clientWidth !== lastWidth) {
      lastWidth = panel.clientWidth;
      fitPrompt();
    }
  }).observe(panel);
  send("ready");
})();

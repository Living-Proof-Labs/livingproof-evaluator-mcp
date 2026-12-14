// SPDX-License-Identifier: Apache-2.0
(() => {
  "use strict";
  const protocol = "livingproof-view/1";
  const panel = document.getElementById("view");
  const chatgpt = document.getElementById("chatgpt");
  const claude = document.getElementById("claude");
  const grok = document.getElementById("grok");
  const antigravity = document.getElementById("antigravity");
  const providers = [chatgpt, claude, grok, antigravity];
  const copyPanel = document.getElementById("antigravity-copy");
  const promptField = document.getElementById("review-prompt");
  const copyButton = document.getElementById("copy-prompt");
  const copyStatus = document.getElementById("copy-status");
  const unavailable = document.getElementById("launch-unavailable");
  let initialized = false;
  let pageUrl;
  let offeredRunUrl;

  function setLaunch(sharedUrl) {
    for (const link of providers) {
      link.removeAttribute("href");
      link.setAttribute("aria-disabled", "true");
    }
    copyPanel.hidden = true;
    promptField.value = "";
    copyStatus.textContent = "";
    unavailable.hidden = false;
    if (typeof sharedUrl !== "string" || typeof pageUrl !== "string") return;
    let report, opened;
    try {
      report = new URL(sharedUrl);
      opened = new URL(pageUrl);
    } catch {
      return;
    }
    if (report.protocol !== "https:" || report.origin !== opened.origin ||
        report.username || report.password || report.search || report.hash) return;
    const run = report.pathname.match(/\/(?:run|print)\/([0-9a-f-]{36})\/$/)?.[1];
    if (!run) return;
    const selected = new URLSearchParams(opened.hash.slice(1)).get("run");
    const root = report.pathname.replace(/(?:run|print)\/[0-9a-f-]{36}\/$/, "");
    const reportIndex = [root, root + "index.html"].includes(opened.pathname);
    // Older Reporter versions mount the selected run's evaluator without setting
    // a hash on single-run reports. The file response is scoped to that frame.
    const matchingIndex = reportIndex && (!opened.hash || selected === run);
    if (opened.pathname !== root + "run/" + run + "/" && !matchingIndex) return;
    const reviewUrl = report;
    const prompt = "Help me evaluate this robot run: " + reviewUrl.href;
    for (const [link, address] of [
      [chatgpt, "https://chatgpt.com/"],
      [claude, "https://claude.ai/new"],
      [grok, "https://grok.com/"],
    ]) {
      const chat = new URL(address);
      chat.searchParams.set("q", prompt);
      link.href = chat.href;
    }
    antigravity.href = "https://antigravity.google.com/remote/";
    promptField.value = prompt;
    copyPanel.hidden = false;
    for (const link of providers) link.removeAttribute("aria-disabled");
    unavailable.hidden = true;
  }

  for (const link of providers) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      if (link.hasAttribute("href")) send("open", { url: link.href });
    });
  }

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
    copyStatus.textContent = copied
      ? "Copied. Paste it into Antigravity Remote."
      : "Automatic copy is unavailable. Copy the selected prompt.";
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
    for (const name of ["text", "muted", "font"]) {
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
      setLaunch(null);
      const offer = message.files?.find(({ path }) => path === "evaluators/ai-agent/output/offer.json");
      if (offer) send("read", { id: 1, path: offer.path });
      initialized = true;
      sendHeight("rendered");
    } else if (message.type === "page" && initialized) {
      pageUrl = message.page_url;
      setLaunch(offeredRunUrl);
    } else if (message.type === "file" && message.ok && message.id === 1 &&
        message.path === "evaluators/ai-agent/output/offer.json") {
      try {
        offeredRunUrl = JSON.parse(message.text).run_url;
        setLaunch(offeredRunUrl);
      } catch {
        offeredRunUrl = undefined;
        setLaunch(null);
      }
    } else if (message.type === "theme") {
      applyTheme(message.theme);
    }
  });
  new ResizeObserver(() => {
    if (initialized) sendHeight("resize");
  }).observe(panel);
  send("ready");
})();

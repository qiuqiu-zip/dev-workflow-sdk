const fs = require("fs");

function lineValue(block, key) {
  const match = block.match(new RegExp(`^\\s*${key}:\\s*(.+)\\s*$`, "m"));
  return match ? match[1].trim() : "";
}

function parseControls(text) {
  const parts = String(text || "").split("CODEX_CONTROL:");
  return parts.slice(1).map((part) => {
    const block = "CODEX_CONTROL:" + part;
    return {
      block,
      verdict: lineValue(block, "GPT_VERDICT"),
      run: lineValue(block, "SUPERVISION_RUN_ID"),
      result: lineValue(block, "SUPERVISION_RESULT_ID"),
      nonce: lineValue(block, "CONTROL_NONCE"),
      nextTaskStatus: lineValue(block, "NEXT_TASK_STATUS"),
      nextInstruction: lineValue(block, "NEXT_CODEX_INSTRUCTION"),
    };
  });
}

function stripHtml(html) {
  return String(html || "")
    .replace(/<script[\s\S]*?<\/script>/gi, " ")
    .replace(/<style[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]+>/g, "\n")
    .replace(/&nbsp;/g, " ")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

function extractFixtureTexts(html) {
  const source = String(html || "");
  const assistantTexts = [];
  const roleRe = /<([\w-]+)(?=[^>]*data-message-author-role=["']assistant["'])[^>]*>([\s\S]*?)<\/\1>/gi;
  for (let match; (match = roleRe.exec(source)); ) assistantTexts.push(stripHtml(match[2]));
  const articleRe = /<article\b[^>]*>([\s\S]*?)<\/article>/gi;
  for (let match; (match = articleRe.exec(source)); ) assistantTexts.push(stripHtml(match[1]));
  const markdownRe = /<([\w-]+)(?=[^>]*class=["'][^"']*(?:markdown|prose)[^"']*["'])[^>]*>([\s\S]*?)<\/\1>/gi;
  for (let match; (match = markdownRe.exec(source)); ) assistantTexts.push(stripHtml(match[2]));
  assistantTexts.push(stripHtml(source).slice(-12000));
  return assistantTexts.filter((text) => text.trim());
}

function chooseControlFromTexts(texts, expected) {
  const candidates = [];
  for (const text of texts) {
    for (const control of parseControls(text)) {
      candidates.push(control);
    }
    if (!parseControls(text).length && /GPT_VERDICT:\s*\S+/.test(text)) {
      candidates.push({
        block: text,
        verdict: lineValue(text, "GPT_VERDICT"),
        run: lineValue(text, "SUPERVISION_RUN_ID"),
        result: lineValue(text, "SUPERVISION_RESULT_ID"),
        nonce: lineValue(text, "CONTROL_NONCE"),
        nextTaskStatus: lineValue(text, "NEXT_TASK_STATUS"),
        nextInstruction: lineValue(text, "NEXT_CODEX_INSTRUCTION"),
      });
    }
  }
  const reversed = candidates.reverse();
  const hasExpected = Boolean(expected.sup || expected.res || expected.nonce);
  if (hasExpected) {
    return (
      reversed.find((item) => item.run === expected.sup && item.result === expected.res && item.nonce === expected.nonce) ||
      reversed.find((item) => expected.nonce && item.nonce === expected.nonce && item.verdict) ||
      null
    );
  }
  return reversed.find((item) => item.verdict);
}

function parseFixture(file, expected) {
  const html = fs.readFileSync(file, "utf8");
  const texts = extractFixtureTexts(html);
  const control = chooseControlFromTexts(texts, expected);
  if (control) {
    return {
      status: "FRESH_CONTROL_RECEIVED",
      verdict: control.verdict,
      nextTaskStatus: control.nextTaskStatus,
      nextInstruction: control.nextInstruction,
      matchedExpectedIds: control.run === expected.sup && control.result === expected.res && control.nonce === expected.nonce,
      block: control.block.slice(0, 4000),
    };
  }
  return {
    status: "PARSE_FAILED_WITH_TAIL_SUMMARY",
    tailSummary: texts.join("\n---\n").slice(-4000),
  };
}

async function cdp(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", reject, { once: true });
  });
  let id = 0;
  const pending = new Map();
  ws.addEventListener("message", (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result);
    }
  });
  return {
    send(method, params = {}) {
      const callId = ++id;
      ws.send(JSON.stringify({ id: callId, method, params }));
      return new Promise((resolve, reject) => pending.set(callId, { resolve, reject }));
    },
    close() { ws.close(); },
  };
}

async function browserTexts(client) {
  const expression = `(() => {
    const visible = (el) => !!(el && el.offsetParent !== null);
    const selectors = ['[data-message-author-role="assistant"]', 'article', '.markdown', '.prose'];
    const texts = [];
    for (const selector of selectors) {
      for (const el of Array.from(document.querySelectorAll(selector)).filter(visible)) {
        const text = (el.innerText || el.textContent || '').trim();
        if (text) texts.push(text);
      }
    }
    const body = document.body ? document.body.innerText || '' : '';
    texts.push(body.slice(-12000));
    const generatingButton = !!Array.from(document.querySelectorAll('button')).find((el) => {
      const label = [el.getAttribute('aria-label'), el.textContent].join(' ');
      return /stop generating|停止生成|正在生成|正在思考|已思考/i.test(label);
    });
    const thinkingText = /正在思考|已思考\s*\d+\s*s|已思考\s*\d+\s*秒/i.test(body.slice(-3000));
    return { texts, generating: generatingButton || thinkingText };
  })()`;
  const result = await client.send("Runtime.evaluate", { expression, returnByValue: true });
  return result.result.value || { texts: [], generating: false };
}

async function pollBrowser(options) {
  const deadline = Date.now() + options.timeoutMs;
  const tabs = await (await fetch("http://127.0.0.1:9222/json")).json();
  const tab = tabs.find((item) => item.url && item.url.includes(options.conversationId));
  if (!tab) throw new Error("target tab not found");
  const client = await cdp(tab.webSocketDebuggerUrl);
  let lastStable = "";
  let stableCount = 0;
  try {
    await client.send("Runtime.enable");
    await client.send("Page.enable");
    await client.send("Page.bringToFront");
    while (Date.now() < deadline) {
      const { texts, generating } = await browserTexts(client);
      const control = chooseControlFromTexts(texts, options.expected);
      if (control) {
        return {
          status: "FRESH_CONTROL_RECEIVED",
          verdict: control.verdict,
          nextTaskStatus: control.nextTaskStatus,
          nextInstruction: control.nextInstruction,
          matchedExpectedIds: control.run === options.expected.sup && control.result === options.expected.res && control.nonce === options.expected.nonce,
          block: control.block.slice(0, 4000),
        };
      }
      const tail = texts.join("\n---\n").slice(-4000);
      if (!generating && tail === lastStable) stableCount += 1;
      else stableCount = 0;
      lastStable = tail;
      if (!generating && stableCount >= 2) {
        return { status: "PARSE_FAILED_WITH_TAIL_SUMMARY", tailSummary: tail };
      }
      await new Promise((resolve) => setTimeout(resolve, options.intervalMs));
    }
    return { status: "WAIT_TIMEOUT_NON_TERMINAL", tailSummary: lastStable };
  } finally {
    client.close();
  }
}

async function main() {
  const args = new Map();
  for (let i = 2; i < process.argv.length; i += 2) args.set(process.argv[i], process.argv[i + 1]);
  const expected = {
    sup: args.get("--sup") || "",
    res: args.get("--res") || "",
    nonce: args.get("--nonce") || "",
  };
  let result;
  if (args.has("--fixture")) {
    result = parseFixture(args.get("--fixture"), expected);
  } else {
    result = await pollBrowser({
      conversationId: args.get("--conversation-id"),
      expected,
      timeoutMs: Number(args.get("--timeout-ms") || 180000),
      intervalMs: Number(args.get("--interval-ms") || 5000),
    });
  }
  console.log(JSON.stringify(result, null, 2));
  process.exitCode = result.status === "FRESH_CONTROL_RECEIVED" ? 0 : 2;
}

if (require.main === module) {
  main().catch((err) => {
    console.error(JSON.stringify({ status: "POLL_FAILED", reason: err.message }, null, 2));
    process.exit(1);
  });
}

module.exports = { parseControls, extractFixtureTexts, chooseControlFromTexts, parseFixture };

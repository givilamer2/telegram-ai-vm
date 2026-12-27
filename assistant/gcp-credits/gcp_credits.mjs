#!/usr/bin/env node
// Read remaining Google Cloud credits from the signed-in Cloud Console session
// in Chromium (via the Chrome DevTools protocol) and return one JSON object.
//
// Runs in the Oracle k3s `gcp-credits` sidecar container. The Cloud Console
// credits page loads its data from an internal GraphQL endpoint that requires
// the signed-in Google browser session; the public Cloud Billing API does not
// expose credit balances. We open the credits page in a temporary tab, capture
// the `creditsQuery` response, close the tab, and return the normalized result.

import { spawn } from "node:child_process";
import fs from "node:fs";
import { pathToFileURL } from "node:url";

const BILLING_ACCOUNT =
  process.env.GCP_CREDITS_BILLING_ACCOUNT || "01B052-8966BC-5C53DA";
const PROJECT =
  process.env.GCP_CREDITS_PROJECT !== undefined
    ? process.env.GCP_CREDITS_PROJECT
    : "robust-helix-466315-c6";
const CDP_URL = (
  process.env.GCP_CREDITS_CDP_URL || "http://127.0.0.1:9319"
).replace(/\/+$/, "");
const TIMEOUT_MS = Number(process.env.GCP_CREDITS_TIMEOUT_MS || "60000");
const CHROME_BIN =
  process.env.GCP_CREDITS_CHROME_BIN ||
  process.env.CHROME_BIN ||
  "/usr/bin/chromium-headless-shell";
const CHROME_PROFILE =
  process.env.GCP_CREDITS_CHROME_PROFILE ||
  "/var/lib/gcp-credits/profile";
const HEADLESS = process.env.GCP_CREDITS_HEADLESS !== "0";
const DISPLAY = process.env.GCP_CREDITS_DISPLAY || process.env.DISPLAY || "";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function cdpVersion() {
  try {
    const response = await fetch(`${CDP_URL}/json/version`, {
      signal: AbortSignal.timeout(2500),
    });
    if (!response.ok) return null;
    const data = await response.json();
    return data && data.webSocketDebuggerUrl ? data : null;
  } catch {
    return null;
  }
}

function launchChrome() {
  if (!fs.existsSync(CHROME_BIN)) {
    throw new Error(`Chrome not found at ${CHROME_BIN}`);
  }
  if (!fs.existsSync(CHROME_PROFILE)) {
    throw new Error(`Chrome profile not found at ${CHROME_PROFILE}`);
  }
  let port;
  try {
    port = new URL(CDP_URL).port || "80";
  } catch {
    throw new Error(`invalid GCP_CREDITS_CDP_URL: ${CDP_URL}`);
  }
  for (const name of ["SingletonLock", "SingletonCookie", "SingletonSocket"]) {
    try {
      fs.rmSync(`${CHROME_PROFILE}/${name}`, { force: true });
    } catch {
      // Best effort cleanup of stale profile lock files after a container restart.
    }
  }
  const env = { ...process.env };
  if (DISPLAY) env.DISPLAY = DISPLAY;
  const args = [
    ...(HEADLESS ? ["--headless"] : []),
    `--remote-debugging-port=${port}`,
    "--remote-debugging-address=127.0.0.1",
    `--user-data-dir=${CHROME_PROFILE}`,
    "--no-sandbox",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-blink-features=AutomationControlled",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disk-cache-size=67108864",
    "about:blank",
  ];
  const child = spawn(CHROME_BIN, args, {
    env,
    detached: true,
    stdio: "ignore",
  });
  child.unref();
}

async function ensureChrome() {
  const existing = await cdpVersion();
  if (existing) return existing;
  launchChrome();
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    await sleep(300);
    const version = await cdpVersion();
    if (version) return version;
  }
  throw new Error(`Chrome is not listening at ${CDP_URL}`);
}

async function openTab() {
  const url = `${CDP_URL}/json/new?${encodeURIComponent("about:blank")}`;
  let response = await fetch(url, { method: "PUT" });
  if (response.status === 405) {
    response = await fetch(url);
  }
  if (!response.ok) {
    throw new Error(`cannot open Chrome tab: HTTP ${response.status}`);
  }
  const tab = await response.json();
  if (!tab || !tab.id || !tab.webSocketDebuggerUrl) {
    throw new Error("Chrome did not return a debuggable tab");
  }
  return tab;
}

async function closeTab(tabId) {
  try {
    await fetch(`${CDP_URL}/json/close/${tabId}`, {
      signal: AbortSignal.timeout(3000),
    });
  } catch {
    // Best effort; the tab disappears with Chrome if this fails.
  }
}

function findKey(value, key, depth = 0) {
  if (value === null || typeof value !== "object" || depth > 10) return null;
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = findKey(item, key, depth + 1);
      if (found !== null) return found;
    }
    return null;
  }
  if (Object.prototype.hasOwnProperty.call(value, key)) {
    return value[key];
  }
  for (const child of Object.values(value)) {
    const found = findKey(child, key, depth + 1);
    if (found !== null) return found;
  }
  return null;
}

function moneyNumber(money) {
  if (!money || typeof money !== "object") return 0;
  const units = Number(money.units || 0);
  const nanos = Number(money.nanos || 0) / 1e9;
  return units + nanos;
}

function round(value, digits = 6) {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

function parseCreditsPayload(text) {
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    return null;
  }
  const creditsQuery = findKey(payload, "creditsQuery");
  if (creditsQuery === null) return null;
  const listCredits =
    creditsQuery && typeof creditsQuery === "object"
      ? creditsQuery.listCredits
      : null;
  const entries =
    listCredits && Array.isArray(listCredits.data) ? listCredits.data : null;
  if (!entries) {
    const errors = findKey(payload, "errors");
    let detail = "credits query returned no data";
    if (Array.isArray(errors) && errors.length && errors[0] && errors[0].message) {
      detail = String(errors[0].message);
    } else if (errors && typeof errors === "object" && errors.message) {
      detail = String(errors.message);
    }
    throw new Error(detail);
  }
  return entries;
}

function normalizeCredits(entries) {
  const now = Date.now();
  const credits = entries.map((entry) => {
    const remaining = Math.max(0, moneyNumber(entry.remainingAmount));
    const value = Math.max(0, moneyNumber(entry.value));
    const currency =
      (entry.remainingAmount && entry.remainingAmount.currencyCode) ||
      (entry.value && entry.value.currencyCode) ||
      "";
    const endTime = entry.endTime || null;
    const endMs = endTime ? Date.parse(endTime) : NaN;
    const active = !Number.isFinite(endMs) || endMs > now;
    return {
      name: entry.name || "",
      display_name: entry.displayName || "Credit",
      remaining: round(remaining),
      value: round(value),
      currency,
      percent_remaining:
        value > 0 ? round((remaining / value) * 100, 1) : null,
      start_time: entry.startTime || null,
      end_time: endTime,
      active,
    };
  });
  const activeCredits = credits.filter((credit) => credit.active);
  const currencies = new Set(
    activeCredits
      .filter((credit) => credit.remaining > 0 && credit.currency)
      .map((credit) => credit.currency),
  );
  if (currencies.size > 1) {
    throw new Error(
      `mixed credit currencies: ${Array.from(currencies).sort().join(", ")}`,
    );
  }
  const currency =
    Array.from(currencies)[0] ||
    (credits.find((credit) => credit.currency) || {}).currency ||
    "USD";
  const total = activeCredits.reduce(
    (sum, credit) => sum + (credit.remaining > 0 ? credit.remaining : 0),
    0,
  );
  return { total: round(total), currency, credits };
}

export async function fetchCredits() {
  await ensureChrome();
  const creditsQuery = PROJECT
    ? `?project=${encodeURIComponent(PROJECT)}`
    : "";
  const creditsUrl = `https://console.cloud.google.com/billing/${BILLING_ACCOUNT}/credits${creditsQuery}`;
  const tab = await openTab();
  let ws;
  let timer;
  try {
    ws = new WebSocket(tab.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      ws.addEventListener("open", resolve, { once: true });
      ws.addEventListener(
        "error",
        () => reject(new Error("CDP websocket failed to open")),
        { once: true },
      );
    });
    let nextId = 0;
    const pending = new Map();
    const send = (method, params = {}) =>
      new Promise((resolve, reject) => {
        const id = ++nextId;
        pending.set(id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
      });
    const requests = new Map();
    let settled = false;
    let resolveCredits;
    let rejectCredits;
    const creditsPromise = new Promise((resolve, reject) => {
      resolveCredits = (value) => {
        if (settled) return;
        settled = true;
        resolve(value);
      };
      rejectCredits = (error) => {
        if (settled) return;
        settled = true;
        reject(error);
      };
    });

    ws.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.id && pending.has(message.id)) {
        const item = pending.get(message.id);
        pending.delete(message.id);
        if (message.error) {
          item.reject(new Error(JSON.stringify(message.error)));
        } else {
          item.resolve(message.result);
        }
        return;
      }
      if (message.method === "Network.requestWillBeSent") {
        requests.set(message.params.requestId, message.params.request.url);
      } else if (message.method === "Network.loadingFinished") {
        const requestUrl = requests.get(message.params.requestId) || "";
        if (!requestUrl.includes("BILLINGPRICEFACTORS_GRAPHQL")) return;
        (async () => {
          try {
            const body = await send("Network.getResponseBody", {
              requestId: message.params.requestId,
            });
            const text = body.base64Encoded
              ? Buffer.from(body.body, "base64").toString("utf8")
              : body.body;
            const entries = parseCreditsPayload(text);
            if (entries) resolveCredits(entries);
          } catch (error) {
            if (String(error.message || "").includes("permission")) {
              rejectCredits(error);
            }
          }
        })();
      } else if (message.method === "Page.frameNavigated") {
        const frame = message.params.frame;
        if (
          frame &&
          !frame.parentId &&
          typeof frame.url === "string" &&
          frame.url.includes("accounts.google.com")
        ) {
          rejectCredits(
            new Error(
              "Google session is not signed in; sign in on the gcp-credits Chrome profile",
            ),
          );
        }
      }
    });

    await send("Network.enable");
    await send("Page.enable");
    try {
      await send("Page.bringToFront");
    } catch {
      // Older Chrome builds may not support it; navigation still works.
    }
    await send("Page.navigate", { url: creditsUrl });
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(
        () => reject(new Error("timed out waiting for Cloud Billing credits")),
        TIMEOUT_MS,
      );
    });
    const entries = await Promise.race([creditsPromise, timeout]);
    const { total, currency, credits } = normalizeCredits(entries);
    return {
      ok: true,
      checked_at: new Date().toISOString(),
      billing_account: BILLING_ACCOUNT,
      project: PROJECT,
      currency,
      total_remaining: total,
      credits,
      console_url: creditsUrl,
    };
  } finally {
    if (timer) clearTimeout(timer);
    if (ws) {
      try {
        ws.close();
      } catch {
        // ignore
      }
    }
    await closeTab(tab.id);
  }
}

const isMain =
  process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  try {
    const result = await fetchCredits();
    console.log(JSON.stringify(result));
  } catch (error) {
    console.error(
      `gcp-credits: ${error && error.message ? error.message : error}`,
    );
    process.exit(1);
  }
}

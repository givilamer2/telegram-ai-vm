#!/usr/bin/env node
// Local HTTP bridge for the GCP credits browser scraper.
//
// Runs as a sidecar next to the Telegram assistant's proactive worker in the
// same pod (shared network namespace). The worker calls GET /credits on
// 127.0.0.1:9320; we keep one serialized Chromium CDP scrape at a time and
// return the same JSON payload the old T3 helper printed.

import http from "node:http";
import { fetchCredits } from "./gcp_credits.mjs";

const HOST = process.env.GCP_CREDITS_HOST || "127.0.0.1";
const PORT = Number(process.env.GCP_CREDITS_PORT || "9320");

const log = (message) => {
  const stamp = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  console.error(`${stamp} gcp-credits: ${message}`);
};

let chain = Promise.resolve();
function serialized(task) {
  const run = chain.then(task, task);
  chain = run.catch(() => {});
  return run;
}

function sendJson(response, status, payload) {
  const body = JSON.stringify(payload);
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
  });
  response.end(body);
}

const server = http.createServer((request, response) => {
  const url = new URL(request.url || "/", `http://${HOST}:${PORT}`);
  if (request.method !== "GET") {
    sendJson(response, 405, { ok: false, error: "method not allowed" });
    return;
  }
  if (url.pathname === "/health") {
    sendJson(response, 200, { ok: true, service: "gcp-credits" });
    return;
  }
  if (url.pathname !== "/credits") {
    sendJson(response, 404, { ok: false, error: "not found" });
    return;
  }
  serialized(async () => {
    try {
      const payload = await fetchCredits();
      sendJson(response, 200, payload);
      log(`credits ok: ${payload.total_remaining} ${payload.currency}`);
    } catch (error) {
      const message =
        error && error.message ? error.message : String(error || "unknown error");
      sendJson(response, 503, { ok: false, error: message });
      log(`credits failed: ${message}`);
    }
  });
});

server.listen(PORT, HOST, () => {
  log(`listening on http://${HOST}:${PORT}`);
});

function shutdown(signal) {
  log(`shutting down (${signal})`);
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 5000).unref();
}

process.on("SIGTERM", () => shutdown("SIGTERM"));
process.on("SIGINT", () => shutdown("SIGINT"));

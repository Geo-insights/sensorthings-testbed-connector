// k6 load test for the MCP server (stateless streamable HTTP).
//
// Each iteration is one tools/call, with no session: the server is stateless, so any
// request stands alone. The tool mix is roughly what an agent session does.
//
//   k6 run -e MCP_URL=http://127.0.0.1:8031/mcp -e MCP_TOKENS=<t1,t2,...> \
//          -e PROFILE=load tests/load/mcp_load.js
//
// MCP_TOKENS: one or more bearer tokens, comma separated. Each virtual user takes one in
// turn. The rate limit is per user, so one token caps the whole test at that user's limit:
// pass as many tokens as VUs to measure the server rather than the limiter. 429s are
// counted in rate_limited and do not count as failures.
//
// PROFILE: smoke (1 VU, 30 s), load (ramp to 20 VUs, ~4 min) or spike (0 to 50 VUs in
// 10 s). Against staging use smoke or load only: staging shares FROST with production.
// See tests/load/README.md.

import http from "k6/http";
import { check } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const URL = __ENV.MCP_URL || "http://127.0.0.1:8031/mcp";
const TOKENS = (__ENV.MCP_TOKENS || "").split(",").map((t) => t.trim()).filter(Boolean);
const PROFILE = __ENV.PROFILE || "smoke";
const PROTOCOL = __ENV.MCP_PROTOCOL || "2025-06-18";

const PROFILES = {
  smoke: { executor: "constant-vus", vus: 1, duration: "30s" },
  load: {
    executor: "ramping-vus",
    startVUs: 0,
    stages: [
      { duration: "30s", target: 5 },
      { duration: "1m", target: 20 },
      { duration: "2m", target: 20 },
      { duration: "30s", target: 0 },
    ],
  },
  spike: {
    executor: "ramping-vus",
    startVUs: 0,
    stages: [
      { duration: "10s", target: 50 },
      { duration: "30s", target: 50 },
      { duration: "10s", target: 0 },
    ],
  },
};

export const options = {
  scenarios: { mcp: PROFILES[PROFILE] },
  thresholds: {
    // Release gate (checklist): under 1% failed calls, p95 under 1.5 s per tool call.
    tool_failed: ["rate<0.01"],
    tool_duration: ["p(95)<1500"],
    checks: ["rate>0.99"],
  },
};

const toolFailed = new Rate("tool_failed");
const toolDuration = new Trend("tool_duration", true);
const rateLimited = new Counter("rate_limited");

// Weighted mix: [weight, name, arguments]
const CALLS = [
  [30, "get_latest_readings", { lat: 51.92, lon: 4.47, radius_km: 10, parameter: "pm25" }],
  [10, "get_latest_readings", { lat: 52.37, lon: 4.9, radius_km: 5 }],
  [15, "search_bgi_measures", { goal: "heat", limit: 10 }],
  [10, "get_measure_detail", { measure_id_or_slug: "extensive-green-roof" }],
  [10, "get_data_freshness", {}],
  [10, "lookup_municipality", { name: "Rotter" }],
  [10, "get_context_summary", { lat: 51.92, lon: 4.47 }],
  [5, "compare_measures", { measure_slugs: ["extensive-green-roof", "bioswale-street"] }],
];
const TOTAL = CALLS.reduce((sum, c) => sum + c[0], 0);

function pick() {
  let r = Math.random() * TOTAL;
  for (const call of CALLS) {
    r -= call[0];
    if (r <= 0) return call;
  }
  return CALLS[0];
}

function headers() {
  const h = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
    "MCP-Protocol-Version": PROTOCOL,
  };
  if (TOKENS.length) h.Authorization = `Bearer ${TOKENS[(__VU - 1) % TOKENS.length]}`;
  return h;
}

// The reply is JSON or a one-message SSE stream.
function rpcResult(res) {
  const body = res.body || "";
  const ctype = res.headers["Content-Type"] || "";
  let text = body;
  if (ctype.startsWith("text/event-stream")) {
    const data = body.split("\n").filter((l) => l.startsWith("data:"));
    text = data.length ? data[data.length - 1].slice(5).trim() : "";
  }
  try {
    return JSON.parse(text);
  } catch (_) {
    return null;
  }
}

export function setup() {
  if (!TOKENS.length) console.warn("MCP_TOKENS is empty: every call will get 401");
  const res = http.post(URL, JSON.stringify({
    jsonrpc: "2.0", id: 0, method: "initialize",
    params: { protocolVersion: PROTOCOL, capabilities: {}, clientInfo: { name: "k6", version: "1" } },
  }), { headers: headers() });
  if (res.status !== 200) throw new Error(`initialize failed: HTTP ${res.status} ${res.body}`);
}

export default function () {
  const [, name, args] = pick();
  const res = http.post(URL, JSON.stringify({
    jsonrpc: "2.0", id: __ITER, method: "tools/call", params: { name, arguments: args },
  }), { headers: headers(), tags: { tool: name } });

  if (res.status === 429) {
    rateLimited.add(1, { tool: name });
    return;
  }
  const reply = rpcResult(res);
  const ok = res.status === 200 && reply !== null && reply.result && reply.result.isError === false;
  toolFailed.add(!ok, { tool: name });
  toolDuration.add(res.timings.duration, { tool: name });
  check(res, { [`${name} ok`]: () => ok });
}

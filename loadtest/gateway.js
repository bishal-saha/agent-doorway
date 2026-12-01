// k6 load test for Agent Doorway against the mock provider (`make loadtest`).
//
// Three scenarios, one after the other, each at a constant number of virtual users (VUS) for
// DURATION_S seconds: a JSON chat completion, a streamed chat completion, and an MCP tools/list.
// The mock provider does no network I/O, so the latency here is the gateway's own work (auth,
// rate limiting, policy, budget, audit start and end rows, metering) plus the mock's answer.
import http from "k6/http";
import { Counter, Trend } from "k6/metrics";

const GATEWAY = __ENV.GATEWAY || "http://localhost:8080";
const KEY = __ENV.KEY;
const VUS = parseInt(__ENV.VUS || "10", 10);
const DURATION_S = parseInt(__ENV.DURATION_S || "30", 10);

if (!KEY) {
  throw new Error("KEY is required (loadtest/run.sh creates one)");
}

const latency = {
  json: new Trend("json_latency", true),
  stream: new Trend("stream_latency", true),
  mcp: new Trend("mcp_latency", true),
};
const errors = {
  json: new Counter("json_errors"),
  stream: new Counter("stream_errors"),
  mcp: new Counter("mcp_errors"),
};

function scenario(name, order) {
  return {
    executor: "constant-vus",
    exec: name,
    vus: VUS,
    duration: `${DURATION_S}s`,
    startTime: `${order * (DURATION_S + 2)}s`,
    gracefulStop: "0s", // no slow tail running into the next scenario
  };
}

export const options = {
  summaryTrendStats: ["med", "p(95)", "p(99)", "avg", "max", "count"],
  scenarios: { json: scenario("json", 0), stream: scenario("stream", 1), mcp: scenario("mcp", 2) },
};

const chatHeaders = { Authorization: `Bearer ${KEY}`, "Content-Type": "application/json" };
const chatBody = JSON.stringify({
  model: "mock",
  messages: [{ role: "user", content: "where is my order" }],
});

// A 200 is not enough: a failing upstream can still answer 200 (an in-band stream error, an MCP
// tools/list with no tools), and a benchmark of failures is not the gateway's overhead.
const valid = {
  json: (r) => r.status === 200 && Array.isArray(r.json("choices")) && r.json("choices").length > 0,
  stream: (r) =>
    r.status === 200 && r.body.trimEnd().endsWith("data: [DONE]") && !r.body.includes('"error"'),
  mcp: (r) => r.status === 200 && r.body.includes('"tools"') && r.body.includes("lookup"),
};

function record(name, response) {
  latency[name].add(response.timings.duration);
  if (!valid[name](response)) {
    errors[name].add(1);
  }
}

export function json() {
  record("json", http.post(`${GATEWAY}/v1/chat/completions`, chatBody, { headers: chatHeaders }));
}

export function stream() {
  const body = JSON.stringify({ ...JSON.parse(chatBody), stream: true });
  record("stream", http.post(`${GATEWAY}/v1/chat/completions`, body, { headers: chatHeaders }));
}

export function mcp() {
  const headers = {
    ...chatHeaders,
    Accept: "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
  };
  const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list", params: {} });
  record("mcp", http.post(`${GATEWAY}/v1/mcp/orders`, body, { headers }));
}

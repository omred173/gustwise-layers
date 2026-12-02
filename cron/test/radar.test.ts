import assert from "node:assert/strict";
import { test } from "node:test";
import { radarProbeAndDispatch } from "../src/radar.ts";
import type { Env } from "../src/probe.ts";

const env: Env = {
  LAYERS_BASE_URL: "https://layers.example.invalid",
  GITHUB_REPO: "example/weather-layers",
  GITHUB_WORKFLOW: "layers.yml",
  GITHUB_REF: "main",
  GITHUB_DISPATCH_TOKEN: "synthetic-dispatch-token",
};
const now = Date.parse("2026-12-02T20:00:00Z");
const dispatchUrl = "https://api.github.com/repos/example/weather-layers/actions/workflows/layers.yml/dispatches";

function mock(opts: { updated?: string | null; running?: number; queued?: number; runsStatus?: number; dispatch?: number } = {}) {
  const requests: Request[] = [];
  const fetcher: typeof fetch = async (input, init) => {
    const request = new Request(input, init);
    requests.push(request);
    const url = new URL(request.url);
    if (url.hostname === "layers.example.invalid") {
      return opts.updated === null ? new Response(null, { status: 404 }) : Response.json({ updated: opts.updated ?? "2026-12-02T19:00:00Z" });
    }
    if (url.pathname.endsWith("/runs")) {
      if (opts.runsStatus) return new Response(null, { status: opts.runsStatus });
      const status = url.searchParams.get("status");
      return Response.json({ total_count: status === "in_progress" ? opts.running ?? 0 : opts.queued ?? 0 });
    }
    if (request.url === dispatchUrl) return new Response(null, { status: opts.dispatch ?? 204 });
    throw new Error(`Unexpected request ${request.url}`);
  };
  return { requests, fetcher };
}

test("dispatches radar only when the manifests are old", async () => {
  const { requests, fetcher } = mock();
  assert.deepEqual(await radarProbeAndDispatch(env, fetcher, now), { action: "dispatched" });
  const post = requests.find((request) => request.url === dispatchUrl)!;
  assert.deepEqual(JSON.parse(await post.text()).inputs, { force: "false", rebuild: "false", deploy: "true", gfs: "false", radar: "true" });
  assert.equal(post.headers.get("Authorization"), "Bearer synthetic-dispatch-token");
});

test("skips when both radar manifests were published recently", async () => {
  const { requests, fetcher } = mock({ updated: "2026-12-02T19:55:00Z" });
  assert.deepEqual(await radarProbeAndDispatch(env, fetcher, now), { action: "skip", reason: "fresh" });
  assert.equal(requests.some((request) => request.url === dispatchUrl), false);
});

test("dispatches when a radar manifest does not exist yet", async () => {
  const { fetcher } = mock({ updated: null });
  assert.deepEqual(await radarProbeAndDispatch(env, fetcher, now), { action: "dispatched" });
});

test("skips while a publisher run is in progress or queued", async () => {
  assert.deepEqual(await radarProbeAndDispatch(env, mock({ running: 1 }).fetcher, now), { action: "skip", reason: "run-pending" });
  assert.deepEqual(await radarProbeAndDispatch(env, mock({ queued: 1 }).fetcher, now), { action: "skip", reason: "run-pending" });
});

test("reports GitHub failures without dispatching", async () => {
  assert.deepEqual(await radarProbeAndDispatch(env, mock({ runsStatus: 403 }).fetcher, now), { action: "error", reason: "runs-http-error", status: 403 });
  assert.deepEqual(await radarProbeAndDispatch(env, mock({ dispatch: 403 }).fetcher, now), { action: "error", reason: "dispatch-http-error", status: 403 });
  assert.deepEqual(await radarProbeAndDispatch(env, mock({ dispatch: 422 }).fetcher, now), { action: "skip", reason: "dispatch-unprocessable", status: 422 });
  assert.deepEqual(await radarProbeAndDispatch({ ...env, GITHUB_DISPATCH_TOKEN: undefined }, mock().fetcher, now), { action: "error", reason: "missing-token" });
});

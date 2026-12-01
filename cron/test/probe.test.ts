import assert from "node:assert/strict";
import { timingSafeEqual } from "node:crypto";
import { test, type TestContext } from "node:test";
import worker from "../src/index.ts";
import { probeAndDispatch, type Env } from "../src/probe.ts";

const bindings = {
  LAYERS_BASE_URL: "https://layers.example.invalid",
  GITHUB_REPO: "example/weather-layers",
  GITHUB_WORKFLOW: "layers.yml",
  GITHUB_REF: "main",
} satisfies Omit<Env, "GITHUB_DISPATCH_TOKEN">;
const fixtureToken = "synthetic-dispatch-token";
const env: Env = { ...bindings, GITHUB_DISPATCH_TOKEN: fixtureToken };
const sourceBase = "https://openmeteo.s3.amazonaws.com/data_spatial";
const source013Url = `${sourceBase}/ncep_gfs013/latest.json`;
const source025Url = `${sourceBase}/ncep_gfs025/latest.json`;
const manifestUrl = `${bindings.LAYERS_BASE_URL}/v1/manifest.json`;
const dispatchUrl = `https://api.github.com/repos/${bindings.GITHUB_REPO}/actions/workflows/${bindings.GITHUB_WORKFLOW}/dispatches`;
const latest = { completed: true, reference_time: "2026-11-30T18:00:00Z" };
const runId = "2026113018";
const previousRunId = "2026113012";

function manifestWith(...ids: string[]): Response {
  return Response.json({ models: { gfs: { runs: ids.map((id) => ({ id })) } } });
}

type Reply = () => Response;

function mockUpstreams({
  source013 = () => Response.json(latest),
  source025 = () => Response.json(latest),
  manifest = () => manifestWith(previousRunId),
  dispatch = () => new Response(null, { status: 204 }),
}: Partial<Record<"source013" | "source025" | "manifest" | "dispatch", Reply>> = {}) {
  const requests: Request[] = [];
  const mockFetch: typeof fetch = async (input, init) => {
    const request = new Request(input, init);
    requests.push(request);
    if (request.url === source013Url) return source013();
    if (request.url === source025Url) return source025();
    if (request.url.startsWith(`${manifestUrl}?`)) return manifest();
    if (request.url === dispatchUrl) return dispatch();
    throw new Error(`Unexpected request URL ${request.url}`);
  };
  return { requests, mockFetch };
}

function mockWorkerTimingSafeEqual(t: TestContext): void {
  if ("timingSafeEqual" in crypto.subtle) return;
  Object.defineProperty(crypto.subtle, "timingSafeEqual", {
    configurable: true,
    value: (left: ArrayBuffer, right: ArrayBuffer) =>
      timingSafeEqual(new Uint8Array(left), new Uint8Array(right)),
  });
  t.after(() => {
    Reflect.deleteProperty(crypto.subtle, "timingSafeEqual");
  });
}

for (const [description, metadata] of Object.entries({
  "an incomplete source": { ...latest, completed: false },
  "mismatched reference times": { ...latest, reference_time: "2026-11-30T12:00:00Z" },
})) {
  test(`skips ${description} after the source requests`, async () => {
    const { requests, mockFetch } = mockUpstreams({ source025: () => Response.json(metadata) });
    assert.deepEqual(await probeAndDispatch(env, mockFetch), {
      action: "skip",
      reason: "source-incomplete",
    });
    assert.deepEqual(requests.map(({ url }) => url).sort(), [source013Url, source025Url]);
    assert.ok(requests.every(({ method }) => method === "GET"));
  });
}

test("dispatches an unpublished completed run with the workflow inputs", async () => {
  const { requests, mockFetch } = mockUpstreams();
  assert.deepEqual(await probeAndDispatch(env, mockFetch), { action: "dispatched", runId });
  const [firstSource, secondSource, manifest, dispatch] = requests;
  assert.equal(requests.length, 4);
  assert.ok(firstSource && secondSource && manifest && dispatch);
  assert.deepEqual([firstSource.url, secondSource.url].sort(), [source013Url, source025Url]);
  assert.ok(manifest.url.startsWith(`${manifestUrl}?probe=`));
  assert.ok(new URL(manifest.url).searchParams.get("probe"));
  for (const request of [firstSource, secondSource, manifest]) {
    assert.equal(request.method, "GET");
    assert.equal(request.headers.get("Cache-Control"), "no-cache");
    assert.equal(request.headers.get("User-Agent"), "gustwise-layers-cron");
  }
  assert.equal(dispatch.url, dispatchUrl);
  assert.equal(dispatch.method, "POST");
  assert.equal(dispatch.headers.get("Authorization"), `Bearer ${fixtureToken}`);
  assert.equal(dispatch.headers.get("Accept"), "application/vnd.github+json");
  assert.equal(dispatch.headers.get("X-GitHub-Api-Version"), "2022-11-28");
  assert.equal(dispatch.headers.get("User-Agent"), "gustwise-layers-cron");
  assert.deepEqual(await dispatch.json(), {
    ref: bindings.GITHUB_REF,
    inputs: { force: "false", rebuild: "false", deploy: "true" },
  });
});

test("skips a run already in the manifest and uses a fresh probe URL each time", async () => {
  const { requests, mockFetch } = mockUpstreams({ manifest: () => manifestWith(previousRunId, runId) });
  const expected = { action: "skip", reason: "already-ingested", runId };
  assert.deepEqual(await probeAndDispatch(env, mockFetch), expected);
  assert.deepEqual(await probeAndDispatch(env, mockFetch), expected);
  assert.ok(requests.every(({ method }) => method === "GET"));
  const manifestRequests = requests.filter(({ url }) => url.startsWith(`${manifestUrl}?probe=`));
  assert.equal(manifestRequests.length, 2);
  assert.notEqual(manifestRequests[0]?.url, manifestRequests[1]?.url);
});

for (const [description, overrides] of Object.entries({
  "a source network failure": {
    source013: () => { throw new TypeError("mocked network failure"); },
  },
  "a manifest HTTP failure": { manifest: () => new Response(null, { status: 503 }) },
  "invalid manifest JSON": { manifest: () => new Response("{") },
  "a malformed manifest": { manifest: () => Response.json({ models: {} }) },
})) {
  test(`fails closed for ${description}`, async () => {
    const { requests, mockFetch } = mockUpstreams(overrides);
    assert.equal((await probeAndDispatch(env, mockFetch)).action, "error");
    assert.ok(requests.every(({ method }) => method === "GET"));
  });
}

test("returns a configuration error before fetching when the token is unset", async () => {
  const { requests, mockFetch } = mockUpstreams();
  assert.deepEqual(await probeAndDispatch(bindings, mockFetch), { action: "error", reason: "missing-token" });
  assert.equal(requests.length, 0);
});

test("treats a GitHub 422 as a nonfatal skip", async () => {
  const { mockFetch } = mockUpstreams({ dispatch: () => new Response(null, { status: 422 }) });
  assert.deepEqual(await probeAndDispatch(env, mockFetch), {
    action: "skip",
    reason: "dispatch-unprocessable",
    runId,
    status: 422,
  });
});

test("returns an error for a GitHub redirect without following it", async () => {
  const { requests, mockFetch } = mockUpstreams({
    dispatch: () => Response.redirect("https://redirect.example.invalid/", 307),
  });
  assert.deepEqual(await probeAndDispatch(env, mockFetch), {
    action: "error",
    reason: "dispatch-http-error",
    runId,
    status: 307,
  });
  assert.equal(requests.length, 4);
  assert.equal(requests[3]?.redirect, "manual");
});

test("returns an error for a GitHub 403", async () => {
  const { mockFetch } = mockUpstreams({ dispatch: () => new Response(null, { status: 403 }) });
  assert.deepEqual(await probeAndDispatch(env, mockFetch), {
    action: "error",
    reason: "dispatch-http-error",
    runId,
    status: 403,
  });
});

test("rejects unauthorized manual runs before contacting upstreams", async (t) => {
  mockWorkerTimingSafeEqual(t);
  const { requests, mockFetch } = mockUpstreams();
  t.mock.method(globalThis, "fetch", mockFetch);
  const url = "https://cron.example.invalid/run";
  const post = { method: "POST" };
  const authorized = { ...post, headers: { Authorization: `Bearer ${fixtureToken}` } };
  const wrongToken = { ...post, headers: { Authorization: "Bearer wrong-fixture-token" } };
  assert.equal((await worker.fetch(new Request(url, post), env)).status, 401);
  assert.equal((await worker.fetch(new Request(url, wrongToken), env)).status, 401);
  assert.equal((await worker.fetch(new Request(url, authorized), bindings)).status, 401);
  assert.equal(requests.length, 0);
});

test("runs the probe for an authorized manual request", async (t) => {
  mockWorkerTimingSafeEqual(t);
  const { requests, mockFetch } = mockUpstreams();
  t.mock.method(globalThis, "fetch", mockFetch);
  const request = new Request("https://cron.example.invalid/run", {
    method: "POST",
    headers: { Authorization: `Bearer ${fixtureToken}` },
  });
  const response = await worker.fetch(request, env);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { action: "dispatched", runId });
  assert.ok(requests.some(({ method, url }) => method === "POST" && url === dispatchUrl));
});

test("keeps the scheduled invocation alive while the probe dispatches", async (t) => {
  const { requests, mockFetch } = mockUpstreams();
  t.mock.method(globalThis, "fetch", mockFetch);
  const pending: Promise<unknown>[] = [];
  worker.scheduled({ cron: "20,50 * * * *" }, env, {
    waitUntil(promise) {
      pending.push(promise);
    },
  });
  assert.equal(pending.length, 1);
  await Promise.all(pending);
  assert.ok(requests.some(({ method, url }) => method === "POST" && url === dispatchUrl));
});

test("serves public health checks and returns 404 for other paths", async () => {
  for (const path of ["/health", "/"]) {
    const response = await worker.fetch(new Request(`https://cron.example.invalid${path}`), bindings);
    assert.equal(response.status, 200);
    assert.match(response.headers.get("Content-Type") ?? "", /^application\/json\b/);
    assert.deepEqual(await response.json(), { ok: true });
  }
  const response = await worker.fetch(new Request("https://cron.example.invalid/v1/manifest.json"), bindings);
  assert.equal(response.status, 404);
});

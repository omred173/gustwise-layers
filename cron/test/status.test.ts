import assert from "node:assert/strict";
import { test } from "node:test";
import worker from "../src/index.ts";
import { gfsStatus } from "../src/status.ts";

const fixtureToken = "synthetic-status-token";
const env = {
  LAYERS_BASE_URL: "https://layers.example.invalid/",
  GITHUB_REPO: "example/weather-layers",
  GITHUB_WORKFLOW: "layers.yml",
  GITHUB_REF: "main",
  GITHUB_DISPATCH_TOKEN: fixtureToken,
};
const sourceBase = "https://openmeteo.s3.amazonaws.com/data_spatial";
const manifestUrl = `${env.LAYERS_BASE_URL}v1/manifest.json`;
const latest = { completed: true, reference_time: "2026-12-12T00:00:00Z" };
const latestRun = "2026121200";
const previousRun = "2026121118";
const updated = "2026-12-12T02:00:00.000Z";

function mockUpstreams({
  fine = () => Response.json(latest),
  coarse = () => Response.json(latest),
  manifest = () => Response.json({ updated, models: { gfs: { runs: [{ id: latestRun }] } } }),
}: Partial<Record<"fine" | "coarse" | "manifest", () => Response>> = {}) {
  const requests: Request[] = [];
  const mockFetch: typeof fetch = async (input, init) => {
    const request = new Request(input, init);
    requests.push(request);
    if (request.url === `${sourceBase}/ncep_gfs013/latest.json`) return fine();
    if (request.url === `${sourceBase}/ncep_gfs025/latest.json`) return coarse();
    if (request.url.startsWith(`${manifestUrl}?`)) return manifest();
    throw new Error(`Unexpected request URL ${request.url}`);
  };
  return { requests, mockFetch };
}

for (const { time, ageHours, status, ok } of [
  { time: "08:49:00", ageHours: 6.8, status: "fresh", ok: true },
  { time: "09:29:59", ageHours: 7.5, status: "fresh", ok: true },
  { time: "09:30:00", ageHours: 7.5, status: "aging", ok: true },
  { time: "12:00:00", ageHours: 10, status: "aging", ok: true },
  { time: "12:00:01", ageHours: 10, status: "stale", ok: false },
]) {
  test(`reports ${status} at ${time} UTC`, async () => {
    const { mockFetch } = mockUpstreams();
    const now = Date.parse(`2026-12-12T${time}Z`);
    assert.deepEqual(await gfsStatus(env, mockFetch, now), {
      ok, status, ageHours,
      manifestUpdated: updated,
      newestRun: latestRun,
      source: {
        reference: latest.reference_time,
        runId: latestRun,
        grids: {
          ncep_gfs013: { completed: true, reference: latest.reference_time },
          ncep_gfs025: { completed: true, reference: latest.reference_time },
        },
        state: "complete",
      },
      reason: "live-current",
      thresholds: { agingHours: 7.5, staleHours: 10 },
    });
  });
}

test("reports an unreadable manifest as unknown while still checking the grids", async () => {
  const { mockFetch } = mockUpstreams({ manifest: () => new Response(null, { status: 503 }) });
  const { ok, status, manifestUpdated, ageHours, newestRun, reason, source } = await gfsStatus(env, mockFetch);
  assert.deepEqual({ ok, status, manifestUpdated, ageHours, newestRun, reason }, {
    ok: false, status: "unknown", manifestUpdated: null, ageHours: null, newestRun: null,
    reason: "manifest-fetch-error",
  });
  assert.equal(source.state, "complete");
});

test("reports an invalid manifest timestamp as unknown", async () => {
  const { mockFetch } = mockUpstreams({
    manifest: () => Response.json({ updated: "invalid", models: { gfs: { runs: [{ id: latestRun }] } } }),
  });
  const result = await gfsStatus(env, mockFetch);
  assert.equal(result.status, "unknown");
  assert.equal(result.ok, false);
  assert.equal(result.reason, "manifest-invalid");
  assert.equal(result.ageHours, null);
});

test("reports which upstream grid is incomplete", async () => {
  const { mockFetch } = mockUpstreams({ fine: () => Response.json({ ...latest, completed: false }) });
  const { reason, source } = await gfsStatus(env, mockFetch);
  assert.equal(reason, "upstream-incomplete");
  assert.equal(source.state, "incomplete");
  assert.deepEqual(source.grids, {
    ncep_gfs013: { completed: false, reference: latest.reference_time },
    ncep_gfs025: { completed: true, reference: latest.reference_time },
  });
});

test("reports completed grids with mismatched references", async () => {
  const previousReference = "2026-12-11T18:00:00Z";
  const { mockFetch } = mockUpstreams({
    fine: () => Response.json({ completed: true, reference_time: previousReference }),
  });
  const { reason, source } = await gfsStatus(env, mockFetch);
  assert.equal(reason, "upstream-mismatch");
  assert.deepEqual(source, {
    reference: null,
    runId: null,
    grids: {
      ncep_gfs013: { completed: true, reference: previousReference },
      ncep_gfs025: { completed: true, reference: latest.reference_time },
    },
    state: "mismatch",
  });
});

test("retains data from the other grid when a source request fails", async () => {
  const { mockFetch } = mockUpstreams({ fine: () => new Response("{") });
  const { reason, source } = await gfsStatus(env, mockFetch);
  assert.equal(reason, "source-fetch-error");
  assert.equal(source.state, "error");
  assert.deepEqual(source.grids.ncep_gfs013, { completed: null, reference: null });
  assert.deepEqual(source.grids.ncep_gfs025, { completed: true, reference: latest.reference_time });
});

test("finds the newest run in an unsorted manifest and flags a source ahead of it", async () => {
  const { mockFetch } = mockUpstreams({
    manifest: () => Response.json({
      updated, models: { gfs: { runs: [{ id: "2026121112" }, { id: previousRun }, { id: "2026121106" }] } },
    }),
  });
  const { newestRun, reason } = await gfsStatus(env, mockFetch);
  assert.equal(newestRun, previousRun);
  assert.equal(reason, "upstream-ahead-not-dispatched");
});

test("GET /gfs-status is public and uncached, and uses only read-only unauthenticated upstream requests", async (t) => {
  const { requests, mockFetch } = mockUpstreams({
    manifest: () => new Response(fixtureToken, { status: 503 }),
  });
  t.mock.method(globalThis, "fetch", mockFetch);
  const response = await worker.fetch(new Request("https://cron.example.invalid/gfs-status"), env);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.match(response.headers.get("Content-Type") ?? "", /^application\/json\b/);
  const body = await response.text();
  assert.equal(JSON.parse(body).status, "unknown");
  assert.ok(!body.includes(fixtureToken));
  assert.ok(!body.includes("GITHUB_DISPATCH_TOKEN"));
  assert.equal(requests.length, 3);
  for (const request of requests) {
    assert.equal(request.method, "GET");
    assert.equal(request.headers.get("Cache-Control"), "no-cache");
    assert.equal(request.headers.get("User-Agent"), "gustwise-layers-cron");
    assert.equal(request.headers.get("Authorization"), null);
  }
  const manifestRequest = requests.find(({ url }) => url.startsWith(manifestUrl));
  assert.ok(manifestRequest);
  assert.match(new URL(manifestRequest.url).searchParams.get("probe") ?? "", /^[0-9a-f-]{36}$/);
  assert.equal((await worker.fetch(new Request("https://cron.example.invalid/gfs-status", { method: "POST" }), env)).status, 404);
  assert.equal(requests.length, 3);
});

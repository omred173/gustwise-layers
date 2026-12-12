import { runPending } from "./radar.ts";

export interface Env {
  LAYERS_BASE_URL: string;
  GITHUB_REPO: string;
  GITHUB_WORKFLOW: string;
  GITHUB_REF: string;
  GITHUB_DISPATCH_TOKEN?: string;
}

type ProbeResult =
  | { action: "dispatched"; runId: string }
  | { action: "skip"; reason: string; runId?: string; status?: number }
  | { action: "error"; reason: string; runId?: string; status?: number };

type SourceMetadata = { completed?: unknown; reference_time?: unknown };
type GridStatus = { completed: boolean | null; reference: string | null };
type GfsSource = {
  reference: string | null;
  runId: string | null;
  grids: { ncep_gfs013: GridStatus; ncep_gfs025: GridStatus };
  state: "complete" | "incomplete" | "mismatch" | "error";
};
type Manifest = { updated?: unknown; models?: { gfs?: { runs?: unknown } } };
type GfsManifest =
  | { error: "manifest-fetch-error" }
  | { error: null; runs: { id: string }[] | null; updated: number | null };

export const AGING_HOURS = 7.5;
const USER_AGENT = "gustwise-layers-cron";
const REQUEST_TIMEOUT_MS = 20_000;
const SOURCE_BASE = "https://openmeteo.s3.amazonaws.com/data_spatial";
const GRIDS = ["ncep_gfs013", "ncep_gfs025"];

async function getJson<T>(fetcher: typeof fetch, url: string): Promise<T> {
  const response = await fetcher(url, {
    headers: { "Cache-Control": "no-cache", "User-Agent": USER_AGENT },
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) {
    throw new Error("Probe GET failed");
  }
  return response.json();
}

function gridStatus(result: PromiseSettledResult<SourceMetadata | null>): GridStatus {
  const metadata = result.status === "fulfilled" ? result.value : null;
  const reference = metadata?.reference_time;
  return {
    completed: typeof metadata?.completed === "boolean" ? metadata.completed : null,
    reference: typeof reference === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:/.test(reference) &&
      !Number.isNaN(Date.parse(reference)) ? reference : null,
  };
}

async function readGfsSource(fetcher: typeof fetch): Promise<GfsSource> {
  const [fineResult, coarseResult] = await Promise.allSettled(GRIDS.map((grid) =>
    getJson<SourceMetadata | null>(fetcher, `${SOURCE_BASE}/${grid}/latest.json`)
  ));
  const fine = gridStatus(fineResult);
  const coarse = gridStatus(coarseResult);
  const grids = { ncep_gfs013: fine, ncep_gfs025: coarse };
  const reference = fine.reference === coarse.reference ? fine.reference : null;
  const runId = reference === null ? null : reference.slice(0, 13).replaceAll("-", "").replace("T", "");
  let state: GfsSource["state"];
  if (fineResult.status === "rejected" || coarseResult.status === "rejected") {
    state = "error";
  } else if (fine.completed !== true || coarse.completed !== true || !fine.reference || !coarse.reference) {
    state = "incomplete";
  } else {
    state = reference === null ? "mismatch" : "complete";
  }
  return { reference, runId, grids, state };
}

async function readGfsManifest(baseUrl: string, fetcher: typeof fetch): Promise<GfsManifest> {
  let manifest: Manifest | null;
  try {
    const base = baseUrl.replace(/\/+$/, "");
    const url = `${base}/v1/manifest.json?probe=${crypto.randomUUID()}`;
    manifest = await getJson<Manifest | null>(fetcher, url);
  } catch {
    return { error: "manifest-fetch-error" };
  }

  const runs = manifest?.models?.gfs?.runs;
  const updated = typeof manifest?.updated === "string" ? Date.parse(manifest.updated) : NaN;
  return {
    error: null,
    runs: Array.isArray(runs) && runs.every((run) => typeof run?.id === "string") ? runs : null,
    updated: Number.isFinite(updated) ? updated : null,
  };
}

export function gfsChecks(env: Pick<Env, "LAYERS_BASE_URL">, fetcher: typeof fetch) {
  let source: Promise<GfsSource> | undefined;
  let manifest: Promise<GfsManifest> | undefined;
  return {
    source: () => source ??= readGfsSource(fetcher),
    manifest: () => manifest ??= readGfsManifest(env.LAYERS_BASE_URL, fetcher),
  };
}

export function manifestAgeHours(updated: number | null, now: number): number | null {
  return updated === null ? null : (now - updated) / 3_600_000;
}

export async function probe(
  env: Env,
  fetcher: typeof fetch,
  checks = gfsChecks(env, fetcher),
  now = Date.now(),
): Promise<ProbeResult> {
  const token = env.GITHUB_DISPATCH_TOKEN;
  if (!token) {
    return { action: "error", reason: "missing-token" };
  }

  const source = await checks.source();
  if (source.state === "error") {
    return { action: "error", reason: "source-fetch-error" };
  }

  const { runId } = source;
  const manifest = await checks.manifest();
  if (source.state !== "complete" || runId === null) {
    const reason = "source-incomplete";
    const ageHours = manifestAgeHours(manifest.error === null ? manifest.updated : null, now);
    if (ageHours !== null && ageHours >= AGING_HOURS) {
      console.error("Weather layers GFS stale: upstream incomplete", {
        reason,
        ageHours: Number(ageHours.toFixed(1)),
        completed: {
          ncep_gfs013: source.grids.ncep_gfs013.completed,
          ncep_gfs025: source.grids.ncep_gfs025.completed,
        },
      });
    }
    return { action: "skip", reason };
  }

  if (manifest.error !== null) {
    return { action: "error", reason: manifest.error, runId };
  }
  const { runs } = manifest;
  if (runs === null) {
    return { action: "error", reason: "manifest-invalid", runId };
  }
  if (runs.some((run) => run.id === runId)) {
    return { action: "skip", reason: "already-ingested", runId };
  }

  try {
    if (await runPending(env, fetcher, token)) {
      return { action: "skip", reason: "run-pending", runId };
    }
  } catch (error) {
    const status = (error as { status?: number } | null)?.status;
    return { action: "error", reason: "runs-http-error", runId, ...(status === undefined ? {} : { status }) };
  }

  let response: Response;
  try {
    const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`;
    response = await fetcher(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
      },
      body: JSON.stringify({
        ref: env.GITHUB_REF,
        inputs: { force: "false", rebuild: "false", deploy: "true" },
      }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    return { action: "error", reason: "dispatch-fetch-error", runId };
  }

  if (response.ok) {
    return { action: "dispatched", runId };
  }
  const { status } = response;
  // GitHub can reject a duplicate or invalid dispatch with 422. The next tick probes again.
  if (status === 422) {
    return { action: "skip", reason: "dispatch-unprocessable", runId, status };
  }
  return { action: "error", reason: "dispatch-http-error", runId, status };
}

export async function probeAndDispatch(env: Env, fetcher: typeof fetch = fetch): Promise<ProbeResult> {
  const result = await probe(env, fetcher);
  if (result.action === "error") {
    if (result.reason === "missing-token") {
      console.error("GITHUB_DISPATCH_TOKEN is not set");
    } else {
      console.error("Weather layers probe", result);
    }
  } else {
    console.info("Weather layers probe", result);
  }
  return result;
}

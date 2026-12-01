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
type Manifest = { models?: { gfs?: { runs?: unknown } } };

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

async function probe(env: Env, fetcher: typeof fetch): Promise<ProbeResult> {
  const token = env.GITHUB_DISPATCH_TOKEN;
  if (!token) {
    return { action: "error", reason: "missing-token" };
  }

  let metadata: (SourceMetadata | null)[];
  try {
    metadata = await Promise.all(GRIDS.map((grid) =>
      getJson<SourceMetadata | null>(fetcher, `${SOURCE_BASE}/${grid}/latest.json`)
    ));
  } catch {
    return { action: "error", reason: "source-fetch-error" };
  }

  const [fine, coarse] = metadata;
  const referenceTime = fine?.reference_time;
  if (
    fine?.completed !== true || coarse?.completed !== true ||
    typeof referenceTime !== "string" || referenceTime !== coarse.reference_time ||
    !/^\d{4}-\d{2}-\d{2}T\d{2}:/.test(referenceTime) || Number.isNaN(Date.parse(referenceTime))
  ) {
    return { action: "skip", reason: "source-incomplete" };
  }
  const runId = referenceTime.slice(0, 13).replaceAll("-", "").replace("T", "");

  let manifest: Manifest | null;
  try {
    const base = env.LAYERS_BASE_URL.replace(/\/+$/, "");
    const url = `${base}/v1/manifest.json?probe=${crypto.randomUUID()}`;
    manifest = await getJson<Manifest | null>(fetcher, url);
  } catch {
    return { action: "error", reason: "manifest-fetch-error", runId };
  }

  const runs = manifest?.models?.gfs?.runs;
  if (!Array.isArray(runs) || !runs.every((run) => typeof run?.id === "string")) {
    return { action: "error", reason: "manifest-invalid", runId };
  }
  if (runs.some((run) => run.id === runId)) {
    return { action: "skip", reason: "already-ingested", runId };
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

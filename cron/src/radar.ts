import type { Env } from "./probe.ts";

export type RadarResult =
  | { action: "dispatched" }
  | { action: "skip"; reason: string; status?: number }
  | { action: "error"; reason: string; status?: number };

type Manifest = { updated?: unknown };

const USER_AGENT = "gustwise-layers-cron";
const REQUEST_TIMEOUT_MS = 20_000;
/** A radar tick every 20 minutes; skip when something already published within this window. */
const FRESH_MS = 12 * 60_000;
const REGIONS = ["radar-us", "radar-eu"] as const;

function githubHeaders(token: string): HeadersInit {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": USER_AGENT,
  };
}

async function liveUpdated(env: Env, fetcher: typeof fetch, region: string, now: number): Promise<number | null> {
  const base = env.LAYERS_BASE_URL.replace(/\/+$/, "");
  const response = await fetcher(`${base}/v1/${region}/manifest.json?probe=${crypto.randomUUID()}`, {
    headers: { "Cache-Control": "no-cache", "User-Agent": USER_AGENT },
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) return null;
  const { updated } = (await response.json()) as Manifest;
  const time = typeof updated === "string" ? Date.parse(updated) : NaN;
  return Number.isFinite(time) && time <= now + 60_000 ? time : null;
}

export async function runPending(env: Env, fetcher: typeof fetch, token: string): Promise<boolean> {
  for (const status of ["in_progress", "queued"]) {
    const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/runs?status=${status}&per_page=1`;
    const response = await fetcher(url, { headers: githubHeaders(token), signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
    if (!response.ok) throw Object.assign(new Error("runs"), { status: response.status });
    const { total_count: total } = (await response.json()) as { total_count?: unknown };
    if (typeof total === "number" && total > 0) return true;
  }
  return false;
}

/** Dispatch the combined publisher for radar only (GFS builds are left to the GFS probe). */
export async function radarProbeAndDispatch(env: Env, fetcher: typeof fetch = fetch, now = Date.now()): Promise<RadarResult> {
  const token = env.GITHUB_DISPATCH_TOKEN;
  if (!token) return { action: "error", reason: "missing-token" };

  try {
    const updated = await Promise.all(REGIONS.map((region) => liveUpdated(env, fetcher, region, now)));
    if (updated.every((time) => time !== null && now - time < FRESH_MS)) return { action: "skip", reason: "fresh" };
  } catch {
    // An unreadable manifest is not a reason to stop publishing.
  }

  try {
    if (await runPending(env, fetcher, token)) return { action: "skip", reason: "run-pending" };
  } catch (error) {
    const status = (error as { status?: number }).status;
    return { action: "error", reason: "runs-http-error", ...(status === undefined ? {} : { status }) };
  }

  let response: Response;
  try {
    response = await fetcher(`https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`, {
      method: "POST",
      headers: { ...githubHeaders(token), "Content-Type": "application/json" },
      body: JSON.stringify({
        ref: env.GITHUB_REF,
        inputs: { force: "false", rebuild: "false", deploy: "true", gfs: "false", radar: "true" },
      }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    return { action: "error", reason: "dispatch-fetch-error" };
  }
  if (response.ok) return { action: "dispatched" };
  if (response.status === 422) return { action: "skip", reason: "dispatch-unprocessable", status: 422 };
  return { action: "error", reason: "dispatch-http-error", status: response.status };
}

export async function radarTick(env: Env, fetcher: typeof fetch = fetch): Promise<RadarResult> {
  const result = await radarProbeAndDispatch(env, fetcher);
  if (result.action === "error") console.error("Radar probe", result);
  else console.info("Radar probe", result);
  return result;
}

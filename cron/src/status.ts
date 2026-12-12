import { AGING_HOURS, gfsChecks, manifestAgeHours, type Env } from "./probe.ts";

const STALE_HOURS = 10;

export function gfsStatus(env: Pick<Env, "LAYERS_BASE_URL">, fetcher: typeof fetch, now = Date.now()) {
  return readGfsStatus(gfsChecks(env, fetcher), now);
}

export async function readGfsStatus(checks: ReturnType<typeof gfsChecks>, now: number) {
  const [source, manifest] = await Promise.all([checks.source(), checks.manifest()]);
  const updated = manifest.error === null ? manifest.updated : null;
  const runs = manifest.error === null ? manifest.runs : null;
  const ageHours = manifestAgeHours(updated, now);
  const newestRun = runs?.map(({ id }) => id).sort().at(-1) ?? null;

  let status: "fresh" | "aging" | "stale" | "unknown";
  let reason: string;
  if (ageHours === null || runs === null) {
    status = "unknown";
    reason = manifest.error ?? "manifest-invalid";
  } else {
    status = ageHours > STALE_HOURS ? "stale" : ageHours >= AGING_HOURS ? "aging" : "fresh";
    switch (source.state) {
      case "error":
        reason = "source-fetch-error";
        break;
      case "incomplete":
        reason = "upstream-incomplete";
        break;
      case "mismatch":
        reason = "upstream-mismatch";
        break;
      case "complete":
        if (runs.some(({ id }) => id === source.runId)) {
          reason = "live-current";
        } else {
          reason = newestRun === null || (source.runId !== null && source.runId > newestRun)
            ? "upstream-ahead-not-dispatched"
            : "upstream-run-not-in-manifest";
        }
        break;
    }
  }

  return {
    ok: status === "fresh" || status === "aging",
    status,
    manifestUpdated: updated === null ? null : new Date(updated).toISOString(),
    ageHours: ageHours === null ? null : Number(ageHours.toFixed(1)),
    newestRun,
    source,
    reason,
    thresholds: { agingHours: AGING_HOURS, staleHours: STALE_HOURS },
  };
}

import { gfsChecks, probe, probeAndDispatch, type Env } from "./probe.ts";
import { radarTick } from "./radar.ts";
import { gfsStatus, readGfsStatus } from "./status.ts";

const GFS_CRON = "20,50 * * * *";

interface WorkersSubtleCrypto extends SubtleCrypto {
  timingSafeEqual(left: ArrayBuffer, right: ArrayBuffer): boolean;
}

async function matchesBearer(provided: string, token: string): Promise<boolean> {
  const subtle = crypto.subtle as WorkersSubtleCrypto;
  const encoder = new TextEncoder();
  // Compare fixed-length hashes so the comparison reveals neither content nor length.
  const [providedHash, expectedHash] = await Promise.all([
    subtle.digest("SHA-256", encoder.encode(provided)),
    subtle.digest("SHA-256", encoder.encode(`Bearer ${token}`)),
  ]);
  return subtle.timingSafeEqual(providedHash, expectedHash);
}

async function gfsTick(env: Env): Promise<void> {
  const now = Date.now();
  const checks = gfsChecks(env, fetch);
  const [result, { reason: statusReason, ...status }] = await Promise.all([
    probe(env, fetch, checks, now),
    readGfsStatus(checks, now),
  ]);
  console.info("Weather layers probe", {
    ...status,
    statusReason,
    action: result.action,
    reason: "reason" in result ? result.reason : null,
    runId: result.runId ?? null,
    ...("status" in result ? { httpStatus: result.status } : {}),
  });
}

export default {
  scheduled(controller: { cron?: string }, env: Env, ctx: { waitUntil(promise: Promise<unknown>): void }): void {
    ctx.waitUntil(controller.cron === GFS_CRON ? gfsTick(env) : radarTick(env));
  },

  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (request.method === "GET" && (pathname === "/" || pathname === "/health")) {
      return Response.json({ ok: true });
    }
    if (request.method === "GET" && pathname === "/gfs-status") {
      return Response.json(await gfsStatus(env, fetch), { headers: { "Cache-Control": "no-store" } });
    }
    if (request.method === "POST" && pathname === "/run") {
      const authorization = request.headers.get("Authorization");
      const token = env.GITHUB_DISPATCH_TOKEN;
      if (!authorization || !token || !(await matchesBearer(authorization, token))) {
        return new Response(null, { status: 401 });
      }
      return Response.json(await probeAndDispatch(env));
    }
    if (request.method === "POST" && pathname === "/run-radar") {
      const authorization = request.headers.get("Authorization");
      const token = env.GITHUB_DISPATCH_TOKEN;
      if (!authorization || !token || !(await matchesBearer(authorization, token))) {
        return new Response(null, { status: 401 });
      }
      return Response.json(await radarTick(env));
    }
    return new Response(null, { status: 404 });
  },
};

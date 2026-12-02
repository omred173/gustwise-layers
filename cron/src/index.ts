import { probeAndDispatch, type Env } from "./probe.ts";
import { radarTick } from "./radar.ts";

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

export default {
  scheduled(controller: { cron?: string }, env: Env, ctx: { waitUntil(promise: Promise<unknown>): void }): void {
    ctx.waitUntil(controller.cron === GFS_CRON ? probeAndDispatch(env) : radarTick(env));
  },

  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (request.method === "GET" && (pathname === "/" || pathname === "/health")) {
      return Response.json({ ok: true });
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

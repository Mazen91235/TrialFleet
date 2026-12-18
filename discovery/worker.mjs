const encoder = new TextEncoder();
const ttl = 300_000;
const skew = 30_000;

function decode(value, length) {
  if (typeof value !== "string" || !/^[\w-]+$/.test(value)) throw new Error("Invalid signature or key");
  const raw = atob(value.replaceAll("-", "+").replaceAll("_", "/"));
  const canonical = btoa(raw).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  if (raw.length !== length || canonical !== value) throw new Error("Invalid signature or key");
  return Uint8Array.from(raw, char => char.charCodeAt(0));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = /^\/v1\/coordinators\/([a-f0-9]{64})$/.exec(url.pathname);
    const reply = (value, status = 200) => Response.json(value, {
      status, headers: { "Cache-Control": "no-store" },
    });
    if (!path || url.search) return reply({ error: "Unknown route" }, 404);
    const id = path[1];
    if (request.method === "GET") {
      const row = await env.DISCOVERY.prepare(
        "SELECT record FROM addresses WHERE id = ? AND issued >= ?"
      ).bind(id, Date.now() - ttl).first();
      return row ? reply(JSON.parse(row.record)) : reply({ error: "Coordinator address unavailable" }, 404);
    }
    if (request.method !== "PUT") return reply({ error: "Method not allowed" }, 405);
    let record;
    try {
      const reader = request.body.getReader();
      const buffer = new Uint8Array(2048);
      let used = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (used + value.length > buffer.length) {
          await reader.cancel();
          return reply({ error: "Record too large" }, 413);
        }
        buffer.set(value, used);
        used += value.length;
      }
      const { service, key, endpoint, issued, signature } = JSON.parse(new TextDecoder().decode(buffer.subarray(0, used)));
      const parsed = new URL(endpoint);
      if (service !== url.origin || typeof endpoint !== "string" || endpoint.length > 300
          || endpoint !== parsed.origin || parsed.protocol !== "https:" || !parsed.hostname.includes(".")
          || parsed.port || /^[\d.]+$/.test(parsed.hostname)
          || !Number.isSafeInteger(issued) || issued < Date.now() - ttl || issued > Date.now() + skew) {
        return reply({ error: "Invalid address record" }, 400);
      }
      const publicKey = decode(key, 32);
      const fingerprint = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", publicKey)),
                                     byte => byte.toString(16).padStart(2, "0")).join("");
      const verifier = await crypto.subtle.importKey("raw", publicKey, "Ed25519", false, ["verify"]);
      const signed = encoder.encode(JSON.stringify(["TrialFleet discovery v1", service, key, endpoint, issued]));
      if (fingerprint !== id || !await crypto.subtle.verify("Ed25519", verifier, decode(signature, 64), signed)) {
        return reply({ error: "Signature mismatch" }, 403);
      }
      record = { service, key, endpoint, issued, signature };
    } catch {
      return reply({ error: "Invalid address record" }, 400);
    }
    const saved = await env.DISCOVERY.prepare(`
      INSERT INTO addresses (id, issued, record) VALUES (?, ?, ?)
      ON CONFLICT (id) DO UPDATE SET issued = excluded.issued, record = excluded.record
      WHERE excluded.issued > addresses.issued
      RETURNING issued
    `).bind(id, record.issued, JSON.stringify(record)).first();
    return saved ? reply(saved) : reply({ error: "A newer address already exists" }, 409);
  },

  async scheduled(_event, env) {
    await env.DISCOVERY.prepare(
      "DELETE FROM addresses WHERE issued < ?"
    ).bind(Date.now() - 86_400_000).run();
  },
};

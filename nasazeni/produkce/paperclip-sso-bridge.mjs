#!/usr/bin/env node
/**
 * Bezheslový Keycloak (Caddy forward_auth) -> Paperclip SSO most.
 *
 * Naslouchá výhradně na interním rozhraní za Caddy forward_auth, přijímá
 * požadavky pouze z pověřených IP proxy (`TRUSTED_PROXY_IPS`), ověří existenci
 * a aktivní členství uživatele v databázi Paperclip (`"user"` + `company_memberships`)
 * a vystaví nativní podepsanou Better Auth session cookie + řádek v `"session"`.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const EMAIL_RE = /^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/;
const CONTROL_OR_BS_RE = /[\x00-\x1f\x7f\\]/;
const LOOP_PREFIXES = ["/auth", "/polarita-sso", "/oauth2"];

export function normalizeRemoteIp(addr) {
  if (typeof addr !== "string") return "";
  const trimmed = addr.trim();
  if (trimmed.startsWith("::ffff:")) {
    return trimmed.slice(7);
  }
  return trimmed;
}

export function isTrustedProxy(remoteAddr, trustedSet) {
  const norm = normalizeRemoteIp(remoteAddr);
  return Boolean(norm && trustedSet.has(norm));
}

export function isValidEmail(email) {
  return typeof email === "string" && email.length <= 254 && EMAIL_RE.test(email.trim());
}

export function signSessionToken(token, authSecret) {
  if (!token || typeof token !== "string") {
    throw new Error("Neplatný token relace.");
  }
  if (!authSecret || typeof authSecret !== "string" || authSecret.length < 32) {
    throw new Error("Chybí platný podpisový klíč relace.");
  }
  const sig = crypto
    .createHmac("sha256", Buffer.from(authSecret, "utf8"))
    .update(token, "utf8")
    .digest("base64");
  return encodeURIComponent(`${token}.${sig}`);
}

export function formatSessionCookie({
  token,
  authSecret,
  cookiePrefix = "paperclip-default",
  ttlSeconds = 28800,
}) {
  const signedVal = signSessionToken(token, authSecret);
  const name = `__Secure-${cookiePrefix}.session_token`;
  return `${name}=${signedVal}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${ttlSeconds}`;
}

export function sanitizeRedirectTarget(rawTarget) {
  if (typeof rawTarget !== "string") return "/";
  const trimmed = rawTarget.trim();
  if (!trimmed || trimmed.length > 512) return "/";
  if (CONTROL_OR_BS_RE.test(trimmed)) return "/";
  if (!trimmed.startsWith("/") || trimmed.startsWith("//")) return "/";
  const beforeQuery = trimmed.split(/[?#]/, 1)[0];
  if (beforeQuery.includes("://") || beforeQuery.includes(":")) return "/";

  let parsed;
  try {
    parsed = new URL(trimmed, "https://bridge.invalid");
  } catch {
    return "/";
  }
  if (parsed.origin !== "https://bridge.invalid") return "/";
  const p = parsed.pathname || "/";
  if (!p.startsWith("/") || p.startsWith("//")) return "/";
  for (const prefix of LOOP_PREFIXES) {
    if (p === prefix || p.startsWith(`${prefix}/`)) {
      return "/";
    }
  }
  return `${p}${parsed.search}${parsed.hash}`;
}

export function resolveRedirectTarget(reqUrl, headers = {}) {
  let reqPath = "/";
  let queryNext = "";
  try {
    const u = new URL(reqUrl || "/", "https://bridge.invalid");
    reqPath = u.pathname;
    if (reqPath === "/auth" || reqPath.startsWith("/auth/") || reqPath === "/polarita-sso") {
      queryNext = u.searchParams.get("next") || u.searchParams.get("rd") || "";
    }
  } catch {
    return "/";
  }

  if (queryNext) {
    return sanitizeRedirectTarget(queryNext);
  }
  const origUri =
    (typeof headers["x-original-uri"] === "string" && headers["x-original-uri"]) ||
    (typeof headers["x-forwarded-uri"] === "string" && headers["x-forwarded-uri"]) ||
    reqUrl ||
    "/";
  return sanitizeRedirectTarget(origUri);
}

function sendText(res, statusCode, body, extraHeaders = {}) {
  const payload = Buffer.from(body, "utf8");
  res.writeHead(statusCode, {
    "Content-Type": "text/plain; charset=utf-8",
    "Content-Length": String(payload.length),
    "Cache-Control": "no-store",
    Pragma: "no-cache",
    ...extraHeaders,
  });
  res.end(payload);
}

function sendJson(res, statusCode, obj) {
  const payload = Buffer.from(JSON.stringify(obj), "utf8");
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": String(payload.length),
    "Cache-Control": "no-store",
    Pragma: "no-cache",
  });
  res.end(payload);
}

export function createSsoHandler({
  pool,
  authSecret,
  trustedProxies,
  cookiePrefix = "paperclip-default",
  ttlSeconds = 28800,
  log = (msg) => process.stderr.write(`${msg}\n`),
}) {
  return async function handleRequest(req, res) {
    const remoteIp = req.socket?.remoteAddress || "";
    if (!isTrustedProxy(remoteIp, trustedProxies)) {
      log(`[paperclip-sso] status=403 reason=untrusted_proxy`);
      sendText(res, 403, "Přístup povolen pouze přes interní reverzní proxy.");
      return;
    }

    if (req.method !== "GET") {
      sendText(res, 405, "Povolena je pouze metoda GET.", { Allow: "GET" });
      return;
    }

    let reqPath = "/";
    try {
      reqPath = new URL(req.url || "/", "https://bridge.invalid").pathname;
    } catch {
      sendText(res, 400, "Neplatná adresa požadavku.");
      return;
    }

    if (reqPath === "/healthz") {
      sendJson(res, 200, { status: "ok" });
      return;
    }

    const rawEmail = req.headers["x-auth-request-email"];
    if (!rawEmail || typeof rawEmail !== "string" || !rawEmail.trim()) {
      log(`[paperclip-sso] status=401 reason=missing_email`);
      sendText(res, 401, "Chybí ověřená identita uživatele.");
      return;
    }

    const email = rawEmail.trim().toLowerCase();
    if (!isValidEmail(email)) {
      log(`[paperclip-sso] status=403 reason=invalid_email`);
      sendText(res, 403, "Neplatný formát e-mailové adresy.");
      return;
    }

    const emailDomain = email.split("@", 2)[1] || "unknown";
    const target = resolveRedirectTarget(req.url, req.headers);

    let client;
    try {
      client = await pool.connect();
    } catch (err) {
      log(`[paperclip-sso] status=503 reason=pg_connect error=${err?.code || err?.name || "err"}`);
      sendText(res, 503, "Databáze orchestrátoru je dočasně nedostupná.");
      return;
    }

    try {
      const userRes = await client.query(
        `SELECT u.id, u.email
         FROM "user" u
         WHERE lower(u.email) = lower($1)
           AND EXISTS (
             SELECT 1
             FROM company_memberships cm
             WHERE cm.principal_type = 'user'
               AND cm.principal_id = u.id
               AND cm.status = 'active'
           )
         LIMIT 1`,
        [email]
      );

      if (!userRes.rows || userRes.rows.length === 0) {
        log(`[paperclip-sso] status=403 reason=user_denied domain=${emailDomain}`);
        sendText(res, 403, "Uživatel nemá aktivní přístup do orchestrátoru.");
        return;
      }

      const userId = userRes.rows[0].id;
      const sessionId = crypto.randomBytes(24).toString("base64url");
      const sessionToken = crypto.randomBytes(24).toString("base64url");
      const expiresAt = new Date(Date.now() + ttlSeconds * 1000);
      const fwdFor = typeof req.headers["x-forwarded-for"] === "string"
        ? req.headers["x-forwarded-for"].split(",", 1)[0].trim()
        : "";
      const clientIp = (fwdFor || normalizeRemoteIp(remoteIp) || "127.0.0.1").slice(0, 64);
      const userAgent =
        typeof req.headers["user-agent"] === "string" && req.headers["user-agent"].trim()
          ? req.headers["user-agent"].trim().slice(0, 512)
          : "polarita-sso-bridge";

      await client.query("BEGIN");
      try {
        await client.query(
          `DELETE FROM "session" WHERE user_id = $1 AND expires_at < now()`,
          [userId]
        );
        await client.query(
          `INSERT INTO "session" (id, expires_at, token, created_at, updated_at, ip_address, user_agent, user_id)
           VALUES ($1, $2, $3, now(), now(), $4, $5, $6)`,
          [sessionId, expiresAt.toISOString(), sessionToken, clientIp, userAgent, userId]
        );
        await client.query("COMMIT");
      } catch (txErr) {
        await client.query("ROLLBACK").catch(() => {});
        throw txErr;
      }

      const cookieHeader = formatSessionCookie({
        token: sessionToken,
        authSecret,
        cookiePrefix,
        ttlSeconds,
      });

      log(`[paperclip-sso] status=302 domain=${emailDomain} target=${target}`);
      res.writeHead(302, {
        Location: target,
        "Set-Cookie": cookieHeader,
        "Cache-Control": "no-store",
        Pragma: "no-cache",
        "Content-Length": "0",
      });
      res.end();
    } catch (err) {
      log(`[paperclip-sso] status=503 reason=pg_query error=${err?.code || err?.name || "err"}`);
      sendText(res, 503, "Chyba při vystavení relace orchestrátoru.");
    } finally {
      client.release();
    }
  };
}

function readSecretFile(filePath, minLen, label) {
  if (!filePath || !fs.existsSync(filePath)) {
    throw new Error(`Chybí požadovaný soubor tajemství: ${label}`);
  }
  const value = fs.readFileSync(filePath, "utf8").trim();
  if (value.length < minLen) {
    throw new Error(`Neplatná délka tajemství: ${label}`);
  }
  return value;
}

function loadPgPool() {
  const require = createRequire(import.meta.url);
  const candidates = ["pg"];
  if (process.env.NODE_PATH) {
    candidates.push(path.join(process.env.NODE_PATH, "pg"));
  }
  candidates.push("/opt/paperclip/current/node_modules/pg");
  for (const modPath of candidates) {
    try {
      return require(modPath).Pool;
    } catch {
      // Zkus další cestu.
    }
  }
  throw new Error("Nepodařilo se načíst PostgreSQL ovladač pg.");
}

function startServer() {
  const host = process.env.SSO_BRIDGE_HOST || "10.239.32.18";
  const port = Number.parseInt(process.env.SSO_BRIDGE_PORT || "3101", 10);
  const cookiePrefix = (process.env.AUTH_COOKIE_PREFIX || "paperclip-default").trim();
  const ttlSeconds = Number.parseInt(process.env.SESSION_TTL_SECONDS || "28800", 10);
  const trustedRaw = process.env.TRUSTED_PROXY_IPS || "10.239.31.10";
  const trustedProxies = new Set(
    trustedRaw
      .split(",")
      .map((s) => normalizeRemoteIp(s))
      .filter(Boolean)
  );
  if (trustedProxies.size === 0) {
    throw new Error("TRUSTED_PROXY_IPS nesmí být prázdné.");
  }

  const authSecret = readSecretFile(
    process.env.AUTH_SECRET_FILE || "/run/secrets/paperclip-auth",
    32,
    "AUTH_SECRET_FILE"
  );
  const pgPassword = readSecretFile(
    process.env.PGPASSWORD_FILE || "/run/secrets/pg-db_paperclip",
    16,
    "PGPASSWORD_FILE"
  );
  const pgCertPath = process.env.PGSSLROOTCERT || "/etc/polarita-paperclip/postgres.crt";
  if (!fs.existsSync(pgCertPath)) {
    throw new Error("Chybí kořenový TLS certifikát databáze.");
  }
  const pgCa = fs.readFileSync(pgCertPath, "utf8");

  const Pool = loadPgPool();
  const pool = new Pool({
    host: process.env.PGHOST || "postgres.polarita.test",
    port: Number.parseInt(process.env.PGPORT || "5432", 10),
    database: process.env.PGDATABASE || "db_paperclip",
    user: process.env.PGUSER || "db_paperclip",
    password: pgPassword,
    ssl: { ca: pgCa, rejectUnauthorized: true },
    max: 2,
    idleTimeoutMillis: 30000,
    connectionTimeoutMillis: 5000,
  });
  pool.on("error", (err) => {
    process.stderr.write(`[paperclip-sso] pg_pool_error=${err?.code || err?.name || "err"}\n`);
  });

  const handler = createSsoHandler({
    pool,
    authSecret,
    trustedProxies,
    cookiePrefix,
    ttlSeconds,
  });

  const server = http.createServer((req, res) => {
    void handler(req, res).catch((err) => {
      process.stderr.write(`[paperclip-sso] unhandled=${err?.name || "err"}\n`);
      if (!res.headersSent) {
        sendText(res, 500, "Interní chyba SSO mostu.");
      }
    });
  });

  server.listen(port, host, () => {
    process.stderr.write(`[paperclip-sso] Naslouchám na http://${host}:${port}\n`);
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  startServer();
}

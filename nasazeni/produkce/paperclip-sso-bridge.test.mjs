import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";
import {
  createSsoHandler,
  formatSessionCookie,
  sanitizeRedirectTarget,
  signSessionToken,
} from "./paperclip-sso-bridge.mjs";

const require = createRequire(import.meta.url);

function makeRes() {
  const res = {
    statusCode: 0,
    headers: {},
    body: "",
    headersSent: false,
    writeHead(code, hdrs = {}) {
      this.statusCode = code;
      this.headers = Object.fromEntries(
        Object.entries(hdrs).map(([k, v]) => [k.toLowerCase(), v])
      );
      this.headersSent = true;
    },
    end(chunk = "") {
      this.body = Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk);
    },
  };
  return res;
}

test("signSessionToken matches better-call signCookieValue byte-for-byte when available", async () => {
  const secret = "S".repeat(48);
  const token = "abcDEF1234567890ghijKLMN_opqrST";
  const signed = signSessionToken(token, secret);
  try {
    const betterCrypto = require("/opt/paperclip/current/node_modules/better-call/dist/crypto.cjs");
    const expected = await betterCrypto.signCookieValue(token, secret);
    assert.equal(signed, expected);
  } catch (err) {
    if (err?.code !== "MODULE_NOT_FOUND") throw err;
  }
  const cookie = formatSessionCookie({ token, authSecret: secret });
  assert.match(cookie, /^__Secure-paperclip-default\.session_token=/);
  assert.match(cookie, /Path=\/; HttpOnly; Secure; SameSite=Lax; Max-Age=28800$/);
});

test("sanitizeRedirectTarget blocks open redirects and auth loops", () => {
  assert.equal(sanitizeRedirectTarget("/"), "/");
  assert.equal(sanitizeRedirectTarget("/POL/approvals?tab=pending"), "/POL/approvals?tab=pending");
  assert.equal(sanitizeRedirectTarget("https://evil.com/steal"), "/");
  assert.equal(sanitizeRedirectTarget("//evil.com/steal"), "/");
  assert.equal(sanitizeRedirectTarget("/\\evil.com"), "/");
  assert.equal(sanitizeRedirectTarget("/POL\r\nSet-Cookie: bad=1"), "/");
  assert.equal(sanitizeRedirectTarget("/auth"), "/");
  assert.equal(sanitizeRedirectTarget("/auth/sign-in?foo=1"), "/");
  assert.equal(sanitizeRedirectTarget("/polarita-sso"), "/");
  assert.equal(sanitizeRedirectTarget("/oauth2/start"), "/");
});

test("createSsoHandler issues session for active user and rejects spoofing/archived/errors", async () => {
  const calls = [];
  const makePool = ({ rows = [], failConnect = false, failQuery = false } = {}) => ({
    async connect() {
      if (failConnect) throw new Error("ECONNREFUSED");
      return {
        async query(sql, params) {
          calls.push({ sql, params });
          if (sql.includes('FROM "user"')) {
            if (failQuery) throw new Error("QUERY_ERR");
            return { rows };
          }
          return { rows: [] };
        },
        release() {},
      };
    },
  });

  const secret = "K".repeat(48);
  const trusted = new Set(["10.239.31.10"]);

  // 1) Active user via /auth?next=/POL/approvals
  calls.length = 0;
  let handler = createSsoHandler({
    pool: makePool({ rows: [{ id: "u-1001", email: "vaclav.sercl@polarita.cz" }] }),
    authSecret: secret,
    trustedProxies: trusted,
    log: () => {},
  });
  let res = makeRes();
  await handler(
    {
      method: "GET",
      url: "/auth?next=%2FPOL%2Fapprovals",
      headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" },
      socket: { remoteAddress: "::ffff:10.239.31.10" },
    },
    res
  );
  assert.equal(res.statusCode, 302);
  assert.equal(res.headers.location, "/POL/approvals");
  assert.equal(res.headers["cache-control"], "no-store");
  assert.match(res.headers["set-cookie"], /^__Secure-paperclip-default\.session_token=/);
  assert.equal(calls.some((c) => c.sql.includes('INSERT INTO "session"')), true);

  // 2) Open redirect in ?next=
  res = makeRes();
  await handler(
    {
      method: "GET",
      url: "/auth?next=https%3A%2F%2Fevil.com",
      headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" },
      socket: { remoteAddress: "10.239.31.10" },
    },
    res
  );
  assert.equal(res.statusCode, 302);
  assert.equal(res.headers.location, "/");

  // 3) Untrusted IP -> 403
  res = makeRes();
  await handler(
    {
      method: "GET",
      url: "/",
      headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" },
      socket: { remoteAddress: "10.239.32.99" },
    },
    res
  );
  assert.equal(res.statusCode, 403);

  // 4) Missing / invalid email -> 401 / 403
  res = makeRes();
  await handler({ method: "GET", url: "/", headers: {}, socket: { remoteAddress: "10.239.31.10" } }, res);
  assert.equal(res.statusCode, 401);

  res = makeRes();
  await handler(
    { method: "GET", url: "/", headers: { "x-auth-request-email": "bad email" }, socket: { remoteAddress: "10.239.31.10" } },
    res
  );
  assert.equal(res.statusCode, 403);

  // 5) POST -> 405
  res = makeRes();
  await handler(
    { method: "POST", url: "/", headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" }, socket: { remoteAddress: "10.239.31.10" } },
    res
  );
  assert.equal(res.statusCode, 405);

  // 6) Unknown / archived user (empty active rows) -> 403
  handler = createSsoHandler({
    pool: makePool({ rows: [] }),
    authSecret: secret,
    trustedProxies: trusted,
    log: () => {},
  });
  res = makeRes();
  await handler(
    { method: "GET", url: "/", headers: { "x-auth-request-email": "spravce@polarita.test" }, socket: { remoteAddress: "10.239.31.10" } },
    res
  );
  assert.equal(res.statusCode, 403);

  // 7) DB connect & query failures -> 503
  handler = createSsoHandler({
    pool: makePool({ failConnect: true }),
    authSecret: secret,
    trustedProxies: trusted,
    log: () => {},
  });
  res = makeRes();
  await handler(
    { method: "GET", url: "/", headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" }, socket: { remoteAddress: "10.239.31.10" } },
    res
  );
  assert.equal(res.statusCode, 503);

  handler = createSsoHandler({
    pool: makePool({ failQuery: true }),
    authSecret: secret,
    trustedProxies: trusted,
    log: () => {},
  });
  res = makeRes();
  await handler(
    { method: "GET", url: "/", headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" }, socket: { remoteAddress: "10.239.31.10" } },
    res
  );
  assert.equal(res.statusCode, 503);

  // 8) Subpath /auth/sign-in?next=%2FPOL%2Fissues preserves next target
  handler = createSsoHandler({
    pool: makePool({ rows: [{ id: "u-1001", email: "vaclav.sercl@polarita.cz" }] }),
    authSecret: secret,
    trustedProxies: trusted,
    log: () => {},
  });
  res = makeRes();
  await handler(
    {
      method: "GET",
      url: "/auth/sign-in?next=%2FPOL%2Fissues",
      headers: { "x-auth-request-email": "vaclav.sercl@polarita.cz" },
      socket: { remoteAddress: "10.239.31.10" },
    },
    res
  );
  assert.equal(res.statusCode, 302);
  assert.equal(res.headers.location, "/POL/issues");
});

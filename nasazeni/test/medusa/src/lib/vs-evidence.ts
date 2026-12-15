export interface PgRawConnection {
  raw(sql: string, params?: unknown[]): Promise<{ rows: Record<string, unknown>[] }>
}

export interface AllocateVsInput {
  orderRef: string
  displayId?: string | number | null
  preferredVs?: string | number | null
}

export interface AllocateVsResult {
  order_ref: string
  display_id: string | null
  variable_symbol: string
  vs: string
  authoritative: true
  source: "server_db"
  created: boolean
  preserved_historical?: boolean
}

export class VsCollisionError extends Error {
  readonly code = "VS_COLLISION"
  readonly vs: string
  readonly orderRef: string

  constructor(message: string, orderRef: string, vs: string) {
    super(message)
    this.name = "VsCollisionError"
    this.orderRef = orderRef
    this.vs = vs
  }
}

let tableEnsuredPromise: Promise<void> | null = null

export function normalizeValidVs(raw: unknown): string | null {
  if (raw === undefined || raw === null) return null
  const clean = String(raw).trim()
  if (/^[0-9]{1,10}$/.test(clean) && /[1-9]/.test(clean)) {
    return clean
  }
  return null
}

export function hashFullOrderIdTo10DigitVs(fullText: string): string {
  const text = String(fullText || "")
  let h1 = 0x811c9dc5
  let h2 = 0x9e3779b9
  for (let i = 0; i < text.length; i += 1) {
    const ch = text.charCodeAt(i)
    h1 ^= ch
    h1 = Math.imul(h1, 0x01000193) >>> 0
    h2 ^= (ch + ((i + 1) * 31)) & 0xff
    h2 = Math.imul(h2, 0x85ebca6b) >>> 0
  }
  h1 ^= h1 >>> 16
  h1 = Math.imul(h1, 0x7feb352d) >>> 0
  h2 ^= h2 >>> 15
  h2 = Math.imul(h2, 0x846ca68b) >>> 0
  const hi = 10000 + (h1 % 90000)
  const lo = h2 % 100000
  return String(hi) + String(lo).padStart(5, "0")
}

export function deriveInitialVsCandidate(
  orderRef: string,
  displayId?: string | number | null,
  preferredVs?: string | number | null,
): string {
  const pick = (raw: string | number | null | undefined): string => {
    if (raw === undefined || raw === null) return ""
    const digits = String(raw).replace(/[^0-9]/g, "")
    if (!digits) return ""
    if (digits.length <= 10) {
      const stripped = digits.replace(/^0+/, "")
      return stripped ? digits : ""
    }
    return hashFullOrderIdTo10DigitVs(digits)
  }

  const fromPref = pick(preferredVs)
  if (fromPref) return fromPref

  const fromDisplay = pick(displayId)
  if (fromDisplay) return fromDisplay

  const fromRef = pick(orderRef)
  if (fromRef) return fromRef

  return hashFullOrderIdTo10DigitVs(orderRef)
}

export interface HistoricalVsFields {
  meta_vs?: unknown
  meta_vs_short?: unknown
  meta_payment_vs?: unknown
  variable_symbol?: unknown
  vs?: unknown
  payment_vs?: unknown
}

export function resolveHistoricalVsOrThrow(
  orderRef: string,
  fields: HistoricalVsFields | null | undefined,
): string | null {
  if (!fields || typeof fields !== "object") return null
  const rawCandidates = [
    fields.meta_vs,
    fields.meta_vs_short,
    fields.meta_payment_vs,
    fields.variable_symbol,
    fields.vs,
    fields.payment_vs,
  ]
  const uniqueValid: string[] = []
  for (const cand of rawCandidates) {
    const norm = normalizeValidVs(cand)
    if (norm && !uniqueValid.includes(norm)) {
      uniqueValid.push(norm)
    }
  }
  if (uniqueValid.length > 1) {
    throw new VsCollisionError(
      `Rozporná historická VS pole na objednávce ${orderRef} (${uniqueValid.join(" vs ")}) — nelze tiše sjednotit, předat účetní (3601).`,
      orderRef,
      uniqueValid.join(","),
    )
  }
  return uniqueValid.length === 1 ? uniqueValid[0] : null
}

export async function backfillLegacyOrdersToVsEvidence(pg: PgRawConnection): Promise<void> {
  try {
    await pg.raw(
      `WITH raw_legacy AS (
         SELECT
           o.id AS order_ref,
           o.display_id::text AS display_id,
           CASE WHEN BTRIM(COALESCE(o.metadata->>'variable_symbol', '')) ~ '^[0-9]{1,10}$'
                 AND BTRIM(COALESCE(o.metadata->>'variable_symbol', '')) ~ '[1-9]'
                THEN BTRIM(o.metadata->>'variable_symbol') END AS v_var_sym,
           CASE WHEN BTRIM(COALESCE(o.metadata->>'vs', '')) ~ '^[0-9]{1,10}$'
                 AND BTRIM(COALESCE(o.metadata->>'vs', '')) ~ '[1-9]'
                THEN BTRIM(o.metadata->>'vs') END AS v_vs,
           CASE WHEN BTRIM(COALESCE(o.metadata->>'payment_vs', '')) ~ '^[0-9]{1,10}$'
                 AND BTRIM(COALESCE(o.metadata->>'payment_vs', '')) ~ '[1-9]'
                THEN BTRIM(o.metadata->>'payment_vs') END AS v_pay_vs,
           CASE WHEN o.display_id IS NOT NULL
                 AND o.display_id::text ~ '^[0-9]{1,10}$'
                 AND o.display_id::text ~ '[1-9]'
                THEN o.display_id::text END AS v_disp
         FROM public."order" o
         WHERE o.deleted_at IS NULL
       ),
       legacy_candidates AS (
         SELECT
           order_ref,
           display_id,
           COALESCE(v_var_sym, v_vs, v_pay_vs, v_disp) AS legacy_vs
         FROM raw_legacy
         WHERE NOT (v_var_sym IS NOT NULL AND v_vs IS NOT NULL AND v_var_sym <> v_vs)
           AND NOT (v_var_sym IS NOT NULL AND v_pay_vs IS NOT NULL AND v_var_sym <> v_pay_vs)
           AND NOT (v_vs IS NOT NULL AND v_pay_vs IS NOT NULL AND v_vs <> v_pay_vs)
       ),
       unique_legacy AS (
         SELECT order_ref, display_id, legacy_vs
         FROM legacy_candidates
         WHERE legacy_vs IS NOT NULL
           AND legacy_vs IN (
             SELECT legacy_vs
             FROM legacy_candidates
             WHERE legacy_vs IS NOT NULL
             GROUP BY legacy_vs
             HAVING COUNT(*) = 1
           )
       )
       INSERT INTO public.polarita_vs_evidence (order_ref, vs, display_id)
       SELECT ul.order_ref, ul.legacy_vs, ul.display_id
       FROM unique_legacy ul
       WHERE NOT EXISTS (
         SELECT 1 FROM public.polarita_vs_evidence ve
         WHERE ve.order_ref = ul.order_ref OR ve.vs = ul.legacy_vs
       )
       ON CONFLICT DO NOTHING`,
    )
  } catch {
    // Non-Medusa synthetic test DB without public."order" can skip legacy backfill.
  }
}

export async function ensureVsEvidenceTable(pg: PgRawConnection): Promise<void> {
  if (!tableEnsuredPromise) {
    tableEnsuredPromise = pg
      .raw(
        `CREATE TABLE IF NOT EXISTS public.polarita_vs_evidence (
          order_ref TEXT PRIMARY KEY,
          vs TEXT NOT NULL UNIQUE CHECK (vs ~ '^[0-9]{1,10}$' AND vs ~ '[1-9]'),
          display_id TEXT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )`,
      )
      .then(() => backfillLegacyOrdersToVsEvidence(pg))
      .then(() => undefined)
      .catch((err) => {
        tableEnsuredPromise = null
        throw err
      })
  }
  await tableEnsuredPromise
}

async function syncOrderMetadataVs(
  pg: PgRawConnection,
  orderRef: string,
  vs: string,
): Promise<void> {
  try {
    await pg.raw(
      `UPDATE public."order"
       SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('variable_symbol', ?::text, 'vs', ?::text)
       WHERE id = ?::text
         AND NOT (
           NULLIF(BTRIM(COALESCE(metadata->>'variable_symbol', '')), '') IS NOT NULL
           AND NULLIF(BTRIM(COALESCE(metadata->>'vs', '')), '') IS NOT NULL
           AND BTRIM(metadata->>'variable_symbol') <> BTRIM(metadata->>'vs')
         )
         AND NOT (
           NULLIF(BTRIM(COALESCE(metadata->>'variable_symbol', '')), '') IS NOT NULL
           AND NULLIF(BTRIM(COALESCE(metadata->>'payment_vs', '')), '') IS NOT NULL
           AND BTRIM(metadata->>'variable_symbol') <> BTRIM(metadata->>'payment_vs')
         )
         AND NOT (
           NULLIF(BTRIM(COALESCE(metadata->>'vs', '')), '') IS NOT NULL
           AND NULLIF(BTRIM(COALESCE(metadata->>'payment_vs', '')), '') IS NOT NULL
           AND BTRIM(metadata->>'vs') <> BTRIM(metadata->>'payment_vs')
         )
         AND (
           metadata IS NULL
           OR COALESCE(metadata->>'variable_symbol', '') <> ?::text
           OR COALESCE(metadata->>'vs', '') <> ?::text
         )`,
      [vs, vs, orderRef, vs, vs],
    )
  } catch {
    // Non-Medusa synthetic order_ref (e.g. direct collision test) does not require a row in public."order".
  }
}

async function isVsClaimedByOtherOrder(
  pg: PgRawConnection,
  orderRef: string,
  candidate: string,
): Promise<boolean> {
  try {
    const claimed = await pg.raw(
      `SELECT id FROM public."order"
       WHERE deleted_at IS NULL
         AND id <> ?::text
         AND (
           NULLIF(BTRIM(COALESCE(metadata->>'variable_symbol', '')), '') = ?::text
           OR NULLIF(BTRIM(COALESCE(metadata->>'vs', '')), '') = ?::text
           OR NULLIF(BTRIM(COALESCE(metadata->>'payment_vs', '')), '') = ?::text
           OR (
             display_id IS NOT NULL
             AND display_id::text = ?::text
             AND COALESCE(
               NULLIF(BTRIM(COALESCE(metadata->>'variable_symbol', '')), ''),
               NULLIF(BTRIM(COALESCE(metadata->>'vs', '')), ''),
               NULLIF(BTRIM(COALESCE(metadata->>'payment_vs', '')), ''),
               display_id::text
             ) = ?::text
           )
         )
       LIMIT 1`,
      [orderRef, candidate, candidate, candidate, candidate, candidate],
    )
    return claimed.rows.length > 0
  } catch {
    return false
  }
}

export async function allocateAuthoritativeVs(
  pg: PgRawConnection,
  input: AllocateVsInput,
): Promise<AllocateVsResult> {
  const ref = String(input.orderRef || "").trim()
  if (!ref || ref.length > 128) {
    throw new Error("Neplatný identifikátor objednávky (order_id).")
  }
  const displayIdStr =
    input.displayId !== undefined && input.displayId !== null && String(input.displayId).trim() !== ""
      ? String(input.displayId).trim().slice(0, 64)
      : null

  await ensureVsEvidenceTable(pg)

  // Always inspect public."order" FIRST for BOTH historical metadata formats (variable_symbol, vs, payment_vs)
  // so conflicting VS fields inside one order ALWAYS raise VsCollisionError and NEVER get silently unified!
  let effectiveDisplayId = displayIdStr
  let historicalVs: string | null = null
  let orderMetaRowFound = false
  try {
    const orderRow = await pg.raw(
      `SELECT
         display_id,
         metadata->>'variable_symbol' AS meta_vs,
         metadata->>'vs' AS meta_vs_short,
         metadata->>'payment_vs' AS meta_payment_vs
       FROM public."order"
       WHERE id = ?::text AND deleted_at IS NULL
       LIMIT 1`,
      [ref],
    )
    if (orderRow.rows.length > 0) {
      orderMetaRowFound = true
      const r = orderRow.rows[0]
      if (!effectiveDisplayId && r.display_id !== undefined && r.display_id !== null) {
        effectiveDisplayId = String(r.display_id)
      }
      historicalVs = resolveHistoricalVsOrThrow(ref, {
        meta_vs: r.meta_vs,
        meta_vs_short: r.meta_vs_short,
        meta_payment_vs: r.meta_payment_vs,
      })
    }
  } catch (err) {
    if (err instanceof VsCollisionError) {
      throw err
    }
    // Ignore if public."order" lookup is unavailable in synthetic DB.
  }

  const existing = await pg.raw(
    "SELECT vs, display_id FROM public.polarita_vs_evidence WHERE order_ref = ?::text LIMIT 1",
    [ref],
  )
  if (existing.rows.length > 0 && typeof existing.rows[0].vs === "string") {
    const existingVs = existing.rows[0].vs
    if (orderMetaRowFound && historicalVs && historicalVs !== existingVs) {
      throw new VsCollisionError(
        `Rozpor mezi evidovaným VS (${existingVs}) a historickým VS v metadata (${historicalVs}) u objednávky ${ref} — předat účetní (3601).`,
        ref,
        `${existingVs},${historicalVs}`,
      )
    }
    await syncOrderMetadataVs(pg, ref, existingVs)
    return {
      order_ref: ref,
      display_id:
        effectiveDisplayId ||
        (typeof existing.rows[0].display_id === "string" ? existing.rows[0].display_id : null),
      variable_symbol: existingVs,
      vs: existingVs,
      authoritative: true,
      source: "server_db",
      created: false,
    }
  }

  const tryInsert = async (candidate: string, allowClaimedCheck: boolean): Promise<string | null> => {
    if (allowClaimedCheck && (await isVsClaimedByOtherOrder(pg, ref, candidate))) {
      return null
    }
    const inserted = await pg.raw(
      `INSERT INTO public.polarita_vs_evidence (order_ref, vs, display_id)
       VALUES (?::text, ?::text, ?::text)
       ON CONFLICT DO NOTHING
       RETURNING vs`,
      [ref, candidate, effectiveDisplayId],
    )
    if (inserted.rows.length > 0 && typeof inserted.rows[0].vs === "string") {
      return inserted.rows[0].vs
    }
    const raced = await pg.raw(
      "SELECT vs FROM public.polarita_vs_evidence WHERE order_ref = ?::text LIMIT 1",
      [ref],
    )
    if (raced.rows.length > 0 && typeof raced.rows[0].vs === "string") {
      return raced.rows[0].vs
    }
    return null
  }

  // If this existing order ALREADY has a communicated historical VS in metadata, preserve it strictly.
  if (historicalVs) {
    const claimedElsewhere = await isVsClaimedByOtherOrder(pg, ref, historicalVs)
    if (claimedElsewhere) {
      throw new VsCollisionError(
        `Kolize historického VS ${historicalVs} u objednávky ${ref} — předat k ručnímu dořešení účetní (3601).`,
        ref,
        historicalVs,
      )
    }
    const preserved = await tryInsert(historicalVs, false)
    if (preserved) {
      await syncOrderMetadataVs(pg, ref, preserved)
      return {
        order_ref: ref,
        display_id: effectiveDisplayId,
        variable_symbol: preserved,
        vs: preserved,
        authoritative: true,
        source: "server_db",
        created: true,
        preserved_historical: true,
      }
    }
    throw new VsCollisionError(
      `Historický VS ${historicalVs} pro objednávku ${ref} je již obsazen jinou objednávkou — předat účetní (3601).`,
      ref,
      historicalVs,
    )
  }

  const initialCandidate = deriveInitialVsCandidate(ref, effectiveDisplayId, input.preferredVs)

  const firstWin = await tryInsert(initialCandidate, true)
  if (firstWin) {
    await syncOrderMetadataVs(pg, ref, firstWin)
    return {
      order_ref: ref,
      display_id: effectiveDisplayId,
      variable_symbol: firstWin,
      vs: firstWin,
      authoritative: true,
      source: "server_db",
      created: true,
    }
  }

  for (let salt = 1; salt <= 10000; salt += 1) {
    const saltedCandidate = hashFullOrderIdTo10DigitVs(`${ref}#${salt}`)
    const won = await tryInsert(saltedCandidate, true)
    if (won) {
      await syncOrderMetadataVs(pg, ref, won)
      return {
        order_ref: ref,
        display_id: effectiveDisplayId,
        variable_symbol: won,
        vs: won,
        authoritative: true,
        source: "server_db",
        created: true,
      }
    }
  }

  throw new Error(`Nepodařilo se alokovat jedinečný VS pro objednávku ${ref}.`)
}

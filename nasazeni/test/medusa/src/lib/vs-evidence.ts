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
}

let tableEnsuredPromise: Promise<void> | null = null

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

  const existing = await pg.raw(
    "SELECT vs, display_id FROM public.polarita_vs_evidence WHERE order_ref = ?::text LIMIT 1",
    [ref],
  )
  if (existing.rows.length > 0 && typeof existing.rows[0].vs === "string") {
    const existingVs = existing.rows[0].vs
    await syncOrderMetadataVs(pg, ref, existingVs)
    return {
      order_ref: ref,
      display_id:
        displayIdStr ||
        (typeof existing.rows[0].display_id === "string" ? existing.rows[0].display_id : null),
      variable_symbol: existingVs,
      vs: existingVs,
      authoritative: true,
      source: "server_db",
      created: false,
    }
  }

  let effectiveDisplayId = displayIdStr
  if (!effectiveDisplayId) {
    try {
      const orderRow = await pg.raw(
        `SELECT display_id, metadata->>'variable_symbol' AS meta_vs, metadata->>'vs' AS meta_vs_short
         FROM public."order" WHERE id = ?::text LIMIT 1`,
        [ref],
      )
      if (orderRow.rows.length > 0) {
        const r = orderRow.rows[0]
        if (r.display_id !== undefined && r.display_id !== null) {
          effectiveDisplayId = String(r.display_id)
        }
      }
    } catch {
      // Ignore if public."order" lookup is unavailable.
    }
  }

  const initialCandidate = deriveInitialVsCandidate(ref, effectiveDisplayId, input.preferredVs)

  const tryInsert = async (candidate: string): Promise<string | null> => {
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

  const firstWin = await tryInsert(initialCandidate)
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
    const won = await tryInsert(saltedCandidate)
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

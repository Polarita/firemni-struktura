import type { MedusaRequest, MedusaResponse } from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import {
  allocateAuthoritativeVs,
  resolveHistoricalVsOrThrow,
  VsCollisionError,
  type PgRawConnection,
} from "../../../lib/vs-evidence"

function isSafeOrderRef(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.trim().length >= 1 &&
    value.trim().length <= 128 &&
    /^[A-Za-z0-9_.:-]+$/.test(value.trim())
  )
}

async function handleAllocate(
  req: MedusaRequest,
  res: MedusaResponse,
  rawOrderId: unknown,
): Promise<void> {
  if (!isSafeOrderRef(rawOrderId)) {
    res.status(400).json({ message: "Chybí nebo je neplatný parametr order_id." })
    return
  }
  const orderId = rawOrderId.trim()
  const pg = req.scope.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
  try {
    // Bezpečnostní pojistka: alokace/vrácení VS je povolena výhradně pro existující objednávku
    // v public."order"; klientské preferred_vs ani display_id se nikdy nedůvěřují (ochrana proti
    // VS squattingu a plnění DB přes neexistující order_id).
    const existingOrder = await pg.raw(
      `SELECT
         id,
         display_id,
         metadata->>'variable_symbol' AS meta_vs,
         metadata->>'vs' AS meta_vs_short,
         metadata->>'payment_vs' AS meta_payment_vs
       FROM public."order"
       WHERE id = ?::text AND deleted_at IS NULL
       LIMIT 1`,
      [orderId],
    )
    if (existingOrder.rows.length === 0) {
      res.status(404).json({
        message: "Objednávka nebyla nalezena.",
        order_id: orderId,
        authoritative: false,
      })
      return
    }
    const row = existingOrder.rows[0]
    const serverDisplayId =
      row.display_id !== undefined && row.display_id !== null ? String(row.display_id) : null
    const serverHistoricalVs = resolveHistoricalVsOrThrow(orderId, {
      meta_vs: row.meta_vs,
      meta_vs_short: row.meta_vs_short,
      meta_payment_vs: row.meta_payment_vs,
    })

    const allocated = await allocateAuthoritativeVs(pg, {
      orderRef: orderId,
      displayId: serverDisplayId,
      preferredVs: serverHistoricalVs,
    })
    res.json({
      order_id: allocated.order_ref,
      display_id: allocated.display_id,
      variable_symbol: allocated.variable_symbol,
      vs: allocated.vs,
      authoritative: true,
      source: allocated.source,
      preserved_historical: Boolean(allocated.preserved_historical),
    })
  } catch (err) {
    if (err instanceof VsCollisionError) {
      res.status(409).json({
        message: err.message,
        code: err.code,
        order_id: err.orderRef,
        vs: err.vs,
        manual_review_required: true,
        target_agent_id: "3601",
      })
      return
    }
    throw err
  }
}

export async function GET(req: MedusaRequest, res: MedusaResponse) {
  const q = (req.query || {}) as Record<string, unknown>
  await handleAllocate(req, res, q.order_id)
}

export async function POST(req: MedusaRequest, res: MedusaResponse) {
  const b = (req.body || {}) as Record<string, unknown>
  await handleAllocate(req, res, b.order_id)
}

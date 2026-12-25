import type { MedusaRequest, MedusaResponse } from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import { allocateAuthoritativeVs, type PgRawConnection } from "../../../../lib/vs-evidence"

const COMGATE_INTERNAL_URL =
  process.env.POLARITA_COMGATE_INTERNAL_URL || "http://10.239.32.1:18226/internal/comgate/create"

function isSafeOrderRef(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.trim().length >= 1 &&
    value.trim().length <= 128 &&
    /^[A-Za-z0-9_.:-]+$/.test(value.trim())
  )
}

export async function POST(req: MedusaRequest, res: MedusaResponse) {
  const body = (req.body || {}) as Record<string, unknown>
  const rawOrderId = body.order_id
  if (!isSafeOrderRef(rawOrderId)) {
    res.status(400).json({ ok: false, message: "Chybí nebo je neplatný parametr order_id." })
    return
  }
  const orderId = rawOrderId.trim()

  const pg = req.scope.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
  const orderRes = await pg.raw(
    `SELECT
       id,
       display_id,
       status::text AS order_status,
       canceled_at::text AS canceled_at,
       currency_code,
       metadata->>'payment_status' AS payment_status,
       metadata->>'variable_symbol' AS meta_vs,
       metadata->>'vs' AS meta_vs_short,
       metadata->>'payment_vs' AS meta_payment_vs
     FROM public."order"
     WHERE id = ?::text AND deleted_at IS NULL
     LIMIT 1`,
    [orderId],
  )
  if (orderRes.rows.length === 0) {
    res.status(404).json({ ok: false, message: "Objednávka nebyla nalezena.", order_id: orderId })
    return
  }

  const row = orderRes.rows[0]
  const orderStatus = String(row.order_status || "").trim().toLowerCase()
  const paymentStatus = String(row.payment_status || "").trim().toLowerCase()
  if (
    ["canceled", "cancelled", "completed", "archived"].includes(orderStatus) ||
    Boolean(row.canceled_at)
  ) {
    res.status(409).json({
      ok: false,
      status: "ORDER_NOT_PAYABLE",
      message: "Zrušenou nebo uzavřenou objednávku nelze uhradit.",
      order_id: orderId,
    })
    return
  }
  if (["captured", "paid", "refunded"].includes(paymentStatus)) {
    res.status(409).json({
      ok: false,
      status: "ORDER_ALREADY_PAID",
      message: "Objednávka je již uhrazena nebo refundována.",
      order_id: orderId,
    })
    return
  }

  const itemRes = await pg.raw(
    `SELECT
       oi.quantity,
       COALESCE(oi.unit_price, oli.unit_price, 0) AS unit_price
     FROM public.order_item oi
     JOIN public.order_line_item oli ON oli.id = oi.item_id
     WHERE oi.order_id = ?::text AND oi.deleted_at IS NULL AND oli.deleted_at IS NULL`,
    [orderId],
  )
  let totalMajor = 0
  for (const r of itemRes.rows) {
    totalMajor += Number(r.quantity || 0) * Number(r.unit_price || 0)
  }
  if (!Number.isFinite(totalMajor) || totalMajor <= 0) {
    res.status(400).json({ ok: false, message: "Objednávka má nulovou nebo neplatnou částku." })
    return
  }

  const rawPref = row.meta_vs ?? row.meta_vs_short ?? row.meta_payment_vs
  const preferredVs = typeof rawPref === "string" || typeof rawPref === "number" ? rawPref : null
  const vsAlloc = await allocateAuthoritativeVs(pg, {
    orderRef: orderId,
    displayId: row.display_id !== undefined && row.display_id !== null ? String(row.display_id) : null,
    preferredVs,
  })

  try {
    const upstream = await fetch(COMGATE_INTERNAL_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ order_id: orderId }),
      signal: AbortSignal.timeout(15_000),
    })
    const data = (await upstream.json().catch(() => ({}))) as Record<string, unknown>
    res.status(upstream.status).json({
      ...data,
      order_id: orderId,
      vs: data.vs || vsAlloc.vs,
    })
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(503).json({
      ok: false,
      status: "GATEWAY_UNAVAILABLE",
      fallback: "bank_transfer_qr",
      order_id: orderId,
      vs: vsAlloc.vs,
      error: msg,
    })
  }
}

import type { MedusaRequest, MedusaResponse } from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import { allocateAuthoritativeVs, type PgRawConnection } from "../../../lib/vs-evidence"

function isSafeOrderRef(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.trim().length >= 1 &&
    value.trim().length <= 128 &&
    /^[A-Za-z0-9_.:-]+$/.test(value.trim())
  )
}

function normalizeOptionalParam(value: unknown): string | null {
  if (value === undefined || value === null) return null
  const str = String(value).trim()
  if (!str || str.length > 64) return null
  return str
}

async function handleAllocate(
  req: MedusaRequest,
  res: MedusaResponse,
  rawOrderId: unknown,
  rawDisplayId: unknown,
  rawPreferredVs: unknown,
): Promise<void> {
  if (!isSafeOrderRef(rawOrderId)) {
    res.status(400).json({ message: "Chybí nebo je neplatný parametr order_id." })
    return
  }
  const pg = req.scope.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
  const allocated = await allocateAuthoritativeVs(pg, {
    orderRef: rawOrderId.trim(),
    displayId: normalizeOptionalParam(rawDisplayId),
    preferredVs: normalizeOptionalParam(rawPreferredVs),
  })
  res.json({
    order_id: allocated.order_ref,
    display_id: allocated.display_id,
    variable_symbol: allocated.variable_symbol,
    vs: allocated.vs,
    authoritative: true,
    source: allocated.source,
  })
}

export async function GET(req: MedusaRequest, res: MedusaResponse) {
  const q = (req.query || {}) as Record<string, unknown>
  await handleAllocate(req, res, q.order_id, q.display_id, q.preferred_vs)
}

export async function POST(req: MedusaRequest, res: MedusaResponse) {
  const b = (req.body || {}) as Record<string, unknown>
  await handleAllocate(req, res, b.order_id, b.display_id, b.preferred_vs)
}

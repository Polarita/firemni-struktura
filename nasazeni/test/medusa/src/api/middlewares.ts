import {
  defineMiddlewares,
  type MedusaNextFunction,
  type MedusaRequest,
  type MedusaResponse,
} from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import {
  allocateAuthoritativeVs,
  normalizeValidVs,
  type PgRawConnection,
} from "../lib/vs-evidence"

async function ensureOrderAuthoritativeVsMiddleware(
  req: MedusaRequest,
  _res: MedusaResponse,
  next: MedusaNextFunction,
) {
  try {
    const orderId = typeof req.params?.id === "string" ? req.params.id.trim() : ""
    if (orderId && orderId.length <= 128 && /^[A-Za-z0-9_.:-]+$/.test(orderId)) {
      const pg = req.scope.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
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
      if (existingOrder.rows.length > 0) {
        const row = existingOrder.rows[0]
        const historicalVs =
          normalizeValidVs(row.meta_vs) ||
          normalizeValidVs(row.meta_vs_short) ||
          normalizeValidVs(row.meta_payment_vs)
        await allocateAuthoritativeVs(pg, {
          orderRef: orderId,
          displayId: row.display_id !== undefined && row.display_id !== null ? String(row.display_id) : null,
          preferredVs: historicalVs,
        })
      }
    }
  } catch {
    // Never block order lookup or overwrite conflicting historical metadata; /store/polarita-vs and accounting handle collisions.
  }
  next()
}

export default defineMiddlewares({
  routes: [
    {
      matcher: "/store/orders/:id",
      method: "GET",
      middlewares: [ensureOrderAuthoritativeVsMiddleware],
    },
  ],
})

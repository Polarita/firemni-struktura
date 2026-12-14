import {
  defineMiddlewares,
  type MedusaNextFunction,
  type MedusaRequest,
  type MedusaResponse,
} from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import { allocateAuthoritativeVs, type PgRawConnection } from "../lib/vs-evidence"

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
        `SELECT id, display_id, metadata->>'variable_symbol' AS meta_vs
         FROM public."order" WHERE id = ?::text LIMIT 1`,
        [orderId],
      )
      if (existingOrder.rows.length > 0) {
        const row = existingOrder.rows[0]
        const metaVs = typeof row.meta_vs === "string" ? row.meta_vs.trim() : ""
        if (!/^[0-9]{1,10}$/.test(metaVs)) {
          await allocateAuthoritativeVs(pg, {
            orderRef: orderId,
            displayId: row.display_id !== undefined && row.display_id !== null ? String(row.display_id) : null,
          })
        }
      }
    }
  } catch {
    // Never block order lookup on transient metadata sync error; /store/polarita-vs remains available.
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

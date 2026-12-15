import {
  defineMiddlewares,
  type MedusaNextFunction,
  type MedusaRequest,
  type MedusaResponse,
} from "@medusajs/framework/http"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import {
  allocateAuthoritativeVs,
  resolveHistoricalVsOrThrow,
  VsCollisionError,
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
        const historicalVs = resolveHistoricalVsOrThrow(orderId, {
          meta_vs: row.meta_vs,
          meta_vs_short: row.meta_vs_short,
          meta_payment_vs: row.meta_payment_vs,
        })
        await allocateAuthoritativeVs(pg, {
          orderRef: orderId,
          displayId: row.display_id !== undefined && row.display_id !== null ? String(row.display_id) : null,
          preferredVs: historicalVs,
        })
      }
    }
  } catch (err) {
    if (err instanceof VsCollisionError) {
      // Kolize historického VS nebo rozpor dvou VS polí v metadata: nikdy tiše nesjednocuj ani nepřepisuj metadata;
      // /store/polarita-vs vrátí HTTP 409 (target_agent_id=3601) a klient zablokuje QR.
      next()
      return
    }
    // Never block order lookup on transient metadata sync issues; /store/polarita-vs enforces fail-closed server confirmation.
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

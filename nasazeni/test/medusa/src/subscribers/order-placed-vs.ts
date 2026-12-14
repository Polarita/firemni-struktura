import type { SubscriberArgs, SubscriberConfig } from "@medusajs/framework"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import { allocateAuthoritativeVs, type PgRawConnection } from "../lib/vs-evidence"

export default async function orderPlacedVsHandler({
  event: { data },
  container,
}: SubscriberArgs<{ id: string }>) {
  const orderId = data && typeof data.id === "string" ? data.id.trim() : ""
  if (!orderId) return
  try {
    const pg = container.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
    await allocateAuthoritativeVs(pg, { orderRef: orderId })
  } catch {
    // Middleware on /store/orders/:id and /store/polarita-vs will ensure allocation on first read.
  }
}

export const config: SubscriberConfig = {
  event: "order.placed",
}

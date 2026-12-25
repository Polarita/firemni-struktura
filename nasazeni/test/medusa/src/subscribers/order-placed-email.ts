import type { SubscriberArgs, SubscriberConfig } from "@medusajs/framework"
import { ContainerRegistrationKeys } from "@medusajs/framework/utils"
import { sendViaPolaritaRelay } from "../lib/smtp-client"
import { allocateAuthoritativeVs, type PgRawConnection } from "../lib/vs-evidence"

export default async function orderPlacedEmailHandler({
  event: { data },
  container,
}: SubscriberArgs<{ id: string }>) {
  const orderId = data && typeof data.id === "string" ? data.id.trim() : ""
  if (!orderId) return

  const pg = container.resolve(ContainerRegistrationKeys.PG_CONNECTION) as PgRawConnection
  let locked = false
  try {
    const orderRes = await pg.raw(
      `SELECT id, display_id, email, currency_code, metadata
       FROM public."order"
       WHERE id = ?::text AND deleted_at IS NULL
       LIMIT 1`,
      [orderId],
    )
    if (orderRes.rows.length === 0) return
    const order = orderRes.rows[0]
    const recipient = typeof order.email === "string" ? order.email.trim().toLowerCase() : ""
    if (!recipient || !recipient.includes("@")) return

    const claimRes = await pg.raw(
      `UPDATE public."order"
       SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"confirmation_email_sending": true}'::jsonb
       WHERE id = ?::text
         AND deleted_at IS NULL
         AND COALESCE(metadata->>'confirmation_email_sent_at', '') = ''
         AND COALESCE(metadata->>'confirmation_email_sending', 'false') <> 'true'
       RETURNING id`,
      [orderId],
    )
    if (claimRes.rows.length === 0) return
    locked = true

    const meta = (order.metadata && typeof order.metadata === "object"
      ? order.metadata
      : {}) as Record<string, unknown>

    const rawPref = meta.variable_symbol ?? meta.vs ?? meta.payment_vs
    const preferredVs = typeof rawPref === "string" || typeof rawPref === "number" ? rawPref : null

    const vsAlloc = await allocateAuthoritativeVs(pg, {
      orderRef: orderId,
      displayId: order.display_id !== undefined && order.display_id !== null ? String(order.display_id) : null,
      preferredVs,
    })

    const itemRes = await pg.raw(
      `SELECT
         oli.title,
         oi.quantity,
         COALESCE(oi.unit_price, oli.unit_price, 0) AS unit_price
       FROM public.order_item oi
       JOIN public.order_line_item oli ON oli.id = oi.item_id
       WHERE oi.order_id = ?::text
         AND oi.deleted_at IS NULL
         AND oli.deleted_at IS NULL
       ORDER BY oli.created_at ASC`,
      [orderId],
    )

    let total = 0
    const itemLines: string[] = []
    for (const row of itemRes.rows) {
      const title = String(row.title || "Položka")
      const qty = Number(row.quantity || 1)
      const unitPrice = Number(row.unit_price || 0)
      const lineTotal = qty * unitPrice
      total += lineTotal
      itemLines.push(`- ${title} (${qty} ks): ${lineTotal.toFixed(2)}`)
    }

    const currency = String(order.currency_code || "czk").toUpperCase()
    const orderNumber = order.display_id !== undefined && order.display_id !== null ? String(order.display_id) : orderId
    const bodyText = [
      "Dobrý den,",
      "",
      `děkujeme za Vaši objednávku č. ${orderNumber} v e-shopu Polarita s.r.o.`,
      "",
      "Přehled objednávky:",
      ...(itemLines.length > 0 ? itemLines : ["- Položky objednávky dle detailu v e-shopu"]),
      `Celkem: ${total.toFixed(2)} ${currency}`,
      "",
      "Platební údaje pro bankovní převod / QR platbu:",
      "- Účet (Česká spořitelna): 6359094389/0800",
      "- IBAN: CZ5508000000006359094389",
      `- Variabilní symbol: ${vsAlloc.vs}`,
      "",
      "Po připsání platby Vám zašleme daňový doklad (u kurzů Akademie také přístupové údaje do Moodle).",
      "",
      "S pozdravem",
      "Polarita s.r.o.",
      "info@polarita.cz | +420 217 217 314 | https://www.polarita.cz",
    ].join("\n")

    const delivered = await sendViaPolaritaRelay({
      to: recipient,
      from: "info@polarita.cz",
      replyTo: "info@polarita.cz",
      subject: `Potvrzení objednávky č. ${orderNumber} (VS ${vsAlloc.vs}) · Polarita s.r.o.`,
      text: bodyText,
    })

    await pg.raw(
      `UPDATE public."order"
       SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'confirmation_email_sending') ||
         jsonb_build_object(
           'confirmation_email_sent_at', ?::text,
           'confirmation_email_message_id', ?::text
         )
       WHERE id = ?::text AND deleted_at IS NULL`,
      [new Date().toISOString(), delivered.messageId, orderId],
    )
    locked = false
  } catch (err) {
    if (locked) {
      try {
        await pg.raw(
          `UPDATE public."order"
           SET metadata = COALESCE(metadata, '{}'::jsonb) - 'confirmation_email_sending'
           WHERE id = ?::text AND deleted_at IS NULL`,
          [orderId],
        )
      } catch {
        // ignore unlock failure
      }
    }
    const domain = orderId ? `order=${orderId}` : "unknown"
    const msg = err instanceof Error ? err.message : String(err)
    console.error(`[polarita-medusa] SMTP confirmation failed (${domain}): ${msg}`)
  }
}

export const config: SubscriberConfig = {
  event: "order.placed",
}

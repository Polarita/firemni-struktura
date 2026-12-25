import crypto from "node:crypto"
import net from "node:net"

export interface RelayMailOptions {
  to: string
  subject: string
  text: string
  from?: string
  replyTo?: string
  host?: string
  port?: number
  timeoutMs?: number
}

export interface RelayMailResult {
  ok: true
  code: number
  message: string
  messageId: string
}

export class SmtpRelayDeliveryError extends Error {
  readonly code: number | null

  constructor(message: string, code: number | null = null) {
    super(message)
    this.name = "SmtpRelayDeliveryError"
    this.code = code
  }
}

const DEFAULT_RELAY_HOST = process.env.POLARITA_SMTP_RELAY_HOST || "10.239.32.1"
const DEFAULT_RELAY_PORT = Number(process.env.POLARITA_SMTP_RELAY_PORT || "18225")
const DEFAULT_TIMEOUT_MS = 15_000
const EMAIL_RE = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$/i
const CTRL_RE = /[\x00-\x1f\x7f]/

function assertSafeSingleLine(value: string, fieldName: string): string {
  const clean = String(value || "").trim()
  if (!clean || CTRL_RE.test(clean)) {
    throw new SmtpRelayDeliveryError(`Neplatná jednořádková hodnota pole ${fieldName}.`)
  }
  return clean
}

function validateEmail(raw: string, fieldName: string): string {
  const clean = assertSafeSingleLine(raw, fieldName).toLowerCase()
  if (!EMAIL_RE.test(clean)) {
    throw new SmtpRelayDeliveryError(`Neplatná e-mailová adresa (${fieldName}).`)
  }
  return clean
}

function encodeHeaderUtf8B(value: string): string {
  if (/^[\x20-\x7e]*$/.test(value)) {
    return value
  }
  return `=?UTF-8?B?${Buffer.from(value, "utf8").toString("base64")}?=`
}

function dotStuffBody(text: string): string {
  const normalized = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n")
  const b64 = Buffer.from(normalized, "utf8").toString("base64")
  const wrapped = b64.replace(/.{1,76}/g, (chunk) => `${chunk}\r\n`)
  return wrapped
    .split("\r\n")
    .filter((line, idx, arr) => idx < arr.length - 1 || line.length > 0)
    .map((line) => (line.startsWith(".") ? `.${line}` : line))
    .join("\r\n")
}

interface SmtpResponse {
  code: number
  text: string
}

export async function sendViaPolaritaRelay(opts: RelayMailOptions): Promise<RelayMailResult> {
  const to = validateEmail(opts.to, "to")
  const from = validateEmail(opts.from || "info@polarita.cz", "from")
  const replyTo = opts.replyTo ? validateEmail(opts.replyTo, "replyTo") : from
  const subject = assertSafeSingleLine(opts.subject, "subject")
  const text = String(opts.text || "").trim()
  if (!text) {
    throw new SmtpRelayDeliveryError("Tělo e-mailu nesmí být prázdné.")
  }

  const host = (opts.host || DEFAULT_RELAY_HOST).trim()
  const port = Number(opts.port || DEFAULT_RELAY_PORT)
  const timeoutMs = Number(opts.timeoutMs || DEFAULT_TIMEOUT_MS)
  const msgId = `<${Date.now()}.${crypto.randomBytes(8).toString("hex")}@polarita.cz>`

  const payload = [
    `From: Polarita E-shop <${from}>`,
    `To: ${to}`,
    `Reply-To: ${replyTo}`,
    `Subject: ${encodeHeaderUtf8B(subject)}`,
    `Date: ${new Date().toUTCString()}`,
    `Message-ID: ${msgId}`,
    "MIME-Version: 1.0",
    "Content-Type: text/plain; charset=utf-8",
    "Content-Transfer-Encoding: base64",
    "",
    dotStuffBody(text),
    ".",
  ].join("\r\n")

  return new Promise<RelayMailResult>((resolve, reject) => {
    const socket = net.createConnection({ host, port })
    socket.setTimeout(timeoutMs)
    let buffer = ""
    let closed = false
    const waiters: Array<{ resolve: (r: SmtpResponse) => void; reject: (e: Error) => void }> = []
    let multilineCode: number | null = null
    let multilineLines: string[] = []

    const failAll = (err: Error) => {
      if (closed) return
      closed = true
      try {
        socket.destroy()
      } catch {
        // ignore
      }
      while (waiters.length > 0) {
        waiters.shift()!.reject(err)
      }
    }

    socket.on("timeout", () => failAll(new SmtpRelayDeliveryError("Časový limit SMTP relaye vypršel.")))
    socket.on("error", (err) => failAll(new SmtpRelayDeliveryError(`Chyba spojení se SMTP relayem: ${err.message}`)))
    socket.on("close", () => {
      if (!closed) {
        failAll(new SmtpRelayDeliveryError("SMTP relay neočekávaně uzavřel spojení."))
      }
    })

    socket.on("data", (chunk: Buffer) => {
      buffer += chunk.toString("utf8")
      let nl = buffer.indexOf("\n")
      while (nl >= 0) {
        const rawLine = buffer.slice(0, nl).replace(/\r$/, "")
        buffer = buffer.slice(nl + 1)
        const m = /^(\d{3})([ -])(.*)$/.exec(rawLine)
        if (!m) {
          nl = buffer.indexOf("\n")
          continue
        }
        const code = Number(m[1])
        const sep = m[2]
        const msg = m[3] || ""
        if (sep === "-") {
          multilineCode = code
          multilineLines.push(msg)
        } else {
          const finalCode = multilineCode ?? code
          multilineLines.push(msg)
          const fullText = multilineLines.join(" | ")
          multilineCode = null
          multilineLines = []
          const w = waiters.shift()
          if (w) {
            w.resolve({ code: finalCode, text: fullText })
          }
        }
        nl = buffer.indexOf("\n")
      }
    })

    const nextReply = (): Promise<SmtpResponse> =>
      new Promise<SmtpResponse>((res, rej) => {
        if (closed) {
          rej(new SmtpRelayDeliveryError("Spojení již bylo uzavřeno."))
          return
        }
        waiters.push({ resolve: res, reject: rej })
      })

    const sendCommand = async (cmdLine: string, expectedMin: number, expectedMax: number): Promise<SmtpResponse> => {
      const p = nextReply()
      socket.write(`${cmdLine}\r\n`)
      const resp = await p
      if (resp.code < expectedMin || resp.code > expectedMax) {
        throw new SmtpRelayDeliveryError(`SMTP relay odmítl příkaz (${resp.code}): ${resp.text}`, resp.code)
      }
      return resp
    }

    void (async () => {
      try {
        const banner = await nextReply()
        if (banner.code !== 220) {
          throw new SmtpRelayDeliveryError(`Neplatná úvodní odpověď relaye: ${banner.code}`, banner.code)
        }
        await sendCommand("EHLO medusa-test.polarita.test", 250, 250)
        await sendCommand(`MAIL FROM:<${from}>`, 250, 250)
        await sendCommand(`RCPT TO:<${to}>`, 250, 251)
        await sendCommand("DATA", 354, 354)
        const dataResp = await sendCommand(payload, 250, 250)
        try {
          await sendCommand("QUIT", 200, 299)
        } catch {
          // ignore QUIT disconnect errors after 250 OK
        }
        closed = true
        socket.end()
        resolve({
          ok: true,
          code: dataResp.code,
          message: dataResp.text,
          messageId: msgId,
        })
      } catch (err) {
        const e = err instanceof Error ? err : new SmtpRelayDeliveryError(String(err))
        failAll(e)
        reject(e)
      }
    })()
  })
}

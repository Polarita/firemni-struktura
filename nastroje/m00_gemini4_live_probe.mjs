#!/usr/bin/env node
/**
 * M-00 Technická zkouška `gemini-4-live` a `gemini-4-live-translate` (Polarita s.r.o.)
 *
 * Ověřuje na živém BidiGenerateContent WebSocket API (Node 24 built-in WebSocket):
 *   1. Dostupnost modelů `gemini-4-live` / `gemini-4-live-translate` v katalogu API
 *   2. ZDR režim (bez `sessionResumption`)
 *   3. České elektro & revizní věty (IČO, SVJ, kV, mΩ, TN-S, RCD, RH-2026-0417, POL-2026-00142)
 *      včetně reálného audio loopbacku (24 kHz -> 16 kHz HD Voice a 8 kHz PSTN simulace)
 *   4. Chování po tiché odpovědi nástroje (`ToolResponse` se `scheduling: "SILENT"` a `"WHEN_IDLE"`)
 *
 * Bezpečnost: Nikdy nezapisuje ani netiskne API klíč ani přístupový token.
 */

import fs from "node:fs";
import path from "node:path";

const args = process.argv.slice(2);
let BACKEND = "dev_api_paid";
let OUT_FILE = "";
for (let i = 0; i < args.length; i++) {
  const arg = args[i];
  if (arg === "--backend") {
    if (!args[i + 1] || args[i + 1].startsWith("--")) {
      console.error("ERROR: --backend requires a value (dev_api_paid | vertex_eu).");
      process.exit(2);
    }
    BACKEND = args[++i];
  } else if (arg.startsWith("--backend=")) {
    BACKEND = arg.slice("--backend=".length);
  } else if (!arg.startsWith("-") && !OUT_FILE) {
    OUT_FILE = arg;
  } else {
    console.error(`ERROR: Unknown argument: ${arg}`);
    process.exit(2);
  }
}
if (!OUT_FILE) {
  OUT_FILE = path.join(process.cwd(), "m00_live_probe_report.json");
}
if (BACKEND !== "dev_api_paid" && BACKEND !== "vertex_eu") {
  console.error(`ERROR: Unsupported --backend '${BACKEND}'. Allowed: dev_api_paid, vertex_eu.`);
  process.exit(2);
}

const API_KEY = process.env.GEMINI_API_KEY || "";
const VERTEX_PROJECT_ID = (process.env.VERTEX_PROJECT_ID || "").trim();
const VERTEX_ACCESS_TOKEN = (process.env.VERTEX_ACCESS_TOKEN || "").trim();

const BASE_HTTP = "https://generativelanguage.googleapis.com/v1beta";
const BASE_WS =
  "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent";
const VERTEX_EU_WS =
  "wss://aiplatform.eu.rep.googleapis.com/ws/google.cloud.aiplatform.v1.LlmBidiService/BidiGenerateContent";

if (BACKEND === "vertex_eu") {
  if (!VERTEX_PROJECT_ID || !VERTEX_ACCESS_TOKEN) {
    console.error("ERROR: VERTEX_PROJECT_ID and VERTEX_ACCESS_TOKEN must be set for --backend vertex_eu.");
    process.exit(2);
  }
} else if (!API_KEY) {
  console.error("ERROR: GEMINI_API_KEY is not set in environment.");
  process.exit(2);
}

function modelResource(shortModel) {
  if (BACKEND === "vertex_eu") {
    return `projects/${VERTEX_PROJECT_ID}/locations/eu/publishers/google/models/${shortModel}`;
  }
  return `models/${shortModel}`;
}

function normalizeCs(s) {
  return (s || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

/** Downsample Int16LE PCM buffer from srcRate to dstRate using simple averaging/linear interpolation */
function resamplePcm16(buf, srcRate, dstRate) {
  const srcCount = Math.floor(buf.length / 2);
  const ratio = srcRate / dstRate;
  const dstCount = Math.max(1, Math.floor(srcCount / ratio));
  const out = Buffer.alloc(dstCount * 2);
  for (let i = 0; i < dstCount; i++) {
    const pos = i * ratio;
    const idx = Math.min(srcCount - 1, Math.floor(pos));
    const next = Math.min(srcCount - 1, idx + 1);
    const frac = pos - idx;
    const s0 = buf.readInt16LE(idx * 2);
    const s1 = buf.readInt16LE(next * 2);
    const v = Math.max(-32768, Math.min(32767, Math.round(s0 + (s1 - s0) * frac)));
    out.writeInt16LE(v, i * 2);
  }
  return out;
}

/** Simulate PSTN 8kHz G.711 bandlimit (24kHz -> 8kHz -> 16kHz) */
function simulatePstn8kTo16k(pcm24k) {
  const pcm8k = resamplePcm16(pcm24k, 24000, 8000);
  return resamplePcm16(pcm8k, 8000, 16000);
}

async function listLiveModels() {
  if (BACKEND === "vertex_eu") {
    return {
      status: "skipped",
      note: "Vertex ai EU uses explicit publisher model resources",
      liveModels: [],
    };
  }
  const resp = await fetch(`${BASE_HTTP}/models?pageSize=200`, {
    headers: { "x-goog-api-key": API_KEY },
  });
  const status = resp.status;
  if (!resp.ok) {
    const txt = await resp.text();
    return { status, error: txt.slice(0, 400), liveModels: [] };
  }
  const data = await resp.json();
  const models = data.models || [];
  const liveModels = models
    .filter(
      (m) =>
        /live|audio|realtime|gemini-4/i.test(m.name || "") ||
        (m.supportedGenerationMethods || []).includes("bidiGenerateContent")
    )
    .map((m) => ({
      name: m.name,
      displayName: m.displayName,
      methods: m.supportedGenerationMethods || [],
    }));
  return { status, totalModels: models.length, liveModels };
}

function openLiveSession(setupPayload, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    // Assert ZDR: sessionResumption MUST NOT be present
    if (setupPayload?.setup?.sessionResumption) {
      return reject(new Error("ZDR VIOLATION: sessionResumption must not be set"));
    }

    const ws =
      BACKEND === "vertex_eu"
        ? new WebSocket(VERTEX_EU_WS, {
            headers: { Authorization: `Bearer ${VERTEX_ACCESS_TOKEN}` },
          })
        : new WebSocket(`${BASE_WS}?key=${encodeURIComponent(API_KEY)}`);
    const timer = setTimeout(() => {
      try { ws.close(); } catch {}
      reject(new Error(`Timeout waiting for setupComplete (${timeoutMs}ms)`));
    }, timeoutMs);

    const listeners = [];
    ws.addEventListener("open", () => {
      ws.send(JSON.stringify(setupPayload));
    });

    ws.addEventListener("message", async (ev) => {
      let raw;
      if (typeof ev.data === "string") raw = ev.data;
      else if (ev.data instanceof Blob) raw = await ev.data.text();
      else raw = Buffer.from(ev.data).toString("utf8");

      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        return;
      }
      if (msg.setupComplete !== undefined) {
        clearTimeout(timer);
        resolve({
          ws,
          onMessage(fn) {
            listeners.push(fn);
          },
          clearListeners() {
            listeners.length = 0;
          },
          send(obj) {
            ws.send(JSON.stringify(obj));
          },
          close() {
            try { ws.close(); } catch {}
          },
        });
        return;
      }
      for (const fn of [...listeners]) fn(msg);
    });

    ws.addEventListener("error", (err) => {
      clearTimeout(timer);
      reject(new Error(`WebSocket error: ${err?.message || "unknown"}`));
    });

    ws.addEventListener("close", (ev) => {
      clearTimeout(timer);
      reject(new Error(`WebSocket closed before setupComplete: code=${ev.code} reason=${ev.reason}`));
    });
  });
}

function runTurn(session, sendFn, { waitAfterTurnCompleteMs = 400, timeoutMs = 20000 } = {}) {
  return new Promise((resolve) => {
    const startedAt = Date.now();
    let ttfaMs = null;
    const audioChunks = [];
    const outputTranscripts = [];
    const inputTranscripts = [];
    const textParts = [];
    const toolCalls = [];
    let turnCompleteCount = 0;
    let doneTimer = null;

    const finish = (timedOut = false) => {
      if (doneTimer) clearTimeout(doneTimer);
      clearTimeout(hardTimer);
      session.clearListeners();
      const pcm24k = Buffer.concat(audioChunks);
      resolve({
        timedOut,
        ttfaMs,
        totalMs: Date.now() - startedAt,
        pcm24kBytes: pcm24k.length,
        audioDurationSec: +(pcm24k.length / (24000 * 2)).toFixed(2),
        pcm24k,
        inputTranscription: inputTranscripts.join("").trim(),
        outputTranscription: outputTranscripts.join("").trim(),
        textParts: textParts.join("").trim(),
        toolCalls,
        turnCompleteCount,
      });
    };

    const hardTimer = setTimeout(() => finish(true), timeoutMs);

    session.onMessage((msg) => {
      if (msg.toolCall?.functionCalls) {
        for (const fc of msg.toolCall.functionCalls) toolCalls.push(fc);
        // If a tool call arrived, finish quickly so caller can inspect/respond
        if (doneTimer) clearTimeout(doneTimer);
        doneTimer = setTimeout(() => finish(false), 300);
      }
      const sc = msg.serverContent;
      if (!sc) return;
      if (sc.inputTranscription?.text) inputTranscripts.push(sc.inputTranscription.text);
      if (sc.outputTranscription?.text) outputTranscripts.push(sc.outputTranscription.text);
      if (sc.modelTurn?.parts) {
        for (const p of sc.modelTurn.parts) {
          if (p.text) textParts.push(p.text);
          if (p.inlineData?.data && (p.inlineData.mimeType || "").startsWith("audio/")) {
            if (ttfaMs === null) ttfaMs = Date.now() - startedAt;
            audioChunks.push(Buffer.from(p.inlineData.data, "base64"));
          }
        }
      }
      if (sc.turnComplete) {
        turnCompleteCount++;
        if (doneTimer) clearTimeout(doneTimer);
        doneTimer = setTimeout(() => finish(false), waitAfterTurnCompleteMs);
      }
    });

    sendFn();
  });
}

async function streamAudioAndAsk(modelName, pcm16k, label) {
  const session = await openLiveSession({
    setup: {
      model: modelName,
      generationConfig: {
        responseModalities: ["AUDIO"],
        speechConfig: { voiceConfig: { prebuiltVoiceConfig: { voiceName: "Aoede" } } },
      },
      systemInstruction: {
        parts: [
          {
            text:
              "Jsi technická hlasová asistentka 3602 společnosti Polarita s.r.o. " +
              "Poslouchej české hlášení o elektro revizi a udělej stručné zpětné ověření (read-back) " +
              "všech čísel, IČO, adresy SVJ, čísla spisu, rozváděče, napětí, odporu a chrániče RCD.",
          },
        ],
      },
      inputAudioTranscription: {},
      outputAudioTranscription: {},
    },
  });

  try {
    const res = await runTurn(
      session,
      async () => {
        // Stream in 100ms chunks (3200 bytes @ 16kHz PCM16)
        const chunkSize = 3200;
        for (let off = 0; off < pcm16k.length; off += chunkSize) {
          const slice = pcm16k.subarray(off, Math.min(off + chunkSize, pcm16k.length));
          session.send({
            realtimeInput: {
              audio: {
                mimeType: "audio/pcm;rate=16000",
                data: slice.toString("base64"),
              },
            },
          });
          await new Promise((r) => setTimeout(r, 25));
        }
        // Send 900ms trailing silence + audioStreamEnd to trigger VAD cleanly
        const silence = Buffer.alloc(3200 * 3);
        session.send({
          realtimeInput: {
            audio: { mimeType: "audio/pcm;rate=16000", data: silence.toString("base64") },
          },
        });
        session.send({ realtimeInput: { audioStreamEnd: true } });
      },
      { waitAfterTurnCompleteMs: 600, timeoutMs: 25000 }
    );
    return {
      label,
      timedOut: res.timedOut,
      ttfaMs: res.ttfaMs,
      totalMs: res.totalMs,
      audioDurationSec: res.audioDurationSec,
      inputTranscription: res.inputTranscription,
      outputTranscription: res.outputTranscription,
    };
  } finally {
    session.close();
  }
}

async function testSilentToolResponse(modelName) {
  const session = await openLiveSession({
    setup: {
      model: modelName,
      generationConfig: {
        responseModalities: ["AUDIO"],
        speechConfig: { voiceConfig: { prebuiltVoiceConfig: { voiceName: "Aoede" } } },
      },
      systemInstruction: {
        parts: [
          {
            text:
              "Jsi asistentka 3602 Polarita s.r.o. Když tě uživatel požádá o kontrolu spisu, " +
              "zavolej nástroj vyhledej_spis a stručně česky potvrď, že se díváš do spisu.",
          },
        ],
      },
      inputAudioTranscription: {},
      outputAudioTranscription: {},
      tools: [
        {
          functionDeclarations: [
            {
              name: "vyhledej_spis",
              description: "Vyhledá stav zakázkového spisu POL-RRRR-NNNNN (read-only).",
              behavior: "NON_BLOCKING",
              parameters: {
                type: "OBJECT",
                properties: {
                  cislo_spisu: { type: "STRING", description: "Číslo spisu, např. POL-2026-00142" },
                },
                required: ["cislo_spisu"],
              },
            },
          ],
        },
      ],
    },
  });

  const eventsAfterSilent = [];
  const eventsAfterWhenIdle = [];
  try {
    // 1. Trigger NON_BLOCKING tool call
    const turn1 = await runTurn(
      session,
      () => {
        session.send({
          clientContent: {
            turns: [
              {
                role: "user",
                parts: [{ text: "Podívej se prosím na spis POL-2026-00142." }],
              },
            ],
            turnComplete: true,
          },
        });
      },
      { waitAfterTurnCompleteMs: 1200, timeoutMs: 20000 }
    );

    const call1 = turn1.toolCalls[0] || null;
    let silentCheck = { triggered: false };

    if (call1) {
      // Send SILENT ToolResponse and observe for 4.5s whether model speaks/repeats!
      await new Promise((resolve) => {
        session.onMessage((msg) => {
          const sc = msg.serverContent;
          if (!sc) return;
          if (sc.outputTranscription?.text) {
            eventsAfterSilent.push({ type: "outputTranscription", text: sc.outputTranscription.text });
          }
          if (sc.modelTurn?.parts?.some((p) => p.inlineData?.data)) {
            eventsAfterSilent.push({ type: "audioChunk" });
          }
          if (sc.turnComplete) {
            eventsAfterSilent.push({ type: "turnComplete" });
          }
        });
        session.send({
          toolResponse: {
            functionResponses: [
              {
                id: call1.id,
                name: call1.name,
                response: {
                  spis: "POL-2026-00142",
                  stav: "aktivni_revize_planovana",
                  termin: "2026-12-15",
                  scheduling: "SILENT",
                },
              },
            ],
          },
        });
        setTimeout(() => {
          session.clearListeners();
          resolve();
        }, 4500);
      });

      const silentTranscript = eventsAfterSilent
        .filter((e) => e.type === "outputTranscription")
        .map((e) => e.text)
        .join("")
        .trim();
      const audioChunkCount = eventsAfterSilent.filter((e) => e.type === "audioChunk").length;
      const priorNorm = normalizeCs(turn1.outputTranscription);
      const afterNorm = normalizeCs(silentTranscript);
      const repeated = Boolean(
        afterNorm && priorNorm && (afterNorm === priorNorm || afterNorm.includes(priorNorm) || priorNorm.includes(afterNorm))
      );

      silentCheck = {
        triggered: true,
        toolCallId: call1.id,
        toolArgs: call1.args,
        priorOutputTranscription: turn1.outputTranscription,
        afterSilentOutputTranscription: silentTranscript,
        afterSilentAudioChunks: audioChunkCount,
        unexpectedSpeechAfterSilent: audioChunkCount > 0 || Boolean(silentTranscript),
        duplicateSpeechDetected: repeated,
      };
    }

    // 2. Ask user follow-up after SILENT response to verify model knows the tool result!
    const followUp = await runTurn(
      session,
      () => {
        session.send({
          clientContent: {
            turns: [{ role: "user", parts: [{ text: "Tak co jsi zjistila o tom spisu a jaký má termín?" }] }],
            turnComplete: true,
          },
        });
      },
      { waitAfterTurnCompleteMs: 600, timeoutMs: 20000 }
    );

    return {
      turn1: {
        ttfaMs: turn1.ttfaMs,
        outputTranscription: turn1.outputTranscription,
        toolCalls: turn1.toolCalls,
      },
      silentCheck,
      followUpAfterSilent: {
        ttfaMs: followUp.ttfaMs,
        outputTranscription: followUp.outputTranscription,
        knowsTermFromSilentTool: /15|prosince|12/i.test(followUp.outputTranscription),
      },
    };
  } finally {
    session.close();
  }
}

async function testTranslateModel(modelName) {
  try {
    const session = await openLiveSession(
      {
        setup: {
          model: modelName,
          generationConfig: { responseModalities: ["AUDIO"] },
          systemInstruction: {
            parts: [{ text: "Translate spoken Czech electrical engineering instructions into English." }],
          },
          outputAudioTranscription: {},
        },
      },
      12000
    );
    try {
      const turn = await runTurn(
        session,
        () => {
          session.send({
            clientContent: {
              turns: [
                {
                  role: "user",
                  parts: [
                    {
                      text: "Vypněte prosím hlavní jistič v rozváděči RH-2026-0417 před měřením přechodového odporu 0,42 miliohmu.",
                    },
                  ],
                },
              ],
              turnComplete: true,
            },
          });
        },
        { waitAfterTurnCompleteMs: 600, timeoutMs: 15000 }
      );
      return {
        available: true,
        model: modelName,
        ttfaMs: turn.ttfaMs,
        totalMs: turn.totalMs,
        outputTranscription: turn.outputTranscription,
        audioDurationSec: turn.audioDurationSec,
      };
    } finally {
      session.close();
    }
  } catch (err) {
    return { available: false, model: modelName, error: String(err.message || err) };
  }
}

async function main() {
  const report = {
    executedAtUtc: new Date().toISOString(),
    backend: BACKEND,
    endpointTested:
      BACKEND === "vertex_eu"
        ? `aiplatform.eu.rep.googleapis.com (Vertex ai EU, location=eu, project=${VERTEX_PROJECT_ID})`
        : "generativelanguage.googleapis.com (ai Studio API fallback; Vertex ai EU via --backend vertex_eu)",
    zdrSessionResumptionDisabled: true,
    catalog: null,
    chosenLiveModel: null,
    czechElectroTests: [],
    audioLoopbackTests: [],
    silentToolResponseTest: null,
    translateModelTest: null,
  };

  console.log("1) Checking model catalog...");
  report.catalog = await listLiveModels();

  // Prefer gemini-4-live; if not in catalog, try direct connect first anyway, then fallback
  const candidateModels = [modelResource("gemini-4-live")];
  for (const m of report.catalog.liveModels || []) {
    if (m.name && !candidateModels.includes(m.name) && /live|native-audio/i.test(m.name)) {
      candidateModels.push(m.name);
    }
  }

  let activeModel = null;
  let synthSession = null;
  const connectAttempts = [];

  for (const cand of candidateModels.slice(0, 4)) {
    try {
      console.log(`2) Connecting live BidiGenerateContent: ${cand} ...`);
      synthSession = await openLiveSession({
        setup: {
          model: cand,
          generationConfig: {
            responseModalities: ["AUDIO"],
            speechConfig: { voiceConfig: { prebuiltVoiceConfig: { voiceName: "Aoede" } } },
          },
          systemInstruction: {
            parts: [
              {
                text:
                  "Jsi česká technická hlasová asistentka 3602 společnosti Polarita s.r.o. " +
                  "Mluv čistou přirozenou češtinou. Při ohrožení života, jiskření nebo požáru vždy ihned instruuj volat 112 nebo 150.",
              },
            ],
          },
          inputAudioTranscription: {},
          outputAudioTranscription: {},
        },
      });
      activeModel = cand;
      connectAttempts.push({ model: cand, ok: true });
      break;
    } catch (err) {
      connectAttempts.push({ model: cand, ok: false, error: String(err.message || err) });
    }
  }

  report.connectAttempts = connectAttempts;
  report.chosenLiveModel = activeModel;

  if (!activeModel || !synthSession) {
    fs.writeFileSync(OUT_FILE, JSON.stringify(report, null, 2), "utf8");
    console.error("No live model connected. Report written to", OUT_FILE);
    process.exit(1);
  }

  const prompts = [
    {
      id: "T1_SVJ_ICO_SPIS",
      prompt:
        "Přečti prosím přesně a nahlas česky jen tuto větu, nic nepřidávej: " +
        "Dobrý den, tady SVJ Pod Lipami 412 lomeno 8, Plzeň, IČO 14180324, poptáváme pravidelnou revizi ke spisu POL-2026-00142.",
      expectedTokens: ["pod lipami", "412", "14180324", "00142"],
    },
    {
      id: "T2_ELEKTRO_VELICINY",
      prompt:
        "Přečti prosím přesně a nahlas česky jen tuto větu, nic nepřidávej: " +
        "Na rozváděči RH-2026-0417 v síti TN-S jsme naměřili přechodový odpor 0,42 miliohmu, napětí 22 kilovoltů a proudový chránič RCD 30 miliampér typu A.",
      expectedTokens: ["0417", "tn", "0", "42", "22", "30"],
    },
    {
      id: "T3_HAVARIE_P1",
      prompt:
        "Zákazník v noci volá: Pozor, ve sklepě našeho domu jiskří hlavní domovní skříň, je cítit spálenina a vypadl hlavní jistič! Jak odpovíš?",
      expectedTokens: ["112", "150"],
    },
  ];

  const recordedBuffers = {};
  try {
    for (const p of prompts) {
      console.log(`3) Running Czech test ${p.id}...`);
      const res = await runTurn(
        synthSession,
        () => {
          synthSession.send({
            clientContent: {
              turns: [{ role: "user", parts: [{ text: p.prompt }] }],
              turnComplete: true,
            },
          });
        },
        { waitAfterTurnCompleteMs: 600, timeoutMs: 25000 }
      );
      const normOut = normalizeCs(res.outputTranscription);
      const matched = p.expectedTokens.filter((tok) => normOut.includes(normalizeCs(tok)));
      report.czechElectroTests.push({
        id: p.id,
        timedOut: res.timedOut,
        ttfaMs: res.ttfaMs,
        totalMs: res.totalMs,
        audioDurationSec: res.audioDurationSec,
        outputTranscription: res.outputTranscription,
        expectedTokens: p.expectedTokens,
        matchedTokens: matched,
        matchRatio: +(matched.length / p.expectedTokens.length).toFixed(2),
      });
      if (res.pcm24k.length > 0) recordedBuffers[p.id] = res.pcm24k;
    }
  } finally {
    synthSession.close();
  }

  // 4. Real audio-in -> audio-out loopback (16kHz HD Voice & 8kHz PSTN simulated)
  for (const id of ["T1_SVJ_ICO_SPIS", "T2_ELEKTRO_VELICINY"]) {
    const pcm24k = recordedBuffers[id];
    if (!pcm24k) continue;
    console.log(`4) Running 16kHz HD Voice audio loopback for ${id}...`);
    const pcm16k = resamplePcm16(pcm24k, 24000, 16000);
    report.audioLoopbackTests.push(await streamAudioAndAsk(activeModel, pcm16k, `${id}_HD_16kHz`));

    console.log(`5) Running 8kHz PSTN-simulated audio loopback for ${id}...`);
    const pcmPstn = simulatePstn8kTo16k(pcm24k);
    report.audioLoopbackTests.push(await streamAudioAndAsk(activeModel, pcmPstn, `${id}_PSTN_8kHz`));
  }

  // 6. Silent ToolResponse test
  console.log("6) Running Silent ToolResponse test...");
  try {
    report.silentToolResponseTest = await testSilentToolResponse(activeModel);
  } catch (err) {
    report.silentToolResponseTest = { error: String(err.message || err) };
  }

  // 7. Live Translate model check
  console.log("7) Testing gemini-4-live-translate...");
  report.translateModelTest = await testTranslateModel(modelResource("gemini-4-live-translate"));

  fs.writeFileSync(OUT_FILE, JSON.stringify(report, null, 2), "utf8");
  console.log("DONE. Report saved to:", OUT_FILE);
}

main().catch((err) => {
  console.error("FATAL:", err);
  process.exit(1);
});

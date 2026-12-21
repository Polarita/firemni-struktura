#!/usr/bin/env python3
"""Idempotentní oprava chyby `spawn E2BIG` v Paperclip `@paperclipai/adapter-gemini-local`.

Kořenová příčina:
  Při opakovaných recovery/continuation bězích může `wakePrompt` / finální `prompt`
  narůst nad linuxový limit jednoho argv argumentu (`MAX_ARG_STRLEN = 131072 B`).
  Tato oprava zavede deterministický rozpočet pracovní paměti (CoALA Working Memory
  budget) jak pro `wakePrompt`, tak v bajtech UTF-8 pro finální argument `--prompt`.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

DEFAULT_EXECUTE_JS = Path(
    "/opt/paperclip/current/node_modules/@paperclipai/adapter-gemini-local/dist/server/execute.js"
)
MARKER = "/* POLARITA_COALA_WORKING_MEMORY_BUDGET */"

BUDGET_HELPER_JS = f"""{MARKER}
const compactWorkingMemorySection = (text, maxChars) => {{
    const src = typeof text === "string" ? text : String(text || "");
    if (src.length <= maxChars) return src;
    const headLen = Math.max(0, Math.floor(maxChars * 0.35));
    const tailLen = Math.max(0, maxChars - headLen - 64);
    return src.slice(0, headLen) + "\\n\\n...[working-memory compacted]...\\n\\n" + src.slice(src.length - tailLen);
}};
const clampUtf8Arg = (text, maxBytes) => {{
    const src = typeof text === "string" ? text : String(text || "");
    if (Buffer.byteLength(src, "utf8") <= maxBytes) return src;
    let lo = 0;
    let hi = src.length;
    const marker = "\\n\\n...[working-memory byte-budget clamped]...";
    const budget = Math.max(1024, maxBytes - Buffer.byteLength(marker, "utf8"));
    while (lo < hi) {{
        const mid = (lo + hi + 1) >> 1;
        if (Buffer.byteLength(src.slice(0, mid), "utf8") <= budget) lo = mid;
        else hi = mid - 1;
    }}
    return src.slice(0, lo) + marker;
}};
"""

OLD_PROMPT_BLOCK = """            const { taskContextNote, wakePrompt } = selectPaperclipPromptSections(context, {
                resumedSession,
                includeCommunicationGuidance: false,
            });"""

NEW_PROMPT_BLOCK = """            const { taskContextNote, wakePrompt: rawWakePrompt } = selectPaperclipPromptSections(context, {
                resumedSession,
                includeCommunicationGuidance: false,
            });
            const wakePrompt = compactWorkingMemorySection(rawWakePrompt, 24000);"""

OLD_BUILD_ARGS_CALL = """            const prompt = joinPromptSections([
                selectInitialCommunicationGuidance(context, { resumedSession: Boolean(resumeSessionId) }),
                basePrompt,
            ]);
            const args = buildArgs(resumeSessionId, prompt);"""

NEW_BUILD_ARGS_CALL = """            const prompt = clampUtf8Arg(joinPromptSections([
                selectInitialCommunicationGuidance(context, { resumedSession: Boolean(resumeSessionId) }),
                basePrompt,
            ]), 96000);
            const args = buildArgs(resumeSessionId, prompt);"""


def patch_execute_js(src: str) -> str:
    """Aplikuje idempotentně rozpočet pracovní paměti do obsahu `execute.js`."""
    if MARKER in src:
        return src
    if OLD_PROMPT_BLOCK not in src:
        raise RuntimeError("Nenalezen očekávaný blok selectPaperclipPromptSections v execute.js")
    if OLD_BUILD_ARGS_CALL not in src:
        raise RuntimeError("Nenalezen očekávaný blok buildArgs(resumeSessionId, prompt) v execute.js")
    out = src.replace(OLD_PROMPT_BLOCK, NEW_PROMPT_BLOCK, 1)
    out = out.replace(OLD_BUILD_ARGS_CALL, NEW_BUILD_ARGS_CALL, 1)
    anchor = "const buildPrompt = (resumedSession) => {"
    if anchor not in out:
        raise RuntimeError("Nenalezena kotva buildPrompt v execute.js")
    out = out.replace(anchor, BUDGET_HELPER_JS + "        " + anchor, 1)
    return out


def apply_file(path: Path, backup_path: Path | None = None) -> bool:
    """Zapíše opravený `execute.js` s případnou zálohou; vrací True při změně."""
    orig = path.read_text(encoding="utf-8")
    patched = patch_execute_js(orig)
    if patched == orig:
        return False
    if backup_path is not None and not backup_path.exists():
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup_path)
    path.write_text(patched, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opraví spawn E2BIG v adapter-gemini-local execute.js.")
    parser.add_argument("--execute-js", type=Path, default=DEFAULT_EXECUTE_JS)
    parser.add_argument("--backup", type=Path, default=None)
    args = parser.parse_args(argv)
    changed = apply_file(args.execute_js, backup_path=args.backup)
    print(f"execute_js_changed={changed} path={args.execute_js}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

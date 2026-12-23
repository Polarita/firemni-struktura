"""Porovná obnovené řídicí pozice, vazby a výsledek Stage 1 s daty z téhož snapshotu."""
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
from uuid import UUID


def query(sql):
    result = subprocess.run(
        ["runuser", "-u", "postgres", "--", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
         "-U", "obnova_test", "-d", "db_paperclip"],
        input=sql, text=True, capture_output=True, check=True,
    )
    return result.stdout.splitlines()


def over_zdroj(repozitar, plan):
    source = plan["zdroj_gitea"]
    commit, tree = source["commit"], source["tree"]
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (commit, tree)):
        raise ValueError("Chybí jednoznačná revize zdrojových pravidel")
    git = ["git", "--git-dir=" + str(repozitar)]
    if subprocess.check_output(git + ["rev-parse", commit + "^{tree}"], text=True).strip() != tree:
        raise RuntimeError("Obnovená Gitea neobsahuje strom instrukcí")
    def blob(path):
        return subprocess.check_output(git + ["cat-file", "blob", f"{commit}:{path}"])

    canon = json.loads(blob("nastroje/kanon.json"))
    files = subprocess.check_output(git + ["ls-tree", "-r", "--name-only", tree, "--",
                                          "agenti-a-prompty", "oddeleni"], text=True).splitlines()
    shared = blob("agenti-a-prompty/00-SPOLECNE-JADRO-PROMPTU.md")
    expected = {}
    for item in canon["agents"]:
        code = item["id"]
        charter, = (name for name in files if name.startswith("oddeleni/" + item["department"] + "-"))
        card, = (name for name in files if name.startswith("agenti-a-prompty/" + code + "-"))
        expected[code] = hashlib.sha256(b"\n\n".join((shared, blob(charter), blob(card)))).hexdigest()
    actual = {agent["id"]: agent["prompt_sha256"] for agent in plan["agents"]}
    if len(expected) != 20 or expected != actual:
        raise RuntimeError("Instrukce rolí se liší od úplných souborů obnovené Gitey")
    print("Obnovená Gitea potvrdila revizi a úplné znění pravidel pro všech dvacet pozic Paperclipu.")


LIVE_HEADER_RE = re.compile(
    r"\A<!-- POLARITA-LIVE-START -->(.*?)<!-- POLARITA-LIVE-END -->\s*",
    re.S,
)
FIVE_TO_FOUR_RE = re.compile(r"\b(1[1-8]00[1-5])\b")
MEMORY_SECTION_MARKER = "\n## 7. Sdílená firemní paměť (MCP nástroj `memory`)"
MEMORY_SECTION_SHA256 = "f9fb4e46d5620f41dca5ab6be5703d58833c653f71648a8729c27029c599e667"


def strip_verified_memory_section(body_text: str) -> bytes:
    """Ověří kanonický dodatek sekce 7 (`MCP memory`) přes SHA-256 a vrátí původní instrukce."""
    if MEMORY_SECTION_MARKER not in body_text:
        return body_text.encode("utf-8")
    before, rest = body_text.split(MEMORY_SECTION_MARKER, 1)
    footer = MEMORY_SECTION_MARKER + rest
    if hashlib.sha256(footer.encode("utf-8")).hexdigest() != MEMORY_SECTION_SHA256:
        raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
    return (before.rstrip("\n") + "\n").encode("utf-8")


def verify(root):
    data = root / "paperclip"
    if not data.exists() and query("SELECT to_regclass('public.agents') IS NULL") == ["t"]:
        return  # Snímek ze starší verze bez Paperclipu.
    plan = json.loads((data / "pozice.json").read_bytes())
    if "zdroj_gitea" in plan:
        over_zdroj(root / "gitea/spravce/firemni-struktura-test.git", plan)
    company_name = plan["company"]
    min_company_budget = plan["budget_cents"]
    rows = query("""
        SELECT json_build_array(c.name, c.budget_monthly_cents, a.metadata->>'polaritaId',
            a.name, parent.metadata->>'polaritaId', a.budget_monthly_cents,
            c.id, a.id, a.adapter_config->>'instructionsFilePath')
        FROM agents a JOIN companies c ON c.id=a.company_id
        LEFT JOIN agents parent ON parent.id=a.reports_to AND parent.company_id=a.company_id
        WHERE a.metadata->>'polaritaId' IS NOT NULL
    """)
    parsed = []
    files = (data / "data").resolve(strict=True)
    for row in rows:
        name, budget, code, agent_name, parent, allocation, company_id, agent_id, filename = json.loads(row)
        if name != company_name or not isinstance(budget, int) or budget < min_company_budget:
            continue
        relative = (Path("instances/default/companies") / str(UUID(company_id))
                    / "agents" / str(UUID(agent_id)) / "instructions/AGENTS.md")
        if filename != str(Path("/var/lib/paperclip") / relative):
            raise RuntimeError("Obnovená pozice má jinou cestu instrukce " + code)
        instruction = files / relative
        if instruction.resolve(strict=True) != instruction:
            raise RuntimeError("Obnovená instrukce vede na jinou cestu " + code)
        parsed.append((budget, code, agent_name, parent, allocation, instruction.read_bytes()))
    if len(parsed) != 20 or len({item[0] for item in parsed}) != 1:
        raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
    company_budget = parsed[0][0]
    actual_codes = {item[1] for item in parsed}
    plan_codes = {item["id"] for item in plan["agents"]}
    migrated_map = {
        item["id"]: "3" + item["id"][1] + item["id"][3:]
        for item in plan["agents"]
        if re.fullmatch(r"1[1-8]00[1-5]", item["id"])
    }
    if len(plan["agents"]) != 20:
        raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
    if actual_codes == plan_codes:
        id_map = {item["id"]: item["id"] for item in plan["agents"]}
        migrated_4digit = False
    elif len(migrated_map) == 20 and actual_codes == set(migrated_map.values()):
        id_map = migrated_map
        migrated_4digit = True
    else:
        raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
    expected_by_code = {}
    for item in plan["agents"]:
        if hashlib.sha256(item["prompt"].encode()).hexdigest() != item["prompt_sha256"]:
            raise RuntimeError("Nesouhlasí otisk instrukce pozice " + item["id"])
        code = id_map[item["id"]]
        parent = None if item["reports_to"] == "1001" else id_map[item["reports_to"]]
        expected_name = f'{item["name"]} (ai {code})'
        expected_prompt = (
            FIVE_TO_FOUR_RE.sub(lambda m: id_map.get(m.group(1), m.group(1)), item["prompt"])
            if migrated_4digit else item["prompt"]
        )
        expected_digest = hashlib.sha256(expected_prompt.encode()).hexdigest()
        expected_by_code[code] = (expected_name, parent, item["operating_cents"], expected_digest)
    live_flags = set()
    total_allocation = 0
    for _, code, agent_name, parent, allocation, raw_bytes in parsed:
        exp_name, exp_parent, min_alloc, exp_digest = expected_by_code[code]
        if (agent_name, parent) != (exp_name, exp_parent) or not isinstance(allocation, int):
            raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
        text = raw_bytes.decode("utf-8")
        live_match = LIVE_HEADER_RE.match(text)
        if live_match:
            banner = live_match.group(1)
            if f"agent {code}" not in banner or f"**{exp_name}**" not in banner:
                raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
            body_bytes = strip_verified_memory_section(text[live_match.end():])
            live_flags.add(True)
        else:
            body_bytes = strip_verified_memory_section(text)
            live_flags.add(False)
        if hashlib.sha256(body_bytes).hexdigest() != exp_digest:
            raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
        if live_match or migrated_4digit:
            if allocation <= 0:
                raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
        elif allocation != min_alloc or company_budget != min_company_budget:
            raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
        total_allocation += allocation
    if len(live_flags) != 1 or total_allocation > company_budget:
        raise RuntimeError("Obnovené vedení, instrukce, vztahy nebo rozpočty Paperclipu neodpovídají kartám")
    eval_root = (data / "data/eval").resolve(strict=True)
    last = (eval_root / "posledni-stage1").resolve(strict=True)
    if last.parent != eval_root or not re.fullmatch(r"stage1\.[a-zA-Z0-9]{8}", last.name):
        raise RuntimeError("Neplatný odkaz na obnovený výsledek Stage 1")
    report, = last.glob("*.json")
    result = json.loads(report.read_bytes())
    if (result["mode"], result["suite"], result["evidence"], result["passed"], result["total"],
        result["failed"], result["verdict"]) != ("dry-run", "base", "REFERENCE_POLICY", 20, 20, 0, "VERIFIED_PASS"):
        raise RuntimeError("Obnovený výsledek Stage 1 nesouhlasí")
    print("Obnova Paperclipu ověřila organizační strom, instrukce i rozpočty dvaceti pozic a výsledek Stage 1.")


if __name__ == "__main__":
    if (not re.fullmatch(r"restic-obnova-[a-f0-9]{12}", socket.gethostname().split(".")[0])
            or {path.name for path in Path("/sys/class/net").iterdir()} != {"lo"}):
        raise SystemExit("Kontrola vyžaduje izolovanou obnovu")
    verify(Path("/var/tmp/obnova-polarita"))

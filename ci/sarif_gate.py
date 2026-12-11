"""Bramka SAST: przerywa CI, gdy CodeQL znalazł podatność o wadze co najmniej 7.0 (wysoka / krytyczna).

Użycie: python ci/sarif_gate.py <katalog z plikami .sarif>
Sam CodeQL tylko raportuje wyniki (zakładka Security → Code scanning) – nie kończy się błędem.
"""
import json
import sys
from pathlib import Path

THRESHOLD = 7.0

# Świadome wyjątki: (reguła, plik) -> uzasadnienie. Każdy wpis przechodzi recenzję w PR.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("py/weak-sensitive-data-hashing", "fruits/validators.py"):
        "SHA-1 hasła to format API Have I Been Pwned (k-anonimowość: wysyłamy 5 znaków skrótu); skrót nie jest "
        "przechowywany, hasła w bazie hashuje Django (PBKDF2) – docs/hardening.md",
    ("py/weak-sensitive-data-hashing", "fruits/tests.py"):
        "test odtwarza odpowiedź API Have I Been Pwned dla hasła testowego (ten sam format co fruits/validators.py)",
}


def findings(sarif):
    for run in sarif.get("runs", []):
        tool = run.get("tool", {})
        rules = {}
        for component in [tool.get("driver", {}), *tool.get("extensions", [])]:
            for rule in component.get("rules", []):
                rules[rule["id"]] = rule
        for result in run.get("results", []):
            rule_id = result.get("ruleId") or result.get("rule", {}).get("id", "?")
            severity = float(rules.get(rule_id, {}).get("properties", {}).get("security-severity", 0))
            locations = result.get("locations") or [{}]
            place = locations[0].get("physicalLocation", {})
            path = place.get("artifactLocation", {}).get("uri", "?")
            line = place.get("region", {}).get("startLine", 0)
            text = result.get("message", {}).get("text", "").split("\n")[0]
            yield severity, rule_id, path, line, text


def main(directory):
    files = sorted(Path(directory).rglob("*.sarif"))
    if not files:
        # Brak raportu to nie to samo co brak podatności.
        print(f"::error::Brak plików SARIF w {directory} – skan się nie wykonał.")
        return 1
    blocking = 0
    for file in files:
        for severity, rule, path, line, text in findings(json.loads(file.read_text(encoding="utf-8"))):
            reason = EXCEPTIONS.get((rule, path))
            if severity >= THRESHOLD and reason is None:
                blocking += 1
                print(f"::error file={path},line={line}::{rule} (waga {severity}): {text}")
            else:
                print(f"{rule} (waga {severity}) {path}:{line}" + (f" – wyjątek: {reason}" if reason else ""))
    print(f"Przejrzano plików SARIF: {len(files)}, blokujących wyników: {blocking}")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

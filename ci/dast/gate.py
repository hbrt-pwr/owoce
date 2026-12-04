"""Bramka DAST: przerywa CI przy alertach ZAP o ryzyku średnim lub wysokim.

Użycie: python ci/dast/gate.py <plik podsumowania Markdown> <zap.json>...
"""
import json
import sys
from pathlib import Path

RISK = {0: "info", 1: "niskie", 2: "ŚREDNIE", 3: "WYSOKIE"}

# Świadome wyjątki: numer reguły ZAP -> uzasadnienie. Każdy wpis przechodzi recenzję w PR.
# 10038 (brak CSP) usunięty w L7: nagłówek Content-Security-Policy jest na każdej odpowiedzi (fruits/headers.py).
EXCEPTIONS: dict[str, str] = {}


def check(report, summary):
    data = json.loads(Path(report).read_text(encoding="utf-8"))
    sites = data.get("site", [])
    if not sites:
        print(f"::error::{report}: raport ZAP nie zawiera żadnej strony – skan się nie wykonał.")
        return 1
    alerts = sorted((a for s in sites for a in s.get("alerts", [])), key=lambda a: -int(a["riskcode"]))
    lines = [
        f"## DAST – OWASP ZAP ({Path(report).stem})",
        "",
        "| Ryzyko | Alert | Reguła | Wystąpienia | Przykład |",
        "|---|---|---|---|---|",
    ]
    blocking = []
    for a in alerts:
        risk, rule = int(a["riskcode"]), a["pluginid"]
        uri = (a.get("instances") or [{}])[0].get("uri", "").replace("|", "%7C").replace("`", "%60")[:120]
        note = ""
        if risk >= 2:
            if rule in EXCEPTIONS:
                note = f" – wyjątek: {EXCEPTIONS[rule]}"
            else:
                blocking.append(a)
        lines.append(f"| {RISK[risk]} | {a['name']}{note} | {rule} | {a['count']} | `{uri}` |")
    lines += ["", f"Blokujących alertów: **{len(blocking)}**", ""]
    print("\n".join(lines))
    for a in blocking:
        print(f"::error::DAST {RISK[int(a['riskcode'])]}: {a['name']} (reguła {a['pluginid']}), wystąpień: {a['count']}")
    with open(summary, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 1 if blocking else 0


def main(summary, *reports):
    # Lista, a nie generator: każdy raport ma się wypisać, także gdy wcześniejszy nie przeszedł.
    return max([check(report, summary) for report in reports])


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

#!/usr/bin/env python3
"""Détecteur de BOUCLES D'HALLUCINATION du VLM (Chandra) sur les pages OCRisées.

Un VLM en décodage autorégressif peut entrer en boucle et répéter une phrase jusqu'à épuiser son
budget de tokens. Deux dégâts, dont le second est le pire :
  1. il pollue la page avec du contenu faux ;
  2. **il PERD le contenu réel** qui aurait dû être transcrit ensuite (le budget est consommé).

Cas avéré : `bpt6k2095579h/f0253` — « — Demande l'ajournem. à l'art. 7; rejet, 490. » ×417,
soit ~90 % de la page ; tout ce qui suivait sur le folio est absent.

⚠️ CRITÈRE = RÉPÉTITION **CONSÉCUTIVE**, pas fréquence globale. Une table nominative est
naturellement répétitive (« Dépôt d'un projet de loi… » revient légitimement des dizaines de fois,
médiane du corpus = 8,4 % de 8-grammes répétés) : un seuil sur la fréquence brute noierait le
signal. Une boucle, elle, répète le MÊME segment **d'affilée** — ça, ça n'arrive jamais
naturellement.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

SPLIT = re.compile(r"(?<=[.;])\s+|\s+—\s+")

# ── 2ᵉ critère : la VEDETTE boucle, les corps diffèrent ────────────────────────────────────────
# ⚠️ Le critère n-grammes ci-dessus ne voit PAS ce mode-là. `bpt6k20956029/f0162` : Chandra a lu
# dans la colonne parasite de la page voisine les fragments « March » et « Interpell… », en a
# fabriqué une vedette `**March Interpellations.**`, et l'a recollée en tête de 73 paragraphes
# dont les CORPS sont tous différents (ce sont des items déjà transcrits plus haut, re-émis). Rien
# ne se répète à l'identique : seule la tête boucle.
# Signature retenue, mesurée sur les 3 079 pages : **run consécutif ≥5 de la même tête grasse ET
# courant jusqu'au DERNIER paragraphe** (le modèle a épuisé son budget dans la boucle) → 5 pages,
# dont 3 sont des `**Chambre.**` légitimes (§9.13). Avec les diviseurs connus exclus : **2 pages**,
# f0162 (73 ×, 63 % de la page) et `bpt6k2095588g/f0088` (6 ×, 48 %), toutes deux vérifiées sur le
# scan. Sans la condition « jusqu'à la fin de page », le motif sort 74 pages de `Nᵉ législature`.
RE_TETE = re.compile(r"^\*\*([^*\n]{2,60}?)\.?\*\*")
RE_DIVISEUR = re.compile(r"l[ée]gislature|session|^Chambre$|^S[ée]nat$|^\d", re.I)


def boucle_de_tete(text: str, mini: int = 5) -> dict | None:
    """→ {'tete', 'n', 'depuis', 'part'} si la page finit sur une tête répétée, sinon None."""
    paras = text.split("\n\n")
    if len(paras) < 8:
        return None
    tetes = [(RE_TETE.match(p).group(1).strip() if RE_TETE.match(p) else None) for p in paras]
    fin = len(paras) - 1
    if tetes[fin] is None or RE_DIVISEUR.search(tetes[fin]):
        return None
    deb = fin
    while deb > 0 and tetes[deb - 1] == tetes[fin]:
        deb -= 1
    n = fin - deb + 1
    if n < mini:
        return None
    car = sum(len(p) + 2 for p in paras[deb:])
    return {"tete": tetes[fin], "n": n, "depuis": deb,
            "ancre": paras[deb][:80], "part": round(car / len(text), 3)}


# ── 3ᵉ critère : le COMPTEUR s'emballe ─────────────────────────────────────────────────────────
# ⚠️ Les deux critères ci-dessus sont AVEUGLES à ce mode-là : rien ne se répète — ni segment, ni
# tête — puisque chaque nombre est NEUF. Le modèle transcrit une liste légitime de renvois
# (« N° 208, 209, 210, 213, 215, 218, 219, … »), puis se met à COMPTER : 238, 239, 240 … 1962,
# jusqu'à épuiser son budget de tokens. Le texte produit est plausible et bien formé ; c'est la
# suite strictement consécutive, longue de plusieurs centaines de termes, qui trahit.
# Dégâts, mesurés sur les 6 pages du corpus : 43 à 88 % de la page perdue, plus l'injection de
# centaines de faux renvois PAG dans l'entrée courante.
#
# ⚠️ SEUIL — une table nominative liste LÉGITIMEMENT des suites consécutives : pétitions numérotées
# à la file, orateur intervenant sur des pages qui se suivent. Mesuré sur les 3 079 pages, la plus
# longue suite par page se répartit ainsi : 26 · 27 · 30 (vérifiées légitimes, du texte réel suit)
# — puis 74 · 138 · 835 · 1 216 · 1 410 · 1 725 · 1 754. Le seuil est posé à **40**, dans le creux.
# Les deux plus courtes (74, 138) sont de vraies boucles mais TARDIVES : la page était déjà
# transcrite, seuls les renvois de la dernière entrée sont faux. → `part` dit lequel des deux
# dégâts on a.
RE_ENTIER = re.compile(r"\d+")


def boucle_de_compteur(text: str, mini: int = 40) -> dict | None:
    """→ {'n', 'de', 'a', 'depuis', 'part'} si la page contient une suite d'entiers consécutifs."""
    nb = [(int(m.group()), m.start(), m.end()) for m in RE_ENTIER.finditer(text)]
    best, run = (1, 0), 1
    for i in range(1, len(nb)):
        run = run + 1 if nb[i][0] == nb[i - 1][0] + 1 else 1
        if run > best[0]:
            best = (run, i)
    n, i = best
    if n < mini:
        return None
    a = nb[i - n + 1][1]
    return {"n": n, "de": nb[i - n + 1][0], "a": nb[i][0], "depuis": a,
            "ancre": text[max(0, a - 60):a].strip()[-58:],
            "queue": len(re.sub(r"[\W\d_]+", "", text[nb[i][2]:])),
            "part": round((len(text) - a) / len(text), 3)}


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def longest_run(chunks: list[str]) -> tuple[int, str]:
    """Plus longue suite de segments consécutifs IDENTIQUES."""
    best, best_txt, run, i = 1, "", 1, 1
    while i < len(chunks):
        if chunks[i] and chunks[i] == chunks[i - 1]:
            run += 1
            if run > best:
                best, best_txt = run, chunks[i]
        else:
            run = 1
        i += 1
    return best, best_txt


def analyse(text: str) -> dict:
    chunks = [norm(c) for c in SPLIT.split(text) if len(norm(c)) >= 12]
    run, txt = longest_run(chunks)
    # part de la page occupée par le segment bouclé
    share = (run * len(txt) / len(text)) if (text and run > 1) else 0.0
    return {"n_chunks": len(chunks), "max_run": run, "loop_share": round(share, 3),
            "loop_text": txt[:90]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ocr-root", type=Path, nargs="+", required=True)
    ap.add_argument("--min-run", type=int, default=3, help="Signaler à partir de N répétitions consécutives.")
    ap.add_argument("--min-suite", type=int, default=40, help="Signaler une suite d'entiers consécutifs ≥ N.")
    ap.add_argument("--output", type=Path, default=None)
    a = ap.parse_args()

    flags, n = [], 0
    for root in a.ocr_root:
        for f in sorted(root.glob("*/*/*.md")):
            n += 1
            txt = f.read_text(encoding="utf-8")
            r = analyse(txt)
            b = boucle_de_tete(txt)
            c = boucle_de_compteur(txt, a.min_suite)
            if r["max_run"] >= a.min_run or b or c:
                flags.append({"page": f"{f.parts[-3]}/{f.parts[-2]}", **r,
                              "boucle_tete": b, "boucle_compteur": c})
    flags.sort(key=lambda x: -max(x["loop_share"], (x["boucle_tete"] or {}).get("part", 0),
                                  (x["boucle_compteur"] or {}).get("part", 0)))
    tete = [x for x in flags if x["boucle_tete"]]
    cpt = [x for x in flags if x["boucle_compteur"]]
    print(f"{n} pages analysées · {len(flags) - len(tete) - len(cpt)} avec ≥{a.min_run} répétitions "
          f"consécutives · {len(tete)} avec une TÊTE qui boucle jusqu'à la fin de page "
          f"· {len(cpt)} avec un COMPTEUR emballé (suite ≥{a.min_suite})")
    for x in flags[:20]:
        if x["boucle_compteur"]:
            c = x["boucle_compteur"]
            print(f'   {x["page"]:28s} compteur {c["de"]}→{c["a"]} (×{c["n"]}) · '
                  f'{100*c["part"]:5.1f} % de la page · {c["queue"]} lettres après '
                  f'· «…{c["ancre"][-42:]}»')
        elif x["boucle_tete"]:
            b = x["boucle_tete"]
            print(f'   {x["page"]:28s} tête ×{b["n"]:<4d} · {100*b["part"]:5.1f} % de la page '
                  f'· «{b["tete"][:48]}» — § {b["depuis"]} → fin')
        else:
            print(f'   {x["page"]:28s} run={x["max_run"]:4d} · {100*x["loop_share"]:5.1f} % de la '
                  f'page · «{x["loop_text"][:58]}»')
    if a.output:
        a.output.parent.mkdir(parents=True, exist_ok=True)
        a.output.write_text(json.dumps(flags, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n→ {a.output}")


if __name__ == "__main__":
    main()

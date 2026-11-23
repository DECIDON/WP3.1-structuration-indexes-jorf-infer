#!/usr/bin/env python3
"""Invariants sur les arbres remplis → `arbres_flags.csv`, l'ordre de passage du viewer.

But : ramener la relecture de **~106 000 paragraphes** à quelques milliers de points de
contrôle. Ce n'est pas une métrique — rien ici ne note un modèle ; c'est un TRI de production.

Jeu mesuré (§9.7), taux réels sur les 6 volumes GT NEL avant industrialisation :

  I1  excursion alphabétique SINGLETON   1,5 %   vedette hors séquence, voisines cohérentes
  I3  renvoi hors plage (>1,25× p99)     0,1 %   chiffre OCR faux, ou DOC pris pour PAG
  I4  ellipse `=` sans tête à hériter    0,4 %   continuation de page mal détachée
  I5  entrée sans aucun renvoi           3,6 %   entrée vide, ou découpe ratée
  I6  vedette dupliquée dans la section  3,6 %   entrée scindée en deux
  I8  rupture alphabétique INTER-PAGES     —     **détecteur de page manquante**
  I9  entrée sans type (NER muet)         —     page sans gras : type ET niveau incertains

⚠️ **DEUX INVARIANTS SONT RÉFUTÉS PAR LA MESURE, ne pas les réécrire** (§9.7) :
  I2 « vedette dans sa section `## <lettre>` » — les séparateurs ne couvrent que 8-19 lettres
     sur 26, donc `lettre` est périmé pour la majorité des entrées : 53,8 % de flags. I1 fait le
     même travail sans en dépendre.
  I7 « le JO est chronologique ⇒ renvois croissants dans une entrée » — FAUX à tous les niveaux
     (63 % d'entrées non croissantes) : les renvois sont groupés par AFFAIRE, pas par date.

⚠️ L'excursion **brute** (toute descente alphabétique) flague 13,8 % : inexploitable, la
collation d'époque n'étant pas ASCII (`Aix (Ville d')` avant `Aix (Etablissement…)`). C'est la
variante **singleton** — une seule vedette hors séquence entre deux voisines cohérentes — qui
isole le vrai défaut.

  python3 scripts/check_arbres_invariants.py --arbres arbres_tables
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path


def cle_alpha(s: str) -> str:
    s = re.sub(r"^[*#\s]+", "", s).strip()
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z]", "", s.lower())


def noyau(s: str) -> str:
    """Clé de COLLATION : le texte avant la première parenthèse.

    ⚠️ Un index imprimé se collationne sur le patronyme (ou le terme), **pas** sur ce qui suit
    entre parenthèses : `Bernier (Joseph).` peut précéder `Bernier.` sans que ce soit une
    anomalie. Comparer la vedette entière faisait **30,2 % de faux I1** dès que les vedettes ont
    été étendues jusqu'à l'empan du NER (§9.22) — le prénom entrait alors dans la clé. Même
    effet côté matières, où le §9.7 signalait déjà `Aix (Ville d')` avant `Aix (Etablissement…)`.
    """
    return cle_alpha(re.split(r"\(", s, maxsplit=1)[0])


# Tables « matières/sujets » — deux clés propres, le reste des invariants inchangé.
# ⚠️ Ces tables trient MOT À MOT en sautant les mots vides : `Exposition internationale` précède
# `Exposition de Rio`, `Billets de fonds` précède `Billets à ordre`, `Musées nationaux` précède
# `Musées de Paris`. La clé des noms (lettres collées) en faisait autant de faux I1.
# Et le PLURIEL ne compte pas : `Crédits.` précède `Crédit immobilier.`, `Congés.` précède
# `Congé du jeudi…` — chaque mot est ramené au singulier. `en` n'est PAS un mot vide
# (`Femmes en couches` précède `Femmes enceintes`).
MOTS_VIDES = {"de", "du", "des", "d", "l", "la", "le", "les", "a", "au", "aux", "et",
              "pour", "sur", "par", "dans"}


RE_MOT_CAPITALES = re.compile(r"\b[A-ZÀ-Ý][A-ZÀ-Ý'’-]{2,}\b")


def noyau_matieres(s: str) -> str:
    """⚠️ Dans une série de même premier mot, l'imprimé trie sur le mot en CAPITALES :
    `Caisse d'AMORTISSEMENT`, `Caisse de CRÉDIT…`, `Caisse de PRÉVOYANCE…` — on le remonte
    juste après le premier mot."""
    s = re.split(r"\(", re.sub(r"<[^>]+>|[*_#]", "", s), maxsplit=1)[0].strip()
    s = s.replace("œ", "oe").replace("Œ", "Oe").replace("æ", "ae").replace("Æ", "Ae")
    mots = s.split()
    if len(mots) > 1 and not s.isupper():
        caps = [m for m in mots[1:] if RE_MOT_CAPITALES.fullmatch(m.strip(".,;:"))]
        if caps:
            s = " ".join([mots[0]] + caps + [m for m in mots[1:] if m not in caps])
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    mots = re.findall(r"[a-z]+", s.lower())
    return "".join(re.sub(r"(?<=..)[sx]$", "", m) for m in mots if m not in MOTS_VIDES)


def cle_doublon_matieres(s: str) -> str:
    """⚠️ Chiffres GARDÉS : `Lille (1ʳᵉ circ.)` et `Lille (4ᵉ circ.)` sont deux vedettes."""
    s = re.sub(r"<[^>]+>|^[*#\s]+", "", s).strip()
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", s.lower())


# ⚠️ Marqueurs d'ACTE. Sans eux, le motif ci-dessous attrape aussi des items dont le numéro de
# page n'a pas été capté (`— Rapp. au nom de la commission.`, `— Chap. 14.`, `— Amendem. à
# l'art. 3.`) : ce sont des actes tronqués, pas des libellés. Mesuré : ils concentrent 46 des
# 120 entrées du motif brut, presque toutes sous une vedette de personne.
RE_ACTE = re.compile(
    r"\b(adopt|adoption|rejet|dép|dépôt|rapp|amend|parle|retrait|chap|art\.|nommé|présente"
    r"|incident|proposit|renvoi|discuss|lecture|urgence|ordre du jour|demande"
    r"|prise en considér|scrutin|vote|décès|élu|interpell|question)", re.I)


def _n_refs(it: dict) -> int:
    n = len(it["refs"])
    for sg in it["segments"]:
        n += len(sg["refs"])
        for u in sg["unites"]:
            n += len(u["refs"])
    return n


def libelles_candidats(entree: dict, mini: int = 3) -> list[int]:
    """Indices des items qui ressemblent à un **libellé de sous-entrée en ligne** — le motif
    `**Chemins de fer.** — Albi à Alban. — Dép. d'un rapp. …, 89 — Cesson à Nemours. — …`.

    ⚠️ **Le signal est la RÉPÉTITION, pas le candidat isolé** (c'est ce qui distingue ceci du
    §9.18, où le candidat isolé sort à 16 301 pour ~1/3 de vrais et où automatiser fabriquerait
    ~1 400 fausses sous-entrées). Un item sans aucun renvoi suivi d'un item qui en porte est
    ambigu **une fois** ; répété trois fois dans la même entrée, c'est une entrée-matière
    structurée en rubriques. Mesuré sur le corpus : 3 980 entrées à 1-2 candidats (bruit),
    **74 entrées à ≥3 candidats propres, 903 libellés** (`Chemins de fer.`, `Algérie.`,
    `Octrois.`, `Douanes.`, `Vérification de pouvoirs.`, `Cantons et communes.`…).

    ⚠️ Reste un TRI, pas un verdict : on ne promeut rien d'office, le viewer propose le geste
    groupé. Résidu mesuré à l'échantillon : ~1 sur 8 est une lettre-séparateur ou une entrée
    voisine mal absorbée, à ne pas promouvoir.
    """
    its = entree["items"]
    # ⚠️ L'item suivant doit porter un renvoi **ou une référence** : sous `Compagnies de chemins
    # de fer.`, chaque réseau (`— Midi.`, `— Nord.`) est suivi d'un simple `V. *Rachat des
    # chemins de fer.*`, sans numéro. Exiger une référence chiffrée ratait ces entrées-là —
    # 6 entrées / 42 libellés, tous vrais (`Crédits.` → ministères), 0 faux à l'échantillon.
    cand = [i for i, it in enumerate(its)
            if _n_refs(it) == 0 and not it.get("renvoi") and len(it["texte"]) <= 70
            and i + 1 < len(its) and (_n_refs(its[i + 1]) > 0 or its[i + 1].get("renvoi"))
            and not RE_ACTE.search(it["texte"])]
    return cand if len(cand) >= mini else []


def run_hors_ordre(entrees: list[dict], i: int, fenetre: int = 5) -> int:
    """Nombre d'entrées suivant `i` qui CASSENT l'ordre alphabétique, jusqu'à la reprise.

    Sert au geste groupé « ↳ suivantes » du viewer : une rubrique nue (`Questions.`) est suivie
    de ses rubriques-filles, dont les vedettes sont dans un ordre quelconque, puis l'index
    reprend sa marche (`Rabier`, `Raspail`, `Raynal`…). La borne est donc la première entrée
    **≥ la rubrique** qui ouvre une suite croissante — pas un lexique, pas un compte fixe.

    ⚠️ **Ce compte ne vaut RIEN pris seul** : appliqué à toutes les entrées, le motif sort
    6 446 fois (9 %) avec des runs jusqu'à 1 449 — dans une zone déjà non alphabétique (section
    de questions écrites), chaque entrée « ouvre » un run énorme. Il n'est discriminant que
    conjugué à « tête nue » (0 item, 0 sous-entrée, type inconnu) : **4 cas sur tout le corpus**,
    et ce sont exactement les 4 rubriques `QQuestions.` de §9.43. Même leçon qu'au §9.28 — une
    condition isolée est du bruit, c'est la conjonction qui est fiable.
    """
    k0 = cle_alpha(noyau(entrees[i]["vedette"]))
    j = i + 1
    while j < len(entrees):
        k = cle_alpha(noyau(entrees[j]["vedette"]))
        if k >= k0:
            suite = [cle_alpha(noyau(x["vedette"])) for x in entrees[j:j + fenetre]]
            if suite == sorted(suite):
                break
        j += 1
    return j - i - 1


def rubrique_nue(entrees: list[dict], i: int, mini: int = 3) -> int:
    """→ taille du run à rétrograder sous l'entrée `i`, ou 0 si le geste ne s'applique pas."""
    e = entrees[i]
    if e.get("items") or e.get("sous_entrees") or e.get("type") is not None:
        return 0
    n = run_hors_ordre(entrees, i)
    return n if n >= mini else 0


def refs_de(entree: dict) -> list[dict]:
    out = []
    for nd in [entree] + entree["sous_entrees"]:
        for it in nd["items"]:
            out += it["refs"]
            for sg in it["segments"]:
                out += sg["refs"]
                for u in sg["unites"]:
                    out += u["refs"]
    return out


# Un § gras en tête (vedette ratée) ou une tête d'assemblée DANS le texte d'un item.
RE_TETE_DANS_ITEM = re.compile(r"\n\n(?:\*\*[A-ZÉÈÀ][^*\n]{2,80}\*\*(?!\s*[—–]?\s*$)"
                               r"|[*_\s]*(?:Chambre|S[ée]nat)\s*[.,*][^\n]{0,3}(?:\s*[—–]|,\s*p\.))")


def analyser(vol: dict) -> list[dict]:
    flags: list[dict] = []
    entrees = vol["entrees"]
    matieres = vol.get("type_table", "").startswith("matières")
    nyo = noyau_matieres if matieres else noyau
    cles = [nyo(e["vedette"]) for e in entrees]

    def flag(e: dict, code: str, motif: str) -> None:
        flags.append({"section_id": vol["section_id"], "annee": vol["annee"],
                      "assemblee": vol["assemblee"], "ark": vol["ark"],
                      "folio": e["folio"], "entree_id": e["id"],
                      "vedette": e["vedette"][:70], "invariant": code, "motif": motif})

    # I1 — excursion SINGLETON : k[i] casse l'ordre, mais k[i-1] ≤ k[i+1] (les voisines, elles,
    # sont cohérentes) ⇒ c'est bien la vedette du milieu qui est fautive, pas la séquence.
    for i in range(1, len(cles) - 1):
        a, b, c = cles[i - 1], cles[i], cles[i + 1]
        # ⚠️ Matières : 81 % des ruptures opposaient deux vedettes de même début (≥ 4 lettres)
        # — le tri INTERNE d'une série (`Caisse…`, `Hypothèque…`), qui n'est pas alphabétique
        # lettre à lettre. On ne garde que la rupture qui change de début : c'est elle qui
        # désigne une vedette égarée (titre courant, fragment, rubrique prise pour vedette).
        if matieres and a and b and c and not (a <= b <= c) and a <= c:
            x, y = (a, b) if a > b else (b, c)
            if x[:4] == y[:4]:
                continue
        if a and b and c and not (a <= b <= c) and a <= c:
            # ⚠️ Dire QUELLE relation casse : le libellé annonçait toujours « a > b < c », y
            # compris quand la rupture était l'autre (b > c) — on cherche alors le défaut au
            # mauvais endroit.
            rel = f"« {a[:18]} » > « {b[:18]} »" if a > b else f"« {b[:18]} » > « {c[:18]} »"
            flag(entrees[i], "I1", f"hors séquence : {rel}")

    # I3 — renvoi hors plage. Le seuil se calcule PAR SECTION : la pagination annuelle du JO va
    # de ~400 à ~4000 pages selon l'année, un seuil absolu serait absurde.
    vals = sorted(r["valeur"] for e in entrees for r in refs_de(e)
                  if r["type"] == "PAG" and r["valeur"])
    if len(vals) >= 50:
        p99 = vals[int(len(vals) * 0.99)]
        plafond = p99 * 1.25
        for e in entrees:
            for r in refs_de(e):
                if r["type"] == "PAG" and r["valeur"] and r["valeur"] > plafond:
                    flag(e, "I3", f"renvoi {r['valeur']} > plafond {int(plafond)} (p99 {p99})")

    # I4 — ellipse orpheline : un `=` qui n'a aucune tête d'item à hériter. Signature d'une
    # entrée ouverte sur une continuation de la page précédente, mal détachée.
    for e in entrees:
        for nd in [e] + e["sous_entrees"]:
            for it in nd["items"]:
                # ⚠️ I4 ne flague QUE l'absence d'item gouvernant (le nœud s'ouvre sur un
                # `=`) — signature d'une continuation de page mal détachée. Un prédicat
                # simplement inextractible (l'item gouvernant est un fragment sans verbe,
                # 5,3 % des cas) n'est PAS le même défaut et noierait le tri : 292 flags
                # contre 5 818.
                if it["ellipse"] and it.get("sans_gouvernant"):
                    flag(e, "I4", f"« {it['texte'][:44]} »")

    # I9 — entrée SANS TYPE : le NER n'a rien émis sur toute la page (99 pages sans gras où
    # la forge a échoué comme le squelette). L'entrée est reconstruite par la seule typographie,
    # donc son type est inconnu ET son niveau est incertain — sur une page sans gras, un libellé
    # de sous-entrée (`— Andouque. — Dép. …` sous `Cantons et communes.`) est indiscernable
    # d'une vedette. À trancher à l'œil : `→ PER/MAT`, ou `sous-entrée ↑`.
    # ⚠️ Une entrée PROMUE depuis une vedette de personne arrive aussi sans type (le type ne
    # s'hérite que d'un hôte MAT) : le motif est tout autre, le message doit le dire.
    # ⚠️ Tables matières : les entrées muettes y sont typées `MAT` par défaut (builder) ; seule
    # la page SANS GRAS garde un doute, sur le NIVEAU cette fois, d'où I9 sur `typographie`.
    for e in entrees:
        if matieres and e.get("type") is not None and e.get("source_type") == "typographie":
            flag(e, "I9", "page sans gras, typée MAT par défaut — niveau à confirmer")
        elif e.get("type") is None:
            flag(e, "I9", "promue depuis une vedette de personne — type à trancher"
                 if e.get("promue_de") else
                 "rubrique sans relief typographique, jamais annotée par le NER — type à trancher"
                 if e.get("source_type") == "tete_nue" else
                 "page sans gras, NER muet — type et niveau à confirmer")

    # I10 — libellés de SOUS-ENTRÉE EN LIGNE restés items. La typographie ne les distingue pas
    # d'un item (pas d'italique, même cadratin d'ouverture), donc le builder ne peut pas les
    # promouvoir seul ; mais quand le motif se répète dans une entrée, il est reconnaissable.
    # Le viewer y propose une promotion GROUPÉE — un clic pour 18 libellés, pas 18 clics.
    # ⚠️ Tables matières : des libellés qui se RÉPÈTENT (ministères cités dans les actes de
    # chaque assemblée, `Budget de 1918.`) restent items par décision (Mathieu, 2026-10-12 ; règle
    # `inline_repetes_annules` du builder) : ce n'est pas un oubli à signaler.
    for e in entrees:
        c = libelles_candidats(e)
        if c and matieres and sum(n > 1 for n in Counter(
                re.sub(r"^\s*[—\-]\s*|\s*\.\s*$", "", e["items"][i]["texte"]).strip("* .").lower()
                for i in c).values()) >= 3:
            continue
        if c:
            flag(e, "I10", f"{len(c)} libellés en ligne ? « "
                           f"{e['items'][c[0]]['texte'][:34]} », …")

    # I11-I14 — tables matières seulement : petits cas relevés par l'audit du 2026-09-29, rendus
    # visibles au viewer (demande Mathieu) plutôt que signalés au journal, qui est le travail humain
    # et dont les ancres bougeraient à chaque reconstruction de l'arbre.
    if matieres:
        for e in entrees:
            if not e["items"] and not e["sous_entrees"]:
                flag(e, "I11", "entrée vide : ni item ni sous-rubrique")
            for s in e["sous_entrees"]:
                if not s["items"]:
                    flag(e, "I12", f"sous-rubrique sans item : « {s['label'][:40]} »")
            for nd in [e] + e["sous_entrees"]:
                for it in nd["items"]:
                    if it["renvoi"] and not it.get("cibles_renvoi") and not it.get("numeros_renvoi"):
                        flag(e, "I13", f"renvoi sans cible lisible : « {it['texte'][:40]} »")
                    m = RE_TETE_DANS_ITEM.search(it["texte"])
                    if m:
                        flag(e, "I14", f"tête prise dans un item : « {m.group().strip()[:40]} »")
            v = re.sub(r"<[^>]+>", "", e["vedette"]).strip("*_# ")
            if v[:1].islower() or re.search(r"[,;:(]$", v) or len(v) > 120:
                flag(e, "I14", "vedette suspecte (minuscule, ponctuation finale ou > 120 car.)")

    # I5 — entrée sans aucun renvoi NI renvoi « V. » : ni page, ni document, ni cible.
    for e in entrees:
        if not refs_de(e) and not any(
                it["renvoi"] for nd in [e] + e["sous_entrees"] for it in nd["items"]):
            flag(e, "I5", f"{len(e['items'])} item(s), 0 renvoi")

    # I6 — vedette dupliquée dans la section (entrée scindée en deux par une coupure de page).
    vus = defaultdict(list)
    for e in entrees:
        cle = cle_doublon_matieres(e["vedette"]) if matieres else cle_alpha(e["vedette"])
        if cle:
            vus[cle].append(e)
    for k, lot in vus.items():
        if len(lot) > 1:
            for e in lot:
                flag(e, "I6", f"{len(lot)}× dans la section (folios "
                              f"{', '.join(sorted({x['folio'] for x in lot}))})")

    # I8 — continuité alphabétique INTER-PAGES = détecteur de PAGE MANQUANTE. Une page absente
    # fait sauter la chaîne : la dernière vedette de la page N devrait rester ≤ la première de
    # la page N+1. ⚠️ On ne compare que des pages CONSÉCUTIVES et on exige un écart net, sinon
    # on re-flague les micro-inversions de collation que I1 traite déjà.
    par_folio: dict[str, list] = defaultdict(list)
    for e in entrees:
        if nyo(e["vedette"]):
            par_folio[e["folio"]].append(e)
    folios = [p["folio"] for p in vol["pages"] if p["folio"] in par_folio]
    for f1, f2 in zip(folios, folios[1:]):
        n1, n2 = int(f1[1:]), int(f2[1:])
        derniere = nyo(par_folio[f1][-1]["vedette"])
        premiere = nyo(par_folio[f2][0]["vedette"])
        if derniere > premiere and derniere[:3] != premiere[:3]:
            e = par_folio[f2][0]
            trou = " (folios non consécutifs)" if n2 != n1 + 1 else ""
            flag(e, "I8", f"{f1} finit sur « {derniere[:20]} », {f2} ouvre sur "
                          f"« {premiere[:20] } »{trou}")
    return flags


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arbres", type=Path, default=Path("arbres_tables"))
    ap.add_argument("--sortie", type=Path, default=Path("arbres_flags.csv"))
    a = ap.parse_args()

    tous, cnt, pages, entrees = [], Counter(), 0, 0
    for p in sorted(a.arbres.glob("*.json")):
        vol = json.loads(p.read_text(encoding="utf-8"))
        f = analyser(vol)
        tous += f
        pages += vol["n_pages"]
        entrees += len(vol["entrees"])
        for x in f:
            cnt[x["invariant"]] += 1

    with a.sortie.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["section_id", "annee", "assemblee", "ark", "folio",
                                           "entree_id", "vedette", "invariant", "motif"])
        w.writeheader()
        w.writerows(tous)

    print(f"{entrees} entrées sur {pages} pages → {len(tous)} flags "
          f"({len(tous)/max(pages,1):.2f} par page)")
    for k in sorted(cnt):
        print(f"   {k} : {cnt[k]:6d}   ({cnt[k]/max(entrees,1):5.1%} des entrées)")
    print(f"→ {a.sortie}")


if __name__ == "__main__":
    main()

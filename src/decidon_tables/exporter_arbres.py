#!/usr/bin/env python3
"""Exporte des JSON arborés **post-édités**, prêts à être transmis.

⚠️ **Ce qu'on livre n'est PAS `arbres_tables/`.** Ce dossier contient la sortie BRUTE du builder ;
tout le travail humain de relecture vit dans `corrections_arbre/` (journal de patches + instantanés
de gel) et n'est appliqué qu'à la lecture. Livrer l'arbre brut, c'est livrer l'arbre d'avant la
relecture — le mode d'échec le plus coûteux possible ici, puisqu'il est **silencieux** : le fichier
a l'air complet.
→ ce script applique `patches_arbres.appliquer()` et écrit le résultat.

Chaque fichier reçoit un bloc `export` en tête : date, nombre de patches appliqués, pages relues,
patches en quarantaine. Un destinataire doit pouvoir lire, dans le fichier lui-même, ce qui a été
relu et ce qui ne l'a pas été.

Mise en forme du livrable (2026-09-14) — **aucune ne touche au contenu relu** :
  1. `renvoi` / `cibles_renvoi` / `numeros_renvoi` recalculés depuis `texte` (le builder n'extrayait
     la cible que si elle était en italique : 5 293 renvois sur 15 263 sans cible) ;
  2. `segments` et `unites` TOUJOURS présents (un étage unique est une copie de l'étage parent),
     et renvois REMONTÉS à l'entrée et à la sous-entrée (`refs` = tout ce qu'elles contiennent) ;
  3. champs internes retirés (gel, journal, couche de paragraphes…) — liste fermée, voir `CHAMPS` ;
     `debut_page`/`fin_page` livrés sous les noms `offset_debut`/`offset_fin` ; `vedette_corrigee`
     fondue dans `vedette` ; bloc `export` réduit à la date.
  4. (2026-09-29) type `NUM` : le `n° N` qui suit une cible de renvoi (`V. *Questions écrites* :
     n° 804`) est le numéro d'une SUBDIVISION de la rubrique visée, pas un DOC ni une PAG. Les
     `NUM` sont RECONSTRUITS depuis le texte (`reconstruire_num`) : un par numéro, à sa position,
     dans le bon item ; les `source_id` des anciens empans sont gardés.
Les `source_id` sont frappés AVANT l'étape 2 : ceux des exports précédents restent identiques.

Arborescence écrite :
  <sortie>/README.md · index.csv · noms.json · noms_et_matieres.json · matieres_sujets.json (depuis le
  2026-11-02 : les 29 sections matières, chaîne `_diag_matieres/` + `corrections_matieres/`)
  <sortie>/par_section/noms/<section_id>.json · par_section/noms_et_matieres/… · par_section/matieres_sujets/

  python3 scripts/exporter_arbres.py --sortie 2026-11-02_tables_nominatives_1881-1939
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import re
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import patches_arbres as PA  # noqa: E402
from .fill_tables_tree import RE_NUM_RENVOI  # noqa: E402  (même motif que le builder matières)

# ── `source_id` — identifiant opaque et STABLE de chaque nœud ──────────────────────────────────
# Convention du projet (collectif §3.3) : toute entité émise en production porte un `source_id`
# UUID, **frappé une fois et PERSISTÉ, jamais régénéré à la relecture**. C'est la persistance qui
# fait la valeur, pas le hasard.
#
# ⚠️ D'où le choix d'un **UUIDv5 (déterministe)** et non d'un v4 (aléatoire). L'arbre est un
# DÉRIVÉ : il est reconstruit de zéro à chaque passe (builder + NER + patches). Un `uuid4()`
# frappé à la construction serait donc **différent à chaque export** — c'est-à-dire pire qu'un id
# positionnel, parce qu'il *aurait l'air* stable. Mesuré le 2026-08-16 : les `source_id` des
# empans du NER, eux aussi en uuid4, changent intégralement d'une inférence à l'autre
# (0 / 199 986 conservés). Un v4 exigerait un registre sur disque ; un v5 obtient la même
# stabilité **sans état**, à partir d'une clé naturelle.
#
# Clé retenue : `section_id | folio | rang-du-nœud-dans-le-folio | type | texte`.
# ⚠️ Le rang est nécessaire : `(section, folio, vedette)` **n'est pas unique** — 112 entrées de
# l'export sont des homonymes sur une même page (`Rouvier** (Alpes-Maritimes)` deux fois f0164).
# Ce qui INVALIDE un `source_id`, et il faut le dire aux destinataires : une correction du texte
# du nœud, ou un décalage de son rang dans la page. Pas un changement d'offsets, pas un ajout
# d'entrée ailleurs dans la section, pas une re-inférence du NER.
NS_TABLES = uuid.uuid5(uuid.NAMESPACE_URL,
                       "https://decidon/tables-nominatives/arbres")


def source_id(section_id: str, folio: str | None, rang: int, genre: str, texte: str) -> str:
    return str(uuid.uuid5(NS_TABLES, f"{section_id}|{folio}|{rang}|{genre}|{texte}"))


# ⚠️ **Toute ENTITÉ NOMMÉE doit porter un `source_id`** (collectif §3.3 : c'est le contrat de
# l'aval NERoutput2API, où chaque `DetectedEntity` en porte un). Dans l'arbre, les entités
# nommées sont : la VEDETTE — portée par l'entrée elle-même, dont `debut_page`/`fin_page` sont
# exactement l'empan de la vedette —, les `qualites` et la `qualification` (FCT), les `refs`
# (PAG/DOC), et les `personnes`/`fonctions` repérées DANS le texte d'un item.
# Ces trois dernières familles n'étaient pas estampillées (mesuré le 2026-09-07 : 858 personnes,
# 94 fonctions, 2 476 qualifications sans id, seuls trous du corpus).
SOUS_NOEUDS = ("sous_entrees", "items", "segments", "unites", "refs", "qualites",
               "personnes", "fonctions")
SOLO = ("qualification",)          # nœud unique, pas une liste
GENRE = {"unites": "unite", "qualification": "qualification"}
TEXTE = ("vedette", "label", "texte", "brut")


def estampiller(vol: dict) -> int:
    """Frappe un `source_id` sur chaque nœud. → nombre de nœuds estampillés.

    ⚠️ **Le ROLL-UP alias les objets-renvois** (§4 : `item.refs` est l'union EXACTE des refs de
    ses descendants) : le même dict est atteint par deux chemins, était estampillé deux fois,
    gardait le dernier id — et JSON en écrivait deux copies portant le MÊME `source_id`
    (182 sur 1 712 324, dont 170 sur `bpt6k2095584t/f0108`). Ce n'étaient jamais deux renvois
    distincts qui collisionnaient, mais le même vu à deux étages ; reste qu'un id doit désigner
    UNE position. → un objet déjà estampillé est **dédoublé** (copie profonde) à sa seconde
    occurrence, si bien que chaque position écrite reçoit son propre id.
    """
    sid, rangs, n = vol["section_id"], {}, 0
    vus: set[int] = set()

    def marque(nd: dict, genre: str) -> None:
        nonlocal n
        folio = nd.get("folio")
        rangs[folio] = rangs.get(folio, 0) + 1
        txt = next((nd[k] for k in TEXTE if nd.get(k)), "")
        nd["source_id"] = source_id(sid, folio, rangs[folio], genre, txt)
        n += 1
        for k in SOUS_NOEUDS:
            lst = nd.get(k)
            for i, x in enumerate(lst or []):
                if id(x) in vus:                       # alias du roll-up → on dédouble
                    x = copy.deepcopy(x)
                    lst[i] = x
                vus.add(id(x))
                marque(x, GENRE.get(k, k[:-1]))
        for k in SOLO:
            x = nd.get(k)
            if isinstance(x, dict):
                if id(x) in vus:
                    x = copy.deepcopy(x)
                    nd[k] = x
                vus.add(id(x))
                marque(x, GENRE[k])

    for e in vol["entrees"]:
        vus.add(id(e))
        marque(e, "entree")
    return n


def tous_items(vol: dict):
    for e in vol["entrees"]:
        yield from e["items"]
        for se in e["sous_entrees"]:
            yield from se["items"]


# ── 1. Renvois « V. X » — recalculés depuis le texte ───────────────────────────────────────────
# Le builder (`fill_tables_tree.py`) ne prenait pour cible que ce qui était entre `*…*` : mesuré
# le 2026-09-14, 5 293 renvois sur 15 263 (35 %) sortaient sans cible (`**V. Faverney.**`,
# `Voy. Loi n° 231.`), et 871 items portaient `renvoi: true` à tort, la regex n'exigeant pas un
# début de mot (`serv.`, `v.-présid.`). Ces champs sont DÉRIVÉS de `texte`, qu'aucun patch ne
# touche : les recalculer ici ne défait aucune relecture.
# ⚠️ Pas `P. V.` (procès-verbal), pas `Voir` suivi d'une minuscule (« Voir au début de cette
# table la note… »), pas le verbe `voir`.
RE_MARQUE = re.compile(r"(?<![\w.])(?<!P\. )(?:(?:V|Voy|voy|v)\.\s|Voir\s(?![a-zà-ÿ]))")
RE_SUP = re.compile(r"</?sup>")
# `n° 1937`, `n°s 49, 96 et 98`, `Nos 72, 79`, `no 39` : numéro(s) de division de la cible.
RE_NUMEROS = re.compile(r"[\s,:]*\b[Nn](?:°s?|os?)\.?\s*(\d+(?:\s*(?:,|et|à)\s*\d+)*)")
# `Questions écrites : 1297` — numéro sans `n°`, introduit par deux-points.
RE_NUM_DEUX_POINTS = re.compile(r"\s*:\s*(\d+(?:\s*,\s*\d+)*)\s*$")
# `Interpellations, 34, 37` — pages : déjà dans `refs`, retirées de la cible.
RE_PAGES_FIN = re.compile(r"\s*,\s*\d+(?:\s*(?:,|et|à)\s*\d+)*\s*$")
# Renvois RELATIFS, sans cible nommée (`V. ci-après`, `V. pour discuss. n° 40`).
RE_PREFIXE_RELATIF = re.compile(
    r"^(?:pour\s+(?:la\s+)?discuss(?:ion)?\.?|discuss(?:ion)?\.?|pour\s+l'ordre\s+du\s+jour"
    r"(?:\s+au)?|les\s+départements\s+suivants\s*:)\s*")
RE_RELATIF = re.compile(r"^(?:ci-après|ci-dessus|le\s+rapp.*|la\s+note.*|aussi)?$")


def _fin_parenthese(q: str) -> int:
    prof = 0
    for i, c in enumerate(q):
        if c == "(":
            prof += 1
        elif c == ")":
            if prof == 0:
                return i
            prof -= 1
    return len(q)


def analyser_renvois(texte: str, matieres: bool = False) -> tuple[bool, list[str], list[int]]:
    """→ (renvoi, cibles, numéros). Chaque marqueur `V.` ouvre une queue, bornée par le marqueur
    suivant, la parenthèse fermante (si le renvoi était entre parenthèses), la fin de ligne ou un
    `. —` qui ouvre l'acte suivant.
    `matieres` (builder des tables matières seulement ; le livrable noms n'en dépend pas) : une
    cible coupée par une CÉSURE en fin de ligne est recollée (`Inter-` ⏎ `pellations (Chambre)`,
    `*Interpellations (Cham-*` ⏎⏎ `bre)`) — la coupe à la fin de ligne la laissait à `Inter-`.
    Idem à la jointure de deux § d'un même item (double espace : `*Inter-*  *pellations…*`,
    1914 f0134)."""
    if matieres:
        texte = re.sub(r"-[*_]*[ \t]*\n[\s*_]*(?=[a-zà-ÿ])", "", texte)
        texte = re.sub(r"(?<=[a-zà-ÿ])-[*_]*[ \t]{2,}[*_]*(?=[a-zà-ÿ])", "", texte)
    marques = list(RE_MARQUE.finditer(texte))
    cibles, numeros = [], []
    for k, m in enumerate(marques):
        q = texte[m.end(): marques[k + 1].start() if k + 1 < len(marques) else len(texte)]
        avant = texte[:m.start()].rstrip(" *")
        if avant.endswith("("):
            q = q[:_fin_parenthese(q)]
        q = q.split("\n")[0]
        q = re.split(r"\.\s+[—=]", q)[0]
        q = re.sub(r"\s+", " ", RE_SUP.sub("", q).replace("*", "")).strip()
        for n in RE_NUMEROS.finditer(q):
            numeros += [int(x) for x in re.findall(r"\d+", n.group(1))]
        q = RE_NUMEROS.split(q)[0] if RE_NUMEROS.search(q) else q
        q = q.rstrip(" .;")
        d2 = RE_NUM_DEUX_POINTS.search(q)
        if d2:
            numeros += [int(x) for x in re.findall(r"\d+", d2.group(1))]
            q = q[:d2.start()]
        q = RE_PAGES_FIN.sub("", q).rstrip(" .,;:")
        for c in q.split(";"):
            c = RE_PREFIXE_RELATIF.sub("", c.strip(" .,:"))
            if c.count(")") > c.count("("):
                c = c[:c.rfind(")")]
            c = c.strip(" .,:")
            if not RE_RELATIF.match(c):
                cibles.append(c)
    return bool(marques), cibles, numeros


# ── 1 bis. `NUM` — numéro d'une subdivision de la rubrique visée (décision Mathieu 2026-09-29) ─
# `DOC` = un document (`Doc. parl. n° 474`, `Impr. n° …`, `Annexe …`). Tout autre `DOC` était un
# numéro de renvoi : 5 117 questions écrites, 767 interpellations, 54 questions orales… (audit du
# 2026-09-29 sur le livrable du 14/09 : 6 061 sur 10 205). Et 312 `PAG` d'un item de renvoi, qui
# portent `n°` ou un nombre de `numeros_renvoi`. Seule exception vue : `militaires réformés n° 2`
# (une catégorie de réforme, ni renvoi ni document) — laissée telle quelle.
RE_DOC_VRAI = re.compile(r"^[\s(*_]*(?:Doc|Impr|Annexe)", re.I)


def _est_num(r: dict, it: dict) -> bool:
    if r["type"] == "DOC":
        return not RE_DOC_VRAI.match(r["brut"]) and "réformés n°" not in it["texte"]
    if r["type"] == "PAG" and it["renvoi"]:
        vals = set(r.get("valeurs") or [r["valeur"]])
        return bool(re.search(r"[Nn](?:°|os?)\s*\d", r["brut"])
                    or (vals and vals <= set(it["numeros_renvoi"])))
    return False


PERDUS_NUM: list = []     # anciens NUM dont aucun numéro n'a été retrouvé dans le texte (diagnostic)


def _niveaux(it: dict):
    """L'item et ses étages, avec leur nom : après `estampiller`, chacun porte ses COPIES des refs."""
    yield "item", it
    for sg in it["segments"]:
        yield "segment", sg
        for u in sg.get("unites") or []:
            yield "unite", u


def _couvre(nd: dict, folio: str, pos: int) -> bool:
    return any(sp["folio"] == folio and sp["debut_page"] <= pos < sp["fin_page"]
               for sp in nd.get("empans") or [nd])


def reconstruire_num(vol: dict, textes: dict) -> dict:
    """Type `NUM` (décision Mathieu 2026-09-29) : UN renvoi par numéro de subdivision cité après
    une cible (`V. *Questions écrites* : n° 804, 1302`), à sa position exacte, dans l'item qui le
    contient — reconstruit depuis le TEXTE, comme le builder matières (`refs_num`).

    ⚠️ Les empans de la forge étaient faux pour ces numéros : typés DOC (6 059) ou PAG (312),
    commençant souvent au `V.` (3 481), portant plusieurs numéros (154), parfois rangés sur l'item
    d'AVANT (103, l'empan enjambant un cadratin). Et 669 numéros n'avaient aucun empan.
    ⚠️ **Les `source_id` sont gardés** : chaque ancien renvoi (et chacune de ses copies d'étage)
    donne son id au 1ᵉʳ numéro que couvrait son empan ; seuls les numéros sans empan reçoivent un
    id neuf, dérivé de leur nœud. Même principe que `vedette_corrigee` : l'id est frappé AVANT la
    correction. Après quoi `numeros_renvoi` = exactement les valeurs des `NUM` de l'item.
    """
    cpt = {"num_repris": 0, "num_neufs": 0, "num_sans_numero_retrouve": 0,
           "renvois_sans_V_marques": 0, "num_items": 0}
    items = list(tous_items(vol))
    anciens, porteurs = [], set()
    for it in items:
        cles = {(r["folio"], r["debut_page"], r["type"]) for r in it["refs"] if _est_num(r, it)}
        if not cles:
            continue
        porteurs.add(id(it))
        copies: dict = {}        # clé → [(niveau, nœud, ref)] : chaque copie, là où elle vivait
        for niv, nd in _niveaux(it):
            garde = []
            for r in nd["refs"]:
                k = (r["folio"], r["debut_page"], r["type"])
                (copies.setdefault(k, []).append((niv, nd, r)) if k in cles else garde.append(r))
            nd["refs"] = garde
        for k, c in copies.items():
            anciens.append({"item": it, "copies": {niv: r for niv, _, r in reversed(c)},
                            "places": c, "r": next(r for niv, _, r in c if niv == "item")})
    # ⚠️ L'item SUIVANT aussi, quand un ancien empan y déborde : `— V. Monopole du pavillon. —
    # Questions écrites : n° 1968` — le numéro vit dans le 2ᵉ item, qui n'a pas de `V.`.
    for a0 in anciens:
        r = a0["r"]
        for it in items:
            if any(sp["folio"] == r["folio"] and sp["debut_page"] < r["fin_page"]
                   and r["debut_page"] < sp["fin_page"] for sp in it.get("empans") or [it]):
                porteurs.add(id(it))
    # numéros cités, item par item
    nouveaux = []
    for it in items:
        if not (it["renvoi"] or id(it) in porteurs):
            continue
        exclus = {(r["folio"], i) for r in it["refs"] for i in range(r["debut_page"], r["fin_page"])}
        vu_marque = not it["renvoi"]
        for sp in it.get("empans") or [it]:
            md, d, f = textes[sp["folio"]], sp["debut_page"], sp["fin_page"]
            if not vu_marque:
                m = RE_MARQUE.search(md, d, f)
                if not m:
                    continue
                d, vu_marque = m.start(), True
            for m in RE_NUM_RENVOI.finditer(md, d, f):
                for n in re.finditer(r"\d+", m.group(1)):
                    pos = m.start(1) + n.start()
                    if pos < f and (sp["folio"], pos) not in exclus:
                        nouveaux.append({"item": it, "folio": sp["folio"], "pos": pos,
                                         "txt": n.group(), "copies": None})
    # chaque ancien donne ses ids au 1ᵉʳ numéro de son empan
    for a in anciens:
        r = a["r"]
        cand = [n for n in nouveaux if n["copies"] is None and n["folio"] == r["folio"]
                and r["debut_page"] <= n["pos"] < r["fin_page"]]
        if cand:
            cand[0]["copies"] = a["copies"]
            cpt["num_repris"] += 1
        else:                  # numéro introuvable dans le texte : on garde l'ancien, retypé
            cpt["num_sans_numero_retrouve"] += 1
            for _, nd, r0 in a["places"]:
                nd["refs"].append({**r0, "type": "NUM"})
            PERDUS_NUM.append((vol["section_id"], r["folio"], r["brut"], a["item"]["texte"][:90]))
    for n in nouveaux:
        it, c = n["item"], n["copies"] or {}
        cpt["num_repris" if n["copies"] else "num_neufs"] += 0 if n["copies"] else 1
        # l'item, puis LE segment qui contient le numéro, puis L'unité de ce segment (un seul de
        # chaque : des étages voisins peuvent se toucher, et le numéro serait compté deux fois)
        chemin = [("item", it)]
        sg = next((x for x in it["segments"] if _couvre(x, n["folio"], n["pos"])), None)
        if sg is not None:
            chemin.append(("segment", sg))
            u = next((x for x in sg.get("unites") or [] if _couvre(x, n["folio"], n["pos"])), None)
            if u is not None:
                chemin.append(("unite", u))
        for niv, nd in chemin:
            modele = c.get(niv)
            nd["refs"].append({
                "source_id": modele["source_id"] if modele else str(uuid.uuid5(
                    NS_TABLES, f"{nd['source_id']}|num|{n['folio']}|{n['pos']}")),
                "brut": n["txt"], "type": "NUM", "valeur": int(n["txt"]), "valeur_fin": None,
                "source": modele.get("source", "ner") if modele else "regle",
                "folio": n["folio"], "debut_page": n["pos"], "fin_page": n["pos"] + len(n["txt"]),
                "seance": None})
    for it in items:
        for _, nd in _niveaux(it):
            nd["refs"].sort(key=lambda r: (r["folio"], r["debut_page"]))
        nums = [r["valeur"] for r in it["refs"] if r["type"] == "NUM"]
        it["numeros_renvoi"] = nums
        if nums:
            cpt["num_items"] += 1
            if not it["renvoi"]:       # `— Questions écrites : n° 1303, …` sans `V.` répété
                it["renvoi"] = True
                it["cibles_renvoi"] = it["cibles_renvoi"] or analyser_renvois(
                    "V. " + re.sub(r"^[\s—–*_-]*", "", it["texte"]))[1]
                cpt["renvois_sans_V_marques"] += 1
    return cpt


def renvois_matieres_livres(vol: dict) -> dict:
    """Tables matières : renvois du builder gardés (cf. `main`). `numeros_renvoi` = exactement
    les valeurs des `NUM` de l'item (contrat du README, comme pour les noms) : absent des items
    créés par un patch, et différent pour 12 items sur 145 917 (le builder le lisait dans la
    cible, `refs_num` dans le texte)."""
    cpt = {"renvois": 0, "cibles": 0, "sans_cible": 0}
    for it in tous_items(vol):
        it["numeros_renvoi"] = [r["valeur"] for r in it["refs"] if r["type"] == "NUM"]
        cpt["renvois"] += bool(it["renvoi"])
        cpt["cibles"] += len(it["cibles_renvoi"])
        cpt["sans_cible"] += bool(it["renvoi"]) and not it["cibles_renvoi"]
    return cpt


def recalculer_renvois(vol: dict) -> dict:
    cpt = {"renvois": 0, "cibles": 0, "sans_cible": 0}
    for it in tous_items(vol):
        it["renvoi"], it["cibles_renvoi"], it["numeros_renvoi"] = analyser_renvois(it["texte"])
        cpt["renvois"] += it["renvoi"]
        cpt["cibles"] += len(it["cibles_renvoi"])
        cpt["sans_cible"] += it["renvoi"] and not it["cibles_renvoi"]
    return cpt


# ── 2. Étages toujours présents ───────────────────────────────────────────────────────────────
# Le builder n'expose un étage que s'il subdivise (71 % des items sans `segments`, 37 810
# segments sans `unites`) : un consommateur devait donc chercher les renvois « au niveau le plus
# fin QUI EXISTE ». Demande 2026-09-14 : l'étage unique est une COPIE de son parent, si bien que
# les renvois se lisent toujours sur les unités.
# ⚠️ Les copies reçoivent un id DÉRIVÉ de leur parent, pas un rang : ajouter des nœuds dans la
# numérotation par folio décalerait tous les `source_id` déjà transmis.
COPIE = ("texte", "folio", "debut_page", "fin_page", "empans", "ellipse", "tete_heritee")


def _copie_etage(parent: dict, genre: str) -> dict:
    psid = parent["source_id"]
    d = {k: copy.deepcopy(parent[k]) for k in COPIE if k in parent}
    d["source_id"] = str(uuid.uuid5(NS_TABLES, f"{psid}|copie|{genre}"))
    d["refs"] = [{**copy.deepcopy(r),
                  "source_id": str(uuid.uuid5(NS_TABLES, f"{psid}|copie|{genre}|{r['source_id']}"))}
                 for r in parent["refs"]]
    if genre == "segment":
        d["unites"] = []
    return d


def completer_etages(vol: dict) -> dict:
    cpt = {"segments_copies": 0, "unites_copiees": 0}
    for it in tous_items(vol):
        if not it["segments"]:
            it["segments"] = [_copie_etage(it, "segment")]
            cpt["segments_copies"] += 1
        for sg in it["segments"]:
            if not sg["unites"]:
                sg["unites"] = [_copie_etage(sg, "unite")]
                cpt["unites_copiees"] += 1
    return cpt


# ── 2 quater. Renvois d'item absents de ses unités ───────────────────────────────────────────
# Le roll-up exige `item.refs` = renvois de ses segments = renvois de ses unités. Mesuré le
# 2026-09-14 : vrai pour 237 449 items sur 237 450. L'exception (`Interpellations.` 1911 chambre,
# f0153, `N° 8.`) : `… communicat., 51; fixat. 2267.**` — le renvoi `2267` est bien DANS la
# 2ᵉ unité par sa position, mais la reconstruction de l'item par un patch ne l'y a pas rangé.
# → tout renvoi d'item absent des unités est rangé dans le segment et l'unité dont l'empan le
# contient (même règle positionnelle que le builder). Ne crée rien : ne fait que descendre un
# renvoi déjà présent dans l'item. Id dérivé du nœud qui le reçoit.
def _contient(nd: dict, r: dict) -> bool:
    for sp in nd.get("empans") or [nd]:
        if sp["folio"] == r["folio"] and sp["debut_page"] <= r["debut_page"] < sp["fin_page"]:
            return True
    return False


def ranger_refs_orphelines(vol: dict) -> dict:
    cpt = {"refs_rangees": 0}
    cle = lambda r: (r["folio"], r["debut_page"], r["fin_page"], r["brut"])  # noqa: E731
    for it in tous_items(vol):
        dans_unites = {cle(r) for sg in it["segments"] for u in sg["unites"] for r in u["refs"]}
        for r in it["refs"]:
            if cle(r) in dans_unites:
                continue
            for sg in it["segments"]:
                if not _contient(sg, r):
                    continue
                for nd in [sg] + [u for u in sg["unites"] if _contient(u, r)][:1]:
                    if cle(r) not in {cle(x) for x in nd["refs"]}:
                        nd["refs"].append({**copy.deepcopy(r), "source_id": str(uuid.uuid5(
                            NS_TABLES, f"{nd['source_id']}|rangee|{r['source_id']}"))})
                        nd["refs"].sort(key=lambda x: (x["folio"], x["debut_page"]))
                cpt["refs_rangees"] += 1
                break
    return cpt


# ── 2 bis. Renvois remontés à l'entrée et à la sous-entrée ────────────────────────────────────
# Demande 2026-09-14 : le recouvrement (roll-up) vaut désormais PARTOUT pour les renvois —
# `entree.refs` et `sous_entree.refs` = tous les renvois de ce qu'elles contiennent, dans l'ordre
# du texte. Un seul accès répond à « toutes les pages où X est cité ». Les ITEMS, eux, ne sont pas
# dupliqués : un acte vit à un seul endroit (entrée OU sous-entrée).
# ⚠️ Source = les renvois des UNITÉS (le niveau le plus fin, toujours présent après §2), pas
# `item.refs` : c'est la règle de lecture qu'on donne au destinataire, on s'y tient.
# ⚠️ Ids dérivés du nœud porteur et du renvoi d'unité, jamais d'un rang (cf. §2).
def _remonter(porteur: dict, items: list[dict]) -> int:
    psid = porteur["source_id"]
    porteur["refs"] = [
        {**copy.deepcopy(r),
         "source_id": str(uuid.uuid5(NS_TABLES, f"{psid}|remontee|{r['source_id']}"))}
        for it in items for sg in it["segments"] for u in sg["unites"] for r in u["refs"]]
    return len(porteur["refs"])


def remonter_renvois(vol: dict) -> dict:
    cpt = {"refs_entrees": 0, "refs_sous_entrees": 0}
    for e in vol["entrees"]:
        for se in e["sous_entrees"]:
            cpt["refs_sous_entrees"] += _remonter(se, se["items"])
        cpt["refs_entrees"] += _remonter(
            e, e["items"] + [it for se in e["sous_entrees"] for it in se["items"]])
    return cpt


# ── 2 ter. Une seule vedette ───────────────────────────────────────────────────────────────────
# `vedette_corrigee` (graphie rectifiée par un relecteur, 37 entrées) remplace `vedette` à la
# livraison : un destinataire n'a pas à choisir entre deux libellés. Coût assumé : pour ces 37,
# `md[offset_debut:offset_fin]` ne redonne plus exactement la vedette (dit dans le README).
def fondre_vedettes(vol: dict) -> None:
    for e in vol["entrees"]:
        if e.get("vedette_corrigee"):
            e["vedette"] = e.pop("vedette_corrigee")


# ── 3. Champs livrés — liste FERMÉE ────────────────────────────────────────────────────────────
# Ce qui est livré est exactement ce que documente `scripts/exporter_arbres_README.md` (copié en
# `README.md` dans l'export), dans cet ordre. Le reste
# est de la cuisine de production (gel, journal, couche de paragraphes, compteurs du builder
# d'AVANT relecture) : retiré. ⚠️ Un champ inconnu ARRÊTE l'export — sinon un champ ajouté au
# builder disparaîtrait du livrable en silence, ou y entrerait sans être documenté.
EMPAN = ["folio", "debut_page", "fin_page"]
# ⚠️ Noms INTERNES (builder, patches, viewer) → noms LIVRÉS. `debut_page` se lisait « numéro de
# page », alors qu'un renvoi `PAG` en porte justement un : ce sont des positions en caractères
# dans le `.md` du folio (décision Mathieu 2026-09-14). Renommés à la sortie seulement.
RENOMME = {"debut_page": "offset_debut", "fin_page": "offset_fin"}
REF = ["source_id", "brut", "type", "valeur", "valeurs", "valeur_fin", "sans_numero", "source",
       *EMPAN, "empans"]
# ⚠️ Contrat collectif §3.3 : toute ENTITÉ NOMMÉE porte un `source_id`. Une qualité est une
# fonction (FCT) repérée par le NER → elle garde le sien. La qualification n'est qu'une zone de
# texte brut, pas une entité → livrée SANS id (décision Mathieu 2026-09-14). Elle reste estampillée
# en interne : le rang par folio ne doit pas bouger, sinon les ids des autres nœuds changeraient.
NOEUD_TEXTE = ["source_id", "texte", *EMPAN, "empans", "ellipse", "tete_heritee"]
CHAMPS = {
    "section": ["export", "section_id", "ark", "annee", "assemblee", "type_table",
                "folio_premier", "folio_dernier", "n_pages_attendues", "n_pages",
                "pages_manquantes", "pages_exclues", "pages", "entrees"],
    "page": ["folio", "car", "sans_gras"],
    "page_exclue": ["folio", "verdict", "categorie"],
    "page_manquante": ["folio", "motif"],
    "entree": ["id", "source_id", "vedette", "type", "source_type",
               *EMPAN, "empans", "qualification", "qualites", "refs", "sous_entrees", "items"],
    "qualification": ["texte", *EMPAN, "empans"],
    "qualite": ["source_id", "texte", "source", *EMPAN, "empans"],
    "sous_entree": ["source_id", "label", "numero", "assemblee", *EMPAN, "empans",
                    "refs", "items"],
    # `numero`, `assemblee`, `assemblee_precision`, `legislature` : tables MATIÈRES seulement
    # (absents des items des noms, donc rien n'y change — un champ absent n'est pas écrit).
    "item": [*NOEUD_TEXTE, "sans_gouvernant", "renvoi", "cibles_renvoi",
             "numeros_renvoi", "numero", "assemblee", "assemblee_precision", "legislature",
             "refs", "segments"],
    "segment": [*NOEUD_TEXTE, "refs", "unites"],
    "unite": [*NOEUD_TEXTE, "refs"],
    "ref": REF,
    "empan": EMPAN,
}
RETIRES = {
    # 2026-09-14 (Mathieu) : plus aucune trace de production dans les fichiers — le bloc `export`
    # ne garde que la date ; `rendu` (typographie) retiré ; `vedette_corrigee` fondue dans
    # `vedette` (cf. `fondre_vedettes`).
    # ⚠️ `personnes` / `fonctions` d'item retirés : mesuré, 857 des 858 « personnes » et une bonne
    # part des « fonctions » sont en TÊTE DE PARAGRAPHE — des vedettes (ou bouts de vedette) que la
    # segmentation a laissées dans un item, pas des personnes citées dans l'acte.
    "section": {"statut", "source_ocr", "car_flux", "sha1_flux", "regle_flux", "qc",
                "stats_paragraphes", "paragraphes", "sources_entites", "stats_arbre",
                "pages_relues", "patches_appliques", "patches_quarantaine", "patches_reancres",
                "patches_tours", "pages_gelees", "gels_a_reprendre"},
    "page": {"debut_flux", "fin_flux", "hors_index", "verdict", "n_paragraphes", "relue"},
    "entree": {"lettre", "paragraphes", "patchs", "promue_de", "fusions", "notes", "valide",
               "signalements", "rendu", "vedette_corrigee"},
    "sous_entree": {"paragraphes", "inline", "retrogradee", "origine", "manuelle", "rendu"},
    "item": {"issu_sous_entree", "origine", "tete_entree", "_queue", "personnes", "fonctions"},
    "qualification": {"source_id"},
    "segment": set(), "unite": set(), "ref": {"seance"},
}
ENFANTS = {  # niveau → {champ: niveau de l'enfant}
    "section": {"pages": "page", "pages_exclues": "page_exclue",
                "pages_manquantes": "page_manquante", "entrees": "entree"},
    "entree": {"qualification": "qualification", "qualites": "qualite",
               "refs": "ref", "sous_entrees": "sous_entree", "items": "item",
               "empans": "empan"},
    "sous_entree": {"refs": "ref", "items": "item", "empans": "empan"},
    "item": {"refs": "ref", "segments": "segment", "empans": "empan"},
    "segment": {"refs": "ref", "unites": "unite", "empans": "empan"},
    "unite": {"refs": "ref", "empans": "empan"},
    "ref": {"empans": "empan"}, "qualification": {"empans": "empan"},
    "qualite": {"empans": "empan"},
}


def livrer(nd: dict, niveau: str, chemin: str) -> dict:
    inconnus = set(nd) - set(CHAMPS[niveau]) - RETIRES.get(niveau, set())
    if inconnus:
        raise SystemExit(f"champ(s) non documenté(s) {sorted(inconnus)} au niveau `{niveau}` "
                         f"({chemin}) : l'ajouter à CHAMPS (et au README) ou à RETIRES")
    out = {}
    for k in CHAMPS[niveau]:
        if k not in nd:
            continue
        v, enf = nd[k], ENFANTS.get(niveau, {}).get(k)
        if enf and isinstance(v, list):
            v = [livrer(x, enf, f"{chemin}/{k}") for x in v]
        elif enf and isinstance(v, dict):
            v = livrer(v, enf, f"{chemin}/{k}")
        out[RENOMME.get(k, k)] = v
    return out


def compter_ids(nd, ids: list) -> None:
    if isinstance(nd, dict):
        if "source_id" in nd:
            ids.append(nd["source_id"])
        for v in nd.values():
            compter_ids(v, ids)
    elif isinstance(nd, list):
        for v in nd:
            compter_ids(v, ids)


# ── Rangement ─────────────────────────────────────────────────────────────────────────────────
# Un fichier groupé PAR TYPE de table (demande 2026-09-14) : les tables « noms » et « noms et
# matières » n'ont pas la même population d'entrées (PER seul contre MAT majoritaire).
DOSSIER_TYPE = {"noms": "noms", "noms et matières": "noms_et_matieres",
                "matières/sujets": "matieres_sujets"}
INDEX = ["section_id", "type_table", "ark", "annee", "assemblee", "pages", "entrees", "fichier"]


def ecrire_perimetre(racine: Path, lignes: list[dict], quand: str,
                     tous_types: bool = False) -> None:
    """Écrit `index.csv` et un JSON groupé par type, en CONCATÉNANT les fichiers de section déjà
    écrits : un groupé fait ~700 Mo, le tenir en mémoire sous forme d'objets Python coûterait
    plusieurs Go."""
    with (racine / "index.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=INDEX)
        w.writeheader()
        w.writerows(lignes)
    for typ, dossier in DOSSIER_TYPE.items():
        grp = [x for x in lignes if x["type_table"] == typ]
        # ⚠️ Au périmètre complet, un type SANS section garde quand même sa place (fichier à
        # `sections: []` + dossier vide) : l'arborescence du livrable ne change pas quand les
        # tables « matières/sujets » arriveront. Pas sur un export filtré (--arks/--sections).
        if not grp and not tous_types:
            continue
        (racine / "par_section" / dossier).mkdir(parents=True, exist_ok=True)
        tete = {"quand": quand, "type_table": typ, "sections": len(grp),
                "pages": sum(x["pages"] for x in grp), "entrees": sum(x["entrees"] for x in grp)}
        with (racine / f"{dossier}.json").open("w", encoding="utf-8") as f:
            f.write('{\n "export": ' + json.dumps(tete, ensure_ascii=False) + ',\n "sections": [\n')
            for i, x in enumerate(grp):
                f.write((",\n" if i else "") + (racine / x["fichier"]).read_text(encoding="utf-8"))
            f.write("\n ]\n}\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arbres", type=Path, default=Path("arbres_tables"))
    ap.add_argument("--corrections", type=Path, default=Path("corrections_arbre"))
    ap.add_argument("--sortie", type=Path, required=True)
    ap.add_argument("--readme", type=Path, default=Path(__file__).resolve().parent / "exporter_arbres_README.md")
    ap.add_argument("--arks", nargs="*", default=[], help="Filtre par ARK (préfixe du section_id).")
    ap.add_argument("--sections", nargs="*", default=[], help="Filtre par section_id exact.")
    ap.add_argument("--horodatage", default=None, help="ISO ; défaut = maintenant.")
    ap.add_argument("--ocr-root", type=Path, default=Path("ocr_tables_propre"),
                    help="texte des pages : les NUM se relisent dans le .md (étape 4)")
    # ⚠️ Tables « matières/sujets » (2026-11-02) : leur chaîne est À PART —
    # arbres `_diag_matieres/arbres`, journal `corrections_matieres/`, texte
    # `ocr_tables_propre_matieres/`. `--sans-matieres` redonne l'export d'avant.
    ap.add_argument("--arbres-matieres", type=Path, default=Path("_diag_matieres/arbres"))
    ap.add_argument("--corrections-matieres", type=Path, default=Path("corrections_matieres"))
    ap.add_argument("--ocr-root-matieres", type=Path, default=Path("ocr_tables_propre_matieres"))
    ap.add_argument("--sans-matieres", action="store_true")
    a = ap.parse_args()

    if a.sortie.exists():
        raise SystemExit(f"{a.sortie} existe déjà : un export ne s'écrase pas (nouveau dossier)")
    quand = a.horodatage or datetime.now(timezone.utc).isoformat(timespec="seconds")
    garde = lambda p: ((not a.arks and not a.sections)  # noqa: E731
                       or p.stem.split("_")[0] in a.arks or p.stem in a.sections)
    choisies = [(p, a.corrections, a.ocr_root) for p in sorted(a.arbres.glob("*.json")) if garde(p)]
    # Matières : une section n'est livrée que si elle a un JOURNAL (= elle a été corrigée).
    # Écarte `bpt6k6501550b_f0269-f0350` (annexe « Questions écrites » 1925, hors périmètre :
    # ses folios ont été effacés, l'arbre est vide).
    if not a.sans_matieres:
        choisies += [(p, a.corrections_matieres, a.ocr_root_matieres)
                     for p in sorted(a.arbres_matieres.glob("*.json"))
                     if garde(p) and (a.corrections_matieres / f"{p.stem}.jsonl").exists()]
    if not choisies:
        raise SystemExit("aucune section ne correspond au filtre (rien n'a été écrit)")

    lignes = []
    tot = {"entrees": 0, "pages": 0, "relues": 0, "quarantaine": 0, "renvois": 0, "cibles": 0,
           "sans_cible": 0, "segments_copies": 0, "unites_copiees": 0, "refs_entrees": 0,
           "refs_sous_entrees": 0, "refs_rangees": 0, "ids": 0, "num_repris": 0, "num_neufs": 0,
           "num_sans_numero_retrouve": 0, "renvois_sans_V_marques": 0, "num_items": 0}
    for p, corrections, ocr_root in choisies:
        sid = p.stem
        patches = PA.lire(corrections, sid)
        vol, quar, actifs = PA.appliquer(json.loads(p.read_text(encoding="utf-8")),
                                         patches, PA.lire_gel(corrections, sid))
        typ = vol.get("type_table")
        if typ not in DOSSIER_TYPE:
            raise SystemExit(f"{sid} : type de table inconnu {typ!r} (compléter DOSSIER_TYPE)")
        relues = sorted(vol.get("pages_relues", []))
        estampiller(vol)                     # ⚠️ AVANT les copies d'étages, cf. §2
        textes = {pg["folio"]: (ocr_root / vol["ark"] / pg["folio"] / f"{pg['folio']}.md")
                  .read_text(encoding="utf-8") for pg in vol["pages"]}
        # ⚠️ Tables MATIÈRES : renvois et `NUM` sont DÉJÀ ceux du builder (`renvois_matieres` :
        # un `V.` gouverne toute la liste de son §, cible lue sur un mot coupé, titres de loi
        # écartés), relus par Mathieu. Le recalcul « noms » (item par item, `V.` exigé) les
        # défaisait ; le refaire avec la règle matières sur l'arbre PATCHÉ aussi (mesuré le
        # 2026-11-02 : 87 cibles changées, en majorité perdues, les patches ayant déplacé les
        # items autour des chaînes). On garde donc ceux du builder.
        if vol.get("type_table") == "matières/sujets":
            renv = renvois_matieres_livres(vol)
        else:
            renv = {**recalculer_renvois(vol), **reconstruire_num(vol, textes)}
        for k, v in {**renv,
                     **completer_etages(vol),
                     **ranger_refs_orphelines(vol), **remonter_renvois(vol)}.items():
            tot[k] += v
        fondre_vedettes(vol)                 # après estampiller : l'id suit la vedette OCR
        # ⚠️ Plus de traçabilité de production dans le fichier (patches, relecture) : elle reste
        # affichée ci-dessous à la console, et vit dans corrections_arbre/.
        vol["export"] = {"quand": quand}
        out = livrer(vol, "section", sid)
        ids: list[str] = []
        compter_ids(out["entrees"], ids)
        if len(ids) != len(set(ids)):
            raise SystemExit(f"{sid} : {len(ids) - len(set(ids))} source_id en collision")
        tot["ids"] += len(ids)
        texte = json.dumps(out, ensure_ascii=False, indent=1)

        rel = f"par_section/{DOSSIER_TYPE[typ]}/{sid}.json"
        ligne = {"section_id": sid, "type_table": typ, "ark": out.get("ark"),
                 "annee": out.get("annee"), "assemblee": out.get("assemblee"),
                 "pages": len(out["pages"]), "entrees": len(out["entrees"]), "fichier": rel}
        (a.sortie / rel).parent.mkdir(parents=True, exist_ok=True)
        (a.sortie / rel).write_text(texte, encoding="utf-8")
        lignes.append(ligne)
        tot["entrees"] += ligne["entrees"]
        tot["pages"] += ligne["pages"]
        tot["relues"] += len(relues)
        tot["quarantaine"] += len(quar)

    ecrire_perimetre(a.sortie, lignes, quand, tous_types=not (a.arks or a.sections))
    if PERDUS_NUM:
        with (a.sortie.parent / f"{a.sortie.name}_NUM_sans_numero.tsv").open("w", encoding="utf-8") as f:
            f.writelines("\t".join(map(str, x)) + "\n" for x in PERDUS_NUM)
    shutil.copyfile(a.readme, a.sortie / "README.md")

    print(f"{len(choisies)} sections → {a.sortie}/")
    print(f"   {tot['pages']} pages dont {tot['relues']} relues "
          f"({100 * tot['relues'] / max(tot['pages'], 1):.0f} %) · {tot['entrees']} entrées "
          f"· {tot['quarantaine']} patch(s) en quarantaine · {tot['ids']} source_id")
    print(f"   renvois : {tot['renvois']} items · {tot['cibles']} cibles · "
          f"{tot['sans_cible']} renvois relatifs sans cible nommée")
    print(f"   NUM (numéro de subdivision de la rubrique visée) : {tot['num_repris']} repris d'un ancien "
          f"empan · {tot['num_neufs']} neufs · {tot['num_sans_numero_retrouve']} ancien(s) sans "
          f"numéro retrouvé · {tot['num_items']} items · {tot['renvois_sans_V_marques']} renvois "
          f"sans `V.` marqués")
    print(f"   étages copiés : {tot['segments_copies']} segments · {tot['unites_copiees']} unités")
    print(f"   renvois remontés : {tot['refs_entrees']} aux entrées · "
          f"{tot['refs_sous_entrees']} aux sous-entrées · {tot['refs_rangees']} renvoi(s) d'item "
          f"rangé(s) dans leur unité")


if __name__ == "__main__":
    main()

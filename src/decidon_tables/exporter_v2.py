#!/usr/bin/env python3
"""Export v2 des tables du JO : clés en anglais, structure CUMULATIVE, un JSON par table annuelle.

Décisions de format : `PROPOSITION_FORMAT_V2.md` (2026-11-10). Le contenu relu est celui de
l'export v1 (`exporter_arbres.py`) : même arbre patché, mêmes `uuid` (= anciens `source_id`), mêmes
renvois recopiés à chaque étage — mais un renvoi recopié garde UN SEUL `uuid`, celui de sa copie la
plus basse (membre de phrase) : `partager_renvois`. Ce script AJOUTE trois couches sous l'arbre et
renomme les clés :

    pages[]                         couche 1-3, une par folio
      ocr.raw_markdown              sortie brute de Chandra OCR 2 (CLI), avant tout nettoyage
      blocks[]                      paragraphes du texte NETTOYÉ (ceux du squelette du builder)
      removed[]                     ce que le nettoyage a retiré, avec sa raison
      entities[]                    entités NER (règles) et gold, positionnées dans les blocs
    structured.entries[]            couche 4 : l'arbre relu (entrées → … → subsentences → locators)

⚠️ Toute position est `{block, folio, start, end}` dans le `content` du bloc (convention du JSON
Zenodo/NER). Une position v1 (offset dans la page) est découpée sur les blocs qu'elle traverse ;
les blancs de bord et ceux qui séparent deux blocs ne sont pas couverts.

⚠️ Le nettoyage est REJOUÉ page par page (mêmes fonctions que `nettoyer_corpus_ocr.py`) pour
retrouver ce qui a été retiré ; le texte obtenu est comparé au `.md` propre du corpus, et la page
est signalée s'il diffère (les positions, elles, sont toujours celles du corpus propre).

Chemins : voir `disposition.py`. Normalement lancé par `decidon-tables run` ; à la main :

  decidon-tables export --entrees <entrées> --travail <travail> --sortie <dossier neuf>
"""
from __future__ import annotations

import argparse
import bisect
import csv
import difflib
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from . import disposition as DP
from . import exporter_arbres as EX
from . import patches_arbres as PA
from .fill_tables_tree import charger_gold
from .nettoyage_tables import (appliquer, charger_fantomes, charger_troncatures,
                               finaliser, zones_a_retirer)
from .nettoyer_corpus_ocr import (retirer_entete_colonne, retirer_pied_colonne,
                                  retirer_titres_courants)

FORMAT = "decidon_tables_v2"
NS = EX.NS_TABLES

TYPE_DIR = {"noms": "names", "noms et matières": "names_and_subjects",
            "matières/sujets": "subjects"}
ASSEMBLY = {"chambre": "chamber", "sénat": "senate", "assemblée nationale": "national_assembly",
            "chambre et sénat": "chamber_and_senate", None: None}
ORIGIN = {"ner": "ner", "gold": "gold", "manuel": "manual", "regle": "rule"}
TYPE_ORIGIN = {"ner": "ner", "gold": "gold", "manuel": "manual", "typographie": "typography",
               "vedette_muette": "silent_heading", "tete_nue": "bare_heading"}
REASON = {"image": "image_description", "entete": "running_header", "nota": "editorial_note",
          "parasite": "adjacent_page_column", "fragments": "adjacent_page_column",
          "boucle": "ocr_loop", "fantome": "ocr_hallucination"}
CATEGORY = {"autre_table": "other_table", "sans_vedette": "no_heading", "grille": "grid"}
DECISION = {"a_part": "set_aside", "ecarter": "discarded"}
LOCATOR_LABELS = {"PAG", "DOC", "NUM"}



def uid(*parts) -> str:
    return str(uuid.uuid5(NS, "|".join(map(str, parts))))


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def sans_markup(s: str) -> str:
    """Pour le contrôle seulement : libellé nettoyé (`Agriculture.`) vs texte imprimé (`— *Agriculture.*`)."""
    return re.sub(r"[\s*_—–-]+", "", s or "")


# ── Couche 1-2 : OCR brut, nettoyage rejoué, blocs ───────────────────────────────────────────
class Nettoyage:
    """`conf` : `racines` (OCR page entière, par ordre de priorité), `colonnes`, `troncatures`,
    `fantomes` (chemins ou None) et les réglages `disposition.NETTOYAGE` de la famille."""

    def __init__(self, conf: dict):
        self.racines = [Path(r) for r in conf["racines"] if Path(r).is_dir()]
        self.colonnes = Path(conf["colonnes"])
        self.conf = conf
        self.troncatures = charger_troncatures(str(conf["troncatures"]))
        self.fantomes = charger_fantomes(str(conf["fantomes"]) if conf["fantomes"] else "")

    def _fichiers(self, ark, folio):
        d = self.colonnes / ark / folio
        if d.is_dir():
            bouts = sorted(p for p in d.iterdir() if p.suffix == ".md")
            if bouts:
                return "columns", bouts
        for r in self.racines:
            p = r / ark / folio / f"{folio}.md"
            if p.exists() and p.stat().st_size:
                return "page", [p]
        return None, []

    def page_box(self, ark, folio):
        for r in self.racines:
            p = r / ark / folio / f"{folio}_metadata.json"
            if p.exists():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))["pages"][0]["page_box"]
                except (KeyError, IndexError, ValueError):
                    return None
        return None

    @staticmethod
    def _paras_retires(avant: str, apres: str, raison: str) -> list[dict]:
        a, b = avant.split("\n\n"), apres.split("\n\n")
        out = []
        for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag in ("delete", "replace"):
                out.append({"text": "\n\n".join(a[i1:i2]).strip(), "reason": raison})
        return [r for r in out if r["text"]]

    def page(self, ark, folio):
        """→ (mode, fichiers, brut, propre rejoué, retraits)."""
        mode, fichiers = self._fichiers(ark, folio)
        if not mode:
            return None, [], None, None, []
        c, retraits = self.conf, []
        if mode == "columns":
            bouts0 = [p.read_text(encoding="utf-8").strip() for p in fichiers]
            brut, bouts = "\n\n".join(bouts0), []
            for t0 in bouts0:
                t = t0
                if c["entete_courant"]:
                    t1 = retirer_entete_colonne(t0, colonne=True)
                    t2 = retirer_pied_colonne(t1)
                    retraits += self._paras_retires(t0, t1, "running_header")
                    retraits += self._paras_retires(t1, t2, "footnote_fragment")
                    t = t2
                bouts.append(t)
            txt = "\n\n".join(bouts)
        else:
            brut = fichiers[0].read_text(encoding="utf-8")
            txt = brut
            if c["entete_courant"]:
                t1 = retirer_entete_colonne(brut.strip())
                t2 = retirer_titres_courants(t1)
                retraits += self._paras_retires(brut.strip(), t1, "running_header")
                retraits += self._paras_retires(t1, t2, "running_header")
                txt = t2 + "\n"
        zones = zones_a_retirer(txt, self.troncatures.get((ark, folio)),
                                parasites=c["parasites"], entetes=c["entetes"],
                                fantomes=self.fantomes.get((ark, folio), []))
        retraits += [{"text": txt[d:f].strip(), "reason": REASON[k.split("+")[0]]}
                     for d, f, k in zones if txt[d:f].strip()]
        propre = finaliser(appliquer(txt, zones) if zones else txt)
        return mode, fichiers, brut, propre, retraits


class Blocs:
    """Blocs d'une page = paragraphes du squelette ; découpe une position page en positions bloc."""

    def __init__(self, table_id: str, folio: str, md: str, paragraphes: list[dict]):
        self.md, self.folio = md, folio
        self.items = []
        for i, p in enumerate(sorted(paragraphes, key=lambda x: x["debut_page"])):
            d, f = p["debut_page"], p["fin_page"]
            content = md[d:f]
            self.items.append({"d": d, "f": f, "uuid": uid(table_id, folio, "block", i, content),
                               "label": "heading" if p.get("rendu") == "titre"
                               or content.lstrip().startswith("#") else "paragraph",
                               "content": content})
        self.debuts = [b["d"] for b in self.items]
        self.par_uuid = {b["uuid"]: b for b in self.items}

    def json(self):
        return [{"uuid": b["uuid"], "label": b["label"], "content": b["content"]} for b in self.items]

    def non_couvert(self) -> int:
        """Caractères non blancs de la page hors de tout bloc (doit valoir 0)."""
        reste, pos = 0, 0
        for b in self.items:
            reste += len(norm(self.md[pos:b["d"]])) if b["d"] > pos else 0
            pos = max(pos, b["f"])
        return reste + len(norm(self.md[pos:]))

    def spans(self, a: int, b: int) -> list[dict]:
        out = []
        i = max(bisect.bisect_right(self.debuts, a) - 1, 0)
        while i < len(self.items) and self.items[i]["d"] < b:
            bl = self.items[i]
            s, e = max(a, bl["d"]), min(b, bl["f"])
            if s < e:
                seg = self.md[s:e]
                s2, e2 = s + len(seg) - len(seg.lstrip()), s + len(seg.rstrip())
                if s2 < e2:
                    out.append({"block": bl["uuid"], "folio": self.folio,
                                "start": s2 - bl["d"], "end": e2 - bl["d"]})
            i += 1
        return out


# ── Conversion d'une table ───────────────────────────────────────────────────────────────────
class Table:
    def __init__(self, v1: dict, textes: dict, blocs: dict, entites: dict, stats: Counter):
        self.v1, self.textes, self.blocs, self.stats = v1, textes, blocs, stats
        self.entites = entites           # folio → [entité v2]
        self.ordre = {pg["folio"]: i for i, pg in enumerate(v1["pages"])}
        self.etendues = []               # morceaux de entry.text : (rang de page, début, fin, rang)
        self.etendues_se = []            # idem pour subentry.text : (…, (rang, rang de sous-entrée))
        self.par_pos = {}                # (folio, start, end) → [(label, uuid)]
        for folio, L in entites.items():
            for e in L:
                self.par_pos.setdefault((folio, e["_d"], e["_f"]), []).append((e["label"], e["uuid"]))
        self.retirer_noeuds_vides()
        if v1.get("type_table") == "matières/sujets":
            self.rattacher_tetes()

    def retirer_noeuds_vides(self) -> None:
        """Résidus de découpage que l'arbre patché laisse derrière lui, jamais livrés :
        (1) un ITEM sans texte et sans renvoi (gabarit vide laissé par un geste) ;
        (2) une PHRASE ou un MEMBRE sans renvoi qui ne contient aucune lettre ni chiffre (vide, ou
            réduit à un `*` de mise en forme resté en fin d'item) ;
        (3) une PHRASE sans renvoi dont le texte n'est pas dans celui de son item (reste d'un item
            raccourci à la relecture : la phrase appartient au nœud suivant) et dont la position
            déborde de celle de l'item.
        Le texte de l'item n'est pas touché ; une phrase ou un membre seul dans sa liste reste."""
        def creux(nd):
            return not nd.get("refs") and not re.search(r"\w", nd.get("texte") or "")

        def hors(s, it):
            """La phrase déborde-t-elle de l'étendue de son item (un morceau au moins dehors) ?"""
            mi, ms = self.morceaux(it), self.morceaux(s)
            return bool(mi and ms) and any(not any(f == g and a <= c and d <= b for f, a, b in mi)
                                           for g, c, d in ms)

        def filtrer(liste, garder, cle):
            if len(liste) < 2:
                return liste
            reste = [x for x in liste if garder(x)] or liste[:1]
            self.stats[cle] += len(liste) - len(reste)
            return reste

        for e in self.v1["entrees"]:
            for nd in [e] + e["sous_entrees"]:
                avant = len(nd["items"])
                nd["items"] = [it for it in nd["items"]
                               if norm(it.get("texte")) or it.get("refs")]
                self.stats["retire:item_vide"] += avant - len(nd["items"])
                for it in nd["items"]:
                    txt = norm(it.get("texte"))
                    it["segments"] = filtrer(
                        it.get("segments", []),
                        lambda s, it=it, txt=txt: not creux(s) and (
                            s.get("refs") or norm(s.get("texte")) in txt or not hors(s, it)),
                        "retire:phrase_vide_ou_hors_item")
                    for s in it["segments"]:
                        if "unites" in s:
                            s["unites"] = filtrer(s["unites"], lambda u: not creux(u),
                                                  "retire:membre_vide")

    # têtes d'assemblée des tables matières
    RE_TETE = re.compile(r"(Chambres?|S[ée]nat)(?:[\s*_]*\((?:art|article)[^)]*\))?")

    def rattacher_tetes(self) -> None:
        """Tables matières : la tête `*Chambre.*` / `*Sénat.*` imprimée devant un acte donne son
        attribut `assembly`, mais le builder la laisse HORS du texte de l'item. On ne retire rien
        au texte : la tête est rendue à l'item qu'elle ouvre (et à sa 1ʳᵉ phrase, à son 1ᵉʳ membre),
        texte et position. Les actes suivants du groupe héritent de `assembly` sans rien changer.
        Condition : entre la fin du nœud précédent et le début de l'item, il n'y a QUE la tête
        (mise en forme, ponctuation, cadratin, précision `(art. N)`)."""
        fins = defaultdict(list)
        for f, L in self._noeuds_se().items():
            fins[f] = sorted(b for _, b, _ in L)
        del self._par_folio_se, self._debuts_se          # rebâtis après, sur les positions étendues
        faits = set()

        def etendre(nd, folio, a, na, prefixe):
            if id(nd) in faits:
                return
            faits.add(id(nd))
            m = self.morceaux(nd)
            if not m or m[0][0] != folio or m[0][1] != a:
                return
            nd["texte"] = prefixe + nd["texte"]
            if nd.get("empans"):
                nd["empans"][0]["offset_debut"] = na
            if nd.get("folio") == folio and nd.get("offset_debut") == a:
                nd["offset_debut"] = na

        for e in self.v1["entrees"]:
            for it in e["items"] + [x for se in e["sous_entrees"] for x in se["items"]]:
                if not it.get("assemblee"):
                    continue
                m = self.morceaux(it)
                if not m or m[0][0] not in self.blocs:
                    continue
                folio, a, _ = m[0]
                md = self.blocs[folio].md
                F = fins[folio]
                k = bisect.bisect_right(F, a)
                while k and F[k - 1] > a:
                    k -= 1
                prec = F[k - 1] if k else 0
                trou = md[prec:a]
                tetes = list(self.RE_TETE.finditer(trou))
                if not tetes:
                    continue
                mt = tetes[0]
                if len(tetes) > 1 or re.sub(r"[\s*_#.—–-]+", "", trou[:mt.start()] + trou[mt.end():]):
                    self.stats["assembly_head:trou_non_reconnu"] += 1
                    continue
                d = mt.start()
                while d and trou[d - 1] in "*_":
                    d -= 1
                mm = re.search(r"[—–][ \t]*$", trou[:d])
                if mm:
                    d = mm.start()
                na, prefixe = prec + d, trou[d:]
                dit = "chambre" if mt.group(1).lower().startswith("chambre") else "sénat"
                if dit != it["assemblee"]:
                    # acte recomposé à la relecture (`Sénat. — Article disjoint.` fondu en tête de
                    # l'acte de la Chambre qui le suit) : la tête n'est pas la sienne
                    self.stats["assembly_head:autre_assemblee_non_rendue"] += 1
                    continue
                self.stats["assembly_head:rendue_a_l_item"] += 1
                etendre(it, folio, a, na, prefixe)
                for s in it.get("segments", [])[:1]:
                    etendre(s, folio, a, na, prefixe)
                    for u in s.get("unites", [])[:1]:
                        etendre(u, folio, a, na, prefixe)

    # positions
    @staticmethod
    def morceaux(nd: dict) -> list[tuple]:
        if nd.get("empans"):
            return [(e["folio"], e["offset_debut"], e["offset_fin"]) for e in nd["empans"]]
        if nd.get("folio") is None or nd.get("offset_debut") is None:
            return []
        return [(nd["folio"], nd["offset_debut"], nd["offset_fin"])]

    def spans(self, nd: dict, genre: str, texte: str | None = None, strict: bool = True):
        out = []
        for folio, a, b in self.morceaux(nd):
            bl = self.blocs.get(folio)
            if bl is None:
                self.stats[f"page_sans_blocs:{genre}"] += 1
                continue
            out += bl.spans(a, b)
        if texte is not None and self.morceaux(nd):
            lu = "".join(self.blocs[s["folio"]].par_uuid[s["block"]]["content"][s["start"]:s["end"]]
                         for s in out)
            if strict:
                ok = "ok" if norm(lu) == norm(texte) else \
                    "ok_mise_en_forme" if sans_markup(lu) == sans_markup(texte) else "ECART"
            else:
                ok = "ok" if norm(texte) in norm(lu) or norm(lu) in norm(texte) else "ECART"
            self.stats[f"{genre}:{ok}"] += 1
        if not out:
            self.stats[f"{genre}:sans_position"] += 1
        return out

    ENFANTS = ("qualification", "qualites", "refs", "sous_entrees", "items", "segments", "unites")

    def tous_morceaux(self, nd: dict) -> list[tuple]:
        """Positions du nœud et de tous ses descendants (vedette, qualification, fonctions,
        sous-entrées, items, phrases, membres, renvois)."""
        out = list(self.morceaux(nd))
        for k in self.ENFANTS:
            v = nd.get(k)
            for x in (v if isinstance(v, list) else [v] if isinstance(v, dict) else []):
                out += self.tous_morceaux(x)
        return out

    def _noeuds(self) -> dict:
        """folio → positions (début, fin, rang de l'entrée) de tous les nœuds de la table, triées."""
        if not hasattr(self, "_par_folio"):
            pf = defaultdict(list)
            for i, e in enumerate(self.v1["entrees"]):
                for folio, a, b in self.tous_morceaux(e):
                    pf[folio].append((a, b, i))
            self._par_folio = {f: sorted(L) for f, L in pf.items()}
            self._debuts = {f: [x[0] for x in L] for f, L in self._par_folio.items()}
        return self._par_folio

    def _intrus(self, folio: str, d: int, f: int, rang: int) -> bool:
        """Un nœud d'une AUTRE entrée tient-il entier dans [d, f] ?"""
        L, D = self._noeuds()[folio], self._debuts[folio]
        k = bisect.bisect_left(D, d)
        while k < len(L) and L[k][0] < f:
            x, y, j = L[k]
            if j != rang and y <= f and x < y:
                return True
            k += 1
        return False

    def texte_entree(self, rang: int, e: dict) -> tuple[str | None, list[dict]]:
        """Texte INTÉGRAL de l'entrée : sur chaque page qu'elle touche, du premier au dernier
        caractère de ses nœuds (vedette → dernier item), tel que dans les blocs. Un passage qui
        appartient à une AUTRE entrée et s'intercale (actes déplacés à la relecture) est sauté.
        `entry.text` = les morceaux de `entry.spans` joints par `\\n\\n` (par construction)."""
        self._noeuds()
        return self._texte_integral(e, lambda folio, d, f: self._intrus(folio, d, f, rang),
                                    "entry_text", self.etendues, rang)

    def texte_sous_entree(self, rang: int, k: int, se: dict) -> tuple[str | None, list[dict]]:
        """Texte INTÉGRAL de la sous-entrée : de son titre à son dernier item, tel que dans les
        blocs. Est sauté tout passage qui appartient à une autre sous-entrée, aux items propres
        de l'entrée ou à une autre entrée (actes déplacés à la relecture)."""
        self._noeuds_se()
        return self._texte_integral(se, lambda folio, d, f: self._intrus_se(folio, d, f, (rang, k)),
                                    "subentry_text", self.etendues_se, (rang, k))

    def _noeuds_se(self) -> dict:
        """folio → (début, fin, propriétaire) ; propriétaire = (rang d'entrée, rang de sous-entrée),
        -1 pour ce qui tient directement à l'entrée (vedette, qualifier, fonctions, ses items).
        Les renvois recopiés à l'entrée (`refs`) n'y sont pas : ce sont des copies."""
        if not hasattr(self, "_par_folio_se"):
            pf = defaultdict(list)
            for i, e in enumerate(self.v1["entrees"]):
                propres = list(self.morceaux(e))
                for k in ("qualification", "qualites", "items"):
                    v = e.get(k)
                    for x in (v if isinstance(v, list) else [v] if isinstance(v, dict) else []):
                        propres += self.tous_morceaux(x)
                for folio, a, b in propres:
                    pf[folio].append((a, b, (i, -1)))
                for k, se in enumerate(e["sous_entrees"]):
                    for folio, a, b in self.tous_morceaux(se):
                        pf[folio].append((a, b, (i, k)))
            self._par_folio_se = {f: sorted(L) for f, L in pf.items()}
            self._debuts_se = {f: [x[0] for x in L] for f, L in self._par_folio_se.items()}
        return self._par_folio_se

    def _intrus_se(self, folio: str, d: int, f: int, qui: tuple) -> bool:
        L, D = self._par_folio_se[folio], self._debuts_se[folio]
        k = bisect.bisect_left(D, d)
        while k < len(L) and L[k][0] < f:
            x, y, j = L[k]
            if j != qui and y <= f and x < y:
                return True
            k += 1
        return False

    def _texte_integral(self, nd: dict, intrus, stat: str, etendues: list, cle):
        par_folio = defaultdict(list)
        for folio, a, b in self.tous_morceaux(nd):
            if folio in self.blocs:
                par_folio[folio].append((a, b))
        if not par_folio:
            self.stats[f"{stat}:sans_position"] += 1
            return None, []
        morceaux, spans, sautes = [], [], 0
        for folio in sorted(par_folio, key=lambda f: self.ordre.get(f, 0)):
            bl = self.blocs[folio]
            runs = []
            for d, f in sorted(par_folio[folio]):
                if runs and (d <= runs[-1][1] or not intrus(folio, runs[-1][1], d)):
                    runs[-1][1] = max(runs[-1][1], f)
                else:
                    runs.append([d, f])
            sautes += len(runs) - 1
            for a, b in runs:
                a, b = self.border_markup(bl.md, a, b)
                sp = bl.spans(a, b)
                spans += sp
                morceaux += [bl.par_uuid[x["block"]]["content"][x["start"]:x["end"]] for x in sp]
                etendues.append((self.ordre.get(folio, 0), a, b, cle))
            # caractères des morceaux qui n'appartiennent à aucun nœud de l'entrée
            reste = 0
            for a, b in runs:
                pos = a
                for d, f in sorted(par_folio[folio]):
                    if a <= d < b:
                        if d > pos:
                            reste += len(norm(bl.md[pos:d]))
                        pos = max(pos, f)
            if reste:
                self.stats[f"{stat}:car_hors_noeuds"] += reste
        if sautes:
            self.stats[f"{stat}:" + ("entrees_avec_passage_d_une_autre_saute" if stat == "entry_text"
                                     else "avec_passage_saute")] += 1
        self.stats[f"{stat}:ok"] += 1
        return "\n\n".join(morceaux), spans

    @staticmethod
    def border_markup(md: str, a: int, b: int) -> tuple[int, int]:
        """Reprend le markup qui borde l'étendue SI il équilibre son gras/italique
        (`**Vedette.** — …` : le `**` d'ouverture est hors de l'empan de la vedette ; une vedette
        soudée `….****Suivante` ne prend pas les étoiles de la suivante) ; et le `#### ` d'un titre."""
        def impair(t):
            return t.count("**") % 2, t.replace("**", "").count("*") % 2
        m = re.search(r"(#+ +)?$", md[:a])
        a -= len(m.group())
        for cote in ("debut", "fin"):
            for n, idx in ((2, 0), (1, 1)):
                if impair(md[a:b])[idx]:
                    if cote == "debut" and md[max(a - n, 0):a] == "*" * n:
                        a -= n
                    elif cote == "fin" and md[b:b + n] == "*" * n:
                        b += n
        return a, b

    def chevauchements(self, etendues: list | None = None) -> int:
        """Morceaux de `entry.text` qui empiètent sur ceux d'une autre entrée (doit valoir 0) ;
        avec `etendues_se`, même contrôle entre sous-entrées."""
        n, fin, qui = 0, None, None
        for pg, a, b, r in sorted(self.etendues if etendues is None else etendues):
            if fin is not None and (pg, a) < fin and r != qui:
                n += 1
            if fin is None or (pg, b) > fin:
                fin, qui = (pg, b), r
        return n

    def entite(self, nd: dict, labels: set[str], inclus: bool = False) -> str | None:
        m = self.morceaux(nd)
        if not m:
            return None
        folio, a, b = m[0]
        for lab, u in self.par_pos.get((folio, a, b), []):
            if lab in labels:
                return u
        if inclus:
            for e in self.entites.get(folio, []):
                if e["label"] in labels and a <= e["_d"] and e["_f"] <= b:
                    return e["uuid"]
        return None

    # nœuds
    def locator(self, r: dict) -> dict:
        d = {"uuid": r["source_id"], "type": r["type"], "raw": r["brut"], "value": r["valeur"]}
        if "valeurs" in r:
            d["values"] = r["valeurs"]
        d["range_end"] = r["valeur_fin"]
        if r.get("sans_numero"):
            d["number_missing"] = True
        d["origin"] = ORIGIN[r["source"]]
        d["entity"] = self.entite(r, LOCATOR_LABELS)
        d["spans"] = self.spans(r, "locator", r["brut"])
        self.stats[f"locator_entity:{'oui' if d['entity'] else 'non'}"] += 1
        return d

    def _texte(self, nd: dict, genre: str) -> dict:
        return {"uuid": nd["source_id"], "text": nd["texte"],
                "spans": self.spans(nd, genre, nd["texte"]),
                "ellipsis": nd["ellipse"], "inherited_predicate": nd["tete_heritee"]}

    def subsentence(self, u: dict) -> dict:
        d = self._texte(u, "subsentence")
        d["locators"] = [self.locator(r) for r in u["refs"]]
        return d

    def sentence(self, s: dict) -> dict:
        d = self._texte(s, "sentence")
        d["locators"] = [self.locator(r) for r in s["refs"]]
        d["subsentences"] = [self.subsentence(u) for u in s["unites"]]
        return d

    def item(self, it: dict) -> dict:
        d = self._texte(it, "item")
        d["orphan_ellipsis"] = it["sans_gouvernant"]
        d["is_cross_reference"] = it["renvoi"]
        d["cross_reference_targets"] = it["cibles_renvoi"]
        d["cross_reference_numbers"] = it["numeros_renvoi"]
        if "numero" in it:
            d["number"] = it["numero"]
        if "assemblee" in it:
            d["assembly"] = ASSEMBLY[it["assemblee"]]
        if "assemblee_precision" in it:
            d["assembly_detail"] = it["assemblee_precision"]
        if "legislature" in it:
            d["legislature"] = it["legislature"]
        d["locators"] = [self.locator(r) for r in it["refs"]]
        d["sentences"] = [self.sentence(s) for s in it["segments"]]
        return d

    def subentry(self, rang: int, k: int, se: dict) -> dict:
        texte, texte_spans = self.texte_sous_entree(rang, k, se)
        d = {"uuid": se["source_id"], "text": texte, "spans": texte_spans,
             "heading": {"text": se["label"],
                         "spans": self.spans(se, "subentry", se["label"], strict=False)}}
        if "numero" in se:
            d["number"] = se["numero"]
        a = None
        if se.get("assemblee"):
            lab = se["label"].lower()
            a = "chamber" if "chambre" in lab else "senate" if ("sénat" in lab or "senat" in lab) else None
            self.stats[f"subentry_assembly:{a}"] += 1
        d["assembly"] = a
        d["locators"] = [self.locator(r) for r in se["refs"]]
        d["items"] = [self.item(it) for it in se["items"]]
        return d

    def entry(self, rank: int, e: dict) -> dict:
        texte, texte_spans = self.texte_entree(rank, e)
        d = {"uuid": e["source_id"], "rank": rank, "text": texte, "spans": texte_spans,
             "type": e["type"], "type_origin": TYPE_ORIGIN[e["source_type"]],
             "heading": {"text": e["vedette"],
                         "spans": self.spans(e, "heading", e["vedette"], strict=False),
                         "entity": self.entite(e, {"PER", "MAT"}, inclus=True)}}
        if "qualification" in e:
            q = e["qualification"]
            d["qualifier"] = {"text": q["texte"], "spans": self.spans(q, "qualifier", q["texte"])}
        d["functions"] = [{"uuid": f["source_id"], "text": f["texte"], "origin": ORIGIN[f["source"]],
                           "entity": self.entite(f, {"FCT"}),
                           "spans": self.spans(f, "function", f["texte"])} for f in e["qualites"]]
        d["locators"] = [self.locator(r) for r in e["refs"]]
        d["subentries"] = [self.subentry(rank, k, se) for k, se in enumerate(e["sous_entrees"])]
        d["items"] = [self.item(it) for it in e["items"]]
        return d


def _cle_renvoi(l: dict) -> tuple:
    return (tuple((s["block"], s["start"], s["end"]) for s in l["spans"]), l["type"], l["raw"])


def partager_renvois(entree: dict, stats: Counter) -> list[str]:
    """Un renvoi recopié à plusieurs étages est LE MÊME renvoi imprimé : toutes ses copies prennent
    l'`uuid` de la plus basse (celle du membre de phrase). Chaque étage reprend les identifiants de
    l'étage juste en dessous, renvoi par renvoi (même position, même type, même texte ; deux
    renvois de même clé sont servis dans l'ordre). Une copie sans équivalent plus bas garde le
    sien. Une copie dont un attribut s'écarte de la plus basse (arbre incohérent : `origin`) est
    ALIGNÉE sur elle et comptée. Rend les `uuid` des renvois de l'étage le plus bas (uniques dans
    la table)."""
    def reprendre(locs: list, dessous: list):
        files = {}
        for b in dessous:
            files.setdefault(_cle_renvoi(b), []).append(b)
        for l in locs:
            f = files.get(_cle_renvoi(l))
            if not f:
                stats["locator_uuid:copie_sans_equivalent_plus_bas"] += 1
                continue
            b = f.pop(0) if len(f) > 1 else f[0]
            if {k: v for k, v in l.items() if k != "uuid"} != {k: v for k, v in b.items() if k != "uuid"}:
                stats["locator_uuid:copie_alignee_sur_la_plus_basse"] += 1
                print(f"   ⚠️ renvoi {b['raw']!r} ({b['type']}) : copie alignée sur la plus basse — "
                      + ", ".join(f"{k} {l.get(k)!r} → {b.get(k)!r}" for k in b
                                  if k != "uuid" and l.get(k) != b.get(k)))
            l.clear()
            l.update(json.loads(json.dumps(b)))
            stats["locator_uuid:copie_partagee"] += 1

    feuilles = []

    def items(its: list) -> list:
        tous = []
        for it in its:
            for s in it["sentences"]:
                bas = [l for m in s["subsentences"] for l in m["locators"]]
                feuilles.extend(l["uuid"] for l in bas)
                reprendre(s["locators"], bas)
            reprendre(it["locators"], [l for s in it["sentences"] for l in s["locators"]])
            tous += it["locators"]
        return tous

    dessous = items(entree["items"])
    for se in entree["subentries"]:
        reprendre(se["locators"], items(se["items"]))
        dessous += se["locators"]
    reprendre(entree["locators"], dessous)
    return feuilles


def table_meta(v1: dict) -> dict:
    annee = v1["annee"]
    m = re.search(r"\d{4}", annee or "")
    t = {"table_id": v1["section_id"], "ark": v1["ark"],
         "year": int(m.group()) if m else None}
    if annee and not re.fullmatch(r"\d{4}", annee):
        t["session_label"] = annee
    manq = []
    for p in v1["pages_manquantes"]:
        mo = re.fullmatch(r"doublon de (f\d{4})", p["motif"])
        manq.append({"folio": p["folio"], "reason": "duplicate", "duplicate_of": mo.group(1)} if mo
                    else {"folio": p["folio"],
                          "reason": "not_in_corpus" if p["motif"] == "absent du corpus" else p["motif"]})
    t.update({"assembly": ASSEMBLY[v1["assemblee"]], "table_type": TYPE_DIR[v1["type_table"]],
              "first_folio": v1["folio_premier"], "last_folio": v1["folio_dernier"],
              "n_pages_expected": v1["n_pages_attendues"], "n_pages": v1["n_pages"],
              "excluded_pages": [{"folio": p["folio"],
                                  "decision": DECISION.get(p["verdict"], p["verdict"]),
                                  "category": CATEGORY.get(p["categorie"], p["categorie"])}
                                 for p in v1["pages_exclues"]],
              "missing_pages": manq})
    return t


# ── Export v1 en mémoire (corps de la boucle de exporter_arbres.main, inchangé) ─────────────
def export_v1(p: Path, corrections: Path, ocr_root: Path, quand: str):
    sid = p.stem
    vol, quar, _ = PA.appliquer(json.loads(p.read_text(encoding="utf-8")),
                                PA.lire(corrections, sid), PA.lire_gel(corrections, sid))
    relues = sorted(vol.get("pages_relues", []))
    EX.estampiller(vol)
    textes = {pg["folio"]: (ocr_root / vol["ark"] / pg["folio"] / f"{pg['folio']}.md")
              .read_text(encoding="utf-8") for pg in vol["pages"]}
    if vol.get("type_table") == "matières/sujets":
        EX.renvois_matieres_livres(vol)
    else:
        EX.recalculer_renvois(vol)
        EX.reconstruire_num(vol, textes)
    EX.completer_etages(vol)
    EX.ranger_refs_orphelines(vol)
    EX.remonter_renvois(vol)
    EX.fondre_vedettes(vol)
    vol["export"] = {"quand": quand}
    return EX.livrer(vol, "section", sid), textes, relues, quar


def charger_ner(chemin: Path) -> dict:
    par = defaultdict(list)
    with chemin.open(encoding="utf-8") as f:
        for l in f:
            e = json.loads(l)
            par[(e["ark_id"], e["folio_id"])].append(e)
    return par


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="decidon-tables export", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entrees", type=Path, required=True,
                    help="entrées extraites (OCR brut, gold ; voir disposition.py)")
    ap.add_argument("--travail", type=Path, required=True,
                    help="dossier de travail où `run` a écrit clean/, skeletons/, trees/")
    ap.add_argument("--sortie", type=Path, required=True, help="dossier NEUF du livrable")
    ap.add_argument("--config", type=Path, default=DP.CONFIG, help="dossier des CSV de décision")
    ap.add_argument("--ner-noms", type=Path, required=True, help="entities.jsonl des tables des noms")
    ap.add_argument("--ner-matieres", type=Path, required=True, help="entities.jsonl des tables des matières")
    ap.add_argument("--label-ner-noms", required=True, help="valeur de export.ner (noms)")
    ap.add_argument("--label-ner-matieres", required=True, help="valeur de export.ner (matières)")
    ap.add_argument("--corrections-noms", type=Path, required=True, help="journaux de relecture (noms)")
    ap.add_argument("--corrections-matieres", type=Path, required=True,
                    help="journaux de relecture (matières) ; une table sans journal n'est pas livrée")
    ap.add_argument("--gold", type=Path, default=None,
                    help="annotation humaine (défaut : <entrées>/gold/annotations_normalisees.json)")
    ap.add_argument("--code", default=f"decidon-tables@{__version__}", help="valeur de export.code")
    ap.add_argument("--readmes", type=Path, default=None,
                    help="dossier où prendre README1.md / README2.md à recopier dans la sortie")
    ap.add_argument("--tables", nargs="*", default=[], help="filtre : table_id exacts")
    ap.add_argument("--horodatage", default=None, help="valeur de export.date (ISO 8601) ; défaut : maintenant")
    return ap


def main(argv: list[str] | None = None) -> None:
    a = parser().parse_args(argv)
    if a.sortie.exists():
        raise SystemExit(f"{a.sortie} existe déjà : un export ne s'écrase pas")
    quand = a.horodatage or datetime.now(timezone.utc).isoformat(timespec="seconds")
    ner_par_genre = {"noms": a.ner_noms, "matieres": a.ner_matieres}
    label_ner = {"noms": a.label_ner_noms, "matieres": a.label_ner_matieres}
    corr_par_genre = {"noms": a.corrections_noms, "matieres": a.corrections_matieres}

    gold = charger_gold(a.gold or DP.entrees(a.entrees, "noms")["gold"])
    lignes, stats = [], Counter()
    for genre in DP.GENRES:
        e, c, w = DP.entrees(a.entrees, genre), DP.config(genre, a.config), DP.travail(a.travail, genre)
        nett = Nettoyage({"racines": e["ocr_racines"], "colonnes": e["ocr_colonnes"],
                          "troncatures": c["troncatures"], "fantomes": c["fantomes"],
                          **DP.NETTOYAGE[genre]})
        ner = charger_ner(ner_par_genre[genre])
        corrections = corr_par_genre[genre]
        for p in sorted(w["arbres"].glob("*.json")):
            sid = p.stem
            if a.tables and sid not in a.tables:
                continue
            if genre == "matieres" and not (corrections / f"{sid}.jsonl").exists():
                continue              # même périmètre que l'export v1 (annexe QE 1925 vide)
            v1, textes, relues, quar = export_v1(p, corrections, w["propre"], quand)
            ark = v1["ark"]
            squel = json.loads((w["squelettes"] / f"{sid}.json").read_text(encoding="utf-8"))
            paras = defaultdict(list)
            for pa in squel["paragraphes"]:
                paras[pa["folio"]].append(pa)

            pages, blocs, entites = [], {}, {}
            for pg in v1["pages"]:
                folio, md = pg["folio"], textes[pg["folio"]]
                mode, fichiers, brut, rejoue, retraits = nett.page(ark, folio)
                if rejoue != md:
                    stats["page_nettoyage_DIFFERENT"] += 1
                    print(f"   ⚠️ nettoyage rejoué ≠ corpus propre : {ark}/{folio}")
                bl = Blocs(sid, folio, md, paras[folio])
                if bl.non_couvert():
                    stats["page_texte_hors_blocs"] += 1
                blocs[folio] = bl
                ents = []
                for src, L in (("gold", gold.get((ark, folio), [])), ("ner", ner.get((ark, folio), []))):
                    for e in L:
                        u = e.get("source_id") or uid("gold", ark, folio, e["start"], e["end"], e["label"])
                        ok = md[e["start"]:e["end"]] == e["text"]
                        stats[f"entity_text:{'ok' if ok else 'ECART'}"] += 1
                        ents.append({"uuid": u, "label": e["label"], "text": e["text"], "origin": src,
                                     "spans": bl.spans(e["start"], e["end"]),
                                     "_d": e["start"], "_f": e["end"]})
                ents.sort(key=lambda x: (x["_d"], x["_f"]))
                entites[folio] = ents
                n = int(folio[1:])
                pages.append({
                    "page_num": n - 1, "folio": folio, "source": f"{folio}.png",
                    "gallica_url": f"https://gallica.bnf.fr/ark:/12148/{ark}/f{n}.item",
                    "iiif_base": f"https://gallica.bnf.fr/iiif/ark:/12148/{ark}/f{n}",
                    "page_box": nett.page_box(ark, folio),
                    "n_chars": pg["car"], "no_bold": pg["sans_gras"], "reviewed": folio in relues,
                    "ocr": {"engine": "chandra-ocr-2", "mode": mode,
                            "files": [f.name for f in fichiers], "raw_markdown": brut},
                    "blocks": bl.json(), "removed": retraits, "entities": None})
            t = Table(v1, textes, blocs, entites, stats)
            for pg in pages:
                pg["entities"] = [{k: v for k, v in e.items() if not k.startswith("_")}
                                  for e in entites[pg["folio"]]]
            entries = [t.entry(i, e) for i, e in enumerate(v1["entrees"])]
            feuilles = [u for e in entries for u in partager_renvois(e, stats)]
            if len(feuilles) != len(set(feuilles)):
                raise SystemExit(f"{sid} : renvois de l'étage le plus bas en collision")
            if (n := t.chevauchements()):
                stats["entry_text:CHEVAUCHEMENT"] += n
                print(f"   ⚠️ {sid} : {n} entrées dont le texte empiète sur une autre")
            if (n := t.chevauchements(t.etendues_se)):
                stats["subentry_text:CHEVAUCHEMENT"] += n
                print(f"   ⚠️ {sid} : {n} sous-entrées dont le texte empiète sur une autre")
            out = {"format": FORMAT,
                   "export": {"date": quand,
                              "code": a.code,
                              "ocr": "Chandra OCR 2 (datalab-to/chandra-ocr-2), CLI chandra, markdown natif",
                              "ner": label_ner[genre],
                              "review": {"pages_reviewed": len(relues), "n_pages": len(pages),
                                         "dead_patches": len(quar)}},
                   "table": table_meta(v1), "num_pages": len(pages), "pages": pages,
                   "structured": {"entries": entries}}

            # Un uuid = un nœud. Seul un RENVOI peut porter le même uuid plusieurs fois (ses copies
            # aux étages supérieurs) : ses copies doivent alors être identiques en tout.
            ids, renvois, n_renvois = [], {}, 0

            def tous_uuid(x, cle=None):
                nonlocal n_renvois
                if isinstance(x, dict):
                    if "uuid" in x:
                        if cle == "locators":
                            n_renvois += 1
                            renvois.setdefault(x["uuid"], set()).add(json.dumps(
                                {k: v for k, v in x.items() if k != "uuid"},
                                sort_keys=True, ensure_ascii=False))
                        else:
                            ids.append(x["uuid"])
                    for k, v in x.items():
                        tous_uuid(v, k)
                elif isinstance(x, list):
                    for v in x:
                        tous_uuid(v, cle)
            tous_uuid(out)
            if len(ids) != len(set(ids)):
                raise SystemExit(f"{sid} : {len(ids) - len(set(ids))} uuid en collision")
            if set(ids) & set(renvois):
                raise SystemExit(f"{sid} : un uuid de renvoi est aussi celui d'un autre nœud")
            if (n := sum(len(v) > 1 for v in renvois.values())):
                raise SystemExit(f"{sid} : {n} uuid de renvoi partagés par des copies DIFFÉRENTES")
            stats["uuid"] += len(ids) + len(renvois)
            stats["locator_uuid:renvois_distincts"] += len(renvois)
            stats["locator_uuid:objets_tous_etages"] += n_renvois

            dossier = TYPE_DIR[v1["type_table"]]
            nom = f"{ark[len('bpt6k'):-1]}_{sid.split('_', 1)[1]}.json"
            (a.sortie / dossier).mkdir(parents=True, exist_ok=True)
            (a.sortie / dossier / nom).write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
            n_loc = sum(len(e["locators"]) for e in entries)
            lignes.append({"table_id": sid, "table_type": dossier, "ark": ark,
                           "year": out["table"]["year"], "assembly": out["table"]["assembly"],
                           "n_pages": len(pages), "n_entries": len(entries),
                           "n_locators": n_loc, "file": f"{dossier}/{nom}"})
            stats["entries"] += len(entries)
            stats["locators_entry_level"] += n_loc
            print(f"{sid} → {dossier}/{nom}  ({len(pages)} p., {len(entries)} entrées)", flush=True)

    with (a.sortie / "index.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(lignes[0]))
        w.writeheader()
        w.writerows(lignes)
    if a.readmes:
        for n in ("README1", "README2"):
            src = a.readmes / f"{n}.md"
            if src.exists():
                (a.sortie / f"{n}.md").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"\n{len(lignes)} tables → {a.sortie}/")
    for k, v in sorted(stats.items()):
        print(f"   {k:40} {v}")


if __name__ == "__main__":
    main()

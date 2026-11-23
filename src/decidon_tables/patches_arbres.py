#!/usr/bin/env python3
"""Journal de patches sur les arbres — la post-édition ne MUTE JAMAIS le JSON généré.

⚠️ **C'est le point d'architecture de l'étape 3.** L'arbre est un DÉRIVÉ (OCR propre + NER +
builder). Si la correction manuelle est écrite dans le JSON produit, alors toute amélioration du
builder, tout re-run du NER, tout changement de verdict de page **détruit le travail humain** —
et on se retrouve à choisir entre corriger le code et garder les corrections. Un journal
d'opérations rejoué après chaque reconstruction permet les deux.

C'est la même leçon que `normaliser_annotations_tables.py`, idempotent et rejouable à chaque
export : ici comme là, la vérité manuelle vit dans un fichier à part, et la vérité dérivée se
régénère.

Un patch = une ligne JSON dans `corrections_arbre/<section_id>.jsonl` :

    {"op": "...", "cible": "<id d'entrée>", ... , "quand": "...", "pourquoi": "..."}

L'ANCRE est `entree_id` (`<section_id>#00042`), qui dépend du rang de l'entrée dans la section —
donc **une reconstruction qui change le nombre d'entrées déplace les ancres**. D'où le champ
`vedette_attendue` recopié dans chaque patch : au rejeu, un patch dont la vedette ne correspond
plus est **mis en quarantaine**, jamais appliqué au petit bonheur. Un patch silencieusement
appliqué à la mauvaise entrée serait pire que pas de patch du tout.

Opérations (choisies d'après ce que les invariants font réellement remonter) :

  retyper           PER ↔ MAT                                    ← I1
  supprimer         l'entrée n'en est pas une                     ← I5, I1
  fusionner         l'entrée est la suite de la précédente        ← I6, I4
  retrograder       entrée → sous-entrée de la précédente         ← I1
  retrograder_item  entrée → item de la sous-entrée en cours
  rubrique_page     une PAGE entière versée dans une rubrique, divisions déclarées
  promouvoir        sous-entrée → entrée de plein droit
  graphie           forme corrigée d'une vedette abîmée par l'OCR ← I1
  typer_ref         PAG ↔ DOC sur un renvoi                       ← I3
  valeur_ref        corriger un numéro mal OCRisé                 ← I3
  note              observation libre (ex. page manquante)        ← I8
  valider           entrée relue et jugée correcte

⚠️ `graphie` n'édite PAS le texte OCR : elle ajoute `vedette_corrigee` à côté. Réécrire la
source décalerait tous les offsets en aval — même règle que « `full_text` n'est jamais réécrit »
côté débats.
"""
from __future__ import annotations

import bisect
import json
import re
from collections import Counter
from pathlib import Path

OPS = ("retyper", "supprimer", "fusionner", "retrograder", "retrograder_item",
       "rubrique_page", "promouvoir",
       "graphie", "typer_ref", "valeur_ref", "note", "valider", "page_relue",
       "signaler", "annuler", "sous_entree_item", "item_sous_entree", "qualite",
       "remonter_items", "assemblee_zone")

# ⚠️ `item_sous_entree` est l'INVERSE EXACT de `sous_entree_item`, et il manquait : le viewer
# savait promouvoir un item en libellé, jamais redescendre un libellé en item. **145
# signalements** disaient pourtant « cette sous-entrée n'en est pas une » — un acte
# (`Est admis, 12`, `Rapp. de M. Gomot`) que le builder a pris pour une rubrique. Le mécanisme
# fautif n'est PAS unique (`gras` 16, `clair` 5, `inline` 3 sur les cas nommés par le
# relecteur) : aucune règle ne les sépare, c'est un geste. CUMULATIVE comme son symétrique, et
# la sous-entrée visée est désignée **par son LIBELLÉ** (`valeur`), jamais par un index — la
# liste se renumérote entre deux clics (§6.2).

# ⚠️ `qualite` — ajouter à la main une FONCTION que le NER n'a pas vue dans la zone de
# qualification (§9.23). Vécu : `Martin (Louis), sous-directeur du contrôle des
# administrations financières et de l'ordonnancement, commissaire du Gouvernement.` — la
# forge n'a typé que la seconde fonction. C'est un défaut de RAPPEL du NER, pas de
# structure : rien dans l'arbre ne peut le deviner, seul l'œil tranche.
# CUMULATIVE (une entrée porte souvent plusieurs qualités) et sans offsets : on les dérive
# de la vedette quand le texte s'y trouve, sinon on assume `null` — mieux vaut une qualité
# sans position qu'une position inventée.

# ⚠️ `sous_entree_item` est CUMULATIVE, pas « dernier gagne » : une entrée porte souvent
# plusieurs libellés (`Algérie.` en a 6), et chaque promotion redécoupe la liste d'items. Les
# traiter une par une ferait glisser les index ; on les collecte et on partitionne EN UNE FOIS.

# `signaler` = la passe de RELEVÉ, distincte de la passe de correction. Le code est imposé :
# une note en texte libre est bon marché à écrire et chère à exploiter — personne ne rejoue
# 3 000 phrases à la main. Avec un code, la 2ᵉ passe se cible (et une partie s'automatise :
# « toutes les refs manquantes » est une requête, pas une relecture).
SIGNALEMENTS = {
    "ref_manquante": "un numéro de page/document n'a pas été capté",
    "ref_en_trop": "un nombre a été pris pour un renvoi",
    "span_faux": "la frontière de la vedette est mauvaise",
    "segmentation": "items / segments / unités mal découpés",
    "ellipse": "le `=` hérite du mauvais prédicat",
    "ocr": "le texte source est fautif (à ne PAS corriger dans l'OCR)",
    "autre": "",
}

# `page_relue` est ancrée sur un FOLIO, pas sur une entrée : c'est la seule op qui dit « j'ai
# regardé cette page en entier », y compris pour conclure qu'il n'y avait rien à corriger. Sans
# elle, une page parcourue sans modification serait indiscernable d'une page jamais ouverte —
# et le suivi confondrait « rien à faire » avec « pas encore fait ».
OPS_PAGE = ("page_relue",)

# ⚠️ Gabarit d'item **complet** : le viewer lit `it["cibles_renvoi"]` sans `.get()`, et un item
# fabriqué à qui il manque une clé fait tomber la PAGE ENTIÈRE sur un `KeyError`. Tout item créé
# par une op part de ce gabarit, jamais d'un dict ad hoc.
ITEM_VIDE = {"texte": "", "folio": None, "debut_page": None, "fin_page": None,
             "ellipse": False, "tete_heritee": None, "sans_gouvernant": False,
             "renvoi": False, "cibles_renvoi": [], "refs": [], "personnes": [],
             "fonctions": [], "segments": []}

# ⚠️ Ces trois-là sont MUTUELLEMENT EXCLUSIVES : une entrée ne peut pas être à la fois fusionnée
# dans la précédente et rétrogradée en sous-entrée. Traitées comme des ops indépendantes
# (« dernier gagne » PAR op), elles coexistaient et c'est l'ordre des `if` qui tranchait — donc
# un `retrograder` posé après un `fusionner` restait sans effet visible, en silence. La dernière
# opération structurelle posée efface la précédente.
# ⚠️ `retrograder_item` = « cette entrée est un ITEM de la sous-entrée en cours ». C'est le
# pendant de `retrograder` un étage plus bas, et il manquait. Cas qui l'a imposé (2026-08-31,
# `Vérification de pouvoirs.` 1910 chambre, f0167) : sous une rubrique, les DÉPARTEMENTS en
# capitales sont les divisions et les CIRCONSCRIPTIONS qui les suivent sont leurs actes. Le
# département se `retrograder`, mais la circonscription n'avait aucune op :
#   • `retrograder` en ferait une sous-entrée SŒUR du département — un étage trop haut ;
#   • `fusionner` verse dans `sortie[-1]`, c'est-à-dire l'ENTRÉE hôte et non la sous-entrée
#     courante, et surtout **jette la vedette** (`Belley.`) — or c'est la circonscription,
#     l'information même qu'on veut lire. Correct pour une continuation, faux ici.
OPS_STRUCTURELLES = ("supprimer", "fusionner", "retrograder", "retrograder_item")


def chemin_gel(racine: Path, section_id: str, folio: str) -> Path:
    return racine / "_gel" / section_id / f"{folio}.json"


def tranche_page(entrees: list[dict], folio: str) -> list[dict]:
    """Les entrées à figer pour une page : celles du folio **+ celles qu'elles ont ENGENDRÉES**.

    ⚠️ Une entrée PROMUE porte le folio de sa sous-entrée, pas celui de son hôte. Geler
    `[e for e in entrees if e.folio == folio]` capture donc l'**effet partiel** des patches de la
    page : promouvoir 44 sous-entrées imprimées f0143 depuis une entrée de f0142 laisse ces 44
    hors de l'instantané de f0142 — alors que le compteur `figes` déclare, lui, tous ces patches
    « déjà matérialisés ». Ils ne sont donc jamais rejoués, et **les 44 entrées disparaissent**,
    sans quarantaine, sans gel périmé, sans rien. Vécu le 2026-08-14 (`Quesnay de Beaurepaire`,
    1890) : f0143 n'affichait plus que 7 entrées sur 51.
    → on étend la plage tant que l'entrée suivante est `promue_de` une entrée déjà dedans.
    **Un instantané doit capturer TOUT l'effet des patches qu'il déclare matérialisés**, sans
    quoi `figes` ment.
    """
    idx = [i for i, e in enumerate(entrees) if e["folio"] == folio]
    if not idx:
        return []
    a, b = idx[0], idx[-1]
    ids = {e["id"] for e in entrees[a:b + 1]}
    while b + 1 < len(entrees) and entrees[b + 1].get("promue_de") in ids:
        b += 1
        ids.add(entrees[b]["id"])
    return entrees[a:b + 1]


def geler(racine: Path, section_id: str, folio: str, entrees: list[dict],
          figes: int = 0) -> None:
    """Fige l'état d'une page relue. ⚠️ **Une page validée ne doit plus bouger** (règle Mathieu,
    2026-08-13) : sans instantané, la moindre amélioration du builder réécrit des pages déjà
    relues, et le travail humain est silencieusement remplacé par une nouvelle sortie machine —
    ce qui est exactement ce qu'un journal de patches est censé empêcher. Le gel ne stocke que
    les pages RELUES, donc son coût suit le travail fait, pas la taille du corpus.

    ⚠️ `figes` = la LONGUEUR DU JOURNAL au moment du gel, et c'est indispensable. L'instantané
    est pris APRÈS application des patches : les rejouer ensuite sur lui, c'est les appliquer
    deux fois — un `signaler` apparaissait en double, un `sous_entree_item` partait en
    quarantaine (« index hors de portée », l'item ayant déjà été promu). Avec ce compteur, un
    patch ANTÉRIEUR au gel est ignoré en silence (son effet est là) et un patch POSTÉRIEUR
    s'applique normalement — car une page relue reste corrigeable à la main : le gel protège du
    BUILDER, pas du relecteur."""
    p = chemin_gel(racine, section_id, folio)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"entrees": entrees, "figes": figes}, ensure_ascii=False),
                 encoding="utf-8")


def degeler(racine: Path, section_id: str, folio: str) -> None:
    p = chemin_gel(racine, section_id, folio)
    if p.exists():
        p.unlink()


def lire_gel(racine: Path, section_id: str) -> dict:
    d = racine / "_gel" / section_id
    if not d.is_dir():
        return {}
    out = {}
    for f in d.glob("f*.json"):
        x = json.loads(f.read_text(encoding="utf-8"))
        # rétro-compat : les premiers gels étaient une liste nue, sans compteur
        out[f.stem] = x if isinstance(x, dict) else {"entrees": x, "figes": 10 ** 9}
    return out


def chemin_journal(racine: Path, section_id: str) -> Path:
    return racine / f"{section_id}.jsonl"


def lire(racine: Path, section_id: str) -> list[dict]:
    p = chemin_journal(racine, section_id)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def ecrire(racine: Path, section_id: str, patch: dict) -> None:
    racine.mkdir(parents=True, exist_ok=True)
    with chemin_journal(racine, section_id).open("a", encoding="utf-8") as f:
        f.write(json.dumps(patch, ensure_ascii=False) + "\n")


# ⚠️ Les DEUX bornes que `vedettes_cadratin.csv` fait poser au builder : le cadratin, et le
# marqueur de renvoi (`V.` / `Voy.` / `Voir`), éventuellement précédé de la parenthèse ou de la
# virgule qui l'ouvrait (`Chabert (V. Charles Chabert).`, `Poncet (François), V. François-Poncet`).
RE_CADRATIN_QUEUE = re.compile(r"^\s*(?:[\u2014\u2013]|[(,;]?\s*(?:V\.|Voy\.|Voir)\s)")


def coupee_au_cadratin(actuelle: str, attendue: str) -> bool:
    """L'entrée est la MÊME : sa vedette a seulement été **coupée à sa borne** (§9.x).

    ⚠️ Contexte : `vedettes_cadratin.csv` (§9.x) borne la vedette au cadratin sur les folios où
    l'OCR a mis le paragraphe entier en gras. 972 vedettes raccourcissent d'un coup, et avec
    elles **903 `vedette_attendue`** cessent de correspondre — dont **101 corrections humaines**
    (`retyper`, `promouvoir`, `rubrique_page`…) qui partiraient en quarantaine alors que leur
    entrée est là, au même id, à la même page.

    ⚠️ **Ceci CONTRAINT la résolution, ça ne l'élargit pas** (§9.x) : on n'ouvre aucune recherche
    par vedette — l'entrée reste celle que l'`entree_id` désigne — et la relation exigée est
    exacte, « l'attendue est l'actuelle suivie de la borne ». C'est le contraire du repli de
    renumérotation, qui cherche un homonyme ailleurs dans la section et peut se tromper de cible
    en silence. Un faux positif supposerait qu'une vedette ait été tronquée à un cadratin pour
    une AUTRE raison — c'est-à-dire le même défaut.
    """
    return bool(actuelle) and attendue.startswith(actuelle) \
        and bool(RE_CADRATIN_QUEUE.match(attendue[len(actuelle):]))


_RECOUPE_ITEM = [False]


def appliquer(vol: dict, patches: list[dict], gel: dict | None = None) -> tuple:
    """→ (volume patché, quarantaine, patches actifs). Enveloppe `_un_tour` d'un **2ᵉ tour**.

    ⚠️ **Une entrée PROMUE naît pendant le tour, donc aucun patch ne pouvait la viser.** Son id
    (`…#00397~p1`) n'existe pas dans l'arbre du builder : la boucle de patches la rejetait en
    « entrée introuvable » **avant** même que le parcours structurel ne la crée. Conséquence
    concrète : impossible de rétrograder `Ain` sous `Impositions locales extraordinaires.` une
    fois celle-ci promue — c'est-à-dire impossible de reconstruire la rubrique que le builder
    avait aplatie, qui est tout l'objet de la promotion (vécu le 2026-08-14, `Hygiène publique.`).
    → on **rejoue des tours**, chacun sur l'arbre du précédent, avec les seuls patches dont la
    cible **existe désormais** (le tour ne reçoit que des patches restés sans effet, jamais
    ce qui a déjà pris).

    ⚠️ **Deux tours ne suffisent PAS : une dérivation s'enchaîne** (vécu le 2026-08-15,
    `Pyrenées (Basses)`). Promouvoir `Elections.` crée `#00194~p0` au tour 1 ; en promouvoir
    `Pyrenées (Basses)` crée `#00194~p0~p4` au tour 2 ; le `fusionner` qui la vise n'était pas
    sélectionné, la liste des tardifs étant arrêtée sur les ids d'**après le tour 1**. Il
    restait en quarantaine à jamais, et le geste du relecteur était sans effet **en silence**.
    → boucle, bornée par une condition de **progrès** : on s'arrête dès qu'un tour ne change
    plus l'ensemble des `(op, cible)` en attente. Elle termine par construction — un tour qui
    n'a rien débloqué est le dernier.

    ⚠️ **La restauration du gel est retirée des tours et faite ICI, après le dernier.** Restaurée
    à la fin du 1ᵉʳ, l'instantané d'une page efface les entrées promues **avant** que le 2ᵉ tour
    puisse les viser : ses patches restent alors en quarantaine « entrée introuvable ». Vécu le
    2026-08-14 — `↳ fratrie` avait bien marché, puis marquer la page relue a fait basculer les
    **48** rétrogradations en quarantaine d'un coup, le geste se défaisant tout seul.
    """
    # Recoupe des unités sur le texte de l'item (`_rogner`) : tables MATIÈRES seulement — le
    # chantier noms est clos et doit rester identique au caractère.
    _RECOUPE_ITEM[0] = str(vol.get("type_table") or "").startswith("matières")
    vol, quarantaine, actifs, gel_eff = _un_tour(vol, patches, gel, restaurer=False)
    tours, precedent = 1, None
    while True:
        ids = {e["id"] for e in vol["entrees"]}
        # ⚠️ « existe désormais » se lit AUSSI par la vedette : l'id d'une entrée promue dérive
        # de son hôte, donc une renumérotation du builder le rend introuvable **par id** alors
        # que l'entrée, elle, est bien là. Sans ce second critère le patch n'atteint jamais le
        # tour où le repli de renumérotation saurait le ré-ancrer.
        veds = Counter(e["vedette"] for e in vol["entrees"])

        def _tardif(q, ids=ids, veds=veds):
            return q.get("rejet") == "entrée introuvable" and (
                q.get("cible") in ids or veds.get(q.get("vedette_attendue")) == 1)
        restes = [{k: v for k, v in q.items() if k != "rejet"}
                  for q in quarantaine if _tardif(q)]
        cles = {(q.get("op"), q.get("cible")) for q in restes}
        if not restes or cles == precedent:
            break
        precedent = cles
        # ⚠️ Un tour supplémentaire ne reçoit ni les `page_relue` ni le gel : sans ça il remettrait
        # `pages_relues`/`pages_gelees` à vide et TOUTE la relecture disparaîtrait de l'écran.
        garde = (vol.get("pages_relues", []),
                 {pg["folio"]: pg.get("relue", False) for pg in vol["pages"]})
        vol, quar2, actifs2, _ = _un_tour(vol, restes, None, restaurer=False)
        vol["pages_relues"] = garde[0]
        for pg in vol["pages"]:
            pg["relue"] = garde[1].get(pg["folio"], False)
        quarantaine = [q for q in quarantaine if not _tardif(q)] + quar2
        actifs, tours = actifs + actifs2, tours + 1
    vol["patches_tours"] = tours
    _restaurer(vol, gel_eff)
    vol["patches_quarantaine"] = len(quarantaine)
    # ⚠️ **Pages validées dont le gel vient d'être LEVÉ** — à refiger par l'appelant.
    # Règle Mathieu (2026-08-15) : « quand une page est validée elle ne doit plus être touchée »,
    # **sauf** par le relecteur lui-même — il valide une page, puis injecte dedans des
    # sous-entrées venues de la page suivante. Ce geste est légitime et le mécanisme l'accepte
    # déjà : un patch structurel postérieur au gel lève celui de sa page ET de son hôte, sans
    # quoi le contenu injecté atterrit dans une entrée aussitôt remplacée par son instantané et
    # **disparaît sans trace** (§9.30).
    # Le trou : une fois levé, le gel **ne se reposait jamais**. La page redevenait
    # « builder + journal » à chaque chargement, donc de nouveau exposée aux changements du
    # builder — l'inverse exact de ce qui avait été validé. Mesuré : **5 pages** dans cet état.
    # → on les DÉCLARE ici (écrire sur le disque n'est pas le rôle d'une fonction pure) et le
    # viewer reprend l'instantané sur l'état corrigé. Ça converge en un pas : au chargement
    # suivant le patch est antérieur au nouveau `figes`, donc il ne lève plus rien.
    relues = set(vol.get("pages_relues", []))
    vol["gels_a_reprendre"] = sorted(
        f for f in set(gel or {}) - set(gel_eff or {}) if f in relues)
    return vol, quarantaine, actifs


def _restaurer(vol: dict, gel: dict | None) -> None:
    """Réinsère les instantanés des pages relues, chacun à son rang.

    ⚠️ **Appelée APRÈS le dernier tour, jamais à la fin du premier.** Le 2ᵉ tour existe
    pour viser les entrées PROMUES, qui naissent pendant le 1ᵉʳ (§9.37) ; si on restaure
    entre les deux, l'instantané d'une page les efface **avant** que le 2ᵉ tour puisse les
    trouver, et ses patches restent en quarantaine « entrée introuvable ». Vécu le
    2026-08-14 : 48 rétrogradations d'un coup, toutes en quarantaine, alors que le geste
    avait fonctionné avant que la page ne soit marquée relue.
    """
    # ⚠️ **Un id d'entrée ne peut apparaître qu'UNE fois.** Un instantané capture aussi les
    # entrées ENGENDRÉES par les patches de sa page (§9.41, sinon `figes` ment) — or celles-là
    # portent le folio de leur sous-entrée, donc **deux instantanés peuvent revendiquer la même
    # entrée** : celui de la page de l'hôte et celui de la page où elle est imprimée. La
    # restauration les réinsérait toutes les deux, et chaque nouveau clic sur la même promotion
    # en ajoutait une de plus — l'entrée promue se DUPLIQUAIT pendant que la sous-entrée source
    # restait affichée sous son hôte, c'est-à-dire l'échec muet exact que le relecteur voit
    # (vécu le 2026-09-02, `POSTES ET TÉLÉGRAPHES` f0203, ×3 ; 75 entrées doublées sur 7
    # sections). C'est le §9.44 (« un instantané ne répond que pour SON folio ») appliqué à la
    # restauration : ce qui relève d'un autre folio n'est réinséré que s'il MANQUE.
    def _snap_entrees(snap, folio):
        vus = {e["id"] for e in vol["entrees"]}
        sortie = []
        for e in snap["entrees"]:
            # Doublon INTERNE à l'instantané : il a figé un état déjà corrompu, on ne le
            # propage pas (les 3 `POSTES ET TÉLÉGRAPHES` de f0200 venaient du même fichier).
            if e["id"] in {x["id"] for x in sortie}:
                continue
            if e.get("folio") == folio or e["id"] not in vus:
                sortie.append(e)
        return sortie

    for folio, snap in (gel or {}).items():
        idx = [i for i, e in enumerate(vol["entrees"]) if e["folio"] == folio]
        entrees = _snap_entrees(snap, folio)
        if idx:
            # ⚠️ **Remplacer la TRANCHE `[premier:dernier]` détruit ce qui n'est pas de ce
            # folio mais se trouve dedans.** Une entrée PROMUE porte le folio de sa sous-entrée,
            # pas celui de son hôte : promouvoir 44 sous-entrées imprimées f0143 depuis une
            # entrée de f0142 les insère **à l'intérieur** de la plage f0142 — et la
            # restauration de l'instantané de f0142 les effaçait toutes, sans quarantaine ni
            # gel périmé. Vécu le 2026-08-14 (`Quesnay de Beaurepaire`, 1890) : 44 entrées
            # disparues de l'écran, le journal seul les redonnant toutes.
            # → on retire les entrées DU FOLIO et on réinsère l'instantané à leur place ; ce qui
            # relève d'un autre folio reste dans la liste, après l'instantané.
            k = sum(1 for e in vol["entrees"][:idx[0]] if e["folio"] != folio)
            reste = [e for e in vol["entrees"] if e["folio"] != folio]
            vol["entrees"] = reste[:k] + entrees + reste[k:]
        else:
            pos = next((i for i, e in enumerate(vol["entrees"]) if e["folio"] > folio),
                       len(vol["entrees"]))
            vol["entrees"][pos:pos] = entrees
    vol["pages_gelees"] = sorted(gel or {})


RE_RANG = re.compile(r"#(\d+)$")


def _decalage(vol: dict, patches: list[dict]):
    """Décalage UNIFORME des `entree_id` de la section, appris sur les ancres non ambiguës.

    ⚠️ Le repli de renumérotation du §9.45 exige que la vedette attendue soit **unique** dans la
    section — sinon il refuse, et c'est la bonne prudence. Mais les homonymes sont 2,6 % des
    entrées (I6 : `Guerre.`, `Agriculture.`, `Instruction publique.` reviennent sous chaque
    budget), et ce sont justement les rubriques que le relecteur rétrograde en série : une seule
    tête gagnée par le builder en amont bloquait **4 patches réels** d'un coup (vécu le
    2026-08-15, une rubrique nue détectée sur f0087).
    → On mesure le décalage sur les patches que l'unicité a su ré-ancrer, et on l'applique aux
    ambigus — la vedette restant **vérifiée** à l'arrivée : on ne relâche pas le garde-fou, on lui
    donne un candidat de plus à tester. Une mauvaise devinette retombe en quarantaine, comme avant.

    ⚠️ **Le décalage n'est PAS uniforme, il est PAR MORCEAUX.** Une tête gagnée au milieu d'une
    section laisse les rangs antérieurs à 0 et décale les suivants de +1 — exiger l'unanimité
    (ma 1ʳᵉ version) ne retenait donc rien dès qu'un patch tombait de chaque côté de l'insertion.
    → on interpole par VOISINAGE de rang, et seulement quand les ancres qui encadrent le rang
    visé s'accordent.
    """
    vus: dict[int, int] = {}
    for p in patches:
        cid, att = p.get("cible") or "", p.get("vedette_attendue")
        m = RE_RANG.search(cid)
        if not (m and att):
            continue
        uniq = [i for i, x in enumerate(vol["entrees"]) if x["vedette"] == att]
        if len(uniq) == 1:
            vus[int(m.group(1))] = uniq[0] - int(m.group(1))
    if not vus:
        return None
    rangs = sorted(vus)

    def delta(r: int) -> int | None:
        i = bisect.bisect_left(rangs, r)
        avant = vus[rangs[i - 1]] if i else None
        apres = vus[rangs[i]] if i < len(rangs) else None
        if avant is not None and apres is not None:
            return avant if avant == apres else None
        return avant if avant is not None else apres

    return delta


def _un_tour(vol: dict, patches: list[dict], gel: dict | None = None,
             restaurer: bool = True) -> tuple:
    """→ (volume patché, patches en quarantaine). Ne modifie pas `vol` en place.

    Le DERNIER patch portant sur une même (cible, op) gagne : le journal est un historique, pas
    un empilement d'effets. Seul `note` s'accumule.
    """
    vol = json.loads(json.dumps(vol))

    # ⚠️ Les ancres se résolvent sur l'arbre neuf, **puis sur les instantanés de gel, qui
    # gagnent**. Le gel fige le CONTENU d'une page, pas ses ancres : quand le périmètre change
    # (un doublon de folio retiré), les `entree_id` postérieurs se décalent et un patch visant
    # une entrée gelée irait chercher son id dans l'arbre neuf — donc une autre vedette, donc la
    # quarantaine. Vécu : un `signaler` sur « Compagnies de chemins de fer. » rejeté sur
    # « Coulondre. » après le retrait de f0143. L'objet du snapshot étant celui qui sera réinséré
    # en fin, le patch s'applique bien à ce qu'on voit.
    # ⚠️ Et la restauration reste EN FIN : une op structurelle traverse les pages (les 14 communes
    # de f0139 deviennent sous-entrées d'une entrée de f0138, qui n'est pas gelée). Restaurer
    # avant priverait l'hôte de ses sous-entrées — mesuré : 17 → 3.
    # ⚠️ **Un patch STRUCTUREL postérieur au gel lève le gel de sa page ET DE SON HÔTE.**
    # Deux raisons, toutes deux vécues le 2026-08-13 :
    #   1. sans lever la page de la CIBLE, rétrograder une entrée d'une page relue n'a aucun
    #      effet visible — la boucle structurelle la retire, puis l'instantané la réinjecte ;
    #   2. sans lever la page de l'HÔTE, le contenu est **PERDU** : les 36 entrées de f0147
    #      rétrogradées sous `Crédits.` (f0146) atterrissaient dans une entrée aussitôt
    #      remplacée par l'instantané de f0146, qui ne les contenait pas. Elles disparaissaient
    #      de l'écran sans trace — le pire mode d'échec possible pour un journal de patches.
    # Corriger une page relue est un acte délibéré du relecteur : il prime sur la protection,
    # qui vise le BUILDER et non lui.
    # ⚠️ **Le critère est « ce patch PEUT-IL changer la liste des entrées ? », pas « son effet
    # est-il en vigueur ? »** La première version ne levait le gel que pour une op structurelle
    # *effective* — donc `annuler` un `retrograder` posé APRÈS le gel ne levait rien, et
    # l'instantané réinjectait la page rétrogradée : l'annulation restait sans effet visible,
    # en silence. Même piège pour `promouvoir`, qui n'était pas dans la liste du tout. Élargir
    # à « toute op qui touche à la liste, annulations comprises » supprime la classe entière.
    # Le sur-coût est nul : lever un gel expose la page au builder, or corriger une page relue
    # est un acte délibéré du relecteur — il prime sur une protection qui vise le BUILDER.
    gel = dict(gel or {})
    par_entree = {e["id"]: e for e in vol["entrees"]}
    ordre = {e["id"]: i for i, e in enumerate(vol["entrees"])}
    # entrées qu'un patch peut absorber dans la précédente (au POUVOIR, annulations comprises)
    absorbees = {p.get("cible") for p in patches
                 if p.get("op") in ("fusionner", "retrograder", "retrograder_item")}
    a_lever = set()
    for i, p in enumerate(patches):
        op = p.get("op")
        if op == "annuler":
            op = p.get("op_annulee") or "retrograder"
        # ⚠️ `sous_entree_item` et `item_sous_entree` sont DANS la liste : ils changent la
        # liste des sous-entrées d'une entrée, c'est-à-dire exactement ce qu'un instantané
        # capture. Sans eux, cliquer `↳` ou `↓ item` sur une page RELUE ne fait rien — le
        # patch part au journal, s'applique, puis `_restaurer` remet l'instantané par-dessus :
        # écran inchangé, aucune quarantaine (5ᵉ occurrence de la leçon nº 7, « un garde-fou se
        # conditionne sur le POUVOIR, pas sur l'effet en vigueur »). Mesuré le 2026-09-07 : les
        # 426 gestes du jour n'ont pris que parce qu'on a regelé 46 folios à la main.
        # ⚠️ `annuler` un `signaler` lève AUSSI : l'instantané capture `e["signalements"]`, donc
        # clore un signalement sur une page relue ne changeait rien à l'écran — le patch part au
        # journal, s'applique, et `_restaurer` remet la page avec son drapeau. C'est la raison
        # pour laquelle les 60 fermetures du 2026-09-07 ont exigé un regel manuel de 46 folios.
        # Le `signaler` lui-même ne lève PAS : poser un drapeau ne doit pas exposer la page au
        # builder, et l'usage est de signaler APRÈS la validation (§6.3-11).
        permises = OPS_STRUCTURELLES + ("promouvoir", "rubrique_page",
                                        "sous_entree_item", "item_sous_entree",
                                        "remonter_items", "assemblee_zone", "scinder_item")
        if p.get("op") == "annuler":
            permises += ("signaler", "qualite")
        if op not in permises:
            continue
        if op == "rubrique_page":
            # ⚠️ Elle lève DEUX pages : celle qu'elle verse (ses entrées disparaissent) et celle
            # de l'hôte, exactement comme `retrograder`. L'hôte est souvent une entrée PROMUE,
            # qui n'existe que dans l'instantané — le repli ci-dessous s'en charge.
            a_lever.add(p.get("folio"))
        e = par_entree.get(p.get("cible"))
        if e is None:
            # ⚠️ **Une entrée PROMUE n'existe que dans l'instantané qui l'a figée.** Le
            # pré-passage ne la trouvait donc pas dans l'arbre du builder, ne levait aucun gel,
            # et l'instantané réinjectait la page telle quelle : rétrograder une entrée promue
            # d'une page relue **n'avait aucun effet, sans quarantaine ni message**. Vécu le
            # 2026-08-14 (`Pêcheries de Terre-Neuve.`, 1890). Le gel se lève sur le folio de
            # l'INSTANTANÉ qui la porte — après quoi les promotions se rejouent et la cible
            # existe de nouveau (2ᵉ tour d'`appliquer`).
            # ⚠️ **TOUS les instantanés qui la portent, pas le premier trouvé.** Une entrée
            # promue est capturée à la fois par l'instantané de la page de son HÔTE (elle y est
            # « engendrée ») et par celui de la page où elle est imprimée : n'en lever qu'un
            # laissait l'autre réinjecter l'hôte d'AVANT la promotion — la sous-entrée source
            # restait à l'écran et chaque clic de plus ajoutait une entrée promue de plus
            # (2026-09-02, `POSTES ET TÉLÉGRAPHES` f0203).
            a_lever |= {fo for fo, g in gel.items()
                        if i >= g["figes"] and any(x["id"] == p.get("cible")
                                                   for x in g["entrees"])}
            continue
        # Patch déjà matérialisé dans l'instantané : il ne doit pas le lever, sinon le gel ne
        # protégerait plus rien (tout patch ancien lèverait tout gel).
        # ⚠️ **Sauf `rubrique_page`, dont l'effet ENJAMBE les pages par construction** : elle
        # absorbe les entrées de `folio` alors que son hôte est ailleurs. L'instantané de l'hôte
        # capture donc le résultat sur l'hôte, jamais la disparition des entrées absorbées — il
        # déclare le patch matérialisé, on ne le rejoue pas, et l'entrée absorbée REVIENT (1916,
        # `Boisneuf, de son ordre du jour`, ressuscitée par l'instantané de f0122 alors que la
        # rubrique vit sur f0125). C'est la 4ᵉ forme du même piège : **un instantané doit
        # capturer TOUT l'effet des patches qu'il déclare matérialisés, sinon `figes` ment.**
        if e["folio"] in gel and i < gel[e["folio"]]["figes"] and op != "rubrique_page":
            continue
        a_lever.add(e["folio"])

        # ⚠️ Même règle pour la page de l'HÔTE : un patch ANTÉRIEUR à son gel y est déjà
        # matérialisé. Sans ce test, un `retrograder` posé avant que la page de l'hôte soit
        # relue levait ce gel à CHAQUE chargement, et le viewer le re-figeait aussitôt
        # (`gels_a_reprendre`) : la page relue restait exposée au builder (1913 f0144,
        # `Octrois.`, levée par le `retrograder` de CIOTAT, 2026-10-06).
        def _hote(f, i=i):
            if not (f in gel and i < gel[f]["figes"] and op != "rubrique_page"):
                a_lever.add(f)
        if op == "promouvoir":
            j = int(p.get("index", -1))
            if 0 <= j < len(e["sous_entrees"]):
                _hote(e["sous_entrees"][j]["folio"])
        elif op in ("fusionner", "retrograder", "retrograder_item"):
            # l'HÔTE est l'entrée précédente : sans lever SA page, le contenu déplacé atterrit
            # dans une entrée aussitôt remplacée par son instantané — et disparaît sans trace.
            # ⚠️ **…et l'hôte RÉEL, au bout de la CHAÎNE.** Si l'entrée précédente est elle-même
            # absorbée (fusionnée, rétrogradée), le contenu remonte jusqu'à la première entrée
            # qui ne l'est pas : il faut lever toutes les pages traversées. Vécu le 2026-10-20
            # (1920 `Budget de 1920.`) : #00156 fusionnée dans #00155 (f0198), puis #00157 dans
            # #00156 ; seule f0199 était levée, l'instantané de f0198 remettait #00155 d'avant,
            # et toute la page f0200 (Art. 10-42) disparaissait de l'écran.
            k = ordre.get(e["id"], 0)
            while k:
                _hote(vol["entrees"][k - 1]["folio"])
                if vol["entrees"][k - 1]["id"] not in absorbees:
                    break
                k -= 1
    for f in a_lever:
        gel.pop(f, None)

    par_id = {e["id"]: e for e in vol["entrees"]}
    figes: dict = {}
    for folio, snap in gel.items():
        for e in snap["entrees"]:
            # ⚠️ **L'instantané d'un folio ne répond QUE pour ce folio.** Les instantanés
            # portent la numérotation d'avant le retrait de f0143 : ceux de f0144 (#00342-362)
            # recouvrent les ids de f0147, et un clic « sous-entrée ↑ » sur f0147 se voyait
            # répondre « Coni à Nice. ». Une première correction — « l'instantané gagne si
            # l'entrée remplacée est sur une page gelée » — ne suffisait pas dès que f0147 était
            # relue à son tour. Les ancres qui ont VRAIMENT glissé sont rattrapées plus bas par
            # le repli sur (id + vedette attendue).
            cur = par_id.get(e["id"])
            if cur is None or cur.get("folio") == folio:
                par_id[e["id"]] = e
                figes[e["id"]] = snap["figes"]
    quarantaine, effectifs, reancrages = [], {}, []
    decalage = _decalage(vol, patches)

    relues: dict = {}
    accumules: dict = {}
    structurelle: dict = {}
    # ⚠️ Une SEULE boucle, dans l'ordre du journal : c'est ce qui rend `annuler` correct. Un
    # annuler doit défaire ce qui précède ET se laisser défaire par une ré-application ultérieure
    # — impossible si on collectait d'abord les annulations pour les appliquer ensuite.
    for i, p in enumerate(patches):
        # Patch déjà MATÉRIALISÉ dans un instantané de gel : on l'ignore, sans quarantaine.
        cid = p.get("cible") or ""
        # ⚠️ Un patch visant une entrée PROMUE (`…#00397~p1`) qui a depuis été consommée par une
        # op structurelle **déjà matérialisée dans l'instantané** ne doit pas partir en
        # quarantaine : le travail est fait, l'id n'existe simplement plus. On le reconnaît à son
        # HÔTE, lui gelé. Sans ça, 7 avertissements fantômes sur des pages parfaitement correctes.
        hote = cid.split("~p")[0] if "~p" in cid else None
        if (cid in figes and i < figes[cid]) or (
                hote and cid not in par_id and hote in figes and i < figes[hote]):
            continue
        if p["op"] in OPS_PAGE:
            relues[p["folio"]] = p.get("valeur", True)
            continue
        e = par_id.get(p.get("cible"))
        if e is None:
            # ⚠️ **L'id d'une entrée PROMUE dérive de son hôte** (`#00268~p0`) : quand le builder
            # gagne des entrées en amont, l'hôte est renuméroté et l'id dérivé ne désigne plus
            # rien — le repli de renumérotation ci-dessous ne s'appliquait pas, faute d'entrée à
            # comparer. Vécu le 2026-08-15 (`Dupuy-Dutemps.`, +10 têtes en capitales nues en
            # amont). Même critère d'identité, même contrainte d'UNICITÉ : une entrée supersédée
            # (devenue sous-entrée par une op structurelle) n'est plus dans `entrees`, donc
            # `uniq` est vide et on quarantaine comme avant.
            att = p.get("vedette_attendue")
            # ⚠️ …mais une ancre DÉRIVÉE ne se replie jamais sur son propre HÔTE. Au 1ᵉʳ tour,
            # l'entrée promue n'existe pas encore : quand l'hôte porte la MÊME vedette que la
            # sous-entrée promue (`Préfets.` sous `Préfets.`, `#00759` → `#00759~p0`), il était
            # « l'unique `Préfets.` » et le `signaler` du relecteur s'y posait en silence (vécu le
            # 2026-10-19, 1918 f0172). Rejeté ici en « entrée introuvable », le patch est rejoué
            # au tour où l'entrée naît. Une entrée devenue native chez le builder (`~p0` →
            # `#00005`) reste ré-ancrée : 3 sections en dépendent.
            hote_cid = cid.split("~p")[0] if "~p" in cid else None
            uniq = [x for x in vol["entrees"] if x["vedette"] == att
                    and x["id"] != hote_cid] if att else []
            if len(uniq) != 1:
                quarantaine.append({**p, "rejet": "entrée introuvable"})
                continue
            e, p = uniq[0], {**p, "cible": uniq[0]["id"]}
            reancrages.append(att)
        attendue = p.get("vedette_attendue")
        if attendue is not None and attendue != e["vedette"]:
            # repli : l'ancre a pu glisser d'une page gelée à l'autre — on cherche une entrée
            # d'instantané qui porte le MÊME id ET la vedette attendue avant d'abandonner.
            for snap in (gel or {}).values():
                cand = next((x for x in snap["entrees"]
                             if x["id"] == p["cible"] and x["vedette"] == attendue), None)
                if cand is not None:
                    e = cand
                    break
        # ⚠️ **Avant le repli de renumérotation**, et c'est l'ordre qui compte : la vedette a pu
        # être COUPÉE AU CADRATIN par `vedettes_cadratin.csv`. L'entrée désignée par l'id est la
        # bonne — chercher un homonyme ailleurs serait précisément le piège du §9.x (une ancre
        # repliée sur la mauvaise cible, sans quarantaine et sans un mot).
        if attendue is not None and attendue != e["vedette"] \
                and coupee_au_cadratin(e["vedette"], attendue):
            attendue = e["vedette"]
        if attendue is not None and attendue != e["vedette"]:
            # ⚠️ **Repli de RENUMÉROTATION** — dernier recours, et volontairement étroit.
            # `entree_id` est positionnel : dès que le builder gagne ou perd une entrée en amont,
            # TOUTES les ancres postérieures de la section glissent. Vécu le 2026-08-15 : une
            # capitale isolée reclassée en séparateur de lettre a fait disparaître une entrée, et
            # **42 patches d'un coup** sont partis en quarantaine (décalage uniforme de −1). Le
            # garde-fou a bien fait son travail — mais sans repli, chaque amélioration du builder
            # coûte une réparation manuelle du journal.
            # Condition : **une seule** entrée de la section porte la vedette attendue. C'est le
            # même critère d'identité que la garde elle-même, donc on ne relâche rien ; en cas
            # d'homonymie (I6, 1 785 entrées) on refuse et on quarantaine, comme avant.
            # ⚠️ …et l'identité admet ici AUSSI la vedette coupée au cadratin. Les deux
            # mécanismes se composent : une ancre peut avoir glissé de rang ET voir sa vedette
            # raccourcie. Vécu le 2026-09-07 : `Chemin de fer métropolitain. — Voy. Paris (Ville
            # de), n° 2.` était ancrée `#00109` quand le builder disait `#00111` ; la garde
            # `coupee_au_cadratin` ne vaut qu'à id CONSTANT, le repli cherchait la vedette
            # entière, ne la trouvait plus, et le `retrograder` partait en quarantaine — la
            # sous-entrée redevenait une entrée, en silence. La contrainte d'UNICITÉ reste
            # entière : c'est elle, pas la forme de la vedette, qui interdit la collision.
            uniq = [x for x in vol["entrees"]
                    if x["vedette"] == attendue or coupee_au_cadratin(x["vedette"], attendue)]
            m = RE_RANG.search(p.get("cible") or "")
            d = decalage(int(m.group(1))) if m and decalage else None
            j = int(m.group(1)) + d if d is not None else None
            if len(uniq) == 1:
                e, p = uniq[0], {**p, "cible": uniq[0]["id"]}
                reancrages.append(attendue)
            elif j is not None and 0 <= j < len(vol["entrees"]) \
                    and vol["entrees"][j]["vedette"] == attendue:
                # vedette AMBIGUË (homonymes) : on tente le décalage uniforme appris sur les
                # ancres non ambiguës — et la vedette est vérifiée à l'arrivée, comme toujours.
                e, p = vol["entrees"][j], {**p, "cible": vol["entrees"][j]["id"]}
                reancrages.append(attendue)
            else:
                quarantaine.append({**p, "rejet": f"vedette changée : « {e['vedette'][:40]} »"})
                continue
        if p["op"] == "annuler":
            vise, code = p.get("op_annulee"), p.get("valeur")
            if vise is None or vise in OPS_STRUCTURELLES:
                if structurelle.get(p["cible"]) in ((vise,) if vise else
                                                    OPS_STRUCTURELLES):
                    structurelle.pop(p["cible"], None)
            for k in [k for k in list(effectifs) + list(accumules)
                      if k[0] == p["cible"] and (vise is None or k[1] == vise)]:
                # ⚠️ `valeur` filtre à l'INTÉRIEUR d'une op cumulative : sans lui, décocher une
                # case à cocher effacerait tous les autres signalements de la même entrée.
                if code is not None and k in accumules:
                    accumules[k] = [x for x in accumules[k] if x.get("valeur") != code]
                    if not accumules[k]:
                        accumules.pop(k)
                    continue
                effectifs.pop(k, None)
                accumules.pop(k, None)
            continue
        if p["op"] in ("note", "signaler", "sous_entree_item", "item_sous_entree",
                       "promouvoir", "qualite", "rubrique_page", "scinder_item",
                       "remonter_items", "assemblee_zone"):
            accumules.setdefault((p["cible"], p["op"]), []).append(p)
            continue
        if p["op"] in OPS_STRUCTURELLES:
            for anc in OPS_STRUCTURELLES:      # une seule structurelle par entrée
                effectifs.pop((p["cible"], anc), None)
            structurelle[p["cible"]] = p["op"]
        effectifs[(p["cible"], p["op"])] = p

    promotions: dict = {}
    differes: list = []
    rubriques: dict = {}          # folio → (id de l'entrée hôte, divisions déclarées)
    for (cible, op), lot in accumules.items():
        e = par_id[cible]
        if op == "note":
            e.setdefault("notes", []).extend(x.get("texte", "") for x in lot)
        elif op == "signaler":
            e.setdefault("signalements", []).extend(
                {"code": x.get("valeur"), "texte": x.get("texte", "")} for x in lot)
        elif op == "qualite":
            # ⚠️ `remplace` : la qualification imprimée est UNE seule, que le NER a coupée en
            # deux (`président` + `rapporteur de la commission …` pour `président ET rapporteur
            # de la commission …`). Ajouter la bonne sans retirer les fausses laisserait trois
            # fonctions là où il y en a une. Les remplacées sont donc **retirées**, et la
            # nouvelle hérite de leur EMPAN RÉUNI — mais seulement s'il fait exactement la
            # longueur du texte déclaré : sinon on préfère une qualité sans position à une
            # position inventée (§6.1).
            anciennes = e.get("qualites") or []
            if any(x.get("remplace") for x in lot):
                e["qualites"] = []
            for x in lot:
                q = {"texte": x["valeur"], "source": "manuel", "folio": e.get("folio")}
                i = (e.get("vedette") or "").find(x["valeur"])
                if i >= 0 and e.get("debut_page") is not None:
                    q["debut_page"] = e["debut_page"] + i
                    q["fin_page"] = q["debut_page"] + len(x["valeur"])
                elif x.get("remplace"):
                    bornes = [(a["debut_page"], a["fin_page"]) for a in anciennes
                              if a.get("debut_page") is not None and a.get("fin_page") is not None]
                    if bornes:
                        d, f = min(b[0] for b in bornes), max(b[1] for b in bornes)
                        if f - d == len(x["valeur"]):
                            q["debut_page"], q["fin_page"] = d, f
                e.setdefault("qualites", []).append(q)
        elif op == "rubrique_page":
            for x in lot:
                rubriques[x["folio"]] = x
        elif op == "promouvoir":
            # ⚠️ On ne fait que STOCKER : valider ici serait valider trop tôt (cf. la passe de
            # promotion, après le parcours structurel).
            promotions[cible] = lot
        else:
            # ⚠️ `↳`, `↓ item` et `scinder_item` sont DIFFÉRÉS après la passe structurelle.
            differes.append((cible, op, lot))

    for (cible, op), p in effectifs.items():
        e = par_id[cible]
        e.setdefault("patchs", []).append(op)
        if op == "retyper":
            e["type"], e["source_type"] = p["valeur"], "manuel"
        elif op == "graphie":
            e["vedette_corrigee"] = p["valeur"]
        elif op == "valider":
            e["valide"] = True
        elif op in ("typer_ref", "valeur_ref"):
            for r in _refs(e):
                if r["folio"] == p["folio"] and r["debut_page"] == p["debut_page"]:
                    r["type" if op == "typer_ref" else "valeur"] = p["valeur"]
                    r["source"] = "manuel"

    # ── Opérations STRUCTURELLES, en UN SEUL parcours AVANT ────────────────────────────────
    # ⚠️ Une passe arrière naïve est fausse sur une CHAÎNE : rétrograder 14 entrées
    # consécutives rattachait chacune à la précédente (elle-même rétrogradée) au lieu de
    # l'entrée hôte, et `_retrograder` perdait au passage les sous-entrées déjà accrochées.
    # En avançant, `sortie[-1]` EST le prédécesseur conservé — donc l'hôte, par construction.
    ops_par_entree: dict = {}
    for (cid, op) in effectifs:
        ops_par_entree.setdefault(cid, set()).add(op)

    sortie: list = []
    versees: set = set()
    absorbee_dans: dict = {}      # id d'une entrée absorbée → id de l'entrée qui l'a reçue
    hotes_versees: set = set()
    for e in vol["entrees"]:
        # ── page entière versée dans une rubrique ────────────────────────────────────────
        # ⚠️ En UN SEUL bloc par folio, pas entrée par entrée : un paragraphe peut être partagé
        # entre deux entrées, et le recoller exige de les voir ensemble.
        if e.get("folio") in rubriques:
            patch_rub = rubriques[e["folio"]]
            hote_id = patch_rub["cible"]
            # ⚠️ L'hôte n'est PAS forcément `sortie[-1]` : une entrée promue peut naître au 2ᵈ
            # essai, donc après le parcours (`Vérification de pouvoirs.` → `…~p1`). On le cherche
            # dans tout ce qui est conservé, et si rien ne correspond on rejette en « entrée
            # introuvable » — le seul libellé que la boucle multi-tours sait REJOUER. Un autre
            # message serait définitif, et le geste échouerait **en silence** au tour où l'hôte
            # n'existe pas encore.
            # ⚠️ **On ATTEND l'hôte, on ne le rejette pas.** Une rubrique commence souvent sur
            # la page de son propre hôte (`Interpellations.` ouvre la sienne) : le parcours
            # rencontre alors les entrées d'AVANT la rubrique en premier, et l'hôte n'est pas
            # encore dans `sortie`. Rejeter là condamnait le patch alors qu'il suffisait de
            # laisser l'entrée suivre son cours — le versement se déclenche à l'entrée d'après.
            # L'échec ne se conclut donc qu'à la FIN du parcours (voir plus bas).
            # ⚠️ **Le versement lui-même est différé APRÈS le parcours** (voir plus bas) : ici
            # on ne fait qu'ABSORBER. Sinon l'ordre des sous-entrées suit l'ordre des ENTRÉES
            # rencontrées, qui n'est pas l'ordre des pages — une rubrique dont seules les
            # dernières pages portent des entrées (`Questions écrites` 1912 : f0173-f0176) voyait
            # ses divisions 2303-2518 versées AVANT les 1319-2302, à l'écran comme à l'export.
            hote = next((x for x in reversed(sortie) if x["id"] == hote_id), None)
            if hote is not None:
                d0 = e.get("debut_page") or 0
                borne, dep = patch_rub.get("jusqu_a"), patch_rub.get("depuis")
                if (borne is None or d0 < borne) and (dep is None or (e.get("fin_page") or 0) > dep):
                    continue          # absorbée par la rubrique
                # au-delà de la borne, l'entrée reprend son cours normal
        ops = {structurelle.get(e["id"])}
        if "supprimer" in ops:
            continue
        if "fusionner" in ops and sortie:
            prec = sortie[-1]
            prec["items"] += e["items"]
            prec["sous_entrees"] += e["sous_entrees"]
            prec["paragraphes"] += e["paragraphes"]
            prec.setdefault("fusions", []).append(e["vedette"])
            absorbee_dans[e["id"]] = prec["id"]
            continue
        if "retrograder_item" in ops and sortie:
            prec = sortie[-1]
            absorbee_dans[e["id"]] = prec["id"]
            # La cible est la DERNIÈRE sous-entrée de l'hôte — celle que le `retrograder` du
            # département vient de créer. Sans sous-entrée, l'entrée hôte elle-même : on ne
            # perd rien, et l'écran le montre.
            # ⚠️ Le drapeau `dans: "entree"` force la cible sur l'ENTRÉE, sous-entrées ignorées.
            # Cas vécu (`Chemins de fer.`, 1911 chambre) : l'hôte portait 8 sous-entrées qui sont
            # les fragments d'une seule liste `V. X, Y, Z` cassée par le builder. Verser dedans
            # aurait prolongé l'artefact au lieu de rattacher les rubriques à leur entrée.
            # Aucun défaut : rien dans la donnée ne dit lequel des deux niveaux s'applique,
            # c'est au relecteur de le dire.
            p_ri = effectifs.get((e["id"], "retrograder_item"), {})
            cible = (prec if p_ri.get("dans") == "entree" or not prec.get("sous_entrees")
                     else prec["sous_entrees"][-1])
            # ⚠️ `garder_sous_entrees` : les sous-entrées de l'entrée versée sont de VRAIES
            # sous-entrées de l'hôte, qu'elle avait avalées — elles y retournent, à la suite, au
            # lieu de descendre en items. Cas (Mathieu, 2026-10-01, 1936 f0249-f0250) : la
            # dernière fausse entrée `Commission des travaux publics` portait `GROUPES`,
            # `RADIODIFFUSION DES SÉANCES` et `RÈGLEMENT`, sous-entrées de `Chambre des députés`.
            # Sans le drapeau, comportement inchangé.
            if p_ri.get("garder_sous_entrees"):
                cible.setdefault("items", []).extend(
                    _items_depuis_entree({**e, "sous_entrees": []}))
                prec["sous_entrees"] = (prec.get("sous_entrees") or []) + e["sous_entrees"]
                continue
            cible.setdefault("items", []).extend(_items_depuis_entree(e))
            continue
        if "retrograder" in ops and sortie:
            prec = sortie[-1]
            absorbee_dans[e["id"]] = prec["id"]
            label, items, fin = (e.get("vedette_corrigee") or e["vedette"],
                                 e["items"], e["fin_page"])
            # ⚠️ `coupe` — **la vedette n'est pas TOUT le libellé**. Vécu le 2026-09-01 (1911
            # chambre, f0153) : le gras de l'OCR couvre `N° 38. — Sur les mesures …` en entier,
            # alors que le libellé de la sous-entrée est le seul NUMÉRO et que la suite est son
            # acte — c'est ainsi que le builder a rendu les 184 interpellations suivantes, dont
            # le libellé fait 5 caractères. Sans découpage, la 38ᵉ en portait 86 au milieu
            # d'elles. L'offset est **déclaré dans le patch**, comme les `divisions` d'une
            # `rubrique_page` : rien ici ne sait où finit un numéro, et le texte de la page
            # n'est pas dans l'arbre. Sans le drapeau, comportement inchangé.
            coupe = effectifs.get((e["id"], "retrograder"), {}).get("coupe")
            k = (None if coupe is None or e.get("debut_page") is None
                 else coupe - e["debut_page"])
            if k is not None and 0 < k < len(e["vedette"]):
                label, reste = e["vedette"][:k].strip(), e["vedette"][k:].strip()
                fin = coupe
                items = [json.loads(json.dumps(x)) for x in items]
                if items:
                    _prefixer_tete(items[0], reste, coupe)
                else:
                    items = [{**ITEM_VIDE, "texte": reste, "folio": e["folio"],
                              "debut_page": coupe, "fin_page": e["fin_page"]}]
            prec["sous_entrees"].append({
                "label": label, "rendu": e["rendu"],
                # `origine` = l'entrée d'où elle vient. C'est ce qui permet au viewer de
                # proposer, SUR la sous-entrée elle-même, l'annulation du `retrograder` —
                # c'est-à-dire la restauration de l'entrée VRAIE (son id, ses qualités, ses
                # propres sous-entrées), et non une promotion qui n'en recréerait qu'une copie.
                "assemblee": False, "retrogradee": True, "origine": e["id"], "folio": e["folio"],
                "debut_page": e["debut_page"], "fin_page": fin,
                "items": items, "paragraphes": e["paragraphes"]})
            prec["sous_entrees"] += e["sous_entrees"]      # ne rien perdre en chemin
            continue
        sortie.append(e)
        # ── `promouvoir`, 1ᵉʳ essai : TOUT DE SUITE, pour que la promue puisse HÉBERGER ────
        # ⚠️ Une promotion n'est pas seulement un déplacement : la promue devient `sortie[-1]`,
        # donc **l'hôte des `retrograder`/`fusionner` qui suivent**. Le cas vécu (2026-08-14,
        # `Questions.` 1889 chambre) : le builder avait laissé `Questions.` sous-entrée de
        # `Questeurs.`, et les trois entrées suivantes — qui sont ses questions — se
        # rétrogradaient sur `Questeurs.` faute d'autre prédécesseur conservé. Promue trop
        # tard, `Questions.` sortait **vide** et les trois restaient chez la voisine.
        lot = promotions.get(e["id"])
        if lot:
            pris, ko = _resoudre_promotions(e, lot)
            if pris and not ko:              # tout résout ici → on promeut tout de suite
                promotions.pop(e["id"])
                sortie.extend(_promues(e, pris))

    # ── Rubriques qu'AUCUNE entrée n'a déclenchées ────────────────────────────────────────
    # ⚠️ **Le versement ne peut pas dépendre de la présence d'une entrée sur la page.** Vécu le
    # 2026-09-01 (1912 chambre, `Questions écrites`) : la rubrique court sur 22 folios et le
    # builder n'en a fait qu'UNE entrée, sur le premier — les folios f0156 à f0172 ne portent
    # donc AUCUNE entrée, et le versement, déclenché par le parcours, n'avait jamais lieu. Le
    # patch partait en « entrée introuvable » alors que l'hôte était là, sous les yeux.
    # On rejoue donc ici ce que le parcours aurait fait : absorber les entrées de la page qui
    # tombent dans la rubrique, puis verser. Une rubrique qui n'a toujours pas d'hôte se DIT en
    # « entrée introuvable », le seul libellé que la boucle multi-tours sait rejouer (l'hôte est
    # souvent une entrée promue, qui n'existe qu'au tour suivant).
    for folio_r, patch_r in rubriques.items():
        if folio_r in versees:
            continue
        hote = next((x for x in reversed(sortie) if x["id"] == patch_r["cible"]), None)
        if hote is None:
            quarantaine.append({**patch_r, "rejet": "entrée introuvable"})
            continue
        versees.add(folio_r)
        hotes_versees.add(hote["id"])
        borne, dep = patch_r.get("jusqu_a"), patch_r.get("depuis")
        sortie[:] = [x for x in sortie
                     if not (x.get("folio") == folio_r and x["id"] != hote["id"]
                             and (borne is None or (x.get("debut_page") or 0) < borne)
                             and (dep is None or (x.get("fin_page") or 0) > dep))]
        _verser_rubrique(
            hote, vol["entrees"], patch_r.get("divisions") or [],
            [x for x in vol.get("paragraphes", []) if x.get("folio") == folio_r],
            borne, folio_r, dep, patch_r.get("refs"), bool(patch_r.get("refondre")))

    # ⚠️ Une sous-entrée dont le LIBELLÉ a été versé dans une rubrique (et dont tous les items
    # sont partis avec) n'a plus de raison d'être : la laisser produirait une coquille vide
    # portant un fragment de texte qui vit désormais dans un item. Cas vécu : les deux
    # sous-entrées `militaires.` et `avec lui en Algérie.`, nées d'un gras d'OCR au milieu d'une
    # phrase. La condition « plus aucun item » interdit d'effacer ce qui a du contenu ailleurs.
    # ⚠️ Balayage FINAL : on retire ici les items marqués `_verse` (ils vivent désormais dans une
    # division) et les sous-entrées vidées dont le libellé est parti avec. Différé, parce que la
    # page suivante a besoin de voir l'item pour en verser la queue.
    for e in vol["entrees"]:
        for n in [e] + list(e.get("sous_entrees") or []):
            if n.get("items"):
                n["items"] = [it for it in n["items"] if not it.pop("_verse", False)]
        ses = e.get("sous_entrees")
        if not ses:
            continue
        e["sous_entrees"] = [s for s in ses if not (s.pop("_consommee", False) and not s.get("items"))]

    # ⚠️ **L'ordre des sous-entrées d'une rubrique est celui des PAGES, pas celui des gestes.**
    # Le versement est différé après le parcours, or les ops structurelles s'appliquent PENDANT :
    # un `retrograder` sur le même hôte insérait sa sous-entrée avant les 37 divisions qui la
    # précèdent — `N° 38.` sortait en TÊTE des interpellations de 1911. Le tri est STABLE, ne
    # touche que les hôtes ayant reçu un versement, et ne s'applique que si toutes les
    # sous-entrées portent une page : sans clé complète, on ne réordonne rien.
    # ⚠️ Il vient **avant la passe de promotion**, parce que `emporte` se lit sur la liste
    # AFFICHÉE : une division déclarée est ajoutée en fin de liste, et sans le tri elle
    # emporterait ses sœurs au lieu des `Chambre.`/`Sénat.` qui la suivent sur la page. Le
    # revers est réel — une sous-entrée parasite tardive tombe alors dans le lot d'une
    # promotion antérieure ; c'est ce que le compte explicite de `emporte` permet de borner.
    for e in vol["entrees"]:
        ses = e.get("sous_entrees") or []
        if e["id"] in hotes_versees and ses and all(
                s.get("folio") and s.get("debut_page") is not None for s in ses):
            ses.sort(key=lambda s: (s["folio"], s["debut_page"]))

    # ── `↳` et `↓ item`, DIFFÉRÉS : la passe structurelle a fini de bouger les listes ─────
    # ⚠️ Ces deux gestes portent sur les SOUS-ENTRÉES et les ITEMS d'une entrée — c'est-à-dire
    # sur ce que `fusionner` et `retrograder` viennent de remanier. Appliqués dans la passe
    # `accumules`, ils travaillaient sur une liste PÉRIMÉE : l'entrée absorbée fait remonter ses
    # propres sous-entrées en sœurs chez l'hôte, et elles n'existent pas encore à ce moment-là.
    # Mesuré le 2026-09-07 : 17 `item_sous_entree` inertes sur deux entrées (`Ministère de
    # l'intérieur` f0207, les 5 sous-entrées de `Montauban` rétrogradé ; `Crédits
    # extraordinaires.` f0123, les 12 de `Foix.` fusionné) — **sans quarantaine et sans
    # message**, le mode d'échec du projet. Différer les rend vrais partout : le geste voit
    # désormais exactement la liste que le viewer affiche, ce qui est la condition posée par la
    # leçon nº 1 (« l'index qu'un bouton envoie doit être calculé sur la liste qui le validera »).
    par_sortie = {e["id"]: e for e in sortie}
    for cible_d, op_d, lot_d in differes:
        # ⚠️ **Une entrée ABSORBÉE n'est plus à l'écran : son geste différé vise son HÔTE.** Ses
        # sous-entrées sont parties chez l'hôte (`fusionner`, `retrograder`, `garder_sous_entrees`)
        # et l'objet d'origine n'est plus qu'un orphelin hors de l'arbre. Le geste s'y appliquait
        # quand même : le libellé y était trouvé, ses items rangés dans l'orphelin, et l'hôte
        # gardait la sous-entrée telle quelle — **ni effet, ni quarantaine**. Vécu le 2026-10-23
        # (1920 `Impôts.`, f0226-f0230) : `↓ item` sur `Évaluation des stocks.`, puis `fusionner`
        # de son entrée. On remonte la chaîne des absorptions jusqu'à l'entrée conservée ; un
        # libellé qui n'y est plus (descendu en item) part alors en quarantaine, à voix haute.
        hote_d = cible_d
        while hote_d in absorbee_dans and hote_d not in par_sortie:
            hote_d = absorbee_dans[hote_d]
        e = par_sortie.get(hote_d) or par_id.get(cible_d)
        if e is None:
            quarantaine.extend({**x, "rejet": "entrée absente de l'arbre"} for x in lot_d)
        elif op_d == "item_sous_entree":
            _demouvoir_sous_entrees(e, lot_d, quarantaine)
        elif op_d == "scinder_item":
            _scinder_items(e, lot_d, quarantaine)
        elif op_d == "remonter_items":
            _remonter_items(e, lot_d, quarantaine)
        elif op_d == "assemblee_zone":
            _assemblee_zone(e, lot_d, quarantaine)
        else:
            _promouvoir_items(e, lot_d, quarantaine)

    # ── `promouvoir`, 2ᵈ essai : APRÈS le parcours, pour ce qui n'existait pas encore ──────
    # ⚠️ Une sous-entrée peut VENIR d'un `retrograder` postérieur : elle n'est pas dans la liste
    # du builder, c'est la boucle ci-dessus qui l'y ajoute. La valider au 1ᵉʳ essai la mettait
    # en quarantaine — or le bouton du viewer numérote ce qui est AFFICHÉ, c'est-à-dire la liste
    # patchée. Les deux vues doivent être la même, sinon l'op est impossible **et l'échec est
    # muet** : le patch part au journal, la page se recharge à l'identique, et l'écran « ne
    # rafraîchit pas » (vécu sur `Octrois` le 2026-08-14). Deux essais, donc, et aucun ordre à
    # arbitrer : au plus tôt pour héberger, au plus tard pour exister.
    # L'id dérive de l'hôte (`…#00281~p3`) : il ne collide avec rien et surtout **ne décale
    # aucun `entree_id` existant** — renuméroter la section invaliderait tous les patches
    # postérieurs, ce que le journal ne doit jamais faire.
    finale: list = []
    for e in sortie:
        finale.append(e)
        lot = promotions.pop(e["id"], None)
        if not lot:
            continue
        pris, ko = _resoudre_promotions(e, lot)
        # ⚠️ quarantaine PAR PATCH, pas par lot : un clic sur un libellé disparu ne doit pas
        # annuler les autres promotions de la même rubrique.
        quarantaine.extend({**x, "rejet": "sous-entrée introuvable"} for x in ko)
        if pris:
            finale.extend(_promues(e, pris))
    # une promotion dont l'hôte a lui-même disparu (supprimé, fusionné, rétrogradé) n'a plus de
    # support : elle se DIT, elle ne se perd pas en silence.
    for lot in promotions.values():
        quarantaine.extend({**x, "rejet": "entrée hôte absente de l'arbre"} for x in lot)
    vol["entrees"] = finale


    # ── Restauration des pages GELÉES, AVANT toute résolution d'ancre ──────────────────────
    # On remet l'instantané À SA PLACE dans la liste : une page relue garde son contenu ET son
    # rang, sinon l'ordre alphabétique de la section serait cassé par la substitution.
    # ⚠️ **En tête, et pas à la fin.** Le gel fige le CONTENU d'une page, pas ses ancres : quand
    # le périmètre change (un doublon de folio retiré), les `entree_id` postérieurs se décalent,
    # et un patch visant une entrée gelée allait chercher l'id dans l'arbre NEUF — donc une
    # autre vedette, donc la quarantaine. Vécu : un `signaler` sur « Compagnies de chemins de
    # fer. » rejeté sur « Coulondre. » après le retrait de f0143. En restaurant d'abord, les
    # ancres résolues sont celles de l'instantané, qui sont celles que le patch a vues.
    # Corollaire assumé : une page gelée reste corrigeable à la main — le gel protège du
    # BUILDER, pas du relecteur.
    if restaurer:
        _restaurer(vol, gel)

    vol["pages_relues"] = sorted(f for f, v in relues.items() if v)
    for pg in vol["pages"]:
        pg["relue"] = relues.get(pg["folio"], False)
    vol["patches_appliques"] = len(effectifs)
    vol["patches_quarantaine"] = len(quarantaine)
    vol["patches_reancres"] = len(reancrages)
    # `actifs` = ce qui est réellement en vigueur, annulations déduites. C'est la seule liste
    # affichable : une opération STRUCTURELLE fait disparaître son entrée de `entrees` (elle est
    # devenue sous-entrée, ou fusionnée), donc son bouton « annuler » ne peut pas vivre dessus.
    actifs = list(effectifs.values()) + [x for lot in accumules.values() for x in lot]
    for a in actifs:
        a["_folio"] = par_id[a["cible"]]["folio"]
    return vol, quarantaine, actifs, gel


def gels_perimes(vol: dict, patches: list[dict], gel: dict) -> list[str]:
    """Folios dont l'INSTANTANÉ ne dit plus la même chose que l'arbre reconstruit.

    ⚠️ **Un gel se périme en silence, et c'est son défaut natif.** Il protège une page relue des
    régressions du builder — mais il la protège aussi des changements LÉGITIMES. Vécu : le
    retrait du doublon f0143 a rebranché la continuation de f0144 sur la dernière entrée de
    f0141 ; l'instantané de f0141, pris avant, gardait l'item tronqué, et **la fin de l'entrée
    « Colonies » avait purement disparu de l'affichage**. Rien ne le signalait.

    Retirer une page change le flux de la section : les instantanés des pages voisines sont
    alors périmés par construction. On les DÉTECTE ici, on ne décide pas à la place du
    relecteur — le viewer propose de rafraîchir la page concernée.
    """
    ref, _, _ = appliquer(vol, patches, {})
    perimes = []
    for folio, snap in (gel or {}).items():
        a = [(e["vedette"], len(e["items"]), len(e["sous_entrees"]), len(e["paragraphes"]))
             for e in ref["entrees"] if e["folio"] == folio]
        b = [(e["vedette"], len(e["items"]), len(e["sous_entrees"]), len(e["paragraphes"]))
             for e in snap["entrees"]]
        if a != b:
            perimes.append(folio)
    return sorted(perimes)


def _verser_rubrique(hote: dict, entrees: list, divisions: list, paras: list,
                     jusqu_a: int | None, folio: str, depuis: int | None = None,
                     refs_sup: list | None = None, refondre: bool = False) -> None:
    """Verse une PAGE entière dans `hote`, redécoupée sur ses propres paragraphes.

    ⚠️ Pourquoi une op de PAGE et non un patch par entrée : sur une page dont l'OCR a perdu
    le gras (§5.7), le découpage en entrées est lui-même faux — le titre de division est
    enfoui au MILIEU d'un item (`… 2064.\n\nTroyes (1ʳᵉ circ.). — …`) et plusieurs
    circonscriptions ne sont pas des entrées du tout. Aucun geste par entrée ne rattrape ça.

    Le découpage se refait donc sur les **paragraphes**, que le builder a correctement
    délimités (c'est leur RÔLE qu'il a manqué, pas leur frontière) : un paragraphe = un item,
    sauf ceux que le patch déclare `divisions`, qui ouvrent une sous-entrée.

    ⚠️ Les labels des divisions viennent du PATCH, jamais d'une devinette du moteur : le texte
    des pages n'est pas dans l'arbre, et un titre non couvert par un item serait invisible ici.
    C'est la méthode du projet — le détecteur trie, l'humain tranche, le journal rend la
    décision rejouable (§8).
    """
    # ⚠️ Une rubrique se termine SOUVENT au milieu d'une page : sur f0175, l'index
    # alphabétique reprend à `Verlot.` après `Cochinchine française.`. Sans borne déclarée,
    # tout le reste de la page tombait sous la dernière division (`COLONIES` : 48 items au
    # lieu de 15), et l'erreur ne se voit qu'en lisant les items un par un.
    if jusqu_a is not None:
        paras = [p for p in paras if p["debut_page"] < jusqu_a]
    div = {d["debut_page"]: d for d in divisions}
    zones = {(d["debut_page"], d["fin_page"]) for d in divisions}
    bornes_p = sorted(paras, key=lambda x: x["debut_page"])
    coupes = sorted({x for p in bornes_p for x in (p["debut_page"], p["fin_page"])}
                    | {x for d in divisions for x in (d["debut_page"], d["fin_page"])}
                    | {x for x in (depuis, jusqu_a) if x is not None})

    # ⚠️ **Un PARAGRAPHE = un item**, et c'est tout l'enjeu du regroupement. Découper les items
    # à chaque frontière sans les recoller produit des miettes (`s.`, `A`, `,`) : un item du
    # builder chevauche la fin d'un paragraphe et le début du suivant, donc ses morceaux
    # appartiennent à deux paragraphes différents et doivent être réunis avec ceux des items
    # voisins. Sans ce regroupement, `AUBE` sortait à 26 items au lieu de 6.
    groupes: dict = {}
    hors: list = []

    def _para(o):
        c = None
        for pg in bornes_p:
            if pg["debut_page"] <= o < pg["fin_page"]:
                return pg["debut_page"]
            if pg["debut_page"] <= o:
                c = pg["debut_page"]
        return c

    # ⚠️ Ici la vedette n'est PAS recollée en tête d'item comme dans `_items_depuis_entree` :
    # ce recollage insère un espace là où le `.md` en a d'autres (`Rodez.** — …`), donc
    # `texte[k]` ne correspond plus à `md[debut_page + k]` et toute coupe ultérieure décale.
    # Mesuré : `Rodez` sortait `odez`, `Alger` sortait `lger`. La vedette entre donc comme un
    # MORCEAU, avec ses propres offsets — le regroupement par paragraphe la recolle, puisque
    # la vedette et son corps vivent dans le même paragraphe.
    def _fils(e: dict) -> list:
        """Les sous-entrées de `e` que le versement a le droit de reprendre.

        ⚠️ De l'HÔTE, par défaut : AUCUNE. Elles portent déjà ce que les pages précédentes y ont
        mis, et les reprendre les duplique — `Saint-Girons`, accroché à ARIÈGE depuis f0167,
        revenait au traitement de f0168 et y gagnait un « A ».
        ⚠️ Le drapeau **`refondre`** les rend au versement, parce qu'une rubrique dont la
        structure vit DANS l'hôte est autrement intouchable : 1916 f0125, où les 6 titres
        `inline` des interpellations 63-77 doivent être refondus avec leur numéro, resté collé
        en fin de l'item d'à côté. Aucun défaut ne convient : rien dans la donnée ne distingue
        « ces sous-entrées sont le résultat qu'on veut garder » de « ce sont l'artefact à
        refondre ». Restent toujours écartées celles qu'un versement ANTÉRIEUR a créées
        (`origine` = l'hôte lui-même), qui seraient dupliquées à coup sûr.
        """
        fils = list(e.get("sous_entrees") or [])
        if e.get("id") != hote.get("id"):
            return fils
        if not refondre:
            return []
        return [s for s in fils if s.get("origine") != hote.get("id")]

    # ⚠️ **Un même nœud est atteignable par DEUX entrées.** `retrograder` fait
    # `prec["sous_entrees"] += e["sous_entrees"]` : les sous-entrées de l'entrée rétrogradée
    # sont désormais dans la liste de l'hôte **sans quitter la sienne** (mêmes objets), et
    # l'entrée source reste dans `vol["entrees"]`. Sous `refondre`, le parcours les voyait donc
    # deux fois et le regroupement recollait chaque texte à lui-même (l'item de la 63ᵉ
    # interpellation sortait à 597 caractères pour 298 d'empan). On énumère les nœuds UNE fois,
    # par identité.
    vus: set = set()
    noeuds: list = []
    for _e in entrees:
        for _src in [_e] + _fils(_e):
            if id(_src) in vus:
                continue
            vus.add(id(_src))
            noeuds.append((_e, _src))

    def _morceaux():
        # ⚠️ L'hôte lui-même doit rester lisible : quand le gras de l'OCR déborde sur tout le
        # paragraphe, c'est SA vedette qui contient la rubrique à découper. Le périmètre de ses
        # sous-entrées, lui, se décide dans `_fils`.
        for e, src in noeuds:
            # ⚠️ **Le texte source, jamais `vedette_corrigee`.** Une `graphie` est une correction
            # d'AFFICHAGE : elle raccourcit le texte sans toucher aux offsets, qui restent ceux
            # du `.md`. L'utiliser ici cassait l'égalité `texte[k] == md[debut_page + k]` dont
            # dépend tout le découpage — `Interpellations.` (16 car.) portait les offsets d'un
            # paragraphe de 229, et le contenu du n° 1 disparaissait, tout décalé d'un cran.
            tete = (src.get("vedette") or src.get("label") or "").strip()
            if tete and src.get("debut_page") is not None:
                yield {**ITEM_VIDE, "texte": tete, "folio": src.get("folio"),
                       "debut_page": src["debut_page"],
                       "fin_page": src.get("fin_page", src["debut_page"] + len(tete)),
                       "tete_entree": tete, "origine": src.get("id") or e["id"]}
            for it in (src.get("items") or []):
                yield {**it, "origine": src.get("id") or e["id"]}

    def _sur_la_page(m):
        # ⚠️ Les offsets sont PAGE-LOCAUX (§4) : ceux de f0168 et de f0169 se recouvrent tous
        # deux à partir de 0. Une entrée à cheval porte des items de la page suivante, et sans
        # ce filtre ils tombaient dans un paragraphe de la page courante « par coïncidence
        # numérique » — `Arcis-sur-Aube` se retrouvait recollé avec `Dinan (2ᵉ circ.)`, qui est
        # dans les Côtes-du-Nord, deux pages plus loin. Chaque morceau est traité par la page
        # dont il porte le folio, et par elle seule.
        return m.get("folio") == folio

    # ⚠️ **La QUEUE d'un item à cheval sur deux pages.** Le découpage par offset ne garde que la
    # tête (`texte[0 : fin - debut]`) : le reste vit dans `empans`, sur la page suivante, et n'y
    # a AUCUN nœud à lui. Sans rattrapage, 6 questions écrites de 1912 perdaient leur fin **et
    # leurs renvois**, sans un mot. Mais la recoller est FAUX quand la page suivante porte ses
    # propres nœuds pour ce texte — `Vérification de pouvoirs` 1910, où `CÔTES-DU-NORD` et
    # `Dinan (1ʳᵉ circ.)` existent des deux côtés et sortiraient en double. Rien à déclarer :
    # **on regarde si l'intervalle est déjà couvert**, et on ne verse que ce qui ne l'est pas.
    primaires = [it for it in _morceaux() if _sur_la_page(it)]
    couvert = [(it["debut_page"], it.get("fin_page") or it["debut_page"])
               for it in primaires if it.get("debut_page") is not None]
    queues: list = []
    for it in _morceaux():
            emp = it.get("empans") or []
            # ⚠️ `_verse` : la queue n'est orpheline que si sa TÊTE a été re-versée (donc
            # tronquée) par la page précédente. Si la page d'avant n'a rien versé — cas d'une
            # rubrique où l'on ne déclare que des DIVISIONS —, l'item est resté entier et
            # reverser sa queue la duplique.
            if not it.get("_verse") or _sur_la_page(it) or len(emp) < 2 \
                    or emp[-1].get("folio") != folio:
                continue
            a_q, b_q = emp[-1]["debut_page"], emp[-1]["fin_page"]
            if any(x < b_q and y > a_q for x, y in couvert):
                continue                           # la page suivante a déjà son propre nœud
            # ⚠️ La queue s'ancre sur le DÉBUT de son empan, jamais sur sa fin : le recollage
            # du builder `rstrip()` la dernière page, donc `fin_page` peut dépasser le texte
            # d'un caractère — compter à rebours décalait tout d'un cran (`CÔTES-DU-NORD`
            # sortait `\nCÔTES-DU-NORD`, puis un item « D » et un item « inan (1ʳᵉ circ.) »).
            # Le séparateur inter-pages n'est que des sauts de ligne : aucune page ne commence
            # par un `\n`, donc le `lstrip` ne mord jamais sur du texte.
            tete = (it.get("fin_page") or it["debut_page"]) - it["debut_page"]
            txt = (it.get("texte") or "")[tete:].lstrip("\n")
            if not txt or len(txt) > b_q - a_q:
                continue                           # queue incohérente : on s'abstient
            b_q = a_q + len(txt)
            # ⚠️ `_verse` ne se recopie PAS : l'item source est déjà marqué par le versement de
            # SA page, et le balayage final aurait emporté la queue avec lui — elle disparaissait
            # après avoir été correctement construite, sans un mot.
            queues.append({**{k: v for k, v in it.items() if k != "_verse"},
                           "folio": folio, "debut_page": a_q, "fin_page": b_q,
                           "texte": txt,
                           "empans": [{**emp[-1], "fin_page": b_q}],
                           "segments": [], "unites": [], "_queue": True,
                           "refs": [r for r in (it.get("refs") or []) if r.get("folio") == folio]})

    for it in primaires + queues:
            d0 = it.get("debut_page")
            if d0 is None:
                hors.append(it)
                continue
            f0 = it.get("fin_page", d0)
            interieures = [b for b in coupes if d0 < b < f0]
            for a, b in zip([d0] + interieures, interieures + [f0]):
                if depuis is not None and b <= depuis:
                    continue                       # avant la rubrique
                if jusqu_a is not None and a >= jusqu_a:
                    continue                       # après la rubrique
                if any(a >= x and b <= y for x, y in zones):
                    continue                       # ce morceau EST le titre : il devient label
                bout = _tronquer(it, a, b)
                if not (bout.get("texte") or "").strip():
                    continue
                # ⚠️ La clé de groupe combine le PARAGRAPHE et la DIVISION active : une
                # division peut couper un paragraphe en son milieu (`Interpellations. — No 1.
                # — …`). Grouper sur le seul début de paragraphe rangeait le contenu du n° 1
                # AVANT sa propre division — tout glissait d'un cran, le n° 1 recevant le
                # texte du n° 2, sans que rien ne le signale.
                dact = max((d["fin_page"] for d in divisions if d["debut_page"] <= a),
                           default=0)
                groupes.setdefault(max(_para(a) or 0, dact), []).append((a, bout))

    # ⚠️ **Un item versé doit être RETIRÉ de là où il vivait**, sinon il compte DEUX fois : une
    # fois dans sa division neuve, une fois là où le builder l'avait mis. Le cas ne s'était
    # jamais présenté — les hôtes précédents (`Crédits.`, `10ᵉ législature.`) n'avaient aucun
    # item sur la page versée. Il devient la règle dès que la rubrique EST un long bloc d'items :
    # les 1 860 questions écrites de 1912, que le builder avait toutes rangées sous une seule
    # entrée, seraient sorties en double. On ne retire que ce qui tient ENTIÈREMENT dans la zone
    # versée : un item à cheval sur la borne garde sa tête là où elle est.
    def _consomme(it):
        d0 = it.get("debut_page")
        f0 = it.get("fin_page")
        return (it.get("folio") == folio and d0 is not None
                and (depuis is None or d0 >= depuis)
                and (jusqu_a is None or (f0 if f0 is not None else d0) <= jusqu_a))

    # ⚠️ Le retrait est DIFFÉRÉ (marquage, puis balayage dans `_un_tour`) : la page SUIVANTE a
    # besoin de voir l'item pour en verser la queue (cf. plus haut). Le retirer tout de suite
    # rendait la queue introuvable — donc perdue, en silence.
    for e in entrees:
        # ⚠️ Exactement le périmètre de `_morceaux` : de l'hôte, ses items DIRECTS seuls. Ses
        # sous-entrées n'ont pas été versées (elles portent déjà ce que les pages précédentes y
        # ont mis) — les vider ferait disparaître `Saint-Girons` d'ARIÈGE, sans un mot.
        for n in [e] + _fils(e):
            for it in (n.get("items") or []):
                if _consomme(it):
                    it["_verse"] = True
        for se in _fils(e):
            d0 = se.get("debut_page")
            if (se.get("folio") == folio and d0 is not None
                    and (depuis is None or d0 >= depuis)
                    and (jusqu_a is None or d0 < jusqu_a)):
                se["_consommee"] = True    # son libellé est parti dans un item : cf. _un_tour

    hote.setdefault("items", []).extend(hors)
    # ⚠️ Une division TRAVERSE la coupure de page : f0170 s'ouvre sur la fin de la GIRONDE,
    # dont le titre est resté sur f0169. Repartir de `None` à chaque page renvoyait ces têtes
    # de page en items de l'entrée hôte — 41 circonscriptions détachées de leur département.
    courante = (hote["sous_entrees"][-1]
                if hote.get("sous_entrees") and hote["sous_entrees"][-1].get("retrogradee")
                else None)

    # ⚠️ Le groupe est (DIVISION active, paragraphe), pas le paragraphe seul : une division peut
    # tomber au MILIEU d'un paragraphe (`Interpellations. — No 1. — …` : le gras de l'OCR couvre
    # toute l'entrée, les 27 interpellations sont un paragraphe chacune, titre inclus). Grouper
    # par paragraphe seul recollait le titre à son propre contenu ; ne pas grouper du tout
    # fragmentait en miettes. Les deux critères ensemble donnent un item par (division, §).
    ordre = sorted(set(list(groupes) + [d["debut_page"] for d in divisions]))
    sortie_items: list = []
    for o in ordre:
        if o in div:
            courante = {"label": div[o]["label"], "rendu": "capitales", "assemblee": False,
                        "retrogradee": True, "origine": hote["id"], "folio": folio,
                        "debut_page": o, "fin_page": div[o].get("fin_page"),
                        "items": [], "paragraphes": []}
            hote.setdefault("sous_entrees", []).append(courante)
        bouts = sorted(groupes.pop(o, []), key=lambda x: x[0])
        if not bouts:
            continue
        pg = next((x for x in bornes_p if x["debut_page"] <= bouts[0][0] < x["fin_page"]), None)
        tete = dict(bouts[0][1])
        tete["texte"] = " ".join((b["texte"] or "").strip() for _, b in bouts).strip()
        tete["debut_page"] = bouts[0][0]
        tete["fin_page"] = max(b.get("fin_page") or 0 for _, b in bouts) or (
            pg["fin_page"] if pg else bouts[0][0])
        tete["refs"] = [r for _, b in bouts for r in (b.get("refs") or [])]
        # ⚠️ **Les segments d'un item groupé doivent couvrir TOUT son texte.** Le viewer montre
        # la hiérarchie : dès qu'un item a des segments, il affiche CEUX-LÀ et plus son texte
        # (§6.4). Un morceau sans segment — une vedette, une queue de page — disparaissait donc
        # de l'écran alors qu'il était bien dans la donnée : `Dinan (1ʳᵉ circ.).` recollé en tête
        # de son acte ne s'affichait pas. On lui fabrique son propre segment, et seulement quand
        # l'item en a déjà (sinon on créerait un étage là où il n'y en avait pas).
        # ⚠️ Exclu : les VEDETTES (`tete_entree`), qui afficheraient le texte décalé que produit
        # déjà le découpage quand `debut_page` d'une entrée pointe le `**` et non la lettre —
        # défaut PRÉEXISTANT, mesuré à 543 items, et qu'on ne rend pas visible sans l'avoir
        # corrigé. Tout le reste (queue de page, item du builder sans segment recollé à un
        # voisin qui en a) doit au contraire s'en voir donner un, sans quoi il DISPARAÎT de
        # l'écran : 1916 f0125, les 4/5 du texte de la 63ᵉ interpellation.
        avec_seg = any(b.get("segments") for _, b in bouts)
        segs: list = []
        for _, b in bouts:
            if b.get("segments"):
                segs += b["segments"]
            elif avec_seg and not b.get("tete_entree") and (b.get("texte") or "").strip():
                segs.append({"texte": b["texte"], "folio": b.get("folio"),
                             "debut_page": b.get("debut_page"), "fin_page": b.get("fin_page"),
                             "ellipse": False, "tete_heritee": None,
                             "refs": list(b.get("refs") or []), "unites": []})
        tete["segments"] = segs
        (courante if courante is not None else hote).setdefault("items", []).append(tete)
        sortie_items.append(tete)

    # ⚠️ **Un titre de division COLLÉ à la fin d'un item qui reste en place.** Une rubrique
    # peut n'avoir rien à verser — les sous-entrées `Chambre.`/`Sénat.` sont déjà bonnes, seul
    # le titre de section manque (1916, `Armée.`, f0100-f0102 : 57 titres en capitales nues
    # avalés par l'item précédent, faute du voisinage en GRAS que la règle §5.7 exige). On
    # déclare alors les divisions sans rien verser ; reste à retirer le titre de l'item qui le
    # porte, sinon il s'affiche DEUX fois — comme libellé, et comme queue de son voisin.
    # ⚠️ La coupe se fait sur le TEXTE (« l'item se termine par ce libellé »), pas sur l'offset :
    # `debut_page` d'un item englobe parfois le `\n\n` du paragraphe alors que `texte` est
    # rogné, et couper à l'offset laissait deux caractères de rab (`… p. 1775. CA`).
    # Sans effet là où la page a été versée : ces items-là sont marqués `_verse`.
    for e in entrees:
        for n in [e] + list(e.get("sous_entrees") or []):
            for i, it in enumerate(n.get("items") or []):
                if it.get("_verse") or it.get("debut_page") is None:
                    continue
                brut = (it.get("texte") or "").rstrip()
                for d in divisions:
                    lab = (d.get("label") or "").strip()
                    if not lab:
                        continue
                    x = d["debut_page"]
                    # ⚠️ Le titre n'est pas toujours à la FIN de l'item : quand la coupure au
                    # cadratin tombe DEDANS, il en occupe le milieu (1916 f0106 : `… p. 8634.LOIS
                    # DE FINANCES (\*)Art. 1er.` — la queue est le titre SUIVANT, versé, lui, par
                    # la zone). On coupe donc à la position du titre, cherchée d'abord à l'OFFSET
                    # de la division (l'égalité `texte[k] == md[debut_page + k]` la donne
                    # exactement) et, à défaut, en fin de texte comme avant. L'offset n'est
                    # retenu que si le libellé y est VRAIMENT : sur un item désaligné par le
                    # `\n\n` du paragraphe, le test échoue et le repli s'applique.
                    # ⚠️ Ce qui reste de l'item peut n'être que le DÉBUT du titre : la coupure
                    # au cadratin isole souvent le seul numéro (1916 f0125 : l'item de la 62ᵉ
                    # interpellation finit par `p. 3556.\n\n63.`, où `63.` est typé PAG — c'est
                    # le même faux renvoi que les 1 021 des questions écrites de 1912). On coupe
                    # donc dès que le reste est un PRÉFIXE du libellé, l'offset garantissant
                    # qu'il s'agit bien de lui.
                    k = None if it.get("folio") != folio else x - it["debut_page"]
                    bout_lab = brut[k:k + len(lab)] if k is not None else ""
                    if k is not None and 0 < k < len(brut) and lab.startswith(bout_lab):
                        coupe_txt = k
                    elif brut.endswith(lab):
                        coupe_txt = len(brut) - len(lab)
                    else:
                        continue
                    if it.get("folio") == folio and it["debut_page"] < x < (it.get("fin_page") or 0):
                        bout = _tronquer(it, it["debut_page"], x)
                    else:
                        emp = it.get("empans") or []
                        if not (len(emp) > 1 and emp[-1].get("folio") == folio
                                and emp[-1]["debut_page"] <= x < emp[-1]["fin_page"]):
                            continue
                        bout = json.loads(json.dumps(it))
                        if x > emp[-1]["debut_page"]:
                            bout["empans"][-1]["fin_page"] = x
                        else:
                            bout["empans"] = bout["empans"][:-1]
                            bout["refs"] = [r for r in bout.get("refs") or []
                                            if r.get("folio") != folio]
                    bout["texte"] = brut[:coupe_txt].rstrip()
                    n["items"][i] = bout
                    break

    # ⚠️ Renvois DÉCLARÉS : quand le gras déborde, le builder n'a créé aucun item, donc aucune
    # ref n'a été rattachée — 75 renvois muets sur la seule page f0087. Le patch les apporte
    # (repris de l'inférence `norm5`, la même que partout) et ils se distribuent PAR OFFSET,
    # jamais par ordre d'apparition. Un renvoi déjà porté par un item n'est pas redoublé.
    for r in (refs_sup or []):
        d0 = r.get("debut_page")
        for it in sortie_items:
            if it["debut_page"] <= d0 < (it.get("fin_page") or 0):
                if not any(x.get("debut_page") == d0 for x in it["refs"]):
                    it["refs"].append(dict(r))
                break


def _tronquer(it: dict, a: int, b: int) -> dict:
    """Le morceau de `it` couvrant [a, b[ — texte, refs et segments répartis par OFFSET.

    ⚠️ `texte[k]` correspond à `md[debut_page + k]` (vérifié : identique au `rstrip()` près),
    c'est ce qui rend la coupe exacte plutôt qu'approchée. Une ref ou un segment appartient au
    morceau qui contient son début : aucun n'est dupliqué, aucun n'est perdu.
    """
    d0 = it["debut_page"]
    bout = {**ITEM_VIDE, **{k: v for k, v in it.items()
                            if k not in ("segments", "refs", "unites")}}
    bout["texte"] = (it.get("texte") or "")[max(0, a - d0):max(0, b - d0)].strip()
    bout["debut_page"], bout["fin_page"] = a, b
    # ⚠️ Les CIBLES de renvoi se recoupent elles aussi sur le texte gardé : sinon le morceau
    # `— V. Caisses de crédit agricole.` gardait la cible du builder, `…agricole.EMPRUNTS
    # COLONIAUX`, qui avalait la rubrique soudée par l'OCR (1929 f0233, 2026-10-06). Une cible
    # absente du texte est ramenée à son plus long début présent, ou retirée.
    cibles = []
    # Ne touche qu'une cible lue TELLE QUELLE dans le texte d'origine (une cible recollée à la
    # césure ou dé-balisée ne s'y lit pas : elle reste comme avant) ; elle reste si le morceau la
    # contient, est recoupée si elle CHEVAUCHE la fin du morceau, sinon elle est à l'autre morceau.
    tout = it.get("texte") or ""
    for c in it.get("cibles_renvoi") or []:
        if c in bout["texte"] or c not in tout:
            cibles.append(c)
            continue
        fin = bout["texte"].rstrip()
        k = next((k for k in range(len(c), 2, -1) if fin.endswith(c[:k])), 0)
        p = c[:k].rstrip(" .,;:*_")
        if len(p) >= 3:
            cibles.append(p)
    bout["cibles_renvoi"] = cibles
    # ⚠️ Les `empans` d'un morceau tronqué ne peuvent pas déborder la coupe : les garder tels
    # quels faisait croire à l'item qu'il touche encore la page suivante (`folios_couverts`),
    # donc au viewer qu'il faut l'y afficher.
    bout["empans"] = []
    for x in (it.get("empans") or []):
        if x.get("folio") != it.get("folio"):
            continue
        d, f = max(x.get("debut_page", 0), a), min(x.get("fin_page", 0), b)
        if d < f:
            bout["empans"].append({**x, "debut_page": d, "fin_page": f})
    if not bout["empans"]:
        bout.pop("empans", None)
    # ⚠️ **Filtrer par OFFSET seul est faux : les offsets sont PAGE-LOCAUX.** Un item à cheval
    # porte les refs des DEUX pages ; sans le folio, celles de la page suivante tombent dans le
    # morceau de la page courante « par coïncidence numérique » — puis la queue les reverse sur
    # leur vraie page, et elles comptent DEUX fois (mesuré : 75 renvois de f0098 également
    # rattachés à une division de f0097). Même garde que sur `empans`, juste au-dessus.
    bout["refs"] = [r for r in (it.get("refs") or [])
                    if r.get("folio") in (None, it.get("folio"))
                    and a <= r.get("debut_page", -1) < b]
    # ⚠️ **Un item tronqué doit avoir des DESCENDANTS tronqués.** Garder le segment tel quel
    # laissait le ROLL-UP (§4) faux — le texte de l'item ne valait plus celui de ses segments —
    # et le viewer, qui montre la hiérarchie, affichait la queue de page DEUX fois : une fois
    # dans le segment resté entier, une fois dans l'item de la page suivante qui la reçoit
    # désormais. Défaut préexistant, devenu visible avec le versement des queues.
    bout["segments"] = [g for g in (_rogner(g, a, b, tout if _RECOUPE_ITEM[0] else None, d0)
                                    for g in (it.get("segments") or [])
                                    if g.get("folio") in (None, it.get("folio")))
                        if g is not None]
    return bout


def _rogner(n: dict, a: int, b: int, src: str | None = None, d0: int = 0) -> dict | None:
    """Le nœud `n` (segment ou unité) réduit à `[a, b[` — `None` s'il n'en reste rien.

    ⚠️ Le texte d'une unité du builder est `lstrip`-é SANS que `debut_page` suive (46 442 unités
    matières sur 83 090) : le recouper par offset sur son propre texte gardait 1-2 caractères de
    l'autre morceau (`…p. 1110.\n\n2`, 1929 f0263). Un nœud effectivement COUPÉ se recoupe donc
    sur `src`, le texte de l'ITEM, aligné sur le `.md` depuis `d0` (cf. `_tronquer`) ; un nœud
    non coupé garde son texte tel quel.
    """
    d = n.get("debut_page")
    if d is None:
        return None
    f = n.get("fin_page")
    f = b if f is None else min(f, b)
    d2 = max(d, a)
    if f <= d2:
        return None
    m = {**n}
    m["texte"] = (n.get("texte") or "")[d2 - d:f - d]
    f0 = n.get("fin_page")
    # Garde : seulement si le nœud est VÉRIFIÉ aligné sur `src` (aux blancs de tête près) et si
    # l'ancienne coupe débordait de caractères non blancs — sinon (tables noms, où l'item n'est
    # pas aligné ainsi : `CA` → `` mesuré), rien ne change.
    if src is not None and f0 is not None and d >= d0 and f - d0 <= len(src) \
            and src[d - d0:f0 - d0].strip() == (n.get("texte") or "").strip():
        neuf = src[max(0, d2 - d0):max(0, f - d0)].lstrip()
        if neuf.strip() != m["texte"].strip():
            m["texte"] = neuf
    m["debut_page"], m["fin_page"] = d2, f
    emp = []
    for x in (n.get("empans") or []):
        if x.get("folio") != n.get("folio"):
            continue
        xd, xf = max(x.get("debut_page", 0), a), min(x.get("fin_page", 0), b)
        if xd < xf:
            emp.append({**x, "debut_page": xd, "fin_page": xf})
    if emp:
        m["empans"] = emp
    else:
        m.pop("empans", None)
    m["refs"] = [r for r in (n.get("refs") or [])
                 if r.get("folio") in (None, n.get("folio"))
                 and d2 <= r.get("debut_page", -1) < f]
    if n.get("unites"):
        m["unites"] = [u for u in (_rogner(u, a, b, src, d0) for u in n["unites"]) if u is not None]
    return m


def _prefixer_tete(n: dict, tete: str, debut) -> None:
    """Recolle `tete` devant `n`, et **descend au 1ᵉʳ segment puis à la 1ʳᵉ unité**.

    ⚠️ Sans la descente, le ROLL-UP (§4) devient faux : le texte de l'item ne serait plus
    celui de ses descendants. L'empan part de `debut`, qui est un offset du `.md` — rien
    n'est inventé.
    """
    n["texte"] = f"{tete} {n.get('texte') or ''}".strip()
    if debut is not None:
        n["debut_page"] = debut
    for enfant in ("segments", "unites"):
        if n.get(enfant):
            _prefixer_tete(n[enfant][0], tete, debut)
            return


def _items_depuis_entree(e: dict) -> list:
    """Les items d'une entrée versée dans une sous-entrée, **vedette comprise**.

    ⚠️ La vedette est recollée en tête du premier item, et l'empan du nouvel item part de
    la vedette : les offsets restent ceux du `.md`, rien n'est inventé. Le même recollage
    descend au 1ᵉʳ segment puis à la 1ʳᵉ unité, sinon le ROLL-UP (§4) devient faux — le
    texte de l'item ne serait plus celui de ses descendants.

    ⚠️ Les sous-entrées de l'entrée versée descendent en items elles aussi : sur une page
    sans gras, la circonscription suivante s'y était accrochée (`Pamiers.` ⊃ `Saint-Girons`).
    Les laisser tomber les ferait disparaître **en silence**, ce que rien ne rattraperait.
    """
    sortie = []
    for src in [e] + list(e.get("sous_entrees") or []):
        tete = (src.get("vedette_corrigee") or src.get("vedette")
                or src.get("label") or "").strip()
        items = [json.loads(json.dumps(x)) for x in (src.get("items") or [])]
        if items:
            _prefixer_tete(items[0], tete, src.get("debut_page"))
        elif tete:
            items = [{**ITEM_VIDE, "texte": tete, "folio": src.get("folio"),
                      "debut_page": src.get("debut_page"), "fin_page": src.get("fin_page")}]
        for it in items:
            it["origine"] = src.get("id") or e["id"]
            it["tete_entree"] = tete
        sortie += items
    return sortie


def _resoudre_promotions(e: dict, lot: list) -> tuple[list[int], list[dict]]:
    """→ (indices à promouvoir, patches non résolus) sur `e["sous_entrees"]` dans son état actuel.

    ⚠️ **L'identité d'une sous-entrée est son LIBELLÉ, pas son index** — l'index n'est qu'un
    indice de départ. `promouvoir` est **cumulative** (une rubrique en a souvent plusieurs à
    remonter), or chaque promotion **retire** une sous-entrée : la liste affichée se renumérote
    entre deux clics. Le relecteur clique donc légitimement « index 0 » trois fois de suite, sur
    trois libellés différents, et le lot rejoué contre la liste d'origine devenait incohérent.
    Vécu le 2026-08-14 sur `Hygiène publique.` (1890) : 3 clics → 3 quarantaines, 0 effet.
    C'est le même piège que `sous_entree_item` (§9.18), qui collecte puis partitionne en une
    fois — sauf qu'ici la collecte doit RÉSOUDRE, l'index brut ne voulant plus rien dire.

    ⚠️ Un clic répété sur le même libellé est un **doublon idempotent**, pas une erreur : c'est
    ce que fait quelqu'un devant un bouton qui semble sans effet. Il est absorbé en silence.
    """
    pris: dict = {}
    ko: list = []
    for x in lot:
        att, i = x.get("label_attendu"), int(x["index"])
        j = None
        if 0 <= i < len(e["sous_entrees"]) and i not in pris and (
                att is None or e["sous_entrees"][i]["label"] == att):
            j = i
        elif att is not None:
            j = next((k for k, s in enumerate(e["sous_entrees"])
                      if s["label"] == att and k not in pris), None)
        if j is None:
            if att is not None and any(e["sous_entrees"][k]["label"] == att for k in pris):
                continue                     # doublon de clic : déjà promue
            ko.append(x)
        else:
            pris[j] = x
    # ⚠️ `emporte` se PROPAGE sur le doublon de clic, sinon le second clic est absorbé en
    # silence et le bouton « ↑ entrée + N » n'a aucun effet après un « ↑ entrée » simple sur le
    # même libellé — exactement l'échec muet que ce projet ne cesse de rencontrer. Le drapeau
    # est une propriété du LIBELLÉ promu, pas du clic : on l'accumule par OU logique.
    for x in lot:
        if not x.get("emporte"):
            continue
        att = x.get("label_attendu")
        for j, y in pris.items():
            if att is None or e["sous_entrees"][j]["label"] == att:
                # ⚠️ On propage la VALEUR, pas `True` : un `emporte` numérique (un compte
                # explicite) était écrasé en booléen ici, et la promotion reprenait « tout
                # jusqu'à la suivante » sans que rien ne le dise.
                pris[j] = {**y, "emporte": x["emporte"]}
                break
    return pris, ko


def _promues(e: dict, pris: dict) -> list[dict]:
    """Retire de `e` les sous-entrées d'indices `pris` et les rend en entrées.

    ⚠️ On retire par index DÉCROISSANT (chaque `pop` laisse les autres en place) et on ré-émet
    par index CROISSANT — l'ordre d'une rubrique est celui de l'index imprimé.

    ⚠️ **Une promotion peut EMPORTER les sous-entrées qui la suivent** (`emporte`), exactement
    comme `_promouvoir_items` fait emporter à un libellé les items suivants jusqu'au libellé
    d'après. Motif mesuré le 2026-08-15 sur `Hurard** (Martinique)` (1889 chambre, f0149) : le
    builder y avait rangé `Impositions extraordinaires.` **et ses 27 communes** sous une vedette
    de personne ; promouvoir la rubrique seule laissait les 27 chez `Hurard`, c'est-à-dire
    séparait un libellé de tout son contenu. Le lot s'arrête à la promotion suivante — une
    rubrique promue n'avale jamais la rubrique d'après.
    ⚠️ Sans `emporte`, le comportement est INCHANGÉ (la promue sort seule) : c'est le bon cas
    quand on remonte une division parmi ses sœurs (`Intérieur et cultes.` sous `Crédits.`).
    """
    ses = e["sous_entrees"]
    ordre = sorted(pris)
    bornes = ordre + [len(ses)]
    # ⚠️ `emporte` accepte un COMPTE : « exactement les N suivantes », au lieu de « jusqu'à la
    # promotion suivante ». Sans lui, une promotion isolée en fin de rubrique emporte tout ce qui
    # traîne derrière — y compris des sous-entrées parasites d'une page bien plus loin, que le
    # tri par page a rangées après elle (vécu : `1912` avalait `militaires.` et `avec lui en
    # Algérie.`, dont le contenu devenait alors invisible au versement des pages suivantes).
    def _lot(i, fin):
        n = pris[i].get("emporte")
        if not n:
            return []
        if n is not True:
            fin = min(fin, i + 1 + int(n))
        return list(range(i + 1, fin))

    lots = {i: _lot(i, fin) for i, fin in zip(ordre, bornes[1:])}
    objets = {}
    for i in sorted(set(ordre) | {j for v in lots.values() for j in v}, reverse=True):
        objets[i] = ses.pop(i)
    # ⚠️ Le type ne s'hérite que d'un hôte **MAT**. Une sous-entrée promue depuis une vedette de
    # PERSONNE n'appartient par construction pas à cette personne — c'est une rubrique que le
    # builder a mal rattachée (`Honneurs publics.` sous `Hervieu`, `Questions.` sous
    # `Quesnay de Beaurepaire`) : hériter `PER` produit un type FAUX, et c'est le cas mesuré 5
    # fois sur 6. C'est le même argument qu'au §9.28 — une personne a des actes, pas des
    # rubriques. Type inconnu ⇒ I9 le fait remonter et le viewer propose `→ PER` / `→ MAT`
    # **sans valeur par défaut**, ce qui coûte un clic là où l'héritage se trompait.
    return [{
        "id": f"{e['id']}~p{i}", "vedette": objets[i]["label"],
        "type": None if e["type"] == "PER" else e["type"],
        "source_type": "manuel", "promue_de": e["id"],
        "lettre": e.get("lettre"), "rendu": objets[i].get("rendu", e["rendu"]),
        "folio": objets[i]["folio"], "debut_page": objets[i]["debut_page"],
        "fin_page": objets[i]["fin_page"],
        "qualites": [], "sous_entrees": [objets[j] for j in lots[i]],
        "items": objets[i]["items"], "paragraphes": objets[i].get("paragraphes", [])}
        for i in ordre]


def _decouper_items(hote: dict, lot: list, quarantaine: list) -> list:
    """Découpe `hote["items"]` aux index du `lot` et rend les sous-entrées correspondantes.

    ⚠️ **Un item PORTEUR DE RENVOIS ne devient pas un libellé tel quel** : le libellé ne garde
    que le `texte`, donc ses `refs` disparaîtraient EN SILENCE — le mode d'échec du projet. Or
    la moitié des sous-entrées manquées sont d'un seul tenant dans l'imprimé. Deux drapeaux, un
    par bord, tous deux à offset page-local **DÉCLARÉ** (même convention que `retrograder`) :
      · **`coupe`** — le libellé s'arrête là, la suite est le contenu de la division
        (`— Sur l'échouement … : | adressée …, 19 ; réponse, 21.`) ;
      · **`depuis`** — le libellé COMMENCE là, la tête revient à ce qui précède
        (`… ordre du jour voté, 43. | Trafic des acquits-à-caution.`), motif déjà connu de
        `rubrique_page` : « le titre est collé à la fin de l'item précédent ».
    `_tronquer` répartit refs, segments et unités par offset — rien ne se perd.

    ⚠️ **PLUSIEURS coupes sur le MÊME item** sont permises : autant de patches que de divisions,
    tous au même `index`, chacun avec son `depuis`. Sans ça, une rubrique dont le builder n'a
    fait qu'UN item — six réponses `N° 69 … N° 121` en six paragraphes, sans un seul cadratin
    pour les séparer (1910, `Questions écrites` f0149) — était hors de portée du geste. L'item
    est alors débité en `tête | libellé₁ contenu₁ | libellé₂ contenu₂ | …`.

    ⚠️ `valeur` impose le libellé VERBATIM quand le rognage automatique ne rendrait pas la forme
    des sœurs (`1.` à côté de `2.`, `3.` … — le rognage mange le point final), ou quand le
    libellé n'est pas dans le texte de l'item.

    ⚠️ `refs: "retirer"` lève la garde ci-dessus pour le SEUL cas où le renvoi porté par le
    morceau-libellé est **faux par construction** : le numéro de division lui-même
    (`… Adoption, 1169.` puis `2` en tête du paragraphe suivant), que le NER a typé `PAG` faute
    de savoir qu'il ouvrait une rubrique. C'est le motif des rubriques numérotées dont la suite
    ne démarre pas à 1 (§5.6) — 1 021 faux renvois retirés en 1912, 243 en 1891. Le drapeau est
    **déclaré** : on ne devine jamais qu'un renvoi est faux, on le dit.
    """
    items = hote.get("items") or []
    par_index: dict = {}
    for x in lot:
        if not str(x.get("index", "")).lstrip("-").isdigit():
            continue
        k = int(x["index"])
        if 0 <= k < len(items):
            par_index.setdefault(k, []).append(x)
        else:
            quarantaine.append({**x, "rejet": "index d'item hors de portée"})
    if not par_index:
        return []

    def _plan(k):
        """(tête à rendre | None, [(patch, libellé, contenu | None)]) pour l'item `k`."""
        it = items[k]
        d0, f0 = it.get("debut_page"), it.get("fin_page")
        cuts = sorted(par_index[k], key=lambda x: (x.get("depuis") is None,
                                                   int(x.get("depuis") or 0)))
        # ⚠️ UNE coupe `coupe == debut_page` sans `depuis` (libellé tiré de `valeur` seul) : l'item
        # reste ENTIER, non tronqué, en contenu de la division. `_tronquer` ne connaît que la page
        # de tête : un item À CHEVAL sur deux pages y perdait ses renvois de la page suivante
        # (1924 `Pensions.`, `*Art. 5*` f0225-f0226 : 6 renvois).
        if (len(cuts) == 1 and cuts[0].get("depuis") is None and d0 is not None
                and cuts[0].get("coupe") is not None and int(cuts[0]["coupe"]) == d0):
            return None, [(cuts[0], _tronquer(it, d0, d0), it)]
        bornes = [int(x["depuis"]) if x.get("depuis") is not None else d0 for x in cuts]
        sain = (d0 is not None and f0 is not None
                and all(v is not None and d0 <= v < f0 for v in bornes)
                and bornes == sorted(bornes))
        if not sain:
            # bornes inutilisables : on retombe sur le comportement d'origine (1 seule coupe)
            x = cuts[0]
            c = x.get("coupe")
            if c is not None and d0 is not None and d0 < int(c) < (f0 or 0):
                return None, [(x, _tronquer(it, d0, int(c)), _tronquer(it, int(c), f0))]
            return None, [(x, it, None)]
        tete = _tronquer(it, d0, bornes[0]) if bornes[0] > d0 else None
        fins = bornes[1:] + [f0]
        out = []
        for x, a, fin in zip(cuts, bornes, fins):
            c = x.get("coupe")
            # ⚠️ `coupe == debut_page` est LICITE : le morceau-libellé est alors vide et le
            # libellé vient de `valeur` seul, l'item restant entier en contenu de la
            # division. C'est le cas d'une vedette qui a AVALÉ le libellé de sa 1ʳᵉ
            # sous-entrée (`Interpellations. 1.`) : le « 1. » n'est nulle part dans
            # l'item, on ne peut donc pas le lui prendre — on le déclare.
            b = int(c) if c is not None and a <= int(c) < fin else fin
            out.append((x, _tronquer(it, a, b),
                        _tronquer(it, b, fin) if b < fin else None))
        return tete, out

    # ⚠️ Le REFUS se décide AVANT de partitionner : un index écarté après coup laisse les items
    # qui le suivaient hors de toute sous-entrée, donc PERDUS.
    gardes, plans = [], {}
    for k in sorted(par_index):
        tete, blocs = _plan(k)
        muets = [x for x, lab, _ in blocs
                 if lab.get("refs") and x.get("refs") != "retirer"]
        if muets:
            quarantaine.extend({**x, "rejet": "l'item porte des renvois : déclarer "
                                              "`coupe`, `depuis` ou `refs`"} for x in muets)
            continue
        gardes.append(k)
        plans[k] = (tete, blocs)

    if not gardes:
        return []
    bornes_idx = gardes + [len(items)]
    nouvelles, prefixe = [], []
    for k, fin in zip(gardes, bornes_idx[1:]):
        tete, blocs = plans[k]
        if tete is not None:
            (prefixe if not nouvelles else nouvelles[-1]["items"]).append(tete)
        for n, (x, lab, contenu) in enumerate(blocs):
            suite = [contenu] if contenu is not None else []
            if n == len(blocs) - 1:
                suite += items[k + 1:fin]
            nouvelles.append({
                "label": x.get("valeur") or re.sub(r"^\s*[—\-]\s*|\s*\.\s*$", "",
                                                   lab.get("texte") or "").strip("* "),
                "rendu": "inline", "assemblee": False, "inline": True, "manuelle": True,
                "folio": lab.get("folio"), "debut_page": lab.get("debut_page"),
                "fin_page": lab.get("fin_page"), "items": suite, "paragraphes": []})
    hote["items"] = items[:gardes[0]] + prefixe
    return nouvelles


def _scinder_items(e: dict, lot: list, quarantaine: list) -> None:
    """Coupe un item en DEUX items à un offset page-local déclaré (`coupe`).

    ⚠️ Motif : le builder délimite un item au CADRATIN (§5.3), or l'imprimé enchaîne parfois
    deux actes sans en mettre — `… catastrophe de la Martinique, 353 ; adopt., 404.` collé à
    l'acte précédent. Aucune op ne savait le dire : `sous_entree_item` en ferait une division
    (un étage de trop), `item_sous_entree` fait l'inverse. Ici on reste au même étage.

    ⚠️ `_tronquer` répartit texte, refs, segments et unités **par offset** : le roll-up (§4)
    reste exact et aucun renvoi ne change de page. Une coupe hors des bornes de l'item part en
    quarantaine plutôt que de rogner au hasard.
    """
    for x in lot:
        dans = x.get("dans")
        if dans is None:
            hote = e
        else:
            cands = [s for s in (e.get("sous_entrees") or [])
                     if (s.get("label") or "").strip() == dans]
            if len(cands) != 1:
                quarantaine.append({**x, "rejet": "sous-entrée hôte "
                                    f"{'introuvable' if not cands else 'ambiguë'}"})
                continue
            hote = cands[0]
        items = hote.get("items") or []
        try:
            k, c = int(x["index"]), int(x["coupe"])
        except (KeyError, TypeError, ValueError):
            quarantaine.append({**x, "rejet": "`index` ou `coupe` absent"})
            continue
        if not 0 <= k < len(items):
            quarantaine.append({**x, "rejet": "index d'item hors de portée"})
            continue
        it = items[k]
        d0, f0 = it.get("debut_page"), it.get("fin_page")
        # ⚠️ Item À CHEVAL sur deux § d'une même page (`empans`) : son `fin_page` est celle du
        # 1ᵉʳ fragment, et son texte est RECOUSU (`\n\n` à la place de ce que le builder a ôté
        # entre les deux, ex. la tête `*Sénat*.`) — une coupe au début d'un fragment suivant ne
        # peut donc pas passer par `_tronquer`, qui suppose texte[k] == md[début + k]. Cas
        # (1913 f0145, `Octrois.`) : `— Adoption, p. 3510.` ⏎⏎ `Dépôt du projet de loi, p. 1455.`,
        # 1ᵉʳ acte du Sénat collé au dernier de la Chambre. On coupe alors ENTRE fragments.
        emp = it.get("empans") or []
        j = next((j for j, x in enumerate(emp) if j and x.get("folio") == it.get("folio")
                  and x.get("debut_page") == c), None)
        if j is not None:
            hote["items"] = items[:k] + list(_couper_entre_fragments(it, emp, j)) + items[k + 1:]
            continue
        if d0 is None or f0 is None or not d0 < c < f0:
            quarantaine.append({**x, "rejet": "coupe hors des bornes de l'item"})
            continue
        hote["items"] = items[:k] + [_tronquer(it, d0, c), _tronquer(it, c, f0)] + items[k + 1:]


def _couper_entre_fragments(it: dict, emp: list, j: int) -> tuple[dict, dict]:
    """Coupe un item multi-fragments ENTRE ses fragments j-1 et j (cf. `_scinder_items`).

    Le texte se partage au j-ième recollage `\n\n` (le Ruban joint ses fragments ainsi) ;
    renvois, segments et unités se partagent par position (folio, début) — aucun n'est
    dupliqué, aucun n'est perdu, et le roll-up (§4) reste exact.
    """
    t = it.get("texte") or ""
    pos = sum((x["fin_page"] - x["debut_page"]) + 2 for x in emp[:j])
    c = emp[j]["debut_page"]
    def cote(x, avant):
        cle = (x.get("folio") or it.get("folio"), x.get("debut_page", -1))
        return (cle < (emp[j]["folio"], c)) == avant
    parts = []
    for avant, txt, sub in ((True, t[:max(0, pos - 2)], emp[:j]), (False, t[pos:], emp[j:])):
        n = {**json.loads(json.dumps({k: v for k, v in it.items()
                                      if k not in ("refs", "segments", "unites")}))}
        n["texte"] = txt.strip()
        n["debut_page"], n["fin_page"] = sub[0]["debut_page"], sub[-1]["fin_page"]
        n["empans"] = [dict(x) for x in sub] if len(sub) > 1 else []
        if not n["empans"]:
            n.pop("empans")
        n["refs"] = [r for r in (it.get("refs") or []) if cote(r, avant)]
        for etage in ("segments", "unites"):
            if it.get(etage) is not None:
                n[etage] = [g for g in it[etage] if cote(g, avant)]
        parts.append(n)
    return parts[0], parts[1]


def _remonter_items(e: dict, lot: list, quarantaine: list) -> None:
    """Les items d'une sous-entrée, à partir de `index`, REMONTENT au niveau de l'entrée.

    ⚠️ Motif (Mathieu, 2026-10-01, `Budget de 1937`, 1936 f0240-f0241) : une rubrique de budget
    enchaîne le bloc général `Chambre.`, les ministères de la Chambre, le bloc général `Sénat.`,
    les ministères du Sénat, puis les navettes `Chambre.`/`Sénat.`. Rien ne ferme un ministère :
    le bloc général du Sénat tombait dans `Travaux publics.` (dernier ministère de la Chambre),
    les navettes dans `— *Travaux publics*.` (dernier du Sénat). L'imprimé ne leur donne AUCUN
    libellé — en inventer un pour une sous-entrée serait faux ; leur place est l'entrée.
    `dans` = le LIBELLÉ de la sous-entrée (ambigu ou absent ⇒ quarantaine) ; `debut_attendu`
    (offset page-local de l'item `index`, sur `folio_attendu`) est vérifié — un index seul se
    périme dès que la liste bouge. Les items remontés se rangent PAR POSITION parmi ceux de
    l'entrée (page, puis offset) : la partition entrée → sous-entrées → items reste exacte.
    """
    for x in lot:
        cands = [s for s in (e.get("sous_entrees") or [])
                 if (s.get("label") or "").strip() == (x.get("dans") or "").strip()]
        # ⚠️ Libellé RÉPÉTÉ (articles revus à chaque navette : `Art. 53 ter` ×3, 1926
        # `Assainissement financier.`, signalé par Mathieu le 2026-11-01) : la position déclarée
        # (`folio_attendu` + `debut_attendu` de l'item `index`) départage — un seul candidat la porte.
        if len(cands) > 1 and x.get("debut_attendu") is not None:
            try:
                k0 = int(x["index"])
                cands = [s for s in cands if 0 <= k0 < len(s.get("items") or [])
                         and (s["items"][k0].get("debut_page"), s["items"][k0].get("folio"))
                         == (int(x["debut_attendu"]), x.get("folio_attendu"))]
            except (KeyError, TypeError, ValueError):
                pass
        if len(cands) != 1:
            quarantaine.append({**x, "rejet": "sous-entrée hôte "
                                f"{'introuvable' if not cands else 'ambiguë'}"})
            continue
        s = cands[0]
        items = s.get("items") or []
        try:
            k = int(x["index"])
        except (KeyError, TypeError, ValueError):
            quarantaine.append({**x, "rejet": "`index` absent"})
            continue
        if not 0 <= k < len(items) or (
                x.get("debut_attendu") is not None
                and (items[k].get("debut_page"), items[k].get("folio"))
                != (int(x["debut_attendu"]), x.get("folio_attendu"))):
            quarantaine.append({**x, "rejet": "item introuvable à cet index"})
            continue
        s["items"], montes = items[:k], items[k:]
        e["items"] = (e.get("items") or []) + montes
        if all(i.get("folio") and i.get("debut_page") is not None for i in e["items"]):
            e["items"].sort(key=lambda i: (i["folio"], i["debut_page"]))


def _assemblee_zone(e: dict, lot: list, quarantaine: list) -> None:
    """Donne l'assemblée `valeur` aux items SANS assemblée de l'entrée situés dans une ZONE
    `[depuis, jusqu_a[` — chacune `{folio, offset}` page-locale, déclarée.

    ⚠️ Motif (même rubrique que `_remonter_items`) : les ministères d'un budget relèvent du bloc
    `Chambre.` ou `Sénat.` qui les précède, mais leurs items n'ont pas de tête — `— Dépôt du
    rapport par M. Archimbaud, p. 2982` sortait `assemblee: None`. Or c'est l'assemblée qui dit
    dans quelle série du JO chercher la page 2982 (Chambre et Sénat ont chacun leur pagination).
    Les libellés se répètent d'une série à l'autre (`Affaires étrangères.` ×2) : la zone se
    déclare donc par POSITION, pas par libellé. Un item qui a déjà une assemblée la garde —
    sauf drapeau **`remplace`** : la tête lue en tête d'une sous-rubrique (`— **BUDGET.** —
    **Senat.** Dépôt…`, 1913 f0150) n'est pas lue, et les items héritaient la `chambre` de
    l'acte d'avant.
    """
    for x in lot:
        v, a, b = x.get("valeur"), x.get("depuis") or {}, x.get("jusqu_a") or {}
        if v not in ("chambre", "sénat") or None in (a.get("folio"), a.get("offset"),
                                                     b.get("folio"), b.get("offset")):
            quarantaine.append({**x, "rejet": "`valeur`, `depuis` ou `jusqu_a` invalide"})
            continue
        lo, hi = (a["folio"], int(a["offset"])), (b["folio"], int(b["offset"]))
        n = 0
        for nd in [e] + list(e.get("sous_entrees") or []):
            for it in nd.get("items") or []:
                if (it.get("assemblee") is None or x.get("remplace")) and it.get("folio") \
                        and it.get("debut_page") is not None \
                        and lo <= (it["folio"], it["debut_page"]) < hi:
                    it["assemblee"] = v
                    n += 1
        if not n:
            quarantaine.append({**x, "rejet": "aucun item "
                                + ("" if x.get("remplace") else "sans assemblée ") + "dans la zone"})


def _promouvoir_items(e: dict, lot: list, quarantaine: list) -> None:
    """Transforme des items en libellés de SOUS-ENTRÉE : chacun emporte les items suivants
    jusqu'au libellé d'après. Les items situés avant le premier restent à leur hôte.

    ⚠️ **L'item à promouvoir ne vit pas toujours directement sous l'entrée.** Le motif le plus
    fréquent des sous-entrées manquées est un département, un ministère ou un numéro rangé
    parmi les items d'une sous-entrée VOISINE (`**Aube.**` au milieu des items d'`Ain et
    Savoie.`) : il faut le sortir de là et l'installer à côté d'elle, pas en tête de l'entrée.
    D'où le drapeau **`dans`** = le LIBELLÉ de la sous-entrée hôte (résolution par libellé,
    comme `item_sous_entree` ; ambiguë ou absente ⇒ quarantaine) ; `index` compte alors dans
    les items de CETTE sous-entrée, et les nouvelles s'insèrent **juste après** elle.
    Sans le drapeau, comportement inchangé : hôte = l'entrée, insertion en tête.
    """
    par_hote: dict = {}
    for x in lot:
        par_hote.setdefault(x.get("dans") or None, []).append(x)
    for dans, sous_lot in par_hote.items():
        if dans is None:
            hote, pos = e, 0
        else:
            ses = e.get("sous_entrees") or []
            cands = [k for k, s in enumerate(ses) if (s.get("label") or "").strip() == dans]
            if len(cands) != 1:
                quarantaine.extend(
                    {**x, "rejet": "sous-entrée hôte "
                     f"{'introuvable' if not cands else 'ambiguë'} : « {dans[:40]} »"}
                    for x in sous_lot)
                continue
            hote, pos = ses[cands[0]], cands[0] + 1
        nouvelles = _decouper_items(hote, sous_lot, quarantaine)
        if nouvelles:
            ses = e.get("sous_entrees") or []
            e["sous_entrees"] = ses[:pos] + nouvelles + ses[pos:]


def _demouvoir_sous_entrees(e: dict, lot: list, quarantaine: list) -> None:
    """`item_sous_entree`, avec ou sans drapeau **`vers`** (le LIBELLÉ d'une sous-entrée hôte).

    ⚠️ Sans `vers`, le libellé et ses items redescendent dans les items de l'ENTRÉE (comportement
    d'origine). Avec `vers`, ils vont dans les items de CETTE sous-entrée. Cas qui l'a imposé
    (Mathieu, 2026-10-01, `Budget de 1937`, 1936 f0241-f0245) : sous `LOI DE FINANCES (1)`,
    seule rubrique en capitales gardée, les 157 `Art. N` et articles étoilés ne sont pas des
    sous-entrées — ils deviennent des items de `LOI DE FINANCES (1)`, pas de l'entrée, où ils se
    seraient mêlés au bloc général `Chambre.`/`Sénat.`. Hôte ambigu ou absent ⇒ quarantaine.
    """
    # ⚠️ Drapeau **`vedette`** : le libellé n'est PAS une division mais la SUITE DE LA VEDETTE
    # (`**Mines.** — **Mineurs.** — V. …`, `**Déconfiture.** — (Débiteur non commerçant en état
    # de). — V. …` ; Mathieu, 2026-11-02, signalements 1915-1936). Il disparaît de la liste et ses
    # items vont à l'entrée (ou à `vers`) — son texte est porté par la `graphie` de l'entrée, qui
    # DOIT le contenir : sinon quarantaine (un geste qui retire du texte dit où ce texte est allé).
    # Sans le drapeau, comportement inchangé.
    def _norm(s):
        return re.sub(r"[\s*().,;:—-]+", " ", s or "").strip().casefold()
    ved = _norm(e.get("vedette_corrigee"))
    retenus = []
    for x in lot:
        if x.get("vedette") and (not e.get("vedette_corrigee") or _norm(x.get("valeur")) not in ved):
            quarantaine.append({**x, "rejet": "libellé absent de la vedette corrigée (graphie)"})
        else:
            retenus.append(x)
    lot = retenus
    groupes: dict = {}
    for x in lot:
        groupes.setdefault(x.get("vers"), []).append(x)
    for vers, sous_lot in groupes.items():
        if vers is None:
            _demouvoir_dans(e, sous_lot, quarantaine)
            continue
        ses = e.get("sous_entrees") or []
        hotes = [s for s in ses if (s.get("label") or "").strip() == vers]
        if len(hotes) > 1:
            # ⚠️ Hôte RÉPÉTÉ : on prend le plus proche AVANT la sous-entrée rendue, à condition
            # que celle-ci soit unique. Cas (Mathieu, 2026-11-02, 1933 f0291, Vérification des
            # pouvoirs) : `Seine.` et `Saône (Haute-).` existent sous les élections générales ET
            # sous les élections partielles ; la circonscription rendue va au département qui la
            # précède. Sinon (rendue répétée, aucun hôte avant) : quarantaine comme avant.
            par_hote: dict = {}
            for x in sous_lot:
                pos = [k for k, s in enumerate(ses) if (s.get("label") or "").strip() == x.get("valeur")]
                avant = [k for k, s in enumerate(ses[:pos[0]]) if (s.get("label") or "").strip() == vers] if len(pos) == 1 else []
                if not avant:
                    quarantaine.append({**x, "rejet": "sous-entrée hôte ambiguë"})
                    continue
                par_hote.setdefault(avant[-1], []).append(x)
            for k, lot_h in par_hote.items():
                h = ses[k]
                cadre = {"sous_entrees": e["sous_entrees"], "items": h.get("items") or []}
                _demouvoir_dans(cadre, lot_h, quarantaine)
                e["sous_entrees"], h["items"] = cadre["sous_entrees"], cadre["items"]
            continue
        if len(hotes) != 1:
            quarantaine.extend({**x, "rejet": "sous-entrée hôte "
                                f"{'introuvable' if not hotes else 'ambiguë'}"} for x in sous_lot)
            continue
        cadre = {"sous_entrees": e["sous_entrees"], "items": hotes[0].get("items") or []}
        _demouvoir_dans(cadre, sous_lot, quarantaine)
        e["sous_entrees"], hotes[0]["items"] = cadre["sous_entrees"], cadre["items"]


def _demouvoir_dans(e: dict, lot: list, quarantaine: list) -> None:
    """Redescend des SOUS-ENTRÉES en items de leur hôte — l'inverse de `_promouvoir_items`.

    Le libellé redevient un item à sa position, suivi des items qu'il gouvernait. Rien ne se
    perd : un libellé de sous-entrée ne porte **aucun renvoi** (c'est un critère de sa
    détection, §5.6), donc l'item créé n'en a pas, et les items descendants gardent les leurs
    avec leurs offsets. Le roll-up (§4) reste exact.

    ⚠️ **Le libellé est repris VERBATIM**, sans lui recoller le `— ` des items : il doit rester
    vérifiable au caractère contre le `.md` (§4). C'est l'affichage qui met en forme, jamais le
    stockage.

    ⚠️ **Résolution par LIBELLÉ, quarantaine PAR PATCH** (§6.2) : un patch dont le libellé n'est
    plus là part SEUL en quarantaine, les autres du lot s'appliquent. Un libellé répété n'est
    consommé qu'autant de fois qu'il est demandé.
    """
    voulus = Counter(x.get("valeur") for x in lot)
    restants, rendus = [], []
    for se in e.get("sous_entrees") or []:
        lab = (se.get("label") or "").strip()
        if voulus.get(lab):
            voulus[lab] -= 1
            rendus.append(se)
        else:
            restants.append(se)
    for x in lot:
        if voulus.get(x.get("valeur")):          # jamais trouvé, ou pas assez de fois
            voulus[x["valeur"]] -= 1
            quarantaine.append({**x, "rejet": "sous-entrée introuvable"})
    if not rendus:
        return
    # ⚠️ Drapeau **`fondre`** : le libellé est recollé en TÊTE du 1ᵉʳ item qu'il gouvernait
    # (`Orne.` + `— Rapport de M. X…` → `Orne. — Rapport de M. X…`), comme `retrograder_item`
    # le fait d'une vedette (`_prefixer_tete`, offsets du `.md`, roll-up gardé). Cas (Mathieu,
    # 2026-10-05, 1936 f0326) : sous `Renouvellement de la série sortante.`, chaque département
    # est un ITEM qui commence par son nom. Sans le drapeau, comportement inchangé.
    fondus = {x.get("valeur") for x in lot if x.get("fondre")}
    absorbes = {x.get("valeur") for x in lot if x.get("vedette")}
    bloc = []
    for se in rendus:
        lab = (se.get("label") or "").strip()
        items = se.get("items") or []
        if lab in absorbes:              # libellé porté par la vedette corrigée (cf. ci-dessus)
            bloc += items
            continue
        if lab in fondus and items:
            items = [json.loads(json.dumps(x)) for x in items]
            _prefixer_tete(items[0], lab, se.get("debut_page"))
            items[0]["issu_sous_entree"] = True
            bloc += items
            continue
        bloc.append({**ITEM_VIDE, "texte": se.get("label") or "",
                     "folio": se.get("folio"), "debut_page": se.get("debut_page"),
                     "fin_page": se.get("fin_page"), "issu_sous_entree": True})
        bloc += items
    e["sous_entrees"] = restants
    # ⚠️ Fusion ORDONNÉE, pas une concaténation : le builder range les items directs avant les
    # sous-entrées, or un libellé rendu à sa page peut précéder des items de l'hôte situés plus
    # loin. Tri sur `(folio, debut_page)`, ce qui n'a pas d'offset restant à son rang — inventer
    # une position serait pire que de n'en pas avoir.
    rang = {id(x): i for i, x in enumerate((e.get("items") or []) + bloc)}
    e["items"] = sorted((e.get("items") or []) + bloc,
                        key=lambda it: (it.get("folio") or "",
                                        it["debut_page"] if it.get("debut_page") is not None
                                        else 10 ** 9, rang[id(it)]))


def _refs(entree: dict) -> list[dict]:
    out = []
    for nd in [entree] + entree.get("sous_entrees", []):
        for it in nd.get("items", []):
            out += it.get("refs", [])
            for sg in it.get("segments", []):
                out += sg.get("refs", [])
                for u in sg.get("unites", []):
                    out += u.get("refs", [])
    return out

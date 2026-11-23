#!/usr/bin/env python3
"""
Nettoyage du texte OCR des tables nominatives — **une seule implémentation, deux appelants**.

Importé par `normaliser_annotations_tables.py` (qui décale les offsets des annotations) et par
`nettoyer_corpus_ocr.py` (qui produit le corpus d'inférence). ⚠️ Ne pas dupliquer ces fonctions :
si les deux chemins divergeaient d'un caractère, les offsets d'une annotation ne tomberaient plus
au même endroit que ceux d'une prédiction, et toute comparaison gold/règles deviendrait fausse.

Quatre motifs, tous **absents du document imprimé** — ce sont des artefacts d'OCR ou de la mise en
page du volume, jamais du contenu d'index :

  N1  `![…](…)`        description d'image émise par Chandra (tampon de bibliothèque, sceau,
                       planche) — 48 occurrences sur 47 pages, 8 208 caractères
  N2  entête courant   `TABLE. — DÉB. PARL. SÉNAT` réinséré en plein flux par l'OCR — 64 sur
                       56 pages ; il **coupe une entrée en deux**, d'où le retrait
  N3  paragraphe NOTA  note éditoriale de tête de volume (abréviations, avertissement) — 13
  N4  colonne parasite bande de la page voisine captée au scan, rendue en fragments de mots —
                       122 blocs sur 84 pages ; **deux rendus** : en lignes courtes
                       (`blocs_parasites`) ou en prose joint par des « … » (`blocs_fragments`,
                       30 paragraphes sur 16 pages)
  N5  boucle VLM       fin de page hallucinée : la même vedette recollée en tête de N paragraphes
                       jusqu'à épuisement du budget de tokens — **2 pages sur 3 079**, listées
                       une à une dans `troncatures_ocr.csv` après vérification sur le scan

⚠️ **Le retrait est autorisé par une mesure, pas par une intuition** : sur les 357 pages annotées,
**aucun empan** ne chevauche une zone N1-N4 (vérifié sur l'export V2). Les appelants doivent
re-vérifier et **refuser de couper** une page où ce ne serait plus vrai.

⚠️ **Une note NOTA a une valeur documentaire** avant d'être jetée : `bpt6k6438616d/f0152` signale
que « par suite d'une erreur typographique, les pages 3145 à 3144 ont été imprimées deux fois ».
C'est un avertissement sur la **pagination**, donc sur la résolution des `PAG` de ce volume. Il est
consigné dans `CORRECTIONS_ANNOTATION_ALL_tables4NER.md` §3.2.
"""
import csv
import os
import re

RE_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
RE_ENTETE = re.compile(r"TABLE[^\n]{0,45}?(?:DÉB|DEB)[^\n]{0,35}")
RE_NOTA = re.compile(r"\*{0,2}NOTA\*{0,2}\.")


def blocs_parasites(txt, seuil=15, mini=5):
    """N4. Runs de ≥`mini` lignes consécutives de moins de `seuil` caractères."""
    lignes = txt.split("\n")
    out, deb, pos, posdeb = [], None, 0, 0
    for i, l in enumerate(lignes):
        s = l.strip()
        if 0 < len(s) < seuil:
            if deb is None:
                deb, posdeb = i, pos
        elif s:
            if deb is not None and i - deb >= mini:
                out.append((posdeb, pos))
            deb = None
        pos += len(l) + 1
    if deb is not None and len(lignes) - deb >= mini:
        out.append((posdeb, len(txt)))
    return out


FICHIER_TRONCATURES = "troncatures_ocr.csv"


def charger_troncatures(chemin=FICHIER_TRONCATURES):
    """N5 — → `{(ark, folio): ancre}`, une ligne par boucle d'hallucination VÉRIFIÉE sur le scan.

    ⚠️ **Liste explicite, pas règle automatique — et c'est délibéré.** Le détecteur
    (`detect_ocr_loops.py::boucle_de_tete`) ne sort que **2 pages sur 3 079**, toutes deux
    ouvertes et confrontées au scan. À ce volume, coder la détection *dans* le nettoyage
    reviendrait à couper à l'aveugle des pages qu'on n'a jamais regardées, sur la foi d'une
    liste d'exclusions lexicale (`Chambre.`, `Nᵉ législature`…) qui est le point fragile du
    détecteur. Même méthode que `pages_hors_index.csv` : **le détecteur trie, l'humain tranche,
    le CSV rend la décision rejouable** — sans quoi elle serait perdue à la prochaine
    régénération depuis `ocr_chandra2_BRUT_ARCHIVE.tar.gz`.
    """
    out = {}
    if os.path.exists(chemin):
        for r in csv.DictReader(open(chemin, encoding="utf-8")):
            out[(r["ark"], r["folio"])] = r["ancre"]
    return out


def zone_troncature(txt, ancre):
    """→ (début, fin, 'boucle') de l'ancre à la fin du texte, ou `None` si l'ancre a disparu.

    ⚠️ L'ancre est un TEXTE, pas un index de paragraphe : elle survit au retrait des zones
    N1-N4, qui décalerait tout index. Ancre introuvable → `None`, et l'appelant le **dit** :
    une troncature qui ne s'applique plus est une ligne de CSV à réexaminer, pas à ignorer.
    """
    # ⚠️ Ancre `contexte‖début` : quand la boucle RECOPIE à l'identique un bloc déjà transcrit,
    # aucun texte ne la distingue de l'original (`find` tombe sur l'original). On coupe alors au
    # 1ᵉʳ `début` qui suit le 1ᵉʳ `contexte` (la fin de l'original). Cas : 1933 f0229 (matières),
    # Art. 29-36 recopiés en fin de page. Aucune ancre noms ne porte `‖` (inerte).
    if "‖" in ancre:
        contexte, debut = ancre.split("‖", 1)
        c = txt.find(contexte)
        i = txt.find(debut, c + len(contexte)) if c >= 0 else -1
    else:
        i = txt.find(ancre)
    return (i, len(txt), "boucle") if i >= 0 else None


def charger_fantomes(chemin):
    """N6 — → `{(ark, folio): [paragraphe, …]}` : paragraphes INVENTÉS par l'OCR, vérifiés sur le scan.

    Cas (Mathieu, 2026-11-02, matières 1937 `bpt6k65489856/f0288`) : Chandra a fait précéder
    trois vedettes d'un doublon en capitales (`POUVOIRS EXCEPTIONNELS` avant `**Pouvoirs
    exceptionnels.**`) que le scan n'imprime pas ; le builder en faisait des sous-rubriques.
    Seul cas mesuré sur les 1 716 pages. Même contrat que N5 : liste explicite, rejouable,
    paragraphe introuvable SIGNALÉ. Pas de CSV (noms) ⇒ inerte.
    """
    out = {}
    if chemin and os.path.exists(chemin):
        for r in csv.DictReader(open(chemin, encoding="utf-8")):
            out.setdefault((r["ark"], r["folio"]), []).append(r["paragraphe"])
    return out


def zones_fantomes(txt, paragraphes):
    """→ [(début, fin, 'fantome')] : chaque paragraphe EXACT (entre deux `\\n\\n`), avec son séparateur."""
    z = []
    for p in paragraphes:
        m = re.search(r"(?:^|(?<=\n\n))" + re.escape(p) + r"[ \t]*(?:\n\n|\n?$)", txt)
        if m:
            z.append((m.start(), m.end(), "fantome"))
    return z


RE_FRAG = re.compile(r"(?:\.\.\.|…)")


def blocs_fragments(txt, mini=3, moy_max=25):
    """N4b — le SECOND rendu de la colonne parasite : des fragments de mots joints par des « … ».

    `blocs_parasites` (N4) cherche un empilement de LIGNES courtes ; quand Chandra rend la même
    bande voisine en prose (`Marseil... adopt., 24... du rapp.,... dép. d'un... sur-Mer, 248.`),
    la ligne est longue et le détecteur passe à côté. Vécu sur `bpt6k20956029/f0164`, où la bande
    a même reçu des vedettes grasses (`**Octrois d'octroi**`) → deux entrées fantômes dans l'arbre.

    Discriminant mesuré sur les 32 paragraphes du corpus à ≥3 « … » : la **longueur moyenne des
    fragments**. Parasites 3,7 à 15,8 car. · texte légitime **83 et 475** — la séparation est
    franche, sans zone grise. → **30 paragraphes sur 16 pages**, 11 800 caractères.

    ⚠️ **Puis en RUN, sinon la bande n'est retirée qu'à moitié** : sur f0164 le seuil « ≥3 … »
    laissait passer `**Observa...**` et `**Octrois d'octroi** : Tant pro... troi :`, qui n'en
    portent qu'un — soit exactement les deux entrées fantômes signalées. Un paragraphe d'un seul
    fragment appartient au bloc s'il est **contigu** à d'autres : la bande voisine est découpée
    par la mise en page, ce ne sont pas des artefacts indépendants. Mesuré : **+10 paragraphes,
    tous sur f0164**, aucune autre page touchée.
    ⚠️ Non couvert et assumé : `bpt6k2095581k/f0188` est une bande parasite rendue **sans « … »**
    (fragments séparés par des espaces, `Fou... 9 juin. ayant p perçue troi de rapport`) ; sa
    moyenne monte à 83 et le critère la laisse passer. Un rendu de plus, à traiter le jour où il
    s'en présentera d'autres — un seul cas ne fonde pas une règle.
    """
    parts, pos = [], 0
    for i, part in enumerate(re.split(r"(\n{2,})", txt)):
        if i % 2 == 0:
            k = len(RE_FRAG.findall(part))
            fr = [x.strip() for x in RE_FRAG.split(part) if x.strip()]
            moy = sum(len(x) for x in fr) / len(fr) if fr else 0
            # ⚠️ Le seuil de `mini` ne s'applique qu'au paragraphe ISOLÉ. Dans un RUN, un
            # paragraphe d'un seul fragment en fait partie (`**Observa...**`, `Ferté-M...`) —
            # c'est la bande voisine, découpée par la mise en page, pas trois artefacts distincts.
            parts.append((pos, pos + len(part), k, bool(k and moy < moy_max)))
        pos += len(part)
    out, i = [], 0
    while i < len(parts):
        if parts[i][3]:
            j = i
            while j + 1 < len(parts) and parts[j + 1][3]:
                j += 1
            if (j - i + 1) >= 3 or sum(p[2] for p in parts[i:j + 1]) >= mini:
                out.append((parts[i][0], parts[j][1]))
            i = j + 1
        else:
            i += 1
    return out


def zones_a_retirer(txt, ancre_boucle=None, parasites=True, entetes=True, fantomes=()):
    """→ [(début, fin, motif)] fusionnées et triées. Motif ∈ {image, entete, nota, parasite,
    boucle}.

    `parasites=False` coupe N4 et N4b. Tables « matières/sujets » (2026-09-21) : sur leurs 2 026
    pages, 0 vrai positif et 2 faux (la vedette `Abatage.` de 1926 f0217, une question anonymisée
    `M. D..., domicilié à C...` de 1925 f0327) — les « … » d'anonymisation y sont du CONTENU.
    `entetes=False` coupe N2, pour la même raison : Chandra y jette déjà les entêtes courants, et
    le motif n'attrape que le TITRE `TABLE DES DÉBATS PARLEMENTAIRES` des 4 pages « Assemblée
    nationale » (il laisserait un `### ` vide).
    Les défauts restent `True` : le corpus des tables noms en dépend.
    """
    z = [(m.start(), m.end(), "image") for m in RE_IMAGE.finditer(txt)]
    if entetes:
        z += [(m.start(), m.end(), "entete") for m in RE_ENTETE.finditer(txt)]
    for m in RE_NOTA.finditer(txt):
        # le NOTA se retire par PARAGRAPHE entier : c'est une note complète, pas un mot-clé.
        fin = txt.find("\n\n", m.start())
        z.append((m.start(), len(txt) if fin < 0 else fin, "nota"))
    if parasites:
        z += [(d, f, "parasite") for d, f in blocs_parasites(txt)]
        z += [(d, f, "fragments") for d, f in blocs_fragments(txt)]
    if ancre_boucle:
        b = zone_troncature(txt, ancre_boucle)
        if b:
            z.append(b)
    if fantomes:
        z += zones_fantomes(txt, fantomes)
    z.sort()
    fusion = []
    for d, f, k in z:
        if fusion and d <= fusion[-1][1]:
            fusion[-1] = (fusion[-1][0], max(fusion[-1][1], f), fusion[-1][2] + "+" + k)
        else:
            fusion.append((d, f, k))
    return fusion


def appliquer(txt, zones, empans=None):
    """Retire les zones et décale les `empans` ({'start','end'}) situés après chacune.

    Travaille de la FIN vers le DÉBUT : sinon chaque coupe invalide les offsets des suivantes.
    """
    for d, f, _ in sorted(zones, reverse=True):
        txt = txt[:d] + txt[f:]
        for v in empans or []:
            if v["start"] >= f:
                v["start"] -= f - d
                v["end"] -= f - d
    return txt


def finaliser(txt, empans=None):
    """Mise en forme finale : `\\n{3,}` → `\\n\\n`, puis `strip()` + un `\\n` terminal.

    ⚠️ **DOIT être appelée par les deux chemins.** Elle a d'abord vécu en clair dans
    `nettoyer_corpus_ocr.py` et pas dans `normaliser_annotations_tables.py` : le corpus était
    donc recollé après une coupe, le gold non — **953 empans (5,8 %) sur 44 pages tombaient à
    côté** une fois confrontés au corpus propre (mesuré le 2026-08-13). C'est exactement le mode
    d'échec que l'en-tête de ce module annonce, et il est passé quand même parce que la règle
    vivait chez un seul appelant. Toute retouche du texte va ici, jamais chez un appelant.
    """
    zones = [(m.start() + 2, m.end(), "recollage") for m in re.finditer(r"\n{3,}", txt)]
    txt = appliquer(txt, zones, empans)
    tete = len(txt) - len(txt.lstrip())
    if tete:
        txt = appliquer(txt, [(0, tete, "bord")], empans)
    fin = len(txt.rstrip())
    if fin < len(txt):
        txt = appliquer(txt, [(fin, len(txt), "bord")], empans)
    return txt + "\n"


def empans_en_conflit(zones, empans):
    """Empans qui chevauchent une zone — leur présence interdit de couper la page."""
    return [v for v in empans if any(v["start"] < f and v["end"] > d for d, f, _ in zones)]

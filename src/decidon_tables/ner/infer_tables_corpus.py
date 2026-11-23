"""DÉPLOIEMENT — cascade déterministe sur l'INTÉGRALITÉ du corpus des tables nominatives.

Rôle (convention DECIDON §7 du collectif) : **inférence de production**, PAS un benchmark. Aucun
chiffre d'ici n'est une mesure : ces pages n'ont pas de gold. Le repère de qualité applicable est
le **LOVO 0.970** (PER/MAT/FCT) et **0.985** (PAG/DOC) (notes de travail du projet) — pas la resubstitution.

Entrée  : `ocr_tables_propre/<ark>/<folio>/<folio>.md` (corpus NETTOYÉ, unique repère d'offsets).
Sortie  : `entities.jsonl` — une ENTITÉ par ligne : `ark_id`, `folio_id`, `label`, `start`, `end`,
          `text`, `source_id` (UUIDv4), `subset`. Plus `pages.jsonl` (une ligne par page traitée,
          y compris à 0 empan) et les récapitulatifs.

TROIS SOUS-ENSEMBLES, pas deux (c'est le point à ne pas rater) :

    A  50 p.  ex-gold     → RIEN n'est inféré : l'annotation humaine y est complète sur 5 labels.
    B 307 p.  pages neuves → PAG + DOC SEULEMENT : l'humain y a annoté PER/MAT/FCT et fait foi,
                             mais aucun nombre n'y est annoté — sans cette passe, 307 pages du
                             corpus resteraient sans aucun renvoi de page ni référence.
    C  reste  jamais vues  → les 5 labels (`norm5`).

Le sous-ensemble est écrit dans CHAQUE entité (`subset`), donc filtrable sans ambiguïté.

QUATRE INVARIANTS, tenus par le code et non par la discipline :

1. **Offsets dans le repère du `.md` sur disque, sans réalignement ni normalisation.** Le texte
   est passé TEL QUEL à `extract_page`. Une passe de VÉRIFICATION FINALE indépendante relit chaque
   fichier depuis le disque et re-teste `texte[start:end] == text` pour 100 % des empans : au
   moindre écart, le lot est refusé (`SystemExit`) — rien n'est livré à moitié.
2. **Périmètre = `cfg.labels` ∩ le sous-ensemble.** Tout label hors périmètre fait échouer le lot.
3. **`table_type` résolu par (ark, PLAGE DE FOLIOS)**, jamais par ark seul : un volume annuel
   porte la section Chambre ET la section Sénat, parfois avec des `type` différents (bug vécu :
   183 pages sur 360 auraient hérité de la mauvaise assemblée). Lecture du CSV de sections copiée
   de `label-studio/scripts/build_ls_tasks.py` (COPIE, pas import — collectif §6.F).
4. **`source_id` UUIDv4 frappé À L'ÉMISSION**, une fois, jamais régénéré ni recalculé au
   benchmark (exigence de l'aval NERoutput2API, collectif §3.3).

⚠️ La variante `norm*` utilise le TÉMOIN MINUSCULE (N4, §9.2) : `--witness-corpus` est
OBLIGATOIRE, sinon l'étage de typage est silencieusement neutre et la sortie n'est pas celle qui
a été mesurée. Par défaut le témoin est dérivé du corpus lui-même.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import platform
import re
import sys
import time
import uuid
from pathlib import Path

from .rules import tables as R
from .rules.tables import (VARIANTS, _is_vedette_paragraph, _para_offset, _segment_vedette_zone,
                          _zone_is_closed, extract_page, iter_paragraphs)

ARK_RE = re.compile(r"/(bpt6k[0-9a-z]+)/f(\d+)")
RE_NUMBERED = re.compile(r"^\s*\d{1,4}\s*[.—-]", re.M)   # index d'un AUTRE type (« 158 — »)
REFS = ("PAG", "DOC")


# ══════════════════════════════════════════════════════════════════════════════════════════
# Métadonnées de section — COPIE de label-studio/scripts/build_ls_tasks.py (collectif §6.F)
# ══════════════════════════════════════════════════════════════════════════════════════════
def read_csv_selection(csv_path: Path) -> dict:
    """{ark: [sections triées]} — une section = une plage de folios avec SON `table_type`."""
    sel: dict[str, list] = {}
    with csv_path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if (row.get("to_scrap") or "").strip().lower() != "yes":
                continue
            m1 = ARK_RE.search(row.get("first_folio_url", "") or "")
            m2 = ARK_RE.search(row.get("last_folio_url", "") or "")
            if not m1 or not m2:
                print(f"  !! ligne ignorée (URL illisible) : {row.get('year')} {row.get('type')}",
                      file=sys.stderr)
                continue
            sel.setdefault(m1.group(1), []).append({
                "year": (row.get("year") or "").strip(),
                "assembly": (row.get("assembly") or "").strip(),
                "table_type": (row.get("type") or "").strip(),
                "f_first": int(m1.group(2)), "f_last": int(m2.group(2)),
            })
    for sections in sel.values():
        sections.sort(key=lambda s: s["f_first"])
    return sel


def section_for(sel: dict, ark: str, folio: int) -> dict:
    for s in sel.get(ark, []):
        if s["f_first"] <= folio <= s["f_last"]:
            return s
    return {}


# ══════════════════════════════════════════════════════════════════════════════════════════
# Découpage A / B / C et pages à sauter
# ══════════════════════════════════════════════════════════════════════════════════════════
def load_subsets(gold_path: Path):
    """(A, B, vides) — clés `(ark_id, folio_id)`. A = pages portant ≥1 gold PAG/DOC."""
    tasks = json.loads(gold_path.read_text(encoding="utf-8"))
    a, b, empty = set(), set(), set()
    for t in tasks:
        m = t["data"]["meta"]
        k = (m["ark_id"], m["folio_id"])
        labs = {r["value"]["labels"][0] for ann in t["annotations"] for r in ann["result"]
                if (r.get("value") or {}).get("labels")}
        if not labs:
            empty.add(k)
        (a if labs & set(REFS) else b).add(k)
    return a, b, empty


def load_skiplist(path: Path, verdicts=("ecarter", "a_part")):
    """Pages dont le `verdict_manuel` ordonne de sauter. ⚠️ Les verdicts VIDES sont des
    candidates NON TRANCHÉES : elles se traitent normalement (Mathieu arbitrera sur la sortie)."""
    out = set()
    with path.open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if (r.get("verdict_manuel") or "").strip() in verdicts:
                out.add((r["ark"].strip(), r["folio"].strip()))
    return out


# ══════════════════════════════════════════════════════════════════════════════════════════
def domain_signals(text: str, cfg, counter) -> None:
    """S1 gras perdu · S2 vedette rejetée par le garde-fou de zone · S3 index d'un autre type.
    Diagnostic de DOMAINE sans gold (cf. `scripts/preannot_domain_check.py`) — ni une mesure de
    qualité, ni quelque chose à « corriger » : `_zone_is_closed` est un garde-fou mesuré."""
    if "**" not in text:
        counter["pages_sans_gras"] += 1
    if len(RE_NUMBERED.findall(text)) >= 8:
        counter["pages_numerotees"] += 1
    for pi, (_ps, _pe, raw) in enumerate(iter_paragraphs(text)):
        off = _para_offset(raw)
        para = raw[off:]
        if not _is_vedette_paragraph(para, cfg, heading=off > 0, first=pi == 0):
            continue
        counter["vedettes"] += 1
        segs, zone_end = _segment_vedette_zone(para, cfg)
        if not segs or not _zone_is_closed(para, zone_end, cfg):
            counter["vedettes_rejetees"] += 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", type=Path, required=True,
                    help="racine `<ark>/<folio>/<folio>.md` (ocr_tables_propre)")
    ap.add_argument("--sections-csv", type=Path, required=True,
                    help="4GOLD_tables_noms_COMPLET.csv — `table_type` par (ark, plage de folios)")
    ap.add_argument("--gold", type=Path, default=None,
                    help="annotations_normalisees.json — définit les sous-ensembles A et B. "
                         "Omis (tables MATIÈRES, `mat5`) : aucune page n'a d'annotation humaine "
                         "à respecter, tout le corpus est traité en sous-ensemble C.")
    ap.add_argument("--skip-csv", type=Path, default=None,
                    help="pages_hors_index.csv — saute les verdicts `ecarter` / `a_part`")
    ap.add_argument("--witness-corpus", type=Path, default=None,
                    help="racine du témoin minuscule (défaut : --corpus)")
    ap.add_argument("--variant", default="norm5", choices=sorted(VARIANTS))
    ap.add_argument("--priority-arks", default="",
                    help="ARKs traités EN PREMIER (livrable GT NEL), séparés par des virgules ; "
                         "leurs entités sont aussi copiées dans `entities_priority.jsonl`")
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()

    cfg = VARIANTS[args.variant]
    if cfg.witness != "off" and not (args.witness_corpus or args.corpus):
        raise SystemExit(f"[FATAL] `{cfg.name}` utilise le témoin minuscule : --witness-corpus requis.")

    md_files = sorted(args.corpus.glob("*/*/*.md"))
    if not md_files:
        raise SystemExit(f"[FATAL] aucun `.md` sous {args.corpus}")

    wit_root = args.witness_corpus or args.corpus
    wit_files = md_files if wit_root == args.corpus else sorted(wit_root.glob("*/*/*.md"))
    R.set_witness(R.build_witness([p.read_text(encoding="utf-8") for p in wit_files]))
    print(f"[i] témoin minuscule : {len(R.LOWER_WITNESS)} mots ({len(wit_files)} pages)")

    sel = read_csv_selection(args.sections_csv)
    A, B, empty_gold = load_subsets(args.gold) if args.gold else (set(), set(), set())
    skip = load_skiplist(args.skip_csv) if args.skip_csv else set()
    priority = [a.strip() for a in args.priority_arks.split(",") if a.strip()]

    # Les pages annotées à VIDE par un humain (liminaires, sections d'un autre type, grilles) sont
    # sautées comme les `ecarter` : quelqu'un les a REGARDÉES et a conclu qu'il n'y avait rien.
    skip_all = skip | empty_gold

    def sort_key(p: Path):
        ark = p.parent.parent.name
        rank = priority.index(ark) if ark in priority else len(priority)
        return (rank, ark, p.parent.name)

    md_files.sort(key=sort_key)

    ents: list[dict] = []
    pages_out: list[dict] = []
    per_ark = collections.defaultdict(collections.Counter)
    sec_stats: dict[tuple, collections.Counter] = collections.defaultdict(collections.Counter)
    counts = collections.Counter()
    no_section: list[str] = []

    t0 = time.perf_counter()
    for path in md_files:
        ark, folio_id = path.parent.parent.name, path.parent.name
        key = (ark, folio_id)
        folio = int(folio_id.lstrip("f") or 0)

        if key in A:
            counts["A_ignorees"] += 1
            continue
        if key in skip_all:
            counts["sautees_hors_index"] += 1
            continue

        subset = "B" if key in B else "C"
        labels = REFS if subset == "B" else cfg.labels
        sec = section_for(sel, ark, folio)
        if not sec:
            no_section.append(f"{ark}/{folio_id}")
        text = path.read_text(encoding="utf-8")

        spans = [s for s in extract_page(text, sec.get("table_type"), cfg,
                                         assembly=sec.get("assembly")) if s[0] in labels]
        for lab, s, e in spans:
            if lab not in cfg.labels:                       # invariant (2)
                raise SystemExit(f"[FATAL] label hors périmètre {lab} — {ark}/{folio_id}")
            ents.append(dict(ark_id=ark, folio_id=folio_id, label=lab, start=s, end=e,
                             text=text[s:e], source_id=str(uuid.uuid4()), subset=subset))
            per_ark[ark][lab] += 1

        skey = (ark, sec.get("year", ""), sec.get("assembly", ""), sec.get("table_type", ""))
        c = sec_stats[skey]
        c["pages"] += 1
        c["spans"] += len(spans)
        # Les VEDETTES comptées à part : `spans` est écrasé par les PAG (≈180/page), or c'est le
        # niveau vedette (PER/MAT/FCT) qui dit si la cascade a trouvé sa prise sur la page.
        c["spans_head"] += sum(1 for lab, *_r in spans if lab not in (*REFS, "NUM"))
        if not text.strip():
            c["pages_vides_ocr"] += 1
        else:
            domain_signals(text, cfg, c)
            if not spans:
                c["pages_zero_empan"] += 1
        per_ark[ark]["_pages"] += 1
        counts[f"{subset}_traitees"] += 1
        pages_out.append(dict(ark_id=ark, folio_id=folio_id, subset=subset,
                              table_type=sec.get("table_type"), assembly=sec.get("assembly"),
                              year=sec.get("year"), n_chars=len(text), n_spans=len(spans),
                              labels_emis=sorted(labels)))
    infer_sec = time.perf_counter() - t0

    # ── Écriture ───────────────────────────────────────────────────────────────────────────
    args.output_dir.mkdir(parents=True, exist_ok=True)
    out_ents = args.output_dir / "entities.jsonl"
    with out_ents.open("w", encoding="utf-8") as fh:
        for e in ents:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    with (args.output_dir / "pages.jsonl").open("w", encoding="utf-8") as fh:
        for p in pages_out:
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
    if priority:
        with (args.output_dir / "entities_priority.jsonl").open("w", encoding="utf-8") as fh:
            for e in ents:
                if e["ark_id"] in priority:
                    fh.write(json.dumps(e, ensure_ascii=False) + "\n")

    # ── VÉRIFICATION indépendante (invariant 1) : relecture disque, 100 % des empans ────────
    print("[i] vérification des offsets contre les fichiers du disque…")
    cache: dict[tuple, str] = {}
    bad = []
    for e in (json.loads(l) for l in out_ents.read_text(encoding="utf-8").splitlines()):
        k = (e["ark_id"], e["folio_id"])
        if k not in cache:
            cache[k] = (args.corpus / k[0] / k[1] / f"{k[1]}.md").read_text(encoding="utf-8")
        if cache[k][e["start"]:e["end"]] != e["text"]:
            bad.append(f"{k[0]}/{k[1]} {e['label']} [{e['start']}:{e['end']}]")
    if bad:
        raise SystemExit(f"[FATAL] {len(bad)} empan(s) ne se relisent pas à l'identique :\n  "
                         + "\n  ".join(bad[:20]))
    n_ids = len({e["source_id"] for e in ents})
    if n_ids != len(ents):
        raise SystemExit(f"[FATAL] collision de source_id : {len(ents) - n_ids}")
    print(f"[OK] {len(ents)} empans re-vérifiés à l'identique · {n_ids} source_id distincts")

    # ── Récapitulatifs ─────────────────────────────────────────────────────────────────────
    per_label = collections.Counter(e["label"] for e in ents)
    per_label_subset = collections.Counter((e["subset"], e["label"]) for e in ents)
    stats = dict(
        ROLE="deploiement", corpus=str(args.corpus), variant=cfg.name, labels=list(cfg.labels),
        witness_words=len(R.LOWER_WITNESS), gold=str(args.gold) if args.gold else None,
        sections_csv=str(args.sections_csv),
        n_md_files=len(md_files), n_pages_traitees=len(pages_out),
        decoupage={k: v for k, v in sorted(counts.items())},
        n_entites=len(ents), spans_per_label=dict(sorted(per_label.items())),
        spans_per_subset_label={f"{s}:{l}": n for (s, l), n in sorted(per_label_subset.items())},
        pages_zero_empan=[f"{p['ark_id']}/{p['folio_id']}" for p in pages_out if not p["n_spans"]],
        pages_sans_section_csv=no_section,
        infer_sec=round(infer_sec, 2), python=platform.python_version())
    (args.output_dir / "infer_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")

    with (args.output_dir / "infer_per_ark.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ark_id", "n_pages", *cfg.labels, "total", "spans_per_page"])
        for ark, c in sorted(per_ark.items()):
            n = c["_pages"]
            tot = sum(c[l] for l in cfg.labels)
            w.writerow([ark, n, *[c[l] for l in cfg.labels], tot, round(tot / n, 1) if n else 0])

    rows = []
    for k, c in sec_stats.items():
        ved = c["vedettes"]
        rejet = c["vedettes_rejetees"] / ved if ved else 0.0
        rows.append(dict(ark_id=k[0], year=k[1], assembly=k[2], table_type=k[3],
                         n_pages=c["pages"], n_spans=c["spans"],
                         spans_per_page=round(c["spans"] / c["pages"], 1) if c["pages"] else 0,
                         head_per_page=round(c["spans_head"] / c["pages"], 1) if c["pages"] else 0,
                         vedettes=ved, vedettes_rejetees=c["vedettes_rejetees"],
                         pct_rejet=round(rejet * 100, 1),
                         pages_sans_gras=c["pages_sans_gras"],
                         pages_zero_empan=c["pages_zero_empan"],
                         pages_vides_ocr=c["pages_vides_ocr"],
                         pages_numerotees=c["pages_numerotees"],
                         score_suspicion=round(rejet + c["pages_sans_gras"] / max(1, c["pages"]), 3)))
    rows.sort(key=lambda r: -r["score_suspicion"])
    with (args.output_dir / "infer_domain_flags.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    print(f"\n[OK] {len(pages_out)} pages traitées · {len(ents)} empans "
          f"({', '.join(f'{k} {v}' for k, v in sorted(per_label.items()))}) · {infer_sec:.1f} s")
    print(f"     découpage : {dict(sorted(counts.items()))}")
    print(f"     → {args.output_dir}")
    print("\n  sections les plus suspectes (hors domaine probable) :")
    for r in rows[:8]:
        print(f"   {r['ark_id']:16s} {str(r['year'])[:11]:11s} {r['assembly'][:8]:8s} "
              f"{r['table_type'][:16]:16s} rejet {r['pct_rejet']:5.1f} % · "
              f"{r['pages_sans_gras']:3d} p. sans gras · "
              f"{r['head_per_page']:5.1f} vedettes/page ({r['spans_per_page']:6.1f} empans)")


if __name__ == "__main__":
    main()

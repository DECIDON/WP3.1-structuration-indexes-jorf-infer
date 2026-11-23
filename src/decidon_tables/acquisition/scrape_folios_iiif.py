#!/usr/bin/env python3
"""Scrape les plages de folios marquees `to_scrap=yes` dans le CSV des tables
nominatives, via l'API IIIF Image de Gallica (BnF), a 4 images/minute.

Coeur repris d'un scraper Gallica antérieur
(RateLimiter fenetre glissante + jitter, CircuitBreaker429, normalisation gris
+ downscale ~300 DPI, reprise idempotente basee disque) mais l'entree est un
CSV de plages de folios explicites `(ark, f_first, f_last)`, pas un manifest
IIIF complet. On construit donc les URLs image folio par folio :

    https://gallica.bnf.fr/iiif/ark:/12148/<ark>/f<N>/full/<size>/0/<quality>.<fmt>

Cadences et garde-fous : 4 req/min = 0 % de 429 mesuré ; size `!3600,3600` = downscale serveur, evite les 403 full/full ;
Gallica ignore `bitonal`/`gray` et sert souvent du RGB -> mise en gris locale.

Sortie : <image-root>/<assemblee>/<annee>/<ark>/f<NNNN>.<fmt> (`--layout meta`). ⚠️ 1 ARK ≠ 1
table : un volume annuel porte plusieurs sections (clé = ark + PLAGE DE FOLIOS). Reprise : un
fichier existant et non vide est saute (sauf --force).
"""
import argparse
import csv
import re
import random
import sys
import time
from collections import deque
from io import BytesIO
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

WANTED = None
IIIF_BASE = "https://gallica.bnf.fr/iiif/ark:/12148"
FOLIO_RE = re.compile(r"/(bpt6k[0-9a-z]+)/f(\d+)\.item", re.IGNORECASE)

# --- Normalisation image (identique au scraper source) -----------------------
IMAGE_MAX_EDGE = 3600
IMAGE_COMPRESS_LEVEL = 9


class RateLimiter:
    """Limiteur en fenetre glissante avec jitter (evite le pattern regulier)."""

    def __init__(self, requests_per_minute: int, jitter_seconds: float = 1.5) -> None:
        self.rpm = max(1, requests_per_minute)
        self.window = 60.0
        self.jitter = max(0.0, jitter_seconds)
        self.timestamps: deque = deque()

    def wait_turn(self) -> None:
        now = time.monotonic()
        while self.timestamps and (now - self.timestamps[0]) > self.window:
            self.timestamps.popleft()
        if len(self.timestamps) >= self.rpm:
            sleep_for = self.window - (now - self.timestamps[0]) + 0.05
            if sleep_for > 0:
                time.sleep(sleep_for)
            now = time.monotonic()
            while self.timestamps and (now - self.timestamps[0]) > self.window:
                self.timestamps.popleft()
        if self.jitter > 0:
            time.sleep(random.uniform(0, self.jitter))
        self.timestamps.append(time.monotonic())


class CircuitBreakerStop(RuntimeError):
    pass


class CircuitBreaker429:
    """Compte les erreurs consecutives (429 + reseau transitoire). Apres
    `threshold` echecs : sleep. Apres `max_cooldowns` sleeps : arret definitif.
    Un 404 est un skip permanent neutre (n'incremente ni ne reset)."""

    def __init__(self, threshold: int, sleep_seconds: int, max_cooldowns: int = 2) -> None:
        self.threshold = max(1, threshold)
        self.sleep_seconds = max(1, sleep_seconds)
        self.max_cooldowns = max(1, max_cooldowns)
        self.consecutive = 0
        self.cooldowns_used = 0

    @staticmethod
    def is_definitive_skip(exc: Exception) -> bool:
        return (
            isinstance(exc, requests.HTTPError)
            and getattr(exc, "response", None) is not None
            and exc.response.status_code == 404
        )

    @staticmethod
    def _is_429(exc: Exception) -> bool:
        if isinstance(exc, requests.HTTPError) and getattr(exc, "response", None) is not None:
            return exc.response.status_code == 429
        if isinstance(exc, requests.exceptions.RetryError):
            return "429" in str(exc)
        return False

    def record_skip(self, context: str) -> None:
        print(f"[INFO][cb] skip page absente (404) {context}")

    def record_success(self) -> None:
        if self.consecutive > 0:
            print(f"[INFO][cb] reset streak={self.consecutive} apres succes")
        self.consecutive = 0

    def record_failure(self, exc: Exception, context: str) -> None:
        self.consecutive += 1
        kind = "429" if self._is_429(exc) else exc.__class__.__name__
        print(f"[WARN][cb] streak={self.consecutive}/{self.threshold} kind={kind} {context}")
        if self.consecutive >= self.threshold:
            if self.cooldowns_used >= self.max_cooldowns:
                raise CircuitBreakerStop(
                    f"circuit_breaker_stop: {self.consecutive} echecs malgre "
                    f"{self.cooldowns_used} cooldown(s)."
                )
            print(f"[WARN][cb] sleep {self.sleep_seconds}s "
                  f"(cooldown {self.cooldowns_used + 1}/{self.max_cooldowns})")
            time.sleep(self.sleep_seconds)
            self.cooldowns_used += 1
            self.consecutive = 0


def build_session(user_agent: str) -> requests.Session:
    retry = Retry(
        total=2, connect=3, read=3, backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.headers.update({
        "User-Agent": user_agent,
        "Accept": "image/jpeg,image/png,image/*,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5",
        "Referer": "https://gallica.bnf.fr/",
        "DNT": "1",
    })
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def downscale_and_grayscale_png(content: bytes) -> bytes:
    """PNG 8-bit gris, cote long <= IMAGE_MAX_EDGE. Deja gris ET bonne taille ->
    intact. Echec Pillow -> octets bruts (jamais de perte d'un download OK)."""
    try:
        from PIL import Image
        with Image.open(BytesIO(content)) as im:
            needs_gray = im.mode not in ("L", "1")
            needs_resize = max(im.size) > IMAGE_MAX_EDGE
            if not needs_gray and not needs_resize:
                return content
            if needs_gray:
                im = im.convert("L")
            if needs_resize:
                scale = IMAGE_MAX_EDGE / max(im.size)
                im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
            out = BytesIO()
            im.save(out, format="PNG", compress_level=IMAGE_COMPRESS_LEVEL)
            return out.getvalue()
    except Exception:
        return content


def parse_folio(url: str):
    m = FOLIO_RE.search(url or "")
    return (m.group(1), int(m.group(2))) if m else (None, None)


def load_tasks(csv_path: Path):
    """Retourne la liste des (ark, f_first, f_last, meta) pour to_scrap=yes.
    Ignore et signale les lignes malformees (ARK divergent, plage inversee,
    URL de landing sans /fN.item)."""
    tasks, skipped = [], []
    with csv_path.open(encoding="utf-8") as fh:
        for i, r in enumerate(csv.DictReader(fh), start=2):
            if (r.get("to_scrap") or "").strip().lower() != "yes":
                continue
            a1, f1 = parse_folio(r.get("first_folio_url", ""))
            a2, f2 = parse_folio(r.get("last_folio_url", ""))
            if None in (a1, f1, a2, f2) or a1 != a2 or f2 < f1:
                skipped.append((i, r, a1, f1, a2, f2))
                continue
            tasks.append({
                "line": i, "ark": a1, "f_first": f1, "f_last": f2,
                "year": r.get("year", ""), "assembly": r.get("assembly", ""),
                "type": r.get("type", ""),
            })
    return tasks, skipped


def slug(s: str) -> str:
    s = (s or "inconnu").strip().lower().replace("é", "e").replace("è", "e").replace("ê", "e")
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "inconnu"


def doc_subdir(task: dict, layout: str) -> Path:
    if layout == "flat":
        return Path(task["ark"])
    # ⚠️ `load_tasks` pose year/assembly/type À PLAT dans la tâche, PAS dans un sous-dict `meta`.
    # Lire `task["meta"]` renvoyait toujours {} → tout atterrissait dans `inconnu/inconnu/<ark>/`
    # (bug vécu le 2026-08-11 : 124 images mal rangées + reprise idempotente cassée vis-à-vis des
    # 595 folios déjà rangés par `organize_tables_storage.py`, donc re-téléchargements).
    return Path(slug(task.get("assembly"))) / slug(task.get("year")) / task["ark"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--csv", required=True, help="CSV des tables (colonne to_scrap).")
    p.add_argument("--image-root", required=True, help="Racine de sortie des images.")
    p.add_argument("--requests-per-minute", type=int, default=4)
    p.add_argument("--timeout-seconds", type=int, default=60)
    p.add_argument("--jitter-seconds", type=float, default=1.5)
    p.add_argument("--cb-threshold", type=int, default=5)
    p.add_argument("--cb-sleep-seconds", type=int, default=600)
    p.add_argument("--cb-max-cooldowns", type=int, default=2)
    p.add_argument("--quality", default="native",
                   help="Qualite IIIF. 'native' = toujours servi (Gallica ignore bitonal/gray).")
    p.add_argument("--format", default="png")
    p.add_argument("--iiif-size", default="!3600,3600",
                   help="size IIIF (defaut downscale serveur cote long <=3600 px).")
    p.add_argument("--no-grayscale", dest="grayscale", action="store_false")
    p.set_defaults(grayscale=True)
    p.add_argument("--user-agent",
                   default="Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:150.0) "
                           "Gecko/20100101 Firefox/150.0")
    p.add_argument("--force", action="store_true", help="Re-telecharge meme si present.")
    p.add_argument("--layout", choices=["meta", "flat"], default="meta",
                   help="meta = <assemblee>/<annee>/<ark>/ (defaut) ; flat = <ark>/ (ancien).")
    p.add_argument("--dry-run", action="store_true",
                   help="N'appelle pas Gallica : affiche le plan (folios, URLs).")
    p.add_argument("--folio-list", type=str, default=None,
                   help="CSV `ark,folio` : ne scrape QUE ces folios (primo-corpus d'annotation). "
                        "Le layout et la reprise sont inchanges -> compatible avec le run complet.")
    p.add_argument("--max-folios-per-doc", type=int, default=0,
                   help="Test : limite le nb de folios par document (0 = plage complete).")
    args = p.parse_args()

    csv_path = Path(args.csv)
    global WANTED
    WANTED = None
    if args.folio_list:
        WANTED = set()
        for line in Path(args.folio_list).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.lower().startswith("ark"):
                continue
            a, f = line.split(",")[:2]
            WANTED.add((a.strip(), int(f)))
        print(f"[folio-list] {len(WANTED)} folios cibles")
    image_root = Path(args.image_root)
    tasks, skipped = load_tasks(csv_path)

    total_folios = 0
    for t in tasks:
        n = t["f_last"] - t["f_first"] + 1
        if args.max_folios_per_doc:
            n = min(n, args.max_folios_per_doc)
        total_folios += n

    print(f"Documents to_scrap=yes : {len(tasks)} | ARKs : "
          f"{len({t['ark'] for t in tasks})} | folios a couvrir : {total_folios}")
    print(f"ETA a {args.requests_per_minute}/min : "
          f"{total_folios / args.requests_per_minute:.0f} min "
          f"({total_folios / args.requests_per_minute / 60:.1f} h) "
          f"[borne haute : ignore les folios deja sur disque]")
    if skipped:
        print(f"[WARN] {len(skipped)} ligne(s) to_scrap ignoree(s) (malformee) :")
        for i, r, a1, f1, a2, f2 in skipped:
            print(f"  ligne {i}: ark1={a1} f1={f1} ark2={a2} f2={f2} "
                  f"({r.get('year')}/{r.get('assembly')}/{r.get('type')})")

    if args.dry_run:
        for t in tasks:
            end = t["f_last"]
            if args.max_folios_per_doc:
                end = min(end, t["f_first"] + args.max_folios_per_doc - 1)
            ex_url = f"{IIIF_BASE}/{t['ark']}/f{t['f_first']}/full/{args.iiif_size}/0/{args.quality}.{args.format}"
            print(f"  [{t['line']:>3}] {t['ark']} f{t['f_first']}-f{end} "
                  f"({end - t['f_first'] + 1} folios)  ex: {ex_url}")
        print("\n[dry-run] rien telecharge.")
        return

    session = build_session(args.user_agent)
    limiter = RateLimiter(args.requests_per_minute, args.jitter_seconds)
    cb = CircuitBreaker429(args.cb_threshold, args.cb_sleep_seconds, args.cb_max_cooldowns)

    n_ok = n_exist = n_err = n_404 = 0
    report_rows = []
    stopped = ""

    for t in tasks:
        if stopped:
            break
        # Rangement PROPRE (décision Mathieu 2026-08-11) : <assemblee>/<annee>/<ark>/
        # La reprise idempotente est basée disque -> le layout doit être STABLE, sinon on
        # re-télécharge tout. `--layout flat` conserve l'ancien <ark>/ pour compatibilité.
        out_dir = image_root / doc_subdir(t, args.layout)
        out_dir.mkdir(parents=True, exist_ok=True)
        end = t["f_last"]
        if args.max_folios_per_doc:
            end = min(end, t["f_first"] + args.max_folios_per_doc - 1)
        doc_ok = doc_exist = doc_err = 0

        folios = list(range(t["f_first"], end + 1))
        if WANTED is not None:
            folios = [f for f in folios if (t["ark"], f) in WANTED]
            if not folios:
                continue
        for folio in folios:
            out_file = out_dir / f"f{folio:04d}.{args.format}"
            if out_file.exists() and out_file.stat().st_size > 0 and not args.force:
                n_exist += 1
                doc_exist += 1
                continue
            url = f"{IIIF_BASE}/{t['ark']}/f{folio}/full/{args.iiif_size}/0/{args.quality}.{args.format}"
            try:
                limiter.wait_turn()
                resp = session.get(url, timeout=args.timeout_seconds)
                resp.raise_for_status()
                cb.record_success()
                content = resp.content
                if not content:
                    raise ValueError("contenu vide")
                if args.grayscale:
                    content = downscale_and_grayscale_png(content)
                # ⚠️ Écriture ATOMIQUE (tmp + rename). Le babysitter OCR tourne en parallèle sur la
                # même racine et ramasse tout `f*.png` : un write_bytes en cours lui livrerait un PNG
                # tronqué, et un kill en plein write laisserait un fichier non vide que la reprise
                # (`st_size > 0`) croirait complet. Le `.part` caché ne matche pas `f*.png`.
                tmp = out_file.with_name(f".{out_file.name}.part")
                tmp.write_bytes(content)
                tmp.replace(out_file)
                n_ok += 1
                doc_ok += 1
            except CircuitBreakerStop as exc:
                stopped = str(exc)
                print(f"[ERROR][circuit_breaker_stop] {stopped}")
                break
            except Exception as exc:
                if CircuitBreaker429.is_definitive_skip(exc):
                    cb.record_skip(context=f"{t['ark']} f{folio}")
                    n_404 += 1
                    doc_err += 1
                else:
                    cb.record_failure(exc, context=f"{t['ark']} f{folio}")
                    n_err += 1
                    doc_err += 1

        report_rows.append({
            "line": t["line"], "ark": t["ark"],
            "f_first": t["f_first"], "f_last": end,
            "year": t["year"], "assembly": t["assembly"], "type": t["type"],
            "ok": doc_ok, "existing": doc_exist, "errors": doc_err,
        })
        print(f"[DOC][{t['line']:>3}] {t['ark']} f{t['f_first']}-f{end} : "
              f"ok={doc_ok} deja={doc_exist} err={doc_err}")

    report_path = image_root / "_report.csv"
    image_root.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["line", "ark", "f_first", "f_last",
                                           "year", "assembly", "type",
                                           "ok", "existing", "errors"])
        w.writeheader()
        w.writerows(report_rows)

    print(f"\nTermine : {n_ok} telecharges, {n_exist} deja presents, "
          f"{n_err} erreurs, {n_404} absents (404). Rapport : {report_path}")
    if stopped:
        print(f"[ERROR] Arret par circuit breaker : {stopped}")
        sys.exit(2)


if __name__ == "__main__":
    main()

"""scanocr: one command line for the app (offline OCR, ScanTailor cleaning, typesetting,
metadata, checks, styles, presets, batches). Every command writes only into --out and stops; filing
anything elsewhere (Zotero, Books, Drive) is left to the user or the calling agent.

Exit codes: 0 done (or skipped, or a dry run), 1 failed, 2 bad usage, 3 needs a yes (an output
exists, or metadata is missing or unverified: rerun with --yes), 4 a batch finished with some
items failed, 5 check found problems, 130 stopped (Ctrl-C). Progress goes to stderr; --json
prints one JSON object on stdout and nothing else.
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from . import __version__, settings

OK, FAILED, USAGE, NEEDS_YES, PARTIAL, PROBLEMS, STOPPED = 0, 1, 2, 3, 4, 5, 130
EPILOG = ("exit codes: 0 done/skipped/dry run, 1 failed, 2 bad usage, 3 needs --yes, "
          "4 batch partly failed, 5 check found problems, 130 stopped")


class NeedsYes(Exception):
    """Something needs the user's yes: an output would be replaced, or metadata is incomplete."""


def log(msg=""):
    print(msg, file=sys.stderr, flush=True)


def out_dir(a):
    d = Path(a.out).expanduser().resolve()
    if not a.dry_run:
        d.mkdir(parents=True, exist_ok=True)
    return d


def guard(path, a):
    """Refuse to replace an existing output without --yes."""
    if Path(path).exists() and not a.yes and not a.dry_run:
        raise NeedsYes(f"{path} exists: rerun with --yes to replace it")


def source(path):
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise SystemExit(f"there is no file {p}")
    return p


# -- commands ---------------------------------------------------------------------------------

def cmd_ocr(a):
    from . import offline
    src = source(a.pdf)
    d = out_dir(a)
    res = {}
    if a.preset:                               # clean first, then OCR the cleaned copy
        cleaned = d / f"{src.stem}_clean.pdf"
        guard(cleaned, a)
        res["clean"] = offline.clean(src, cleaned, a.preset, dry_run=a.dry_run, log=log, pages=a.pages)
        src, a.pages = cleaned, None
    out = d / f"{src.stem}_ocr.pdf"
    guard(out, a)
    r = offline.ocr(src, out, pages=a.pages, force=a.force, review=a.review, lang=a.lang, engine=a.engine,
                    dry_run=a.dry_run, log=log)
    if r.get("quality"):
        log("\n".join(offline.quality_table(r)))
    return {**r, **res}


def cmd_clean(a):
    from . import offline
    src = source(a.pdf)
    out = out_dir(a) / f"{src.stem}_clean.pdf"
    guard(out, a)
    overrides = {}
    for kv in a.set or []:
        k, _, v = kv.partition("=")
        if k not in offline.CLEAN_KEYS:
            raise SystemExit(f"--set {k}: not a clean setting ({', '.join(offline.CLEAN_KEYS)})")
        overrides[k] = {"true": True, "false": False}.get(v.lower(), v)
    return offline.clean(src, out, a.preset or "default", overrides, dry_run=a.dry_run, log=log,
                         pages=a.pages, ocr_after=a.ocr)


def meta_for(path, a, d):
    """The four typesetting fields: given ones win, the rest come from autofill. NeedsYes when a
    field is still blank (or only a lookup gave it) and --yes was not given."""
    from . import meta
    given = {k: getattr(a, k, None) for k in meta.FIELDS}
    filled = {}
    if not all(given.values()):
        filled = meta.autofill(path, None if a.dry_run else d, lookup=not a.offline, log=log)
    fields, missing = {}, []
    for k in meta.FIELDS:
        if given[k]:
            fields[k] = dict(value=given[k], status="given")
        else:
            f = filled["fields"][k]
            fields[k] = f
            if not f["value"]:
                missing.append(k)
    return fields, missing, filled


def cmd_meta(a):
    from . import meta
    src = source(a.file)
    d = out_dir(a)
    if not a.dry_run:
        guard(d / f"{src.stem}.meta.json", a)
    res = meta.autofill(src, None if a.dry_run else d, lookup=not (a.offline or a.dry_run), log=log)
    res["status"] = "dry-run" if a.dry_run else "done"
    return res


def cmd_typeset(a):
    from .typeset import style as styles
    from .typeset.journal import Meta, typeset
    src = source(a.md)
    d = out_dir(a)
    out = d / f"{src.stem}.pdf"
    guard(out, a)
    st = styles.get(a.preset)
    fields, missing, filled = meta_for(src, a, d)
    res = dict(src=str(src), out=str(out), preset=st.name, fields=fields,
               not_verified=filled.get("not_verified", {}) if filled else {})
    if missing and not a.yes and not a.dry_run:
        raise NeedsYes(f"no {', '.join(missing)} found (nothing is invented): give "
                       + " ".join(f"--{k} TEXT" for k in missing) + ", or --yes to leave them blank")
    if a.dry_run:
        res.update(status="dry-run", missing=missing)
        log(f"Dry run: {src.name} -> {out.name} in style {st.name}; nothing was written.")
        return res
    serif = sans = None
    if a.text_font or a.heading_font:
        from .typeset.fonts import system_fonts
        found = system_fonts()
        for name in (a.text_font, a.heading_font):
            if name and name not in found:
                raise SystemExit(f"font {name!r} is not on this computer")
        serif, sans = found.get(a.text_font), found.get(a.heading_font)
    v = {k: fields[k]["value"] for k in fields}
    log(f"Typesetting {src.name} in style {st.name} ...")
    try:
        pages, problems = typeset(src, out, Meta(v["title"], v["author"], v["citation"], v["footer"]),
                                  serif, sans, style=st, book=getattr(a, "book", False))
    except ValueError as e:
        raise SystemExit(str(e))
    res.update(status="done", pages=pages, problems=problems, missing=missing)
    log(f"{pages} pages: {out}" + (f"; to check: {'; '.join(problems)}" if problems else ""))
    return res


def cmd_styles(a):
    from .typeset import gallery as g
    from .typeset import style as styles
    if a.save:
        if a.dry_run:
            return dict(status="dry-run", would_save=a.save, name=a.name or a.save, default=a.default)
        picked = g.save_pick(a.save, a.name, a.default)
        log(f"saved style {picked.name}" + (" (now the default)" if a.default else ""))
        return dict(status="done", saved=picked.name, default=a.default)
    if a.gallery:
        prose = a.sample == "text"
        d = out_dir(a) / f"gallery-{a.set}{'-text' if prose else ''}"
        guard(d / "gallery.pdf", a)
        if a.dry_run:
            return dict(status="dry-run", out=str(d), variants=[v[0] for v in g.SETS[a.set]])
        rep = g.gallery(d, md=g.PROSE if prose else None, names=a.names.split(",") if a.names else None,
                        log=log, variants=a.set, pages=(1, 2) if prose else (0, 1),
                        meta=g.PROSE_META if prose else None)
        return dict(status="done", out=str(d), **rep) if isinstance(rep, dict) else dict(status="done", out=str(d))
    data = settings.load()
    default = data.get("typeset_default") or "journal"
    presets = {n: s.to_dict() for n, s in styles.presets(data).items()}
    variants = {k: [dict(name=n, about=w) for n, w, _ in v] for k, v in g.SETS.items()}
    if not a.json:
        print(f"Typesetting presets (default: {default}):")
        for n in presets:
            print(f"  {n}{' *' if n == default else ''}")
        print("Gallery styles (scanocr styles --gallery --set SET; keep one with --save NAME):")
        for k, vs in variants.items():
            print(f"  [{k}]")
            for v in vs:
                print(f"    {v['name']:<22} {v['about']}")
    return dict(status="done", default=default, presets=presets, gallery=variants)


def cmd_presets(a):
    from . import offline
    from .typeset import style as styles
    if a.set_ingest or a.set_python or a.default:
        changes = {}
        if a.set_ingest:
            p = Path(a.set_ingest).expanduser().resolve()
            if not p.is_file():
                raise SystemExit(f"there is no file {p}")
            changes["ingest_py"] = str(p)
        if a.set_python:
            changes["ingest_python"] = a.set_python
        if a.default:
            styles.get(a.default)                       # SystemExit if unknown
            changes["typeset_default"] = a.default
        if a.dry_run:
            return dict(status="dry-run", would_set=changes)
        settings.update(**changes)
        log("saved: " + ", ".join(f"{k} = {v}" for k, v in changes.items()))
        return dict(status="done", set=changes)
    data = settings.load()
    clean = offline.clean_presets(data)
    typeset = {n: s.to_dict() for n, s in styles.presets(data).items()}
    if a.show:
        if a.show in clean:
            return dict(status="done", kind="clean", name=a.show, settings=clean[a.show],
                        ingest_args=offline.clean_args(clean[a.show]))
        return dict(status="done", kind="typeset", name=a.show, settings=styles.get(a.show, data).to_dict())
    res = dict(status="done", settings_file=str(settings.settings_path()),
               ingest=settings.ingest_command(data), clean=clean, typeset=list(typeset),
               typeset_default=data.get("typeset_default") or "journal")
    if not a.json:
        print(f"settings: {res['settings_file']}\ningest:   {' '.join(res['ingest'])}")
        print("clean presets (scanocr clean --preset NAME):")
        for n, o in clean.items():
            print(f"  {n:<18} {' '.join(offline.clean_args(o))}")
        print(f"typesetting presets (default {res['typeset_default']}): {', '.join(typeset)}")
    return res


def cmd_check(a):
    """Footnote markers and page marks of a .md; printed page numbers of an OCR'd PDF."""
    src = source(a.file)
    if src.suffix.lower() == ".pdf":
        from . import offline
        rows = offline.printed_pages(src)
        unread = [r["scan_page"] for r in rows if not all(r["read"])]
        if not a.json:
            for r in rows:
                print(f"scan page {r['scan_page']:>4}: printed {offline.printed_label(r) or '?':<8}"
                      f"{'' if all(r['read']) else ' (counted, not read)'}")
        return dict(status="done", file=str(src), printed_pages=rows, counted_not_read=unread, problems=[])
    from .markup import check_notes, check_order, read_md
    md = read_md(src)
    problems = check_notes(md) + check_order(md)
    if not a.json:
        print("\n".join(problems) if problems else "notes and page marks: no problems found")
    return dict(status="done" if not problems else "problems", file=str(src), problems=problems)


# -- batch ------------------------------------------------------------------------------------

def _digest(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def cmd_batch(a):
    """Every PDF and .md in a folder (not its subfolders), each into its own folder under --out.
    batch.json records each step as it finishes, so a rerun after a crash or Ctrl-C carries on
    where it stopped (a changed file starts again; --redo starts everything again)."""
    folder = Path(a.folder).expanduser().resolve()
    if not folder.is_dir():
        raise SystemExit(f"there is no folder {folder}")
    d = out_dir(a)
    items = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".pdf", ".md"))
    pdf_steps = [s for s in a.pdf_steps.split(",") if s]
    md_steps = [s for s in a.md_steps.split(",") if s]
    for s in pdf_steps:
        if s not in ("clean", "ocr", "meta"):
            raise SystemExit(f"--pdf-steps: {s!r} is not one of clean, ocr, meta")
    for s in md_steps:
        if s not in ("meta", "typeset"):
            raise SystemExit(f"--md-steps: {s!r} is not one of meta, typeset")
    state_file = d / "batch.json"
    state = {}
    if state_file.is_file() and not a.redo:
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    plan = [(p, pdf_steps if p.suffix.lower() == ".pdf" else md_steps) for p in items]
    if a.dry_run:
        return dict(status="dry-run", out=str(d), items=[dict(file=str(p), steps=s,
                    done=state.get(p.name, {}).get("done", [])) for p, s in plan])

    def save():
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(state_file)

    failed = 0
    for i, (p, steps) in enumerate(plan, 1):
        sha = _digest(p)
        st = state.get(p.name)
        if not st or st.get("sha") != sha:
            st = state[p.name] = dict(sha=sha, done=[], results={})
        st.pop("error", None)
        sub = argparse.Namespace(**{**vars(a), "out": str(d / p.stem), "yes": True, "dry_run": False})
        cur = p
        log(f"[{i}/{len(plan)}] {p.name}")
        for step in steps:
            if step in st["done"]:
                cur = Path(st["results"][step].get("next", cur))
                log(f"  {step}: done before, skipped")
                continue
            log(f"  {step} ...")
            try:
                if step == "clean":
                    sub.pdf, sub.preset, sub.set, sub.ocr, sub.pages = str(cur), a.clean_preset, None, False, None
                    r = cmd_clean(sub)
                    nxt = r["out"]
                elif step == "ocr":
                    sub.pdf, sub.preset, sub.pages = str(cur), None, None
                    r = cmd_ocr(sub)
                    nxt = r["out"] if r.get("status") == "done" else str(cur)
                elif step == "meta":
                    sub.file = str(cur)
                    r = cmd_meta(sub)
                    nxt = str(cur)
                else:
                    sub.md, sub.preset = str(cur), a.preset
                    for k in ("title", "author", "citation", "footer"):
                        setattr(sub, k, None)
                    sub.yes = a.yes                  # blank metadata needs the user's yes here too
                    r = cmd_typeset(sub)
                    sub.yes = True
                    nxt = r["out"]
            except (SystemExit, NeedsYes) as e:
                st["error"] = f"{step}: {e}"
                failed += 1
                log(f"  {step} failed: {e}")
                save()
                break
            st["done"].append(step)
            st["results"][step] = dict(status=r.get("status"), out=r.get("out") or r.get("saved"), next=nxt,
                                       flagged=r.get("flagged"), missing=r.get("missing"))
            cur = Path(nxt)
            save()
    res = dict(status="partial" if failed else "done", out=str(d), state=str(state_file), failed=failed,
               items=state)
    log(f"batch: {len(plan) - failed} of {len(plan)} finished; state in {state_file}")
    return res


# -- the parser -------------------------------------------------------------------------------

def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", default="scanocr-out", metavar="DIR",
                        help="folder for everything this command writes (default: ./scanocr-out)")
    common.add_argument("--json", action="store_true", help="print one JSON result on stdout")
    common.add_argument("--yes", action="store_true",
                        help="replace existing outputs; typeset with blank metadata when none is found")
    common.add_argument("--dry-run", action="store_true", help="say what would be done; write and send nothing")
    common.add_argument("--preset", metavar="NAME", help="a clean preset (ocr, clean) or a typesetting preset "
                        "(typeset, batch); list them with: scanocr presets")

    ap = argparse.ArgumentParser(prog="scanocr", description=__doc__.split("\n\n")[0], epilog=EPILOG)
    ap.add_argument("--version", action="version", version=f"scanocr {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def cmd(name, help, fn):
        p = sub.add_parser(name, parents=[common], help=help, description=help, epilog=EPILOG)
        p.set_defaults(fn=fn)
        return p

    p = cmd("ocr", "offline OCR (ingest.py: Indra + Tesseract): an OCR'd copy, its text and per-page quality",
            cmd_ocr)
    p.add_argument("pdf")
    p.add_argument("--pages", help="e.g. 1-3,7 (1-based)")
    p.add_argument("--force", action="store_true", help="OCR even when the PDF already has a good text layer")
    p.add_argument("--review", default="pages", choices=("none", "pages", "lean", "thorough"),
                   help="which pages ingest.py marks for review (default: pages)")
    p.add_argument("--lang", help="Tesseract languages, e.g. eng+hin")
    p.add_argument("--engine", default="auto", help="ingest.py --engine (default auto)")

    p = cmd("clean", "clean a raw scan with ScanTailor (split spreads, deskew, dewarp, crop) and make a "
            "contact sheet", cmd_clean)
    p.add_argument("pdf")
    p.add_argument("--pages", help="clean only these pages, e.g. 1-6")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="change one setting of the preset, e.g. --set threshold=50 (repeatable)")
    p.add_argument("--ocr", action="store_true", help="also OCR the result and score it")

    def meta_args(p):
        p.add_argument("--offline", action="store_true",
                       help="send nothing: no ISBN/DOI lookup (Markdown front matter only)")

    p = cmd("meta", "find title, author, footer and a CMOS 18 citation for a PDF or .md (only an ISBN or DOI "
            "leaves the machine; values the text does not confirm are marked, never used)", cmd_meta)
    p.add_argument("file")
    meta_args(p)

    p = cmd("typeset", "typeset a finished .md transcription as a PDF in a style", cmd_typeset)
    p.add_argument("md")
    for k in ("title", "author", "citation", "footer"):
        p.add_argument(f"--{k}", metavar="TEXT", help=f"the {k} (default: found by meta)")
    p.add_argument("--text-font", metavar="FAMILY", help="a font on this computer instead of the style's")
    p.add_argument("--heading-font", metavar="FAMILY")
    p.add_argument("--book", action="store_true",
                   help="a whole book: each # heading is a chapter (starts a page, gives the running head)")
    meta_args(p)

    p = cmd("styles", "list typesetting presets and gallery styles; render a gallery; save a style", cmd_styles)
    p.add_argument("--gallery", action="store_true", help="render the styles of --set side by side")
    p.add_argument("--set", default="book", choices=("main", "garamond", "book"), help="which gallery (default book)")
    p.add_argument("--sample", default="mixed", choices=("mixed", "text"),
                   help="mixed: table, list, verse; text: all prose (a facing pair of pages)")
    p.add_argument("--names", metavar="A,B", help="only these styles")
    p.add_argument("--save", metavar="STYLE", help="keep a gallery style as a typesetting preset")
    p.add_argument("--name", help="with --save: the preset's name (default: the style's)")
    p.add_argument("--default", action="store_true", help="with --save: make it the default")

    p = cmd("presets", "list or show clean and typesetting presets; set the default and where ingest.py is",
            cmd_presets)
    p.add_argument("--show", metavar="NAME", help="one preset's settings")
    p.add_argument("--default", metavar="NAME", help="make a typesetting preset the default")
    p.add_argument("--set-ingest", metavar="PATH", help="where ingest.py is")
    p.add_argument("--set-python", metavar="CMD", help='the Python that runs it, e.g. "py -3"')

    p = cmd("check", "check a .md's footnote markers and page marks, or map an OCR'd PDF's scan pages to "
            "printed page numbers (writes nothing)", cmd_check)
    p.add_argument("file")

    p = cmd("batch", "run steps over every PDF and .md in a folder; resumes after a crash", cmd_batch)
    p.add_argument("folder")
    p.add_argument("--pdf-steps", default="ocr,meta", help="for PDFs: any of clean,ocr,meta (default ocr,meta)")
    p.add_argument("--md-steps", default="meta,typeset", help="for .md: any of meta,typeset (default meta,typeset)")
    p.add_argument("--clean-preset", default="default", metavar="NAME", help="for the clean step")
    p.add_argument("--redo", action="store_true", help="forget batch.json and start every item again")
    p.add_argument("--review", default="none", choices=("none", "pages", "lean", "thorough"))
    p.add_argument("--force", action="store_true")
    p.add_argument("--lang")
    p.add_argument("--engine", default="auto")
    p.set_defaults(text_font=None, heading_font=None)
    meta_args(p)
    return ap


def main(argv=None):
    ap = parser()
    a = ap.parse_args(argv)
    code, t0 = OK, time.time()
    try:
        res = a.fn(a)
        if res.get("status") == "partial":
            code = PARTIAL
        elif res.get("status") == "problems":
            code = PROBLEMS
    except NeedsYes as e:
        res, code = dict(status="needs-yes", error=str(e)), NEEDS_YES
        log(f"scanocr {a.cmd}: {e}")
    except KeyboardInterrupt:
        res, code = dict(status="stopped", error="stopped (Ctrl-C)"), STOPPED
        log("stopped")
    except SystemExit as e:
        if isinstance(e.code, int) or e.code is None:
            raise
        res, code = dict(status="failed", error=str(e.code)), FAILED
        log(f"scanocr {a.cmd}: {e.code}")
    except Exception as e:                       # a bug: still one JSON line for the caller
        res, code = dict(status="failed", error=f"{type(e).__name__}: {e}"), FAILED
        log(f"scanocr {a.cmd}: {type(e).__name__}: {e}")
    res.setdefault("command", a.cmd)
    res.setdefault("seconds", round(time.time() - t0, 1))
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    elif code == OK and a.cmd in ("ocr", "clean", "meta", "typeset") or (a.cmd == "batch" and code in (OK, PARTIAL)):
        _summary(a.cmd, res)
    return code


def _summary(cmd, r):
    if r.get("status") == "dry-run":
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
        return
    if cmd == "meta":
        for k, f in r["fields"].items():
            print(f"{k:<9} {f['value'] or '-'}\n          [{f['status']}]")
        if r.get("not_verified"):
            print("not verified (not used): " + json.dumps(r["not_verified"], ensure_ascii=False))
        for t in r.get("to_check") or []:
            print(f"to check: {t}")
        if r.get("saved"):
            print(f"saved {r['saved']}")
        return
    for k in ("out", "txt", "sheet", "state"):
        if r.get(k):
            print(f"{k}: {r[k]}")
    if r.get("status") == "skipped":
        print(r.get("message", "skipped"))
    if r.get("flagged"):
        print("pages to look at: " + ", ".join(map(str, r["flagged"])))
    if r.get("missing"):
        print("left blank: " + ", ".join(r["missing"]))


if __name__ == "__main__":
    sys.exit(main())

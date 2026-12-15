"""Metadata autofill: title, author, footer and a CMOS 18 citation for a PDF or a Markdown file.

    PDF       ``ingest.py meta-draft`` reads the title and imprint pages for an ISBN or DOI, looks it
              up (Crossref, Open Library, Google Books: only the identifier leaves the machine) and
              keeps the values the PDF's own text confirms.
    Markdown  its YAML front matter if it has one; else an ISBN/DOI in its text, looked up the same
              way and checked against the Markdown's own text.

Each field comes back with a status: "confirmed" (with where), "front matter", "not verified" (a
lookup value the text does not show: shown, marked, never used silently) or "not found" (left
blank). Nothing is invented. A read-only match in Zotero (a private copy of zotero.sqlite) is
given as a hint only.
"""
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pymupdf

from .offline import run_ingest

FIELDS = ("title", "author", "footer", "citation")
ISBN_RE = re.compile(r"ISBN(?:-1[03])?[:\s]*((?:97[89][-\s]?)?\d{1,5}[-\s]?\d{1,7}[-\s]?\d{1,7}[-\s]?[\dXx])", re.I)
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+[^\s\"<>.,;)\]])")


# -- the citation ----------------------------------------------------------------------------

def _name_inverted(c):
    return f"{c['last']}, {c['first']}".strip(", ") if c.get("first") else c.get("last", "")


def _name(c):
    return f"{c.get('first', '')} {c.get('last', '')}".strip()


def _names(creators, kind):
    people = [c for c in creators if c.get("type", "author") == kind]
    if not people:
        return ""
    if len(people) == 1:
        return _name_inverted(people[0])
    rest = [_name(c) for c in people[1:]]
    return _name_inverted(people[0]) + ", " + (", ".join(rest[:-1]) + ", and " if len(rest) > 1 else "and ") + rest[-1]


def _pages(p):
    """CMOS 18 page ranges (9.64): under 100 or at a hundred, all digits (1–9, 100–104); 101–109
    in a hundred, only what changes (101–8); otherwise at least two digits (321–28, 1100–13)."""
    m = re.fullmatch(r"\s*(\d+)\s*[-–]\s*(\d+)\s*", p or "")
    if not m:
        return (p or "").replace("-", "–")
    a, b = m.groups()
    if int(a) < 100 or int(a) % 100 == 0 or len(a) != len(b):
        return f"{a}–{b}"
    keep = 1 if int(a) % 100 < 10 else 2
    i = 0
    while i < len(a) - keep and a[i] == b[i]:
        i += 1
    return f"{a}–{b[i:]}"


def cmos(rec):
    """A CMOS 18 bibliography entry from a record (fields of plain values), following the patterns
    in ingest-readings/references/cmos18.md. Italics are written with _underscores_ (the
    typesetter's Markdown). Parts the record lacks are left out, never guessed."""
    f, cr, kind = rec["fields"], rec.get("creators", []), rec.get("item_type", "book")
    who = _names(cr, "author")
    eds = [c for c in cr if c.get("type") == "editor"]
    out = []
    if who:
        out.append(who + ".")
    elif eds and kind == "book":
        out.append(_names(cr, "editor") + (", eds." if len(eds) > 1 else ", ed."))
    year = f.get("date", "")
    orig = f.get("originalDate", "")
    if kind == "journalArticle":
        out.append(f"“{f.get('title', '')}.”" if f.get("title") else "")
        j = f"_{f['publicationTitle']}_" if f.get("publicationTitle") else ""
        if f.get("volume"):
            j += f" {f['volume']}"
        if f.get("issue"):
            j += f", no. {f['issue']}"
        if year:
            j += f" ({year})"
        if f.get("pages"):
            j += f": {_pages(f['pages'])}"
        out.append(j + "." if j else "")
    else:
        if kind == "bookSection":
            out.append(f"“{f.get('title', '')}.”" if f.get("title") else "")
            book = f"In _{f['bookTitle']}_" if f.get("bookTitle") else ""
            if eds and book:
                book += ", edited by " + " and ".join(_name(c) for c in eds) if len(eds) <= 2 else \
                    book + ", edited by " + ", ".join(_name(c) for c in eds[:-1]) + ", and " + _name(eds[-1])
            if f.get("pages") and book:
                book += f", {_pages(f['pages'])}"
            out.append(book + "." if book else "")
        elif f.get("title"):
            out.append(f"_{f['title']}_.")
        pub = ", ".join(x for x in (f.get("publisher", ""), year) if x)
        if orig and year and orig != year:
            pub = f"{orig}. Reprint, {pub}"
        out.append(pub + "." if pub else "")
    if f.get("DOI"):
        out.append(f"https://doi.org/{f['DOI']}.")
    return re.sub(r"\s+", " ", " ".join(x for x in out if x)).strip()


def footer(rec):
    """The typesetter's footer: "Book or Journal (year): pages", from confirmed parts only."""
    f = rec["fields"]
    name = f.get("bookTitle") or f.get("publicationTitle") or f.get("title") or ""
    if not name:
        return ""
    if f.get("volume"):
        name += f" {f['volume']}"
    if f.get("date"):
        name += f" ({f['date']})"
    if f.get("pages"):
        name += f": {_pages(f['pages'])}"
    return name


# -- reading the record from ingest.py meta-draft -----------------------------------------

def _from_draft(draft):
    """meta-draft's record -> (plain record of confirmed values, notes of what is not verified)."""
    conf = {k: v["value"] for k, v in draft.get("fields", {}).items()
            if isinstance(v, dict) and not str(v.get("page", "")).startswith(("Crossref", "lookup"))}
    loose = {k: v["value"] for k, v in draft.get("fields", {}).items()
             if isinstance(v, dict) and str(v.get("page", "")).startswith(("Crossref", "lookup"))}
    where = {k: v.get("page", "") for k, v in draft.get("fields", {}).items() if isinstance(v, dict)}
    creators = [c for c in draft.get("creators", []) if c.get("page", "").startswith("PDF p.")]
    loose_creators = [c for c in draft.get("creators", []) if not c.get("page", "").startswith("PDF p.")]
    return (dict(item_type=draft.get("item_type", "book"), fields=conf, creators=creators),
            dict(fields=loose, creators=loose_creators, where=where,
                 to_check=draft.get("to_check", []) + draft.get("disagreements", [])))


def _squash(t):
    import unicodedata
    t = unicodedata.normalize("NFKD", t or "")
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in t if not unicodedata.combining(c)).lower())


def confirm_loose(rec, loose, pages):
    """Promote lookup values (journal, volume, issue, pages, book title) that the text's first
    pages or last page show; the rest stay "not verified"."""
    first = _squash(" ".join(pages[:3]))
    last = _squash(pages[-1] if pages else "")
    for k in list(loose["fields"]):
        v = str(loose["fields"][k])
        ok = False
        if k == "pages":
            m = re.fullmatch(r"\s*(\d+)\s*[-–]\s*(\d+)\s*", v)
            ok = bool(m) and m.group(1) in first and m.group(2) in (last + first)
        elif k in ("volume", "issue"):
            raw = " ".join(pages[:3])
            ok = bool(re.search(rf"(?:vol(?:ume)?\.?|no\.?|issue|number)\s*{re.escape(v)}\b", raw, re.I)
                      or re.search(rf"\b{re.escape(loose['fields'].get('volume', '~'))}\s*\(\s*{re.escape(v)}\s*\)", raw)
                      or (k == "volume" and re.search(
                          rf"{re.escape(rec['fields'].get('publicationTitle') or loose['fields'].get('publicationTitle', '~'))}"
                          rf",?\s+(?:vol\.?\s*)?{re.escape(v)}\b", raw, re.I)))
        elif len(_squash(v)) >= 4:
            ok = _squash(v) in first
        if ok:
            rec["fields"][k] = loose["fields"].pop(k)
            loose["where"][k] = "confirmed in the text"
    return rec, loose


def _result(rec, loose, source, hint=None):
    """The four fields with their status."""
    who = [c for c in rec["creators"] if c.get("type", "author") == "author"] or \
          [c for c in rec["creators"] if c.get("type") == "editor"]
    out = {}
    title = rec["fields"].get("title", "")
    out["title"] = dict(value=title, status=f"confirmed ({loose['where'].get('title', source)})" if title else "not found")
    names = " and ".join(_name(c) for c in who)
    out["author"] = dict(value=names, status=f"confirmed ({', '.join(c['page'] for c in who)})" if names else "not found")
    ft = footer(rec)
    out["footer"] = dict(value=ft, status="from confirmed fields" if ft else "not found")
    cit = cmos(rec) if (title and (names or rec["fields"].get("publisher"))) else ""
    out["citation"] = dict(value=cit, status="CMOS 18 from confirmed fields" if cit else "not found")
    years = [t for t in loose["to_check"] if re.search(r"\byear|several years|originalDate", t)
             and rec.get("item_type") != "journalArticle"]
    for k in ("footer", "citation"):
        if out[k]["value"] and years:
            out[k]["status"] += "; check the year: " + years[0][:90]
    # values a lookup gave that the text did not confirm: shown, marked, not filled in
    unverified = {k: v for k, v in loose["fields"].items()}
    for c in loose["creators"]:
        unverified.setdefault("creators", []).append(_name(c))
    for k in FIELDS:
        if out[k]["status"] == "not found" and k == "title" and unverified.get("title"):
            out[k]["suggestion"] = unverified["title"]
    return dict(fields=out, record=rec, not_verified=unverified, to_check=loose["to_check"], source=source,
                zotero=hint)


# -- Markdown ---------------------------------------------------------------------------------

def front_matter(text):
    """The YAML front matter of a Markdown text as a dict ({} if none or not readable)."""
    m = re.match(r"﻿?---\s*\n(.*?)\n(?:---|\.\.\.)\s*(?:\n|$)", text, re.S)
    if not m:
        return {}
    try:
        import yaml
        data = yaml.safe_load(m.group(1))
        if isinstance(data, dict):
            return data
    except Exception:          # no PyYAML, or a value YAML refuses ("Delhi: Manohar" in a citation)
        pass
    return _plain_front_matter(m.group(1))


def _plain_front_matter(block):
    """``key: value`` lines (the value is everything after the first colon), and ``- item``
    lists under a bare ``key:``; quotes around a value are dropped."""
    data, key = {}, None
    for line in block.splitlines():
        item = re.match(r"\s+-\s+(.*)$|-\s+(.*)$", line)
        if item and key and isinstance(data.get(key), list):
            data[key].append((item.group(1) or item.group(2)).strip().strip("\"'"))
            continue
        kv = re.match(r"([A-Za-z][\w-]*)\s*:\s*(.*)$", line)
        if kv:
            key, value = kv.group(1).lower(), kv.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif value.startswith("[") and value.endswith("]"):          # a flow list: [], [A, B]
                value = [v.strip().strip("\"'") for v in value[1:-1].split(",") if v.strip()]
            data[key] = value if value else []
    return {k: v for k, v in data.items() if v not in ([], "")}


def _fm_record(fm):
    """Front matter keys (title, author(s), editor(s), publisher, date/year, book/container, journal,
    volume, issue, pages, doi, isbn, citation, footer) -> a plain record."""
    get = lambda *ks: next((str(fm[k]).strip() for k in ks if fm.get(k) not in (None, "")), "")
    f = {k: v for k, v in dict(title=get("title"), publisher=get("publisher"), date=get("year", "date")[:4],
                                bookTitle=get("book", "booktitle", "container"), publicationTitle=get("journal"),
                                volume=get("volume"), issue=get("issue"), pages=get("pages"),
                                DOI=get("doi"), ISBN=get("isbn")).items() if v}
    creators = []
    for key, kind in (("author", "author"), ("authors", "author"), ("editor", "editor"), ("editors", "editor")):
        v = fm.get(key)
        for name in ([v] if isinstance(v, str) else v or []):
            if isinstance(name, str):
                name = name.strip()
                if "," in name:
                    last, first = (x.strip() for x in name.split(",", 1))
                else:
                    first, _, last = name.rpartition(" ")
                creators.append(dict(first=first, last=last, type=kind, page="front matter"))
    kind = "journalArticle" if f.get("publicationTitle") else "bookSection" if f.get("bookTitle") else "book"
    return dict(item_type=kind, fields=f, creators=creators)


def _text_pdf(text, path):
    """The Markdown's opening and end as a plain PDF, so meta-draft can check values against it."""
    doc = pymupdf.open()
    chunks = [text[i:i + 2500] for i in range(0, min(len(text), 50000), 2500)]
    if len(text) > 50000:
        chunks += [text[-7500:][i:i + 2500] for i in range(0, 7500, 2500)]
    font = pymupdf.Font(fontfile=str(Path(__file__).parent / "typeset" / "fonts" / "LiberationSerif-Regular.ttf"))
    for c in chunks or [" "]:
        page = doc.new_page(width=595, height=842)
        tw = pymupdf.TextWriter(page.rect)
        tw.fill_textbox(pymupdf.Rect(20, 20, 575, 822), c, font=font, fontsize=6)
        tw.write_text(page)
    doc.save(path)


# -- Zotero (read only) -----------------------------------------------------------------------

def zotero_hint(identifiers):
    """Items in Zotero with one of these DOIs/ISBNs: [{"key", "title"}]. Reads a private copy of
    zotero.sqlite (with its write-ahead log); never writes. [] when there is no Zotero."""
    zdir = Path(os.environ.get("ZOTERO_DIR", Path.home() / "Zotero"))
    src = zdir / "zotero.sqlite"
    ids = {re.sub(r"[^0-9Xx]", "", i) if not i.startswith("10.") else i.lower() for i in identifiers if i}
    if not src.is_file() or not ids:
        return []
    tmp = Path(tempfile.mkdtemp(prefix="scanocr-zotero-"))
    try:
        for suf in ("", "-wal"):
            if Path(f"{src}{suf}").exists():
                shutil.copy2(f"{src}{suf}", tmp / f"z.sqlite{suf}")
        con = sqlite3.connect(f"file:{tmp / 'z.sqlite'}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT i.key, f.fieldName, v.value, (SELECT v2.value FROM itemData d2 JOIN fields f2 ON f2.fieldID=d2.fieldID "
            "JOIN itemDataValues v2 ON v2.valueID=d2.valueID WHERE d2.itemID=i.itemID AND f2.fieldName='title') "
            "FROM items i JOIN itemData d ON d.itemID=i.itemID JOIN fields f ON f.fieldID=d.fieldID "
            "JOIN itemDataValues v ON v.valueID=d.valueID WHERE f.fieldName IN ('DOI','ISBN')").fetchall()
        con.close()
    except sqlite3.Error:
        return []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out = []
    for key, field, value, title in rows:
        vals = ({value.lower()} if field == "DOI" else
                {re.sub(r"[^0-9Xx]", "", v) for v in str(value).split()})
        if vals & ids and key not in [o["key"] for o in out]:
            out.append(dict(key=key, title=title or ""))
    return out


# -- the entry point --------------------------------------------------------------------------

def autofill(path, out_dir=None, lookup=True, log=print, stop=None):
    """Fill title, author, footer and citation for ``path`` (a .pdf or .md). Returns
    {"fields": {name: {"value", "status"[, "suggestion"]}}, "record", "not_verified", "to_check",
    "source", "zotero"} and writes it to <out_dir>/<name>.meta.json when out_dir is given.
    ``lookup=False`` sends nothing (Markdown front matter only; a PDF's draft is not made)."""
    path = Path(path)
    if not path.is_file():
        raise SystemExit(f"there is no file {path}")
    work = Path(tempfile.mkdtemp(prefix="scanocr-meta-"))
    try:
        if path.suffix.lower() in (".md", ".markdown", ".txt"):
            text = path.read_text(encoding="utf-8", errors="replace")
            fm = front_matter(text)
            if fm:
                rec = _fm_record(fm)
                res = _result(rec, dict(fields={}, creators=[], where={k: "front matter" for k in rec["fields"]},
                                        to_check=[]), "front matter")
                for k in FIELDS:                       # values given outright in the front matter win
                    if fm.get(k) and isinstance(fm[k], str) and k != "title" and k != "author":
                        res["fields"][k] = dict(value=fm[k].strip(), status="front matter")
                    elif res["fields"][k]["value"]:
                        st = res["fields"][k]["status"].replace("confirmed", "front matter")
                        res["fields"][k]["status"] = st.replace("front matter (front matter)", "front matter")
                res["zotero"] = zotero_hint([rec["fields"].get("DOI"), rec["fields"].get("ISBN")])
                return _save(res, path, out_dir)
            ids = [m.group(1) for m in ISBN_RE.finditer(text[:60000])] + [m.group(1) for m in DOI_RE.finditer(text[:60000])]
            if not ids or not lookup:
                res = _empty(path, "no front matter and no ISBN/DOI in the text" if not ids else
                             "lookup off (--offline): nothing was sent")
                return _save(res, path, out_dir)
            src = work / "text.pdf"
            _text_pdf(text, src)
        else:
            if not lookup:
                return _save(_empty(path, "lookup off (--offline): nothing was sent"), path, out_dir)
            src = path
            with pymupdf.open(path) as d:
                if sum(len(p.get_text().split()) for p in list(d)[:20]) < 30:
                    return _save(_empty(path, "the PDF has no text layer: OCR it first (scanocr ocr)"), path, out_dir)
        draft_file = work / "draft.json"
        code, lines = run_ingest(["meta-draft", src, "--out", draft_file], log, stop)
        if code != 0 or not draft_file.is_file():
            raise SystemExit("ingest.py meta-draft failed: " + " / ".join(lines[-3:]))
        draft = json.loads(draft_file.read_text(encoding="utf-8"))
        rec, loose = _from_draft(draft)
        with pymupdf.open(src) as d:
            texts = [pg.get_text() for pg in d]
        rec, loose = confirm_loose(rec, loose, texts)
        source = draft.get("lookup") if isinstance(draft.get("lookup"), str) else draft["lookup"].get("source", "lookup")
        res = _result(rec, loose, source)
        res["zotero"] = zotero_hint([rec["fields"].get("DOI"), rec["fields"].get("ISBN")])
        return _save(res, path, out_dir)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _empty(path, why):
    return dict(fields={k: dict(value="", status="not found") for k in FIELDS}, record=None, not_verified={},
                to_check=[why], source="none", zotero=[])


def _save(res, path, out_dir):
    res["file"] = str(path)
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        res["saved"] = str(out / f"{path.stem}.meta.json")
        Path(res["saved"]).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res

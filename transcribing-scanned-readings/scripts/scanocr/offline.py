"""The offline steps, done by the user's ``ingest.py`` (path in the settings) in a subprocess:

    ocr(scan.pdf, out.pdf)   ``ingest.py ocr`` (Indra OCR + Tesseract, fused; keeps IAST diacritics)
                             then ``ingest.py ocr-build``: a copy of the scan with an invisible text layer

Nothing goes over the network. Every file is written to the output's folder (the job folder
beside it); ingest.py also keeps its per-page OCR cache (~/.cache/ingest-ocr), so a re-run of
the same pages costs nothing. See ~/.config/zotero-mcp/OCR_ENGINE_DECISION.md for the engine.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pymupdf

from . import settings


class Stopped(Exception):
    """The run was stopped (``stop`` was set); what is done so far is kept."""


# ingest.py's bad_page(): the page-level checks behind "pages to look at"
CHECKS = (('words', lambda q: q['words'] < 15, 'fewer than 15 words'),
          ('agree', lambda q: q['agree'] < 0.80, 'engines agree on < 80%'),
          ('mean_conf', lambda q: q['mean_conf'] < 0.85, 'mean confidence < 0.85'),
          ('uncovered_ink', lambda q: q['uncovered_ink'] > 0.12, 'ink with no text > 12%'),
          ('dict_ratio', lambda q: q.get('dict_ratio') is not None and q['dict_ratio'] < 0.80,
           'dictionary words < 80%'))


def ingest_has_json():
    """Does this ingest.py take --json (and scantailor --work/--rm-work)? Added 2026-12-15; a copy not
    yet synced (Windows) does not, and is driven the old way, by reading its lines."""
    try:
        return 'print("RESULT "' in Path(settings.ingest_command()[-1]).read_text(encoding='utf-8', errors='replace')
    except (OSError, SystemExit):
        return False


def ingest_result(lines):
    """The summary ingest.py --json ends with (a dict), or None."""
    for line in reversed(lines):
        if line.startswith('RESULT '):
            try:
                return json.loads(line[7:])
            except ValueError:
                return None
    return None


def page_problems(q):
    """Why a page of quality.json fails the checks ([] when it passes)."""
    if isinstance(q.get('problems'), list) and 'flagged_page' in q:    # ingest.py's own reasons (2026-12-15 on)
        return list(q['problems'])
    if 'flagged_page' in q and not q['flagged_page']:           # ingest.py says so itself (newer versions)
        return []
    out = []
    for key, test, why in CHECKS:
        try:
            if test(q):
                out.append(why)
        except (KeyError, TypeError):
            pass
    return out


def parse_pages(spec, n):
    """0-based page numbers for a spec like '1-3,7' (1-based); all pages if no spec."""
    if not spec or not str(spec).strip():
        return list(range(n))
    out = set()
    for part in str(spec).split(','):
        m = re.fullmatch(r'\s*(\d+)\s*(?:[-–]\s*(\d+))?\s*', part)
        a, b = (int(m.group(1)), int(m.group(2) or m.group(1))) if m else (0, 0)
        if not m or a < 1 or b < a:
            raise SystemExit(f'Pages: "{part.strip()}" is not a page or a range. Write them like 1-3,7.')
        out.update(range(a - 1, min(b, n)))
    if not out:
        raise SystemExit(f'Pages: "{spec.strip()}" is past the end: the scan has {n} pages.')
    return sorted(out)


def run_ingest(args, log=print, stop=None, cwd=None):
    """Run ``ingest.py ARGS``; its output lines go to ``log``. Returns (exit code, all lines).
    ``stop`` (a threading.Event) ends the run: Stopped is raised."""
    data = settings.load()
    cmd = settings.ingest_command(data) + [str(a) for a in args]
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
    cpus = os.environ.get('SCANOCR_CPUS') or data.get('ingest_cpus')
    if cpus:                    # ingest.py runs os.cpu_count() workers; Python 3.13+ reads this
        env['PYTHON_CPU_COUNT'] = str(cpus)
    mem = os.environ.get('SCANOCR_MEMORY_MAX') or data.get('ingest_memory_max')
    if mem and sys.platform.startswith('linux') and shutil.which('systemd-run'):
        # a memory cap for the whole run (ScanTailor and Indra in parallel can fill the RAM)
        cmd = ['systemd-run', '--user', '--scope', '--quiet', '-p', f'MemoryMax={mem}', '-p', 'MemorySwapMax=0', '--'] + cmd
    kw = {}
    if sys.platform == 'win32':
        kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding='utf-8', errors='replace', env=env, cwd=cwd, bufsize=1, **kw)
    except OSError as exc:
        raise SystemExit(f'Could not start {cmd[0]} for ingest.py: {exc}. Set "ingest_python" in the settings.')
    lines = []
    import threading
    done = threading.Event()

    def watch():
        while not done.wait(0.3):
            if stop is not None and stop.is_set():
                proc.terminate()
                return
    if stop is not None:
        threading.Thread(target=watch, daemon=True).start()
    try:
        for line in proc.stdout:
            line = line.rstrip('\n')
            lines.append(line)
            log(line)
        code = proc.wait()
    finally:
        done.set()
    if stop is not None and stop.is_set():
        raise Stopped()
    return code, lines


def _scan_digest(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def job_dir_for(out):
    out = Path(out)
    return out.with_name(out.stem + '_ocrjob')


def ocr(src, out=None, pages=None, force=False, review='pages', lang=None, engine='auto', fixes=None,
        dry_run=False, log=print, stop=None, job=None):
    """OCR ``src`` offline into ``out`` (default <src>_ocr.pdf) and ``out``.txt, with a job folder
    beside ``out`` (page images, hOCR, quality.json, report.json). Returns the report (a dict):
    status ('done', 'skipped' when the PDF already has a good text layer, 'dry-run'), per-page
    quality figures, the pages the checks flag (with the page image to open) and timings."""
    t0 = time.time()
    src = Path(src).resolve()
    out = Path(out).resolve() if out else src.with_name(src.stem + '_ocr.pdf')
    if out == src:
        raise SystemExit('The output must be a different file from the input.')
    if out.suffix.lower() != '.pdf':
        raise SystemExit(f"The OCR'd copy is a PDF: give it a name ending .pdf, not {out.name}.")
    try:
        doc = pymupdf.open(src)
    except Exception as e:
        raise SystemExit(f'{src.name} could not be opened as a PDF: {e}')
    n = len(doc)
    chosen = parse_pages(pages, n)
    job = Path(job).resolve() if job else job_dir_for(out)
    report = dict(src=str(src), out=str(out), job=str(job), pages_in_scan=n, pages=[p + 1 for p in chosen],
                  engine=engine, review=review, ingest=settings.ingest_command()[-1])
    args = []
    if force:
        args.append('--force')
    if review:
        args += ['--review', review]
    if engine:
        args += ['--engine', engine]
    if lang:
        args += ['--lang', lang]
    json_out = ingest_has_json()
    if json_out:
        args.append('--json')
    if dry_run:
        report.update(status='dry-run', commands=[
            ['ocr', '<job>/input.pdf' if len(chosen) < n else str(src), str(job), *args],
            ['ocr-build', str(job), str(out)] + (['--fixes', str(fixes)] if fixes else [])])
        log(f'Dry run: {len(chosen)} of {n} pages would be read offline by {report["ingest"]}; '
            f'job folder {job}; nothing was run.')
        return report
    job.mkdir(parents=True, exist_ok=True)
    # the job folder is reused only for the same scan and pages; ingest.py's page cache makes a re-run cheap
    mark = {'sha256': _scan_digest(src), 'pages': report['pages']}
    mark_file = job / 'scan.json'
    try:
        if json.loads(mark_file.read_text(encoding='utf-8')) != mark:
            log('The job folder holds another scan (or other pages): starting it again.')
            for sub in ('img', 'hocr', 'hocr-tess', 'indra', 'review', 'textpdf'):
                shutil.rmtree(job / sub, ignore_errors=True)
            for f in ('quality.json', 'meta.json', 'report.json'):
                (job / f).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
    mark_file.write_text(json.dumps(mark), encoding='utf-8')
    inp = src
    if len(chosen) < n:
        inp = job / 'input.pdf'
        part = pymupdf.open()
        for p in chosen:
            part.insert_pdf(doc, from_page=p, to_page=p)
        part.save(inp, garbage=3, deflate=True)
        log(f'pages {pages}: {len(chosen)} of {n} pages copied to {inp.name}')
    doc.close()
    log(f'OCR (offline: Indra + Tesseract via {Path(report["ingest"]).name}) ...')
    code, lines = run_ingest(['ocr', inp, job, *args], log, stop)
    t_ocr = time.time() - t0
    if code != 0:
        raise SystemExit(f'ingest.py ocr failed (exit {code}): ' + ' / '.join(lines[-3:]))
    summary = ingest_result(lines) or {}
    if summary.get('status') == 'skipped' or any(l.startswith('SKIPPED:') for l in lines):
        report.update(status='skipped', seconds=round(time.time() - t0, 1),
                      message='The PDF already has a reliable text layer; use force to OCR it anyway.')
        return report
    build = ['ocr-build', job, out] + (['--fixes', fixes] if fixes else []) + (['--json'] if json_out else [])
    code, blines = run_ingest(build, log, stop)
    if code != 0:
        raise SystemExit(f'ingest.py ocr-build failed (exit {code}): ' + ' / '.join(blines[-3:]))
    quality = []
    try:
        quality = json.loads((job / 'quality.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        log('No quality.json (engine fell back to Tesseract only): no per-page figures.')
    imgs = sorted((job / 'img').glob('p-*.png'))
    per_page, flagged = [], []
    for i, q in enumerate(quality):
        why = page_problems(q)
        row = dict(q, scan_page=chosen[i] + 1 if i < len(chosen) else None, problems=why,
                   image=str(imgs[i]) if i < len(imgs) else None)
        per_page.append(row)
        if why:
            flagged.append(row)
    # the text, page by page, for a quick look (and for Claude)
    with pymupdf.open(out) as made:
        mapping = printed_pages(made, [p + 1 for p in chosen])
        texts = [f'=== page {chosen[i] + 1}'
                 + (f' (printed {printed_label(mapping[i])})' if printed_label(mapping[i]) else '')
                 + f' ===\n{pg.get_text().replace(chr(0xa0), " ")}' for i, pg in enumerate(made)]
    report['printed_pages'] = mapping
    out.with_suffix('.txt').write_text('\n'.join(texts), encoding='utf-8')
    review_words = 0
    try:
        review_words = len(json.loads((job / 'review' / 'review.json').read_text(encoding='utf-8')))
    except (OSError, ValueError):
        pass
    secs = time.time() - t0
    report.update(status='done', txt=str(out.with_suffix('.txt')), quality=per_page,
                  flagged=[r['page'] for r in flagged], flagged_images=[r['image'] for r in flagged],
                  review_words=review_words, review_dir=str(job / 'review'),
                  seconds=round(secs, 1), seconds_ocr=round(t_ocr, 1),
                  seconds_per_page=round(secs / max(len(chosen), 1), 2))
    (job / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    log(f'Saved {out} and {out.with_suffix(".txt").name}; '
        + (f'pages to look at: {", ".join(str(r["scan_page"]) for r in flagged)}' if flagged
           else 'no page failed the checks') + f' ({secs:.0f} s)')
    return report


# -- printed page numbers ----------------------------------------------------------------------

NUM_STRIP = '[]()<>{}—–-.,:;·•*|' + "'\"‘’“”"


def _number_candidates(words, width, height, x0, x1):
    """Page numbers that could be printed on this page (or half of a spread): a number at the
    start or end of the top line, or a short last line (so a footnote's number is not taken)."""
    from .transcribe.text import number_value
    ws = [w for w in words if x0 <= (w[0] + w[2]) / 2 < x1 and w[4].strip()]
    if not ws:
        return []
    lines = {}
    for w in ws:
        lines.setdefault((w[5], w[6]), []).append(w)
    rows = sorted(lines.values(), key=lambda l: min(w[1] for w in l))
    out = []
    top, bottom = rows[0], rows[-1]
    if max(w[3] for w in top) < 0.15 * height:
        top = sorted(top, key=lambda w: w[0])
        out += [top[0], top[-1]] if len(top) > 1 else top
    if min(w[1] for w in bottom) > 0.85 * height and len(bottom) <= 3 and bottom is not rows[0]:
        out += bottom
    found = []
    for w in out:
        label = w[4].strip(NUM_STRIP)
        v = number_value(label)
        if v and v[0] < 2000:
            found.append((label, v))
    return found


def printed_pages(pdf, scan_pages=None):
    """The printed page number(s) of each page of an OCR'd PDF: read from the running head or
    foot where the text layer shows one that fits the numbers around it, counted on from its
    neighbours where it does not. A two-page spread (wider than tall) gets two numbers.
    Returns [{scan_page, printed: [label or None], read: [True where it was read]}]."""
    from .transcribe.text import page_labels
    doc = pymupdf.open(pdf) if not isinstance(pdf, pymupdf.Document) else pdf
    slots, owner = [], []                   # one slot per printed page
    for i, page in enumerate(doc):
        w, h = page.rect.width, page.rect.height
        words = page.get_text("words")
        halves = [(0, w / 2), (w / 2, w)] if w > 1.2 * h else [(0, w)]
        for x0, x1 in halves:
            slots.append(_number_candidates(words, w, h, x0, x1))
            owner.append(i)
    chosen = [None] * len(slots)
    for i, cands in enumerate(slots):
        best, best_support = None, 0
        for label, (v, style) in cands:
            support = sum(1 for j, other in enumerate(slots) if j != i
                          for _, (v2, s2) in other if s2 == style and v2 - v == j - i)
            if support > best_support:
                best, best_support = label, support
        if best is None and len(slots) == 1 and cands:
            best = cands[0][0]
        chosen[i] = best
    labels = page_labels([c or "" for c in chosen])
    out = []
    for i in range(len(doc)):
        mine = [k for k, o in enumerate(owner) if o == i]
        out.append(dict(scan_page=(scan_pages[i] if scan_pages else i + 1),
                        printed=[labels[k] for k in mine], read=[chosen[k] is not None for k in mine]))
    return out


def printed_label(row):
    """'47', '46-47' or '' for one row of printed_pages."""
    got = [p for p in row["printed"] if p]
    return "-".join(got) if len(got) == len(row["printed"]) else (got[0] if got else "")


def quality_table(report):
    """The per-page figures as text lines (for the log and the command line)."""
    rows = [f'{"page":>4} {"words":>5} {"agree":>5} {"dict":>5} {"conf":>5} {"ink":>5} {"recov":>5}  problems']
    for q in report.get('quality', []):
        d = q.get('dict_ratio')
        rows.append(f'{q.get("scan_page") or q["page"]:>4} {q["words"]:>5} {q["agree"]:>5.2f} '
                    f'{"-" if d is None else f"{d:.2f}":>5} {q["mean_conf"]:>5.2f} {q["uncovered_ink"]:>5.2f} '
                    f'{q.get("recovered", 0):>5}  {"; ".join(q["problems"]) or "ok"}')
    return rows


IAST = set('āīūṛṝḷṣśṭḍṇṅñḥṃĀĪŪṚṢŚṬḌṆḤṂ')


def quality_score(quality):
    """One number per run for comparing settings (higher is better), from quality.json: the mean
    over pages of (engine agreement + dictionary share + confidence) / 3, less the share of ink
    with no text. With the parts, the words read and pages flagged."""
    if not quality:
        return None
    parts = []
    for q in quality:
        d = q.get('dict_ratio')
        d = q['agree'] if d is None else d
        parts.append((q['agree'] + d + q['mean_conf']) / 3 - q['uncovered_ink'])
    mean = lambda k: round(sum((q.get(k) or 0) for q in quality) / len(quality), 3)
    return dict(score=round(sum(parts) / len(parts), 3), agree=mean('agree'), dict=mean('dict_ratio'),
                conf=mean('mean_conf'), ink=mean('uncovered_ink'), words=sum(q['words'] for q in quality),
                flagged=sum(bool(page_problems(q)) for q in quality))


# -- scan cleanup (ScanTailor through ingest.py) -------------------------------------------

# Built-in presets for ``ingest.py scantailor``; the user's own are in the settings ("clean_presets").
# Chosen from the 2026-12 tests (docs/clean-presets.md): one setting changed at a time on 4 bad scans.
CLEAN_PRESETS = {
    'default':          dict(distortion='rotation'),
    # spreads here were only 1.04-1.19x as wide as tall: the 1.25 default split none of them
    'spread':           dict(distortion='rotation', spread_ratio=1.0, threshold=50),
    # warp straightens curled phone-photo lines (score 0.65 -> 0.95, 1870 -> 2455 words read)
    'phone-photo':      dict(distortion='warp'),
    'low-res':          dict(distortion='warp', threshold=50),
    # greyscale keeps faint dot-below and macron marks: +47 / -13 diacritic words vs black and white
    'diacritics-heavy': dict(distortion='rotation', grayscale=True),
}
CLEAN_KEYS = ('distortion', 'threshold', 'grayscale', 'pad', 'spread_ratio', 'crops')


def clean_presets(data=None):
    data = settings.load() if data is None else data
    own = data.get('clean_presets') if isinstance(data.get('clean_presets'), dict) else {}
    return {**CLEAN_PRESETS, **{k: v for k, v in own.items() if isinstance(v, dict)}}


def clean_args(opts):
    """ingest.py scantailor flags for a dict of options (unknown keys are refused)."""
    bad = set(opts) - set(CLEAN_KEYS)
    if bad:
        raise SystemExit(f'Unknown clean option(s): {", ".join(sorted(bad))}. Known: {", ".join(CLEAN_KEYS)}')
    args = []
    if opts.get('distortion'):
        if opts['distortion'] not in ('rotation', 'perspective', 'warp'):
            raise SystemExit('distortion is rotation, perspective or warp')
        args += ['--distortion', opts['distortion']]
    if opts.get('threshold'):
        args += ['--threshold', int(opts['threshold'])]
    if opts.get('grayscale'):
        args.append('--grayscale')
    if opts.get('pad') is not None:
        args += ['--pad', float(opts['pad'])]
    if opts.get('spread_ratio') is not None:
        args += ['--spread-ratio', float(opts['spread_ratio'])]
    if opts.get('crops'):
        args += ['--crops', str(opts['crops'])]
    return [str(a) for a in args]


def contact_sheet(pdf, png, cols=3, width=420, title=None):
    """All pages of ``pdf`` side by side in one PNG (for comparing settings by eye)."""
    doc = pymupdf.open(pdf)
    thumbs = []
    for page in doc:
        zoom = width / page.rect.width
        thumbs.append(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY))
    if not thumbs:
        raise SystemExit(f'{pdf} has no pages')
    head = 30 if title else 0
    cell_h = max(t.height for t in thumbs)
    rows = (len(thumbs) + cols - 1) // cols
    sheet = pymupdf.open()
    pg = sheet.new_page(width=cols * (width + 10) + 10, height=head + rows * (cell_h + 10) + 10)
    if title:
        pg.insert_text((10, 20), title, fontsize=12)
    for i, t in enumerate(thumbs):
        x, y = 10 + (i % cols) * (width + 10), head + 10 + (i // cols) * (cell_h + 10)
        pg.insert_image(pymupdf.Rect(x, y, x + t.width, y + t.height), pixmap=t)
        pg.draw_rect(pymupdf.Rect(x, y, x + t.width, y + t.height), color=(0.6, 0.6, 0.6), width=0.5)
    pg.get_pixmap(dpi=72).save(png)
    return Path(png)


def clean(src, out=None, preset='default', overrides=None, dry_run=False, log=print, stop=None, keep_work=False,
          sheet=True, pages=None, ocr_after=False):
    """Clean a raw scan with ScanTailor (``ingest.py scantailor``): split spreads, deskew, dewarp,
    crop, black and white or grey. Writes ``out`` (default <src>_clean.pdf) and a contact sheet
    beside it; ``pages`` (e.g. '1-6') cleans only those; ``ocr_after`` also OCRs the result
    (<out>_ocr.pdf) and adds its quality.json figures and a score. Returns the report (dict)."""
    t0 = time.time()
    src = Path(src).resolve()
    out = Path(out).resolve() if out else src.with_name(src.stem + '_clean.pdf')
    if out == src:
        raise SystemExit('The output must be a different file from the input.')
    presets = clean_presets()
    if preset not in presets:
        raise SystemExit(f'No clean preset {preset!r}. Presets: {", ".join(presets)}')
    opts = {**presets[preset], **(overrides or {})}
    args = clean_args(opts)
    try:
        doc = pymupdf.open(src)
    except Exception as e:
        raise SystemExit(f'{src.name} could not be opened as a PDF: {e}')
    chosen = parse_pages(pages, len(doc))
    n = len(chosen)
    inp = src if n == len(doc) else out.with_name(out.stem + '_input.pdf')
    report = dict(src=str(src), out=str(out), preset=preset, options=opts, pages_in=n, pages=[p + 1 for p in chosen],
                  command=['scantailor', str(inp), str(out), *args])
    if dry_run:
        report['status'] = 'dry-run'
        log(f'Dry run: ingest.py scantailor {" ".join(args)} on {n} pages; nothing was run.')
        return report
    out.parent.mkdir(parents=True, exist_ok=True)
    if inp != src:
        part = pymupdf.open()
        for p in chosen:
            part.insert_pdf(doc, from_page=p, to_page=p)
        part.save(inp, garbage=3, deflate=True)
    doc.close()
    try:
        extra = []
        if ingest_has_json():         # its temporary folder beside the output, not in ~/Books/Work
            extra = ['--work', str(out.parent), '--json'] + ([] if keep_work else ['--rm-work'])
        code, lines = run_ingest(['scantailor', inp, out, *args, *extra], log, stop)
    finally:
        if inp != src:
            inp.unlink(missing_ok=True)
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        raise SystemExit(f'ingest.py scantailor failed (exit {code}): ' + ' / '.join(lines[-3:]))
    summary = ingest_result(lines)
    work = None
    if summary and summary.get('work'):
        work = Path(summary['work'])
    elif summary:
        report['work_removed'] = 'by ingest.py (--rm-work)'
    for line in lines:
        m = re.search(r'Work files: (\S+?) \(delete when done\)', line)
        if m:
            work = Path(m.group(1))
    # ingest.py leaves its temporary page images in ~/Books/Work/st-XXXX; this run's own folder is removed
    if work and not keep_work and work.name.startswith('st-') and work.is_dir():
        shutil.rmtree(work, ignore_errors=True)
        report['work_removed'] = str(work)
    elif work:
        report['work'] = str(work)
    report['pages_out'] = len(pymupdf.open(out))
    split = [l for l in lines if l.startswith('split ')]
    report['spreads_split'] = (summary['spreads_split'] if summary and 'spreads_split' in summary else
                               int(re.search(r'split (\d+)', split[0]).group(1)) if split else 0)
    if sheet:
        report['sheet'] = str(contact_sheet(out, out.with_name(out.stem + '_sheet.png'),
                                            title=f'{src.name} - {preset} {" ".join(args)}'))
    report['seconds_clean'] = round(time.time() - t0, 1)
    if ocr_after:
        r = ocr(out, out.with_name(out.stem + '_ocr.pdf'), force=True, review='none', log=log, stop=stop)
        report['ocr'] = {k: r.get(k) for k in ('out', 'txt', 'flagged', 'seconds_per_page', 'quality')}
        report['score'] = quality_score(r.get('quality', []))
    secs = time.time() - t0
    report.update(status='done', seconds=round(secs, 1), seconds_per_page=round(secs / max(n, 1), 2),
                  size_mb=round(out.stat().st_size / 1e6, 2))
    out.with_name(out.stem + '_report.json').write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                                         encoding='utf-8')
    log(f'Saved {out} ({report["pages_out"]} pages from {n}, {secs:.0f} s)')
    return report

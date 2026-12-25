#!/usr/bin/env python3
"""Red-team review of a run's output before it is exported to the repository.

The daily run writes to the working database; a coordinating session exports it
here. This script compares the exported dump with the committed record and applies
the review rules the maintainers use (see MAINTAINING.md):

  BLOCKING (exit 1; do not export until fixed in the database or by hand):
    - a stage or progress change without an independent review dated the run day
    - a field present in the committed record that the new record drops
    - a source on a lead-only host (encyclopedia, newsletter, advocacy group, aggregator)
      unless its title marks it as a hosted copy of an official document
    - a timeline event or court_status URL that is not in the record's sources
    - a dash (em or en) or a personal identifier in public text
    - a model or tool name in public text (review.model is provenance and is allowed)
    - anything import_dump.py skips or validate.py --strict rejects once the dump, with its
      repairs, is imported into a temporary copy of data/ (records, meta and run logs)
    - a history entry of the committed record that is gone or reworded: history is append-only
  FIXABLE (exit 2 without --fix; fixed in place with --fix, then exit 0; while anything is
  blocking, --fix writes nothing, so a blocked dump stays as it was exported):
    - a changed record with no history note dated the run day (a note is composed from
      the run log's own change note for that record)
    - a no-action record whose earlier review.source_checks are missing: they document the
      systematic check its confidence rests on, so they are put back beside the new ones
    - an est_completion.window outside the format: a span of years becomes its later year, a
      reordered half or quarter is put in order, text that is open-ended or names no year
      becomes "unknown", and the basis keeps the wording as entered
  INFORMATIONAL (printed, never affects the exit status):
    - records, other than no-action ones, whose earlier source checks a new review replaced
    - an earlier source check of a no-action record that a new reading of the same page replaced
    - a confidence raised by a review that did not list the earlier checks
    - sources or timeline entries of the committed record that the new one drops or rewords
    - query URLs in red-team evidence or source checks with unencoded brackets
    - confidence label moves, so the digest can list them

Usage:
  python3 scripts/review_run.py DUMP_DIR --date YYYY-MM-DD [--fix] [--json OUT]

DUMP_DIR has the layout the export produces: items/*.json, runs/*.json, meta/*.json.
The committed record is read from data/ next to this script. Nothing is written to
data/ by this script; --fix edits the dump so that import_dump.py carries the fix.
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote_plus, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")

PUBLIC_EXCLUDE = {"review", "history", "redteam"}
MINOR = {"history", "related_ids", "updated_at", "last_checked"}
DASHES = ("—", "–")
MODEL_WORDS = ("Claude", "Opus", "Sonnet", "Fable", "Muse ", "ChatGPT", "Perplexity")
# Retrieval-method wording (owner decision 2026-10-28): public text says what was read and where
# (host, kind of copy, date), never how (tools, browsers, proxies, tool errors). Narrow phrases only,
# so records about browsers, proxy voting or tunnels are not caught.
METHOD_RE = re.compile(
    r"\b(browser retrieval|owner browser|in a browser|automated fetch\w*|automated access|fetch tools?|"
    r"page fetch tool|research tools?|refuses? (?:automated|fetch)\w*|refused fetch\w*|blocked to automated|"
    r"client[_ ]error|proxy (?:refused|error|returned)|tunnel failure)\b",
    re.I,
)
# Hosts that are leads, never sources (owner decision 2026-10-23). Research institutions,
# think tanks, trade press and law firms are not on this list on purpose.
LEAD_HOSTS = (
    "wikipedia.org", "substack.com", "ballotpedia.org", "citizen.org", "aclu.org", "acludc.org",
    "aclu-nh.org", "acluva.org", "riaclu.org",
    "democracyforward.org", "lawyerscommittee.org", "nwlc.org", "naacpldf.org", "splcenter.org",
    "afge.org", "aflcio.org", "afscme.org", "nteu.org", "youthlaw.org", "immpolicytracking.org",
    "fwd.us", "edgi.org", "nrdc.org", "sierraclub.org", "earthjustice.org", "heritage.org",
    "americanprogress.org", "fedtools.com", "mondaq.com", "lexblog.com", "jdsupra.com",
    "nga.org", "nafsa.org", "acenet.edu", "naicu.edu", "aera.net", "afsa.org", "csba.org",
)
# Opens the history note of every repair made here, so that a repair is never taken for the run's own note.
REPAIR_NOTE = "Repair at export: "
COPY_RE = re.compile(r"copy hosted|copy posted|hosted copy|copy of|\(copy|filed copy", re.I)


def load_dir(path: str) -> dict[str, dict]:
    out = {}
    for f in glob.glob(os.path.join(path, "*.json")):
        with open(f, encoding="utf-8") as fh:
            out[os.path.basename(f)[:-5]] = json.load(fh)
    return out


def forbidden_words() -> list[str]:
    words = []
    env = os.environ.get("TRACKER_FORBIDDEN_WORDS", "")
    words += [w.strip() for w in env.split(",") if w.strip()]
    priv = os.path.join(ROOT, ".private", "forbidden_words.txt")
    if os.path.exists(priv):
        with open(priv, encoding="utf-8") as fh:
            words += [l.strip() for l in fh if l.strip() and not l.startswith("#")]
    return words


def public_text(rec: dict) -> str:
    return json.dumps({k: v for k, v in rec.items() if k not in PUBLIC_EXCLUDE}, ensure_ascii=False)


def host(u: str) -> str:
    return urlparse(u).netloc.lower().removeprefix("www.")


def window_pattern() -> re.Pattern[str]:
    with open(os.path.join(DATA, "schema", "item.schema.json"), encoding="utf-8") as fh:
        return re.compile(json.load(fh)["properties"]["est_completion"]["properties"]["window"]["pattern"])


def nearest_window(w: str, stage: str | None, allowed: re.Pattern[str]) -> str:
    """The allowed window closest to what the run wrote. A span of years gives its later year;
    text that is open-ended or names no year gives "unknown"."""
    w = re.sub("[\u2010-\u2015\u2212]", "-", w).strip().rstrip(".").lower()
    if allowed.match(w):
        return w
    if stage == "completed":
        return "done"
    if w.startswith("unlikely"):
        return "unlikely this term"
    m = re.fullmatch(r"(\d{4})[ -]?([qh][1-4])", w)
    if m:
        return f"{m[1]}-{m[2].upper()}"
    m = re.fullmatch(r"([qh][1-4])[ -]?(\d{4})", w)
    if m:
        return f"{m[2]}-{m[1].upper()}"
    m = re.fullmatch(r"(\d\d)(\d\d)[-/](\d\d)", w)
    if m and int(m[3]) > max(12, int(m[2])):  # 2027-28 is a span; 2027-12 is a month
        return m[1] + m[3]
    years = re.findall(r"\b20\d\d\b", w)
    if not years or re.search(r"\b(later|after|beyond|least|earliest|earlier than|sooner than|not before|onwards?|since|from(?!.*\b(to|through|until)\b))\b|\+|http", w):
        return "unknown"
    return max(years)


def source_checks(rec: dict) -> list:
    return (rec.get("review") or {}).get("source_checks") or []


def lost_checks(old: dict, new: dict) -> list:
    """Committed checks the new record no longer holds. A page read again replaces the older
    reading, so a URL with as many checks as before has lost none; a URL with fewer has lost the
    ones that are not there word for word (several searches can share one URL). A query URL may be
    re-encoded, so URLs are compared decoded."""
    def key(c: dict) -> str:
        return unquote_plus(str(c.get("url") or ""))
    before, after = (collections.Counter(map(key, source_checks(r))) for r in (old, new))
    kept = {(key(c), c.get("note")) for c in source_checks(new)}
    return [c for c in source_checks(old) if after[key(c)] < before[key(c)] and (key(c), c.get("note")) not in kept]


def repair(old: dict | None, new: dict, allowed: re.Pattern[str]) -> list[tuple[str, str]]:
    """Apply the mechanical repairs to new; return (finding, history note) for each."""
    done = []
    if old and old.get("stage") == new.get("stage") == "not_started":
        lost = lost_checks(old, new)
        if lost:
            new["review"] = {**(new.get("review") or {}), "source_checks": lost + source_checks(new)}
            done.append((f"{len(lost)} earlier source checks missing from a no-action record",
                         f"{len(lost)} earlier source checks from the documented systematic check, missing from "
                         "the new review, were put back."))
    est = new.get("est_completion")
    if isinstance(est, dict) and isinstance(est.get("window"), str) and isinstance(est.get("basis"), str) \
            and est["basis"].strip() and not allowed.match(est["window"]):
        entered = re.sub("[\u2013\u2014]", " to ", est["window"]).strip()
        entered = "text with a link" if "http" in entered else entered or "blank"
        window = nearest_window(est["window"], new.get("stage"), allowed)
        new["est_completion"] = {**est, "window": window, "basis": f"{est['basis']} (Window entered as: {entered}.)"}
        done.append((f"est_completion.window '{entered}' is outside the format, nearest is '{window}'",
                     f"the estimated completion window was put in the record's format, {window} (entered as: {entered})."))
    return done


def staged_problems(items: dict, runs: dict, meta: dict, words: list[str]) -> list[str]:
    """Import the dump into a temporary copy of the repository's data and validate the result the way
    CI does. Returns what the import skipped and what the validator rejected."""
    try:
        import jsonschema  # type: ignore  # noqa: F401
    except ImportError:
        return ["the JSON Schema cannot be checked: run python3 -m pip install jsonschema, then this again"]
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(DATA, os.path.join(tmp, "repo", "data"))
        shutil.copytree(os.path.join(ROOT, "scripts"), os.path.join(tmp, "repo", "scripts"))
        for kind, docs in (("items", items), ("runs", runs), ("meta", meta)):
            os.makedirs(os.path.join(tmp, "dump", kind))
            for k, doc in docs.items():
                write_json(os.path.join(tmp, "dump", kind, f"{k}.json"), doc)
        env = {**os.environ, "TRACKER_FORBIDDEN_WORDS": ",".join(words)}

        def script(name: str, *argv: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, os.path.join(tmp, "repo", "scripts", name), *argv],
                                  capture_output=True, text=True, env=env)
        done = script("import_dump.py", os.path.join(tmp, "dump"))
        problems = [f"{line} (import_dump.py)" for line in done.stderr.splitlines()]
        if done.returncode:
            return problems[-1:] or ["the dump could not be imported (import_dump.py)"]
        done = script("validate.py", "--strict")
        found = [line.split(" ", 1)[1] for line in done.stdout.splitlines() if line.startswith(("ERROR ", "WARN "))]
        if done.returncode and not found:
            found = ["stopped before it finished: " + (done.stderr.strip().splitlines() or ["no message"])[-1]]
        return problems + [f"{line} (validate.py)" for line in found]


def write_json(path: str, doc: dict) -> None:
    """Write beside the file, then replace it, so an interrupted write never leaves half a file."""
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(path + ".tmp", path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dump")
    ap.add_argument("--date", required=True)
    ap.add_argument("--fix", action="store_true")
    ap.add_argument("--json")
    args = ap.parse_args()

    new_items = load_dir(os.path.join(args.dump, "items"))
    runs = load_dir(os.path.join(args.dump, "runs"))
    meta = load_dir(os.path.join(args.dump, "meta"))
    old_items = {}
    for k in new_items:
        p = os.path.join(DATA, "items", f"{k}.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                old_items[k] = json.load(fh)
    run_notes: dict[str, str] = {}
    for r in runs.values():
        for c in r.get("changes") or []:
            run_notes.setdefault(c.get("id", ""), c.get("note", ""))

    blocking: list[str] = []
    fixable: list[str] = []
    info: list[str] = []
    fixed: list[str] = []
    words = forbidden_words()
    stage_changes = []
    label_moves = []
    changed = 0

    allowed_window = window_pattern()
    replaced: list[str] = []
    repaired: set[str] = set()

    def check(k: str, n: dict) -> None:
        nonlocal changed, blocking, fixable, fixed
        o = old_items.get(k)
        has_note = any(h.get("date") == args.date and not str(h.get("note")).startswith(REPAIR_NOTE)
                       for h in n.get("history") or [] if isinstance(h, dict))
        # Everything below judges the repaired record, so one pass shows what is left after --fix.
        repairs = repair(o, n, allowed_window)
        if repairs and args.fix:
            n.setdefault("history", []).extend(
                {"date": args.date, "note": f"{REPAIR_NOTE}{note} The repair changes neither stage nor confidence."}
                for _, note in repairs)
            n["updated_at"] = args.date
            repaired.add(k)
            fixed += [f"{k}: {what}" for what, _ in repairs]
        else:
            fixable += [f"{k}: {what}" for what, _ in repairs]
        if o and lost_checks(o, n):
            replaced.append(f"{k} ({n.get('stage')})")
        elif o and repairs and (n.get("confidence") or 0) > (o.get("confidence") or 0) and n.get("stage") == "not_started":
            info.append(f"{k}: confidence {o.get('confidence')} -> {n.get('confidence')} in a review that did not list the earlier checks")
        if o and n.get("stage") == "not_started":
            reread = [c.get("url") for c in source_checks(o) if c not in source_checks(n)]
            if reread:
                info.append(f"{k}: {len(reread)} earlier source checks replaced by a new reading of the same page: {', '.join(map(str, reread))}")
        pub = public_text(n)
        for d in DASHES:
            if d in pub:
                blocking.append(f"{k}: dash in public text")
                break
        if words and re.search(r"\b(" + "|".join(re.escape(w.lower()) for w in words) + r")\b", pub, re.I):
            # same matcher as validate.py: whole words, any case ("adjusting" is not a hit)
            blocking.append(f"{k}: personal identifier in public text")
        m = METHOD_RE.search(pub)
        if m:
            blocking.append(f"{k}: retrieval-method wording in public text ('{m.group(0)}')")
        for w in MODEL_WORDS:
            if re.search(r"\b" + re.escape(w.strip()) + r"\b", pub):
                blocking.append(f"{k}: model or tool name '{w.strip()}' in public text")
        src_urls = {s.get("url") for s in n.get("sources") or []}
        for s in n.get("sources") or []:
            h = host(s.get("url") or "")
            if any(h == lh or h.endswith("." + lh) for lh in LEAD_HOSTS) and not COPY_RE.search(
                (s.get("title") or "") + " " + (s.get("publisher") or "")
            ):
                blocking.append(f"{k}: source on lead-only host {h}: {s.get('title','')[:60]}")
        for t in n.get("timeline") or []:
            if t.get("url") and t["url"] not in src_urls:
                blocking.append(f"{k}: event {t.get('date')} cites a URL not in sources")
        cs = n.get("court_status")
        if isinstance(cs, dict) and cs.get("url") and cs["url"] not in src_urls:
            blocking.append(f"{k}: court_status cites a URL not in sources")
        for coll, entries in (("redteam.evidence", (n.get("redteam") or {}).get("evidence") or []),
                              ("review.source_checks", (n.get("review") or {}).get("source_checks") or [])):
            for e in entries:
                u = e.get("url") if isinstance(e, dict) else None
                if isinstance(u, str):
                    if any(ch in u for ch in ' "'):
                        blocking.append(f"{k}: {coll} URL has a space or quote")
                    elif any(ch in u for ch in "[]"):
                        info.append(f"{k}: {coll} URL has unencoded brackets")
        if o is None:
            info.append(f"{k}: new record")
            rv = (n.get("review") or {}).get("reviewed_at")
            if rv != args.date:
                blocking.append(f"{k}: new record without a review dated {args.date}")
            return
        if json.dumps(o, sort_keys=True) == json.dumps(n, sort_keys=True):
            return
        changed += 1
        lost = [f for f in o if f not in n]
        if lost:
            blocking.append(f"{k}: fields lost {lost}")
        kept, gone = list(n.get("history") or []), []
        for e in o.get("history") or []:
            if e in kept:
                kept.remove(e)
            else:
                gone.append(str(e.get("date")))
        if gone:
            blocking.append(f"{k}: committed history entries gone or reworded, copy them back from data/items: {', '.join(gone)}")
        dropped = {f: len([e for e in o.get(f) or [] if e not in (n.get(f) or [])]) for f in ("sources", "timeline")}
        if any(dropped.values()):
            info.append(f"{k}: no longer lists " + ", ".join(f"{c} {f}" for f, c in dropped.items() if c) + " entries of the committed record")
        diff = {f for f in set(o) | set(n) if o.get(f) != n.get(f)}
        rv = (n.get("review") or {}).get("reviewed_at")
        if o.get("stage") != n.get("stage") or o.get("progress") != n.get("progress"):
            stage_changes.append((k, o.get("stage"), o.get("progress"), n.get("stage"), n.get("progress"), n.get("confidence")))
            if rv != args.date:
                blocking.append(f"{k}: stage or progress changed without a review dated {args.date}")
        if o.get("confidence_label") != n.get("confidence_label"):
            label_moves.append((k, o.get("confidence_label"), n.get("confidence_label"), o.get("confidence"), n.get("confidence")))
        substantive = diff - MINOR - {"significance"}
        if substantive and not has_note:
            if args.fix:
                note = run_notes.get(k) or "Checked by the daily run with no new action found; public fields updated."
                note = note.replace("Watch item: ", "Watch item check: ").rstrip(".") + ". No change of stage or confidence." if o.get("stage") == n.get("stage") else note
                if any(d in note for d in DASHES) or "http" in note:
                    blocking.append(f"{k}: cannot compose a history note from the run log (dash or URL)")
                else:
                    n.setdefault("history", []).append({"date": args.date, "note": note})
                    n["updated_at"] = args.date
                    repaired.add(k)
                    fixed.append(f"{k}: history note added from the run log")
            else:
                fixable.append(f"{k}: changed fields {sorted(substantive)} without a history note dated {args.date}")

    for k in sorted(new_items):
        try:
            check(k, new_items[k])
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            # One malformed record must not hide the findings on the others.
            blocking.append(f"{k}: malformed record, its checks could not finish ({type(e).__name__}: {e})")
    blocking += staged_problems(new_items, runs, meta, words)

    for rid, r in runs.items():
        rtext = json.dumps(r, ensure_ascii=False)
        if any(d in rtext for d in DASHES):
            blocking.append(f"runs/{rid}: dash")
        for w in words:
            if w and w in rtext:
                blocking.append(f"runs/{rid}: personal identifier")
        for w in MODEL_WORDS:
            if re.search(r"\b" + re.escape(w.strip()) + r"\b", rtext):
                blocking.append(f"runs/{rid}: model or tool name in the run log")
        listed = {c.get("id") for c in r.get("changes") or []}
        missing = [k for k, n in new_items.items() if k in old_items and k not in listed
                   and (set(old_items[k]) | set(n)) and any(old_items[k].get(f) != n.get(f) for f in set(old_items[k]) | set(n) if f not in MINOR | {"significance", "uncertainties"})]
        if missing and r.get("kind") == "daily":
            info.append(f"runs/{rid}: changed records not listed in changes: {sorted(missing)}")

    if replaced:
        info.append(f"earlier source checks replaced by a new review on {len(replaced)} records: {', '.join(replaced)}")

    if blocking:
        fixable, fixed = fixable + fixed, []
    for k in repaired if fixed else ():
        write_json(os.path.join(args.dump, "items", f"{k}.json"), new_items[k])

    report = {
        "date": args.date, "records_in_dump": len(new_items), "changed": changed,
        "stage_changes": stage_changes, "confidence_label_moves": label_moves,
        "blocking": blocking, "fixable": fixable, "fixed": fixed, "info": info,
        "runs": sorted(runs),
    }
    print(f"review {args.date}: {len(new_items)} records in dump, {changed} changed, "
          f"{len(stage_changes)} stage changes, {len(label_moves)} confidence label moves")
    for s in stage_changes:
        print(f"  STAGE {s[0]}: {s[1]}/{s[2]} -> {s[3]}/{s[4]} (confidence {s[5]})")
    for m in label_moves:
        print(f"  LABEL {m[0]}: {m[1]} -> {m[2]} ({m[3]} -> {m[4]})")
    for b in blocking:
        print(f"  BLOCKING {b}")
    for f in fixable:
        print(f"  FIXABLE {f}")
    if blocking and fixable and args.fix:
        print("  Nothing was written: clear the BLOCKING lines, then run --fix again.")
    for f in fixed:
        print(f"  FIXED {f}")
    if fixed:
        print("  The FIXED lines are dump corrections: list them in the digest.")
    for i in info:
        print(f"  INFO {i}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    if blocking:
        return 1
    if fixable:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

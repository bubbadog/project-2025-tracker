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
    - committed history that is gone, reworded or in another order: history is append-only
    - a record, run log or run-log change that is not a JSON object
  FIXABLE (exit 2 without --fix; fixed in place with --fix, then exit 0; while anything is
  blocking, --fix writes nothing, so a blocked dump stays as it was exported):
    - a changed record with no history note dated the run day (a note is composed from
      the run log's own change note for that record)
    - a no-action record whose earlier review.source_checks are missing: they document the
      systematic check its confidence rests on, so they are put back beside the new ones
    - an est_completion.window outside the format: a plain date or span becomes its (later) end
      in the format, any other wording becomes "unknown", and the basis keeps what was entered
  INFORMATIONAL (printed, never affects the exit status):
    - records, other than no-action ones, that no longer hold an earlier source check
    - records on which a new reading of a page took the place of an earlier check of it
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
from urllib.parse import quote, urlparse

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
    for f in sorted(glob.glob(os.path.join(path, "*.json"))):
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


def names_identifier(words: list[str], text: str) -> bool:
    """The matcher validate.py uses: whole words, any case ("adjusting" is not a hit)."""
    return bool(words and re.search(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", text, re.I))


def without(entries: list, found: list) -> list:
    """The entries that found does not hold, counted: of two equal entries, one can be missing."""
    left, out = list(found), []
    for e in entries:
        if e in left:
            left.remove(e)
        else:
            out.append(e)
    return out


def public_text(rec: dict) -> str:
    return json.dumps({k: v for k, v in rec.items() if k not in PUBLIC_EXCLUDE}, ensure_ascii=False)


def host(u: str) -> str:
    return urlparse(u).netloc.lower().removeprefix("www.")


def window_pattern() -> re.Pattern[str]:
    with open(os.path.join(DATA, "schema", "item.schema.json"), encoding="utf-8") as fh:
        return re.compile(json.load(fh)["properties"]["est_completion"]["properties"]["window"]["pattern"])


MONTHS = "jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sept?(ember)?|oct(ober)?|nov(ember)?|dec(ember)?"
DATE_FORMS = (  # the forms a window may be entered in; anything else is not guessed at
    r"(?P<y>\d{4})[ -]?(?P<part>[qh][1-4])", r"(?P<part>[qh][1-4])[ -]?(?P<y>\d{4})",
    r"(?P<y>\d{4})-(0[1-9]|1[0-2])", rf"((early|mid|late|{MONTHS})[ -])?(?P<y>\d{{4}})")


def nearest_window(w: str, stage: str | None, allowed: re.Pattern[str]) -> str:
    """The allowed window for what the run wrote: a plain date gives its year, with the quarter or
    half if it has one, and a span gives its later end. Any other wording gives "unknown"."""
    def one(text: str) -> tuple[int, int, str] | None:
        m = next(filter(None, (re.fullmatch(form, text) for form in DATE_FORMS)), None)
        if not m:
            return None
        part = (m.groupdict().get("part") or "").upper()
        last_month = int(part[1]) * (3 if part[0] == "Q" else 6) if part else 12
        return (int(m["y"]), last_month, f"{m['y']}-{part}" if part else m["y"])

    w = re.sub("[\u2010-\u2015\u2212]", "-", w).strip().rstrip(".").lower()
    if stage == "completed":
        found = "done"
    elif w.startswith("unlikely"):
        found = "unlikely this term"
    elif m := re.fullmatch(r"(\d\d)(\d\d)[-/](\d\d)", w):  # 2027-28 is a span; 2027-12 is a month
        found = m[1] + m[3] if int(m[3]) > max(12, int(m[2])) else m[1] + m[2]
    elif single := one(w):
        found = single[2]
    else:
        text = re.sub(r"^between (.+) and ", r"\1 to ", w).removeprefix("from ")
        cuts = [(one(text[:m.start()]), one(text[m.end():])) for m in re.finditer(r" (?:to|through) | ?[-/] ?", text)]
        found = next((end[2] for start, end in cuts if start and end and start[:2] <= end[:2]), "unknown")
    return found if allowed.match(found) else "unknown"


def source_checks(rec: dict) -> list:
    return (rec.get("review") or {}).get("source_checks") or []


def missing_checks(old: dict, new: dict) -> tuple[list, list]:
    """Earlier checks the new record does not hold word for word, as (lost, reread). Checks are
    counted, so one of two equal checks can be missing. On a page with at least as many new checks as
    missing ones, the new readings took their place (reread); on any other page they are lost."""
    def page(c: dict) -> str:  # encodes raw characters only, so two different addresses never look the same
        return re.sub("%[0-9a-fA-F]{2}", lambda m: m[0].upper(), quote(str(c.get("url") or ""), safe="!#$%&'()*+,/:;=?@~"))

    def text(c: dict) -> str:
        return json.dumps({**c, "url": page(c)}, sort_keys=True)
    left = collections.Counter(map(text, source_checks(new)))
    missing = []
    for c in source_checks(old):
        if left[text(c)]:
            left[text(c)] -= 1
        else:
            missing.append(c)
    added = collections.Counter(page(json.loads(t)) for t in left.elements())
    gone = collections.Counter(map(page, missing))
    lost = [c for c in missing if added[page(c)] < gone[page(c)]]
    return lost, [c for c in missing if c not in lost]


def repair(new: dict, lost: list, allowed: re.Pattern[str]) -> list[tuple[str, str]]:
    """Apply the mechanical repairs to new; return (finding, history note) for each."""
    done = []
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
            # What was skipped, and the line that says why it stopped; not the traceback between them.
            return [line for line in problems[:-1] if "; skipped" in line] + (
                problems[-1:] or ["the dump could not be imported (import_dump.py)"])
        done = script("validate.py", "--strict")
        found = [line.split(" ", 1)[1] for line in done.stdout.splitlines() if line.startswith(("ERROR ", "WARN "))]
        if done.returncode and not found:
            found = ["stopped before it finished: " + (done.stderr.strip().splitlines() or ["no message"])[-1]]
        return problems + [f"{line} (validate.py)" for line in found]


def write_json(path: str, doc: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)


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
    blocking: list[str] = []
    for kind, docs in (("items", new_items), ("runs", runs)):  # meta/chapters is a list
        for k in [k for k, doc in docs.items() if not isinstance(doc, dict)]:
            blocking.append(f"{kind}/{k}: not a JSON object, nothing in it was checked")
            del docs[k]
    changes: dict[str, list[dict]] = {}
    for rid, r in runs.items():
        entries = r.get("changes") or []
        changes[rid] = [c for c in entries if isinstance(c, dict)] if isinstance(entries, list) else []
        if not isinstance(entries, list) or len(changes[rid]) != len(entries):
            blocking.append(f"runs/{rid}: changes must be a list of objects")
    run_notes: dict[str, str] = {}  # when two run logs note the same record, the later run's note counts
    for rid in sorted(runs, key=lambda rid: (str(runs[rid].get("date")), rid)):
        run_notes.update({str(c.get("id")): str(c["note"]) for c in changes[rid] if c.get("note")})

    fixable: list[str] = []
    info: list[str] = []
    fixed: list[str] = []
    words = forbidden_words()
    stage_changes = []
    label_moves = []
    changed = 0

    allowed_window = window_pattern()
    replaced: list[str] = []
    reread: list[str] = []
    repaired: set[str] = set()

    def check(k: str, n: dict) -> None:
        nonlocal changed, blocking, fixable, fixed
        o = old_items.get(k)
        has_note = any(h.get("date") == args.date and not str(h.get("note")).startswith(REPAIR_NOTE)
                       for h in n.get("history") or [] if isinstance(h, dict))
        # Everything below judges the repaired record, so one pass shows what is left after --fix.
        lost_checks, reread_checks = missing_checks(o, n) if o else ([], [])
        no_action = bool(o) and o.get("stage") == n.get("stage") == "not_started"
        repairs = repair(n, lost_checks if no_action else [], allowed_window)
        if repairs and args.fix:
            n.setdefault("history", []).extend(
                {"date": args.date, "note": f"{REPAIR_NOTE}{note} The repair changes neither stage nor confidence."}
                for _, note in repairs)
            n["updated_at"] = args.date
            repaired.add(k)
            fixed += [f"{k}: {what}" for what, _ in repairs]
        else:
            fixable += [f"{k}: {what}" for what, _ in repairs]
        if lost_checks and not no_action:
            replaced.append(f"{k} ({n.get('stage')})")
        if reread_checks:
            reread.append(f"{k} ({len(reread_checks)})")
        if lost_checks and no_action and (n.get("confidence") or 0) > (o.get("confidence") or 0):
            info.append(f"{k}: confidence {o.get('confidence')} -> {n.get('confidence')} in a review that did not list the earlier checks")
        pub = public_text(n)
        for d in DASHES:
            if d in pub:
                blocking.append(f"{k}: dash in public text")
                break
        if names_identifier(words, pub):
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
        past, history = o.get("history") or [], n.get("history") or []
        gone = without(past, history)
        if gone:
            blocking.append(f"{k}: committed history entries gone or reworded, copy them back from data/items: "
                            + ", ".join(str(e.get("date")) for e in gone))
        elif history[:len(past)] != past:
            blocking.append(f"{k}: committed history is in another order, put it back as in data/items with new entries after it")
        dropped = {f: len(without(o.get(f) or [], n.get(f) or [])) for f in ("sources", "timeline")}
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
            note = run_notes.get(k) or f"Fields updated without a note in the run log: {', '.join(sorted(substantive))}."
            note = note.replace("Watch item: ", "Watch item check: ")
            if all(o.get(f) == n.get(f) for f in ("stage", "progress", "confidence")):
                note = note.rstrip(".") + ". No change of stage or confidence."
            if any(d in note for d in DASHES) or "http" in note:
                blocking.append(f"{k}: cannot compose a history note from the run log (dash or URL)")
            elif any(h.get("note") == note for h in without(history, past)):
                pass  # an earlier --fix, perhaps run on another day, already added it
            elif args.fix:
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
        if names_identifier(words, rtext):
            blocking.append(f"runs/{rid}: personal identifier")
        for w in MODEL_WORDS:
            if re.search(r"\b" + re.escape(w.strip()) + r"\b", rtext):
                blocking.append(f"runs/{rid}: model or tool name in the run log")
        listed = {str(c.get("id")) for c in changes[rid]}
        missing = [k for k, n in new_items.items() if k in old_items and k not in listed
                   and (set(old_items[k]) | set(n)) and any(old_items[k].get(f) != n.get(f) for f in set(old_items[k]) | set(n) if f not in MINOR | {"significance", "uncertainties"})]
        if missing and r.get("kind") == "daily":
            info.append(f"runs/{rid}: changed records not listed in changes: {sorted(missing)}")

    if replaced:
        info.append(f"earlier source checks no longer listed on {len(replaced)} records: {', '.join(replaced)}")
    if reread:
        info.append(f"earlier source checks replaced by a new reading of the same page on {len(reread)} records: {', '.join(reread)}")

    if blocking:
        fixable, fixed = fixable + fixed, []
    # Every file is written in full beside its original before the first one is replaced. A run stopped
    # between two replacements leaves whole files, and the next --fix finishes the rest.
    paths = {k: os.path.join(args.dump, "items", f"{k}.json") for k in (sorted(repaired) if fixed else ())}
    for k, path in paths.items():
        write_json(path + ".tmp", new_items[k])
    for path in paths.values():
        os.replace(path + ".tmp", path)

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

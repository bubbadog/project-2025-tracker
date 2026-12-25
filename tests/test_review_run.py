"""Tests for the review gate (scripts/review_run.py). Run: python3 -m unittest discover -s tests

The gate runs in a temporary repository that holds the real scripts and schema and two made-up
records, so no change to the published data can break a test. Needs jsonschema, as the gate does.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATE = "2026-12-25"
API = "https://www.federalregister.gov/api/v1/documents.json?conditions[term]=example"
NOTE = {"date": DATE, "note": "Freshness check; no change."}


def record(i, other):
    return {
        "id": i, "chapter": i[1:3], "agency": "Example Agency", "title": "Example recommendation", "proposal": "A paraphrase.",
        "pages": [1], "position": "for", "mechanism": "agency_action", "requires_congress": "no", "stage": "not_started",
        "progress": 0, "match": "direct", "status_summary": "No action was found.", "timeline": [], "remaining": [],
        "blockers": [], "est_completion": {"window": "2027", "basis": "Inference: no date is set."},
        "sources": [{"title": f"Page {n}", "url": f"https://www.example.gov/{n}", "publisher": "Example Agency",
                     "date": "2026-10-19", "kind": "primary"} for n in (1, 2)],
        "uncertainties": "None known.", "confidence": 64, "confidence_label": "medium", "confidence_reason": "Systematic check.",
        "review": {"reviewer": "independent AI reviewer", "model": "none", "reviewed_at": "2026-10-19", "mandate_check": "verified",
                   "mandate_note": "Accurate.", "flags": [], "source_checks": [
                       {"url": u, "result": "supports", "note": f"Check {n}, nothing found."} for n, u in enumerate(
                           (API, "https://www.example.gov/1", "https://www.example.gov/1", "https://www.example.gov/2", "https://www.example.gov/3"))]},
        "related_ids": [other], "tracked": True, "layer": 3, "updated_at": "2026-10-19", "last_checked": "2026-10-19",
        "history": [{"date": "2026-10-18", "note": "Added."}, {"date": "2026-10-19", "note": "Systematic check done."}],
    }


def checks(rec):
    return rec["review"]["source_checks"]


class Gate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo, self.dump = os.path.join(tmp.name, "repo"), os.path.join(tmp.name, "dump")
        shutil.copytree(os.path.join(ROOT, "scripts"), os.path.join(self.repo, "scripts"))
        shutil.copytree(os.path.join(ROOT, "data", "schema"), os.path.join(self.repo, "data", "schema"))
        for d in (os.path.join(self.repo, "data"), self.dump):
            for kind in ("items", "runs", "meta"):
                os.makedirs(os.path.join(d, kind))
        self.state(self.repo + "/data", 2)
        self.old = record("c01-01", "c01-02")
        for rec in (self.old, record("c01-02", "c01-01")):
            self.write(os.path.join(self.repo, "data", "items"), rec)
        self.new = copy.deepcopy(self.old)
        self.new["history"].append(NOTE)

    def state(self, folder, total, **counts):
        with open(os.path.join(folder, "meta", "state.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "state", "as_of": DATE, "total": total, "counts": counts or {"not_started": total}}, fh)

    def items_on_disk(self):
        folder = os.path.join(self.dump, "items")
        out = {}
        for name in sorted(os.listdir(folder)):
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                out[name] = fh.read()
        return out

    def write(self, folder, rec):
        with open(os.path.join(folder, rec["id"] + ".json"), "w", encoding="utf-8") as fh:
            json.dump(rec, fh)

    def gate(self, *flags, **env):
        r = subprocess.run([sys.executable, os.path.join(self.repo, "scripts", "review_run.py"), self.dump, "--date", DATE, *flags],
                           capture_output=True, text=True, env={**os.environ, **env})
        self.assertEqual(r.stderr, "")
        return r.returncode, r.stdout

    def run_gate(self, *flags):
        self.write(os.path.join(self.dump, "items"), self.new)
        return self.gate(*flags)

    def fixed(self):
        """Gate, --fix, gate again: the three exit codes must be 2, 0, 0. Returns the saved record."""
        first, fix, again = self.run_gate(), self.gate("--fix"), self.gate()
        self.assertEqual((first[0], fix[0], again[0]), (2, 0, 0), first[1] + fix[1] + again[1])
        with open(os.path.join(self.dump, "items", "c01-01.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_clean_change_passes(self):
        self.new["uncertainties"] = "Checked again."
        code, out = self.run_gate()
        self.assertEqual(code, 0, out)

    def test_replaced_checks_are_put_back_beside_the_new_one(self):
        today = {"url": "https://www.example.gov/new", "result": "supports", "note": "Read today."}
        self.new["review"]["source_checks"] = [today]
        saved = self.fixed()
        self.assertEqual(checks(saved), checks(self.old) + [today])
        self.assertEqual(saved["history"][-2], NOTE)
        self.assertTrue(saved["history"][-1]["note"].startswith("Repair at export: 5 earlier source checks"))
        self.assertEqual(saved["updated_at"], DATE)

    def test_one_lost_check_is_caught_though_four_are_left(self):
        del checks(self.new)[4]
        self.assertCountEqual(checks(self.fixed()), checks(self.old))

    def test_one_of_two_checks_on_the_same_page_is_not_lost_silently(self):
        del checks(self.new)[2]
        self.assertCountEqual(checks(self.fixed()), checks(self.old))

    def test_a_newer_reading_or_a_reencoded_url_is_not_a_loss(self):
        checks(self.new)[3]["note"] = "Read again today."
        checks(self.new)[0]["url"] = API.replace("[", "%5B").replace("]", "%5D")
        code, out = self.run_gate()
        self.assertEqual(code, 0, out)
        self.assertIn("c01-01: 2 earlier source checks replaced by a new reading of the same page: " + API, out)

    def test_checks_restated_after_a_stage_change_are_left_alone(self):
        self.new.update(stage="proposed", progress=5, timeline=[
            {"date": "2026-12-01", "event": "Proposed.", "kind": "primary", "source": "Example Agency", "url": "https://www.example.gov/1"}])
        self.new["review"].update(reviewed_at=DATE, source_checks=checks(self.new)[:1])
        self.state(self.dump, 2, not_started=1, proposed=1)
        code, out = self.run_gate()
        self.assertEqual(code, 0, out)
        self.assertIn("replaced by a new review on 1 records: c01-01 (proposed)", out)

    def test_a_confidence_raised_without_the_earlier_checks_is_reported(self):
        self.new["confidence"] = 70
        self.new["review"]["source_checks"] = []
        self.assertIn("c01-01: confidence 64 -> 70", self.run_gate("--fix")[1])

    def test_window_repairs(self):
        for bad, good in {"2027-2028": "2028", "2027\u20132029": "2029", "2027/2028": "2028", "2027-28": "2028", "H1 2028": "2028-H1",
                          "2028 q3": "2028-Q3", "2027-Q3 to 2028-Q1": "2028", "December 2027": "2027", "2027-12": "2027",
                          "2027 or later": "unknown", "no earlier than 2028": "unknown", "2027+": "unknown",
                          "since 2025": "unknown", "from 2027 on": "unknown", "from 2027 to 2028": "2028", "someday": "unknown", "Unknown": "unknown", "": "unknown",
                          "unlikely": "unlikely this term", "2028 per https://www.example.gov/a": "unknown"}.items():
            with self.subTest(bad):
                self.new["est_completion"]["window"] = bad
                est = self.fixed()["est_completion"]
                self.assertEqual(est["window"], good)
                self.assertTrue(est["basis"].startswith("Inference: no date is set. (Window entered as: "), est["basis"])

    def test_window_of_a_completed_record_is_done(self):
        for rec in (self.old, self.new):
            rec.update(stage="completed", progress=100, timeline=[
                {"date": "2026-12-01", "event": "Done.", "kind": "primary", "source": "Example Agency", "url": "https://www.example.gov/1"}])
        self.write(os.path.join(self.repo, "data", "items"), self.old)
        self.state(self.repo + "/data", 2, not_started=1, completed=1)
        self.new["est_completion"]["window"] = "done 2026-12-01"
        self.assertEqual(self.fixed()["est_completion"]["window"], "done")

    def test_the_schema_blocks_what_no_repair_covers(self):
        self.new["est_completion"] = {"window": "2027-2028", "basis": 7}
        code, out = self.run_gate("--fix")
        self.assertEqual(code, 1, out)
        self.assertIn("schema: est_completion", out)

    def test_validator_errors_and_warnings_block(self):
        self.new.update(confidence=75, mechanism="magic")
        code, out = self.run_gate("--fix")
        self.assertEqual(code, 1)
        self.assertIn("may not exceed confidence 70", out)
        self.assertIn("mechanism 'magic'", out)

    def test_a_one_sided_cross_reference_blocks(self):
        self.new["related_ids"] = []
        code, out = self.run_gate()
        self.assertEqual(code, 1)
        self.assertIn("not mirrored on c01-01", out)

    def test_a_committed_history_entry_that_is_gone_or_reworded_blocks(self):
        reworded = [self.old["history"][0], {"date": "2026-10-19", "note": "Systematic check redone."}, NOTE]
        twice = self.old["history"] + [self.old["history"][1]]
        self.write(os.path.join(self.repo, "data", "items"), {**self.old, "history": twice})
        self.new["history"] = twice + [NOTE]
        self.assertEqual(self.run_gate()[0], 0)
        for history in ([NOTE], [self.old["history"][0], NOTE], reworded, self.old["history"] + [NOTE]):
            with self.subTest(history):
                self.new["history"] = history
                code, out = self.run_gate("--fix")
                self.assertEqual(code, 1)
                self.assertIn("history entries gone or reworded", out)

    def test_a_dropped_source_is_reported(self):
        del self.new["sources"][0]
        code, out = self.run_gate()
        self.assertEqual(code, 0, out)
        self.assertIn("no longer lists 1 sources", out)

    def test_wrong_counts_in_meta_block(self):
        self.state(self.dump, 7)
        code, out = self.run_gate()
        self.assertEqual(code, 1)
        self.assertIn("meta/state.total is 7 but 2 records are counted", out)

    def test_a_faulty_run_log_blocks(self):
        for run, message in (({"id": "x", "date": "soon"}, "runs/x.json"),
                             ({"id": "x", "date": DATE, "changes": [{"id": "c99-01"}]}, "unknown record c99-01")):
            with self.subTest(message):
                self.write(os.path.join(self.dump, "runs"), run)
                code, out = self.run_gate()
                self.assertEqual(code, 1)
                self.assertIn(message, out)

    def test_a_file_the_import_would_skip_blocks(self):
        self.write(os.path.join(self.dump, "items"), self.new)
        os.rename(os.path.join(self.dump, "items", "c01-01.json"), os.path.join(self.dump, "items", "c01-09.json"))
        self.new["review"]["reviewed_at"] = DATE
        code, out = self.gate()
        self.assertEqual(code, 1)
        self.assertIn("items/c01-09: id field is 'c01-01'; skipped (import_dump.py)", out)

    def test_a_passing_dump_imports_and_validates(self):
        checks(self.new).pop()
        self.new["est_completion"]["window"] = "2027-2028"
        self.fixed()
        for script in (["import_dump.py", self.dump], ["validate.py", "--strict"]):
            r = subprocess.run([sys.executable, os.path.join(self.repo, "scripts", script[0]), *script[1:]], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_fix_writes_nothing_while_anything_blocks(self):
        checks(self.new).pop()
        other = record("c01-02", "c01-01")
        other["mechanism"] = "magic"
        self.write(os.path.join(self.dump, "items"), other)
        self.write(os.path.join(self.dump, "items"), self.new)
        before = self.items_on_disk()
        code, out = self.gate("--fix")
        self.assertEqual(code, 1)
        self.assertIn("FIXABLE c01-01: 1 earlier source checks missing", out)
        self.assertIn("Nothing was written", out)
        self.assertEqual(self.items_on_disk(), before)

    def test_a_missing_schema_package_blocks(self):
        stub = os.path.join(self.repo, "stub")
        os.makedirs(stub)
        with open(os.path.join(stub, "jsonschema.py"), "w", encoding="utf-8") as fh:
            fh.write("raise ImportError('not installed')\n")
        self.write(os.path.join(self.dump, "items"), self.new)
        code, out = self.gate(PYTHONPATH=stub)
        self.assertEqual(code, 1)
        self.assertIn("pip install jsonschema", out)

    def test_missing_note_is_composed_even_when_a_repair_adds_its_own(self):
        self.new["history"].pop()
        self.new["uncertainties"] = "Checked again."
        checks(self.new).pop()
        notes = [h["note"] for h in self.fixed()["history"] if h["date"] == DATE]
        self.assertEqual(len(notes), 2, notes)

    def test_a_repair_note_never_clears_a_note_that_could_not_be_composed(self):
        self.new["history"].pop()
        self.new["uncertainties"] = "Checked again."
        checks(self.new).pop()
        self.write(os.path.join(self.dump, "runs"), {"id": DATE + "-daily", "date": DATE, "kind": "daily", "changes": [
            {"id": "c01-01", "note": "See https://www.example.gov/1"}]})
        self.assertEqual([self.run_gate("--fix")[0], self.gate("--fix")[0], self.gate()[0]][:2], [1, 1])

    def test_a_malformed_record_does_not_hide_the_others(self):
        for field, value in (("review", []), ("sources", ["x"]), ("timeline", ["x"]), ("history", "x")):
            with self.subTest(field):
                other = record("c01-02", "c01-01")
                other[field] = value
                self.write(os.path.join(self.dump, "items"), other)
                self.new["confidence"] = 75
                code, out = self.run_gate()
                self.assertEqual(code, 1)
                self.assertIn("c01-02", out)
                self.assertIn("may not exceed confidence 70", out)


if __name__ == "__main__":
    unittest.main()

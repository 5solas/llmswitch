import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from llmswitch.records import Cut, Pairs, Record, Records


class TestRecords(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "logs"
        self.records = Records(self.folder)
        self.addCleanup(self.records.close)

    def test_recent_is_newest_first_and_bounded(self):
        for number in range(505):
            self.records.add(Record(id=str(number)))
        recent = self.records.recent(1000)
        self.assertEqual((len(recent), recent[0]["id"], recent[-1]["id"]), (500, "504", "5"))
        self.assertEqual([record["id"] for record in self.records.recent(2)], ["504", "503"])

    def test_last_use_outlives_the_record(self):
        self.records.add(Record(ts=5.0, tool="omo", role="review"))
        self.records.add(Record(ts=3.0, tool="omo", role=None))  # a model named directly
        for number in range(600):
            self.records.add(Record(ts=float(number), tool="omp", role="lead"))
        self.assertEqual(self.records.last_used(), {("omo", "review"): 5.0, ("omp", "lead"): 599.0})

    def test_fields_match_the_contract(self):
        self.records.add(Record())
        self.assertEqual(
            list(self.records.recent(1)[0]),
            "ts id tool requested role model upstream_model fallback_from status error wait_ms first_ms total_ms "
            "out_tokens limit output cut input answer hangul_left skipped history_uncached canary tools".split(),
        )

    def test_daily_file(self):
        now = time.time()
        self.records.add(Record(ts=now, id="a", error="한국어"))
        self.records.add(Record(ts=now, id="b"))
        self.records.close()
        path = self.folder / time.strftime("%Y%m%d.jsonl", time.localtime(now))
        lines = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        self.assertEqual([line["id"] for line in lines], ["a", "b"])
        self.assertEqual(lines[0], self.records.recent(2)[1])

    def test_files_older_than_30_days_are_deleted(self):
        self.folder.mkdir()
        day = 86400
        now = time.time()
        names = {age: time.strftime("%Y%m%d.jsonl", time.localtime(now - age * day)) for age in (29, 30, 32, 400)}
        for name in (*names.values(), "relay.log", "notes.jsonl", "20200101.jsonl.bak"):
            (self.folder / name).write_text("{}\n")
        self.records.add(Record(ts=now))
        self.records.close()
        left = {path.name for path in self.folder.iterdir()}
        today = time.strftime("%Y%m%d.jsonl", time.localtime(now))
        self.assertEqual(left, {today, names[29], names[30], "relay.log", "notes.jsonl", "20200101.jsonl.bak"})

    def test_slow_disk_does_not_hold_up_the_caller(self):
        def slow(*args):
            time.sleep(0.5)

        with mock.patch.object(Records, "_write", slow):
            started = time.perf_counter()
            self.records.add(Record())
            self.assertLess(time.perf_counter() - started, 0.2)
            self.records.close()

    def test_unwritable_folder_is_survived(self):
        self.folder.write_text("a file in the way")
        with self.assertLogs("llmswitch", "WARNING") as logs:
            self.records.add(Record(id="a"))
            self.records.add(Record(id="b"))
            self.records.close()
        self.assertEqual(len(logs.output), 1)  # once, not for every request
        self.assertEqual(len(self.records.recent(5)), 2)

    def test_translation_trouble_outlives_the_recent_list(self):
        now = time.time()
        for rec in (
            Record(ts=now - 4000, input="failed"),  # too long ago
            Record(ts=now, input="failed", hangul_left=True),
            Record(ts=now, input="hangul-left", answer="failed"),
            Record(ts=now, input="cached", hangul_left=True),
        ):
            self.records.add(rec)
        for _ in range(600):  # more than recent() keeps
            self.records.add(Record(ts=now, input="translated"))
        self.assertEqual(self.records.translation_trouble(3600), {"failed": 1, "left": 2, "answer": 1})

    def test_cut_answers_by_model(self):
        now = time.time()
        for rec in (
            Record(ts=now - 4000, model="nemotron", cut=True, tools=True, limit=9, output=9),  # too long ago
            Record(ts=now, model="nemotron", cut=True, tools=True, limit=9, output=9),
            Record(ts=now, model="nemotron", cut=True, tools=True, limit=9, output=9),
            Record(ts=now, model="nemotron", cut=True, tools=True, limit=5, output=9),
            Record(ts=now, model="inkling", cut=True, tools=True, output=9),
            Record(ts=now, model="gemma", cut=True),  # a title or a summary, which the tool itself keeps short
            Record(ts=now, model="gemma", tools=True),
        ):
            self.records.add(rec)
        for _ in range(600):  # more than recent() keeps
            self.records.add(Record(ts=now, model="gemma"))
        self.assertEqual(
            self.records.cut_answers(3600),
            {Cut("nemotron", 9, 9): 2, Cut("nemotron", 5, 9): 1, Cut("inkling", 0, 9): 1},
        )

    def test_by_role(self):
        now = time.time()
        for ts, role in ((now, "lead"), (now - 100, "lead"), (now, None), (now - 4000, "quick")):
            self.records.add(Record(ts=ts, role=role))
        self.assertEqual(self.records.by_role(3600), {"lead": 2, "build": 0, "quick": 0, "review": 0, "compact": 0})
        for _ in range(600):  # more than recent() keeps
            self.records.add(Record(ts=now, role="build"))
        self.assertEqual(self.records.by_role(3600)["lead"], 2)
        self.assertEqual(self.records.by_role(3600)["build"], 600)


class TestPairs(unittest.TestCase):
    def test_keeps_the_newest_50_in_memory(self):
        pairs = Pairs()
        for number in range(60):
            pairs.add(tool="omo", model="nemotron", source="질문 %d" % number, english="question %d" % number)
        recent = pairs.recent(50)
        self.assertEqual(len(pairs.recent(100)), 50)
        self.assertEqual(recent[0]["english"], "question 59")
        self.assertEqual(list(recent[0]), ["ts", "tool", "model", "source", "english"])


if __name__ == "__main__":
    unittest.main()

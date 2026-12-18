"""Canon, lessons, and leases. Run from this directory: python -m unittest test_boardmem"""

import tempfile
import unittest

import ghost


SAME = "One sqlite file holds the canon and the leases."


class CanonLessonsLeases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ghost.use_state(self.tmp.name)

    def tearDown(self):
        if ghost.MEMORY is not None:
            ghost.MEMORY.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ghost.MEMORY.close()
            ghost.MEMORY = None
        self.tmp.cleanup()

    def test_accept_survives_restart_and_a_new_question(self):
        ghost.ingest("p1", SAME)
        ghost.ingest("p2", SAME)
        ready = [b for b in ghost.the_map() if b["people"] >= 2]
        self.assertEqual(len(ready), 1)
        decided = ghost.decide_band("p3", ready[0]["id"], "accepted", "Build it.")
        self.assertTrue(decided["ok"])
        ghost.board["question"] = "A completely different question"
        ghost.save()

        ghost.use_state(self.tmp.name)
        self.assertEqual(ghost.load(), 2)
        brief = ghost.build_brief()
        self.assertEqual(brief["already_binding"][0]["text"], SAME)
        self.assertIn(SAME, ghost.brief_markdown())

    def test_a_seedling_cannot_be_decided(self):
        ghost.ingest("p1", "Keep the lone claim verbatim and protected.")
        band = ghost.the_map()[0]
        self.assertTrue(band["seedling"])
        refused = ghost.decide_band("p2", band["id"], "rejected", "No.")
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["reason"], "seedling_protected")

    def test_reject_blocks_the_same_words_until_the_reason_is_new(self):
        ghost.ingest("p1", SAME)
        ghost.ingest("p2", SAME)
        band = [b for b in ghost.the_map() if b["people"] >= 2][0]
        rejected = ghost.decide_band(
            "p3", band["id"], "rejected", "A second store beside sqlite."
        )
        self.assertTrue(rejected["ok"])
        again = ghost.ingest("p1", SAME)
        self.assertEqual(again["landed"], "tried_before")
        self.assertIn("Tried before by", again["message"])
        self.assertEqual(len(ghost.IDEAS), 2)
        allowed = ghost.ingest(
            "p1", SAME, reason="Measured read latency dropped fourfold."
        )
        self.assertTrue(allowed["ok"])

    def test_one_area_one_writer_and_the_lease_expires(self):
        now = 1_000_000.0
        first = ghost.claim_area("p1", "core", now=now)
        second = ghost.claim_area("p2", "core", now=now + 10)
        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["held_by"], "p1")
        busy = ghost.build_brief(now=now + 10)["busy"]
        self.assertEqual(busy[0]["area"], "core")
        later = ghost.claim_area("p2", "core", now=now + ghost.LEASE_SECONDS + 11)
        self.assertTrue(later["ok"])

    def test_equal_bands_rank_the_stronger_record_first(self):
        low = {"people": 2, "score": 0.5, "ideas": 2, "seats": ["p1"]}
        high = {"people": 2, "score": 0.5, "ideas": 2, "seats": ["p2"]}
        ghost.ensure_memory().bump("p2", True)
        ghost.ensure_memory().bump("p2", True)
        ranked = sorted((low, high), key=ghost.rank_key)
        self.assertEqual(ranked[0]["seats"], ["p2"])


if __name__ == "__main__":
    unittest.main()

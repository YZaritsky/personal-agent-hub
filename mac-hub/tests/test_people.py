"""People facts learned in WhatsApp: kept on the Mac, guarded, and used for travel."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import people, plancheck
from mac_hub.store import Store

T0 = 1_800_000_000
CHAT = "100000007@c.us"


class PeopleTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.upsert_item("whatsapp", "wa:" + CHAT, "m1", T0, "f1", {"chat_id": CHAT, "chat_name": "Test Friend Yael",
                               "sender": "Test Friend Yael", "from_me": False, "text": "hi", "at": T0})

    def put(self, kind, value, name="Test Friend Yael", chat=CHAT):
        return people.fact_set(self.store, {}, name, kind, value, chat, T0)

    def test_a_fact_is_kept_replaced_and_read_back(self):
        self.assertEqual(self.put("address", "Sample St 12, Dugma")["status"], "saved")
        self.assertEqual(self.put("address", "Sample St 12, Dugma")["status"], "same")
        self.assertEqual(self.put("address", "Test St 3, Dugma")["status"], "saved")
        p = people.person(self.store, "test friend yael")
        self.assertEqual(p["quoted_facts"], {"address": "Test St 3, Dugma"})
        with self.store._lock:
            self.assertEqual(self.store._db.execute("SELECT before FROM chat_facts").fetchone()[0], "Sample St 12, Dugma")

    def test_a_fact_only_from_the_persons_own_words(self):
        self.assertIn("one-to-one", self.put("area", "Haifa", name="Test Friend Someone Else")["reason"])
        group = "friends@g.us"
        self.store.upsert_item("whatsapp", "wa:" + group, "g1", T0, "fg", {"chat_id": group, "chat_name": "Test Friend Yael",
                               "sender": "Test Friend Yael", "from_me": False, "text": "hi", "at": T0})
        self.assertIn("one-to-one", self.put("area", "Haifa", chat=group)["reason"])          # a group named like him
        other = "100000008@c.us"
        self.store.upsert_item("whatsapp", "wa:" + other, "o1", T0, "fo", {"chat_id": other, "chat_name": "Test Friend Yael",
                               "sender": "Test Friend Yael", "from_me": False, "text": "hi", "at": T0})
        self.assertEqual(self.put("area", "Haifa")["status"], "saved")
        self.assertIn("about him", self.put("area", "Haifa", name="me")["reason"])

    def test_a_namesake_chat_never_locks_out_or_overwrites(self):
        other = "100000008@c.us"   # a stranger who calls himself by the same name (security review 07.12)
        self.store.upsert_item("whatsapp", "wa:" + other, "o1", T0, "fo", {"chat_id": other, "chat_name": "Test Friend Yael",
                               "sender": "Test Friend Yael", "from_me": False, "text": "hi", "at": T0})
        self.assertEqual(self.put("area", "Eilat", chat=other)["status"], "saved")          # writes first
        self.assertEqual(self.put("area", "Haifa")["status"], "saved")                      # the real one is not locked out
        p = people.person(self.store, "Test Friend Yael")
        self.assertEqual((p["quoted_facts"], p["chats"]), ({}, 2))                          # ambiguous: nothing
        self.assertEqual(people.person(self.store, "Test Friend Yael", CHAT)["quoted_facts"], {"area": "Haifa"})
        self.assertEqual(people.person(self.store, "Test Friend Yael", other)["quoted_facts"], {"area": "Eilat"})
        self.assertIsNone(people.place_of(self.store, "Test Friend Yael"))                  # no guessing for travel
        self.assertEqual(people.person(self.store, "Someone Else", CHAT)["quoted_facts"], {})   # chat_id must match the name

    def test_a_namesake_with_facts_never_answers_for_a_friend_without(self):
        other = "100000008@c.us"   # the stranger saves facts, the real friend's chat has none (security review 07.12)
        self.store.upsert_item("whatsapp", "wa:" + other, "o1", T0, "fo", {"chat_id": other, "chat_name": "Test Friend Yael",
                               "sender": "Test Friend Yael", "from_me": False, "text": "hi", "at": T0})
        self.assertEqual(self.put("area", "Eilat", chat=other)["status"], "saved")
        self.assertEqual(people.person(self.store, "Test Friend Yael")["quoted_facts"], {})
        self.assertIsNone(people.place_of(self.store, "Test Friend Yael"))
        self.assertEqual(self.put("area", "Haifa")["status"], "saved")
        self.assertEqual(people.person(self.store, "Test Friend Yael", CHAT)["quoted_facts"], {"area": "Haifa"})

    def test_one_chat_of_that_name_answers(self):
        self.put("area", "Haifa")
        self.assertEqual(people.person(self.store, "test friend yael")["quoted_facts"], {"area": "Haifa"})

    def test_old_facts_move_to_their_chat(self):
        people._ready(self.store)
        with self.store._lock:
            self.store._db.execute("INSERT INTO person_facts(name_key, name, kind, value, chat_key, at) VALUES(?,?,?,?,?,?)",
                                   ("test friend yael", "Test Friend Yael", "area", "Haifa", "wa:" + CHAT, T0))
        self.store._people_ready = False
        self.assertEqual(people.person(self.store, "Test Friend Yael")["quoted_facts"], {"area": "Haifa"})

    def test_me_is_refused(self):
        self.assertIn("about him", self.put("area", "Haifa", name="me")["reason"])

    def test_guards(self):
        self.assertIn("phone", self.put("note", "his number is 054-123-4567")["reason"])
        self.assertIn("password", self.put("note", "the wifi password is x")["reason"])
        self.assertIn("Zohar", self.put("area", "Tel Aviv", name="Zohar")["reason"])
        self.assertIn("unknown chat", self.put("area", "Tel Aviv", chat="999@c.us")["reason"])
        with self.assertRaises(ValueError):
            self.put("gossip", "x")

    def test_travel_uses_a_saved_address(self):
        self.put("address", "Herzl St 12, Jerusalem")
        self.assertEqual(plancheck.area_of(self.store, {}, "Test Friend Yael"), "jerusalem")       # a known city only
        self.put("address", "Herzl 12, Some Village")
        self.assertIsNone(plancheck.area_of(self.store, {}, "Test Friend Yael"))                  # unknown: nothing leaves

    def test_nothing_from_zohars_chat(self):
        zohar = "100000003@s.whatsapp.net"
        self.store.upsert_item("whatsapp", "wa:" + zohar, "m2", T0, "f2", {"chat_id": zohar, "chat_name": "N",
                               "sender": "N", "from_me": False, "text": "hi", "at": T0})
        r = people.fact_set(self.store, {"zohar_chat_ids": [zohar]}, "N", "area", "Haifa", zohar, T0)   # her chat, even by another name
        self.assertEqual(r["status"], "refused")


if __name__ == "__main__":
    unittest.main()

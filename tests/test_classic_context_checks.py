"""Regression cases for the classic prompt checks: a word is a word (not a substring), a bare
object word is not every object, and a reference that does not belong to the row is refused.
Nothing here names a channel."""
import unittest

from whisperradar import storyboard as sb


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": [],
            "where": "kitchen counter", "objects": [], "status": "actual", "action": "does a thing"}
    base.update(kw)
    return base


def consistency(r, prompt, refs=None):
    return sb.consistency_faults([r], ["S01_01"], {1: {"prompt": prompt}}, {},
                                 [refs] if refs is not None else None)


def context(r, prompt, objects=None, refs=None):
    return sb.context_faults([r], ["S01_01"], {1: {"prompt": prompt}}, {}, objects,
                             [refs] if refs is not None else None)


class PlaceWordTests(unittest.TestCase):
    def test_counter_is_not_countersunk(self):
        f = consistency(row(where="kitchen counter"),
                        "A medium shot of a countersunk screw being driven into a fence board "
                        "in a backyard.")
        self.assertTrue(any("kitchen counter" in x for x in f), f)

    def test_generic_word_alone_does_not_show_the_place(self):
        # "counter" is in both places; only the distinctive word names which one
        f = consistency(row(where="pharmacy counter"), "A woman waits at the kitchen counter.")
        self.assertTrue(any("pharmacy counter" in x for x in f), f)

    def test_distinctive_word_shows_the_place(self):
        self.assertEqual(consistency(row(where="kitchen counter"),
                                     "Joe stands in the kitchen, a mug on the counter."), [])

    def test_plural_and_case_are_fine(self):
        self.assertEqual(consistency(row(where="Pharmacy"), "Hazel waits in the PHARMACY."), [])
        self.assertEqual(consistency(row(where="loading dock"), "Two loading docks side by side."), [])

    def test_place_of_generic_words_only_still_needs_one(self):
        self.assertTrue(consistency(row(where="back room"), "A man sits on a bench outside."))
        self.assertEqual(consistency(row(where="back room"), "A man sits in a small room."), [])

    def test_no_place_is_not_a_fault(self):
        self.assertEqual(consistency(row(where=""), "A man."), [])


KEYS = {"keys": "OBJ_DOOR_KEYS"}


def keys_faults(prompt, objects=None, listed=()):
    return context(row(objects=list(listed)), prompt, objects or KEYS)


class KeysTests(unittest.TestCase):
    def test_calculator_keys_are_not_the_door_keys(self):
        self.assertEqual(keys_faults("Close-up of a thumb pressing the calculator keys."), [])

    def test_keyboard_keys_are_not_the_door_keys(self):
        self.assertEqual(keys_faults("Her fingers fly over the keyboard keys."), [])

    def test_door_keys_count_even_inside_a_longer_phrase(self):
        f = keys_faults("He holds a bunch of door keys in his fist.")
        self.assertTrue(any("OBJ_DOOR_KEYS" in x and "keys" in x for x in f), f)

    def test_a_listed_object_is_not_a_fault(self):
        self.assertEqual(keys_faults("He holds a bunch of door keys.", listed=["keys"]), [])

    def test_bare_keys_are_flagged_and_say_they_are_ambiguous(self):
        f = keys_faults("He puts the keys on the table.")
        self.assertTrue(f and any("can mean something else" in x for x in f), f)

    def test_bare_keys_at_a_sentence_start_after_a_noun(self):
        # the word before the full stop must not count as a modifier of "keys"
        f = keys_faults("A mug on the desk. Keys lie beside it.")
        self.assertTrue(f, f)

    def test_prop_shown_levels(self):
        self.assertEqual(sb.prop_shown("keys", "OBJ_DOOR_KEYS", "door keys"), "named")
        self.assertEqual(sb.prop_shown("keys", "OBJ_DOOR_KEYS", "the keys"), "bare")
        self.assertEqual(sb.prop_shown("keys", "OBJ_DOOR_KEYS", "calculator keys"), "")
        self.assertEqual(sb.prop_shown("keys", "OBJ_DOOR_KEYS", "nothing here"), "")
        self.assertEqual(sb.prop_shown("brass key", "OBJ_BRASS_KEY", "a brass key"), "named")


class ForeignReferenceTests(unittest.TestCase):
    def sbd(self, where, refs, prompt="A woman at the counter (BG_PHARMACY)."):
        r = dict(row(where=where, who=["Hazel"]), asset="S01_01")
        sbd = {"approved": True, "rows": [r], "characters": {"Hazel": ["CH_HAZEL"]},
               "locations": {where: "BG_PHARMACY"}, "objects": {}}
        return sbd, {"images": [{"file": "S01_01", "prompt": prompt, "refs": refs}]}

    def test_a_kitchen_reference_on_a_pharmacy_row_is_refused(self):
        sbd, data = self.sbd("pharmacy", ["CH_HAZEL", "BG_PHARMACY", "BG_KITCHEN"])
        f = sb.shotlist_context_faults(sbd, data)
        self.assertTrue(any("BG_KITCHEN" in x and "pharmacy" in x for x in f), f)

    def test_the_right_place_passes(self):
        sbd, data = self.sbd("pharmacy", ["CH_HAZEL", "BG_PHARMACY"],
                             "Hazel (CH_HAZEL) in the pharmacy (BG_PHARMACY).")
        self.assertEqual(sb.shotlist_context_faults(sbd, data), [])

    def test_a_person_the_row_does_not_have_is_refused(self):
        sbd, data = self.sbd("pharmacy", ["CH_HAZEL", "BG_PHARMACY", "CH_VERNON"],
                             "Hazel (CH_HAZEL) in the pharmacy (BG_PHARMACY).")
        f = sb.shotlist_context_faults(sbd, data)
        self.assertTrue(any("CH_VERNON" in x for x in f), f)

    def test_an_object_the_writer_added_is_allowed(self):
        sbd, data = self.sbd("pharmacy", ["CH_HAZEL", "BG_PHARMACY", "OBJ_BAG"],
                             "Hazel (CH_HAZEL) in the pharmacy (BG_PHARMACY) with a bag (OBJ_BAG).")
        self.assertEqual(sb.shotlist_context_faults(sbd, data), [])


class VersionTests(unittest.TestCase):
    CHARS = {"Joe": ["CH_JOE_TEEN", "CH_JOE_ADULT"]}

    def test_without_version_metadata_every_reference_is_attached(self):
        """Unchanged behaviour: names are never read for an age (see test_ref_versions)."""
        refs = sb.expected_refs(row(who=["Joe"], status="remembered"), self.CHARS, {})
        self.assertEqual(refs, ["CH_JOE_TEEN", "CH_JOE_ADULT"])

    def test_with_metadata_a_flashback_row_attaches_only_the_past_version(self):
        rv = {"CH_JOE_TEEN": {"when": "past"}, "CH_JOE_ADULT": {"when": "present"}}
        refs = sb.expected_refs(row(who=["Joe"], status="remembered"), self.CHARS, {}, None, rv)
        self.assertEqual(refs, ["CH_JOE_TEEN"])


if __name__ == "__main__":
    unittest.main()

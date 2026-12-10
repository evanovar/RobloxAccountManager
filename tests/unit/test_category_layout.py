import unittest

from features import category_layout as cl


class CategoryLayoutTests(unittest.TestCase):
    def test_defaults_when_nothing_is_saved(self):
        order, hidden = cl.load({})
        self.assertEqual(order, list(cl.DEFAULT_ORDER))
        self.assertEqual(hidden, set())

    def test_saved_order_is_kept_and_unknown_or_repeated_names_dropped(self):
        saved = ["Console", "Donations", "Accounts", "Console", 5]
        order, _ = cl.normalize(saved, [], known=("Accounts", "Settings", "Console"))
        self.assertEqual(order, ["Console", "Accounts", "Settings"])

    def test_missing_categories_return_next_to_their_default_neighbour(self):
        order, _ = cl.normalize(["Settings", "Accounts"], [], known=("Accounts", "Headless", "Settings"))
        self.assertEqual(order, ["Settings", "Accounts", "Headless"])

    def test_at_least_one_category_stays_visible(self):
        known = ("Accounts", "Settings")
        order, hidden = cl.normalize(["Settings", "Accounts"], ["Accounts", "Settings"], known=known)
        self.assertEqual(hidden, {"Accounts"})
        self.assertNotIn(order[0], hidden)

    def test_to_settings_round_trips(self):
        values = cl.to_settings(["Console", "Accounts"], {"Accounts", "Nope"})
        self.assertEqual(values[cl.HIDDEN_SETTING], ["Accounts"])
        self.assertEqual(cl.load(values), (values[cl.ORDER_SETTING], {"Accounts"}))


if __name__ == "__main__":
    unittest.main()

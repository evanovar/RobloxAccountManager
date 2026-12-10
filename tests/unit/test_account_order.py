import unittest

from features.account_order import move_account, move_accounts

ORDER = ["a", "b", "c", "d", "e"]


class MoveAccountTests(unittest.TestCase):
    def test_move_before_another_account(self):
        self.assertEqual(move_account(ORDER, "d", "b", ORDER), ["a", "d", "b", "c", "e"])
        self.assertEqual(move_account(ORDER, "a", "d", ORDER), ["b", "c", "a", "d", "e"])

    def test_move_to_the_end_of_the_full_list(self):
        self.assertEqual(move_account(ORDER, "a", None, ORDER), ["b", "c", "d", "e", "a"])

    def test_moving_next_to_itself_changes_nothing(self):
        self.assertEqual(move_account(ORDER, "c", "c", ORDER), ORDER)
        self.assertEqual(move_account(ORDER, "c", "d", ORDER), ORDER)

    def test_unknown_names_change_nothing(self):
        self.assertEqual(move_account(ORDER, "zz", "a", ORDER), ORDER)
        self.assertEqual(move_account(ORDER, "a", "zz", ORDER), ORDER)

    def test_end_of_a_filtered_view_lands_after_the_last_visible_account(self):
        self.assertEqual(move_account(ORDER, "b", None, ["b", "d"]), ["a", "c", "d", "b", "e"])

    def test_filtered_view_moves_relative_to_the_visible_target(self):
        self.assertEqual(move_account(ORDER, "d", "b", ["b", "d"]), ["a", "d", "b", "c", "e"])

    def test_input_is_not_modified(self):
        original = list(ORDER)
        move_account(ORDER, "e", "a", ORDER)
        self.assertEqual(ORDER, original)



class MoveAccountsTests(unittest.TestCase):
    def test_block_keeps_list_order_whatever_order_it_was_picked_in(self):
        self.assertEqual(move_accounts(ORDER, ["e", "b"], "a", ORDER), ["b", "e", "a", "c", "d"])

    def test_block_moves_to_the_end(self):
        self.assertEqual(move_accounts(ORDER, ["a", "c"], None, ORDER), ["b", "d", "e", "a", "c"])

    def test_dropping_inside_the_block_anchors_on_the_next_account_outside_it(self):
        self.assertEqual(move_accounts(ORDER, ["b", "d"], "d", ORDER), ["a", "c", "b", "d", "e"])
        self.assertEqual(move_accounts(ORDER, ["d", "e"], "e", ORDER), ["a", "b", "c", "d", "e"])

    def test_filtered_view_end_lands_after_last_visible_account(self):
        self.assertEqual(move_accounts(ORDER, ["a", "b"], None, ["a", "b", "d"]), ["c", "d", "a", "b", "e"])

    def test_unknown_names_change_nothing(self):
        self.assertEqual(move_accounts(ORDER, ["zz"], "a", ORDER), ORDER)
        self.assertEqual(move_accounts(ORDER, ["a"], "zz", ORDER), ORDER)


if __name__ == "__main__":
    unittest.main()

import sys; sys.dont_write_bytecode = True
import unittest
from unittest import mock

import _support  # noqa: F401  (puts the CLI on the path)
from ahoo_swarm import doctor


def window(used, minutes=None):
    return {"usedPercent": used, **({} if minutes is None else {"windowDurationMins": minutes})}


class Windows(unittest.TestCase):
    """The quota of Codex goes by how long each window is, and not by the place that it has in the answer."""

    def test_two_windows(self):
        limits = {"ordinaryUsageAllowed": True, "planType": "plus", "primary": window(24, 300), "secondary": window(15, 10080)}
        self.assertEqual(doctor._windows(limits), {"5h": 24, "7d": 15})

    def test_an_account_with_one_window(self):
        """That of prolite is a week long and stands in the first place, where others have the five hours."""
        for limits in ({"planType": "prolite", "primary": window(3, 10080)}, {"planType": "prolite", "primary": window(3, 10080), "secondary": None}):
            self.assertEqual(doctor._windows(limits), {"7d": 3})

    def test_other_lengths(self):
        for minutes, label in ((1440, "1d"), (43200, "30d"), (60, "1h"), (90, "90m"), (1500, "25h"), (15, "15m")):
            self.assertEqual(doctor._windows({"primary": window(1, minutes)}), {label: 1}, minutes)

    def test_a_length_that_nobody_tells(self):
        self.assertEqual(doctor._windows({"primary": window(5), "secondary": window(6, 0)}), {"primary": 5, "secondary": 6})

    def test_no_window_at_all(self):
        for limits in ({}, {"ordinaryUsageAllowed": True, "planType": "plus"}):
            self.assertEqual(doctor._windows(limits), {})


class Live(unittest.TestCase):
    def test_what_it_says_beside_the_answer_itself(self):
        limits = {"planType": "prolite", "primary": window(3, 10080)}
        found = doctor._codex_live(mock.Mock(live_probe=lambda _: {"models": ["m"], "rate_limits": limits}), "/nowhere")
        self.assertEqual(found, {"models": ["m"], "rate_limits": limits, "quota": {"7d": 3}})

    def test_a_server_that_tells_no_limits(self):
        self.assertEqual(doctor._codex_live(mock.Mock(live_probe=lambda _: {"models": []}), "/nowhere"), {"models": [], "quota": {}})

    def test_a_server_that_does_not_answer(self):
        self.assertEqual(doctor._codex_live(mock.Mock(live_probe=mock.Mock(side_effect=OSError())), "/nowhere"), {"live": "unavailable"})


if __name__ == "__main__":
    unittest.main()

"""
features/category_layout.py
Order and visibility of the navigation categories, saved in ui_settings.json.
"""

from __future__ import annotations

ORDER_SETTING = "nav_category_order"
HIDDEN_SETTING = "nav_category_hidden"

# the default top-to-bottom order of the navigation panel
DEFAULT_ORDER = (
    "Accounts",
    "Auto-Rejoin",
    "Anti AFK",
    "Multi Roblox",
    "Headless Manager",
    "Settings",
    "Console",
)


def normalize(order, hidden, known=DEFAULT_ORDER) -> tuple[list[str], set[str]]:
    # drops unknown or repeated names, appends categories missing from a saved order
    # (new ones added in an update show up), and keeps at least one category visible
    known_list = list(known)
    result: list[str] = []
    for name in order if isinstance(order, (list, tuple)) else ():
        if isinstance(name, str) and name in known_list and name not in result:
            result.append(name)
    for name in known_list:
        if name not in result:
            # put a missing category back next to its default neighbour
            idx = known_list.index(name)
            before = next((n for n in reversed(known_list[:idx]) if n in result), None)
            result.insert(result.index(before) + 1 if before else 0, name)
    hidden_set = {
        name for name in (hidden if isinstance(hidden, (list, tuple, set)) else ())
        if isinstance(name, str) and name in known_list
    }
    if len(hidden_set) >= len(result):
        hidden_set.discard(result[0])
    return result, hidden_set


def load(settings: dict | None) -> tuple[list[str], set[str]]:
    settings = settings if isinstance(settings, dict) else {}
    return normalize(settings.get(ORDER_SETTING), settings.get(HIDDEN_SETTING))


def to_settings(order, hidden) -> dict:
    order, hidden = normalize(order, hidden)
    return {ORDER_SETTING: order, HIDDEN_SETTING: [n for n in order if n in hidden]}

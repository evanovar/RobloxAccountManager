"""
features/account_order.py
Pure helpers for ordering the saved accounts.
"""

from __future__ import annotations
# tung tung tung sahur
def move_account(
    order: list[str],
    moved: str,
    before: str | None,
    visible: list[str],
) -> list[str]:
    if moved not in order or moved == before or (before is not None and before not in order):
        return list(order)

    result = [name for name in order if name != moved]
    if before is not None:
        index = result.index(before)
    else:
        shown = [name for name in visible if name in result]
        index = result.index(shown[-1]) + 1 if shown else len(result)
    result.insert(index, moved)
    return result


def move_accounts(
    order: list[str],
    moved: list[str],
    before: str | None,
    visible: list[str],
) -> list[str]:
    # moves several accounts as one block, keeping their current relative order
    moved_set = {name for name in moved if name in order}
    if not moved_set or (before is not None and before not in order):
        return list(order)
    if before in moved_set:
        # dropped inside the dragged block: anchor on the next visible account outside it
        tail = visible[visible.index(before):] if before in visible else []
        before = next((name for name in tail if name not in moved_set), None)

    block = [name for name in order if name in moved_set]
    result = [name for name in order if name not in moved_set]
    if before is not None:
        index = result.index(before)
    else:
        shown = [name for name in visible if name in result]
        index = result.index(shown[-1]) + 1 if shown else len(result)
    return result[:index] + block + result[index:]

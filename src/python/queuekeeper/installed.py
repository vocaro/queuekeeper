"""Where a file of this Queuekeeper's is, for a program that keeps the path: one that stays right as Queuekeeper updates."""
from pathlib import Path

from . import checkout, copies, git_state, packaged


def lasting(relative, *, prepare=False):
    """The path of relative, a file or folder of the toolkit: through the moving link to the newest copy, or in a release
    checkout, never in an in-progress linked worktree. With prepare, a missing copy is made first, and a ValueError
    says when there can be none."""
    if chosen := copies.chosen(): return copies.link_of(chosen) / relative
    root = git_state.main_checkout(checkout.ROOT) or checkout.ROOT
    if copies.follows(root) or packaged.is_store(root):
        if prepare and copies.newest(root) is None:
            raise ValueError("no usable pinned copy; run the installed qk once, then try again")
        return copies.link(root) / relative
    return Path(root) / relative

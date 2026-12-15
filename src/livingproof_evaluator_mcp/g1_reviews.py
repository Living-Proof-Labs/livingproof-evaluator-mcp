# SPDX-License-Identifier: Apache-2.0
"""Compatibility entry point for the original hallway publisher."""

from .review_publication import ORIGINAL, RECEIVER, Store, candidates, is_replay, main, snapshot

__all__ = ["ORIGINAL", "RECEIVER", "Store", "candidates", "is_replay", "snapshot"]

if __name__ == "__main__":
    main()

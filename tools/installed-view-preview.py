# SPDX-License-Identifier: Apache-2.0
"""Compatibility entry point for the installed report builder."""

from livingproof_evaluator_mcp.review_report import build, main, write_run_page

__all__ = ["build", "write_run_page"]

if __name__ == "__main__":
    main()

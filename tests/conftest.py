"""Shared fixtures. Nothing here touches Telegram, Messages, a mail server on the internet or Hermes.

The repo root goes on sys.path so ``import approved_send`` works without installing anything,
and a fake ``telegram`` module stands in for python-telegram-bot.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for path in (REPO, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from fakes import Harness, install_fake_telegram  # noqa: E402

install_fake_telegram()


@pytest.fixture
def short_dir():
    """A short owner-only temp dir (tempfile, not pytest's long tmp_path)."""
    path = Path(tempfile.mkdtemp(prefix="apsd"))
    os.chmod(path, 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def h(short_dir):
    harness = Harness(short_dir)
    try:
        yield harness
    finally:
        harness.close()

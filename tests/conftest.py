"""Shared test setup."""

import os

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def start_in_the_project_folder():
    """Some tests change to a temporary folder and delete it, which would break every later test that uses a path."""
    os.chdir(ROOT)

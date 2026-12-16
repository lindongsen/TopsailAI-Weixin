'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Fixtures shared by the BDD suite.

Each scenario gets one harness: a real listener, a real bridge socket, a real
cluster subprocess boundary, a fake iLink server, and a mocked agent. The harness
is closed even when a scenario fails, so a stuck listener cannot leak into the
next scenario.
'''

import pytest

from harness import Harness


@pytest.fixture
def harness(tmp_path):
    """Provide one isolated bridge harness for a scenario.

    Args:
        tmp_path (pathlib.Path): Per-scenario temporary directory.

    Yields:
        Harness: The harness, closed after the scenario.
    """
    instance = Harness(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def context():
    """Provide the per-scenario scratch dictionary used by steps.

    Returns:
        dict: An empty dictionary shared by every step of one scenario.
    """
    return {}

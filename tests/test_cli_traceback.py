"""Tests for the traceback handler `rip` installs (streamrip/rip/logging_setup.py)."""

import logging
import sys

import pytest
from click.testing import CliRunner

from streamrip.console import console
from streamrip.rip.cli import rip

FAKE_ARL = "f00dfeedc0ffee" * 8


@pytest.fixture(autouse=True)
def _restore_excepthook():
    """`rip` installs rich's handler process-wide; put the original back."""
    saved = sys.excepthook
    logging.disable(logging.CRITICAL)  # see test_cli_repair: CliRunner + log_cli
    yield
    logging.disable(logging.NOTSET)
    sys.excepthook = saved


def _login(arl):
    """Stand-in for DeezerClient.login: fails with the ARL in a local."""
    raise RuntimeError("Deezer login failed")


@pytest.mark.parametrize("verbose", [True, False])
def test_traceback_does_not_print_local_variables(tmp_path, verbose):
    """A traceback is what gets pasted into bug reports; it must not leak secrets.

    Under -v, rich's handler used to render every frame's locals, so an
    AuthenticationError printed `arl = '<the ARL>'`, and any frame holding a
    Config printed it again through its repr.
    """
    args = ["--config-path", str(tmp_path / "config.toml"), "config", "path"]
    if verbose:
        args.insert(0, "-v")
    result = CliRunner().invoke(rip, args)
    assert result.exit_code == 0, result.output

    try:
        _login(FAKE_ARL)
    except RuntimeError:
        exc_info = sys.exc_info()

    with console.capture() as capture:
        sys.excepthook(*exc_info)
    out = capture.get()

    assert "Deezer login failed" in out  # the traceback itself is still shown
    assert FAKE_ARL[:16] not in out


def test_update_notice_does_not_replace_the_fork_with_upstream():
    """PyPI's streamrip is upstream; installing it would drop the fork."""
    from streamrip.rip.update_check import _update_notice

    notice = _update_notice("9.9.9")

    assert "9.9.9" in notice
    source = "git+https://github.com/berettavexee/streamrip.git@v9.9.9"
    assert f"uv tool install {source}" in notice
    assert f"pip3 install --upgrade {source}" in notice
    assert "install streamrip" not in notice

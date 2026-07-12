"""``remory update`` — self-update via pipx.

Mirrors the ergonomics of ``claude update``: one command that pulls the
latest Remory. The mechanism is a thin wrapper around ``pipx upgrade
remory`` (pipx remembers the git source it was installed from), so the
command only makes sense for a pipx-managed install.

Two non-pipx situations are detected and handled with guidance rather
than a confusing failure:

* Running from a development checkout (the package imports from a source
  tree with a ``.git`` alongside ``pyproject.toml``) — ``pipx upgrade``
  would touch a different copy or fail, so we point at ``git pull``.
* ``pipx`` not on PATH — we print how to adopt pipx instead of erroring.

``run_update`` returns the exit code the CLI should exit with: the
pipx process's own return code on the upgrade path, and ``0`` on the two
guidance paths (nothing failed; we simply can't self-update).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

import remory

__all__ = ["run_update"]

_log = logging.getLogger("remory.commands.update")

# The install source Remory documents in the README. pipx already
# remembers this per-package, so ``remory update`` never needs to pass a
# URL; the constant is only used in the "adopt pipx" guidance message.
_GIT_URL = "git+https://github.com/jlinnenkamp/remory.git"


def _dev_checkout_root() -> Path | None:
    """Return the repo root if Remory is imported from a source checkout.

    Walks up from the imported package file looking for a directory that
    holds both ``.git`` and ``pyproject.toml``. A pipx/site-packages
    install has no such ancestor, so this returns ``None`` there.
    """
    pkg_file = getattr(remory, "__file__", None)
    if pkg_file is None:
        return None
    for parent in Path(pkg_file).resolve().parents:
        if (parent / ".git").exists() and (parent / "pyproject.toml").exists():
            return parent
    return None


def run_update() -> int:
    """Upgrade Remory in place via pipx. Returns the exit code to use."""
    dev_root = _dev_checkout_root()
    if dev_root is not None:
        sys.stdout.write(
            f"This looks like a development checkout at {dev_root}, not a pipx install.\n"
            "Update it with:\n"
            f"  git -C {dev_root} pull\n"
        )
        return 0

    if shutil.which("pipx") is None:
        sys.stdout.write(
            "Couldn't find pipx on your PATH.\n"
            "If you installed Remory another way, update it the same way you installed it.\n"
            "To manage Remory with pipx:\n"
            f"  pipx install {_GIT_URL}\n"
        )
        return 0

    sys.stdout.write("Updating remory via pipx...\n")
    sys.stdout.flush()
    # Inherit stdio so the user sees pipx's live progress, like claude update.
    proc = subprocess.run(["pipx", "upgrade", "remory"], check=False)
    if proc.returncode == 0:
        sys.stdout.write("Done. Run 'remory --version' to confirm.\n")
        return 0
    _log.warning("update: pipx upgrade exited non-zero", extra={"returncode": proc.returncode})
    sys.stderr.write(
        f"pipx upgrade exited with code {proc.returncode}.\n"
        "Try 'pipx upgrade remory' directly, or reinstall with "
        f"'pipx install --force {_GIT_URL}'.\n"
    )
    return proc.returncode

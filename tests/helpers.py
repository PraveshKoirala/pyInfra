from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


@contextmanager
def temp_folder():
    """Project-local temporary folder for SQLite tests.

    Some Windows sandbox environments block SQLite database creation under the
    process temp directory. Tests use this helper to keep DB files inside the
    writable project tree.
    """
    folder = Path(".testdata") / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    try:
        yield str(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

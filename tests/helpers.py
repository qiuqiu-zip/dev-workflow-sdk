from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
from shutil import rmtree
import stat
from tempfile import mkdtemp
from time import sleep
from uuid import uuid4


@contextmanager
def workspace_temp_dir():
    original_cwd = Path.cwd()
    path = Path(mkdtemp(prefix=f"c-sdk-test-workspace-{uuid4().hex}-"))
    try:
        yield path
    finally:
        try:
            Path.cwd().relative_to(path)
        except ValueError:
            pass
        else:
            os.chdir(original_cwd)
        for attempt in range(5):
            try:
                def remove_readonly(function, target, error):
                    if isinstance(error, PermissionError):
                        os.chmod(target, stat.S_IWRITE)
                        function(target)
                        return
                    raise error

                rmtree(path, onexc=remove_readonly)
                break
            except FileNotFoundError:
                break
            except OSError:
                if attempt == 4:
                    raise
                sleep(0.1 * (attempt + 1))

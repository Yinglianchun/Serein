"""Initialize only the explicitly configured database and disposable index."""
import os
import sys
from pathlib import Path


def prepare_sqlite_temp(database: Path):
    """Set the Linux temp path before importing sqlite3, which may cache it."""
    if not sys.platform.startswith('linux'):
        return
    candidates = (os.environ.get('SQLITE_TMPDIR'), os.environ.get('TMPDIR'),
                  '/var/tmp', '/usr/tmp', '/tmp')
    for path in candidates:
        if path and Path(path).is_dir() and os.access(path, os.W_OK | os.X_OK):
            return

    directory = database.resolve().parent / 'sqlite-tmp'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionError(f'SQLite 临时目录不可写：{directory}')
    os.environ['SQLITE_TMPDIR'] = str(directory)


def initialize(settings):
    from .core.store import Store
    from .compat.events import Events
    from .compat.diaries import Diaries
    from .compat.scenes import initialize_scene_ids
    from .compat.raw_archive import raw_archive
    from .recall.index import build_index

    settings.database.parent.mkdir(parents=True, exist_ok=True)
    with Store(settings.database):
        pass
    Events(settings.database, initialize=True)
    Diaries(settings.database, initialize=True)
    initialize_scene_ids(settings.database)
    raw_archive(settings)
    if settings.index and not settings.index.exists():
        settings.index.parent.mkdir(parents=True, exist_ok=True)
        build_index(settings.database, settings.index)
    return {'status':'initialized','database':str(settings.database),'schema':9}

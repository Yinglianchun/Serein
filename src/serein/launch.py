"""Container entry point; credentials remain in mounted files, not command arguments."""
import os
import sys
from pathlib import Path

# AnyIO reloads this file by path as __mp_main__, without a package context.
from serein.config import load_settings
from serein.bootstrap import initialize, prepare_sqlite_temp

def main():
    secret=os.environ.get('SEREIN_HTTP_TOKEN_FILE')
    if secret:os.environ['SEREIN_HTTP_TOKEN']=Path(secret).read_text('utf-8').strip()
    if not os.environ.get('SEREIN_HTTP_TOKEN'):raise ValueError('API token is required')
    if '--config' in sys.argv:
        settings=load_settings(sys.argv[sys.argv.index('--config')+1])
        if settings.writable:
            prepare_sqlite_temp(settings.database)
        initialize(settings)
    from serein.cli import main as cli
    cli()

if __name__=='__main__':main()

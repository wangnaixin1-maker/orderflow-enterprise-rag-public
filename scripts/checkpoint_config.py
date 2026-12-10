"""Private checkpoint configuration and connection ownership; no import-time I/O."""
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIR = ROOT.parent / '.orderflow-local/P001/checkpoint-l34'
NAMES = {'host': 'ORDERFLOW_CHECKPOINT_HOST', 'port': 'ORDERFLOW_CHECKPOINT_PORT',
         'dbname': 'ORDERFLOW_CHECKPOINT_DB', 'user': 'ORDERFLOW_CHECKPOINT_USER',
         'password': 'ORDERFLOW_CHECKPOINT_PASSWORD'}


def checkpoint_config(env=None, path=None):
    env = os.environ if env is None else env
    path = PRIVATE_DIR / 'config.json' if path is None else Path(path)
    missing = [key for key, name in NAMES.items() if name not in env]
    saved = {}
    if missing:
        try:
            saved = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            raise ValueError('checkpoint private configuration unavailable') from None
        if type(saved) is not dict:
            raise ValueError('checkpoint private configuration invalid')
    result = {}
    for key, name in NAMES.items():
        value = env[name] if name in env else saved.get(key)
        if key == 'port':
            if type(value) not in (str, int) or not str(value).isdigit() or not 1 <= int(value) <= 65535:
                raise ValueError('invalid ' + name)
            value = int(value)
        elif type(value) is not str or not value or value.isspace() or any(x in value for x in '\0\r\n'):
            raise ValueError('invalid ' + name)
        elif key != 'password' and any(x.isspace() for x in value):
            raise ValueError('invalid ' + name)
        elif key in ('dbname', 'user') and not re.fullmatch(r'[A-Za-z0-9_-]{1,63}', value):
            raise ValueError('invalid ' + name)
        elif key == 'host' and (len(value) > 253 or any(c in value for c in '/\\@?#')):
            raise ValueError('invalid ' + name)
        result[key] = value
    result['connect_timeout'] = 5
    return result

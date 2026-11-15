"""Read-only discovery of a live launcher-owned service for this installation."""
from __future__ import annotations

import hashlib
import json
import urllib.request

from .launcher_config import local_path, root_key

INSTANCE_SCHEMA = 'fvp-studio-launcher-instance/1'


def read_launcher_instance(data_dir, *, root_id=None):
    """Return a validated local receipt without creating settings or directories."""
    try:
        directory = local_path(data_dir)
        path = local_path(directory / 'runtime' / 'instance.json')
        if path.stat().st_size > 4096:
            return None
        row = json.loads(path.read_text(encoding='utf-8'))
        expected = root_id or hashlib.sha256(root_key(directory).encode('utf-8')).hexdigest()
        if (not isinstance(row, dict) or row.get('schema') != INSTANCE_SCHEMA
                or row.get('root_id') != expected
                or type(row.get('port')) is not int or not 1024 <= row['port'] <= 65535
                or not isinstance(row.get('token'), str) or len(row['token']) != 32):
            return None
        return row
    except (OSError, ValueError, TypeError):
        return None


def find_launcher_instance(data_dir, *, timeout=1.5, root_id=None):
    """Return the receipt only when loopback health confirms its exact identity.

    Call once at desktop startup when no explicit port was supplied. A missing,
    stale or unrelated receipt returns None; callers retain their legacy fallback.
    This neither starts/stops a service nor updates the receipt.
    """
    row = read_launcher_instance(data_dir, root_id=root_id)
    if row is None:
        return None
    url = f'http://127.0.0.1:{row["port"]}/api/gui-runtime/health'
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as response:
            raw = response.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        health = json.loads(raw)
        ident = health.get('launcher_instance', {})
        if (health.get('ok') is True and health.get('schema') == 'fvp-gui-runtime/1'
                and all(ident.get(k) == row.get(k)
                        for k in ('schema', 'root_id', 'token', 'config_digest'))):
            return row
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None

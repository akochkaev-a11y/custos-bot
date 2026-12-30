#!/usr/bin/env python3
"""Read a token from stdin, validate it, and create only Connect Bot's config."""
import json
import os
from pathlib import Path
import pwd
import sqlite3
import sys
import tempfile
import time
from relay import API, APIError, USERNAME


def collector_id(database='/var/lib/custos/archive.sqlite3'):
    with sqlite3.connect(f'file:{database}?mode=ro',uri=True) as db:
        row = db.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
    if not row or int(row[0])<=0:
        raise ValueError('Verified receiver missing')
    return int(row[0])


def setup_call(api, method, **params):
    for attempt in range(3):
        try:
            return api.call(method, **params)
        except APIError as error:
            if error.code != 429 or attempt == 2 or error.delay > 30:
                raise
            time.sleep(max(1, error.delay))


def checked_config(token, api, owner, existing=None):
    me = setup_call(api,'getMe')
    if not token or me.get('username')!=USERNAME:
        raise ValueError('Wrong bot identity')
    if existing and (existing['owner']!=owner or existing['bot_id']!=me['id']):
        raise ValueError('Existing receiver or identity differs')
    if setup_call(api,'getWebhookInfo').get('url'):
        raise ValueError('Existing webhook must be resolved first')
    if not me.get('can_connect_to_business'):
        setup_call(api,'setMySettings',can_connect_to_business=True)
        if not setup_call(api,'getMe').get('can_connect_to_business'):
            raise ValueError('Enable Secretary Mode in BotFather')
    if existing is None:
        setup_call(api,'setMyName',name='Connect Bot')
    return {'token':token,'owner':owner,'bot_id':me['id'],'data_dir':'/var/lib/connect-line'}


def main():
    os.umask(0o077)
    token = sys.stdin.read().strip()
    path = Path('/etc/connect-line/config.json')
    try:
        existing = json.loads(path.read_text()) if path.exists() else None
        config = checked_config(token,API(token),collector_id(),existing)
    except APIError as error:
        raise SystemExit(f'Connect Bot API setup failed: code={error.code}') from None
    except (ValueError,KeyError,OSError,sqlite3.Error):
        raise SystemExit('Connect Bot identity/receiver/configuration check failed; existing configuration unchanged') from None
    path.parent.mkdir(mode=0o750,parents=True,exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='config-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(config,stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary,0,pwd.getpwnam('connect-line').pw_gid)
        os.chmod(temporary,0o640)
        os.replace(temporary,path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print('CONNECT_LINE_CONFIGURED: verified bot and receiver; token not printed')


if __name__=='__main__':
    main()

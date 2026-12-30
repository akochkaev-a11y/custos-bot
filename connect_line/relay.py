#!/usr/bin/env python3
"""Connect Bot: private commands for the configured administrator."""
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import time
import urllib.error
import urllib.request

USERNAME = 'connect_line_bot'
UPDATES = ['message']
LOG = logging.getLogger('connect-line')


class APIError(Exception):
    def __init__(self, code, delay=0):
        super().__init__(f'Telegram API code {code}')
        self.code, self.delay = code, delay


class API:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot'+token+'/'

    def call(self, method, **params):
        req = urllib.request.Request(self.base+method, data=json.dumps(params).encode(),
                                     headers={'Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=65) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                result = json.load(error)
            except (ValueError, OSError):
                raise APIError(error.code) from None
        except (OSError, ValueError):
            raise APIError(0) from None
        if not result.get('ok'):
            raise APIError(result.get('error_code',0), result.get('parameters',{}).get('retry_after',0))
        return result['result']


class Relay:
    def __init__(self, directory, api, owner, bot_id):
        self.root = Path(directory)
        self.root.mkdir(parents=True,exist_ok=True)
        self.db = sqlite3.connect(self.root/'admin-queue.sqlite3')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY,body TEXT);
          CREATE TABLE IF NOT EXISTS outbox(key TEXT PRIMARY KEY,recipient INTEGER,source INTEGER,
            kind TEXT,body TEXT,attempts INTEGER DEFAULT 0,next_try REAL DEFAULT 0);
        ''')
        self.api, self.owner, self.bot_id = api, int(owner), int(bot_id)
        if not self.owner or not self.bot_id:
            raise ValueError('Receiver and bot identity required')

    def get(self, key, default='0'):
        row = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(key,str(value)))

    def answer(self, key, text):
        self.db.execute(
            "INSERT OR IGNORE INTO outbox(key,recipient,kind,body) VALUES(?,?,'text',?)",
            (key, self.owner, json.dumps({'text': text})),
        )

    def ingest(self, updates):
        with self.db:
            offset = int(self.get('offset'))
            for update in updates:
                if update['update_id'] >= offset and self.is_admin_message(update):
                    self.db.execute('INSERT OR IGNORE INTO inbox VALUES(?,?)',
                                    (update['update_id'],json.dumps(update)))
            if updates:
                self.set('offset',max(offset,max(u['update_id'] for u in updates)+1))

    def process(self):
        rows = self.db.execute('SELECT id,body FROM inbox ORDER BY id').fetchall()
        for uid, raw in rows:
            with self.db:
                self.handle(uid,json.loads(raw))
                self.db.execute('DELETE FROM inbox WHERE id=?',(uid,))


    def is_admin_message(self, update):
        message = update.get('message', {})
        sender = message.get('from', {})
        chat = message.get('chat', {})
        return (
            sender.get('id') == self.owner
            and not sender.get('is_bot')
            and chat.get('type') == 'private'
            and chat.get('id') == self.owner
        )

    def handle(self, uid, update):
        if not self.is_admin_message(update):
            return
        text = update['message'].get('text', '').strip()
        command = text.partition(' ')[0].partition('@')[0]
        if command in ('/start', '/help'):
            self.answer(f'command:{uid}', 'Connect Bot. /status — состояние.')
        elif command == '/status':
            self.answer(f'command:{uid}', 'Connect Bot работает. Пересылка переписки отключена.')

    def deliver_one(self):
        row = self.db.execute(
            "SELECT key,body,attempts,next_try FROM outbox "
            "WHERE recipient=? AND source IS NULL AND kind='text' ORDER BY rowid LIMIT 1",
            (self.owner,),
        ).fetchone()
        if not row:
            return
        key, raw, attempts, next_try = row
        if next_try > time.time():
            return
        try:
            self.api.call('sendMessage', chat_id=self.owner, text=json.loads(raw)['text'])
        except APIError as error:
            delay = max(error.delay, min(3600, 2 ** min(attempts + 1, 11)))
            with self.db:
                self.db.execute(
                    'UPDATE outbox SET attempts=attempts+1,next_try=? WHERE key=?',
                    (time.time() + delay, key),
                )
        else:
            with self.db:
                self.db.execute('DELETE FROM outbox WHERE key=?', (key,))


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    config = json.loads(Path(os.environ.get('CONNECT_LINE_CONFIG','/etc/connect-line/config.json')).read_text())
    api = API(config['token'])
    me = api.call('getMe')
    if me.get('username')!=USERNAME or me['id']!=config['bot_id']:
        raise SystemExit('Bot identity mismatch')
    if api.call('getWebhookInfo').get('url'):
        raise SystemExit('Webhook already configured')
    relay = Relay(config['data_dir'],api,config['owner'],me['id'])
    import fcntl
    lock = (relay.root/'process.lock').open('w')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    running = True
    def stop(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    LOG.info('Connect Bot started')
    while running:
        try:
            pending = relay.db.execute('SELECT count(*) FROM outbox').fetchone()[0]
            updates = api.call('getUpdates',offset=int(relay.get('offset')),timeout=1 if pending else 10,allowed_updates=UPDATES)
            relay.ingest(updates)
            relay.process()
            for _ in range(20):
                relay.deliver_one()
        except APIError as error:
            LOG.warning('Telegram connection: code=%s',error.code)
            time.sleep(max(2,min(error.delay,30)))
        except Exception as error:
            LOG.error('Internal error type=%s',type(error).__name__)
            time.sleep(3)
    relay.db.close()


if __name__=='__main__':
    main()

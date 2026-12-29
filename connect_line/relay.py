#!/usr/bin/env python3
"""Connect Bot: a delivery queue for new messages, not a message archive."""
import hashlib
import hmac
import html
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import time
import urllib.error
import urllib.request

USERNAME = 'connect_line_bot'
UPDATES = ['message', 'business_connection', 'business_message']
MEDIA = {'photo':'sendPhoto', 'video':'sendVideo', 'document':'sendDocument',
         'voice':'sendVoice', 'audio':'sendAudio', 'animation':'sendAnimation',
         'sticker':'sendSticker', 'video_note':'sendVideoNote'}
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


def name(user):
    return ' '.join(filter(None,[user.get('first_name'),user.get('last_name')])) or str(user['id'])


def profile(user):
    title = html.escape(name(user))
    username = user.get('username','')
    if re.fullmatch(r'[A-Za-z0-9_]{1,32}',username):
        return f'<a href="https://t.me/{username}">{title} (@{username})</a>'
    return f'<a href="tg://user?id={int(user["id"])}">{title}</a>'


def attachment(message):
    for kind in MEDIA:
        item = message.get(kind)
        if item:
            return kind, item[-1] if kind=='photo' else item
    return None, None


class Relay:
    def __init__(self, directory, api, owner, bot_id):
        self.root = Path(directory)
        self.root.mkdir(parents=True,exist_ok=True)
        self.db = sqlite3.connect(self.root/'queue.sqlite3')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY,body TEXT);
          CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY,name TEXT,username TEXT,
            enabled INTEGER,joined_update INTEGER,pending_digest TEXT);
          CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,user_id INTEGER,enabled INTEGER);
          CREATE TABLE IF NOT EXISTS outbox(key TEXT PRIMARY KEY,recipient INTEGER,source INTEGER,
            kind TEXT,body TEXT,attempts INTEGER DEFAULT 0,next_try REAL DEFAULT 0);
        ''')
        self.api, self.owner, self.bot_id = api, int(owner), int(bot_id)
        if not self.owner or not self.bot_id:
            raise ValueError('Receiver and bot identity required')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO accounts VALUES(?,?,?,1,0,NULL)',
                            (self.owner,str(self.owner),''))
            if not self.get('shared_token',''):
                self.set('shared_token',secrets.token_urlsafe(24))

    def get(self, key, default='0'):
        row = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(key,str(value)))

    def allowed(self, uid):
        row = self.db.execute('SELECT enabled FROM accounts WHERE id=?',(uid,)).fetchone()
        return bool(row and row[0])

    def digest(self):
        return hashlib.sha256(self.get('shared_token','').encode()).hexdigest()

    def link(self):
        return f'https://t.me/{USERNAME}?start=join_'+self.get('shared_token')

    def enqueue(self, key, recipient, kind, body, source=None):
        self.db.execute('INSERT OR IGNORE INTO outbox(key,recipient,source,kind,body) VALUES(?,?,?,?,?)',
                        (key,int(recipient),source,kind,json.dumps(body)))

    def answer(self, key, recipient, text):
        self.enqueue(key,recipient,'text',{'text':text})

    def ingest(self, updates):
        with self.db:
            offset = int(self.get('offset'))
            for update in updates:
                if update['update_id'] >= offset:
                    self.db.execute('INSERT OR IGNORE INTO inbox VALUES(?,?)',
                                    (update['update_id'],json.dumps(update)))
            if updates:
                self.set('offset',max(offset,max(u['update_id'] for u in updates)+1))

    def process(self):
        rows = self.db.execute('SELECT id,body FROM inbox ORDER BY id').fetchall()
        rows.sort(key=lambda row:'message' not in json.loads(row[1]))
        for uid, raw in rows:
            with self.db:
                self.handle(uid,json.loads(raw))
                self.db.execute('DELETE FROM inbox WHERE id=?',(uid,))

    def pending_join(self, body):
        row = self.db.execute('SELECT enabled,pending_digest FROM accounts WHERE id=?',(body['user_id'],)).fetchone()
        return bool(row and not row[0] and row[1]==body['digest'] and
                    hmac.compare_digest(self.digest(),body['digest']))

    def private(self, uid, message):
        sender = message['from']['id']
        text = message.get('text','').strip()
        command, _, supplied = text.partition(' ')
        command = command.split('@')[0]
        key = f'command:{uid}'
        if command=='/stop' and sender!=self.owner:
            self.db.execute('UPDATE accounts SET enabled=0,pending_digest=NULL WHERE id=?',(sender,))
            self.db.execute('UPDATE connections SET enabled=0 WHERE user_id=?',(sender,))
            self.db.execute('DELETE FROM outbox WHERE source=? OR (recipient=? AND kind=?)',(sender,sender,'join'))
            self.answer(key,sender,'Передача новых сообщений остановлена. Отключи Connect Bot в автоматизации Telegram. '
                        'Для повторного подключения снова открой общую ссылку. Уже доставленные сообщения остаются у получателя.')
            return
        if sender==self.owner and command in ('/invite','/invite_reset'):
            if command=='/invite_reset':
                self.set('shared_token',secrets.token_urlsafe(24))
            self.answer(key,sender,'Общая многоразовая ссылка без срока действия:\n'+self.link()+
                        '\nКаждый подключаемый аккаунт получает уведомление о передаче переписки в основной аккаунт. '
                        '/invite — та же ссылка; /invite_reset — заменить её.')
            return
        if command=='/start' and supplied.startswith('join_') and sender!=self.owner:
            if not self.allowed(sender):
                digest = hashlib.sha256(supplied[5:].encode()).hexdigest()
                if not hmac.compare_digest(digest,self.digest()):
                    self.answer(key,sender,'Ссылка недействительна. Запроси актуальную ссылку у владельца.')
                    return
                self.db.execute('INSERT INTO accounts VALUES(?,?,?,0,0,?) ON CONFLICT(id) DO UPDATE SET '
                                'name=excluded.name,username=excluded.username,pending_digest=excluded.pending_digest',
                                (sender,name(message['from']),message['from'].get('username',''),digest))
                self.enqueue(key,sender,'join',{
                    'user_id':sender,'digest':digest,'update_id':uid,
                    'text':f'Все новые входящие и исходящие сообщения из разрешённых тобой личных чатов '
                           f'будут отправляться в основной аккаунт владельца Connect Bot (ID {self.owner}). '
                           'Правки и удаления не отслеживаются, отдельного сохранения исчезающих фото нет.\n\n'
                           'На iPhone: Telegram → Настройки → «Изм.» → Автоматизация чатов → '
                           f'@{USERNAME}. Выбери чаты, достаточно чтения сообщений. '
                           'На аккаунте можно подключить только одного такого бота: подключение заменит прежнего.\n'
                           '/status — состояние. /stop — остановить передачу.'})
                return
        if not self.allowed(sender):
            self.answer(key,sender,'Подключение доступно по общей ссылке владельца.')
            return
        self.db.execute('UPDATE accounts SET name=?,username=? WHERE id=?',
                        (name(message['from']),message['from'].get('username',''),sender))
        if command in ('/start','/help'):
            if sender==self.owner:
                self.answer(key,sender,'Connect Bot. Сюда поступают новые входящие и исходящие сообщения '
                            'подключённых аккаунтов с именами, ID и направлением. '
                            'Правки, удаления и сохранение исчезающих фото не обрабатываются.\n'
                            '/invite — общая ссылка подключения. /status — состояние.\n'+self.link())
            else:
                self.answer(key,sender,f'Новые входящие и исходящие сообщения из разрешённых чатов '
                            f'передаются владельцу Connect Bot (ID {self.owner}). '
                            '/status — состояние. /stop — остановить передачу.')
        elif command=='/status':
            if sender==self.owner:
                connections = self.db.execute('SELECT count(*) FROM connections WHERE enabled=1').fetchone()[0]
                pending = self.db.execute('SELECT count(*) FROM outbox WHERE source IS NOT NULL').fetchone()[0]
                self.answer(key,sender,f'Connect Bot: работает.\nПодключений: {connections}\nВ очереди доставки: {pending}')
            else:
                connections = self.db.execute('SELECT count(*) FROM connections WHERE enabled=1 AND user_id=?',(sender,)).fetchone()[0]
                self.answer(key,sender,f'Твоих подключений: {connections}. Новые сообщения отправляются владельцу '
                            f'(ID {self.owner}). /stop — остановить передачу.')

    def bind(self, info):
        user = info['user']
        if not self.allowed(user['id']):
            return False
        self.db.execute('UPDATE accounts SET name=?,username=? WHERE id=?',
                        (name(user),user.get('username',''),user['id']))
        self.db.execute('INSERT OR REPLACE INTO connections VALUES(?,?,?)',
                        (info['id'],user['id'],int(info['is_enabled'])))
        return info['is_enabled']

    def connection(self, conn):
        row = self.db.execute('SELECT user_id,enabled FROM connections WHERE id=?',(conn,)).fetchone()
        if row:
            return row[0] if row[1] and self.allowed(row[0]) else None
        info = self.api.call('getBusinessConnection',business_connection_id=conn)
        return info['user']['id'] if self.bind(info) else None

    def handle(self, uid, update):
        if 'message' in update:
            m = update['message']
            if m.get('chat',{}).get('type')=='private' and m.get('from',{}).get('id') and not m.get('from',{}).get('is_bot'):
                self.private(uid,m)
            return
        if 'business_connection' in update:
            self.bind(update['business_connection'])
            return
        m = update.get('business_message')
        if not m or m.get('chat',{}).get('type')!='private':
            return
        if m['chat']['id']==self.bot_id or m.get('from',{}).get('id')==self.bot_id or m.get('sender_business_bot',{}).get('id')==self.bot_id:
            return
        account = self.connection(m['business_connection_id'])
        if account is None:
            return
        row = self.db.execute('SELECT name,username,joined_update FROM accounts WHERE id=?',(account,)).fetchone()
        if uid <= row[2]:
            return
        source = {'id':account,'first_name':row[0],'username':row[1]}
        author = m.get('from',{}).get('id')
        direction = 'Исходящее' if author==account else ('Входящее' if author is not None else 'Направление не определено')
        peer = m['chat']
        stamp = time.strftime('%d.%m.%Y %H:%M:%S МСК',time.gmtime(m.get('date',0)+10800))
        header = (f'Аккаунт: {profile(source)}\nID аккаунта: <code>{account}</code>\n'
                  f'Собеседник: {profile(peer)}\nID собеседника: <code>{peer["id"]}</code>\n'
                  f'{direction} · {stamp}\n')
        kind, item = attachment(m)
        text = m.get('text') or m.get('caption') or ('Вложение: '+kind if kind else 'Сообщение без текста')
        for part in range(0,len(text),1500):
            self.enqueue(f'relay:{uid}:text:{part}',self.owner,'text',
                         {'text':header+html.escape(text[part:part+1500]),'parse_mode':'HTML'},source=account)
        if kind and item.get('file_id'):
            self.enqueue(f'relay:{uid}:media',self.owner,'media',{'kind':kind,'file_id':item['file_id']},source=account)

    def deliver_one(self):
        row = self.db.execute('SELECT key,recipient,source,kind,body,attempts FROM outbox '
                              'WHERE next_try<=? AND NOT EXISTS (SELECT 1 FROM outbox older '
                              'WHERE older.recipient=outbox.recipient AND older.rowid<outbox.rowid) '
                              'ORDER BY rowid LIMIT 1',(time.time(),)).fetchone()
        if not row:
            return
        key, recipient, source, kind, raw, attempts = row
        body = json.loads(raw)
        if (source is not None and not self.allowed(source)) or (kind=='join' and not self.pending_join(body)):
            with self.db:
                self.db.execute('DELETE FROM outbox WHERE key=?',(key,))
            return
        due = float(self.get(f'next_send:{recipient}'))
        if due > time.time():
            with self.db:
                self.db.execute('UPDATE outbox SET next_try=? WHERE key=?',(due,key))
            return
        try:
            if kind=='media':
                self.api.call(MEDIA[body['kind']],chat_id=recipient,**{body['kind']:body['file_id']})
            else:
                params = {'text':body['text']}
                if 'parse_mode' in body:
                    params.update(parse_mode=body['parse_mode'],link_preview_options={'is_disabled':True})
                self.api.call('sendMessage',chat_id=recipient,**params)
            with self.db:
                if kind=='join' and self.pending_join(body):
                    self.db.execute('UPDATE accounts SET enabled=1,pending_digest=NULL,joined_update=? WHERE id=?',
                                    (max(body['update_id'],int(self.get('offset'))-1),body['user_id']))
                self.set(f'next_send:{recipient}',time.time()+1.05)
                self.db.execute('DELETE FROM outbox WHERE key=?',(key,))
        except APIError as error:
            with self.db:
                if kind=='media' and error.code in (400,403,404):
                    self.db.execute('UPDATE outbox SET kind=?,body=?,next_try=? WHERE key=?',
                                    ('text',json.dumps({'text':'Вложение недоступно для обычной пересылки.'}),time.time()+1,key))
                else:
                    delay = max(error.delay,min(3600,2**min(attempts+1,11)))
                    self.db.execute('UPDATE outbox SET attempts=attempts+1,next_try=? WHERE key=?',
                                    (time.time()+delay,key))
            LOG.warning('Delivery retry: code=%s',error.code)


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

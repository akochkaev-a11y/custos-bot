#!/usr/bin/env python3
"""Custos 0.3.6 - private Telegram Business archive. Python 3.12, stdlib only."""
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import time
import tempfile
import urllib.error
import urllib.request

GUIDE_PATH = Path(__file__).resolve().parent / 'assets' / 'one-time-photo.jpg'
WELCOME = """👋 Добро пожаловать в Custos!

Custos - помощник для сохранения истории переписки в Telegram.

Возможности бота:
✏️ Отслеживание изменений сообщений с сохранением первоначального текста.
🗑 Уведомления об удалении сообщений.
📸 Возможность сохранения временных фотографий, включая фотографии для одноразового просмотра, при наличии технической возможности и согласия отправителя.\n\nКак подключить на iPhone:\n1. Telegram → Настройки → «Изм.» справа сверху.\n2. «Автоматизация чатов» → введи @custos_dialog_bot → выбери Custos.\n3. Выбери «Все личные чаты, кроме…» или «Только выбранные чаты» и укажи нужные переписки.\n4. Из разрешений достаточно «Чтения сообщений». Сохрани изменения, если появится кнопка.\nPremium для этого подключения не нужен.\n\nКак сохранить одноразовое фото:\nВ исходном диалоге выбери «Ответить» на сообщении с фото и отправь ❤️. Сердечко должно быть отдельным ответным сообщением, а не реакцией на фото. Копия придёт тебе в чат с Custos.\n\nБот сохраняет новые сообщения и отслеживает их правки и удаления в разрешённых чатах.\n/help — повторить инструкцию с картинкой.\n/status — состояние. /stop — отключиться."""
GUIDE_CAPTION = 'Пример: выбери «Ответить» на фото и отправь ❤️ отдельным сообщением. Это ответ, не реакция.'

LOG = logging.getLogger('custos')
UPDATES = ['message', 'business_connection', 'business_message',
           'edited_business_message', 'deleted_business_messages']
MEDIA = {'photo': 'sendPhoto', 'video': 'sendVideo', 'document': 'sendDocument',
         'audio': 'sendAudio', 'voice': 'sendVoice', 'video_note': 'sendVideoNote',
         'animation': 'sendAnimation', 'sticker': 'sendSticker'}
DIAGNOSTIC_DAYS = 7
TYPE_NAMES = {'text':'текст', 'photo':'фото', 'video':'видео', 'voice':'голосовое',
              'audio':'аудио', 'document':'документ', 'animation':'анимация',
              'sticker':'стикер', 'video_note':'видеосообщение', 'contact':'контакт',
              'location':'геопозиция', 'poll':'опрос', 'paid_media':'платное медиа',
              'unknown':'неизвестен'}


def message_type(message):
    # Media may also carry a caption; GIFs may additionally contain document.
    for kind in ('animation', 'photo', 'video', 'voice', 'audio', 'video_note',
                 'sticker', 'document', 'contact', 'location', 'poll', 'paid_media', 'text'):
        if message.get(kind):
            return kind
    return 'unknown'


class APIError(Exception):
    def __init__(self, code, delay=0):
        super().__init__(f'Telegram API code {code}')
        self.code, self.delay = code, delay


class API:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot' + token + '/'
        self.files = 'https://api.telegram.org/file/bot' + token + '/'

    def call(self, method, upload=None, **params):
        if upload:
            field, path = upload
            boundary = secrets.token_hex(20)
            body = bytearray()
            for key, value in params.items():
                body.extend((f'--{boundary}\r\nContent-Disposition: form-data; '
                             f'name="{key}"\r\n\r\n{value}\r\n').encode())
            body.extend((f'--{boundary}\r\nContent-Disposition: form-data; '
                         f'name="{field}"; filename="attachment.bin"\r\n'
                         'Content-Type: application/octet-stream\r\n\r\n').encode())
            body.extend(Path(path).read_bytes())
            body.extend(f'\r\n--{boundary}--\r\n'.encode())
            content_type = f'multipart/form-data; boundary={boundary}'
        else:
            body = json.dumps(params).encode()
            content_type = 'application/json'
        req = urllib.request.Request(self.base + method, data=body,
                                     headers={'Content-Type': content_type})
        try:
            with urllib.request.urlopen(req, timeout=65) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                data = json.load(error)
            except (ValueError, OSError):
                raise APIError(error.code) from None
        except (OSError, ValueError):
            # Never log exceptions containing an API URL/token or message body.
            raise APIError(0) from None
        if not data.get('ok'):
            raise APIError(data.get('error_code', 0),
                           data.get('parameters', {}).get('retry_after', 0))
        return data['result']

    def download(self, file_id, dest, limit):
        info = self.call('getFile', file_id=file_id)
        if not info.get('file_path'):
            raise APIError(400)
        if info.get('file_size', 0) > limit:
            raise APIError(413)
        total = 0
        partial = dest.with_suffix('.part')
        try:
            with urllib.request.urlopen(self.files + info['file_path'], timeout=60) as r:
                with partial.open('wb') as f:
                    while chunk := r.read(65536):
                        total += len(chunk)
                        if total > limit:
                            raise APIError(413)
                        f.write(chunk)
            partial.replace(dest)
        except urllib.error.HTTPError as error:
            raise APIError(error.code) from None
        except (OSError, ValueError):
            raise APIError(0) from None
        finally:
            partial.unlink(missing_ok=True)


def attachment(message):
    for kind in MEDIA:
        item = message.get(kind)
        if item:
            return kind, item[-1] if kind == 'photo' else item
    return None, None


def signature(message):
    kind, media = attachment(message)
    return json.dumps([message.get('text'), message.get('caption'), kind,
                       (media or {}).get('file_unique_id', (media or {}).get('file_id')),
                       message.get('entities'), message.get('caption_entities')], sort_keys=True)


def describe(message):
    author = message.get('from', {})
    name = ' '.join(filter(None, [author.get('first_name'), author.get('last_name')]))
    stamp = time.strftime('%d.%m.%Y %H:%M:%S', time.gmtime(message.get('date', 0) + 10800))
    kind, _ = attachment(message)
    return (f"Автор: {name or author.get('id', '?')}\n"
            f"Чат: {message['chat']['id']} | Сообщение: {message['message_id']}\n"
            f"Время: {stamp} МСК\n"
            f"{message.get('text') or message.get('caption') or ('Вложение: ' + (kind or 'неподдерживаемое'))}")


class Custos:
    def __init__(self, directory, api, setup_code, quota=2*1024**3):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.media = self.root / 'media'
        self.media.mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / 'archive.sqlite3')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY,body TEXT,done INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,enabled INTEGER);
          CREATE TABLE IF NOT EXISTS messages(conn TEXT,chat INTEGER,id INTEGER,body TEXT,
            PRIMARY KEY(conn,chat,id));
          CREATE TABLE IF NOT EXISTS versions(conn TEXT,chat INTEGER,id INTEGER,hash TEXT,body TEXT,
            PRIMARY KEY(conn,chat,id,hash));
          CREATE TABLE IF NOT EXISTS outbox(key TEXT PRIMARY KEY,body TEXT,done INTEGER DEFAULT 0,
            attempts INTEGER DEFAULT 0,next_try REAL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS participants(user_id INTEGER PRIMARY KEY,name TEXT,
            accepted INTEGER DEFAULT 0,pending_hash TEXT,consent_at REAL,paused_at REAL,consent_update INTEGER);
          CREATE TABLE IF NOT EXISTS invitations(digest TEXT PRIMARY KEY,expires REAL,used_by INTEGER);
          CREATE TABLE IF NOT EXISTS connection_users(conn TEXT PRIMARY KEY,user_id INTEGER);
          CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,path TEXT,state TEXT,
            attempts INTEGER DEFAULT 0,next_try REAL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS diagnostic_events(
            uid INTEGER,conn TEXT,chat INTEGER,mid INTEGER,event TEXT,kind TEXT,
            author INTEGER,sent_at INTEGER,received_at REAL,result TEXT,
            protected INTEGER,has_file INTEGER,
            PRIMARY KEY(uid,conn,chat,mid,event));
          CREATE INDEX IF NOT EXISTS diagnostic_lookup ON diagnostic_events(conn,chat,mid,event,received_at);
          CREATE INDEX IF NOT EXISTS diagnostic_expiry ON diagnostic_events(received_at);
          CREATE TABLE IF NOT EXISTS diagnostic_errors(at REAL,category TEXT,code TEXT);
          CREATE INDEX IF NOT EXISTS diagnostic_error_expiry ON diagnostic_errors(at);
        ''')
        self.api, self.code, self.quota = api, setup_code, quota

    def get(self, key, default='0'):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, str(value)))

    def ingest(self, updates):
        with self.db:
            self.prune_diagnostics()
            for update in updates:
                self.db.execute('INSERT OR IGNORE INTO inbox(id,body) VALUES(?,?)',
                                (update['update_id'], json.dumps(update)))
                self.observe_update(update)
            if updates:
                self.set('offset', max(u['update_id'] for u in updates) + 1)

    def prune_diagnostics(self):
        now = time.time()
        if now-float(self.get('diagnostic_pruned_at')) < 86400:
            return
        cutoff = now-DIAGNOSTIC_DAYS*86400
        self.db.execute('DELETE FROM diagnostic_events WHERE received_at<?', (cutoff,))
        self.db.execute('DELETE FROM diagnostic_errors WHERE at<?', (cutoff,))
        self.set('diagnostic_pruned_at',now)

    def observe_update(self, update):
        # Receipt metadata is committed with inbox before processing can fail.
        # Never store text, captions, names, API credentials or media file IDs here.
        for field,event in (('business_message','original'),('edited_business_message','edit'),
                            ('deleted_business_messages','delete')):
            m = update.get(field)
            if not m:
                continue
            mids = m.get('message_ids',[]) if event=='delete' else [m['message_id']]
            _, item = attachment(m)
            for mid in mids:
                self.db.execute('INSERT OR IGNORE INTO diagnostic_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                                (update['update_id'],m['business_connection_id'],m['chat']['id'],mid,event,
                                 message_type(m),m.get('from',{}).get('id'),m.get('date'),time.time(),
                                 'received',int(bool(m.get('has_protected_content'))),
                                 int(bool(item and item.get('file_id')))))

    def diagnostic_result(self, uid, result):
        self.db.execute('UPDATE diagnostic_events SET result=? WHERE uid=?', (result,uid))

    def record_error(self, category, code):
        # Only fixed categories and numeric codes or exception class names.
        if category not in ('connection','processing','delivery','attachment'):
            return
        code = str(code)
        if not code.replace('_','').isalnum() or len(code)>64:
            code = 'unknown'
        with self.db:
            self.prune_diagnostics()
            self.db.execute('INSERT INTO diagnostic_errors VALUES(?,?,?)', (time.time(),category,code))

    def matching_connections(self, conn):
        account = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?',(conn,)).fetchone()
        if not account:
            return [conn]
        return [r[0] for r in self.db.execute('SELECT conn FROM connection_users WHERE user_id=?',(account[0],))]

    def archived_message(self, conn, chat, mid):
        row = self.db.execute('SELECT body FROM messages WHERE conn=? AND chat=? AND id=?',
                              (conn,chat,mid)).fetchone()
        if row:
            return json.loads(row[0]),False
        # A previous connection is eligible only for the SAME enrolled account.
        for previous in self.matching_connections(conn):
            if previous==conn:
                continue
            row = self.db.execute('SELECT body FROM messages WHERE conn=? AND chat=? AND id=?',
                                  (previous,chat,mid)).fetchone()
            if row:
                return json.loads(row[0]),True
        return None,False

    def deletion_details(self, conn, chat, mid, message, previous):
        records = []
        cutoff = time.time()-DIAGNOSTIC_DAYS*86400
        for candidate in self.matching_connections(conn):
            records.extend(self.db.execute('SELECT kind,author,sent_at,received_at,result,event '
                                           'FROM diagnostic_events WHERE conn=? AND chat=? AND mid=? '
                                           'AND event IN (\'original\',\'edit\') AND received_at>=?',
                                           (candidate,chat,mid,cutoff)).fetchall())
        records.sort(key=lambda r:r[3])
        record = next((r for r in records if r[5]=='original'),records[0] if records else None)
        kind = message_type(message) if message else record[0] if record else 'unknown'
        author = (message or {}).get('from',{}).get('id') if message else record[1] if record else None
        account = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?',(conn,)).fetchone()
        direction = ('исходящее' if author==account[0] else 'входящее') if author is not None and account else 'неизвестно'
        lines = [f'Тип: {TYPE_NAMES[kind]} | Направление: {direction}']
        if message:
            lines.append('Копия найдена под прежним подключением этого аккаунта.' if previous else 'Копия сохранена.')
        elif record:
            reasons = {'received':'обработка не завершена', 'processing_error':'ошибка обработки',
                       'skipped_connection':'подключение выключено или аккаунт не подключён',
                       'skipped_consent':'получено до разрешения на сбор', 'saved':'запись архива не найдена'}
            lines.append('Копия отсутствует. Причина: '+reasons.get(record[4],'состояние не определено')+'.')
        else:
            lines.append('Копия отсутствует. В архиве и диагностике за 7 дней исходное сообщение не найдено. '
                         'Telegram передал только ID удаления; тип определить нельзя.')
        if record:
            received = time.strftime('%d.%m.%Y %H:%M:%S',time.gmtime(record[3]+10800))
            lines.append(f'Получено ботом: {received} МСК.')
            if record[5]!='original':
                lines.append('Найдена только правка, получение исходной версии не зафиксировано.')
        errors = self.db.execute('SELECT category,code,count(*) FROM diagnostic_errors WHERE at>=? '
                                 'GROUP BY category,code ORDER BY category,code',(time.time()-300,)).fetchall()
        if not message and errors:
            labels = {'connection':'связь','processing':'обработка','delivery':'доставка','attachment':'вложение'}
            lines.append('За последние 5 минут были ошибки: '+', '.join(
                         f'{labels[c]} {code} ({n})' for c,code,n in errors)+'. Это не доказывает причину отсутствия копии.')
        return '\n'.join(lines)

    def member(self, user_id):
        if user_id == int(self.get('owner')):
            return bool(user_id)
        row = self.db.execute('SELECT accepted FROM participants WHERE user_id=?', (user_id,)).fetchone()
        return bool(row and row[0])

    def enqueue(self, key, text=None, message=None, recipient=None, source=None, activation=None, guide=False, participant_event=False):
        target = {} if recipient is None else {'recipient': recipient}
        if source is not None:
            target['source_user'] = source
        if participant_event:
            target['participant_event'] = True
        if activation is not None:
            target['activation'] = activation
        if recipient is not None:
            key += f':to:{recipient}'
        if text:
            for index in range(0, len(text), 1800):
                body = json.dumps({**target, 'text': text[index:index+1800]})
                self.db.execute('INSERT OR IGNORE INTO outbox(key,body) VALUES(?,?)',
                                (f'{key}:text:{index}', body))
        if guide:
            self.db.execute('INSERT OR IGNORE INTO outbox(key,body) VALUES(?,?)',
                            (key + ':guide', json.dumps({**target, 'guide': True})))
        if message and attachment(message)[0]:
            self.db.execute('INSERT OR IGNORE INTO outbox(key,body) VALUES(?,?)',
                            (key + ':media', json.dumps({**target, 'message': message})))

    def shared_invite(self, rotate=False):
        token = self.get('shared_invite_token', '')
        if rotate or not token:
            token = secrets.token_urlsafe(24)
            self.set('shared_invite_token', token)
        return token

    def is_shared_invite(self, digest):
        token = self.get('shared_invite_token', '')
        return bool(token and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), digest))

    def activation_pending(self, activation):
        user_id, digest = activation['user_id'], activation['digest']
        participant = self.db.execute('SELECT accepted,pending_hash FROM participants WHERE user_id=?',
                                      (user_id,)).fetchone()
        if not participant or participant[0] or participant[1] != digest:
            return False
        if self.is_shared_invite(digest):
            return True
        invitation = self.db.execute('SELECT expires,used_by FROM invitations WHERE digest=?', (digest,)).fetchone()
        return bool(invitation and invitation[0]>time.time() and invitation[1]==user_id)

    def activate(self, activation):
        if not self.activation_pending(activation):
            return
        user_id = activation['user_id']
        self.db.execute('UPDATE participants SET accepted=1,pending_hash=NULL,consent_at=?,paused_at=NULL,consent_update=? '
                        'WHERE user_id=?', (time.time(),max(activation['update_id'],int(self.get('offset'))-1),user_id))
        row = self.db.execute('SELECT name FROM participants WHERE user_id=?', (user_id,)).fetchone()
        self.enqueue(str(activation['update_id'])+':guide', recipient=user_id, guide=True)
        self.enqueue(str(activation['update_id'])+':joined',
                     f'Участник {row[0]} (ID {user_id}) подключён. Администратор получает копии разрешённой переписки.',
                     recipient=int(self.get('owner')))

    def from_interlocutor(self, conn, message):
        account = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?', (conn,)).fetchone()
        sender = (message or {}).get('from', {}).get('id')
        return bool(account and sender is not None and sender != account[0])

    def notify(self, conn, key, text=None, message=None, participant_event=False):
        row = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?', (conn,)).fetchone()
        if not row or not self.member(row[0]):
            return
        user_id = row[0]
        owner = int(self.get('owner'))
        if user_id == owner:
            self.enqueue(key, text, message)
            return
        if participant_event:
            self.enqueue(key, text, message, recipient=user_id, source=user_id, participant_event=True)
        participant = self.db.execute('SELECT name FROM participants WHERE user_id=?', (user_id,)).fetchone()
        label = f'Участник: {participant[0] if participant else user_id} (ID {user_id})'
        self.enqueue(key + ':admin', label + '\n' + text if text else None,
                     message, recipient=owner, source=user_id)

    def private(self, uid, m):
        owner = int(self.get('owner'))
        sender = m['from']['id']
        text = m.get('text', '').strip()
        command, _, supplied = text.partition(' ')
        command = command.split('@')[0]
        name = ' '.join(filter(None, [m['from'].get('first_name'), m['from'].get('last_name')])) or str(sender)
        def answer(value):
            self.enqueue(str(uid), value, recipient=sender)
        if sender == owner and command in ('/invite', '/invite_reset'):
            token = self.shared_invite(rotate=command == '/invite_reset')
            self.set('admin_label', name)
            answer('Многоразовая ссылка без срока действия:\n'
                   'https://t.me/custos_dialog_bot?start=join_' + token + '\n'
                   'Её можно пересылать: каждый новый человек подключается по той же ссылке. '
                   '/invite — показать эту же ссылку.\n'
                   '/invite_reset — заменить ссылку; старая перестанет принимать новых участников. '
                   'Уже подключённые продолжат работать.')
            return
        if command == '/start' and supplied.startswith('join_') and sender != owner:
            if self.member(sender):
                answer('Ты уже подключён. /status - состояние, /stop - отключиться. '
                       'Администратор получает копии разрешённой переписки.')
                return
            digest = hashlib.sha256(supplied[5:].encode()).hexdigest()
            shared = self.is_shared_invite(digest)
            if not shared:
                invitation = self.db.execute('SELECT expires,used_by FROM invitations WHERE digest=?', (digest,)).fetchone()
                pending = self.db.execute('SELECT pending_hash FROM participants WHERE user_id=?', (sender,)).fetchone()
                reserved_for_sender = bool(invitation and invitation[1]==sender and pending and pending[0]==digest)
                if not invitation or invitation[0] <= time.time() or (invitation[1] is not None and not reserved_for_sender):
                    answer('Приглашение недействительно, истекло или уже использовано. Запроси ссылку у администратора.')
                    return
            self.db.execute('INSERT INTO participants(user_id,name,pending_hash) VALUES(?,?,?) '
                            'ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,pending_hash=excluded.pending_hash',
                            (sender, name, digest))
            if not shared:
                self.db.execute('UPDATE invitations SET used_by=? WHERE digest=?', (sender, digest))
            self.enqueue(str(uid), WELCOME, recipient=sender,
                         activation={'user_id':sender,'digest':digest,'update_id':uid})
            return
        if command == '/stop' and sender != owner:
            self.db.execute('UPDATE participants SET accepted=0,pending_hash=NULL,paused_at=? WHERE user_id=?',
                            (time.time(), sender))
            self.db.execute('UPDATE connections SET enabled=0 WHERE id IN '
                            '(SELECT conn FROM connection_users WHERE user_id=?)', (sender,))
            for key, raw in self.db.execute('SELECT key,body FROM outbox WHERE done=0').fetchall():
                payload = json.loads(raw)
                if payload.get('source_user') == sender or payload.get('activation', {}).get('user_id') == sender:
                    self.db.execute('UPDATE outbox SET done=1 WHERE key=?', (key,))
            answer('Сбор и передача новых копий остановлены. Уже отправленные копии остаются у получателей. '
                   'Также отключи Custos в «Автоматизации чатов» Telegram. '
                   'Для повторного подключения снова открой действующую ссылку-приглашение и подключи бота в Telegram.')
            return
        if not self.member(sender):
            answer('Custos доступен по приглашению администратора.')
            return
        if command in ('/start', '/help'):
            answer(WELCOME + ('\n/invite — пригласить друга.' if sender == owner else ''))
            self.enqueue(str(uid)+':example', recipient=sender, guide=True)
        elif command == '/status':
            if sender == owner:
                count = self.db.execute('SELECT count(*) FROM messages').fetchone()[0]
                active = self.db.execute('SELECT count(*) FROM connections WHERE enabled=1').fetchone()[0]
                members = self.db.execute('SELECT count(*) FROM participants WHERE accepted=1').fetchone()[0]
                answer(f'Custos 0.3.6\nСоединений: {active}\nСообщений: {count}\nУчастников: {members}\n'
                       'Диагностика сообщений: включена, хранение 7 дней.\n'
                       f'Свободно на диске: {shutil.disk_usage(self.root).free//1024**2} МиБ\n/invite - общая ссылка. /invite_reset - заменить ссылку.')
            else:
                count = self.db.execute('SELECT count(*) FROM messages WHERE conn IN '
                                        '(SELECT conn FROM connection_users WHERE user_id=?)', (sender,)).fetchone()[0]
                active = self.db.execute('SELECT count(*) FROM connections WHERE enabled=1 AND id IN '
                                         '(SELECT conn FROM connection_users WHERE user_id=?)', (sender,)).fetchone()[0]
                answer(f'Custos 0.3.6\nТвоих соединений: {active}\nТвоих сообщений: {count}\n'
                       'Администратор получает копии разрешённой переписки. /stop - отключиться.')

    def save(self, conn, m):
        key = (conn, m['chat']['id'], m['message_id'])
        digest = hashlib.sha256(signature(m).encode()).hexdigest()
        body = json.dumps(m)
        self.db.execute('INSERT OR IGNORE INTO versions VALUES(?,?,?,?,?)', (*key,digest,body))
        self.db.execute('INSERT OR REPLACE INTO messages VALUES(?,?,?,?)', (*key,body))

    def connection(self, conn):
        row = self.db.execute('SELECT c.enabled,u.user_id FROM connections c JOIN connection_users u '
                              'ON c.id=u.conn WHERE c.id=?', (conn,)).fetchone()
        if row:
            return bool(row[0]) and self.member(row[1])
        info = self.api.call('getBusinessConnection', business_connection_id=conn)
        user_id = info['user']['id']
        if not self.member(user_id):
            return False
        self.db.execute('INSERT OR REPLACE INTO connection_users VALUES(?,?)', (conn, user_id))
        self.db.execute('INSERT OR REPLACE INTO connections VALUES(?,?)', (conn, int(info['is_enabled'])))
        return info['is_enabled']

    def after_consent(self, conn, update_id):
        row = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?', (conn,)).fetchone()
        if not row:
            return False
        if row[0] == int(self.get('owner')):
            return True
        consent = self.db.execute('SELECT accepted,consent_update FROM participants WHERE user_id=?', (row[0],)).fetchone()
        return bool(consent and consent[0] and update_id > (consent[1] or 0))

    def process(self):
        # Pairing messages can arrive after business updates. Handle pairing first.
        rows = self.db.execute('SELECT id,body FROM inbox WHERE done=0 ORDER BY id').fetchall()
        rows.sort(key=lambda row: 'message' not in json.loads(row[1]))
        for uid, raw in rows:
            update = json.loads(raw)
            if not int(self.get('owner')) and 'message' not in update:
                continue
            try:
                with self.db:
                    self.handle(uid, update)
                    self.db.execute('UPDATE inbox SET done=1 WHERE id=?', (uid,))
            except Exception:
                with self.db:
                    self.diagnostic_result(uid,'processing_error')
                raise
        with self.db:
            self.db.execute('DELETE FROM inbox WHERE done=1')

    def handle(self, uid, u):
        owner = int(self.get('owner'))
        if 'message' in u:
            m = u['message']
            if m['chat']['type'] != 'private' or m.get('from', {}).get('is_bot'):
                return
            sender = m.get('from', {}).get('id')
            if not owner:
                supplied = m.get('text', '').partition(' ')[2].strip()
                if not supplied or not hmac.compare_digest(supplied, self.code):
                    return
                owner = sender
                self.set('owner', owner)
            self.private(uid, m)
            return
        if 'business_connection' in u:
            info = u['business_connection']
            user_id = info['user']['id']
            if not self.member(user_id):
                return
            self.db.execute('INSERT OR REPLACE INTO connection_users VALUES(?,?)', (info['id'], user_id))
            self.db.execute('INSERT OR REPLACE INTO connections VALUES(?,?)',
                            (info['id'], int(info['is_enabled'])))
            self.notify(info['id'], str(uid), 'Автоматизация Custos ' + ('включена.' if info['is_enabled'] else 'отключена.'))
            if user_id != owner:
                self.enqueue(str(uid)+':connection-status', 'Автоматизация Custos ' +
                             ('включена.' if info['is_enabled'] else 'отключена.'), recipient=user_id)
            return
        if 'deleted_business_messages' in u:
            d = u['deleted_business_messages']
            conn = d['business_connection_id']
            if not self.connection(conn):
                self.diagnostic_result(uid,'skipped_connection')
                return
            if not self.after_consent(conn, uid):
                self.diagnostic_result(uid,'skipped_consent')
                return
            for mid in d['message_ids']:
                m, previous = self.archived_message(conn,d['chat']['id'],mid)
                details = self.deletion_details(conn,d['chat']['id'],mid,m,previous)
                self.notify(conn, f'{uid}:{mid}', 'Удалено сообщение\n' + (describe(m) if m else
                             f'Чат: {d["chat"]["id"]} | Сообщение: {mid}')+'\n'+details, m,
                             participant_event=self.from_interlocutor(conn,m))
            self.diagnostic_result(uid,'processed')
            return
        edited = 'edited_business_message' in u
        m = u.get('edited_business_message') or u.get('business_message')
        if not m:
            return
        conn = m['business_connection_id']
        if not self.connection(conn):
            self.diagnostic_result(uid,'skipped_connection')
            return
        if not self.after_consent(conn, uid):
            self.diagnostic_result(uid,'skipped_consent')
            return
        row = self.db.execute('SELECT body FROM messages WHERE conn=? AND chat=? AND id=?',
                              (conn,m['chat']['id'],m['message_id'])).fetchone()
        old = json.loads(row[0]) if row else None
        self.save(conn,m)
        self.diagnostic_result(uid,'saved')
        if not edited and old is None:
            self.notify(conn, str(uid)+':original', 'Сохранено сообщение\n' + describe(m), m)
        if edited and (not old or signature(old) != signature(m)):
            self.notify(conn, str(uid), 'Изменено сообщение\nБыло:\n' +
                         (describe(old) if old else 'Исходная версия отсутствует') + '\n\nСтало:\n' + describe(m), old,
                         participant_event=self.from_interlocutor(conn,m))
            if attachment(m)[0]:
                self.notify(conn, str(uid)+':new', message=m, participant_event=self.from_interlocutor(conn,m))
        reply = m.get('reply_to_message')
        account = self.db.execute('SELECT user_id FROM connection_users WHERE conn=?', (conn,)).fetchone()[0]
        if not edited and m.get('from',{}).get('id') == account and reply:
            # Some replies expose media, some only an inaccessible placeholder.
            known = self.db.execute('SELECT body FROM messages WHERE conn=? AND chat=? AND id=?',
                                    (conn,reply['chat']['id'],reply['message_id'])).fetchone()
            if not known:
                self.save(conn,reply)
            kind, _ = attachment(reply)
            self.notify(conn, str(uid)+':reply', 'Копия по твоему ответу\n' + describe(reply) +
                         ('' if kind else '\nTelegram не передал доступное вложение.'), reply,
                         participant_event=self.from_interlocutor(conn,reply))

    def download_one(self):
        # Local backups expire after 7 days; metadata and Telegram file_id remain.
        for path in self.media.glob('*.bin'):
            if path.stat().st_mtime < time.time()-7*86400:
                path.unlink()
                with self.db:
                    self.db.execute("UPDATE files SET path=NULL,state='expired' WHERE path=?", (str(path),))
        row = self.db.execute("SELECT id,attempts FROM files WHERE state='pending' AND next_try<=? LIMIT 1",
                              (time.time(),)).fetchone()
        if not row:
            return
        fid, attempts = row
        used = sum(p.stat().st_size for p in self.media.glob('*.bin'))
        limit = min(20*1024**2, self.quota-used, shutil.disk_usage(self.root).free-2*1024**3)
        if limit <= 0:
            state, path = 'pending', None
        else:
            dest = self.media / (hashlib.sha256(fid.encode()).hexdigest()+'.bin')
            try:
                self.api.download(fid, dest, limit)
                state, path = 'saved', str(dest)
            except APIError as e:
                state, path = ('unavailable' if e.code in (400,403,404,413) else 'pending'), None
                self.record_error('attachment',e.code)
                LOG.warning('Attachment backup: code=%s', e.code)
        with self.db:
            self.db.execute('UPDATE files SET state=?,path=?,attempts=attempts+1,next_try=? WHERE id=?',
                            (state,path,time.time()+(3600 if limit<=0 else min(3600,2**min(attempts+1,11))),fid))

    def deliver_one(self):
        owner = int(self.get('owner'))
        if not owner:
            return
        row = self.db.execute('SELECT key,body,attempts FROM outbox WHERE done=0 AND next_try<=? '
                              'ORDER BY rowid LIMIT 1', (time.time(),)).fetchone()
        if not row:
            return
        key, raw, attempts = row
        body = json.loads(raw)
        activation = body.get('activation')
        if activation and not self.activation_pending(activation):
            with self.db:
                self.db.execute('UPDATE outbox SET done=1 WHERE key=?', (key,))
            return
        source = body.get('source_user')
        if source is not None and not self.member(source):
            with self.db:
                self.db.execute('UPDATE outbox SET done=1 WHERE key=?', (key,))
            return
        recipient = int(body.get('recipient', owner))
        # Only explicitly selected events may reach their own participant.
        # Old ordinary-copy entries and cross-participant deliveries are cancelled.
        if source is not None and recipient != owner and (recipient != source or not body.get('participant_event')):
            with self.db:
                self.db.execute('UPDATE outbox SET done=1 WHERE key=?', (key,))
            return
        try:
            if 'text' in body:
                self.api.call('sendMessage', chat_id=recipient, text=body['text'])
            elif body.get('guide'):
                self.api.call('sendPhoto', upload=('photo', GUIDE_PATH), chat_id=recipient, caption=GUIDE_CAPTION)
            else:
                kind, item = attachment(body['message'])
                fid = item['file_id']
                try:
                    self.api.call(MEDIA[kind], chat_id=recipient, **{kind:fid})
                except APIError as e:
                    if e.code != 400:
                        raise
                    backup = self.db.execute("SELECT path FROM files WHERE id=? AND state='saved'", (fid,)).fetchone()
                    if backup and Path(backup[0]).is_file():
                        self.api.call(MEDIA[kind], upload=(kind, backup[0]), chat_id=recipient)
                    else:
                        # Some accessible files cannot be reused by file_id.
                        # Download through getFile and upload the actual bytes.
                        limit = min(20*1024**2, self.quota,
                                    shutil.disk_usage(self.root).free-2*1024**3)
                        try:
                            if limit <= 0:
                                raise APIError(413)
                            with tempfile.TemporaryDirectory(prefix='upload-', dir=self.media) as temporary:
                                path = Path(temporary) / ('attachment.jpg' if kind == 'photo' else 'attachment.bin')
                                self.api.download(fid, path, limit)
                                self.api.call(MEDIA[kind], upload=(kind, path), chat_id=recipient)
                            with self.db:
                                self.set('media_uploads', int(self.get('media_uploads')) + 1)
                            LOG.info('Attachment delivered via download and upload')
                        except APIError as download_error:
                            if download_error.code not in (400,403,404,413):
                                raise
                            LOG.warning('Attachment download/upload unavailable: code=%s', download_error.code)
                            self.record_error('attachment',download_error.code)
                            self.api.call('sendMessage', chat_id=recipient,
                                          text='Не удалось сохранить вложение: Telegram отказал в загрузке '
                                          'или отправке файла либо превышен лимит размера/места '
                                          f'(код {download_error.code}).')
            with self.db:
                if activation:
                    self.activate(activation)
                self.db.execute('UPDATE outbox SET done=1 WHERE key=?', (key,))
        except APIError as e:
            self.record_error('delivery',e.code)
            delay = max(e.delay, min(3600, 2**min(attempts+1,11)))
            with self.db:
                self.db.execute('UPDATE outbox SET attempts=attempts+1,next_try=? WHERE key=?',
                                (time.time()+delay,key))
            LOG.warning('Notification retry: code=%s', e.code)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    config = json.loads(Path(os.environ.get('CUSTOS_CONFIG','/etc/custos/config.json')).read_text())
    bot = Custos(config.get('data_dir','/var/lib/custos'), API(config['token']), config['setup_code'])
    import fcntl
    lock = (bot.root / 'process.lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    running = True
    def stop(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    bot.api.call('getMe')
    webhook = bot.api.call('getWebhookInfo')
    if webhook.get('url'):
        raise SystemExit('Webhook already configured. Stop existing deployment before polling.')
    LOG.info('Custos 0.3.6 started')
    while running:
        try:
            updates = bot.api.call('getUpdates', offset=int(bot.get('offset')), timeout=5,
                                   allowed_updates=UPDATES)
            bot.ingest(updates)
            bot.process()
            for _ in range(10):
                bot.deliver_one()
        except APIError as error:
            bot.record_error('connection',error.code)
            LOG.warning('Telegram connection: code=%s', error.code)
            time.sleep(max(2, min(error.delay, 30)))
        except Exception as error:
            bot.record_error('processing',type(error).__name__)
            LOG.error('Internal error type=%s', type(error).__name__)
            time.sleep(3)
    bot.db.close()


if __name__ == '__main__':
    main()


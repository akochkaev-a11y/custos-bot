import json
import sqlite3
import time
import unittest
from unittest.mock import patch
import test_custos as helpers
from custos import Custos, message_type
message = helpers.message


class DiagnosticTests(unittest.TestCase):
    setUp = helpers.ArchiveTests.setUp
    tearDown = helpers.ArchiveTests.tearDown
    event = helpers.ArchiveTests.event
    pair = helpers.ArchiveTests.pair
    queued = helpers.ArchiveTests.queued
    join_friend = helpers.ArchiveTests.join_friend
    friend_message = helpers.ArchiveTests.friend_message
    def test_receipt_is_metadata_only_and_repeated_update_is_not_duplicated(self):
        self.pair()
        m=message(text='PRIVATE CONTENT')
        m['photo']=[{'file_id':'PRIVATE FILE ID','file_unique_id':'unique'}]
        update={'update_id':11,'business_message':m}
        self.bot.ingest([update])
        row=self.bot.db.execute('SELECT kind,author,result,has_file FROM diagnostic_events').fetchone()
        self.assertEqual(row,('photo',100,'received',1))
        self.bot.process()
        self.bot.ingest([update])
        rows=self.bot.db.execute('SELECT * FROM diagnostic_events').fetchall()
        self.assertEqual(len(rows),1)
        self.assertNotIn('PRIVATE',str(rows))
        self.assertEqual(self.bot.db.execute('SELECT result FROM diagnostic_events').fetchone()[0],'saved')

    def test_known_photo_deletion_has_type_direction_and_receipt_time(self):
        self.pair()
        m=message(text='')
        m['photo']=[{'file_id':'fid'}]
        self.event(11,business_message=m)
        self.event(12,deleted_business_messages={'business_connection_id':'conn','chat':{'id':123},'message_ids':[1]})
        text=next(q['text'] for q in self.queued() if q.get('text','').startswith('Удалено'))
        for expected in ('Тип: фото','входящее','Копия сохранена','Получено ботом:','Сообщение: 1'):
            self.assertIn(expected,text)

    def test_outgoing_direction(self):
        self.pair()
        self.event(11,business_message=message(author=42))
        text=self.bot.deletion_details('conn',123,1,message(author=42),False)
        self.assertIn('исходящее',text)

    def test_missing_original_never_invents_category_or_claims_timeout(self):
        self.pair()
        self.event(11,deleted_business_messages={'business_connection_id':'conn','chat':{'id':123},'message_ids':[404]})
        text=next(q['text'] for q in self.queued() if q.get('text','').startswith('Удалено'))
        self.assertIn('Тип: неизвестен',text)
        self.assertIn('Telegram передал только ID',text)
        self.assertNotIn('не успел',text)

    def test_processing_failure_receipt_survives_rollback_and_restart(self):
        self.pair()
        self.bot.ingest([{'update_id':11,'business_message':message()}])
        with patch.object(self.bot,'save',side_effect=sqlite3.OperationalError('private exception text')):
            with self.assertRaises(sqlite3.OperationalError): self.bot.process()
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.assertEqual(self.bot.db.execute('SELECT result FROM diagnostic_events WHERE uid=11').fetchone()[0],'processing_error')
        with self.bot.db:
            self.bot.db.execute("INSERT OR IGNORE INTO connection_users VALUES('conn',42)")
        text=self.bot.deletion_details('conn',123,1,None,False)
        self.assertIn('ошибка обработки',text)
        self.assertIn('Тип: текст',text)
        self.assertNotIn('private exception',text)

    def test_consent_skip_has_specific_reason(self):
        self.pair()
        self.join_friend()
        with self.bot.db:
            self.bot.db.execute('UPDATE participants SET consent_update=100 WHERE user_id=99')
        self.event(30,business_message=self.friend_message())
        self.assertEqual(self.bot.db.execute('SELECT result FROM diagnostic_events WHERE uid=30').fetchone()[0],'skipped_consent')
        text=self.bot.deletion_details('friend99',123,1,None,False)
        self.assertIn('до разрешения',text)

    def test_disabled_connection_is_distinguished(self):
        self.pair()
        self.event(11,business_connection={'id':'conn','user':{'id':42},'is_enabled':False})
        self.event(12,business_message=message())
        self.assertEqual(self.bot.db.execute('SELECT result FROM diagnostic_events WHERE uid=12').fetchone()[0],'skipped_connection')

    def test_previous_connection_only_for_same_account(self):
        self.pair()
        self.event(11,business_message=message())
        with self.bot.db:
            self.bot.db.execute("INSERT INTO connection_users VALUES('new-conn',42)")
            self.bot.db.execute("INSERT INTO connection_users VALUES('other-account',99)")
        found,previous=self.bot.archived_message('new-conn',123,1)
        self.assertTrue(previous)
        self.assertEqual(found['text'],message()['text'])
        self.assertIn('прежним подключением',self.bot.deletion_details('new-conn',123,1,found,previous))
        self.assertEqual(self.bot.archived_message('other-account',123,1),(None,False))

    def test_retention_prunes_only_metadata_once_daily(self):
        self.pair()
        now=time.time()
        self.event(11,business_message=message())
        self.bot.record_error('connection',0)
        with patch('custos.time.time',return_value=now+8*86400):
            self.bot.ingest([])
            self.assertEqual(self.bot.db.execute('SELECT count(*) FROM diagnostic_events').fetchone()[0],0)
            self.assertEqual(self.bot.db.execute('SELECT count(*) FROM diagnostic_errors').fetchone()[0],0)
            # Archive and queued notifications are never part of diagnostic expiry.
            self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)
            self.assertTrue(self.queued())
            queries=[]
            self.bot.db.set_trace_callback(queries.append)
            self.bot.ingest([])
            self.bot.db.set_trace_callback(None)
            self.assertFalse(any('DELETE FROM diagnostic_' in q for q in queries))

    def test_only_recent_errors_are_reported_as_context_not_cause(self):
        self.pair()
        self.bot.record_error('connection',0)
        text=self.bot.deletion_details('conn',123,999,None,False)
        self.assertIn('связь 0 (1)',text)
        self.assertIn('не доказывает причину',text)
        with patch('custos.time.time',return_value=time.time()+301):
            self.assertNotIn('были ошибки',self.bot.deletion_details('conn',123,999,None,False))

    def test_types_do_not_infer_disappearing_media_from_protected_content(self):
        self.assertEqual(message_type({'animation':{'file_id':'a'},'document':{'file_id':'d'}}),'animation')
        self.assertEqual(message_type({'has_protected_content':True}),'unknown')

    def test_migration_preserves_existing_archive_and_owner(self):
        self.pair()
        self.event(11,business_message=message())
        with self.bot.db:
            self.bot.db.execute('DROP TABLE diagnostic_events')
            self.bot.db.execute('DROP TABLE diagnostic_errors')
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.assertEqual(self.bot.get('owner'),'42')
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)


import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from relay import APIError, Relay, UPDATES
from configure import checked_config, collector_id

OWNER, SOURCE, PEER, BOT = 101, 202, 303, 404

class FakeAPI:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.info = {'id':BOT, 'username':'connect_line_bot','can_connect_to_business':True}
        self.webhook = ''
    def call(self, method, **params):
        self.calls.append((method,params))
        if self.fail:
            raise self.fail
        if method=='getMe': return dict(self.info)
        if method=='getWebhookInfo': return {'url':self.webhook}
        if method=='getBusinessConnection':
            return {'id':'conn','user':{'id':SOURCE,'first_name':'Source'},'is_enabled':True}
        return True

class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.api = FakeAPI()
        self.relay = Relay(self.tmp.name,self.api,OWNER,BOT)
    def tearDown(self):
        self.relay.db.close()
        self.tmp.cleanup()
    def update(self, n, key, value):
        self.relay.ingest([{'update_id':n,key:value}])
        self.relay.process()
    def command(self,n,user,text):
        self.update(n,'message',{'from':{'id':user,'first_name':'Account <X>','username':'source_user'},
                               'chat':{'id':user,'type':'private'},'text':text})
    def drain(self):
        for _ in range(100):
            if not self.rows(): return
            with self.relay.db:
                self.relay.db.execute("DELETE FROM meta WHERE key LIKE 'next_send:%'")
                self.relay.db.execute('UPDATE outbox SET next_try=0')
            self.relay.deliver_one()
        self.fail('Queue did not drain')
    def rows(self):
        return self.relay.db.execute('SELECT recipient,source,kind,body FROM outbox').fetchall()
    def join(self,user=SOURCE,n=1):
        self.command(n,user,'/start join_'+self.relay.get('shared_token'))
        self.drain()
        self.api.calls.clear()
    def message(self,n=10,sender=PEER,**kw):
        m={'business_connection_id':'conn','message_id':n,'date':1800000000,
           'chat':{'id':PEER,'type':'private','first_name':'Peer & Co','username':'peer_user'},
           'from':{'id':sender},'text':'Hello <script>'}
        m.update(kw)
        self.update(n,'business_message',m)

    def test_multiuse_link_activates_and_queues_disclosure(self):
        link=self.relay.link()
        self.command(1,SOURCE,'/start join_'+self.relay.get('shared_token'))
        self.assertTrue(self.relay.allowed(SOURCE))
        notice = json.loads(self.rows()[0][3])['text']
        self.assertIn('основной аккаунт',notice)
        self.assertNotIn('Настройки',notice)
        self.drain()
        self.assertTrue(self.relay.allowed(SOURCE))
        self.join(505,2)
        self.assertEqual(self.relay.link(),link)
        self.assertTrue(self.relay.allowed(505))
    def test_bad_link_does_not_authorize(self):
        self.command(1,SOURCE,'/start join_invalid')
        self.drain()
        self.assertFalse(self.relay.allowed(SOURCE))
    def test_rotation_preserves_accepted_join(self):
        self.command(1,SOURCE,'/start join_'+self.relay.get('shared_token'))
        self.command(2,OWNER,'/invite_reset')
        self.drain()
        self.assertTrue(self.relay.allowed(SOURCE))
    def test_incoming_identity_escaping_and_only_collector(self):
        self.join()
        self.message()
        rows=self.rows()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][:2],(OWNER,SOURCE))
        text=json.loads(rows[0][3])['text']
        for term in ('202','303','Входящее','Source','@peer_user','Hello &lt;script&gt;','Peer &amp; Co'):
            self.assertIn(term,text)
        self.drain()
        self.assertEqual(self.api.calls[-1][1]['chat_id'],OWNER)
        self.assertEqual(self.rows(),[])
    def test_outgoing_direction(self):
        self.join()
        self.message(sender=SOURCE)
        self.assertIn('Исходящее',json.loads(self.rows()[0][3])['text'])
    def test_unjoined_account_is_ignored(self):
        self.message()
        self.assertEqual(self.rows(),[])
    def test_edit_delete_and_reply_media_are_not_copied(self):
        self.join()
        for n,key in ((5,'edited_business_message'),(6,'deleted_business_messages')):
            self.update(n,key,{'chat':{'id':PEER,'type':'private'}})
        self.assertEqual(self.rows(),[])
        self.message(reply_to_message={'photo':[{'file_id':'disappearing'}]})
        self.drain()
        self.assertEqual([x[0] for x in self.api.calls],['getBusinessConnection','sendMessage'])
        self.assertNotIn('edited_business_message',UPDATES)
    def test_media_relay_uses_file_id_no_download(self):
        self.join()
        self.message(text='',photo=[{'file_id':'small'},{'file_id':'large'}])
        self.drain()
        self.assertIn(('sendPhoto',{'chat_id':OWNER,'photo':'large'}),self.api.calls)
        self.assertFalse(any(m=='getFile' for m,p in self.api.calls))
    def test_media_unavailable_becomes_notice(self):
        self.join()
        self.message(text='',photo=[{'file_id':'photo'}])
        self.relay.db.execute("DELETE FROM outbox WHERE kind='text'")
        self.relay.db.commit()
        self.api.fail=APIError(400)
        self.relay.deliver_one()
        self.api.fail=None
        self.drain()
        self.assertEqual(self.api.calls[-1][0],'sendMessage')
        self.assertIn('недоступно',self.api.calls[-1][1]['text'])
    def test_user_commands_and_repeated_start_are_silent(self):
        for n, command in enumerate(('/help', '/status', '/stop'), 1):
            self.command(n,SOURCE,command)
        self.assertEqual(self.rows(),[])
        self.join(n=4)
        self.message()
        previous = self.rows()
        for n, command in enumerate(('/start join_'+self.relay.get('shared_token'),
                                     '/help', '/status', '/stop'), 11):
            self.command(n,SOURCE,command)
        self.assertTrue(self.relay.allowed(SOURCE))
        self.assertEqual(self.rows(),previous)
    def test_restart_does_not_repeat_completed_update(self):
        self.join()
        self.message()
        self.drain()
        self.relay.db.close()
        self.relay=Relay(self.tmp.name,self.api,OWNER,BOT)
        self.message(n=10)
        self.assertEqual(self.rows(),[])
    def test_retry_429_retains_queue(self):
        self.join()
        self.message()
        self.api.fail=APIError(429,15)
        self.relay.deliver_one()
        row=self.relay.db.execute('SELECT attempts,next_try FROM outbox').fetchone()
        self.assertEqual(row[0],1)
        self.assertGreater(row[1],0)
        self.api.fail=None
        self.drain()
    def test_delivery_keeps_header_and_media_order_during_backoff(self):
        self.join()
        self.message(text='',photo=[{'file_id':'photo'}])
        self.message(n=11,text='Next message')
        self.api.fail=APIError(429,15)
        self.relay.deliver_one()
        self.api.fail=None
        calls=len(self.api.calls)
        self.relay.deliver_one()
        self.assertEqual(len(self.api.calls),calls)
        self.drain()
        methods=[m for m,p in self.api.calls if m.startswith('send')]
        self.assertEqual(methods,['sendMessage','sendMessage','sendPhoto','sendMessage'])
    def test_own_bot_loop_is_ignored(self):
        self.join()
        self.message(sender=BOT)
        self.message(n=11,sender_business_bot={'id':BOT})
        self.assertEqual(self.rows(),[])
    def test_skipped_notice_does_not_block_relay(self):
        self.command(1,SOURCE,'/start join_'+self.relay.get('shared_token'))
        self.relay.deliver_one()
        self.assertEqual(self.api.calls,[])
        self.message(n=2)
        self.relay.deliver_one()
        self.assertEqual(self.api.calls[-1][1]['chat_id'],OWNER)
        self.relay.deliver_one()
        self.assertEqual(self.rows(),[])
        self.assertEqual([p['chat_id'] for m,p in self.api.calls if m=='sendMessage'],[OWNER])
    def test_connection_received_before_invite_works_after_registration(self):
        self.update(1,'business_connection',{'id':'conn','user':{'id':SOURCE},'is_enabled':True})
        self.message(n=2)
        self.assertEqual(self.rows(),[])
        self.command(3,OWNER,'/status')
        self.assertIn('Подключений: 0',json.loads(self.rows()[0][3])['text'])
        self.drain()
        self.join(n=4)
        self.command(5,OWNER,'/status')
        self.assertIn('Подключений: 1',json.loads(self.rows()[0][3])['text'])
        self.drain()
        self.message(n=6)
        self.assertEqual(self.rows()[0][:2],(OWNER,SOURCE))

    def test_disabled_connection_is_ignored(self):
        self.join()
        self.update(5,'business_connection',{'id':'conn','user':{'id':SOURCE},'is_enabled':False})
        self.message()
        self.assertEqual(self.rows(),[])

class ConfigurationTests(unittest.TestCase):
    def test_valid_config(self):
        api=FakeAPI()
        config=checked_config('test-token',api,OWNER)
        self.assertEqual(config['owner'],OWNER)
        self.assertIn(('setMyName',{'name':'Connect Bot'}),api.calls)
    def test_existing_config_retries_rate_limited_check_without_renaming(self):
        api = FakeAPI()
        original = api.call
        with patch.object(api,'call',side_effect=[APIError(429, 3), original('getMe'), {'url':''}]) as call:
            with patch('configure.time.sleep') as sleep:
                checked_config('test-token',api,OWNER,{'owner':OWNER,'bot_id':BOT})
            sleep.assert_called_once_with(3)
            self.assertEqual([entry.args[0] for entry in call.call_args_list],
                             ['getMe','getMe','getWebhookInfo'])

    def test_identity_owner_webhook_checks(self):
        api=FakeAPI()
        api.info['username']='wrong_bot'
        with self.assertRaises(ValueError): checked_config('test',api,OWNER)
        api.info['username']='connect_line_bot'
        with self.assertRaises(ValueError): checked_config('test',api,OWNER,{'owner':999,'bot_id':BOT})
        api.webhook='https://example.test/hook'
        with self.assertRaises(ValueError): checked_config('test',api,OWNER)
    def test_collector_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'custos.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE meta(key TEXT,value TEXT)')
                db.execute('INSERT INTO meta VALUES(?,?)',('owner',str(OWNER)))
            before=path.read_bytes()
            self.assertEqual(collector_id(path),OWNER)
            self.assertEqual(before,path.read_bytes())

if __name__=='__main__': unittest.main()

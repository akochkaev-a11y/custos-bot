import json
import hashlib
from unittest.mock import patch
from pathlib import Path
import tempfile
import time
import unittest
from custos import APIError, Custos


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.fail = None

    def call(self, method, **params):
        self.calls.append((method,params))
        if self.fail:
            raise self.fail
        if method == 'getBusinessConnection':
            return {'user': {'id':42}, 'is_enabled':True}
        return True

    def download(self, fid, dest, limit):
        dest.write_bytes(b'backup')


def message(mid=1, text='Первый текст', author=100, chat=123):
    return {'message_id':mid,'date':1792030000,'chat':{'id':chat,'type':'private'},
            'from':{'id':author,'first_name':'Test'},'text':text,'business_connection_id':'conn'}


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.api = FakeAPI()
        self.bot = Custos(self.temp.name,self.api,'pair-code')

    def tearDown(self):
        self.bot.db.close()
        self.temp.cleanup()

    def event(self, uid, **event):
        self.bot.ingest([{'update_id':uid,**event}])
        self.bot.process()

    def pair(self):
        self.event(10,message=message(text='/start pair-code',author=42))

    def queued(self):
        return [json.loads(r[0]) for r in self.bot.db.execute('SELECT body FROM outbox')]

    def test_pair_requires_code(self):
        self.event(1,message=message(text='/start',author=99))
        self.assertEqual(self.bot.get('owner'),'0')
        self.pair()
        self.assertEqual(self.bot.get('owner'),'42')
        self.event(11,message=message(text='/start pair-code',author=99))
        self.assertEqual(self.bot.get('owner'),'42')

    def test_deferred_business_before_pairing(self):
        self.event(1,business_message=message())
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
        self.pair()
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)

    def test_new_message_is_copied_immediately_without_local_download(self):
        self.pair()
        m = message()
        m['photo'] = [{'file_id':'fid','file_unique_id':'unique'}]
        self.event(11,business_message=m)
        self.assertTrue(any('Сохранено сообщение' in q.get('text','') for q in self.queued()))
        self.assertTrue(any(q.get('message',{}).get('photo') for q in self.queued()))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM files').fetchone()[0],0)
        count = len(self.queued())
        self.event(12,business_message=m)
        self.assertEqual(len(self.queued()),count)

    def test_original_and_edit(self):
        self.pair()
        self.event(11,business_message=message())
        changed=message(text='Новый текст')
        self.event(12,edited_business_message=changed)
        texts=' '.join(q.get('text','') for q in self.queued())
        self.assertIn('Первый текст',texts)
        self.assertIn('Новый текст',texts)
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM versions').fetchone()[0],2)

    def test_metadata_edit_does_not_notify(self):
        self.pair()
        self.event(11,business_message=message())
        count=len(self.queued())
        changed=message()
        changed['edit_date']=99
        self.event(12,edited_business_message=changed)
        self.assertEqual(len(self.queued()),count)

    def test_delete_and_unknown(self):
        self.pair()
        self.event(11,business_message=message())
        self.event(12,deleted_business_messages={'business_connection_id':'conn','chat':{'id':123},'message_ids':[1,2]})
        texts=' '.join(q.get('text','') for q in self.queued())
        self.assertIn('Удалено сообщение',texts)
        self.assertIn('Первый текст',texts)
        self.assertIn('Копия отсутствует',texts)

    def test_chat_ids_are_separate(self):
        self.pair()
        self.event(11,business_message=message(chat=123))
        self.event(12,business_message=message(chat=456))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],2)

    def test_duplicate_update_not_requeued(self):
        self.pair()
        self.event(11,business_message=message())
        self.event(12,edited_business_message=message(text='changed'))
        count=len(self.queued())
        self.event(12,edited_business_message=message(text='changed'))
        self.assertEqual(len(self.queued()),count)

    def test_foreign_connection_is_ignored(self):
        self.pair()
        self.api.call=lambda method,**kwargs: {'user':{'id':99},'is_enabled':True}
        self.event(11,business_message=message())
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)

    def test_reply_media_and_unavailable(self):
        self.pair()
        reply=message()
        reply['photo']=[{'file_id':'fid','file_unique_id':'unique'}]
        m=message(mid=2,text='👍',author=42)
        m['reply_to_message']=reply
        self.event(11,business_message=m)
        self.assertTrue(any(q.get('message',{}).get('photo') for q in self.queued()))
        m=message(mid=3,text='.',author=42)
        m['reply_to_message']=message(mid=4)
        self.event(12,business_message=m)
        self.assertTrue(any('не передал' in q.get('text','') for q in self.queued()))

    def test_restart_keeps_offset_and_queue(self):
        self.pair()
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.assertEqual(self.bot.get('owner'),'42')
        self.assertEqual(self.bot.get('offset'),'11')
        self.assertTrue(self.queued())

    def test_delivery_retry_retains_payload(self):
        self.pair()
        self.api.fail=APIError(429,60)
        self.bot.deliver_one()
        done,attempts,next_try=self.bot.db.execute('SELECT done,attempts,next_try FROM outbox').fetchone()
        self.assertEqual((done,attempts),(0,1))
        self.assertGreater(next_try,time.time()+50)
        self.api.fail=None
        self.bot.db.execute('UPDATE outbox SET next_try=0')
        self.bot.deliver_one()
        self.assertEqual(self.bot.db.execute('SELECT done FROM outbox').fetchone()[0],1)

    def test_media_local_fallback(self):
        self.pair()
        m=message()
        m['photo']=[{'file_id':'fid','file_unique_id':'unique'}]
        self.event(11,business_message=m)
        self.bot.db.execute("INSERT OR IGNORE INTO files(id,state) VALUES('fid','pending')")
        self.bot.download_one()
        self.assertEqual(self.bot.db.execute('SELECT state FROM files').fetchone()[0],'saved')
        self.bot.db.execute('DELETE FROM outbox')
        self.bot.enqueue('fallback',message=m)
        calls=[]
        def send(method,**params):
            calls.append(params)
            if 'upload' not in params:
                raise APIError(400)
            return True
        self.api.call=send
        self.bot.deliver_one()
        self.assertEqual(len(calls),2)
        self.assertIn('upload',calls[1])


    def prepare_media_delivery(self):
        self.pair()
        self.bot.db.execute('DELETE FROM outbox')
        m=message()
        m['photo']=[{'file_id':'fid','file_unique_id':'unique'}]
        self.bot.enqueue('media-test',message=m)
        return m

    def test_file_id_failure_downloads_and_uploads_bytes(self):
        self.prepare_media_delivery()
        uploads=[]
        def send(method,**params):
            if method == 'sendPhoto' and 'upload' not in params:
                raise APIError(400)
            if 'upload' in params:
                uploads.append(Path(params['upload'][1]).read_bytes())
            return True
        self.api.call=send
        self.bot.deliver_one()
        self.assertEqual(uploads,[b'backup'])
        self.assertEqual(self.bot.get('media_uploads'),'1')
        self.assertEqual(list(self.bot.media.iterdir()),[])
        self.assertEqual(self.bot.db.execute('SELECT done FROM outbox').fetchone()[0],1)

    def test_temporary_download_error_keeps_media_queued(self):
        self.prepare_media_delivery()
        self.api.call=lambda *args,**kwargs: (_ for _ in ()).throw(APIError(400))
        self.api.download=lambda *args: (_ for _ in ()).throw(APIError(0))
        self.bot.deliver_one()
        self.assertEqual(self.bot.db.execute('SELECT done,attempts FROM outbox').fetchone(),(0,1))
        self.assertEqual(list(self.bot.media.iterdir()),[])

    def test_permanent_download_error_reports_failure_without_claiming_saved(self):
        self.prepare_media_delivery()
        notices=[]
        def send(method,**params):
            if method == 'sendPhoto':
                raise APIError(400)
            notices.append(params['text'])
            return True
        self.api.call=send
        self.api.download=lambda *args: (_ for _ in ()).throw(APIError(404))
        self.bot.deliver_one()
        self.assertEqual(len(notices),1)
        self.assertIn('код 404',notices[0])
        self.assertEqual(self.bot.get('media_uploads'),'0')
        self.assertEqual(list(self.bot.media.iterdir()),[])


    def join_friend(self, user_id=99, uid=20, accept=True):
        self.event(uid,message=message(text='/invite',author=42))
        invitation=next(q['text'] for q in reversed(self.queued()) if 'start=join_' in q.get('text',''))
        token=invitation.split('start=join_',1)[1].split()[0]
        self.event(uid+1,message=message(text='/start join_'+token,author=user_id))
        if accept:
            for _ in range(20):
                self.bot.deliver_one()
            self.event(uid+3,business_connection={'id':f'friend{user_id}',
                       'user':{'id':user_id},'is_enabled':True})
        return token

    def friend_message(self, user_id=99, **kwargs):
        m=message(**kwargs)
        m['business_connection_id']=f'friend{user_id}'
        return m

    def test_notice_is_delivered_before_automatic_activation(self):
        self.pair()
        self.join_friend(accept=False)
        self.assertFalse(self.bot.member(99))
        notices=' '.join(q.get('text','') for q in self.queued() if q.get('recipient')==99)
        self.assertIn('Администратор получает копии разрешённой переписки.',notices)
        self.assertNotIn('/accept',notices)
        self.event(24,business_connection={'id':'friend99','user':{'id':99},'is_enabled':True})
        self.assertIsNone(self.bot.db.execute("SELECT * FROM connection_users WHERE conn='friend99'").fetchone())
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))
        self.assertIsNotNone(self.bot.db.execute('SELECT consent_at FROM participants WHERE user_id=99').fetchone()[0])

    def test_legacy_single_use_and_expired_links_still_work_as_before(self):
        self.pair()
        token='legacy-test-token'
        digest=hashlib.sha256(token.encode()).hexdigest()
        self.bot.db.execute('INSERT INTO invitations VALUES(?,?,NULL)',(digest,time.time()+1000))
        self.event(20,message=message(text='/start join_'+token,author=99))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))
        self.event(30,message=message(text='/start join_'+token,author=100))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(100))
        self.bot.db.execute('UPDATE invitations SET expires=0,used_by=NULL')
        self.event(40,message=message(text='/start join_'+token,author=101))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(101))

    def test_stranger_cannot_invite_or_collect(self):
        self.pair()
        self.event(11,message=message(text='/invite',author=999))
        self.event(12,message=message(text='/accept',author=999))
        self.event(13,business_connection={'id':'stranger','user':{'id':999},'is_enabled':True})
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM invitations').fetchone()[0],0)
        self.assertFalse(self.bot.member(999))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM connection_users').fetchone()[0],0)

    def test_only_admin_receives_participant_archive_copies(self):
        self.pair()
        self.join_friend(99,20)
        self.join_friend(100,30)
        self.bot.db.execute('DELETE FROM outbox')
        for uid,user_id in [(40,99),(41,100)]:
            m=self.friend_message(user_id,text=f'private-{user_id}')
            m['photo']=[{'file_id':f'fid-{user_id}','file_unique_id':f'unique-{user_id}'}]
            self.event(uid,business_message=m)
        for q in self.queued():
            source=q['source_user']
            self.assertEqual(q['recipient'],42)
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],2)
        for _ in range(10):
            self.bot.deliver_one()
        photos=[params for method,params in self.api.calls if method=='sendPhoto' and 'photo' in params]
        self.assertEqual({(p['chat_id'],p['photo']) for p in photos},
                         {(42,'fid-99'),(42,'fid-100')})

    def test_friend_edits_and_deletes_are_mirrored_without_other_friends(self):
        self.pair()
        self.join_friend(99,20)
        self.join_friend(100,30)
        self.bot.db.execute('DELETE FROM outbox')
        self.event(40,business_message=self.friend_message(text='old'))
        self.event(41,edited_business_message=self.friend_message(text='new'))
        self.event(42,deleted_business_messages={'business_connection_id':'friend99',
                   'chat':{'id':123},'message_ids':[1]})
        copies=self.queued()
        self.assertEqual({q['recipient'] for q in copies},{42,99})
        participant_text=' '.join(q.get('text','') for q in copies if q['recipient']==99)
        self.assertIn('old',participant_text)
        self.assertIn('new',participant_text)
        self.assertNotIn('Сохранено сообщение',participant_text)
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM versions').fetchone()[0],2)
        self.assertTrue(any('Удалено сообщение' in q.get('text','') for q in copies))
        self.assertTrue(any('Было:' in q.get('text','') for q in copies))

    def test_friend_reply_requests_media_for_self_and_admin(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        m=self.friend_message(mid=2,text='emoji',author=99)
        m['reply_to_message']=message(mid=1)
        m['reply_to_message']['photo']=[{'file_id':'reply-fid','file_unique_id':'reply-unique'}]
        self.event(30,business_message=m)
        photos=[q for q in self.queued() if 'message' in q]
        self.assertEqual({q['recipient'] for q in photos},{42,99})

    def test_stop_cancels_both_pending_copies_and_blocks_future_events(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.event(30,business_message=self.friend_message())
        self.event(31,message=message(text='/stop',author=99))
        self.assertFalse(self.bot.member(99))
        self.assertTrue(all(done for (raw,done) in self.bot.db.execute('SELECT body,done FROM outbox')
                            if json.loads(raw).get('source_user')==99))
        self.event(32,business_connection={'id':'friend99','user':{'id':99},'is_enabled':True})
        self.event(33,business_message=self.friend_message(mid=2))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)

    def test_updates_before_notice_delivery_are_not_archived(self):
        self.pair()
        self.join_friend(accept=False)
        self.api.call=lambda method,**params: {'user':{'id':99},'is_enabled':True}
        self.event(22,business_message=self.friend_message())
        self.assertFalse(self.bot.member(99))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))
        self.event(24,business_message=self.friend_message(mid=2))
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)

    def test_notice_delivery_failure_does_not_activate(self):
        self.pair()
        self.join_friend(accept=False)
        self.api.fail=APIError(429,60)
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(99))

    def test_stop_cancels_pending_notice_until_explicit_rejoin(self):
        self.pair()
        token=self.join_friend(accept=False)
        self.event(22,message=message(text='/stop',author=99))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(99))
        self.event(23,message=message(text='/start join_'+token,author=99))
        self.assertFalse(self.bot.member(99))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))

    def test_stop_survives_restart_and_rejoin_requires_a_new_delivered_notice(self):
        self.pair()
        token=self.join_friend()
        self.event(30,message=message(text='/stop',author=99))
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.assertFalse(self.bot.member(99))
        self.event(31,message=message(text='/start join_'+token,author=99))
        self.assertFalse(self.bot.member(99))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))
        self.assertFalse(self.bot.connection('friend99'))

    def test_existing_owner_queue_survives_schema_upgrade(self):
        self.pair()
        self.bot.db.execute('DELETE FROM outbox')
        self.bot.enqueue('legacy',text='existing-owner-copy')
        for table in ('participants','invitations','connection_users'):
            self.bot.db.execute('DROP TABLE '+table)
        self.bot.db.commit()
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.bot.deliver_one()
        self.assertIn(('sendMessage',{'chat_id':42,'text':'existing-owner-copy'}),self.api.calls)
        self.assertEqual(self.bot.get('owner'),'42')

    def test_delivery_checks_revoked_consent_even_without_queue_cleanup(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.event(30,business_message=self.friend_message())
        self.bot.db.execute('UPDATE participants SET accepted=0 WHERE user_id=99')
        before=len(self.api.calls)
        for _ in range(5):
            self.bot.deliver_one()
        self.assertEqual(len(self.api.calls),before)



    def test_help_sends_instruction_and_example_only_to_requesting_member(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.api.calls.clear()
        self.event(30,message=message(text='/help',author=99))
        for _ in range(10):
            self.bot.deliver_one()
        self.assertEqual({params['chat_id'] for method,params in self.api.calls},{99})
        texts=' '.join(params.get('text','') for method,params in self.api.calls)
        self.assertIn('«Изм.»',texts)
        self.assertIn('а не реакцией',texts)
        self.assertTrue(any(method=='sendPhoto' and 'upload' in params for method,params in self.api.calls))



    def test_old_queued_participant_copy_is_cancelled_but_admin_copy_is_sent(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.api.calls.clear()
        self.bot.enqueue('legacy-friend-copy',text='private-old',recipient=99,source=99)
        self.bot.enqueue('admin-copy',text='private-admin',recipient=42,source=99)
        for _ in range(5):
            self.bot.deliver_one()
        self.assertEqual(self.api.calls,[('sendMessage',{'chat_id':42,'text':'private-admin'})])
        self.assertEqual(self.bot.db.execute('SELECT count(*) FROM outbox WHERE done=0').fetchone()[0],0)

    def test_participant_keeps_connection_status_service_message(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.api.calls.clear()
        self.event(30,business_connection={'id':'friend99','user':{'id':99},'is_enabled':False})
        for _ in range(10):
            self.bot.deliver_one()
        self.assertTrue(any(method=='sendMessage' and params['chat_id']==99 and
                            'отключена' in params['text'] for method,params in self.api.calls))



    def test_participant_own_edits_and_deletes_remain_admin_only(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.event(30,business_message=self.friend_message(author=99,text='own old'))
        self.event(31,edited_business_message=self.friend_message(author=99,text='own new'))
        self.event(32,deleted_business_messages={'business_connection_id':'friend99',
                   'chat':{'id':123},'message_ids':[1,404]})
        self.assertEqual({q['recipient'] for q in self.queued()},{42})

    def test_selected_photo_reply_download_upload_reaches_participant_and_admin(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        m=self.friend_message(mid=2,text='heart',author=99)
        reply=message(mid=1,author=100)
        reply['photo']=[{'file_id':'reply-fid','file_unique_id':'reply-unique'}]
        m['reply_to_message']=reply
        self.event(30,business_message=m)
        uploads=[]
        def send(method,**params):
            if method=='sendPhoto':
                if 'upload' not in params:
                    raise APIError(400)
                uploads.append((params['chat_id'],Path(params['upload'][1]).read_bytes()))
            return True
        self.api.call=send
        for _ in range(12):
            self.bot.deliver_one()
        self.assertEqual(set(uploads),{(42,b'backup'),(99,b'backup')})

    def test_selected_event_cannot_be_sent_to_another_participant(self):
        self.pair()
        self.join_friend(99,20)
        self.join_friend(100,30)
        self.bot.db.execute('DELETE FROM outbox')
        self.api.calls.clear()
        self.bot.enqueue('cross-copy',text='private',recipient=100,source=99,participant_event=True)
        self.bot.deliver_one()
        self.assertEqual(self.api.calls,[])

    def test_stop_cancels_pending_selected_events_for_both_recipients(self):
        self.pair()
        self.join_friend()
        self.bot.db.execute('DELETE FROM outbox')
        self.event(30,business_message=self.friend_message(text='old'))
        self.event(31,edited_business_message=self.friend_message(text='new'))
        self.assertTrue(any(q.get('participant_event') for q in self.queued()))
        self.event(32,message=message(text='/stop',author=99))
        self.assertTrue(all(done for raw,done in self.bot.db.execute('SELECT body,done FROM outbox')
                            if json.loads(raw).get('source_user')==99))



    def test_shared_link_is_stable_and_can_be_forwarded_to_many_users(self):
        self.pair()
        token=self.join_friend(99,20)
        self.assertEqual(self.bot.shared_invite(),token)
        self.event(30,message=message(text='/start join_'+token,author=100))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertTrue(self.bot.member(99))
        self.assertTrue(self.bot.member(100))
        self.assertEqual(self.bot.shared_invite(),token)

    def test_shared_link_has_no_expiry(self):
        self.pair()
        token=self.join_friend(99,20)
        with patch('custos.time.time',return_value=time.time()+365*86400):
            self.event(30,message=message(text='/start join_'+token,author=100))
            for _ in range(20):
                self.bot.deliver_one()
        self.assertTrue(self.bot.member(100))

    def test_rotation_invalidates_old_pending_link_but_keeps_existing_members(self):
        self.pair()
        old=self.join_friend(99,20)
        self.event(30,message=message(text='/start join_'+old,author=100))
        self.event(31,message=message(text='/invite_reset',author=42))
        new=self.bot.shared_invite()
        self.assertNotEqual(old,new)
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(100))
        self.assertTrue(self.bot.member(99))
        self.event(40,message=message(text='/start join_'+old,author=101))
        self.event(41,message=message(text='/start join_'+new,author=102))
        for _ in range(20):
            self.bot.deliver_one()
        self.assertFalse(self.bot.member(101))
        self.assertTrue(self.bot.member(102))

    def test_participant_cannot_rotate_shared_link(self):
        self.pair()
        token=self.join_friend()
        self.event(30,message=message(text='/invite_reset',author=99))
        self.assertEqual(self.bot.shared_invite(),token)
        self.event(31,message=message(text='/invite_reset',author=999))
        self.assertEqual(self.bot.shared_invite(),token)

    def test_shared_link_survives_restart(self):
        self.pair()
        token=self.join_friend()
        self.bot.db.close()
        self.bot=Custos(self.temp.name,self.api,'pair-code')
        self.assertEqual(self.bot.shared_invite(),token)


if __name__=='__main__':
    unittest.main()

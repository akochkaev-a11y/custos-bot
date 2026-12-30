import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from relay import Relay, UPDATES


class AdminOnlyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.api = Mock()
        self.relay = Relay(self.directory, self.api, owner=101, bot_id=404)
        self.addCleanup(self.relay.db.close)

    def send(self, update):
        self.relay.ingest([{'update_id': 1, **update}])
        self.relay.process()
        self.relay.deliver_one()

    def test_owner_gets_status(self):
        self.send({'message': {'from': {'id': 101}, 'chat': {'id': 101, 'type': 'private'},
                               'text': '/status'}})
        self.api.call.assert_called_once_with(
            'sendMessage', chat_id=101, text='Connect Bot работает. Пересылка переписки отключена.'
        )

    def test_non_owner_gets_no_reply(self):
        self.send({'message': {'from': {'id': 202}, 'chat': {'id': 202, 'type': 'private'},
                               'text': '/start join_old'}})
        self.api.call.assert_not_called()

    def test_business_events_are_ignored(self):
        self.assertEqual(UPDATES, ['message'])
        self.send({'business_message': {'text': 'Private text', 'photo': [{'file_id': 'example'}]}})
        self.api.call.assert_not_called()

    def test_old_queue_is_not_used(self):
        (self.directory / 'queue.sqlite3').write_bytes(b'old queue')
        self.relay.deliver_one()
        self.api.call.assert_not_called()
        self.assertEqual((self.directory / 'queue.sqlite3').read_bytes(), b'old queue')

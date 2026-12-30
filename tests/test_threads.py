"""
Recovery of the bot threads after errors.

bot.py creates its clients on import, so it is loaded here with the external clients replaced by mocks.
"""
import importlib.util
import pathlib
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
import requests
from telebot.apihelper import ApiTelegramException

SRC = pathlib.Path(__file__).parent.parent / 'src'
RESET = requests.exceptions.ConnectionError('Connection reset by peer: /bot123:SECRET/editMessageText')
USER = 'user_1'


class StopThread(BaseException):
    """Leaves the endless loop of a thread; not an Exception, so the thread cannot swallow it."""


class FakeDatabase:
    """Keeps one status message per chat, like the messages table."""

    def __init__(self, get_hash):
        self.get_hash = get_hash
        self.rows = {}
        self.queue_counter = 0

    def add(self, chat_id, state='updated', age_hours=1):
        """Put a status message with outdated content."""
        created = datetime.now() - timedelta(hours=age_hours)
        self.rows[chat_id] = ['100', chat_id, created, created, 'old-hash', state]

    def get_users(self):
        """All chats are allowed users."""
        return [{'user_id': chat_id} for chat_id in self.rows]

    def get_user_queue(self, user_id):  # pylint: disable=unused-argument
        """Queue statistics."""
        return {'counter': self.queue_counter}

    def get_user_processed(self, user_id):  # pylint: disable=unused-argument
        """Processed statistics."""
        return {'counter': 0}

    def get_considered_message(self, message_type, chat_id):  # pylint: disable=unused-argument
        """Copy of the row."""
        return tuple(self.rows[chat_id]) if chat_id in self.rows else None

    def update_message_state(self, message_type, chat_id, state):  # pylint: disable=unused-argument
        """Only the state changes."""
        self.rows[chat_id][5] = state

    def keep_message(self, message_id, chat_id, message_content, **kwargs):
        """Save the content hash and the state."""
        row = self.rows[chat_id]
        row[0], row[4], row[5] = message_id, self.get_hash(message_content), kwargs['state']
        if kwargs.get('recreated'):
            row[2] = datetime.now()


def api_error(description):
    """The error telebot raises for a 400 response."""
    return ApiTelegramException('editMessageText', None, {'error_code': 400, 'description': f'Bad Request: {description}'})


@pytest.fixture(name='bot')
def fixture_bot(monkeypatch):
    """bot.py with mocked clients and without real sleeps."""
    monkeypatch.syspath_prepend(str(SRC))
    for name in ('vault', 'telegram', 'users', 'modules.database', 'modules.downloader', 'modules.uploader', 'modules.metrics', 'modules.webui'):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    spec = importlib.util.spec_from_file_location('bot_under_test', SRC / 'bot.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.database = FakeDatabase(module.get_hash)
    module.tg = MagicMock()
    module.tg.send_styled_message.return_value.message_id = '200'
    module.bot = MagicMock()
    # Replace the name in both modules, not time.sleep itself: other tests leave threads that would use the mock
    module.time = MagicMock()
    monkeypatch.setitem(module.keep_running.__globals__, 'time', module.time)
    return module


def run_cycles(bot, cycles):
    """Run the updater thread for the given number of cycles."""
    bot.time.sleep.side_effect = [None] * cycles + [StopThread]
    with pytest.raises(StopThread):
        bot.status_message_updater_thread()


def test_updater_retries_after_connection_reset(bot):
    """The production failure: the thread survives and the same content is sent again."""
    bot.database.add(USER)
    bot.tg.send_styled_message.side_effect = [RESET, MagicMock()]
    run_cycles(bot, 2)
    assert bot.tg.send_styled_message.call_count == 2
    assert bot.database.rows[USER][5] == 'updated'
    assert bot.database.rows[USER][4] != 'old-hash'


def test_updater_continues_with_other_users(bot):
    """An error for one user does not stop the updates for the next one."""
    bot.database.add('user_1')
    bot.database.add('user_2')
    bot.tg.send_styled_message.side_effect = [RESET, MagicMock()]
    run_cycles(bot, 1)
    assert bot.database.rows['user_1'][4] == 'old-hash'
    assert bot.database.rows['user_2'][4] != 'old-hash'


def test_updater_survives_database_error(bot):
    """get_users() is outside of the per-user handling."""
    bot.database.add(USER)
    bot.database.get_users = MagicMock(side_effect=[RuntimeError('database is down'), [{'user_id': USER}]])
    run_cycles(bot, 3)
    assert bot.database.rows[USER][4] != 'old-hash'


def test_stale_updating_state_is_taken_over(bot):
    """A state nobody released does not block the update forever."""
    bot.database.add(USER, state='updating')
    bot.update_status_message(user_id=USER)
    assert bot.time.sleep.call_count == bot.STATUSES_MESSAGE_LOCK_TIMEOUT
    assert bot.database.rows[USER][5] == 'updated'


def test_not_modified_counts_as_updated(bot):
    """Telegram applied the edit, but the response was lost: the retry must not fail forever."""
    bot.database.add(USER)
    bot.tg.send_styled_message.side_effect = api_error('message is not modified')
    bot.update_status_message(user_id=USER)
    assert bot.database.rows[USER][0] == '100'
    assert bot.database.rows[USER][4] != 'old-hash'


def test_deleted_message_is_sent_again(bot):
    """The user removed the widget from the chat."""
    bot.database.add(USER)
    bot.tg.send_styled_message.side_effect = [api_error('message to edit not found'), MagicMock(message_id='200')]
    bot.update_status_message(user_id=USER)
    assert bot.database.rows[USER][0] == '200'


def test_renew_when_old_message_is_already_deleted(bot):
    """The daily renewal does not depend on the deletion of the old message."""
    bot.database.add(USER, age_hours=30)
    bot.bot.delete_message.side_effect = api_error('message to delete not found')
    bot.update_status_message(user_id=USER)
    assert bot.database.rows[USER][0] == '200'


def test_queue_handler_survives_database_error(bot):
    """The queue thread is restarted after an error outside of its own handlers."""
    bot.database.get_message_from_queue = MagicMock(side_effect=[RuntimeError('database is down'), StopThread])
    with pytest.raises(StopThread):
        bot.queue_handler_thread()
    assert bot.database.get_message_from_queue.call_count == 2


def test_token_is_not_logged(bot, monkeypatch):
    """Network errors contain the URL with the token."""
    bot.database.add(USER)
    bot.tg.send_styled_message.side_effect = RESET
    log = MagicMock()
    monkeypatch.setattr(bot, 'log', log)
    run_cycles(bot, 1)
    assert 'bot***' in str(log.error.call_args)
    assert 'SECRET' not in str(log.error.call_args)

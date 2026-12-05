import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj

from guardpvdbot import Profile, build_worker


class FakeBot:
    class Session:
        def middleware(self):
            return lambda fn: fn

    def __init__(self):
        self.session = self.Session()
        self.sent = []
        self.approved = []
        self.forwarded = []

    async def send_message(self, user, text, **kwargs):
        self.sent.append((user, text))

    async def approve_chat_join_request(self, chat, user):
        self.approved.append((chat, user))

    async def forward_message(self, *args):
        self.forwarded.append(args)


class TwoBotsTest(unittest.IsolatedAsyncioTestCase):
    async def test_same_candidate_is_isolated_in_two_bots(self):
        with tempfile.TemporaryDirectory() as temp:
            def profile(name, group, admin):
                return Profile(name, name.upper(), str(Path(temp) / (name+'.sqlite')),
                               admin, group, name+'-check', name+'-approved', 'declined', 'expired')

            configs = [profile('first', -10001, 1001), profile('second', -10002, 1002)]
            bots = [FakeBot(), FakeBot()]
            workers = [build_worker(p, b) for p, b in zip(configs, bots)]
            await asyncio.gather(*(w.init_db() for w in workers))
            candidate = Obj(id=42, username='synthetic', full_name='Test Candidate')
            await asyncio.gather(*(
                w.dispatcher.chat_join_request.handlers[0].callback(
                    Obj(from_user=candidate, chat=Obj(id=p.group_id))
                ) for w, p in zip(workers, configs)
            ))
            self.assertEqual(bots[0].sent, [(42, 'first-check')])
            self.assertEqual(bots[1].sent, [(42, 'second-check')])
            message = Obj(from_user=candidate, chat=Obj(type='private', id=42), text='test reply', message_id=44)
            await workers[1].dispatcher.message.handlers[0].callback(message)
            self.assertEqual(bots[1].forwarded, [(1002,42,44)])
            self.assertEqual(bots[0].forwarded, [])
            answers = []
            async def answer(*args, **kwargs):
                answers.append(args[0])
            async def edit_text(*args):
                pass
            handler = workers[1].dispatcher.callback_query.handlers[0].callback
            await handler(Obj(from_user=Obj(id=1001), data='accept:42', answer=answer, message=Obj(edit_text=edit_text)))
            self.assertEqual(bots[1].approved, [])
            await handler(Obj(from_user=Obj(id=1002), data='accept:42', answer=answer, message=Obj(edit_text=edit_text)))
            self.assertEqual(bots[1].approved, [(-10002,42)])
            self.assertEqual(bots[0].approved, [])
            for p, expected in zip(configs, ('pending', 'approved')):
                with sqlite3.connect(p.db_path) as db:
                    self.assertEqual(db.execute('SELECT status FROM users_requests').fetchone(), (expected,))


if __name__ == '__main__':
    unittest.main()

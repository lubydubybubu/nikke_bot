"""전송 실패 시 트윗을 '전송 완료'로 기록하지 않는지 확인하는 회귀 테스트.

discord.py / aiohttp / python-dotenv 없이 돌도록 최소 스텁을 넣는다.
실행: python3 -m unittest discover -s tests
"""
import asyncio
import os
import sys
import tempfile
import types
import unittest

PKG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "nikke_bot")


class _DiscordException(Exception):
    pass


class _Loop:
    def __init__(self, coro):
        self.coro = coro
        self.started = 0
        self._running = False

    async def __call__(self, *a, **kw):
        return await self.coro(*a, **kw)

    def start(self):
        self.started += 1
        self._running = True

    def is_running(self):
        return self._running


class _Tree:
    def command(self, **kw):
        return lambda f: f


class _Bot:
    def __init__(self, *a, **kw):
        self.tree = _Tree()
        self.user = "test-bot"
        self.channel = None

    def event(self, f):
        return f

    def get_channel(self, _id):
        return self.channel


class _Embed:
    def __init__(self, **kw):
        self.kw = kw

    def set_footer(self, **kw):
        pass

    def set_image(self, **kw):
        pass


def _install_stubs():
    discord = types.ModuleType("discord")
    discord.DiscordException = _DiscordException
    discord.Intents = types.SimpleNamespace(default=lambda: object())
    discord.Embed = _Embed
    discord.Color = types.SimpleNamespace(red=lambda: "red", blue=lambda: "blue")
    discord.Interaction = object
    ext = types.ModuleType("discord.ext")
    commands = types.ModuleType("discord.ext.commands")
    commands.Bot = _Bot
    tasks = types.ModuleType("discord.ext.tasks")
    tasks.loop = lambda **kw: (lambda f: _Loop(f))
    ext.commands, ext.tasks = commands, tasks
    discord.ext = ext
    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda *a, **kw: None
    aiohttp = types.ModuleType("aiohttp")
    sys.modules.update({
        "discord": discord, "discord.ext": ext,
        "discord.ext.commands": commands, "discord.ext.tasks": tasks,
        "dotenv": dotenv, "aiohttp": aiohttp,
    })


def _load_main():
    _install_stubs()
    sys.path.insert(0, PKG_DIR)
    cwd = os.getcwd()
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, ".env"), "w") as f:
        f.write("")
    os.chdir(tmp)  # ensure_env()가 .env를 만들고 종료하지 않도록
    try:
        for name in ("main", "twitter_api_helper", "rss_fallback", "config"):
            sys.modules.pop(name, None)
        import main  # noqa: E402
        import twitter_api_helper  # noqa: E402
    finally:
        os.chdir(cwd)
    return main, twitter_api_helper


main, helper = _load_main()

TWEET = {"id": "111", "text": "hello", "url": "https://x.com/u/status/111", "media": []}


class _Channel:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send(self, *a, **kw):
        if self.fail:
            raise _DiscordException("boom")
        self.sent.append((a, kw))


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        main._last_sent_id = None
        helper._last_seen = None

        async def fake_latest(username=None):
            return dict(TWEET)

        helper.get_latest_tweet = fake_latest

    def run_loop_once(self):
        asyncio.run(main.check_tweets())

    def test_missing_channel_is_not_marked_sent_and_retries(self):
        main.bot.channel = None
        self.run_loop_once()
        self.assertIsNone(main._last_sent_id)

        main.bot.channel = _Channel()
        self.run_loop_once()
        self.assertEqual(main._last_sent_id, "111")
        self.assertEqual(len(main.bot.channel.sent), 1)

    def test_send_error_is_not_marked_sent_and_retries(self):
        main.bot.channel = _Channel(fail=True)
        self.run_loop_once()
        self.assertIsNone(main._last_sent_id)

        main.bot.channel = _Channel()
        self.run_loop_once()
        self.assertEqual(main._last_sent_id, "111")

    def test_sent_tweet_is_not_sent_twice(self):
        main.bot.channel = _Channel()
        self.run_loop_once()
        self.run_loop_once()
        self.assertEqual(len(main.bot.channel.sent), 1)

    def test_on_ready_starts_loop_once(self):
        main.bot.channel = _Channel()
        main.check_tweets._running = False
        main.check_tweets.started = 0
        asyncio.run(main.on_ready())
        asyncio.run(main.on_ready())  # 재접속
        self.assertEqual(main.check_tweets.started, 1)
        self.assertEqual(len(main.bot.channel.sent), 1)


if __name__ == "__main__":
    unittest.main()

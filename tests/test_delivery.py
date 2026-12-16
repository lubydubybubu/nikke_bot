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
        main._pending.clear()
        main._sent_ids.clear()
        main._init_lock = asyncio.Lock()
        main._flush_lock = asyncio.Lock()
        helper._last_seen = None
        self.latest = dict(TWEET)

        async def fake_latest(username=None):
            return dict(self.latest)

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

    def test_failed_tweet_is_sent_before_newer_one(self):
        main.bot.channel = None
        self.run_loop_once()                       # 111 전송 실패
        self.assertIsNone(main._last_sent_id)

        main.bot.channel = _Channel()
        self.latest = {**TWEET, "id": "222", "url": "https://x.com/u/status/222"}
        self.run_loop_once()                       # 새 트윗 222 도착
        urls = [kw["embed"].kw["url"] for _, kw in main.bot.channel.sent]
        self.assertEqual(urls, ["https://x.com/u/status/111", "https://x.com/u/status/222"])
        self.assertEqual(main._last_sent_id, "222")

        self.run_loop_once()                       # 중복 전송 없음
        self.assertEqual(len(main.bot.channel.sent), 2)

    def test_pending_is_retried_when_fetch_fails(self):
        main.bot.channel = None
        self.run_loop_once()                       # 111 전송 실패

        async def broken(username=None):
            raise RuntimeError("api down")

        helper.get_latest_tweet = broken
        main.bot.channel = _Channel()
        self.run_loop_once()                       # 조회는 실패해도 대기열은 재시도
        self.assertEqual(main._last_sent_id, "111")
        self.assertEqual(len(main.bot.channel.sent), 1)

    def test_concurrent_on_ready_sends_once_and_keeps_failed(self):
        # 재접속으로 on_ready 두 번이 루프 시작 전에 겹치는 경우
        main.check_tweets._running = False
        main.check_tweets.started = 0
        ids = iter(["111", "222"])

        async def latest(username=None):
            i = next(ids, "222")
            return {**TWEET, "id": i, "url": f"https://x.com/u/status/{i}"}

        helper.get_latest_tweet = latest

        class YieldingChannel(_Channel):
            async def send(self, *a, **kw):
                await asyncio.sleep(0)  # 전송 중 다른 코루틴에 양보
                if "222" in kw.get("embed", _Embed()).kw.get("url", ""):
                    raise _DiscordException("boom")
                self.sent.append((a, kw))

        main.bot.channel = YieldingChannel()

        async def both():
            await asyncio.gather(main.on_ready(), main.on_ready())

        asyncio.run(both())
        urls = [kw["embed"].kw["url"] for _, kw in main.bot.channel.sent]
        self.assertEqual(urls, ["https://x.com/u/status/111"])
        self.assertEqual(main.check_tweets.started, 1)

        self.run_loop_once()                       # 222 전송 실패 → 대기열에 보존
        self.assertEqual([t["id"] for t in main._pending], ["222"])
        self.assertEqual(main._last_sent_id, "111")

        # 222는 대기열에 남아 있다가 복구 후 한 번만 전송
        main.bot.channel = _Channel()
        self.run_loop_once()
        self.run_loop_once()
        urls = [kw["embed"].kw["url"] for _, kw in main.bot.channel.sent]
        self.assertEqual(urls, ["https://x.com/u/status/222"])
        self.assertEqual(main._last_sent_id, "222")

    def test_concurrent_flush_is_serialized(self):
        class YieldingChannel(_Channel):
            async def send(self, *a, **kw):
                await asyncio.sleep(0)
                if "222" in kw["embed"].kw["url"]:
                    raise _DiscordException("boom")
                self.sent.append((a, kw))

        main.bot.channel = YieldingChannel()
        for i in ("111", "222"):
            main._pending.append({**TWEET, "id": i, "url": f"https://x.com/u/status/{i}"})

        async def both():
            await asyncio.gather(main.flush_pending(), main.flush_pending())

        asyncio.run(both())
        self.assertEqual(len(main.bot.channel.sent), 1)
        self.assertEqual([t["id"] for t in main._pending], ["222"])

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

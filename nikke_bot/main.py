import asyncio
from collections import deque
import discord
from discord.ext import commands, tasks
from datetime import datetime
import os
from dotenv import load_dotenv

from twitter_api_helper import has_new_tweet, RateLimitError, get_latest_tweet, mark_seen
from rss_fallback import get_latest_rss_tweet


# -------------------------------------
# .env 자동 생성 및 로드
# -------------------------------------
def ensure_env():
    """자동 .env 생성 (없을 시 안내 후 종료)"""
    if not os.path.exists(".env"):
        print("🚀 최초 실행 감지! .env 파일을 자동 생성합니다.\n")
        content = (
            "# ⚠️ 자동 생성된 환경 파일입니다. 아래 값들을 채워주세요.\n"
            "DISCORD_TOKEN=\n"
            "DISCORD_CHANNEL_ID=\n"
            "TWITTER_BEARER_TOKEN=\n"
            "USERNAME=NIKKE_kr\n"
            "IMPORTANT_KEYWORDS=점검,업데이트,이벤트,긴급\n"
            "RSS_FALLBACK_URL=https://nitter.net/NIKKE_kr/rss\n"
        )
        with open(".env", "w", encoding="utf-8") as f:
            f.write(content)
        print("✅ .env 생성 완료! 필요한 토큰 정보를 입력한 뒤 다시 실행하세요.")
        exit(0)


ensure_env()
load_dotenv()


# -------------------------------------
# 환경 변수 로드
# -------------------------------------
TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", 0))
USERNAME = os.getenv("USERNAME", "NIKKE_kr")
IMPORTANT_KEYWORDS = os.getenv("IMPORTANT_KEYWORDS", "업데이트,점검").split(",")
RSS_FALLBACK_URL = os.getenv("RSS_FALLBACK_URL")

# -------------------------------------
# Discord 봇 초기화
# -------------------------------------
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="/", intents=intents)
_last_sent_id = None
# 전송 대기열: 발견했지만 아직 전송에 성공하지 못한 트윗 (오래된 것부터)
_pending = []
# 최근 전송 완료한 트윗 ID (중복 전송 방지용, 최근 것만 보관)
_sent_ids = deque(maxlen=100)
# 재접속으로 on_ready가 겹쳐도 초기화·대기열 전송이 동시에 돌지 않도록 직렬화
_init_lock = asyncio.Lock()
_flush_lock = asyncio.Lock()


@bot.event
async def on_ready():
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ✅ 로그인 완료: {bot.user}")

    # 재접속 시 on_ready가 다시(동시에) 호출될 수 있으므로 잠금 안에서 한 번만 시작
    async with _init_lock:
        if check_tweets.is_running():
            return

        # ✅ 첫 실행 시 즉시 트윗 확인
        await initial_tweet_check()

        # ✅ 주기적 루프 시작 (1분마다)
        check_tweets.start()


# -------------------------------------
# 전송 대기열
# -------------------------------------
def queue_tweet(tweet):
    """새 트윗을 대기열에 추가. 이미 전송했거나 대기 중이면 무시."""
    tweet_id = tweet["id"]
    if tweet_id in _sent_ids or any(t["id"] == tweet_id for t in _pending):
        print("⏩ 이미 전송(대기)된 트윗 — 패스")
        return
    _pending.append(tweet)


async def flush_pending():
    """대기열을 오래된 순서대로 전송. 실패하면 멈추고 남은 항목은 다음 루프에서 재시도."""
    global _last_sent_id
    async with _flush_lock:
        while _pending:
            tweet = _pending[0]
            if not await send_tweet(tweet):
                print(f"⏸️ 전송 실패 — 대기 중 {len(_pending)}건은 다음에 재시도")
                return
            _pending.pop(0)
            _sent_ids.append(tweet["id"])
            _last_sent_id = tweet["id"]
            mark_seen(tweet["id"])


async def fetch_new_tweet():
    """새 트윗이 있으면 반환, 없거나 조회 실패 시 None."""
    try:
        has_new, tweet = await has_new_tweet(USERNAME)
    except RateLimitError:
        print("⚠️ API 제한 — RSS 피드로 우회")
        tweet = await get_latest_rss_tweet()
        has_new = tweet and tweet.get("id") != _last_sent_id
    except Exception as e:
        print(f"⚠️ 오류 발생: {e}")
        return None
    return tweet if has_new and tweet else None


# -------------------------------------
# 최초 1회 즉시 확인용 함수
# -------------------------------------
async def initial_tweet_check():
    print(f"[{datetime.now():%H:%M:%S}] 🚀 첫 실행 — 최신 트윗 확인 중...")
    await check_once()


# -------------------------------------
# 트윗 자동 확인 루프 (1분마다)
# -------------------------------------
@tasks.loop(seconds=60)
async def check_tweets():
    print(f"[{datetime.now():%H:%M:%S}] 🔄 새 트윗 확인 중...")
    await check_once()


async def check_once():
    tweet = await fetch_new_tweet()
    if tweet:
        queue_tweet(tweet)
    elif not _pending:
        print("❌ 새 트윗 없음.")
    # 조회 실패해도 이전에 실패한 항목은 재시도
    await flush_pending()


# -------------------------------------
# 트윗 임베드 전송
# -------------------------------------
async def send_tweet(tweet):
    """트윗을 채널로 전송한다. 전송에 성공하면 True, 실패하면 False."""
    channel = bot.get_channel(CHANNEL_ID)
    if not channel:
        print("❌ 채널을 찾을 수 없습니다.")
        return False

    try:
        await _send_tweet_to(channel, tweet)
    except discord.DiscordException as e:
        print(f"❌ 트윗 전송 실패: {e}")
        return False

    print(f"[{datetime.now():%H:%M:%S}] ✅ 새 트윗 전송 완료: {tweet['url']}")
    return True


async def _send_tweet_to(channel, tweet):
    text = tweet["text"]
    highlighted = any(k in text for k in IMPORTANT_KEYWORDS)

    if highlighted:
        await channel.send("🚨 **중요 트윗 업데이트!** 🚨")

    embed = discord.Embed(
        title=f"🕊️ @{USERNAME} 새 트윗{' ‼️' if highlighted else ''}",
        description=text,
        url=tweet["url"],
        color=discord.Color.red() if highlighted else discord.Color.blue(),
        timestamp=datetime.now(),
    )

    embed.set_footer(text=f"작성 시각: {tweet.get('created_at', '알 수 없음')}")

    if tweet.get("media"):
        for i, media_url in enumerate(tweet["media"]):
            if i == 0:
                embed.set_image(url=media_url)
            else:
                await channel.send(media_url)

    await channel.send(embed=embed)


# -------------------------------------
# /check 명령
# -------------------------------------
@bot.tree.command(name="check", description="최신 트윗 수동 확인")
async def check(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        tweet = await get_latest_tweet(USERNAME)
    except RateLimitError:
        print("⚠️ API 제한. RSS로 대체합니다.")
        tweet = await get_latest_rss_tweet()

    if not tweet:
        await interaction.followup.send("❌ 트윗을 가져올 수 없습니다.")
        return

    if not await send_tweet(tweet):
        await interaction.followup.send("❌ 트윗을 채널로 전송하지 못했습니다.")
        return
    await interaction.followup.send("✅ 최신 트윗을 불러왔습니다.")


# -------------------------------------
# 안전한 실행
# -------------------------------------
def main_cli():
    try:
        bot.run(TOKEN)
    except KeyboardInterrupt:
        print("🛑 수동 종료됨")


if __name__ == "__main__":
    main_cli()

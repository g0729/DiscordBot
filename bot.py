import asyncio
import json
import logging
import os
import random
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass

import discord
from discord import ui
import yt_dlp as youtube_dl
from discord.ext import commands, tasks
from config import TOKEN

# Suppress noise about console usage from errors
youtube_dl.utils.bug_reports_message = lambda *args, **kwargs: ""
discord.opus.load_opus("/opt/homebrew/lib/libopus.dylib")


ytdl_format_options = {
    "format": "bestaudio/best",
    "outtmpl": "%(extractor)s-%(id)s-%(title)s.%(ext)s",
    "restrictfilenames": True,
    "noplaylist": True,
    "playlistend": 1,  # 재생 목록 주소를 넣어도 첫 곡만 받는다
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "auto",
    "source_address": "0.0.0.0",  # bind to ipv4 since ipv6 addresses cause issues sometimes
}

ffmpeg_options = {
    # rw_timeout(마이크로초)이 없으면 서버가 연결만 붙잡고 있을 때 재생이 영영 멈춘다
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000",
    "options": "-vn",
}

# 유튜브 접속 방식. 막히면 다음 것으로 넘어간다.
# tv_simply 와 mweb 은 bgutil 이 만드는 토큰과 node 가 필요하고, visionos 는 둘 다 없어도 된다. mweb 은 저음질뿐이다
YOUTUBE_CLIENTS = ("tv_simply", "visionos", "mweb")
sessions = {}  # 접속 방식별 YoutubeDL


def new_session(client):
    args = {"youtube": {"player_client": [client]}}
    return youtube_dl.YoutubeDL({**ytdl_format_options, "js_runtimes": {"node": {}}, "extractor_args": args})


# 추천곡 목록만 가볍게 받는 용도(곡마다 음원 주소를 풀지 않는다)
mix_ytdl = youtube_dl.YoutubeDL(
    {**ytdl_format_options, "noplaylist": False, "extract_flat": True, "playlistend": 25}
)

# bot.run 이 "discord" 로거에 시각이 찍히는 핸들러를 달아 주므로 그 아래 이름을 쓴다
log = logging.getLogger("discord.music_bot")

intents = discord.Intents.default()
intents.messages = True
intents.message_content = True
# 패널의 신청자 표시나 되돌려 주는 신청 글이 알림(@everyone 포함)을 울리지 않게 한다
bot = commands.Bot(command_prefix="!", intents=intents, allowed_mentions=discord.AllowedMentions.none())
music_channel = "음악채널"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")  # 껐다 켜도 이어 듣기 위한 기록
CHANNEL_LIMIT = 200  # 음악 채널에서 패널을 찾고 글을 정리할 때 보는 최근 글 수


@bot.event
async def setup_hook():
    # 봇을 다시 켜도 이미 보낸 패널의 버튼이 동작하게 한다
    bot.add_view(MusicControlPanel())
    refresh_progress.start()


@bot.event
async def on_ready():
    global resumed
    print("ㅎㅇㅎㅇ")
    if not resumed:
        state = load_state()
        for guild in bot.guilds:
            if str(guild.id) in state:
                try:
                    await resume(guild, state[str(guild.id)])
                except Exception:
                    log.exception("이어 듣기에 실패했습니다")
        resumed = True

    # 꺼지기 전 곡이 패널에 남아 있을 수 있다
    for guild in bot.guilds:
        await update_panel(guild)
        await clean_channel(guild)


@bot.command(aliases=["입장"])
async def join(ctx):
    embed = discord.Embed(title="디스코드 봇 도우미(개발용)", description="음성 채널 개발용 디스코드 봇", color=0x00FF56)

    if ctx.author.voice is None:
        embed.add_field(name=":exclamation:", value="음성 채널에 유저가 존재하지 않습니다. 1명 이상 입장해주세요.")
        await ctx.send(embed=embed)
        raise commands.CommandInvokeError("사용자가 존재하는 음성 채널을 찾지 못했습니다.")

    channel = ctx.author.voice.channel

    if ctx.voice_client is not None and channel == ctx.voice_client.channel:
        return

    try:
        # 권한이 없으면 디스코드가 응답하지 않아 30초를 기다리게 되므로 먼저 확인한다
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.connect and permissions.speak):
            raise discord.ClientException("연결 또는 말하기 권한이 없습니다")

        if ctx.voice_client is None:
            await channel.connect()
        else:
            embed.add_field(name=":robot:", value="사용자가 있는 채널로 이동합니다.", inline=False)
            await ctx.send(embed=embed)
            print("음성 채널 정보: {0.author.voice}".format(ctx))
            print("음성 채널 이름: {0.author.voice.channel}".format(ctx))
            await ctx.voice_client.move_to(channel)
    except (asyncio.TimeoutError, discord.DiscordException) as e:
        embed.clear_fields()
        embed.add_field(name=":exclamation:", value="음성 채널에 들어가지 못했습니다. 봇의 권한과 채널 정원을 확인해주세요.")
        await ctx.send(embed=embed)
        raise commands.CommandInvokeError(e) from e


@bot.command(aliases=["음악채널생성"])
async def create_music_channel(ctx):
    """음악 채널 생성 및 패널 추가"""
    guild = ctx.guild
    channel = discord.utils.get(guild.text_channels, name=music_channel)

    if channel:
        await ctx.send(f"'{music_channel}' 채널이 이미 있어서 패널만 다시 보냅니다.")
    else:
        channel = await guild.create_text_channel(music_channel)
        await ctx.send(f"새로운 채팅 채널 '{music_channel}'이(가) 생성되었습니다!")

    players[guild.id].panel = await channel.send(view=MusicControlPanel(guild))
    await clean_channel(guild)


@bot.event
async def on_voice_state_update(member, before, after):
    if member == bot.user and after.channel is None:  # 봇이 나간 것은 자동 퇴장이 아니다
        return

    guild = member.guild
    voice_client = discord.utils.get(bot.voice_clients, guild=guild)
    if not voice_client or not all(m.bot for m in voice_client.channel.members):
        return

    # 안내를 보내지 못해도 빈 채널에 남지 않게 먼저 나간다
    channel = voice_client.channel
    players[guild.id].reset()
    await voice_client.disconnect()
    print(f"{channel.name} 채널에서 자동으로 퇴장했습니다.")

    text_channel = discord.utils.get(guild.text_channels, name="일반")
    if text_channel:
        embed = discord.Embed(title="디스코드 봇 도우미(개발용)", description="음성 채널 개발용 디스코드 봇", color=0x00FF56)
        embed.add_field(name=":exit:", value="사용자가 없어서 자동으로 퇴장합니다.", inline=False)
        try:
            await text_channel.send(embed=embed)
        except discord.HTTPException as e:
            log.warning("자동 퇴장 안내를 보내지 못했습니다: %s", e)


def is_in_music_channel():
    async def predicate(ctx):
        return ctx.channel.name == music_channel

    return commands.check(predicate)


async def discard(message):
    try:
        await message.delete()
    except discord.NotFound:
        pass  # 이미 지워졌다
    except discord.HTTPException as e:
        log.warning("음악 채널의 글을 지우지 못했습니다: %s", e)


async def clean_channel(guild):
    """음악 채널에서 지금 쓰는 패널만 남기고, 쌓인 글과 예전 패널을 지운다"""
    panel = players[guild.id].panel
    if not panel:  # 패널이 없으면 이름만 같은 다른 용도의 채널일 수 있다
        return
    try:
        await panel.channel.purge(limit=CHANNEL_LIMIT, check=lambda m: m.id != panel.id)
    except discord.HTTPException as e:
        log.warning("음악 채널에 쌓인 글을 지우지 못했습니다(%s): %s", guild.name, e)


@bot.event
async def on_message(message):
    if not message.guild:
        return

    in_music_channel = message.channel.name == music_channel
    if message.author == bot.user:
        # 버튼이 달린 패널만 남기고, 안내는 읽을 시간을 준 뒤 지운다
        if in_music_channel and not message.components:
            await message.delete(delay=10)
        return

    try:
        if not in_music_channel or message.content.startswith(bot.command_prefix):
            await bot.process_commands(message)
        elif message.content and not message.author.bot:
            ctx = await bot.get_context(message)  # 명령어 컨텍스트 생성
            await ctx.invoke(bot.get_command("join"))
            await ctx.invoke(bot.get_command("add"), url=message.content)
    finally:
        if in_music_channel:
            await discard(message)


def to_query(text):
    """주소는 그대로, 나머지는 유튜브 검색어로 만든다. 「Re:Zero」 같은 제목을 yt-dlp 가 주소로 읽지 않게 한다"""
    is_link = re.match(r"(https?://|[\w-]+(\.[\w-]+)+/)\S+$", text.strip(), re.ASCII | re.IGNORECASE)
    return text.strip() if is_link else f"ytsearch1:{text}"


# youtube 음악과 로컬 음악의 재생을 구별하기 위한 클래스 작성.
class YTDLSource(discord.AudioSource):
    def __init__(self, source, *, data, filename=None):
        self.source = source
        self.swapping = threading.Lock()  # 재생 스레드가 읽는 중에 source 를 바꾸지 않게 한다
        self.filename = filename  # 음원 주소나 파일
        self.data = data
        self.title = data.get("title")
        self.url = data.get("webpage_url")
        self.thumbnail = data.get("thumbnail")  # 썸네일 URL 추가
        self.id = data.get("id") if data.get("extractor_key") == "Youtube" else None
        self.requester = None  # 신청한 사람 멘션. 추천곡이면 None
        self.frames = 0  # 지금까지 읽은 20ms 조각 수

    def read(self):
        with self.swapping:
            data = self.read_audio(self.source)
            self.frames += bool(data)
        return data

    @staticmethod
    def read_audio(source):
        data = source.read()
        # ffmpeg 의 Opus 출력은 소리가 아닌 정보 패킷 두 개로 시작한다. 그대로 보내면 잡음이 된다
        while data.startswith((b"OpusHead", b"OpusTags")):
            data = source.read()
        return data

    def seek(self, seconds):
        """재생을 멈추지 않고 seconds 초 지점으로 옮긴다. 열리지 않으면 듣던 자리를 유지하고 False"""
        source = self.open_audio(self.filename, self.data, seconds)
        if not self.read_audio(source):
            source.cleanup()
            return False
        with self.swapping:
            old, self.source = self.source, source
            self.frames = seconds * 50
        old.cleanup()
        return True

    @property
    def played(self):
        """5초 이상 재생됐는지. 시작하자마자 끊기는 음원을 되풀이해 요청하지 않는 데 쓴다"""
        return self.frames >= 250

    @property
    def elapsed(self):
        """재생된 시간(초). 일시정지 중에는 늘지 않는다"""
        return self.frames // 50

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        self.source.cleanup()

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=False):
        loop = loop or asyncio.get_event_loop()
        return await loop.run_in_executor(None, cls.open, url, stream)

    @classmethod
    def open(cls, url, stream):
        """첫 소리가 나오는 것까지 확인한 소스를 만든다. 끝내 안 나오면 DownloadError"""
        error = None
        for client in YOUTUBE_CLIENTS:
            session = sessions.get(client) or new_session(client)
            try:
                source = cls.open_with(session, url, stream)
                if source.read():
                    sessions[client] = session
                    return source
                source.cleanup()
                error = youtube_dl.utils.DownloadError(f"음원이 열리지 않습니다: {source.title}")
            except youtube_dl.utils.DownloadError as e:
                error = e
            except Exception as e:  # 검색 결과가 없을 때의 IndexError 등. 부르는 쪽은 DownloadError 만 처리한다
                error = youtube_dl.utils.DownloadError(repr(e))
            # 유튜브는 가끔 세션 단위로 모든 곡을 403 으로 막는다. 같은 세션으로는 계속 막히므로 버린다
            sessions.pop(client, None)
            log.warning("%s 방식으로 받지 못했습니다: %s", client, error)
        raise error

    @classmethod
    def open_with(cls, session, url, stream):
        data = session.extract_info(to_query(url), download=not stream)

        if "entries" in data:
            # 재생 목록인 경우 첫 번째 항목 선택
            data = data["entries"][0]

        filename = data["url"] if stream else session.prepare_filename(data)
        return cls(cls.open_audio(filename, data), data=data, filename=filename)

    @staticmethod
    def open_audio(filename, data, start=0):
        options = dict(ffmpeg_options)
        if start:
            options["before_options"] += f" -ss {start}"
        if data.get("extractor_key") == "Youtube" and data.get("acodec") == "opus":
            # 유튜브 Opus 는 디스코드 규격(48kHz, 20ms 패킷)과 같아서 다시 압축하지 않고 원본 그대로 보낸다
            # copypriorss 가 1이면 -ss 지점이 든 묶음의 처음(최대 10초 앞)부터 나온다
            options["options"] += " -copypriorss 0"
            return discord.FFmpegOpusAudio(filename, codec="copy", **options)
        return discord.FFmpegPCMAudio(filename, **options)


class Player:
    """서버 한 곳의 재생 상태"""

    def __init__(self):
        self.is_playing = False
        self.panel = None  # 패널 메시지
        self.seeking = asyncio.Lock()  # 구간 이동을 연달아 누르면 차례로 더한다
        self.reset()

    def reset(self):
        """대기열, 반복, 재생 기록 초기화"""
        self.queue = []
        self.current = None
        self.repeat = False
        self.recommendations = None  # 지금 곡 다음에 틀 추천곡 후보. None 은 아직 안 찾음, [] 는 찾았지만 없음
        self.played_ids = []  # 이번 음성 접속에서 나온 유튜브 영상 id. 마지막 것이 추천의 기준이다


players = defaultdict(Player)  # 서버 id 별 상태
resumed = False  # 저장해 둔 재생을 이어받았는지. 그전에 저장하면 이어받을 기록을 덮어쓴다


@dataclass
class Pending:
    """대기열에 있지만 아직 음원을 열지 않은 곡. 재생 목록 전체를 한꺼번에 열면 유튜브가 막는다"""

    title: str
    url: str
    requester: str = None
    start: int = 0  # 재생을 시작할 지점(초)


def save_state():
    """재생 중인 서버의 곡과 대기열을 파일에 남긴다"""
    guilds = {}
    for voice_client in bot.voice_clients:
        player = players[voice_client.guild.id]
        songs = [
            {"title": song.title, "url": song.url, "requester": song.requester, "start": getattr(song, "elapsed", 0)}
            for song in [player.current, *player.queue] if song and song.url
        ]
        if songs:
            guilds[voice_client.guild.id] = {
                "channel": voice_client.channel.id, "repeat": player.repeat, "played_ids": player.played_ids, "songs": songs,
            }
    if guilds:
        # 쓰는 도중에 꺼져도 앞서 저장한 기록이 깨지지 않게 다 쓴 뒤 바꿔 놓는다
        with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.time(), "guilds": guilds}, f, ensure_ascii=False)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)
    elif os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)


def load_state():
    """10분 안에 저장된 서버별 기록. 더 오래됐으면 갑자기 노래가 나오지 않게 버린다"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state["guilds"] if time.time() - state["saved_at"] < 600 else {}
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError) as e:
        log.warning("이어 듣기 기록을 읽지 못했습니다: %r", e)
        return {}


async def resume(guild, saved):
    """저장해 둔 곡부터 이어서 튼다. 음성 채널에 듣는 사람이 없으면 들어가지 않는다"""
    voice = guild.get_channel(saved["channel"])
    if not voice or all(m.bot for m in voice.members):
        return
    await voice.connect()
    player = players[guild.id]
    player.repeat, player.played_ids = saved["repeat"], saved["played_ids"]
    player.queue = [Pending(**song) for song in saved["songs"]]
    # 안내는 음악 채널에 보내고, 없으면 음성 채널의 채팅에 보낸다
    await play_next(guild, discord.utils.get(guild.text_channels, name=music_channel) or voice)


def is_playlist(url):
    """곡 하나가 아니라 재생 목록을 가리키는 유튜브 주소인지"""
    return bool(re.match(r"(https?://)?([\w-]+\.)*youtube\.com/playlist\?\S+$", url.strip(), re.ASCII | re.IGNORECASE))


async def find_playlist(url):
    """재생 목록의 앞 25곡. 하나도 없으면 DownloadError"""
    try:
        found = await bot.loop.run_in_executor(None, lambda: mix_ytdl.extract_info(url, download=False))
        songs = [
            Pending(entry["title"], f"https://www.youtube.com/watch?v={entry['id']}")
            for entry in found.get("entries") or []
            if entry.get("title") not in (None, "[Private video]", "[Deleted video]")
        ]
    except youtube_dl.utils.DownloadError:
        raise
    except Exception as e:
        raise youtube_dl.utils.DownloadError(repr(e)) from e
    if not songs:
        raise youtube_dl.utils.DownloadError("재생 목록에 틀 수 있는 곡이 없습니다")
    return songs


@bot.command()
async def add(ctx, *, url):
    """음악 대기열에 곡 추가"""
    async with ctx.typing():
        try:
            if is_playlist(url):
                songs = await find_playlist(url)
            else:
                songs = [await YTDLSource.from_url(url, loop=bot.loop, stream=True)]
        except youtube_dl.utils.DownloadError as e:
            log.warning("신청곡을 재생할 수 없습니다: %s", e)
            await ctx.send(f"❌ 지금은 재생할 수 없는 곡입니다: {url[:200]}", delete_after=10)
            return

        for song in songs:
            song.requester = ctx.author.mention
        player = players[ctx.guild.id]
        player.queue.extend(songs)

    if player.is_playing:
        await update_panel(ctx.guild)
        if len(songs) == 1:
            await ctx.send(f"🎵 대기열에 추가되었습니다: {short_title(songs[0].title)}", delete_after=10)
    else:
        await play_next(ctx.guild, ctx)
    if len(songs) > 1:
        await ctx.send(f"🎵 재생 목록에서 {len(songs)}곡을 추가했습니다", delete_after=10)


@bot.command()
async def queue(ctx):
    """현재 대기열 보기"""
    songs = players[ctx.guild.id].queue
    if not songs:
        await ctx.send("🎵 대기열이 비어 있습니다.", delete_after=5)
    else:
        # 임베드 한도(4096자)를 넘지 않게 앞의 20곡만 보여 준다
        queue_list = "\n".join(f"{i}. {short_title(track.title)}" for i, track in enumerate(songs[:20], 1))
        if len(songs) > 20:
            queue_list += f"\n외 {len(songs) - 20}곡"
        embed = discord.Embed(
            title="🎶 현재 대기열",
            description=queue_list,
            color=0x1DB954,
        )
        msg = await ctx.send(embed=embed)
        await msg.delete(delay=5)


@bot.command()
async def remove(ctx, index: int):
    """대기열에서 곡 제거"""
    songs = players[ctx.guild.id].queue
    if index < 1 or index > len(songs):
        await ctx.send("❌ 잘못된 곡 번호입니다.", delete_after=5)
        return

    removed = songs.pop(index - 1)
    await ctx.send(f"🎵 대기열에서 제거되었습니다: {removed.title}", delete_after=5)
    await update_panel(ctx.guild)


async def find_recommendations(player):
    """마지막 곡의 유튜브 믹스에서 아직 안 나온 곡을 세 곡까지 고른다"""
    seed = player.played_ids[-1]
    url = f"https://www.youtube.com/watch?v={seed}&list=RD{seed}"
    try:
        mix = await bot.loop.run_in_executor(None, lambda: mix_ytdl.extract_info(url, download=False))
        return [e for e in mix.get("entries") or [] if e["id"] not in player.played_ids and e.get("title")][:3]
    except Exception as e:
        log.warning("추천곡 목록을 받지 못했습니다: %r", e)
        return []


async def recommend(player):
    """추천곡 후보 중 재생되는 첫 곡을 받아 온다. 없으면 None"""
    for entry in player.recommendations or await find_recommendations(player):
        try:
            return await YTDLSource.from_url(
                f"https://www.youtube.com/watch?v={entry['id']}", loop=bot.loop, stream=True
            )
        except youtube_dl.utils.DownloadError as e:
            log.warning("추천곡 %s 을(를) 건너뜁니다: %s", entry["title"], e)
    return None


def short_title(title):
    # 카드 한 장의 글은 4000자까지라 여러 곡을 넣어도 넘지 않게 자른다
    return discord.utils.escape_markdown(title[:80])


def next_title(player):
    """패널에 보여 줄 다음 곡"""
    if player.repeat:
        return "🔁 이 곡 반복"
    if player.queue:
        return short_title(player.queue[0].title)
    if player.recommendations == [] or not player.played_ids:  # 유튜브 곡이 나온 적이 없으면 추천의 기준이 없다
        return "없음"
    return f"📻 {short_title(player.recommendations[0]['title'])}" if player.recommendations else "📻 추천곡 찾는 중"


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def parse_clock(text):
    """「1:30」「90」「1:02:05」를 초로 바꾼다. 시간이 아니면 None"""
    if not re.fullmatch(r"\d+(:[0-5]?\d){0,2}", text.strip(), re.ASCII):
        return None
    seconds = 0
    for part in text.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def bar_length(data):
    """재생바가 썸네일과 같은 폭이 되는 ▬ 개수"""
    url = data.get("thumbnail") or ""
    size = next((t for t in data.get("thumbnails") or [] if t.get("url") == url), {})
    if size.get("width") and size.get("height"):
        ratio = size["width"] / size["height"]
    else:
        ratio = 4 / 3 if re.search(r"/(hq|sd)default", url) else 16 / 9
    # PC 디스코드는 썸네일을 폭 566px, 높이 350px 안에 맞춰 그린다. ▬ 는 14px, 🔘 는 19.2px 이다
    return int((min(566, 350 * ratio) - 19.2) / 14.01)


def progress_bar(track):
    """썸네일과 폭이 같은 재생바"""
    length = bar_length(track.data)
    done = min(int(track.elapsed / track.data["duration"] * (length + 1)), length)
    return f"{'▬' * done}🔘{'▬' * (length - done)}"


def progress_time(track):
    """지난 시간과 곡 길이. 실시간 방송은 길이가 없다"""
    total = track.data.get("duration")
    return f"-# {clock(track.elapsed)} / {clock(total)}" if total else f"-# {clock(track.elapsed)}"


def panel_text(guild):
    """패널 카드에 쓸 글"""
    player = players[guild.id] if guild else Player()
    track = player.current
    if not track:
        return "### 음악 컨트롤 패널\n이 채널에 노래 제목이나 유튜브 링크를 보내면 재생합니다."

    voice = guild.voice_client
    # 제목의 대괄호는 링크 문법을 깨뜨린다
    title = discord.utils.escape_markdown(track.title[:200].replace("[", "［").replace("]", "］"))
    requester = f"신청자 {track.requester}" if track.requester else "📻 추천곡"
    lines = [
        "### 일시정지됨" if voice and voice.is_paused() else "### 음악 재생 중",
        f"**[{title}]({track.url})**" if track.url else f"**{title}**",
        f"-# {requester}",
    ]
    return "\n".join(lines)


def waiting_text(player):
    """다음 곡과 대기열"""
    lines = [f"-# 다음 곡 · {next_title(player)}"]
    # 번호는 !remove 에 넣는 번호와 같다
    lines += [f"-# {i}. {short_title(song.title)}" for i, song in enumerate(player.queue[1:6], 2)]
    if len(player.queue) > 6:
        lines.append(f"-# 외 {len(player.queue) - 6}곡")
    return "\n".join(lines)


async def find_panel(guild):
    """음악 채널에서 가장 최근 패널을 찾는다. 없으면 None"""
    channel = discord.utils.get(guild.text_channels, name=music_channel)
    if channel:
        async for message in channel.history(limit=CHANNEL_LIMIT):
            if message.author == bot.user and message.components:
                return message
    log.info("'%s' 채널이나 패널이 없어 갱신하지 않습니다", music_channel)
    return None


async def update_panel(guild):
    """패널을 지금 재생 상태로 바꾼다. 실패해도 재생에는 영향을 주지 않는다"""
    player = players[guild.id]
    try:
        message = player.panel or await find_panel(guild)
        if message:
            # 임베드가 있는 메시지는 임베드를 비워야 카드로 바꿀 수 있다
            clear = {"embed": None} if message.embeds else {}
            player.panel = await message.edit(view=MusicControlPanel(guild), **clear)
    except Exception:
        # 지워진 패널에 5초마다 다시 시도하지 않도록 잊는다. 다음 곡이 시작될 때 새로 찾는다
        player.panel = None
        log.warning("패널을 갱신하지 못했습니다", exc_info=True)


@tasks.loop(seconds=5)
async def refresh_progress():
    """재생 중인 서버의 재생바를 움직이고, 다음에 틀 추천곡을 미리 고르고, 이어 들을 기록을 남긴다"""
    if resumed and not bot.is_closed():  # 끄는 중에는 재생이 멈춘 상태가 저장된다
        try:
            save_state()
        except Exception:
            log.exception("이어 듣기 기록을 저장하지 못했습니다")
    for voice_client in bot.voice_clients:
        player = players[voice_client.guild.id]
        if not (voice_client.is_playing() and player.panel):
            continue
        try:
            if player.recommendations is None and player.played_ids and not (player.repeat or player.queue):
                track = player.current
                found = await find_recommendations(player)
                if player.current is track:
                    player.recommendations = found
            await update_panel(voice_client.guild)
        except Exception:
            # 예외가 밖으로 나가면 tasks.loop 가 끝나 모든 서버의 재생바가 멈춘다
            log.exception("재생바를 갱신하지 못했습니다")


def is_connected(guild):
    return bool(guild.voice_client and guild.voice_client.is_connected())


async def open_queued(player):
    """대기열 맨 앞 곡을 꺼내 재생할 수 있게 연다. 안 열리는 곡은 버리고, 세 곡 연속 안 열리면 None"""
    queue = player.queue
    for _ in range(3):
        if not queue:
            return None
        song = queue.pop(0)
        if not isinstance(song, Pending):
            return song
        try:
            opened = await YTDLSource.from_url(song.url, loop=bot.loop, stream=True)
        except youtube_dl.utils.DownloadError as e:
            log.warning("대기열의 %s 을(를) 건너뜁니다: %s", song.title, e)
            continue
        if player.queue is not queue:  # 여는 사이 정지해서 대기열이 비워진 경우
            return None
        opened.requester = song.requester
        if song.start and opened.data.get("duration"):
            await bot.loop.run_in_executor(None, opened.seek, song.start)
        return opened
    return None


async def play_next(guild, channel):
    """다음 곡을 골라 재생한다. 안내는 channel 에 보낸다"""
    player = players[guild.id]
    player.is_playing = True  # 곡을 여는 동안 들어온 신청이 재생을 또 시작하지 않게 한다
    try:
        await start_next(guild, channel, player)
    except Exception:
        # 재생이 끝나 불린 경우 여기서 기록하지 않으면 run_coroutine_threadsafe 가 예외를 삼킨다
        log.exception("다음 곡으로 넘기지 못했습니다")
        player.is_playing = bool(guild.voice_client and guild.voice_client.is_playing())


async def start_next(guild, channel, player):
    """한 곡 반복, 대기열, 추천곡 순으로 고른다"""
    track = player.current
    replay = queued = recommended = None
    # 곧바로 끊긴 곡(403 등) 뒤에 반복이나 추천을 이어가면 쉬지 않고 요청하게 되므로 멈춘다
    if player.repeat and track and track.played:
        try:
            # 끝난 소스는 다시 쓸 수 없고 음원 주소도 만료되므로 새로 받는다
            replay = await YTDLSource.from_url(track.url, loop=bot.loop, stream=True)
            replay.requester = track.requester
        except youtube_dl.utils.DownloadError as e:
            log.warning("반복할 곡을 다시 받지 못해 넘어갑니다: %s", e)
        if not player.repeat or player.current is not track:  # 받는 사이 버튼을 누른 경우
            replay = None

    if not replay and is_connected(guild):
        queued = await open_queued(player)
        can_recommend = player.played_ids and is_connected(guild) and (not track or track.played)
        if can_recommend and not (queued or player.queue):
            recommended = await recommend(player)
            if player.queue or not player.played_ids:  # 찾는 사이 신청곡이 들어왔거나 정지한 경우
                recommended, queued = None, await open_queued(player)

    if not is_connected(guild):
        player.reset()
        player.is_playing = False
        await channel.send("음성 채널에 연결되어 있지 않아 대기열을 비웠습니다. `!입장` 후 다시 추가해주세요.", delete_after=5)
        await update_panel(guild)
        return

    song = replay or queued or recommended
    if song:
        player.current = song
        if song.id and player.played_ids[-1:] != [song.id]:
            player.played_ids.append(song.id)

        # after 는 재생 스레드에서 불리므로 create_task 를 직접 부르면 안 된다
        guild.voice_client.play(
            song, after=lambda e: asyncio.run_coroutine_threadsafe(on_track_end(guild, channel, e), bot.loop)
        )

        kind = "반복" if replay else "추천곡" if recommended else "신청곡"
        log.info("재생(%s): %s", kind, song.title)
        if not replay:
            player.recommendations = None
            await update_panel(guild)
    else:
        player.is_playing = False
        player.current = None
        log.info("재생할 곡이 없어 멈춥니다")
        if player.queue:
            await channel.send("❌ 여러 곡이 연달아 열리지 않아 멈췄습니다. 잠시 뒤 `스킵`을 누르면 이어서 틉니다.", delete_after=10)
        else:
            await channel.send("🎵 대기열이 비어 있습니다.", delete_after=5)
        await update_panel(guild)


async def on_track_end(guild, channel, error):
    """곡이 끝나면 다음 곡으로 넘긴다"""
    if error:
        log.error("재생 중 오류: %s", error)
    await play_next(guild, channel)


async def notice(interaction, text):
    """누른 사람에게만 잠깐 보이는 안내"""
    await interaction.response.send_message(text, ephemeral=True, delete_after=5)


async def refresh(interaction):
    """채팅 없이 패널만 바꿔서 응답한다"""
    await interaction.response.defer()
    await update_panel(interaction.guild)


async def seekable_track(interaction):
    """구간을 옮길 수 있는 지금 곡. 없으면 이유를 알리고 None"""
    track = players[interaction.guild.id].current
    if not track:
        await notice(interaction, "현재 재생 중인 음악이 없습니다.")
    elif not track.data.get("duration"):
        await notice(interaction, "실시간 방송은 구간을 옮길 수 없습니다.")
    else:
        return track
    return None


async def move(interaction, track, seconds, *, relative=False):
    """track 을 seconds 초 지점으로 옮긴다. relative 면 지금 위치에서 그만큼 움직인다"""
    player = players[interaction.guild.id]
    await interaction.response.defer()
    async with player.seeking:
        if player.current is not track:  # 앞의 이동을 기다리는 사이 곡이 바뀐 경우
            return
        target = track.elapsed + seconds if relative else seconds
        target = max(0, min(target, int(track.data["duration"]) - 1))
        moved = await bot.loop.run_in_executor(None, track.seek, target)

    if moved:
        await update_panel(interaction.guild)
    else:
        log.warning("%s 의 %s 지점이 열리지 않습니다", track.title, clock(target))
        message = await interaction.followup.send("구간을 옮기지 못했습니다. 잠시 뒤 다시 눌러 주세요.", ephemeral=True, wait=True)
        await message.delete(delay=5)


class SeekModal(ui.Modal, title="구간 이동"):
    def __init__(self, track):
        super().__init__()
        self.track = track
        self.position = ui.TextInput(placeholder="1:30", max_length=8)
        length = clock(track.data["duration"])
        self.add_item(ui.Label(text="어디부터 들을까요?", description=f"곡 길이 {length}", component=self.position))

    async def on_submit(self, interaction: discord.Interaction):
        seconds = parse_clock(self.position.value)
        if players[interaction.guild.id].current is not self.track:
            await notice(interaction, "그사이 곡이 바뀌어 옮기지 않았습니다.")
        elif seconds is None or seconds >= self.track.data["duration"]:
            await notice(interaction, "곡 길이 안에서 `1:30` 처럼 적어 주세요.")
        else:
            await move(interaction, self.track, seconds)


class SeekButton(ui.Button):
    def __init__(self):
        super().__init__(label="구간 이동", emoji="↔️", style=discord.ButtonStyle.gray, custom_id="music:seek")

    async def callback(self, interaction: discord.Interaction):
        if track := await seekable_track(interaction):
            await interaction.response.send_modal(SeekModal(track))


class StopButton(ui.Button):
    def __init__(self):
        super().__init__(label="정지", emoji="⏹️", style=discord.ButtonStyle.red, custom_id="music:stop")

    async def callback(self, interaction: discord.Interaction):
        voice = interaction.guild.voice_client
        if not voice:
            await notice(interaction, "봇이 음성 채널에 연결되어 있지 않습니다.")
            return

        await interaction.response.defer()
        players[interaction.guild.id].reset()
        await voice.disconnect()


class ShuffleButton(ui.Button):
    def __init__(self):
        super().__init__(label="섞기", emoji="🔀", style=discord.ButtonStyle.gray, custom_id="music:shuffle")

    async def callback(self, interaction: discord.Interaction):
        random.shuffle(players[interaction.guild.id].queue)
        await refresh(interaction)


class ControlButtons(ui.ActionRow):
    """재생 버튼 줄. 디스코드는 한 줄에 버튼을 5개까지만 받는다"""

    def __init__(self, player, paused):
        super().__init__()
        if paused:
            self.pause_button.label, self.pause_button.emoji = "재생", "▶️"
        if player.repeat:
            self.repeat_button.style = discord.ButtonStyle.green

    @ui.button(label="10초", emoji="⏪", style=discord.ButtonStyle.gray, custom_id="music:back")
    async def back_button(self, interaction: discord.Interaction, button: ui.Button):
        if track := await seekable_track(interaction):
            await move(interaction, track, -10, relative=True)

    @ui.button(label="일시정지", emoji="⏸️", style=discord.ButtonStyle.blurple, custom_id="music:pause")
    async def pause_button(self, interaction: discord.Interaction, button: ui.Button):
        """일시정지와 재생을 번갈아 하는 버튼"""
        voice = interaction.guild.voice_client
        if voice and voice.is_paused():
            voice.resume()
        elif voice and voice.is_playing():
            voice.pause()
        else:
            await notice(interaction, "현재 재생 중인 음악이 없습니다.")
            return
        await refresh(interaction)

    @ui.button(label="10초", emoji="⏩", style=discord.ButtonStyle.gray, custom_id="music:forward")
    async def forward_button(self, interaction: discord.Interaction, button: ui.Button):
        if track := await seekable_track(interaction):
            await move(interaction, track, 10, relative=True)

    @ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.gray, custom_id="music:next")
    async def next_button(self, interaction: discord.Interaction, button: ui.Button):
        """다음 곡 버튼"""
        guild = interaction.guild
        player = players[guild.id]
        if not guild.voice_client or not (player.queue or player.is_playing):
            await notice(interaction, "대기열에 곡이 없습니다.")
            return

        await interaction.response.defer()
        player.current = None  # 반복 중이어도 지금 곡은 끝낸다
        if player.is_playing:
            guild.voice_client.stop()  # after 콜백이 play_next 를 불러 다음 곡을 재생한다
        else:  # 오류로 멈춰 대기열만 남은 경우
            await play_next(guild, interaction.channel)

    @ui.button(label="반복", emoji="🔁", style=discord.ButtonStyle.gray, custom_id="music:repeat")
    async def repeat_button(self, interaction: discord.Interaction, button: ui.Button):
        """한 곡 반복 켜기/끄기 버튼"""
        if not interaction.guild.voice_client:
            await notice(interaction, "음성 채널에 연결되지 않았습니다.")
            return

        player = players[interaction.guild.id]
        player.repeat = not player.repeat
        await refresh(interaction)


class MusicControlPanel(ui.LayoutView):
    """지금 재생 상태를 보여 주는 카드"""

    def __init__(self, guild=None):
        super().__init__(timeout=None)
        player = players[guild.id] if guild else Player()
        voice = guild.voice_client if guild else None
        track = player.current
        card = ui.Container(accent_color=0x1DB954)
        if not track:
            card.add_item(ui.Section(panel_text(guild), accessory=StopButton()))
            card.add_item(ui.Separator())
        else:
            if len(player.queue) > 1:
                card.add_item(ui.Section(panel_text(guild), accessory=StopButton()))
                card.add_item(ui.Section(waiting_text(player), accessory=ShuffleButton()))
            else:
                card.add_item(ui.Section(f"{panel_text(guild)}\n{waiting_text(player)}", accessory=StopButton()))
            if track.thumbnail:
                card.add_item(ui.MediaGallery(discord.MediaGalleryItem(track.thumbnail)))
            if track.data.get("duration"):
                card.add_item(ui.TextDisplay(progress_bar(track)))
                card.add_item(ui.Section(progress_time(track), accessory=SeekButton()))
            else:
                card.add_item(ui.TextDisplay(progress_time(track)))
        card.add_item(ControlButtons(player, paused=bool(voice and voice.is_paused())))
        self.add_item(card)

    async def interaction_check(self, interaction):
        """듣고 있지 않은 사람이 남의 노래를 바꾸지 못하게 한다"""
        voice = interaction.guild.voice_client
        listening = interaction.user.voice
        if not voice or (listening and listening.channel == voice.channel):
            return True
        await notice(interaction, "봇과 같은 음성 채널에 있어야 누를 수 있습니다.")
        return False


bot.run(TOKEN)

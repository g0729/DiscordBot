"""토큰과 네트워크 없이 도는 봇 동작 검사: python -m unittest test_bot"""
import asyncio
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

import discord
from discord.ext import commands

sys.modules["config"] = types.SimpleNamespace(TOKEN="test")
with mock.patch.object(commands.Bot, "run"):
    import bot


class FakeVoiceClient:
    """discord.VoiceClient 처럼 stop() 이 별도 스레드에서 after 를 부르고, disconnect() 는 stop() 부터 한다."""

    def __init__(self, guild):
        self.guild = guild
        self.channel = mock.Mock(members=[mock.Mock(bot=True)], mention="<#5>")
        self.connected = True
        self.paused = False
        self.source = None
        self.after = None
        self.played = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.source is not None and not self.paused

    def is_paused(self):
        return self.source is not None and self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def play(self, source, *, after=None):
        if not self.connected:
            raise discord.ClientException("Not connected to voice.")
        if self.source:
            raise discord.ClientException("Already playing audio.")
        self.source, self.after = source, after
        self.played.append(source.title)

    def stop(self):
        if self.source:
            after, self.source, self.paused = self.after, None, False
            thread = threading.Thread(target=after, args=(None,))
            thread.start()
            thread.join()

    async def disconnect(self):
        self.stop()
        await asyncio.sleep(0.01)
        self.connected = False
        self.guild.voice_client = None


def track(title, played=True):
    return types.SimpleNamespace(id=title, title=title, url=title, thumbnail=None, played=played, elapsed=0, data={}, requester=None)


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot.bot.loop = asyncio.get_running_loop()
        bot.players.clear()
        # 돌고 있는 봇의 이어 듣기 기록을 건드리지 않게 한다
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, value in (("STATE_FILE", f"{folder.name}/state.json"), ("resumed", False)):
            patcher = mock.patch.object(bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.guild = mock.Mock(id=1)
        self.player = bot.players[1]
        self.recommend()
        self.vc = self.guild.voice_client = FakeVoiceClient(self.guild)
        guild = self.guild

        self.panel_message = mock.Mock(author=bot.bot.user, components=["버튼"], embeds=[], edit=mock.AsyncMock())
        self.panel_message.edit.return_value = self.panel_message
        self.panel_message.channel.purge = mock.AsyncMock()
        channel = mock.Mock(history=self.history)
        channel.name = bot.music_channel
        guild.text_channels = [channel]

        class Ctx:
            send = mock.AsyncMock()
            voice_client = property(lambda self: guild.voice_client)

        self.ctx = Ctx()
        self.ctx.guild = guild
        self.ctx.author = mock.Mock(mention="<@1>")
        self.interaction = mock.Mock(guild=self.guild)
        self.interaction.response.send_message = mock.AsyncMock()
        self.interaction.response.defer = mock.AsyncMock()

    async def history(self, limit):
        self.searches = getattr(self, "searches", 0) + 1
        yield mock.Mock(author="다른 사람", components=[])
        yield mock.Mock(author=bot.bot.user, components=[])
        yield self.panel_message

    @staticmethod
    def text_of(view):
        return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))

    def card(self):
        return self.panel_message.edit.call_args.kwargs["view"]

    def shown(self):
        """패널 카드에 마지막으로 표시된 글"""
        return self.text_of(self.card())

    def next_song(self):
        return re.search("다음 곡 · (.*)", self.shown())[1]

    def button(self, name, view=None):
        items = (view or bot.MusicControlPanel(self.guild)).walk_children()
        return next(i for i in items if getattr(i, "custom_id", None) == f"music:{name}")

    async def press(self, name):
        await self.button(name).callback(self.interaction)

    async def start(self, *titles):
        self.player.queue.extend(track(t) for t in titles)
        await bot.play_next(self.guild, self.ctx)

    async def press_repeat(self):
        await self.press("repeat")

    async def finish_track(self):
        self.vc.stop()
        await asyncio.sleep(0.05)

    def refetch(self, side_effect=lambda url, **kwargs: track(url.split("v=")[-1])):
        """다시 받기를 네트워크 없이 흉내 낸다."""
        patcher = mock.patch.object(bot.YTDLSource, "from_url", mock.AsyncMock(side_effect=side_effect))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def recommend(self, *ids, error=None):
        """유튜브 믹스 결과를 흉내 낸다. 아무것도 안 주면 추천할 곡이 없는 상황이다."""
        patcher = mock.patch.object(bot.mix_ytdl, "extract_info", side_effect=error,
                                    return_value={"entries": [{"id": i, "title": i} for i in ids]})
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_yt_dlp_youtube_extractor_loads(self):
        from yt_dlp.extractor.youtube import YoutubeIE

        self.assertTrue(YoutubeIE.suitable("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    async def test_next_track_plays_when_current_ends(self):
        await self.start("A", "B")
        self.vc.stop()
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A", "B"])

    async def test_next_button_keeps_queue_going(self):
        await self.start("A", "B", "C")
        await self.press("next")
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A", "B"])
        self.assertIn("**[B](B)**", self.shown())
        self.vc.stop()
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A", "B", "C"])

    async def test_panel_shows_large_artwork(self):
        await self.start("A", "B")
        self.player.queue[0].thumbnail = "https://example.com/b.jpg"
        await self.finish_track()
        gallery = next(i for i in self.card().walk_children() if isinstance(i, discord.ui.MediaGallery))
        self.assertEqual(gallery.items[0].media.url, "https://example.com/b.jpg")

    async def test_panel_follows_playback(self):
        await self.start("A", "B")
        self.assertIn("**[A](A)**", self.shown())
        await self.finish_track()
        self.assertIn("**[B](B)**", self.shown())
        await self.finish_track()
        self.assertIn("음악 컨트롤 패널", self.shown())

    async def test_panel_shows_track_details(self):
        song = track("밤편지")
        song.url = "https://www.youtube.com/watch?v=x"
        song.requester = "<@1>"
        song.data = {"channel": "아이유", "duration_string": "4:13", "view_count": 1936541, "upload_date": "20231001"}
        self.player.queue.append(song)
        await self.start()
        self.assertIn("**[밤편지](https://www.youtube.com/watch?v=x)**", self.shown())
        self.assertIn("\n-# 신청자 <@1>\n", self.shown())
        self.assertNotIn("<#5>", self.shown())

    async def test_brackets_in_title_do_not_break_link(self):
        await self.start("밤편지 [가사/Lyrics]")
        self.assertIn("**[밤편지 ［가사/Lyrics］](", self.shown())

    async def bar(self, elapsed, duration):
        song = track("A")
        song.elapsed, song.data = elapsed, {"duration": duration}
        return bot.progress_bar(song), bot.progress_time(song)

    async def test_progress_bar(self):
        self.assertEqual(await self.bar(134, 549), ("▬" * 9 + "🔘" + "▬" * 30, "-# 2:14 / 9:09"))
        self.assertEqual(await self.bar(0, 3725), ("🔘" + "▬" * 39, "-# 0:00 / 1:02:05"))
        self.assertEqual(await self.bar(260, 253), ("▬" * 39 + "🔘", "-# 4:20 / 4:13"))

    async def test_progress_bar_matches_artwork_width(self):
        def length(url, **size):
            data = {"duration": 60, "thumbnail": url, "thumbnails": [{"url": "다른 것", "width": 1, "height": 1}, {"url": url, **size}]}
            return bot.progress_bar(mock.Mock(elapsed=0, data=data)).count("▬")

        self.assertEqual(length("a.jpg", width=1920, height=1080), 39)
        self.assertEqual(length("a.jpg", width=480, height=360), 31)
        self.assertEqual(length("a.jpg", width=500, height=500), 23)
        self.assertEqual(length("https://i.ytimg.com/vi_webp/x/hqdefault.webp"), 31)
        self.assertEqual(length("https://i.ytimg.com/vi_webp/x/hq720.webp", width=None, height=None), 39)

    async def test_live_stream_shows_only_elapsed_time(self):
        song = track("A")
        song.elapsed = 65
        self.assertEqual(bot.progress_time(song), "-# 1:05")

    async def tick(self):
        with mock.patch.object(commands.Bot, "voice_clients", [self.vc]):
            await bot.refresh_progress()

    async def test_progress_refreshes_only_while_playing(self):
        await self.start("A")
        edits = self.panel_message.edit
        edits.reset_mock()
        await self.tick()
        self.assertEqual(edits.await_count, 1)
        with mock.patch.object(self.vc, "is_playing", return_value=False):
            await self.tick()
        self.assertEqual(edits.await_count, 1)

    async def test_panel_is_searched_once(self):
        await self.start("A", "B")
        await self.tick()
        await self.finish_track()
        await self.tick()
        self.assertEqual(self.searches, 1)

    async def test_broken_panel_is_not_retried_until_next_track(self):
        await self.start("A", "B")
        self.panel_message.edit.side_effect = discord.HTTPException(mock.Mock(status=404, reason="Not Found"), "지워짐")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.tick()
        self.panel_message.edit.side_effect = None
        self.panel_message.edit.reset_mock()
        await self.tick()
        self.panel_message.edit.assert_not_awaited()
        await self.finish_track()
        self.assertIn("**[B](B)**", self.shown())

    async def test_progress_follows_new_panel(self):
        await self.start("A")
        new = mock.Mock(edit=mock.AsyncMock())
        new.channel.purge = mock.AsyncMock()
        self.guild.text_channels[0].send = mock.AsyncMock(return_value=new)
        await bot.create_music_channel.callback(self.ctx)
        await self.tick()
        new.edit.assert_awaited_once()

    async def test_next_recommendation_is_shown_then_played(self):
        self.refetch()
        mix = self.recommend("A", "R1", "R2")
        await self.start("A")
        self.assertEqual(self.next_song(), "📻 추천곡 찾는 중")
        await self.tick()
        self.assertEqual(self.next_song(), "📻 R1")
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "R1"])
        self.assertEqual(mix.call_count, 1)

    async def test_next_song_follows_repeat_and_queue(self):
        self.recommend("R1")
        await self.start("A", "B")
        self.assertEqual(self.next_song(), "B")
        await self.press_repeat()
        await self.tick()
        self.assertEqual(self.next_song(), "🔁 이 곡 반복")

    async def test_recommendation_is_not_searched_when_not_needed(self):
        mix = self.recommend("R1")
        await self.start("A", "B")
        await self.tick()
        await self.finish_track()
        await self.press_repeat()
        await self.tick()
        mix.assert_not_called()

    async def test_failed_search_is_not_retried_every_tick(self):
        mix = self.recommend(error=bot.youtube_dl.utils.DownloadError("믹스 없음"))
        await self.start("A")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.tick()
        await self.tick()
        self.assertEqual(mix.call_count, 1)
        self.assertEqual(self.next_song(), "없음")

    async def test_recommendation_is_chosen_again_for_each_track(self):
        mix = self.recommend("R1")
        await self.start("A")
        await self.tick()
        self.player.queue.append(track("B"))
        await self.finish_track()
        await self.tick()
        self.assertIn("list=RDB", mix.call_args.args[0])

    async def test_search_result_for_previous_track_is_dropped(self):
        self.recommend("R1")

        async def search(player):
            self.player.current = track("B")
            return [{"id": "R1", "title": "R1"}]

        await self.start("A")
        with mock.patch.object(bot, "find_recommendations", search):
            await self.tick()
        self.assertIsNone(self.player.recommendations)

    async def test_source_measures_elapsed_time(self):
        source = bot.YTDLSource(mock.Mock(**{"read.return_value": b"p"}), data={})
        for _ in range(150):
            source.read()
        self.assertEqual(source.elapsed, 3)

    async def test_panel_survives_missing_details(self):
        await self.start("A")
        self.assertIn("\n-# 📻 추천곡\n", self.shown())

    async def test_panel_lists_queue_within_discord_limits(self):
        await self.start("A", *["*긴 제목*" * 40] * 8)
        waiting = self.shown()
        self.assertLessEqual(len(waiting), 4000)
        self.assertIn("-# 2. ", waiting)
        self.assertIn("외 2곡", waiting)

    async def test_panel_updates_when_queue_changes(self):
        self.sessions("정상")
        self.ctx.typing = mock.MagicMock()
        self.ctx.author = mock.Mock(mention="<@7>")
        await bot.add.callback(self.ctx, url="곡")
        self.assertIn("신청자 <@7>", self.shown())
        self.assertEqual(self.next_song(), "없음")
        await bot.add.callback(self.ctx, url="곡")
        self.assertEqual(self.next_song(), "곡")
        await bot.remove.callback(self.ctx, 1)
        self.assertEqual(self.next_song(), "없음")

    async def test_repeat_keeps_requester(self):
        self.refetch()
        await self.start("A")
        self.player.current.requester = "<@1>"
        await self.press_repeat()
        await self.finish_track()
        self.assertEqual((self.vc.played, self.player.current.requester), (["A", "A"], "<@1>"))

    async def test_panel_resets_on_stop(self):
        await self.start("A", "B")
        await self.press("stop")
        await asyncio.sleep(0.05)
        self.assertIn("음악 컨트롤 패널", self.shown())

    async def test_panel_resets_when_bot_starts(self):
        with mock.patch.object(commands.Bot, "guilds", [self.guild]):
            await bot.on_ready()
        self.assertIn("음악 컨트롤 패널", self.shown())

    async def start_bot(self):
        with mock.patch.object(commands.Bot, "guilds", [self.guild]):
            await bot.on_ready()

    async def test_old_chats_are_removed_when_bot_starts(self):
        chats = [mock.Mock(author="사람", components=[]), mock.Mock(author=bot.bot.user, components=[]), self.panel_message]

        async def purge(*, limit, check):
            chats[:] = [m for m in chats if not check(m)]

        self.panel_message.channel.purge = purge
        await self.start_bot()
        self.assertEqual(chats, [self.panel_message])

    async def test_panel_is_found_behind_many_old_chats(self):
        async def history(*, limit):
            for message in ([mock.Mock(author="사람", components=[])] * 150 + [self.panel_message])[:limit]:
                yield message

        self.guild.text_channels[0].history = history
        await self.start_bot()
        self.panel_message.channel.purge.assert_awaited_once()

    async def test_new_panel_replaces_old_one(self):
        await self.start("A")
        new = mock.Mock(author=bot.bot.user, components=["버튼"])
        chats = [self.panel_message, new]

        async def purge(*, limit, check):
            chats[:] = [m for m in chats if not check(m)]

        new.channel.purge = purge
        self.guild.text_channels[0].send = mock.AsyncMock(return_value=new)
        await bot.create_music_channel.callback(self.ctx)
        self.assertEqual(chats, [new])

    async def test_already_deleted_chat_is_not_a_problem(self):
        message = mock.Mock(delete=mock.AsyncMock(side_effect=discord.NotFound(mock.Mock(status=404, reason="x"), "없음")))
        with self.assertNoLogs("discord.music_bot", "WARNING"):
            await bot.discard(message)

    async def test_channel_without_panel_is_not_cleaned(self):
        channel = self.guild.text_channels[0]
        channel.purge = mock.AsyncMock()
        self.panel_message.components = []
        await self.start_bot()
        channel.purge.assert_not_awaited()

    async def test_missing_permission_to_clean_is_logged(self):
        self.panel_message.channel.purge.side_effect = discord.Forbidden(mock.Mock(status=403, reason="x"), "권한 없음")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.start_bot()

    async def test_new_panel_shows_current_track(self):
        await self.start("A")
        send = self.guild.text_channels[0].send = mock.AsyncMock()
        await bot.create_music_channel.callback(self.ctx)
        self.assertIn("**[A](A)**", self.text_of(send.call_args.kwargs["view"]))

    async def test_panel_failure_does_not_stop_music(self):
        self.panel_message.edit.side_effect = discord.HTTPException(mock.Mock(status=403, reason="Forbidden"), "권한 없음")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.start("A", "B")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "B"])

    async def test_no_chat_message_when_track_starts(self):
        await self.start("A", "B")
        await self.finish_track()
        self.ctx.send.assert_not_awaited()

    async def test_stop_button_resets_state(self):
        await self.start("A", "B")
        await self.press("stop")
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A"])
        self.assertEqual(self.player.queue, [])
        self.assertFalse(self.player.is_playing)

    async def test_play_next_without_voice_resets_state(self):
        self.guild.voice_client = None
        await self.start("A")
        self.assertEqual(self.player.queue, [])
        self.assertFalse(self.player.is_playing)

    async def test_auto_leave_without_general_channel(self):
        await self.start("A", "B")
        self.guild.text_channels = []
        with mock.patch.object(commands.Bot, "voice_clients", [self.vc]):
            await bot.on_voice_state_update(mock.Mock(guild=self.guild), None, None)
        await asyncio.sleep(0.05)
        self.assertFalse(self.vc.connected)
        self.assertEqual(self.vc.played, ["A"])
        self.assertFalse(self.player.is_playing)

    async def post(self, content, *, channel=None, author_is_bot=False, author=None, components=(), join_error=None):
        """채널에 글이 올라온 상황. (글, 신청곡으로 처리한 횟수, 명령어로 처리한 횟수)를 돌려준다."""
        message = mock.Mock(content=content, components=list(components), delete=mock.AsyncMock())
        message.author = author or mock.Mock(bot=author_is_bot)
        message.channel.name = channel or bot.music_channel
        ctx = mock.Mock(invoke=mock.AsyncMock(side_effect=join_error))
        with mock.patch.object(bot.bot, "get_context", mock.AsyncMock(return_value=ctx)), \
             mock.patch.object(bot.bot, "process_commands", mock.AsyncMock()) as process, \
             mock.patch.object(commands.Bot, "user", "봇"):
            try:
                await bot.on_message(message)
            except commands.CommandInvokeError:
                pass
        return message, ctx.invoke.await_count // 2, process.await_count

    async def test_song_request_is_queued_then_deleted(self):
        message, songs, _ = await self.post("아이유 밤편지")
        self.assertEqual(songs, 1)
        message.delete.assert_awaited_once_with()

    async def test_request_is_deleted_even_when_join_fails(self):
        message, _, _ = await self.post("밤편지", join_error=commands.CommandInvokeError(Exception("음성 채널 없음")))
        message.delete.assert_awaited_once_with()

    async def test_command_in_music_channel_is_not_queued(self):
        message, songs, handled = await self.post("!queue")
        self.assertEqual((songs, handled), (0, 1))
        message.delete.assert_awaited_once_with()

    async def test_other_chatter_in_music_channel_is_only_deleted(self):
        for post in (self.post("다른 봇의 광고", author_is_bot=True), self.post("")):
            message, songs, _ = await post
            self.assertEqual(songs, 0)
            message.delete.assert_awaited_once_with()

    async def test_other_channels_are_left_alone(self):
        for author in (None, "봇"):
            message, songs, _ = await self.post("안녕", channel="일반", author=author)
            self.assertEqual(songs, 0)
            message.delete.assert_not_called()

    async def test_own_notice_disappears_but_panel_stays(self):
        notice, _, _ = await self.post("안내", author="봇")
        notice.delete.assert_awaited_once_with(delay=10)
        panel, _, _ = await self.post("", author="봇", components=["버튼"])
        panel.delete.assert_not_called()

    async def test_missing_delete_permission_is_logged(self):
        message = mock.Mock(delete=mock.AsyncMock(
            side_effect=discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), "권한 없음")))
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.discard(message)

    async def test_queue_and_remove_show_titles(self):
        self.player.queue.append(track("밤편지"))
        self.ctx.send.return_value = mock.AsyncMock()
        await bot.queue.callback(self.ctx)
        self.assertEqual(self.ctx.send.call_args.kwargs["embed"].description, "1. 밤편지")
        await bot.remove.callback(self.ctx, 1)
        self.assertTrue(self.ctx.send.call_args.args[0].endswith(": 밤편지"))

    async def test_panel_survives_restart(self):
        self.assertTrue(bot.MusicControlPanel().is_persistent())
        with mock.patch.object(bot.bot, "add_view") as add_view:
            await bot.bot.setup_hook()
        add_view.assert_called_once()

    async def test_panel_can_be_reposted(self):
        channel = mock.Mock(send=mock.AsyncMock())
        channel.name = bot.music_channel
        self.ctx.guild = mock.Mock(text_channels=[channel], create_text_channel=mock.AsyncMock())
        await bot.create_music_channel.callback(self.ctx)
        self.ctx.guild.create_text_channel.assert_not_awaited()
        channel.send.assert_awaited_once()

    async def test_repeat_replays_current_track(self):
        self.refetch()
        await self.start("A", "B")
        await self.press_repeat()
        await self.finish_track()
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "A", "A"])
        self.assertEqual([t.title for t in self.player.queue], ["B"])

    async def test_repeat_off_moves_to_queue(self):
        self.refetch()
        await self.start("A", "B")
        await self.press_repeat()
        await self.finish_track()
        await self.press_repeat()
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "A", "B"])

    async def test_next_button_during_repeat_repeats_next_track(self):
        self.refetch()
        await self.start("A", "B")
        await self.press_repeat()
        await self.press("next")
        await asyncio.sleep(0.05)
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "B", "B"])

    async def test_next_button_while_refetching_wins(self):
        async def slow(url, **kwargs):
            await asyncio.sleep(0.05)
            return track(url)

        self.refetch(slow)
        await self.start("A", "B")
        await self.press_repeat()
        self.vc.stop()
        await asyncio.sleep(0.01)
        await self.press("next")
        await asyncio.sleep(0.1)
        self.assertEqual(self.vc.played, ["A", "B"])

    async def test_repeat_gives_up_on_track_without_audio(self):
        refetch = self.refetch()
        self.player.queue.append(track("막힌 곡", played=False))
        await self.start("B")
        await self.press_repeat()
        await self.finish_track()
        refetch.assert_not_awaited()
        self.assertEqual(self.vc.played, ["막힌 곡", "B"])

    async def test_repeat_refetch_failure_moves_to_queue(self):
        self.refetch(bot.youtube_dl.utils.DownloadError("삭제된 영상"))
        await self.start("A", "B")
        await self.press_repeat()
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "B"])

    async def test_repeat_does_not_revive_finished_track(self):
        self.refetch()
        await self.start("A")
        await self.finish_track()
        await self.press_repeat()
        await self.start("B")
        self.assertEqual(self.vc.played, ["A", "B"])

    async def test_stop_button_turns_repeat_off(self):
        self.refetch()
        await self.start("A")
        await self.press_repeat()
        await self.press("stop")
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A"])
        self.assertFalse(self.player.repeat)
        self.assertFalse(self.player.is_playing)

    async def test_track_counts_as_played_after_five_seconds(self):
        source = bot.YTDLSource(mock.Mock(**{"read.return_value": b"p"}), data={})
        for _ in range(249):
            source.read()
        self.assertFalse(source.played)
        source.read()
        self.assertTrue(source.played)

    async def test_autoplay_continues_with_unplayed_recommendations(self):
        self.refetch()
        mix = self.recommend("A", "R1", "R2")
        await self.start("A")
        await self.finish_track()
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "R1", "R2"])
        self.assertIn("list=RDA", mix.call_args_list[0].args[0])
        self.assertIn("list=RDR1", mix.call_args_list[1].args[0])

    async def test_song_added_while_finding_recommendation_wins(self):
        async def slow(url, **kwargs):
            await asyncio.sleep(0.05)
            return track("R1")

        self.refetch(slow)
        self.recommend("R1")
        await self.start("A")
        self.vc.stop()
        await asyncio.sleep(0.02)
        self.player.queue.append(track("신청곡"))
        await asyncio.sleep(0.1)
        self.assertEqual(self.vc.played, ["A", "신청곡"])

    async def test_next_button_with_empty_queue_plays_recommendation(self):
        self.refetch()
        self.recommend("R1")
        await self.start("A")
        await self.press_repeat()
        await self.press("next")
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A", "R1"])
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "R1", "R1"])

    async def test_blocked_track_does_not_trigger_recommendation(self):
        mix = self.recommend("R1")
        self.player.queue.append(track("막힌 곡", played=False))
        await self.start()
        await self.finish_track()
        mix.assert_not_called()
        self.assertFalse(self.player.is_playing)

    async def test_unavailable_recommendation_is_skipped(self):
        def fetch(url, **kwargs):
            if url.endswith("R1"):
                raise bot.youtube_dl.utils.DownloadError("비공개 영상")
            return track(url.split("v=")[-1])

        self.refetch(fetch)
        self.recommend("R1", "R2")
        await self.start("A")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "R2"])

    async def test_mix_failure_stops_cleanly(self):
        self.recommend(error=bot.youtube_dl.utils.DownloadError("믹스 없음"))
        await self.start("A")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.finish_track()
        self.assertEqual(self.vc.played, ["A"])
        self.assertFalse(self.player.is_playing)

    async def test_stop_button_while_finding_recommendation(self):
        async def slow(url, **kwargs):
            await asyncio.sleep(0.03)
            return track("R1")

        self.refetch(slow)
        self.recommend("R1")
        await self.start("A")
        self.vc.stop()
        await asyncio.sleep(0.025)
        await self.press("stop")
        await asyncio.sleep(0.05)
        self.assertEqual(self.vc.played, ["A"])
        self.assertEqual(self.player.played_ids, [])
        self.assertFalse(self.player.is_playing)

    async def test_button_notices_disappear(self):
        self.guild.voice_client = None
        for name in ("pause", "next", "repeat", "stop"):
            await self.press(name)
        calls = self.interaction.response.send_message.call_args_list
        self.assertEqual(len(calls), 4)
        for call in calls:
            self.assertEqual(call.kwargs, {"ephemeral": True, "delete_after": 5}, call.args)

    async def test_working_buttons_change_panel_without_chat(self):
        await self.start("A", "B", "C")
        for name in ("pause", "pause", "repeat", "next", "stop"):
            await self.press(name)
        self.interaction.response.send_message.assert_not_awaited()
        self.assertEqual(self.interaction.response.defer.await_count, 5)

    async def test_pause_button_toggles(self):
        await self.start("A")
        await self.press("pause")
        self.assertTrue(self.vc.is_paused())
        self.assertIn("일시정지됨", self.shown())
        self.assertEqual(self.button("pause", self.card()).label, "재생")
        await self.press("pause")
        self.assertTrue(self.vc.is_playing())
        self.assertIn("음악 재생 중", self.shown())
        self.assertEqual(self.button("pause", self.card()).label, "일시정지")

    async def test_toggle_buttons_show_their_state(self):
        await self.start("A")
        for name in ("repeat",):
            self.assertEqual(self.button(name, self.card()).style, discord.ButtonStyle.gray)
            await self.press(name)
            self.assertEqual(self.button(name, self.card()).style, discord.ButtonStyle.green)

    def rows(self, view):
        """카드의 부품을 위에서부터. 글 옆에 붙은 버튼은 그 글과 함께 묶는다"""
        ui, out = discord.ui, []
        for item in view.children[0].children:
            if isinstance(item, ui.Section):
                out.append((item.children[0].content, item.accessory.custom_id))
            elif isinstance(item, ui.ActionRow):
                out.append([button.custom_id for button in item.children])
            else:
                out.append(getattr(item, "content", type(item).__name__))
        return out

    async def test_playing_panel_layout(self):
        song = track("A")
        song.thumbnail, song.data = "https://example.com/a.jpg", {"duration": 60}
        self.player.queue.append(song)
        await self.start()
        title, artwork, bar, time, buttons = self.rows(self.card())
        self.assertTrue(title[0].startswith("### 음악 재생 중"))
        self.assertEqual(title[1], "music:stop")
        self.assertEqual(artwork, "MediaGallery")
        self.assertEqual(set(bar), {"🔘", "▬"})
        self.assertEqual(time, ("-# 0:00 / 1:00", "music:seek"))
        self.assertEqual(buttons, ["music:back", "music:pause", "music:forward", "music:next", "music:repeat"])

    async def test_live_stream_panel_has_no_bar_or_seek(self):
        await self.start("A")
        self.assertEqual(self.rows(self.card())[1], "-# 0:00")

    async def test_idle_panel_layout(self):
        title, line, buttons = self.rows(bot.MusicControlPanel(self.guild))
        self.assertEqual((title[1], line, len(buttons)), ("music:stop", "Separator", 5))

    async def test_old_embed_panel_becomes_card(self):
        self.panel_message.embeds = ["예전 임베드"]
        await self.start("A")
        self.assertEqual(self.panel_message.edit.call_args.kwargs["embed"], None)
        self.panel_message.embeds = []
        await self.tick()
        self.assertNotIn("embed", self.panel_message.edit.call_args.kwargs)

    async def test_bot_never_pings(self):
        self.assertEqual(bot.bot.allowed_mentions.to_dict(), {"parse": []})

    async def test_song_without_recommendations_shows_none(self):
        song = track("사운드클라우드 곡")
        song.id = None
        self.player.queue.append(song)
        await self.start()
        self.assertEqual(self.next_song(), "없음")

    async def test_error_after_track_is_logged_and_player_recovers(self):
        await self.start("A")
        with mock.patch.object(bot, "start_next", mock.AsyncMock(side_effect=RuntimeError("고장"))):
            with self.assertLogs("discord.music_bot", "ERROR") as logs:
                await self.finish_track()
        self.assertIn("고장", logs.output[0])
        self.assertFalse(self.player.is_playing)

    async def test_only_youtube_tracks_seed_recommendations(self):
        def source(site):
            return bot.YTDLSource(discord.PCMAudio(mock.Mock()), data={"id": "x", "extractor_key": site})

        self.assertEqual(source("Youtube").id, "x")
        self.assertIsNone(source("Soundcloud").id)

    def sessions(self, *urls):
        """유튜브 세션을 흉내 낸다. 음원 주소가 "막힘" 인 세션은 소리가 나오지 않는다."""
        class Source(discord.AudioSource):
            def __init__(self, url, **kwargs):
                self.url = url

            def read(self):
                return b"" if self.url == "막힘" else b"\0" * 3840

        made = [mock.Mock(**{"extract_info.return_value": {"title": "곡", "url": url}}) for url in urls]
        for patcher in (
            mock.patch.object(bot, "sessions", {}),
            mock.patch.object(bot.youtube_dl, "YoutubeDL", side_effect=made + made[-1:] * 9),
            mock.patch.object(discord, "FFmpegPCMAudio", Source),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return made

    def tried_clients(self):
        """만든 유튜브 세션들의 접속 방식"""
        calls = bot.youtube_dl.YoutubeDL.call_args_list
        return [c.args[0]["extractor_args"]["youtube"]["player_client"][0] for c in calls]

    async def test_blocked_client_falls_back_to_next(self):
        self.sessions("막힘", "정상")
        with self.assertLogs("discord.music_bot", "WARNING"):
            source = await bot.YTDLSource.from_url("곡", stream=True)
        self.assertTrue(source.read())
        self.assertEqual(self.tried_clients(), ["tv_simply", "visionos"])

    async def test_bot_check_falls_back_to_next(self):
        checked, _ = self.sessions("정상", "정상")
        checked.extract_info.side_effect = bot.youtube_dl.utils.DownloadError("Sign in to confirm you're not a bot")
        with self.assertLogs("discord.music_bot", "WARNING"):
            source = await bot.YTDLSource.from_url("곡", stream=True)
        self.assertTrue(source.read())

    async def test_working_session_is_kept(self):
        session, _ = self.sessions("정상", "정상")
        await bot.YTDLSource.from_url("곡", stream=True)
        await bot.YTDLSource.from_url("곡", stream=True)
        self.assertEqual(session.extract_info.call_count, 2)
        self.assertEqual(self.tried_clients(), ["tv_simply"])

    async def test_failed_session_is_renewed_next_time(self):
        self.sessions("막힘", "정상", "정상")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.YTDLSource.from_url("곡", stream=True)
        await bot.YTDLSource.from_url("곡", stream=True)
        self.assertEqual(self.tried_clients(), ["tv_simply", "visionos", "tv_simply"])

    async def test_only_queued_song_is_announced_briefly(self):
        self.sessions("정상")
        self.ctx.typing = mock.MagicMock()
        await bot.add.callback(self.ctx, url="곡")
        self.ctx.send.assert_not_awaited()  # 바로 재생되면 패널에 나온다
        await bot.add.callback(self.ctx, url="곡")
        self.assertEqual((len(self.vc.played), len(self.player.queue)), (1, 1))
        self.ctx.send.assert_awaited_once_with("🎵 대기열에 추가되었습니다: 곡", delete_after=10)

    def opus_session(self, *packets, site="Youtube"):
        class OpusSource(discord.AudioSource):
            def __init__(self, url, *, codec=None, **kwargs):
                self.codec, self.packets = codec, list(packets)

            def read(self):
                return self.packets.pop(0) if self.packets else b""

            def is_opus(self):
                return True

        session, = self.sessions("정상")
        session.extract_info.return_value = {"title": "곡", "url": "정상", "acodec": "opus", "extractor_key": site}
        patcher = mock.patch.object(discord, "FFmpegOpusAudio", OpusSource)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_youtube_opus_is_sent_without_reencoding(self):
        self.opus_session(b"OpusHead..", b"OpusTags..", b"p1", b"p2")
        source = await bot.YTDLSource.from_url("곡", stream=True)
        self.assertTrue(source.is_opus())
        self.assertEqual(source.source.codec, "copy")
        self.assertEqual(source.read(), b"p2")

    async def test_opus_headers_alone_do_not_count_as_audio(self):
        self.opus_session(b"OpusHead..", b"OpusTags..")
        with self.assertLogs("discord.music_bot", "WARNING"), self.assertRaises(bot.youtube_dl.utils.DownloadError):
            await bot.YTDLSource.from_url("곡", stream=True)

    async def test_other_sites_are_decoded(self):
        self.opus_session(b"p1", site="Soundcloud")
        source = await bot.YTDLSource.from_url("곡", stream=True)
        self.assertFalse(source.is_opus())

    async def test_unplayable_song_is_reported_and_not_queued(self):
        self.sessions("막힘")
        self.ctx.typing = mock.MagicMock()
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.add.callback(self.ctx, url="곡")
        self.assertEqual(self.player.queue, [])
        self.assertEqual(self.vc.played, [])
        self.assertIn("재생할 수 없", self.ctx.send.call_args.args[0])

    def other_guild(self):
        guild = mock.Mock(id=2, text_channels=[])
        guild.voice_client = FakeVoiceClient(guild)
        return guild

    async def test_guilds_do_not_share_playback(self):
        await self.start("A", "A2")
        other = self.other_guild()
        self.assertIn("음악 컨트롤 패널", bot.panel_text(other))
        bot.players[2].queue.append(track("B"))
        await bot.play_next(other, self.ctx)
        self.assertEqual((self.vc.played, other.voice_client.played), (["A"], ["B"]))

        self.interaction.guild = other
        stop = next(i for i in bot.MusicControlPanel(other).walk_children() if getattr(i, "custom_id", "") == "music:stop")
        await stop.callback(self.interaction)
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "A2"])

    async def test_playlist_links_load_one_song(self):
        self.assertEqual(bot.new_session("visionos").params["playlistend"], 1)
        self.assertEqual(bot.mix_ytdl.params["playlistend"], 25)

    async def test_titles_are_searched_and_links_are_kept(self):
        for title in ("Re:Zero OP", "NewJeans: Ditto", "AC/DC Thunderstruck", "아이유 밤편지", "ytsearch30:단어", "vs."):
            self.assertEqual(bot.to_query(title), f"ytsearch1:{title}")
        for link in ("https://youtu.be/x", "http://soundcloud.com/a/b", "youtu.be/x", "www.youtube.com/watch?v=x&list=y"):
            self.assertEqual(bot.to_query(link), link)

    async def test_requested_title_is_searched(self):
        session, = self.sessions("정상")
        await bot.YTDLSource.from_url("Re:Zero OP", stream=True)
        self.assertEqual(session.extract_info.call_args.args[0], "ytsearch1:Re:Zero OP")

    async def test_unexpected_extractor_error_is_reported(self):
        session, = self.sessions("정상")
        session.extract_info.side_effect = IndexError("검색 결과 없음")
        self.ctx.typing = mock.MagicMock()
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.add.callback(self.ctx, url="가" * 3000)
        text = self.ctx.send.call_args.args[0]
        self.assertIn("재생할 수 없", text)
        self.assertLess(len(text), 2000)

    async def voice_event(self, member=None, after=None):
        member = member or mock.Mock()
        member.guild = self.guild
        with mock.patch.object(commands.Bot, "voice_clients", [self.vc]):
            await bot.on_voice_state_update(member, None, mock.Mock(channel=after))
        await asyncio.sleep(0.05)

    async def test_auto_leave_survives_missing_permission(self):
        general = mock.Mock(send=mock.AsyncMock(side_effect=discord.Forbidden(mock.Mock(status=403, reason="x"), "권한 없음")))
        general.name = "일반"
        self.guild.text_channels.append(general)
        await self.start("A")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.voice_event()
        self.assertFalse(self.vc.connected)

    async def test_auto_leave_ignores_other_bots(self):
        self.vc.channel.members = [mock.Mock(bot=True), mock.Mock(bot=True)]
        await self.voice_event()
        self.assertFalse(self.vc.connected)

    async def test_bot_stays_while_someone_listens(self):
        self.vc.channel.members = [mock.Mock(bot=True), mock.Mock(bot=False)]
        await self.voice_event()
        self.assertTrue(self.vc.connected)

    async def test_being_kicked_is_not_reported_as_empty_channel(self):
        me = mock.Mock()
        general = mock.Mock(send=mock.AsyncMock())
        general.name = "일반"
        self.guild.text_channels.append(general)
        with mock.patch.object(commands.Bot, "user", me):
            await self.voice_event(member=me)
        general.send.assert_not_awaited()

    async def test_progress_loop_survives_errors(self):
        await self.start("A")
        with mock.patch.object(bot, "find_recommendations", mock.AsyncMock(side_effect=RuntimeError("예상 못 한 오류"))):
            with self.assertLogs("discord.music_bot", "ERROR"):
                await self.tick()

    async def test_mix_with_unexpected_error_gives_no_recommendation(self):
        self.recommend(error=KeyError("id"))
        await self.start("A")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.finish_track()
        self.assertFalse(self.player.is_playing)

    async def test_long_queue_fits_in_embed(self):
        self.player.queue.extend(track("*" * 100) for _ in range(70))
        self.ctx.send.return_value = mock.AsyncMock()
        await bot.queue.callback(self.ctx)
        text = self.ctx.send.call_args.kwargs["embed"].description
        self.assertLessEqual(len(text), 4096)
        self.assertIn("외 50곡", text)

    async def try_join(self, *, allowed=True, error=None):
        self.guild.voice_client = None
        channel = mock.Mock(connect=mock.AsyncMock(side_effect=error))
        channel.permissions_for.return_value = mock.Mock(connect=allowed, speak=allowed)
        self.ctx.author = mock.Mock(voice=mock.Mock(channel=channel))
        with self.assertRaises(commands.CommandInvokeError):
            await bot.join.callback(self.ctx)
        self.assertIn("들어가지 못했습니다", self.ctx.send.call_args.kwargs["embed"].fields[0].value)
        return channel

    async def test_join_failure_is_reported(self):
        await self.try_join(error=asyncio.TimeoutError())

    async def test_missing_voice_permission_is_reported_at_once(self):
        channel = await self.try_join(allowed=False)
        channel.connect.assert_not_awaited()

    async def test_skip_restarts_stalled_queue(self):
        self.player.queue.append(track("남은 곡"))
        await self.press("next")
        self.assertEqual(self.vc.played, ["남은 곡"])

    async def test_seek_swaps_audio_without_ending_track(self):
        made = []

        class Source(discord.AudioSource):
            def __init__(self, url, *, before_options, **kwargs):
                self.url, self.before_options, self.closed = url, before_options, False
                self.data = [f"{len(made)}-{i}".encode() for i in range(3)] if url == "정상" else []
                made.append(self)

            def read(self):
                return self.data.pop(0) if self.data else b""

            def cleanup(self):
                self.closed = True

        self.sessions("정상")
        with mock.patch.object(discord, "FFmpegPCMAudio", Source):
            song = await bot.YTDLSource.from_url("곡", stream=True)
            self.assertTrue(song.seek(90))
            self.assertNotIn("-ss", made[0].before_options)
            self.assertIn("-ss 90", made[1].before_options)
            self.assertEqual((song.elapsed, song.read()), (90, b"1-1"))
            self.assertEqual((made[0].closed, made[1].closed), (True, False))

            # 새 지점이 열리지 않으면 듣던 자리에서 계속 나온다
            song.filename = "막힘"
            self.assertFalse(song.seek(10))
            self.assertEqual((song.elapsed, song.read()), (90, b"1-2"))
            self.assertEqual((made[1].closed, made[2].closed), (False, True))

    async def test_seek_lands_on_exact_position(self):
        """유튜브처럼 10초 묶음으로 된 Opus 파일에서 진짜 ffmpeg 로 옮긴다"""
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(bot.ffmpeg_options, before_options=""):
            path = f"{folder}/a.webm"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=25:r=48000", "-ac", "2", "-c:a", "libopus",
                 "-cluster_time_limit", "10000", "-cluster_size_limit", "100000000", path], check=True)
            data = {"extractor_key": "Youtube", "acodec": "opus"}
            song = bot.YTDLSource(bot.YTDLSource.open_audio(path, data), data=data, filename=path)
            packets = [song.read() for _ in range(1200)]
            for seconds in (17, 3):
                self.assertTrue(song.seek(seconds))
                self.assertAlmostEqual(packets.index(song.read()) / 50, seconds, delta=0.1)
            song.cleanup()

    async def start_seekable(self, elapsed=30, duration=100):
        song = track("A")
        song.elapsed, song.data = elapsed, {"duration": duration}

        def seek(seconds):
            song.elapsed = seconds
            return True

        song.seek = mock.Mock(side_effect=seek)
        self.player.queue.append(song)
        await self.start()
        followup = self.interaction.followup.send = mock.AsyncMock()
        followup.return_value.delete = mock.AsyncMock()
        return song

    async def test_seek_buttons_move_ten_seconds(self):
        song = await self.start_seekable()
        await self.press("back")
        self.assertEqual(song.elapsed, 20)
        await self.press("forward")
        self.assertEqual(song.elapsed, 30)
        self.assertIn("0:30 / 1:40", self.shown())

    async def test_seek_buttons_stay_inside_song(self):
        song = await self.start_seekable(elapsed=4)
        await self.press("back")
        self.assertEqual(song.elapsed, 0)
        song.elapsed = 95
        await self.press("forward")
        self.assertEqual(song.elapsed, 99)

    async def test_fast_presses_add_up(self):
        song = await self.start_seekable()
        await asyncio.gather(*(self.press("forward") for _ in range(3)))
        self.assertEqual(song.elapsed, 60)

    async def test_seek_needs_a_song_with_length(self):
        await self.start_seekable()
        buttons = [self.button(name, self.card()) for name in ("back", "forward", "seek")]
        for current in (None, track("실시간 방송")):  # 버튼을 누르기 직전에 곡이 바뀐 경우
            self.player.current = current
            for button in buttons:
                await button.callback(self.interaction)
        self.assertEqual(self.interaction.response.send_message.await_count, 6)

    async def test_failed_seek_is_reported(self):
        song = await self.start_seekable()
        song.seek.side_effect = lambda seconds: False
        await self.press("forward")
        self.assertIn("옮기지 못했습니다", self.interaction.followup.send.call_args.args[0])

    async def submit(self, text, change=None):
        """「구간 이동」 입력창을 열어 text 를 보낸다"""
        self.interaction.response.send_modal = mock.AsyncMock()
        await self.press("seek")
        modal = self.interaction.response.send_modal.call_args.args[0]
        if change:
            self.player.current = change
        modal.position._value = text
        await modal.on_submit(self.interaction)

    async def test_typed_position_is_played(self):
        song = await self.start_seekable()
        await self.submit(" 1:30 ")
        self.assertEqual(song.elapsed, 90)

    async def test_wrong_position_is_rejected(self):
        song = await self.start_seekable()
        for text in ("가나다", "1:75", "-5", "1:40", "9:99:99:99"):
            await self.submit(text)
        song.seek.assert_not_called()
        self.assertEqual(self.interaction.response.send_message.await_count, 5)

    async def test_typed_position_is_ignored_when_song_changed(self):
        song = await self.start_seekable()
        await self.submit("0:10", change=track("B"))
        song.seek.assert_not_called()

    async def test_position_formats(self):
        self.assertEqual([bot.parse_clock(t) for t in ("90", "1:30", "1:02:05", "0:00", "1:5")], [90, 90, 3725, 0, 65])

    async def test_only_listeners_can_press_buttons(self):
        view = bot.MusicControlPanel(self.guild)
        self.interaction.user = mock.Mock(voice=mock.Mock(channel=self.vc.channel))
        self.assertTrue(await view.interaction_check(self.interaction))
        for voice in (None, mock.Mock(channel="다른 채널")):
            self.interaction.user.voice = voice
            self.assertFalse(await view.interaction_check(self.interaction))
        self.assertEqual(self.interaction.response.send_message.await_count, 2)
        self.guild.voice_client = None  # 봇이 나가 있으면 각 버튼이 알아서 안내한다
        self.assertTrue(await view.interaction_check(self.interaction))

    PLAYLIST = "https://www.youtube.com/playlist?list=PL1"

    def playlist(self, *titles):
        entries = [{"id": t, "title": t} for t in titles]
        patcher = mock.patch.object(bot.mix_ytdl, "extract_info", return_value={"title": "목록", "entries": entries})
        self.addCleanup(patcher.stop)
        self.ctx.typing = mock.MagicMock()
        return patcher.start()

    async def test_playlist_is_queued_and_opened_one_by_one(self):
        fetch = self.refetch()
        self.playlist("A", "[Private video]", "B", "[Deleted video]", "C")
        await bot.add.callback(self.ctx, url=self.PLAYLIST)
        self.assertEqual((self.vc.played, [s.title for s in self.player.queue]), (["A"], ["B", "C"]))
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(self.player.current.requester, "<@1>")
        self.ctx.send.assert_awaited_once_with("🎵 재생 목록에서 3곡을 추가했습니다", delete_after=10)
        await self.finish_track()
        await self.finish_track()
        self.assertEqual(self.vc.played, ["A", "B", "C"])

    async def test_only_playlist_links_add_many_songs(self):
        for link in (self.PLAYLIST, "youtube.com/playlist?list=PL1", "https://music.youtube.com/playlist?list=PL1"):
            self.assertTrue(bot.is_playlist(link), link)
        for link in ("https://www.youtube.com/watch?v=x&list=PL1", "https://youtu.be/x?list=PL1", "playlist?", "아이유 playlist"):
            self.assertFalse(bot.is_playlist(link), link)

    async def test_empty_or_broken_playlist_is_reported(self):
        self.playlist()
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.add.callback(self.ctx, url=self.PLAYLIST)
        self.playlist().side_effect = KeyError("깨진 응답")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.add.callback(self.ctx, url=self.PLAYLIST)
        self.assertEqual(self.ctx.send.await_count, 2)
        self.assertIn("재생할 수 없", self.ctx.send.call_args.args[0])

    async def test_request_while_opening_playlist_song_waits(self):
        async def slow(url, **kwargs):
            await asyncio.sleep(0.05)
            return track(url.split("v=")[-1])

        self.refetch(slow)
        self.playlist("A", "B")
        adding = asyncio.create_task(bot.add.callback(self.ctx, url=self.PLAYLIST))
        await asyncio.sleep(0.02)
        self.assertTrue(self.player.is_playing)
        self.player.queue.append(track("C"))
        await adding
        self.assertEqual((self.vc.played, [s.title for s in self.player.queue]), (["A"], ["B", "C"]))

    async def test_unavailable_playlist_songs_are_skipped_but_not_forever(self):
        def fetch(url, **kwargs):
            if "막힘" in url:
                raise bot.youtube_dl.utils.DownloadError("막힘")
            return track(url.split("v=")[-1])

        self.refetch(fetch)
        self.playlist("막힘1", "막힘2", "A", "막힘3", "막힘4", "막힘5", "막힘6")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await bot.add.callback(self.ctx, url=self.PLAYLIST)
        self.assertEqual(self.vc.played, ["A"])
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.finish_track()
        self.assertFalse(self.player.is_playing)
        self.assertEqual([s.title for s in self.player.queue], ["막힘6"])  # 유튜브에 쉬지 않고 요청하지 않게 남겨 둔다
        self.assertIn("스킵", self.ctx.send.call_args.args[0])

    async def test_stop_while_opening_playlist_song(self):
        async def slow(url, **kwargs):
            await asyncio.sleep(0.05)
            return track("A")

        self.refetch(slow)
        self.playlist("A", "B")
        adding = asyncio.create_task(bot.add.callback(self.ctx, url=self.PLAYLIST))
        await asyncio.sleep(0.02)
        self.player.reset()  # 정지한 뒤 곧바로 다시 부른 상황
        await adding
        self.assertEqual(self.vc.played, [])

    async def test_shuffle_button_appears_with_two_waiting_songs(self):
        await self.start("A", "B")
        self.assertNotIn("music:shuffle", str(self.rows(self.card())))
        self.player.queue.append(track("C"))
        rows = self.rows(bot.MusicControlPanel(self.guild))
        self.assertEqual(rows[1], ("-# 다음 곡 · B\n-# 2. C", "music:shuffle"))
        with mock.patch.object(bot.random, "shuffle", lambda songs: songs.reverse()):
            await self.press("shuffle")
        self.assertEqual(self.next_song(), "C")

    async def restart_bot(self, listeners=1):
        """봇이 꺼졌다 켜진 상황. 음성 채널에 listeners 명이 남아 있다"""
        bot.players.clear()
        self.player = bot.players[1]
        self.guild.voice_client = None
        voice = mock.Mock(id=77, members=[mock.Mock(bot=False)] * listeners)

        async def connect():
            self.vc = self.guild.voice_client = FakeVoiceClient(self.guild)

        voice.connect = mock.AsyncMock(side_effect=connect)
        self.guild.get_channel = lambda id: voice if id == 77 else None
        self.guild.text_channels[0].send = mock.AsyncMock()
        bot.resumed = False
        await self.start_bot()
        return voice

    async def play_and_save(self):
        bot.resumed = True
        self.vc.channel.id = 77
        await self.start("A", "B", "C")
        self.player.current.elapsed, self.player.current.data = 83, {"duration": 200}
        self.player.current.requester = "<@1>"
        await self.press_repeat()
        await self.tick()

    async def test_playback_resumes_after_restart(self):
        opened = []

        def fetch(url, **kwargs):
            song = track(url)
            song.data, song.seek = {"duration": 200}, mock.Mock(return_value=True)
            opened.append(song)
            return song

        self.refetch(fetch)
        await self.play_and_save()
        await self.restart_bot()
        self.assertEqual(self.vc.played, ["A"])
        opened[0].seek.assert_called_once_with(83)
        self.assertEqual((self.player.current.requester, self.player.repeat), ("<@1>", True))
        self.assertEqual([s.title for s in self.player.queue], ["B", "C"])
        self.assertEqual(self.player.played_ids, ["A"])
        self.assertTrue(bot.resumed)

    async def test_playback_does_not_resume_in_empty_channel(self):
        await self.play_and_save()
        voice = await self.restart_bot(listeners=0)
        voice.connect.assert_not_awaited()

    async def test_old_playback_does_not_resume(self):
        await self.play_and_save()
        with mock.patch.object(bot.time, "time", return_value=bot.time.time() + 601):
            voice = await self.restart_bot()
        voice.connect.assert_not_awaited()

    async def test_stopped_playback_does_not_resume(self):
        await self.play_and_save()
        await self.press("stop")
        await asyncio.sleep(0.05)
        with mock.patch.object(commands.Bot, "voice_clients", []):
            await bot.refresh_progress()
        voice = await self.restart_bot()
        voice.connect.assert_not_awaited()

    async def test_saved_playback_survives_until_resumed(self):
        await self.play_and_save()
        bot.resumed = False
        with mock.patch.object(commands.Bot, "voice_clients", []):
            await bot.refresh_progress()  # 켜진 직후, 이어받기 전에 도는 갱신
        self.assertEqual(list(bot.load_state()), ["1"])

    async def test_broken_state_file_is_ignored(self):
        with open(bot.STATE_FILE, "w") as f:
            f.write("{깨짐")
        with self.assertLogs("discord.music_bot", "WARNING"):
            await self.restart_bot()

    async def test_failed_save_does_not_stop_progress(self):
        bot.resumed = True
        await self.start("A")
        self.panel_message.edit.reset_mock()
        with mock.patch.object(bot, "save_state", side_effect=TypeError("고장")), self.assertLogs("discord.music_bot", "ERROR"):
            await self.tick()
        self.panel_message.edit.assert_awaited_once()

    async def test_failed_resume_does_not_stop_startup(self):
        await self.play_and_save()
        with mock.patch.object(bot, "resume", mock.AsyncMock(side_effect=RuntimeError("접속 실패"))):
            with self.assertLogs("discord.music_bot", "ERROR"):
                await self.restart_bot()
        self.assertTrue(bot.resumed)
        self.assertIn("음악 컨트롤 패널", self.shown())


if __name__ == "__main__":
    unittest.main()

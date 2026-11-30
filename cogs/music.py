from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands, tasks
import wavelink
from wavelink.exceptions import QueueEmpty
import aiohttp
import asyncio
import logging
import math
import re
import time
from typing import Optional, Literal

from config import LAVALINK_HOST, LAVALINK_PORT, LAVALINK_PASSWORD, LAVALINK_SECURE, VERSION

log = logging.getLogger("CSGDiscordBot.music")

# How many queued tracks one page of the queue embed shows.
QUEUE_PAGE_SIZE = 10

# The bot leaves voice after this many seconds with nothing playing.
IDLE_TIMEOUT_SECONDS = 5 * 60

# /music play search suggestions
AUTOCOMPLETE_MIN_CHARS = 3        # don't search until the user has typed this much
AUTOCOMPLETE_DEBOUNCE = 0.4       # seconds to wait for the user to stop typing
AUTOCOMPLETE_TIMEOUT = 2.2        # Discord only gives us 3 seconds in total
AUTOCOMPLETE_CACHE_TTL = 300      # seconds a search result is reused
AUTOCOMPLETE_CACHE_SIZE = 200


def _guild_id(player) -> object:
    guild = getattr(player, "guild", None)
    return guild.id if guild else "?"


class SearchSelect(discord.ui.Select):
    def __init__(self, tracks: list[wavelink.Playable], cog: Music):
        self.tracks = tracks
        self.cog = cog

        options = []
        for idx, track in enumerate(tracks[:5]):
            dur_str = cog.format_millis(track.length) if not track.is_stream else "LIVE"
            label = f"{idx + 1}. {track.title}"[:100]
            description = f"By {track.author} ({dur_str})"[:100]
            options.append(discord.SelectOption(label=label, description=description, value=str(idx)))

        super().__init__(
            placeholder="Choose a song to play...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()

        selected_index = int(self.values[0])
        track = self.tracks[selected_index]
        player: wavelink.Player = interaction.guild.voice_client

        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.followup.send("❌ You must be in a voice channel to select a track.", ephemeral=True)

        voice_channel = interaction.user.voice.channel
        if not player:
            await self.cog.ensure_node()
            try:
                player = await self.cog.connect_player(voice_channel)
            except (wavelink.ChannelTimeoutException, wavelink.InvalidNodeException):
                return await interaction.followup.send(
                    "❌ I couldn't finish connecting to voice. The Lavalink node never completed the handshake. Please try again in a bit.",
                    ephemeral=True,
                )
            player.home = interaction.channel
        elif player.channel != voice_channel:
            warning = self.cog._other_channel_warning(player, voice_channel)
            if warning:
                return await interaction.followup.send(warning, ephemeral=True)
            await player.move_to(voice_channel)
            player.home = interaction.channel
        else:
            player.home = interaction.channel

        try:
            if not player.playing:
                await self.cog._start_track(player, track)
                embed = discord.Embed(
                    title="🎶 Now Playing",
                    description=f"[{track.title}]({track.uri}) by **{track.author}**",
                    color=0x5865F2,
                )
                if track.artwork:
                    embed.set_thumbnail(url=track.artwork)
                await interaction.followup.edit_message(interaction.message.id, content=None, embed=embed, view=StartControlsView(player))
            else:
                await player.queue.put_wait(track)
                await interaction.followup.edit_message(
                    interaction.message.id,
                    content=None,
                    embed=self.cog.build_queued_embed(track, len(player.queue)),
                    view=None,
                )
        except Exception as e:
            if getattr(e, "status", None) == 404 or "404" in str(e):
                await self.cog.reconnect_node()
                await interaction.followup.send("⚠️ Lavalink session expired. Reconnected node—please try your command again.", ephemeral=True)
            else:
                raise e


class SearchView(discord.ui.View):
    def __init__(self, tracks: list[wavelink.Playable], author: discord.User | discord.Member, cog: Music, timeout: float = 30.0):
        super().__init__(timeout=timeout)
        self.author = author
        self.message: discord.Message | None = None
        self.add_item(SearchSelect(tracks, cog))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("❌ Only the person who ran the search command can choose a song.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="⏰ Search selection timed out.", embed=None, view=None)
            except discord.HTTPException:
                pass


class MusicControlsView(discord.ui.View):
    def __init__(self, cog: Music, player: wavelink.Player, author: discord.User | discord.Member, queue_view: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        self.player = player
        self.author = author
        self.page = 0
        self.queue_view = queue_view  # True while the message shows the queue; paging only applies then
        self.update_buttons()

    def total_pages(self) -> int:
        if not self.player:
            return 1
        return max(1, math.ceil(len(self.player.queue) / QUEUE_PAGE_SIZE))

    def update_buttons(self):
        mode = self.player.queue.mode if self.player else wavelink.QueueMode.normal
        autoplay_on = bool(self.player) and self.player.autoplay is not wavelink.AutoPlayMode.disabled

        self.off_btn.style = discord.ButtonStyle.primary if mode == wavelink.QueueMode.normal else discord.ButtonStyle.secondary
        self.track_btn.style = discord.ButtonStyle.primary if mode == wavelink.QueueMode.loop else discord.ButtonStyle.secondary
        self.queue_btn.style = discord.ButtonStyle.primary if mode == wavelink.QueueMode.loop_all else discord.ButtonStyle.secondary
        self.autoplay_btn.style = discord.ButtonStyle.primary if autoplay_on else discord.ButtonStyle.secondary

        # Paging row: only shown on the queue embed, and only when there is more than one page.
        pages = self.total_pages()
        self.page = max(0, min(self.page, pages - 1))
        self.page_btn.label = f"{self.page + 1}/{pages}"
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= pages - 1
        show_nav = self.queue_view and pages > 1
        for button in (self.prev_btn, self.page_btn, self.next_btn):
            present = button in self.children
            if show_nav and not present:
                self.add_item(button)
            elif not show_nav and present:
                self.remove_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (interaction.data or {}).get("custom_id") in ("queue_prev", "queue_next"):
            return True  # browsing the queue is read-only, so anyone may page through it
        if not interaction.user.voice or interaction.user.voice.channel != self.player.channel:
            await interaction.response.send_message("❌ You must be in the same voice channel to use music controls.", ephemeral=True)
            return False
        return True

    async def _render(self, interaction: discord.Interaction):
        """Rebuilds whichever embed (queue or now playing) this message is showing, plus the buttons."""
        embeds = interaction.message.embeds if interaction.message else []
        self.queue_view = bool(embeds and "Queue" in (embeds[0].title or ""))
        self.update_buttons()
        if self.queue_view:
            embed = self.cog.build_queue_embed(self.player, self.page)
        else:
            embed = self.cog.build_nowplaying_embed(self.player)
        await interaction.followup.edit_message(interaction.message.id, embed=embed, view=self)

    @discord.ui.button(label="Off", emoji="➡️", custom_id="loop_off")
    async def off_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.player.queue.mode = wavelink.QueueMode.normal
        await self._render(interaction)

    @discord.ui.button(label="Track", emoji="🔂", custom_id="loop_track")
    async def track_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.player.queue.mode = wavelink.QueueMode.loop
        await self._render(interaction)

    @discord.ui.button(label="Queue", emoji="🔁", custom_id="loop_queue")
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.player.queue.mode = wavelink.QueueMode.loop_all
        await self._render(interaction)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="loop_shuffle")
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if self.player.queue.is_empty:
            return await interaction.followup.send("❌ Queue is empty, nothing to shuffle!", ephemeral=True)

        self.player.queue.shuffle()
        self.page = 0
        await self._render(interaction)

    @discord.ui.button(label="Autoplay", emoji="♾️", style=discord.ButtonStyle.secondary, custom_id="loop_autoplay")
    async def autoplay_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if self.player.autoplay is wavelink.AutoPlayMode.disabled:
            self.player.autoplay = wavelink.AutoPlayMode.enabled
        else:
            self.player.autoplay = wavelink.AutoPlayMode.disabled
        await self._render(interaction)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=1, custom_id="queue_prev")
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.page -= 1
        await self._render(interaction)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True, row=1, custom_id="queue_page")
    async def page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # just a page indicator

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=1, custom_id="queue_next")
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.page += 1
        await self._render(interaction)


class StartControlsView(discord.ui.View):
    """Loop + Autoplay buttons. Only attached to the Now Playing message that STARTS playback."""

    def __init__(self, player: wavelink.Player):
        super().__init__(timeout=None)
        self.player = player
        self.update_buttons()

    def update_buttons(self):
        loop_on = self.player.queue.mode == wavelink.QueueMode.loop
        autoplay_on = self.player.autoplay is not wavelink.AutoPlayMode.disabled
        self.loop_btn.style = discord.ButtonStyle.primary if loop_on else discord.ButtonStyle.secondary
        self.autoplay_btn.style = discord.ButtonStyle.primary if autoplay_on else discord.ButtonStyle.secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.voice or interaction.user.voice.channel != self.player.channel:
            await interaction.response.send_message("❌ You must be in the same voice channel to use music controls.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Loop", emoji="🔂", style=discord.ButtonStyle.secondary)
    async def loop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.player.queue.mode == wavelink.QueueMode.loop:
            self.player.queue.mode = wavelink.QueueMode.normal
            note = "➡️ Track loop is now **off**."
        else:
            self.player.queue.mode = wavelink.QueueMode.loop
            note = "🔂 Now looping the **current track**."
        self.update_buttons()
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(note, ephemeral=True)

    @discord.ui.button(label="Autoplay", emoji="♾️", style=discord.ButtonStyle.secondary)
    async def autoplay_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.player.autoplay is wavelink.AutoPlayMode.disabled:
            self.player.autoplay = wavelink.AutoPlayMode.enabled
            note = "♾️ Autoplay is **on**. When the queue runs out, I'll add similar songs."
        else:
            self.player.autoplay = wavelink.AutoPlayMode.disabled
            note = "⏹️ Autoplay is **off**."
        self.update_buttons()
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(note, ephemeral=True)


class Music(commands.Cog):
    """Music player commands powered by Wavelink & Lavalink."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._ac_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}
        self._ac_tokens: dict[int, int] = {}

    async def cog_load(self):
        """Connect to the Lavalink node and start background tasks when the Cog is loaded."""
        await self.reconnect_node()
        self.check_inactivity.start()

    async def reconnect_node(self):
        """Cleanly (re)connect the Lavalink node, fully removing old/stale ones first."""
        # Pool.close() only disconnects nodes; it leaves them registered, which makes the
        # next connect get skipped ("already have a node with identifier"). Eject each node instead.
        for old in list(wavelink.Pool.nodes.values()):
            try:
                await old.close(eject=True)
            except Exception as e:
                log.warning("Failed to close old Lavalink node '%s': %s", old.identifier, e)

        # If an old node is somehow still registered, use a fresh identifier so we're never skipped.
        identifier = "main" if "main" not in wavelink.Pool.nodes else f"main-{int(time.time())}"

        try:
            uri = f"https://{LAVALINK_HOST}" if LAVALINK_SECURE else f"http://{LAVALINK_HOST}:{LAVALINK_PORT}"
            node = wavelink.Node(
                identifier=identifier,
                uri=uri,
                password=LAVALINK_PASSWORD
            )
            await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)

            # Pool.connect can return before the node is READY, so wait for it (up to ~10s).
            for _ in range(20):
                if node.status is wavelink.NodeStatus.CONNECTED:
                    log.info("Lavalink node '%s' connected/reconnected.", identifier)
                    return
                await asyncio.sleep(0.5)
            log.warning("Lavalink node '%s' was created but did not reach CONNECTED in time.", identifier)
        except Exception:
            log.exception("Failed to connect Lavalink node")

    async def node_is_healthy(self) -> bool:
        """True only if a node is CONNECTED *and* the server still recognises our Lavalink session.

        A public node can restart or drop sessions while wavelink still reports CONNECTED; in that
        state voice joins fail even though everything looks fine.
        """
        try:
            node = wavelink.Pool.get_node()
        except wavelink.InvalidNodeException:
            return False
        if node.status is not wavelink.NodeStatus.CONNECTED:
            return False

        probe = getattr(node, "fetch_players", None)
        if probe is None:
            return True  # can't probe on this wavelink version; trust the status

        last_error = None
        for attempt in range(2):  # one quick retry so a single network blip doesn't trigger a reconnect
            try:
                # Lists this session's players; errors (e.g. 404) if the server forgot our session.
                await probe()
                return True
            except Exception as e:
                last_error = e
                if attempt == 0:
                    await asyncio.sleep(1.0)
        log.warning("Lavalink session check failed (%s: %s)", last_error.__class__.__name__, last_error)
        return False

    async def ensure_node(self):
        """Reconnects the node if it is missing, disconnected, or its session has gone stale."""
        if not await self.node_is_healthy():
            await self.reconnect_node()

    async def connect_player(self, voice_channel: discord.VoiceChannel) -> wavelink.Player:
        """Connect to voice. On a handshake timeout, clean up, refresh the node if needed, and retry once."""
        for attempt in (1, 2):
            try:
                player = await voice_channel.connect(cls=wavelink.Player, timeout=20.0)
                player.last_active = time.monotonic()
                return player
            except (wavelink.ChannelTimeoutException, asyncio.TimeoutError):
                vc = voice_channel.guild.voice_client
                if vc:
                    await vc.disconnect(force=True)
                if attempt == 2:
                    raise
                log.warning("Voice connect timed out in guild %s; checking the Lavalink node and retrying once...", voice_channel.guild.id)
                if not await self.node_is_healthy():
                    await self.reconnect_node()

    async def _skip_track(self, player: wavelink.Player) -> bool:
        """Skips the current track. If the current track is being looped, loop is turned off first,
        otherwise the queue would just hand the same track back. Returns True if loop was disabled."""
        loop_disabled = False
        if player.queue.mode == wavelink.QueueMode.loop:
            player.queue.mode = wavelink.QueueMode.normal
            loop_disabled = True
        await player.skip(force=True)
        return loop_disabled

    def cog_unload(self):
        self.check_inactivity.cancel()

    @tasks.loop(seconds=30.0)
    async def check_inactivity(self):
        """Disconnects the bot when the channel has no humans, or after IDLE_TIMEOUT_SECONDS of nothing playing."""
        now = time.monotonic()
        for guild in self.bot.guilds:
            player: wavelink.Player = guild.voice_client
            if not player or not player.channel:
                continue

            human_members = [m for m in player.channel.members if not m.bot]
            if len(human_members) == 0:
                await self._leave_voice(player, "💤 Left the voice channel because everyone left.")
                continue

            # A paused track still counts as playing (it is loaded).
            if player.playing:
                player.last_active = now
                continue

            last_active = getattr(player, "last_active", None)
            if last_active is None:
                player.last_active = now
            elif now - last_active >= IDLE_TIMEOUT_SECONDS:
                minutes = IDLE_TIMEOUT_SECONDS // 60
                await self._leave_voice(player, f"💤 Left the voice channel after {minutes} minutes of inactivity.")

    async def _leave_voice(self, player: wavelink.Player, message: str):
        player.queue.clear()
        await player.disconnect()
        await self._notify_home(player, message)

    async def robust_search(self, query: str) -> wavelink.Search | None:
        """Tries searching with different prefixes/formats as a fallback for unpredictable public nodes."""
        if query.startswith("http"):
            variants = [query]
        else:
            variants = [query, f"ytsearch:{query}", f"ytmsearch:{query}"]

        for variant in variants:
            try:
                tracks: wavelink.Search = await wavelink.Playable.search(variant)
                if tracks:
                    return tracks
            except Exception:
                continue
        return None

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        log.info("Connected to Lavalink node: %s", payload.node.identifier)

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: wavelink.WebsocketClosedEventPayload):
        """Diagnostic: shows why a voice websocket was closed (useful for voice handshake failures)."""
        log.warning("Voice websocket closed: code=%s reason=%r by_remote=%s", payload.code, payload.reason, payload.by_remote)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload):
        """Diagnostic: the node failed to load/stream a track."""
        title = getattr(payload.track, "title", "?")
        log.warning("Track exception in guild %s on '%s': %s", _guild_id(payload.player), title, payload.exception)

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload):
        """Diagnostic: the stream stalled mid-track."""
        title = getattr(payload.track, "title", "?")
        log.warning("Track stuck in guild %s on '%s' (threshold: %s ms)", _guild_id(payload.player), title, payload.threshold)

    async def _notify_home(self, player: wavelink.Player, content: Optional[str] = None, embed: Optional[discord.Embed] = None):
        home = getattr(player, "home", None)
        if not home:
            return
        try:
            await home.send(content=content, embed=embed)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload):
        """With AutoPlay on, wavelink starts tracks by itself, so announce them here."""
        player: wavelink.Player = payload.player
        if not player or player.autoplay is wavelink.AutoPlayMode.disabled:
            return
        if getattr(player, "silent_start", False):
            player.silent_start = False  # a command already announced this track
            return
        if player.queue.mode == wavelink.QueueMode.loop:
            return  # don't re-announce the same track on every loop

        track = payload.original or payload.track
        title = "🎶 Now Playing (Autoplay)" if track.recommended else "🎶 Now Playing"
        embed = discord.Embed(
            title=title,
            description=f"[{track.title}]({track.uri}) by **{track.author}**",
            color=0x5865F2
        )
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)
        await self._notify_home(player, embed=embed)

    async def _start_track(self, player: wavelink.Player, track: wavelink.Playable):
        """Starts a track from a command. The command posts its own Now Playing message,
        so the AutoPlay announcement is suppressed for this one."""
        if player.autoplay is not wavelink.AutoPlayMode.disabled:
            player.silent_start = True
        await player.play(track)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        """Handle next track, queue looping, failed streams, or queue completion, depending on WHY the track ended."""
        player: wavelink.Player = payload.player
        if not player:
            return
        player.last_active = time.monotonic()  # a track just ended; the idle timer starts from here

        # Lavalink reasons: finished, loadFailed, stopped (skip), replaced, cleanup.
        reason = str(getattr(payload, "reason", "") or "").lower()
        track = payload.track
        if reason != "finished":
            log.info("Track ended early in guild %s: '%s' (reason: %s)", _guild_id(player), getattr(track, "title", "?"), payload.reason)

        # 'replaced' = another track was started on top of it, 'cleanup' = the player was destroyed.
        # Neither means "move on to the next track" (and neither means the queue finished).
        if reason in ("replaced", "cleanup"):
            return

        failed = reason == "loadfailed"

        # With AutoPlay on, wavelink moves to the next track itself (your queue first, then recommendations),
        # loop modes included. Doing it here as well would skip tracks, so only report problems.
        if player.autoplay is not wavelink.AutoPlayMode.disabled:
            if failed:
                await self._notify_home(player, f"⚠️ Couldn't play **{track.title}**. Skipping it.")
            return

        key = getattr(track, "identifier", None) or getattr(track, "title", None)
        loop_note = ""

        try:
            if reason == "finished" and hasattr(player, "retried_tracks"):
                player.retried_tracks.discard(key)

            if failed:
                # The node couldn't stream the track. Retry it once, then give up and move on.
                retried = getattr(player, "retried_tracks", None)
                if retried is None:
                    retried = set()
                    player.retried_tracks = retried
                if key not in retried:
                    retried.add(key)
                    await self._notify_home(player, f"⚠️ Playback of **{track.title}** failed. Retrying once...")
                    await player.play(track)
                    return
                retried.discard(key)
                if player.queue.mode == wavelink.QueueMode.loop:
                    # Otherwise the queue would keep handing the same broken track back.
                    player.queue.mode = wavelink.QueueMode.normal
                    player.queue.loaded = None
                    loop_note = " Track loop was turned off."
                await self._notify_home(player, f"❌ Couldn't play **{track.title}**. The stream failed twice.{loop_note}")
            elif player.queue.mode == wavelink.QueueMode.loop and reason == "finished":
                await player.play(track)
                return

            try:
                # Non-blocking. In loop-queue mode this wraps back to the start (the history)
                # when the queue is empty; in normal mode an empty queue raises QueueEmpty.
                next_track = player.queue.get()
            except QueueEmpty:
                if not failed:
                    await self._notify_home(player, "⏹️ Queue has finished! No more tracks left to play.")
                return

            await player.play(next_track)

            embed = discord.Embed(
                title="🎶 Now Playing",
                description=f"[{next_track.title}]({next_track.uri}) by **{next_track.author}**",
                color=0x5865F2
            )
            if next_track.artwork:
                embed.set_thumbnail(url=next_track.artwork)
            await self._notify_home(player, embed=embed)
        except Exception as e:
            log.exception("Lavalink node error during track end handling in guild %s", _guild_id(player))
            if getattr(e, "status", None) == 404 or "404" in str(e):
                log.warning("Stale session detected (404). Reconnecting node...")
                await self.reconnect_node()
            await self._notify_home(player, "⚠️ The public Lavalink node session expired or hit an error. Attempting auto-reconnect.")

    def format_millis(self, millis: int) -> str:
        seconds = int((millis / 1000) % 60)
        minutes = int((millis / (1000 * 60)) % 60)
        hours = int((millis / (1000 * 60 * 60)) % 24)
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def parse_time_string(self, time_str: str) -> Optional[int]:
        time_str = time_str.strip()
        if time_str.isdigit():
            return int(time_str) * 1000

        parts = time_str.split(":")
        try:
            parts = [int(p) for p in parts]
            if len(parts) == 2:
                minutes, seconds = parts
                return (minutes * 60 + seconds) * 1000
            elif len(parts) == 3:
                hours, minutes, seconds = parts
                return (hours * 3600 + minutes * 60 + seconds) * 1000
        except ValueError:
            return None
        return None

    @staticmethod
    def _is_manager(member: discord.Member) -> bool:
        perms = member.guild_permissions
        return perms.manage_guild or perms.manage_channels or perms.administrator

    async def _deny_control(self, ctx: commands.Context, player: Optional[wavelink.Player]) -> bool:
        """Replies and returns True if this user may NOT control the player.
        You must be in the bot's voice channel, unless you are a manager."""
        if not player or not player.channel:
            return False  # the command's own "not connected" message handles this
        if self._is_manager(ctx.author):
            return False
        voice = ctx.author.voice
        if voice and voice.channel == player.channel:
            return False
        await ctx.reply(
            f"❌ You need to be in **{player.channel.name}** (my voice channel) to use this command.",
            mention_author=False,
        )
        return True

    def _other_channel_warning(self, player: wavelink.Player, voice_channel: discord.abc.Connectable) -> Optional[str]:
        """If the bot is busy in a DIFFERENT voice channel, returns a warning instead of moving it.
        If nobody is listening there, moving is harmless, so no warning is returned."""
        if not player.channel or player.channel == voice_channel:
            return None
        if not [m for m in player.channel.members if not m.bot]:
            return None
        state = "playing in" if player.playing else "connected to"
        return (
            f"🚫 I'm currently {state} **{player.channel.name}**, so I can't be moved. "
            "Join that channel to use me, or wait until I'm done."
        )

    def build_queued_embed(self, track: wavelink.Playable, position: int) -> discord.Embed:
        embed = discord.Embed(
            title="➕ Added to Queue",
            description=f"[{track.title}]({track.uri}) by **{track.author}**",
            color=0x5865F2
        )
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)
        embed.set_footer(text=f"Position in queue: {position}")
        return embed

    def build_queued_playlist_embed(self, playlist: wavelink.Playlist, queue_length: int) -> discord.Embed:
        embed = discord.Embed(
            title="➕ Added Playlist to Queue",
            description=f"**{playlist.name}** ({len(playlist.tracks)} tracks)",
            color=0x5865F2
        )
        artwork = getattr(playlist, "artwork", None)
        if artwork:
            embed.set_thumbnail(url=artwork)
        embed.set_footer(text=f"Tracks in queue: {queue_length}")
        return embed

    @staticmethod
    def _queue_line(idx: int, track: wavelink.Playable, budget: int) -> str:
        """One queue line, with the title shortened so a full page fits in an embed field (1024 characters)."""
        author = track.author[:25]

        def build(title: str) -> str:
            title = title.replace("[", "(").replace("]", ")")
            if track.uri:
                return f"`{idx}.` [{title}]({track.uri}) - **{author}**"
            return f"`{idx}.` {title} - **{author}**"

        title = track.title
        line = build(title)
        if len(line) > budget:
            cut = len(line) - budget + 1
            title = title[: max(5, len(title) - cut)] + "…"
            line = build(title)
        return line

    def build_queue_embed(self, player: wavelink.Player, page: int = 0) -> discord.Embed:
        embed = discord.Embed(title="🎵 Music Queue", color=0x5865F2)

        if player.current:
            embed.add_field(
                name="Now Playing",
                value=f"[{player.current.title}]({player.current.uri}) by **{player.current.author}**",
                inline=False
            )

        if not player.queue.is_empty:
            tracks = list(player.queue)
            pages = max(1, math.ceil(len(tracks) / QUEUE_PAGE_SIZE))
            page = max(0, min(page, pages - 1))
            start = page * QUEUE_PAGE_SIZE
            chunk = tracks[start:start + QUEUE_PAGE_SIZE]

            name = "Up Next" if pages == 1 else f"Up Next (page {page + 1}/{pages})"
            # Discord limits a field to 1024 characters, so a page of 10 is split over two fields of 5.
            for offset in range(0, len(chunk), 5):
                group = chunk[offset:offset + 5]
                budget = 1000 // len(group) - 1  # per line, so the field stays under 1024 characters
                lines = [
                    self._queue_line(start + offset + i + 1, track, budget)
                    for i, track in enumerate(group)
                ]
                embed.add_field(
                    name=name if offset == 0 else "\u200b",
                    value="\n".join(lines)[:1024],
                    inline=False,
                )

        mode_str = {
            wavelink.QueueMode.normal: "Off",
            wavelink.QueueMode.loop: "Track",
            wavelink.QueueMode.loop_all: "Queue"
        }.get(player.queue.mode, "Off")

        autoplay_str = "Off" if player.autoplay is wavelink.AutoPlayMode.disabled else "On"
        embed.set_footer(text=f"Loop Mode: {mode_str} | Autoplay: {autoplay_str} | Total Tracks in Queue: {len(player.queue)}")
        return embed

    def build_nowplaying_embed(self, player: wavelink.Player) -> discord.Embed:
        track = player.current
        if not track:
            return discord.Embed(
                title="🎶 Now Playing",
                description="Nothing is currently playing.",
                color=0x5865F2
            )

        position = player.position
        duration = track.length

        bar_size = 15
        progress = min(int((position / duration) * bar_size), bar_size) if duration > 0 else 0
        progress_bar = "─" * progress + "🔘" + "─" * (bar_size - progress)

        pos_str = self.format_millis(position)
        dur_str = self.format_millis(duration) if not track.is_stream else "LIVE"

        mode_str = {
            wavelink.QueueMode.normal: "Off",
            wavelink.QueueMode.loop: "Track",
            wavelink.QueueMode.loop_all: "Queue"
        }.get(player.queue.mode, "Off")

        embed = discord.Embed(
            title="🎶 Now Playing",
            description=f"[{track.title}]({track.uri})\nBy **{track.author}**\n\n`{pos_str}` {progress_bar} `{dur_str}`",
            color=0x5865F2
        )
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)

        autoplay_str = "Off" if player.autoplay is wavelink.AutoPlayMode.disabled else "On"
        embed.set_footer(text=f"Loop Mode: {mode_str} | Autoplay: {autoplay_str}")
        return embed

    @commands.is_owner()
    @commands.command(name="nodes", hidden=True)
    async def nodes_cmd(self, ctx: commands.Context):
        """Owner-only diagnostic: lists the Lavalink nodes currently in the pool."""
        lines = []
        for n in wavelink.Pool.nodes.values():
            try:
                await n.fetch_players()
                session = "session OK"
            except Exception as e:
                session = f"session check failed ({e.__class__.__name__})"
            lines.append(f"`{n.identifier}`: {n.status.name}, {len(n.players)} players, {session}")
        await ctx.reply("\n".join(lines) or "No nodes.", mention_author=False)

    @commands.hybrid_command(name="join", description="Connects the bot to your current voice channel")
    @commands.guild_only()
    async def join(self, ctx: commands.Context):
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.reply("❌ You must be connected to a voice channel to use this command.", mention_author=False)

        if ctx.interaction:
            await ctx.interaction.response.defer()
        else:
            await ctx.typing()

        voice_channel = ctx.author.voice.channel
        player: wavelink.Player = ctx.voice_client

        if player:
            if player.channel == voice_channel:
                return await ctx.reply(f"ℹ️ I am already connected to **{voice_channel.name}**!", mention_author=False)
            warning = self._other_channel_warning(player, voice_channel)
            if warning:
                return await ctx.reply(warning, mention_author=False)
            await player.move_to(voice_channel)
            player.home = ctx.channel
            return await ctx.reply(f"🚚 Moved to **{voice_channel.name}**!", mention_author=False)

        await self.ensure_node()
        try:
            player = await self.connect_player(voice_channel)
        except (wavelink.ChannelTimeoutException, wavelink.InvalidNodeException):
            return await ctx.reply(
                "❌ I couldn't finish connecting to voice. The Lavalink node never completed the handshake. Please try again in a bit.",
                mention_author=False,
            )

        player.home = ctx.channel
        await ctx.reply(f"🔌 Connected to **{voice_channel.name}**!", mention_author=False)

    @commands.hybrid_command(name="leave", description="Disconnects the bot from the voice channel and clears the queue")
    @commands.guild_only()
    async def leave(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ I am not connected to any voice channel.", mention_author=False)

        player.queue.clear()
        await player.disconnect()
        await ctx.reply("👋 Disconnected from the voice channel and cleared queue.", mention_author=False)

    @commands.hybrid_command(name="loop", description="Loop the current track (or choose off/queue) and show the controls")
    @commands.guild_only()
    @app_commands.describe(mode="Loop mode: track (default), queue, or off")
    async def loop(self, ctx: commands.Context, mode: Optional[Literal["off", "track", "queue"]] = None):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ The bot is not in a voice channel.", mention_author=False)

        # With no argument, loop the current track.
        mode = mode or "track"
        if mode == "track":
            player.queue.mode = wavelink.QueueMode.loop
            note = "🔂 Now looping the **current track**."
        elif mode == "queue":
            player.queue.mode = wavelink.QueueMode.loop_all
            note = "🔁 Now looping the **whole queue**."
        else:
            player.queue.mode = wavelink.QueueMode.normal
            note = "➡️ Loop is now **off**."

        # The view is created AFTER the mode is set, so the buttons show the right state.
        showing_queue = player.playing or not player.queue.is_empty
        view = MusicControlsView(self, player, ctx.author, queue_view=showing_queue)
        if showing_queue:
            embed = self.build_queue_embed(player)
            embed.description = note
        else:
            embed = discord.Embed(
                title="🔁 Loop Controls",
                description=f"{note}\n\nUse the buttons below to toggle loop mode or shuffle the queue.",
                color=0x5865F2
            )
        await ctx.reply(embed=embed, view=view, mention_author=False)

    @commands.hybrid_command(name="autoplay", aliases=["ap"], description="Keep music going with similar songs when the queue runs out")
    @commands.guild_only()
    @app_commands.describe(mode="on, off, or leave empty to toggle")
    async def autoplay(self, ctx: commands.Context, mode: Optional[Literal["on", "off"]] = None):
        """Turns AutoPlay on or off. Songs you queue always play first; recommendations fill in after them."""
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ The bot is not in a voice channel.", mention_author=False)

        currently_on = player.autoplay is not wavelink.AutoPlayMode.disabled
        turn_on = (mode == "on") if mode else not currently_on

        if turn_on:
            player.autoplay = wavelink.AutoPlayMode.enabled
            await ctx.reply(
                "♾️ Autoplay is **on**. When the queue runs out, I'll add similar songs. Songs you queue always play first.",
                mention_author=False,
            )
        else:
            player.autoplay = wavelink.AutoPlayMode.disabled
            await ctx.reply("⏹️ Autoplay is **off**.", mention_author=False)

    @commands.hybrid_command(name="queue", aliases=["q"], description="Shows the current song queue with interactive loop & shuffle buttons")
    @commands.guild_only()
    async def queue(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if not player or (not player.playing and player.queue.is_empty):
            return await ctx.reply("❌ The queue is currently empty.", mention_author=False)

        embed = self.build_queue_embed(player)
        view = MusicControlsView(self, player, ctx.author, queue_view=True)
        await ctx.reply(embed=embed, view=view, mention_author=False)

    @commands.hybrid_command(name="nowplaying", aliases=["np"], description="Shows details, progress, and controls for the currently playing track")
    @commands.guild_only()
    async def nowplaying(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if not player or not player.current:
            return await ctx.reply("❌ Nothing is currently playing.", mention_author=False)

        embed = self.build_nowplaying_embed(player)
        view = MusicControlsView(self, player, ctx.author)
        await ctx.reply(embed=embed, view=view, mention_author=False)

    @staticmethod
    def _clean_artist(author: str) -> str:
        """YouTube's auto-generated channels are named 'Artist - Topic'; VEVO channels 'ArtistVEVO'."""
        cleaned = re.sub(r"\s*-\s*Topic$", "", author, flags=re.I)
        cleaned = re.sub(r"\s*VEVO$", "", cleaned, flags=re.I)
        return cleaned.strip()

    @staticmethod
    def _clean_title(title: str, artist: str = "") -> str:
        """Strips the noise that makes lyric searches fail: (feat. ...), [Official Video], an 'Artist - ' prefix, etc."""
        cleaned = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", "", title)  # (...), [...], {...}
        cleaned = re.sub(r"\b(?:feat|ft|featuring)\b\.?.*$", "", cleaned, flags=re.I)  # trailing 'feat. X'
        if " - " in cleaned and artist:
            left, right = cleaned.split(" - ", 1)
            left = left.strip().lower()
            if left and (left in artist.lower() or artist.lower() in left):
                cleaned = right
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned.strip(" -–—|")

    async def _find_lyrics(self, session: aiohttp.ClientSession, attempts: list[dict]) -> Optional[list[dict]]:
        """Tries each LRCLIB search in turn and returns the first set of results that contains real lyrics."""
        for params in attempts:
            async with session.get(
                "https://lrclib.net/api/search",
                params=params,  # passing params URL-encodes them (&, #, ? in titles are safe)
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    continue
                data = await resp.json()
            if not isinstance(data, list):
                continue
            usable = [r for r in data if r.get("plainLyrics") or r.get("syncedLyrics")]
            if usable:
                return usable
        return None

    @commands.hybrid_command(name="lyrics", description="Fetches lyrics for the currently playing song or a search query")
    @commands.guild_only()
    @app_commands.describe(query="Optional specific song query to fetch lyrics for")
    async def lyrics(self, ctx: commands.Context, *, query: Optional[str] = None):
        player: wavelink.Player = ctx.voice_client
        
        # Build the searches to try, most precise first. Titles like
        # "Breeze Blows (feat. X & Y)" by "Jamie Paige - Topic" never match LRCLIB as-is.
        if query:
            search_term = query.strip()
            attempts = [{"q": search_term}]
            cleaned = self._clean_title(search_term)
            if cleaned and cleaned.lower() != search_term.lower():
                attempts.append({"q": cleaned})
        elif player and player.current:
            raw_title, raw_author = player.current.title, player.current.author
            artist = self._clean_artist(raw_author)
            title = self._clean_title(raw_title, artist)
            search_term = f"{title} {artist}".strip()
            attempts = [
                {"track_name": title, "artist_name": artist},
                {"track_name": title},
                {"q": search_term},
                {"q": f"{raw_title} {artist}".strip()},
            ]
        else:
            return await ctx.reply("❌ Nothing is currently playing! Please provide a song query (e.g., `.lyrics <song name>`).", mention_author=False)

        unique_attempts: list[dict] = []
        for attempt in attempts:
            if all(attempt.values()) and attempt not in unique_attempts:
                unique_attempts.append(attempt)

        await ctx.typing()

        try:
            async with aiohttp.ClientSession(headers={"User-Agent": f"CortDB-DiscordBot/{VERSION}"}) as session:
                results = await self._find_lyrics(session, unique_attempts)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return await ctx.reply("❌ Couldn't reach the lyrics service. Please try again in a bit.", mention_author=False)

        if not results:
            return await ctx.reply(f"❌ Could not find any lyrics for `{search_term}`.", mention_author=False)

        song_data = results[0]
        track_name = song_data.get("trackName", "Unknown Track")
        artist_name = song_data.get("artistName", "Unknown Artist")

        lyrics_text = song_data.get("plainLyrics")
        if not lyrics_text and song_data.get("syncedLyrics"):
            # Synced lyrics carry [mm:ss.xx] timestamps; strip them.
            lyrics_text = "\n".join(
                re.sub(r"^\[\d+:\d+(?:\.\d+)?\]\s*", "", line)
                for line in song_data["syncedLyrics"].splitlines()
            )

        if not lyrics_text:
            return await ctx.reply(f"❌ No lyrics content available for **{track_name}** by **{artist_name}**.", mention_author=False)

        header = f"**Artist:** {artist_name}\n\n"
        limit = 4096 - len(header) - 3  # embed descriptions max out at 4096 characters
        if len(lyrics_text) > limit:
            lyrics_text = lyrics_text[:limit] + "..."

        embed = discord.Embed(
            title=f"📜 Lyrics: {track_name}",
            description=f"{header}{lyrics_text}",
            color=0x5865F2
        )
        embed.set_footer(text="Powered by lrclib.net")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="search", description="Search for songs and pick one from an interactive dropdown menu")
    @commands.guild_only()
    @app_commands.describe(query="Song title or search keywords")
    async def search(self, ctx: commands.Context, *, query: str):
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.reply("❌ You must be connected to a voice channel to use this command.", mention_author=False)

        if ctx.interaction:
            await ctx.interaction.response.defer()
        else:
            await ctx.typing()

        existing: wavelink.Player = ctx.voice_client
        if existing:
            warning = self._other_channel_warning(existing, ctx.author.voice.channel)
            if warning:
                return await ctx.reply(warning, mention_author=False)

        await self.ensure_node()
        tracks = await self.robust_search(query)

        if not tracks:
            return await ctx.reply(f"❌ Could not find any tracks matching `{query}`.", mention_author=False)

        if isinstance(tracks, wavelink.Playlist):
            tracks = tracks.tracks

        results_list = []
        for idx, track in enumerate(tracks[:5], start=1):
            dur_str = self.format_millis(track.length) if not track.is_stream else "LIVE"
            results_list.append(f"`{idx}.` [{track.title}]({track.uri}) - **{track.author}** (`{dur_str}`)")

        embed = discord.Embed(
            title=f"🔎 Search Results for '{query}'",
            description="\n".join(results_list),
            color=0x5865F2,
        )
        embed.set_footer(text="Select a song from the dropdown menu below within 30 seconds.")

        view = SearchView(tracks[:5], ctx.author, self)
        msg = await ctx.reply(embed=embed, view=view, mention_author=False)
        view.message = msg

    @commands.hybrid_command(name="play", aliases=["p"], description="Plays a song, URL, or uploaded audio file")
    @commands.guild_only()
    @app_commands.describe(query="Song title, URL, or attach an audio file")
    async def play(self, ctx: commands.Context, *, query: Optional[str] = None):
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.reply("❌ You must be connected to a voice channel to use this command.", mention_author=False)

        if ctx.interaction:
            await ctx.interaction.response.defer()
        else:
            await ctx.typing()

        await self.ensure_node()

        voice_channel = ctx.author.voice.channel
        player: wavelink.Player = ctx.voice_client

        if not player:
            try:
                player = await self.connect_player(voice_channel)
            except (wavelink.ChannelTimeoutException, wavelink.InvalidNodeException):
                return await ctx.reply(
                    "❌ I couldn't finish connecting to voice. The Lavalink node never completed the handshake. Please try again in a bit.",
                    mention_author=False,
                )
            player.home = ctx.channel
        elif player.channel != voice_channel:
            warning = self._other_channel_warning(player, voice_channel)
            if warning:
                return await ctx.reply(warning, mention_author=False)
            await player.move_to(voice_channel)
            player.home = ctx.channel
        else:
            player.home = ctx.channel

        audio_url = None
        if ctx.message and ctx.message.attachments:
            attachment = ctx.message.attachments[0]
            if attachment.filename.lower().endswith(('.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac')):
                audio_url = attachment.url

        if not audio_url:
            if not query:
                return await ctx.reply("❌ Please provide a search query, URL, or upload an audio file!", mention_author=False)
            audio_url = query

        tracks = await self.robust_search(audio_url)

        if not tracks:
            return await ctx.reply(f"❌ Could not find or load tracks for `{query or 'uploaded file'}`.", mention_author=False)

        try:
            if isinstance(tracks, wavelink.Playlist):
                added_count = len(tracks.tracks)
                await player.queue.put_wait(tracks)
                
                if not player.playing:
                    await self._start_track(player, player.queue.get())
                    await ctx.reply(
                        f"🎵 Started playing playlist **{tracks.name}** ({added_count} tracks)!",
                        view=StartControlsView(player),
                        mention_author=False,
                    )
                else:
                    await ctx.reply(embed=self.build_queued_playlist_embed(tracks, len(player.queue)), mention_author=False)
            else:
                track = tracks[0]
                if not player.playing:
                    await self._start_track(player, track)
                    embed = discord.Embed(
                        title="🎶 Now Playing",
                        description=f"[{track.title}]({track.uri}) by **{track.author}**",
                        color=0x5865F2
                    )
                    if track.artwork:
                        embed.set_thumbnail(url=track.artwork)
                    await ctx.reply(embed=embed, view=StartControlsView(player), mention_author=False)
                else:
                    await player.queue.put_wait(track)
                    await ctx.reply(embed=self.build_queued_embed(track, len(player.queue)), mention_author=False)
        except Exception as e:
            if getattr(e, "status", None) == 404 or "404" in str(e):
                await self.reconnect_node()
                await ctx.reply("⚠️ Lavalink session was dead (404). Node reconnected—please run your `.play` command again.", mention_author=False)
            else:
                raise e

    @play.autocomplete("query")
    async def play_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """Search suggestions while typing /music play. Slash commands only; prefix commands can't do this."""
        current = current.strip()
        if len(current) < AUTOCOMPLETE_MIN_CHARS or current.lower().startswith("http"):
            return []

        key = current.lower()
        now = time.monotonic()

        cached = self._ac_cache.get(key)
        if cached and now - cached[0] < AUTOCOMPLETE_CACHE_TTL:
            return [app_commands.Choice(name=name, value=value) for name, value in cached[1]]

        # Debounce: Discord fires this on every keystroke. If the user typed more while we waited,
        # a newer request supersedes this one, so skip the search.
        user_id = interaction.user.id
        token = self._ac_tokens.get(user_id, 0) + 1
        self._ac_tokens[user_id] = token
        await asyncio.sleep(AUTOCOMPLETE_DEBOUNCE)
        if self._ac_tokens.get(user_id) != token:
            return []

        try:
            result = await asyncio.wait_for(wavelink.Playable.search(current), timeout=AUTOCOMPLETE_TIMEOUT)
        except Exception:
            return []  # timed out or the node had a problem: show nothing rather than an error

        tracks = result.tracks if isinstance(result, wavelink.Playlist) else result
        entries: list[tuple[str, str]] = []
        for track in list(tracks)[:10]:
            duration = "LIVE" if track.is_stream else self.format_millis(track.length)
            name = f"{track.author} - {track.title} - {duration}"[:100]
            # The value is what /music play receives; the URL loads exactly this track.
            value = track.uri if track.uri and len(track.uri) <= 100 else f"{track.title} {track.author}"[:100]
            entries.append((name, value))

        if entries:
            if len(self._ac_cache) >= AUTOCOMPLETE_CACHE_SIZE:
                oldest = min(self._ac_cache, key=lambda k: self._ac_cache[k][0])
                del self._ac_cache[oldest]
            self._ac_cache[key] = (now, entries)

        return [app_commands.Choice(name=name, value=value) for name, value in entries]

    @commands.hybrid_command(name="skip", aliases=["s"], description="Skips the currently playing song (Vote-skip if > 5 members)")
    @commands.guild_only()
    async def skip(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or not player.playing:
            return await ctx.reply("❌ There is no music currently playing.", mention_author=False)

        perms = ctx.author.guild_permissions
        is_mod = perms.manage_guild or perms.manage_channels or perms.administrator

        human_members = [m for m in player.channel.members if not m.bot]

        if len(human_members) <= 5 or is_mod:
            if hasattr(player, "skip_votes"):
                player.skip_votes.clear()
            loop_disabled = await self._skip_track(player)
            note = " Track loop was turned off." if loop_disabled else ""
            await ctx.reply(f"⏭️ Skipped current track!{note}", mention_author=False)
            return

        if not hasattr(player, "skip_votes"):
            player.skip_votes = set()

        if ctx.author.id in player.skip_votes:
            return await ctx.reply("❌ You have already voted to skip this track!", mention_author=False, ephemeral=True)

        player.skip_votes.add(ctx.author.id)
        required_votes = max(2, len(human_members) // 2 + 1)
        current_votes = len(player.skip_votes)

        if current_votes >= required_votes:
            player.skip_votes.clear()
            loop_disabled = await self._skip_track(player)
            note = " Track loop was turned off." if loop_disabled else ""
            msg = await ctx.reply(f"⏭️ Vote-skip passed ({current_votes}/{required_votes} votes)! Skipped current track.{note}", mention_author=False)
            try:
                await msg.add_reaction("✅")
            except discord.HTTPException:
                pass
        else:
            msg = await ctx.reply(f"⏭️ **{ctx.author.display_name}** voted to skip (`{current_votes}/{required_votes}` votes needed).", mention_author=False)
            try:
                await msg.add_reaction("⏭️")
            except discord.HTTPException:
                pass

    @commands.hybrid_command(name="pause", description="Pauses the current track")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or not player.playing:
            return await ctx.reply("❌ Nothing is playing right now.", mention_author=False)

        await player.pause(True)
        await ctx.reply("⏸️ Paused audio playback.", mention_author=False)

    @commands.hybrid_command(name="resume", description="Resumes paused track")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or not player.paused:
            return await ctx.reply("❌ Music is not currently paused.", mention_author=False)

        await player.pause(False)
        await ctx.reply("▶️ Resumed audio playback.", mention_author=False)

    @commands.hybrid_command(name="stop", description="Stops music and disconnects the bot from voice")
    @commands.guild_only()
    async def stop(self, ctx: commands.Context):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        else:
            await ctx.typing()

        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ The bot is not in a voice channel.", mention_author=False)

        player.queue.clear()
        await player.disconnect()
        await ctx.reply("⏹️ Stopped playback and left the voice channel.", mention_author=False)
        
    @commands.hybrid_command(name="remove", aliases=["rm"], description="Remove a specific track from the queue by position")
    @commands.guild_only()
    @app_commands.describe(index="The 1-based index position of the track in the queue")
    async def remove(self, ctx: commands.Context, index: int):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or player.queue.is_empty:
            return await ctx.reply("❌ The queue is empty.", mention_author=False)

        if index < 1 or index > len(player.queue):
            return await ctx.reply(f"❌ Invalid index! Please enter a number between 1 and {len(player.queue)}.", mention_author=False)

        removed_track = player.queue[index - 1]
        del player.queue[index - 1]

        await ctx.reply(f"🗑️ Removed **[{removed_track.title}]({removed_track.uri})** from the queue.", mention_author=False)

    @commands.hybrid_command(name="shuffle", description="Shuffles the song queue")
    @commands.guild_only()
    async def shuffle(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or player.queue.is_empty:
            return await ctx.reply("❌ The queue is empty.", mention_author=False)

        player.queue.shuffle()
        embed = self.build_queue_embed(player)
        embed.description = f"🔀 Shuffled the **{len(player.queue)}** upcoming tracks."
        view = MusicControlsView(self, player, ctx.author, queue_view=True)
        await ctx.reply(embed=embed, view=view, mention_author=False)

    @commands.hybrid_command(name="clear", description="Clears all songs from the queue")
    @commands.guild_only()
    async def clear(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or player.queue.is_empty:
            return await ctx.reply("❌ Queue is already empty.", mention_author=False)

        player.queue.clear()
        await ctx.reply("🧹 Cleared all tracks from the queue.", mention_author=False)

    @commands.hybrid_command(name="volume", aliases=["vol"], description="Set or check player volume (1 to 100)")
    @commands.guild_only()
    @app_commands.describe(volume="Volume level from 1 to 100")
    async def volume(self, ctx: commands.Context, volume: Optional[int] = None):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        else:
            await ctx.typing()

        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ The bot is not in a voice channel.", mention_author=False)

        if volume is None:
            return await ctx.reply(f"🔊 Current volume is set to **{player.volume}%**.", mention_author=False)

        if volume < 1 or volume > 100:
            return await ctx.reply("❌ Volume must be set between 1 and 100.", mention_author=False)

        await player.set_volume(volume)
        await ctx.reply(f"🔊 Volume set to **{volume}%**.", mention_author=False)

    @commands.hybrid_command(name="seek", description="Skips to the specified timestamp in the currently playing track format: M:S or H:M:S")
    @commands.guild_only()
    @app_commands.describe(time="Timestamp to seek to (e.g., 1:30, 2:15:00, or 90)")
    async def seek(self, ctx: commands.Context, *, time: str):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or not player.current:
            return await ctx.reply("❌ Nothing is currently playing.", mention_author=False)

        millis = self.parse_time_string(time)
        if millis is None:
            return await ctx.reply("❌ Invalid format! Please use `SS`, `MM:SS`, or `HH:MM:SS` (e.g., `1:30`).", mention_author=False)

        if millis < 0 or millis > player.current.length:
            return await ctx.reply(f"❌ Position out of range! Track length is `{self.format_millis(player.current.length)}`.", mention_author=False)

        await player.seek(millis)
        await ctx.reply(f"⏩ Seeked to **{self.format_millis(millis)}**.", mention_author=False)

    @commands.hybrid_command(name="replay", description="Replay the currently playing song from the start")
    @commands.guild_only()
    async def replay(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or not player.current:
            return await ctx.reply("❌ Nothing is currently playing.", mention_author=False)

        await player.seek(0)
        await ctx.reply("🔄 Replaying current track from the beginning.", mention_author=False)

    @commands.hybrid_command(name="previous", aliases=["prev", "back"], description="Go back to the previous track")
    @commands.guild_only()
    async def previous(self, ctx: commands.Context):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player:
            return await ctx.reply("❌ The bot is not in a voice channel.", mention_author=False)

        history = player.queue.history
        items = list(history) if history is not None else []
        current = player.current
        # The playing track normally sits at the end of the history; what we want is what played BEFORE it.
        current_in_history = bool(current and items and items[-1] == current)
        candidates = items[:-1] if current_in_history else items
        if not candidates:
            return await ctx.reply("❌ There's no previous track to go back to.", mention_author=False)
        previous_track = candidates[-1]

        # Both re-enter the history when played again, so take them out now to avoid duplicates.
        if current_in_history:
            del history[-1]
        del history[-1]
        # The track we're leaving plays again right after the previous one.
        if current is not None:
            player.queue.put_at(0, current)

        await self._start_track(player, previous_track)

        embed = discord.Embed(
            title="⏮️ Previous Track",
            description=f"[{previous_track.title}]({previous_track.uri}) by **{previous_track.author}**",
            color=0x5865F2
        )
        if previous_track.artwork:
            embed.set_thumbnail(url=previous_track.artwork)
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="move", aliases=["mv"], description="Move a track to a different position in the queue")
    @commands.guild_only()
    @app_commands.describe(
        from_position="The track's current position in the queue",
        to_position="The position to move it to",
    )
    async def move(self, ctx: commands.Context, from_position: int, to_position: int):
        player: wavelink.Player = ctx.voice_client
        if await self._deny_control(ctx, player):
            return
        if not player or player.queue.is_empty:
            return await ctx.reply("❌ The queue is empty.", mention_author=False)

        size = len(player.queue)
        if not (1 <= from_position <= size) or not (1 <= to_position <= size):
            return await ctx.reply(f"❌ Positions must be between 1 and {size}.", mention_author=False)
        if from_position == to_position:
            return await ctx.reply("ℹ️ That track is already in that position.", mention_author=False)

        track = player.queue[from_position - 1]
        del player.queue[from_position - 1]
        player.queue.put_at(to_position - 1, track)

        await ctx.reply(
            f"↕️ Moved **{track.title}** from position **{from_position}** to **{to_position}**.",
            mention_author=False,
        )

    # Prefix-only compatibility: `.m <command>` (or `.music <command>`) behaves exactly like `.<command>`.
    @commands.command(name="m", aliases=["music"], hidden=True)
    @commands.guild_only()
    async def music_prefix(self, ctx: commands.Context, name: Optional[str] = None, *, rest: str = ""):
        if not name:
            return await ctx.reply(
                "ℹ️ Music commands don't need `.m` anymore: just use `.play`, `.skip`, `.queue` and so on. "
                "(`.m play` still works.) See `.help music`.",
                mention_author=False,
            )

        target = self.bot.get_command(name.lower())
        if target is None or target.cog is not self or target.name == "m":
            return await ctx.reply(f"❌ `{name}` isn't a music command. See `.help music`.", mention_author=False)

        # Re-run the message as if it had been typed without the `.m`, so argument parsing,
        # permission checks and error handling all behave exactly like the normal command.
        message = ctx.message
        original_content = message.content
        message.content = f"{ctx.prefix}{name}{' ' + rest if rest else ''}"
        try:
            await self.bot.process_commands(message)
        finally:
            message.content = original_content

async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
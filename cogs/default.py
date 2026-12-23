from __future__ import annotations

import logging
import math
import re
import sys
import psutil
import discord
from discord import app_commands
from discord.ext import commands

from datetime import datetime, timezone, timedelta
from typing import Optional
from typing import TYPE_CHECKING

from config import VERSION, PREFIX

log = logging.getLogger("CSGDiscordBot")

# This setting only controls the prefix version (.hecho / .echo hidden)
HIDDEN_ECHO_REQUIRES_MANAGE_MESSAGES = False
HELP_PAGE_SIZE = 10
MESSAGE_LINK_RE = re.compile(r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)")

if TYPE_CHECKING:
    from bot import CSGDiscordBot


def visible_commands(command_list) -> list:
    """Flattens commands into what help should list: non-hidden commands, with group subcommands expanded.
    A hybrid group with its own usable command (like /echo) is listed too."""
    result = []
    for cmd in command_list:
        if cmd.hidden:
            continue
        if isinstance(cmd, commands.Group):
            if getattr(cmd, "fallback", None):
                result.append(cmd)
            for sub in cmd.commands:
                if sub.hidden:
                    continue
                if isinstance(sub, commands.Group):
                    if getattr(sub, "fallback", None):
                        result.append(sub)
                    result.extend(subsub for subsub in sub.commands if not subsub.hidden)
                else:
                    result.append(sub)
        else:
            result.append(cmd)
    return result


def get_cog_command_count(cog) -> int:
    """Counts the commands help lists for a cog (hidden ones excluded, subcommands expanded)."""
    return len(visible_commands(cog.get_commands()))


def add_command_fields(embed: discord.Embed, cmds: list, prefix: str):
    """Adds one field per command. Discord allows at most 25 fields per embed, so longer lists are cut with a note."""
    limit = 25
    shown = cmds if len(cmds) <= limit else cmds[: limit - 1]
    for cmd in shown:
        desc = cmd.short_doc or cmd.description or "No description provided."
        embed.add_field(
            name=f"{prefix}{cmd.qualified_name} {cmd.signature}".strip()[:256],
            value=desc[:1024],
            inline=False,
        )
    if len(cmds) > len(shown):
        embed.add_field(
            name="…",
            value=f"and {len(cmds) - len(shown)} more. Use `{prefix}help <command>` for details.",
            inline=False,
        )


def build_category_embed(bot, category: str, page: int, prefix: str):
    """Builds one page of a category's command list. `category` is a cog name or 'General'.
    Returns (embed, page, total_pages), or (None, 0, 1) if the category doesn't exist."""
    if category == "General":
        cmds = visible_commands(c for c in bot.commands if c.cog is None)
        title = "General Commands"
        description = f"Current Prefix: `{prefix}`"
        label = "General"
    else:
        cog = bot.get_cog(category)
        if not cog:
            return None, 0, 1
        cmds = visible_commands(cog.get_commands())
        title = f"{cog.qualified_name} Commands"
        description = f"Current Prefix: `{prefix}`\n{cog.description or 'No category description provided.'}"
        label = cog.qualified_name

    pages = max(1, math.ceil(len(cmds) / HELP_PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    embed = discord.Embed(title=title, description=description, color=0x5865F2)
    add_command_fields(embed, cmds[page * HELP_PAGE_SIZE:(page + 1) * HELP_PAGE_SIZE], prefix)

    footer = f"v{VERSION} | Total commands for {label} category: {len(cmds)}"
    if pages > 1:
        footer += f" | Page {page + 1}/{pages}"
    embed.set_footer(text=footer)
    return embed, page, pages


def parse_help_state(message) -> tuple:
    """Reads (category, page) back from a help message's embed, so paging needs no stored state
    (which is what lets old help messages keep working after a restart). category None = main overview."""
    if not message or not message.embeds:
        return None, 0
    embed = message.embeds[0]
    title = embed.title or ""
    category = title[: -len(" Commands")] if title.endswith(" Commands") else None
    footer = embed.footer.text if embed.footer and embed.footer.text else ""
    match = re.search(r"Page (\d+)/(\d+)", footer)
    page = int(match.group(1)) - 1 if match else 0
    return category, page


class HelpSelect(discord.ui.Select):
    def __init__(self, bot: CSGDiscordBot, prefix: str, os_label: str):
        self.bot = bot
        self.prefix = prefix
        self.os_label = os_label

        options = [
            discord.SelectOption(
                label="Main Overview",
                description="Return to the main help menu overview",
                value="main"
            )
        ]

        # Populate options for each cog category
        for cog_name in sorted(bot.cogs.keys()):
            cog = bot.get_cog(cog_name)
            if not cog:
                continue
            if get_cog_command_count(cog) > 0:
                # Use cog docstring/description if set, fallback otherwise
                desc = (cog.description or f"View commands under {cog_name}").strip()
                if len(desc) > 100:
                    desc = desc[:97] + "..."

                options.append(
                    discord.SelectOption(
                        label=f"{cog_name} Commands",
                        description=desc,
                        value=cog_name
                    )
                )

        # Check for uncategorized/general commands
        uncategorized = visible_commands(c for c in self.bot.commands if c.cog is None)
        if uncategorized:
            options.append(
                discord.SelectOption(
                    label="General Commands",
                    description="General uncategorized commands",
                    value="General"
                )
            )

        super().__init__(
            # A fixed custom_id lets the menu keep working on old help messages after a restart.
            custom_id="help_category_select",
            placeholder="Select a command category...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        selected = self.values[0]
        await self.view.show(interaction, None if selected == "main" else selected, 0)


class HelpView(discord.ui.View):
    def __init__(
        self,
        bot: CSGDiscordBot,
        prefix: str,
        os_label: str,
        author: Optional[discord.abc.User],
        page: int = 0,
        pages: int = 1,
        keep_nav: bool = False,
    ):
        super().__init__(timeout=None)  # No timeout as requested
        self.bot = bot
        self.prefix = prefix
        self.os_label = os_label
        self.author = author  # None for the restart-proof copy registered in Default.cog_load
        self.message: discord.Message | None = None
        self.add_item(HelpSelect(bot, prefix, os_label))

        # Previous/Next only exist when the category has more than one page.
        # (keep_nav is for the restart-proof copy, which must know about every button.)
        self.prev_btn.disabled = page <= 0
        self.next_btn.disabled = page >= pages - 1
        if pages <= 1 and not keep_nav:
            self.remove_item(self.prev_btn)
            self.remove_item(self.next_btn)

    @discord.ui.button(label="◀ Previous", style=discord.ButtonStyle.secondary, row=1, custom_id="help_prev")
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, -1)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, row=1, custom_id="help_next")
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, 1)

    async def _turn_page(self, interaction: discord.Interaction, delta: int):
        await interaction.response.defer()
        category, page = parse_help_state(interaction.message)
        if category is None:
            return
        await self.show(interaction, category, page + delta)

    async def show(self, interaction: discord.Interaction, category: Optional[str], page: int = 0):
        """Edits the help message to show the main overview (category None) or one page of a category."""
        if category is None:
            embed, page, pages = self.build_main_embed(), 0, 1
        else:
            embed, page, pages = build_category_embed(self.bot, category, page, self.prefix)
            if embed is None:
                return
        # A fresh view each time, so the Previous/Next buttons match the page being shown.
        view = HelpView(self.bot, self.prefix, self.os_label, self.author, page=page, pages=pages)
        await interaction.followup.edit_message(interaction.message.id, embed=embed, view=view)

    def build_main_embed(self) -> discord.Embed:
        """Constructs the unified main overview embed with clean category lists."""
        embed = discord.Embed(
            title="CortDB Command Help",
            description=(
                f"Commands start with `/` or `{self.prefix}` and the prefix can only be changed by the bot host.\n"
                f"This bot is currently hosted on `{self.os_label}`."
            ),
            color=0x5865F2,
        )

        categories_summary = []
        total = 0
        for cog_name in sorted(self.bot.cogs.keys()):
            cog = self.bot.get_cog(cog_name)
            if not cog:
                continue
            count = get_cog_command_count(cog)
            if count > 0:
                categories_summary.append(f"• **{cog_name}**: `{count} commands`")
                total += count

        uncategorized = visible_commands(c for c in self.bot.commands if c.cog is None)
        if uncategorized:
            categories_summary.append(f"• **General**: `{len(uncategorized)} commands`")
            total += len(uncategorized)

        if categories_summary:
            embed.add_field(
                name="Available Categories",
                value="\n".join(categories_summary),
                inline=False,
            )

        embed.set_footer(
            text=f"Select a category from the dropdown menu below to view specific commands.\nv{VERSION} | Total Commands: {total}"
        )
        return embed

    async def _requester_id(self, interaction: discord.Interaction) -> Optional[int]:
        """Works out who asked for this help message, for messages that predate a restart."""
        message = interaction.message
        if message is None:
            return None
        try:
            meta = getattr(message, "interaction_metadata", None)  # slash command
            if meta is not None and getattr(meta, "user", None) is not None:
                return meta.user.id
            ref = message.reference  # prefix command: the reply points at the command message
            if ref and ref.message_id:
                original = ref.resolved if isinstance(ref.resolved, discord.Message) else await interaction.channel.fetch_message(ref.message_id)
                return original.author.id
        except Exception:
            pass
        return None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        requester_id = self.author.id if self.author else await self._requester_id(interaction)
        # If we can't tell who asked (e.g. the command message was deleted), allow it.
        if requester_id is None or interaction.user.id == requester_id:
            return True
        await interaction.response.send_message("❌ Only the person who requested help can use this menu.", ephemeral=True)
        return False


class Default(commands.Cog):
    """General bot utility commands."""

    def __init__(self, bot: CSGDiscordBot):
        self.bot = bot

    async def cog_load(self):
        # Registers the help menu so dropdowns on help messages sent before a restart keep working.
        self.bot.add_view(HelpView(self.bot, PREFIX, self.get_os_label(), None, keep_nav=True))

    def get_os_label(self) -> str:
        """Returns a clean string representation of the current host operating system."""
        platform_map = {
            "win32": "Windows",
            "linux": "Linux",
            "darwin": "macOS",
        }
        return platform_map.get(sys.platform, sys.platform.title())

    @commands.hybrid_command(
        name="help",
        description="Shows help information for commands and categories",
    )
    @app_commands.describe(
        query="The specific command or category you want help for"
    )
    async def help(self, ctx: commands.Context, *, query: Optional[str] = None):
        """Shows help information for commands and categories."""
        prefix = PREFIX
        os_label = self.get_os_label()

        if query:
            query = query.strip()
            cog = self.bot.get_cog(query) or self.bot.get_cog(query.title())
            if cog:
                embed, page, pages = build_category_embed(self.bot, cog.qualified_name, 0, prefix)
                view = HelpView(self.bot, prefix, os_label, ctx.author, page=page, pages=pages)
                msg = await ctx.reply(embed=embed, view=view, mention_author=False)
                view.message = msg
                return

            cmd = self.bot.get_command(query)
            if cmd:
                desc = cmd.help or cmd.short_doc or cmd.description or "No description provided."
                embed = discord.Embed(
                    title=f"Command: {prefix}{cmd.qualified_name}",
                    description=desc,
                    color=0x5865F2,
                )
                embed.add_field(
                    name="Current Prefix",
                    value=f"`{prefix}`",
                    inline=True,
                )
                embed.add_field(
                    name="Usage",
                    value=f"`{prefix}{cmd.qualified_name} {cmd.signature}`".strip(),
                    inline=True,
                )

                if cmd.aliases:
                    embed.add_field(
                        name="Aliases",
                        value=", ".join([f"`{a}`" for a in cmd.aliases]),
                        inline=False,
                    )

                embed.set_footer(text=f"v{VERSION}")
                return await ctx.reply(embed=embed, mention_author=False)

            embed = discord.Embed(
                title="❌ Help Error",
                description=f"No command or category named `{query}` was found.",
                color=0xED4245,
            )
            return await ctx.reply(embed=embed, mention_author=False)

        # Initial .help call matches Main Overview embed precisely
        view = HelpView(self.bot, prefix, os_label, ctx.author)
        embed = view.build_main_embed()
        msg = await ctx.reply(embed=embed, view=view, mention_author=False)
        view.message = msg

    @commands.hybrid_command(description="Show bot and host system uptime")
    async def uptime(self, ctx: commands.Context):
        bot_uptime_delta = discord.utils.utcnow() - self.bot.start_time
        bot_human_uptime = self.bot.humanize_timedelta(timedelta=bot_uptime_delta)
        
        bot_start_ts = int(self.bot.start_time.timestamp())
        host_boot_ts = int(psutil.boot_time())
        host_boot_dt = datetime.fromtimestamp(host_boot_ts, tz=timezone.utc)
        host_uptime_delta = discord.utils.utcnow() - host_boot_dt
        host_human_uptime = self.bot.humanize_timedelta(timedelta=host_uptime_delta)

        embed = discord.Embed(
            title="System & Bot Uptime",
            color=0x5865F2,
        )
        
        embed.add_field(
            name="Bot Uptime",
            value=(
                f"**Duration:** {bot_human_uptime}\n"
                f"**Started:** <t:{bot_start_ts}:f> (<t:{bot_start_ts}:R>)"
            ),
            inline=False,
        )
        
        embed.add_field(
            name=f"Host System Uptime ({self.get_os_label()})",
            value=(
                f"**Duration:** {host_human_uptime}\n"
                f"**Booted:** <t:{host_boot_ts}:f> (<t:{host_boot_ts}:R>)"
            ),
            inline=False,
        )
        
        embed.set_footer(text=f"v{VERSION} | Requested by {ctx.author.name}")
        await ctx.reply(embed=embed, mention_author=False)

    # ---------------------------------------------------------
    # ECHO COMMAND GROUP (/echo ...)
    # ---------------------------------------------------------
    async def _resolve_reply_target(self, ctx: commands.Context, text: str):
        """Turns a message link (or a message ID in this channel) into a message the invoker may reply to.
        Returns (message, None) on success or (None, error text)."""
        text = text.strip()
        match = MESSAGE_LINK_RE.search(text)
        if match:
            guild_part, channel_id, message_id = match.groups()
            if guild_part != str(ctx.guild.id):
                return None, "❌ That message is in a different server."
            channel_id, message_id = int(channel_id), int(message_id)
        elif text.isdigit():
            channel_id, message_id = ctx.channel.id, int(text)
        else:
            return None, "❌ I couldn't read that. Right-click the message, choose Copy Message Link, and paste it here."

        channel = ctx.guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await ctx.guild.fetch_channel(channel_id)
            except discord.HTTPException:
                return None, "❌ I can't find or see that channel."
        if not isinstance(channel, discord.abc.Messageable):
            return None, "❌ I can't reply to messages in that kind of channel."

        # A reply is posted in THAT message's channel, so both you and I must be allowed to read and post there.
        is_thread = isinstance(channel, discord.Thread)
        for who, label in ((ctx.author, "You don't"), (ctx.guild.me, "I don't")):
            perms = channel.permissions_for(who)
            can_send = perms.send_messages_in_threads if is_thread else perms.send_messages
            if not (perms.view_channel and perms.read_message_history and can_send):
                return None, f"❌ {label} have permission to read and send messages in that channel."

        try:
            return await channel.fetch_message(message_id), None
        except discord.NotFound:
            return None, "❌ I couldn't find that message. Was it deleted?"
        except discord.HTTPException:
            return None, "❌ I couldn't load that message."

    @commands.hybrid_group(name="echo", description="Make me say something", fallback="say")
    @app_commands.describe(message="The message you want me to say")
    async def echo_group(self, ctx: commands.Context, *, message: Optional[str] = None):
        """Standard echo command when calling /echo or .echo directly."""
        if ctx.invoked_subcommand is None:
            if message:
                await ctx.send(message)
            else:
                await ctx.send("ℹ️ Usage: `/echo <message>`, `/echo embed <message>`, or `/echo hidden <message>`.")

    @echo_group.command(name="hidden", description="Echoes back your message and deletes your command invocation message")
    @commands.guild_only()
    @app_commands.describe(
        message="The message you want me to say secretly",
        reply_to="Optional: a message link (Copy Message Link) to reply to that message",
    )
    async def echo_hidden(self, ctx: commands.Context, *, message: str, reply_to: Optional[str] = None):
        """Sends your message and removes the command trigger. With a message link, the Bot replies to that message."""

        # The slash version always needs Manage Messages. The prefix version needs it too,
        # unless HIDDEN_ECHO_REQUIRES_MANAGE_MESSAGES is turned off.
        needs_permission = bool(ctx.interaction) or HIDDEN_ECHO_REQUIRES_MANAGE_MESSAGES
        if needs_permission and not ctx.author.guild_permissions.manage_messages:
            kwargs = {"ephemeral": True} if ctx.interaction else {}
            return await ctx.reply(
                "❌ You need the `Manage Messages` permission to use hidden echo.",
                mention_author=False,
                **kwargs,
            )

        # Slash commands must be answered within 3 seconds, and resolving a message link can take a moment.
        if ctx.interaction:
            await ctx.interaction.response.defer(ephemeral=True)

        target = None
        if reply_to:
            target, problem = await self._resolve_reply_target(ctx, reply_to)
            if problem:
                kwargs = {"ephemeral": True} if ctx.interaction else {}
                return await ctx.reply(problem, mention_author=False, **kwargs)

        if not ctx.interaction:
            # Standard prefix command (.hecho / .echo hidden): remove the command message
            try:
                await ctx.message.delete()
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass

        try:
            if target:
                await target.reply(message, mention_author=False)
            else:
                await ctx.channel.send(message)
        except discord.HTTPException:
            failure = "❌ I couldn't send that message. Check that I can send messages in that channel."
            if ctx.interaction:
                return await ctx.interaction.followup.send(failure, ephemeral=True)
            return await ctx.send(failure)

        if ctx.interaction:
            # Acknowledge privately for the moderator
            await ctx.interaction.followup.send(
                "✅ Replied to that message." if target else "✅ Message sent.", ephemeral=True
            )

        # Same style as the moderation commands: goes to the console and discord.log.
        reply_note = f" (replying to message {target.id} in #{getattr(target.channel, 'name', target.channel.id)})" if target else ""
        log.info(
            "[ECHO HIDDEN] %s (%d) in #%s of %s%s: %r",
            ctx.author,
            ctx.author.id,
            getattr(ctx.channel, "name", ctx.channel.id),
            ctx.guild.name,
            reply_note,
            message,
        )

        from cogs.guild import load_settings
        settings = load_settings()
        log_channel_id = settings.get(str(ctx.guild.id))
        if log_channel_id:
            log_channel = self.bot.get_channel(log_channel_id)
            if log_channel:
                embed = discord.Embed(
                    title="Hidden Echo Used",
                    description=f"**Content:**\n{message}",
                    color=0x5865F2,
                    timestamp=discord.utils.utcnow()
                )
                embed.add_field(name="User", value=f"{ctx.author} (`{ctx.author.id}`)", inline=True)
                embed.add_field(name="Channel", value=ctx.channel.mention, inline=True)
                if target:
                    embed.add_field(name="Replying to", value=target.jump_url, inline=False)
                await log_channel.send(embed=embed)


    @echo_group.command(name="embed", description="Make me say something inside an embed")
    @app_commands.describe(message="The message you want me to say inside an embed")
    async def echo_embed(self, ctx: commands.Context, *, message: str):
        """Makes the bot repeat your message inside an embed."""
        embed = discord.Embed(description=message, color=0x1E66F5)
        await ctx.send(embed=embed)

    @commands.command(name="hecho", aliases=["hiddenecho"], hidden=True)
    @commands.guild_only()
    async def hecho_alias(self, ctx: commands.Context, *, message: str):
        await self.echo_hidden(ctx, message=message)

    @commands.command(name="embedecho", hidden=True)
    async def embedecho_alias(self, ctx: commands.Context, *, message: str):
        await self.echo_embed(ctx, message=message)

    @commands.hybrid_command(name="avatar", aliases=["av", "pfp"], description="Gets a user's avatar")
    @app_commands.describe(
        user="The user whose avatar you want to fetch (defaults to you)",
        server="Fetch server-specific avatar if true, or global avatar if false"
    )
    async def avatar(
        self, 
        ctx: commands.Context, 
        user: Optional[discord.Member | discord.User] = None, 
        server: bool = False
    ):
        target = user or ctx.author
        
        if server and isinstance(target, discord.Member) and target.guild_avatar:
            avatar_url = target.guild_avatar.url
            title_type = "Server Avatar"
        else:
            avatar_url = target.display_avatar.url
            title_type = "Avatar"

        embed = discord.Embed(
            title=f"@{target.name}'s {title_type}",
            color=0x5865F2
        )
        embed.set_image(url=avatar_url)
        embed.set_footer(text=f"Requested by @{ctx.author.name}")

        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="banner", description="Gets a user's banner")
    @app_commands.describe(
        user="The user whose banner you want to fetch (defaults to you)",
        server="Fetch server-specific banner if true, or global banner if false"
    )
    async def banner(
        self, 
        ctx: commands.Context, 
        user: Optional[discord.Member | discord.User] = None, 
        server: bool = False
    ):
        target = user or ctx.author

        try:
            full_user = await self.bot.fetch_user(target.id)
        except discord.HTTPException:
            full_user = target

        banner_url = None
        title_type = "Banner"

        if server and isinstance(target, discord.Member) and getattr(target, "guild_banner", None):
            banner_url = target.guild_banner.url
            title_type = "Server Banner"
        elif full_user.banner:
            banner_url = full_user.banner.url

        if not banner_url:
            return await ctx.reply(f"❌ **@{target.name}** does not have a banner set.", mention_author=False)

        embed = discord.Embed(
            title=f"{target.name}'s {title_type}",
            color=0x5865F2
        )
        embed.set_image(url=banner_url)
        embed.set_footer(text=f"Requested by {ctx.author.name}")

        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: CSGDiscordBot):
    await bot.add_cog(Default(bot))
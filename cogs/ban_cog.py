# -*- coding: utf-8 -*-
import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime, timedelta, timezone
import asyncio

from pymongo.errors import DuplicateKeyError

from data.mongo_store import get_database

# ===================== КОНФІГУРАЦІЯ =====================
FAREWELL_CHANNEL_ID = 1350571574557675520
ACCESS_DENIED_ROLE_ID = 1581718864566427892
ACCESS_DENIED_EXEMPT_ROLES = {1323454517664157736, 1375070910138028044}
ACCESS_DENIED_REASON = "На питання «Чий Крим?» обрано відповідь «Російський» (роль Access denied)."
FAREWELL_COLOR_LEAVE = 0xAAAAAA    # 🚪 Вийшов сам
FAREWELL_COLOR_KICK = 0xFFA500     # 📤 Вигнали
FAREWELL_COLOR_BAN = 0xFF0000      # ⛔ Забанено
FAREWELL_COLOR_UNBAN = 0x05B2B4    # 📥 Розбанено

BAN_DM_IMAGE = "https://i.imgur.com/E0G8qTz.png"
BAN_DM_TEXT = "❌ Ви не виправдали наданої вам довіри, і ми вирішили з вами попрощатись!"

# ===================== ДОПОМІЖНІ =====================
def dbg(msg: str):
    print(f"[BANCOG] {msg}")

def get_avatar_url(user_or_member: [discord.User, discord.Member]) -> str:
    avatar_asset = user_or_member.display_avatar
    if avatar_asset.is_animated():
        return avatar_asset.with_format('gif').url
    return avatar_asset.url

def format_discord_time(dt_object: datetime, style: str = 'F') -> str:
    return f"<t:{int(dt_object.timestamp())}:{style}>"

# ===================== КОГ =====================
class BanCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._processed_remove_events: set[str] = set()
        self._access_denied_inflight: set[tuple[int, int]] = set()
        dbg("✅ BanCog ініціалізовано")

    @staticmethod
    def _remove_event_key(member: discord.Member) -> str:
        joined_at = member.joined_at
        if joined_at is not None:
            joined_at = joined_at.astimezone(timezone.utc)
            joined_stamp = joined_at.isoformat(timespec="seconds")
        else:
            joined_stamp = "unknown"
        return (
            f"remove:{member.guild.id}:{member.id}:"
            f"{joined_stamp}"
        )

    async def _claim_remove_event(
        self,
        member: discord.Member,
        event_key: str,
    ) -> bool:
        """Дозволяє лише одному інстансу бота обробити цей вихід."""
        if event_key in self._processed_remove_events:
            dbg(f"duplicate remove skipped locally: {event_key}")
            return False

        self._processed_remove_events.add(event_key)

        def claim() -> bool:
            try:
                get_database()["member_remove_claims"].insert_one({
                    "_id": event_key,
                    "guild_id": member.guild.id,
                    "user_id": member.id,
                    "joined_at": member.joined_at,
                    "claimed_at": datetime.now(timezone.utc),
                })
                return True
            except DuplicateKeyError:
                return False

        try:
            claimed = await asyncio.to_thread(claim)
        except Exception as error:
            dbg(
                "remove claim DB error; continuing in this process: "
                f"{type(error).__name__}: {error}"
            )
            return True

        if not claimed:
            dbg(f"duplicate remove skipped by MongoDB: {event_key}")
        return claimed

    async def _enforce_access_denied(self, member: discord.Member):
        """Apply the server's onboarding denial role; never inspect nationality or language."""
        if member.bot or ACCESS_DENIED_ROLE_ID not in {r.id for r in member.roles}:
            return
        event_key = (member.guild.id, member.id)
        if event_key in self._access_denied_inflight:
            return
        self._access_denied_inflight.add(event_key)
        try:
            guild = member.guild
            # Re-check the latest roles before taking an irreversible moderation action.
            try:
                member = await guild.fetch_member(member.id)
            except discord.NotFound:
                return
            roles = {r.id for r in member.roles}
            if ACCESS_DENIED_ROLE_ID not in roles:
                return
            if (member.bot or member.id == guild.owner_id
                    or member.guild_permissions.administrator
                    or member.guild_permissions.ban_members
                    or roles.intersection(ACCESS_DENIED_EXEMPT_ROLES)):
                dbg(f"Access denied skipped for protected member {member.id}")
                return
            me = guild.me
            if me is None or not me.guild_permissions.ban_members or me.top_role <= member.top_role:
                dbg(f"Access denied: missing ban permission or role hierarchy for {member.id}")
                return
            try:
                await guild.ban(member, reason=ACCESS_DENIED_REASON, delete_message_seconds=0)
            except discord.HTTPException as exc:
                dbg(f"Access denied ban failed for {member.id}: {type(exc).__name__}")
                return
            dbg(f"Access denied: banned member {member.id} in guild {guild.id}")
            channel = guild.get_channel(FAREWELL_CHANNEL_ID)
            if channel is not None:
                embed = discord.Embed(
                    title="⛔ Автоматичний бан | Access denied",
                    description=f"{member.mention} забанений автоматично.",
                    color=FAREWELL_COLOR_BAN,
                    timestamp=discord.utils.utcnow(),
                )
                embed.add_field(name="Причина", value=ACCESS_DENIED_REASON, inline=False)
                embed.add_field(name="Виконавець", value="Silent Concierge", inline=True)
                embed.add_field(name="Роль", value="Access denied", inline=True)
                embed.add_field(name="Discord ID", value=str(member.id), inline=True)
                embed.set_thumbnail(url=get_avatar_url(member))
                embed.set_footer(text="Silent Concierge by Myxa")
                try:
                    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    dbg(f"Access denied: ban succeeded; moderation log failed for {member.id}")
        finally:
            self._access_denied_inflight.discard(event_key)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        before_ids = {r.id for r in before.roles}
        after_ids = {r.id for r in after.roles}
        if ACCESS_DENIED_ROLE_ID in after_ids and ACCESS_DENIED_ROLE_ID not in before_ids:
            await self._enforce_access_denied(after)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if ACCESS_DENIED_ROLE_ID in {r.id for r in member.roles}:
            await self._enforce_access_denied(member)

    # ---------- ПОДІЇ ----------

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """🚪 або 📤 - вихід або вигнання (але не бан)."""
        event_key = self._remove_event_key(member)
        if not await self._claim_remove_event(member, event_key):
            return

        channel = self.bot.get_channel(FAREWELL_CHANNEL_ID)
        if not channel:
            return

        is_kicked = False
        reason = "Не вказано"

        # --- Перевірка: не бан ---
        try:
            await asyncio.sleep(1)
            await member.guild.fetch_ban(member)
            return  # якщо забанили - не дублюємо
        except discord.NotFound:
            pass
        except Exception as e:
            dbg(f"⚠️ Перевірка бану: {e}")

        # --- Перевірка: чи це кік ---
        try:
            async for entry in member.guild.audit_logs(
                limit=10,
                action=discord.AuditLogAction.kick,
                after=datetime.utcnow() - timedelta(seconds=10)
            ):
                if entry.target.id == member.id:
                    is_kicked = True
                    reason = entry.reason or "Не вказано"
                    break
        except Exception as e:
            dbg(f"⚠️ Аудит Kick: {e}")

        # --- Формуємо ембед ---
        if is_kicked:
            emoji, color = "📤", FAREWELL_COLOR_KICK
            title = f"{emoji} Учасника вигнано"
            desc = f"{member.mention} був вигнаний із сервера."
        else:
            emoji, color = "🚪", FAREWELL_COLOR_LEAVE
            title = f"{emoji} Учасник покинув сервер"
            desc = f"{member.mention} вийшов сам."

        embed = discord.Embed(title=title, description=desc, color=color)
        embed.set_thumbnail(url=get_avatar_url(member))
        embed.add_field(name="Дата приєднання", value=format_discord_time(member.joined_at), inline=True)
        embed.add_field(name="Дата виходу", value=format_discord_time(datetime.utcnow()), inline=True)
        if is_kicked:
            embed.add_field(name="Причина", value=reason, inline=False)
        embed.set_footer(text="Silent Concierge by Myxa", icon_url=self.bot.user.display_avatar.url)
        await channel.send(embed=embed)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        """⛔ Забанено (не через команду)."""
        channel = self.bot.get_channel(FAREWELL_CHANNEL_ID)
        if not channel:
            return

        reason = "Причина не вказана"
        executor = "Невідомо"

        try:
            async for entry in guild.audit_logs(
                limit=5,
                action=discord.AuditLogAction.ban,
                after=datetime.utcnow() - timedelta(seconds=5)
            ):
                if entry.target.id == user.id:
                    if entry.user.id == self.bot.user.id:
                        return
                    reason = entry.reason or "Не вказана"
                    executor = entry.user.mention if entry.user else "Невідомо"
                    break
        except Exception as e:
            dbg(f"⚠️ Аудит Ban: {e}")

        emoji, color = "⛔", FAREWELL_COLOR_BAN
        embed = discord.Embed(
            title=f"{emoji} Користувача забанено",
            description=f"{user.mention} забанений. 🚨",
            color=color
        )
        embed.set_thumbnail(url=get_avatar_url(user))
        embed.add_field(name="Виконавець", value=executor, inline=True)
        embed.add_field(name="Причина", value=reason, inline=False)
        embed.add_field(name="Користувач ID", value=f"{user.id}", inline=False)
        embed.set_footer(text="Silent Concierge by Myxa", icon_url=self.bot.user.display_avatar.url)
        await channel.send(embed=embed)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        """📥 Розбанено."""
        channel = self.bot.get_channel(FAREWELL_CHANNEL_ID)
        if not channel:
            return

        try:
            async for entry in guild.audit_logs(
                limit=5,
                action=discord.AuditLogAction.unban,
                after=datetime.utcnow() - timedelta(seconds=5)
            ):
                if entry.target.id == user.id and entry.user.id == self.bot.user.id:
                    return
        except Exception as e:
            dbg(f"⚠️ Аудит Unban: {e}")

        emoji, color = "📥", FAREWELL_COLOR_UNBAN
        embed = discord.Embed(
            title=f"{emoji} Користувача розбанено",
            description=f"{user.mention} знову може приєднатись до Silent Cove.",
            color=color
        )
        embed.set_thumbnail(url=get_avatar_url(user))
        embed.add_field(name="Користувач ID", value=f"{user.id}", inline=False)
        embed.add_field(name="Час", value=format_discord_time(datetime.utcnow()), inline=True)
        embed.set_footer(text="Silent Concierge by Myxa", icon_url=self.bot.user.display_avatar.url)
        await channel.send(embed=embed)

    # ---------- СЛЕШ-КОМАНДИ ----------

    @app_commands.command(name="ban", description="⛔ Забанити користувача з DM")
    @app_commands.checks.has_permissions(ban_members=True)
    async def ban_user(self, interaction: discord.Interaction, member: discord.Member, reason: str = "Не вказано"):
        guild = interaction.guild
        channel = self.bot.get_channel(FAREWELL_CHANNEL_ID)
        dm_success = False

        try:
            dm_embed = discord.Embed(
                title="⛔ Вас забанили",
                description=f"{BAN_DM_TEXT}\n\nПричина: {reason}",
                color=FAREWELL_COLOR_BAN
            )
            dm_embed.set_image(url=BAN_DM_IMAGE)
            await member.send(embed=dm_embed)
            dm_success = True
        except Exception as e:
            dbg(f"⚠️ DM error: {e}")

        await guild.ban(member, reason=reason, delete_message_days=0)

        if channel:
            emoji, color = "⛔", FAREWELL_COLOR_BAN
            embed = discord.Embed(
                title=f"{emoji} Користувача забанено (Команда)",
                description=f"{member.mention} забанений.",
                color=color
            )
            embed.set_thumbnail(url=get_avatar_url(member))
            embed.add_field(name="Виконавець", value=interaction.user.mention, inline=True)
            embed.add_field(name="DM", value=f"{'✅' if dm_success else '❌'}", inline=True)
            embed.add_field(name="Причина", value=reason, inline=False)
            embed.set_footer(text="Silent Concierge by Myxa", icon_url=self.bot.user.display_avatar.url)
            await channel.send(embed=embed)

        await interaction.response.send_message(
            f"✅ {member.mention} забанений. Причина: {reason}", ephemeral=True
        )

    @app_commands.command(name="unban", description="📥 Розбанити користувача (ID або нік)")
    @app_commands.checks.has_permissions(ban_members=True)
    async def unban_user(self, interaction: discord.Interaction, user: discord.User, reason: str = "Не вказано"):
        guild = interaction.guild
        channel = self.bot.get_channel(FAREWELL_CHANNEL_ID)

        await guild.unban(user, reason=reason)

        if channel:
            emoji, color = "📥", FAREWELL_COLOR_UNBAN
            embed = discord.Embed(
                title=f"{emoji} Користувача розбанено (Команда)",
                description=f"{user.mention} тепер може повернутись.",
                color=color
            )
            embed.set_thumbnail(url=get_avatar_url(user))
            embed.add_field(name="Виконавець", value=interaction.user.mention, inline=True)
            embed.add_field(name="Час", value=format_discord_time(datetime.utcnow()), inline=True)
            embed.add_field(name="Причина", value=reason, inline=False)
            embed.set_footer(text="Silent Concierge by Myxa", icon_url=self.bot.user.display_avatar.url)
            await channel.send(embed=embed)

        await interaction.response.send_message(
            f"✅ {user.mention} розбанений. Причина: {reason}", ephemeral=True
        )

# ===================== SETUP =====================
async def setup(bot: commands.Bot):
    await bot.add_cog(BanCog(bot))

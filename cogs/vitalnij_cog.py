# -*- coding: utf-8 -*-
import json
import logging
import asyncio
import re
from pathlib import Path

import discord
from discord.ext import commands
from discord import app_commands
from data.mongo_store import get_database

logger = logging.getLogger(__name__)

# ============================ IDs / CONFIG ============================
WELCOME_CHAN = 1420430254375178280
WELCOME_AION_CHAN = 1581699603487658014
CATEGORY_TICKETS = 1323454227816906803
MODLOG_CHAN = 1350571574557675520

# Ролі (Базові)
ROLE_LEADER = 1323454517664157736
ROLE_MODERATOR = 1375070910138028044
ROLE_RECRUIT = 1323455304708522046
ROLE_FRIEND = 1325124628330446951
ROLE_GUEST = 1325118787019866253
ROLE_NEWBIE = 1420436236987924572
ROLE_SVITOCH = 1383410423704846396

# Ролі підрозділів
ROLE_SC = 1468912621737607301  # SilentCove
ROLE_SCA = 1555954715613732984  # Silent Cove AION
ROLE_AION_EXTRA = 1473311515619758152  # Додаткова роль учасника AION
ROLE_AION_PENDING = 1559500120809283665  # Роль до прийняття в AION
ROLE_BDO_INTEREST = 1559489298670293052
SCB_MIGRATION_GUILD_ID = 1323454227816906802
SCB_MIGRATION_ID = "bdo_interest_scb_prefix_20261214_retry1"

GIF_URL = "https://raw.githubusercontent.com/Myxa83/silentconcierge/main/assets/backgrounds/%D0%97%D0%B0%D0%BF%D0%B8%D1%81%D1%8C_2025_09_25_02_22_16_748.gif"

AION_GIF_URL = "https://raw.githubusercontent.com/Myxa83/silentconcierge/main/assets/backgrounds/Aion.gif"
GAMES = {
    "bdo": {"channel": WELCOME_CHAN, "label": "BDO EU", "gif": GIF_URL},
    "aion": {"channel": WELCOME_AION_CHAN, "label": "AION2 EU", "gif": AION_GIF_URL},
}
TICKET_COLLECTION = "recruitment_tickets"

def game_for_channel(channel_id):
    return next((game for game, cfg in GAMES.items() if cfg["channel"] == channel_id), None)

# ============================== UI COMPONENTS ================================

class RecruitModal(discord.ui.Modal, title="Анкета в Silent Cove"):
    family = discord.ui.TextInput(label="Family Name", placeholder="Твоє прізвище в грі", required=True)
    display = discord.ui.TextInput(label="Як до тебе звертатися?", placeholder="Твоє ім'я", required=True)

    def __init__(self, cog, game="bdo"):
        super().__init__(timeout=None, title=f"Анкета в Silent Cove | {GAMES[game]['label']}")
        self.cog = cog
        self.game = game
        if game == "aion":
            self.family.label = "Нік персонажа"
            self.family.placeholder = "Твій нік у AION 2"

    async def on_submit(self, itx: discord.Interaction):
        await itx.response.defer(ephemeral=True)
        await self.cog.create_ticket(itx, "guild", self.family.value, self.display.value, "Applicant", game=self.game)

class FriendModal(discord.ui.Modal, title="Анкета Друга"):
    family = discord.ui.TextInput(label="Family Name", required=True)
    display = discord.ui.TextInput(label="Як до тебе звертатися?", required=True)
    guild = discord.ui.TextInput(label="Твоя гільдія (в грі)", placeholder="Наприклад: Angry Beavers", required=True)

    def __init__(self, cog, game="bdo"):
        super().__init__(timeout=None, title=f"Анкета Друга | {GAMES[game]['label']}")
        self.cog = cog
        self.game = game
        if game == "aion":
            self.family.label = "Нік персонажа"
            self.family.placeholder = "Твій нік у AION 2"

    async def on_submit(self, itx: discord.Interaction):
        await itx.response.defer(ephemeral=True)
        await self.cog.create_ticket(itx, "friend", self.family.value, self.display.value, self.guild.value, game=self.game)

class WelcomeView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Хочу в гільдію", style=discord.ButtonStyle.success, custom_id="welcome_guild")
    async def g(self, itx: discord.Interaction, _):
        game = game_for_channel(itx.channel_id)
        if game is None:
            return await itx.response.send_message("Скористайся вітальним каналом гри.", ephemeral=True)
        await itx.response.send_modal(RecruitModal(self.cog, game))

    @discord.ui.button(label="Друг", style=discord.ButtonStyle.primary, custom_id="welcome_friend")
    async def f(self, itx: discord.Interaction, _):
        game = game_for_channel(itx.channel_id)
        if game is None:
            return await itx.response.send_message("Скористайся вітальним каналом гри.", ephemeral=True)
        await itx.response.send_modal(FriendModal(self.cog, game))

    @discord.ui.button(label="Ще не визначився", style=discord.ButtonStyle.secondary, custom_id="welcome_guest")
    async def s(self, itx: discord.Interaction, _):
        game = game_for_channel(itx.channel_id)
        if game is None:
            return await itx.response.send_message("Скористайся вітальним каналом гри.", ephemeral=True)
        await itx.response.defer(ephemeral=True)
        await self.cog.create_ticket(itx, "guest", itx.user.display_name, itx.user.display_name, "Guest", game=game)

class TicketModeratorView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="✅ Прийняти", style=discord.ButtonStyle.success, custom_id="mod_accept")
    async def acc(self, itx: discord.Interaction, _):
        if not await self.cog.is_moderator(itx.user):
            return await itx.response.send_message("⛔ Недостатньо прав.", ephemeral=True)
        await itx.response.defer(ephemeral=True)
        data = await self.cog.ticket_data(itx.channel)
        if not data:
            return await itx.followup.send("Не вдалося прочитати дані тікета.", ephemeral=True)
        try:
            member = await itx.guild.fetch_member(int(data["user_id"]))
        except discord.NotFound:
            return await itx.followup.send("Учасник більше не на сервері.", ephemeral=True)
        if data["type"] == "guild":
            tag, role_id = ("SCA", ROLE_SCA) if data.get("game", "bdo") == "aion" else ("SCB", ROLE_SC)
            await self.cog.finalize_accept(itx, member, data, tag, role_id)
        else:
            await self.cog.finalize_accept(itx, member, data, None, None)

    @discord.ui.button(label="⛔ Бан", style=discord.ButtonStyle.danger, custom_id="mod_ban")
    async def b(self, itx: discord.Interaction, _):
        if not await self.cog.is_moderator(itx.user): return
        await itx.response.defer(ephemeral=True)
        await self.cog.ban_member(itx)

    @discord.ui.button(label="🗑️ Закрити", style=discord.ButtonStyle.secondary, custom_id="mod_close")
    async def close(self, itx: discord.Interaction, _):
        if not await self.cog.is_moderator(itx.user):
            await itx.response.send_message("⛔ Недостатньо прав.", ephemeral=True)
            return
        await self.cog.close_ticket(itx)

# ============================== MAIN COG ==============================

class VitalnijCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._persistent_views_registered = False
        self._ticket_refresh_task = None
        self._scb_migration_task = None

    async def cog_load(self):
        # Persistent views must be registered once per cog lifetime. on_ready can
        # fire repeatedly after reconnects and would otherwise retain duplicates.
        if self._persistent_views_registered:
            return
        self.bot.add_view(WelcomeView(self))
        self.bot.add_view(TicketModeratorView(self))
        self._persistent_views_registered = True
        self._ticket_refresh_task = asyncio.create_task(self.refresh_after_ready())
        self._scb_migration_task = asyncio.create_task(self.apply_scb_prefix_once())

    def cog_unload(self):
        if self._ticket_refresh_task is not None:
            self._ticket_refresh_task.cancel()
        if self._scb_migration_task is not None:
            self._scb_migration_task.cancel()

    @staticmethod
    def _scb_nickname(display_name):
        name = re.sub(r"^\s*(?:\[\s*SCB?\s*\]\s*)+", "", display_name, flags=re.IGNORECASE)
        return f"[SCB] {name.strip()}" if name.strip() else None

    async def apply_scb_prefix_once(self):
        """One-time BDO nickname migration. Never changes membership roles."""
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(SCB_MIGRATION_GUILD_ID)
        if guild is None:
            return
        role = guild.get_role(ROLE_BDO_INTEREST)
        me = guild.me
        if role is None or me is None or not me.guild_permissions.manage_nicknames:
            logger.error("[SCB_MIGRATION] BDO role or nickname permission unavailable")
            return
        try:
            db = get_database()["admin_migrations"]
            previous = await asyncio.to_thread(db.find_one, {"_id": SCB_MIGRATION_ID})
            if previous and previous.get("status") == "completed":
                return
            if previous and "plan" in previous:
                plan = previous["plan"]
            else:
                plan = []
                async for member in guild.fetch_members(limit=None):
                    if member.bot or ROLE_BDO_INTEREST not in {r.id for r in member.roles}:
                        continue
                    plan.append({"id": str(member.id), "old_nick": member.nick,
                                 "old_display": member.display_name,
                                 "new_nick": self._scb_nickname(member.display_name)})
                await asyncio.to_thread(
                    db.update_one, {"_id": SCB_MIGRATION_ID},
                    {"$setOnInsert": {"plan": plan, "created_at": discord.utils.utcnow()},
                     "$set": {"status": "running"}}, upsert=True)
            updated = unchanged = 0
            skipped = []
            for entry in plan:
                uid = int(entry["id"])
                try:
                    member = await guild.fetch_member(uid)
                    if member.bot or ROLE_BDO_INTEREST not in {r.id for r in member.roles}:
                        skipped.append(f"{uid}: роль BDO відсутня")
                        continue
                    target = self._scb_nickname(member.display_name)
                    if target == member.display_name:
                        unchanged += 1
                        continue
                    if member.display_name != entry["old_display"]:
                        skipped.append(f"{uid}: нік змінено після початку операції")
                        continue
                    if not target or len(target) > 32:
                        skipped.append(f"{uid}: нік перевищує ліміт Discord")
                        continue
                    if member.id == guild.owner_id:
                        skipped.append(f"{uid}: власниця сервера, нік змінюється вручну")
                        continue
                    if member.top_role >= me.top_role:
                        skipped.append(f"{uid}: обмеження ієрархії ролей")
                        continue
                    await member.edit(nick=target, reason="Requested one-time BDO SCB nickname migration")
                    updated += 1
                except discord.HTTPException as error:
                    skipped.append(f"{uid}: {type(error).__name__}")
                await asyncio.sleep(0.25)
            summary = (f"[SCB_MIGRATION] BDO: {len(plan)}, змінено: {updated}, "
                       f"вже правильні: {unchanged}, пропущено: {len(skipped)}")
            await asyncio.to_thread(db.update_one, {"_id": SCB_MIGRATION_ID},
                {"$set": {"status": "completed", "completed_at": discord.utils.utcnow(),
                          "updated": updated, "unchanged": unchanged, "skipped": skipped}})
            print(summary)
            for item in skipped:
                print(f"[SCB_MIGRATION][SKIP] {item}")
            channel = guild.get_channel(MODLOG_CHAN)
            if channel is not None:
                report = summary + ("\n" + "\n".join(skipped) if skipped else "")
                try:
                    for start in range(0, len(report), 1800):
                        await channel.send(report[start:start + 1800], allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    logger.exception("[SCB_MIGRATION] Could not post report")
        except Exception:
            logger.exception("[SCB_MIGRATION] Migration not completed")

    @staticmethod
    def _store_ticket(channel_id, data):
        get_database()[TICKET_COLLECTION].update_one(
            {"_id": str(channel_id)}, {"$setOnInsert": {**data, "status": "open"}}, upsert=True)

    @staticmethod
    def _find_ticket(channel_id):
        return get_database()[TICKET_COLLECTION].find_one({"_id": str(channel_id)})

    @staticmethod
    def _mark_ticket(channel_id, status):
        get_database()[TICKET_COLLECTION].update_one(
            {"_id": str(channel_id)}, {"$set": {"status": status, "closed_at": discord.utils.utcnow()}})

    async def ticket_data(self, channel):
        if not isinstance(channel, discord.TextChannel) or channel.category_id != CATEGORY_TICKETS:
            return None
        legacy = None
        if (channel.topic or "").startswith("SC_DATA:"):
            try:
                legacy = json.loads(channel.topic.split("SC_DATA:", 1)[1])
                if legacy.get("type") not in {"guild", "friend", "guest"} or not int(legacy["user_id"]):
                    legacy = None
                else:
                    legacy.setdefault("game", "bdo")
                    legacy["guild_id"] = channel.guild.id
            except (ValueError, TypeError, KeyError, AttributeError):
                legacy = None
        try:
            data = await asyncio.to_thread(self._find_ticket, channel.id)
            if data is None and legacy:
                await asyncio.to_thread(self._store_ticket, channel.id, legacy)
                data = await asyncio.to_thread(self._find_ticket, channel.id)
            if not data or data.get("status") != "open" or data.get("guild_id") != channel.guild.id:
                return None
            if legacy:
                try:
                    await channel.edit(topic=None, reason="Ticket metadata migrated to MongoDB")
                except discord.HTTPException:
                    logger.warning("Could not clear legacy topic for ticket %s", channel.id)
            return data
        except Exception:
            # Keep old tickets usable if the database is temporarily unavailable.
            # Never remove their topic without a successful durable Mongo write.
            logger.warning("Ticket database unavailable for %s; legacy fallback=%s", channel.id, bool(legacy))
            return legacy

    async def mark_ticket_safe(self, channel_id, status):
        try:
            await asyncio.to_thread(self._mark_ticket, channel_id, status)
        except Exception:
            logger.warning("Could not update ticket status %s in MongoDB", channel_id)

    async def refresh_after_ready(self):
        await self.bot.wait_until_ready()
        await self.refresh_open_ticket_views()
        for game in GAMES:
            try:
                await self.publish_welcome(game)
            except Exception:
                logger.exception("Could not refresh welcome for %s", game)

    async def refresh_open_ticket_views(self):
        # Existing messages do not gain a new button just by registering a view.
        await self.bot.wait_until_ready()
        category = self.bot.get_channel(CATEGORY_TICKETS)
        if not isinstance(category, discord.CategoryChannel) or self.bot.user is None:
            return
        for channel in category.text_channels:
            if not await self.ticket_data(channel):
                continue
            try:
                async for message in channel.history(limit=50, oldest_first=True):
                    if message.author.id != self.bot.user.id:
                        continue
                    ids = {getattr(component, "custom_id", None)
                           for row in message.components for component in row.children}
                    if {"mod_accept", "mod_ban"}.issubset(ids):
                        if "mod_close" not in ids:
                            await message.edit(view=TicketModeratorView(self))
                        break
            except discord.HTTPException:
                logger.warning("Could not refresh ticket %s", channel.id, exc_info=True)

    async def is_moderator(self, user: discord.Member) -> bool:
        return isinstance(user, discord.Member) and any(r.id in {ROLE_MODERATOR, ROLE_LEADER} for r in user.roles)

    def welcome_embed(self, game):
        cfg = GAMES[game]
        e = discord.Embed(
            title=f"<a:SilentCove:1425637670197133444> · Ласкаво просимо до Silent Cove в {cfg['label']}",
            description=(
                "Ми раді тебе бачити у нас на сервері.\n"
                "Це наша Тиха Затока, у якій ми будуємо\n"
                "Дружнє товариство та спільноту, яка оточує допомогою і підтримкою.\n\n"
                "Обери, з якої причини ти завітав до нас.\n\n"
                "Найкращі герої нашої гільдії змагаються,\n"
                "проливаючи кров за можливість поспілкуватися з тобою."
            ),
            color=discord.Color.dark_teal(),
        )
        e.set_image(url=cfg["gif"])
        e.set_footer(text="Silent Concierge by Myxa",
                     icon_url=self.bot.user.display_avatar.url if self.bot.user else None)
        return e

    async def publish_welcome(self, game):
        channel_id = GAMES[game]["channel"]
        ch = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(ch, discord.TextChannel):
            raise RuntimeError("Welcome channel is not a text channel")
        embed = self.welcome_embed(game)
        view = WelcomeView(self)
        # Edit the existing bot message in place instead of duplicating it on restart.
        async for message in ch.history(limit=None):
            if message.author.id != self.bot.user.id:
                continue
            ids = {getattr(component, "custom_id", None)
                   for row in message.components for component in row.children}
            if {"welcome_guild", "welcome_friend", "welcome_guest"}.issubset(ids):
                if not message.embeds or message.embeds[0].to_dict() != embed.to_dict():
                    await message.edit(embed=embed, view=view)
                logger.info("Welcome %s available in channel %s", game, ch.id)
                return
        await ch.send(embed=embed, view=view)
        logger.info("Welcome %s created in channel %s", game, ch.id)

    @app_commands.command(name="send_welcome", description="Оновити вітальні ембеди BDO та AION")
    async def send_welcome(self, itx: discord.Interaction):
        if not isinstance(itx.user, discord.Member) or not itx.user.guild_permissions.administrator:
            return await itx.response.send_message("⛔ Недостатньо прав.", ephemeral=True)
        await itx.response.defer(ephemeral=True)
        results = []
        for game, cfg in GAMES.items():
            try:
                await self.publish_welcome(game)
                results.append(f"✅ {cfg['label']}")
            except Exception:
                logger.exception("Welcome update failed: %s", game)
                results.append(f"❌ {cfg['label']}")
        await itx.followup.send("\n".join(results), ephemeral=True)

    async def create_ticket(self, itx, typ, family, display, guild_name, *, game="bdo"):
        g = itx.guild
        cat = g.get_channel(CATEGORY_TICKETS)
        moderator_role = g.get_role(ROLE_MODERATOR)
        if not isinstance(cat, discord.CategoryChannel) or moderator_role is None:
            return await itx.followup.send("❌ Налаштування тікетів неповні. Звернись до модератора.", ephemeral=True)
        ch = await g.create_text_channel(
            name=f"{game}-{typ}-{itx.user.name}"[:100],
            category=cat,
            overwrites={
                g.default_role: discord.PermissionOverwrite(view_channel=False),
                itx.user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                moderator_role: discord.PermissionOverwrite(view_channel=True),
                g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
            }
        )
        meta = {"user_id": itx.user.id, "type": typ, "family": family, "display": display,
                "guild": guild_name, "game": game, "guild_id": g.id}
        try:
            await asyncio.to_thread(self._store_ticket, ch.id, meta)
        except Exception:
            logger.exception("Could not save new ticket %s", ch.id)
            try:
                await ch.delete(reason="Ticket database write failed")
            except discord.HTTPException:
                pass
            return await itx.followup.send("❌ Не вдалося зберегти заявку. Спробуй пізніше.", ephemeral=True)

        info = discord.Embed(title=f"🎫 Нова заявка: {typ} | {GAMES[game]['label']}", color=discord.Color.blue())
        info.add_field(name="Нік персонажа" if game == "aion" else "Family Name", value=family, inline=True)
        info.add_field(name="Нік", value=display, inline=True)
        info.add_field(name="Гільдія", value=guild_name, inline=False)
        
        await ch.send(f"{g.get_role(ROLE_MODERATOR).mention} Нова заявка!", embed=info, view=TicketModeratorView(self))
        await itx.followup.send(f"✅ Тікет відкрито: {ch.mention}", ephemeral=True)

    async def finalize_accept(self, itx, member, data, tag, division_role_id):
        if not await self.is_moderator(itx.user):
            if itx.response.is_done():
                return await itx.followup.send("⛔ Недостатньо прав.", ephemeral=True)
            return await itx.response.send_message("⛔ Недостатньо прав.", ephemeral=True)
        if not itx.response.is_done():
            await itx.response.defer(ephemeral=True)
        g = itx.guild
        mode = data["type"]
        game = data.get("game", "bdo")
        roles_to_add = []
        new_nick = None

        if mode == "guild":
            if game == "aion":
                tag, division_role_id = "SCA", ROLE_SCA
                clean_fam = data["family"].strip()
            else:
                if (tag, division_role_id) != ("SCB", ROLE_SC):
                    return await itx.followup.send("❌ Некоректний підрозділ.", ephemeral=True)
                clean_fam = re.sub(r"[^A-Za-z0-9]+", "", data["family"]) or data["family"].strip()
            new_nick = f"[{tag}] {clean_fam} | {data['display']}"[:32]
            roles_to_add = [g.get_role(ROLE_RECRUIT), g.get_role(ROLE_SVITOCH), g.get_role(division_role_id)]
            if game == "aion":
                roles_to_add.append(g.get_role(ROLE_AION_EXTRA))
        
        elif mode == "friend":
            guild_tag = data.get("guild", "FR")[:4].upper()
            new_nick = f"[{guild_tag}] {data['display']}"[:32]
            roles_to_add = [g.get_role(ROLE_FRIEND)]
        
        elif mode == "guest":
            roles_to_add = [g.get_role(ROLE_GUEST)]

        if any(r is None for r in roles_to_add):
            return await itx.followup.send("❌ Не знайдено необхідну роль. Тікет залишено відкритим.", ephemeral=True)
        try:
            if new_nick is not None:
                await member.edit(nick=new_nick)
            await member.add_roles(*roles_to_add)
            newbie = g.get_role(ROLE_NEWBIE)
            if newbie and newbie in member.roles:
                await member.remove_roles(newbie)
            if mode == "guild" and game == "aion":
                roles_to_remove = [
                    role for role in member.roles
                    if role.id in {ROLE_AION_PENDING, ROLE_GUEST}
                ]
                if roles_to_remove:
                    await member.remove_roles(*roles_to_remove, reason="Accepted into AION legion")
        except discord.HTTPException:
            logger.exception("Could not assign nickname or roles for ticket %s", itx.channel_id)
            return await itx.followup.send("❌ Не вдалося змінити нік або ролі. Перевір права бота. Тікет відкритий.", ephemeral=True)

        await self.log_action("Тікет прийнято", f"Учасник: {member.mention}\nРежим: {mode}\nТег: {tag or '-'}", discord.Color.green(), moderator=itx.user)
        
        await itx.channel.send("✅ Виконано. Канал закриється через 5 секунд.")
        await asyncio.sleep(5)
        await itx.channel.delete()
        await self.mark_ticket_safe(itx.channel_id, "accepted")

    async def close_ticket(self, itx):
        channel = itx.channel
        await itx.response.defer(ephemeral=True)
        data = await self.ticket_data(channel)
        if not data:
            return await itx.followup.send("Це не канал тікета або дані недоступні.", ephemeral=True)
        user_id = int(data["user_id"])

        try:
            await channel.delete(reason=f"Тікет закрито без бану модератором {itx.user.id}")
        except discord.NotFound:
            return
        except discord.HTTPException:
            await itx.followup.send("❌ Не вдалося видалити тікет. Перевір права бота.", ephemeral=True)
            return

        await self.mark_ticket_safe(channel.id, "closed")
        # No ban, kick, nickname or role changes. The applicant can apply again.
        try:
            await self.log_action(
                "Тікет закрито без бану",
                f"Учасник: <@{user_id}>\nРежим: {data.get('type', '-')}",
                discord.Color.light_grey(),
                moderator=itx.user,
            )
        except discord.HTTPException:
            logger.warning("Could not log closed ticket %s", channel.id, exc_info=True)

    async def ban_member(self, itx):
        data = await self.ticket_data(itx.channel)
        if not data:
            return await itx.followup.send("Дані тікета недоступні.", ephemeral=True)
        member = await itx.guild.fetch_member(int(data["user_id"]))
        await itx.guild.ban(member, reason="Бан через систему тікетів")
        await self.log_action("Бан", f"Забанено: {member.mention}\nРежим: {data.get('type', '-')}", discord.Color.red(), moderator=itx.user)
        await itx.channel.delete()
        await self.mark_ticket_safe(itx.channel_id, "banned")

    async def log_action(self, title, desc, color, *, moderator):
        log_ch = self.bot.get_channel(MODLOG_CHAN)
        if log_ch is None:
            log_ch = await self.bot.fetch_channel(MODLOG_CHAN)
        e = discord.Embed(
            title=title,
            description=f"Модератор: {moderator.mention}\n{desc}",
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        await log_ch.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

async def setup(bot: commands.Bot):
    await bot.add_cog(VitalnijCog(bot))

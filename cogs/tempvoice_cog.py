# -*- coding: utf-8 -*-
# cogs/tempvoice_cog.py

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.http import Route

from data.mongo_store import get_database


STATE_COLLECTION = "tempvoice_state"
STATE_DOCUMENT_ID = "main"
STATUS_MAX_LENGTH = 500
TEMP_VOICE_CATEGORY_ID = 1323454228261245008
TEMPLATE_VOICE_CHANNEL_ID = 1323462752504778793
ALLOWED_TEMPVOICE_ROLE_IDS = {1383410423704846396, 1375070910138028044, 1323454517664157736}


class CreateVoiceModal(discord.ui.Modal):
    def __init__(self, cog: "TempVoiceCog", member: discord.Member) -> None:
        super().__init__(title="Створити голосовий канал", timeout=300)

        self.cog = cog
        self.member_id = member.id
        self.guild_id = member.guild.id

        self.channel_name = discord.ui.TextInput(
            label="Назва каналу",
            placeholder="Наприклад: Фарм гільдії",
            default=f"{member.display_name}",
            min_length=1,
            max_length=100,
            required=True,
        )
        self.channel_status = discord.ui.TextInput(
            label="Статус каналу",
            placeholder="Наприклад: Ми зайняті, не турбувати",
            style=discord.TextStyle.paragraph,
            max_length=STATUS_MAX_LENGTH,
            required=False,
        )
        self.user_limit = discord.ui.TextInput(
            label="Кількість людей",
            placeholder="0 = без ліміту, або число 1-99",
            default="0",
            min_length=1,
            max_length=2,
            required=True,
        )

        self.add_item(self.channel_name)
        self.add_item(self.channel_status)
        self.add_item(self.user_limit)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = self.cog.bot.get_guild(self.guild_id)
        if guild is None:
            await interaction.response.send_message("Не вдалося знайти сервер.", ephemeral=True)
            return

        member = guild.get_member(self.member_id)
        if member is None:
            await interaction.response.send_message("Не вдалося знайти користувача.", ephemeral=True)
            return

        name = str(self.channel_name.value).strip()
        status = str(self.channel_status.value or "").strip()
        raw_limit = str(self.user_limit.value).strip()

        try:
            limit = int(raw_limit)
        except ValueError:
            await interaction.response.send_message(
                "Кількість людей має бути числом від 0 до 99.",
                ephemeral=True,
            )
            return

        if not 0 <= limit <= 99:
            await interaction.response.send_message(
                "Кількість людей має бути від 0 до 99.",
                ephemeral=True,
            )
            return

        await self.cog.create_room(
            interaction=interaction,
            member=member,
            name=name,
            status=status,
            user_limit=limit,
        )


class TempVoiceCog(commands.Cog):
    voice = app_commands.Group(
        name="voice",
        description="Тимчасові голосові кімнати",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._lock = asyncio.Lock()
        self._state = {"channels": {}}
        self._state_loaded = False
        self._audit_recovery_at = 0.0
        self.cleanup_task.start()

    def cog_unload(self) -> None:
        self.cleanup_task.cancel()

    def _load_state(self) -> dict:
        doc = get_database()[STATE_COLLECTION].find_one({"_id": STATE_DOCUMENT_ID})
        raw = doc.get("data", {}) if doc else {}

        if not isinstance(raw, dict):
            raw = {}

        channels = raw.get("channels", {})

        clean_channels: dict[str, int] = {}
        if isinstance(channels, dict):
            for channel_id, owner_id in channels.items():
                try:
                    clean_channels[str(int(channel_id))] = int(owner_id)
                except (TypeError, ValueError):
                    continue

        return {"channels": clean_channels}

    async def _ensure_state(self) -> bool:
        if self._state_loaded:
            return True
        try:
            self._state = await asyncio.to_thread(self._load_state)
            self._state_loaded = True
            print(f"[TEMPVOICE][STATE] loaded={len(self.channels)}")
            return True
        except Exception as error:
            print(f"[TEMPVOICE][STATE][ERROR] {type(error).__name__}")
            return False

    async def _store_channel(self, channel_id: int, owner_id: int) -> bool:
        try:
            await asyncio.to_thread(
                get_database()[STATE_COLLECTION].update_one,
                {"_id": STATE_DOCUMENT_ID},
                {"$set": {f"data.channels.{channel_id}": owner_id,
                          "updated_at": datetime.now(timezone.utc)}},
                upsert=True,
            )
            self.channels[str(channel_id)] = owner_id
            return True
        except Exception as error:
            print(f"[TEMPVOICE][STATE][ERROR] save channel={channel_id}: {type(error).__name__}")
            return False

    async def _forget_channel(self, channel_id: int) -> None:
        try:
            await asyncio.to_thread(
                get_database()[STATE_COLLECTION].update_one,
                {"_id": STATE_DOCUMENT_ID},
                {"$unset": {f"data.channels.{channel_id}": ""},
                 "$set": {"updated_at": datetime.now(timezone.utc)}},
            )
        except Exception as error:
            print(f"[TEMPVOICE][STATE][ERROR] forget channel={channel_id}: {type(error).__name__}")
            return
        self.channels.pop(str(channel_id), None)

    @staticmethod
    def _empty(channel: discord.VoiceChannel) -> bool:
        return not channel.members and not channel.voice_states

    @property
    def channels(self) -> dict[str, int]:
        channels = self._state.setdefault("channels", {})
        if not isinstance(channels, dict):
            channels = {}
            self._state["channels"] = channels
        return channels

    def _can_create_tempvoice(self, member: discord.Member) -> bool:
        return any(role.id in ALLOWED_TEMPVOICE_ROLE_IDS for role in member.roles)

    def _get_template_voice(self, guild: discord.Guild) -> Optional[discord.VoiceChannel]:
        channel = guild.get_channel(TEMPLATE_VOICE_CHANNEL_ID)
        return channel if isinstance(channel, discord.VoiceChannel) else None

    def _get_category(self, guild: discord.Guild) -> Optional[discord.CategoryChannel]:
        channel = guild.get_channel(TEMP_VOICE_CATEGORY_ID)
        return channel if isinstance(channel, discord.CategoryChannel) else None

    def _owner_id_for(self, channel_id: int) -> Optional[int]:
        value = self.channels.get(str(channel_id))
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _find_owned_channel(
        self,
        guild: discord.Guild,
        owner_id: int,
    ) -> Optional[discord.VoiceChannel]:
        for channel_id, mapped_owner_id in list(self.channels.items()):
            try:
                if int(mapped_owner_id) != owner_id:
                    continue
                channel = guild.get_channel(int(channel_id))
            except (TypeError, ValueError):
                continue

            if isinstance(channel, discord.VoiceChannel):
                return channel

        return None

    def _is_temp_channel(self, channel: Optional[discord.abc.GuildChannel]) -> bool:
        return isinstance(channel, discord.VoiceChannel) and str(channel.id) in self.channels

    async def _set_voice_status(
        self,
        channel: discord.VoiceChannel,
        status: str,
    ) -> bool:
        try:
            await self.bot.http.request(
                Route(
                    "PUT",
                    "/channels/{channel_id}/voice-status",
                    channel_id=channel.id,
                ),
                json={"status": status or None},
                reason="Temporary voice status changed",
            )
            return True
        except (discord.Forbidden, discord.HTTPException) as error:
            print(
                f"[TEMPVOICE][STATUS][ERROR] channel={channel.id} "
                f"{type(error).__name__}: {error}"
            )
            return False

    async def _delete_temp_channel(
        self,
        channel: discord.VoiceChannel,
        *,
        reason: str,
    ) -> None:
        channel_id = channel.id

        try:
            await channel.delete(reason=reason)
            print(f"[TEMPVOICE][DELETE] channel={channel_id} reason={reason}")
        except discord.NotFound:
            pass
        except (discord.Forbidden, discord.HTTPException) as error:
            print(
                f"[TEMPVOICE][DELETE][ERROR] channel={channel_id} "
                f"{type(error).__name__}: {error}"
            )
            return

        await self._forget_channel(channel_id)

    async def create_room(
        self,
        *,
        interaction: discord.Interaction,
        member: discord.Member,
        name: str,
        status: str,
        user_limit: int,
    ) -> None:
        if not member.voice or not member.voice.channel:
            await interaction.response.send_message(
                "Спочатку зайди в будь-який голосовий канал, а потім створи свою кімнату.",
                ephemeral=True,
            )
            return

        category = self._get_category(member.guild)
        if category is None:
            await interaction.response.send_message(
                "Не вдалося знайти категорію `☙~°·.*♬♪Голосові канали♪♬*.·°~❧`.",
                ephemeral=True,
            )
            return

        template = self._get_template_voice(member.guild)
        if template is None:
            await interaction.response.send_message(
                "Не вдалося знайти шаблонний голосовий канал.",
                ephemeral=True,
            )
            return

        async with self._lock:
            if not await self._ensure_state():
                await interaction.response.send_message(
                    "База тимчасових кімнат недоступна. Спробуй пізніше.", ephemeral=True,
                )
                return
            existing = self._find_owned_channel(member.guild, member.id)
            if existing is not None:
                await interaction.response.send_message(
                    f"У тебе вже є тимчасова кімната: {existing.mention}",
                    ephemeral=True,
                )
                return

            # Копіюємо налаштування та права з шаблонного voice-каналу.
            overwrites = dict(template.overwrites)

            # Автор отримує право зайти у власну кімнату та керувати нею.
            overwrites[member] = discord.PermissionOverwrite(
                view_channel=True,
                connect=True,
                speak=True,
                stream=True,
                use_voice_activation=True,
                move_members=True,
                mute_members=True,
                deafen_members=True,
                manage_channels=True,
            )

            try:
                channel = await member.guild.create_voice_channel(
                    name=name[:100],
                    category=category,
                    overwrites=overwrites,
                    bitrate=template.bitrate,
                    user_limit=user_limit,
                    rtc_region=template.rtc_region,
                    video_quality_mode=template.video_quality_mode,
                    reason=f"Temporary voice created by {member} ({member.id})",
                )
            except (discord.Forbidden, discord.HTTPException) as error:
                print(
                    f"[TEMPVOICE][CREATE][ERROR] user={member.id} "
                    f"{type(error).__name__}: {error}"
                )
                await interaction.response.send_message(
                    "Не вдалося створити голосову кімнату. Перевір права бота.",
                    ephemeral=True,
                )
                return

            if not await self._store_channel(channel.id, member.id):
                await self._delete_temp_channel(channel, reason="Temporary voice state could not be saved")
                await interaction.response.send_message(
                    "Не вдалося зберегти кімнату в базі. Спробуй пізніше.", ephemeral=True,
                )
                return

            status_ok = True
            if status:
                status_ok = await self._set_voice_status(channel, status)

            try:
                await member.move_to(channel, reason="Move owner to temporary voice room")
            except (discord.Forbidden, discord.HTTPException) as error:
                print(
                    f"[TEMPVOICE][MOVE][ERROR] user={member.id} channel={channel.id} "
                    f"{type(error).__name__}: {error}"
                )
                await self._delete_temp_channel(
                    channel,
                    reason="Could not move temporary voice owner",
                )
                await interaction.response.send_message(
                    "Канал створився, але бот не зміг перенести тебе в нього, "
                    "тому кімнату видалено.",
                    ephemeral=True,
                )
                return

        limit_text = "без ліміту" if user_limit == 0 else str(user_limit)
        status_text = status if status else "без статусу"
        warning = ""

        if status and not status_ok:
            warning = (
                "\n\nСтатус не встановився. Боту потрібні права "
                "`Set Voice Channel Status` і `Manage Channels`."
            )

        await interaction.response.send_message(
            f"Створено {channel.mention}\n"
            f"Статус: **{status_text}**\n"
            f"Ліміт: **{limit_text}**"
            f"{warning}",
            ephemeral=True,
        )

    async def _require_owner_channel(
        self,
        interaction: discord.Interaction,
    ) -> Optional[discord.VoiceChannel]:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Цю команду можна використовувати тільки на сервері.",
                ephemeral=True,
            )
            return None

        member = interaction.user
        if not member.voice or not isinstance(member.voice.channel, discord.VoiceChannel):
            await interaction.response.send_message(
                "Ти маєш бути у своїй тимчасовій голосовій кімнаті.",
                ephemeral=True,
            )
            return None

        channel = member.voice.channel
        if self._owner_id_for(channel.id) != member.id:
            await interaction.response.send_message(
                "Цією кімнатою може керувати тільки її автор.",
                ephemeral=True,
            )
            return None

        return channel

    @voice.command(name="help", description="Показати інструкцію по тимчасових голосових кімнатах")
    async def voice_help(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="Тимчасові голосові кімнати",
            description=(
                "Тут ти можеш створити власну тимчасову голосову кімнату.\n\n"
                "**Як створити кімнату**\n"
                "1. Зайди в будь-який голосовий канал.\n"
                "2. Використай команду `/voice create`.\n"
                "3. У формі вкажи назву кімнати, статус і кількість місць.\n"
                "4. Бот створить кімнату в категорії голосових і перенесе тебе туди.\n\n"
                "**Команди**\n"
                "• `/voice create` - створити кімнату\n"
                "• `/voice name` - змінити назву\n"
                "• `/voice status` - змінити статус\n"
                "• `/voice limit` - змінити кількість місць\n"
                "• `/voice delete` - видалити кімнату вручну\n"
                "• `/voice help` - показати цю інструкцію\n\n"
                "**Важливо**\n"
                "Кімната існує, поки в ній є хоча б одна людина. "
                "Коли останній учасник виходить або переходить в інший голосовий канал, "
                "тимчасова кімната автоматично видаляється."
            ),
            color=0x1F2427,
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @voice.command(name="create", description="Створити свою тимчасову голосову кімнату")
    async def voice_create(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Цю команду можна використовувати тільки на сервері.",
                ephemeral=True,
            )
            return

        if not self._can_create_tempvoice(interaction.user):
            await interaction.response.send_message(
                "У тебе немає доступу до створення тимчасових голосових кімнат.",
                ephemeral=True,
            )
            return

        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "Спочатку зайди в будь-який голосовий канал.",
                ephemeral=True,
            )
            return

        existing = self._find_owned_channel(interaction.guild, interaction.user.id)
        if existing is not None:
            await interaction.response.send_message(
                f"У тебе вже є тимчасова кімната: {existing.mention}",
                ephemeral=True,
            )
            return

        if self._get_category(interaction.guild) is None:
            await interaction.response.send_message(
                "Не вдалося знайти категорію `☙~°·.*♬♪Голосові канали♪♬*.·°~❧`.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(CreateVoiceModal(self, interaction.user))

    @voice.command(name="name", description="Змінити назву своєї кімнати")
    @app_commands.describe(name="Нова назва")
    async def voice_name(self, interaction: discord.Interaction, name: str) -> None:
        channel = await self._require_owner_channel(interaction)
        if channel is None:
            return

        name = name.strip()
        if not name:
            await interaction.response.send_message("Назва не може бути порожньою.", ephemeral=True)
            return

        try:
            await channel.edit(
                name=name[:100],
                reason=f"Temporary voice renamed by {interaction.user}",
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("Не вдалося змінити назву.", ephemeral=True)
            return

        await interaction.response.send_message(
            f"Назву змінено на **{name[:100]}**.",
            ephemeral=True,
        )

    @voice.command(name="status", description="Змінити статус своєї кімнати")
    @app_commands.describe(status="Текст статусу. Вкажи '-' щоб прибрати статус")
    async def voice_status(self, interaction: discord.Interaction, status: str) -> None:
        channel = await self._require_owner_channel(interaction)
        if channel is None:
            return

        status = status.strip()
        if status == "-":
            status = ""

        if len(status) > STATUS_MAX_LENGTH:
            await interaction.response.send_message(
                f"Статус може містити максимум {STATUS_MAX_LENGTH} символів.",
                ephemeral=True,
            )
            return

        ok = await self._set_voice_status(channel, status)
        if not ok:
            await interaction.response.send_message(
                "Не вдалося змінити статус. Перевір права бота "
                "`Set Voice Channel Status` і `Manage Channels`.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Статус прибрано." if not status else f"Статус змінено на: **{status}**",
            ephemeral=True,
        )

    @voice.command(name="limit", description="Змінити кількість місць у своїй кімнаті")
    @app_commands.describe(limit="0 = без ліміту, або число 1-99")
    async def voice_limit(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 0, 99],
    ) -> None:
        channel = await self._require_owner_channel(interaction)
        if channel is None:
            return

        try:
            await channel.edit(
                user_limit=limit,
                reason=f"Temporary voice limit changed by {interaction.user}",
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("Не вдалося змінити ліміт.", ephemeral=True)
            return

        text_limit = "без ліміту" if limit == 0 else str(limit)
        await interaction.response.send_message(
            f"Новий ліміт: **{text_limit}**.",
            ephemeral=True,
        )

    @voice.command(name="delete", description="Видалити свою кімнату зараз")
    async def voice_delete(self, interaction: discord.Interaction) -> None:
        channel = await self._require_owner_channel(interaction)
        if channel is None:
            return

        await interaction.response.defer(ephemeral=True)
        await self._delete_temp_channel(
            channel,
            reason=f"Temporary voice deleted by owner {interaction.user}",
        )
        await interaction.followup.send("Кімнату видалено.", ephemeral=True)

    async def _recover_from_audit(self, guild: discord.Guild) -> None:
        """Recover only rooms provably created by this bot, never by name alone."""
        category = self._get_category(guild)
        if category is None or self.bot.user is None:
            return
        unknown = {
            ch.id: ch for ch in category.voice_channels
            if ch.id != TEMPLATE_VOICE_CHANNEL_ID and not self._is_temp_channel(ch)
        }
        if not unknown:
            return
        try:
            async for entry in guild.audit_logs(
                limit=500,
                action=discord.AuditLogAction.channel_create,
                user=self.bot.user,
            ):
                channel_id = getattr(entry.target, "id", None)
                if channel_id not in unknown:
                    continue
                match = re.fullmatch(r"Temporary voice created by .* \((\d+)\)", entry.reason or "")
                if not match:
                    continue
                if await self._store_channel(channel_id, int(match.group(1))):
                    print(f"[TEMPVOICE][RECOVER] channel={channel_id}")
                    unknown.pop(channel_id, None)
                if not unknown:
                    break
        except discord.HTTPException as error:
            print(f"[TEMPVOICE][RECOVER][ERROR] {type(error).__name__}")

    @tasks.loop(seconds=30)
    async def cleanup_task(self) -> None:
        if not self.bot.is_ready():
            return
        async with self._lock:
            if not await self._ensure_state():
                return
            for guild in self.bot.guilds:
                if guild.unavailable or self._get_category(guild) is None:
                    continue
                now = asyncio.get_running_loop().time()
                if now >= self._audit_recovery_at:
                    await self._recover_from_audit(guild)
                    self._audit_recovery_at = now + 300
                for channel_id in list(self.channels):
                    cid = int(channel_id)
                    if cid == TEMPLATE_VOICE_CHANNEL_ID:
                        continue
                    channel = guild.get_channel(cid)
                    if not isinstance(channel, discord.VoiceChannel):
                        # Do not infer deletion from an incomplete cache.
                        try:
                            channel = await guild.fetch_channel(cid)
                        except discord.NotFound:
                            await self._forget_channel(cid)
                            continue
                        except discord.HTTPException:
                            continue
                    if isinstance(channel, discord.VoiceChannel) and channel.guild.id == guild.id and self._empty(channel):
                        await self._delete_temp_channel(channel, reason="Temporary voice is empty (periodic cleanup)")

    @cleanup_task.before_loop
    async def before_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if before.channel == after.channel:
            return
        before_channel = before.channel
        if not isinstance(before_channel, discord.VoiceChannel):
            return
        if not self._is_temp_channel(before_channel) or before_channel.id == TEMPLATE_VOICE_CHANNEL_ID:
            return
        if not self._empty(before_channel):
            return
        await asyncio.sleep(2)
        async with self._lock:
            current = member.guild.get_channel(before_channel.id)
            if self._is_temp_channel(current) and self._empty(current):
                await self._delete_temp_channel(current, reason="Temporary voice became empty")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoiceCog(bot))

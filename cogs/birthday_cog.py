"""Silent Concierge: Discord birthday reminders, persisted in MongoDB.
Requires discord.py >= 2.4, pymongo >= 4.13, Python >= 3.10.
Load as cogs.birthday_cog. No JSON or other local data files.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import json
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError

log = logging.getLogger(__name__)
SOURCE_CHANNEL_ID = 1407676902465998929
ROLE_ID = 1375070910138028044
LONDON = ZoneInfo("Europe/London")
# OCR runs out of process to release its model memory after each screenshot.
# Only the ASCII username is needed, never the screenshot's full contents.
OCR_SCRIPT = r"""
import io
import json
import sys
import numpy as np
from PIL import Image
from rapidocr import RapidOCR

Image.MAX_IMAGE_PIXELS = 16000000
with Image.open(io.BytesIO(sys.stdin.buffer.read())) as im:
    if im.width * im.height > 16000000:
        raise ValueError("Image too large")
    im = im.convert("RGB")
    im.thumbnail((1200, 1200))
    image = np.asarray(im)[:, :, ::-1].copy()
engine = RapidOCR(params={
    "Global.use_cls": False,
    "Global.max_side_len": 1200,
    "EngineConfig.onnxruntime.intra_op_num_threads": 1,
    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
})
result = engine(image)
texts = result.txts if result.txts is not None else ()
scores = result.scores if result.scores is not None else ()
print(json.dumps([[str(t), float(s)] for t, s in zip(texts, scores)]))
"""
MONTHS_UA = ("січня", "лютого", "березня", "квітня", "травня", "червня",
             "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")
MONTH_GROUPS = (
    "січня січень января январь january jan січ янв",
    "лютого лютий февраля февраль february feb лют фев",
    "березня березень марта март march mar бер мар",
    "квітня квітень апреля апрель april apr квіт апр",
    "травня травень мая май may трав",
    "червня червень июня июнь june jun черв июн",
    "липня липень июля июль july jul лип июл",
    "серпня серпень августа август august aug серп авг",
    "вересня вересень сентября сентябрь september sept sep вер сен",
    "жовтня жовтень октября октябрь october oct жовт окт",
    "листопада листопад ноября ноябрь november nov лист ноя",
    "грудня грудень декабря декабрь december dec груд дек",
)
MONTH_LOOKUP = {word: i for i, words in enumerate(MONTH_GROUPS, 1)
                for word in words.split()}
MONTH_PATTERN = "|".join(map(re.escape, sorted(MONTH_LOOKUP, key=len, reverse=True)))
# Day/month convention for all numeric dates; optional 2- or 4-digit year.
DATE_RE = re.compile(
    rf"(?<![\w\d])(?P<day>\d{{1,2}})\s*(?:"
    rf"(?P<sep>[./-])\s*(?P<num>\d{{1,2}})"
    rf"(?:\s*(?P=sep)\s*(?P<year>\d{{4}}|\d{{2}})(?!\d))?(?!\d)"
    rf"|\s+(?P<word>{MONTH_PATTERN})(?![\w])"
    rf"(?:\.?\s+(?P<wordyear>\d{{4}}|\d{{2}})(?!\d))?"
    rf")", re.IGNORECASE
)
SELF_RE = re.compile(r"^(?:мій\s+др|моє\s+др|мій\s+день\s+народження|у\s+мене|в\s+мене|"
                     r"я|мені|моя\s+дата|мой\s+др|у\s+меня|мой\s+день\s+рождения|"
                     r"my\s+birthday|my\s+bday|др|дн|birthday|bday|хех+|хаха+|ахах+)$", re.I)
SELF_AFTER_RE = re.compile(r"^(?:а\s+)?(?:мене|мені|у\s+мене|в\s+мене|у\s+меня|"
                           r"мне|меня|я\b|my\s+birthday\b|i\s+am\b)", re.I)
CHAT_RE = re.compile(r"(?:[!?…]|\b(?:сьогодні|завтра|вчора|позавчора|мабуть|можливо|"
                     r"здається|не\s+пам[’']ятаю|не\s+знаю|приблизно|думаю|привіт|"
                     r"вітаю|поздравляю|сегодня|завтра|вчера)\b)", re.I)
MENTION_RE = re.compile(r"<@!?(\d+)>$")
PROFILE_ID_RE = re.compile(r"(?:https://(?:www\.)?discord\.com/users/)?(\d{17,20})$", re.I)
USERNAME_RE = re.compile(r"@?([a-z0-9_.]{2,32})$", re.I)


def parse_profile_hint(value):
    value = value.strip().strip('`').strip()
    match = PROFILE_ID_RE.fullmatch(value) or MENTION_RE.fullmatch(value)
    if match:
        return {'id': int(match[1])}
    match = USERNAME_RE.fullmatch(value)
    if match:
        return {'username': match[1].casefold()}
    return None


def resolve_profile_hint(guild, hint):
    if not hint:
        return None
    if hint.get('id'):
        member = guild.get_member(hint['id'])
        return member if member and not member.bot else None
    if not guild.chunked:
        return None
    matches = [m for m in guild.members if not m.bot and m.name.casefold() == hint.get('username')]
    return matches[0] if len(matches) == 1 else None


def utcnow():
    return datetime.now(timezone.utc)


def clean(text):
    return text.strip(" \t\r\n-\u2013\u2014:;,.!?…/\\=|*_")


def key(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[^\W_]+", text, re.UNICODE))


def parse_date(match):
    day = int(match['day'])
    month = int(match['num']) if match['num'] else MONTH_LOOKUP[match['word'].casefold()]
    # Leap year permits 29 February; actual occurrence is determined separately.
    date(2000, month, day)
    return day, month


def parse_message(content, author_id, author_name, mentions=None):
    """Return (entries, review). Each line is interpreted independently."""
    entries, review = [], []
    mentions = mentions or {}
    for line_no, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(('!', '/', 'http://', 'https://', '```')):
            continue
        # Remove Markdown bullet prefix; do not remove digits or date punctuation.
        line = re.sub(r"^[-*•]\s+", "", line)
        # A plain username or copied Discord ID after | does not ping anyone.
        profile_hint = None
        if '|' in line:
            body, suffix = line.rsplit('|', 1)
            if DATE_RE.search(body):
                profile_hint = parse_profile_hint(suffix)
                if profile_hint:
                    line = body.strip()
        matches = list(DATE_RE.finditer(line))
        if not matches:
            continue
        if len(matches) != 1:
            review.append({'line': line_no, 'text': raw, 'reason': 'Декілька дат у рядку'})
            continue
        m = matches[0]
        try:
            day, month = parse_date(m)
        except ValueError:
            review.append({'line': line_no, 'text': raw, 'reason': 'Некоректна дата'})
            continue
        before = clean(line[:m.start()])
        after = clean(line[m.end():])
        # Parenthesis used as a smiley, e.g. "8/11) а мене вже ковбасить".
        after = after.lstrip(') ').strip()
        before = before.rstrip('( ').strip()
        self_before = not before or bool(SELF_RE.fullmatch(before))
        self_after = bool(SELF_AFTER_RE.match(after)) if after else False
        member_id = None
        if self_before and (not after or self_after):
            name, member_id = author_name, author_id
        elif self_before and after and not self_after:
            name = after
        elif before and not after:
            name = before
        else:
            review.append({'line': line_no, 'text': raw, 'reason': 'Текст з обох боків дати'})
            continue
        mention = MENTION_RE.fullmatch(name)
        if mention:
            member_id = int(mention[1])
            name = mentions.get(member_id, f'Учасник {member_id}')
        elif member_id is None and (CHAT_RE.search(name) or len(name.split()) > 6
                                    or len(name) > 100 or not key(name)
                                    or re.fullmatch(r'[\d\W]+', name)):
            review.append({'line': line_no, 'text': raw, 'reason': 'Ім’я потребує перевірки'})
            continue
        entries.append({'day': day, 'month': month, 'name': name,
                        'name_key': key(name), 'member_id': member_id, 'line': line_no,
                        'year_text': m['year'] or m['wordyear'],
                        'profile_hint': profile_hint})
    return entries, review


def date_label(day, month):
    return f'{day} {MONTHS_UA[month - 1]}'


def safe(text):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(text)))


class BirthdayCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.source_id = SOURCE_CHANNEL_ID
        self.target_id = int(os.getenv('BIRTHDAY_REMINDER_CHANNEL_ID') or SOURCE_CHANNEL_ID)
        self.role_id = ROLE_ID
        self.hour = int(os.getenv('BIRTHDAY_REMINDER_HOUR', '9'))
        if not 0 <= self.hour <= 23:
            raise ValueError('BIRTHDAY_REMINDER_HOUR must be 0..23')
        # Reuse the bot's existing Mongo database when explicitly exposed.
        existing_db = getattr(bot, 'mongo_db', None)
        self.client = None
        if existing_db is not None:
            self.db = existing_db
        else:
            uri = os.getenv('MONGODB_URL') or os.getenv('MONGODB_URI') or os.getenv('MONGO_URI') or os.getenv('MONGO_URL')
            if not uri:
                raise RuntimeError('Set MONGODB_URL (or MONGODB_URI/MONGO_URI/MONGO_URL) in the bot environment')
            self.client = AsyncMongoClient(uri, serverSelectionTimeoutMS=10000, tz_aware=True)
            db_name = os.getenv('MONGODB_DATABASE') or os.getenv('MONGODB_DB') or os.getenv('MONGO_DB') or os.getenv('MONGO_DB_NAME') or 'silentconcierge'
            self.db = self.client.get_database(db_name.strip() or 'silentconcierge')
        self.sources = self.db['birthday_sources']
        self.aliases = self.db['birthday_aliases']
        self.receipts = self.db['birthday_reminders']
        self.meta = self.db['birthday_meta']
        self.member_links = self.db['birthday_member_links']
        self.ocr_cache = self.db['birthday_ocr_cache']
        self.lock = asyncio.Lock()

    async def cog_load(self):
        if not self.bot.intents.message_content:
            raise RuntimeError('BirthdayCog requires Message Content Intent')
        await self.sources.create_index([('channel_id', 1), ('scan_id', 1)])
        await self.aliases.create_index('channel_id')
        await self.member_links.create_index('channel_id')
        await self.ocr_cache.create_index('channel_id')
        await self.receipts.create_index([('channel_id', 1), ('status', 1)])
        self.worker.start()

    async def cog_unload(self):
        self.worker.cancel()
        async with self.lock:
            if self.client is not None:
                await self.client.close()

    async def channel(self, channel_id):
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError(f'BirthdayCog: {channel_id} is not a guild text channel')
        return channel

    @staticmethod
    def member_index(guild):
        """Index exact names and pipe-separated guild nickname components."""
        index = {}
        for member in guild.members:
            if member.bot:
                continue
            names = {member.name, member.display_name, member.global_name or ''}
            if member.nick:
                names.add(member.nick)
                # Common guild format: [SC] Nick | Ім'я
                for part in member.nick.split('|'):
                    names.add(re.sub(r'^\s*\[[^\]]+\]\s*', '', part))
            for name in names:
                normalized = key(name)
                if normalized:
                    index.setdefault(normalized, set()).add(member.id)
        return index

    @staticmethod
    def suggested_members(name, guild, index):
        """Suggest partial matches without automatically assigning their IDs."""
        query = key(name)
        words = {w for w in query.split() if len(w) >= 3}
        scores = {}
        for candidate, ids in index.items():
            parts = set(candidate.split())
            common = words & parts
            prefix = any(min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a))
                         for a in words for b in parts if a != b)
            score = (100 if query == candidate else 0) + 20 * len(common) + (5 if prefix else 0)
            if score:
                for user_id in ids:
                    scores[user_id] = max(scores.get(user_id, 0), score)
        ordered = sorted(scores, key=lambda uid: (-scores[uid], uid))
        return [m for uid in ordered if (m := guild.get_member(uid)) is not None][:5]

    @staticmethod
    def person_label(entry):
        member_id = entry.get('profile_member_id')
        if member_id:
            return f'<@{member_id}>'
        return f"{safe(entry['name'])} (Discord-профіль не підтверджено)"

    @staticmethod
    def image_attachments(message):
        return [a for a in message.attachments
                if (a.content_type or '').split(';')[0] in
                ('image/png', 'image/jpeg', 'image/webp') or
                a.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))]

    async def screenshot_matches(self, attachment, guild, budget):
        """Return (matched exact usernames, completed); cache IDs only."""
        cache_id = str(attachment.id)
        cached = await self.ocr_cache.find_one({'_id': cache_id})
        if cached:
            if cached.get('status') == 'done':
                return set(cached.get('member_ids', [])), True
            retry = cached.get('retry_at')
            if retry:
                if retry.tzinfo is None:
                    retry = retry.replace(tzinfo=timezone.utc)
                if retry > utcnow():
                    return set(), False
        if not guild.chunked or budget[0] <= 0:
            return set(), False
        if attachment.size > 8 * 1024 * 1024:
            return set(), True
        budget[0] -= 1
        proc = None
        try:
            data = await asyncio.wait_for(attachment.read(), timeout=20)
            if len(data) > 8 * 1024 * 1024:
                return set(), True
            proc = await asyncio.create_subprocess_exec(
                sys.executable, '-c', OCR_SCRIPT,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'})
            stdout, _ = await asyncio.wait_for(proc.communicate(data), timeout=90)
            if proc.returncode:
                raise RuntimeError(f'OCR subprocess exit {proc.returncode}')
            lines = json.loads(stdout.decode('utf-8').strip().splitlines()[-1])
            usernames = {m.name.casefold(): m.id for m in guild.members if not m.bot}
            ids = set()
            for line, confidence in lines:
                # A complete high-confidence username line, not an arbitrary word in prose.
                value = line.strip().removeprefix('@').casefold()
                if confidence >= 0.90 and len(value) >= 4 and USERNAME_RE.fullmatch(value):
                    if value in usernames:
                        ids.add(usernames[value])
            await self.ocr_cache.replace_one({'_id': cache_id}, {
                '_id': cache_id, 'channel_id': self.source_id,
                'status': 'done', 'member_ids': sorted(ids), 'updated_at': utcnow(),
            }, upsert=True)
            return ids, True
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        except Exception as exc:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            log.warning('BirthdayCog OCR failed for attachment %s: %s', cache_id, type(exc).__name__)
            await self.ocr_cache.replace_one({'_id': cache_id}, {
                '_id': cache_id, 'channel_id': self.source_id, 'status': 'retry',
                'retry_at': utcnow() + timedelta(minutes=30),
            }, upsert=True)
            return set(), False

    async def apply_screenshots(self, entry, message, guild, budget):
        # Do not replace a direct mention, self-date, or explicit username/ID.
        if entry.get('member_id') or entry.get('profile_hint'):
            return
        ids = set(entry.get('ocr_candidate_ids', []))
        complete = entry.get('ocr_complete', True)
        for attachment in self.image_attachments(message):
            matches, done = await self.screenshot_matches(attachment, guild, budget)
            ids.update(matches)
            complete = complete and done
        # Staff often include a screenshot of their own original birthday post.
        # Their own profile is not a candidate for somebody else's date.
        ids.discard(message.author.id)
        entry['ocr_candidate_ids'] = sorted(ids)
        entry['ocr_complete'] = complete
        entry['ocr_member_id'] = next(iter(ids)) if complete and len(ids) == 1 else None

    async def scan(self):
        """Full reconciliation; do not delete stale rows after a failed history scan."""
        channel = await self.channel(self.source_id)
        me = channel.guild.me
        if me is None:
            raise RuntimeError('Cannot identify bot member')
        perms = channel.permissions_for(me)
        if not (perms.view_channel and perms.read_message_history):
            raise RuntimeError('Missing View Channel / Read Message History')
        if not channel.guild.chunked and self.bot.intents.members:
            try:
                await channel.guild.chunk(cache=True)
            except (discord.HTTPException, asyncio.TimeoutError):
                log.warning('BirthdayCog: member cache is incomplete; automatic name matching skipped')
        index = self.member_index(channel.guild) if channel.guild.chunked else {}
        scan_id = uuid.uuid4().hex
        count, flagged = 0, 0
        ocr_budget = [3]
        pending_by_author = {}
        pending_by_message = {}
        async for message in channel.history(limit=None, oldest_first=True):
            if message.author.bot or message.webhook_id:
                continue
            entries, review = parse_message(message.content, message.author.id,
                                            message.author.display_name,
                                            {u.id: u.display_name for u in message.mentions})
            attachments = self.image_attachments(message)
            if len(entries) == 1:
                if attachments:
                    await self.apply_screenshots(entries[0], message, channel.guild, ocr_budget)
                pending = {'id': str(message.id), 'entry': entries[0],
                           'author': message.author.id, 'time': message.created_at}
                pending_by_author[message.author.id] = pending
                pending_by_message[message.id] = pending
            elif entries:
                # Multiple birthdays cannot be linked safely to an unspecified screenshot.
                pending_by_author.pop(message.author.id, None)
                if attachments:
                    review.append({'line': 0, 'text': 'Скріншот з кількома датами',
                                   'reason': 'Неможливо визначити, чий профіль'})
            elif attachments:
                ref = message.reference
                pending = pending_by_message.get(ref.message_id) if ref and ref.message_id else None
                if pending is None:
                    pending = pending_by_author.get(message.author.id)
                    if pending and message.created_at - pending['time'] > timedelta(minutes=10):
                        pending = None
                    # A separate uncaptioned image or image caption matching the recorded name.
                    if pending and message.content.strip() and key(message.content) != pending['entry']['name_key']:
                        pending = None
                if pending and pending['author'] == message.author.id:
                    await self.apply_screenshots(pending['entry'], message, channel.guild, ocr_budget)
                    await self.sources.update_one({'_id': pending['id'], 'scan_id': scan_id},
                                                  {'$set': {'entries': [pending['entry']]}})
                else:
                    review.append({'line': 0, 'text': 'Скріншот без однозначного запису дати',
                                   'reason': 'Додайте фото до запису або відповіддю на нього'})
            elif message.content.strip():
                pending_by_author.pop(message.author.id, None)
            for entry in entries:
                candidates = sorted(index.get(entry['name_key'], set()))
                hint = entry.get('profile_hint')
                hinted = resolve_profile_hint(channel.guild, hint)
                entry['resolved_member_id'] = (hinted.id if hinted else
                    (None if hint else (entry['member_id'] or
                    (candidates[0] if len(candidates) == 1 else None))))
                entry['candidate_member_ids'] = candidates
            if not entries and not review:
                continue
            await self.sources.replace_one({'_id': str(message.id)}, {
                '_id': str(message.id), 'channel_id': self.source_id,
                'guild_id': channel.guild.id, 'author_id': message.author.id,
                'entries': entries, 'review': review, 'scan_id': scan_id,
                'message_url': message.jump_url, 'updated_at': utcnow(),
            }, upsert=True)
            count += len(entries)
            flagged += len(review)
        # Only after successful retrieval of the entire history.
        await self.sources.delete_many({'channel_id': self.source_id, 'scan_id': {'$ne': scan_id}})
        await self.meta.update_one({'_id': f'scan:{self.source_id}'}, {'$set': {
            'last_scan_at': utcnow(), 'entry_count': count, 'review_count': flagged,
        }}, upsert=True)
        log.info('BirthdayCog scan complete: %s records, %s review items', count, flagged)
        return count, flagged

    async def collect(self):
        """Merge repeated dates/names, with administrator-confirmed aliases."""
        aliases = {}
        async for a in self.aliases.find({'channel_id': self.source_id}):
            aliases[(a['day'], a['month'], a['alias_key'])] = a
        links = {}
        async for link in self.member_links.find({'channel_id': self.source_id}):
            links[(link['day'], link['month'], link['name_key'])] = link['member_id']
        source = await self.channel(self.source_id)
        index = self.member_index(source.guild) if source.guild.chunked else {}
        unique, review = {}, []
        async for src in self.sources.find({'channel_id': self.source_id}):
            for issue in src.get('review', []):
                review.append({**issue, 'url': src['message_url']})
            for raw in src.get('entries', []):
                e = dict(raw)
                alias = aliases.get((e['day'], e['month'], e['name_key']))
                if alias:
                    e['name'] = alias['canonical_name']
                    e['name_key'] = alias['canonical_key']
                    # Alias explicitly points to the canonical name identity.
                    e['member_id'] = None
                link_id = links.get((e['day'], e['month'], e['name_key']))
                candidates = index.get(e['name_key'], set())
                if alias and not link_id:
                    link_id = links.get((e['day'], e['month'], raw['name_key']))
                hint = raw.get('profile_hint')
                hinted = resolve_profile_hint(source.guild, hint)
                if hinted and not link_id:
                    # Persist the explicitly supplied username/ID, even if the user renames later.
                    link_id = hinted.id
                    await self.member_links.update_one(
                        {'_id': f"{self.source_id}:{e['day']}:{e['month']}:{e['name_key']}"},
                        {'$setOnInsert': {'channel_id': self.source_id, 'day': e['day'],
                                          'month': e['month'], 'name_key': e['name_key'],
                                          'member_id': link_id, 'updated_at': utcnow(),
                                          'source': 'explicit_profile_hint'}}, upsert=True)
                    links[(e['day'], e['month'], e['name_key'])] = link_id
                profile_id = link_id or (hinted.id if hinted else None)
                if not profile_id and not hint:
                    ocr_id = raw.get('ocr_member_id')
                    if ocr_id and source.guild.get_member(ocr_id):
                        profile_id = ocr_id
                if not profile_id and not hint and not raw.get('ocr_candidate_ids'):
                    profile_id = e['member_id']
                    if not profile_id and len(candidates) == 1:
                        profile_id = next(iter(candidates))
                if profile_id and not source.guild.get_member(profile_id):
                    # Do not link to someone who is no longer in the guild.
                    profile_id = None
                e['profile_member_id'] = profile_id
                # Keep pre-existing receipt identities stable when a profile is linked.
                identity = f"user:{e['member_id']}" if e['member_id'] else f"name:{e['name_key']}"
                k = (e['month'], e['day'], identity)
                if k not in unique:
                    unique[k] = {**e, 'identity': identity, 'urls': [src['message_url']]}
                else:
                    unique[k]['urls'].append(src['message_url'])
                    if not unique[k].get('profile_member_id'):
                        unique[k]['profile_member_id'] = e.get('profile_member_id')
        records = sorted(unique.values(), key=lambda e: (e['month'], e['day'], e['name'].casefold()))
        return records, review

    async def notify(self):
        now = datetime.now(LONDON)
        if now.hour < self.hour:
            return
        # Send on the exact reminder day (also after 09:00 if bot restarted).
        target_date = now.date() + timedelta(days=3)
        records, _ = await self.collect()
        due = [e for e in records if (e['day'], e['month']) == (target_date.day, target_date.month)]
        if not due:
            return
        target = await self.channel(self.target_id)
        source = await self.channel(self.source_id)
        if target.guild.id != source.guild.id:
            raise RuntimeError('Reminder channel must be on the same Discord server')
        role = target.guild.get_role(self.role_id)
        if role is None:
            raise RuntimeError(f'Reminder role {self.role_id} not found')
        perms = target.permissions_for(target.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            raise RuntimeError('Missing View Channel / Send Messages / Embed Links')
        if not role.mentionable and not perms.mention_everyone:
            raise RuntimeError('Role is not mentionable and bot cannot mention it')
        for e in due:
            # A MongoDB unique _id reserves each birthday before contacting Discord.
            digest = hashlib.sha256(e['identity'].encode()).hexdigest()
            receipt_id = f'{self.source_id}:{target_date.isoformat()}:{digest}'
            claim = {'_id': receipt_id, 'channel_id': self.source_id,
                     'birthday': target_date.isoformat(), 'identity': e['identity'],
                     'name': e['name'], 'status': 'pending', 'claimed_at': utcnow()}
            try:
                await self.receipts.insert_one(claim)
            except DuplicateKeyError:
                continue
            embed = discord.Embed(title='🎂 Наближається день народження!',
                                  description=f"**Іменинник:** {self.person_label(e)}\n"
                                              f"**Дата:** {date_label(e['day'], e['month'])}\n\n"
                                              "Залишилося **3 дні**. Час підготувати привітання! 🎉",
                                  color=0xD4AF37)
            if not e.get('profile_member_id') and e.get('urls'):
                embed.add_field(name='Перевірити запис', value=f"[Оригінальне повідомлення]({e['urls'][0]})", inline=False)
            embed.set_footer(text='Silent Concierge by Myxa | Birthday Reminder')
            try:
                sent = await target.send(content=role.mention, embed=embed,
                                         allowed_mentions=discord.AllowedMentions(everyone=False,
                                             users=False, roles=[role], replied_user=False))
            except (discord.Forbidden, discord.NotFound):
                # Explicit rejection: safe to retry after permissions are fixed.
                await self.receipts.delete_one({'_id': receipt_id, 'status': 'pending'})
                raise
            except Exception:
                # Delivery might have succeeded. Keep reservation to prevent duplicate pings.
                log.exception('Birthday delivery uncertain: %s', receipt_id)
                await self.receipts.update_one({'_id': receipt_id}, {'$set': {'status': 'uncertain'}})
                continue
            await self.receipts.update_one({'_id': receipt_id}, {'$set': {
                'status': 'sent', 'discord_message_id': sent.id,
                'target_channel_id': target.id, 'sent_at': utcnow(),
            }})

    @tasks.loop(minutes=5)
    async def worker(self):
        try:
            async with self.lock:
                await self.scan()
                await self.notify()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('BirthdayCog scan/notification failed; will retry next cycle')

    @worker.before_loop
    async def before_worker(self):
        await self.bot.wait_until_ready()

    async def send_lines(self, ctx, heading, lines):
        # Send administrator reports privately; do not ping people from database text.
        chunks, current = [], heading
        for line in lines or ['Немає записів.']:
            line = line[:1700]
            if len(current) + len(line) + 1 > 1900:
                chunks.append(current)
                current = ''
            current += '\n' + line
        if current:
            chunks.append(current)
        try:
            for chunk in chunks:
                await ctx.author.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await ctx.send('Не можу надіслати звіт у DM. Дозволь особисті повідомлення від учасників сервера.')
        else:
            await ctx.send('📩 Звіт надіслано в особисті повідомлення.', delete_after=30)

    async def authorized(self, ctx):
        source = await self.channel(self.source_id)
        return ctx.guild is not None and ctx.guild.id == source.guild.id and ctx.author.guild_permissions.manage_guild

    @commands.command(name='birthdays')
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdays(self, ctx):
        if not await self.authorized(ctx):
            return
        async with self.lock:
            records, _ = await self.collect()
        await self.send_lines(ctx, f'🎂 Дні народження: {len(records)}', [
            f"{e['day']:02}.{e['month']:02} • {safe(e['name'])}" for e in records])

    @commands.command(name='birthdaycheck')
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdaycheck(self, ctx):
        if not await self.authorized(ctx):
            return
        async with self.lock:
            records, review = await self.collect()
            pending = [r async for r in self.receipts.find({'channel_id': self.source_id,
                       'status': {'$in': ['pending', 'uncertain']}})]
        lines = [f"⚠ {safe(i['reason'])}: {safe(i['text'])} | {i['url']}" for i in review]
        source = await self.channel(self.source_id)
        index = self.member_index(source.guild) if source.guild.chunked else {}
        for e in records:
            if e.get('profile_member_id'):
                continue
            lines.append(f"🔗 Не прив'язано: {e['day']:02}.{e['month']:02} {safe(e['name'])} | {e['urls'][0]}")
            screenshot_ids = e.get('ocr_candidate_ids', [])
            if screenshot_ids:
                lines.append("  Можливі профілі зі скріншота (потребують підтвердження):")
                for uid in screenshot_ids:
                    m = source.guild.get_member(uid)
                    if m:
                        lines.append(f"  {safe(m.display_name)} ({safe(m.name)}) https://discord.com/users/{uid}")
            for m in self.suggested_members(e['name'], source.guild, index):
                lines.append(f"  Можливий профіль: {safe(m.display_name)} ({safe(m.name)}) https://discord.com/users/{m.id}")
            lines.append(f"  Підтвердження: !birthdaylink {e['day']:02}.{e['month']:02} {safe(e['name'])} | Discord ID")
        # Detect possible aliases (never merge merely because the date matches).
        for index, a in enumerate(records):
            for b in records[index + 1:]:
                if (a['day'], a['month']) != (b['day'], b['month']):
                    continue
                x, y = sorted([a['name_key'], b['name_key']], key=len)
                if len(x) >= 3 and y.startswith(x):
                    lines.append(f"🔎 Можливий дубль {a['day']:02}.{a['month']:02}: "
                                 f"{safe(a['name'])} / {safe(b['name'])}")
        lines.extend(f"📨 Перевірити доставку: {r['birthday']} {safe(r['name'])} ({r['status']})" for r in pending)
        await self.send_lines(ctx, '🔎 BirthdayCog: записи для перевірки', lines)

    @commands.command(name='birthdayreload')
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdayreload(self, ctx):
        if not await self.authorized(ctx):
            return
        async with ctx.typing():
            async with self.lock:
                count, flagged = await self.scan()
                await self.notify()
        await ctx.send(f'✅ Проскановано: {count} записів з датами; {flagged} потребують перевірки.')

    @commands.command(name='birthdaylink')
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdaylink(self, ctx, *, value: str):
        """Bind an existing birthday name to a verified Discord member."""
        if not await self.authorized(ctx):
            return
        match = DATE_RE.match(value.strip())
        usage = "Формат: !birthdaylink 17.12 Kuro Миколка | username або Discord ID"
        if not match:
            return await ctx.send(usage)
        try:
            day, month = parse_date(match)
            name, mention = [clean(x) for x in value.strip()[match.end():].rsplit('|', 1)]
            hint = parse_profile_hint(mention)
            if not key(name) or not hint:
                raise ValueError()
            member = resolve_profile_hint(ctx.guild, hint)
            if not member and hint.get('id'):
                member = await ctx.guild.fetch_member(hint['id'])
            if not member or member.bot:
                raise ValueError()
        except (ValueError, discord.NotFound, discord.Forbidden):
            return await ctx.send(usage, allowed_mentions=discord.AllowedMentions.none())
        async with self.lock:
            records, _ = await self.collect()
            if not any((e['day'], e['month'], e['name_key']) == (day, month, key(name)) for e in records):
                return await ctx.send('Запис не знайдено. Перевір дату та написання імені через !birthdays.')
            await self.member_links.update_one(
                {'_id': f'{self.source_id}:{day}:{month}:{key(name)}'},
                {'$set': {'channel_id': self.source_id, 'day': day, 'month': month,
                          'name_key': key(name), 'member_id': member.id,
                          'updated_at': utcnow(), 'updated_by': ctx.author.id}},
                upsert=True)
        await ctx.send(f"✅ {safe(name)} → {safe(member.display_name)} (https://discord.com/users/{member.id})", allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name='birthdayalias')
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdayalias(self, ctx, *, value: str):
        """Example: !birthdayalias 23.01 Epic | EpicNPC"""
        if not await self.authorized(ctx):
            return
        match = DATE_RE.match(value.strip())
        if not match:
            return await ctx.send('Формат: !birthdayalias 23.01 старий нік | основний нік')
        try:
            day, month = parse_date(match)
            old, canonical = [clean(x) for x in value.strip()[match.end():].split('|', 1)]
            if not key(old) or not key(canonical) or key(old) == key(canonical):
                raise ValueError()
        except ValueError:
            return await ctx.send('Формат: !birthdayalias 23.01 старий нік | основний нік')
        async with self.lock:
            # Disallow alias chains; keep identities deterministic.
            if await self.aliases.find_one({'channel_id': self.source_id, 'day': day, 'month': month,
                                            '$or': [{'alias_key': key(canonical)}, {'canonical_key': key(old)}]}):
                return await ctx.send('Спочатку використай кінцевий основний нік, без ланцюжків псевдонімів.')
            alias_id = f'{self.source_id}:{day}:{month}:{key(old)}'
            await self.aliases.update_one({'_id': alias_id}, {'$set': {
                'channel_id': self.source_id, 'day': day, 'month': month, 'alias_key': key(old),
                'canonical_key': key(canonical), 'canonical_name': canonical,
                'updated_at': utcnow(), 'updated_by': ctx.author.id,
            }}, upsert=True)
        await ctx.send(f'✅ {safe(old)} → {safe(canonical)} ({date_label(day, month)})',
                       allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(BirthdayCog(bot))

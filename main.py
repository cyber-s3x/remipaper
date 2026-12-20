import asyncio
import html
import json
import os
import random
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import xml.etree.ElementTree as ET

import aiohttp
import discord
from dotenv import load_dotenv
from discord import app_commands
from discord.ext import tasks

load_dotenv()

GUILD_ID = os.getenv("DISCORD_GUILD_ID", "").strip()
EMBED_COLOR = 0xF8ADCA
MAX_POSTS_PER_CYCLE = 5
POST_SPACING_MINUTES = 20
CYCLE_INTERVAL_HOURS = 8

TOKEN_FILE = "token.txt"
CONFIG_FILE = "config.json"
FEEDS_FILE = "feeds.json"
STATE_FILE = "state.json"

DEFAULT_FEED_TEMPLATES = [
    "https://fxtwitter.com/{handle}/feed.xml",
    "https://fxtwitter.com/{handle}/feed.atom.xml",
]

IMAGE_EXT_RE = re.compile(r"\.(?:jpg|jpeg|png|webp|gif)(?:\?.*)?$", re.IGNORECASE)
VIDEO_EXT_RE = re.compile(r"\.(?:mp4|webm|mov|m3u8)(?:\?.*)?$", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


def load_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        save_json(path, default)
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: str, data: Any) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def normalize_handle(raw: str) -> str:
    cleaned = raw.strip().lower()
    cleaned = re.sub(r"^https?://(www\.)?(x|twitter)\.com/", "", cleaned)
    cleaned = cleaned.split("/")[0].split("?")[0].lstrip("@")
    return cleaned


def make_x_url(handle: str) -> str:
    return f"https://x.com/{handle}"


def format_discord_ts(dt: Optional[datetime], style: str = "R") -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"<t:{int(dt.timestamp())}:{style}>"


def parse_iso_ts(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def html_to_text(raw_html: str) -> str:
    unescaped = html.unescape(raw_html or "")
    text = re.sub(r"<br\s*/?>", "\n", unescaped, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|div|li|tr)\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def classify_url(url: str) -> str:
    lower = url.lower()
    if VIDEO_EXT_RE.search(lower) or "video.twimg.com" in lower:
        return "video"
    if IMAGE_EXT_RE.search(lower) or "pbs.twimg.com/media" in lower or "twimg.com" in lower:
        return "image"
    return "other"


def extract_media_from_xml_and_html(element: ET.Element, raw_html_blobs: List[str]) -> Dict[str, Any]:
    images: List[str] = []
    videos: List[str] = []

    def add_image(u: Optional[str]) -> None:
        if not u:
            return
        u = html.unescape(u.strip().strip("\"'"))
        if u.startswith(("http://", "https://")) and u not in images:
            images.append(u)

    def add_video(u: Optional[str]) -> None:
        if not u:
            return
        u = html.unescape(u.strip().strip("\"'"))
        if u.startswith(("http://", "https://")) and u not in videos:
            videos.append(u)

    for tag in element.iter():
        local_name = tag.tag.split("}")[-1].lower()
        url = (tag.attrib.get("url") or tag.attrib.get("href") or tag.attrib.get("src") or "").strip()
        mime = (tag.attrib.get("type") or "").lower()
        medium = (tag.attrib.get("medium") or "").lower()

        if url:
            if "video" in mime or medium == "video" or classify_url(url) == "video":
                add_video(url)
            elif (
                "image" in mime
                or medium == "image"
                or local_name in ("thumbnail", "image")
                or classify_url(url) == "image"
            ):
                add_image(url)

        if local_name in ("enclosure", "content", "thumbnail", "group", "player"):
            if tag.text and tag.text.strip().startswith(("http://", "https://")):
                txt_url = tag.text.strip()
                if classify_url(txt_url) == "video":
                    add_video(txt_url)
                elif classify_url(txt_url) == "image":
                    add_image(txt_url)

    combined_html = "\n".join(html.unescape(b or "") for b in raw_html_blobs)

    for match in re.findall(r'<img[^>]+(?:src|data-src)=["\']?([^"\'\s>]+)', combined_html, flags=re.IGNORECASE):
        add_image(match)

    for match in re.findall(r'<(?:video|source)[^>]+src=["\']?([^"\'\s>]+)', combined_html, flags=re.IGNORECASE):
        add_video(match)

    for match in re.findall(r'<a[^>]+href=["\']?([^"\'\s>]+)', combined_html, flags=re.IGNORECASE):
        kind = classify_url(match)
        if kind == "video":
            add_video(match)
        elif kind == "image":
            add_image(match)

    for bare_url in URL_RE.findall(combined_html):
        clean_u = bare_url.rstrip(".,;:")
        kind = classify_url(clean_u)
        if kind == "video":
            add_video(clean_u)
        elif kind == "image":
            add_image(clean_u)

    return {
        "image": images[0] if images else None,
        "extra_images": images[1:],
        "videos": videos,
    }


def build_post_embed(handle: str, entry: Dict[str, Any], fallback_url: str) -> discord.Embed:
    body_parts: List[str] = []
    summary = (entry.get("summary") or "").strip()
    if summary:
        body_parts.append(summary)

    for idx, v_url in enumerate(entry.get("videos") or [], start=1):
        label = "video" if idx == 1 else f"video {idx}"
        body_parts.append(f"[{label}]({v_url})")

    for idx, extra_img in enumerate(entry.get("extra_images") or [], start=2):
        body_parts.append(f"[image {idx}]({extra_img})")

    description = "\n\n".join(body_parts).strip() or f"view post on x: {entry.get('link') or fallback_url}"

    emb = discord.Embed(
        title=f"@{handle}"[:256],
        description=description[:4000],
        url=entry.get("link") or fallback_url,
        color=EMBED_COLOR,
        timestamp=datetime.now(timezone.utc),
    )

    image_url = entry.get("image")
    if image_url:
        emb.set_image(url=image_url)

    return emb


def make_embed(
    title: str,
    description: str,
    url: Optional[str] = None,
) -> discord.Embed:
    return discord.Embed(
        title=title[:256] if title else None,
        description=description[:4000] if description else None,
        url=url,
        color=EMBED_COLOR,
        timestamp=datetime.now(timezone.utc),
    )


def get_html_blobs(element: ET.Element) -> List[str]:
    blobs: List[str] = []
    for child in element.iter():
        local = child.tag.split("}")[-1].lower()
        if local in ("description", "encoded", "content", "summary") and child.text:
            blobs.append(child.text)
    return blobs


def parse_feed_xml(text: str, handle: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        blobs = get_html_blobs(item)
        raw_desc = item.findtext("description") or (blobs[0] if blobs else "")
        clean_desc = html_to_text(raw_desc)
        media = extract_media_from_xml_and_html(item, blobs)

        content_text = clean_desc
        if not content_text and title and title.lower() != f"@{handle}":
            content_text = html_to_text(title)

        entries.append({
            "link": link or make_x_url(handle),
            "summary": content_text,
            "image": media["image"],
            "extra_images": media["extra_images"],
            "videos": media["videos"],
        })

    if not entries:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall(".//atom:entry", ns):
            title = (entry.findtext("atom:title", default="", namespaces=ns)).strip()
            blobs = get_html_blobs(entry)
            raw_sum = (
                entry.findtext("atom:summary", default="", namespaces=ns)
                or entry.findtext("atom:content", default="", namespaces=ns)
                or (blobs[0] if blobs else "")
            )
            link_el = entry.find("atom:link", ns)
            href = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            clean_sum = html_to_text(raw_sum)
            media = extract_media_from_xml_and_html(entry, blobs)

            content_text = clean_sum
            if not content_text and title and title.lower() != f"@{handle}":
                content_text = html_to_text(title)

            entries.append({
                "link": href or make_x_url(handle),
                "summary": content_text,
                "image": media["image"],
                "extra_images": media["extra_images"],
                "videos": media["videos"],
            })

    return entries


async def fetch_feed_entries(
    session: aiohttp.ClientSession,
    handle: str,
    templates: List[str],
) -> List[Dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=15)
    headers = {"User-Agent": "cyber-news-bot/1.0"}

    for template in templates:
        if not template or "{handle}" not in template:
            continue
        feed_url = template.format(handle=handle)
        try:
            async with session.get(feed_url, timeout=timeout, headers=headers) as resp:
                if resp.status != 200:
                    continue
                text = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue

        entries = parse_feed_xml(text, handle)
        if entries:
            return entries

    return []


class CyberFeedBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        self.config = load_json(
            CONFIG_FILE,
            {"channel_id": None, "feed_templates": DEFAULT_FEED_TEMPLATES},
        )
        if "feed_templates" not in self.config or not isinstance(self.config["feed_templates"], list):
            old = self.config.get("feed_template")
            self.config["feed_templates"] = [old] if old else list(DEFAULT_FEED_TEMPLATES)
            save_json(CONFIG_FILE, self.config)

        self.feeds: Dict[str, str] = load_json(FEEDS_FILE, {})
        self.state = load_json(
            STATE_FILE,
            {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
        )
        self.http_session: Optional[aiohttp.ClientSession] = None
        self._poll_lock = asyncio.Lock()
        self._drip_task: Optional[asyncio.Task] = None

    def get_templates(self) -> List[str]:
        tpls = self.config.get("feed_templates")
        if isinstance(tpls, list) and tpls:
            return tpls
        return list(DEFAULT_FEED_TEMPLATES)

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession()
        register_commands(self)
        if GUILD_ID:
            guild_obj = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild_obj)
            await self.tree.sync(guild=guild_obj)
        else:
            await self.tree.sync()
        self.poll_feeds.start()

    async def close(self) -> None:
        self.poll_feeds.cancel()
        if self._drip_task and not self._drip_task.done():
            self._drip_task.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    def _set_next_post_at(self, dt: Optional[datetime]) -> None:
        current_state = load_json(
            STATE_FILE,
            {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
        )
        current_state["next_post_at"] = dt.isoformat() if dt else None
        self.state = current_state
        save_json(STATE_FILE, self.state)

    async def _drip_send(self, channel: discord.TextChannel, selected: List[Dict[str, Any]]) -> None:
        sent_count = 0
        total = len(selected)
        try:
            for idx, entry_data in enumerate(selected):
                if sent_count >= MAX_POSTS_PER_CYCLE:
                    break

                current_state = load_json(
                    STATE_FILE,
                    {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
                )
                if current_state.get("paused", False):
                    break

                if idx > 0:
                    target_time = datetime.now(timezone.utc).replace(microsecond=0)
                    from datetime import timedelta
                    target_time = datetime.now(timezone.utc) + timedelta(minutes=POST_SPACING_MINUTES)
                    current_state["next_post_at"] = target_time.isoformat()
                    self.state = current_state
                    save_json(STATE_FILE, self.state)

                    await asyncio.sleep(POST_SPACING_MINUTES * 60)

                current_state = load_json(
                    STATE_FILE,
                    {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
                )
                if current_state.get("paused", False):
                    break

                link = entry_data["link"]
                seen = set(current_state.get("seen_links", []))
                if link in seen:
                    continue

                emb = build_post_embed(
                    entry_data["handle"],
                    entry_data["item"],
                    entry_data["x_url"],
                )
                await channel.send(embed=emb)

                seen.add(link)
                current_state["seen_links"] = list(seen)[-500:]
                current_state["last_poll"] = datetime.now(timezone.utc).isoformat()
                if idx + 1 < total and sent_count + 1 < MAX_POSTS_PER_CYCLE:
                    from datetime import timedelta
                    current_state["next_post_at"] = (
                        datetime.now(timezone.utc) + timedelta(minutes=POST_SPACING_MINUTES)
                    ).isoformat()
                else:
                    current_state["next_post_at"] = None
                self.state = current_state
                save_json(STATE_FILE, self.state)
                sent_count += 1
        except asyncio.CancelledError:
            self._set_next_post_at(None)
            raise
        finally:
            current_state = load_json(
                STATE_FILE,
                {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
            )
            if not (self._drip_task and not self._drip_task.done() and self._drip_task is not asyncio.current_task()):
                current_state["next_post_at"] = None
                self.state = current_state
                save_json(STATE_FILE, self.state)

    async def run_poll_cycle(self, ignore_pause: bool = False) -> Dict[str, Any]:
        if self._poll_lock.locked():
            return {"status": "already_running", "sent": 0, "queued": 0}

        async with self._poll_lock:
            self.state = load_json(
                STATE_FILE,
                {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
            )
            self.feeds = load_json(FEEDS_FILE, {})
            self.config = load_json(
                CONFIG_FILE,
                {"channel_id": None, "feed_templates": DEFAULT_FEED_TEMPLATES},
            )

            if self.state.get("paused", False) and not ignore_pause:
                return {"status": "paused", "sent": 0, "queued": 0}

            channel_id = self.config.get("channel_id")
            if not channel_id:
                return {"status": "no_channel", "sent": 0, "queued": 0}

            if not self.feeds:
                return {"status": "no_feeds", "sent": 0, "queued": 0}

            if not self.http_session:
                return {"status": "no_session", "sent": 0, "queued": 0}

            channel = self.get_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel):
                return {"status": "invalid_channel", "sent": 0, "queued": 0}

            if self._drip_task and not self._drip_task.done():
                return {"status": "drip_active", "sent": 0, "queued": 0}

            templates = self.get_templates()
            seen = set(self.state.get("seen_links", []))
            candidates: List[Dict[str, Any]] = []

            for handle, x_url in self.feeds.items():
                entries = await fetch_feed_entries(self.http_session, handle, templates)
                for item in entries:
                    link = item.get("link") or x_url
                    if link in seen:
                        continue
                    candidates.append({
                        "handle": handle,
                        "x_url": x_url,
                        "link": link,
                        "item": item,
                    })

            random.shuffle(candidates)
            selected = candidates[:MAX_POSTS_PER_CYCLE]

            now_utc = datetime.now(timezone.utc)
            self.state["last_poll"] = now_utc.isoformat()
            self.state["next_post_at"] = now_utc.isoformat() if selected else None
            save_json(STATE_FILE, self.state)

            if not selected:
                return {"status": "ok", "sent": 0, "queued": 0}

            self._drip_task = asyncio.create_task(self._drip_send(channel, selected))
            return {"status": "ok", "sent": 0, "queued": len(selected)}

    @tasks.loop(hours=CYCLE_INTERVAL_HOURS)
    async def poll_feeds(self) -> None:
        await self.wait_until_ready()
        await self.run_poll_cycle(ignore_pause=False)

    @poll_feeds.before_loop
    async def before_poll_feeds(self) -> None:
        await self.wait_until_ready()


def register_commands(bot: CyberFeedBot) -> None:
    @bot.tree.command(name="addfeed", description="add an x handle to the cyber news watch list")
    @app_commands.describe(username="x handle or profile url")
    async def addfeed(interaction: discord.Interaction, username: str) -> None:
        handle = normalize_handle(username)
        if not handle:
            await interaction.response.send_message(
                embed=make_embed("invalid handle", "provide a valid username like `vxunderground`."),
                ephemeral=True,
            )
            return
        url = make_x_url(handle)
        bot.feeds[handle] = url
        save_json(FEEDS_FILE, bot.feeds)
        await interaction.response.send_message(
            embed=make_embed("feed added", f"added **@{handle}** -> {url}", url=url)
        )

    @bot.tree.command(name="removefeed", description="remove an x handle from the watch list")
    @app_commands.describe(username="x handle or profile url to remove")
    async def removefeed(interaction: discord.Interaction, username: str) -> None:
        handle = normalize_handle(username)
        if handle in bot.feeds:
            removed_url = bot.feeds.pop(handle)
            save_json(FEEDS_FILE, bot.feeds)
            await interaction.response.send_message(
                embed=make_embed("feed removed", f"removed **@{handle}** ({removed_url})")
            )
        else:
            await interaction.response.send_message(
                embed=make_embed("not found", f"**@{handle}** is not in the feed list."),
                ephemeral=True,
            )

    @bot.tree.command(name="listfeeds", description="show all tracked x accounts and links")
    async def listfeeds(interaction: discord.Interaction) -> None:
        if not bot.feeds:
            await interaction.response.send_message(
                embed=make_embed("empty list", "no feeds configured yet. use `/addfeed`.")
            )
            return
        lines = [f"• **@{h}** — {u}" for h, u in bot.feeds.items()]
        await interaction.response.send_message(
            embed=make_embed("tracked feeds", "\n".join(lines))
        )

    @bot.tree.command(name="pause", description="pause scheduled feed polling and posting")
    async def pause(interaction: discord.Interaction) -> None:
        bot.state = load_json(
            STATE_FILE,
            {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
        )
        bot.state["paused"] = True
        save_json(STATE_FILE, bot.state)
        await interaction.response.send_message(
            embed=make_embed("paused", "scheduled feed checking and posting is now paused.")
        )

    @bot.tree.command(name="unpause", description="resume scheduled feed polling and posting")
    async def unpause(interaction: discord.Interaction) -> None:
        bot.state = load_json(
            STATE_FILE,
            {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
        )
        bot.state["paused"] = False
        save_json(STATE_FILE, bot.state)
        await interaction.response.send_message(
            embed=make_embed("unpaused", "scheduled feed checking and posting is now active.")
        )

    @bot.tree.command(name="nextpost", description="show when the next post or cycle is scheduled")
    async def nextpost(interaction: discord.Interaction) -> None:
        state = load_json(
            STATE_FILE,
            {"paused": False, "seen_links": [], "last_poll": None, "next_post_at": None},
        )
        paused = state.get("paused", False)
        drip_running = bool(bot._drip_task and not bot._drip_task.done())
        queued_dt = parse_iso_ts(state.get("next_post_at"))
        cycle_dt = bot.poll_feeds.next_iteration if bot.poll_feeds.is_running() else None

        lines: List[str] = []
        if paused:
            lines.append("• **status:** paused")
        elif drip_running and queued_dt:
            rel_ts = format_discord_ts(queued_dt, "R")
            full_ts = format_discord_ts(queued_dt, "f")
            lines.append(f"• **next queued post:** {rel_ts} ({full_ts})")
        elif cycle_dt:
            rel_ts = format_discord_ts(cycle_dt, "R")
            full_ts = format_discord_ts(cycle_dt, "f")
            lines.append(f"• **next cycle check:** {rel_ts} ({full_ts})")
        else:
            lines.append("• **next post:** no upcoming schedule right now")

        if paused and (queued_dt or cycle_dt):
            target_dt = queued_dt or cycle_dt
            lines.append(f"• **stored schedule:** {format_discord_ts(target_dt, 'R')} ({format_discord_ts(target_dt, 'f')})")

        await interaction.response.send_message(
            embed=make_embed("next post", "\n".join(lines)),
            ephemeral=True,
        )

    @bot.tree.command(name="pollnow", description="start a feed cycle right now (1 post every 20m, up to 5)")
    @app_commands.describe(
        ignore_pause="run even if currently paused (default: false)",
        reset_timer="restart the 8h cycle timer from now (default: true)",
    )
    async def pollnow(
        interaction: discord.Interaction,
        ignore_pause: bool = False,
        reset_timer: bool = True,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        result = await bot.run_poll_cycle(ignore_pause=ignore_pause)

        if reset_timer and bot.poll_feeds.is_running():
            bot.poll_feeds.restart()

        status_code = result["status"]
        queued = result["queued"]

        if status_code in ("already_running", "drip_active"):
            msg = "a poll cycle is already in progress."
        elif status_code == "paused":
            msg = "bot is paused. pass `ignore_pause:true` to force a cycle anyway."
        elif status_code == "no_channel":
            msg = "no target channel set. run `/setchannel` first."
        elif status_code == "no_feeds":
            msg = "no feeds tracked yet. run `/addfeed` first."
        elif status_code in ("no_session", "invalid_channel"):
            msg = f"couldn't run cycle (`{status_code}`)."
        else:
            msg = f"cycle started. queued **{queued}** post(s), 1 every {POST_SPACING_MINUTES}m (max {MAX_POSTS_PER_CYCLE}/cycle, {CYCLE_INTERVAL_HOURS}h interval)."

        await interaction.followup.send(embed=make_embed("poll cycle", msg), ephemeral=True)

    @bot.tree.command(name="latestpost", description="fetch and embed the latest post for an x account")
    @app_commands.describe(username="x handle or profile url")
    async def latestpost(interaction: discord.Interaction, username: str) -> None:
        await interaction.response.defer()
        handle = normalize_handle(username)
        x_url = make_x_url(handle)
        templates = bot.get_templates()

        entries = (
            await fetch_feed_entries(bot.http_session, handle, templates)
            if (handle and bot.http_session)
            else []
        )
        if entries:
            emb = build_post_embed(handle, entries[0], x_url)
            await interaction.followup.send(embed=emb)
        else:
            emb = make_embed(
                title=f"@{handle or 'unknown'}",
                description=f"couldn't pull a live post right now. view profile directly: {x_url}" if handle else "invalid handle.",
                url=x_url if handle else None,
            )
            await interaction.followup.send(embed=emb)

    @bot.tree.command(name="setchannel", description="set the target channel for cyber news embeds")
    @app_commands.describe(channel="channel where embeds will be posted")
    async def setchannel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        bot.config["channel_id"] = channel.id
        save_json(CONFIG_FILE, bot.config)
        await interaction.response.send_message(
            embed=make_embed("channel updated", f"posting cyber news embeds to {channel.mention}.")
        )

    @bot.tree.command(name="settemplate", description="set a feed url template using {handle} placeholder")
    @app_commands.describe(url_template="example: https://fxtwitter.com/{handle}/feed.xml")
    async def settemplate(interaction: discord.Interaction, url_template: str) -> None:
        tpl = url_template.strip()
        if "{handle}" not in tpl or not tpl.startswith(("http://", "https://")):
            await interaction.response.send_message(
                embed=make_embed("invalid template", "include `https://` and `{handle}` in the url."),
                ephemeral=True,
            )
            return
        bot.config["feed_templates"] = [tpl]
        save_json(CONFIG_FILE, bot.config)
        await interaction.response.send_message(
            embed=make_embed("template updated", f"active feed template: `{tpl}`")
        )

    @bot.tree.command(name="status", description="show bot polling status, cap, and target channel")
    async def status(interaction: discord.Interaction) -> None:
        paused = "yes" if bot.state.get("paused", False) else "no"
        ch_id = bot.config.get("channel_id")
        ch_text = f"<#{ch_id}>" if ch_id else "not set"
        last_poll = bot.state.get("last_poll") or "never"
        tpl_preview = ", ".join(f"`{t}`" for t in bot.get_templates())
        desc = (
            f"• **paused:** {paused}\n"
            f"• **cycles:** every {CYCLE_INTERVAL_HOURS}h (3/day)\n"
            f"• **pacing:** 1 post every {POST_SPACING_MINUTES}m (max {MAX_POSTS_PER_CYCLE}/cycle)\n"
            f"• **feeds tracked:** {len(bot.feeds)}\n"
            f"• **target channel:** {ch_text}\n"
            f"• **last poll:** {last_poll}\n"
            f"• **templates:** {tpl_preview}"
        )
        await interaction.response.send_message(embed=make_embed("bot status", desc))

    @bot.tree.command(name="sync", description="force sync application commands")
    async def sync(interaction: discord.Interaction) -> None:
        if GUILD_ID:
            guild_obj = discord.Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild_obj)
            synced = await bot.tree.sync(guild=guild_obj)
            target = f"guild `{GUILD_ID}`"
        else:
            synced = await bot.tree.sync()
            target = "globally"
        await interaction.response.send_message(
            embed=make_embed("synced", f"synced {len(synced)} commands {target}."),
            ephemeral=True,
        )


def read_token(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token and os.path.exists(TOKEN_FILE):
        token = read_token(TOKEN_FILE)
    if not token:
        raise RuntimeError("Set DISCORD_TOKEN or provide a local token.txt file.")
    if GUILD_ID and not GUILD_ID.isdecimal():
        raise RuntimeError("DISCORD_GUILD_ID must contain only digits.")
    client = CyberFeedBot()
    client.run(token)
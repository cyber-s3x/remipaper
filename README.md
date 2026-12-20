# remipaper!

remipaper is a Discord bot (well, you can rename yours) that checks feeds for X accounts and shares new posts as Discord embeds.

remipaper does NOT talk to X directly because fuck ass X API is paid. instead, she asks FxTwitter for RSS/Atom feed pages instead c:

## how she works

1. remipaper reads `DISCORD_TOKEN` from your environment or a local `.env` file. a private `token.txt` works as a fallback too
2. she loads the destination from `config.json`, watched handles from `feeds.json`, and its pause/duplicate history from `state.json`. missing JSON files are created with defaults
3. she registers slash commands with Discord. setting `DISCORD_GUILD_ID` syncs them to one server (handy while testing); leaving it blank syncs globally, which can take longer to show up... just don't
4. for each handle, she tries the feed URL templates in `config.json` until one returns entries the bot understands
5. she skips links saved in `state.json`, shuffles the other entries, and queues up to five. the first post goes out, then later posts are spaced 20 minutes apart
6. it remembers up to 500 posted links to avoid reposting them! the normal polling loop runs on an eight-hour interval

stuff like the eight-hour interval, five-post cap, spacing, embed color, and default feed templates are set in `main.py`. they are not configurable JSON fields right now.

## how 2 run (for dummies?)

you'll need Python 3.10 or newer and a bot application made in the Discord Developer Portal (duh)

> *ok, i'm gonna start calling her "it" now, cuz she's a bot. ok whatever bye.*

1. open a terminal in this folder
2. install the packages from `requirements.txt` with `pip install -r requirements.txt`
3. copy `.env.example` to `.env`. put your bot token after `DISCORD_TOKEN=` and keep it secret. optionally, put a server ID after `DISCORD_GUILD_ID=` for faster testing. leave that value empty for global command sync but tbh don't
4. copy `config.example.json` to `config.json`. set `channel_id` to the channel's numeric ID, or start the bot and use `/setchannel`
5. copy `feeds.example.json` to `feeds.json`, or add accounts later with `/addfeed`
6. invite the bot using the `bot` and `applications.commands` scopes. it needs permission to view the destination channel, send messages, and embed links
7. run `python main.py` and keep the process alive. closing the terminal stops the bot (NO WAY...)
8. in Discord, try `/status`, then use `/setchannel` or `/addfeed` if you haven't set them yet. you're all set :3

don't publish `.env` or `token.txt`, dumbass. if a token was ever posted publicly, revoke it in the Developer Portal and make a new one

## host for free (not sponsored)

- you can run the bot on Wispbyte so it keeps going while your own computer is off. it's kinda annoying but yea it works c:
- you can also use a spare laptop :p

## how to use config files (for dummies)

the example files are templates for you to use (no way sherlock)

### `config.json`

```json
{
  "channel_id": null,
  "feed_templates": [
    "https://fxtwitter.com/{handle}/feed.xml",
    "https://fxtwitter.com/{handle}/feed.atom.xml"
  ]
}
```

- `channel_id`: the channel's ID, not its name like (`#news`). it must be a text channel this bot can see. `null` means no channel is set, so polling returns `no_channel` until you choose one
- `feed_templates`: a list of URL patterns with the exact `{handle}` placeholder. the bot replaces it with the account name and tries the patterns in order
- other keys aren't automatically settings. for example, `cycle_hours_utc` is not read, so adding it won't change the schedule. the bot uses an eight-hour interval, not fixed UTC clock times
- the old singular `feed_template` is only migrated if `feed_templates` is missing or isn't a list. when the list exists, the singular field is ignored; an empty list falls back to built-in templates

### `feeds.json`

```json
{
  "example_account": "https://x.com/example_account"
}
```

the key is used as `{handle}` in the feed URL. the value is only a fallback profile link if a feed entry has no post link. putting an RSS URL in the value won't make it the feed source; edit `feed_templates` for that. `/addfeed` and `/removefeed` updates this list

### `state.json`

this is the bot's memory file: paused/unpaused status, links already posted, last poll time, and next queued-post time. deleting it resets that memory, so old posts may be sent again. `feeds_data.json` is not used by this version. use `feeds.json` instead

## slash-command cheat sheet

| command | what it does |
| --- | --- |
| `/addfeed username` | adds an X handle or profile URL to the watched list |
| `/removefeed username` | removes a watched handle |
| `/listfeeds` | lists watched handles |
| `/setchannel channel` | saves the destination text channel |
| `/settemplate url_template` | replaces the template list with one URL containing `{handle}`. |
| `/pollnow` | starts a poll now; by default it restarts the eight-hour timer |
| `/pollnow ignore_pause:true` | polls even if the bot is paused |
| `/pollnow reset_timer:false` | polls without restarting the scheduled timer |
| `/latestpost username` | shows the first feed entry returned for a handle; doesn't add it to the watched list |
| `/pause` and `/unpause` | pause or resume scheduled checks and posting already-sent posts can't be unsent tho |
| `/nextpost` | shows the next queued post or scheduled cycle when known |
| `/status` | shows pause state, schedule, feed count, destination, etc |
| `/sync` | manually syncs commands to the configured server or globally if no server ID is set |

## why some accounts or posts don't show up

this bot uses **FxTwitter** feed URLs (`fxtwitter.com/{handle}/feed.xml` and `.atom.xml`). it doesn't fetch X itself. it can't make FxTwitter provide a feed. some accounts may not be available through FxTwitter yet. if the feed isn't available there, `/addfeed` can't fix it... sorry! :p

## other (idk):

- **a config field does nothing:** only the keys described above are used. `cycle_hours_utc` and other unknown fields are ignored
- **the bot says `invalid_channel`:** it looks up the channel in Discord's local cache; it doesn't fetch an uncached channel from the API. make sure the bot is in the server and can view the text channel. check View Channel, Send Messages, and Embed Links permissions, too~
- **a custom feed returns no posts:** the URL needs `{handle}` and must return RSS `<item>` entries or standard Atom `<entry>` entries. a profile webpage, JSON response, unsupported XML, non-200 response, or request taking over 15 seconds won't work. request errors are skipped so the bot may just try the next template :sob:
- **text or media is missing:** the feed service has to include it. the bot extracts common summary/description text and image/video links... it can't invent data FxTwitter didn't give it... lol. the first image becomes the embed image, extra images and videos are links
- **slash commands haven't appeared:** check the `applications.commands` invite scope. server-specific sync is usually quicker for testing.
- **it still says paused after restart:** pause state is saved in `state.json`. use `/unpause` to resume

## feed and posting limits

for each handle, the bot tries feed templates in order, with a 15-second timeout per request. it understands RSS `<item>` and Atom `<entry>` entries, then extracts links and some media URLs for an embed. each cycle shuffles unseen entries and queues up to five. extra entries aren't saved as a queue; the bot can discover them again on a later poll. the first queued post is sent right away, and the rest are spaced 20 minutes apart. these limits live in `main.py` for now :3

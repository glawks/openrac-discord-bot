# OpenRAC Discord bot

Answers the questions the [OpenRAC](https://openrac.dev) Discord gets every day, with live
decompilation progress from [openrac.dev/progress.json](https://openrac.dev/progress.json).

| What | Who | How |
|---|---|---|
| Answer a question | everyone | `/faq`, then pick a question or type a few words |
| Which games are ready, and decomp progress | everyone | `/progress`, for one game or all of them |
| Get help with a problem | everyone | `/help`, or a **Get help** button that moderators post |
| Paste a crash report from the launcher | everyone | in the channels moderators choose, the bot replies with what to try and matching tickets |
| Ask in chat | everyone | mention the bot with the question |
| Pin a message in your own forum thread | whoever started it | right-click or hold the message > Apps > **Pin or unpin** |
| Answer someone's message | moderators | right-click the message > Apps > **Answer from FAQ** |
| Answer without being asked | moderators | `/autoanswer on:True` in a channel, `on:False` to stop |
| **Change anything below with buttons** | moderators | `/panel` |
| See what the bot couldn't answer | moderators | `/missed`, then pick one to write its answer |
| Add or change answers | moderators | `/answer add`, `edit`, `remove`, and `undo` to take a change back |
| Schedule a post with screenshots | moderators | `/schedule post`, then `/schedule list` to see, change or cancel |
| Post when decomp numbers move | moderators | `/updates channel:#name`, and `/updates` alone to stop. Off by default |

"Moderators" means anyone with Manage Messages for the whole server. A server admin can limit a
command further in Server Settings > Integrations.

Automatic answers are off everywhere until a moderator turns them on. The bot then answers only short
questions it recognises, never replies to people talking to each other, and gives the same answer at
most once every 10 minutes per channel. The person who asked, or a moderator, can remove an answer
with its button. The bot never deletes anyone else's messages, and it doesn't warn, mute or ban.

## Set it up

**1. Create the bot** in the [Discord developer portal](https://discord.com/developers/applications):

1. **New Application**, then open its **Bot** page.
2. Turn on **Message Content Intent**. The bot needs it to read questions, and won't start without it.
3. Turn off **Public Bot**, so nobody else can add it to their server. If Discord refuses, set
   **Install Link** to None on the **Installation** page first.
4. **Reset Token** and copy the token. It is a password: keep it out of git and out of chat.

**2. Add it to the server.** This needs the Manage Server permission. Put the Application ID from the
**General Information** page into this link and open it:

```
https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=2252074691709952
```

It asks for View Channels, Send Messages, Send Messages in Threads, Embed Links, Attach Files, Read
Message History and Pin Messages, and nothing else. Discord made Pin Messages its own permission, so a
bot that was added before this needs it switched on for its role.

**3. Run it** on a machine that stays on. It needs no open ports.

```sh
cp .env.example .env      # then put the token in .env
chmod 600 .env            # only you can read it
docker compose up -d --build
```

Without Docker, install Python 3.11 or newer and run these in the bot's folder. They work in
PowerShell on Windows too:

```sh
cp .env.example .env      # then put the token in .env
python -m pip install -r requirements.txt
python bot.py
```

The bot works for as long as that window stays open. It is ready when it prints `signed in as ...`;
press Ctrl+R in Discord if the commands don't show.

What the bot remembers is in `DATA_DIR` (the `data` volume in Docker, `data/` otherwise).

## Scheduled posts

`/schedule post` takes a channel and a time (`2026-12-25 18:30`, or `2h`), then opens a form for the
text and up to 10 screenshots. The first time, pick your time zone too; the server's last choice is
remembered. The bot shows you a preview that only you can see.

- Until it goes out, only moderators can see a post, through `/schedule list`. The screenshots wait on
  the bot's machine, so whoever runs that machine can see them too. They lose their file names, and
  are deleted once the post is out or cancelled.
- Posts ping nobody.
- A post is held for a moderator to look at, instead of going out, if the bot was offline for more
  than an hour past its time, or if whoever scheduled it is no longer a moderator or can't post in
  that channel any more. The bot sends them a message about it.

## Guided help

`/help` asks for the game, the system and what goes wrong. The person then sees, privately:

1. Fixes to try, and an answer from the FAQ if one fits.
2. Up to four tickets that look similar, with links, so they can add their details to one of those.
3. A summary to paste into that ticket, or into a new one in #open-ticket. The bot doesn't open or
   write in tickets itself.

To switch on the search for similar tickets, open `/panel`, then **Guided help**, and choose where your
tickets are: a forum, a channel whose threads are tickets, or a category whose channels are tickets.
The bot needs View Channel and Read Message History there. The same page posts a **Get help** button
in a channel you choose.

- It compares words, the game and the system, so a ticket that describes the same problem in very
  different words can be missed.
- It knows the newest 300 tickets, and looks for new ones at most every 10 minutes. The first search
  after a start can come up short while it is still reading.
- The fixes are in [help.toml](help.toml). To add one without a restart, add an answer in `/panel` with
  a trigger that fits the problem.

## Crash reports in chat

When someone pastes what the launcher's copy button gives them ("OpenRAC: Going Commando stopped"), the
bot can reply with what to try, matching tickets, and a **Prepare a ticket** button. That button
privately gives whoever presses it a short summary to paste into a ticket. It is off until a moderator
opens `/panel`, then **Crash reports**, and chooses the channels. Elsewhere, mention the bot with the
report.

- It reads the launcher's three texts: a game that stopped, a crash report and a session log. It also
  reads the `message.txt` that Discord makes of a long paste, but not a **Save report** .zip.
- It never says what caused a crash. An exit code such as 0xC0000409 is shared by many problems, and a
  mod's name in the log only shows that the mod was loaded.
- Tickets come from the places chosen under **Guided help**. They are matched by crash trace, then by
  what the person wrote, then by exit code, and the reply says which.
- To add a known fix, add an answer in `/panel` whose trigger is a word from the report: a mod's name,
  an exit code such as `0xc0000409`, or a planet.
- One person gets at most 3 of these replies every 10 minutes.

## Pins for thread owners

This lets modders pin in their own forum threads without having the pin permission. It is off until a
moderator opens `/panel`, then **Thread pins**, and chooses the forums.

- Only the person who started a thread can pin in it, and any message in it will do.
- They can only unpin what they pinned this way, so a moderator's pinned notice stays.
- It stops working in a thread that a moderator locks.
- The server's audit log names who asked for each pin.

## Change the answers

In Discord, use `/panel` and open **Answers**. Changes belong to that server and take effect at once.
**Recent changes** takes them back one at a time.

A **trigger** is what makes the bot give an answer by itself. Its form has up to five boxes, and a
question must have a word from every box you fill in, in any order. Put commas between words when any
of them will do. `photo*` means any word starting with photo, and `any game` means any Ratchet & Clank
game's name. So `how, where` in the first box and `photo*, screenshot*` in the second fits "where do my
screenshots go?". **Try a message** shows which answer a message would get, and why.

`/answer` does the same with commands. There, a trigger is one line, written `how|where photo*|screenshot*`,
and `GAME` stands for any game's name.

The answers the bot comes with are in [faq.toml](faq.toml), which explains its own format. Restart
the bot after an edit (`docker compose up -d --build`). An answer changed in Discord keeps its change.

## Game status

Set each game to **Ready to play**, **In development** or **Not playable yet** in `/panel`, under **Game
status**. The status comes first wherever the bot shows a game's progress, with the decomp number in
small print, because a game can be 100% decompiled and not playable. In an answer, `{games}` becomes
the list of games by status.

Only the decomp numbers are live. Update a game's status, and anything else that changes, yourself.

## Security and privacy

- **Token:** it is only read from the environment or `.env`, which git ignores. If it ever leaks, use
  **Reset Token** in the developer portal. The old one stops working at once.
- **Staff commands** are checked when the command is used and again when a form or button is pressed.
  Someone with Manage Messages in a single channel can't use them.
- **Links** in edited answers and scheduled posts may only go to openrac.dev, github.com, discord.com,
  bytematch.dev and YouTube, so a hijacked moderator account can't make the bot spread scam links.
  Add more with `ALLOWED_LINK_DOMAINS` in `.env`.
- **Missed questions** are kept for 30 days and at most 200 per server, without who asked, and with
  links, mentions, email addresses and phone numbers taken out. The bot keeps what people ask it
  directly, and, in `/autoanswer` channels only, questions that are about the project.
- **Tickets** are only read in the places moderators choose, and what they say is kept in memory, never
  on disk. The bot shows a ticket's title only to someone who can already open it, and never reads
  private threads. What people type into `/help` isn't stored.
- **Crash reports** can be faked, so a reply shows only the parts it recognises, without links, mentions
  or formatting. The public reply names a ticket only when everyone in that channel can open it.
- **Edits** are recorded with the moderator's user ID, so there is a trail of who changed what.
- **Packages** are pinned with hashes in `requirements.txt`. To update them, run
  `uv pip compile --universal --generate-hashes --python-version 3.11 requirements.in -o requirements.txt`.

## Test

```sh
pip install -r requirements-dev.txt
pytest
```

When the bot picks a wrong answer, add the message to `tests/test_bot.py`, then fix the triggers.
`tests/progress.sample.json` is a copy of the feed's format with numbers from 2026-12-22.

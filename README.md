# OpenRAC Discord bot

Answers the questions the [OpenRAC](https://openrac.dev) Discord gets every day, with live
decompilation progress from [openrac.dev/progress.json](https://openrac.dev/progress.json).

| What | Who | How |
|---|---|---|
| Answer a question | everyone | `/faq`, then pick a question or type a few words |
| Live progress | everyone | `/progress`, for one game or all of them |
| Ask in chat | everyone | mention the bot with the question |
| Answer someone's message | moderators | right-click the message > Apps > **Answer from FAQ** |
| Answer without being asked | moderators | `/autoanswer on:True` in a channel, `on:False` to stop |

"Moderators" means anyone with Manage Messages. A server admin can change who may use each command
in Server Settings > Integrations.

Automatic answers are off everywhere until a moderator turns them on. The bot then answers only short
questions it recognises, never replies to people talking to each other, and gives the same answer at
most once every 10 minutes per channel. The person who asked, or a moderator, can remove an answer
with its button. The bot never deletes anyone else's messages, and it doesn't warn, mute or ban.

## Set it up

**1. Create the bot** in the [Discord developer portal](https://discord.com/developers/applications):

1. **New Application**, then open its **Bot** page.
2. Turn on **Message Content Intent**. The bot needs it to read questions, and won't start without it.
3. **Reset Token** and copy the token. It is a password: keep it out of git and out of chat.

**2. Add it to the server.** This needs the Manage Server permission. Put the Application ID from the
**General Information** page into this link and open it:

```
https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=274877991936
```

It asks for View Channels, Send Messages, Send Messages in Threads, Embed Links and Read Message
History, and nothing else.

**3. Run it** on a machine that stays on. It needs no open ports.

```sh
cp .env.example .env      # then put the token in .env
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

The channels chosen with `/autoanswer` are kept in `DATA_DIR` (the `data` volume in Docker, `data/`
otherwise).

## Change the answers

Every answer is in [faq.toml](faq.toml), which explains its own format. Restart the bot after an edit
(`docker compose up -d --build`). Discord's menus hold at most 25 answers.

When an answer states something that changes, such as which games are playable, update it here:
only the progress numbers are live.

## Test

```sh
pip install -r requirements-dev.txt
pytest
```

When the bot picks a wrong answer, add the message to `tests/test_bot.py`, then fix the triggers.
`tests/progress.sample.json` is a copy of the feed's format with numbers from 2026-12-22.

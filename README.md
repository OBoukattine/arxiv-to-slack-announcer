# arxiv-to-slack

Every weekday morning, post the new arXiv papers that match your keywords to a Slack channel — with the abstract and matched keywords tucked into a thread so the channel stays readable.

Originally built for a fast radio burst group, but it works for any arXiv category and keyword list.

```
A hyperactive repeating fast radio burst source          ← linked title
Alice Smith, Bob Jones, Carol White et al.
2411.00001 · new · astro-ph.HE
   ↳ Keywords: fast radio burst, FRB, PRS
     We report bursts from a repeating FRB with ...
```

## Features

- Uses the current arXiv RSS (`https://rss.arxiv.org/rss/<categories>`); several categories are combined into one feed (`astro-ph.HE+astro-ph.GA`) and de-duplicated.
- Whole-word keyword matching: `FRB` matches "FRBs" but not "FRBX", `PRS` doesn't fire on "approaches", and `fast radio burst` also matches "Fast-Radio-Bursts". Acronyms that are also ordinary words (`CHIME`) can be matched case-sensitively.
- Choose which announce types to include (`new`, `cross`, `replace`, `replace-cross`) — by default revised versions of old papers are skipped.
- Stays quiet on weekends and arXiv holidays; optionally posts a (customisable) quote when papers came out but none matched.
- Runs from a single cron line. The Slack token and channel go in a git-ignored `.env` file or your environment.

## Setup

1. **Create a Slack app** at <https://api.slack.com/apps> → *From scratch*. Under *OAuth & Permissions* add the bot scope `chat:write`, install it to your workspace and copy the **Bot User OAuth Token** (`xoxb-…`).
2. **Invite the bot** to your channel: `/invite @your-bot-name`. Copy the channel ID (channel name → *View channel details* → bottom of the *About* tab).
3. **Install and configure:**

   ```bash
   git clone https://github.com/<you>/arxiv-to-slack.git && cd arxiv-to-slack
   pip install -r requirements.txt
   ```

   Then edit `config.yaml` (categories, keywords, quotes).
4. **Test it** (the `--test` flag prints instead of posting):

   ```bash
   python arxiv_to_slack.py --test
   SLACK_BOT_TOKEN_arxiv=xoxb-... python arxiv_to_slack.py --channel C_TEST_CHANNEL_ID
   ```

   If you test often, set `SLACK_TEST_CHANNEL_ID` (e.g. in `~/.bashrc`, which works for runs from your own terminal) and use `--test-channel` instead.

5. **Schedule it** with `crontab -e`. Put the token and channel at the top of the crontab; cron passes them to the script (cron does *not* read `~/.bashrc`):

   ```cron
   SLACK_BOT_TOKEN_arxiv=xoxb-your-token
   SLACK_CHANNEL_ID=C0123456789

   17 7 * * 1-5 /path/to/python /path/to/arxiv-to-slack/arxiv_to_slack.py >> /path/to/arxiv-to-slack/arxiv_to_slack.log 2>&1
   ```

   - Use the full path to the Python that has the requirements installed (`which python`).
   - arXiv's RSS refreshes around midnight US Eastern, so don't run it before ~06:30 in Europe.
   - Weekends and arXiv holidays are skipped automatically.

   Alternatively, put the two variables in a `.env` file next to the script (see `.env.example`; it's git-ignored).

> **Never commit your Slack token.** If it ends up in git history, revoke it in your Slack app settings and generate a new one.

### Options

| Option | |
|---|---|
| `--config PATH` | config file (default `config.yaml`) |
| `--channel ID` | Slack channel; overrides `SLACK_CHANNEL_ID` |
| `--test-channel` | post to the channel in `SLACK_TEST_CHANNEL_ID` |
| `--test` | print instead of posting |
| `--no-abstract` | don't post the abstract thread |
| `--force-empty` | pretend nothing matched, to test the "no papers" message |
| `--log-file PATH` | also write the log to a file |

## Configuration

See the comments in [`config.yaml`](config.yaml). Group-specific quotes (custom emoji, `<@USERID>` mentions) can go in a git-ignored `quotes.private.yaml`; copy `quotes.private.example.yaml` to start.

## Tests

```bash
pip install pytest && pytest -q
```

## License

MIT

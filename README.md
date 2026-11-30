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
- **Checks three times a day.** arXiv announces at 20:00 US Eastern, but the RSS feed is sometimes built hours later. If the feed is empty or still shows yesterday's papers, the bot says so in the channel and tries again later, replying in the same thread each time. When the papers arrive, it posts them and closes the thread.
- **Explains silence.** On arXiv holidays the channel gets a short note instead of a warning. If the feed is still not updated at the last check, the final reply says so and points to status.arxiv.org.
- Optionally posts a (customisable) quote when papers came out but none matched.
- **Reactions for your own people.** Papers with someone from your team list among the first authors get one or more emoji reactions. Names are compared on surname plus first initial, so `C. Bassa`, `Cees J. Bassa` and `Cees Bassa` are the same person, and LaTeX accents (`Dant\'e`) are handled.
- Never posts a paper twice: a small state file per day remembers what was posted, so reruns and retries are safe.
- Logs what arXiv actually sent (HTTP headers, feed date, entry counts) and keeps a copy of the raw feed when it is empty or outdated, so you can see why a day was quiet.
- Runs from a few cron lines. The Slack token and channel go in a git-ignored `.env` file or your environment.

## Setup

1. **Create a Slack app** at <https://api.slack.com/apps> → *From scratch*. Under *OAuth & Permissions* add the bot scopes `chat:write` (and `reactions:write` if you want reactions), install it to your workspace and copy the **Bot User OAuth Token** (`xoxb-…`). If you add a scope later, reinstall the app.
2. **Invite the bot** to your channel: `/invite @your-bot-name`. Copy the channel ID (channel name → *View channel details* → bottom of the *About* tab).
3. **Install and configure:**

   ```bash
   git clone https://github.com/<you>/arxiv-to-slack.git && cd arxiv-to-slack
   pip install -r requirements.txt
   ```

   Then edit `config.yaml` (categories, keywords, quotes, team list, reactions).
4. **Test it** (the `--test` flag prints instead of posting):

   ```bash
   python arxiv_to_slack.py --test
   SLACK_BOT_TOKEN_arxiv=xoxb-... python arxiv_to_slack.py --channel C_TEST_CHANNEL_ID
   ```

   If you test often, set `SLACK_TEST_CHANNEL_ID` (e.g. in `~/.bashrc`, which works for runs from your own terminal) and use `--test-channel` instead. Test runs keep their own state file, so they don't affect the real channel.

5. **Schedule it** with `crontab -e`. Put the token and channel at the top of the crontab; cron passes them to the script (cron does *not* read `~/.bashrc`). Run it three times, Monday to Friday, with `--attempt 1`, `2` and `3`:

   ```cron
   SLACK_BOT_TOKEN_arxiv=xoxb-your-token
   SLACK_CHANNEL_ID=C0123456789

   0 6  * * 1-5 /path/to/python /path/to/arxiv-to-slack/arxiv_to_slack.py --attempt 1 >> /path/to/arxiv-to-slack/arxiv_to_slack.log 2>&1
   30 8 * * 1-5 /path/to/python /path/to/arxiv-to-slack/arxiv_to_slack.py --attempt 2 >> /path/to/arxiv-to-slack/arxiv_to_slack.log 2>&1
   0 11 * * 1-5 /path/to/python /path/to/arxiv-to-slack/arxiv_to_slack.py --attempt 3 >> /path/to/arxiv-to-slack/arxiv_to_slack.log 2>&1
   ```

   - Use the full path to the Python that has the requirements installed (`which python`).
   - Cron uses your machine's clock. The times above are UTC, so check `date` first.
   - The feed can appear a few hours after 06:00 UTC, which is why there are three checks. Look at the `Feed: updated=` lines in the log for a few days, then move the times if needed. Keep `retry_times_utc` in `config.yaml` in sync with the crontab, because it is used in the "checking again at ..." message.
   - Don't add `--log-file` when you already redirect with `>> ... 2>&1`, or every line is written twice.
   - Weekends are skipped by cron (`1-5`), and arXiv holidays get a short explanation in the channel.

   Alternatively, put the two variables in a `.env` file next to the script (see `.env.example`; it's git-ignored).

> **Never commit your Slack token.** If it ends up in git history, revoke it in your Slack app settings and generate a new one.

### Options

| Option | |
|---|---|
| `--config PATH` | config file (default `config.yaml`) |
| `--channel ID` | Slack channel; overrides `SLACK_CHANNEL_ID` |
| `--test-channel` | post to the channel in `SLACK_TEST_CHANNEL_ID` |
| `--test` | print instead of posting (reactions show as `[reaction :name:]`) |
| `--no-abstract` | don't post the abstract thread |
| `--force-empty` | pretend nothing matched, to test the "no papers" message |
| `--log-file PATH` | also write the log to a file |
| `--attempt N` | which check of the day this is (1, 2, 3); cron sets it. Without it, a manual run only posts when the feed is fresh and sends no "not updated" messages |
| `--force` | ignore today's state file and post even if the feed looks outdated |
| `--date YYYY-MM-DD` | pretend today is this date, to test the warning and holiday messages |

## Configuration

See the comments in [`config.yaml`](config.yaml). The main settings:

- `keywords`, `case_sensitive_keywords`, `announce_types`: what to post.
- `arxiv_holidays`: dates (from <https://info.arxiv.org/help/availability.html>) with no announcement. The morning after, the channel gets an explanation instead of a warning.
- `retry_times_utc`: the later check times, used in the messages only (the real schedule is your crontab).
- `reaction_emoji`: one emoji name or a list, without colons (custom emoji work). Use `null` to turn reactions off.
- `astroflash_team`, `author_aliases`: the people who trigger reactions, and alternative spellings the surname + initial rule doesn't cover. Rename the team key to fit your group.
- `reaction_top_n`, `reaction_min_authors`: look at the first N authors, and how many of them must be on the list.

Group-specific quotes (custom emoji, `<@USERID>` mentions) can go in a git-ignored `quotes.private.yaml`; copy `quotes.private.example.yaml` to start.

### Files the script creates

| Path | What it holds |
|---|---|
| `arxiv_to_slack.log` | the log, if you redirect cron output there |
| `state/` | one small JSON file per day (posted papers, the "not updated" message to reply to); the last 30 are kept |
| `debug/` | raw copies of the feed when it was empty or outdated; the last 7 are kept |

Both folders are git-ignored.

## Troubleshooting

- **Nothing was posted:** look for the `DECISION:` lines in the log. They say whether the feed was empty, outdated, fresh with no matches, or failed to download.
- **`missing_scope`:** add the scope in your Slack app settings and reinstall the app.
- **`not_in_channel` / `channel_not_found`:** invite the bot to the channel and check the channel ID.
- **`invalid_name` for a reaction:** the emoji name must match Slack exactly (`purple_heart`, not `purple-heart`); check the emoji picker.

## License

MIT

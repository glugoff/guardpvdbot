# guardpvdbot

One aiogram process runs independent bot profiles. Each profile has its own
Telegram token, dispatcher, configuration, SQLite database and expiry loop.
It does not merge Telegram identities or databases.

Install the dependencies from `requirements.txt`. Run
`python guardpvdbot.py --config /path/to/profiles.json --check` to check the
database schemas, bot identities and group permissions without polling or
sending messages. Omit `--check` to run. Tests: `python -m unittest -v`.

The configuration is a JSON array of profiles. Keys: `name`, `token_envvar`,
`db_path`, `admin_id`, `group_id`, `check_message`, `approved_message`,
`declined_message`, `expired_message`, and optional `expiration_days`.
Supply each token through its named environment variable. Use a distinct
existing database for each profile. Back up the databases before changing
the deployment; do not add them, real configuration, or tokens to Git.

The old single-token installer no longer applies to this two-profile service.

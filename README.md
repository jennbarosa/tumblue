# tumblue

Bluesky/Tumblr automatic crossposting tool.

## Purpose

Whenever I post on Bluesky, I also want to post the same thing on Tumblr (and vice versa). Instead of manually running two accounts, this tool crossposts image posts automatically with source links attached. 

I use it for myself, but I thought it may be useful to someone. It's really simple to hook this up to a systemd timer or cron job and automatically manage tumblr account(s).

## Setup

```bash
pip install -r requirements.txt
cp config.example.toml config.toml
```

Edit `config.toml` with your credentials.

### Bluesky credentials

Create an App Password at https://bsky.app/settings/app-passwords. Use your handle (e.g. `yourusername.bsky.social`) and the generated app password.

### Tumblr credentials

1. Register an app at https://www.tumblr.com/oauth/apps
2. Get your OAuth 1.0a tokens from https://api.tumblr.com/console enter http://localhost for the OAuth url and callback url.
3. You need: consumer key, consumer secret, OAuth token, OAuth secret

## Configuration

See `config.example.toml` for all options. 

```toml
state_db = "~/.local/share/tumblue/state.db"

[[mapping]]
direction = "bsky_to_tumblr" 
bsky_handle = "yourhandle.bsky.social"
bsky_app_password = "xxxx-xxxx-xxxx-xxxx"
tumblr_blog = "yourblogname"
tumblr_consumer_key = "..."
tumblr_consumer_secret = "..."
tumblr_oauth_token = "..."
tumblr_oauth_secret = "..."
tags = ["crosspost"]
```

You can define multiple mappings for different accounts or directions.

## Usage

```bash
# Normal run
python tumblue.py

# Dry run (previews the posts that will be crossposted. it doesnt actually post anything, just prints)
python tumblue.py --dry-run

# Custom config path
python tumblue.py --config /path/to/config.toml

# Verbose logging
python tumblue.py --verbose
```
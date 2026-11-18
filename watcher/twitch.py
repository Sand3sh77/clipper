"""Twitch support through official, documented interfaces only.

Live status: the Helix API (https://dev.twitch.tv/docs/api/) with an app access
token from your own Twitch developer application (client credentials grant).
Put TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET in watcher/twitch.env (chmod 600).

Chat: Twitch's anonymous read-only IRC login ("justinfan" + digits) over the
documented WebSocket endpoint; it can read public chat and cannot send.
"""
import asyncio
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.environ.get("TWITCH_ENV", os.path.join(HERE, "twitch.env"))
IRC_URL = "wss://irc-ws.chat.twitch.tv:443"
_token = {"value": None, "exp": 0.0}


class NotConfigured(RuntimeError):
    pass


def _creds():
    env = {}
    try:
        with open(ENV_FILE) as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    cid, secret = env.get("TWITCH_CLIENT_ID"), env.get("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        raise NotConfigured(f"add TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to {ENV_FILE}")
    return cid, secret


def configured():
    try:
        _creds()
        return True
    except NotConfigured:
        return False


def _app_token():
    if _token["value"] and time.time() < _token["exp"]:
        return _token["value"]
    cid, secret = _creds()
    data = urllib.parse.urlencode({"client_id": cid, "client_secret": secret,
                                   "grant_type": "client_credentials"}).encode()
    with urllib.request.urlopen(urllib.request.Request("https://id.twitch.tv/oauth2/token", data=data,
                                                       method="POST"), timeout=20) as r:
        tok = json.load(r)
    _token.update(value=tok["access_token"], exp=time.time() + int(tok.get("expires_in", 3600)) - 120)
    return _token["value"]


def helix(path, **params):
    cid, _ = _creds()
    url = f"https://api.twitch.tv/helix/{path}?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"Client-Id": cid, "Authorization": f"Bearer {_app_token()}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:          # token revoked/expired early: fetch a new one next time
            _token["value"] = None
        raise


def user(login):
    """The Twitch user for a login, or None."""
    data = helix("users", login=login).get("data") or []
    return data[0] if data else None


def stream(login):
    """The live stream for a login (title, viewer_count, game_name...), or None when offline."""
    data = helix("streams", user_login=login).get("data") or []
    return data[0] if data else None


def top_streams(game_name, first=20):
    games = helix("games", name=game_name).get("data") or []
    if not games:
        return []
    return helix("streams", game_id=games[0]["id"], first=first).get("data") or []


async def chat(login, on_message, is_live):
    """Read #login anonymously; call on_message() per chat message while is_live()."""
    import websockets  # only the watcher reads chat; the web page just looks channels up
    async with websockets.connect(IRC_URL, open_timeout=15, max_size=2**20) as ws:
        await ws.send("PASS SCHMOOPIIE")                          # any value: anonymous login
        await ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
        await ws.send(f"JOIN #{login}")
        async for raw in ws:
            for line in str(raw).split("\r\n"):
                if line.startswith("PING"):
                    await ws.send("PONG" + line[4:])
                elif f" PRIVMSG #{login} " in line:
                    on_message()
                elif " RECONNECT" in line:
                    raise RuntimeError("server asked to reconnect")
            if not is_live():
                return

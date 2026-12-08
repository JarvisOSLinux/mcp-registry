#!/usr/bin/env python3
"""selftest_steam.py — prove the Steam server never buys, leaks no key, and reads Steam's files right.

The server's failure modes are quiet: the Web API key rides in every
api.steampowered.com URL, so an error that echoes the URL hands it to the
model; a redirect could carry a request somewhere else; install_game must
never become a purchase; uninstalling a game without Steam Cloud can take its
saves; and Steam's own files (libraryfolders.vdf, appmanifest_*.acf,
loginusers.vdf) hold the login name, which must never be read out. The
unattended install and uninstall restart Steam and write or delete in its
folders, so they must close Steam first and never touch a path outside one
game's folder. So every case runs the real code against a fake Steam (the
opener replaced), a fake Steam folder, a fake home (~/.steam/steam.pid) and
/proc, with steam:// launches captured instead of opened and a stand-in for the
steam command: the real Steam is never run or touched.

JOBS_SELFTEST_TREE works as it does for selftest_jobs.py: the PR gate runs this
logic from the base branch while the server under test comes from the PR.

Offline, stdlib only; writes only to temporary directories it removes.

Usage:
  python3 scripts/selftest_steam.py
"""
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse

REPO = pathlib.Path(
    os.environ.get("JOBS_SELFTEST_TREE")
    or pathlib.Path(__file__).resolve().parent.parent
).resolve()
SERVER = REPO / "servers" / "steam" / "server.py"
MANIFEST = REPO / "servers" / "steam" / "manifest.json"

KEY = "0123456789ABCDEF0123456789ABCDEF"
ME = "76561198000000001"
ALICE = "76561198000000002"
BOB = "76561198000000003"
NOW = int(time.time())

CASES = []
FAILURES = []
running = "?"


def case(fn):
    CASES.append(fn)
    return fn


def check(condition, description):
    print(f"    {'ok  ' if condition else 'FAIL'}  {description}")
    if not condition:
        FAILURES.append(f"{running}: {description}")


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def app(appid, name, *, free=False, price=1999, cloud=True, multiplayer=False):
    categories = [{"id": 2, "description": "Single-player"}]
    if cloud:
        categories.append({"id": 23, "description": "Steam Cloud"})
    if multiplayer:
        categories.append({"id": 38, "description": "Online Co-op"})
    data = {
        "type": "game",
        "name": name,
        "steam_appid": appid,
        "is_free": free,
        "short_description": "<b>Bold</b> claims &amp; more",
        "categories": categories,
        "platforms": {"windows": True, "linux": False},
        "pc_requirements": {"minimum": "<strong>Storage:</strong> 12 GB available space"},
        "release_date": {"coming_soon": False, "date": "Jan 1, 2020"},
    }
    if not free:
        data["price_overview"] = {"currency": "USD", "final_formatted": f"${price / 100:.2f}", "discount_percent": 0}
    return data


class FakeSteam:
    """Stands in for the pinned opener: answers by path, records every URL."""

    def __init__(self):
        self.urls = []
        self.apps = {
            100: app(100, "Detroit: Become Human"),
            200: app(200, "Hades", multiplayer=False),
            300: app(300, "Deep Rock Galactic", multiplayer=True),
            400: app(400, "Free Thing", free=True),
            500: app(500, "Saveless Game", cloud=False),
            600: app(600, "Paid Unowned"),
        }
        self.owned = {
            ME: [
                {"appid": 100, "name": "Detroit: Become Human", "playtime_forever": 600},
                {"appid": 300, "name": "Deep Rock Galactic", "playtime_forever": 1200, "rtime_last_played": NOW - 86400},
                {"appid": 200, "name": "Hades", "playtime_forever": 0},
                {"appid": 500, "name": "Saveless Game", "playtime_forever": 30},
            ],
            ALICE: [
                {"appid": 300, "name": "Deep Rock Galactic", "playtime_forever": 900},
                {"appid": 200, "name": "Hades", "playtime_forever": 300},
            ],
            BOB: None,  # private game details
        }
        self.fail = {}
        self.my_visibility = 3

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        parts = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path
        if path in self.fail:
            kind, payload = self.fail[path]
            if kind == "urlerror":
                raise urllib.error.URLError(f"connection reset while fetching {url}")
            raise urllib.error.HTTPError(url, kind, "error", {}, io.BytesIO(json.dumps(payload).encode()))
        if path == "/api/storesearch/":
            term = params["term"].casefold()
            hits = [
                {"type": "app", "id": a, "name": d["name"], "price": {"currency": "USD", "initial": 2999, "final": 1499},
                 "platforms": {"linux": False}}
                for a, d in self.apps.items() if term in d["name"].casefold()
            ]
            return FakeResponse({"total": len(hits), "items": hits})
        if path == "/api/appdetails":
            appid = int(params["appids"])
            data = self.apps.get(appid)
            return FakeResponse({str(appid): {"success": bool(data), **({"data": data} if data else {})}})
        if path == "/IPlayerService/GetOwnedGames/v1/":
            games = self.owned.get(params["steamid"])
            return FakeResponse({"response": {} if games is None else {"game_count": len(games), "games": games}})
        if path == "/ISteamUser/GetFriendList/v1/":
            return FakeResponse({"friendslist": {"friends": [{"steamid": ALICE}, {"steamid": BOB}]}})
        if path == "/ISteamUser/GetPlayerSummaries/v2/":
            players = [
                {"steamid": ME, "personaname": "Me", "personastate": 1, "communityvisibilitystate": self.my_visibility},
                {"steamid": ALICE, "personaname": "Alice <3", "personastate": 6, "gameextrainfo": "Deep Rock Galactic", "gameid": "300"},
                {"steamid": BOB, "personaname": "Bob", "personastate": 0, "lastlogoff": NOW - 3600},
            ]
            return FakeResponse({"response": {"players": [p for p in players if p["steamid"] in params["steamids"]]}})
        if path == "/ISteamUser/ResolveVanityURL/v1/":
            return FakeResponse({"response": {"success": 1, "steamid": ME}})
        if path == "/IWishlistService/GetWishlist/v1/":
            return FakeResponse({"response": {"items": [
                {"appid": 600, "priority": 2, "date_added": NOW - 100},
                {"appid": 200, "priority": 1, "date_added": NOW - 200},
            ]}})
        if path == "/IStoreBrowseService/GetItems/v1/":
            wanted = [i["appid"] for i in json.loads(params["input_json"])["ids"]]
            items = []
            for appid in wanted:
                item = {"appid": appid, "name": self.apps.get(appid, {}).get("name", f"App {appid}"),
                        "platforms": {"steamos_linux": appid == 300, "steam_deck_compat_category": 3}}
                if appid == 600:
                    item["best_purchase_option"] = {"formatted_final_price": "$9.99", "formatted_original_price": "$19.99",
                                                    "discount_pct": 50, "active_discounts": [{"discount_end_date": NOW + 86400}]}
                else:
                    item["best_purchase_option"] = {"formatted_final_price": "$24.99"}
                items.append(item)
            return FakeResponse({"response": {"store_items": items}})
        if path.startswith("/api/v1/reports/summaries/"):
            appid = int(path.rsplit("/", 1)[1].split(".")[0])
            if appid == 200:
                return FakeResponse({"tier": "platinum", "trendingTier": "platinum", "total": 50, "confidence": "strong"})
            raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b""))
        if path == "/ISteamNews/GetNewsForApp/v2/":
            return FakeResponse({"appnews": {"newsitems": [{
                "title": "Patch 1.2", "date": NOW, "feedlabel": "Community Announcements",
                "contents": "[h1]Fixes[/h1][list][*]Crash fixed[/list]<br>See <a href='x'>notes</a>", "url": "https://x"}]}})
        if path == "/ISteamUserStats/GetNumberOfCurrentPlayers/v1/":
            return FakeResponse({"response": {"player_count": 1234, "result": 1}})
        if path == "/api/featuredcategories":
            special = {"id": 300, "name": "Deep Rock Galactic", "discounted": True, "discount_percent": 60,
                       "original_price": 2999, "final_price": 1199, "currency": "USD", "linux_available": True,
                       "discount_expiration": NOW + 3600}
            return FakeResponse({"specials": {"items": [special, special]}})
        raise AssertionError(f"unexpected request {path}")


def vdf_app(appid, name, flags, size, to_download=0, downloaded=0, last_played=0, installdir=None):
    return (
        '"AppState"\n{\n'
        f'\t"appid"\t\t"{appid}"\n\t"name"\t\t"{name}"\n\t"StateFlags"\t\t"{flags}"\n'
        f'\t"SizeOnDisk"\t\t"{size}"\n\t"BytesToDownload"\t\t"{to_download}"\n'
        f'\t"BytesDownloaded"\t\t"{downloaded}"\n\t"LastPlayed"\t\t"{last_played}"\n'
        + (f'\t"installdir"\t\t"{installdir}"\n' if installdir is not None else "")
        + "}\n"
    )


class FakeDisk:
    """The real shutil, with each library's free space (GB) chosen by the test."""

    def __init__(self, free):
        self.free = free

    def __getattr__(self, name):
        return getattr(shutil, name)

    def disk_usage(self, path):
        return shutil._ntuple_diskusage(0, 0, int(self.free.get(str(path), 100) * 1_000_000_000))


class Sandbox:
    def __init__(self, fake=None, key=KEY, steam_id=""):
        self.fake = fake or FakeSteam()
        self.key = key
        self.steam_id = steam_id

    def __enter__(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="selftest-steam-")).resolve()
        root = self.tmp / "Steam"
        second = self.tmp / "Games"
        # A fake home and /proc, so ~/.steam/steam.pid and running games are the
        # test's own; the stand-in steam command is first on PATH.
        self.saved_env = {k: os.environ.get(k) for k in ("HOME", "PATH")}
        os.environ["HOME"] = str(self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "steam").write_text("#!/bin/sh\n# Stand-in for Steam: the self-test never runs the real one.\nexit 1\n")
        (self.bin / "steam").chmod(0o755)
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{self.saved_env['PATH'] or ''}"
        self.pid_file = self.tmp / ".steam" / "steam.pid"
        self.proc = self.tmp / "proc"
        self.steam_up()
        self.ran = []
        self.commands = []
        self.closes = True
        self.on_start = None
        self.free = {}
        (root / "steamapps").mkdir(parents=True)
        (root / "config").mkdir()
        (second / "steamapps").mkdir(parents=True)
        (root / "steamapps" / "libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n\t"1"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n}\n'
            % (root, second)
        )
        (root / "steamapps" / "appmanifest_100.acf").write_text(
            vdf_app(100, "Detroit: Become Human", 4, 63_000_000_000, last_played=NOW - 86400)
        )
        (root / "steamapps" / "appmanifest_1493710.acf").write_text(vdf_app(1493710, "Proton Experimental", 4, 1_400_000_000))
        (second / "steamapps" / "appmanifest_500.acf").write_text(vdf_app(500, "Saveless Game", 4, 2_000_000_000))
        (second / "steamapps" / "appmanifest_300.acf").write_text(
            vdf_app(300, "Deep Rock Galactic", 1026 | 1048576, 1_000_000_000, 4_000_000_000, 2_000_000_000)
        )
        (root / "config" / "loginusers.vdf").write_text(
            '"users"\n{\n\t"76561198000000009"\n\t{\n\t\t"AccountName"\t\t"oldlogin"\n\t\t"MostRecent"\t\t"0"\n\t\t"Timestamp"\t\t"1"\n\t}\n'
            f'\t"{ME}"\n\t{{\n\t\t"AccountName"\t\t"secretlogin"\n\t\t"PersonaName"\t\t"Yak"\n\t\t"MostRecent"\t\t"1"\n\t\t"Timestamp"\t\t"2"\n\t}}\n}}\n'
        )
        spec = importlib.util.spec_from_file_location("steam_under_test", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.API_KEY = self.key
        module.STEAM_ID_SETTING = self.steam_id
        module.COUNTRY_SETTING = "US"
        module.STEAM_PATH_SETTING = str(root)
        module.CACHE_DIR = None
        module.PROC = self.proc
        module.shutil = FakeDisk(self.free)
        module._open = self.fake
        self.launched = []
        module._launch = self.launched.append
        module._detached = self.stand_in_steam
        module.INSTALL_START_WAIT = 0.3
        module.INSTALL_STALL = 2.0
        module.INSTALL_POLL = 0.05
        module.INSTALL_REPORT_EVERY = 0.0
        module.UNINSTALL_WATCH_SECONDS = 0.2
        module.STEAM_CLOSE_WAIT = 2.0
        module.STEAM_CLOSE_POLL = 0.02
        self.root = root
        self.second = second
        self.module = module
        return self

    def __exit__(self, *exc):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)
        return False

    def steam_up(self):
        self.pid_file.parent.mkdir(exist_ok=True)
        self.pid_file.write_text("4242\n")
        (self.proc / "4242").mkdir(parents=True, exist_ok=True)
        (self.proc / "4242" / "cmdline").write_bytes(b"/home/u/.local/share/Steam/ubuntu12_32/steam\0-silent\0")

    def steam_down(self):
        self.pid_file.unlink(missing_ok=True)
        shutil.rmtree(self.proc / "4242")

    def folders(self):
        """Every path in the sandbox but the fake /proc, bin and ~/.steam (links
        not followed), with each install record's text."""
        found = {}
        for path in self.tmp.rglob("*"):
            where = path.relative_to(self.tmp).as_posix()
            if where.split("/")[0] not in ("proc", "bin", ".steam"):
                found[where] = path.read_text() if path.name.startswith("appmanifest_") else None
        return found

    def stand_in_steam(self, command):
        """Stands in for every detached command: Steam closes a moment after
        -shutdown (unless self.closes is False) and comes back on -silent."""
        self.commands.append(command)
        step = command[1] if len(command) == 2 else repr(command)
        self.ran.append((step, self.folders()))
        if step == "-shutdown" and self.closes:
            def close():
                time.sleep(0.2)
                self.ran.append(("closed", self.folders()))
                self.steam_down()

            threading.Thread(target=close, daemon=True).start()
        elif step == "-silent":
            self.steam_up()
            if self.on_start:
                self.on_start()

    def game_running(self, appid):
        """A game as Steam runs it on Linux, under its reaper."""
        (self.proc / "777").mkdir(parents=True, exist_ok=True)
        (self.proc / "777" / "cmdline").write_bytes(
            b"/home/u/.local/share/Steam/ubuntu12_32/reaper\0SteamLaunch\0AppId=%d\0--\0/games/x\0" % appid
        )

    def call(self, tool, arguments=None):
        reply = self.module._handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}}
        )
        result = reply["result"]
        text = result["content"][0]["text"]
        return result["isError"], (text if result["isError"] else json.loads(text)), text


@case
def tools_match_the_manifest():
    with Sandbox() as box:
        listed = box.module._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    declared = {t["name"]: t["threat_level"] for t in json.loads(MANIFEST.read_text())["tools"]}
    check(sorted(t["name"] for t in listed) == sorted(declared), "the server offers exactly the tools its manifest declares")
    # Yakup's decision (2026-11-23): Steam does these through its own client and windows.
    check(
        all(declared.get(t) == "safe" for t in ("install_game", "play_game", "uninstall_game")),
        "installing, starting and uninstalling through Steam don't ask first",
    )
    check(all(declared.get(t) == "elevated" for t in ("friends", "games_in_common")), "other people's activity asks first")
    # No Steam window asks for these (#148), so JARVIS does; deleting with none at all is dangerous.
    check(declared.get("install_game_unattended") == "elevated", "an unattended install asks first")
    check(declared.get("uninstall_game_unattended") == "dangerous", "an unattended uninstall is dangerous")
    tools = {t["name"]: t for t in json.loads(MANIFEST.read_text())["tools"]}
    check(tools["install_game"].get("blocking") is True and tools["install_game"].get("suggestedRemindAfter"),
          "install_game is blocking, so reminders carry its progress")
    check(tools["install_game_unattended"].get("blocking") is True
          and tools["install_game_unattended"].get("suggestedRemindAfter"), "and so is install_game_unattended")
    said = {t["name"]: t["description"] for t in listed}
    security = json.loads(MANIFEST.read_text())["trust"]["securityNotes"]
    check(all("Steam's files" in said[t] and "restarts Steam" in said[t] and "windows" in said[t]
              for t in ("install_game_unattended", "uninstall_game_unattended")),
          "the unattended tools say they change Steam's files and restart Steam, closing its windows")
    check("change Steam's files and restart Steam, closing its windows" in security, "and so do the securityNotes")
    check(not any("buy" in t or "purchase" in t for t in declared), "no tool buys anything")


@case
def the_key_goes_only_to_the_api_and_never_reaches_a_reply():
    with Sandbox() as box:
        box.call("game_details", {"game": 200})
        box.call("my_library")
        box.call("linux_compatibility", {"game": 200})
        for url in box.fake.urls:
            host = urllib.parse.urlsplit(url).hostname
            if KEY in url:
                check(host == "api.steampowered.com", f"the key went only to api.steampowered.com ({host})")
        check(any(KEY in u for u in box.fake.urls), "the key was used where it is needed")
        check(not any(KEY in u for u in box.fake.urls if "GetItems" in u or "GetNumberOfCurrentPlayers" in u),
              "keyless Web API calls don't carry the key")
        box.fake.fail["/IPlayerService/GetOwnedGames/v1/"] = ("urlerror", None)
        error, _, text = box.call("my_library")
        check(error and KEY not in text and "<api key>" in text, "an error that echoes the URL has the key scrubbed")


@case
def a_redirect_elsewhere_is_refused():
    with Sandbox() as box:
        module = box.module
        handler = module._PinnedRedirects()
        req = module.urllib.request.Request("https://store.steampowered.com/api/appdetails?appids=1")
        try:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
            refused = False
        except module.SteamError:
            refused = True
        check(refused, "a redirect to another host is refused")
        kept = handler.redirect_request(req, None, 302, "Found", {}, "https://store.steampowered.com/app/1")
        check(kept is not None, "a redirect within Steam's hosts is followed")


@case
def loading_the_server_creates_nothing():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="selftest-steam-load-"))
    saved = os.environ.get("XDG_CACHE_HOME")
    os.environ["XDG_CACHE_HOME"] = str(tmp)
    try:
        spec = importlib.util.spec_from_file_location("steam_load_test", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        check(not any(tmp.iterdir()), "importing the server makes no cache folder")
        check(module.CACHE_DIR == tmp / "jarvis-steam", "the cache lives under XDG_CACHE_HOME")
    finally:
        if saved is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = saved
        shutil.rmtree(tmp, ignore_errors=True)


@case
def every_library_is_read_and_runtimes_are_not_games():
    with Sandbox() as box:
        _, result, _ = box.call("installed_games")
        names = [g["name"] for g in result["installed"]]
        check(result["games"] == 3, "three games across two library folders")
        check("Proton Experimental" not in names, "Proton is not listed as a game")
        check(names[0] == "Detroit: Become Human", "sorted by size, biggest first")
        check(len(result["libraries"]) == 2 and all("free_gb" in lib for lib in result["libraries"]),
              "each library shows its free space")
        _, with_tools, _ = box.call("installed_games", {"include_tools": True})
        check(any(g["name"] == "Proton Experimental" for g in with_tools["installed"]), "include_tools lists runtimes")
        _, downloads, _ = box.call("downloads")
        rows = downloads["downloads"]
        check(len(rows) == 1 and rows[0]["name"] == "Deep Rock Galactic", "only the game mid-download is listed")
        check(rows and rows[0]["progress_percent"] == 50.0 and rows[0]["status"] == "downloading",
              "progress comes from BytesDownloaded / BytesToDownload")


@case
def the_login_name_never_leaves_the_computer():
    with Sandbox() as box:
        texts = [box.call(t)[2] for t in ("my_wishlist", "my_library", "friends", "installed_games")]
        check(all("secretlogin" not in t and "oldlogin" not in t for t in texts), "no reply contains a login name")
        check(any(f"steamid={ME}" in u for u in box.fake.urls), "the most recently signed-in account is the one asked about")
        check(not any("secretlogin" in u for u in box.fake.urls), "the login name is never sent anywhere")


@case
def the_profile_setting_takes_ids_links_and_names():
    with Sandbox(steam_id=f"https://steamcommunity.com/profiles/{ALICE}/") as box:
        check(box.module._my_steam_id() == ALICE, "a profile link gives its SteamID64")
    with Sandbox(steam_id="https://steamcommunity.com/id/yakup") as box:
        check(box.module._my_steam_id() == ME, "a custom URL name is resolved through Steam")
        check(any("ResolveVanityURL" in u and "vanityurl=yakup" in u for u in box.fake.urls), "ResolveVanityURL was asked")
    with Sandbox(steam_id="yakup", key="") as box:
        error, _, text = box.call("my_wishlist")
        check(error and "steamcommunity.com/dev/apikey" in text, "a custom URL name without a key says how to get one")


@case
def games_are_found_on_this_computer_first():
    with Sandbox() as box:
        check(box.module._resolve("detroit")[0] == 100, "a partial name matches the installed game")
        check(box.module._resolve("detroit")[2] == "installed on this computer", "and says where it was found")
        check(box.module._resolve("Hades")[0] == 200, "a name not installed is found in the library or store")
        check(box.module._resolve("620")[0] == 620, "digits are an app id")
        check(box.module._resolve("https://store.steampowered.com/app/400/Free_Thing/")[0] == 400, "a store link works")


@case
def installing_never_buys():
    with Sandbox() as box:
        _, result, _ = box.call("install_game", {"game": 600})
        check(not box.launched, "a paid game the user doesn't own opens nothing")
        check("can't buy" in result["message"], "and the reply says JARVIS can't buy it")
        _, result, _ = box.call("install_game", {"game": "Hades"})
        check(box.launched == ["steam://install/200"], "an owned game opens Steam's install window")
        check(result["outcome"] == "not started" and result["installed"] is False,
              "nothing pressed in Steam's window: it says nothing started")
        box.launched.clear()
        box.call("install_game", {"game": 400})
        check(box.launched == ["steam://install/400"], "a free game can be installed without owning it")
        box.launched.clear()
        _, result, _ = box.call("install_game", {"game": "detroit"})
        check(not box.launched and result["message"] == "Already installed.", "an installed game is not reinstalled")
    with Sandbox(key="") as box:
        _, result, _ = box.call("install_game", {"game": 600})
        check(box.launched == ["steam://install/600"], "without a key, Steam's own window decides")
        check(any("ownership wasn't checked" in n for n in result["notes"]), "and the reply says ownership wasn't checked")


@case
def uninstalling_warns_about_saves():
    with Sandbox() as box:
        _, result, _ = box.call("uninstall_game", {"game": "Saveless"})
        check(box.launched == ["steam://uninstall/500"], "uninstall opens Steam's own confirmation")
        check(result["uninstalled"] is False and "still installed" in result["message"],
              "while Steam's question is open, the game is reported as still installed")
        check(any("Steam Cloud" in n for n in result["notes"]), "a game without Steam Cloud gets a saves warning")
        box.launched.clear()
        _, result, _ = box.call("uninstall_game", {"game": "detroit"})
        check(not any("Steam Cloud" in n for n in result["notes"]), "a Steam Cloud game gets no warning")
        box.launched.clear()
        error, _, _ = box.call("uninstall_game", {"game": 600})
        check(error and not box.launched, "a game that isn't installed is refused")
        error, _, text = box.call("play_game", {"game": "Deep Rock"})
        check(error and not box.launched and "not installed yet" in text, "a game mid-download can't be started")
        box.call("play_game", {"game": "detroit"})
        check(box.launched == ["steam://rungameid/100"], "an installed game starts through Steam")


@case
def private_profiles_are_explained():
    with Sandbox() as box:
        box.fake.owned[ME] = None
        error, _, text = box.call("my_library")
        check(error and "Privacy Settings" in text, "hidden game details point at the privacy setting")
    with Sandbox() as box:
        box.fake.fail["/ISteamUser/GetFriendList/v1/"] = (401, {})
        error, _, text = box.call("friends")
        # The first live test: a working key, a hidden list, and "the key is wrong".
        check(error and "isn't public" in text and "Friends List to Public" in text,
              "a hidden friends list is named as the cause")
        check("STEAM_API_KEY" not in text and "revoked" not in text, "and the working key is not blamed")
        error, _, text = box.call("games_in_common", {"friends": ["alice"]})
        check(error and "isn't public" in text, "games_in_common says the same")
        box.fake.my_visibility = 1
        error, _, text = box.call("friends")
        check(error and "My Profile and Friends List to Public" in text, "a private profile is named as the cause")
        box.fake.fail["/ISteamUser/GetPlayerSummaries/v2/"] = (401, {})
        error, _, text = box.call("friends")
        check(error and "STEAM_API_KEY" in text, "a key Steam refuses everywhere is still blamed on the key")
    with Sandbox(key="") as box:
        error, _, text = box.call("my_library")
        check(error and "steamcommunity.com/dev/apikey" in text, "no key says where to get one")


@case
def the_wishlist_keeps_its_order_and_finds_sales():
    with Sandbox() as box:
        _, result, _ = box.call("my_wishlist")
        check([g["appid"] for g in result["games"]] == [200, 600], "the user's priority order is kept")
        _, result, _ = box.call("my_wishlist", {"on_sale_only": True})
        games = result["games"]
        check(len(games) == 1 and games[0]["discount_percent"] == 50 and games[0].get("sale_ends"),
              "on_sale_only keeps the discounted game, with when the sale ends")


@case
def friends_and_shared_games():
    with Sandbox() as box:
        _, result, _ = box.call("friends")
        check(len(result["shown"]) == 1 and result["shown"][0]["playing"] == "Deep Rock Galactic",
              "online friends are listed with what they're playing")
        check(result["shown"][0]["status"] == "looking to play", "persona states are named")
        _, result, _ = box.call("friends", {"online_only": False})
        check(len(result["shown"]) == 2, "online_only false lists everyone")
        _, result, _ = box.call("games_in_common", {"friends": ["alice", "bob"]})
        check([g["appid"] for g in result["games"]] == [300], "only shared multiplayer games, by default")
        check(any("private" in n for n in result["notes"]), "a friend with private game details is named, not guessed")
        _, result, _ = box.call("games_in_common", {"friends": ["alice"], "multiplayer_only": False})
        check(sorted(g["appid"] for g in result["games"]) == [200, 300], "multiplayer_only false lists every shared game")


@case
def store_text_is_plain_and_linux_is_judged():
    with Sandbox() as box:
        _, news, _ = box.call("game_news", {"game": 300})
        summary = news["news"][0]["summary"]
        check("[" not in summary and "<" not in summary and "Crash fixed" in summary, "BBCode and HTML are stripped")
        check(any("feeds=steam_community_announcements" in u for u in box.fake.urls), "news defaults to official announcements")
        _, details, _ = box.call("game_details", {"game": 200})
        check(details["description"] == "Bold claims & more", "descriptions are plain text")
        check(details["storage_needed"] == "12 GB" and details["playing_now"] == 1234, "storage and players are read")
        _, compat, _ = box.call("linux_compatibility", {"game": 300})
        check(compat["linux_native"] and compat["verdict"] == "runs natively on Linux", "a native game is native")
        check("no reports" in str(compat["protondb"]), "a game ProtonDB doesn't know says so")
        _, compat, _ = box.call("linux_compatibility", {"game": 200})
        check(compat["protondb"]["tier"] == "platinum" and "perfectly" in compat["verdict"], "ProtonDB's tier sets the verdict")
        _, sales, _ = box.call("store_highlights")
        check(len(sales["games"]) == 1 and sales["games"][0]["discount_percent"] == 60, "duplicate store-front entries are merged")


@case
def choices_are_read_as_a_model_spells_them():
    with Sandbox() as box:
        # The first live test: "games in trend" came as kind "top sellers" and was refused.
        for spelled in ("top sellers", "Top-Sellers", "trending"):
            failed, result, text = box.call("store_highlights", {"kind": spelled})
            check(not failed and result["kind"] == "top_sellers", f"kind {spelled!r} is top_sellers")
        _, result, _ = box.call("store_highlights", {"kind": "sales"})
        check(result["kind"] == "specials", "kind 'sales' is specials")
        failed, _, _ = box.call("installed_games", {"sort": "Last played"})
        check(not failed, "sort 'Last played' is last_played")
        failed, _, text = box.call("store_highlights", {"kind": "cheapest"})
        check(failed and "specials, top_sellers, new_releases, coming_soon" in text, "anything else is refused with the choices")


@case
def an_uninstall_reports_what_steam_did():
    # The live test: steam://uninstall on a game mid-download cancelled and
    # removed it at once, while the tool said Steam was asking to confirm.
    with Sandbox() as box:
        box.module.UNINSTALL_WATCH_SECONDS = 2

        def steam_removes(url):
            box.launched.append(url)
            for found in box.tmp.rglob(f"appmanifest_{url.rsplit('/', 1)[1]}.acf"):
                found.unlink()

        box.module._launch = steam_removes
        _, result, _ = box.call("uninstall_game", {"game": "Deep Rock"})
        check(result["uninstalled"] is True and "cancelled the download" in result["message"],
              "a download Steam cancels is reported as cancelled")
        check("still installed" not in result["message"] and "until you confirm" not in result["message"],
              "and not as waiting for a question")
        _, result, _ = box.call("uninstall_game", {"game": "Saveless"})
        check(result["uninstalled"] is True and "uninstalled Saveless Game without asking" in result["message"],
              "an installed game Steam removes at once is reported as removed")


def _steam_downloads(box, appid, name, steps):
    """Stand in for Steam after steam://install: write the app's record through
    `steps` of (state flags, bytes downloaded), or remove it on None."""
    import threading

    path = box.root / "steamapps" / f"appmanifest_{appid}.acf"

    def run():
        for step in steps:
            time.sleep(0.15)
            if step is None:
                path.unlink(missing_ok=True)
            else:
                flags, done = step
                path.write_text(vdf_app(appid, name, flags, done, 2_000_000_000, done))

    def launch(url):
        box.launched.append(url)
        threading.Thread(target=run, daemon=True).start()

    box.module._launch = launch


@case
def an_install_is_followed_to_its_end():
    import contextlib

    downloading = 1026 | 1048576
    with Sandbox() as box:
        _steam_downloads(box, 200, "Hades", [(downloading, 500_000_000), (downloading, 1_500_000_000), (4, 2_000_000_000)])
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            _, result, _ = box.call("install_game", {"game": "Hades"})
        check(result["outcome"] == "installed" and result["installed"] is True, "a finished download is reported as installed")
        check("Steam started the download" in said.getvalue() and "%" in said.getvalue(),
              "progress goes to stderr, where reminders carry it")
    with Sandbox() as box:
        # R.E.P.O. in the live test: cancelled while it downloaded.
        _steam_downloads(box, 200, "Hades", [(downloading, 500_000_000), None])
        with contextlib.redirect_stderr(io.StringIO()):
            _, result, _ = box.call("install_game", {"game": "Hades"})
        check(result["outcome"] == "cancelled", "a download removed midway is reported as cancelled")
    with Sandbox() as box:
        box.module.INSTALL_STALL = 0.4
        _steam_downloads(box, 200, "Hades", [(downloading, 500_000_000)])
        with contextlib.redirect_stderr(io.StringIO()):
            _, result, _ = box.call("install_game", {"game": "Hades"})
        check(result["outcome"] == "stalled" and result["progress_percent"] == 25.0,
              "a download that stops moving ends the call with its progress")


DOWNLOADING = 1026 | 1048576


def _downloads_after_start(box, appid, name, steps):
    """Stand in for Steam once started again: it takes up the record the
    unattended install wrote and moves it through `steps` of (flags, bytes)."""

    def run():
        for flags, done in steps:
            time.sleep(0.15)
            for record in box.tmp.rglob(f"appmanifest_{appid}.acf"):
                record.write_text(vdf_app(appid, name, flags, done, 2_000_000_000, done))

    box.on_start = lambda: threading.Thread(target=run, daemon=True).start()


def _quietly(box, tool, arguments):
    import contextlib

    with contextlib.redirect_stderr(io.StringIO()):
        return box.call(tool, arguments)


@case
def an_unattended_install_writes_the_record_while_steam_is_closed():
    record = "Games/steamapps/appmanifest_200.acf"
    with Sandbox() as box:
        box.free.update({str(box.root): 50, str(box.second): 80})
        _downloads_after_start(box, 200, "Hades", [(1026, 0), (DOWNLOADING, 1_000_000_000), (4, 2_000_000_000)])
        failed, result, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(not failed and result["outcome"] == "installed" and result["installed"] is True,
              "the download Steam does by itself is followed to installed")
        check(result["restarted_steam"] is True and result["library"] == str(box.second),
              "Steam was restarted, and the library with the most free space was used")
        steps = [step for step, _ in box.ran]
        check(steps == ["-shutdown", "closed", "-silent"], f"Steam is shut down, closes, then starts silently ({steps})")
        check(all(c[0] == str(box.bin / "steam") for c in box.commands), "only the (stand-in) steam command ran")
        check(len(box.ran) == 3 and record not in box.ran[1][1] and record in box.ran[2][1],
              "the record is written after Steam closed and before it starts again")
        state = box.module._parse_vdf(box.ran[2][1].get(record) or "").get("AppState") or {}
        check(state == {"appid": "200", "Universe": "1", "name": "Hades", "installdir": "Hades", "StateFlags": "1026"},
              f"the record says: update required for Hades in common/Hades ({state})")
    with Sandbox() as box:
        box.steam_down()
        failed, result, text = _quietly(box, "install_game_unattended", {"game": "Hades", "library": str(box.root)})
        check(not failed and [step for step, _ in box.ran] == ["-silent"] and result["restarted_steam"] is False,
              "Steam that wasn't running is just started, after the record is written")
        check((box.root / "steamapps" / "appmanifest_200.acf").is_file(), "into the library named")
        check(result.get("outcome") == "not started" and "auto-update" in result.get("message", ""),
              "a record Steam doesn't take up is reported as not started, not as a download")


@case
def an_unattended_install_refuses_before_changing_anything():
    with Sandbox() as box:
        _, result, _ = _quietly(box, "install_game_unattended", {"game": 600})
        check("can't buy" in result["message"] and not box.ran, "a paid game the user doesn't own is refused")
        box.game_running(100)
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(failed and "Detroit: Become Human is running" in text and not box.ran,
              "a running game is named, and Steam is left alone")
    with Sandbox() as box:
        box.free.update({str(box.root): 3, str(box.second): 5})
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(failed and "needs about 12 GB" in text and not box.ran, "no library with room is refused")
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades", "library": "/nowhere"})
        check(failed and "not one of the Steam libraries" in text and not box.ran, "a library Steam doesn't have is refused")
        _, result, _ = _quietly(box, "install_game_unattended", {"game": "detroit"})
        check(result["message"] == "Already installed." and not box.ran, "an installed game is left alone")
    with Sandbox() as box:
        outside = box.tmp / "outside"
        outside.mkdir()
        common = box.root / "steamapps" / "common"
        common.mkdir()
        (common / "Hades").symlink_to(outside)
        box.free.update({str(box.root): 80, str(box.second): 50})
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(failed and "Refusing the game folder" in text and not box.ran
              and not (box.root / "steamapps" / "appmanifest_200.acf").exists(),
              "a game folder that links out of the library is refused")
        box.closes = False
        box.module.STEAM_CLOSE_WAIT = 0.3
        (common / "Hades").unlink()
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(failed and "still running" in text and [s for s, _ in box.ran] == ["-shutdown"]
              and not (box.root / "steamapps" / "appmanifest_200.acf").exists(),
              "Steam that doesn't close in time: the wait ends, nothing is written")
    with Sandbox() as box:
        box.fake.apps[700] = app(700, '../../Evil" "BetaKey" "x', free=True)
        failed, result, text = _quietly(box, "install_game_unattended", {"game": 700})
        written = next(box.tmp.rglob("appmanifest_700.acf"), None)
        state = box.module._parse_vdf(written.read_text() if written else "").get("AppState") or {}
        check(not failed and state.get("installdir") == "Evil BetaKey x", f"a store name can't leave steamapps/common ({state.get('installdir')!r})")
        check(set(state) == {"appid", "Universe", "name", "installdir", "StateFlags"}, f"nor add keys to the record ({sorted(state)})")


def _uninstall_box(box):
    """Saveless Game in the second library, with a folder holding a link out."""
    steamapps = box.second / "steamapps"
    (steamapps / "appmanifest_500.acf").write_text(vdf_app(500, "Saveless Game", 4, 2_000_000_000, installdir="Saveless Game"))
    game = steamapps / "common" / "Saveless Game"
    (game / "sub").mkdir(parents=True)
    (game / "sub" / "save.dat").write_text("save")
    outside = box.tmp / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (game / "link").symlink_to(outside)
    (steamapps / "common" / "Other").mkdir()
    (steamapps / "common" / "Other" / "keep.txt").write_text("keep")
    return game, outside


@case
def an_unattended_uninstall_deletes_one_game_folder_and_its_record():
    with Sandbox() as box:
        game, outside = _uninstall_box(box)
        before = box.folders()
        failed, result, text = _quietly(box, "uninstall_game_unattended", {"game": "Saveless Game"})
        check(not failed and result["uninstalled"] is True and result["freed_gb"] == 2.0
              and result["restarted_steam"] is True, "the game is uninstalled and its size reported")
        steps = [step for step, _ in box.ran]
        check(steps == ["-shutdown", "closed", "-silent"], f"Steam is shut down, closes, then starts silently ({steps})")
        check(len(box.ran) == 3 and box.ran[1][1] == before, "nothing is deleted while Steam is still running")
        folder = "Games/steamapps/common/Saveless Game"
        gone = {"Games/steamapps/appmanifest_500.acf", folder, f"{folder}/sub", f"{folder}/sub/save.dat", f"{folder}/link"}
        check(gone <= set(before) and box.folders() == {k: v for k, v in before.items() if k not in gone},
              "exactly the game's folder and its record are gone, and nothing else changed")
        check((outside / "keep.txt").is_file() and (box.second / "steamapps" / "common" / "Other" / "keep.txt").is_file(),
              "a link inside the game folder is not followed, and other folders are kept")
        check(any("may have been deleted" in n for n in result["notes"]), "saves outside Steam Cloud are named")
    with Sandbox() as box:
        _uninstall_box(box)
        box.steam_down()
        _, result, _ = _quietly(box, "uninstall_game_unattended", {"game": "Saveless Game"})
        check(result["restarted_steam"] is False and not box.ran, "Steam that wasn't running is not started")
    with Sandbox() as box:
        _uninstall_box(box)
        box.pid_file.unlink()  # A Snap or Flatpak Steam keeps steam.pid in its own home.
        _, result, _ = _quietly(box, "uninstall_game_unattended", {"game": 500})
        check([step for step, _ in box.ran] == ["-shutdown", "closed", "-silent"] and result["restarted_steam"] is True,
              "a running Steam without ~/.steam/steam.pid is still closed before anything is deleted")
    with Sandbox() as box:
        game, _ = _uninstall_box(box)
        failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": "Saveless"})
        check(failed and "exact name" in text and not box.ran and game.is_dir(),
              "a near match to an installed game's name is refused, and nothing is deleted")


@case
def an_unattended_uninstall_needs_the_exact_name_even_when_it_is_not_latin():
    with Sandbox() as box:
        steamapps = box.second / "steamapps"
        (steamapps / "appmanifest_500.acf").unlink()
        (steamapps / "appmanifest_800.acf").write_text(vdf_app(800, "Мор", 4, 1, installdir="Мор"))
        (steamapps / "common" / "Мор").mkdir(parents=True)
        failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": "Тургор"})
        check(failed and not box.ran and (steamapps / "common" / "Мор").is_dir(),
              f"a different non-Latin name is not an exact match ({text!r})")


@case
def an_unattended_install_that_cannot_write_leaves_no_record():
    with Sandbox() as box:
        real = open

        def full_disk(path, mode="r", *a, **k):
            handle = real(path, mode, *a, **k)
            if "appmanifest_200" in str(path):
                handle.write = lambda _: (_ for _ in ()).throw(OSError(28, "No space left on device"))
            return handle

        box.module.open = full_disk
        failed, _, text = _quietly(box, "install_game_unattended", {"game": "Hades"})
        check(failed and "No space" in text and not list(box.tmp.rglob("appmanifest_200.acf")),
              f"a failed write removes the partial record ({text!r})")


@case
def an_unattended_uninstall_refuses_paths_out_of_the_library():
    with Sandbox() as box:
        _, outside = _uninstall_box(box)
        common = box.root / "steamapps" / "common"
        common.mkdir()
        (common / "Detroit").symlink_to(outside)
        (common / "Kept").mkdir()
        (common / "Kept" / "keep.txt").write_text("keep")
        (common / "Linked").symlink_to(common / "Kept")
        record = box.root / "steamapps" / "appmanifest_100.acf"
        for installdir, why in (("Detroit", "a game folder that is a link out"), ("Linked", "a link to another folder"),
                                ("../../outside", "'..'"), (str(outside), "an absolute path"), ("", "an empty folder name")):
            record.write_text(vdf_app(100, "Detroit: Become Human", 4, 63_000_000_000, installdir=installdir))
            failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": 100})
            check(failed and "Refusing the game folder" in text and not box.ran and record.is_file()
                  and (outside / "keep.txt").is_file() and (common / "Kept" / "keep.txt").is_file(),
                  f"{why} is refused, and nothing is deleted")
        (box.second / "steamapps" / "appmanifest_300.acf").write_text(
            vdf_app(300, "Deep Rock Galactic", 4, 1, installdir="Saveless Game"))
        failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": "Saveless Game"})
        check(failed and "belongs to Deep Rock Galactic as well" in text and not box.ran,
              "a folder another game's record names is not deleted")
        failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": 600})
        check(failed and "not installed" in text and not box.ran, "a game that isn't installed is refused")
    with Sandbox() as box:
        game, _ = _uninstall_box(box)
        box.game_running(300)
        failed, _, text = _quietly(box, "uninstall_game_unattended", {"game": "Saveless Game"})
        check(failed and "is running" in text and not box.ran and game.is_dir(), "a running game stops the uninstall")


@case
def steam_links_are_handed_off_detached():
    with Sandbox() as box:
        module = importlib.util.module_from_spec(importlib.util.spec_from_file_location("steam_launch", SERVER))
        module.__spec__.loader.exec_module(module)
        seen = {}

        def fake_popen(command, **kwargs):
            seen["command"] = command
            seen.update(kwargs)

        module.subprocess.Popen = fake_popen
        module.shutil.which = lambda name: "/usr/bin/" + name
        if sys.platform.startswith("linux"):
            module._launch("steam://install/200")
            check(seen.get("command") == ["xdg-open", "steam://install/200"], "the link goes to xdg-open")
            check(seen.get("stdout") is module.subprocess.DEVNULL and seen.get("stdin") is module.subprocess.DEVNULL,
                  "the child gets nothing of the MCP wire")
            check(seen.get("start_new_session") is True, "and outlives the call")
            os.environ["STEAM_API_KEY"] = "SECRETKEY123"
            try:
                module._detached(["/usr/bin/steam", "-silent"])
            finally:
                os.environ.pop("STEAM_API_KEY")
            env = seen.get("env", os.environ | {"STEAM_API_KEY": "SECRETKEY123"})
            check("STEAM_API_KEY" not in env and env.get("PATH") == os.environ.get("PATH"),
                  "Steam (and the games it starts) never inherit the Web API key")


def main() -> int:
    global running
    if not SERVER.is_file():
        print(f"FAIL: {SERVER} not found")
        return 1

    for fn in CASES:
        running = fn.__name__
        print(f"  {running}")
        # A case that raises is a failure, not the end of the run: a crash in
        # one would otherwise hide every result after it.
        try:
            fn()
        except Exception as exc:
            check(False, f"raised {type(exc).__name__}: {exc}")

    if FAILURES:
        print(f"\nFAIL: {len(FAILURES)} self-test assertion(s) failed.")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("\nOK: steam self-test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

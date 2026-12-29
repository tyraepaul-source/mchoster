"""The game settings in server.properties, explained.

Every setting a server's file has can be changed on its Settings tab. The ones listed
here get a name, the right kind of field and a word of help; one that Minecraft adds
later still shows up, under its own name.
"""
import re

# key: (label, kind, detail, help). Kinds: text | number (low, high) | bool | select (choices)
WORLD_KINDS = ("minecraft:normal", "minecraft:flat", "minecraft:large_biomes", "minecraft:amplified")
MODES = ("survival", "creative", "adventure", "spectator")
LEVELS = ("peaceful", "easy", "normal", "hard")
NEW_WORLD = "Only counts when a world is created"
BIG = 2_147_483_647

JAVA_MAIN = ("motd", "max-players", "gamemode", "difficulty", "view-distance", "simulation-distance", "region-threads", "connection-throttle")
JAVA = {
    "motd": ("Message in the server list", "text", "", ""),
    "max-players": ("Player limit", "number", (1, 1000), ""),
    "connection-throttle": ("Wait between joins (milliseconds)", "number", (-1, 600_000),
                            "For each address. 0 is off, which suits servers behind the routing: there, all players share one address"),
    "region-threads": ("Threads for the world", "number", (0, 1024),
                       "How many parts of the world can run at once. 0 is half of the server's threads"),
    "gamemode": ("Game mode", "select", MODES, ""),
    "difficulty": ("Difficulty", "select", LEVELS, ""),
    "view-distance": ("View distance (chunks)", "number", (3, 32), ""),
    "simulation-distance": ("Simulation distance (chunks)", "number", (3, 32), ""),
    "pvp": ("Players can fight each other", "bool", "", ""),
    "hardcore": ("Hardcore", "bool", "", "Whoever dies can only watch from then on"),
    "white-list": ("Whitelist", "bool", "", "Only listed players can join"),
    "enforce-whitelist": ("Kick players taken off the whitelist", "bool", "", ""),
    "online-mode": ("Online mode", "bool", "", "Checks players' accounts with Mojang. Turn off only if you know why. Without it, anyone can join under any name"),
    "enable-command-block": ("Command blocks", "bool", "", ""),
    "allow-flight": ("Allow flying", "bool", "", "For mods that make players fly. Otherwise they may be kicked"),
    "force-gamemode": ("Always put players in the game mode above", "bool", "", ""),
    "spawn-monsters": ("Monsters", "bool", "", ""),
    "spawn-animals": ("Animals", "bool", "", ""),
    "spawn-npcs": ("Villagers", "bool", "", ""),
    "allow-nether": ("Nether", "bool", "", ""),
    "generate-structures": ("Villages, temples and other structures", "bool", "", NEW_WORLD),
    "spawn-protection": ("Protected area around spawn (blocks)", "number", (0, 10_000), "Only operators can build there. 0 turns it off"),
    "player-idle-timeout": ("Kick players who are away (minutes)", "number", (0, 100_000), "0 means never"),
    "pause-when-empty-seconds": ("Pause when nobody is on (seconds)", "number", (-1, BIG), "0 or less means never"),
    "level-seed": ("World seed", "text", "", NEW_WORLD),
    "level-type": ("World type", "select", WORLD_KINDS, NEW_WORLD),
    "level-name": ("World folder", "text", "", "Another name starts another world. The old one stays under Files"),
    "generator-settings": ("World generator settings", "text", "", NEW_WORLD),
    "max-world-size": ("Largest world radius (blocks)", "number", (1, 29_999_984), ""),
    "resource-pack": ("Resource pack address", "text", "", "A link players' games download it from"),
    "resource-pack-prompt": ("Resource pack message", "text", "", ""),
    "resource-pack-sha1": ("Resource pack checksum (SHA-1)", "text", "", ""),
    "resource-pack-id": ("Resource pack ID", "text", "", ""),
    "require-resource-pack": ("Players must use the resource pack", "bool", "", ""),
    "op-permission-level": ("What operators may do", "select", ("1", "2", "3", "4"), "4 is everything, 1 only gets around spawn protection"),
    "function-permission-level": ("What functions may do", "select", ("1", "2", "3", "4"), ""),
    "enable-status": ("Show up as online in the server list", "bool", "", "Without it, this site can't show who is playing either"),
    "hide-online-players": ("Hide who is playing in the server list", "bool", "", ""),
    "enforce-secure-profile": ("Only players with signed chat", "bool", "", ""),
    "prevent-proxy-connections": ("Refuse players behind a VPN or proxy", "bool", "", ""),
    "accepts-transfers": ("Accept players sent here by other servers", "bool", "", ""),
    "log-ips": ("Write players' IP addresses to the log", "bool", "", ""),
    "broadcast-console-to-ops": ("Show console commands to operators", "bool", "", ""),
    "entity-broadcast-range-percentage": ("How far away creatures are visible (%)", "number", (10, 1000), ""),
    "max-tick-time": ("Stop the server if it freezes (milliseconds)", "number", (-1, BIG), "-1 means never"),
    "max-chained-neighbor-updates": ("Limit of chained block updates", "number", (-1, BIG), ""),
    "network-compression-threshold": ("Compress packets from (bytes)", "number", (-1, BIG), "-1 turns it off"),
    "rate-limit": ("Most packets a player may send per second", "number", (0, BIG), "0 means no limit"),
    "region-file-compression": ("Compression of world files", "select", ("deflate", "lz4", "none"), ""),
    "sync-chunk-writes": ("Write chunks to disk right away", "bool", "", ""),
    "use-native-transport": ("Faster networking on Linux", "bool", "", ""),
    "bug-report-link": ("Link for bug reports", "text", "", ""),
    "enable-query": ("Query protocol", "bool", "", "Its port isn't reachable from outside"),
    "query.port": ("Query port", "number", (1, 65535), ""),
    "enable-rcon": ("Remote console (RCON)", "bool", "", "Its port isn't reachable from outside. Use the Console tab instead"),
    "rcon.port": ("Remote console port", "number", (1, 65535), ""),
    "rcon.password": ("Remote console password", "text", "", ""),
    "broadcast-rcon-to-ops": ("Show remote console commands to operators", "bool", "", ""),
    "enable-jmx-monitoring": ("JMX monitoring", "bool", "", ""),
    "initial-enabled-packs": ("Data packs turned on in a new world", "text", "", NEW_WORLD),
    "initial-disabled-packs": ("Data packs turned off in a new world", "text", "", NEW_WORLD),
    "text-filtering-config": ("Chat filter settings", "text", "", ""),
    "text-filtering-version": ("Chat filter version", "number", (0, 100), ""),
    "status-heartbeat-interval": ("Status heartbeat (seconds)", "number", (0, BIG), ""),
    "debug": ("Debug mode", "bool", "", ""),
}

BEDROCK_MAIN = ("server-name", "max-players", "gamemode", "difficulty", "view-distance", "tick-distance")
BEDROCK = {
    "server-name": ("Name in the server list", "text", "", ""),
    "max-players": ("Player limit", "number", (1, 1000), ""),
    "gamemode": ("Game mode", "select", MODES[:3], ""),
    "difficulty": ("Difficulty", "select", LEVELS, ""),
    "view-distance": ("View distance (chunks)", "number", (5, 96), ""),
    "tick-distance": ("Simulation distance (chunks)", "number", (4, 12), ""),
    "allow-list": ("Allowlist", "bool", "", "Only players in allowlist.json can join. Add them in the console: allowlist add Name"),
    "online-mode": ("Online mode", "bool", "", "Checks players' accounts with Xbox. Turn off only if you know why. Without it, anyone can join under any name"),
    "allow-cheats": ("Cheats", "bool", "", "Commands like /give and /tp"),
    "force-gamemode": ("Always put players in the game mode above", "bool", "", ""),
    "default-player-permission-level": ("New players are", "select", ("visitor", "member", "operator"), ""),
    "player-idle-timeout": ("Kick players who are away (minutes)", "number", (0, 100_000), "0 means never"),
    "texturepack-required": ("Players must use the world's resource packs", "bool", "", ""),
    "level-name": ("World folder", "text", "", "Another name starts another world. The old one stays under Files"),
    "level-seed": ("World seed", "text", "", NEW_WORLD),
    "chat-restriction": ("Chat", "select", ("None", "Dropped", "Disabled"), "None is normal chat"),
    "disable-custom-skins": ("Only skins from the Marketplace", "bool", "", ""),
    "disable-player-interaction": ("Players can't interact with each other", "bool", "", ""),
    "max-threads": ("Most threads to use", "number", (0, 1024), "0 means as many as possible"),
    "compression-threshold": ("Compress packets from (bytes)", "number", (0, 65535), ""),
    "compression-algorithm": ("Compression of packets", "select", ("zlib", "snappy"), ""),
    "client-side-chunk-generation-enabled": ("Let games draw distant chunks themselves", "bool", "", ""),
    "content-log-file-enabled": ("Write content errors to a file", "bool", "", ""),
    "content-log-console-output-enabled": ("Show content errors in the console", "bool", "", ""),
    "content-log-level": ("Content errors to show", "select", ("error", "warning", "info", "verbose"), ""),
}
# mchoster sets these at every start: the server can't be reached with other values.
MANAGED = {"server-port", "server-ip", "server-portv6", "server-udp-ports", "server-public-ip", "enable-lan-visibility"}


def label(key: str, preset: str) -> str:
    known = (BEDROCK if preset == "bedrock" else JAVA).get(key)
    words = key.replace("-", " ").replace(".", " ")
    return known[0] if known else words[:1].upper() + words[1:]


def fields(known: dict, preset: str) -> tuple[list[dict], list[dict]]:
    """(the main settings, everything else in the file)"""
    catalogue, main = (BEDROCK, BEDROCK_MAIN) if preset == "bedrock" else (JAVA, JAVA_MAIN)

    def field(key):
        value = known.get(key, "")
        _, kind, detail, text = catalogue.get(key) or ("", "text", "", "")
        if key not in catalogue and value in ("true", "false"):
            kind = "bool"
        if (kind == "bool" and value not in ("true", "false", "")) \
                or (kind == "number" and value and not re.fullmatch(r"-?\d{1,18}", value)):
            kind = "text"                     # e.g. "unlimited", or something a person typed
        return {"key": key, "label": label(key, preset), "kind": kind, "detail": detail, "help": text, "value": value,
                "managed": key in MANAGED}
    first = [k for k in main if k in known or k in ("motd", "max-players", "gamemode", "difficulty")
             or (preset != "bedrock" and k not in ("connection-throttle", "region-threads"))]
    rest = [k for k in catalogue if k in known and k not in main] + sorted(
        k for k in known if k not in catalogue and k not in MANAGED) + sorted(k for k in known if k in MANAGED)
    return [field(k) for k in first], [field(k) for k in rest]


def changes(known: dict, preset: str, form) -> dict:
    """What the form asks to change. Only settings that were on the page count, so one
    that Minecraft added meanwhile isn't mistaken for a cleared box."""
    shown, out = set(form.get("shown", "").split(",")), {}
    for f in (f for group in fields(known, preset) for f in group):
        key, detail = f["key"], f["detail"]
        if key not in shown or f["managed"] or (key not in known and not form.get(key)):
            continue
        value = " ".join(form.get(key, "").splitlines())[:5000]
        if f["kind"] == "bool":
            value = "true" if value else "false"
        elif value == f["value"]:
            continue                          # leave alone what was already unusual
        elif f["kind"] == "number":
            if not re.fullmatch(r"-?\d{1,12}", value) or not detail[0] <= int(value) <= detail[1]:
                raise ValueError(f"{f['label']} must be a whole number from {detail[0]} to {detail[1]}.")
        elif f["kind"] == "select" and value not in detail:
            continue
        if known.get(key) != value:
            out[key] = value
    return out

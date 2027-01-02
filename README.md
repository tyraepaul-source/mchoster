# mchoster

Run Minecraft servers on your own machines, from one simple website. For a homelab,
for friends, or for paying customers.

- **Any server**: Vanilla, Paper, Folia, Fabric, Forge, NeoForge, or a modpack from Modrinth or
  CurseForge, installed for you with the right Java version. Or Bedrock, for phones and consoles.
- **Bring your own server**: import it as a .zip, world and all.
- **Backups** by themselves while the game runs, and one button to go back.
- **Modpacks that won't start** get repaired automatically where possible.
- **Several machines**: see what runs where, copy servers between them, or keep a live
  copy that takes over when a machine fails.
- **Safe to share**: each server is sealed off from your network and from other servers.
- **Share it**: give friends or other admins a server, or a share of a machine to create their own on, and choose
  what each of them can do.
- **Own addresses** for every server, without nginx, if you want.
- **Add plugins** to Paper and Folia servers from Modrinth with one click, and update them.
- **Add mods** to modded servers and modpacks from Modrinth or CurseForge the same way.
- **Data packs** for every Java server, from Modrinth or your own, with their textures sent to players.
- **A public page** for every server: how to join, or a map of the world to zoom around in.
- **Sell plans** with Stripe, or leave that off.

## Get started

You need a Linux machine and a user who can use `sudo`. One command
installs everything and starts it. (If it says `curl` is missing: `sudo apt install curl`.)

**1. Start the site**

```sh
curl -fsSLO https://github.com/tyraepaul-source/mchoster/releases/latest/download/mchoster-site && bash mchoster-site
```

It puts mchoster in a `mchoster` folder, asks for an admin name and password,
and prints the address to open in your browser. From then on it runs by itself: it starts
with the machine, and again if it ever crashes.

**2. Start a hoster**

A *hoster* is a machine that runs Minecraft servers. It can be the same machine as the
site, if you run this in the same folder as before.

```sh
curl -fsSLO https://github.com/tyraepaul-source/mchoster/releases/latest/download/mchoster-hoster && bash mchoster-hoster
```

It prints an address, a port and a token, and also keeps running by itself.

**3. Connect them**

In the site, open **Hosters > Add hoster** and enter what the hoster printed.

**4. Create a server**

Open **Servers > New server**, choose what it should run, and press **Create server**.
Once it is installed, accept Minecraft's EULA on its page and it starts.
Players on your network can join with the address shown on its page. For friends outside,
forward that port on your router, or see [Routing](#routing-domains-without-nginx).

### Good to know

- Prefer git? Clone this repository and run `./mchoster-site` and `./mchoster-hoster` in it.
- A hoster always keeps 2 threads and 8 GB of RAM for the machine itself, so it needs
  more than 8 GB to run anything. **Hosters > Edit** can leave more free.
- Tried on bare Ubuntu 22.04 and 24.04, Debian 12 and Arch. The site also on Fedora.
- Hosters use Docker, and `mchoster-hoster` lets your user control it. That is as powerful as
  administrator rights on that machine.
- The site itself speaks plain HTTP. Before opening it to the internet, put HTTPS in front
  of it, for example with Routing.

## Everyday commands

Run these in the `mchoster` folder.

| | |
|---|---|
| `./mchoster-site restart` | also `stop`, `status`, `logs` |
| `./mchoster-hoster restart` | also `stop`, `status`, `logs`. Minecraft servers keep running |
| `./mchoster-hoster token` | a new token, if you lost the old one |
| `./mchoster-hoster configure` | port, isolation, and what stays free for the machine |

Both are [systemd services](#running-as-a-service), so `systemctl --user status mchoster-site`
works too (as root without `--user`).

**Updating**: when there is a new version, the site shows it to admins. Press **Update**
and it updates every hoster and then itself. More in [Updates](#updates).

**After a reboot** the site comes back by itself (**Settings > After a restart** turns that
off). Choose under **Hosters > Edit** what each hoster starts: nothing, the servers that were
running, or every server.

# How it works

A **site** (Flask and SQLite) manages servers and, if you want, sells them. **Hosters**
run them, controlled only by the site through a token.

- **Homelab mode** (default): only admins, and users with a hoster, a server or a group, can sign in. No plans, orders or registration.
- **Public mode**: people register and order the **plans** you create. A plan only ever
  uses the hosters you select for it. Switch under **Settings**. If bots create
  accounts, tick the captcha there: people then type the letters from a picture.

A plan is shown as out of stock while none of its hosters has enough free CPU, RAM and disk for it, or none is selected.

A plan offers customers every kind of server, or the ones you tick. With only one ticked, you can also set the exact version or modpack.

Every plan has either one fixed size, or lets **customers pick the size** with a slider. You choose the steps, and:

- whether each step of RAM comes with its own number of threads (4 to 12 GB with 4 threads, 16 GB with 6, ...), or customers
  pick RAM and threads on two sliders. The disk always comes with the RAM.
- whether every GB and every thread has the same price, or each step has its own.

**Fill in steps** makes them from a lowest, a highest and a distance, and you can change each one afterwards. For other hardware at
other prices, make another plan with its own slider and hosters. Sizes that no hoster has room for right now are crossed out. An
order keeps the size and price it was placed with, also when you change the plan later. Prices are per month (or one-time,
depending on **Settings**), whatever the server really uses.

Each hoster is **live** (customers and admins can create servers), **beta** (admins, and users you gave it to) or
**offline** (nobody). This controls new servers; existing ones keep running.

## Running as a service

On a Linux with systemd, which is nearly all of them, the site, each hoster and the routing are services of
the user who set them up. There is nothing to configure, and it needs no administrator rights: they start with the machine
without anyone logging in, and start again within seconds after a crash.

| | |
|---|---|
| `systemctl --user status mchoster-site` | also `restart`, `stop`, `start` |
| `systemctl --user status mchoster-hoster` | the same. Minecraft servers keep running |
| `systemctl --user status mchoster-router` | the routing, if you use it. Restarting it disconnects players for a moment |
| `./mchoster-site logs` | what it says while running. `journalctl --user -u mchoster-site` has its starts and crashes |

Use `--user` and no `sudo`: these belong to your user, not to the whole machine. If you set mchoster up as **root**,
they are ordinary services of the machine, so leave `--user` out: `systemctl status mchoster-site`.

The `./mchoster-...` commands do the same, also check that it really came up, and `status` shows the right command to type.
If `systemctl --user` can't connect to the bus, you switched to that user with `su` or `sudo`: run
`export XDG_RUNTIME_DIR=/run/user/$(id -u)` first, or use the `./mchoster-...` commands.

Setups from before 0.29 ran in `screen` and become services when you update. The routing follows when it next
restarts, so nobody is disconnected. If something doesn't start as a service, it goes on in `screen`.

To choose `screen` yourself: `./mchoster-site service off`, and `service on` to go back. The same works for `mchoster-hoster`
and `mchoster-router`. Without systemd, mchoster uses `screen` and `cron` by itself.

## Status you can trust

The hoster checks each server against its real container every few seconds, and
only calls it *running* once Minecraft answers. The site asks every hoster for
this and shows it as is: if a hoster is silent its servers are *unreachable*, and
if it doesn't know a server, that server is *missing*.

A server that crashes is started again, and its page says why it crashed. After three crashes
within ten minutes it stays off, so a broken one doesn't restart forever. Java servers
stop as soon as they run out of memory instead of hanging.

## Isolation

People can upload plugins and mods, so assume they can run any code. With the
Docker backend each server gets two containers:

- a **guard** that owns the network, publishes the one Minecraft port, and
  refuses all outgoing connections to private addresses: your LAN, the hoster,
  other Minecraft servers, VPN ranges. IPv6 is off.
- **Java** inside the guard's network, without root, capabilities or a writable
  system, with hard CPU, RAM and process limits. It can't change the guard's rules.

If the guard doesn't confirm its rules, the server doesn't start. The internet
stays reachable, because Minecraft needs it to check accounts.

The `process` backend has **no isolation**. It has to be chosen by name, is
labelled in the site, and never gets customer orders.

Files are opened one path component at a time without following links, so a
server can't trick the hoster into reading or writing outside its directory.

Files mchoster looks after itself (`server.jar`, `libraries/`, `versions/`, `eula.txt` and the
like) are locked. **Settings > Managed files** on a server unlocks them for its owner. Backups
don't contain them, but an export does.

Disk use is measured every minute, and a server over its allowance is stopped.

## Capacity

A hoster always keeps at least 2 threads and 8 GB of RAM for itself, and checks
every create and start against what is left. **Hosters > Edit** sets how much stays free, without
restarting anything. It can't be more than the servers there leave. Servers from a plan keep their share
while stopped, so a customer can always start again. Servers an admin created only
count while active, so you can have more of them than fit at once.

A running server's RAM is set aside for it, but it only takes from the machine what it needs: Java starts
small, grows up to the server's RAM, and gives back what it no longer uses. The memory shown for a server is what it
really takes.

To change a server's CPU, RAM or disk later, use **Settings > Size** on the server. Changing CPU or RAM restarts it.

## Deep sleep

A server from a plan keeps its CPU and RAM reserved while it is stopped, so its customer can always start it. The same goes for the room of a
customer who deleted their server in a month they paid for. An admin can free that: **Settings > Deep sleep** on the
server, or **Deep sleep** next to the order under **Orders**. Only the disk space stays reserved, and all files are kept.

Either the owner can wake it by starting it (or creating a server in it), if the machine has room at that moment, or only an admin can. Payments go
on as before. In deep sleep, a server's CPU and RAM don't count towards its owner's or group's limits either, and it isn't started with the machine.

## Switching modpacks

**Mods > Modpack** on a modded server shows which modpack it runs, and moves it to any other version of it or to a different one, from
Modrinth, CurseForge or a file. That can change the Minecraft version and the loader too. The new files are test-started, and if that
fails, everything is put back.

- The world can stay, or be set aside in a folder like `world-old` for a new one. With another pack, what its mods added to the
  world is gone for good, and a world never goes to an older Minecraft version.
- The old pack's mods are removed, and mods you added yourself are turned off. Settings files you changed are kept in `before-update`.
- Going back to a backup from before the switch also brings back the old pack, loader and Minecraft version.
- Packs that were uploaded or imported are recognised by the file, by what they say in the settings of Better Compatibility Checker, or by name.
  You confirm it once, and can correct it.

## Colors and funny mode

Everyone chooses **Light**, **Dim** or **Dark** at the bottom of the menu.

**Settings > Colors** changes the site's colors for everyone. **Funny mode**, in the same place, is off unless you turn it on. Buttons
spin while they work, colors change by themselves, blocks fly off what you click, and animals walk by. Nothing works
differently, players' public pages stay normal, and devices set to less motion don't show it. **Advanced** has a switch for every effect.

That is the default for everyone. Under **My settings** (your name in the menu) each user can choose their own colors, and
have funny mode off, or on with the effects they like, without changing it for others.

## Users and admins

**Users** have no admin pages. Give one a hoster under **Users**, with the most threads, RAM and disk their
servers can have on it, and they can create, resize and delete their own servers there. Or tick
existing servers: they can use those, but not delete or resize them. Plans they buy don't count towards this.
Only hosters that isolate servers can be used this way.

**Admins** other than the first can get the same limits (0 means no limit; stopped servers count too). They see
the servers they made and the ones you tick, nothing else. **Every server and hoster** lifts all limits, also for ones
added later. To make someone a full admin, tick **Everything** at the top: every permission, no limits, and nothing
taken away. Only admins who have all of that can give it. Only admins who control every server can hand out hosters and servers.

Under **Advanced**, take away single things from anyone: creating, deleting, starting and stopping, the console,
files, mods, plugins and data packs, backups, settings, or size and copies. Nobody can give others what they can't do themselves.
Files reach almost everything else, so take that away too if you want to keep someone from changing settings or mods.

The same place says which **kinds of server** someone can create: Paper, Folia, vanilla, modded, modpacks, Bedrock, and imports. Where only
some are allowed, an import has to be one of those too. Servers they already have stay as they are.

**Groups** (also under **Users**) let users share hosters and limits. Give "Friends" 8 threads and 16 GB of RAM on a
hoster, and if one member creates a server with 4 threads and 8 GB, all of them together have the other half left. The group also
decides what its members can do. Their own hosters and limits don't apply while they are in it, but existing servers you
gave them and actions you took from them do. A user is in one group at most, and admins in none. Under **My group** members see each other
and what is used, and they can share servers with the group: when they create one, or under **Settings > Sharing**, where they can also pick single members. Untick
**Members see each other and can share servers** to turn that off. Only admins who control every server can manage groups.

**Giving a server to somebody else**: **Settings > Owner** on the server, with their exact username and your own password. Unless both are in
the same group, they need enough room of their own on that hoster. Admins who control every server can give one to
anyone. Servers from a plan and servers with a live copy can't change owner.

**Make admin** and **Make regular user**, in an account under **Users**, need both the Users and Admins permission.
A new admin only gets what you choose there. A former admin keeps their servers.

**Become this user**, in the same place, shows the site exactly as that account sees it, to find out what is wrong for them. Only the first admin,
and admins with every permission, no limits and nothing taken away, can do this, and nobody can become the first admin.
What you do is real, and the audit log shows it as "you as them". Orders, payments and their password are locked meanwhile, and so
is deleting a server that belongs to an order.

## Backups

By default every server is backed up every 30 minutes while it runs, and the newest two
backups are kept. A backup is skipped if nobody played, used the console or changed a file
since the last one.

A backup is a `.zip` of everything the server needs: worlds, settings, plugins, mods, the modpack it was
made from, and the server software itself with its mod loader. So the exact same server comes back, even if its
modpack or loader can't be downloaded any more. Only logs, crash reports, downloads that aren't needed any more and other backups stay out.
Backups from before 0.26 don't have the software and modpack.

**On the server**: the default. They count as the server's own disk space, in its `backups`
folder. If space runs short, the oldest automatic one makes way, and they never cause a server
to be stopped for using too much disk. If the software doesn't fit as well, it is left out of the backup on
the server, and downloaded again when it is needed.

**On the site's machine**: extra ones that survive the hoster's disk. Off unless an admin
allows them, in a plan or in a server's settings. The folder is set under **Settings > Backups on
this machine**, and a single server can have its own.

Admins choose how many are kept in each place, per plan and per server: 0 is none, -1 is no
limit. Plans show what they include. The owner chooses whether, how often and where, and
can press **Back up now**. Backups made by hand are never replaced automatically.

**New server** next to a backup makes a second server from it. You get the page for a new server with everything filled in,
and choose its size and hoster as usual. Customers choose a plan instead. The site fetches the backup right away, so it
needs room for it until the new server has it. The new server runs exactly what the old one did, modpack included. Only for a backup from before 0.26
you have to tell it which pack that is, under **Mods > Modpack**.

**Go back to this** unpacks and checks the backup first, then restarts the server with it. If
anything goes wrong, the current files stay. Under **Files**, any folder, such as the world, can be downloaded
as a `.zip` while the game runs. Large files are uploaded in pieces, so worlds of many GB work too, also behind a proxy. Tick several files and folders to download, copy, move or delete them together. **Unzip**, in the menu of a `.zip`, unpacks it there. For a world it suggests the folder your server plays. **Export**, in a server's settings, packs the whole
server to run elsewhere.

The site starts the backups, so none are made while it is off. To send them to an SFTP server
or cloud storage, see [Sending backups somewhere else](docs/offsite-backups.md).

## Copying and moving servers

**Settings > Duplicate** on a server copies it to the same hoster or another one while
it keeps running. The site carries the files; hosters never talk to each other.

- **Shallow**: the latest files, once. The copy is then a server of its own, stopped.
- **Live**: the copy stands by and is updated every 5 minutes, its RAM and threads
  reserved. Minecraft can't run one world in two places, so only one of them runs. If
  the original's machine goes silent for 90 seconds (and Minecraft there doesn't answer
  either), the copy takes over. Up to 5 minutes of play are lost then. When the machine
  returns, it becomes the one standing by. A crash of only the server doesn't trigger this.

**Unlink** ends a live copy. Whichever one you didn't unlink carries on. Unlinking the
original moves it: the last changes are copied while it is stopped, and it starts where
the copy was, with the same name, address and settings. Players are warned in
chat 60 seconds ahead, then disconnected for about as long as a restart takes. If it doesn't start there, it goes back. Routes that
point straight to the server follow it; players who use a hoster's own address and port
have to use the new one.

## What a server can run

Vanilla, Paper ("optimized vanilla", best with 4 threads and 12 GB or more), Folia,
Fabric, Forge, NeoForge, or a modpack: searched on Modrinth, searched on
CurseForge (needs an API key from console.curseforge.com, not a `cfc_pat_` token), or uploaded as `.mrpack` or a
server pack `.zip`. The right Java version (8 to 25) is picked automatically.

**Folia** is Paper with the world split over several CPU threads. It pays off from about 100
players who are spread out, with 16 threads or more. It only runs plugins made for it, and has no
scoreboards, teams or data pack functions. Paper servers can be moved to Folia and back under
**Settings > Server software**: the world stays, and plugins Folia refuses are turned off. A world can't go to
an older Minecraft version, so a move may have to wait until Folia supports yours. Folia can't save on
command, so its backups hold what the game last saved by itself, up to about 5 minutes earlier.

**Bedrock** is Mojang's server for phones, consoles and Minecraft for Windows. It updates itself
when it starts, because players' games do too and refuse an older server. Its port has to be
forwarded for TCP *and* UDP. Bedrock tells players which address to play on, so for players
outside your network set **Address players join on** for the hoster to your public address.

mchoster never accepts Minecraft's EULA for you: a new server waits until someone presses the button.

## Importing a server

**New server > Import** takes a `.zip` of a server you already have: from another host, your own PC, or an
export or backup from mchoster. A `.zip` with only a world works too. mchoster works out what the server
runs and on which version, and you can correct it before anything is installed.

The world, settings, players, plugins and mods come along. The server software doesn't: it is downloaded
fresh, so old server `.jar` files in the `.zip` never run. Purpur, Spigot and similar continue on Paper, and
Quilt on Fabric. The exception is a backup or export made by mchoster itself: an admin's, or one kept on the site's machine, runs
with the software that is in it. A world can't go to an older Minecraft version than it was last played on. You still accept
Minecraft's EULA yourself.

The browser sends the file in pieces, so it can be many GB, also behind a proxy with an upload limit. It is kept in
`site-data/imports` until the hoster has it, or for a day if no server is made from it. Customers can import into
plans that let them choose what to run, up to the plan's disk size.

## Data packs

Every Java server has a **Data packs** tab: search Modrinth, or upload a `.zip` from anywhere else, and update, turn off
or remove what is installed. A `.zip` with the pack one folder too deep is put right.

For a server that is all about a data pack, choose **Pure vanilla** and the Minecraft version the pack is for, and add
the pack before you press **I agree, start the server**. Then the whole world is made with it. Added later, it
only changes places nobody has been to yet.

- **Textures**: a data pack with new items often has their textures in the same file. mchoster then has players
  download them when they join. For an uploaded pack they come from this site, at the address you had it open at,
  so open it at its public address for that. Minecraft can send only one resource pack at a time.
- **Order**: where two data packs change the same thing, the highest one counts. The arrow puts a pack on top.
- If the server doesn't start because of a data pack, it says so. Turn off the one you added last.

## Fixing modpacks

Packs often don't start on a server. The hoster repairs them when they are first started, and when you press
**Fix pack** on a stopped server's Mods tab. You choose how, for a new server and at any time later under **Mods**:

- **Automatic**: it makes the changes by itself.
- **Ask me first**: it proposes each change and waits until you accept or skip it, for days if needed. What you
  skip is yours to solve. **Do the rest automatically** switches over halfway.

This is what it does:

1. sets aside mods that are certainly client-only: they say so themselves,
   Modrinth lists that exact file as such, or they are well known. A mod that
   another server mod needs always stays.
2. starts the server for real, and if it fails, reads the crash and changes one
   thing: downloads a missing mod, tries a newer version, or takes the mod
   out along with whatever depends on it. Then it tries again, up to 25 times.
   Missing mods come from CurseForge if you set an API key for it, else from Modrinth.

Mods that are known to break packs can be put on a list under **Settings > Mods that break packs**. Neroland Core is on it
from the start. New servers get them taken out right away, with every mod that needs them. On a server that already has a
world, they only go if the pack doesn't start, because their blocks would go too. Switch one back on under **Mods**, or
skip it when you are asked, and it stays on that server.

If the error doesn't point to a mod, the hoster finds out **by trying**: it starts the server without any mods, then with
half of them, then with half of what is left, and so on, always together with the mods they need. Of 160 mods, that finds the
broken one in about 10 starts. It repeats that if there are more. This can take a few hours for a big pack. **Stop**
ends it, and puts back what was only set aside for trying.

A start that hangs counts as a failure too: the hoster looks at what the server waits for, and
which mod is behind it. After 4 minutes it also looks once a minute for a mod that is so slow that it holds up all others.
Some packs make Minecraft wait for itself while it makes the world, by chance. Those get one thread for that instead of several,
so exploring new land is a bit slower, and no mod has to go. Packs get 3 minutes instead of 1 before Minecraft calls itself frozen,
because big ones do a lot right after they start.

Some authors only allow downloads from CurseForge's own site. mchoster respects that. It takes the same
file from Modrinth if it is there, and lists the others on the server's **Mods** page. Download those
yourself, or press **Upload them** there and select the whole mods folder of a PC that has the pack: only the missing
ones are sent. Press **Fix pack** afterwards, and mods that were waiting for them come back.

Mods move to `mods-disabled/` and can be switched back on. A server that already
has a world is tested with a scratch world. An author's own CurseForge server pack
is only changed if it fails to start. It can't repair a mod's code, broken scripts
or configs, or problems that only show up while playing.

## Adding mods

A mod counts as installed no matter which of the two sites it came from, as far as that can be told: by its file, its id or its name.

**Mods > Add mods** searches Modrinth or CurseForge (which needs an API key) for mods that fit the server's Minecraft
version and loader, and installs them with everything they need. You choose where to get mods when you upload a
pack, and can change it there. They are loaded the next time the server starts. Players usually need them too, so
give them the **Modpack for players** again.

## Updating modpacks and mods

**Mods > Updates** shows when there is a newer version of the pack, or of single mods, on Modrinth or
CurseForge (which needs an API key). Nothing is ever updated until someone presses the button, because
players can't join with other versions than the server's.

- **Update modpack** moves to a newer version from the pack's authors. This is the safest way.
- **Update mods** gets the newest version of the mods you tick, for the same Minecraft version. **Update** next
  to a mod in the list does the same for that one. Mods that
  weren't made to go together may not work together.
- **Upload a new version** does the same with a `.mrpack` or `.zip` of your own.

The files are downloaded while the server runs. Then it is stopped, a backup is made if you want one, and it is
test-started with a scratch world. If a mod's new version keeps it from starting, that mod goes back to the
old one. If nothing helps, everything goes back. A test start can't find problems that only show up while
playing, or a new version that no longer has some of its blocks. For that, there is the backup.

Mods you added stay, and ones you turned off or deleted stay that way. If you and the pack both changed a settings
file, the pack's is used and yours is put in the `before-update` folder. For a version for another Minecraft
version, or another loader, use **Mods > Modpack**.

**Modpack for players** is a file they import in the CurseForge app, the Modrinth App or Prism Launcher to get
exactly the server's mods. It is the pack's own version for players, with its mods brought in line with the
server's. Mods that are off because they broke the server are left out of it, along with players' extras that
need them. Client-only ones stay in. A modded server's public page offers it to everyone with the link, unless you turn that off under
**Settings > Public page**. Mods that the launcher can't download
itself are put in the file. Packs you uploaded as a server pack don't have extras for players in them,
and a server moved to another hoster loses those of an uploaded pack.

**Export the modpack** gives the server's mods and their settings as a `.mrpack`, which you can upload to
another server, here or on another mchoster. The world isn't in it; **Settings > Export** has everything.

## Routing: domains without nginx

**Routing** in the admin menu decides who handles incoming traffic:

- **Another program** (default): nginx or similar forwards to the site. mchoster opens nothing extra.
- **Minecraft only**: servers get their own addresses, websites stay where they are.
- **Everything**: mchoster replaces nginx, with automatic certificates.

**Add route** sends a domain to a website, a Minecraft server, or another address.
Domains without a route get a 404 page saying so, unless a route is set to catch
everything else. **Import from nginx** reads a configuration on this machine, or
the pasted output of `sudo nginx -T` from another. **Export to nginx** goes the other way: a
complete `nginx.conf` that does what your routes do, with a list of what nginx can't do the same
(telling Minecraft Java addresses apart, mostly) and of the certificates it needs. Your own
certificates can be downloaded under **Routing > Settings**.

**Server addresses** gives every server its own address from a pattern such as
`{random_id}.mc.example.com`, and optionally a public page like
`example.com/server/{random_id}`. They exist only as long as the server. This needs
one wildcard DNS record, which the page shows and checks.

What the public page shows is chosen under the server's **Settings**: how to join, a map, a live map,
or nothing. The map shows the explored overworld from above. The hoster draws it from the
saved world, so it needs no plugin or mod and works for every Java server. It
draws one map at a time at the lowest priority, so games come first. Maps are kept in
`hoster-data/.maps` and don't count as a server's disk use. Bedrock has none. Next to the
coordinates it says which biome the pointer is on.

A **live map** also shows where everybody is right now, with a list to pick somebody from and follow them. **Anyone with
the link can use that to find bases and hunt players.** You can hide single players, or show only the ones you name, and show positions one or five minutes
late. Spectators are never shown. The hoster asks the server through Minecraft's remote console (RCON), and only while somebody has
the map open. It turns that on by itself at the server's next start. Its port can't be reached from outside the server's container. Only
the overworld has a map: others are listed as being in the Nether or the End. It needs Minecraft 1.13 or newer, and Folia can't do it.

What Minecraft allows decides how it is routed. Java sends the domain the player
typed, so all servers share port 25565, but never a path. Bedrock sends no domain,
so every Bedrock route needs its own UDP port. These routes are for servers that still use the
older UDP-only protocol, such as Geyser. Players reach Bedrock servers made by mchoster on
the hoster's address and port.

Ports 80 and 443 need permission from Linux. Either run `./mchoster-router takeover`
once (uses sudo, stops nginx, puts it back if anything fails, starts mchoster after
a reboot), or pick higher ports under Routing > Settings and forward 80 and 443 to
them on your internet router.

The router is its own program (`./mchoster-router`, service `mchoster-router`), so
restarting the site doesn't disconnect anyone. The site starts it when needed.
Website traffic is handled by [Caddy](https://caddyserver.com), which it downloads
in a fixed version and checks against a checksum.

With TCPShield's free plan, every address shows the same preview in the server list,
because TCPShield answers for them all itself. mchoster gives it a neutral one.

Servers see routed players as coming from the router's address, so IP bans in the
game would hit everyone. Ban by name instead.

### Who names the addresses

The rule under **Routing > Server addresses**, such as `{group}-{owner}-{random_id}.play.example.com`, gives every server
its address. `{group}` is left out for owners who are in no group.

- **Let people choose.** Tick **Everyone can choose the name of their own servers** there, or set it for one plan, group or
  user (**Plans**, **Users > Manage**). They then choose the first part under **Settings > Address** of the server,
  never the domain behind it.
- **A rule of their own.** A plan, group or user can also have a different rule. The user's counts first, then the plan's,
  then the group's, then the usual one.
- **Any address you like.** Admins who control every server can give a server complete addresses under **Settings > Address**,
  as many as they want, on any domain that leads here. The page shows whether its DNS record is right.

Bedrock servers have no addresses of their own, because Bedrock never says which name a player typed.

## Webhooks

**Webhooks** in the menu sends a message to Discord, Slack, Mattermost or Microsoft Teams, or calls your own program, when
a server starts, stops or crashes, a player joins, a backup fails, the pack fixer needs an answer, and more.

- **Everybody has their own.** They tell about servers that person can use, and stop doing so when that ends.
- **For the whole site**: admins who control every server can also make webhooks about all servers, hosters that can't be
  reached, new accounts and orders. They see everybody's webhooks too, and can change or turn them off.
- **Your own words**: under **Advanced**, with `{server}`, `{text}`, `{address}` and others filled in.
- **Your own program** gets JSON. The header `X-Mchoster-Signature` is `sha256=` and the HMAC-SHA256 of the body, made with
  the secret shown under **Advanced**.

Only admins who control every server can call an address inside your own network. For everyone else that is refused. A webhook
that fails 25 times in a row is turned off.

## Updates

The site asks GitHub for a new release every 6 hours, and shows admins without limits a
message with an **Update** button. **Settings > Updates** has the details and a **Check now**.

An update goes one machine at a time, hosters first and the site last, and stops at the
first problem. Minecraft servers keep running (except on hosters without isolation, where
they restart). On each machine it:

1. downloads the release from GitHub and compares its checksum. A hoster is only told the
   version and gets the files itself, so a control token can't be used to run other code;
2. tries the new version on the side, with copies of that machine's settings and database;
3. saves the current version, then replaces the files. If the machine loses power halfway,
   the old version is put back at the next start;
4. restarts. If that fails, the old version is put back and started again.

The last three versions, with a copy of the site's database, are kept in `.update/`. Hosters
that can't be reached are skipped and offered again later. In a git clone the update is a
fast-forward, and refused if you changed files. Without the site: `./mchoster-site update` or
`./mchoster-hoster update` does the same on one machine.

## Payments

Add your Stripe keys in **Settings**, and the webhook address shown there in
Stripe. Without Stripe, orders for paid plans wait for approval under **Orders**.
If a paid order can't be placed because everything filled up, it stays marked as
paid until you retry it.

Prices are per month, or one-time if you choose that in **Settings**. The choice
applies to new orders.

- **With Stripe**, monthly orders are subscriptions that renew by themselves. Customers
  cancel, change their card and pay a missed bill under **My orders**. After a failed
  payment there are 3 days before the server is stopped. To have Stripe email customers
  about failed payments, turn that on in Stripe's billing settings.
- **Without Stripe**, mark each month as paid under **Orders**. A late payment is shown
  there, and nothing stops until you press **Stop server**.

A server that isn't paid for is stopped and can't be started, but its files are kept. It
starts again when a payment arrives.

If a customer deletes their server, its subscription is cancelled for the end of the month they
paid for. Until then its threads, RAM and disk stay reserved, and they can create another server
of the same size at any time from **Servers** or **My orders**. That one stops at the end of the
month too, unless they press **Keep it after all**. Servers bought once, or that weren't paid for,
leave nothing reserved.

Under **Plans**, one plan can be marked as recommended.

## Development

```
site/      app.py (pages, API), fleet.py (live status), provisioning.py (placement,
           orders), backups.py (when, and the ones kept here), properties.py (game settings), plugins.py,
           names.py (who names addresses), webhooks.py, theme.py, broken.py (mods that break packs), modpacks.py, mods.py (adding single mods), packs.py (updates, players' pack), imports.py and server_zip.py (importing), datapacks.py, hosters.py (client), routing.py and routing_views.py, nginx_import.py, nginx_export.py, auth.py, limits.py, copies.py (live copies, moving), billing.py, db.py
hoster/    agent.py (API, monitor), backends.py (Docker, guard), presets.py
           (installers), packfix.py (modpack repair), curseforge.py, packs.py and fingerprint.py (modpack updates), safefs.py (confined file access),
           mirror.py (receiving copies), bring.py (importing), pieces.py (large uploads), unzip.py, datapacks.py, backup.py (making, exporting, restoring), whole.py (software and modpack in a backup). Standard library only
router/    router.py (follows the site's wishes), minecraft.py (Java, Bedrock), web.py (Caddy)
common.sh  shared by mchoster-site, mchoster-hoster and mchoster-router (start-* are their old names)
updater.py installs a new version, or puts the old one back
tests/run  automated tests
```

To release: change `VERSION`, tag the commit `v` + that version, and attach `mchoster-site`,
`mchoster-hoster` and `mchoster.tar.gz` (`git archive --prefix=mchoster/ -o mchoster.tar.gz HEAD`).

`site-data/`, `hoster-data/`, `logs/`, `.update/` and both `config.json` files hold state and
secrets and are not in git.

## Not done yet

- Without Routing, players join on the hoster's address and port. Set "Address players
  join on" for a hoster to show another name.
- Site and hoster talk plain HTTP, so keep that traffic on a network you trust.

## License

[GPL-3.0](LICENSE). The bundled Geist fonts and Lucide icons have their own licenses, in
[licenses](licenses). Not affiliated with Mojang or Microsoft.

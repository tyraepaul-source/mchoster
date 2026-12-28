# Sending backups somewhere else

mchoster keeps backups on the servers themselves and, if you want, on the site's machine.
To also have them in another building, on an SFTP server, a NAS or cloud storage, let
[rclone](https://rclone.org) copy the site's backup folder there. It supports about any
storage there is, and mchoster doesn't need to know its password.

Everything below happens on the machine that runs the site, as the same user.

## 1. Have the site keep backups

Only backups on the site's machine are in one place to copy from. For each server, open
**Settings > Backups** and set **On the site's machine** to 1 or more. For plans, it is in
the plan.

The folder is `site-data/backups` inside your `mchoster` folder, or the one you chose under
**Settings > Backups on this machine**.

## 2. Tell rclone where to send them

```sh
sudo apt install rclone
```

For an SFTP server with a password:

```sh
rclone config create offsite sftp host=backup.example.com user=me pass=YOUR_PASSWORD --obscure
```

With an SSH key, use `key_file=~/.ssh/id_ed25519` instead of `pass=...`. For Google Drive,
S3, Backblaze and the rest, run `rclone config` and answer its questions. Call it `offsite`.

Check that it works. This lists the folders there:

```sh
rclone lsd offsite:
```

## 3. Copy them every hour

Open your list of scheduled commands with `crontab -e` and add this line, with your own
folders in it:

```
15 * * * * rclone copy /home/you/mchoster/site-data/backups offsite:backups/minecraft --exclude ".*"
```

To try it right away, run the part from `rclone` on by itself.

`copy` never deletes anything there, so the other place keeps backups that the site has long
replaced. To remove those older than 30 days, add a second line:

```
45 4 * * * rclone delete offsite:backups/minecraft --min-age 30d
```

Don't use `rclone sync` for this. It deletes there what was deleted here, and then a mistake
on this machine reaches your last copy too.

## Getting one back

Download it, unpack it, and put the files on the server under **Files**. The folder names
start with the number in the server's address on the site: `12-survival` belongs to
`/servers/12`.

```sh
rclone copy offsite:backups/minecraft/12-survival ./restored
```

If the server still exists, the quick way is **Files > backups**: upload the .zip there
without changing its name (this works up to 1 GB), and it shows up under **Backups** with a **Go back to this** button.

## A drive or NAS instead

If the other place can be mounted as a folder on the site's machine, you don't need any of
this. Choose the folder under **Settings > Backups on this machine**. mchoster notices when
the drive isn't connected and says so instead of filling up the disk underneath.

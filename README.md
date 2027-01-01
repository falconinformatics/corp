![CORP - Unified Communication for Connected Workplaces](https://raw.githubusercontent.com/falconinformatics/corp/main/docs/corp-logo.png)

# CORP

**Communication, Operations & Request Platform** by Falcon Informatics. Messages, internal requests,
announcements and video walls for one office network, with no internet connection needed.

CORP is a Python library with four parts:

| Part | What it is | Start it with |
|---|---|---|
| Server | FastAPI, WebSockets, SQLite or PostgreSQL | `corp serve` |
| Desktop client | PySide6 application for employees | `corp desktop` |
| Video wall | Web page for any screen | `https://server:8470/wall/` |
| Administration | Web page for administrators | `https://server:8470/admin/` |

Applications can connect through the Python API or the REST API (`/docs` on the server; that one page
loads its viewer from the internet).

## Set up a server

Python 3.10 or later.

```
pip install .
corp init --name "Head office"
corp serve
```

`corp init` creates the `corp-data` folder with the configuration, a TLS certificate and the first
administrator. It prints the certificate fingerprint; employees compare it the first time they connect.

Allow these through the server's firewall: TCP 8470 (everything), UDP 47800 (discovery) and UDP 5353 (mDNS).

Then open the administration page, add departments and employees, and hand out the temporary passwords.
Browsers warn about the self-signed certificate. To avoid that, set `tls_cert` and `tls_key` to a
certificate your computers already trust.

## Set up employees' computers and video walls

Desktop client:

```
pip install ".[desktop]"
corp desktop
```

It finds the server on the network, asks once whether to trust its certificate, and stays in the
notification area when closed.

Video wall: open `/wall/?name=Lobby` in a full-screen browser and approve the six-digit code it shows under
*Displays and computers*. Layout, departments, timing, theme and splitting content over several screens are
configured there.

## Python API

```python
from corp import CorpClient

with CorpClient("https://server:8470", ca_file="corp-server.crt") as client:
    client.login("asha", "password")
    client.send_message("The report is ready", user="ravi")
    client.broadcast("Server restart at 18:00", departments=["IT", "Finance"])
    request = client.create_request("Need approval", department="Finance", priority="urgent")
    client.announce("Fire drill", "At noon", priority="urgent")

    @client.on("request")
    def changed(event):
        print(event["change"], event["request"]["status"])

    client.run_forever()  # reconnects by itself and collects anything it missed
```

- `AsyncCorpClient` has the same methods for asyncio.
- Another application signs in with a token from *Settings > Integrations*: `CorpClient(url, token)`.
- `save_template("outage", "{system} is down")`, then `send_message(user="ravi", template="outage", variables={"system": "ERP"})`.
- From a shell: `corp send`, `corp announce`, `corp request`, `corp listen`, `corp discover`.

Extend the server with a plugin, listed in `corp.toml` as `plugins = ["my_package:setup"]`:

```python
def setup(server):
    @server.on("request.completed")
    def record(event):
        ...
    server.app.include_router(my_router)
```

`ModerationEngine` also works on its own: `ModerationEngine(["en"]).check(text).text`.

## Configuration

`corp-data/corp.toml` holds the deployment settings. Each can be overridden by an environment variable such as
`CORP_PORT`. Restart the server after a change.

| Setting | Default | |
|---|---|---|
| `host`, `port` | `0.0.0.0`, `8470` | |
| `database_url` | SQLite in the data folder | `postgresql+psycopg://user:password@host/corp` with the `postgres` extra |
| `tls`, `tls_cert`, `tls_key` | on, generated | |
| `allowed_networks` | private ranges | addresses outside them are refused |
| `discovery`, `discovery_port`, `mdns` | on, `47800`, on | |
| `token_hours` | `168` | how long a sign-in lasts |
| `plugins` | none | |

Everything else (permissions, filtering, retention, reminders, backups, device approval, self-registration) is
changed on the administration page and takes effect at once.

## Backup and recovery

The server backs up SQLite daily into `corp-data/backups` and checks each file. `corp backup` makes one now.
To recover, stop the server and run `corp restore <file>`; the replaced database is kept. Copy backups to
another machine: they contain all messages, unencrypted. For PostgreSQL use `pg_dump` and `pg_restore`.

## How some rules work

- **Requests** go New > Acknowledged > In Progress > Completed. Acknowledging a department's request assigns it to
  that person, and only the first of two people succeeds. Only the requester or an administrator can cancel.
- **Writing to another department** shows you your own messages and the replies to them, not its other messages.
- **Administrators cannot read private conversations** in the application. They do see the original text of
  filtered messages, and database files and backups contain everything.
- **Filtering** covers messages, forwards, requests, comments, announcements, statuses and names. Word lists for
  English, Spanish, French, German and Hindi are a starting point: have a speaker of each review them.
  Slurs, threats and repeated offences are blocked by default; other terms are masked.
- **Video walls** show request titles, never descriptions, and never announcements sent to named people.

## Development

```
pip install -e ".[desktop,dev]"
pytest -n 4
```

Source is in `src/corp`: `server`, `client`, `desktop`, `web`, `moderation`.

See [CONTRIBUTING.md](https://github.com/falconinformatics/corp/blob/main/CONTRIBUTING.md) before sending a change.

## Security

Report security problems privately, as described in
[SECURITY.md](https://github.com/falconinformatics/corp/blob/main/SECURITY.md), not in a public issue.

## Links

- [Falcon Informatics](https://falconinformatics.com), the company behind CORP
- [Changelog](https://github.com/falconinformatics/corp/blob/main/CHANGELOG.md)
- [Report a problem](https://github.com/falconinformatics/corp/issues)

## License

GPL-3.0-or-later. See [`LICENSE`](https://github.com/falconinformatics/corp/blob/main/LICENSE).

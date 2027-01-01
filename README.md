<p align="center">
  <br>
  <img src="https://raw.githubusercontent.com/falconinformatics/corp/main/docs/corp-logo.png" alt="CORP logo" width="480">
  <br>
</p>

<p align="center"><strong>Unified Communication for Connected Workplaces.</strong></p>

<p align="center">Messaging, Internal Requests, Announcements, Video Walls &amp; Message Filtering on Your Own Network</p>

<p align="center">
  <a href="https://github.com/falconinformatics/corp/actions/workflows/ci.yml"><img src="https://github.com/falconinformatics/corp/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://pypi.org/project/corp/"><img src="https://img.shields.io/pypi/v/corp?color=105FB6" alt="PyPI version"></a>
  <a href="https://pypi.org/project/corp/"><img src="https://img.shields.io/badge/python-3.10%20to%203.13-105FB6" alt="Python 3.10 to 3.13"></a>
  <a href="https://github.com/falconinformatics/corp/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-012050" alt="License: GPL-3.0-or-later"></a>
</p>

<p align="center">
  <a href="https://github.com/falconinformatics/corp#readme">Documentation</a> &nbsp;·&nbsp;
  <a href="https://github.com/falconinformatics/corp">Source code</a> &nbsp;·&nbsp;
  <a href="https://github.com/falconinformatics/corp/blob/main/CHANGELOG.md">Changelog</a> &nbsp;·&nbsp;
  <a href="https://github.com/falconinformatics/corp/issues">Issues</a>
</p>

---

## Overview

CORP (Communication, Operations & Request Platform) carries messages, internal requests, announcements and
video walls across one office network, with no internet connection needed.

CORP is a Python library with four parts:

| Part | What it is | Start it with |
|---|---|---|
| Server | FastAPI, WebSockets, SQLite or PostgreSQL | `corp serve` |
| Desktop client | PySide6 application for employees | `corp desktop` |
| Video wall | Web page for any screen | `https://server:8470/wall/` |
| Administration | Web page for administrators | `https://server:8470/admin/` |

Applications can connect through the Python API or the REST API (`/docs` on the server; that one page
loads its viewer from the internet).

## Key features

| Area | What CORP provides |
|---|---|
| **Messaging** | Direct, group, team, department, channel and office-wide messages, with replies, forwarding, search, and delivery and read status. |
| **Requests** | Requests to a person or department, with priorities, deadlines, reassignment, comments, a full history, and alerts when they are pending or overdue. |
| **Announcements and video walls** | Immediate or scheduled announcements, four screen layouts, content split over several screens, and full-screen critical alerts. |
| **Notifications** | Desktop alerts at normal, urgent and critical priority, with each person's own preferences. |
| **Message filtering** | Checks text before it is sent, in five languages, with your own rules and records for review. |
| **Administration** | Employees, departments, teams, roles, devices, audit log, retention and backups. |
| **Python API** | Synchronous and asyncio clients, live events, templates, plugins and the `corp` command. |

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

## Authors and contributors

Zabiullah Khan, Syeda Zoya, Juveria Talha, Insiya Maryam, Raju Kumar Allam and Sasi Kumar A.

## Falcon Informatics

CORP is developed and maintained by [Falcon Informatics](https://falconinformatics.com)
([info@falconinformatics.com](mailto:info@falconinformatics.com)).

## License

GPL-3.0-or-later. See [`LICENSE`](https://github.com/falconinformatics/corp/blob/main/LICENSE).

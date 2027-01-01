# Changelog

All notable changes to CORP. The server, desktop client, web pages and Python API share one version.

## 0.0.1 - 2027-01-01

First version. It needs Python 3.10 or newer.

### Server

* Direct, group, team, department, channel and office-wide messages, with replies, forwarding, search, and delivery and read status.
* Internal requests with priorities, deadlines, reassignment, comments and full history, and alerts when they are pending or overdue.
* Announcements, scheduled or immediate, for the office, departments or named people.
* Message filtering in English, Spanish, French, German and Hindi, with an organisation's own rules and moderation records.
* Roles and permissions, device approval, audit log, retention settings, and SQLite backup and restore.
* Discovery on the local network by UDP broadcast and mDNS, and TLS with a generated certificate.

### Clients

* Desktop client for employees, with notifications and automatic reconnection.
* Video-wall page with four layouts, content split over several screens, and full-screen critical alerts.
* Administration page.
* Python API (`CorpClient`, `AsyncCorpClient`), plugins, and the `corp` command.

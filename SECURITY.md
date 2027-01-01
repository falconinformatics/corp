# Security

## Report a problem

If you find a security problem in CORP, please email [info@falconinformatics.com](mailto:info@falconinformatics.com)
with the subject "CORP security report". Do not open a public issue, so there is time to fix it first.

Please include:

- what the problem is and what someone could do with it
- the steps to see it happen, using made-up data
- your CORP version (`corp --version`), Python version and operating system

## Supported versions

Security fixes go into the newest release.

## How CORP protects you

- Connections are encrypted with TLS by default. The desktop client asks once to confirm the server's certificate
  and refuses to connect if it later changes.
- Passwords are stored as salted scrypt hashes, and sign-in tokens as SHA-256 hashes, never as text.
- Repeated failed sign-ins are blocked for a few minutes.
- The server refuses addresses outside the networks it is configured to allow.
- Disabling an account, changing a password or blocking a computer ends the affected sessions at once.
- Video walls have their own credentials, cannot act as a person, and never receive request descriptions.
- Administrative actions are recorded in the audit log.

## What you need to look after

- **The data folder.** The database, backups and TLS private key are not encrypted on disk. Anyone who can read the
  folder can read every message. Restrict access to it, and protect copies of backups.
- **Messages are not end-to-end encrypted.** The server can read them, and filtering depends on that.
- **Discovery replies are not authenticated.** Check the certificate fingerprint on first connection.
- **`--no-tls`** sends passwords and messages in the clear. Use it only for testing on one computer.
- **Plugins** run with the server's full permissions. Only install ones you trust.
- Do not expose the server to the internet; it is designed for a local network.

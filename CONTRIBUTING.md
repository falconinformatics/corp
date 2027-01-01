# Contributing

Thank you for helping to improve CORP.

## Workflow

1. Open an issue describing the change. Report security problems privately instead: see [SECURITY.md](SECURITY.md).
2. Fork the repository and branch from `main`.
3. Install with `pip install -e ".[desktop,dev]"`.
4. Add tests for your change.
5. Run `pytest -n 4`.
6. Open a pull request and add a line to `CHANGELOG.md`.

## Guidelines

- CORP must work without the internet. Web pages may not load anything from another server.
- Text written by people is data. Never insert it into a page or window as markup.
- Anything that shows or sends a message needs a permission check and a test that someone without access is refused.
- Use invented names and messages in tests and screenshots.

## Word lists

The lists in `src/corp/moderation/wordlists` contain offensive words because the filter has to recognise them.
Corrections from native speakers are welcome. Say what the word means, how severe it is, and any innocent use that
should not be filtered.

## Licence

Contributions are accepted under GPL-3.0-or-later.

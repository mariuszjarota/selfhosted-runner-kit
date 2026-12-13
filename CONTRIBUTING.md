# Contributing

Thank you for helping improve Self-hosted Runner Kit.

## Development setup

Use Python 3.12 and Docker Engine. Create a virtual environment and install development dependencies:

~~~bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check app tests scripts
shellcheck scripts/*.sh
~~~

## Pull requests

- Explain the problem and expected behavior.
- Keep changes focused and include tests for behavior changes.
- Never commit .env files, PATs, session secrets, database backups or runner credentials.
- Update the relevant documentation.
- Run tests and lint locally before opening a PR.
- Do not add privileged containers or host Docker socket mounts to runner containers without a documented security review.

By contributing, you agree that your contributions are distributed under GPL-2.0.

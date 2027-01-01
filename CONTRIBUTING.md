# Contributing

Bug reports, hardware reports, [hardware support requests](https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_support.yml), translations and pull requests are welcome. For a larger change, open an issue first, so that we can agree on the approach before you write the code.

## Set up

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e . pytest pytest-aiohttp pytest-asyncio pytest-cov black flake8 ruff mypy bandit
```

Python 3.11 or later. The image uses Alpine's own Python packages, so do not add a dependency that Alpine does not package.

## Check your change

CI runs all of these, and a finding fails the job:

```bash
black .
ruff check hddfancontrol_webui --select E,F,B,ASYNC,S,I --ignore E501
bandit -q -r hddfancontrol_webui
mypy
python -m pytest --cov --cov-report=term-missing
docker build -t hddfancontrol_webui:dev .
```

- **black** with line length 127, **mypy** strict.
- **Tests** run against a fake `/sys` and `/dev` and fake programs (`tests/conftest.py`); they never touch real fans or drives. Coverage must stay at 95 % or more.
- **The fan control** is also tried on a simulated host, half a day of its life in a few seconds ([how](docs/fan-control.md#the-simulated-host)). After a change to it, look further than the tests do, with seeds of your own: `python -m tests.simulation 1000-1200` takes some minutes. After a change to the alerts, the monitor or the history, do the same with `python -m tests.alert_simulation` ([what it checks](docs/monitoring.md#the-simulated-host)), and with `python -m tests.stop_simulation 1-12 --hours 5`, which stops the web UI at every turn of a minute.
- **Translations:** every text of the web UI is a key in each file of `hddfancontrol_webui/static/i18n/`; `tests/test_translations.py` fails when one is missing.
- **Error codes:** a new text about a problem gets a number in `hddfancontrol_webui/static/codes.json`, a new line of the log about one has its code in it, and [docs/errors.md](docs/errors.md) explains each; `tests/test_codes.py` fails when one is missing. Use the code that is there when there is the same to do, and never give an old number to another problem.

## Try the web UI without touching the fans

Point `HDDFANCONTROL_BIN` and `HDIDLE_BIN` at scripts that only sleep (or that append fake samples to the `--temp-log` file they are given), and run:

```bash
CONFIG_DIR=/tmp/hfc LOAD_SENSOR_MODULES=false HDDFANCONTROL_BIN=<script> HDIDLE_BIN=<script> python -m hddfancontrol_webui
```

## Commits and pull requests

- Every change is reviewed line by line before it is merged, however small, updates of dependencies included: many people run this as root on their own NAS. Reread your whole diff first, look for what it leaves out of date elsewhere, and say in the pull request what you tested and what you could not.
- One logical change per commit, with an English message: a summary line, then what changed and why.
- Every user-facing change gets an entry under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md).
- A change to how something works, a safety rule, a default or a design choice updates its page in [docs/](docs/README.md) in the same pull request; a new choice gets an entry in [docs/decisions.md](docs/decisions.md).
- Every function and class has a docstring. File and SQLite work goes through `asyncio.to_thread`, programs through `asyncio.create_subprocess_exec`, never a shell.
- The safety rules of fan control (full speed on a hot drive, on missing temperatures and on errors; the fans given back at the end) must never be weakened.

[docs/](docs/README.md) explains how the program works and why; [CLAUDE.md](CLAUDE.md) describes it module by module, with the full conventions.

## Security

Do not open a public issue for a vulnerability: see [SECURITY.md](SECURITY.md).

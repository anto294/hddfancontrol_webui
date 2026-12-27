# Security design

How the web UI keeps the network away from root, in the order a request meets each
check. What a user sees and sets (networks, host names, login limits, headers) is
summed up in [SECURITY.md](../SECURITY.md); this page is for whoever changes the code.

## The trust boundary

The container must run privileged: the fans (`/sys`) and the drives (`/dev`) need it.
So the code is split where the network meets it:

- the **gateway** (`gateway.py`) holds the port and runs as an unprivileged user;
- the **core** (`web.py` and the rest) runs as root and listens only on a Unix socket.

A flaw reached before the login stays in a process that cannot touch the fans, the
drives or the rest of `/config`. This split must never be weakened: no new port on the
core, no root work triggered by a request the gateway did not authenticate, no code in
the gateway that needs root.

The gateway is started by the core through a `Daemon` with its user and group (no
supplementary groups, umask 077, stdin from `/dev/null` and a session of its own, so it
can never reach a terminal the core was started from), a filtered environment (`privsep.GATEWAY_ENV`: no `NOTIFY_URL`, for example),
`HOME=/nonexistent`, no `PYTHONPATH` and `python -I`, the package root passed as an
argument. The notification address does not reach it through the API either: every
answer that holds the settings (`GET`, `PUT` and `DELETE /api/settings`, `/api/backup`)
masks the user and password, the query values (the Gotify token), the fragment and
the ntfy topic with `NOTIFY_MASK` (`settings.mask_notify_url`), and the whole path of
a JSON webhook (Slack and Discord keep their token there); scheme, host, port and the
other paths stay visible. The masked value sent back keeps the address in
force (`restore_notify_url`), another value replaces it, an empty one clears it, and a
value that still holds the mask but is not it is refused (`notify_url_masked`). It may write only `/config/web` (credentials, its self-signed certificate).
Root never writes in or follows anything inside that folder.

The rest of `/config` must be root's alone: the core trusts the settings and the fans'
state (`pwm-state.json`) it finds there. The temperature log is as sensitive, since cold
samples would turn the safety rules off: in memory it has a folder that only root can enter,
never in a place where another user could swap it (`storage.memory_dir`). A `/config` the
gateway could write (its own, its group's, or everyone's, even with the sticky bit,
which protects only names that already exist) is given to root and closed at start
(`_close_config`). When the host refuses (NFS with `root_squash`, an ACL), there is no
gateway at all: the core drives the fans alone, as with a missing `WEBUI_USER`, and
the log says why. A file system without owners and modes of its own may take the change
and ignore it (a Windows share mounted with `dir_mode=0777`, FAT with `umask=0`): the
folder stays open to the gateway then, and the log and a banner of the page say so (the
startup check `config_open`; [why](decisions.md#security)). In any case `PwmWriter` reads
back from `pwm-state.json` only PWM outputs (`is_pwm_path`) with numbers from 0 to 255,
and checks the path again before each write.

## A request, step by step

Before any middleware, the listener (`tls.DualListener`, with TLS on or off) closes a
connection from an address outside `WEBUI_ALLOW` at accept, before reading a byte or
making a handshake (`admit_address`, logged once an hour). It keeps at most
`MAX_CONNECTIONS_PER_ADDRESS` (64) open connections per address and `MAX_CONNECTIONS`
(512) in all, closing the rest at once. It drops a connection when one of its requests
(headers, then a body by its `Content-Length` or chunked, up to the last chunk and its
trailers; pipelined requests one after the other, `_RequestWatch`) is not complete
`REQUEST_TIMEOUT_S` (30 s) after its first byte; the wait between two requests does not
count, aiohttp's keep-alive ends it. aiohttp itself waits for headers and bodies for
ever, so slow connections could run the gateway out of file descriptors, `/healthz`
included.

It listens on `WEBUI_HOST`, every IPv4 address by default. `::` stands for every address
of both families: an IPv4 client then appears as `::ffff:192.168.1.5`, and counts as the
IPv4 address it is in `WEBUI_ALLOW` and for the limits on wrong passwords.

The gateway's middlewares run in this order:

1. **`network_filter`**: the client address must be in `WEBUI_ALLOW` (private, loopback,
   link-local and CGNAT networks by default); otherwise a bare 403, logged once an hour.
   The listener already refused such an address; this is the same rule again. The lines
   about refused addresses and host names are also capped in all (`RefusalLog`,
   `REFUSED_LOG_MAX`, 20 an hour): past it they are counted, and the count is logged
   when the hour is over, so random names cannot push the audit out of the log. The same
   holds for a request that is no valid HTTP, which aiohttp answers before any of our code
   and logs with a traceback each: `MalformedRequests` makes one line of it, once an hour
   for each address.
2. **`host_check`**: the `Host` header must be an IP address, `localhost`, a dotless
   name, a name under `LOCAL_SUFFIXES` (`.lan`, `.local`, `.home.arpa`, `.ts.net`…) or
   one of `WEBUI_HOSTS`. This stops DNS rebinding. An underscore is let in, though DNS has
   none in a host name: the containers do, and nginx passes theirs on. `/healthz` answers
   any name.
3. **`security_headers`**: a strict CSP (`script-src 'self'`, `style-src 'self'`, no
   inline code), `frame-ancestors 'none'`, COOP and CORP same-origin, a
   `Permissions-Policy` that turns off devices, and `Server` without a version (also in
   what aiohttp answers by itself: `SERVER_NAME`).
   `form-action 'none'`: the scripts send every form with `fetch`. A form that the browser
   sends by itself, before its script has run, would put the password in the address of
   the login page. For the same reason every form has `method="post"`, and the button of
   the login is off until the page is ready.
4. **`https_only`** (`FORCE_HTTPS`): over plain HTTP only `/healthz` and the redirect
   page are served. That page moves the browser to HTTPS from its own `location`, never
   from the `Host` header. Opened over HTTPS already, through a reverse proxy that does not
   send `X-Forwarded-Proto`, it says so and stays where it is.
5. **`authentication`**: without credentials only the setup works (with the one-time
   code from the log); then a session cookie (`SECURE_COOKIE` over HTTPS, `PLAIN_COOKIE`
   over plain HTTP: [why two](decisions.md#security)) or HTTP Basic. `LoginLimiter` refuses
   an address after 10 failures in 15 minutes (`LOGIN_MAX_FAILURES`, `LOGIN_WINDOW`) and
   allows one check at a time per address. An IPv6 /64 that sent as many is only slowed
   down (every address of it waits 2 s, doubled for every 10 more failures, at most
   30 s): a LAN often shares one /64, and a host that takes a new address for each try
   still cannot guess at full speed. Past 100 failures overall it slows down only the
   clients that failed. Nobody is ever locked out by others, but for those who come through
   the same reverse proxy: its address is the only one that the gateway sees.
6. **`csrf`**: every request that is not a GET needs `X-Requested-With: fetch` (a
   header other sites cannot send without a preflight) and, when the browser sends one,
   an `Origin` that is this web UI (`_own_page`): the `Host` that the request came to, with
   its port or without one, which is how some reverse proxies pass it; the
   `X-Forwarded-Host` of a proxy, which no page can send either; or a name of
   `WEBUI_HOSTS`. A change refused for its `Origin` is logged, once an hour for each, with
   the name to set. The API and `/metrics` refuse any request, GETs too, that the browser
   marks as sent by another site (`Sec-Fetch-Site: same-site` or `cross-site`,
   `FOREIGN_SITES`): `SameSite=Strict` counts sites, not ports, so another app of the same
   NAS could otherwise keep manual control alive with an `<img>` of `/api/status`.

Then the gateway answers its own endpoints (`/api/login`, `/api/logout`, `/api/setup`,
`/api/auth`) and pages, or forwards `/api/…` and `/metrics` to the core with
`forward`. It **builds the core's headers from scratch**: only `Content-Type`,
`Accept`, and its own `X-Webui-User` and `X-Webui-Client`. A client therefore cannot
forge who it is. An answer without a length (the CSV of the history) is passed on in
pieces of `PIECE_BYTES` (64 KB), never held whole; when the core stops in the middle, the
connection is closed without the end of the answer, so the browser does not take a part
of the file for the whole.

In the core, `core_guard` refuses a peer whose user id (`SO_PEERCRED`) is not the
gateway's or root's, and writes every non-GET request to the audit log with the user
and client the gateway gave, with its status: a 500 from an unexpected error too.
A body that is no valid JSON (also one nested too deep, an integer past Python's limit
of digits, half a surrogate pair or an unknown charset) is a 400 `invalid_json` in both
processes (`httputil.read_json`), and an `Origin` that is no address a 403 `csrf`: never
a 500 whose traceback would fill the log before any login. `settings.from_dict` is the only gate for values: drive
paths, `pwmN` files under `/sys/class/hwmon`, hwmon inputs and chips under `/sys`, no
`..`, everything checked before it reaches a command line or a file. Each pattern is
matched whole (`fullmatch`, or `\Z`): `$` also matches before a final newline, which
would have let `/dev/sda\n` through.

## Credentials and sessions

`auth.py` (in the gateway) stores a scrypt hash in `/config/web/auth.json` (mode 0600),
or uses `WEBUI_USERNAME`/`WEBUI_PASSWORD`, which win and cannot be changed from the
page. Sessions live in memory: 7 days, or 12 hours without a request, at most 1000.
Changing the password needs the current one and ends every session: on the event loop
once the new hash is written (`end_all_sessions`), never in the thread that computes
it, where a request of a stolen session running at the same moment could put its
session back. Credentials can
never be removed: an installation must not go back to "open for setup".

## TLS

`tls.py`. With `ENABLE_TLS` (the default) the gateway uses `TLS_CERT`/`TLS_KEY`, or a
self-signed pair it makes once with `openssl` in `/config/web/tls`. The core copies a
given pair to `/config/web-tls` only from paths the gateway cannot change, and only PEM
files, so a gateway taken over cannot make root read an arbitrary file. `_trusted_path`
follows the links of the path itself (certbot's `live/` leads to `archive/`), at most
`MAX_LINKS` (40), and checks every folder and link on the way, not only the first and the
last: none may be the gateway's own, and no folder may be open to its group or to
everyone without the sticky bit. `_read_pem` then opens the real path with `O_NOFOLLOW`.
A pair that is not copied is passed as given, and HTTPS stays off unless the gateway can
read it as its own user. The copy is made at start, so a renewed certificate needs a
restart.

The self-signed pair is printed by `openssl` and written by the gateway, each file whole
or not at all (`write_atomic`). A file that is empty counts as missing, and with one of
them missing the pair is made again. Two files that hold something are never replaced,
since they may be the user's: when they cannot be loaded, the log says to delete them.

`DualListener` serves HTTP and HTTPS on the same port: it peeks at the first byte of
each connection, and `0x16` (a TLS handshake) goes to TLS. There is no HSTS on purpose:
it would lock users out of a self-signed certificate. A certificate that fails leaves
HTTPS off with an error in the log; the fans come first.

## Pages

The page never puts server data into HTML: it builds the DOM with `el()` and
`textContent`, never `innerHTML`, since drive models and log lines are not trusted.
Charts and bars are SVG attributes, never style attributes, which the CSP would block.
There are no external resources: no CDN, no fonts, nothing the browser fetches from
elsewhere.

The core asks one thing of the Internet by itself: the latest release, from GitHub's
API, once a day (`updates.py`, `CHECK_PERIOD`; off with `CHECK_UPDATES=false`, never
for a build that is not a release). It is a plain GET with a generic User-Agent and
no data about the host; the answer counts only through a tag that must read
`vX.Y.Z`, and the link the page shows is built from that tag, never taken from the
answer.

## Checks in CI

Bandit, ruff with the `S` rules, CodeQL, hadolint and shellcheck run on every push. The
tests cover the gateway in isolation (it imports nothing that needs root) and the image
(the gateway runs as its user).

## Release

hddfancontrol, hd-idle and sdparm are pinned in the Dockerfile (a commit for the first
two, a SHA-256 for sdparm). `upstream.yml` opens an issue every week when one of them
has a newer release: from GitHub for the first two, from Debian's sources for sdparm,
whose source the Dockerfile takes from Debian's pool. hd-idle and hddfancontrol have one
change of this project each, `packaging/hd-idle.patch` and `packaging/hddfancontrol.patch`
([fan-control.md](fan-control.md#spin-down)).

The image starts from Alpine's, pinned by its digest, which Dependabot updates. Its
packages and those that the Dockerfile adds are the newest that Alpine has on the day of
the build (`apk upgrade`, `apk add`), for every image that is published. An image that is
out does not change: what Alpine fixes later comes with the next release.

The bare metal tarball holds a wheel that `install.sh` runs as root, so the release
workflow (`release.yml`) builds it only from tools pinned with their hashes:
`packaging/build-requirements.txt` (`build`, `packaging`, `pyproject-hooks`,
`setuptools`), installed with `--require-hashes --only-binary :all:`, then
`python -m build --no-isolation`, which fetches nothing more. The checkout keeps no
token (`persist-credentials: false`, as in every workflow), and the write token
(`GH_TOKEN`) is given to the upload step alone.

The Python dependencies are in the tarball too: `packaging/requirements.txt` pins
aiohttp and everything it needs at exact versions with the hash of their pure Python
wheel (`py3-none-any`, so one set serves every architecture and Python from 3.11). The
release downloads them with `--require-hashes` into `wheels/`, and `install.sh`
installs them with `--no-index --find-links wheels --require-hashes`, then the program's
wheel with `--no-index --no-deps`: nothing comes from PyPI, and nothing is built from
source, as root on the host. `tests/test_packaging.py` checks all of this.

Dependabot proposes the new versions of the base images, of the Python packages, of the
build tools and of the GitHub Actions, each once it has been out for a week (`cooldown` in
`dependabot.yml`; [why](decisions.md#branches-and-images)). One that closes a known hole in a
Python package comes at once.

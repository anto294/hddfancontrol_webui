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
which protects only names that already exist) is closed at start to writes by others, and
given to root when the gateway owns it (`_close_config`); another owner keeps it, as the
user of a NAS whose dataset it is. When the host refuses (NFS with `root_squash`, an ACL),
there is no gateway at all: the core drives the fans alone, as with a missing `WEBUI_USER`,
and the log says why. A file system without owners and modes of its own may take the change
and ignore it (a Windows share mounted with `dir_mode=0777`, FAT with `umask=0`): the
folder stays open to the gateway then, and the log and a banner of the page say so (the
startup check `config_open`; [why](decisions.md#security)). In any case `PwmWriter` reads
back from `pwm-state.json` only PWM outputs (`is_pwm_path`) with numbers from 0 to 255,
and checks the path again before each write.

## A request, step by step

Before any middleware, the listener (`tls.DualListener`, with TLS on or off) closes a
connection from an address outside `WEBUI_ALLOW` at accept, before reading a byte or
making a handshake (`admit_connection`, logged once an hour), but for the reverse proxies of
`WEBUI_TRUSTED_PROXIES`, whose clients are known only later. It keeps at most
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
   The listener already refused such an address; this is the same rule again, and the only
   one for a client behind [a trusted proxy](#behind-a-reverse-proxy). The lines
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
5. **`authentication`**: without credentials only the setup works (with the one-time code
   from the log); then a session cookie (`SECURE_COOKIE` over HTTPS, `PLAIN_COOKIE` over
   plain HTTP, each with the port: [why](decisions.md#security)), the [access
   token](#the-access-token), which only reads, or HTTP Basic, which the [two-factor
   login](#the-two-factor-login) turns off. `LoginLimiter` refuses an address after 10
   failures in 15 minutes (`LOGIN_MAX_FAILURES`, `LOGIN_WINDOW`) and allows one check at
   a time per address: the requests that come meanwhile with the same HTTP Basic
   credentials share it (`_basic_right`), and a few others (`LOGIN_TURNS`, 5 with the one
   that runs) wait for their turn and look at the limit then. A program that goes on with
   the password of before makes one guess, however often: it counts once (`repeated`,
   [why](decisions.md#security)). A login forgets the failures of its address; the right
   password of a program does not. An IPv6 /64 that sent as many is only slowed down
   (every address of it waits 2 s, doubled for every 10 more failures, at most 30 s): a
   LAN often shares one /64, and a host that takes a new address for each try still
   cannot guess at full speed. The clients behind one trusted proxy are slowed down
   together in the same way. Past 100 failures overall it slows down only the clients
   that failed. Nobody is ever locked out by others, but for those who come through a
   reverse proxy that is not in `WEBUI_TRUSTED_PROXIES`: its address is the only one that
   the gateway sees.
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
`/api/reset`, `/api/auth` and what is under it) and pages, or forwards `/api/…` and
`/metrics` to the core with `forward`. It **builds the core's headers from scratch**: only
`Content-Type`, `Accept`, and its own `X-Webui-User`, `X-Webui-Client` and, on a request
that is not of the page, `X-Webui-Program`: one with the access token, or without the
`X-Requested-With: fetch` that the page sends with everything it asks for. A client therefore cannot forge who it is. An
answer without a length (the CSV of the history) is passed on in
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

### Behind a reverse proxy

A proxy of `WEBUI_TRUSTED_PROXIES` (addresses and networks, none by default; not a name, nor
the network of every address) says in `X-Forwarded-For` whose request it passes on.
`client_of` reads that header from its end, all its lines together, up to the first address
that is no trusted proxy: each proxy adds there the address that it got the request from,
and what stands before is what the client wrote itself. `network_filter` then hands on a
request whose `remote` is the client. `WEBUI_ALLOW`, the limits on wrong passwords, the log,
the audit of the core and the access log (`ClientAccessLogger`) all go by it.
[Why only the proxies that the owner names](decisions.md#security).

- From anybody else the header is not looked at, as without the variable.
- A trusted proxy that gives no address (no header, `unknown`) counts as the client itself.
  When the request has some other sign of a proxy (`PROXY_HEADERS`), a warning in the log
  says that `X-Forwarded-For` is missing, once an hour.
- A proxy that gives an address which the browser made up cannot be told from the others.
  nginx and HAProxy pass the header on as it came until they are told to write it, and Nginx
  Proxy Manager 2.17 believes the `X-Real-IP` of any client on a private network. For this
  reason the wrong passwords that come through one proxy count together too, like those of an
  IPv6 /64: past `LOGIN_MAX_FAILURES` every login through it waits, and nobody is refused.

## Credentials and sessions

`auth.py` (in the gateway) stores a scrypt hash in `/config/web/auth.json` (mode 0600),
or uses `WEBUI_USERNAME`/`WEBUI_PASSWORD`, which win and cannot be changed from the
page. Sessions live in memory: 7 days, or 12 hours without a request, at most 1000, on a clock
that nobody sets (`since_boot`).
Changing the password needs the current one and ends every session: on the event loop
once the new hash is written (`end_all_sessions`), never in the thread that computes
it, where a request of a stolen session running at the same moment could put its
session back. Credentials can
never be removed: an installation must not go back to "open for setup".

Every change of the login (`_proven`) needs a session, the current password and, with the
two-factor login on, a code: a session may be stolen, or left open on somebody's desk. No
program can make one, with a password or with the token (`_session_only`). The changes come one
at a time (`PASSWORD_CHECKS`), and the session has to be open still when the turn of each comes
(`_still_open`, [why](decisions.md#security)): what waits behind a new password, which ends every
session, is refused.

### The two-factor login

`twofactor.py`, off until somebody turns it on in the **Security** tab. The login then needs a
code of an app too: TOTP (RFC 6238), 6 digits, 30 s, SHA-1, which every app understands. It
works with credentials of either kind, so it has a file of its own,
`/config/web/two-factor.json` (mode 0600). The secret has to be there as it is, since every
code is computed from it.

- **Turning it on** takes two steps: the page shows the secret, as a QR code, a link for an app
  on the same device and a text, and it counts only once a code of the app has confirmed it, or
  a secret that never got there would lock the owner out. The page also says when the clock of the
  NAS and the one of the browser are more than 20 s apart. Every other session ends.
- **The QR code** is drawn by `qr.py`, in the gateway: no service of others sees the secret. For
  each version it can make, codes were compared module by module with those of `qrencode`
  and read back with `zbar`.
- **A code is worth one login.** The time step of the last one is kept in the file, and no code up
  to it is taken again, also after a restart. Codes of the step before and after are taken too
  (`STEPS_OFF`), for a clock that is a little off. A disk that is full, or does not answer within
  `USED_PATIENCE_S` (2 s), keeps nobody out: the use of the code is noted in memory first, and
  only a restart would forget it.
- **Ten recovery codes** (49 bits each) are shown once, when it is turned on. Each lets in once in
  the place of a code of the app; they are kept as scrypt hashes. New ones take the place of all.
- **What was wrong is not told.** With a wrong password or a wrong code the answer is the same
  (`wrong_code_or_credentials`), and takes the same time, since both are always checked
  (`TwoFactor.check`): whoever tries passwords does not learn that one is right. The log does say
  it, as a warning: a right password with a wrong code is somebody who knows the password.
- **Guessing.** Besides the limits of `LoginLimiter`, `MAX_FAILURES` (100) wrong codes in a row
  with the right password end the codes of the app: 100 tries are worth 0.03 %. A recovery code
  still lets in, and the count begins again.
- **No way around it.** HTTP Basic is refused, without a look at the password (`token_required`).
  A file that is there and cannot be read lets nobody in: damaging it must not turn the second
  step off.

### The access token

What reads `/metrics` or the API without a browser can have a token (`AccessToken`,
`/config/web/token.json`) in the place of the password: `Authorization: Bearer hfc_…`, or as the
password of HTTP Basic with any username. It only reads: any request but a GET gets 403
`token_read_only`. There is one, of 256 random bits, kept as a SHA-256 hash, since nobody
guesses it, and shown only when it is made. A new password does not end it: a new token does, or
**Delete it**. The core is told that the request is a program's (`X-Webui-Program`): it is no open
page, and does not keep manual control alive.

A program that goes on with an old one gets 401 `wrong_token`, and the log says so, once an hour
for each address. It is no wrong password, and does not count as one (`AccessToken.tried`,
[why](decisions.md#security)). An `Authorization` that is neither a token nor HTTP Basic, such as
the `Negotiate` that a proxy may pass on, is let alone, as if it were not there.

### A login that nobody can pass

A forgotten password, a phone that is lost with the recovery codes. **Forgot the password** in the
login page (`POST /api/reset`) writes a one-time code in the log, like that of the setup: 64
bits, for 15 minutes (`RESET_S`). With it (`PUT /api/reset`) one sets new credentials; the
two-factor login is turned off, the token deleted and every session ended, since somebody else may
have had them. Credentials that come from the environment stay: only the second step goes. The code
is worth nothing to whoever cannot read the log of the container, so anybody on the network may ask
for one, and gets no more than a line in it, one for each code. It is taken from an address that is
blocked for its wrong passwords too, and however many wrong codes came before
([why](decisions.md#security)).

The page shows the log too, to every session and to the token. So `LogBuffer` keeps the codes of
the gateway (`LOGIN_CODE`) out of it: they go to stdout alone, which is `docker logs` or the
journal. And of a file that cannot be read no log says more than why (`storage.reason`): the error
of Python for a byte that is no text has the whole file with it, and `two-factor.json` holds the
secret of the codes, `settings.json` the token in the address for the notifications
([why](decisions.md#security)).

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

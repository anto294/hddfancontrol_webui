# The web page

How the page in `hddfancontrol_webui/static/` is built and the rules it keeps.

## No build step

The page is plain HTML, CSS and classic scripts, served as they are: no bundler, no
framework, no package to install, no external resource. A user can read what runs in
their browser, and the image needs nothing beyond Python.

| File | Job |
| --- | --- |
| `index.html` | Every tab as a `<section>`; texts are `data-i18n` keys |
| `i18n.js` | Languages, `t()`, the language picker and the theme switch |
| `icons.js` | Line icons drawn for the project, built as SVG nodes (`icon(name)`, `data-icon`) |
| `app.js` | State, helpers (`el`, `ltr`, `fmtTemp`…), banners, the overview, polling, the start |
| `fans.js`, `drives.js`, `history.js`, `settings.js`, `security.js`, `ipmi.js` | One tab each, sharing the globals of `app.js` |
| `wizard.js` | The guided setup |
| `login.js`, `https.js` | The login and HTTPS redirect pages |

The scripts load in that order with `defer`; later ones use the globals of earlier
ones.

The details of a drive (its full SMART table, every attribute, the failure rates and
the trend) open in a window over the page (`openDetails` in `drives.js`, a `<dialog>`
shown with `showModal`): the cards keep what matters every day, and a long table never
stretches the tab. Escape, the close button or a click outside it closes it; the trend
is read the first time it opens. The attributes say when they were read, since there is a
temperature among them, which is not the one of the card.

The footer shows the running version and, when `status.update` names a newer release
(`updates.py`), a link to its page on GitHub.

## Rules

- **No HTML from data.** The DOM is built with `el()` and `textContent`. Never
  `innerHTML` with anything that came from the server.
- **No inline style or script.** The CSP forbids them. Charts and bars are SVG with
  attributes; a dynamic look is a class change.
- **Animations by class only**, and updated in place, so an animation does not restart
  at every poll; `prefers-reduced-motion` turns them off.
- **No polling while the tab is hidden** (`every()`), except the status during manual
  control: the server ends manual control when no page asks any more. A round that
  throws is logged to the console and the next one is scheduled all the same: a bug in
  one render must never stop the polling, and with it manual control.
- **Only the tab shown asks for its data.** The log lines (`pollLogs`) are asked for only
  while the Logs tab is open; opening it first catches up from the last line it has
  (`after=`), then draws the whole log. The server keeps as many lines
  (`LOG_BUFFER_LINES`) as the page (`LOG_MAX_LINES`), 2000, so nothing is missed.
- **Only the tab shown is drawn.** `pollHardware` keeps the rates (`updateRates`) from
  every snapshot, but draws the overview, the fans and the PWM test list only while
  their tab is shown; `showTab` draws a tab from what the page has when it opens.
  `pollStatus` does the same with the overview, the Fans state, the PWM test and the
  temperatures of the Drives tab (`renderSmartTemps`), but always runs `renderHeader`,
  `renderBanners` (the banners of the safety rules), `renderSmartState` (a SMART reading
  that ends reloads the data the bay map and the settings use), `syncIpmi` (the button of
  the IPMI tab), `followBays`, `wizardOnStatus`, `followScan` and `followSettings`.
- **A temperature is the one of now, on every tab** ([why](decisions.md#page)). `tempNow`
  (`drives.js`) says it for the bays and for the cards of the Drives tab, as the overview does:
  what hddfancontrol measured last, with its colour, or that the drive is asleep. Without a
  measure (a drive that is only monitored, hddfancontrol that does not run, a name that the page
  does not know, as those of `/dev/disk/by-path`) it is that of the last SMART reading, with
  `· SMART` next to it and no colour. So it is when the last measure is too old for the fans too
  (`latest.stale` in the status): the overview still lists it, with its time, but not in its
  tiles. The cards are drawn when the SMART data comes; at the polls only their temperatures
  change, in place.
- **What was asked for is in sight.** The alerts are above every tab, and some of them fill a
  phone. After a tap on a tab, and at each step of the guided setup, `showTop` scrolls to its
  beginning, unless that is in the upper half of the screen already. When the page opens,
  the alerts come first.
- **What did not change is not drawn again.** `renderBanners` works the banners out anew at
  every poll, every 3 seconds, and `putNodes` changes only those that differ; the overview
  and the PWM test do the same with their lines, and `setText` with every text that a poll
  writes. An alert put there anew would be read out by a screen reader each time, its button
  would lose the focus of the keyboard, its text could not be copied, and the icon of a fan
  would begin to turn again. Both go by what they wrote last (`pageWrote`) and not by what is
  there: a browser that translates the page, into a language that it does not have, puts its own
  words in the place of these, and they came back at every poll. So nothing else may write the
  text of such a node.
- **An error has a place of its own.** The banners are those of the status: anything else
  among them is gone at the next poll, right after many actions too. The error of an
  action goes above them, in `#errors` (`alertBanner`), and stays for 20 seconds
  (`ERROR_SHOWN_MS`) or until it is hidden. That of something a tab reads and cannot (the
  history, the drives) has a key, and stays until it could be read (`clearAlert`) or the
  tab changes. The tab tries again every few seconds, and says the same error once: a new
  banner each time would be read out by a screen reader, and one that was hidden would be back.
- **What became of an action is read out.** The text beside the button ("Saved and applied", or
  why not) is in a live region (`role="status"`), for whoever does not see it. A test holds for
  every such text, by its id (`…-result`).
- **A late answer draws nothing.** What may change while the page waits for an answer (the
  window of the charts, a schedule that is being typed) is looked at again when it comes
  (`loadHistory`, `previewCron`): that for a year can come after that for a day.
- **The settings are the server's**, and so are the names and the map of the bays. The page
  keeps the ones it read, the settings with their revision (`takeSettings`). When the status
  names another one (`settings_revision`, `labels_revision`: a fan or a sensor found under
  another hwmon number, a save from another page), `followSettings` reads the settings, the
  names and the hardware again; for the map (`bays_revision`) `followBays` does.
- **A page left open shows what one opened now would** ([why](decisions.md#page)). The polls draw
  the overview, the fans and the list of the PWM test; in Settings what stands beside the fields
  (`renderSettingsNow`: how fast each fan turns, how warm each sensor is) and the curve, whose dot
  is the hottest drive; in the guided setup the speeds of the fans (`updateFanChoices`). The rest
  keeps what it was drawn from (`pageBasis`: the settings in force, the names, the drives and
  chips that the host has), and is drawn again at the first status that finds something else: the
  cards of the drives (`renderSmartState`; the SMART data comes again, since it says which drives
  are gone), the Settings form and the editor of the bays. A form is drawn again only when nothing
  would be lost. That of the settings stays as it is while a field is in use or has been changed
  (`settingsTouched`), a look at another tab included (`openSettings`), and its save names the
  revision it was drawn from (`formRevision`), so that the server follows what moved since
  ([architecture](architecture.md#settings)). Beside **Save and apply** the page says that there
  are changes not saved, and discards them when asked: `renderUnsaved` compares what a save would
  send with what it would have sent when the form was drawn, at each change and at every status. The
  editor of the bays waits while it is in use, and keeps the choices that were not saved. The
  charts and the Security tab, which the status says nothing about, are read again every minute
  (`POLL_HISTORY_MS`), the latter not while something is typed there, or shown that is shown only
  once (`followAuth`). `tests/test_page.py` compares the two after each change that can be made
  elsewhere.
- **A page does not outlive its web UI.** All it knows is of one run: its scripts, the revisions,
  the last line of the log that it has. A session ends with the run, and the page goes to the
  login. Where a proxy logs in with a header of its own the page would go on: when the status
  names another run (`run`), it loads itself again.
- **Words stay whole.** The label column of a table (`.list.labels`) is as wide as its
  longest word, in every language, and so are the columns beside the fans in the tables of the
  PWM test (`.fan-values`); only names that are not ours (drives, fans, paths, smartctl's
  attributes: `.code`) may break anywhere.
- **The page never slides sideways**, from 320 pixels up, in the engines of Firefox, Chrome
  and Safari. They do not agree: WebKit counts the longest option of a menu (`contain` on
  `select`), and Chrome stretches a tick over its cell. A change of the layout is tried in
  all three.
- **A field that is tapped does not enlarge the page.** Safari on an iPhone does that when the
  text of a field is under 16 px, and leaves it so. On a touch screen (`pointer: coarse`) the
  text of the fields is `1rem`, whatever is around them.
- **Nothing is higher than what is seen.** On an iPhone `100vh` is the height without the bars
  of Safari, which are there most of the time. A window over the page has a percentage of the
  screen, a page `100dvh`.
- **The text is as large as the browser is set to.** Its sizes are in `rem`, that of the body
  too, so all of them grow together. In the charts alone they are in pixels, like the room
  that the labels have there. On a phone with text from 125 % up (`max-width: 19.9rem`, where
  the rem of a media query follows the setting too) what stands side by side goes under each
  other, long words are cut, and the header scrolls away with the page. Measured in every
  language up to 200 %.
- **Rates in the page.** The hardware snapshot carries raw counters (I/O sectors, CPU
  ticks) and a monotonic `clock`; `updateRates` turns two snapshots into rates, so the
  server keeps no state per client.
- **Errors are words, and each has a code.** The API answers `{error: word, ref: "HFC-510",
  problems: [{field, code: word, ref: "HFC-513", params}]}`; the page translates
  `error.<word>` and puts each problem under its field. `t()` adds its code to every text
  that is about a problem (`static/codes.json`, by the key of the text), and `say`
  (`i18n.js`; `el`, `setText` and `applyI18n` write with it) makes each code a link to its
  section of [errors.md](errors.md), in the login page too: nobody writes one in a text or
  in a script.
- **A network error is only a network error.** `pollStatus` shows "the server does not
  answer" only when the request fails, and the other polls leave it at that; each part of
  the page is then drawn on its own (`draw`), and a bug in one goes to the console without
  hiding the others (the banners of the safety rules first).
- **No request waits for ever.** `api()` gives each one a limit: `POLL_LIMIT_MS` (20 s) for
  the polls of the status, the hardware and the log, `ANSWER_LIMIT_MS` (130 s, more than
  `CORE_TIMEOUT_S` of the gateway) for the others. A NAS that is switched off, or a network
  that is gone, sends nothing back, not even an error: browsers wait for minutes, and the
  page went on showing the last temperatures and said nothing. An answer that is no JSON,
  such as the login page of a proxy whose session is over, is no answer either.

## Languages

Texts are flat keys in `static/i18n/<lang>.json`: English, Italian, Spanish, French,
German, Brazilian Portuguese, Russian, Japanese, Chinese, Hindi and Arabic. A new key
goes into every file, translated by meaning, not word for word, and reviewed as a native
speaker would read it. `tests/test_translations.py` fails when a key, a placeholder, a
server error code or a status lacks a text, or when a language is missing from
`LANGUAGES` (`i18n.js`), `NOTIFY_LANGUAGES` (`settings.py`) or the notification language
options of `index.html`. Alerts sent by the server use the same files (`alert.<kind>`).

No text is written in `index.html`, `login.html` or the scripts: `data-i18n` is the key
of an element's text, `data-i18n-label` that of its name for a screen reader (every
field has one: its `<label>`, or in a table an `aria-label` with its column and its
row), `t()` gives the rest (`https.html`, which can load nothing else, says it in
English and Italian). The log, the names of drives, chips and attributes and the
messages of other programs stay in English. What smartctl says of a self-test or a form
factor is translated when it is one of its known answers (`selftestText`,
`formFactorText`) and shown as it is otherwise; next to a failed or interrupted
self-test its own words stay, since they are what one looks up. The menus of TrueNAS
(`banner.truenas_hint`) have the names of its own translation (`src/assets/i18n` of
truenas/webui), in English where it has none (Portuguese, Hindi and Arabic).

Numbers follow the language too. One with its unit in words ("7 days", "3.5 inches") goes
through `fmtUnit`, which takes the words from the browser; any other that can have
decimals goes through `fmtNumber`: "48.3" is "48,3" in Italian, never with a thousands
sign. The messages of the server do the same (`DECIMAL_COMMA` in `alerts.py`). A count
follows its noun ("Restarts: {count}"), so that the text is right for one too in every
language, or the key has a twin for one (`alert.hidden_one`).

So do dates, but English alone does not tell their order: 1/2/2027 is in January for an
American, in February for nearly everybody else. The page takes that of the browser, and has
the day first for one in a language that the page does not have (`englishLocale`). The server
does not know who reads: its log and its messages have `2027-01-02 08:00` (`local_time`).

Arabic turns the page right to left (`dir="rtl"`). So the CSS uses logical properties
(`margin-inline-start`, `text-align: start`), never left or right, and a number with
its unit, or a path, goes through `ltr()`, which wraps it in direction isolates so
"48.3 °C" does not become "°C 48.3", nor "/dev/sda" "dev/sda/". Inside a sentence `t()`
isolates each value, and `ar.json` a number with its unit (`\u2066{temp} °C\u2069`,
written as escapes because the two characters are invisible). A name that can be cut has
`dir="auto"`, so that it loses its end and not its beginning. The charts, the log and the
support request stay left to right.

## Theme

Light, dark or the system's: `data-theme` on `<html>`, remembered in `localStorage`.
`style.css` defines colours as variables, with the dark ones for the system setting and
for `data-theme="dark"`. The bars that the browser of a phone draws around the page take the
colour of the header (`paintBars` in `i18n.js`).

Each colour has one use ([why](decisions.md#page)), and `tests/test_page_js.py` computes what
is said here for both themes:

- **Text**: `--text`, `--muted`, `--accent`, `--ok`, `--warn`, `--danger` and `--band0` to
  `--band6` have a contrast of 4.5 to 1 at least on every background of their theme.
- **What is filled** next to a text that says the same, such as a bar, an edge or the risk
  scale: `--accent-fill`, `--ok-fill`, `--warn-fill`, `--danger-fill` and `--seg0` to `--seg6`
  are livelier, with 3 to 1 on a card. Never for a text.
- **Lines of the charts**: `--c1` to `--c8`, in this order. Each is far from the next one, also
  for who does not see red or green (0.08 at least in OKLab, 0.15 with full sight, where black
  is 1 from white). A series past the eighth has the first ones again with a dashed line, then
  a dotted one (`LINES` in `history.js`), in the chart, in the legend and in the box under the
  pointer.

The green, the orange and the red of the first two say how something is, and nothing else: a
name or a number that is only a fact stays in the colour of the text.

With forced colours (the high contrast of Windows) the browser puts a few colours of its
own in place of these, and shows borders that were transparent. What only a colour says has
a rule under `@media (forced-colors: active)`: the tab that is open, the lines of a legend,
the steps of the guided setup. SVG keeps its colours by itself.

## Tabs

| Tab | What |
| --- | --- |
| Overview | The Control card in two groups (fan control: state, mode, the hottest drive that it follows; services: the programs and **Restart**), the card of the host (CPU), drives with bars and trends, the extra sensors after them (`latest.sensors` of the status names them: only the settings tell them from drives, and they count in no figure about the drives), fans with the speed that they have (the one asked for is in the title of the line), the bay map with animated drives (spinning platters, a head and a LED driven by real I/O; moving electrons for SSDs) |
| Fans | Every PWM output, its speed, RPM and name, with a slider while it can be moved and a bar otherwise (`showSlider`); a note for each fan chip that no driver of this kernel reads (`no_driver` of `GET /api/hardware`) or whose driver only shows its fans (`read_only` of an output: in no list to choose from, `pwmChoices`); manual control; the hardware support request |
| Drives | A card per drive with what matters every day: what it is, its temperature now, its age, its self-test, the counters above 0, the failure risk on its scale; all the rest in its details; self-tests; a drive that is gone can be archived or deleted, and the archived ones restored |
| History | Charts of temperatures, PWM and RPM, CSV export; a series has the name of its drive, fan or sensor on the overview (`seriesDriveName`, `pwmLabel`) |
| Settings | Everything of `settings.json`, folded sections, a cron composer for each schedule, backup; at the top where the settings come from and, when there is a file to delete (`settingsSaved`), **Back to environment variables** |
| IPMI | Only with a BMC (experimental, [bmc.md](bmc.md)) |
| PWM test | Start and stop values of the fans, once a test has run; under the list, as in Settings, why it lacks some or is empty (`renderChoiceNotes`) |
| Security | Credentials; the two-factor login, turned on with a QR code (`qrCode`, always dark on white) and a code of the app, and its recovery codes, shown once; the access token for programs. The fields of a code (`.with-code`) are there only when the login asks for one |
| Logs | The last lines of every source |

The login page (`login.js`) is four forms in one: the first setup, the login, with the code of the app or a
recovery code when it asks for one, and the reset with a code of the log, for new credentials or, when those come from
the environment, to turn the two-factor login off.

The notification address comes masked (`•••` for its token, password, ntfy topic or the path of a JSON webhook):
the field shows it so, with a note, and sends it back unchanged to keep it; a click
selects it all, so typing replaces it. A backup (`/api/backup`, written and read by the
server, see [architecture.md](architecture.md)) holds it masked too, and importing one
keeps the address in force.

The drive table has the drives of the host, then those that control the fans and are not on
it now (`driveRows`), as **Not found**: so a dead one can be taken out, and the save made
meanwhile keeps it. One that is only monitored is archived or deleted in the Drives tab.

The fan groups and the limits per drive list the drives ticked in the drive table, those
that are not found too, and the paths under **Other drives** (`chosenDrives`), so a save
while a drive is away keeps its group and its own limits. An interface name (`ata`) is many
drives and has neither; `from_dict` refuses it there too.

A fan that is ticked without values gets `SAFE_START` (200) and `SAFE_STOP` (110), in sight, as
in the guided setup when the PWM test is skipped (`fillFans`): the server takes no fan without.
A drive that is ticked for the fans is ticked as monitored too, which can be taken away.

What the server finds wrong stands under its field, or under its table, a line for each
problem. There `problemPlace` says what it is about, as "Front · Start" for `pwms.0.start`: the
server names the fans and the sensors by their place in the document that was sent, and a
drive by its path.

The **guided setup** opens by itself while the settings come from the environment with
no drive and no fan, until it is closed once (`localStorage` `setupSkipped`). It builds
a settings document from the answers and saves it through `PUT /api/settings`, like the
Settings tab. The settings it does not ask about stay, except the ones the server would
refuse with the answers: the limits of drives not chosen, and a target over the maximum,
which goes 5 °C under it. It begins with what is in force (`openWizard`): the drives, the fans
with their values and groups, the temperatures and the sleep. Where these are none of its choices
there is one more, "As it is now" (`wizardSame`), which keeps the mode and the times of the single
drives too; but not for the temperatures as long as no fan is chosen, since they are only the
defaults then (`wizardInForce`). So it can be done again, and what is not changed in it stays: a
drive that is only monitored too, and the name of each drive, which its SMART data is kept under
(`wizardMonitored`). A drive or a fan of the settings that is not on the host now is in its list,
marked and ticked, as in the Settings tab (`wizardDrives`, `wizardFans`); with none of the others
there it is another host, and it is not ticked. At a first setup
the hard drives are ticked, but not those on USB (`wizardTicks`): a memory stick, which is a hard
drive for the kernel, gives no temperature. Nor does a volume of a RAID controller or an iSCSI
target, a drive on no bus that the kernel names whose vendor is not `ATA`. No fan is ticked, and wherever fans are chosen (here,
in the PWM test and in Settings) one text says which to leave out: those of the processor or of a
graphics card, and pumps (`fans.only_drives`). Left for another tab, it goes on where it was, with
what was chosen, until it is closed or saved (`wizard.open`).

Names (`labels.json`), the bay map (`bays.json`) and the BMC configuration (`bmc.json`)
are saved on their own endpoints and never restart fan control. A name is saved as soon as
it is typed, in the Settings form too, so it is no change of that form that a new drawing
would lose.

What could not be loaded is not empty, nor loaded: the page asks for it again at the next
status, as for what has changed (`followSettings`; `smartBasis` and `baysRevision` are null
then). The editor of the bays stays hidden until the map is there, since a save would put an
empty one in the place of the real one.

A tile of the bay map (up to 12 in a row) holds the drawing of its drive and the text beside
it, or under it where it is too narrow for both: the text wraps by itself (`.bay-text`,
`flex: 1 1 4.4em`), whatever the number of columns and the width of the screen. No tile gets
narrower than `--bay-min`, the room for a temperature or a word of its state: a row that
does not fit scrolls sideways, in the editor too. The edge of a tile tells of the temperature;
a drive that SMART warns about has a sign in the corner (`.bay-mark`).

In the bay map editor (Drives tab) the bays move like blocks: drag one by its grip onto
another and the two swap their drives, or press one grip and then the other (the way for a
keyboard). It uses pointer events, not HTML drag and drop, which touch screens lack. Nothing
is saved until **Save the map**. A drive of the map that is not on the host stays among the
choices, marked "not found", so a save does not empty its bay.

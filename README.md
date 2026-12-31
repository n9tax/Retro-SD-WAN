# Retro SD-WAN

A self-hosted web GUI for reconfiguring Cisco IOS gear at retro-telephony
shows — built around a Cisco 2851 voice router (`n9taxbell`) and a Catalyst
3850 48-PoE switch, but generic to IOS/IOS-XE devices. Manages **multiple
devices** (pick one in the header selector), each over its own **serial
console**, **ssh** or **telnet**, and serves a browser UI for the common
show-floor jobs:

- **T1 / PRI provisioning** — set framing/linecode/clock/cablelength and carve the
  24 timeslots into any mix of:
  - an ISDN **PRI** (full or fractional; D-channel on slot 24, optional
    `isdn protocol-emulate network` so the router plays central office),
  - **DS0 voice groups** (CAS: E&M wink/immediate/delay, FXS/FXO loop & ground start, FGD),
  - **data channel-groups** (Serial x:N interfaces with PPP or HDLC and an IP address).
  The GUI validates overlaps/group-number collisions, previews the exact IOS
  commands, and applies them only when you say so.
- **Dashboard** — what needs attention across every device (ports err-disabled,
  errors or drops rising, devices not answering), then live traffic per port with
  small graphs. With SNMP history on, the graphs go back up to a year.
- **Map** — drawn from CDP, LLDP and the interface configs of every device, phones
  included. It is stored, so it opens at once and gear that's switched off stays on
  it; **Discover** asks the devices again. Drag devices around, zoom, go full screen,
  right-click a link for the networks it carries.
- **Backups** — every device's running-config once a day (or on demand). A version is
  kept only when something changed; compare any two, or download the lot as a zip.
- **Ethernet** (router) — view GE ports/loopbacks/SVIs, edit IPs and descriptions,
  and create 802.1Q subinterfaces (e.g. a management VLAN with its own IP subnet
  for administering switches and other devices).
- **Switch Ports** (switch) — live port grid from `show interface status` +
  `show power inline`: enable/disable ports, PoE auto/never/static, access-VLAN
  assignment, descriptions, per-port power draw and detected powered devices;
  VLAN create/delete.
- **Call routing** — browse, create, edit, and delete POTS and VoIP dial peers.
- **Phones** — provision Cisco SPA, Cisco 88xx/78xx/79xx, Polycom VVX and Polycom
  SoundPoint IP phones against the router's CME registrar: one-click registrar
  setup (incl. DHCP
  options 150/66), phone discovery from the switch (CDP + PoE), per-phone
  extension/label/model, and generated bootstrap files pushed into router flash
  over HTTP and served to the phones by the router's own TFTP server — SPA
  flat-profile XML, Polycom master config + per-MAC reg cfg (VVX and
  SoundPoint IP alike), CUCM-style `SEP<MAC>.cnf.xml` for
  88xx/78xx/79x1 on SIP, `SIPDefault.cnf` + `SIP<MAC>.cnf` for 7940/7960, flat
  profile for MPP/3PCC firmware, plus dial rules in each family's dialect. 79xx
  phones can also run SCCP, which CME provisions itself (just set the ephone
  type). Power-cycle a phone remotely by toggling PoE on its switch port.
- **XML phone services** — apps the Cisco phones open from their own Services and
  Directories buttons: the show directory, a name search, live extension states and
  the call log, plus an optional idle screen. Served straight from this app as
  CiscoIPPhone XML objects, with the URLs baked into each SIP family's config file
  or, for SCCP phones, applied to CME with `telephony-service` url commands.
- **Extension grid** (dashboard) — live status box per extension: on hook, off hook,
  ringing, connected → peer number, SIP registered/offline. Polls the router every
  8 s while the dashboard is open (from `show voice port summary`,
  `show call active voice brief`, `show sip-ua status registrar`).
- **What's plugged in** (same grid) — lines with a phone or modem are royal blue, with a small
  phone or modem icon. *Check for phones* tests every line that isn't in use. An
  IAD2430-series router measures that itself (`test voice port … phone-detection`, about 5 minutes
  for 24 lines). On modules with Silicon Labs line chips (EVM-HD-8FXS/DID,
  EM3-HDA-8FXS and VIC3-4FXS/DID proven, the router needs `logging buffered`)
  the app cuts the line's battery for a fifth of a second and watches how fast the voltage falls,
  which a phone's ringer slows down (about a minute for 24 lines). On every router a line also turns blue the first time it is used, checked
  every 20 seconds in the background. That is how modems and some electronic phones show up, since
  the test can't hear them. A line that stays connected for 30 seconds to the Total Control's
  number (Call Audit, outside systems) or to another modem line counts as a modem
- **Bulk numbering** (Voice Ports tab) — select any set of analog ports and assign a
  consecutive number range in one apply.
- **Security** — per-device audit cards plus one-click fixes: enable secret / vty /
  console / local-user passwords, SSHv2 enablement (key generation, vty transport),
  management ACL on the vtys, password-encryption, http-server off, MOTD banner.
  *One login for every router and switch* gives them all the same local user, tries it on
  each, and only then deletes the other local users, updates the Devices tab and saves.
  The app itself can serve HTTPS (self-signed) and has user accounts (see
  *Signing in*).
- **Shut ports** — shutting a switch or router port from the app puts a message of your
  choice (`UNUSED`, set on the switch's port page) in front of its description; enabling it
  takes the message off again. Or let it replace the old description.
- **Voice ports** — see every FXS/FXO/PRI port and which dial peers point at it.
- **Simulated billing** — pull `show call history voice` over serial or a TCP/IP
  (telnet) connection, dedupe legs into calls in a local SQLite store, rate them
  ($/min, 60-s rounding), export CSV. Optional auto-poll keeps collecting while
  the show runs.
- **Exec console** — run show/debug/csim commands from the browser, or type
  `conf t` and configure; the prompt follows the mode you're in
  (`reload`/`erase` are blocked).
- **Raw config** — view and download a backup of the running-config.
  Edit it as text: only your own edits are sent, trunk VLAN lists are changed with `add` and
  `remove`, and you are asked again when a change could cut the app off or leave ports dead.
- **Themes** — Dark, Light or Borland (blue, text-mode font), picked in the header
  and remembered per browser.
- **Save to NVRAM** button = `write memory`. Nothing is saved to startup-config
  until you press it.

## Running

```sh
./run.sh
```

Then open http://localhost:8080 (binds 0.0.0.0 so any machine on the show LAN
can reach it — add yourself as a user (the **?** top right), or keep it on a trusted
network). First run creates `.venv/` and installs the requirements. Settings
live in `config.json` (copy `config.example.json` and edit); collected call
records live in `data/cdr.sqlite`. To keep both somewhere else, set
`RETRO_SDWAN_HOME` to a folder that holds `config.json` and `data/`.

### Signing in

Off until there is a user: click the **?** top right and add yourself. From then on every
page and API call needs a user name and password, and your initials take the place of the
**?**. Click them to change your password, log out or, as an admin, add users, reset their
passwords and remove them. A new or reset user gets a temporary password and has to choose
their own at the first sign-in. Everyone signed in can use every tab.

Repeated wrong guesses are slowed down, and changing a password signs that user's other
browsers out. Three paths stay open because a phone or router has nowhere to type a
password: `/api/prov/` (phone config files), `/api/media/` and `/api/xml/`. Phone config
files can contain SIP passwords, so keep the app on a network you trust.

Locked out? On the machine the app runs on (no restart needed):

```sh
cd /opt/retro-sdwan && sudo python/bin/python3 -m router.users reset NAME    # installed service
.venv/bin/python -m router.users reset NAME                                  # git checkout
```

Upgrading from the version with one shared password: it becomes the user `admin` with that
same password.

Stored device passwords are never sent to the browser; they show as dots.

### Traffic history (SNMP)

Without SNMP, traffic is read over the device's command line while somebody is looking
at the dashboard. Give a device a read-only community and it is polled in the
background and the history kept (every sample for two days, then averages, up to a year):

```
access-list 98 permit <address of this app>
snmp-server community <something> RO 98
```

then type the same community on the Devices tab. Interval and how long to keep are
under **Monitoring** there.

## Installing on a server

The offline bundle carries its own Python and packages, so the server (x86_64 Linux with
systemd) needs no internet and nothing installed.

```sh
./deploy.sh user@server            # build, copy over ssh, install as a service
./deploy.sh user@server --media    # ...and copy this machine's media/*.au too
```

or by hand:

```sh
./make-offline-bundle.sh                                   # here
sudo tar xzf retro-sdwan-offline-*.tar.gz -C /opt          # on the server
sudo /opt/retro-sdwan/install.sh --service
```

It runs as the service `retro-sdwan` under its own account with no login. Repeat the
same steps to update: `config.json`, `data/` and your own `media/` files stay.
`sudo ./install.sh --uninstall` removes the service and leaves the files.

Moving an existing setup: copy `config.json`, `data/directory.json` and `media/*.au` to
`/opt/retro-sdwan`, run `install.sh --service` again (it fixes the ownership), then:

1. **Your initials, top right → Address phones and routers reach this app on**: the new address.
2. **Phones → Push provisioning files** and re-apply the XML service URLs. The old
   address is baked into every phone's files.
3. Allow the new address in any management ACL and SNMP access list on the devices.

Optional packages on the server: `tcpdump` (Capture tab), `tshark` (capture from a
switch port over ERSPAN), `ffmpeg` (convert uploaded audio to `.au`),
`snmp` (Total Control chassis).

## Deploying at a show (Raspberry Pi)

Any Pi running Raspberry Pi OS (or any Debian-ish Linux) works. Serial consoles
appear as `/dev/ttyUSB*` (USB-to-RS232/RJ45 dongles) or `/dev/ttyACM0`
(built-in USB console ports).

```sh
# 1. prerequisites
sudo apt update
sudo apt install -y git python3-venv openssh-client openssl ffmpeg
#    ffmpeg is optional — only needed for auto-converting uploaded audio
#    to .au on the IVR page. openssh-client is the ssh transport.

# 2. serial port access
sudo usermod -aG dialout $USER     # log out/in afterwards

# 3. install
git clone https://github.com/n9tax/Cisco-Network-Manager.git
cd Cisco-Network-Manager
cp config.example.json config.json
nano config.json                   # devices, ports, passwords, dial plan

# 4. first run (creates .venv and installs deps)
./run.sh
```

For auto-start on boot, use the included systemd unit:

```sh
sudo cp deploy/retro-sdwan.service /etc/systemd/system/
sudo nano /etc/systemd/system/retro-sdwan.service  # fix User/paths
sudo systemctl daemon-reload
sudo systemctl enable --now retro-sdwan
journalctl -u retro-sdwan -f    # watch the log
```

Show-day checklist:

1. Edit `config.json` device entries for how things are cabled that day
   (serial first; switch to telnet/ssh once management IPs are up).
2. Clear the Billing store so bills start clean, and set the company/title.
3. Push provisioning files (Phones tab) if router flash was swapped/erased.
4. Audio prompts (`media/*.au`) are not in the git repo — copy your `media/`
   folder onto the Pi alongside the code, then push files from the IVR tab.
5. Switch sign-in on (the **?** top right) — the whole show LAN can reach this app.
6. `write memory` on the devices once everything checks out (💾 button).

## Devices & transports

**Deactivate** on the Devices tab keeps a device and its settings in the list, but the app stops
contacting it in any way: no logins, no SNMP, no backups. It leaves the selector and shows grey on
the map; its old backups stay readable, and the call audit uses the last one. For gear that's
packed away, or whose address something else has now.

Devices are configured on the **Devices** tab (stored in `config.json`): name,
role (router, switch, UniFi, Total Control), and per-device transport —

- **serial**: a console cable (`/dev/ttyS0`, `/dev/ttyUSB0`, ...). Your user must
  be in the `uucp` (or `dialout`) group.
- **ssh**: what new devices start with. Uses the system's `ssh`, including the old
  ciphers a 2851 needs. When a login fails the message says why (wrong password,
  nothing listening, no common cipher…).
- **telnet**: any vty-reachable IP, for gear without ssh. Use serial to bootstrap a
  device, then give it a management IP and switch.

## Total Control (dial-in modems)

For a USR/3Com Total Control chassis with a HiPer ARC, HiPer DSP cards and a network
management card (NMC). Add it on the **Devices** tab with the role *Total Control*: telnet
to the ARC's address, plus the NMC's address and its read and write communities. The
machine running the app needs the net-snmp tools (`sudo apt install snmp`).

Pick the chassis in the dropdown at the top and three tabs appear:

- **Chassis** — cards and their code versions, power, fans and temperature, and every modem
  as a tile: who called, from which number, speed and modulation. The first look takes about
  20 seconds to fill in (the NMC answers for one modem at a time); after that calls show
  within seconds. Click a modem to hang up its call or reset just that modem. Click a T1
  timeslot to busy it out, now or after the call ends, and to put it back.
- **Dial-in** — who is connected (and a disconnect button), the user accounts and the
  address pools callers get their IP address from. These changes are saved on the ARC
  right away.
- **Settings** — every setting of the chassis. *Cards*: the T1 lines (ISDN switch type,
  framing, clocking, timeslots), the modem templates, single modems, the DSP cards and the
  management card, with the names from 3Com's own manager. *HiPer ARC*: name, time, RADIUS,
  PPP, prompts, DNS, IP, dial-in ports and users, plus its lists (pools, routes, DNS servers,
  SNMP communities, syslog).
  - **Find** filters by name. **Show only what differs from** compares with factory defaults
    or another card, and *take* copies the other value into the form.
  - Nothing is sent before **Apply**, which lists the changes first. Each one is read back,
    so a card that ignores a setting is reported.
  - A card uses a change at once but forgets it at its next restart unless you press **Save to
    card**. A few, such as the ISDN switch type, only take effect after **Restart card**
    (two minutes, and it cuts that card's calls). The ARC saves by itself.
  - To change all modems of a card, change one template and press **Give to its modems**, or
    tick *to every modem on this card*.

## Logs

The app is a log server (syslog) for all the gear: routers, switches, the Total Control, and
anything else that can send to UDP 514. The **Logs** tab shows messages as they come in, with
filters for device, level and time, and a search where every word must match.

- *Point here* makes a router, switch or Total Control send its log to this server and to no
  other. It keeps the address the app knows it by as the sender, so messages carry the right
  name. The config is saved once a message has arrived, unless the device has other unsaved
  changes; if none arrives, the old settings go back.
  A Total Control isn't checked: it may have nothing to say for hours.
- Other gear (UniFi, Linux) is set up on the device itself and shows up by the name it sends.
- Messages are kept 30 days, or until they take 2000 MB, whichever comes first. Both can be
  changed on the page. The time shown is when a message came in, not what the device's clock said.
- Port 514 needs a right that `install.sh --service` gives the service. Without it the tab says so.

## Directory

`/directory` (or *Directory* in the menu) is a page of its own with telephone directories, shown as
the sheet they print on. Keep as many as you like, for example one for the house and one for a show.

- **Edit** changes everything on the sheet itself. Enter in a number's line starts the next one.
- **Find numbers** lists what the routers and the phone system answer and the directory lacks: ring
  groups, menus, test numbers, recordings, modem banks, then single phone lines. **Add** copies one in.
- **Add table numbers** prints every table's number from a show map. It follows the map.
- A number that no router and no phone system has is marked while you edit. Numbers behind a dial
  pattern (another PBX, the outside) are marked too, because nobody here can check them.
- **Print** uses the browser's print window; pick columns and print size while editing.
- The phones' own *Show Directory* button uses another list, on the Phones tab.

## Show map

`/map` (or *Show Map* in the menu) is a page of its own for a big screen: the floor plan to scale,
every table lit in the colours of the dashboard's phone tiles. Left alone for a few seconds, only
the map stays. Click a table for its number, router port and phone.

- A table's number is its pod's first digits plus the table number: IBM table 7 is 4207. The
  first digits come from the routers' descriptions (`IBM Table 1` on 4201), else from the first
  two letters on a phone's keypad. Both can be changed, and any table can get a number of its own.
- A dashed table has a number that no router knows. A faint one belongs to a router that isn't answering.
- *Edit* has 8' and 6' tables, walls, text and pods. Tables snap to each other; double-click picks
  a whole pod to move, turn or copy. Everything can be undone until you leave the editor.
- *Import DXF* reads a floor plan from a CAD program. Tables have to be closed rectangles with
  their number inside, and the pod's name in the middle of its tables. If the file has several
  plans, you choose one.
- *Wiring* (W) shows how it's built: the rack, RJ21 cables, distribution blocks, the red and blue
  cables and the NIDs. Every table shows its block and line (V1-5), and a click on a NID lists its
  phones, jumpers and router ports. In the editor the same button adds the tools for it. It says
  so when a plan can't be built: a table without a NID, two tables on one line, a bonded NID with
  two cables, and how many lines the routers already have on the port that's drawn.
- *Chart* prints it: jumpers and labels for every NID, the cable list, and what's on each line of
  the blocks. In the editor, *Cables (ft)* takes the lengths you own; the map then picks one for
  every cable and tells when none is long enough (the drawn way plus 3 feet).
- There can be several maps. The routers are asked only while somebody has a map open.

## RADIUS

A small RADIUS server is built in, so one list of people opens the dial-in modems and the
routers and switches. Switch it on in the **RADIUS** tab (admins only). It listens on UDP
1812/1813 and, for old gear, 1645/1646.

- **People** — *dial in* (gets a PPP session on the Total Control), *manage* (full rights on
  routers and switches) or *look at* them (privilege level 1). One kind never works for the
  other. Leave the password empty to have one made up, and give show helpers an end date.
  Dial-in passwords can be read again, because CHAP needs them readable; the others are
  stored as hashes and shown once.
- **Set up** a Total Control: points its HiPer ARC here for sign-ins and call records. Its own
  user list keeps working.
- **Set up** a router or switch: shows the commands first, then applies them, tries a new
  sign-in and puts the old way back if that fails. The app's own user on the device stays as
  the way in when this server is down, and the console keeps asking (or not asking) as before.
  Press *Save to NVRAM* afterwards.
- **Calls** and **Sign-ins** show who was on, how long, how much, and why somebody was refused.

The gear needs to reach this machine over the network: with the server down nobody on the
list can sign in, only the devices' own users.

## Home and show server

Two copies of the app, one that stays home and one that travels with the show. Set it up under
the initials, **Home and show server**: the home server first (it makes a key), then the show
server with home's address and that key.

- While the show server reaches the home server it is on **standby**: every 20 seconds it takes
  over home's devices, circuits, maps, directories, accounts, RADIUS logins and audio files. It
  doesn't poll or back up the gear. Its RADIUS and log servers run all the time, as the second
  ones for your gear.
- Without an answer for two minutes it is **in charge**, by itself.
- Back home, whatever was changed on it is listed on the home server. Take or throw away each
  change; then both are the same again. Changes on both sides to different things don't clash.
- Each server keeps its own phone system, logs, billing, backups and traffic history. The network
  map, line marks and the last call audit always come from home.
- Both need the same version of the app. What they say to each other is encrypted with the key.

## Phone System

With Asterisk on the same server, **Phone System** appears in the device list at the top. It holds
SIP phones and test numbers, and reaches each router over one SIP connection.

- **Lines** — add one number or a whole range (`5910-5919`); every phone gets its own password,
  which can be read again to type into the phone. The echo test, the test tone and the one that
  says hello are lines too. The column *From the routers* shows whether a call from there gets
  here; **Update** shows the dial peers a router still needs, then sends and saves them.
- **Time and temperature** — a kind of line, like the one the bank had. A voice greets the caller,
  says the time, beeps when it is exactly that, and gives the temperature; twice, then it hangs up.
  Or the short one: your opening words, the time and the temperature, once.
  Type a US airport's code (`KJFK`) for the temperature and the time zone; change it when the gear
  travels. The reading comes from the National Weather Service every ten minutes; if the last one is
  over two hours old, callers hear only the time. **Hear it** plays the opening words, voice, pitch
  and speed you picked; after a change the server needs a few minutes to record its clips, and until
  then callers hear the old ones.
  **My recordings** puts your own voice on it. The page lists the 40 or so pieces to say ("forty",
  "two", "A.M."); the server joins them. Read the list in one go with a second of quiet between the
  pieces, or upload a file for each. Whatever is missing, the computer's voice says.
- **Groups & Menus** — a ring group is one number that rings several phones, all at once or in
  turn, here or behind a router. A menu plays a greeting and sends the caller on by the key they
  press, or lets them dial an extension. A greeting is typed (the server speaks it), spoken into
  any phone after **Ring it**, or taken from a sound file.
- **Voicemail** — mailboxes with a PIN. Lines, groups and menus can end in one. Listen and delete
  here, or from a phone through a line of the kind *listen to voicemail*; a phone with the
  mailbox's number shows its message lamp.
- **Dial Patterns** — where a phone's call goes when the number isn't a line here, written the
  Cisco way (`1...`, `[2-4]...`, `7T`), with digits to drop or put in front. One pattern covers
  all analog lines of a router. **Where does it go?** asks Asterisk itself.
- **Routers** and **networks** decide who may connect; everyone else is refused. If a router
  filters SIP with an access list, let this server in there.

Each change is loaded at once and checked. If Asterisk doesn't take it, the old setup goes back.
A call that came from a router is never passed on to a router by a dial pattern, so nothing can go
round in circles. A caller in a menu can only dial numbers of up to six digits, so nobody can
call out at your expense; a key can still lead anywhere you choose.

To install it, on a machine with podman and internet: `deploy/asterisk/build.sh`. Then on the
server: `sudo deploy/asterisk/install.sh asterisk-22.x-debian13.tar.gz voice.tar.gz`. The second
file holds the voices for typed greetings and the time line (`deploy/asterisk/voice.sh` fetches them)
and can be left out.

## Call audit

The **Call Audit** tab answers "can everything call everything?". It reads every router,
then follows a call from each phone to each number the way IOS would: which dial peer
matches, which digits go out, what the router at the far end does with them. It places no
calls and changes nothing on its own.

1. **Read the routers and check** once, so their T1 ports are known.
2. Under *Phone systems this app doesn't manage*, add the show phone company (tick the
   directory box to use the show directory's numbers) and any other PBX. A system with no
   circuit to any router isn't checked.
3. Under *Circuits*, press **Find where the T1s go**. It listens for about a minute to the
   keepalives on every T1 that's up and works out which two ports share a cable. Add the
   T1s that are down, or that lead to gear this app doesn't read, by hand. SIP peers
   between your routers are found by address.
4. Check again. The table shows who can reach whom; each problem below it
   opens to show where the call died.

It finds missing routes, stripped digits, calls that get a second dial tone (no
`direct-inward-dial`), patterns that cut dialing short, loops, blocked ranges, duplicate
numbers and T1s that are down.

*Suggested fixes* lists the commands per router that would make the failing calls work. The
audit is repeated with all of them in place to show what they'd fix, and *Read this first*
says which calls they'd take over from an existing dial peer. **Send to** backs up that
router's config, then sends it those lines; nothing is sent if the config changed since the
audit. Save to NVRAM once the calls work.

To plan a new number, type it, pick its router and press **Check this number**.

A router that doesn't answer is audited from its last backup. SIP registration
passwords, codecs and busy channels aren't checked, so make a few real calls too.

### Circuit IDs

`101/T1/BELL/INTL` = circuit 101, a T1 between BELL and INTL. The number is the identity:
1xx T1, 2xx SIP, 3xx Ethernet, 4xx other, and a deleted number isn't given out again. The
codes are set under *Names for the ends*; renaming one rewrites every ID. What rides on a T1
shares its number (`101/PRI/BELL/INTL`, `101/PPP/BELL/INTL`). Ports aren't part of the ID, so
moving a cable doesn't change it.

*Label the T1s on the routers* writes the ID and the far end on every T1 and the serial ports
behind it, with your own text kept after a bar:
`101/T1/BELL/INTL to 2911 T1 0/2/0 | road case`. For an outside system, type what it's plugged
into in the port box (`slot 13`). A T1 on no circuit with nothing up on it becomes
`spare, no cable`, unless it has a description. The descriptions are shown first and sent only
when you press the button for that router; tick *dial peers too* to put the ID on those as
well. Press it again after moving a cable. Two routers with the same number on a T1 are then linked by
themselves.

## Billing notes

The router only keeps a limited call-history table. For a long show day either
enable auto-poll (Billing tab) so records are swept into SQLite before they age
out, or enlarge the table on the router:

```
dial-control-mib max-size 500
dial-control-mib retain-timer 2880
```

Caller/callee are derived from call-leg `CallOrigin`/`PeerAddress`; every raw
leg is kept in the database (`raw` JSON column) if you ever need to re-derive.

## Layout

```
app.py               Flask app + REST API + device hub + CDR auto-poller
router/transport.py  serial + minimal telnet byte transports
router/session.py    IOS session: login/enable/prompt sync, exec + config mode
router/parser.py     running-config -> structured model
router/generate.py   desired state -> IOS command diffs (T1, ethernet, dial peers)
router/switch.py     Catalyst port/PoE/VLAN parsing + port config generation
router/callaudit.py  follows calls across routers on paper (Call Audit tab)
router/circuits.py   circuit IDs, and the router descriptions that carry them
router/totalcontrol.py  Total Control: HiPer ARC over telnet, NMC over SNMP
router/pbx.py          the phone system: data/pbx.json -> Asterisk's files, loaded and checked
router/ownvoice.py     your own recordings for that line, pieces joined into clips
router/timetemp.py     the time and temperature line: weather, voice clips, dial plan
router/syslog.py       the log server; messages in data/syslog.sqlite
router/phonebook.py    telephone directories in data/phonebook.json (page: static/directory.*)
router/showmap.py      show maps in data/showmap.json, reads DXF drawings (page: static/showmap.*)
router/radius.py       the RADIUS server; users in data/radius.json, records in data/radius.sqlite
router/aaa.py          moves a router's or switch's sign-in to it, with a way back
router/logins.py       one local login on every device, proven before the old ones go
router/hide.py         takes the passwords out of commands shown on the pages
router/tcsettings.py   Total Control: every setting; the cards' come from tc_settings.json
router/cabling.py    which T1 is plugged into which, from keepalive timing
router/cdr.py        call-history parsing + SQLite billing store
router/netmap.py     CDP/LLDP + configs -> map
router/traffic.py    interface counters -> rates and alerts
router/snmp.py       SNMP v2c client; history.py keeps what it reads
router/backup.py     config versions and diffs
router/auth.py       sign-in cookie and failed-attempt limits
static/              single-page GUI (vanilla JS, no build step)
tests/               run against a fake Cisco network, no hardware needed
```

## Tests

```sh
.venv/bin/python tests/test_app.py       # also test_backend, test_backup, test_snmp, test_ssh_diag,
                                         # test_callaudit, test_hangup, test_tc, test_confdiff
node tests/test_layout.js
node tests/test_wiring.js
node tests/test_mapmerge.js
```

They use a temporary folder instead of your `config.json` and `data/`, and talk only to
the fake devices in `tests/fake_ios.py`. That file also runs by itself, to click around
in the app without gear:

```sh
.venv/bin/python tests/fake_ios.py 27201 --snmp ro    # prints the devices for config.json
```

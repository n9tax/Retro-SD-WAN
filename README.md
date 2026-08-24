# Retro SD-WAN

A self-hosted web GUI for reconfiguring Cisco IOS gear at retro-telephony
shows — built around a Cisco 2851 voice router (`n9taxbell`) and a Catalyst
3850 48-PoE switch, but generic to IOS/IOS-XE devices. Manages **multiple
devices** (pick one in the header selector), each over its own **serial
console** or **telnet vty**, and serves a browser UI for the common
show-floor jobs:

- **T1 / PRI provisioning** — set framing/linecode/clock/cablelength and carve the
  24 timeslots into any mix of:
  - an ISDN **PRI** (full or fractional; D-channel on slot 24, optional
    `isdn protocol-emulate network` so the router plays central office),
  - **DS0 voice groups** (CAS: E&M wink/immediate/delay, FXS/FXO loop & ground start, FGD),
  - **data channel-groups** (Serial x:N interfaces with PPP or HDLC and an IP address).
  The GUI validates overlaps/group-number collisions, previews the exact IOS
  commands, and applies them only when you say so.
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
- **Bulk numbering** (Voice Ports tab) — select any set of analog ports and assign a
  consecutive number range in one apply.
- **Security** — per-device audit cards plus one-click fixes: enable secret / vty /
  console / local-user passwords, SSHv2 enablement (key generation, vty transport),
  management ACL on the vtys, password-encryption, http-server off, MOTD banner.
  The app itself can serve HTTPS (self-signed) and take a UI password; it can also
  connect to devices over SSH (paramiko) once you flip a device's transport.
- **Voice ports** — see every FXS/FXO/PRI port and which dial peers point at it.
- **Simulated billing** — pull `show call history voice` over serial or a TCP/IP
  (telnet) connection, dedupe legs into calls in a local SQLite store, rate them
  ($/min, 60-s rounding), export CSV. Optional auto-poll keeps collecting while
  the show runs.
- **Exec console** — run arbitrary show/debug/csim commands from the browser
  (`reload`/`erase` are blocked).
- **Raw config** — view and download a backup of the running-config.
- **Save to NVRAM** button = `write memory`. Nothing is saved to startup-config
  until you press it.

## Running

```sh
./run.sh
```

Then open http://localhost:8080 (binds 0.0.0.0 so any machine on the show LAN
can reach it — set a UI password on the Security tab, or keep it on a trusted
network). First run creates `.venv/` and installs the requirements. Settings
live in `config.json` (copy `config.example.json` and edit); collected call
records live in `data/cdr.sqlite`.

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
5. Set a UI password (Security tab) — the whole show LAN can reach this app.
6. `write memory` on the devices once everything checks out (💾 button).

## Devices & transports

Devices are configured on the **Devices** tab (stored in `config.json`): name,
role (router/switch), and per-device transport —

- **serial**: a console cable (`/dev/ttyS0`, `/dev/ttyUSB0`, ...). Your user must
  be in the `uucp` (or `dialout`) group.
- **telnet**: any vty-reachable IP. Use serial to bootstrap a device, then give
  it a management IP and switch to telnet for speed.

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
router/cdr.py        call-history parsing + SQLite billing store
static/              single-page GUI (vanilla JS, no build step)
```

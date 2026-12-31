# Retro SD-WAN (né Cisco Network Manager) — project notes for Claude

Web GUI managing retro-telephony Cisco gear for computer shows (VCF Midwest,
show number block 3200-3299). Owner: Joseph (N9TAX). Flask + vanilla JS SPA,
no build step, Python venv in `.venv/`.

## Run / restart
- Start: `.venv/bin/python app.py` (port 8080, binds 0.0.0.0)
- Restart: `fuser -k 8080/tcp` then start again (NEVER pgrep-kill — it can
  match your own shell). Check JS with `node --check static/app.js`.
- Deps: flask, pyserial (system OpenSSH is the ssh transport). See README for
  Pi deploy + systemd unit in `deploy/`.
- Server install: `./deploy.sh user@host` = offline bundle (own Python) into
  `/opt/retro-sdwan`, service + account `retro-sdwan`. Updates keep
  config.json, data/, media/*.au.
- Tests: `.venv/bin/python tests/test_*.py` one at a time, `node
  tests/test_layout.js`. ALWAYS through `tests/sandbox.py` (sets
  `RETRO_SDWAN_HOME` to a temp folder before `import app`): importing app
  with the real config.json reaches real routers and the real billing DB.
  Background pollers start only under `__main__`.

## Files that do NOT travel via git (copy by hand to a new machine)
Each machine needs its OWN clone and its OWN `.venv` — never share the
project folder live between machines (venv paths/arch break both ways,
and shared sqlite over a synced folder risks corruption).
- `config.json` — devices, passwords, dial plan, SIP trunk creds (Telnyx)
- `data/directory.json` — 266-entry show phone directory
- `data/cdr.sqlite` — billing DB (deliberately fresh on a new machine)
- `data/showmap.json` — the show maps (drawn or imported in /map)
- `data/phonebook.json` — the directories to print (/directory); not directory.json, that's the phones' list
- `media/*.au` — IVR audio (already on router flash; only needed to re-push)

## Hardware / network
- "n9taxbell" 2851, IOS 15.0(1)M, CME 7.1 — show router. LAN Gig0/1
  172.24.9.1/24. T1 0/3/0: ts1-17 PPP data (Serial0/3/0:1, unnumbered) +
  pri-group 18-24 user side. Subif Gig0/1.666 `ip address dhcp` = internet
  via PoE hotspot on switch VLAN 666. Analog: 30 voice ports = EVM-HD slot 2
  (8 FXS/DID + EM-HDA-8FXS at 2/0/0-15, EM-HDA-6FXO at 2/0/16-21, unused)
  + 2x VIC3-4FXS in slot 0; extensions 3200-3221. The FXO card's last two
  jack positions are the power-failover relay (2/0/23 PSTN / 2/0/25 phone),
  not real ports. DSPs: PVDM2-64 + 2x PVDM2-16 = 6 DSPs / 96 channels.
- "ISP-SW-01" 3850 switch 172.24.9.2 (ssh admin).
- "2911.in-tel.net" — provider simulator: network-side PRI, DNS at
  172.24.255.4, NAT; at the real show the telco provides this end.
- Phones: SPA504G = 3230 (CME SIP), Polycom VVX600 = 3231. UDM at 10.1.2.1
  is the home SIP system (bench only; extensions 9000s/1000s).
- Access digit **7** for outside line. App URL gets baked into phone
  provisioning files — run "push files" on the Phones tab after moving the
  app to a new host (`_app_url()` handles IP/port; IOS http client omits
  the port unless appended).

## Front end + monitoring (ported from Pseudo-SD-WAN, Dec 2026)
- Scripts load app -> map -> traffic -> backups -> boot; `TAB_LOADERS` and
  start-up are in boot.js. Colours only through the CSS variables in
  style.css: three themes (`data-theme` dark/light/borland).
- Unlike Pseudo, device logins ARE stored (billing polls unattended). They
  go to the browser as dots (`_SECRET_MASK`); saving dots keeps the stored value.
- Sign-in: accounts in `data/users.json` (router/users.py, scrypt hashes; no
  file = no sign-in, damaged file = nobody gets in). Cookie `retro_sdwan`,
  signed with `data/secret_key`, carries name + a mark of the hash. Page is
  static/account.js behind the avatar button. `must_change` users can only
  reach `_CHANGE_PATHS`. `/api/prov/`, `/api/media/`, `/api/xml/` stay open.
- `app_host` in config.json = address baked into phone files; blank = the
  address the browser used.
- Map is stored in `data/netmap.json`; only Discover asks devices.
- Traffic: SNMP v2c when a device has a community (history in
  `data/history.sqlite`), else `show interfaces` while someone's looking.
- Role `tc` isn't IOS: skipped by traffic and backups (`ios_devices()`).

## App-owned router objects (regenerated, don't hand-edit)
- Dial peers 899-999 are wiped+rebuilt by the dial plan EXCEPT 920-922:
  899 inbound T1 DID, 900/902/903 outside via T1 (pref 1 when SIP trunk on),
  901 unknown 4-digit -> trunk ([0-68-9]... excludes access digit),
  910/911 SIP trunk outbound (pref 0), 920-922 inbound ring group,
  950-999 blocked ranges. IVR peers 1500-1549.
- Translation: rule 990/DP-STRIP-ACCESS (strip access digit for trunk),
  rule 991/DP-INBOUND-DID (inbound DID -> ring target).
- voice hunt-group 20 parallel, pilot 5999 = inbound outside-call blast
  group; membership is parsed from the router (no app-side storage).
- Static routes `name SIPTRUNK` = provider subnets + resolved signaling
  IP out the internet interface (next hop resolved from `show dhcp lease`).

## What's plugged into the phone lines (`router/linetest.py`, dashboard grid)
- `Marks` = `data/lines.json`. Evidence is "used" (LineWatcher, `monitoring.lines_sec`, all
  routers) or "heard" (a test). An empty test clears a mark only if the line had been heard
  before; a line known from use alone stays marked, because the test can't hear modems.
- `check_line` tries IOS's own `test voice port 2/N phone-detection` first (IAD2430, 12.4(24)T and
  15.1(4)M; not 12.4(15)T7). The port must be up and idle; the `line-test phone-detection` form
  wants it shut, so don't use that one. 0.5 s for a phone, 11 s for an empty line, and the
  session is busy meanwhile. Only where IOS refuses it does the battery test run.
- Battery test: register write 0 to the line state, two voltage reads, write 2, look that it's back.
  Never write to a chip that isn't in `CHIPS`, or to a line whose state isn't 0x22. Readings only
  come out in `show logging`, which IOS rate-limits, so a lost one means try again. They are
  taken at once but logged up to 2 s late: wait for them, don't trust log order in time.
  The two readings must be taken within 0.13 and 0.29 s, else the line is "unsure": that's why
  `_exec_raw` doesn't wait for telnet noise before a command.
  A router without a log buffer (`logging buffered`) can't be tested; the page says so.
- IOS can't tell a modem call from speech: no DSP on an FXS-to-T1 call, `InfoType=speech`.
  2911 15.0(1)M4 keeps no call history for those calls either.
- `command ?` through `/api/command` also submits the command if it is complete.

## Call audit (`router/callaudit.py`, Call Audit tab)
- Pure model, no I/O: `Node` (one config + live state) -> `Network` (T1 links
  and outside systems from config.json `call_audit`) -> `report()`. app.py
  reads the routers; a silent one falls back to its last backup.
- Matching rules were checked against the 2911 (15.0(1)M4) with `show dialplan
  number`, 43 numbers: patterns match a PREFIX of the number (so 411 also takes
  4110 en bloc, write `411$`), most literal digits win, then preference, then
  random; a peer whose T1 is down isn't considered.
- Every call is run twice: as configured, then with live state. "down" = the
  config is right but a T1 or phone isn't up.
- Circuit IDs (`router/circuits.py`): `call_audit.circuits` is the only record of
  what a T1 is plugged into; the audit's links are derived from it. The number
  is the identity, codes are display only. Labels go in front of an existing
  description (T1s and their serials: `ID to FAR PORT | own text`, rewritten when
  the cable moves; T1s on no circuit: `spare, no cable`) and skip dial peers 899-999 (the dial plan rewrites those).
- Judged on today's live state first; a peer that works only because a T1 is
  down is reported as `asleep`. A tie between equal patterns is random on IOS
  too, so it's a warning (`random`), fixed with `preference`.
- Suggestions: new peers use tags 800-898, but existing peers can be edited too
  (preference, `incoming called-number`). `POST /api/callaudit/apply` sends only
  what the saved audit suggested, after re-reading the router and a backup.
- `router/cabling.py`: both ends of a PRI hear each other's keepalives, so "Last
  input" times and packet counters pair the ports. Read-only.
- Unsure: how IOS ranks `[..]` against `.`, and translation profile + digit
  strip on the same POTS peer.

## Home and show server (`router/twin.py`, badge next to the avatar)
- Role, partner and key in `data/twin.json`; the show server polls (`EVERY` 20 s), home only answers.
  `_twin.quiet()` = standby: every loop that asks gear by itself has to check it.
- Three-way: `data/twin-base.json` = what home had last. Own changes = diff(base, mine), put on top of
  home's version, offered to home per record (`items`), kept there in `twin-waiting.json`.
- A new file of settings goes into `_twin_docs()` (or it won't travel); found-by-looking data is `oneway`.
  `IGNORE` = bookkeeping fields. The phone system (`pbx.json`) is each server's own on purpose.
- Deploy to both servers: they need the same version.

## SIP trunk (Telnyx) — the proven recipe, all generated by the app
`voice rtp send-recv` (REQUIRED for audio), sip-ua: authentication +
credentials + `nat symmetric role active` + `registrar dns:... expires 60`
(short = NAT keepalive), `clid network-number <DID>` on outbound peers
(Telnyx 403s unowned caller IDs), `no sip-register` on every POTS peer and
`no-reg` on voice register dns (34 spurious REGISTERs/min tripped Telnyx
rate limiting). The outbound caller ID doubles as the inbound DID match.

## IOS gotchas learned the hard way
- IOS silently IGNORES a second plain `registrar` — `no registrar` first
  (takes no target args, only an index).
- `ip route <net> <mask> <iface> dhcp` is invalid — resolve the gateway.
- `session protocol sipv2` must precede `session target sip-server`.
- `ip address dhcp` takes no mask. `no sip-register` exists on 15.0 pots
  peers; single-entry `voice hunt-group list` is silently dropped (need 2+,
  the app translates DID straight to a lone member instead).
- SIP-phone <-> trunk needs `allow-connections sip to sip` (already on).
- csim on 15.0 tears down its own calls (cause 47) — red herring; it also
  ignores preference and can take the T1 fallback.
- Router output uses \r\n — strip \r before regexing `show run`.
- tftp-server: one entry per flash file, slash-prefixed aliases never match.
- SPA5xx: no XML attributes in flat profile, no option 150 (SPCP bait),
  resync via http://IP/admin/resync. VVX: local dir wins until
  "Reset Local Configuration" (admin 456).
- Polycom VVX and SoundPoint IP (550/650/33x) share one `<mac>-reg.cfg`
  shape, so keep UCS-5-only params (`up.`, `lcl.`, `feature.`) OUT of it
  — SoundPoint firmware stops at UC Software 4.0.x and silently ignores
  them. `APP_FILE_PATH` in the master config is empty on purpose (no
  firmware hosted here, and the two families need different images).
  `dialplan.digitmap` is what makes a 4-digit extension dial on the last
  digit; the trailing `x.T` catch-all keeps
  `dialplan.impossibleMatchHandling` out of the picture.
- Cisco 88xx/78xx: CME 7.1 predates them (no `type 8841`, `create
  profile` won't write them a cnf.xml), so it's a plain MAC-identified
  `voice register pool` and the app hand-builds the CUCM device config —
  `SEP<MACUPPER>.cnf.xml` on flash + shared `dialplan88.xml`.
  `<dialTemplate>` goes at device level, AFTER `</sipProfile>`; `proxy`
  is the literal keyword USECALLMANAGER; transportLayerProtocol 1=TCP
  3=TLS 4=UDP; versionStamp is a content hash so a re-push doesn't reboot
  the phone. Schema reference: usecallmanager.nz. Ex-CUCM units ignore
  everything until factory reset (locked ITL); the TFTP misses for
  `.sgn`/CTL/ITL names are normal.
- Cisco 79xx: the one family CME 7.1 knows natively, but only on SCCP
  (`ephone` + `type 7960` + `create cnf-files` — CME writes the phone's
  config in system:/its/, the app generates NOTHING for those MACs, and
  never a `flash:SEP<mac>.cnf.xml` that would shadow it). On SIP instead:
  79x1 and later share the 88xx cnf.xml path; 7940/7960 take the older
  `SIPDefault.cnf` + `SIP<MACUPPER>.cnf` (lowercase `.cnf`) key:value
  pair, where `proxy_register: 1` is what makes them register at all. No
  firmware hosting here, so an SCCP phone can't be converted to SIP.
- TWO dial-rule dialects, deliberately in different files: 78xx/88xx/79x1
  want `dialplan88.xml` (root `<dialTemplate>`, TEMPLATE uppercase,
  attributes lowercase); 7940/7960 ask for `dialplan.xml` on their own
  (root `<DIALTEMPLATE>`, `MATCH`/`Timeout` capitalised). Feeding either
  family the other dialect silently loses the dial rules.
- Phone family per MAC has nowhere to live on the router, so it's
  `phones.models` in config.json ("auto" = write every Cisco spelling).
  `phones.firmware_load` is a string or a per-model dict — an empty one
  means "leave the phone's load alone" (naming a load that isn't on flash
  = upgrade loop; same trap as `image_version` on a 7960). Option 150 is
  an opt-in toggle (88xx/79xx want it, factory-fresh SPA5xx dies on it) —
  otherwise set TFTP Server 1 on the phone by hand.
- Session layer: hostname-anchored prompts, Ctrl-U kill-line prefix,
  auto-answers [confirm]/[yes/no], skips async syslog lines. SSH is system
  OpenSSH on a 100x500 pty with legacy kex/hostkey algos for old IOS;
  never use subprocess preexec_fn (deadlocked Flask once).

## XML phone services (`router/xmlapps.py`, `/api/xml/*`)
- Apps behind the phones' own Services/Directories buttons: directory,
  name search, live extension states, recent calls, optional idle screen.
  Cisco only — Polycom doesn't speak CiscoIPPhone XML.
- Only the four universal objects (Menu/Text/Directory/Input). NO
  CiscoIPPhoneExecute and NO custom SoftKeyItems: the 7940/7960 SIP loads
  don't implement either, and Directory objects already give Dial/EditDial
  for free. A CiscoIPPhoneDirectory holds max 32 entries — the phone
  silently drops the rest, hence paging at 30.
- `/api/xml/` is auth-exempt like `/api/prov/` (a phone has nowhere to
  type a password). Every route is wrapped so failures return a readable
  CiscoIPPhoneText with HTTP 200 — a non-object response or an error code
  shows up on the handset as a bare "XML Error".
- URLs come from `phones.xml_service_urls()` so the file-based families
  and the CME url commands can't drift. SIP phones carry them in their own
  config (push files + power-cycle after a change); SCCP phones get them
  from `telephony-service` → `url services|directories|messages|
  information|idle` (Apply button), which is also why `url directories`
  displaces CME's built-in local directory.
- The extensions app runs 2-3 show commands, not the dashboard's full
  sweep — a phone poking at it must not tie up the console.

## Conventions
- User prefers app features over hand-fixing the router ("fix the program
  so it does what I need"). Config changes are running-config only — remind
  about `write memory` after milestones. Clear billing DB before the show.
- Offline tests live in `tests/`; new show commands go into
  `tests/fake_ios.py`. Test IOS syntax on the real router before baking
  commands into generators.

## Remote packet capture (ERSPAN) — router/capture.py, Capture tab
- Mirror any port/VLAN on a Catalyst to this PC over the routed network,
  no cable moves. App owns `monitor session 66`, rebuilt per run, torn
  down automatically on stop/timeout.
- ORDER IS LOAD-BEARING: `no shutdown` must come AFTER the destination
  block. Before it, IOS-XE accepts every line, says "Admin Enabled", then
  silently discards the session.
- ERSPAN builds a GRE tunnel, so the switch NEEDS `ip routing`. A pure-L2
  switch (`ip default-gateway`) sends for ~9s then the tunnel drops —
  visible only as `%LINEPROTO-5-UPDOWN: Interface Tunnel1 ... down`.
  ISP-SW-01 now has `ip routing` + `ip route 0.0.0.0 0.0.0.0 172.24.9.1`
  (BOTH are required: enabling routing makes IOS ignore ip
  default-gateway, which cost us management access until the static
  default was added at the console).
- Local capture needs CAP_NET_RAW on tcpdump:
  `sudo setcap cap_net_raw,cap_net_admin+eip $(command -v tcpdump)`.
  tshark can't capture here (dumpcap is root:wireshark 750) but decodes
  fine, so tcpdump owns the wire and tshark decodes the pcap.
- tshark block-buffers a pipe regardless of -l/stdbuf/pty; the live view
  re-reads the growing pcap in 1s passes instead of streaming.

## Session hygiene (learned by locking ourselves out)
- The ssh client runs with start_new_session=True, so killing app.py does
  NOT kill it — the child survives holding a router vty. The 2851 has 5
  vtys; after enough restarts SSH stops answering entirely (port 22
  silently drops SYNs while port 23 still RSTs — that asymmetry is the
  tell). app.py now hangs up every session via atexit + SIGTERM/SIGINT
  handlers (hub.close_all()).
- Sessions end with `logout` (RouterSession._log_out), and the units use
  `KillMode=mixed` so systemd doesn't kill ssh before the app has said it.
  After a failed connect, pages wait RETRY_AFTER (15 s, doubling to 5 min
  while there is no answer); buttons call `retry_now()`. On stop, sessions
  are `closed`: no request can log in again. So don't log out by hand before
  a restart.
- The 2911 takes SSH on vty 0-4 only. Port 22 silent + 23 answering: check
  `show tcp brief` and the `Uses` column of `show line vty 0 4` before
  blaming full lines. Probing port 22 uses a line for 2 minutes each.
  When connects to 22 time out but ping works, look for a firewall first:
  UniFi's intrusion prevention blocks a host that logs in over SSH often
  (system log: "Threat Detected and Blocked"), a few minutes at a time, and
  more tries keep it going. Only then suspect 15.0(1)M4's SSH listener,
  wedged by a dead session. From another way in: `clear line`
  the stale one, `clear tcp tcb` its connection, then `transport input none`
  and `transport input ssh` on vty 0-4 restarts the listener, no reboot.
- NEVER install a SIGHUP handler unconditionally: nohup sets SIGHUP to
  SIG_IGN, and overriding it makes the app die when its launching shell
  exits. Skip any signal already set to SIG_IGN.
- Router vtys were `exec-timeout 0 0` (never expire) — now 30 minutes on
  n9taxbell so a leaked session self-heals.
- Recovery when SSH is locked out: console. /dev/ttyS0 and /dev/ttyUSB0
  both exist and the cables move around — ttyS0 was the VAX (GOZER, VMS)
  at one point. Identify by reading, then `clear line <n>` the stale
  vtys. The 3850's ssh client CANNOT reach the 2851 (no cipher overlap:
  3850 offers CTR only, 2851 CBC only), so it is not a way in.

## USR/3Com Total Control (role "tc") — router/totalcontrol.py
- Joseph's chassis: HiPer ARC (gateway) + HiPer DSP (T1/PRI span + 24
  modems on one card) + NMC in slot 17, reached over Ethernet. Docs and
  firmware live in /run/media/josephk/Cloud/Retro-Computing/USR_3Com_Total_Control
  (Netserver_firmware/ is NETServer-PRI code — NOT this chassis).
- Two planes: HiPer ARC telnet CLI (`HiPer>>`, user `adm` no password
  by default, QuickSetup suggests `administrator`) owns PPP users, IP
  pools, `list connections`. The NMC is the ONLY SNMP agent for the DSP
  and spans (SNMPv1, net-snmp CLI, enterprise 1.3.6.1.4.1.429). Modem
  rows are indexed by entity = 1000*slot + channel; timeslots by
  (span entity, ts). Enum tables in tc_mibdata.py are GENERATED from the
  NMC 8.7.3 MIBs — regenerate, don't hand-edit.
- ARC quirks the session handles: silent on success, `ERROR - ...` on
  failure; pager `-- More --` is wiped with spaces so answer each one
  ONCE (a second ESC corrupts the next command); never send a CR into a
  fresh telnet Login: (it becomes an empty username); ALWAYS `logout` —
  the ARC can't clear an abandoned telnet session without a reboot.
- Unlike RouterSession, ArcSession DECLINES confirmations: `delete
  configuration` wipes the card behind an undocumented prompt. Blocked
  outright: delete configuration/file, reboot, reset, kill, format.
- NMC command tables need Function + Force in ONE SET PDU.
- Settings tab (router/tcsettings.py): the cards' settings come from
  router/tc_settings.json, GENERATED by tools/make_tc_settings.py from the
  data files of 3Com's TCM 6.0.86 — regenerate, don't hand-edit. Its "index"
  says how an OID is numbered: 1 entity, 4 entity.template, 5 slot, 0 nothing
  (the .0 is already there). SNMPv1 refuses a whole GET over one unknown
  object, so refused ones are halved. The ARC's are the ARC_PAGES table: the
  `set` command, and the label of the `show` line that has its value.
- The entity walk (what cards are there) takes ~12 s, so it is remembered;
  the tab's refresh button asks again.
- Switch type, signal mode and idle byte need save T1 + a card restart. After
  that it takes ~100 s until the D channel is up; the restart command itself
  answers at once, before the card goes down.
- The ARC also reports errors as "CLI - Invalid Argument".
- Checked against the real chassis (ARC V5.3.3, HiPer NMC, three 24-ch
  HiPer DSPs): every read, add/disable/delete user, add/delete pool,
  disconnect, hangup, modem reset and timeslot busy-out, on live calls.
  tests/test_tc.py holds the real output formats with made-up names.
- `list users` status: ACTIVE = signed in now, INACTIVE = fine but not
  signed in, DISABLE = can't sign in. "(D)" marks a default. Fields are
  cut at the heading's column positions; cells can be empty.
- The NMC is slow and serial: ~0.1 s per modem or timeslot, parallel
  requests don't help, 12 varbinds per PDU is fine and 16 is tooBig.
  Walking one column over 72 modems takes minutes, so ModemWatch reads
  in the background, one GET per modem, only while somebody looks.
- The NMC agrees to a SET before the card has acted. The outcome is in
  the result column (command column + 3) and a code after it; `_command`
  waits for it. Never report success from the SET alone. saveToNvram takes
  40-60 s and the NMC doesn't answer at all for parts of that.
- Timeslot status 1 "other" is what a first read gives before the NMC has
  asked the card; read again before believing it.
- Busy-out: a span set to 5ESS goes out (27) at once and the next call
  takes another timeslot. One set to NI-2 (usrds1CfgPriSwitchType 6)
  goes out exactly 120 s later, as if waiting for the far end to
  acknowledge; "in service" sent meanwhile reports success and the
  timeslot still goes out afterwards.

## Phone System (role "pbx") — router/pbx.py, static/pbx.js, deploy/asterisk
- Asterisk 22 on the same machine under `/opt/asterisk` (own build: Debian 13 has no package).
  A virtual device like UniFi, shown when `/opt/asterisk/etc/asterisk/app` exists.
- `data/pbx.json` is the record (phone passwords readable, mode 600). `render()` writes
  `app/pjsip.conf` and `app/extensions.conf`; `change()` loads them, compares the endpoints and
  the dial plan Asterisk really has, and puts the old files back when they differ.
- The app talks to it through `asterisk -rx`; its account is in group `asterisk` for that socket.
- Everything typed is checked in `clean()`: `;`, `[` and `${` mean something in those files. Dial
  uses `FILTER()` because a `T` pattern lets any character through.
- Contexts: `pbx-phones` = lines + patterns, `trunk-<id>` = lines only (no loops between routers).
- `router/callflow.py`: groups, menus, mailboxes; "goes to" is a number, `vm:<box>`, `hangup`, `again`.
  `dest()` refuses what isn't there, so nothing in use can be removed; `renumber()` follows a new number.
  Menus include `pbx-short` (max 6 digits, no T), never `pbx-routes`: toll fraud. `PXHOPS` ends loops.
- `router/pbxaudio.py`: only 8 kHz mono 16-bit WAV; the browser converts, so no audio code here.
  Messages are read from the spool, but moved and deleted by `asterisk -rx voicemail …` (it keeps
  the lamp right). Needs UMask 0007 in asterisk.service. A PIN set on the phone lives in `secret.conf`.
- `router/timetemp.py` (line kind `clock`): a call is only dial plan + clips in `var/greetings/clock-<ext>`
  (.sln24, joined with `&`), so it works while the app is down. `Clock.round()` makes the clips when
  `ready` (voice, pitch, pace, words) doesn't match, into `.new`, then swaps. The temperature goes to
  Asterisk's own database (`pxtemp/<airport>` = `degrees:when`). The airport brings the time zone;
  looked-up ones are kept in `data/airports.json`. Only the airport's code goes to the Weather Service.
  Hour + minute + seconds clips must stay under `LEAD` (5 s), or the beep is late.
- `router/ownvoice.py`: the user's recordings in `data/clockvoice/`, one file per piece; `parts()` says which
  pieces make a clip and has to match `timetemp.phrases()`. `ready` keeps `own` ({clip: mark}), so only clips
  whose recordings changed are made again. The opening words' file is named after a hash of their text.
- The message lamp needs `mailboxes` on the endpoint AND the aor (told, or asked for).
- Patterns look like IOS but match the WHOLE number. Dial peers made on a router: tags 1600-1699.
- Routers reach it by `59..$`-style peers; 15.0 has no trusted list, 15.1(2)T and later get us added.
- An endpoint's `callerid` replaces the caller's number on calls coming in: only set it on phones.

## Deactivated devices
- `"off": true` on a device. `_in_use(conf)` in app.py is the one gate: `hub.session()`, the
  settings getter of every session (so a held one can't log in again), `_tc_nmc`, `_poll_traffic`.
  Anything new that reaches gear without a session must call it. `ios_devices()` leaves them out.
- `hub.default_id()` still returns a deactivated one on purpose: the phone and billing pages mean
  "the show router" by it and must fail rather than turn to another router.

## Log server — router/syslog.py, static/logs.js, Logs tab
- UDP 514 (`syslog.port`), needs CAP_NET_BIND_SERVICE (install.sh always gives it now).
  Listener thread -> queue -> one write every 0.5 s. Level comes from the Cisco code if there
  is one, else from the packet. Received time is what's stored: old gear has wrong clocks.
- Device names are looked up by sender address (`_dev_host`) when reading, so `plan()` sets
  `logging source-interface` to the interface with that address.
- `apply()` counts on IOS sending SYS-5-CONFIG_I when config mode ends: that's the proof it works.
- HiPer ARC: `list syslogs`, `add syslog IP loglevel common`, `delete syslog IP`. Says
  `At 01:06:44, Facility "IP", Level "COMMON":: text`.

## Directory — router/phonebook.py, static/directory.{html,css,js}, /directory
- Own page without app.js. `Store` is showmap's (rev, 409 for a second editor) with another `check`.
- A "tables" section stores only the map's id: the numbers come from the map each time (`tables_of()`).
- `known()` reads configs already at hand (`_router_configs()`), it asks no router.
- The sheet is laid out with CSS columns: Firefox cuts grids badly across printed pages. Only the
  editor uses a grid. Test prints with a list of several pages (WebDriver:Print).

## Show map — router/showmap.py, static/showmap.{html,css,js}, /map
- Own page without app.js. Inches, y down. Table `number: null` = pod prefix + 2-digit label
  (`number_of()` here, `numberOf()` in the page: keep them the same); `""` = no phone on purpose.
  `fed` = the phone hangs on something else (a key system): no NID, no number unless one is typed.
  Its `lines` are the numbers on that phone: any of them lights the table, the busiest is shown.
- States come from `_ext_grid()`, the same code as the dashboard's grid, so they always agree.
  `ShowWatcher` polls every 2 s, only routers that have a number on a map, only while it's looked at.
- MOS and MOTOROLA both dial 67: routers use 67 and 68, so prefixes come from descriptions first.
- Wiring: `nodes` (rack, block, nid) and `cables` on the map; `static/wiring.js` traces block line ->
  cable -> NID trunk -> jack -> table and lists what can't be built (tests/test_wiring.js). It only
  draws and compares: nothing in it changes a router.
- Drawing order: walls, cables, tables (see-through with the wiring on), then cords, blocks, NIDs, handles.
  A picked cable is drawn in front. A jack's `at` is where its cord meets the table, from the table's middle.
- `rev` guards against two editors: a save from an old rev gets 409, the page then merges both sets of changes
  (`static/mapmerge.js`, tests/test_mapmerge.js) and saves again. View mode reloads when somebody saved.
- Pointer events carry no click count (`e.detail` is 0): double-clicks are counted in `second()`. Test the
  editor with real input (WebDriver PerformActions), made-up events hide that.
- `code` in /api/showmap/live changes with the page's files: an open map reloads itself, or says so while
  somebody edits or it's full screen.
- The user's own floor plans stay out of the repo (public mirror); tests draw their own.

## RADIUS and AAA — router/radius.py, router/aaa.py
- Own server in plain Python (PAP, CHAP, Message-Authenticator, accounting);
  no MS-CHAP. dialup users only work through clients of kind "dialin",
  maintainers only through "gear": keep it that way, a dial-up password is
  stored readable.
- Server._check lets in what this app itself signs in to that router with
  (_own_logins), so moving a device to RADIUS can't lock the app out.
- The ARC takes 255.255.255.254 as "address from your own pool"; secrets are
  15 characters at most there. Proven with full PPP sessions, CHAP and PAP.
- One login for all (`router/logins.py`): order matters. New user in, its stored
  hash checked against the typed password (a test sign-in only proves RADIUS),
  fresh sign-in, app config updated, THEN the other users go, then save. Until
  the config is updated the new login is in `_new_logins`, or RADIUS refuses it.
- Passwords in shown commands: `_no_secrets` (after_request) runs `router/hide.py`
  over every JSON answer with "commands"/"command". New secret keyword = add it there.
- Cisco: `aaa new-model` comes BEFORE the radius-server lines (15.1 on an
  IAD2430 refuses them until then) and after the local username. Never send
  `no aaa new-model`: newer IOS asks for a confirmation and forgets how the
  lines were set. Proven on 12.4(15)T to 15.1, and IOS XE 16.6 and 16.12
  (`radius server NAME` from 15.2 on).
- RouterSession must not press Enter before a telnet router has spoken: with
  AAA that is an empty password, and the real one then goes out twice.

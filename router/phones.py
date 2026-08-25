"""IP phone provisioning (CME-SIP) and live extension status.

Every phone family here is SIP, so they all register to the router's CME
SIP registrar via `voice register` config; only the bootstrap file the
phone fetches differs by family:

  Cisco SPA5xx           spa<mac>.cfg          flat-profile XML
  Polycom VVX            <mac>-reg.cfg         UCS XML
  Cisco 88xx/78xx and    SEP<MAC>.cnf.xml      CUCM-style device config
  79x1/79x2/797x SIP                           + shared dialplan88.xml
  Cisco 7940/7960 SIP    SIP<MAC>.cnf          key:value text config
                         SIPDefault.cnf        + shared dialplan.xml
  Cisco 88xx/78xx MPP    mpp<mac>.xml          flat-profile XML
  Cisco 79xx on SCCP     (none)                CME writes its own cnf

Files are generated here, pushed into router flash over HTTP, and served
to the phones by the router's own TFTP server (DHCP options 150/66).

The 88xx/78xx are ex-CUCM phones CME 7.1 has never heard of (no `type
8841` in a voice register pool, and `create profile` won't write them a
cnf.xml), so the app hand-builds the CUCM device config they expect and
serves it from flash like every other bootstrap file. On the router side
such a pool is just a plain MAC-identified SIP pool.

79xx phones are the one family CME 7.1 *does* know natively, but only
over SCCP (`ephone` + `type 7960` + `create cnf-files`, which generates
the phone's config in system:/its/ — nothing for us to write). Running
them on SIP instead is supported here too: 79x1 and later share the 88xx
cnf.xml mechanism, while the 7940/7960 predate it and take the old
key:value SIPDefault.cnf / SIP<MAC>.cnf pair. Both flavours need the SIP
firmware load already on the phone; converting an SCCP phone to SIP
means hosting that firmware, which this app does not do.

The two dial-rule dialects are NOT interchangeable and deliberately live
in different files (see dialplan_xml / dialplan_79xx_xml).
"""
import hashlib
import re

from .generate import ValidationError

MAC_RE = re.compile(r"^([0-9A-Fa-f]{4})\.([0-9A-Fa-f]{4})\.([0-9A-Fa-f]{4})$")


def norm_mac(mac):
    """Accept aa:bb:cc:dd:ee:ff / aabb.ccdd.eeff / bare hex; return dotted."""
    hexonly = re.sub(r"[^0-9A-Fa-f]", "", mac or "")
    if len(hexonly) != 12:
        raise ValidationError(f"bad MAC address {mac!r}")
    h = hexonly.upper()
    return f"{h[0:4]}.{h[4:8]}.{h[8:12]}"


def mac_flat(mac):
    return re.sub(r"[^0-9A-Fa-f]", "", mac).lower()


# ---------------- CME global setup ----------------

def generate_cme_setup(source_ip, max_pool=42, max_dn=100, dhcp_pool="LAN",
                       option_150=False):
    """Commands to turn on the CME SIP registrar and phone provisioning.

    option_150 hands the TFTP server address out the Cisco-proprietary way
    that 88xx/79xx phones look for first. It is OFF by default because a
    factory-fresh SPA5xx that sees option 150 flips to SPCP before it ever
    reads a profile from us (see below) — enable it only on a show LAN
    without factory-state SPA phones, or set TFTP Server 1 by hand on the
    88xx (Applications > Admin Settings > Network Setup > IPv4) instead."""
    return [
        "voice service voip",
        " sip",
        "  registrar server expires max 3600 min 60",
        " exit",
        "exit",
        "voice register global",
        f" mode cme",
        f" source-address {source_ip} port 5060",
        f" max-dn {max_dn}",
        f" max-pool {max_pool}",
        " no authenticate register",
        " timeouts interdigit 8",
        "exit",
        f"ip dhcp pool {dhcp_pool}",
        # option 150 is normally left OFF on purpose: its presence makes
        # SPA5xx phones auto-detect "CME" and flip to SPCP/skinny mode,
        # which CME 7.1 rejects (StationSPCPRegisterTokenReject). SIP
        # phones are happy with 66/160.
        (f" option 150 ip {source_ip}" if option_150 else " no option 150"),
        f" option 66 ip {source_ip}",
        # Polycom UC software checks custom option 160 (ASCII URL) first
        f" option 160 ascii tftp://{source_ip}",
        "exit",
    ]


# ---------------- per-phone provisioning ----------------

def next_free(ids, start=1):
    used = set(ids)
    i = start
    while i in used:
        i += 1
    return i


def generate_sip_phone(parsed, phone, delete=False):
    """phone: {mac, number, label?, pool_id?, dn_id?}
    Creates/updates a voice register dn + pool pair keyed by MAC."""
    pools = parsed.get("voice_register_pools", [])
    dns = parsed.get("voice_register_dns", [])

    if delete:
        pool = next((p for p in pools
                     if p.get("mac") and phone.get("mac")
                     and mac_flat(p["mac"]) == mac_flat(phone["mac"])), None)
        if pool is None and phone.get("pool_id") is not None:
            pool = next((p for p in pools if p["id"] == int(phone["pool_id"])), None)
        if pool is None:
            raise ValidationError("no registered pool matches that phone")
        cmds = [f"no voice register pool {pool['id']}"]
        for dn_id in pool.get("dns", {}).values():
            cmds.append(f"no voice register dn {dn_id}")
        cmds.append("voice register global")
        cmds.append(" create profile")
        cmds.append("exit")
        return cmds

    mac = norm_mac(phone.get("mac", ""))
    number = str(phone.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    label = (phone.get("label") or "").strip()

    existing = next((p for p in pools
                     if p.get("mac") and mac_flat(p["mac"]) == mac_flat(mac)), None)
    if existing:
        pool_id = existing["id"]
        dn_id = existing["dns"].get(1) or next_free([d["id"] for d in dns])
    else:
        pool_id = next_free([p["id"] for p in pools])
        dn_id = next_free([d["id"] for d in dns])

    cmds = [
        f"voice register dn {dn_id}",
        f" number {number}",
        " no-reg",   # never announce local extensions to an ITSP registrar
    ]
    if label:
        cmds.append(f" name {label}")
    cmds += [
        "exit",
        f"voice register pool {pool_id}",
        f" id mac {mac}",
        f" number 1 dn {dn_id}",
        " dtmf-relay rtp-nte",
        " codec g711ulaw",
    ]
    cmds += [
        "exit",
        "voice register global",
        " create profile",
        "exit",
    ]
    return cmds


# ---------------- SCCP (skinny) phones — SPA5xx in SPCP mode, 79xx ----------------

def generate_sccp_setup(source_ip, max_ephones=24, max_dn=48):
    """Enable CME telephony-service so SCCP phones can register."""
    return [
        "telephony-service",
        f" max-ephones {max_ephones}",
        f" max-dn {max_dn}",
        f" ip source-address {source_ip} port 2000",
        " create cnf-files",
        "exit",
    ]


def generate_sccp_service_urls(app_url, idle_seconds=0, remove=False):
    """SCCP phones don't read a config file we write — CME builds theirs —
    so their Services/Directories buttons are pointed with telephony-service
    url commands instead, and CME bakes them into its own cnf files.

    `url directories` replaces CME's built-in local directory with ours,
    which is the point: the app's directory is the 266-entry show list."""
    if remove:
        cmds = ["telephony-service"]
        cmds += [f" no url {k}" for k in
                 ("services", "directories", "messages", "information", "idle")]
        cmds += [" create cnf-files", "exit"]
        return cmds
    urls = xml_service_urls(app_url, idle_seconds)
    if not urls:
        raise ValidationError("no app URL to point the phones at")
    cmds = ["telephony-service",
            f" url services {urls['services']}",
            f" url directories {urls['directories']}",
            f" url messages {urls['messages']}",
            f" url information {urls['information']}"]
    if urls.get("idle"):
        cmds.append(f" url idle {urls['idle']} idle-timeout {int(idle_seconds)}")
    cmds += [" create cnf-files", "exit"]
    return cmds


def generate_sccp_phone(parsed, phone, delete=False):
    """phone: {mac, number, label?, ephone_id?} -> ephone-dn + ephone pair."""
    ephones = parsed.get("ephones", [])
    dns = parsed.get("ephone_dns", [])

    if delete:
        eph = next((e for e in ephones
                    if e.get("mac") and phone.get("mac")
                    and mac_flat(e["mac"]) == mac_flat(phone["mac"])), None)
        if eph is None and phone.get("ephone_id") is not None:
            eph = next((e for e in ephones
                        if e["id"] == int(phone["ephone_id"])), None)
        if eph is None:
            raise ValidationError("no ephone matches that phone")
        cmds = [f"no ephone {eph['id']}"]
        for m in re.finditer(r"\d+:(\d+)", eph.get("buttons") or ""):
            cmds.append(f"no ephone-dn {m.group(1)}")
        cmds += ["telephony-service", " create cnf-files", "exit"]
        return cmds

    mac = norm_mac(phone.get("mac", ""))
    number = str(phone.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    label = (phone.get("label") or "").strip()

    existing = next((e for e in ephones
                     if e.get("mac") and mac_flat(e["mac"]) == mac_flat(mac)), None)
    if existing:
        eph_id = existing["id"]
        m = re.search(r"1:(\d+)", existing.get("buttons") or "")
        dn_id = int(m.group(1)) if m else next_free([d["id"] for d in dns])
    else:
        eph_id = next_free([e["id"] for e in ephones])
        dn_id = next_free([d["id"] for d in dns])

    cmds = [f"ephone-dn {dn_id}", f" number {number}"]
    if label:
        cmds.append(f" name {label}")
    cmds += [
        "exit",
        f"ephone {eph_id}",
        f" mac-address {mac}",
    ]
    phone_type = (phone.get("phone_type") or "").strip()
    if phone_type:
        cmds.append(f" type {phone_type}")
    cmds += [
        f" button 1:{dn_id}",
        "exit",
        "telephony-service",
        " create cnf-files",
        "exit",
    ]
    return cmds


# ---------------- phone bootstrap files ----------------

def _gmt_string(offset_sec):
    sign = "+" if offset_sec >= 0 else "-"
    h, m = divmod(abs(int(offset_sec)) // 60, 60)
    return f"GMT{sign}{h:02d}:{m:02d}"


def _spa_xml_services(app_url):
    """Directory + Services menu params, shared by the SPA5xx and MPP
    profiles (MPP inherited the SPA parameter namespace). The directory
    keeps its original /api/prov/spadir.xml URL so profiles already sitting
    on phones out there don't lose their Directory button."""
    if not app_url:
        return ""
    urls = xml_service_urls(app_url)
    return (f"\n<XML_Directory_Service_Name>Show Directory"
            f"</XML_Directory_Service_Name>"
            f"\n<XML_Directory_Service_URL>http://{app_url}/api/prov/spadir.xml"
            f"</XML_Directory_Service_URL>"
            f"\n<XML_Application_Service_Name>Show Services"
            f"</XML_Application_Service_Name>"
            f"\n<XML_Application_Service_URL>{urls['services']}"
            f"</XML_Application_Service_URL>")


def spa_config(number, label, server_ip, gmt_offset_sec=-18000, app_url=None,
               idle_text=None, top_text=None):
    """Cisco SPA5xx flat-profile XML (fetched as spa<mac>.cfg via TFTP).
    app_url ('host:port' of this app) enables the live XML directory and
    services apps in the phone's menus. idle_text paints the SPA's idle
    screen via Text_Logo — the SPA-family stand-in for the idleURL the
    CUCM-style families use."""
    disp = label or number
    xmldir = _spa_xml_services(app_url)
    logo = ""
    if (idle_text or "").strip():
        logo = (f"\n<Select_Logo>Text Logo</Select_Logo>"
                f"\n<Text_Logo>{_x(idle_text.strip())}</Text_Logo>")
    if (top_text or "").strip():
        # the top status bar (next to the clock) is Station_Display_Name —
        # its own surface, separate from the boot/idle Text_Logo
        logo += (f"\n<Station_Display_Name>{_x(top_text.strip())}"
                 f"</Station_Display_Name>")
    return f"""<flat-profile>
<SPCP_Auto_Detect>No</SPCP_Auto_Detect>
<Admin_Passwd></Admin_Passwd>
<Time_Zone>{_gmt_string(gmt_offset_sec)}</Time_Zone>{xmldir}{logo}
<Line_Enable_1_>Yes</Line_Enable_1_>
<Proxy_1_>{server_ip}</Proxy_1_>
<Register_1_>Yes</Register_1_>
<Display_Name_1_>{disp}</Display_Name_1_>
<User_ID_1_>{number}</User_ID_1_>
<Auth_ID_1_>{number}</Auth_ID_1_>
<Use_Auth_ID_1_>No</Use_Auth_ID_1_>
<Short_Name_1_>{number}</Short_Name_1_>
<Station_Name>{disp}</Station_Name>
<Primary_NTP_Server>{server_ip}</Primary_NTP_Server>
</flat-profile>
"""


def polycom_master():
    """000000000000.cfg — points every Polycom at its per-MAC reg file.

    APP_FILE_PATH is deliberately EMPTY: this app hosts no Polycom
    firmware, and a fleet mixing a VVX600 with a SoundPoint IP 550 has no
    single sip.ld to point at anyway (the images are per-model, and a
    SoundPoint stops at UC Software 4.0.x while the VVX runs 5.x+). Empty
    means "don't try to update the app", which is the same rule applied to
    loadInformation on the 88xx and image_version on a 7960."""
    return """<?xml version="1.0" standalone="yes"?>
<APPLICATION APP_FILE_PATH=""
 CONFIG_FILES="[PHONE_MAC_ADDRESS]-reg.cfg"
 MISC_FILES="" LOG_FILE_DIRECTORY="" OVERRIDES_DIRECTORY=""
 CONTACTS_DIRECTORY="" LICENSE_DIRECTORY=""/>
"""


def polycom_digitmap(ext_lengths, access_digit=None):
    """dialplan.digitmap — Polycom's egrep-ish dial plan: 'x' is one digit,
    '.' repeats the previous element, 'T' waits out the interdigit timer,
    '|' separates rules.

    Exact-length extension rules dial on the last digit with no timer at
    all, which is the whole point; the trailing 'x.T' catch-all keeps
    anything unusual dialable instead of tripping the impossible-match
    handler, so dialplan.impossibleMatchHandling can stay at its default."""
    rules = ["911"]
    rules += ["x" * n for n in sorted({int(n) for n in ext_lengths})]
    a = str(access_digit or "").strip()
    if re.match(r"^\d$", a):
        rules += [f"{a}xxxxxxxxxxx", f"{a}xxxxxxxxxx", f"{a}xxxxxxx"]
    rules.append("x.T")
    return "|".join(rules)


def polycom_reg(number, label, server_ip, gmt_offset_sec=-18000,
                digitmap=None, bg_image=None, screensaver_url=None,
                screensaver_min=0):
    """<mac>-reg.cfg — minimal registration parameters for a Polycom.
    The line-key label shows the NUMBER; the friendly name rides displayName.

    Every parameter here exists in UC Software 4.0.x, the last release the
    SoundPoint IP family supports, so one file serves both a SoundPoint IP
    550 and a VVX600 — nothing UCS-5-only (no `up.`/`lcl.` extras) belongs
    in here or the SoundPoint quietly ignores half its config."""
    disp = label or number
    dial = ""
    if digitmap:
        dial = f'\n  <dialplan dialplan.digitmap="{_x(digitmap)}"/>'
    if bg_image:
        # VVX-only (the caller must not pass this for a SoundPoint): the
        # phone fetches the image from its provisioning server, so the file
        # has to be on router flash with a tftp-server line. "2,1" selects
        # background bitmap slot 1.
        dial += (f'\n  <bg bg.color.selection="2,1"'
                 f' bg.color.bm.1.name="{_x(bg_image)}"/>')
    if screensaver_url and screensaver_min:
        # VVX-only, UCS 5.x params. FIELD-TESTED CAVEAT: mb.idleDisplay
        # REPLACES the resting Lines view persistently (it is the "idle
        # display", not a dismissable screensaver — buttons don't bring the
        # Lines screen back), and its content only refetches every
        # `refresh` seconds. The true picture-frame screensaver needs USB
        # media. Enable this only if the browser page IS the desired
        # permanent idle face of the phone.
        dial += (f'\n  <ss mb.idleDisplay.home="{_x(screensaver_url)}"'
                 f' mb.idleDisplay.refresh="3600"'
                 f' up.screenSaver.enabled="1"'
                 f' up.screenSaver.waitTime="{int(screensaver_min)}"'
                 f' up.screenSaver.type="2"/>')
    return f"""<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<polycomConfig xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <reg
    reg.1.address="{number}"
    reg.1.label="{number}"
    reg.1.displayName="{_x(disp)}"
    reg.1.type="private"
    reg.1.server.1.address="{server_ip}"
    reg.1.server.1.port="5060"
    reg.1.server.1.transport="UDPOnly"
    reg.1.server.1.register="1"
  />
  <voIpProt voIpProt.server.1.address="{server_ip}" voIpProt.server.1.port="5060"/>
  <tcpIpApp tcpIpApp.sntp.address="{server_ip}"
    tcpIpApp.sntp.gmtOffset="{int(gmt_offset_sec)}"/>{dial}
</polycomConfig>
"""


def _x(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def polycom_directory(entries):
    """<mac>-directory.xml — VVX local contact directory."""
    items = []
    for e in entries:
        num = str(e.get("number", "")).strip()
        if not re.match(r"^[0-9*#]{1,16}$", num):
            continue
        items.append(f"  <item><fn>{_x(e.get('first'))}</fn>"
                     f"<ln>{_x(e.get('last'))}</ln><ct>{num}</ct></item>")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            "<directory>\n <item_list>\n" + "\n".join(items) +
            "\n </item_list>\n</directory>\n")


# Polycom/Poly OUIs, covering both the VVX era and the older SoundPoint IP
# gear (which is nearly always 0004f2).
POLYCOM_OUIS = ("0004f2", "64167f", "00907a", "48257b")


def vendor_for_mac(mac):
    """Rough vendor guess from OUI. Cisco ships SPA5xx, 88xx enterprise and
    88xx MPP phones under the same OUIs, so anything not obviously Polycom
    is just "cisco" — which of the Cisco bootstrap files a phone gets is
    decided by its stored model (see PHONE_MODELS), not by its MAC."""
    flat = mac_flat(mac)
    if flat.startswith(POLYCOM_OUIS):
        return "polycom"
    return "cisco"


# ---------------- Cisco 88xx / 78xx (enterprise firmware) ----------------

# What model a provisioned MAC is, which decides which bootstrap files get
# generated for it. "auto" writes every Cisco spelling (harmless: a phone
# only ever fetches the one name it asks for) and is the safe default.
PHONE_MODELS = {
    "auto": "auto — every Cisco file except SEP*.cnf.xml (flips SPAs to SPCP)",
    "spa5xx": "Cisco SPA5xx (SIP)",
    "cisco88xx": "Cisco 88xx / 78xx (enterprise firmware)",
    "cisco88xx-mpp": "Cisco 88xx / 78xx (MPP / 3PCC firmware)",
    "cisco79xx": "Cisco 79x1 / 79x2 / 797x (SIP firmware)",
    "cisco7960": "Cisco 7940 / 7960 (SIP firmware)",
    "cisco79xx-sccp": "Cisco 79xx on SCCP (CME writes the config)",
    "polycom": "Polycom VVX",
    "polycom-soundpoint": "Polycom SoundPoint IP (550 / 650 / 33x)",
}

# families that boot from the Polycom master config + <mac>-reg.cfg pair
POLYCOM_MODELS = ("polycom", "polycom-soundpoint")

# families that boot from a CUCM-style SEP<MAC>.cnf.xml
CNF_MODELS = ("cisco88xx", "cisco79xx")

# ephone `type` values CME 7.1 accepts, offered as UI suggestions for SCCP
# phones. Not a whitelist — the router is the authority, so anything the
# user types is passed through and IOS gets to reject it.
SCCP_TYPES = ["7960", "7940", "7941", "7941GE", "7942", "7945", "7961",
              "7961GE", "7962", "7965", "7970", "7971", "7975", "7911",
              "7912", "7931", "7906", "7921", "7935", "7936", "ata"]

# CUCM timezone names, keyed by the offset the app stores for phone clocks.
_CUCM_TZ = {
    -28800: "Pacific Standard/Daylight Time",
    -25200: "Mountain Standard/Daylight Time",
    -21600: "Central Standard/Daylight Time",
    -18000: "Eastern Standard/Daylight Time",
    -14400: "Atlantic Standard/Daylight Time",
    0: "GMT Standard/Daylight Time",
}

# transportLayerProtocol in a CUCM device config. Omitting it means UDP,
# but CME's registrar is plain UDP 5060 so it is always written out.
_CNF_TRANSPORT = {"tcp": 1, "tls": 3, "udp": 4}


# Dial rules come in two incompatible dialects, so each gets its own file.
# The cnf.xml one is named explicitly by <dialTemplate> and can be called
# anything; "dialplan.xml" is reserved for the 7940/7960, which asks for
# that name on its own and would choke on the newer dialect.
DIALPLAN_CNF_FILE = "dialplan88.xml"
DIALPLAN_79XX_FILE = "dialplan.xml"


def sep_filename(mac):
    """The config file name an enterprise-firmware Cisco phone asks for."""
    return f"SEP{mac_flat(mac).upper()}.cnf.xml"


def xml_service_urls(app_url, idle_seconds=0):
    """The phone-facing URLs of this app's XML services (see xmlapps.py),
    as {element-ish key: url}. One place so every family's config and the
    CME url commands can't drift apart."""
    if not app_url:
        return {}
    base = f"http://{app_url}/api/xml"
    urls = {"services": f"{base}/menu.xml",
            "directories": f"{base}/dir.xml",
            "messages": f"{base}/calls.xml",
            "information": f"{base}/extensions.xml"}
    if idle_seconds:
        urls["idle"] = f"{base}/idle.xml"
    return urls


def cnf_xml(mac, number, label, server_ip, sip_port=5060,
            gmt_offset_sec=-18000, transport="udp", firmware_load=None,
            dial_template=DIALPLAN_CNF_FILE, auth_name=None,
            auth_password=None, app_url=None, idle_seconds=0):
    """SEP<MAC>.cnf.xml — the CUCM-style device config an 88xx/78xx (or a
    79x1 and later running a SIP load) fetches over TFTP.

    Kept deliberately small: every element the phone doesn't find here it
    defaults sensibly, whereas a wrong value is a support call. `proxy`
    stays the literal USECALLMANAGER keyword, which points the line at the
    callManagerGroup member above (i.e. at CME).

    Notes for whoever debugs this next:
      * the phone asks for SEP<MAC>.cnf.xml.sgn first and falls back to the
        unsigned name after the TFTP error — that error is normal here.
      * an ex-CUCM phone with a locked ITL/CTL ignores this file entirely
        until it is factory reset (Settings > Admin > Reset > All).
      * loadInformation is left out unless a firmware load is configured:
        naming a load the router doesn't have on flash sends the phone into
        an upgrade loop.
    """
    disp = label or number
    tp = _CNF_TRANSPORT.get((transport or "udp").lower(), 4)
    tz = _CUCM_TZ.get(int(gmt_offset_sec), "Eastern Standard/Daylight Time")
    load = (firmware_load or "").strip()
    auth_name = (auth_name or number)
    auth_password = auth_password or ""
    # the phone re-reads its config when versionStamp changes, so hash the
    # values that matter instead of stamping a time (a time would make
    # every push look like a change and reboot the phone for nothing).
    # CUCM writes a UUID here, so the hash is dressed up as one.
    urls = xml_service_urls(app_url, idle_seconds)
    h = hashlib.md5(
        "|".join(str(x) for x in (mac_flat(mac), number, disp, server_ip,
                                  sip_port, tp, tz, load, dial_template,
                                  auth_name, auth_password, sorted(urls.items()),
                                  idle_seconds)).encode()
    ).hexdigest()
    stamp = f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<device>",
        " <fullConfig>true</fullConfig>",
        " <deviceProtocol>SIP</deviceProtocol>",
        " <devicePool>",
        "  <dateTimeSetting>",
        "   <dateTemplate>M/D/Ya</dateTemplate>",
        f"   <timeZone>{_x(tz)}</timeZone>",
        "   <ntps>",
        f"    <ntp><name>{_x(server_ip)}</name>"
        "<ntpMode>Unicast</ntpMode></ntp>",
        "   </ntps>",
        "  </dateTimeSetting>",
        "  <callManagerGroup>",
        "   <members>",
        '    <member priority="0">',
        "     <callManager>",
        "      <ports>",
        f"       <sipPort>{int(sip_port)}</sipPort>",
        "       <securedSipPort>5061</securedSipPort>",
        "      </ports>",
        f"      <processNodeName>{_x(server_ip)}</processNodeName>",
        "     </callManager>",
        "    </member>",
        "   </members>",
        "  </callManagerGroup>",
        " </devicePool>",
        " <sipProfile>",
        "  <sipProxies>",
        "   <registerWithProxy>true</registerWithProxy>",
        "  </sipProxies>",
        "  <sipStack>",
        "   <timerRegisterExpires>3600</timerRegisterExpires>",
        "   <remotePartyID>true</remotePartyID>",
        "  </sipStack>",
        "  <sipLines>",
        '   <line button="1" lineIndex="1">',
        "    <featureID>9</featureID>",          # 9 = a plain SIP line
        f"    <featureLabel>{_x(number)}</featureLabel>",
        "    <proxy>USECALLMANAGER</proxy>",
        f"    <port>{int(sip_port)}</port>",
        f"    <name>{_x(number)}</name>",
        f"    <displayName>{_x(disp)}</displayName>",
        f"    <contact>{_x(number)}</contact>",
        f"    <authName>{_x(auth_name)}</authName>",
        f"    <authPassword>{_x(auth_password)}</authPassword>",
        "    <sharedLine>false</sharedLine>",
        "    <maxNumCalls>2</maxNumCalls>",
        "    <busyTrigger>1</busyTrigger>",
        "   </line>",
        "  </sipLines>",
        f"  <phoneLabel>{_x(disp[:12])}</phoneLabel>",
        " </sipProfile>",
    ]
    if dial_template:
        # device level, AFTER </sipProfile> — the phone ignores it inside
        lines.append(f" <dialTemplate>{_x(dial_template)}</dialTemplate>")
    if urls:
        # XML service URLs are device-level children too. informationURL is
        # 7900-series only; harmless elsewhere. <phoneServices provisioning>
        # 2 = honour BOTH the phone's built-in service list and these
        # elements — without it an 88xx can ignore servicesURL entirely,
        # so that is the first thing to check if its Services key does
        # nothing while a 79xx works.
        lines += [
            f" <directoryURL>{_x(urls['directories'])}</directoryURL>",
            f" <servicesURL>{_x(urls['services'])}</servicesURL>",
            f" <messagesURL>{_x(urls['messages'])}</messagesURL>",
            f" <informationURL>{_x(urls['information'])}</informationURL>",
        ]
        if urls.get("idle"):
            lines += [f" <idleURL>{_x(urls['idle'])}</idleURL>",
                      f" <idleTimeout>{int(idle_seconds)}</idleTimeout>"]
        lines += [' <phoneServices useHTTPS="false">',
                  "  <provisioning>2</provisioning>",
                  " </phoneServices>"]
    lines += [
        f" <transportLayerProtocol>{tp}</transportLayerProtocol>",
        " <vendorConfig>",
        "  <webAccess>0</webAccess>",   # CUCM polarity: 0 = enabled
        " </vendorConfig>",
        f" <versionStamp>{stamp}</versionStamp>",
    ]
    if load:
        lines.append(f" <loadInformation>{_x(load)}</loadInformation>")
    lines += ["</device>", ""]
    return "\n".join(lines)


def dialplan_xml(ext_lengths, access_digit=None):
    """dialplan.xml — dial rules for enterprise-firmware Cisco SIP phones,
    referenced by <dialTemplate> in each cnf.xml and shared by all of them.

    Without it the phone has no idea when a number is complete and sits on
    the interdigit timer for ~10s after the last digit, which reads as "the
    phone is broken" to anyone picking it up at a show.

    Syntax is the 78xx/88xx flavour: root <dialTemplate>, element TEMPLATE
    uppercase, attributes lowercase. (The old 7940/7960 SIP docs show
    <DIALTEMPLATE> with MATCH/Timeout capitalised — don't copy those here.)
    Wildcards: '.' one digit, '*' zero or more. timeout is seconds to wait
    for more digits, 0 = send immediately; the longest match wins, and
    digits matched by '.' don't count toward length."""
    rows = ['  <TEMPLATE match="911" timeout="0"/>']
    for length in sorted({int(n) for n in ext_lengths if int(n) > 0}):
        rows.append(f'  <TEMPLATE match="{"." * length}" timeout="0"/>')
    a = str(access_digit or "").strip()
    if re.match(r"^\d$", a):
        for n in (11, 10, 7):        # access digit + long distance/local
            rows.append(f'  <TEMPLATE match="{a}{"." * n}" timeout="0"/>')
        rows.append(f'  <TEMPLATE match="{a}*" timeout="4"/>')
    rows.append('  <TEMPLATE match="*" timeout="10"/>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<dialTemplate>\n'
            + "\n".join(rows) + "\n</dialTemplate>\n")


def dialplan_79xx_xml(ext_lengths, access_digit=None):
    """dialplan.xml in the ORIGINAL 7940/7960 dialect: root <DIALTEMPLATE>,
    attributes MATCH/Timeout capitalised. Same job as dialplan_xml(), and
    the reason the two live in different files — feeding either dialect to
    the other family's firmware just loses the dial rules silently."""
    rows = ['  <TEMPLATE MATCH="911" Timeout="0"/>']
    for length in sorted({int(n) for n in ext_lengths if int(n) > 0}):
        rows.append(f'  <TEMPLATE MATCH="{"." * length}" Timeout="0"/>')
    a = str(access_digit or "").strip()
    if re.match(r"^\d$", a):
        for n in (11, 10, 7):
            rows.append(f'  <TEMPLATE MATCH="{a}{"." * n}" Timeout="0"/>')
        rows.append(f'  <TEMPLATE MATCH="{a}*" Timeout="4"/>')
    rows.append('  <TEMPLATE MATCH="*" Timeout="10"/>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<DIALTEMPLATE>\n'
            + "\n".join(rows) + "\n</DIALTEMPLATE>\n")


# ---------------- Cisco 7940 / 7960 (SIP firmware) ----------------

# time_zone on these takes a short code, not an offset.
_79XX_TZ = {-28800: "PST", -25200: "MST", -21600: "CST", -18000: "EST",
            -14400: "AST", 0: "GMT"}


def sip79xx_filename(mac):
    """SIP<MAC>.cnf — MAC uppercase, extension lowercase (the phone is
    picky about exactly this, per the 7960 SIP admin guide)."""
    return f"SIP{mac_flat(mac).upper()}.cnf"


def sip79xx_default_cnf(server_ip, gmt_offset_sec=-18000, sip_port=5060,
                        image_version=None, app_url=None):
    """SIPDefault.cnf — the settings every 7940/7960 shares.

    Text key:value, one per line. proxy_register:1 is the line that makes
    the phone actually REGISTER instead of sitting there dark. No
    image_version unless one is configured: naming a load that isn't on
    flash puts the phone in an upgrade loop, and naming the wrong one
    downgrades it out of SIP. dial_template is left out too — the phone
    asks for dialplan.xml by default, which is exactly what we write."""
    lines = [
        "# generated by Retro SD-WAN — do not hand-edit",
        f'proxy1_address: "{server_ip}"',
        f"proxy1_port: {int(sip_port)}",
        "proxy_register: 1",
        "timer_register_expires: 3600",
        f'sntp_server: "{server_ip}"',
        "sntp_mode: unicast",
        f"time_zone: {_79XX_TZ.get(int(gmt_offset_sec), 'EST')}",
        "dst_auto_adjust: 1",
        "preferred_codec: g711ulaw",
        "dtmf_outofband: avt",
        "dtmf_avt_payload: 101",
        "autocomplete: 1",
        "call_waiting: 1",
        "telnet_level: 2",          # 2 = enabled+privileged, for debugging
    ]
    urls = xml_service_urls(app_url)
    if urls:
        # these loads carry a cut-down XML services implementation (no
        # CiscoIPPhoneExecute, no custom softkeys), which is why nothing in
        # xmlapps.py depends on either
        lines += [f'directory_url: "{urls["directories"]}"',
                  f'services_url: "{urls["services"]}"']
    if (image_version or "").strip():
        lines.insert(1, f"image_version: {image_version.strip()}")
    return "\n".join(lines) + "\n"


def sip79xx_phone_cnf(number, label, mac=None):
    """SIP<MAC>.cnf — the per-phone half: which line 1 is.
    line1_password stays empty because CME is left with `no authenticate
    register` (the MAC-provisioned phones need it that way)."""
    disp = label or number
    return "\n".join([
        "# generated by Retro SD-WAN — do not hand-edit",
        f'line1_name: "{number}"',
        f'line1_authname: "{number}"',
        'line1_password: ""',
        f'line1_displayname: "{disp}"',
        f'line1_shortname: "{number}"',
        f'phone_label: "{disp[:12]}"',
        f'phone_prompt: "{number}"',
    ]) + "\n"


def extension_lengths(parsed):
    """Digit counts of the local numbers a phone can dial, for dial rules."""
    lengths = set()
    for d in parsed.get("voice_register_dns", []):
        if d.get("number") and str(d["number"]).isdigit():
            lengths.add(len(str(d["number"])))
    for d in parsed.get("ephone_dns", []):
        if d.get("number") and str(d["number"]).isdigit():
            lengths.add(len(str(d["number"])))
    for p in parsed.get("dial_peers", []):
        pat = p.get("destination_pattern") or ""
        if p.get("kind") == "pots" and pat.isdigit():
            lengths.add(len(pat))
    return {n for n in lengths if 2 <= n <= 6} or {4}


# ---------------- Cisco 88xx / 78xx (MPP / 3PCC firmware) ----------------

# An MPP phone out of the box asks for its model file ("$PSN.xml", and on
# older loads "&PN.cfg"), so every spelling of that gets a tiny redirect
# profile pointing at the per-MAC file — same trick as SPA_MODEL_FILES.
# Only the models likely to turn up at a show: each one costs three flash
# files and three tftp-server lines, and these are only written at all
# when some phone is actually marked MPP.
MPP_MODELS = ["7841", "8841", "8845", "8851"]


def mpp_model_files(models=MPP_MODELS):
    names = []
    for m in models:
        names += [f"{m}-3PCC.xml", f"CP-{m}-3PCC.xml", f"CP-{m}-3PCC.cfg"]
    return names


def mpp_filename(mac):
    return f"mpp{mac_flat(mac)}.xml"


def mpp_redirect(server_ip):
    return f"""<flat-profile>
<Profile_Rule>tftp://{server_ip}/mpp$MA.xml</Profile_Rule>
<Resync_On_Reset>Yes</Resync_On_Reset>
<Resync_Periodic>3600</Resync_Periodic>
</flat-profile>
"""


def mpp_dial_plan(ext_lengths, access_digit=None):
    """MPP/SPA dial-plan string: 'x' = one digit, '|' separates rules,
    a trailing 'x.' rule keeps anything unusual dialable (on the
    interdigit timer) instead of rejected."""
    rules = [("x" * n) for n in sorted({int(n) for n in ext_lengths})]
    a = str(access_digit or "").strip()
    if re.match(r"^\d$", a):
        rules += [f"{a}xxxxxxxxxxx", f"{a}xxxxxxxxxx", f"{a}xxxxxxx"]
    rules += ["911", "x."]
    return "(" + "|".join(rules) + ")"


def mpp_config(number, label, server_ip, gmt_offset_sec=-18000,
               dial_plan=None, app_url=None):
    """mpp<mac>.xml — flat profile for an 88xx running MPP firmware.
    Same dialect as the SPA5xx profile (MPP grew out of the SPA line), so
    no XML attributes here either."""
    disp = label or number
    dp = ""
    if dial_plan:
        dp = f"\n<Dial_Plan_1_>{_x(dial_plan)}</Dial_Plan_1_>"
    # same parameter names as the SPA profile — MPP inherited the SPA
    # namespace, and those are the spellings this app has proven
    xmldir = _spa_xml_services(app_url)
    return f"""<flat-profile>
<Time_Zone>{_gmt_string(gmt_offset_sec)}</Time_Zone>
<Primary_NTP_Server>{server_ip}</Primary_NTP_Server>{xmldir}
<Line_Enable_1_>Yes</Line_Enable_1_>
<Proxy_1_>{server_ip}</Proxy_1_>
<Register_1_>Yes</Register_1_>
<Make_Call_Without_Reg_1_>Yes</Make_Call_Without_Reg_1_>
<Ans_Call_Without_Reg_1_>Yes</Ans_Call_Without_Reg_1_>
<Display_Name_1_>{_x(disp)}</Display_Name_1_>
<User_ID_1_>{_x(number)}</User_ID_1_>
<Auth_ID_1_>{_x(number)}</Auth_ID_1_>
<Station_Name>{_x(disp)}</Station_Name>
<Station_Display_Name>{_x(disp)}</Station_Display_Name>{dp}
<Preferred_Codec_1_>G711u</Preferred_Codec_1_>
<DTMF_Tx_Method_1_>AVT</DTMF_Tx_Method_1_>
</flat-profile>
"""


# Factory-default SPA phones request spa504G.cfg (capital G) or, in SPCP
# mode, SPA504G-cfg.xml. IOS tftp-server keeps ONE serving name per flash
# file and slash-prefixed aliases never match, so every spelling a phone
# might use is generated as its own flash file with a plain tftp-server line.
SPA_MODEL_FILES = ["spa504g.cfg", "spa502g.cfg", "spa508g.cfg",
                   "spa509g.cfg", "spa525g.cfg", "spa525g2.cfg",
                   "spa504G.cfg", "spa502G.cfg", "spa508G.cfg",
                   "spa509G.cfg", "spa525G.cfg", "spa525G2.cfg",
                   "spa303.cfg", "spa301.cfg",
                   "SPA504G-cfg.xml", "SPA502G-cfg.xml", "SPA508G-cfg.xml",
                   "SPA509G-cfg.xml", "SPA525G-cfg.xml", "SPA525G2-cfg.xml"]


def spa_redirect(server_ip):
    return f"""<flat-profile>
<SPCP_Auto_Detect>No</SPCP_Auto_Detect>
<Profile_Rule>tftp://{server_ip}/spa$MA.cfg</Profile_Rule>
<Resync_On_Reset>Yes</Resync_On_Reset>
<Resync_Periodic>3600</Resync_Periodic>
</flat-profile>
"""


SPA_DIR_PAGE = 30


def spa_directory_menu(entries, app_url):
    """CiscoIPPhoneMenu listing directory pages for SPA XML services."""
    entries = sorted(entries, key=lambda e: (e.get("first") or "").lower())
    items = []
    for i in range(0, len(entries), SPA_DIR_PAGE):
        page = entries[i:i + SPA_DIR_PAGE]
        first = (page[0].get("first") or page[0]["number"])[:10]
        last = (page[-1].get("first") or page[-1]["number"])[:10]
        items.append(
            f" <MenuItem><Name>{_x(first)} .. {_x(last)}</Name>"
            f"<URL>http://{app_url}/api/prov/spadir-{i // SPA_DIR_PAGE}.xml"
            f"</URL></MenuItem>")
    return ('<CiscoIPPhoneMenu><Title>Show Directory</Title>\n'
            + "\n".join(items) + "\n</CiscoIPPhoneMenu>\n")


def spa_directory_page(entries, page):
    entries = sorted(entries, key=lambda e: (e.get("first") or "").lower())
    chunk = entries[page * SPA_DIR_PAGE:(page + 1) * SPA_DIR_PAGE]
    rows = []
    for e in chunk:
        name = " ".join(x for x in (e.get("first"), e.get("last")) if x)[:32]
        rows.append(f" <DirectoryEntry><Name>{_x(name)}</Name>"
                    f"<Telephone>{e['number']}</Telephone></DirectoryEntry>")
    return ('<CiscoIPPhoneDirectory><Title>Show Directory</Title>\n'
            + "\n".join(rows) + "\n</CiscoIPPhoneDirectory>\n")


def provisioning_files(parsed, server_ip, gmt_offset_sec=-18000,
                       directory_entries=None, app_url=None, models=None,
                       access_digit=None, sip_transport="udp",
                       firmware_load=None, idle_seconds=0, idle_text=None,
                       top_text=None, vvx_bg=None, vvx_ss_min=0):
    """All bootstrap files for currently provisioned pools.
    Returns {filename: content}.

    models maps a flat MAC to a key from PHONE_MODELS and decides which
    family's files that phone gets; unknown/absent means "auto" (write
    them all — only the name the phone asks for is ever fetched).

    firmware_load is either one load name for everything or a dict keyed
    by model, since an 88xx and a 79x1 never run the same load."""
    models = {mac_flat(k): v for k, v in (models or {}).items()}

    def load_for(model):
        if isinstance(firmware_load, dict):
            return firmware_load.get(model) or ""
        return firmware_load or ""

    def model_for(mac):
        """Pinned model wins; otherwise the OUI can still spot a Polycom."""
        return models.get(mac_flat(mac)) or (
            "polycom" if vendor_for_mac(mac) == "polycom" else "auto")

    ext_lengths = extension_lengths(parsed)
    files = {"000000000000.cfg": polycom_master()}
    for fn in SPA_MODEL_FILES:
        files[fn] = spa_redirect(server_ip)
    if directory_entries:
        dir_xml = polycom_directory(directory_entries)
        files["000000000000-directory.xml"] = dir_xml
        for p in parsed.get("voice_register_pools", []):
            mac = p.get("mac")
            if mac and not mac.startswith("ip:") \
                    and model_for(mac) in POLYCOM_MODELS:
                files[f"{mac_flat(mac)}-directory.xml"] = dir_xml
    # a MAC provisioned as an SCCP ephone gets its cnf.xml from CME's own
    # create-cnf-files (system:/its/), so never shadow it from flash
    sccp_macs = {mac_flat(e["mac"]) for e in parsed.get("ephones", [])
                 if e.get("mac")}
    want_mpp = want_79xx = False
    dn_by_id = {d["id"]: d for d in parsed.get("voice_register_dns", [])}
    for p in parsed.get("voice_register_pools", []):
        mac = p.get("mac")
        if not mac or mac.startswith("ip:"):
            continue
        dn = dn_by_id.get(p.get("dns", {}).get(1))
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        label = p.get("description") or dn.get("name") or number
        flat = mac_flat(mac)
        model = model_for(mac)
        if model in POLYCOM_MODELS:
            # one file shape for both: a SoundPoint IP 550 on UC Software
            # 4.0.x and a VVX600 on 5.x+ take the same parameters — except
            # the color background, which only a VVX gets
            is_vvx = model == "polycom"
            files[f"{flat}-reg.cfg"] = polycom_reg(
                number, label, server_ip, gmt_offset_sec,
                digitmap=polycom_digitmap(ext_lengths, access_digit),
                bg_image=vvx_bg if is_vvx else None,
                screensaver_url=(f"http://{app_url}/api/prov/ssaver.xhtml"
                                 if is_vvx and app_url and vvx_ss_min
                                 else None),
                screensaver_min=vvx_ss_min)
            continue
        if model == "cisco79xx-sccp":
            continue        # CME's create-cnf-files owns this phone's config
        if model in ("auto", "spa5xx"):
            files[f"spa{flat}.cfg"] = spa_config(number, label, server_ip,
                                                 gmt_offset_sec, app_url,
                                                 idle_text=idle_text,
                                                 top_text=top_text)
        if model in CNF_MODELS and flat not in sccp_macs:
            # one mechanism, two families: an 88xx/78xx and a 79x1-or-later
            # on a SIP load both boot from SEP<MAC>.cnf.xml.
            # NEVER on "auto": a SPA5xx that gets served its SEP<MAC> name
            # flips into SPCP mode and can't register (same trap as option
            # 150) — proven on a live SPA504G. cnf families must be pinned.
            files[sep_filename(mac)] = cnf_xml(
                mac, number, label, server_ip,
                gmt_offset_sec=gmt_offset_sec, transport=sip_transport,
                firmware_load=load_for(model if model in CNF_MODELS
                                       else "cisco88xx"),
                app_url=app_url, idle_seconds=idle_seconds)
        if model in ("auto", "cisco7960"):
            want_79xx = True
            files[sip79xx_filename(mac)] = sip79xx_phone_cnf(number, label, mac)
        if model in ("auto", "cisco88xx-mpp"):
            want_mpp = True
            files[mpp_filename(mac)] = mpp_config(
                number, label, server_ip, gmt_offset_sec,
                dial_plan=mpp_dial_plan(ext_lengths, access_digit),
                app_url=app_url)
    if any(fn.startswith("SEP") for fn in files):
        files[DIALPLAN_CNF_FILE] = dialplan_xml(ext_lengths, access_digit)
    if want_79xx:
        files["SIPDefault.cnf"] = sip79xx_default_cnf(
            server_ip, gmt_offset_sec, image_version=load_for("cisco7960"),
            app_url=app_url)
        files[DIALPLAN_79XX_FILE] = dialplan_79xx_xml(ext_lengths, access_digit)
    if want_mpp:
        for fn in mpp_model_files():
            files[fn] = mpp_redirect(server_ip)
    return files


def tftp_serve_commands(filenames, already_served):
    """One plain tftp-server line per file. A plain line answers requests
    both with and without a leading slash; aliases are never used because a
    new line for the same file silently replaces the old one on IOS."""
    cmds = []
    for fn in filenames:
        # an alias line for this file must be replaced with the plain form
        has_plain = any(s == f"flash:{fn}" for s in already_served)
        has_alias = any(s.startswith(f"flash:{fn} alias") for s in already_served)
        if not has_plain or has_alias:
            cmds.append(f"tftp-server flash:{fn}")
    return cmds


# ---------------- discovery (switch side) ----------------

def parse_cdp_phones(cdp_detail_text):
    """Pull phones out of `show cdp neighbors detail` on the switch."""
    phones = []
    for block in cdp_detail_text.split("-------------------------"):
        dev = re.search(r"Device ID:\s*(\S+)", block)
        port = re.search(r"Interface:\s*(\S+?),", block)
        platform = re.search(r"Platform:\s*(.+?),", block)
        if not dev or not port:
            continue
        name = dev.group(1)
        m = re.match(r"^SEP([0-9A-Fa-f]{12})$", name)
        caps = re.search(r"Capabilities:\s*(.+)", block)
        is_phone = caps and "Phone" in caps.group(1)
        if not (m or is_phone):
            continue
        mac = None
        if m:
            h = m.group(1).upper()
            mac = f"{h[0:4]}.{h[4:8]}.{h[8:12]}"
        phones.append({
            "device_id": name,
            "mac": mac,
            "switch_port": port.group(1),
            "platform": (platform.group(1).strip() if platform else ""),
        })
    return phones


# ---------------- live extension status ----------------

def parse_voice_port_summary(text):
    """`show voice port summary` -> {port: {status, admin, oper}}
    Example row:  0/0/0  --  fxs-ls   up   dorm  on-hook  idle  y"""
    ports = {}
    for line in text.splitlines():
        m = re.match(
            r"^\s*(\S+)\s+(\S+)\s+(\S+)\s+(up|down)\s+(\S+)\s+"
            r"(on-hook|off-hook|idle|ringing|\S+)\s+(\S+)", line)
        if m and re.match(r"^\d", m.group(1)):
            ports[m.group(1)] = {
                "admin": m.group(4), "oper": m.group(5),
                "hook": m.group(6), "call_status": m.group(7),
            }
    return ports


def parse_active_calls_brief(text):
    """`show call active voice brief` -> list of {peer_tag, origin, number}
    legs grouped by call id prefix."""
    calls = {}
    for line in text.splitlines():
        m = re.match(
            r"^(\S+)\s*:\s*\S+\s+\S+\s+\+?\S*\s+pid:(\d+)\s+"
            r"(Answer|Originate)\s+(\S*)\s+(\S+)", line)
        if m:
            cid = m.group(1)
            calls.setdefault(cid, []).append({
                "peer_tag": int(m.group(2)),
                "origin": m.group(3),
                "number": m.group(4),
                "state": m.group(5),
            })
    return calls


def parse_voice_call_summary(text):
    """`show voice call summary` -> {port: "VTSP/VPM state string"}."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([\d/:.]+)\s+(.*)$", line.rstrip())
        if m and re.match(r"^\d", m.group(1)):
            out[m.group(1)] = m.group(2).strip()
    return out


def classify_analog_state(state_str, hook):
    """Map VTSP/VPM state text + hook state to a grid state.
    NOTE: FXSLS_CONNECT just means the port is cut through to a DSP — true
    for plain dial tone — so 'connected' is NEVER decided here; only the
    active-call table can prove a real two-party call."""
    s = (state_str or "").upper()
    if "WAIT_OFFHOOK" in s or "RINGING" in s:
        return "ringing"
    if "DISCONNECT" in s or "RELEASE" in s:
        return "failed"          # tearing down while handset still up
    if hook == "off-hook":
        return "offhook"
    return "idle"


def parse_isdn_service(text):
    """`show isdn service` -> {channel: state} (0=idle 1=proposed 2=busy...).
    The Channel row prints last-digit-only numbers (…8 9 0 1 2…) so channels
    are positional, and only the State row belonging to the 'Channel State'
    table counts (a 'Service State' table with identical layout follows)."""
    in_channel_state = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Channel State"):
            in_channel_state = True
        elif s.startswith("Service State"):
            in_channel_state = False
        elif in_channel_state and s.startswith("State") and ":" in s:
            digits = re.findall(r"\d", s.split(":", 1)[1])
            return {i + 1: int(d) for i, d in enumerate(digits)}
    return {}


def busy_channels_from_call_summary(call_states, controller_id):
    """Active call legs on 'X/Y/Z:23.<ch>' rows -> set of busy B channels.
    Perfectly synchronized with the same poll, unlike `show isdn service`."""
    busy = set()
    prefix = controller_id + ":"
    for port, state in call_states.items():
        if port.startswith(prefix) and "." in port \
                and state.replace("-", "").strip():
            try:
                busy.add(int(port.rsplit(".", 1)[1]))
            except ValueError:
                pass
    return busy


def pri_slot_map(controller, isdn_states, busy_extra=None):
    """Merge controller allocations with live ISDN channel states into a
    24-slot list for the dashboard graphic."""
    slots = []
    data_slots, pri_slots = set(), set()
    for g in controller.get("channel_groups", []):
        data_slots.update(g["slots"])
    if controller.get("pri_group"):
        pri_slots.update(controller["pri_group"]["slots"])
    for n in range(1, 25):
        if n in data_slots:
            kind, busy = "data", True   # PPP channel: nailed up
        elif n == 24 and 24 in pri_slots:
            kind, busy = "dchan", True
        elif n in pri_slots:
            kind = "b"
            busy = isdn_states.get(n, 0) == 2 or n in (busy_extra or set())
        else:
            kind, busy = "unused", False
        slots.append({"n": n, "kind": kind, "busy": busy})
    return slots


def parse_sip_registrar(text):
    """`show sip-ua status registrar` -> {number: {expires, contact}}
    Columns: Line, destination, expires(sec), contact."""
    regs = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\S+)", line)
        if m:
            regs[m.group(1)] = {"expires": int(m.group(3)),
                                "contact": m.group(4)}
    return regs


def parse_ephone_status(text):
    """`show ephone` -> {number: {registered, state, mac, ip}}."""
    out = {}
    current = None
    for line in text.splitlines():
        m = re.search(r"ephone-\d+.*Mac:([0-9A-Fa-f.]+).*?"
                      r"(REGISTERED|UNREGISTERED|DECEASED)", line)
        if m:
            current = {"mac": m.group(1),
                       "registered": m.group(2) == "REGISTERED",
                       "ip": None}
            continue
        if current is None:
            continue
        m = re.match(r"\s*IP:(\S+)", line)
        if m:
            current["ip"] = m.group(1)
            continue
        m = re.match(r"\s*button \d+:\s*dn \d+\s+number (\d+).*?"
                     r"CH\d+\s+(\S+)", line)
        if m:
            out[m.group(1)] = {**current, "state": m.group(2)}
    return out


def build_extension_grid(parsed, vp_summary, active_calls, sip_regs,
                         ephone_status=None, call_states=None):
    """Merge config + live data into one extension status list."""
    exts = []

    # analog ports via their POTS dial peers
    peer_by_port = {}
    for p in parsed.get("dial_peers", []):
        if p.get("kind") == "pots" and p.get("port") and p.get("destination_pattern"):
            peer_by_port.setdefault(p["port"], p)

    # who's on a call right now, keyed by dial-peer tag and by number.
    # a number's own leg with CallOrigin "Answer" means the router answered
    # its call attempt -> that extension is the ORIGINATOR (outbound).
    inuse_by_tag = {}
    inuse_by_number = {}
    for legs in active_calls.values():
        nums = [l["number"] for l in legs if l["number"]]
        for leg in legs:
            others = [n for n in nums if n != leg["number"]] or ["?"]
            direction = "outbound" if leg["origin"] == "Answer" else "inbound"
            info = {"peer": others[0], "direction": direction}
            inuse_by_tag[leg["peer_tag"]] = info
            if leg["number"]:
                inuse_by_number[leg["number"]] = info

    call_states = call_states or {}
    for port, peer in sorted(peer_by_port.items()):
        vp = vp_summary.get(port, {})
        number = peer["destination_pattern"]
        state = classify_analog_state(call_states.get(port),
                                      vp.get("hook", ""))
        peer_num = direction = None
        info = inuse_by_tag.get(peer["tag"]) or inuse_by_number.get(number)
        if info and info["peer"] and info["peer"] != "?":
            # a real two-party call — anything one-legged is just call setup
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "analog", "where": port,
            "label": peer.get("description") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": vp.get("oper", "?"),
        })

    # SIP phones via voice register pools
    dn_by_id = {d["id"]: d for d in parsed.get("voice_register_dns", [])}
    for pool in parsed.get("voice_register_pools", []):
        dn = dn_by_id.get(pool.get("dns", {}).get(1))
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        reg = sip_regs.get(number)
        state = "registered" if reg else "unregistered"
        peer_num = direction = None
        info = inuse_by_number.get(number)
        if info:
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "sip",
            "where": pool.get("mac") or f"pool {pool['id']}",
            "label": pool.get("description") or dn.get("name") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": reg["contact"] if reg else "not registered",
        })

    # dynamic registrations (SIP-SRST pools, remote accounts) — anything
    # in the registrar table that no pool/dn above claimed
    known = {x["number"] for x in exts}
    for number, reg in sorted(sip_regs.items()):
        if number in known or not isinstance(reg, dict):
            continue
        info = inuse_by_number.get(number)
        exts.append({
            "number": number, "kind": "sip", "where": "dynamic",
            "label": "remote",
            "state": "connected" if info else "registered",
            "peer": info["peer"] if info else None,
            "direction": info["direction"] if info else None,
            "oper": reg.get("contact") or "registered",
        })

    # SCCP phones via ephones
    ephone_status = ephone_status or {}
    dn_by_id = {d["id"]: d for d in parsed.get("ephone_dns", [])}
    for eph in parsed.get("ephones", []):
        m = re.search(r"1:(\d+)", eph.get("buttons") or "")
        dn = dn_by_id.get(int(m.group(1))) if m else None
        if not dn or not dn.get("number"):
            continue
        number = dn["number"]
        live = ephone_status.get(number, {})
        if not live.get("registered", False):
            state = "unregistered"
        else:
            ch = (live.get("state") or "IDLE").upper()
            state = {"IDLE": "registered", "RINGING": "ringing",
                     "CONNECTED": "connected", "SIEZE": "offhook",
                     "SEIZE": "offhook", "ALERTING": "ringing",
                     "HOLD": "connected"}.get(ch, "registered")
        info = inuse_by_number.get(number)
        peer_num = direction = None
        if info:
            state = "connected"
            peer_num = info["peer"]
            direction = info["direction"]
        exts.append({
            "number": number, "kind": "sccp",
            "where": eph.get("mac") or f"ephone {eph['id']}",
            "label": dn.get("name") or "",
            "state": state, "peer": peer_num, "direction": direction,
            "oper": live.get("ip") or ("registered" if live.get("registered")
                                       else "not registered"),
        })
    return exts


# ---------------- bulk number ranges ----------------

def generate_bulk_numbers(parsed, ports, start_number, label_prefix=""):
    """Assign consecutive numbers to analog voice ports.
    Updates the first existing POTS dial peer per port, or creates one."""
    if not re.match(r"^\d{1,15}$", str(start_number)):
        raise ValidationError("start number must be digits")
    ports = list(ports)
    if not ports:
        raise ValidationError("no ports selected")
    peers = parsed.get("dial_peers", [])
    peers_by_port = {}
    for p in peers:
        if p.get("kind") == "pots" and p.get("port"):
            peers_by_port.setdefault(p["port"], []).append(p)
    used_tags = {p["tag"] for p in peers}

    cmds, notes = [], []
    number = int(start_number)
    width = len(str(start_number))
    for port in ports:
        num = str(number).zfill(width)
        existing = peers_by_port.get(port, [])
        if existing:
            peer = existing[0]
            cmds += [f"dial-peer voice {peer['tag']} pots",
                     f" destination-pattern {num}",
                     " no sip-register", "exit"]
            if len(existing) > 1:
                notes.append(f"{port}: has {len(existing)} dial peers; "
                             f"updated tag {peer['tag']}, left "
                             + ", ".join(str(p['tag']) for p in existing[1:])
                             + " alone")
        else:
            tag = int(num) if int(num) not in used_tags else None
            if tag is None:
                tag = max(used_tags | {1000}) + 1
            used_tags.add(tag)
            cmds += [f"dial-peer voice {tag} pots",
                     f" destination-pattern {num}",
                     f" port {port}",
                     " no sip-register"]
            if label_prefix:
                cmds.append(f" description {label_prefix} {num}")
            cmds.append("exit")
        number += 1
    return cmds, notes


# ---------------- DSP / PVDM resources ----------------

def parse_inventory_voice(text):
    """`show inventory` -> installed PVDM modules and voice cards:
    [{name, descr, pid, sn, kind: 'dsp'|'voice'}]."""
    mods = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        m = re.search(r'NAME:\s*"([^"]*)",\s*DESCR:\s*"([^"]*)"', block)
        p = re.search(r"PID:\s*([^\s,]+)", block)
        s = re.search(r"SN:\s*(\S+)", block)
        if not (m and p):
            continue
        pid = p.group(1)
        blob = m.group(1) + " " + m.group(2) + " " + pid
        if "PVDM" in blob:
            kind = "dsp"
        elif re.search(r"\bVIC|\bVWIC|voice|FXS|FXO|Modem Card", blob, re.I):
            kind = "voice"
        else:
            continue
        mods.append({"name": m.group(1), "descr": m.group(2), "pid": pid,
                     "sn": s.group(1) if s else "", "kind": kind})
    return mods


def parse_dsp_groups(text):
    """`show voice dsp group all` -> per-slot rollup:
    [{slot, dsps, up, credits_max, credits_used, voice_ch, sig_ch}]."""
    slots, cur = [], None
    for line in text.replace("\r", "").splitlines():
        s = line.strip()
        m = re.match(r"DSP groups on slot (\d+)", s)
        if m:
            cur = {"slot": int(m.group(1)), "dsps": 0, "up": 0,
                   "credits_max": 0, "credits_used": 0,
                   "voice_ch": 0, "sig_ch": 0}
            slots.append(cur)
            continue
        if cur is None:
            continue
        if re.match(r"dsp \d+:", s):
            cur["dsps"] += 1
        elif re.match(r"State:\s*UP", s):
            cur["up"] += 1
        else:
            for key, pat in (("credits_max", r"Max credits:\s*(\d+)"),
                             ("credits_used", r"Credits used:\s*(\d+)"),
                             ("voice_ch", r"Voice channels allocated:\s*(\d+)"),
                             ("sig_ch", r"Signaling channels allocated:\s*(\d+)")):
                m = re.match(pat, s)
                if m:
                    cur[key] += int(m.group(1))
    return slots


def generate_remote_sip_account(parsed, acct):
    """SIP account for a softphone/ATA/phone on any routed subnet: a
    voice register pool identified by source network instead of MAC,
    carrying username/password. NOTE: CME only challenges REGISTER when
    'authenticate register' is on (left off so the MAC-provisioned phones
    keep working) — the credentials still matter: clients insist on them
    and the username documents who the account belongs to."""
    number = str(acct.get("number", "")).strip()
    if not re.match(r"^\d{1,16}$", number):
        raise ValidationError(f"bad extension number {number!r}")
    username = (acct.get("username") or number).strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", username):
        raise ValidationError("username: letters/digits/._- only")
    password = (acct.get("password") or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{4,64}$", password):
        raise ValidationError("password: 4-64 chars, letters/digits/._-")
    label = (acct.get("label") or "").strip()
    subnet = (acct.get("subnet") or "").strip().replace("/", " ")
    if subnet.lower() in ("", "any", "anywhere", "all"):
        subnet = "0.0.0.0 0.0.0.0"
    if not re.match(r"^\d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+$", subnet):
        raise ValidationError(
            "subnet must be 'network mask', e.g. 10.1.2.0 255.255.255.0 "
            "(default 0.0.0.0 0.0.0.0 = register from anywhere)")
    net, mask = subnet.split()

    pools = parsed.get("voice_register_pools", [])
    dns = parsed.get("voice_register_dns", [])
    pool_id = next_free([p["id"] for p in pools])
    dn_id = next_free([d["id"] for d in dns])

    cmds = ["voice service voip", " sip",
            "  registrar server expires max 3600 min 60",
            " exit", "exit"]
    g = parsed.get("voice_register_global") or {}
    if g.get("mode") == "cme":
        # CME mode: pool bound to a dn; only CME accepts id network on
        # some versions — errors now surface if this one refuses
        cmds += [f"voice register dn {dn_id}",
                 f" number {number}",
                 " no-reg"]
        if label:
            cmds.append(f" name {label}")
        cmds += ["exit",
                 f"voice register pool {pool_id}",
                 f" id network {net} mask {mask}",
                 f" number 1 dn {dn_id}",
                 f" username {username} password {password}",
                 " dtmf-relay rtp-nte",
                 " codec g711ulaw",
                 "exit",
                 "voice register global",
                 " create profile",
                 "exit"]
    else:
        # SIP-SRST style (no mode cme): the pool admits registrations from
        # the network and the number binds dynamically at REGISTER time —
        # newer CME rejects id network in cme mode ("only accept mac"),
        # this shape works there. Credentials are for the client's benefit.
        cmds += [f"voice register pool {pool_id}",
                 f" id network {net} mask {mask}",
                 " dtmf-relay rtp-nte",
                 " codec g711ulaw",
                 "exit"]
    return cmds

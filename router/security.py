"""Device hardening: passwords, SSH, management ACLs, service toggles.

Works for both the IOS router and the IOS-XE switch (same CLI here).
"""
import re

from .generate import ValidationError

MGMT_ACL_NUM = 98  # standard ACL the app owns for vty access-class


def audit(parsed):
    """Summarize the security posture from a parsed running-config."""
    raw = parsed.get("raw", "")
    lines = raw.splitlines()

    def has(prefix):
        return any(l.strip().startswith(prefix) for l in lines)

    vty_blocks = re.findall(r"^line vty.*?(?=^line |\Z)", raw, re.M | re.S)
    vty_text = "\n".join(vty_blocks)
    acl_lines = [l.strip() for l in lines
                 if re.match(rf"access-list {MGMT_ACL_NUM} ", l.strip())]

    return {
        "enable_secret": has("enable secret"),
        "enable_password_weak": has("enable password"),
        "password_encryption": has("service password-encryption"),
        "http_server": not has("no ip http server") and has("ip http server"),
        "https_server": has("ip http secure-server"),
        "ssh_enabled": "transport input" in vty_text and "ssh" in vty_text,
        "telnet_enabled": ("transport input" not in vty_text
                           or "telnet" in vty_text or "all" in vty_text),
        "domain_name": next((l.strip().split()[-1] for l in lines
                             if l.strip().startswith(("ip domain name",
                                                      "ip domain-name"))), None),
        "vty_acl": acl_lines,
        "vty_has_access_class": f"access-class {MGMT_ACL_NUM}" in vty_text,
        "local_users": [l.split()[1] for l in lines
                        if l.startswith("username ")],
        "banner": has("banner motd"),
    }


def generate_password_commands(what):
    """what: {enable_secret?, vty_password?, console_password?,
              local_user?: {name, password}, use_local_login?}"""
    cmds = []
    es = (what.get("enable_secret") or "").strip()
    if es:
        cmds.append(f"enable secret {es}")
        cmds.append("no enable password")
    lu = what.get("local_user") or {}
    if lu.get("name") and lu.get("password"):
        if not re.match(r"^[A-Za-z0-9_.-]+$", lu["name"]):
            raise ValidationError("bad username")
        cmds.append(f"username {lu['name']} privilege 15 secret {lu['password']}")
    vp = (what.get("vty_password") or "").strip()
    if vp or what.get("use_local_login"):
        cmds.append("line vty 0 15")
        if what.get("use_local_login"):
            cmds.append(" login local")
        elif vp:
            cmds.append(f" password {vp}")
            cmds.append(" login")
        cmds.append("exit")
    cp = (what.get("console_password") or "").strip()
    if cp:
        cmds += ["line con 0", f" password {cp}", " login", "exit"]
    if not cmds:
        raise ValidationError("nothing to change")
    return cmds


def has_ssh_keys(ip_ssh, keys):
    """From "show ip ssh" and "show crypto key mypubkey rsa". A switch that made its own
    web certificate has an RSA key too, but SSH can't use that one and says so."""
    if "create RSA keys" in ip_ssh:
        return False
    return "SSH Enabled" in ip_ssh or "Key name" in keys or "Key Data" in keys


def generate_ssh_commands(domain, modulus=2048, transport="ssh telnet",
                          need_domain=True, have_keys=False):
    """Enable SSHv2. transport: what vtys should accept afterwards.
    have_keys: RSA keys already exist — keep them (regenerating changes the
    host key and upsets every client's known_hosts)."""
    if transport not in ("ssh", "telnet", "ssh telnet", "all"):
        raise ValidationError("bad transport choice")
    if int(modulus) not in (1024, 2048, 4096):
        raise ValidationError("modulus must be 1024/2048/4096")
    cmds = []
    if need_domain:
        if not re.match(r"^[A-Za-z0-9.-]+$", domain or ""):
            raise ValidationError("a domain name is required for SSH keys")
        cmds.append(f"ip domain name {domain}")
    if not have_keys:
        cmds.append(f"crypto key generate rsa general-keys modulus {modulus}")
    cmds += [
        "ip ssh version 2",
        "ip ssh time-out 60",
        "line vty 0 15",
        f" transport input {transport}",
        "exit",
    ]
    return cmds


def generate_acl_commands(subnets, apply_vty=True):
    """subnets: list of 'a.b.c.d/nn' or 'a.b.c.d wildcard' or 'any'."""
    if not subnets:
        raise ValidationError("give at least one management subnet "
                              "(or remove the ACL instead)")
    cmds = [f"no access-list {MGMT_ACL_NUM}"]
    for s in subnets:
        s = s.strip()
        if s == "any":
            cmds.append(f"access-list {MGMT_ACL_NUM} permit any")
            continue
        m = re.match(r"^(\d+\.\d+\.\d+\.\d+)/(\d+)$", s)
        if m:
            addr, plen = m.group(1), int(m.group(2))
            if not 0 <= plen <= 32:
                raise ValidationError(f"bad prefix length in {s!r}")
            mask = (0xffffffff << (32 - plen)) & 0xffffffff if plen else 0
            wc = ~mask & 0xffffffff
            wcs = ".".join(str((wc >> b) & 255) for b in (24, 16, 8, 0))
            if plen == 32:
                cmds.append(f"access-list {MGMT_ACL_NUM} permit host {addr}")
            else:
                cmds.append(f"access-list {MGMT_ACL_NUM} permit {addr} {wcs}")
            continue
        m = re.match(r"^(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)$", s)
        if m:
            cmds.append(f"access-list {MGMT_ACL_NUM} permit {m.group(1)} {m.group(2)}")
            continue
        raise ValidationError(f"can't parse subnet {s!r} — use a.b.c.d/nn")
    if apply_vty:
        cmds += ["line vty 0 15", f" access-class {MGMT_ACL_NUM} in", "exit"]
    return cmds


def generate_acl_remove():
    return ["line vty 0 15", f"no access-class {MGMT_ACL_NUM} in", "exit",
            f"no access-list {MGMT_ACL_NUM}"]


def generate_harden_commands(opts):
    """opts: {password_encryption?, disable_http?, banner?}"""
    cmds = []
    if opts.get("password_encryption") is True:
        cmds.append("service password-encryption")
    elif opts.get("password_encryption") is False:
        cmds.append("no service password-encryption")
    if opts.get("disable_http") is True:
        cmds += ["no ip http server", "no ip http secure-server"]
    elif opts.get("disable_http") is False:
        cmds.append("ip http server")
    banner = (opts.get("banner") or "").strip()
    if banner:
        if "^" in banner:
            raise ValidationError("banner cannot contain '^'")
        cmds.append(f"banner motd ^{banner}^")
    if not cmds:
        raise ValidationError("nothing to change")
    return cmds

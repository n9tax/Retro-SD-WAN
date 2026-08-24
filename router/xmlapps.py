"""Cisco IP Phone XML services — the little apps behind the phones' own
Services / Directories buttons.

Cisco phones fetch a URL and render whatever CiscoIPPhone* object comes
back, so anything this app already knows (the show directory, who is
registered, the call log) can be put on a phone screen with no client
software at all. The objects used here are the four that every Cisco
phone family supports:

  CiscoIPPhoneMenu       a list of name -> URL choices
  CiscoIPPhoneText       a screen of text
  CiscoIPPhoneDirectory  name/number rows, dialable with the phone's own
                         Dial and EditDial softkeys (no custom keys needed)
  CiscoIPPhoneInput      a form that GETs its fields back as query params

Deliberately NOT used: CiscoIPPhoneExecute and custom SoftKeyItems, which
the 7940/7960 SIP loads don't implement — every screen here has to work
with the phone's built-in softkeys so one set of apps serves the whole
fleet. Polycoms don't speak this protocol at all; they get the pushed
contact directory instead.

Which button reaches which app is wired per family in phones.py (cnf.xml
URL elements, SIPDefault.cnf, SPA/MPP profile params) or, for SCCP phones,
by CME itself via `telephony-service`'s url commands.
"""

# A CiscoIPPhoneDirectory holds at most 32 entries — anything past that is
# dropped by the phone, not by us — so long lists are paged behind a menu.
# Pages are a little under the cap to leave room for a "more" row later.
DIR_MAX = 32
DIR_PAGE = 30


def _esc(s):
    return (str(s if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _wrap(tag, title, prompt, rows):
    """Element order matters to the phone's parser: Title, Prompt, body."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', f"<{tag}>",
           f" <Title>{_esc(title)}</Title>",
           f" <Prompt>{_esc(prompt)}</Prompt>"]
    out += [r for r in rows if r]
    out.append(f"</{tag}>")
    return "\n".join(out) + "\n"


def menu(title, items, prompt=""):
    """items: [(name, url)]."""
    return _wrap("CiscoIPPhoneMenu", title, prompt, [
        f" <MenuItem><Name>{_esc(n)}</Name><URL>{_esc(u)}</URL></MenuItem>"
        for n, u in items])


def text(title, body, prompt=""):
    return _wrap("CiscoIPPhoneText", title, prompt,
                 [f" <Text>{_esc(body)}</Text>"])


def directory(title, entries, prompt=""):
    """entries: [(name, number)] — the phone supplies Dial/EditDial itself."""
    return _wrap("CiscoIPPhoneDirectory", title, prompt, [
        f" <DirectoryEntry><Name>{_esc(n)}</Name>"
        f"<Telephone>{_esc(num)}</Telephone></DirectoryEntry>"
        for n, num in entries[:DIR_MAX]])


def input_form(title, prompt, url, fields):
    """fields: [(display name, query param, flags)]. Flags are the phone's
    input types: A ASCII, T telephone, N numeric, P password."""
    rows = [f" <URL>{_esc(url)}</URL>"]
    for display, param, flags in fields:
        rows.append(f" <InputItem><DisplayName>{_esc(display)}</DisplayName>"
                    f"<QueryStringParam>{_esc(param)}</QueryStringParam>"
                    f"<DefaultValue></DefaultValue>"
                    f"<InputFlags>{_esc(flags)}</InputFlags></InputItem>")
    return _wrap("CiscoIPPhoneInput", title, prompt, rows)


def error(message):
    """Phones render an unparseable response as a bare "XML Error", which
    tells whoever is holding it nothing — always come back with a screen."""
    return text("Not available", str(message)[:500])


# ---------------- the apps ----------------

def _person(entry):
    name = " ".join(x for x in (entry.get("first"), entry.get("last")) if x)
    return name.strip() or str(entry.get("number", ""))


def _sorted_dir(entries):
    return sorted(entries, key=lambda e: _person(e).lower())


def main_menu(base, apps):
    """Top-level Services menu. apps: [(name, path)] already filtered to
    what this install can actually serve."""
    return menu("Show Services", [(n, f"{base}/{p}") for n, p in apps],
                prompt="Select a service")


def directory_menu(entries, base):
    """One menu row per page, labelled with the names it spans."""
    entries = _sorted_dir(entries)
    if not entries:
        return text("Show Directory", "The phone directory is empty.")
    items = []
    for i in range(0, len(entries), DIR_PAGE):
        page = entries[i:i + DIR_PAGE]
        items.append((f"{_person(page[0])[:10]} .. {_person(page[-1])[:10]}",
                      f"{base}/dir-{i // DIR_PAGE}.xml"))
    return menu("Show Directory", items,
                prompt=f"{len(entries)} entries")


def directory_page(entries, page):
    entries = _sorted_dir(entries)
    chunk = entries[page * DIR_PAGE:(page + 1) * DIR_PAGE]
    return directory("Show Directory",
                     [(_person(e)[:32], str(e.get("number", "")))
                      for e in chunk],
                     prompt="Select a name, then Dial")


def search_form(action_url):
    return input_form("Find a Name", "Enter part of a name", action_url,
                      [("Name", "q", "A")])


def search_results(entries, query):
    q = (query or "").strip().lower()
    if not q:
        return text("Find a Name", "Nothing entered.")
    hits = [e for e in _sorted_dir(entries) if q in _person(e).lower()
            or q in str(e.get("number", ""))]
    if not hits:
        return text("Find a Name", f'No match for "{query}".')
    prompt = f"{len(hits)} match" + ("es" if len(hits) != 1 else "")
    if len(hits) > DIR_PAGE:
        prompt = f"first {DIR_PAGE} of {len(hits)} matches"
    return directory("Find a Name",
                     [(_person(e)[:32], str(e.get("number", "")))
                      for e in hits[:DIR_PAGE]], prompt=prompt)


_STATE_TAG = {"connected": "on a call", "ringing": "ringing",
              "offhook": "off hook", "registered": "idle",
              "unregistered": "down", "failed": "fault", "idle": "idle"}


def extensions_screen(grid):
    """Live extension list as a dialable directory — the operator's
    "what's happening" screen. Busy extensions float to the top because
    that is what anyone opening this is looking for."""
    if not grid:
        return text("Extensions", "No extensions configured yet.")
    busy_first = {"connected": 0, "ringing": 1, "offhook": 2}
    rows = sorted(grid, key=lambda e: (busy_first.get(e.get("state"), 3),
                                       str(e.get("number", ""))))
    entries = []
    for e in rows[:DIR_PAGE]:
        state = _STATE_TAG.get(e.get("state"), e.get("state") or "")
        label = (e.get("label") or "").strip()
        peer = e.get("peer")
        note = f"{state} {peer}" if peer else state
        name = f"{e['number']} {label}".strip()
        entries.append((f"{name[:20]} - {note}"[:32], str(e["number"])))
    prompt = f"{len(grid)} extensions"
    if len(grid) > DIR_PAGE:
        prompt = f"{DIR_PAGE} of {len(grid)}, busy first"
    return directory("Extensions", entries, prompt=prompt)


def recent_calls_screen(calls, limit=DIR_PAGE):
    """Call log as a directory so the caller can be dialled straight back."""
    if not calls:
        return text("Recent Calls", "No calls collected yet.")
    entries = []
    for c in calls[:limit]:
        when = (c.get("setup_time") or "")[:16]
        # setup_time is IOS's own format; keep the clock part if we can
        clock = when.split()[-1][:5] if " " in when else when[:5]
        caller = str(c.get("caller") or "?")
        called = str(c.get("called") or "?")
        mark = "" if c.get("answered") else " x"
        name = f"{clock} {caller}>{called}{mark}"
        entries.append((name[:32], caller if caller != "?" else called))
    return directory("Recent Calls", entries,
                     prompt="x = no answer. Select to dial back")


def idle_screen(body, title="Welcome"):
    return text(title, body)

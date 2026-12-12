#!/usr/bin/env python3
"""Regenerate the README screenshots (run via `tests/vm/vm.sh screenshots`).

Needs a freshly started VM with the plugin deployed (it provisions a network)
and Firefox 129+. Writes PNGs into the directory given as the only argument.
"""
import base64
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from browser import Browser  # noqa: E402
from npvlib import BASE, ROOT_PASSWORD, guest, guest_php  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/screenshots"
WIDTH = 1280


def save(b, name, height=820):
    b.command("browsingContext.setViewport", {"context": b.context, "viewport": {"width": WIDTH, "height": height}})
    time.sleep(0.5)
    shot = b.command("browsingContext.captureScreenshot", {"context": b.context})
    path = os.path.join(OUT, name)
    with open(path, "wb") as fh:
        fh.write(base64.b64decode(shot["data"]))
    print("wrote", path)


def open_page(b, path, ready_js):
    # Retry: OPNsense 26.7 sometimes serves large pages damaged (tests/README.md).
    for _ in range(5):
        b.goto(BASE + path)
        try:
            return b.wait_js(ready_js, timeout=15)
        except TimeoutError:
            continue
    raise RuntimeError(f"page never became ready: {path}")


FORM_READY = "const s=document.getElementById('parent_if'); return s && !s.disabled && s.options.length > 0 && !!s.value;"


def fill_and_submit(b, vlan, descr, network, mask, parent, group):
    b.js("""
        const set = (id, v) => { document.getElementById(id).value = v; };
        set('vlan_id', '%s'); set('description', '%s'); set('network', '%s');
        set('mask', '%s'); set('parent_if', '%s'); set('fw_group', '%s');
        document.getElementById('btn_provision').click();
        return true;
    """ % (vlan, descr, network, mask, parent, group))
    return b.wait_js("""
        const t = document.getElementById('provision_status').innerText;
        return (t.includes('Complete') || t.includes('Error')) && !document.getElementById('btn_provision').disabled ? t : null;
    """, timeout=120)


def main():
    os.makedirs(OUT, exist_ok=True)

    # Remove the test harness's groups and rule so they don't show in the menu.
    guest_php("""
Config::getInstance()->lock();
$f = new \\OPNsense\\Firewall\\Filter();
foreach ($f->rules->rule->iterateItems() as $uuid => $r) {
    if ((string)$r->description === 'npv-test: icmp on TestGroup') { $f->rules->rule->del($uuid); }
}
$f->serializeToConfig(false, true);
$g = new \\OPNsense\\Firewall\\Group();
foreach ($g->ifgroupentry->iterateItems() as $uuid => $e) {
    if (in_array((string)$e->ifname, ['TestGroup', 'OtherGroup'], true)) { $g->ifgroupentry->del($uuid); }
}
$g->serializeToConfig(false, true);
Config::getInstance()->save();
Config::getInstance()->unlock();
""")

    # A firewall group matching the form's default value.
    guest_php("""
Config::getInstance()->lock();
$m = new \\OPNsense\\Firewall\\Group();
$found = false;
foreach ($m->ifgroupentry->iterateItems() as $g) { if ((string)$g->ifname === 'Pier_Networks') { $found = true; } }
if (!$found) {
    $g = $m->ifgroupentry->Add();
    $g->ifname = 'Pier_Networks';
    $g->members = 'lan';
    $g->descr = 'Guest networks';
    $m->serializeToConfig(false, true);
    Config::getInstance()->save();
}
Config::getInstance()->unlock();
""")
    guest("configctl interface invoke registration >/dev/null; configctl filter reload >/dev/null")

    b = Browser()
    try:
        b.goto(BASE + "/")
        b.js("""
            document.querySelector('[name=usernamefld]').value = 'root';
            document.querySelector('[name=passwordfld]').value = '%s';
            document.querySelector('[name=login]').click();
            return true;
        """ % ROOT_PASSWORD)
        b.wait_js("return document.readyState === 'complete' && !document.querySelector('[name=usernamefld]');")

        open_page(b, "/ui/networkprovisioner", FORM_READY)
        save(b, "form.png", height=700)

        text = fill_and_submit(b, "30", "Guest Network", "192.168.1.0", "24", "vtnet0", "Pier_Networks")
        assert "Error" in text, text
        save(b, "error.png", height=720)

        open_page(b, "/ui/networkprovisioner", FORM_READY)
        text = fill_and_submit(b, "30", "Guest Network", "192.168.30.0", "24", "vtnet0", "Pier_Networks")
        assert "Provisioning Complete." in text, text
        save(b, "success.png", height=900)

        open_page(b, "/ui/interfaces/assignment",
                  "return document.body.innerText.includes('GuestNetwork') ? true : null;")
        save(b, "assignments.png", height=620)

        open_page(b, "/ui/kea/dhcp/v4", "return document.querySelector('a[href=\"#subnets\"]') ? true : null;")
        b.js("document.querySelector('a[href=\"#subnets\"]').click(); return true;")
        b.wait_js("return document.body.innerText.includes('192.168.30.0/24') ? true : null;")
        save(b, "kea-subnets.png", height=560)
    finally:
        b.quit()


if __name__ == "__main__":
    main()

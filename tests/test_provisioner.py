"""End-to-end tests for os-network-provisioner against a live OPNsense VM.

Run with `tests/vm/vm.sh all` (fresh VM each time) or, against a VM that is
already up and deployed, `tests/vm/vm.sh test`. Each fresh VM starts from the
golden image: LAN 192.168.1.1/24 on vtnet0 (opt slots free), Kea enabled on LAN,
firewall groups TestGroup/OtherGroup, and a "pass ICMP on TestGroup" rule.

Test classes and methods run in name order and later ones build on the state
earlier ones leave behind (e.g. the duplicate checks need the first network).
"""
import ipaddress
import json
import re
import threading
import unittest

from browser import Browser, firefox_path
from npvlib import (
    BASE, ROOT_PASSWORD, UiSession, api, config_digest, config_xml, group_members, guest, guest_php,
    guest_rc, interface_by_descr, interfaces, kea_interfaces, kea_subnet,
    provision, split_list, vlans,
)


def _ip(s):
    a, b, c, d = (int(x) for x in s.split("."))
    return (a << 24) | (b << 16) | (c << 8) | d


class NoChangeMixin:
    """Assert a request was rejected and config.xml was left untouched."""

    def assertRejected(self, result, *needles, code=200):
        self.assertEqual(result.code, code, result)
        self.assertIsNotNone(result.json, f"response is not JSON: {result}")
        self.assertEqual(result.status, "failed", result)
        self.assertIsInstance(result.json.get("log"), list, "every response must carry a log list")
        for n in needles:
            self.assertIn(n, result.text, result)

    def assertNoChange(self, before):
        self.assertEqual(config_digest(), before, "config.xml changed although the request was rejected")


# ---------------------------------------------------------------------------

class Test00Environment(unittest.TestCase):
    def test_plugin_installed(self):
        out = guest("ls /usr/local/opnsense/mvc/app/controllers/OPNsense/NetworkProvisioner/Api/")
        self.assertIn("ProvisionController.php", out)

    def test_kea_running(self):
        r = api(method="GET", path="/api/kea/service/status")
        self.assertEqual(r.code, 200, r)
        self.assertEqual(r.json.get("status"), "running", r)

    def test_groups_exist(self):
        cfg = config_xml()
        self.assertEqual(split_list(group_members(cfg, "TestGroup")), ["lan"])
        self.assertIsNotNone(group_members(cfg, "OtherGroup"))


class Test01InputValidation(NoChangeMixin, unittest.TestCase):
    """Fixes #2, #6, #7, #8, #14: strict validation, consistent responses."""

    @classmethod
    def setUpClass(cls):
        cls.before = config_digest()

    def tearDown(self):
        self.assertNoChange(self.before)

    def test_get_rejected(self):
        self.assertRejected(api(method="GET"), "POST required")

    def test_non_json_body(self):
        self.assertRejected(api(raw="this is not json"), "JSON object")

    def test_scalar_json_body(self):
        self.assertRejected(api(raw="42"), "JSON object")

    def test_empty_object(self):
        r = api({})
        self.assertRejected(r, "VLAN ID", "Description", "Network Address", "Subnet Mask")

    def test_vlan_id_out_of_range(self):
        for v in ("0", "4095", "99999", "-1"):
            with self.subTest(vlan_id=v):
                self.assertRejected(provision(vlan_id=v), "VLAN ID")

    def test_vlan_id_not_silently_rewritten(self):
        # "2a0" used to be stripped to "20" and provisioned as VLAN 20.
        self.assertRejected(provision(vlan_id="2a0"), "VLAN ID")

    def test_non_scalar_field(self):
        self.assertRejected(provision(vlan_id=[20]), "VLAN ID")

    def test_bad_description(self):
        for d in ("", "bad;name", "<script>", "x" * 65):
            with self.subTest(description=d):
                self.assertRejected(provision(description=d), "Description")

    def test_bad_network(self):
        for n in ("300.1.1.1", "abc", "10.20.0", "::1"):
            with self.subTest(network=n):
                self.assertRejected(provision(network=n), "Network Address")

    def test_misaligned_network_suggests_fix(self):
        self.assertRejected(provision(network="10.20.0.5"), "Did you mean 10.20.0.0/24")

    def test_mask_out_of_range(self):
        for m in ("31", "32", "7", "0", "24x"):
            with self.subTest(mask=m):
                self.assertRejected(provision(mask=m), "Subnet Mask")

    def test_bad_parent_if(self):
        for p in ("vtnet0;reboot", "0abc", "vt.net0", "vtnet0/1"):
            with self.subTest(parent_if=p):
                self.assertRejected(provision(parent_if=p), "Parent Interface")

    def test_bad_group_name(self):
        self.assertRejected(provision(fw_group="bad group"), "Firewall Group")


class Test02PreflightConflicts(NoChangeMixin, unittest.TestCase):
    """Fix #11 (missing group) and the existing overlap checks."""

    def setUp(self):
        self.before = config_digest()

    def tearDown(self):
        self.assertNoChange(self.before)

    def test_missing_firewall_group(self):
        self.assertRejected(provision(fw_group="NoSuchGroup"), "NoSuchGroup", "does not exist")

    def test_overlap_with_lan(self):
        self.assertRejected(provision(network="192.168.0.0", mask="16"), "Network Overlap", "192.168.1.1/24")

    def test_overlap_with_kea_lan_subnet(self):
        self.assertRejected(provision(network="192.168.1.0", mask="25"), "DHCP Overlap")

    def test_description_equals_group_name(self):
        r = provision(description="TestGroup", vlan_id="24", network="10.24.0.0", fw_group="")
        self.assertRejected(r, "name of a firewall group")

    def test_description_equals_interface_key(self):
        r = provision(description="wan", vlan_id="24", network="10.24.0.0", fw_group="")
        self.assertRejected(r, "Interface Description Overlap")

    def test_duplicate_interface_description(self):
        # The stock LAN interface has no <descr>; the GUI shows it as "LAN".
        # Unique VLAN/network and no group so a wrongful success can't cascade.
        r = provision(description="LAN", vlan_id="23", network="10.23.0.0", fw_group="")
        self.assertRejected(r, "Interface Description Overlap")


class Test03Provision(NoChangeMixin, unittest.TestCase):
    """Main success path on vtnet0, then checks against duplicates of it."""

    def test_01_success(self):
        r = provision()
        self.assertEqual(r.code, 200, r)
        self.assertEqual(r.status, "success", r)
        self.assertFalse([l for l in r.log if "FAILED" in l], r)
        type(self).log = r.log

    def test_02_config_written(self):
        cfg = config_xml()
        name, node = interface_by_descr(cfg, "TestNet")
        self.assertIsNotNone(name, "interface with descr TestNet not found")
        type(self).ifname = name
        self.assertEqual(node.findtext("if"), "vtnet0_vlan20")
        self.assertEqual(node.findtext("ipaddr"), "10.20.0.1")
        self.assertEqual(node.findtext("subnet"), "24")
        self.assertEqual(node.findtext("enable"), "1")

        v = [x for x in vlans(cfg) if x.findtext("tag") == "20" and x.findtext("if") == "vtnet0"]
        self.assertEqual(len(v), 1)
        self.assertEqual(v[0].findtext("vlanif"), "vtnet0_vlan20")
        self.assertTrue(v[0].get("uuid"))

        members = group_members(cfg, "TestGroup")
        self.assertEqual(members, f"lan,{name}", "group members must stay a clean comma list")
        self.assertIn(name, split_list(kea_interfaces(cfg)))
        self.assertNotRegex(kea_interfaces(cfg), r"^,|,,|,$")

        s = kea_subnet(cfg, "10.20.0.0/24")
        self.assertIsNotNone(s, "Kea subnet missing")
        self.assertEqual(s.findtext("pools"), "10.20.0.2-10.20.0.254")
        self.assertEqual(s.findtext("match-client-id"), "0")
        self.assertEqual(s.findtext("option_data_autocollect"), "1")
        self.assertTrue(s.get("uuid"))

    def test_03_runtime_state(self):
        out = guest("ifconfig vtnet0_vlan20")
        self.assertIn("inet 10.20.0.1 netmask 0xffffff00", out)
        self.assertIn("vlan: 20", out)
        self.assertIn("parent interface: vtnet0", out)
        self.assertRegex(out, r"flags=\S*<UP")
        self.assertIn("vtnet0_vlan20", guest("ifconfig -g TestGroup"), "pf group membership not applied")

    def test_04_kea_serving(self):
        self.assertIn("10.20.0.1:67", guest("sockstat -4l | grep kea-dhcp4"), "Kea is not listening on the new interface")
        conf = json.loads(guest("cat /usr/local/etc/kea/kea-dhcp4.conf"))["Dhcp4"]
        subnets = {s["subnet"]: s for s in conf["subnet4"]}
        self.assertIn("10.20.0.0/24", subnets)
        self.assertIs(subnets["10.20.0.0/24"]["match-client-id"], False)
        options = {o["name"]: o["data"] for o in subnets["10.20.0.0/24"]["option-data"]}
        for name in ("routers", "domain-name-servers", "ntp-servers"):
            self.assertEqual(options.get(name), "10.20.0.1", name)
        self.assertEqual(options.get("domain-name"), "internal")
        self.assertIn("vtnet0_vlan20", conf["interfaces-config"]["interfaces"])

    def test_05_duplicate_vlan_rejected(self):
        before = config_digest()
        self.assertRejected(provision(description="Other Name", network="10.25.0.0"), "VLAN Overlap")
        self.assertNoChange(before)

    def test_06_duplicate_network_rejected(self):
        before = config_digest()
        r = provision(vlan_id="25", description="Other Name")
        self.assertRejected(r, "Network Overlap", "DHCP Overlap")
        self.assertNoChange(before)

    def test_07_duplicate_description_rejected(self):
        before = config_digest()
        r = provision(vlan_id="25", network="10.25.0.0")
        self.assertRejected(r, "Interface Description Overlap")
        self.assertNoChange(before)

    def test_08_no_group(self):
        r = provision(vlan_id="21", description="No Group Net", network="10.21.0.0", fw_group="")
        self.assertEqual(r.status, "success", r)
        self.assertIn("no firewall group", r.text)
        cfg = config_xml()
        name, _ = interface_by_descr(cfg, "NoGroupNet")
        self.assertNotIn(name, split_list(group_members(cfg, "TestGroup")))
        self.assertNotIn(name, split_list(group_members(cfg, "OtherGroup")))
        self.assertIn(name, split_list(kea_interfaces(cfg)))

    def test_09_second_member_appended(self):
        r = provision(vlan_id="22", description="Second Net", network="10.22.0.0", mask="25")
        self.assertEqual(r.status, "success", r)
        cfg = config_xml()
        name, _ = interface_by_descr(cfg, "SecondNet")
        members = group_members(cfg, "TestGroup")
        self.assertEqual(split_list(members)[-1], name)
        self.assertEqual(members.count(","), 2, f"expected 3 comma-separated members, got {members!r}")
        s = kea_subnet(cfg, "10.22.0.0/25")
        self.assertEqual(s.findtext("pools"), "10.22.0.2-10.22.0.126")


# ---------------------------------------------------------------------------

JAIL = "npvclient"

DHCLIENT_SCRIPT = r"""#!/bin/sh
# Minimal dhclient-script for the test jail: only sets the address, so the
# shared filesystem (/etc/resolv.conf etc.) of the firewall is not touched.
case "$reason" in
BOUND|RENEW|REBIND|REBOOT)
    ifconfig "$interface" inet "$new_ip_address" netmask "$new_subnet_mask" ;;
EXPIRE|FAIL|RELEASE|STOP)
    ifconfig "$interface" inet 0.0.0.0 delete 2>/dev/null ;;
esac
exit 0
"""


def client_jail():
    """Create (once) an epair whose 'b' end lives in a vnet jail acting as a
    DHCP client. Returns the 'a' end, which is used as the VLAN parent."""
    out = guest(f"""
set -e
if ! jls -j {JAIL} >/dev/null 2>&1; then
    kldload -n if_epair
    A=$(ifconfig epair create)
    B=${{A%a}}b
    ifconfig $A up
    jail -c name={JAIL} vnet persist path=/ host.hostname={JAIL}
    ifconfig $B vnet {JAIL}
    jexec {JAIL} ifconfig lo0 up
    jexec {JAIL} ifconfig $B up
    echo $A > /tmp/npv_epair
    cat > /tmp/npv-dhclient-script <<'EOF'
{DHCLIENT_SCRIPT}EOF
    chmod +x /tmp/npv-dhclient-script
    echo 'script "/tmp/npv-dhclient-script";' > /tmp/npv-dhclient.conf
fi
cat /tmp/npv_epair
""")
    return out.strip().splitlines()[-1]


def jail_dhcp(parent_a, vlan):
    """Bring up VLAN `vlan` on the jail side and run dhclient. Returns the IP or None."""
    b = parent_a[:-1] + "b"
    dev = f"{b}.{vlan}"
    rc, out = guest_rc(f"""
jexec {JAIL} ifconfig {dev} create vlan {vlan} vlandev {b} up 2>/dev/null || jexec {JAIL} ifconfig {dev} up
jexec {JAIL} timeout 45 dhclient -c /tmp/npv-dhclient.conf -l /tmp/npv-{vlan}.leases -p /tmp/npv-{vlan}.pid {dev}
jexec {JAIL} ifconfig {dev}
""", timeout=120)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+) ", out)
    return m.group(1) if m else None


def kea_log_tail(n=25):
    return guest("grep -hE 'ERROR|WARN|ADD_IFACE|STARTED|SHUTDOWN' $(ls -t /var/log/kea/kea_*.log | head -1)"
                 f" | tail -{n}", check=False)


def jail_ping(ip):
    rc, _ = guest_rc(f"jexec {JAIL} ping -c 2 -t 4 {ip}")
    return rc == 0


class Test04EndToEndDhcp(unittest.TestCase):
    """A real client in a vnet jail, on the far end of an epair trunk, gets a
    lease from Kea on the provisioned VLAN; pf group rules apply to it."""

    @classmethod
    def setUpClass(cls):
        cls.parent = client_jail()

    def test_01_lease_and_group_rule(self):
        r = provision(vlan_id="30", description="Jail Net", network="10.30.0.0", parent_if=self.parent)
        self.assertEqual(r.status, "success", r)
        ip = jail_dhcp(self.parent, 30)
        self.assertIsNotNone(ip, "client did not get a DHCP lease on VLAN 30\n" + kea_log_tail())
        self.assertTrue(_ip("10.30.0.2") <= _ip(ip) <= _ip("10.30.0.254"), f"lease {ip} outside pool")
        self.assertTrue(jail_ping("10.30.0.1"),
                        "ping to the gateway failed: TestGroup's ICMP rule did not apply to the new interface")

    def test_02_lease_without_group_is_blocked(self):
        r = provision(vlan_id="31", description="Jail NoGroup", network="10.31.0.0",
                      parent_if=self.parent, fw_group="")
        self.assertEqual(r.status, "success", r)
        ip = jail_dhcp(self.parent, 31)
        self.assertIsNotNone(ip, "client did not get a DHCP lease on VLAN 31\n" + kea_log_tail())
        self.assertFalse(jail_ping("10.31.0.1"),
                         "ping succeeded on an interface outside TestGroup; the group test is not meaningful")


class Test05ListHandling(unittest.TestCase):
    """Fix #3/#4: optN membership must be exact, not a substring match.

    Pre-fix, with opt<N>0 already listed, a new opt<N> was considered "already
    present" (strpos) and never added to Kea's interfaces or the group."""

    def test_substring_slot(self):
        cfg = config_xml()
        used = set(interfaces(cfg))
        n = 1
        while f"opt{n}" in used:
            n += 1
        dummy, new = f"opt{n}0", f"opt{n}"
        self.assertNotIn(dummy, used)
        guest(f"""
set -e
kldload -n if_epair
D=$(ifconfig epair create); ifconfig $D up; echo $D > /tmp/npv_dummy_epair
""")
        dev = guest("cat /tmp/npv_dummy_epair").strip()
        guest_php(f"""
Config::getInstance()->lock();
$c = Config::getInstance()->object();
$i = $c->interfaces->addChild('{dummy}');
$i->addChild('if', '{dev}');
$i->addChild('descr', 'Dummy{n}0');
$i->addChild('enable', '1');
$k = $c->OPNsense->Kea->dhcp4->general;
$k->interfaces = $k->interfaces . ',{dummy}';
foreach ($c->ifgroups->ifgroupentry as $g) {{
    if ((string)$g->ifname === 'TestGroup') {{ $g->members = $g->members . ',{dummy}'; }}
}}
Config::getInstance()->save();
Config::getInstance()->unlock();
""")
        r = provision(vlan_id="50", description="Slot Net", network="10.50.0.0")
        self.assertEqual(r.status, "success", r)
        self.assertTrue(any(f" as {new} " in l for l in r.log), r)
        cfg = config_xml()
        self.assertIn(new, split_list(kea_interfaces(cfg)), f"{new} missing from Kea interfaces")
        self.assertIn(dummy, split_list(kea_interfaces(cfg)))
        self.assertIn(new, split_list(group_members(cfg, "TestGroup")), f"{new} missing from TestGroup")


class Test06Concurrency(unittest.TestCase):
    """Fix #15: config lock spans check + write, so a double submit
    produces exactly one network."""

    def test_parallel_identical_requests(self):
        results = [None, None]

        def worker(i):
            results[i] = provision(vlan_id="60", description="Race Net", network="10.60.0.0")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        statuses = sorted(r.status for r in results)
        self.assertEqual(statuses, ["failed", "success"], results)
        loser = [r for r in results if r.status == "failed"][0]
        self.assertIn("VLAN Overlap", loser.text, loser)
        cfg = config_xml()
        self.assertEqual(len([v for v in vlans(cfg) if v.findtext("tag") == "60"]), 1)
        self.assertEqual(sum(1 for _, n in interfaces(cfg).items() if n.findtext("descr") == "RaceNet"), 1)


class Test07KeaRestart(unittest.TestCase):
    """Kea must be running after every successful provision.

    configd's `kea restart` runs keactrl stop + start; stop only sends SIGTERM
    and start skips launching when the old process is still exiting, so Kea
    can end up stopped (DHCP down on *all* networks) while the plugin reports
    success. The race is timing-dependent, so provision several times."""

    ROUNDS = 6

    def test_kea_running_after_each_provision(self):
        down = []
        for i in range(self.ROUNDS):
            vid = 80 + i
            r = provision(vlan_id=str(vid), description=f"Kea Round {i}", network=f"10.{vid}.0.0", fw_group="")
            self.assertEqual(r.status, "success", r)
            rc, out = guest_rc("i=0; while [ $i -lt 15 ]; do pgrep -qx kea-dhcp4 && exit 0; sleep 1; i=$((i+1)); done; exit 1")
            if rc != 0:
                down.append(vid)
                guest("configctl kea start >/dev/null")  # recover so later rounds are independent
        self.assertEqual(down, [], f"Kea was not running 15s after provisioning VLAN(s) {down} "
                                   f"({len(down)}/{self.ROUNDS} rounds)\n" + kea_log_tail())


class Test08Acl(unittest.TestCase):
    """ACL fix: privilege patterns must match the plugin's URLs."""

    def test_user_without_privilege_denied(self):
        r = api({"vlan_id": "0"}, user="npv_nopriv")
        self.assertEqual(r.code, 403, r)

    def test_user_with_plugin_privilege_allowed(self):
        r = api({"vlan_id": "0"}, user="npv_operator")
        self.assertEqual(r.code, 200, f"privilege 'Interfaces: Network Provisioner' does not grant API access: {r}")
        self.assertEqual(r.status, "failed")
        self.assertIn("VLAN ID", r.text)

    def test_plugin_privilege_is_narrow(self):
        r = api(method="GET", path="/api/kea/service/status", user="npv_operator")
        self.assertEqual(r.code, 403, r)


class Test09WebUi(unittest.TestCase):
    """The page renders, is in the menu, and works with session auth + CSRF,
    which is how the browser calls the API."""

    @classmethod
    def setUpClass(cls):
        cls.ui = UiSession()

    @staticmethod
    def describe(body, url):
        title = re.search(r"<title>(.*?)</title>", body, re.S)
        text = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", body, flags=re.S)
        return f"url={url} title={title.group(1).strip() if title else None!r} text={' '.join(text.split())[:600]!r}"

    def test_page_renders(self):
        code, body, url = self.ui.get("/ui/networkprovisioner")
        self.assertEqual(code, 200)
        self.assertIn("Automated Network Provisioning", body, self.describe(body, url))
        self.assertIn('id="btn_provision"', body)
        self.assertRegex(body, r'<select id="parent_if"', "parent interface is not a dropdown")
        self.assertIn(PARENTS_PATH, body)
        self.assertIn("/api/networkprovisioner/provision/run", body)

    def test_menu_entry(self):
        _, body, _ = self.ui.get("/ui/networkprovisioner")
        self.assertIn("/ui/networkprovisioner", body)
        self.assertIn("Network Provisioner", body)

    def test_session_api_call_with_csrf(self):
        _, page, _ = self.ui.get("/ui/networkprovisioner")
        token = self.ui.csrf_token(page)
        self.assertIsNotNone(token, "could not find the CSRF token in the page")
        code, body, _ = self.ui.get(
            "/api/networkprovisioner/provision/run", data=b'{"vlan_id":"0"}',
            headers={"Content-Type": "application/json", "X-CSRFToken": token})
        self.assertEqual(code, 200, body)
        self.assertIn('"status":"failed"', body.replace(" ", ""))

    def test_anonymous_redirected_to_login(self):
        anon = UiSession(password="wrong-password")
        code, body, url = anon.get("/ui/networkprovisioner")
        self.assertNotIn("Automated Network Provisioning", body)


class Test10ModelIntegration(unittest.TestCase):
    """Writes go through OPNsense's MVC models (Vlan, NetworkInterface,
    KeaDhcpv4, Group): their format, validation scope, and the rollback of
    the VLAN when a later model rejects the change."""

    def test_01_model_format(self):
        r = provision(vlan_id="100", description="Model Net", network="10.100.0.0")
        self.assertEqual(r.status, "success", r)
        cfg = config_xml()
        name, node = interface_by_descr(cfg, "ModelNet")
        self.assertIsNotNone(node.find("lock"), "assignment not written by the NetworkInterface model")
        v = [x for x in vlans(cfg) if x.findtext("vlanif") == "vtnet0_vlan100"][0]
        self.assertEqual(v.findtext("pcp"), "0")
        self.assertIsNotNone(v.find("proto"), "VLAN not written by the Vlan model")
        s = kea_subnet(cfg, "10.100.0.0/24")
        self.assertEqual(s.findtext("option_data_autocollect"), "1", "subnet not written by the Kea model")
        self.assertEqual(s.findtext("description"), "Model Net")

    def test_02_unrelated_broken_entry_does_not_block(self):
        # An existing assignment whose device is absent (an unplugged NIC, say)
        # fails model validation; it must not block an unrelated provision.
        guest_php("""
Config::getInstance()->lock();
$i = Config::getInstance()->object()->interfaces->addChild('opt90');
$i->addChild('if', 'igb9');
$i->addChild('descr', 'Unplugged');
Config::getInstance()->save();
Config::getInstance()->unlock();
""")
        r = provision(vlan_id="101", description="Despite Broken", network="10.101.0.0", fw_group="")
        self.assertEqual(r.status, "success", r)

    def test_03_rollback_when_kea_rejects(self):
        # A stale name in Kea's interface list makes the Kea model reject the
        # change after the VLAN was saved: the VLAN must be rolled back.
        guest_php("""
Config::getInstance()->lock();
$g = Config::getInstance()->object()->OPNsense->Kea->dhcp4->general;
$g->interfaces = $g->interfaces . ',opt77';
Config::getInstance()->save();
Config::getInstance()->unlock();
""")
        try:
            before = config_xml()
            r = provision(vlan_id="102", description="Rolled Back", network="10.102.0.0", fw_group="")
            self.assertEqual(r.status, "failed", r)
            self.assertIn("Kea DHCPv4", r.text)
            self.assertIn("Rolled back", r.text)
            after = config_xml()
            self.assertEqual(len(vlans(after)), len(vlans(before)), "VLAN was not rolled back")
            self.assertFalse([x for x in vlans(after) if x.findtext("tag") == "102"])
            self.assertEqual(sorted(interfaces(after)), sorted(interfaces(before)))
            self.assertIsNone(kea_subnet(after, "10.102.0.0/24"))
            self.assertNotIn("vtnet0_vlan102", guest("ifconfig -l"))
        finally:
            guest_php("""
Config::getInstance()->lock();
$g = Config::getInstance()->object()->OPNsense->Kea->dhcp4->general;
$g->interfaces = implode(',', array_diff(explode(',', (string)$g->interfaces), ['opt77']));
Config::getInstance()->save();
Config::getInstance()->unlock();
""")


PARENTS_PATH = "/api/networkprovisioner/provision/parents"


class Test11ParentDropdown(NoChangeMixin, unittest.TestCase):
    """The parent interface dropdown and the server's parent rules agree."""

    def parents(self, user="root"):
        r = api(method="GET", path=PARENTS_PATH, user=user)
        self.assertEqual(r.code, 200, r)
        self.assertEqual(r.status, "ok", r)
        return {p["device"]: p for p in r.json["parents"]}

    def test_lists_vlan_capable_devices(self):
        p = self.parents()
        self.assertEqual(p["vtnet0"]["ifname"], "lan")
        self.assertIn("[LAN]", p["vtnet0"]["label"])
        self.assertIn("52:54:00:4e:50:01", p["vtnet0"]["label"])
        self.assertIn("[WAN]", p["vtnet1"]["label"])
        self.assertIn(client_jail(), p, "unassigned epair should be offered as a parent")
        for dev in ("lo0", "enc0", "pflog0", "pfsync0"):
            self.assertNotIn(dev, p)
        self.assertFalse([d for d in p if "_vlan" in d or d.startswith(("vlan", "qinq"))],
                         f"VLAN devices must not be offered as parents: {sorted(p)}")
        self.assertEqual(list(p), sorted(p, key=lambda d: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", d)]))

    def test_bridge_not_listed_and_rejected(self):
        bridge = guest("ifconfig bridge create").strip()
        try:
            self.assertNotIn(bridge, self.parents())
            before = config_digest()
            r = provision(vlan_id="110", description="On Bridge", network="10.110.0.0", parent_if=bridge, fw_group="")
            self.assertRejected(r, f"'{bridge}' cannot carry VLANs: it is a bridge")
            self.assertNoChange(before)
        finally:
            guest(f"ifconfig {bridge} destroy", check=False)

    def test_operator_can_list_parents(self):
        self.assertIn("vtnet0", self.parents(user="npv_operator"))

    def test_nopriv_cannot_list_parents(self):
        self.assertEqual(api(method="GET", path=PARENTS_PATH, user="npv_nopriv").code, 403)


class Test12BrowserUi(unittest.TestCase):
    """Runs the page's JavaScript in headless Firefox (skipped without it):
    the dropdown is filled from the API, and a network can be provisioned
    from the browser, using session auth and the CSRF token like a user."""

    OPTIONS_JS = """
        const s = document.getElementById('parent_if');
        if (!s || s.disabled || !s.options.length || !s.options[0].value) return null;
        return {value: s.value, options: Array.from(s.options).map(o => [o.value, o.text])};
    """

    @classmethod
    def setUpClass(cls):
        if not firefox_path():
            raise unittest.SkipTest("firefox not installed")
        cls.b = Browser()
        cls.b.goto(BASE + "/")
        cls.b.js("""
            document.querySelector('[name=usernamefld]').value = 'root';
            document.querySelector('[name=passwordfld]').value = '%s';
            document.querySelector('[name=login]').click();
            return true;
        """ % ROOT_PASSWORD)
        cls.b.wait_js("return document.readyState === 'complete' && !document.querySelector('[name=usernamefld]');")

    @classmethod
    def tearDownClass(cls):
        cls.b.quit()

    def open_page(self):
        # Retry: OPNsense 26.7 sometimes serves large pages damaged (see README).
        for _ in range(4):
            self.b.goto(BASE + "/ui/networkprovisioner")
            try:
                return self.b.wait_js(self.OPTIONS_JS, timeout=15)
            except TimeoutError:
                continue
        self.fail("parent dropdown was never populated")

    def test_01_dropdown_filled_from_api(self):
        state = self.open_page()
        api_devices = [p["device"] for p in api(method="GET", path=PARENTS_PATH).json["parents"]]
        self.assertEqual([v for v, _ in state["options"]], api_devices)
        self.assertEqual(state["value"], "vtnet0", "vtnet0 should be preselected")
        self.assertIn("[LAN]", dict(state["options"])["vtnet0"])

    def test_01b_default_choice_order(self):
        # vtnet0 is also LAN in the VM, so feed the page other interface lists
        # (stubbing only the parents call) to check the preference order:
        # vtnet0, then the LAN device, then the first entry.
        self.open_page()
        cases = [
            ([("igb0", "lan"), ("igb1", ""), ("vtnet0", "")], "vtnet0"),
            ([("igb1", ""), ("igb0", "lan")], "igb0"),
            ([("igb1", ""), ("igb2", "")], "igb1"),
        ]
        for parents, expected in cases:
            with self.subTest(expected=expected):
                data = json.dumps({"status": "ok", "parents": [
                    {"device": d, "ifname": i, "label": d, "macaddr": "", "interface": ""} for d, i in parents]})
                self.b.js("""
                    if (!window.__npvAjax) { window.__npvAjax = $.ajax; }
                    $.ajax = function(o) {
                        if (o && o.url && o.url.endsWith('/provision/parents')) {
                            return $.Deferred().resolve(%s).promise();
                        }
                        return window.__npvAjax.apply(this, arguments);
                    };
                    document.getElementById('parent_if').innerHTML = '';  // no previous choice
                    document.getElementById('btn_parents_refresh').click();
                    return true;
                """ % data)
                state = self.b.wait_js(self.OPTIONS_JS)
                self.assertEqual(state["value"], expected)
        self.b.js("$.ajax = window.__npvAjax; return true;")

    def test_01c_mask_dropdown(self):
        self.open_page()
        state = self.b.js("""
            const s = document.getElementById('mask');
            return {value: s.value, options: Array.from(s.options).map(o => [o.value, o.text])};
        """)
        expected = [[str(n), f"/{n} - {ipaddress.ip_network(f'0.0.0.0/{n}').netmask}"] for n in range(8, 31)]
        self.assertEqual(state["options"], expected)
        self.assertEqual(state["value"], "28")

    def test_02_refresh_keeps_selection(self):
        self.open_page()
        self.b.js("document.getElementById('parent_if').value = 'vtnet1'; return true;")
        self.b.js("document.getElementById('btn_parents_refresh').click(); return true;")
        state = self.b.wait_js(self.OPTIONS_JS)
        self.assertEqual(state["value"], "vtnet1")

    def test_03_provision_from_browser(self):
        parent = client_jail()
        state = self.open_page()
        self.assertIn(parent, [v for v, _ in state["options"]])
        self.b.js("""
            const set = (id, v) => { document.getElementById(id).value = v; };
            set('vlan_id', '120'); set('description', 'Browser Net');
            set('network', '10.120.0.0'); set('mask', '24');
            set('parent_if', '%s'); set('fw_group', '');
            document.getElementById('btn_provision').click();
            return true;
        """ % parent)
        text = self.b.wait_js("""
            const t = document.getElementById('provision_status').innerText;
            return (t.includes('Complete') || t.includes('Error')) && !document.getElementById('btn_provision').disabled ? t : null;
        """, timeout=120)
        self.assertIn("Provisioning Complete.", text)
        cfg = config_xml()
        self.assertTrue([v for v in vlans(cfg) if v.findtext("tag") == "120" and v.findtext("if") == parent])

    def test_04_error_shown_in_browser(self):
        self.open_page()
        self.b.js("document.getElementById('vlan_id').value = '0'; document.getElementById('btn_provision').click(); return true;")
        text = self.b.wait_js("""
            const t = document.getElementById('provision_status').innerText;
            return t.includes('Error') ? t : null;
        """)
        self.assertIn("VLAN ID must be a number between 1 and 4094", text)


class Test98DeviceSanity(NoChangeMixin, unittest.TestCase):
    """Cases where configd reports OK but the network cannot work.

    The plugin must refuse these before saving: a missing parent device, a
    VLAN device name over FreeBSD's 15-character limit, or a device name that
    already exists. A wrongful success in the long-name case leaves Kea
    pointing at a missing device, and Kea then fails to start for *every*
    network, so this class runs near the end."""

    def tearDown(self):
        r = api(method="GET", path="/api/kea/service/status")
        self.assertEqual((r.json or {}).get("status"), "running",
                         "Kea is no longer running after this request:\n" + kea_log_tail())

    def test_nonexistent_parent(self):
        before = config_digest()
        r = provision(vlan_id="70", description="Ghost Parent", network="10.70.0.0", parent_if="igb7", fw_group="")
        self.assertRejected(r, "'igb7' does not exist")
        self.assertNoChange(before)

    def test_pseudo_device_parent(self):
        before = config_digest()
        r = provision(vlan_id="72", description="Loop Parent", network="10.72.0.0", parent_if="lo0", fw_group="")
        self.assertRejected(r, "pseudo-device")
        self.assertNoChange(before)

    def test_device_name_already_on_system(self):
        guest("ifconfig vlan create vlan 73 vlandev vtnet0 name vtnet0_vlan73 >/dev/null")
        try:
            before = config_digest()
            r = provision(vlan_id="73", description="Stray Device", network="10.73.0.0", fw_group="")
            self.assertRejected(r, "Device Overlap")
            self.assertNoChange(before)
        finally:
            guest("ifconfig vtnet0_vlan73 destroy", check=False)

    def test_vlan_device_name_too_long(self):
        parent = client_jail()  # epairNa -> "epairNa_vlan4000" is 16 chars
        name = f"{parent}_vlan4000"
        self.assertGreater(len(name), 15)
        before = config_digest()
        r = provision(vlan_id="4000", description="Long Name", network="10.71.0.0", parent_if=parent, fw_group="")
        self.assertRejected(r, "longer than 15 characters")
        self.assertNoChange(before)


class Test99KeaDisabled(unittest.TestCase):
    """Fix #16: warn when Kea is disabled. Runs last: it toggles Kea."""

    def test_warning_when_kea_disabled(self):
        guest_php("""
Config::getInstance()->lock();
Config::getInstance()->object()->OPNsense->Kea->dhcp4->general->enabled = '0';
Config::getInstance()->save();
Config::getInstance()->unlock();
""")
        try:
            r = provision(vlan_id="90", description="Kea Off", network="10.90.0.0", fw_group="")
            self.assertIn(r.status, ("success", "partial"), r)
            self.assertTrue(any("Kea DHCPv4 is not enabled" in l for l in r.log), r)
        finally:
            guest_php("""
Config::getInstance()->lock();
Config::getInstance()->object()->OPNsense->Kea->dhcp4->general->enabled = '1';
Config::getInstance()->save();
Config::getInstance()->unlock();
""")
            guest("configctl template reload OPNsense/Kea >/dev/null; configctl kea restart >/dev/null")


if __name__ == "__main__":
    unittest.main(verbosity=2)

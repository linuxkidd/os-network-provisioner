"""Helpers for the os-network-provisioner VM tests (stdlib only).

The VM is managed by tests/vm/vm.sh, which exports NPV_VM_DIR, NPV_SSH_PORT and
NPV_HTTPS_PORT when it runs the suite. Defaults match vm.sh's defaults, so the
tests can also be run directly with `python3 -m unittest` against a VM that
`vm.sh start && vm.sh deploy` brought up.
"""
import base64
import http.cookiejar
import json
import os
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

VM_DIR = os.environ.get("NPV_VM_DIR", os.path.expanduser("~/.cache/opnsense-vm"))
SSH_PORT = os.environ.get("NPV_SSH_PORT", "10022")
HTTPS_PORT = os.environ.get("NPV_HTTPS_PORT", "10443")
BASE = f"https://127.0.0.1:{HTTPS_PORT}"
RUN_PATH = "/api/networkprovisioner/provision/run"
ROOT_PASSWORD = "opnsense"

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE  # self-signed certificate on the test VM

with open(os.path.join(VM_DIR, "creds.json")) as _fh:
    CREDS = json.load(_fh)

SSH_CMD = [
    "ssh", "-i", os.path.join(VM_DIR, "id_ed25519"), "-p", SSH_PORT,
    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "root@127.0.0.1", "/bin/sh", "-s",
]


class ApiResult:
    def __init__(self, code, body):
        self.code = code
        self.body = body
        try:
            self.json = json.loads(body)
        except ValueError:
            self.json = None

    @property
    def status(self):
        return (self.json or {}).get("status")

    @property
    def message(self):
        return (self.json or {}).get("message", "")

    @property
    def log(self):
        return (self.json or {}).get("log", [])

    @property
    def text(self):
        """Message plus log, for substring assertions."""
        return "\n".join([self.message] + list(self.log))

    def __repr__(self):
        return f"<ApiResult {self.code} {self.body[:2000]}>"


def api(payload=None, user="root", method="POST", raw=None, path=RUN_PATH, timeout=600):
    """Call the OPNsense API with an API key (basic auth)."""
    if raw is not None:
        data = raw if isinstance(raw, bytes) else raw.encode()
    elif payload is not None:
        data = json.dumps(payload).encode()
    else:
        data = None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    cred = CREDS[user]
    token = base64.b64encode(f"{cred['key']}:{cred['secret']}".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as resp:
            return ApiResult(resp.status, resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return ApiResult(e.code, e.read().decode("utf-8", "replace"))


DEFAULTS = {
    "vlan_id": "20",
    "description": "Test Net",
    "network": "10.20.0.0",
    "mask": "24",
    "parent_if": "vtnet0",
    "fw_group": "TestGroup",
}


def provision(user="root", **overrides):
    payload = dict(DEFAULTS)
    payload.update(overrides)
    return api(payload, user=user)


def guest(script, check=True, timeout=600):
    """Run a /bin/sh script on the VM as root. Returns stdout (stderr merged)."""
    proc = subprocess.run(SSH_CMD, input=script, capture_output=True, text=True, timeout=timeout)
    out = proc.stdout + proc.stderr
    if check and proc.returncode != 0:
        raise AssertionError(f"guest script failed (rc={proc.returncode}):\n{script}\n--- output ---\n{out}")
    return out


def guest_rc(script, timeout=600):
    proc = subprocess.run(SSH_CMD, input=script, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout + proc.stderr


def guest_php(code, timeout=300):
    """Run PHP inside the OPNsense framework (config.inc + autoloader loaded)."""
    script = (
        "cat > /tmp/npv_t.php <<'NPV_EOF'\n<?php\n"
        "require_once 'config.inc';\nrequire_once 'script/load_phalcon.php';\n"
        "use OPNsense\\Core\\Config;\n"
        f"{code}\nNPV_EOF\nphp /tmp/npv_t.php; rc=$?; rm -f /tmp/npv_t.php; exit $rc\n"
    )
    return guest(script, timeout=timeout)


def config_digest():
    return guest("sha256 -q /conf/config.xml").strip()


def config_xml():
    return ET.fromstring(guest("cat /conf/config.xml"))


def split_list(text):
    return [x for x in re.split(r"[\s,]+", (text or "").strip()) if x]


# ---- config.xml accessors -------------------------------------------------

def interfaces(cfg):
    return {child.tag: child for child in cfg.find("interfaces")}


def interface_by_descr(cfg, descr):
    for name, node in interfaces(cfg).items():
        if (node.findtext("descr") or "") == descr:
            return name, node
    return None, None


def vlans(cfg):
    node = cfg.find("vlans")
    return [] if node is None else node.findall("vlan")


def group_members(cfg, group):
    node = cfg.find("ifgroups")
    for g in ([] if node is None else node.findall("ifgroupentry")):
        if g.findtext("ifname") == group:
            return g.findtext("members") or ""
    return None


def kea_dhcp4(cfg):
    return cfg.find("OPNsense/Kea/dhcp4")


def kea_interfaces(cfg):
    return kea_dhcp4(cfg).findtext("general/interfaces") or ""


def kea_subnets(cfg):
    subnets = kea_dhcp4(cfg).find("subnets")
    return [] if subnets is None else subnets.findall("subnet4")


def kea_subnet(cfg, cidr):
    for s in kea_subnets(cfg):
        if s.findtext("subnet") == cidr:
            return s
    return None


# ---- web UI session -----------------------------------------------------

class UiSession:
    """Logs into the web GUI with a username/password, like a browser."""

    def __init__(self, username="root", password=ROOT_PASSWORD):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=_CTX),
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        self.csrf = None
        page = self.get("/")[1]
        fields = {"usernamefld": username, "passwordfld": password, "login": "1"}
        m = re.search(r'<input type="hidden" name="([^"]+)" value="([^"]+)"', page)
        if m:
            fields[m.group(1)] = m.group(2)
        self.get("/", data=urllib.parse.urlencode(fields).encode())

    def get(self, path, data=None, headers=None, attempts=5):
        """Fetch a page. Full HTML pages that arrive damaged are refetched.

        OPNsense 26.7 intermittently serves large (>~128 KiB) GUI pages with a
        block of the body displaced and the end missing, while the length and
        TLS stay valid. This hits stock pages too (e.g. /ui/interfaces/vlan),
        so it is not the plugin: retry instead of failing on it."""
        for _ in range(attempts):
            code, body, url = self._get(path, data, headers)
            if "<html" not in body[:300].lower() or "</html>" in body[-200:]:
                return code, body, url
        return code, body, url

    def _get(self, path, data=None, headers=None):
        req = urllib.request.Request(BASE + path, data=data)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=120) as resp:
                body = resp.read().decode("utf-8", "replace")
                return resp.status, body, resp.geturl()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), path

    def csrf_token(self, page):
        m = re.search(r"X-CSRFToken['\"]?\s*[:,]\s*['\"]([^'\"]+)['\"]", page)
        return m.group(1) if m else None

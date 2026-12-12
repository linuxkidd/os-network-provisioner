# Test harness

End-to-end tests that run the plugin on a real OPNsense VM (QEMU/KVM, no root
needed) and check both what it reports and what actually happened on the box.

## Requirements

Linux host with `qemu-system-x86_64`, `qemu-img`, `/dev/kvm` access (falls back
to slow emulation without it), `python3`, `ssh`/`scp`, `curl`, `openssl`,
`bunzip2`; optionally Firefox 129+ for the browser tests. About 4 GB of disk in `~/.cache/opnsense-vm`.

## Usage

```sh
tests/vm/vm.sh build      # once: download + verify latest OPNsense nano image, build golden image (~5 min)
tests/vm/vm.sh all        # fresh VM -> deploy src/ -> run tests -> power off
```

While developing, keep a VM up and iterate:

```sh
tests/vm/vm.sh start                  # fresh copy of the golden image
tests/vm/vm.sh deploy                 # copy src/ in, lint PHP, clear menu/ACL caches
tests/vm/vm.sh test                   # whole suite
tests/vm/vm.sh test -k Validation     # a subset (unittest -k pattern)
tests/vm/vm.sh ssh                    # root shell (or: vm.sh ssh 'ifconfig -l')
tests/vm/vm.sh console                # serial console (Ctrl-] detaches)
tests/vm/vm.sh screenshots            # fresh VM, regenerate docs/screenshots (needs Firefox)
tests/vm/vm.sh stop
```

GUI: https://127.0.0.1:10443 (root / opnsense). `KEEP_RUNNING=1 vm.sh all`
leaves the VM up after the run for poking around. `NPV_VERSION=26.1 vm.sh build`
pins a release; see the header of `vm.sh` for the other settings.

Some tests build on state left by earlier ones, so run against a fresh VM
(`vm.sh all`, or `vm.sh stop && vm.sh start && vm.sh deploy`) for reliable
results. A rerun on the same VM will fail the "already exists" style checks.

## What the golden image contains

Built by `vm.sh build` from the stock nano image:

| | |
|---|---|
| Interfaces | LAN `vtnet0` 192.168.1.1/24, WAN `vtnet1` DHCP (QEMU NAT) |
| Access | sshd on, harness key for root; host ports 10022 → :22, 10443 → :443 |
| DHCP | Kea DHCPv4 on LAN (192.168.1.0/24); Dnsmasq disabled |
| Firewall | groups `TestGroup`, `OtherGroup` (member: lan); rule *pass ICMP on TestGroup* |
| API users | `root`; `npv_operator` (gets the plugin privilege on deploy); `npv_nopriv` (no privileges) |

API credentials are in `~/.cache/opnsense-vm/creds.json`.

## What is tested

| Class | Covers |
|---|---|
| `Test01InputValidation` | Strict rejection of bad input, nothing written to config |
| `Test02PreflightConflicts` | Missing group, overlaps with LAN / Kea, descriptions clashing with interface names, keys ("LAN", "wan") or group names |
| `Test03Provision` | Success path: config.xml entries, device up with IP, pf group, Kea listening; duplicates; no-group; group list formatting |
| `Test04EndToEndDhcp` | A real DHCP client in a vnet jail (on an epair trunk) gets a lease on the new VLAN; the TestGroup ICMP rule applies only to group members |
| `Test05ListHandling` | `opt1` vs `opt10` exact-match membership |
| `Test06Concurrency` | Two simultaneous identical requests create one network |
| `Test07KeaRestart` | Kea is running again after each of several provisions (catches the keactrl stop/start race) |
| `Test10ModelIntegration` | Entries are written by OPNsense's MVC models; a broken unrelated entry doesn't block; a model rejection after the VLAN was saved rolls the VLAN back |
| `Test11ParentDropdown` | Parent dropdown endpoint: lists VLAN-capable devices with LAN/WAN labels, hides pseudo/VLAN/bridge devices; server applies the same rules; ACL |
| `Test12BrowserUi` | Headless Firefox runs the page's JavaScript: dropdown filled from the API, default order vtnet0 → LAN → first, refresh keeps the choice, provisioning and errors from the browser (skipped without Firefox) |
| `Test98DeviceSanity` | Refuses a missing or pseudo-device parent, a VLAN device name over 15 chars, or a device name already present; Kea stays up |
| `Test08Acl` | Plugin privilege grants the API and nothing else; no privilege → 403 |
| `Test09WebUi` | Page renders, menu entry, session + CSRF API call |
| `Test99KeaDisabled` | Warning when Kea is off |

## Files

- `vm/vm.sh` — VM lifecycle, deploy, test runner
- `vm/console.py` — serial console driver (used before SSH exists)
- `vm/guest/*.php` — run inside the VM to build the golden image / grant privileges
- `npvlib.py` — API, SSH and config.xml helpers for tests
- `browser.py` — minimal headless-Firefox driver (WebDriver BiDi, stdlib only)
- `vm/screenshots.py` — captures the README screenshots
- `test_provisioner.py` — the suite

## Known platform quirk

On OPNsense 26.7, GUI pages larger than about 128 KiB are intermittently served
with a block of the body displaced and the end cut off (length and TLS still
valid). It affects stock pages (e.g. `/ui/interfaces/vlan`) as much as this
plugin's page, and it also happens when fetching from inside the VM, so it is
not the plugin or the QEMU port forward. The page grows past that size once
several interfaces exist, because the menu lists them. `UiSession.get` refetches
full HTML pages that arrive without `</html>`. The plugin's API responses are
small and unaffected.

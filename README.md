# os-network-provisioner

OPNsense plugin that sets up a complete new network from one form: a VLAN, an
assigned interface with a gateway address, a Kea DHCP subnet, and membership in
a firewall group. Everything is checked before anything is written.

![The Network Provisioner page](docs/screenshots/form.png)

## What it does

For a VLAN ID, a description, a network such as `192.168.30.0/24`, a parent
interface and a firewall group, the plugin:

1. Creates VLAN device `<parent>_vlan<ID>` (for example `vtnet0_vlan30`).
2. Assigns it as the next free `optN` interface, named after the description
   without spaces (`GuestNetwork`), enabled with the first address of the network
   (`192.168.30.1/24`) as gateway.
3. Adds a Kea DHCPv4 subnet with a pool from the second to the last usable address
   (`192.168.30.2` – `192.168.30.254`) and serves DHCP on the new interface.
4. Adds the interface to the firewall group, so the group's rules apply to it.
5. Applies the changes (VLAN, interface, firewall, Kea) and checks that the device
   is up with its address and that Kea is running.

## Requirements

- OPNsense with Kea DHCPv4 as the DHCP server. Tested on OPNsense 26.7. If Kea is
  disabled, the subnet is still added and the result includes a warning.
- The firewall group must already exist (Firewall > Groups); leave the field empty
  to add no group.
- New interfaces have no firewall rules of their own: traffic is governed by the
  group's rules (and floating rules).

## Using it

Open **Interfaces > Network Provisioner**, fill in the form and press
**Provision Network**.

| Field | Rules |
|---|---|
| VLAN ID | 1–4094, not already used on the parent interface |
| Description | Letters, digits, spaces, `_` and `-`, up to 64 characters. Spaces are removed for the interface name, which must not match an existing interface (including `LAN`/`WAN`) or firewall group |
| Network Address | The network address of the subnet, for example `192.168.30.0` for a /24. A host address is refused with a suggestion |
| Subnet Mask (CIDR) | 8–30. Must not overlap an existing interface network or Kea subnet |
| Parent Interface | Devices that can carry a VLAN, labelled with their MAC address and assigned interface. Preselects `vtnet0` when present, otherwise the LAN device. The refresh button reloads the list and keeps your choice. The VLAN device name `<parent>_vlan<ID>` may be at most 15 characters |
| Firewall Group | Name of an existing firewall group, or empty for none |

The result and a log of each step appear below the form:

![A successful run](docs/screenshots/success.png)

If any check fails, nothing is changed and the log lists every problem found:

![A run refused because the network overlaps LAN](docs/screenshots/error.png)

The new network then appears in OPNsense like one set up by hand, for example
under Interfaces > Assignments and in the Kea DHCPv4 subnets:

![The new interface in Interfaces > Assignments](docs/screenshots/assignments.png)

![The new subnet in Services > Kea DHCP > Kea DHCPv4 > Subnets](docs/screenshots/kea-subnets.png)

New interfaces get "Prevent interface removal" (the OPNsense default for new
assignments); clear it on the interface before deleting the interface.

The result is one of:

| Status | Meaning |
|---|---|
| `success` | Saved, applied and verified |
| `partial` | Saved, but applying failed or could not be verified (see the log); apply the change manually or check the system log |
| `failed` | Nothing was changed |

## Permissions

The privilege **Interfaces: Network Provisioner** (System > Access > Users or
Groups) grants the page and its API, and nothing else.

## API

Both endpoints accept OPNsense API keys (basic auth) or a GUI session.

**List VLAN-capable parent interfaces**

```sh
curl -k -u "$KEY:$SECRET" https://firewall/api/networkprovisioner/provision/parents
```

```json
{"status": "ok", "parents": [
  {"device": "vtnet0", "macaddr": "52:54:00:4e:50:01", "ifname": "lan", "interface": "LAN",
   "label": "vtnet0 (52:54:00:4e:50:01) [LAN]"}
]}
```

**Provision a network**

```sh
curl -k -u "$KEY:$SECRET" -H 'Content-Type: application/json' \
  -d '{"vlan_id": "30", "description": "Guest Network", "network": "192.168.30.0",
       "mask": "24", "parent_if": "vtnet0", "fw_group": "Pier_Networks"}' \
  https://firewall/api/networkprovisioner/provision/run
```

```json
{"status": "success", "message": "Provisioning Complete.", "log": ["Setting up Guest Network: ...", "..."]}
```

## How it works

Changes are written through OPNsense's own MVC models (the code behind the GUI
and REST API), so OPNsense's validation applies:

1. Pre-flight checks: input, parent device, VLAN/device/name/network/DHCP overlaps,
   firewall group. Nothing is written if any fail.
2. The VLAN is created with the `Interfaces\Vlan` model and saved.
3. The VLAN device is assigned with the `Interfaces\NetworkInterface` model, the
   Kea subnet is added with the `Kea\KeaDhcpv4` model and the interface is added to
   the firewall group with the `Firewall\Group` model. IPv4 addressing of the new
   interface is still set on the legacy interface entry, which has no model yet.
   If any model rejects its change, the VLAN from step 2 is removed again.
4. The VLAN, interface, firewall and Kea are applied and verified (device has its
   address, Kea is running).

## How to Compile and Install on OPNsense
To install this custom plugin, you will need root SSH access to your OPNsense box to utilize the FreeBSD tools framework.

1. Clone the `os-network-provisioner` repository:
```
pkg install git
git clone https://github.com/linuxkidd/os-network-provisioner.git
```

2. Clone the OPNsense Tools/Ports tree (if not already present):

```
git clone https://github.com/opnsense/tools /usr/tools
git clone https://github.com/opnsense/plugins /usr/plugins
```

3. Move the plugin to the build tree:

```
mv /root/os-network-provisioner /usr/plugins/net/network-provisioner
```

4. Build the package:
```
cd /usr/plugins/net/network-provisioner
make package
```

5. Install the compiled package:

```
pkg install work/pkg/os-network-provisioner-2.0.pkg
```

6. Restart the Web GUI:

```
configctl webgui restart
```

Once the web GUI restarts, log in as an administrator. You will see a new "Network Provisioner" menu item under Interfaces, allowing you to rapidly deploy a new network.

## Testing

`tests/` contains an end-to-end suite that boots the latest OPNsense release in
a local QEMU/KVM VM, installs the plugin from `src/`, and checks the result on
the box (config, interfaces, firewall groups, Kea, a real DHCP lease, and the
page itself in headless Firefox):

```
tests/vm/vm.sh build         # once
tests/vm/vm.sh all
tests/vm/vm.sh screenshots   # regenerate docs/screenshots
```

See [tests/README.md](tests/README.md).

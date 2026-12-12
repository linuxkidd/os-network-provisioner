# os-network-provisioner
OPNsense plugin to simplify network provisioning.

## Assumptions:
1. New VLANs will be created with the template `$parent_vlan$ID`
2. KeaDHCP is used for DHCPv4
3. You're using Firewall Groups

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
the box (config, interfaces, firewall groups, Kea, a real DHCP lease):

```
tests/vm/vm.sh build   # once
tests/vm/vm.sh all
```

See [tests/README.md](tests/README.md).

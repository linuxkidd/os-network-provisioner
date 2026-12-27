<?php
namespace OPNsense\NetworkProvisioner\Api;

use OPNsense\Base\ApiControllerBase;
use OPNsense\Core\Config;
use OPNsense\Core\Backend;

/**
 * Raised when an OPNsense model rejects a change after the VLAN was saved;
 * the details are already in the log, and the VLAN is rolled back.
 */
class ProvisionRollback extends \Exception
{
}

class ProvisionController extends ApiControllerBase
{
    const MASK_MIN = 8;
    const MASK_MAX = 30;
    const IFNAME_MAX = 15;
    const PARENT_RE = '/^[a-zA-Z][a-zA-Z0-9]*$/';

    private function get_net_bounds($ip, $cidr)
    {
        $cidr = (int)$cidr;
        $mask_int = $cidr === 0 ? 0 : (~((1 << (32 - $cidr)) - 1)) & 0xFFFFFFFF;
        $network_int = ip2long($ip) & $mask_int;
        $broadcast_int = $network_int | (~$mask_int & 0xFFFFFFFF);
        return ['start' => $network_int, 'end' => $broadcast_int];
    }

    /**
     * Split a member list on commas and/or whitespace into a clean array.
     */
    private function split_list($str)
    {
        return array_values(array_filter(preg_split('/[\s,]+/', trim((string)$str)), 'strlen'));
    }

    private function result($status, $message, array $log)
    {
        return ["status" => $status, "message" => $message, "log" => $log];
    }

    /**
     * Validate a model, considering only messages for the nodes this request
     * changed ($refs, as model references): problems in unrelated existing
     * entries must not block provisioning. Fields listed in $skip are not
     * checked here. Messages are appended to the log.
     */
    private function validate_model($mdl, $what, &$log, array $refs, array $skip = [])
    {
        $ok = true;
        foreach ($mdl->performValidation() as $msg) {
            $field = $msg->getField();
            if (in_array($field, $skip, true)) {
                continue;
            }
            foreach ($refs as $ref) {
                if ($field === $ref || strpos($field, $ref . '.') === 0) {
                    $log[] = "{$what}: " . $msg->getMessage() . " [{$field}]";
                    $ok = false;
                    break;
                }
            }
        }
        return $ok;
    }

    /**
     * Undo phase 1 (the saved VLAN) after phase 2 failed. Reloading the
     * config discards every unsaved phase 2 change.
     */
    private function rollback_vlan($configObj, $uuid, &$log)
    {
        try {
            $configObj->unlock();
            $configObj->lock();
            $mdl = new \OPNsense\Interfaces\Vlan();
            if ($mdl->vlan->del($uuid)) {
                $mdl->serializeToConfig(false, true);
                $configObj->save();
                $log[] = "Rolled back: removed the VLAN created in this request.";
            }
        } catch (\Throwable $e) {
            $log[] = "FAILED to roll back VLAN {$uuid}: " . $e->getMessage() . " Remove it under Interfaces > Devices > VLAN.";
            syslog(LOG_ERR, "network-provisioner: rollback of VLAN {$uuid} failed: " . $e->getMessage());
        }
    }

    private function unlock_config($configObj)
    {
        if (method_exists($configObj, 'unlock')) {
            $configObj->unlock();
        }
    }

    /**
     * Run a configd action and report whether it appears to have succeeded.
     */
    private function run_configd($backend, $action, &$log)
    {
        $out = $backend->configdRun($action);
        if ($out === null || $out === false || preg_match('/execute error|action not (found|allowed)/i', (string)$out)) {
            $detail = trim((string)$out);
            $log[] = "FAILED: configd '{$action}'" . ($detail !== '' ? ": {$detail}" : " (no response)");
            syslog(LOG_ERR, "network-provisioner: configd '{$action}' failed: " . ($detail !== '' ? $detail : 'no response'));
            return false;
        }
        return true;
    }

    /**
     * Interface details as the system currently sees them (pluginctl -D),
     * keyed by device name. Returns null when the list cannot be read.
     */
    private function system_interfaces($backend)
    {
        $out = $backend->configdRun('interface list ifconfig');
        $list = json_decode((string)$out, true);
        return is_array($list) ? $list : null;
    }

    /**
     * Why a device cannot be a VLAN parent, or null when it can. Mirrors the
     * rules of OPNsense's own VLAN parent field (VlanInterfaceField).
     */
    private function vlan_parent_problem($device, array $details)
    {
        if (preg_match('/^(lo|enc|pflog|pfsync)\d/', $device)) {
            return "is a pseudo-device";
        }
        if (strpos($device, 'bridge') === 0) {
            return "is a bridge";
        }
        if (strpos($device, 'qinq') === 0 || !empty($details['vlan'])) {
            return "is itself a VLAN";
        }
        if (in_array('pointopoint', $details['flags'] ?? [], true)) {
            return "is a point-to-point link";
        }
        if (!preg_match(self::PARENT_RE, $device)) {
            return "has a name this plugin cannot use as a parent";
        }
        return null;
    }

    /**
     * GET /api/networkprovisioner/provision/parents
     * Devices that can carry a VLAN, for the parent interface dropdown.
     */
    public function parentsAction()
    {
        $sys = $this->system_interfaces(new Backend());
        if ($sys === null) {
            return ["status" => "failed", "message" => "Could not read the system interface list.", "parents" => []];
        }

        // device -> [interface key, display name] for assigned devices
        $assigned = [];
        $cfg = Config::getInstance()->object();
        if (isset($cfg->interfaces)) {
            foreach ($cfg->interfaces->children() as $key => $node) {
                if ((string)$node->if !== '') {
                    $name = (string)$node->descr !== '' ? (string)$node->descr : strtoupper($key);
                    $assigned[(string)$node->if] = [$key, $name];
                }
            }
        }

        $parents = [];
        foreach ($sys as $device => $details) {
            if ($this->vlan_parent_problem($device, $details) !== null) {
                continue;
            }
            $mac = $details['macaddr'] ?? '';
            [$ifname, $name] = $assigned[$device] ?? ['', ''];
            $parents[] = [
                "device" => $device,
                "macaddr" => $mac,
                "ifname" => $ifname,
                "interface" => $name,
                "label" => $device . ($mac !== '' ? " ({$mac})" : '') . ($name !== '' ? " [{$name}]" : ''),
            ];
        }
        usort($parents, function ($a, $b) {
            return strnatcmp($a['device'], $b['device']);
        });
        return ["status" => "ok", "parents" => $parents];
    }

    private function kea_process_running()
    {
        exec('/bin/pgrep -qx kea-dhcp4', $unused, $rc);
        return $rc === 0;
    }

    private function wait_for($predicate, $seconds)
    {
        $deadline = microtime(true) + $seconds;
        do {
            if ($predicate()) {
                return true;
            }
            usleep(250000);
        } while (microtime(true) < $deadline);
        return $predicate();
    }

    /**
     * Restart Kea DHCPv4 and confirm it is running.
     *
     * configd's "kea restart" is keactrl stop + start: stop only sends SIGTERM,
     * and start skips launching while the old process is still exiting, which
     * regularly leaves Kea stopped. So stop, wait for the process to be gone,
     * regenerate the service templates (rc.conf.d/kea carries the kea_setup
     * hook that writes kea-dhcp4.conf), then start and wait until it is up.
     */
    private function restart_kea($backend, &$log)
    {
        if (!$this->run_configd($backend, 'kea stop', $log)) {
            return false;
        }
        if (!$this->wait_for(function () {
            return !$this->kea_process_running();
        }, 20)) {
            $log[] = "FAILED: Kea did not stop within 20 seconds.";
            return false;
        }

        $tpl = trim((string)$backend->configdRun('template reload OPNsense/Kea'));
        if ($tpl !== 'OK') {
            $log[] = "FAILED: Kea template generation: " . ($tpl !== '' ? $tpl : 'no response');
            return false;
        }

        for ($attempt = 1; $attempt <= 2; $attempt++) {
            if (!$this->run_configd($backend, 'kea start', $log)) {
                return false;
            }
            if ($this->wait_for(function () {
                return $this->kea_process_running();
            }, 15)) {
                return true;
            }
        }
        $log[] = "FAILED: Kea DHCPv4 is not running after restart; check the Kea log (Services > Kea DHCP > Log File).";
        syslog(LOG_ERR, "network-provisioner: kea-dhcp4 not running after restart");
        return false;
    }

    public function runAction()
    {
        $log = [];

        if (!$this->request->isPost()) {
            return $this->result("failed", "POST required", $log);
        }

        $data = $this->request->getJsonRawBody(true);
        if (!is_array($data)) {
            return $this->result("failed", "Request body must be a JSON object.", $log);
        }

        // Strict input validation: reject rather than silently rewrite.
        $field = function ($key, $default = '') use ($data) {
            $v = $data[$key] ?? $default;
            return is_scalar($v) ? trim((string)$v) : null;
        };
        $vlan_id     = $field('vlan_id');
        $description = $field('description');
        $network     = $field('network');
        $mask        = $field('mask');
        $parent_if   = $field('parent_if', 'vtnet0');
        $fw_group    = $field('fw_group');

        $errors = [];
        if ($vlan_id === null || !preg_match('/^\d{1,4}$/', $vlan_id) || (int)$vlan_id < 1 || (int)$vlan_id > 4094) {
            $errors[] = "VLAN ID must be a number between 1 and 4094.";
        }
        if ($description === null || !preg_match('/^[a-zA-Z0-9 _-]{1,64}$/', $description)) {
            $errors[] = "Description is required and may contain only letters, digits, spaces, '_' and '-' (max 64).";
        }
        if ($network === null || !filter_var($network, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4)) {
            $errors[] = "Network Address must be a valid IPv4 address.";
        }
        if ($mask === null || !preg_match('/^\d{1,2}$/', $mask) || (int)$mask < self::MASK_MIN || (int)$mask > self::MASK_MAX) {
            $errors[] = "Subnet Mask must be a CIDR prefix between " . self::MASK_MIN . " and " . self::MASK_MAX . ".";
        }
        if ($parent_if === null || !preg_match(self::PARENT_RE, $parent_if)) {
            $errors[] = "Parent Interface must be a device name such as 'vtnet0' or 'igb1'.";
        }
        if ($fw_group === null || ($fw_group !== '' && !preg_match('/^[a-zA-Z0-9_-]+$/', $fw_group))) {
            $errors[] = "Firewall Group may contain only letters, digits, '_' and '-' (leave empty for none).";
        }
        if (!empty($errors)) {
            return $this->result("failed", "Invalid input.", $errors);
        }

        $mask = (int)$mask;
        $new_net = $this->get_net_bounds($network, $mask);
        if (ip2long($network) !== $new_net['start']) {
            $suggest = long2ip($new_net['start']) . "/{$mask}";
            return $this->result("failed", "Invalid input.", [
                "{$network} is not the network address for a /{$mask}. Did you mean {$suggest}?"
            ]);
        }

        // 1. IP Math
        $interface_ip = long2ip($new_net['start'] + 1);
        $dhcp_start   = long2ip($new_net['start'] + 2);
        $dhcp_end     = long2ip($new_net['end'] - 1);
        $if_descr     = str_replace(' ', '', $description);
        $vlan_iface_name = "{$parent_if}_vlan{$vlan_id}";

        // FreeBSD interface names are limited to 15 characters (IFNAMSIZ - 1).
        // A longer name cannot be created; the VLAN would be left as "vlanN"
        // and Kea would refuse to start because of the missing device.
        if (strlen($vlan_iface_name) > self::IFNAME_MAX) {
            return $this->result("failed", "Invalid input.", [
                "VLAN device name '{$vlan_iface_name}' is longer than " . self::IFNAME_MAX
                . " characters, which FreeBSD does not allow. Use a shorter parent name or VLAN ID."
            ]);
        }

        $log[] = "Setting up {$description}: {$network}/{$mask} with VLAN {$vlan_id} on {$parent_if}"
            . ($fw_group !== '' ? " and adding to {$fw_group}" : " (no firewall group)");

        $configObj = Config::getInstance();
        $locked = false;
        $vlan_saved = false;
        $vlan_uuid = null;
        $warnings = [];
        $backend = new Backend();

        // Read the live interface list before taking the config lock.
        $sys_ifs = $this->system_interfaces($backend);
        if ($sys_ifs === null) {
            return $this->result("failed", "Could not read the system interface list; nothing was changed.", $log);
        }

        try {
            // Hold the config lock from pre-flight checks through save, so a
            // concurrent change cannot slip in between. lock() also reloads.
            if (method_exists($configObj, 'lock')) {
                $configObj->lock();
                $locked = true;
            }
            $configXML = $configObj->object();

            $error_count = 0;

            // Parent device must exist and be able to carry VLANs (same rules
            // as the parent dropdown, see parentsAction()).
            if (!isset($sys_ifs[$parent_if])) {
                $usable = [];
                foreach ($sys_ifs as $dev => $details) {
                    if ($this->vlan_parent_problem($dev, $details) === null) {
                        $usable[] = $dev;
                    }
                }
                $log[] = "Parent Interface '{$parent_if}' does not exist on this system. Usable: "
                    . implode(', ', $usable) . ".";
                $error_count++;
            } elseif (($why = $this->vlan_parent_problem($parent_if, $sys_ifs[$parent_if])) !== null) {
                $log[] = "Parent Interface '{$parent_if}' cannot carry VLANs: it {$why}.";
                $error_count++;
            }

            // The VLAN device name must be free on the system
            if (isset($sys_ifs[$vlan_iface_name])) {
                $log[] = "Device Overlap: interface '{$vlan_iface_name}' already exists on the system.";
                $error_count++;
            }

            // Check for overlapping VLANs
            if (isset($configXML->vlans->vlan)) {
                foreach ($configXML->vlans->vlan as $v) {
                    if ((string)$v->tag === $vlan_id && (string)$v->if === $parent_if) {
                        $log[] = "VLAN Overlap: VLAN {$v->tag} already exists on {$parent_if}";
                        $error_count++;
                    } elseif ((string)$v->vlanif === $vlan_iface_name) {
                        $log[] = "Device Overlap: VLAN device '{$vlan_iface_name}' is already configured.";
                        $error_count++;
                    }
                }
            }

            // Check interfaces for overlap
            if (isset($configXML->interfaces)) {
                foreach ($configXML->interfaces->children() as $if_id => $if_data) {
                    if ((string)$if_data->if === $vlan_iface_name) {
                        $log[] = "Device Overlap: '{$vlan_iface_name}' is already assigned to interface {$if_id}.";
                        $error_count++;
                    }

                    // Duplicate Description Check. An interface without a
                    // <descr> is shown under its key in upper case ("LAN"),
                    // so the key counts as a name too.
                    $names = [strtolower((string)$if_id)];
                    if (isset($if_data->descr) && (string)$if_data->descr !== '') {
                        $names[] = strtolower((string)$if_data->descr);
                    }
                    if (in_array(strtolower($if_descr), $names, true)) {
                        $log[] = "Interface Description Overlap: '{$if_descr}' is already used by interface {$if_id}.";
                        $error_count++;
                    }

                    // Network Overlap Check (Only process static IPv4 interfaces)
                    if (isset($if_data->ipaddr) && isset($if_data->subnet) && filter_var((string)$if_data->ipaddr, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4)) {
                        $existing_net = $this->get_net_bounds((string)$if_data->ipaddr, (int)$if_data->subnet);

                        // Mathematical Overlap condition: Max(StartA, StartB) <= Min(EndA, EndB)
                        if (max($new_net['start'], $existing_net['start']) <= min($new_net['end'], $existing_net['end'])) {
                            $conflict_descr = isset($if_data->descr) ? (string)$if_data->descr : $if_id;
                            $log[] = "Network Overlap: {$network}/{$mask} conflicts with existing interface '{$conflict_descr}' (" . (string)$if_data->ipaddr . "/" . (string)$if_data->subnet . ").";
                            $error_count++;
                        }
                    }
                }
            }

            // Check for Kea DHCP Range overlaps
            if (isset($configXML->OPNsense->Kea->dhcp4->subnets->subnet4)) {
                foreach ($configXML->OPNsense->Kea->dhcp4->subnets->subnet4 as $kea_subnet) {
                    $subnet_str = (string)$kea_subnet->subnet; // Format: "192.168.1.0/24"
                    $parts = explode('/', $subnet_str);

                    if (count($parts) === 2 && filter_var($parts[0], FILTER_VALIDATE_IP, FILTER_FLAG_IPV4)) {
                        $existing_kea = $this->get_net_bounds($parts[0], (int)$parts[1]);

                        if (max($new_net['start'], $existing_kea['start']) <= min($new_net['end'], $existing_kea['end'])) {
                            $log[] = "DHCP Overlap: {$network}/{$mask} conflicts with existing Kea subnet '{$subnet_str}'.";
                            $error_count++;
                        }
                    }
                }
            }

            // An interface name must not equal a firewall group name
            if (isset($configXML->ifgroups->ifgroupentry)) {
                foreach ($configXML->ifgroups->ifgroupentry as $group) {
                    if (strtolower((string)$group->ifname) === strtolower($if_descr)) {
                        $log[] = "Interface Description Overlap: '{$if_descr}' is the name of a firewall group.";
                        $error_count++;
                    }
                }
            }

            // Firewall group must exist if one was requested
            if ($fw_group !== '') {
                $group_found = false;
                if (isset($configXML->ifgroups->ifgroupentry)) {
                    foreach ($configXML->ifgroups->ifgroupentry as $group) {
                        if ((string)$group->ifname === $fw_group) {
                            $group_found = true;
                            break;
                        }
                    }
                }
                if (!$group_found) {
                    $log[] = "Firewall Group '{$fw_group}' does not exist. Create it first or leave the field empty.";
                    $error_count++;
                }
            }

            if ($error_count) {
                return $this->result("failed", "{$error_count} problem(s) found; nothing was changed.", $log);
            }

            // Kea enabled check (warning only)
            $kea_enabled = (string)($configXML->OPNsense->Kea->dhcp4->general->enabled ?? '') === '1';
            if (!$kea_enabled) {
                $warnings[] = "WARNING: Kea DHCPv4 is not enabled; the subnet is configured but will not serve leases until Kea is enabled.";
            }

            /*
             * Writes go through OPNsense's MVC models, the same code paths as
             * the GUI and REST API, so their validation applies and the
             * stored format is exactly what the rest of the system expects.
             *
             * Phase 1 saves the VLAN on its own: an interface can only be
             * assigned to a device the system already knows, and the list of
             * assignable devices is read from the saved configuration.
             */

            // Phase 1: VLAN device
            $vlanMdl = new \OPNsense\Interfaces\Vlan();
            $vlan = $vlanMdl->vlan->Add();
            $vlan->if = $parent_if;
            $vlan->tag = $vlan_id;
            $vlan->pcp = '0';
            $vlan->descr = $description;
            $vlan->vlanif = $vlan_iface_name;
            $vlan_uuid = $vlan->getAttribute('uuid');
            if (!$this->validate_model($vlanMdl, 'VLAN', $log, [$vlan->__reference])) {
                return $this->result("failed", "The VLAN was rejected by OPNsense; nothing was changed.", $log);
            }
            $vlanMdl->serializeToConfig(false, true);
            $configObj->save();
            $vlan_saved = true;
            $log[] = "Created VLAN {$vlan_id} on {$parent_if} ({$vlan_iface_name}).";

            // Re-take the lock and reload, so phase 2 works on the saved state.
            $configObj->unlock();
            $configObj->lock();

            // Phase 2a: assign the VLAN device to a new logical interface
            $ifMdl = new \OPNsense\Interfaces\NetworkInterface();
            $assign = $ifMdl->interface->Add();
            $assign->if = $vlan_iface_name;
            $assign->descr = $if_descr;
            // The device list behind the "if" field comes from a configd
            // action cached for 30 seconds, so the VLAN saved a moment ago
            // may not be in it yet. The pre-flight checks already ensured the
            // device is new and assigned nowhere, so skip that field here.
            if (!$this->validate_model($ifMdl, 'Interface assignment', $log, [$assign->__reference], [$assign->__reference . '.if'])) {
                throw new ProvisionRollback("The interface assignment was rejected by OPNsense.");
            }
            $ifMdl->serializeToConfig(false, true);

            $logical_if_name = null;
            foreach ($configObj->object()->interfaces->children() as $key => $node) {
                if ((string)$node->if === $vlan_iface_name) {
                    $logical_if_name = $key;
                    break;
                }
            }
            if ($logical_if_name === null) {
                throw new ProvisionRollback("The new interface assignment was not found after saving it.");
            }

            // IPv4 addressing has no MVC model yet: set it on the legacy node.
            $ifnode = $configObj->object()->interfaces->$logical_if_name;
            $ifnode->enable = '1';
            $ifnode->ipaddr = $interface_ip;
            $ifnode->subnet = (string)$mask;
            $log[] = "Assigned {$vlan_iface_name} as {$logical_if_name} ({$if_descr}) with {$interface_ip}/{$mask}.";

            // The models below validate interface references against the
            // in-memory config, so they are created after the assignment.

            // Phase 2b: Kea DHCPv4 subnet, and serve DHCP on the new interface
            $kea = new \OPNsense\Kea\KeaDhcpv4();
            $kea_ifaces = $this->split_list((string)$kea->general->interfaces);
            if (!in_array($logical_if_name, $kea_ifaces, true)) {
                $kea_ifaces[] = $logical_if_name;
                $kea->general->interfaces = implode(',', $kea_ifaces);
            }
            $subnet = $kea->subnets->subnet4->Add();
            $subnet->subnet = "{$network}/{$mask}";
            $subnet->pools = "{$dhcp_start}-{$dhcp_end}";
            $subnet->description = $description;
            // Identify clients by MAC address rather than client-id
            $subnet->{'match-client-id'} = '0';
            // Auto collect option data. OPNsense only collects the values when a
            // subnet is saved in its own Kea page, so fill in the same ones here.
            $subnet->option_data_autocollect = '1';
            $subnet->option_data->routers = $interface_ip;
            $subnet->option_data->domain_name_servers = $interface_ip;
            $subnet->option_data->ntp_servers = $interface_ip;
            $subnet->option_data->domain_name = (string)$configXML->system->domain;
            if (!$this->validate_model($kea, 'Kea DHCPv4', $log, [$subnet->__reference, $kea->general->interfaces->__reference])) {
                throw new ProvisionRollback("The Kea DHCP subnet was rejected by OPNsense.");
            }

            // Phase 2c: firewall group membership
            $groups = null;
            if ($fw_group !== '') {
                $groups = new \OPNsense\Firewall\Group();
                $group_refs = [];
                foreach ($groups->ifgroupentry->iterateItems() as $entry) {
                    if ((string)$entry->ifname === $fw_group) {
                        $group_refs[] = $entry->__reference;
                        $members = $this->split_list((string)$entry->members);
                        if (!in_array($logical_if_name, $members, true)) {
                            $members[] = $logical_if_name;
                            $entry->members = implode(',', $members);
                        }
                    }
                }
                if (!$this->validate_model($groups, 'Firewall group', $log, $group_refs)) {
                    throw new ProvisionRollback("The firewall group change was rejected by OPNsense.");
                }
            }

            $kea->serializeToConfig(false, true);
            $log[] = "Added Kea DHCP subnet {$network}/{$mask} with pool {$dhcp_start}-{$dhcp_end}.";
            if ($groups !== null) {
                $groups->serializeToConfig(false, true);
                $log[] = "Added {$logical_if_name} to firewall group '{$fw_group}'.";
            }
            $configObj->save();
            $log[] = "Configuration saved.";
        } catch (\Throwable $e) {
            $expected = $e instanceof ProvisionRollback;
            if (!$expected) {
                syslog(LOG_ERR, "network-provisioner: " . $e->getMessage() . " @ " . $e->getFile() . ":" . $e->getLine());
                $log[] = "Exception: " . $e->getMessage();
            }
            if ($vlan_saved) {
                $this->rollback_vlan($configObj, $vlan_uuid, $log);
            }
            return $this->result(
                "failed",
                ($expected ? $e->getMessage() : "Provisioning aborted: " . $e->getMessage()) . " Nothing was changed.",
                $log
            );
        } finally {
            if ($locked) {
                $this->unlock_config($configObj);
            }
        }

        // 4. Trigger Backend Daemons via configd (outside the config lock,
        //    since these scripts may need to read or write config.xml)
        $failed_steps = [];
        try {
            $steps = [
                "interface vlan configure"                 => "VLAN devices configured.",
                "interface reconfigure {$logical_if_name}" => "Logical interface {$logical_if_name} brought up.",
            ];
            foreach ($steps as $action => $ok_msg) {
                if ($this->run_configd($backend, $action, $log)) {
                    $log[] = $ok_msg;
                } else {
                    $failed_steps[] = $action;
                }
            }

            // configd reports OK even when the device could not be created,
            // so confirm the device exists and carries the gateway address.
            $now = $this->system_interfaces($backend);
            $addrs = array_column($now[$vlan_iface_name]['ipv4'] ?? [], 'ipaddr');
            if (!isset($now[$vlan_iface_name])) {
                $log[] = "FAILED: device {$vlan_iface_name} does not exist after configuration.";
                $failed_steps[] = "VLAN device";
            } elseif (!in_array($interface_ip, $addrs, true)) {
                $log[] = "FAILED: device {$vlan_iface_name} exists but does not have {$interface_ip}.";
                $failed_steps[] = "interface address";
            } else {
                $log[] = "Verified {$vlan_iface_name} is up with {$interface_ip}/{$mask}.";
            }

            if ($this->run_configd($backend, "filter reload", $log)) {
                $log[] = "Firewall rules reloaded.";
            } else {
                $failed_steps[] = "filter reload";
            }

            if ($kea_enabled) {
                if ($this->restart_kea($backend, $log)) {
                    $log[] = "Kea DHCP daemon restarted and running.";
                } else {
                    $failed_steps[] = "Kea DHCP";
                }
            } else {
                $log[] = "Kea DHCPv4 is disabled; not restarting it.";
            }
        } catch (\Throwable $e) {
            syslog(LOG_ERR, "network-provisioner: " . $e->getMessage() . " @ " . $e->getFile() . ":" . $e->getLine());
            $log[] = "Exception: " . $e->getMessage();
            $failed_steps[] = "backend";
        }

        $log = array_merge($log, $warnings);

        if (!empty($failed_steps)) {
            return $this->result(
                "partial",
                "Configuration was saved, but applying it failed (" . implode(', ', $failed_steps) . "). Apply the changes manually or check the system log.",
                $log
            );
        }

        return $this->result("success", "Provisioning Complete.", $log);
    }
}

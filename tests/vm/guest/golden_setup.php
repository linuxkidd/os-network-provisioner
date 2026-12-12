<?php
/*
 * Stage 2 guest setup, run over SSH once to build the "golden" test image.
 *
 * Puts the box into the state the plugin assumes (README "Assumptions"):
 *   - Kea DHCPv4 is the DHCP server (enabled on LAN, with a LAN subnet);
 *     Dnsmasq (the 26.x default DHCP/DNS forwarder) is turned off.
 *   - Firewall groups exist: TestGroup and OtherGroup (each with LAN as member,
 *     since the MVC group model requires at least one member).
 *   - API key for root, plus two unprivileged API users used for ACL tests:
 *       npv_operator  (granted the plugin's privilege at deploy time)
 *       npv_nopriv    (no privileges at all)
 *
 * Phases (run in order, see vm.sh):
 *   php golden_setup.php base    -> prints JSON with the generated API credentials
 *   configctl interface invoke registration
 *   php golden_setup.php rules   -> adds a "pass ICMP on TestGroup" filter rule
 */
require_once 'config.inc';
require_once 'script/load_phalcon.php';

use OPNsense\Core\Config;

function fail($msg)
{
    fwrite(STDERR, "golden_setup: {$msg}\n");
    exit(1);
}

function validate_or_die($mdl, $what)
{
    $msgs = [];
    foreach ($mdl->performValidation() as $m) {
        $msgs[] = $m->getField() . ': ' . $m->getMessage();
    }
    if (!empty($msgs)) {
        fail("{$what} validation failed:\n  " . implode("\n  ", $msgs));
    }
}

$phase = $argv[1] ?? 'base';

Config::getInstance()->lock();

if ($phase === 'rules') {
    /* Run in a fresh process after `configctl interface invoke registration`,
     * which is what makes the groups valid interface choices for rules. */
    /* Pass ICMP on TestGroup: lets the tests prove pf honours the group membership
     * the plugin writes (ping works only if the new interface is in the group). */
    $filter = new \OPNsense\Firewall\Filter();
    $have_rule = false;
    foreach ($filter->rules->rule->iterateItems() as $r) {
        if ((string)$r->description === 'npv-test: icmp on TestGroup') {
            $have_rule = true;
        }
    }
    if (!$have_rule) {
        $r = $filter->rules->rule->Add();
        $r->enabled = '1';
        $r->action = 'pass';
        $r->interface = 'TestGroup';
        $r->direction = 'in';
        $r->ipprotocol = 'inet';
        $r->protocol = 'ICMP';
        $r->source_net = 'any';
        $r->destination_net = 'any';
        $r->description = 'npv-test: icmp on TestGroup';
    }
    validate_or_die($filter, 'Filter');
    $filter->serializeToConfig(false, true);
    Config::getInstance()->save();
    Config::getInstance()->unlock();
    echo "{}\n";
    exit(0);
}

/* Dnsmasq off (it would otherwise also bind DHCP on LAN) */
$dnsmasq = new \OPNsense\Dnsmasq\Dnsmasq();
$dnsmasq->enable = '0';
validate_or_die($dnsmasq, 'Dnsmasq');
$dnsmasq->serializeToConfig(false, true);

/* Kea DHCPv4 on LAN */
$kea = new \OPNsense\Kea\KeaDhcpv4();
$kea->general->enabled = '1';
$kea->general->interfaces = 'lan';
$have_lan = false;
foreach ($kea->subnets->subnet4->iterateItems() as $s) {
    if ((string)$s->subnet === '192.168.1.0/24') {
        $have_lan = true;
    }
}
if (!$have_lan) {
    $s = $kea->subnets->subnet4->Add();
    $s->subnet = '192.168.1.0/24';
    $s->pools = '192.168.1.100-192.168.1.199';
    $s->description = 'LAN';
}
validate_or_die($kea, 'Kea');
$kea->serializeToConfig(false, true);

/* Firewall groups */
$groups = new \OPNsense\Firewall\Group();
$existing = [];
foreach ($groups->ifgroupentry->iterateItems() as $g) {
    $existing[] = (string)$g->ifname;
}
foreach (['TestGroup', 'OtherGroup'] as $name) {
    if (!in_array($name, $existing, true)) {
        $g = $groups->ifgroupentry->Add();
        $g->ifname = $name;
        $g->members = 'lan';
        $g->descr = "network-provisioner test group";
    }
}
validate_or_die($groups, 'Firewall groups');
$groups->serializeToConfig(false, true);


/* Users + API keys */
$users = new \OPNsense\Auth\User();
$creds = [];

$root = $users->getUserByName('root');
$k = $root->apikeys->add();
$creds['root'] = ['key' => $k['key'], 'secret' => $k['secret']];

foreach (['npv_operator', 'npv_nopriv'] as $name) {
    $u = $users->getUserByName($name);
    if ($u === null) {
        $u = $users->user->Add();
        $u->name = $name;
        $u->scope = 'user';
        $u->descr = 'network-provisioner test user';
        $u->password = $users->generatePasswordHash('npv-test-' . $name);
    }
    $k = $u->apikeys->add();
    $creds[$name] = ['key' => $k['key'], 'secret' => $k['secret']];
}
validate_or_die($users, 'Users');
$users->serializeToConfig(false, true);

Config::getInstance()->save();
Config::getInstance()->unlock();

echo json_encode($creds, JSON_PRETTY_PRINT) . "\n";

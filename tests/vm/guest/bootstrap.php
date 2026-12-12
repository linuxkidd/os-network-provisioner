<?php
/*
 * Stage 1 guest setup, run over the serial console on a fresh image.
 * Enables sshd (root login) and installs the harness public key for root.
 * Usage: php bootstrap.php /path/to/id.pub
 */
require_once 'config.inc';
require_once 'script/load_phalcon.php';

use OPNsense\Core\Config;

$pub = trim(file_get_contents($argv[1]));
if ($pub === '') {
    fwrite(STDERR, "empty public key\n");
    exit(1);
}

Config::getInstance()->lock();

$users = new \OPNsense\Auth\User();
$root = $users->getUserByName('root');
$root->authorizedkeys = $pub;
$users->serializeToConfig(false, true);

$cfg = Config::getInstance()->object();
$cfg->system->ssh->enabled = 'enabled';
$cfg->system->ssh->permitrootlogin = '1';
$cfg->system->ssh->passwordauth = '1';

Config::getInstance()->save();
echo "bootstrap: config saved\n";

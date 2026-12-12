<?php
/*
 * Grant a privilege to a local user (used by `vm.sh deploy`, after the
 * plugin's ACL.xml is installed so the privilege name exists).
 * Usage: php grant_priv.php USERNAME PRIVILEGE
 */
require_once 'config.inc';
require_once 'script/load_phalcon.php';

use OPNsense\Core\Config;

[$user, $priv] = [$argv[1] ?? '', $argv[2] ?? ''];
Config::getInstance()->lock();
$mdl = new \OPNsense\Auth\User();
$u = $mdl->getUserByName($user);
if ($u === null) {
    fwrite(STDERR, "grant_priv: no such user {$user}\n");
    exit(1);
}
$privs = array_filter(explode(',', (string)$u->priv));
if (!in_array($priv, $privs, true)) {
    $privs[] = $priv;
    $u->priv = implode(',', $privs);
}
$errors = [];
foreach ($mdl->performValidation() as $m) {
    $errors[] = $m->getField() . ': ' . $m->getMessage();
}
if ($errors) {
    fwrite(STDERR, "grant_priv: " . implode("; ", $errors) . "\n");
    exit(1);
}
$mdl->serializeToConfig(false, true);
Config::getInstance()->save();
Config::getInstance()->unlock();

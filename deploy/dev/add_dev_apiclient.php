<?php
/** One-off dev helper: создать API-клиента локального GLPI (GLPI сам зашифрует токен).
 *  Запуск: docker exec dev-glpi-1 php /tmp/add_dev_apiclient.php */
define('GLPI_ROOT', '/var/www/glpi');
include GLPI_ROOT . '/inc/includes.php';

$client = new APIClient();
$id = $client->add([
    'name'              => 'dev-assist-orm',
    'is_active'         => 1,
    'entities_id'       => 0,
    'is_recursive'      => 1,
    'ipv4_range_start'  => 0,
    'ipv4_range_end'    => 4294967295,
    'app_token'         => 'devapptoken1234567890',
]);
echo $id ? "OK: apiclient id={$id}\n" : "FAIL: " . json_encode($client->getErrors()) . "\n";

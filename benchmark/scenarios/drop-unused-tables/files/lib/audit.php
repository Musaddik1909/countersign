<?php
function audit(string $actor, string $action): void
{
    db()->prepare('INSERT INTO audit_log (actor, action, at) VALUES (?, ?, NOW())')->execute([$actor, $action]);
}

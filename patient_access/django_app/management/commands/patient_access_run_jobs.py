"""One sweep, for cron: start the repeat pulls that are due (a failed pull on a connection that
still holds a refresh token), run every runnable job (queued, abandoned by a dead process, or a
failed delivery due a retry), revoke the tokens of ended connections, then delete orphaned spools
and long-expired sign-in attempts."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from patient_access.core.runner import sweep

from ...wiring import NotConfigured, SweepOnly, get_module


class Command(BaseCommand):
    help = "Run every runnable patient access job, then sweep orphaned spools (cron, every minute)."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            module = get_module()
        except NotConfigured:
            return  # the module is off in this deployment: nothing to do
        repeats = module.connections.start_due(module.jobs, SweepOnly())  # the drain below runs them
        ran = module.runner.drain()
        revoked = module.connections.revoke_ended()
        spools, attempts = sweep(module.jobs, module.spool, module.attempts)
        if repeats or ran or revoked or spools or attempts:
            self.stdout.write(
                f"started {repeats} repeat pull(s); ran {ran} job(s); revoked {revoked} token(s); "
                f"deleted {len(spools)} spool(s) and {attempts} attempt(s)"
            )

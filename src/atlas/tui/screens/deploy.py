"""Deploy — preflight, typed confirmation, live stream, verification.

The screen only orchestrates UI; every command goes through the
DeployOrchestrator's gate.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, ClassVar

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Footer, ListItem, ListView, Static

from atlas.deploy.orchestrator import DeployError, Preflight
from atlas.tui.safe import plain
from atlas.tui.widgets.confirm import TypedConfirm
from atlas.tui.widgets.stream_log import StreamLog

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from atlas.app import AtlasApp


class DeployScreen(Screen):
    DEFAULT_CSS = """
    DeployScreen #picker { width: 28; border: round $primary 60%; }
    DeployScreen #right { border: round $primary 60%; }
    DeployScreen #preflight { height: auto; max-height: 12; padding: 0 1; }
    DeployScreen #stream { min-height: 10; }
    """

    BINDINGS: ClassVar = [
        ("escape", "back", "Back"),
        ("d", "deploy", "Deploy"),
        ("r", "rollback", "Rollback"),
        ("c", "copy_output", "Copy"),
    ]

    def action_back(self) -> None:
        # Leaving the screen would cancel the worker and kill the remote
        # deploy mid-flight — the screen is locked until it finishes.
        if self._deploying:
            self.notify(
                "deploy in progress — wait for verification to finish",
                severity="warning",
                timeout=4,
            )
            return
        self.app.pop_screen()

    def action_copy_output(self) -> None:
        from atlas.tui.clipboard import copy_text

        copy_text(self, self.query_one("#stream", StreamLog).text, "deploy output")

    def __init__(self) -> None:
        super().__init__()
        self._preflight: Preflight | None = None
        self._deploying = False

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield ListView(id="picker")
            with Vertical(id="right"):
                yield Static("select an app to run preflight", id="preflight")
                yield StreamLog(id="stream")
        yield Footer()

    @property
    def atlas(self) -> AtlasApp:
        return self.app  # type: ignore[return-value]

    def on_mount(self) -> None:
        picker = self.query_one("#picker", ListView)
        if self.atlas.config:
            for name in self.atlas.config.apps:
                picker.append(ListItem(Static(plain(name)), name=name))
            if self.atlas.config.apps:
                picker.index = 0  # preflight the first app straight away
        picker.focus()
        stream = self.query_one("#stream", StreamLog)
        profile = self.atlas.profile
        stream.set_flush_period(0 if profile.name == "standard" else 2.0)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        # The old preflight belongs to the old app: drop it now, so d can never
        # deploy the app that was highlighted before this one.
        self._preflight = None
        if not self._deploying:
            self.run_worker(self._run_preflight(), exclusive=True, group="preflight")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        # Enter on an app means "deploy this"; the typed confirmation still gates it.
        self.action_deploy()

    def _selected_app(self) -> str | None:
        item = self.query_one("#picker", ListView).highlighted_child
        return item.name if item else None

    async def _run_preflight(self) -> None:
        rt = self.atlas.runtime
        app_name = self._selected_app()
        if rt is None or rt.deployer is None or app_name is None:
            return
        widget = self.query_one("#preflight", Static)
        widget.update(plain(f"preflight for {app_name}…"))
        try:
            pf = await rt.deployer.preflight(app_name)
        except (DeployError, Exception) as e:
            if self._selected_app() == app_name:
                widget.update(plain(f"preflight failed: {e}"))
                self._preflight = None
            return
        if self._selected_app() != app_name:
            return  # the highlight moved on while this ran; its own preflight owns the panel
        self._preflight = pf
        drift = {
            True: "✓ deployed sha matches origin",
            False: "▲ origin has newer commits",
            None: "sha comparison unavailable",
        }[pf.up_to_date]
        lines = [
            f"app       {pf.app}   (host {pf.host}, path {pf.path})",
            f"command   {pf.command}",
            f"deployed  {pf.deployed_sha or 'unknown'}",
            f"origin    {pf.remote_sha or 'unknown'}",
            drift,
        ]
        if pf.open_incidents:
            lines.append(f"▲ open incidents: {'; '.join(pf.open_incidents[:3])}")
        lines.append("press d to deploy")
        widget.update(plain("\n".join(lines)))

    # ── actions ──────────────────────────────────────────────────────

    def action_deploy(self) -> None:
        if not self._ready_to_mutate():
            return
        pf = self._preflight
        assert pf is not None
        detail = (
            f"host {pf.host}\npath {pf.path}\ncommand {pf.command}\n"
            f"sha {_short(pf.deployed_sha)} → {_short(pf.remote_sha)}"
        )
        if pf.open_incidents:
            detail += f"\n▲ {len(pf.open_incidents)} open incident(s) on this app"

        def on_confirm(phrase: str | None) -> None:
            if phrase is not None:
                self.run_worker(self._deploy(pf.app, phrase), exclusive=True, group="deploy")

        self.app.push_screen(
            TypedConfirm(f"Deploy {pf.app}", detail, required_phrase=pf.app), on_confirm
        )

    def action_rollback(self) -> None:
        pf = self._preflight
        rt = self.atlas.runtime
        if not self._ready_to_mutate() or pf is None or rt is None:
            return
        self.run_worker(self._offer_rollback(pf), exclusive=True, group="deploy")

    def _ready_to_mutate(self) -> bool:
        """Say why d/r can't act yet instead of ignoring the key."""
        if self._deploying:
            self.notify(
                "the last deploy is still running or verifying, wait for its result",
                severity="warning",
                timeout=4,
            )
            return False
        if self._preflight is None:
            app_name = self._selected_app()
            self.notify(
                f"preflight for {app_name} is still running" if app_name else "select an app first",
                timeout=3,
            )
            return False
        return True

    async def _offer_rollback(self, pf: Preflight) -> None:
        rt = self.atlas.runtime
        assert rt is not None and rt.deployer is not None
        last = await rt.deployer.audit.last_for_app(pf.app)
        sha = last["git_sha_before"] if last else None
        if not sha:
            self.notify("no previous deploy recorded — nothing to roll back to", timeout=4)
            return
        detail = (
            f"Redeploy PREVIOUS commit {sha[:7]} on {pf.host}.\n"
            f"⚠ database migrations are NOT reversed.\n"
            f"command: git checkout {sha[:7]} && {pf.command}"
        )

        def on_confirm(phrase: str | None) -> None:
            if phrase is not None:
                self.run_worker(
                    self._deploy(pf.app, phrase, checkout_sha=sha),
                    exclusive=True,
                    group="deploy",
                )

        self.app.push_screen(
            TypedConfirm(f"Rollback {pf.app}", detail, required_phrase=pf.app), on_confirm
        )

    async def _deploy(self, app_name: str, phrase: str, checkout_sha: str | None = None) -> None:
        rt = self.atlas.runtime
        if rt is None or rt.deployer is None:
            return
        stream = self.query_one("#stream", StreamLog)
        self._deploying = True
        self.query_one("#preflight", Static).update(
            plain(f"deploying {app_name}… the screen unlocks once verification finishes")
        )
        try:
            async for line in rt.deployer.deploy(app_name, phrase, checkout_sha=checkout_sha):
                if self.is_mounted:
                    stream.push(line)
        except DeployError as e:
            stream.push(f"✖ {e}")
        except Exception as e:
            # Anything else must end this deploy's stream, not the whole app.
            log.exception("deploy of %s stopped", app_name)
            stream.push(f"✖ deploy stopped: {e}")
        finally:
            self._deploying = False
            # the screen may be gone if the worker was cancelled from outside
            if self.is_mounted:
                stream.finish()
                # Clicking into the output to scroll it moves focus there, and the
                # arrow keys then scroll the log instead of choosing the next app.
                self.query_one("#picker", ListView).focus()
                self.notify(f"{app_name} deploy finished, pick the next app", timeout=4)
                await self._run_preflight()


def _short(sha: str | None) -> str:
    return sha[:7] if sha else "unknown"

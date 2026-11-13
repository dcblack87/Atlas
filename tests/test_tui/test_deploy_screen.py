"""Deploy screen: after one deploy, the next app can be deployed straight away."""

import asyncio
from pathlib import Path

from atlas.app import AtlasApp
from atlas.config import load_config
from atlas.deploy.orchestrator import Preflight
from atlas.tui.screens.deploy import DeployScreen
from atlas.tui.widgets.confirm import TypedConfirm
from atlas.tui.widgets.stream_log import StreamLog

REPO_ROOT = Path(__file__).parent.parent.parent


class FakeDeployer:
    def __init__(self) -> None:
        self.deployed: list[str] = []

    async def preflight(self, app: str) -> Preflight:
        await asyncio.sleep(0.01)
        return Preflight(app, "web-1", "/srv/app", "./deploy.sh", "a" * 40, "b" * 40)

    async def deploy(self, app: str, phrase: str, checkout_sha: str | None = None):
        self.deployed.append(app)
        for i in range(3):
            await asyncio.sleep(0.01)
            yield f"{app} step {i}"


async def _deploy_highlighted(pilot, screen: DeployScreen) -> None:
    await pilot.press("d")
    await pilot.pause()
    assert isinstance(pilot.app.screen, TypedConfirm)
    await pilot.press(*screen._selected_app(), "enter")
    await pilot.pause(0.3)


async def test_second_deploy_after_first_finishes() -> None:
    app = AtlasApp(load_config(REPO_ROOT / "atlas.example.toml"), demo=True)
    async with app.run_test() as pilot:
        await pilot.pause(0.5)
        deployer = FakeDeployer()
        app.runtime.deployer = deployer  # type: ignore[union-attr]
        screen = DeployScreen()
        app.push_screen(screen)
        await pilot.pause(0.2)
        first = screen._selected_app()
        assert first is not None  # the first app is preflighted on entry
        await _deploy_highlighted(pilot, screen)

        # reading the output moves focus into the log...
        screen.query_one("#stream", StreamLog).focus()
        await _deploy_highlighted(pilot, screen)  # (redeploy, same app)
        # ...but once a deploy finishes the arrows choose apps again
        await pilot.press("down")
        await pilot.pause(0.2)
        second = screen._selected_app()
        assert second != first
        await _deploy_highlighted(pilot, screen)
        assert deployer.deployed == [first, first, second]

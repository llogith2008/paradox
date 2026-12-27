"""Stage 4 verification tests: Chrome CDP manager, DOM-ID grounding, and WhatsApp ARIA locators."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from paradox.research.cdp_session import ChromeCDPManager
from paradox.research.interactive_browser import actions_require_confirmation


def test_stage4_cdp_manager_and_dom_confirmation(tmp_path: Path) -> None:
    mgr = ChromeCDPManager(port=9222, profile_dir=tmp_path / "cdp")
    assert mgr.cdp_url == "http://127.0.0.1:9222"

    # Non-reachable CDP returns clean False without crashing
    with patch("paradox.research.cdp_session.httpx.AsyncClient.get", side_effect=OSError("refused")):
        ok, err = asyncio.run(mgr.ensure_connected(launch_if_needed=False))
    assert ok is False
    assert "9222" in err

    # Confirmation gate catches ARIA name/target_id sensitive actions
    assert actions_require_confirmation([{"action": "click", "target_id": "j4", "name": "Submit Order"}]) is True
    assert actions_require_confirmation([{"action": "click", "target_id": "j2", "name": "Next Page"}]) is False

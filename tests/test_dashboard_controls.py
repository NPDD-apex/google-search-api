"""Static checks for dashboard controls that are easy to regress."""
from __future__ import annotations

from pathlib import Path


DASHBOARD = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "ai_mode_mcp"
    / "handlers"
    / "dashboard.html"
)


def test_admin_password_has_view_toggle():
    html = DASHBOARD.read_text(encoding="utf-8")
    assert 'id="stPass"' in html
    assert 'id="stPassEye"' in html
    assert "togglePassword('stPass', this)" in html
    assert "input.type = show ? 'text' : 'password'" in html
    assert "aria-pressed" in html
    assert "resetPasswordVisibility('stPass', 'stPassEye')" in html


def test_worker_management_controls_are_wired():
    html = DASHBOARD.read_text(encoding="utf-8")
    assert 'id="workerSize"' in html
    assert 'id="workerAutoPrewarm"' in html
    assert "/admin/api/workers/scale" in html
    assert "/admin/api/workers/restart" in html
    assert "/admin/api/workers/prewarm" in html
    assert "function scaleWorkers()" in html
    assert "function restartWorker(" in html
    assert "function prewarmWorkers()" in html

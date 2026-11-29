"""Opt-in Chromium smoke test against the real Results shell and installed catalog."""

import os
import subprocess
from pathlib import Path

import pytest
from ear_api.app import create_app

from .conftest import settings, tcp_server
from .test_installed_module_directory import _install


def test_installed_settings_adapter_mounts_on_its_results_deep_link(tmp_path, monkeypatch):
    if os.environ.get("EAR_WORKSPACE_BROWSER") != "1":
        pytest.skip("set EAR_WORKSPACE_BROWSER=1 to run the Chromium settings smoke test")
    chrome = os.environ.get("EAR_CHROME")
    if not chrome:
        candidates = sorted(
            (Path.home() / ".cache/ms-playwright").glob(
                "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
            )
        )
        if not candidates:
            pytest.skip("Chromium headless shell unavailable; set EAR_CHROME")
        chrome = str(candidates[-1])

    monkeypatch.setattr("ear_api.module_manifests._PACKAGE_DIR", tmp_path)
    package = _install(
        tmp_path,
        "reports_demo",
        "application",
        config={
            "page_size": {
                "type": "integer",
                "label": "Private field declaration",
                "description": "Rows displayed per page",
                "default": 10,
            }
        },
        frontend={
            "label": "业务展示",
            "view_id": "reports-demo",
            "assets": ["reports.js"],
            "home": True,
            "settings": {"label": "示例应用选项", "assets": ["options.css", "options.js"]},
        },
    )
    (package / "reports.js").write_text('document.body.dataset.businessLoaded = "yes";')
    (package / "options.css").write_text(".fixture-settings { --settings-css: loaded; }")
    (package / "options.js").write_text(
        """
window.EarWebModules.register('settings-reports_demo', {
  mount(ctx) {
    const marker = document.createElement('button');
    marker.type = 'button'; marker.className = 'fixture-settings';
    marker.textContent = 'Module-owned settings control';
    ctx.container.append(marker);
    const css = getComputedStyle(marker).getPropertyValue('--settings-css').trim();
    marker.dataset.mounted = css === 'loaded' && !ctx.signal.aborted &&
      Object.keys(ctx).sort().join(',') === 'container,signal' ? 'yes' : 'no';
  }
});
"""
    )
    app = create_app(settings("http://127.0.0.1:9"))
    query = "?view=settings&item=settings-reports_demo"
    headless = [] if Path(chrome).name == "chrome-headless-shell" else ["--headless"]
    with tcp_server(app) as url:
        result = subprocess.run(
            [
                chrome,
                *headless,
                "--no-sandbox",
                "--disable-gpu",
                "--disable-background-networking",
                "--dump-dom",
                "--virtual-time-budget=3000",
                f"--user-data-dir={tmp_path / 'chromium-profile'}",
                f"{url}/results/{query}",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    assert result.returncode == 0, result.stderr
    html = result.stdout
    assert f'href="/results/{query.replace("&", "&amp;")}" aria-current="page"' in html
    assert 'data-mounted="yes">Module-owned settings control' in html
    assert "应用设置" in html and "预处理模块设置" not in html
    assert "data-business-loaded" not in html and "Private field declaration" not in html

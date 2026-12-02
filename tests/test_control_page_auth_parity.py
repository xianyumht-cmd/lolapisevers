from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.responses import HTMLResponse

from lanzou_update_push_api_server.config import AppConfig
from lanzou_update_push_api_server.security import PUBLIC_PATH_PREFIXES, PUBLIC_PATHS
from lanzou_update_push_api_server.server import create_app


# Contract under test: a page shell is always reachable from a browser, and the
# JSON/API endpoints behind it are always gated. A plain navigation cannot send
# x-admin-token, so whitelisting a page costs nothing while gating one replaces
# the page with a JSON 401 body.
DATA_ENDPOINTS = (
    "/admin/service-quality",
    "/admin/storage-governance",
    "/admin/service-quality/trace/0123456789abcdef0123456789abcdef",
    "/admin/image-cache",
    "/admin/image-cache/sync",
    "/admin/parser-center",
    "/admin/parser-center/report-queue",
    "/admin/query-console/lolban",
)


def build_control_app():
    root = Path(tempfile.mkdtemp(prefix="control-page-parity-"))
    return create_app(AppConfig(state_path=root / "state.json", watchers=[]))


def html_page_paths(app) -> set[str]:
    paths: set[str] = set()
    for route in app.routes:
        if getattr(route, "response_class", None) is not HTMLResponse:
            continue
        if "GET" not in getattr(route, "methods", set()):
            continue
        paths.add(route.path)
    return paths


def is_public_path(path: str) -> bool:
    return path in PUBLIC_PATHS or any(path.startswith(prefix) for prefix in PUBLIC_PATH_PREFIXES)


class ControlPageAuthParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = build_control_app()
        cls.page_paths = html_page_paths(cls.app)

    def test_html_page_routes_were_discovered(self):
        self.assertIn("/", self.page_paths)
        self.assertIn("/image-cache", self.page_paths)
        self.assertIn("/service-quality", self.page_paths)
        self.assertIn("/storage-governance", self.page_paths)

    def test_every_html_page_shell_is_public(self):
        gated = sorted(path for path in self.page_paths if not is_public_path(path))
        self.assertEqual(
            [],
            gated,
            "页面壳必须公开：浏览器导航无法携带 x-admin-token，被拦截时只会看到 JSON 401。"
            "数据请放到 /admin/ 下并依赖 control_api_guard。",
        )

    def test_image_cache_page_and_console_pages_are_public(self):
        for path in (
            "/image-cache",
            "/parser-center",
            "/parser-center/secrets",
            "/parser-center/advanced",
            "/parser-center/report-queue",
            "/query-console/lolban",
        ):
            self.assertTrue(is_public_path(path), f"{path} 页面壳应可直接打开")

    def test_data_endpoints_stay_protected(self):
        for path in DATA_ENDPOINTS:
            self.assertFalse(is_public_path(path), f"{path} 必须继续受 control_api_guard 保护")

    def test_no_admin_endpoint_is_ever_whitelisted(self):
        self.assertEqual(set(), {path for path in PUBLIC_PATHS if path.startswith("/admin")})


if __name__ == "__main__":
    unittest.main()

import pytest

from portal import site as site_mod


@pytest.fixture(autouse=True)
def example_site(monkeypatch):
    """测试始终使用公开占位档案，避免依赖本机 git-ignored 的真实站点配置。"""
    monkeypatch.setenv(site_mod.ENV_FILE, str(site_mod.EXAMPLE))

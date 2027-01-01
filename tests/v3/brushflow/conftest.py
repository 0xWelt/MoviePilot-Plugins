"""只在 pytest 的临时目录提供独立部署对照，不读取运行环境。"""
import pytest


@pytest.fixture(autouse=True)
def deployment_fixture(tmp_path, monkeypatch):
    from app.plugins.brushflow import binding

    path = tmp_path.resolve() / "deployments.json"
    path.write_text('{"proof-0":"unit-0","proof-1":"unit-1"}')
    monkeypatch.setattr(binding, "DEPLOYMENTS", path)

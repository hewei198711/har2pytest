
import os
from pathlib import Path

from har2pytest.config import APIConfig

_TEST_CONFIG = Path(__file__).with_name("har2pytest_config_test.json")


def pytest_configure(config):
    """收集前锁定测试配置，并清空可能已被提前加载的配置缓存。"""
    os.environ["HAR2PYTEST_CONFIG"] = str(_TEST_CONFIG)
    APIConfig._config = None
    APIConfig._config_warned = False

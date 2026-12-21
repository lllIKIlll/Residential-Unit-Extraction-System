import json
from pathlib import Path

import pytest

from src.models import Settings


def test_config(tmp_path):
    path = Path(__file__).parents[1] / "config/settings.json"
    assert Settings.load(path).min_body_lines > 0
    data = json.loads(path.read_text())
    data["max_image_coverage"] = 1.5
    bad = tmp_path / "错误.json"
    bad.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="max_image_coverage"):
        Settings.load(bad)

# 季節アノマリーのキャッシュが月をまたいで使われないことの検査
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import anomaly_season as A  # noqa: E402


def test_cache_from_same_month_is_used():
    now = datetime(2026, 12, 10, 9, 0)
    assert A.cache_is_usable({"current_month": 12}, now, now - timedelta(days=2))


def test_cache_from_previous_month_is_rejected_even_within_ttl():
    now = datetime(2026, 12, 2, 9, 0)
    cached_at = datetime(2026, 11, 30, 9, 0)          # 期限（7日）内だが前月に作ったもの
    assert not A.cache_is_usable({"current_month": 11}, now, cached_at)


def test_expired_cache_is_rejected():
    now = datetime(2026, 12, 20, 9, 0)
    assert not A.cache_is_usable({"current_month": 12}, now, now - timedelta(days=8))


def test_cache_without_month_is_rejected():
    now = datetime(2026, 12, 10, 9, 0)
    assert not A.cache_is_usable({}, now, now - timedelta(hours=1))

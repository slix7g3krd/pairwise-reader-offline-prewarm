import pytest
import full.reader as mod

CASES = [
    ("rdr_height_reserve", (1,)),
    ("rdr_fetch_quota", (1,)),
    ("rdr_cache_version", (1,)),
    ("rdr_theme_recalc", (1,)),
    ("rdr_evict_recent", (1,)),
    ("rdr_progress_anchor", (1,)),
    ("load_reader", (1,)),
    ("build_reader", (1,)),
    ("render_reader", (1,)),
    ("validate_reader", (1,)),
    ("metrics_reader", (1,)),
    ("audit_reader", (1,)),
    ("fallback_reader", (1,)),
    ("determinism_reader", (1,)),
    ("replay_reader", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

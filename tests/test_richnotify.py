import pytest
import mobile.richnotify as mod

CASES = [
    ("rnf_attachment_fetch", (1,)),
    ("rnf_action_callback", (1,)),
    ("rnf_foreground_service", (1,)),
    ("rnf_group_collapse", (1,)),
    ("rnf_deeplink_route", (1,)),
    ("rnf_channel_check", (1,)),
    ("load_richnotify", (1,)),
    ("build_richnotify", (1,)),
    ("render_richnotify", (1,)),
    ("validate_richnotify", (1,)),
    ("metrics_richnotify", (1,)),
    ("audit_richnotify", (1,)),
    ("fallback_richnotify", (1,)),
    ("determinism_richnotify", (1,)),
    ("replay_richnotify", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

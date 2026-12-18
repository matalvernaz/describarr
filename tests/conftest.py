"""Test bootstrap.

``describarr.workflow`` pulls in ``describarr.audiovault`` (and ``config``),
which import ``requests``, ``bs4`` and ``python-dotenv`` at module load. The
acceptance-gate and backup logic under test touch none of them, so we inject
minimal stubs to keep these unit tests runnable without a network stack
installed.
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if "requests" not in sys.modules:
    requests = types.ModuleType("requests")

    # Mirror the real inheritance tree, not just the names. `_is_transient`
    # classifies by isinstance, so a stub with flat sibling classes would hide
    # exactly the bug these tests exist to catch: ChunkedEncodingError is a
    # RequestException but is NOT a ConnectionError.
    class _RequestException(OSError):
        pass

    requests.RequestException = _RequestException
    requests.ConnectionError = type("ConnectionError", (_RequestException,), {})
    requests.Timeout = type("Timeout", (_RequestException,), {})
    requests.HTTPError = type("HTTPError", (_RequestException,), {})
    requests.ChunkedEncodingError = type("ChunkedEncodingError", (_RequestException,), {})
    requests.Session = type("Session", (), {})

    exceptions = types.ModuleType("requests.exceptions")
    for _name in ("RequestException", "ConnectionError", "Timeout", "HTTPError",
                  "ChunkedEncodingError"):
        setattr(exceptions, _name, getattr(requests, _name))
    exceptions.ContentDecodingError = type(
        "ContentDecodingError", (_RequestException,), {}
    )
    requests.exceptions = exceptions
    sys.modules["requests"] = requests
    sys.modules["requests.exceptions"] = exceptions

if "bs4" not in sys.modules:
    bs4 = types.ModuleType("bs4")
    bs4.BeautifulSoup = object
    sys.modules["bs4"] = bs4

if "dotenv" not in sys.modules:
    dotenv = types.ModuleType("dotenv")
    dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = dotenv


def fake_config(tmp_path=None, **overrides):
    """A Config stand-in carrying every field the server/worker paths read.

    Each call site used to build its own bare ``SimpleNamespace``, so adding a
    Config field broke a dozen unrelated tests — and, worse, a fake missing a
    field silently modelled a configuration that cannot exist. One factory
    keeps the fakes in step with the real dataclass.
    """
    import types as _types
    from pathlib import Path as _Path

    from describarr.config import Config as _Config

    base = {
        "cache_dir": (tmp_path / "cache") if tmp_path is not None else _Path("/nonexistent"),
        "nomatch_ttl_days": 30,
        "history_size": 50,
        # As deployed: a show's later notifications are held for its summary.
        "notify_quiet_minutes": _Config.notify_quiet_minutes,
        "notify_max_wait_minutes": _Config.notify_max_wait_minutes,
        "memory_reserve_mb": _Config.memory_reserve_mb,
        "min_score": _Config.min_score,
        "watch_days": _Config.watch_days,
        "described_format": _Config.described_format,
    }
    base.update(overrides)
    return _types.SimpleNamespace(**base)


import pytest  # noqa: E402  (after the stubs above, which must come first)


@pytest.fixture(autouse=True)
def _no_real_cgroup_reads(monkeypatch):
    """Tests never read the test machine's own cgroup.

    A signal-killed alignment is run again only when describarr can read its
    cgroup's OOM-kill count, and a test machine's cgroup (a systemd
    service's, a CI runner's) is readable: a test handing _align_and_keep a
    -9 would then wait, for real, for the machine's memory. The count reads
    as unknown here, which is the old behaviour; a test of the wait sets its
    own fakes.
    """
    import describarr.workflow as _workflow

    monkeypatch.setattr(_workflow, "oom_kills", lambda: None)


@pytest.fixture(autouse=True)
def _no_live_services(monkeypatch):
    """Tests never reach a real Jellyfin, Pushover, notifications hub or Sonarr.

    Every publish now tells Jellyfin its file changed, and a publish is what
    most workflow tests drive. A shell that carries the production settings
    (inside the server's own container, say) would otherwise send one real
    report per test. Tests of a notifier set the settings they need.
    """
    for name in ("JELLYFIN_URL", "JELLYFIN_API_KEY", "PUSHOVER_TOKEN", "PUSHOVER_USER",
                 "NOTIFY_HUB_URL", "NOTIFY_HUB_TOKEN", "SONARR_URL", "SONARR_API_KEY"):
        monkeypatch.delenv(name, raising=False)

import os

import pytest

from thrift_agent import config
from thrift_agent.schema import Ev, Facts

SECRET_PREFIXES = ("TELEGRAM_", "ANTHROPIC_API_KEY", "THRIFT_API_")


def secret_names() -> list[str]:
    """Every environment variable the agent treats as a secret: all TELEGRAM_* and THRIFT_API_* (WO33), plus the
    Anthropic key."""
    return [k for k in os.environ if k.startswith(SECRET_PREFIXES)]


def scrub_secrets() -> dict[str, str]:
    """Remove them from os.environ; returns what was removed."""
    return {k: os.environ.pop(k) for k in secret_names()}


@pytest.fixture(scope="session", autouse=True)
def _scrub_session_env():
    """The suite never sees the machine's secrets, even when the shell exported them (`set -a; source .env`,
    launchd). Every TELEGRAM_* variable and ANTHROPIC_API_KEY is removed for the whole session and restored after."""
    saved = scrub_secrets()
    yield
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    """Tests read config/settings.yaml and nothing else: never config/settings.local.yaml, private/settings.yaml
    or .env, whatever machine runs them.

    On the Mac the real local config says machine_role: prod + telegram.enabled: true, and a bare `pytest` (run by
    deploy.ps1 and mac_setup.sh) used to fail in notify.check() because the token was not in .env yet. A test that
    wants prod behaviour or private data opts in with `settings_override` or by pointing config.PRIVATE_DIR at a
    fixture of its own. The settings cache is cleared before and after every test so nothing leaks between tests."""
    nowhere = tmp_path / "no-such-file"
    monkeypatch.setattr(config, "ENV_FILE", nowhere)
    monkeypatch.setattr(config, "OVERRIDE_FILES", ())
    monkeypatch.setattr(config, "PRIVATE_DIR", tmp_path / "no-private")   # load_yaml/style_dir fall back to the examples
    scrub_secrets()                          # again per test: an earlier test may have loaded its own .env
    config.settings.cache_clear()
    yield
    config.settings.cache_clear()
    scrub_secrets()                          # ... and this one must not leak either


@pytest.fixture(autouse=True)
def learned_categories(monkeypatch, tmp_path):
    """The cross-lister's learned category answers (WO30) go to a file of the test's own, never the repo's data/ or
    private/."""
    path = tmp_path / "category_map_learned.json"
    monkeypatch.setattr("thrift_agent.catalogs.categories.learned_path", lambda: path)
    return path


@pytest.fixture
def settings_override():
    """Opt in to non-default settings for one test, e.g. settings_override(machine_role="prod", telegram={"enabled": True}).
    Mutates the cached Settings, so every reader of settings() in that test sees it; the cache is reset afterwards."""
    def apply(**over):
        s = config.settings()
        s.data = config._merge(s.data, over)
        return s
    return apply


@pytest.fixture(autouse=True)
def no_telegram(monkeypatch):
    """Nothing in the suite may reach Telegram: force the disabled (print) path and make any HTTP call fail loudly.
    test_notify's own tests re-patch _enabled / httpx.post inside the test body, which overrides this."""
    def no_network(*a, **k):
        raise AssertionError("network call in tests")
    monkeypatch.setattr("thrift_agent.notify._enabled", lambda: (False, "", ""))
    monkeypatch.setattr("thrift_agent.notify._ops_enabled", lambda: (False, "", None))     # the ops chat too (WO29)
    monkeypatch.setattr("thrift_agent.notify._db", lambda: None)        # never the repo's own var/state.db
    monkeypatch.setattr("thrift_agent.notify.httpx.post", no_network)
    # the Telegram link (2026-10-27): its one network seam, its DNS look and its back-off pauses — never real here
    from thrift_agent import cli, telegram
    monkeypatch.setattr(telegram, "http_post", no_network)
    monkeypatch.setattr(telegram, "learn_addresses", lambda *a, **k: None)
    monkeypatch.setattr(telegram, "_sleep", lambda seconds: None)
    monkeypatch.setattr(telegram, "_STATE", {"learned": 0.0, "dns_down_until": 0.0, "next": 0})
    monkeypatch.setattr(telegram, "_ADDRESSES", list(telegram.SEED_ADDRESSES))
    monkeypatch.setattr(cli, "POLL_LINK", {"fails": 0, "since": None, "kinds": {}, "first": ""})


@pytest.fixture(autouse=True)
def no_cleanup_tick(monkeypatch):
    """WO47: the worker's cleanup tick (the disk watch, the daily policy) is off in every test — the Mac's own
    pre-deploy run is on a laptop with 10 GB free, and a prod-like test running the worker's tick got the low-disk
    line. tests/test_cleanup.py turns it on where it tests the tick itself."""
    monkeypatch.setattr("thrift_agent.cleanup.ENABLED", False)


@pytest.fixture(scope="session")
def _evidence_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("failed")


@pytest.fixture(autouse=True)
def no_real_var(_evidence_dir):
    """WO70 (2026-11-26: ten `human-step-show-*.jpg` of 673 bytes in the repo's real var/failed/shots/, written by the
    WO69 tests through the settings' own paths): the settings' evidence folder is a temporary one in every test — a
    test never writes into the real var/. A test that wants its own passes Settings with its paths."""
    s = config.settings()
    s.data = config._merge(s.data, {"paths": {"failed": str(_evidence_dir)}})
    yield


@pytest.fixture(autouse=True)
def quiet_hours_off(request):
    """WO54: the owner's quiet hours (8:30 AM - 2:00 PM, config/settings.yaml `quiet`) are off in every test that doesn't
    ask for them (`@pytest.mark.quiet_on`): the suite's fixed clocks and the Mac's own pre-deploy run at any hour must
    not find the agent quiet. Nor the silent nights (telegram.silent_hours, 10 PM - 7 AM: disable_notification), so a
    test checking what is sent reads the same at any hour."""
    s = config.settings()
    if request.node.get_closest_marker("quiet_on") is None:
        s.data = config._merge(s.data, {"quiet": {"enabled": False}, "telegram": {"silent_hours": ["00:00", "00:00"]}})
    if request.node.get_closest_marker("posh_quiet") is None:
        # WO74 §8 1b: Poshmark's take-downs in the quiet hours only where a test asks (the quiet hours' own tests)
        s.data = config._merge(s.data, {"quiet": {"takedown_sites": []}})
    yield


@pytest.fixture(autouse=True)
def posh_pace_off(request):
    """WO74 §8 4: Poshmark's pace (thrift_agent/poshpace.py — changes 9 AM–9 PM, 2–6 minutes apart, 10 edits a day,
    pages read 10–40 s apart) is off in every test that doesn't ask for it (`@pytest.mark.posh_pace`): the suite's
    loops post one listing after another at fixed clocks."""
    s = config.settings()
    if request.node.get_closest_marker("posh_pace") is None:
        s.data = config._merge(s.data, {"poshmark": {"pace": {"enabled": False}}})
    if request.node.get_closest_marker("posh_relists") is not None:
        # WO74 §8 5: the 30-day cycle's own tests use Poshmark as their example site
        s.data = config._merge(s.data, {"relist_cycle": {"poshmark": True}})
    yield


@pytest.fixture(autouse=True)
def no_real_quiet_tick(monkeypatch):
    """WO54 §3: no test ever runs the Mac's quiet-hours calendar job (deploy/quiet.sh: it stops and starts the real
    worker and poster) — the suite runs on the Mac at every deploy."""
    monkeypatch.setattr("thrift_agent.quietctl.run_tick", lambda: "not in a test")


@pytest.fixture(autouse=True)
def no_thrift_chrome(monkeypatch):
    """WO32: no test ever starts the Mac's Thrift Chrome (services.sh start chrome) — the suite runs there at deploy.
    WO54: nor asks whether it runs (live 2026-11-09 14:09: the deploy's test run, the Thrift Chrome stopped for the
    quiet hours — pgrep found none, the bridge watch said "closed by hand" and test_bridge failed; the deploy rolled
    back). A test that wants an answer patches thrift_chrome_running itself. WO54 §4: nor wakes it on demand (no
    waker: the extension sites wait for a connected extension, as before) or quits it."""
    monkeypatch.setattr("thrift_agent.post.runner.start_thrift_chrome", lambda s: "not in a test")
    monkeypatch.setattr("thrift_agent.post.runner.thrift_chrome_running", lambda: None)
    monkeypatch.setattr("thrift_agent.post.runner.chrome_waker", lambda s: None)
    monkeypatch.setattr("thrift_agent.post.runner.quit_thrift_chrome", lambda s, wait=0: "not in a test")
    # WO69 (live 2026-11-26 12:21: the deploy's test run read the REAL Thrift Chrome's extension registry — the
    # extension really was gone — and test_bridge got the "lost the extension" line; the deploy rolled back): nor its
    # registry, the Chrome app's version, the screen's lock or a screen capture. A test that wants one passes paths.
    monkeypatch.setattr("thrift_agent.humansteps._on_mac", lambda: False)
    monkeypatch.setattr("thrift_agent.post.runner.extension_missing", lambda s: False)
    from thrift_agent import memory
    memory.reset()                         # WO54 §4: the shared memory reading of one test never reaches the next
    # WO58 (live 2026-11-10 21:37: the deploy's test run on the Mac hung 80 minutes in test_ebay_flow — the poster loop
    # under test read her laptop's REAL memory pressure through `top` / `sysctl`, a busy 8 GB Mac said "warning", no
    # listing started and the loop never went idle; on the PC there is no `top`, so it never showed): no test reads
    # the machine's memory — every reading is the PC's "none" (a test that wants one passes `level=` / `top_out=`)
    monkeypatch.setattr(memory, "_run", lambda args, timeout=15: "")
    yield
    memory.reset()


@pytest.fixture
def facts():
    def make(**kw):
        base = dict(
            item_type="suede ballet flats", department="Women", category="Shoes", subcategory="Flats & Loafers",
            brand=Ev(value="Tory Burch", photos=[3], source="photo", confidence=0.97),
            size_printed=Ev(value="7.5M", photos=[3], source="photo", confidence=0.95),
            size_us=Ev(value="7.5", photos=[3], source="photo", confidence=0.95),
            colors=["Red"], condition="excellent",
            condition_evidence=Ev(value="light sole wear", photos=[4], source="photo", confidence=0.9),
            cover_photo=0, photo_order=[0, 1, 2, 3, 4],
        )
        base.update(kw)
        return Facts(**base)
    return make


@pytest.fixture
def pricing_cfg():
    return {"floor": 20, "list_markup": 1.2, "round_to": 5,
            "condition_multiplier": {"NWT": 1.25, "NWOT": 1.15, "like_new": 1.05, "excellent": 1.0,
                                     "good": 0.85, "fair": 0.65},
            "marketplace_multiplier": {"poshmark": 1.0, "depop": 0.9}}


@pytest.fixture
def gate_cfg():
    return {"min_confidence": {"brand": 0.70, "size": 0.70, "condition": 0.70}}


@pytest.fixture(autouse=True)
def _arrival_by_mtime(monkeypatch):
    """Tests age a share with os.utime (its mtime) to make it quiet: the inbox's arrival clock reads that here. On the
    Mac it reads the inode change time (WO37: the photos' own dates come from the phone), which a test can't set back;
    tests/test_inbox.py checks that rule with arrival times of its own."""
    from thrift_agent import pipeline
    monkeypatch.setattr(pipeline, "arrived", lambda p: p.stat().st_mtime)


@pytest.fixture(autouse=True)
def no_real_power(monkeypatch):
    """Never the machine's own battery or lid (live 2026-11-01: the Mac's pre-deploy run at 10% on battery — 24 runner
    tests got "🔋 Mac battery low" and the deploy rolled back). A test that needs them patches its own."""
    monkeypatch.setattr("thrift_agent.power.battery", lambda: None)
    monkeypatch.setattr("thrift_agent.power.lid_closed", lambda: None)


@pytest.fixture(autouse=True)
def no_held_back_takedowns():
    """sales._NOT_BEFORE (a take-down the extension never started waits a minute: module state of the poster process)
    starts empty in every test — a test that left one held back made the next file's take-downs vanish when the suite's
    files ran close together (found 2026-12-11, test_frozen_extension → test_sales_mac)."""
    from thrift_agent import sales
    sales._NOT_BEFORE.clear()
    yield
    sales._NOT_BEFORE.clear()

import base64
import io
from pathlib import Path
import zipfile
import pytest
from squire_overlay.browser_state import BrowserState

@pytest.fixture
def state(tmp_path,monkeypatch):
    monkeypatch.setenv('SQUIRE_DEK',base64.b64encode(b'b'*32).decode())
    monkeypatch.setenv('SQUIRE_CRYPTO_MODULE',str(Path(__file__).resolve().parents[2]/'bin/squire_secrets.py'))
    return BrowserState(tmp_path/'home','runtime-a',str(tmp_path))


def test_browser_cookie_state_encrypted_and_runtime_bound(state,tmp_path):
    profile=state.root/'profiles'/'user-hash'/'storage-state.json'
    profile.parent.mkdir(parents=True)
    profile.write_text('{"cookies":[{"value":"private-cookie-secret"}]}')
    state.save()
    assert b'private-cookie-secret' not in state.encrypted.read_bytes()
    restored=BrowserState(state.home,'runtime-a',str(tmp_path));restored.restore()
    assert (restored.root/'profiles/user-hash/storage-state.json').read_text()==profile.read_text()
    other=BrowserState(state.home,'runtime-b',str(tmp_path))
    with pytest.raises(Exception):other.restore()
    assert stat_mode(state.encrypted)==0o600


def stat_mode(path):return path.stat().st_mode & 0o777


def test_archive_cannot_write_outside_volatile_scope(state,tmp_path):
    raw=io.BytesIO()
    with zipfile.ZipFile(raw,'w') as archive:archive.writestr('../escape','secret')
    state.encrypted.write_bytes(state.codec.seal_bytes(state.key,raw.getvalue(),state.aad))
    with pytest.raises(ValueError):state.restore()
    assert not (tmp_path/'escape').exists()


def test_browser_snapshot_refuses_symlink_secret_escape(state,tmp_path):
    secret=tmp_path/'unrelated';secret.write_text('not-browser-state')
    (state.root/'profiles').mkdir()
    (state.root/'profiles/leak').symlink_to(secret)
    with pytest.raises(ValueError):state.save()


def test_group_runtime_never_starts_browser(monkeypatch):
    from squire_overlay import browser_state
    monkeypatch.setenv('SQUIRE_RUNTIME_KIND','group')
    monkeypatch.setattr(browser_state,'BrowserState',lambda *a,**k:pytest.fail('group touched browser state'))
    assert browser_state.run() is None


def test_browser_process_gets_no_model_or_messaging_credentials(monkeypatch):
    from squire_overlay.browser_state import browser_environment
    for key in ['SQUIRE_DEK','SQUIRE_EGRESS_TOKEN','SQUIRE_CONTROL_TOKEN','ANTHROPIC_API_KEY','OPENAI_API_KEY']:
        monkeypatch.setenv(key,'must-not-reach-browser')
    monkeypatch.setenv('CAMOFOX_API_KEY','browser-only-key')
    env=browser_environment()
    assert 'must-not-reach-browser' not in env.values()
    assert env['CAMOFOX_API_KEY']=='browser-only-key'


@pytest.mark.parametrize("provider", [{}, {"cloud_provider": "camofox"}])
def test_dm_bootstrap_points_hermes_at_local_browser(scope, tmp_path, provider):
    import yaml
    from squire_overlay.bootstrap import prepare

    config = scope.home / "config.yaml"
    browser = {**provider, "camofox": {"user_id": "existing-browser-profile"}}
    config.write_text(yaml.safe_dump({"browser": browser}))
    env = scope.home / ".env"
    unsealed = tmp_path / "unsealed.env"
    unsealed.write_text("export CAMOFOX_URL=''\n"
                        "CAMOFOX_USER_ID=existing-browser-profile\n")
    env.symlink_to(unsealed)

    prepare()
    prepare()

    assert yaml.safe_load(config.read_text())["browser"] == browser
    assert env.is_symlink()
    assert env.read_text().splitlines() == [
        "CAMOFOX_USER_ID=existing-browser-profile",
        "CAMOFOX_URL=http://127.0.0.1:9377",
    ]


@pytest.mark.parametrize(("browser", "browser_env"), [
    ({"cloud_provider": "browserbase"}, ""),
    ({"backend": "browser-use"}, ""),
    ({"use_gateway": True}, ""),
    ({"cdp_url": "http://chosen-host:9222"}, ""),
    ({}, "BROWSER_CDP_URL=http://chosen-host:9222\n"),
    ({"cloud_provider": "camofox"}, "CAMOFOX_URL=http://chosen-host:9377\n"),
])
def test_dm_bootstrap_preserves_explicit_browser_backend(scope, browser, browser_env):
    import yaml
    from squire_overlay.bootstrap import prepare

    config = scope.home / "config.yaml"
    config.write_text(yaml.safe_dump({"browser": browser}))
    env = scope.home / ".env"
    env.write_text(browser_env + "ANTHROPIC_API_KEY=test-model-key\n")

    prepare()

    assert yaml.safe_load(config.read_text())["browser"] == browser
    assert env.read_text() == browser_env + "ANTHROPIC_API_KEY=test-model-key\n"


def test_group_bootstrap_does_not_configure_browser(scope, monkeypatch):
    import yaml
    from squire_overlay.bootstrap import prepare

    monkeypatch.setenv("SQUIRE_RUNTIME_KIND", "group")
    env = scope.home / ".env"
    env.write_text("CAMOFOX_URL=http://old-browser:9377\nANTHROPIC_API_KEY=test-model-key\n")

    prepare()

    config = yaml.safe_load((scope.home / "config.yaml").read_text())
    assert config["platform_toolsets"]["squire"] == ["memory", "squire-group"]
    assert "browser" not in config
    assert env.read_text() == "ANTHROPIC_API_KEY=test-model-key\n"


def test_pinned_hermes_advertises_browser_tools_after_bootstrap(hermes, scope, monkeypatch):
    from hermes_cli.config import load_config
    from hermes_cli.env_loader import load_hermes_dotenv
    from hermes_cli.tools_config import _get_platform_tools
    from squire_overlay.bootstrap import prepare
    from tools.browser_camofox import get_camofox_url, is_camofox_mode
    from tools.browser_tool_install import check_browser_requirements

    monkeypatch.setenv("CAMOFOX_URL", "")
    monkeypatch.setenv("BROWSER_CDP_URL", "")
    (scope.home / ".env").write_text("")
    assert not is_camofox_mode()

    prepare()
    load_hermes_dotenv(hermes_home=scope.home, load_external_secrets=False)

    assert get_camofox_url() == "http://127.0.0.1:9377"
    assert is_camofox_mode()
    assert "browser" in _get_platform_tools(load_config(), "squire")
    assert check_browser_requirements()

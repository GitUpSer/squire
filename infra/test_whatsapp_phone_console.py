import pytest

import whatsapp_phone_console as console


def test_owner_can_finish_in_separate_console_sessions(monkeypatch, capsys):
    state = dict(phase=None, pairing_mode=False, connected=False, logged_out=True, capture_error=False)
    calls = []

    def remote(action, expected):
        assert expected == "pinned"
        if action == "state":
            return dict(state)
        calls.append(action)
        state["phase"] = {"begin": "pair", "pair-phone": "installing", "install": "installed", "resume": None}[action]

    monkeypatch.setattr(console.recovery, "remote", remote)
    console.run("pinned")
    console.run("pinned")
    assert "TRANSPORT_PAIRING_MODE to true" in capsys.readouterr().out
    state["pairing_mode"] = True
    console.run("pinned")
    assert "TRANSPORT_PAIRING_MODE to false" in capsys.readouterr().out
    state.update(pairing_mode=False, logged_out=False, connected=True)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    console.run("pinned")
    assert calls == ["begin", "pair-phone", "install", "resume"]


def test_connected_but_paused_does_not_pair(monkeypatch):
    def remote(action, expected):
        assert action == "state"
        return dict(phase=None, connected=True, logged_out=False, capture_enabled=True,
                    capture_error=False, outbound_enabled=False)
    monkeypatch.setattr(console.recovery, "remote", remote)
    with pytest.raises(console.recovery.RecoveryError, match="replies are unavailable"):
        console.run("pinned")


def test_console_leaves_installed_ticket_to_automatic_restoration(monkeypatch):
    def remote(action, expected):
        assert action == "state" and expected == "pinned"
        return {"phase": "installed", "pairing_mode": False, "automatic_recovery_resume": True}
    monkeypatch.setattr(console.recovery, "remote", remote)
    console.run("pinned")

"""Owner-only recovery from the private Railway transport console."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import reconnect_whatsapp as recovery


def switch_mode(enabled):
    value = "true" if enabled else "false"
    print(f"In this Railway service, open Variables and set TRANSPORT_PAIRING_MODE to {value}. Deploy the change.")
    if enabled:
        print("Then reopen Console and run python /data/reconnect again to link the phone.")
    else:
        print("Sync will reconnect. If replies stay paused, reopen Console and run python /data/reconnect.")


def run(expected):
    state = recovery.remote("state", expected)
    if not state["phase"]:
        if state["connected"] and not state["logged_out"]:
            recovery.require(state["capture_enabled"] and not state["capture_error"] and state["outbound_enabled"],
                             "WhatsApp is connected but replies are unavailable. Check the service before pairing.")
            print("WhatsApp is connected and replies are enabled.")
            return
        recovery.remote("begin", expected)
        switch_mode(True)
        return
    if state["phase"] == "pair":
        if not state["pairing_mode"]:
            switch_mode(True)
            return
        print("Keep this tab open. When WhatsApp prompts on the primary phone, enter the code shown here.")
        recovery.remote("pair-phone", expected)
        state = recovery.remote("state", expected)
    if state["phase"] == "installing":
        recovery.remote("install", expected)
        state = recovery.remote("state", expected)
    recovery.require(state["phase"] == "installed", "Reopen Console and run the command again.")
    if state["pairing_mode"]:
        switch_mode(False)
        return
    if state.get("automatic_recovery_resume"):
        print("Squire is restoring replies. You can close this console.")
        return
    recovery.require(state["connected"] and not state["logged_out"] and not state["capture_error"],
                     "Sync is still reconnecting. Wait a moment and run python /data/reconnect again.")
    if input("Enable replies, including eligible queued replies? [y/N] ").lower() == "y":
        recovery.remote("resume", expected)
        print("Replies are enabled. Text Squire to verify your chat.")
    else:
        print("Replies remain paused.")


if __name__ == "__main__":
    try:
        # Installed with the hash of the configured Squire number, never a user-supplied target.
        expected = Path(__file__).with_name(".squire-recovery-number").read_text().strip()
        if sys.argv[1:] == ["--status"]:
            print(json.dumps(recovery.remote("state", expected)))
        else:
            recovery.require(not sys.argv[1:] and sys.stdin.isatty() and sys.stdout.isatty(),
                             "Run python /data/reconnect in your private Railway Console.")
            run(expected)
    except recovery.RecoveryError as exc:
        sys.exit(str(exc))
    except (OSError, sqlite3.Error, subprocess.SubprocessError, EOFError, ValueError, KeyError, KeyboardInterrupt):
        sys.exit("Recovery paused. Reopen the private console and run the command again.")

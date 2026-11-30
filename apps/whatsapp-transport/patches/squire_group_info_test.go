package main

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/openclaw/wacli/internal/lock"
	"go.mau.fi/whatsmeow/types"
)

func TestSquireGroupInfoDelegatesWithSyncLockHeld(t *testing.T) {
	skipPresenceDelegateSocketTestOnUnsupportedOS(t)
	dir := shortPresenceDelegateStoreDir(t)
	lk, err := lock.Acquire(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer lk.Release()
	group := types.NewJID("123", types.GroupServer)
	owner := types.NewJID("456", types.DefaultUserServer)
	stop, err := startSendDelegateServerForStore(context.Background(), dir, sendSpacing{}, func(_ context.Context, req sendDelegateRequest) (sendDelegateResponse, error) {
		if req.Kind != squireGroupInfoKind || req.To != group.String() {
			return sendDelegateResponse{}, fmt.Errorf("invalid group info delegation %q %q", req.Kind, req.To)
		}
		return sendDelegateResponse{OK: true, GroupInfo: &types.GroupInfo{
			JID: group, Participants: []types.GroupParticipant{{JID: owner}},
		}}, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	args := []string{"--store", dir, "--json", "--timeout", "2s", "groups", "info", "--jid", group.String(), "--squire-delegate"}
	stdout, stderr, err := runPresenceDelegateHelper(t, args)
	stop()
	if err != nil {
		t.Fatalf("group info failed: %v stdout=%q stderr=%q", err, stdout, stderr)
	}
	var result struct {
		Success bool            `json:"success"`
		Data    types.GroupInfo `json:"data"`
	}
	if err := json.NewDecoder(strings.NewReader(stdout)).Decode(&result); err != nil {
		t.Fatal(err)
	}
	if !result.Success || result.Data.JID != group || len(result.Data.Participants) != 1 || result.Data.Participants[0].JID != owner {
		t.Fatalf("group info result = %+v", result)
	}

	stdout, stderr, err = runPresenceDelegateHelper(t, args)
	if err == nil || !strings.Contains(stdout+stderr, errSendDelegateUnavailable.Error()) {
		t.Fatalf("expected group lookup to require the delegate: err=%v stdout=%q stderr=%q", err, stdout, stderr)
	}
}

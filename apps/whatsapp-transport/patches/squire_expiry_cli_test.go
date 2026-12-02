package main

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"
	"time"

	"github.com/openclaw/wacli/internal/lock"
	"github.com/openclaw/wacli/internal/store"
	"go.mau.fi/whatsmeow/types"
)

func TestSquireExpiryAbsoluteDeadlineReachesDelegate(t *testing.T) {
	skipPresenceDelegateSocketTestOnUnsupportedOS(t)
	dir := shortPresenceDelegateStoreDir(t)
	lk, err := lock.Acquire(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer lk.Release()
	server := startPresenceDelegateTestSocket(t, dir, func(req sendDelegateRequest) sendDelegateResponse {
		return sendDelegateResponse{OK: true, Sent: true, ID: "synthetic"}
	})
	defer server.stop()
	expires := time.Now().Unix() + 10
	flags := &rootFlags{storeDir: dir, timeout: time.Minute, squireExpiresAt: expires}
	if _, err := delegateSend(context.Background(), flags, sendDelegateRequest{Kind: "text"}); err != nil {
		t.Fatal(err)
	}
	req := server.nextRequest(t)
	if req.DeadlineUnixMS != expires*1000 {
		t.Fatal("expiry extended by subprocess/queue")
	}
	ctx, cancel := withTimeout(context.Background(), flags)
	defer cancel()
	deadline, ok := ctx.Deadline()
	if !ok || deadline.Unix() != expires {
		t.Fatal("direct send lost expiry")
	}
}

func TestSquireAcceptedOutboundHistoryRecordsWireExpiry(t *testing.T) {
	to := types.NewJID("15550000001", types.DefaultUserServer)
	for _, tc := range []struct {
		name     string
		duration string
		media    bool
		quote    bool
	}{
		{name: "ordinary text"},
		{name: "ordinary reply to disappearing text", quote: true},
		{name: "disappearing text", duration: "90s"},
		{name: "ordinary file", media: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "wacli.db")
			db, err := store.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			sender := &recordingTextSender{linkedJID: "15550000009@s.whatsapp.net"}
			transport := &quotingUploadWA{historyTextWA: &historyTextWA{sender: sender}}
			a := &fakeSendFileApp{wa: transport, db: db}
			replyTo := ""
			if tc.quote {
				replyTo = "original"
				at := time.Now()
				deadline := at.Unix() + 60
				if err := db.UpsertChat(to.String(), "dm", "Fixture", at); err != nil {
					t.Fatal(err)
				}
				if err := db.UpsertMessage(store.UpsertMessageParams{
					ChatJID: to.String(), MsgID: replyTo, SenderJID: to.String(), Timestamp: at, Text: "Fixture",
					SquireExpiryKnown: true, SquireExpiresAt: &deadline,
				}); err != nil {
					t.Fatal(err)
				}
			}
			var id types.MessageID
			if tc.media {
				id, err = sendAttachmentReply(t, "file", a, to, "", "")
			} else {
				var warning error
				id, warning, err = sendTextWithHistory(context.Background(), a, nil, to, "fixture", replyTo, "", nil, nil,
					textEphemeralOptions{Duration: tc.duration}, textSendOptions{})
				if warning != nil {
					t.Fatal(warning)
				}
			}
			if err != nil {
				t.Fatal(err)
			}
			storeDB, err := sql.Open("sqlite3", "file:"+path+"?mode=ro")
			if err != nil {
				t.Fatal(err)
			}
			defer storeDB.Close()
			var known int
			var expiresAt sql.NullInt64
			err = storeDB.QueryRow("SELECT known,expires_at FROM squire_message_expiry WHERE chat_jid=? AND msg_id=?",
				to.String(), id).Scan(&known, &expiresAt)
			if err != nil || known != 1 {
				t.Fatalf("sent message must have known expiry: known=%d, err=%v", known, err)
			}
			native := sender.protoMsg.GetExtendedTextMessage().GetContextInfo()
			if tc.duration == "" {
				if expiresAt.Valid || native.GetExpiration() != 0 || native.GetStanzaID() != replyTo {
					t.Fatal("ordinary outbound message changed its quote or gained an expiry")
				}
				return
			}
			stored, err := db.GetMessage(to.String(), string(id))
			if err != nil {
				t.Fatal(err)
			}
			expiration := native.GetExpiration()
			if expiration != 90 || !expiresAt.Valid || expiresAt.Int64 != stored.Timestamp.Unix()+int64(expiration) {
				t.Fatalf("stored expiry %v must match the applied %d-second wire timer", expiresAt, expiration)
			}
		})
	}
}

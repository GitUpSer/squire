package app

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/openclaw/wacli/internal/store"
	"go.mau.fi/whatsmeow/types"
)

func TestSquireReadReceiptTargetsOneAcceptedInboundMessage(t *testing.T) {
	for _, kind := range []string{"dm", "group"} {
		t.Run(kind, func(t *testing.T) {
			a := newTestApp(t)
			f := newFakeWA()
			a.wa = f
			owner := types.NewJID("123", types.DefaultUserServer)
			sender := types.NewJID("456", types.HiddenUserServer)
			chat, participant := owner, types.EmptyJID
			var addressing types.AddressingMode
			if kind == "group" {
				chat, participant = types.NewJID("1234", types.GroupServer), sender
				addressing = types.AddressingModeLID
				f.groups[chat] = &types.GroupInfo{JID: chat, AddressingMode: addressing}
			}
			expired := time.Now().Add(-time.Minute).Unix()
			seedReceiptChat(t, a, chat, kind, []store.UpsertMessageParams{
				{MsgID: "older", SenderJID: owner.String(), SquireExpiryKnown: true},
				{MsgID: "handled", SenderJID: sender.String(), SquireExpiryKnown: true},
				{MsgID: "newer", SenderJID: owner.String(), SquireExpiryKnown: true},
				{MsgID: "expired", SenderJID: owner.String(), SquireExpiryKnown: true, SquireExpiresAt: &expired},
				{MsgID: "unknown", SenderJID: owner.String()},
				{MsgID: "outbound", SenderJID: owner.String(), FromMe: true, SquireExpiryKnown: true},
			}, 6)
			ctx := context.Background()
			for _, id := range []string{"expired", "unknown", "outbound", "missing"} {
				if err := a.SendSquireReadReceipt(ctx, chat, id); err == nil {
					t.Fatalf("ineligible receipt target %s accepted", id)
				}
			}
			if err := a.SendSquireReadReceipt(ctx, chat, "handled"); err != nil {
				t.Fatal(err)
			}
			calls := readReceiptCallsOf(f)
			if len(calls) != 1 || !slices.Equal(calls[0].ids, []types.MessageID{"handled"}) ||
				calls[0].sender != participant || calls[0].chat != chat || calls[0].addressing != addressing {
				t.Fatalf("unexpected provider receipts: %+v", calls)
			}
			c, err := a.db.GetChat(chat.String())
			if err != nil || c.UnreadCount != 6 {
				t.Fatalf("unread state changed: %+v, %v", c, err)
			}
		})
	}
}

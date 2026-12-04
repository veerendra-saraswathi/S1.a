package outbox

import (
	"errors"
	"fmt"
	"testing"
	"time"
)

var start = time.Date(2026, 12, 5, 10, 0, 0, 0, time.UTC)

func msg(i int) Message {
	return Message{Topic: "t", Payload: []byte(fmt.Sprint(i)), At: start.Add(time.Duration(i) * time.Second)}
}

var errDown = errors.New("broker unreachable")

func down(string, []byte) error { return errDown }

// collect returns a send function that records payloads.
func collect(got *[]string) func(string, []byte) error {
	return func(_ string, p []byte) error {
		*got = append(*got, string(p))
		return nil
	}
}

// While the broker is down, 60 s of messages are kept; past that, the oldest go,
// and each one dropped is counted.
func TestBrokerDownKeeps60sAndDropsTheOldest(t *testing.T) {
	o := New(60 * time.Second)
	for i := 0; i <= 60; i++ { // one a second, 0 s .. 60 s: exactly the window
		o.Add(msg(i))
		if _, err := o.Drain(down); !errors.Is(err, errDown) {
			t.Fatalf("drain with the broker down: %v", err)
		}
	}
	if o.Len() != 61 || o.Dropped() != 0 {
		t.Fatalf("after 60 s: len %d, dropped %d; want 61 and 0", o.Len(), o.Dropped())
	}
	for i := 61; i < 75; i++ { // 14 s more: the 14 oldest fall out of the window
		o.Add(msg(i))
	}
	if o.Len() != 61 || o.Dropped() != 14 {
		t.Fatalf("after 74 s: len %d, dropped %d; want 61 and 14", o.Len(), o.Dropped())
	}
	var got []string
	if n, err := o.Drain(collect(&got)); err != nil || n != 61 {
		t.Fatalf("drain after the broker returns: %d, %v", n, err)
	}
	if got[0] != "14" || got[60] != "74" {
		t.Fatalf("sent %s .. %s; want the newest 60 s, 14 .. 74, oldest first", got[0], got[60])
	}
	if o.Len() != 0 {
		t.Fatalf("%d left after a full drain", o.Len())
	}
}

// A drain that fails part way keeps the failed message and everything after it,
// in order, for the next drain.
func TestAFailedSendKeepsItAndTheRest(t *testing.T) {
	o := New(time.Minute)
	for i := 0; i < 5; i++ {
		o.Add(msg(i))
	}
	calls := 0
	n, err := o.Drain(func(string, []byte) error {
		calls++
		if calls == 3 {
			return errDown
		}
		return nil
	})
	if n != 2 || !errors.Is(err, errDown) || o.Len() != 3 {
		t.Fatalf("sent %d, err %v, left %d; want 2, the error, 3", n, err, o.Len())
	}
	var got []string
	o.Drain(collect(&got))
	if fmt.Sprint(got) != "[2 3 4]" {
		t.Fatalf("resent %v; want [2 3 4]", got)
	}
	if o.Dropped() != 0 {
		t.Fatalf("dropped %d; nothing outlived the window", o.Dropped())
	}
}

// With the broker up, nothing waits and nothing is dropped.
func TestBrokerUpSendsAtOnce(t *testing.T) {
	o := New(time.Minute)
	var got []string
	for i := 0; i < 3; i++ {
		o.Add(msg(i))
		if n, err := o.Drain(collect(&got)); n != 1 || err != nil {
			t.Fatalf("drain %d: %d, %v", i, n, err)
		}
	}
	if o.Len() != 0 || o.Dropped() != 0 || len(got) != 3 {
		t.Fatalf("len %d, dropped %d, sent %d", o.Len(), o.Dropped(), len(got))
	}
}

// Package outbox holds the gateway's messages while the broker cannot be reached.
//
// The telemetry gateway's design review decided (D2) that it buffers up to 60 s of
// samples in memory while the broker is unreachable, and beyond that drops the
// oldest and counts what it dropped. Messages wait here in the order they were
// made and leave oldest first, so a reconnect replays the gap in time order.
//
// A message counts as sent when Publish returns no error. At QoS 0 that means the
// broker connection took it, not that the broker stored it: a connection that dies
// mid-write can still lose what was written just before.
package outbox

import "time"

// Message is one publish: a topic, its payload, and when the gateway made it.
type Message struct {
	Topic   string
	Payload []byte
	At      time.Time
}

// Outbox is a time window of unsent messages. It is not safe for concurrent use:
// the gateway's publish loop owns it.
type Outbox struct {
	window  time.Duration
	queue   []Message
	dropped uint64
}

// New returns an outbox that keeps messages for at most window.
func New(window time.Duration) *Outbox {
	return &Outbox{window: window}
}

// Add queues m, then drops (and counts) every message more than the window older
// than it.
func (o *Outbox) Add(m Message) {
	o.queue = append(o.queue, m)
	cutoff := m.At.Add(-o.window)
	n := 0
	for n < len(o.queue) && o.queue[n].At.Before(cutoff) {
		n++
	}
	if n > 0 {
		o.dropped += uint64(n)
		o.queue = append(o.queue[:0], o.queue[n:]...)
	}
}

// Drain sends the queued messages oldest first and stops at the first that fails,
// which stays queued with everything after it. It returns how many were sent and
// the error that stopped it, if any.
func (o *Outbox) Drain(send func(topic string, payload []byte) error) (int, error) {
	sent := 0
	for sent < len(o.queue) {
		m := o.queue[sent]
		if err := send(m.Topic, m.Payload); err != nil {
			o.queue = append(o.queue[:0], o.queue[sent:]...)
			return sent, err
		}
		sent++
	}
	o.queue = o.queue[:0]
	return sent, nil
}

// Len is the number of messages waiting.
func (o *Outbox) Len() int { return len(o.queue) }

// Dropped is the number of messages dropped because they outlived the window.
func (o *Outbox) Dropped() uint64 { return o.dropped }

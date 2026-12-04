package telemetry

import (
	"bufio"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/veerendra-saraswathi/S1.a/gateways/internal/s2/s2test"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/mavlink"
)

const tenant = "00000000-0000-0000-0000-000000000001"

// flush is a.Flush, and hands what it published to the contract check (s2test).
func flush(t testing.TB, a *Aggregator, now time.Time) []Outbound {
	t.Helper()
	out := a.Flush(now)
	s2test.Record(t, out...)
	return out
}

func feed(t *testing.T, a *Aggregator, arrival time.Time, names ...string) {
	t.Helper()
	file, err := os.Open("../mavlink/testdata/golden.txt")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	frames := make(map[string][]byte)
	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		if name, encoded, ok := strings.Cut(scanner.Text(), " "); ok && !strings.HasPrefix(name, "#") {
			frames[name], _ = hex.DecodeString(encoded)
		}
	}
	var p mavlink.Parser
	for _, name := range names {
		raw, ok := frames[name]
		if !ok {
			t.Fatalf("no golden frame %q", name)
		}
		for _, f := range p.Write(raw) {
			a.Apply(f, arrival)
		}
	}
}

func TestFlushBuildsContractMessage(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone", Vehicles: map[uint8]string{7: "DRN-0007"}})
	now := time.Date(2026, 11, 19, 1, 2, 3, 456_000_000, time.FixedZone("IST", 19800))
	feed(t, a, now, "heartbeat_v2", "sys_status_v2", "attitude_v2", "global_position_int_v2", "vfr_hud_v2",
		"gps_raw_int_v2", "battery_status_v2")
	out := flush(t, a, now)
	if len(out) != 1 {
		t.Fatalf("got %d messages, want 1", len(out))
	}
	if want := "s2/v1/" + tenant + "/CommercialDrone/DRN-0007/telemetry"; out[0].Topic != want {
		t.Errorf("topic = %s, want %s", out[0].Topic, want)
	}

	raw, err := json.Marshal(out[0].Message)
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		TS       string
		Seq      int
		Metrics  map[string]any
		Position map[string]float64
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	// No SYSTEM_TIME: the boot epoch is estimated from arrival, so the one sample
	// (time_boot_ms 1000, arriving at now) is stamped at now, in UTC.
	if got.TS != "2026-11-18T19:32:03.456Z" || got.Seq != 1 {
		t.Errorf("ts=%s seq=%d", got.TS, got.Seq)
	}
	if got.Metrics["clock_source"] != "estimated" {
		t.Errorf("clock_source = %v, want estimated", got.Metrics["clock_source"])
	}
	if _, ok := got.Metrics["clock_offset_ms"]; ok {
		t.Error("an offset was published without SYSTEM_TIME to measure it")
	}
	if got.Metrics["armed"] != true || got.Metrics["system_state"] != "ACTIVE" {
		t.Errorf("heartbeat metrics = %v", got.Metrics)
	}
	for name, want := range map[string]float64{
		"battery_voltage": 24.31, "battery_current_a": 12.5, "battery_remaining_pct": 76, "cpu_load_pct": 23.5,
		"rel_alt_m": 40.25, "climb_rate_mps": 1.5, "throttle_pct": 55, "gps_fix_type": 3, "gps_satellites": 14,
		"battery_temperature_c": 31.5, "custom_mode": 3,
	} {
		if v, ok := got.Metrics[name].(float64); !ok || v < want-1e-4 || v > want+1e-4 {
			t.Errorf("metric %s = %v, want %v", name, got.Metrics[name], want)
		}
	}
	for name, want := range map[string]float64{"lat": 17.4401, "lon": 78.3489, "alt_m": 580.5, "heading_deg": 87, "speed_mps": 5} {
		if v := got.Position[name]; v < want-1e-4 || v > want+1e-4 {
			t.Errorf("position.%s = %v, want %v", name, v, want)
		}
	}

	if again := flush(t, a, now); len(again) != 0 {
		t.Errorf("a second flush with no new frames published %d messages", len(again))
	}
	// The same frame again carries the same sample time: held, not published twice
	// with one ts, until MaxHold says something is wrong with the clock.
	feed(t, a, now, "attitude_v2")
	if held := flush(t, a, now); len(held) != 0 {
		t.Errorf("a repeated sample time was published at once: %+v", held)
	}
	if next := flush(t, a, now.Add(MaxHold)); len(next) != 1 || next[0].Message.Seq != 2 || next[0].Message.Position != nil {
		t.Errorf("flush after MaxHold = %+v", next)
	}
}

func TestIgnoresGroundStationsAndMissingFix(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	feed(t, a, time.Now(), "gcs_heartbeat_v2")
	if out := flush(t, a, time.Now()); len(out) != 0 {
		t.Fatalf("a ground station heartbeat produced telemetry: %+v", out)
	}
	feed(t, a, time.Now(), "global_position_no_heading_v2", "sys_status_unknown_v2")
	out := flush(t, a, time.Now())
	if len(out) != 1 || out[0].Message.Position != nil {
		t.Fatalf("a 0,0 position must not be published: %+v", out)
	}
	if !strings.HasSuffix(out[0].Topic, "/CommercialDrone/MAV-7/telemetry") {
		t.Errorf("unmapped system topic = %s", out[0].Topic)
	}
	if _, ok := out[0].Message.Metrics["battery_voltage"]; ok {
		t.Errorf("unknown battery voltage was published: %v", out[0].Message.Metrics)
	}
}

func TestSystemTimeStampsMessagesOnTheVehicleClock(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	// The golden SYSTEM_TIME says the vehicle read 01:02:03.456789Z at boot + 1 s.
	// It reaches a gateway whose clock reads 0.3 s earlier: the vehicle runs ahead.
	vehicle := time.Date(2026, 11, 25, 1, 2, 3, 456_789_000, time.UTC)
	arrival := vehicle.Add(-300 * time.Millisecond)
	feed(t, a, arrival, "system_time_v2")
	if out := flush(t, a, arrival); len(out) != 0 {
		t.Fatalf("SYSTEM_TIME alone published %+v; it carries no metric", out)
	}

	feed(t, a, arrival, "attitude_v2") // sampled at boot + 1 s, the same instant
	out := flush(t, a, arrival)
	if len(out) != 1 {
		t.Fatalf("got %d messages", len(out))
	}
	m := out[0].Message
	if m.TS != "2026-11-25T01:02:03.456Z" {
		t.Errorf("ts = %s, want the vehicle's time, not the gateway's", m.TS)
	}
	if m.Metrics["clock_source"] != "gnss" || m.Metrics["clock_offset_ms"] != 300.0 {
		t.Errorf("clock metrics = %v / %v", m.Metrics["clock_source"], m.Metrics["clock_offset_ms"])
	}
}

func TestUnsetSystemTimeFallsBackToTheEstimate(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	arrival := time.Date(2026, 11, 20, 8, 0, 0, 0, time.UTC)
	feed(t, a, arrival, "system_time_unset_v2", "attitude_v2")
	if m := flush(t, a, arrival)[0].Message; m.Metrics["clock_source"] != "estimated" || m.TS != "2026-11-20T08:00:00.000Z" {
		t.Errorf("message = %+v", m)
	}
}

func TestUntimedFramesAreStampedOnArrival(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	arrival := time.Date(2026, 11, 20, 8, 0, 0, 250_000_000, time.UTC)
	feed(t, a, arrival, "heartbeat_v2", "sys_status_v2")
	if m := flush(t, a, arrival.Add(time.Second))[0].Message; m.Metrics["clock_source"] != "gateway" || m.TS != "2026-11-20T08:00:00.250Z" {
		t.Errorf("message = %+v; want the arrival time, not the flush time", m)
	}
}

// frame builds a decoded-payload frame for system 1 directly, for tests that need
// particular boot times rather than the golden ones.
func frame(id uint32, payload []byte) mavlink.Frame {
	return mavlink.Frame{Version: 2, SysID: 1, CompID: 1, MsgID: id, Payload: payload}
}

func attitude(bootMs uint32) mavlink.Frame {
	p := make([]byte, 28)
	binary.LittleEndian.PutUint32(p, bootMs)
	return frame(mavlink.MsgAttitude, p)
}

func systemTime(utc time.Time, bootMs uint32) mavlink.Frame {
	p := make([]byte, 12)
	binary.LittleEndian.PutUint64(p, uint64(utc.UnixMicro()))
	binary.LittleEndian.PutUint32(p[8:], bootMs)
	return frame(mavlink.MsgSystemTime, p)
}

func heartbeat() mavlink.Frame {
	p := make([]byte, 9)
	p[4], p[5], p[7] = 2, 3, 4 // quadrotor, ArduPilot, ACTIVE
	return frame(mavlink.MsgHeartbeat, p)
}

// A vehicle whose clock runs 1.5 s behind the gateway's, as SITL's does on a busy host.
func behind(t *testing.T) (*Aggregator, time.Time) {
	t.Helper()
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	arrival := time.Date(2026, 11, 26, 15, 20, 0, 0, time.UTC)
	a.Apply(systemTime(arrival.Add(-1500*time.Millisecond), 60_000), arrival)
	a.Apply(attitude(60_000), arrival)
	if out := flush(t, a, arrival); len(out) != 1 || out[0].Message.TS != "2026-11-26T15:19:58.500Z" {
		t.Fatalf("first message = %+v", out)
	}
	return a, arrival
}

func TestAnUntimedMessageIsStampedOnTheVehicleClock(t *testing.T) {
	a, arrival := behind(t)
	a.Apply(heartbeat(), arrival.Add(100*time.Millisecond))
	out := flush(t, a, arrival.Add(100*time.Millisecond))
	if len(out) != 1 {
		t.Fatalf("got %d messages", len(out))
	}
	// Arrival 15:20:00.100 on a vehicle 1.5 s behind: 15:19:58.600, not 15:20:00.100,
	// which would put a heartbeat 1.5 s ahead of the attitude samples around it.
	if m := out[0].Message; m.TS != "2026-11-26T15:19:58.600Z" || m.Metrics["clock_source"] != "gateway" {
		t.Errorf("message = %+v", m)
	}
}

func TestTwoSamplesFromOneLoopBecomeOneMessage(t *testing.T) {
	a, arrival := behind(t)
	a.Apply(attitude(60_000), arrival.Add(100*time.Millisecond)) // the same loop's sample, late
	if out := flush(t, a, arrival.Add(100*time.Millisecond)); len(out) != 0 {
		t.Fatalf("a second message with the first one's ts: %+v", out)
	}
	a.Apply(attitude(60_100), arrival.Add(200*time.Millisecond))
	out := flush(t, a, arrival.Add(200*time.Millisecond))
	if len(out) != 1 || out[0].Message.TS != "2026-11-26T15:19:58.600Z" || out[0].Message.Seq != 2 {
		t.Fatalf("after the next sample = %+v", out)
	}
}

func TestReanchoringOnGNSSMayStepBack(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	arrival := time.Date(2026, 11, 26, 15, 20, 0, 0, time.UTC)
	a.Apply(attitude(60_000), arrival) // no SYSTEM_TIME yet: estimated, on arrival
	if out := flush(t, a, arrival); len(out) != 1 || out[0].Message.Metrics["clock_source"] != "estimated" {
		t.Fatalf("first = %+v", out)
	}
	// SYSTEM_TIME arrives: the vehicle's own clock is 1.5 s behind the estimate.
	next := arrival.Add(100 * time.Millisecond)
	a.Apply(systemTime(next.Add(-1500*time.Millisecond), 60_100), next)
	a.Apply(attitude(60_100), next)
	out := flush(t, a, next)
	if len(out) != 1 || out[0].Message.Metrics["clock_source"] != "gnss" || out[0].Message.TS != "2026-11-26T15:19:58.600Z" {
		t.Fatalf("the correction was held or mis-stamped: %+v", out)
	}
}

// Vehicles reports each vehicle's last HEARTBEAT: armed or not, and when.
func TestVehiclesReportsArmedState(t *testing.T) {
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone", Vehicles: map[uint8]string{1: "DRN-0001"}})
	if v := a.Vehicles(); len(v) != 0 {
		t.Fatalf("before any heartbeat: %+v", v)
	}
	t0 := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	a.Apply(attitude(1000), t0) // telemetry without a heartbeat says nothing about arming
	if v := a.Vehicles(); len(v) != 0 {
		t.Fatalf("a vehicle with no heartbeat was listed: %+v", v)
	}
	armed := heartbeat()
	armed.Payload[6] = 128 // MAV_MODE_FLAG_SAFETY_ARMED
	a.Apply(armed, t0)
	v := a.Vehicles()
	if len(v) != 1 || !v[0].Armed || v[0].ObjectKey != "DRN-0001" || v[0].SystemState != "ACTIVE" || !v[0].LastHeartbeat.Equal(t0) {
		t.Fatalf("armed: %+v", v)
	}
	a.Apply(heartbeat(), t0.Add(time.Second))
	if v := a.Vehicles(); v[0].Armed || !v[0].LastHeartbeat.Equal(t0.Add(time.Second)) {
		t.Fatalf("disarmed: %+v", v)
	}
	gcs := heartbeat()
	gcs.SysID, gcs.Payload[5] = 255, 8 // a ground station: MAV_AUTOPILOT_INVALID
	a.Apply(gcs, t0)
	if v := a.Vehicles(); len(v) != 1 {
		t.Fatalf("a ground station was listed as a vehicle: %+v", v)
	}
}

// The telemetry gateway's latency requirement (SW-TLM-002.1): 95% of samples are
// stored within 500 ms of the time they were taken. Storage is S2's, so the whole
// figure is measured end to end by the 100-drone benchmark (design review D1). The
// gateway's share is the wait for its next publish tick plus the work at that tick.
// At 10 Hz, as D1 runs it, the wait is at most 100 ms. This test checks the rest:
// every sample received before a tick leaves at that tick, not a later one, and one
// tick's work for 100 vehicles takes a small part of the budget.
func TestAHundredVehiclesLeaveWithinTheGatewaysShareOfTheLatencyBudget(t *testing.T) {
	const (
		vehicles = 100
		tick     = 100 * time.Millisecond // -rate-hz 10
		budget   = 500 * time.Millisecond
		share    = budget / 10 // what one tick's work may take
	)
	a := NewAggregator(Config{TenantID: tenant, ObjectType: "CommercialDrone"})
	now := time.Date(2026, 12, 5, 10, 0, 0, 0, time.UTC)
	var slowest time.Duration
	for n := 0; n < 10; n++ {
		started := time.Now()
		for id := 1; id <= vehicles; id++ {
			f := attitude(uint32(60_000 + n*100))
			f.SysID = uint8(id)
			a.Apply(f, now)
		}
		out := a.Flush(now.Add(tick))
		if took := time.Since(started); took > slowest {
			slowest = took
		}
		if len(out) != vehicles {
			t.Fatalf("tick %d published %d messages for %d vehicles: a sample waited past its tick", n, len(out), vehicles)
		}
		now = now.Add(tick)
	}
	if slowest > share {
		t.Errorf("one tick for %d vehicles took %s; the gateway's share of the %s budget is %s", vehicles, slowest, budget, share)
	}
	t.Logf("slowest tick for %d vehicles: %s (wait for the tick at most %s)", vehicles, slowest, tick)
}

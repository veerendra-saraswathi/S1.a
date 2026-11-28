// Package telemetry turns MAVLink frames into messages that follow the S2
// telemetry contract v1 (S2: services/ingestion-connectors/src/s2_ingest/contracts.py).
//
//	MQTT topic    s2/v1/{tenant_id}/{ObjectType}/{object_pk}/telemetry
//	MQTT payload  {"ts": RFC 3339, "metrics": {name: number|string|bool},
//	               "position": {lat, lon, alt_m, heading_deg, speed_mps}, "seq": n}
//
// MAVLink arrives at tens of messages per second per vehicle. The aggregator
// keeps the latest value of each metric and emits one message per vehicle per
// flush, so the publish rate is set by the caller, not by the autopilot.
//
// ts is source time: when the newest timed sample in the message (ATTITUDE or
// GLOBAL_POSITION_INT) was taken on the vehicle, mapped to UTC by the vehicle's
// clock (package clock). Every message says how in the clock_source metric
// (gnss, estimated or gateway), and carries clock_offset_ms, the vehicle's UTC
// minus the gateway's, whenever SYSTEM_TIME makes that measurable. A message with
// no timed sample is stamped with the gateway's arrival time and says so.
package telemetry

import (
	"fmt"
	"math"
	"sort"
	"sync"
	"time"

	"github.com/veerendra-saraswathi/S1.a/gateways/internal/clock"
	"github.com/veerendra-saraswathi/S1.a/gateways/internal/s2"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/mavlink"
)

// The contract's types, shared by every gateway (package s2).
type (
	Position = s2.Position
	Message  = s2.Message
	Outbound = s2.Outbound
)

// Config says how MAVLink systems map onto S2 objects.
type Config struct {
	TenantID   string           // UUID of the S2 tenant
	ObjectType string           // S2 object type, e.g. CommercialDrone
	Vehicles   map[uint8]string // MAVLink system id -> object primary key
}

type vehicle struct {
	metrics  map[string]any
	position *Position
	seq      uint64

	clock clock.Clock
	// Since the last flush: the newest timed sample, on the vehicle's clock, and
	// the newest arrival of anything, on the gateway's.
	sampled     bool
	sampleBoot  uint32
	lastArrival time.Time
	reboots     uint64

	// From the newest HEARTBEAT: whether the vehicle is armed, and when that was
	// heard, on the gateway's clock. Read by Vehicles for the status endpoint.
	armed       bool
	systemState string
	heartbeatAt time.Time

	// The last published ts, to the millisecond the contract carries, and whether it
	// was on the vehicle's clock (gnss) or the gateway's (estimated, or bare arrival).
	lastTS     time.Time
	lastOnGNSS bool
	heldSince  time.Time
}

// MaxHold is the longest a message is held back for not advancing ts.
const MaxHold = time.Second

// Aggregator is safe for concurrent use.
type Aggregator struct {
	cfg      Config
	mu       sync.Mutex
	vehicles map[uint8]*vehicle
}

func NewAggregator(cfg Config) *Aggregator {
	return &Aggregator{cfg: cfg, vehicles: make(map[uint8]*vehicle)}
}

// ObjectKey is the S2 primary key for a MAVLink system id. Systems that are not
// in the configured map get "MAV-<sysid>"; S2 stores readings for objects that
// do not exist yet, so an unmapped vehicle is visible rather than lost.
func (a *Aggregator) ObjectKey(sysID uint8) string {
	if key, ok := a.cfg.Vehicles[sysID]; ok {
		return key
	}
	return fmt.Sprintf("MAV-%d", sysID)
}

// Apply records what one frame says about its vehicle. arrival is when the
// gateway received it, on the gateway's clock.
func (a *Aggregator) Apply(f mavlink.Frame, arrival time.Time) {
	a.mu.Lock()
	defer a.mu.Unlock()

	if f.MsgID == mavlink.MsgHeartbeat {
		hb := mavlink.DecodeHeartbeat(f.Payload)
		if hb.Autopilot == mavlink.AutopilotInvalid {
			return // ground station, gimbal or companion computer, not a vehicle
		}
		v := a.vehicle(f.SysID)
		v.arrived(arrival)
		v.metrics["armed"] = hb.Armed()
		v.metrics["custom_mode"] = float64(hb.CustomMode)
		v.metrics["system_state"] = mavlink.SystemState(hb.SystemStatus)
		v.armed, v.systemState, v.heartbeatAt = hb.Armed(), mavlink.SystemState(hb.SystemStatus), arrival
		return
	}

	v := a.vehicle(f.SysID)
	switch f.MsgID {
	case mavlink.MsgSystemTime:
		st := mavlink.DecodeSystemTime(f.Payload)
		v.observe(st.BootMs, arrival)
		v.clock.SystemTime(st.UnixUsec, st.BootMs, arrival)
		return // carries no metric of its own; not a reason to publish
	case mavlink.MsgSysStatus:
		s := mavlink.DecodeSysStatus(f.Payload)
		v.set("cpu_load_pct", s.LoadPct)
		v.setPtr("battery_voltage", s.VoltageV)
		v.setPtr("battery_current_a", s.CurrentA)
		v.setPtr("battery_remaining_pct", s.BatteryRemainingPct)
	case mavlink.MsgBatteryStatus:
		b := mavlink.DecodeBatteryStatus(f.Payload)
		if b.ID == 0 {
			v.setPtr("battery_temperature_c", b.TemperatureC)
		}
	case mavlink.MsgGPSRawInt:
		g := mavlink.DecodeGPSRawInt(f.Payload)
		v.set("gps_fix_type", float64(g.FixType))
		v.setPtr("gps_satellites", g.Satellites)
		v.setPtr("gps_hdop", g.HDOP)
	case mavlink.MsgAttitude:
		at := mavlink.DecodeAttitude(f.Payload)
		v.sample(at.BootMs, arrival)
		v.set("roll_deg", at.RollDeg)
		v.set("pitch_deg", at.PitchDeg)
		v.set("yaw_deg", at.YawDeg)
	case mavlink.MsgVFRHUD:
		h := mavlink.DecodeVFRHUD(f.Payload)
		v.set("airspeed_mps", h.AirspeedMps)
		v.set("throttle_pct", h.ThrottlePct)
	case mavlink.MsgGlobalPositionInt:
		g := mavlink.DecodeGlobalPositionInt(f.Payload)
		v.sample(g.BootMs, arrival)
		v.set("rel_alt_m", g.RelAltM)
		v.set("climb_rate_mps", g.ClimbMps)
		// An autopilot without a fix reports 0,0. Do not plot that in the Gulf of Guinea.
		if (g.LatDeg != 0 || g.LonDeg != 0) && math.Abs(g.LatDeg) <= 90 && math.Abs(g.LonDeg) <= 180 {
			alt, speed := g.AltMSLm, g.GroundSpeedMps
			v.position = &Position{Lat: g.LatDeg, Lon: g.LonDeg, AltM: &alt, HeadingDeg: g.HeadingDeg, SpeedMps: &speed}
		}
	}
	v.arrived(arrival)
}

// Flush returns one message for every vehicle that reported something since the
// previous flush, ordered by system id, and clears what it returned. now is the
// gateway's clock, used to judge whether a vehicle's clock anchor is still fresh.
func (a *Aggregator) Flush(now time.Time) []Outbound {
	a.mu.Lock()
	defer a.mu.Unlock()

	ids := make([]int, 0, len(a.vehicles))
	for id := range a.vehicles {
		ids = append(ids, int(id))
	}
	sort.Ints(ids)

	var out []Outbound
	for _, id := range ids {
		v := a.vehicles[uint8(id)]
		if len(v.metrics) == 0 && v.position == nil {
			continue
		}
		ts, source := v.lastArrival, clock.Gateway
		offset, haveOffset := v.clock.Offset(now)
		onGNSS := false
		if v.sampled {
			if utc, s, ok := v.clock.At(v.sampleBoot, now); ok {
				ts, source, onGNSS = utc, s, s == clock.GNSS
			}
		} else if haveOffset {
			// Nothing timed: stamp the arrival, but on the vehicle's clock, so one
			// vehicle's series stays on one timescale. The source still says gateway.
			ts, onGNSS = v.lastArrival.Add(offset), true
		}
		ts = ts.Truncate(time.Millisecond)

		// One vehicle's ts only moves forward on a timescale. A message that does not
		// advance it, such as two samples ArduPilot stamped in the same loop that
		// fell either side of a tick, waits and is merged into the next. Moving from
		// one timescale to the other is a correction, and may step back.
		if !v.lastTS.IsZero() && onGNSS == v.lastOnGNSS && !ts.After(v.lastTS) {
			if v.heldSince.IsZero() {
				v.heldSince = now
			}
			if now.Sub(v.heldSince) < MaxHold {
				continue
			}
		}
		v.heldSince, v.lastTS, v.lastOnGNSS = time.Time{}, ts, onGNSS

		v.seq++
		v.metrics["clock_source"] = string(source)
		if haveOffset {
			v.metrics["clock_offset_ms"] = math.Round(float64(offset.Microseconds())/100) / 10
		}
		out = append(out, Outbound{
			Topic:   s2.Topic(a.cfg.TenantID, a.cfg.ObjectType, a.ObjectKey(uint8(id))),
			Message: Message{TS: s2.Timestamp(ts), Metrics: v.metrics, Position: v.position, Seq: v.seq},
		})
		v.metrics, v.position, v.sampled = make(map[string]any), nil, false
	}
	return out
}

func (a *Aggregator) vehicle(sysID uint8) *vehicle {
	v, ok := a.vehicles[sysID]
	if !ok {
		v = &vehicle{metrics: make(map[string]any)}
		a.vehicles[sysID] = v
	}
	return v
}

// Reboots is how many autopilot reboots the gateway has seen, per system id.
// VehicleState is what the gateway last heard from one vehicle's HEARTBEAT.
type VehicleState struct {
	SystemID      uint8     `json:"system_id"`
	ObjectKey     string    `json:"object_key"`
	Armed         bool      `json:"armed"`
	SystemState   string    `json:"system_state"`
	LastHeartbeat time.Time `json:"last_heartbeat"`
}

// Vehicles lists every vehicle that has sent a HEARTBEAT, by system id. A
// reader decides how old a heartbeat may be; the gateway only reports it.
func (a *Aggregator) Vehicles() []VehicleState {
	a.mu.Lock()
	defer a.mu.Unlock()
	out := []VehicleState{}
	for id, v := range a.vehicles {
		if v.heartbeatAt.IsZero() {
			continue
		}
		out = append(out, VehicleState{SystemID: id, ObjectKey: a.ObjectKey(id), Armed: v.armed,
			SystemState: v.systemState, LastHeartbeat: v.heartbeatAt.UTC()})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].SystemID < out[j].SystemID })
	return out
}

func (a *Aggregator) Reboots() map[uint8]uint64 {
	a.mu.Lock()
	defer a.mu.Unlock()
	out := make(map[uint8]uint64)
	for id, v := range a.vehicles {
		if v.reboots > 0 {
			out[id] = v.reboots
		}
	}
	return out
}

// observe feeds a boot time to the vehicle's clock. After a reboot, the sample
// held from before it belongs to the old boot, and is dropped.
func (v *vehicle) observe(bootMs uint32, arrival time.Time) {
	if v.clock.Observe(bootMs, arrival) {
		v.reboots++
		v.sampled = false
	}
}

// sample records a timed sample; the newest one sets the message's ts.
func (v *vehicle) sample(bootMs uint32, arrival time.Time) {
	v.observe(bootMs, arrival)
	if !v.sampled || bootMs > v.sampleBoot {
		v.sampleBoot, v.sampled = bootMs, true
	}
}

func (v *vehicle) arrived(arrival time.Time) {
	if arrival.After(v.lastArrival) {
		v.lastArrival = arrival
	}
}

// set stores a number, ignoring NaN and infinities: JSON cannot carry them and
// a sensor that reports them has nothing useful to say.
func (v *vehicle) set(name string, value float64) {
	if math.IsNaN(value) || math.IsInf(value, 0) {
		return
	}
	v.metrics[name] = value
}

func (v *vehicle) setPtr(name string, value *float64) {
	if value != nil {
		v.set(name, *value)
	}
}

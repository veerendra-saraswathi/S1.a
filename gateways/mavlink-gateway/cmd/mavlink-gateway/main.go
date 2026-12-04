// mavlink-gateway reads MAVLink from UDP, a TCP connection or a serial device and
// republishes it over MQTT in the S2 telemetry contract. Point an autopilot, SITL
// or a telemetry radio at it, or plug a flight controller's USB port in; S2's
// mqtt-bridge picks the messages up from the broker.
//
//	MAVLink (UDP, TCP, serial) -> mavlink-gateway -> MQTT -> S2 mqtt-bridge -> Kafka -> TimescaleDB
//
// This is the soft real-time path. Nothing in a flight-control or bench control
// loop should wait on it.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/veerendra-saraswathi/S1.a/gateways/internal/mqtt"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/input"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/mavlink"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/outbox"
	"github.com/veerendra-saraswathi/S1.a/gateways/mavlink-gateway/internal/telemetry"
)

var (
	uuidPattern   = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
	pascalPattern = regexp.MustCompile(`^[A-Z][A-Za-z0-9]{0,62}$`)
)

func env(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

func main() {
	listen := flag.String("listen", env("GATEWAY_LISTEN", ":14550"), "UDP address to receive MAVLink on (shorthand for -input udp:<addr>)")
	inputSpec := flag.String("input", env("GATEWAY_INPUT", ""),
		"link to read MAVLink from: udp:<addr>, tcp:<host:port> or serial:<device>[:<baud>] (overrides -listen)")
	mqttURL := flag.String("mqtt", env("S2_MQTT_URL", "mqtt://localhost:1883"), "MQTT broker URL")
	mqttOpts := mqtt.RegisterFlags(flag.CommandLine)
	tenant := flag.String("tenant", env("S2_TENANT", "00000000-0000-0000-0000-000000000001"),
		"S2 tenant UUID (the default is S2's local dev tenant)")
	objectType := flag.String("object-type", env("GATEWAY_OBJECT_TYPE", "CommercialDrone"), "S2 object type of the vehicles")
	vehicles := flag.String("vehicles", env("GATEWAY_VEHICLES", ""),
		"MAVLink system id to S2 primary key, e.g. 1=DRN-0001,2=DRN-0002 (unmapped systems publish as MAV-<id>)")
	rateHz := flag.Float64("rate-hz", 1, "messages published per vehicle per second")
	dryRun := flag.Bool("dry-run", false, "print 'topic payload' lines to stdout instead of publishing")
	clientID := flag.String("client-id", env("GATEWAY_CLIENT_ID", "mavlink-gateway"), "MQTT client id (unique per gateway)")
	bufferFor := flag.Duration("buffer", 60*time.Second,
		"how much telemetry to hold while the broker is unreachable; older messages are dropped and counted")
	statusAddr := flag.String("status-addr", env("GATEWAY_STATUS_ADDR", ""),
		"serve GET /vehicles (each vehicle's last HEARTBEAT: armed, state, when) on this address, e.g. 127.0.0.1:14560; off when empty")
	flag.Parse()

	if !uuidPattern.MatchString(*tenant) {
		log.Fatalf("-tenant must be a UUID, got %q", *tenant)
	}
	if !pascalPattern.MatchString(*objectType) {
		log.Fatalf("-object-type must be PascalCase, got %q", *objectType)
	}
	if *rateHz <= 0 || *rateHz > 50 {
		log.Fatalf("-rate-hz must be in (0, 50], got %v", *rateHz)
	}
	if *bufferFor <= 0 {
		log.Fatalf("-buffer must be positive, got %v", *bufferFor)
	}
	vehicleMap, err := parseVehicles(*vehicles)
	if err != nil {
		log.Fatalf("-vehicles: %v", err)
	}
	if *inputSpec == "" {
		*inputSpec = "udp:" + *listen
	}
	src, err := input.Parse(*inputSpec)
	if err != nil {
		log.Fatalf("-input: %v", err)
	}

	var client *mqtt.Client
	if !*dryRun {
		if client, err = mqtt.New(*mqttURL, *clientID, *mqttOpts); err != nil {
			log.Fatal(err)
		}
		defer client.Close()
	}

	// A UDP port that cannot be bound is a configuration error. A device or server
	// that is not there yet is normal on a bench: the receive loop keeps trying.
	var first input.Link
	if src.Datagram() {
		if first, err = src.Open(); err != nil {
			log.Fatalf("listen: %v", err)
		}
	}
	log.Printf("reading MAVLink from %s, publishing at %g Hz (%s)", src, *rateHz, target(*dryRun, *mqttURL))

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	agg := telemetry.NewAggregator(telemetry.Config{TenantID: strings.ToLower(*tenant), ObjectType: *objectType, Vehicles: vehicleMap})
	var stats atomic.Pointer[mavlink.Stats]
	stats.Store(&mavlink.Stats{})

	go receive(ctx, src, first, agg, &stats)
	if *statusAddr != "" {
		if err := serveStatus(ctx, *statusAddr, agg); err != nil {
			log.Fatalf("-status-addr: %v", err)
		}
		log.Printf("vehicle status on http://%s/vehicles", *statusAddr)
	}

	publish := time.NewTicker(time.Duration(float64(time.Second) / *rateHz))
	defer publish.Stop()
	report := time.NewTicker(30 * time.Second)
	defer report.Stop()
	var published, failed uint64
	var lastErr string
	box := outbox.New(*bufferFor)

	for {
		select {
		case <-ctx.Done():
			s := stats.Load()
			log.Printf("stopping: mavlink frames=%d bad_crc=%d undecoded=%d dropped=%d | published %d, failed %d, unsent %d, dropped while unreachable %d",
				s.Frames, s.BadCRC, s.Unknown, s.Dropped, published, failed, box.Len(), box.Dropped())
			return
		case now := <-publish.C:
			for _, out := range agg.Flush(now) {
				payload, err := json.Marshal(out.Message)
				if err != nil {
					failed++
					log.Printf("encode: %v", err)
					continue
				}
				box.Add(outbox.Message{Topic: out.Topic, Payload: payload, At: now})
			}
			// Oldest first; what the broker does not take waits for the next tick,
			// up to -buffer, so a reconnect replays the gap in order.
			send := func(topic string, payload []byte) error {
				if *dryRun {
					_, err := fmt.Printf("%s %s\n", topic, payload)
					return err
				}
				return client.Publish(topic, payload)
			}
			sent, err := box.Drain(send)
			published += uint64(sent)
			if err != nil {
				failed++
				if msg := err.Error(); msg != lastErr { // log a failure once, not once per tick
					log.Printf("publish failed, holding up to %s: %v", *bufferFor, err)
					lastErr = msg
				}
			} else if lastErr != "" {
				log.Printf("publishing again: %d held messages sent, %d dropped so far", sent, box.Dropped())
				lastErr = ""
			}
			if client != nil {
				client.KeepAlive()
			}
		case <-report.C:
			s := stats.Load()
			log.Printf("mavlink frames=%d bad_crc=%d undecoded=%d dropped=%d garbage_bytes=%d | mqtt published=%d failed=%d held=%d dropped_unreachable=%d%s",
				s.Frames, s.BadCRC, s.Unknown, s.Dropped, s.Garbage, published, failed, box.Len(), box.Dropped(), reboots(agg))
		}
	}
}

// retryInterval is how long the receive loop waits before reopening a stream link.
var retryInterval = 2 * time.Second // shortened by tests

// receive reads the link until ctx ends, reopening a TCP or serial link that fails
// or closes. It is the only goroutine that touches the parser.
//
// A link counts as connected once bytes arrive, not when it opens: a port proxy,
// such as Docker's, accepts and at once closes connections while nothing is
// behind it. Every reopen waits retryInterval, and a failure is logged when it
// first happens, not on every retry.
func receive(ctx context.Context, src input.Spec, link input.Link, agg *telemetry.Aggregator, stats *atomic.Pointer[mavlink.Stats]) {
	var parser mavlink.Parser
	var lastErr string
	fail := func(err error) {
		if msg := err.Error(); msg != lastErr {
			log.Printf("%s: %v; retrying every %s", src, err, retryInterval)
			lastErr = msg
		}
	}
	for ctx.Err() == nil {
		if link == nil {
			var err error
			if link, err = src.Open(); err != nil {
				fail(err)
				wait(ctx, retryInterval)
				continue
			}
		}
		stopClose := context.AfterFunc(ctx, func() { link.Close() })
		parser.Reset() // a new link never continues a frame from the last one
		received, err := readLink(link, src.Datagram(), &parser, agg, stats, func() {
			if !src.Datagram() {
				log.Printf("receiving from %s", src)
			}
			lastErr = ""
		})
		stopClose()
		link.Close()
		link = nil
		if ctx.Err() != nil {
			return
		}
		if src.Datagram() { // a UDP socket fails only if something is badly wrong
			log.Printf("udp read: %v", err)
			return
		}
		if received == 0 {
			fail(fmt.Errorf("%v before sending anything", err))
		} else {
			log.Printf("lost %s after %d bytes: %v", src, received, err)
		}
		wait(ctx, retryInterval)
	}
}

func wait(ctx context.Context, d time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

// readLink feeds the parser until the link returns an error. It calls first when
// the first bytes arrive, and returns how many bytes it read and the error.
func readLink(link input.Link, datagram bool, parser *mavlink.Parser, agg *telemetry.Aggregator,
	stats *atomic.Pointer[mavlink.Stats], first func()) (int, error) {
	buf := make([]byte, 65535)
	received := 0
	for {
		n, err := link.Read(buf)
		arrival := time.Now()
		if n > 0 {
			if received == 0 {
				first()
			}
			received += n
			if datagram {
				parser.Reset() // a datagram holds whole frames; never join two datagrams
			}
			for _, frame := range parser.Write(buf[:n]) {
				agg.Apply(frame, arrival)
			}
			snapshot := parser.Stats
			stats.Store(&snapshot)
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return received, errors.New("closed by the other end")
			}
			if errors.Is(err, net.ErrClosed) || errors.Is(err, os.ErrClosed) {
				return received, errors.New("closed")
			}
			return received, err
		}
	}
}

// serveStatus answers GET /vehicles with what the gateway last heard from each
// vehicle. It is read-only and meant for the node's own agent: the delivery
// layer will not stop this gateway while one of its vehicles is armed.
func serveStatus(ctx context.Context, addr string, agg *telemetry.Aggregator) error {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /vehicles", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"now": time.Now().UTC(), "vehicles": agg.Vehicles()})
	})
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go srv.Serve(ln)
	context.AfterFunc(ctx, func() { srv.Close() })
	return nil
}

// reboots lists autopilots seen rebooting, e.g. " | reboots 2=1", or nothing.
func reboots(agg *telemetry.Aggregator) string {
	seen := agg.Reboots()
	if len(seen) == 0 {
		return ""
	}
	ids := make([]int, 0, len(seen))
	for id := range seen {
		ids = append(ids, int(id))
	}
	sort.Ints(ids)
	parts := make([]string, len(ids))
	for i, id := range ids {
		parts[i] = fmt.Sprintf("%d=%d", id, seen[uint8(id)])
	}
	return " | reboots " + strings.Join(parts, ",")
}

func target(dryRun bool, mqttURL string) string {
	if dryRun {
		return "dry run, stdout"
	}
	if i := strings.LastIndex(mqttURL, "@"); i >= 0 { // never log credentials
		mqttURL = mqttURL[:strings.Index(mqttURL, "://")+3] + mqttURL[i+1:]
	}
	return "to " + mqttURL
}

func parseVehicles(spec string) (map[uint8]string, error) {
	out := make(map[uint8]string)
	if strings.TrimSpace(spec) == "" {
		return out, nil
	}
	for _, pair := range strings.Split(spec, ",") {
		id, key, ok := strings.Cut(strings.TrimSpace(pair), "=")
		if !ok {
			return nil, fmt.Errorf("%q is not <system id>=<primary key>", pair)
		}
		n, err := strconv.ParseUint(id, 10, 8)
		if err != nil || n == 0 {
			return nil, fmt.Errorf("%q: system id must be 1-255", pair)
		}
		if key == "" || strings.ContainsAny(key, "/+# \t") {
			return nil, fmt.Errorf("%q: primary key must be non-empty without '/', '+', '#' or spaces", pair)
		}
		out[uint8(n)] = key
	}
	return out, nil
}

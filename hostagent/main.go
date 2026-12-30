// Thelyn's standalone outbound host agent. The initial operation is read-only health.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"thelyn/hostagent/internal/agentupdate"
	"thelyn/hostagent/internal/hostpackages"

	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/gorilla/websocket"
)

const maxMessage = 65536
const authDomain = "commander-agent-wss-v1\x00"

var agentVersion = "dev"

var wire = base64.RawURLEncoding.Strict()
var agentID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$`)
var requestID = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

var serviceUnit = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,242}\.service$`)
var serviceState = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)

type identity struct {
	Server string `json:"server"`
	ID     string `json:"agent_id"`
	Key    string `json:"key"`
}

func origin(value string) (*url.URL, error) {
	u, err := url.Parse(value)
	if err != nil || u.Hostname() == "" || u.User != nil ||
		(u.Scheme != "http" && u.Scheme != "https") ||
		(u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.ForceQuery ||
		strings.ContainsAny(value, "# \t\r\n") || u.Port() == "0" {
		return nil, errors.New("expected an HTTP or HTTPS server origin")
	}
	return &url.URL{Scheme: u.Scheme, Host: u.Host}, nil
}

func endpoint(base *url.URL, path string) string {
	u := *base
	u.Path = path
	if path == "/agent/connect" {
		if u.Scheme == "https" {
			u.Scheme = "wss"
		} else {
			u.Scheme = "ws"
		}
	}
	return u.String()
}

func decode(value string, length int) ([]byte, error) {
	raw, err := wire.DecodeString(value)
	if err != nil || len(raw) != length || wire.EncodeToString(raw) != value {
		return nil, errors.New("invalid encoded protocol value")
	}
	return raw, nil
}

func tlsConfig(caPath string) (*tls.Config, error) {
	config := &tls.Config{MinVersion: tls.VersionTLS12}
	if caPath == "" {
		return config, nil
	}
	pem, err := os.ReadFile(caPath)
	if err != nil {
		return nil, errors.New("cannot read CA file")
	}
	roots, err := x509.SystemCertPool()
	if err != nil || roots == nil {
		roots = x509.NewCertPool()
	}
	if !roots.AppendCertsFromPEM(pem) {
		return nil, errors.New("invalid CA file")
	}
	config.RootCAs = roots
	return config, nil
}

func enroll(ctx context.Context, base *url.URL, config *tls.Config, code string) (identity, error) {
	if _, err := decode(code, 32); err != nil {
		return identity{}, errors.New("invalid pairing code")
	}
	pub, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return identity{}, err
	}
	payload, err := json.Marshal(map[string]string{"code": code, "public_key": wire.EncodeToString(pub)})
	if err != nil {
		return identity{}, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint(base, "/agent/enroll"), bytes.NewReader(payload))
	if err != nil {
		return identity{}, errors.New("cannot prepare enrollment request")
	}
	req.Header.Set("Content-Type", "application/json")
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = config
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	rsp, err := client.Do(req)
	if err != nil {
		return identity{}, errors.New("cannot reach enrollment endpoint")
	}
	defer rsp.Body.Close()
	if rsp.StatusCode != http.StatusCreated {
		return identity{}, fmt.Errorf("enrollment rejected (HTTP %d)", rsp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(rsp.Body, maxMessage+1))
	var reply struct {
		ID string `json:"agent_id"`
	}
	if err != nil || len(raw) > maxMessage || json.Unmarshal(raw, &reply) != nil || !agentID.MatchString(reply.ID) {
		return identity{}, errors.New("invalid enrollment response")
	}
	return identity{Server: base.String(), ID: reply.ID, Key: wire.EncodeToString(private.Seed())}, nil
}

type request struct {
	Type      string                     `json:"type"`
	ID        string                     `json:"id"`
	Operation string                     `json:"operation"`
	Arguments map[string]json.RawMessage `json:"arguments"`
}

type agentUpdateRequest struct {
	Version     string `json:"version"`
	ArtifactURL string `json:"artifact_url,omitempty"`
	SHA256      string `json:"sha256"`
	JobID       string `json:"job_id,omitempty"`
}

type agentUpdateHooks struct {
	PackageReady  func(context.Context) bool
	PackageStage  func(context.Context, hostpackages.Request) error
	PackageStatus func(string) (hostpackages.Result, error)
	Observations  *observationManager
	Uninstall     func(context.Context, string) error
	// Stage may verify local readiness, but must not initiate restart. Returned
	// action is invoked only after the accepted response has been sent.
	Stage func(context.Context, agentUpdateRequest) (func(), error)
	// Confirm matches a locally recorded transaction before marking it healthy.
	Confirm       func(context.Context, agentUpdateRequest) error
	UpdateReceipt func(context.Context, string) (any, error)
}

func parseAgentUpdate(args map[string]json.RawMessage, confirm bool) (agentUpdateRequest, bool) {
	var r agentUpdateRequest
	fields := 2
	if !confirm {
		fields += 2
	}
	if !confirm && args["job_id"] != nil {
		fields++
		if json.Unmarshal(args["job_id"], &r.JobID) != nil || !agentupdate.ValidUninstallID(r.JobID) {
			return r, false
		}
	}
	if len(args) != fields || json.Unmarshal(args["version"], &r.Version) != nil ||
		json.Unmarshal(args["sha256"], &r.SHA256) != nil || r.Version == "" || len(r.Version) > 128 ||
		strings.ContainsAny(r.Version, " \t\n\r") {
		return r, false
	}
	digest, err := hex.DecodeString(r.SHA256)
	if err != nil || len(digest) != 32 {
		return r, false
	}
	if !confirm {
		if json.Unmarshal(args["artifact_url"], &r.ArtifactURL) != nil ||
			!agentupdate.MatchesOwnedInventory(args["inventory"], r.Version, "linux-"+runtime.GOARCH, r.SHA256) {
			return r, false
		}
		parsed, err := url.Parse(r.ArtifactURL)
		if err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" || parsed.User != nil || parsed.Fragment != "" {
			return r, false
		}
	}
	return r, true
}

func readServiceStatus(ctx context.Context, args map[string]json.RawMessage) (map[string]any, error) {
	var unit string
	if len(args) != 1 || json.Unmarshal(args["unit"], &unit) != nil || !serviceUnit.MatchString(unit) {
		return nil, errors.New("invalid systemd service unit")
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	raw, err := exec.CommandContext(ctx, "/usr/bin/systemctl", "--no-pager", "show",
		"--property=LoadState", "--property=ActiveState", "--property=SubState", "--", unit).Output()
	if err != nil || len(raw) > 8192 {
		return nil, errors.New("systemd service status not confirmed")
	}
	result := map[string]any{"unit": unit}
	for _, line := range strings.Split(string(raw), "\n") {
		key, value, found := strings.Cut(line, "=")
		if found && (key == "LoadState" || key == "ActiveState" || key == "SubState") {
			if _, duplicate := result[key]; duplicate || !serviceState.MatchString(value) {
				return nil, errors.New("systemd service status not confirmed")
			}
			result[key] = value
		}
	}
	if len(result) != 4 || result["LoadState"] == "not-found" {
		return nil, errors.New("systemd service status not confirmed")
	}
	return result, nil
}

// nativeFile transfers bytes using the agent's ordinary OS permissions.
func nativeFile(op string, args map[string]json.RawMessage) map[string]any {
	fail := func(code string) map[string]any { return map[string]any{"status": "error", "code": code} }
	osError := func(err error) map[string]any {
		switch {
		case errors.Is(err, os.ErrPermission):
			return fail("permission_denied")
		case errors.Is(err, os.ErrNotExist):
			return fail("not_found")
		case errors.Is(err, syscall.EROFS):
			return fail("read_only_filesystem")
		case errors.Is(err, syscall.ENOSPC):
			return fail("no_space")
		default:
			return fail("io_error")
		}
	}
	var path string
	if json.Unmarshal(args["path"], &path) != nil || !filepath.IsAbs(path) || strings.ContainsRune(path, 0) {
		return fail("invalid_arguments")
	}
	// Both nested envelopes must fit a 64 KiB frame; encoded payload uses
	// almost the full frame, leaving room for the request/reply metadata.
	const maxBytes = (maxMessage - 256) / 4 * 3
	var data []byte
	switch op {
	case "file_effect":
		if len(args) != 1 {
			return fail("invalid_arguments")
		}
		info, err := os.Stat(path)
		if errors.Is(err, os.ErrNotExist) {
			return map[string]any{"status": "ok", "effect": "create"}
		}
		if err != nil {
			return osError(err)
		}
		if !info.Mode().IsRegular() {
			return fail("not_regular")
		}
		return map[string]any{"status": "ok", "effect": "change"}
	case "file_read":
		if len(args) != 1 {
			return fail("invalid_arguments")
		}
		f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
		if err != nil {
			return osError(err)
		}
		defer f.Close()
		info, err := f.Stat()
		if err != nil {
			return osError(err)
		}
		if !info.Mode().IsRegular() {
			return fail("not_regular")
		}
		data, err = io.ReadAll(io.LimitReader(f, maxBytes+1))
		if err != nil {
			return osError(err)
		}
		if len(data) > maxBytes {
			return fail("frame_too_large")
		}
		return map[string]any{"status": "ok", "content_base64": base64.StdEncoding.EncodeToString(data), "bytes": len(data)}
	case "file_write", "file_create_guarded", "file_change_guarded":
		var encoded string
		if len(args) != 2 || json.Unmarshal(args["content_base64"], &encoded) != nil || bytes.Equal(args["content_base64"], []byte("null")) {
			return fail("invalid_arguments")
		}
		if len(encoded) > base64.StdEncoding.EncodedLen(maxBytes) {
			return fail("frame_too_large")
		}
		var err error
		data, err = base64.StdEncoding.Strict().DecodeString(encoded)
		if err != nil || base64.StdEncoding.EncodeToString(data) != encoded {
			return fail("invalid_arguments")
		}
	}
	info, err := os.Stat(path)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return osError(err)
		}
		if op == "file_change_guarded" {
			return fail("target_changed")
		}
		// Exclusive create respects the process umask and never replaces
		// a file created concurrently, or the name of a dangling link.
		f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0666)
		if err != nil {
			return osError(err)
		}
		if _, err := f.Write(data); err != nil {
			f.Close()
			return osError(err)
		}
		if err := f.Sync(); err != nil {
			f.Close()
			return osError(err)
		}
		if err := f.Close(); err != nil {
			return osError(err)
		}
		return map[string]any{"status": "ok", "bytes": len(data)}
	}
	if op == "file_create_guarded" {
		return fail("target_changed")
	}
	if !info.Mode().IsRegular() {
		return fail("not_regular")
	}
	f, err := os.OpenFile(path, os.O_WRONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return osError(err)
	}
	defer f.Close()
	opened, err := f.Stat()
	if err != nil {
		return osError(err)
	}
	if !opened.Mode().IsRegular() || !os.SameFile(info, opened) {
		return fail("target_changed")
	}
	// Preserve the actual file inode, user/group, ACLs and hardlinks.
	// Write first so initial failures don't truncate an existing file.
	if _, err := f.WriteAt(data, 0); err != nil {
		return osError(err)
	}
	if err := f.Truncate(int64(len(data))); err != nil {
		return osError(err)
	}
	if err := f.Sync(); err != nil {
		return osError(err)
	}
	if err := f.Close(); err != nil {
		return osError(err)
	}
	return map[string]any{"status": "ok", "bytes": len(data)}
}

func handle(raw []byte) (map[string]any, error) {
	reply, _, err := handleWithUpdates(context.Background(), raw, agentUpdateHooks{})
	return reply, err
}

func handleWithUpdates(ctx context.Context, raw []byte, hooks agentUpdateHooks) (map[string]any, func(), error) {
	var msg request
	parser := json.NewDecoder(bytes.NewReader(raw))
	parser.DisallowUnknownFields()
	if parser.Decode(&msg) != nil || parser.Decode(&struct{}{}) != io.EOF || msg.Type != "request" ||
		!requestID.MatchString(msg.ID) || msg.Arguments == nil || msg.Arguments["operation"] != nil {
		return nil, nil, errors.New("invalid agent request")
	}
	reply := map[string]any{"type": "result", "id": msg.ID}
	if msg.Operation == "health" && len(msg.Arguments) == 0 {
		reply["result"] = map[string]any{"status": "ok", "protocol": 1, "version": agentVersion, "platform": runtime.GOOS + "/" + runtime.GOARCH}
	} else if msg.Operation == "docker_local" {
		var args map[string]any
		raw, _ := json.Marshal(msg.Arguments)
		if json.Unmarshal(raw, &args) != nil {
			reply["error"] = "invalid local Docker request"
		} else {
			reply["result"] = dockerLocal(ctx, args)
		}
	} else if msg.Operation == "host_exec" {
		if args, valid := parseNativeExec(msg.Arguments); valid {
			reply["result"] = runNativeExec(ctx, args)
		} else {
			reply["error"] = "invalid host command arguments"
		}
	} else if msg.Operation == "host_profile" && len(msg.Arguments) == 0 {
		reply["result"] = hostProfile()
	} else if msg.Operation == "observation_start" {
		if result, err := hooks.Observations.startObservation(msg.Arguments); err == nil {
			reply["result"] = result
		} else {
			reply["error"] = err.Error()
		}
	} else if msg.Operation == "file_effect" || msg.Operation == "file_read" || msg.Operation == "file_write" || msg.Operation == "file_create_guarded" || msg.Operation == "file_change_guarded" {
		reply["result"] = nativeFile(msg.Operation, msg.Arguments)
	} else if msg.Operation == "package_worker" {
		if len(msg.Arguments) != 0 {
			reply["error"] = "invalid package worker request"
		} else {
			ready := hooks.PackageReady != nil && hooks.PackageReady(ctx)
			reply["result"] = map[string]any{"available": ready}
		}
	} else if msg.Operation == "package_job" {
		var r hostpackages.Request
		raw, _ := json.Marshal(msg.Arguments)
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		if len(msg.Arguments) != 4 || msg.Arguments["job_id"] == nil || msg.Arguments["action"] == nil || msg.Arguments["all"] == nil || msg.Arguments["packages"] == nil || decoder.Decode(&r) != nil || r.Packages == nil || r.Validate() != nil {
			reply["error"] = "invalid package request"
		} else if hooks.PackageStage == nil {
			reply["error"] = "local package worker unavailable"
		} else if err := hooks.PackageStage(ctx, r); err != nil {
			reply["error"] = "local package job not accepted"
		} else {
			reply["result"] = map[string]any{"status": "accepted", "job_id": r.JobID}
		}
	} else if msg.Operation == "package_job_status" {
		var id string
		offset := 0
		_, hasOffset := msg.Arguments["offset"]
		if (len(msg.Arguments) != 1 && !(len(msg.Arguments) == 2 && hasOffset)) || json.Unmarshal(msg.Arguments["job_id"], &id) != nil || !hostpackages.ValidID(id) || (hasOffset && (string(msg.Arguments["offset"]) == "null" || json.Unmarshal(msg.Arguments["offset"], &offset) != nil || offset < 0)) {
			reply["error"] = "invalid package job id"
		} else if hooks.PackageStatus == nil {
			reply["error"] = "local package worker unavailable"
		} else if result, err := hooks.PackageStatus(id); err != nil {
			reply["error"] = "package job status unavailable"
		} else {
			// Limit the wire response while retaining the complete durable receipt.
			end := len(result.Changes)
			if offset > end {
				offset = end
			}
			if end-offset > 50 {
				end = offset + 50
				next := end
				result.NextOffset = &next
				result.Truncated = true
			}
			rows := result.Changes
			for {
				result.Changes = rows[offset:end]
				encoded, err := json.Marshal(result)
				if err != nil {
					reply["error"] = "package job status unavailable"
					break
				}
				if len(encoded) <= 48*1024 {
					reply["result"] = result
					break
				}
				if end-offset <= 1 {
					reply["error"] = "package job status unavailable"
					break
				}
				end--
				next := end
				result.NextOffset = &next
				result.Truncated = true
			}
		}
	} else if msg.Operation == "package_check" {
		reply["result"] = packageCheck(ctx, msg.Arguments)
	} else if msg.Operation == "service_status" {
		if result, err := readServiceStatus(ctx, msg.Arguments); err == nil {
			reply["result"] = result
		} else {
			reply["error"] = err.Error()
		}
	} else if msg.Operation == "uninstall" {
		var job string
		if len(msg.Arguments) != 1 || json.Unmarshal(msg.Arguments["job_id"], &job) != nil || !agentupdate.ValidUninstallID(job) || hooks.Uninstall == nil {
			reply["error"] = "local agent uninstall worker unavailable"
		} else if err := hooks.Uninstall(ctx, job); err != nil {
			reply["error"] = "local agent uninstall not accepted"
		} else {
			reply["result"] = map[string]any{"status": "accepted", "job_id": job}
		}
	} else if msg.Operation == "update_receipt" {
		var job string
		if len(msg.Arguments) != 1 || json.Unmarshal(msg.Arguments["job_id"], &job) != nil || !agentupdate.ValidUninstallID(job) || hooks.UpdateReceipt == nil {
			reply["error"] = "update receipt unavailable"
		} else if receipt, err := hooks.UpdateReceipt(ctx, job); err == nil {
			reply["result"] = receipt
		} else {
			reply["error"] = "update receipt unavailable"
		}
	} else if msg.Operation == "update" || msg.Operation == "update_confirm" {
		confirm := msg.Operation == "update_confirm"
		r, ok := parseAgentUpdate(msg.Arguments, confirm)
		switch {
		case !ok:
			reply["error"] = "invalid agent update request"
		case confirm && r.Version != agentVersion:
			reply["error"] = "replacement agent version does not match"
		case confirm && hooks.Confirm != nil:
			if err := hooks.Confirm(ctx, r); err == nil {
				reply["result"] = map[string]any{"status": "confirmed", "version": r.Version}
			} else {
				reply["error"] = "agent update confirmation not accepted"
			}
		case !confirm && hooks.Stage != nil:
			launch, err := hooks.Stage(ctx, r)
			if err == nil && launch != nil {
				reply["result"] = map[string]any{"status": "accepted", "version": r.Version}
				return reply, launch, nil
			}
			reply["error"] = "agent update not accepted"
		default:
			reply["error"] = "local agent updater is not configured"
		}
	} else {
		reply["error"] = "unsupported host-agent request"
	}
	return reply, nil, nil
}

func serveSession(ctx context.Context, base *url.URL, id identity, key ed25519.PrivateKey, config *tls.Config, hooks agentUpdateHooks) (bool, error) {
	dialer := *websocket.DefaultDialer
	dialer.TLSClientConfig = config
	dialer.HandshakeTimeout = 10 * time.Second
	ws, rsp, err := dialer.DialContext(ctx, endpoint(base, "/agent/connect"), nil)
	if err != nil {
		if rsp != nil {
			rsp.Body.Close()
		}
		return false, err
	}
	defer ws.Close()
	stop := context.AfterFunc(ctx, func() { ws.Close() })
	defer stop()
	ws.SetReadLimit(maxMessage)
	ws.SetReadDeadline(time.Now().Add(10 * time.Second))
	var challenge struct {
		Type         string `json:"type"`
		Nonce        string `json:"nonce"`
		Observations bool   `json:"observations"`
		HostProfiles bool   `json:"host_profiles"`
	}
	if err = ws.ReadJSON(&challenge); err != nil || challenge.Type != "challenge" {
		return false, errors.New("authentication challenge not received")
	}
	nonce, err := decode(challenge.Nonce, 32)
	if err != nil {
		return false, err
	}
	signature := ed25519.Sign(key, append([]byte(authDomain), nonce...))
	ws.SetWriteDeadline(time.Now().Add(10 * time.Second))
	if err = ws.WriteJSON(map[string]string{"type": "authenticate", "agent_id": id.ID, "signature": wire.EncodeToString(signature)}); err != nil {
		return false, err
	}
	var ready struct {
		Type string `json:"type"`
		ID   string `json:"agent_id"`
	}
	if err = ws.ReadJSON(&ready); err != nil || ready.Type != "ready" || ready.ID != id.ID {
		return false, errors.New("authentication not confirmed")
	}
	ws.SetReadDeadline(time.Now().Add(75 * time.Second))
	ws.SetPingHandler(func(data string) error {
		ws.SetReadDeadline(time.Now().Add(75 * time.Second))
		return ws.WriteControl(websocket.PongMessage, []byte(data), time.Now().Add(5*time.Second))
	})
	var writeMu sync.Mutex
	send := func(message any) error {
		writeMu.Lock()
		defer writeMu.Unlock()
		ws.SetWriteDeadline(time.Now().Add(10 * time.Second))
		return ws.WriteJSON(message)
	}
	sessionCtx, endSession := context.WithCancel(ctx)
	defer endSession()
	// Negotiate this additive frame with the gateway. Old gateways do not
	// advertise it, so they continue to receive exactly the previous protocol.
	if challenge.HostProfiles {
		if err := send(map[string]any{"type": "host_profile", "profile": hostProfile()}); err != nil {
			return true, err
		}
	}
	var acknowledgements chan []string
	if challenge.Observations && hooks.Observations != nil {
		acknowledgements = make(chan []string, 1)
		go func() {
			if pumpObservations(sessionCtx, hooks.Observations.spool, acknowledgements, send) != nil && sessionCtx.Err() == nil {
				ws.Close()
			}
		}()
	}
	for {
		kind, raw, err := ws.ReadMessage()
		if err != nil {
			return true, err
		}
		if kind != websocket.TextMessage {
			return true, errors.New("unexpected WebSocket message")
		}
		ws.SetReadDeadline(time.Now().Add(75 * time.Second))
		if acknowledgements != nil {
			var ack observationAck
			if json.Unmarshal(raw, &ack) == nil && ack.Type == "observation_ack" {
				select {
				case acknowledgements <- ack.IDs:
					continue
				default:
					return true, errors.New("unexpected observation acknowledgement")
				}
			}
		}
		reply, launch, err := handleWithUpdates(ctx, raw, hooks)
		if err != nil {
			return true, err
		}
		if err = send(reply); err != nil {
			return true, err
		}
		if launch != nil {
			launch()
		}
	}
}

func run(ctx context.Context, args []string, input io.Reader) error {
	if len(args) == 0 {
		return errors.New("usage: thelyn-host-agent enroll|connect")
	}
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	mode := args[0]
	state := flags.String("state", "", "path to agent identity")
	server := flags.String("server", "", "HTTP or HTTPS server origin for enrollment")
	ca := flags.String("ca-file", "", "optional CA certificate file")
	systemUpdater := flags.Bool("system-updater", systemUpdaterDefault(), "hand exact updates to the installed SYSTEM one-shot")
	if err := flags.Parse(args[1:]); err != nil {
		return err
	}
	if flags.NArg() != 0 || *state == "" {
		return errors.New("expected --state without positional arguments")
	}
	config, err := tlsConfig(*ca)
	if err != nil {
		return err
	}
	switch mode {
	case "enroll":
		if *systemUpdater {
			return errors.New("system updater is a connect option")
		}
		base, err := origin(*server)
		if err != nil {
			return err
		}
		code, err := bufio.NewReader(io.LimitReader(input, 128)).ReadString('\n')
		if err != nil && !errors.Is(err, io.EOF) {
			return errors.New("cannot read pairing code")
		}
		if _, err = decode(strings.TrimSpace(code), 32); err != nil {
			return errors.New("invalid pairing code")
		}
		file, err := os.OpenFile(*state, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return errors.New("cannot create new agent identity file")
		}
		keep := false
		defer func() {
			file.Close()
			if !keep {
				os.Remove(*state)
			}
		}()
		id, err := enroll(ctx, base, config, strings.TrimSpace(code))
		if err != nil {
			return err
		}
		if err = json.NewEncoder(file).Encode(id); err != nil {
			return err
		}
		if err = file.Sync(); err != nil {
			return err
		}
		if err = file.Close(); err != nil {
			return err
		}
		keep = true
		return nil
	case "connect":
		before, err := os.Lstat(*state)
		if err != nil || !before.Mode().IsRegular() {
			return errors.New("agent identity must be a private regular file")
		}
		file, err := os.Open(*state)
		if err != nil {
			return errors.New("cannot open agent identity")
		}
		info, err := file.Stat()
		if err != nil || !os.SameFile(before, info) || info.Mode().Perm()&0077 != 0 {
			file.Close()
			return errors.New("agent identity must be a private regular file")
		}
		raw, err := io.ReadAll(io.LimitReader(file, maxMessage+1))
		file.Close()
		var id identity
		if err != nil || len(raw) > maxMessage || json.Unmarshal(raw, &id) != nil || !agentID.MatchString(id.ID) {
			return errors.New("invalid agent identity")
		}
		base, err := origin(id.Server)
		if err != nil {
			return err
		}
		seed, err := decode(id.Key, ed25519.SeedSize)
		if err != nil {
			return err
		}
		key := ed25519.NewKeyFromSeed(seed)
		delay := time.Second
		hooks := agentUpdateHooks{}
		if *systemUpdater {
			if os.Geteuid() == 0 {
				return errors.New("SYSTEM host agent must run as its non-root service account")
			}
			hooks = systemUpdateHooks(systemUpdateDrop, "/proc/self/exe", config)
		}
		hooks.Observations, _ = openObservations(ctx, *state)
		for ctx.Err() == nil {
			ready, _ := serveSession(ctx, base, id, key, config, hooks)
			if ready {
				delay = time.Second
			}
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil
			case <-timer.C:
			}
			delay = min(delay*2, 30*time.Second)
		}
		return nil
	default:
		return errors.New("expected enroll or connect")
	}
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--version" {
		fmt.Println(agentVersion)
		return
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if err := run(ctx, os.Args[1:], os.Stdin); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

// The previous environment setting remains valid for deployed drop-ins.
func systemUpdaterDefault() bool {
	if value, ok := os.LookupEnv("THELYN_AGENT_SYSTEM_UPDATER"); ok {
		return value == "1"
	}
	return os.Getenv("ROOTINE_AGENT_SYSTEM_UPDATER") == "1"
}

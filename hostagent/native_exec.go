package main

// General native commands use the already authenticated session and the
// existing service identity. The gateway's central policy decides whether
// a request may be sent; this layer only parses and executes its argv.
import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

const nativeExecDefaultTimeout = 30
const nativeExecMaxTimeout = 35         // Leaves time to deliver completion on the existing 40-second request.
const nativeExecOutputLimit = 16 * 1024 // Each stream, base64 encoded within the existing message limit.

type nativeExecArguments struct {
	Argv    []string
	Cwd     string
	Env     map[string]string
	Timeout int
}

func parseNativeExec(fields map[string]json.RawMessage) (nativeExecArguments, bool) {
	var args nativeExecArguments
	args.Timeout = nativeExecDefaultTimeout
	for key := range fields {
		switch key {
		case "argv", "cwd", "env", "timeout_seconds":
		default:
			return args, false
		}
	}
	var argv []*string
	if json.Unmarshal(fields["argv"], &argv) != nil || len(argv) == 0 {
		return args, false
	}
	for _, part := range argv {
		if part == nil || strings.ContainsRune(*part, 0) {
			return args, false
		}
		args.Argv = append(args.Argv, *part)
	}
	if args.Argv[0] == "" {
		return args, false
	}
	if raw, ok := fields["cwd"]; ok {
		if json.Unmarshal(raw, &args.Cwd) != nil || args.Cwd == "" || strings.ContainsRune(args.Cwd, 0) {
			return args, false
		}
	}
	if raw, ok := fields["env"]; ok {
		var values map[string]*string
		if json.Unmarshal(raw, &values) != nil || values == nil {
			return args, false
		}
		args.Env = make(map[string]string, len(values))
		for key, value := range values {
			if key == "" || strings.ContainsAny(key, "=\x00") || value == nil || strings.ContainsRune(*value, 0) {
				return args, false
			}
			args.Env[key] = *value
		}
	}
	if raw, ok := fields["timeout_seconds"]; ok {
		if bytes.Equal(raw, []byte("null")) || json.Unmarshal(raw, &args.Timeout) != nil ||
			args.Timeout < 1 || args.Timeout > nativeExecMaxTimeout {
			return args, false
		}
	}
	return args, true
}

type nativeExecBuffer struct {
	data      bytes.Buffer
	Truncated bool
}

// Continue draining the process even if the bounded response is full.
func (buffer *nativeExecBuffer) Write(content []byte) (int, error) {
	remaining := nativeExecOutputLimit - buffer.data.Len()
	if remaining < len(content) {
		buffer.Truncated = true
		if remaining > 0 {
			_, _ = buffer.data.Write(content[:remaining])
		}
	} else {
		_, _ = buffer.data.Write(content)
	}
	return len(content), nil
}

// An explicit PATH override must also apply to executable lookup. Resolve
// relative search entries against the selected working directory.
func nativeExecPath(args nativeExecArguments) (string, error) {
	name := args.Argv[0]
	path, overridden := args.Env["PATH"]
	if !overridden || strings.ContainsRune(name, '/') {
		return name, nil
	}
	cwd := args.Cwd
	if cwd == "" {
		cwd = "."
	}
	base, err := filepath.Abs(cwd)
	if err != nil {
		return "", err
	}
	directories := filepath.SplitList(path)
	if path == "" {
		directories = []string{""}
	}
	for _, directory := range directories {
		if !filepath.IsAbs(directory) {
			directory = filepath.Join(base, directory)
		}
		candidate := filepath.Join(directory, name)
		info, err := os.Stat(candidate)
		if err == nil && info.Mode().IsRegular() && info.Mode().Perm()&0111 != 0 {
			return candidate, nil
		}
	}
	return "", exec.ErrNotFound
}

func execFailure(err error) string {
	switch {
	case errors.Is(err, os.ErrPermission):
		return "permission_denied"
	case errors.Is(err, os.ErrNotExist), errors.Is(err, exec.ErrNotFound):
		return "not_found"
	default:
		return "could_not_start"
	}
}

func runNativeExec(ctx context.Context, args nativeExecArguments) map[string]any {
	result := map[string]any{
		"status": "start_failed", "exit_code": nil, "signal": nil,
		"stdout_base64": "", "stderr_base64": "",
		"stdout_truncated": false, "stderr_truncated": false, "failure": nil,
	}
	path, err := nativeExecPath(args)
	if err != nil {
		result["failure"] = execFailure(err)
		return result
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(args.Timeout)*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, args.Argv[1:]...)
	cmd.Args[0] = args.Argv[0]
	cmd.Dir = args.Cwd
	if args.Env != nil {
		cmd.Env = cmd.Environ()
		keys := make([]string, 0, len(args.Env))
		for key := range args.Env {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		for _, key := range keys {
			cmd.Env = append(cmd.Env, key+"="+args.Env[key])
		}
	}
	// The Agent keeps its ordinary OS privileges. Place the child in its
	// own group so timeout cancels a shell pipeline as well as its parent.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		err := syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		if errors.Is(err, syscall.ESRCH) {
			return os.ErrProcessDone
		}
		return err
	}
	cmd.WaitDelay = 2 * time.Second
	var stdout, stderr nativeExecBuffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err = cmd.Run()
	result["stdout_base64"] = base64.StdEncoding.EncodeToString(stdout.data.Bytes())
	result["stderr_base64"] = base64.StdEncoding.EncodeToString(stderr.data.Bytes())
	result["stdout_truncated"], result["stderr_truncated"] = stdout.Truncated, stderr.Truncated
	if cmd.ProcessState != nil {
		if state, ok := cmd.ProcessState.Sys().(syscall.WaitStatus); ok && state.Signaled() {
			result["signal"] = int(state.Signal())
		} else if cmd.ProcessState.ExitCode() >= 0 {
			result["exit_code"] = cmd.ProcessState.ExitCode()
		}
	}
	switch {
	case err == nil:
		result["status"], result["exit_code"] = "exited", 0
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		result["status"], result["failure"] = "timed_out", "execution_timeout"
		// The timeout is not a normal command exit, even if a final code was observed.
		result["exit_code"] = nil
	case errors.Is(ctx.Err(), context.Canceled), errors.Is(err, exec.ErrWaitDelay):
		result["status"], result["failure"] = "unconfirmed", "execution_interrupted"
		result["exit_code"] = nil
	case cmd.ProcessState != nil:
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			result["status"] = "exited"
		} else {
			result["status"], result["failure"], result["exit_code"] = "unconfirmed", "execution_interrupted", nil
		}
	default:
		result["failure"] = execFailure(err)
	}
	return result
}

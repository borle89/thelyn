package main

import (
 "bytes"
 "context"
 "encoding/json"
 "io"
 "net"
 "net/http"
 "regexp"
 "time"
)

var dockerSocket = "/var/run/docker.sock"
var dockerLocalPaths = map[string]*regexp.Regexp{
 "GET": regexp.MustCompile(`^/(networks|volumes|networks/[A-Za-z0-9_.-]+|volumes/[A-Za-z0-9_.-]+|containers/[A-Za-z0-9_.-]+/json|containers/json\?all=1&filters=%7B%22volume%22%3A\+%5B%22[A-Za-z0-9_.-]+%22%5D%7D)$`),
 "POST": regexp.MustCompile(`^/(containers/create\?name=[A-Za-z0-9_.-]+|containers/[a-f0-9]{64}/rename\?name=[A-Za-z0-9_.-]+|containers/[a-f0-9]{64}/(start|stop|restart|pause|unpause)|networks/create|volumes/create|networks/[a-f0-9]{64}/(connect|disconnect))$`),
 "DELETE": regexp.MustCompile(`^/(containers/[a-f0-9]{64}\?force=false&v=false|networks/[a-f0-9]{64}|volumes/[A-Za-z0-9_.-]+\?force=false)$`),
}

func dockerLocal(ctx context.Context, args map[string]any) map[string]any {
 fail := func() map[string]any { return map[string]any{"error": "local Docker response not confirmed"} }
 if len(args) != 3 { return fail() }
 method, mok := args["method"].(string)
 path, pok := args["path"].(string)
 data, exists := args["data"]
 pattern, validMethod := dockerLocalPaths[method]
 if !mok || !pok || !exists || !validMethod || !pattern.MatchString(path) { return fail() }
 if (method == "GET" || method == "DELETE") && data != nil { return fail() }
 var body io.Reader
 if data != nil { encoded, err := json.Marshal(data); if err != nil { return fail() }; body = bytes.NewReader(encoded) }
 transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
  return (&net.Dialer{}).DialContext(ctx, "unix", dockerSocket)
 }}
 defer transport.CloseIdleConnections()
 client := &http.Client{Transport: transport, Timeout: 30*time.Second}
 req, err := http.NewRequestWithContext(ctx, method, "http://docker"+path, body)
 if err != nil { return fail() }
 req.Header.Set("Content-Type", "application/json")
 resp, err := client.Do(req); if err != nil { return fail() }; defer resp.Body.Close()
 raw, err := io.ReadAll(io.LimitReader(resp.Body, 44001)); if err != nil || len(raw)>44000 { return fail() }
 return map[string]any{"status": resp.StatusCode, "body": string(raw)}
}

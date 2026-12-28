package main

import (
 "context"
 "encoding/json"
 "io"
 "net"
 "net/http"
 "path/filepath"
 "testing"
)

func TestDockerLocalSocket(t *testing.T) {
 socket := filepath.Join(t.TempDir(), "docker.sock")
 listener, err := net.Listen("unix", socket)
 if err != nil { t.Fatal(err) }
 defer listener.Close()
 previous := dockerSocket
 dockerSocket = socket
 defer func() { dockerSocket = previous }()
 seen := make(chan map[string]any, 1)
 server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
  raw, _ := io.ReadAll(r.Body)
  var body map[string]any
  if err := json.Unmarshal(raw, &body); err != nil { t.Error(err) }
  seen <- body
  w.WriteHeader(http.StatusCreated)
  _, _ = w.Write([]byte(`{"Id":"fixture"}`))
 })}
 defer server.Close()
 go server.Serve(listener)
 result := dockerLocal(context.Background(), map[string]any{"method":"POST", "path":"/containers/create?name=example", "data":map[string]any{"Env":[]string{"TOKEN=private"}, "Healthcheck":map[string]any{"Test":[]string{"CMD", "echo", "two words"}}}})
 if result["status"] != http.StatusCreated { t.Fatalf("unexpected result: %v", result) }
 body := <-seen
 if body["Env"].([]any)[0] != "TOKEN=private" { t.Fatalf("environment missing: %v", body) }
 health := body["Healthcheck"].(map[string]any)["Test"].([]any)
 if len(health) != 3 || health[2] != "two words" { t.Fatalf("healthcheck missing: %v", health) }
 bad := dockerLocal(context.Background(), map[string]any{"method":"POST", "path":"/images/create", "data":nil})
 if bad["error"] == nil { t.Fatal("unrelated endpoint accepted") }
}

func TestDockerLocalRemainingPaths(t *testing.T) {
 id := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
 cases := []struct { method, path string; allowed bool }{
  {"GET", "/networks", true}, {"GET", "/volumes", true},
  {"GET", "/containers/json?all=1&filters=%7B%22volume%22%3A+%5B%22data%22%5D%7D", true},
  {"POST", "/volumes/create", true}, {"POST", "/networks/create", true},
  {"POST", "/networks/"+id+"/connect", true}, {"POST", "/networks/"+id+"/disconnect", true},
  {"DELETE", "/containers/"+id+"?force=false&v=false", true},
  {"DELETE", "/networks/"+id, true}, {"DELETE", "/volumes/data?force=false", true},
  {"DELETE", "/volumes/data?force=true", false}, {"DELETE", "/networks/short", false},
  {"POST", "/networks/"+id+"/delete", false}, {"GET", "/containers/json?all=1", false},
 }
 for _, c := range cases {
  pattern, ok := dockerLocalPaths[c.method]
  if got := ok && pattern.MatchString(c.path); got != c.allowed { t.Errorf("%s %s: got %v", c.method, c.path, got) }
 }
}

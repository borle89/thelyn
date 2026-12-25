package main

// Host profiles make distinctions between observed host facts and unknown
// facts. Only fixed Linux OS/kernel paths and local network interfaces are read.
// In particular, no command is executed and no credentials, serial numbers,
// environment variables, process arguments, or application configurations are read.
import (
	"bufio"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"unicode"
)

const profileMaxItems = 32

func profileText(value string) string {
	value = strings.TrimSpace(value)
	if len(value) > 160 {
		return ""
	}
	for _, r := range value {
		if unicode.IsControl(r) {
			return ""
		}
	}
	return value
}

func profileRead(path string) (string, bool) {
	f, err := os.Open(path)
	if err != nil {
		return "", false
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 32769))
	if err != nil || len(data) > 32768 {
		return "", false
	}
	return string(data), true
}

func profileFields(raw string, separator string) map[string]string {
	result := map[string]string{}
	scanner := bufio.NewScanner(strings.NewReader(raw))
	for scanner.Scan() {
		fields := strings.SplitN(scanner.Text(), separator, 2)
		if len(fields) != 2 {
			continue
		}
		key := strings.TrimSpace(fields[0])
		// First value is sufficient for per-CPU data; never interpret shell syntax.
		if _, exists := result[key]; !exists {
			value := strings.TrimSpace(fields[1])
			if len(value) >= 2 && value[0] == '"' && value[len(value)-1] == '"' {
				value, _ = strconv.Unquote(value)
			} else if len(value) >= 2 && value[0] == '\'' && value[len(value)-1] == '\'' {
				value = value[1:len(value)-1]
			}
			result[key] = profileText(value)
		}
	}
	return result
}

func profileOS() map[string]any {
	result := map[string]any{"status": "unknown", "source": "os-release", "distribution": nil, "version": nil, "name": nil}
	for _, path := range []string{"/etc/os-release", "/usr/lib/os-release"} {
		raw, ok := profileRead(path)
		if !ok {
			continue
		}
		fields := profileFields(raw, "=")
		result["status"] = "partial"
		for key, field := range map[string]string{"distribution": "ID", "version": "VERSION_ID", "name": "PRETTY_NAME"} {
			if value := fields[field]; value != "" {
				result[key] = value
			}
		}
		if result["distribution"] != nil && result["version"] != nil && result["name"] != nil {
			result["status"] = "observed"
		}
		break
	}
	return result
}

func profileCPU() map[string]any {
	result := map[string]any{"status": "partial", "source": "runtime-and-proc-cpuinfo", "logical_cpus": runtime.NumCPU(), "model": nil}
	if raw, ok := profileRead("/proc/cpuinfo"); ok {
		fields := profileFields(raw, ":")
		for _, key := range []string{"model name", "Hardware", "Processor"} {
			if fields[key] != "" {
				result["model"] = fields[key]
				result["status"] = "observed"
				break
			}
		}
	}
	return result
}

func profileMemory() map[string]any {
	result := map[string]any{"status": "unknown", "source": "proc-meminfo", "total_bytes": nil}
	if raw, ok := profileRead("/proc/meminfo"); ok {
		fields := strings.Fields(profileFields(raw, ":")["MemTotal"])
		if len(fields) == 2 && fields[1] == "kB" {
			if amount, err := strconv.ParseUint(fields[0], 10, 64); err == nil && amount > 0 && amount <= uint64(1<<63-1)/1024 {
				result["total_bytes"] = amount * 1024
				result["status"] = "observed"
			}
		}
	}
	return result
}

func profileDisks() map[string]any {
	items := []map[string]any{}
	result := map[string]any{"status": "unknown", "source": "sysfs-block-and-statfs", "items": items, "root_total_bytes": nil}
	devices, err := os.ReadDir("/sys/block")
	if err == nil {
		result["status"] = "observed"
		for _, dev := range devices {
			name := profileText(dev.Name())
			if len(items) >= profileMaxItems {
				result["status"] = "partial"
				break
			}
			if name == "" || strings.HasPrefix(name, "loop") || strings.HasPrefix(name, "ram") {
				continue
			}
			item := map[string]any{"name": name, "size_bytes": nil, "rotational": nil}
			if raw, ok := profileRead(filepath.Join("/sys/block", name, "size")); ok {
				if size, err := strconv.ParseUint(strings.TrimSpace(raw), 10, 64); err == nil && size <= uint64(1<<63-1)/512 {
					item["size_bytes"] = size * 512
				}
			}
			if raw, ok := profileRead(filepath.Join("/sys/block", name, "queue/rotational")); ok {
				switch strings.TrimSpace(raw) {
				case "0":
					item["rotational"] = false
				case "1":
					item["rotational"] = true
				}
			}
			if item["size_bytes"] == nil || item["rotational"] == nil {
				result["status"] = "partial"
			}
			items = append(items, item)
		}
	}
	result["items"] = items
	var fs syscall.Statfs_t
	if syscall.Statfs("/", &fs) == nil && fs.Bsize > 0 && fs.Blocks <= uint64(1<<63-1)/uint64(fs.Bsize) {
		result["root_total_bytes"] = fs.Blocks * uint64(fs.Bsize)
		if result["status"] == "unknown" {
			result["status"] = "partial"
		}
	} else if result["status"] == "observed" {
		result["status"] = "partial"
	}
	return result
}

func profileNetwork() map[string]any {
	items := []map[string]any{}
	result := map[string]any{"status": "unknown", "source": "net-interfaces", "interfaces": items}
	if interfaces, err := net.Interfaces(); err == nil {
		result["status"] = "observed"
		for _, iface := range interfaces {
			if len(items) >= profileMaxItems {
				result["status"] = "partial"
				break
			}
			name := profileText(iface.Name)
			if name == "" {
				result["status"] = "partial"
				continue
			}
			addresses := []string{}
			addrs, err := iface.Addrs()
			complete := err == nil
			for _, addr := range addrs {
				if len(addresses) >= 8 {
					complete = false
					break
				}
				value := profileText(addr.String())
				if value == "" {
					complete = false
				} else {
					addresses = append(addresses, value)
				}
			}
			if !complete {
				result["status"] = "partial"
			}
			items = append(items, map[string]any{"name": name, "up": iface.Flags&net.FlagUp != 0, "mtu": iface.MTU, "addresses": addresses, "addresses_complete": complete})
		}
	}
	result["interfaces"] = items
	return result
}

// Detect executable files at standard Linux locations, not whether the service
// is running or whether the operator can use it. Empty is not proof of absence.
func profileTools(names []string) map[string]any {
	detected := []string{}
	for _, name := range names {
		for _, dir := range []string{"/usr/bin", "/usr/sbin", "/bin", "/sbin", "/usr/local/bin", "/usr/local/sbin"} {
			if info, err := os.Stat(filepath.Join(dir, name)); err == nil && info.Mode().IsRegular() && info.Mode().Perm()&0111 != 0 {
				detected = append(detected, name)
				break
			}
		}
	}
	status := "observed"
	if len(detected) == 0 {
		status = "not_detected"
	}
	return map[string]any{"status": status, "source": "standard-linux-executable-paths", "detected": detected}
}

func hostProfile() map[string]any {
	return map[string]any{
		"schema_version": 1,
		"agent_version": agentVersion,
		"platform": runtime.GOOS + "/" + runtime.GOARCH,
		"os": profileOS(), "cpu": profileCPU(), "memory": profileMemory(),
		"disks": profileDisks(), "network": profileNetwork(),
		"package_managers": profileTools([]string{"apt-get", "dnf", "apk"}),
		"runtimes": profileTools([]string{"docker", "podman", "pveversion"}),
	}
}

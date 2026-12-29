package hostpackages

import "testing"

func TestExactAvailableVersionProvenance(t *testing.T) {
	rows := []Candidate{{Name: "docker-ce", Available: "2"}, {Name: "pve-manager", Available: "3"}, {Name: "openssl", Available: "4"}, {Name: "ambiguous", Available: "5"}, {Name: "docker-other", Available: "6"}}
	enrichPolicy(rows, `docker-ce:
  Version table:
     2 500
        500 https://download.docker.com/linux/debian stable amd64 Packages
     1 500
        500 https://deb.debian.org/debian stable/main amd64 Packages
pve-manager:
  Version table:
     3 500
        500 https://enterprise.proxmox.com/debian/pve stable/pve-enterprise amd64 Packages
openssl:
  Version table:
     4 500
        500 https://security.debian.org/debian-security stable-security/main amd64 Packages
ambiguous:
  Version table:
     5 500
        500 https://secret:password@download.docker.com/linux/debian stable amd64 Packages
        500 https://private.example/repo stable/main amd64 Packages
docker-other:
  Version table:
     6 500
        500 https://private.example/repo stable/main amd64 Packages
`)
	for i, want := range []string{"docker", "proxmox", "linux", "unknown", "unknown"} {
		if rows[i].Category != want {
			t.Fatalf("%+v", rows[i])
		}
	}
	if rows[3].Origin != "" || rows[4].Origin != "" {
		t.Fatal(rows)
	}
}

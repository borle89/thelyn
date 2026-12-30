# Release discovery

Thelyn Community 1.0.1 has a distribution-defined public release catalog
for both Core and Agent releases. The shared gateway uses that catalog
when present. A standalone installation reads the same distribution source;
the existing environment catalog URL does not override it. The selected
release channel applies to both Core and Agent. Use the existing gateway
socket for connected deployments rather than creating duplicate checkers.

If a development or local build has no distribution-defined release source,
the gateway can use a configured authenticated repository connection, and a
standalone catalog can be configured through the matching Compose overlay.
In a distribution build these alternative sources do not replace the
official release identity. A private GitHub acceptance repository may not
be accessible anonymously; in that case the public channel is unavailable
until the corresponding release is actually published and accessible.

Both paths fetch metadata only, every 60 minutes, and never download or activate packages. Use **Updates → Check now** or `operation_query` with `release-check.refresh` for a manual refresh. `release-check.status` reads the same cached result used by the web UI.

Thelyn and Host Agent tags are tracked independently. The public update channel is selected in MCP Settings and persisted internally. Stable is the default and contains final releases; Beta contains publicly published prereleases. The private development catalog is not a public channel. A public version is shown only when the distribution catalog can confirm it. Failed or incomplete checks leave the last successful data visible as stale, not current. A failed initial check remains unavailable.

The update screen distinguishes these cases:

- **No public release source:** this build has no distribution-defined
  public release catalogue. Choosing Stable or Beta does not expose an unpublished build or prove the installation is up to date.
- **Not checked:** a source is available but there is no successful
  current result; use **Check now**.
- **Stale or unavailable:** a current comparison cannot be confirmed.
  An older result is not proof of the current release.
- **Current result, no published version in the selected channel:** the
  catalogue was retrieved, but no matching release exists for that
  channel. This is different from a failed catalogue request.

The distribution-defined public source takes precedence over explicitly configured local or repository-backed catalogs.
Selecting a channel never performs an update or downgrade. Releases before 1.1.1-rc.3 provide version checking without an Update button. Use the [manual upgrade guide](UPGRADE.md) for these installations; standard installations from rc.3 can offer the explicit button for confirmed newer published versions.

The repository-backed gateway reports its enrolled roster directly, including newly paired or offline agents; the standalone catalog may use configured agent links and the gateway socket. A missing agent report remains unknown. Matching a platform and finding a newer release is not proof of protocol compatibility; update execution continues to enforce its own compatibility checks and is outside this checker.

The Compose overlays pass the running Thelyn image reference to version discovery. Versioned tags (including the existing `-https` image variant) can be compared with the release list. A floating or digest-pinned image does not establish an installed release number, so its status remains unknown.

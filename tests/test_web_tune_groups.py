"""Tune category rendering does not invent provenance or change package selection."""
from html.parser import HTMLParser
import unittest
from homelab_commander.web_tune import render_candidate_groups


class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.groups = []
        self.packages = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "details":
            self.groups.append(attrs)
        if tag == "input" and attrs.get("name") == "package":
            self.packages.append(attrs["value"])


def row(name, category=None, origin=None):
    return {"name": name, "category": category, "origin": origin,
            "installed_version": "<old>", "available_version": "new"}


class TuneCandidateGroups(unittest.TestCase):
    def render(self, rows, report=None, install=True, german=False):
        html = render_candidate_groups(rows, report or {}, install,
                                      lambda en, de: de if german else en)
        parser = Parser()
        parser.feed(html)
        return html, parser

    def test_categories_collapsed_and_one_checkbox_per_candidate(self):
        rows = [row('linux-image', 'linux', 'Debian'), row('pve', 'proxmox', 'Proxmox'),
                row('docker-ce', 'docker', 'Docker'), row('runtime', 'container', 'repo'),
                row('pve-no-origin', 'proxmox'), row('docker-name'), row('<bad>', 'invalid', 'repo')]
        html, parsed = self.render(rows)
        self.assertEqual([x['data-category'] for x in parsed.groups],
                         ['linux', 'proxmox', 'docker', 'container', 'unknown'])
        self.assertFalse(any('open' in x for x in parsed.groups))
        self.assertCountEqual(parsed.packages, [x['name'] for x in rows])
        self.assertIn('Unknown / other (3)', html)
        self.assertNotIn('<bad>', html)
        self.assertIn('&lt;old&gt;', html)

    def test_complete_counts_show_remote_groups_and_page_counts(self):
        rows = [row('debian', 'linux', 'Debian')]
        counts = dict(linux=101, proxmox=2, docker=0, container=0, unknown=0)
        html, parsed = self.render(rows, dict(total=103, next_offset=100, category_counts=counts), german=True)
        self.assertIn('Linux (101 insgesamt, 1 auf dieser Seite)', html)
        self.assertIn('Proxmox (2 insgesamt, 0 auf dieser Seite)', html)
        self.assertIn('Keine Kandidaten dieser Gruppe auf dieser Seite.', html)
        self.assertEqual(parsed.packages, ['debian'])

    def test_legacy_or_untrusted_aggregate_counts_only_current_page(self):
        rows = [row('docker-in-name')]
        for report in [dict(total=201, next_offset=100),
                       dict(total=201, next_offset=100, category_counts=dict(linux=201, proxmox=0, docker=0, container=0, unknown=0)),
                       dict(total=1, truncated=True, category_counts=dict(linux=0, proxmox=0, docker=0, container=0, unknown=1))]:
            html, parsed = self.render(rows, report, install=False)
            self.assertIn('Unknown / other (1 on this page)', html)
            self.assertEqual(parsed.packages, [])
            self.assertNotIn('201 total', html)

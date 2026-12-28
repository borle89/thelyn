"""Exercise the served frontend against the rendered API creation form."""
from html.parser import HTMLParser
import json
import shutil
import subprocess
import unittest

from homelab_commander.web_target_headers import _create_forms
from homelab_commander.web_ui import MOBILE_NAV_JS


class Examples(HTMLParser):
    def __init__(self):
        super().__init__()
        self.examples = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'pre' and 'data-operation-example' in attrs:
            self.current = attrs['data-operation-example']
            self.examples[self.current] = ''

    def handle_data(self, data):
        if self.current:
            self.examples[self.current] += data

    def handle_endtag(self, tag):
        if tag == 'pre':
            self.current = None


class SampleBrowserTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is required for the frontend harness')
    def test_selected_sample_and_preservation(self):
        editor = type('Editor', (), {'paths': {'rest': None}})()
        parser = Examples()
        parser.feed(_create_forms(editor, 'fixture', lambda en, de: en))
        self.assertEqual(set(parser.examples), {'rest', 'soap', 'websocket'})
        for sample in parser.examples.values():
            self.assertIsInstance(json.loads(sample), dict)
        harness = r"""
const assert = require('assert'), vm = require('vm');
const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const examples = Object.entries(payload.examples).map(([key, text]) =>
  ({dataset: {operationExample: key}, textContent: text}));
const protocol = {value: 'rest'}, operations = {value: payload.examples.rest,
  dispatchEvent: event => { assert.equal(event.type, 'input'); }};
let click;
const form = {querySelector: selector => selector.includes('protocol') ? protocol : operations,
  querySelectorAll: () => examples};
const button = {hidden: true, closest: () => form,
  addEventListener: (event, fn) => { click = fn; }};
global.document = {documentElement: {lang: 'en'},
  querySelectorAll: selector => selector === '[data-use-operation-example]' ? [button] : [],
  getElementById: () => null};
global.window = {confirm: () => { throw new Error('unexpected additional confirmation'); }};
vm.runInThisContext(payload.script);
assert.equal(button.hidden, false);
protocol.value = 'soap';
assert.equal(operations.value, payload.examples.rest);
click(); assert.equal(operations.value, payload.examples.soap);
operations.value = '{"custom":true}'; protocol.value = 'websocket';
assert.equal(operations.value, '{"custom":true}');
click(); assert.equal(operations.value, payload.examples.websocket);
operations.value = ''; protocol.value = 'rest';
click(); assert.equal(operations.value, payload.examples.rest);
protocol.value = 'unknown'; click(); assert.equal(operations.value, payload.examples.rest);
"""
        result = subprocess.run(['node', '-e', harness], input=json.dumps(
            {'script': MOBILE_NAV_JS, 'examples': parser.examples}), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

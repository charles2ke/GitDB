"""Checks the hosted page's GitHub API request contract."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
PAGE = Path(__file__).parents[1] / "site" / "index.html"


def test_write_requests_send_json_content_type() -> None:
    if NODE is None:
        pytest.skip("needs Node.js")

    html = PAGE.read_text(encoding="utf-8")
    _, marker, tail = html.partition("<script>")
    script, end_marker, _ = tail.partition("</script>")
    assert marker and end_marker
    start = script.index("async function github(")
    end = script.index("function joinPath(", start)
    function = script[start:end]
    program = r"""
const assert = require("node:assert/strict");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const requests = [];
const session = { token: "token", demo: false };
const fetch = async (_url, options) => {
  requests.push(options);
  return { ok: true, json: async () => ({}) };
};
const github = new Function(
  "session", "fetch", "GitHubError",
  `${input.function}; return github;`,
)(session, fetch, Error);
(async () => {
  await github("/read");
  await github("/write", { method: "POST", body: { value: 1 } });
  await github("/update", { method: "PATCH", body: { value: 2 } });
  assert.equal(requests[0].headers["Content-Type"], undefined);
  assert.equal(requests[1].headers["Content-Type"], "application/json");
  assert.equal(requests[1].body, JSON.stringify({ value: 1 }));
  assert.equal(requests[2].headers["Content-Type"], "application/json");
  assert.equal(requests[2].body, JSON.stringify({ value: 2 }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    done = subprocess.run(
        [str(NODE), "-e", program],
        input=json.dumps({"function": function}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr

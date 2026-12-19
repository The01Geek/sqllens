# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Render the memory-admin widget in headless Chromium against a stub host (#414).

Skipped when no Chromium-family binary is found; set ``SQLLENS_TEST_CHROMIUM``
to a binary path to run it.
"""

from __future__ import annotations

import html as html_module
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from sqllens.ui import load_widget_html

from .test_access_rules_widget_render import CHROMIUM

pytestmark = pytest.mark.skipif(CHROMIUM is None, reason="headless Chromium not available")

WIDE = [f"group-with-a-rather-long-name-{i}" for i in range(6)]
XSS = "<img src=x onerror=alert(1)>"


def _mem(i: int, groups: Any, question: str) -> dict[str, Any]:
    return {
        "memory_id": f"{i:08d}-aaaa-bbbb-cccc-00000000000{i}",
        "memory_type": "tool_usage",
        "question": question,
        "sql": "SELECT 1",
        "timestamp": f"2026-05-0{i}T00:00:00Z",
        "hit_count": i,
        "groups": groups,
    }


MEMORIES = [
    _mem(1, ["finance", "sales"], "two names"),
    _mem(2, WIDE, "wide chips"),
    _mem(3, ["a, b"], "comma name"),
    _mem(4, ["untagged"], "named untagged"),
    _mem(5, ["unreadable"], "named unreadable"),
    _mem(6, [XSS], "html name"),
    _mem(7, [], "empty list"),
    _mem(8, None, "null groups"),
]
FILLER = [_mem(9, ["zz-filler"], f"filler {i}") for i in range(52)]
OTHER = [_mem(9, ["other"], "after reload")]

# Stub host routing by tool name. `window.__lists` holds the successive
# list_memories payloads so a step can reload Browse and see different data.
_STUB = """
var App = class { connect() { return Promise.resolve(); }
  getHostContext() { return null; }
  callServerTool(req) {
    window.__calls = (window.__calls || []).concat([req.name]);
    let body;
    if (req.name === "list_memories") {
      const mems = window.__lists.length > 1 ? window.__lists.shift() : window.__lists[0];
      // Filters by memory_type, keeps at most `limit` rows, `total` counts the type.
      const typed = req.arguments.memory_type
        ? mems.filter((m) => m.memory_type === req.arguments.memory_type) : mems;
      body = {memories: typed.slice(0, req.arguments.limit), total: typed.length};
    } else if (req.name === "get_memory_stats") {
      body = {tool_usage_count: 0, text_count: 0, total_hits_last_30d: 0, top_hit_memories: []};
    } else if (req.name === "get_memory") {
      const m = window.__all.find((x) => x.memory_id === req.arguments.memory_id);
      body = m;
    } else { body = {}; }
    return Promise.resolve({isError: false, content: [{type: "text", text: JSON.stringify(body)}]});
  } };
"""

_PROBE = """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (s) => document.querySelector(s);
const rowIds = () => [...document.querySelectorAll("#browseBody tbody tr")]
  .map((tr) => tr.children[4].textContent);
const pagePos = () => q("#browseBody .pager .meta").textContent;
const menuLabels = () => [...document.querySelectorAll("#groupMenu label")];
const clickChoice = (text) => {
  const lab = menuLabels().find((l) => l.children[1].textContent === text
    && (text === "untagged" || text === "⚠ unreadable"
        ? !l.children[1].classList.contains("chip") : l.children[1].classList.contains("chip")));
  lab.querySelector("input").click();
};
const clickName = (text) => {
  const lab = menuLabels().find((l) => l.children[1].classList.contains("chip")
    && l.children[1].textContent === text);
  lab.querySelector("input").click();
};
(async () => {
  for (let i = 0; i < 100 && !document.querySelector("#browseBody tbody tr"); i++) await sleep(20);
  const out = {};
  out.headers = [...document.querySelectorAll("#browseBody th")].map((t) => t.textContent);
  const cells = [...document.querySelectorAll("#browseBody tbody tr")].map((tr) => {
    const g = tr.children[3];
    const box = g.firstElementChild;
    const cs = getComputedStyle(box);
    return {
      question: tr.children[4].textContent,
      classes: [...tr.children].map((td) => td.className),
      chips: [...g.querySelectorAll(".chip")].map((c) => c.textContent),
      text: g.textContent,
      title: (box.title || (box.firstElementChild && box.firstElementChild.title) || ""),
      stateClass: box.firstElementChild ? box.firstElementChild.className : "",
      color: box.firstElementChild ? getComputedStyle(box.firstElementChild).color : "",
      width: box.getBoundingClientRect().width,
      overflow: cs.overflow, textOverflow: cs.textOverflow,
      hitsAlign: getComputedStyle(tr.children[5]).textAlign,
    };
  });
  out.cells = cells;
  out.imgCount = document.querySelectorAll("img").length;
  const probeColor = (cls) => {
    const s = document.createElement("span");
    s.style.color = cls;
    document.body.append(s);
    const c = getComputedStyle(s).color;
    s.remove();
    return c;
  };
  out.mutedColor = probeColor("var(--muted)");
  out.errColor = probeColor("var(--err-fg)");
  out.btnInitial = q("#groupBtn").textContent;
  // toolbar order
  out.toolbar = [...q("#pane-browse .bar").querySelectorAll(":scope > *")]
    .map((e) => e.id || (e.querySelector("button") && e.querySelector("button").id));
  // The checklist opens only through its button.
  out.menuHiddenBefore = getComputedStyle(q("#groupMenu")).display === "none";
  q("#groupBtn").click();
  out.menuShownAfterClick = getComputedStyle(q("#groupMenu")).display !== "none";
  out.menu = menuLabels().map((l) => ({
    text: l.children[1].textContent,
    chip: l.children[1].classList.contains("chip"),
    color: getComputedStyle(l.children[1]).color,
  }));
  // Search does not match group names.
  const f = q("#filter");
  f.value = "finance"; f.dispatchEvent(new Event("input"));
  out.searchFinance = rowIds();
  f.value = ""; f.dispatchEvent(new Event("input"));
  // Page reset: go to page 2, then change the selection.
  [...document.querySelectorAll("#browseBody .pager button")][1].click();
  out.pageBefore = pagePos();
  // zz-filler alone still spans two pages, so landing on page 1 is the reset.
  clickName("zz-filler");
  out.pageAfterSelect = pagePos();
  clickName("zz-filler");
  clickChoice("untagged"); clickName("sales");
  out.untaggedSales = rowIds();
  out.btnTwo = q("#groupBtn").textContent;
  clickChoice("untagged"); clickName("sales");
  clickChoice("⚠ unreadable");
  out.unreadableOnly = rowIds();
  clickChoice("⚠ unreadable");
  clickName("untagged");
  out.nameUntagged = rowIds();
  clickName("untagged");
  clickName("unreadable");
  out.nameUnreadable = rowIds();
  clickName("unreadable");
  out.noneSelected = rowIds();
  // Combined with search: group finance + search.
  clickName("finance");
  out.financeOnly = rowIds();
  f.value = "two"; f.dispatchEvent(new Event("input"));
  out.groupAndSearch = rowIds();
  f.value = "comma"; f.dispatchEvent(new Event("input"));
  out.groupAndSearchNone = rowIds();
  f.value = ""; f.dispatchEvent(new Event("input"));
  // clear link
  q("#groupClear").click();
  out.afterClear = rowIds();
  out.btnAfterClear = q("#groupBtn").textContent;
  // Detail view for each state.
  out.detail = {};
  for (const [idx, key] of [[0, "names"], [6, "empty"], [7, "null"], [1, "wide"]]) {
    document.querySelectorAll("#browseBody tbody tr")[idx].click();
    await sleep(50);
    const row = q("#detailGroups");
    const v = row.querySelector(".v").firstElementChild;
    out.detail[key] = {
      key: row.querySelector(".k").textContent,
      chips: [...row.querySelectorAll(".chip")].map((c) => c.textContent),
      text: v.textContent,
      title: v.title || (v.firstElementChild && v.firstElementChild.title) || "",
      capped: v.classList.contains("groups-cap"),
    };
    q("#closeModal").click();
  }
  // Keep a selected name across a reload that drops it.
  clickName("sales");
  q("#refresh").click();
  await sleep(100);
  out.reloadMenu = menuLabels().map((l) => [l.children[1].textContent,
    l.querySelector("input").checked]);
  out.reloadBody = q("#browseBody").textContent;
  out.reloadBtn = q("#groupBtn").textContent;
  // A click outside the checklist closes it.
  document.body.click();
  out.menuHiddenAfterOutsideClick = getComputedStyle(q("#groupMenu")).display === "none";
  const pre = document.createElement("pre");
  pre.id = "probe";
  pre.textContent = JSON.stringify(out);
  document.body.append(pre);
})();
"""


def _page(lists: list[list[dict[str, Any]]]) -> str:
    html = load_widget_html("memory_admin.html")
    match = re.search(r"var App = \w+;", html)
    assert match
    data = (
        "window.__lists = " + json.dumps(lists) + ";"
        "window.__all = " + json.dumps([m for ms in lists for m in ms]) + ";"
    )
    page = html[: match.start()] + data + _STUB + html[match.end():]
    return page.replace("</script>\n</body>", _PROBE + "</script>\n</body>")


def _render(tmp_path: Path, page: str, width: int) -> dict[str, Any]:
    path = tmp_path / "widget.html"
    path.write_text(page, encoding="utf-8")
    proc = subprocess.run(
        [CHROMIUM, "--headless", "--no-sandbox", "--disable-gpu", f"--window-size={width},900",
         "--virtual-time-budget=5000", "--dump-dom", path.as_uri()],
        capture_output=True, text=True, timeout=60, check=False,
    )
    match = re.search(r'<pre id="probe">(.*?)</pre>', proc.stdout, re.S)
    assert match, proc.stderr[-2000:]
    return json.loads(html_module.unescape(match.group(1)))


UNTAGGED_TITLE = "No groups: every rule set can read it."
UNREADABLE_TITLE = (
    "Marked tagged but its group list is unreadable. With a rule-set file, no rule set "
    "retrieves it."
)


@pytest.fixture(scope="module")
def renders(tmp_path_factory: pytest.TempPathFactory) -> dict[int, dict[str, Any]]:
    page = _page([MEMORIES + FILLER, OTHER])
    return {w: _render(tmp_path_factory.mktemp(f"w{w}"), page, w) for w in (700, 1400)}


def _by_q(out: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {i + 1: out["cells"][i] for i in range(8)}


def test_header_order_and_cell_classes(renders: dict[int, dict[str, Any]]) -> None:
    out = renders[1400]
    assert out["headers"] == ["", "id", "type", "groups", "preview", "hits", "created"]
    for c in out["cells"]:
        assert c["classes"] == ["sel", "", "", "groups", "trunc", "num", ""]
        assert c["hitsAlign"] == "right"


def test_cell_states(renders: dict[int, dict[str, Any]]) -> None:
    cells = _by_q(renders[1400])
    assert cells[1]["chips"] == ["finance", "sales"]
    assert cells[1]["title"] == "finance\nsales"
    assert cells[3]["chips"] == ["a, b"]
    assert cells[4]["chips"] == ["untagged"] and cells[5]["chips"] == ["unreadable"]
    assert cells[6]["chips"] == [XSS]
    assert cells[2]["title"] == "\n".join(WIDE)
    out = renders[1400]
    assert cells[7]["chips"] == [] and cells[7]["text"] == "untagged"
    assert cells[7]["title"] == UNTAGGED_TITLE and cells[7]["color"] == out["mutedColor"]
    assert cells[8]["chips"] == [] and cells[8]["text"] == "⚠ unreadable"
    assert cells[8]["title"] == UNREADABLE_TITLE and cells[8]["color"] == out["errColor"]
    assert out["mutedColor"] != out["errColor"]


def test_html_name_is_text_only(renders: dict[int, dict[str, Any]]) -> None:
    assert renders[1400]["imgCount"] == 0


@pytest.mark.parametrize("width", [700, 1400])
def test_wide_groups_cell_is_capped(renders: dict[int, dict[str, Any]], width: int) -> None:
    wide = _by_q(renders[width])[2]
    assert wide["width"] <= 220
    assert wide["overflow"] == "hidden" and wide["textOverflow"] == "ellipsis"


def test_detail_view_groups_row(renders: dict[int, dict[str, Any]]) -> None:
    d = renders[1400]["detail"]
    assert d["names"]["key"] == "groups" and d["names"]["chips"] == ["finance", "sales"]
    assert d["names"]["title"] == "finance\nsales"
    assert d["empty"]["text"] == "untagged" and d["empty"]["title"] == UNTAGGED_TITLE
    assert d["null"]["text"] == "⚠ unreadable" and d["null"]["title"] == UNREADABLE_TITLE
    assert d["wide"]["chips"] == WIDE and not d["wide"]["capped"]


def test_checklist_choices_and_labels(renders: dict[int, dict[str, Any]]) -> None:
    out = renders[1400]
    assert out["btnInitial"] == "groups ▾"
    bar = out["toolbar"]
    assert bar.index("typeFilter") < bar.index("groupBtn") < bar.index("refresh")
    names = ["finance", "sales", *WIDE, "a, b", "untagged", "unreadable", XSS, "zz-filler"]
    menu = out["menu"]
    assert [m["text"] for m in menu[:2]] == ["untagged", "⚠ unreadable"]
    assert not menu[0]["chip"] and not menu[1]["chip"]
    assert menu[0]["color"] == out["mutedColor"] and menu[1]["color"] == out["errColor"]
    assert all(m["chip"] for m in menu[2:])
    assert sorted(m["text"] for m in menu[2:]) == sorted(names)
    # Letter-initial names only: where punctuation sorts depends on Chromium's ICU data.
    letters = [m["text"] for m in menu[2:] if m["text"][0].isalpha()]
    assert letters == sorted(letters)
    assert out["menuHiddenBefore"] and out["menuShownAfterClick"]
    assert out["menuHiddenAfterOutsideClick"]
    assert len(menu) == 2 + len(names)


def test_filter_results(renders: dict[int, dict[str, Any]]) -> None:
    out = renders[1400]
    assert out["untaggedSales"] == ["two names", "empty list"]
    assert out["btnTwo"] == "groups: 2 selected ▾"
    assert out["unreadableOnly"] == ["null groups"]
    assert out["nameUntagged"] == ["named untagged"]
    assert out["nameUnreadable"] == ["named unreadable"]
    assert len(out["noneSelected"]) == 50
    assert out["financeOnly"] == ["two names"]
    assert out["groupAndSearch"] == ["two names"]
    assert out["groupAndSearchNone"] == []
    assert len(out["afterClear"]) == 50 and out["btnAfterClear"] == "groups ▾"


def test_selection_change_returns_to_page_one(renders: dict[int, dict[str, Any]]) -> None:
    out = renders[1400]
    assert out["pageBefore"] == "page 2 / 2"
    assert out["pageAfterSelect"] == "page 1 / 2"


def test_search_does_not_match_group_names(renders: dict[int, dict[str, Any]]) -> None:
    assert renders[1400]["searchFinance"] == []


def test_selected_name_kept_after_reload(renders: dict[int, dict[str, Any]]) -> None:
    out = renders[1400]
    assert ["sales", True] in out["reloadMenu"]
    assert ["other", False] in out["reloadMenu"]
    assert "No memories match the current filter." in out["reloadBody"]
    assert out["reloadBtn"] == "groups: 1 selected ▾"


_WINDOW_PROBE = """
(async () => {
  for (let i = 0; i < 100 && !document.querySelector("#browseBody tbody tr"); i++)
    await new Promise((r) => setTimeout(r, 20));
  const out = {};
  out.menu = [...document.querySelectorAll("#groupMenu label")]
    .map((l) => l.children[1].textContent);
  out.meta = document.querySelector("#browseMeta").textContent;
  const pre = document.createElement("pre");
  pre.id = "probe";
  pre.textContent = JSON.stringify(out);
  document.body.append(pre);
})();
"""


def test_filter_covers_only_the_loaded_window(tmp_path: Path) -> None:
    newest = [_mem(1, ["recent"], f"recent {i}") for i in range(1000)]
    oldest = _mem(2, ["old-only"], "oldest")
    page = _page([[*newest, oldest]]).replace(_PROBE, _WINDOW_PROBE)
    out = _render(tmp_path, page, 1000)
    assert "recent" in out["menu"]
    assert "old-only" not in out["menu"]
    assert "store has 1001" in out["meta"]


_TYPE_PROBE = """
(async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rows = () => [...document.querySelectorAll("#browseBody tbody tr")]
    .map((tr) => tr.querySelector("td.trunc").textContent);
  for (let i = 0; i < 100 && !document.querySelector("#browseBody tbody tr"); i++) await sleep(20);
  const out = {};
  const cell = [...document.querySelectorAll("#browseBody tbody tr")]
    .find((tr) => tr.querySelector("td.trunc").textContent === "no key")
    .querySelector("td.groups");
  out.missingText = cell.textContent;
  out.missingTitle = cell.firstElementChild.firstElementChild.title;
  const lab = [...document.querySelectorAll("#groupMenu label")]
    .find((l) => l.children[1].classList.contains("chip") && l.children[1].textContent === "sales");
  lab.querySelector("input").click();
  out.salesAll = rows();
  const sel = document.querySelector("#typeFilter");
  sel.value = "text";
  sel.dispatchEvent(new Event("change"));
  for (let i = 0; i < 50 && rows().includes("sql sales"); i++) await sleep(20);
  await sleep(50);
  out.salesText = rows();
  out.btn = document.querySelector("#groupBtn").textContent;
  const pre = document.createElement("pre");
  pre.id = "probe";
  pre.textContent = JSON.stringify(out);
  document.body.append(pre);
})();
"""


def test_missing_groups_key_and_type_dropdown(tmp_path: Path) -> None:
    no_key = _mem(1, None, "no key")
    del no_key["groups"]
    doc = {**_mem(2, ["sales"], "doc sales"), "memory_type": "text",
           "question": None, "sql": None, "content": "doc sales"}
    store = [_mem(3, ["sales"], "sql sales"), doc, _mem(4, ["other"], "doc other"), no_key]
    store[2]["memory_type"] = "text"
    page = _page([store]).replace(_PROBE, _TYPE_PROBE)
    out = _render(tmp_path, page, 1000)
    # A missing key is not evidence of "untagged".
    assert out["missingText"] == "⚠ unreadable"
    assert out["missingTitle"] == UNREADABLE_TITLE
    assert out["salesAll"] == ["sql sales", "doc sales"]
    # The type dropdown reloads from the server; the kept group selection still applies.
    assert out["salesText"] == ["doc sales"]
    assert out["btn"] == "groups: 1 selected ▾"


# --- groups editing (#448) ------------------------------------------------------

# Answers update_memory_groups explicitly (the generic stub would answer {} and
# test nothing) and records every call's arguments in window.__args.
_EDIT_STUB = """
var App = class { connect() { return Promise.resolve(); }
  getHostContext() { return null; }
  callServerTool(req) {
    window.__calls = (window.__calls || []).concat([req.name]);
    window.__args = (window.__args || []).concat([[req.name, req.arguments]]);
    let body;
    let isError = false;
    if (req.name === "list_memories") {
      body = {memories: window.__lists[0], total: window.__lists[0].length};
    } else if (req.name === "get_memory_stats") {
      if (window.__statsErr) { isError = true; body = {error: "stats down"}; }
      else body = {tool_usage_count: 0, text_count: 0, total_hits_last_30d: 0,
                   top_hit_memories: [], configured_groups: window.__catalog,
                   rule_sets_configured: true};
    } else if (req.name === "get_memory") {
      body = window.__all.find((x) => x.memory_id === req.arguments.memory_id);
    } else if (req.name === "update_memory_groups") {
      if (window.__updErr) { isError = true; body = {error: "server refused the groups update"}; }
      else body = {memories: req.arguments.memory_ids.map(
        (id) => ({memory_id: id, groups: ["returned-group"]}))};
    } else { body = {}; }
    return Promise.resolve({isError, content: [{type: "text", text: JSON.stringify(body)}]});
  } };
"""

_EDIT_PROBE = """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (s) => document.querySelector(s);
const rows = () => [...document.querySelectorAll("#browseBody tbody tr")];
const count = (name) => (window.__calls || []).filter((n) => n === name).length;
const lastUpdate = () => (window.__args || []).filter((a) => a[0] === "update_memory_groups")
  .map((a) => a[1]).pop() || null;
const editor = () => q("#rowModal .geditor");
const names = (cls) => [...editor().querySelectorAll("input." + cls)].map((b) => b.value);
const tick = (cls, value) => {
  const b = [...editor().querySelectorAll("input." + cls)].find((x) => x.value === value);
  b.click();
};
const openDetail = async (i) => { rows()[i].click(); await sleep(60); q("#editGroups").click(); };
(async () => {
  for (let i = 0; i < 100 && !q("#browseBody tbody tr"); i++) await sleep(20);
  await sleep(50);
  const out = {};
  // Selecting a row does not open the detail view.
  rows()[0].querySelector("td.sel input").click();
  await sleep(20);
  out.modalAfterTick = q("#rowModal").classList.contains("on");
  out.btnAfterTick = [q("#changeGroups").textContent, q("#changeGroups").disabled];
  rows()[0].querySelector("td.sel input").click();
  out.btnAfterUntick = [q("#changeGroups").textContent, q("#changeGroups").disabled];
  // Readable memory: add offers configured names it lacks; remove offers its own.
  await openDetail(0);
  out.readable = {add: names("g-add"), remove: names("g-remove"),
                  clear: !!editor().querySelector("input.g-clear"),
                  note: (editor().querySelector(".g-note") || {}).textContent || null,
                  saveDisabled: editor().querySelector(".g-save").disabled};
  // Cancelling the confirmation sends nothing.
  tick("g-remove", "finance");
  editor().querySelector(".g-save").click();
  await sleep(20);
  out.confirmShown = q("#confirmModal").classList.contains("on");
  out.confirmText = q("#confirmMsg").textContent;
  q("#confirmCancel").click();
  await sleep(20);
  out.updatesAfterCancel = count("update_memory_groups");
  q("#closeModal").click();
  // Unreadable memory: no per-group removal; adding sends clear: true.
  await openDetail(7);
  out.unreadable = {add: names("g-add"), remove: names("g-remove"),
                    clear: !!editor().querySelector("input.g-clear")};
  tick("g-add", "zeta");
  const listsBefore = count("list_memories");
  editor().querySelector(".g-save").click();
  await sleep(20);
  q("#confirmOk").click();
  await sleep(80);
  out.unreadableArgs = lastUpdate();
  out.ok = q("#okbar").classList.contains("on") ? q("#okbar").textContent : null;
  out.reloaded = count("list_memories") > listsBefore;
  out.detailAfter = q("#detailGroups .v").firstElementChild.textContent;
  out.rowAfter = rows()[7].querySelector("td.groups").textContent;
  q("#closeModal").click();
  // Stats were marked for refetch.
  const statsBefore = count("get_memory_stats");
  q('#tabs button[data-pane="stats"]').click();
  await sleep(50);
  out.statsRefetched = count("get_memory_stats") > statsBefore;
  q('#tabs button[data-pane="browse"]').click();
  // Bulk: one call listing every selected memory; selection cleared after success.
  rows()[0].querySelector("td.sel input").click();
  rows()[1].querySelector("td.sel input").click();
  q("#changeGroups").click();
  await sleep(20);
  out.bulk = {add: names("g-add"), remove: names("g-remove")};
  tick("g-remove", "finance");
  tick("g-add", "sales");
  editor().querySelector(".g-save").click();
  await sleep(20);
  out.bulkConfirm = q("#confirmMsg").textContent;
  q("#confirmOk").click();
  await sleep(80);
  out.bulkArgs = lastUpdate();
  out.bulkModalOpen = q("#rowModal").classList.contains("on");
  out.btnAfterBulk = [q("#changeGroups").textContent, q("#changeGroups").disabled];
  // A following edit, with no Stats visit since the write, still offers the catalog.
  await openDetail(6);
  out.followingAdd = names("g-add");
  q("#closeModal").click();
  // isError: message shown, selection kept, Browse reloaded, stats refetched next visit.
  window.__updErr = true;
  rows()[2].querySelector("td.sel input").click();
  q("#changeGroups").click();
  await sleep(20);
  editor().querySelector("input.g-clear").click();
  const listsBeforeErr = count("list_memories");
  editor().querySelector(".g-save").click();
  await sleep(20);
  q("#confirmOk").click();
  await sleep(80);
  out.errArgs = lastUpdate();
  out.errBanner = q("#errbar").classList.contains("on") ? q("#errbar").textContent : null;
  out.errInline = (editor() && editor().querySelector(".g-err") || {}).textContent || null;
  out.errReloaded = count("list_memories") > listsBeforeErr;
  out.btnAfterErr = [q("#changeGroups").textContent, q("#changeGroups").disabled];
  q("#closeModal").click();
  const statsBeforeErr = count("get_memory_stats");
  q('#tabs button[data-pane="stats"]').click();
  await sleep(50);
  out.statsRefetchedAfterErr = count("get_memory_stats") > statsBeforeErr;
  const pre = document.createElement("pre");
  pre.id = "probe";
  pre.textContent = JSON.stringify(out);
  document.body.append(pre);
})();
"""


def _edit_page(catalog: list[str] | None, *, stats_error: bool = False,
               probe: str = _EDIT_PROBE) -> str:
    setup = (
        f"window.__catalog = {json.dumps(catalog)};"
        f"window.__statsErr = {json.dumps(stats_error)};"
    )
    return (
        _page([MEMORIES + FILLER])
        .replace(_STUB, setup + _EDIT_STUB)
        .replace(_PROBE, probe)
    )


@pytest.fixture(scope="module")
def edits(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    page = _edit_page(["finance", "sales", "zeta"])
    return _render(tmp_path_factory.mktemp("edits"), page, 1400)


def test_row_checkbox_selects_without_opening_the_detail_view(edits) -> None:
    assert edits["modalAfterTick"] is False
    assert edits["btnAfterTick"] == ["Change groups (1)", False]
    assert edits["btnAfterUntick"] == ["Change groups", True]


def test_detail_editor_offers_missing_names_held_names_and_remove_all(edits) -> None:
    assert edits["readable"] == {"add": ["zeta"], "remove": ["finance", "sales"],
                                 "clear": True, "note": None, "saveDisabled": True}
    assert edits["unreadable"] == {"add": ["finance", "sales", "zeta"], "remove": [],
                                   "clear": True}


def test_confirmation_states_the_count_and_the_untag_consequence(edits) -> None:
    assert edits["confirmShown"]
    for text in (edits["confirmText"], edits["bulkConfirm"]):
        assert "readable by every rule set" in text
    assert "1 memorie" in edits["confirmText"]
    assert "2 memorie" in edits["bulkConfirm"]
    assert edits["updatesAfterCancel"] == 0


def test_unreadable_memory_add_sends_clear(edits) -> None:
    args = edits["unreadableArgs"]
    assert args["memory_ids"] == [MEMORIES[7]["memory_id"]]
    assert (args["add"], args["remove"], args["clear"]) == (["zeta"], [], True)


def test_success_updates_in_place_marks_stats_and_shows_returned_groups(edits) -> None:
    assert edits["ok"] and "1 memorie" in edits["ok"]
    assert edits["reloaded"] is False and edits["statsRefetched"]
    assert edits["rowAfter"] == "returned-group"
    assert edits["detailAfter"] == "returned-group"


def test_bulk_change_sends_one_call_for_the_selection(edits) -> None:
    assert edits["bulk"]["add"] == ["finance", "sales", "zeta"]
    assert edits["bulk"]["remove"] == sorted({"finance", "sales", *WIDE})
    args = edits["bulkArgs"]
    assert args["memory_ids"] == [MEMORIES[0]["memory_id"], MEMORIES[1]["memory_id"]]
    assert (args["add"], args["remove"], args["clear"]) == (["sales"], ["finance"], False)
    assert edits["bulkModalOpen"] is False
    assert edits["btnAfterBulk"] == ["Change groups", True]
    assert edits["followingAdd"] == ["finance", "sales", "zeta"]


def test_error_keeps_selection_and_message_and_reloads(edits) -> None:
    assert edits["errArgs"]["clear"] is True
    assert "server refused the groups update" in edits["errBanner"]
    assert edits["errInline"] == "server refused the groups update"
    assert edits["errReloaded"] and edits["statsRefetchedAfterErr"]
    assert edits["btnAfterErr"] == ["Change groups (1)", False]


_EMPTY_PROBE = """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (s) => document.querySelector(s);
(async () => {
  for (let i = 0; i < 100 && !q("#browseBody tbody tr"); i++) await sleep(20);
  await sleep(50);
  const out = {};
  const grab = () => {
    const ed = q("#rowModal .geditor");
    return {add: ed.querySelectorAll("input.g-add").length,
            remove: [...ed.querySelectorAll("input.g-remove")].map((b) => b.value),
            clear: !!ed.querySelector("input.g-clear"),
            note: (ed.querySelector(".g-note") || {}).textContent || null};
  };
  document.querySelectorAll("#browseBody tbody tr")[0].click();
  await sleep(60);
  q("#editGroups").click();
  out.single = grab();
  q("#closeModal").click();
  document.querySelectorAll("#browseBody tbody td.sel input")[0].click();
  q("#changeGroups").click();
  await sleep(20);
  out.bulk = grab();
  const pre = document.createElement("pre");
  pre.id = "probe";
  pre.textContent = JSON.stringify(out);
  document.body.append(pre);
})();
"""


@pytest.mark.parametrize("stats_error", [False, True])
def test_no_configured_groups_offers_removal_only(tmp_path: Path, stats_error: bool) -> None:
    page = _edit_page([], stats_error=stats_error, probe=_EMPTY_PROBE)
    out = _render(tmp_path, page, 1400)
    for view in (out["single"], out["bulk"]):
        assert view["add"] == 0
        assert view["remove"] == ["finance", "sales"] and view["clear"]
        if stats_error:
            # Without a successful stats result the widget cannot know none are configured.
            assert "No memory groups are configured" not in view["note"]
        else:
            assert "No memory groups are configured" in view["note"]


def test_memory_holding_every_configured_group_is_not_told_none_are_configured(
    tmp_path: Path,
) -> None:
    page = _edit_page(["finance", "sales"], probe=_EMPTY_PROBE)
    out = _render(tmp_path, page, 1400)
    assert out["single"]["add"] == 0
    assert "No memory groups are configured" not in out["single"]["note"]
    assert "already has every configured group" in out["single"]["note"]
    assert out["bulk"]["add"] == 2 and out["bulk"]["note"] is None


# --- paging past the newest rows (#339) -----------------------------------------

# A host over window.__store (newest first) that pages by cursor. `__hold` queues
# list_memories responses until `__held[i]()`, and `__holdEdit` does so for deletes and
# group changes; `__listErr` fails listings and `__listBad` sends no memories list.
_PAGING_STUB = """
var App = class { connect() { return Promise.resolve(); }
  getHostContext() { return null; }
  callServerTool(req) {
    window.__log = (window.__log || []).concat([[req.name, req.arguments]]);
    const a = req.arguments;
    const gone = (id) => { window.__store = window.__store.filter((m) => m.memory_id !== id); };
    let body = {};
    let isError = false;
    if (req.name === "list_memories") {
      const rows = window.__store.filter((m) => !a.memory_type || m.memory_type === a.memory_type);
      const from = a.cursor ? Number(a.cursor.slice(3)) : 0;
      // An overlap repeats the last row of the page before, as a duplicate id.
      const start = a.cursor && window.__overlap ? from - 1 : from;
      const page = rows.slice(start, from + a.limit);
      body = JSON.parse(JSON.stringify({memories: page, total: rows.length}));
      if (from + a.limit < rows.length) body.next_cursor = "at-" + (from + a.limit);
      if (window.__listErr) { isError = true; body = {error: "listing down"}; }
      if (window.__listBad) body = null;
    } else if (req.name === "get_memory_stats") {
      body = {top_hit_memories: [], configured_groups: ["g-new"], rule_sets_configured: true};
    } else if (req.name === "get_memory") {
      body = window.__store.find((m) => m.memory_id === a.memory_id);
    } else if (req.name === "delete_memory") {
      if (window.__delErr) { isError = true; body = {error: "delete refused: " + a.memory_id}; }
      else { gone(a.memory_id); body = {deleted: true}; }
    } else if (req.name === "clear_memories") {
      body = {deleted_count: 0};
    } else if (req.name === "add_memories") {
      body = {saved_count: 1, errors: []};
    } else if (req.name === "update_memory_groups") {
      if (window.__updErr) { isError = true; body = {error: "update refused"}; }
      else if (window.__updBad) body = {};
      else body = {memories: a.memory_ids.map((id) => ({memory_id: id, groups: ["g-new"]}))};
    }
    const res = {isError, content: [{type: "text", text: JSON.stringify(body)}]};
    if ((window.__hold && req.name === "list_memories")
        || (window.__holdEdit && /^(delete_memory|update_memory_groups)$/.test(req.name))) {
      return new Promise((ok) => { window.__held.push(() => ok(res)); });
    }
    return Promise.resolve(res);
  } };
"""

_PAGING_HELPERS = """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (s) => document.querySelector(s);
const rows = () => [...document.querySelectorAll("#browseBody tbody tr")];
const previews = () => rows().map((tr) => tr.querySelector("td.trunc").textContent);
const lists = () => (window.__log || []).filter((c) => c[0] === "list_memories").map((c) => c[1]);
const older = () => ({shown: !q("#loadOlder").hidden, disabled: q("#loadOlder").disabled});
const meta = () => q("#browseMeta").textContent;
const menu = () => [...document.querySelectorAll("#groupMenu label")]
  .map((l) => l.children[1].textContent);
const ticked = () => q("#changeGroups").textContent;
const banner = () => q("#errbar").classList.contains("on") ? q("#errbar").textContent : null;
const search = (text) => {
  q("#filter").value = text;
  q("#filter").dispatchEvent(new Event("input"));
};
const clickOlder = async () => { q("#loadOlder").click(); await sleep(60); };
const reload = async () => { q("#refresh").click(); await sleep(60); };
const confirmIt = async () => { await sleep(20); q("#confirmOk").click(); await sleep(60); };
const deleteById = async (id) => {
  q("#delId").value = id;
  q("#doDelete").click();
  await confirmIt();
};
const pickGroup = (text) => [...document.querySelectorAll("#groupMenu label")]
  .find((l) => l.children[1].textContent === text).querySelector("input").click();
const saveGroup = async () => {
  q("#rowModal .geditor input.g-add").click();
  q("#rowModal .geditor .g-save").click();
  await confirmIt();
};
const snap = () => ({older: older(), meta: meta(), lists: lists().length, ticked: ticked(),
  first: previews()[0], pos: (q("#browseBody .pager .meta") || {}).textContent || null});
"""


def _paging_run(
    tmp_path: Path, steps: str, *, count: int = 2140, extra: str = ""
) -> dict[str, Any]:
    store = [
        {**_mem(1, ["new-page"] if i < 1000 else ["old-page"], f"memory {i}"),
         "memory_id": f"id-{i:04d}"}
        for i in range(count)
    ]
    setup = f"window.__store = {json.dumps(store)}; window.__held = [];" + extra
    probe = (
        _PAGING_HELPERS
        + "(async () => { const out = {}; try {"
        + "for (let i = 0; i < 100 && !rows().length; i++) await sleep(20); await sleep(50);"
        + steps
        + "} catch (e) { out.crash = String(e && e.stack || e); }"
        + "const pre = document.createElement('pre'); pre.id = 'probe';"
        + "pre.textContent = JSON.stringify(out); document.body.append(pre); })();"
    )
    page = _page([[]]).replace(_STUB, setup + _PAGING_STUB).replace(_PROBE, probe)
    out = _render(tmp_path, page, 1200)
    assert "crash" not in out, out["crash"]
    return out


def test_load_older_appends_and_keeps_the_operators_place(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      out.start = snap(); out.menuStart = menu();
      search("memory 1");
      [...document.querySelectorAll("#browseBody .pager button")][1].click();
      rows()[0].querySelector("td.sel input").click();
      out.before = snap();
      window.__overlap = true;
      await clickOlder();
      out.after = snap(); out.menuAfter = menu(); out.search = q("#filter").value;
      out.args = lists()[1];
      window.__overlap = false;
      await clickOlder();
      search("");
      out.end = snap();
      search("nothing matches this");
    """)
    assert out["start"]["older"] == {"shown": True, "disabled": False}
    assert out["start"]["meta"] == "showing 1000 of 1000 loaded (store has 2140)"
    assert "old-page" not in out["menuStart"] and "old-page" in out["menuAfter"]
    assert out["args"] == {"data_source_id": "memory-admin", "limit": 1000, "cursor": "at-1000"}
    for key in ("ticked", "first"):
        assert out["after"][key] == out["before"][key]
    assert out["before"]["ticked"] == "Change groups (1)"
    assert out["before"]["pos"].startswith("page 2 /")
    assert out["after"]["pos"].startswith("page 2 /")
    assert out["search"] == "memory 1"
    assert "of 2000 loaded (store has 2140)" in out["after"]["meta"]
    assert out["end"]["meta"] == "showing 2140 of 2140"
    assert out["end"]["older"]["shown"] is False


def test_load_older_stays_available_when_nothing_matches_and_after_a_failure(
    tmp_path: Path,
) -> None:
    out = _paging_run(tmp_path, """
      rows()[0].querySelector("td.sel input").click();
      search("memory 1500");
      out.noMatch = snap(); out.rows = rows().length;
      window.__listErr = true;
      await clickOlder();
      out.failed = snap(); out.banner = banner();
      window.__listErr = false;
      window.__listBad = true;
      await clickOlder();
      out.unusable = snap(); out.unusableBanner = banner();
      window.__listBad = false;
      await clickOlder();
      out.retried = previews(); out.cursors = lists().map((a) => a.cursor || null);
    """)
    assert out["rows"] == 0 and out["noMatch"]["older"]["shown"]
    assert "listing down" in out["banner"]
    assert out["failed"]["older"] == {"shown": True, "disabled": False}
    assert out["failed"]["ticked"] == "Change groups (1)"
    assert "of 1000 loaded (store has 2140)" in out["failed"]["meta"]
    assert out["unusable"]["older"] == out["failed"]["older"]
    assert "no memories list" in out["unusableBanner"]
    assert out["cursors"] == [None, "at-1000", "at-1000", "at-1000"]
    assert out["retried"] == ["memory 1500"]


def test_responses_requested_before_the_latest_reload_are_ignored(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      window.__hold = true;
      q("#loadOlder").click();
      out.pending = older(); await sleep(20);
      q("#refresh").click();
      out.reloading = older();
      window.__store = window.__store.slice(1);
      q("#refresh").click();
      // Latest reload first, then the two stale responses.
      window.__held[2](); await sleep(40);
      out.latest = snap();
      window.__held[0](); window.__held[1](); await sleep(40);
      out.stale = snap();
      window.__hold = false;
      await clickOlder();
      out.next = snap(); out.cursor = lists().pop().cursor;
    """)
    assert out["pending"] == {"shown": True, "disabled": True}
    assert out["reloading"]["shown"] is False
    assert out["latest"]["first"] == "memory 1" and out["latest"]["older"]["shown"]
    assert out["latest"]["older"]["disabled"] is False
    assert out["stale"] == out["latest"]
    assert out["cursor"] == "at-1000"
    assert "of 2000 loaded (store has 2139)" in out["next"]["meta"]


def test_delete_edits_the_table_in_place(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      await clickOlder();
      rows()[0].querySelector("td.sel input").click();
      rows()[2].querySelector("td.sel input").click();
      out.before = snap();
      rows()[0].click(); await sleep(60);
      q("#modalBody .danger").click(); await confirmIt();
      out.fromRow = snap();
      await deleteById("id-1500");
      out.byId = snap();
      await deleteById("id-2100");
      out.unloaded = snap();
      await clickOlder();
      out.corrected = snap();
      window.__store = window.__store.slice(0, 1);
      await reload();
      await deleteById(window.__store[0].memory_id);
      out.empty = q("#browseBody").textContent;
    """)
    n = out["before"]["lists"]
    assert [out[k]["lists"] for k in ("fromRow", "byId", "unloaded")] == [n, n, n]
    assert out["before"]["ticked"] == "Change groups (2)"
    assert out["fromRow"]["ticked"] == "Change groups (1)"
    assert out["fromRow"]["first"] == "memory 1"
    assert out["fromRow"]["meta"] == "showing 1999 of 1999 loaded (store has 2139)"
    assert out["byId"]["meta"] == "showing 1998 of 1998 loaded (store has 2138)"
    assert out["unloaded"]["meta"] == out["byId"]["meta"]
    assert out["corrected"]["meta"].endswith("(store has 2137)")
    assert out["empty"].startswith("No memories in the store.")


@pytest.mark.parametrize(
    ("first", "row"), [("older", "0005"), ("older", "1200"), ("delete", "0005")]
)
def test_delete_overlapping_load_older_keeps_the_total_right(
    tmp_path: Path, first: str, row: str
) -> None:
    steps = {
        "older": f"""
          window.__hold = true;
          q("#loadOlder").click();
          await deleteById("id-{row}");
          out.waiting = snap();
          window.__hold = false;
        """,
        "delete": f"""
          window.__holdEdit = true;
          await deleteById("id-{row}");
          q("#loadOlder").click();
        """,
    }[first]
    out = _paging_run(tmp_path, steps + f"""
      await sleep(20);
      window.__held[0](); await sleep(60);
      out.after = snap();
      search("memory {int(row)}");
      out.found = previews();
    """)
    assert f"memory {int(row)}" not in out["found"]
    if (first, row) == ("older", "0005"):
        # The delete does not wait for the page.
        assert out["waiting"]["meta"] == "showing 999 of 999 loaded (store has 2139)"
    loaded = 2000 if row == "1200" else 1999
    assert f"of {loaded} loaded (store has 2139)" in out["after"]["meta"]


@pytest.mark.parametrize("edit", ["delete", "groups"])
def test_edit_during_a_failing_load_older_does_not_hide_the_error(
    tmp_path: Path, edit: str
) -> None:
    steps = {
        "delete": 'await deleteById("id-0005");',
        "groups": """rows()[0].querySelector("td.sel input").click();
                     q("#changeGroups").click(); await sleep(20); await saveGroup();""",
    }[edit]
    out = _paging_run(tmp_path, """
      window.__hold = true; window.__listErr = true; window.__holdEdit = true;
      q("#loadOlder").click(); await sleep(20);
    """ + steps + """
      window.__hold = false;
      window.__held[0](); await sleep(40);
      window.__held[1](); await sleep(60);
      out.banner = banner(); out.older = older();
    """)
    assert "Failed to load older memories" in (out["banner"] or "")
    assert out["older"] == {"shown": True, "disabled": False}


def test_failed_load_older_keeps_the_error_of_a_delete_that_overlapped_it(
    tmp_path: Path,
) -> None:
    out = _paging_run(tmp_path, """
      window.__delErr = true;
      window.__hold = true; window.__listErr = true;
      q("#loadOlder").click(); await sleep(20);
      await deleteById("id-0005");
      out.deleteFailed = banner();
      window.__hold = false;
      window.__held[0](); await sleep(60);
      out.both = banner();
      out.dismissButtons = document.querySelectorAll("#errbar button").length;
      await clickOlder();
      out.retried = banner();
    """)
    assert "delete refused" in out["deleteFailed"]
    assert "Failed to load older memories" in out["both"]
    assert "delete refused: id-0005" in out["both"]
    assert out["dismissButtons"] == 1
    assert "delete refused" not in out["retried"]


def test_empty_type_does_not_claim_the_store_is_empty(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      const t = q("#typeFilter"); t.value = "text";
      t.dispatchEvent(new Event("change")); await sleep(60);
      out.text = q("#browseBody").textContent;
    """, count=3)
    assert out["text"] == "No memories of this type in the store."


def test_reload_without_a_memories_list_is_an_error(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      window.__listBad = true;
      await reload();
      out.body = q("#browseBody").textContent; out.banner = banner();
    """)
    assert "no memories list" in out["banner"]
    assert "Could not load memories" in out["body"]


def test_filters_do_not_redraw_old_rows_while_no_table_is_loaded(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      window.__hold = true;
      q("#refresh").click();
      search("memory 7"); pickGroup("new-page");
      out.loading = {text: q("#browseBody").textContent, rows: rows().length};
      window.__listErr = true;
      q("#refresh").click();
      window.__held[1](); await sleep(40);
      search("memory 8");
      out.failed = {text: q("#browseBody").textContent, rows: rows().length};
      window.__listErr = false; window.__hold = false;
      await reload();
      out.loaded = previews()[0];
    """)
    assert out["loading"] == {"text": "Loading memories…", "rows": 0}
    assert out["failed"]["rows"] == 0 and "Could not load" in out["failed"]["text"]
    assert out["loaded"] == "memory 8"


def test_failed_response_requested_before_the_latest_reload_is_ignored(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      window.__hold = true; window.__listErr = true;
      q("#loadOlder").click(); await sleep(20);
      q("#refresh").click();
      window.__listErr = false;
      q("#refresh").click();
      window.__held[2](); await sleep(40);
      out.latest = snap();
      window.__held[0](); window.__held[1](); await sleep(40);
      out.stale = snap(); out.banner = banner();
    """)
    assert out["banner"] is None
    assert out["stale"] == out["latest"]


@pytest.mark.parametrize("case", ["reload-running", "reload-failed", "no-usable-list"])
def test_group_change_reloads_when_it_cannot_edit_in_place(tmp_path: Path, case: str) -> None:
    before = {
        "reload-running": 'window.__hold = true; q("#refresh").click(); window.__hold = false;',
        "reload-failed": "window.__listErr = true; await reload(); window.__listErr = false;",
        "no-usable-list": "window.__updBad = true;",
    }[case]
    out = _paging_run(tmp_path, """
      await clickOlder();
      rows()[0].querySelector("td.sel input").click();
      q("#changeGroups").click(); await sleep(20);
    """ + before + """
      out.before = lists().length;
      await saveGroup();
      out.after = snap();
    """)
    assert out["after"]["lists"] == out["before"] + 1
    assert "of 1000 loaded" in out["after"]["meta"]
    assert out["after"]["ticked"] == "Change groups"


def test_write_during_a_reload_starts_a_new_reload(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      window.__hold = true;
      q("#refresh").click();
      await deleteById("id-0000");
      out.started = lists().length;
      window.__held[0](); window.__held[1](); await sleep(40);
      out.after = snap();
    """)
    assert out["started"] == 3
    assert out["after"]["first"] == "memory 1"
    assert out["after"]["meta"] == "showing 1000 of 1000 loaded (store has 2139)"


def test_group_change_edits_rows_in_place_and_failure_reloads(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      await clickOlder();
      pickGroup("old-page");
      out.filtered = snap();
      rows()[0].querySelector("td.sel input").click();
      q("#changeGroups").click(); await sleep(20);
      await saveGroup();
      out.bulk = snap(); out.menu = menu();
      search("memory 1000"); pickGroup("old-page");
      out.bulkRow = rows()[0].querySelector("td.groups").textContent;
      search("memory 1001");
      rows()[0].click(); await sleep(60);
      q("#editGroups").click(); await saveGroup();
      q("#closeModal").click();
      out.single = snap(); out.singleRow = rows()[0].querySelector("td.groups").textContent;
      rows()[0].querySelector("td.sel input").click();
      window.__updErr = true;
      q("#changeGroups").click(); await sleep(20);
      await saveGroup();
      out.failed = snap(); out.banner = banner();
    """)
    n = out["filtered"]["lists"]
    assert out["bulk"]["lists"] == out["single"]["lists"] == n
    assert out["filtered"]["first"] == "memory 1000" and out["bulk"]["first"] == "memory 1001"
    assert out["bulk"]["ticked"] == "Change groups"
    assert "showing 999 of 2000" in out["bulk"]["meta"]
    assert {"g-new", "old-page", "new-page"} <= set(out["menu"])
    assert out["bulkRow"] == out["singleRow"] == "g-new"
    assert out["failed"]["lists"] == n + 1
    assert "of 1000 loaded" in out["failed"]["meta"]
    assert "update refused" in out["banner"]
    # The ticked row lies outside the newest 1,000.
    assert out["failed"]["ticked"] == "Change groups"


def test_selected_group_name_stays_listed_when_no_loaded_row_has_it(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      pickGroup("only-one");
      rows()[0].querySelector("td.sel input").click();
      q("#changeGroups").click(); await sleep(20);
      await saveGroup();
      out.menu = menu(); out.rows = rows().length;
    """, extra='window.__store[3].groups = ["only-one"];')
    assert "only-one" in out["menu"] and out["rows"] == 0


@pytest.mark.parametrize("action", ["type", "refresh", "import", "clear"])
def test_other_actions_return_browse_to_the_newest_page(tmp_path: Path, action: str) -> None:
    steps = {
        "type": """const t = q("#typeFilter"); t.value = "tool_usage";
                   t.dispatchEvent(new Event("change"));""",
        "refresh": 'q("#refresh").click();',
        "import": 'q("#importJson").value = \'{"sql_pairs": []}\'; q("#doImport").click();',
        "clear": 'q("#clearConfirm").value = "CLEAR"; q("#doClear").click(); await confirmIt();',
    }[action]
    out = _paging_run(tmp_path, "await clickOlder(); out.before = snap();" + steps + """
      await sleep(60); out.after = snap(); out.last = lists().pop();
      await clickOlder(); out.older = lists().pop();
    """)
    assert "of 2000 loaded" in out["before"]["meta"]
    assert "of 1000 loaded" in out["after"]["meta"]
    assert "cursor" not in out["last"] and out["older"]["cursor"] == "at-1000"
    assert out["older"].get("memory_type") == ("tool_usage" if action == "type" else None)


def test_non_string_timestamps_render_as_text(tmp_path: Path) -> None:
    out = _paging_run(tmp_path, """
      out.created = rows().map((tr) => tr.lastElementChild.textContent);
      rows()[0].click(); await sleep(60);
      out.detail = q("#modalBody").textContent;
    """, count=4, extra=(
        "window.__store[0].timestamp = 1700000000.5; window.__store[1].timestamp = 0;"
        "window.__store[2].timestamp = null;"
    ))
    assert out["created"] == ["1700000000.5", "0", "", "2026-05-01T00:00:00Z"]
    assert "1700000000.5" in out["detail"]

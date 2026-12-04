"use strict";
const el = id => document.getElementById(id);
const names = ["Schema 与秒级时钟", "拓扑与编码闭合", "遥测与过站幂等",
  "强一致读取与版本", "回写、回读与乐观锁", "逆序补偿与基线恢复"];
const pretty = value => JSON.stringify(value, null, 2);
let selected = null;
let refreshTimer;
function node(tag, text) {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
}
function badge(status) {
  const tag = node("span", status);
  tag.className = "status";
  tag.dataset.status = status;
  return tag;
}
function details(status, label, content) {
  const box = document.createElement("details");
  const summary = document.createElement("summary");
  summary.append(badge(status), document.createTextNode(label));
  box.append(summary, node("pre", pretty(content)));
  return box;
}
function connection(data) {
  if (selected !== data.adapter_url) {
    el("address").value = data.adapter_url;
    el("strict").checked = data.strict_unknown_fields;
    el("certificate").hidden = true;
    selected = data.adapter_url;
  }
  const rows = data.registrations.map(r =>
    node("div", [r.adapter_name, r.environment_mode, r.plant_namespace, r.callback_base_url].join("  /  ")));
  el("registered").replaceChildren(...(rows.length ? rows : [node("span", "等待厂区注册")]));
  streams(data);
  if (data.report) showReport(data.report);
  else clearReport();
}
function table(headers, rows) {
  const grid = node("table", "");
  const head = grid.createTHead().insertRow();
  headers.forEach(title => head.append(node("th", title)));
  const body = grid.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const text of values) {
      const cell = row.insertCell();
      cell.textContent = text;
      cell.dataset.status = text;
    }
  }
  return grid;
}
function streams(data) {
  const marks = data.stream_watermarks || [];
  el("watermarks").replaceChildren(marks.length ? table(["厂区","来源","流","连续水位"],
    marks.map(r => [r.plant_namespace,r.source_id,r.stream_id,r.acked_sequence_no])) : node("span","等待事件"));
  const rows = (data.sequence_gaps || []).map(gap => {
    const p = node("p", [gap.plant_namespace, gap.source_id, gap.stream_id, gap.resolution,
      "[" + gap.expected_sequence_no + ", " + gap.observed_sequence_no + ")", gap.snapshot_id || ""].join("  "));
    if (gap.resolution === "open") {
      const button = node("button","断点补拉");
      button.onclick = () => action("resume", gap);
      p.append(button);
    }
    return p;
  });
  for (const skip of data.snapshot_skips || []) {
    rows.push(node("p", [skip.plant_namespace,skip.source_id,skip.stream_id,
      skip.from_sequence_no + "–" + skip.through_sequence_no, "已用快照恢复",skip.snapshot_id].join("  ")));
  }
  el("gaps").replaceChildren(...rows);
}
function clearReport() {
  el("matrix").replaceChildren(); el("commitment").textContent = ""; el("evidence").replaceChildren();
}
function showReport(report) {
  const dims = ["read","write","version_conflict","compensate"];
  const rows = Object.entries(report.capability_matrix).map(([domain, flags]) => [domain,...dims.map(k => flags[k])]);
  el("matrix").replaceChildren(table(["业务域",...dims], rows));
  el("commitment").textContent = report.commitment_notice;
  el("evidence").replaceChildren(...["receiver_self_check","adapter_conformance","live_business_data_evidence",
    "write_and_recovery_evidence"].map(k => {
      const box = node("details","");
      box.append(node("summary",k),node("pre",pretty(report[k])));
      return box;
    }));
  report.gates.forEach(gate);
  el("certificate").hidden = !report.conformance_passed;
  el("notice").textContent = report.conformance_passed ? "6 / 6 通过" : "验收未通过";
}
async function refresh() {
  try { connection(await (await fetch("/api/mock/state")).json()); }
  catch(err) { el("notice").textContent = err.message; }
}
function reset() {
  const rows = names.map((name, i) => {
    const row = document.createElement("li");
    row.append(badge("WAIT"), document.createTextNode((i + 1) + ". " + name));
    return row;
  });
  el("gates").replaceChildren(...rows);
  clearReport();
  el("certificate").hidden = true;
}
function gate(g) {
  const row = el("gates").children[g.gate - 1];
  if (!row) return;
  const time = g.duration_ms === undefined ? "" : "  ·  " + g.duration_ms + " ms";
  row.replaceChildren(details(g.status, g.gate + ". " + g.name + time, g.evidence ?? "运行中"));
}
function packet(p) {
  const err = p.result.error;
  const reason = err ? "  ·  " + err.code + " " + err.field_path + " " + err.message : "";
  const box = details(p.status, p.route + reason, {body:p.body, result:p.result});
  el("empty")?.remove(); el("inspector").prepend(box);
  if (el("inspector").children.length > 160) el("inspector").lastElementChild.remove();
}
async function action(name, fields = {}) {
  if (!el("address").reportValidity()) return;
  const buttons = document.querySelectorAll("button");
  buttons.forEach(b => b.disabled = true);
  el("notice").textContent = "请求处理中…";
  try {
    const response = await fetch("/api/mock/" + name, {method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({...fields,adapter_url:el("address").value.trim(),strict_unknown_fields:el("strict").checked})});
    const result = await response.json();
    if (!response.ok) throw Error(result.error?.message || String(response.status));
    if (name === "adapter") connection(result);
    if (name === "run") {
      showReport(result);
    } else {
      el("notice").textContent = name === "dispatch" ? "测试派工已回读并回滚" : "操作完成";
    }
    el("response").hidden = false;
    el("response").querySelector("pre").textContent = pretty(result);
  } catch (err) {
    el("notice").textContent = err.message;
  } finally { buttons.forEach(b => b.disabled = false); }
}
el("target").addEventListener("submit", e => {e.preventDefault(); action("adapter");});
for (const id of ["snapshot","dispatch","run"]) el(id).onclick = () => action(id);
reset();
refresh();
const stream = new EventSource("/api/mock/events");
stream.onmessage = event => {
  const data = JSON.parse(event.data);
  if (data.type === "connection") connection(data);
  if (data.type === "stream" && !refreshTimer) {
    refreshTimer = setTimeout(() => { refreshTimer = null; refresh(); }, 250);
  }
  if (data.type === "start") { reset(); el("notice").textContent = "验收运行中"; }
  if (data.type === "gate") gate(data);
  if (data.type === "packet") packet(data);
  if (data.type === "done") {
    refresh();
  }
  if (data.type === "recovery") el("notice").textContent = data.message;
};

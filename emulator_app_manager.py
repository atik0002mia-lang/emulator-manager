#!/usr/bin/env python3
"""
Emulator App Manager — Single-file Web UI for viewing installed Android emulator apps
and clearing app data with 1 click via ADB.

Usage:
    python emulator_app_manager.py [--port 8765] [--adb "C:\\path\\to\\adb.exe"] [--no-browser]
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

PACKAGE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
HOST_PORT_RE = re.compile(r"^[A-Za-z0-9.\-]+:[0-9]{1,5}$")

COMMON_ADB_RELATIVE_PATHS = [
    r"Android\Sdk\platform-tools\adb.exe",
    r"LDPlayer\LDPlayer9\adb.exe",
    r"LDPlayer\LDPlayer4.0\adb.exe",
    r"LDPlayer\LDPlayer3.0\adb.exe",
    r"Program Files\LDPlayer\LDPlayer9\adb.exe",
    r"Program Files\BlueStacks_nxt\HD-Adb.exe",
    r"Program Files\BlueStacks\HD-Adb.exe",
    r"Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
    r"Program Files\Netease\MuMu Player 12\shell\adb.exe",
    r"Program Files (x86)\Nox\bin\nox_adb.exe",
    r"Program Files\Nox\bin\nox_adb.exe",
    r"Program Files\Microvirt\MEmu\adb.exe",
    r"Program Files\Genymobile\Genymotion\tools\adb.exe",
    r"platform-tools\adb.exe",
]


def detect_adb_path(explicit: str | None = None) -> str | None:
    """Find an existing adb executable from explicit path, PATH, env vars, or common emulator installs."""
    candidates: list[Path] = []

    if explicit:
        candidates.append(Path(explicit))

    script_dir = Path(__file__).resolve().parent
    for name in ("adb.exe", "adb", "HD-Adb.exe", "nox_adb.exe"):
        candidates.append(script_dir / name)

    for exe in ("adb", "adb.exe", "HD-Adb.exe", "nox_adb.exe"):
        found = shutil.which(exe)
        if found:
            candidates.append(Path(found))

    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        env_val = os.environ.get(env_key)
        if env_val:
            candidates.append(Path(env_val) / "platform-tools" / "adb.exe")
            candidates.append(Path(env_val) / "platform-tools" / "adb")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe")

    for drive in ("C:\\", "D:\\", "E:\\"):
        if os.path.exists(drive):
            for rel in COMMON_ADB_RELATIVE_PATHS:
                candidates.append(Path(drive) / rel)

    seen: set[str] = set()
    for path in candidates:
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        if resolved.lower() in seen:
            continue
        seen.add(resolved.lower())
        if path.is_file():
            return str(path)

    return None


class AdbManager:
    def __init__(self, adb_path: str | None = None) -> None:
        self._lock = threading.Lock()
        self.adb_path: str | None = detect_adb_path(adb_path)

    def set_adb_path(self, new_path: str) -> tuple[bool, str]:
        cleaned = new_path.strip().strip('"')
        if not cleaned:
            detected = detect_adb_path()
            with self._lock:
                self.adb_path = detected
            if detected:
                return True, f"Auto-detected ADB: {detected}"
            return False, "ADB path cleared, but no ADB binary was auto-detected."

        p = Path(cleaned)
        if not p.is_file():
            return False, f"File not found: {cleaned}"

        with self._lock:
            self.adb_path = str(p)
        return True, f"ADB path set to: {p}"

    def _run(self, args: list[str], timeout: float = 20.0) -> tuple[bool, str, str]:
        with self._lock:
            adb = self.adb_path
        if not adb:
            return False, "", "ADB executable not found. Set the path to adb.exe in the top bar."

        cmd = [adb, *args]
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
                creationflags=creationflags,
            )
            ok = proc.returncode == 0
            return ok, proc.stdout.strip(), proc.stderr.strip()
        except subprocess.TimeoutExpired:
            return False, "", f"ADB command timed out after {int(timeout)}s."
        except OSError as exc:
            return False, "", f"Failed to run ADB: {exc}"

    def list_devices(self) -> dict[str, Any]:
        ok, out, err = self._run(["devices", "-l"], timeout=15.0)
        if not ok:
            return {"ok": False, "adbPath": self.adb_path, "devices": [], "error": err or out or "ADB error"}

        devices: list[dict[str, str]] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            meta: dict[str, str] = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    meta[k] = v
            devices.append(
                {
                    "serial": serial,
                    "state": state,
                    "model": meta.get("model", "").replace("_", " "),
                    "device": meta.get("device", ""),
                    "product": meta.get("product", ""),
                }
            )
        return {"ok": True, "adbPath": self.adb_path, "devices": devices}

    def connect(self, target: str) -> dict[str, Any]:
        target = target.strip()
        if not HOST_PORT_RE.match(target):
            return {"ok": False, "error": "Invalid address. Use format like 127.0.0.1:5555"}
        ok, out, err = self._run(["connect", target], timeout=12.0)
        msg = out or err
        success = ok and ("connected" in msg.lower() or "already connected" in msg.lower())
        return {"ok": success, "message": msg or ("Connected" if success else "Connection failed")}

    def list_packages(self, serial: str, scope: str = "user") -> dict[str, Any]:
        if not SERIAL_RE.match(serial):
            return {"ok": False, "error": "Invalid device serial.", "packages": []}

        def fetch(flag: str) -> tuple[bool, set[str], str]:
            ok, out, err = self._run(["-s", serial, "shell", "pm", "list", "packages", flag], timeout=25.0)
            if not ok:
                return False, set(), err or out or "Failed to query packages."
            pkgs: set[str] = set()
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    name = line[len("package:") :].strip()
                    if name:
                        pkgs.add(name)
            return True, pkgs, ""

        if scope == "user":
            ok, user_pkgs, err = fetch("-3")
            if not ok:
                return {"ok": False, "error": err, "packages": []}
            items = [{"package": p, "type": "user"} for p in sorted(user_pkgs)]
            return {"ok": True, "packages": items}

        if scope == "system":
            ok, sys_pkgs, err = fetch("-s")
            if not ok:
                return {"ok": False, "error": err, "packages": []}
            items = [{"package": p, "type": "system"} for p in sorted(sys_pkgs)]
            return {"ok": True, "packages": items}

        # scope == "all"
        ok_u, user_pkgs, err_u = fetch("-3")
        ok_s, sys_pkgs, err_s = fetch("-s")
        if not ok_u and not ok_s:
            return {"ok": False, "error": err_u or err_s, "packages": []}
        combined: dict[str, str] = {}
        for p in sys_pkgs:
            combined[p] = "system"
        for p in user_pkgs:
            combined[p] = "user"
        items = [{"package": p, "type": combined[p]} for p in sorted(combined)]
        return {"ok": True, "packages": items}

    def clear_data(self, serial: str, package: str) -> dict[str, Any]:
        if not SERIAL_RE.match(serial):
            return {"ok": False, "error": "Invalid device serial."}
        if not PACKAGE_RE.match(package):
            return {"ok": False, "error": "Invalid package name."}

        ok, out, err = self._run(["-s", serial, "shell", "pm", "clear", package], timeout=25.0)
        combined = " ".join(x for x in (out, err) if x).strip()
        if ok and "success" in combined.lower():
            return {"ok": True, "package": package, "message": combined or "Success"}
        return {"ok": False, "package": package, "error": combined or "Failed to clear app data."}

    def force_stop(self, serial: str, package: str) -> dict[str, Any]:
        if not SERIAL_RE.match(serial):
            return {"ok": False, "error": "Invalid device serial."}
        if not PACKAGE_RE.match(package):
            return {"ok": False, "error": "Invalid package name."}

        ok, out, err = self._run(["-s", serial, "shell", "am", "force-stop", package], timeout=15.0)
        combined = " ".join(x for x in (out, err) if x).strip()
        if ok:
            return {"ok": True, "package": package, "message": combined or "Force stopped"}
        return {"ok": False, "package": package, "error": combined or "Failed to force stop app."}


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Emulator App Manager</title>
<style>
  :root {
    --bg: #0f1117;
    --panel: #171a23;
    --panel-2: #1f2430;
    --border: #2a3040;
    --text: #e8ecf4;
    --muted: #93a0b8;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --danger: #ef4444;
    --danger-hover: #dc2626;
    --warn: #f59e0b;
    --ok: #22c55e;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  .container {
    max-width: 1120px;
    margin: 0 auto;
    padding: 20px;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 18px;
  }
  h1 {
    margin: 0;
    font-size: 22px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .subtitle {
    color: var(--muted);
    font-size: 13px;
    margin-top: 2px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    margin-bottom: 14px;
  }
  .row {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }
  .grow { flex: 1 1 220px; }
  label.small {
    display: block;
    font-size: 12px;
    color: var(--muted);
    margin-bottom: 4px;
  }
  input[type="text"], select {
    width: 100%;
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 11px;
    font-size: 14px;
    outline: none;
  }
  input[type="text"]:focus, select:focus {
    border-color: var(--accent);
  }
  button {
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    color: #fff;
    background: var(--panel-2);
    border: 1px solid var(--border);
    transition: background 0.15s ease, opacity 0.15s ease;
    white-space: nowrap;
  }
  button:hover:not(:disabled) { background: #2a3142; }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn-primary { background: var(--accent); border-color: var(--accent); }
  .btn-primary:hover:not(:disabled) { background: var(--accent-hover); }
  .btn-danger { background: var(--danger); border-color: var(--danger); }
  .btn-danger:hover:not(:disabled) { background: var(--danger-hover); }
  .btn-warn { background: #b45309; border-color: #b45309; }
  .btn-warn:hover:not(:disabled) { background: #92400e; }
  .btn-ok { background: #15803d; border-color: #15803d; }

  .tabs {
    display: inline-flex;
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 3px;
    gap: 3px;
  }
  .tab {
    background: transparent;
    border: none;
    color: var(--muted);
    padding: 6px 12px;
    border-radius: 6px;
  }
  .tab.active {
    background: var(--accent);
    color: #fff;
  }
  .stats {
    font-size: 13px;
    color: var(--muted);
  }
  .table-wrap {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
  }
  table {
    width: 100%;
    border-collapse: collapse;
  }
  th, td {
    padding: 10px 14px;
    text-align: left;
    border-bottom: 1px solid var(--border);
    font-size: 14px;
  }
  th {
    background: var(--panel-2);
    color: var(--muted);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: rgba(255, 255, 255, 0.02); }
  .pkg {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 13.5px;
    word-break: break-all;
  }
  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
  }
  .badge-user { background: rgba(59, 130, 246, 0.18); color: #93c5fd; }
  .badge-system { background: rgba(148, 163, 184, 0.18); color: #cbd5e1; }
  .actions {
    display: flex;
    gap: 8px;
    justify-content: flex-end;
    flex-wrap: wrap;
  }
  .empty {
    padding: 36px 16px;
    text-align: center;
    color: var(--muted);
  }
  .toast-box {
    position: fixed;
    right: 18px;
    bottom: 18px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    z-index: 999;
    max-width: 380px;
  }
  .toast {
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 13px;
    font-weight: 500;
    background: var(--panel-2);
    border: 1px solid var(--border);
    box-shadow: 0 10px 25px rgba(0, 0, 0, 0.4);
  }
  .toast.ok { border-left: 4px solid var(--ok); }
  .toast.err { border-left: 4px solid var(--danger); }
  .toggle-label {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 13px;
    color: var(--muted);
    cursor: pointer;
    user-select: none;
  }
  details summary {
    cursor: pointer;
    color: var(--muted);
    font-size: 13px;
    user-select: none;
  }
  .adb-settings {
    margin-top: 10px;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: flex-end;
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Emulator App Manager</h1>
      <div class="subtitle">Installed apps view &amp; 1-click Clear Data via ADB</div>
    </div>
    <div class="row">
      <button class="btn-primary" onclick="refreshAll()">Refresh Devices &amp; Apps</button>
    </div>
  </header>

  <div class="card">
    <div class="row">
      <div class="grow">
        <label class="small" for="deviceSelect">Connected Emulator / Device</label>
        <select id="deviceSelect" onchange="loadApps()"></select>
      </div>
      <div style="flex: 0 1 240px;">
        <label class="small" for="connectInput">ADB Connect (optional)</label>
        <div class="row" style="flex-wrap: nowrap;">
          <input id="connectInput" type="text" placeholder="127.0.0.1:5555" value="127.0.0.1:5555">
          <button onclick="connectAdb()">Connect</button>
        </div>
      </div>
    </div>

    <details style="margin-top: 12px;">
      <summary>ADB Binary Settings (<span id="adbStatus">detecting...</span>)</summary>
      <div class="adb-settings">
        <div class="grow">
          <label class="small" for="adbPathInput">Path to adb.exe (leave blank to auto-detect)</label>
          <input id="adbPathInput" type="text" placeholder="C:\LDPlayer\LDPlayer9\adb.exe">
        </div>
        <button class="btn-primary" onclick="saveAdbPath()">Apply ADB Path</button>
      </div>
    </details>
  </div>

  <div class="card">
    <div class="row" style="justify-content: space-between;">
      <div class="row">
        <div class="tabs">
          <button class="tab active" data-scope="user" onclick="setScope('user')">User Apps</button>
          <button class="tab" data-scope="all" onclick="setScope('all')">All Apps</button>
          <button class="tab" data-scope="system" onclick="setScope('system')">System Apps</button>
        </div>
        <label class="toggle-label" title="Keep unchecked for instant 1-click clear data">
          <input type="checkbox" id="confirmToggle">
          Ask confirmation
        </label>
      </div>
      <div class="row">
        <input id="searchInput" type="text" placeholder="Search package name..." style="width: 240px;" oninput="renderTable()">
        <button class="btn-danger" id="bulkClearBtn" onclick="clearSelected()" disabled>Clear Selected (0)</button>
      </div>
    </div>
    <div class="row" style="justify-content: space-between; margin-top: 10px;">
      <div class="stats" id="statsText">Loading...</div>
      <div class="row">
        <button onclick="selectAllVisible(true)">Select Visible</button>
        <button onclick="selectAllVisible(false)">Unselect All</button>
      </div>
    </div>
  </div>

  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th style="width: 36px;"><input type="checkbox" id="masterCheck" onchange="selectAllVisible(this.checked)"></th>
          <th>Package Name</th>
          <th style="width: 100px;">Type</th>
          <th style="width: 240px; text-align: right;">Actions</th>
        </tr>
      </thead>
      <tbody id="appTableBody">
        <tr><td colspan="4" class="empty">Loading devices...</td></tr>
      </tbody>
    </table>
  </div>
</div>

<div class="toast-box" id="toastBox"></div>

<script>
  let currentScope = "user";
  let allPackages = [];
  let selectedPackages = new Set();

  function toast(msg, isError = false) {
    const box = document.getElementById("toastBox");
    const el = document.createElement("div");
    el.className = "toast " + (isError ? "err" : "ok");
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options
    });
    return await res.json();
  }

  async function refreshDevices() {
    const data = await api("/api/devices");
    const statusEl = document.getElementById("adbStatus");
    const pathInput = document.getElementById("adbPathInput");
    statusEl.textContent = data.adbPath ? data.adbPath : "NOT FOUND";
    if (data.adbPath && !pathInput.value) pathInput.value = data.adbPath;

    const sel = document.getElementById("deviceSelect");
    const prev = sel.value;
    sel.innerHTML = "";

    if (!data.ok) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "ADB Error: " + (data.error || "Unknown error");
      sel.appendChild(opt);
      toast(data.error || "ADB error", true);
      return false;
    }

    if (!data.devices.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No emulator/device detected (try ADB Connect or check emulator)";
      sel.appendChild(opt);
      document.getElementById("appTableBody").innerHTML =
        '<tr><td colspan="4" class="empty">No active emulator detected. Start your emulator or use ADB Connect above.</td></tr>';
      document.getElementById("statsText").textContent = "0 devices connected";
      return false;
    }

    for (const d of data.devices) {
      const opt = document.createElement("option");
      opt.value = d.serial;
      const label = [d.serial, d.model ? `(${d.model})` : "", `[${d.state}]`].filter(Boolean).join(" ");
      opt.textContent = label;
      sel.appendChild(opt);
    }

    if (prev && [...sel.options].some(o => o.value === prev)) {
      sel.value = prev;
    }
    return true;
  }

  async function loadApps() {
    const serial = document.getElementById("deviceSelect").value;
    selectedPackages.clear();
    updateBulkButton();
    if (!serial) return;

    document.getElementById("appTableBody").innerHTML =
      '<tr><td colspan="4" class="empty">Loading installed apps...</td></tr>';

    const data = await api(`/api/packages?serial=${encodeURIComponent(serial)}&scope=${encodeURIComponent(currentScope)}`);
    if (!data.ok) {
      allPackages = [];
      document.getElementById("appTableBody").innerHTML =
        `<tr><td colspan="4" class="empty">Error: ${escapeHtml(data.error || "Failed to list packages")}</td></tr>`;
      document.getElementById("statsText").textContent = "Failed to load packages";
      toast(data.error || "Failed to list packages", true);
      return;
    }

    allPackages = data.packages || [];
    renderTable();
  }

  function getVisiblePackages() {
    const q = document.getElementById("searchInput").value.trim().toLowerCase();
    if (!q) return allPackages;
    return allPackages.filter(item => item.package.toLowerCase().includes(q));
  }

  function escapeHtml(str) {
    return str.replace(/[&<>"']/g, ch => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[ch]));
  }

  function renderTable() {
    const visible = getVisiblePackages();
    const tbody = document.getElementById("appTableBody");
    document.getElementById("statsText").textContent =
      `Showing ${visible.length} of ${allPackages.length} apps (${currentScope})`;

    if (!visible.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="empty">No matching apps found.</td></tr>';
      return;
    }

    tbody.innerHTML = visible.map(item => {
      const pkg = escapeHtml(item.package);
      const checked = selectedPackages.has(item.package) ? "checked" : "";
      const badgeClass = item.type === "user" ? "badge-user" : "badge-system";
      return `
        <tr>
          <td><input type="checkbox" ${checked} onchange="toggleSelect('${pkg}', this.checked)"></td>
          <td class="pkg">${pkg}</td>
          <td><span class="badge ${badgeClass}">${item.type}</span></td>
          <td>
            <div class="actions">
              <button class="btn-warn" onclick="forceStop('${pkg}', this)">Force Stop</button>
              <button class="btn-danger" onclick="clearData('${pkg}', this)">Clear Data</button>
            </div>
          </td>
        </tr>
      `;
    }).join("");
  }

  function setScope(scope) {
    currentScope = scope;
    document.querySelectorAll(".tab").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.scope === scope);
    });
    loadApps();
  }

  function toggleSelect(pkg, checked) {
    if (checked) selectedPackages.add(pkg);
    else selectedPackages.delete(pkg);
    updateBulkButton();
  }

  function selectAllVisible(checked) {
    for (const item of getVisiblePackages()) {
      if (checked) selectedPackages.add(item.package);
      else selectedPackages.delete(item.package);
    }
    document.getElementById("masterCheck").checked = checked;
    updateBulkButton();
    renderTable();
  }

  function updateBulkButton() {
    const btn = document.getElementById("bulkClearBtn");
    btn.textContent = `Clear Selected (${selectedPackages.size})`;
    btn.disabled = selectedPackages.size === 0;
  }

  async function clearData(pkg, btnEl) {
    const serial = document.getElementById("deviceSelect").value;
    if (!serial) return;
    if (document.getElementById("confirmToggle").checked) {
      if (!confirm(`Clear all data for ${pkg}?`)) return;
    }

    const originalText = btnEl ? btnEl.textContent : "";
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Clearing..."; }

    try {
      const data = await api("/api/clear", {
        method: "POST",
        body: JSON.stringify({ serial, package: pkg })
      });
      if (data.ok) {
        toast(`Cleared data: ${pkg}`);
        if (btnEl) {
          btnEl.className = "btn-ok";
          btnEl.textContent = "Cleared!";
          setTimeout(() => {
            btnEl.className = "btn-danger";
            btnEl.textContent = originalText;
            btnEl.disabled = false;
          }, 1400);
          return;
        }
      } else {
        toast(`Failed (${pkg}): ${data.error || "Unknown error"}`, true);
      }
    } catch (e) {
      toast(`Request failed: ${e.message}`, true);
    }
    if (btnEl) { btnEl.disabled = false; btnEl.textContent = originalText; }
  }

  async function forceStop(pkg, btnEl) {
    const serial = document.getElementById("deviceSelect").value;
    if (!serial) return;
    const originalText = btnEl ? btnEl.textContent : "";
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Stopping..."; }
    try {
      const data = await api("/api/force-stop", {
        method: "POST",
        body: JSON.stringify({ serial, package: pkg })
      });
      if (data.ok) toast(`Force stopped: ${pkg}`);
      else toast(`Failed (${pkg}): ${data.error || "Unknown error"}`, true);
    } catch (e) {
      toast(`Request failed: ${e.message}`, true);
    }
    if (btnEl) { btnEl.disabled = false; btnEl.textContent = originalText; }
  }

  async function clearSelected() {
    const serial = document.getElementById("deviceSelect").value;
    const list = [...selectedPackages];
    if (!serial || !list.length) return;
    if (document.getElementById("confirmToggle").checked) {
      if (!confirm(`Clear data for ${list.length} selected apps?`)) return;
    }
    const btn = document.getElementById("bulkClearBtn");
    btn.disabled = true;
    let okCount = 0;
    let failCount = 0;
    for (let i = 0; i < list.length; i++) {
      btn.textContent = `Clearing ${i + 1}/${list.length}...`;
      const res = await api("/api/clear", {
        method: "POST",
        body: JSON.stringify({ serial, package: list[i] })
      });
      if (res.ok) okCount++;
      else failCount++;
    }
    selectedPackages.clear();
    updateBulkButton();
    renderTable();
    toast(`Bulk clear done: ${okCount} cleared, ${failCount} failed.`, failCount > 0);
  }

  async function connectAdb() {
    const target = document.getElementById("connectInput").value.trim();
    if (!target) return;
    const data = await api("/api/connect", {
      method: "POST",
      body: JSON.stringify({ target })
    });
    toast(data.message || data.error || "Done", !data.ok);
    await refreshAll();
  }

  async function saveAdbPath() {
    const path = document.getElementById("adbPathInput").value;
    const data = await api("/api/adb-path", {
      method: "POST",
      body: JSON.stringify({ path })
    });
    toast(data.message || "Updated", !data.ok);
    await refreshAll();
  }

  async function refreshAll() {
    const hasDevices = await refreshDevices();
    if (hasDevices) await loadApps();
  }

  refreshAll();
</script>
</body>
</html>
"""


def make_handler(adb: AdbManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep console output clean; only log errors if needed
            pass

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, content: str) -> None:
            body = content.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 1_048_576:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_html(HTML_PAGE)
                return

            if parsed.path == "/api/devices":
                self._send_json(adb.list_devices())
                return

            if parsed.path == "/api/packages":
                qs = parse_qs(parsed.query)
                serial = (qs.get("serial") or [""])[0].strip()
                scope = (qs.get("scope") or ["user"])[0].strip()
                if scope not in ("user", "system", "all"):
                    scope = "user"
                self._send_json(adb.list_packages(serial, scope))
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            body = self._read_json_body()

            if parsed.path == "/api/clear":
                serial = str(body.get("serial", "")).strip()
                package = str(body.get("package", "")).strip()
                self._send_json(adb.clear_data(serial, package))
                return

            if parsed.path == "/api/force-stop":
                serial = str(body.get("serial", "")).strip()
                package = str(body.get("package", "")).strip()
                self._send_json(adb.force_stop(serial, package))
                return

            if parsed.path == "/api/connect":
                target = str(body.get("target", "")).strip()
                self._send_json(adb.connect(target))
                return

            if parsed.path == "/api/adb-path":
                path = str(body.get("path", ""))
                ok, msg = adb.set_adb_path(path)
                self._send_json({"ok": ok, "message": msg, "adbPath": adb.adb_path})
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return Handler


def find_free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> int:
    parser = argparse.ArgumentParser(description="Web UI to list emulator apps and clear data in 1 click.")
    parser.add_argument("--port", type=int, default=8765, help="Local port to bind (default: 8765)")
    parser.add_argument("--adb", type=str, default=None, help="Explicit path to adb.exe")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    adb = AdbManager(args.adb)
    port = find_free_port(args.port)
    url = f"http://127.0.0.1:{port}"

    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(adb))
    print(f"[+] Emulator App Manager running at: {url}")
    print(f"[+] Detected ADB: {adb.adb_path or 'NOT FOUND (configure in Web UI or pass --adb)'}")
    print("[+] Press Ctrl+C to stop.")

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] Shutting down...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

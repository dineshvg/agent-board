#!/usr/bin/env python3
"""Zero-dependency HTTP server providing:
- Google Cloud-styled web console UI (GET /)
- JSON REST API (/api/*, including GET /api/mcp)
- HTTP MCP endpoint (POST /mcp) with live client/tool telemetry
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_core import (  # noqa: E402
    SERVER_INFO,
    SUPPORTED_PROTOCOLS,
    TOOLS,
    call_tool,
    handle_jsonrpc,
)
from remote import board_token  # noqa: E402
from store import (  # noqa: E402
    DEFAULT_STALE_MINUTES,
    ConflictError,
    BoardStore,
    NotFoundError,
    ValidationError,
)

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
SESSION_COOKIE = "agent_board_session"
SESSION_SECONDS = 30 * 24 * 60 * 60
MIN_TOKEN_LENGTH = 16
MIN_PASSWORD_LENGTH = 10
PASSWORD_ROUNDS = 600_000
# After this many wrong passwords within the window, passwords are refused until it passes.
MAX_FAILED_LOGINS = 5
FAILED_LOGIN_SECONDS = 60
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TASK_ACTION_RE = re.compile(r"^/api/tasks/(\d+)/(claim|update)$")
# POST path -> (MCP tool, success status)
_POST_ROUTES = {
    "/api/heartbeat": ("heartbeat", HTTPStatus.OK),
    "/api/locks": ("lock_resource", HTTPStatus.OK),
    "/api/locks/release": ("release_resource", HTTPStatus.OK),
    "/api/tasks": ("create_task", HTTPStatus.CREATED),
    "/api/handoffs": ("hand_off", HTTPStatus.CREATED),
    "/api/messages": ("send_message", HTTPStatus.CREATED),
    "/api/messages/ack": ("ack_messages", HTTPStatus.OK),
    "/api/runs/stop": ("stop_run", HTTPStatus.OK),
    "/api/agents/archive": ("archive_agent", HTTPStatus.OK),
}

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en" data-theme="light">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Agent Board — Console</title>
  <style>
    :root {
      --bg: #f8f9fa;
      --surface: #ffffff;
      --surface-alt: #f1f3f4;
      --hover: #f5f7f9;
      --border: #dadce0;
      --border-subtle: #e8eaed;
      --text: #202124;
      --text-secondary: #5f6368;
      --text-muted: #80868b;
      --primary: #1a73e8;
      --primary-hover: #1765cc;
      --primary-soft: #e8f0fe;
      --primary-text: #1967d2;
      --ok: #137333;
      --ok-soft: #e6f4ea;
      --warn: #b06000;
      --warn-soft: #fef7e0;
      --err: #c5221f;
      --err-soft: #fce8e6;
      --code-bg: #f1f3f4;
      --shadow-sm: 0 1px 2px rgba(60, 64, 67, 0.12), 0 1px 3px 1px rgba(60, 64, 67, 0.06);
      --snackbar-bg: #323232;
      --snackbar-text: #f8f9fa;
      --font-sans: "Google Sans", "Roboto", -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
      --font-mono: "Roboto Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      --topbar-h: 48px;
      --nav-w: 236px;
    }
    html[data-theme="dark"] {
      color-scheme: dark;
      --bg: #17181b;
      --surface: #202124;
      --surface-alt: #292a2d;
      --hover: #2d2e31;
      --border: #3c4043;
      --border-subtle: #323539;
      --text: #e8eaed;
      --text-secondary: #bdc1c6;
      --text-muted: #9aa0a6;
      --primary: #8ab4f8;
      --primary-hover: #aecbfa;
      --primary-soft: rgba(138, 180, 248, 0.16);
      --primary-text: #8ab4f8;
      --ok: #81c995;
      --ok-soft: rgba(129, 201, 149, 0.16);
      --warn: #fdd663;
      --warn-soft: rgba(253, 214, 99, 0.16);
      --err: #f28b82;
      --err-soft: rgba(242, 139, 130, 0.16);
      --code-bg: #292a2d;
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.4);
      --snackbar-bg: #e8eaed;
      --snackbar-text: #202124;
    }
    * { box-sizing: border-box; }
    html, body { height: 100%; }
    .sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
    .run-banner { border: 1px solid var(--primary); background: var(--primary-soft); border-radius: 8px; margin: 0 0 16px; overflow: hidden; }
    .run-banner[hidden] { display: none; }
    .run-banner-row { display: flex; align-items: center; gap: 12px; padding: 10px 14px; flex-wrap: wrap; }
    .run-banner-row + .run-banner-row { border-top: 1px solid var(--border); }
    .run-banner-text { flex: 1; min-width: 200px; }
    .spinner { width: 14px; height: 14px; border-radius: 50%; border: 2px solid var(--primary); border-right-color: transparent; flex: none; animation: spin 0.9s linear infinite; display: inline-block; vertical-align: -2px; }
    @keyframes spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) { .spinner { animation: none; border-right-color: var(--primary); } }
    .bar-cell { display: flex; align-items: center; gap: 8px; min-width: 140px; }
    .bar-track { flex: 1; height: 8px; background: var(--surface-alt); border-radius: 0 4px 4px 0; }
    .bar-fill { display: block; height: 100%; background: var(--primary); border-radius: 0 4px 4px 0; }
    .bar-value { min-width: 3ch; text-align: right; font-variant-numeric: tabular-nums; }
    body {
      margin: 0;
      font-family: var(--font-sans);
      font-size: 13px;
      color: var(--text);
      background: var(--bg);
      -webkit-font-smoothing: antialiased;
    }

    /* Top App Bar (Google Cloud style) */
    .topbar {
      position: fixed;
      top: 0; left: 0; right: 0;
      height: var(--topbar-h);
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 12px;
      gap: 12px;
      z-index: 30;
    }
    .topbar-left, .topbar-right {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }
    .icon-btn {
      width: 32px; height: 32px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      border-radius: 50%;
      border: 0;
      background: transparent;
      color: var(--text-secondary);
      cursor: pointer;
      padding: 0;
    }
    .icon-btn:hover { background: var(--surface-alt); color: var(--text); }
    .brand {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 16px;
      font-weight: 500;
      color: var(--text);
      letter-spacing: -0.01em;
      white-space: nowrap;
      padding-right: 6px;
    }
    .project-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 28px;
      padding: 0 10px;
      border: 1px solid var(--border);
      border-radius: 4px;
      background: var(--surface);
      color: var(--text);
      font-size: 12px;
      font-weight: 500;
      white-space: nowrap;
    }
    .search-wrap {
      flex: 1 1 320px;
      max-width: 520px;
      display: flex;
      align-items: center;
      gap: 8px;
      height: 34px;
      padding: 0 12px;
      border-radius: 4px;
      background: var(--surface-alt);
      border: 1px solid transparent;
    }
    .search-wrap:focus-within {
      background: var(--surface);
      border-color: var(--primary);
      box-shadow: 0 0 0 1px var(--primary);
    }
    .search-wrap input {
      border: 0;
      outline: 0;
      background: transparent;
      color: var(--text);
      font: inherit;
      font-size: 13px;
      width: 100%;
    }
    .sync-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--text-secondary);
      white-space: nowrap;
      padding: 0 4px;
    }
    .dot {
      width: 8px; height: 8px;
      border-radius: 50%;
      background: var(--text-muted);
      display: inline-block;
      flex: 0 0 auto;
    }
    .dot.ok { background: var(--ok); }
    .dot.warn { background: var(--warn); }
    .dot.err { background: var(--err); }

    /* Shell layout */
    .shell {
      display: flex;
      padding-top: var(--topbar-h);
      min-height: 100%;
    }
    .sidenav {
      position: fixed;
      top: var(--topbar-h);
      bottom: 0;
      left: 0;
      width: var(--nav-w);
      background: var(--surface);
      border-right: 1px solid var(--border);
      overflow-y: auto;
      padding: 8px 0 24px;
      z-index: 20;
      transition: transform 0.16s ease;
    }
    body.nav-collapsed .sidenav { transform: translateX(-100%); }
    .nav-group-label {
      padding: 12px 16px 6px;
      font-size: 11px;
      font-weight: 500;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-muted);
    }
    .nav-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      width: 100%;
      height: 36px;
      padding: 0 16px;
      border: 0;
      background: transparent;
      color: var(--text);
      font: inherit;
      font-size: 13px;
      font-weight: 450;
      text-align: left;
      cursor: pointer;
    }
    .nav-item:hover { background: var(--hover); }
    .nav-item.active {
      background: var(--primary-soft);
      color: var(--primary-text);
      font-weight: 500;
    }
    .nav-item-left {
      display: inline-flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
    }
    .nav-count {
      font-size: 11px;
      font-family: var(--font-mono);
      color: var(--text-secondary);
      background: var(--surface-alt);
      padding: 1px 6px;
      border-radius: 10px;
    }
    .nav-item.active .nav-count {
      background: rgba(26, 115, 232, 0.14);
      color: var(--primary-text);
    }
    .nav-divider {
      height: 1px;
      background: var(--border-subtle);
      margin: 8px 0;
    }

    .content {
      flex: 1;
      min-width: 0;
      margin-left: var(--nav-w);
      transition: margin-left 0.16s ease;
    }
    body.nav-collapsed .content { margin-left: 0; }
    .page-header {
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .page-header h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 400;
      letter-spacing: -0.01em;
    }
    .page-header .sub {
      font-size: 12px;
      color: var(--text-secondary);
      margin-top: 2px;
    }
    .page-body {
      padding: 16px 24px 40px;
      max-width: 1400px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }

    /* Controls & buttons */
    select, input[type="text"], input[type="number"], textarea {
      font: inherit;
      font-size: 13px;
      color: var(--text);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 6px 10px;
    }
    select:focus, input[type="text"]:focus, input[type="number"]:focus, textarea:focus {
      outline: none;
      border-color: var(--primary);
      box-shadow: 0 0 0 1px var(--primary);
    }
    .btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 32px;
      padding: 0 14px;
      border-radius: 4px;
      border: 1px solid transparent;
      font: inherit;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      white-space: nowrap;
    }
    .btn-primary {
      background: var(--primary);
      color: #fff;
    }
    html[data-theme="dark"] .btn-primary { color: #17181b; }
    .btn-primary:hover { background: var(--primary-hover); }
    .btn-outlined {
      background: var(--surface);
      color: var(--primary-text);
      border-color: var(--border);
    }
    .btn-outlined:hover { background: var(--hover); }
    .btn-text {
      background: transparent;
      color: var(--primary-text);
      padding: 0 8px;
      height: 26px;
      font-size: 12px;
    }
    .btn-text:hover { background: var(--primary-soft); }
    .btn-text.danger { color: var(--err); }
    .btn-text.danger:hover { background: var(--err-soft); }

    /* Cards & Grid */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 12px;
    }
    .kpi-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 14px 16px;
    }
    .kpi-label {
      font-size: 12px;
      color: var(--text-secondary);
      font-weight: 500;
    }
    .kpi-value {
      font-size: 24px;
      font-weight: 400;
      margin: 4px 0 2px;
      letter-spacing: -0.02em;
    }
    .kpi-sub { font-size: 11px; color: var(--text-muted); }

    .two-col {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
    }
    @media (max-width: 1024px) {
      .two-col { grid-template-columns: 1fr; }
    }
    @media (max-width: 780px) {
      .sidenav { box-shadow: var(--shadow-sm); }
      .content { margin-left: 0; }
      .project-pill, .search-wrap { display: none; }
    }

    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 4px;
      overflow: hidden;
    }
    .panel-header {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border-subtle);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .panel-title {
      font-size: 14px;
      font-weight: 500;
      margin: 0;
    }
    .panel-body { padding: 14px 16px; }

    /* GCP Data Tables */
    .table-wrap { overflow-x: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    th {
      text-align: left;
      font-size: 12px;
      font-weight: 500;
      color: var(--text-secondary);
      background: var(--surface);
      padding: 9px 14px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    td {
      padding: 9px 14px;
      border-bottom: 1px solid var(--border-subtle);
      vertical-align: top;
    }
    tr:last-child td { border-bottom: 0; }
    tbody tr:hover td { background: var(--hover); }
    .mono { font-family: var(--font-mono); font-size: 12px; }
    .muted { color: var(--text-secondary); }
    .truncate {
      max-width: 340px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    /* Pills & chips */
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11px;
      font-weight: 500;
      padding: 2px 8px;
      border-radius: 12px;
      white-space: nowrap;
      background: var(--surface-alt);
      color: var(--text-secondary);
    }
    .pill.ok { background: var(--ok-soft); color: var(--ok); }
    .pill.warn { background: var(--warn-soft); color: var(--warn); }
    .pill.err { background: var(--err-soft); color: var(--err); }
    .pill.primary { background: var(--primary-soft); color: var(--primary-text); }

    .chip-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
    .chip {
      height: 26px;
      padding: 0 10px;
      border-radius: 13px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text-secondary);
      font: inherit;
      font-size: 12px;
      cursor: pointer;
    }
    .chip.active {
      background: var(--primary-soft);
      border-color: transparent;
      color: var(--primary-text);
      font-weight: 500;
    }

    /* TTL progress bar */
    .ttl-bar {
      width: 84px;
      height: 4px;
      border-radius: 2px;
      background: var(--surface-alt);
      overflow: hidden;
      margin-top: 4px;
    }
    .ttl-fill {
      height: 100%;
      background: var(--primary);
    }

    /* Forms */
    .form-grid {
      display: grid;
      grid-template-columns: repeat(12, minmax(0, 1fr));
      gap: 10px;
      padding: 12px 16px;
      background: var(--bg);
      border-top: 1px solid var(--border-subtle);
    }
    .c2 { grid-column: span 2; }
    .c3 { grid-column: span 3; }
    .c4 { grid-column: span 4; }
    .c6 { grid-column: span 6; }
    .c8 { grid-column: span 8; }
    .c10 { grid-column: span 10; }
    .c12 { grid-column: span 12; }
    @media (max-width: 780px) {
      .c2, .c3, .c4, .c6, .c8, .c10 { grid-column: span 12; }
    }

    /* Code blocks */
    .code-card {
      border: 1px solid var(--border-subtle);
      border-radius: 4px;
      overflow: hidden;
    }
    .code-card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 6px 12px;
      background: var(--surface-alt);
      font-size: 12px;
      font-weight: 500;
      color: var(--text-secondary);
    }
    pre.code {
      margin: 0;
      padding: 10px 12px;
      background: var(--code-bg);
      font-family: var(--font-mono);
      font-size: 12px;
      overflow-x: auto;
      line-height: 1.5;
    }

    /* KV metadata */
    .kv-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
    }
    .kv-label { font-size: 11px; color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.04em; }
    .kv-value { font-family: var(--font-mono); font-size: 12px; margin-top: 3px; word-break: break-all; }

    /* Messages feed */
    .msg-item {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border-subtle);
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .msg-item:last-child { border-bottom: 0; }
    .msg-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .msg-body { white-space: pre-wrap; font-size: 13px; line-height: 1.5; }

    .empty {
      padding: 20px 16px;
      color: var(--text-secondary);
      font-size: 13px;
      text-align: center;
    }
    .view { display: none; }
    .view.active { display: flex; flex-direction: column; gap: 16px; }

    .snackbar {
      position: fixed;
      left: 20px;
      bottom: 20px;
      padding: 10px 16px;
      border-radius: 4px;
      background: var(--snackbar-bg);
      color: var(--snackbar-text);
      font-size: 13px;
      box-shadow: var(--shadow-sm);
      opacity: 0;
      pointer-events: none;
      transition: opacity 0.15s ease;
      z-index: 50;
    }
    .snackbar.show { opacity: 1; }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-left">
      <button class="icon-btn" id="nav-toggle" type="button" title="Toggle navigation" aria-label="Toggle navigation">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M3 6h18v2H3V6zm0 5h18v2H3v-2zm0 5h18v2H3v-2z"/></svg>
      </button>
      <div class="brand">
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">
          <rect x="2" y="3" width="9" height="8" rx="1.5" fill="#4285F4"/>
          <rect x="13" y="3" width="9" height="5" rx="1.5" fill="#34A853"/>
          <rect x="13" y="10" width="9" height="11" rx="1.5" fill="#FBBC04"/>
          <rect x="2" y="13" width="9" height="8" rx="1.5" fill="#EA4335"/>
        </svg>
        <span>Agent Board</span>
      </div>
      <select class="project-pill" id="project-select" aria-label="Select project" title="Project scope" style="padding:0 8px; cursor:pointer;">
        <option value="all">All projects</option>
      </select>
    </div>

    <div class="search-wrap">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="color: var(--text-muted); flex:0 0 auto;"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
      <input id="global-search" type="search" placeholder="Filter agents, locks, tasks, messages, MCP calls..." />
    </div>

    <div class="topbar-right">
      <select id="agent-filter" aria-label="Filter by agent">
        <option value="all">All agents</option>
      </select>
      <label class="sync-chip" title="Auto-refresh every 3s">
        <span class="dot ok" id="conn-dot"></span>
        <input type="checkbox" id="auto-refresh" checked />
        <span>Live</span>
      </label>
      <button class="icon-btn" id="refresh-btn" type="button" title="Refresh" aria-label="Refresh">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
      </button>
      <button class="btn btn-text" id="set-password" type="button" hidden>Set password</button>
      <button class="btn btn-text" id="sign-out" type="button" hidden>Sign out</button>
      <dialog id="password-dialog" style="border:1px solid #8886; border-radius:8px; padding:20px;">
        <form id="password-form" style="display:grid; gap:10px; width:300px;">
          <strong>Set console password</strong>
          <input id="password-new" type="password" autocomplete="new-password" minlength="10" required placeholder="New password (10+ characters)">
          <input id="password-again" type="password" autocomplete="new-password" minlength="10" required placeholder="Repeat it">
          <div class="chip-row" style="justify-content:flex-end;">
            <button class="btn btn-text" id="password-cancel" type="button">Cancel</button>
            <button class="btn btn-primary" type="submit">Save</button>
          </div>
        </form>
      </dialog>
      <button class="icon-btn" id="theme-toggle" type="button" title="Toggle light/dark theme" aria-label="Toggle theme">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
      </button>
    </div>
  </header>

  <div class="shell">
    <nav class="sidenav" aria-label="Main navigation">
      <div class="nav-group-label">Coordination</div>
      <button class="nav-item active" data-view="overview" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/></svg>
          Overview
        </span>
      </button>
      <button class="nav-item" data-view="agents" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-4 14.5-4 16 0"/></svg>
          Agents
        </span>
        <span class="nav-count" id="nav-agents">0</span>
      </button>
      <button class="nav-item" data-view="runs" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M5 3l14 9-14 9V3z"/></svg>
          Background runs
        </span>
        <span class="nav-count" id="nav-runs">0</span>
      </button>
      <button class="nav-item" data-view="activity" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>
          Activity
        </span>
      </button>
      <button class="nav-item" data-view="mcp" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="6" rx="1"/><rect x="3" y="14" width="18" height="6" rx="1"/><circle cx="7" cy="7" r="1"/><circle cx="7" cy="17" r="1"/></svg>
          MCP &amp; Clients
        </span>
        <span class="nav-count" id="nav-mcp">0</span>
      </button>
      <div class="nav-divider"></div>
      <div class="nav-group-label">Resources</div>
      <button class="nav-item" data-view="locks" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>
          Resource Locks
        </span>
        <span class="nav-count" id="nav-locks">0</span>
      </button>
      <button class="nav-item" data-view="tasks" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>
          Tasks
        </span>
        <span class="nav-count" id="nav-tasks">0</span>
      </button>
      <button class="nav-item" data-view="messages" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
          Messages
        </span>
        <span class="nav-count" id="nav-messages">0</span>
      </button>
      <div class="nav-divider"></div>
      <div class="nav-group-label">Operations</div>
      <button class="nav-item" data-view="events" type="button">
        <span class="nav-item-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg>
          Audit Log
        </span>
      </button>
    </nav>

    <main class="content">
      <div class="page-header">
        <div>
          <h1 id="page-title">Overview</h1>
          <div class="sub" id="page-subtitle">Connecting to coordination server...</div>
        </div>
        <div class="chip-row">
          <label class="muted" style="font-size:12px; display:inline-flex; align-items:center; gap:5px;">
            <input type="checkbox" id="show-closed" /> Show closed tasks
          </label>
        </div>
      </div>

      <div class="page-body">
        <div class="run-banner" id="run-banner" hidden></div>
        <div class="sr-only" role="status" id="run-announce"></div>
        <!-- OVERVIEW -->
        <div class="view active" id="view-overview">
          <div class="kpi-grid">
            <div class="kpi-card">
              <div class="kpi-label">Active agents</div>
              <div class="kpi-value" id="kpi-agents">0</div>
              <div class="kpi-sub" id="kpi-agents-sub">0 registered</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">MCP clients seen</div>
              <div class="kpi-value" id="kpi-mcp">0</div>
              <div class="kpi-sub" id="kpi-mcp-sub">0 recent calls</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Active resource locks</div>
              <div class="kpi-value" id="kpi-locks">0</div>
              <div class="kpi-sub">TTL-backed atomic locks</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Open / active tasks</div>
              <div class="kpi-value" id="kpi-tasks">0</div>
              <div class="kpi-sub" id="kpi-tasks-sub">0 total shown</div>
            </div>
          </div>

          <div class="two-col">
            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">Registered agents</h2>
                <button class="btn btn-text" type="button" data-goto="agents">View all</button>
              </div>
              <div class="table-wrap" id="ov-agents"></div>
            </section>

            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">MCP server &amp; connected clients</h2>
                <button class="btn btn-text" type="button" data-goto="mcp">Open MCP &amp; Clients</button>
              </div>
              <div class="table-wrap" id="ov-mcp"></div>
            </section>
          </div>

          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Usage limits</h2>
              <span class="muted">Most room first</span>
            </div>
            <div class="table-wrap" id="ov-usage"></div>
          </section>

          <div class="two-col">
            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">Resource locks</h2>
                <button class="btn btn-text" type="button" data-goto="locks">Manage</button>
              </div>
              <div class="table-wrap" id="ov-locks"></div>
            </section>

            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">Recent messages</h2>
                <button class="btn btn-text" type="button" data-goto="messages">View feed</button>
              </div>
              <div id="ov-messages"></div>
            </section>
          </div>
        </div>

        <!-- AGENTS -->
        <div class="view" id="view-agents">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Agents</h2>
              <div class="chip-row">
                <button class="chip active" type="button" data-agents="active" aria-pressed="true">Active</button>
                <button class="chip" type="button" data-agents="archived" aria-pressed="false">Archived <span id="archived-count">0</span></button>
                <button class="btn btn-text" type="button" id="archive-inactive">Archive all inactive</button>
              </div>
            </div>
            <div class="table-wrap" id="agents-table"></div>
          </section>
        </div>

        <!-- BACKGROUND RUNS -->
        <div class="view" id="view-runs">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Background runs</h2>
              <span class="muted" style="font-size:12px;">Newest first. The output stays in the log file on your computer.</span>
            </div>
            <div class="table-wrap" id="runs-table"></div>
          </section>
        </div>

        <!-- ACTIVITY -->
        <div class="view" id="view-activity">
          <div class="chip-row" style="margin-bottom:12px;" role="group" aria-label="Time range">
            <button class="chip" type="button" data-hours="24" aria-pressed="false">24 hours</button>
            <button class="chip active" type="button" data-hours="168" aria-pressed="true">7 days</button>
            <button class="chip" type="button" data-hours="0" aria-pressed="false">All time</button>
          </div>
          <p class="muted">Counts of what agents reported to the board. They say nothing about the quality of the work.</p>
          <section class="panel">
            <div class="panel-header"><h2 class="panel-title">By tool</h2></div>
            <div class="table-wrap" id="activity-tools"></div>
          </section>
          <section class="panel">
            <div class="panel-header"><h2 class="panel-title">By agent</h2></div>
            <div class="table-wrap" id="activity-agents"></div>
          </section>
        </div>

        <!-- MCP & CLIENTS -->
        <div class="view" id="view-mcp">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">MCP Server Details</h2>
              <span class="pill ok">Healthy</span>
            </div>
            <div class="panel-body">
              <div class="kv-grid" id="mcp-server-kv"></div>
            </div>
          </section>

          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Connected MCP Clients</h2>
              <span class="muted" style="font-size:12px;">Tracked automatically on initialize, tools/list, and tools/call</span>
            </div>
            <div class="table-wrap" id="mcp-clients-table"></div>
          </section>

          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Recent MCP Activity</h2>
              <span class="muted" style="font-size:12px;" id="mcp-calls-meta">Last 50 calls (200 buffered)</span>
            </div>
            <div class="table-wrap" id="mcp-calls-table"></div>
          </section>

          <div class="two-col">
            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">Connect via HTTP MCP</h2>
              </div>
              <div class="panel-body">
                <div class="code-card">
                  <div class="code-card-head">
                    <span>Endpoint (direct JSON-RPC 2.0)</span>
                    <button class="btn btn-text" type="button" data-copy="http-snippet">Copy</button>
                  </div>
                  <pre class="code" id="http-snippet"></pre>
                </div>
              </div>
            </section>

            <section class="panel">
              <div class="panel-header">
                <h2 class="panel-title">Connect via Stdio MCP Forwarder</h2>
              </div>
              <div class="panel-body">
                <div class="code-card">
                  <div class="code-card-head">
                    <span>mcpServers JSON snippet</span>
                    <button class="btn btn-text" type="button" data-copy="stdio-snippet">Copy</button>
                  </div>
                  <pre class="code" id="stdio-snippet"></pre>
                </div>
              </div>
            </section>
          </div>

          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Registered MCP Tools</h2>
              <span class="muted" style="font-size:12px;" id="mcp-tools-count"></span>
            </div>
            <div class="table-wrap" id="mcp-tools-table"></div>
          </section>
        </div>

        <!-- LOCKS -->
        <div class="view" id="view-locks">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Active Resource Locks</h2>
            </div>
            <div class="table-wrap" id="locks-table"></div>
            <form class="form-grid" id="lock-form">
              <input class="c2" type="text" name="agent" value="human" placeholder="Owner" required />
              <input class="c3" type="text" name="resource" placeholder="Resource (e.g. emulator-5554)" required />
              <input class="c4" type="text" name="reason" placeholder="Reason (optional)" />
              <input class="c1" type="number" name="ttl_minutes" value="120" min="1" max="1440" title="TTL minutes" style="grid-column:span 1;" />
              <button class="btn btn-primary c2" type="submit">Acquire lock</button>
            </form>
          </section>
        </div>

        <!-- TASKS -->
        <div class="view" id="view-tasks">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Shared Task Queue</h2>
            </div>
            <div class="table-wrap" id="tasks-table"></div>
            <form class="form-grid" id="task-form">
              <input class="c2" type="text" name="creator" value="human" placeholder="From" required />
              <input class="c2" type="text" name="assigned_to" placeholder="To (optional)" />
              <input class="c6" type="text" name="title" placeholder="New task title" required />
              <button class="btn btn-primary c2" type="submit">Add task</button>
              <input class="c6" type="text" name="files" placeholder="Files (comma-separated, optional)" />
              <input class="c6" type="text" name="details" placeholder="Details (optional)" />
            </form>
          </section>
        </div>

        <!-- MESSAGES -->
        <div class="view" id="view-messages">
          <section class="panel">
            <div class="panel-header">
              <div class="chip-row">
                <h2 class="panel-title">Message Feed</h2>
                <button class="btn btn-outlined" id="mark-all-read-btn" type="button" style="height:26px; padding:0 10px; font-size:12px;">Mark all read</button>
              </div>
              <div class="chip-row">
                <label class="muted" style="font-size:12px; display:inline-flex; align-items:center; gap:5px;" title="Automatically mark messages to you or 'all' as read when you open Messages">
                  <input type="checkbox" id="auto-mark-read" checked /> Auto-mark read as
                </label>
                <input id="reader-agent" type="text" value="human" aria-label="Reader agent ID" style="width:92px; height:26px; padding:2px 8px; font-size:12px;" />
                <div class="chip-row" id="kind-chips">
                  <button class="chip active" type="button" data-kind="all">All</button>
                  <button class="chip" type="button" data-kind="note">note</button>
                  <button class="chip" type="button" data-kind="question">question</button>
                  <button class="chip" type="button" data-kind="handoff">handoff</button>
                  <button class="chip" type="button" data-kind="alert">alert</button>
                  <button class="chip" type="button" data-kind="ack">ack</button>
                </div>
              </div>
            </div>
            <div id="messages-feed"></div>
            <form class="form-grid" id="msg-form">
              <input class="c2" type="text" name="sender" value="human" placeholder="From" required />
              <input class="c2" type="text" name="recipient" value="all" placeholder="To" required />
              <select class="c2" name="kind">
                <option value="note">note</option>
                <option value="question">question</option>
                <option value="handoff">handoff</option>
                <option value="alert">alert</option>
                <option value="ack">ack</option>
              </select>
              <input class="c4" type="text" name="subject" placeholder="Subject (optional)" />
              <button class="btn btn-primary c2" type="submit">Send</button>
              <textarea class="c12" name="body" rows="2" placeholder="Write a message to an agent or 'all'..." required></textarea>
            </form>
          </section>
        </div>

        <!-- AUDIT LOG -->
        <div class="view" id="view-events">
          <section class="panel">
            <div class="panel-header">
              <h2 class="panel-title">Audit Log (events.jsonl)</h2>
              <span class="muted" style="font-size:12px;">Most recent 60 events</span>
            </div>
            <div class="table-wrap" id="events-table"></div>
          </section>
        </div>
      </div>
    </main>
  </div>

  <div class="snackbar" id="snackbar"></div>

  <script>
    const el = (tag, attrs = {}, ...children) => {
      const node = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else if (v !== false && v != null) node.setAttribute(k, String(v));
      }
      for (const c of children) {
        if (c == null) continue;
        node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      }
      return node;
    };

    const VIEW_META = {
      overview: ["Overview", "Live coordination state across agents, MCP clients, locks, and tasks"],
      agents: ["Agents", "Active, waiting, and stale agents reporting to the board"],
      mcp: ["MCP & Clients", "Connected MCP clients, recent tool calls, server metadata, and setup snippets"],
      locks: ["Resource Locks", "TTL-backed atomic locks protecting devices, checkouts, and shared paths"],
      tasks: ["Tasks", "Shared task queue with atomic claims and status tracking"],
      messages: ["Messages", "Direct and broadcast messages with per-agent read receipts"],
      events: ["Audit Log", "Append-only event stream mirrored to events.jsonl"],
      runs: ["Background runs", "Agents started by the board, working out of sight"],
      activity: ["Activity", "What each agent and tool reported"],
    };
    let agentsFilter = "active";
    let activityHours = 168;

    let currentView = "overview";
    let msgKindFilter = "all";
    let lastData = null;

    const snackEl = document.getElementById("snackbar");
    let snackTimer = null;
    function toast(msg) {
      snackEl.textContent = msg;
      snackEl.classList.add("show");
      clearTimeout(snackTimer);
      snackTimer = setTimeout(() => snackEl.classList.remove("show"), 3000);
    }

    function setTheme(theme) {
      document.documentElement.setAttribute("data-theme", theme);
      localStorage.setItem("agent-board-theme", theme);
    }
    const savedTheme = localStorage.getItem("agent-board-theme");
    if (savedTheme === "dark" || savedTheme === "light") setTheme(savedTheme);
    document.getElementById("theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      setTheme(next);
    });

    document.getElementById("nav-toggle").addEventListener("click", () => {
      document.body.classList.toggle("nav-collapsed");
    });

    function switchView(view) {
      if (!VIEW_META[view]) return;
      currentView = view;
      for (const b of document.querySelectorAll(".nav-item")) {
        b.classList.toggle("active", b.dataset.view === view);
      }
      for (const v of document.querySelectorAll(".view")) {
        v.classList.toggle("active", v.id === `view-${view}`);
      }
      document.getElementById("page-title").textContent = VIEW_META[view][0];
      if (lastData) renderAll(lastData);
    }
    for (const b of document.querySelectorAll(".nav-item")) {
      b.addEventListener("click", () => switchView(b.dataset.view));
    }
    for (const b of document.querySelectorAll("[data-goto]")) {
      b.addEventListener("click", () => switchView(b.dataset.goto));
    }
    function chooseChip(chosen, attribute) {
      for (const x of document.querySelectorAll(`[${attribute}]`)) {
        x.classList.toggle("active", x === chosen);
        x.setAttribute("aria-pressed", String(x === chosen));
      }
    }
    for (const c of document.querySelectorAll("[data-agents]")) {
      c.addEventListener("click", () => { agentsFilter = c.dataset.agents; chooseChip(c, "data-agents"); if (lastData) renderAll(lastData); });
    }
    for (const c of document.querySelectorAll("[data-hours]")) {
      c.addEventListener("click", () => { activityHours = Number(c.dataset.hours); chooseChip(c, "data-hours"); refresh(); });
    }
    document.getElementById("archive-inactive").addEventListener("click", async () => {
      if (!confirm("Archive every agent that has ended or gone quiet and holds no lock or task?")) return;
      const project = currentProject || (lastData && lastData.projectsResp.default_project);
      const res = await postAction("/api/agents/archive", { action: "inactive", project }, "Archived inactive agents");
      if (!res.ok) toast(res.error);
    });
    for (const c of document.querySelectorAll("#kind-chips .chip")) {
      c.addEventListener("click", () => {
        msgKindFilter = c.dataset.kind;
        for (const x of document.querySelectorAll("#kind-chips .chip")) {
          x.classList.toggle("active", x === c);
        }
        if (lastData) renderAll(lastData);
      });
    }
    for (const b of document.querySelectorAll("[data-copy]")) {
      b.addEventListener("click", async () => {
        const text = document.getElementById(b.dataset.copy).textContent;
        try {
          await navigator.clipboard.writeText(text);
          toast("Copied to clipboard");
        } catch {
          toast("Select and copy manually");
        }
      });
    }

    async function api(path, opts = {}) {
      const res = await fetch(path, {
        headers: { "Content-Type": "application/json" },
        ...opts,
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) location.reload(); // Back to the sign-in page.
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      return data;
    }

    const passwordDialog = document.getElementById("password-dialog");
    const passwordForm = document.getElementById("password-form");
    document.getElementById("set-password").addEventListener("click", () => {
      passwordForm.reset();
      passwordDialog.showModal();
    });
    document.getElementById("password-cancel").addEventListener("click", () => passwordDialog.close());
    passwordForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const password = document.getElementById("password-new").value.trim();
      if (password !== document.getElementById("password-again").value.trim()) {
        toast("The passwords differ");
        return;
      }
      try {
        await api("/password", { method: "POST", body: JSON.stringify({ password }) });
        passwordDialog.close();
        toast("Password saved");
      } catch (e) { toast(e.message); }
    });

    document.getElementById("sign-out").addEventListener("click", async () => {
      await api("/logout", { method: "POST", body: "{}" });
      location.reload();
    });

    const projectEl = document.getElementById("project-select");
    const filterEl = document.getElementById("agent-filter");
    const searchEl = document.getElementById("global-search");
    const showClosedEl = document.getElementById("show-closed");
    const autoRefreshEl = document.getElementById("auto-refresh");
    const autoMarkReadEl = document.getElementById("auto-mark-read");
    const readerAgentEl = document.getElementById("reader-agent");
    const ackInFlight = new Set();

    const savedReader = localStorage.getItem("agent-board-reader");
    if (savedReader) readerAgentEl.value = savedReader;
    const savedAutoMark = localStorage.getItem("agent-board-auto-mark");
    if (savedAutoMark === "0") autoMarkReadEl.checked = false;
    readerAgentEl.addEventListener("change", () => {
      const val = readerAgentEl.value.trim() || "human";
      readerAgentEl.value = val;
      localStorage.setItem("agent-board-reader", val);
      if (lastData) renderAll(lastData);
    });
    autoMarkReadEl.addEventListener("change", () => {
      localStorage.setItem("agent-board-auto-mark", autoMarkReadEl.checked ? "1" : "0");
    });

    function getReader() {
      return readerAgentEl.value.trim() || "human";
    }

    function isUnreadFor(m, reader) {
      return m.sender !== reader
        && (m.recipient === reader || m.recipient === "all")
        && !(m.read_by || []).includes(reader);
    }

    async function ackMessagesForReader(ids, quiet = false) {
      const reader = getReader();
      const todo = ids.filter(id => !ackInFlight.has(`${reader}:${id}`));
      if (!todo.length) return;
      for (const id of todo) ackInFlight.add(`${reader}:${id}`);
      try {
        const res = await api("/api/messages/ack", {
          method: "POST",
          body: JSON.stringify({
            project: currentProject || defaultProject,
            agent: reader,
            message_ids: todo,
          }),
        });
        if (!quiet && res.acked > 0) toast(`Marked ${res.acked} message(s) read as ${reader}`);
        if (res.acked > 0 && lastData) {
          for (const m of lastData.messages) {
            if (todo.includes(m.id) && !(m.read_by || []).includes(reader)) {
              m.read_by = [...(m.read_by || []), reader];
            }
          }
          renderAll(lastData);
        }
      } catch (e) {
        if (!quiet) toast(e.message);
      } finally {
        for (const id of todo) ackInFlight.delete(`${reader}:${id}`);
      }
    }

    let currentProject = localStorage.getItem("agent-board-project") || "";
    let defaultProject = "default";

    function effectiveWriteProject() {
      return currentProject && currentProject !== "all" ? currentProject : defaultProject;
    }

    function updateProjectOptions(projResp) {
      defaultProject = projResp.default_project || defaultProject;
      if (!currentProject) currentProject = defaultProject;
      const names = new Set(["all", ...projResp.projects.map(p => p.name)]);
      if (currentProject !== "all") names.add(currentProject);
      const sorted = [...names].filter(n => n !== "all").sort();
      const key = ["all", ...sorted].join("|");
      if (projectEl.dataset.key !== key) {
        projectEl.innerHTML = "";
        projectEl.appendChild(el("option", { value: "all", text: "All projects" }));
        for (const name of sorted) {
          projectEl.appendChild(el("option", { value: name, text: name }));
        }
        projectEl.appendChild(el("option", { value: "__new__", text: "+ New project..." }));
        projectEl.dataset.key = key;
      }
      projectEl.value = names.has(currentProject) ? currentProject : defaultProject;
    }

    function matchesSearch(...fields) {
      const q = searchEl.value.trim().toLowerCase();
      if (!q) return true;
      return fields.some(f => String(f || "").toLowerCase().includes(q));
    }

    function updateFilterOptions(agents) {
      const cur = filterEl.value;
      const tools = [...new Set(agents.map(a => a.tool).filter(Boolean))].sort();
      const names = [...new Set(agents.map(a => a.name))].sort();
      const options = [
        ["all", "All agents"],
        ...tools.map(t => [`tool:${t}`, `All ${t}`]),
        ...names.map(n => [n, n]),
      ];
      const existing = [...filterEl.options].map(o => o.value);
      if (JSON.stringify(existing) === JSON.stringify(options.map(o => o[0]))) return;
      filterEl.innerHTML = "";
      for (const [value, text] of options) filterEl.appendChild(el("option", { value, text }));
      if (options.some(o => o[0] === cur)) filterEl.value = cur;
    }

    // The agent names the filter stands for, or null for no filter.
    function filteredNames() {
      const f = filterEl.value;
      if (f === "all") return null;
      if (!f.startsWith("tool:")) return new Set([f]);
      const tool = f.slice(5);
      const agents = lastData ? lastData.status.agents : [];
      return new Set([tool, ...agents.filter(a => a.tool === tool).map(a => a.name)]);
    }

    function toolPill(a) {
      return a.tool && a.tool !== a.name ? el("span", { class: "pill", style: "margin-left:6px;", text: a.tool }) : null;
    }

    function buildTable(headers, rows, emptyText) {
      if (!rows.length) return el("div", { class: "empty", text: emptyText });
      const thead = el("thead", {}, el("tr", {}, ...headers.map(h => el("th", { text: h }))));
      const tbody = el("tbody", {}, ...rows);
      return el("table", {}, thead, tbody);
    }

    function mountTable(id, headers, rows, emptyText) {
      const root = document.getElementById(id);
      root.innerHTML = "";
      root.appendChild(buildTable(headers, rows, emptyText));
    }

    function shortTime(iso) {
      return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    }

    // "limited until 17:19" says more than "limited", and stays true when the heartbeat goes stale.
    function agentState(a) {
      if (a.status === "limited") {
        return a.limit_resets_iso ? `limited until ${shortTime(a.limit_resets_iso)}` : "limited";
      }
      const used = a.limit_used_percent >= 70 ? ` · ${Math.round(a.limit_used_percent)}% of limit` : "";
      return (a.stale && a.status !== "ended" ? `${a.status} (stale)` : a.status) + used;
    }

    function agentStateClass(a) {
      if (a.status === "limited") return "err";
      if (a.status === "ended") return "";
      if (a.stale || a.limit_used_percent >= 85) return "warn";
      return a.status === "active" ? "ok" : "";
    }

    // Who can take the next task: running agents, the one with the most allowance left first.
    function renderUsage(agents) {
      const names = filteredNames();
      const rows = agents
        .filter(a => a.status !== "ended" && (!names || names.has(a.name)) && matchesSearch(a.project, a.name, a.tool, a.status))
        .map(a => {
          const reset = a.limit_resets_iso && new Date(a.limit_resets_iso) <= new Date();
          const limited = a.status === "limited" && !reset;
          const used = limited ? 100 : (reset ? 0 : a.limit_used_percent);
          const known = used !== null && used !== undefined;
          return { a, reset, limited, used, known, rank: known ? used + (limited ? 1 : 0) : 200 };
        })
        .sort((x, y) => x.rank - y.rank || x.a.name.localeCompare(y.a.name))
        .map(({ a, reset, limited, used, known }) => {
          const color = used >= 85 ? "var(--err)" : (used >= 70 ? "var(--warn)" : "var(--ok)");
          const label = limited ? "limit reached" : (reset ? "has reset" : (known ? `${Math.round(used)}% used` : "not reported"));
          return el("tr", {},
            el("td", {}, el("strong", { text: a.name }), toolPill(a),
              currentProject === "all" ? el("span", { class: "pill primary", style: "margin-left:6px;", text: a.project }) : null),
            el("td", {},
              el("div", { class: known ? "mono" : "muted", text: label }),
              known ? el("div", { class: "ttl-bar", style: "width:160px;" },
                el("div", { class: "ttl-fill", style: `width:${Math.min(100, used)}%; background:${color};` })) : null),
            el("td", { class: "mono muted", text: a.limit_resets_iso && !reset ? shortTime(a.limit_resets_iso) : "—" }),
          );
        });
      mountTable("ov-usage", ["Agent", "Allowance", "Resets"], rows, "No running agents.");
    }

    function renderAgents(agents, targetId, compact = false) {
      const names = filteredNames();
      const showProj = currentProject === "all";
      const list = agents.filter(a =>
        (!names || names.has(a.name)) && matchesSearch(a.project, a.name, a.tool, a.status, a.branch, a.worktree, a.summary)
      );
      if (compact) {
        const rows = list.map(a => {
          const dotCls = agentStateClass(a);
          return el("tr", {},
            el("td", {}, el("span", { class: "pill" }, el("span", { class: `dot ${dotCls}` }), a.name),
              toolPill(a),
              showProj ? el("span", { class: "pill primary", style: "margin-left:6px;", text: a.project }) : null),
            el("td", { class: "muted", text: agentState(a) }),
            el("td", { class: "mono truncate", text: a.branch || "—" }),
            el("td", { class: "mono muted", text: `${a.age_minutes}m ago` }),
          );
        });
        mountTable(targetId, ["Agent", "Status", "Branch", "Last seen"], rows, "No agents registered yet.");
        return;
      }
      const rows = list.map(a => {
        return el("tr", {},
          el("td", {}, el("strong", { text: a.name }), toolPill(a)),
          el("td", {}, el("span", { class: "pill primary", text: a.project })),
          el("td", {}, el("span", { class: `pill ${agentStateClass(a)}`, text: agentState(a) })),
          el("td", { class: "mono", text: a.branch || "—" }),
          el("td", { class: "mono muted truncate", title: a.worktree || "", text: a.worktree || "—" }),
          el("td", {}, a.summary || "—",
            a.next_steps ? el("div", { class: "muted", text: `Next: ${a.next_steps}` }) : null),
          el("td", {}, a.unread_messages > 0
            ? el("span", { class: "pill err", text: `${a.unread_messages} unread` })
            : el("span", { class: "muted", text: "0" })),
          el("td", { class: "mono muted", text: `${a.age_minutes}m ago` }),
          el("td", {}, archiveButton(a)),
        );
      });
      mountTable(
        targetId,
        ["Agent", "Project", "Status", "Branch", "Worktree", "Summary", "Unread", "Last seen", ""],
        rows,
        "No agents match the current filter."
      );
    }

    function renderMcp(mcp) {
      const origin = window.location.origin;
      const srv = mcp.server;
      document.getElementById("sign-out").hidden = !srv.auth;
      document.getElementById("set-password").hidden = !srv.auth;
      const authHeaders = srv.auth ? { headers: { Authorization: "Bearer <your token>" } } : {};
      document.getElementById("http-snippet").textContent = JSON.stringify({
        url: `${origin}/mcp`,
        transport: "http (JSON-RPC 2.0 POST)",
        ...authHeaders,
        server: `${srv.name} v${srv.version}`,
        protocols: srv.supported_protocols,
      }, null, 2);
      document.getElementById("stdio-snippet").textContent = JSON.stringify({
        mcpServers: {
          "agent-board": {
            command: "python3",
            args: [srv.stdio_script],
            env: { AGENT_BOARD_URL: origin },
          },
        },
      }, null, 2);

      const kv = document.getElementById("mcp-server-kv");
      kv.innerHTML = "";
      for (const [k, v] of [
        ["Server Name", `${srv.name} (${srv.version})`],
        ["HTTP Endpoint", `${origin}/mcp`],
        ["Supported Protocols", srv.supported_protocols.join(", ")],
        ["Tools Exposed", `${srv.tools.length} tools`],
        ["Data Directory", srv.board_dir],
        ["Buffered Calls", `${mcp.buffered_calls} / 200`],
      ]) {
        kv.appendChild(el("div", {}, el("div", { class: "kv-label", text: k }), el("div", { class: "kv-value", text: v })));
      }

      const clients = mcp.clients.filter(c =>
        matchesSearch(c.name, c.transport, c.agent_hint, c.last_tool, c.protocol_version)
      );
      const clientRows = clients.map(c => el("tr", {},
        el("td", {}, el("strong", { text: c.name }), c.version ? el("span", { class: "muted mono", text: ` v${c.version}` }) : null),
        el("td", {}, el("span", { class: `pill ${c.transport === "stdio" ? "primary" : "ok"}`, text: c.transport })),
        el("td", { class: "mono muted", text: c.protocol_version || "—" }),
        el("td", { class: "mono", text: c.agent_hint || "—" }),
        el("td", { class: "mono", text: c.last_tool || c.last_method || "—" }),
        el("td", { class: "mono", text: `${c.call_count}` }),
        el("td", {}, c.error_count > 0 ? el("span", { class: "pill err", text: `${c.error_count}` }) : el("span", { class: "muted mono", text: "0" })),
        el("td", { class: "mono muted", text: `${c.age_minutes}m ago` }),
      ));
      mountTable(
        "mcp-clients-table",
        ["Client", "Transport", "Protocol", "Agent hint", "Last op", "Calls", "Errors", "Last seen"],
        clientRows,
        "No MCP clients have connected yet. Use the HTTP or stdio snippet below to connect one."
      );

      // Compact overview table
      const ovRows = clients.slice(0, 5).map(c => el("tr", {},
        el("td", {}, el("strong", { text: c.name })),
        el("td", {}, el("span", { class: `pill ${c.transport === "stdio" ? "primary" : "ok"}`, text: c.transport })),
        el("td", { class: "mono", text: c.last_tool || c.last_method || "—" }),
        el("td", { class: "mono muted", text: `${c.call_count} calls` }),
      ));
      mountTable("ov-mcp", ["Client", "Transport", "Last op", "Activity"], ovRows, "No MCP clients connected yet.");

      const calls = mcp.recent_calls.filter(c =>
        matchesSearch(c.client_key, c.method, c.tool_name, c.agent_hint, c.status)
      );
      const callRows = calls.map(c => el("tr", {},
        el("td", { class: "mono muted", text: c.created_iso }),
        el("td", { class: "mono", text: c.client_key }),
        el("td", { class: "mono", text: c.tool_name || c.method }),
        el("td", { class: "mono", text: c.agent_hint || "—" }),
        el("td", { class: "mono muted", text: `${c.duration_ms} ms` }),
        el("td", {}, el("span", { class: `pill ${c.status === "ok" ? "ok" : "err"}`, text: c.status })),
      ));
      mountTable("mcp-calls-table", ["Timestamp", "Client", "Method / Tool", "Agent", "Latency", "Status"], callRows, "No MCP calls recorded yet.");

      document.getElementById("mcp-tools-count").textContent = `${srv.tools.length} tools`;
      const toolRows = srv.tools
        .filter(t => matchesSearch(t.name, t.description))
        .map(t => {
          const req = (t.inputSchema && t.inputSchema.required) ? t.inputSchema.required.join(", ") : "—";
          return el("tr", {},
            el("td", { class: "mono", text: t.name }),
            el("td", { class: "mono muted", text: req }),
            el("td", { text: t.description }),
          );
        });
      mountTable("mcp-tools-table", ["Tool", "Required args", "Description"], toolRows, "No matching tools.");
    }

    function renderLocks(locks, targetId, withActions = true) {
      const names = filteredNames();
      const list = locks.filter(l =>
        (!names || names.has(l.owner)) && matchesSearch(l.resource, l.owner, l.reason)
      );
      const rows = list.map(l => {
        const pct = Math.max(4, Math.min(100, (l.remaining_minutes / 120) * 100));
        const cells = [
          el("td", { class: "mono", text: l.resource }),
          el("td", {}, el("span", { class: "pill primary", text: l.owner }),
            l.project !== currentProject ? el("span", { class: "pill", style: "margin-left:6px;", text: l.project }) : null),
          el("td", {}, l.reason || "—",
            l.queue.length ? el("div", { class: "mono muted", text: `Waiting: ${l.queue.join(", ")}` }) : null),
          el("td", {},
            el("div", { class: "mono muted", text: `${l.remaining_minutes}m left` }),
            el("div", { class: "ttl-bar" }, el("div", { class: "ttl-fill", style: `width:${pct}%` })),
          ),
        ];
        if (withActions) {
          cells.push(el("td", { class: "mono muted", text: l.expires_iso }));
          cells.push(el("td", {}, el("button", {
            class: "btn btn-text danger",
            type: "button",
            text: "Release",
            onclick: async () => {
              try {
                await api("/api/locks/release", {
                  method: "POST",
                  body: JSON.stringify({ agent: "human", project: l.project, resource: l.resource, force: true }),
                });
                toast(`Released ${l.resource} (${l.project})`);
                refresh();
              } catch (e) { toast(e.message); }
            },
          })));
        }
        return el("tr", {}, ...cells);
      });
      const headers = withActions
        ? ["Resource", "Owner", "Reason", "Remaining", "Expires", "Action"]
        : ["Resource", "Owner", "Reason", "Remaining"];
      mountTable(targetId, headers, rows, "No active resource locks.");
    }

    function renderTasks(tasks) {
      const names = filteredNames();
      // A task for a tool is also one for each of its agents.
      const picked = lastData && lastData.status.agents.find(a => a.name === filterEl.value);
      const list = tasks.filter(t =>
        (!names || names.has(t.claimed_by) || names.has(t.assigned_to) || names.has(t.created_by)
          || (picked && t.assigned_to === picked.tool))
        && matchesSearch(t.id, t.name, t.title, t.details, t.status, t.kind, t.branch, t.claimed_by, t.assigned_to, t.files.join(" "))
      );
      const rows = list.map(t => {
        const cls = t.status === "done" ? "ok" : (t.status === "blocked" ? "err" : (t.status === "claimed" ? "warn" : ""));
        const owner = t.claimed_by || t.assigned_to || "unassigned";
        const actions = [];
        if (t.status === "open" && !t.waiting_on.length) {
          actions.push(el("button", {
            class: "btn btn-text", type: "button", text: "Claim",
            onclick: async () => {
              try {
                await api(`/api/tasks/${t.id}/claim`, { method: "POST", body: JSON.stringify({ agent: "human" }) });
                toast(`Claimed ${t.name}`); refresh();
              } catch (e) { toast(e.message); }
            },
          }));
        }
        if (t.status !== "done" && t.status !== "cancelled") {
          actions.push(el("button", {
            class: "btn btn-text", type: "button", text: "Done",
            onclick: async () => {
              try {
                await api(`/api/tasks/${t.id}/update`, { method: "POST", body: JSON.stringify({ agent: "human", status: "done" }) });
                toast(`Marked ${t.name} done`); refresh();
              } catch (e) { toast(e.message); }
            },
          }));
        } else {
          actions.push(el("button", {
            class: "btn btn-text", type: "button", text: "Reopen",
            onclick: async () => {
              try {
                await api(`/api/tasks/${t.id}/update`, { method: "POST", body: JSON.stringify({ agent: "human", status: "open" }) });
                toast(`Reopened ${t.name}`); refresh();
              } catch (e) { toast(e.message); }
            },
          }));
        }
        return el("tr", {},
          el("td", { class: "mono", title: `#${t.id}`, text: t.name }),
          el("td", {},
            currentProject === "all" ? el("span", { class: "pill primary", style: "margin-right:6px;", text: t.project }) : null,
            t.kind === "handoff" ? el("span", { class: "pill warn", style: "margin-right:6px;", text: `handoff from ${t.handoff_from}` }) : null,
            el("strong", { text: t.title }),
            t.branch ? el("div", { class: "mono muted", text: `Branch: ${t.branch}` }) : null,
            t.worktree ? el("div", { class: "mono muted", text: `Folder: ${t.worktree}` }) : null,
            t.locks.length ? el("div", { class: "mono muted", text: `Locks: ${t.locks.map(l => l.resource).join(", ")}` }) : null,
            t.details ? el("div", { class: "muted", text: t.details }) : null,
            t.files.length ? el("div", { class: "mono muted", text: t.files.join(", ") }) : null,
            t.waiting_on.length ? el("div", { class: "mono muted", text: `Waiting on: ${t.waiting_on.join(", ")}` }) : null),
          el("td", {}, el("span", { class: `pill ${cls}`, text: t.status })),
          el("td", { class: "mono", text: owner }),
          el("td", { class: "muted" }, t.result || "—",
            t.proof || t.status === "done" ? el("div", {}, el("span", {
              class: `pill ${{ passed: "ok", failed: "err" }[t.proof_status] || "warn"}`,
              text: t.proof_status === "unverified" ? "unverified" : `tests ${t.proof_status}`,
              title: t.proof ? `Reported by ${t.proof.by}, not checked by the board` : "No commit or test result given",
            })) : null,
            t.proof && t.proof.test_command ? el("div", { class: "mono", text: `${t.proof.test_command} → ${t.proof.exit_code}` }) : null,
            t.proof && t.proof.commit ? el("div", { class: "mono", text: t.proof.commit.slice(0, 12) }) : null),
          el("td", { class: "mono muted", text: t.updated_iso }),
          el("td", {}, el("div", { class: "chip-row" }, ...actions)),
        );
      });
      mountTable("tasks-table", ["Name", "Task", "Status", "Owner", "Result", "Updated", "Actions"], rows, "No tasks match the current filter.");
    }

    function renderMessages(messages, targetId, compact = false) {
      const root = document.getElementById(targetId);
      root.innerHTML = "";
      const reader = getReader();
      // One agent is filtered by the server; a whole tool is filtered here.
      const group = filterEl.value.startsWith("tool:") ? filteredNames() : null;
      const list = messages.filter(m =>
        (!group || m.recipient === "all" || group.has(m.sender) || group.has(m.recipient))
        && (compact || msgKindFilter === "all" || m.kind === msgKindFilter)
        && matchesSearch(m.sender, m.recipient, m.kind, m.subject, m.body)
      );
      const shown = compact ? list.slice(0, 5) : list;
      if (!shown.length) {
        root.appendChild(el("div", { class: "empty", text: "No messages yet." }));
        return;
      }
      const autoAckIds = [];
      for (const m of shown) {
        const cls = m.kind === "alert" ? "err" : (m.kind === "handoff" ? "warn" : (m.kind === "ack" ? "ok" : "primary"));
        const unreadForReader = isUnreadFor(m, reader);
        if (!compact && currentView === "messages" && autoMarkReadEl.checked && unreadForReader) {
          autoAckIds.push(m.id);
        }
        const readText = m.read_by.length ? `read by ${m.read_by.join(", ")}` : "unread";
        root.appendChild(
          el("div", { class: "msg-item" },
            el("div", { class: "msg-head" },
              el("div", { class: "chip-row" },
                currentProject === "all" ? el("span", { class: "pill", text: m.project }) : null,
                el("strong", { text: `${m.sender} → ${m.recipient}` }),
                el("span", { class: `pill ${cls}`, text: m.kind }),
                m.subject ? el("span", { text: m.subject }) : null,
                unreadForReader ? el("span", { class: "pill warn", text: "new" }) : null,
              ),
              el("div", { class: "chip-row" },
                el("span", { class: "mono muted", text: `#${m.id} · ${m.created_iso} · ${readText}` }),
                unreadForReader ? el("button", {
                  class: "btn btn-text",
                  type: "button",
                  text: "Mark read",
                  onclick: () => ackMessagesForReader([m.id], false),
                }) : null,
              ),
            ),
            el("div", { class: "msg-body", text: m.body }),
          )
        );
      }
      if (autoAckIds.length) {
        ackMessagesForReader(autoAckIds, true);
      }
    }

    function renderEvents(events) {
      const list = [...events].reverse().filter(ev =>
        matchesSearch(ev.type, ev.actor, JSON.stringify(ev.data))
      );
      const rows = list.map(ev => el("tr", {},
        el("td", { class: "mono muted", text: ev.ts }),
        el("td", {}, el("span", { class: "pill primary", text: ev.project || defaultProject })),
        el("td", {}, el("span", { class: "pill", text: ev.type })),
        el("td", { class: "mono", text: ev.actor }),
        el("td", { class: "mono", text: JSON.stringify(ev.data) }),
      ));
      mountTable("events-table", ["Timestamp", "Project", "Event", "Actor", "Payload"], rows, "No events recorded yet.");
    }

    function duration(seconds) {
      if (seconds < 60) return `${seconds}s`;
      const minutes = Math.floor(seconds / 60);
      return minutes < 60 ? `${minutes}m ${seconds % 60}s` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
    }

    async function postAction(path, body, done) {
      const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) return { ok: false, status: res.status, error: data.error || res.statusText };
      if (done) toast(done);
      refresh();
      return { ok: true };
    }

    function stopButton(run) {
      return el("button", {
        class: "btn btn-text", type: "button", "aria-label": `Stop run ${run.id}: ${run.title || run.task}`,
        disabled: run.stop_requested ? "disabled" : null, text: run.stop_requested ? "Stopping…" : "Stop",
        onclick: async () => {
          if (!confirm(`Stop the background ${run.tool} working on '${run.title || run.task}'?`)) return;
          const res = await postAction("/api/runs/stop", { run_id: run.id }, "Stop requested");
          if (!res.ok) toast(res.error);
        },
      });
    }

    const RUN_STATES = {
      running: ["", ""], succeeded: ["ok", "✓ "], failed: ["err", "✕ "], stopped: ["warn", "■ "], lost: ["warn", "? "],
    };

    function renderRuns(runs) {
      const running = runs.filter(r => r.status === "running");
      document.getElementById("nav-runs").textContent = running.length;

      const banner = document.getElementById("run-banner");
      banner.hidden = !running.length;
      banner.replaceChildren(...running.map(r => el("div", { class: "run-banner-row" },
        el("span", { class: "spinner", "aria-hidden": "true" }),
        el("div", { class: "run-banner-text" },
          el("strong", { text: `${r.tool} is working in the background` }),
          el("div", { class: "muted", text: `${r.title || r.task} · ${r.project} · ${duration(r.seconds)}` })),
        el("button", { class: "btn btn-text", type: "button", text: "View", onclick: () => switchView("runs") }),
        stopButton(r))));
      const announce = running.length ? `${running.length} background run${running.length > 1 ? "s" : ""} in progress` : "No background work";
      const node = document.getElementById("run-announce");
      if (node.textContent !== announce) node.textContent = announce;

      const rows = runs.map(r => {
        const [cls, icon] = RUN_STATES[r.status] || ["", ""];
        return el("tr", {},
          el("td", {}, el("span", { class: `pill ${cls}` },
            r.status === "running" ? el("span", { class: "spinner", "aria-hidden": "true", style: "margin-right:6px;" }) : null,
            `${icon}${r.status}`)),
          el("td", {}, el("strong", { text: r.title || r.task || "—" }), el("div", { class: "mono muted", text: r.task })),
          el("td", {}, el("span", { class: "pill", text: r.tool })),
          el("td", {}, el("span", { class: "pill primary", text: r.project })),
          el("td", { class: "mono muted", text: shortTime(r.started_iso) }),
          el("td", { class: "mono", text: duration(r.seconds) }),
          el("td", { class: "mono muted", text: r.exit_code == null ? "—" : String(r.exit_code) }),
          el("td", { class: "mono muted truncate", title: r.log, text: r.log || "—" }),
          el("td", {}, r.status === "running" ? stopButton(r) : null));
      });
      mountTable("runs-table", ["Status", "Task", "Tool", "Project", "Started", "Duration", "Exit", "Log", ""], rows,
        "No background runs yet. 'board.py wake' starts one.");
    }

    function barCell(value, max) {
      const width = max ? Math.round((value / max) * 100) : 0;
      return el("div", { class: "bar-cell" },
        el("span", { class: "bar-track", "aria-hidden": "true" }, el("span", { class: "bar-fill", style: `width:${width}%;` })),
        el("span", { class: "bar-value", text: String(value) }));
    }

    function renderActivity(activity) {
      const number = v => el("td", { class: "mono", text: String(v) });
      const maxTool = Math.max(0, ...activity.tools.map(t => t.done));
      mountTable("activity-tools",
        ["Tool", "Tasks done", "Blocked", "Created", "Tests passed", "Tests failed", "Messages", "Background runs", "Run time", "Agents"],
        activity.tools.map(t => el("tr", {},
          el("td", {}, el("strong", { text: t.tool })), el("td", {}, barCell(t.done, maxTool)),
          number(t.blocked), number(t.created), number(t.tests_passed), number(t.tests_failed), number(t.messages),
          number(t.runs), number(duration(t.run_seconds)), number(t.agents))),
        "Nothing reported in this time range.");
      const maxAgent = Math.max(0, ...activity.agents.map(a => a.done));
      mountTable("activity-agents",
        ["Agent", "Tool", "Tasks done", "Blocked", "Created", "Tests passed", "Tests failed", "Messages", "Limit used"],
        activity.agents.map(a => el("tr", {},
          el("td", {}, el("strong", { text: a.agent }), a.archived ? el("span", { class: "pill", style: "margin-left:6px;", text: "archived" }) : null),
          el("td", {}, a.tool), el("td", {}, barCell(a.done, maxAgent)),
          number(a.blocked), number(a.created), number(a.tests_passed), number(a.tests_failed), number(a.messages),
          number(a.limit_used_percent == null ? "—" : `${Math.round(a.limit_used_percent)}%`))),
        "Nothing reported in this time range.");
    }

    async function archiveAgent(a) {
      const body = { action: "archive", agent: a.name, project: a.project };
      let res = await postAction("/api/agents/archive", body, `Archived ${a.name}`);
      if (!res.ok && res.status === 409 && confirm(`${res.error}\n\nRelease its locks, reopen its tasks and archive it?`)) {
        res = await postAction("/api/agents/archive", { ...body, force: true }, `Archived ${a.name}`);
      } else if (!res.ok && res.status !== 409) {
        toast(res.error);
      }
    }

    function archiveButton(a) {
      const archive = !a.archived;
      return el("button", {
        class: "btn btn-text", type: "button", text: archive ? "Archive" : "Unarchive",
        "aria-label": `${archive ? "Archive" : "Unarchive"} ${a.name}`,
        onclick: async () => {
          if (archive) return archiveAgent(a);
          const res = await postAction("/api/agents/archive", { action: "unarchive", agent: a.name, project: a.project }, `Unarchived ${a.name}`);
          if (!res.ok) toast(res.error);
        },
      });
    }

    function renderAll(data) {
      lastData = data;
      const { projectsResp, messages, events, mcp, runs, activity } = data;
      const everyone = data.status.agents;
      const status = { ...data.status, agents: everyone.filter(a => !a.archived) };
      document.getElementById("archived-count").textContent = data.status.archived_count;
      renderRuns(runs);
      renderActivity(activity);
      updateProjectOptions(projectsResp);
      updateFilterOptions(status.agents);
      const activeAgents = status.agents.filter(a => !a.stale && a.status !== "ended").length;
      const openTasks = status.tasks.filter(t => t.status !== "done" && t.status !== "cancelled").length;

      const scopeLabel = currentProject === "all" ? "all projects" : `project: ${currentProject}`;
      document.getElementById("page-subtitle").textContent = `${VIEW_META[currentView][1]} · ${scopeLabel} · updated ${status.generated_at}`;
      document.getElementById("conn-dot").className = "dot ok";

      document.getElementById("nav-agents").textContent = status.agents.length;
      document.getElementById("nav-mcp").textContent = mcp.clients.length;
      document.getElementById("nav-locks").textContent = status.locks.length;
      document.getElementById("nav-tasks").textContent = openTasks;
      document.getElementById("nav-messages").textContent = messages.length;

      document.getElementById("kpi-agents").textContent = activeAgents;
      document.getElementById("kpi-agents-sub").textContent = `${status.agents.length} registered`;
      document.getElementById("kpi-mcp").textContent = mcp.clients.length;
      document.getElementById("kpi-mcp-sub").textContent = `${mcp.buffered_calls} recent calls`;
      document.getElementById("kpi-locks").textContent = status.locks.length;
      document.getElementById("kpi-tasks").textContent = openTasks;
      document.getElementById("kpi-tasks-sub").textContent = `${status.tasks.length} shown`;

      renderUsage(status.agents);
      renderAgents(status.agents, "ov-agents", true);
      renderAgents(agentsFilter === "archived" ? everyone.filter(a => a.archived) : status.agents, "agents-table", false);
      renderMcp(mcp);
      renderLocks(status.locks, "ov-locks", false);
      renderLocks(status.locks, "locks-table", true);
      renderTasks(status.tasks);
      renderMessages(messages, "ov-messages", true);
      renderMessages(messages, "messages-feed", false);
      renderEvents(events);
    }

    async function refresh() {
      try {
        const f = filterEl.value;
        const closed = showClosedEl.checked ? "1" : "0";
        const projectsResp = await api("/api/projects");
        updateProjectOptions(projectsResp);
        const p = encodeURIComponent(currentProject || projectsResp.default_project);
        const [status, messages, events, mcp, runs, activity] = await Promise.all([
          api(`/api/status?project=${p}&all_tasks=${closed}&archived=1`),
          api(`/api/messages?project=${p}&agent=${encodeURIComponent(f.startsWith("tool:") ? "all" : f)}&limit=100`),
          api(`/api/events?project=${p}&limit=60`),
          api(`/api/mcp?project=${p}&limit=50`),
          api(`/api/runs?project=${p}&limit=100`),
          api(`/api/activity?project=${p}&hours=${activityHours}`),
        ]);
        lastData = { projectsResp, status, messages, events, mcp, runs, activity };
        renderAll(lastData);
      } catch (e) {
        document.getElementById("conn-dot").className = "dot err";
        document.getElementById("page-subtitle").textContent = `Connection error: ${e.message}`;
      }
    }

    projectEl.addEventListener("change", () => {
      if (projectEl.value === "__new__") {
        const name = (prompt("New project name (letters, digits, . _ : / @ + -):") || "").trim();
        if (name) {
          currentProject = name;
          localStorage.setItem("agent-board-project", currentProject);
          toast(`Switched to project '${name}'`);
        }
        refresh();
        return;
      }
      currentProject = projectEl.value;
      localStorage.setItem("agent-board-project", currentProject);
      refresh();
    });
    document.getElementById("mark-all-read-btn").addEventListener("click", () => {
      if (!lastData) return;
      const reader = getReader();
      const ids = lastData.messages.filter(m => isUnreadFor(m, reader)).map(m => m.id);
      if (!ids.length) { toast("No unread messages"); return; }
      ackMessagesForReader(ids, false);
    });
    document.getElementById("refresh-btn").addEventListener("click", refresh);
    filterEl.addEventListener("change", refresh);
    showClosedEl.addEventListener("change", refresh);
    searchEl.addEventListener("input", () => { if (lastData) renderAll(lastData); });

    document.getElementById("lock-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        await api("/api/locks", {
          method: "POST",
          body: JSON.stringify({
            project: effectiveWriteProject(),
            agent: fd.get("agent"),
            resource: fd.get("resource"),
            reason: fd.get("reason") || "",
            ttl_minutes: Number(fd.get("ttl_minutes") || 120),
          }),
        });
        e.target.resource.value = "";
        e.target.reason.value = "";
        toast("Lock acquired");
        refresh();
      } catch (err) { toast(err.message); }
    });

    document.getElementById("task-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const files = String(fd.get("files") || "").split(",").map(s => s.trim()).filter(Boolean);
      try {
        await api("/api/tasks", {
          method: "POST",
          body: JSON.stringify({
            project: effectiveWriteProject(),
            creator: fd.get("creator"),
            assigned_to: fd.get("assigned_to") || null,
            title: fd.get("title"),
            details: fd.get("details") || "",
            files,
          }),
        });
        e.target.title.value = "";
        e.target.files.value = "";
        e.target.details.value = "";
        toast("Task added");
        refresh();
      } catch (err) { toast(err.message); }
    });

    document.getElementById("msg-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        await api("/api/messages", {
          method: "POST",
          body: JSON.stringify({
            project: effectiveWriteProject(),
            sender: fd.get("sender"),
            recipient: fd.get("recipient"),
            kind: fd.get("kind"),
            subject: fd.get("subject"),
            body: fd.get("body"),
          }),
        });
        e.target.body.value = "";
        e.target.subject.value = "";
        toast("Message sent");
        refresh();
      } catch (err) { toast(err.message); }
    });

    refresh();
    setInterval(() => {
      if (autoRefreshEl.checked) refresh();
    }, 3000);
  </script>
</body>
</html>
"""


def _hostname(authority: str) -> str:
    try:
        return urllib.parse.urlsplit(f"//{authority}").hostname or ""
    except ValueError:
        return ""


def _allowed_host(entry: str) -> str:
    """Host name of an AGENT_BOARD_ALLOWED_HOSTS entry, without any port."""
    entry = entry.strip().lower()
    if entry.count(":") > 1 and not entry.startswith("["):
        return entry  # bare IPv6 address
    return _hostname(entry)


LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Agent Board — Sign in</title>
  <style>
    :root { color-scheme: light dark; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; font: 14px system-ui, sans-serif; }
    form { width: min(340px, 90vw); display: grid; gap: 12px; }
    h1 { font-size: 20px; margin: 0; }
    input, button { font: inherit; padding: 10px 12px; border-radius: 6px; border: 1px solid #8886; }
    button { background: #1a73e8; border-color: #1a73e8; color: #fff; cursor: pointer; }
    p { margin: 0; opacity: .7; }
    #error { color: #d93025; opacity: 1; min-height: 1.2em; }
  </style>
</head>
<body>
  <form id="login">
    <h1>Agent Board</h1>
    <p>Enter your password, or the access token (AGENT_BOARD_TOKEN or ~/.agent-board/token).</p>
    <input id="token" type="password" autocomplete="current-password" aria-label="Password or access token" required autofocus>
    <button type="submit">Sign in</button>
    <p id="error" role="alert"></p>
  </form>
  <script>
    document.getElementById("login").addEventListener("submit", async (event) => {
      event.preventDefault();
      const res = await fetch("/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: document.getElementById("token").value.trim() }),
      });
      if (res.ok) location.reload();
      else document.getElementById("error").textContent = (await res.json().catch(() => ({}))).error || "Sign-in failed.";
    });
  </script>
</body>
</html>
"""


def _password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)


def make_handler(store: BoardStore, token: str = ""):
    if token and len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"The access token needs at least {MIN_TOKEN_LENGTH} characters.")
    secret = token.encode("utf-8")
    # The console password is optional and only signs in the browser; agents use the token.
    password_file = store.board_dir / "console_password"
    failed_logins: list[float] = []

    def stored_password() -> str:
        try:
            return password_file.read_text(encoding="ascii").strip()
        except OSError:
            return ""

    def session_value() -> str:
        # Proves knowledge of the token without containing it; a new password ends old sessions.
        return hmac.new(secret, b"console" + stored_password().encode("ascii"), hashlib.sha256).hexdigest()

    def set_password(password: str) -> None:
        salt = secrets.token_bytes(16)
        fd = os.open(password_file, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(f"{salt.hex()}:{_password_hash(password, salt).hex()}\n")

    def login_status(given: str) -> HTTPStatus:
        if hmac.compare_digest(given.encode("utf-8"), secret):
            return HTTPStatus.OK  # The token works even while passwords are locked out.
        stored = stored_password()
        if not stored:
            return HTTPStatus.UNAUTHORIZED
        now = time.monotonic()
        failed_logins[:] = [t for t in failed_logins if now - t < FAILED_LOGIN_SECONDS]
        if len(failed_logins) >= MAX_FAILED_LOGINS:
            return HTTPStatus.TOO_MANY_REQUESTS
        salt, _, digest = stored.partition(":")
        if hmac.compare_digest(_password_hash(given, bytes.fromhex(salt)).hex(), digest):
            return HTTPStatus.OK
        failed_logins.append(now)
        return HTTPStatus.UNAUTHORIZED

    extra = os.environ.get("AGENT_BOARD_ALLOWED_HOSTS", "")
    allowed_hosts = LOOPBACK_HOSTS | {name for name in map(_allowed_host, extra.split(",")) if name}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[board] {self.address_string()} {fmt % args}\n")

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _reject_untrusted(self) -> bool:
            """Block DNS rebinding and cross-site requests. True if a response was sent."""
            host = self.headers.get("Host", "").strip().lower()
            origin = self.headers.get("Origin")
            # Set by the browser, and pages can't forge it. Something in the browser may still
            # rewrite Origin (dropping the port, say) on the console's own requests.
            same_origin = self.headers.get("Sec-Fetch-Site") == "same-origin"
            if _hostname(host) not in allowed_hosts:
                code, error = HTTPStatus.FORBIDDEN, "Host not allowed."
            elif origin is not None and origin.strip().lower() != f"http://{host}" and not same_origin:
                code, error = HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed."
            elif self.command == "POST" and self.headers.get_content_type() != "application/json":
                code, error = HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json."
            else:
                return False
            self.log_message(
                "refused: %s host=%r origin=%r fetch-site=%r agent=%r", error, host[:120],
                origin and origin[:120], self.headers.get("Sec-Fetch-Site"), self.headers.get("User-Agent", "")[:160],
            )
            self._drain()
            self._send_json(code, {"error": error})
            return True

        def _drain(self) -> None:
            """Read the body so the client receives the response instead of a connection reset."""
            length = self.headers.get("Content-Length", "")
            if length.isdigit() and int(length) <= MAX_BODY_BYTES:
                self.rfile.read(int(length))

        def _authorized(self) -> bool:
            if not token:
                return True
            scheme, _, value = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() == "bearer" and hmac.compare_digest(value.strip().encode("utf-8"), secret):
                return True
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == SESSION_COOKIE and hmac.compare_digest(value.encode("utf-8"), session_value().encode("ascii")):
                    return True
            return False

        def _unauthorized(self) -> None:
            self._drain()
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Missing or wrong access token."})

        def _set_session(self, value: str, max_age: int) -> None:
            raw = b'{"ok": true}'
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Set-Cookie", f"{SESSION_COOKIE}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict"
            )
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Any:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise ValidationError("Missing Content-Length header.")
            length = int(raw_len)
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValidationError(f"Request body exceeds {MAX_BODY_BYTES} bytes.")
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8"))

        def _handle_board_error(self, exc: Exception) -> None:
            if isinstance(exc, ConflictError):
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            elif isinstance(exc, NotFoundError):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            elif isinstance(exc, (ValidationError, KeyError, ValueError, TypeError, json.JSONDecodeError)):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            else:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            if self._reject_untrusted():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if parsed.path in ("/", "/index.html"):
                    raw = (DASHBOARD_HTML if self._authorized() else LOGIN_HTML).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                if parsed.path == "/api/health":
                    health: dict[str, Any] = {"ok": True}
                    if self._authorized():
                        health |= {"board_dir": str(store.board_dir), "default_project": store.default_project}
                    self._send_json(HTTPStatus.OK, health)
                    return

                if not self._authorized():
                    self._unauthorized()
                    return

                if parsed.path == "/api/projects":
                    self._send_json(HTTPStatus.OK, store.list_projects())
                    return

                project = qs.get("project", [None])[0]

                if parsed.path == "/api/status":
                    stale = int(qs.get("stale_minutes", [str(DEFAULT_STALE_MINUTES)])[0])
                    all_tasks = qs.get("all_tasks", ["0"])[0] in ("1", "true", "yes")
                    archived = qs.get("archived", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(
                        HTTPStatus.OK,
                        store.get_status(stale, all_tasks, project=project, include_archived=archived),
                    )
                    return

                if parsed.path == "/api/runs":
                    limit = int(qs.get("limit", ["100"])[0])
                    self._send_json(HTTPStatus.OK, store.list_runs(project=project, limit=limit))
                    return

                if parsed.path == "/api/activity":
                    hours = float(qs.get("hours", ["0"])[0])
                    self._send_json(HTTPStatus.OK, store.activity(project=project, hours=hours or None))
                    return

                if parsed.path == "/api/mcp":
                    limit = int(qs.get("limit", ["50"])[0])
                    info = store.get_mcp_info(limit=limit, project=project)
                    info["server"] = {
                        "name": SERVER_INFO["name"],
                        "version": SERVER_INFO["version"],
                        "supported_protocols": list(SUPPORTED_PROTOCOLS),
                        "board_dir": str(store.board_dir),
                        "default_project": store.default_project,
                        "stdio_script": os.environ.get(
                            "AGENT_BOARD_STDIO_SCRIPT",
                            str(Path(__file__).resolve().parent / "mcp_server.py"),
                        ),
                        "tools": TOOLS,
                        "auth": bool(token),
                    }
                    self._send_json(HTTPStatus.OK, info)
                    return

                if parsed.path == "/api/messages":
                    agent = qs.get("agent", [None])[0]
                    limit = int(qs.get("limit", ["100"])[0])
                    self._send_json(HTTPStatus.OK, store.list_messages(agent=agent, limit=limit, project=project))
                    return

                if parsed.path == "/api/tasks":
                    status = qs.get("status", [None])[0]
                    assigned_to = qs.get("assigned_to", [None])[0]
                    include_closed = qs.get("all", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(
                        HTTPStatus.OK,
                        store.list_tasks(status, assigned_to, include_closed, project=project),
                    )
                    return

                if parsed.path == "/api/events":
                    limit = int(qs.get("limit", ["60"])[0])
                    self._send_json(HTTPStatus.OK, store.read_events(limit, project=project))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {parsed.path}"})
            except Exception as exc:
                self._handle_board_error(exc)

        def do_POST(self) -> None:  # noqa: N802
            if self._reject_untrusted():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if token and parsed.path == "/logout":
                    self._drain()
                    self._set_session("", 0)
                    return
                if token and parsed.path == "/login":
                    body = self._read_json()
                    given = str(body.get("token", "")) if isinstance(body, dict) else ""
                    code = login_status(given)
                    if code == HTTPStatus.OK:
                        self._set_session(session_value(), SESSION_SECONDS)
                    elif code == HTTPStatus.TOO_MANY_REQUESTS:
                        self._send_json(code, {"error": "Too many wrong passwords. Wait a minute."})
                    else:
                        self._send_json(code, {"error": "Wrong password or access token."})
                    return
                if not self._authorized():
                    self._unauthorized()
                    return

                data = self._read_json()
                if token and parsed.path == "/password":
                    password = str(data.get("password", "")) if isinstance(data, dict) else ""
                    if len(password) < MIN_PASSWORD_LENGTH:
                        raise ValidationError(f"The password needs at least {MIN_PASSWORD_LENGTH} characters.")
                    set_password(password)
                    self._set_session(session_value(), SESSION_SECONDS)
                    return
                if parsed.path == "/mcp":
                    if not isinstance(data, dict):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Expected JSON object"}},
                        )
                        return
                    transport = self.headers.get("X-MCP-Transport", "http").strip().lower()
                    client_hint = self.headers.get("X-MCP-Client", "").strip()
                    if not client_hint:
                        ua = self.headers.get("User-Agent", "").strip()
                        client_hint = ua.split("/", 1)[0][:40] if ua else ""
                    project_hint = (
                        self.headers.get("X-MCP-Project", "").strip()
                        or (qs.get("project", [""])[0] or "").strip()
                        or None
                    )
                    resp = handle_jsonrpc(
                        store,
                        data,
                        transport=transport,
                        client_name_hint=client_hint,
                        project_hint=project_hint,
                    )
                    if resp is None:
                        self.send_response(HTTPStatus.ACCEPTED)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(HTTPStatus.OK, resp)
                    return

                if not isinstance(data, dict):
                    raise ValidationError("Expected JSON object.")

                # Writes go through the MCP tools so both APIs check arguments the same way.
                route = _POST_ROUTES.get(parsed.path)
                m = _TASK_ACTION_RE.match(parsed.path)
                if m:
                    route = (f"{m.group(2)}_task", HTTPStatus.OK)
                    data = {**data, "task_id": int(m.group(1))}
                if route:
                    tool, code = route
                    self._send_json(code, call_tool(store, tool, data))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {parsed.path}"})
            except Exception as exc:
                self._handle_board_error(exc)

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Board HTTP UI + REST + MCP server")
    parser.add_argument("--host", default=os.environ.get("AGENT_BOARD_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AGENT_BOARD_PORT", "8787")))
    parser.add_argument("--board-dir", default=None)
    args = parser.parse_args()

    token = board_token()
    if not token and args.host not in LOOPBACK_HOSTS:
        if os.environ.get("AGENT_BOARD_ALLOW_NO_TOKEN") != "1":
            print(f"Refusing to listen on '{args.host}' without an access token. Set AGENT_BOARD_TOKEN.", file=sys.stderr)
            return 2
        print(f"Warning: listening on {args.host} without an access token.", file=sys.stderr)

    store = BoardStore(args.board_dir)
    try:
        handler = make_handler(store, token)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Agent Board Console & MCP listening on http://{args.host}:{args.port} (db: {store.db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

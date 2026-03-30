from __future__ import annotations

import csv
import io
import json
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, g, jsonify, request, send_file, stream_with_context
from openpyxl import Workbook

from db_schema import DB_PATH, get_conn, init_db
from hh_search import estimate_company_match_confidence, search_hh_vacancies

app = Flask(__name__)
MIN_VACANCY_CONFIDENCE = 60

# ─────────────────────── DB helper ────────────────────────────────

def get_db():
    if "db" not in g:
        g.db = get_conn(DB_PATH)
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()

# ─────────────────────── Прогресс (SSE) ──────────────────────────

_progress: dict[str, queue.Queue] = {}
_running: set[str] = set()
_lock = threading.Lock()


def _get_queue(name: str) -> queue.Queue:
    with _lock:
        if name not in _progress:
            _progress[name] = queue.Queue(maxsize=500)
        return _progress[name]


def _push(
    name: str,
    msg: str,
    pct: int | None = None,
    done: bool = False,
    error: bool = False,
):
    q = _get_queue(name)
    data: dict = {"msg": msg, "done": done}
    if pct is not None:
        data["pct"] = pct
    if error:
        data["error"] = True
    try:
        q.put_nowait(data)
    except queue.Full:
        pass


# ─────────────────────── HTML ─────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Компании</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=Unbounded:wght@400;600&family=IBM+Plex+Mono:wght@400;500&display=swap');

  :root {
    --bg:#0e0f11;--bg2:#16181c;--bg3:#1e2128;--border:#2a2d35;
    --accent:#007bff;--accent2:##025dbe;--text:#fff;--muted:#6b7280;
    --danger:#ff4757;--success:#2ed573;
    --font-head:'Unbounded',sans-serif;--font-mono:'IBM Plex Mono',monospace;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);font-family:var(--font-mono);font-size:13px;min-height:100vh}

  header{display:flex;align-items:center;justify-content:space-between;padding:18px 32px;border-bottom:1px solid var(--border);background:var(--bg2)}
  header h1{font-family:var(--font-head);font-size:16px;font-weight:600;color:var(--accent);letter-spacing:.05em}
  header span{color:var(--muted);font-size:11px}

  .dashboard{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;padding:24px 32px 0}
  .kpi{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:18px 20px;position:relative;overflow:hidden}
  .kpi::before{content:'';position:absolute;top:0;left:0;width:3px;height:100%;background:var(--accent)}
  .kpi.blue::before{background:var(--accent2)}.kpi.green::before{background:var(--success)}.kpi.red::before{background:var(--danger)}
  .kpi-num{font-family:var(--font-head);font-size:28px;font-weight:600}
  .kpi-label{color:var(--muted);font-size:11px;margin-top:4px}

  .controls{display:flex;gap:10px;padding:20px 32px 12px;flex-wrap:wrap;align-items:center}
  .btn{font-family:var(--font-mono);font-size:12px;font-weight:500;padding:9px 16px;border-radius:6px;border:1px solid var(--border);cursor:pointer;transition:all .15s;text-decoration:none;display:inline-flex;align-items:center;gap:6px;background:var(--bg3);color:var(--text)}
  .btn:hover{border-color:var(--accent);color:var(--accent)}
  .btn.primary{background:var(--accent);color:#000;border-color:var(--accent);font-weight:600}
  .btn.primary:hover{background:#b8ef00}
  .btn:disabled{opacity:.4;cursor:not-allowed;pointer-events:none}

  .progress-wrap{margin:0 32px 8px;display:none}
  .progress-wrap.show{display:block}
  .progress-label{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-bottom:5px}
  .progress-bar-bg{height:5px;background:var(--border);border-radius:3px;overflow:hidden}
  .progress-bar-fill{height:100%;background:linear-gradient(90deg,var(--accent2),var(--accent));border-radius:3px;transition:width .4s ease;width:0%}
  .progress-log{margin-top:8px;background:var(--bg3);border:1px solid var(--border);border-radius:6px;padding:10px 14px;font-size:11px;color:var(--muted);max-height:88px;overflow-y:auto;line-height:1.8}

  .status-bar{margin:0 32px 10px;padding:10px 16px;border-radius:8px;background:var(--bg3);border:1px solid var(--border);font-size:11px;color:var(--muted);display:none}
  .status-bar.show{display:block}
  .status-bar.ok{border-color:var(--success);color:var(--success)}
  .status-bar.err{border-color:var(--danger);color:var(--danger)}
  .status-bar.run{border-color:var(--accent2);color:var(--accent2)}

  .filters{display:flex;gap:16px;align-items:center;padding:0 32px 14px;flex-wrap:wrap}
  .search-bar{display:flex;gap:8px;flex:1;min-width:260px}
  .search-bar input{flex:1;background:var(--bg3);border:1px solid var(--border);border-radius:6px;padding:8px 14px;color:var(--text);font-family:var(--font-mono);font-size:13px;outline:none}
  .search-bar input:focus{border-color:var(--accent2)}
  .search-bar input::placeholder{color:var(--muted)}
  .chk-label{display:flex;align-items:center;gap:7px;cursor:pointer;color:var(--muted);font-size:12px;user-select:none;white-space:nowrap}
  .chk-label input[type=checkbox]{appearance:none;-webkit-appearance:none;width:15px;height:15px;border:1px solid var(--border);border-radius:3px;background:var(--bg3);cursor:pointer;position:relative;flex-shrink:0;transition:all .15s}
  .chk-label input[type=checkbox]:checked{background:var(--accent);border-color:var(--accent)}
  .chk-label input[type=checkbox]:checked::after{content:'';position:absolute;top:2px;left:5px;width:4px;height:8px;border:2px solid #000;border-top:none;border-left:none;transform:rotate(45deg)}
  .chk-label:hover{color:var(--text)}

  .table-wrap{padding:0 32px 32px;overflow-x:auto}
  table{width:100%;border-collapse:collapse}
  th{text-align:left;padding:10px 14px;font-size:10px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--border);white-space:nowrap}
  td{padding:10px 14px;border-bottom:1px solid var(--border);vertical-align:top;font-size:12px}
  tr:hover td{background:var(--bg2)}
  tr:last-child td{border-bottom:none}
  .inn{color:var(--muted);font-size:11px}
  .company-name{font-weight:500;max-width:240px}
  .okved{color:var(--muted);font-size:11px;max-width:200px}
  .contact{color:var(--accent2);font-size:11px}
  .no-contact{color:var(--border);font-size:11px}
  .badge{display:inline-block;padding:2px 8px;border-radius:20px;font-size:10px;border:1px solid var(--border);cursor:pointer;transition:all .15s;color:var(--muted)}
  .badge:hover{border-color:var(--accent);color:var(--accent)}
  .badge.has-vac{border-color:var(--success);color:var(--success)}

  .pagination{display:flex;gap:6px;justify-content:center;align-items:center;padding:16px}
  .pg-btn{padding:6px 12px;border-radius:4px;border:1px solid var(--border);background:var(--bg3);color:var(--text);cursor:pointer;font-family:var(--font-mono);font-size:11px}
  .pg-btn.active{background:var(--accent);color:#000;border-color:var(--accent)}
  .pg-btn:hover:not(.active){border-color:var(--muted)}

  .overlay{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:100}
  .overlay.show{display:flex}
  .popup{background:var(--bg2);border:1px solid var(--border);border-radius:12px;width:700px;max-width:95vw;max-height:80vh;overflow-y:auto;padding:24px}
  .popup h2{font-family:var(--font-head);font-size:14px;margin-bottom:16px;color:var(--accent)}
  .vac-item{padding:12px;border-bottom:1px solid var(--border)}
  .vac-item:last-child{border-bottom:none}
  .vac-head{display:flex;align-items:center;justify-content:space-between;gap:10px}
  .vac-confidence{font-size:10px;padding:3px 8px;border-radius:14px;border:1px solid}
  .vac-confidence.high{color:#2ed573;border-color:#2ed573;background:rgba(46,213,115,.12)}
  .vac-confidence.mid{color:#ffb020;border-color:#ffb020;background:rgba(255,176,32,.12)}
  .vac-confidence.low{color:#ff6b6b;border-color:#ff6b6b;background:rgba(255,107,107,.12)}
  .vac-title{font-weight:500}
  .vac-meta{color:var(--muted);font-size:11px;margin-top:4px}
  .vac-salary{color:var(--success);font-size:11px}
  .popup-close{float:right;cursor:pointer;color:var(--muted);font-size:18px;line-height:1}
  .popup-close:hover{color:var(--danger)}
  .okved-modal{background:var(--bg2);border:1px solid var(--border);border-radius:12px;width:760px;max-width:95vw;max-height:80vh;display:flex;flex-direction:column}
  .okved-modal-head{padding:14px 16px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center}
  .okved-modal-title{font-family:var(--font-head);font-size:13px;color:var(--accent)}
  .okved-modal-body{padding:12px 16px;display:flex;flex-direction:column;gap:10px;min-height:300px}
  .okved-search{width:100%;background:var(--bg3);border:1px solid var(--border);border-radius:6px;padding:8px 12px;color:var(--text);font-family:var(--font-mono);font-size:12px;outline:none}
  .okved-search:focus{border-color:var(--accent2)}
  .okved-list{border:1px solid var(--border);border-radius:8px;background:var(--bg3);overflow:auto;max-height:44vh}
  .okved-row{display:flex;gap:8px;align-items:flex-start;padding:8px 10px;border-bottom:1px solid var(--border);font-size:12px}
  .okved-row:last-child{border-bottom:none}
  .okved-row label{cursor:pointer;display:flex;gap:8px;align-items:flex-start;width:100%}
  .okved-meta{color:var(--muted);font-size:11px}
  .okved-actions{padding:12px 16px;border-top:1px solid var(--border);display:flex;gap:8px;justify-content:flex-end}
  .okved-empty{padding:14px;color:var(--muted);font-size:12px}

  @media(max-width:900px){
    .dashboard{grid-template-columns:repeat(2,1fr)}
    header,.controls,.filters,.table-wrap,.progress-wrap,.status-bar{padding-left:16px;padding-right:16px}
    .dashboard{padding:16px 16px 0}
  }
</style>
</head>
<body>

<header>
  <h1>&#x2B22; Компании Приморья</h1>
  <span id="last-update">загрузка...</span>
</header>

<div class="dashboard">
  <div class="kpi"><div class="kpi-num" id="k-total">—</div><div class="kpi-label">Всего компаний</div></div>
  <div class="kpi blue"><div class="kpi-num" id="k-contacts">—</div><div class="kpi-label">С контактами</div></div>
  <div class="kpi green"><div class="kpi-num" id="k-today">—</div><div class="kpi-label">Новых сегодня (с контактами)</div></div>
  <div class="kpi red"><div class="kpi-num" id="k-vac">—</div><div class="kpi-label">Вакансий в базе</div></div>
</div>

<div class="controls">
  <button class="btn primary" id="btn-pb"    onclick="runParser('pb')">&#x25B6; Прозрачный бизнес</button>
  <button class="btn"         id="btn-egrul" onclick="runParser('egrul')">&#x25B6; Парсер ЕГРЮЛ PDF</button>
  <button class="btn"         id="btn-hh"    onclick="runParser('hh')">&#x25B6; Обновить вакансии HH</button>
  <a class="btn" href="/download/db">&#x2913; Скачать БД</a>
  <a class="btn" href="/download/csv">&#x2913; CSV</a>
  <a class="btn" href="/download/xlsx">&#x2913; XLSX</a>
  <button class="btn" onclick="downloadFilteredXlsx()">&#x2913; XLSX с фильтрами</button>
</div>

<div class="progress-wrap" id="progress-wrap">
  <div class="progress-label">
    <span id="progress-name">Парсер</span>
    <span id="progress-pct">0%</span>
  </div>
  <div class="progress-bar-bg"><div class="progress-bar-fill" id="progress-fill"></div></div>
  <div class="progress-log" id="progress-log"></div>
</div>

<div class="status-bar" id="status"></div>

<div class="filters">
  <div class="search-bar">
    <input type="text" id="q" placeholder="Поиск по ИНН или названию..." oninput="debounceSearch()">
    <button class="btn" onclick="loadTable(1)">Найти</button>
  </div>
  <select id="sort-org" class="btn" onchange="loadTable(1)">
    <option value="default">Сортировка: новые</option>
    <option value="name_asc">Организация: А-Я</option>
    <option value="name_desc">Организация: Я-А</option>
  </select>
  <button class="btn" id="btn-okved" onclick="openOkvedModal()">ОКВЭД: все</button>
  <label class="chk-label">
    <input type="checkbox" id="f-contacts" onchange="loadTable(1)">
    Только с контактами
  </label>
  <label class="chk-label">
    <input type="checkbox" id="f-email-sort" onchange="loadTable(1)">
    С email сначала
  </label>
  <label class="chk-label">
    <input type="checkbox" id="f-vac" onchange="loadTable(1)">
    Только с вакансиями
  </label>
</div>

<div class="table-wrap">
  <table>
    <thead><tr>
      <th>ИНН</th><th>Организация</th><th>ОКВЭД</th>
      <th>Телефон</th><th>Email</th><th>Директор</th><th>Вакансии HH</th>
    </tr></thead>
    <tbody id="tbody">
      <tr><td colspan="7" style="text-align:center;color:var(--muted);padding:40px">Загрузка...</td></tr>
    </tbody>
  </table>
  <div class="pagination" id="pager"></div>
</div>

<div class="overlay" id="overlay" onclick="if(event.target.id==='overlay')closePopup()">
  <div class="popup">
    <span class="popup-close" onclick="closePopup()">&#x2715;</span>
    <h2 id="popup-title">Вакансии</h2>
    <div id="popup-body"></div>
  </div>
</div>

<div class="overlay" id="okved-overlay" onclick="if(event.target.id==='okved-overlay')closeOkvedModal()">
  <div class="okved-modal">
    <div class="okved-modal-head">
      <div class="okved-modal-title">Фильтр по ОКВЭД</div>
      <span class="popup-close" onclick="closeOkvedModal()">&#x2715;</span>
    </div>
    <div class="okved-modal-body">
      <input id="okved-search" class="okved-search" type="text" placeholder="Поиск по коду или названию...">
      <div id="okved-list" class="okved-list"></div>
    </div>
    <div class="okved-actions">
      <button class="btn" onclick="clearOkvedSelection()">Сбросить</button>
      <button class="btn primary" onclick="applyOkvedSelection()">Применить</button>
    </div>
  </div>
</div>

<script>
let currentPage = 1;
let debTimer = null;
let activeSSE = null;
let okvedItems = [];
let okvedFiltered = [];
let selectedOkveds = new Set();

async function loadKPIs() {
  try {
    const r = await fetch('/api/kpis');
    const d = await r.json();
    document.getElementById('k-total').textContent    = d.total.toLocaleString('ru');
    document.getElementById('k-contacts').textContent = d.with_contacts.toLocaleString('ru');
    document.getElementById('k-today').textContent    = d.new_today.toLocaleString('ru');
    document.getElementById('k-vac').textContent      = d.vacancies.toLocaleString('ru');
    document.getElementById('last-update').textContent = 'Обновлено: ' + new Date().toLocaleTimeString('ru');
  } catch(e) {}
}

async function loadTable(page=1) {
  currentPage = page;
  const q  = document.getElementById('q').value.trim();
  const fc = document.getElementById('f-contacts').checked ? 1 : 0;
  const fv = document.getElementById('f-vac').checked ? 1 : 0;
  const okved = Array.from(selectedOkveds).join(',');
  const sortOrg = document.getElementById('sort-org').value;
  const sortEmail = document.getElementById('f-email-sort').checked ? 1 : 0;
  try {
    const r = await fetch(`/api/companies?page=${page}&q=${encodeURIComponent(q)}&contacts=${fc}&vac=${fv}&okved=${encodeURIComponent(okved)}&sort_org=${encodeURIComponent(sortOrg)}&sort_email=${sortEmail}`);
    const d = await r.json();
    renderTable(d.rows);
    renderPager(d.page, d.pages, d.total);
  } catch(e) {}
}

function buildCurrentFiltersQuery(page=1) {
  const q  = document.getElementById('q').value.trim();
  const fc = document.getElementById('f-contacts').checked ? 1 : 0;
  const fv = document.getElementById('f-vac').checked ? 1 : 0;
  const okved = Array.from(selectedOkveds).join(',');
  const sortOrg = document.getElementById('sort-org').value;
  const sortEmail = document.getElementById('f-email-sort').checked ? 1 : 0;
  return `page=${page}&q=${encodeURIComponent(q)}&contacts=${fc}&vac=${fv}&okved=${encodeURIComponent(okved)}&sort_org=${encodeURIComponent(sortOrg)}&sort_email=${sortEmail}`;
}

function downloadFilteredXlsx() {
  const qs = buildCurrentFiltersQuery(currentPage);
  window.location.href = `/download/xlsx_filtered?${qs}`;
}

function renderTable(rows) {
  const tb = document.getElementById('tbody');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:32px">Ничего не найдено</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(r => `
    <tr>
      <td class="inn">${esc(r.inn)}</td>
      <td><div class="company-name">${esc(r.name)}</div></td>
      <td><div class="okved">${esc((r.okved||'') + (r.okved_name ? ' — '+r.okved_name : ''))}</div></td>
      <td class="${r.phone?'contact':'no-contact'}">${esc(r.phone||'—')}</td>
      <td class="${r.email?'contact':'no-contact'}">${esc(r.email||'—')}</td>
      <td style="font-size:11px">${esc(r.director_name||'—')}</td>
      <td><span class="badge ${r.vac_count?'has-vac':''}"
               onclick="showVacancies('${esc(r.inn)}','${esc(r.name)}')">${r.vac_count ? r.vac_count+' вак.' : 'hh.ru'}</span></td>
    </tr>`).join('');
}

function renderPager(page, pages, total) {
  const pg = document.getElementById('pager');
  let b = `<span style="color:var(--muted);font-size:11px;margin-right:8px">Всего: ${total.toLocaleString('ru')}</span>`;
  if (pages <= 1) { pg.innerHTML = b; return; }
  const s = Math.max(1, page-2), e = Math.min(pages, page+2);
  if (s>1) b += `<button class="pg-btn" onclick="loadTable(1)">1</button>`;
  if (s>2) b += `<span style="color:var(--muted);padding:0 6px">…</span>`;
  for (let i=s; i<=e; i++) b += `<button class="pg-btn ${i===page?'active':''}" onclick="loadTable(${i})">${i}</button>`;
  if (e<pages-1) b += `<span style="color:var(--muted);padding:0 6px">…</span>`;
  if (e<pages) b += `<button class="pg-btn" onclick="loadTable(${pages})">${pages}</button>`;
  pg.innerHTML = b;
}

async function showVacancies(inn, name) {
  document.getElementById('popup-title').textContent = name;
  document.getElementById('popup-body').innerHTML = '<div style="color:var(--muted);padding:20px 0">Загрузка...</div>';
  document.getElementById('overlay').classList.add('show');
  try {
    const r = await fetch(`/api/vacancies?inn=${encodeURIComponent(inn)}&name=${encodeURIComponent(name)}`);
    const d = await r.json();
    if (!d.vacancies.length) {
      document.getElementById('popup-body').innerHTML = '<div style="color:var(--muted);padding:20px 0">Вакансий не найдено</div>';
      return;
    }
    document.getElementById('popup-body').innerHTML = d.vacancies.map(v => `
      <div class="vac-item">
        <div class="vac-head">
          <div class="vac-title"><a href="${esc(v.url)}" target="_blank" style="color:var(--accent2);text-decoration:none">${esc(v.name)}</a></div>
          <span class="vac-confidence ${esc(v.confidence_level||'low')}">${Number(v.confidence||0)}%</span>
        </div>
        <div class="vac-meta">${esc(v.company)} · ${esc(v.schedule||'')} · ${esc(v.date||'')}</div>
        ${v.salary ? `<div class="vac-salary">${esc(v.salary)}</div>` : ''}
      </div>`).join('');
  } catch(e) {
    document.getElementById('popup-body').innerHTML = '<div style="color:var(--danger);padding:20px 0">Ошибка загрузки</div>';
  }
}
function closePopup() { document.getElementById('overlay').classList.remove('show'); }

function runParser(type) {
  if (activeSSE) { try { activeSSE.close(); } catch(e){} activeSSE = null; }

  const labels = {pb:'Прозрачный бизнес', egrul:'ЕГРЮЛ PDF', hh:'HH.ru вакансии'};
  const btn    = document.getElementById('btn-' + type);
  btn.disabled = true;

  const wrap = document.getElementById('progress-wrap');
  const fill = document.getElementById('progress-fill');
  const pctEl = document.getElementById('progress-pct');
  const log   = document.getElementById('progress-log');
  const nameEl = document.getElementById('progress-name');

  wrap.classList.add('show');
  fill.style.width   = '0%';
  pctEl.textContent  = '0%';
  log.innerHTML      = '';
  nameEl.textContent = labels[type];

  const status = document.getElementById('status');
  status.className   = 'status-bar show run';
  status.textContent = '▶ Запускаю ' + labels[type] + '...';

  fetch('/api/run/' + type, {method:'POST'}).catch(() => {});

  const es = new EventSource('/api/progress/' + type);
  activeSSE = es;

  es.onmessage = function(e) {
    const d = JSON.parse(e.data);
    if (d.ping) return;

    if (d.msg) {
      const line = document.createElement('div');
      line.textContent = d.msg;
      log.appendChild(line);
      log.scrollTop = log.scrollHeight;
    }
    if (d.pct !== undefined) {
      fill.style.width  = d.pct + '%';
      pctEl.textContent = d.pct + '%';
    }
    if (d.done) {
      es.close(); activeSSE = null;
      btn.disabled = false;
      fill.style.width  = '100%';
      pctEl.textContent = '100%';
      if (d.error) {
        status.className   = 'status-bar show err';
        status.textContent = '✗ ' + labels[type] + ' завершен с ошибкой';
      } else {
        status.className   = 'status-bar show ok';
        status.textContent = '✓ ' + labels[type] + ' завершён';
      }
      loadKPIs();
      loadTable(currentPage);
      setTimeout(() => { wrap.classList.remove('show'); }, 5000);
    }
  };
  es.onerror = function() {
    es.close(); activeSSE = null;
    btn.disabled = false;
    status.className   = 'status-bar show err';
    status.textContent = '✗ Ошибка соединения';
  };
}

function debounceSearch() {
  clearTimeout(debTimer);
  debTimer = setTimeout(() => loadTable(1), 400);
}
function esc(s) {
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function updateOkvedButton() {
  const btn = document.getElementById('btn-okved');
  if (!btn) return;
  const n = selectedOkveds.size;
  btn.textContent = n ? `ОКВЭД: выбрано ${n}` : 'ОКВЭД: все';
}

function openOkvedModal() {
  document.getElementById('okved-overlay').classList.add('show');
  renderOkvedList();
  const input = document.getElementById('okved-search');
  if (input) input.focus();
}

function closeOkvedModal() {
  document.getElementById('okved-overlay').classList.remove('show');
}

function renderOkvedList() {
  const q = (document.getElementById('okved-search')?.value || '').trim().toLowerCase();
  const list = document.getElementById('okved-list');
  if (!list) return;
  okvedFiltered = okvedItems.filter(it => {
    if (!q) return true;
    const code = String(it.okved || '').toLowerCase();
    const name = String(it.okved_name || '').toLowerCase();
    return code.includes(q) || name.includes(q);
  });
  if (!okvedFiltered.length) {
    list.innerHTML = '<div class="okved-empty">Ничего не найдено</div>';
    return;
  }
  list.innerHTML = okvedFiltered.map(it => {
    const checked = selectedOkveds.has(String(it.okved)) ? 'checked' : '';
    const title = `${it.okved}${it.okved_name ? ' - ' + it.okved_name : ''}`;
    return `
      <div class="okved-row">
        <label>
          <input type="checkbox" data-okved="${esc(it.okved)}" ${checked} onchange="toggleOkved(this)">
          <span>${esc(title)} <span class="okved-meta">(${Number(it.cnt||0).toLocaleString('ru')})</span></span>
        </label>
      </div>`;
  }).join('');
}

function toggleOkved(el) {
  const code = el.getAttribute('data-okved') || '';
  if (!code) return;
  if (el.checked) selectedOkveds.add(code);
  else selectedOkveds.delete(code);
}

function clearOkvedSelection() {
  selectedOkveds.clear();
  renderOkvedList();
  updateOkvedButton();
}

function applyOkvedSelection() {
  closeOkvedModal();
  updateOkvedButton();
  loadTable(1);
}

async function loadOkvedOptions() {
  try {
    const r = await fetch('/api/okveds');
    const d = await r.json();
    okvedItems = (d.items || []).slice(0, 3000).map(it => ({
      okved: String(it.okved || ''),
      okved_name: String(it.okved_name || ''),
      cnt: Number(it.cnt || 0),
    }));
    updateOkvedButton();
    const input = document.getElementById('okved-search');
    if (input) {
      input.addEventListener('input', renderOkvedList);
    }
  } catch(e) {}
}

loadKPIs();
loadOkvedOptions();
loadTable(1);
setInterval(loadKPIs, 60000);
</script>
</body>
</html>"""


# ───────────────────────── API ────────────────────────────────────

@app.route("/")
def index():
    return HTML


@app.route("/api/kpis")
def api_kpis():
    db = get_db()
    today = datetime.now().date().isoformat()
    total = db.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    with_contacts = db.execute(
        "SELECT COUNT(DISTINCT inn) FROM contacts WHERE (phone IS NOT NULL OR email IS NOT NULL)"
    ).fetchone()[0]
    new_today = db.execute(
        """SELECT COUNT(DISTINCT c.inn) FROM companies c
           JOIN contacts ct ON c.inn=ct.inn
           WHERE date(c.added_at)=? AND (ct.phone IS NOT NULL OR ct.email IS NOT NULL)""",
        (today,),
    ).fetchone()[0]
    vacancies = db.execute("SELECT COUNT(*) FROM vacancies").fetchone()[0]
    return jsonify(total=total, with_contacts=with_contacts, new_today=new_today, vacancies=vacancies)


@app.route("/api/companies")
def api_companies():
    db = get_db()
    page    = max(1, int(request.args.get("page", 1)))
    per_page = 50
    q       = request.args.get("q", "").strip()
    f_cont  = request.args.get("contacts", "0") == "1"
    f_vac   = request.args.get("vac", "0") == "1"
    okved_raw = request.args.get("okved", "").strip()
    sort_org = request.args.get("sort_org", "default").strip()
    sort_email = request.args.get("sort_email", "0") == "1"

    conds, params = [
        "c.status = 'active'",
        "c.name NOT LIKE 'Компания ИНН %'",
    ], []
    if q:
        conds.append("(c.inn LIKE ? OR c.name LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if f_cont:
        conds.append("(ct.phone IS NOT NULL OR ct.email IS NOT NULL)")
    if f_vac:
        conds.append("(SELECT COUNT(*) FROM vacancies v WHERE v.inn=c.inn) > 0")
    if okved_raw:
        okved_values = [x.strip() for x in okved_raw.split(",") if x.strip()]
        if len(okved_values) == 1:
            conds.append("c.okved = ?")
            params.append(okved_values[0])
        elif okved_values:
            placeholders = ",".join("?" for _ in okved_values)
            conds.append(f"c.okved IN ({placeholders})")
            params.extend(okved_values)

    where = ("WHERE " + " AND ".join(conds)) if conds else ""

    order_parts = []
    if sort_email:
        order_parts.append("CASE WHEN ct.email IS NOT NULL AND ct.email <> '' THEN 0 ELSE 1 END ASC")
    if sort_org == "name_asc":
        order_parts.append("c.name COLLATE NOCASE ASC")
    elif sort_org == "name_desc":
        order_parts.append("c.name COLLATE NOCASE DESC")
    else:
        order_parts.append("c.added_at DESC")
    order_sql = ", ".join(order_parts)

    total = db.execute(
        f"SELECT COUNT(*) FROM companies c LEFT JOIN contacts ct ON c.inn=ct.inn {where}", params
    ).fetchone()[0]
    pages  = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    rows = db.execute(
        f"""SELECT c.inn, c.name, c.okved, c.okved_name,
               ct.phone, ct.email, ct.director_name,
               (SELECT COUNT(*) FROM vacancies v WHERE v.inn=c.inn) AS vac_count
            FROM companies c
            LEFT JOIN contacts ct ON c.inn=ct.inn
            {where}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?""",
        params + [per_page, offset],
    ).fetchall()

    return jsonify(rows=[dict(r) for r in rows], page=page, pages=pages, total=total)


@app.route("/api/okveds")
def api_okveds():
    db = get_db()
    rows = db.execute(
        """
        SELECT okved, MIN(okved_name) AS okved_name, COUNT(*) AS cnt
        FROM companies
        WHERE status = 'active'
          AND okved IS NOT NULL AND okved <> ''
        GROUP BY okved
        ORDER BY okved
        """
    ).fetchall()
    return jsonify(items=[dict(r) for r in rows])


@app.route("/api/vacancies")
def api_vacancies():
    db   = get_db()
    inn  = request.args.get("inn", "")
    name = request.args.get("name", "")

    rows = db.execute(
        "SELECT * FROM vacancies WHERE inn=? ORDER BY date_published DESC LIMIT 20", (inn,)
    ).fetchall()

    if not rows:
        vacancies = search_hh_vacancies(name or inn)
        filtered_vacancies = []
        for v in vacancies:
            score = estimate_company_match_confidence(name, v.get("employer"))
            if score < MIN_VACANCY_CONFIDENCE:
                continue
            filtered_vacancies.append(v)
            try:
                db.execute(
                    """INSERT OR IGNORE INTO vacancies
                       (hh_vacancy_id,inn,company_name,vacancy_name,vacancy_url,schedule,
                        salary_from,salary_to,salary_currency,date_published,fetched_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (v["id"], inn, v["employer"], v["name"], v["url"], v.get("schedule"),
                     v.get("salary_from"), v.get("salary_to"), v.get("salary_currency"),
                     v.get("date"), datetime.now().isoformat()),
                )
            except Exception:
                pass
        db.commit()
        shaped = [_decorate_vacancy_confidence(_fmt_vac_dict(v), name) for v in filtered_vacancies]
        return jsonify(vacancies=shaped)

    shaped = [_decorate_vacancy_confidence(_fmt_vac_row(r), name) for r in rows]
    shaped = [v for v in shaped if v["confidence"] >= MIN_VACANCY_CONFIDENCE]
    return jsonify(vacancies=shaped)


def _fmt_vac_dict(v):
    s = ""
    if v.get("salary_from") or v.get("salary_to"):
        p = []
        if v.get("salary_from"): p.append(f"от {v['salary_from']:,}")
        if v.get("salary_to"):   p.append(f"до {v['salary_to']:,}")
        s = " ".join(p) + f" {v.get('salary_currency','')}"
    return {"name":v["name"],"url":v["url"],"company":v["employer"],
            "schedule":v.get("schedule",""),"date":v.get("date",""),"salary":s}


def _fmt_vac_row(r):
    s = ""
    if r["salary_from"] or r["salary_to"]:
        p = []
        if r["salary_from"]: p.append(f"от {r['salary_from']:,}")
        if r["salary_to"]:   p.append(f"до {r['salary_to']:,}")
        s = " ".join(p) + f" {r['salary_currency'] or ''}"
    return {"name":r["vacancy_name"],"url":r["vacancy_url"] or "#",
            "company":r["company_name"],"schedule":r["schedule"] or "",
            "date":(r["date_published"] or "")[:10],"salary":s}


def _confidence_level(score: int) -> str:
    if score >= 80:
        return "high"
    if score >= 65:
        return "mid"
    return "low"


def _decorate_vacancy_confidence(vac: dict, company_name: str) -> dict:
    score = estimate_company_match_confidence(company_name, vac.get("company"))
    vac["confidence"] = score
    vac["confidence_level"] = _confidence_level(score)
    return vac


# ───────────────────── SSE stream ─────────────────────────────────

@app.route("/api/progress/<name>")
def progress_stream(name: str):
    q = _get_queue(name)

    def generate():
        while True:
            try:
                data = q.get(timeout=30)
                yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                if data.get("done"):
                    break
            except queue.Empty:
                yield 'data: {"ping":1}\n\n'

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ───────────────────── Запуск парсеров ────────────────────────────

def _run_bg(parser_name: str, fn):
    with _lock:
        if parser_name in _running:
            _push(parser_name, "Уже запущен", pct=0, done=True)
            return
        _running.add(parser_name)

    def worker():
        try:
            fn()
        except Exception as e:
            _push(parser_name, f"ОШИБКА: {e}", pct=100, done=True, error=True)
        finally:
            with _lock:
                _running.discard(parser_name)

    threading.Thread(target=worker, daemon=True).start()


@app.route("/api/run/pb", methods=["POST"])
def run_pb():
    def task():
        from pb_importer import run as run_pb_import
        from egrul_pdf_extractor import EGRUL_DIR, run_extraction
        from egrul_sync_missing_from_companies import run_sync_missing

        _push("pb", "Запускаю Chrome, открываю Прозрачный бизнес...", pct=5)
        result = run_pb_import(download=True, db_path=DB_PATH)
        if result.get("error"):
            _push("pb", f"Ошибка: {result['error']}", pct=100, done=True, error=True)
            return

        _push("pb", "PB обновлен. Синхронизирую недостающие PDF ЕГРЮЛ...", pct=60)
        sync_result = run_sync_missing(
            db_path=DB_PATH,
            download_dir=EGRUL_DIR,
            timeout=20,
            delay=2.0,
            headless=True,
            retries=2,
            force=False,
        )

        _push("pb", "Извлекаю контакты из PDF ЕГРЮЛ...", pct=80)
        egrul_result = run_extraction(egrul_dir=EGRUL_DIR, db_path=DB_PATH)

        _push(
            "pb",
            (
                "Готово. "
                f"Добавлено/обновлено: {result.get('companies_upserted', 0)}, "
                f"Удалено устаревших: {result.get('companies_deleted', 0)}; "
                f"ЕГРЮЛ PDF sync — к обработке: {sync_result.get('to_process', 0)}, "
                f"скачано: {sync_result.get('downloaded', 0)}, "
                f"ошибок: {sync_result.get('failed', 0)}; "
                f"Контактов добавлено: {egrul_result.get('added', 0)}, "
                f"пропущено: {egrul_result.get('skipped', 0)}, "
                f"ошибок: {egrul_result.get('errors', 0)}"
            ),
            pct=100,
            done=True,
        )

    _run_bg("pb", task)
    return jsonify(ok=True)


@app.route("/api/run/egrul", methods=["POST"])
def run_egrul():
    def task():
        from egrul_pdf_extractor import EGRUL_DIR, run_extraction

        _push("egrul", "Запускаю ЕГРЮЛ: синхронизация PDF и извлечение контактов...", pct=5)
        result = run_extraction(egrul_dir=EGRUL_DIR, db_path=DB_PATH)
        _push(
            "egrul",
            (
                f"Готово. Контактов добавлено: {result.get('added', 0)}, "
                f"пропущено: {result.get('skipped', 0)}, ошибок: {result.get('errors', 0)}; "
                f"PDF sync — отсутствовало: {result.get('sync_missing', 0)}, "
                f"скачано: {result.get('sync_downloaded', 0)}, "
                f"не удалось: {result.get('sync_failed', 0)}"
            ),
            pct=100,
            done=True,
        )

    _run_bg("egrul", task)
    return jsonify(ok=True)


@app.route("/api/run/hh", methods=["POST"])
def run_hh():
    def task():
        from hh_search import (
            SEARCH_QUERIES,
            backfill_vacancy_inn,
            build_company_matcher,
            search_hh_by_query,
        )

        conn = get_conn(DB_PATH)
        matcher = build_company_matcher(conn)
        company_names_by_inn = {
            r["inn"]: r["name"]
            for r in conn.execute("SELECT inn, name FROM companies").fetchall()
        }

        total_added = 0
        total_matched = 0
        n = len(SEARCH_QUERIES)
        for i, query in enumerate(SEARCH_QUERIES, 1):
            _push("hh", f"Ищу: '{query}'...", pct=int((i - 1) / n * 90))
            vacancies = search_hh_by_query(query)
            for v in vacancies:
                try:
                    inn = matcher.match(v.get("employer"))
                    if not inn:
                        continue

                    score = estimate_company_match_confidence(
                        company_names_by_inn.get(inn, ""), v.get("employer")
                    )
                    if score < MIN_VACANCY_CONFIDENCE:
                        continue

                    total_matched += 1
                    conn.execute(
                        """INSERT OR IGNORE INTO vacancies
                           (hh_vacancy_id,inn,company_name,vacancy_name,vacancy_url,schedule,
                            salary_from,salary_to,salary_currency,date_published,fetched_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            v["id"],
                            inn,
                            v["employer"],
                            v["name"],
                            v["url"],
                            v.get("schedule"),
                            v.get("salary_from"),
                            v.get("salary_to"),
                            v.get("salary_currency"),
                            v.get("date"),
                            datetime.now().isoformat(),
                        ),
                    )
                    total_added += 1
                except Exception:
                    pass
            conn.commit()
            _push("hh", f"'{query}' — найдено: {len(vacancies)}", pct=int(i / n * 90))
            time.sleep(0.5)

        backfilled = backfill_vacancy_inn(conn, matcher)
        conn.commit()
        conn.close()
        _push(
            "hh",
            f"Готово. Добавлено: {total_added}, сопоставлено с ИНН: {total_matched}, допривязано: {backfilled}",
            pct=100,
            done=True,
        )

    _run_bg("hh", task)
    return jsonify(ok=True)


# ───────────────────── Скачивание ─────────────────────────────────

@app.route("/download/db")
def download_db():
    if DB_PATH.exists():
        return send_file(DB_PATH, as_attachment=True,
                         download_name=f"companies_{datetime.now().strftime('%Y%m%d')}.db")
    return "База данных не найдена", 404


@app.route("/download/csv")
def download_csv():
    db = get_db()
    rows = db.execute(
        """SELECT c.inn,c.name,c.region,c.okved,c.okved_name,c.status,
                  ct.phone,ct.email,ct.address,ct.director_name,c.added_at
           FROM companies c
           LEFT JOIN contacts ct ON c.inn=ct.inn
           ORDER BY c.added_at DESC"""
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ИНН","Название","Регион","ОКВЭД","Вид деятельности","Статус",
                "Телефон","Email","Адрес","Директор","Дата добавления"])
    for r in rows:
        w.writerow(list(r))
    buf.seek(0)
    return Response(
        buf.getvalue().encode("utf-8-sig"),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=companies_{datetime.now().strftime('%Y%m%d')}.csv"},
    )


@app.route("/download/xlsx")
def download_xlsx():
    db = get_db()
    rows = db.execute(
        """SELECT c.inn,c.name,c.region,c.okved,c.okved_name,c.status,
                  ct.phone,ct.email,ct.address,ct.director_name,c.added_at
           FROM companies c
           LEFT JOIN contacts ct ON c.inn=ct.inn
           WHERE c.status='active'
           ORDER BY c.added_at DESC"""
    ).fetchall()

    headers = [
        "ИНН", "Название", "Регион", "ОКВЭД", "Вид деятельности", "Статус",
        "Телефон", "Email", "Адрес", "Директор", "Дата добавления",
    ]

    wb = Workbook()
    ws = wb.active
    ws.title = "Компании"
    ws.append(headers)
    for r in rows:
        ws.append(list(r))

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(
        out,
        as_attachment=True,
        download_name=f"companies_{datetime.now().strftime('%Y%m%d')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/download/xlsx_filtered")
def download_xlsx_filtered():
    db = get_db()
    q = request.args.get("q", "").strip()
    f_cont = request.args.get("contacts", "0") == "1"
    f_vac = request.args.get("vac", "0") == "1"
    okved_raw = request.args.get("okved", "").strip()
    sort_org = request.args.get("sort_org", "default").strip()
    sort_email = request.args.get("sort_email", "0") == "1"

    conds, params = ["c.status = 'active'"], []
    if q:
        conds.append("(c.inn LIKE ? OR c.name LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if f_cont:
        conds.append("(ct.phone IS NOT NULL OR ct.email IS NOT NULL)")
    if f_vac:
        conds.append("(SELECT COUNT(*) FROM vacancies v WHERE v.inn=c.inn) > 0")
    if okved_raw:
        okved_values = [x.strip() for x in okved_raw.split(",") if x.strip()]
        if len(okved_values) == 1:
            conds.append("c.okved = ?")
            params.append(okved_values[0])
        elif okved_values:
            placeholders = ",".join("?" for _ in okved_values)
            conds.append(f"c.okved IN ({placeholders})")
            params.extend(okved_values)

    where = "WHERE " + " AND ".join(conds)

    order_parts = []
    if sort_email:
        order_parts.append("CASE WHEN ct.email IS NOT NULL AND ct.email <> '' THEN 0 ELSE 1 END ASC")
    if sort_org == "name_asc":
        order_parts.append("c.name COLLATE NOCASE ASC")
    elif sort_org == "name_desc":
        order_parts.append("c.name COLLATE NOCASE DESC")
    else:
        order_parts.append("c.added_at DESC")
    order_sql = ", ".join(order_parts)

    rows = db.execute(
        f"""SELECT c.inn,c.name,c.region,c.okved,c.okved_name,c.status,
                  ct.phone,ct.email,ct.address,ct.director_name,c.added_at
           FROM companies c
           LEFT JOIN contacts ct ON c.inn=ct.inn
           {where}
           ORDER BY {order_sql}""",
        params,
    ).fetchall()

    headers = [
        "ИНН", "Название", "Регион", "ОКВЭД", "Вид деятельности", "Статус",
        "Телефон", "Email", "Адрес", "Директор", "Дата добавления",
    ]

    wb = Workbook()
    ws = wb.active
    ws.title = "Компании"
    ws.append(headers)
    for r in rows:
        ws.append(list(r))

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(
        out,
        as_attachment=True,
        download_name=f"companies_filtered_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ───────────────────── Main ───────────────────────────────────────

if __name__ == "__main__":
    init_db(DB_PATH)
    print("=" * 50)
    print("Открой в браузере: http://localhost:5000")
    print("=" * 50)
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)


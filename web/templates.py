"""HTML страниц веб-формы: главная (ссылка → расшифровка) и живая расшифровка с панелью bb."""

import json
import time
from html import escape
from pathlib import Path

from service.sessions import Session
from settings import Settings

STYLE = """<style>
body{font:16px/1.5 -apple-system,system-ui,sans-serif;max-width:1240px;margin:24px auto;padding:0 16px;color:#222}
input[type=url]{width:100%;padding:10px;font-size:16px;box-sizing:border-box}
textarea{width:100%;box-sizing:border-box;font:inherit;padding:8px}
button{padding:8px 16px;font-size:15px;cursor:pointer}
.err{color:#b00020}.muted{color:#777;font-size:14px}.row{margin:6px 0}
.narrow{max-width:900px}
.cols{display:flex;gap:28px;align-items:flex-start}
.main{flex:1 1 60%;min-width:0}
#text p{margin:0 0 10px}#text p.who{margin:16px 0 4px}#text .t{color:#888}#status{font-weight:600}
aside{flex:1 1 40%;min-width:0;position:sticky;top:12px;border:1px solid #ddd;border-radius:8px;padding:12px 14px;background:#fafafa}
aside h2{margin:0 0 4px;font-size:18px}
#notes{max-height:62vh;overflow:auto;margin:8px 0}
.note{margin:0 0 12px}.note .t{color:#888;font-size:13px}
.note .body{white-space:pre-wrap}
.note.you .body{color:#1a4f9c}.note.system .body{color:#b00020;font-size:14px}
@media (max-width:860px){.cols{flex-direction:column}aside{position:static;width:100%;box-sizing:border-box}#notes{max-height:none}}
</style>"""

SCRIPT = """
const $ = id => document.getElementById(id);
const esc = s => s.replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})[c]);
const md = p => p.startsWith("# ") ? "<h2>" + esc(p.slice(2)) + "</h2>" : "<p>" + esc(p).replace(/\\*\\*(.+?)\\*\\*/g, "<b>$1</b>") + "</p>";
// Реплика «**[время] Имя:** текст»: имя — заголовком, только когда говорящий сменился (как в расшифровках Телемоста)
const LINE = /^\\*\\*\\[([\\d:]+)\\](?: (.+?):)?\\*\\* ([\\s\\S]*)$/;
function render(paras) {
  let who = null;
  return paras.map(p => {
    const m = p.match(LINE);
    if (!m) { who = null; return md(p); }
    const name = m[2] || "";  // пусто — говорящего не определили
    const head = name !== who ? '<p class="who"><b>' + (name ? esc(name) : "Кто — не определено") + ":</b></p>" : "";
    who = name;
    return head + '<p><span class="t">[' + m[1] + "]</span> " + esc(m[3]) + "</p>";
  }).join("");
}
const WHO = {bb: "bb", you: "Вы", system: "ошибка"};
const hhmm = t => new Date(t * 1000).toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"});
let timer = null;

async function load() {
  clearTimeout(timer);
  const r = await fetch(CFG.data, {cache: "no-store"});
  if (!r.ok) { $("status").textContent = "ошибка " + r.status; return; }
  const d = await r.json();
  const bottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - 60;
  $("text").innerHTML = render(d.text.split(/\\n\\s*\\n/).filter(p => p.trim()));
  $("status").textContent = d.status;
  if ($("stop")) $("stop").style.display = d.transcribing ? "inline" : "none";
  if (d.bb.enabled || d.bb.notes.length) {
    $("bb").hidden = false;
    $("bbstatus").textContent = d.bb.enabled ? (d.bb.status || "") : "из истории";
    $("ask").hidden = !d.bb.enabled;
    const notes = $("notes");
    const atEnd = notes.scrollTop + notes.clientHeight >= notes.scrollHeight - 40;
    notes.innerHTML = d.bb.notes.map(n =>
      '<div class="note ' + esc(n.who) + '"><span class="t">' + hhmm(n.at) + '</span> <b>' + (WHO[n.who] || esc(n.who)) +
      '</b><div class="body">' + esc(n.text) + '</div></div>').join("") ||
      '<p class="muted">Пока пусто: bb пишет, когда есть что напомнить или спросить.</p>';
    if (atEnd) notes.scrollTop = notes.scrollHeight;
  }
  if (bottom) window.scrollTo(0, document.body.scrollHeight);
  if (d.active) timer = setTimeout(load, CFG.poll);
}

$("ask").addEventListener("submit", async e => {
  e.preventDefault();
  $("askmsg").textContent = "отправляю…";
  const r = await fetch(CFG.ask, {method: "POST", body: new URLSearchParams(new FormData($("ask")))});
  if (r.ok) {
    $("ask").reset();
    $("askmsg").textContent = "вопрос ушёл вместе с новыми репликами, ответ появится здесь";
    load();
  } else {
    const j = await r.json().catch(() => ({}));
    $("askmsg").textContent = "ошибка: " + (j.detail || r.status);
  }
});
$("question").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) $("ask").requestSubmit();
});
load();
"""


def index_page(sessions: list[Session], history: list[Path], settings: Settings, error: str | None = None) -> str:
    """Главная: форма запуска, сессии этого запуска сервиса и история файлов.

    Args:
        sessions: сессии, новые первыми.
        history: файлы расшифровок, новые первыми.
        settings: настройки (включён ли bb, интервал).
        error: текст ошибки формы.

    Returns:
        HTML страницы.
    """
    rows = "".join(
        f'<div class="row"><a href="/t/{escape(s.file.name)}">{escape(s.file.name)}</a> — {escape(s.status)}'
        + (" · bb" if s.assistant else "")
        + (f' <form method="post" action="/sessions/{s.id}/stop" style="display:inline"><button>Остановить</button></form>' if s.transcribing else "")
        + "</div>"
        for s in sessions
    ) or '<p class="muted">Пока ничего не запущено.</p>'
    files = "".join(
        f'<div class="row"><a href="/t/{escape(p.name)}">{escape(p.name)}</a> '
        f'<span class="muted">{time.strftime("%d.%m %H:%M", time.localtime(p.stat().st_mtime))}</span></div>'
        for p in history
    ) or '<p class="muted">Расшифровок пока нет.</p>'
    bb = (
        f'<p><label><input type="checkbox" name="assistant" checked> подсказки bb: раз в {settings.bb_interval_min:g} мин '
        "новые реплики уходят агенту, можно задавать вопросы по созвону</label></p>"
        if settings.bb_enabled else ""
    )
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Расшифровка трансляций</title>{STYLE}</head><body><div class="narrow">
<h1>Расшифровка трансляций Телемоста</h1>
<form method="post" action="/sessions">
<p><input type="url" name="url" required placeholder="https://telemost.yandex.ru/live/…" autofocus></p>
<p><label><input type="checkbox" name="speakers" checked> определять, кто говорит</label></p>
{bb}
<p><button>Начать</button> <span class="muted">трансляция должна быть с доступом «Для всех»</span></p>
{f'<p class="err">{escape(error)}</p>' if error else ""}
</form>
<h2>Сейчас</h2>{rows}
<h2>История</h2>{files}
</div></body></html>"""


def transcript_page(name: str, session: Session | None, poll_ms: int) -> str:
    """Живая расшифровка и панель bb: текст и заметки обновляются каждые poll_ms, пока есть работа.

    Args:
        name: имя файла расшифровки.
        session: сессия или None, если файл из истории.
        poll_ms: период обновления, мс (PAGE_POLL_MS).

    Returns:
        HTML страницы.
    """
    stop = (f'<form id="stop" method="post" action="/sessions/{session.id}/stop" style="display:inline"><button>Остановить</button></form>'
            if session else "")
    link = f'<a href="{escape(session.live_url)}" target="_blank">трансляция</a> · ' if session else ""
    cfg = json.dumps({"data": f"/t/{name}/data", "ask": f"/t/{name}/ask", "poll": int(poll_ms)})
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(name)}</title>{STYLE}</head><body>
<p><a href="/">← все расшифровки</a></p>
<h1>{escape(name)}</h1>
<p>{link}<span id="status"></span> {stop} <a href="/t/{escape(name)}/raw">скачать .md</a></p>
<div class="cols">
<div class="main"><div id="text"></div></div>
<aside id="bb" hidden>
<h2>bb</h2>
<div id="bbstatus" class="muted"></div>
<div id="notes"></div>
<form id="ask" hidden>
<textarea id="question" name="question" rows="3" required placeholder="Вопрос по созвону (Ctrl/⌘+Enter — отправить)"></textarea>
<p><button>Спросить</button> <a class="muted" href="/t/{escape(name)}/bb">заметки .md</a></p>
<div id="askmsg" class="muted"></div>
</form>
</aside>
</div>
<script>const CFG = {cfg};</script>
<script>{SCRIPT}</script>
</body></html>"""


def notes_markdown(name: str, notes: list[dict]) -> str:
    """Заметки bb в Markdown для скачивания.

    Args:
        name: имя файла расшифровки.
        notes: заметки {"at", "who", "text"}.

    Returns:
        Текст Markdown.
    """
    who = {"bb": "bb", "you": "Вопрос", "system": "Ошибка"}
    parts = [f"# Подсказки bb: {name}\n"]
    for note in notes:
        clock = time.strftime("%H:%M", time.localtime(note["at"]))
        parts.append(f"**[{clock}] {who.get(note['who'], note['who'])}:**\n\n{note['text']}\n")
    return "\n".join(parts)

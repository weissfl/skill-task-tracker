"""Сборка снимков для чат-виджетов из трекера.

Использование:
  python generate.py morning     # задачи на сегодня + проверки к сроку
  python generate.py backlog
  python generate.py active
  python generate.py skills
  python generate.py all
  python generate.py tasks [--status ...] [--group <имя|id> ...] [--today]
                           [--include-done] [--has-check] [--has-deadline] [--filter "..."]
  python generate.py checks [--due] [--all-checks]
  любая команда принимает --viz-dir <путь>

Пути: каталог виджетов — аргумент --viz-dir, иначе env VIZ_DIR, иначе авто
(самый свежий подкаталог ZCODE_GEN_UI_OUTPUT_ROOT, с предупреждением);
ключ — env TRACKER_KEY, иначе tt_key на уровень выше скрипта.

Правила: данные только из API, кеша нет; JSON экранируется для inline-script;
шаблоны проверяются node --check только при изменении; снимок не пересобирается,
если не изменились ни данные, ни шаблон; выходы пишутся атомарно.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
API = os.environ.get("TRACKER_API", "http://127.0.0.1:8000")
KEY_PATH = os.environ.get("TRACKER_KEY") or os.path.join(ROOT, "tt_key")
VIZ = ""  # определяется в main(): --viz-dir > env VIZ_DIR > авто-поиск
OUT = os.path.join(BASE, "out")
STATE_PATH = os.path.join(OUT, ".build_state.json")
LOCK_PATH = os.path.join(BASE, ".build.lock")
STATE_VERSION = 1
HTTP_TIMEOUT = int(os.environ.get("TRACKER_TIMEOUT", "10"))
PAGE_SIZE = 200


def log(*args):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    print(*args)


def api_key():
    try:
        return open(KEY_PATH, encoding="utf-8-sig").read().strip()
    except OSError:
        raise SystemExit("Ключ не найден: " + KEY_PATH +
                         ". Укажите env TRACKER_KEY или положите tt_key в " + ROOT)


def resolve_viz(explicit):
    """Каталог виджетов: --viz-dir > env VIZ_DIR > самый свежий подкаталог корня."""
    if explicit:
        return explicit, "аргумент --viz-dir"
    env = os.environ.get("VIZ_DIR")
    if env:
        return env, "env VIZ_DIR"
    root = os.environ.get("ZCODE_GEN_UI_OUTPUT_ROOT") or os.path.join(
        os.path.expanduser("~"), ".zcode", "v2", "visualizations")
    if os.path.isdir(root):
        subs = [os.path.join(root, name) for name in os.listdir(root)
                if os.path.isdir(os.path.join(root, name))]
        if subs:
            newest = max(subs, key=os.path.getmtime)
            return newest, "авто: самый свежий каталог (может быть прошлая сессия)"
    raise SystemExit("Каталог визуализаций не определён. "
                     "Укажите --viz-dir <путь> или env VIZ_DIR.")


def api(path):
    last = None
    for attempt in range(2):
        req = urllib.request.Request(API + path,
                                     headers={"Authorization": "Bearer " + api_key()})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and attempt == 0:
                last = exc
                time.sleep(0.5)
                continue
            raise RuntimeError(f"{path}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt == 0:
                time.sleep(0.5)
    raise RuntimeError(f"{path}: {last}")


def api_all(path):
    out, offset = [], 0
    sep = "&" if "?" in path else "?"
    while True:
        chunk = api(f"{path}{sep}limit={PAGE_SIZE}&offset={offset}")
        out.extend(chunk)
        if len(chunk) < PAGE_SIZE:
            return out
        offset += PAGE_SIZE


def api_optional(path):
    try:
        return api(path)
    except RuntimeError as exc:
        log("предупреждение: " + str(exc))
        return []


def fetch_entities():
    jobs = {
        "tasks": lambda: api_all("/api/tasks?status=all"),
        "groups": lambda: api("/api/groups"),
        "checks": lambda: api_all("/api/checks"),
        "contacts": lambda: api_optional("/api/contacts"),
        "keys": lambda: api_optional("/api/keys"),
        "inbox": lambda: api_optional("/api/inbox"),
    }
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        return {name: future.result() for name, future in futures.items()}


def load_state():
    try:
        state = json.load(open(STATE_PATH, encoding="utf-8"))
        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise ValueError("version")
        if not isinstance(state.get("templates"), dict) or not isinstance(state.get("outputs"), dict):
            raise ValueError("shape")
        return state
    except (OSError, ValueError, TypeError, AttributeError):
        return {"version": STATE_VERSION, "templates": {}, "outputs": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, path)


def escape_for_script(data):
    text = json.dumps(data, ensure_ascii=False)
    return (text.replace("<", "\\u003c")
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029"))


def js_syntax_ok(state, template_name, content, digest):
    if state["templates"].get(template_name) == digest:
        return True
    if not shutil.which("node"):
        log("предупреждение: node не найден, JS шаблона не проверен")
        return True
    blocks = re.findall(r"<script[^>]*>(.*?)</script>", content, re.S)
    if not blocks:
        log("нет <script> в " + template_name)
        return False
    for block in blocks:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as handle:
            handle.write(block)
            tmp = handle.name
        try:
            rc = subprocess.call(["node", "--check", tmp])
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        if rc != 0:
            log("JS-синтаксис сломан: " + template_name)
            return False
    state["templates"][template_name] = digest
    return True


def signature(params, payload, template_digest):
    material = [json.dumps(params, sort_keys=True, ensure_ascii=False),
                json.dumps(payload, sort_keys=True, ensure_ascii=False),
                template_digest]
    return hashlib.sha256("|".join(material).encode("utf-8")).hexdigest()[:16]


def write_output(state, template_name, data_name, out_name, payload, params):
    out_path = os.path.join(VIZ, out_name)
    data_path = os.path.join(OUT, data_name)
    content = open(os.path.join(BASE, template_name), encoding="utf-8").read()
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    sig = signature(params, payload, digest)
    count = len(payload.get("tasks") or payload.get("checks") or [])
    if (state["outputs"].get(out_name) == sig
            and os.path.exists(out_path) and os.path.exists(data_path)):
        log(out_name + ": без изменений")
        return count
    if not js_syntax_ok(state, template_name, content, digest):
        raise SystemExit("сборка остановлена: " + template_name)
    write_atomic(data_path, json.dumps(payload, ensure_ascii=False, indent=2))
    fragment = content.replace("__DATA__", escape_for_script(payload))
    write_atomic(out_path, fragment)
    state["outputs"][out_name] = sig
    log(out_name + ": пересобран")
    return count


def group_path(groups, group):
    names, seen, cur = [], set(), group
    while cur and cur["id"] not in seen:
        seen.add(cur["id"])
        names.append(cur["name"])
        cur = groups.get(cur.get("parent_id"))
    return " › ".join(reversed(names))


def subtree_ids(groups, root_id):
    kids = {}
    for g in groups.values():
        kids.setdefault(g.get("parent_id"), []).append(g["id"])
    out = {root_id}
    stack = [root_id]
    while stack:
        for child in kids.get(stack.pop(), []):
            if child not in out:
                out.add(child)
                stack.append(child)
    return out


def resolve_assignee(value, key_names):
    if value is None:
        return ""
    text = str(value)
    if not text.startswith("key:"):
        return text
    try:
        key_id = int(text.split(":", 1)[1])
    except ValueError:
        return text
    return key_names.get(key_id, text)


def build_task_payload(entities, *, status="", group=None, today_only=False,
                       include_done=False, has_check=False, has_deadline=False,
                       filter_label="все", heading="Задачи", ids=None):
    groups = {g["id"]: g for g in entities["groups"]}
    contacts = {c["id"]: c for c in entities["contacts"]}
    key_names = {k["id"]: k["name"] for k in entities["keys"]}
    checks_by_task = {}
    for c in entities["checks"]:
        if c["status"] != "pending":
            continue
        checks_by_task.setdefault(c["task_id"], []).append({
            "id": c["id"], "question": c["question"],
            "check_at": c["check_at"], "status": c["status"]})
    group_ids = None
    if group:
        if group.isdigit():
            gid = int(group)
            roots = [gid] if gid in groups else []
        else:
            roots = [g["id"] for g in groups.values() if g["name"] == group]
        if not roots:
            raise SystemExit("Группа не найдена: " + group +
                             " (имя или числовой id)")
        if len(roots) > 1:
            raise SystemExit("Неоднозначная группа: " + group +
                             " — укажите id: " + ", ".join(map(str, roots)))
        group_ids = subtree_ids(groups, roots[0])
    today = datetime.date.today().isoformat()

    rows = []
    for t in entities["tasks"]:
        if status and t["status"] != status:
            continue
        if not status and not include_done and t["status"] == "done":
            continue
        if group_ids is not None and t.get("group_id") not in group_ids:
            continue
        if today_only and t.get("start_date") != today:
            continue
        if has_check and not checks_by_task.get(t["id"]):
            continue
        if has_deadline and not t.get("deadline"):
            continue
        g = groups.get(t.get("group_id"))
        c = contacts.get(g["owner_id"]) if g and g.get("owner_id") else None
        rows.append({
            "id": t["id"],
            "title": t["title"],
            "desc": t.get("description") or "",
            "group": group_path(groups, g) if g else "без группы",
            "owner": c["name"] if c else "—",
            "assignee": resolve_assignee(t.get("assignee") or t.get("created_by"), key_names),
            "status": t["status"],
            "position": t.get("position"),
            "start_date": t.get("start_date"),
            "deadline": t.get("deadline"),
            "checks": checks_by_task.get(t["id"], []),
        })
    if ids is not None:
        order = {tid: i for i, tid in enumerate(ids)}
        rows = [r for r in rows if r["id"] in order]
        rows.sort(key=lambda r: order[r["id"]])
    else:
        rows.sort(key=lambda x: (x["group"] == "без группы", x["group"],
                                 x["position"] if x["position"] is not None else 10**9, x["id"]))
    payload = {"heading": heading, "filter": filter_label,
               "updated": today, "tasks": rows}
    params = {"kind": "tasks", "status": status, "group": group, "today": today_only,
              "include_done": include_done, "has_check": has_check,
              "has_deadline": has_deadline, "filter": filter_label,
              "ids": list(ids) if ids is not None else None}
    return payload, params


def build_checks_payload(entities, due_only=False, include_answered=False, ids=None):
    groups = {g["id"]: g for g in entities["groups"]}
    tasks = {t["id"]: t for t in entities["tasks"]}
    now = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    rows = []
    id_order = {cid: i for i, cid in enumerate(ids)} if ids is not None else None
    for c in entities["checks"]:
        if not include_answered and c["status"] != "pending":
            continue
        if due_only and str(c["check_at"]) > now:
            continue
        if id_order is not None and c["id"] not in id_order:
            continue
        t = tasks.get(c["task_id"], {})
        g = groups.get(t.get("group_id"))
        rows.append({
            "id": c["id"], "task_id": c["task_id"], "question": c["question"],
            "check_at": c["check_at"],
            "status": c["status"],
            "task_title": t.get("title", ""),
            "group": group_path(groups, g) if g else "",
        })
    if id_order is not None:
        rows.sort(key=lambda r: id_order[r["id"]])
    payload = {"heading": "Проверки", "filter": "все" if include_answered else "ожидают ответа",
               "updated": datetime.date.today().isoformat(), "checks": rows}
    return payload, {"kind": "checks", "due": due_only, "all": include_answered,
                     "ids": list(ids) if ids is not None else None}


CURRENT_ENTITIES = {}


def job_tasks(**kwargs):
    payload, params = build_task_payload(CURRENT_ENTITIES, **kwargs)
    return "task-board.template.html", "tasks.json", "task-board.html", payload, params


def job_checks(due_only=False, include_answered=False, ids=None):
    payload, params = build_checks_payload(CURRENT_ENTITIES, due_only, include_answered, ids)
    return "check-cards.template.html", "checks.json", "checks.html", payload, params


def job_morning():
    inbox = CURRENT_ENTITIES.get("inbox") or {}
    if not isinstance(inbox, dict) or not inbox:
        return [job_tasks(today_only=True, filter_label="на сегодня"),
                job_checks(due_only=True)]
    task_ids, check_ids = [], []
    for section in ("starting_tasks", "overdue_tasks", "due_today_tasks"):
        for item in (inbox.get(section) or {}).get("items", []):
            if item["id"] not in task_ids:
                task_ids.append(item["id"])
    for item in (inbox.get("due_checks") or {}).get("items", []):
        check_ids.append(item["id"])
    return [job_tasks(ids=task_ids, filter_label="Inbox"),
            job_checks(ids=check_ids, include_answered=False)]


PRESETS = {
    "morning": job_morning,
    "backlog": lambda: [job_tasks(status="backlog", filter_label="бэклог")],
    "active": lambda: [job_tasks(status="active", filter_label="в работе")],
    "skills": lambda: [job_tasks(group="Skills", filter_label="Skills")],
    "all": lambda: [job_tasks(filter_label="все, кроме выполненных")],
}


def auto_label(status, group, today_only):
    status_text = {"backlog": "бэклог", "active": "в работе", "done": "выполнено"}.get(status, "все")
    parts = [status_text]
    if group:
        parts.append(group)
    if today_only:
        parts.append("на сегодня")
    return " · ".join(parts)


def acquire_lock():
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return True
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(LOCK_PATH)
        except OSError:
            age = 0
        if age > 120:
            os.remove(LOCK_PATH)
            return acquire_lock()
        log("сборка уже идёт (lock), выходим")
        return False


def release_lock():
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def main():
    global CURRENT_ENTITIES
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["morning", "backlog", "active", "skills",
                                         "all", "tasks", "checks"])
    parser.add_argument("--status", default="")
    parser.add_argument("--group", default="", help="имя группы или её числовой id")
    parser.add_argument("--today", action="store_true")
    parser.add_argument("--include-done", action="store_true")
    parser.add_argument("--has-check", action="store_true")
    parser.add_argument("--has-deadline", action="store_true")
    parser.add_argument("--due", action="store_true")
    parser.add_argument("--all-checks", action="store_true", help="включая уже отвеченные проверки")
    parser.add_argument("--filter", default=None)
    parser.add_argument("--viz-dir", default=None,
                        help="каталог визуализаций текущей сессии; иначе env VIZ_DIR, иначе авто")
    args = parser.parse_args()

    global VIZ
    VIZ, viz_src = resolve_viz(args.viz_dir)
    log("конфиг: API=" + API + " | VIZ=" + VIZ + " (" + viz_src +
        ") | ключ=" + KEY_PATH)
    os.makedirs(VIZ, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    if not acquire_lock():
        return
    try:
        CURRENT_ENTITIES = fetch_entities()

        if args.kind == "tasks":
            label = args.filter or auto_label(args.status, args.group, args.today)
            jobs = [job_tasks(status=args.status, group=args.group or None,
                              today_only=args.today, include_done=args.include_done,
                              has_check=args.has_check, has_deadline=args.has_deadline,
                              filter_label=label)]
        elif args.kind == "checks":
            jobs = [job_checks(due_only=args.due, include_answered=args.all_checks)]
        else:
            jobs = PRESETS[args.kind]()

        state = load_state()
        counts = []
        for template, data_name, out_name, payload, params in jobs:
            counts.append((out_name, write_output(state, template, data_name,
                                                  out_name, payload, params)))
        save_state(state)
        log(args.kind + " | " + ", ".join(out + ": " + str(n) for out, n in counts))
    finally:
        release_lock()


if __name__ == "__main__":
    main()

from pathlib import Path
from contextlib import closing
import json
from datetime import datetime, timezone
import re
import uuid
import shutil
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.auth import hash_password, verify_password
from app.db import get_conn, init_db
from app.engine import QuizEngine
from app import attempt_state
from app.parser_qti import load_qti_bank
from app.selector import build_test, largest_remainder_counts
from app.version import PRODUCT_NAME, __version__, version_info

app = FastAPI(title=PRODUCT_NAME, version=__version__)
init_db()
print(f"{PRODUCT_NAME} {__version__} starting")

BASE_DIR = Path(__file__).resolve().parent
QTI_DIR = BASE_DIR / "qti"

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

def history_datetime(value):
    if not value:
        return "Unknown"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return value
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return f"{dt:%b} {dt.day}, {dt:%Y %H:%M}" + (" UTC" if dt.tzinfo is not None else "")

templates.env.filters["history_datetime"] = history_datetime


SESSIONS = {}
SESSION_INDEX = {}


def current_session(request: Request):
    token = request.cookies.get("token")
    if not token:
        return None, None
    return token, SESSIONS.get(token)


def session_user(request: Request):
    _, session = current_session(request)
    return session if isinstance(session, dict) else None


def account_context(request: Request):
    request.state.account = session_user(request)
    return {}


templates.context_processors.append(account_context)


def redirect_to_login():
    return RedirectResponse(url="/login", status_code=303)


def is_admin(session):
    return isinstance(session, dict) and session.get("role") == "admin"


def user_count():
    conn = get_conn()
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    return count


@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    session = session_user(request)
    if session:
        with closing(get_conn()) as conn:
            unfinished = conn.execute("SELECT 1 FROM active_attempts WHERE username=?", (session["username"],)).fetchone() is not None
        return templates.TemplateResponse(
            request,
            "home.html",
            {
                "unfinished": unfinished,
                "request": request,
                "username": session.get("username", "unknown"),
                "display_name": session.get("display_name") or session.get("username", "unknown"),
                "is_admin": is_admin(session),
                "version": __version__,
            },
        )
    if user_count() == 0:
        return RedirectResponse(url="/setup", status_code=303)
    return RedirectResponse(url="/login", status_code=303)


@app.get("/version")
def version_endpoint():
    return version_info()


@app.get("/v1/version")
def version_endpoint_v1():
    return version_info()


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = "", recovery: bool = False):
    if user_count() == 0:
        return RedirectResponse(url="/setup", status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"request": request, "error": error, "recovery": recovery, "version": __version__}
    )


@app.post("/auth/login")
def auth_login(username: str = Form(...), password: str = Form(...), recovery: bool = Form(False)):
    username = username.strip()
    conn = get_conn()
    row = conn.execute(
        "SELECT username, password, display_name, role, theme FROM users WHERE username=?",
        (username,),
    ).fetchone()
    if not row or not verify_password(password, row["password"]):
        conn.close()
        return RedirectResponse(url="/login?error=Invalid+username+or+password" + ("&recovery=1" if recovery else ""), status_code=303)

    # Upgrade old plaintext development passwords after a successful login.
    if not row["password"].startswith("pbkdf2_sha256$"):
        conn.execute("UPDATE users SET password=? WHERE username=?", (hash_password(password), username))
        conn.commit()
    conn.close()

    token = str(uuid.uuid4())
    SESSIONS[token] = {
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"] or "user",
        "theme": row["theme"] or "light",
    }
    with closing(get_conn()) as conn:
        unfinished = conn.execute("SELECT 1 FROM active_attempts WHERE username=?", (username,)).fetchone()
    response = RedirectResponse(url="/attempt/recovery" if unfinished else "/", status_code=303)
    response.set_cookie(key="token", value=token, httponly=True, samesite="lax")
    return response


@app.post("/logout")
def logout(request: Request):
    token, _ = current_session(request)
    if token:
        SESSIONS.pop(token, None)
        SESSION_INDEX.pop(token, None)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie("token")
    return response


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, error: str = ""):
    if user_count() == 0:
        return RedirectResponse(url="/setup", status_code=303)
    return templates.TemplateResponse(
        request, "register.html", {"request": request, "error": error, "version": __version__}
    )


@app.post("/register")
def register_profile(
    username: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    confirm_password: str = Form(...),
    theme: str = Form("light"),
):
    username = username.strip()
    display_name = display_name.strip() or username
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username):
        return RedirectResponse(url="/register?error=Use+3-40+letters,+numbers,+dots,+dashes,+or+underscores", status_code=303)
    if password != confirm_password:
        return RedirectResponse(url="/register?error=Passwords+do+not+match", status_code=303)
    try:
        password_hash = hash_password(password)
    except ValueError as exc:
        from urllib.parse import quote_plus
        return RedirectResponse(url=f"/register?error={quote_plus(str(exc))}", status_code=303)
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO users (username, password, display_name, role, theme, created_at) VALUES (?, ?, ?, 'user', ?, ?)",
            (username, password_hash, display_name, theme if theme in {'light','dark'} else 'light', datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    except Exception:
        conn.close()
        return RedirectResponse(url="/register?error=That+username+already+exists", status_code=303)
    conn.close()
    return RedirectResponse(url="/login", status_code=303)


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, message: str = "", error: str = ""):
    session = session_user(request)
    if not session:
        return redirect_to_login()
    return templates.TemplateResponse(
        request, "profile.html", {"request": request, "user": session, "message": message, "error": error, "version": __version__}
    )


@app.post("/profile")
def profile_update(
    request: Request,
    display_name: str = Form(...),
    theme: str = Form("light"),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
):
    token, session = current_session(request)
    if not token or not isinstance(session, dict):
        return redirect_to_login()
    display_name = display_name.strip() or session["username"]
    theme = theme if theme in {"light", "dark"} else "light"
    conn = get_conn()
    if new_password:
        if new_password != confirm_password:
            conn.close()
            return RedirectResponse(url="/profile?error=Passwords+do+not+match", status_code=303)
        try:
            password_hash = hash_password(new_password)
        except ValueError as exc:
            from urllib.parse import quote_plus
            conn.close()
            return RedirectResponse(url=f"/profile?error={quote_plus(str(exc))}", status_code=303)
        conn.execute("UPDATE users SET display_name=?, theme=?, password=? WHERE username=?",
                     (display_name, theme, password_hash, session["username"]))
    else:
        conn.execute("UPDATE users SET display_name=?, theme=? WHERE username=?",
                     (display_name, theme, session["username"]))
    conn.commit(); conn.close()
    session["display_name"] = display_name
    session["theme"] = theme
    return RedirectResponse(url="/profile?message=Profile+updated", status_code=303)


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1]


def inspect_qti_xml(data: bytes):
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML: {exc}") from exc

    if local_name(root.tag) != "assessmentTest":
        raise ValueError("The root element must be assessmentTest.")

    quiz_id = root.attrib.get("identifier", "").strip()
    title = root.attrib.get("title", "").strip()
    if not quiz_id:
        raise ValueError("assessmentTest is missing its identifier attribute.")
    if not title:
        raise ValueError("assessmentTest is missing its title attribute.")

    supported = 0
    problems = []
    for item in (elem for elem in root.iter() if local_name(elem.tag) == "assessmentItem"):
        qid = item.attrib.get("identifier", "unknown")
        prompt = next((elem for elem in item.iter() if local_name(elem.tag) == "prompt"), None)
        choices = [elem for elem in item.iter() if local_name(elem.tag) == "simpleChoice"]
        correct_values = [
            (elem.text or "").strip()
            for parent in item.iter()
            if local_name(parent.tag) == "correctResponse"
            for elem in parent.iter()
            if local_name(elem.tag) == "value" and (elem.text or "").strip()
        ]
        choice_ids = {choice.attrib.get("identifier") for choice in choices}

        if prompt is None or not " ".join(prompt.itertext()).strip():
            problems.append(f"{qid}: missing prompt")
        elif len(choices) < 2:
            problems.append(f"{qid}: fewer than two choices")
        elif not correct_values:
            problems.append(f"{qid}: has no correct answer")
        elif any(value not in choice_ids for value in correct_values):
            problems.append(f"{qid}: correct answer does not match a choice")
        else:
            supported += 1

    if supported == 0:
        detail = "; ".join(problems[:5])
        raise ValueError("No supported choice questions were found." + (f" {detail}" if detail else ""))

    return quiz_id, title, supported, problems


def safe_quiz_filename(quiz_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", quiz_id).strip(".-")
    if not safe_id:
        safe_id = uuid.uuid4().hex
    return f"{safe_id}.xml"




def require_admin(request: Request):
    session = session_user(request)
    return session if is_admin(session) else None


def bank_record(quiz_id: str):
    conn = get_conn()
    row = conn.execute(
        "SELECT id, title, filename FROM quizzes WHERE id=?",
        (quiz_id,),
    ).fetchone()
    conn.close()
    return row


def bank_records():
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, title, filename FROM quizzes ORDER BY title COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return rows


def bank_path_from_record(row):
    if row is None:
        return None
    path = (QTI_DIR / row["filename"]).resolve()
    try:
        path.relative_to(QTI_DIR.resolve())
    except ValueError:
        return None
    return path


def bank_question_summary(quiz_id: str):
    row = bank_record(quiz_id)
    path = bank_path_from_record(row)
    if row is None or path is None or not path.exists():
        return row, []
    bank = load_qti_bank(path)
    return row, bank.questions


def validate_identifier(value: str, *, field_name: str = "Identifier") -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value):
        raise ValueError(
            f"{field_name} must begin with a letter or number and use only "
            "letters, numbers, dots, dashes, or underscores."
        )
    return value


def generate_question_identifier(existing_ids: set[str]) -> str:
    """Return a compact QST###### identifier that is unique in one bank."""
    import secrets
    for _ in range(1000):
        candidate = f"QST{secrets.randbelow(1_000_000):06d}"
        if candidate not in existing_ids:
            return candidate
    raise ValueError("Could not generate a unique question identifier.")


def root_metadata(root) -> dict[str, str]:
    values = {}
    for field in (e for e in root.iter() if local_name(e.tag) == "qtiMetadataField"):
        label = next((c for c in field if local_name(c.tag) == "fieldLabel"), None)
        entry = next((c for c in field if local_name(c.tag) == "fieldEntry"), None)
        if label is not None and entry is not None and (label.text or "").strip():
            values[(label.text or "").strip()] = (entry.text or "").strip()
    return values


def set_root_metadata(root, label: str, value: str):
    metadata = next((c for c in root if local_name(c.tag) == "qtiMetadata"), None)
    if metadata is None:
        metadata = ET.Element("qtiMetadata")
        root.insert(0, metadata)
    for field in (e for e in metadata if local_name(e.tag) == "qtiMetadataField"):
        label_elem = next((c for c in field if local_name(c.tag) == "fieldLabel"), None)
        if label_elem is not None and (label_elem.text or "").strip() == label:
            entry = next((c for c in field if local_name(c.tag) == "fieldEntry"), None)
            if entry is None:
                entry = ET.SubElement(field, "fieldEntry")
            entry.text = value.strip()
            return
    field = ET.SubElement(metadata, "qtiMetadataField")
    ET.SubElement(field, "fieldLabel").text = label
    ET.SubElement(field, "fieldEntry").text = value.strip()


def read_taxonomy(root) -> list[dict]:
    taxonomy = next((e for e in root if local_name(e.tag) == "scholariusTaxonomy"), None)
    if taxonomy is None:
        return []
    result = []
    for domain in taxonomy:
        if local_name(domain.tag) != "domain":
            continue
        name = (domain.attrib.get("name") or "").strip()
        if not name:
            continue
        subjects = [(s.attrib.get("name") or "").strip() for s in domain if local_name(s.tag) == "subject"]
        result.append({"name": name, "subjects": [x for x in subjects if x]})
    return result


def write_taxonomy(root, domains: list[dict]):
    for child in list(root):
        if local_name(child.tag) == "scholariusTaxonomy":
            root.remove(child)
    taxonomy = ET.SubElement(root, "scholariusTaxonomy")
    for domain in domains:
        d = ET.SubElement(taxonomy, "domain", {"name": domain["name"]})
        for subject in domain.get("subjects", []):
            ET.SubElement(d, "subject", {"name": subject})


def create_empty_qti_bank(quiz_id: str, title: str, description: str = "") -> ET.ElementTree:
    root = ET.Element("assessmentTest", {"identifier": quiz_id, "title": title})
    metadata = ET.SubElement(root, "qtiMetadata")
    if description.strip():
        field = ET.SubElement(metadata, "qtiMetadataField")
        ET.SubElement(field, "fieldLabel").text = "description"
        ET.SubElement(field, "fieldEntry").text = description.strip()
    test_part = ET.SubElement(root, "testPart", {"identifier": f"{quiz_id}-part"})
    ET.SubElement(
        test_part,
        "assessmentSection",
        {"identifier": f"{quiz_id}-section", "title": title},
    )
    return ET.ElementTree(root)


def qti_section(root):
    section = next((e for e in root.iter() if local_name(e.tag) == "assessmentSection"), None)
    if section is not None:
        return section
    test_part = next((e for e in root.iter() if local_name(e.tag) == "testPart"), None)
    if test_part is None:
        test_part = ET.SubElement(root, "testPart", {"identifier": "part-1"})
    return ET.SubElement(test_part, "assessmentSection", {"identifier": "section-1"})


def metadata_field(parent, label: str, value: str):
    if not value.strip():
        return
    metadata = ET.SubElement(parent, "qtiMetadata")
    field = ET.SubElement(metadata, "qtiMetadataField")
    ET.SubElement(field, "fieldLabel").text = label
    ET.SubElement(field, "fieldEntry").text = value.strip()


def append_qti_question(
    tree: ET.ElementTree,
    *,
    qid: str,
    prompt: str,
    choices: list[str],
    correct_indices: list[int],
    question_type: str = "single-choice",
    domain: str = "",
    objective: str = "",
    explanation: str = "",
):
    root = tree.getroot()
    existing_ids = {
        e.attrib.get("identifier")
        for e in root.iter()
        if local_name(e.tag) == "assessmentItem"
    }
    if qid in existing_ids:
        raise ValueError(f"Question identifier '{qid}' already exists in this bank.")

    if question_type not in {"true-false", "single-choice", "multiple-choice"}:
        raise ValueError("Unsupported question type.")
    if not correct_indices:
        raise ValueError("Select at least one correct answer.")
    if question_type == "multiple-choice" and len(correct_indices) < 2:
        raise ValueError("Select-two-or-more questions require at least two correct answers.")
    if question_type != "multiple-choice" and len(correct_indices) != 1:
        raise ValueError("This question type requires exactly one correct answer.")

    item = ET.SubElement(
        qti_section(root),
        "assessmentItem",
        {"identifier": qid, "title": qid, "adaptive": "false", "timeDependent": "false"},
    )
    multiple = question_type == "multiple-choice"
    response = ET.SubElement(
        item,
        "responseDeclaration",
        {"identifier": "RESPONSE", "cardinality": "multiple" if multiple else "single", "baseType": "identifier"},
    )
    correct_response = ET.SubElement(response, "correctResponse")
    for index in correct_indices:
        ET.SubElement(correct_response, "value").text = f"C{index + 1}"

    if domain.strip():
        metadata_field(item, "domain", domain)
    if objective.strip():
        metadata_field(item, "objective", objective)
    metadata_field(item, "question_type", question_type)
    metadata_field(item, "status", "active")
    metadata_field(item, "explanation", explanation)

    body = ET.SubElement(item, "itemBody")
    interaction = ET.SubElement(
        body,
        "choiceInteraction",
        {
            "responseIdentifier": "RESPONSE",
            "maxChoices": str(len(correct_indices)) if multiple else "1",
            "shuffle": "false",
        },
    )
    ET.SubElement(interaction, "prompt").text = prompt.strip()
    for index, choice in enumerate(choices, start=1):
        ET.SubElement(interaction, "simpleChoice", {"identifier": f"C{index}"}).text = choice.strip()


def write_qti_tree(tree: ET.ElementTree, destination: Path):
    """Safely replace the authoritative QTI file and retain one backup."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(tree, space="  ")
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    backup = destination.with_suffix(destination.suffix + ".bak")
    tree.write(temporary, encoding="utf-8", xml_declaration=True)
    # Refuse to replace a good bank with malformed output.
    ET.parse(temporary)
    if destination.exists():
        shutil.copy2(destination, backup)
    temporary.replace(destination)


def find_qti_item(root, qid: str):
    return next((e for e in root.iter() if local_name(e.tag) == "assessmentItem" and e.attrib.get("identifier") == qid), None)


def set_item_metadata(item, label: str, value: str):
    fields = [e for e in item.iter() if local_name(e.tag) == "qtiMetadataField"]
    for field in fields:
        label_elem = next((c for c in field if local_name(c.tag) == "fieldLabel"), None)
        if label_elem is not None and (label_elem.text or "").strip() == label:
            entry = next((c for c in field if local_name(c.tag) == "fieldEntry"), None)
            if entry is None:
                entry = ET.SubElement(field, "fieldEntry")
            entry.text = value.strip()
            return
    metadata = next((c for c in item if local_name(c.tag) == "qtiMetadata"), None)
    if metadata is None:
        metadata = ET.SubElement(item, "qtiMetadata")
    field = ET.SubElement(metadata, "qtiMetadataField")
    ET.SubElement(field, "fieldLabel").text = label
    ET.SubElement(field, "fieldEntry").text = value.strip()


def update_qti_question(path: Path, qid: str, *, prompt: str, choices: list[str], correct_indices: list[int], question_type: str, domain: str, objective: str, status: str, explanation: str):
    tree = ET.parse(path)
    item = find_qti_item(tree.getroot(), qid)
    if item is None:
        raise ValueError("Question not found.")
    if question_type not in {"true-false", "single-choice", "multiple-choice"}:
        raise ValueError("Unsupported question type.")
    if not correct_indices:
        raise ValueError("Select at least one correct answer.")
    if question_type == "multiple-choice" and len(correct_indices) < 2:
        raise ValueError("Select-two-or-more questions require at least two correct answers.")
    if question_type != "multiple-choice" and len(correct_indices) != 1:
        raise ValueError("This question type requires exactly one correct answer.")

    prompt_elem = next((e for e in item.iter() if local_name(e.tag) == "prompt"), None)
    choice_elems = [e for e in item.iter() if local_name(e.tag) == "simpleChoice"]
    if prompt_elem is None or len(choice_elems) < 2:
        raise ValueError("This question uses a QTI structure the current editor cannot safely modify.")
    if len(choices) != len(choice_elems):
        raise ValueError("The number of answer choices cannot be changed in this editor yet.")
    if any(index < 0 or index >= len(choice_elems) for index in correct_indices):
        raise ValueError("A selected correct answer does not identify a supplied choice.")

    prompt_elem.text = prompt.strip()
    for elem, text in zip(choice_elems, choices):
        elem.text = text.strip()

    response = next((e for e in item.iter() if local_name(e.tag) == "responseDeclaration"), None)
    correct_response = next((e for e in item.iter() if local_name(e.tag) == "correctResponse"), None)
    interaction = next((e for e in item.iter() if local_name(e.tag) == "choiceInteraction"), None)
    if response is None or correct_response is None or interaction is None:
        raise ValueError("The correct-answer declaration could not be updated safely.")
    response.set("cardinality", "multiple" if question_type == "multiple-choice" else "single")
    interaction.set("maxChoices", str(len(correct_indices)) if question_type == "multiple-choice" else "1")
    for child in list(correct_response):
        if local_name(child.tag) == "value":
            correct_response.remove(child)
    for index in correct_indices:
        identifier = choice_elems[index].attrib.get("identifier")
        if not identifier:
            raise ValueError("A choice is missing its identifier.")
        ET.SubElement(correct_response, "value").text = identifier

    set_item_metadata(item, "question_type", question_type)
    set_item_metadata(item, "domain", domain)
    set_item_metadata(item, "objective", objective)
    set_item_metadata(item, "status", status)
    set_item_metadata(item, "explanation", explanation)
    write_qti_tree(tree, path)


def delete_qti_question(path: Path, qid: str) -> bool:
    tree = ET.parse(path)
    root = tree.getroot()
    for parent in root.iter():
        for child in list(parent):
            if local_name(child.tag) == "assessmentItem" and child.attrib.get("identifier") == qid:
                parent.remove(child)
                write_qti_tree(tree, path)
                return True
    return False


@app.get("/qb-manage", response_class=HTMLResponse)
def qb_manage_page(request: Request, message: str = "", error: str = ""):
    session = session_user(request)
    if not is_admin(session):
        return HTMLResponse(
            "<h2>Administrator access required</h2><a href='/'>Home</a>",
            status_code=403,
        )
    return templates.TemplateResponse(
        request,
        "qb_manage.html",
        {
            "request": request,
            "message": message,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.get("/qb-manage/list", response_class=HTMLResponse)
def qb_list_page(request: Request, message: str = "", error: str = ""):
    session = session_user(request)
    if not is_admin(session):
        return HTMLResponse(
            "<h2>Administrator access required</h2><a href='/'>Home</a>",
            status_code=403,
        )
    conn = get_conn()
    quizzes = conn.execute(
        """
        SELECT id, title, filename
        FROM quizzes
        ORDER BY title COLLATE NOCASE
        """
    ).fetchall()
    conn.close()
    return templates.TemplateResponse(
        request,
        "qb_list.html",
        {
            "request": request,
            "quizzes": quizzes,
            "message": message,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.post("/qb-manage/bank/{quiz_id}/delete")
def qb_delete_bank(request: Request, quiz_id: str):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id)
    path = bank_path_from_record(row)
    if row is None:
        return RedirectResponse(
            url="/qb-manage/list?error=" + quote_plus("Question bank not found."),
            status_code=303,
        )
    conn = get_conn()
    try:
        conn.execute("DELETE FROM quizzes WHERE id=?", (quiz_id,))
        conn.commit()
    finally:
        conn.close()
    if path and path.exists():
        path.unlink()
    backup = path.with_suffix(path.suffix + ".bak") if path else None
    if backup and backup.exists():
        backup.unlink()
    return RedirectResponse(
        url="/qb-manage/list?message=" + quote_plus(f"Question bank '{row['title']}' deleted."),
        status_code=303,
    )


@app.get("/qb-manage/import", response_class=HTMLResponse)
def qb_import_page(request: Request, error: str = ""):
    session = session_user(request)
    if not is_admin(session):
        return HTMLResponse(
            "<h2>Administrator access required</h2><a href='/'>Home</a>",
            status_code=403,
        )
    return templates.TemplateResponse(
        request,
        "qb_import.html",
        {
            "request": request,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


def render_qb_placeholder(
    request: Request,
    *,
    title: str,
    description: str,
    symbol: str,
):
    session = session_user(request)
    if not is_admin(session):
        return HTMLResponse(
            "<h2>Administrator access required</h2><a href='/'>Home</a>",
            status_code=403,
        )
    return templates.TemplateResponse(
        request,
        "qb_placeholder.html",
        {
            "request": request,
            "title": title,
            "description": description,
            "symbol": symbol,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.get("/qb-manage/export", response_class=HTMLResponse)
def qb_export_page(request: Request, error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    return templates.TemplateResponse(
        request,
        "qb_export.html",
        {
            "request": request,
            "quizzes": bank_records(),
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.get("/qb-manage/export/{quiz_id}")
def qb_export_download(request: Request, quiz_id: str):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id)
    path = bank_path_from_record(row)
    if row is None or path is None or not path.exists():
        return RedirectResponse(
            url="/qb-manage/export?error=" + quote_plus("The selected bank file could not be found."),
            status_code=303,
        )
    return FileResponse(
        path,
        media_type="application/xml",
        filename=safe_quiz_filename(row["id"]),
    )


@app.get("/qb-manage/create", response_class=HTMLResponse)
def qb_create_page(request: Request, error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    return templates.TemplateResponse(
        request,
        "qb_create.html",
        {
            "request": request,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.post("/qb-manage/create")
def qb_create_bank(
    request: Request,
    identifier: str = Form(...),
    title: str = Form(...),
    description: str = Form(""),
):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    try:
        quiz_id = validate_identifier(identifier, field_name="Bank identifier")
        title = title.strip()
        if not title:
            raise ValueError("Bank title is required.")
        filename = safe_quiz_filename(quiz_id)
        destination = QTI_DIR / filename
        conn = get_conn()
        existing = conn.execute("SELECT id FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if existing:
            conn.close()
            raise ValueError(f"A question bank with identifier '{quiz_id}' already exists.")
        tree = create_empty_qti_bank(quiz_id, title, description)
        write_qti_tree(tree, destination)
        conn.execute(
            "INSERT INTO quizzes (id, title, filename) VALUES (?, ?, ?)",
            (quiz_id, title, filename),
        )
        conn.commit()
        conn.close()
    except ValueError as exc:
        return RedirectResponse(
            url="/qb-manage/create?error=" + quote_plus(str(exc)),
            status_code=303,
        )
    return RedirectResponse(
        url=f"/qb-manage/edit/{quiz_id}?message=" + quote_plus("Question bank created. Add the first question when ready."),
        status_code=303,
    )


@app.get("/qb-manage/edit", response_class=HTMLResponse)
def qb_edit_page(request: Request, error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    return templates.TemplateResponse(
        request,
        "qb_edit_select.html",
        {
            "request": request,
            "quizzes": bank_records(),
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.get("/qb-manage/edit/{quiz_id}", response_class=HTMLResponse)
def qb_edit_bank(request: Request, quiz_id: str, message: str = "", error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row, questions = bank_question_summary(quiz_id)
    if row is None:
        return RedirectResponse(
            url="/qb-manage/edit?error=" + quote_plus("Question bank not found."),
            status_code=303,
        )
    return templates.TemplateResponse(
        request,
        "qb_editor.html",
        {
            "request": request,
            "bank": row,
            "questions": questions,
            "message": message,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.get("/qb-manage/edit/{quiz_id}/details", response_class=HTMLResponse)
def qb_edit_bank_details_page(request: Request, quiz_id: str, message: str = "", error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id); path = bank_path_from_record(row)
    if row is None or path is None or not path.exists():
        return RedirectResponse(url="/qb-manage/edit", status_code=303)
    tree = ET.parse(path); root = tree.getroot()
    return templates.TemplateResponse(request, "qb_bank_header.html", {
        "request": request, "bank": row, "metadata": root_metadata(root),
        "message": message, "error": error, "is_admin": True, "version": __version__,
    })


@app.post("/qb-manage/edit/{quiz_id}/details")
def qb_edit_bank_details_save(
    request: Request, quiz_id: str, title: str = Form(...), author: str = Form(""),
    passing_score: str = Form(""), points: str = Form(""), bank_version: str = Form("1.0"),
):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id); path = bank_path_from_record(row)
    try:
        if row is None or path is None or not path.exists():
            raise ValueError("Question bank file could not be found.")
        title = title.strip()
        if not title:
            raise ValueError("Title is required.")
        tree = ET.parse(path); root = tree.getroot(); root.set("title", title)
        for label, value in {"author": author, "passing_score": passing_score, "points": points, "bank_version": bank_version}.items():
            set_root_metadata(root, label, value)
        section = next((e for e in root.iter() if local_name(e.tag) == "assessmentSection"), None)
        if section is not None: section.set("title", title)
        write_qti_tree(tree, path)
        conn = get_conn(); conn.execute("UPDATE quizzes SET title=? WHERE id=?", (title, quiz_id)); conn.commit(); conn.close()
    except (ValueError, ET.ParseError) as exc:
        return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}/details?error=" + quote_plus(str(exc)), status_code=303)
    return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}/details?message=" + quote_plus("Bank header saved to XML."), status_code=303)


@app.get("/qb-manage/edit/{quiz_id}/taxonomy", response_class=HTMLResponse)
def qb_taxonomy_page(request: Request, quiz_id: str, message: str = "", error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id); path = bank_path_from_record(row)
    if row is None or path is None or not path.exists():
        return RedirectResponse(url="/qb-manage/edit", status_code=303)
    tree = ET.parse(path)
    return templates.TemplateResponse(request, "qb_taxonomy.html", {
        "request": request, "bank": row, "domains": read_taxonomy(tree.getroot()),
        "message": message, "error": error, "is_admin": True, "version": __version__,
    })


@app.post("/qb-manage/edit/{quiz_id}/taxonomy")
async def qb_taxonomy_save(request: Request, quiz_id: str):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id); path = bank_path_from_record(row)
    try:
        if row is None or path is None or not path.exists():
            raise ValueError("Question bank file could not be found.")
        form = await request.form()
        raw = str(form.get("taxonomy", ""))
        domains = []
        seen = set()
        for line in raw.splitlines():
            line = line.strip()
            if not line: continue
            parts = [part.strip() for part in line.split("|", 1)]
            name = parts[0]
            key = name.casefold()
            if key in seen: raise ValueError(f"Duplicate domain: {name}")
            seen.add(key)
            subjects = []
            if len(parts) == 2:
                subject_seen = set()
                for subject in (x.strip() for x in parts[1].split(",")):
                    if not subject: continue
                    skey = subject.casefold()
                    if skey not in subject_seen:
                        subjects.append(subject); subject_seen.add(skey)
            domains.append({"name": name, "subjects": subjects})
        tree = ET.parse(path); write_taxonomy(tree.getroot(), domains); write_qti_tree(tree, path)
    except (ValueError, ET.ParseError) as exc:
        return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}/taxonomy?error=" + quote_plus(str(exc)), status_code=303)
    return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}/taxonomy?message=" + quote_plus("Domains and subjects saved to XML."), status_code=303)


@app.get("/qb-manage/edit/{quiz_id}/questions/new", response_class=HTMLResponse)
def qb_new_question_page(request: Request, quiz_id: str, error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id)
    if row is None:
        return RedirectResponse(url="/qb-manage/edit", status_code=303)
    taxonomy = read_taxonomy(ET.parse(bank_path_from_record(row)).getroot())
    return templates.TemplateResponse(
        request,
        "qb_question_new.html",
        {
            "request": request,
            "bank": row,
            "taxonomy": taxonomy,
            "error": error,
            "is_admin": True,
            "version": __version__,
        },
    )


@app.post("/qb-manage/edit/{quiz_id}/questions/new")
def qb_add_question(
    request: Request,
    quiz_id: str,
    prompt: str = Form(...),
    choice_a: str = Form(...),
    choice_b: str = Form(...),
    choice_c: str = Form(""),
    choice_d: str = Form(""),
    question_type: str = Form("single-choice"),
    correct_choice: int = Form(0),
    correct_choices: list[int] = Form([]),
    domain: str = Form(""),
    objective: str = Form(""),
    explanation: str = Form(""),
):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id)
    path = bank_path_from_record(row)
    try:
        if row is None or path is None or not path.exists():
            raise ValueError("Question bank file could not be found.")
        tree = ET.parse(path)
        existing_ids = {e.attrib.get("identifier") for e in tree.getroot().iter() if local_name(e.tag) == "assessmentItem"}
        qid = generate_question_identifier(existing_ids)
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Question text is required.")
        choices = [choice_a.strip(), choice_b.strip()]
        choices.extend(c.strip() for c in (choice_c, choice_d) if c.strip())
        if any(not c for c in choices[:2]):
            raise ValueError("At least choices A and B are required.")
        selected = correct_choices if question_type == "multiple-choice" else [correct_choice]
        correct_indices = sorted({value - 1 for value in selected if 1 <= value <= len(choices)})
        append_qti_question(
            tree,
            qid=qid,
            prompt=prompt,
            choices=choices,
            correct_indices=correct_indices,
            question_type=question_type,
            domain=domain,
            objective=objective,
            explanation=explanation,
        )
        write_qti_tree(tree, path)
    except (ValueError, ET.ParseError) as exc:
        return RedirectResponse(
            url=f"/qb-manage/edit/{quiz_id}/questions/new?error=" + quote_plus(str(exc)),
            status_code=303,
        )
    return RedirectResponse(
        url=f"/qb-manage/edit/{quiz_id}?message=" + quote_plus(f"Question '{qid}' added."),
        status_code=303,
    )


@app.get("/qb-manage/edit/{quiz_id}/questions/{question_id}", response_class=HTMLResponse)
def qb_edit_question_page(request: Request, quiz_id: str, question_id: str, error: str = ""):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row, questions = bank_question_summary(quiz_id)
    question = next((q for q in questions if q.qid == question_id), None)
    if row is None or question is None:
        return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}?error=" + quote_plus("Question not found."), status_code=303)
    taxonomy = read_taxonomy(ET.parse(bank_path_from_record(row)).getroot())
    return templates.TemplateResponse(request, "qb_question_edit.html", {
        "request": request, "bank": row, "question": question, "taxonomy": taxonomy, "error": error,
        "is_admin": True, "version": __version__,
    })


@app.post("/qb-manage/edit/{quiz_id}/questions/{question_id}")
def qb_edit_question_save(
    request: Request, quiz_id: str, question_id: str,
    prompt: str = Form(...), choice_a: str = Form(...), choice_b: str = Form(...),
    choice_c: str = Form(""), choice_d: str = Form(""),
    question_type: str = Form("single-choice"), correct_choice: int = Form(0),
    correct_choices: list[int] = Form([]),
    domain: str = Form(""), objective: str = Form(""), status: str = Form("active"),
    explanation: str = Form(""),
):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id); path = bank_path_from_record(row)
    try:
        if row is None or path is None or not path.exists():
            raise ValueError("Question bank file could not be found.")
        choices = [choice_a.strip(), choice_b.strip()]
        choices.extend(c.strip() for c in (choice_c, choice_d) if c.strip())
        if not prompt.strip() or any(not c for c in choices[:2]):
            raise ValueError("Question text and at least two choices are required.")
        selected = correct_choices if question_type == "multiple-choice" else [correct_choice]
        correct_indices = sorted({value - 1 for value in selected if 1 <= value <= len(choices)})
        if status not in {"active", "retired"}:
            status = "active"
        update_qti_question(path, question_id, prompt=prompt, choices=choices,
                            correct_indices=correct_indices, question_type=question_type, domain=domain,
                            objective=objective, status=status, explanation=explanation)
    except (ValueError, ET.ParseError) as exc:
        return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}/questions/{question_id}?error=" + quote_plus(str(exc)), status_code=303)
    return RedirectResponse(url=f"/qb-manage/edit/{quiz_id}?message=" + quote_plus(f"Question '{question_id}' saved to XML."), status_code=303)


@app.post("/qb-manage/edit/{quiz_id}/questions/{question_id}/delete")
def qb_delete_question(request: Request, quiz_id: str, question_id: str):
    if not require_admin(request):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    row = bank_record(quiz_id)
    path = bank_path_from_record(row)
    if row is None or path is None or not path.exists():
        return RedirectResponse(
            url=f"/qb-manage/edit/{quiz_id}?error=" + quote_plus("Question bank file could not be found."),
            status_code=303,
        )
    try:
        removed = delete_qti_question(path, question_id)
    except ET.ParseError as exc:
        return RedirectResponse(
            url=f"/qb-manage/edit/{quiz_id}?error=" + quote_plus(f"The bank XML could not be read: {exc}"),
            status_code=303,
        )
    if not removed:
        return RedirectResponse(
            url=f"/qb-manage/edit/{quiz_id}?error=" + quote_plus("Question not found."),
            status_code=303,
        )
    return RedirectResponse(
        url=f"/qb-manage/edit/{quiz_id}?message=" + quote_plus(f"Question '{question_id}' deleted."),
        status_code=303,
    )


@app.post("/qb-manage/import")
async def import_quiz(
    request: Request,
    quiz_file: UploadFile = File(...),
    overwrite: bool = Form(False),
):
    if not is_admin(session_user(request)):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    original_name = Path(quiz_file.filename or "").name
    if not original_name.lower().endswith(".xml"):
        return RedirectResponse(
            url="/qb-manage/import?error=Only+XML+files+can+be+imported.",
            status_code=303,
        )

    data = await quiz_file.read(2 * 1024 * 1024 + 1)
    await quiz_file.close()
    if not data:
        return RedirectResponse(
            url="/qb-manage/import?error=The+uploaded+file+was+empty.",
            status_code=303,
        )
    if len(data) > 2 * 1024 * 1024:
        return RedirectResponse(
            url="/qb-manage/import?error=The+XML+file+exceeds+the+2+MB+limit.",
            status_code=303,
        )

    try:
        quiz_id, title, question_count, warnings = inspect_qti_xml(data)
    except ValueError as exc:
        from urllib.parse import quote_plus
        return RedirectResponse(
            url=f"/qb-manage/import?error={quote_plus(str(exc))}",
            status_code=303,
        )

    filename = safe_quiz_filename(quiz_id)
    destination = QTI_DIR / filename

    conn = get_conn()
    existing = conn.execute(
        "SELECT filename FROM quizzes WHERE id=?", (quiz_id,)
    ).fetchone()
    if existing and not overwrite:
        conn.close()
        from urllib.parse import quote_plus
        return RedirectResponse(
            url=(
                "/qb-manage/import?error="
                + quote_plus(
                    f"Quiz '{quiz_id}' already exists. Select Replace existing quiz to overwrite it."
                )
            ),
            status_code=303,
        )

    QTI_DIR.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".xml.tmp")
    temporary.write_bytes(data)
    temporary.replace(destination)

    if existing and existing[0] != filename:
        old_path = QTI_DIR / existing[0]
        if old_path.exists() and old_path != destination:
            old_path.unlink()

    conn.execute(
        """
        INSERT INTO quizzes (id, title, filename)
        VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title,
            filename=excluded.filename
        """,
        (quiz_id, title, filename),
    )
    conn.commit()
    conn.close()

    from urllib.parse import quote_plus
    warning_text = f" ({len(warnings)} unsupported item(s) skipped by validation)" if warnings else ""
    message = quote_plus(
        f"Imported '{title}' with {question_count} supported questions{warning_text}."
    )
    return RedirectResponse(url=f"/qb-manage/list?message={message}", status_code=303)


def history_banks(conn, username):
    return conn.execute(
        """SELECT a.quiz_id AS id, COALESCE(q.title,a.quiz_id) AS title
           FROM attempts a LEFT JOIN quizzes q ON q.id=a.quiz_id
           WHERE a.username=? GROUP BY a.quiz_id,q.title ORDER BY MAX(a.id) DESC""",
        (username,),
    ).fetchall()


@app.get("/history", response_class=HTMLResponse)
def history_page(request: Request, bank: str = ""):
    session = session_user(request)
    if not session:
        return redirect_to_login()
    username = session.get("username", "unknown")
    conn = get_conn()
    try:
        banks = history_banks(conn, username)
        attempts = conn.execute(
            """SELECT a.id,a.quiz_id,COALESCE(q.title,a.quiz_id) AS title,a.mode,a.score,
                      a.question_count,COALESCE(a.completed_at,a.timestamp) AS completed_at
               FROM attempts a LEFT JOIN quizzes q ON q.id=a.quiz_id
               WHERE a.username=? AND (?='' OR a.quiz_id=?) ORDER BY a.id DESC LIMIT 50""",
            (username,bank,bank),
        ).fetchall()
    finally:
        conn.close()
    return templates.TemplateResponse(request,"history.html",{
        "attempts":attempts,"banks":banks,"bank":bank,"username":username,
        "version":__version__,"is_admin":is_admin(session),"active_page":"history",
    })


@app.get("/statistics", response_class=HTMLResponse)
def statistics_page(request: Request, bank: str = ""):
    session = session_user(request)
    if not session:
        return redirect_to_login()
    username = session.get("username","unknown")
    conn = get_conn()
    try:
        banks = history_banks(conn,username)
        if not bank and banks:
            bank = banks[0]["id"]
        scope = """ FROM attempt_answers r JOIN attempts a ON a.id=r.attempt_id
                    WHERE a.username=? AND r.username=? AND a.quiz_id=?"""
        args = (username,username,bank)
        domains = conn.execute(
            """SELECT COALESCE(NULLIF(r.domain,''),'Unclassified') AS domain,
                      COUNT(*) AS seen,SUM(r.was_correct) AS correct,
                      ROUND(100.0*SUM(r.was_correct)/COUNT(*),1) AS accuracy"""
            + scope + " GROUP BY 1 ORDER BY 1",args).fetchall()
        summary = conn.execute(
            """SELECT COUNT(*) AS seen,SUM(r.was_correct) AS correct,
                      SUM(CASE WHEN r.was_correct=0 THEN 1 ELSE 0 END) AS missed,
                      SUM(r.marked_for_review) AS marked,
                      ROUND(100.0*SUM(r.was_correct)/NULLIF(COUNT(*),0),1) AS accuracy"""
            + scope,args).fetchone()
    finally:
        conn.close()
    return templates.TemplateResponse(request,"statistics.html",{
        "banks":banks,"bank":bank,"domains":domains,"summary":summary,
        "username":username,"version":__version__,"is_admin":is_admin(session),
        "active_page":"statistics",
    })


@app.get("/history/attempt/{attempt_id}", response_class=HTMLResponse)
def review_history_attempt(request: Request, attempt_id: int, question: int = 1):
    session = session_user(request)
    if not session:
        return redirect_to_login()
    conn = get_conn()
    attempt = conn.execute(
        """SELECT a.*, COALESCE(q.title, a.quiz_id) AS title, q.filename
           FROM attempts a LEFT JOIN quizzes q ON q.id=a.quiz_id
           WHERE a.id=? AND a.username=?""",
        (attempt_id, session.get("username", "unknown")),
    ).fetchone()
    if not attempt:
        conn.close()
        return HTMLResponse("Attempt not found", status_code=404)
    answers = conn.execute(
        "SELECT * FROM attempt_answers WHERE attempt_id=? AND username=? ORDER BY id",
        (attempt_id, session.get("username", "unknown")),
    ).fetchall()
    conn.close()
    if not answers:
        return HTMLResponse("No recorded answers for this attempt. <a href='/history'>History</a>")
    bank_questions = {}
    if any(not row["question_snapshot"] for row in answers) and attempt["filename"]:
        try:
            bank = load_qti_bank(QTI_DIR / attempt["filename"])
            bank_questions = {item.qid: item for item in bank.questions}
        except (OSError, ValueError, ET.ParseError):
            pass
    position = min(max(question, 1), len(answers))
    answer = answers[position - 1]
    snapshot = None
    if answer["question_snapshot"]:
        try:
            snapshot = json.loads(answer["question_snapshot"])
        except (ValueError, TypeError):
            pass
    historical = bool(snapshot)
    if not snapshot:
        item = bank_questions.get(answer["question_id"])
        if item:
            snapshot = {
                "prompt": item.prompt, "choices": item.choices,
                "explanation": item.explanation, "question_type": item.question_type,
            }
        else:
            snapshot = {"prompt": "Original question text unavailable",
                        "choices": {}, "explanation": "", "question_type": ""}
    # Answer IDs are stored as comma-separated identifiers by the quiz engine.
    selected = set(filter(None, (answer["selected_answer"] or "").split(",")))
    correct = set(filter(None, (answer["correct_answer"] or "").split(",")))
    return templates.TemplateResponse(request, "attempt_review.html", {
        "attempt": attempt, "answer": answer, "snapshot": snapshot,
        "selected": selected, "correct": correct, "historical": historical,
        "position": position, "total": len(answers), "version": __version__,
        "is_admin": is_admin(session),
    })


@app.post("/history/attempt/{attempt_id}/delete")
def delete_history_attempt(request: Request, attempt_id: int):
    session = session_user(request)
    if not session:
        return redirect_to_login()
    username = session.get("username", "unknown")
    conn = get_conn()
    try:
        with conn:
            # Ownership is checked in the DELETE itself; foreign-key cascade
            # removes only the answer records belonging to this attempt.
            conn.execute(
                "DELETE FROM attempts WHERE id=? AND username=?",
                (attempt_id, username),
            )
    finally:
        conn.close()
    return RedirectResponse(url="/history", status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, message: str = "", error: str = ""):
    session = session_user(request)
    if not is_admin(session):
        return HTMLResponse("<h2>Administrator access required</h2><a href='/'>Home</a>", status_code=403)
    conn = get_conn()
    users = conn.execute("SELECT username, display_name, role, theme FROM users ORDER BY username").fetchall()
    conn.close()
    return templates.TemplateResponse(
        request, "admin.html", {"request": request, "users": users, "message": message, "error": error, "version": __version__, "is_admin": True}
    )


@app.post("/admin/create-user")
def admin_create_user(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    role: str = Form("user"),
):
    if not is_admin(session_user(request)):
        return HTMLResponse("<h2>Administrator access required</h2>", status_code=403)
    username = username.strip()
    try:
        password_hash = hash_password(password)
        conn = get_conn()
        conn.execute(
            "INSERT INTO users (username, password, display_name, role, theme, created_at) VALUES (?, ?, ?, ?, 'light', ?)",
            (username, password_hash, display_name.strip() or username, role if role in {'user','admin'} else 'user', datetime.now(timezone.utc).isoformat()),
        )
        conn.commit(); conn.close()
    except Exception as exc:
        from urllib.parse import quote_plus
        return RedirectResponse(url=f"/admin?error={quote_plus(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin?message=User+created", status_code=303)


@app.get("/setup", response_class=HTMLResponse)
def setup_welcome_page(request: Request):
    if user_count() > 0:
        return HTMLResponse(
            "<h2>Scholarius is already configured.</h2>"
            "<a href='/login'>Continue to login</a>"
        )
    return templates.TemplateResponse(
        request,
        "setup_welcome.html",
        {"request": request, "version": __version__},
    )


@app.get("/setup/admin", response_class=HTMLResponse)
def setup_admin_page(request: Request, error: str = ""):
    if user_count() > 0:
        return HTMLResponse(
            "<h2>Scholarius is already configured.</h2>"
            "<a href='/login'>Continue to login</a>"
        )
    return templates.TemplateResponse(
        request,
        "setup.html",
        {"request": request, "error": error, "version": __version__},
    )


@app.post("/setup/create-admin")
def setup_create_admin(
    username: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if user_count() > 0:
        return HTMLResponse("<h2>Setup has already been completed.</h2>", status_code=409)
    username = username.strip()
    if password != confirm_password:
        return RedirectResponse(url="/setup/admin?error=Passwords+do+not+match", status_code=303)
    try:
        password_hash = hash_password(password)
    except ValueError as exc:
        from urllib.parse import quote_plus
        return RedirectResponse(url=f"/setup/admin?error={quote_plus(str(exc))}", status_code=303)
    conn = get_conn()
    conn.execute(
        "INSERT INTO users (username, password, display_name, role, theme, created_at) VALUES (?, ?, ?, 'admin', 'light', ?)",
        (username, password_hash, display_name.strip() or username, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit(); conn.close()
    return RedirectResponse(url="/login", status_code=303)


@app.get("/quiz-select", response_class=HTMLResponse)
def quiz_select_page(request: Request):
    if not session_user(request):
        return redirect_to_login()
    conn = get_conn()
    rows = conn.execute("SELECT id, title FROM quizzes ORDER BY title").fetchall()
    conn.close()
    quizzes = {row[0]: row[1] for row in rows}
    return templates.TemplateResponse(
        request,
        "quiz_select.html",
        {"request": request, "quizzes": quizzes, "version": __version__, "is_admin": is_admin(session_user(request))},
    )


@app.get("/action", response_class=HTMLResponse)
def action_page(request: Request, quiz_id: str):
    if not session_user(request):
        return redirect_to_login()
    conn = get_conn()
    row = conn.execute(
        "SELECT title, filename FROM quizzes WHERE id=?", (quiz_id,)
    ).fetchone()
    conn.close()
    if not row:
        return HTMLResponse("<h2>Quiz not found</h2>", status_code=404)

    try:
        bank = load_qti_bank(QTI_DIR / row[1])
    except Exception as exc:
        return HTMLResponse(
            f"<h2>Quiz file load failed</h2><pre>{exc}</pre>",
            status_code=500,
        )

    active_questions = [q for q in bank.questions if q.status != "retired"]
    domain_inventory = {}
    for question in active_questions:
        name = question.domain or "Unclassified"
        domain_inventory[name] = domain_inventory.get(name, 0) + 1

    default_count = (
        bank.blueprint.default_question_count
        if bank.blueprint and bank.blueprint.default_question_count
        else len(active_questions)
    )
    default_count = min(default_count, len(active_questions))
    planned_counts = {}
    if bank.blueprint:
        planned_counts = largest_remainder_counts(
            default_count,
            {domain.name: domain.target_percent for domain in bank.blueprint.domains},
        )

    return templates.TemplateResponse(
        request,
        "action.html",
        {
            "request": request,
            "quiz_id": quiz_id,
            "title": row[0],
            "bank": bank,
            "question_count": len(active_questions),
            "default_count": default_count,
            "planned_counts": planned_counts,
            "domain_inventory": domain_inventory,
            "version": __version__,
            "is_admin": is_admin(session_user(request)),
        },
    )


def get_engine(token: str):
    session = SESSIONS.get(token)
    if not isinstance(session, dict):
        return None
    return session.get("engine")


@app.get("/start-quiz")
def start_quiz(
    request: Request,
    quiz_id: str,
    question_count: int = 0,
    selection_mode: str = "blueprint",
    quiz_mode: str = "quiz",
):
    token, session = current_session(request)
    if not token or not session:
        return RedirectResponse(url="/login", status_code=303)

    conn = get_conn()
    row = conn.execute("SELECT filename FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    conn.close()
    if not row:
        return HTMLResponse("<h2>Quiz not found in database</h2>", status_code=404)

    try:
        bank = load_qti_bank(QTI_DIR / row[0])
        bank.questions = [q for q in bank.questions if q.status != "retired"]
        requested = question_count if question_count > 0 else None
        selection = build_test(
            bank,
            question_count=requested,
            selection_mode=selection_mode,
        )
    except Exception as exc:
        return HTMLResponse(
            f"<h2>Quiz file load failed</h2><pre>{exc}</pre>",
            status_code=500,
        )

    if not selection.questions:
        return HTMLResponse(
            "<h2>No supported questions were found in this quiz.</h2>",
            status_code=400,
        )

    username = session.get("username", "unknown") if isinstance(session, dict) else str(session)
    updated_session = dict(session) if isinstance(session, dict) else {"username": username, "role": "user"}
    updated_session.update({
        "username": username,
        "engine": QuizEngine(selection.questions),
        "quiz_id": quiz_id,
        "quiz_mode": quiz_mode,
        "selection_mode": selection_mode,
        "domain_counts": selection.domain_counts,
        "selection_warnings": selection.warnings,
        "saved": False,
    })
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = attempt_state.load(conn, username)
        if existing is None:
            attempt_state.create(conn, username, uuid.uuid4().hex, updated_session)
    SESSIONS[token] = dict(session)
    SESSIONS[token].pop("engine", None)
    SESSION_INDEX[token] = 0
    return RedirectResponse(url="/quiz-ui", status_code=303)


def restore_attempt(token, session):
    with closing(get_conn()) as conn, conn:
        state = attempt_state.load(conn, session["username"])
    if state is not None:
        session.update(state)
        SESSION_INDEX[token] = state["position"]
    return state


@app.get("/attempt/recovery", response_class=HTMLResponse)
def recovery_page(request: Request, confirm: bool = False):
    session = session_user(request)
    if not session:
        return RedirectResponse(url="/login?recovery=1", status_code=303)
    with closing(get_conn()) as conn:
        state = attempt_state.load(conn, session["username"])
        if state is None:
            return RedirectResponse(url="/", status_code=303)
        bank = conn.execute("SELECT title FROM quizzes WHERE id=?", (state["quiz_id"],)).fetchone()
    if state["position"] >= len(state["engine"].questions):
        return RedirectResponse(url="/results-ui", status_code=303)
    return templates.TemplateResponse(request, "attempt_recovery.html", {
        "state": state, "bank": bank["title"] if bank else state["quiz_id"],
        "mode": "Test" if state["quiz_mode"] == "test" else "Quiz",
        "total": len(state["engine"].questions), "confirm": confirm,
        "version": __version__, "is_admin": is_admin(session), "theme": session.get("theme", "system")})


@app.post("/attempt/cancel")
def cancel_attempt(request: Request, attempt_key: str = Form(...)):
    token, session = current_session(request)
    if not isinstance(session, dict):
        return RedirectResponse(url="/login?recovery=1", status_code=303)
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = attempt_state.load(conn, session["username"])
        if state is None or state["attempt_key"] != attempt_key:
            return RedirectResponse(url="/attempt/recovery", status_code=303)
        if state["position"] >= len(state["engine"].questions):
            return RedirectResponse(url="/results-ui", status_code=303)
        conn.execute("DELETE FROM active_attempts WHERE username=? AND attempt_key=?", (session["username"], attempt_key))
    for key in ("engine", "attempt_key", "saved", "attempt_id", "position"):
        session.pop(key, None)
    SESSION_INDEX.pop(token, None)
    return RedirectResponse(url="/", status_code=303)


@app.get("/quiz-ui", response_class=HTMLResponse)
def quiz_ui(request: Request):
    token, session = current_session(request)
    if not token or not isinstance(session, dict):
        return RedirectResponse(url="/login?recovery=1", status_code=303)

    state = restore_attempt(token, session)
    if state is None:
        return RedirectResponse(url="/", status_code=303)
    engine = state["engine"]
    if not engine:
        return HTMLResponse("<h2>No quiz selected</h2><a href='/'>Go Home</a>")

    idx = SESSION_INDEX.get(token, 0)
    if idx >= len(engine.questions):
        return RedirectResponse(url="/results-ui", status_code=303)

    return templates.TemplateResponse(
        request,
        "quiz.html",
        {
            "request": request,
            "question": engine.questions[idx],
            "attempt_key": session.get("attempt_key", ""),
            "assessment_mode": "Test" if SESSIONS[token].get("quiz_mode") == "test" else "Quiz",
            "is_last": idx == len(engine.questions) - 1,
            "position": idx + 1,
            "total": len(engine.questions),
            "version": __version__,
            "is_admin": is_admin(session_user(request)),
        },
    )


@app.post("/answer")
async def answer(request: Request):
    token, session = current_session(request)
    if not token or not isinstance(session, dict):
        return RedirectResponse(url="/login?recovery=1", status_code=303)
    form = await request.form()
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = attempt_state.load(conn, session["username"])
        if state is None:
            return RedirectResponse(url="/", status_code=303)
        engine = state["engine"]
        idx = state["position"]
        if form.get("attempt_key") != state["attempt_key"] or idx >= len(engine.questions):
            return RedirectResponse(url="/quiz-ui", status_code=303)
        question = engine.questions[idx]
        choices = [str(v) for v in form.getlist("choice")]
        if form.get("qid") != question.qid:
            return RedirectResponse(url="/quiz-ui", status_code=303)
        if not choices or any(v not in question.choices for v in choices) or (question.question_type != "multiple-choice" and len(choices) != 1):
            return HTMLResponse("<h2>Select a valid answer before continuing.</h2><a href='/quiz-ui'>Return to question</a>", status_code=400)
        engine.answer(question.qid, choices if question.question_type == "multiple-choice" else choices[0], marked=form.get("marked") is not None)
        if not attempt_state.checkpoint(conn, session["username"], state["attempt_key"], idx, state):
            return RedirectResponse(url="/quiz-ui", status_code=303)
    return RedirectResponse(url="/quiz-ui", status_code=303)


@app.get("/results-ui", response_class=HTMLResponse)
def results_ui(request: Request):
    token, session = current_session(request)
    if not token or not isinstance(session, dict):
        return RedirectResponse(url="/login?recovery=1", status_code=303)

    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = attempt_state.load(conn, session["username"])
        if state is None:
            if not session.get("saved") or "engine" not in session:
                return RedirectResponse(url="/", status_code=303)
            engine = session["engine"]
        else:
            session.update(state)
            engine = state["engine"]
            if state["position"] < len(engine.questions):
                return RedirectResponse(url="/quiz-ui", status_code=303)
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                """INSERT INTO attempts (username, quiz_id, timestamp, completed_at, mode, selection_mode, score, question_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (session.get("username", "unknown"), session.get("quiz_id"), session.get("started_at", now), now,
                 session.get("quiz_mode", "quiz"), session.get("selection_mode", "random"),
                 engine.score(), len(engine.questions)),
            )
            attempt_id = cur.lastrowid
            for question, row in zip(engine.questions, engine.answer_rows()):
                snapshot = json.dumps({
                    "prompt": question.prompt, "choices": question.choices,
                    "explanation": question.explanation,
                    "question_type": question.question_type,
                })
                conn.execute(
                    """INSERT INTO attempt_answers
                       (attempt_id, username, quiz_id, question_id, domain, objective, selected_answer, correct_answer, was_correct, marked_for_review, answered_at, question_snapshot)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (attempt_id, session.get("username", "unknown"), session.get("quiz_id"), row["question_id"],
                     row["domain"], row["objective"], row["selected_answer"], row["correct_answer"],
                     int(row["was_correct"]), int(row["marked_for_review"]), now, snapshot),
                )
            conn.execute("DELETE FROM active_attempts WHERE username=? AND attempt_key=?", (session["username"], state["attempt_key"]))
            conn.commit()
            session["saved"] = True
            session["attempt_id"] = attempt_id
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "request": request,
            "score": engine.score(),
            "total": len(engine.questions),
            "domain_counts": session.get("domain_counts", {}),
            "selection_warnings": session.get("selection_warnings", []),
            "quiz_mode": session.get("quiz_mode", "quiz"),
            "version": __version__,
            "is_admin": is_admin(session),
        },
    )
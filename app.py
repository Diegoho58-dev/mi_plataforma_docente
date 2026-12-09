import io
import json
import os
import re
import time
import unicodedata
from html import escape as html_escape
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from functools import wraps

from flask import Flask, make_response, redirect, render_template, request, send_file, session, url_for
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from gemini_planning import GeminiPlanningError, generate_followup_analysis, generate_planning_proposal, generate_self_study_guide
from external_subjects import build_external_matrix, clei_key, consolidate_records, mark_week_mismatches, normalize, parse_exam_results, parse_values, summarize

app = Flask(__name__)

SECRET_KEY = os.environ.get("SECRET_KEY")
ADMIN_USER = os.environ.get("ADMIN_USER")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")

if not SECRET_KEY:
    raise RuntimeError("Falta la variable de entorno SECRET_KEY.")
if not ADMIN_USER or not ADMIN_PASSWORD:
    raise RuntimeError("Faltan las variables ADMIN_USER o ADMIN_PASSWORD.")

app.config["SECRET_KEY"] = SECRET_KEY

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/spreadsheets"]
PLANNING_SHEETS = {"tecnico laboral", "comunidad terapeutica", "maxima", "multigrado"}
STUDENT_SHEETS = {"clei 1", "clei 2", "clei 3a", "clei3b", "clei 4", "clei 5-6", "mult. asistencia"}
COMMUNITY_SHEET_MARKER = "comunidad terapeutica"
COMMUNITY_NOTES_SHEET_MARKER = "notas com ter"
CONTEXT_OPTIONS = ["Alta", "Multigrado", "Técnico Laboral", "Comunidad Terapéutica"]
CYCLE_START = date(2026, 7, 6)
FINAL_WEEK_NUMBER = int(os.environ.get("FINAL_WEEK_NUMBER", "23"))
PLANNING_CLOSED = os.environ.get("PLANNING_CLOSED", "true").strip().lower() == "true"
DRIVE_ENABLED = os.environ.get("GOOGLE_DRIVE_ENABLED", "false").strip().lower() == "true"
PLANNING_ONLY_FRIDAY = os.environ.get("PLANNING_ONLY_FRIDAY", "false").strip().lower() == "true"
DEFAULT_PLANNING_DRIVE_FILE_ID = "1qNzaB4pFeNUUQPRJ48Ay-afEuwvxbPCu"
EXTERNAL_HIGH_CLEI_FILE_ID = os.environ.get("EXTERNAL_HIGH_CLEI_FILE_ID", "1i8fwoPaqB7vzw07Xt2K4oDji4QH3cMuTj9O1xxG8Cjw")
EXTERNAL_MULTIGRADE_FILE_ID = os.environ.get("EXTERNAL_MULTIGRADE_FILE_ID", "1i1T_NlN_j7DAt0GNnfSVeR4dGRol_36ysDdwLFU_3KQ")
EXTERNAL_SUBJECTS_ENABLED = os.environ.get("EXTERNAL_SUBJECTS_ENABLED", "true").strip().lower() == "true"
EXTERNAL_ONLY_SUBJECTS = ("Español", "Ciencias Sociales", "Inglés")
ALL_EXTERNAL_SUBJECTS = ("Matemáticas", "Ciencias Naturales", *EXTERNAL_ONLY_SUBJECTS)
CURRICULUM_CACHE = {"modified_time": None, "topics": None, "pages": None, "loaded_at": 0}
CURRICULUM_CACHE_SECONDS = int(os.environ.get("CURRICULUM_CACHE_SECONDS", "300"))
EXTERNAL_SUBJECTS_CACHE = {"records": None, "exam_results": None, "metadata": [], "loaded_at": 0}
EXTERNAL_SUBJECTS_CACHE_SECONDS = int(os.environ.get("EXTERNAL_SUBJECTS_CACHE_SECONDS", "300"))
FOLLOWUP_ANALYSIS_CACHE = {"key": "", "analysis": None, "loaded_at": 0}


def login_required(view_function):
    @wraps(view_function)
    def protected_view(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login"))
        return view_function(*args, **kwargs)
    return protected_view


def clean_text(value):
    if value is None:
        return ""
    return " ".join(str(value).replace("\n", " ").split()).strip()


def default_guide_illustrations(guide):
    """Crea propuestas visuales de respaldo cuando Gemini no devuelve ilustraciones."""
    subject = clean_text(guide.get("subject", ""))
    theme = clean_text(guide.get("theme", "el tema"))
    concepts = guide.get("key_concepts", []) or []
    first = clean_text(concepts[0]) if concepts else theme
    second = clean_text(concepts[1]) if len(concepts) > 1 else "Ejemplo"
    return [
        {"title": f"Idea central: {theme}", "explanation": f"Relaciona {first} con el tema principal.", "type": "concept", "visual_subject": theme, "labels": ["Tema", first[:34], "Comprender"]},
        {"title": "Ruta para resolverlo", "explanation": "Sigue una secuencia ordenada antes de comprobar el resultado.", "type": "process", "visual_subject": theme, "labels": ["Observar", "Aplicar", "Comprobar"]},
        {"title": "Conexión con la vida cotidiana", "explanation": f"Usa {second} para reconocer el aprendizaje fuera del cuaderno.", "type": "application", "visual_subject": theme, "labels": ["Situación", "Decisión", "Resultado"]},
    ]


def detect_visual_subject(theme, subject, candidate=""):
    """Elige el objeto visible que debe dibujarse, priorizando el tema curricular."""
    text = normalize_header(f"{theme} {subject} {candidate}")
    rules = [
        ("cell", ("celula", "organelo", "membrana celular", "mitocondria")),
        ("money", ("dinero", "moneda", "billete", "finanza", "presupuesto", "interes", "porcentaje", "compra", "venta", "ahorro")),
        ("thermoregulation", ("termorregulacion", "temperatura corporal", "sudor", "glandulas sudoriparas", "calor corporal", "homeostasis")),
        ("osmoregulation", ("osmorregulacion", "osmoregulacion", "agua dulce", "agua salada", "sales minerales", "branquias")),
        ("urinary", ("sistema urinario", "urinario", "riñon", "rinon", "nefrona", "filtracion renal", "vejiga", "orina")),
        ("oak", ("roble", "arbol", "planta", "hoja", "semilla")),
        ("ecosystem", ("ecosistema", "cadena alimentaria", "habitat", "biodiversidad")),
        ("fraction", ("fraccion", "fracciones", "numerador", "denominador")),
        ("equation", ("ecuacion", "ecuaciones", "igualdad", "algebra")),
        ("triangle", ("triangulo", "geometria", "perimetro", "area")),
        ("water", ("ciclo del agua", "evaporacion", "condensacion", "precipitacion")),
    ]
    for visual, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return visual
    return "concept"


def enrich_guide_illustrations(guide):
    """Combina las propuestas de Gemini con ilustraciones educativas locales."""
    illustrations = guide.get("illustrations") or default_guide_illustrations(guide)
    if len(illustrations) < 3:
        illustrations = (illustrations + default_guide_illustrations(guide))[:3]
    result = []
    for item in illustrations[:3]:
        labels = [clean_text(label)[:34] for label in item.get("labels", []) if clean_text(label)]
        while len(labels) < 2:
            labels.append("Paso")
        visual_subject = detect_visual_subject(guide.get("theme", ""), guide.get("subject", ""), item.get("visual_subject", ""))
        result.append({
            "title": clean_text(item.get("title")) or "Representación visual",
            "explanation": clean_text(item.get("explanation")) or "Observa la relación entre las partes.",
            "type": item.get("type") if item.get("type") in {"concept", "process", "application"} else "concept",
            "visual_subject": visual_subject,
            "labels": labels[:5],
        })
    guide["illustrations"] = result
    return guide


def build_self_study_guide_pdf(guide):
    """Construye un PDF descargable con el mismo contenido de la vista previa."""
    enrich_guide_illustrations(guide)
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    output = io.BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=letter,
        rightMargin=1.8 * cm,
        leftMargin=1.8 * cm,
        topMargin=1.6 * cm,
        bottomMargin=1.6 * cm,
        title=guide.get("title", "Guía autodidacta"),
        author="Panel Docente",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="GuideTitle", parent=styles["Title"], alignment=TA_CENTER, fontSize=18, leading=23, spaceAfter=10))
    styles.add(ParagraphStyle(name="GuideMeta", parent=styles["Normal"], alignment=TA_CENTER, fontSize=9, leading=12, textColor="#52616b", spaceAfter=16))
    styles.add(ParagraphStyle(name="GuideHeading", parent=styles["Heading2"], fontSize=13, leading=17, textColor="#1b5e68", spaceBefore=12, spaceAfter=6))
    styles.add(ParagraphStyle(name="GuideBody", parent=styles["BodyText"], fontSize=10.5, leading=15, spaceAfter=7))
    story = [
        Paragraph(clean_text(guide.get("title", "Guía autodidacta")), styles["GuideTitle"]),
        Paragraph(f"{clean_text(guide.get('subject', ''))} · {clean_text(guide.get('clei', ''))}<br/>Tema: {clean_text(guide.get('theme', ''))}<br/>{clean_text(guide.get('week', ''))} · {clean_text(guide.get('date_label', ''))}", styles["GuideMeta"]),
    ]

    def add_paragraph_section(title, text):
        story.extend([Paragraph(title, styles["GuideHeading"]), Paragraph(clean_text(text), styles["GuideBody"])])

    def add_list_section(title, values):
        story.append(Paragraph(title, styles["GuideHeading"]))
        items = [ListItem(Paragraph(clean_text(value), styles["GuideBody"]), leftIndent=12) for value in values or []]
        story.append(ListFlowable(items, bulletType="1", start="1", leftIndent=18))
        story.append(Spacer(1, 4))

    add_paragraph_section("Presentación", guide.get("introduction", ""))
    add_paragraph_section("Objetivo de aprendizaje", guide.get("objective", ""))
    add_paragraph_section("Explicación del tema", guide.get("explanation", ""))
    add_list_section("Conceptos clave", guide.get("key_concepts", []))
    add_list_section("Ejemplos desarrollados", guide.get("worked_examples", []))
    add_list_section("Materiales necesarios", guide.get("materials", []))
    add_list_section("Actividades", guide.get("activities", []))
    add_list_section("Preguntas de reflexión", guide.get("reflection_questions", []))
    add_list_section("Autoevaluación", guide.get("evaluation", []))
    add_list_section("Respuestas orientadoras", guide.get("answer_key", []))
    add_list_section("Errores frecuentes y cómo corregirlos", guide.get("common_mistakes", []))
    add_list_section("Plan de estudio sugerido", guide.get("study_plan", []))
    add_paragraph_section("Cierre", guide.get("closing", ""))
    document.build(story)
    output.seek(0)
    return output


def format_date(value):
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        days = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
        months = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
        return f"{days[value.weekday()]} {value.day} de {months[value.month - 1]} de {value.year}"
    return clean_text(value)


def parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean_text(value).lower()
    match = re.search(r"(\d{1,2})\s+de\s+([a-záéíóú]+)\s+de\s+(\d{4})", text)
    if not match:
        return None
    months = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
    month = months.get(match.group(2))
    if not month:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(1)))
    except ValueError:
        return None


def cycle_for_date(value):
    class_date = parse_date(value)
    if not class_date or class_date < CYCLE_START:
        return None
    week_number = ((class_date - CYCLE_START).days // 7) + 1
    week_number = min(week_number, FINAL_WEEK_NUMBER)
    return {"cycle": ((week_number - 1) // 3) + 1, "week": ((week_number - 1) % 3) + 1}


def current_cycle():
    info = cycle_for_date(date.today())
    if PLANNING_CLOSED:
        return {
            "cycle": ((FINAL_WEEK_NUMBER - 1) // 3) + 1,
            "week": ((FINAL_WEEK_NUMBER - 1) % 3) + 1,
        }
    return info or {"cycle": 1, "week": 1}


def is_no_class(theme, observations):
    text = f"{theme} {observations}".lower()
    markers = ("no hubo clase", "no hay clase", "sin clase", "no se realizó", "no se realizo", "no se dictó", "no se dicto", "suspendida")
    return any(marker in text for marker in markers)


def classify_context(sheet_name, group):
    text = normalize_header(f"{sheet_name} {group}")
    if "tecnico laboral" in text:
        return "Técnico Laboral"
    if "comunidad terapeutica" in text:
        return "Comunidad Terapéutica"
    return "Multigrado" if "multigrado" in text else "Alta"


def get_drive_service():
    file_id = os.environ.get("GOOGLE_DRIVE_FILE_ID")
    service_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not file_id or not service_json:
        raise RuntimeError("Faltan GOOGLE_DRIVE_FILE_ID o GOOGLE_SERVICE_ACCOUNT_JSON en Render.")
    credentials = service_account.Credentials.from_service_account_info(
        json.loads(service_json), scopes=DRIVE_SCOPES
    )
    service = build("drive", "v3", credentials=credentials, cache_discovery=False)
    return service, file_id


def download_drive_file(file_id):
    service_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_json:
        raise RuntimeError("Falta GOOGLE_SERVICE_ACCOUNT_JSON en Render.")
    credentials = service_account.Credentials.from_service_account_info(
        json.loads(service_json), scopes=DRIVE_SCOPES
    )
    service = build("drive", "v3", credentials=credentials, cache_discovery=False)
    metadata = service.files().get(fileId=file_id, fields="id,name,mimeType,modifiedTime").execute()
    if metadata.get("mimeType") == "application/vnd.google-apps.spreadsheet":
        request_download = service.files().export_media(
            fileId=file_id,
            mimeType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    else:
        request_download = service.files().get_media(fileId=file_id)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request_download)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buffer.seek(0)
    return buffer, metadata


def colombia_today():
    return datetime.now(ZoneInfo("America/Bogota")).date()


def get_sheets_service():
    file_id = os.environ.get("PLANNING_GOOGLE_DRIVE_FILE_ID", DEFAULT_PLANNING_DRIVE_FILE_ID)
    service_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_json:
        raise RuntimeError("Falta GOOGLE_SERVICE_ACCOUNT_JSON en Render.")
    credentials = service_account.Credentials.from_service_account_info(json.loads(service_json), scopes=DRIVE_SCOPES)
    return build("sheets", "v4", credentials=credentials, cache_discovery=False), file_id


def get_planning_drive_service():
    """Devuelve el cliente de Drive y el ID del XLSX de planeación."""
    file_id = os.environ.get("PLANNING_GOOGLE_DRIVE_FILE_ID", DEFAULT_PLANNING_DRIVE_FILE_ID)
    service_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_json:
        raise RuntimeError("Falta GOOGLE_SERVICE_ACCOUNT_JSON en Render.")
    credentials = service_account.Credentials.from_service_account_info(
        json.loads(service_json), scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False), file_id


def planning_update_options():
    return [(subject, clei) for subject in ("Matemáticas", "Biología") for clei in ("CLEI 1", "CLEI 2", "CLEI 3", "CLEI 4", "CLEI 5-6")]


def next_week_number(rows):
    numbers = [r.get("week_number", 0) for r in rows if r.get("week_number")]
    return (max(numbers) + 1) if numbers else 1


def build_weekly_proposal(rows, selected):
    current = next_week_number(rows)
    previous = {}
    for row in rows:
        key=(row["subject"], row["group"])
        if row.get("week_number", 0) == current - 1:
            previous[key]=row
    proposal=[]
    for subject, clei in selected:
        prior=previous.get((subject, clei))
        if not prior:
            continue
        proposal.append({
            "subject": subject, "group": clei, "week": f"Semana {current}",
            "date_label": "Por programar", "theme": prior["theme"],
            "objective": prior.get("objective", "No registrado"), "activity": prior.get("activity", "No registrada"),
            "status": "PENDIENTE DE VALIDACIÓN", "source": subject,
        })
    return current, proposal


PLANNING_DECISIONS = {
    "avanzar": "AVANZAR",
    "continuar": "CONTINUAR",
    "reprogramar": "REPROGRAMAR",
}


def curriculum_group_key(value):
    """Convierte CLEI romanos y arábigos a una clave común para filtrar la malla."""
    text = normalize_header(value).replace("-", " ")
    match = re.search(r"(?:clei|nivel|grado|grupo)\s*(vi|iv|iii|ii|i|[1-6])(?:\s|$)", text)
    if not match:
        return text
    raw = match.group(1).upper()
    roman_values = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
    number = roman_values.get(raw)
    if number is None and raw.isdigit():
        number = int(raw)
    return f"clei {number}" if number else text


def curriculum_topics(buffer, subject, group, workbook=None):
    """Lee únicamente la malla curricular correspondiente a la materia y al CLEI."""
    if workbook is None:
        from openpyxl import load_workbook
        buffer.seek(0)
        workbook = load_workbook(buffer, data_only=True, read_only=True)

    subject_key = normalize_header(subject)
    subject_aliases = {
        "matematicas": {"mallacurrimat", "mallacurricularmat", "mallamat"},
        "biologia": {"mallacurribio", "mallacurricularbio", "mallabio"},
    }
    sheet_aliases = subject_aliases.get(subject_key, set())
    requested_group = curriculum_group_key(group)
    # El menú agrupa CLEI 5 y CLEI 6, pero la malla debe salir únicamente de
    # la columna CLEI 5.
    if requested_group == "clei 5-6" or normalize_header(group).replace(" ", "") in {"clei5-6", "cleiv-vi"}:
        requested_group = "clei 5"
    # CLEI 1 no corresponde a estas dos materias en la planeación docente.
    # Se muestra explícitamente para que el usuario pueda registrar N/A y no
    # se herede por error el primer tema de la malla.
    if requested_group == "clei 1":
        return ["N/A"]
    topics = []
    seen_topics = set()
    topic_headers = {"tema", "temas", "temacurricular", "temascurriculares", "ej tematico", "ejetematico", "eje tematico", "contenido", "contenidos", "saber", "saberes"}
    group_headers = {"clei", "nivel", "grado", "grupo"}

    def is_topic_header(value):
        normalized = normalize_header(value).strip()
        if normalized in topic_headers:
            return True
        return bool(re.match(r"^(tema|temas|contenido|contenidos|eje tematic|saber|saberes)(?:\s|/|-|:|\(|$)", normalized))

    def is_numeric(value):
        text = normalize_header(value)
        return bool(re.fullmatch(r"(?:p(?:ag|agina)?s?\.?\s*)?\d+(?:[.,]\d+)?(?:\s*(?:[-–/]|a|y)\s*\d+(?:[.,]\d+)?)?", text))

    def header_group_key(value):
        """Acepta encabezados como CLEI I, CLEI 1, I o 1."""
        text = normalize_header(value).strip()
        if re.fullmatch(r"(?:vi|iv|iii|ii|i|[1-6])", text):
            raw = text.upper()
            roman_values = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
            number = roman_values.get(raw)
            if number is None and raw.isdigit():
                number = int(raw)
            return f"clei {number}" if number else ""
        return curriculum_group_key(value) if re.search(r"(?:clei|nivel|grado|grupo)", text) else ""

    for worksheet in workbook.worksheets:
        sheet_key = re.sub(r"[^a-z0-9]", "", normalize_header(worksheet.title))
        # No usar coincidencias parciales (por ejemplo, una hoja de clases o de
        # planeación que también contenga la palabra "biología").
        if sheet_key not in sheet_aliases:
            continue

        rows = [[clean_text(value) for value in values] for values in worksheet.iter_rows(values_only=True)]
        rows = [cells for cells in rows if any(cells)]
        if not rows:
            continue

        # Algunas mallas tienen una fila de encabezados (por ejemplo, la fila
        # 14) con un CLEI por columna y los temas debajo de cada columna:
        #     CLEI I | CLEI II | CLEI III ...
        #     Tema 1  | Tema 1   | Tema 1    ...
        # En ese formato no hay una columna "CLEI" para filtrar por fila.
        horizontal_candidates = []
        for row_index, cells in enumerate(rows[:50]):
            columns_by_group = {}
            for column, cell in enumerate(cells):
                group_key = header_group_key(cell)
                if group_key:
                    columns_by_group[column] = group_key
            if len(set(columns_by_group.values())) >= 2:
                has_clei_label = any("clei" in normalize_header(cell) for cell in cells)
                horizontal_candidates.append((has_clei_label, len(columns_by_group), row_index, columns_by_group))

        horizontal_header = None
        if horizontal_candidates:
            # Se prioriza una fila que diga explícitamente CLEI; si la malla
            # solo usa 1, 2, 3..., se toma la fila con más columnas numeradas.
            _, _, header_row_index, columns_by_group = max(horizontal_candidates, key=lambda item: (item[0], item[1], -item[2]))
            horizontal_header = (header_row_index, columns_by_group)

        if horizontal_header:
            header_row_index, columns_by_group = horizontal_header
            for column, column_group in columns_by_group.items():
                if column_group != requested_group:
                    continue
                for cells in rows[header_row_index + 1:]:
                    if column >= len(cells):
                        continue
                    topic = cells[column]
                    if not topic or is_numeric(topic) or is_topic_header(topic):
                        continue
                    topic_key = normalize_header(topic)
                    if topic_key not in seen_topics:
                        seen_topics.add(topic_key)
                        topics.append(topic)
            continue

        # Primero se localiza la cabecera. Si no existe una cabecera estándar,
        # se elige la columna con más texto y se descartan columnas numéricas
        # (consecutivos, códigos o indicadores de la malla).
        header_topic_index = None
        header_group_index = None
        header_row_index = None
        for row_index, cells in enumerate(rows[:50]):
            normalized = [normalize_header(value) for value in cells]
            topic_index = next((i for i, value in enumerate(normalized) if is_topic_header(value)), None)
            if topic_index is not None:
                header_topic_index = topic_index
                header_group_index = next((i for i, value in enumerate(normalized) if value in group_headers), None)
                header_row_index = row_index
                break

        if header_topic_index is None:
            max_columns = max(len(row) for row in rows)
            scores = []
            for column in range(max_columns):
                values = [row[column] for row in rows if column < len(row) and row[column]]
                text_values = [value for value in values if not is_numeric(value)]
                scores.append((len(text_values), sum(len(value) for value in text_values), column))
            header_topic_index = max(scores)[2] if scores else 0
            header_row_index = -1

        for cells in rows[header_row_index + 1:]:
            topic = cells[header_topic_index] if header_topic_index < len(cells) else ""
            if not topic or is_numeric(topic) or is_topic_header(topic):
                continue

            if header_group_index is not None and header_group_index < len(cells):
                row_group = curriculum_group_key(cells[header_group_index])
                if row_group and row_group != requested_group:
                    continue

            topic_key = normalize_header(topic)
            if topic_key not in seen_topics:
                seen_topics.add(topic_key)
                topics.append(topic)
    return topics


def curriculum_topic_pages(buffer, subject, group, topics=None, workbook=None):
    """Obtiene la página que está inmediatamente a la derecha de cada tema.

    La malla usa una distribución horizontal por CLEI. Esta lectura conserva la
    función de temas existente y busca la página en la celda contigua, aceptando
    valores como ``12``, ``12-13`` o ``Pág. 12``.
    """
    from openpyxl import load_workbook

    if workbook is None:
        buffer.seek(0)
        workbook = load_workbook(buffer, data_only=True, read_only=True)
    topics = topics if topics is not None else curriculum_topics(buffer, subject, group, workbook=workbook)
    topic_keys = {normalize_header(topic): topic for topic in topics if clean_text(topic) and clean_text(topic).upper() != "N/A"}
    pages = {topic: "" for topic in topics}
    if not topic_keys:
        return pages

    subject_key = normalize_header(subject)
    subject_aliases = {
        "matematicas": {"mallacurrimat", "mallacurricularmat", "mallamat"},
        "biologia": {"mallacurribio", "mallacurricularbio", "mallabio"},
    }
    sheet_aliases = subject_aliases.get(subject_key, set())

    def is_page_value(value):
        text = clean_text(value)
        normalized = normalize_header(text)
        return bool(re.fullmatch(r"(?:p(?:ag|agina)?s?\.?\s*)?\d+(?:\.0)?(?:\s*(?:[-–/]|a|y)\s*\d+(?:\.0)?)?", normalized))

    def normalize_page(value):
        text = clean_text(value)
        # Excel puede entregar un número entero como 77.0 cuando la celda
        # tiene formato numérico. En la planeación debe verse simplemente 77.
        text = re.sub(r"(?<=\d)\.0(?=\s|$)", "", text)
        return text

    for worksheet in workbook.worksheets:
        sheet_key = re.sub(r"[^a-z0-9]", "", normalize_header(worksheet.title))
        if sheet_key not in sheet_aliases:
            continue
        rows = [[clean_text(value) for value in values] for values in worksheet.iter_rows(values_only=True)]
        for row_index, cells in enumerate(rows):
            for column, cell in enumerate(cells):
                topic = topic_keys.get(normalize_header(cell))
                if not topic:
                    continue

                # Formato habitual: el número de página está inmediatamente
                # a la derecha del tema. También se aceptan hasta tres celdas
                # siguientes porque algunas mallas dejan columnas vacías.
                for candidate in cells[column + 1:column + 4]:
                    if is_page_value(candidate):
                        pages[topic] = normalize_page(candidate)
                        break
                if pages[topic]:
                    continue

                # Algunos archivos colocan la página debajo del tema o usan
                # una celda combinada. Revisamos la fila siguiente y la celda
                # contigua para no perder el vínculo tema-página.
                for next_row in rows[row_index + 1:row_index + 3]:
                    for candidate_column in (column, column + 1, column + 2):
                        if candidate_column < len(next_row) and is_page_value(next_row[candidate_column]):
                            pages[topic] = normalize_page(next_row[candidate_column])
                            break
                    if pages[topic]:
                        break
        break
    return pages


def next_curriculum_topic(topics, current_theme):
    if not topics:
        return ""
    current_key = normalize_header(current_theme)
    for index, topic in enumerate(topics):
        topic_key = normalize_header(topic)
        if topic_key == current_key or current_key in topic_key or topic_key in current_key:
            return topics[index + 1] if index + 1 < len(topics) else ""
    return topics[0]


def append_planning_rows(rows):
    service, file_id = get_sheets_service()
    by_subject = {"Matemáticas": "Matemáticas", "Biología": "Biología"}
    written=[]
    for row in rows:
        sheet = by_subject[row["subject"]]
        values=[["", row["week"], row["date_label"], row["group"], row["theme"], "", row["objective"], row["activity"], row["status"]]]
        service.spreadsheets().values().append(
            spreadsheetId=file_id, range=f"'{sheet}'!A:I", valueInputOption="USER_ENTERED", insertDataOption="INSERT_ROWS", body={"values": values}
        ).execute()
        written.append(f"{sheet} / {row['group']}")
    return written


def download_excel_from_drive():
    """Fuente base: estudiantes, asistencia y grupos. No se reemplaza."""
    _, file_id = get_drive_service()
    return download_drive_file(file_id)


def download_planning_from_drive():
    """Fuente adicional: planeación, clases, materiales y análisis de planeación."""
    file_id = os.environ.get("PLANNING_GOOGLE_DRIVE_FILE_ID", DEFAULT_PLANNING_DRIVE_FILE_ID)
    return download_drive_file(file_id)


def download_external_subjects():
    """Consulta solo valores de las dos planillas externas, sin exportar XLSX."""
    if (
        EXTERNAL_SUBJECTS_CACHE["records"] is not None
        and time.monotonic() - EXTERNAL_SUBJECTS_CACHE["loaded_at"] < EXTERNAL_SUBJECTS_CACHE_SECONDS
    ):
        return EXTERNAL_SUBJECTS_CACHE["records"], EXTERNAL_SUBJECTS_CACHE["metadata"]

    sources = [
        ("Alta y CLEI normal", EXTERNAL_HIGH_CLEI_FILE_ID),
        ("Multigrado / Mediana", EXTERNAL_MULTIGRADE_FILE_ID),
    ]
    records = []
    exam_results = []
    metadata = []
    service_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_json:
        raise RuntimeError("Falta GOOGLE_SERVICE_ACCOUNT_JSON en Render.")
    credentials = service_account.Credentials.from_service_account_info(
        json.loads(service_json), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    for source, file_id in sources:
        spreadsheet = service.spreadsheets().get(
            spreadsheetId=file_id,
            fields="spreadsheetId,properties(title),sheets(properties(title,gridProperties(rowCount,columnCount)))",
        ).execute()
        ranges = []
        sheet_ranges = []
        for sheet in spreadsheet.get("sheets", []):
            properties = sheet.get("properties", {})
            title = properties.get("title", "")
            grid = properties.get("gridProperties", {})
            row_limit = 2000 if source == "Alta y CLEI normal" and title.strip().lower() in {"e", "9", "10"} else 250
            rows = min(int(grid.get("rowCount", 100)), row_limit)
            columns = min(int(grid.get("columnCount", 26)), 40)
            end_column = chr(64 + columns) if columns <= 26 else "AN"
            ranges.append(f"'{title}'!A1:{end_column}{rows}")
            sheet_ranges.append((title, rows, end_column))
        batch_response = service.spreadsheets().values().batchGet(
            spreadsheetId=file_id,
            ranges=ranges,
            majorDimension="ROWS",
        ).execute()
        for (title, _, _), value_range in zip(
            sheet_ranges,
            batch_response.get("valueRanges", []),
        ):
            # Las hojas 9 y 10 son evaluaciones y solo deben aparecer en
            # Estudiantes, nunca como materias/clases de Todas las materias.
            if normalize(title) not in {"9", "10"}:
                records.extend(parse_values(
                    value_range.get("values", []),
                    title,
                    source,
                    default_year=colombia_today().year,
                ))
            exam_results.extend(parse_exam_results(
                value_range.get("values", []),
                title,
                source,
            ))
        metadata.append({"source": source, "name": spreadsheet.get("properties", {}).get("title", "")})
    records = consolidate_records(records)
    # Las planillas conservan encabezados históricos y, ocasionalmente,
    # fechas futuras de programación. Todas las materias debe mostrar únicamente
    # clases del ciclo académico actual que ya pudieron dictarse.
    today = colombia_today()
    records = [
        item for item in records
        if item.get("class_date")
        and CYCLE_START <= item["class_date"] <= today
    ]
    EXTERNAL_SUBJECTS_CACHE["records"] = records
    EXTERNAL_SUBJECTS_CACHE["exam_results"] = exam_results
    EXTERNAL_SUBJECTS_CACHE["metadata"] = metadata
    EXTERNAL_SUBJECTS_CACHE["loaded_at"] = time.monotonic()
    return records, metadata


def upload_planning_to_drive(buffer, metadata=None, created=None):
    """Actualiza el archivo de planeación, Excel o Google Sheets."""
    if metadata and metadata.get("mimeType") == "application/vnd.google-apps.spreadsheet":
        return update_native_google_sheet(created or [])

    service, file_id = get_planning_drive_service()
    buffer.seek(0)
    media = MediaIoBaseUpload(
        buffer,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        resumable=False,
    )
    return service.files().update(
        fileId=file_id,
        media_body=media,
        fields="id,name,modifiedTime",
    ).execute()


def update_native_google_sheet(created):
    """Crea los bloques nuevos directamente en un Google Sheet nativo."""
    if not created:
        return {"id": os.environ.get("PLANNING_GOOGLE_DRIVE_FILE_ID", DEFAULT_PLANNING_DRIVE_FILE_ID)}

    service, file_id = get_sheets_service()
    spreadsheet = service.spreadsheets().get(
        spreadsheetId=file_id,
        fields="sheets(properties(sheetId,title))",
    ).execute()
    sheet_ids = {
        item["properties"]["title"]: item["properties"]["sheetId"]
        for item in spreadsheet.get("sheets", [])
    }
    requests = []
    cleis = ["CLEI I", "CLEI II", "CLEI III", "CLEI IV", "CLEI V", "CLEI VI"]

    for item in created:
        subject = item["subject"]
        sheet_id = sheet_ids.get(subject)
        if sheet_id is None:
            raise RuntimeError(f"No existe la pestaña '{subject}' en el Google Sheet.")
        target_start, target_end = [int(value) for value in item["rows"].split("-")]
        target_start_index = target_start - 1
        target_end_index = target_end
        source_start_index = target_start_index - len(cleis)

        # Copia estilos, bordes, formatos y dimensiones visuales del bloque anterior.
        requests.append({
            "copyPaste": {
                "source": {
                    "sheetId": sheet_id,
                    "startRowIndex": source_start_index,
                    "endRowIndex": target_start_index,
                    "startColumnIndex": 1,
                    "endColumnIndex": 9,
                },
                "destination": {
                    "sheetId": sheet_id,
                    "startRowIndex": target_start_index,
                    "endRowIndex": target_end_index,
                    "startColumnIndex": 1,
                    "endColumnIndex": 9,
                },
                "pasteType": "PASTE_ALL",
            }
        })
        # Limpia todos los campos editables, incluido Estado (columna I).
        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": target_start_index,
                    "endRowIndex": target_end_index,
                    "startColumnIndex": 4,
                    "endColumnIndex": 9,
                },
                "cell": {},
                "fields": "userEnteredValue",
            }
        })
        # Define semana, rango de fechas y CLEI, y conserva vacíos los demás cuadros.
        requests.append({
            "updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": target_start_index, "columnIndex": 1},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": f"Semana {item['week']}"}}, {"userEnteredValue": {"stringValue": item["date"]}}]}],
                "fields": "userEnteredValue",
            }
        })
        requests.append({
            "updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": target_start_index, "columnIndex": 3},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": clei}}]} for clei in cleis],
                "fields": "userEnteredValue",
            }
        })
        requests.append({
            "updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": target_start_index, "columnIndex": 4},
                "rows": [
                    {"values": [
                        {"userEnteredValue": {"stringValue": cell.get("theme", "")}},
                        {"userEnteredValue": {"stringValue": cell.get("page", "")}},
                        {"userEnteredValue": {"stringValue": cell.get("objective", "")}},
                        {"userEnteredValue": {"stringValue": cell.get("activity", "")}},
                        {"userEnteredValue": {"stringValue": cell.get("status", "")}},
                    ]}
                    for cell in item.get("cells", [])
                ],
                "fields": "userEnteredValue",
            }
        })
        # Replica las celdas fusionadas de semana y fecha en el nuevo bloque.
        requests.extend([
            {"mergeCells": {"range": {"sheetId": sheet_id, "startRowIndex": target_start_index, "endRowIndex": target_end_index, "startColumnIndex": 1, "endColumnIndex": 2}, "mergeType": "MERGE_ALL"}},
            {"mergeCells": {"range": {"sheetId": sheet_id, "startRowIndex": target_start_index, "endRowIndex": target_end_index, "startColumnIndex": 2, "endColumnIndex": 3}, "mergeType": "MERGE_ALL"}},
        ])

    return service.spreadsheets().batchUpdate(
        spreadsheetId=file_id,
        body={"requests": requests},
    ).execute()


def planning_sheet_names(selected_subjects):
    allowed = {"Matemáticas", "Biología"}
    return [subject for subject in selected_subjects if subject in allowed]


def last_planning_block(worksheet):
    """Encuentra el último bloque de seis filas identificado por 'Semana N'."""
    matches = []
    for row_number in range(1, worksheet.max_row + 1):
        value = clean_text(worksheet.cell(row_number, 2).value)
        match = re.search(r"semana\s+(\d+)", value, re.IGNORECASE)
        if match:
            matches.append((int(match.group(1)), row_number))
    if not matches:
        raise RuntimeError(f"No se encontró una fila de semana en la hoja {worksheet.title}.")
    return max(matches, key=lambda item: (item[0], item[1]))


def copy_cell_style(source, target):
    from copy import copy
    if source.has_style:
        target._style = copy(source._style)
    if source.number_format:
        target.number_format = source.number_format
    if source.alignment:
        target.alignment = copy(source.alignment)
    if source.protection:
        target.protection = copy(source.protection)


def next_planning_week_range(value):
    """Devuelve el rango lunes-viernes de la semana siguiente."""
    from datetime import timedelta

    months = {
        "enero": 1, "febrero": 2, "marzo": 3, "abril": 4,
        "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
        "septiembre": 9, "setiembre": 9, "octubre": 10,
        "noviembre": 11, "diciembre": 12,
    }
    if isinstance(value, datetime):
        source_start = value.date()
    elif isinstance(value, date):
        source_start = value
    else:
        text = clean_text(value).lower()
        del_range_match = re.search(
            r"del\s+(\d{1,2})\s+de\s+([a-záéíóú]+)\s+al\s+"
            r"\d{1,2}\s+de\s+([a-záéíóú]+)(?:\s+de\s+(\d{4}))?",
            text,
        )
        range_match = re.search(
            r"(\d{1,2})\s*(?:al|a|[-–])\s*(\d{1,2})\s+de\s+"
            r"([a-záéíóú]+)\s+de\s+(\d{4})",
            text,
        )
        single_match = re.search(
            r"(\d{1,2})\s+de\s+([a-záéíóú]+)\s+de\s+(\d{4})",
            text,
        )
        if del_range_match:
            day, month_name = int(del_range_match.group(1)), del_range_match.group(2)
            year = int(del_range_match.group(4) or colombia_today().year)
        elif range_match:
            day, month_name, year = int(range_match.group(1)), range_match.group(3), int(range_match.group(4))
        elif single_match:
            day, month_name, year = int(single_match.group(1)), single_match.group(2), int(single_match.group(3))
        else:
            raise ValueError(f"No se pudo interpretar la fecha de planeación: {value}")
        month = months.get(month_name)
        if not month:
            raise ValueError(f"Mes no válido en la fecha de planeación: {value}")
        source_start = date(year, month, day)

    next_monday = source_start - timedelta(days=source_start.weekday()) + timedelta(days=7)
    next_friday = next_monday + timedelta(days=4)
    month_names = [
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ]
    if next_monday.month == next_friday.month:
        return f"{next_monday.day} al {next_friday.day} de {month_names[next_monday.month - 1]} de {next_friday.year}"
    return (
        f"{next_monday.day} de {month_names[next_monday.month - 1]} "
        f"al {next_friday.day} de {month_names[next_friday.month - 1]} de {next_friday.year}"
    )


def create_empty_planning_blocks(buffer, selected_subjects, decisions=None, curriculum_buffer=None, selected_cleis=None, selected_themes=None, selected_objectives=None, selected_articulations=None, selected_pages=None):
    """Crea la semana: CLEI seleccionados reciben tema de la malla; los demás heredan la semana anterior."""
    from copy import copy
    from openpyxl import load_workbook

    selected_subjects = planning_sheet_names(selected_subjects)
    decisions = decisions or {}
    selected_cleis = selected_cleis or {}
    selected_themes = selected_themes or {}
    selected_objectives = selected_objectives or {}
    selected_articulations = selected_articulations or {}
    selected_pages = selected_pages or {}
    if not selected_subjects:
        raise ValueError("Selecciona al menos una materia válida.")

    buffer.seek(0)
    workbook = load_workbook(buffer)
    created = []
    already_exists = []
    # El archivo conserva seis filas; CLEI V y CLEI VI reciben el mismo tema
    # cuando el menú agrupa ambos como CLEI 5-6.
    cleis = ["CLEI I", "CLEI II", "CLEI III", "CLEI IV", "CLEI V", "CLEI VI"]

    for subject in selected_subjects:
        if subject not in workbook.sheetnames:
            raise RuntimeError(f"No existe la hoja '{subject}' en el archivo de planeación.")
        worksheet = workbook[subject]
        last_week, source_start = last_planning_block(worksheet)
        source_end = source_start + len(cleis) - 1
        target_start = source_end + 1
        target_end = target_start + len(cleis) - 1
        next_week = last_week + 1

        # Si el bloque siguiente ya contiene la semana, no lo duplica.
        existing_next = clean_text(worksheet.cell(target_start, 2).value)
        if re.fullmatch(rf"Semana\s+{next_week}", existing_next, re.IGNORECASE):
            already_exists.append(f"{subject} / Semana {next_week}")
            continue

        new_cells = []
        # Replica estilos, bordes, alineación, alturas y formatos de B:I.
        # La nueva semana recibe la decisión elegida para cada CLEI.
        for offset, clei in enumerate(cleis):
            source_row = source_start + offset
            target_row = target_start + offset
            prior = {
                "theme": worksheet.cell(source_row, 5).value,
                "observations": worksheet.cell(source_row, 6).value,
                "objective": worksheet.cell(source_row, 7).value,
                "activity": worksheet.cell(source_row, 8).value,
                "status": worksheet.cell(source_row, 9).value,
            }
            worksheet.row_dimensions[target_row].height = worksheet.row_dimensions[source_row].height
            worksheet.row_dimensions[target_row].hidden = worksheet.row_dimensions[source_row].hidden
            for column in range(2, 10):
                copy_cell_style(worksheet.cell(source_row, column), worksheet.cell(target_row, column))
                worksheet.cell(target_row, column).value = None
            worksheet.cell(target_row, 4).value = clei
            if clei == "CLEI I":
                # CLEI 1 no participa en esta planeación, pero la fila debe
                # conservarse para no romper la estructura del bloque en Drive.
                # Todos sus cuadros editables quedan explícitamente en N/A.
                for column in range(5, 10):
                    worksheet.cell(target_row, column).value = "N/A"
                new_cells.append({
                    "group": clei, "theme": "N/A", "page": "N/A",
                    "objective": "N/A", "activity": "N/A", "status": "N/A",
                    "mode": "no_aplica",
                })
                continue
            grouped_5_6 = clei in {"CLEI V", "CLEI VI"} and "CLEI 5-6" in selected_cleis.get(subject, [])
            if clei in selected_cleis.get(subject, []) or grouped_5_6:
                theme = selected_themes.get((subject, "CLEI 5-6"), "") if grouped_5_6 else selected_themes.get((subject, clei), "")
                objective_key = (subject, "CLEI 5-6") if grouped_5_6 else (subject, clei)
                objective = selected_objectives.get(objective_key, "")
                activity = selected_articulations.get(objective_key, "")
                if not theme:
                    raise ValueError(f"Selecciona un tema de la malla para {subject} / {clei}.")
                page = selected_pages.get(objective_key, "")
                # La columna F del archivo de planeación es una sola casilla
                # destinada a la página; se escribe únicamente su valor.
                observations = page
                status = "TEMA SELECCIONADO DE LA MALLA"
            else:
                theme = prior["theme"]
                observations = prior["observations"]
                objective = prior["objective"]
                activity = prior["activity"]
                status = prior["status"]
            worksheet.cell(target_row, 5).value = theme
            worksheet.cell(target_row, 6).value = observations
            worksheet.cell(target_row, 7).value = objective
            worksheet.cell(target_row, 8).value = activity
            worksheet.cell(target_row, 9).value = status
            new_cells.append({"group": clei, "theme": clean_text(theme), "page": clean_text(observations), "objective": clean_text(objective), "activity": clean_text(activity), "status": clean_text(status), "mode": "malla" if clei in selected_cleis.get(subject, []) or grouped_5_6 else "heredado"})

        # La semana y la fecha ocupan verticalmente todo el bloque, como en el archivo original.
        for merged_range in (f"B{target_start}:B{target_end}", f"C{target_start}:C{target_end}"):
            worksheet.merge_cells(merged_range)
        worksheet.cell(target_start, 2).value = f"Semana {next_week}"
        next_date_range = next_planning_week_range(worksheet.cell(source_start, 3).value)
        worksheet.cell(target_start, 3).value = next_date_range

        created.append({
            "subject": subject,
            "week": next_week,
            "rows": f"{target_start}-{target_end}",
            "date": next_date_range,
            "cells": new_cells,
        })

    buffer_out = io.BytesIO()
    workbook.save(buffer_out)
    buffer_out.seek(0)
    return buffer_out, created, already_exists


def read_planning_rows(buffer):
    from openpyxl import load_workbook

    buffer.seek(0)
    workbook = load_workbook(buffer, data_only=True, read_only=True)
    classes = []
    for worksheet in workbook.worksheets:
        sheet_name = clean_text(worksheet.title)
        normalized_sheet = normalize_header(sheet_name)
        if normalized_sheet not in PLANNING_SHEETS:
            continue
        rows = list(worksheet.iter_rows(values_only=True))
        for row in rows[1:]:
            values = list(row)
            if not any(clean_text(value) for value in values):
                continue
            if normalized_sheet in {"tecnico laboral", "comunidad terapeutica"}:
                group = sheet_name
                subject = clean_text(values[0]) if len(values) > 0 else ""
                class_date = values[1] if len(values) > 1 else None
                theme = clean_text(values[2]) if len(values) > 2 else ""
                observations = clean_text(values[3]) if len(values) > 3 else ""
                week = clean_text(values[4]) if len(values) > 4 else ""
                drive_link = clean_text(values[6]) if len(values) > 6 else ""
            else:
                group = clean_text(values[0]) if len(values) > 0 else ""
                subject = clean_text(values[1]) if len(values) > 1 else ""
                class_date = values[2] if len(values) > 2 else None
                theme = clean_text(values[3]) if len(values) > 3 else ""
                observations = clean_text(values[4]) if len(values) > 4 else ""
                week = clean_text(values[5]) if len(values) > 5 else ""
                drive_link = clean_text(values[7]) if len(values) > 7 else ""
            normalized_date = parse_date(class_date)
            if not normalized_date:
                continue
            context = classify_context(sheet_name, group)
            no_class = is_no_class(theme, observations)
            cycle = cycle_for_date(normalized_date)
            classes.append({
                "date": normalized_date,
                "date_label": format_date(normalized_date),
                "context": context,
                "context_class": {
                    "Multigrado": "multi",
                    "Técnico Laboral": "tecnico",
                    "Comunidad Terapéutica": "terapeutica",
                    "Alta": "alta",
                }[context],
                "group": group or sheet_name,
                "subject": subject or "Sin asignatura",
                "theme": theme or "Sin tema registrado",
                "observations": observations,
                "week": week,
                "cycle": cycle["cycle"] if cycle else None,
                "cycle_week": cycle["week"] if cycle else None,
                "no_class": no_class,
                "novelty": observations if no_class and observations else (theme if no_class else ""),
                "drive_link": drive_link,
                "source": sheet_name,
            })
    classes.sort(key=lambda item: item["date"], reverse=True)
    return classes


def read_additional_planning_rows(buffer):
    """Lee la hoja adicional con pestañas de materia y filas por semana/CLEI."""
    from openpyxl import load_workbook
    buffer.seek(0)
    workbook = load_workbook(buffer, data_only=True, read_only=True)
    planning = []
    months = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
    for worksheet in workbook.worksheets:
        sheet_name = clean_text(worksheet.title)
        subject_key = normalize_header(sheet_name)
        if subject_key not in {"matematicas", "biologia", "ciencias naturales", "cienciasnaturales"}:
            continue
        subject = "Matemáticas" if subject_key == "matematicas" else ("Biología" if subject_key == "biologia" else "Ciencias Naturales")
        current_week = ""
        current_range = ""
        block_rows_seen = 0
        for row in worksheet.iter_rows(values_only=True):
            values = list(row)
            cells = [clean_text(value) for value in values]
            if len(cells) > 1 and re.match(r"^semana\s+\d+", cells[1], re.IGNORECASE):
                current_week = cells[1]
                current_range = cells[2] if len(cells) > 2 else ""
                block_rows_seen = 0
            # Formato real: columna D = CLEI, E = tema, G = objetivo, H = actividad, I = estado.
            group = cells[3] if len(cells) > 3 else ""
            theme = cells[4] if len(cells) > 4 else ""
            objective = cells[6] if len(cells) > 6 else ""
            activity = cells[7] if len(cells) > 7 else ""
            status = cells[8] if len(cells) > 8 else ""
            group = normalize_planning_clei(group)
            if group:
                block_rows_seen += 1
            # Una fila que conserva solo semana/CLEI después de borrar una
            # prueba no es una planeación válida y no debe reaparecer como
            # "Pendiente" en la plataforma.
            if not group or not current_week or block_rows_seen > 6:
                continue
            if not any((theme, objective, activity, status)):
                continue
            if theme.upper() == "N/A":
                theme = "Sin planeación registrada"
            observations = " | ".join(item for item in (objective, activity, status) if item and item.upper() != "N/A")
            planning.append({
                "date": date(2026, 1, 1), "date_label": current_range or "Fecha por definir",
                "context": "Alta", "context_class": "alta", "group": group,
                "subject": subject, "theme": theme or "Sin tema registrado", "observations": observations,
                "objective": objective or "No registrado", "activity": activity or "No registrada", "status": status or "Pendiente por diligenciar",
                "week": current_week, "week_number": int(re.search(r"\d+", current_week).group()) if re.search(r"\d+", current_week) else 999, "cycle": None, "cycle_week": None,
                "no_class": False, "novelty": "", "drive_link": "", "source": sheet_name,
            })
    clei_order = {"CLEI 1": 1, "CLEI 2": 2, "CLEI 3": 3, "CLEI 4": 4, "CLEI 5-6": 5}
    planning.sort(key=lambda item: (item["week_number"], clei_order.get(item["group"], 99), item["subject"]))
    # CLEI V y CLEI VI comparten la misma planeación. Al normalizarlos a CLEI 5-6,
    # consolidamos duplicados para mostrar una sola tarjeta por semana y materia.
    consolidated = []
    seen = {}
    for item in planning:
        if item["group"] != "CLEI 5-6":
            consolidated.append(item)
            continue
        # V y VI representan el mismo CLEI: una sola tarjeta por semana y materia,
        # incluso si una de las dos filas tiene una variación menor en el texto.
        key = (item["week_number"], normalize_header(item["subject"]))
        previous_index = seen.get(key)
        if previous_index is None:
            seen[key] = len(consolidated)
            consolidated.append(item)
        else:
            previous = consolidated[previous_index]
            # Conserva el registro con más información, sin duplicar la tarjeta.
            current_score = len(item.get("objective", "")) + len(item.get("activity", ""))
            previous_score = len(previous.get("objective", "")) + len(previous.get("activity", ""))
            if current_score > previous_score:
                consolidated[previous_index] = item
    return consolidated


def latest_planned_topic_by_clei(planning):
    """Obtiene el último tema vigente de la planeación adicional para cada CLEI."""
    cleis = ["CLEI 2", "CLEI 3", "CLEI 4", "CLEI 5-6"]
    latest = {clei: None for clei in cleis}
    for item in planning or []:
        clei = normalize_planning_clei(item.get("group", ""))
        if clei not in latest:
            continue
        theme = clean_text(item.get("theme", ""))
        if not theme or normalize_header(theme) in {"sin tema registrado", "n/a"}:
            continue
        previous = latest[clei]
        if previous is None or (
            item.get("week_number", 0),
            normalize_header(item.get("subject", "")),
        ) >= (
            previous.get("week_number", 0),
            normalize_header(previous.get("subject", "")),
        ):
            latest[clei] = {
                "clei": clei,
                "subject": item.get("subject", "Sin asignatura"),
                "theme": theme,
                "week": item.get("week", "Semana no especificada"),
                "week_number": item.get("week_number", 0),
                "date_label": item.get("date_label", "Fecha por definir"),
            }
    return latest


def latest_planning_by_subject_group(planning):
    """Devuelve el último registro de Planeación por materia y CLEI.

    ``planning`` debe provenir de ``read_additional_planning_rows`` y no del
    archivo base de asistencia. La semana es la referencia principal para
    evitar que un CLEI termine mostrando el tema de otro CLEI.
    """
    latest = {}
    subject_names = {
        "matematicas": "Matemáticas",
        "biologia": "Biología",
        "ciencias naturales": "Biología",
    }
    menu_clei = {
        "CLEI 2": "CLEI II",
        "CLEI 3": "CLEI III",
        "CLEI 4": "CLEI IV",
        "CLEI 5-6": "CLEI 5-6",
    }
    valid_cleis = set(menu_clei)

    for item in planning or []:
        subject_key = normalize_header(item.get("subject", ""))
        display_subject = subject_names.get(subject_key)
        raw_group = clean_text(item.get("group", ""))
        raw_source = normalize_header(item.get("source", ""))
        raw_context = normalize_header(item.get("context", ""))
        # Actualizar planeación trabaja únicamente con Alta. Multigrado se
        # deriva de Alta y nunca puede aportar el último tema de un CLEI.
        if "multigrado" in normalize_header(raw_group) or "multigrado" in raw_source or "multigrado" in raw_context:
            continue
        if raw_context and raw_context != "alta":
            continue
        clei = normalize_planning_clei(raw_group)
        theme = clean_text(item.get("theme", ""))
        if not display_subject or clei not in valid_cleis:
            continue
        if not theme or normalize_header(theme) in {"sin tema registrado", "sin planeacion registrada", "n/a"}:
            continue
        try:
            week_number = int(item.get("week_number") or 0)
        except (TypeError, ValueError):
            week_number = 0
        if not week_number:
            week_match = re.search(r"semana\s*(\d+)", clean_text(item.get("week", "")), re.IGNORECASE)
            week_number = int(week_match.group(1)) if week_match else 0
        class_date = item.get("date")
        date_order = class_date.toordinal() if hasattr(class_date, "toordinal") else 0
        display_clei = menu_clei.get(clei, clei)
        key = (display_subject, display_clei)
        candidate_order = (week_number, date_order, clean_text(item.get("week", "")), clean_text(item.get("date_label", "")))
        previous = latest.get(key)
        if previous is not None and candidate_order <= previous["_order"]:
            continue
        latest[key] = {
            "theme": theme,
            "date_label": item.get("date_label", "Fecha por definir"),
            "status": clean_text(item.get("status", "")) or "Pendiente por diligenciar",
            "execution_status": "Tema registrado en Planeación",
            "week": item.get("week", "Semana no especificada"),
            "week_number": week_number,
            "subject": display_subject,
            "clei": display_clei,
            "_order": candidate_order,
        }
    for item in latest.values():
        item.pop("_order", None)
    return latest
def latest_planned_topics_by_subject_clei(planning):
    """Obtiene el último tema planeado para Matemáticas/Ciencias y cada CLEI."""
    subjects = ("Matemáticas", "Ciencias Naturales")
    cleis = ("CLEI 2", "CLEI 3", "CLEI 4", "CLEI 5-6")
    latest = {subject: {clei: None for clei in cleis} for subject in subjects}
    for item in planning or []:
        subject_key = normalize_header(item.get("subject", ""))
        if "matematic" in subject_key:
            subject = "Matemáticas"
        elif "biolog" in subject_key or "ciencias natural" in subject_key or subject_key in {"ciencias", "ciencia"}:
            subject = "Ciencias Naturales"
        else:
            continue
        clei = normalize_planning_clei(item.get("group", ""))
        if clei not in latest[subject]:
            continue
        theme = clean_text(item.get("theme", ""))
        if not theme or normalize_header(theme) in {"sin tema registrado", "n/a"}:
            continue
        previous = latest[subject][clei]
        if previous is None or item.get("week_number", 0) >= previous.get("week_number", 0):
            latest[subject][clei] = {
                "clei": clei, "subject": subject, "theme": theme,
                "week": item.get("week", "Semana no especificada"),
                "week_number": item.get("week_number", 0),
                "date_label": item.get("date_label", "Fecha por definir"),
            }
    return latest


def planning_examples(buffer, subject, clei, limit=5):
    """Obtiene ejemplos previos de objetivo y actividad para materia/CLEI."""
    from openpyxl import load_workbook

    buffer.seek(0)
    workbook = load_workbook(buffer, data_only=True, read_only=True)
    worksheet = workbook[subject] if subject in workbook.sheetnames else None
    if worksheet is None:
        return []
    examples = []
    requested_group = normalize_planning_clei(clei)
    for values in worksheet.iter_rows(values_only=True):
        cells = [clean_text(value) for value in values]
        if len(cells) < 8:
            continue
        row_group = normalize_planning_clei(cells[3])
        objective = cells[6]
        articulation = cells[7]
        if row_group != requested_group or not objective or not articulation:
            continue
        examples.append({"objetivo": objective, "articulacion_monitor": articulation})
        if len(examples) >= limit:
            break
    return examples


def normalize_planning_clei(value):
    text = clean_text(value).upper().replace("-", " ")
    match = re.search(r"CLEI\s*([IVX]+|[1-6])", text)
    if not match:
        return ""
    raw = match.group(1)
    roman_values = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
    number = roman_values[raw] if raw in roman_values else (int(raw) if raw.isdigit() else None)
    if number is None:
        return ""
    if number in {5, 6}:
        return "CLEI 5-6"
    return f"CLEI {number}"


def normalize_header(value):
    text = clean_text(value).lower()
    return "".join(
        character for character in unicodedata.normalize("NFD", text)
        if unicodedata.category(character) != "Mn"
    )


def is_student_sheet(normalized_sheet):
    """Acepta únicamente hojas de notas/asistencia, nunca hojas de control."""
    if "control" in normalized_sheet or "clase" in normalized_sheet:
        return False
    if normalized_sheet.startswith(COMMUNITY_NOTES_SHEET_MARKER):
        return True
    return normalized_sheet in STUDENT_SHEETS


def sheet_context(normalized_sheet, group=""):
    text = f"{normalized_sheet} {normalize_header(group)}"
    if COMMUNITY_NOTES_SHEET_MARKER in text:
        return "Comunidad Terapéutica"
    if normalized_sheet == "mult. asistencia" or "multigrado" in text:
        return "Multigrado"
    return "Alta"


def available_contexts(records=None):
    """Catálogo estable: los filtros deben aparecer aunque una fuente no tenga filas."""
    return CONTEXT_OPTIONS.copy()


def find_column(headers, aliases, fallback=None):
    aliases = [normalize_header(alias) for alias in aliases]
    for index, header in enumerate(headers):
        normalized = normalize_header(header)
        if any(alias in normalized for alias in aliases):
            return index
    return fallback


def is_attendance_grades_sheet(headers):
    """Distingue la hoja de notas/asistencia de una hoja de control de clase."""
    normalized = [normalize_header(value) for value in headers if clean_text(value)]
    markers = ("asistencia", "asistio", "nota", "calificacion", "promedio", "observacion")
    return any(any(marker in header for marker in markers) for header in normalized)


def read_student_records(buffer):
    from openpyxl import load_workbook

    buffer.seek(0)
    workbook = load_workbook(buffer, data_only=True, read_only=True)
    records = []
    for worksheet in workbook.worksheets:
        sheet_name = clean_text(worksheet.title)
        normalized_sheet = normalize_header(sheet_name)
        if not is_student_sheet(normalized_sheet):
            continue
        rows = worksheet.iter_rows(values_only=True)
        header = list(next(rows, ()))
        if not is_attendance_grades_sheet(header):
            continue
        # The old fixed positions remain fallbacks, but headers take priority.
        date_col = find_column(header, ["fecha"], 0)
        name_col = find_column(header, ["nombre", "estudiante", "alumno"], 2)
        identification_col = find_column(header, ["identificacion", "documento", "cedula", "doc"], 3)
        clei_col = find_column(header, ["clei", "nivel"], 4)
        group_col = find_column(header, ["grupo"], 5)
        math_attendance_col = find_column(header, ["asistencia matematicas", "asistio matematicas", "matematicas asistencia", "matematicas asistio", "matematicas presente", "mate asistencia"], 8)
        math_grade_col = find_column(header, ["nota matematicas", "calificacion matematicas", "matematicas nota", "matematicas calificacion", "matematicas promedio"], 9)
        science_attendance_col = find_column(header, ["asistencia ciencias", "asistio ciencias", "ciencias asistencia", "ciencias asistio", "ciencias presente", "ciencias naturales asistencia"], 6)
        science_grade_col = find_column(header, ["nota ciencias", "calificacion ciencias", "ciencias nota", "ciencias calificacion", "ciencias naturales nota", "ciencias naturales promedio"], 7)
        observation_col = find_column(header, ["observacion", "observaciones"], 10)
        for row in rows:
            values = list(row)
            if not any(clean_text(value) for value in values):
                continue
            get = lambda index: values[index] if index is not None and index < len(values) else ""
            name = clean_text(get(name_col))
            identification = clean_text(get(identification_col))
            group = clean_text(get(group_col)) or sheet_name
            if not name and not identification:
                continue
            # Algunas pestañas de notas incluyen filas-resumen o filas de
            # asignatura dentro de la tabla; no son estudiantes.
            if normalize_header(name) in {"matematicas", "biologia", "ciencias naturales", "cienciasnaturales", "tema", "total", "promedio"}:
                continue
            clei_label = {
                "clei 2": "2", "clei 3a": "3A", "clei3b": "3B",
                "clei 4": "4", "clei 5-6": "5-6", "mult. asistencia": "Multigrado",
            }.get(normalized_sheet, clean_text(get(clei_col)))
            class_date = get(date_col)
            records.append({
                "sheet": sheet_name, "name": name, "identification": identification,
                "group": group,
                "context": sheet_context(normalized_sheet, group),
                "date": parse_date(class_date),
                "date_label": format_date(class_date) if parse_date(class_date) else "",
                "clei": clei_label,
                "science_attendance": clean_text(get(science_attendance_col)),
                "science_grade": clean_text(get(science_grade_col)),
                "math_attendance": clean_text(get(math_attendance_col)),
                "math_grade": clean_text(get(math_grade_col)),
                "observation": clean_text(get(observation_col)),
            })
    return records


def detect_probable_exits(records, classes):
    """Detecta posibles salidas: dos o más clases posteriores sin registro del estudiante."""
    class_dates = {}
    for item in classes:
        if item.get("no_class") or not item.get("date"):
            continue
        key = (item.get("group", ""), item.get("context", ""))
        class_dates.setdefault(key, set()).add(item["date"])
    students = {}
    for item in records:
        if not item.get("name") or not item.get("date"):
            continue
        key = (item["name"], item.get("identification", ""), item.get("group", ""))
        current = students.setdefault(key, {
            "name": item["name"], "identification": item.get("identification", ""),
            "group": item.get("group", ""), "context": item.get("context", ""),
            "clei": item.get("clei", ""), "last_date": item["date"],
        })
        current["last_date"] = max(current["last_date"], item["date"])
    exits = []
    for student in students.values():
        dates = sorted(date_value for date_value in class_dates.get((student["group"], student["context"]), set()) if date_value > student["last_date"])
        if len(dates) < 2:
            continue
        student["last_date_label"] = format_date(student["last_date"])
        student["latest_class_label"] = format_date(dates[-1])
        student["future_class_count"] = len(dates)
        student["days_since_last"] = (dates[-1] - student["last_date"]).days
        exits.append(student)
    return sorted(exits, key=lambda item: (-item["future_class_count"], item["last_date"], item["name"].lower()))


def build_student_matrix(records, clei_filter="", cycle_filter="", week_filter="", context_filter=""):
    filtered = [
        item for item in records
        if (not clei_filter or item["clei"] == clei_filter)
        and (not context_filter or item["context"] == context_filter)
        and (not cycle_filter or (cycle_for_date(item["date"]) and cycle_for_date(item["date"])["cycle"] == int(cycle_filter)))
        and (not week_filter or (cycle_for_date(item["date"]) and cycle_for_date(item["date"])["week"] == int(week_filter)))
    ]
    date_map = {}
    students = {}
    for item in filtered:
        if not item["date"]:
            continue
        date_key = item["date"].isoformat()
        date_map[date_key] = item["date_label"]
        student_key = (item["name"], item["identification"], item["group"])
        student = students.setdefault(student_key, {
            "name": item["name"],
            "group": item["group"],
            "clei": item["clei"],
            "dates": {},
            "math_grades": [],
            "science_grades": [],
            "math_absences": 0,
            "science_absences": 0,
        })
        cell = student["dates"].setdefault(date_key, {
            "science_attendance": "",
            "science_grade": "",
            "math_attendance": "",
            "math_grade": "",
        })
        cell["science_attendance"] = item["science_attendance"] or cell["science_attendance"]
        cell["science_grade"] = item["science_grade"] or cell["science_grade"]
        cell["math_attendance"] = item["math_attendance"] or cell["math_attendance"]
        cell["math_grade"] = item["math_grade"] or cell["math_grade"]
        if normalize_header(item["science_attendance"]) in {"no", "no asistio", "ausente", "inasistente"}:
            student["science_absences"] += 1
        if normalize_header(item["math_attendance"]) in {"no", "no asistio", "ausente", "inasistente"}:
            student["math_absences"] += 1
        for field, target in (("science_grade", "science_grades"), ("math_grade", "math_grades")):
            try:
                student[target].append(float(item[field].replace(",", ".")))
            except (AttributeError, TypeError, ValueError):
                pass

    dates = sorted(date_map.items(), reverse=True)
    matrix = []
    for student in sorted(students.values(), key=lambda value: value["name"].lower()):
        student["math_average"] = round(sum(student["math_grades"]) / len(student["math_grades"]), 2) if student["math_grades"] else None
        student["science_average"] = round(sum(student["science_grades"]) / len(student["science_grades"]), 2) if student["science_grades"] else None
        student["total_absences"] = student["math_absences"] + student["science_absences"]
        matrix.append(student)
    return matrix, dates


def get_dashboard_data(context_filter=""):
    if not DRIVE_ENABLED:
        return {
            "classes": [],
            "context_filter": context_filter,
            "current_cycle": current_cycle(),
            "total_classes": 0,
            "total_students": "—",
            "total_groups": 0,
            "drive_updated": "",
            "data_error": "La conexión con Google Drive está pausada. La activaremos nuevamente con el archivo nuevo.",
        }
    try:
        buffer, metadata = download_excel_from_drive()
        all_classes = read_planning_rows(buffer)
        student_records = read_student_records(buffer)
        valid_filters = {"Alta", "Multigrado", "Técnico Laboral", "Comunidad Terapéutica"}
        if context_filter not in valid_filters:
            context_filter = ""
        classes = [
            item for item in all_classes
            if not context_filter or item["context"] == context_filter
        ]
        return {
            "classes": classes,
            "context_filter": context_filter,
            "current_cycle": current_cycle(),
            "total_classes": len(all_classes),
            "total_students": len(student_records),
            "total_groups": len({item["group"] for item in all_classes}),
            "drive_updated": metadata.get("modifiedTime", ""),
            "data_error": None,
        }
    except Exception:
        app.logger.exception("No se pudo leer el Excel privado de Google Drive")
        return {
            "classes": [],
            "context_filter": context_filter,
            "current_cycle": current_cycle(),
            "total_classes": 0,
            "total_students": "—",
            "total_groups": 0,
            "drive_updated": "",
            "data_error": "No se pudo actualizar el Excel desde Google Drive. Revisa la configuración de Render.",
        }


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if username == ADMIN_USER and password == ADMIN_PASSWORD:
            session.clear()
            session["user"] = username
            return redirect(url_for("home"))
        error = "El usuario o la contraseña no son correctos."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def home():
    context_filter = request.args.get("context", "").strip()
    data = get_dashboard_data(context_filter)
    return render_template("index.html", current_user=session.get("user"), **data)


def build_clei_consolidated(students):
    """Resume el cierre académico por CLEI sin mezclar los dos CLEI 1."""
    groups = {}
    for student in students or []:
        clei = clean_text(student.get("clei")) or "Sin CLEI"
        context = clean_text(student.get("context")) or "Sin contexto"
        clei_one = clei_key(clei) == clei_key("1")
        key = (clei_key(clei), context) if clei_one else (clei_key(clei), "")
        item = groups.setdefault(key, {
            "label": "", "clei": clei, "context": context if clei_one else "",
            "students": 0, "present": 0, "sessions": 0, "averages": [],
            "final_scores": [], "promoted": 0, "graduating": 0, "pending": 0,
            "evaluation_scores": {"questions": [], "grade_only": [], "self_assessment": []},
        })
        item["students"] += 1
        item["present"] += int(student.get("total_present") or 0)
        item["sessions"] += int(student.get("total_sessions") or 0)
        if student.get("overall_average") is not None:
            item["averages"].append(float(student["overall_average"]))
        exam = student.get("exam_results") or {}
        if exam.get("final_score") is not None:
            score = float(exam["final_score"])
            item["final_scores"].append(score)
            label = clean_text(exam.get("final_label"))
            if label == "Graduando":
                item["graduating"] += 1
            elif label == "Promovido":
                item["promoted"] += 1
        else:
            item["pending"] += 1
        for attempt in exam.get("attempts", []):
            attempt_type = attempt.get("type")
            score = attempt.get("score_out_of_10")
            if attempt_type in item["evaluation_scores"] and score is not None:
                item["evaluation_scores"][attempt_type].append(float(score))

    result = []
    for item in groups.values():
        clei_label = re.sub(r"^clei\s+", "", clean_text(item["clei"]), flags=re.IGNORECASE)
        item["label"] = f"CLEI {clei_label}" if not item["context"] else f"CLEI {clei_label} · {item['context']}"
        item["attendance_rate"] = round(item["present"] * 100 / item["sessions"], 1) if item["sessions"] else None
        item["academic_average"] = round(sum(item["averages"]) / len(item["averages"]), 2) if item["averages"] else None
        item["final_average"] = round(sum(item["final_scores"]) / len(item["final_scores"]), 2) if item["final_scores"] else None
        item["evaluation_averages"] = {
            key: round(sum(values) / len(values), 2) if values else None
            for key, values in item["evaluation_scores"].items()
        }
        item.pop("averages", None)
        item.pop("final_scores", None)
        item.pop("evaluation_scores", None)
        result.append(item)
    return sorted(result, key=lambda item: (clei_key(item["clei"]), item["context"]))


def load_clei_consolidated():
    """Carga la misma fuente integral que utiliza la pantalla Estudiantes."""
    if not DRIVE_ENABLED:
        return [], "La conexión con Google Drive está pausada."
    try:
        buffer, _ = download_excel_from_drive()
        records = read_student_records(buffer)
        external_records, _ = download_external_subjects() if EXTERNAL_SUBJECTS_ENABLED else ([], [])
        exam_results = EXTERNAL_SUBJECTS_CACHE.get("exam_results") or []
        students = build_integrated_students(
            records, external_records, exam_results=exam_results,
            external_grade_subjects={"Matemáticas", "Ciencias Naturales"},
        )
        return build_clei_consolidated(students), None
    except Exception:
        app.logger.exception("No se pudo construir el consolidado final por CLEI")
        return [], "No se pudo consolidar la información desde Google Drive."


@app.route("/consolidado")
@login_required
def consolidado():
    summary, data_error = load_clei_consolidated()
    return render_template(
        "consolidado.html", current_user=session.get("user"), summary=summary,
        data_error=data_error, final_week_number=FINAL_WEEK_NUMBER,
    )


@app.route("/grupos")
@login_required
def grupos():
    context_filter = request.args.get("contexto", "").strip()
    if not DRIVE_ENABLED:
        return render_template(
            "grupos.html",
            current_user=session.get("user"),
            matrix=[],
            dates=[],
            cleis=["2", "3A", "3B", "4", "5-6", "Multigrado"],
            clei_filter="",
            contexts=CONTEXT_OPTIONS.copy(),
            context_filter=context_filter,
            cycles=[],
            weeks=[1, 2, 3],
            cycle_filter="",
            week_filter="",
            total_records=0,
            data_error="La conexión con Google Drive está pausada. La activaremos nuevamente con el archivo nuevo.",
            drive_updated="",
        )
    try:
        buffer, metadata = download_excel_from_drive()
        records = read_student_records(buffer)
        clei_filter = request.args.get("clei", "").strip()
        cycle_filter = request.args.get("ciclo", "").strip()
        week_filter = request.args.get("semana", "").strip()
        cleis = ["2", "3A", "3B", "4", "5-6", "Multigrado"]
        cycles = sorted({cycle_for_date(item["date"])["cycle"] for item in records if cycle_for_date(item["date"])})
        weeks = [1, 2, 3]
        contexts = available_contexts(records)
        if context_filter not in contexts:
            context_filter = ""
        if clei_filter not in cleis:
            clei_filter = ""
        if cycle_filter not in {str(value) for value in cycles}:
            cycle_filter = ""
        if week_filter not in {str(value) for value in weeks}:
            week_filter = ""
        matrix, dates = build_student_matrix(records, clei_filter, cycle_filter, week_filter, context_filter)
        return render_template(
            "grupos.html",
            current_user=session.get("user"),
            matrix=matrix,
            dates=dates,
            cleis=cleis,
            clei_filter=clei_filter,
            contexts=contexts,
            context_filter=context_filter,
            cycles=cycles,
            weeks=weeks,
            cycle_filter=cycle_filter,
            week_filter=week_filter,
            total_records=len(matrix),
            data_error=None,
            drive_updated=metadata.get("modifiedTime", ""),
        )
    except Exception:
        app.logger.exception("No se pudo leer estudiantes para Mis grupos")
        return render_template(
            "grupos.html",
            current_user=session.get("user"),
            matrix=[],
            dates=[],
            cleis=[],
            clei_filter="",
            contexts=CONTEXT_OPTIONS.copy(),
            context_filter=context_filter,
            cycles=[],
            weeks=[1, 2, 3],
            cycle_filter="",
            week_filter="",
            total_records=0,
            data_error="No se pudo leer el Excel desde Google Drive.",
            drive_updated="",
        )


@app.route("/actualizar-planeacion", methods=["GET", "POST"])
@login_required
def actualizar_planeacion():
    options = [
        {"value": "Matemáticas", "label": "Matemáticas"},
        {"value": "Biología", "label": "Ciencias Naturales"},
    ]
    today=colombia_today()
    friday=today.weekday()==4
    # CLEI 1 no participa en el flujo de actualización y no debe llegar a la
    # plantilla. La fila CLEI I se conserva únicamente al escribir Drive,
    # donde se marca completa como N/A.
    cleis = ["CLEI II", "CLEI III", "CLEI IV", "CLEI 5-6"]
    page={"options": options, "cleis": cleis, "topics_by_subject": {item["value"]: {clei: [] for clei in cleis} for item in options}, "pages_by_subject": {item["value"]: {clei: {} for clei in cleis} for item in options}, "last_planning": {}, "selected": [], "selected_cleis": {}, "selected_themes": {}, "selected_pages": {}, "selected_objectives": {}, "selected_articulations": {}, "proposals": {}, "created": [], "already_exists": [], "error": None, "message": None, "is_friday": friday, "only_friday": PLANNING_ONLY_FRIDAY, "closed": PLANNING_CLOSED, "final_week_number": FINAL_WEEK_NUMBER}
    try:
        curriculum_buffer = None
        if DRIVE_ENABLED:
            cache_is_fresh = (
                CURRICULUM_CACHE["topics"]
                and time.monotonic() - CURRICULUM_CACHE["loaded_at"] < CURRICULUM_CACHE_SECONDS
            )
            if cache_is_fresh:
                page["topics_by_subject"] = CURRICULUM_CACHE["topics"]
                page["pages_by_subject"] = CURRICULUM_CACHE["pages"] or page["pages_by_subject"]
            else:
                from openpyxl import load_workbook
                curriculum_buffer, curriculum_metadata = download_excel_from_drive()
                modified_time = curriculum_metadata.get("modifiedTime", "")
                curriculum_buffer.seek(0)
                curriculum_workbook = load_workbook(curriculum_buffer, data_only=True, read_only=True)
                for option in options:
                    for clei in cleis:
                        page["topics_by_subject"][option["value"]][clei] = curriculum_topics(curriculum_buffer, option["value"], clei, workbook=curriculum_workbook)
                        page["pages_by_subject"][option["value"]][clei] = curriculum_topic_pages(curriculum_buffer, option["value"], clei, topics=page["topics_by_subject"][option["value"]][clei], workbook=curriculum_workbook)
                CURRICULUM_CACHE["modified_time"] = modified_time
                CURRICULUM_CACHE["topics"] = page["topics_by_subject"]
                CURRICULUM_CACHE["pages"] = page["pages_by_subject"]
                CURRICULUM_CACHE["loaded_at"] = time.monotonic()
            # El último tema debe salir del archivo adicional de Planeación.
            # El archivo base solo contiene estudiantes/asistencia y puede tener
            # fechas o grupos que no corresponden a la actualización semanal.
            planning_source_buffer, _ = download_planning_from_drive()
            planning_rows = read_additional_planning_rows(planning_source_buffer)
            # Algunas clases ya dictadas solo existen en el archivo base. Se
            # agregan únicamente las filas clasificadas como Alta; Multigrado
            # nunca participa en este resumen.
            try:
                base_buffer, _ = download_excel_from_drive()
                planning_rows.extend(
                    item for item in read_planning_rows(base_buffer)
                    if item.get("context") == "Alta" and not item.get("no_class")
                )
            except Exception:
                app.logger.warning("No se pudo complementar el último tema con el archivo base", exc_info=True)
            page["last_planning"] = latest_planning_by_subject_group(planning_rows)
        if PLANNING_CLOSED:
            page["message"] = f"La planeación quedó cerrada. La Semana {FINAL_WEEK_NUMBER} fue la última semana contabilizada y no se crearán nuevas semanas."
            return render_template("actualizar_planeacion.html", current_user=session.get("user"), **page)
        if request.method == "POST":
            selected = planning_sheet_names(request.form.getlist("materia"))
            page["selected"] = selected
            def planning_field_key(value):
                return re.sub(r"\s+", "", normalize_header(value))

            selected_cleis = {
                subject: [clei for clei in cleis if clei in request.form.getlist(f"clei__{planning_field_key(subject)}")]
                for subject in selected
            }
            selected_themes = {
                (subject, clei): clean_text(request.form.get(f"tema__{planning_field_key(subject)}__{planning_field_key(clei)}", ""))
                for subject in selected for clei in selected_cleis.get(subject, [])
            }
            selected_pages = {
                (subject, clei): clean_text(
                    page["pages_by_subject"].get(subject, {}).get(clei, {}).get(
                        selected_themes.get((subject, clei), ""), ""
                    )
                )
                for subject in selected for clei in selected_cleis.get(subject, [])
            }
            selected_objectives = {
                (subject, clei): clean_text(request.form.get(f"objetivo__{planning_field_key(subject)}__{planning_field_key(clei)}", ""))
                for subject in selected for clei in selected_cleis.get(subject, [])
            }
            selected_articulations = {
                (subject, clei): clean_text(request.form.get(f"articulacion__{planning_field_key(subject)}__{planning_field_key(clei)}", ""))
                for subject in selected for clei in selected_cleis.get(subject, [])
            }
            page["selected_cleis"] = selected_cleis
            page["selected_themes"] = selected_themes
            page["selected_pages"] = selected_pages
            page["selected_objectives"] = selected_objectives
            page["selected_articulations"] = selected_articulations
            accion = request.form.get("accion", "crear")
            if accion == "generar_ia":
                try:
                    if not selected:
                        raise GeminiPlanningError("Selecciona al menos una materia para generar una propuesta.")
                    planning_buffer, _ = download_planning_from_drive()
                    for subject, subject_cleis in selected_cleis.items():
                        for clei in subject_cleis:
                            theme = selected_themes.get((subject, clei), "")
                            if not theme:
                                raise GeminiPlanningError(f"Selecciona primero un tema para {subject} / {clei}.")
                            proposal = generate_planning_proposal(
                                subject,
                                clei,
                                theme,
                                planning_examples(planning_buffer, subject, clei),
                            )
                            page["selected_objectives"][(subject, clei)] = proposal["objetivo"]
                            page["selected_articulations"][(subject, clei)] = proposal["articulacion_monitor"]
                            page["proposals"][(subject, clei)] = proposal
                    page["message"] = "Gemini generó propuestas. Revísalas y edítalas si lo deseas antes de actualizar Drive."
                except GeminiPlanningError as exc:
                    page["error"] = str(exc)
                return render_template("actualizar_planeacion.html", current_user=session.get("user"), **page)
            if not selected:
                page["error"] = "Selecciona al menos una materia para crear la nueva estructura."
            elif PLANNING_ONLY_FRIDAY and not friday:
                page["error"] = "La actualización solo puede confirmarse los viernes."
            else:
                buffer, metadata = download_planning_from_drive()
                for subject, subject_cleis in selected_cleis.items():
                    for clei in subject_cleis:
                        theme = selected_themes.get((subject, clei), "")
                        if theme not in page["topics_by_subject"].get(subject, {}).get(clei, []):
                            raise ValueError(f"El tema seleccionado para {subject} / {clei} no pertenece a la malla cargada.")
                updated_buffer, created, already_exists = create_empty_planning_blocks(buffer, selected, selected_cleis=selected_cleis, selected_themes=selected_themes, selected_objectives=selected_objectives, selected_articulations=selected_articulations, selected_pages=selected_pages)
                if created:
                    metadata = upload_planning_to_drive(updated_buffer, metadata=metadata, created=created)
                    page["created"] = created
                    page["already_exists"] = already_exists
                    page["message"] = f"Se actualizó la planeación en {len(created)} hoja(s). Los CLEI seleccionados tomaron tema de la malla y los demás heredaron la semana anterior."
                else:
                    page["already_exists"] = already_exists
                    page["message"] = "La siguiente semana ya estaba creada; no se duplicaron filas."
        return render_template("actualizar_planeacion.html", current_user=session.get("user"), **page)
    except Exception as exc:
        app.logger.exception("No se pudo preparar la actualización semanal")
        page["error"]="No se pudo preparar la actualización. Verifica la conexión y los permisos de edición del archivo de planeación."
        return render_template("actualizar_planeacion.html", current_user=session.get("user"), **page)


def slug_filename(value):
    """Convierte un nombre de estudiante en un nombre seguro para archivo."""
    normalized = normalize_header(value)
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    return normalized or "estudiante"


def build_evaluation_report_pdf(student, previous_exam_date, complementary_exam_date):
    """Construye el reporte PDF de las tres evaluaciones de un estudiante."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=letter, rightMargin=1.35 * cm, leftMargin=1.35 * cm,
        topMargin=1.25 * cm, bottomMargin=1.25 * cm,
        title=f"Reporte de evaluaciones - {student.get('name', 'Estudiante')}",
        author="Panel Docente",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ReportTitle", parent=styles["Title"], alignment=TA_CENTER, fontSize=17, leading=21, textColor="#0c526b", spaceAfter=8))
    styles.add(ParagraphStyle(name="ReportMeta", parent=styles["Normal"], alignment=TA_CENTER, fontSize=9, leading=12, textColor="#52616b", spaceAfter=12))
    styles.add(ParagraphStyle(name="ReportHeading", parent=styles["Heading2"], fontSize=12, leading=15, textColor="#0c526b", spaceBefore=10, spaceAfter=5))
    styles.add(ParagraphStyle(name="ReportSmall", parent=styles["Normal"], fontSize=8.5, leading=11, textColor="#52616b"))
    styles.add(ParagraphStyle(name="ReportBody", parent=styles["Normal"], fontSize=9.5, leading=12))

    exam = student.get("exam_results") or {}
    attempts = {item.get("type"): item for item in exam.get("attempts", [])}
    story = [
        Paragraph("Reporte de evaluaciones", styles["ReportTitle"]),
        Paragraph(
            f"<b>Estudiante:</b> {clean_text(student.get('name')) or 'Sin nombre'}<br/>"
            f"<b>Identificación:</b> {clean_text(student.get('identification')) or 'Sin registro'} · "
            f"<b>Grupo:</b> {clean_text(student.get('group')) or 'Sin registro'} · "
            f"<b>CLEI:</b> {clean_text(student.get('clei')) or 'Sin registro'}",
            styles["ReportMeta"],
        ),
    ]

    def p(value, style="ReportBody"):
        return Paragraph(str(value), styles[style])

    def evaluation_table(title, date_label, attempt_type, grade_only=False):
        attempt = attempts.get(attempt_type)
        rows = [[p(title, "ReportBody"), p(date_label, "ReportSmall"), p("Nota / resultado", "ReportSmall")]]
        if not attempt:
            rows.append([p("No tiene evaluación cargada", "ReportBody"), "", ""])
        else:
            valid_count = 0
            for subject, result in (attempt.get("subjects") or {}).items():
                if grade_only:
                    grade = result.get("grade")
                    valid = grade is not None and not result.get("pending")
                    value = f"{float(grade):.2f}/10" if valid else "Pendiente por subir"
                else:
                    correct = result.get("correct_answers")
                    total = result.get("total_questions")
                    valid = correct is not None and total not in (None, 0)
                    value = f"{correct}/{total} · {float(result.get('score_out_of_10', 0)):.2f}/10" if valid else "Pendiente por subir"
                if valid:
                    valid_count += 1
                rows.append([p(subject), p("Registrada" if valid else "Sin nota válida", "ReportSmall"), p(value)])
            if valid_count == 0:
                rows.append([p("No tiene evaluación cargada", "ReportBody"), "", ""])
            average = attempt.get("score_out_of_10") or attempt.get("grade_average")
            rows.append([p("Promedio de la evaluación", "ReportBody"), "", p(f"{float(average):.2f}/10" if average is not None else "Pendiente por subir")])
        table = Table(rows, colWidths=[7.0 * cm, 5.0 * cm, 4.5 * cm], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf5f7")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0c526b")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#c8d9dd")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return table

    story.append(Paragraph("Evaluaciones", styles["ReportHeading"]))
    story.append(evaluation_table("Prueba principal", previous_exam_date, "questions"))
    story.append(Spacer(1, 8))
    story.append(evaluation_table("Prueba complementaria", complementary_exam_date, "grade_only", grade_only=True))
    story.append(Spacer(1, 8))
    story.append(evaluation_table("Autoevaluación", "Hoja 9", "self_assessment", grade_only=True))
    story.append(Spacer(1, 10))
    final_score = exam.get("final_score")
    final_text = (
        f"{float(final_score):.2f}/10 · {float(exam.get('final_percentage', 0)):.1f}% · {clean_text(exam.get('final_label'))}"
        if final_score is not None else "Pendiente de subir: se requieren las tres evaluaciones y el conglomerado académico"
    )
    final_table = Table([
        [p("Conglomerado académico", "ReportBody"), p(f"{float(exam['academic_score']):.2f}/10" if exam.get("academic_score") is not None else "Pendiente de subir")],
        [p("Resultado final", "ReportBody"), p(final_text)],
    ], colWidths=[7.0 * cm, 9.5 * cm])
    final_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f2faf7")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#b8ddd2")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(final_table)
    document.build(story)
    output.seek(0)
    return output


def build_clei_evaluation_report_pdf(students, clei, previous_exam_date, complementary_exam_date):
    """Construye un PDF compacto con porcentajes por materia y total por evaluación."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=landscape(letter), rightMargin=0.65 * cm, leftMargin=0.65 * cm,
        topMargin=0.75 * cm, bottomMargin=0.75 * cm,
        title=f"Reporte resumido de evaluaciones CLEI {clei}", author="Panel Docente",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="CleiTitle", parent=styles["Title"], alignment=TA_CENTER, fontSize=14, leading=17, textColor="#0c526b", spaceAfter=3))
    styles.add(ParagraphStyle(name="CleiMeta", parent=styles["Normal"], alignment=TA_CENTER, fontSize=7.5, leading=9, textColor="#52616b", spaceAfter=6))
    styles.add(ParagraphStyle(name="CleiCell", parent=styles["Normal"], fontSize=6.7, leading=8))
    styles.add(ParagraphStyle(name="CleiHeader", parent=styles["Normal"], fontSize=6.8, leading=8, textColor="#0c526b"))

    def cell(value, header=False):
        return Paragraph(str(value), styles["CleiHeader" if header else "CleiCell"])

    subject_order = ("Ciencias Naturales", "Matemáticas", "Español", "Ciencias Sociales", "Inglés")
    rows = [[
        cell("Estudiante", True), cell("Materias", True),
        cell(f"Prueba principal<br/>{previous_exam_date}<br/>Porcentaje", True),
        cell(f"Prueba complementaria<br/>{complementary_exam_date}<br/>Porcentaje", True),
        cell("Autoevaluación<br/>Hoja 9<br/>Porcentaje", True),
    ]]

    for student in students:
        exam = student.get("exam_results") or {}
        attempts = {item.get("type"): item for item in exam.get("attempts", [])}
        previous = attempts.get("questions") or {}
        complementary = attempts.get("grade_only") or {}
        self_assessment = attempts.get("self_assessment") or {}
        subject_maps = [previous.get("subjects", {}), complementary.get("subjects", {}), self_assessment.get("subjects", {})]
        subjects = list(subject_order)
        for subject_map in subject_maps:
            for subject in subject_map:
                if subject not in subjects:
                    subjects.append(subject)

        previous_lines, complementary_lines, self_lines = [], [], []
        previous_values, complementary_values, self_values = [], [], []
        for subject in subjects:
            previous_result = previous.get("subjects", {}).get(subject) or {}
            complementary_result = complementary.get("subjects", {}).get(subject) or {}
            self_result = self_assessment.get("subjects", {}).get(subject) or {}

            previous_percentage = previous_result.get("percentage")
            if previous_percentage is not None and previous_result.get("score_out_of_10") is not None:
                previous_lines.append(f"<b>{subject}:</b> {float(previous_percentage):.1f}%")
                previous_values.append(float(previous_percentage))
            else:
                previous_lines.append(f"<b>{subject}:</b> Pendiente")

            for result, target, totals in ((complementary_result, complementary_lines, complementary_values), (self_result, self_lines, self_values)):
                grade = result.get("grade")
                if grade is not None and not result.get("pending"):
                    percentage = float(grade) * 10
                    target.append(f"<b>{subject}:</b> {percentage:.1f}%")
                    totals.append(percentage)
                else:
                    target.append(f"<b>{subject}:</b> Pendiente")

        def add_evaluation_total(lines, values):
            if values:
                lines.append(f"<br/><b>Total evaluación:</b> {sum(values) / len(values):.1f}%")
            else:
                lines.append("<br/><b>Total evaluación:</b> Pendiente")

        add_evaluation_total(previous_lines, previous_values)
        add_evaluation_total(complementary_lines, complementary_values)
        add_evaluation_total(self_lines, self_values)
        rows.append([
            cell(f"<b>{clean_text(student.get('name')) or 'Sin nombre'}</b><br/>ID: {clean_text(student.get('identification')) or 'Sin registro'}<br/>{clean_text(student.get('group')) or 'Sin grupo'}"),
            cell("<br/>".join(subjects)),
            cell("<br/>".join(previous_lines)),
            cell("<br/>".join(complementary_lines)),
            cell("<br/>".join(self_lines)),
        ])

    table = Table(rows, colWidths=[4.1 * cm, 3.0 * cm, 5.0 * cm, 5.0 * cm, 4.7 * cm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf5f7")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#c8d9dd")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fbfb")]),
    ]))
    story = [
        Paragraph(f"Reporte resumido de evaluaciones · CLEI {clei}", styles["CleiTitle"]),
        Paragraph(
            f"{len(students)} estudiantes · Una fila por estudiante · Se muestran porcentajes por materia y total porcentual de cada evaluación. No incluye promedio general.",
            styles["CleiMeta"],
        ),
        table,
    ]
    document.build(story)
    output.seek(0)
    return output


def load_students_for_evaluation_report(search="", clei_filter="", context_filter=""):
    """Carga la misma información consolidada que usa la pantalla Estudiantes."""
    buffer, _ = download_excel_from_drive()
    records = read_student_records(buffer)
    # CLEI 1 existe también en Multigrado / Mediana. Para este reporte,
    # cuando se solicita CLEI 1 se conserva exclusivamente la fuente Alta.
    if normalize_header(clei_filter) == "1":
        records = [
            item for item in records
            if clei_key(item.get("clei")) == clei_key("1")
            and normalize_header(item.get("context")) == "alta"
        ]
    external_records = []
    exam_results = []
    if EXTERNAL_SUBJECTS_ENABLED:
        external_records, _ = download_external_subjects()
        if normalize_header(clei_filter) == "1":
            external_records = [
                item for item in external_records
                if clei_key(item.get("clei")) == clei_key("1")
                and normalize_header(item.get("source")) == "alta y clei normal"
            ]
        exam_results = EXTERNAL_SUBJECTS_CACHE.get("exam_results") or []
    students = build_integrated_students(
        records, external_records, exam_results=exam_results, search=search,
        clei_filter=clei_filter, context_filter=context_filter,
        external_grade_subjects={"Matemáticas", "Ciencias Naturales"},
    )
    previous_date = "14 al 16 de octubre de 2026"
    complementary_date = "28 y 29 de octubre de 2026"
    for item in exam_results:
        period = clean_text(item.get("exam_period"))
        if item.get("exam_type") == "grade_only":
            complementary_date = period.replace("Prueba complementaria · ", "") or complementary_date
        elif period:
            previous_date = period.replace("Prueba anterior · ", "") or previous_date
    return students, previous_date, complementary_date


@app.route("/estudiantes/reportes-evaluaciones")
@login_required
def descargar_reportes_evaluaciones():
    clei_filter = request.args.get("clei", "").strip()
    if not clei_filter:
        return ("Selecciona un CLEI para generar el reporte.", 400)
    try:
        students, previous_date, complementary_date = load_students_for_evaluation_report("", clei_filter, "")
        if not students:
            return (f"No hay estudiantes registrados en el CLEI {clei_filter}.", 404)
        content = build_clei_evaluation_report_pdf(students, clei_filter, previous_date, complementary_date).getvalue()
        response = make_response(content)
        response.headers["Content-Type"] = "application/pdf"
        response.headers["Content-Disposition"] = f"attachment; filename=reporte_evaluaciones_clei_{slug_filename(clei_filter)}.pdf"
        return response
    except Exception:
        app.logger.exception("No se pudieron generar los reportes de evaluaciones")
        return ("No se pudo generar el reporte de evaluaciones.", 500)


@app.route("/estudiantes")
@login_required
def estudiantes():
    cleis = ["1", "2", "3A", "3B", "4", "5-6", "Multigrado"]
    page_data = {
        "students": [], "cleis": cleis, "contexts": CONTEXT_OPTIONS.copy(),
        "clei_filter": "", "context_filter": "", "search": "", "total_students": 0,
        "probable_exits": [], "data_error": None, "drive_updated": "",
        "subjects": ["Matemáticas", "Ciencias Naturales", "Español", "Ciencias Sociales", "Inglés"],
        "previous_exam_date": "14 al 16 de octubre de 2026",
        "complementary_exam_date": "28 y 29 de octubre de 2026",
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("estudiantes.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_excel_from_drive()
        records = read_student_records(buffer)
        classes = read_planning_rows(buffer)
        search = request.args.get("buscar", "").strip()
        clei_filter = request.args.get("clei", "").strip()
        context_filter = request.args.get("contexto", "").strip()
        contexts = available_contexts(records)
        if clei_filter not in cleis:
            clei_filter = ""
        if context_filter not in contexts:
            context_filter = ""
        external_records = []
        exam_results = []
        external_error = None
        if EXTERNAL_SUBJECTS_ENABLED:
            try:
                external_records, _ = download_external_subjects()
                # Estudiantes toma las notas de Matemáticas y Ciencias Naturales
                # desde el mismo Drive de Todas las materias.
                exam_results = EXTERNAL_SUBJECTS_CACHE.get("exam_results") or []
            except Exception as exc:
                app.logger.warning("No se pudieron integrar materias del Drive externo en Estudiantes: %s", exc)
                external_error = "No se pudieron cargar temporalmente algunas materias externas."
        for exam_result in exam_results:
            period = clean_text(exam_result.get("exam_period"))
            if exam_result.get("exam_type") == "grade_only":
                page_data["complementary_exam_date"] = period.replace("Prueba complementaria · ", "") or page_data["complementary_exam_date"]
            elif period:
                page_data["previous_exam_date"] = period.replace("Prueba anterior · ", "") or page_data["previous_exam_date"]
        students = build_integrated_students(
            records,
            external_records,
            exam_results=exam_results,
            search=search,
            clei_filter=clei_filter,
            context_filter=context_filter,
            external_grade_subjects={"Matemáticas", "Ciencias Naturales"},
        )
        subjects = sorted({row["subject"] for student in students for row in student["subjects"]})
        page_data.update({
            "students": students, "subjects": subjects or page_data["subjects"],
            "contexts": contexts, "clei_filter": clei_filter, "context_filter": context_filter,
            "search": search, "total_students": len(students),
            "previous_exam_date": page_data["previous_exam_date"],
            "complementary_exam_date": page_data["complementary_exam_date"],
            "probable_exits": [item for item in detect_probable_exits(records, classes)
                               if (not search or normalize_header(search) in normalize_header(f"{item['name']} {item['group']}"))
                               and (not clei_filter or item["clei"] == clei_filter)
                               and (not context_filter or item["context"] == context_filter)],
            "drive_updated": metadata.get("modifiedTime", ""),
        })
        if external_error:
            page_data["data_error"] = external_error
        return render_template("estudiantes.html", current_user=session.get("user"), **page_data)
    except Exception:
        app.logger.exception("No se pudo leer estudiantes")
        page_data["data_error"] = "No se pudo consolidar la información de estudiantes desde Google Drive."
        return render_template("estudiantes.html", current_user=session.get("user"), **page_data)



ABSENT_ATTENDANCE_MARKERS = {
    "no", "no asistio", "ausente", "inasistente", "n", "i",
    "f", "falta", "faltas", "no estuvo", "no presente",
}
ATTENDANCE_EXTERNAL_SUBJECTS = ("Español", "Ciencias Sociales", "Inglés")


def is_absent_attendance(value):
    text = normalize_header(value)
    return (
        text in ABSENT_ATTENDANCE_MARKERS
        or text.startswith("no asistio")
        or text.startswith("ausent")
        or text.startswith("inasist")
    )


def attendance_value(value):
    text = normalize_header(value)
    if text in {"si", "s", "asistio", "presente", "p", "a", "asistio a clase"}:
        return "Asistió"
    if is_absent_attendance(text):
        return "No asistió"
    return clean_text(value) or "Sin registro"


def normalized_document(value):
    """Normaliza documentos escritos como texto, con puntos o como número decimal."""
    text = clean_text(value)
    # Google Sheets puede entregar una identificación numérica como 1234567.0.
    text = re.sub(r"[.,]0+$", "", text)
    return re.sub(r"\D", "", text)


def normalized_person_name(value):
    text = normalize_header(value)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def person_keys(name, identification):
    """Devuelve claves por documento y por nombre para tolerar diferencias de formato."""
    keys = []
    document = normalized_document(identification)
    if document:
        keys.append(f"id:{document}")
    normalized_name = normalized_person_name(name)
    if normalized_name:
        keys.append(f"name:{normalized_name}")
    return list(dict.fromkeys(keys))


def person_key(name, identification):
    keys = person_keys(name, identification)
    return keys[0] if keys else "name:"


def build_integrated_students(base_records, external_records, exam_results=None, search="", clei_filter="", context_filter="", external_grade_subjects=None):
    """Une registros propios y externos por estudiante.

    ``external_grade_subjects`` permite conservar la asistencia del archivo base,
    pero tomar las calificaciones de materias específicas desde el Drive externo.
    """
    students = {}
    aliases = {}
    external_grade_subjects = set(external_grade_subjects or ())

    def number(value):
        try:
            return float(str(value).replace(",", "."))
        except (TypeError, ValueError):
            return None

    def add_student(name, identification, group, clei, context, subject, attendance, grade, date_value, date_label, source, observation=""):
        identity_keys = person_keys(name, identification)
        if not identity_keys:
            return
        canonical = next((aliases[key] for key in identity_keys if key in aliases), identity_keys[0])
        for key in identity_keys:
            aliases[key] = canonical
        student = students.setdefault(canonical, {
            "name": clean_text(name) or "Sin nombre", "identification": clean_text(identification),
            "group": clean_text(group), "clei": clean_text(clei), "context": clean_text(context),
            "subjects": {}, "records": [], "dates": set(), "observations": [],
            "exam_results": {"subjects": {}, "attempts": [], "total_questions": 0, "correct_answers": 0, "exam_period": "", "final_score": None, "final_percentage": None, "final_status": "Pendiente de subir", "final_label": "Pendiente de subir", "academic_score": None},
        })
        if len(clean_text(name)) > len(clean_text(student["name"])):
            student["name"] = clean_text(name)
        if not student["identification"] and clean_text(identification):
            student["identification"] = clean_text(identification)
        student["group"] = student["group"] or clean_text(group)
        student["clei"] = student["clei"] or clean_text(clei)
        student["context"] = student["context"] or clean_text(context)
        subject = clean_text(subject) or "Sin materia"
        stats = student["subjects"].setdefault(subject, {"sessions": 0, "present": 0, "absent": 0, "grades": [], "last_date": None, "source": source})
        if subject in external_grade_subjects and clean_text(grade):
            stats["source"] = source
        attendance_label = attendance_value(attendance)
        has_evidence = bool(clean_text(attendance) or clean_text(grade))
        if has_evidence:
            stats["sessions"] += 1
            if attendance_label == "Asistió":
                stats["present"] += 1
            elif attendance_label == "No asistió":
                stats["absent"] += 1
        grade_number = number(grade)
        if grade_number is not None:
            stats["grades"].append(grade_number)
        if date_value:
            student["dates"].add(date_value)
            if stats["last_date"] is None or date_value > stats["last_date"]:
                stats["last_date"] = date_value
        if observation and observation not in student["observations"]:
            student["observations"].append(observation)
        student["records"].append({
            "date": date_label or "Sin fecha", "date_sort": date_value.isoformat() if date_value else "",
            "subject": subject, "attendance": attendance_label, "grade": clean_text(grade),
            "observation": clean_text(observation), "source": source,
        })

    def add_exam_result(item):
        identity_keys = person_keys(item.get("student"), item.get("identification"))
        if not identity_keys:
            return
        canonical = next((aliases[key] for key in identity_keys if key in aliases), identity_keys[0])
        for key in identity_keys:
            aliases[key] = canonical
        student = students.setdefault(canonical, {
            "name": clean_text(item.get("student")) or "Sin nombre",
            "identification": clean_text(item.get("identification")),
            "group": clean_text(item.get("group")),
            "clei": clean_text(item.get("clei")),
            "context": clean_text(item.get("context")),
            "subjects": {}, "records": [], "dates": set(), "observations": [],
            "exam_results": {"subjects": {}, "attempts": [], "total_questions": 0, "correct_answers": 0, "exam_period": "", "final_score": None, "final_percentage": None, "final_status": "Pendiente de subir", "final_label": "Pendiente de subir", "academic_score": None},
        })
        exam = student["exam_results"]
        attempt = {
            "label": clean_text(item.get("exam_label")) or ("Prueba complementaria" if clean_text(item.get("sheet")) == "10" else "Prueba anterior"),
            "type": clean_text(item.get("exam_type")) or "questions",
            "period": clean_text(item.get("exam_period")) or "Periodo no especificado",
            "sheet": clean_text(item.get("sheet")),
            "subjects": {
                subject: {
                    **dict(stats),
                    "percentage": round(stats.get("correct_answers", 0) * 100 / stats.get("total_questions"), 1)
                    if stats.get("total_questions") else None,
                    "score_out_of_10": round(stats.get("correct_answers", 0) * 10 / stats.get("total_questions"), 2)
                    if stats.get("total_questions") else None,
                }
                for subject, stats in (item.get("subjects") or {}).items()
            },
            "total_questions": item.get("total_questions") or 0,
            "correct_answers": item.get("correct_answers") or 0,
        }
        valid_grades = [
            stats.get("grade") for stats in attempt["subjects"].values()
            if stats.get("grade") is not None and not stats.get("pending")
        ]
        attempt["grade_average"] = round(sum(valid_grades) / len(valid_grades), 2) if valid_grades else None
        subject_scores = [
            stats.get("score_out_of_10") for stats in attempt["subjects"].values()
            if stats.get("score_out_of_10") is not None
        ]
        attempt["score_out_of_10"] = (
            attempt["grade_average"] if attempt["type"] in {"grade_only", "self_assessment"}
            else round(sum(subject_scores) / len(subject_scores), 2) if subject_scores else None
        )
        attempt["percentage"] = round(attempt["score_out_of_10"] * 10, 1) if attempt["score_out_of_10"] is not None else None
        duplicate = next(
            (
                current for current in exam["attempts"]
                if current.get("type") == attempt.get("type")
            ),
            None,
        )
        if duplicate is None:
            exam["attempts"].append(attempt)
        # Se conservan estos campos para compatibilidad con integraciones existentes;
        # representan la última prueba encontrada para el estudiante.
        exam["exam_period"] = attempt["period"]
        exam["subjects"] = attempt["subjects"]
        exam["total_questions"] = attempt["total_questions"]
        exam["correct_answers"] = attempt["correct_answers"]


    for item in base_records or []:
        math_grade = "" if "Matemáticas" in external_grade_subjects else item.get("math_grade")
        science_grade = "" if "Ciencias Naturales" in external_grade_subjects else item.get("science_grade")
        add_student(item.get("name"), item.get("identification"), item.get("group"), item.get("clei"), item.get("context"), "Matemáticas", item.get("math_attendance"), math_grade, item.get("date"), item.get("date_label"), "Control de clase", item.get("observation", ""))
        add_student(item.get("name"), item.get("identification"), item.get("group"), item.get("clei"), item.get("context"), "Ciencias Naturales", item.get("science_attendance"), science_grade, item.get("date"), item.get("date_label"), "Control de clase", item.get("observation", ""))

    for item in external_records or []:
        add_student(item.get("student"), item.get("identification"), item.get("group"), item.get("clei"), item.get("context"), item.get("subject"), item.get("attendance"), item.get("grade"), item.get("class_date"), item.get("class_date_label"), item.get("source", "Drive de todas las materias"), item.get("observation", ""))
    for item in exam_results or []:
        add_exam_result(item)

    needle = normalize_header(search)
    result = []
    for student in students.values():
        searchable = normalize_header(f"{student['name']} {student['identification']} {student['group']} {student['clei']}")
        if needle and needle not in searchable:
            continue
        if clei_filter and clei_key(student["clei"]) != clei_key(clei_filter):
            continue
        if context_filter and student["context"] != context_filter:
            continue
        subject_rows = []
        total_sessions = total_present = total_absent = 0
        all_grades = []
        for subject, stats in sorted(student["subjects"].items()):
            sessions = stats["sessions"]
            present = stats["present"]
            absent = stats["absent"]
            average = round(sum(stats["grades"]) / len(stats["grades"]), 2) if stats["grades"] else None
            subject_rows.append({"subject": subject, "sessions": sessions, "present": present, "absent": absent, "rate": round(present * 100 / sessions, 1) if sessions else 0, "average": average, "last_date": stats["last_date"].isoformat() if stats["last_date"] else "", "source": stats["source"]})
            total_sessions += sessions
            total_present += present
            total_absent += absent
            all_grades.extend(stats["grades"])
        student["subjects"] = subject_rows
        student["records"].sort(key=lambda item: (item["date_sort"], item["subject"]), reverse=True)
        student["date_count"] = len(student["dates"])
        student.pop("dates", None)
        student["total_sessions"] = total_sessions
        student["total_present"] = total_present
        student["total_absent"] = total_absent
        student["overall_rate"] = round(total_present * 100 / total_sessions, 1) if total_sessions else 0
        student["overall_average"] = round(sum(all_grades) / len(all_grades), 2) if all_grades else None
        student["graded_sessions"] = len(all_grades)
        exam = student["exam_results"]
        exam["has_results"] = bool(exam["subjects"])
        exam_subject_order = (
            "Ciencias Naturales",
            "Matemáticas",
            "Español",
            "Ciencias Sociales",
            "Inglés",
        )
        exam["subjects"] = [
            {
                "subject": subject,
                **(exam["subjects"].get(subject) or {
                    "total_questions": None,
                    "correct_answers": None,
                    "score": None,
                }),
                "percentage": (
                    round(exam["subjects"][subject]["correct_answers"] * 100 / exam["subjects"][subject]["total_questions"], 1)
                    if subject in exam["subjects"] and exam["subjects"][subject].get("total_questions")
                    else None
                ),
            }
            for subject in exam_subject_order
        ] if exam["has_results"] else []
        exam["percentage"] = round(exam["correct_answers"] * 100 / exam["total_questions"], 1) if exam["total_questions"] else None
        required_types = {"questions", "grade_only", "self_assessment"}
        scores_by_type = {}
        for attempt in exam["attempts"]:
            if attempt.get("type") in required_types and attempt.get("score_out_of_10") is not None:
                scores_by_type[attempt["type"]] = attempt["score_out_of_10"]
        exam["academic_score"] = student["overall_average"]
        if required_types.issubset(scores_by_type) and student["overall_average"] is not None:
            scores = [*scores_by_type.values(), student["overall_average"]]
            final_score = round(sum(scores) / len(scores), 2)
            final_percentage = round(final_score * 10, 1)
            exam["final_score"] = final_score
            exam["final_percentage"] = final_percentage
            exam["final_status"] = "Promovido" if final_score >= 6 else "No promovido"
            if final_score >= 6 and normalize_header(student.get("clei")) in {"5-6", "5 6"}:
                exam["final_label"] = "Graduando"
            else:
                exam["final_label"] = exam["final_status"]
        student["priority"] = total_sessions > 0 and (student["overall_rate"] < 70 or total_absent > total_present)
        result.append(student)
    return sorted(result, key=lambda item: (not item["priority"], item["name"].lower()))


def external_absence_totals(records):
    totals = {}
    for item in records or []:
        if not is_absent_attendance(item.get("attendance", "")):
            continue
        for key in person_keys(item.get("student", ""), item.get("identification", "")):
            totals[key] = totals.get(key, 0) + 1
    return totals


def external_subject_stats(records):
    """Resume las materias externas por estudiante y conserva alias de identidad."""
    stats_by_canonical = {}
    aliases = {}
    for item in records or []:
        item_keys = person_keys(
            item.get("student", ""),
            item.get("identification", ""),
        )
        if not item_keys:
            continue
        canonical = next(
            (aliases[key] for key in item_keys if key in aliases),
            item_keys[0],
        )
        for key in item_keys:
            aliases[key] = canonical
        student = stats_by_canonical.setdefault(canonical, {
            "subjects": {
                subject: {
                    "sessions": 0,
                    "present": 0,
                    "absent": 0,
                    "rate": 0,
                }
                for subject in ATTENDANCE_EXTERNAL_SUBJECTS
            }
        })
        subject = item.get("subject", "")
        if subject not in student["subjects"]:
            continue
        attendance = clean_text(item.get("attendance", ""))
        grade = clean_text(item.get("grade", ""))
        if not (attendance or grade):
            continue
        subject_stats = student["subjects"][subject]
        subject_stats["sessions"] += 1
        if is_absent_attendance(attendance):
            subject_stats["absent"] += 1
        elif normalize_header(attendance) in {"si", "s", "asistio", "presente", "p", "a"}:
            subject_stats["present"] += 1

    result = {}
    for alias, canonical in aliases.items():
        student = stats_by_canonical[canonical]
        for subject_stats in student["subjects"].values():
            sessions = subject_stats["sessions"]
            subject_stats["rate"] = round(
                subject_stats["present"] * 100 / sessions,
                1,
            ) if sessions else 0
        result[alias] = student
    return result


def attendance_scope_context(item):
    if "class_date" in item:
        return "Multigrado" if item.get("source") == "Multigrado / Mediana" else "Alta"
    return item.get("context", "")


def matches_attendance_scope(item, clei_filters=None, context_filter="", cycle_filters=None,
                             week_filters=None, start_date=None, end_date=None):
    # El archivo base expone CLEI como "2", "3A" y "Multigrado", mientras
    # las planillas externas entregan "CLEI 2", "CLEI 3A" y "MULTIGRADO".
    # Comparar el texto crudo hacía que Asistencia descartara todas las faltas
    # externas cuando se seleccionaba un CLEI.
    clei_filters = {
        clei_key(value)
        for value in (clei_filters or [])
        if clean_text(value)
    }
    cycle_filters = {str(value) for value in (cycle_filters or [])}
    week_filters = {str(value) for value in (week_filters or [])}
    item_date = item.get("class_date") if "class_date" in item else item.get("date")
    cycle = cycle_for_date(item_date)
    if clei_filters and clei_key(item.get("clei", "")) not in clei_filters:
        return False
    if context_filter and attendance_scope_context(item) != context_filter:
        return False
    if cycle_filters and (not cycle or str(cycle["cycle"]) not in cycle_filters):
        return False
    if week_filters and (not cycle or str(cycle["week"]) not in week_filters):
        return False
    if start_date and (not item_date or item_date < start_date):
        return False
    if end_date and (not item_date or item_date > end_date):
        return False
    return True


@app.route("/asistencia")
@login_required
def asistencia():
    page_data = {
        "rows": [], "cleis": ["2", "3A", "3B", "4", "5-6", "Multigrado"], "contexts": CONTEXT_OPTIONS.copy(), "context_filter": "",
        "other_subject_names": list(ATTENDANCE_EXTERNAL_SUBJECTS),
        "cycles": [], "weeks": [1, 2, 3],
        "clei_filter": [], "cycle_filter": [], "week_filter": [],
        "start_date": "", "end_date": "", "total_present": 0, "total_absent": 0, "total_rows": 0,
        "attendance_stats": [], "total_never_attended": 0, "external_absence_error": None,
        "data_error": None,
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("asistencia.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_excel_from_drive()
        records = read_student_records(buffer)
        try:
            external_records, _ = download_external_subjects()
            # Evita duplicar en Asistencia las áreas que ya vienen del archivo base.
            external_records = [item for item in external_records if item.get("subject") in EXTERNAL_ONLY_SUBJECTS]
            external_absence_error = None
        except Exception as external_exc:
            app.logger.warning("No se pudieron consolidar faltas del Drive externo: %s", external_exc)
            external_records = []
            external_absence_error = "No se pudieron cargar las faltas del Drive externo."
        clei_filter = request.args.getlist("clei")
        cycle_filter = request.args.getlist("ciclo")
        week_filter = request.args.getlist("semana")
        context_filter = request.args.get("contexto", "").strip()
        start_date_text = request.args.get("desde", "").strip()
        end_date_text = request.args.get("hasta", "").strip()
        try:
            start_date = datetime.strptime(start_date_text, "%Y-%m-%d").date() if start_date_text else None
        except ValueError:
            start_date_text, start_date = "", None
        try:
            end_date = datetime.strptime(end_date_text, "%Y-%m-%d").date() if end_date_text else None
        except ValueError:
            end_date_text, end_date = "", None
        if start_date and end_date and start_date > end_date:
            start_date, end_date = end_date, start_date
            start_date_text, end_date_text = end_date_text, start_date_text
        cleis = ["1", "2", "3A", "3B", "4", "5-6", "Multigrado"]
        cycles = sorted({cycle_for_date(item["date"])["cycle"] for item in records if cycle_for_date(item["date"])})
        weeks = [1, 2, 3]
        contexts = available_contexts(records)
        if context_filter not in contexts:
            context_filter = ""
        clei_filter = [value for value in clei_filter if value in cleis]
        cycle_filter = [value for value in cycle_filter if value in {str(item) for item in cycles}]
        week_filter = [value for value in week_filter if value in {str(item) for item in weeks}]

        filtered_external_records = [
            external_item
            for external_item in external_records
            if matches_attendance_scope(
                external_item,
                clei_filter,
                context_filter,
                cycle_filter,
                week_filter,
                start_date,
                end_date,
            )
        ]
        external_absences = external_absence_totals(filtered_external_records)
        external_stats = external_subject_stats(filtered_external_records)

        rows = []
        attendance_by_student = {}
        matched_external_people = set()
        for item in records:
            cycle = cycle_for_date(item["date"])
            if not matches_attendance_scope(item, clei_filter, context_filter, cycle_filter, week_filter, start_date, end_date):
                continue

            math_status = attendance_value(item["math_attendance"]) if (item["math_attendance"] or item["math_grade"]) else "Sin registro"
            science_status = attendance_value(item["science_attendance"]) if (item["science_attendance"] or item["science_grade"]) else "Sin registro"
            if math_status == "Sin registro" and science_status == "Sin registro":
                continue
            rows.append({
                "name": item["name"], "group": item["group"], "clei": item["clei"],
                "context": item["context"], "date_label": item["date_label"], "date": item["date"],
                "math_status": math_status, "science_status": science_status,
                "observation": clean_text(item.get("observation", "")),
                "cycle": cycle["cycle"] if cycle else "—", "week": cycle["week"] if cycle else "—",
            })

            key = (item["name"], item["identification"], item["group"])
            summary = attendance_by_student.setdefault(key, {
                "name": item["name"], "identification": item["identification"], "group": item["group"], "clei": item["clei"], "context": item["context"],
                "math_sessions": 0, "math_present": 0, "math_absent": 0,
                "science_sessions": 0, "science_present": 0, "science_absent": 0,
                "other_subject_stats": {
                    subject: {"sessions": 0, "present": 0, "absent": 0, "rate": 0}
                    for subject in ATTENDANCE_EXTERNAL_SUBJECTS
                },
                "observations": [], "absence_observations": [],
            })
            matching_external = next(
                (
                    external_stats[person_key_value]
                    for person_key_value in person_keys(
                        summary["name"],
                        summary["identification"],
                    )
                    if person_key_value in external_stats
                ),
                None,
            )
            if matching_external:
                summary["other_subject_stats"] = matching_external["subjects"]
            summary["other_subject_absences"] = sum(
                subject_stats["absent"]
                for subject_stats in summary["other_subject_stats"].values()
            )
            if summary["other_subject_absences"]:
                matched_external_people.add(
                    person_key(
                        summary["name"],
                        summary["identification"],
                    )
                )
            observation = clean_text(item.get("observation", ""))
            if observation and observation not in summary["observations"]:
                summary["observations"].append(observation)
            for prefix, raw_status, grade in (
                ("math", item["math_attendance"], item["math_grade"]),
                ("science", item["science_attendance"], item["science_grade"]),
            ):
                if not (raw_status or grade):
                    continue
                status = attendance_value(raw_status)
                if observation and status == "No asistió" and observation not in summary["absence_observations"]:
                    summary["absence_observations"].append(observation)
                summary[f"{prefix}_sessions"] += 1
                if status == "Asistió":
                    summary[f"{prefix}_present"] += 1
                elif status == "No asistió":
                    summary[f"{prefix}_absent"] += 1

        app.logger.info(
            "Asistencia: filtros clei=%s contexto=%s ciclos=%s semanas=%s "
            "fechas=%s..%s; base=%d externos=%d externos_filtrados=%d "
            "claves_falta=%d estudiantes_unidos=%d",
            clei_filter,
            context_filter,
            cycle_filter,
            week_filter,
            start_date_text,
            end_date_text,
            len(records),
            len(external_records),
            len(filtered_external_records),
            len(external_absences),
            len(matched_external_people),
        )
        rows.sort(key=lambda item: (item["date"] or date.min, item["name"].lower()), reverse=True)
        attendance_stats = []
        for summary in attendance_by_student.values():
            summary["other_sessions"] = sum(
                subject_stats["sessions"]
                for subject_stats in summary["other_subject_stats"].values()
            )
            summary["other_present"] = sum(
                subject_stats["present"]
                for subject_stats in summary["other_subject_stats"].values()
            )
            summary["other_absent"] = sum(
                subject_stats["absent"]
                for subject_stats in summary["other_subject_stats"].values()
            )
            summary["total_sessions"] = (
                summary["math_sessions"]
                + summary["science_sessions"]
                + summary["other_sessions"]
            )
            summary["total_present"] = (
                summary["math_present"]
                + summary["science_present"]
                + summary["other_present"]
            )
            summary["total_absent"] = (
                summary["math_absent"]
                + summary["science_absent"]
                + summary["other_absent"]
            )
            summary["math_rate"] = round(summary["math_present"] * 100 / summary["math_sessions"], 1) if summary["math_sessions"] else 0
            summary["science_rate"] = round(summary["science_present"] * 100 / summary["science_sessions"], 1) if summary["science_sessions"] else 0
            summary["total_rate"] = round(summary["total_present"] * 100 / summary["total_sessions"], 1) if summary["total_sessions"] else 0
            summary["never_attended"] = summary["total_present"] == 0
            summary["possible_cause"] = " · ".join(summary["absence_observations"]) if summary["absence_observations"] else "No hay observación registrada para explicar la inasistencia."
            attendance_stats.append(summary)
        attendance_stats.sort(key=lambda item: (not item["never_attended"], -item["total_absent"], item["total_present"], item["name"].lower()))
        page_data.update({
            "rows": rows, "cleis": cleis, "contexts": contexts, "context_filter": context_filter, "cycles": cycles, "weeks": weeks,
            "clei_filter": clei_filter, "cycle_filter": cycle_filter, "week_filter": week_filter,
            "start_date": start_date_text, "end_date": end_date_text,
            "total_present": sum(row["math_status"] == "Asistió" for row in rows) + sum(row["science_status"] == "Asistió" for row in rows),
            "total_absent": sum(row["math_status"] == "No asistió" for row in rows) + sum(row["science_status"] == "No asistió" for row in rows),
            "total_rows": len(rows), "data_error": None,
            "attendance_stats": attendance_stats,
            "total_never_attended": sum(item["never_attended"] for item in attendance_stats),
            "external_absence_error": external_absence_error,
            "drive_updated": metadata.get("modifiedTime", ""),
        })
        return render_template("asistencia.html", current_user=session.get("user"), **page_data)
    except Exception:
        app.logger.exception("No se pudo leer asistencia")
        page_data["data_error"] = "No se pudo leer el Excel desde Google Drive."
        return render_template("asistencia.html", current_user=session.get("user"), **page_data)


@app.route("/materiales")
@login_required
def materiales():
    page_data = {
        "materials": [],
        "guide_options": {},
        "guide_subjects": ["Matemáticas", "Ciencias Naturales"],
        "guide_cleis": ["CLEI 2", "CLEI 3", "CLEI 4", "CLEI 5-6"],
        "guide_subject": "",
        "guide_clei": "",
        "generated_guide": None,
        "guide_error": None,
        "contexts": ["Alta", "Multigrado", "Técnico Laboral", "Comunidad Terapéutica"],
        "context_filter": "",
        "group_filter": "",
        "search": "",
        "groups": [],
        "data_error": None,
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("materiales.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_excel_from_drive()
        classes = read_planning_rows(buffer)
        try:
            planning_buffer, _ = download_planning_from_drive()
            guide_options = latest_planned_topics_by_subject_clei(read_additional_planning_rows(planning_buffer))
        except Exception:
            app.logger.exception("No se pudo leer la planeación para preparar las guías")
            guide_options = {}
        guide_subject = request.args.get("materia_guia", "").strip()
        guide_clei = request.args.get("clei_guia", "").strip()
        if guide_subject and guide_clei:
            selected = guide_options.get(guide_subject, {}).get(guide_clei)
            if not selected:
                page_data["guide_error"] = f"No hay un tema planeado vigente para {guide_subject} / {guide_clei}."
            else:
                try:
                    generated_guide = generate_self_study_guide(
                        selected["subject"], selected["clei"], selected["theme"],
                        week=selected["week"], context="Alta y educación flexible",
                    )
                    generated_guide.update({
                        "clei": selected["clei"], "subject": selected["subject"],
                        "theme": selected["theme"], "week": selected["week"],
                        "date_label": selected["date_label"],
                    })
                    enrich_guide_illustrations(generated_guide)
                    page_data["generated_guide"] = generated_guide
                except GeminiPlanningError as exc:
                    page_data["guide_error"] = str(exc)
                except Exception:
                    app.logger.exception("No se pudo generar la guía desde Materiales")
                    page_data["guide_error"] = "No se pudo generar la guía. Revisa la configuración de Gemini e inténtalo nuevamente."
        context_filter = request.args.get("contexto", "").strip()
        group_filter = request.args.get("grupo", "").strip()
        search = request.args.get("buscar", "").strip()
        contexts = CONTEXT_OPTIONS.copy()
        if context_filter not in contexts:
            context_filter = ""
        groups = sorted({item["group"] for item in classes if item["group"]})
        if group_filter not in groups:
            group_filter = ""
        search_lower = search.lower()
        materials = [
            item for item in classes
            if item["drive_link"]
            and (not context_filter or item["context"] == context_filter)
            and (not group_filter or item["group"] == group_filter)
            and (not search_lower or search_lower in f"{item['subject']} {item['theme']} {item['group']} {item['observations']}".lower())
        ]
        page_data.update({
            "materials": materials,
            "guide_options": guide_options,
            "guide_subject": guide_subject,
            "guide_clei": guide_clei,
            "context_filter": context_filter,
            "group_filter": group_filter,
            "search": search,
            "groups": groups,
            "drive_updated": metadata.get("modifiedTime", ""),
        })
        return render_template("materiales.html", current_user=session.get("user"), **page_data)
    except Exception:
        app.logger.exception("No se pudieron leer los materiales")
        page_data["data_error"] = "No se pudo leer el Excel desde Google Drive."
        return render_template("materiales.html", current_user=session.get("user"), **page_data)


@app.route("/materiales/guia-autodidacta/pdf", methods=["POST"])
@login_required
def descargar_guia_autodidacta_pdf():
    """Descarga en PDF la guía que el usuario acaba de previsualizar."""
    guide = {}
    try:
        guide = json.loads(request.form.get("guide_json", "{}"))
        if not guide.get("title") or not guide.get("objective"):
            raise ValueError("La guía no tiene la estructura mínima para exportarse.")
        pdf_buffer = build_self_study_guide_pdf(guide)
        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", clean_text(guide.get("title", "guia-autodidacta"))).strip("-").lower() or "guia-autodidacta"
        return send_file(
            pdf_buffer,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{safe_name}.pdf",
        )
    except Exception as exc:
        app.logger.exception("No se pudo crear el PDF de la guía")
        return redirect(url_for("materiales", materia_guia=guide.get("subject", ""), clei_guia=guide.get("clei", ""), pdf_error=str(exc)))


@app.route("/materiales/guia-autodidacta/<path:clei>")
@login_required
def guia_autodidacta(clei):
    """Compatibilidad: redirige la guía a la misma vista de Materiales."""
    return redirect(url_for("materiales", clei_guia=clei))


@app.route("/todaslasmaterias")
@app.route("/otras-materias")
@login_required
def todaslasmaterias():
    """Consulta todas las materias de las planillas externas, sin escribir en Drive.

    La ruta antigua se conserva como alias para no romper enlaces guardados.
    """
    page_data = {
        "records": [],
        "matrix": [],
        "dates": [],
        "date_options": [],
        "sources": ["Alta y CLEI normal", "Multigrado / Mediana"],
        "subjects": [],
        "display_subjects": list(ALL_EXTERNAL_SUBJECTS),
        "cleis": [],
        "teachers": [],
        "contexts": [],
        "cycles": [],
        "weeks": [1, 2, 3],
        "clei_filter": [],
        "cycle_filter": [],
        "week_filter": [],
        "start_date": "",
        "end_date": "",
        "source_filter": request.args.get("fuente", "").strip(),
        "subject_filter": request.args.get("materia", "").strip(),
        "teacher_filter": request.args.get("profesora", "").strip(),
        "context_filter": request.args.get("contexto", "").strip(),
        "date_filter": request.args.get("fecha", "").strip(),
        "search": request.args.get("buscar", "").strip(),
        "only_mismatches": request.args.get("recuperaciones", "") == "1",
        "summary": summarize([]),
        "data_error": None,
    }
    if not EXTERNAL_SUBJECTS_ENABLED:
        page_data["data_error"] = "La consulta de Todas las materias está temporalmente pausada para proteger la estabilidad de Render. Activa EXTERNAL_SUBJECTS_ENABLED=true cuando el servicio esté estable."
        return render_template("otras_materias.html", current_user=session.get("user"), **page_data)
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("otras_materias.html", current_user=session.get("user"), **page_data)
    try:
        all_records, metadata = download_external_subjects()
        mark_week_mismatches(all_records, cycle_for_date)
        clei_filter = request.args.getlist("clei")
        context_filter = request.args.get("contexto", "").strip()
        cycle_filter = request.args.getlist("ciclo")
        week_filter = request.args.getlist("semana")
        start_date_text = request.args.get("desde", "").strip()
        end_date_text = request.args.get("hasta", "").strip()
        try:
            start_date = datetime.strptime(start_date_text, "%Y-%m-%d").date() if start_date_text else None
        except ValueError:
            start_date_text, start_date = "", None
        try:
            end_date = datetime.strptime(end_date_text, "%Y-%m-%d").date() if end_date_text else None
        except ValueError:
            end_date_text, end_date = "", None
        if start_date and end_date and start_date > end_date:
            start_date, end_date = end_date, start_date
            start_date_text, end_date_text = end_date_text, start_date_text
        cleis = sorted({item["clei"] for item in all_records})
        contexts = ["Alta", "Multigrado"]
        cycles = sorted({cycle_for_date(item.get("class_date"))["cycle"] for item in all_records if cycle_for_date(item.get("class_date"))})
        weeks = [1, 2, 3]
        clei_filter = [value for value in clei_filter if value in cleis]
        cycle_filter = [value for value in cycle_filter if value in {str(item) for item in cycles}]
        week_filter = [value for value in week_filter if value in {str(item) for item in weeks}]
        if context_filter not in contexts:
            context_filter = ""
        page_data["subjects"] = sorted({item["subject"] for item in all_records})
        page_data["display_subjects"] = [subject for subject in ALL_EXTERNAL_SUBJECTS if subject in page_data["subjects"]] or list(ALL_EXTERNAL_SUBJECTS)
        page_data["cleis"] = cleis
        page_data["teachers"] = sorted({item["teacher"] for item in all_records})
        page_data["contexts"] = contexts
        page_data["cycles"] = cycles
        page_data["weeks"] = weeks
        page_data["clei_filter"] = clei_filter
        page_data["context_filter"] = context_filter
        page_data["cycle_filter"] = cycle_filter
        page_data["week_filter"] = week_filter
        page_data["start_date"] = start_date_text
        page_data["end_date"] = end_date_text
        page_data["date_options"] = sorted({
            (item["class_date"].isoformat(), item["class_date_label"])
            for item in all_records if item.get("class_date")
        })
        needle = normalize_header(page_data["search"])
        records = [
            item for item in all_records
            if matches_attendance_scope(item, clei_filter, context_filter, cycle_filter, week_filter, start_date, end_date)
            if (not page_data["source_filter"] or item["source"] == page_data["source_filter"])
            and (not page_data["subject_filter"] or item["subject"] == page_data["subject_filter"])
            and (not page_data["teacher_filter"] or item["teacher"] == page_data["teacher_filter"])
            and (not page_data["date_filter"] or (item.get("class_date") and item["class_date"].isoformat() == page_data["date_filter"]))
            and (not page_data["only_mismatches"] or item["week_mismatch"])
            and (not needle or needle in normalize_header(" ".join(str(item.get(key, "")) for key in ("student", "identification", "group", "subject", "teacher", "clei"))))
        ]
        records.sort(key=lambda item: (item.get("class_date") or date.min, item["student"]), reverse=True)
        matrix, dates = build_external_matrix(
            records,
            clei_filter="",
        )
        page_data.update({
            "records": records,
            "matrix": matrix,
            "dates": dates,
            "summary": summarize(records),
            "drive_updated": "; ".join(f"{item['source']}: {item.get('modifiedTime', '')}" for item in metadata),
        })
        return render_template("otras_materias.html", current_user=session.get("user"), **page_data)
    except Exception as exc:
        app.logger.exception("No se pudieron leer las planillas externas de Todas las materias")
        # Mostrar únicamente el tipo y el texto del error de Google; nunca se
        # incluye el JSON de credenciales ni tokens en la respuesta.
        detail = f"{type(exc).__name__}: {str(exc)}".replace("\n", " ")[:500]
        page_data["data_error"] = f"Error real de Google Sheets: {detail}"
        return render_template("otras_materias.html", current_user=session.get("user"), **page_data)


def _new_followup_subject_stats():
    return {"sessions": 0, "present": 0, "absent": 0, "rate": 0, "grades": []}


def _followup_add(stats, subject, attendance="", grade=""):
    item = stats.setdefault(subject, _new_followup_subject_stats())
    if attendance or grade:
        item["sessions"] += 1
    status = attendance_value(attendance)
    if status == "Asistió":
        item["present"] += 1
    elif status == "No asistió":
        item["absent"] += 1
    try:
        item["grades"].append(float(str(grade).replace(",", ".")))
    except (TypeError, ValueError):
        pass


def _followup_finalize_stats(stats):
    result = {}
    for subject, item in stats.items():
        clean_item = dict(item)
        sessions = clean_item["sessions"]
        clean_item["rate"] = round(clean_item["present"] * 100 / sessions, 1) if sessions else 0
        clean_item["average"] = round(sum(clean_item["grades"]) / len(clean_item["grades"]), 2) if clean_item["grades"] else None
        clean_item.pop("grades", None)
        result[subject] = clean_item
    return result


def build_followup_summary(base_records, classes, external_records):
    """Consolida datos reales para el seguimiento integral, sin inventar ausencias."""
    subjects = {"Matemáticas": _new_followup_subject_stats(), "Ciencias Naturales": _new_followup_subject_stats()}
    by_clei = {}
    by_group = {}
    students = {}
    observations = []

    def add_person(name, identification, clei, group, subject, attendance, grade, source, observation="", event_date=None):
        clei_label = clei_key(clei) or clean_text(clei) or "SIN CLEI"
        group_label = clean_text(group) or clei_label
        person_id = person_key(name, identification)
        key = (person_id, clei_label, group_label)
        student = students.setdefault(key, {"name": clean_text(name) or "Sin nombre", "clei": clei_label, "group": group_label, "sessions": 0, "present": 0, "absent": 0, "sources": set(), "observations": [], "observation_events": []})
        subject_stats = subjects.setdefault(subject, _new_followup_subject_stats())
        _followup_add(subjects, subject, attendance, grade)
        clei_stats = by_clei.setdefault(clei_label, {})
        _followup_add(clei_stats, subject, attendance, grade)
        group_stats = by_group.setdefault((clei_label, group_label), {})
        _followup_add(group_stats, subject, attendance, grade)
        if attendance or grade:
            student["sessions"] += 1
            status = attendance_value(attendance)
            if status == "Asistió":
                student["present"] += 1
            elif status == "No asistió":
                student["absent"] += 1
        student["sources"].add(source)
        observation = clean_text(observation)
        if observation:
            event = {"text": observation, "subject": subject, "source": source, "date": event_date.isoformat() if event_date else ""}
            if event not in student["observation_events"]:
                student["observation_events"].append(event)
            if observation not in student["observations"]:
                student["observations"].append(observation)

    for record in base_records or []:
        if not record.get("date"):
            continue
        if record.get("math_attendance") or record.get("math_grade"):
            add_person(record.get("name"), record.get("identification"), record.get("clei"), record.get("group"), "Matemáticas", record.get("math_attendance"), record.get("math_grade"), "Base", record.get("observation", ""), record.get("date"))
        if record.get("science_attendance") or record.get("science_grade"):
            add_person(record.get("name"), record.get("identification"), record.get("clei"), record.get("group"), "Ciencias Naturales", record.get("science_attendance"), record.get("science_grade"), "Base", record.get("observation", ""), record.get("date"))
        observation = clean_text(record.get("observation", ""))
        student_key = (person_key(record.get("name"), record.get("identification")), clei_key(record.get("clei")) or clean_text(record.get("clei")), clean_text(record.get("group")) or clei_key(record.get("clei")))
        if observation and student_key in students and observation not in students[student_key]["observations"]:
            students[student_key]["observations"].append(observation)
        if observation and not any(item["text"] == observation and item["name"] == record.get("name") for item in observations):
            observations.append({"name": clean_text(record.get("name")), "clei": clei_key(record.get("clei")) or clean_text(record.get("clei")), "group": clean_text(record.get("group")), "text": observation})

    for record in external_records or []:
        subject = clean_text(record.get("subject", "")) or "Otra materia"
        add_person(record.get("student"), record.get("identification"), record.get("clei"), record.get("group"), subject, record.get("attendance"), record.get("grade"), record.get("source", "Otras materias"), record.get("observation", ""), record.get("class_date"))

    for record in external_records or []:
        observation = clean_text(record.get("observation", ""))
        if observation:
            observations.append({"name": clean_text(record.get("student")), "clei": clei_key(record.get("clei")) or clean_text(record.get("clei")), "group": clean_text(record.get("group")), "subject": clean_text(record.get("subject")), "source": record.get("source", "Otras materias"), "date": record.get("class_date").isoformat() if record.get("class_date") else "", "text": observation})

    finalized_clei = {clei: _followup_finalize_stats(stats) for clei, stats in by_clei.items()}
    finalized_groups = {}
    for (clei, group), stats in by_group.items():
        finalized_groups.setdefault(clei, {})[group] = _followup_finalize_stats(stats)
    risk_students = []
    for student in students.values():
        sessions = student["sessions"]
        student["rate"] = round(student["present"] * 100 / sessions, 1) if sessions else 0
        student["sources"] = sorted(student["sources"])
        reasons = []
        if student["rate"] < 70: reasons.append("asistencia inferior al 70%")
        if student["absent"] > student["present"]: reasons.append("más inasistencias que asistencias")
        if student["observations"]: reasons.append("tiene observaciones registradas")
        student["priority_reasons"] = reasons
        if sessions and (student["rate"] < 70 or student["absent"] > student["present"] or student["observations"]):
            risk_students.append(student)
    risk_students.sort(key=lambda value: (-value["absent"], value["rate"], value["name"].lower()))
    padrino = {
        clei: {
            "groups": finalized_groups.get(clei, {}),
            "students": [item for item in risk_students if item["clei"] == clei],
            "all_students": [item for item in students.values() if item["clei"] == clei],
        }
        for clei in ("CLEI 3B", "CLEI 5-6")
    }
    subject_summary = _followup_finalize_stats(subjects)
    clei_order = ["CLEI 1", "CLEI 2", "CLEI 3A", "CLEI 3B", "CLEI 4", "CLEI 5-6", "MULTIGRADO"]
    chart_data = {
        "clei": [{"label": clei, "math": finalized_clei.get(clei, {}).get("Matemáticas", {}).get("rate", 0), "science": finalized_clei.get(clei, {}).get("Ciencias Naturales", {}).get("rate", 0)} for clei in clei_order],
        "subjects": [{"label": subject, "sessions": values["sessions"], "absent": values["absent"]} for subject, values in subject_summary.items()],
        "padrino": [{"label": clei, "present": sum(item.get("present", 0) for item in finalized_clei.get(clei, {}).values()), "absent": sum(item.get("absent", 0) for item in finalized_clei.get(clei, {}).values())} for clei in ("CLEI 3B", "CLEI 5-6")],
    }
    observation_keywords = {
        "asistencia y permanencia": ("falta", "ausencia", "inasist", "no asiste", "llega tarde", "retir"),
        "aprendizaje y desempeño": ("dificult", "no comprende", "bajo", "pendiente", "refuerzo", "nivelaci", "tarea"),
        "participación y motivación": ("particip", "motiva", "interes", "disposici", "trabaja", "apoyo"),
        "convivencia y convivencia escolar": ("conviv", "comport", "conflicto", "respeto", "disciplina"),
        "acompañamiento familiar": ("famil", "acudiente", "madre", "padre", "contacto", "cita"),
    }
    observation_themes = {label: 0 for label in observation_keywords}
    for item in observations:
        text = normalize_header(item.get("text", ""))
        for label, keywords in observation_keywords.items():
            if any(keyword in text for keyword in keywords): observation_themes[label] += 1
    for student in students.values():
        student["observation_events"] = student.get("observation_events", [])[-12:]
    priority_students = []
    for student in risk_students[:30]:
        priority_students.append({"name": student["name"], "clei": student["clei"], "group": student["group"], "rate": student["rate"], "absent": student["absent"], "present": student["present"], "sources": student["sources"], "reasons": student["priority_reasons"], "observations": student.get("observation_events", [])})
    return {
        "source_counts": {"base_records": len(base_records or []), "external_records": len(external_records or []), "planning_classes": len(classes or []), "students": len(students), "observations": observations[:80]},
        "subjects": subject_summary,
        "by_clei": finalized_clei,
        "padrino": padrino,
        "risk_students": risk_students[:30],
        "priority_students": priority_students,
        "observation_themes": observation_themes,
        "observation_count": len(observations),
        "chart_data": chart_data,
    }


def fallback_followup_analysis(summary):
    source_counts = summary["source_counts"]
    risks = summary["risk_students"]
    observations = summary.get("observations", [])
    priority_plan = [
        {
            "student": item["name"],
            "priority": "alta" if item["rate"] < 50 or item["absent"] > item["present"] else "media",
            "evidence": "; ".join(item.get("reasons", [])) or f"{item['absent']} inasistencias y {item['rate']}% de asistencia",
            "action": "Contactar, revisar la situación académica con el estudiante y acordar una acción concreta de apoyo.",
            "verify": "Registrar la respuesta y comparar asistencia, participación o desempeño en la próxima revisión.",
        }
        for item in summary.get("priority_students", [])[:8]
    ]
    weekly_plan = [
        {"week": "Semana 1", "focus": "Validar prioridades y observaciones", "actions": "Revisar los casos prioritarios, conversar con estudiantes y contrastar la observación con la docente de la materia.", "evidence": "Registrar fecha del contacto, respuesta del estudiante y compromiso acordado."},
        {"week": "Semana 2", "focus": "Aplicar y comprobar apoyos", "actions": "Implementar una actividad de recuperación o acompañamiento y revisar si cambia la asistencia, participación o desempeño.", "evidence": "Comparar el nuevo registro con la línea base y actualizar la observación."},
    ]
    return {
        "executive_summary": {"title": "Qué requiere atención ahora", "summary": f"Se consolidaron {source_counts['students']} estudiantes, {source_counts['base_records']} registros propios, {source_counts['external_records']} registros externos y {len(observations)} observaciones.", "key_decisions": [f"Priorizar {len(risks)} estudiantes con señales de seguimiento.", "Leer cada observación junto con asistencia y desempeño, no de forma aislada.", "Registrar una acción y una evidencia de verificación para cada caso priorizado."]},
        "observation_analysis": {"title": "Las observaciones como evidencia pedagógica", "summary": f"Hay {len(observations)} observaciones consolidadas; deben orientar preguntas y acciones verificables, no diagnósticos.", "patterns": [f"Tema detectado: {label} ({count} observaciones)." for label, count in summary.get("observation_themes", {}).items() if count][:5] or ["No se detectaron patrones textuales suficientes."], "evidence": [f"{item.get('name', 'Estudiante')}: {item.get('text', '')}" for item in observations[:5]] or ["No hay observaciones textuales disponibles."], "cautions": ["Una observación puede ser puntual y requiere fecha y contexto.", "Las situaciones personales deben verificarse directamente con el estudiante y los responsables institucionales."]},
        "priority_plan": priority_plan or [{"student": "Sin caso priorizado", "priority": "baja", "evidence": "No hay señales suficientes en el consolidado.", "action": "Mantener revisión periódica de asistencia, desempeño y observaciones.", "verify": "Actualizar el consolidado en la próxima semana."}],
        "weekly_plan": weekly_plan,
        "teacher_overview": {"title": "Lectura general del rol docente", "summary": f"Se consolidaron {source_counts['base_records']} registros propios y {source_counts['external_records']} registros de otras materias para {source_counts['students']} estudiantes.", "findings": [f"Se analizaron {source_counts['planning_classes']} clases de Planeación.", f"Hay {len(risks)} estudiantes con señales de seguimiento prioritario.", "La lectura combina asistencia, calificaciones disponibles, CLEI, grupos y fuentes externas."], "possible_situations": ["Los registros incompletos podrían estar ocultando necesidades de apoyo.", "Las diferencias entre grupos podrían estar relacionadas con asistencia irregular o con ritmos de aprendizaje distintos."], "actions": ["Validar con cada grupo los registros sin asistencia explícita.", "Revisar semanalmente los estudiantes con mayor número de inasistencias.", "Triangular asistencia, desempeño y observación antes de tomar decisiones." ]},
        "subjects_analysis": {"title": "Matemáticas, Ciencias Naturales y otras materias", "summary": "La comparación integra las dos áreas propias con las materias externas disponibles.", "findings": [f"Se encontraron {len(summary['subjects'])} materias en el consolidado.", "Las tasas deben interpretarse junto con el número de sesiones y la cobertura de cada fuente.", "Las coincidencias de ausencias entre materias pueden orientar una conversación de seguimiento."], "possible_situations": ["Una baja participación transversal podría estar relacionada con barreras de asistencia o continuidad.", "Una diferencia entre materias podría reflejar cantidad de sesiones, dificultad percibida o calidad desigual del registro."], "actions": ["Comparar estudiantes con ausencias en dos o más materias.", "Diseñar apoyos integrados entre Matemáticas y Ciencias Naturales.", "Solicitar observaciones concretas a docentes de otras materias." ]},
        "padrino_analysis": {"title": "Seguimiento de grupos apadrinados: CLEI 3B y CLEI 5-6", "summary": "Esta lectura prioriza los dos grupos apadrinados y sus señales de asistencia.", "findings": [f"Hay {len(summary['padrino']['CLEI 3B']['students'])} estudiantes priorizados en CLEI 3B.", f"Hay {len(summary['padrino']['CLEI 5-6']['students'])} estudiantes priorizados en CLEI 5-6.", "La información externa se incorpora cuando coincide la identidad normalizada del estudiante."], "possible_situations": ["Las inasistencias reiteradas podrían estar relacionadas con dificultades de permanencia o responsabilidades externas.", "La falta de observaciones detalladas limita la explicación causal y requiere verificación directa."], "actions": ["Realizar seguimiento individual a los casos de mayor prioridad.", "Registrar una observación verificable después de cada contacto.", "Comparar la evolución de CLEI 3B y CLEI 5-6 durante las próximas semanas." ]},
        "limitations": ["La asistencia sin marca explícita no se interpreta automáticamente como ausencia.", "Las situaciones posibles son hipótesis pedagógicas y deben verificarse con el estudiante, el grupo y los docentes."],
    }


@app.route("/seguimiento")
@login_required
def seguimiento():
    """Presenta únicamente el informe integral de tres apartados."""
    page_data = {
        "followup_summary": None,
        "followup_analysis": None,
        "followup_analysis_error": None,
        "external_analysis_error": None,
        "chart_data": json.dumps({"followup": {"clei": [], "subjects": [], "padrino": []}}, ensure_ascii=False),
        "data_error": None,
        "drive_updated": "",
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("seguimiento.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_excel_from_drive()
        classes = read_planning_rows(buffer)
        records = read_student_records(buffer)
        try:
            external_records, _ = download_external_subjects()
            # El seguimiento ya incorpora Matemáticas y Ciencias desde el Drive propio.
            external_records = [item for item in external_records if item.get("subject") in EXTERNAL_ONLY_SUBJECTS]
        except Exception as external_exc:
            app.logger.warning("No se pudieron cargar materias del Drive externo para Seguimiento: %s", external_exc)
            external_records = []
            page_data["external_analysis_error"] = "El consolidado se generó sin materias del Drive externo porque esa fuente no estuvo disponible."

        followup_summary = build_followup_summary(records, classes, external_records)
        followup_cache_key = json.dumps(followup_summary, ensure_ascii=False, sort_keys=True)
        if (
            FOLLOWUP_ANALYSIS_CACHE["key"] == followup_cache_key
            and FOLLOWUP_ANALYSIS_CACHE["analysis"]
            and time.monotonic() - FOLLOWUP_ANALYSIS_CACHE["loaded_at"] < EXTERNAL_SUBJECTS_CACHE_SECONDS
        ):
            followup_analysis = FOLLOWUP_ANALYSIS_CACHE["analysis"]
        else:
            try:
                followup_analysis = generate_followup_analysis(followup_summary)
                FOLLOWUP_ANALYSIS_CACHE.update({"key": followup_cache_key, "analysis": followup_analysis, "loaded_at": time.monotonic()})
            except GeminiPlanningError as analysis_exc:
                app.logger.warning("No se pudo generar el informe IA de Seguimiento: %s", analysis_exc)
                followup_analysis = fallback_followup_analysis(followup_summary)
                page_data["followup_analysis_error"] = str(analysis_exc)

        page_data.update({
            "followup_summary": followup_summary,
            "followup_analysis": followup_analysis,
            "chart_data": json.dumps({"followup": followup_summary["chart_data"]}, ensure_ascii=False),
            "drive_updated": metadata.get("modifiedTime", ""),
        })
        return render_template("seguimiento.html", current_user=session.get("user"), **page_data)
    except Exception:
        app.logger.exception("No se pudo generar el informe integral de seguimiento")
        page_data["data_error"] = "No se pudo consolidar la información de Google Drive para generar el seguimiento."
        return render_template("seguimiento.html", current_user=session.get("user"), **page_data)


@app.route("/clases")
@login_required
def mis_clases():
    page_data = {
        "classes": [], "contexts": ["Alta", "Multigrado", "Técnico Laboral", "Comunidad Terapéutica"],
        "subjects": [], "groups": [], "context_filter": "", "subject_filter": "", "group_filter": "", "search": "",
        "data_error": None,
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("clases.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_excel_from_drive()
        all_classes = read_planning_rows(buffer)
        context_filter = request.args.get("contexto", "").strip()
        subject_filter = request.args.get("asignatura", "").strip()
        group_filter = request.args.get("grupo", "").strip()
        search = request.args.get("buscar", "").strip()
        contexts = CONTEXT_OPTIONS.copy()
        def compact(value):
            return re.sub(r"[^a-z0-9]", "", normalize_header(value))
        def subject_key(value):
            normalized = compact(value)
            if "matematic" in normalized or normalized in {"mate", "mates"}:
                return "matematicas"
            if "ciencianatural" in normalized or normalized in {"ciencias", "ciencia"}:
                return "cienciasnaturales"
            return normalized
        subjects = sorted({
            "Matemáticas" if subject_key(item["subject"]) == "matematicas" else
            "Ciencias Naturales" if subject_key(item["subject"]) == "cienciasnaturales" else item["subject"]
            for item in all_classes if item["subject"]
        })
        groups = sorted({item["group"] for item in all_classes if item["group"]})
        if context_filter not in contexts: context_filter = ""
        if subject_filter not in subjects: subject_filter = ""
        if group_filter not in groups: group_filter = ""
        needle = compact(search)
        classes = [item for item in all_classes if
            (not context_filter or compact(item["context"]) == compact(context_filter)) and
            (not subject_filter or subject_key(item["subject"]) == subject_key(subject_filter)) and
            (not group_filter or compact(item["group"]) == compact(group_filter)) and
            (not needle or needle in compact(f"{item['subject']} {item['theme']} {item['observations']} {item['group']}"))]
        page_data.update({"classes": classes, "subjects": subjects, "groups": groups, "context_filter": context_filter, "subject_filter": subject_filter, "group_filter": group_filter, "search": search, "drive_updated": metadata.get("modifiedTime", "")})
        return render_template("clases.html", current_user=session.get("user"), **page_data)
    except Exception:
        app.logger.exception("No se pudieron leer las clases")
        page_data["data_error"] = "No se pudo leer el Excel desde Google Drive."
        return render_template("clases.html", current_user=session.get("user"), **page_data)


@app.route("/planeacion")
@login_required
def planeacion():
    page_data = {
        "planning": [], "weekly_groups": [],
        "cleis": ["CLEI 1", "CLEI 2", "CLEI 3", "CLEI 4", "CLEI 5-6"],
        "subjects": [], "weeks": [], "clei_filter": "", "subject_filter": "", "week_filter": "", "search": "", "data_error": None,
    }
    if not DRIVE_ENABLED:
        page_data["data_error"] = "La conexión con Google Drive está pausada."
        return render_template("planeacion.html", current_user=session.get("user"), **page_data)
    try:
        buffer, metadata = download_planning_from_drive()
        planning = read_additional_planning_rows(buffer)
        clei_filter = request.args.get("clei", "").strip()
        subject_filter = request.args.get("materia", "").strip()
        week_filter = request.args.get("semana", "").strip()
        search = request.args.get("buscar", "").strip()
        subjects = sorted({item["subject"] for item in planning})
        weeks = sorted({item.get("week", "") for item in planning if item.get("week")}, key=lambda value: int(re.search(r"\d+", value).group()) if re.search(r"\d+", value) else 999)
        if clei_filter not in page_data["cleis"]: clei_filter = ""
        if subject_filter not in subjects: subject_filter = ""
        if week_filter not in weeks: week_filter = ""
        needle = normalize_header(search)
        visible = [item for item in planning if
            (not clei_filter or item["group"] == clei_filter) and
            (not subject_filter or item["subject"] == subject_filter) and
            (not week_filter or item.get("week") == week_filter) and
            (not needle or needle in normalize_header(f"{item['group']} {item['subject']} {item['theme']}"))]
        weekly = []
        for item in visible:
            # Una semana debe ser una sola fila aunque cada pestaña escriba
            # el rango de fechas con espacios o formato ligeramente distinto.
            week_key = (item.get("week_number", 999), normalize_header(item.get("week", "")))
            if not weekly or weekly[-1]["key"] != week_key:
                weekly.append({"key": week_key, "week": item.get("week", "Semana sin número"), "date_range": item.get("date_label", "Fecha por definir"), "items": [], "cells": {clei: [] for clei in page_data["cleis"]}})
            weekly[-1]["items"].append(item)
            if item.get("group") in weekly[-1]["cells"]:
                weekly[-1]["cells"][item["group"]].append(item)
        page_data.update({"planning": visible, "weekly_groups": weekly, "subjects": subjects, "weeks": weeks, "clei_filter": clei_filter, "subject_filter": subject_filter, "week_filter": week_filter, "search": search, "drive_updated": metadata.get("modifiedTime", "")})
        response = make_response(render_template("planeacion.html", current_user=session.get("user"), **page_data))
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response
    except Exception:
        app.logger.exception("No se pudo leer la planeación adicional")
        page_data["data_error"] = "No se pudo leer la hoja adicional de planeación desde Google Drive."
        return render_template("planeacion.html", current_user=session.get("user"), **page_data)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

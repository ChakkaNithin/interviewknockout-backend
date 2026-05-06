import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, APIRouter, HTTPException, Depends, UploadFile, File, Form, Request
from fastapi.responses import StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from supabase import create_client, Client
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import os
import io
import json
import hmac
import hashlib
import logging
import base64
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Optional
from docx import Document
from docx.shared import Pt, RGBColor

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env', override=True)

from models import (
    UserSignup, UserLogin, GoogleAuthRequest, UserPublic, AuthResponse,
    ATSAnalyzeRequest, ATSResult,
    JDTailorRequest, JDTailorResult,
    AIGenerateRequest, AIGenerateResponse,
    JobSearchRequest, JobSearchResponse, Job,
    PaymentOrderRequest, PaymentOrderResponse, PaymentVerifyRequest,
    uid,
)
from auth import hash_password, verify_password, create_access_token, get_current_user_id
import ai_service
import jobs_service
from file_utils import extract_text_from_upload, extract_text_from_bytes

SUPABASE_URL = os.environ.get('SUPABASE_URL', '')
SUPABASE_SERVICE_KEY = os.environ.get('SUPABASE_SERVICE_KEY', '')
CAL_BOOKING_URL = os.environ.get('CAL_BOOKING_URL', 'https://cal.com/interviewknockout/interviewknockout-consultation')

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
DEVELOPER_EMAILS = {"nithinnani1311@gmail.com"}

limiter = Limiter(key_func=get_remote_address)

supa: Client = None


async def _db(fn):
    """Run a synchronous Supabase call off the event loop."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fn)


def _parse_dt(val) -> datetime:
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return datetime.fromisoformat(val.replace('Z', '+00:00'))
    return datetime.now(timezone.utc)


# ─── Word injection helpers ───────────────────────────────────────────────────

_SECTION_MAP = {
    'PROFESSIONAL SUMMARY': 'summary', 'SUMMARY': 'summary', 'OBJECTIVE': 'summary',
    'CAREER OBJECTIVE': 'summary', 'PROFILE': 'summary', 'ABOUT ME': 'summary',
    'PROFESSIONAL EXPERIENCE': 'experience', 'WORK EXPERIENCE': 'experience',
    'EXPERIENCE': 'experience', 'EMPLOYMENT HISTORY': 'experience', 'EMPLOYMENT': 'experience',
    'EDUCATION': 'education', 'ACADEMIC BACKGROUND': 'education', 'ACADEMICS': 'education',
    'TECHNICAL SKILLS': 'skills', 'KEY SKILLS': 'skills', 'SKILLS': 'skills',
    'CORE COMPETENCIES': 'skills', 'CORE SKILLS': 'skills', 'TECHNOLOGIES': 'skills',
    'TECHNICAL EXPERTISE': 'skills', 'AREAS OF EXPERTISE': 'skills',
    'CERTIFICATIONS': 'certifications', 'CERTIFICATION': 'certifications',
    'LICENSES & CERTIFICATIONS': 'certifications',
    'LANGUAGES': 'languages',
}


def _para_full_text(para) -> str:
    return ''.join(r.text for r in para.runs).strip()


def _detect_section_type(text: str):
    cleaned = re.sub(r'[^A-Z\s/&]', '', text.upper()).strip()
    return _SECTION_MAP.get(cleaned)


def _set_para_text(para, new_text: str):
    if not para.runs:
        para.add_run(new_text)
        return
    para.runs[0].text = new_text
    for run in para.runs[1:]:
        run.text = ''


def _all_doc_paras(doc):
    paras = list(doc.paragraphs)
    for table in doc.tables:
        seen_cells: set = set()
        for row in table.rows:
            for cell in row.cells:
                cid = id(cell)
                if cid not in seen_cells:
                    seen_cells.add(cid)
                    paras.extend(cell.paragraphs)
    return paras


def _inject_into_docx(file_bytes: bytes, rd: dict) -> bytes:
    doc = Document(io.BytesIO(file_bytes))
    paras = _all_doc_paras(doc)

    section_order: list = []
    seen_types: set = set()
    for i, p in enumerate(paras):
        t = _para_full_text(p)
        if not t:
            continue
        stype = _detect_section_type(t)
        if stype and stype not in seen_types:
            seen_types.add(stype)
            section_order.append((stype, i))

    section_bounds: dict = {}
    for idx, (stype, sidx) in enumerate(section_order):
        end = section_order[idx + 1][1] if idx + 1 < len(section_order) else len(paras)
        section_bounds[stype] = (sidx + 1, end)

    def content_paras(section_name):
        if section_name not in section_bounds:
            return []
        s, e = section_bounds[section_name]
        return [p for p in paras[s:e] if _para_full_text(p) or p.runs]

    if rd.get('summary'):
        cps = content_paras('summary')
        if cps:
            _set_para_text(cps[0], rd['summary'])
            for p in cps[1:]:
                _set_para_text(p, '')

    cps = content_paras('skills')
    if cps:
        skill_cats = rd.get('skill_categories', [])
        skills_flat = rd.get('skills', [])
        lines: list = []
        if skill_cats:
            for cat in skill_cats:
                sk = ', '.join(cat['skills']) if isinstance(cat.get('skills'), list) else str(cat.get('skills', ''))
                lines.append(f"{cat.get('category', '')}: {sk}")
        elif skills_flat:
            lines = [', '.join(skills_flat)]
        for i, p in enumerate(cps):
            _set_para_text(p, lines[i] if i < len(lines) else '')

    if rd.get('experiences'):
        cps = content_paras('experience')
        if cps:
            lines = []
            for exp in rd['experiences']:
                header = '  ·  '.join(x for x in [exp.get('role', ''), exp.get('company', ''), exp.get('period', '')] if x)
                lines.append(header)
                for b in exp.get('bullets', []):
                    if b:
                        lines.append(f"• {b}")
                lines.append('')
            for i, p in enumerate(cps):
                _set_para_text(p, lines[i] if i < len(lines) else '')

    if rd.get('education'):
        cps = content_paras('education')
        if cps:
            lines = []
            for edu in rd['education']:
                parts = [edu.get('degree', ''), edu.get('school', ''), edu.get('period', '')]
                if edu.get('cgpa'):
                    parts.append(f"CGPA: {edu['cgpa']}")
                lines.append('  ·  '.join(p for p in parts if p))
            for i, p in enumerate(cps):
                _set_para_text(p, lines[i] if i < len(lines) else '')

    if rd.get('certifications'):
        cps = content_paras('certifications')
        if cps:
            lines = [
                '  ·  '.join(x for x in [c.get('name', ''), c.get('issuer', ''), c.get('date', '')] if x)
                for c in rd['certifications'] if c.get('name')
            ]
            for i, p in enumerate(cps):
                _set_para_text(p, lines[i] if i < len(lines) else '')

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf.getvalue()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global supa
    app.state.db_ready = False
    try:
        supa = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
        # Test connection with a lightweight query
        await _db(lambda: supa.table("users").select("id").limit(1).execute())
        app.state.db_ready = True
        logger.info("Supabase connection ready")
    except Exception:
        logger.exception("Database initialization failed; API will stay up but database-backed routes may return 503")
    yield


app = FastAPI(title="InterviewKnockout API", version="1.0.0", lifespan=lifespan)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "http://localhost:3000").split(","),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

api_router = APIRouter(prefix="/api")


def ensure_db_available() -> None:
    if not getattr(app.state, "db_ready", False):
        raise HTTPException(
            status_code=503,
            detail="Database is unavailable right now. Please try again in a moment.",
        )


def is_temporary_ai_error(error: Exception) -> bool:
    msg = str(error).lower()
    return any(
        marker in msg
        for marker in ("503", "unavailable", "high demand", "429", "resource_exhausted", "quota", "rate limit", "empty response")
    )


def effective_plan_for_user(u: dict) -> str:
    email = (u.get("email") or "").lower()
    if email in DEVELOPER_EMAILS:
        return "premium"
    return u.get("plan", "free")


def user_to_public(u: dict) -> UserPublic:
    return UserPublic(
        id=u["id"],
        email=u["email"],
        name=u["name"],
        plan=effective_plan_for_user(u),
        avatar=u.get("avatar"),
        provider=u.get("provider", "email"),
        phone=u.get("phone"),
        location=u.get("location"),
        linkedin=u.get("linkedin"),
        github=u.get("github"),
        created_at=_parse_dt(u.get("created_at")),
    )


@api_router.get("/")
async def root():
    return {"name": "InterviewKnockout API", "status": "ok", "version": "1.0.0"}


@api_router.get("/health")
async def health():
    if not getattr(app.state, "db_ready", False):
        return {"status": "unhealthy", "error": "Database unreachable"}
    try:
        await _db(lambda: supa.table("users").select("id").limit(1).execute())
        return {"status": "healthy", "db": "connected"}
    except Exception:
        return {"status": "unhealthy", "error": "Database unreachable"}


# ========== Auth ==========

@api_router.post("/auth/signup", response_model=AuthResponse)
@limiter.limit("5/minute")
async def signup(request: Request, payload: UserSignup):
    ensure_db_available()
    # Check existing
    result = await _db(lambda: supa.table("users").select("id").eq("email", payload.email.lower()).execute())
    if result.data:
        raise HTTPException(status_code=400, detail="Email already registered")
    user_id = uid()
    doc = {
        "id": user_id,
        "email": payload.email.lower(),
        "name": payload.name,
        "password_hash": hash_password(payload.password),
        "plan": "free",
        "avatar": None,
        "provider": "email",
    }
    try:
        await _db(lambda: supa.table("users").insert(doc).execute())
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            raise HTTPException(status_code=400, detail="Email already registered")
        logger.exception("Signup insert failed")
        raise HTTPException(status_code=500, detail="Signup failed. Please try again.")
    doc["created_at"] = datetime.now(timezone.utc)
    token = create_access_token(user_id)
    return AuthResponse(user=user_to_public(doc), token=token)


@api_router.post("/auth/login", response_model=AuthResponse)
@limiter.limit("10/minute")
async def login(request: Request, payload: UserLogin):
    ensure_db_available()
    result = await _db(lambda: supa.table("users").select("*").eq("email", payload.email.lower()).execute())
    u = result.data[0] if result.data else None
    if not u or not verify_password(payload.password, u.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_access_token(u["id"])
    return AuthResponse(user=user_to_public(u), token=token)


@api_router.post("/auth/google", response_model=AuthResponse)
@limiter.limit("10/minute")
async def google_auth(request: Request, payload: GoogleAuthRequest):
    ensure_db_available()
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests

    google_client_id = os.environ.get('GOOGLE_CLIENT_ID')
    if not google_client_id:
        raise HTTPException(status_code=503, detail="Google auth not configured")

    try:
        loop = asyncio.get_event_loop()
        idinfo = await loop.run_in_executor(
            None,
            lambda: google_id_token.verify_oauth2_token(
                payload.token, google_requests.Request(), google_client_id,
            )
        )
    except ValueError as e:
        logger.warning(f"Google token verification failed: {e}")
        raise HTTPException(status_code=401, detail="Invalid Google token — please try signing in again")

    email = idinfo.get('email', '').lower()
    if not email:
        raise HTTPException(status_code=401, detail="Google account has no email address")
    if not idinfo.get('email_verified', False):
        raise HTTPException(status_code=401, detail="Google account email is not verified")

    name = idinfo.get('name', email.split('@')[0])
    google_id = idinfo['sub']
    picture = idinfo.get('picture')

    result = await _db(lambda: supa.table("users").select("*").eq("email", email).execute())
    u = result.data[0] if result.data else None

    if not u:
        user_id = uid()
        doc = {
            "id": user_id,
            "email": email,
            "name": name,
            "password_hash": "",
            "plan": "free",
            "avatar": picture,
            "provider": "google",
            "google_id": google_id,
        }
        await _db(lambda: supa.table("users").insert(doc).execute())
        doc["created_at"] = datetime.now(timezone.utc)
        u = doc
    else:
        await _db(lambda: supa.table("users").update({"avatar": picture, "google_id": google_id}).eq("email", email).execute())
        result2 = await _db(lambda: supa.table("users").select("*").eq("email", email).execute())
        u = result2.data[0]

    token = create_access_token(u["id"])
    return AuthResponse(user=user_to_public(u), token=token)


@api_router.get("/auth/me", response_model=UserPublic)
async def me():
    ensure_db_available()
    result = await _db(lambda: supa.table("users").select("*").eq("id", user_id).execute())
    u = result.data[0] if result.data else None
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    return user_to_public(u)


@api_router.patch("/auth/me/plan")
async def update_plan(plan: str):
    ensure_db_available()
    if plan not in ("free",):
        raise HTTPException(status_code=402, detail="Plan upgrade requires payment")
    await _db(lambda: supa.table("users").update({"plan": plan}).eq("id", user_id).execute())
    result = await _db(lambda: supa.table("users").select("*").eq("id", user_id).execute())
    return user_to_public(result.data[0])


# ========== ATS Analysis ==========

@api_router.post("/ats/analyze")
@limiter.limit("20/minute")
async def ats_analyze_text(request: Request, payload: ATSAnalyzeRequest):
    try:
        result = await ai_service.analyze_ats(payload.resume_text, payload.target_role or "")
        return result
    except Exception as e:
        logger.exception("ATS analysis failed")
        if is_temporary_ai_error(e):
            raise HTTPException(status_code=503, detail="AI service is temporarily unavailable. Please try again in a moment.")
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again.")


@api_router.post("/ats/analyze-file")
@limiter.limit("20/minute")
async def ats_analyze_file(
    request: Request,
    file: UploadFile = File(...),
    target_role: Optional[str] = Form(None),
    
):
    if file.size and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5MB)")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5MB)")
    text = extract_text_from_bytes(content, file.filename or "")
    if len(text.strip()) < 100:
        raise HTTPException(status_code=400, detail="Could not extract sufficient text from resume")
    try:
        result = await ai_service.analyze_ats(text, target_role or "")
        result["filename"] = file.filename
        result["extracted_chars"] = len(text)
        result["original_resume_text"] = text
        return result
    except Exception as e:
        logger.exception("ATS analysis failed")
        if is_temporary_ai_error(e):
            raise HTTPException(status_code=503, detail="AI service is temporarily unavailable. Please try again in a moment.")
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again.")


@api_router.post("/ats/apply-fixes")
@limiter.limit("10/minute")
async def ats_apply_fixes(request: Request, payload: dict):
    resume_text = payload.get("resume_text", "")
    fixes = payload.get("fixes", [])
    target_role = payload.get("target_role", "")
    if len(resume_text.strip()) < 100:
        raise HTTPException(status_code=400, detail="Resume text is too short.")
    if not fixes:
        raise HTTPException(status_code=400, detail="No fixes provided.")
    try:
        result = await ai_service.apply_ats_fixes(resume_text, fixes, target_role)
        return result
    except Exception as e:
        logger.exception("Apply ATS fixes failed")
        if is_temporary_ai_error(e):
            raise HTTPException(status_code=503, detail="AI service is temporarily unavailable. Please try again in a moment.")
        raise HTTPException(status_code=500, detail="Failed to apply fixes. Please try again.")


@api_router.post("/ats/download-fixed-docx")
@limiter.limit("10/minute")
async def ats_download_fixed_docx(request: Request, payload: dict):
    original_b64 = payload.get("original_file_base64", "")
    resume_data = payload.get("resume_data", {})

    if not original_b64:
        raise HTTPException(status_code=400, detail="No original file provided")

    try:
        b64_data = original_b64.split(",")[-1]
        file_bytes = base64.b64decode(b64_data)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 file data")

    try:
        loop = asyncio.get_event_loop()
        out_bytes = await loop.run_in_executor(None, _inject_into_docx, file_bytes, resume_data)
    except Exception:
        logger.exception("Word injection failed")
        raise HTTPException(status_code=500, detail="Failed to process document. Please try again.")

    name = resume_data.get("personal", {}).get("name", "resume")
    safe_name = re.sub(r'[^a-zA-Z0-9\s_-]', '', name).strip().replace(' ', '_') or "resume"
    filename = f"{safe_name}_ATS_Fixed.docx"

    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ========== JD Tailor ==========

@api_router.post("/jd/tailor")
@limiter.limit("20/minute")
async def jd_tailor(request: Request, payload: JDTailorRequest):
    if len(payload.jd_text.strip()) < 50:
        raise HTTPException(status_code=400, detail="JD must be at least 50 characters")
    if len(payload.resume_text.strip()) < 100:
        raise HTTPException(status_code=400, detail="Resume text must be at least 100 characters")
    try:
        return await ai_service.tailor_to_jd(payload.resume_text, payload.jd_text)
    except Exception as e:
        logger.exception("JD tailoring failed")
        if is_temporary_ai_error(e):
            raise HTTPException(status_code=503, detail="AI service is temporarily unavailable. Please try again in a moment.")
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again.")


@api_router.post("/jd/tailor-file")
@limiter.limit("20/minute")
async def jd_tailor_file(
    request: Request,
    jd_text: str = Form(...),
    file: UploadFile = File(...),
    
):
    if file.size and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5MB)")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5MB)")
    text = extract_text_from_bytes(content, file.filename or "")
    if len(jd_text.strip()) < 50:
        raise HTTPException(status_code=400, detail="JD must be at least 50 characters")
    try:
        result = await ai_service.tailor_to_jd(text, jd_text)
        result["original_resume_text"] = text
        return result
    except Exception as e:
        logger.exception("JD tailoring failed")
        if is_temporary_ai_error(e):
            raise HTTPException(status_code=503, detail="AI service is temporarily unavailable. Please try again in a moment.")
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again.")


@api_router.post("/jd/download-docx")
@limiter.limit("20/minute")
async def jd_download_docx(request: Request, payload: dict):
    name          = payload.get("candidate_name", "Your Name")
    job_title     = payload.get("job_title", "")
    company       = payload.get("company", "")
    summary       = payload.get("tailored_summary", "")
    skills        = payload.get("tailored_skills", [])
    original_text = payload.get("original_resume_text", "")

    doc = Document()
    for section in doc.sections:
        section.top_margin    = Pt(36)
        section.bottom_margin = Pt(36)
        section.left_margin   = Pt(54)
        section.right_margin  = Pt(54)

    p = doc.add_paragraph()
    run = p.add_run(name)
    run.bold = True
    run.font.size = Pt(20)
    run.font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
    p.paragraph_format.space_after = Pt(2)

    if job_title:
        p2 = doc.add_paragraph()
        run2 = p2.add_run(f"{job_title}" + (f"  ·  {company}" if company else ""))
        run2.bold = True
        run2.font.size = Pt(11)
        run2.font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
        p2.paragraph_format.space_after = Pt(4)

    sep = doc.add_paragraph()
    sep.add_run("─" * 72).font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
    sep.paragraph_format.space_after = Pt(6)

    h1 = doc.add_paragraph()
    r1 = h1.add_run("PROFESSIONAL SUMMARY")
    r1.bold = True
    r1.font.size = Pt(10)
    r1.font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
    h1.paragraph_format.space_after = Pt(2)
    doc.add_paragraph(summary).paragraph_format.space_after = Pt(8)

    h2 = doc.add_paragraph()
    r2 = h2.add_run("KEY SKILLS")
    r2.bold = True
    r2.font.size = Pt(10)
    r2.font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
    h2.paragraph_format.space_after = Pt(2)
    doc.add_paragraph(", ".join(skills)).paragraph_format.space_after = Pt(8)

    skip_titles = {"PROFESSIONAL SUMMARY", "SUMMARY", "OBJECTIVE", "CAREER OBJECTIVE",
                   "KEY SKILLS", "SKILLS", "TECHNICAL SKILLS", "CORE COMPETENCIES", "CORE SKILLS"}
    lines = original_text.split("\n")
    in_skip = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper in skip_titles:
            in_skip = True
            continue
        if stripped == stripped.upper() and 3 <= len(stripped) <= 60 and stripped.replace(" ", "").isalpha():
            in_skip = False
            hx = doc.add_paragraph()
            rx = hx.add_run(stripped)
            rx.bold = True
            rx.font.size = Pt(10)
            rx.font.color.rgb = RGBColor(0x0F, 0x3D, 0x2E)
            hx.paragraph_format.space_before = Pt(8)
            hx.paragraph_format.space_after  = Pt(2)
            continue
        if not in_skip:
            p = doc.add_paragraph(stripped)
            p.paragraph_format.space_after = Pt(2)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    safe_title = (job_title or "tailored-resume").lower().replace(" ", "-").replace("/", "-")[:40]
    filename = f"{safe_title}.docx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ========== AI Content Generation ==========

@api_router.post("/ai/generate", response_model=AIGenerateResponse)
@limiter.limit("20/minute")
async def ai_generate(request: Request, payload: AIGenerateRequest):
    try:
        result = await ai_service.generate_content(payload.prompt, payload.context or "", payload.kind)
        return AIGenerateResponse(text=result.get("text", ""), suggestions=result.get("suggestions", []))
    except Exception:
        logger.exception("AI generate failed")
        raise HTTPException(status_code=500, detail="AI generation failed. Please try again.")


# ========== Job Search ==========

@api_router.post("/jobs/search", response_model=JobSearchResponse)
@limiter.limit("15/minute")
async def search_jobs_endpoint(request: Request, payload: JobSearchRequest):
    try:
        raw = await jobs_service.search_jobs(
            search_term=payload.search_term,
            location=payload.location,
            hours_old=payload.hours_old,
            is_remote=payload.is_remote,
            results_per_page=payload.results_per_page,
            resume_skills=payload.resume_skills,
            min_salary=payload.min_salary,
            max_salary=payload.max_salary,
            seniority_levels=payload.seniority_levels,
            technologies=payload.technologies,
            min_employees=payload.min_employees,
            max_employees=payload.max_employees,
            min_funding=payload.min_funding,
            max_funding=payload.max_funding,
            industries=payload.industries,
            company_names=payload.company_names,
            easy_apply=payload.easy_apply,
            page=payload.page,
        )
        jobs: List[Job] = []
        for j in raw:
            try:
                jobs.append(Job(**j))
            except Exception:
                continue
        return JobSearchResponse(jobs=jobs, total=len(jobs), search_term=payload.search_term, location=payload.location)
    except Exception:
        logger.exception("Job search failed")
        raise HTTPException(status_code=500, detail="Job search failed. Please try again.")


# ========== Payments (Razorpay) ==========

PLAN_PRICES = {
    "pro_one-time":      49900,   # ₹499
    "premium_one-time":  89900,   # ₹899
}


@api_router.post("/payments/create-order", response_model=PaymentOrderResponse)
@limiter.limit("5/minute")
async def create_payment_order(request: Request, payload: PaymentOrderRequest):
    key_id = os.environ.get("RAZORPAY_KEY_ID", "")
    key_secret = os.environ.get("RAZORPAY_KEY_SECRET", "")

    if not key_id or key_id.startswith("REPLACE"):
        raise HTTPException(status_code=503, detail="Payment gateway not configured")

    if payload.plan not in ("pro", "premium"):
        raise HTTPException(status_code=400, detail="Invalid plan")
    if payload.billing not in ("one-time",):
        raise HTTPException(status_code=400, detail="Invalid billing period")

    amount = PLAN_PRICES.get(f"{payload.plan}_{payload.billing}", 0)

    try:
        import razorpay
        rzp = razorpay.Client(auth=(key_id, key_secret))
        order = rzp.order.create({
            "amount": amount,
            "currency": "INR",
            "receipt": f"{user_id[:8]}-{payload.plan}",
            "notes": {"plan": payload.plan, "billing": payload.billing, "user_id": user_id},
        })
        return PaymentOrderResponse(order_id=order["id"], amount=amount, currency="INR", key_id=key_id)
    except Exception:
        logger.exception("Razorpay order creation failed")
        raise HTTPException(status_code=500, detail="Could not initiate payment. Please try again.")


@api_router.post("/payments/verify")
async def verify_payment(payload: PaymentVerifyRequest):
    ensure_db_available()
    key_secret = os.environ.get("RAZORPAY_KEY_SECRET", "")

    msg = f"{payload.razorpay_order_id}|{payload.razorpay_payment_id}"
    expected = hmac.new(key_secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, payload.razorpay_signature):
        raise HTTPException(status_code=400, detail="Payment verification failed — invalid signature")

    if payload.plan not in ("pro", "premium"):
        raise HTTPException(status_code=400, detail="Invalid plan")

    await _db(lambda: supa.table("users").update({"plan": payload.plan}).eq("id", user_id).execute())

    result = await _db(lambda: supa.table("users").select("*").eq("id", user_id).execute())
    u = result.data[0]
    return {**user_to_public(u).dict(), "cal_booking_url": CAL_BOOKING_URL}


@api_router.post("/payments/webhook")
async def razorpay_webhook(request: Request):
    body = await request.body()
    webhook_secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    sig = request.headers.get("X-Razorpay-Signature", "")

    if not webhook_secret or webhook_secret.startswith("REPLACE"):
        raise HTTPException(status_code=503, detail="Webhook not configured")

    expected = hmac.new(webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        event = json.loads(body)
        event_type = event.get("event", "")
        logger.info(f"Razorpay webhook received: {event_type}")

        if event_type == "payment.captured":
            notes = event.get("payload", {}).get("payment", {}).get("entity", {}).get("notes", {})
            uid_val = notes.get("user_id")
            plan = notes.get("plan")
            if uid_val and plan in ("pro", "premium"):
                await _db(lambda: supa.table("users").update({"plan": plan}).eq("id", uid_val).execute())
                logger.info(f"Webhook: upgraded user {uid_val} to {plan}")
    except Exception:
        logger.exception("Webhook processing error")

    return {"status": "ok"}


app.include_router(api_router)

# Owner tools — served at http://localhost:8000/tools/
@app.get("/tools", include_in_schema=False)
async def tools_redirect():
    return RedirectResponse(url="/tools/")

app.mount("/tools", StaticFiles(directory=str(ROOT_DIR / "static"), html=True), name="tools")

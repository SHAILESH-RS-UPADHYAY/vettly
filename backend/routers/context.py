"""What the candidate tells Vettly: resume, GitHub, job description, notes, assignment and About me."""

import logging
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

import config
import users
from state import about_me_store, candidate_context, context_engine, github_scraper, resume_parser

logger = logging.getLogger("vettly.context")
router = APIRouter()


@router.get("/status")
async def get_status():
    """Which sources the candidate has added, for the setup checklist."""
    return {
        "context_loaded": context_engine.has_context(),
        "resume_loaded": context_engine.has_resume(),
        "github_loaded": context_engine.has_github(),
    }


@router.post("/upload/resume")
async def upload_resume(file: UploadFile = File(...)):
    """Upload and parse a resume (PDF or DOCX)."""
    try:
        content = await file.read()
        filename = Path(file.filename or "resume").name  # a bare name: "../" can never climb out of uploads/
        if len(content) > 10 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"error": "That file is over 10 MB"})

        if users.auth_enabled():
            # hosted: parse a temporary copy and keep only the text, never the file
            with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix, delete=False) as tmp:
                tmp.write(content)
            try:
                parsed = resume_parser.parse(Path(tmp.name))
            finally:
                os.unlink(tmp.name)
        else:
            save_path = config.UPLOADS_DIR / filename
            save_path.write_bytes(content)
            parsed = resume_parser.parse(save_path)
        parsed["file_name"] = filename
        context_engine.set_resume(parsed)

        logger.info(f"Resume uploaded and parsed: {filename}")
        return {
            "status": "success",
            "filename": filename,
            "parsed_sections": list(parsed.keys()),
            "preview": parsed.get("summary", "")[:200],
        }
    except Exception as e:
        logger.error(f"Resume upload failed: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.get("/github/repos/{username}")
async def get_github_repos(username: str):
    """Fetch all public repositories for a given GitHub username."""
    try:
        repos = await github_scraper.fetch_user_repos(username)
        return {"status": "success", "username": username, "repos": repos}
    except Exception as e:
        logger.error(f"Failed to fetch repos for {username}: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.post("/github/import")
async def import_github(
    username: str = Form(...),
    repos: str = Form(default=""),  # comma-separated repo names, empty = all
):
    """Import GitHub profile and repo details."""
    try:
        repo_list = [r.strip() for r in repos.split(",") if r.strip()] if repos else None
        profile_data = await github_scraper.scrape_profile(username, repo_list)
        context_engine.set_github(profile_data)

        logger.info(f"GitHub profile imported: {username}")
        return {
            "status": "success",
            "username": username,
            "repos_imported": len(profile_data.get("repos", [])),
        }
    except Exception as e:
        logger.error(f"GitHub import failed: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.get("/context")
async def get_context():
    """Get the current loaded context summary."""
    return {
        "resume": context_engine.get_resume_summary(),
        "resume_file": context_engine.resume_file,
        "github": context_engine.github,
        "custom": context_engine.get_custom_contexts(),
        "full_context_length": len(candidate_context()),
    }


@router.post("/context/structured")
async def add_structured_context(request: Request):
    """Add structured context from the multi-tab dashboard."""
    try:
        data = await request.json()
        if not data:
            return JSONResponse(status_code=400, content={"error": "No data provided"})
        context_engine.set_structured_context(data)
        return {"status": "success", "categories": list(data.keys())}
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.get("/context/structured")
async def get_structured_context():
    """Get previously saved structured context."""
    return context_engine.get_structured_context()


@router.get("/context/resume-extract")
async def get_resume_extract():
    """Get parsed resume data in structured format for auto-fill."""
    extract = context_engine.get_resume_extract()
    if not extract:
        return JSONResponse(status_code=404, content={"error": "No resume uploaded"})
    return extract


@router.get("/context/job-description")
async def get_job_description():
    """The saved job description, split back into the title, company and text it was saved from."""
    jd = context_engine.get_custom_context("TARGET_JOB_DESCRIPTION")
    if not jd:
        return {}
    head, _, description = jd.partition("Job Description:")
    fields = dict(line.split(": ", 1) for line in head.strip().splitlines() if ": " in line)
    return {
        "title": fields.get("Job Title", "").strip(),
        "company": fields.get("Company", "").strip(),
        "description": description.strip(),
    }


@router.post("/context/job-description")
async def add_job_description(
    title: str = Form(default=""),
    company: str = Form(default=""),
    description: str = Form(...),
):
    """Add job description context for targeted answers."""
    jd_content = ""
    if title:
        jd_content += f"Job Title: {title}\n"
    if company:
        jd_content += f"Company: {company}\n"
    jd_content += f"\nJob Description:\n{description}"

    context_engine.add_custom_context("TARGET_JOB_DESCRIPTION", jd_content)

    # Sync into assignment context so answers are prioritized and grounded
    existing_assignment = context_engine.get_assignment() or {}
    updated_assignment = {
        **existing_assignment,
        "title": title or existing_assignment.get("title", "the target role"),
        "company": company or existing_assignment.get("company", ""),
        "description": description,
    }
    context_engine.set_assignment(updated_assignment)
    logger.info(f"Job description added & assignment synchronized: {title} at {company}")

    return {
        "status": "success",
        "message": f"Job description saved: {title or 'Untitled'} at {company or 'Unknown'}",
    }


@router.post("/context/notes")
async def add_interview_notes(
    notes: str = Form(...),
):
    """Add personal interview notes/tips."""
    context_engine.add_custom_context("INTERVIEW_NOTES", notes)
    logger.info("Interview notes added")
    return {"status": "success", "message": "Interview notes saved"}


# ─── Assignment / Assessment Context ──────────────────────────


@router.post("/context/assignment")
async def save_assignment(request: Request):
    """Save company assignment/assessment context (HIGHEST PRIORITY)."""
    try:
        data = await request.json()
        if not data or not data.get("details", "").strip():
            return JSONResponse(status_code=400, content={"error": "Assignment details are required."})

        context_engine.set_assignment(
            {
                "company": data.get("company", "").strip(),
                "title": data.get("title", "").strip(),
                "details": data.get("details", "").strip(),
                "key_points": data.get("key_points", "").strip(),
            }
        )

        logger.info(f"Assignment saved: {data.get('title', 'Untitled')} @ {data.get('company', 'N/A')}")
        return {
            "status": "success",
            "message": f"Assignment saved: {data.get('title', 'Untitled')} at {data.get('company', 'Unknown')}",
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/context/assignment")
async def get_assignment():
    """Get saved assignment/assessment data."""
    return context_engine.get_assignment()


# ─── About Me Endpoints ──────────────────────────────────────


@router.get("/api/about-me")
async def get_about_me():
    """Get saved about-me data."""
    return {
        "status": "success",
        "data": about_me_store.get_data(),
    }


@router.post("/api/about-me")
async def save_about_me(request: Request):
    """Save about-me data (intro, facts, tell-me-about-yourself)."""
    try:
        data = await request.json()
        about_me_store.set_data(data)

        # Also inject into context engine as custom context
        intro_ctx = about_me_store.get_intro_context()
        if intro_ctx:
            context_engine.add_custom_context("ABOUT_ME", intro_ctx)

        return {"status": "success", "message": "About-me data saved"}
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})

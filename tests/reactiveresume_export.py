"""A Reactive Resume account export (#270), shaped as 6.1.2's
GET /api/openapi/auth/account/export?includeUploads=true answers (checked
against a real one), and Backuparr's zip of it."""
import base64
import copy

from apps import reactiveresume

USER_ID = "01a26cdd-cda2-716d-be95-9a6fb4727126"
RESUME_ID = "01a26d97-fb35-763d-a83e-ca8db2ecd2a8"
LETTER_ID = "01a26d97-fbb5-7d1e-9a43-55b0e1f5cf11"
UPLOAD_KEY = f"uploads/{USER_ID}/pictures/4b3d6ee5-b2d4-4b98-9bf0-a5c5c1d36443.pdf"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" + b"x" * 2000

_EXPORT = {
    "exportedAt": "2026-12-13T04:10:13.998Z",
    "uploads": {
        "files": [{"key": UPLOAD_KEY, "base64": base64.b64encode(PDF).decode()}],
        "skipped": [{"key": "/photos/sample-picture.jpg", "reason": "external-reference"}],
    },
    "applicationProfile": None,
    "user": {"id": USER_ID, "name": "Alex", "email": "alex@example.test", "username": "alex",
             "displayUsername": "alex", "image": None, "timezone": "UTC", "locale": None, "emailVerified": False,
             "createdAt": "2026-12-13T00:46:45.154Z", "updatedAt": "2026-12-13T00:46:45.154Z"},
    "resumes": [
        {"id": RESUME_ID, "name": "Software Engineer", "slug": "software-engineer", "tags": ["eng"],
         "data": {"basics": {"name": "David Kowalski", "headline": "Game Developer"},
                  "picture": {"url": "/photos/sample-picture.jpg"}},
         "isPublic": False, "isLocked": False, "createdAt": "2026-12-13T04:10:05.941Z"},
        {"id": "01a26d97-fb8e-7244-a0e7-1f17d667176f", "name": "Größe Ü résumé — 履歴書", "slug": "resume",
         "tags": [], "data": {"basics": {"name": ""}}, "isPublic": False},
    ],
    "coverLetters": [{"id": LETTER_ID, "name": "Lumen letter", "recipient": "", "content": "<p>Dear team,</p>",
                      "resumeId": RESUME_ID}],
    "documentVersions": {
        "resumes": [{"id": "01a26d97-fba4-72b8-b5ad-849387bb504a", "resumeId": RESUME_ID, "kind": "named",
                     "name": "Sent to Lumen", "data": {"basics": {"name": "David Kowalski"}}}],
        "letters": [{"id": "01a26d97-fbc7-752a-8f44-1b8d9d3c4a1a", "coverLetterId": LETTER_ID, "kind": "named",
                     "name": "First draft", "data": {"content": "<p>Dear team,</p>"}}],
    },
    "applications": [{"id": "01a26d97-ea6f-75f4-82c6-3250b0359c47", "company": "Lumen", "role": "Engineer",
                      "postingFileUrl": f"/api/{UPLOAD_KEY}", "submittedAt": None}],
    "applicationPipeline": {"revision": 0, "lanes": [{"id": "application-lane:x:saved", "category": "saved"}]},
    "aiContentReports": [],
    "career": {"profile": {}, "reviewedAnswers": [], "facts": [], "stories": [], "artifacts": [], "schedules": [],
               "notifications": [], "threads": [], "messages": [], "attachments": [], "opportunities": [], "jobs": [],
               "transcripts": [], "workspaces": [], "aiRequests": [], "writingReviews": []},
    "feedback": {"links": [{"id": "01a26d98-17c6-721f-b8de-3f0ce4d42971", "resumeId": RESUME_ID,
                            "label": "Coach Sam", "snapshot": {"basics": {"name": "David Kowalski"}}}],
                 "comments": [], "events": []},
}


def export(**changes):
    """A copy of the export, with top-level fields changed (None removes)."""
    data = copy.deepcopy(_EXPORT)
    for field, value in changes.items():
        if value is None:
            data.pop(field, None)
        else:
            data[field] = value
    return data


def backuparr_zip(path, version="6.1.2", data=None):
    reactiveresume.build_zip(data or export(), str(path), version)
    return str(path)

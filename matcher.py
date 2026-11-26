import json
import os
import requests
from bs4 import BeautifulSoup
import pypdf
import io
from openai import AzureOpenAI


def fetch_url_text(url: str) -> str:
    """Fetch and extract text content from a URL."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def extract_pdf_text(file_bytes: bytes) -> str:
    """Extract text from a PDF file."""
    reader = pypdf.PdfReader(io.BytesIO(file_bytes))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages)


ASSIGNMENT_FIELDS = {
    "name": "the assignment / role title",
    "broker": "the company publishing or brokering the assignment (the site or consultancy broker, not the end customer)",
    "description": "the full assignment description: background, tasks, requirements, scope, period, location. Keep the original language and wording; plain text, use line breaks between sections",
    "contact_person": "name of the contact person for the assignment",
    "contact_phone": "the contact person's phone number",
    "contact_email": "the contact person's e-mail address",
}


def _openai_client() -> AzureOpenAI:
    return AzureOpenAI(
        api_key=os.environ["AZURE_OPENAI_API_KEY"],
        api_version=os.environ.get("AZURE_OPENAI_API_VERSION", "2024-02-01"),
        azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
    )


def extract_assignment_fields(page_text: str) -> dict[str, str]:
    """Pull assignment details out of a scraped assignment page.
    Returns only the fields the page actually contains (non-empty strings)."""
    field_spec = "\n".join(f'- "{k}": {v}' for k, v in ASSIGNMENT_FIELDS.items())
    response = _openai_client().chat.completions.create(
        model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": "You extract structured data from IT consultant assignment postings. "
                "Answer with a JSON object only. Use exactly these keys:\n"
                f"{field_spec}\n"
                "Use an empty string for anything the text does not state. Never guess or invent values.",
            },
            # Long pages are cut; the posting itself is near the top in practice.
            {"role": "user", "content": page_text[:30000]},
        ],
    )
    data = json.loads(response.choices[0].message.content or "{}")
    result = {}
    for key in ASSIGNMENT_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    return result


def match_cv_to_assignment(
    assignment_text: str,
    cv_text: str,
    consultant_name: str,
):
    """
    Use Azure OpenAI to match a CV against an assignment and produce:
    - motivation: a short cover letter / motivation text
    - requirements_match: structured analysis of how each requirement is met
    Yields text chunks for streaming.
    """
    client = _openai_client()

    swedish_keywords = ["uppdrag", "krav", "erfarenhet", "ansökan", "konsult", "leverantör", "myndighet", "kommun", "kompetens"]
    is_swedish = sum(1 for w in swedish_keywords if w in assignment_text.lower()) >= 2
    language_instruction = "Respond entirely in Swedish." if is_swedish else "Respond in English."

    prompt = f"""Assignment Description:
{assignment_text}

---

Consultant Name: {consultant_name}

CV / Resume:
{cv_text}

---

{language_instruction}

Please provide your analysis in the following format:

## Motivation Letter

[Write a professional motivation letter in first person on behalf of {consultant_name}]

## Requirement Matching

For each key requirement in the assignment, assess the consultant's fit:

| Requirement | Match | Evidence from CV |
|-------------|-------|-----------------|
| [requirement] | ✅ Met / ⚠️ Partial / ❌ Not met | [specific evidence] |

## Overall Assessment

[2-3 sentences summarizing the overall fit and any key gaps]
"""

    stream = client.chat.completions.create(
        model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
        messages=[
            {
                "role": "system",
                "content": f"""You are an expert recruitment consultant helping match IT consultants to assignments.
Your task is to analyze an assignment description and a consultant's CV, then produce:
1. A concise, professional motivation letter (3-4 paragraphs) written in first person on behalf of the consultant.
2. A structured requirement matching analysis showing which requirements are met, partially met, or not met.

Be honest and specific. Reference actual skills and experience from the CV.

{language_instruction}""",
            },
            {"role": "user", "content": prompt},
        ],
        stream=True,
    )

    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content

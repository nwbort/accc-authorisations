#!/usr/bin/env python3
"""
Parses downloaded authorisation HTML pages, finds final determination PDFs in the
Decisions section, and downloads each to docs/<id>/<filename>.

Also updates authorisations.json with a 'final_determination' entry for each case.

Usage:
    python3 fetch_docs.py [--input authorisations.json] [--pages-dir pages]
                          [--docs-dir docs] [--workers 20]
"""

import argparse
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.accc.gov.au"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; accc-authorisation-scraper/1.0; research purposes)"
    )
}

_local = threading.local()


def get_session() -> requests.Session:
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    return _local.session


def parse_final_determination(html: str) -> dict | None:
    """
    Find the final determination PDF on an authorisation detail page.

    Looks for a document link whose aria-label contains 'final determination'
    (case-insensitive) in any view-grouping section.
    Returns a dict with document metadata, or None if not found.
    """
    soup = BeautifulSoup(html, "html.parser")

    for grouping in soup.select("div.view-grouping"):
        heading_el = grouping.select_one("div.view-grouping-header h2")
        section = heading_el.get_text(strip=True) if heading_el else None

        for row in grouping.select("table.views-table tr.contextual-region"):
            file_span = row.select_one("span.file")
            if not file_span:
                continue

            a = file_span.select_one("a[href]")
            if not a:
                continue

            aria_label = a.get("aria-label", "")
            if "final determination" not in aria_label.lower():
                continue

            href = a.get("href", "")
            if "/system/files/" not in href:
                continue

            download_url = BASE_URL + href if href.startswith("/") else href
            clean_path = href.split("?")[0]
            filename = unquote(os.path.basename(clean_path))

            time_el = row.select_one("time")
            date_iso = time_el.get("datetime") if time_el else None
            date_str = time_el.get_text(strip=True) if time_el else None

            return {
                "section": section,
                "title": aria_label,
                "filename": filename,
                "download_url": download_url,
                "date_iso": date_iso,
                "date": date_str,
            }

    return None


def download_doc(doc: dict, dest_dir: Path) -> tuple[str, str]:
    """Returns (filename, status) where status is 'saved', 'skipped', or 'error:<msg>'."""
    dest = dest_dir / doc["filename"]
    if dest.exists():
        return doc["filename"], "skipped"
    try:
        session = get_session()
        resp = session.get(doc["download_url"], headers=HEADERS, timeout=60)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        return doc["filename"], "saved"
    except Exception as exc:
        return doc["filename"], f"error:{exc}"


def process_authorisation(auth: dict, pages_dir: Path, docs_dir: Path) -> dict:
    """Parse final determination from saved HTML and download it. Returns updated dict."""
    mid = auth["id"]
    html_path = pages_dir / f"{mid}.html"

    if not html_path.exists():
        auth["final_determination"] = None
        return auth

    html = html_path.read_text(errors="replace")
    doc = parse_final_determination(html)

    if doc:
        dest_dir = docs_dir / mid
        dest_dir.mkdir(parents=True, exist_ok=True)
        _, status = download_doc(doc, dest_dir)
        doc["local_path"] = (
            str(dest_dir / doc["filename"]) if status in ("saved", "skipped") else None
        )
        doc["download_status"] = status

    auth["final_determination"] = doc
    return auth


def main():
    parser = argparse.ArgumentParser(
        description="Download final determination PDFs from authorisation pages"
    )
    parser.add_argument("--input", default="authorisations.json")
    parser.add_argument("--pages-dir", default="pages")
    parser.add_argument("--docs-dir", default="docs")
    parser.add_argument("--workers", type=int, default=20)
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Error: {input_path} not found.", file=sys.stderr)
        sys.exit(1)

    with open(input_path, encoding="utf-8") as f:
        data = json.load(f)

    authorisations = data["authorisations"]
    pages_dir = Path(args.pages_dir)
    docs_dir = Path(args.docs_dir)
    docs_dir.mkdir(exist_ok=True)

    total = len(authorisations)
    saved = skipped = errors = no_doc = done = 0
    lock = threading.Lock()
    updated: dict[str, dict] = {}

    print(f"Processing {total} authorisation pages → {docs_dir}/", flush=True)
    print(f"Workers: {args.workers}\n", flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(process_authorisation, a, pages_dir, docs_dir): a
            for a in authorisations
        }
        for future in as_completed(futures):
            auth = future.result()
            doc = auth.get("final_determination")

            with lock:
                updated[auth["id"]] = auth
                done += 1
                if not doc:
                    no_doc += 1
                else:
                    st = doc.get("download_status", "")
                    if st == "saved":
                        saved += 1
                    elif st == "skipped":
                        skipped += 1
                    elif st.startswith("error"):
                        errors += 1
                        print(
                            f"  WARN {auth['id']} {doc['filename']}: {st}", flush=True
                        )

                if done % 100 == 0 or done == total:
                    print(
                        f"  {done}/{total}  saved={saved}  skipped={skipped}"
                        f"  errors={errors}  no-determination={no_doc}",
                        flush=True,
                    )

    data["authorisations"] = [updated[a["id"]] for a in authorisations]

    with open(input_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(
        f"\nDone. saved={saved}  skipped={skipped}  errors={errors}"
        f"  cases without final determination={no_doc}"
    )
    print(f"authorisations.json updated with final determination metadata.")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()

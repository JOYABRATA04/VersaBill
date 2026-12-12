"""Build a source-only zip from committed files, with a credential preflight."""
import argparse
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import zipfile


PRIVATE_CONTENT = (
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|xkeysib-[A-Za-z0-9_-]{30,})\b",
    rb"(?im)^\s*(?:export\s+)?(?:DJANGO_SECRET_KEY|FIELD_ENCRYPTION_KEY|DB_PASSWORD|BREVO_API_KEY|EMAIL_HOST_PASSWORD|REDIS_URL|SECURITY_REDIS_URL|MINTY_MEDIA_SECRET_ACCESS_KEY)\s*=\s*(?!\s*(?:$|#|\$|<))[^\r\n ]+",
)
EXCLUDED_PARTS = {".git", ".venv", "venv", "myenv", "env", "media", "staticfiles",
                  "node_modules", "__pycache__", "backups", "uploads", "__MACOSX"}
EXCLUDED_SUFFIXES = {".sqlite3", ".sqlite", ".db", ".sql", ".dump", ".log", ".zip",
                     ".tar", ".gz", ".pem", ".key", ".p12", ".pfx"}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".woff", ".woff2"}


def allowed(path):
    parts = path.parts
    if any(part in EXCLUDED_PARTS or part.startswith(".env") and part != ".env.example"
           for part in parts):
        return False
    if path.suffix.lower() in EXCLUDED_SUFFIXES:
        return False
    # Exports can contain customer and financial data. Only the audited starter catalogue is source.
    return path.suffix.lower() != ".csv" or path == PurePosixPath("versabill_gst_starter_review.csv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    archive = subprocess.check_output(["git", "archive", "--format=tar", options.ref])
    payloads = []
    with tarfile.open(fileobj=io.BytesIO(archive)) as tracked_files:
        for entry in tracked_files:
            path = PurePosixPath(entry.name)
            if not allowed(path) or entry.isdir():
                continue
            if not entry.isfile() or path.is_absolute() or ".." in path.parts:
                sys.exit(f"Unsupported source entry: {path}")
            content = tracked_files.extractfile(entry).read()
            if path.suffix.lower() not in BINARY_SUFFIXES:
                for line, value in enumerate(content.splitlines(), 1):
                    if not any(re.search(pattern, value) for pattern in PRIVATE_CONTENT):
                        continue
                    # The required settings in Django read a variable with the same name.
                    runtime_ref = rb"""\s*([a-z_]+)\s*=\s*env\(["']\1["'](?:,\s*default=[a-z_][a-z_0-9]*)?\)\s*"""
                    if re.fullmatch(runtime_ref, value, re.IGNORECASE):
                        continue
                    sys.exit(f"Possible credential at {path}:{line}. Review privately.")
            payloads.append((entry, content))
    with zipfile.ZipFile(options.output, "x", zipfile.ZIP_DEFLATED) as output:
        for entry, content in payloads:
            item = zipfile.ZipInfo(entry.name)
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = (0o100000 | entry.mode) << 16
            output.writestr(item, content)
    print(f"Packaged {len(payloads)} scanned source files")


if __name__ == "__main__":
    main()

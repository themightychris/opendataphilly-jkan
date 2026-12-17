# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Turn a dataset issue form into a gitsheets change, then check its links.

Run by .github/workflows/dataset-issue.yml:

    uv run scripts/python/dataset_issue.py run --out <dir>

It reads the issue from the event file GitHub Actions provides
($GITHUB_EVENT_PATH), never from the command line, and treats every value in
the issue as untrusted data: values only ever reach gitsheets as JSON in a
file, and git, gh and gitsheets are called with argument lists, not a shell.

It commits the change on the current branch with gitsheets (one commit,
authored by the github-actions bot), and writes to <dir>:

- result.json   {"status": "ok" | "invalid", "kind", "slug", "pr_title",
                 "pr_body_file", "comment_file"}
- comment.md    the comment to post on the issue
- pr-body.md    the pull request description (status "ok" only)

Exit 0 for "ok" and "invalid" (an invalid request is the user's to fix, not
a workflow failure); exit 1 when something unexpected broke.
"""
import argparse
import datetime
import http.client
import ipaddress
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORMS = {
    "update": ROOT / ".github/ISSUE_TEMPLATE/update-dataset.yml",
    "add": ROOT / ".github/ISSUE_TEMPLATE/add-dataset.yml",
}
LABELS = {"dataset-update": "update", "dataset-add": "add"}
SCHEMA = ROOT / "_data/schemas/dataset.schema.json"
SLUG_RE = re.compile(r"^[a-z0-9]+([-_][a-z0-9]+)*$")
EMPTY = {"", "_No response_", "None"}
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
SIMPLE_FIELDS = ["title", "notes", "organization", "license",
                 "area_of_interest", "maintainer", "maintainer_email",
                 "source", "modified"]
RESOURCE_FIELDS = ["name", "url", "format", "description"]
MAX_URLS = 15
URL_TIMEOUT = 10
NOTES_PREVIEW = 200


# --- Reading the issue form --------------------------------------------------

def form_fields(form_path):
    """[(label, id, type, multiple)] for the input elements of a form."""
    form = yaml.safe_load(pathlib.Path(form_path).read_text())
    fields = []
    for element in form["body"]:
        if element["type"] == "markdown":
            continue
        attrs = element["attributes"]
        fields.append((attrs["label"], element["id"], element["type"],
                       attrs.get("multiple", False)))
    return fields


def parse_body(body, fields):
    """Map an issue-form body to {field id: value}, skipping blank answers.

    GitHub writes each answer as `### <label>`, a blank line, then the
    answer. A `### ` line only counts as a heading when it is the label of a
    later field in the form, so a description that contains its own
    headings is kept whole. Answers left blank (`_No response_`) are left
    out; a multiple-choice answer becomes a list.
    """
    labels = [label for label, *_ in fields]
    by_label = {label: rest for label, *rest in fields}
    values, current, lines = {}, None, []

    def finish():
        if current is None:
            return
        text = "\n".join(lines).strip()
        id_, type_, multiple = by_label[current]
        if type_ != "textarea":
            text = " ".join(text.split())
        if text in EMPTY:
            return
        if multiple or (type_ == "input" and id_ == "category"):
            values[id_] = [v.strip() for v in text.split(",") if v.strip()]
        else:
            values[id_] = text

    next_index = 0
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        heading = line[4:].strip() if line.startswith("### ") else None
        if heading in labels[next_index:]:
            finish()
            current, lines = heading, []
            next_index = labels.index(heading, next_index) + 1
        elif current is not None:
            lines.append(line)
    finish()
    return values


def slugify(title):
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    return re.sub(r"-{2,}", "-", slug)


def _resource_from(values, prefix):
    resource = {}
    for key in RESOURCE_FIELDS:
        if f"{prefix}_{key}" in values:
            resource[key] = values[f"{prefix}_{key}"]
    return resource


def build_update(values, existing, today):
    """Return (merge patch, errors) for an update request."""
    errors = []
    patch = {"slug": existing["slug"]}
    for key in SIMPLE_FIELDS:
        if key in values and values[key] != existing.get(key):
            patch[key] = values[key]
    if "category" in values and values["category"] != existing.get("category"):
        patch["category"] = values["category"]

    resource = _resource_from(values, "resource_1")
    if resource:
        resources = [dict(r) for r in existing.get("resources", [])]
        name = resource.get("name")
        match = next((r for r in resources
                      if name and r.get("name", "").casefold() == name.casefold()),
                     None)
        if not name:
            errors.append("resource_1_name: give the name of the resource "
                          "to change, or a name for a new one")
        elif match is not None:
            resource.pop("name")
            if any(match.get(k) != v for k, v in resource.items()):
                match.update(resource)
                patch["resources"] = resources
        else:
            for key in ("url", "format"):
                if key not in resource:
                    errors.append(
                        f"resource_1_{key}: needed to add a new resource "
                        f"(no resource on this dataset is named {name!r})")
            resources.append(resource)
            patch["resources"] = resources

    if len(patch) == 1 and not errors:
        errors.append("(form): nothing to change: every field is blank or "
                      "already has the value given")
    patch["metadata_modified"] = today
    return patch, errors


def build_add(values, today):
    """Return (record, errors) for an add request."""
    errors = []
    record = {"schema": "philadelphia", "metadata_modified": today,
              "body": ""}
    for key in SIMPLE_FIELDS:
        if key in values:
            record[key] = values[key]
    if "category" in values:
        record["category"] = values["category"]
    record["slug"] = values.get("slug") or slugify(values.get("title", ""))
    resources = []
    for n in range(1, 10):
        resource = _resource_from(values, f"resource_{n}")
        if resource:
            resources.append(resource)
    record["resources"] = resources
    if not record["slug"]:
        errors.append("slug: give a slug or a title to make one from")
    return record, errors


# --- gitsheets ---------------------------------------------------------------

def gitsheets(*args):
    return subprocess.run(["npx", "--no-install", "gitsheets", *args],
                          cwd=ROOT, capture_output=True, text=True)


def read_record(slug):
    """The record as a dict, or None when there is no record with that slug."""
    result = gitsheets("read", "datasets", slug)
    if result.returncode == 66:
        return None
    if result.returncode != 0:
        raise RuntimeError(f"gitsheets read failed: {result.stderr}")
    return json.loads(result.stdout)


def validation_issues(stderr):
    """The `field: message` lines from a gitsheets ValidationError."""
    lines = []
    for line in stderr.splitlines():
        line = line.strip()
        if line.startswith("issue:"):
            lines.append(re.sub(r"\s*\(json-schema\)$", "",
                                line[len("issue:"):].strip()))
    return lines


def allowed_values_hint(issue, schema):
    """For an enum failure, the full list of allowed values."""
    field = issue.split(":", 1)[0]
    node = {"properties": schema["properties"]}
    for part in field.split("."):
        if part.isdigit():
            node = node.get("items", {})
        else:
            node = node.get("properties", {}).get(part, {})
    if "enum" in node.get("items", node):
        values = node.get("items", node)["enum"]
        return f"{field}: allowed values are " + "; ".join(values)
    return None


# --- Checking resource URLs --------------------------------------------------

class BlockedAddress(Exception):
    pass


def check_host(url, resolve=socket.getaddrinfo):
    """Refuse URLs that point at private, loopback or link-local addresses."""
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BlockedAddress("not an http(s) URL")
    try:
        infos = resolve(parts.hostname, port or 443)
    except socket.gaierror as e:
        raise urllib.error.URLError(f"cannot resolve host: {e}") from e
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise BlockedAddress("points at a private address; not checked")


class CheckedRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, method, user_agent):
    request = urllib.request.Request(url, method=method, headers={
        "User-Agent": user_agent, "Accept": "*/*"})
    if method == "GET":
        request.add_header("Range", "bytes=0-1023")
    opener = urllib.request.build_opener(CheckedRedirects)
    response = opener.open(request, timeout=URL_TIMEOUT)
    try:
        if method == "GET":
            response.read(1024)
        return response
    finally:
        response.close()


def _size(response):
    total = response.headers.get("Content-Range", "").rpartition("/")[2]
    if total.isdigit():
        return int(total)
    length = response.headers.get("Content-Length")
    if response.status == 200 and length and length.isdigit():
        return int(length)
    return None


def check_url(url, user_agent, opener=_open, sleep=time.sleep):
    """HEAD the URL, then a 1 KB GET if HEAD fails; retry once on errors."""
    try:
        check_host(url)
    except BlockedAddress as e:
        return {"url": url, "ok": False, "status": "skipped", "note": str(e)}
    except urllib.error.URLError as e:
        return {"url": url, "ok": False, "status": "error",
                "note": str(e.reason)}
    last = None
    for attempt in range(2):
        for method in ("HEAD", "GET"):
            try:
                response = opener(url, method, user_agent)
                final = response.geturl()
                return {
                    "url": url, "ok": True, "status": str(response.status),
                    "method": method,
                    "type": (response.headers.get("Content-Type") or "")
                    .split(";")[0].strip(),
                    "size": _size(response),
                    "redirect": final if final != url else "",
                }
            except BlockedAddress as e:
                return {"url": url, "ok": False, "status": "skipped",
                        "note": f"redirect {e}"}
            except urllib.error.HTTPError as e:
                last = {"url": url, "ok": False, "status": str(e.code),
                        "note": e.reason or ""}
                if e.code < 500 and method == "GET":
                    return last
            except (urllib.error.URLError, http.client.HTTPException,
                    OSError) as e:
                reason = getattr(e, "reason", None) or e
                last = {"url": url, "ok": False, "status": "error",
                        "note": str(reason)}
        if attempt == 0:
            sleep(2)
    return last


def check_urls(records, user_agent, checker=check_url, sleep=time.sleep):
    seen, results = set(), []
    for record in records:
        for resource in record.get("resources", []):
            url = resource.get("url", "")
            if not url or url in seen:
                continue
            seen.add(url)
            if len(seen) > MAX_URLS:
                results.append({"url": url, "ok": False, "status": "skipped",
                                "note": f"only the first {MAX_URLS} links "
                                        "are checked",
                                "name": resource.get("name", "")})
                continue
            if results:
                sleep(0.5)
            result = checker(url, user_agent)
            result["name"] = resource.get("name", "")
            results.append(result)
    return results


# --- Writing the comment -----------------------------------------------------

def code(text):
    """Inline code that cannot break out of a table cell or the span."""
    text = " ".join(str(text).split()).replace("`", "'").replace("|", "\\|")
    return f"`{text}`" if text else ""


def fenced(lines):
    text = "\n".join(lines)
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def human_size(size):
    if size is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def url_table(results):
    rows = ["| Resource | URL | Status | Type | Size | Redirects to |",
            "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        status = r["status"]
        status = f"OK {status}" if r["ok"] else f"Warning: {status}"
        if r.get("note"):
            status += f" ({r['note']})"
        rows.append("| " + " | ".join([
            code(r.get("name", "")), code(r["url"]), code(status),
            code(r.get("type", "")), human_size(r.get("size")),
            code(r.get("redirect", "")),
        ]) + " |")
    return "\n".join(rows)


def describe_changes(kind, patch, existing):
    lines = []
    keys = sorted(patch, key=lambda k: (k == "metadata_modified", k == "resources"))
    for key in keys:
        value = patch[key]
        if key in ("slug", "body", "schema"):
            continue
        if key == "resources":
            old = (existing or {}).get("resources", [])
            before = {r.get("name") for r in old}
            for r in value:
                if r.get("name") not in before:
                    lines.append(f"- `resources`: add {code(r.get('name', ''))}"
                                 f" ({code(r.get('format', ''))}) at "
                                 f"{code(r.get('url', ''))}")
                elif r not in old:
                    lines.append(f"- `resources`: change "
                                 f"{code(r.get('name', ''))}")
            continue
        if isinstance(value, list):
            shown = ", ".join(code(v) for v in value)
        else:
            text = str(value)
            if len(text) > NOTES_PREVIEW:
                text = text[:NOTES_PREVIEW] + "..."
            shown = code(text)
        lines.append(f"- `{key}`: {shown}")
    return "\n".join(lines)


def invalid_comment(errors, schema):
    hints = [h for h in (allowed_values_hint(e, schema) for e in errors) if h]
    parts = [
        "**This request can't be applied yet.** Edit the issue (the `...` "
        "menu at the top of the issue, then **Edit**) to fix the lines "
        "below, and the bot will try again.",
        fenced(errors),
    ]
    if hints:
        parts += ["Allowed values:", fenced(hints)]
    parts.append("No pull request was opened for this version of the "
                 "request.")
    return "\n\n".join(parts) + "\n"


def ok_comment(kind, slug, changes, results):
    what = "Update to" if kind == "update" else "New dataset"
    parts = [f"**{what} {code(slug)}, ready for a maintainer to review:**",
             changes]
    if results:
        warnings = sum(1 for r in results if not r["ok"])
        summary = ("All links answered." if not warnings else
                   f"{warnings} of {len(results)} links did not answer "
                   "cleanly. That is a warning, not a blocker: a maintainer "
                   "will look before merging.")
        parts += ["### Link check", summary, url_table(results),
                  f"_HEAD request, then a 1 KB GET if needed; "
                  f"{URL_TIMEOUT} s timeout, one retry._"]
    return "\n\n".join(parts) + "\n"


# --- The run -----------------------------------------------------------------

def load_issue(event_path):
    event = json.loads(pathlib.Path(event_path).read_text())
    issue = event["issue"]
    labels = {label["name"] for label in issue.get("labels", [])}
    kinds = {LABELS[name] for name in labels if name in LABELS}
    return issue["number"], kinds, issue.get("body") or ""


def run(out, event_path, today, repository):
    out.mkdir(parents=True, exist_ok=True)
    schema = json.loads(SCHEMA.read_text())
    number, kinds, body = load_issue(event_path)
    result = {"number": number, "comment_file": str(out / "comment.md")}

    def invalid(errors, kind=None, slug=None):
        result.update(status="invalid", kind=kind, slug=slug)
        (out / "comment.md").write_text(invalid_comment(errors, schema))

    if len(kinds) != 1:
        invalid(["(labels): the issue needs exactly one of the labels "
                 "dataset-update or dataset-add"])
        return result
    kind = kinds.pop()
    values = parse_body(body, form_fields(FORMS[kind]))

    existing = None
    if kind == "update":
        slug = values.get("slug", "")
        if not SLUG_RE.match(slug):
            invalid([f"slug: {slug!r} is not a dataset slug (lower case "
                     "letters, numbers and dashes)"], kind)
            return result
        existing = read_record(slug)
        if existing is None:
            invalid([f"slug: no dataset has the slug {slug!r}. Check the "
                     "last part of the dataset's page address."], kind)
            return result
        change, errors = build_update(values, existing, today)
    else:
        change, errors = build_add(values, today)
        slug = change["slug"]
        if SLUG_RE.match(slug) and read_record(slug) is not None:
            errors.append(f"slug: a dataset with the slug {slug!r} already "
                          "exists. Use the Update a dataset form, or pick "
                          "another slug.")
    if errors:
        invalid(errors, kind, slug)
        return result

    (out / "change.json").write_text(json.dumps(change, ensure_ascii=False))
    verb = "Update" if kind == "update" else "Add"
    args = ["upsert", "datasets", str(out / "change.json"),
            "--author-name", BOT_NAME, "--author-email", BOT_EMAIL,
            "--message", f"{'chore' if kind == 'update' else 'feat'}"
                         f"(datasets): {verb.lower()} {slug}\n\n"
                         f"Requested in issue #{number}."]
    if kind == "update":
        args.append("--patch")
    applied = gitsheets(*args)
    if applied.returncode == 22:
        invalid(validation_issues(applied.stderr) or [applied.stderr.strip()],
                kind, slug)
        return result
    if applied.returncode != 0:
        raise RuntimeError(f"gitsheets upsert failed "
                           f"({applied.returncode}): {applied.stderr}")

    record = read_record(slug)
    user_agent = (f"opendataphilly-jkan dataset link check "
                  f"(+https://github.com/{repository})")
    results = check_urls([record], user_agent)
    changes = describe_changes(kind, change, existing)
    (out / "comment.md").write_text(ok_comment(kind, slug, changes, results))
    (out / "pr-body.md").write_text(
        f"{verb} dataset `{slug}`, as requested in #{number}.\n\n"
        f"{changes}\n\n"
        f"Made by the dataset-issue workflow from the issue form. The "
        f"issue has the link check results. Edit the issue to change this "
        f"pull request.\n\nCloses #{number}\n")
    result.update(status="ok", kind=kind, slug=slug,
                  pr_title=f"{verb} dataset: {slug} (#{number})",
                  pr_body_file=str(out / "pr-body.md"))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)

    result = run(args.out, os.environ["GITHUB_EVENT_PATH"],
                 datetime.datetime.now(datetime.UTC).date().isoformat(),
                 os.environ.get("GITHUB_REPOSITORY", ""))
    (args.out / "result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main())

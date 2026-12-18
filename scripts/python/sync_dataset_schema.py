# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Keep the dataset schema's license and area lists in step with the site.

    uv run scripts/python/sync_dataset_schema.py          # rewrite the schema
    uv run scripts/python/sync_dataset_schema.py --check  # CI: exit 1 if stale

Copies the allowed values for license and area_of_interest into
_data/schemas/dataset.schema.json from _data/licenses.yml and
_data/spatial_coverage.yml (items[].name). Organizations and categories are
gitsheets sheets of their own, and datasets reference them, so they need no
list here. The resource `format` list has no source file: edit it in the
JSON by hand. .gitsheets/datasets.toml points at the JSON file with a $ref.
"""
import json
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "_data/schemas/dataset.schema.json"


def items(path):
    return [item["name"] for item in yaml.safe_load(path.read_text())["items"]]


schema = json.loads(SCHEMA.read_text())
props = schema["properties"]
props["license"]["enum"] = items(ROOT / "_data/licenses.yml")
props["area_of_interest"]["enum"] = items(ROOT / "_data/spatial_coverage.yml")
text = json.dumps(schema, indent=2, ensure_ascii=False) + "\n"

if "--check" not in sys.argv:
    SCHEMA.write_text(text)
elif SCHEMA.read_text() != text:
    sys.exit(f"{SCHEMA.relative_to(ROOT)} is out of date: run "
             "`uv run scripts/python/sync_dataset_schema.py` and commit")

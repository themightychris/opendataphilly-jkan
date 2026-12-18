# Adding and editing content

## How content is organized

Editable JKAN content comprises datasets and organizations, and these live in the following directories:
- `_datasets`
- `_organizations`

## Adding content

Datasets, organizations and categories are [gitsheets](https://www.npmjs.com/package/gitsheets) records: each is a markdown file whose fields sit between `+++` lines, written in TOML, with its description as the text below. To add one, create a file in its folder following the template. See [Adding and editing datasets](datasets.md) for the dataset template and the checks every record goes through.

### Organization template

```
+++
logo = "Optionally, a path or url for a logo image (e.g. img/organizations/somelogo.jpg)"
schema = "default"
slug = "organization-name"
title = "Organization name"
+++

Put the organization's description here.
```

`slug` must match the file name (`_organizations/organization-name.md`). Datasets name the organization by its `title`.

## Editing content

Editing is similarly just a matter of editing an existing markdown file.

### Renaming a dataset file

A dataset's file name is its web address: `_datasets/some-dataset.md` is published at `/datasets/some-dataset/`. File names are lowercase words joined by hyphens.

Renaming a file changes its address, so links to the old address would break. To keep them working, list the old address under `redirect_from` in the renamed file's front matter, and change its `slug` to the new file name. The site then builds a small page at the old address that forwards visitors to the new one. For example, if `_datasets/boost_business.md` were renamed to `_datasets/boost-business.md`, the renamed file would include:

```toml
redirect_from = ["/datasets/boost_business/"]
```

`_datasets/boost_business.md` is currently the one dataset file whose name does not follow the convention. Its rename is left for a separate pull request.

## Test before posting a PR

Please test your changes locally before submitting a pull request. See the instructions for [running locally](running-locally.md), and make sure that any datasets or organizations that you create or edit look how you expect!

Routes to check:
- http://localhost:4000/organizations/new-or-edited-organization
- http://localhost:4000/datasets/new-or-edited-dataset

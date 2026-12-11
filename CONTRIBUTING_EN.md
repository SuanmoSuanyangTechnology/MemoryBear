# Contributing to MemoryBear (English Guide)

[中文](CONTRIBUTING.md) | English

Thank you for your interest in MemoryBear! We welcome contributions of every kind: bug reports, feature ideas, documentation and code.

This guide walks you through your first pull request (PR) step by step. If you have contributed to open source before, you can jump straight to [Commit format](#commit-format) and [Development setup](#development-setup).

## Reporting issues

- Use [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues) to report bugs or suggest features.
- Before opening a new issue, please search to see whether the same issue already exists.

## Your first pull request

### 1. Pick an issue

- Looking for a place to start? Browse issues labelled [good first issue](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues?q=is%3Aissue%20state%3Aopen%20label%3A%22good%20first%20issue%22).
- Leave a short comment on the issue (for example, "I'd like to work on this!") so maintainers know you are on it. This avoids two people working on the same thing.

### 2. Fork the repository

Click **Fork** at the top right of the [MemoryBear repository](https://github.com/SuanmoSuanyangTechnology/MemoryBear). This creates your own copy under your GitHub account.

### 3. Clone your fork and get the latest `develop`

Replace `<your-username>` with your GitHub username:

```bash
git clone https://github.com/<your-username>/MemoryBear.git
cd MemoryBear
git remote add upstream https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
git fetch upstream develop
```

`upstream` is a second remote that points to the original repository, so you can always get its latest `develop` branch, even if your fork only copied `main`.

> **Important:** the default branch of this repository is `main`, but all pull requests are merged into `develop`. Always start your work from `develop`.

### 4. Create a feature branch from `develop`

```bash
git checkout -b feature/your-feature-name upstream/develop
```

Use a short, descriptive name, for example `feature/english-contributing-guide`.

### 5. Make your changes and commit

Commit messages follow the [Conventional Commits](https://www.conventionalcommits.org/) format (see [Commit format](#commit-format) below). Check what you changed, add only the files you meant to change, then commit. For example:

```bash
git status
git add README.md
git commit -m "docs(readme): fix broken link in Quick Start"
```

Avoid `git add .`: it also adds any other files in the folder that are not in `.gitignore`, such as notes, screenshots or local config files you did not mean to share.

### 6. Push your branch to your fork

```bash
git push origin feature/your-feature-name
```

### 7. Open a pull request into `develop`

1. Open your fork on GitHub and click **Compare & pull request**.
2. Set the **base repository** to `SuanmoSuanyangTechnology/MemoryBear` and the **base** branch to **`develop`**. GitHub selects `main` by default, so please change it.
3. Describe what you changed and why. If your PR resolves an issue, mention it in the description, for example `Closes #123`.

### 8. Respond to review

A maintainer will review your PR and may ask for changes. Make the changes on the same branch, then commit and push again; your PR updates automatically.

For a real example of a merged documentation PR, see [#2852](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pull/2852).

## Commit format

```
<type>(<scope>): <description>

[optional body]
```

**Types:**

| Type | Meaning |
|------|---------|
| `feat` | A new feature |
| `fix` | A bug fix |
| `docs` | Documentation changes |
| `style` | Code formatting (no change in logic) |
| `refactor` | Code restructuring (neither a feature nor a fix) |
| `perf` | Performance improvement |
| `test` | Adding or updating tests |
| `chore` | Build or tooling changes |

**Examples:**

```
feat(extraction): add ALIAS_OF relationship for entity deduplication
fix(search): correct hybrid search ranking when activation values are missing
docs(readme): update architecture diagram with generated images
```

## Development setup

Run each block from the repository root.

Backend:

```bash
cd api
pip install uv
uv sync
source .venv/bin/activate
pytest  # run the tests
```

Frontend:

```bash
cd web
npm install
npm run lint  # lint the code
npm run dev   # start the dev server
```

On Windows (PowerShell), activate the virtual environment with `.venv\Scripts\Activate.ps1` instead of `source .venv/bin/activate`.

## Code style

- Python: follow PEP 8, with lines no longer than 120 characters. Many services and packages set a stricter limit (100) in their own `pyproject.toml`; when they do, follow that.
- TypeScript: code must pass ESLint.
- Make sure the tests pass before you commit.

## Getting help

- Questions or ideas: [GitHub Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions)
- Stuck on an issue you are working on: ask in a comment on that issue.
- Bugs and feature requests: [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues)

## Code of conduct

Please be kind and respectful. We are committed to providing an open and inclusive community for everyone.

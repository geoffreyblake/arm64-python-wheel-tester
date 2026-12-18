# Test Results Extraction Script

This script extracts test results from the index.html file in a repository
for a range of commits and saves one results file per commit, in the format
that `test-packages.py` writes and `generate-report.py` reads.

## Purpose

Instead of downloading GitHub artifacts to get previous test results, this script
allows you to extract the test results directly from multiple commits in a repository,
which contains the rendered website with all the test results.

It was used once, to fill `results/` on the `gh-pages` branch from the reports
deployed before the results files were kept there.

## Requirements

- Python 3.7+
- BeautifulSoup4
- tqdm (for progress bar)
- Git (with access to the repository)

Install dependencies:

```bash
pip install -r requirements.txt
```

## Usage

Run the script from the `extract-tool` directory:

```bash
python extract_results.py [OPTIONS]
```

### Command-line Arguments

- `--repo PATH`: Path to the repository (default: arm64-python-wheel-tester-pages)
- `--commits N`: Number of commits to process if commit-range is not specified (default: 10)
- `--commit-range RANGE`: Git commit range (e.g., "abcdef..gh-pages")
- `--output-dir DIR`: Directory for the results files (default: results)
- `--processes N`: Number of processes to use for parallel processing (default: number of CPU cores)
- `--push-to-gh-pages REPO_PATH`: Check out `gh-pages` in REPO_PATH and commit the results files into its `results/`

### Examples

Process the last 5 commits:

```bash
python extract_results.py --commits 5
```

Process a specific commit range:

```bash
python extract_results.py --commit-range "abcdef..gh-pages"
```

Process commits from a different repository:

```bash
python extract_results.py --repo /path/to/repo --commit-range "HEAD~5..HEAD"
```

Use 4 processes for parallel processing:

```bash
python extract_results.py --processes 4
```

## How It Works

The script will:
1. Get a list of commits in the repository based on the specified range or number
2. Process commits in parallel using multiple processes:
   - Extract the index.html content at each commit via `git show`
   - Parse the HTML to extract test results
   - Add the results to the output structure, keyed by the commit datetime
3. Display a progress bar to track the processing
4. Write `results-YYYY-MM-DD_HH-MM-SS.json.gz` for each commit, named after the commit time,
   in the nightly run's format

## Limitations

- `runtime` and `output` fields are always default values (0.0 and "") since they
  are not present in the HTML.
- `binary-wheel` is always `false` — the HTML does not contain a distinct badge for
  this field.
- `latest-version` is `null` when a cell shows no installed version, since the
  report shows the latest version only next to it. Reports before Aug 14 2024
  show no versions.
- A test with an empty cell did not run for that wheel, so it has no entry, and a
  wheel with no results in a report is left out.
- It reads the reports deployed from 2023-09-11 on. Older ones have no
  `python-wheel-report` table id, and the script reports them as errors.

## JSON Structure

Each results file follows this structure:

```json
{
  "package_name": {
    "test_name": {
      "test-passed": true|false,
      "build-required": true|false,
      "binary-wheel": false,
      "slow-install": true|false,
      "latest-version": "version_string",
      "installed-version": "version_string",
      "timeout": true|false,
      "runtime": 0.0,
      "output": ""
    }
  }
}
```

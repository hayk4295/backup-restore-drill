# Backup and Restore Drill

A dependency-free Python CLI to back up **selected local files**, verify every byte against a SHA-256 manifest, and restore into a new directory. This is a working file-level backup utility, not a fixture simulation.

## Run a safe drill

Requires Python 3.10+. Run from the repo folder, under an empty working directory you control for the demo data.

```text
python -c "from pathlib import Path; p=Path('drill-source'); p.mkdir(); (p/'report.txt').write_text('Quarterly report')"
python backup_drill.py create --source drill-source --archive drill.zip report.txt
python backup_drill.py verify drill.zip
python backup_drill.py restore drill.zip drill-restored
python -c "from pathlib import Path; assert Path('drill-source/report.txt').read_bytes() == Path('drill-restored/report.txt').read_bytes()"
```

The commands print JSON. An error prints to stderr and returns a nonzero exit code. Pass multiple paths individually after the archive argument. Use slash-separated paths relative to the source and quote names that contain spaces.

## What it checks

- Restore always requires a new target directory. It never overwrites an existing archive or restore directory.
- The manifest lists selected paths, byte lengths, and SHA-256 digests. Verification detects missing, unexpected, or changed file contents. It is an integrity check, not a signature authenticating who made the archive.
- Unsafe names, traversal, conflicting paths, archived links, and source symlinks are rejected. A restore error removes the partial tree the utility just created.
- Limits: 1,000 files, 1 GiB total uncompressed bytes, 1 MiB manifest; no encryption, directory snapshots, or permissions preservation. Use a trusted workspace and keep source/output trees unchanged while operating. This is not a crash-consistent or unattended production backup system.

## Test

```text
python -m unittest discover -v
```

The tests create and restore temporary real files, confirm CLI results, try a same-size data corruption, and check overwrite and path safety. The GitHub Actions workflow runs the tests on Linux and Windows.

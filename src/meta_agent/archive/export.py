# 创建日期：2026-12-14
# 文件功能：按授权清单迁出与校验离线档案。
"""Controlled offline M2 export. No server route, automatic purge or .env loading."""

import argparse
import asyncio
import json
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from meta_agent.archive.store import ArchiveConflict, ArchiveGap, PostgresArchiveStore, archive_pool


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)
    run_id: str
    tenant_id: str
    space_id: str | None  # Explicit null matches only a run with no space.
    owner_key: str
    thread_id: str


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)
    batch_id: str
    operator: str
    purpose: str
    cutoff: AwareDatetime
    allow_full: StrictBool = False
    runs: list[Selection] = Field(min_length=1)


def _json(data):
    return json.dumps(
        data,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        default=lambda dt: dt.isoformat(),
    ).encode()


def _check(row, spec, cutoff, ttl_seconds):
    if not row or any(row.get(k) != v for k, v in spec.model_dump().items()):
        raise PermissionError("run outside authorized scope")
    if (
        row["archive_state"] not in ("complete", "incomplete")
        or not row.get("sealed_at")
        or row["sealed_at"] > cutoff
        or not row.get("transport_state")
        or (row["transport_closed_at"] and row["transport_closed_at"] > cutoff)
        or (row["completed_at"] or row["created_at"]) + timedelta(seconds=ttl_seconds) > cutoff
    ):
        raise ArchiveGap("not eligible at cutoff")


def _delivery_heads(events, cutoff, run_id):
    heads = {}
    for item in events:
        if item["run_id"] != run_id:
            raise ArchiveConflict("delivery scope")
        key = item["action_id"]
        if item["recorded_at"] > cutoff or item["source_seq"] != heads.get(key, 0) + 1:
            raise ArchiveGap("delivery changed or out of order")
        heads[key] = item["source_seq"]
    return heads


def _digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def _publish(tmp, dest):
    # Same-volume hard link: no partial file or overwrite, even with a concurrent export.
    digest = _digest(tmp)
    try:
        dest.hardlink_to(tmp)
    except FileExistsError:
        if dest.is_symlink() or _digest(dest) != digest:
            raise ArchiveConflict("existing file differs") from None
    return digest


def _name(run_id):
    return sha256(run_id.encode()).hexdigest() + ".zip"


def _entry(name):
    # Fix ZIP timestamps so restarting a batch produces byte-identical files.
    entry = ZipInfo(name)
    entry.compress_type = ZIP_DEFLATED
    return entry


def _check_directory(output, run_ids):
    expected = {_name(run_id) for run_id in run_ids} | {"batch.json"}
    if output.is_symlink() or any(
        p.is_symlink() or not p.is_file() or p.name not in expected for p in output.iterdir()
    ):
        raise ArchiveConflict("unexpected files in batch directory")


async def export_runs(store, manifest: Manifest, output: Path, *, full=False, ttl_seconds=1800):
    """The caller supplies an approved, exact selection and a controlled encrypted directory."""
    if full and not manifest.allow_full:
        raise PermissionError("full export not authorized")
    if ttl_seconds < 60 or manifest.cutoff > datetime.now(UTC):
        raise ValueError("invalid cutoff or online retry window")
    if len({spec.run_id for spec in manifest.runs}) != len(manifest.runs):
        raise ValueError("duplicate run")
    # Check every binding before writing the first artifact.
    states = set()
    for spec in manifest.runs:
        row = await store.get(spec.run_id)
        _check(row, spec, manifest.cutoff, ttl_seconds)
        states.add(row["archive_state"])
    if len(states) != 1:
        raise ArchiveGap("incomplete runs require a separate batch")

    output.mkdir(exist_ok=True, mode=0o700)
    _check_directory(output, (r.run_id for r in manifest.runs))
    signature = sha256(_json(manifest.model_dump())).hexdigest()
    recorded = datetime.now(UTC).isoformat()
    if (output / "batch.json").exists():
        previous = json.loads((output / "batch.json").read_bytes())
        if previous["manifest_sha256"] != signature or previous["full"] != full:
            raise ArchiveConflict("batch already used")
        recorded = previous["exported_at"]
    receipt = dict(
        version=1,
        exported_at=recorded,
        manifest_sha256=signature,
        batch_id=manifest.batch_id,
        operator=manifest.operator,
        purpose=manifest.purpose,
        cutoff=manifest.cutoff,
        full=full,
        runs=[],
    )
    with TemporaryDirectory(dir=output) as work:
        tmp = Path(work)
        for spec in manifest.runs:
            key = spec.run_id
            row = await store.get(key)
            _check(row, spec, manifest.cutoff, ttl_seconds)
            events = await store.deliveries(key)
            heads = _delivery_heads(events, manifest.cutoff, key)
            name = _name(key)
            with ZipFile(tmp / name, "x") as package:
                package.writestr(_entry("summary.json"), _json(row))
                package.writestr(_entry("delivery.json"), _json(events))
                if full:
                    with package.open(_entry("trace.jsonl"), "w", force_zip64=True) as target:
                        async for raw in store.parts(key):
                            target.write(raw)
            if row != await store.get(key) or events != await store.deliveries(key):
                raise ArchiveGap("run changed during export")
            checksum = _publish(tmp / name, output / name)
            receipt["runs"].append(
                dict(
                    run_id=key,
                    sha256=checksum,
                    archive_state=row["archive_state"],
                    missing_reason=row["missing_reason"],
                    last_seq=row["last_seq"],
                    delivery_count=len(events),
                    action_highwater=heads,
                    content_hash=row["content_hash"],
                    part_count=row["part_count"],
                    raw_bytes=row["raw_bytes"],
                    stored_bytes=row["stored_bytes"],
                )
            )
        (tmp / "batch.json").write_bytes(_json(receipt))
        return _publish(tmp / "batch.json", output / "batch.json")


def _verify_body(package, row):
    n = size = 0
    digest = sha256()
    with package.open("trace.jsonl") as body:
        chunks = body if row["trace_complete"] else iter(lambda: body.read(1024 * 1024), b"")
        for line in chunks:
            digest.update(line)
            size += len(line)
            # A crash can leave an incomplete archive ending inside a UTF-8 character.
            if row["trace_complete"]:
                n += 1
                e = json.loads(line)
                if (
                    e["run_id"] != row["run_id"]
                    or e["v"] != row["schema_version"]
                    or e["seq"] != n
                    or not line.endswith(b"\n")
                ):
                    raise ArchiveGap("run or sequence mismatch")
    if size != row["raw_bytes"] or (
        (row["trace_complete"] or row["content_hash"]) and digest.hexdigest() != row["content_hash"]
    ):
        raise ArchiveConflict("body integrity")
    if row["trace_complete"] and n != row["last_seq"]:
        raise ArchiveGap("event count mismatch")


def read_receipt(output: Path, checksum: str):
    """Only use the approved receipt, including when re-opening a run for review."""
    data = (output / "batch.json").read_bytes()
    if sha256(data).hexdigest() != checksum:
        raise ArchiveConflict("invalid receipt")
    receipt = json.loads(data)
    _check_directory(output, (r["run_id"] for r in receipt["runs"]))
    return receipt


@contextmanager
def verified_package(output: Path, run):
    """Use the same file handle for integrity verification and decoding."""
    with (output / _name(run["run_id"])).open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != run["sha256"]:
            raise ArchiveConflict("package changed")
        stream.seek(0)
        with ZipFile(stream) as package:
            yield package


def verify(output: Path, checksum: str):
    """Verify against the separately retained receipt digest, entirely offline."""
    receipt = read_receipt(output, checksum)
    for run in receipt["runs"]:
        with verified_package(output, run) as package:
            row = json.loads(package.read("summary.json"))
            events = json.loads(package.read("delivery.json"))
            for k in (
                "run_id",
                "archive_state",
                "missing_reason",
                "last_seq",
                "content_hash",
                "part_count",
                "raw_bytes",
                "stored_bytes",
            ):
                if run[k] != row[k]:
                    raise ArchiveConflict("manifest mismatch")
            for item in events:
                item["recorded_at"] = datetime.fromisoformat(item["recorded_at"])
            heads = _delivery_heads(
                events, datetime.fromisoformat(receipt["cutoff"]), row["run_id"]
            )
            if run["delivery_count"] != len(events) or run["action_highwater"] != heads:
                raise ArchiveGap("delivery count mismatch")
            if receipt["full"]:
                _verify_body(package, row)
            elif "trace.jsonl" in package.namelist():
                raise ArchiveConflict("unexpected trace")
    return len(receipt["runs"])


async def _create(args):
    manifest = Manifest.model_validate_json(args.manifest.read_bytes())
    dsn = os.environ[args.dsn_env].strip()
    if not dsn:
        raise ValueError("missing archive read DSN")
    async with archive_pool(dsn, read_only=True) as pool:
        return await export_runs(
            PostgresArchiveStore(pool),
            manifest,
            args.output,
            full=args.full,
            ttl_seconds=int(os.environ.get("META_AGENT__RUN_TTL_SECONDS", "1800")),
        )


def main():
    cmd = argparse.ArgumentParser(description=__doc__)
    sub = cmd.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("--manifest", type=Path, required=True)
    create.add_argument("--dsn-env", required=True, help="name of process environment variable")
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--full", action="store_true")
    check = sub.add_parser("verify")
    check.add_argument("--output", type=Path, required=True)
    check.add_argument("--sha256", required=True)
    args = cmd.parse_args()
    try:
        if args.action == "verify":
            print("verified_runs", verify(args.output, args.sha256))
        else:
            loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
            print("batch_sha256", asyncio.run(_create(args), loop_factory=loop))
    except Exception as exc:
        # Do not echo input contents, identifiers or DSN details to console logs.
        cmd.exit(1, f"archive export failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()

"""Run the online checkpoint and restore matrix against an isolated AKernel API."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, TextIO

from .cohort import cohort, parent_indices

HERE = Path(__file__).parent
MATRIX = HERE / "matrix.v1.json"
ORACLE = HERE / "probe5.sha256"
GOLD = [line.split() for line in ORACLE.read_text().splitlines()]


class IntegrityError(Exception):
    """The application answered, but its captured state did not match."""


def private_edit(parent: int, position: int) -> tuple[int, list[str]]:
    """XOR the parent's RAM patch, replace its file patch. No sampled hashes."""
    before = parent + 10
    choices = [v for v in range(10, 110) if 10 <= (v ^ before) < 110]
    command = choices[position]
    return command, [GOLD[(before ^ command) - 6][0], GOLD[command - 6][1]]


def query(sb: Any, command: int, expected: list[str], marker: str | None) -> str:
    result = sb.commands.run(
        "set -e; cd /tmp/akcr; rm -f res; "
        f"echo {command:d} >ask.tmp; mv ask.tmp ask; "
        "while [ ! -f res ]; do sleep 0.02; done; cat res",
        timeout=180,
    )
    words = result.stdout.split()
    if (
        result.exit_code
        or not words
        or not re.fullmatch("[0-9a-f]{16}", words[0])
        or (marker is not None and marker != words[0])
        or words[1:] != expected
    ):
        raise IntegrityError("unexpected probe response")
    return words[0]


class Run:
    """Track only resources created by this run. Never list or purge a namespace."""

    def __init__(self, sdk: Any, args: argparse.Namespace, out: TextIO):
        self.sdk, self.args, self.out = sdk, args, out
        self.live: dict[str, Any] = {}
        self.saved: dict[str, str] = {}
        self.uncertain: set[str] = set()
        self.pending: set[str] = set()
        self.tag = "cr" + secrets.token_hex(6)
        self.probe = args.probe.read_bytes()

    def record(self, **event):
        print(json.dumps(event), file=self.out, flush=True)

    def batch(self, name, count, operation, *, setup=False):
        result = cohort(
            name, count, operation, prepare_workers=min(count, 12) if setup else None
        )
        self.record(**result)
        print(name, result["summary"], flush=True)
        if result["ok"] != count:
            raise RuntimeError(f"{name} incomplete, check the run log")
        return result["rows"]

    def start(self, i):
        sb = self.sdk(
            runtime="runsc",
            cpu=250,
            memory=420,
            node_id=self.args.source,
            init_timeout=120,
            idle_timeout=1800,
            name=f"{self.tag}-p{i}",
        )
        self.live[sb.id] = sb
        if sb.commands.run("mkdir -m700 /tmp/akcr").exit_code:
            raise RuntimeError("no private workspace")
        sb.files.write("/tmp/akcr/probe", self.probe)
        sb.commands.run(
            "cd /tmp/akcr && chmod 700 probe && exec ./probe",
            background=True,
            timeout=1800,
        )
        return dict(instance=sb.id, marker=query(sb, 0, GOLD[0], None))

    def save(self, gen, instances):
        def one(i):
            identity = instances[i]["instance"]
            name = f"{self.tag}-{gen.lower()}-{i}"
            self.pending.add(name)
            snap = self.live[identity].create_snapshot(name=name, timeout=300)
            self.saved[name] = snap.snapshot_id
            self.pending.remove(name)
            return dict(
                instance=identity,
                snapshot=snap.snapshot_id,
                marker=instances[i]["marker"],
            )

        rows = self.batch(gen, len(instances), one)
        if len(set(self.saved.values())) != len(self.saved):
            raise IntegrityError("duplicate snapshot")
        return rows

    def restore(self, stage, sources, count, expected):
        owners = parent_indices(len(sources), count)

        def one(i):
            parent = sources[owners[i]]
            sb = self.sdk.from_snapshot(
                parent["snapshot"],
                node_id=self.args.target,
                name=f"{self.tag}-{stage.lower()}-{i}",
                init_timeout=120,
                idle_timeout=1800,
            )
            returned = time.monotonic()
            self.live[sb.id] = sb
            marker = query(sb, 5, GOLD[3], parent["marker"])
            return dict(
                instance=sb.id,
                snapshot=parent["snapshot"],
                parent=owners[i],
                marker=marker,
                returned=returned,
            )

        children = self.batch(stage, count, one)
        if len({row["instance"] for row in children}) != count:
            raise IntegrityError("duplicate child")
        self.edit(stage + "-full", children, [(0, expected[j]) for j in owners])
        return children

    def edit(self, name, rows, edits):
        def one(i):
            row = rows[i]
            cmd, expect = edits[i]
            query(self.live[row["instance"]], cmd, expect, row["marker"])
            return dict(instance=row["instance"], command=cmd)

        self.batch(name, len(rows), one)

    def stop(self):
        ids = [i for i in self.live if i not in self.uncertain]

        def one(i):
            self.uncertain.add(ids[i])
            self.live[ids[i]].kill()
            del self.live[ids[i]]
            self.uncertain.remove(ids[i])
            return dict(instance=ids[i])

        if ids:
            self.batch("stop", len(ids), one, setup=True)

    def drop(self, keep=()):
        retained = {row["snapshot"] for row in keep}
        names = [
            k
            for k, v in self.saved.items()
            if v not in retained and v not in self.uncertain
        ]

        def one(i):
            sid = self.saved[names[i]]
            self.uncertain.add(sid)
            self.sdk.delete_snapshot(sid)
            del self.saved[names[i]]
            self.uncertain.remove(sid)
            return dict(snapshot=sid)

        if names:
            self.batch("delete", len(names), one, setup=True)

    def scenario(self):
        shape, n = self.args.shape, self.args.concurrency
        count = {"fork_one": 1, "fork_many": 10}.get(shape, n)
        rows = self.batch("seed", count, self.start, setup=True)
        if len({row["marker"] for row in rows}) != count:
            raise IntegrityError("duplicate source marker")
        roots = self.save("G0", rows)
        if shape == "fork_one":
            self.stop()
            rows = self.restore("fork", roots, n, [GOLD[0]])

        for g in (1, 2):
            self.edit(f"edit{g}", rows, [(g, GOLD[g])] * len(rows))
            images = self.save(f"G{g}", rows)
        if shape == "restore" and self.args.generation == 2:
            self.stop()
            rows = self.restore("restore2", images, n, [GOLD[2]] * n)

        changes = [(10 + i, GOLD[4 + i]) for i in range(len(rows))]
        self.edit("private", rows, changes)
        latest = self.save("G3", rows)
        self.stop()
        expected = [value for _, value in changes]
        if shape == "fork_one":
            self.restore("check-parent", roots, 1, [GOLD[0]])
            self.stop()
        if shape == "fork_many" or (shape == "restore" and self.args.generation == 3):
            parents = latest
            rows = self.restore("branch", parents, n, expected)
            edits = [
                private_edit(p, i % (n // count))
                for i, p in enumerate(parent_indices(count, n))
            ]
            self.edit("private4", rows, edits)
            latest = self.save("G4", rows)
            self.stop()
            self.restore("check-parents", parents, count, expected)
            self.stop()
            expected = [value for _, value in edits]

        self.drop(keep=latest)
        self.restore("independent", latest, n, expected)

    def execute(self):
        self.record(
            stage="start",
            tag=self.tag,
            interface="akernel_sdk+exec",
            shape=self.args.shape,
            concurrency=self.args.concurrency,
            generation=self.args.generation,
            source=self.args.source,
            target=self.args.target,
            probe=hashlib.sha256(self.probe).hexdigest(),
            oracle=hashlib.sha256(ORACLE.read_bytes()).hexdigest(),
            matrix=hashlib.sha256(MATRIX.read_bytes()).hexdigest(),
        )
        try:
            self.scenario()
        finally:
            try:
                # Keep the sources and all known inputs for reconciliation
                # if a capture might still be running on the server.
                if not self.pending:
                    self.stop()
                    if not self.live:
                        self.drop()
            finally:
                self.record(
                    stage="cleanup",
                    remaining=list(self.live),
                    saved=self.saved,
                    pending=sorted(self.pending),
                    uncertain=sorted(self.uncertain),
                )
        self.record(stage="complete")


def main():
    from akernel_sdk import Sandbox

    parser = argparse.ArgumentParser(description=__doc__)
    shapes = [s["name"] for s in json.loads(MATRIX.read_bytes())["shapes"]]
    parser.add_argument("--shape", choices=shapes, required=True)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--generation", type=int, choices=(2, 3), default=3)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 100:
        parser.error("probe5 supports 1..100 children")
    if args.shape == "fork_many" and args.concurrency % 10:
        parser.error("fork_many requires a multiple of 10")
    os.umask(0o077)
    with args.output.open("x") as out:
        Run(Sandbox, args, out).execute()


if __name__ == "__main__":
    main()

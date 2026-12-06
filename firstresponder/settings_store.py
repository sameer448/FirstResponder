"""Read and write firstresponder.yaml and the workflow files for the web UI.

firstresponder.yaml stays the source of truth (you can still edit it by
hand or keep it in git). Edits from the web UI keep the file's comments,
are validated in full before anything is written, are applied to the
running bot at once, and are recorded as revisions (who, when, full text)
so any earlier version can be restored."""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from .config import ConfigError, parse_config

CONFIG_TARGET = "config"
WORKFLOW_FILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}\.ya?ml$")
MAX_FILE = 256 * 1024


def _rt() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def flow(mapping: dict) -> CommentedMap:
    """A mapping written on one line: {slug: sev1, name: SEV1 - Critical}."""
    out = CommentedMap(mapping)
    out.fa.set_flow_style()
    return out


def flow_list(items) -> CommentedSeq:
    out = CommentedSeq(items)
    out.fa.set_flow_style()
    return out


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        try:
            os.replace(tmp, path)
        except OSError:  # e.g. a single file bind-mounted into a container: write in place
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class SettingsStore:
    def __init__(self, runtime, clock: Callable[[], datetime] | None = None):
        self.runtime = runtime
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self.runtime.config_path

    @property
    def repo(self):
        return self.runtime.repo

    # ---- the config file -----------------------------------------------------------

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8-sig") if self.path.is_file() else ""

    def document(self):
        doc = _rt().load(self.text())
        return doc if doc is not None else CommentedMap()

    @staticmethod
    def dump(doc) -> str:
        buf = io.StringIO()
        _rt().dump(doc, buf)
        return buf.getvalue()

    def _baseline(self, target: str, current: str) -> None:
        """Record the file as it was before the first web edit, so it can be restored."""
        if current and not self.repo.revisions(target, limit=1):
            self.repo.add_revision(target=target, actor="(file)", summary="Before the first edit from the web UI",
                                   content=current, at=self.clock())

    def writable(self) -> None:
        """Refuse every change from the web console when settings are managed in git."""
        managed = self.runtime.config.managed_by
        if managed.git:
            raise ConfigError(managed.message)

    def save_text(self, text: str, actor: str, summary: str) -> list[str]:
        """Validate, write, apply and record a whole new config file."""
        self.writable()
        if len(text.encode()) > MAX_FILE:
            raise ConfigError("The settings file is too large.")
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(f"Not valid YAML: {exc}") from None
        config = parse_config(data)
        with self._lock:
            self.runtime.check(config)
            current = self.text()
            if text == current:
                return ["Nothing changed."]
            self._baseline(CONFIG_TARGET, current)
            _write_atomic(self.path, text)
            notes = self.runtime.apply_config(config)
            self.repo.add_revision(target=CONFIG_TARGET, actor=actor, summary=summary, content=text, at=self.clock())
        return notes

    def edit(self, change: Callable, actor: str, summary: str) -> list[str]:
        """change(doc) edits the round-trip document in place; comments elsewhere are kept."""
        with self._lock:
            doc = self.document()
            change(doc)
            return self.save_text(self.dump(doc), actor, summary)

    # ---- workflow files -------------------------------------------------------------

    def workflows_dir(self) -> Path:
        return self.runtime.workflows_dir()

    def workflow_files(self) -> list[str]:
        d = self.workflows_dir()
        if not d.is_dir():
            return []
        return sorted(p.name for p in list(d.glob("*.yaml")) + list(d.glob("*.yml")))

    def _workflow_path(self, name: str) -> Path:
        if not WORKFLOW_FILE.match(name or ""):
            raise ConfigError("File names are lowercase letters, numbers, - and _, ending in .yaml")
        return self.workflows_dir() / name

    def workflow_text(self, name: str) -> str:
        path = self._workflow_path(name)
        if not path.is_file():
            raise FileNotFoundError(name)
        return path.read_text(encoding="utf-8-sig")

    def _check_workflows(self, name: str, text: str | None) -> int:
        """Validate every workflow as it would be after writing name (None: deleting it)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            for other in self.workflow_files():
                if other != name:
                    shutil.copyfile(self.workflows_dir() / other, tmpdir / other)
            if text is not None:
                (tmpdir / name).write_text(text, encoding="utf-8")
            _, workflows = self.runtime.check(self.runtime.config, tmpdir)
        return len(workflows)

    def save_workflow(self, name: str, text: str, actor: str, summary: str = "") -> int:
        self.writable()
        path = self._workflow_path(name)
        if len(text.encode()) > MAX_FILE:
            raise ConfigError("That workflow file is too large.")
        if not text.strip():
            raise ConfigError("The file is empty.")
        with self._lock:
            count = self._check_workflows(name, text)
            current = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
            target = f"workflows/{name}"
            self._baseline(target, current)
            _write_atomic(path, text)
            self.runtime.reload_workflows()
            self.repo.add_revision(target=target, actor=actor, summary=summary or f"Saved {name}", content=text,
                                   at=self.clock())
        return count

    def delete_workflow(self, name: str, actor: str) -> None:
        self.writable()
        path = self._workflow_path(name)
        with self._lock:
            if not path.is_file():
                raise FileNotFoundError(name)
            self._check_workflows(name, None)
            target = f"workflows/{name}"
            self._baseline(target, path.read_text(encoding="utf-8-sig"))
            path.unlink()
            self.runtime.reload_workflows()
            self.repo.add_revision(target=target, actor=actor, summary=f"Deleted {name}", content="", at=self.clock())

    def set_workflow_enabled(self, name: str, workflow_id: str, enabled: bool, actor: str) -> None:
        """Flip enabled: on one workflow, keeping the rest of the file (and its comments) as is."""
        self.writable()
        text = self.workflow_text(name)
        docs = list(_rt().load_all(text))
        found = False
        for doc in docs:
            for item in (doc if isinstance(doc, list) else [doc]):
                if isinstance(item, dict) and str(item.get("id")) == workflow_id:
                    item["enabled"] = enabled
                    found = True
        if not found:
            raise ConfigError(f"No workflow {workflow_id} in {name}")
        buf = io.StringIO()
        y = _rt()
        if len(docs) == 1:
            y.dump(docs[0], buf)
        else:
            y.dump_all(docs, buf)
        self.save_workflow(name, buf.getvalue(), actor, f"{'Enabled' if enabled else 'Disabled'} {workflow_id}")

    # ---- history ------------------------------------------------------------------------

    def restore(self, revision_id: int, actor: str) -> list[str]:
        rev = self.repo.revision(revision_id)
        if rev is None:
            raise ConfigError("No such revision.")
        summary = f"Restored revision {rev.id} ({rev.at:%Y-%m-%d %H:%M} by {rev.actor})"
        if rev.target == CONFIG_TARGET:
            return self.save_text(rev.content, actor, summary)
        name = rev.target.split("/", 1)[1]
        if not rev.content:
            self.delete_workflow(name, actor)
            return []
        self.save_workflow(name, rev.content, actor, summary)
        return []

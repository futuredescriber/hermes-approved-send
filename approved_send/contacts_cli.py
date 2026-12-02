"""Owner-side CLI for managing ``APPROVED_SEND_CONTACTS_FILE``.

Never exposed as an LLM tool. Run by the owner locally:

    python -m approved_send.contacts_cli add +15550101000 "Alex Rivera"
    python -m approved_send.contacts_cli add alex@example.com "Alex Rivera"
    python -m approved_send.contacts_cli list
    python -m approved_send.contacts_cli remove +15550101000
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Mapping, Optional

from .config import default_home, runtime_env
from .contacts import MAX_FILE_BYTES, normalize_contact_key, sanitize_label
from .store import ensure_private_dir


def default_contacts_path(env: Optional[Mapping[str, str]] = None) -> Path:
    source = runtime_env() if env is None else env
    configured = (source.get("APPROVED_SEND_CONTACTS_FILE") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return default_home(source, use_hermes_home=(env is None)) / "contacts.json"


def load_contacts(path: Path) -> dict[str, str]:
    path = Path(path).expanduser()
    if path.is_symlink():
        raise RuntimeError(f"refusing symlinked contacts file: {path}")
    if not path.exists():
        return {}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"contacts file is not an owned regular file: {path}")
        if info.st_size > MAX_FILE_BYTES:
            raise RuntimeError(f"contacts file exceeds {MAX_FILE_BYTES} bytes: {path}")
        raw = json.loads(os.read(fd, MAX_FILE_BYTES + 1).decode("utf-8"))
    finally:
        os.close(fd)
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        raise ValueError("contacts file must be a JSON object mapping recipients to string labels.")
    return dict(raw)


def save_contacts(path: Path, contacts: Mapping[str, str]) -> None:
    path = Path(path).expanduser()
    ensure_private_dir(path.parent)
    if path.is_symlink():
        raise RuntimeError(f"refusing symlinked contacts file: {path}")
    encoded = (json.dumps(dict(sorted(contacts.items())), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise ValueError(f"contacts file would exceed the {MAX_FILE_BYTES}-byte limit.")
    fd, tmp_name = tempfile.mkstemp(prefix=".contacts.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def add_contact(path: Path, recipient: str, label: str) -> tuple[str, str]:
    key = normalize_contact_key(recipient)
    clean_label = sanitize_label(label)
    if not clean_label:
        raise ValueError("label must contain visible text.")
    contacts = load_contacts(path)
    contacts[key] = clean_label
    save_contacts(path, contacts)
    return key, clean_label


def remove_contact(path: Path, recipient: str) -> tuple[str, bool]:
    key = normalize_contact_key(recipient)
    contacts = load_contacts(path)
    if key not in contacts:
        return key, False
    del contacts[key]
    save_contacts(path, contacts)
    return key, True


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m approved_send.contacts_cli",
                                     description="Manage the owner-owned approved-send contacts JSON file.")
    parser.add_argument("--file", dest="file", default=None,
                        help="Path to contacts JSON (default: APPROVED_SEND_CONTACTS_FILE or <home>/contacts.json).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Add or update a recipient label.")
    p_add.add_argument("recipient", help="E.164 phone number (+15550101000) or email address.")
    p_add.add_argument("label", help="Display label shown on Telegram approval cards.")

    p_rm = sub.add_parser("remove", help="Remove a recipient label.")
    p_rm.add_argument("recipient", help="E.164 phone number or email address.")

    sub.add_parser("list", help="List saved recipient labels.")

    args = parser.parse_args(argv)
    path = Path(args.file).expanduser() if args.file else default_contacts_path()
    try:
        if args.cmd == "add":
            key, label = add_contact(path, args.recipient, args.label)
            print(f"Saved: {key}\t{label}")
            return 0
        if args.cmd == "remove":
            key, removed = remove_contact(path, args.recipient)
            if not removed:
                print(f"Not found: {key}", file=sys.stderr)
                return 1
            print(f"Removed: {key}")
            return 0
        contacts = load_contacts(path)
        for key, label in sorted(contacts.items()):
            print(f"{key}\t{label}")
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

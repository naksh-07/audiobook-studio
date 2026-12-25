from __future__ import annotations

try:
    from audiobook_factory.cli.commands.pipeline import (
        cmd_extract,
        cmd_translate,
        cmd_script,
        cmd_synthesize,
        cmd_master,
        cmd_produce,
        cmd_auto,
    )
except ImportError:
    cmd_extract = cmd_translate = cmd_script = cmd_synthesize = cmd_master = cmd_produce = cmd_auto = None

try:
    from audiobook_factory.cli.commands.audio import cmd_package
except ImportError:
    cmd_package = None

try:
    from audiobook_factory.cli.commands.audit import (
        cmd_audit_book,
        cmd_audit,
        cmd_doctor,
    )
except ImportError:
    cmd_audit_book = cmd_audit = cmd_doctor = None

try:
    from audiobook_factory.cli.commands.keys import cmd_keys
except ImportError:
    cmd_keys = None

__all__ = [
    "cmd_extract",
    "cmd_translate",
    "cmd_script",
    "cmd_synthesize",
    "cmd_master",
    "cmd_produce",
    "cmd_auto",
    "cmd_package",
    "cmd_audit_book",
    "cmd_audit",
    "cmd_doctor",
    "cmd_keys",
]

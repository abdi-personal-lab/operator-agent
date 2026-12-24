"""Strict YAML writer shared by the generators: no anchors, risky scalars quoted, round-trip checked."""
import re

import yaml


class NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


_RISKY = re.compile(r"^([0-9][0-9:._+-]*|yes|no|on|off|y|n|true|false|null|~)$", re.I)


def _str(dumper, s):
    style = "'" if _RISKY.match(s) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", s, style=style)


NoAliasDumper.add_representer(str, _str)


def dump(doc, header=""):
    text = yaml.dump(doc, Dumper=NoAliasDumper, sort_keys=False, allow_unicode=True, width=110)
    assert yaml.safe_load(text) == doc, "YAML round trip changed the document"
    for line in text.splitlines():
        assert "\u2014" not in line, "em dash in output"
    return header + text

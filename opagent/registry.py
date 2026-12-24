"""Registries: owner, products and agents, from YAML, each checked against its JSON Schema on load.

Every version of an entry is kept in the database with a content hash. The current entry is read from there at
the moment it is used, never from a copy held in memory, so an owner's change (a new price) applies from the
moment it is stored. An entry that fails its schema is never stored, so no agent can read it.
"""
import copy
import hashlib
import json
from pathlib import Path

import jsonschema
import yaml


class RegistryError(Exception):
    pass


def content_hash(body: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def bump(version: str) -> str:
    a, b, c = (int(x) for x in version.split("."))
    return f"{a}.{b + 1}.0"


class Registry:
    KINDS = ("owner", "product", "agent")

    def __init__(self, db, root: Path, clock):
        self.db, self.root, self.clock = db, Path(root), clock
        self.schemas = {k: json.loads((self.root / "registry" / "schemas" / f"{k}.schema.json").read_text()) for k in self.KINDS}
        self.rejected: list[dict] = []

    # ------------------------------------------------------------------ loading
    def validate(self, kind: str, body: dict):
        try:
            jsonschema.validate(body, self.schemas[kind])
        except jsonschema.ValidationError as e:
            raise RegistryError(f"{kind} {body.get('id', '?')}: {e.message} at {list(e.absolute_path)}") from None

    def store(self, kind: str, body: dict, source: str, at: str | None = None) -> str:
        """Validate and store one version. The same version with different content is refused, because a
        version that does not change with its content would let a stale copy pass as fresh."""
        self.validate(kind, body)
        h = content_hash(body)
        old = self.db.one("select hash from registry_versions where kind=? and id=? and version=?", kind, body["id"], body["version"])
        if old:
            if old["hash"] != h:
                raise RegistryError(f"{kind} {body['id']} {body['version']}: content changed without a new version")
            return h
        self.db.x("insert into registry_versions (kind, id, version, hash, body, effective_at, source) values (?,?,?,?,?,?,?)",
                  kind, body["id"], body["version"], h, json.dumps(body), at or self.clock.now(), source)
        return h

    def load_files(self, at: str | None = None):
        reg = self.root / "registry"
        files = [("owner", reg / "owner.yaml")] + [("product", p) for p in sorted((reg / "products").glob("*.yaml"))] + \
                [("agent", p) for p in sorted((reg / "agents").glob("*.yaml"))]
        self.rejected = []
        for kind, path in files:
            body = yaml.safe_load(path.read_text())
            try:
                self.store(kind, body, str(path.relative_to(self.root)), at=at or "0000-00-00T00:00:00Z")
            except RegistryError as e:
                self.rejected.append({"file": str(path.relative_to(self.root)), "error": str(e)})
        return self.rejected

    # ------------------------------------------------------------------ reading (always the current version)
    def _current(self, kind: str, id_: str, at: str | None = None) -> dict:
        r = self.db.one("select body, version, hash from registry_versions where kind=? and id=? and effective_at<=? "
                        "order by effective_at desc, rowid desc limit 1", kind, id_, at or self.clock.now())
        if not r:
            raise RegistryError(f"no valid {kind} entry '{id_}'")
        body = json.loads(r["body"])
        body["_hash"] = r["hash"]
        return body

    def owner(self, at=None) -> dict:
        ids = self.db.all("select distinct id from registry_versions where kind='owner'")
        return self._current("owner", ids[0]["id"], at)

    def product(self, product_id: str, at=None) -> dict:
        return self._current("product", product_id, at)

    def products(self, at=None) -> list[dict]:
        ids = [r["id"] for r in self.db.all("select distinct id from registry_versions where kind='product' order by id")]
        return [self.product(i, at) for i in ids]

    def agent(self, agent_id: str, at=None) -> dict:
        """The agent record merged with its base. Base instructions come first and its locked rules cannot be removed."""
        rec = self._current("agent", agent_id, at)
        if rec.get("abstract"):
            raise RegistryError(f"{agent_id} is a base record, not an agent")
        if rec.get("base"):
            base = self._current("agent", rec["base"], at)
            merged = copy.deepcopy(base)
            merged.update({k: v for k, v in rec.items() if k not in ("instructions", "locked_rules")})
            merged["instructions"] = base["instructions"].rstrip() + "\n\n" + rec["instructions"]
            merged["locked_rules"] = sorted(set(base.get("locked_rules", [])) | set(rec.get("locked_rules", [])))
            merged["abstract"] = False
            merged["_base_version"] = base["version"]
            return merged
        return rec

    def agent_ids(self) -> list[str]:
        out = []
        for r in self.db.all("select distinct id from registry_versions where kind='agent' order by id"):
            if not self._current("agent", r["id"]).get("abstract"):
                out.append(r["id"])
        return out

    def versions(self, product_id: str | None = None) -> dict:
        o = self.owner()
        v = {"owner": f"{o['id']}@{o['version']}:{o['_hash']}"}
        if product_id:
            p = self.product(product_id)
            v["product"] = f"{p['id']}@{p['version']}:{p['_hash']}"
        return v

    # ------------------------------------------------------------------ owner edits
    def set_price(self, product_id: str, item: str, amount: int, at: str, source: str) -> dict:
        body = {k: v for k, v in self.product(product_id, at).items() if not k.startswith("_")}
        body = copy.deepcopy(body)
        if item not in body["pricing"]["items"]:
            raise RegistryError(f"{product_id} has no price item {item}")
        body["pricing"]["items"][item]["amount"] = amount
        body["version"] = bump(body["version"])
        self.store("product", body, source, at=at)
        return body

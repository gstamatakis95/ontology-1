"""Team curation: who is working on the ontology, and how they work on it together (routes under /ui/team).

People and roles, ownership and assignment, discussion threads, notifications, a work queue ordered by
uncertainty and impact, data and edit conflicts, version comparison, quality metrics, saved views, schema
change proposals, the glossary and exports.

None of it is a gate. Agent output stays live the moment it lands; everything here helps a group of people
correct it incrementally without stepping on each other. This module owns its tables and never changes the
core ones: every correction still goes through the review module, so locks, rules and the audit log behave
as they do for the core API.
"""
from __future__ import annotations

import copy
import csv
import datetime as dt
import difflib
import hashlib
import io
import json
import math
import re
import secrets
from collections import Counter, defaultdict
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import store as S
from .explore import LIVE_FACT_STATES, Explorer, describe_op
from .extraction import name_key
from .ontology import OpError, apply_op, diff, touched
from .service import Service
from .text import new_id

J = sa.JSON
members = S._t("team_members", S._id(), sa.Column("name", sa.String(200), unique=True), sa.Column("email", sa.String(200)),
               sa.Column("role", sa.String(12)), sa.Column("token_hash", sa.String(64), index=True),
               sa.Column("active", sa.Boolean, default=True), sa.Column("last_seen", sa.String(40)),
               sa.Column("last_route", sa.String(200)), sa.Column("created_at", sa.String(40)))
comments = S._t("team_comments", S._id(), sa.Column("target_kind", sa.String(12)), sa.Column("target_id", sa.String(40), index=True),
                sa.Column("thread_id", sa.String(40), index=True), sa.Column("body", sa.Text), sa.Column("author", sa.String(200)),
                sa.Column("mentions", J), sa.Column("resolved", sa.Boolean, default=False), sa.Column("resolved_by", sa.String(200)),
                sa.Column("created_at", sa.String(40)))
assignments = S._t("team_assignments", S._id(), sa.Column("target_kind", sa.String(12)), sa.Column("target_id", sa.String(40), index=True),
                   sa.Column("assignee", sa.String(200), index=True), sa.Column("assigned_by", sa.String(200)), sa.Column("note", sa.Text),
                   sa.Column("status", sa.String(8), index=True), sa.Column("created_at", sa.String(40)), sa.Column("done_at", sa.String(40)))
owners = S._t("team_owners", sa.Column("target_id", sa.String(40), primary_key=True), sa.Column("owner", sa.String(200), index=True),
              sa.Column("set_by", sa.String(200)), sa.Column("at", sa.String(40)))
notifications = S._t("team_notifications", S._id(), sa.Column("member", sa.String(200), index=True), sa.Column("kind", sa.String(20)),
                     sa.Column("text", sa.Text), sa.Column("link", sa.String(300)), sa.Column("actor", sa.String(200)),
                     sa.Column("read", sa.Boolean, default=False), sa.Column("created_at", sa.String(40)))
saved_views = S._t("team_views", S._id(), sa.Column("name", sa.String(200)), sa.Column("view", sa.String(20)), sa.Column("query", J),
                   sa.Column("owner", sa.String(200)), sa.Column("shared", sa.Boolean, default=False), sa.Column("created_at", sa.String(40)))
proposals = S._t("team_proposals", S._id(), sa.Column("title", sa.String(300)), sa.Column("rationale", sa.Text), sa.Column("ops", J),
                 sa.Column("status", sa.String(12), index=True), sa.Column("author", sa.String(200)), sa.Column("base_version", sa.String(30)),
                 sa.Column("changeset_id", sa.String(40)), sa.Column("version_after", sa.String(30)), sa.Column("decided_by", sa.String(200)),
                 sa.Column("decision_note", sa.Text), sa.Column("votes", J), sa.Column("created_at", sa.String(40)),
                 sa.Column("decided_at", sa.String(40)))
events = S._t("team_events", S._id(), sa.Column("kind", sa.String(20), index=True), sa.Column("actor", sa.String(200)),
              sa.Column("text", sa.Text), sa.Column("link", sa.String(300)), sa.Column("target_id", sa.String(40)),
              sa.Column("created_at", sa.String(40)))

ROLES = ("viewer", "curator", "steward", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}
ROLE_HELP = {
    "viewer": "Reads everything, comments, proposes schema changes, saves views",
    "curator": "Also reviews and corrects entities and facts, merges duplicates, takes and hands out work",
    "steward": "Also edits the ontology directly, decides proposals and agent schema changes, undoes versions, runs the agents",
    "admin": "Also manages people, roles and access tokens",
}
MENTION = re.compile(r"@\[([^\]]+)\]|@([\w][\w.\-]*)")
ID = re.compile(r"^[a-z]{3}_[0-9a-f]{16}$")
KINDS = ("fact", "entity", "class", "property", "proposal", "document")


class MemberIn(BaseModel):
    name: str
    role: str = "curator"
    email: str = ""


class MemberPatch(BaseModel):
    role: str | None = None
    active: bool | None = None
    email: str | None = None


class CommentIn(BaseModel):
    target_kind: str
    target_id: str
    body: str
    thread_id: str | None = None


class ResolveIn(BaseModel):
    resolved: bool = True


class AssignIn(BaseModel):
    items: list[dict[str, str]] = Field(description="[{kind, id}]")
    assignee: str | None = None
    note: str = ""


class OwnerIn(BaseModel):
    target_id: str
    owner: str | None = None


class ViewIn(BaseModel):
    name: str
    view: str
    query: dict[str, Any] = Field(default_factory=dict)
    shared: bool = False


class ProposalIn(BaseModel):
    title: str
    rationale: str = ""
    ops: list[dict[str, Any]]


class DraftIn(BaseModel):
    message: str = ""
    ops: list[dict[str, Any]] = Field(default_factory=list)


class VoteIn(BaseModel):
    vote: str  # approve | changes | none


class DecideIn(BaseModel):
    note: str = ""


class ReadIn(BaseModel):
    ids: list[str] | None = None


class PulseIn(BaseModel):
    route: str = ""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _days_ago(n: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=n)).isoformat(timespec="milliseconds")


def required_role(path: str, data: Any) -> str:
    """The least role that may make this write."""
    if path.startswith("/ui/team/"):
        rest = path[9:]
        if rest.startswith("members"):
            return "admin"
        if rest.startswith("owners") or re.match(r"proposals/[^/]+/(apply|decline)$", rest):
            return "steward"
        return "curator" if rest.startswith("assign") else "viewer"
    if path.startswith("/review/tags"):
        items = (data or {}).get("items") or [data or {}]
        return "steward" if any(i.get("kind") in ("class", "property") for i in items if isinstance(i, dict)) else "curator"
    if path.startswith(("/ui/entities", "/ui/facts", "/review/items", "/entities", "/ui/uploads")):
        return "curator"
    return "steward"


def write_targets(path: str, data: Any) -> set[str]:
    """Ids of the existing things a write is about, for the stale-edit check and for telling their owners."""
    out = {seg for seg in path.split("/") if ID.match(seg)}
    if isinstance(data, dict):
        for k in ("id", "target", "source", "a", "b"):
            if isinstance(data.get(k), str):
                out.add(data[k])
        for k in ("ids", "sources"):
            out.update(x for x in data.get(k) or [] if isinstance(x, str))
        for it in data.get("items") or []:
            if isinstance(it, dict) and isinstance(it.get("id"), str):
                out.add(it["id"])
        for op in data.get("ops") or []:
            if isinstance(op, dict) and op.get("op") not in ("add_class", "add_property"):
                out.update(x for x in (op.get("target"), op.get("source")) if isinstance(x, str))
    return out


class Team:
    def __init__(self, svc: Service):
        self.svc = svc
        self.st = svc.store
        self.ex = Explorer(svc)
        S.md.create_all(self.st.engine)

    @property
    def mode(self) -> str:
        """open: identity is declared, roles guard against mistakes. members: a personal token is required."""
        import os

        return "members" if os.environ.get("ONTOSVC_ACCESS", "open").lower() == "members" else "open"

    # ---- people ----------------------------------------------------------------------------
    def member(self, name: str | None) -> dict[str, Any] | None:
        if not name:
            return None
        r = self.st.rows(members, sa.func.lower(members.c.name) == name.strip().lower(), members.c.active == True)  # noqa: E712
        return r[0] if r else None

    def member_by_token(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        r = self.st.rows(members, members.c.token_hash == _hash(token), members.c.active == True)  # noqa: E712
        return r[0] if r else None

    def has_members(self) -> bool:
        return self.st.count(members) > 0

    def names(self) -> list[str]:
        return [m["name"] for m in self.st.rows(members, members.c.active == True, order=members.c.name)]  # noqa: E712

    def add_member(self, body: MemberIn, actor: str) -> dict[str, Any]:
        name = body.name.strip()
        if not name or body.role not in ROLES:
            raise ValueError(f"a name and one of these roles are required: {', '.join(ROLES)}")
        if self.st.rows(members, sa.func.lower(members.c.name) == name.lower()):
            raise ValueError(f"“{name}” is already on the team")
        role = body.role if self.has_members() else "admin"  # whoever sets the team up administers it
        token = "ont_" + secrets.token_urlsafe(24)
        mid = self.st.insert(members, name=name, email=body.email.strip(), role=role, token_hash=_hash(token), active=True)
        self.event("member", actor, f"added {name} to the team as {role}", "#/team", mid)
        return {"id": mid, "name": name, "role": role, "token": token}

    def patch_member(self, mid: str, body: MemberPatch, actor: str) -> dict[str, Any]:
        m = self.st.get(members, mid)
        if m is None:
            raise KeyError(mid)
        vals = {k: v for k, v in body.model_dump().items() if v is not None}
        if "role" in vals and vals["role"] not in ROLES:
            raise ValueError(f"unknown role {vals['role']!r}")
        losing = (vals.get("role", m["role"]) != "admin" or vals.get("active") is False) and m["role"] == "admin" and m["active"]
        if losing and self.st.count(members, members.c.role == "admin", members.c.active == True) <= 1:  # noqa: E712
            raise ValueError("the team needs at least one admin")
        self.st.update(members, members.c.id == mid, **vals)
        if "role" in vals and vals["role"] != m["role"]:
            self.event("member", actor, f"made {m['name']} a {vals['role']}", "#/team", mid)
            self.notify(m["name"], "role", f"{actor} changed your role to {vals['role']}", "#/team", actor)
        return {"id": mid, **vals}

    def rotate_token(self, mid: str) -> dict[str, Any]:
        m = self.st.get(members, mid)
        if m is None:
            raise KeyError(mid)
        token = "ont_" + secrets.token_urlsafe(24)
        self.st.update(members, members.c.id == mid, token_hash=_hash(token))
        return {"id": mid, "name": m["name"], "token": token}

    def me(self, actor: str) -> dict[str, Any]:
        m = self.member(actor)
        any_members = self.has_members()
        role = m["role"] if m else ("admin" if not any_members else "viewer" if self.mode == "members" else "steward")
        return {"name": m["name"] if m else actor, "member": bool(m), "role": role, "mode": self.mode, "setup": not any_members,
                "roles": [{"id": r, "help": ROLE_HELP[r]} for r in ROLES],
                "can": {"curate": RANK[role] >= 1, "steward": RANK[role] >= 2, "admin": RANK[role] >= 3},
                "members": [{"name": x["name"], "role": x["role"]} for x in self.st.rows(members, members.c.active == True, order=members.c.name)]}  # noqa: E712

    def _actions(self, since: str) -> list[tuple[str, str]]:
        """(person, day) for every correction since then: the op log, plus status marks that leave no op behind."""
        st = self.st
        out = [(r["author"], r["created_at"][:10]) for r in st.rows(S.oplog, S.oplog.c.author_kind == "human", S.oplog.c.created_at >= since)]
        out += [(t["by"], t["at"][:10]) for t in st.rows(S.review_tags, S.review_tags.c.at >= since)
                if t["target_kind"] != "fact" or t["tag"] in ("REVIEWED", "UNREVIEWED")]
        return [(who, day) for who, day in out if who]

    def members_view(self) -> list[dict[str, Any]]:
        st = self.st
        since = _days_ago(7)
        done = Counter(who for who, _ in self._actions(since))
        said = Counter(c["author"] for c in st.rows(comments, comments.c.created_at > since))
        open_a = Counter(a["assignee"] for a in self._open_assignments())
        owned: dict[str, list[dict[str, str]]] = defaultdict(list)
        o = st.ontology()
        for r in st.rows(owners):
            el = o.get(r["target_id"])
            if el is not None and el.status == "accepted":
                owned[r["owner"]].append({"id": el.id, "label": el.label})
        fresh = _days_ago(0)[:16]
        out = []
        for m in st.rows(members, order=members.c.name):
            online = bool(m["last_seen"]) and (dt.datetime.fromisoformat(fresh + ":00+00:00") - dt.datetime.fromisoformat(m["last_seen"])).total_seconds() < 90
            out.append({"id": m["id"], "name": m["name"], "email": m["email"], "role": m["role"], "active": bool(m["active"]),
                        "last_seen": m["last_seen"], "online": online, "changes_7d": done.get(m["name"], 0),
                        "comments_7d": said.get(m["name"], 0), "assigned": open_a.get(m["name"], 0),
                        "owns": sorted(owned.get(m["name"], []), key=lambda x: x["label"])})
        return out

    # ---- events and notifications ---------------------------------------------------------------
    def event(self, kind: str, actor: str, text: str, link: str = "", target_id: str = "") -> None:
        self.st.insert(events, kind=kind, actor=actor, text=text, link=link, target_id=target_id)

    def notify(self, member: str | None, kind: str, text: str, link: str, actor: str) -> None:
        if member and member != actor and self.member(member):
            self.st.insert(notifications, member=member, kind=kind, text=text, link=link, actor=actor, read=False)

    def stamp(self) -> str:
        with self.st.engine.connect() as c:
            seq = c.execute(sa.select(sa.func.max(S.oplog.c.seq))).scalar() or 0
            tag = c.execute(sa.select(sa.func.max(S.review_tags.c.at))).scalar() or ""
            ev = c.execute(sa.select(sa.func.count()).select_from(events)).scalar() or 0
            cm = c.execute(sa.select(sa.func.count()).select_from(comments)).scalar() or 0
        return f"{seq}.{ev}.{cm}.{tag[-12:]}"

    def pulse(self, actor: str, route: str) -> dict[str, Any]:
        st, m = self.st, self.member(actor)
        if m:
            st.update(members, members.c.id == m["id"], last_seen=S.now(), last_route=route[:200])
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=40)).isoformat(timespec="milliseconds")
        here = [{"name": x["name"], "route": x["last_route"] or ""} for x in st.rows(members, members.c.last_seen > recent, order=members.c.name)
                if x["name"] != actor]
        return {"now": S.now(), "stamp": self.stamp(), "here": here,
                "unread": st.count(notifications, notifications.c.member == actor, notifications.c.read == False)}  # noqa: E712

    # ---- labels and links --------------------------------------------------------------------------
    def _describe(self, kind: str, tid: str, ctx: dict[str, Any]) -> tuple[str, str]:
        """(label, link) of anything a comment, assignment or notification can point at."""
        o = ctx["o"]
        if kind in ("class", "property"):
            el = o.get(tid)
            return (el.label if el else tid, f"#/ontology/{tid}")
        if kind == "entity":
            e = self.ex._resolve(ctx["ents"], tid)
            return (e["name"] if e else tid, f"#/entities/{e['id'] if e else tid}")
        if kind == "fact":
            a = self.st.get(S.assertions, tid)
            if a is None:
                return ("a fact", f"#/item/fact/{tid}")
            f = self.ex._fact(a, ctx)
            obj = f["object"]["name"] if f["object"] else f["value"]
            return (f"{(f['subject'] or {}).get('name', '?')}, {f['property']['label']}, {obj}", f"#/item/fact/{tid}")
        if kind == "proposal":
            p = self.st.get(proposals, tid)
            return (p["title"] if p else tid, f"#/proposals/{tid}")
        if kind == "document":
            d = self.st.get(S.documents, tid)
            return ((d["title"] or d["source_ref"]) if d else tid, f"#/sources/{tid}")
        return (tid, "#/overview")

    def _kind_of(self, tid: str, o: Any) -> str | None:
        el = o.get(tid)
        if el is not None:
            return "class" if el.__class__.__name__ == "ClassDef" else "property"
        return {"ent": "entity", "ass": "fact", "tea": "proposal", "doc": "document"}.get(tid[:3])

    # ---- ownership and assignment ----------------------------------------------------------------
    def owner_map(self, o: Any) -> dict[str, str]:
        """Class or property id -> owner. A class without its own owner takes its parent's; a property its domain's."""
        direct = {r["target_id"]: r["owner"] for r in self.st.rows(owners)}
        out: dict[str, str] = {}
        for c in o.classes.values():
            for cid in [c.id, *o.ancestors(c.id)]:
                if cid in direct:
                    out[c.id] = direct[cid]
                    break
        for p in o.properties.values():
            got = direct.get(p.id) or out.get(p.domain)
            if got:
                out[p.id] = got
        return out

    def set_owner(self, body: OwnerIn, actor: str) -> dict[str, Any]:
        st = self.st
        el = st.ontology().get(body.target_id)
        if el is None:
            raise KeyError(body.target_id)
        if body.owner and not self.member(body.owner):
            raise ValueError(f"“{body.owner}” is not on the team")
        with st.acting("human", actor, "set owner"):
            st.delete(owners, owners.c.target_id == body.target_id)
            if body.owner:
                st.insert(owners, target_id=body.target_id, owner=body.owner, set_by=actor, at=S.now())
        link = f"#/ontology/{body.target_id}"
        self.event("owner", actor, f"made {body.owner} the owner of “{el.label}”" if body.owner else f"removed the owner of “{el.label}”", link, body.target_id)
        self.notify(body.owner, "owner", f"{actor} made you the owner of “{el.label}”", link, actor)
        return {"target_id": body.target_id, "owner": body.owner}

    def _open_assignments(self) -> list[dict[str, Any]]:
        """Open assignments. One closes itself once its target has been reviewed or is gone."""
        st = self.st
        rows = st.rows(assignments, assignments.c.status == "open", order=assignments.c.created_at.desc())
        if not rows:
            return rows
        tags = st.tags()
        gone = {a["id"] for a in st.rows(S.assertions, S.assertions.c.id.in_([r["target_id"] for r in rows if r["target_kind"] == "fact"]))
                if a["status"] not in LIVE_FACT_STATES}
        keep = []
        for r in rows:
            if r["target_kind"] in ("fact", "entity") and (tags.get(r["target_id"], "UNREVIEWED") != "UNREVIEWED" or r["target_id"] in gone):
                st.update(assignments, assignments.c.id == r["id"], status="done", done_at=S.now())
            else:
                keep.append(r)
        return keep

    def assign(self, body: AssignIn, actor: str) -> dict[str, Any]:
        st = self.st
        if body.assignee and not self.member(body.assignee):
            raise ValueError(f"“{body.assignee}” is not on the team")
        ctx = self.ex._ctx()
        done = 0
        for it in body.items:
            kind, tid = it.get("kind", ""), it.get("id", "")
            if kind not in KINDS or not tid:
                continue
            st.update(assignments, (assignments.c.target_id == tid) & (assignments.c.status == "open"), status="moved", done_at=S.now())
            if body.assignee:
                st.insert(assignments, target_kind=kind, target_id=tid, assignee=body.assignee, assigned_by=actor, note=body.note, status="open")
            done += 1
        if done and body.assignee:
            first = body.items[0]
            label, link = self._describe(first["kind"], first["id"], ctx)
            what = f"“{label}”" if done == 1 else f"{done} items"
            if done > 1:
                link = "#/inbox"
            self.event("assign", actor, f"assigned {what} to {body.assignee}", link, first["id"])
            self.notify(body.assignee, "assign", f"{actor} assigned {what} to you" + (f": {body.note}" if body.note else ""), link, actor)
        return {"assigned": done, "assignee": body.assignee}

    def finish(self, target_id: str, actor: str) -> dict[str, Any]:
        n = self.st.update(assignments, (assignments.c.target_id == target_id) & (assignments.c.status == "open"), status="done", done_at=S.now())
        return {"done": n}

    def marks(self) -> dict[str, dict[str, Any]]:
        """What the lists show next to an item: open threads, comments, assignee, owner."""
        out: dict[str, dict[str, Any]] = defaultdict(dict)
        roots = {}
        for c in self.st.rows(comments):
            m = out[c["target_id"]]
            m["n"] = m.get("n", 0) + 1
            if c["id"] == c["thread_id"]:
                roots[c["id"]] = c
                if not c["resolved"]:
                    m["open"] = m.get("open", 0) + 1
        for a in self._open_assignments():
            out[a["target_id"]]["assignee"] = a["assignee"]
        for tid, owner in self.owner_map(self.st.ontology()).items():
            out[tid]["owner"] = owner
        return out

    # ---- discussion ----------------------------------------------------------------------------
    def threads(self, target_id: str) -> list[dict[str, Any]]:
        rows = self.st.rows(comments, comments.c.target_id == target_id, order=comments.c.created_at)
        by: dict[str, dict[str, Any]] = {}
        for c in rows:
            if c["id"] == c["thread_id"]:
                by[c["id"]] = {"id": c["id"], "resolved": bool(c["resolved"]), "resolved_by": c["resolved_by"], "comments": []}
        for c in rows:
            if c["thread_id"] in by:
                by[c["thread_id"]]["comments"].append({k: c[k] for k in ("id", "body", "author", "mentions", "created_at")})
        return sorted(by.values(), key=lambda t: (t["resolved"], t["comments"][0]["created_at"]))

    def comment(self, body: CommentIn, actor: str) -> dict[str, Any]:
        st = self.st
        text = body.body.strip()
        if not text or body.target_kind not in KINDS:
            raise ValueError("write something first")
        root = None
        if body.thread_id:
            root = st.get(comments, body.thread_id)
            if root is None or root["target_id"] != body.target_id:
                raise KeyError(body.thread_id)
        known = {n.lower(): n for n in self.names()}
        found = [a or b for a, b in MENTION.findall(text)]
        mentioned = list(dict.fromkeys(known[m.lower()] for m in found if m.lower() in known))
        cid = new_id("com")
        st.insert(comments, id=cid, target_kind=body.target_kind, target_id=body.target_id, thread_id=body.thread_id or cid, body=text,
                  author=actor, mentions=mentioned, resolved=False)
        if root is not None and root["resolved"]:
            st.update(comments, comments.c.id == root["id"], resolved=False, resolved_by=None)
        ctx = self.ex._ctx()
        label, link = self._describe(body.target_kind, body.target_id, ctx)
        short = re.sub(r"@\[([^\]]+)\]", r"@\1", text)
        short = short if len(short) <= 140 else short[:137] + "…"
        self.event("comment", actor, f"{'replied' if root else 'commented'} on “{label}”: {short}", link, body.target_id)
        told = set(mentioned)
        for m in mentioned:
            self.notify(m, "mention", f"{actor} mentioned you on “{label}”: {short}", link, actor)
        audience: set[str] = set()
        if root is not None:
            audience.update(c["author"] for c in st.rows(comments, comments.c.thread_id == root["id"]))
        audience.update(a["assignee"] for a in st.rows(assignments, assignments.c.target_id == body.target_id, assignments.c.status == "open"))
        o = ctx["o"]
        owner_of = self.owner_map(o)
        cls = body.target_id
        if body.target_kind == "entity":
            e = self.ex._resolve(ctx["ents"], body.target_id)
            cls = e["class_id"] if e else ""
        elif body.target_kind == "fact":
            a = st.get(S.assertions, body.target_id)
            cls = a["property_id"] if a else ""
        elif body.target_kind == "proposal":
            p = st.get(proposals, body.target_id)
            audience.update([p["author"]] if p else [])
        if owner_of.get(cls):
            audience.add(owner_of[cls])
        for m in audience - told:
            self.notify(m, "reply" if root else "comment", f"{actor} {'replied' if root else 'commented'} on “{label}”: {short}", link, actor)
        return {"id": cid, "thread_id": body.thread_id or cid, "mentions": mentioned}

    def resolve(self, thread_id: str, resolved: bool, actor: str) -> dict[str, Any]:
        root = self.st.get(comments, thread_id)
        if root is None or root["id"] != root["thread_id"]:
            raise KeyError(thread_id)
        self.st.update(comments, comments.c.id == thread_id, resolved=resolved, resolved_by=actor if resolved else None)
        label, link = self._describe(root["target_kind"], root["target_id"], self.ex._ctx())
        self.event("resolve", actor, f"{'resolved' if resolved else 'reopened'} a discussion on “{label}”", link, root["target_id"])
        if resolved:
            self.notify(root["author"], "resolve", f"{actor} resolved your discussion on “{label}”", link, actor)
        return {"id": thread_id, "resolved": resolved}

    def discussions(self, state: str = "open", who: str = "", actor: str = "") -> dict[str, Any]:
        ctx = self.ex._ctx()
        rows = self.st.rows(comments, order=comments.c.created_at)
        threads: dict[str, dict[str, Any]] = {}
        for c in rows:
            if c["id"] == c["thread_id"]:
                label, link = self._describe(c["target_kind"], c["target_id"], ctx)
                threads[c["id"]] = {"id": c["id"], "target_kind": c["target_kind"], "target_id": c["target_id"], "label": label, "link": link,
                                    "resolved": bool(c["resolved"]), "author": c["author"], "body": c["body"], "created_at": c["created_at"],
                                    "replies": 0, "last_at": c["created_at"], "last_by": c["author"], "people": {c["author"]}, "mentions": set(c["mentions"] or [])}
        for c in rows:
            t = threads.get(c["thread_id"])
            if t and c["id"] != t["id"]:
                t["replies"] += 1
                t["last_at"], t["last_by"] = c["created_at"], c["author"]
                t["people"].add(c["author"])
                t["mentions"].update(c["mentions"] or [])
        counts = Counter("resolved" if t["resolved"] else "open" for t in threads.values())
        out = []
        for t in threads.values():
            mine = actor in t["people"] or actor in t["mentions"]
            if (state == "open" and t["resolved"]) or (state == "resolved" and not t["resolved"]) or (who == "me" and not mine):
                continue
            out.append({**t, "people": sorted(t["people"]), "mentions": sorted(t["mentions"])})
        out.sort(key=lambda t: t["last_at"], reverse=True)
        return {"items": out, "counts": dict(counts)}

    # ---- inbox -----------------------------------------------------------------------------------
    def inbox(self, actor: str) -> dict[str, Any]:
        st, ctx = self.st, self.ex._ctx()
        o, tags = ctx["o"], ctx["tags"]
        notes = st.rows(notifications, notifications.c.member == actor, order=notifications.c.created_at.desc(), limit=60)
        work = []
        for a in self._open_assignments():
            if a["assignee"] == actor:
                label, link = self._describe(a["target_kind"], a["target_id"], ctx)
                work.append({"id": a["id"], "target_kind": a["target_kind"], "target_id": a["target_id"], "label": label, "link": link,
                             "note": a["note"], "by": a["assigned_by"], "at": a["created_at"]})
        own = self.owner_map(o)
        mine = {cid for cid, who in own.items() if who == actor and cid in o.classes and o.classes[cid].status == "accepted"}
        per: dict[str, Counter[str]] = defaultdict(Counter)
        if mine:
            for e in ctx["ents"].values():
                if e["status"] == "active" and e["class_id"] in mine and st.tag_of(e, tags) == "UNREVIEWED":
                    per[e["class_id"]]["entities"] += 1
            for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)):
                s = self.ex._resolve(ctx["ents"], a["subject_id"])
                if s and s["class_id"] in mine and st.tag_of(a, tags) == "UNREVIEWED":
                    per[s["class_id"]]["facts"] += 1
        owned = [{"id": cid, "label": o.classes[cid].label, "entities": per[cid]["entities"], "facts": per[cid]["facts"],
                  "review": tags.get(cid) or ("REVIEWED" if o.classes[cid].origin in ("human", "seed") else "UNREVIEWED")}
                 for cid in sorted(mine, key=lambda c: o.classes[c].label)]
        talks = self.discussions("open", "me", actor)["items"]
        me = self.me(actor)
        props = [p for p in self.proposals_list("open") if me["can"]["steward"] or p["author"] == actor]
        return {"notifications": notes, "unread": sum(1 for n in notes if not n["read"]), "assigned": work, "owned": owned,
                "discussions": talks, "proposals": props}

    def read(self, actor: str, ids: list[str] | None) -> dict[str, Any]:
        w = [notifications.c.member == actor, notifications.c.read == False]  # noqa: E712
        if ids:
            w.append(notifications.c.id.in_(ids))
        return {"read": self.st.update(notifications, sa.and_(*w), read=True)}

    # ---- activity --------------------------------------------------------------------------------
    def activity(self, who: str = "", kind: str = "", limit: int = 80) -> dict[str, Any]:
        """One feed of what people did: corrections from the op log and the talk around them."""
        out = []
        if kind in ("", "edits"):
            for g in self.ex.history(humans_only=True, limit=200)["items"]:
                first = g["entries"][0]
                link = (f"#/entities/{first['entity']}" if first.get("entity") else f"#/history/{g['version']}" if g["layer"] == "tbox" and g["version"]
                        else "#/history?tab=log&people=1")
                text = first["text"][0].lower() + first["text"][1:] + (f" and {g['count'] - 1} more" if g["count"] > 1 else "")
                out.append({"kind": "edit", "actor": g["author"], "text": text, "link": link, "at": g["at"]})
        if kind != "edits":
            w = [events.c.kind == kind] if kind else []
            for e in self.st.rows(events, *w, order=events.c.created_at.desc(), limit=200):
                out.append({"kind": e["kind"], "actor": e["actor"], "text": e["text"], "link": e["link"], "at": e["created_at"]})
        if who:
            out = [e for e in out if e["actor"] == who]
        out.sort(key=lambda e: e["at"], reverse=True)
        people = sorted({e["actor"] for e in out})
        feed: list[dict[str, Any]] = []
        for e in out:  # a run of corrections by one person reads as one line, so talk is not buried under a review session
            prev = feed[-1] if feed else None
            if prev and e["kind"] == "edit" and prev["kind"] == "edit" and prev["actor"] == e["actor"]:
                prev["more"] = prev.get("more", 0) + 1
            else:
                feed.append(dict(e))
        for e in feed:
            if e.get("more"):
                e["text"] += f", and {e['more']} more correction{'s' if e['more'] > 1 else ''} before that"
                e["link"] = "#/history?tab=log&people=1"
        return {"items": feed[:limit], "people": people}

    # ---- conflicts ---------------------------------------------------------------------------------
    def stale(self, targets: set[str], seen: str, actor: str) -> dict[str, Any] | None:
        """Did someone else change one of these since `seen`? Used to stop a silent overwrite."""
        st = self.st
        if not targets or not seen:
            return None
        for item in st.rows(S.review_items, S.review_items.c.id.in_(targets)):
            targets = targets | {item["target_id"]}
        hit = lambda op: bool(targets & {x for x in (op.get("id"), op.get("target"), op.get("source")) if isinstance(x, str)})  # noqa: E731
        last = [("op", r["created_at"], r["author"], r) for r in st.rows(S.oplog, S.oplog.c.created_at > seen, S.oplog.c.author_kind == "human",
                                                                    order=S.oplog.c.seq.desc(), limit=400) if hit(r["op"])][:1]
        last += [("tag", t["at"], t["by"], t) for t in st.rows(S.review_tags, S.review_tags.c.target_id.in_(targets), S.review_tags.c.at > seen)]
        if not last:
            return None
        kind, at, by, row = max(last, key=lambda x: x[1])
        if by == actor:  # the newest change is the caller's own: they have already seen, or overridden, the rest
            return None
        if kind == "tag" and last[0][0] == "op" and last[0][2] == by:
            kind, row = "op", last[0][3]  # an edit also sets the status; the edit is what the caller needs to hear about
        text = describe_op(row["op"], self.ex._label(self.ex._ctx())) if kind == "op" else f"Marked it {row['tag'].lower()}"
        return {"by": by, "at": at, "text": text}

    def after_write(self, actor: str, targets: set[str]) -> None:
        """Tell the owner and the assignee when someone else changes what they look after."""
        st = self.st
        if not targets or not actor:
            return
        o = st.ontology()
        own = self.owner_map(o)
        told: set[tuple[str, str]] = set()
        for tid in list(targets)[:20]:
            kind = self._kind_of(tid, o)
            if kind in ("class", "property") and own.get(tid) and own[tid] != actor and (own[tid], tid) not in told:
                told.add((own[tid], tid))
                self.notify(own[tid], "change", f"{actor} changed “{o.get(tid).label}”, which you own", f"#/ontology/{tid}", actor)  # type: ignore[union-attr]
        for a in st.rows(assignments, assignments.c.target_id.in_(targets), assignments.c.status == "open"):
            if a["assignee"] != actor:
                label, link = self._describe(a["target_kind"], a["target_id"], self.ex._ctx())
                self.notify(a["assignee"], "change", f"{actor} changed “{label}”, which is assigned to you", link, actor)

    def _dup_pairs(self, ctx: dict[str, Any], limit: int = 40) -> list[dict[str, Any]]:
        o = ctx["o"]
        ents = [e for e in ctx["ents"].values() if e["status"] == "active"]
        no_dup = {frozenset((r["payload"]["a"], r["payload"]["b"])) for r in self.st.active_rules("cannot_link")}
        names = {e["id"]: [n.lower() for n in [e["name"], *(e["aliases"] or [])]] for e in ents}
        block: dict[str, list[str]] = defaultdict(list)
        for e in ents:
            for tok in {t for n in names[e["id"]] for t in re.findall(r"[a-z0-9]{3,}", n)}:
                block[tok].append(e["id"])
        by_id = {e["id"]: e for e in ents}
        seen: set[frozenset[str]] = set()
        out = []
        for ids in block.values():
            if len(ids) > 40:
                continue
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    key = frozenset((a, b))
                    if key in seen:
                        continue
                    seen.add(key)
                    ea, eb = by_id[a], by_id[b]
                    if frozenset((name_key(ea["name"]), b)) in no_dup or frozenset((name_key(eb["name"]), a)) in no_dup:
                        continue
                    if any(re.findall(r"\d+", x) != re.findall(r"\d+", y) for x in names[a][:1] for y in names[b][:1]):
                        continue  # TCK-4666 and TCK-4664 look alike and are different things
                    related = o.is_a(ea["class_id"], eb["class_id"]) or o.is_a(eb["class_id"], ea["class_id"])
                    score = max(difflib.SequenceMatcher(None, x, y).ratio() for x in names[a] for y in names[b])
                    if score >= (0.8 if related else 0.93):
                        out.append({"score": round(score, 2), "a": self._ent(ea, o), "b": self._ent(eb, o)})
        return sorted(out, key=lambda p: -p["score"])[:limit]

    @staticmethod
    def _ent(e: dict[str, Any], o: Any) -> dict[str, Any]:
        c = o.classes.get(e["class_id"])
        return {"id": e["id"], "name": e["name"], "class_id": e["class_id"], "class": c.label if c else None}

    def _value_conflicts(self, rows: list[dict[str, Any]], o: Any) -> tuple[list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
        """(several current values where only one is allowed, the same statement both asserted and denied)."""
        one: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        same: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for a in rows:
            if a["status"] not in LIVE_FACT_STATES or not S.holds(a):
                continue
            p = o.properties.get(a["property_id"])
            val = a["object_id"] or a["value_norm"] or json.dumps(a["value"], sort_keys=True, default=str)
            if a["assertion_status"] in ("asserted", "negated"):
                same[(a["subject_id"], a["property_id"], val)].append(a)
            if p is not None and p.cardinality == "one" and a["assertion_status"] == "asserted":
                one[(a["subject_id"], a["property_id"])].append(a)
        many = [g for g in one.values() if len({x["object_id"] or x["value_norm"] or str(x["value"]) for x in g}) > 1]
        both = [g for g in same.values() if len({x["assertion_status"] for x in g}) > 1]
        return many, both

    def conflicts(self) -> dict[str, Any]:
        st, ctx = self.st, self.ex._ctx()
        o = ctx["o"]
        rows = st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES))
        many, both = self._value_conflicts(rows, o)
        ev = self.ex._evidence_index([a["id"] for g in [*many, *both] for a in g])
        lab = self.ex._label(ctx)

        def group(g: list[dict[str, Any]], why: str) -> dict[str, Any]:
            facts = [self.ex._fact(a, ctx, ev[a["id"]]) for a in sorted(g, key=lambda a: -(a["confidence"] or 0))]
            return {"why": why, "subject": facts[0]["subject"], "property": facts[0]["property"], "facts": facts}

        schema = []
        els = [("class", c) for c in o.active_classes()] + [("property", p) for p in o.active_properties()]
        for i, (ka, a) in enumerate(els):
            for kb, b in els[i + 1:]:
                if ka != kb or (ka == "property" and a.domain != b.domain):  # type: ignore[union-attr]
                    continue
                na, nb = {a.label.lower(), *(x.lower() for x in a.aliases)}, {b.label.lower(), *(x.lower() for x in b.aliases)}
                score = 1.0 if na & nb else difflib.SequenceMatcher(None, a.label.lower(), b.label.lower()).ratio()
                if score >= 0.84:
                    schema.append({"kind": ka, "score": round(score, 2), "a": {"id": a.id, "label": a.label, "definition": a.definition},
                                   "b": {"id": b.id, "label": b.label, "definition": b.definition},
                                   "why": "share a name" if na & nb else "have nearly the same name"})
        locks = [{"id": i["id"], "text": describe_op((i["payload"] or {}).get("op", {}), lab), "at": i["created_at"]}
                 for i in st.rows(S.review_items, S.review_items.c.status == "open", S.review_items.c.kind == "lock_conflict")]
        out = {"values": [group(g, "Only one value is allowed, and the sources give several") for g in many],
               "contradictions": [group(g, "One source states it, another denies it") for g in both],
               "duplicates": self._dup_pairs(ctx), "schema": sorted(schema, key=lambda s: -s["score"])[:30], "locks": locks}
        out["counts"] = {k: len(v) for k, v in out.items()}
        out["total"] = sum(out["counts"].values())
        return out

    # ---- the work queue ----------------------------------------------------------------------------
    def work_queue(self, actor: str, scope: str = "all", kind: str = "", offset: int = 0, limit: int = 25, order: str = "active") -> dict[str, Any]:
        """Everything nobody has reviewed yet, most worth a person's minute first.

        score = 100 x (0.45 x uncertainty + 0.25 x impact + 0.30 x risk). Uncertainty is one minus the agents'
        confidence. Impact is how much hangs on the item (facts about the entity, instances of the class), on a
        log scale. Risk adds up known trouble: a conflict, a broken rule, a single source, a likely duplicate.

        With order="active" (the default) facts are then re-scored by what reviewers have taught the service so
        far (active.py): the chance the fact is wrong, what one verdict on it would teach about the rest, and
        the same risk. order="classic" keeps the fixed formula above.
        """
        learner = getattr(self.svc, "active", None) if order != "classic" and S.current_view() is None else None
        if learner is not None:
            learner.sync()  # take in verdicts given since the last look, before reading the confidences they moved
        st, ctx = self.st, self.ex._ctx()
        o, tags, ents = ctx["o"], ctx["tags"], ctx["ents"]
        own = self.owner_map(o)
        assigned = {a["target_id"]: a["assignee"] for a in self._open_assignments()}
        live = st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES))
        degree: Counter[str] = Counter()
        conf_of: dict[str, list[float]] = defaultdict(list)
        for a in live:
            degree[a["subject_id"]] += 1
            conf_of[a["subject_id"]].append(a["confidence"] if a["confidence"] is not None else 0.5)
            if a["object_id"]:
                degree[a["object_id"]] += 1
        top = math.log1p(max(degree.values(), default=1))
        with st.engine.connect() as c:
            nev = dict(c.execute(sa.select(S.evidence.c.target_id, sa.func.count()).group_by(S.evidence.c.target_id)).all())  # type: ignore[arg-type]
        many, both = self._value_conflicts(live, o)
        clash = {a["id"] for g in [*many, *both] for a in g}
        open_items = {i["target_id"]: i["kind"] for i in st.rows(S.review_items, S.review_items.c.status == "open")}
        dup = {}
        for p in self._dup_pairs(ctx, 200):
            dup.setdefault(p["a"]["id"], p["b"])
            dup.setdefault(p["b"]["id"], p["a"])
        items: list[dict[str, Any]] = []

        def add(kind_: str, tid: str, cls: str, u: float, impact: float, risk: float, reasons: list[str], payload: dict[str, Any]) -> None:
            who, owner = assigned.get(tid), own.get(cls)
            if scope == "mine" and actor not in (who, owner):
                return
            if scope == "unassigned" and who:
                return
            parts = {"uncertainty": round(u, 2), "impact": round(impact, 2), "risk": round(min(1.0, risk), 2)}
            score = round(100 * (0.45 * parts["uncertainty"] + 0.25 * parts["impact"] + 0.30 * parts["risk"]))
            items.append({"kind": kind_, "id": tid, "score": score, "reasons": reasons, "assignee": who, "owner": owner, "parts": parts, **payload})

        for a in live:
            if st.tag_of(a, tags) != "UNREVIEWED":
                continue
            s = self.ex._resolve(ents, a["subject_id"])
            conf = a["confidence"] if a["confidence"] is not None else 0.5
            f = a.get("features") or {}
            deg = degree[a["subject_id"]]
            risk, why = 0.0, []
            if conf < 0.75:
                why.append(f"low confidence ({conf:.2f})")
            if a["id"] in clash:
                risk += 0.7
                why.append("conflicts with another fact")
            if f.get("violations"):
                risk += 0.5
                why.append("does not fit the ontology")
            if open_items.get(a["id"]) == "audit":
                risk += 0.2
                why.append("picked for a spot check")
            if nev.get(a["id"], 0) <= 1 and a["origin"] == "agent":
                risk += 0.15
                why.append("only one source says it")
            if a["status"] == "pending":
                risk += 0.3
                why.append("held back by the agents")
            if s and deg >= 6:
                why.append(f"{s['name']} carries {deg} facts")
            add("fact", a["id"], s["class_id"] if s else "", 1 - conf, math.log1p(deg) / top if top else 0, risk, why or ["not reviewed yet"],
                {"_a": a, "_row": {"clash": a["id"] in clash, "class_id": s["class_id"] if s else None}})
        for e in ents.values():
            if e["status"] != "active" or st.tag_of(e, tags) != "UNREVIEWED":
                continue
            cs = conf_of.get(e["id"]) or [0.6]
            deg = degree[e["id"]]
            risk, why = 0.0, []
            if e["id"] in dup:
                risk += 0.7
                why.append(f"may be the same as {dup[e['id']]['name']}")
            if open_items.get(e["id"]) == "retype":
                risk += 0.5
                why.append("seen under two classes")
            if deg >= 6:
                why.append(f"carries {deg} facts")
            mean = sum(cs) / len(cs)
            if mean < 0.75:
                why.append(f"its facts average {mean:.2f} confidence")
            add("entity", e["id"], e["class_id"], 1 - mean, math.log1p(deg) / top if top else 0, risk, why or ["not reviewed yet"],
                {"entity": {**self._ent(e, o), "facts": deg, "aliases": e["aliases"] or []}})
        inst = Counter(e["class_id"] for e in ents.values() if e["status"] == "active")
        nfacts = Counter(a["property_id"] for a in live)
        prop_conf = {co["op"].get("id"): co["confidence"] for co in st.rows(S.change_ops) if co["op"].get("op") in ("add_class", "add_property")}
        big = math.log1p(max([*inst.values(), *nfacts.values()], default=1))
        for el in [*o.active_classes(), *o.active_properties()]:
            is_class = el.__class__.__name__ == "ClassDef"
            if (tags.get(el.id) or ("REVIEWED" if el.origin in ("human", "seed") else "UNREVIEWED")) != "UNREVIEWED":
                continue
            n = inst.get(el.id, 0) if is_class else nfacts.get(el.id, 0)
            conf = prop_conf.get(el.id)
            conf = 0.6 if conf is None else conf
            risk, why = 0.0, []
            if not el.definition:
                risk += 0.3
                why.append("has no definition")
            if n == 0:
                risk += 0.3
                why.append("nothing uses it yet")
            else:
                why.append(f"{n} {'entities' if is_class else 'facts'} depend on it")
            if conf < 0.75:
                why.append(f"proposed with low confidence ({conf:.2f})")
            add("class" if is_class else "property", el.id, el.id if is_class else el.domain, 1 - conf, math.log1p(n) / big if big else 0, risk, why,  # type: ignore[union-attr]
                {"element": {"id": el.id, "label": el.label, "definition": el.definition, "uses": n,
                             "hint": "" if is_class else f"{o.classes[el.domain].label if el.domain in o.classes else ''} to "  # type: ignore[union-attr]
                             f"{o.classes[el.range].label if el.range in o.classes else el.range}"}})  # type: ignore[union-attr]
        learned = learner.rerank(items, o) if learner is not None else None
        kinds = Counter(i["kind"] for i in items)
        if kind:
            items = [i for i in items if i["kind"] == kind]
        items.sort(key=lambda i: (-i["score"], i["id"]))
        page = items[offset:offset + limit]
        ev = self.ex._evidence_index([i["id"] for i in page if i["kind"] == "fact"])
        for i in items:
            a = i.pop("_a", None)
            i.pop("_row", None)
            if a is not None and i in page:
                i["fact"] = self.ex._fact(a, ctx, ev[a["id"]])
        return {"total": len(items), "items": page, "facets": {"kind": dict(kinds)}, "order": "active" if learner is not None else "classic", "learned": learned}

    # ---- versions ----------------------------------------------------------------------------------
    def _impact(self, ctx: dict[str, Any]) -> Any:
        o, st = ctx["o"], self.st
        inst = Counter(e["class_id"] for e in ctx["ents"].values() if e["status"] == "active")
        facts = Counter(a["property_id"] for a in st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)))

        def of(eid: str) -> dict[str, int]:
            if eid in o.classes:
                return {"entities": sum(inst.get(c, 0) for c in [eid, *o.descendants(eid)]),
                        "facts": sum(facts.get(p.id, 0) for p in o.properties.values() if p.domain == eid or p.range == eid)}
            return {"entities": 0, "facts": facts.get(eid, 0)}

        return of

    def compare(self, frm: str, to: str | None) -> dict[str, Any]:
        st = self.st
        a, b = st.ontology(frm), st.ontology(to)
        d = diff(a, b)
        ctx = self.ex._ctx()
        of = self._impact(ctx)
        names = {**{k: v.label for k, v in a.classes.items()}, **{k: v.label for k, v in a.properties.items()},
                 **{k: v.label for k, v in b.classes.items()}, **{k: v.label for k, v in b.properties.items()}}
        for group in d.values():
            for x in group:
                x["kind"] = "class" if x["id"] in b.classes else "property"
                x["impact"] = of(x["id"])
        people: Counter[str] = Counter()
        inside = frm == "0.0.0"
        for r in st.rows(S.oplog, S.oplog.c.layer == "tbox", order=S.oplog.c.seq):
            if inside and r["version"] != frm:
                people[r["author"] if r["author_kind"] == "human" else "Agents"] += 1
            if r["version"] == frm:
                inside = True
            if r["version"] == b.version_str and not inside:
                break
        touched_ents = sum(x["impact"]["entities"] for g in ("changed", "removed") for x in d[g])
        touched_facts = sum(x["impact"]["facts"] for g in ("changed", "removed") for x in d[g])
        return {**d, "from": frm, "to": b.version_str, "names": names, "people": dict(people),
                "summary": {"added": len(d["added"]), "changed": len(d["changed"]), "removed": len(d["removed"]),
                            "classes": [len(a.active_classes()), len(b.active_classes())],
                            "properties": [len(a.active_properties()), len(b.active_properties())],
                            "entities_touched": touched_ents, "facts_touched": touched_facts}}

    # ---- quality ----------------------------------------------------------------------------------
    def _quality_es(self, v: Any) -> dict[str, Any]:
        """The quality page with every count over facts, entities and sources taken from Elasticsearch aggregations."""
        st, n = self.st, v.quality()
        o = st.ontology()
        own = self.owner_map(o)
        review = {e["id"]: e["review"] for e in self.svc.ontology_view()["classes"]}
        size = lambda c: sum(n["facts_by_class"].get(c.id, {}).values()) + sum(n["entities_by_class"].get(c.id, {}).values())  # noqa: E731
        classes = [{"id": c.id, "label": c.label, "owner": own.get(c.id), "entities": n["entities_by_class"].get(c.id, {}),
                    "facts": n["facts_by_class"].get(c.id, {}), "review": review.get(c.id, "UNREVIEWED")}
                   for c in sorted(o.active_classes(), key=lambda c: -size(c))]
        bands = n["bands"]
        kept, wrong = sum(b["kept"] for b in bands), sum(b["wrong"] for b in bands)
        props = [{"id": pid, "label": o.properties[pid].label if pid in o.properties else pid, "kept": c["kept"], "wrong": c["wrong"],
                  "unreviewed": c["unreviewed"], "precision": round(c["kept"] / (c["kept"] + c["wrong"]), 2) if c["kept"] + c["wrong"] else None}
                 for pid, c in n["by_prop"].items()]
        props.sort(key=lambda p: (p["precision"] is None, p["precision"] if p["precision"] is not None else 1, -p["wrong"]))
        days = [(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=i)).date().isoformat() for i in range(13, -1, -1)]
        work: dict[str, Counter[str]] = defaultdict(Counter)
        for who, day in self._actions(days[0]):
            work[day][who] += 1
        people = sorted({p for c in work.values() for p in c}, key=lambda p: -sum(work[d][p] for d in days))

        def els(rows: list[Any]) -> list[dict[str, str]]:
            return [{"id": x.id, "label": x.label} for x in sorted(rows, key=lambda x: x.label)][:40]

        gaps: list[dict[str, Any]] = [
            {"key": "class_no_definition", "label": "Classes without a definition", "items": els([c for c in o.active_classes() if not c.definition]), "to": "#/glossary?missing=1"},
            {"key": "property_no_definition", "label": "Properties without a definition", "items": els([p for p in o.active_properties() if not p.definition]), "to": "#/glossary?missing=1&kind=property"},
            {"key": "class_no_owner", "label": "Classes nobody owns", "items": els([c for c in o.active_classes() if c.id not in own]), "to": "#/team"},
            {"key": "class_empty", "label": "Classes with no entities", "items": els([c for c in o.active_classes() if not n["instances_by_path"].get(c.id)]), "to": "#/ontology"},
            {"key": "property_unused", "label": "Properties with no facts", "items": els([p for p in o.active_properties() if p.id not in n["used_props"]]), "to": "#/ontology"},
            {"key": "entity_no_facts", "label": "Entities with no facts", **n["entity_no_facts"], "to": "#/entities?sort=facts"},
            {"key": "fact_no_source", "label": "Agent facts without a source quote", "items": [], "n": n["no_source"], "to": "#/facts"},
            {"key": "source_no_facts", "label": "Sources that produced no facts", **n["source_no_facts"], "to": "#/sources"},
        ]
        for g in gaps:
            g["n"] = g.get("n") or len(g["items"])
        con = self.conflicts()
        return {"headline": {"facts": n["live"], "facts_looked_at": n["live"] - n["live_review"].get("UNREVIEWED", 0), "entities": n["entities"],
                             "entities_looked_at": n["entities"] - n["entity_review"].get("UNREVIEWED", 0),
                             "checked": kept + wrong, "precision": round(kept / (kept + wrong), 3) if kept + wrong else None,
                             "median_confidence": n["median_confidence"],
                             "definitions": [sum(1 for x in [*o.active_classes(), *o.active_properties()] if x.definition), len(o.active_classes()) + len(o.active_properties())],
                             "owned": [sum(1 for c in o.active_classes() if c.id in own), len(o.active_classes())],
                             "conflicts": con["total"], "open_discussions": st.count(comments, comments.c.id == comments.c.thread_id, comments.c.resolved == False),  # noqa: E712
                             "open_proposals": st.count(proposals, proposals.c.status == "open")},
                "classes": classes, "bands": bands, "properties": props[:12],
                "throughput": {"days": days, "people": people[:6], "counts": {d: dict(work[d]) for d in days}}, "gaps": gaps, "conflicts": con["counts"]}

    def quality(self) -> dict[str, Any]:
        if (v := self.ex._es()) is not None:
            return self._quality_es(v)
        st, ctx = self.st, self.ex._ctx()
        o, tags, ents = ctx["o"], ctx["tags"], ctx["ents"]
        own = self.owner_map(o)
        all_facts = st.rows(S.assertions)
        live = [a for a in all_facts if a["status"] in LIVE_FACT_STATES]
        per: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: {"entities": Counter(), "facts": Counter()})
        with_facts: set[str] = set()
        for e in ents.values():
            if e["status"] == "active":
                per[e["class_id"]]["entities"][st.tag_of(e, tags)] += 1
        for a in live:
            s = self.ex._resolve(ents, a["subject_id"])
            with_facts.update(x for x in (a["subject_id"], a["object_id"]) if x)
            if s:
                per[s["class_id"]]["facts"][st.tag_of(a, tags)] += 1
        classes = []
        for c in sorted(o.active_classes(), key=lambda c: -(sum(per[c.id]["facts"].values()) + sum(per[c.id]["entities"].values()))):
            classes.append({"id": c.id, "label": c.label, "owner": own.get(c.id), "entities": dict(per[c.id]["entities"]), "facts": dict(per[c.id]["facts"]),
                            "review": tags.get(c.id) or ("REVIEWED" if c.origin in ("human", "seed") else "UNREVIEWED")})
        # what people decided about the agents' facts, by how sure the agents were
        bands = [{"lo": lo / 10, "hi": (lo + 1) / 10, "total": 0, "kept": 0, "wrong": 0, "unreviewed": 0} for lo in range(3, 10)]
        by_prop: dict[str, Counter[str]] = defaultdict(Counter)
        for a in all_facts:
            if a["origin"] != "agent" or a["status"] in ("superseded", "retracted"):
                continue
            tag = st.tag_of(a, tags)
            outcome = "kept" if tag == "ACCEPTED" else "wrong" if tag == "REJECTED" else "unreviewed"
            conf = a["confidence"] if a["confidence"] is not None else 0.5
            b = bands[max(0, min(6, int(conf * 10) - 3))]
            b["total"] += 1
            b[outcome] += 1
            by_prop[a["property_id"]][outcome] += 1
        kept, wrong = sum(b["kept"] for b in bands), sum(b["wrong"] for b in bands)
        props = [{"id": pid, "label": o.properties[pid].label if pid in o.properties else pid, "kept": c["kept"], "wrong": c["wrong"],
                  "unreviewed": c["unreviewed"], "precision": round(c["kept"] / (c["kept"] + c["wrong"]), 2) if c["kept"] + c["wrong"] else None}
                 for pid, c in by_prop.items()]
        props.sort(key=lambda p: (p["precision"] is None, p["precision"] if p["precision"] is not None else 1, -p["wrong"]))
        days = [(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=i)).date().isoformat() for i in range(13, -1, -1)]
        work: dict[str, Counter[str]] = defaultdict(Counter)
        for who, day in self._actions(days[0]):
            work[day][who] += 1
        people = sorted({p for c in work.values() for p in c}, key=lambda p: -sum(work[d][p] for d in days))
        with st.engine.connect() as c:
            has_ev = {r[0] for r in c.execute(sa.select(S.evidence.c.target_id).distinct())}
            doc_ev = {r[0] for r in c.execute(sa.select(S.evidence.c.doc_id).distinct())}
        used_props = {a["property_id"] for a in live}
        inst = Counter(e["class_id"] for e in ents.values() if e["status"] == "active")
        docs = [d for d in st.rows(S.documents) if d["status"] != "superseded"]

        def els(rows: list[Any]) -> list[dict[str, str]]:
            return [{"id": x.id, "label": x.label} for x in sorted(rows, key=lambda x: x.label)][:40]

        active_ents = [e for e in ents.values() if e["status"] == "active"]
        gaps = [
            {"key": "class_no_definition", "label": "Classes without a definition", "n": 0, "items": els([c for c in o.active_classes() if not c.definition]), "to": "#/glossary?missing=1"},
            {"key": "property_no_definition", "label": "Properties without a definition", "items": els([p for p in o.active_properties() if not p.definition]), "to": "#/glossary?missing=1&kind=property"},
            {"key": "class_no_owner", "label": "Classes nobody owns", "items": els([c for c in o.active_classes() if c.id not in own]), "to": "#/team"},
            {"key": "class_empty", "label": "Classes with no entities", "items": els([c for c in o.active_classes() if not sum(inst.get(x, 0) for x in [c.id, *o.descendants(c.id)])]), "to": "#/ontology"},
            {"key": "property_unused", "label": "Properties with no facts", "items": els([p for p in o.active_properties() if p.id not in used_props]), "to": "#/ontology"},
            {"key": "entity_no_facts", "label": "Entities with no facts", "items": [{"id": e["id"], "label": e["name"]} for e in active_ents if e["id"] not in with_facts][:40],
             "n": sum(1 for e in active_ents if e["id"] not in with_facts), "to": "#/entities?sort=facts"},
            {"key": "fact_no_source", "label": "Agent facts without a source quote", "items": [], "n": sum(1 for a in live if a["origin"] == "agent" and a["id"] not in has_ev), "to": "#/facts"},
            {"key": "source_no_facts", "label": "Sources that produced no facts", "items": [{"id": d["id"], "label": d["title"] or d["source_ref"]} for d in docs if d["id"] not in doc_ev][:40],
             "n": sum(1 for d in docs if d["id"] not in doc_ev), "to": "#/sources"},
        ]
        for g in gaps:
            g["n"] = g.get("n") or len(g["items"])
        looked = sum(1 for a in live if st.tag_of(a, tags) != "UNREVIEWED")
        confs = sorted(a["confidence"] for a in live if a["origin"] == "agent" and a["confidence"] is not None)
        con = self.conflicts()
        return {"headline": {"facts": len(live), "facts_looked_at": looked, "entities": len(active_ents),
                             "entities_looked_at": sum(1 for e in active_ents if st.tag_of(e, tags) != "UNREVIEWED"),
                             "checked": kept + wrong, "precision": round(kept / (kept + wrong), 3) if kept + wrong else None,
                             "median_confidence": confs[len(confs) // 2] if confs else None,
                             "definitions": [sum(1 for x in [*o.active_classes(), *o.active_properties()] if x.definition), len(o.active_classes()) + len(o.active_properties())],
                             "owned": [sum(1 for c in o.active_classes() if c.id in own), len(o.active_classes())],
                             "conflicts": con["total"], "open_discussions": st.count(comments, comments.c.id == comments.c.thread_id, comments.c.resolved == False),  # noqa: E712
                             "open_proposals": st.count(proposals, proposals.c.status == "open")},
                "classes": classes, "bands": bands, "properties": props[:12],
                "throughput": {"days": days, "people": people[:6], "counts": {d: dict(work[d]) for d in days}}, "gaps": gaps, "conflicts": con["counts"]}

    # ---- saved views -------------------------------------------------------------------------------
    def views(self, actor: str) -> list[dict[str, Any]]:
        return [v for v in self.st.rows(saved_views, order=saved_views.c.name) if v["shared"] or v["owner"] == actor]

    def save_view(self, body: ViewIn, actor: str) -> dict[str, Any]:
        if not body.name.strip():
            raise ValueError("give the view a name")
        q = {k: v for k, v in body.query.items() if v not in ("", None) and k != "offset"}
        return {"id": self.st.insert(saved_views, name=body.name.strip(), view=body.view, query=q, owner=actor, shared=body.shared)}

    def delete_view(self, vid: str, actor: str) -> dict[str, Any]:
        v = self.st.get(saved_views, vid)
        if v is None:
            raise KeyError(vid)
        if v["owner"] != actor and not self.me(actor)["can"]["steward"]:
            raise PermissionError("only its owner or a steward can delete a shared view")
        with self.st.acting("human", actor, "delete saved view"):
            self.st.delete(saved_views, saved_views.c.id == vid)
        return {"deleted": vid}

    # ---- proposals ---------------------------------------------------------------------------------
    def _resolve_ops(self, ops: list[dict[str, Any]], o: Any) -> tuple[list[dict[str, Any]], list[str]]:
        """Labels to ids, ids for new elements, and a dry run. Returns (ops that would apply, problems)."""
        ready, problems = [], []
        for op in copy.deepcopy(ops):
            bad = False
            for f in ("target", "source", "parent", "a", "b", "domain", "range"):
                v = op.get(f)
                if not isinstance(v, str) or v in o.classes or v in o.properties or (f == "range" and op.get("kind") == "data"):
                    continue
                el = o.find_class(v) or (o.find_property(v) if f != "range" else None)
                if el is None:
                    if f == "range" and op.get("op") == "set_domain_range":
                        continue
                    problems.append(f"nothing in the ontology is called “{v}”")
                    bad = True
                    break
                op[f] = el.id
            if bad:
                continue
            if op.get("op") in ("add_class", "add_property"):
                op.setdefault("id", new_id("cls" if op["op"] == "add_class" else "prp"))
            for part in op.get("into", []):
                part.setdefault("id", new_id("cls"))
            ready.append(op)
        sim, valid = o.copy(), []
        for op in ready:
            try:
                apply_op(sim, copy.deepcopy(op), "human")
                valid.append(op)
            except (OpError, KeyError, TypeError) as e:
                problems.append(str(e))
        return valid, problems

    def _preview(self, ops: list[dict[str, Any]], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        ctx = ctx or self.ex._ctx()
        o = ctx["o"]
        sim, problems = o.copy(), []
        new_names = {op["id"]: op.get("label", "") for op in ops if op.get("id")}
        base = self.ex._label(ctx)

        def lab(x: Any) -> str:
            got = base(x)
            return new_names.get(x, got) if got == x and isinstance(x, str) else got

        lines = []
        for op in ops:
            ok = True
            try:
                apply_op(sim, copy.deepcopy(op), "human")
            except (OpError, KeyError, TypeError) as e:
                ok = False
                problems.append(str(e))
            lines.append({"text": describe_op(op, lab), "op": op, "applies": ok})
        d = diff(o, sim)
        of = self._impact(ctx)
        ids = {i for op in ops for i in touched(op) if o.get(i) is not None}
        imp = [of(i) for i in ids]
        names = {**{k: v.label for k, v in sim.classes.items()}, **{k: v.label for k, v in sim.properties.items()}}
        return {"lines": lines, "diff": d, "problems": problems, "names": names,
                "impact": {"entities": sum(i["entities"] for i in imp), "facts": sum(i["facts"] for i in imp)},
                "locked": [lab(i) for i in ids if getattr(o.get(i), "locked", False)]}

    def draft(self, body: DraftIn) -> dict[str, Any]:
        o = self.st.ontology()
        ops = list(body.ops)
        if body.message.strip():
            if self.svc.backend is None:
                raise RuntimeError("drafting from plain words needs a backend")
            ops += [dict(x) for x in self.svc.backend.curate(body.message, o.to_dict())]
        valid, problems = self._resolve_ops(ops, o)
        if not valid and not problems:
            problems = ["No edit was recognised. Name the classes or properties as they appear in the ontology."]
        return {"ops": valid, **{**self._preview(valid), "problems": problems}}

    def propose(self, body: ProposalIn, actor: str) -> dict[str, Any]:
        st = self.st
        o = st.ontology()
        valid, problems = self._resolve_ops(body.ops, o)
        if not body.title.strip() or not valid:
            raise ValueError(problems[0] if problems else "a proposal needs a title and at least one change")
        pid = st.insert(proposals, id=new_id("tea"), title=body.title.strip(), rationale=body.rationale.strip(), ops=valid, status="open",
                        author=actor, base_version=o.version_str, votes={})
        link = f"#/proposals/{pid}"
        self.event("proposal", actor, f"proposed “{body.title.strip()}”", link, pid)
        own = self.owner_map(o)
        tell = {own[i] for op in valid for i in touched(op) if i in own}
        tell |= {m["name"] for m in st.rows(members, members.c.active == True) if RANK[m["role"]] >= 2}  # noqa: E712
        for m in tell:
            self.notify(m, "proposal", f"{actor} proposed “{body.title.strip()}”", link, actor)
        return {"id": pid, "problems": problems}

    def proposals_list(self, status: str = "") -> list[dict[str, Any]]:
        w = [proposals.c.status == status] if status else []
        talk = Counter(c["target_id"] for c in self.st.rows(comments, comments.c.target_kind == "proposal"))
        return [{**{k: p[k] for k in ("id", "title", "status", "author", "created_at", "decided_by", "decided_at", "version_after", "base_version")},
                 "changes": len(p["ops"] or []), "approvals": sum(1 for v in (p["votes"] or {}).values() if v == "approve"),
                 "objections": sum(1 for v in (p["votes"] or {}).values() if v == "changes"), "comments": talk.get(p["id"], 0)}
                for p in self.st.rows(proposals, *w, order=proposals.c.created_at.desc(), limit=200)]

    def proposal(self, pid: str) -> dict[str, Any]:
        p = self.st.get(proposals, pid)
        if p is None:
            raise KeyError(pid)
        ctx = self.ex._ctx()
        out = {**p, "votes": [{"member": k, "vote": v} for k, v in sorted((p["votes"] or {}).items())]}
        if p["status"] == "open":
            out["preview"] = self._preview(p["ops"], ctx)
            out["moved_on"] = p["base_version"] != ctx["o"].version_str
        else:
            names = {op["id"]: op.get("label", "") for op in p["ops"] if op.get("id")}
            base = self.ex._label(ctx)
            out["preview"] = {"lines": [{"text": describe_op(op, lambda x: names.get(x, base(x)) if isinstance(x, str) and base(x) == x else base(x)),
                                         "op": op, "applies": True} for op in p["ops"]], "problems": [], "diff": None, "impact": None, "locked": []}
        return out

    def vote(self, pid: str, vote: str, actor: str) -> dict[str, Any]:
        p = self.st.get(proposals, pid)
        if p is None:
            raise KeyError(pid)
        if p["status"] != "open" or vote not in ("approve", "changes", "none"):
            raise ValueError("this proposal is closed" if p["status"] != "open" else "vote approve, changes or none")
        votes = dict(p["votes"] or {})
        votes.pop(actor, None)
        if vote != "none":
            votes[actor] = vote
        self.st.update(proposals, proposals.c.id == pid, votes=votes)
        if vote != "none":
            say = "approved" if vote == "approve" else "asked for changes to"
            self.event("vote", actor, f"{say} “{p['title']}”", f"#/proposals/{pid}", pid)
            self.notify(p["author"], "vote", f"{actor} {say} your proposal “{p['title']}”", f"#/proposals/{pid}", actor)
        return {"id": pid, "votes": votes}

    def decide(self, pid: str, action: str, note: str, actor: str) -> dict[str, Any]:
        st = self.st
        p = st.get(proposals, pid)
        if p is None:
            raise KeyError(pid)
        if p["status"] != "open":
            raise ValueError(f"this proposal is already {p['status']}")
        link = f"#/proposals/{pid}"
        if action == "withdraw":
            if p["author"] != actor:
                raise PermissionError("only its author can withdraw a proposal")
            st.update(proposals, proposals.c.id == pid, status="withdrawn", decided_by=actor, decided_at=S.now(), decision_note=note)
            self.event("proposal", actor, f"withdrew “{p['title']}”", link, pid)
            return {"id": pid, "status": "withdrawn"}
        if action == "decline":
            st.update(proposals, proposals.c.id == pid, status="declined", decided_by=actor, decided_at=S.now(), decision_note=note)
            self.event("proposal", actor, f"declined “{p['title']}”", link, pid)
            self.notify(p["author"], "proposal", f"{actor} declined your proposal “{p['title']}”" + (f": {note}" if note else ""), link, actor)
            return {"id": pid, "status": "declined"}
        res = self.svc.review.human_ops(copy.deepcopy(p["ops"]), actor, f"Proposal “{p['title']}” by {p['author']}")
        if not res["applied"]:
            raise ValueError("none of the changes apply any more: " + "; ".join(f["error"] for f in res["failed"]))
        st.update(proposals, proposals.c.id == pid, status="applied", decided_by=actor, decided_at=S.now(), decision_note=note,
                  changeset_id=res["changeset_id"], version_after=res["version"])
        self.event("proposal", actor, f"applied “{p['title']}” as version {res['version']}", link, pid)
        self.notify(p["author"], "proposal", f"{actor} applied your proposal “{p['title']}”. The ontology is now version {res['version']}", link, actor)
        return {"id": pid, "status": "applied", "version": res["version"], "applied": res["applied"], "failed": res["failed"]}

    # ---- glossary and export -----------------------------------------------------------------------
    def glossary(self) -> list[dict[str, Any]]:
        ctx = self.ex._ctx()
        o, tags = ctx["o"], ctx["tags"]
        own = self.owner_map(o)
        inst = Counter(e["class_id"] for e in ctx["ents"].values() if e["status"] == "active")
        facts = Counter(a["property_id"] for a in self.st.rows(S.assertions, S.assertions.c.status.in_(LIVE_FACT_STATES)))
        talk = self.marks()
        out = []
        for el in [*o.active_classes(), *o.active_properties()]:
            is_class = el.__class__.__name__ == "ClassDef"
            lab = lambda x: o.classes[x].label if x in o.classes else x  # noqa: E731
            out.append({"id": el.id, "kind": "class" if is_class else "property", "label": el.label, "definition": el.definition, "aliases": el.aliases,
                        "examples": getattr(el, "examples", []) or [], "owner": own.get(el.id), "locked": el.locked,
                        "review": tags.get(el.id) or ("REVIEWED" if el.origin in ("human", "seed") else "UNREVIEWED"),
                        "uses": inst.get(el.id, 0) if is_class else facts.get(el.id, 0), "open": talk.get(el.id, {}).get("open", 0),
                        "context": (f"a kind of {lab(el.parent)}" if el.parent else "top-level class") if is_class  # type: ignore[union-attr]
                        else f"{lab(el.domain)} to {lab(el.range)}, {'one value' if el.cardinality == 'one' else 'many values'}"})  # type: ignore[union-attr]
        return sorted(out, key=lambda t: t["label"].lower())

    def export(self, what: str, fmt: str, params: dict[str, Any]) -> tuple[str, str, str]:
        """(text, media type, file name). Lists honour the same filters as the screen they are exported from."""
        rows: list[dict[str, Any]]
        if what == "glossary":
            terms = self.glossary()
            if fmt == "md":
                lines = [f"# Glossary\n\nOntology version {self.st.ontology().version_str}, {len(terms)} terms.\n"]
                for t in terms:
                    lines.append(f"## {t['label']}\n\n*{t['kind']}, {t['context']}*\n\n{t['definition'] or '_No definition yet._'}\n")
                    if t["aliases"]:
                        lines.append(f"Also called: {', '.join(t['aliases'])}\n")
                    if t["owner"]:
                        lines.append(f"Owner: {t['owner']}\n")
                return "\n".join(lines), "text/markdown", "glossary.md"
            rows = [{"term": t["label"], "kind": t["kind"], "context": t["context"], "definition": t["definition"], "also_called": "; ".join(t["aliases"]),
                     "owner": t["owner"] or "", "review": t["review"], "uses": t["uses"], "id": t["id"]} for t in terms]
        elif what == "entities":
            keep = {k: params[k] for k in ("q", "class_id", "review", "sort") if params.get(k)}
            talk = self.marks()
            rows = [{"name": e["name"], "class": e["class"], "also_called": "; ".join(e["aliases"]), "review": e["review"], "facts": e["facts"],
                     "sources": e["documents"], "assignee": talk.get(e["id"], {}).get("assignee", ""), "open_discussions": talk.get(e["id"], {}).get("open", 0),
                     "origin": e["origin"], "id": e["id"]} for e in self.ex.entities(**keep, limit=1_000_000)["items"]]
        elif what == "facts":
            keep = {k: params[k] for k in ("q", "review", "state", "property_id", "class_id", "entity_id", "doc_id", "sort") if params.get(k)}
            for k in ("min_conf", "max_conf"):
                if params.get(k) not in (None, ""):
                    keep[k] = float(params[k])
            if params.get("flagged") in ("true", "1", True):
                keep["flagged"] = True
            talk = self.marks()
            rows = []
            for f in self.ex.facts(**keep, limit=1_000_000)["items"]:
                ev = (f.get("evidence") or [{}])[0] if f.get("evidence") else {}
                rows.append({"subject": (f["subject"] or {}).get("name", ""), "subject_class": (f["subject"] or {}).get("class", ""),
                             "property": f["property"]["label"], "object": (f["object"] or {}).get("name", ""), "value": "" if f["object"] else f["value"],
                             "statement": f["assertion_status"], "confidence": f["confidence"], "review": f["review"], "state": f["state"],
                             "origin": f["origin"], "valid_from": f["valid_from"] or "", "sources": f.get("evidence_count", 0),
                             "quote": ev.get("quote", ""), "source": ev.get("doc_title", ""), "assignee": talk.get(f["id"], {}).get("assignee", ""), "id": f["id"]})
        else:
            raise KeyError(what)
        if fmt == "jsonl":
            return "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows) + "\n", "application/x-ndjson", f"{what}.jsonl"
        if fmt != "csv":
            raise ValueError("format is csv, jsonl" + (" or md" if what == "glossary" else ""))
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(rows[0]) if rows else ["id"])
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue(), "text/csv", f"{what}.csv"


# ---- the gate: identity, roles, stale edits -------------------------------------------------------------
class TeamGate:
    """ASGI middleware in front of every route.

    It works out who is acting (a personal token in members mode, the declared name otherwise), refuses a write
    the person's role does not allow, refuses a write over something another person changed since the caller
    last loaded it (unless forced), and stamps the member's name on the write so the audit log cannot be
    signed with someone else's.
    """
    OPEN = ("/app/", "/docs", "/openapi.json", "/redoc", "/health", "/classic")

    def __init__(self, app: Any, team: Team):
        self.app, self.team = app, team

    @staticmethod
    async def _reply(send: Any, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]})
        await send({"type": "http.response.body", "body": raw})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path == "/" or path.startswith(self.OPEN):
            return await self.app(scope, receive, send)
        team, method = self.team, scope["method"]
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        api_token = team.svc.settings.api_token
        bearer = headers.get("authorization", "")[7:] if headers.get("authorization", "").startswith("Bearer ") else ""
        member, enforce = None, False
        if team.mode == "members":
            member = team.member_by_token(bearer)
            service = bool(api_token) and bearer == api_token  # the deployment token is the service account
            if member is None and not service and (team.has_members() or api_token):
                return await self._reply(send, 401, {"detail": "A personal access token is required. Ask an admin of this workbench for one."})
            enforce = member is not None
            if member is not None and api_token:
                headers["authorization"] = f"Bearer {api_token}"
        else:
            member = team.member(unquote(headers.get("x-ontosvc-actor", "")))
            enforce = member is not None
        actor = member["name"] if member else unquote(headers.get("x-ontosvc-actor", "")) or ""
        headers["x-ontosvc-actor"] = quote(actor)

        if method in ("GET", "HEAD", "OPTIONS"):
            scope = {**scope, "headers": [(k.encode(), v.encode("latin-1")) for k, v in headers.items()]}

            async def stamped(msg: dict[str, Any]) -> None:
                if msg["type"] == "http.response.start":
                    msg = {**msg, "headers": [*msg.get("headers", []), (b"x-ontosvc-now", S.now().encode())]}
                await send(msg)

            return await self.app(scope, receive, stamped)

        chunks, more = [], True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        raw = b"".join(chunks)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        first_member = path == "/ui/team/members" and not team.has_members()
        if enforce and not first_member:
            need = required_role(path, data)
            if RANK[member["role"]] < RANK[need]:  # type: ignore[index]
                return await self._reply(send, 403, {"detail": f"This needs the {need} role. You are a {member['role']}: "  # type: ignore[index]
                                                               f"{'propose the change instead, or ' if need == 'steward' else ''}ask an admin to change your role."})
        targets = write_targets(path, data) if not path.startswith("/ui/team/") and not path.startswith("/runs") else set()
        seen = headers.get("x-ontosvc-seen", "")
        if seen and targets and headers.get("x-ontosvc-force") != "1" and actor:
            clash = team.stale(targets, seen, actor)
            if clash:
                return await self._reply(send, 409, {"detail": f"{clash['by']} changed this while you had it open.", "conflict": clash})
        if member is not None:
            if isinstance(data, dict):
                changed = False
                if "reviewer" in data or not path.startswith("/ui/team/"):
                    data["reviewer"], changed = actor, True
                for it in data.get("items") or []:
                    if isinstance(it, dict) and "kind" in it and "review" in it:
                        it["reviewer"], changed = actor, True
                if changed:
                    raw = json.dumps(data).encode()
                    headers["content-length"] = str(len(raw))
            qs = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            if any(k == "reviewer" for k, _ in qs) or re.search(r"/(revert|apply)$|^/ontology/pin/|/retype$", path):
                qs = [(k, v) for k, v in qs if k != "reviewer"] + [("reviewer", actor)]
                scope = {**scope, "query_string": urlencode(qs).encode()}
        scope = {**scope, "headers": [(k.encode(), v.encode("latin-1")) for k, v in headers.items()]}
        sent = False

        async def replay() -> dict[str, Any]:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}

        status = {"code": 500}

        async def watch(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
            await send(msg)

        await self.app(scope, replay, watch)
        if status["code"] < 300 and targets and actor:
            try:
                team.after_write(actor, targets)
            except Exception:  # noqa: BLE001  a missed notification must never fail the write it follows
                pass


def install(app: Any, svc: Service, dep: list[Any]) -> Team:
    """Mount the team routes and put the gate in front of the whole API."""
    team = Team(svc)
    app.include_router(build_router(team, dep))
    app.add_middleware(TeamGate, team=team)
    app.state.team = team
    return team


def build_router(team: Team, dep: list[Any]) -> APIRouter:
    r = APIRouter(prefix="/ui/team", dependencies=dep, tags=["team"])

    def who(request: Request) -> str:
        return unquote(request.headers.get("x-ontosvc-actor", "")) or "reviewer"

    def guard(fn: Any, *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise HTTPException(404, f"not found: {e}") from e
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except (ValueError, OpError, RuntimeError) as e:
            raise HTTPException(409 if isinstance(e, OpError) else 400, str(e)) from e

    @r.get("/me")
    def me(request: Request) -> dict[str, Any]:
        return team.me(who(request))

    @r.post("/pulse")
    def pulse(body: PulseIn, request: Request) -> dict[str, Any]:
        return team.pulse(who(request), body.route)

    @r.get("/members")
    def members_() -> list[dict[str, Any]]:
        return team.members_view()

    @r.post("/members", status_code=201)
    def add_member(body: MemberIn, request: Request) -> dict[str, Any]:
        return guard(team.add_member, body, who(request))

    @r.patch("/members/{mid}")
    def patch_member(mid: str, body: MemberPatch, request: Request) -> dict[str, Any]:
        return guard(team.patch_member, mid, body, who(request))

    @r.post("/members/{mid}/token")
    def rotate(mid: str) -> dict[str, Any]:
        return guard(team.rotate_token, mid)

    @r.get("/marks")
    def marks() -> dict[str, dict[str, Any]]:
        return team.marks()

    @r.get("/comments")
    def threads(target_id: str) -> list[dict[str, Any]]:
        return team.threads(target_id)

    @r.post("/comments", status_code=201)
    def comment(body: CommentIn, request: Request) -> dict[str, Any]:
        return guard(team.comment, body, who(request))

    @r.post("/comments/{thread_id}/resolve")
    def resolve(thread_id: str, body: ResolveIn, request: Request) -> dict[str, Any]:
        return guard(team.resolve, thread_id, body.resolved, who(request))

    @r.get("/discussions")
    def discussions(request: Request, state: str = "open", who_: str = "") -> dict[str, Any]:
        return team.discussions(state, who_, who(request))

    @r.post("/assign")
    def assign(body: AssignIn, request: Request) -> dict[str, Any]:
        return guard(team.assign, body, who(request))

    @r.post("/assign/{target_id}/done")
    def finish(target_id: str, request: Request) -> dict[str, Any]:
        return team.finish(target_id, who(request))

    @r.post("/owners")
    def owner(body: OwnerIn, request: Request) -> dict[str, Any]:
        return guard(team.set_owner, body, who(request))

    @r.get("/inbox")
    def inbox(request: Request) -> dict[str, Any]:
        return team.inbox(who(request))

    @r.post("/notifications/read")
    def read(body: ReadIn, request: Request) -> dict[str, Any]:
        return team.read(who(request), body.ids)

    @r.get("/activity")
    def activity(member: str = "", kind: str = "", limit: int = 80) -> dict[str, Any]:
        return team.activity(member, kind, min(limit, 300))

    @r.get("/queue")
    def queue(request: Request, scope: str = "all", kind: str = "", offset: int = 0, limit: int = 25, order: str = "active") -> dict[str, Any]:
        return team.work_queue(who(request), scope, kind, offset, min(limit, 200), order)

    @r.get("/conflicts")
    def conflicts() -> dict[str, Any]:
        return team.conflicts()

    @r.get("/compare")
    def compare(frm: str, to: str | None = None) -> dict[str, Any]:
        return guard(team.compare, frm, to)

    @r.get("/quality")
    def quality() -> dict[str, Any]:
        return team.quality()

    @r.get("/views")
    def views(request: Request) -> list[dict[str, Any]]:
        return team.views(who(request))

    @r.post("/views", status_code=201)
    def save_view(body: ViewIn, request: Request) -> dict[str, Any]:
        return guard(team.save_view, body, who(request))

    @r.delete("/views/{vid}")
    def delete_view(vid: str, request: Request) -> dict[str, Any]:
        return guard(team.delete_view, vid, who(request))

    @r.get("/proposals")
    def proposals_(status: str = "") -> list[dict[str, Any]]:
        return team.proposals_list(status)

    @r.post("/proposals/draft")
    def draft(body: DraftIn) -> dict[str, Any]:
        return guard(team.draft, body)

    @r.post("/proposals", status_code=201)
    def propose(body: ProposalIn, request: Request) -> dict[str, Any]:
        return guard(team.propose, body, who(request))

    @r.get("/proposals/{pid}")
    def proposal(pid: str) -> dict[str, Any]:
        return guard(team.proposal, pid)

    @r.post("/proposals/{pid}/vote")
    def vote(pid: str, body: VoteIn, request: Request) -> dict[str, Any]:
        return guard(team.vote, pid, body.vote, who(request))

    @r.post("/proposals/{pid}/{action}")
    def decide(pid: str, action: str, body: DecideIn, request: Request) -> dict[str, Any]:
        if action not in ("apply", "decline", "withdraw"):
            raise HTTPException(404, "apply, decline or withdraw")
        return guard(team.decide, pid, action, body.note, who(request))

    @r.get("/glossary")
    def glossary() -> list[dict[str, Any]]:
        return team.glossary()

    @r.get("/export/{what}")
    def export(what: str, request: Request, format: str = "csv") -> Response:
        text, mime, name = guard(team.export, what, format, dict(request.query_params))
        return Response(text, media_type=mime, headers={"content-disposition": f'attachment; filename="{name}"'})

    return r


def seed_demo(svc: Service) -> None:
    """A small team with some work in flight, so the demo shows the collaboration features with content in them."""
    team = Team(svc)
    if team.has_members():
        return
    st = svc.store
    for name, role in (("George", "admin"), ("Maria Keller", "steward"), ("Tomás Ortiz", "curator"), ("Priya Nair", "curator"), ("Lena Fischer", "viewer")):
        team.add_member(MemberIn(name=name, role=role), "George")
    o = st.ontology()
    classes = sorted(o.active_classes(), key=lambda c: c.label)
    inst = Counter(e["class_id"] for e in st.active_entities())
    busy = sorted(classes, key=lambda c: -inst.get(c.id, 0))
    for c, who in zip(busy[:4], ("Maria Keller", "Tomás Ortiz", "Priya Nair", "Maria Keller")):
        team.set_owner(OwnerIn(target_id=c.id, owner=who), "George")
    ents = sorted(st.active_entities(), key=lambda e: e["name"])
    top = team.work_queue("George", limit=8)["items"]
    facts = [i for i in top if i["kind"] == "fact"]
    if facts:
        team.assign(AssignIn(items=[{"kind": "fact", "id": f["id"]} for f in facts[:3]], assignee="Tomás Ortiz", note="Please check these against the call"), "Maria Keller")
        t = team.comment(CommentIn(target_kind="fact", target_id=facts[0]["id"], body="The customer corrects this later in the same call. @[Tomás Ortiz] can you read the transcript to the end?"), "Maria Keller")
        team.comment(CommentIn(target_kind="fact", target_id=facts[0]["id"], thread_id=t["id"], body="Reading it now. I think the later value is the right one."), "Tomás Ortiz")
    if ents:
        e = max(ents, key=lambda e: len(e["aliases"] or []))
        team.assign(AssignIn(items=[{"kind": "entity", "id": e["id"]}], assignee="Priya Nair"), "Maria Keller")
        team.comment(CommentIn(target_kind="entity", target_id=e["id"], body="Are these aliases really the same thing? Two of them look like separate products to me. @[Priya Nair]"), "George")
    if busy:
        c = busy[0]
        t = team.comment(CommentIn(target_kind="class", target_id=c.id, body=f"The definition of “{c.label}” is one line. Does it include ones that are closed or cancelled? People in support will assume it does."), "Lena Fischer")
        team.comment(CommentIn(target_kind="class", target_id=c.id, thread_id=t["id"], body="It does. I will say so in the definition."), "Maria Keller")
        team.resolve(t["id"], True, "Maria Keller")
    small = [c for c in classes if c.parent is None and not c.locked and inst.get(c.id, 0) and c not in busy[:4]]
    if small:
        c = small[0]
        p = team.propose(ProposalIn(title=f"Call “{c.label}” by the name the support team uses", rationale="Support and sales use different words for this. "
                                    "The wiki pages say the longer form, and new joiners keep asking what the short one means.",
                                    ops=[{"op": "rename", "target": c.id, "label": f"customer {c.label}"},
                                         {"op": "set_definition", "target": c.id, "definition": (c.definition or f"A {c.label}.").rstrip(".") + ", as the support team uses the term."}]), "Lena Fischer")
        team.vote(p["id"], "approve", "Tomás Ortiz")
        team.comment(CommentIn(target_kind="proposal", target_id=p["id"], body="Fine with the rename. Could we keep the old name as an alias so saved queries keep working?"), "Priya Nair")
    team.save_view(ViewIn(name="Low confidence, not yet reviewed", view="facts", query={"review": "UNREVIEWED", "conf": "low", "sort": "confidence"}, shared=True), "Maria Keller")
    team.save_view(ViewIn(name="Entities with the most facts to check", view="entities", query={"review": "UNREVIEWED", "sort": "facts"}, shared=True), "Maria Keller")

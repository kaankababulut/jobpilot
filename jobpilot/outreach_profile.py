"""The outreach profile: the owner's skills, languages, facts and projects, written by hand in outreach_profile.json
(git-ignored; outreach_profile.example.json shows the shape). It is the truth the honesty check compares every
draft against, so it is validated strictly: a skill a project claims must be a listed skill, an alias must point
at one, and every string has a length cap so a bloated file can't blow up the prompts it is pasted into."""
import json
import os
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StringConstraints, field_validator, model_validator

EXAMPLE = "outreach_profile.example.json"
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")  # used with fullmatch


def _text(max_length: int):
    # strip first, so "   " counts as blank and fails min_length
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length)]


Skill = _text(60)


class _Strict(BaseModel):
    # forbid: a typo like "sumary_en" must fail, not silently drop a summary the drafts would then lack
    model_config = ConfigDict(extra="forbid", frozen=True)


class Language(_Strict):
    name: _text(40)
    level: Literal["A1", "A2", "B1", "B2", "C1", "C2", "native"]
    evidence: _text(200)  # e.g. a certificate or "studied in English"; the honesty check may cite it


class Project(_Strict):
    id: _text(41)
    name: _text(100)
    summary_tr: _text(600)
    summary_en: _text(600)
    skills: list[Skill] = Field(default_factory=list, max_length=20)
    link: _text(300) | None = None

    @field_validator("id")
    @classmethod
    def _id_shape(cls, v: str) -> str:
        if not PROJECT_ID.fullmatch(v):
            raise ValueError(f"project id {v!r} must be lowercase letters, digits and '-', starting with a letter or digit")
        return v

    @field_validator("link")
    @classmethod
    def _http_link(cls, v: str | None) -> str | None:
        if v is not None:
            parts = urlsplit(v)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise ValueError(f"link {v!r} must be an http(s) URL")
        return v


class OutreachProfile(_Strict):
    version: Literal[1]
    skills: list[Skill] = Field(min_length=1, max_length=100)
    aliases: dict[Skill, Skill] = Field(default_factory=dict, max_length=100)
    languages: list[Language] = Field(default_factory=list, max_length=10)
    facts: list[_text(300)] = Field(default_factory=list, max_length=20)
    projects: list[Project] = Field(default_factory=list, max_length=20)
    _lookup: dict[str, str] = PrivateAttr(default_factory=dict)  # casefolded skill or alias -> canonical skill

    @model_validator(mode="after")
    def _cross_check(self) -> "OutreachProfile":
        canon: dict[str, str] = {}
        for s in self.skills:
            if s.casefold() in canon:
                raise ValueError(f"skill {s!r} is listed twice (skills are compared case-insensitively)")
            canon[s.casefold()] = s
        lookup = dict(canon)
        aliases: dict[str, str] = {}
        for alias, target in self.aliases.items():
            key = alias.casefold()
            if key in canon:  # "sql": "PostgreSQL" would quietly turn a real skill into another one
                raise ValueError(f"alias {alias!r} shadows the skill {canon[key]!r}")
            if key in lookup:
                raise ValueError(f"alias {alias!r} is listed twice (aliases are compared case-insensitively)")
            if target.casefold() not in canon:
                raise ValueError(f"alias {alias!r} points at {target!r}, which is not in skills")
            lookup[key] = aliases[alias] = canon[target.casefold()]
        ids: set[str] = set()
        projects = []
        for p in self.projects:
            if p.id in ids:  # ids are lowercase by shape, so this is already case-insensitive
                raise ValueError(f"project id {p.id!r} is used twice")
            ids.add(p.id)
            for s in p.skills:
                if s.casefold() not in canon:
                    raise ValueError(f"project {p.id!r} lists skill {s!r}, which is not in skills")
            # store the canonical spelling, so drafts and the honesty check see one name per skill
            projects.append(p.model_copy(update={"skills": [canon[s.casefold()] for s in p.skills]}))
        # frozen model: write the normalised fields straight into __dict__
        self.__dict__["aliases"], self.__dict__["projects"] = aliases, projects
        self._lookup = lookup
        return self

    def canonical_skill(self, name: str) -> str | None:
        """The listed skill a name means (any case, or an alias), or None if the profile doesn't claim it."""
        return self._lookup.get(name.strip().casefold())

    def project(self, project_id: str) -> Project | None:
        return next((p for p in self.projects if p.id == project_id), None)

    def all_skill_names(self) -> list[str]:
        """Every skill and alias, as written in the file: what the prompts may mention."""
        return [*self.skills, *self.aliases]


def load_profile(path: str) -> OutreachProfile:
    """Read and validate the profile. Raises FileNotFoundError (with how to start one) or a ValueError naming
    the problem (pydantic's ValidationError is a ValueError)."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        raise FileNotFoundError(f"no outreach profile at {path}; copy {EXAMPLE} to {os.path.basename(path)} "
                                "and fill in your own skills and projects") from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from None
    return OutreachProfile.model_validate(data)


def load_profile_from_config(cfg: dict) -> OutreachProfile:
    """The profile config.json's outreach.profile names (checked by outreach_settings, so a bad block fails closed)."""
    from jobpilot.llm import outreach_settings  # lazy: the profile itself needs no DB or LLM code
    return load_profile(outreach_settings(cfg).profile_path)

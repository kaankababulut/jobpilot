"""Tests for jobpilot.outreach_profile: the committed example validates, every rule fails with a clear message,
and the helpers resolve skills by case and alias. No network, no database."""
import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from jobpilot.outreach_profile import OutreachProfile, load_profile, load_profile_from_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "outreach_profile.example.json"


def example() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def base() -> dict:
    # small and fixed, so a rule test doesn't depend on what the example happens to contain
    return {"version": 1, "skills": ["Python", "SQL", "PostgreSQL"], "aliases": {"Postgres": "PostgreSQL"},
            "languages": [{"name": "English", "level": "C1", "evidence": "sample"}], "facts": ["A sample fact."],
            "projects": [{"id": "demo-api", "name": "Demo", "summary_tr": "Örnek.", "summary_en": "Sample.",
                          "skills": ["Python"], "link": "https://example.com/demo"}]}


def fails(data: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        OutreachProfile.model_validate(data)


def with_(**changes) -> dict:
    data = copy.deepcopy(base())
    data.update(changes)
    return data


def with_project(**changes) -> dict:
    data = base()
    data["projects"][0].update(changes)
    return data


# --- the example ---

def test_example_validates():
    p = load_profile(str(EXAMPLE))
    assert 6 <= len(p.skills) <= 8 and len(p.aliases) == 2 and len(p.facts) == 2 and len(p.projects) == 2
    assert {(l.name, l.level) for l in p.languages} == {("English", "C1"), ("Turkish", "native")}
    assert all(pr.summary_tr and pr.summary_en for pr in p.projects)


def test_example_is_fictional():
    assert "Example" in EXAMPLE.read_text(encoding="utf-8")


# --- validation rules ---

def test_version_must_be_1():
    fails(with_(version=2), "version")


def test_skills_must_not_be_empty_blank_or_duplicated():
    fails(with_(skills=[]), "skills")
    fails(with_(skills=["Python", "   "]), "skills")
    fails(with_(skills=["Python", "SQL", "PostgreSQL", "python"]), "'python' is listed twice")


def test_project_skill_must_be_listed():
    fails(with_project(skills=["Python", "Kubernetes"]), "'demo-api' lists skill 'Kubernetes', which is not in skills")


def test_project_skill_is_stored_in_canonical_spelling():
    p = OutreachProfile.model_validate(with_project(skills=["python", "POSTGRESQL"]))
    assert p.projects[0].skills == ["Python", "PostgreSQL"]


def test_alias_target_must_be_listed():
    fails(with_(aliases={"k8s": "Kubernetes"}), "alias 'k8s' points at 'Kubernetes', which is not in skills")


def test_alias_target_is_stored_in_canonical_spelling():
    p = OutreachProfile.model_validate(with_(aliases={"Postgres": "postgresql"}))
    assert p.aliases == {"Postgres": "PostgreSQL"}


def test_alias_must_not_shadow_a_skill():
    fails(with_(aliases={"sql": "PostgreSQL"}), "alias 'sql' shadows the skill 'SQL'")


def test_alias_must_not_repeat_in_another_case():
    fails(with_(aliases={"Postgres": "PostgreSQL", "postgres": "PostgreSQL"}), "'postgres' is listed twice")


def test_project_ids_must_be_unique():
    data = base()
    data["projects"].append(copy.deepcopy(data["projects"][0]))
    fails(data, "project id 'demo-api' is used twice")


def test_project_id_in_another_case_is_a_bad_id_not_a_second_project():
    # ids are lowercase only, so "Demo-API" can never sit next to "demo-api" as a near-duplicate
    data = base()
    data["projects"].append({**data["projects"][0], "id": "Demo-API"})
    fails(data, "project id 'Demo-API' must be lowercase")


@pytest.mark.parametrize("bad", ["-demo", "demo_api", "demo api", "a" * 42, ""])
def test_bad_project_id(bad):
    fails(with_project(id=bad), "id")


@pytest.mark.parametrize("bad", ["ftp://example.com/x", "javascript:alert(1)", "example.com/demo", "https://"])
def test_link_must_be_http(bad):
    fails(with_project(link=bad), "must be an http\\(s\\) URL")


def test_link_may_be_null_or_missing():
    data = with_project(link=None)
    assert OutreachProfile.model_validate(data).projects[0].link is None
    del data["projects"][0]["link"]
    assert OutreachProfile.model_validate(data).projects[0].link is None


@pytest.mark.parametrize("bad", ["fluent", "c1", "C3", "Native"])
def test_language_level_must_be_cefr_or_native(bad):
    data = base()
    data["languages"][0]["level"] = bad
    fails(data, "level")


@pytest.mark.parametrize("where", ["top", "project", "language"])
def test_extra_fields_are_forbidden(where):
    data = base()
    target = {"top": data, "project": data["projects"][0], "language": data["languages"][0]}[where]
    target["sumary_en"] = "typo"
    fails(data, "Extra inputs are not permitted")


@pytest.mark.parametrize("field,value", [("facts", ["x" * 301]), ("skills", ["Python", "y" * 61])])
def test_oversize_strings_are_rejected(field, value):
    fails(with_(**{field: value}), "at most")


def test_oversize_project_summary_is_rejected():
    fails(with_project(summary_en="z" * 601), "at most 600 characters")


def test_too_many_facts_are_rejected():
    fails(with_(facts=["fact"] * 21), "at most 20 items")


# --- helpers ---

def test_canonical_skill_handles_case_and_aliases():
    p = OutreachProfile.model_validate(base())
    assert p.canonical_skill("python") == "Python"
    assert p.canonical_skill("  POSTGRES ") == "PostgreSQL"
    assert p.canonical_skill("PostgreSQL") == "PostgreSQL"
    assert p.canonical_skill("Kubernetes") is None


def test_project_and_all_skill_names():
    p = OutreachProfile.model_validate(base())
    assert p.project("demo-api").name == "Demo"
    assert p.project("nope") is None
    assert p.all_skill_names() == ["Python", "SQL", "PostgreSQL", "Postgres"]


# --- loading ---

def test_missing_file_says_to_copy_the_example(tmp_path):
    with pytest.raises(FileNotFoundError, match="copy outreach_profile.example.json to outreach_profile.json"):
        load_profile(str(tmp_path / "outreach_profile.json"))


def test_bad_json_names_the_file(tmp_path):
    path = tmp_path / "outreach_profile.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="is not valid JSON"):
        load_profile(str(path))


def test_load_profile_from_config_uses_the_profile_path(tmp_path):
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    path = tmp_path / "mine.json"  # absolute, so outreach_settings keeps it as is
    shutil.copy(EXAMPLE, path)
    cfg["outreach"]["profile"] = str(path)
    assert load_profile_from_config(cfg).version == 1


def test_real_profile_is_git_ignored():
    if shutil.which("git") is None:  # fall back to reading the file when git isn't installed
        assert "outreach_profile.json" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        return
    ignored = subprocess.run(["git", "check-ignore", "-q", "outreach_profile.json"], cwd=ROOT)
    assert ignored.returncode == 0
    committed = subprocess.run(["git", "check-ignore", "-q", "outreach_profile.example.json"], cwd=ROOT)
    assert committed.returncode == 1  # the example must stay committable

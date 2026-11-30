"""Material defaults and the host's named generation role; no private agent factory."""
from pathlib import Path
import hashlib
import json

from core.config_loader import get_section, read_config_file

ROOT = Path(__file__).resolve().parents[2]


def config_path() -> Path:
    value = get_section("catalog_builder", "config_path", default="config/catalog_builder.yaml")
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (ROOT / path).resolve()


def settings() -> dict:
    return dict(read_config_file(config_path()).get("catalog_builder") or {})


def generation_role(requested=None) -> str:
    role = requested or settings().get("generation_role", "catalog_generation")
    if not isinstance(role, str) or not get_section(role + "_llm", default=None):
        raise ValueError(f"Catalog generation role is not configured: {role}")
    return role


def model_profile(requested=None) -> dict:
    from urllib.parse import urlsplit
    role = generation_role(requested)
    raw = get_section(role + "_llm")
    return {"role": role, "model": raw.get("model"), "base_url_host": urlsplit(raw.get("base_url", "")).hostname,
            "thinking": bool(raw.get("thinking")), "thinking_effort": raw.get("thinking_effort"),
            "output_token_limit": None}


def preparation_profile(path: str) -> dict:
    """Freeze an explicit material profile into a build; algorithms remain unchanged."""
    profile_path = Path(path).expanduser().resolve()
    profile = read_config_file(profile_path)
    if profile.get("format") != "catalog-preparation-profile/1":
        raise ValueError("Unsupported Catalog preparation profile")
    files = {str(profile_path): hashlib.sha256(profile_path.read_bytes()).hexdigest()}
    def read_reference(name):
        target = Path(name)
        target = target if target.is_absolute() else profile_path.parent / target
        raw = target.read_bytes()
        files[str(target.resolve())] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw.decode("utf-8-sig"))
    options = {}
    for name, reference in (profile.get("preparation") or {}).items():
        if name not in {"schema_alignment", "material_policy", "business_annotations"}:
            raise ValueError(f"Unsupported preparation option: {name}")
        options[name] = read_reference(reference)
    result = {"preparation_profile": str(profile_path), "preparation_options": options,
              "profile_files": files}
    for name in ("clustering_algorithm", "clustering_parameters"):
        if name in profile:
            result[name] = profile[name]
    if profile.get("migration_rules"):
        result["migration_rules"] = read_reference(profile["migration_rules"])
    return result

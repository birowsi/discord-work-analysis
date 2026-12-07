import hashlib
import json
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .core import INFERENCE_GOALS, Config
from .engine import ROOT
from .ingest import masker, participants, read_messages
from .merger import inspect_exports, merge_exports


DEFAULT_PROJECTS_DIR = ROOT / "projects"
DEFAULT_CONFIG_PATH = ROOT / "config.toml"


def _slugify(name):
    cleaned = re.sub(r"[^\w가-힣-]+", "-", name.strip()).strip("-").lower()
    if cleaned:
        return cleaned[:48]
    return "proj-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]


def _toml_str(value):
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _read_json(path, default=None):
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _read_jsonl(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def _default_overrides(config_path=DEFAULT_CONFIG_PATH):
    cfg = Config.read(Path(config_path))
    return {
        "extract_model": cfg.extract.model,
        "extract_effort": cfg.extract.effort,
        "synthesis_model": cfg.synthesis.model,
        "synthesis_effort": cfg.synthesis.effort,
        "max_usd": float(cfg.max_usd),
        "chunk_tokens": int(cfg.chunk_tokens),
        "overlap": float(cfg.overlap),
        "synthesis_tokens": int(cfg.synthesis_tokens),
    }


def project_dir(project_id, base_dir=DEFAULT_PROJECTS_DIR):
    return Path(base_dir) / project_id


def active_run_dir(project, base_dir=DEFAULT_PROJECTS_DIR):
    linked = project.get("linked_out_dir")
    if linked:
        return Path(linked)
    goal = project.get("goal") or "occupation"
    custom = (project.get("custom_prompt") or "").strip()
    if goal == "custom" or custom:
        suffix = hashlib.sha256(f"{goal}\0{custom}".encode("utf-8")).hexdigest()[:8]
        run_name = f"{goal}-{suffix}"
    else:
        run_name = goal
    return project_dir(project["id"], base_dir) / "runs" / run_name


def save_project(project, base_dir=DEFAULT_PROJECTS_DIR):
    pdir = project_dir(project["id"], base_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "sources").mkdir(exist_ok=True)
    (pdir / "runs").mkdir(exist_ok=True)
    (pdir / "project.json").write_text(
        json.dumps(project, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return project


def load_project(project_id, base_dir=DEFAULT_PROJECTS_DIR):
    path = project_dir(project_id, base_dir) / "project.json"
    if not path.is_file():
        raise FileNotFoundError(f"프로젝트를 찾을 수 없습니다: {project_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def create_project(name, *, project_id=None, target="", linked_out_dir="", base_dir=DEFAULT_PROJECTS_DIR,
                   config_path=DEFAULT_CONFIG_PATH):
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    pid = project_id or _slugify(name)
    candidate = pid
    idx = 2
    while (base / candidate / "project.json").exists():
        candidate = f"{pid}-{idx}"
        idx += 1
    project = {
        "id": candidate,
        "name": name.strip() or candidate,
        "target": target.strip(),
        "consent_confirmed": False,
        "sources": [],
        "merged_path": "",
        "merge_stats": None,
        "context_window": 3,
        "mask_terms": [],
        "goal": "occupation",
        "custom_prompt": "",
        "mode": "normal",
        "linked_out_dir": str(linked_out_dir) if linked_out_dir else "",
        "config_overrides": _default_overrides(config_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return save_project(project, base_dir)


def delete_project(project_id, base_dir=DEFAULT_PROJECTS_DIR):
    pdir = project_dir(project_id, base_dir)
    if pdir.is_dir():
        shutil.rmtree(pdir)


def list_projects(base_dir=DEFAULT_PROJECTS_DIR):
    base = Path(base_dir)
    if not base.is_dir():
        return []
    projects = []
    for pfile in sorted(base.glob("*/project.json")):
        try:
            projects.append(json.loads(pfile.read_text(encoding="utf-8")))
        except Exception:
            continue
    return sorted(projects, key=lambda p: p.get("created_at", ""), reverse=True)


def add_source_bytes(project_id, filename, data, base_dir=DEFAULT_PROJECTS_DIR):
    project = load_project(project_id, base_dir)
    safe_name = Path(filename).name
    if Path(safe_name).suffix.lower() not in {".json", ".txt"}:
        raise ValueError(f"JSON 또는 TXT 파일만 추가할 수 있습니다: {safe_name}")
    sources_dir = project_dir(project_id, base_dir) / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    dest = sources_dir / safe_name
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        idx = 2
        while (sources_dir / f"{stem}-{idx}{suffix}").exists():
            idx += 1
        dest = sources_dir / f"{stem}-{idx}{suffix}"
    dest.write_bytes(data)
    rel = str(dest)
    if rel not in project["sources"]:
        project["sources"].append(rel)
    return save_project(project, base_dir)


def add_source_path(project_id, src_path, copy_file=True, base_dir=DEFAULT_PROJECTS_DIR):
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {src}")
    if copy_file:
        return add_source_bytes(project_id, src.name, src.read_bytes(), base_dir)
    project = load_project(project_id, base_dir)
    resolved = str(src.resolve())
    if resolved not in project["sources"]:
        project["sources"].append(resolved)
    return save_project(project, base_dir)


def remove_source(project_id, source_path, base_dir=DEFAULT_PROJECTS_DIR):
    project = load_project(project_id, base_dir)
    project["sources"] = [s for s in project["sources"] if s != source_path]
    p = Path(source_path)
    sources_dir = (project_dir(project_id, base_dir) / "sources").resolve()
    try:
        if p.is_file() and p.resolve().parent == sources_dir:
            p.unlink()
    except OSError:
        pass
    return save_project(project, base_dir)


def inspect_project_sources(project_id, base_dir=DEFAULT_PROJECTS_DIR, config_path=DEFAULT_CONFIG_PATH):
    project = load_project(project_id, base_dir)
    cfg = Config.read(Path(config_path))
    existing = [s for s in project.get("sources", []) if Path(s).is_file()]
    if not existing:
        return None
    return inspect_exports(existing, cfg.txt_time_format)


def build_merged_input(project_id, base_dir=DEFAULT_PROJECTS_DIR, config_path=DEFAULT_CONFIG_PATH):
    project = load_project(project_id, base_dir)
    cfg = Config.read(Path(config_path))
    existing = [s for s in project.get("sources", []) if Path(s).is_file()]
    if not existing:
        raise ValueError("병합할 JSON/TXT 소스 파일이 없습니다.")
    merged_path = project_dir(project_id, base_dir) / "merged.json"
    stats = merge_exports(
        existing,
        merged_path,
        target=project.get("target") or None,
        context_window=int(project.get("context_window", 3)),
        txt_time_format=cfg.txt_time_format,
    )
    serializable = {k: (str(v) if isinstance(v, Path) else v) for k, v in stats.items()}
    project["merged_path"] = str(merged_path)
    project["merge_stats"] = serializable
    if not project.get("target") and stats["authors"]:
        project["target"] = next(iter(stats["authors"].keys()))
    save_project(project, base_dir)
    return serializable


def write_project_config(project, base_dir=DEFAULT_PROJECTS_DIR, base_config_path=DEFAULT_CONFIG_PATH):
    base_cfg = Config.read(Path(base_config_path))
    ov = project.get("config_overrides") or {}
    mask_terms = [t.strip() for t in project.get("mask_terms", []) if str(t).strip()]
    lines = [
        f"encoding = {_toml_str(base_cfg.encoding)}",
        f"chunk_tokens = {int(ov.get('chunk_tokens', base_cfg.chunk_tokens))}",
        f"overlap = {float(ov.get('overlap', base_cfg.overlap))}",
        f"synthesis_tokens = {int(ov.get('synthesis_tokens', base_cfg.synthesis_tokens))}",
        f"concurrency = {int(base_cfg.concurrency)}",
        f"batch_size = {int(base_cfg.batch_size)}",
        f"poll_seconds = {int(base_cfg.poll_seconds)}",
        f"retries = {int(base_cfg.retries)}",
        f"max_usd = {float(ov.get('max_usd', base_cfg.max_usd))}",
        f"mask_terms = [{', '.join(_toml_str(t) for t in mask_terms)}]",
        f"txt_time_format = {_toml_str(base_cfg.txt_time_format)}",
        f"batch_multiplier = {float(base_cfg.batch_multiplier)}",
        "",
        "[extract]",
        f"model = {_toml_str(ov.get('extract_model', base_cfg.extract.model))}",
        f"effort = {_toml_str(ov.get('extract_effort', base_cfg.extract.effort))}",
        f"output_tokens = {int(base_cfg.extract.output_tokens)}",
        f"input_rate = {float(base_cfg.extract.input_rate)}",
        f"cached_rate = {float(base_cfg.extract.cached_rate)}",
        f"write_rate = {float(base_cfg.extract.write_rate)}",
        f"output_rate = {float(base_cfg.extract.output_rate)}",
        "",
        "[synthesis]",
        f"model = {_toml_str(ov.get('synthesis_model', base_cfg.synthesis.model))}",
        f"effort = {_toml_str(ov.get('synthesis_effort', base_cfg.synthesis.effort))}",
        f"output_tokens = {int(base_cfg.synthesis.output_tokens)}",
        f"input_rate = {float(base_cfg.synthesis.input_rate)}",
        f"cached_rate = {float(base_cfg.synthesis.cached_rate)}",
        f"write_rate = {float(base_cfg.synthesis.write_rate)}",
        f"output_rate = {float(base_cfg.synthesis.output_rate)}",
        "",
    ]
    cfg_path = project_dir(project["id"], base_dir) / "runtime-config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("\n".join(lines), encoding="utf-8")
    return cfg_path


def preview_masking(project, limit=8, base_dir=DEFAULT_PROJECTS_DIR):
    merged = Path(project.get("merged_path") or "")
    target_path = merged if merged.is_file() else (Path(project["sources"][0]) if project.get("sources") else None)
    if not target_path or not target_path.is_file():
        return []
    people = participants(target_path, "")
    mask = masker(people, project.get("mask_terms") or [])
    target = project.get("target") or ""
    samples = []
    for msg in read_messages(target_path):
        if target and msg.author != target and target not in msg.aliases:
            continue
        if not msg.text.strip():
            continue
        samples.append({
            "number": msg.number,
            "timestamp": msg.timestamp,
            "raw": msg.text,
            "masked": mask(msg.text),
        })
        if len(samples) >= limit:
            break
    return samples


def read_run_artifacts(out_dir):
    out = Path(out_dir)
    analysis = _read_json(out / "analysis.json")
    usage = _read_json(out / "usage.json")
    evidence = _read_jsonl(out / "evidence.jsonl")
    excluded = _read_jsonl(out / "excluded.jsonl")
    report_text = (out / "report.md").read_text(encoding="utf-8-sig") if (out / "report.md").is_file() else ""
    jobs = []
    batches = []
    db_path = out / "checkpoint.db"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                jobs = [dict(r) for r in conn.execute(
                    "SELECT phase, state, COUNT(*) as count, COALESCE(SUM(tokens),0) as tokens FROM jobs GROUP BY phase, state"
                ).fetchall()]
                batches = [dict(r) for r in conn.execute(
                    "SELECT tag, file, remote, state FROM batches ORDER BY rowid DESC"
                ).fetchall()]
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return {
        "out_dir": str(out),
        "analysis": analysis,
        "usage": usage,
        "evidence": evidence,
        "excluded": excluded,
        "report_text": report_text,
        "jobs": jobs,
        "batches": batches,
    }


def list_project_runs(project, base_dir=DEFAULT_PROJECTS_DIR):
    runs = []
    if project.get("linked_out_dir"):
        p = Path(project["linked_out_dir"])
        if p.is_dir():
            runs.append({"name": p.name, "path": str(p)})
    runs_dir = project_dir(project["id"], base_dir) / "runs"
    if runs_dir.is_dir():
        for child in sorted(runs_dir.iterdir()):
            if child.is_dir():
                runs.append({"name": child.name, "path": str(child)})
    return runs


def get_project_summary(project, base_dir=DEFAULT_PROJECTS_DIR):
    out = active_run_dir(project, base_dir)
    analysis = _read_json(out / "analysis.json")
    usage = _read_json(out / "usage.json")
    evidence_count = 0
    if (out / "evidence.jsonl").is_file():
        evidence_count = len(_read_jsonl(out / "evidence.jsonl"))
    elif analysis:
        evidence_count = int(analysis.get("evidence_count", 0))
    excluded_count = len(_read_jsonl(out / "excluded.jsonl")) if (out / "excluded.jsonl").is_file() else 0
    has_checkpoint = (out / "checkpoint.db").is_file()
    has_data = bool(project.get("sources")) or bool(project.get("linked_out_dir"))

    if analysis:
        status_code = "done"
        status_label = "완료"
    elif has_checkpoint:
        status_code = "in_progress"
        status_label = "진행중"
    elif has_data:
        status_code = "ready"
        status_label = "분석 대기"
    else:
        status_code = "needs_data"
        status_label = "데이터 추가 필요"

    cost_usd = float(usage.get("estimated_charge_usd", 0.0)) if usage else 0.0
    verdict = analysis.get("status", "") if analysis else ""
    candidates_count = len(analysis.get("candidates", [])) if analysis else 0
    goal_key = (analysis.get("goal") if analysis else None) or project.get("goal") or "occupation"
    goal_label = INFERENCE_GOALS.get(goal_key, INFERENCE_GOALS["custom"])["label"]

    return {
        "out_dir": str(out),
        "status_code": status_code,
        "status_label": status_label,
        "evidence_count": evidence_count,
        "excluded_count": excluded_count,
        "cost_usd": cost_usd,
        "verdict": verdict,
        "candidates_count": candidates_count,
        "has_checkpoint": has_checkpoint,
        "goal_label": goal_label,
        "runs": list_project_runs(project, base_dir),
    }


def import_existing_output(output_dir, name="", base_dir=DEFAULT_PROJECTS_DIR, config_path=DEFAULT_CONFIG_PATH):
    out = Path(output_dir).resolve()
    if not out.is_dir():
        raise FileNotFoundError(f"폴더를 찾을 수 없습니다: {out}")
    proj_name = name.strip() or out.name
    return create_project(
        proj_name,
        linked_out_dir=str(out),
        base_dir=base_dir,
        config_path=config_path,
    )

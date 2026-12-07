import argparse
import asyncio
import json
import os
from argparse import Namespace
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values
from nicegui import ui

from .core import INFERENCE_GOALS, Config
from .engine import ROOT, run_pipeline
from .projects import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_PROJECTS_DIR,
    active_run_dir,
    add_source_bytes,
    add_source_path,
    build_merged_input,
    create_project,
    delete_project,
    get_project_summary,
    import_existing_output,
    inspect_project_sources,
    list_projects,
    load_project,
    preview_masking,
    read_run_artifacts,
    remove_source,
    save_project,
    write_project_config,
)


TABS = [
    ("dashboard", "대시보드", "Dashboard", "dashboard"),
    ("data", "데이터 관리", "Data", "folder_open"),
    ("run", "분석 실행", "Run", "play_circle"),
    ("evidence", "근거 탐색", "Evidence", "manage_search"),
    ("history", "작업 기록", "History", "history"),
    ("settings", "설정", "Settings", "settings"),
]


@dataclass
class RunTelemetry:
    is_running: bool = False
    project_id: str = ""
    phase_label: str = "대기"
    completed: int = 0
    total: int = 0
    cost_usd: float = 0.0
    reserved_usd: float = 0.0
    logs: list[str] = field(default_factory=list)
    last_error: str = ""
    just_finished: bool = False


def _read_api_key_masked():
    env_path = ROOT / ".env"
    val = os.getenv("OPENAI_API_KEY", "")
    if not val and env_path.is_file():
        val = dotenv_values(env_path).get("OPENAI_API_KEY") or ""
    if not val:
        return False, ""
    if len(val) <= 10:
        return True, "*" * len(val)
    return True, f"{val[:5]}...{val[-4:]}"


def _write_api_key(new_key):
    env_path = ROOT / ".env"
    lines = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = []
    found = False
    for line in lines:
        if line.strip().startswith("OPENAI_API_KEY="):
            updated.append(f"OPENAI_API_KEY={new_key.strip()}")
            found = True
        else:
            updated.append(line)
    if not found:
        updated.append(f"OPENAI_API_KEY={new_key.strip()}")
    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    os.environ["OPENAI_API_KEY"] = new_key.strip()


def _discover_importable_outputs():
    out_root = ROOT / "output"
    if not out_root.is_dir():
        return []
    found = []
    for child in sorted(out_root.iterdir()):
        if child.is_dir() and any((child / n).is_file() for n in ("analysis.json", "checkpoint.db", "usage.json")):
            found.append(child)
    return found


def build_studio(base_dir=DEFAULT_PROJECTS_DIR, config_path=DEFAULT_CONFIG_PATH):
    """Build the Discord Analysis Studio NiceGUI application."""

    @ui.page("/")
    def main_page():
        dark = ui.dark_mode(value=True)
        state = {
            "lang": "ko",
            "tab": "dashboard",
            "project_id": "",
            "selected_run_dir": "",
            "evidence_filter_id": "",
            "evidence_search": "",
            "evidence_period": "전체",
            "excluded_search": "",
            "excluded_stage": "전체",
            "inspect_cache": None,
            "mask_preview": [],
            "estimate_cache": None,
        }
        telemetry = RunTelemetry()

        projects = list_projects(base_dir)
        if projects:
            state["project_id"] = projects[0]["id"]

        def tr(ko, en):
            return ko if state["lang"] == "ko" else en

        def current_project():
            pid = state.get("project_id")
            if not pid:
                return None
            try:
                return load_project(pid, base_dir)
            except FileNotFoundError:
                remaining = list_projects(base_dir)
                state["project_id"] = remaining[0]["id"] if remaining else ""
                return remaining[0] if remaining else None

        def current_out_dir(proj):
            if not proj:
                return None
            if state["selected_run_dir"] and Path(state["selected_run_dir"]).is_dir():
                return Path(state["selected_run_dir"])
            return active_run_dir(proj, base_dir)

        def refresh_all():
            nav_list.refresh()
            sidebar_project_select.refresh()
            content_area.refresh()

        def select_project(pid, target_tab=None):
            state["project_id"] = pid
            state["selected_run_dir"] = ""
            state["inspect_cache"] = None
            state["mask_preview"] = []
            state["estimate_cache"] = None
            state["evidence_filter_id"] = ""
            if target_tab:
                state["tab"] = target_tab
            refresh_all()

        # Header & Sidebar
        with ui.header().classes("items-center justify-between px-4 py-2 bg-slate-900 border-b border-slate-700"):
            with ui.row().classes("items-center gap-3"):
                menu_btn = ui.button(icon="menu").props("flat dense")
                ui.icon("analytics", size="28px").classes("text-indigo-400")
                ui.label("Discord Analysis Studio").classes("text-lg font-bold tracking-tight")
                ui.badge("v0.2", color="indigo").props("outline")
            with ui.row().classes("items-center gap-2"):
                lang_btn = ui.button("EN" if state["lang"] == "ko" else "한국어").props("flat dense")

                def toggle_lang():
                    state["lang"] = "en" if state["lang"] == "ko" else "ko"
                    lang_btn.set_text("EN" if state["lang"] == "ko" else "한국어")
                    nav_list.refresh()
                    refresh_all()

                lang_btn.on_click(toggle_lang)
                ui.switch(value=True, on_change=lambda e: dark.set_value(e.value)).props("dense color=indigo")
                ui.label("Dark").classes("text-xs text-slate-400")

        with ui.left_drawer(value=True).classes("bg-slate-900/95 border-r border-slate-800 p-3") as drawer:
            menu_btn.on_click(drawer.toggle)
            @ui.refreshable
            def nav_list():
                ui.label(tr("메뉴", "Navigation")).classes("text-xs uppercase tracking-wider text-slate-400 px-2 mb-1")
                for key, ko_lbl, en_lbl, icon in TABS:
                    active = state["tab"] == key
                    btn = ui.button(
                        tr(ko_lbl, en_lbl),
                        icon=icon,
                        on_click=lambda k=key: (state.__setitem__("tab", k), nav_list.refresh(), content_area.refresh()),
                    ).classes("w-full justify-start mb-1")
                    btn.props("flat" if not active else "unelevated color=indigo")

            nav_list()
            ui.separator().classes("my-3")

            @ui.refreshable
            def sidebar_project_select():
                projs = list_projects(base_dir)
                ui.label(tr("활성 프로젝트", "Active Project")).classes("text-xs uppercase tracking-wider text-slate-400 px-2 mb-1")
                if not projs:
                    ui.label(tr("프로젝트 없음", "No projects yet")).classes("text-xs text-slate-500 px-2")
                    return
                opts = {p["id"]: p["name"] for p in projs}
                val = state["project_id"] if state["project_id"] in opts else projs[0]["id"]
                state["project_id"] = val
                ui.select(
                    options=opts,
                    value=val,
                    on_change=lambda e: select_project(e.value) if e.value != state["project_id"] else None,
                ).classes("w-full").props("dense outlined")
                proj = current_project()
                if proj:
                    summary = get_project_summary(proj, base_dir)
                    ui.label(f"{summary['status_label']} · ${summary['cost_usd']:.4f}").classes("text-xs text-slate-400 px-1 mt-1")

            sidebar_project_select()

        # Dialogs
        def open_new_project_dialog():
            with ui.dialog() as dlg, ui.card().classes("w-96"):
                ui.label(tr("새 분석 프로젝트", "New Analysis Project")).classes("text-base font-bold")
                name_in = ui.input(tr("프로젝트 / 대상자 이름", "Project / Target Name"), placeholder="예: 여울, 하루").classes("w-full")
                target_in = ui.input(tr("대상자 ID 또는 닉네임 (선택)", "Target Author ID/Name (optional)")).classes("w-full")

                def do_create():
                    if not name_in.value.strip():
                        ui.notify(tr("이름을 입력하세요.", "Enter a name."), type="warning")
                        return
                    proj = create_project(
                        name_in.value.strip(),
                        target=target_in.value.strip(),
                        base_dir=base_dir,
                        config_path=config_path,
                    )
                    dlg.close()
                    select_project(proj["id"], target_tab="data")
                    ui.notify(tr(f"프로젝트 생성: {proj['name']}", f"Created: {proj['name']}"), type="positive")

                with ui.row().classes("w-full justify-end gap-2 mt-3"):
                    ui.button(tr("취소", "Cancel"), on_click=dlg.close).props("flat")
                    ui.button(tr("생성", "Create"), on_click=do_create).props("unelevated color=indigo")
            dlg.open()

        def open_import_output_dialog():
            folders = _discover_importable_outputs()
            with ui.dialog() as dlg, ui.card().classes("w-[28rem]"):
                ui.label(tr("기존 output 폴더 불러오기", "Import Existing Output Folder")).classes("text-base font-bold")
                folder_opts = {str(p): p.name for p in folders}
                sel = ui.select(options=folder_opts, label=tr("감지된 output 폴더", "Detected output folders")).classes("w-full")
                if folders:
                    sel.value = str(folders[0])
                custom_path = ui.input(tr("또는 직접 경로 입력", "Or enter folder path")).classes("w-full")
                proj_name = ui.input(tr("표시 이름 (선택)", "Project label (optional)")).classes("w-full")

                def do_import():
                    chosen = (custom_path.value or "").strip() or (sel.value or "")
                    if not chosen:
                        ui.notify(tr("폴더를 선택하거나 경로를 입력하세요.", "Select or enter a folder."), type="warning")
                        return
                    try:
                        proj = import_existing_output(chosen, name=proj_name.value.strip(), base_dir=base_dir, config_path=config_path)
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")
                        return
                    dlg.close()
                    select_project(proj["id"], target_tab="evidence")
                    ui.notify(tr(f"불러오기 완료: {proj['name']}", f"Imported: {proj['name']}"), type="positive")

                with ui.row().classes("w-full justify-end gap-2 mt-3"):
                    ui.button(tr("취소", "Cancel"), on_click=dlg.close).props("flat")
                    ui.button(tr("불러오기", "Import"), on_click=do_import).props("unelevated color=indigo")
            dlg.open()

        # Tab Renderers
        def render_dashboard():
            with ui.row().classes("w-full items-center justify-between mb-4"):
                with ui.column().classes("gap-0"):
                    ui.label(tr("분석 프로젝트", "Analysis Projects")).classes("text-2xl font-bold")
                    ui.label(tr("서버 채팅·DM JSON 병합, 근거 검증, 다중 추론 목표를 프로젝트별로 관리합니다.",
                                "Manage multi-source server/DM merges, grounded verification, and inference goals.")).classes("text-sm text-slate-400")
                with ui.row().classes("gap-2"):
                    ui.button(tr("+ 새 프로젝트", "+ New Project"), icon="add", on_click=open_new_project_dialog).props("unelevated color=indigo")
                    ui.button(tr("기존 output 불러오기", "Import output/"), icon="drive_folder_upload", on_click=open_import_output_dialog).props("outline")

            projs = list_projects(base_dir)
            if not projs:
                with ui.card().classes("w-full p-8 items-center text-center border border-dashed border-slate-700"):
                    ui.icon("workspaces", size="48px").classes("text-slate-500 mb-2")
                    ui.label(tr("아직 프로젝트가 없습니다.", "No projects yet.")).classes("text-lg font-semibold")
                    ui.label(tr("새 프로젝트를 만들어 서버·DM JSON을 추가하거나, 기존 output 폴더를 불러오세요.",
                                "Create a project to add server/DM JSONs, or import an existing output folder.")).classes("text-sm text-slate-400 mb-4")
                    with ui.row().classes("gap-2"):
                        ui.button(tr("+ 새 프로젝트 만들기", "+ Create Project"), on_click=open_new_project_dialog).props("unelevated color=indigo")
                        ui.button(tr("기존 output 불러오기", "Import output/"), on_click=open_import_output_dialog).props("outline")
                return

            with ui.grid(columns=3).classes("w-full gap-4"):
                for p in projs:
                    summary = get_project_summary(p, base_dir)
                    badge_color = {
                        "done": "positive",
                        "in_progress": "warning",
                        "ready": "info",
                        "needs_data": "grey",
                    }.get(summary["status_code"], "grey")
                    is_selected = p["id"] == state["project_id"]
                    card_cls = "p-4 border " + ("border-indigo-500 bg-slate-800/80" if is_selected else "border-slate-800 bg-slate-900/70")
                    with ui.card().classes(card_cls):
                        with ui.row().classes("w-full items-center justify-between mb-2"):
                            ui.label(p["name"]).classes("text-lg font-bold")
                            ui.badge(summary["status_label"], color=badge_color)
                        ui.label(summary["goal_label"]).classes("text-xs text-indigo-300 mb-2")
                        with ui.row().classes("w-full gap-4 text-sm my-2"):
                            with ui.column().classes("gap-0"):
                                ui.label(tr("검증 근거", "Evidence")).classes("text-xs text-slate-400")
                                ui.label(str(summary["evidence_count"])).classes("font-bold text-base")
                            with ui.column().classes("gap-0"):
                                ui.label(tr("누적 비용", "Cost")).classes("text-xs text-slate-400")
                                ui.label(f"${summary['cost_usd']:.5f}").classes("font-bold text-base")
                            with ui.column().classes("gap-0"):
                                ui.label(tr("후보", "Candidates")).classes("text-xs text-slate-400")
                                ui.label(str(summary["candidates_count"])).classes("font-bold text-base")
                        if summary["verdict"]:
                            ui.label(f"{summary['verdict']} · 후보 {summary['candidates_count']}개").classes("text-xs text-slate-300 mb-2")
                        elif not p.get("sources") and not p.get("linked_out_dir"):
                            ui.label(tr("Discord JSON/TXT 파일 추가 필요", "Add Discord JSON/TXT files")).classes("text-xs text-slate-400 mb-2")
                        with ui.row().classes("w-full justify-between items-center mt-2"):
                            with ui.row().classes("gap-1"):
                                next_tab = "evidence" if summary["status_code"] == "done" else "data"
                                ui.button(tr("열기", "Open"), on_click=lambda pid=p["id"], t=next_tab: select_project(pid, t)).props("dense unelevated color=indigo")
                                ui.button(tr("실행", "Run"), on_click=lambda pid=p["id"]: select_project(pid, "run")).props("dense outline")
                            ui.button(
                                icon="delete_outline",
                                on_click=lambda pid=p["id"], pname=p["name"]: confirm_delete(pid, pname),
                            ).props("flat dense color=negative")

        def confirm_delete(pid, pname):
            with ui.dialog() as dlg, ui.card():
                ui.label(tr(f"'{pname}' 프로젝트를 삭제할까요?", f"Delete project '{pname}'?")).classes("font-semibold")
                ui.label(tr("프로젝트 폴더 내 복사된 소스와 실행 결과가 삭제됩니다(외부 linked output은 유지).",
                            "Copied sources and project runs will be removed (linked external outputs stay intact).")).classes("text-xs text-slate-400")
                with ui.row().classes("justify-end gap-2 mt-3"):
                    ui.button(tr("취소", "Cancel"), on_click=dlg.close).props("flat")
                    ui.button(
                        tr("삭제", "Delete"),
                        on_click=lambda: (delete_project(pid, base_dir), dlg.close(), refresh_all()),
                    ).props("unelevated color=negative")
            dlg.open()

        def render_data():
            proj = current_project()
            if not proj:
                ui.label(tr("먼저 대시보드에서 프로젝트를 생성하거나 선택하세요.", "Create or select a project first.")).classes("text-slate-400")
                return

            ui.label(tr(f"데이터 관리 · {proj['name']}", f"Data Management · {proj['name']}")).classes("text-2xl font-bold mb-1")
            ui.label(tr("1:1 DM과 서버 채널 JSON/TXT를 여러 개 추가·병합하고, 대상자 및 마스킹을 검증합니다.",
                        "Add & merge multiple DM and server JSON/TXT exports, select the target, and verify masking.")).classes("text-sm text-slate-400 mb-4")

            if proj.get("linked_out_dir") and not proj.get("sources"):
                with ui.card().classes("w-full p-4 mb-4 bg-amber-950/30 border border-amber-700/50"):
                    ui.label(tr(f"기존 output 폴더에 연결된 읽기 중심 프로젝트입니다: {proj['linked_out_dir']}",
                                f"Linked to existing output folder: {proj['linked_out_dir']}")).classes("text-sm text-amber-200")

            with ui.row().classes("w-full gap-4 items-start flex-wrap"):
                # Left: Source files & upload
                with ui.card().classes("flex-1 min-w-[22rem] p-4 border border-slate-800"):
                    ui.label(tr("1. Discord 내보내기 파일 추가 (다중 JSON / TXT)", "1. Add Discord Exports (Multiple JSON / TXT)")).classes("font-bold mb-2")

                    async def handle_upload(e):
                        try:
                            raw = await e.file.read()
                            add_source_bytes(proj["id"], e.file.name, raw, base_dir)
                            state["inspect_cache"] = None
                            ui.notify(tr(f"추가됨: {e.file.name}", f"Added: {e.file.name}"), type="positive")
                            content_area.refresh()
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")

                    ui.upload(
                        label=tr("JSON / TXT 파일 드래그 또는 선택 (여러 파일 가능)", "Drop or select JSON/TXT files"),
                        multiple=True,
                        auto_upload=True,
                        on_upload=handle_upload,
                    ).props("accept='.json,.txt' flat bordered").classes("w-full mb-3")

                    with ui.row().classes("w-full items-center gap-2 mb-3"):
                        path_in = ui.input(tr("또는 로컬 파일/폴더 경로 직접 추가 (대용량 JSON 권장)", "Or add local file/folder path")).classes("flex-1").props("dense outlined")
                        copy_chk = ui.checkbox(tr("프로젝트로 복사", "Copy into project"), value=False)

                        def add_local():
                            raw_p = (path_in.value or "").strip().strip('"')
                            if not raw_p:
                                return
                            p = Path(raw_p)
                            added = 0
                            try:
                                if p.is_dir():
                                    for f in sorted(list(p.glob("*.json")) + list(p.glob("*.txt"))):
                                        add_source_path(proj["id"], f, copy_file=copy_chk.value, base_dir=base_dir)
                                        added += 1
                                elif p.is_file():
                                    add_source_path(proj["id"], p, copy_file=copy_chk.value, base_dir=base_dir)
                                    added = 1
                                else:
                                    ui.notify(tr("경로를 찾을 수 없습니다.", "Path not found."), type="warning")
                                    return
                                state["inspect_cache"] = None
                                ui.notify(tr(f"{added}개 파일 추가됨", f"Added {added} file(s)"), type="positive")
                                content_area.refresh()
                            except Exception as exc:
                                ui.notify(str(exc), type="negative")

                        ui.button(tr("추가", "Add"), on_click=add_local).props("unelevated color=indigo dense")

                    ui.separator().classes("my-2")
                    ui.label(tr(f"등록된 소스 ({len(proj.get('sources', []))}개)", f"Registered Sources ({len(proj.get('sources', []))})")).classes("text-sm font-semibold mb-1")
                    for s_path in proj.get("sources", []):
                        with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-800/70"):
                            ui.label(Path(s_path).name).tooltip(s_path).classes("text-xs truncate max-w-[16rem]")
                            ui.button(
                                icon="close",
                                on_click=lambda sp=s_path: (remove_source(proj["id"], sp, base_dir), state.__setitem__("inspect_cache", None), content_area.refresh()),
                            ).props("flat dense size=xs color=negative")

                # Right: Inspection, target selection, server context, masking
                with ui.card().classes("flex-1 min-w-[24rem] p-4 border border-slate-800"):
                    ui.label(tr("2. 병합 · 작성자 · 서버 문맥 · 마스킹", "2. Merge, Target, Context & Masking")).classes("font-bold mb-2")

                    def run_inspect():
                        try:
                            state["inspect_cache"] = inspect_project_sources(proj["id"], base_dir, config_path)
                            content_area.refresh()
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")

                    if proj.get("sources") and state["inspect_cache"] is None:
                        try:
                            state["inspect_cache"] = inspect_project_sources(proj["id"], base_dir, config_path)
                        except Exception:
                            state["inspect_cache"] = None

                    insp = state["inspect_cache"]
                    if insp:
                        with ui.row().classes("gap-4 text-xs text-slate-300 mb-2 flex-wrap"):
                            ui.badge(f"총 {insp['total_raw']:,}건", color="slate")
                            ui.badge(f"중복 제거 후 {insp['unique_messages']:,}건", color="indigo")
                            ui.badge(f"채널 {len(insp['channels'])}개", color="teal")
                            if insp["is_multi_author"]:
                                ui.badge(tr("서버/다자 대화 포함", "Multi-author / Server"), color="amber")
                        if insp["date_start"]:
                            ui.label(f"기간: {insp['date_start'][:10]} ~ {insp['date_end'][:10]}").classes("text-xs text-slate-400 mb-2")

                        author_opts = {
                            aid: f"{' / '.join(info['aliases'])} ({info['count']:,}건)"
                            for aid, info in insp["authors"].items()
                        }
                        target_sel = ui.select(
                            options=author_opts,
                            value=proj["target"] if proj.get("target") in author_opts else (next(iter(author_opts)) if author_opts else None),
                            label=tr("분석 대상자 (Target)", "Target Author"),
                        ).classes("w-full mb-2").props("dense outlined")
                    else:
                        target_sel = ui.input(
                            label=tr("분석 대상자 ID 또는 닉네임", "Target Author ID/Name"),
                            value=proj.get("target", ""),
                        ).classes("w-full mb-2").props("dense outlined")

                    ctx_input = ui.number(
                        label=tr("서버 채널 문맥 윈도우 (대상 발언 전후 메시지 수)", "Server Context Window (± messages around target)"),
                        value=int(proj.get("context_window", 3)),
                        min=0,
                        max=20,
                    ).classes("w-full mb-2").props("dense outlined")

                    mask_input = ui.textarea(
                        label=tr("추가 마스킹 단어 (줄바꿈 또는 쉼표 구분: 회사명, 실명, 지역 등)", "Extra mask_terms (comma or newline separated)"),
                        value="\n".join(proj.get("mask_terms", [])),
                    ).classes("w-full mb-2").props("dense outlined rows=3")

                    def save_data_settings():
                        p_latest = load_project(proj["id"], base_dir)
                        p_latest["target"] = str(target_sel.value or "").strip()
                        p_latest["context_window"] = int(ctx_input.value or 3)
                        raw_terms = mask_input.value.replace(",", "\n").splitlines()
                        p_latest["mask_terms"] = [x.strip() for x in raw_terms if x.strip()]
                        save_project(p_latest, base_dir)
                        return p_latest

                    async def do_merge_and_estimate():
                        try:
                            p_latest = save_data_settings()
                            stats = build_merged_input(p_latest["id"], base_dir, config_path)
                            p_latest = load_project(p_latest["id"], base_dir)
                            cfg_file = write_project_config(p_latest, base_dir, config_path)
                            est_args = Namespace(
                                config=cfg_file,
                                command="estimate",
                                input=Path(p_latest["merged_path"]),
                                target=p_latest["target"],
                                mode=p_latest.get("mode", "normal"),
                                allow_multi_author=True,
                            )
                            res = await run_pipeline(est_args)
                            state["estimate_cache"] = res["estimate"]
                            ui.notify(
                                tr(f"병합 완료: {stats['kept_messages']:,}건 유지", f"Merged: {stats['kept_messages']:,} messages kept"),
                                type="positive",
                            )
                            content_area.refresh()
                        except Exception as exc:
                            ui.notify(str(exc), type="negative")

                    def do_mask_preview():
                        p_latest = save_data_settings()
                        state["mask_preview"] = preview_masking(p_latest, limit=5, base_dir=base_dir)
                        content_area.refresh()

                    with ui.row().classes("gap-2 mt-2 flex-wrap"):
                        ui.button(tr("소스 재분석", "Inspect"), on_click=run_inspect).props("outline dense")
                        ui.button(tr("마스킹 미리보기", "Preview Masking"), on_click=do_mask_preview).props("outline dense")
                        ui.button(tr("데이터 병합 & 견적 계산", "Merge & Estimate"), icon="merge_type", on_click=do_merge_and_estimate).props("unelevated color=indigo dense")

            if state["estimate_cache"]:
                est = state["estimate_cache"]
                with ui.card().classes("w-full p-4 mt-4 border border-indigo-700/50 bg-indigo-950/20"):
                    ui.label(tr("로컬 견적 요약 (API 호출 없음)", "Local Estimate (No API calls)")).classes("font-bold text-indigo-300 mb-1")
                    ui.label(
                        f"청크 {est['chunks']}개 · 추출 입력 {est['input_tokens']:,} 토큰 · "
                        f"전체 예상 비용 ${est['total_usd']:.5f} (추출 상한 ${est['extract_cap_usd']:.5f} · 실행 한도 ${est['max_usd']:.2f})"
                    ).classes("text-sm")

            if state["mask_preview"]:
                with ui.card().classes("w-full p-4 mt-4 border border-slate-800"):
                    ui.label(tr("마스킹 전/후 미리보기 (대상자 샘플)", "Masking Preview (Target Samples)")).classes("font-bold mb-2")
                    for item in state["mask_preview"]:
                        with ui.column().classes("w-full p-2 mb-2 rounded bg-slate-900/80 border border-slate-800"):
                            ui.label(f"#{item['number']} · {item['timestamp']}").classes("text-xs text-slate-400")
                            ui.label("원문: " + item["raw"][:220]).classes("text-xs text-slate-400")
                            ui.label("전송: " + item["masked"][:220]).classes("text-xs text-emerald-300")

        def render_run():
            proj = current_project()
            if not proj:
                ui.label(tr("먼저 대시보드에서 프로젝트를 생성하거나 선택하세요.", "Create or select a project first.")).classes("text-slate-400")
                return

            ui.label(tr(f"분석 실행 · {proj['name']}", f"Run Analysis · {proj['name']}")).classes("text-2xl font-bold mb-1")
            ui.label(tr("직업/업무뿐 아니라 기술·관심사·자유 주제 추론 목표를 선택하고, 비용 한도와 체크포인트 재사용을 설정하세요.",
                        "Choose occupation or custom inference goals, configure budget caps, and reuse checkpoints.")).classes("text-sm text-slate-400 mb-4")

            ov = proj.get("config_overrides") or {}
            goal_options = {k: (v["label"] if state["lang"] == "ko" else v["label_en"]) for k, v in INFERENCE_GOALS.items()}

            with ui.row().classes("w-full gap-4 items-start flex-wrap"):
                with ui.card().classes("flex-1 min-w-[24rem] p-4 border border-slate-800"):
                    ui.label(tr("1. 추론 목표 설정", "1. Inference Goal")).classes("font-bold mb-2")
                    goal_sel = ui.select(
                        options=goal_options,
                        value=proj.get("goal", "occupation") if proj.get("goal") in goal_options else "occupation",
                        label=tr("추론 유형", "Goal Preset"),
                    ).classes("w-full mb-2").props("dense outlined")
                    custom_in = ui.textarea(
                        label=tr("세부/자유 추론 질문 (예: 사용 기술 스택, 전공, 요즘 관심사, 성격·가치관 추론 등)",
                                 "Custom inference prompt / additional focus"),
                        value=proj.get("custom_prompt", ""),
                    ).classes("w-full mb-3").props("dense outlined rows=3")

                    ui.label(tr("2. API 및 비용 설정", "2. API & Budget Settings")).classes("font-bold mb-2")
                    with ui.row().classes("w-full gap-2"):
                        mode_sel = ui.select(
                            options={"normal": "Normal API (실시간)", "batch": "Batch API (50% 할인 / 24h)"},
                            value=proj.get("mode", "normal"),
                            label=tr("실행 모드", "Mode"),
                        ).classes("flex-1").props("dense outlined")
                        max_usd_in = ui.number(
                            label="max_usd ($)",
                            value=float(ov.get("max_usd", 15.0)),
                            min=0.1,
                            step=1.0,
                        ).classes("w-36").props("dense outlined")

                    with ui.row().classes("w-full gap-2 mt-1"):
                        ext_model_in = ui.input(label="Extract Model", value=ov.get("extract_model", "gpt-6.2-sol")).classes("flex-1").props("dense outlined")
                        ext_eff_in = ui.select(options=["", "low", "medium", "high"], value=ov.get("extract_effort", "low"), label="Effort").classes("w-28").props("dense outlined")
                    with ui.row().classes("w-full gap-2 mt-1"):
                        syn_model_in = ui.input(label="Synthesis Model", value=ov.get("synthesis_model", "gpt-6.2-astra")).classes("flex-1").props("dense outlined")
                        syn_eff_in = ui.select(options=["", "low", "medium", "high"], value=ov.get("synthesis_effort", "medium"), label="Effort").classes("w-28").props("dense outlined")

                    ui.separator().classes("my-3")
                    consent_chk = ui.checkbox(
                        tr("분석 대상자의 동의를 확인했으며 마스킹 후 OpenAI API 전송에 동의합니다 (--consent)",
                           "I confirm participant consent for masked API analysis (--consent)"),
                        value=bool(proj.get("consent_confirmed", False)),
                    )
                    syn_only_chk = ui.checkbox(tr("기존 체크포인트 재사용 (종합 단계만 재실행, --synthesis-only)",
                                                  "Reuse extract/review checkpoint (--synthesis-only)"), value=False)
                    with ui.row().classes("gap-4"):
                        retry_unc_chk = ui.checkbox("--retry-uncertain", value=False)
                        retry_inv_chk = ui.checkbox("--retry-invalid", value=False)
                    unsub_in = ui.input(label="--confirm-unsubmitted RUN_TAG (선택)", value="").classes("w-full mt-1").props("dense outlined")

                # Right: Telemetry & Run controls
                with ui.card().classes("flex-1 min-w-[22rem] p-4 border border-slate-800"):
                    ui.label(tr("실행 상태 및 실시간 로그", "Execution & Live Telemetry")).classes("font-bold mb-2")
                    phase_lbl = ui.label(telemetry.phase_label).classes("text-base font-semibold text-indigo-300")
                    prog_bar = ui.linear_progress(value=0.0, show_value=False).classes("w-full my-2")
                    stats_lbl = ui.label("0 / 0 · 누적 $0.00000 · 예약 $0.00000").classes("text-xs text-slate-300 mb-2")
                    log_box = ui.log(max_lines=120).classes("w-full h-64 bg-slate-950 border border-slate-800 rounded p-2 text-xs")
                    for entry in telemetry.logs[-40:]:
                        log_box.push(entry)
                    last_log_idx = [len(telemetry.logs)]

                    def save_run_settings():
                        p_latest = load_project(proj["id"], base_dir)
                        p_latest["goal"] = goal_sel.value
                        p_latest["custom_prompt"] = custom_in.value.strip()
                        p_latest["mode"] = mode_sel.value
                        p_latest["consent_confirmed"] = bool(consent_chk.value)
                        p_latest.setdefault("config_overrides", {})
                        p_latest["config_overrides"].update({
                            "max_usd": float(max_usd_in.value or 15.0),
                            "extract_model": ext_model_in.value.strip(),
                            "extract_effort": ext_eff_in.value,
                            "synthesis_model": syn_model_in.value.strip(),
                            "synthesis_effort": syn_eff_in.value,
                        })
                        save_project(p_latest, base_dir)
                        return p_latest

                    async def start_analysis():
                        if telemetry.is_running:
                            ui.notify(tr("이미 분석이 실행 중입니다.", "Analysis already running."), type="warning")
                            return
                        p_latest = save_run_settings()
                        if not p_latest["consent_confirmed"]:
                            ui.notify(tr("먼저 동의 확인 체크박스를 선택하세요.", "Please confirm consent first."), type="warning")
                            return
                        if not p_latest.get("target"):
                            ui.notify(tr("데이터 관리 탭에서 분석 대상자(target)를 선택하세요.", "Select target author in Data tab."), type="warning")
                            return

                        # Ensure merged.json exists if sources are configured
                        if p_latest.get("sources") and not Path(p_latest.get("merged_path") or "").is_file():
                            build_merged_input(p_latest["id"], base_dir, config_path)
                            p_latest = load_project(p_latest["id"], base_dir)

                        input_path = Path(p_latest.get("merged_path") or "")
                        if not input_path.is_file() and p_latest.get("sources"):
                            input_path = Path(p_latest["sources"][0])
                        if not input_path.is_file() and not syn_only_chk.value:
                            ui.notify(tr("데이터 관리 탭에서 JSON/TXT 파일을 추가하고 병합하세요.", "Add and merge files in Data tab."), type="warning")
                            return

                        out_dir = active_run_dir(p_latest, base_dir)
                        state["selected_run_dir"] = str(out_dir)
                        cfg_file = write_project_config(p_latest, base_dir, config_path)

                        run_args = Namespace(
                            config=cfg_file,
                            command="analyze",
                            input=input_path if input_path.is_file() else Path("missing.json"),
                            target=p_latest["target"],
                            mode=p_latest["mode"],
                            out=out_dir,
                            consent=True,
                            synthesis_only=bool(syn_only_chk.value),
                            retry_uncertain=bool(retry_unc_chk.value),
                            retry_invalid=bool(retry_inv_chk.value),
                            confirm_unsubmitted=unsub_in.value.strip() or None,
                            allow_multi_author=True,
                            goal=p_latest["goal"],
                            custom_prompt=p_latest["custom_prompt"],
                        )

                        telemetry.is_running = True
                        telemetry.project_id = p_latest["id"]
                        telemetry.phase_label = tr("준비 중...", "Preparing...")
                        telemetry.completed = 0
                        telemetry.total = 0
                        telemetry.last_error = ""
                        telemetry.logs.append(f"[시작] {p_latest['name']} · goal={p_latest['goal']} · mode={p_latest['mode']} -> {out_dir}")

                        def on_event(ev):
                            k = ev["type"]
                            if k == "estimate":
                                telemetry.logs.append(
                                    f"[견적] 청크 {ev['chunks']}개 · 예상 입력 {ev['input_tokens']:,} · 전체 예상 ${ev['total_usd']:.5f}"
                                )
                            elif k == "backup":
                                telemetry.logs.append(f"[백업] {ev['path']}")
                            elif k == "info":
                                telemetry.logs.append(f"[정보] {ev['message']}")
                            elif k == "progress":
                                telemetry.phase_label = ev["label"]
                                telemetry.completed = ev["completed"]
                                telemetry.total = ev["total"]
                                telemetry.cost_usd = ev["cost_usd"]
                                telemetry.reserved_usd = ev["reserved_usd"]
                            elif k == "complete":
                                telemetry.phase_label = f"완료 · {ev['status']}"
                                telemetry.logs.append(
                                    f"[완료] {ev['status']} · 검증 근거 {ev['evidence_count']}건 · 제외 {ev['excluded_count']}건"
                                )

                        async def runner_job():
                            try:
                                await run_pipeline(run_args, on_event=on_event)
                            except Exception as exc:
                                telemetry.last_error = str(exc)
                                telemetry.logs.append(f"[오류] {exc}")
                            finally:
                                telemetry.is_running = False
                                telemetry.just_finished = True

                        asyncio.create_task(runner_job())

                    def sync_telemetry():
                        if prog_bar.is_deleted:
                            timer.deactivate()
                            return
                        phase_lbl.set_text(telemetry.phase_label)
                        frac = (telemetry.completed / telemetry.total) if telemetry.total else 0.0
                        prog_bar.set_value(frac)
                        stats_lbl.set_text(
                            f"{telemetry.completed} / {telemetry.total} · 누적 ${telemetry.cost_usd:.5f} · 예약 ${telemetry.reserved_usd:.5f}"
                        )
                        if len(telemetry.logs) > last_log_idx[0]:
                            for line in telemetry.logs[last_log_idx[0]:]:
                                log_box.push(line)
                            last_log_idx[0] = len(telemetry.logs)
                        if telemetry.just_finished:
                            telemetry.just_finished = False
                            if telemetry.last_error:
                                ui.notify(telemetry.last_error, type="negative")
                            else:
                                ui.notify(tr("분석이 완료되었습니다!", "Analysis complete!"), type="positive")
                            sidebar_project_select.refresh()

                    timer = ui.timer(0.5, sync_telemetry)

                    with ui.row().classes("gap-2 mt-3"):
                        ui.button(tr("설정 저장", "Save Settings"), on_click=lambda: (save_run_settings(), ui.notify(tr("저장됨", "Saved"), type="positive"))).props("outline")
                        ui.button(tr("분석 실행", "Run Analysis"), icon="play_arrow", on_click=start_analysis).props("unelevated color=indigo")

        def render_evidence():
            proj = current_project()
            if not proj:
                ui.label(tr("먼저 대시보드에서 프로젝트를 선택하세요.", "Select a project first.")).classes("text-slate-400")
                return
            summary = get_project_summary(proj, base_dir)
            runs = summary["runs"]
            out_dir = current_out_dir(proj)

            with ui.row().classes("w-full items-center justify-between mb-3 flex-wrap gap-2"):
                ui.label(tr(f"근거 탐색 · {proj['name']}", f"Evidence Explorer · {proj['name']}")).classes("text-2xl font-bold")
                if runs:
                    run_opts = {r["path"]: r["name"] for r in runs}
                    cur_str = str(out_dir)
                    if cur_str not in run_opts:
                        run_opts[cur_str] = Path(cur_str).name
                    ui.select(
                        options=run_opts,
                        value=cur_str,
                        label=tr("실행 결과 선택", "Select Run"),
                        on_change=lambda e: (state.__setitem__("selected_run_dir", e.value), content_area.refresh()),
                    ).classes("w-60").props("dense outlined")

            artifacts = read_run_artifacts(out_dir)
            analysis = artifacts["analysis"]
            evidence = artifacts["evidence"]
            excluded = artifacts["excluded"]
            usage = artifacts["usage"]

            if not analysis and not evidence:
                ui.label(tr("아직 생성된 분석 결과가 없습니다. 분석 실행 탭에서 실행하세요.",
                            "No analysis results yet. Run analysis first.")).classes("text-slate-400")
                return

            # Summary banner
            with ui.card().classes("w-full p-4 mb-4 border border-slate-800 bg-slate-900/80"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-4"):
                    with ui.row().classes("items-center gap-3"):
                        status_txt = analysis["status"] if analysis else "-"
                        ui.badge(status_txt, color="positive" if status_txt == "후보 제시" else "amber").classes("text-sm px-3 py-1")
                        ui.label(f"{tr('검증 근거', 'Verified')}: {len(evidence)}건").classes("text-sm font-semibold")
                        ui.label(f"{tr('제외 감사', 'Excluded')}: {len(excluded)}건").classes("text-sm text-slate-400")
                    if usage:
                        ui.label(f"{tr('누적 비용', 'Cost')}: ${usage.get('estimated_charge_usd', 0):.5f}").classes("text-sm text-emerald-300 font-semibold")

            if analysis:
                with ui.row().classes("w-full gap-4 items-stretch flex-wrap mb-4"):
                    for idx, cand in enumerate(analysis.get("candidates", []), 1):
                        with ui.card().classes("flex-1 min-w-[20rem] p-4 border border-slate-800"):
                            with ui.row().classes("w-full items-center justify-between mb-2"):
                                ui.label(f"{idx}. {cand['family']}").classes("font-bold text-base")
                                ui.badge(f"{cand['period']} · {cand['confidence']}", color="indigo")
                            ui.label(tr("지지 근거", "Support")).classes("text-xs font-semibold text-emerald-400 mt-1")
                            for cl in cand.get("support", []):
                                ui.label("• " + cl["text"]).classes("text-xs text-slate-200")
                                with ui.row().classes("gap-1 flex-wrap mb-1"):
                                    for eid in cl.get("evidence", []):
                                        ui.button(
                                            eid,
                                            on_click=lambda target_id=eid: (state.__setitem__("evidence_filter_id", target_id), content_area.refresh()),
                                        ).props("dense flat size=xs color=indigo")
                            if cand.get("against"):
                                ui.label(tr("반대 근거", "Against")).classes("text-xs font-semibold text-rose-400 mt-2")
                                for cl in cand["against"]:
                                    ui.label("• " + cl["text"]).classes("text-xs text-slate-300")

                if analysis.get("rejected") or analysis.get("conflicts") or analysis.get("questions"):
                    with ui.expansion(tr("배제 가설 · 상충 발언 · 추가 확인 질문 · 한계",
                                         "Rejected Hypotheses, Conflicts, Questions & Limits")).classes("w-full mb-4 border border-slate-800 rounded"):
                        for rej in analysis.get("rejected", []):
                            ui.label(f"[배제] {rej['family']} ({rej['period']}): {rej['reason']}").classes("text-xs text-slate-300")
                        for conf in analysis.get("conflicts", []):
                            ui.label(f"[상충] {conf['text']} ({', '.join(conf['evidence'])})").classes("text-xs text-amber-300")
                        for q in analysis.get("questions", []):
                            ui.label(f"[질문] {q}").classes("text-xs text-sky-300")
                        for lim in analysis.get("limits", []):
                            ui.label(f"[한계] {lim}").classes("text-xs text-slate-400")

            with ui.tabs().classes("w-full") as sub_tabs:
                t_ver = ui.tab(tr(f"검증 근거 ({len(evidence)})", f"Verified ({len(evidence)})"))
                t_exc = ui.tab(tr(f"제외 사유 ({len(excluded)})", f"Excluded ({len(excluded)})"))
                t_md = ui.tab(tr("보고서 (report.md)", "Report (report.md)"))

            with ui.tab_panels(sub_tabs, value=t_ver).classes("w-full bg-transparent"):
                with ui.tab_panel(t_ver).classes("p-0 pt-3"):
                    with ui.row().classes("w-full gap-2 items-center mb-3 flex-wrap"):
                        ui.input(
                            placeholder=tr("인용/관찰/ID 검색...", "Search quote/observation/ID..."),
                            value=state["evidence_search"],
                            on_change=lambda e: (state.__setitem__("evidence_search", e.value), verified_list.refresh()),
                        ).classes("flex-1 min-w-[14rem]").props("dense outlined clearable")
                        ui.select(
                            options=["전체", "현재", "과거", "불명"],
                            value=state["evidence_period"],
                            label=tr("시점", "Period"),
                            on_change=lambda e: (state.__setitem__("evidence_period", e.value), verified_list.refresh()),
                        ).classes("w-32").props("dense outlined")
                        if state["evidence_filter_id"]:
                            ui.button(
                                f"ID 필터 해제: {state['evidence_filter_id']}",
                                icon="close",
                                on_click=lambda: (state.__setitem__("evidence_filter_id", ""), content_area.refresh()),
                            ).props("dense outline color=amber")

                    @ui.refreshable
                    def verified_list():
                        q = (state["evidence_search"] or "").lower()
                        per = state["evidence_period"]
                        fid = state["evidence_filter_id"]
                        filtered = [
                            e for e in evidence
                            if (not fid or e["id"] == fid)
                            and (per == "전체" or e["period"] == per)
                            and (not q or q in e["quote"].lower() or q in e["observation"].lower() or q in e["id"].lower())
                        ]
                        ui.label(f"{len(filtered)}건 표시").classes("text-xs text-slate-400 mb-2")
                        for e in filtered[:150]:
                            with ui.card().classes("w-full p-3 mb-2 border border-slate-800 bg-slate-900/70"):
                                with ui.row().classes("w-full items-center justify-between"):
                                    ui.label(f"{e['id']} · #{e['message']} · {e['timestamp'][:16]}").classes("text-xs text-indigo-300 font-mono")
                                    ui.badge(f"{e['kind']} · {e['strength']} · {e['period']}", color="slate")
                                ui.label(f"“{e['quote']}”").classes("text-sm font-medium my-1")
                                ui.label(e["observation"]).classes("text-xs text-slate-400")
                                if e.get("context"):
                                    with ui.expansion(tr(f"앞뒤 문맥 ({len(e['context'])})", f"Context ({len(e['context'])})")).classes("mt-1"):
                                        for ctx in e["context"]:
                                            who = "대상" if ctx["role"] == "target" else "상대"
                                            ui.label(f"[{who} #{ctx['message']}] {ctx['text']}").classes("text-xs text-slate-300")

                    verified_list()

                with ui.tab_panel(t_exc).classes("p-0 pt-3"):
                    if not excluded:
                        ui.label(tr("기록된 제외 항목이 없습니다 (v0.1 결과이거나 제외 건수 0건).",
                                    "No excluded audit log found (v0.1 output or 0 exclusions).")).classes("text-sm text-slate-400")
                    else:
                        with ui.row().classes("w-full gap-2 items-center mb-3"):
                            ui.input(
                                placeholder=tr("제외된 인용 또는 사유 검색...", "Search excluded quote or reason..."),
                                value=state["excluded_search"],
                                on_change=lambda e: (state.__setitem__("excluded_search", e.value), excluded_list.refresh()),
                            ).classes("flex-1").props("dense outlined clearable")
                            ui.select(
                                options=["전체", "refine", "review"],
                                value=state["excluded_stage"],
                                label="Stage",
                                on_change=lambda e: (state.__setitem__("excluded_stage", e.value), excluded_list.refresh()),
                            ).classes("w-32").props("dense outlined")

                        @ui.refreshable
                        def excluded_list():
                            q = (state["excluded_search"] or "").lower()
                            stg = state["excluded_stage"]
                            items = [
                                item for item in excluded
                                if (stg == "전체" or item["stage"] == stg)
                                and (not q or q in item["quote"].lower() or q in item["reason"].lower())
                            ]
                            for item in items[:150]:
                                with ui.card().classes("w-full p-3 mb-2 border border-slate-800"):
                                    with ui.row().classes("w-full items-center justify-between"):
                                        ui.badge(f"{item['stage']} · {item['reason']}", color="amber")
                                        ui.label(f"#{item['message']}").classes("text-xs text-slate-400")
                                    ui.label(item["quote"]).classes("text-sm mt-1")
                                    ui.label(item["observation"]).classes("text-xs text-slate-400")

                        excluded_list()

                with ui.tab_panel(t_md).classes("p-0 pt-3"):
                    if artifacts["report_text"]:
                        ui.markdown(artifacts["report_text"]).classes("w-full p-4 rounded border border-slate-800 bg-slate-900/60")
                    else:
                        ui.label("report.md 없음").classes("text-slate-400")

        def render_history():
            proj = current_project()
            if not proj:
                ui.label(tr("먼저 대시보드에서 프로젝트를 선택하세요.", "Select a project first.")).classes("text-slate-400")
                return
            out_dir = current_out_dir(proj)
            artifacts = read_run_artifacts(out_dir)
            ui.label(tr(f"작업 기록 · {proj['name']}", f"Job History · {proj['name']}")).classes("text-2xl font-bold mb-1")
            ui.label(f"Output: {artifacts['out_dir']}").classes("text-xs text-slate-400 mb-4")

            usage = artifacts["usage"]
            if usage:
                with ui.card().classes("w-full p-4 mb-4 border border-slate-800"):
                    ui.label(tr("토큰 및 비용 정산", "Token & Cost Ledger")).classes("font-bold mb-2")
                    with ui.row().classes("gap-6 flex-wrap text-sm"):
                        ui.label(f"Input: {usage.get('input_tokens', 0):,}")
                        ui.label(f"Cached: {usage.get('cached_tokens', 0):,}")
                        ui.label(f"Cache Write: {usage.get('cache_write_tokens', 0):,}")
                        ui.label(f"Output: {usage.get('output_tokens', 0):,}")
                        ui.label(f"Charge: ${usage.get('estimated_charge_usd', 0):.5f}")
                        ui.label(f"Reserved: ${usage.get('reserved_upper_usd', 0):.5f}")
                        ui.label(f"Uncertain: ${usage.get('uncertain_upper_usd', 0):.5f}")
                        ui.label(f"Mode: {usage.get('mode', '-')}")

            if artifacts["jobs"]:
                ui.label(tr("체크포인트 작업 상태 (checkpoint.db)", "Checkpoint Jobs")).classes("font-bold mb-2")
                ui.table(
                    columns=[
                        {"name": "phase", "label": "Phase", "field": "phase"},
                        {"name": "state", "label": "State", "field": "state"},
                        {"name": "count", "label": "Count", "field": "count"},
                        {"name": "tokens", "label": "Tokens", "field": "tokens"},
                    ],
                    rows=artifacts["jobs"],
                ).classes("w-full mb-4")

            if artifacts["batches"]:
                ui.label(tr("Batch 접수 이력", "Batch Submissions")).classes("font-bold mb-2")
                ui.table(
                    columns=[
                        {"name": "tag", "label": "run_tag", "field": "tag"},
                        {"name": "remote", "label": "Remote Batch ID", "field": "remote"},
                        {"name": "file", "label": "File ID", "field": "file"},
                        {"name": "state", "label": "State", "field": "state"},
                    ],
                    rows=artifacts["batches"],
                ).classes("w-full")

        def render_settings():
            ui.label(tr("설정", "Settings")).classes("text-2xl font-bold mb-4")
            has_key, masked_key = _read_api_key_masked()
            with ui.card().classes("w-full max-w-2xl p-4 mb-4 border border-slate-800"):
                ui.label("OpenAI API Key (.env)").classes("font-bold mb-1")
                ui.label(
                    tr(f"현재 상태: {'설정됨 (' + masked_key + ')' if has_key else '미설정'}",
                       f"Status: {'Configured (' + masked_key + ')' if has_key else 'Not configured'}")
                ).classes("text-sm text-slate-300 mb-2")
                key_in = ui.input(
                    label=tr("새 OPENAI_API_KEY 입력 후 저장", "Enter new OPENAI_API_KEY"),
                    password=True,
                    password_toggle_button=True,
                ).classes("w-full mb-2").props("dense outlined")

                def save_key():
                    if not key_in.value.strip():
                        return
                    _write_api_key(key_in.value.strip())
                    key_in.value = ""
                    ui.notify(tr(".env에 API 키를 저장했습니다.", "Saved API key to .env."), type="positive")
                    content_area.refresh()

                ui.button(tr("API 키 저장", "Save API Key"), on_click=save_key).props("unelevated color=indigo dense")

            with ui.card().classes("w-full max-w-2xl p-4 border border-slate-800"):
                ui.label("config.toml").classes("font-bold mb-2")
                cfg_text = Path(config_path).read_text(encoding="utf-8")
                cfg_area = ui.textarea(value=cfg_text).classes("w-full font-mono text-xs").props("outlined rows=14")

                def save_global_cfg():
                    try:
                        # Validate before overwriting config.toml
                        tmp = Path(config_path).with_suffix(".toml.tmp")
                        tmp.write_text(cfg_area.value, encoding="utf-8")
                        Config.read(tmp)
                        os.replace(tmp, config_path)
                        ui.notify(tr("config.toml 저장 및 검증 완료", "Validated & saved config.toml"), type="positive")
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                ui.button(tr("config.toml 저장", "Save config.toml"), on_click=save_global_cfg).props("outline dense class=mt-2")

        @ui.refreshable
        def content_area():
            tab = state["tab"]
            if tab == "dashboard":
                render_dashboard()
            elif tab == "data":
                render_data()
            elif tab == "run":
                render_run()
            elif tab == "evidence":
                render_evidence()
            elif tab == "history":
                render_history()
            elif tab == "settings":
                render_settings()

        with ui.column().classes("w-full max-w-7xl mx-auto p-6"):
            content_area()


def main():
    parser = argparse.ArgumentParser(description="Discord Analysis Studio (NiceGUI)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-show", action="store_true", help="브라우저 자동 열기 비활성화")
    parser.add_argument("--native", action="store_true", help="데스크톱 창 모드(pywebview 필요)")
    args = parser.parse_args()

    build_studio()
    ui.run(
        host=args.host,
        port=args.port,
        title="Discord Analysis Studio",
        reload=False,
        show=not args.no_show,
        native=args.native,
    )


if __name__ == "__main__":
    main()

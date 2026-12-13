"""HTTP integration tests using real boards, vendor PDFs and the offline ECO preflight."""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import shutil
import tempfile
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from specguard_eda import cli_bridge, eco_transaction, web_workbench as web
from specguard_eda.eprj3_parser import load_board_snapshot
from specguard_eda.models import EcoAuditReport


ROOT = Path(__file__).resolve().parents[1]
LDO = "cases/Case1_Industrial_DualLDO_Board"
MOS = "cases/Case2_Dual_MOSFET_LoadSwitch_Board"
LDO_INPUT = "cases/conditions/case3_dual_u3_u7.json"
MOS_INPUT = "cases/conditions/case5_dual_mosfet_q1_q2.json"


@pytest.fixture(scope="module")
def repo():
    # All runtime writes, including the engine's full dry-run copy, go to this temporary repo.
    with tempfile.TemporaryDirectory(prefix="specguard-ui-") as directory:
        root = Path(directory).resolve()
        for group in ("cases", "datasheets", "reports/showcase"):
            shutil.copytree(ROOT / group, root / group)
        if (ROOT / "docs/assets").is_dir():
            shutil.copytree(ROOT / "docs/assets", root / "docs/assets")
        yield root


@contextmanager
def running(root, extra_projects=()):
    with web.create_workbench_server(root, port=0, extra_projects=extra_projects) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False, timeout=60) as client:
                yield client
        finally:
            server.shutdown()
            thread.join(timeout=10)
            assert not thread.is_alive()


@pytest.fixture(scope="module")
def client(repo):
    with running(repo) as client:
        yield client


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A workbench test tried to launch lceda-pro")

    monkeypatch.setattr(cli_bridge.LcedaCliBridge, "_run_json", forbidden)


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def conditions(repo, path):
    return json.loads((repo / path).read_text(encoding="utf-8"))["conditions"]


def statuses(data):
    return {r["refdes"]: r["status"] for r in data["results"]}


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            assert attrs["id"] not in self.elements
            self.elements[attrs["id"]] = (tag, attrs)
        self.links.extend(attrs[k] for k in ("href", "src") if attrs.get(k))


def test_chinese_single_page_and_confirmation_controls(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for text in ("SpecGuard-EDA", "#嘉立创EDA AI生态热身赛", "工程拓扑透视", "跨手册交互签核实验室",
                 "事务级 ECO 沙箱", "正式归档与视觉证据", "ambient_temp_max_c"):
        assert text in response.text
    page = Page()
    page.feed(response.text)
    for panel in ("inspect", "lab", "eco", "archive"):
        assert page.elements[panel][0] == "section"
        assert f"#{panel}" in page.links
    assert page.elements["confirm"][1]["type"] == "checkbox"
    assert "disabled" in page.elements["commit"][1]
    assert "sandbox" in page.elements["archive-frame"][1]
    assert not any(link.startswith(("http:", "https:", "//")) for link in page.links)


def test_dynamic_overview_and_explicit_doctor(client, repo, monkeypatch):
    calls = []

    class Probe:
        def doctor(self):
            calls.append("doctor")
            return {"ok": True, "value": {"connected": False}}

    monkeypatch.setattr(web, "LcedaCliBridge", Probe)
    data = ok(client.get("/api/overview"))
    assert data["cli"] is None and calls == []
    assert {x["path"] for x in data["projects"]} == {p.relative_to(repo).as_posix() for p in (repo/"cases").rglob("*.eprj3")}
    assert {x["path"] for x in data["datasheets"]} == {p.relative_to(repo).as_posix() for p in (repo/"datasheets").rglob("*.pdf")}
    assert {x["id"] for x in data["presets"]} == {"case1", "case2", "case3", "case4", "case5_thermal"}
    assert next(p for p in data["presets"] if p["id"] == "case1")["conditions"] == conditions(repo, LDO_INPUT)
    assert ok(client.get("/api/overview?check_cli=0"))["cli"] is None and calls == []
    assert ok(client.get("/api/overview?check_cli=1"))["cli"]["value"]["connected"] is False
    assert calls == ["doctor"]


def test_real_report_previews_and_live_image_discovery(client, repo):
    data = ok(client.get("/api/overview"))
    assert {"case1_dual_ldo_eco", "case2_dual_mosfet_eco", "case3_heldout_domestic_ldo"} <= {
        Path(r["path"]).parent.name for r in data["reports"]}
    for item in data["reports"]:
        report = client.get(item["url"])
        assert report.status_code == 200
        assert report.content == (repo / item["path"]).read_bytes()
        assert "sandbox" in report.headers["content-security-policy"]
    pngs = {p.relative_to(repo).as_posix() for p in (repo/"docs/assets").rglob("*.png")}
    assert pngs <= {a["path"] for a in data["assets"]}
    for asset in data["assets"]:
        response = client.get(asset["url"])
        assert response.status_code == 200 and response.content == (repo / asset["path"]).read_bytes()
    image = repo / "docs/assets/对照 图/PCB 改前.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO6pmAoAAAAASUVORK5CYII="))
    try:
        asset = next(a for a in ok(client.get("/api/overview"))["assets"] if a["path"] == image.relative_to(repo).as_posix())
        served = client.get(asset["url"])
        assert served.status_code == 200 and served.content == image.read_bytes()
        assert served.headers["content-type"] == "image/png"
    finally:
        image.unlink()


def test_empty_checkout_and_optional_asset_directory():
    with tempfile.TemporaryDirectory(prefix="empty-specguard-") as directory, running(directory) as client:
        data = ok(client.get("/api/overview"))
        assert all(data[k] == [] for k in ("projects", "datasheets", "reports", "assets", "presets"))
        assert client.get("/assets/missing.png").status_code == 404


@pytest.mark.parametrize(("project", "refs", "nets"), [
    (LDO, ["U3", "U7"], ["VIN_5V25_A", "VIN_5V80_B"]),
    (MOS, ["Q1", "Q2"], ["VBUS_12V", "VBUS_24V"]),
])
def test_inspect_board_and_topology(client, repo, project, refs, nets):
    index = next((repo/project).glob("*.eprj3"))
    path = index.relative_to(repo).as_posix() if project == LDO else project
    data = ok(client.get("/api/inspect", params={"project": path, "refdes": ",".join(refs)}))
    snap = data["snapshot"]
    expected = load_board_snapshot(repo / project)
    assert snap["bom_groups"] == expected.bom_groups
    assert set(snap["components"]) == set(expected.components)
    assert len(snap["pcb_routing_digest"]) == 64 and snap["pcb_routing_digest"] == expected.pcb_routing_digest
    assert set(data["contexts"]) == set(refs)
    for ref, net in zip(refs, nets):
        ctx = data["contexts"][ref]
        assert ctx["supply_net"] == net and ctx["output_net"] and ctx["en_net"]
        assert ctx["associated_caps"] and ctx["pcb_component"]["pad_nets"]
        if project == MOS:
            assert ctx["gate_net"] == ctx["en_net"] and ctx["source_net"] == "GND"
            assert ctx["drain_net"] == ctx["output_net"]
    assert client.get("/api/inspect", params={"project": path, "refdes": "X999"}).status_code == 404


@pytest.mark.parametrize(("category", "file", "part", "key", "limit"), [
    ("ldo", "tlv755p.pdf", "TLV75533PDBVR", "vin_rec_max", 5.5),
    ("mosfet", "si2302cds.pdf", "Si2302CDS-T1-GE3", "vds_max", 20),
])
def test_extract_vendor_pdf_and_open_cited_page(client, repo, category, file, part, key, limit):
    sheet = ok(client.post("/api/extract", json={"category": category, "pdf": f"datasheets/{file}", "part_number": part}))
    assert sheet["part_number"].upper() == part.upper() and sheet["pinout"]
    parameter = sheet["params"][key]
    assert parameter["max_value"] == limit
    evidence = parameter["evidence"]
    assert evidence["doc_revision"] == sheet["doc_revision"] and sheet["doc_revision"]
    assert evidence["section"] and evidence["quote"].strip() and evidence["page"] > 0
    assert Path(evidence["datasheet_file"]).name == file
    response = client.get(f"/datasheets/{file}#page={evidence['page']}")
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.content == (repo/"datasheets"/file).read_bytes()


@pytest.mark.parametrize(("preset", "expected"), [
    ("case1", {"U3": "PASS", "U7": "REJECT"}),
    ("case2", {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}),
    ("case4", {"U3": "MANUAL_REVIEW"}),
])
def test_engine_results_and_manual_guidance(client, preset, expected):
    data = ok(client.post("/api/signoff", json={"preset": preset}))
    assert statuses(data) == expected
    assert all(r["supply_net"] and r["checks"] for r in data["results"])
    assert all(g["action"] and g["issue"] for g in data["manual_rework_guidance"])
    assert {g["refdes"] for g in data["manual_rework_guidance"]} == {r for r, s in expected.items() if s != "PASS"}
    if preset == "case4":
        assert any(c["missing_evidence"] for c in data["results"][0]["checks"])
    else:
        key, margin = ("vin_rec_max", -0.30) if preset == "case1" else ("vds_max", -4.0)
        check = next(c for c in data["results"][1]["checks"] if c["check_id"] == key)
        assert check["margin"] == margin and f"{margin:.2f}" in check["formula"]
        assert all(e["section"] and e["quote"] and e["page"] for e in check["evidence"])


@pytest.mark.parametrize(("preset", "path", "field", "low", "high"), [
    ("case1", LDO_INPUT, "vin_max_v", 5.25, 5.80),
    ("case2", MOS_INPUT, "vds_max_v", 12.0, 24.0),
])
def test_per_refdes_slider_recalculates_and_preserves_inputs(client, repo, preset, path, field, low, high):
    rows = conditions(repo, path)
    rows[0][field], rows[1][field] = high, low
    rows[0]["ambient_temp_max_c"] = 25
    data = ok(client.post("/api/signoff", json={"preset": preset, "conditions": rows}))
    assert statuses(data) == {rows[0]["refdes"]: "REJECT", rows[1]["refdes"]: "PASS" if preset == "case1" else "MANUAL_REVIEW"}
    assert data["conditions"][0][field] == high and data["conditions"][0]["ambient_temp_max_c"] == 25


def test_explicit_inputs_and_condition_file(client):
    data = ok(client.post("/api/signoff", json={
        "category": "mosfet", "project": MOS, "orig_pdf": "datasheets/ao3400a.pdf", "orig_part": "AO3400A",
        "cand_pdf": "datasheets/si2302cds.pdf", "cand_part": "Si2302CDS-T1-GE3", "conditions": MOS_INPUT,
    }))
    assert statuses(data) == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}


def test_inline_edits_take_precedence_over_preset_file(client):
    preset = next(p for p in ok(client.get("/api/overview"))["presets"] if p["id"] == "case1")
    assert "conditions_path" in preset
    preset["conditions"][0]["vin_max_v"] = 5.8
    assert statuses(ok(client.post("/api/signoff", json=preset))) == {"U3": "REJECT", "U7": "REJECT"}


def test_workbench_signoff_and_eco_honor_strict_thermal_scope(client):
    payload = {"preset": "case1", "require_thermal_check": True}
    result = ok(client.post("/api/signoff", json=payload))["results"][0]
    assert result["status"] == "MANUAL_REVIEW" and result["max_safe_ambient_c"] == 25.85
    assert result["thermal_evaluated"] is False and "25.85 °C" in result["warnings"][0]
    plan = ok(client.post("/api/eco", json=payload))["plan"]
    assert plan == {"replace": [], "preserve": ["U3", "U7"]}
    page = client.get("/").text
    assert 'id="strict-thermal"' in page and 'class="thermal-warning" role="note"' in page


def test_current_mosfet_missing_pinout_prevents_eco_before_editor_dispatch(client, monkeypatch):
    def unexpected_editor():
        pytest.fail("工程在签核阶段已拦截，无需启动编辑器")
    monkeypatch.setattr(eco_transaction, "LcedaCliBridge", unexpected_editor)
    data = ok(client.post("/api/eco", json={"preset": "case2", "dry_run": False, "confirmed": True}))
    assert data["plan"] == {"replace": [], "preserve": ["Q1", "Q2"]}
    assert data["report"]["rolled_back"] and data["report"]["sandbox_project_dir"] is None


@pytest.mark.parametrize("confirmed", [None, False, 1, "true"])
def test_confirmed_must_be_json_true_before_writing(client, repo, confirmed):
    payload = {"preset": "case1", "dry_run": False, "sandbox_root": "reports/workbench/blocked"}
    if confirmed is not None:
        payload["confirmed"] = confirmed
    response = client.post("/api/eco", json=payload)
    assert response.status_code == 400 and response.json()["confirmation_required"] is True
    assert not (repo/"reports/workbench/blocked").exists()


def test_real_dry_run_plan_assertions_and_bom(client, repo):
    digest = eco_transaction.directory_digest(repo / LDO)
    data = ok(client.post("/api/eco", json={"preset": "case1", "dry_run": True}))
    report = data["report"]
    assert data["dry_run"] and report["precheck_clean"] and not report["rolled_back"]
    assert report["errors"] == [] and report["target_refdes_replaced"] == []
    assert data["plan"] == {"replace": ["U3"], "preserve": ["U7"]}
    assert report["diffs"]["planned_replace_refdes"] == ["U3"]
    assert Path(report["sandbox_project_dir"]).resolve().is_relative_to((repo / "reports/workbench").resolve())
    assert eco_transaction.directory_digest(Path(report["sandbox_project_dir"])) == digest
    assert eco_transaction.directory_digest(repo / LDO) == digest
    assert len(data["assertions"]) == 7
    passed = {a["key"] for a in data["assertions"] if a["status"] == "PASS"}
    assert passed == {"precheck_clean", "original_digest_unchanged"}
    assert all(a["status"] == "PENDING" for a in data["assertions"] if a["key"] not in passed)
    assert ["U3", "U7"] in data["bom_before"].values()
    assert data["bom_planned"]["TLV75533PDBVR (C404027)"] == ["U3"]
    assert ["U7"] in data["bom_planned"].values() and data["bom_after"] is None
    assert "<!DOCTYPE html>" in data["html"] and "Dry-Run" in data["html"] and "PENDING" in data["html"]


def test_confirmed_dispatch_uses_engine_with_disconnected_test_bridge(client, repo, monkeypatch):
    calls = []

    class Disconnected:
        def doctor(self):
            calls.append(True)
            return {"ok": True, "value": {"connected": False}}

    monkeypatch.setattr(eco_transaction, "LcedaCliBridge", Disconnected)
    before = eco_transaction.directory_digest(repo / LDO)
    data = ok(client.post("/api/eco", json={"preset": "case1", "dry_run": False, "confirmed": True}))
    assert calls == [True]
    assert data["report"]["rolled_back"] and data["report"]["errors"]
    assert "doctor.connected=false" in data["html"] and data["bom_after"] is None
    assert data["plan"] == {"replace": ["U3"], "preserve": ["U7"]}
    assert eco_transaction.directory_digest(repo / LDO) == before
    response = client.post("/api/export-bom-csv", json={"preset": "case1", "eco_receipt": data["eco_receipt"]})
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert any(r["Designator"] == "U3,U7" and r["ECO_Action"] == "KEPT_ORIGINAL" for r in rows)
    assert not any(r["ECO_Action"] == "REPLACED" for r in rows)


def test_completed_eco_presents_all_seven_measurements_from_archive(client, repo, monkeypatch):
    # Exercise the presentation of a successful native run using its actual archived report.
    archive = repo / "reports/showcase/case1_dual_ldo_eco/eco_audit_report.json"
    completed = EcoAuditReport.model_validate_json(archive.read_bytes())

    def replay(**request):
        assert request["dry_run"] is False and request["candidate_lcsc_or_name"] == "C404027"
        assert [r.refdes for r in request["signoff_results"]] == ["U3", "U7"]
        return completed

    monkeypatch.setattr(web, "execute_transactional_eco", replay)
    data = ok(client.post("/api/eco", json={"preset": "case1", "dry_run": False, "confirmed": True}))
    assert data["report"]["success"] and "ECO SUCCESS" in data["html"]
    assert len(data["assertions"]) == 7 and all(row["status"] == "PASS" for row in data["assertions"])
    assert data["bom_before"] == completed.diffs["bom_before"]
    assert data["bom_after"] == completed.diffs["bom_after"]


def test_eco_recomputes_signoff_and_guards_source_and_target(client):
    data = ok(client.post("/api/eco", json={"preset": "case4", "signoff_results": [{"refdes": "U3", "status": "PASS"}]}))
    assert data["dry_run"] and data["report"]["rolled_back"]
    assert data["plan"] == {"replace": [], "preserve": ["U3"]}
    assert data["report"]["sandbox_project_dir"] is None
    assert client.post("/api/eco", json={"preset": "case1", "candidate_lcsc": "C10488"}).status_code == 400
    assert client.post("/api/eco", json={"preset": "case1", "dry_run": "false"}).status_code == 400
    rows = ok(client.get("/api/overview"))["presets"][0]["conditions"]
    rows[0]["refdes"] = "C1"
    assert client.post("/api/eco", json={"preset": "case1", "conditions": rows}).status_code == 400


@pytest.mark.parametrize(("endpoint", "fields"), [
    ("/api/extract", {"pdf": "datasheets/../cases/test.pdf", "part_number": "any"}),
    ("/api/signoff", {"preset": "case1", "conditions": "../board.json"}),
    ("/api/signoff", {"preset": "case2", "cand_pdf": r"datasheets\..\outside.pdf"}),
    ("/api/eco", {"preset": "case1", "project": "../somewhere"}),
    ("/api/eco", {"preset": "case1", "sandbox_root": "reports/workbench/../../cases"}),
    ("/api/eco", {"preset": "case1", "sandbox_root": "reports/showcase"}),
])
def test_post_paths_are_confined(client, endpoint, fields):
    assert client.post(endpoint, json=fields).status_code in (400, 403)


@pytest.mark.parametrize("url", [
    "/api/inspect?project=../outside", "/api/inspect?project=C%3A%5CWindows",
    "/showcase/%2e%2e/README.md", "/assets/..%5coutside.png", "/datasheets/%2e%2e/README.md",
])
def test_read_paths_are_confined(client, url):
    assert client.get(url).status_code in (400, 403)


def test_project_subtree_and_static_link_boundaries(client, repo):
    with tempfile.TemporaryDirectory(prefix="links-", dir=repo/"cases") as directory:
        project = Path(directory)
        (project/"test.eprj3").write_text("{}", encoding="utf-8")
        inside = project/"unexpected.pdf"
        public = repo/"reports/showcase/link.html"
        try:
            inside.symlink_to(repo/"datasheets/tlv755p.pdf")
            public.symlink_to(repo/"cases/conditions/case4_missing_evidence.json")
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"File links are unavailable on this host: {exc}")
        try:
            assert client.get("/api/inspect", params={"project":project.relative_to(repo).as_posix()}).status_code == 403
            assert client.get("/showcase/link.html").status_code == 403
            assert not any(p["name"] == "link.html" for p in ok(client.get("/api/overview"))["reports"])
        finally:
            public.unlink(missing_ok=True)


def test_invalid_inputs_and_browser_origin(client):
    assert client.post("/api/signoff", json=[]).status_code == 400
    assert client.post("/api/signoff", json={"preset": "case1", "conditions": []}).status_code == 400
    assert client.post("/api/extract", json={"category": "other"}).status_code == 400
    assert client.post("/api/eco", content="{}", headers={"content-type": "text/plain"}).status_code == 415
    assert client.post("/api/eco", json={"dry_run": False, "confirmed": True},
                       headers={"Origin": "http://elsewhere.invalid"}).status_code == 403
    assert client.get("/api/overview", headers={"Host": "elsewhere.invalid"}).status_code == 403
    assert client.get("/api/overview?check_cli=1", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_serve_reports_ephemeral_port_and_closes(repo, monkeypatch):
    server = web.create_workbench_server(repo, port=0)
    opened = []
    monkeypatch.setattr(web, "create_workbench_server", lambda root, host, port: server)
    monkeypatch.setattr(web.webbrowser, "open", opened.append)

    def interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "serve_forever", interrupt)
    web.serve_workbench(repo, port=0, open_browser=True)
    assert opened == [f"http://127.0.0.1:{server.server_port}/"]
    assert server.socket.fileno() == -1


def test_case3_domestic_preset_and_thermal_extract_summary(client):
    sheet = ok(client.post("/api/extract", json={
        "category": "ldo", "pdf": "datasheets/tlv755p.pdf", "part_number": "TLV75533PDBVR",
    }))
    assert sheet["rtheta_ja_c_per_w"] == pytest.approx(231.1, abs=0.1)
    assert sheet["tj_max_c"] == pytest.approx(125.0, abs=0.1)

    data = ok(client.post("/api/signoff", json={"preset": "case3"}))
    assert statuses(data) == {"U1": "PASS"}
    thermal = next(c for c in data["results"][0]["checks"] if c["check_id"] == "thermal_tj")
    assert thermal["status"] == "PASS"


def test_case5_thermal_runaway_preset_and_ambient_slider_flip(client, repo):
    hot = ok(client.post("/api/signoff", json={"preset": "case5_thermal"}))
    assert statuses(hot) == {"U3": "REJECT"}
    checks = {c["check_id"]: c for c in hot["results"][0]["checks"]}
    assert checks["thermal_tj"]["status"] == "REJECT"
    assert checks["thermal_tj"]["margin"] == pytest.approx(-50.129, abs=0.05)
    assert all(c["status"] == "PASS" for cid, c in checks.items() if cid != "thermal_tj")

    cool_rows = conditions(repo, "cases/conditions/case6_thermal_runaway_85c.json")
    cool_rows[0]["ambient_temp_max_c"] = 25.0
    cool = ok(client.post("/api/signoff", json={"preset": "case5_thermal", "conditions": cool_rows}))
    assert statuses(cool) == {"U3": "PASS"}
    cool_thermal = next(c for c in cool["results"][0]["checks"] if c["check_id"] == "thermal_tj")
    assert cool_thermal["status"] == "PASS" and cool_thermal["margin"] == pytest.approx(9.871, abs=0.05)

    disabled_rows = conditions(repo, "cases/conditions/case6_thermal_runaway_85c.json")
    disabled_rows[0]["ambient_temp_max_c"] = ""
    disabled = ok(client.post("/api/signoff", json={"preset": "case5_thermal", "conditions": disabled_rows}))
    assert statuses(disabled) == {"U3": "PASS"}
    assert all(c["check_id"] != "thermal_tj" for c in disabled["results"][0]["checks"])


def test_html_includes_ta_slider_and_thermal_summary(client):
    html_text = client.get("/").text
    assert 'data-range="ambient_temp_max_c"' in html_text
    assert "rtheta_ja_c_per_w" in html_text
    assert "thermal_tj" in html_text


def test_html_includes_plain_summary_card_and_four_step_guide(client):
    html_text = client.get("/").text
    assert 'id="plain-summary-card"' in html_text
    assert "renderPlainSummary()" in html_text
    assert "四步上手指引" in html_text
    assert "看懂板子接线" in html_text


PIN_NOTE = "已按工程核对记录 SG-Q1-07 确认封装顶视编号及栅、源、漏连接。"
PIN_ATTESTATION = {"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"},
                   "reviewer": "EE-QA", "note": PIN_NOTE}


def test_cli_grants_only_named_external_projects_and_revalidates_trees(repo, tmp_path):
    original = shutil.copytree(repo / LDO, tmp_path / "第一块板")
    other = shutil.copytree(repo / MOS, tmp_path / "第二块板")
    with running(repo, [original, other]) as http:
        items = [p for p in ok(http.get("/api/overview"))["projects"] if p["path"].startswith("external/")]
        assert len(items) == 2 and all(str(tmp_path) not in str(p) for p in items)
        token = next(p["path"] for p in items if p["name"] == next(original.glob("*.eprj3")).name)
        args = {"preset": "case1", "project": token}
        data = ok(http.post("/api/inspect", json={"project": token, "refdes": ["U3", "U7"]}))
        assert data["snapshot"]["project_dir"] == token and data["risk_radar"]["total_components"] == 16
        assert statuses(ok(http.post("/api/signoff", json=args))) == {"U3": "PASS", "U7": "REJECT"}
        assert ok(http.post("/api/draft-conditions", json={**args, "refdes": ["U7"]}))["conditions"][0]["vin_max_v"] == 5.8
        assert ok(http.post("/api/compare", json={**args, "candidates": [["datasheets/tlv755p.pdf", "TLV75533PDBVR"]]}))["project_dir"] == token
        before = eco_transaction.directory_digest(original)
        assert ok(http.post("/api/eco", json=args))["plan"]["replace"] == ["U3"]
        assert eco_transaction.directory_digest(original) == before
        for name in (str(original), str(other.parent), token + "/../other", "external/no-such/board.eprj3", "../outside", r"C:\Windows"):
            assert http.get("/api/inspect", params={"project": name}).status_code == 403
        link = original / "sch" / "unexpected"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(other), str(link))
        else:
            link.symlink_to(other, target_is_directory=True)
        try:
            assert http.post("/api/inspect", json={"project": token}).status_code == 403
            assert http.post("/api/eco", json=args).status_code == 403
        finally:
            link.rmdir() if os.name == "nt" else link.unlink()
        (original / "second.eprj3").write_text("{}")
        assert http.post("/api/inspect", json={"project": token}).status_code == 400
    # Launching from a source tree must not store uploads or ECO outputs in that tree.
    with running(other, [other]) as http:
        assert http.post("/api/upload-pdf?filename=source.pdf", content=b"%PDF-1.7",
                         headers={"Content-Type": "application/pdf"}).status_code == 403
        assert http.post("/api/eco", json={"preset": "case2"}).status_code == 403
        assert not (other / "reports").exists()
    with running(repo) as http:
        assert http.post("/api/inspect", json={"project": token}).status_code == 403


@pytest.mark.parametrize("count", [0, 2])
def test_external_authorization_requires_exactly_one_index(tmp_path, count):
    for i in range(count):
        (tmp_path / f"board{i}.eprj3").write_text("{}")
    with pytest.raises(ValueError, match=".eprj3"):
        web.create_workbench_server(ROOT, port=0, extra_projects=[tmp_path])


def test_uploaded_pdf_inventory_grounding_page_and_all_consumers(client, repo):
    pdf = (repo / "datasheets/tlv755p.pdf").read_bytes()
    uploaded = ok(client.post("/api/upload-pdf", params={"filename": "补充手册?.PDF"},
                              content=pdf, headers={"Content-Type": "application/pdf"}))
    assert uploaded["name"] == "补充手册_.pdf"
    assert uploaded in ok(client.get("/api/overview"))["datasheets"]
    assert (repo / uploaded["path"]).parent == repo / "reports/workbench/uploads"
    sheet = ok(client.post("/api/extract", json={"pdf": uploaded["path"], "part_number": "TLV75533PDBVR"}))
    ev = sheet["params"]["vin_rec_max"]["evidence"]
    page = client.get(f"{uploaded['url']}#page={ev['page']}")
    assert page.content == pdf and page.headers["Content-Disposition"].startswith("inline")
    assert page.headers["Content-Type"] == "application/pdf" and ev["quote"]
    args = {"preset": "case1", "cand_pdf": uploaded["path"]}
    assert statuses(ok(client.post("/api/signoff", json=args))) == {"U3": "PASS", "U7": "REJECT"}
    ranking = ok(client.post("/api/compare", json=args))["ranking"]
    assert any(row["pdf_path"] == uploaded["path"] and row["pass_count"] == 1 for row in ranking)
    assert ok(client.post("/api/eco", json=args))["plan"]["replace"] == ["U3"]
    assert client.post("/api/export-bom-csv", json=args).content.startswith(b"\xef\xbb\xbfComment,")
    original = ok(client.post("/api/upload-pdf", json={"filename": "原件.pdf", "content_base64":
                  base64.b64encode((repo / "datasheets/tps7a20.pdf").read_bytes()).decode()}))
    assert statuses(ok(client.post("/api/signoff", json={**args, "orig_pdf": original["path"]})))["U3"] == "PASS"


def test_repeated_concurrent_uploads_never_replace_existing_evidence(client):
    def upload(i):
        data = b"%PDF-1.7\n" + str(i).encode()
        entry = ok(client.post("/api/upload-pdf", content=data, params={"filename": "repeat.pdf"},
                               headers={"Content-Type": "application/pdf"}))
        return entry, data
    with ThreadPoolExecutor(max_workers=4) as pool:
        copies = list(pool.map(upload, range(4)))
    assert len({item["path"] for item, _ in copies}) == 4
    assert all(client.get(item["url"]).content == data for item, data in copies)


def test_uploaded_unlisted_part_preserves_identity_gate_and_accepts_user_stock_code(client):
    import pymupdf

    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "New MOSFET family datasheet. Ordering entry pending.")
        pdf = document.tobytes()
    uploaded = ok(client.post("/api/upload-pdf?filename=new-mosfet.pdf", content=pdf,
                              headers={"Content-Type": "application/pdf"}))
    args = {"preset": "case2", "cand_part": "UNLISTED-23", "cand_pdf": uploaded["path"], "candidate_lcsc": "C9876543"}
    output = ok(client.post("/api/eco", json=args))
    assert output["plan"]["replace"] == [] and output["report"]["sandbox_project_dir"] is None
    assert any("candidate.part_number" in c["missing_evidence"] for r in output["report"]["signoff_results"] for c in r["checks"])


@pytest.mark.parametrize(("name", "content", "status"), [
    ("../outside.pdf", b"%PDF-1.7", 403), (r"..\outside.pdf", b"%PDF-1.7", 403),
    (r"C:\Windows\outside.pdf", b"%PDF-1.7", 403), ("NUL.pdf", b"%PDF-1.7", 403),
    ("board.pdf:alternate.pdf", b"%PDF-1.7", 403), ("bad.pdf", b"document", 400), ("bad.html", b"%PDF-1.7", 400),
])
def test_upload_rejects_invalid_data_and_names(client, name, content, status):
    response = client.post("/api/upload-pdf", json={"filename": name, "content_base64": base64.b64encode(content).decode()})
    assert response.status_code == status


def test_upload_routes_keep_body_origin_and_static_path_limits(client):
    headers = {"Content-Type": "application/pdf"}
    assert client.post("/api/upload-pdf", content=b"%PDF-1.4", headers={**headers, "Origin": "http://other.invalid"}).status_code == 403
    assert client.post("/api/upload-pdf", json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/api/upload-pdf", json={"filename": "a.pdf", "content_base64": "??"}).status_code == 400
    assert client.post("/api/upload-pdf", content=b"x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/api/extract", json={"padding": "a" * (256 * 1024)}).status_code == 413
    assert client.post("/api/upload-pdf", content=b"%PDF-" + b"a" * (12 * 1024 * 1024), headers=headers).status_code == 413
    assert client.get("/uploads/%2e%2e/other.pdf").status_code == 403
    assert client.get("/uploads/subdir/other.pdf").status_code == 403
    assert client.post("/api/eco", json={"preset": "case1", "sandbox_root": web._UPLOADS}).status_code == 403


def test_upload_rejects_linked_file_and_directory(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    secret = private / "source.pdf"
    secret.write_bytes(b"%PDF-original")
    root = tmp_path / "repo"
    uploads = root / web._UPLOADS
    uploads.mkdir(parents=True)
    headers = {"Content-Type": "application/pdf"}
    with running(root) as http:
        link = uploads / "alias.pdf"
        link.symlink_to(secret)
        assert http.get("/uploads/alias.pdf").status_code == 403
        assert http.post("/api/upload-pdf?filename=alias.pdf", content=b"%PDF-other", headers=headers).status_code == 403
        assert ok(http.get("/api/overview"))["datasheets"] == []
        link.unlink()
        uploads.rmdir()
        uploads.symlink_to(private, target_is_directory=True)
        assert http.post("/api/upload-pdf?filename=test.pdf", content=b"%PDF-other", headers=headers).status_code == 403
        assert http.get("/uploads/source.pdf").status_code == 403
    assert list(private.iterdir()) == [secret] and secret.read_bytes() == b"%PDF-original"


@pytest.mark.parametrize(("part", "pdf", "preset"), [
    ("AP2112K-3.3TRG1", "datasheets/ap2112.pdf", "case1"), ("DMG2302U", "datasheets/dmg2302u.pdf", "case2"),
])
def test_new_candidate_accepts_engineer_library_number(client, part, pdf, preset):
    args = {"preset": preset, "cand_pdf": pdf, "cand_part": part, "candidate_lcsc": "C123456"}
    if preset == "case1":
        args["manual_overrides"] = [{"target": "candidate", "field": field, "value": value,
                                     "reviewer": "EE-QA", "note": "测试用工程核对记录"}
                                    for field, value in (("tj_min", -40), ("tj_max", 125), ("cout_min_uf", 1))]
    else:
        args["manual_overrides"] = [PIN_ATTESTATION, {**PIN_ATTESTATION, "target": "candidate"}]
    eco = ok(client.post("/api/eco", json=args))
    assert eco["bom_planned"][part + " (C123456)"] == (["U3", "U7"] if preset == "case1" else ["Q1"])
    assert eco["report"]["precheck_clean"]
    response = client.post("/api/export-bom-csv", json=args)
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert [row["LCSC Part"] for row in rows if row["ECO_Action"] == "REPLACED"] == ["C123456"]


@pytest.mark.parametrize("code", ["C00001", "C123", "c12345", "C12A45", "C１２３４", True])
def test_new_candidate_still_requires_valid_library_number(client, code):
    args = {"preset": "case2", "cand_part": "DMG2302U", "cand_pdf": "datasheets/dmg2302u.pdf", "candidate_lcsc": code}
    for endpoint in ("/api/eco", "/api/export-bom-csv"):
        assert client.post(endpoint, json=args).status_code == 400


def test_manual_evidence_recalculates_only_this_request_and_flows_to_eco(client, repo):
    args = {"preset": "case2", "manual_overrides": [PIN_ATTESTATION]}
    before = eco_transaction.directory_digest(repo / MOS)
    data = ok(client.post("/api/signoff", json=args))
    assert statuses(data) == {"Q1": "PASS", "Q2": "REJECT"}
    q1, q2 = data["results"]
    power = next(c for c in q1["checks"] if c["check_id"] == "rds_on_power")
    assert power["selected_rds_on_tier"]["vgs_test_v"] == 2.5 and power["selected_rds_on_tier"]["rds_on_max_mohm"] == 75
    assert power["margin"] == 0.602 and next(c for c in q2["checks"] if c["check_id"] == "vds_max")["margin"] == -4
    for result in (q1, q2):
        assert any("original.pinout" in w and PIN_NOTE in w for w in result["warnings"])
        e = next(e for e in result["checks"][0]["evidence"] if e["table_or_clause"] == "[MANUAL_OVERRIDE]")
        assert (e["section"], e["quote"], e["page"], e["datasheet_file"]) == ("Engineer Attestation (人工核对补证)", PIN_NOTE, 0, "")
    eco = ok(client.post("/api/eco", json=args))
    assert eco["report"]["precheck_clean"] and eco["report"]["diffs"]["original_digest_unchanged"]
    assert eco["plan"] == {"replace": ["Q1"], "preserve": ["Q2"]}
    assert eco["bom_planned"]["AO3400A (C20917)"] == ["Q2"]
    assert next(refs for part, refs in eco["bom_planned"].items() if "(C10488)" in part) == ["Q1"]
    assert PIN_NOTE in eco["html"] and "P.0" not in eco["html"]
    receipt = {"eco_receipt": eco["eco_receipt"]}
    assert client.post("/api/export-bom-csv", json={**args, **receipt}).status_code == 200
    assert client.post("/api/export-bom-csv", json={"preset": "case2", **receipt}).status_code == 409
    assert eco_transaction.directory_digest(repo / MOS) == before
    assert statuses(ok(client.post("/api/signoff", json={"preset": "case2"})))["Q1"] == "MANUAL_REVIEW"
    assert not ok(client.post("/api/extract", json={"category": "mosfet", "pdf": "datasheets/ao3400a.pdf", "part_number": "AO3400A"}))["pinout"]


@pytest.mark.parametrize("change", [
    {"note": ""}, {"note": "  \n"}, {"note": 42}, {"target": "result"}, {"field": "part_number"}, {"value": ["G", "S", "D"]},
    {"value": {"1": "G", "2": "", "3": "D"}}, {"target": "candidate", "field": "vds_max", "value": 30},
    {"target": "candidate", "field": "rds_on_max_mohm", "value": 75},
])
def test_invalid_manual_evidence_cannot_authorize_eco(client, change):
    payload = {"preset": "case2", "manual_overrides": [{**PIN_ATTESTATION, **change}]}
    for endpoint in ("/api/signoff", "/api/eco", "/api/export-bom-csv"):
        assert client.post(endpoint, json=payload).status_code == 400


@pytest.mark.parametrize(("preset", "total", "changed", "kept"), [
    ("case1", 16, "U3", "U7"), ("case2", 12, "Q1", "Q2"), ("case3", 6, "U1", None),
])
def test_bom_download_conserves_placements_and_recomputes_signoff(client, preset, total, changed, kept):
    args = {"preset": preset, "manual_overrides": [PIN_ATTESTATION] if preset == "case2" else [],
            "signoff_results": [{"refdes": kept, "status": "PASS"}]}
    response = client.post("/api/export-bom-csv", json=args)
    assert response.status_code == 200 and response.headers["content-type"] == "text/csv; charset=utf-8"
    assert "attachment" in response.headers["content-disposition"] and response.content.startswith(b"\xef\xbb\xbfComment,")
    reader = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")))
    assert reader.fieldnames == ["Comment", "Designator", "Footprint", "LCSC Part", "Manufacturer Part", "Quantity", "ECO_Action", "Notes"]
    rows = list(reader)
    refs = [r for row in rows for r in row["Designator"].split(",")]
    assert len(set(refs)) == len(refs) == sum(int(row["Quantity"]) for row in rows) == total
    replacement, = [r for r in rows if r["ECO_Action"] == "REPLACED"]
    assert replacement["Designator"] == changed and replacement["LCSC Part"] == ("C10488" if preset == "case2" else "C404027")
    if kept:
        original, = [r for r in rows if r["ECO_Action"] == "KEPT_ORIGINAL"]
        assert (original["Designator"], original["LCSC Part"]) == (kept, "C20917" if preset == "case2" else "C2862740")
    if preset == "case2":
        assert PIN_NOTE in replacement["Notes"]
    assert client.post("/api/export-bom-csv", json={**args, "candidate_lcsc": "C99999"}).status_code == 400
    assert client.post("/api/export-bom-csv", json=args, headers={"Origin": "http://elsewhere.invalid"}).status_code == 403

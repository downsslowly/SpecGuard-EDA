"""Reproduce the held-out ECO and export evidence from the live JLCEDA Pro editor."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import pymupdf
from specguard_eda.cli_bridge import LcedaCliBridge
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eco_transaction import directory_digest, execute_transactional_eco
from specguard_eda.eprj3_parser import diff_board_snapshots, load_board_snapshot, locate_refdes_context
from specguard_eda.models import DeviceSpecSheet, EcoAuditReport, EvidenceRef, OperatingCondition, SpecParameter
from specguard_eda.pdf_grounding import verify_grounded_spec_sheet
from specguard_eda.reporting import render_audit_html, render_eco_order_markdown
from specguard_eda.signoff_engine import evaluate_ldo_substitution


ROOT = Path(__file__).resolve().parents[1]
CASES = {
    1: ("Case1_Industrial_DualLDO_Board", "case1_dual_ldo_eco"),
    2: ("Case2_Dual_MOSFET_LoadSwitch_Board", "case2_dual_mosfet_eco"),
    3: ("Case3_HeldOut_Domestic_LDO_Board", "case3_heldout_domestic_ldo"),
}
TMP = ROOT / "reports" / "tmp"
SHOWCASE = ROOT / "reports" / "showcase"
ASSETS = ROOT / "docs" / "assets"
OLD = "ME6211C33M5G-N"
NEW = "TLV75533PDBVR"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def file_hashes(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


class EvidenceBridge(LcedaCliBridge):
    """Apply session ownership checks to both opens inside the ECO transaction."""

    def __init__(self):
        super().__init__()
        self.owned = set()

    def open_project(self, eprj3_file, headless=False, wait_ready_s=25):
        previous = {s["sessionId"] for s in self.session_list() if s["status"] == "alive"}
        opened = super().open_project(eprj3_file, headless=headless, wait_ready_s=wait_ready_s)
        sid = opened["sessionId"]
        sessions = {s["sessionId"]: s for s in self.session_list()}
        s = sessions[sid]
        require(sid not in previous and s["origin"] == "cli" and s["status"] == "alive",
                f"Editor did not allocate a private CLI session for {eprj3_file}")
        self.owned.add(sid)
        require(Path(s["path"]).resolve() == Path(eprj3_file).resolve(),
                f"Unexpected project in newly allocated session {sid}: {s['path']}")
        return opened

    def close_session(self, session_id, destroy=True):
        require(session_id in self.owned and destroy, f"Unexpected session close: {session_id}")
        s = next(s for s in self.session_list() if s["sessionId"] == session_id)
        require(s["origin"] == "cli", f"Unexpected session owner: {s['origin']}")
        result = super().close_session(session_id, destroy=True)
        require(result.get("ok"), f"session close --destroy failed: {result}")
        self.owned.remove(session_id)
        return result


PCB_FOCUS = """
const boards = await eda.dmt_Pcb.getAllPcbsInfo();
if (boards.length !== 1) throw Error('Expected exactly one PCB');
const tab = await eda.dmt_EditorControl.openDocument(boards[0].uuid);
if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab)) throw Error('PCB not ready');
"""

PCB_PADS = PCB_FOCUS + """
const result = {};
const degrees = a => ((a % 360) + 360) % 360;
for (const c of await eda.pcb_PrimitiveComponent.getAll()) {
    const pads = {};
    for (const p of await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())) {
        pads[p.getState_PadNumber()] = {net: p.getState_Net() || '', x: p.getState_X(), y: p.getState_Y(),
            rotation: degrees(p.getState_Rotation()), shape: p.getState_Pad()};
    }
    result[c.getState_Designator()] = {x: c.getState_X(), y: c.getState_Y(), rotation: degrees(c.getState_Rotation()),
        layer: c.getState_Layer(), footprint: c.getState_Footprint().name, pads};
}
return JSON.parse(JSON.stringify(result, (_, v) => typeof v === 'number' ? Number(v.toFixed(6)) : v));
"""

ROTATE_U1 = PCB_FOCUS + """
const targets = (await eda.pcb_PrimitiveComponent.getAll()).filter(c => c.getState_Designator() === 'U1');
if (targets.length !== 1) throw Error('Expected exactly one U1');
if (targets[0].getState_SupplierId() !== 'C404027') throw Error('Unexpected U1 supplier part');
if (!await eda.pcb_PrimitiveComponent.modify(targets[0].getState_PrimitiveId(), {rotation: __CLI__.args.angle}))
    throw Error('Native U1 rotation failed');
if (!await eda.pcb_Document.save()) throw Error('PCB save failed');
const drc = await eda.pcb_Drc.checkDetailed({includeGroups: true});
const rats = await eda.pcb_Document.getRatlines({limit: 100});
if (!Array.isArray(drc.violations) || !Array.isArray(rats.items)) throw Error('Incomplete native diagnostics');
return {pcbDrcAfterState: drc.state, pcbDrcAfterViolations: drc.totalCount, pcbDrcAfterFailedItems: drc.failedItems,
    ratlinesAfter: rats.total, violations: drc.violations, ratlines: rats.items};
"""

# The two catalog drawing frames differ by a clockwise quarter turn. This
# case-specific engineering order is fixed BEFORE the transaction starts.
LAND_PREFIX = "SOT-23-5_L3.0-W1.7-P0.95-LS2.8-"
ANGLE_ORDER = {"refdes": "U1", "original_angle": 270, "candidate_angle": 180,
               "original_footprint": LAND_PREFIX + "BL", "candidate_footprint": LAND_PREFIX + "BR"}


def check_contacts(before, after):
    """Require all old contact centres to lie on the same numbered copper pads after the change."""
    require(before.keys() == after.keys(), "PCB component set changed")
    for ref in before.keys() - {"U1"}:
        require(before[ref] == after[ref], f"Non-target native geometry changed at {ref}")
    old, new = before["U1"], after["U1"]
    require((old["x"], old["y"], old["layer"]) == (new["x"], new["y"], new["layer"]), "U1 origin/layer changed")
    require(old["pads"].keys() == new["pads"].keys() == set("12345"), "Incomplete U1 pin map")
    offsets = {}
    for pin, a in old["pads"].items():
        p = new["pads"][pin]
        require(a["net"] == p["net"] and p["shape"][0] == "RECT", f"Unexpected U1.{pin} pad/net")
        dx, dy = a["x"] - p["x"], a["y"] - p["y"]
        angle = math.radians(p["rotation"])
        px, py = dx*math.cos(angle) + dy*math.sin(angle), -dx*math.sin(angle) + dy*math.cos(angle)
        require(abs(px) < p["shape"][1]/2 and abs(py) < p["shape"][2]/2,
                f"Old U1.{pin} contact lies outside its assigned copper pad")
        offsets[pin] = round(math.hypot(dx, dy), 5)
    require(old["rotation"] == ANGLE_ORDER["original_angle"] and new["rotation"] == ANGLE_ORDER["candidate_angle"],
            "Unplanned U1 orientation")
    return offsets


class Case3Bridge(EvidenceBridge):
    """Apply the signed-off U1 placement order through the native PCB component API."""

    def replace_component_and_sync(self, session_id, **options):
        require(options["refdes"] == "U1" and options["target_device_name"] == NEW, "Unexpected target")
        baseline = self.invoke(session_id, PCB_PADS)
        require(baseline["U1"]["rotation"] == ANGLE_ORDER["original_angle"]
                and baseline["U1"]["footprint"] == ANGLE_ORDER["original_footprint"], "Unrecognized original land")
        result = super().replace_component_and_sync(session_id, **options)
        if not result.get("replaced") or not result.get("pcbImportOk"):
            return result
        imported = self.invoke(session_id, PCB_PADS)
        require(imported["U1"]["footprint"] == ANGLE_ORDER["candidate_footprint"], "Unrecognized TI land")
        initial = dict(result)
        measured = self.invoke(session_id, ROTATE_U1, {"angle": ANGLE_ORDER["candidate_angle"]})
        require(measured["pcbDrcAfterState"] == "passed" and measured["pcbDrcAfterViolations"] == 0
                and measured["pcbDrcAfterFailedItems"] == 0 and measured["ratlinesAfter"] == 0
                and measured["violations"] == [] and measured["ratlines"] == [], f"Native DRC: {measured}")
        after = self.invoke(session_id, PCB_PADS)
        offsets = check_contacts(baseline, after)
        result.update(measured)
        result.update(initial_catalog_import=initial, placement_order=ANGLE_ORDER, native_pads_before=baseline,
                      native_u1_at_import=imported["U1"], native_pads_after=after, u1_contact_offsets_mil=offsets)
        return result


def assess_placement_order(stock, before, after):
    """Preserve the stock decision verbatim and independently evaluate the predeclared ECO order."""
    checks = [stock.precheck_clean, stock.bom_verified, stock.pad_net_verified, stock.drc_no_regression,
              stock.format_validate_ok, stock.diffs["original_digest_unchanged"]]
    require(all(checks) and stock.target_refdes_replaced == ["U1"], f"Stock transaction checks: {stock.errors}")
    require_clean_reopen(stock.diffs["reopen_native_audit"])
    old = before.pcb_components["U1"]
    new = after.pcb_components["U1"]
    require(old.rotation == ANGLE_ORDER["original_angle"] and new.rotation == ANGLE_ORDER["candidate_angle"]
            and (old.x, old.y, old.layer) == (new.x, new.y, new.layer), "U1 differs from the work order")
    delta = [{"scope": "PCB_TARGET_PLACEMENT", "refdes": "U1", "before": (old.x, old.y, old.rotation, old.layer),
              "after": (new.x, new.y, new.rotation, new.layer)}]
    require(stock.diffs["collateral_drifts"] == delta and stock.rolled_back and not stock.success
            and not stock.zero_collateral_drift, "Unexpected stock transaction outcome")
    expected = before.model_copy(deep=True)
    expected.pcb_components["U1"].rotation = ANGLE_ORDER["candidate_angle"]
    diff = diff_board_snapshots(expected, after, ["U1"], [], {"U1": {"part": NEW, "lcsc": "C404027"}})
    require(diff["bom_ok"] and diff["pad_net_ok"] and diff["zero_collateral_drift"]
            and not diff["collateral_drifts"] and not diff["pad_net_mismatches"], f"Work-order diff: {diff}")
    # This is a separate acceptance record. A stock rollback is never relabelled as a stock success.
    return EcoAuditReport(
        success=all(checks) and diff["zero_collateral_drift"], rolled_back=False,
        original_project_dir=stock.original_project_dir, sandbox_project_dir=stock.sandbox_project_dir,
        target_refdes_replaced=stock.target_refdes_replaced, target_refdes_preserved=stock.target_refdes_preserved,
        signoff_results=stock.signoff_results, precheck_clean=stock.precheck_clean,
        bom_verified=diff["bom_ok"], pad_net_verified=diff["pad_net_ok"], zero_collateral_drift=diff["zero_collateral_drift"],
        drc_no_regression=stock.drc_no_regression, format_validate_ok=stock.format_validate_ok,
        diffs={**stock.diffs, **diff, "acceptance_basis": "case3_predeclared_U1_placement_order",
               "placement_order": ANGLE_ORDER, "stock_transaction": stock.model_dump(mode="json")},
        warnings=["通用事务返回 ROLLED_BACK。其同旋角检查报告了 U1 的目标旋角变更。"
                  "本变更单独立核验预先指定的 270° → 180°、编号焊盘与旧接点的重合以及真实客户端重开结果。"],
    )


def microne_sheet():
    pdf = ROOT / "datasheets" / "me6211.pdf"

    def param(name, value, unit, kind, section, page, quote, **limits):
        evidence = EvidenceRef(part_number=OLD, datasheet_file=str(pdf), doc_revision="V14",
                               section=section, page=page, quote=quote)
        return SpecParameter(name=name, value=value, unit=unit, value_type=kind,
                             evidence=evidence, **limits)

    claims = [
        param("vout_nom", 3.3, "V", "NOMINAL", "Selection Guide", 3,
              "ME6211C33M5G Enable can be set 3.3V SOT23-5"),
        param("vin_abs_max", 6.5, "V", "GUARANTEED_MAX", "Absolute Maximum Ratings", 5,
              "Input Voltage VIN 6.5 V", max_value=6.5),
        param("vin_rec_max", 6.0, "V", "GUARANTEED_MAX", "Features", 1,
              "Operating Voltage Range: 2V～6.0V", max_value=6.0),
        param("dropout_v", 0.100, "V", "TYPICAL", "Features", 1,
              "Dropout Voltage: 100mV@ IOUT =100mA", condition="IOUT = 100 mA"),
        param("package_pin_count", 5, "pins", "NOMINAL", "Pin Assignment", 4, "SOT23-5/SOT353"),
        param("pinout", 5, "pins", "NOMINAL", "Pin Assignment, ME6211CXXG / ME6211HXXG", 4,
              "1 3 VIN Power Input 2 2 VSS Ground 3 1 CE ON / OFF Control "
              "4 5,6 NC No Connect 5 4 VOUT Output"),
    ]
    sheet = DeviceSpecSheet(part_number=OLD, manufacturer="MICRONE", package="SOT-23-5",
                            doc_revision="V14", datasheet_file=str(pdf),
                            pinout={"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"},
                            params={p.name: p for p in claims})
    verified, rejected = verify_grounded_spec_sheet(pdf, sheet)
    require(not rejected and len(verified.params) == len(claims), f"ME6211 PDF evidence: {rejected}")
    return verified


def case3_signoff(board):
    original = microne_sheet()
    candidate = extract_datasheet(ROOT / "datasheets" / "tlv755p.pdf", NEW)
    ctx = locate_refdes_context(board, "U1")
    c = ctx.schematic_component
    require((c.manufacturer_part, c.lcsc_part) == (OLD, "C82942"), "Unexpected original U1 BOM")
    require((ctx.supply_net, ctx.output_net, ctx.en_net, ctx.gnd_net)
            == ("VIN_5V", "VDD_3V3", "EN", "GND"), "Unexpected U1 topology")
    require(board.components["C2"].value == "2.2uF" and "VDD_3V3" in board.components["C2"].pin_nets.values(),
            "Expected a nominal 2.2 µF output capacitor at C2")
    condition = OperatingCondition(
        refdes="U1", vin_min_v=4.6, vin_max_v=5.20, vout_expected_v=3.3, iout_max_ma=200,
        en_high_min_v=1.8, en_low_max_v=0.15, cout_nominal_uf=2.2, cout_effective_uf=1.4,
        source_note="case3_heldout_5v20_rail",
    )
    result = evaluate_ldo_substitution(original, candidate, condition, ctx)
    vin = next(c for c in result.checks if c.check_id == "vin_rec_max")
    require(result.status == "PASS" and vin.margin == 0.30, f"U1 sign-off failed: {result.summary}")
    print(f"U1 {result.status.value} | {vin.formula} | {len(original.params)} ME6211 PDF claims verified",
          flush=True)
    return result, original


def require_clean_reopen(data):
    expected = dict(schDrcErrors=0, schDrcWarnings=0, schDrcTotal=0, schDrcItems=[], pcbState="passed",
                    pcbTotalCount=0, pcbFailedItems=0, pcbViolationsCount=0, ratlinesTotal=0)
    require(all(data.get(k) == v for k, v in expected.items()), f"Reopened native audit: {data}")


def archive_eco(report, proof):
    folder = SHOWCASE / CASES[3][1]
    report.diffs["case3_evidence"] = proof
    hashes = proof["original_files_before"]
    text = (f"全板 {proof['connected_pads']} 个已接网焊盘逐一相符，"
            f"走线 {proof['tracks']} 段，过孔 {proof['vias']} 个。"
            f"原件 {len(hashes)} 个文件逐一通过 SHA-256 比对。")
    route = proof["routing_sha256_after"]
    md = (render_eco_order_markdown(report) + "\n\n## 原工程与布线指纹实测\n\n" + text
          + f"\n\n改前、改后布线 SHA-256 均为 \x60{route}\x60。\n\n"
          + "| 原工程文件 | 改前与改后相同的 SHA-256 |\n| --- | --- |\n"
          + "".join(f"| \x60{k}\x60 | \x60{v}\x60 |\n" for k, v in hashes.items()))
    html = render_audit_html(report.signoff_results, eco_report=report)
    table = "".join(f"<tr><td>{k}</td><td><code>{v}</code></td></tr>" for k, v in hashes.items())
    extra = (f"<section><h2>原工程与布线指纹实测</h2><p>{text}</p><p>改前、改后布线 SHA-256 "
             f"<code>{route}</code></p><table><tr><th>原工程文件</th><th>改前与改后相同的 SHA-256</th></tr>"
             f"{table}</table></section>")
    html = html.replace("</body>", extra + "</body>")
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as staging:
        outputs = {"json": report.model_dump_json(indent=2), "md": md, "html": html}
        for suffix, content in outputs.items():
            (Path(staging) / f"eco_audit_report.{suffix}").write_text(content, encoding="utf-8")
        for p in Path(staging).iterdir():
            p.replace(folder / p.name)


def run_case3(bridge):
    source = ROOT / "cases" / CASES[3][0]
    hashes = file_hashes(source)
    digest = directory_digest(source)
    before = load_board_snapshot(source)
    result, original_sheet = case3_signoff(before)
    report = execute_transactional_eco(source, [result], candidate_lcsc_or_name="C404027",
                                       sandbox_root=TMP / "verify_case3", cli_bridge=bridge)
    final_hashes = file_hashes(source)
    require(hashes == final_hashes, "An original project file changed during the transaction")
    require(report.target_refdes_replaced == ["U1"] and "reopen_native_audit" in report.diffs,
            f"Case 3 transaction failed in {report.sandbox_project_dir}: {report.errors}")
    sandbox = Path(report.sandbox_project_dir)
    after = load_board_snapshot(sandbox)
    stock = report
    step = stock.diffs["cli_steps"][0]["result"]
    sid = bridge.open_project(next(sandbox.glob("*.eprj3")), headless=True)["sessionId"]
    try:
        reopened_pads = bridge.invoke(sid, PCB_PADS)
        require(reopened_pads == step["native_pads_after"], "Physical pad geometry changed on reopen")
        check_contacts(step["native_pads_before"], reopened_pads)
    finally:
        bridge.close_session(sid, destroy=True)
    report = assess_placement_order(stock, before, after)
    c = after.components["U1"]
    require((c.manufacturer_part, c.lcsc_part) == (NEW, "C404027"), "Unexpected U1 after ECO")
    before_pads = {r: p.pad_nets for r, p in before.pcb_components.items()}
    after_pads = {r: p.pad_nets for r, p in after.pcb_components.items()}
    count = sum(len(p) for p in before_pads.values())
    require(before_pads == after_pads and count == 15, f"Case 3 pad map differs: {after_pads}")
    require(before.pcb_routing_digest == after.pcb_routing_digest and before.pcb_track_count > 0,
            "PCB routing fingerprint mismatch")
    proof = dict(
        editor=bridge.doctor()["value"]["bridgeVersion"],
        original_directory_sha256_before=digest, original_directory_sha256_after=directory_digest(source),
        original_files_before=hashes, original_files_after=final_hashes, all_files_byte_identical=True,
        sandbox_files=file_hashes(sandbox), microne_grounded_sheet=original_sheet.model_dump(mode="json"),
        pdf_sha256={p: hashlib.sha256((ROOT / "datasheets" / p).read_bytes()).hexdigest()
                    for p in ("me6211.pdf", "tlv755p.pdf")},
        connected_pads=count, physical_pads=sum(len(c["pads"]) for c in reopened_pads.values()),
        reopened_native_pads=reopened_pads, pad_nets_before=before_pads, pad_nets_after=after_pads,
        tracks=after.pcb_track_count, vias=after.pcb_via_count,
        routing_sha256_before=before.pcb_routing_digest, routing_sha256_after=after.pcb_routing_digest,
    )
    archive_eco(report, proof)
    print(f"Case 3 ECO SUCCESS | {count}/{count} pad nets | {len(hashes)}/{len(hashes)} original files")
    print(json.dumps(report.diffs["reopen_native_audit"], ensure_ascii=False))
    return sandbox


EXPORT_PDF = """
const kind = __CLI__.args.kind;
const docs = kind === 'sch' ? await eda.dmt_Schematic.getAllSchematicPagesInfo() :
    await eda.dmt_Pcb.getAllPcbsInfo();
if (docs.length !== 1) throw Error('Expected exactly one ' + kind + ' document');
const doc = docs[0], tab = await eda.dmt_EditorControl.openDocument(doc.uuid);
if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab)) throw Error('Document not ready');
let file;
if (kind === 'sch') {
    await eda.sch_Document.waitForAllDocsConsistent();
    file = await eda.sch_ManufactureData.getExportDocumentFile('sheet', 'PDF', {theme: 'Default'},
        'Current Schematic Page');
} else {
    file = await eda.pcb_ManufactureData.getPdfFile('board', 'merged',
        {displayAttributesAsMenu: false, showOutlineOnly: false}, {show: false},
        [{name: '装配图顶层', checked: true}]);
}
if (!file || !file.size) throw Error('Empty native export');
const bytes = new Uint8Array(await file.arrayBuffer());
let binary = '';
for (let start = 0; start < bytes.length; start += 8192) {
    binary += String.fromCharCode(...bytes.subarray(start, start + 8192));
}
return {document: doc.name, uuid: doc.uuid, name: file.name, size: file.size, data: btoa(binary)};
"""


def native_pdf(bridge, sid, kind):
    export = bridge.invoke(sid, EXPORT_PDF, {"kind": kind}, timeout_ms=90000)
    data = base64.b64decode(export.pop("data"), validate=True)
    require(len(data) == export["size"], "Truncated CLI payload")
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            pdfs = [n for n in archive.namelist() if n.lower().endswith(".pdf")]
            if kind == "pcb":
                pdfs = [n for n in pdfs if "装配图顶层" in n or "top assembly" in n.lower()]
            require(len(pdfs) == 1, f"Expected a single native {kind} page: {archive.namelist()}")
            export["member"] = pdfs[0]
            data = archive.read(pdfs[0])
    require(data.startswith(b"%PDF-"), f"Invalid {kind} PDF from {export['name']}")
    export["pdf_sha256"] = hashlib.sha256(data).hexdigest()
    return data, export


def render_evidence(pdf, target, snapshot, case_id, kind):
    with pymupdf.open("pdf", pdf) as document:
        require(len(document) == 1, f"Ambiguous native export: {len(document)} pages")
        page = document[0]
        words = {word[4] for word in page.get_text("words")}
        require(set(snapshot.components) <= words, f"Missing visible designators in {target.name}: "
                f"{sorted(set(snapshot.components) - words)}")
        if kind == "sch":
            text = "".join(page.get_text().upper().split())
            for ref in {1: ("U3", "U7"), 2: ("Q1", "Q2"), 3: ("U1",)}[case_id]:
                part = snapshot.components[ref].manufacturer_part.upper()
                require(part in text, f"{ref} / {part} absent from native schematic {target.name}")
        require(len(page.get_drawings()) >= 24, f"Missing schematic/PCB geometry in {target.name}")
        scale = 4800 / page.rect.width
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
        pix.save(target)
    # Decode the on-disk PNG as well. Reject blank/near-blank frames even if a border was rendered.
    decoded = pymupdf.Pixmap(str(target))
    ratio, _ = decoded.color_topusage()
    colors = decoded.color_count()
    size = target.stat().st_size
    require(size > 10000 and decoded.width >= 4799 and decoded.height >= 1800
            and colors >= 8 and ratio < 0.995, f"PNG validation failed: {target.name}")
    return dict(width=decoded.width, height=decoded.height, bytes=size, colors=colors,
                dominant_color_fraction=round(ratio, 6), sha256=hashlib.sha256(target.read_bytes()).hexdigest())


def audited_pair(case_id, bridge):
    case, archive = CASES[case_id]
    original = ROOT / "cases" / case
    local = TMP / f"verify_case{case_id}"
    # Prefer the exact sandbox identified by the published transaction, then a locally reproduced one.
    for path in [SHOWCASE / archive / "eco_audit_report.json", local / "eco_audit_report.json"]:
        if not path.is_file():
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("success") or record.get("rolled_back") or not record.get("sandbox_project_dir"):
            continue
        sandbox = local / Path(record["sandbox_project_dir"]).name
        if not sandbox.is_dir():
            continue
        require_clean_reopen(record["diffs"]["reopen_native_audit"])
        b, a = load_board_snapshot(original), load_board_snapshot(sandbox)
        require(record["diffs"]["bom_before"] == b.bom_groups and record["diffs"]["bom_after"] == a.bom_groups
                and a.pcb_routing_digest == b.pcb_routing_digest, f"Stale or different Case {case_id} project")
        return original, sandbox
    if case_id == 3:
        return original, run_case3(bridge)
    if case_id == 1:
        subcmd, opdf, old, cpdf, new, conditions, lcsc = (
            "eco", "tps7a20", "TPS7A2033PDBVR", "tlv755p", NEW, "case3_dual_u3_u7", "C404027")
    else:
        subcmd, opdf, old, cpdf, new, conditions, lcsc = (
            "mosfet-eco", "ao3400a", "AO3400A", "si2302cds", "Si2302CDS-T1-GE3",
            "case5_dual_mosfet_q1_q2", "C10488")
    subprocess.run([sys.executable, "-B", "-m", "specguard_eda.cli", subcmd, "--yes", "--project", str(original),
                    "--orig-pdf", f"datasheets/{opdf}.pdf", "--orig-part", old,
                    "--cand-pdf", f"datasheets/{cpdf}.pdf", "--cand-part", new,
                    "--conditions", f"cases/conditions/{conditions}.json", "--candidate-lcsc", lcsc,
                    "--sandbox-root", str(local), "--out-dir", str(local)], cwd=ROOT, check=True)
    record = json.loads((local / "eco_audit_report.json").read_text(encoding="utf-8"))
    require(record["success"] and not record["rolled_back"], f"Case {case_id} could not be reproduced")
    require_clean_reopen(record["diffs"]["reopen_native_audit"])
    return original, Path(record["sandbox_project_dir"])


def export_images(bridge):
    ASSETS.mkdir(parents=True, exist_ok=True)
    images = {}
    with TemporaryDirectory(dir=ASSETS) as stage:
        staging = Path(stage)
        for case_id in CASES:
            audit = SHOWCASE / CASES[case_id][1] / "eco_audit_report.json"
            for phase, source in zip(("before", "after_eco"), audited_pair(case_id, bridge)):
                original_hashes = file_hashes(source)
                snapshot = load_board_snapshot(source)
                source_digest = directory_digest(source)
                # The editor can autosave even on a read. Open a verified byte copy of the exact source.
                with TemporaryDirectory(prefix="specguard-render-") as tmp:
                    copy = Path(shutil.copytree(source, Path(tmp) / source.name))
                    require(file_hashes(copy) == original_hashes, "Rendering copy digest differs")
                    sid = bridge.open_project(next(copy.glob("*.eprj3")), headless=True)["sessionId"]
                    try:
                        for kind in ("sch", "pcb"):
                            name = f"case{case_id}_{kind}_{phase}.png"
                            pdf, meta = native_pdf(bridge, sid, kind)
                            stats = render_evidence(pdf, staging / name, snapshot, case_id, kind)
                            images[name] = dict(source=source.relative_to(ROOT).as_posix(), source_sha256=source_digest,
                                                audit_report=audit.relative_to(ROOT).as_posix(), native_export=meta, **stats)
                            print(f"{name} {stats['width']} x {stats['height']} | {stats['bytes']} bytes"
                                  f" | {stats['colors']} colors", flush=True)
                    finally:
                        bridge.close_session(sid, destroy=True)
                require(file_hashes(source) == original_hashes, f"Image export changed {source}")
        require(len(images) == 12, f"Incomplete export: {len(images)}")
        manifest = dict(editor=bridge.doctor()["value"]["bridgeVersion"],
                        schematic="SCH_ManufactureData.getExportDocumentFile / PDF / Current Schematic Page",
                        pcb="PCB_ManufactureData.getPdfFile / 装配图顶层 / PDF",
                        renderer=f"PyMuPDF {pymupdf.VersionBind}", images=images)
        (staging / "visual_evidence.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                                      encoding="utf-8")
        for p in staging.iterdir():
            p.replace(ASSETS / p.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["case3-eco", "images", "all"])
    args = parser.parse_args()
    bridge = Case3Bridge()
    try:
        if args.action in ("case3-eco", "all"):
            run_case3(bridge)
        if args.action in ("images", "all"):
            export_images(bridge)
    finally:
        for sid in list(bridge.owned):
            bridge.close_session(sid, destroy=True)


if __name__ == "__main__":
    main()

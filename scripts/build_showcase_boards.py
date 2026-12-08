r"""Build and reopen the three SpecGuard demo boards with the installed EasyEDA Pro CLI.

    .\.venv\Scripts\python.exe scripts/build_showcase_boards.py
    .\.venv\Scripts\python.exe scripts/build_showcase_boards.py --case 3 --output-dir D:/demo

Each design starts as an empty local folder project. The editor creates the sheet,
board, library definitions and PCB source. Only verified, closed projects are published.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import tempfile

from specguard_eda.cli_bridge import LcedaCliBridge
from specguard_eda.eprj3_parser import _extract_schematic_page, load_board_snapshot, parse_v3_log_file


CASES = {
    1: "Case1_Industrial_DualLDO_Board",
    2: "Case2_Dual_MOSFET_LoadSwitch_Board",
    3: "Case3_HeldOut_Domestic_LDO_Board",
}
TITLES = {
    1: "Dual 3.3 V industrial supply",
    2: "Dual low-side load switch",
    3: "Microne 3.3 V regulator",
}
ROOT = Path(__file__).resolve().parents[1]
Point = tuple[float, float]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


@contextmanager
def project_session(bridge, index):
    """The CLI may reuse a session. Destroy only a newly created CLI-owned one."""
    prior = {s["sessionId"] for s in bridge.session_list() if s["status"] == "alive"}
    opened = bridge.open_project(index, headless=True, wait_ready_s=25)
    sid = opened["sessionId"]
    owned = any(s["sessionId"] == sid and s["origin"] == "cli" and s["status"] == "alive"
                for s in bridge.session_list()) and sid not in prior
    require(owned, f"Expected a private CLI session for {index}")
    try:
        yield lambda code, args=None: bridge.invoke(sid, code, args, timeout_ms=120000)
    finally:
        require(bridge.close_session(sid, destroy=True).get("ok"), f"Closing {sid} failed")


@dataclass
class Design:
    case: int
    parts: dict = field(default_factory=dict)
    sheet_text: list = field(default_factory=list)
    silk: list = field(default_factory=list)
    channels: list = field(default_factory=list)

    @property
    def size(self):
        return (1460, 650 if self.case == 3 else 1120)

    def part(self, ref, code, model, value, nets, sheet, pcb, label, value_offset=None):
        x, y, *transform = sheet
        self.parts[ref] = {
            "ref": ref, "code": code, "model": model, "value": value,
            "x": x, "y": y, "rotation": transform[0] if transform else 0,
            "mirror": len(transform) > 1 and transform[1],
            "refXY": [x + label[0], y + label[1]],
            "valXY": [x + value_offset[0], y + value_offset[1]] if value_offset else None,
            "pcb": pcb[:3], "pcbRef": pcb[3:],
            "nets": {str(i): n for i, n in enumerate(nets, 1) if n},
        }


def design_for(case: int) -> Design:
    d = Design(case)
    single = case == 3
    title = TITLES[case]
    w, h = d.size
    package = "SOT-23" if case==2 else "SOT-23-5"
    d.sheet_text += [(65, 751, title, 24, True),
                     (65, 716, f"SpecGuard-EDA   /   2 layers   /   {package}   /   Rev A", 13, False)]
    d.silk += [(172, h-72, title.upper(), 38, 2), (w-165, h-74, "REV A", 29, 8)]
    for i in range(1 if single else 2):
        offset = 325 if single else 50 + i * 550
        bank_y = 306 if single else (777 if i == 0 else 311)
        tag = "AB"[i]
        ji, jo = f"J{2*i+1}", f"J{2*i+2}"
        ci, co = f"C{2*i+1}", f"C{2*i+2}"
        r, s = f"R{i+1}", f"R{i+3}"
        u, led = ("U1" if single else ("U3", "U7")[i]), f"D{i+1}"
        mos = case == 2
        if mos:
            volts = ("12V", "24V")[i]
            vin, out = f"VBUS_{volts}", f"LOAD_{volts}_SW"
            drive, control = f"PWM_{tag}", f"GATE_DRV_{i+1}"
            u, r, s, ci = f"Q{i+1}", f"R{2*i+1}", f"R{2*i+2}", f"C{i+1}"
            input_nets, output_nets = [vin, drive, "GND"], [vin, out]
            heading, subtitle = f"Channel {tag}   /   {volts} load", "External resistive load across OUT pins 1 and 2"
            in_labels, out_labels = [volts, drive, "GND"], [volts, "SW-"]
        else:
            volts = "5V0" if single else ("5V25", "5V80")[i]
            vin, out = ("VIN_5V", "VDD_3V3") if single else (f"VIN_{volts}_{tag}", f"VDD_3V3_{tag}")
            control = "EN" if single else f"EN_{tag}"
            drive = "VIO_1V8" if single else f"VIO_1V8_{tag}"
            input_nets, output_nets = [vin, drive, "GND"], [out, "GND"]
            limit = "5.00" if single else ("5.25", "5.80")[i]
            heading = "Regulator and interfaces" if single else f"Rail {tag}   /   3.3 V"
            subtitle = f"Maximum input {limit} V    |    Logic rail 1.8 V"
            in_labels, out_labels = [volts, "VIO", "GND"], ["3V3", "GND"]
        d.channels.append(dict(i=i, x=offset, y=bank_y, ji=ji, jo=jo, ci=ci, co=co,
                               r=r, s=s, u=u, led=led, vin=vin, out=out, drive=drive,
                               control=control, lamp=f"LED_{tag}"))
        d.sheet_text += [(offset+12, 656, heading, 18, True),
                         (offset+12, 630, subtitle, 12, False)]
        d.silk.append((365, bank_y+179, (f"{volts}  LOAD" if mos else
                                        ("ME6211" if single else f"RAIL {tag}")), 30, 2))
        for n, label in enumerate(in_labels):
            d.silk.append((232, bank_y+100-100*n, label, 27, 2))
        for n, label in enumerate(out_labels):
            d.silk.append((1220, bank_y+50-100*n, label, 27, 8))

        # Coordinates in the editor are y-up. PCB API dimensions are mils.
        def sheet(x, y, rotation=0, mirror=False):
            return (5*round((offset+x)/5), 5*round(y/5), rotation, mirror)

        def pcb(x, dy, rotation, ref_x, ref_dy):
            return (x, bank_y+dy, rotation, ref_x, bank_y+ref_dy)

        d.part(ji, "C49257", "2.54-1*3P针", "", input_nets, sheet(30,470,0,True),
               pcb(170,0,270,170,168), (-12,25))
        d.part(jo, "C124375", "B-2100S02P-A110", "", output_nets,
               sheet(480,530 if mos else 470), pcb(1285,0,270,1285,119), (0,23))
        if mos:
            # The AOS datasheet is for C20917. Match the supplier code and the
            # complete library name so same-MPN devices from other vendors stay distinct.
            d.part(u, "C20917", "AO3400A_C20917", "AO3400A", [control,"GND",out],
                   sheet(319,470), pcb(735,0,180,735,94), (15,14), (15,-4))
            d.part(r, "C22775", "0603WAF1000T5E", "100R", [drive,control],
                   sheet(155,470), pcb(460,0,0,460,50), (-15,12), (-15,-23))
            d.part(s, "C25804", "0603WAF1002T5E", "10k", [control,"GND"],
                   sheet(224,415,270), pcb(605,-77,270,548,-58), (11,3), (11,-12))
            d.part(ci, "C1591", "CL10B104KB8NNNC", "100nF", [vin,"GND"],
                   sheet(150,510,270), pcb(415,120,270,495,124), (12,3), (12,-12))
        else:
            code, model = ("C82942","ME6211C33M5G-N") if single else ("C2862740","TPS7A2033PDBVR")
            d.part(u, code, model, model, [vin,"GND",control,None,out],
                   sheet(260,470), pcb(640,0,270 if single else 180,640,104), (-18,28), (-30,-36))
            for ref, n, sx, px, dx in [(ci,vin,122,525,-75), (co,out,347,770,73)]:
                d.part(ref, "C23630", "CL10A225KO8NNNC", "2.2uF", [n,"GND"],
                       sheet(sx,518 if ref==ci else 425,270), pcb(px,55,270,px+dx,63),
                       (10,3), (10,-12))
            d.part(r, "C25804", "0603WAF1002T5E", "10k", [drive,control],
                   sheet(130,385), pcb(473,-115,0,473,-165), (-12,12), (-12,-22))
            if not single:
                d.part(s, "C23179", "0603WAF4700T5E", "470R", [out,f"LED_{tag}"],
                       sheet(404,426,270), pcb(1015,77,270,1092,80), (10,4), (10,-12))
                d.part(led, "C72038", "19-213/Y2C-CQ2R2L/3T(CY)", "Amber",
                       ["GND",f"LED_{tag}"], sheet(404,352,90),
                       pcb(1015,-83,90,1092,-80), (12,5), (12,-10))
        d.sheet_text.append((offset+12, 278,
                             f"{ji}  1 {in_labels[0]}   2 {in_labels[1]}   3 {in_labels[2]}"
                             f"       {jo}  1 {out_labels[0]}   2 {out_labels[1]}", 12, False))
    return d


OPEN_DOCS = r"""
const project = await eda.dmt_Project.getCurrentProjectInfo();
if (!project?.uuid) throw new Error("The project has not opened");
const [sch] = await eda.dmt_Schematic.getAllSchematicsInfo();
const [page] = await eda.dmt_Schematic.getAllSchematicPagesInfo();
const [pcb] = await eda.dmt_Pcb.getAllPcbsInfo();
const ctx = {projectId: project.uuid, schematicName: sch.name, pageName: page.name};
async function focus(uuid) {
  const tab = await eda.dmt_EditorControl.openDocument(uuid);
  if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab))
    throw new Error("Document unavailable: " + uuid);
}
function checked(result, what) {
  if (!result || result.ok === false) throw new Error(what + " " + JSON.stringify(result));
  return result.value;
}
async function saveSheet() {
  checked(await eda.sch_Document.waitForAllDocsConsistent(), "sheet consistency");
  checked(await eda.sch_SourceDocument.waitForPersistReady({projectId:project.uuid}), "before save");
  if (!await eda.sch_Document.save()) throw new Error("Sheet save failed");
  checked(await eda.sch_SourceDocument.waitForPersistReady({projectId:project.uuid}), "after save");
}
"""

PLACE_SHEET = OPEN_DOCS + r"""
await focus(page.uuid);
const lib = await eda.lib_LibrariesList.getSystemLibraryUuid();
const found = new Map(), pins = {};
for (const p of __CLI__.args.parts) {
  if (!found.has(p.code)) {
    const matches = await eda.lib_Device.search(p.code,lib,undefined,undefined,40,1);
    const d = matches.find(d => (d.supplierId || d.otherProperty?.["Supplier Part"]) === p.code &&
                                  d.name === p.model);
    if (!d) throw new Error("Missing exact library device " + p.code + " / " + p.model);
    found.set(p.code,d);
  }
  const dev = found.get(p.code);
  const {primitiveId} = checked(await eda.sch_SourcePrimitiveComponent.add({
    ...ctx,libraryUuid:dev.libraryUuid || lib,name:dev.name,designator:p.ref,
    x:p.x,y:p.y,rotation:p.rotation,mirror:p.mirror,
  }), p.ref);
  const geom = checked(await eda.sch_SourcePin.getGeometry({...ctx,primitiveId}),p.ref+" pins");
  pins[p.ref] = {};
  for (const pin of geom) {
    pins[p.ref][pin.pinNumber] = {x:pin.x,y:pin.y,box:pin.bodyBBox};
    if (!(pin.pinNumber in p.nets)) {
      if (pin.pinName !== "NC") throw new Error("Unexpected open pin: "+p.ref+"."+pin.pinName);
      checked(await eda.sch_SourcePin.setNoConnect({...ctx,primitiveId,pinId:pin.pinId}),"NC mark");
    }
  }
  const passive = /^[RC]/.test(p.ref), ic = /^[UQ]/.test(p.ref);
  for (const [key, xy] of [["Designator",p.refXY],["Value",passive?p.valXY:null],["Name",ic?p.valXY:null]]) {
    const styled = await eda.sch_SourcePrimitiveComponent.updateAttribute({
      ...ctx,primitiveId,key,valueVisible:!!xy,keyVisible:false,
      ...(xy ? {x:xy[0],y:xy[1],rotation:0} : {})
    });
    if (xy || styled.error?.code !== "ATTRIBUTE_KEY_NOT_FOUND") checked(styled,p.ref+" "+key);
  }
}
return pins;
"""


def sheet_wiring(d, geom):
    wires, flags = [], []
    for c in d.channels:
        def p(ref, num):
            g = geom[c[ref]][str(num)]
            return (g["x"],g["y"])

        def at(x, y):
            return (5*round((x+c["x"])/5), 5*round(y/5))

        def wire(net, *points, label=False):
            wires.append(dict(net=net, line=points, label=label))

        def flag(net, pt):
            flags.append(dict(net=net, x=pt[0], y=pt[1], type="Ground" if net=="GND" else "Power"))

        def ground(ref, pin, end, *bends):
            wire("GND", p(ref,pin), *bends, end)
            flag("GND", end)

        vin, out, drive, en = (c[k] for k in ("vin","out","drive","control"))
        if d.case == 2:
            a, b = at(150,556), at(355,556)
            wire(vin,p("ji",1),at(83,480),at(83,556),a,b,
                 at(435,556),at(435,p("jo",1)[1]),p("jo",1))
            wire(vin,a,p("ci",1))
            flag(vin,at(355,572))
            wire(vin,b,at(355,572))
            ground("ci",2,at(150,475))
            ground("ji",3,at(78,420),at(78,460))
            wire(drive,p("ji",2),p("r",1),label=True)
            wire(en,p("r",2),at(224,470),p("u",1),label=True)
            wire(en,at(224,470),p("s",1))
            ground("s",2,at(224,367))
            ground("u",2,(p("u",2)[0],400))
            wire(out,p("jo",2),(p("u",3)[0],p("jo",2)[1]),p("u",3),label=True)
        else:
            # Explicit intermediate vertices also split each T-junction into native segments.
            a, b = at(122,556), at(183,556)
            wire(vin,p("ji",1),at(71,480),at(71,556),a,b,
                 at(183,p("u",1)[1]),p("u",1))
            wire(vin,a,p("ci",1))
            flag(vin,at(183,575))
            wire(vin,b,at(183,575))
            ground("ci",2,at(122,481))
            ground("ji",3,at(56,433),at(56,460))
            # A separate regulated logic source on input pin 2 feeds the EN pull-up.
            wire(drive,p("r",1),at(78,385),at(78,470),p("ji",2),label=True)
            wire(en,p("r",2),at(202,385),at(202,p("u",3)[1]),p("u",3),label=True)
            ground("u",2,at(190,433),at(190,p("u",2)[1]))
            yy = p("u",5)[1]
            points = [p("u",5), at(321,yy), at(347,yy)]
            if d.case != 3:
                points.append(at(404,yy))
            points += [at(437,yy),at(437,p("jo",1)[1]),p("jo",1)]
            wire(out,*points)
            flag(out,at(321,520))
            wire(out,at(321,yy),at(321,520))
            wire(out,at(347,yy),p("co",1))
            ground("co",2,at(347,388))
            ground("jo",2,at(450,431),at(450,p("jo",2)[1]))
            if d.case != 3:
                wire(out,at(404,yy),p("s",1))
                wire(c["lamp"],p("s",2),p("led",2),label=True)
                ground("led",1,at(404,311))
    for w in wires:
        w["line"] = [p for i,p in enumerate(w["line"]) if i == 0 or p != w["line"][i-1]]
    check_sheet_geometry(wires, flags, geom, d.parts)
    # Unlike a canvas draw, SourceWire.add always allocates its own WIRE group.
    # Emit all segments of a physically connected tree in one call. Separate
    # ground flags keep separate local trees, joined by the global net symbol.
    groups = []
    for w in wires:
        points = set(w["line"])
        matches = [g for g in groups if g["net"] == w["net"] and g["points"] & points]
        edges = [a+b for a,b in zip(w["line"],w["line"][1:])]
        group = dict(net=w["net"], points=points, line=edges, label=w["label"])
        for g in matches:
            group["points"].update(g["points"])
            group["line"] = g["line"] + group["line"]
            group["label"] |= g["label"]
            groups.remove(g)
        groups.append(group)
    for group in groups:
        del group["points"]
        if group["label"]:
            # The editor anchors a net name halfway along the first segment.
            # Give the name enough room beside narrow passive symbols.
            edges = group["line"]
            longest = max(edges,key=lambda e:abs(e[2]-e[0])+abs(e[3]-e[1]))
            edges.remove(longest)
            edges.insert(0,longest)
    return groups, flags


def check_sheet_geometry(wires, flags, geom, parts):
    """Reject loose ends, pass-through symbol bodies and cross-net intersections before writing."""
    terminals = {(f["x"], f["y"], f["net"]) for f in flags}
    boxes = []
    for ref, pins in geom.items():
        boxes.append((ref, next(iter(pins.values()))["box"]))
        for n, net in parts[ref]["nets"].items():
            terminals.add((pins[n]["x"], pins[n]["y"], net))
    ends = Counter()
    bounds = []
    for w in wires:
        net = w["net"]
        for a,b in zip(w["line"], w["line"][1:]):
            require(a != b and (a[0]==b[0] or a[1]==b[1]), f"Non-orthogonal {net} {a} {b}")
            ends[(*a,net)] += 1
            ends[(*b,net)] += 1
            l,r = sorted((a[0], b[0]))
            lo,hi = sorted((a[1], b[1]))
            for ref,box in boxes:
                require(r<=box["minX"] or l>=box["maxX"] or hi<=box["minY"] or lo>=box["maxY"],
                        f"{net} crosses {ref} at {a}..{b}")
            for n,x0,x1,y0,y1 in bounds:
                require(n==net or r<x0 or l>x1 or hi<y0 or lo>y1, f"{net} crosses {n} at {a}..{b}")
            bounds.append((net,l,r,lo,hi))
    require(terminals <= ends.keys(), f"Unwired terminals: {terminals - ends.keys()}")
    require(all(n>=2 or t in terminals for t,n in ends.items()), "Loose wire end")


FINISH_SHEET = OPEN_DOCS + r"""
await focus(page.uuid);
const a = __CLI__.args;
for (const flag of a.flags)
  checked(await eda.sch_SourcePrimitiveComponent.addNetFlag({...ctx,...flag}),"net flag "+flag.net);
for (const w of a.wires)
  checked(await eda.sch_SourcePrimitiveWire.add({...ctx,line:w.line,...(w.label?{net:w.net}:{})}),w.net);
const headings=[];
for (const [x,y,t,size,bold] of a.text) {
  const {primitiveId}=checked(await eda.sch_SourcePrimitiveText.add({...ctx,x,y,text:t}),t);
  headings.push([primitiveId,size,bold]);
}
await saveSheet();
// Source text includes the mandatory strikeout field in 4.1.126. Styling an
// existing source atom preserves it, while canvas-only creation omits it.
for (const [id,fontSize,bold] of headings) {
  if (!await eda.sch_PrimitiveText.modify(id,{
    fontName:"Arial",fontSize,bold,textColor:bold?"#173c54":"#365d67",alignMode:3
  })) throw new Error("Sheet text styling failed");
}
await saveSheet();
return await eda.sch_Drc.check(true,false,true);
"""


PLACE_PCB = OPEN_DOCS + r"""
await focus(pcb.uuid);
if (!await eda.pcb_Document.importChanges(sch.uuid,true)) throw new Error("PCB import failed");
const a = __CLI__.args, pads = {};
const footprints = await eda.pcb_PrimitiveComponent.getAll();
if (footprints.length !== a.parts.length) throw new Error("Unexpected imported component count");
const specs = new Map(a.parts.map(p=>[p.ref,p]));
for (const c of footprints) {
  const ref=c.getState_Designator(), p=specs.get(ref), id=c.getState_PrimitiveId();
  const [x,y,rotation]=p.pcb;
  if (!await eda.pcb_PrimitiveComponent.modify(id,{x,y,rotation})) throw new Error(ref+" placement");
  const attrs = await eda.pcb_PrimitiveAttribute.getAll(id);
  const attr = attrs.find(k=>k.getState_Key()==="Designator");
  if (!attr || !await eda.pcb_PrimitiveAttribute.modify(attr,{
    x:p.pcbRef[0],y:p.pcbRef[1],rotation:0,alignMode:5,fontSize:29,lineWidth:5,valueVisible:true
  })) throw new Error(ref+" silkscreen");
  pads[ref]={};
  for (const pad of await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)) {
    const n=pad.getState_PadNumber(), net=pad.getState_Net()||"";
    if (net !== (p.nets[n]||"")) throw new Error(ref+"."+n+" expected "+p.nets[n]+", got "+net);
    pads[ref][n]=[pad.getState_X(),pad.getState_Y()];
  }
}
if (!await eda.pcb_Document.save()) throw new Error("Layout save failed");
return pads;
"""


def pcb_wiring(d, pads):
    """Take every route endpoint from the moved footprint, including rotated and off-grid pads."""
    lines, vias = [], []

    def route(net, width, *points, layer=1):
        for a, b in zip(points, points[1:]):
            dx, dy = b[0]-a[0], b[1]-a[1]
            # A straight departure and a single 45-degree approach.
            chamfer = min(abs(dx), abs(dy))
            bend = (b[0] - (chamfer if dx>0 else -chamfer),
                    b[1] - (chamfer if dy>0 else -chamfer))
            for p,q in ((a,bend),(bend,b)):
                coords = tuple(round(v, 4) for v in (*p,*q))
                if coords[:2] != coords[2:]:
                    lines.append((net,layer,*coords,width))

    for c in d.channels:
        by = c["y"]

        def pin(key, num):
            return pads[c[key]][str(num)]

        def at(x,dy):
            return (x,by+dy)

        vin, out, drive, en = (c[k] for k in ("vin","out","drive","control"))
        if d.case == 2:
            route(vin,40,pin("ci",1),pin("ji",1))
            route(vin,40,pin("jo",1),at(1000,pin("ci",1)[1]-by),pin("ci",1))
            gate_t = at(605,0)
            route(drive,12,pin("ji",2),pin("r",1))
            route(en,12,pin("r",2),gate_t,pin("u",1))
            route(en,12,gate_t,pin("s",1))
            route(out,40,pin("jo",2),pin("u",3))
            t = at(570,-115)
            route("GND",40,pin("ji",3),t,pin("u",2))
            route("GND",14,pin("s",2),t)
            v = at(360,60)
            vias.append(("GND",*v))
            route("GND",18,pin("ci",2),v)
            route("GND",36,pin("ji",3),v,layer=2)
        else:
            route(vin,20,pin("ji",1),pin("ci",1),pin("u",1))
            route(drive,12,pin("ji",2),pin("r",1))
            route(en,12,pin("r",2),pin("u",3))
            route(out,20,pin("co",1),pin("u",5))
            if d.case == 3:
                route(out,20,pin("co",1),pin("jo",1))
            else:
                route(out,20,pin("co",1),pin("s",1),pin("jo",1))
                route(c["lamp"],12,pin("s",2),pin("led",2))
                route("GND",16,pin("led",1),pin("jo",2))
            # Separate short returns at CIN and COUT go directly into the ground plane.
            left_via, right_via = at(482,5), at(823,0)
            vias.extend([("GND",*left_via),("GND",*right_via)])
            route("GND",18,pin("u",2),pin("ci",2),left_via)
            route("GND",18,pin("co",2),right_via)
            route("GND",24,pin("ji",3),left_via,right_via,pin("jo",2),layer=2)
    if len(d.channels)==2:
        jtop,jbot=(pads[c["ji"]]["3"] for c in d.channels)
        route("GND",36,jtop,(86,jtop[1]-84),(86,jbot[1]+84),jbot,layer=2)
    return lines, vias


DRAW_PCB = r"""
const a=__CLI__.args, [w,h]=a.size;
const rectangle=(l,b,r,t)=>eda.pcb_MathPolygon.createPolygon([l,b,"L",r,b,r,t,l,t,l,b]);
if (!await eda.pcb_PrimitivePolyline.create("",11,rectangle(0,0,w,h),8,false))
  throw new Error("Board outline failed");
// Four 2.2 mm unplated tooling holes. They have no copper annulus.
for (const x of [80,w-80]) for (const y of [80,h-80]) {
  if (!await eda.pcb_PrimitivePad.create(12,"",x,y,0,["ELLIPSE",86.6,86.6],"",
    ["ROUND",86.6],0,0,0,false)) throw new Error("NPTH");
}
for (const line of a.lines)
  if (!await eda.pcb_PrimitiveLine.create(...line,false)) throw new Error("Track "+line);
for (const via of a.vias)
  if (!await eda.pcb_PrimitiveVia.create(...via,12,28)) throw new Error("Via "+via);
for (const [x,y,label,size,align] of a.silk)
  if (!await eda.pcb_PrimitiveString.create(3,x,y,label,"default",size,5,align,0,false,0,false,false))
    throw new Error("Silkscreen "+label);
if (!await eda.pcb_PrimitivePour.create("GND",2,rectangle(16,16,w-16,h-16),
    "solid",false,"GND return",1,8,false)) throw new Error("Ground pour");
const fills=await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
if (!fills?.length) throw new Error("Ground pour did not fill");
await eda.pcb_Document.zoomToBoardOutline();
if (!await eda.pcb_Document.save()) throw new Error("PCB save failed");
return fills.length;
"""


REOPEN_CHECK = OPEN_DOCS + r"""
await focus(page.uuid);
checked(await eda.sch_Document.waitForAllDocsConsistent(),"reopened sheet consistency");
const sheet=await eda.sch_Drc.check(true,false,true);
const overlaps=await eda.sch_Document.checkComponentOverlaps();
const file=await eda.sch_ManufactureData.getNetlistFile("showcase","PADS");
if (!file) throw new Error("Native PADS netlist unavailable");
const netlist=await file.text();
await focus(pcb.uuid);
const copper=await eda.pcb_Drc.checkDetailed({includeGroups:true});
const rats=await eda.pcb_Document.getRatlines({limit:100});
const tracks=await eda.pcb_PrimitiveLine.getAll(), pads={};
for (const c of await eda.pcb_PrimitiveComponent.getAll()) {
  const ref=c.getState_Designator();
  pads[ref]={};
  for (const p of await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())) {
    pads[ref][p.getState_PadNumber()]=[p.getState_Net() || "",p.getState_X(),p.getState_Y()];
  }
}
return {sheet,overlaps,netlist,copper,rats,pads,
  pours:(await eda.pcb_PrimitivePour.getAll("GND",2)).length,
  tracks:tracks.filter(t=>t.getState_Layer()===1).map(t=>[t.getState_Net(),
    t.getState_StartX(),t.getState_StartY(),t.getState_EndX(),t.getState_EndY()])};
"""


def check_sheet_drc(rows):
    require(isinstance(rows,list), f"Incomplete SCH DRC: {rows}")
    errors = [row for row in rows if row.get("type") != "warn"]
    require(not errors, f"SCH DRC: {json.dumps(errors, ensure_ascii=False)}")
    return len(rows)


def check_native_netlist(text, parts):
    """Compare native *SIGNAL* memberships against the independent design table."""
    require("*NET*" in text and "*END*" in text, "Incomplete native netlist")
    actual = {}
    active = None
    for line in text.split("*NET*",1)[1].split("*END*",1)[0].splitlines():
        if line.startswith("*SIGNAL* "):
            active=line.split(maxsplit=1)[1]
            actual.setdefault(active,set())
        elif active and line.strip():
            actual[active].update(line.split())
    expected = {}
    for ref,p in parts.items():
        for num,net in p["nets"].items():
            expected.setdefault(net,set()).add(f"{ref}.{num}")
    require(expected==actual,f"Unexpected PADS netlist: {actual}")


def make_board(bridge, d, folder):
    folder.mkdir(parents=True)
    index = folder/(folder.name+".eprj3")
    # Opening an empty local folder index makes the desktop client initialize its
    # own default Board1 / Schematic1 / P1 / PCB1 with fresh UUIDs and libraries.
    index.write_text(json.dumps({"name":folder.name,"format":"folder","profile":{
        "boards":{},"schematics":{},"sheets":{},"pcbs":{},"panels":{}}}),encoding="utf-8")
    with project_session(bridge, index) as call:
        parts = list(d.parts.values())
        geom = call(PLACE_SHEET, {"parts":parts})
        wires,flags = sheet_wiring(d,geom)
        rows = call(FINISH_SHEET, {"wires":wires,"flags":flags,"text":d.sheet_text})
        check_sheet_drc(rows)
        pads = call(PLACE_PCB, {"parts":parts})
        lines,vias = pcb_wiring(d,pads)
        call(DRAW_PCB, {"size":d.size,"silk":d.silk,"lines":lines,"vias":vias})
    for pcb_file in folder.rglob("*.epcb2"):
        complete_display_defaults(bridge,pcb_file)


def complete_display_defaults(bridge, path):
    """4.1.126 omits four display preferences in its own fresh PCB export.

    The native validator identifies the exact record and missing property.
    Complete only those editor defaults while the staging project is closed.
    Copper, footprints and all other records are kept byte-for-byte.
    """
    report = bridge.format_validate(path)
    require(report.get("ok"),f"PCB format validator failed: {report.get('error')}")
    problems = [p for p in report["value"]["problems"] if p["severity"]=="error"]
    if not problems:
        return
    defaults = {("PREFERENCE","preferenceConfig"):"",("PRIMITIVE","display"):True}
    records = path.read_bytes().splitlines(keepends=True)
    for p in problems:
        key = (p.get("type"),p.get("field"))
        require(p.get("docType")=="PCB" and p.get("code")=="SCHEMA_REQUIRED" and key in defaults,
                f"Unexpected PCB format problem: {p}")
        idx = p["fileLine"]-1
        head,body_raw = records[idx].split(b"||",1)
        body,tail = body_raw.rsplit(b"|",1)
        attrs=json.loads(body)
        require(key[1] not in attrs, f"Field already present: {p}")
        if key[0]=="PRIMITIVE":
            ident=json.loads(json.loads(head)["id"])
            require(ident in [["PRIMITIVE",name,0] for name in ("DRC","PROHIBITEDREGION","PARTITION")],
                    f"Unexpected display preference {ident}")
        attrs[key[1]]=defaults[key]
        records[idx]=head+b"||"+json.dumps(attrs,ensure_ascii=False,separators=(",",":")).encode()+b"|"+tail
    path.write_bytes(b"".join(records))


def verify_board(bridge, d, folder):
    index = folder/(folder.name+".eprj3")
    with project_session(bridge, index) as call:
        live = call(REOPEN_CHECK)
    warnings = check_sheet_drc(live["sheet"])
    overlaps = live["overlaps"]
    require(overlaps["checkedCount"]==len(d.parts) and not overlaps["overlaps"]
            and not overlaps["uncheckedComponents"], f"Sheet overlap check: {overlaps}")
    check_native_netlist(live["netlist"],d.parts)
    pcb = live["copper"]
    require(pcb["state"]=="passed" and pcb["failedItems"]==0 and pcb["totalCount"]==0,
            f"PCB DRC: {json.dumps(pcb,ensure_ascii=False)}")
    require(live["rats"]["items"]==[] and not live["rats"]["hasMore"], "Unrouted connections")
    require(live["pours"]==1 and live["tracks"], "Missing ground pour or top-layer tracks")
    for path in sorted([*folder.rglob("*.esch2"),*folder.rglob("*.epcb2")]):
        report = bridge.format_validate(path)
        errors = [p for p in report.get("value",{}).get("problems",[]) if p["severity"]=="error"]
        require(report.get("ok") and report.get("value",{}).get("ok"),f"{path}: {errors or report.get('error')}")
    snap = load_board_snapshot(folder)
    require(len(snap.schematic_files)==len(snap.pcb_files)==1, "Expected one sheet and one PCB")
    rules = parse_v3_log_file(folder/snap.pcb_files[0])
    outlines = [body["path"] for (dt,_),records in rules.items() if dt=="PCB"
                for (kind,_),(_,_,body) in records.items()
                if kind=="POLY" and body and body.get("layerId")==11]
    require(len(outlines)==1, "Expected one BOARD_OUTLINE polyline")
    x,y,cmd,*coords = outlines[0]
    vertices = [(x,y),*zip(coords[::2],coords[1::2])]
    w,h = d.size
    require(cmd=="L" and len(vertices)==5 and vertices[0]==vertices[-1] and
            set(vertices)=={(0,0),(w,0),(0,h),(w,h)}, "Incorrect board outline")
    sheet = folder/snap.schematic_files[0]
    # Independent SCH-only extraction prevents the parser's PAD_NET fallback
    # from hiding a disconnected schematic pin.
    native_sch,_ = _extract_schematic_page(sheet,sheet.parent.name,sheet.stem)
    require(set(d.parts)==set(native_sch)==set(snap.pcb_components)==set(live["pads"]), "BOM or PCB differs")
    for ref,p in d.parts.items():
        expected = p["nets"]
        require(native_sch[ref].lcsc_part==p["code"], f"{ref} LCSC mismatch")
        if ref.startswith(("C","R")):
            value = str(native_sch[ref].value or "").replace("Ω","").replace(" ","")
            require(value.casefold()==p["value"].removesuffix("R").casefold(),
                    f"{ref} expected {p['value']}, library value {native_sch[ref].value}")
        sch_nets = native_sch[ref].pin_nets
        pcb_nets = snap.pcb_components[ref].pad_nets
        live_nets = {n:val[0] for n,val in live["pads"][ref].items() if val[0]}
        require(sch_nets==pcb_nets==live_nets==expected,
                f"{ref} expected {expected}, sheet {sch_nets}, PCB {pcb_nets}, live {live_nets}")
        if ref.startswith(("U","Q")):
            # Each connected active-device pad must touch a real top-layer track endpoint.
            for n,net in expected.items():
                _,x,y = live["pads"][ref][n]
                require(any(t[0]==net and any(abs(t[j]-x)<0.02 and abs(t[j+1]-y)<0.02
                                              for j in (1,3)) for t in live["tracks"]),
                        f"No top-layer track at {ref}.{n}")
    return dict(parts=len(d.parts), pads=sum(len(p["nets"]) for p in d.parts.values()),
                topTracks=len(live["tracks"]), vias=snap.pcb_via_count, groundPours=live["pours"],
                schErrors=0, schWarnings=warnings, pcbViolations=pcb["totalCount"],
                ratlines=0, routingSHA256=snap.pcb_routing_digest)


def publish(staged, target):
    # On Windows the editor's folder watcher can retain a directory handle
    # briefly after session close. Publish a closed, never-opened export copy.
    exported = staged.parent/"export"
    shutil.copytree(staged,exported)
    backup = staged.parent/"previous"
    if target.exists():
        require(target.is_dir() and (target/(target.name+".eprj3")).is_file(),
                f"Existing directory is not the expected project: {target}")
        target.rename(backup)
    try:
        exported.rename(target)
    except BaseException:
        if backup.exists():
            backup.rename(target)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=int, choices=CASES, action="append", help="repeat to select boards")
    parser.add_argument("--output-dir", type=Path, default=ROOT/"cases")
    opts = parser.parse_args()
    bridge = LcedaCliBridge()
    require(bridge.doctor().get("value",{}).get("connected"), "Open EasyEDA Pro desktop first")
    output = opts.output_dir.resolve()
    output.mkdir(parents=True,exist_ok=True)
    for case in dict.fromkeys(opts.case or CASES):
        d = design_for(case)
        with tempfile.TemporaryDirectory(dir=output,prefix=".showcase-") as tmp:
            staged = Path(tmp)/CASES[case]
            make_board(bridge,d,staged)
            result = verify_board(bridge,d,staged)
            publish(staged,output/staged.name)
            print(staged.name, json.dumps(result,ensure_ascii=False),flush=True)


if __name__ == "__main__":
    main()

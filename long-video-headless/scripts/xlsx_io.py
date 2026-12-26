import zipfile
import posixpath
import xml.etree.ElementTree as ET

def worksheet_path(archive, sheet_name):
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    sheets = workbook.findall("m:sheets/m:sheet", ns)
    names = [s.attrib["name"] for s in sheets]
    choices = [s for s in sheets if sheet_name is None or s.attrib["name"] == sheet_name]
    if len(choices) != 1:
        raise ValueError("Select exactly one worksheet with --sheet")
    sheet = choices[0]
    rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    relationship = next(r for r in rels if r.attrib["Id"] == sheet.attrib[f"{{{relns}}}id"])
    if relationship.get("TargetMode") == "External":
        raise ValueError("External worksheet")
    target = relationship.get("Target")
    path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
    return path, sheet.attrib["name"], names


def read_xlsx(path, sheet_name=None):
    """Read actual saved cells with standard-library OOXML; no workbook authoring."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as archive:
        sheet_path, name, names = worksheet_path(archive, sheet_name)
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(node.text or "" for node in item.findall(".//m:t", ns)) for item in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("m:si", ns)]
        cells, types, formulas = {}, {}, []
        xml = ET.fromstring(archive.read(sheet_path))
        for cell in xml.findall("m:sheetData/m:row/m:c", ns):
            address = cell.attrib["r"]
            kind = cell.get("t", "n")
            raw = cell.findtext("m:v", default="", namespaces=ns)
            value = strings[int(raw)] if kind == "s" else ("".join(t.text or "" for t in cell.findall("m:is//m:t", ns)) if kind == "inlineStr" else raw)
            cells[address], types[address] = value, kind
            if cell.find("m:f", ns) is not None:
                formulas.append(address)
        return {"sheet": name, "sheet_names": names, "cells": cells, "types": types, "formulas": formulas,
                "merged_ranges": [m.get('ref') for m in xml.findall('m:mergeCells/m:mergeCell', ns)]}
